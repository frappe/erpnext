import frappe
from frappe.model.document import Document


class SMSLink(Document):
	def before_insert(self):
		if not self.flags.gateway_write:
			frappe.throw("SMS Links are created only by the gateway.", frappe.PermissionError)

	def validate(self):
		if not self.is_new() and not self.flags.gateway_write:
			frappe.throw("An SMS Link cannot be changed.", frappe.PermissionError)

	def on_trash(self):
		if not (frappe.flags.in_install or frappe.flags.in_test or frappe.flags.in_uninstall):
			frappe.throw("An SMS Link cannot be deleted.", frappe.PermissionError)
