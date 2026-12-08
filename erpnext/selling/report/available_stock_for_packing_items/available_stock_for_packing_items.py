# Copyright (c) 2015, Frappe Technologies Pvt. Ltd. and Contributors
# License: GNU General Public License v3. See license.txt


import frappe
from frappe.permissions import get_allowed_docs_for_doctype, get_user_permissions
from frappe.utils import floor, flt

from erpnext.stock.doctype.company_restriction.company_restriction import (
	get_allowed_masters_condition,
	get_allowed_warehouses_condition,
)
from erpnext.stock.doctype.packed_item.packed_item import get_component_conversion_factor


def execute(filters=None):
	if not filters:
		filters = {}

	columns = get_columns()
	iwq_map = get_item_warehouse_quantity_map(filters.get("company"))
	item_map = get_item_details(list(iwq_map.keys()))
	data = []
	for sbom, warehouse in iwq_map.items():
		total = 0
		total_qty = 0

		for wh, item_qty in warehouse.items():
			total += 1
			if item_map.get(sbom):
				row = [
					sbom,
					item_map.get(sbom).item_name,
					item_map.get(sbom).description,
					item_map.get(sbom).stock_uom,
					wh,
				]
				available_qty = item_qty
				total_qty += flt(available_qty)
				row += [available_qty]

				if available_qty:
					data.append(row)
					if total == len(warehouse):
						row = ["", "", "Total", "", "", total_qty]
						data.append(row)
	return columns, data


def get_columns():
	columns = [
		"Item Code:Link/Item:100",
		"Item Name::100",
		"Description::120",
		"UOM:Link/UOM:80",
		"Warehouse:Link/Warehouse:100",
		"Quantity::100",
	]

	return columns


def get_item_details(item_codes):
	# only the bundle items actually shown in the report need detail lookup, not the whole catalogue
	if not item_codes:
		return {}
	item_map = {}
	for item in frappe.get_all(
		"Item",
		filters={"name": ["in", item_codes]},
		fields=["name", "item_name", "description", "stock_uom"],
	):
		item_map.setdefault(item.name, item)
	return item_map


def get_item_warehouse_quantity_map(company=None):
	# Components of every active product bundle: (bundle item code, component item, qty per bundle)
	pb = frappe.qb.DocType("Product Bundle")
	pbi = frappe.qb.DocType("Product Bundle Item")
	item = frappe.qb.DocType("Item")
	query = (
		frappe.qb.from_(pbi)
		.inner_join(pb)
		.on(pbi.parent == pb.name)
		.inner_join(item)
		.on(item.name == pbi.item_code)
		.select(pb.new_item_code.as_("parent"), pbi.item_code, pbi.uom, pbi.qty, item.stock_uom)
		.where((pb.is_active == 1) & (pb.docstatus == 1))
	)

	if condition := get_allowed_masters_condition(pb.new_item_code, "Item"):
		query = query.where(condition)

	bundle_components = {}
	for row in query.run(as_dict=True):
		# component qty is in the bundle row's UOM, bins are in the stock UOM
		qty = flt(row.qty) * get_component_conversion_factor(row, row.stock_uom)
		key = (row.parent, row.item_code)
		if key in bundle_components:
			bundle_components[key].qty += qty
		else:
			bundle_components[key] = frappe._dict(parent=row.parent, item_code=row.item_code, qty=qty)

	bundle_components = list(bundle_components.values())
	if not bundle_components:
		return {}

	component_items = list({c.item_code for c in bundle_components})

	bin_projected = {
		(b.item_code, b.warehouse): flt(b.projected_qty) for b in get_component_bins(component_items, company)
	}

	# Only warehouses that hold at least one component can yield a non-zero packable qty; a warehouse
	# missing any component yields MIN()=0 and is dropped below, so scanning every warehouse in the
	# system is wasted work. Scope the loop to warehouses present in the Bin result.
	bin_warehouses = {wh for (_, wh) in bin_projected}

	# For each (bundle, warehouse) the number of complete bundles that can be packed is the
	# MIN over components of (component projected_qty in that warehouse / component qty per bundle).
	# A component with no Bin in a warehouse contributes 0 (the original UNION ALL/NOT EXISTS branch).
	packable_qty = {}
	for component in bundle_components:
		if not component.qty:
			continue
		for warehouse in bin_warehouses:
			qty = bin_projected.get((component.item_code, warehouse), 0) / flt(component.qty)
			key = (component.parent, warehouse)
			packable_qty[key] = min(packable_qty[key], qty) if key in packable_qty else qty

	sbom_map = {}
	for (parent, warehouse), qty in packable_qty.items():
		# strip float-division noise (0.3 / 0.1 == 2.9999…) without rounding away a real fraction (8.99 / 3),
		# then floor: only whole bundles can be packed and negative projected stock cannot
		bundles = max(0, floor(flt(qty, 9)))
		if bundles:
			sbom_map.setdefault(parent, {})[warehouse] = bundles

	return sbom_map


def get_component_bins(component_items, company=None):
	bin_table = frappe.qb.DocType("Bin")
	query = (
		frappe.qb.from_(bin_table)
		.select(bin_table.item_code, bin_table.warehouse, bin_table.projected_qty)
		.where(bin_table.item_code.isin(component_items))
	)

	if company:
		query = query.where(bin_table.company == company)

	if condition := get_allowed_warehouses_condition(bin_table.warehouse):
		query = query.where(condition)

	if warehouses := get_user_permitted_warehouses():
		query = query.where(bin_table.warehouse.isin(warehouses))

	return query.run(as_dict=True)


def get_user_permitted_warehouses():
	# Warehouse user permissions that apply to Bin; an empty set means no restriction, matching how
	# Frappe itself scopes link fields by User Permission (applicable_for)
	warehouse_permissions = get_user_permissions(frappe.session.user).get("Warehouse") or []
	return get_allowed_docs_for_doctype(warehouse_permissions, "Bin")
