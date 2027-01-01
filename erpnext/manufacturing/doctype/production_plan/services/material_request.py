# Copyright (c) 2017, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt

"""Material Request planning and creation for a Production Plan.

Consolidates the former ``material_planning``, ``material_request_items`` and
``material_request_helpers`` modules. Also re-exports the planning helpers so
existing imports of ``...services.material_planning`` keep working through here.
"""

import copy
import json
from collections import defaultdict
from decimal import ROUND_CEILING, Decimal

import frappe
from frappe import _, msgprint
from frappe.model.document import Document
from frappe.query_builder.functions import Sum
from frappe.utils import add_days, ceil, cint, comma_and, flt, get_link_to_form, getdate, nowdate
from frappe.utils.csvutils import build_csv_response

from erpnext.manufacturing.doctype.production_plan.services.bom_explosion import (
	get_exploded_items,
	get_subitems,
)
from erpnext.manufacturing.doctype.production_plan.services.planning_queries import (
	_get_bin_details,
	aggregate_bin_details,
	get_item_data,
	get_plan_process_loss_percentage,
	get_qty_before_process_loss,
	get_sales_orders,
	get_uom_conversion_factor,
	get_warehouse_list,
	set_default_warehouses,
)
from erpnext.manufacturing.doctype.production_plan.services.sub_assembly import (
	reset_shared_temporary_names,
)
from erpnext.manufacturing.doctype.production_plan.services.sub_assembly_queries import (
	get_raw_materials_of_sub_assembly_items,
	get_sub_assembly_items,
)
from erpnext.manufacturing.scheduling.plan_adapter import get_supplier_lead_times
from erpnext.setup.doctype.item_group.item_group import get_item_group_defaults
from erpnext.stock.doctype.item.item import get_item_defaults
from erpnext.stock.get_item_details import get_conversion_factor


class MaterialRequestService:
	def __init__(self, doc):
		self.doc = doc

	def validate_mr_subcontracted(self):
		for row in self.doc.mr_items:
			if row.material_request_type != "Subcontracting":
				continue
			if not frappe.db.get_value("Item", row.item_code, "is_sub_contracted_item"):
				frappe.throw(
					_("Item {0} is not a subcontracted item").format(row.item_code),
					title=_("Invalid Item"),
				)

	def make_material_request(self):
		"""Create Material Requests grouped by Sales Order and Material Request Type"""
		self.validate_mr_subcontracted()

		material_request_map = {}
		material_request_list = []
		draft_qty = self.get_draft_requested_qty()
		for item in self.doc.mr_items:
			qty_to_request = flt(
				flt(item.quantity)
				- flt(item.requested_qty)
				- flt(draft_qty.get(item.name)) / (flt(item.conversion_factor) or 1),
				item.precision("quantity"),
			)
			if qty_to_request <= 0:
				continue
			if frappe.get_cached_value("UOM", item.uom, "must_be_whole_number"):
				qty_to_request = ceil(qty_to_request)
			self._add_item_to_material_request(
				item, qty_to_request, material_request_map, material_request_list
			)

		if not material_request_list:
			msgprint(_("All items are already requested"))
			return

		self._submit_material_requests(material_request_list)

	def get_draft_requested_qty(self):
		mr_item = frappe.qb.DocType("Material Request Item")
		return frappe._dict(
			(
				frappe.qb.from_(mr_item)
				.select(mr_item.material_request_plan_item, Sum(mr_item.stock_qty))
				.where((mr_item.production_plan == self.doc.name) & (mr_item.docstatus == 0))
				.groupby(mr_item.material_request_plan_item)
			).run()
		)

	def _add_item_to_material_request(
		self, item, qty_to_request, material_request_map, material_request_list
	):
		item_doc = frappe.get_cached_doc("Item", item.item_code)
		material_request_type = item.material_request_type or item_doc.default_material_request_type

		# key for Sales Order:Material Request Type:Customer
		key = "{}:{}:{}".format(item.sales_order, material_request_type, "")
		if key not in material_request_map:
			material_request_map[key] = self._new_material_request(material_request_type)
			material_request_list.append(material_request_map[key])

		schedule_date = item.schedule_date or add_days(nowdate(), cint(item_doc.lead_time_days))
		row = self._material_request_item(item, material_request_type, schedule_date, qty_to_request)
		material_request_map[key].append("items", row)

	def _new_material_request(self, material_request_type):
		mr = frappe.new_doc("Material Request")
		mr.update(
			{
				"transaction_date": nowdate(),
				"status": "Draft",
				"company": self.doc.company,
				"material_request_type": material_request_type,
			}
		)
		return mr

	def _material_request_item(self, item, material_request_type, schedule_date, qty_to_request):
		from_warehouse = item.from_warehouse if material_request_type == "Material Transfer" else None
		# a group warehouse cannot receive stock; it must never reach a Material Request line
		if item.warehouse and frappe.get_cached_value("Warehouse", item.warehouse, "is_group"):
			frappe.throw(
				_("Cannot create Material Request for item {0} in group warehouse {1}.").format(
					frappe.bold(item.item_code), frappe.bold(item.warehouse)
				)
			)
		project = (
			frappe.db.get_value("Sales Order", item.sales_order, "project") if item.sales_order else None
		)
		return {
			"item_code": item.item_code,
			"from_warehouse": from_warehouse,
			"qty": qty_to_request,
			"uom": item.uom,
			"schedule_date": max(getdate(schedule_date), getdate(nowdate())),
			"warehouse": item.warehouse,
			"sales_order": item.sales_order,
			"production_plan": self.doc.name,
			"material_request_plan_item": item.name,
			"project": project,
		}

	def _submit_material_requests(self, material_request_list):
		for material_request in material_request_list:
			material_request.flags.ignore_permissions = 1
			material_request.run_method("set_missing_values")
			material_request.save()
			if self.doc.get("submit_material_request"):
				material_request.submit()

		frappe.flags.mute_messages = False
		if not material_request_list:
			msgprint(_("No material request created"))
			return

		links = [get_link_to_form("Material Request", m.name) for m in material_request_list]
		msgprint(_("{0} created").format(comma_and(links)))


@frappe.whitelist()
def get_items_for_material_requests(
	doc: str | dict | Document,
	warehouses: str | list | None = None,
	get_parent_warehouse_data: bool | int | None = None,
):
	frappe.has_permission("Production Plan", "read", throw=True)

	doc = _normalize_mr_doc(doc)
	_authorize_mr_request(doc, warehouses)
	_validate_group_warehouse_target(doc)
	warehouses = _filter_warehouses(doc, warehouses)
	doc["mr_items"] = []

	po_items = _collect_po_items(doc)
	_validate_po_items(po_items)

	ignore_ordered_qty = _effective_ignore_ordered_qty(doc, po_items)
	so_item_details = _collect_item_details(doc, po_items)
	is_transfer = bool((ignore_ordered_qty or get_parent_warehouse_data) and warehouses)
	transfer_warehouses = set(warehouses) if is_transfer else set()

	mr_items = _build_mr_items(doc, so_item_details, ignore_ordered_qty, transfer_warehouses)
	mr_items = _apply_other_locations(doc, mr_items, warehouses, is_transfer)
	_set_default_suppliers(mr_items, doc.get("company"))
	if doc.get("consider_minimum_order_qty"):
		_apply_minimum_order_qty(mr_items)

	if not mr_items:
		_warn_no_mr_items(doc)
	return mr_items


def _normalize_mr_doc(doc):
	doc = frappe._dict(frappe.parse_json(doc))
	return doc


def _authorize_mr_request(doc, warehouses=None):
	"""Scope a caller-supplied plan to what the caller may see; `doc` is often unsaved, so check only a real name."""
	name = doc.get("name")
	if isinstance(name, str) and frappe.db.exists("Production Plan", name):
		frappe.has_permission("Production Plan", doc=name, throw=True)

	# Every value below arrives through frappe.parse_json, so container elements are untyped: a dict
	# in any of these reaches frappe.db.get_value() in its *name* position and becomes a filter.
	for row in _iter_mr_rows(doc):
		for fieldname in ("item_code", "warehouse", "bom_no", "sales_order", "uom", "purchase_uom"):
			value = row.get(fieldname)
			if value is not None and not isinstance(value, str):
				frappe.throw(_("Invalid {0}").format(fieldname), frappe.PermissionError)

	# The warehouse — not `company` — is what selects whose stock figures come back, so that is what
	# a Company User Permission has to be applied to. Costs nobody who holds no such permission.
	from erpnext.stock.doctype.company_restriction.company_restriction import get_allowed_companies

	allowed_companies = get_allowed_companies(frappe.session.user, "Production Plan")
	if not allowed_companies:
		return

	for warehouse in _iter_mr_warehouses(doc, warehouses):
		company = frappe.db.get_value("Warehouse", warehouse, "company")
		if company and company not in allowed_companies:
			frappe.throw(_("Not permitted for {0}").format(company), frappe.PermissionError)


def _iter_mr_rows(doc):
	for key in ("po_items", "items", "sub_assembly_items"):
		for row in doc.get(key) or []:
			if isinstance(row, dict):
				yield row


def _iter_mr_warehouses(doc, warehouses):
	seen = set()
	for value in (doc.get("for_warehouse"), doc.get("warehouse")):
		if isinstance(value, str) and value:
			seen.add(value)
	for row in _iter_mr_rows(doc):
		value = row.get("warehouse")
		if isinstance(value, str) and value:
			seen.add(value)
	for value in get_warehouse_list(warehouses) if warehouses else []:
		if isinstance(value, str) and value:
			seen.add(value)
	return seen


def _validate_group_warehouse_target(doc):
	# the group only scopes availability; raw materials still need a concrete
	# receiving warehouse, so for_warehouse is required once we generate items.
	if doc.get("raw_material_group_warehouse") and not doc.get("for_warehouse"):
		frappe.throw(
			_("{0} is required to get raw materials when {1} is set.").format(
				frappe.bold(_("For Warehouse")), frappe.bold(_("Raw Material Group Warehouse"))
			)
		)


def _filter_warehouses(doc, warehouses):
	if not warehouses:
		return warehouses

	warehouses = list(set(get_warehouse_list(warehouses)))
	if doc.get("for_warehouse") in warehouses:
		warehouses.remove(doc.get("for_warehouse"))
	return warehouses


def _collect_po_items(doc):
	po_items = doc.get("po_items") if doc.get("po_items") else doc.get("items")
	for sa_row in doc.get("sub_assembly_items") or []:
		sa_row = frappe._dict(sa_row)
		if sa_row.type_of_manufacturing != "Material Request":
			continue
		po_items.append(
			frappe._dict(
				{
					"item_code": sa_row.production_item,
					"required_qty": sa_row.qty,
					"include_exploded_items": 0,
					"planned_start_date": sa_row.schedule_date,
				}
			)
		)
	return po_items


def _validate_po_items(po_items):
	if not po_items or not [row.get("item_code") for row in po_items if row.get("item_code")]:
		frappe.throw(
			_("Items to Manufacture are required to pull the Raw Materials associated with it."),
			title=_("Items Required"),
		)


def _effective_ignore_ordered_qty(doc, po_items):
	if doc.get("ignore_existing_ordered_qty"):
		return doc.get("ignore_existing_ordered_qty")
	return any(data.get("ignore_existing_ordered_qty") for data in po_items)


def _build_sub_assembly_map(doc):
	if not (doc.get("skip_available_sub_assembly_item") and doc.get("sub_assembly_items")):
		return {}

	sub_assembly_items = defaultdict(int)
	for d in doc.get("sub_assembly_items"):
		if d.get("type_of_manufacturing") == "Material Request":
			continue
		key = (d.get("production_item"), d.get("bom_no"), d.get("type_of_manufacturing"))
		sub_assembly_items[key] += get_qty_before_process_loss(
			d.get("qty"), d.get("process_loss_percentage"), d.get("stock_uom")
		)
	return {k[:2]: v for k, v in sub_assembly_items.items()}


def _collect_item_details(doc, po_items):
	company = doc.get("company")
	sub_assembly_items = _build_sub_assembly_map(doc)
	existing_sub_assembly_items = set()
	so_item_details = frappe._dict()
	qty_precision = frappe.get_precision("Material Request Plan Item", "quantity")

	requested_sub_assemblies, planned_sub_assemblies = _get_sub_assemblies_by_plan_row(doc)
	sub_assembly_start_dates = _get_sub_assembly_start_dates(doc)
	all_requested = set().union(*requested_sub_assemblies.values())
	all_planned = {key: value for rows in planned_sub_assemblies.values() for key, value in rows.items()}
	combined = doc.get("combine_sub_items")
	reset_shared_temporary_names(po_items)
	for data in po_items:
		if not data.get("include_exploded_items") and doc.get("sub_assembly_items"):
			data["include_exploded_items"] = 1
		row_name = data.get("name") or data.get("temporary_name")
		data["requested_sub_assemblies"] = (
			all_requested if combined else requested_sub_assemblies.get(row_name, set())
		)
		data["planned_sub_assemblies"] = all_planned if combined else planned_sub_assemblies.get(row_name, {})
		item_details = _item_details_for_row(
			doc, data, company, sub_assembly_items, existing_sub_assembly_items
		)
		# a consolidated plan requests the raw materials of all its orders together
		sales_order = "" if doc.get("combine_items") else data.get("sales_order")
		required_by = _get_earliest_date(data.get("planned_start_date"), *sub_assembly_start_dates[row_name])
		_accumulate_so_items(so_item_details, sales_order, item_details, qty_precision, required_by)
	return so_item_details


def _get_sub_assembly_start_dates(doc):
	start_dates = defaultdict(list)
	for row in doc.get("sub_assembly_items") or []:
		row = frappe._dict(row)
		if row.type_of_manufacturing != "Material Request":
			start_dates[row.production_plan_item].append(row.schedule_date)
	return start_dates


def _get_earliest_date(*dates):
	return min((getdate(date) for date in dates if date), default=None)


def _get_sub_assemblies_by_plan_row(doc):
	"""(item, BOM) of each plan row's sub-assemblies: the ones to request, and the type of the others."""
	requested, planned = defaultdict(set), defaultdict(dict)
	for row in doc.get("sub_assembly_items") or []:
		row = frappe._dict(row)
		key = (row.production_item, row.bom_no)
		if row.type_of_manufacturing == "Material Request":
			requested[row.production_plan_item].add(key)
		else:
			planned[row.production_plan_item][key] = row.type_of_manufacturing
	return requested, planned


def _item_details_for_row(doc, data, company, sub_assembly_items, existing_sub_assembly_items):
	planned_qty = data.get("required_qty") or data.get("planned_qty")
	if data.get("bom_no") and not data.get("required_qty"):
		loss_percentage = get_plan_process_loss_percentage(doc, data.get("bom_no"))
		planned_qty = get_qty_before_process_loss(planned_qty, loss_percentage, data.get("stock_uom"))
	if data.get("bom") or data.get("bom_no"):
		return _bom_item_details(
			doc, data, company, planned_qty, sub_assembly_items, existing_sub_assembly_items
		)
	if data.get("item_code"):
		return _plain_item_details(doc, data, planned_qty)
	return {}


def _bom_item_details(doc, data, company, planned_qty, sub_assembly_items, existing_sub_assembly_items):
	bom_no, include_non_stock_items, include_subcontracted_items = _bom_explosion_flags(doc, data)
	if not planned_qty:
		frappe.throw(_("For row {0}: Enter Planned Qty").format(data.get("idx")))
	if not bom_no:
		return {}
	return _explode_bom_items(
		doc,
		data,
		company,
		bom_no,
		planned_qty,
		include_non_stock_items,
		include_subcontracted_items,
		sub_assembly_items,
		existing_sub_assembly_items,
	)


def _bom_explosion_flags(doc, data):
	if data.get("required_qty"):
		include_subcontracted_items = 1 if data.get("include_exploded_items") else 0
		return data.get("bom"), 1, include_subcontracted_items
	return data.get("bom_no"), doc.get("include_non_stock_items"), doc.get("include_subcontracted_items")


def _explode_bom_items(
	doc,
	data,
	company,
	bom_no,
	planned_qty,
	include_non_stock_items,
	include_subcontracted_items,
	sub_assembly_items,
	existing_sub_assembly_items,
):
	item_details = {}
	if (
		data.get("include_exploded_items")
		and doc.get("skip_available_sub_assembly_item")
		and doc.get("sub_assembly_items")
	):
		return get_raw_materials_of_sub_assembly_items(
			existing_sub_assembly_items,
			item_details,
			company,
			bom_no,
			include_non_stock_items,
			sub_assembly_items,
			planned_qty=planned_qty,
		)
	if (
		data.get("include_exploded_items")
		and include_subcontracted_items
		and not data.get("requested_sub_assemblies")
	):
		return get_exploded_items(
			item_details, company, bom_no, include_non_stock_items, planned_qty=planned_qty, doc=doc
		)
	return get_subitems(
		doc,
		data,
		item_details,
		bom_no,
		company,
		include_non_stock_items,
		include_subcontracted_items,
		1,
		planned_qty=planned_qty,
	)


def _plain_item_details(doc, data, planned_qty):
	item_master = get_item_defaults(data["item_code"], doc.get("company"))
	purchase_uom = item_master.purchase_uom or item_master.stock_uom
	conversion_factor = (
		get_uom_conversion_factor(item_master.name, purchase_uom) if item_master.purchase_uom else 1.0
	)
	return {
		item_master.item_code: frappe._dict(
			{
				"item_name": item_master.item_name,
				"default_bom": doc.bom,
				"purchase_uom": purchase_uom,
				"default_warehouse": item_master.default_warehouse,
				"min_order_qty": item_master.min_order_qty,
				"default_material_request_type": item_master.default_material_request_type,
				"qty": planned_qty or 1,
				"is_sub_contracted": item_master.is_sub_contracted_item,
				"item_code": item_master.name,
				"description": item_master.description,
				"stock_uom": item_master.stock_uom,
				"conversion_factor": conversion_factor,
				"safety_stock": item_master.safety_stock,
			}
		)
	}


def _accumulate_so_items(so_item_details, sales_order, item_details, qty_precision, required_by=None):
	for key, details in item_details.items():
		details.qty = flt(details.qty, qty_precision)
		so_item_details.setdefault(sales_order, frappe._dict())
		if key in so_item_details[sales_order]:
			existing = so_item_details[sales_order][key]
			existing["qty"] = existing.get("qty", 0) + flt(details.qty)
			existing["required_by"] = _get_earliest_date(existing.get("required_by"), required_by)
		else:
			details["required_by"] = required_by
			so_item_details[sales_order][key] = details


def _build_mr_items(doc, so_item_details, ignore_ordered_qty, transfer_warehouses):
	mr_items = []
	consumed_qty = defaultdict(float)
	# raw_material_group_warehouse (optional, group) only widens the availability
	# scope to its child warehouses; material is still received into for_warehouse.
	target_warehouse = doc.get("for_warehouse")
	scope_warehouse = doc.get("raw_material_group_warehouse") or target_warehouse
	company = doc.get("company")
	include_safety_stock = doc.get("include_safety_stock")

	for sales_order, item_dict in so_item_details.items():
		for details in item_dict.values():
			fallback = details.get("source_warehouse") or details.get("default_warehouse")
			row = _mr_item_for_details(
				doc,
				details,
				sales_order,
				company,
				ignore_ordered_qty,
				include_safety_stock,
				scope_warehouse or fallback,
				target_warehouse or fallback,
				consumed_qty,
				transfer_warehouses,
			)
			if row:
				mr_items.append(row)
	return mr_items


def _mr_item_for_details(
	doc,
	details,
	sales_order,
	company,
	ignore_ordered_qty,
	include_safety_stock,
	warehouse,
	target_warehouse,
	consumed_qty,
	transfer_warehouses,
):
	"""When transferring, leave the stock to be transferred out of the shortage, so it is not counted twice."""
	# _get_bin_details scopes to the warehouse's descendants, returning one row per
	# child warehouse; sum them so a group warehouse reflects combined child stock.
	bins = _get_bin_details(details, doc.company, warehouse)
	bin_dict = aggregate_bin_details(bins)
	if details.qty <= 0:
		return None
	shortage_warehouse, shortage_bin = warehouse, bin_dict
	if transfer_warehouses and warehouse != target_warehouse:
		shortage_warehouse = target_warehouse
		shortage_bin = aggregate_bin_details(row for row in bins if row.warehouse == target_warehouse)
	elif transfer_warehouses and not warehouse:
		# no warehouse: availability spans all warehouses, the selected ones included, so leave
		# those out, but keep the item group's default warehouse, which receives the material
		receiving_warehouse = get_item_group_defaults(details.item_code, company).get("default_warehouse")
		shortage_bin = aggregate_bin_details(
			row
			for row in bins
			if row.warehouse == receiving_warehouse or row.warehouse not in transfer_warehouses
		)
	return get_material_request_items(
		doc,
		details,
		sales_order,
		company,
		ignore_ordered_qty,
		include_safety_stock,
		shortage_warehouse,
		target_warehouse,
		bin_dict,
		consumed_qty,
		shortage_bin,
		bool(transfer_warehouses),
	)


def _apply_other_locations(doc, mr_items, warehouses, is_transfer):
	if not is_transfer:
		return mr_items

	new_mr_items = []
	locations_by_item = _get_transfer_locations(mr_items, warehouses, doc.get("company"))
	for item in mr_items:
		get_materials_from_other_locations(
			item,
			warehouses,
			new_mr_items,
			doc.get("company"),
			consider_minimum_order_qty=doc.get("consider_minimum_order_qty"),
			locations=locations_by_item[item.get("item_code")],
		)
	return new_mr_items


def _get_transfer_locations(mr_items, warehouses, company):
	from erpnext.stock.doctype.pick_list.pick_list import get_available_item_locations

	required_qty_by_item = defaultdict(float)
	for item in mr_items:
		required_qty_by_item[item.get("item_code")] += max(
			0, flt(item.get("quantity")) * flt(item.get("conversion_factor"))
		)

	# keep all locations, so a skipped receiving warehouse does not crowd out the others
	return {
		item_code: get_available_item_locations(
			item_code, warehouses, required_qty, company, ignore_validation=True, keep_all_locations=True
		)
		if required_qty > 0
		else []
		for item_code, required_qty in required_qty_by_item.items()
	}


def _set_default_suppliers(mr_items, company):
	procurement_types = ("Purchase", "Subcontracting")
	items = {
		row.get("item_code") for row in mr_items if row.get("material_request_type") in procurement_types
	}
	if not items:
		return

	lead_time_suppliers = _get_default_lead_time_suppliers(items)
	item_default_suppliers = _get_item_default_suppliers(items, company)

	for row in mr_items:
		if row.get("material_request_type") not in procurement_types or row.get("supplier"):
			continue

		item_code = row.get("item_code")
		supplier = lead_time_suppliers.get(item_code) or item_default_suppliers.get(item_code)
		if supplier:
			row["supplier"] = supplier


def _get_default_lead_time_suppliers(items):
	return {
		item_code: row.supplier
		for item_code, rows in get_supplier_lead_times(items).items()
		for row in rows.values()
		if row.is_default
	}


def _get_item_default_suppliers(items, company):
	if not company:
		return {}

	table = frappe.qb.DocType("Item Default")
	rows = (
		frappe.qb.from_(table)
		.select(table.parent, table.default_supplier)
		.where(
			table.parent.isin(list(items))
			& (table.parenttype == "Item")
			& (table.company == company)
			& table.default_supplier.isnotnull()
		)
		.run(as_dict=True)
	)
	return {row.parent: row.default_supplier for row in rows}


def _warn_no_mr_items(doc):
	to_enable = frappe.bold(frappe.get_meta("Production Plan").get_field("ignore_existing_ordered_qty").label)
	warehouse = frappe.bold(doc.get("for_warehouse"))
	message = (
		_(
			"As there are sufficient raw materials, Material Request is not required for Warehouse {0}."
		).format(warehouse)
		+ "<br><br>"
	)
	message += _("If you still want to proceed, please enable {0}.").format(to_enable)
	frappe.msgprint(message, title=_("Note"))


def get_material_request_items(
	doc,
	row,
	sales_order,
	company,
	ignore_existing_ordered_qty,
	include_safety_stock,
	warehouse,
	target_warehouse,
	bin_dict,
	consumed_qty,
	shortage_bin,
	is_transfer=False,
):
	required_qty = _required_qty_for_mr(
		row, ignore_existing_ordered_qty, warehouse, shortage_bin, consumed_qty, include_safety_stock
	)
	item_group_defaults = get_item_group_defaults(row.item_code, company)
	conversion_factor = _mr_purchase_conversion_factor(row)
	min_order_qty = flt(row.get("min_order_qty")) if doc.get("consider_minimum_order_qty") else 0
	return _material_request_item_row(
		row,
		sales_order,
		target_warehouse,
		bin_dict,
		required_qty,
		conversion_factor,
		item_group_defaults,
		min_order_qty,
		is_transfer,
	)


def _required_qty_for_mr(
	row, ignore_existing_ordered_qty, warehouse, bin_dict, consumed_qty, include_safety_stock
):
	safety_stock = flt(row["safety_stock"]) if include_safety_stock else 0
	qty = flt(row.get("qty"))
	projected_qty = max(0, flt(bin_dict.get("projected_qty"))) if ignore_existing_ordered_qty else 0

	key = (row.get("item_code"), warehouse)
	available_qty = projected_qty - consumed_qty[key]
	required_qty = max(0, qty - (available_qty - safety_stock))
	required_qty = _adjust_required_qty_for_uom(row, required_qty)
	consumed_qty[key] += qty - required_qty
	return required_qty


def _apply_minimum_order_qty(mr_items):
	for rows in _purchase_rows_by_item(mr_items).values():
		surplus_qty = 0.0
		for order_rows in _rows_by_sales_order(rows):
			surplus_qty = _apply_minimum_order_qty_to_order(order_rows, surplus_qty)


def _purchase_rows_by_item(mr_items):
	rows_by_item = defaultdict(list)
	for row in mr_items:
		if row.get("material_request_type") not in ("Purchase", "Subcontracting"):
			continue
		if flt(row.get("quantity")) <= 0:
			continue
		key = (
			row.get("item_code"),
			row.get("warehouse"),
			row.get("material_request_type"),
			row.get("supplier"),
		)
		rows_by_item[key].append(row)
	return rows_by_item


def _rows_by_sales_order(rows):
	rows_by_order = defaultdict(list)
	for row in rows:
		rows_by_order[row.get("sales_order")].append(row)
	return rows_by_order.values()


def _apply_minimum_order_qty_to_order(rows, surplus_qty):
	"""Cover the order from an earlier order's surplus, then raise the rest to the minimum.

	Material Requests and Purchase Orders are raised per Sales Order and a Purchase
	Order rejects an item below its minimum, so each order either buys at least the
	minimum or is covered by what an earlier order over-purchased."""
	demand_qty = sum(_stock_quantity(row) for row in rows)
	_cover_from_surplus(rows, surplus_qty)

	min_order_qty = max(flt(row.get("min_order_qty")) for row in rows)
	total_qty = sum(_stock_quantity(row) for row in rows)
	if 0 < total_qty < min_order_qty:
		row = next(row for row in rows if _stock_quantity(row) > 0)
		_set_stock_quantity(row, _stock_quantity(row) + min_order_qty - total_qty)

	purchased_qty = sum(_stock_quantity(row) for row in rows)
	return surplus_qty + purchased_qty - demand_qty


def _cover_from_surplus(rows, surplus_qty):
	for row in rows:
		covered_qty = min(surplus_qty, _stock_quantity(row))
		if covered_qty <= 0:
			break
		_set_stock_quantity(row, _stock_quantity(row) - covered_qty)
		surplus_qty -= covered_qty


def _stock_quantity(row):
	return flt(row.get("quantity")) * (flt(row.get("conversion_factor")) or 1)


def _set_stock_quantity(row, stock_qty):
	conversion_factor = flt(row.get("conversion_factor")) or 1
	quantity = _quantity_in_purchase_uom(stock_qty, conversion_factor, stock_qty)
	if frappe.get_cached_value("UOM", row.get("uom"), "must_be_whole_number"):
		quantity = ceil(quantity)
	row["quantity"] = quantity
	_keep_stock_qty_whole(row, stock_qty)


def _keep_stock_qty_whole(row, stock_qty):
	"""Request ``stock_qty`` in the stock UOM when the row's qty is a fraction of a whole number stock UOM."""
	stock_uom = row.get("stock_uom")
	if not frappe.get_cached_value("UOM", stock_uom, "must_be_whole_number"):
		return

	row_stock_qty = flt(_stock_quantity(row), frappe.get_precision("Material Request Item", "stock_qty"))
	if row_stock_qty.is_integer():
		return

	row.update(
		{"uom": stock_uom, "conversion_factor": 1.0, "quantity": _round_up_whole_uom(stock_qty, stock_uom)}
	)


def _adjust_required_qty_for_uom(row, required_qty):
	if not row["purchase_uom"]:
		row["purchase_uom"] = row["stock_uom"]

	if row["purchase_uom"] != row["stock_uom"]:
		if not (row["conversion_factor"] or frappe.flags.show_qty_in_stock_uom):
			frappe.throw(
				_("UOM Conversion factor ({0} -> {1}) not found for item: {2}").format(
					row["purchase_uom"], row["stock_uom"], row.item_code
				)
			)

	return required_qty


def _quantity_in_purchase_uom(required_qty, conversion_factor, min_order_qty=0):
	"""Convert to purchase UOM; a binding minimum order qty takes the smallest
	representable quantity whose stock equivalent still meets it. The minimum is
	capped at the requirement so a small shortage never rounds down to zero."""
	min_order_qty = min(min_order_qty, required_qty)
	precision = frappe.get_precision("Material Request Plan Item", "quantity")
	quantity = flt(required_qty / conversion_factor, precision)
	if min_order_qty and quantity * conversion_factor < min_order_qty <= required_qty:
		grid = Decimal(10) ** -precision
		exact = Decimal(str(min_order_qty)) / Decimal(str(conversion_factor))
		quantity = flt(exact.quantize(grid, rounding=ROUND_CEILING))
	return quantity


def _round_up_whole_uom(quantity, uom):
	if uom and frappe.get_cached_value("UOM", uom, "must_be_whole_number"):
		return ceil(flt(quantity, frappe.get_precision("Material Request Plan Item", "quantity")))
	return quantity


def _mr_purchase_conversion_factor(row):
	if purchase_uom := _mr_purchase_uom(row):
		return get_conversion_factor(row.item_code, purchase_uom).get("conversion_factor") or 1.0
	return 1.0


def _mr_purchase_uom(row):
	item_details = frappe.get_cached_value("Item", row.item_code, ["purchase_uom", "stock_uom"], as_dict=1)
	if (
		row.get("default_material_request_type") == "Purchase"
		and item_details.purchase_uom
		and item_details.purchase_uom != item_details.stock_uom
	):
		return item_details.purchase_uom


def _material_request_item_row(
	row,
	sales_order,
	warehouse,
	bin_dict,
	required_qty,
	conversion_factor,
	item_group_defaults,
	min_order_qty=0,
	is_transfer=False,
):
	warehouse = (
		warehouse
		or row.get("source_warehouse")
		or row.get("default_warehouse")
		or item_group_defaults.get("default_warehouse")
	)
	uom = _mr_purchase_uom(row) or row.get("stock_uom")
	if is_transfer:  # whole stock UOM; what is left to purchase rounds later
		quantity = _round_up_whole_uom(required_qty, row.get("stock_uom")) / conversion_factor
	else:
		quantity = _round_up_whole_uom(
			_quantity_in_purchase_uom(required_qty, conversion_factor, min_order_qty), uom
		)
	item = {
		"item_code": row.item_code,
		"item_name": row.item_name,
		"quantity": quantity,
		"conversion_factor": conversion_factor,
		"required_bom_qty": row.get("qty"),
		"stock_uom": row.get("stock_uom"),
		"warehouse": warehouse,
		"safety_stock": row.safety_stock,
		"actual_qty": bin_dict.get("actual_qty", 0),
		"projected_qty": bin_dict.get("projected_qty", 0),
		"ordered_qty": bin_dict.get("ordered_qty", 0),
		"reserved_qty_for_production": bin_dict.get("reserved_qty_for_production", 0),
		"planned_qty": bin_dict.get("planned_qty", 0),
		"min_order_qty": row["min_order_qty"],
		"material_request_type": row.get("default_material_request_type"),
		"sales_order": sales_order,
		"description": row.get("description"),
		"uom": uom,
		"main_item_code": row.get("main_bom_item"),
		"from_bom": row.get("main_bom"),
		"schedule_date": row.get("required_by"),
	}
	if not is_transfer:
		_keep_stock_qty_whole(item, required_qty)
	return item


def get_materials_from_other_locations(
	item, warehouses, new_mr_items, company, consider_minimum_order_qty=False, locations=None
):
	if locations is None:
		locations = _get_transfer_locations([item], warehouses, company)[item.get("item_code")]

	required_qty = item.get("quantity")
	if item.get("conversion_factor") and item.get("purchase_uom") != item.get("stock_uom"):
		# Convert qty to stock UOM
		required_qty = required_qty * item.get("conversion_factor")

	first_row = len(new_mr_items)
	required_qty = _transfer_from_locations(item, locations, new_mr_items, required_qty)
	_add_remaining_purchase_request(item, new_mr_items, required_qty, consider_minimum_order_qty)
	_split_required_bom_qty(item, new_mr_items[first_row:])


def _split_required_bom_qty(item, rows):
	"""Share the item's BOM qty across the rows it is split into, so it is reserved once."""
	if not rows:
		return

	precision = frappe.get_precision("Material Request Plan Item", "required_bom_qty")
	remaining_qty = flt(item.get("required_bom_qty"))
	for row in rows[:-1]:
		row["required_bom_qty"] = flt(min(flt(row.get("quantity")), remaining_qty), precision)
		remaining_qty -= row["required_bom_qty"]
	rows[-1]["required_bom_qty"] = flt(remaining_qty, precision)


def _transfer_from_locations(item, locations, new_mr_items, required_qty):
	precision = frappe.get_precision("Material Request Plan Item", "quantity")
	transfers_by_warehouse = {}
	for d in locations:
		if flt(required_qty, precision) <= 0:
			return required_qty

		# stock is not transferred from the receiving warehouse to itself
		if d.get("warehouse") == item.get("warehouse"):
			continue

		quantity = flt(min(required_qty, d.get("qty")), precision)
		if quantity <= 0:
			continue
		d["qty"] -= quantity
		required_qty -= quantity

		warehouse = d.get("warehouse")
		if warehouse in transfers_by_warehouse:
			transfer = transfers_by_warehouse[warehouse]
			transfer["quantity"] = flt(transfer["quantity"] + quantity, precision)
			continue

		new_dict = copy.deepcopy(item)
		new_dict.update(
			{
				"quantity": quantity,
				"material_request_type": "Material Transfer",
				"uom": new_dict.get("stock_uom"),  # internal transfer should be in stock UOM
				"from_warehouse": warehouse,
				"conversion_factor": 1.0,
			}
		)
		transfers_by_warehouse[warehouse] = new_dict
		new_mr_items.append(new_dict)
	return required_qty


def _add_remaining_purchase_request(item, new_mr_items, required_qty, consider_minimum_order_qty=False):
	# raise purchase request for remaining qty
	precision = frappe.get_precision("Material Request Plan Item", "quantity")
	if flt(required_qty, precision) <= 0:
		return

	min_order_qty = flt(item.get("min_order_qty")) if consider_minimum_order_qty else 0
	quantity = _quantity_in_purchase_uom(required_qty, item.get("conversion_factor"), min_order_qty)
	item["quantity"] = _round_up_whole_uom(quantity, item.get("uom"))
	_keep_stock_qty_whole(item, required_qty)
	new_mr_items.append(item)


@frappe.whitelist()
def download_raw_materials(doc: str | dict | Document, warehouses: str | list | None = None):
	frappe.has_permission("Production Plan", "read", throw=True)

	doc = _normalize_mr_doc(doc)
	item_list = [_raw_materials_header()]

	doc.warehouse = None
	frappe.flags.show_qty_in_stock_uom = 1
	items = get_items_for_material_requests(doc, warehouses=warehouses, get_parent_warehouse_data=True)

	_build_download_rows(doc, items, item_list)
	build_csv_response(item_list, doc.name)


def _raw_materials_header():
	return [
		"Item Code",
		"Item Name",
		"Description",
		"Stock UOM",
		"Warehouse",
		"Required Qty as per BOM",
		"Projected Qty",
		"Available Qty In Hand",
		"Ordered Qty",
		"Planned Qty",
		"Reserved Qty for Production",
		"Safety Stock",
		"Required Qty",
		"UOM",
	]


def _build_download_rows(doc, items, item_list):
	precision = frappe.get_precision("Material Request Plan Item", "quantity")
	duplicate_item_wh_list = frappe._dict()
	for d in items:
		key = (d.get("item_code"), d.get("warehouse"))
		if key in duplicate_item_wh_list:
			# transfer rows are in stock UOM and purchase rows in purchase UOM, so add in the row's UOM
			merged = duplicate_item_wh_list[key]
			merged.quantity += _stock_quantity(d) / merged.conversion_factor
			merged.row[12] = flt(merged.quantity, precision)
			merged.row[5] = flt(flt(merged.row[5]) + flt(d.get("required_bom_qty")), precision)
			continue

		rm_data = _raw_material_row(d)
		duplicate_item_wh_list[key] = frappe._dict(
			row=rm_data,
			conversion_factor=flt(d.get("conversion_factor")) or 1,
			quantity=flt(d.get("quantity")),
		)
		item_list.append(rm_data)

		if not doc.get("for_warehouse"):
			_append_other_warehouse_bins(item_list, d, doc)


def _raw_material_row(d):
	return [
		d.get("item_code"),
		d.get("item_name"),
		d.get("description"),
		d.get("stock_uom"),
		d.get("warehouse"),
		d.get("required_bom_qty"),
		d.get("projected_qty"),
		d.get("actual_qty"),
		d.get("ordered_qty"),
		d.get("planned_qty"),
		d.get("reserved_qty_for_production"),
		d.get("safety_stock"),
		d.get("quantity"),
		d.get("uom"),
	]


def _append_other_warehouse_bins(item_list, d, doc):
	row = {"item_code": d.get("item_code")}
	for bin_dict in _get_bin_details(row, doc.company, all_warehouse=True):
		if d.get("warehouse") == bin_dict.get("warehouse"):
			continue

		item_list.append(
			[
				"",
				"",
				"",
				"",
				bin_dict.get("warehouse"),
				"",
				bin_dict.get("projected_qty", 0),
				bin_dict.get("actual_qty", 0),
				bin_dict.get("ordered_qty", 0),
				bin_dict.get("planned_qty", 0),
				bin_dict.get("reserved_qty_for_production", 0),
			]
		)
