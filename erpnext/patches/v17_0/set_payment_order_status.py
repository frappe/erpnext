import frappe

from erpnext.accounts.doctype.payment_order.payment_order import get_payment_order_status


def execute():
	statuses = {
		order.name: {
			"status": "Cancelled"
			if order.docstatus == 2
			else get_payment_order_status(order.name, order.payment_order_type)
		}
		for order in frappe.get_all(
			"Payment Order",
			filters={"docstatus": ["!=", 0]},
			fields=["name", "docstatus", "payment_order_type"],
		)
	}
	if statuses:
		frappe.db.bulk_update("Payment Order", statuses, update_modified=False)
