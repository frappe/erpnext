# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and contributors
# License: GNU General Public License v3. See license.txt

import frappe

from erpnext.accounts.doctype.purchase_invoice.extraction import complete_purchase_invoice
from erpnext.buying.doctype.supplier.test_supplier import create_supplier
from erpnext.stock.doctype.item.test_item import make_item
from erpnext.tests.utils import ERPNextTestSuite

TAX_TEMPLATE = "_Test Purchase Taxes and Charges Template - _TC"


class TestPurchaseInvoiceExtraction(ERPNextTestSuite):
	"""A whole Purchase Invoice built from what Flow read off a supplier's bill."""

	def setUp(self):
		self.enterContext(self.change_settings("Global Defaults", default_company="_Test Company"))
		self.supplier = create_supplier(
			supplier_name=f"_Test Extraction Supplier {frappe.generate_hash(length=6)}"
		)
		self.item = make_item(properties={"is_stock_item": 0})

	def bill(self, **values):
		return {
			"supplier_name": self.supplier.supplier_name.upper(),
			"bill_no": frappe.generate_hash(length=8),
			"bill_date": "2026-03-04",
			"items": [{"item_name": self.item.item_name, "qty": 2, "rate": 100}],
			**values,
		}

	def test_fills_an_invoice_that_saves(self):
		document = complete_purchase_invoice(self.bill())

		self.assertEqual(document["supplier"], self.supplier.name)
		self.assertEqual(document["bill_date"], "2026-03-04")
		self.assertTrue(document["credit_to"])
		row = document["items"][0]
		self.assertEqual(row["item_code"], self.item.name)
		self.assertEqual(row["uom"], self.item.stock_uom)
		self.assertTrue(row["expense_account"])
		self.assertEqual(document["grand_total"], 200)

		frappe.get_doc(document).insert()

	def test_matches_the_supplier_by_tax_id(self):
		self.supplier.db_set("tax_id", "27AAAAA0000A1Z5")

		document = complete_purchase_invoice(
			self.bill(supplier_name="Someone Else", supplier_tax_id="27AAAAA0000A1Z5")
		)

		self.assertEqual(document["supplier"], self.supplier.name)

	def test_matches_an_item_by_the_supplier_part_number(self):
		self.item.append("supplier_items", {"supplier": self.supplier.name, "supplier_part_no": "SKU-9"})
		self.item.save()

		document = complete_purchase_invoice(self.bill(items=[{"item_code": "SKU-9", "qty": 1, "rate": 5}]))

		self.assertEqual(document["items"][0]["item_code"], self.item.name)

	def test_leaves_out_what_matches_nothing(self):
		document = complete_purchase_invoice(
			self.bill(
				supplier_name="No Such Supplier", items=[{"item_name": "No Such Item", "qty": 1, "rate": 5}]
			)
		)

		self.assertNotIn("supplier", document)
		row = document["items"][0]
		self.assertNotIn("item_code", row)
		self.assertEqual(row["item_name"], "No Such Item")

	def test_a_unit_the_item_cannot_convert_is_left_to_erpnext(self):
		document = complete_purchase_invoice(
			self.bill(items=[{"item_name": self.item.item_name, "qty": 1, "rate": 5, "uom": "Box"}])
		)

		self.assertEqual(document["items"][0]["uom"], self.item.stock_uom)

	def test_picks_the_tax_template_that_charges_what_the_bill_does(self):
		# _Test Purchase Taxes and Charges Template charges 6% on the net total of 200
		document = complete_purchase_invoice(self.bill(tax_amount=12))

		self.assertEqual(document["taxes_and_charges"], TAX_TEMPLATE)
		self.assertEqual(document["grand_total"], 212)

	def test_a_discounted_line_is_priced_after_its_discount(self):
		document = complete_purchase_invoice(
			self.bill(
				items=[{"item_name": self.item.item_name, "qty": 8, "rate": 420, "discount_percentage": 5}]
			)
		)

		row = document["items"][0]
		self.assertEqual(row["price_list_rate"], 420)
		self.assertEqual(row["rate"], 399)
		self.assertEqual(row["amount"], 3192)
