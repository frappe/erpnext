# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and Contributors
# License: GNU General Public License v3. See license.txt

from unittest.mock import patch

import frappe
from frappe.model.document import Document
from frappe.utils import add_days, today

from erpnext.accounts.doctype.sales_invoice.mapper import make_sales_return
from erpnext.accounts.doctype.subscription.test_subscription import create_plan, create_subscription
from erpnext.selling.doctype.sales_order.mapper import make_sales_invoice
from erpnext.stock.doctype.material_request.mapper import make_purchase_order
from erpnext.tests.utils import ERPNextTestSuite

COMPANY = "_Test Company"
PARTY = {
	"Quotation": {"quotation_to": "Customer", "party_name": "_Test Customer"},
	"Sales Order": {"customer": "_Test Customer"},
	"Sales Invoice": {"customer": "_Test Customer"},
	"Supplier Quotation": {"supplier": "_Test Supplier"},
	"Purchase Order": {"supplier": "_Test Supplier"},
	"Purchase Invoice": {"supplier": "_Test Supplier"},
}

FREIGHT = {
	"charge_type": "Actual",
	"account_head": "_Test Account Shipping Charges - _TC",
	"description": "Freight",
	"tax_amount": 20,
}


class TestDefaultTaxes(ERPNextTestSuite):
	"""A document saved without the form gets the taxes that the form would add."""

	def setUp(self):
		self.enterContext(
			self.change_settings(
				"Accounts Settings",
				{"add_taxes_from_taxes_and_charges_template": 1, "add_taxes_from_item_tax_template": 1},
			)
		)
		self.sales_template = self.make_template("Sales", "Default", 6, is_default=1)
		self.purchase_template = self.make_template("Purchase", "Default", 6, is_default=1)

	def make_template(self, side, title, rate=None, is_default=0):
		template = frappe.get_doc(
			doctype=f"{side} Taxes and Charges Template", title=title, company=COMPANY, is_default=is_default
		)
		if rate:
			template.append(
				"taxes",
				{
					"charge_type": "On Net Total",
					"account_head": "_Test Account VAT - _TC",
					"description": "VAT",
					"rate": rate,
				},
			)
		return template.insert().name

	def make_doc(self, doctype="Sales Invoice", item=None, **kwargs):
		return frappe.get_doc(
			{
				"doctype": doctype,
				"company": COMPANY,
				"currency": "INR",
				"delivery_date": add_days(today(), 5),
				"schedule_date": add_days(today(), 5),
				**PARTY[doctype],
				"items": [{"item_code": "_Test Item", "qty": 1, "rate": 100, **(item or {})}],
				**kwargs,
			}
		)

	def assert_untaxed(self, doc):
		self.assertFalse(doc.taxes)
		self.assertEqual(abs(doc.grand_total), 100)

	def test_default_template_is_added(self):
		for doctype, party in PARTY.items():
			with self.subTest(doctype):
				doc = self.make_doc(doctype).insert()
				template = self.purchase_template if "supplier" in party else self.sales_template
				self.assertEqual(doc.taxes_and_charges, template)
				self.assertEqual(doc.grand_total, 106)

	@ERPNextTestSuite.change_settings("Accounts Settings", {"add_taxes_from_taxes_and_charges_template": 0})
	def test_setting_off(self):
		doc = self.make_doc().insert()
		self.assertFalse(doc.taxes_and_charges)
		self.assert_untaxed(doc)

	def test_tax_rule_wins_over_default(self):
		template = self.make_template("Sales", "Rule", 4)
		frappe.get_doc(
			doctype="Tax Rule",
			tax_type="Sales",
			customer="_Test Customer",
			sales_tax_template=template,
			company=COMPANY,
			priority=100,
		).insert()

		doc = self.make_doc().insert()
		self.assertEqual(doc.taxes_and_charges, template)
		self.assertEqual(doc.grand_total, 104)

	def test_item_tax_is_added_beside_default(self):
		doc = self.make_doc(
			item={"item_tax_template": "_Test Account Excise Duty @ 10 - _TC"},
		).insert()
		self.assertEqual(
			[row.account_head for row in doc.taxes],
			["_Test Account VAT - _TC", "_Test Account Excise Duty - _TC"],
		)
		self.assertEqual(doc.grand_total, 116)

	def test_no_taxes_on_purpose(self):
		exempt = self.make_template("Sales", "Exempt")
		for template in ("", exempt):
			with self.subTest(template):
				doc = self.make_doc(taxes_and_charges=template).insert()
				self.assert_untaxed(doc)
				doc.save()
				self.assert_untaxed(doc)

	def test_no_taxes_on_purpose_stops_item_tax(self):
		item = {"item_tax_template": "_Test Account Excise Duty @ 10 - _TC"}
		doc = self.make_doc(taxes_and_charges="", item=item).insert()
		self.assert_untaxed(doc)
		doc.save()
		self.assert_untaxed(doc)

		# as before, when only the item tax setting is on
		frappe.db.set_single_value("Accounts Settings", "add_taxes_from_taxes_and_charges_template", 0)
		doc = self.make_doc(taxes_and_charges="", item=item).insert()
		self.assertEqual(doc.grand_total, 110)

	def test_saved_document_stays_untaxed(self):
		doc = self.make_doc().insert()
		doc.update({"taxes_and_charges": None, "taxes": []})
		doc.save()
		self.assert_untaxed(doc)

	def test_opening_invoice_stays_untaxed(self):
		doc = self.make_doc(is_opening="Yes", item={"income_account": "Temporary Opening - _TC"})
		self.assert_untaxed(doc.insert())

	def test_shopping_cart_stays_untaxed(self):
		self.assert_untaxed(self.make_doc("Quotation", order_type="Shopping Cart").insert())

	def test_data_import_stays_untaxed(self):
		frappe.flags.in_import = True
		self.addCleanup(frappe.flags.pop, "in_import")
		# an import does not fetch the price list
		price_list = {
			"conversion_rate": 1,
			"selling_price_list": "_Test Price List",
			"price_list_currency": "INR",
			"plc_conversion_rate": 1,
		}
		self.assert_untaxed(self.make_doc(**price_list).insert())

		# a template named in the file still adds its rows
		doc = self.make_doc(taxes_and_charges=self.sales_template, **price_list)
		self.assertEqual(doc.insert().grand_total, 106)

	def test_mapped_document_keeps_taxes_of_source(self):
		order = self.make_doc("Sales Order", taxes_and_charges="").insert().submit()
		# NULL, as in an order that never had a template
		order.db_set("taxes_and_charges", None)
		self.assert_untaxed(make_sales_invoice(order.name).insert())

		# the same document, sent back by an API client that drops `__onload`
		mapped = make_sales_invoice(order.name).as_dict(convert_dates_to_str=True)
		mapped.pop("__onload", None)
		self.assert_untaxed(frappe.get_doc(mapped).insert())

	def test_purchase_order_from_material_request_gets_default(self):
		# a Material Request has no taxes to keep, even when it was made for a Sales Order
		sales_order = self.make_doc("Sales Order", taxes_and_charges="").insert().submit()
		request = frappe.get_doc(
			doctype="Material Request",
			material_request_type="Purchase",
			company=COMPANY,
			schedule_date=add_days(today(), 5),
			items=[
				{
					"item_code": "_Test Item",
					"qty": 1,
					"warehouse": "_Test Warehouse - _TC",
					"sales_order": sales_order.name,
				}
			],
		).insert()
		request.submit()

		order = make_purchase_order(request.name)
		order.supplier = "_Test Supplier"
		order.items[0].rate = 100
		self.assertEqual(order.items[0].sales_order, sales_order.name)
		self.assertEqual(order.insert().grand_total, 106)

	def test_return_reverses_taxes_of_returned_document(self):
		for doctype in ("Sales Invoice", "Purchase Invoice"):
			with self.subTest(doctype):
				invoice = self.make_doc(doctype, item={"qty": 4}).insert()
				# the rows no longer match the template
				invoice.taxes[0].rate = 5
				invoice.append("taxes", {**FREIGHT, "category": "Total", "add_deduct_tax": "Add"})
				invoice.save().submit()
				self.assertEqual(invoice.grand_total, 440)

				values = {"is_return": 1, "return_against": invoice.name}
				full = self.make_doc(doctype, item={"qty": -4}, **values).insert()
				self.assertEqual(full.grand_total, -440)
				self.assertEqual([row.tax_amount for row in full.taxes], [-20, -20])

				# as in a return made from the invoice, the fixed amount does not follow the quantity
				partial = self.make_doc(doctype, item={"qty": -1}, **values).insert()
				self.assertEqual(partial.grand_total, -125)

				# rows linked to those of the invoice, as an API client may send them
				row_field = "sales_invoice_item" if doctype == "Sales Invoice" else "purchase_invoice_item"
				linked = self.make_doc(doctype, item={"qty": -1, row_field: invoice.items[0].name}, **values)
				self.assertEqual(linked.insert().grand_total, -125)

				untaxed = self.make_doc(doctype, item={"qty": -1}, taxes_and_charges="", **values)
				self.assert_untaxed(untaxed.insert())

	def test_return_adds_no_item_tax_to_taxes_of_invoice(self):
		item = {"item_tax_template": "_Test Account Excise Duty @ 10 - _TC"}
		vat = {"charge_type": "On Net Total", "account_head": "_Test Account VAT - _TC", "rate": 6}
		invoice = self.make_doc(item=item, taxes=[{**vat, "description": "VAT"}]).insert().submit()
		self.assertEqual(invoice.grand_total, 106)

		credit_note = self.make_doc(is_return=1, return_against=invoice.name, item={**item, "qty": -1})
		self.assertEqual(credit_note.insert().grand_total, -106)

	def test_return_copies_no_taxes_the_user_cannot_read(self):
		invoice = self.make_doc().insert().submit()
		self.assertEqual(invoice.grand_total, 106)

		def has_permission(doc, permtype="read", *args, **kwargs):
			return doc.name != invoice.name

		credit_note = {"is_return": 1, "return_against": invoice.name, "item": {"qty": -1}}
		with patch.object(Document, "has_permission", autospec=True, side_effect=has_permission):
			self.assert_untaxed(self.make_doc(**credit_note).insert())
			self.assertEqual(self.make_doc(**credit_note).insert(ignore_permissions=True).grand_total, -106)

	def test_return_without_reference_stays_untaxed(self):
		self.assert_untaxed(self.make_doc(is_return=1, item={"qty": -1}).insert())

	def test_return_of_untaxed_invoice_stays_untaxed(self):
		invoice = self.make_doc(taxes_and_charges="").insert().submit()
		invoice.db_set("taxes_and_charges", None)
		self.assert_untaxed(make_sales_return(invoice.name).insert())

		credit_note = {"is_return": 1, "return_against": invoice.name, "item": {"qty": -1}}
		self.assert_untaxed(self.make_doc(**credit_note).insert())

		# nothing was taxed, whatever template the invoice names
		invoice.db_set("taxes_and_charges", self.sales_template)
		self.assert_untaxed(self.make_doc(**credit_note).insert())

		# a template named on the credit note still adds its rows
		doc = self.make_doc(**credit_note, taxes_and_charges=self.sales_template).insert()
		self.assertEqual(doc.grand_total, -106)

	def test_debit_note_gets_default(self):
		invoice = self.make_doc(taxes_and_charges="").insert().submit()
		debit_note = self.make_doc(is_debit_note=1, return_against=invoice.name).insert()
		self.assertEqual(debit_note.grand_total, 106)

	def test_amended_document_keeps_taxes(self):
		invoice = self.make_doc(taxes_and_charges="").insert().submit()
		invoice.cancel()
		amended = frappe.copy_doc(invoice)
		amended.update({"amended_from": invoice.name, "docstatus": 0, "taxes_and_charges": None})
		self.assert_untaxed(amended.insert())

	def test_repeated_document_keeps_taxes(self):
		invoice = self.make_doc(taxes_and_charges="").insert().submit()
		invoice.db_set("taxes_and_charges", None)
		auto_repeat = frappe.get_doc(
			doctype="Auto Repeat",
			reference_doctype=invoice.doctype,
			reference_document=invoice.name,
			frequency="Monthly",
			start_date=today(),
		).insert()
		self.assert_untaxed(auto_repeat.make_new_document())

	def test_subscription_without_template_gets_default(self):
		create_plan(plan_name="_Test Default Tax Plan", cost=100, currency="INR")
		subscription = create_subscription(
			start_date="2018-01-01", plans=[{"plan": "_Test Default Tax Plan", "qty": 1}]
		)
		invoice = subscription.get_current_invoice()
		self.assertEqual(invoice.taxes_and_charges, self.sales_template)
		self.assertEqual([row.rate for row in invoice.taxes], [6])
