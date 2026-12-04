import frappe

OLD_FIELD = "book_advance_payments_in_separate_party_account"


def execute():
	# The old field is gone from the DocType, but migrate keeps its column.
	if not frappe.db.has_column("Company", OLD_FIELD):
		return

	company = frappe.qb.DocType("Company")
	(
		frappe.qb.update(company)
		.set(company.book_advance_received_in_separate_party_account, 1)
		.set(company.book_advance_paid_in_separate_party_account, 1)
		.where(company[OLD_FIELD] == 1)
	).run()
