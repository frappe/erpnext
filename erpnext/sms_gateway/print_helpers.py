"""Jinja helpers for the SMS document print formats."""
import frappe


def delivery_notes(doc):
	"""Submitted Delivery Notes behind a Sales Order or Sales Invoice, each with its items. Read-only summary for the
	public print, so it bypasses permissions on purpose and returns only fields the print shows."""
	names = set()
	if doc.doctype == "Sales Order":
		names |= set(frappe.get_all("Delivery Note Item", filters={"against_sales_order": doc.name, "docstatus": 1},
			pluck="parent", ignore_permissions=True))
	elif doc.doctype == "Sales Invoice":
		for row in doc.get("items") or []:
			if row.get("delivery_note"):
				names.add(row.delivery_note)
			if row.get("sales_order"):
				names |= set(frappe.get_all("Delivery Note Item", filters={"against_sales_order": row.sales_order, "docstatus": 1},
					pluck="parent", ignore_permissions=True))
	out = []
	for n in sorted(names):
		dn = frappe.db.get_value("Delivery Note", {"name": n, "docstatus": 1},
			["name", "posting_date", "status", "transporter_name", "vehicle_no", "driver_name", "lr_no"], as_dict=True)
		if not dn:
			continue
		dn["items"] = frappe.get_all("Delivery Note Item", filters={"parent": n},
			fields=["item_code", "item_name", "qty", "uom"], order_by="idx", ignore_permissions=True)
		out.append(dn)
	return out
