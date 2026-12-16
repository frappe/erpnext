import frappe
from frappe.query_builder.functions import CombineDatetime

BATCH_SIZE = 10_000


def execute():
	sle = frappe.qb.DocType("Stock Ledger Entry")
	set_posting_datetime(CombineDatetime(sle.posting_date, sle.posting_time))


def set_posting_datetime(value):
	sle = frappe.qb.DocType("Stock Ledger Entry")
	last_name = ""
	while batch_end := get_batch_end(last_name):
		(
			frappe.qb.update(sle)
			.set(sle.posting_datetime, value)
			.where((sle.name > last_name) & (sle.name <= batch_end))
			.run()
		)
		frappe.db.commit()
		last_name = batch_end


def get_batch_end(last_name):
	sle = frappe.qb.DocType("Stock Ledger Entry")
	names = (
		frappe.qb.from_(sle)
		.select(sle.name)
		.where(sle.name > last_name)
		.orderby(sle.name)
		.limit(BATCH_SIZE)
		.run(pluck=True)
	)
	return names[-1] if names else None
