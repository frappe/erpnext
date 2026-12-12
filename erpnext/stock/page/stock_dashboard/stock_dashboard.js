frappe.pages["stock-dashboard"].on_page_load = (wrapper) => {
	new erpnext.DashboardPage(wrapper, erpnext.StockDashboard);
};

frappe.provide("erpnext");

erpnext.StockDashboard = class StockDashboard {
	static title = __("Stock Dashboard");
	static method = "erpnext.stock.page.stock_dashboard.stock_dashboard.get_dashboard";
	static get range() {
		return erpnext.DashboardPage.week_range();
	}
	static card_rows = [
		[__("Stock Qty"), __("Received Qty"), __("Issued Qty"), __("Not Moved Qty")],
		[__("Stock Value"), __("Received Value"), __("Issued Value"), __("Not Moved in 90 Days")],
	];

	constructor(dashboard) {
		this.d = dashboard;
	}

	setup_actions(page) {
		page.add_inner_button(__("Stock Balance"), () => {
			frappe.route_options = { company: this.d.company };
			frappe.set_route("query-report", "Stock Balance");
		});
	}

	render(data) {
		this.data = data;
		this.render_cards();
		const $grid = this.d.grid();
		this.render_trend($grid);
		this.render_health($grid);
		this.render_flow($grid);
		this.render_item_groups($grid);
		this.render_warehouses($grid);
		this.render_ageing($grid);
		this.render_idle_items($grid);
		this.render_below_reorder($grid);
		this.render_late_receipts($grid);
	}

	render_cards() {
		const { trend, stock_value, stock_qty, movement_qty, ageing } = this.data;
		const total = (key) => (trend ? trend.reduce((sum, row) => sum + row[key], 0) : null);
		const first = trend?.[0]?.value;
		const idle = ageing?.at(-1);
		const share = (part, whole) => (whole > 0 ? flt((part / whole) * 100, 1) : 0);

		this.d.cards([
			{
				label: __("Stock Qty"),
				value: this.d.total_quantity(stock_qty.qty),
				caption: __("{0} items in stock", [stock_qty.items]),
			},
			{
				label: __("Received Qty"),
				value: movement_qty && this.d.total_quantity(movement_qty.received),
				caption:
					movement_qty &&
					this.d.weekly_average(this.d.total_quantity(this.d.per_week(movement_qty.received))),
			},
			{
				label: __("Issued Qty"),
				value: movement_qty && this.d.total_quantity(movement_qty.issued),
				caption:
					movement_qty &&
					this.d.weekly_average(this.d.total_quantity(this.d.per_week(movement_qty.issued))),
			},
			{
				label: __("Not Moved Qty"),
				value: idle && this.d.total_quantity(idle.qty),
				caption: idle && __("{0}% of stock qty", [share(idle.qty, stock_qty.qty)]),
			},
		]);
		this.d.cards([
			{
				label: __("Stock Value"),
				value: this.d.money(stock_value),
				delta: first
					? {
							value: ((stock_value - first) / first) * 100,
							suffix: __("over {0} weeks", [this.d.range]),
					  }
					: null,
			},
			{
				label: __("Received Value"),
				value: trend && this.d.money(total("received")),
				caption: trend && this.d.weekly_average(this.d.money(this.d.per_week(total("received")))),
			},
			{
				label: __("Issued Value"),
				value: trend && this.d.money(total("issued")),
				caption: trend && this.d.weekly_average(this.d.money(this.d.per_week(total("issued")))),
			},
			{
				label: __("Not Moved in 90 Days"),
				value: idle && this.d.money(idle.value),
				caption: idle && __("{0}% of stock value", [share(idle.value, stock_value)]),
			},
		]);
	}

	render_trend($grid) {
		const $panel = this.d.panel($grid, {
			title: __("Stock Value"),
			subtitle: __("Value at the end of each week"),
			wide: true,
		});
		if (!this.data.trend) return this.render_no_trend($panel);

		const values = this.data.trend.map((row) => row.value);
		this.d.chart($panel, {
			type: "area",
			data: this.data.trend.map((row) => ({ week: this.d.week_label(row.week), value: row.value })),
			x: "week",
			y: "value",
			seriesConfig: { value: { label: __("Stock Value") } },
			yAxis: { min: Math.floor(Math.min(...values) * 0.9) },
			...this.d.currency_format(),
		});
	}

	render_no_trend($panel) {
		if (this.data.perpetual_inventory) return this.d.empty($panel, __("Not permitted"), "lock");
		this.d.empty($panel, __("Needs perpetual inventory"), "chart-line");
	}

	render_flow($grid) {
		const $panel = this.d.panel($grid, {
			title: __("Received and Issued"),
			subtitle: __("Stock value in and out each week"),
			wide: true,
		});
		if (!this.data.trend) return this.render_no_trend($panel);

		this.d.chart($panel, {
			type: "bar",
			data: this.data.trend.map((row) => ({ ...row, week: this.d.week_label(row.week) })),
			x: "week",
			y: ["received", "issued"],
			seriesConfig: { received: { label: __("Received") }, issued: { label: __("Issued") } },
			palette: "categorical",
			...this.d.currency_format(),
		});
	}

	render_item_groups($grid) {
		const $panel = this.d.panel($grid, {
			title: __("By Item Group"),
			subtitle: __("Share of stock value"),
		});
		if (!this.data.by_item_group.length) return this.d.empty($panel, __("No stock"));

		this.d.chart($panel, {
			type: "donut",
			data: this.data.by_item_group,
			category: "item_group",
			value: "value",
			centerLabel: __("Stock Value"),
			...this.d.currency_format(),
		});
	}

	render_warehouses($grid) {
		const $panel = this.d.panel($grid, { title: __("By Warehouse"), subtitle: __("Stock value today") });
		if (!this.data.by_warehouse.length) return this.d.empty($panel, __("No stock"));

		this.d.chart($panel, {
			type: "bar",
			horizontal: true,
			data: this.data.by_warehouse,
			x: "warehouse",
			y: "value",
			seriesConfig: { value: { label: __("Stock Value") } },
			...this.d.currency_format(),
		});
	}

	render_ageing($grid) {
		const $panel = this.d.panel($grid, {
			title: __("Stock by Last Movement"),
			subtitle: __("Value by days since the last transaction"),
		});
		if (!this.data.ageing) return this.d.empty($panel, __("Not permitted"), "lock");

		this.d.chart($panel, {
			type: "bar",
			data: this.data.ageing.map((row) => ({ bucket: __("{0} days", [row.bucket]), value: row.value })),
			x: "bucket",
			y: "value",
			seriesConfig: { value: { label: __("Stock Value"), showDataLabels: true } },
			...this.d.currency_format(),
		});
	}

	render_idle_items($grid) {
		if (!this.data.idle_items) return;
		const $panel = this.d.panel($grid, {
			title: __("Not Moved in 90 Days"),
			subtitle: __("Highest value first"),
		});
		this.d.list($panel, {
			rows: this.data.idle_items,
			empty_message: __("Every item in stock moved in the last 90 days"),
			columns: [
				this.d.detail_column(__("Item"), "Item", "item_code", (row) =>
					__("Last moved {0}", [this.d.format_date(row.last_movement)])
				),
				this.d.number_column(__("Value"), (row) => this.d.money(row.stock_value)),
			],
		});
	}

	render_below_reorder($grid) {
		const reorder = this.data.below_reorder;
		if (!reorder) return;
		const $panel = this.d.panel($grid, {
			title: __("Below Reorder Level"),
			subtitle: __("{0} items have less stock than their reorder level", [reorder.count]),
			action: this.d.report_button(__("Stock Projected Qty"), "Stock Projected Qty"),
			wide: true,
		});
		this.d.list($panel, {
			rows: reorder.rows,
			empty_message: __("No item is below its reorder level"),
			columns: [
				this.d.link_column(__("Item"), "Item", "item_code"),
				{ label: __("Warehouse"), fieldname: "warehouse" },
				this.d.number_column(__("In Stock"), (row) => this.d.quantity(row.actual_qty)),
				this.d.number_column(__("Reorder Level"), (row) => this.d.quantity(row.reorder_level)),
				this.d.number_column(__("Projected"), (row) => this.d.quantity(row.projected_qty)),
				{
					label: __("Shortfall"),
					align: "right",
					render: (row) =>
						row.shortfall > 0
							? `<span class="text-ink-red-7">${this.d.quantity(row.shortfall)}</span>`
							: frappe.ui.badge.html({ label: __("Covered"), theme: "green" }),
				},
			],
		});
	}

	render_late_receipts($grid) {
		const receipts = this.data.late_receipts;
		if (!receipts) return;
		const $panel = this.d.panel($grid, {
			title: __("Late Purchase Receipts"),
			subtitle: __("{0} purchase orders past their required by date, oldest first", [receipts.count]),
		});
		this.d.list($panel, {
			rows: receipts.rows,
			empty_message: __("No purchase order is late"),
			columns: [
				this.d.detail_column(
					__("Purchase Order"),
					"Purchase Order",
					"name",
					(row) => `${row.supplier_name} · ${this.d.format_date(row.schedule_date)}`
				),
				this.d.number_column(__("Pending"), (row) => this.d.money(row.pending)),
			],
		});
	}

	render_health($grid) {
		const $panel = this.d.panel($grid, {
			title: __("Ledger Health"),
			subtitle: __("Checks that keep stock values right"),
		});
		const { reposting, negative_stock, valuation_comparison } = this.data.health;
		if (reposting) this.render_reposting($panel, reposting);
		this.health_row($panel, {
			icon: "circle-minus",
			label: __("Negative Stock"),
			detail: __("{0} item and warehouse pairs", [negative_stock]),
			badge: negative_stock
				? { label: __("Found"), theme: "red" }
				: { label: __("Clear"), theme: "green" },
		});
		this.render_account_check($panel);
		if (valuation_comparison) this.render_valuation_check($panel);
	}

	render_reposting($panel, reposting) {
		this.health_row($panel, {
			icon: "refresh-ccw",
			label: __("Reposting Queue"),
			detail: __("{0} queued, {1} failed", [reposting.queued, reposting.failed]),
			badge: reposting.failed
				? { label: __("Failed"), theme: "red" }
				: {
						label: reposting.queued ? __("Queued") : __("Clear"),
						theme: reposting.queued ? "blue" : "green",
				  },
			onclick: () => {
				frappe.route_options = {
					company: this.d.company,
					status: reposting.failed ? "Failed" : "Queued",
				};
				frappe.set_route("List", "Repost Item Valuation");
			},
		});
	}

	render_account_check($panel) {
		this.render_check($panel, {
			icon: "scale",
			label: __("Stock and Account Value"),
			detail: __("Compares stock value with the stock accounts"),
			method: "get_stock_account_difference",
			report: "Stock and Account Value Comparison",
			summarize: (result) => ({
				matched: Math.abs(result.difference) < 1,
				detail: result.perpetual_inventory
					? __("Difference {0}", [this.d.money(result.difference)])
					: __("Perpetual inventory is off"),
			}),
		});
	}

	render_valuation_check($panel) {
		this.render_check($panel, {
			icon: "calculator",
			label: __("Stock Valuation"),
			detail: __("Replays the stock ledger to find valuation differences"),
			method: "get_valuation_differences",
			report: "Stock Valuation Comparison",
			summarize: (result) => ({
				matched: !result.item_warehouses,
				detail: __("{0} item and warehouse pairs", [result.item_warehouses]),
			}),
		});
	}

	render_check($panel, check) {
		const button = frappe.ui.button({
			label: __("Check"),
			size: "sm",
			onclick: () => this.run_check($row, button, check),
		});
		const $row = this.health_row($panel, { ...check, action: button });
	}

	async run_check($row, button, { method, report, summarize }) {
		const $action = $row.find(".ed-health-action");
		button.detach();
		$action.append(frappe.ui.skeleton({ width: "64px", height: "20px" }));
		try {
			const result = await frappe.xcall(
				`erpnext.stock.page.stock_dashboard.stock_dashboard.${method}`,
				{ company: this.d.company },
				"GET"
			);
			const { matched, detail } = summarize(result);
			$row.find(".ed-health-detail").text(detail);
			$action.empty().append(
				frappe.ui.badge({
					label: matched ? __("Matched") : __("Mismatch"),
					theme: matched ? "green" : "red",
				}),
				this.d.report_button(__("Report"), report)
			);
		} catch {
			$action.empty().append(button);
		}
	}

	health_row($panel, { icon, label, detail, badge, action, onclick }) {
		const $row = $('<div class="ed-health-row">').appendTo($panel);
		$row.append(frappe.utils.icon(icon, "sm"));
		const $text = $('<div class="ed-health-text">').appendTo($row);
		$('<div class="ed-health-label">').text(label).appendTo($text);
		$('<div class="ed-health-detail">').text(detail).appendTo($text);
		const $action = $('<div class="ed-health-action">').appendTo($row);
		if (badge) $action.append(frappe.ui.badge(badge));
		if (action) $action.append(action);
		if (onclick) $row.addClass("ed-clickable").on("click", onclick);
		return $row;
	}
};
