# Copyright (c) 2021, Frappe Technologies Pvt. Ltd. and Contributors
# License: GNU General Public License v3. See license.txt

"""Status and quantity-rollup logic for Work Order.

Extracted from work_order.py. ``StatusService`` wraps a Work Order document
(composition); work_order.py keeps thin delegating stubs so the many external
callers (job cards, sales orders, production plans, patches) keep working.
"""

import frappe
from frappe import _
from frappe.query_builder import Case
from frappe.query_builder.functions import IfNull, Sum
from frappe.utils import cint, flt, get_link_to_form

from erpnext.manufacturing.doctype.production_plan.services.work_order_quantities import (
	ProductionPlanWorkOrderQuantities,
)
from erpnext.manufacturing.doctype.work_order.mapper import get_operation_qty
from erpnext.stock.stock_balance import get_planned_qty, update_bin_qty

_QTY_PURPOSES = (
	("Manufacture", "produced_qty"),
	("Material Transfer for Manufacture", "material_transferred_for_manufacturing"),
	("Material Transfer for Manufacture", "additional_transferred_qty"),
)


class StatusService:
	def __init__(self, doc):
		self.doc = doc

	def validate_work_order_against_so(self):
		from erpnext.manufacturing.doctype.production_plan.services.planning_queries import (
			get_qty_before_process_loss,
		)
		from erpnext.manufacturing.doctype.work_order.work_order import OverProductionError

		so_qty = flt(self._so_item_qty()) + flt(self._packed_item_qty())
		allowance_percentage = flt(
			frappe.db.get_single_value("Manufacturing Settings", "overproduction_percentage_for_sales_order")
		)
		max_qty = get_qty_before_process_loss(
			so_qty + (allowance_percentage / 100 * so_qty) - flt(self._ordered_qty_against_so()),
			self._planned_process_loss_percentage(),
			self.doc.stock_uom,
		)
		precision = self.doc.precision("qty")
		if flt(self.doc.qty, precision) <= flt(max_qty, precision):
			return

		frappe.throw(
			_("Cannot produce more Item {0} than Sales Order quantity {1} {2}").format(
				get_link_to_form("Item", self.doc.production_item),
				frappe.bold(so_qty),
				frappe.bold(frappe.get_value("Item", self.doc.production_item, "stock_uom")),
			),
			OverProductionError,
		)

	def validate_consolidated_work_order_against_so(self):
		"""A consolidated plan Work Order carries no Sales Order, so check it against every order it covers."""
		from erpnext.manufacturing.doctype.production_plan.services.planning_queries import (
			get_qty_before_process_loss,
		)
		from erpnext.manufacturing.doctype.work_order.work_order import OverProductionError

		plan_row = frappe.db.get_value(
			"Production Plan Item",
			self.doc.production_plan_item,
			["parent", "sales_order", "sales_order_item", "product_bundle_item"],
			as_dict=True,
		)
		if not plan_row or plan_row.sales_order or plan_row.product_bundle_item:
			return

		references = frappe.get_all(
			"Production Plan Item Reference",
			filters={"parent": plan_row.parent, "item_reference": plan_row.sales_order_item},
			fields=["sales_order", "sales_order_item", "qty"],
			order_by="idx",
		)
		if not references:
			return

		ordered_qty = frappe._dict(
			frappe.get_all(
				"Sales Order Item",
				filters={"name": ("in", [ref.sales_order_item for ref in references])},
				fields=["name", "stock_qty"],
				as_list=True,
			)
		)
		max_qty = get_qty_before_process_loss(
			self._max_consolidated_output(plan_row, references, ordered_qty),
			self._planned_process_loss_percentage(),
			self.doc.stock_uom,
		)
		precision = self.doc.precision("qty")
		if flt(self.doc.qty, precision) <= flt(max_qty, precision):
			return

		frappe.throw(
			_("Cannot produce more Item {0} than Sales Order quantity {1} {2}").format(
				get_link_to_form("Item", self.doc.production_item),
				frappe.bold(sum(flt(qty) for qty in ordered_qty.values())),
				frappe.bold(self.doc.stock_uom),
			),
			OverProductionError,
		)

	def _max_consolidated_output(self, plan_row, references, ordered_qty):
		"""Most output this Work Order can add before a Sales Order row goes over its limit.
		A plan row fills its references in order, and qty above them goes to the first one."""
		headroom = self._sales_order_row_headroom(references, ordered_qty)
		submitted_qty = sum(
			flt(row.qty)
			for row in get_consolidated_output([plan_row.parent])
			if row.sales_order_item == plan_row.sales_order_item
		)
		max_output = 0
		for ref in references:
			filled_qty = min(flt(ref.qty), submitted_qty)
			submitted_qty -= filled_qty
			room = flt(flt(ref.qty) - filled_qty, self.doc.precision("qty"))
			if ref.sales_order_item not in headroom:
				max_output += room
				continue
			if headroom[ref.sales_order_item] < room:
				return max_output + max(headroom[ref.sales_order_item], 0)
			max_output += room
			headroom[ref.sales_order_item] -= room
		return max_output + max(headroom[references[0].sales_order_item], 0)

	def _sales_order_row_headroom(self, references, ordered_qty):
		"""Qty each standalone Sales Order row can still take.
		A bundle line counts components, so it is not checked."""
		bundle_rows = frappe.get_all(
			"Packed Item",
			filters={"parenttype": "Sales Order", "parent_detail_docname": ("in", list(ordered_qty))},
			pluck="parent_detail_docname",
		)
		allowance_percentage = flt(
			frappe.db.get_single_value("Manufacturing Settings", "overproduction_percentage_for_sales_order")
		)
		qty_by_row = live_work_order_qty_by_row({ref.sales_order for ref in references})
		headroom = {}
		for ref in references:
			if ref.sales_order_item in bundle_rows:
				continue
			row_qty = flt(ordered_qty.get(ref.sales_order_item))
			work_order_qty = flt(qty_by_row.get((ref.sales_order_item, self.doc.production_item)))
			headroom[ref.sales_order_item] = flt(
				row_qty + allowance_percentage / 100 * row_qty - work_order_qty, self.doc.precision("qty")
			)
		return headroom

	def _planned_process_loss_percentage(self):
		if not self.doc.production_plan_item:
			return 0
		return frappe.db.get_value(
			"Production Plan Item", self.doc.production_plan_item, "process_loss_percentage"
		)

	def _ordered_qty_against_so(self):
		# Sub-assembly Work Orders make input for the parent assembly, not the qty sold
		wo = frappe.qb.DocType("Work Order")
		plan_item = frappe.qb.DocType("Production Plan Item")
		direct_qty = (
			frappe.qb.from_(wo)
			.left_join(plan_item)
			.on(plan_item.name == wo.production_plan_item)
			.select(Sum(qty_against_sales_order(wo, plan_item)))
			.where(
				(wo.production_item == self.doc.production_item)
				& (wo.sales_order == self.doc.sales_order)
				& (wo.docstatus == 1)
				& (wo.name != self.doc.name)
				& (IfNull(wo.production_plan_sub_assembly_item, "") == "")
			)
		).run()[0][0]
		consolidated_qty = consolidated_qty_by_so_row([self.doc.sales_order])
		return flt(direct_qty) + sum(
			qty
			for (_row, item_code), qty in consolidated_qty.items()
			if item_code == self.doc.production_item
		)

	def _so_item_qty(self):
		so_item = frappe.qb.DocType("Sales Order Item")
		return (
			frappe.qb.from_(so_item)
			.select(Sum(so_item.stock_qty))
			.where(
				(so_item.parent == self.doc.sales_order)
				& (so_item.item_code == self.doc.production_item)
				& (so_item.docstatus == 1)
			)
		).run()[0][0]

	def _packed_item_qty(self):
		packed_item = frappe.qb.DocType("Packed Item")
		return (
			frappe.qb.from_(packed_item)
			.select(Sum(packed_item.qty))
			.where(
				(packed_item.parent == self.doc.sales_order)
				& (packed_item.parenttype == "Sales Order")
				& (packed_item.item_code == self.doc.production_item)
				& (packed_item.docstatus == 1)
			)
		).run()[0][0]

	def update_status(self, status=None):
		"""Update status of work order if unknown"""
		if self.doc.docstatus == 1:
			# Refresh material_transferred_for_manufacturing before deciding status so pick-list-
			# driven transfers (where this qty is derived from item transfers, not fg_completed_qty)
			# are reflected immediately, instead of only after the next status update call.
			self.doc.refresh_material_transferred_for_manufacturing()

		if self.doc.status != "Closed":
			if status not in ["Stopped", "Closed"]:
				status = self.get_status(status)

			if status != self.doc.status:
				self.doc.db_set("status", status)

		self.doc.update_required_items()

		return status or self.doc.status

	def refresh_status(self):
		"""Save the computed status if it changed, unless the order is Stopped or Closed or another transaction changed its status."""
		status = self.get_status()
		if status == self.doc.status:
			return

		saved_status = frappe.db.get_value("Work Order", self.doc.name, "status", for_update=True)
		if saved_status == self.doc.status and saved_status not in ("Stopped", "Closed"):
			self.doc.db_set("status", status)

	def get_status(self, status=None):
		"""Return the status based on stock entries against this work order"""
		status = status or self.doc.status

		if self.doc.docstatus == 1 and status in ("Closed", "Stopped"):
			return status

		if self.doc.docstatus == 0:
			status = "Draft"
		elif self.doc.docstatus == 1:
			status = self._submitted_status(status)
		else:
			status = "Cancelled"

		if self._is_partial_skip_transfer():
			status = "In Process"

		if status != "Completed" and not all(d.status == "Pending" for d in self.doc.operations):
			status = "In Process"

		if status == "Not Started" and self.doc.reserve_stock:
			status = self._reservation_status(status)

		return status

	def _submitted_status(self, status):
		if status in ["Closed", "Stopped"]:
			return status

		status = (
			"In Process"
			if flt(self.doc.material_transferred_for_manufacturing) > 0
			or self._has_transferred_material()
			or self._has_consumed_material()
			else "Not Started"
		)
		precision = frappe.get_precision("Work Order", "produced_qty")
		total_qty = flt(self.doc.produced_qty, precision) + flt(self.doc.process_loss_qty, precision)
		if flt(total_qty, precision) >= flt(self.doc.target_qty, precision):
			status = "Completed"
		return status

	def _has_transferred_material(self):
		"""True if any raw material was transferred against this work order via a pick list
		or a material request (these leave material_transferred_for_manufacturing at 0 via
		the min-fraction rule)."""
		ste = frappe.qb.DocType("Stock Entry")
		ste_child = frappe.qb.DocType("Stock Entry Detail")
		mr_child = frappe.qb.DocType("Stock Entry Detail")
		# Stock Entry only carries `material_request` at the child-row level, so a Stock
		# Entry is "MR-sourced" if *any* of its rows link back to a Material Request; once
		# that's established, sum every row's transfer_qty, not just the linked ones (a
		# manually appended extra row on the same entry has no material_request of its own).
		mr_sourced_stock_entries = (
			frappe.qb.from_(mr_child).select(mr_child.parent).where(mr_child.material_request.isnotnull())
		)
		qty = (
			frappe.qb.from_(ste)
			.inner_join(ste_child)
			.on(ste_child.parent == ste.name)
			.select(Sum(ste_child.transfer_qty))
			.where(
				(ste.work_order == self.doc.name)
				& (ste.docstatus == 1)
				& (ste.purpose == "Material Transfer for Manufacture")
				& (ste.is_return == 0)
				& (ste.pick_list.isnotnull() | ste.name.isin(mr_sourced_stock_entries))
			)
		).run()[0][0]
		return flt(qty) > 0

	def _has_consumed_material(self):
		"""True if a submitted Material Consumption entry exists, e.g. on a skip-transfer order."""
		return bool(
			frappe.db.exists(
				"Stock Entry",
				{
					"work_order": self.doc.name,
					"docstatus": 1,
					"purpose": "Material Consumption for Manufacture",
				},
			)
		)

	def _is_partial_skip_transfer(self):
		if not (self.doc.skip_transfer and self.doc.produced_qty):
			return False

		precision = frappe.get_precision("Work Order", "produced_qty")
		total_qty = flt(self.doc.produced_qty, precision) + flt(self.doc.process_loss_qty, precision)
		return flt(self.doc.target_qty, precision) > flt(total_qty, precision)

	def _reservation_status(self, status):
		rows = self.doc.required_items
		if not any(row.stock_reserved_qty or row.subcontracted_qty for row in rows):
			return status

		if any(self._unreserved_qty(row) > 0 for row in rows):
			return "Stock Partially Reserved"

		return "Stock Reserved"

	@staticmethod
	def _unreserved_qty(row):
		# a Subcontracting Order reserves and sends what it took over
		return flt(
			row.required_qty - row.subcontracted_qty - row.stock_reserved_qty, row.precision("required_qty")
		)

	def update_work_order_qty(self):
		"""Update Manufactured Qty and Material Transferred for Qty based on Stock Entry"""
		if self.doc.track_semi_finished_goods:
			return

		# Lock the plan row before any Work Order quantity update takes a row lock.
		self.set_process_loss_qty()
		for purpose, fieldname in _QTY_PURPOSES:
			self._update_qty_for_purpose(purpose, fieldname)

		self.update_work_order_qty_in_sales_orders()

		if self.doc.production_plan:
			self.set_produced_qty_for_sub_assembly_item()
			self.update_production_plan_status()

		if self.doc.additional_transferred_qty:
			self.doc.validate_additional_transferred_qty()

	def _update_qty_for_purpose(self, purpose, fieldname):
		from erpnext.manufacturing.doctype.work_order.work_order import StockOverProductionError

		if self._skip_transfer_purpose(purpose):
			return

		qty = self.get_transferred_or_manufactured_qty(purpose, fieldname)
		completed_qty = self.doc.target_qty + (self._qty_allowance(purpose) / 100 * self.doc.qty)
		qty_to_validate = qty + flt(self.doc.process_loss_qty) if purpose == "Manufacture" else qty
		precision = self.doc.precision(fieldname)
		if flt(qty_to_validate, precision) > flt(completed_qty, precision):
			frappe.throw(
				_("{0} ({1}) cannot be greater than planned quantity ({2}) in Work Order {3}").format(
					_("Manufactured Qty (including Process Loss)")
					if purpose == "Manufacture"
					else self.doc.meta.get_translated_label(fieldname),
					flt(qty_to_validate, precision),
					completed_qty,
					self.doc.name,
				),
				StockOverProductionError,
			)

		if purpose == "Manufacture":
			self.validate_produced_qty_covers_disassembly(qty, precision)

		self.doc.db_set(fieldname, qty)
		if purpose == "Manufacture" and self.doc.production_plan:
			ProductionPlanWorkOrderQuantities(self.doc.production_plan).validate_work_order(
				self.doc, process_loss_qty=self.doc.process_loss_qty
			)
		self._update_produced_qty_in_so()

	def validate_produced_qty_covers_disassembly(self, produced_qty, precision):
		if flt(produced_qty, precision) >= flt(self.doc.disassembled_qty, precision):
			return

		frappe.throw(
			_(
				"Manufactured Qty ({0}) cannot be less than the Disassembled Qty ({1}) of Work Order {2}. Cancel the disassembly first."
			).format(flt(produced_qty, precision), flt(self.doc.disassembled_qty, precision), self.doc.name)
		)

	def _skip_transfer_purpose(self, purpose):
		return bool(
			purpose == "Material Transfer for Manufacture"
			and self.doc.operations
			and self.doc.transfer_material_against == "Job Card"
		)

	def _qty_allowance(self, purpose):
		allowance = flt(
			frappe.db.get_single_value("Manufacturing Settings", "overproduction_percentage_for_work_order")
		)
		if purpose == "Material Transfer for Manufacture":
			transfer_extra = flt(
				frappe.db.get_single_value("Manufacturing Settings", "transfer_extra_materials_percentage")
			)
			allowance = transfer_extra or allowance
		return allowance

	def _update_produced_qty_in_so(self):
		from erpnext.selling.doctype.sales_order.sales_order import update_produced_qty_in_so_item

		if (
			self.doc.sales_order
			and self.doc.sales_order_item
			and not self.doc.production_plan_sub_assembly_item
		):
			update_produced_qty_in_so_item(self.doc.sales_order, self.doc.sales_order_item)

	def update_disassembled_qty(self, qty, is_cancel=False):
		from erpnext.stock.doctype.stock_entry.services.manufacturing import get_available_fg_qty

		precision = self.doc.precision("disassembled_qty")
		if is_cancel:
			self.doc.disassembled_qty = max(0, flt(self.doc.disassembled_qty - qty, precision))
		else:
			if flt(qty, precision) > get_available_fg_qty(self.doc.name, for_update=True):
				frappe.throw(
					_(
						"Cannot disassemble more than the produced quantity that is not converted to an alternative item."
					)
				)
			if self.doc.docstatus == 1:
				self.doc.disassembled_qty = flt(self.doc.disassembled_qty + qty, precision)

		self.doc.db_set("disassembled_qty", self.doc.disassembled_qty)

	def get_transferred_or_manufactured_qty(self, purpose, fieldname):
		parent = frappe.qb.DocType("Stock Entry")
		is_additional = cint(fieldname == "additional_transferred_qty")
		query = frappe.qb.from_(parent).where(self._stock_entry_filter(parent, purpose, is_additional))

		if purpose == "Manufacture":
			child = frappe.qb.DocType("Stock Entry Detail")
			query = (
				query.join(child)
				.on(parent.name == child.parent)
				.select(Sum(child.transfer_qty))
				.where(child.is_finished_item == 1)
			)
		else:
			job_card = frappe.qb.DocType("Job Card")
			query = (
				query.left_join(job_card)
				.on(parent.job_card == job_card.name)
				.where(IfNull(job_card.is_corrective_job_card, 0) == 0)
				.select(Sum(parent.fg_completed_qty))
			)

		return flt(query.run()[0][0])

	def _stock_entry_filter(self, parent, purpose, is_additional):
		return (
			(parent.work_order == self.doc.name)
			& (parent.docstatus == 1)
			& (parent.purpose == purpose)
			& (parent.is_additional_transfer_entry == is_additional)
		)

	def set_process_loss_qty(self):
		quantities = None
		if self.doc.docstatus == 1 and self.doc.production_plan:
			quantities = ProductionPlanWorkOrderQuantities(self.doc.production_plan)
			quantities.lock_plan_row(self.doc)

		process_loss_qty = self._process_loss_qty()
		if quantities:
			previous_loss_qty = frappe.db.get_value(
				"Work Order", self.doc.name, "process_loss_qty", for_update=True
			)
			if process_loss_qty < flt(previous_loss_qty):
				# Replacement Work Orders may have consumed the recorded loss.
				quantities.validate_work_order(self.doc, process_loss_qty=process_loss_qty)
		self.doc.db_set("process_loss_qty", process_loss_qty)

	def _process_loss_qty(self):
		if self.doc.track_semi_finished_goods:
			return flt(sum(self._process_loss_in_finished_good_units(row) for row in self.doc.operations))

		table = frappe.qb.DocType("Stock Entry")
		process_loss_qty = (
			frappe.qb.from_(table)
			.select(Sum(table.process_loss_qty))
			.where(
				(table.work_order == self.doc.name)
				& (table.purpose == "Manufacture")
				& (table.docstatus == 1)
			)
		).run()[0][0]

		return flt(process_loss_qty)

	def _process_loss_in_finished_good_units(self, row):
		operation_qty = get_operation_qty(self.doc, row)
		if not operation_qty:
			return 0.0

		process_loss_qty = flt(row.process_loss_qty) * flt(self.doc.qty) / operation_qty
		return flt(process_loss_qty, self.doc.precision("process_loss_qty"))

	def update_production_plan_status(self):
		production_plan = frappe.get_doc("Production Plan", self.doc.production_plan)
		production_plan.flags.ignore_permissions = True
		produced_qty = 0
		if self.doc.production_plan_item:
			total_qty = frappe.get_all(
				"Work Order",
				fields=[{"SUM": "produced_qty", "as": "produced_qty"}],
				filters={
					"docstatus": 1,
					"production_plan": self.doc.production_plan,
					"production_plan_item": self.doc.production_plan_item,
				},
				as_list=1,
			)

			produced_qty = total_qty[0][0] if total_qty else 0

		self.update_status()
		production_plan.run_method("update_produced_pending_qty", produced_qty, self.doc.production_plan_item)

	def update_planned_qty(self):
		if self.doc.track_semi_finished_goods:
			return

		update_bin_qty(
			self.doc.production_item,
			self.doc.fg_warehouse,
			{"planned_qty": get_planned_qty(self.doc.production_item, self.doc.fg_warehouse)},
		)

		if self.doc.material_request:
			mr_obj = frappe.get_doc("Material Request", self.doc.material_request)
			mr_obj.update_requested_qty([self.doc.material_request_item])

	def set_produced_qty_for_sub_assembly_item(self):
		produced_qty = self._sub_assembly_produced_qty()
		frappe.db.set_value(
			"Production Plan Sub Assembly Item",
			self.doc.production_plan_sub_assembly_item,
			"wo_produced_qty",
			produced_qty,
		)

	def _sub_assembly_produced_qty(self):
		table = frappe.qb.DocType("Work Order")
		query = (
			frappe.qb.from_(table)
			.select(Sum(table.produced_qty))
			.where(
				(table.production_plan == self.doc.production_plan)
				& (table.production_plan_sub_assembly_item == self.doc.production_plan_sub_assembly_item)
				& (table.docstatus == 1)
			)
		).run()
		return flt(query[0][0]) if query else 0

	def update_ordered_qty(self):
		if not (
			self.doc.production_plan
			and (self.doc.production_plan_item or self.doc.production_plan_sub_assembly_item)
		):
			return

		qty = self._production_plan_ordered_qty()
		if self.doc.production_plan_item:
			frappe.db.set_value("Production Plan Item", self.doc.production_plan_item, "ordered_qty", qty)
		elif self.doc.production_plan_sub_assembly_item:
			field = self.doc.production_plan_sub_assembly_item
			frappe.db.set_value("Production Plan Sub Assembly Item", field, "ordered_qty", qty)

		doc = frappe.get_doc("Production Plan", self.doc.production_plan)
		doc.flags.ignore_permissions = True
		doc.update_status_and_bin_qty()
		doc.update_bin_qty({d.item_code for d in self.doc.required_items})

	def _production_plan_ordered_qty(self):
		table = frappe.qb.DocType("Work Order")
		query = (
			frappe.qb.from_(table)
			.select(Sum(table.qty))
			.where((table.production_plan == self.doc.production_plan) & (table.docstatus == 1))
		)
		if self.doc.production_plan_item:
			query = query.where(table.production_plan_item == self.doc.production_plan_item)
		elif self.doc.production_plan_sub_assembly_item:
			query = query.where(
				table.production_plan_sub_assembly_item == self.doc.production_plan_sub_assembly_item
			)

		result = query.run()
		return flt(result[0][0]) if result else 0

	def update_work_order_qty_in_sales_orders(self):
		# a plan row that kept its Sales Order has no references
		has_own_order = self.doc.production_plan_item and frappe.db.get_value(
			"Production Plan Item", self.doc.production_plan_item, "sales_order"
		)
		if (
			not has_own_order
			and self.doc.production_plan
			and frappe.db.exists("Production Plan Item Reference", {"parent": self.doc.production_plan})
		):
			self.update_work_order_qty_in_combined_so()
		else:
			self.update_work_order_qty_in_so()

	def update_work_order_qty_in_so(self):
		if (
			not self.doc.sales_order and not self.doc.sales_order_item
		) or self.doc.production_plan_sub_assembly_item:
			return

		total_bundle_qty = self._total_bundle_qty()
		if self.doc.product_bundle_item:
			work_order_qty = self._sales_order_work_order_qty()
		else:
			work_order_qty = flt(
				live_work_order_qty_by_row([self.doc.sales_order]).get(
					(self.doc.sales_order_item, self.doc.production_item)
				)
			)
		frappe.db.set_value(
			"Sales Order Item",
			self.doc.sales_order_item,
			"work_order_qty",
			flt(
				work_order_qty / total_bundle_qty, frappe.get_precision("Sales Order Item", "work_order_qty")
			),
		)

	def _sales_order_work_order_qty(self):
		wo = frappe.qb.DocType("Work Order")
		plan_item = frappe.qb.DocType("Production Plan Item")
		query = (
			frappe.qb.from_(wo)
			.left_join(plan_item)
			.on(plan_item.name == wo.production_plan_item)
			.select(Sum(qty_against_sales_order(wo, plan_item)))
			.where(
				(wo.sales_order == self.doc.sales_order)
				& (wo.sales_order_item == self.doc.sales_order_item)
				& (wo.product_bundle_item == self.doc.product_bundle_item)
				& (wo.docstatus == 1)
			)
		)
		qty = query.run(as_list=1)
		return qty[0][0] if qty and qty[0][0] else 0

	def update_work_order_qty_in_combined_so(self):
		total_bundle_qty = self._total_bundle_qty()
		prod_plan = frappe.get_doc("Production Plan", self.doc.production_plan)
		item_reference = frappe.get_value(
			"Production Plan Item", self.doc.production_plan_item, "sales_order_item"
		)
		if not self.doc.product_bundle_item:
			self._set_live_work_order_qty(
				[ref for ref in prod_plan.prod_plan_references if ref.item_reference == item_reference]
			)
			return

		work_order = frappe.qb.DocType("Work Order")
		plan_item = frappe.qb.DocType("Production Plan Item")
		ordered_qty = flt(
			(
				frappe.qb.from_(work_order)
				.left_join(plan_item)
				.on(plan_item.name == work_order.production_plan_item)
				.select(Sum(qty_against_sales_order(work_order, plan_item)))
				.where(
					(work_order.production_plan_item == self.doc.production_plan_item)
					& (work_order.docstatus == 1)
				)
			).run()[0][0]
		)

		for plan_reference in prod_plan.prod_plan_references:
			if plan_reference.item_reference != item_reference:
				continue

			allocated_qty = min(flt(plan_reference.qty), ordered_qty)
			ordered_qty -= allocated_qty
			frappe.db.set_value(
				"Sales Order Item",
				plan_reference.sales_order_item,
				"work_order_qty",
				allocated_qty / total_bundle_qty,
			)

	def _set_live_work_order_qty(self, references):
		precision = frappe.get_precision("Sales Order Item", "work_order_qty")
		qty_by_row = live_work_order_qty_by_row({ref.sales_order for ref in references})
		for ref in references:
			qty = qty_by_row.get((ref.sales_order_item, self.doc.production_item))
			frappe.db.set_value(
				"Sales Order Item", ref.sales_order_item, "work_order_qty", flt(qty, precision)
			)

	def _total_bundle_qty(self):
		if not self.doc.product_bundle_item:
			return 1

		pbi = frappe.qb.DocType("Product Bundle Item")
		total_bundle_qty = (
			frappe.qb.from_(pbi).select(Sum(pbi.qty)).where(pbi.parent == self.doc.product_bundle_item)
		).run()[0][0]
		# product bundle is 0 (product bundle allows 0 qty for items)
		return total_bundle_qty or 1

	def update_completed_qty_in_material_request(self):
		if self.doc.material_request and self.doc.material_request_item:
			frappe.get_doc("Material Request", self.doc.material_request).update_completed_qty(
				[self.doc.material_request_item]
			)


def qty_against_sales_order(wo, plan_item):
	"""Good output a Work Order counts against its Sales Order, after recorded or planned process loss."""
	loss_percentage = IfNull(plan_item.process_loss_percentage, 0)
	planned_loss_qty = wo.qty * loss_percentage / 100
	recorded_loss_qty = counted_process_loss_qty(wo)
	loss_qty = Case().when(recorded_loss_qty > planned_loss_qty, recorded_loss_qty).else_(planned_loss_qty)
	output_qty = Case().when(wo.produced_qty > wo.qty - loss_qty, wo.produced_qty).else_(wo.qty - loss_qty)
	return Case().when(wo.status == "Closed", wo.produced_qty).else_(output_qty)


def live_work_order_qty_by_row(sales_orders):
	from erpnext.selling.doctype.sales_order.sales_order import get_work_order_qty_by_row

	return get_work_order_qty_by_row(list(sales_orders))


def consolidated_qty_by_so_row(sales_orders):
	"""Consolidated plan Work Order qty allotted to each Sales Order row, keyed by (row name, item code)."""
	from erpnext.manufacturing.doctype.production_plan.production_plan import (
		allocate_reference_qty,
		get_plans_with_references,
		get_references,
	)

	plans = get_plans_with_references(sales_orders)
	if not plans:
		return {}

	rows = get_consolidated_output(plans)
	if not rows:
		return {}

	item_code = {(row.parent, row.sales_order_item): row.production_item for row in rows}
	ordered_qty = {(row.parent, row.sales_order_item): flt(row.qty) for row in rows}
	references = get_references(plans)
	qty_by_row = {}
	for reference, line in zip(references, allocate_reference_qty(references, ordered_qty), strict=True):
		item = item_code.get((reference.parent, reference.item_reference))
		if item and line.sales_order in sales_orders and line.qty:
			key = (line.sales_order_item, item)
			qty_by_row[key] = qty_by_row.get(key, 0) + line.qty
	return qty_by_row


def get_consolidated_output(plans):
	"""Output qty of consolidated plan Work Orders, by plan, plan row reference and item."""
	wo = frappe.qb.DocType("Work Order")
	plan_item = frappe.qb.DocType("Production Plan Item")
	return (
		frappe.qb.from_(wo)
		.join(plan_item)
		.on(plan_item.name == wo.production_plan_item)
		.select(
			plan_item.parent,
			plan_item.sales_order_item,
			wo.production_item,
			Sum(qty_against_sales_order(wo, plan_item)).as_("qty"),
		)
		.where(
			plan_item.parent.isin(plans)
			& (IfNull(plan_item.sales_order, "") == "")
			& (IfNull(plan_item.product_bundle_item, "") == "")
			& (IfNull(wo.sales_order, "") == "")
			& (wo.docstatus == 1)
			& (IfNull(wo.production_plan_sub_assembly_item, "") == "")
		)
		.groupby(plan_item.parent, plan_item.sales_order_item, wo.production_item)
	).run(as_dict=True)


def counted_process_loss_qty(wo):
	return Case().when(wo.complete_work_order_based_on == "Manufactured Qty", 0).else_(wo.process_loss_qty)
