# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import add_days, cint, flt, getdate

from erpnext.accounts.doctype.loyalty_point_entry.loyalty_point_entry import (
	NO_EXPIRY_DATE,
	get_open_lots,
	make_entry,
	make_reverse_loyalty_point_entries,
	validate_lots_not_used,
)
from erpnext.accounts.doctype.loyalty_program.loyalty_program import (
	get_loyalty_details,
	get_points_held_by_orders,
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
			if row.loyalty_points > 0:
				self.add_points(row)
			else:
				self.remove_points(row)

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

			if not cint(row.loyalty_points):
				frappe.throw(_("Row #{0}: Loyalty Points cannot be 0.").format(row.idx))

			if self.is_opening and row.loyalty_points < 0:
				frappe.throw(
					_("Row #{0}: Opening points cannot be negative. Untick Opening to remove points.").format(
						row.idx
					)
				)

	def set_expiry_dates(self):
		expiry_duration = frappe.db.get_value("Loyalty Program", self.loyalty_program, "expiry_duration")
		for row in self.points:
			# removed points keep the expiry date of the lot they leave
			if row.loyalty_points < 0:
				row.expiry_date = None
			elif not row.expiry_date:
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

	def remove_points(self, row):
		points = -row.loyalty_points
		lots = get_open_lots(self.customer, self.loyalty_program, self.company, self.posting_date)
		self.validate_available_points(row, points, lots)

		# open lots come with the earliest expiry first
		for lot in lots:
			share = min(points, cint(lot.available_points))
			self.make_point_entry(
				row,
				entry_type="Adjustment",
				redeem_against=lot.name,
				loyalty_points=-share,
				expiry_date=lot.expiry_date,
			)
			points -= share
			if not points:
				break

	def validate_available_points(self, row, points, lots):
		balance = get_loyalty_details(self.customer, self.loyalty_program, self.posting_date, self.company)
		held_points = get_points_held_by_orders(self.customer, self.company)
		# a return can leave a debt that no lot holds, and open web orders keep the points they will redeem
		available = cint(min(flt(balance.get("loyalty_points")), sum(lot.available_points for lot in lots)))
		available -= held_points
		if points <= available:
			return

		message = _("Row #{0}: Only {1} points are available.").format(row.idx, max(available, 0))
		if held_points:
			message += " " + _("Open Shopping Cart orders hold {0} points.").format(held_points)
		frappe.throw(message)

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
