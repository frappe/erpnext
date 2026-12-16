import frappe
from frappe.model.document import Document
from frappe.utils import now_datetime


class SMSTemplate(Document):
	def before_insert(self):
		self.author = frappe.session.user
		self.status = "Draft"

	def validate(self):
		if self.is_new():
			return
		before = self.get_doc_before_save()
		if before and before.status != self.status and not self.flags.workflow_move:
			self._on_workflow_change(before.status)
		if before and before.status in ("Sent for approval", "Approved", "Retired") and not self.flags.workflow_move:
			if (before.text, before.kind, before.choices, before.for_doctype) != (
				self.text, self.kind, self.choices, self.for_doctype):
				frappe.throw("Only a Draft template can be edited. Make a new template or version instead.")
		if self.kind == "Choice" and len([c for c in (self.choices or "").splitlines() if c.strip()]) < 2:
			frappe.throw("A choice template needs at least two choices.")

	def _on_workflow_change(self, old):
		"""Called when the Workflow (not the buttons below) moves the status."""
		if self.status == "Approved":
			if frappe.session.user == self.author:
				frappe.throw("The author of a template cannot approve it.")
			self.approved_by, self.approved_on = frappe.session.user, now_datetime()
		elif self.status == "Sent for approval":
			self.rejection_reason = None

	def _move(self, status, **extra):
		self.flags.workflow_move = True
		frappe.db.set_value("SMS Template", self.name, {"status": status, **extra})
		self.reload()

	@frappe.whitelist()
	def send_for_approval(self):
		if self.status != "Draft":
			frappe.throw("Only a Draft can be sent for approval.")
		self._move("Sent for approval", rejection_reason=None)

	@frappe.whitelist()
	def approve(self):
		frappe.only_for(("SMS Template Approver", "System Manager"))
		if self.status != "Sent for approval":
			frappe.throw("This template is not waiting for approval.")
		if frappe.session.user == self.author:
			frappe.throw("The author of a template cannot approve it.")
		self._move("Approved", approved_by=frappe.session.user, approved_on=now_datetime())

	@frappe.whitelist()
	def reject(self, reason: str):
		frappe.only_for(("SMS Template Approver", "System Manager"))
		if self.status != "Sent for approval":
			frappe.throw("This template is not waiting for approval.")
		if frappe.session.user == self.author:
			frappe.throw("The author of a template cannot reject it.")
		self._move("Draft", rejection_reason=reason)

	@frappe.whitelist()
	def retire(self):
		frappe.only_for(("SMS Template Approver", "System Manager"))
		self._move("Retired")

	def render(self, doc=None, extra=None):
		if self.status != "Approved":
			frappe.throw(f"Template {self.name} is not approved.")
		return frappe.render_template(self.text, {"doc": doc, **(extra or {})})
