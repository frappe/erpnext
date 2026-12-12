import frappe
from frappe import _
from frappe.query_builder import Case, DocType, Order
from frappe.query_builder.functions import Abs, Coalesce, Count, IfNull, Sum
from frappe.utils import add_days, flt, getdate

import erpnext
from erpnext.accounts.utils import get_stock_accounts, get_stock_and_account_balance
from erpnext.stock.report.stock_valuation_comparison.stock_valuation_comparison import (
	get_data as get_valuation_comparison,
)
from erpnext.utilities.dashboard_page import (
	WEEK_CHOICES,
	can_read,
	check_company_access,
	get_choice,
	get_top_rows,
	get_week_ranges,
)

AGE_BUCKETS = (30, 60, 90)
VALUATION_COMPARISON = "Stock Valuation Comparison"


@frappe.whitelist(methods=["GET"])
def get_dashboard(company: str, weeks: int | str = 13) -> dict:
	check_company_access(company)
	frappe.has_permission("Bin", "read", throw=True)
	ranges = get_week_ranges(get_choice(weeks, WEEK_CHOICES, "Period"))
	stock_value = get_stock_value(company)
	ledger = can_read("Stock Ledger Entry")

	return {
		"currency": frappe.get_cached_value("Company", company, "default_currency"),
		"stock_value": stock_value,
		"stock_qty": get_stock_qty(company),
		"movement_qty": get_movement_qty(company, ranges[0][0]) if ledger else None,
		"perpetual_inventory": erpnext.is_perpetual_inventory_enabled(company),
		"trend": get_stock_trend(company, stock_value, ranges) if ledger else None,
		"by_warehouse": get_top_rows(get_value_by_warehouse(company), "warehouse", "value", 5),
		"by_item_group": get_top_rows(get_value_by_item_group(company), "item_group", "value", 5),
		"ageing": get_ageing(company) if ledger else None,
		"idle_items": get_idle_items(company) if ledger else None,
		"below_reorder": get_below_reorder(company) if can_read("Item") else None,
		"late_receipts": get_late_receipts(company) if can_read("Purchase Order") else None,
		"health": get_ledger_health(company),
	}


@frappe.whitelist(methods=["GET"])
def get_stock_account_difference(company: str) -> dict:
	check_company_access(company)
	frappe.has_permission("Stock Ledger Entry", "read", throw=True)
	if not erpnext.is_perpetual_inventory_enabled(company):
		return {"perpetual_inventory": False, "difference": 0}

	difference = 0
	for account in get_stock_accounts(company):
		account_balance, stock_balance, _warehouses = get_stock_and_account_balance(
			account, getdate(), company
		)
		difference += flt(account_balance) - flt(stock_balance)

	return {"perpetual_inventory": True, "difference": difference}


@frappe.whitelist(methods=["GET"])
def get_valuation_differences(company: str) -> dict:
	check_company_access(company)
	if not can_run_valuation_comparison():
		frappe.throw(_("Not permitted"), frappe.PermissionError)

	rows = get_valuation_comparison(frappe._dict(company=company))
	return {"item_warehouses": len({(row.item_code, row.warehouse) for row in rows if row.has_difference})}


def can_run_valuation_comparison() -> bool:
	return (
		can_read("Stock Ledger Entry")
		and frappe.get_cached_doc("Report", VALUATION_COMPARISON).is_permitted()
	)


def get_company_bins():
	bin = DocType("Bin")
	warehouse = DocType("Warehouse")
	return bin, warehouse, frappe.qb.from_(bin).join(warehouse).on(warehouse.name == bin.warehouse)


def get_stock_value(company: str) -> float:
	bin, warehouse, query = get_company_bins()
	result = query.select(Sum(bin.stock_value)).where(warehouse.company == company).run()
	return flt(result[0][0])


def get_stock_qty(company: str) -> dict:
	bin, warehouse, query = get_company_bins()
	in_stock = Case().when(bin.actual_qty > 0, bin.item_code)
	result = (
		query.select(Sum(bin.actual_qty), Count(in_stock).distinct())
		.where(warehouse.company == company)
		.run()
	)
	return {"qty": flt(result[0][0]), "items": result[0][1]}


def get_movement_qty(company: str, from_date) -> dict:
	sle = DocType("Stock Ledger Entry")
	result = (
		frappe.qb.from_(sle)
		.select(
			Sum(Case().when(sle.actual_qty > 0, sle.actual_qty).else_(0)),
			Sum(Case().when(sle.actual_qty < 0, Abs(sle.actual_qty)).else_(0)),
		)
		.where(
			(sle.creation >= from_date)
			& (sle.posting_date >= from_date)
			& (sle.company == company)
			& (sle.is_cancelled == 0)
		)
		.run()
	)
	return {"received": flt(result[0][0]), "issued": flt(result[0][1])}


def get_value_by_warehouse(company: str) -> list[dict]:
	bin, warehouse, query = get_company_bins()
	return (
		query.select(bin.warehouse, Sum(bin.stock_value).as_("value"))
		.where((warehouse.company == company) & (bin.stock_value != 0))
		.groupby(bin.warehouse)
		.run(as_dict=True)
	)


def get_value_by_item_group(company: str) -> list[dict]:
	bin, warehouse, query = get_company_bins()
	item = DocType("Item")
	return (
		query.join(item)
		.on(item.name == bin.item_code)
		.select(item.item_group, Sum(bin.stock_value).as_("value"))
		.where((warehouse.company == company) & (bin.stock_value != 0))
		.groupby(item.item_group)
		.run(as_dict=True)
	)


def get_stock_trend(company: str, stock_value: float, ranges: list[tuple]) -> list[dict] | None:
	if not erpnext.is_perpetual_inventory_enabled(company):
		return None

	accounts = get_stock_accounts(company)
	if not accounts:
		return None

	movements = get_stock_account_movements(company, accounts, ranges[0][0])
	trend = []
	for start, end in ranges:
		in_week = [row for row in movements if start <= row.posting_date <= end]
		later = sum(row.debit - row.credit for row in movements if row.posting_date > end)
		trend.append(
			{
				"week": start,
				"value": stock_value - later,
				"received": sum(row.debit for row in in_week),
				"issued": sum(row.credit for row in in_week),
			}
		)
	return trend


def get_stock_account_movements(company: str, accounts: list[str], from_date) -> list[dict]:
	gl_entry = DocType("GL Entry")
	rows = (
		frappe.qb.from_(gl_entry)
		.select(
			gl_entry.posting_date,
			Sum(gl_entry.debit).as_("debit"),
			Sum(gl_entry.credit).as_("credit"),
		)
		.where(
			(gl_entry.posting_date >= from_date)
			& (gl_entry.company == company)
			& (gl_entry.account.isin(accounts))
			& (gl_entry.is_cancelled == 0)
		)
		.groupby(gl_entry.posting_date)
		.run(as_dict=True)
	)
	for row in rows:
		row.posting_date = getdate(row.posting_date)
		row.debit, row.credit = flt(row.debit), flt(row.credit)
	return rows


def get_stocked_bins_query(company: str):
	bin, warehouse, query = get_company_bins()
	item = DocType("Item")
	sle = DocType("Stock Ledger Entry")
	last_movement = (
		frappe.qb.from_(sle)
		.select(sle.posting_date)
		.where((sle.item_code == bin.item_code) & (sle.warehouse == bin.warehouse) & (sle.is_cancelled == 0))
		.orderby(sle.posting_datetime, order=Order.desc)
		.orderby(sle.creation, order=Order.desc)
		.limit(1)
	)
	return (
		query.join(item)
		.on(item.name == bin.item_code)
		.select(
			bin.item_code,
			item.item_name,
			item.stock_uom,
			bin.warehouse,
			bin.actual_qty,
			bin.stock_value,
			last_movement.as_("last_movement"),
		)
		.where((warehouse.company == company) & (bin.actual_qty > 0))
	).as_("stocked_bins")


def get_ageing(company: str) -> list[dict]:
	bins = get_stocked_bins_query(company)
	today = getdate()
	cutoffs = [add_days(today, -days) for days in AGE_BUCKETS]
	last = IfNull(bins.last_movement, "1900-01-01")

	conditions = [
		last >= cutoffs[0],
		(last < cutoffs[0]) & (last >= cutoffs[1]),
		(last < cutoffs[1]) & (last >= cutoffs[2]),
		last < cutoffs[2],
	]
	sums = []
	for condition in conditions:
		sums.append(Sum(Case().when(condition, bins.stock_value).else_(0)))
		sums.append(Sum(Case().when(condition, bins.actual_qty).else_(0)))
	totals = frappe.qb.from_(bins).select(*sums).run()[0]
	labels = ["0-30", "31-60", "61-90", "90+"]
	return [
		{"bucket": label, "value": flt(totals[2 * index]), "qty": flt(totals[2 * index + 1])}
		for index, label in enumerate(labels)
	]


def get_idle_items(company: str) -> list[dict]:
	bins = get_stocked_bins_query(company)
	cutoff = add_days(getdate(), -AGE_BUCKETS[-1])
	return (
		frappe.qb.from_(bins)
		.select("*")
		.where(IfNull(bins.last_movement, "1900-01-01") < cutoff)
		.orderby(bins.stock_value, order=Order.desc)
		.limit(8)
		.run(as_dict=True)
	)


def get_below_reorder(company: str) -> dict:
	reorder = DocType("Item Reorder")
	bin = DocType("Bin")
	warehouse = DocType("Warehouse")
	item = DocType("Item")
	actual_qty = Coalesce(bin.actual_qty, 0)

	rows = (
		frappe.qb.from_(reorder)
		.join(item)
		.on(item.name == reorder.parent)
		.join(warehouse)
		.on(warehouse.name == reorder.warehouse)
		.left_join(bin)
		.on((bin.item_code == reorder.parent) & (bin.warehouse == reorder.warehouse))
		.select(
			reorder.parent.as_("item_code"),
			item.item_name,
			item.stock_uom,
			reorder.warehouse,
			actual_qty.as_("actual_qty"),
			Coalesce(bin.projected_qty, 0).as_("projected_qty"),
			reorder.warehouse_reorder_level.as_("reorder_level"),
		)
		.where(
			(reorder.parenttype == "Item")
			& (warehouse.company == company)
			& (item.disabled == 0)
			& (actual_qty < reorder.warehouse_reorder_level)
		)
		.orderby(reorder.warehouse_reorder_level - Coalesce(bin.projected_qty, 0), order=Order.desc)
		.run(as_dict=True)
	)
	for row in rows:
		row.shortfall = max(flt(row.reorder_level) - flt(row.projected_qty), 0)
	return {"count": len(rows), "rows": rows[:20]}


def get_late_receipts(company: str) -> dict:
	order = DocType("Purchase Order")
	order_item = DocType("Purchase Order Item")
	rows = (
		frappe.qb.from_(order)
		.join(order_item)
		.on(order_item.parent == order.name)
		.select(
			order.name,
			order.supplier_name,
			order.schedule_date,
			Count(order_item.name).as_("items"),
			Sum((order_item.qty - order_item.received_qty) * order_item.base_net_rate).as_("pending"),
		)
		.where(
			(order.docstatus == 1)
			& (order.company == company)
			& (order.status.isin(["To Receive and Bill", "To Receive"]))
			& (order.schedule_date < getdate())
			& (order_item.received_qty < order_item.qty)
		)
		.groupby(order.name, order.supplier_name, order.schedule_date)
		.orderby(order.schedule_date)
		.run(as_dict=True)
	)
	return {"count": len(rows), "rows": rows[:10]}


def get_ledger_health(company: str) -> dict:
	bin, warehouse, query = get_company_bins()
	negative = (
		query.select(Count(bin.name)).where((warehouse.company == company) & (bin.actual_qty < 0)).run()
	)

	return {
		"negative_stock": negative[0][0],
		"reposting": get_reposting_status(company) if can_read("Repost Item Valuation") else None,
		"valuation_comparison": can_run_valuation_comparison(),
	}


def get_reposting_status(company: str) -> dict:
	repost = DocType("Repost Item Valuation")
	counts = dict(
		frappe.qb.from_(repost)
		.select(repost.status, Count(repost.name))
		.where(
			(repost.docstatus == 1)
			& (repost.company == company)
			& (repost.status.isin(["Queued", "In Progress", "Failed"]))
		)
		.groupby(repost.status)
		.run()
	)
	return {
		"queued": counts.get("Queued", 0) + counts.get("In Progress", 0),
		"failed": counts.get("Failed", 0),
	}
