// The task dialog's breadcrumb, its Assign to picker, and its Subtasks checklist.

frappe.provide("erpnext.tasks");

erpnext.tasks.PRIORITY_ICONS = {
	Urgent: "priority-urgent",
	High: "priority-high",
	Medium: "priority-medium",
	Low: "priority-low",
};

/**
 * Puts a breadcrumb in the dialog's title: project / parent tasks / `current(has_parent)`. A parent
 * task opens with `open_task`.
 */
erpnext.tasks.make_task_breadcrumb = function (dialog, { project, parent_task, current, open_task }) {
	const $title = dialog.$wrapper.find(".modal-title");
	const project_title = frappe.db
		.get_value("Project", project, "project_name")
		.then(({ message }) => message?.project_name || project);
	Promise.all([project_title, parent_path(parent_task)]).then(([title, path]) => {
		const items = [
			{ label: title, prefix: "folder", title: project },
			...path.map((row) => ({
				label: row.subject || row.name,
				title: row.name,
				onclick: open_task && (() => open_task(row.name)),
			})),
			{ label: current(Boolean(parent_task)) },
		];
		$title.empty().append(frappe.ui.breadcrumbs({ items }));
	});
};

// `parent_task` and the tasks above it, top first
function parent_path(parent_task) {
	if (!parent_task) return Promise.resolve([]);
	return frappe.db.get_value("Task", parent_task, ["lft", "rgt"]).then(({ message }) =>
		message
			? frappe.db.get_list("Task", {
					filters: [
						["lft", "<=", message.lft],
						["rgt", ">=", message.rgt],
					],
					fields: ["name", "subject"],
					order_by: "lft asc",
					limit: 0,
			  })
			: []
	);
}

/**
 * Assign to as a compact face: a person-plus icon, with `label` beside it if given, or the people
 * picked. Desk's MultiCombobox lies
 * over it, see-through, for keyboard use; it ignores the mouse, as its pills (each with an "x")
 * spill out of the face, so a click on the face opens the list. `people` are offered first, then
 * other desk users; typing searches all of them. Returns `set_value(users)`.
 */
erpnext.tasks.make_assignee_picker = function (
	$slot,
	{ value = [], people = [], label, variant, on_change }
) {
	let assigned = [...value];
	const person = (user, name) => {
		const { fullname, image } = frappe.user_info(user) || {};
		return { value: user, label: name || fullname || user, image, avatar: !image };
	};
	const search_users = (query) =>
		frappe.db
			.get_link_options("User", query, { user_type: "System User", enabled: 1 }, 20)
			.then((rows) => (rows || []).map((row) => person(row.value, row.label)));
	const suggestions = () =>
		search_users("").then((found) => {
			// the search has names desk may not have loaded
			const names = Object.fromEntries(found.map((option) => [option.value, option.label]));
			const first = [...new Set([...assigned, ...people])];
			return [
				...first.map((user) => person(user, names[user])),
				...found.filter((option) => !first.includes(option.value)),
			];
		});
	const face = () => {
		if (!assigned.length) {
			return frappe.ui.button.html({ icon: "user-plus", label, variant, attrs: { tabindex: "-1" } });
		}
		const avatars = assigned.map((user) => {
			const { label, image } = person(user);
			return { label, image };
		});
		return $(frappe.ui.button.html({ variant, attrs: { tabindex: "-1" } }))
			.html(frappe.ui.avatar_group.html({ avatars, size: "sm", max: 3 }))
			.prop("outerHTML");
	};
	const $face = $(`<div aria-hidden="true"></div>`).appendTo($slot);
	const show_face = () => $face.html(face());
	let closed_at = 0;
	const picker = new frappe.ui.MultiCombobox({
		value: assigned.map((user) => person(user)),
		placeholder: __("Assign to"),
		search_placeholder: __("Search people"),
		filterable: false,
		chevron: false,
		options: (query) => (query ? search_users(query) : suggestions()),
		on_change: (values) => {
			assigned = values;
			show_face();
			on_change(values);
		},
		on_close: () => (closed_at = Date.now()),
	});
	show_face();
	$slot.addClass("task-see-through");
	picker.$trigger.attr({ "aria-label": __("Assign to"), title: __("Assign to") }).appendTo($slot);
	// pressing the face while the list is open closes it first, so that click mustn't reopen it
	$face.on("click", () => Date.now() - closed_at > 300 && picker.open());
	return {
		set_value(users) {
			// as picked: keep the names the list gave
			if (frappe.utils.deep_equal(users, assigned)) return;
			assigned = [...users];
			picker.set_value(assigned.map((user) => person(user)));
			show_face();
		},
	};
};

// as many as create_task and update_task take in one save
const MAX_SUBTASKS = 50;
// as many open subtasks as the dialog lists; all of them are a link away, in the Task list
const SHOWN_SUBTASKS = 5;
// a subtask row; its hover is in project.scss
const ROW = "task-subtasks__row text-base";

/**
 * The dialog's Subtasks, labelled like its other fields: the task's subtasks (each opens with
 * `open_task`), the new ones, made on save, then a line to add one, open from the start. Enter adds the subtask and keeps
 * the cursor there for the next; a pasted list adds one per line. Calls `on_change` with the new
 * subtasks, as create_task takes them; a title typed but not yet added counts too. The ↗ to the
 * Task list goes through `leave(question, go)`, which closes the dialog, asking first if that loses
 * changes.
 */
erpnext.tasks.make_subtasks = function (
	$field,
	{
		parent_task,
		has_subtasks,
		can_add,
		people,
		priorities,
		default_priority,
		subject_length,
		open_task,
		leave,
		on_change,
	}
) {
	// the first open saved subtasks, and how many saved subtasks there are
	let existing = [];
	let saved = 0;
	// the saved subtasks: "loading", "failed", or null once they're in
	let status = parent_task ? "loading" : null;
	let drafts = [];
	// the rows leave out what the site hides, as the task's own buttons do; the line also leaves out
	// what the user can't set on a new task, which its save would drop
	const shows = erpnext.tasks.shows_field;
	const sets = (fieldname) => shows(fieldname) && erpnext.tasks.edits_field(fieldname);
	const show_priority = shows("priority");
	const show_end_date = shows("exp_end_date");
	const set_priority = sets("priority");
	const set_dates = sets("exp_start_date") && sets("exp_end_date");
	// the new subtask the line edits, else null for the next one
	let editing_key = null;
	let next_key = 0;
	const empty_draft = () => ({ key: ++next_key, subject: "", priority: null, assign_to: [], dates: [] });
	let draft = empty_draft();

	const title_id = `task-subtasks-${frappe.utils.get_random(6)}`;
	const $section = $(`
		<section class="task-subtasks mt-4" aria-labelledby="${title_id}">
			<div class="control-label flex items-center gap-1.5">
				<span id="${title_id}">${__("Subtasks")}</span>
			</div>
			<ul class="list-none mt-0 mb-1.5 p-0"></ul>
			<div class="task-subtasks__add flex items-center gap-0.5 rounded bg-surface-gray-2 py-0.5 ps-2 pe-0.5 text-ink-gray-5"
				role="group" aria-label="${__("New subtask")}">
				${frappe.utils.icon("plus", "sm", "", "", "m-0 shrink-0")}
				<input type="text" class="flex-1 min-w-0 px-1.5 border-0 bg-transparent text-base text-ink-gray-8"
					maxlength="${subject_length}" placeholder="${__("Add a subtask")}"
					aria-label="${__("Subtask title")}">
			</div>
		</section>
	`).appendTo($field.empty());
	const $all = frappe.ui
		.button({
			variant: "ghost",
			size: "sm",
			icon: "arrow-up-right",
			css_class: "ms-auto",
			tooltip: __("Open in the Task list"),
			onclick: () =>
				leave(__("Discard your changes and open the Task list?"), () => {
					frappe.route_options = { parent_task };
					frappe.set_route("List", "Task");
				}),
		})
		.appendTo($section.find(".control-label"));
	const $list = $section.find("ul");
	const $add = $section.find(".task-subtasks__add");
	const $input = $add.find("input");
	const $priority = $(frappe.ui.button.html({ variant: "ghost", size: "sm", icon: "signal" }))
		.toggle(set_priority)
		.appendTo($add);
	new frappe.ui.Dropdown({
		trigger: $priority,
		align: "end",
		options: () => [
			...[...priorities].reverse().map((value) => ({
				label: __(value),
				icon: erpnext.tasks.PRIORITY_ICONS[value],
				selected: value === draft.priority,
				onclick: () => set_draft({ priority: value }),
			})),
			...(draft.priority
				? [{ label: __("No priority"), icon: "x", onclick: () => set_draft({ priority: null }) }]
				: []),
		],
	});
	const assignee = erpnext.tasks.make_assignee_picker($("<div></div>").appendTo($add), {
		people,
		variant: "ghost",
		on_change: (users) => set_draft({ assign_to: users }),
	});
	// Dates as a calendar icon: desk's Date Range field lies over it, see-through, so its calendar
	// opens from the icon; the calendar's Clear removes them.
	const $dates_slot = $(`<div class="task-see-through"></div>`).toggle(set_dates).appendTo($add);
	const $dates = $(frappe.ui.button.html({ variant: "ghost", size: "sm", icon: "calendar" }))
		.attr({ tabindex: "-1", "aria-hidden": "true" })
		.appendTo($dates_slot);
	const read_dates = () => {
		const dates = dates_control.get_value() || [];
		if (!frappe.utils.deep_equal(dates, draft.dates)) set_draft({ dates });
	};
	const dates_control = frappe.ui.form.make_control({
		parent: $dates_slot,
		df: { fieldtype: "DateRange", fieldname: "subtask_dates", change: read_dates },
		only_input: true,
		render_input: true,
	});
	dates_control.datepicker.update({
		buttons: ["clear"],
		position: align_calendar_end,
		// a picked range goes back to the title, so Enter adds the subtask; after the box updates
		onSelect: ({ date }) => date?.length === 2 && setTimeout(() => $input.trigger("focus")),
	});
	dates_control.$input.attr("aria-label", __("Expected start and end date"));
	// clearing fires no `change`
	dates_control.$input.on("blur", read_dates);
	$dates.on("click", () => dates_control.$input.trigger("focus"));

	$input.on("input", () => {
		draft.subject = $input.val();
		changed();
	});
	$input.on("keydown", (event) => {
		if (event.originalEvent?.isComposing) return;
		if (event.key === "Enter" && !event.metaKey && !event.ctrlKey) {
			event.preventDefault();
			event.stopPropagation();
			add();
		} else if (event.key === "Escape") {
			// the line's, not the dialog's: it ends an edit, clears the title, then leaves the line
			event.preventDefault();
			event.stopPropagation();
			if (editing_key) {
				clear_line();
			} else if ($input.val()) {
				$input.val("");
				draft.subject = "";
				changed();
			} else {
				$input.trigger("blur");
			}
		}
	});
	$input.on("paste", (event) => {
		const pasted = parse_pasted_list(event.originalEvent.clipboardData?.getData("text") || "");
		if (pasted.length < 2) return;
		event.preventDefault();
		// what's typed outside the replaced selection stays a subtask of its own
		const { value, selectionStart, selectionEnd } = $input[0];
		add_many([value.slice(0, selectionStart) + value.slice(selectionEnd), ...pasted]);
	});

	function listed() {
		return Boolean(saved || (can_add && drafts.length) || (has_subtasks && status));
	}

	// open while one more fits in a save, or a subtask is being edited
	function line_open() {
		return can_add && (Boolean(editing_key) || drafts.length < MAX_SUBTASKS);
	}

	// an empty line for the next subtask; one being edited stays as it was
	function clear_line() {
		editing_key = null;
		reset_line();
		render();
		changed();
	}

	function add() {
		if (draft.subject.trim()) add_many([draft.subject]);
	}

	// the first of `subjects` saves a subtask being edited; the rest take the line's settings
	function add_many(subjects) {
		subjects = subjects.map((subject) => subject.trim()).filter(Boolean);
		// a paste skips the title's maxlength, and Task refuses a longer subject
		const too_long = subjects.filter((subject) => Array.from(subject).length > subject_length);
		if (too_long.length) {
			subjects = subjects.map((subject) =>
				Array.from(subject).slice(0, subject_length).join("").trim()
			);
			frappe.show_alert({
				message:
					too_long.length === 1
						? __("A subtask title was cut to {0} characters.", [subject_length])
						: __("{0} subtask titles were cut to {1} characters.", [
								too_long.length,
								subject_length,
						  ]),
				indicator: "orange",
			});
		}
		if (editing_key) {
			const subject = subjects.shift();
			drafts = drafts.map((row) => (row.key === editing_key ? { ...draft, subject } : row));
			editing_key = null;
		}
		const room = MAX_SUBTASKS - drafts.length;
		// the line closes once the list is full, so say why
		if (subjects.length && subjects.length >= room) show_subtask_limit();
		const added = subjects.slice(0, room).map((subject) => ({
			...draft,
			key: ++next_key,
			subject,
			assign_to: [...draft.assign_to],
			dates: [...draft.dates],
		}));
		drafts = [...drafts, ...added];
		reset_line();
		render();
		changed();
		if (line_open()) $input.trigger("focus");
	}

	function edit(key) {
		const row = drafts.find((item) => item.key === key);
		draft = { ...row, assign_to: [...row.assign_to], dates: [...row.dates] };
		editing_key = key;
		$input.val(draft.subject);
		dates_control.set_value(draft.dates.length ? draft.dates : null);
		render();
		$input.trigger("focus");
	}

	function remove(key) {
		drafts = drafts.filter((row) => row.key !== key);
		if (editing_key === key) {
			editing_key = null;
			reset_line();
		}
		render();
		changed();
	}

	function set_draft(values) {
		Object.assign(draft, values);
		render_line();
		changed();
	}

	function reset_line() {
		draft = empty_draft();
		$input.val("");
		dates_control.set_value(null);
		render_line();
	}

	// a finished status takes no subtasks: the line, the button and the new subtasks wait until the
	// status takes them again, and the saved ones stay listed
	function set_can_add(value) {
		if (can_add === value) return;
		can_add = value;
		render();
		changed();
	}

	// the new subtasks as the line has them: a subtask being edited with the line's changes, and a
	// title typed but not yet added. Saving the dialog doesn't wait for Enter.
	function changed() {
		if (!can_add) return on_change([]);
		const typed = draft.subject.trim() ? draft : null;
		const rows = editing_key
			? drafts.map((row) => (row.key === editing_key && typed ? typed : row))
			: [...drafts, ...(typed ? [typed] : [])];
		on_change(rows.map((row) => as_subtask(row, default_priority)));
	}

	function render() {
		$all.toggle(saved > 0);
		$add.toggle(line_open());
		$field.toggle(listed() || can_add);
		render_list();
	}

	function render_list() {
		$list.empty();
		if (has_subtasks && status === "loading") {
			$list.append(`<li class="${ROW} ${ROW}--muted">${__("Loading subtasks…")}</li>`);
		} else if (has_subtasks && status === "failed") {
			const $row = $(`<li class="${ROW}">
				${frappe.utils.icon("circle-alert", "sm", "", "", "m-0 shrink-0 text-ink-red-5")}
				<span class="truncate min-w-0" role="alert">${__("Couldn't load subtasks")}</span>
			</li>`);
			$row.append(
				frappe.ui.button({ variant: "ghost", size: "sm", label: __("Retry"), onclick: load })
			);
			$list.append($row);
		}
		existing.forEach((row) => $list.append(saved_row(row)));
		if (can_add) drafts.forEach((row) => $list.append(draft_row(row)));
		$list.toggle($list.children().length > 0);
	}

	function saved_row(row) {
		const inner = row_html({
			icon: "circle",
			subject: row.subject || row.name,
			status_label: __(row.status),
			end_date: show_end_date ? row.exp_end_date : null,
			priority: show_priority ? row.priority : null,
			assign_to: row.assign_to,
		});
		if (!open_task) return $(`<li class="${ROW}">${inner}</li>`);
		const $row = $(`<li><button type="button" class="${ROW}">${inner}</button></li>`);
		$row.find("button")
			.attr("title", `${row.name}: ${row.subject || ""}`)
			.on("click", () => open_task(row.name));
		return $row;
	}

	function draft_row(row) {
		const $row = $(
			`<li class="${ROW}">${row_html({
				icon: "circle-dashed",
				subject: row.subject,
				status_label: __("Not saved yet"),
				end_date: show_end_date ? row.dates[1] || row.dates[0] : null,
				priority: show_priority ? row.priority : null,
				assign_to: row.assign_to,
			})}</li>`
		);
		const menu = new frappe.ui.Dropdown({
			button: { variant: "ghost", size: "xs", icon: "ellipsis", title: __("Subtask actions") },
			align: "end",
			options: [
				{ label: __("Edit"), icon: "pencil", onclick: () => edit(row.key) },
				{ label: __("Remove"), icon: "trash-2", onclick: () => remove(row.key) },
			],
		});
		$row.find(".task-subtasks__meta").append(menu.$trigger);
		return $row;
	}

	// the line's icons show what is picked
	function render_line() {
		const priority = draft.priority;
		const priority_title = priority ? __("Priority: {0}", [__(priority)]) : __("Set priority");
		frappe.ui.button
			.dress($priority, {
				variant: "ghost",
				size: "sm",
				icon: erpnext.tasks.PRIORITY_ICONS[priority] || "signal",
			})
			.attr({ title: priority_title, "aria-label": priority_title });
		const [start, end] = draft.dates;
		const dates_title =
			start && end ? `${short_date(start)} – ${short_date(end)}` : __("Expected start and end date");
		frappe.ui.button
			.dress($dates, {
				variant: "ghost",
				size: "sm",
				icon: "calendar",
				label: end || start ? short_date(end || start) : "",
			})
			.attr({ title: dates_title, "aria-hidden": "true" })
			.removeAttr("aria-label");
		dates_control.$input.attr("title", dates_title);
		assignee.set_value(draft.assign_to);
	}

	function load() {
		status = "loading";
		render();
		Promise.all([
			frappe.db.get_list("Task", {
				filters: { parent_task, status: ["not in", ["Completed", "Cancelled"]] },
				fields: ["name", "subject", "status", "priority", "exp_end_date", "_assign"],
				order_by: "lft asc",
				limit: SHOWN_SUBTASKS,
			}),
			frappe.db.count("Task", { filters: { parent_task } }),
		])
			.then(([rows, count]) => {
				existing = rows.map((row) => ({ ...row, assign_to: parse_list(row._assign) }));
				saved = count;
				status = null;
			})
			.catch(() => (status = "failed"))
			.finally(render);
	}

	reset_line();
	render();
	if (parent_task) load();
	// the line's calendar, for the dialog to release when it closes
	return { set_can_add, dates_control };
};

// a subtask row's icon, subject and what is worth seeing at a glance
function row_html({ icon, subject, status_label, end_date, priority, assign_to }) {
	const loud = ["Urgent", "High"].includes(priority);
	const avatars = (assign_to || []).map((user) => {
		const { fullname, image } = frappe.user_info(user) || {};
		return { label: fullname || user, image };
	});
	return `
		${frappe.utils.icon(icon, "sm", "", "", "m-0 shrink-0 text-ink-gray-5")}
		<span class="truncate min-w-0">
			${frappe.utils.escape_html(subject)}<span class="sr-only">, ${frappe.utils.escape_html(status_label)}</span>
		</span>
		<span class="task-subtasks__meta flex shrink-0 items-center gap-3 ms-auto">
			${end_date ? `<span class="text-sm text-ink-gray-5">${short_date(end_date)}</span>` : ""}
			${
				loud
					? `<span role="img" aria-label="${frappe.utils.escape_html(
							__("Priority: {0}", [__(priority)])
					  )}">${frappe.utils.icon(
							erpnext.tasks.PRIORITY_ICONS[priority],
							"sm",
							"",
							"",
							priority === "Urgent" ? "text-ink-red-5" : "text-ink-gray-5"
					  )}</span>`
					: ""
			}
			${avatars.length ? frappe.ui.avatar_group.html({ avatars, size: "xs", max: 3 }) : ""}
		</span>`;
}

function as_subtask({ subject, priority, assign_to, dates }, default_priority) {
	const [exp_start_date, exp_end_date] = dates;
	return {
		subject: subject.trim(),
		priority: priority || default_priority,
		exp_start_date: exp_start_date || null,
		exp_end_date: exp_end_date || null,
		assign_to,
	};
}

// as desk places a calendar, but lined up with the end of its field, an icon at the line's end
function align_calendar_end({ $datepicker, $target }) {
	frappe.ui.form.position_datepicker({ $datepicker, $target });
	const field = $target.getBoundingClientRect();
	const width = $datepicker.getBoundingClientRect().width;
	const left = frappe.utils.is_rtl() ? field.left : field.right - width;
	$datepicker.style.left = `${Math.max(left, 0) + window.scrollX}px`;
}

function short_date(value) {
	const date = moment(value);
	return date.format(date.year() === moment().year() ? "D MMM" : "D MMM YYYY");
}

const parse_list = (value) => {
	try {
		return JSON.parse(value || "[]") || [];
	} catch {
		return [];
	}
};

// one subject per line, without list markers such as "-", "*", "1." or "[ ]"
function parse_pasted_list(text) {
	return text
		.split(/\r?\n/)
		.map((line) => line.replace(/^\s*(?:[-*•]\s+)?(?:\[[ xX]?\]\s+)?(?:\d+[.)]\s+)?/, "").trim())
		.filter(Boolean);
}

const show_subtask_limit = () =>
	frappe.show_alert({
		message: __("A task can get up to {0} subtasks at a time.", [MAX_SUBTASKS]),
		indicator: "orange",
	});
