# Copyright (c) 2015, Frappe Technologies Pvt. Ltd. and Contributors
# See license.txt
import unittest

import frappe
from frappe.utils import nowdate

from erpnext.accounts.doctype.tax_rule.tax_rule import (
	ConflictingTaxRule,
	get_party_details,
	get_tax_template,
)
from erpnext.accounts.party import set_taxes
from erpnext.crm.doctype.opportunity.opportunity import make_quotation
from erpnext.crm.doctype.opportunity.test_opportunity import make_opportunity
from erpnext.tests.permission_test_utils import (
	MISSING_NAME,
	as_user,
	assert_not_found,
	assert_refused_for_names,
	assert_refused_without,
	make_fenced_user,
)
from erpnext.tests.utils import ERPNextTestSuite


class TestTaxRule(ERPNextTestSuite):
	def setUp(self):
		frappe.db.set_single_value("Shopping Cart Settings", "enabled", 0)

	def test_conflict(self):
		tax_rule1 = make_tax_rule(
			customer="_Test Customer",
			sales_tax_template="_Test Sales Taxes and Charges Template - _TC",
			priority=1,
		)
		tax_rule1.save()

		tax_rule2 = make_tax_rule(
			customer="_Test Customer",
			sales_tax_template="_Test Sales Taxes and Charges Template - _TC",
			priority=1,
		)

		self.assertRaises(ConflictingTaxRule, tax_rule2.save)

	def test_conflict_with_non_overlapping_dates(self):
		tax_rule1 = make_tax_rule(
			customer="_Test Customer",
			sales_tax_template="_Test Sales Taxes and Charges Template - _TC",
			priority=1,
			from_date="2015-01-01",
		)
		tax_rule1.save()

		tax_rule2 = make_tax_rule(
			customer="_Test Customer",
			sales_tax_template="_Test Sales Taxes and Charges Template - _TC",
			priority=1,
			to_date="2013-01-01",
		)

		tax_rule2.save()
		self.assertTrue(tax_rule2.name)

	def test_for_parent_customer_group(self):
		tax_rule1 = make_tax_rule(
			customer_group="All Customer Groups",
			sales_tax_template="_Test Sales Taxes and Charges Template - _TC",
			priority=1,
			from_date="2015-01-01",
		)
		tax_rule1.save()
		self.assertEqual(
			get_tax_template("2015-01-01", {"customer_group": "Commercial", "use_for_shopping_cart": 1}),
			"_Test Sales Taxes and Charges Template - _TC",
		)

	def test_for_parent_supplier_group(self):
		purchase_template = "_Test Purchase Taxes and Charges Template - _TC"
		if not frappe.db.exists("Purchase Taxes and Charges Template", purchase_template):
			frappe.get_doc(
				{
					"doctype": "Purchase Taxes and Charges Template",
					"title": "_Test Purchase Taxes and Charges Template",
					"company": "_Test Company",
					"taxes": [
						{
							"account_head": "_Test Account VAT - _TC",
							"charge_type": "On Net Total",
							"description": "VAT",
							"doctype": "Purchase Taxes and Charges",
							"cost_center": "Main - _TC",
							"rate": 6,
						}
					],
				}
			).insert()

		other_group = frappe.new_doc("Supplier Group")
		other_group.supplier_group_name = "_Test Tax Rule Supplier Group"
		other_group.parent_supplier_group = "All Supplier Groups"
		other_group.insert()

		tax_rule = make_tax_rule(
			supplier_group=other_group.name,
			tax_type="Purchase",
			purchase_tax_template=purchase_template,
			priority=1,
			use_for_shopping_cart=0,
			from_date="2015-01-01",
			save=1,
		)

		# no group sent, as from a Purchase Receipt: "_Test Supplier" is in "_Test Supplier Group"
		self.assertIsNone(set_taxes("_Test Supplier", "Supplier", "2015-01-01", "_Test Company"))

		tax_rule.supplier_group = "All Supplier Groups"
		tax_rule.save()
		self.assertEqual(
			set_taxes("_Test Supplier", "Supplier", "2015-01-01", "_Test Company"), purchase_template
		)

		# "_Test Supplier Group" has "All Supplier Groups" as its parent — should match hierarchically
		self.assertEqual(
			get_tax_template(
				"2015-01-01",
				{
					"supplier_group": "_Test Supplier Group",
					"tax_type": "Purchase",
					"use_for_shopping_cart": 0,
				},
			),
			purchase_template,
		)

	def test_use_for_shopping_cart_filter(self):
		city = "Test Cart City"
		# higher priority ensures this rule wins when use_for_shopping_cart is not filtered
		make_tax_rule(
			customer="_Test Customer",
			billing_city=city,
			sales_tax_template="_Test Sales Taxes and Charges Template - _TC",
			use_for_shopping_cart=0,
			priority=2,
			save=1,
		)
		make_tax_rule(
			customer="_Test Customer",
			billing_city=city,
			sales_tax_template="_Test Sales Taxes and Charges Template 1 - _TC",
			use_for_shopping_cart=1,
			priority=1,
			save=1,
		)

		# Cart request (use_for_shopping_cart=1) filters to cart rules only
		self.assertEqual(
			get_tax_template(
				"2015-01-01",
				{"customer": "_Test Customer", "billing_city": city, "use_for_shopping_cart": 1},
			),
			"_Test Sales Taxes and Charges Template 1 - _TC",
		)

		# Non-cart request omits use_for_shopping_cart — no filter is applied, both rules
		# are candidates; non-cart rule wins by higher priority
		self.assertEqual(
			get_tax_template(
				"2015-01-01",
				{"customer": "_Test Customer", "billing_city": city},
			),
			"_Test Sales Taxes and Charges Template - _TC",
		)

	def test_use_for_shopping_cart_default(self):
		city = "Test Default Cart City"
		# use_for_shopping_cart not set — Check field defaults to 0
		make_tax_rule(
			customer="_Test Customer",
			billing_city=city,
			sales_tax_template="_Test Sales Taxes and Charges Template - _TC",
			use_for_shopping_cart=0,  # Default is set to 1.
			save=1,
		)

		# Non-cart request (no use_for_shopping_cart in args) matches the rule
		self.assertEqual(
			get_tax_template(
				"2015-01-01",
				{"customer": "_Test Customer", "billing_city": city},
			),
			"_Test Sales Taxes and Charges Template - _TC",
		)

		# Cart request (use_for_shopping_cart=1) does not match — rule has default 0
		self.assertIsNone(
			get_tax_template(
				"2015-01-01",
				{"customer": "_Test Customer", "billing_city": city, "use_for_shopping_cart": 1},
			)
		)

	def test_conflict_with_overlapping_dates(self):
		tax_rule1 = make_tax_rule(
			customer="_Test Customer",
			sales_tax_template="_Test Sales Taxes and Charges Template - _TC",
			priority=1,
			from_date="2015-01-01",
			to_date="2015-01-05",
		)
		tax_rule1.save()

		tax_rule2 = make_tax_rule(
			customer="_Test Customer",
			sales_tax_template="_Test Sales Taxes and Charges Template - _TC",
			priority=1,
			from_date="2015-01-03",
			to_date="2015-01-09",
		)

		self.assertRaises(ConflictingTaxRule, tax_rule2.save)

	def test_tax_template(self):
		tax_rule = make_tax_rule()
		self.assertEqual(tax_rule.purchase_tax_template, None)

	def test_select_tax_rule_based_on_customer(self):
		make_tax_rule(
			customer="_Test Customer",
			sales_tax_template="_Test Sales Taxes and Charges Template - _TC",
			save=1,
		)

		make_tax_rule(
			customer="_Test Customer 1",
			sales_tax_template="_Test Sales Taxes and Charges Template 1 - _TC",
			save=1,
		)

		make_tax_rule(
			customer="_Test Customer 2",
			sales_tax_template="_Test Sales Taxes and Charges Template 2 - _TC",
			save=1,
		)

		self.assertEqual(
			get_tax_template("2015-01-01", {"customer": "_Test Customer 2"}),
			"_Test Sales Taxes and Charges Template 2 - _TC",
		)

	def test_select_tax_rule_based_on_tax_category(self):
		make_tax_rule(
			customer="_Test Customer",
			tax_category="_Test Tax Category 1",
			sales_tax_template="_Test Sales Taxes and Charges Template 1 - _TC",
			save=1,
		)

		make_tax_rule(
			customer="_Test Customer",
			tax_category="_Test Tax Category 2",
			sales_tax_template="_Test Sales Taxes and Charges Template 2 - _TC",
			save=1,
		)

		self.assertFalse(get_tax_template("2015-01-01", {"customer": "_Test Customer"}))

		self.assertEqual(
			get_tax_template(
				"2015-01-01", {"customer": "_Test Customer", "tax_category": "_Test Tax Category 1"}
			),
			"_Test Sales Taxes and Charges Template 1 - _TC",
		)
		self.assertEqual(
			get_tax_template(
				"2015-01-01", {"customer": "_Test Customer", "tax_category": "_Test Tax Category 2"}
			),
			"_Test Sales Taxes and Charges Template 2 - _TC",
		)

		make_tax_rule(
			customer="_Test Customer",
			tax_category="",
			sales_tax_template="_Test Sales Taxes and Charges Template - _TC",
			save=1,
		)

		self.assertEqual(
			get_tax_template("2015-01-01", {"customer": "_Test Customer"}),
			"_Test Sales Taxes and Charges Template - _TC",
		)

	def test_select_tax_rule_based_on_better_match(self):
		make_tax_rule(
			customer="_Test Customer",
			billing_city="Test City",
			billing_state="Test State",
			sales_tax_template="_Test Sales Taxes and Charges Template - _TC",
			save=1,
		)

		make_tax_rule(
			customer="_Test Customer",
			billing_city="Test City1",
			billing_state="Test State",
			sales_tax_template="_Test Sales Taxes and Charges Template 1 - _TC",
			save=1,
		)

		self.assertEqual(
			get_tax_template(
				"2015-01-01",
				{"customer": "_Test Customer", "billing_city": "Test City", "billing_state": "Test State"},
			),
			"_Test Sales Taxes and Charges Template - _TC",
		)

	def test_select_tax_rule_based_on_state_match(self):
		make_tax_rule(
			customer="_Test Customer",
			shipping_state="Test State",
			sales_tax_template="_Test Sales Taxes and Charges Template - _TC",
			save=1,
		)

		make_tax_rule(
			customer="_Test Customer",
			shipping_state="Test State12",
			sales_tax_template="_Test Sales Taxes and Charges Template 1 - _TC",
			priority=2,
			save=1,
		)

		self.assertEqual(
			get_tax_template("2015-01-01", {"customer": "_Test Customer", "shipping_state": "Test State"}),
			"_Test Sales Taxes and Charges Template - _TC",
		)

	def test_select_tax_rule_based_on_better_priority(self):
		make_tax_rule(
			customer="_Test Customer",
			billing_city="Test City",
			sales_tax_template="_Test Sales Taxes and Charges Template - _TC",
			priority=1,
			save=1,
		)

		make_tax_rule(
			customer="_Test Customer",
			billing_city="Test City",
			sales_tax_template="_Test Sales Taxes and Charges Template 1 - _TC",
			priority=2,
			save=1,
		)

		self.assertEqual(
			get_tax_template("2015-01-01", {"customer": "_Test Customer", "billing_city": "Test City"}),
			"_Test Sales Taxes and Charges Template 1 - _TC",
		)

	def test_select_tax_rule_based_cross_matching_keys(self):
		make_tax_rule(
			customer="_Test Customer",
			billing_city="Test City",
			sales_tax_template="_Test Sales Taxes and Charges Template - _TC",
			save=1,
		)

		make_tax_rule(
			customer="_Test Customer 1",
			billing_city="Test City 1",
			sales_tax_template="_Test Sales Taxes and Charges Template 1 - _TC",
			save=1,
		)

		self.assertEqual(
			get_tax_template("2015-01-01", {"customer": "_Test Customer", "billing_city": "Test City 1"}),
			None,
		)

	def test_select_tax_rule_based_cross_partially_keys(self):
		make_tax_rule(
			customer="_Test Customer",
			billing_city="Test City",
			sales_tax_template="_Test Sales Taxes and Charges Template - _TC",
			save=1,
		)

		make_tax_rule(
			billing_city="Test City 1",
			sales_tax_template="_Test Sales Taxes and Charges Template 1 - _TC",
			save=1,
		)

		self.assertEqual(
			get_tax_template("2015-01-01", {"customer": "_Test Customer", "billing_city": "Test City 1"}),
			"_Test Sales Taxes and Charges Template 1 - _TC",
		)

	def test_taxes_fetch_via_tax_rule(self):
		make_tax_rule(
			customer="_Test Customer",
			billing_city="_Test City",
			sales_tax_template="_Test Sales Taxes and Charges Template - _TC",
			save=1,
		)

		# create opportunity for customer
		opportunity = make_opportunity(with_items=1)

		# make quotation from opportunity
		quotation = make_quotation(opportunity.name)
		quotation.save()

		self.assertEqual(quotation.taxes_and_charges, "_Test Sales Taxes and Charges Template - _TC")

		# Check if accounts heads and rate fetched are also fetched from tax template or not
		self.assertTrue(len(quotation.taxes) > 0)

	def test_get_party_details_respects_customer_user_permission(self):
		user = make_fenced_user("tax-rule-party-user@example.com", ["Accounts Manager"])

		with as_user(user):
			details = get_party_details("_Test Customer 2", "customer")
		self.assertEqual(details.get("billing_city"), "Lagos")

		make_fenced_user(user, ["Accounts Manager"], [("Customer", "_Test Customer")])
		with as_user(user):
			details = get_party_details("_Test Customer", "customer")
			self.assertEqual(details.get("billing_state"), "Test State")

			assert_refused_without(
				self,
				["_Test Customer Group", "_Test Territory", "Lagos"],
				get_party_details,
				"_Test Customer 2",
				"customer",
			)

			def build_kwargs(party):
				return {"party": party, "party_type": "customer"}

			assert_refused_for_names(
				self,
				get_party_details,
				build_kwargs,
				[["_Test Customer 2"]],
				type_gated=True,
				caller_supplied=True,
			)

	def test_get_party_details_refuses_unreadable_address(self):
		user = make_fenced_user(
			"tax-rule-address-user@example.com",
			["Accounts Manager"],
			[("Address", "_Test Address for Customer-Office")],
		)

		with as_user(user):
			details = get_party_details(
				"_Test Customer", "customer", {"billing_address": "_Test Address for Customer-Office"}
			)
			self.assertEqual(details.get("billing_city"), "_Test City")

			for fieldname in ("billing_address", "shipping_address"):
				assert_refused_without(
					self,
					["_Test Customer 2", "Lagos"],
					get_party_details,
					"_Test Customer",
					"customer",
					{fieldname: "_Test Billing Address Title-Billing"},
				)
				assert_not_found(
					self, get_party_details, "_Test Customer", "customer", {fieldname: MISSING_NAME}
				)

	def test_get_party_details_refuses_unreadable_default_address(self):
		user = make_fenced_user(
			"tax-rule-default-address-user@example.com",
			["Accounts Manager"],
			[("Address", "_Test Address for Customer-Office")],
		)

		with as_user(user):
			details = get_party_details("_Test Customer", "customer")
		self.assertEqual(details.get("billing_city"), "_Test City")

		make_fenced_user(user, ["Accounts Manager"], [("Address", "_Test Billing Address 2 Title-Billing")])
		with as_user(user):
			assert_refused_without(
				self,
				["_Test Address for Customer-Office", "_Test City", "Test State"],
				get_party_details,
				"_Test Customer",
				"customer",
			)

	def test_set_taxes_does_not_check_party_details_permission(self):
		make_tax_rule(
			customer="_Test Customer 2",
			sales_tax_template="_Test Sales Taxes and Charges Template 2 - _TC",
			save=1,
		)
		user = make_fenced_user("tax-rule-stock-user@example.com", ["Stock User"])

		with as_user(user):
			assert_refused_without(
				self,
				["_Test Customer Group", "_Test Territory", "Lagos"],
				get_party_details,
				"_Test Customer 2",
				"Customer",
				{"billing_address": "_Test Billing Address Title-Billing"},
			)
			self.assertEqual(
				set_taxes(
					"_Test Customer 2",
					"Customer",
					nowdate(),
					"_Test Company",
					billing_address="_Test Billing Address Title-Billing",
				),
				"_Test Sales Taxes and Charges Template 2 - _TC",
			)


def make_tax_rule(**args):
	args = frappe._dict(args)

	tax_rule = frappe.new_doc("Tax Rule")

	for key, val in args.items():
		if key != "save":
			tax_rule.set(key, val)

	tax_rule.company = args.company or "_Test Company"

	if args.save:
		tax_rule.insert()

	return tax_rule
