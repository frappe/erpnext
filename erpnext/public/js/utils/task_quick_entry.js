// The task dialog: Task's quick entry, and the Tasks tab's add and edit dialog.

frappe.provide("erpnext.tasks");

const CREATE_TASK = "erpnext.projects.doctype.project.project_tasks.create_task";
const UPDATE_TASK = "erpnext.projects.doctype.project.project_tasks.update_task";
// a task in one of these takes no subtasks, as create_task and update_task refuse them
const FINISHED_STATUSES = ["Completed", "Cancelled", "Template"];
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

const PRIORITY_ICONS = erpnext.tasks.PRIORITY_ICONS;

/** Whether the task dialog shows Task's `fieldname`: one the site hasn't hidden, and the user can read. */
erpnext.tasks.shows_field = function (fieldname) {
	const df = frappe.meta.get_docfield("Task", fieldname);
	return Boolean(df) && !cint(df.hidden) && frappe.perm.has_perm("Task", df.permlevel || 0, "read");
};

/**
 * Whether the user can change Task's `fieldname` in the task dialog: a field the site hasn't made
 * read only, at a permission level they can write (on `task`, when editing). Anything else the save
 * would quietly put back, so the dialog shows it disabled.
 */
erpnext.tasks.edits_field = function (fieldname, task) {
	const df = frappe.meta.get_docfield("Task", fieldname);
	if (!df || cint(df.read_only)) return false;
	const level = df.permlevel || 0;
	// a new task's own level is the user's to fill, as they can create it
	if (!task && !level) return true;
	return frappe.perm.has_perm("Task", level, "write", task || undefined);
};

// Task's quick entry fields, picked as desk picks them
const quick_entry_fields = () =>
	frappe
		.get_meta("Task")
		.fields.filter(
			(df) =>
				(df.reqd || df.allow_in_quick_entry) &&
				!df.read_only &&
				!df.is_virtual &&
				df.fieldtype !== "Tab Break"
		);

// fields made mandatory or added to quick entry beyond the dialog's own, in the form's order
const extra_fields = () =>
	quick_entry_fields().filter(
		(df) => !DIALOG_FIELDS.includes(df.fieldname) && !frappe.model.layout_fields.includes(df.fieldtype)
	);

/**
 * Whether the dialog can stand in for Task's quick entry: desk opens the full form instead when quick
 * entry is off, has a table, or asks for the name. Needs Task's meta.
 */
erpnext.tasks.can_use_dialog = function () {
	const meta = frappe.get_meta("Task");
	return (
		Boolean(meta) &&
		cint(meta.quick_entry) === 1 &&
		(meta.autoname || "").toLowerCase() !== "prompt" &&
		!quick_entry_fields().some((df) => df.fieldtype === "Table")
	);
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
 * @param {boolean} [opts.subtasks] For a task in a project: adds Subtasks, which lists an existing
 *   task's subtasks and adds new ones (see task_subtasks.js), and puts the project and parent tasks
 *   in the title.
 * @param {boolean} [opts.wide] Wide enough for the description's toolbar on one line.
 * @param {function} [opts.on_open_task] With `subtasks`: the title's parent tasks and the listed
 *   subtasks open with it, called with the task's name.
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
	subtasks = false,
	wide = false,
	on_open_task,
} = {}) {
	const is_new = !task;
	const with_subtasks =
		subtasks && (is_new ? fixed_project && Boolean(doc.project) : Boolean(task.project));
	// a finished task takes no new subtasks, as create_task and update_task refuse them, and they
	// need a user who can create tasks
	const takes_subtasks = (status) => frappe.model.can_create("Task") && !FINISHED_STATUSES.includes(status);
	// set by the Subtasks list, and for a given parent task; a parent that isn't a group becomes one
	const tree = {
		subtasks: [],
		parent_subject: null,
		parent_is_group: true,
		parent_has_logged_time: false,
	};
	const label = (fieldname) => __(frappe.meta.get_label("Task", fieldname));
	// as the site sets it, for the subject and its subtasks' titles; a Data field's default otherwise
	const subject_length = frappe.meta.get_docfield("Task", "subject")?.length || 140;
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
	// a new task's mandatory fields show below the properties, the rest in a folded section
	const extras = is_new ? extra_fields().map((df) => ({ ...df })) : [];
	const extra_names = extras.map((df) => df.fieldname);
	const required = extras.filter((df) => df.reqd);
	const optional = extras.filter((df) => !df.reqd);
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
						!extra_names.includes(fieldname) &&
						!Array.isArray(value) &&
						!is_null(value)
				)
		  )
		: {};

	const dialog = new frappe.ui.Dialog({
		title: is_new ? __("New task") : task.name,
		size: "large",
		fields: [
			{
				fieldname: "subject",
				fieldtype: "Data",
				label: label("subject"),
				length: subject_length,
				reqd: 1,
			},
			{
				fieldname: "description",
				fieldtype: "Text Editor",
				label: label("description"),
				max_height: "16rem",
				hidden: !erpnext.tasks.shows_field("description"),
				read_only: !erpnext.tasks.edits_field("description", task),
			},
			{ fieldname: "properties", fieldtype: "HTML" },
			...required,
			// last, so a growing list moves none of the task's own fields
			...(with_subtasks ? [{ fieldname: "subtasks", fieldtype: "HTML" }] : []),
			...(optional.length
				? [
						{
							fieldname: "more_fields_section",
							fieldtype: "Section Break",
							label: __("More fields"),
							collapsible: 1,
						},
						...optional,
				  ]
				: []),
		],
		primary_action_label: is_new ? __("Create task") : __("Save"),
		primary_action: (dialog_values) => {
			dialog.read_dates();
			const { subject, description } = dialog_values;
			const { assigned_to, ...properties } = state;
			const extra_values = Object.fromEntries(
				extra_names.filter((name) => name in dialog_values).map((name) => [name, dialog_values[name]])
			);
			const values = { ...extra_values, subject, description, ...properties };
			// Task refuses a subtask ending after its parent, so say which ones before saving
			if (warn_late_subtasks(tree.subtasks, values.exp_end_date)) return;
			if (is_new) {
				const create = () => insert({ ...carried, ...values }, assigned_to, tree);
				run(() =>
					makes_parent_group() && tree.parent_has_logged_time ? confirm_group(create) : create()
				);
				return;
			}
			const done = () =>
				save_task(task, values, dialog.shown_values, assigned, assigned_to, tree.subtasks).then(
					() => {
						dialog.hide();
						frappe.show_alert({
							message: updated_message(tree.subtasks.length),
							indicator: "green",
						});
						on_saved?.();
					}
				);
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
	// Each open makes a new dialog, so a closed one leaves the page, as desk's quick entry does. Its
	// calendars go too: AirDatepicker listens on window even once its input is gone.
	const date_controls = dialog.fields_list.filter((field) => field.set_datepicker);
	dialog.on("hidden", () => {
		for (const control of date_controls) {
			if (control.datepicker) frappe.ui.form.release_datepicker(control);
		}
		dialog.$wrapper.remove();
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

	function insert(values, assigned_to, { subtasks }) {
		if (is_empty_html(values.description)) delete values.description;
		const made_group = makes_parent_group() && tree.parent_subject;
		return frappe
			.xcall(CREATE_TASK, { task: values, assign_to: assigned_to, subtasks })
			.then((created) => {
				dialog.hide();
				frappe.show_alert({
					message: created_message(subtasks.length, made_group),
					indicator: "green",
				});
				on_created?.(created);
			});
	}

	// once a task is a group, the timesheet's task picker leaves it out
	function confirm_group(create) {
		return new Promise((resolve, reject) =>
			frappe.confirm(
				__(
					"Time is logged on “{0}”. Putting this task under it makes it a parent task, and no more time can be logged on it. Continue?",
					[frappe.utils.escape_html(tree.parent_subject)]
				),
				() => create().then(resolve, reject),
				resolve
			)
		);
	}

	// closes the dialog and goes elsewhere, asking first when that would lose what was typed or picked
	const leave = (question, go) => {
		const close_and_go = () => {
			dialog.hide();
			go();
		};
		if (has_changes()) frappe.confirm(question, close_and_go);
		else close_and_go();
	};
	const open_other_task =
		on_open_task &&
		((name) => leave(__("Discard your changes and open this task?"), () => on_open_task(name)));

	// whether leaving the dialog would lose something typed or picked in it
	function has_changes() {
		if (tree.subtasks.length) return true;
		dialog.read_dates();
		const { subject, description } = dialog.get_values(true) || {};
		if (is_new) return Boolean(subject?.trim()) || !is_empty_html(description);
		const { assigned_to, ...properties } = state;
		const values = { subject, description, ...properties };
		const shown = dialog.shown_values || {};
		return (
			Object.keys(values).some(
				(field) => !frappe.utils.deep_equal(values[field] ?? null, shown[field] ?? null)
			) || !frappe.utils.deep_equal([...assigned_to].sort(), [...assigned].sort())
		);
	}

	// an ordinary task chosen as parent becomes a group on save
	const makes_parent_group = () => Boolean(state.parent_task && !tree.parent_is_group);
	// the full form can't take subtasks, or a parent that isn't a group yet
	const uses_tree = () => tree.subtasks.length || makes_parent_group();
	// an edit's "Open full form" would leave its new subtasks behind too
	const tree_changed = () =>
		(on_full_form || !is_new) && dialog.get_secondary_btn().toggleClass("hide", Boolean(uses_tree()));

	// the title becomes project / parent tasks / this task; the parent comes from the opener, such
	// as a row's "+", and is changed in the full form
	if (with_subtasks) {
		erpnext.tasks.make_task_breadcrumb(dialog, {
			project: is_new ? doc.project : task.project,
			parent_task: is_new ? state.parent_task : task.parent_task,
			current: (has_parent) => (!is_new ? task.name : has_parent ? __("New subtask") : __("New task")),
			open_task: open_other_task,
		});
	}
	// a given parent that isn't a group yet becomes one on save
	if (with_subtasks && is_new && state.parent_task) {
		frappe.db
			.get_value("Task", state.parent_task, ["subject", "is_group", "actual_time"])
			.then(({ message }) => {
				if (!message) return;
				Object.assign(tree, {
					parent_subject: message.subject || state.parent_task,
					parent_is_group: Boolean(message.is_group),
					parent_has_logged_time: Boolean(flt(message.actual_time)),
				});
				tree_changed();
			});
	}

	make_properties(dialog, state, date_controls, {
		statuses,
		priority_df,
		task,
		fixed_project,
		people,
		label,
		parent_menu: !with_subtasks,
		on_status: (status) => subtasks_list?.set_can_add(takes_subtasks(status)),
	});
	let subtasks_list = null;
	if (with_subtasks) {
		const priorities = priority_df.options.split("\n").filter(Boolean);
		subtasks_list = erpnext.tasks.make_subtasks(dialog.get_field("subtasks").$wrapper, {
			parent_task: task?.name,
			has_subtasks: Boolean(task?.is_group),
			// as the picked status allows, as a board's Cancelled column opens the dialog
			can_add: takes_subtasks(state.status),
			people,
			priorities,
			// as a new task starts: the field's default, else its first option
			default_priority: priority_df.default || priorities[0] || null,
			subject_length,
			open_task: open_other_task,
			leave,
			on_change: (subtasks) => {
				tree.subtasks = subtasks;
				tree_changed();
			},
		});
		date_controls.push(subtasks_list.dates_control);
	}
	if (required.length) dialog.get_field("properties").$wrapper.addClass("mb-4");
	dialog.get_field("description").$wrapper.addClass("task-description");

	dialog
		.set_values({
			// the opening page's values for the extra fields; the rest keep their defaults
			...Object.fromEntries(
				extra_names.filter((name) => !is_null(doc[name])).map((name) => [name, doc[name]])
			),
			subject: task ? task.subject : doc.subject,
			description: task ? task.description : doc.description,
		})
		.then(() => {
			// what edits are compared against
			const { subject, description } = dialog.get_values(true);
			const { assigned_to, ...properties } = state;
			dialog.shown_values = { subject, description, ...properties };
		});

	if (wide) dialog.$wrapper.find(".modal-dialog").addClass("task-dialog-wide");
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

/** Warns about the subtasks that end after the task's `end_date`; returns whether there are any. */
function warn_late_subtasks(subtasks, end_date) {
	const day = (value) => String(value || "").slice(0, 10);
	const ends_late = (row) => row.exp_end_date && day(row.exp_end_date) > day(end_date);
	const late = end_date ? subtasks.filter(ends_late) : [];
	if (!late.length) return false;

	const to_user = (value) => frappe.datetime.str_to_user(day(value));
	const rows = late
		.map((row) => `<li>${frappe.utils.escape_html(row.subject)}: ${to_user(row.exp_end_date)}</li>`)
		.join("");
	frappe.msgprint({
		title: __("Subtasks end too late"),
		indicator: "orange",
		message: `${__(
			"These subtasks end after {0}, this task's Expected End Date. Move their dates or this task's.",
			[to_user(end_date)]
		)}<ul class="mt-2 mb-0">${rows}</ul>`,
	});
	return true;
}

function updated_message(count) {
	if (!count) return __("Task updated");
	return count === 1 ? __("Task updated with 1 subtask") : __("Task updated with {0} subtasks", [count]);
}

// show_alert takes HTML
function created_message(count, made_group) {
	const subtasks = count === 1 ? __("1 subtask") : __("{0} subtasks", [count]);
	const parent = frappe.utils.escape_html(made_group || "");
	if (made_group && count)
		return __("Task created with {0} under “{1}”, now a parent task", [subtasks, parent]);
	if (made_group) return __("Task created under “{0}”, now a parent task", [parent]);
	if (count) return __("Task created with {0}", [subtasks]);
	return __("Task created");
}

// The dialog's row of property buttons; each writes into `state`
function make_properties(
	dialog,
	state,
	date_controls,
	{ statuses, priority_df, task, fixed_project, people, label, parent_menu, on_status }
) {
	const $field = dialog.get_field("properties").$wrapper.empty();
	const $row = $(`<div class="flex flex-wrap items-center gap-2"></div>`).appendTo($field);
	const slot = (css_class = "") => $(`<div class="${css_class}"></div>`).appendTo($row);
	// a field the site hides gets no button, one the user can't change a disabled one; its value stays
	// as the task has it, or its default
	const shows = erpnext.tasks.shows_field;
	const edits = (fieldname) => erpnext.tasks.edits_field(fieldname, task);
	const $project = !task && !fixed_project && shows("project") ? slot("task-property-wide") : null;
	const $status = shows("status") ? slot() : null;
	const $priority = shows("priority") ? slot() : null;
	const $parent = parent_menu && shows("parent_task") ? slot() : null;
	const $dates = shows("exp_start_date") && shows("exp_end_date") ? slot("task-property-wide") : null;
	const $hours = task && shows("expected_time") ? slot("task-property-hours") : null;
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

	const menu = ($slot, fieldname, button, options) => {
		const dropdown = new frappe.ui.Dropdown({
			button: { size: "sm", icon_right: "chevron-down", ...button, disabled: !edits(fieldname) },
			options,
		});
		$slot.empty().append(dropdown.$trigger);
	};
	const pick = (fieldname, value) => () => {
		state[fieldname] = value;
		render();
		if (fieldname === "status") on_status?.(value);
	};
	const parent_label = (name) => {
		const parent = parents.find((row) => row.name === name);
		return parent ? parent.subject || parent.name : name;
	};
	function render() {
		if ($status) render_status();
		if ($priority) render_priority();
		if ($parent) render_parent();
	}

	function render_status() {
		menu(
			$status,
			"status",
			{ label: __(state.status), icon: "circle-dot" },
			statuses.map((value) => ({
				label: __(value),
				selected: value === state.status,
				onclick: pick("status", value),
			}))
		);
	}

	function render_priority() {
		menu(
			$priority,
			"priority",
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
	}

	// new tasks only, outside a project's Tasks tab
	function render_parent() {
		const has_parent = !task && (parents.length || state.parent_task);
		// hidden, so it leaves no gap
		$parent.empty().toggle(Boolean(has_parent));
		if (has_parent) {
			menu(
				$parent,
				"parent_task",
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
	if ($parent) load_parents();

	if ($project) {
		const project = new frappe.ui.Combobox({
			value: state.project,
			placeholder: label("project"),
			search_placeholder: __("Search projects"),
			filterable: false,
			disabled: !edits("project"),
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

	erpnext.tasks.make_assignee_picker($assign, {
		value: state.assigned_to,
		people,
		label: __("Assign to"),
		on_change: (values) => (state.assigned_to = values),
	});

	// with no dates shown, there's nothing to read
	dialog.read_dates = $dates
		? make_dates($dates, state, edits("exp_start_date") && edits("exp_end_date"), date_controls)
		: () => {};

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
		hours.$wrapper.addClass("mb-0");
		hours.$input.prop("disabled", !edits("expected_time"));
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

/**
 * The dates box in the property buttons, writing into `state`. Returns its reader: clearing the box
 * fires no `change`, so the dialog also reads it on save.
 */
function make_dates($dates, state, editable, date_controls) {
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
	date_controls.push(dates);
	// no bottom margin, so it lines up with the buttons
	dates.$wrapper.addClass("mb-0");
	dates.$input.prop("disabled", !editable);
	if (state.exp_start_date && state.exp_end_date) {
		dates
			.set_value([day(state.exp_start_date), day(state.exp_end_date)])
			.then(() => (read_text = dates.get_input_value()));
	}
	return read_dates;
}

// Saves only what changed in the dialog, on the task as opened, so a concurrent edit is refused.
function save_task(task, values, shown, assigned, assigned_to, subtasks = []) {
	const add = assigned_to.filter((user) => !assigned.includes(user));
	const remove = assigned.filter((user) => !assigned_to.includes(user));
	// get_values leaves out cleared fields
	const fields = new Set([...Object.keys(shown), ...Object.keys(values)]);
	const changes = Object.fromEntries(
		[...fields]
			.map((field) => [field, values[field] ?? null])
			.filter(([field, value]) => !frappe.utils.deep_equal(value, shown[field] ?? null))
	);
	// with new subtasks, in one request with the edit
	const saved = subtasks.length
		? frappe.xcall(UPDATE_TASK, { task: { ...task, ...changes }, subtasks })
		: Object.keys(changes).length
		? frappe.db.set_value("Task", task.name, { ...task, ...changes })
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
				// desk's own for init callbacks, skip_insert, existing tasks and a quick entry it can't show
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
