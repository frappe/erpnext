# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and Contributors
# License: GNU General Public License v3. See license.txt

import inspect

import frappe
from frappe.desk.notifications import extract_mentions
from frappe.utils import add_days, today

from erpnext.buying.doctype.purchase_order.test_purchase_order import create_purchase_order
from erpnext.buying.doctype.request_for_quotation.mapper import make_supplier_quotation_from_rfq
from erpnext.buying.doctype.request_for_quotation.test_request_for_quotation import (
	make_request_for_quotation,
)
from erpnext.exceptions import PartyDisabled, PartyFrozen
from erpnext.portal import portal_account, supplier_portal
from erpnext.tests.utils import ERPNextTestSuite

SUPPLIER = "_Test Supplier"
OTHER_SUPPLIER = "_Test Supplier 1"
USER = "supplier-portal@example.com"


class TestSupplierPortal(ERPNextTestSuite):
	def setUp(self):
		make_portal_user(USER, SUPPLIER)
		# cached documents and roles outlive the rollback after each test
		self.addCleanup(frappe.clear_document_cache, "Supplier", SUPPLIER)
		self.addCleanup(frappe.clear_cache, user=USER)

	def test_another_suppliers_documents_are_not_found(self):
		rfq = make_request_for_quotation()
		own = make_quotation(rfq, SUPPLIER)
		other = make_quotation(rfq, OTHER_SUPPLIER)
		order = create_purchase_order(supplier=OTHER_SUPPLIER)

		with self.set_user(USER):
			self.assertEqual(supplier_portal.get_quotation(own.name)["name"], own.name)
			self.assertRaises(frappe.DoesNotExistError, supplier_portal.get_quotation, other.name)
			self.assertRaises(frappe.DoesNotExistError, supplier_portal.get_order, order.name)

	def test_drafts_are_not_found(self):
		order = create_purchase_order(supplier=SUPPLIER, do_not_submit=True)

		with self.set_user(USER):
			self.assertRaises(frappe.DoesNotExistError, supplier_portal.get_order, order.name)

	def test_rfq_the_supplier_is_not_invited_to_is_not_found(self):
		rfq = make_request_for_quotation(supplier_data=[{"supplier": OTHER_SUPPLIER}])

		with self.set_user(USER):
			self.assertRaises(frappe.DoesNotExistError, supplier_portal.get_rfq, rfq.name)
			self.assertRaises(frappe.DoesNotExistError, send_quote, rfq)

	def test_only_published_comments_are_shown(self):
		quotation = make_quotation(make_request_for_quotation(), SUPPLIER)
		for content, published in (("For the supplier", 1), ("Internal note", 0)):
			quotation.add_comment("Comment", content).db_set("published", published)

		with self.set_user(USER):
			comments = supplier_portal.get_portal_comments("Supplier Quotation", quotation.name)

		self.assertEqual([comment.content for comment in comments], ["For the supplier"])

	def test_cannot_comment_on_another_suppliers_document(self):
		quotation = make_quotation(make_request_for_quotation(), OTHER_SUPPLIER)

		with self.set_user(USER):
			self.assertRaises(
				frappe.DoesNotExistError,
				supplier_portal.add_portal_comment,
				"Supplier Quotation",
				quotation.name,
				"Hello",
			)

	def test_mentions_are_dropped_from_comments(self):
		quotation = make_quotation(make_request_for_quotation(), SUPPLIER)
		html = '<p>Hi <span class="mention" data-id="Administrator">@Administrator</span></p>'

		with self.set_user(USER):
			comment = supplier_portal.add_portal_comment("Supplier Quotation", quotation.name, html)

		content = frappe.db.get_value("Comment", comment["name"], "content")
		self.assertEqual(extract_mentions(content), [])
		self.assertIn("@Administrator", content)

	def test_quote_is_sent_and_revised_as_the_supplier(self):
		rfq = make_request_for_quotation()

		with self.set_user(USER):
			first = send_quote(rfq)
			revision = send_quote(rfq, rate=90)

		self.assertEqual(
			frappe.db.get_value("Supplier Quotation", first, ["docstatus", "owner", "modified_by"]),
			(2, USER, USER),
		)
		self.assertEqual(
			frappe.db.get_value("Supplier Quotation", revision, ["docstatus", "owner", "amended_from"]),
			(1, USER, first),
		)

	def test_quote_needs_real_numbers(self):
		rfq = make_request_for_quotation()
		line = {"name": rfq.items[0].name, "qty": 1, "rate": 100, "discount": 0}

		with self.set_user(USER):
			for field in ("rate", "qty", "discount"):
				for value in ("nan", "inf", "-inf", float("nan")):
					items = [{**line, field: value}]
					with self.subTest(field=field, value=value):
						with self.assertRaisesRegex(frappe.ValidationError, "enter valid numbers"):
							supplier_portal.submit_rfq_quotation(
								rfq.name, items, valid_till=add_days(today(), 10)
							)
						with self.assertRaisesRegex(frappe.ValidationError, "enter valid numbers"):
							supplier_portal.preview_rfq_quotation(rfq.name, items)

			self.assertIsNone(supplier_portal.get_rfq(rfq.name)["quotation"])

	def test_frozen_supplier_cannot_quote(self):
		rfq = make_request_for_quotation()
		# a role allowed to post for frozen parties, which the supplier does not have
		frappe.db.set_value("Company", rfq.company, "role_allowed_for_frozen_entries", "Accounts Manager")
		self.addCleanup(frappe.clear_document_cache, "Company", rfq.company)
		set_supplier(is_frozen=1)

		with self.set_user(USER):
			self.assertRaises(PartyFrozen, send_quote, rfq)

	def test_disabled_supplier_cannot_quote(self):
		rfq = make_request_for_quotation()
		set_supplier(disabled=1)

		with self.set_user(USER):
			self.assertRaises(PartyDisabled, send_quote, rfq)

	def test_portal_is_closed_without_the_supplier_role(self):
		quotation = make_quotation(make_request_for_quotation(), SUPPLIER)
		# still listed under the supplier's portal users
		frappe.db.delete("Has Role", {"parent": USER, "role": "Supplier"})
		frappe.clear_cache(user=USER)

		with self.set_user(USER):
			self.assertRaises(frappe.DoesNotExistError, supplier_portal.get_quotation, quotation.name)
			self.assertEqual(supplier_portal.get_portal_context()["suppliers"], [])

	def test_a_supplier_may_call_every_portal_endpoint(self):
		# calling the functions directly, as the other tests do, skips the check the API makes
		endpoints = [
			function
			for module in (supplier_portal, portal_account)
			for _name, function in inspect.getmembers(module, inspect.isfunction)
			if function in frappe.whitelisted and function.__module__ == module.__name__
		]
		self.assertIn(supplier_portal.get_portal_context, endpoints)
		self.assertIn(portal_account.get_account, endpoints)

		with self.set_user(USER):
			for endpoint in endpoints:
				with self.subTest(endpoint=endpoint.__name__):
					frappe.is_whitelisted(endpoint)

	def test_user_with_two_suppliers_chooses_whom_to_quote_for(self):
		add_portal_user(USER, OTHER_SUPPLIER)
		rfq = make_request_for_quotation()

		with self.set_user(USER):
			self.assertRaises(frappe.ValidationError, send_quote, rfq)
			first = send_quote(rfq, supplier=SUPPLIER)
			# the other supplier has still to quote, but this is a revision of the first one's
			revision = send_quote(rfq, rate=90, supplier=SUPPLIER)
			other = send_quote(rfq, supplier=OTHER_SUPPLIER)
			other_revision = send_quote(rfq, rate=80, supplier=OTHER_SUPPLIER)

			page = supplier_portal.get_rfq(rfq.name, OTHER_SUPPLIER)
			self.assertEqual(page["supplier"], OTHER_SUPPLIER)
			self.assertEqual(page["quotation"]["name"], other_revision)
			self.assertEqual(page["supplier_name"], OTHER_SUPPLIER)

		fields = ["supplier", "amended_from"]
		self.assertEqual(frappe.db.get_value("Supplier Quotation", revision, fields), (SUPPLIER, first))
		self.assertEqual(
			frappe.db.get_value("Supplier Quotation", other_revision, fields), (OTHER_SUPPLIER, other)
		)

	def test_cannot_quote_for_a_supplier_the_user_does_not_act_for(self):
		rfq = make_request_for_quotation()

		with self.set_user(USER):
			self.assertRaises(frappe.DoesNotExistError, send_quote, rfq, supplier=OTHER_SUPPLIER)
			self.assertRaises(frappe.DoesNotExistError, supplier_portal.get_rfq, rfq.name, OTHER_SUPPLIER)
			self.assertEqual(supplier_portal.get_rfq(rfq.name)["supplier"], SUPPLIER)

	def test_rfq_sent_to_two_of_the_users_suppliers_is_listed_for_each(self):
		add_portal_user(USER, OTHER_SUPPLIER)
		rfq = make_request_for_quotation()

		with self.set_user(USER):
			before = supplier_portal.get_list_page("rfqs", "To quote")["counts"]
			send_quote(rfq, supplier=SUPPLIER)
			after = supplier_portal.get_list_page("rfqs", "To quote")["counts"]
			listed = supplier_portal.get_list_page("rfqs", "All", search=rfq.name)
			waiting = supplier_portal.get_list_page("rfqs", "To quote", search=rfq.name)
			second_page = supplier_portal.get_list_page("rfqs", "All", search=rfq.name, start=1)

		self.assertEqual(
			{(row.supplier, row.supplier_name, row.quote_status) for row in listed["rows"]},
			{(SUPPLIER, SUPPLIER, "Received"), (OTHER_SUPPLIER, OTHER_SUPPLIER, "Pending")},
		)
		self.assertEqual(listed["total"], 2)
		self.assertEqual([row.supplier for row in waiting["rows"]], [OTHER_SUPPLIER])
		self.assertEqual(second_page["rows"], listed["rows"][1:])
		self.assertEqual((before["To quote"] - after["To quote"], after["Quoted"] - before["Quoted"]), (1, 1))

	def test_documents_name_the_supplier_only_when_the_user_has_several(self):
		quotation = make_quotation(make_request_for_quotation(), SUPPLIER)
		order = create_purchase_order(supplier=SUPPLIER)

		def names():
			return {
				supplier_portal.get_quotation(quotation.name)["supplier_name"],
				supplier_portal.get_order(order.name)["supplier_name"],
				*(row.supplier_name for row in supplier_portal.get_list_page("orders")["rows"]),
			}

		with self.set_user(USER):
			self.assertEqual(names(), {None})

		add_portal_user(USER, OTHER_SUPPLIER)
		with self.set_user(USER):
			self.assertIn(SUPPLIER, names())
			self.assertNotIn(None, names())


def make_portal_user(email: str, supplier: str) -> None:
	frappe.get_doc(
		{
			"doctype": "User",
			"email": email,
			"first_name": "Portal",
			"user_type": "Website User",
			"send_welcome_email": 0,
			"roles": [{"role": "Supplier"}],
		}
	).insert(ignore_permissions=True)
	add_portal_user(email, supplier)


def add_portal_user(email: str, supplier: str) -> None:
	frappe.new_doc(
		"Portal User", user=email, parent=supplier, parentfield="portal_users", parenttype="Supplier"
	).insert()


def make_quotation(rfq, supplier: str):
	quotation = make_supplier_quotation_from_rfq(rfq.name, for_supplier=supplier)
	quotation.submit()
	return quotation


def send_quote(rfq, rate: float = 100, supplier: str | None = None) -> str:
	items = [{"name": row.name, "qty": row.qty, "rate": rate} for row in rfq.items]
	return supplier_portal.submit_rfq_quotation(
		rfq.name, items, valid_till=add_days(today(), 10), supplier=supplier
	)


def set_supplier(**values) -> None:
	frappe.db.set_value("Supplier", SUPPLIER, values)
	frappe.clear_document_cache("Supplier", SUPPLIER)
