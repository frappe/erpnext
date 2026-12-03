import frappe
from frappe.model.utils.rename_field import rename_field


def execute():
	"""Make Loyalty Point Entry work like GL Entry and Stock Ledger Entry."""
	rename_field("Loyalty Point Entry", "invoice_type", "voucher_type")
	rename_field("Loyalty Point Entry", "invoice", "voucher_no")
	label_entries()
	submit_entries()


def label_entries():
	"""Label each row with its type.

	Redemption rows stored the invoice's grand total as `purchase_amount`, so they counted as
	tier spend. Set it to 0. `loyalty_points` does not change, so no balance changes.
	"""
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
	"""Rows were saved as drafts. Ledger rows are submitted, so they can not be edited."""
	lpe = frappe.qb.DocType("Loyalty Point Entry")
	(frappe.qb.update(lpe).set(lpe.docstatus, 1).where(lpe.docstatus == 0)).run()
