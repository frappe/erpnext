import frappe

from erpnext.patches.v17_0.rename_bin_to_inventory_level import rename_doctype

RESERVED_FIELDNAMES = ("rack", "bin")
POSTED_DOCTYPES = ("Stock Ledger Entry", "Stock Closing Balance", "Inventory Bundle Entry")


def execute():
	"""Make room for the standard Rack and Bin. The data of a custom Rack and of its dimension is kept."""
	if frappe.db.get_value("DocType", "Rack", "custom"):
		rename_doctype("Rack", "Custom Rack")
		# this field holds the name of the DocType as text, so a rename does not change it
		frappe.db.set_value(
			"Inventory Dimension",
			{"reference_document": "Custom Rack", "fetch_from_parent": "Rack"},
			"fetch_from_parent",
			"Custom Rack",
		)

	if frappe.db.table_exists("Inventory Dimension"):
		rename_dimension_fields()


def rename_dimension_fields():
	# a dimension adds its fields to child tables, a field of the parent is the user's own
	child_tables = frappe.get_all("DocType", filters={"istable": 1}, pluck="name")
	for dimension in frappe.get_all(
		"Inventory Dimension",
		or_filters={
			"target_fieldname": ("in", RESERVED_FIELDNAMES),
			"source_fieldname": ("in", RESERVED_FIELDNAMES),
		},
		fields=["name", "source_fieldname", "target_fieldname", "reference_document"],
	):
		# the posted value is in the target field, and "rack" is a new field of Inventory Bundle Entry only
		if (target := dimension.target_fieldname) in RESERVED_FIELDNAMES:
			rename_fields(dimension, target, {"dt": ("in", POSTED_DOCTYPES)})
			frappe.db.set_value("Inventory Dimension", dimension.name, "target_fieldname", f"custom_{target}")

		if (source := dimension.source_fieldname) in RESERVED_FIELDNAMES:
			for prefix in ("", "to_", "from_", "rejected_"):
				rename_fields(dimension, source, {"dt": ("in", child_tables)}, prefix)
			frappe.db.set_value("Inventory Dimension", dimension.name, "source_fieldname", f"custom_{source}")


def rename_fields(dimension, fieldname, filters, prefix=""):
	old, new = f"{prefix}{fieldname}", f"{prefix}custom_{fieldname}"
	for field in frappe.get_all(
		"Custom Field",
		filters={"fieldname": old, "options": dimension.reference_document, **filters},
		fields=["name", "dt"],
	):
		if frappe.db.has_column(field.dt, old) and not frappe.db.has_column(field.dt, new):
			frappe.db.rename_column(field.dt, old, new)

		frappe.db.set_value("Custom Field", field.name, "fieldname", new)
		frappe.db.set_value("Custom Field", {"dt": field.dt, "insert_after": old}, "insert_after", new)
		frappe.clear_cache(doctype=field.dt)
