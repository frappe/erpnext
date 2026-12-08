# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import add_days, cint, flt, getdate

from erpnext.accounts.doctype.loyalty_point_entry.loyalty_point_entry import (
	NO_EXPIRY_DATE,
	make_entry,
	make_reverse_loyalty_point_entries,
	validate_lots_not_used,
)


class LoyaltyPointAdjustment(Document):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		from erpnext.accounts.doctype.loyalty_point_adjustment_item.loyalty_point_adjustment_item import (
			LoyaltyPointAdjustmentItem,
		)

		amended_from: DF.Link | None
		company: DF.Link
		customer: DF.Link
		is_opening: DF.Check
		loyalty_program: DF.Link
		naming_series: DF.Literal["ACC-LPA-.YYYY.-"]
		points: DF.Table[LoyaltyPointAdjustmentItem]
		posting_date: DF.Date
	# end: auto-generated types

	def validate(self):
		self.validate_program_company()
		self.validate_points()
		self.set_expiry_dates()

	def on_submit(self):
		for row in self.points:
			self.add_points(row)

		self.enrol_customer()

	def on_cancel(self):
		self.ignore_linked_doctypes = ("Loyalty Point Entry",)
		validate_lots_not_used(self.doctype, self.name)
		make_reverse_loyalty_point_entries(self.doctype, self.name)

	def validate_program_company(self):
		if frappe.db.get_value("Loyalty Program", self.loyalty_program, "company") != self.company:
			frappe.throw(_("The Loyalty Program isn't valid for the selected company"))

	def validate_points(self):
		for row in self.points:
			if not (row.reason or "").strip():
				frappe.throw(_("Row #{0}: Please enter a Reason.").format(row.idx))

			if cint(row.loyalty_points) <= 0:
				frappe.throw(_("Row #{0}: Loyalty Points must be greater than 0.").format(row.idx))

	def set_expiry_dates(self):
		expiry_duration = frappe.db.get_value("Loyalty Program", self.loyalty_program, "expiry_duration")
		for row in self.points:
			if not row.expiry_date:
				row.expiry_date = (
					add_days(self.posting_date, expiry_duration) if expiry_duration else NO_EXPIRY_DATE
				)
			elif getdate(row.expiry_date) < getdate(self.posting_date):
				frappe.throw(_("Row #{0}: Expiry Date cannot be before the Posting Date.").format(row.idx))

	def add_points(self, row):
		self.make_point_entry(
			row,
			entry_type="Opening" if self.is_opening else "Adjustment",
			loyalty_points=row.loyalty_points,
			expiry_date=row.expiry_date,
		)

	def make_point_entry(self, row, **values):
		conversion_factor = frappe.db.get_value("Loyalty Program", self.loyalty_program, "conversion_factor")
		make_entry(
			{
				"company": self.company,
				"customer": self.customer,
				"loyalty_program": self.loyalty_program,
				"voucher_type": self.doctype,
				"voucher_no": self.name,
				"posting_date": self.posting_date,
				"discretionary_reason": row.reason,
				"amount": flt(values["loyalty_points"] * flt(conversion_factor)),
				**values,
			}
		)

	def enrol_customer(self):
		# a customer can only redeem the points of their own program
		if not frappe.db.get_value("Customer", self.customer, "loyalty_program"):
			frappe.db.set_value("Customer", self.customer, "loyalty_program", self.loyalty_program)
