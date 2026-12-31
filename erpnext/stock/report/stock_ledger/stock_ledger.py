# Copyright (c) 2015, Frappe Technologies Pvt. Ltd. and Contributors
# License: GNU General Public License v3. See license.txt


import copy

import frappe
from frappe import _
from frappe.core.doctype.user_permission.user_permission import get_user_permissions
from frappe.permissions import get_allowed_docs_for_doctype
from frappe.query_builder.functions import IfNull, Sum
from frappe.utils import cint, escape_html, flt, get_datetime
from pypika import Order
from pypika.analytics import RowNumber

from erpnext.accounts.report.utils import validate_date_range
from erpnext.stock.doctype.inventory_dimension.inventory_dimension import get_inventory_dimensions
from erpnext.stock.doctype.warehouse.warehouse import apply_warehouse_filter
from erpnext.stock.report.utils import prepare_serial_batch_report
from erpnext.stock.services.inventory_dimension_service import join_dimensions
from erpnext.stock.utils import (
	is_reposting_item_valuation_in_progress,
	update_included_uom_in_report,
)


def execute(filters=None):
	validate_date_range(filters)
	is_reposting_item_valuation_in_progress()
	include_uom = filters.get("include_uom")
	columns = get_columns(filters)
	items = get_items(filters)
	if items == [] or not apply_permitted_warehouses(filters):
		return columns, []

	sl_entries = get_stock_ledger_entries(filters, items)
	item_details = get_item_details(items, sl_entries, include_uom)

	inv_dimension_key = []
	inv_dimension_wise_value = get_inv_dimension_wise_value(filters)
	if inv_dimension_wise_value:
		for key in inv_dimension_wise_value:
			value = inv_dimension_wise_value[key]
			if isinstance(value, list):
				inv_dimension_key.extend(value)
			else:
				inv_dimension_key.append(value)

	inv_dimension_opening = []
	if filters.get("batch_no"):
		opening_row = get_opening_balance_from_batch(filters, columns, sl_entries)
	elif inv_dimension_wise_value:
		inv_dimension_opening = get_opening_balance_for_inv_dimension(
			filters, inv_dimension_wise_value, items
		)
		opening_row = get_inv_dimension_opening_row(inv_dimension_opening)
	else:
		opening_row = get_opening_balance(filters, columns, sl_entries, inv_dimension_wise_value)

	precision = cint(frappe.db.get_single_value("System Settings", "float_precision"))
	bundle_details = {}

	if filters.get("segregate_serial_batch_bundle") or filters.get("batch_no"):
		bundle_details = get_serial_batch_bundle_details(sl_entries, filters)

	data = []
	conversion_factors = []
	opening_rows = opening_row if isinstance(opening_row, list) else ([opening_row] if opening_row else [])
	opening_conversion_factor = get_opening_conversion_factor(filters, item_details) if include_uom else 0
	for row in opening_rows:
		data.append(row)
		conversion_factors.append(opening_conversion_factor)

	actual_qty = stock_value = 0
	if opening_rows:
		actual_qty = opening_rows[0].get("qty_after_transaction", 0)
		stock_value = opening_rows[0].get("stock_value", 0)

	batch_balance_dict = frappe._dict({})
	if actual_qty and filters.get("batch_no"):
		batch_balance_dict[filters.batch_no] = [actual_qty, stock_value]

	inv_dimension_wise_dict = frappe._dict({})
	set_opening_row_for_inv_dimension(inv_dimension_wise_dict, inv_dimension_key, inv_dimension_opening)

	item_wh_wise_prev_sle = {}
	for sle in sl_entries:
		item_detail = item_details[sle.item_code]

		sle.update(item_detail)
		bundle_info = bundle_details.get(sle.inventory_bundle)
		if bundle_info and not filters.get("segregate_serial_batch_bundle"):
			set_bundle_qty_and_value(sle, bundle_info)
		elif bundle_info:
			segregated_entries = get_segregated_bundle_entries(sle, bundle_info, batch_balance_dict, filters)
			data.extend(segregated_entries)
			if include_uom:
				conversion_factors.extend([item_detail.conversion_factor] * len(segregated_entries))
			continue

		if inv_dimension_key:
			set_balance_value_for_inv_dimesion(inv_dimension_key, inv_dimension_wise_dict, sle)

		if filters.get("batch_no"):
			actual_qty += flt(sle.actual_qty, precision)
			stock_value += sle.stock_value_difference
			if sle.batch_no:
				if not batch_balance_dict.get(sle.batch_no):
					batch_balance_dict[sle.batch_no] = [0, 0]

				batch_balance_dict[sle.batch_no][0] += sle.actual_qty
				batch_balance_dict[sle.batch_no][1] += sle.stock_value_difference

			if filters.get("segregate_serial_batch_bundle"):
				actual_qty = batch_balance_dict[sle.batch_no][0]

			if sle.voucher_type == "Stock Reconciliation" and not sle.actual_qty:
				actual_qty = sle.qty_after_transaction
				stock_value = sle.stock_value

			sle.update(
				{
					"qty_after_transaction": actual_qty,
					"stock_value": stock_value,
					"valuation_rate": flt(stock_value) / flt(actual_qty) if actual_qty else 0,
				}
			)

		sle.update({"in_qty": max(sle.actual_qty, 0), "out_qty": min(sle.actual_qty, 0)})

		if sle.actual_qty < 0:
			sle["in_out_rate"] = flt(sle.stock_value_difference / sle.actual_qty)
			sle["incoming_rate"] = 0

		elif sle.voucher_type == "Stock Reconciliation" and sle.actual_qty < 0:
			sle["in_out_rate"] = sle.valuation_rate

		if (
			sle.voucher_type == "Stock Reconciliation"
			and not sle.in_qty
			and not sle.out_qty
			and not sle.actual_qty
		):
			set_reconciliation_in_out_qty(sle, item_wh_wise_prev_sle.get((sle.item_code, sle.warehouse)))

		item_wh_wise_prev_sle[(sle.item_code, sle.warehouse)] = sle
		data.append(sle)

		if include_uom:
			conversion_factors.append(item_detail.conversion_factor)

	update_included_uom_in_report(columns, data, include_uom, conversion_factors)
	return prepare_serial_batch_report(columns, data, serial_fields=("serial_no",))


def formatter(value, column, data, default_formatter):
	if column.get("serial_batch"):
		return escape_html(value)

	value = default_formatter(value, column, data)
	if column.fieldname == "out_qty" and data.out_qty < 0:
		value = f"<span style='color:red'>{value}</span>"
	elif column.fieldname == "in_qty" and data.in_qty > 0:
		value = f"<span style='color:green'>{value}</span>"

	return value


def set_bundle_qty_and_value(sle, bundle_info):
	"""Keep only the qty and value of the filtered batch, as a bundle can hold other batches too."""
	sle.actual_qty = sum(flt(row.qty) for row in bundle_info)
	sle.stock_value_difference = sum(flt(row.stock_value_difference) for row in bundle_info)


def set_reconciliation_in_out_qty(sle, prev_sle):
	bal_qty = prev_sle.get("qty_after_transaction", 0) if prev_sle else get_qty_before_entry(sle)

	qty = sle.qty_after_transaction - flt(bal_qty)
	if qty > 0:
		sle.in_qty = qty
	elif qty < 0:
		sle.out_qty = qty


def get_qty_before_entry(entry):
	sle = frappe.qb.DocType("Stock Ledger Entry")
	result = (
		frappe.qb.from_(sle)
		.select(sle.qty_after_transaction)
		.where(
			(sle.item_code == entry.item_code)
			& (sle.warehouse == entry.warehouse)
			& (sle.is_cancelled == 0)
			& (
				(sle.posting_datetime < entry.date)
				| ((sle.posting_datetime == entry.date) & (sle.creation < entry.creation))
			)
		)
		.orderby(sle.posting_datetime, order=Order.desc)
		.orderby(sle.creation, order=Order.desc)
		.limit(1)
	).run()

	return result[0][0] if result else 0


def get_opening_conversion_factor(filters, item_details):
	item_codes = filters.get("item_code") or []
	if len(item_codes) != 1 or item_codes[0] not in item_details:
		return 0

	return item_details[item_codes[0]].get("conversion_factor") or 0


def set_opening_row_for_inv_dimension(inv_dimension_wise_dict, inv_dimension_key, inv_dimension_opening):
	for row in inv_dimension_opening or []:
		opening_key = tuple([*inv_dimension_key, row.item_code, row.warehouse])
		inv_dimension_wise_dict[opening_key] = {
			"qty_after_transaction": flt(row.qty_after_transaction),
			"dimension_stock_value": flt(row.stock_value),
		}


def set_balance_value_for_inv_dimesion(inv_dimension_key, inv_dimension_wise_dict, sle):
	new_key = copy.deepcopy(inv_dimension_key)
	new_key.extend([sle.item_code, sle.warehouse])
	new_key = tuple(new_key)

	if new_key not in inv_dimension_wise_dict:
		inv_dimension_wise_dict[new_key] = {"qty_after_transaction": 0, "dimension_stock_value": 0}

	inv_dimesion_value = inv_dimension_wise_dict[new_key]
	inv_dimesion_value["qty_after_transaction"] += sle.actual_qty
	inv_dimesion_value["dimension_stock_value"] += sle.stock_value_difference
	sle.update(
		{
			"qty_after_transaction": inv_dimesion_value["qty_after_transaction"],
			"stock_value": inv_dimesion_value["dimension_stock_value"],
		}
	)


def get_segregated_bundle_entries(sle, bundle_details, batch_balance_dict, filters):
	segregated_entries = []
	qty_before_transaction = sle.qty_after_transaction - sle.actual_qty
	stock_value_before_transaction = sle.stock_value - sle.stock_value_difference

	for row in bundle_details:
		new_sle = copy.deepcopy(sle)
		new_sle.update(row)
		new_sle.update(
			{
				"in_out_rate": flt(new_sle.stock_value_difference / row.qty) if row.qty < 0 else 0,
				"in_qty": row.qty if row.qty > 0 else 0,
				"out_qty": row.qty if row.qty < 0 else 0,
				"qty_after_transaction": qty_before_transaction + row.qty,
				"stock_value": stock_value_before_transaction + new_sle.stock_value_difference,
				"incoming_rate": row.incoming_rate if row.qty > 0 else 0,
			}
		)

		if filters.get("batch_no") and row.batch_no:
			if not batch_balance_dict.get(row.batch_no):
				batch_balance_dict[row.batch_no] = [0, 0]

			batch_balance_dict[row.batch_no][0] += row.qty
			batch_balance_dict[row.batch_no][1] += row.stock_value_difference

			new_sle.update(
				{
					"qty_after_transaction": batch_balance_dict[row.batch_no][0],
					"stock_value": batch_balance_dict[row.batch_no][1],
				}
			)

		qty_before_transaction += row.qty
		stock_value_before_transaction += new_sle.stock_value_difference

		new_sle.valuation_rate = (
			flt(new_sle.stock_value) / flt(new_sle.qty_after_transaction)
			if new_sle.qty_after_transaction
			else 0
		)

		segregated_entries.append(new_sle)

	return segregated_entries


def get_serial_batch_bundle_details(sl_entries, filters=None):
	bundle_details = []
	for sle in sl_entries:
		if sle.inventory_bundle:
			bundle_details.append(sle.inventory_bundle)

	if not bundle_details:
		return frappe._dict({})

	query_filers = {"inventory_bundle": ("in", bundle_details)}
	if filters.get("batch_no"):
		query_filers["batch_no"] = filters.batch_no

	_bundle_details = frappe._dict({})
	batch_entries = frappe.get_all(
		"Serial and Batch Valuation",
		filters=query_filers,
		fields=[
			"inventory_bundle",
			"qty",
			"incoming_rate",
			"stock_value_difference",
			"batch_no",
			"serial_no",
		],
		order_by="inventory_bundle, idx",
	)
	for entry in batch_entries:
		_bundle_details.setdefault(entry.inventory_bundle, []).append(entry)

	return _bundle_details


def get_columns(filters):
	columns = [
		{"label": _("Date"), "fieldname": "date", "fieldtype": "Datetime", "width": 150},
		{
			"label": _("Item"),
			"fieldname": "item_code",
			"fieldtype": "Link",
			"options": "Item",
			"width": 100,
		},
		{"label": _("Item Name"), "fieldname": "item_name", "width": 100},
		{
			"label": _("Stock UOM"),
			"fieldname": "stock_uom",
			"fieldtype": "Link",
			"options": "UOM",
			"width": 90,
		},
	]

	for dimension in get_inventory_dimensions():
		columns.append(
			{
				"label": _(dimension.doctype),
				"fieldname": dimension.fieldname,
				"fieldtype": "Link",
				"options": dimension.doctype,
				"width": 110,
			}
		)

	columns.extend(
		[
			{
				"label": _("In Qty"),
				"fieldname": "in_qty",
				"fieldtype": "Float",
				"width": 80,
				"convertible": "qty",
			},
			{
				"label": _("Out Qty"),
				"fieldname": "out_qty",
				"fieldtype": "Float",
				"width": 80,
				"convertible": "qty",
			},
			{
				"label": _("Balance Qty"),
				"fieldname": "qty_after_transaction",
				"fieldtype": "Float",
				"width": 100,
				"convertible": "qty",
			},
			{
				"label": _("Warehouse"),
				"fieldname": "warehouse",
				"fieldtype": "Link",
				"options": "Warehouse",
				"width": 150,
			},
			{
				"label": _("Item Group"),
				"fieldname": "item_group",
				"fieldtype": "Link",
				"options": "Item Group",
				"width": 100,
			},
			{
				"label": _("Brand"),
				"fieldname": "brand",
				"fieldtype": "Link",
				"options": "Brand",
				"width": 100,
			},
			{"label": _("Description"), "fieldname": "description", "width": 200},
			{
				"label": _("Incoming Rate"),
				"fieldname": "incoming_rate",
				"fieldtype": "Currency",
				"width": 110,
				"options": "Company:company:default_currency",
				"convertible": "rate",
			},
			{
				"label": _("Avg Rate (Balance Stock)"),
				"fieldname": "valuation_rate",
				"fieldtype": filters.valuation_field_type,
				"width": 180,
				"options": "Company:company:default_currency"
				if filters.valuation_field_type == "Currency"
				else None,
				"convertible": "rate",
			},
			{
				"label": _("Outgoing Rate"),
				"fieldname": "in_out_rate",
				"fieldtype": filters.valuation_field_type,
				"width": 140,
				"options": "Company:company:default_currency"
				if filters.valuation_field_type == "Currency"
				else None,
				"convertible": "rate",
			},
			{
				"label": _("Balance Value"),
				"fieldname": "stock_value",
				"fieldtype": "Currency",
				"width": 110,
				"options": "Company:company:default_currency",
			},
			{
				"label": _("Value Change"),
				"fieldname": "stock_value_difference",
				"fieldtype": "Currency",
				"width": 110,
				"options": "Company:company:default_currency",
			},
			{
				"label": _("Voucher Type"),
				"fieldname": "voucher_type",
				"fieldtype": "Link",
				"options": "DocType",
				"width": 110,
			},
			{
				"label": _("Voucher #"),
				"fieldname": "voucher_no",
				"fieldtype": "Dynamic Link",
				"options": "voucher_type",
				"width": 100,
			},
			{
				"label": _("Inventory Bundle"),
				"fieldname": "inventory_bundle",
				"fieldtype": "Link",
				"options": "Inventory Bundle",
				"width": 150,
				"hidden": not filters.get("segregate_serial_batch_bundle"),
			},
			{
				"label": _("Batch"),
				"fieldname": "batch_no",
				"fieldtype": "Link",
				"options": "Batch",
				"width": 100,
				"hidden": not filters.get("segregate_serial_batch_bundle"),
			},
			{
				"label": _("Serial No"),
				"fieldname": "serial_no",
				"fieldtype": "Link",
				"options": "Serial No",
				"width": 100,
				"hidden": not filters.get("segregate_serial_batch_bundle"),
			},
			{
				"label": _("Project"),
				"fieldname": "project",
				"fieldtype": "Link",
				"options": "Project",
				"width": 100,
			},
			{
				"label": _("Company"),
				"fieldname": "company",
				"fieldtype": "Link",
				"options": "Company",
				"width": 110,
			},
		]
	)

	return columns


def get_stock_ledger_entries(filters, items):
	from_date = get_datetime(filters.from_date + " 00:00:00")
	to_date = get_datetime(filters.to_date + " 23:59:59.999999")

	sle = frappe.qb.DocType("Stock Ledger Entry")
	query = (
		frappe.qb.from_(sle)
		.select(
			sle.item_code,
			sle.posting_datetime.as_("date"),
			sle.warehouse,
			sle.posting_date,
			sle.posting_time,
			sle.actual_qty,
			sle.incoming_rate,
			sle.valuation_rate,
			sle.company,
			sle.voucher_type,
			sle.qty_after_transaction,
			sle.stock_value_difference,
			sle.inventory_bundle,
			sle.voucher_no,
			sle.stock_value,
			sle.batch_no,
			sle.serial_no,
			sle.project,
			sle.creation,
			sle.name.as_("stock_ledger_entry"),
		)
		.where((sle.docstatus < 2) & (sle.is_cancelled == 0) & (sle.posting_datetime[from_date:to_date]))
		.orderby(sle.posting_datetime)
		.orderby(sle.creation)
	)

	inventory_dimension_fields = get_inventory_dimension_fields()
	if inventory_dimension_fields:
		query, columns = join_dimensions(query, sle, inventory_dimension_fields)
		for fieldname in inventory_dimension_fields:
			query = query.select(columns[fieldname])
			if values := filters.get(fieldname):
				query = query.where(columns[fieldname].isin([values] if isinstance(values, str) else values))

	if items:
		query = query.where(sle.item_code.isin(items))

	for field in ["voucher_no", "project", "company"]:
		if filters.get(field) and field not in inventory_dimension_fields:
			query = query.where(sle[field] == filters.get(field))

	if filters.get("batch_no"):
		bundles = get_serial_and_batch_bundles(filters)

		if bundles:
			query = query.where((sle.inventory_bundle.isin(bundles)) | (sle.batch_no == filters.batch_no))
		else:
			query = query.where(sle.batch_no == filters.batch_no)

	query = apply_warehouse_filter(query, sle, filters)

	return query.run(as_dict=True)


def get_serial_and_batch_bundles(filters):
	SBB = frappe.qb.DocType("Inventory Bundle")
	SBE = frappe.qb.DocType("Inventory Bundle Entry")

	query = (
		frappe.qb.from_(SBE)
		.inner_join(SBB)
		.on(SBE.parent == SBB.name)
		.select(SBE.parent)
		.where(
			(SBB.docstatus == 1)
			& (SBB.has_batch_no == 1)
			& (SBB.voucher_no.notnull())
			& (SBE.batch_no == filters.batch_no)
		)
	)

	return query.run(pluck=SBE.parent)


def get_inventory_dimension_fields():
	return [dimension.fieldname for dimension in get_inventory_dimensions()]


def get_items(filters):
	item = frappe.qb.DocType("Item")
	query = frappe.qb.get_query("Item", fields=["name"], ignore_permissions=False)
	conditions = []

	if item_codes := filters.get("item_code"):
		conditions.append(item.name.isin(item_codes))

	else:
		if brand := filters.get("brand"):
			condition = item.brand.isin(brand) if isinstance(brand, list) else item.brand == brand
			conditions.append(condition)

		if filters.get("item_group") and (
			condition := get_item_group_condition(filters.get("item_group"), item)
		):
			conditions.append(condition)

	items = None
	if conditions:
		for condition in conditions:
			query = query.where(condition)

		items = [r[0] for r in query.run()]

	return items


def get_item_details(items, sl_entries, include_uom):
	item_details = {}
	if not items:
		items = list(set(d.item_code for d in sl_entries))

	if not items:
		return item_details

	item = frappe.qb.DocType("Item")
	query = (
		frappe.qb.from_(item)
		.select(item.name, item.item_name, item.description, item.item_group, item.brand, item.stock_uom)
		.where(item.name.isin(items))
	)

	if include_uom:
		ucd = frappe.qb.DocType("UOM Conversion Detail")
		query = (
			query.left_join(ucd)
			.on((ucd.parent == item.name) & (ucd.uom == include_uom))
			.select(ucd.conversion_factor)
		)

	res = query.run(as_dict=True)

	for item in res:
		item_details.setdefault(item.name, item)

	return item_details


# TODO: THIS IS NOT USED
def get_sle_conditions(filters):
	conditions = []
	if filters.get("warehouse"):
		warehouse_condition = get_warehouse_condition(filters.get("warehouse"))
		if warehouse_condition:
			conditions.append(warehouse_condition)
	if filters.get("voucher_no"):
		conditions.append("voucher_no=%(voucher_no)s")
	if filters.get("batch_no"):
		conditions.append("batch_no=%(batch_no)s")
	if filters.get("project"):
		conditions.append("project=%(project)s")

	for dimension in get_inventory_dimensions():
		if filters.get(dimension.fieldname):
			conditions.append(f"{dimension.fieldname} in %({dimension.fieldname})s")

	return "and {}".format(" and ".join(conditions)) if conditions else ""


def get_opening_balance_from_batch(filters, columns, sl_entries):
	batch_item = frappe.db.get_value("Batch", filters.batch_no, "item")
	if batch_item and not frappe.has_permission("Item", "read", batch_item):
		return {
			"item_code": _("'Opening'"),
			"qty_after_transaction": 0.0,
			"valuation_rate": 0.0,
			"stock_value": 0.0,
		}

	query_filters = {
		"batch_no": filters.batch_no,
		"docstatus": 1,
		"is_cancelled": 0,
		"posting_date": ("<", filters.from_date),
		"company": filters.company,
	}

	if value := filters.get("item_code"):
		query_filters["item_code"] = ("in", value)

	warehouses = get_matching_warehouses(filters.get("warehouse"))
	if warehouses:
		query_filters["warehouse"] = ("in", warehouses)

	opening_data = frappe.get_all(
		"Stock Ledger Entry",
		fields=[
			{"SUM": "actual_qty", "as": "qty_after_transaction"},
			{"SUM": "stock_value_difference", "as": "stock_value"},
		],
		filters=query_filters,
	)[0]

	for field in ["qty_after_transaction", "stock_value", "valuation_rate"]:
		if opening_data.get(field) is None:
			opening_data[field] = 0.0

	table = frappe.qb.DocType("Stock Ledger Entry")
	sabb_table = frappe.qb.DocType("Serial and Batch Valuation")
	query = (
		frappe.qb.from_(table)
		.inner_join(sabb_table)
		.on(table.inventory_bundle == sabb_table.inventory_bundle)
		.select(
			Sum(sabb_table.qty).as_("qty"),
			Sum(sabb_table.stock_value_difference).as_("stock_value"),
		)
		.where(
			(sabb_table.batch_no == filters.batch_no)
			& (sabb_table.docstatus == 1)
			& (table.posting_date < filters.from_date)
			& (table.is_cancelled == 0)
		)
	)

	if warehouses:
		query = query.where(table.warehouse.isin(warehouses))

	for field in ["item_code", "company"]:
		value = filters.get(field)

		if not value:
			continue

		if isinstance(value, list | tuple):
			query = query.where(table[field].isin(value))

		else:
			query = query.where(table[field] == value)

	bundle_data = query.run(as_dict=True)

	if bundle_data:
		opening_data.qty_after_transaction += flt(bundle_data[0].qty)
		opening_data.stock_value += flt(bundle_data[0].stock_value)
		if opening_data.qty_after_transaction:
			opening_data.valuation_rate = flt(opening_data.stock_value) / flt(
				opening_data.qty_after_transaction
			)

	return {
		"item_code": _("'Opening'"),
		"qty_after_transaction": opening_data.qty_after_transaction,
		"valuation_rate": opening_data.valuation_rate,
		"stock_value": opening_data.stock_value,
	}


def get_opening_balance(filters, columns, sl_entries, inv_dimension_wise_value=None):
	if not (filters.item_code and filters.warehouse and filters.from_date):
		return

	item_codes = filters.item_code
	if isinstance(item_codes, str):
		item_codes = [item_codes]

	warehouses = get_matching_warehouses(filters.warehouse)
	if not warehouses:
		return

	sle_doctype = frappe.qb.DocType("Stock Ledger Entry")
	sr_doctype = frappe.qb.DocType("Stock Reconciliation")

	opening_reco_query = (
		frappe.qb.from_(sle_doctype)
		.inner_join(sr_doctype)
		.on(sle_doctype.voucher_no == sr_doctype.name)
		.select(sle_doctype.voucher_no)
		.where(sle_doctype.docstatus < 2)
		.where(sle_doctype.is_cancelled == 0)
		.where(sle_doctype.item_code.isin(item_codes))
		.where(sle_doctype.warehouse.isin(warehouses))
		.where(sle_doctype.voucher_type == "Stock Reconciliation")
		.where(sle_doctype.posting_date == filters.from_date)
		.where(sr_doctype.purpose == "Opening Stock")
	)

	opening_reco_vouchers = set(opening_reco_query.run(pluck=True))

	if opening_reco_vouchers:
		sl_entries[:] = [sle for sle in sl_entries if sle.get("voucher_no") not in opening_reco_vouchers]

	sle_cond = sle_doctype.posting_date < filters.from_date
	if opening_reco_vouchers:
		sle_cond = sle_cond | (
			(sle_doctype.posting_date == filters.from_date)
			& (sle_doctype.voucher_no.isin(list(opening_reco_vouchers)))
		)

	subq = (
		frappe.qb.from_(sle_doctype)
		.select(
			sle_doctype.qty_after_transaction,
			sle_doctype.stock_value,
			RowNumber()
			.over(sle_doctype.item_code, sle_doctype.warehouse)
			.orderby(sle_doctype.posting_datetime, sle_doctype.creation, sle_doctype.name, order=Order.desc)
			.as_("rn"),
		)
		.where(sle_doctype.docstatus < 2)
		.where(sle_doctype.is_cancelled == 0)
		.where(sle_doctype.item_code.isin(item_codes))
		.where(sle_doctype.warehouse.isin(warehouses))
		.where(sle_cond)
	)

	for field in ["voucher_no", "project", "company"]:
		if filters.get(field):
			subq = subq.where(sle_doctype[field] == filters.get(field))

	inventory_dimension_fields = get_inventory_dimension_fields()
	filtered_fields = [fieldname for fieldname in inventory_dimension_fields if filters.get(fieldname)]
	subq, columns = join_dimensions(subq, sle_doctype, filtered_fields)
	for fieldname in filtered_fields:
		subq = subq.where(columns[fieldname].isin(filters.get(fieldname)))

	query = (
		frappe.qb.from_(subq)
		.select(
			IfNull(Sum(subq.qty_after_transaction), 0.0).as_("total_qty"),
			IfNull(Sum(subq.stock_value), 0.0).as_("total_stock_value"),
		)
		.where(subq.rn == 1)
	)

	res = query.run(as_dict=True)

	total_qty = flt(res[0].total_qty) if res else 0.0
	total_stock_value = flt(res[0].total_stock_value) if res else 0.0
	valuation_rate = flt(total_stock_value / total_qty) if total_qty else 0.0

	return {
		"item_code": _("'Opening'"),
		"qty_after_transaction": total_qty,
		"valuation_rate": valuation_rate,
		"stock_value": total_stock_value,
	}


def apply_permitted_warehouses(filters):
	permitted = get_allowed_docs_for_doctype(
		get_user_permissions().get("Warehouse", []), "Stock Ledger Entry"
	)
	if not permitted:
		return True

	if filters.get("warehouse"):
		selected = set(get_matching_warehouses(filters.warehouse))
		permitted = [warehouse for warehouse in permitted if warehouse in selected]

	filters.warehouse = frappe.get_all(
		"Warehouse", filters={"name": ("in", permitted or [""]), "is_group": 0}, pluck="name"
	)
	return bool(filters.warehouse)


def get_matching_warehouses(warehouses):
	if not warehouses:
		return []

	if isinstance(warehouses, str):
		warehouses = [warehouses]

	warehouse_details = frappe.get_all(
		"Warehouse",
		filters={"name": ("in", warehouses)},
		fields=["lft", "rgt"],
	)

	if not warehouse_details:
		return warehouses

	wh = frappe.qb.DocType("Warehouse")
	cond = None
	for d in warehouse_details:
		c = (wh.lft >= d.lft) & (wh.rgt <= d.rgt)
		cond = c if cond is None else (cond | c)

	matching = (frappe.qb.from_(wh).select(wh.name).where(cond)).run(pluck=True)

	return matching if matching else warehouses


def get_warehouse_condition(warehouses):
	if not warehouses:
		return ""

	if isinstance(warehouses, str):
		warehouses = [warehouses]

	warehouse_range = frappe.get_all(
		"Warehouse",
		filters={
			"name": ("in", warehouses),
		},
		fields=["lft", "rgt"],
		as_list=True,
	)

	if not warehouse_range:
		return ""

	alias = "wh"
	conditions = []
	for lft, rgt in warehouse_range:
		conditions.append(f"({alias}.lft >= {lft} and {alias}.rgt <= {rgt})")

	conditions = " or ".join(conditions)

	return f" exists (select name from `tabWarehouse` {alias} \
		where ({conditions}) and warehouse = {alias}.name)"


def get_item_group_condition(item_group, item_table=None):
	item_group_details = frappe.db.get_value("Item Group", item_group, ["lft", "rgt"], as_dict=1)
	if item_group_details:
		if item_table:
			ig = frappe.qb.DocType("Item Group")
			return item_table.item_group.isin(
				frappe.qb.from_(ig)
				.select(ig.name)
				.where(
					(ig.lft >= item_group_details.lft)
					& (ig.rgt <= item_group_details.rgt)
					& (item_table.item_group == ig.name)
				)
			)
		else:
			return f"item.item_group in (select ig.name from `tabItem Group` ig \
				where ig.lft >= {item_group_details.lft} and ig.rgt <= {item_group_details.rgt} and item.item_group = ig.name)"


def get_opening_balance_for_inv_dimension(filters, inv_dimension_wise_value, items=None):
	if not filters.from_date:
		return []

	sl_doctype = frappe.qb.DocType("Stock Ledger Entry")
	query = (
		frappe.qb.from_(sl_doctype)
		.select(
			sl_doctype.item_code,
			sl_doctype.warehouse,
			Sum(sl_doctype.actual_qty).as_("qty_after_transaction"),
			Sum(sl_doctype.stock_value_difference).as_("stock_value"),
		)
		.where(
			(sl_doctype.posting_date < filters.from_date)
			& (sl_doctype.docstatus < 2)
			& (sl_doctype.is_cancelled == 0)
		)
		.groupby(sl_doctype.item_code, sl_doctype.warehouse)
	)

	if items:
		query = query.where(sl_doctype.item_code.isin(items))
	else:
		permitted_items = frappe.qb.get_query("Item", fields=["name"], ignore_permissions=False)
		query = query.where(sl_doctype.item_code.isin(permitted_items))

	if warehouses := get_matching_warehouses(filters.get("warehouse")):
		query = query.where(sl_doctype.warehouse.isin(warehouses))

	if filters.get("company"):
		query = query.where(sl_doctype.company == filters.company)

	query, columns = join_dimensions(query, sl_doctype, list(inv_dimension_wise_value))
	for key, value in inv_dimension_wise_value.items():
		if isinstance(value, list | tuple):
			query = query.where(columns[key].isin(value))
		else:
			query = query.where(columns[key] == value)

	return query.run(as_dict=True)


def get_inv_dimension_opening_row(inv_dimension_opening):
	if not inv_dimension_opening:
		return frappe._dict({})

	qty = sum(flt(row.qty_after_transaction) for row in inv_dimension_opening)
	stock_value = sum(flt(row.stock_value) for row in inv_dimension_opening)
	return frappe._dict(
		{
			"item_code": _("'Opening'"),
			"qty_after_transaction": qty,
			"stock_value": stock_value,
			"valuation_rate": stock_value / qty if qty else 0,
		}
	)


def get_inv_dimension_wise_value(filters) -> list:
	inv_dimension_key = frappe._dict({})
	for dimension in get_inventory_dimensions():
		if dimension.fieldname in filters and filters.get(dimension.fieldname):
			inv_dimension_key[dimension.fieldname] = filters.get(dimension.fieldname)

	if filters.get("project") and not frappe.get_all(
		"Inventory Dimension", filters={"reference_document": "Project"}
	):
		inv_dimension_key["project"] = filters.get("project")

	return inv_dimension_key
