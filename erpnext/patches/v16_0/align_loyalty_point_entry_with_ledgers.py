import frappe
from frappe.model.utils.rename_field import rename_field


def execute():
	rename_voucher_fields()
	label_entries()
	submit_entries()
	set_company_in_programs()
	update_customer_tiers()


def rename_voucher_fields():
	# the old columns stay in the table, so a second run would clear the vouchers of newer rows
	if frappe.db.exists("Loyalty Point Entry", {"voucher_no": ("is", "set")}):
		return

	rename_field("Loyalty Point Entry", "invoice_type", "voucher_type")
	rename_field("Loyalty Point Entry", "invoice", "voucher_no")


def label_entries():
	"""Redemption rows stored the invoice's grand total as purchase_amount, so set it to 0 to stop it counting as tier spend."""
	lpe = frappe.qb.DocType("Loyalty Point Entry")
	unlabelled = (lpe.entry_type.isnull()) | (lpe.entry_type == "")

	(
		frappe.qb.update(lpe)
		.set(lpe.entry_type, "Redeem")
		.set(lpe.purchase_amount, 0)
		.where(unlabelled & lpe.redeem_against.isnotnull() & (lpe.redeem_against != ""))
	).run()

	(
		frappe.qb.update(lpe)
		.set(lpe.entry_type, "Earn")
		.where(unlabelled & lpe.voucher_no.isnotnull() & (lpe.voucher_no != ""))
	).run()

	(frappe.qb.update(lpe).set(lpe.entry_type, "Adjustment").where(unlabelled)).run()


def submit_entries():
	lpe = frappe.qb.DocType("Loyalty Point Entry")
	(frappe.qb.update(lpe).set(lpe.docstatus, 1).where(lpe.docstatus == 0)).run()


def set_company_in_programs():
	"""Invoices earn and redeem points only in a program of their own company."""
	companies = frappe.get_all("Company", pluck="name", limit=2)
	for program in frappe.get_all("Loyalty Program", filters={"company": ("is", "not set")}, pluck="name"):
		used_in = (
			frappe.get_all(
				"Loyalty Point Entry",
				filters={"loyalty_program": program, "company": ("is", "set")},
				pluck="company",
				distinct=True,
				limit=2,
			)
			or companies
		)
		# with more than one company, a user has to choose
		if len(used_in) == 1:
			frappe.db.set_value("Loyalty Program", program, "company", used_in[0], update_modified=False)


def update_customer_tiers():
	for program in frappe.get_all("Loyalty Program", pluck="name"):
		frappe.get_doc("Loyalty Program", program).update_customer_tiers()
