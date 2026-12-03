# Copyright (c) 2017, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt


import frappe
from frappe import _
from frappe.contacts.doctype.address.address import get_default_address
from frappe.model.document import Document
from frappe.utils import getdate


class Driver(Document):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		from erpnext.setup.doctype.driving_license_category.driving_license_category import (
			DrivingLicenseCategory,
		)

		address: DF.Link | None
		cell_number: DF.Data | None
		driving_license_category: DF.Table[DrivingLicenseCategory]
		employee: DF.Link | None
		expiry_date: DF.Date | None
		full_name: DF.Data
		issuing_date: DF.Date | None
		license_number: DF.Data | None
		naming_series: DF.Literal["HR-DRI-.YYYY.-"]
		status: DF.Literal["Active", "Suspended", "Left"]
		transporter: DF.Link | None
	# end: auto-generated types

	def validate(self):
		if self.issuing_date and self.expiry_date and getdate(self.expiry_date) < getdate(self.issuing_date):
			frappe.throw(_("The licence expiry date cannot precede its issuing date."))
<<<<<<< HEAD
=======

		employee_user = frappe.get_value("Employee", self.employee, "user_id") if self.employee else None
		if employee_user:
			self.user = employee_user
		elif (
			(previous := self.get_doc_before_save())
			and previous.employee
			and self.has_value_changed("employee")
			and not self.has_value_changed("user")
			and self.user == frappe.get_value("Employee", previous.employee, "user_id")
		):
			self.user = None

		self.set_transporter_address()

	def set_transporter_address(self):
		"""A new transporter brings its default address, unless one was set with it."""
		if not self.transporter or not self.has_value_changed("transporter"):
			return

		previous = self.get_doc_before_save()
		is_address_sent = self.address != previous.address if previous else bool(self.address)
		if not is_address_sent:
			self.address = get_default_address("Supplier", self.transporter)
>>>>>>> 000c166 (fix: default the driver address to the transporter's on save)
