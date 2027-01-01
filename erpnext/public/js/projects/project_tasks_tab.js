// The Project form's Tasks tab: a desk toolbar over the list (a Vue island), the project's Kanban board
// or its Gantt chart.

const TASK_LIST = "erpnext.projects.doctype.project.project_tasks.get_project_task_list";
const PROJECT_BOARD = "erpnext.projects.doctype.project.project.create_kanban_board_if_not_exists";
// list grouping; none by default
const GROUPS = {
	none: { label: () => __("None"), menu: () => __("No grouping"), icon: "list" },
	status: { label: () => __("Status"), menu: () => __("Status"), icon: "circle-dot" },
	parent: { label: () => __("Parent task"), menu: () => __("Parent task"), icon: "list-tree" },
};

frappe.ui.form.on("Project", {
	refresh(frm) {
		frm.tasks_tab ??= new erpnext.ProjectTasksTab(frm);
		frm.tasks_tab.refresh();
	},
	on_tab_change(frm) {
		frm.tasks_tab?.show();
	},
});

erpnext.ProjectTasksTab = class ProjectTasksTab {
	constructor(frm) {
		this.frm = frm;
		this.project = null;
		this.view = "list";
		this.tasks = null;
		this.failed = false;
		this.search = "";
		this.group_by = "none";
		// the board's swimlane field, or null
		this.lanes = null;
		this.board = null;
		this.gantt = null;
		// drops late replies for an earlier load or project
		this.load_seq = 0;
		// the last load whose reply has come back
		this.loaded_seq = 0;
		this.board_seq = 0;
		this.gantt_seq = 0;
		// events from the island's shadow root
		$(frm.wrapper).on("tasks-clear-search", () => this.set_search(""));
		// a row edit: its new values, or none when the list must reload
		$(frm.wrapper).on("tasks-changed", (event) => {
			const { name, values } = event.originalEvent?.detail || {};
			values ? this.patch(name, values) : this.load();
		});
	}

	// another project opened, or a task changed in a dialog
	refresh() {
		const { frm } = this;
		const can_read = frappe.model.can_read("Task");
		const shown = can_read && !frm.is_new();

		// each project opens on the plain list
		const project = frm.is_new() ? null : frm.doc.name;
		if (this.project !== project) {
			this.project = project;
			this.view = "list";
			this.group_by = "none";
			this.tasks = null;
			this.failed = false;
			this.search = "";
			this.lanes = null;
			this.destroy_board();
			this.destroy_gantt();
		}

		frm.toggle_display("tasks_toolbar", shown);
		// a new project shows the list's "save first" message
		frm.toggle_display("tasks_list", can_read && this.view === "list");
		frm.toggle_display("tasks_board", shown && this.view === "board");
		frm.toggle_display("tasks_gantt", shown && this.view === "gantt");
		if (!shown) return;

		this.render_toolbar();
		this.push();
		this.show();
	}

	get is_active() {
		return this.frm.get_active_tab?.()?.df?.fieldname === "tasks_tab";
	}

	// tasks can change elsewhere, so each visit reloads
	show() {
		if (!this.is_active) return;
		if (this.view === "board") this.show_board();
		else if (this.view === "gantt") this.show_gantt();
		else this.load();
	}

	// after a change made outside the tab, such as in its dialog
	reload() {
		if (this.view === "board") this.board?.refresh();
		else if (this.view === "gantt") this.gantt?.refresh();
		else this.load();
	}

	set_view(view) {
		if (view === this.view) return;
		this.view = view;
		this.frm.toggle_display("tasks_list", view === "list");
		this.frm.toggle_display("tasks_board", view === "board");
		this.frm.toggle_display("tasks_gantt", view === "gantt");
		this.render_toolbar();
		this.show();
	}

	// --- list ---

	load() {
		const project = this.frm.doc.name;
		if (!project || this.frm.is_new()) return Promise.resolve();
		const seq = ++this.load_seq;
		return frappe.xcall(TASK_LIST, { project }, "GET").then(
			(tasks) => {
				if (seq !== this.load_seq || project !== this.project) return;
				this.loaded_seq = seq;
				this.tasks = tasks;
				this.failed = false;
				this.push();
			},
			() => {
				if (seq !== this.load_seq || project !== this.project) return;
				this.loaded_seq = seq;
				this.failed = true;
				this.push();
			}
		);
	}

	// updates one row without a reload; while a load is pending, its older reply would undo the
	// edit, so load again instead
	patch(name, values) {
		const pending = this.loaded_seq !== this.load_seq;
		if (pending || !this.tasks?.tasks.some((task) => task.name === name)) return this.load();
		this.tasks = {
			...this.tasks,
			tasks: this.tasks.tasks.map((task) => (task.name === name ? { ...task, ...values } : task)),
		};
		this.push();
	}

	// the island merges these into its props
	push() {
		this.frm.get_field("tasks_list")?.island?.update({
			tasks: this.tasks,
			failed: this.failed,
			search: this.search,
			group_by: this.group_by,
		});
	}

	set_group_by(group_by) {
		this.group_by = group_by;
		this.render_group_menu();
		this.push();
	}

	// --- board ---

	async show_board() {
		if (this.board) {
			this.board.refresh();
			return;
		}
		const project = this.project;
		const seq = ++this.board_seq;
		const $wrapper = this.frm.get_field("tasks_board").$wrapper;
		let board_name;
		try {
			[board_name] = await Promise.all([
				frappe.xcall(PROJECT_BOARD, { project }),
				// with its stylesheet, as desk's Kanban view loads it
				frappe.require([
					"kanban.bundle.js",
					frappe.utils.is_rtl() ? "rtl_kanban.bundle.css" : "kanban.bundle.css",
				]),
			]);
		} catch (error) {
			// desk has shown the server's message
			if (seq === this.board_seq) {
				$wrapper.empty().append(
					frappe.ui.empty_state({
						icon: "circle-alert",
						title: __("Could not load the board"),
					})
				);
			}
			return;
		}
		// another project, or the list, opened meanwhile
		if (seq !== this.board_seq || project !== this.project || this.view !== "board") return;

		$wrapper.empty();
		const $container = $(`<div class="project-tasks-board"></div>`).appendTo($wrapper);
		this.board = new frappe.views.KanbanV2Embed({
			container: $container[0],
			board_name,
			filters: [["Task", "project", "=", project]],
		});
		// a column's "Add Task" opens the tab's dialog, filled as desk's is (column, then "=" filters),
		// so the Project stays open
		this.board.add_document = (column) => {
			const values = { [this.board.field_name]: column };
			for (const [doctype, fieldname, operator, value] of this.board.get_effective_filters()) {
				if (operator === "=" && doctype === "Task") values[fieldname] = value;
			}
			this.frm.events.new_task(this.frm, values);
		};
		this.board_filters();
		await this.board.ready;
		if (seq !== this.board_seq) return;
		if (this.lanes) await this.board.set_group_by(this.lanes);
		// swimlane fields are known once it has loaded
		this.render_group_menu();
	}

	destroy_board() {
		this.board_seq++;
		this.board?.destroy();
		this.board = null;
		this.frm.get_field("tasks_board")?.$wrapper.empty();
	}

	board_filters() {
		const text = this.search.trim();
		this.board?.set_filters(text ? [["Task", "subject", "like", `%${text}%`]] : []);
	}

	set_lanes(fieldname) {
		this.lanes = fieldname;
		this.board?.set_group_by(fieldname);
		this.render_group_menu();
	}

	// --- gantt ---

	async show_gantt() {
		if (this.gantt) {
			this.gantt.refresh();
			return;
		}
		const project = this.project;
		const seq = ++this.gantt_seq;
		const $wrapper = this.frm.get_field("tasks_gantt").$wrapper;
		try {
			await Promise.all([
				// its calendar settings: the date fields and what each status means
				frappe.model.with_doctype("Task"),
				frappe.require([
					"gantt.bundle.js",
					frappe.utils.is_rtl() ? "rtl_gantt.bundle.css" : "gantt.bundle.css",
				]),
			]);
		} catch (error) {
			if (seq === this.gantt_seq) {
				$wrapper.empty().append(
					frappe.ui.empty_state({
						icon: "circle-alert",
						title: __("Could not load the Gantt chart"),
					})
				);
			}
			return;
		}
		// another project, or another view, opened meanwhile
		if (seq !== this.gantt_seq || project !== this.project || this.view !== "gantt") return;

		$wrapper.empty();
		const $container = $(`<div class="project-tasks-gantt"></div>`).appendTo($wrapper);
		// a task opens in the tab's dialog, so the Project stays open
		this.gantt = new frappe.views.GanttEmbed({
			container: $container[0],
			doctype: "Task",
			filters: [["Task", "project", "=", project]],
			on_open: (name) => this.frm.events.open_task(this.frm, name),
			// a day picked on the chart; the dialog shows dates as a range, so it ends that day
			on_add: (values) =>
				this.frm.events.new_task(this.frm, {
					...values,
					exp_end_date: values.exp_end_date || values.exp_start_date,
				}),
			on_filter: () => this.search_box?.$input.trigger("focus"),
		});
		this.gantt_filters();
		await this.gantt.ready;
		// it keeps the grouping picked last time
		if (seq === this.gantt_seq) this.render_group_menu();
	}

	destroy_gantt() {
		this.gantt_seq++;
		this.gantt?.destroy();
		this.gantt = null;
		this.frm.get_field("tasks_gantt")?.$wrapper.empty();
	}

	gantt_filters() {
		const text = this.search.trim();
		this.gantt?.set_filters(text ? [["Task", "subject", "like", `%${text}%`]] : []);
	}

	gantt_dropdown() {
		const current = this.gantt?.group_field || null;
		// the fields a Gantt suggests first, as its own Group button does; all tasks here share a project
		const fields = (frappe.views.GanttView.get_groupable_fields?.("Task") || []).filter(
			(field) => field.suggested && field.fieldname !== "project"
		);
		const label = fields.find((field) => field.fieldname === current)?.label;
		const set = (fieldname) => this.gantt?.set_group_by(fieldname).then(() => this.render_group_menu());
		return new frappe.ui.Dropdown({
			button: { label: __("Group: {0}", [label || __("None")]), icon: "rows-3" },
			options: [
				{ label: __("No grouping"), icon: "list-tree", selected: !current, onclick: () => set(null) },
				...fields.map((field) => ({
					label: field.label,
					icon: field.icon,
					selected: field.fieldname === current,
					onclick: () => set(field.fieldname),
				})),
			],
		});
	}

	// --- toolbar ---

	set_search(text) {
		// the search box also reports on Enter and on blur, with the text it already reported
		if (text === this.search) return;
		this.search = text;
		if (this.search_box && this.search_box.get_input_value() !== text) this.search_box.set_input(text);
		this.push();
		this.board_filters();
		this.gantt_filters();
	}

	// list and gantt: grouping; board: swimlanes
	render_group_menu() {
		const dropdown =
			this.view === "board"
				? this.lanes_dropdown()
				: this.view === "gantt"
				? this.gantt_dropdown()
				: new frappe.ui.Dropdown({
						button: {
							label: __("Group: {0}", [GROUPS[this.group_by].label()]),
							icon: "rows-3",
						},
						options: Object.entries(GROUPS).map(([value, group]) => ({
							label: group.menu(),
							icon: group.icon,
							selected: value === this.group_by,
							onclick: () => this.set_group_by(value),
						})),
				  });
		this.$group.empty().append(dropdown.$trigger);
	}

	lanes_dropdown() {
		const fields = this.board?.group_by_options || [];
		const current = fields.find((field) => field.fieldname === this.lanes);
		return new frappe.ui.Dropdown({
			button: {
				label: __("Swimlanes: {0}", [current ? current.label : __("None")]),
				icon: "rows-3",
			},
			options: [
				{
					label: __("No swimlanes"),
					icon: "columns-3",
					selected: !current,
					onclick: () => this.set_lanes(null),
				},
				...fields.map((field) => ({
					label: field.label,
					selected: field.fieldname === this.lanes,
					onclick: () => this.set_lanes(field.fieldname),
				})),
			],
		});
	}

	render_toolbar() {
		const $wrapper = this.frm.get_field("tasks_toolbar").$wrapper;
		if (!this.$toolbar || !$.contains(document, this.$toolbar[0])) {
			this.$toolbar = $(`<div class="flex flex-wrap items-center gap-2 pb-3"></div>`).appendTo(
				$wrapper.empty()
			);
			this.search_box = frappe.ui.form.make_control({
				df: {
					fieldtype: "Data",
					fieldname: "task_search",
					placeholder: __("Search tasks"),
					change: () => this.set_search(this.search_box.get_input_value()),
				},
				parent: $(`<div class="project-tasks-search"></div>`).appendTo(this.$toolbar),
				only_input: true,
				render_input: true,
			});
			this.search_box.$wrapper.addClass("mb-0");
			this.search_box.$input.attr("aria-label", __("Search tasks"));
			this.$group = $(`<div></div>`).appendTo(this.$toolbar);
			this.$actions = $(
				`<div class="flex flex-wrap items-center justify-end gap-2 ms-auto"></div>`
			).appendTo(this.$toolbar);
		}
		this.search_box.set_input(this.search);
		this.render_group_menu();

		this.$actions.empty();
		if (this.view === "board") {
			frappe.ui
				.button({
					icon: "settings-2",
					variant: "ghost",
					tooltip: __("Board settings"),
					onclick: () => this.board?.open_settings(),
				})
				.appendTo(this.$actions);
		} else if (this.view === "gantt") {
			const $settings = frappe.ui
				.button({
					icon: "settings-2",
					variant: "ghost",
					tooltip: __("Gantt settings"),
				})
				.appendTo(this.$actions);
			new frappe.ui.Popover({
				trigger: $settings,
				align: "end",
				content: () => this.gantt?.footer_settings() || "",
			});
		}
		new frappe.ui.TabButtons({
			label: __("View"),
			value: this.view,
			options: [
				{ label: __("List"), value: "list", icon_left: "list" },
				{ label: __("Board"), value: "board", icon_left: "square-kanban" },
				{ label: __("Gantt"), value: "gantt", icon_left: "chart-gantt" },
			],
			on_change: (view) => this.set_view(view),
		}).$el.appendTo(this.$actions);
		if (frappe.model.can_create("Task")) {
			frappe.ui
				.button({
					label: __("Add task"),
					icon: "plus",
					onclick: () => this.frm.events.new_task(this.frm),
				})
				.appendTo(this.$actions);
		}
	}
};
