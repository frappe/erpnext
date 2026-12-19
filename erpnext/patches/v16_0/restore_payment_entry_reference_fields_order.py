import json

import frappe

REFERENCE_FIELDS = ("reference_no", "reference_date", "clearance_date")


def execute():
	property_setter = frappe.db.get_value(
		"Property Setter",
		{"doc_type": "Payment Entry", "property": "field_order"},
		["name", "value"],
		as_dict=True,
	)
	if not (property_setter and property_setter.value):
		return

	meta = frappe.get_meta("Payment Entry")
	saved_order = json.loads(property_setter.value)
	field_order = [fieldname for fieldname in saved_order if meta.has_field(fieldname)]
	hidden_fields = get_reference_fields_hidden_with_tds(meta, field_order)
	field_order = [fieldname for fieldname in field_order if fieldname not in hidden_fields]

	if field_order == saved_order:
		return

	# Fields left out of the order go back after their standard previous field
	frappe.db.set_value("Property Setter", property_setter.name, "value", json.dumps(field_order))
	frappe.clear_cache(doctype="Payment Entry")


def get_reference_fields_hidden_with_tds(meta, field_order):
	hidden_fields = set()
	section_depends_on = ""

	for fieldname in field_order:
		df = meta.get_field(fieldname)
		if df.fieldtype in ("Section Break", "Tab Break"):
			section_depends_on = df.depends_on or ""
		elif fieldname in REFERENCE_FIELDS and "apply_tds" in section_depends_on:
			hidden_fields.add(fieldname)

	return hidden_fields
