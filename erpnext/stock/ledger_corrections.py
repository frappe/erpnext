import frappe
from frappe.utils import flt, now

from erpnext.stock.doctype.inventory_dimension.inventory_dimension import get_inventory_dimensions
from erpnext.stock.ledger_balance import RATE_FIELDS, RATE_PRECISION
from erpnext.stock.utils import insert_rows_with_new_names

COPIED_FIELDS = (
	"item_code",
	"warehouse",
	"company",
	"voucher_type",
	"voucher_no",
	"voucher_detail_no",
	"posting_date",
	"posting_time",
	"posting_datetime",
	"creation",
	"fiscal_year",
	"project",
	"is_adjustment_entry",
	"stock_uom",
	"batch_no",
)


def get_correction(entry, effective, currency_precision):
	qty_change = flt(flt(entry.actual_qty) - flt(effective["actual_qty"]), RATE_PRECISION)
	value_change = flt(flt(entry.stock_value_difference) - flt(effective["stock_value_difference"]))
	if not (qty_change or flt(value_change, currency_precision) or has_rate_change(entry, effective)):
		return None

	correction = {field: entry.get(field) for field in get_copied_fields()}
	correction.update(
		correction_of=entry.name,
		actual_qty=qty_change,
		stock_value_difference=flt(value_change, RATE_PRECISION),
		**{field: flt(entry.get(field), RATE_PRECISION) for field in RATE_FIELDS},
	)
	return correction


def has_rate_change(entry, effective):
	return any(
		flt(entry.get(field), RATE_PRECISION) != flt(effective[field], RATE_PRECISION)
		for field in RATE_FIELDS
	)


def get_copied_fields():
	return (*COPIED_FIELDS, *(dimension.fieldname for dimension in get_inventory_dimensions()))


def insert_corrections(corrections):
	if not corrections:
		return

	modified, user = now(), frappe.session.user
	fields = [*corrections[0], "docstatus", "is_cancelled", "modified", "modified_by", "owner"]
	rows = [[*correction.values(), 1, 0, modified, user, user] for correction in corrections]
	if frappe.get_meta("Stock Ledger Entry").autoname == "autoincrement":
		insert_rows_with_new_names("Stock Ledger Entry", fields, rows)
		return

	frappe.db.bulk_insert(
		"Stock Ledger Entry",
		["name", *fields],
		[[frappe.generate_hash(length=10), *row] for row in rows],
	)
