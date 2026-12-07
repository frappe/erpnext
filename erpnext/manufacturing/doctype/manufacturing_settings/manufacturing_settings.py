# Copyright (c) 2015, Frappe Technologies Pvt. Ltd. and Contributors and contributors
# For license information, please see license.txt


import frappe
from dateutil.relativedelta import relativedelta
from frappe import _, bold
from frappe.model.document import Document
from frappe.utils import cint

DEFAULT_CAPACITY_PLANNING_DAYS = 30


class ManufacturingSettings(Document):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		add_corrective_operation_cost_in_finished_good_valuation: DF.Check
		allow_alternative_finished_goods: DF.Check
		allow_editing_of_items_and_quantities_in_work_order: DF.Check
		allow_overtime: DF.Check
		allow_production_on_holidays: DF.Check
		backflush_raw_materials_based_on: DF.Literal["BOM", "Material Transferred for Manufacture"]
		capacity_planning_for_days: DF.Int
		complete_work_order_based_on: DF.Literal["Manufactured Qty + Process Loss Qty", "Manufactured Qty"]
		disable_capacity_planning: DF.Check
		enable_operations_and_job_cards: DF.Check
		enforce_time_logs: DF.Check
		get_rm_cost_from_consumption_entry: DF.Check
		job_card_excess_transfer: DF.Check
		make_serial_no_batch_from_work_order: DF.Check
		material_consumption: DF.Check
		mins_between_operations: DF.Int
		overproduction_percentage_for_sales_order: DF.Percent
		overproduction_percentage_for_work_order: DF.Percent
		set_op_cost_and_secondary_items_from_sub_assemblies: DF.Check
		transfer_extra_materials_percentage: DF.Percent
		update_bom_costs_automatically: DF.Check
		validate_components_quantities_per_bom: DF.Check
	# end: auto-generated types

	def validate(self):
		self.validate_operations_and_job_cards()

	def on_update(self):
		self.clear_boot_cache()

	def validate_operations_and_job_cards(self):
		if self.enable_operations_and_job_cards or not self.has_value_changed(
			"enable_operations_and_job_cards"
		):
			return

		if frappe.db.exists("BOM", {"with_operations": 1, "docstatus": ("<", 2)}):
			frappe.throw(
				_("Cannot disable {0}, as there are BOMs with operations.").format(
					bold(self.meta.get_translated_label("enable_operations_and_job_cards"))
				)
			)

	def clear_boot_cache(self):
		if self.has_value_changed("enable_operations_and_job_cards"):
			frappe.cache.delete_key("bootinfo")
			frappe.db.after_commit.add(lambda: frappe.cache.delete_key("bootinfo"))

	def before_save(self):
		self.reset_values()
		self.capacity_planning_for_days = (
			cint(self.capacity_planning_for_days) or DEFAULT_CAPACITY_PLANNING_DAYS
		)

	def reset_values(self):
		if self.backflush_raw_materials_based_on != "BOM" and self.validate_components_quantities_per_bom:
			self.validate_components_quantities_per_bom = 0


def get_mins_between_operations():
	return relativedelta(
		minutes=cint(frappe.db.get_single_value("Manufacturing Settings", "mins_between_operations"))
	)


def get_capacity_planning_days():
	return (
		cint(frappe.db.get_single_value("Manufacturing Settings", "capacity_planning_for_days"))
		or DEFAULT_CAPACITY_PLANNING_DAYS
	)


@frappe.whitelist()
def is_material_consumption_enabled():
	if not hasattr(frappe.local, "material_consumption"):
		frappe.local.material_consumption = cint(
			frappe.db.get_single_value("Manufacturing Settings", "material_consumption")
		)

	return frappe.local.material_consumption
