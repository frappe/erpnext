import frappe

from erpnext.stock.doctype.inventory_dimension.inventory_dimension import (
	create_dimension_custom_fields,
	delete_dimension_custom_field,
)

CHUNK_SIZE = 50_000
SHARED_FIELDS = (
	"creation",
	"modified",
	"owner",
	"modified_by",
	"item_code",
	"warehouse",
	"voucher_type",
	"voucher_no",
	"voucher_detail_no",
	"posting_datetime",
)


def execute():
	"""Copy the dimensions of the Stock Ledger Entries to Inventory Bundle Entry.

	The columns stay in the ledger table as a copy, only their custom fields are removed. A run that
	stopped can start again, because each chunk is committed and a copied entry is not added again.
	"""
	dimensions = [frappe.get_doc("Inventory Dimension", name) for name in get_dimensions()]
	if not dimensions:
		return

	for dimension in dimensions:
		fields = dimension.get_ledger_fields(dimension.get_dimension_fields("Stock Ledger Entry"))
		create_dimension_custom_fields({doctype: [field] for doctype, field in fields.items()})

	ledger_columns = frappe.db.get_table_columns("Stock Ledger Entry")
	fieldnames = [row.target_fieldname for row in dimensions if row.target_fieldname in ledger_columns]
	if fieldnames:
		copy_dimensions(sorted(set(fieldnames)))

	delete_ledger_fields(dimensions)


def get_dimensions():
	return frappe.get_all("Inventory Dimension", filters={"target_fieldname": ("is", "set")}, pluck="name")


def copy_dimensions(fieldnames):
	last_name = ""
	while True:
		upper = get_chunk_end(last_name)
		values = {"last_name": last_name, "upper": upper}
		condition = get_chunk_condition(fieldnames, upper)
		add_missing_first_entries(condition, values)
		update_bundle_entries(fieldnames, condition, values)
		insert_bundles(condition, values)
		insert_entries(fieldnames, condition, values)
		# a commit per chunk keeps the undo log small on sites with a large ledger
		frappe.db.commit()
		if not upper:
			break

		last_name = upper


def get_chunk_end(last_name):
	sle = frappe.qb.DocType("Stock Ledger Entry")
	boundary = (
		frappe.qb.from_(sle)
		.select(sle.name)
		.where(sle.name > last_name)
		.orderby(sle.name)
		.limit(1)
		.offset(CHUNK_SIZE - 1)
	).run(pluck=True)

	return boundary[0] if boundary else None


def get_chunk_condition(fieldnames, upper):
	has_dimension = " OR ".join(f"COALESCE(sle.`{field}`, '') != ''" for field in fieldnames)
	return f"""sle.name > %(last_name)s {"AND sle.name <= %(upper)s" if upper else ""}
		AND sle.is_cancelled = 0 AND ({has_dimension})"""


def add_missing_first_entries(condition, values):
	"""The dimensions of a ledger entry are read from the entry with the index 1."""
	bundles = frappe.db.sql(
		f"""SELECT entry.parent, MIN(entry.idx) FROM `tabStock Ledger Entry` sle
		INNER JOIN `tabInventory Bundle Entry` entry ON entry.parent = sle.inventory_bundle
		WHERE {condition} GROUP BY entry.parent HAVING MIN(entry.idx) != 1""",
		values,
	)
	for bundle, first_index in bundles:
		name = frappe.db.get_value("Inventory Bundle Entry", {"parent": bundle, "idx": first_index})
		frappe.db.set_value("Inventory Bundle Entry", name, "idx", 1, update_modified=False)


def update_bundle_entries(fieldnames, condition, values):
	mariadb_set = ", ".join(f"entry.`{field}` = sle.`{field}`" for field in fieldnames)
	postgres_set = ", ".join(f"`{field}` = sle.`{field}`" for field in fieldnames)
	frappe.db.multisql(
		{
			"mariadb": f"""UPDATE `tabInventory Bundle Entry` entry
				INNER JOIN `tabStock Ledger Entry` sle ON entry.parent = sle.inventory_bundle
				SET {mariadb_set} WHERE {condition}""",
			"postgres": f"""UPDATE `tabInventory Bundle Entry` entry SET {postgres_set}
				FROM `tabStock Ledger Entry` sle
				WHERE entry.parent = sle.inventory_bundle AND {condition}""",
		},
		values,
	)


def insert_bundles(condition, values):
	columns = ", ".join(f"`{field}`" for field in SHARED_FIELDS)
	shared = ", ".join(f"sle.`{field}`" for field in SHARED_FIELDS)
	frappe.db.sql(
		f"""INSERT INTO `tabInventory Bundle`
			(name, docstatus, is_cancelled, company, item_name, item_group, type_of_transaction, total_qty,
			{columns})
		SELECT sle.name, 1, 0, sle.company, item.item_name, item.item_group,
			CASE WHEN sle.actual_qty > 0 THEN 'Inward' ELSE 'Outward' END, sle.actual_qty, {shared}
		FROM `tabStock Ledger Entry` sle
		LEFT JOIN `tabItem` item ON item.name = sle.item_code
		LEFT JOIN `tabInventory Bundle` bundle ON bundle.name = sle.name
		WHERE COALESCE(sle.inventory_bundle, '') = '' AND bundle.name IS NULL AND {condition}""",
		values,
	)


def insert_entries(fieldnames, condition, values):
	fields = (*SHARED_FIELDS, *fieldnames)
	columns = ", ".join(f"`{field}`" for field in fields)
	shared = ", ".join(f"sle.`{field}`" for field in fields)
	frappe.db.sql(
		f"""INSERT INTO `tabInventory Bundle Entry`
			(name, parent, parenttype, parentfield, idx, docstatus, is_cancelled, is_outward,
			type_of_transaction, qty, {columns})
		SELECT sle.name, sle.name, 'Inventory Bundle', 'entries', 1, 1, 0,
			CASE WHEN sle.actual_qty < 0 THEN 1 ELSE 0 END,
			CASE WHEN sle.actual_qty > 0 THEN 'Inward' ELSE 'Outward' END, sle.actual_qty, {shared}
		FROM `tabStock Ledger Entry` sle
		LEFT JOIN `tabInventory Bundle Entry` entry ON entry.name = sle.name
		WHERE COALESCE(sle.inventory_bundle, '') = '' AND entry.name IS NULL AND {condition}""",
		values,
	)


def delete_ledger_fields(dimensions):
	fieldnames = [row.target_fieldname for row in dimensions if row.document_type != "Stock Ledger Entry"]
	for name in frappe.get_all(
		"Custom Field",
		filters={"dt": "Stock Ledger Entry", "fieldname": ("in", [*fieldnames, "inventory_dimension"])},
		pluck="name",
	):
		delete_dimension_custom_field(name)
