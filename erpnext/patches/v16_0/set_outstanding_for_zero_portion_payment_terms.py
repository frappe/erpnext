import frappe
from frappe.query_builder import DocType


def execute():
	ps = DocType("Payment Schedule")
	for parenttype in ("Sales Invoice", "Purchase Invoice", "Sales Order", "Purchase Order"):
		parent = DocType(parenttype)
		settled = ps.paid_amount + ps.discounted_amount

		rows = (
			frappe.qb.from_(ps)
			.join(parent)
			.on(ps.parent == parent.name)
			.select(ps.name, ps.payment_amount, settled.as_("settled"), parent.conversion_rate)
			.where(
				(ps.parenttype == parenttype)
				& (parent.docstatus == 1)
				& (ps.invoice_portion == 0)
				& (ps.outstanding == 0)
				& (settled < ps.payment_amount)
			)
		).run(as_dict=True)

		for row in rows:
			outstanding = row.payment_amount - row.settled
			frappe.db.set_value(
				"Payment Schedule",
				row.name,
				{
					"outstanding": outstanding,
					"base_payment_amount": row.payment_amount * row.conversion_rate,
					"base_outstanding": outstanding * row.conversion_rate,
				},
				update_modified=False,
			)
