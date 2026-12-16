import frappe
from frappe.model.document import Document


class SMSProvider(Document):
	def validate(self):
		from erpnext.sms_gateway.providers import adapter_name_for, adapter_names

		self.adapter = (self.adapter or "").strip()
		if not adapter_name_for(self.adapter):
			# Allowed on purpose: you can register the provider first and add its code later.
			frappe.msgprint(
				f"No adapter code exists yet for '{self.adapter}' (available: {', '.join(adapter_names())}). "
				"Saved, but messages can't be sent through it until you add providers/"
				f"{self.adapter.lower()}.py.",
				indicator="orange", alert=True)
