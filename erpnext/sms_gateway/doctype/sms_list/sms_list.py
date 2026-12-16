import frappe
from frappe.model.document import Document


class SMSList(Document):
	def before_insert(self):
		# created by the gateway, or by a sender through the API (server re-checks in api.py)
		if not self.flags.gateway_write:
			frappe.throw("SMS Lists are created only by the gateway.", frappe.PermissionError)

	def validate(self):
		if not self.is_new() and not self.flags.gateway_write:
			frappe.throw("An SMS List cannot be changed.", frappe.PermissionError)

	def on_trash(self):
		if not (frappe.flags.in_install or frappe.flags.in_test or frappe.flags.in_uninstall):
			frappe.throw("An SMS List cannot be deleted.", frappe.PermissionError)
