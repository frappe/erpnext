from collections import defaultdict

import frappe
from frappe import _
from frappe.query_builder.functions import Sum
from frappe.utils import cint, cstr, flt, format_datetime, get_link_to_form

from erpnext.stock.services.inventory_location_service import is_location_move
from erpnext.stock.utils import get_combine_datetime

from .manufacturing import _check_bom_component_qty, get_bom_items
from .stock_entry_base import BaseStockEntry


def get_outward_rows(ste_details):
	return {
		row.name: row
		for row in frappe.get_all(
			"Stock Entry Detail",
			filters={"name": ("in", ste_details)},
			fields=["name", "item_code", "t_warehouse", "transfer_qty"],
		)
	}


class BaseMaterialTransferStockEntry(BaseStockEntry):
	def set_default_warehouse(self):
		for row in self.doc.items:
			if not row.t_warehouse and self.doc.to_warehouse:
				row.t_warehouse = self.doc.to_warehouse
			if not row.s_warehouse and self.doc.from_warehouse:
				row.s_warehouse = self.doc.from_warehouse

	def validate_warehouse(self):
		for row in self.doc.items:
			if not row.t_warehouse:
				frappe.throw(_("Target Warehouse is required for item {0}").format(row.item_code))
			if not row.s_warehouse:
				frappe.throw(_("Source Warehouse is required for item {0}").format(row.item_code))

		self.validate_transit_warehouses()
		self.validate_stock_in_rows()

	def validate_transit_warehouses(self):
		if not self.doc.add_to_transit:
			return

		target_warehouses = {row.t_warehouse for row in self.doc.items if row.t_warehouse}
		if self.doc.to_warehouse:
			target_warehouses.add(self.doc.to_warehouse)

		if not target_warehouses:
			return

		transit_warehouses = set(
			frappe.get_all(
				"Warehouse",
				filters={
					"name": ("in", list(target_warehouses)),
					"warehouse_type": "Transit",
					"company": self.doc.company,
				},
				pluck="name",
			)
		)

		if self.doc.to_warehouse and self.doc.to_warehouse not in transit_warehouses:
			frappe.throw(
				_(
					"Default Target Warehouse {0} must be a Transit warehouse when Add to Transit is enabled."
				).format(frappe.bold(self.doc.to_warehouse))
			)

		for row in self.doc.items:
			if row.t_warehouse and row.t_warehouse not in transit_warehouses:
				frappe.throw(
					_(
						"Row #{0}: Target Warehouse {1} must be a Transit warehouse when Add to Transit is enabled."
					).format(row.idx, frappe.bold(row.t_warehouse))
				)

	def validate_same_source_target_warehouse(self):
		"""
		Raises: frappe.ValidationError: If warehouses are same and no inventory dimensions differ
		"""

		self.validate_location_moves()
		if not frappe.get_single_value("Stock Settings", "validate_material_transfer_warehouses"):
			return

		from erpnext.stock.doctype.inventory_dimension.inventory_dimension import get_inventory_dimensions

		inventory_dimensions = get_inventory_dimensions()
		for item in self.doc.items:
			if cstr(item.s_warehouse) == cstr(item.t_warehouse) and not is_location_move(item):
				if not inventory_dimensions:
					frappe.throw(
						_(
							"Row #{0}: Source and Target Warehouse cannot be the same for Material Transfer"
						).format(item.idx),
						title=_("Invalid Source and Target Warehouse"),
					)
				else:
					difference_found = False
					for dimension in inventory_dimensions:
						fieldname = (
							dimension.source_fieldname
							if dimension.source_fieldname.startswith("to_")
							else f"to_{dimension.source_fieldname}"
						)
						if (
							item.get(dimension.source_fieldname)
							and item.get(fieldname)
							and item.get(dimension.source_fieldname) != item.get(fieldname)
						):
							difference_found = True
							break
					if not difference_found:
						frappe.throw(
							_(
								"Row #{0}: Source, Target Warehouse and Inventory Dimensions cannot be the exact same for Material Transfer"
							).format(item.idx),
							title=_("Invalid Source and Target Warehouse"),
						)

	def validate_location_moves(self):
		for item in self.doc.items:
			if not is_location_move(item):
				continue

			if item.inventory_location == item.to_inventory_location:
				frappe.throw(
					_("Row #{0}: Source and Target Inventory Location cannot be the same.").format(item.idx)
				)
			if self.doc.additional_costs:
				frappe.throw(
					_(
						"Row #{0}: Additional Costs cannot be added to a transfer within one warehouse, because it does not change the stock value."
					).format(item.idx)
				)

	def validate_posting_datetime_with_outgoing_entry(self):
		"""The stock-in takes the cost of the outgoing entry, so it cannot be posted before it."""
		if not self.doc.outgoing_stock_entry:
			return

		outgoing = frappe.db.get_value(
			"Stock Entry", self.doc.outgoing_stock_entry, ["posting_date", "posting_time"], as_dict=True
		)
		outgoing_datetime = get_combine_datetime(outgoing.posting_date, outgoing.posting_time)
		posting_datetime = get_combine_datetime(self.doc.posting_date, self.doc.posting_time)
		if posting_datetime >= outgoing_datetime:
			return

		frappe.throw(
			_(
				"Posting Date and Time {0} cannot be before {1}, when Stock Entry {2} sent this material."
			).format(
				frappe.bold(format_datetime(posting_datetime)),
				frappe.bold(format_datetime(outgoing_datetime)),
				get_link_to_form("Stock Entry", self.doc.outgoing_stock_entry),
			),
			title=_("Invalid Posting Date and Time"),
		)

	def update_transferred_qty(self):
		if not self.doc.outgoing_stock_entry:
			return

		stock_entries, child_list = self._collect_transferred_qtys()
		if not stock_entries:
			return

		self._bulk_update_transferred_qty(stock_entries, child_list)
		self._update_per_transferred_field()

	def _get_transferred_qty_map(self, ste_details):
		sed = frappe.qb.DocType("Stock Entry Detail")
		return dict(
			(
				frappe.qb.from_(sed)
				.select(sed.ste_detail, Sum(sed.transfer_qty))
				.where((sed.ste_detail.isin(ste_details)) & (sed.docstatus == 1))
				.groupby(sed.ste_detail)
			).run()
		)

	def _validate_item_transferred_qty(self, item, transferred_qty, outward_row):
		if item.docstatus != 1:
			return

		if transferred_qty > flt(outward_row.transfer_qty):
			frappe.throw(
				_("Row {0}: Transferred quantity cannot be greater than the requested quantity.").format(
					item.idx
				)
			)

	def _collect_transferred_qtys(self):
		rows = [item for item in self.doc.items if item.against_stock_entry and item.ste_detail]
		if not rows:
			return {}, []

		ste_details = [item.ste_detail for item in rows]
		outward_rows = get_outward_rows(ste_details)
		transferred_qty_map = self._get_transferred_qty_map(ste_details)

		stock_entries, child_list = {}, []
		for item in rows:
			transferred_qty = flt(transferred_qty_map.get(item.ste_detail))
			self._validate_item_transferred_qty(
				item, transferred_qty, outward_rows.get(item.ste_detail, frappe._dict())
			)
			child_list.append(item.ste_detail)
			stock_entries[(item.against_stock_entry, item.ste_detail)] = transferred_qty
		return stock_entries, child_list

	def validate_stock_in_rows(self):
		rows = [item for item in self.doc.items if item.against_stock_entry and item.ste_detail]
		if not rows:
			return

		outward_rows = get_outward_rows([item.ste_detail for item in rows])
		for item in rows:
			outward_row = outward_rows.get(item.ste_detail)
			if not outward_row:
				continue

			if item.item_code != outward_row.item_code:
				frappe.throw(
					_("Row #{0}: Item {1} does not match item {2} sent by {3}.").format(
						item.idx,
						frappe.bold(item.item_code),
						frappe.bold(outward_row.item_code),
						item.against_stock_entry,
					)
				)

			if item.s_warehouse != outward_row.t_warehouse:
				frappe.throw(
					_("Row #{0}: Item {1} must be taken from {2}, where {3} sent it.").format(
						item.idx,
						frappe.bold(item.item_code),
						frappe.bold(outward_row.t_warehouse),
						item.against_stock_entry,
					)
				)

	def _bulk_update_transferred_qty(self, stock_entries, child_list):
		sed = frappe.qb.DocType("Stock Entry Detail")
		case_expr = self._build_case_expr(sed, stock_entries)
		(
			frappe.qb.update(sed)
			.set(sed.transferred_qty, case_expr.else_(sed.transferred_qty))
			.where(sed.name.isin(child_list))
		).run()

	def _build_case_expr(self, sed, stock_entries):
		from pypika import Case

		case_expr = Case()
		for (parent, name), qty in stock_entries.items():
			case_expr = case_expr.when((sed.parent == parent) & (sed.name == name), qty)
		return case_expr

	def _update_per_transferred_field(self):
		self.doc._update_percent_field_in_targets(self._get_per_transferred_config(), update_modified=True)

	def _get_per_transferred_config(self):
		return {
			"source_dt": "Stock Entry Detail",
			"target_field": "transferred_qty",
			"target_ref_field": "transfer_qty",
			"target_dt": "Stock Entry Detail",
			"join_field": "ste_detail",
			"target_parent_dt": "Stock Entry",
			"target_parent_field": "per_transferred",
			"source_field": "transfer_qty",
			"percent_join_field": "against_stock_entry",
		}


class MaterialTransferStockEntry(BaseMaterialTransferStockEntry):
	def before_validate(self):
		self.set_default_warehouse()

	def validate(self):
		self.validate_warehouse()
		self.validate_same_source_target_warehouse()
		self.validate_returned_qty_within_subcontracting_order()

	def validate_returned_qty_within_subcontracting_order(self):
		"""A Return of Components takes back at most what the order still has at the supplier."""
		if not (self.doc.is_return and self.doc.get("subcontracting_order")):
			return

		order = frappe.get_doc("Subcontracting Order", self.doc.subcontracting_order)
		qty_at_supplier = order.get_raw_material_qty_at_supplier()
		returned_qty = defaultdict(float)
		for row in self.doc.items:
			precision = row.precision("transfer_qty")
			returned_qty[row.item_code] += flt(self.get_stock_qty(row), precision)
			allowed_qty = flt(qty_at_supplier[row.item_code], precision)
			if flt(returned_qty[row.item_code], precision) > allowed_qty:
				frappe.throw(
					_(
						"Row #{0}: Only {1} of Item {2} can be returned against Subcontracting Order {3}"
					).format(row.idx, allowed_qty, row.item_code, order.name)
				)

	def on_submit(self):
		self.update_transferred_qty()
		self.update_subcontract_order_supplied_items()

	def on_cancel(self):
		self.update_transferred_qty()
		self.update_subcontract_order_supplied_items()

	def update_subcontract_order_supplied_items(self):
		if not self.doc.get(self.doc.subcontract_data.order_field):
			return

		from .subcontracting import SendToSubcontractorStockEntry

		SendToSubcontractorStockEntry(self.doc).update_subcontract_order_supplied_items()


class MaterialTransferForManufactureStockEntry(BaseMaterialTransferStockEntry):
	def before_validate(self):
		self.set_default_warehouse()

	def validate(self):
		self.validate_warehouse()
		self.validate_job_card_for_semi_finished_goods()
		self.validate_work_order_status_for_return()
		self.validate_returned_qty_within_work_order()
		self.validate_returned_fg_qty_within_job_card()
		self.validate_same_source_target_warehouse()
		self.validate_alternative_items()

	def validate_job_card_for_semi_finished_goods(self):
		"""Semi-finished goods move per operation: through its Job Card, or its Subcontracting Order
		when subcontracted."""
		if self.doc.is_return or not (self.wo_doc and self.wo_doc.track_semi_finished_goods):
			return

		if not self.doc.job_card:
			frappe.throw(
				_("Transfer materials for Work Order {0} from its Job Cards.").format(
					get_link_to_form("Work Order", self.wo_doc.name)
				),
				title=_("Job Card Required"),
			)

		if frappe.db.get_value("Job Card", self.doc.job_card, "is_subcontracted"):
			frappe.throw(
				_("Send materials for Job Card {0} to the supplier from its Subcontracting Order.").format(
					get_link_to_form("Job Card", self.doc.job_card)
				),
				title=_("Subcontracted Job Card"),
			)

	def validate_work_order_status_for_return(self):
		if not (self.doc.is_return and self.wo_doc) or self.wo_doc.status in ("Completed", "Closed"):
			return

		if self.doc.job_card and frappe.db.get_value("Job Card", self.doc.job_card, "docstatus") == 0:
			return

		frappe.throw(
			_(
				"Components can be returned only against a draft Job Card, or after Work Order {0} is Completed or Closed"
			).format(get_link_to_form("Work Order", self.doc.work_order)),
			title=_("Work Order Not Finished"),
		)

	def validate_returned_qty_within_work_order(self):
		if not (self.doc.is_return and self.wo_doc):
			return

		returned_qty_by_item = self.get_returned_qty_by_item()
		if self.doc.job_card:
			self.validate_returned_qty_within(
				returned_qty_by_item, "Job Card", self.doc.job_card, self.get_returnable_qty()
			)

		self.validate_returned_qty_within(
			returned_qty_by_item,
			"Work Order",
			self.wo_doc.name,
			self.get_returnable_qty(scope_to_job_card=False),
		)

	def validate_returned_qty_within(self, returned_qty_by_item, doctype, name, returnable_qty):
		for item_code, returned_qty in returned_qty_by_item.items():
			if flt(returned_qty, 6) > flt(returnable_qty[item_code], 6):
				frappe.throw(
					_(
						"Item {0}: cannot return {1} to the store, {2} {3} has only {4} of it left unconsumed."
					).format(
						frappe.bold(item_code),
						flt(returned_qty),
						_(doctype),
						get_link_to_form(doctype, name),
						flt(returnable_qty[item_code]),
					),
					title=_("Excess Return"),
				)

	def validate_returned_fg_qty_within_job_card(self):
		if not (self.doc.is_return and self.doc.job_card):
			return

		transferred_qty = frappe.db.get_value("Job Card", self.doc.job_card, "transferred_qty")
		if flt(self.doc.fg_completed_qty, 6) > flt(transferred_qty, 6):
			frappe.throw(
				_(
					"Return quantity {0} is more than the quantity {1} transferred against Job Card {2}."
				).format(
					flt(self.doc.fg_completed_qty),
					flt(transferred_qty),
					get_link_to_form("Job Card", self.doc.job_card),
				),
				title=_("Excess Return"),
			)

		self.validate_returned_fg_qty_within_components(transferred_qty)

	def validate_returned_fg_qty_within_components(self, transferred_qty):
		"""A Job Card return's Finished Good Quantity cannot be more than its returned components cover."""
		returned_qty_by_job_card_item = self.get_returned_qty_by_job_card_item()
		if not returned_qty_by_job_card_item:
			return

		precision = self.doc.precision("fg_completed_qty")
		covered_qty = flt(
			max(
				flt(transferred_qty) * returned_qty / item_transferred_qty
				for returned_qty, item_transferred_qty in returned_qty_by_job_card_item.values()
			),
			precision,
		)
		if flt(self.doc.fg_completed_qty, precision) > covered_qty:
			frappe.throw(
				_(
					"Finished Good Quantity {0} is more than the {1} that the returned components cover. Set it to {1} or less."
				).format(flt(self.doc.fg_completed_qty), covered_qty),
				title=_("Excess Return"),
			)

	def get_returned_qty_by_job_card_item(self) -> dict:
		"""Returned stock qty and transferred qty per Job Card Item of the return."""
		item_transferred_qty = dict(
			frappe.get_all(
				"Job Card Item",
				filters={"parent": self.doc.job_card, "parenttype": "Job Card"},
				fields=["name", "transferred_qty"],
				as_list=True,
			)
		)
		returned_qty = defaultdict(float)
		for row in self.doc.items:
			if flt(item_transferred_qty.get(row.job_card_item)):
				returned_qty[row.job_card_item] += flt(row.qty) * flt(row.conversion_factor or 1)

		return {name: (qty, flt(item_transferred_qty[name])) for name, qty in returned_qty.items()}

	def get_returnable_qty(self, scope_to_job_card=True) -> dict:
		from .manufacturing import ManufactureStockEntry

		available = ManufactureStockEntry(self.doc)
		available.scope_return_to_job_card = scope_to_job_card
		available.prepare_available_materials_based_on_transfer()
		returnable_qty = defaultdict(float)
		for row in available._transfer_entries or []:
			returnable_qty[row.item_code] += flt(row.transfer_qty)

		for row in getattr(available, "_consumption_entries", None) or []:
			returnable_qty[row.item_code] -= flt(row.transfer_qty)

		return returnable_qty

	def get_returned_qty_by_item(self) -> dict:
		qty_by_item = defaultdict(float)
		for row in self.doc.items:
			if row.s_warehouse:
				qty_by_item[row.item_code] += flt(row.qty) * flt(row.conversion_factor or 1)

		return qty_by_item

	def validate_component_and_quantities(self):
		if self.doc.is_return:
			return

		if self.doc.fg_completed_qty:
			if (
				frappe.db.get_single_value("Manufacturing Settings", "validate_components_quantities_per_bom")
				and self.backflush_based_on != "Material Transferred for Manufacture"
			):
				_check_bom_component_qty(
					self.doc, get_bom_items(self.doc.bom_no, self.doc.use_multi_level_bom)
				)
		elif self.doc.work_order:
			self._validate_no_excess_transfer()

	def _validate_no_excess_transfer(self):
		if self.backflush_based_on == "Material Transferred for Manufacture":
			return

		wo = self.wo_doc
		if not wo:
			return

		from erpnext.manufacturing.doctype.work_order.services.required_items import (
			get_allowed_transfer_qty,
		)

		pending_by_item = {}
		for r in wo.required_items:
			pending_by_item[r.item_code] = (
				pending_by_item.get(r.item_code, 0.0)
				+ get_allowed_transfer_qty(r.required_qty, wo, r.stock_uom)
				- flt(r.transferred_qty)
			)

		transfer_by_item = {}
		first_row_by_item = {}
		for item in self.doc.items:
			if not item.s_warehouse:
				continue

			key = item.original_item or item.item_code
			if key not in pending_by_item:
				continue

			transfer_by_item[key] = transfer_by_item.get(key, 0.0) + flt(item.qty) * flt(
				item.conversion_factor or 1
			)
			first_row_by_item.setdefault(key, item)

		for key, transfer_qty in transfer_by_item.items():
			item = first_row_by_item[key]
			precision = item.precision("transfer_qty")
			transfer_qty = flt(transfer_qty, precision)
			pending_qty = flt(pending_by_item[key], precision)
			if transfer_qty > pending_qty:
				frappe.throw(
					_(
						"Row #{0}: Cannot transfer {1} {2} of Item {3}. "
						"Maximum transferable quantity is {4} {2}."
					).format(
						item.idx,
						transfer_qty,
						item.stock_uom,
						frappe.bold(item.item_code),
						pending_qty,
					),
					title=_("Excess Material Transfer"),
				)

	def add_items(self):
		item_dict = self.get_pending_raw_materials()

		for item in item_dict.values():
			item["s_warehouse"] = item.get("from_warehouse")
			if self.wo_doc and not item.get("t_warehouse"):
				item["t_warehouse"] = self.wo_doc.wip_warehouse

		for item_code in item_dict:
			self.doc.append("items", item_dict[item_code])

	def get_pending_raw_materials(self):
		"""Return pending raw material qty to transfer, capped at what's still needed."""
		item_dict = self.get_work_order_required_items()
		max_qty = flt(self.wo_doc.qty)
		allow_overproduction = self._is_overproduction_allowed(max_qty)

		for item, item_details in item_dict.items():
			item_dict[item]["qty"] = self._calculate_item_transfer_qty(
				item_details, allow_overproduction, max_qty
			)
			item_dict[item]["transfer_qty"] = flt(item_dict[item]["qty"]) * flt(
				item_dict[item].get("conversion_factor") or 1
			)

		item_dict = {k: v for k, v in item_dict.items() if v["qty"]}

		if not item_dict:
			frappe.msgprint(_("All items have already been transferred for this Work Order."))

		return item_dict

	def _is_overproduction_allowed(self, max_qty):
		overproduction_pct = flt(
			frappe.db.get_single_value("Manufacturing Settings", "overproduction_percentage_for_work_order")
		)
		extra_materials_pct = flt(
			frappe.db.get_single_value("Manufacturing Settings", "transfer_extra_materials_percentage")
		)
		to_transfer_qty = flt(self.wo_doc.material_transferred_for_manufacturing) + flt(
			self.doc.fg_completed_qty
		)
		limit_pct = extra_materials_pct or overproduction_pct
		transfer_limit_qty = self.wo_doc.target_qty + (max_qty * limit_pct / 100)
		return transfer_limit_qty >= to_transfer_qty

	def _calculate_item_transfer_qty(self, item_details, allow_overproduction, max_qty):
		pending_to_issue = flt(item_details.target_required_qty) - flt(item_details.transferred_qty)
		desire_to_transfer = flt(self.doc.fg_completed_qty) * flt(item_details.required_qty) / max_qty
		can_transfer = (
			desire_to_transfer <= pending_to_issue
			or (desire_to_transfer > 0 and self.backflush_based_on == "Material Transferred for Manufacture")
			or allow_overproduction
		)
		return _resolve_transfer_qty(desire_to_transfer, pending_to_issue, can_transfer)

	def get_work_order_required_items(self):
		"""Gets Work Order Required Items for Material Transfer for Manufacture."""
		work_order = self.wo_doc
		consider_job_card = work_order.transfer_material_against == "Job Card" and self.doc.get("job_card")
		job_card_items = self.get_job_card_item_codes() if consider_job_card else []
		self.job_card_operation = (
			frappe.db.get_value(
				"Job Card", self.doc.job_card, ["operation_row_id", "operation"], as_dict=True
			)
			if consider_job_card
			else None
		)
		wip_warehouse = self._resolve_wip_warehouse(work_order)
		item_dict = frappe._dict()
		for d in work_order.get("required_items"):
			self._add_required_item(
				item_dict, d, consider_job_card, job_card_items, wip_warehouse, work_order
			)
		return item_dict

	def _is_row_of_job_card_operation(self, row):
		from erpnext.manufacturing.doctype.work_order.services.required_items import is_row_of_operation

		operation = self.job_card_operation
		return not operation or is_row_of_operation(row, operation)

	def _resolve_wip_warehouse(self, work_order):
		if not frappe.db.get_value("Warehouse", work_order.wip_warehouse, "is_group"):
			return work_order.wip_warehouse
		return None

	def _add_required_item(self, item_dict, d, consider_job_card, job_card_items, wip_warehouse, work_order):
		from erpnext.manufacturing.doctype.work_order.services.required_items import (
			get_allowed_transfer_qty,
		)

		if consider_job_card and d.item_code not in job_card_items:
			return
		if consider_job_card and not self._is_row_of_job_card_operation(d):
			return
		transfer_pending = get_allowed_transfer_qty(d.required_qty, work_order, d.stock_uom) > flt(
			d.transferred_qty
		)
		can_transfer = transfer_pending or self.backflush_based_on == "Material Transferred for Manufacture"
		if not can_transfer or not d.include_item_in_manufacturing:
			return
		self._build_required_item_row(item_dict, d, consider_job_card, wip_warehouse, work_order)

	def _build_required_item_row(self, item_dict, d, consider_job_card, wip_warehouse, work_order):
		key = (d.item_code, d.source_warehouse)
		target_required_qty = work_order.get_required_qty_for_target(d.required_qty, d.stock_uom)
		if existing_row := item_dict.get(key):
			existing_row["required_qty"] = flt(existing_row["required_qty"]) + flt(d.required_qty)
			existing_row["target_required_qty"] += target_required_qty
			existing_row["transferred_qty"] = flt(existing_row["transferred_qty"]) + flt(d.transferred_qty)
			return

		item_row = d.as_dict()
		item_row["idx"] = len(item_dict) + 1
		item_row["target_required_qty"] = target_required_qty
		if consider_job_card:
			item_row["job_card_item"] = self._get_job_card_item(d.item_code)
		if d.source_warehouse and not frappe.db.get_value("Warehouse", d.source_warehouse, "is_group"):
			item_row["from_warehouse"] = d.source_warehouse
		item_row["to_warehouse"] = wip_warehouse
		item_row["allow_alternative_item"] = cint(
			work_order.allow_alternative_item
			and frappe.get_cached_value("Item", d.item_code, "allow_alternative_item")
		)
		item_dict.setdefault(key, item_row)

	def _get_job_card_item(self, item_code):
		return (
			frappe.db.get_value("Job Card Item", {"item_code": item_code, "parent": self.doc.get("job_card")})
			or None
		)

	def get_job_card_item_codes(self):
		if not self.doc.get("job_card"):
			return []

		return frappe.get_all(
			"Job Card Item", filters={"parent": self.doc.get("job_card")}, pluck="item_code", distinct=True
		)

	def on_submit(self):
		self.update_job_card_and_work_order()

	def on_cancel(self):
		self.update_job_card_and_work_order()

	def update_job_card_and_work_order(self):
		if self.doc.job_card:
			job_doc = frappe.get_doc("Job Card", self.doc.job_card)
			job_doc.set_transferred_qty(update_status=True)
			job_doc.set_transferred_qty_in_job_card_item(self.doc)

		if self.doc.work_order:
			self._validate_work_order()

			if self.doc.fg_completed_qty:
				if self.doc.docstatus == 1:
					self.wo_doc.add_additional_items(self.doc)
				else:
					self.wo_doc.remove_additional_items(self.doc)

				self.wo_doc.run_method("update_work_order_qty")

			self.wo_doc.run_method("update_status")
			if not self.wo_doc.operations:
				self.wo_doc.set_actual_dates()


class MaterialRequestStockEntry(BaseMaterialTransferStockEntry):
	def before_validate(self):
		self.set_default_warehouse()

	def validate(self):
		self.validate_warehouse()
		self.validate_same_source_target_warehouse()

	def get_outgoing_rows(self):
		"""Return outgoing Stock Entry Detail rows linked by `ste_detail`, keyed by name."""
		ste_details = [row.ste_detail for row in self.doc.items if row.ste_detail]
		if not self.doc.outgoing_stock_entry or not ste_details:
			return {}

		rows = frappe.get_all(
			"Stock Entry Detail",
			filters={"name": ("in", ste_details)},
			fields=["name", "material_request", "material_request_item"],
		)
		return {row.name: row for row in rows}

	def get_material_request(self, item_row, outgoing_rows):
		material_request = item_row.material_request or None
		material_request_item = item_row.material_request_item or None

		if parent_se := outgoing_rows.get(item_row.ste_detail):
			material_request = parent_se.material_request
			material_request_item = parent_se.material_request_item

		return material_request, material_request_item

	def get_material_request_items(self, links):
		links = [(mr, item) for mr, item in links if mr and item]
		if not links:
			return {}

		rows = frappe.get_all(
			"Material Request Item",
			filters={
				"name": ("in", [item for _, item in links]),
				"parent": ("in", [mr for mr, _ in links]),
			},
			fields=["name", "parent", "item_code"],
		)
		return {(row.parent, row.name): row for row in rows}

	def validate_material_request(self):
		outgoing_rows = self.get_outgoing_rows()
		links = [self.get_material_request(row, outgoing_rows) for row in self.doc.items]
		mreq_items = self.get_material_request_items(links)

		for row, (material_request, material_request_item) in zip(self.doc.items, links, strict=True):
			if not material_request:
				continue

			mreq_item = mreq_items.get((material_request, material_request_item))
			if mreq_item.item_code != row.item_code:
				frappe.throw(
					_("Item for row {0} does not match Material Request").format(row.idx),
					frappe.MappingMismatchError,
				)

	def on_submit(self):
		self.update_transferred_qty()
		if self.doc.add_to_transit:
			self.set_material_request_transfer_status("In Transit")

		if self.doc.outgoing_stock_entry:
			self.set_material_request_transfer_status("Completed")

	def on_cancel(self):
		self.update_transferred_qty()
		if self.doc.add_to_transit:
			self.set_material_request_transfer_status("Not Started")

		if self.doc.outgoing_stock_entry:
			self.set_material_request_transfer_status("In Transit")

	def set_material_request_transfer_status(self, status):
		material_requests = []
		parent_se = (
			frappe.get_value("Stock Entry", self.doc.outgoing_stock_entry, "add_to_transit")
			if self.doc.outgoing_stock_entry
			else None
		)
		outgoing_rows = self.get_outgoing_rows() if parent_se else {}
		for item in self.doc.items:
			mr = item.get("material_request")
			if mr not in material_requests and parent_se:
				mr = (outgoing_rows.get(item.ste_detail) or {}).get("material_request")
			if mr and mr not in material_requests:
				self._update_mr_transfer_status(mr, status, material_requests)

	def _update_mr_transfer_status(self, material_request, status, material_requests):
		material_requests.append(material_request)
		if status == "Completed":
			qty = get_transferred_qty(material_request)
			if qty.get("transfer_qty") > qty.get("transferred_qty"):
				status = "In Transit"
		frappe.db.set_value("Material Request", material_request, "transfer_status", status)


def _resolve_transfer_qty(desire_to_transfer, pending_to_issue, can_transfer):
	# "No need for transfer but qty still pending" can occur when transferring multiple RM in different Stock Entries
	if can_transfer:
		return desire_to_transfer if desire_to_transfer > 0 else pending_to_issue
	return pending_to_issue if pending_to_issue > 0 else 0


def get_transferred_qty(material_request):
	from pypika import Case

	se = frappe.qb.DocType("Stock Entry")
	sed = frappe.qb.DocType("Stock Entry Detail")
	completed_qty = Case().when(se.add_to_transit == 1, sed.transferred_qty).else_(sed.transfer_qty)
	return (
		frappe.qb.from_(sed)
		.inner_join(se)
		.on(se.name == sed.parent)
		.select(Sum(sed.transfer_qty).as_("transfer_qty"), Sum(completed_qty).as_("transferred_qty"))
		.where((sed.material_request == material_request) & (sed.docstatus == 1))
	).run(as_dict=True)[0]
