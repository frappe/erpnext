import frappe
from frappe.query_builder import Case, DocType, Order
from frappe.query_builder.functions import Count, Date, Min, Sum
from frappe.utils import add_days, flt, get_datetime, getdate

from erpnext.manufacturing.page.manufacturing_dashboard.manufacturing_dashboard import (
	HOURS_IN_DAY,
	get_workstation_capacity,
)
from erpnext.utilities.dashboard_page import DAY_CHOICES, can_read, check_company_access, get_choice

OPEN_SALES_ORDER_STATUSES = ["To Deliver and Bill", "To Deliver"]
PLANNED_WORK_ORDER_STATUSES = ["Not Started", "In Process", "Stock Reserved", "Stock Partially Reserved"]
OPEN_MATERIAL_REQUEST_STATUSES = ["Pending", "Partially Ordered", "Partially Received"]
DONE_MATERIAL_REQUEST_STATUSES = ["Ordered", "Issued", "Transferred", "Received"]


@frappe.whitelist(methods=["GET"])
def get_dashboard(company: str, days: int | str = 14) -> dict:
	check_company_access(company)
	frappe.has_permission("Work Order", "read", throw=True)
	today = getdate()
	until = add_days(today, get_choice(days, DAY_CHOICES, "Horizon") - 1)
	sales = can_read("Sales Order")

	return {
		"currency": frappe.get_cached_value("Company", company, "default_currency"),
		"demand": get_open_demand(company, today) if sales else None,
		"capacity": get_capacity_load(company, today, until),
		"starts": get_work_order_starts(company, today, until),
		"supply": get_demand_and_supply(company) if sales else None,
		"at_risk": get_orders_at_risk(company, today, until) if sales else None,
		"shortages": get_material_shortage(company, until),
		"plans": get_production_plans(company) if can_read("Production Plan") else None,
		"material_requests": get_material_requests(company, today) if can_read("Material Request") else None,
	}


def get_open_sales_items():
	order = DocType("Sales Order")
	item = DocType("Sales Order Item")
	query = (
		frappe.qb.from_(order)
		.join(item)
		.on(item.parent == order.name)
		.where(
			(order.docstatus == 1)
			& (order.status.isin(OPEN_SALES_ORDER_STATUSES))
			& (item.delivered_qty < item.qty)
		)
	)
	return order, item, query


def get_open_demand(company: str, today) -> dict:
	order, item, query = get_open_sales_items()
	overdue = Case().when(item.delivery_date < today, order.name)
	result = (
		query.select(
			Sum((item.qty - item.delivered_qty) * item.base_net_rate),
			Count(order.name).distinct(),
			Count(overdue).distinct(),
		)
		.where(order.company == company)
		.run()
	)[0]
	return {"value": flt(result[0]), "orders": result[1], "overdue": result[2]}


def get_capacity_load(company: str, today, until) -> list[dict]:
	days = [add_days(today, offset) for offset in range((until - today).days + 1)]
	hours = {}
	for operation in get_planned_operations(company, today, until):
		for day, day_hours in split_by_day(operation, days):
			key = (operation.workstation, day)
			hours[key] = hours.get(key, 0) + day_hours

	totals = {}
	for (workstation, _day), value in hours.items():
		totals[workstation] = totals.get(workstation, 0) + value

	capacity = get_workstation_capacity()
	return [
		{
			"workstation": workstation,
			"day": day,
			"hours": hours.get((workstation, day), 0),
			"load": hours.get((workstation, day), 0) / capacity.get(workstation, HOURS_IN_DAY) * 100,
		}
		for workstation in sorted(totals, key=totals.get, reverse=True)[:10]
		for day in days
	]


def get_planned_operations(company: str, today, until) -> list[dict]:
	operation = DocType("Work Order Operation")
	work_order = DocType("Work Order")
	return (
		frappe.qb.from_(work_order)
		.join(operation)
		.on((operation.parent == work_order.name) & (operation.parenttype == "Work Order"))
		.select(
			operation.workstation,
			operation.planned_start_time,
			operation.planned_end_time,
			operation.time_in_mins,
		)
		.where(
			(work_order.status.isin(PLANNED_WORK_ORDER_STATUSES))
			& (work_order.docstatus == 1)
			& (work_order.company == company)
			& (operation.status != "Completed")
			& (operation.workstation.isnotnull())
			& (operation.planned_start_time < add_days(until, 1))
			& (operation.planned_end_time >= today)
		)
		.run(as_dict=True)
	)


def split_by_day(operation: dict, days: list) -> list[tuple]:
	start = get_datetime(operation.planned_start_time)
	end = max(get_datetime(operation.planned_end_time), start)
	hours = flt(operation.time_in_mins) / 60
	if end == start:
		return [(start.date(), hours)] if start.date() in days else []

	span = (end - start).total_seconds()
	parts = []
	for day in days:
		day_start = get_datetime(day)
		overlap = (min(end, get_datetime(add_days(day, 1))) - max(start, day_start)).total_seconds()
		if overlap > 0:
			parts.append((day, hours * overlap / span))
	return parts


def get_work_order_starts(company: str, today, until) -> list[dict]:
	work_order = DocType("Work Order")
	return (
		frappe.qb.from_(work_order)
		.select(Date(work_order.planned_start_date).as_("day"), Count(work_order.name).as_("count"))
		.where(
			(work_order.status.isin(["Not Started", "Stock Reserved", "Stock Partially Reserved"]))
			& (work_order.docstatus == 1)
			& (work_order.company == company)
			& (work_order.planned_start_date >= today)
			& (work_order.planned_start_date < add_days(until, 1))
		)
		.groupby(Date(work_order.planned_start_date))
		.run(as_dict=True)
	)


def get_demand_and_supply(company: str) -> list[dict]:
	order, item, query = get_open_sales_items()
	rows = (
		query.select(
			item.item_code,
			Sum((item.qty - item.delivered_qty) * item.conversion_factor).as_("demand"),
		)
		.where(order.company == company)
		.groupby(item.item_code)
		.orderby(Sum((item.qty - item.delivered_qty) * item.conversion_factor), order=Order.desc)
		.limit(8)
		.run(as_dict=True)
	)
	items = [row.item_code for row in rows]
	stock = get_stock_by_item(company, items)
	planned = get_planned_by_item(company, items)
	for row in rows:
		row.in_stock = stock.get(row.item_code, 0)
		row.planned = planned.get(row.item_code, 0)
	return rows


def get_stock_by_item(company: str, items: list[str]) -> dict:
	if not items:
		return {}

	bin = DocType("Bin")
	warehouse = DocType("Warehouse")
	return dict(
		frappe.qb.from_(bin)
		.join(warehouse)
		.on(warehouse.name == bin.warehouse)
		.select(bin.item_code, Sum(bin.actual_qty))
		.where((bin.item_code.isin(items)) & (warehouse.company == company))
		.groupby(bin.item_code)
		.run()
	)


def get_planned_by_item(company: str, items: list[str]) -> dict:
	if not items:
		return {}

	work_order = DocType("Work Order")
	return dict(
		frappe.qb.from_(work_order)
		.select(work_order.production_item, Sum(work_order.qty - work_order.produced_qty))
		.where(
			(work_order.production_item.isin(items))
			& (work_order.status.isin(PLANNED_WORK_ORDER_STATUSES))
			& (work_order.docstatus == 1)
			& (work_order.company == company)
		)
		.groupby(work_order.production_item)
		.run()
	)


def get_orders_at_risk(company: str, today, until) -> list[dict]:
	order, item, query = get_open_sales_items()
	rows = (
		query.select(
			order.name,
			order.customer_name,
			item.item_code,
			item.delivery_date,
			((item.qty - item.delivered_qty) * item.conversion_factor).as_("pending_qty"),
			((item.qty - item.delivered_qty) * item.base_net_rate).as_("pending_value"),
		)
		.where((order.company == company) & (item.delivery_date <= until))
		.orderby(item.delivery_date)
		.run(as_dict=True)
	)
	items = list({row.item_code for row in rows})
	available = get_stock_by_item(company, items)
	work_orders = get_work_orders_by_sales_order(company, {row.name for row in rows})

	orders = {}
	for row in rows:
		reason = get_risk(row, today, available, work_orders)
		entry = orders.setdefault(row.name, {**row, "pending_value": 0, "reason": None})
		entry["pending_value"] += flt(row.pending_value)
		entry["reason"] = entry["reason"] or reason
	return [order for order in orders.values() if order["reason"]][:10]


def get_risk(row: dict, today, available: dict, work_orders: dict) -> dict | None:
	in_stock = flt(available.get(row.item_code))
	covered = min(in_stock, flt(row.pending_qty))
	available[row.item_code] = in_stock - covered
	in_production = flt(work_orders.get((row.name, row.item_code)))
	if getdate(row.delivery_date) < today:
		return {"type": "overdue"}
	if covered + in_production < flt(row.pending_qty):
		return {"type": "short", "item_code": row.item_code}
	return None


def get_work_orders_by_sales_order(company: str, sales_orders: set[str]) -> dict:
	if not sales_orders:
		return {}

	work_order = DocType("Work Order")
	rows = (
		frappe.qb.from_(work_order)
		.select(
			work_order.sales_order,
			work_order.production_item,
			Sum(work_order.qty - work_order.produced_qty),
		)
		.where(
			(work_order.sales_order.isin(sales_orders))
			& (work_order.status.isin(PLANNED_WORK_ORDER_STATUSES))
			& (work_order.docstatus == 1)
			& (work_order.company == company)
		)
		.groupby(work_order.sales_order, work_order.production_item)
		.run()
	)
	return {(sales_order, item_code): qty for sales_order, item_code, qty in rows}


def get_material_shortage(company: str, until) -> dict:
	rows = get_required_materials(company, until)
	stock = get_bins(rows)
	shortages = []
	for row in rows:
		bin = stock.get((row.item_code, row.source_warehouse), {})
		row.actual_qty = flt(bin.get("actual_qty"))
		row.on_order = flt(bin.get("ordered_qty")) + flt(bin.get("indented_qty"))
		row.shortfall = max(flt(row.required) - row.actual_qty - row.on_order, 0)
		if flt(row.required) > row.actual_qty:
			shortages.append(row)

	shortages.sort(key=lambda row: row.needed_by)
	return {
		"count": len(shortages),
		"uncovered": sum(1 for row in shortages if row.shortfall > 0),
		"rows": shortages[:15],
	}


def get_required_materials(company: str, until) -> list[dict]:
	work_order = DocType("Work Order")
	required = DocType("Work Order Item")
	item = DocType("Item")
	issued = (
		Case()
		.when(required.transferred_qty > required.consumed_qty, required.transferred_qty)
		.else_(required.consumed_qty)
	)
	return (
		frappe.qb.from_(work_order)
		.join(required)
		.on((required.parent == work_order.name) & (required.parenttype == "Work Order"))
		.join(item)
		.on(item.name == required.item_code)
		.select(
			required.item_code,
			item.item_name,
			item.stock_uom,
			required.source_warehouse,
			Sum(required.required_qty - issued).as_("required"),
			Min(work_order.planned_start_date).as_("needed_by"),
			Count(work_order.name).distinct().as_("work_orders"),
		)
		.where(
			(work_order.status.isin(PLANNED_WORK_ORDER_STATUSES))
			& (work_order.docstatus == 1)
			& (work_order.company == company)
			& (work_order.planned_start_date < add_days(until, 1))
			& (required.required_qty > issued)
		)
		.groupby(required.item_code, item.item_name, item.stock_uom, required.source_warehouse)
		.run(as_dict=True)
	)


def get_bins(rows: list[dict]) -> dict:
	items = list({row.item_code for row in rows})
	if not items:
		return {}

	bins = frappe.get_all(
		"Bin",
		filters={"item_code": ["in", items]},
		fields=["item_code", "warehouse", "actual_qty", "ordered_qty", "indented_qty"],
	)
	return {(row.item_code, row.warehouse): row for row in bins}


def get_production_plans(company: str) -> list[dict]:
	plans = frappe.get_all(
		"Production Plan",
		filters={
			"company": company,
			"docstatus": ["<", 2],
			"status": ["not in", ["Completed", "Closed", "Cancelled"]],
		},
		fields=["name", "status", "posting_date", "total_planned_qty", "total_produced_qty"],
		order_by="posting_date desc",
		limit=10,
	)
	sales_orders = DocType("Production Plan Sales Order")
	counts = dict(
		frappe.qb.from_(sales_orders)
		.select(sales_orders.parent, Count(sales_orders.sales_order))
		.where(sales_orders.parent.isin([plan.name for plan in plans] or [""]))
		.groupby(sales_orders.parent)
		.run()
	)
	for plan in plans:
		plan.sales_orders = counts.get(plan.name, 0)
	return plans


def get_material_requests(company: str, today) -> dict:
	request = DocType("Material Request")
	rows = (
		frappe.qb.from_(request)
		.select(request.material_request_type, request.status, Count(request.name).as_("count"))
		.where(
			(request.docstatus == 1)
			& (request.company == company)
			& (
				request.status.isin(OPEN_MATERIAL_REQUEST_STATUSES)
				| (
					request.status.isin(DONE_MATERIAL_REQUEST_STATUSES)
					& (request.transaction_date >= add_days(today, -90))
				)
			)
		)
		.groupby(request.material_request_type, request.status)
		.run(as_dict=True)
	)
	overdue = frappe.db.count(
		"Material Request",
		{
			"docstatus": 1,
			"company": company,
			"status": ["in", OPEN_MATERIAL_REQUEST_STATUSES],
			"schedule_date": ["<", today],
		},
	)
	return {"rows": rows, "overdue": overdue}
