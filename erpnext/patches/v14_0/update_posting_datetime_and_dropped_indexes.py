import frappe
from frappe.query_builder.functions import CombineDatetime, DateFormat

from erpnext.patches.v14_0.update_posting_datetime import set_posting_datetime


def execute():
	sle = frappe.qb.DocType("Stock Ledger Entry")
	set_posting_datetime(DateFormat(CombineDatetime(sle.posting_date, sle.posting_time), "%Y-%m-%d %H:%i:%s"))

	drop_indexes()


def drop_indexes():
	if not frappe.db.has_index("tabStock Ledger Entry", "posting_sort_index"):
		return

	frappe.db.sql_ddl("ALTER TABLE `tabStock Ledger Entry` DROP INDEX `posting_sort_index`")
