from collections import defaultdict

import frappe
from frappe.utils import cint, create_batch, flt, get_datetime, now

DOCTYPE = "Serial and Batch Valuation"
RATE_FIELDS = ("incoming_rate", "stock_value_difference", "stock_queue")
ENTRY_FIELDS = (
	"idx",
	"docstatus",
	"item_code",
	"warehouse",
	"serial_no",
	"batch_no",
	"qty",
	"posting_datetime",
	"type_of_transaction",
	"voucher_type",
	"voucher_no",
	"voucher_detail_no",
	"is_cancelled",
)
FIELDS = (*ENTRY_FIELDS, *RATE_FIELDS)

# their bundles only hold numbers and quantities
VOUCHER_TYPES_WITHOUT_VALUE = ("Installation Note", "Job Card", "Maintenance Schedule", "Pick List")


def set_rates(bundle, entries):
	"""Add the rates to the entry rows read for `bundle`."""
	rates = {
		row.name: row
		for row in frappe.get_all(
			DOCTYPE, filters={"inventory_bundle": bundle}, fields=["name", *RATE_FIELDS]
		)
	}
	for entry in entries:
		rate = rates.get(entry.name) or frappe._dict(incoming_rate=0.0, stock_value_difference=0.0)
		entry.update({fieldname: rate.get(fieldname) for fieldname in RATE_FIELDS})


def save_valuation(bundle):
	"""Write the value of each entry of a bundle document, and remove the value of removed entries."""
	if bundle.voucher_type in VOUCHER_TYPES_WITHOUT_VALUE:
		return delete_valuation([bundle.name])

	entries = {entry.name: get_values(entry) for entry in bundle.entries}
	saved_entries = {
		row.name: get_values(row)
		for row in frappe.get_all(
			DOCTYPE, filters={"inventory_bundle": bundle.name}, fields=["name", *FIELDS]
		)
	}
	if entries.keys() != saved_entries.keys():
		delete_valuation([bundle.name])
		insert_valuation(bundle, entries)
		return

	groups = defaultdict(list)
	for name, values in entries.items():
		saved = saved_entries[name]
		changes = tuple((field, value) for field, value in values.items() if value != saved[field])
		if changes:
			groups[changes].append(name)

	for changes, names in groups.items():
		update_valuation(names, dict(changes))


def get_values(row):
	values = {fieldname: row.get(fieldname) or None for fieldname in FIELDS}
	for fieldname in ("qty", "incoming_rate", "stock_value_difference"):
		values[fieldname] = flt(row.get(fieldname), 9)
	for fieldname in ("idx", "docstatus", "is_cancelled"):
		values[fieldname] = cint(row.get(fieldname))
	if values["posting_datetime"]:
		values["posting_datetime"] = get_datetime(values["posting_datetime"])

	return values


def insert_valuation(bundle, entries):
	if not entries:
		return

	timestamp, user = now(), frappe.session.user
	created_at = {entry.name: entry.creation or timestamp for entry in bundle.entries}
	frappe.db.bulk_insert(
		DOCTYPE,
		["name", "creation", "modified", "owner", "modified_by", "inventory_bundle", "company", *FIELDS],
		[
			[name, created_at[name], timestamp, user, user, bundle.name, bundle.company, *values.values()]
			for name, values in entries.items()
		],
	)


def update_valuation(names, values):
	table = frappe.qb.DocType(DOCTYPE)
	for batch in create_batch(names, 1000):
		query = frappe.qb.update(table).set(table.modified, now()).where(table.name.isin(batch))
		for fieldname, value in values.items():
			query = query.set(table[fieldname], value)
		query.run()


def save_rates(entries):
	"""Write only the rates of saved entries, with one query for each distinct rate."""
	groups = defaultdict(list)
	for entry in entries:
		if entry.name:
			groups[tuple(entry.get(fieldname) for fieldname in RATE_FIELDS)].append(entry.name)

	for rates, names in groups.items():
		update_valuation(names, dict(zip(RATE_FIELDS, rates, strict=True)))


def update_bundle_entries(bundles, values):
	"""Set the same values on all entries of the bundles, and on their valuation."""
	frappe.db.set_value("Inventory Bundle Entry", {"parent": ("in", bundles)}, values, update_modified=False)
	frappe.db.set_value(DOCTYPE, {"inventory_bundle": ("in", bundles)}, values, update_modified=False)


def delete_valuation(bundles):
	frappe.db.delete(DOCTYPE, {"inventory_bundle": ("in", bundles)})
