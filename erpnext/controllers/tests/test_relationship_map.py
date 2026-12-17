# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and Contributors
# License: GNU General Public License v3. See license.txt

from unittest.mock import patch

import frappe

from erpnext.accounts.doctype.payment_entry.payment_entry import get_payment_entry
from erpnext.accounts.doctype.sales_invoice.test_sales_invoice import create_sales_invoice
from erpnext.buying.doctype.purchase_order.purchase_order import make_purchase_invoice, make_purchase_receipt
from erpnext.buying.doctype.purchase_order.test_purchase_order import create_purchase_order
from erpnext.controllers.relationship_map import get_relationship_map, remove_implied_links
from erpnext.selling.doctype.quotation.quotation import make_sales_order
from erpnext.selling.doctype.quotation.test_quotation import make_quotation
from erpnext.selling.doctype.sales_order.sales_order import make_delivery_note
from erpnext.stock.doctype.delivery_note.delivery_note import make_sales_invoice, make_sales_return
from erpnext.stock.doctype.stock_entry.test_stock_entry import make_stock_entry
from erpnext.tests.utils import ERPNextTestSuite


class TestRelationshipMap(ERPNextTestSuite):
	def make_sales_chain(self):
		"""Quotation > Sales Order > two part deliveries, the first one invoiced and paid."""
		make_stock_entry(item_code="_Test Item", target="_Test Warehouse - _TC", qty=20, basic_rate=100)

		quotation = make_quotation(item="_Test Item", qty=10, rate=100)
		order = make_sales_order(quotation.name)
		order.delivery_date = frappe.utils.add_days(order.transaction_date, 7)
		order.submit()

		first_delivery = self.deliver(order, 6)
		second_delivery = self.deliver(order, 4)

		invoice = make_sales_invoice(first_delivery.name)
		invoice.submit()
		payment = self.pay(invoice)

		return frappe._dict(
			quotation=quotation,
			order=order,
			first_delivery=first_delivery,
			second_delivery=second_delivery,
			invoice=invoice,
			payment=payment,
		)

	def deliver(self, order, qty):
		delivery = make_delivery_note(order.name)
		delivery.items[0].qty = qty
		delivery.submit()
		return delivery

	def pay(self, invoice):
		payment = get_payment_entry(invoice.doctype, invoice.name)
		payment.reference_no = "1"
		payment.reference_date = invoice.posting_date
		payment.submit()
		return payment

	def get_map(self, doc, **kwargs):
		"""Return the names of the documents on the map, and the links between them."""
		result = get_relationship_map(doc.doctype, doc.name, **kwargs)
		names = [row["name"] for row in result["documents"]]
		self.assertEqual(names[result["origin"]], doc.name)
		return set(names), {(names[source], names[target]) for source, target in result["links"]}

	def test_same_map_from_every_document_in_the_chain(self):
		chain = self.make_sales_chain()
		links = {
			(chain.quotation.name, chain.order.name),
			(chain.order.name, chain.first_delivery.name),
			(chain.order.name, chain.second_delivery.name),
			(chain.first_delivery.name, chain.invoice.name),
			(chain.invoice.name, chain.payment.name),
		}
		for doc in chain.values():
			with self.subTest(doctype=doc.doctype):
				self.assertEqual(self.get_map(doc), ({d.name for d in chain.values()}, links))

	def test_document_details(self):
		chain = self.make_sales_chain()
		result = get_relationship_map("Sales Order", chain.order.name)
		documents = {row["name"]: row for row in result["documents"]}

		self.assertEqual(
			[stage["doctype"] for stage in result["stages"]],
			["Quotation", "Sales Order", "Delivery Note", "Sales Invoice", "Payment Entry"],
		)
		invoice = documents[chain.invoice.name]
		self.assertEqual(invoice["status"], "Paid")
		self.assertEqual(invoice["amount"], chain.invoice.grand_total)
		self.assertEqual(invoice["currency"], chain.invoice.currency)
		self.assertEqual(invoice["party"], chain.invoice.customer_name)
		self.assertFalse(result["truncated"])

	def test_undelivered_order_is_overdue_after_the_delivery_date(self):
		quotation = make_quotation(item="_Test Item", qty=1, rate=100)
		order = make_sales_order(quotation.name)
		order.delivery_date = frappe.utils.add_days(order.transaction_date, 7)
		order.insert()  # the status is not set when submitting an unsaved document
		order.submit()

		def get_status():
			result = get_relationship_map("Sales Order", order.name)
			return result["documents"][result["origin"]]["status"]

		self.assertEqual(get_status(), "To Deliver and Bill")
		order.db_set("delivery_date", frappe.utils.add_days(frappe.utils.today(), -1))
		self.assertEqual(get_status(), "Overdue")

	def test_return_is_a_separate_stage(self):
		chain = self.make_sales_chain()
		sales_return = make_sales_return(chain.second_delivery.name)
		sales_return.submit()

		names, links = self.get_map(chain.order)
		self.assertIn(sales_return.name, names)
		self.assertIn((chain.second_delivery.name, sales_return.name), links)
		self.assertNotIn((chain.order.name, sales_return.name), links)

		stages = get_relationship_map("Sales Order", chain.order.name)["stages"]
		self.assertIn(("Delivery Note", True), [(row["doctype"], row["is_return"]) for row in stages])

	def test_buying_chain(self):
		order = create_purchase_order(qty=5)
		receipt = make_purchase_receipt(order.name)
		receipt.submit()
		invoice = make_purchase_invoice(order.name)
		invoice.bill_no = "relationship-map"
		invoice.submit()
		payment = self.pay(invoice)

		names, links = self.get_map(payment)
		self.assertEqual(names, {order.name, receipt.name, invoice.name, payment.name})
		self.assertIn((order.name, receipt.name), links)
		self.assertIn((invoice.name, payment.name), links)

	def test_does_not_continue_through_a_shared_payment(self):
		first = create_sales_invoice()
		second = create_sales_invoice()
		payment = get_payment_entry("Sales Invoice", first.name)
		payment.append(
			"references",
			{
				"reference_doctype": "Sales Invoice",
				"reference_name": second.name,
				"allocated_amount": second.outstanding_amount,
			},
		)
		payment.paid_amount = payment.received_amount = first.grand_total + second.grand_total
		payment.reference_no = "1"
		payment.reference_date = first.posting_date
		payment.submit()

		self.assertEqual(self.get_map(first)[0], {first.name, payment.name})
		self.assertEqual(self.get_map(payment)[0], {first.name, second.name, payment.name})

	def test_cancelled_documents(self):
		chain = self.make_sales_chain()
		chain.second_delivery.reload()
		chain.second_delivery.cancel()

		self.assertNotIn(chain.second_delivery.name, self.get_map(chain.order)[0])
		self.assertIn(chain.second_delivery.name, self.get_map(chain.order, include_cancelled=True)[0])
		# the document the map is opened from is always shown
		self.assertIn(chain.order.name, self.get_map(chain.second_delivery)[0])

	def test_leaves_out_documents_the_user_cannot_read(self):
		chain = self.make_sales_chain()
		user = frappe.get_doc("User", "test1@example.com")
		user.add_roles("Sales User")

		with self.set_user(user.name):
			self.assertFalse(frappe.has_permission("Payment Entry", "read"))
			names, _ = self.get_map(chain.order)
			self.assertRaises(
				frappe.PermissionError, get_relationship_map, "Payment Entry", chain.payment.name
			)

		self.assertIn(chain.first_delivery.name, names)
		self.assertNotIn(chain.payment.name, names)

	def test_respects_user_permissions(self):
		chain = self.make_sales_chain()
		user = frappe.get_doc("User", "test1@example.com")
		user.add_roles("Sales User", "Stock User")
		frappe.permissions.add_user_permission("Quotation", chain.quotation.name, user.name)
		other = make_quotation(item="_Test Item", qty=1, rate=100)

		with self.set_user(user.name):
			self.assertIn(chain.quotation.name, self.get_map(chain.quotation)[0])
			self.assertRaises(frappe.PermissionError, get_relationship_map, "Quotation", other.name)

	def test_limits_the_number_of_documents(self):
		chain = self.make_sales_chain()
		with patch("erpnext.controllers.relationship_map.MAX_DOCUMENTS", 3):
			result = get_relationship_map("Sales Order", chain.order.name)

		self.assertTrue(result["truncated"])
		self.assertEqual(len(result["documents"]), 3)
		self.assertEqual(result["documents"][result["origin"]]["name"], chain.order.name)

	def test_unsupported_doctype(self):
		self.assertRaises(frappe.ValidationError, get_relationship_map, "Customer", "_Test Customer")

	def test_implied_links(self):
		# 0 > 1 > 2 > 3, with shortcuts
		links = [(0, 1), (1, 2), (2, 3), (0, 2), (0, 3), (1, 3)]
		self.assertEqual(remove_implied_links(links, keep=set()), [(0, 1), (1, 2), (2, 3)])
		self.assertEqual(remove_implied_links(links, keep={3}), [(0, 1), (0, 3), (1, 2), (1, 3), (2, 3)])
		# documents that refer to each other stay connected to the rest
		self.assertIn((0, 1), remove_implied_links([(0, 1), (0, 2), (1, 2), (2, 1)], keep=set()))
