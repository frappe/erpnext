# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import flt, getdate, nowdate



class ReturnForm(Document):
	def validate(self):
		self.set_currency()
		self.validate_references()
		self.validate_items()
		self.validate_reasons()
		self.validate_dispatch()
		self.track_approvals()
		self.validate_rejection_reason()
		self.calculate_totals()
		self.set_status()

	def on_submit(self):
		self.set_status(save=True)

	def on_cancel(self):
		self.db_set("status", "Cancelled")

	# ---- validation -------------------------------------------------------
	def set_currency(self):
		if not self.company:
			self.company = frappe.defaults.get_user_default("Company") or frappe.db.get_single_value("Global Defaults", "default_company")
		if self.company and not self.currency:
			self.currency = frappe.get_cached_value("Company", self.company, "default_currency")

	def validate_references(self):
		for field, dt in (("sales_invoice", "Sales Invoice"), ("delivery_note", "Delivery Note"), ("sales_order", "Sales Order")):
			ref = self.get(field)
			if not ref:
				continue
			cust, docstatus = frappe.db.get_value(dt, ref, ["customer", "docstatus"])
			if cust != self.customer:
				frappe.throw(_("{0} {1} does not belong to customer {2}").format(dt, ref, self.customer))
			if docstatus != 1:
				frappe.throw(_("{0} {1} must be submitted").format(dt, ref))

	def validate_items(self):
		if not self.items:
			frappe.throw(_("Add at least one product to return."))

		for row in self.items:
			if flt(row.qty) <= 0:
				frappe.throw(_("Row {0}: Quantity must be greater than zero.").format(row.idx))
			if row.delivery_note_item:
				self.check_returnable(row, "Delivery Note Item", row.delivery_note_item, "delivery_note_item")
			if row.sales_invoice_item:
				self.check_returnable(row, "Sales Invoice Item", row.sales_invoice_item, "sales_invoice_item")

	def check_returnable(self, row, child_dt, child_name, link_field):
		"""Returned qty (on all other live Return Forms) + this row must not exceed the sold qty."""
		sold = frappe.db.get_value(child_dt, child_name, "qty")
		if sold is None:
			frappe.throw(_("Row {0}: {1} {2} not found").format(row.idx, child_dt, child_name))
		already = frappe.db.sql(
			f"""select ifnull(sum(i.qty), 0) from `tabReturn Form Item` i
			join `tabReturn Form` p on p.name = i.parent
			where i.{link_field} = %s and p.docstatus < 2 and p.name != %s""",
			(child_name, self.name or ""),
		)[0][0]
		this_form = sum(flt(r.qty) for r in self.items if r.get(link_field) == child_name)
		if flt(already) + this_form > flt(sold) + 1e-9:
			frappe.throw(
				_("Row {0}: Cannot return {1} of {2}; only {3} was sold and {4} is already on other return forms.").format(
					row.idx, this_form, row.item_code, flt(sold), flt(already)
				)
			)

	def validate_dispatch(self):
		for row in self.dispatch_details or []:
			if row.return_date and row.dispatch_date and getdate(row.return_date) < getdate(row.dispatch_date):
				frappe.throw(_("Row {0}: Return date cannot be before the dispatch date.").format(row.idx))

	# (state before, state after) -> (who, outcome)
	APPROVAL_STEPS = {
		("Draft", "Pending Store Manager"): ("sp", "Approved"),
		("Draft", "Not Approved"): ("sp", "Rejected"),
		("Pending Store Manager", "Pending CFO"): ("sm", "Approved"),
		("Pending Store Manager", "Not Approved"): ("sm", "Rejected"),
		("Pending CFO", "Approved"): ("cfo", "Approved"),
		("Pending CFO", "Not Approved"): ("cfo", "Rejected"),
	}

	def track_approvals(self):
		"""Remember who approved / rejected at each step, so the form shows it."""
		before = self.get_doc_before_save()
		old = before.workflow_state if before else None
		new = self.workflow_state
		if old == new:
			return
		if new == "Draft":  # new request, or reopened after a rejection
			for k in ("sp", "sm", "cfo"):
				self.set(f"{k}_status", "Pending")
				self.set(f"{k}_by", None)
				self.set(f"{k}_on", None)
			self.rejection_reason = None
			return
		step = self.APPROVAL_STEPS.get((old, new))
		if step:
			who, outcome = step
			self.set(f"{who}_status", outcome)
			self.set(f"{who}_by", frappe.session.user)
			self.set(f"{who}_on", frappe.utils.now_datetime())

	def validate_rejection_reason(self):
		before = self.get_doc_before_save()
		if self.workflow_state == "Not Approved" and (not before or before.workflow_state != "Not Approved") and not self.rejection_reason:
			frappe.throw(_("Please enter the reason for rejection."))

	def validate_reasons(self):
		if not any(self.get(f) for f in ("damaged_on_delivery", "wrong_product", "wrong_quantity", "other_reason_check")):
			frappe.throw(_("Select at least one reason for return (section 3)."))

	def calculate_totals(self):
		self.total_qty = 0
		self.total_amount = 0
		for row in self.items:
			row.amount = flt(row.qty) * flt(row.rate)
			self.total_qty += flt(row.qty)
			self.total_amount += row.amount

	def set_status(self, save=False):
		if self.docstatus == 2:
			status = "Cancelled"
		elif self.workflow_state == "Not Approved":
			status = "Not Approved"
		elif self.workflow_state == "Approved":
			status = "Completed" if (self.delivery_note_return or self.credit_note) else "Approved"
		else:
			status = "Draft"
		self.status = status
		if save:
			self.db_set("status", status)


# ---- whitelisted helpers --------------------------------------------------
@frappe.whitelist()
def get_items_from_reference(doctype: str, name: str):
	"""Items of a submitted Delivery Note / Sales Invoice, with qty still returnable."""
	if doctype not in ("Delivery Note", "Sales Invoice"):
		frappe.throw(_("Invalid reference document type"))
	frappe.has_permission(doctype, "read", name, throw=True)
	doc = frappe.get_doc(doctype, name)
	link_field = "delivery_note_item" if doctype == "Delivery Note" else "sales_invoice_item"
	items = []
	for d in doc.items:
		already = frappe.db.sql(
			f"""select ifnull(sum(i.qty), 0) from `tabReturn Form Item` i
			join `tabReturn Form` p on p.name = i.parent
			where i.{link_field} = %s and p.docstatus < 2""",
			d.name,
		)[0][0]
		remaining = flt(d.qty) - flt(already)
		if remaining <= 0:
			continue
		items.append(
			{
				"item_code": d.item_code,
				"item_name": d.item_name,
				"qty": remaining,
				"uom": d.uom,
				"rate": d.rate,
				"warehouse": d.get("warehouse"),
				"description": d.get("description"),
				link_field: d.name,
			}
		)
	out = {
		"customer": doc.customer,
		"customer_name": doc.customer_name,
		"company": doc.company,
		"items": items,
		"posting_date": str(doc.posting_date),
		"customer_address": doc.get("customer_address"),
		"address_display": doc.get("address_display"),
		"contact_mobile": doc.get("contact_mobile"),
		"currency": doc.get("currency"),
	}
	if doctype == "Delivery Note":
		out["delivery_note"] = doc.name
		out["vehicle_no"] = doc.get("vehicle_no")
		out["driver"] = doc.get("driver")
		out["dispatch_date"] = str(doc.posting_date)
	else:
		out["sales_invoice"] = doc.name
		out["delivery_note"] = next((d.delivery_note for d in doc.items if d.get("delivery_note")), None)
		if out["delivery_note"]:
			dn = frappe.db.get_value(
				"Delivery Note", out["delivery_note"], ["posting_date", "vehicle_no", "driver"], as_dict=True
			)
			if dn:
				out["dispatch_date"] = str(dn.posting_date)
				out["vehicle_no"] = dn.vehicle_no
				out["driver"] = dn.driver
	if out.get("vehicle_no") and frappe.db.exists("Vehicle", out["vehicle_no"]):
		out["vehicle"] = out["vehicle_no"]
	return out


def _build_return(doctype: str, source: str, form, link_field: str, ref_field: str):
	from erpnext.controllers.sales_and_purchase_return import make_return_doc

	ret = make_return_doc(doctype, source)
	wanted = {}
	for r in form.items:
		if r.get(link_field):
			wanted[r.get(link_field)] = wanted.get(r.get(link_field), 0) + flt(r.qty)
	if not wanted:
		frappe.throw(_("No rows on this Return Form refer to {0} {1}.").format(doctype, source))
	keep = []
	for it in ret.items:
		orig = it.get(ref_field)
		if orig in wanted:
			it.qty = -1 * wanted[orig]
			if it.get("stock_qty") is not None:
				it.stock_qty = it.qty * flt(it.get("conversion_factor") or 1)
			keep.append(it)
	ret.items = keep
	for i, it in enumerate(ret.items, 1):
		it.idx = i
	return ret


@frappe.whitelist()
def make_delivery_note_return(source_name: str):
	form = frappe.get_doc("Return Form", source_name)
	if form.workflow_state != "Approved":
		frappe.throw(_("The Return Form must be approved."))
	if not form.delivery_note:
		frappe.throw(_("Set a Delivery Note on the Return Form first."))
	ret = _build_return("Delivery Note", form.delivery_note, form, "delivery_note_item", "dn_detail")
	ret.return_form = form.name
	return ret


@frappe.whitelist()
def make_credit_note(source_name: str):
	form = frappe.get_doc("Return Form", source_name)
	if form.workflow_state != "Approved":
		frappe.throw(_("The Return Form must be approved."))
	if not form.sales_invoice:
		frappe.throw(_("Set a Sales Invoice on the Return Form first."))
	ret = _build_return("Sales Invoice", form.sales_invoice, form, "sales_invoice_item", "sales_invoice_item")
	ret.return_form = form.name
	return ret


@frappe.whitelist()
def get_driver_for_vehicle(vehicle: str):
	"""Driver linked (via employee) to a vehicle, for auto-fill."""
	emp = frappe.db.get_value("Vehicle", vehicle, "employee")
	return frappe.db.get_value("Driver", {"employee": emp}, "name") if emp else None


@frappe.whitelist()
def make_return_form(source_name: str):
	"""Open a new Return Form from a Delivery Note, Sales Invoice or Sales Order (instead of a return / credit note).

	open_mapped_doc calls this with the source name only; the source doctype arrives in frappe.flags.args."""
	source_doctype = (frappe.flags.args or {}).get("source_doctype")
	if source_doctype not in ("Delivery Note", "Sales Invoice", "Sales Order"):
		frappe.throw(_("Invalid source document type"))
	sales_order = source_name if source_doctype == "Sales Order" else None
	if source_doctype == "Sales Order":
		dn = frappe.db.get_value("Delivery Note Item", {"against_sales_order": source_name, "docstatus": 1}, "parent")
		if dn:
			source_doctype, source_name = "Delivery Note", dn
		else:
			si = frappe.db.get_value("Sales Invoice Item", {"sales_order": source_name, "docstatus": 1}, "parent")
			if not si:
				frappe.throw(_("Nothing has been delivered or invoiced against this Sales Order yet."))
			source_doctype, source_name = "Sales Invoice", si
	data = get_items_from_reference(source_doctype, source_name)
	form = frappe.new_doc("Return Form")
	form.update({k: data.get(k) for k in ("company", "customer", "delivery_note", "sales_invoice", "customer_address", "contact_mobile", "currency")})
	if data.get("address_display"):
		form.address_display = data["address_display"].replace("<br>", "\n")
	form.sales_order = sales_order or next(
		(r.sales_order for r in frappe.get_all("Sales Invoice Item", {"parent": form.sales_invoice}, ["sales_order"]) if r.sales_order), None
	) if form.sales_invoice else sales_order
	if not form.sales_order and form.delivery_note:
		form.sales_order = frappe.db.get_value("Delivery Note Item", {"parent": form.delivery_note, "against_sales_order": ["is", "set"]}, "against_sales_order")
	for it in data["items"]:
		form.append("items", it)
	if data.get("dispatch_date"):
		form.append("dispatch_details", {"dispatch_date": data["dispatch_date"], "vehicle": data.get("vehicle"), "vehicle_reg": data.get("vehicle_no"), "driver": data.get("driver")})
	form.calculate_totals()
	return form


@frappe.whitelist()
def set_rejection_reason(name: str, reason: str):
	"""Store the reason entered in the Reject pop-up, before the workflow moves the request to Not Approved."""
	from frappe.model.workflow import get_transitions

	doc = frappe.get_doc("Return Form", name)
	doc.check_permission("write")
	if "Reject" not in [t.action for t in get_transitions(doc)]:
		frappe.throw(_("You cannot reject this request at its current step."))
	if not (reason or "").strip():
		frappe.throw(_("Please enter the reason for rejection."))
	doc.db_set("rejection_reason", reason.strip(), update_modified=False)


def link_back(doc, method=None):
	"""When a return created from a Return Form is submitted/cancelled, update that form."""
	form = doc.get("return_form")
	if not form or not frappe.db.exists("Return Form", form):
		return
	field = "delivery_note_return" if doc.doctype == "Delivery Note" else "credit_note"
	frappe.db.set_value("Return Form", form, field, None if method == "on_cancel" else doc.name, update_modified=False)
	frappe.get_doc("Return Form", form).set_status(save=True)
