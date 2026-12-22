# Copyright (c) 2013, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt


import frappe
from frappe import _
from frappe.query_builder import Field
from frappe.query_builder.functions import Count, Min, Sum
from frappe.utils import add_days, cint, flt, get_datetime, getdate, today

import erpnext
from erpnext.accounts.utils import get_stock_and_account_balance
from erpnext.stock import get_warehouse_account_map
from erpnext.stock.ledger_balance import get_entry_fields
from erpnext.stock.ledger_running import get_ledger_entries_with_running_values


def execute(filters=None):
	if not erpnext.is_perpetual_inventory_enabled(filters.company):
		frappe.throw(
			_("Perpetual inventory required for the company {0} to view this report.").format(filters.company)
		)

	if not filters.get("account"):
		frappe.throw(_("Select the stock Account to compare with the stock value"), frappe.MandatoryError)

	data = get_data(filters)
	columns = get_columns(filters)

	return columns, data


def get_unsync_date(filters):
	date = filters.from_date
	if not date:
		date = (frappe.qb.from_("Stock Ledger Entry").select(Min(Field("posting_date")))).run()
		date = date[0][0]

	if not date:
		return

	while getdate(date) <= getdate(today()):
		account_bal, stock_bal, warehouse_list = get_stock_and_account_balance(
			posting_date=date, company=filters.company, account=filters.account
		)

		if abs(account_bal - stock_bal) > 0.1:
			return date

		date = add_days(date, 1)


def get_data(report_filters):
	from_date = report_filters.from_date or get_unsync_date(report_filters)
	if not from_date:
		return []

	warehouses = get_account_warehouses(report_filters.company, report_filters.account)
	if warehouses == []:
		return []

	entries = get_entries_from(from_date, report_filters.company, warehouses)
	running_values = get_stock_values_before(from_date, report_filters.company, entries)

	result = []
	for data in entries:
		key = (data.item_code, data.warehouse)
		expected_stock_value = flt(running_values.get(key)) + flt(data.stock_value_difference)
		if abs(flt(data.stock_value) - expected_stock_value) > 0.1:
			data.difference_value = abs(flt(data.stock_value) - expected_stock_value)
			data.expected_stock_value = expected_stock_value
			result.append(data)

		running_values[key] = expected_stock_value

	return result


def get_account_warehouses(company, account):
	stock_account = frappe.qb.DocType("Account")
	no_of_stock_accounts = (
		frappe.qb.from_(stock_account)
		.select(Count(stock_account.name))
		.where(
			(stock_account.account_type == "Stock")
			& (stock_account.company == company)
			& (stock_account.is_group == 0)
		)
	).run()[0][0]
	if cint(no_of_stock_accounts) <= 1:
		return None

	return [
		warehouse
		for warehouse, details in get_warehouse_account_map(company).items()
		if details.account == account and not details.is_group
	]


def get_entries_from(from_date, company, warehouses=None):
	sle = frappe.qb.DocType("Stock Ledger Entry")
	query = (
		frappe.qb.from_(sle)
		.select(*get_entry_fields(sle))
		.where(
			(sle.posting_date >= from_date)
			& (sle.company == company)
			& (sle.is_cancelled == 0)
			& sle.correction_of.isnull()
		)
		.orderby(sle.posting_datetime, sle.creation, sle.name)
	)
	if warehouses:
		query = query.where(sle.warehouse.isin(warehouses))

	return get_ledger_entries_with_running_values(query.run(as_dict=True), get_datetime(from_date))


def get_stock_values_before(from_date, company, entries):
	if not entries:
		return {}

	sle = frappe.qb.DocType("Stock Ledger Entry")
	rows = (
		frappe.qb.from_(sle)
		.select(sle.item_code, sle.warehouse, Sum(sle.stock_value_difference))
		.where(
			(sle.posting_date < from_date)
			& (sle.company == company)
			& (sle.is_cancelled == 0)
			& (sle.item_code.isin({row.item_code for row in entries}))
			& (sle.warehouse.isin({row.warehouse for row in entries}))
		)
		.groupby(sle.item_code, sle.warehouse)
	).run()

	return {(item_code, warehouse): flt(value) for item_code, warehouse, value in rows}


def get_columns(filters):
	return [
		{
			"label": _("Stock Ledger ID"),
			"fieldname": "name",
			"fieldtype": "Link",
			"options": "Stock Ledger Entry",
			"width": "80",
		},
		{"label": _("Posting Date"), "fieldname": "posting_date", "fieldtype": "Date"},
		{"label": _("Posting Time"), "fieldname": "posting_time", "fieldtype": "Time"},
		{
			"label": _("Voucher Type"),
			"fieldname": "voucher_type",
			"fieldtype": "Link",
			"options": "DocType",
			"width": "110",
		},
		{
			"label": _("Voucher No"),
			"fieldname": "voucher_no",
			"fieldtype": "Dynamic Link",
			"options": "voucher_type",
			"width": "110",
		},
		{
			"label": _("Item Code"),
			"fieldname": "item_code",
			"fieldtype": "Link",
			"options": "Item",
			"width": "110",
		},
		{
			"label": _("Warehouse"),
			"fieldname": "warehouse",
			"fieldtype": "Link",
			"options": "Warehouse",
			"width": "110",
		},
		{
			"label": _("Expected Stock Value"),
			"fieldname": "expected_stock_value",
			"fieldtype": "Currency",
			"width": "150",
		},
		{"label": _("Stock Value"), "fieldname": "stock_value", "fieldtype": "Currency", "width": "120"},
		{
			"label": _("Difference Value"),
			"fieldname": "difference_value",
			"fieldtype": "Currency",
			"width": "150",
		},
	]
