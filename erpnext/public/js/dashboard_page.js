frappe.provide("erpnext");

erpnext.DashboardPage = class DashboardPage {
	static week_range() {
		return {
			fieldname: "weeks",
			label: __("Period"),
			default: "13",
			options: [
				{ label: __("Last 13 Weeks"), value: "13" },
				{ label: __("Last 8 Weeks"), value: "8" },
				{ label: __("Last 4 Weeks"), value: "4" },
			],
		};
	}

	constructor(wrapper, View) {
		this.View = View;
		this.page = frappe.ui.make_app_page({ parent: wrapper, title: View.title, single_column: true });
		this.charts = [];
		this.seq = 0;
		this.$body = $('<div class="erpnext-dashboard">').appendTo(this.page.main);
		this.view = new View(this);
		this.make_filters();
		this.page.set_secondary_action(__("Refresh"), () => this.load(), "refresh-cw");
		this.view.setup_actions?.(this.page);
		this.load();
	}

	make_filters() {
		this.company_field = this.page.add_field({
			fieldtype: "Link",
			fieldname: "company",
			options: "Company",
			label: __("Company"),
			default: frappe.defaults.get_user_default("Company"),
			reqd: 1,
			change: () => this.load(),
		});
		const range = this.View.range;
		this.range_field = this.page.add_field({
			fieldtype: "Select",
			fieldname: range.fieldname,
			label: range.label,
			options: range.options,
			default: range.default,
			change: () => this.load(),
		});
	}

	get company() {
		return this.company_field.get_value();
	}

	get range() {
		return cint(this.range_field.get_value());
	}

	async load() {
		if (!this.company) return;
		const token = ++this.seq;
		try {
			await frappe.require([
				"desk_charts.bundle.js",
				"desk_charts.bundle.css",
				"embedded_list.bundle.js",
			]);
			if (token === this.seq) this.set_loading();
			const data = await frappe.xcall(
				this.View.method,
				{ company: this.company, [this.View.range.fieldname]: this.range },
				"GET"
			);
			if (token === this.seq) this.render(data);
		} catch (error) {
			if (token === this.seq) this.render_error();
		}
	}

	render(data) {
		this.loaded = true;
		this.currency = data.currency;
		this.clear();
		this.view.render(data);
	}

	set_loading() {
		if (this.loaded) {
			this.$body.addClass("ed-loading").attr("aria-busy", "true");
			return;
		}
		this.clear();
		for (const labels of this.View.card_rows) {
			this.cards(labels.map((label) => ({ label, loading: true })));
		}
		const $grid = this.grid();
		for (let index = 0; index < 4; index++) {
			this.panel($grid, { wide: index % 3 === 0 }).append(
				frappe.ui.skeleton({ width: "100%", height: "240px" })
			);
		}
	}

	render_error() {
		this.clear();
		this.$body.append(
			frappe.ui.empty_state({
				icon: "triangle-alert",
				title: __("Could not load the dashboard"),
				actions: [{ label: __("Try Again"), icon: "refresh-cw", onclick: () => this.load() }],
			})
		);
	}

	clear() {
		this.charts.forEach((chart) => chart.destroy());
		this.charts = [];
		this.$body.empty().removeClass("ed-loading").removeAttr("aria-busy");
	}

	cards(items) {
		return frappe.ui.stat_cards({ items }).addClass("ed-cards").appendTo(this.$body);
	}

	grid() {
		return $('<div class="ed-grid">').appendTo(this.$body);
	}

	panel($grid, { title, subtitle, wide, full, action } = {}) {
		const $panel = $('<div class="ed-panel">')
			.toggleClass("ed-wide", !!wide)
			.toggleClass("ed-full", !!full)
			.appendTo($grid);
		if (!title) return $panel;

		const $head = $('<div class="ed-head">').appendTo($panel);
		const $text = $("<div>").appendTo($head);
		$('<div class="ed-title">').text(title).appendTo($text);
		if (subtitle) $('<div class="ed-subtitle">').text(subtitle).appendTo($text);
		if (action) $('<div class="ed-action">').append(action).appendTo($head);
		return $panel;
	}

	chart($panel, config, height = 260) {
		const $chart = $('<div class="ed-chart">').appendTo($panel);
		this.charts.push(frappe.ui.chart($chart, { height, ...config }));
	}

	empty($panel, title, icon = "inbox") {
		$panel.append(frappe.ui.empty_state({ icon, title, css_class: "ed-empty" }));
	}

	list($panel, { columns, rows, empty_message }) {
		const list = new frappe.ui.EmbeddedList({
			wrapper: $('<div class="ed-list">').appendTo($panel),
			show_search: false,
			page_size: 10,
			columns,
			empty_message,
			get_data: () => Promise.resolve(rows),
		});
		list.refresh();
	}

	link_column(label, doctype, fieldname = "name") {
		return {
			label,
			fieldname,
			type: "link",
			route: (row) => ["Form", doctype, row[fieldname]],
		};
	}

	detail_column(label, doctype, fieldname, detail) {
		return {
			label,
			render: (row) =>
				`${frappe.utils.get_form_link(doctype, row[fieldname], true)}
				<div class="ed-detail">${frappe.utils.escape_html(detail(row))}</div>`,
		};
	}

	format_date(value) {
		return frappe.datetime.str_to_user(String(value).split(" ")[0]);
	}

	date_column(label, fieldname) {
		return {
			label,
			render: (row) =>
				`<span class="ed-date">${frappe.datetime.str_to_user(
					String(row[fieldname]).split(" ")[0]
				)}</span>`,
		};
	}

	number_column(label, render) {
		return { label, align: "right", render: (row) => frappe.utils.escape_html(render(row)) };
	}

	report_button(label, report, filters = {}) {
		return this.route_button(label, () => {
			frappe.route_options = { company: this.company, ...filters };
			frappe.set_route("query-report", report);
		});
	}

	list_button(label, doctype, filters = {}) {
		return this.route_button(label, () => {
			frappe.route_options = { company: this.company, ...filters };
			frappe.set_route("List", doctype);
		});
	}

	route_button(label, onclick) {
		return frappe.ui.button({
			label,
			variant: "ghost",
			size: "sm",
			icon_right: "arrow-up-right",
			onclick,
		});
	}

	quantity(value) {
		return format_number(value, null, Number.isInteger(flt(value)) ? 0 : undefined);
	}

	total_quantity(value) {
		return Math.abs(flt(value)) >= 100 ? format_number(value, null, 0) : this.quantity(value);
	}

	weekly_average(formatted) {
		return __("Avg {0} per week", [formatted]);
	}

	per_week(total) {
		return flt(total) / cint(this.range);
	}

	money(value) {
		return format_currency(flt(value), this.currency, 0);
	}

	currency_format() {
		return { fieldtype: "Currency", options: "currency", currency: this.currency, precision: 0 };
	}

	week_label(date) {
		return moment(date).format("D MMM");
	}

	day_label(date) {
		return moment(date).format("ddd D");
	}
};
