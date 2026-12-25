# Copyright (c) 2025, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt

from collections import defaultdict

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import ceil, cint, flt

MANUFACTURING_INPUT_FIELDS = (
	"shift_time_in_hours",
	"no_of_workstations",
	"no_of_shift",
	"manufacturing_time_in_mins",
)


class ItemLeadTime(Document):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		from erpnext.stock.doctype.item_lead_time_supplier.item_lead_time_supplier import (
			ItemLeadTimeSupplier,
		)

		buffer_time: DF.Int
		capacity_per_day: DF.Int
		daily_yield: DF.Percent
		item_code: DF.Link | None
		item_name: DF.Data | None
		manufacturing_time_in_mins: DF.Int
		no_of_shift: DF.Int
		no_of_units_produced: DF.Int
		no_of_workstations: DF.Int
		purchase_time: DF.Int
		shift_time_in_hours: DF.Int
		stock_uom: DF.Link | None
		supplier_lead_times: DF.Table[ItemLeadTimeSupplier]
		total_workstation_time: DF.Int
	# end: auto-generated types

	def validate(self):
		self.set_capacity_per_day()
		self.validate_supplier_lead_times()

	def set_capacity_per_day(self):
		self.total_workstation_time = (
			cint(self.shift_time_in_hours) * cint(self.no_of_workstations) * cint(self.no_of_shift)
		)
		if self.total_workstation_time and cint(self.manufacturing_time_in_mins):
			units_produced = flt(self.total_workstation_time) / cint(self.manufacturing_time_in_mins) * 60
		elif self.has_manufacturing_inputs_changed():
			units_produced = 0
		else:
			return

		self.no_of_units_produced = cint(units_produced)
		self.capacity_per_day = ceil(flt(self.daily_yield) * units_produced / 100)

	def has_manufacturing_inputs_changed(self):
		return not self.is_new() and any(
			self.has_value_changed(fieldname) for fieldname in MANUFACTURING_INPUT_FIELDS
		)

	def validate_supplier_lead_times(self):
		suppliers = set()
		default_rows = 0
		for row in self.supplier_lead_times:
			if row.supplier in suppliers:
				frappe.throw(
					_("Row #{0}: Supplier {1} is already added in the Supplier Lead Times table").format(
						row.idx, frappe.bold(row.supplier)
					)
				)
			suppliers.add(row.supplier)
			default_rows += cint(row.is_default)

		if default_rows > 1:
			frappe.throw(_("Only one supplier can be marked as default in the Supplier Lead Times table"))


def get_purchase_lead_days(item_suppliers):
	item_suppliers = set(item_suppliers)
	item_codes = list({item_code for item_code, _supplier in item_suppliers})
	if not item_codes:
		return {}

	lead_times = {
		row.item_code: row
		for row in frappe.get_all(
			"Item Lead Time",
			filters={"item_code": ("in", item_codes)},
			fields=["item_code", "purchase_time", "buffer_time"],
		)
	}
	supplier_lead_times = get_supplier_lead_times(item_codes)
	return {
		(item_code, supplier): cint(
			resolve_purchase_lead_time(
				lead_times.get(item_code),
				supplier_lead_times.get(item_code),
				[supplier] if supplier else None,
			)[0]
		)
		for item_code, supplier in item_suppliers
	}


def get_item_purchase_lead_days(item_code, supplier=None):
	return get_purchase_lead_days([(item_code, supplier)])[(item_code, supplier)]


def get_supplier_lead_times(item_codes):
	if not item_codes:
		return {}

	lead_time = frappe.qb.DocType("Item Lead Time")
	table = frappe.qb.DocType("Item Lead Time Supplier")
	rows = (
		frappe.qb.from_(table)
		.join(lead_time)
		.on(lead_time.name == table.parent)
		.select(lead_time.item_code, table.supplier, table.purchase_time, table.buffer_time, table.is_default)
		.where(lead_time.item_code.isin(list(item_codes)) & (table.parenttype == "Item Lead Time"))
		.run(as_dict=True)
	)

	grouped = defaultdict(dict)
	for row in rows:
		grouped[row.item_code][row.supplier] = row
	return dict(grouped)


def resolve_purchase_lead_time(lead_time, supplier_rows, chosen_suppliers=None):
	rows = supplier_rows or {}
	item_days = cint(lead_time.purchase_time) + cint(lead_time.buffer_time) if lead_time else None

	candidates = []
	for supplier in chosen_suppliers or []:
		if supplier in rows:
			candidates.append(
				(cint(rows[supplier].purchase_time) + cint(rows[supplier].buffer_time), supplier)
			)
		elif item_days is not None:
			candidates.append((item_days, supplier))

	if candidates:
		return max(candidates)

	default_row = next((r for r in rows.values() if r.is_default), None)
	if default_row:
		return cint(default_row.purchase_time) + cint(default_row.buffer_time), default_row.supplier
	return (item_days, None) if lead_time else (None, None)
