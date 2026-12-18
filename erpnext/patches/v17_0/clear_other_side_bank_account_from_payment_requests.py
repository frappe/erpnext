import frappe


def execute():
	# older versions allowed either side's account, now inward takes the company's and outward the party's;
	# an unpaid request can still be emailed or paid, so it must not keep the other side's account
	payment_request = frappe.qb.DocType("Payment Request")
	bank_account = frappe.qb.DocType("Bank Account")
	names = (
		frappe.qb.from_(payment_request)
		.join(bank_account)
		.on(bank_account.name == payment_request.bank_account)
		.select(payment_request.name)
		.where(
			(payment_request.docstatus < 2)
			& (payment_request.status != "Paid")
			& (
				((payment_request.payment_request_type == "Inward") & (bank_account.is_company_account == 0))
				| (
					(payment_request.payment_request_type == "Outward")
					& (bank_account.is_company_account == 1)
				)
			)
		)
	).run(pluck=True)

	if not names:
		return

	fields = ("bank_account", "bank", "bank_account_no", "account", "iban", "branch_code", "swift_number")
	query = frappe.qb.update(payment_request).where(payment_request.name.isin(names))
	for field in fields:
		query = query.set(payment_request[field], None)
	query.run()
