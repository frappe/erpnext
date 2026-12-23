import frappe
from frappe import _
from frappe.desk.query_report import get_column_as_dict, normalize_result
from frappe.model.utils.mask import mask_field_value
from frappe.utils import cstr

from erpnext.stock.doctype.serial_no.serial_no import get_serial_nos
from erpnext.stock.serial_batch_identity import SerialBatchIdentity


def prepare_serial_batch_report(columns, data, *, serial_fields=(), batch_fields=()):
	"""Add physical labels to report results. The field arguments name multiline ID text."""
	columns = [get_column_as_dict(column) for column in columns]
	data = [frappe._dict(row) for row in normalize_result(data or [], columns)]
	number_columns = prepare_number_columns(columns, serial_fields, batch_fields)
	set_number_labels(data, number_columns)
	return columns, data


def prepare_number_columns(columns, serial_fields, batch_fields=()):
	number_columns = []
	fieldnames = {column.fieldname for column in columns}
	for index, column in reversed(list(enumerate(columns))):
		multiple = column.fieldname in serial_fields or column.fieldname in batch_fields
		doctype = column.options if column.fieldtype == "Link" else None
		if column.fieldname in serial_fields:
			doctype = "Serial No"
		elif column.fieldname in batch_fields:
			doctype = "Batch"
		if doctype not in ("Serial No", "Batch"):
			continue

		fieldname = column.fieldname
		number_field = f"{fieldname}_number"
		if number_field in fieldnames:
			frappe.throw(_("Report already contains column {0}").format(frappe.bold(number_field)))
		columns.insert(index + 1, {**column, "label": _("{0} ID").format(column.label), "hidden": 1})
		column.update(
			fieldname=number_field,
			fieldtype="Data",
			options=None,
			serial_batch={"doctype": doctype, "fieldname": fieldname, "multiple": multiple},
		)
		number_columns.append(column)
	return number_columns


def set_number_labels(data, columns):
	for doctype in ("Serial No", "Batch"):
		doctype_columns = [column for column in columns if column.serial_batch["doctype"] == doctype]
		names = set()
		for column in doctype_columns:
			for row in data:
				names.update(get_reference_ids(row, column.serial_batch))
		numbers = SerialBatchIdentity(doctype).get_number_map(names)
		for column in doctype_columns:
			for row in data:
				row[column.fieldname] = "\n".join(
					numbers.get(name, name) for name in get_reference_ids(row, column.serial_batch)
				)


def get_reference_ids(row, reference):
	value = row.get(reference["fieldname"])
	if not reference["multiple"]:
		return [value] if value else []
	if reference["doctype"] == "Batch":
		return [name for name in cstr(value).split("\n") if name]
	return get_serial_nos(value)


# Stock Ledger Entry fields any stock value can be worked out from: a rate and a qty give the
# value, and a value and a qty give the rate.
STOCK_VALUE_FIELDS = frozenset(("incoming_rate", "valuation_rate", "stock_value", "stock_value_difference"))


def get_masked_stock_value_columns(fieldnames) -> set[str]:
	"""Calculated columns to mask: all of them when the user may not see any stock value of
	Stock Ledger Entry. Report and preview masking only covers columns named after a DocField."""
	masked_fields = {df.fieldname for df in frappe.get_meta("Stock Ledger Entry").get_masked_fields()}
	return set(fieldnames) if masked_fields & STOCK_VALUE_FIELDS else set()


def mask_stock_value_columns(columns, data, fieldnames):
	"""Mask calculated stock value columns as a masked DocField would be masked."""
	to_mask = get_masked_stock_value_columns(fieldnames)
	if not to_mask:
		return columns, data

	for column in columns:
		if isinstance(column, dict) and column.get("fieldname") in to_mask:
			# masked values are placeholder text, not numbers
			column["fieldtype"] = "Data"
			column.pop("options", None)

	field = frappe._dict(fieldtype="Currency")
	for row in data:
		if isinstance(row, dict):
			for fieldname in to_mask:
				if fieldname in row:
					row[fieldname] = mask_field_value(field, row[fieldname])

	return columns, data
