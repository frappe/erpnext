// The task dialog: Task's quick entry, and the Tasks tab's add and edit dialog.

frappe.provide("erpnext.tasks");

const CREATE_TASK = "erpnext.projects.doctype.project.project_tasks.create_task";
const ASSIGN_TASK = "erpnext.projects.doctype.project.project_tasks.assign_task";
// the fields a new task's dialog sets
const DIALOG_FIELDS = [
	"subject",
	"project",
	"status",
	"priority",
	"parent_task",
	"exp_start_date",
	"exp_end_date",
	"description",
];
// empty: no text, image or video (an untouched Text Editor returns an empty paragraph)
const is_empty_html = (html) => !strip_html(html || "").trim() && !/<(img|iframe|video)\b/i.test(html || "");

const PRIORITY_ICONS = {
	Urgent: "circle-alert",
	High: "signal-high",
	Medium: "signal-medium",
	Low: "signal-low",
};

/** Whether Task's quick entry is unchanged, so the dialog can stand in for it. Needs Task's meta. */
erpnext.tasks.can_use_dialog = function () {
	const meta = frappe.get_meta("Task");
	if (!meta || cint(meta.quick_entry) !== 1) return false;
	return meta.fields
		.filter(
			(df) =>
				(df.reqd || df.allow_in_quick_entry) &&
				!df.read_only &&
				!df.is_virtual &&
				df.fieldtype !== "Tab Break"
		)
		.every((df) => DIALOG_FIELDS.includes(df.fieldname));
};

/**
 * Opens the task dialog: edits `task`, or creates a task from `doc`.
 *
 * @param {Object} [opts.task] Task to edit.
 * @param {string[]} [opts.assigned] Its open assignments.
 * @param {Object} [opts.doc] Starting values for a new task.
 * @param {boolean} [opts.fixed_project] Hides the project picker.
 * @param {string[]} [opts.people] Users offered first in Assign to.
 * @param {function} [opts.on_created] Called with the created task.
 * @param {function} [opts.on_saved] Called after an edit is saved.
 * @param {function} [opts.on_full_form] Adds "Edit full form"; called with the values and assignees.
 */
erpnext.tasks.open_dialog = function ({
	task = null,
	assigned = [],
	doc = {},
	fixed_project = false,
	people = [],
	on_created,
	on_saved,
	on_full_form,
} = {}) {
	const is_new = !task;
	const label = (fieldname) => __(frappe.meta.get_label("Task", fieldname));
	// Overdue and Template are set by the system; a new task starts cancelled only when the opener
	// asks, as a board's Cancelled column does
	const statuses = frappe.meta
		.get_docfield("Task", "status")
		.options.split("\n")
		.filter((value) =>
			is_new
				? !["Overdue", "Template", "Cancelled"].includes(value) ||
				  (value === "Cancelled" && doc.status === "Cancelled")
				: !["Overdue", "Template"].includes(value) || value === task.status
		);
	const priority_df = frappe.meta.get_docfield("Task", "priority");
	// set by the property buttons
	const state = is_new
		? {
				project: doc.project || null,
				status: statuses.includes(doc.status) ? doc.status : "Open",
				// the field's default, else its first option, as desk does
				priority: doc.priority || priority_df.default || priority_df.options.split("\n")[0],
				parent_task: doc.parent_task || null,
				assigned_to: [],
				exp_start_date: doc.exp_start_date || null,
				exp_end_date: doc.exp_end_date || null,
		  }
		: {
				status: task.status,
				priority: task.priority,
				assigned_to: [...assigned],
				exp_start_date: task.exp_start_date,
				exp_end_date: task.exp_end_date,
				expected_time: task.expected_time,
		  };
	// values from the opening page that the dialog doesn't show, such as `issue`
	const carried = is_new
		? Object.fromEntries(
				Object.entries(doc).filter(
					([fieldname, value]) =>
						!fieldname.startsWith("__") &&
						fieldname !== "doctype" &&
						!frappe.model.std_fields_list.includes(fieldname) &&
						!DIALOG_FIELDS.includes(fieldname) &&
						!Array.isArray(value) &&
						!is_null(value)
				)
		  )
		: {};

	const dialog = new frappe.ui.Dialog({
		title: is_new ? __("New task") : task.name,
		size: "large",
		fields: [
			{ fieldname: "subject", fieldtype: "Data", label: label("subject"), reqd: 1 },
			{
				fieldname: "description",
				fieldtype: "Text Editor",
				label: label("description"),
				max_height: "16rem",
			},
			{ fieldname: "properties", fieldtype: "HTML" },
		],
		primary_action_label: is_new ? __("Create task") : __("Save"),
		primary_action: ({ subject, description }) => {
			dialog.read_dates();
			const { assigned_to, ...properties } = state;
			const values = { subject, description, ...properties };
			if (is_new) {
				run(() => insert({ ...carried, ...values }, assigned_to));
				return;
			}
			const done = () =>
				save_task(task, values, dialog.shown_values, assigned, assigned_to).then(() => {
					dialog.hide();
					frappe.show_alert({ message: __("Task updated"), indicator: "green" });
					on_saved?.();
				});
			if (values.status === "Cancelled" && task.status !== "Cancelled") {
				// counts as running, so a second ⌘↵ can't open another confirm
				run(
					() =>
						new Promise((resolve, reject) =>
							frappe.confirm(
								__("Cancel task {0}?", [frappe.utils.escape_html(task.subject)]),
								() => done().then(resolve, reject),
								resolve
							)
						)
				);
			} else {
				run(done);
			}
		},
		...(is_new
			? on_full_form && {
					secondary_action_label: __("Edit full form"),
					secondary_action: () => {
						dialog.hide();
						dialog.read_dates();
						const { assigned_to, ...properties } = state;
						const values = { ...dialog.get_values(true), ...properties };
						if (is_empty_html(values.description)) values.description = null;
						on_full_form(values, assigned_to);
					},
			  }
			: {
					secondary_action_label: __("Open full form"),
					secondary_action: () => {
						dialog.hide();
						frappe.set_route("Form", "Task", task.name);
					},
			  }),
	});

	// One save at a time, like desk's `dialog.working`: ⌘↵ clicks even a disabled button.
	function run(work) {
		if (dialog.working) return;
		dialog.working = true;
		const $button = dialog.get_primary_btn().prop("disabled", true);
		return Promise.resolve()
			.then(work)
			.catch(() => {})
			.finally(() => {
				dialog.working = false;
				$button.prop("disabled", false);
			});
	}

	function insert(values, assigned_to) {
		if (is_empty_html(values.description)) delete values.description;
		return frappe.xcall(CREATE_TASK, { task: values, assign_to: assigned_to }).then((created) => {
			dialog.hide();
			frappe.show_alert({ message: __("Task created"), indicator: "green" });
			on_created?.(created);
		});
	}

	make_properties(dialog, state, { statuses, priority_df, task, fixed_project, people, label });
	// starts small and grows with the text
	dialog.get_field("description").$wrapper.find(".ql-editor").css({ height: "auto", "min-height": "6rem" });

	dialog
		.set_values({
			subject: task ? task.subject : doc.subject,
			description: task ? task.description : doc.description,
		})
		.then(() => {
			// what edits are compared against
			const { subject, description } = dialog.get_values(true);
			const { assigned_to, ...properties } = state;
			dialog.shown_values = { subject, description, ...properties };
		});

	// ⌘↵ / Ctrl+Enter saves
	dialog.$wrapper.on("keydown", (event) => {
		if (event.key === "Enter" && (event.metaKey || event.ctrlKey)) {
			event.preventDefault();
			dialog.get_primary_btn().trigger("click");
		}
	});
	dialog.show();
	return dialog;
};

// The dialog's row of property buttons; each writes into `state`
function make_properties(dialog, state, { statuses, priority_df, task, fixed_project, people, label }) {
	const $field = dialog.get_field("properties").$wrapper.empty();
	const $row = $(`<div class="flex flex-wrap items-center gap-2"></div>`).appendTo($field);
	const slot = (width) =>
		$("<div></div>")
			.css(width ? { width } : {})
			.appendTo($row);
	const $project = !task && !fixed_project ? slot("14rem") : null;
	const $status = slot();
	const $priority = slot();
	const $parent = slot();
	const $dates = slot("14rem");
	const $hours = task ? slot("7rem") : null;
	const $assign = slot();

	// a new task's parent task options
	let parents = [];
	const load_parents = () => {
		parents = [];
		if (task || !state.project) return render();
		const project = state.project;
		frappe.db
			.get_list("Task", {
				filters: { project, is_group: 1 },
				fields: ["name", "subject"],
				order_by: "lft asc",
				limit: 0,
			})
			.then((rows) => {
				// a reply for an earlier project
				if (project !== state.project) return;
				parents = rows;
				render();
			});
	};

	const menu = ($slot, button, options) => {
		const dropdown = new frappe.ui.Dropdown({
			button: { size: "sm", icon_right: "chevron-down", ...button },
			options,
		});
		$slot.empty().append(dropdown.$trigger);
	};
	const pick = (fieldname, value) => () => {
		state[fieldname] = value;
		render();
	};
	const parent_label = (name) => {
		const parent = parents.find((row) => row.name === name);
		return parent ? parent.subject || parent.name : name;
	};
	function render() {
		menu(
			$status,
			{ label: __(state.status), icon: "circle-dot" },
			statuses.map((value) => ({
				label: __(value),
				selected: value === state.status,
				onclick: pick("status", value),
			}))
		);
		menu(
			$priority,
			{
				label: state.priority ? __(state.priority) : label("priority"),
				icon: PRIORITY_ICONS[state.priority] || "signal",
			},
			priority_df.options
				.split("\n")
				.filter(Boolean)
				.reverse()
				.map((value) => ({
					label: __(value),
					icon: PRIORITY_ICONS[value],
					selected: value === state.priority,
					onclick: pick("priority", value),
				}))
		);
		// new tasks only
		const has_parent = !task && (parents.length || state.parent_task);
		// hidden, so it leaves no gap
		$parent.empty().toggle(Boolean(has_parent));
		if (has_parent) {
			menu(
				$parent,
				{
					label: state.parent_task ? parent_label(state.parent_task) : label("parent_task"),
					icon: "list-tree",
				},
				[
					...parents.map((parent) => ({
						label: parent.subject || parent.name,
						selected: parent.name === state.parent_task,
						onclick: pick("parent_task", parent.name),
					})),
					...(state.parent_task
						? [{ label: __("No parent task"), icon: "x", onclick: pick("parent_task", null) }]
						: []),
				]
			);
		}
	}
	render();
	load_parents();

	if ($project) {
		const project = new frappe.ui.Combobox({
			value: state.project,
			placeholder: label("project"),
			search_placeholder: __("Search projects"),
			filterable: false,
			options: (query) =>
				frappe.db.get_link_options("Project", query).then((rows) =>
					(rows || []).map((row) => ({
						value: row.value,
						label: row.label || row.value,
						description: row.description,
					}))
				),
			on_change: (value) => {
				state.project = value || null;
				state.parent_task = null;
				load_parents();
			},
		});
		$project.append(project.$trigger);
	}

	// given people first, then other desk users; typing searches all of them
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
			const first = [...new Set([...state.assigned_to, ...people])];
			return [
				...first.map((user) => person(user, names[user])),
				...found.filter((option) => !first.includes(option.value)),
			];
		});
	// A compact face (a person-plus icon, or the people picked) keeps the row on one line. The
	// picker's own field lies over it, see-through, for keyboard use; it ignores the mouse, as its
	// pills (each with an "x") spill out of the face, so a click on the face opens the list.
	const face = () => {
		if (!state.assigned_to.length) {
			return frappe.ui.button.html({ icon: "user-plus", attrs: { tabindex: "-1" } });
		}
		const avatars = state.assigned_to.map((user) => {
			const { label, image } = person(user);
			return { label, image };
		});
		return $(frappe.ui.button.html({ attrs: { tabindex: "-1" } }))
			.html(frappe.ui.avatar_group.html({ avatars, size: "sm", max: 3 }))
			.prop("outerHTML");
	};
	const $face = $(`<div aria-hidden="true"></div>`).appendTo($assign);
	const show_face = () => $face.html(face());
	let closed_at = 0;
	const assign = new frappe.ui.MultiCombobox({
		value: state.assigned_to.map((user) => person(user)),
		placeholder: __("Assign to"),
		search_placeholder: __("Search people"),
		filterable: false,
		chevron: false,
		options: (query) => (query ? search_users(query) : suggestions()),
		on_change: (values) => {
			state.assigned_to = values;
			show_face();
		},
		on_close: () => (closed_at = Date.now()),
	});
	show_face();
	$assign.css("position", "relative");
	assign.$trigger
		.css({
			position: "absolute",
			inset: 0,
			width: "100%",
			height: "100%",
			opacity: 0,
			pointerEvents: "none",
		})
		.attr({ "aria-label": __("Assign to"), title: __("Assign to") })
		.appendTo($assign);
	// pressing the face while the list is open closes it first, so that click mustn't reopen it
	$face.on("click", () => Date.now() - closed_at > 300 && assign.open());
	// the field is see-through, so keyboard focus shows on the face
	$assign.on("focusin focusout", () => {
		const focused = $assign[0].querySelector(":focus-visible");
		$face.children().css("outline", focused ? "var(--focus-outline-default)" : "");
	});

	// DateRange gives dates for Datetime fields: set only the side whose day changed, keeping its time
	const day = (value) => (value ? String(value).slice(0, 10) : null);
	const moved = (picked, before) =>
		picked && before && String(before).length > 10
			? `${picked} ${String(before).slice(11)}`
			: picked || null;
	// the text last read; a task with one date shows an empty box, which must not clear it
	let read_text = "";
	const read_dates = () => {
		const text = dates.get_input_value();
		if (text === read_text) return;
		read_text = text;
		const [start, end] = dates.get_value() || [];
		if (day(start) !== day(state.exp_start_date)) {
			state.exp_start_date = moved(start, state.exp_start_date);
		}
		if (day(end) !== day(state.exp_end_date)) {
			state.exp_end_date = moved(end, state.exp_end_date);
		}
		// kept times can invert a same-day range; then drop the start's time
		const { exp_start_date: from, exp_end_date: to } = state;
		if (from && to && String(from) > String(to)) state.exp_start_date = day(from);
	};
	// clearing the box fires no `change`, so the dialog also reads it on save
	dialog.read_dates = read_dates;
	const dates = frappe.ui.form.make_control({
		df: {
			fieldtype: "DateRange",
			fieldname: "task_dates",
			placeholder: __("Expected start – end"),
			change: read_dates,
		},
		parent: $dates,
		only_input: true,
		render_input: true,
	});
	// no bottom margin, so it lines up with the buttons
	dates.$wrapper.css("margin-bottom", 0);
	if (state.exp_start_date && state.exp_end_date) {
		dates
			.set_value([day(state.exp_start_date), day(state.exp_end_date)])
			.then(() => (read_text = dates.get_input_value()));
	}

	if ($hours) {
		const hours = frappe.ui.form.make_control({
			df: {
				fieldtype: "Float",
				fieldname: "task_hours",
				placeholder: __("Hours"),
				change: () => (state.expected_time = hours.get_value()),
			},
			parent: $hours,
			only_input: true,
			render_input: true,
		});
		hours.$wrapper.css("margin-bottom", 0);
		hours.set_value(state.expected_time);
		hours.$input.attr({ title: label("expected_time"), "aria-label": label("expected_time") });
	}

	// what already happened on the task
	const notes = [
		task?.act_start_date && __("Started {0}", [frappe.datetime.str_to_user(task.act_start_date)]),
		flt(task?.actual_time) && __("{0} h logged", [flt(task.actual_time, 2)]),
	].filter(Boolean);
	if (notes.length) {
		$(`<div class="mt-2 text-sm text-ink-gray-5"></div>`).text(notes.join(" · ")).appendTo($field);
	}
}

// Saves only what changed in the dialog, on the task as opened, so a concurrent edit is refused.
function save_task(task, values, shown, assigned, assigned_to) {
	const add = assigned_to.filter((user) => !assigned.includes(user));
	const remove = assigned.filter((user) => !assigned_to.includes(user));
	// get_values leaves out cleared fields
	const fields = new Set([...Object.keys(shown), ...Object.keys(values)]);
	const changes = Object.fromEntries(
		[...fields]
			.map((field) => [field, values[field] ?? null])
			.filter(([field, value]) => !frappe.utils.deep_equal(value, shown[field] ?? null))
	);
	const saved = Object.keys(changes).length
		? frappe.xcall("frappe.client.save", { doc: { ...task, ...changes } })
		: Promise.resolve();
	return saved.then(async () => {
		// one at a time: parallel calls deadlock on the task's `_assign`
		if (add.length) {
			await frappe.xcall("frappe.desk.form.assign_to.add", {
				doctype: "Task",
				name: task.name,
				assign_to: add,
				description: values.subject,
			});
		}
		for (const user of remove) {
			await frappe.xcall("frappe.desk.form.assign_to.remove", {
				doctype: "Task",
				name: task.name,
				assign_to: user,
			});
		}
	});
}

// For new tasks opened in their full form: assignees and callback to apply on the first save,
// keyed by local name.
const after_first_save = {};

/** "Edit full form" for a new task: opens `doc` with the dialog's values; the rest waits for its first save. */
erpnext.tasks.open_new_in_full_form = function (doc, values, { assign_to = [], after_insert } = {}) {
	// cleared fields too, as "Create task" saves them
	Object.entries(values).forEach(([fieldname, value]) => {
		doc[fieldname] = is_null(value) ? null : value;
	});
	if (assign_to.length || after_insert) {
		after_first_save[doc.name] = {
			assign_to,
			after_insert,
			// read now: the save clears it before the assignments return
			from_link: Boolean(frappe._from_link),
		};
	}
	doc.__run_link_triggers = false;
	frappe.set_route("Form", "Task", doc.name);
};

frappe.ui.form.on("Task", {
	after_save(frm) {
		const local = Object.keys(after_first_save).find(
			(name) => frappe.model.new_names[name] === frm.doc.name
		);
		if (!local) return;
		const { assign_to, after_insert, from_link } = after_first_save[local];
		delete after_first_save[local];
		// the form is desk's one Task form, which a Link field's opener may show again meanwhile
		const doc = frm.doc;
		// as create_task assigns: assignees validated, and closed on a finished task
		const assigned = assign_to.length
			? frappe
					.xcall(ASSIGN_TASK, { task: doc.name, assign_to })
					.then(() => frm.doc.name === doc.name && frm.reload_doc())
			: Promise.resolve();
		// as desk: the callback gets the task, unless a Link field opened the dialog (the save filled it)
		assigned.catch(() => {}).finally(() => !from_link && after_insert?.(doc));
	},
});

// Task's quick entry: the task dialog, unless desk's own is expected. An app that defines its own
// TaskQuickEntryForm first keeps it.
if (!frappe.ui.form.TaskQuickEntryForm) {
	frappe.ui.form.TaskQuickEntryForm = class TaskQuickEntryForm extends frappe.ui.form.QuickEntryForm {
		setup() {
			return frappe.model.with_doctype(this.doctype).then(() => {
				this.check_quick_entry_doc();
				// desk's own for init callbacks, skip_insert, existing tasks and customised quick entry
				if (
					this.init_callback ||
					this.skip_insert ||
					!this.doc.__islocal ||
					!erpnext.tasks.can_use_dialog()
				) {
					return super.setup();
				}
				// as super.setup() does; open_form_if_not_list reads it
				this.set_meta_and_mandatory_fields();
				erpnext.tasks.open_dialog({
					doc: this.doc,
					on_created: (task) => this.created(task),
					on_full_form: (values, assign_to) => this.full_form(values, assign_to),
				});
				frappe.quick_entry = null;
				return this;
			});
		}

		// as desk after an insert: fill the Link field, run the callback, or open the task
		created(task) {
			this.process_after_insert({ message: task });
			if (frappe.route_hooks.after_save) {
				const route_callback = frappe.route_hooks.after_save;
				delete frappe.route_hooks.after_save;
				route_callback(this);
			}
		}

		full_form(values, assign_to = []) {
			erpnext.tasks.open_new_in_full_form(this.doc, values, {
				assign_to,
				after_insert: this.after_insert,
			});
		}
	};
}
