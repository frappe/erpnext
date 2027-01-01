# Copyright (c) 2015, Frappe Technologies Pvt. Ltd. and Contributors
# See license.txt


from urllib.parse import parse_qs, urlparse

import frappe
from frappe.tests import change_settings
from frappe.utils import nowdate

from erpnext.buying.doctype.request_for_quotation.mapper import (
	create_supplier_quotation,
	make_supplier_quotation_from_rfq,
)
from erpnext.buying.doctype.request_for_quotation.request_for_quotation import (
	get_pdf,
)
from erpnext.controllers.accounts_controller import InvalidQtyError
from erpnext.crm.doctype.opportunity.mapper import make_request_for_quotation as make_rfq
from erpnext.crm.doctype.opportunity.test_opportunity import make_opportunity
from erpnext.exceptions import PartyDisabled
from erpnext.stock.doctype.item.test_item import make_item
from erpnext.stock.doctype.material_request.test_material_request import make_material_request
from erpnext.templates.pages.rfq import check_supplier_has_docname_access
from erpnext.tests.utils import ERPNextTestSuite


class TestRequestforQuotation(ERPNextTestSuite):
	def test_supplier_gets_its_default_contact_and_email(self):
		supplier, contact = make_supplier_with_contact(
			"_Test RFQ Contact Supplier", "rfq.contact@example.com"
		)

		rfq = make_request_for_quotation(supplier_data=[{"supplier": supplier}], do_not_submit=True)

		self.assertEqual(
			(rfq.suppliers[0].contact, rfq.suppliers[0].email_id), (contact, "rfq.contact@example.com")
		)

		rfq = make_request_for_quotation(
			supplier_data=[{"supplier": supplier, "email_id": "rfq.other@example.com"}],
			do_not_submit=True,
		)
		rfq.save()

		self.assertEqual(
			(rfq.suppliers[0].contact, rfq.suppliers[0].email_id), (None, "rfq.other@example.com")
		)

	def test_supplier_change_refills_contact_and_email(self):
		supplier, contact = make_supplier_with_contact(
			"_Test RFQ Contact Supplier", "rfq.contact@example.com"
		)
		new_supplier, new_contact = make_supplier_with_contact(
			"_Test RFQ New Supplier", "rfq.new@example.com"
		)
		rfq = make_request_for_quotation(supplier_data=[{"supplier": supplier}], do_not_submit=True)
		# the old contact's new email is fetched on save, it must not stick to the new supplier
		frappe.db.set_value("Contact", contact, "email_id", "rfq.changed@example.com")

		rfq.suppliers[0].supplier = new_supplier
		rfq.save()

		self.assertEqual(
			(rfq.suppliers[0].contact, rfq.suppliers[0].email_id), (new_contact, "rfq.new@example.com")
		)

		rfq = make_request_for_quotation(
			supplier_data=[{"supplier": supplier, "email_id": "rfq.other@example.com"}], do_not_submit=True
		)
		rfq.suppliers[0].supplier = new_supplier
		rfq.suppliers[0].email_id = "rfq.sent@example.com"
		rfq.save()

		self.assertEqual(
			(rfq.suppliers[0].contact, rfq.suppliers[0].email_id), (None, "rfq.sent@example.com")
		)

	def test_rfq_qty(self):
		rfq = make_request_for_quotation(qty=0, do_not_save=True)
		with self.assertRaises(InvalidQtyError):
			rfq.save()

		# No error with qty=1
		rfq.items[0].qty = 1
		rfq.save()
		self.assertEqual(rfq.items[0].qty, 1)

	def test_whole_number_qty_must_not_be_fractional(self):
		from erpnext.utilities.transaction_base import UOMMustBeIntegerError

		item = make_item(properties={"stock_uom": "Nos"})
		rfq = make_request_for_quotation(
			item_code=item.name,
			qty=2.5,
			uom="Nos",
			stock_uom="Nos",
			do_not_save=True,
		)

		self.assertRaises(UOMMustBeIntegerError, rfq.save)

	def test_rfq_zero_qty_cannot_be_forced_by_the_client(self):
		rfq = make_request_for_quotation(qty=0, do_not_save=True)
		rfq.has_unit_price_items = 1

		with self.assertRaises(InvalidQtyError):
			rfq.save()

	def test_rfq_zero_qty(self):
		"""
		Test if RFQ with zero qty (Unit Price Item) is conditionally allowed.
		"""
		rfq = make_request_for_quotation(qty=0, do_not_save=True)

		with change_settings("Buying Settings", {"allow_zero_qty_in_request_for_quotation": 1}):
			rfq.save()
			self.assertEqual(rfq.items[0].qty, 0)

	def test_quote_status(self):
		rfq = make_request_for_quotation()

		self.assertEqual(rfq.get("suppliers")[0].quote_status, "Pending")
		self.assertEqual(rfq.get("suppliers")[1].quote_status, "Pending")

		# Submit the first supplier quotation
		sq = make_supplier_quotation_from_rfq(rfq.name, for_supplier=rfq.get("suppliers")[0].supplier)
		sq.submit()

		rfq.update_rfq_supplier_status()  # rfq.get('suppliers')[1].supplier)

		self.assertEqual(rfq.get("suppliers")[0].quote_status, "Received")
		self.assertEqual(rfq.get("suppliers")[1].quote_status, "Pending")

	def test_duplicate_supplier_rejected(self):
		rfq = frappe.new_doc("Request for Quotation")
		rfq.transaction_date = nowdate()
		rfq.company = "_Test Company"
		rfq.message_for_supplier = "Please quote"
		rfq.append("suppliers", {"supplier": "_Test Supplier"})
		rfq.append("suppliers", {"supplier": "_Test Supplier"})
		rfq.append(
			"items",
			{
				"item_code": "_Test Item",
				"qty": 5,
				"uom": "_Test UOM",
				"stock_uom": "_Test UOM",
				"conversion_factor": 1.0,
				"warehouse": "_Test Warehouse - _TC",
				"schedule_date": nowdate(),
			},
		)
		self.assertRaises(frappe.ValidationError, rfq.insert)

	def test_item_change_on_material_request_row_is_blocked(self):
		other_item = make_item("_Test RFQ Item Swap").name
		mr = make_material_request(qty=5)
		rfq = make_request_for_quotation(do_not_save=True)
		rfq.items[0].material_request = mr.name
		rfq.items[0].material_request_item = mr.items[0].name
		# swapping the fetched item would leave a stale link to the MR row
		rfq.items[0].item_code = other_item
		self.assertRaises(frappe.ValidationError, rfq.insert)

	def test_rfq_blocked_for_supplier_with_prevent_rfqs(self):
		frappe.db.set_value("Supplier", "_Test Supplier", "prevent_rfqs", 1)
		rfq = make_request_for_quotation(
			supplier_data=[{"supplier": "_Test Supplier", "supplier_name": "_Test Supplier"}],
			do_not_save=True,
		)
		self.assertRaises(frappe.ValidationError, rfq.save)

	def test_rfq_blocked_for_disabled_supplier(self):
		frappe.db.set_value("Supplier", "_Test Supplier", "disabled", 1)
		rfq = make_request_for_quotation(
			supplier_data=[{"supplier": "_Test Supplier", "supplier_name": "_Test Supplier"}],
			do_not_save=True,
		)
		self.assertRaises(PartyDisabled, rfq.save)

		frappe.db.set_value("Supplier", "_Test Supplier", "disabled", 0)
		rfq.save()

	def test_rfq_status_lifecycle(self):
		rfq = make_request_for_quotation()
		self.assertEqual(rfq.status, "Submitted")

		rfq.cancel()
		self.assertEqual(rfq.status, "Cancelled")

	def test_make_supplier_quotation(self):
		rfq = make_request_for_quotation()

		sq = make_supplier_quotation_from_rfq(rfq.name, for_supplier=rfq.get("suppliers")[0].supplier)
		sq.submit()

		sq1 = make_supplier_quotation_from_rfq(rfq.name, for_supplier=rfq.get("suppliers")[1].supplier)
		sq1.submit()

		self.assertEqual(sq.supplier, rfq.get("suppliers")[0].supplier)
		self.assertEqual(sq.get("items")[0].request_for_quotation, rfq.name)
		self.assertEqual(sq.get("items")[0].item_code, "_Test Item")
		self.assertEqual(sq.get("items")[0].qty, 5)

		self.assertEqual(sq1.supplier, rfq.get("suppliers")[1].supplier)
		self.assertEqual(sq1.get("items")[0].request_for_quotation, rfq.name)
		self.assertEqual(sq1.get("items")[0].item_code, "_Test Item")
		self.assertEqual(sq1.get("items")[0].qty, 5)

	def test_make_supplier_quotation_with_taxes(self):
		"""Test automatic tax addition when supplier quotation is created from RFQ taxes_and_charges are set"""

		# Create a Purchase Taxes and Charges Template for testing
		tax_template = frappe.new_doc("Purchase Taxes and Charges Template")
		tax_template.doctype = "Purchase Taxes and Charges Template"
		tax_template.title = "_Test Purchase Taxes Template for RFQ"
		tax_template.company = "_Test Company"
		tax_template.append(
			"taxes",
			{
				"charge_type": "On Net Total",
				"account_head": "_Test Account Service Tax - _TC",
				"description": "VAT",
				"rate": 10,
			},
		)
		tax_template.save()

		rfq = make_request_for_quotation()
		supplier = rfq.get("suppliers")[0].supplier

		tax_rule = frappe.new_doc("Tax Rule")
		tax_rule.company = "_Test Company"
		tax_rule.tax_type = "Purchase"
		tax_rule.supplier = supplier
		tax_rule.purchase_tax_template = tax_template.name
		tax_rule.save()

		sq = make_supplier_quotation_from_rfq(rfq.name, for_supplier=supplier)

		# Verify that taxes_and_charges is set from get_party_details
		self.assertEqual(sq.taxes_and_charges, tax_template.name)

		# Verify that taxes are automatically added
		self.assertGreaterEqual(len(sq.get("taxes")), 1)

		tax_rule.delete()
		tax_template.delete()

	def test_make_supplier_quotation_with_special_characters(self):
		frappe.delete_doc_if_exists("Supplier", "_Test Supplier '1", force=1)
		supplier = frappe.new_doc("Supplier")
		supplier.supplier_name = "_Test Supplier '1"
		supplier.supplier_group = "_Test Supplier Group"
		supplier.insert()

		rfq = make_request_for_quotation(supplier_data=supplier_wt_appos)

		sq = make_supplier_quotation_from_rfq(rfq.name, for_supplier=supplier_wt_appos[0].get("supplier"))
		sq.submit()

		frappe.form_dict.name = rfq.name

		self.assertEqual(check_supplier_has_docname_access(supplier_wt_appos[0].get("supplier")), True)

		# reset form_dict
		frappe.form_dict.name = None

	def test_make_supplier_quotation_from_portal(self):
		rfq = make_request_for_quotation()
		rfq.get("items")[0].rate = 100
		rfq.supplier = rfq.suppliers[0].supplier
		supplier_quotation_name = create_supplier_quotation(rfq)

		supplier_quotation_doc = frappe.get_doc("Supplier Quotation", supplier_quotation_name)

		self.assertEqual(supplier_quotation_doc.supplier, rfq.get("suppliers")[0].supplier)
		self.assertEqual(supplier_quotation_doc.get("items")[0].request_for_quotation, rfq.name)
		self.assertEqual(supplier_quotation_doc.get("items")[0].item_code, "_Test Item")
		self.assertEqual(supplier_quotation_doc.get("items")[0].qty, 5)
		self.assertEqual(supplier_quotation_doc.get("items")[0].amount, 500)

	def test_portal_uses_stored_rfq_accounting_dimensions(self):
		from erpnext.templates.pages.rfq import get_portal_doc

		rfq = make_request_for_quotation(do_not_submit=True)
		rfq.items[0].cost_center = "_Test Cost Center - _TC"
		rfq.items[0].location = "Block 1"
		rfq.save()
		rfq.submit()

		portal_doc = get_portal_doc(rfq)
		portal_doc["supplier"] = rfq.suppliers[0].supplier
		portal_doc["items"][0]["cost_center"] = "Untrusted Cost Center"
		portal_doc["items"][0]["location"] = "Untrusted Location"

		sq = frappe.get_doc("Supplier Quotation", create_supplier_quotation(portal_doc))
		self.assertEqual(sq.items[0].cost_center, "_Test Cost Center - _TC")
		self.assertEqual(sq.items[0].location, "Block 1")

	def test_rate_quoted_from_portal_is_kept(self):
		from erpnext.accounts.doctype.pricing_rule.test_pricing_rule import make_pricing_rule

		item_code = "_Test RFQ Quoted Rate Item"
		if not frappe.db.exists("Item", item_code):
			make_item(item_code, {"stock_uom": "_Test UOM"})
		if not frappe.db.exists("Item Price", {"item_code": item_code, "price_list": "Standard Buying"}):
			frappe.get_doc(
				{
					"doctype": "Item Price",
					"item_code": item_code,
					"price_list": "Standard Buying",
					"price_list_rate": 100,
				}
			).insert()

		def assert_saved_rate(quoted_rate, expected_rate):
			rfq = make_request_for_quotation(item_code=item_code)
			rfq.supplier = rfq.suppliers[0].supplier
			rfq.buying_price_list = "Standard Buying"
			rfq.currency = frappe.db.get_value("Price List", "Standard Buying", "currency")
			# None leaves the row without a rate, as the portal sends a row the supplier did not touch
			if quoted_rate is not None:
				rfq.items[0].rate = quoted_rate
			supplier_quotation = frappe.get_doc("Supplier Quotation", create_supplier_quotation(rfq))

			self.assertEqual(supplier_quotation.items[0].price_list_rate, 100)
			self.assertEqual(supplier_quotation.items[0].rate, expected_rate)
			self.assertEqual(supplier_quotation.items[0].amount, expected_rate * 5)

		cases = ((0, 0), (50, 50), (None, 100), ("", 100))
		for quoted_rate, expected_rate in cases:
			with self.subTest(quoted_rate=quoted_rate, pricing_rule=False):
				assert_saved_rate(quoted_rate, expected_rate)

		pricing_rule = make_pricing_rule(
			title="_Test RFQ Buying Discount", item_code=item_code, buying=1, discount_percentage=10
		)
		self.addCleanup(frappe.delete_doc_if_exists, "Pricing Rule", pricing_rule.name)
		for quoted_rate, expected_rate in cases:
			with self.subTest(quoted_rate=quoted_rate, pricing_rule=True):
				assert_saved_rate(quoted_rate, expected_rate)

	def test_portal_page_embeds_only_the_quotation_fields(self):
		from erpnext.templates.pages.rfq import get_portal_doc

		rfq = make_request_for_quotation()
		portal_doc = get_portal_doc(rfq)
		embedded = frappe.as_json(portal_doc)
		for supplier in rfq.suppliers:
			self.assertNotIn(supplier.supplier, embedded)

		portal_doc["supplier"] = rfq.suppliers[0].supplier
		for item in portal_doc["items"]:
			item["rate"] = 100
		supplier_quotation = frappe.get_doc("Supplier Quotation", create_supplier_quotation(portal_doc))
		self.assertEqual(supplier_quotation.items[0].amount, 500)

	def test_supplier_portal_user_can_submit_a_quotation(self):
		from frappe.core.doctype.user_permission.test_user_permission import create_user

		from erpnext.templates.pages.rfq import get_portal_doc

		user = create_user("rfq_portal_supplier@example.com", "Supplier").name
		rfq = make_request_for_quotation()
		supplier = rfq.suppliers[0].supplier
		frappe.new_doc(
			"Portal User", user=user, parent=supplier, parentfield="portal_users", parenttype="Supplier"
		).insert()

		portal_doc = get_portal_doc(rfq)
		portal_doc["supplier"] = supplier
		for item in portal_doc["items"]:
			item["rate"] = 100

		with self.set_user(user):
			supplier_quotation = create_supplier_quotation(portal_doc)

		self.assertEqual(frappe.db.get_value("Supplier Quotation", supplier_quotation, "supplier"), supplier)

	def test_portal_row_left_untouched_is_quoted_at_zero(self):
		from erpnext.templates.pages.rfq import get_portal_doc

		item_code = make_item("_Test RFQ Untouched Rate Item", {"stock_uom": "_Test UOM"}).name
		frappe.get_doc(
			{
				"doctype": "Item Price",
				"item_code": item_code,
				"price_list": "Standard Buying",
				"price_list_rate": 100,
			}
		).insert()

		rfq = make_request_for_quotation(item_code=item_code)
		portal_doc = get_portal_doc(rfq)
		portal_doc["supplier"] = rfq.suppliers[0].supplier
		portal_doc["buying_price_list"] = "Standard Buying"
		portal_doc["currency"] = frappe.db.get_value("Price List", "Standard Buying", "currency")
		supplier_quotation = frappe.get_doc("Supplier Quotation", create_supplier_quotation(portal_doc))

		self.assertEqual(supplier_quotation.items[0].price_list_rate, 100)
		self.assertEqual(supplier_quotation.items[0].rate, 0)

	def test_portal_supplier_quotation_is_built_from_the_rfq_rows(self):
		make_request_for_quotation(
			supplier_data=[{"supplier": "_Test Supplier 2", "supplier_name": "_Test Supplier 2"}]
		)
		rfq = make_request_for_quotation()

		rfq.supplier = "_Test Supplier 2"
		self.assertRaises(frappe.PermissionError, create_supplier_quotation, rfq)

		rfq.supplier = rfq.suppliers[0].supplier
		rfq.items[0].item_code = "_Test Item 2"
		rfq.items[0].conversion_factor = 7
		supplier_quotation = frappe.get_doc("Supplier Quotation", create_supplier_quotation(rfq))

		self.assertEqual(
			(supplier_quotation.items[0].item_code, supplier_quotation.items[0].conversion_factor),
			("_Test Item", 1),
		)

	def test_missing_item_name_is_filled_from_the_item(self):
		rfq = make_request_for_quotation(do_not_save=True)
		rfq.items[0].item_name = None
		rfq.insert()

		self.assertEqual(rfq.items[0].item_name, frappe.db.get_value("Item", "_Test Item", "item_name"))

	def test_make_duplicate_supplier_quotation_from_portal(self):
		rfq = make_request_for_quotation()
		rfq.supplier = rfq.suppliers[0].supplier
		supplier_quotation = frappe.get_doc("Supplier Quotation", create_supplier_quotation(rfq))
		supplier_quotation.submit()

		with self.assertRaisesRegex(frappe.ValidationError, "already exists"):
			create_supplier_quotation(rfq)

		supplier_quotation.cancel()
		self.assertTrue(create_supplier_quotation(rfq))

	def test_make_multi_uom_supplier_quotation(self):
		item_code = "_Test Multi UOM RFQ Item"
		if not frappe.db.exists("Item", item_code):
			item = make_item(item_code, {"stock_uom": "_Test UOM"})
			row = item.append("uoms", {"uom": "Kg", "conversion_factor": 2})
			row.db_update()

		rfq = make_request_for_quotation(item_code="_Test Multi UOM RFQ Item", uom="Kg", conversion_factor=2)
		rfq.get("items")[0].rate = 100
		rfq.supplier = rfq.suppliers[0].supplier

		self.assertEqual(rfq.items[0].stock_qty, 10)

		supplier_quotation_name = create_supplier_quotation(rfq)
		supplier_quotation = frappe.get_doc("Supplier Quotation", supplier_quotation_name)

		self.assertEqual(supplier_quotation.items[0].qty, 5)
		self.assertEqual(supplier_quotation.items[0].stock_qty, 10)

	def test_make_rfq_from_opportunity(self):
		opportunity = make_opportunity(with_items=1)
		supplier_data = get_supplier_data()
		rfq = make_rfq(opportunity.name)

		self.assertEqual(len(rfq.get("items")), len(opportunity.get("items")))
		rfq.message_for_supplier = "Please supply the specified items at the best possible rates."

		for item in rfq.items:
			item.warehouse = "_Test Warehouse - _TC"

		for data in supplier_data:
			rfq.append("suppliers", data)

		rfq.status = "Draft"
		rfq.submit()

	def test_get_link(self):
		rfq = make_request_for_quotation()
		parsed_link = urlparse(rfq.get_link())
		self.assertEqual(parsed_link.path, f"/supplier-portal/rfqs/{rfq.name}")

		# a user can act for several suppliers: the mail to each opens the RFQ for that one
		link = urlparse(rfq.get_link("Rock & Roll Supplies"))
		self.assertEqual(link.path, parsed_link.path)
		self.assertEqual(parse_qs(link.query), {"supplier": ["Rock & Roll Supplies"]})

	def test_email_preview_keeps_formatting_and_drops_event_handlers(self):
		rfq = make_request_for_quotation(
			supplier_data=[
				{
					"supplier": "_Test Supplier",
					"supplier_name": "_Test Supplier",
					"email_id": "rfq-preview-supplier@example.com",
				}
			],
			do_not_submit=True,
		)
		rfq.use_html = 1
		rfq.mfs_html = '<p>Dear {{ supplier_name }}</p><b onclick="return false">Steel Sheet</b>'
		rfq.save()

		supplier = rfq.suppliers[0]
		preview = rfq.get_supplier_email_preview(supplier.supplier)

		self.assertIn(f"<p>Dear {supplier.supplier_name}</p>", preview["message"])
		self.assertIn("<b>Steel Sheet</b>", preview["message"])
		self.assertNotIn("onclick", preview["message"])

		rfq.mfs_html = "{{ frappe.db.get_value('User', 'Administrator', 'name') }}"
		self.assertRaisesRegex(
			frappe.ValidationError,
			"could not be rendered",
			rfq.get_supplier_email_preview,
			supplier.supplier,
		)

	def test_send_supplier_emails_needs_write_permission(self):
		from unittest.mock import patch

		from erpnext.buying.doctype.request_for_quotation.request_for_quotation import (
			RequestforQuotation,
			send_supplier_emails,
		)
		from erpnext.tests.permission_test_utils import as_user, make_fenced_user

		rfq = make_request_for_quotation()
		email_id = "rfq-send-email-supplier@example.com"
		rfq.suppliers[0].db_set({"email_id": email_id, "send_email": 1})
		reader = make_fenced_user("rfq-send-email-reader@example.com", ["Stock User"])
		manager = make_fenced_user("rfq-send-email-manager@example.com", ["Purchase Manager"])

		with patch.object(RequestforQuotation, "send_email") as send_email:
			with as_user(reader):
				self.assertRaises(frappe.PermissionError, send_supplier_emails, rfq.name)
			self.assertFalse(frappe.db.exists("User", email_id))
			send_email.assert_not_called()

			with as_user(manager):
				send_supplier_emails(rfq.name)
			send_email.assert_called_once()

		self.assertTrue(frappe.db.exists("User", email_id))
		self.assertEqual(
			frappe.db.get_value("Request for Quotation Supplier", rfq.suppliers[0].name, "email_sent"), 1
		)

	def test_get_pdf(self):
		rfq = make_request_for_quotation()
		get_pdf(rfq.name, rfq.get("suppliers")[0].supplier)
		self.assertEqual(frappe.local.response.type, "pdf")

	def test_portal_user_with_new_supplier(self):
		supplier_doc = frappe.get_doc(
			{
				"doctype": "Supplier",
				"supplier_name": "Test Supplier for RFQ",
				"supplier_group": "_Test Supplier Group",
			}
		).insert()

		self.assertFalse(supplier_doc.portal_users)

		rfq = make_request_for_quotation(
			supplier_data=[
				{
					"supplier": supplier_doc.name,
					"supplier_name": supplier_doc.supplier_name,
					"email_id": "123_testrfquser@example.com",
				}
			],
			do_not_submit=True,
		)
		for rfq_supplier in rfq.suppliers:
			rfq.update_supplier_contact(rfq_supplier, rfq.get_link())

		supplier_doc.reload()
		self.assertTrue(supplier_doc.portal_users[0].user)
		self.assertIn("Supplier", frappe.get_roles(supplier_doc.portal_users[0].user))

	def test_staff_or_other_party_user_is_not_made_portal_user(self):
		from frappe.core.doctype.user_permission.test_user_permission import create_user

		supplier_doc = frappe.get_doc(
			{
				"doctype": "Supplier",
				"supplier_name": "Test Supplier for RFQ Staff",
				"supplier_group": "_Test Supplier Group",
			}
		).insert()
		customer = frappe.get_doc(
			{
				"doctype": "Customer",
				"customer_name": supplier_doc.name,
				"customer_group": "_Test Customer Group",
				"territory": "_Test Territory",
			}
		).insert()
		self.assertEqual(customer.name, supplier_doc.name)

		staff = create_user("rfq_staff_user@example.com", "Accounts Manager")
		self.assertEqual(staff.user_type, "System User")
		other_supplier_user = create_user("rfq_other_supplier_user@example.com", "Supplier").name
		customer_user = create_user("rfq_customer_user@example.com", "Customer").name
		for user, parenttype, parent in (
			(other_supplier_user, "Supplier", "_Test Supplier 1"),
			(customer_user, "Customer", customer.name),
		):
			frappe.new_doc(
				"Portal User", user=user, parent=parent, parentfield="portal_users", parenttype=parenttype
			).insert()

		rfq = make_request_for_quotation(
			supplier_data=[{"supplier": supplier_doc.name, "supplier_name": supplier_doc.supplier_name}],
			do_not_submit=True,
		)
		rfq_supplier = rfq.suppliers[0]
		for user in (staff.name, other_supplier_user, customer_user):
			rfq_supplier.email_id = user
			rfq.update_supplier_contact(rfq_supplier, rfq.get_link())

			self.assertFalse(
				frappe.db.exists(
					"Portal User", {"parenttype": "Supplier", "parent": supplier_doc.name, "user": user}
				)
			)

	@ERPNextTestSuite.change_settings("Buying Settings", {"allow_zero_qty_in_request_for_quotation": 1})
	def test_supplier_quotation_from_zero_qty_rfq(self):
		rfq = make_request_for_quotation(qty=0)
		sq = make_supplier_quotation_from_rfq(rfq.name, for_supplier=rfq.get("suppliers")[0].supplier)

		self.assertEqual(len(sq.items), 1)
		self.assertEqual(sq.items[0].qty, 0)
		self.assertEqual(sq.items[0].item_code, rfq.items[0].item_code)

	@ERPNextTestSuite.change_settings(
		"Buying Settings",
		{
			"allow_zero_qty_in_request_for_quotation": 1,
			"allow_zero_qty_in_supplier_quotation": 1,
		},
	)
	def test_supplier_quotation_from_zero_qty_rfq_in_portal(self):
		rfq = make_request_for_quotation(qty=0)
		rfq.supplier = rfq.suppliers[0].supplier
		sq_name = create_supplier_quotation(rfq)

		sq = frappe.get_doc("Supplier Quotation", sq_name)
		self.assertEqual(len(sq.items), 1)
		self.assertEqual(sq.items[0].qty, 0)
		self.assertEqual(sq.items[0].item_code, rfq.items[0].item_code)

	def test_cost_center_flows_from_mr_to_rfq(self):
		from erpnext.stock.doctype.material_request.mapper import (
			make_request_for_quotation as mr_make_rfq,
		)

		mr = make_material_request(cost_center="_Test Cost Center - _TC")
		rfq = mr_make_rfq(mr.name)

		self.assertEqual(rfq.items[0].cost_center, "_Test Cost Center - _TC")

	def test_cost_center_flows_from_rfq_to_supplier_quotation(self):
		rfq = make_request_for_quotation(do_not_submit=True)
		rfq.items[0].cost_center = "_Test Cost Center - _TC"
		rfq.save()
		rfq.submit()

		sq = make_supplier_quotation_from_rfq(rfq.name, for_supplier=rfq.get("suppliers")[0].supplier)

		self.assertEqual(sq.items[0].cost_center, "_Test Cost Center - _TC")

	def test_cost_center_flows_end_to_end_mr_rfq_sq(self):
		from erpnext.stock.doctype.material_request.mapper import (
			make_request_for_quotation as mr_make_rfq,
		)

		mr = make_material_request(cost_center="_Test Cost Center - _TC")
		rfq = mr_make_rfq(mr.name)
		rfq.append("suppliers", {"supplier": "_Test Supplier", "supplier_name": "_Test Supplier"})
		rfq.insert()
		rfq.submit()

		sq = make_supplier_quotation_from_rfq(rfq.name, for_supplier="_Test Supplier")

		self.assertEqual(sq.items[0].cost_center, "_Test Cost Center - _TC")

	def test_supplier_contact_reuses_user_found_by_email(self):
		from frappe.core.doctype.user.test_user import test_user

		with test_user(roles=["Supplier"], generated_id=True) as user:
			rfq = make_request_for_quotation(
				supplier_data=[
					{"supplier": "_Test Supplier", "supplier_name": "_Test Supplier", "email_id": user.email}
				],
				do_not_submit=True,
			)
			update_password_link, contact = rfq.update_supplier_contact(rfq.suppliers[0], rfq.get_link())

			self.assertFalse(update_password_link)
			self.assertEqual(
				frappe.db.get_value("Contact", contact, ["email_id", "user"]), (user.email, user.name)
			)

	def test_supplier_email_is_sent_from_the_session_users_email(self):
		from unittest.mock import patch

		from frappe.core.doctype.user.test_user import test_user

		from erpnext.buying.doctype.request_for_quotation.request_for_quotation import RequestforQuotation

		rfq = make_request_for_quotation(do_not_submit=True)
		with (
			patch.object(RequestforQuotation, "send_email") as send_email,
			test_user(roles=["Purchase Manager"], generated_id=True) as user,
			self.set_user(user.name),
		):
			rfq.supplier_rfq_mail(rfq.suppliers[0], "", rfq.get_link())

			self.assertEqual(frappe.utils.extract_email_id(send_email.call_args.args[1]), user.email)


def make_request_for_quotation(**args):
	"""
	:param supplier_data: List containing supplier data
	"""
	args = frappe._dict(args)
	supplier_data = args.get("supplier_data") if args.get("supplier_data") else get_supplier_data()
	rfq = frappe.new_doc("Request for Quotation")
	rfq.transaction_date = nowdate()
	rfq.status = "Draft"
	rfq.company = "_Test Company"
	rfq.message_for_supplier = "Please supply the specified items at the best possible rates."

	for data in supplier_data:
		rfq.append("suppliers", data)
		frappe.new_doc(
			"Portal User",
			user="Administrator",
			parent=data.get("supplier"),
			parentfield="portal_users",
			parenttype="Supplier",
		).insert()

	rfq.append(
		"items",
		{
			"item_code": args.item_code or "_Test Item",
			"description": "_Test Item",
			"uom": args.uom or "_Test UOM",
			"stock_uom": args.stock_uom or "_Test UOM",
			"qty": args.qty if args.qty is not None else 5,
			"conversion_factor": args.conversion_factor or 1.0,
			"warehouse": args.warehouse or "_Test Warehouse - _TC",
			"schedule_date": nowdate(),
		},
	)

	if not args.do_not_save:
		rfq.insert()
		if not args.do_not_submit:
			rfq.submit()

	return rfq


def make_supplier_with_contact(supplier_name, email_id):
	supplier = frappe.get_doc(
		{"doctype": "Supplier", "supplier_name": supplier_name, "supplier_group": "_Test Supplier Group"}
	).insert(ignore_if_duplicate=True)
	contact = frappe.get_doc(
		{
			"doctype": "Contact",
			"first_name": supplier_name,
			"is_primary_contact": 1,
			"email_ids": [{"email_id": email_id, "is_primary": 1}],
			"links": [{"link_doctype": "Supplier", "link_name": supplier.name}],
		}
	).insert()
	return supplier.name, contact.name


def get_supplier_data():
	return [
		{"supplier": "_Test Supplier", "supplier_name": "_Test Supplier"},
		{"supplier": "_Test Supplier 1", "supplier_name": "_Test Supplier 1"},
	]


supplier_wt_appos = [
	{
		"supplier": "_Test Supplier '1",
		"supplier_name": "_Test Supplier '1",
	}
]
