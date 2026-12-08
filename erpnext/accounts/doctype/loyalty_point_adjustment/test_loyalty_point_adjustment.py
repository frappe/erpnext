# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and Contributors
# See license.txt

import frappe
from frappe.utils import add_days, getdate, today

from erpnext.accounts.doctype.loyalty_program.loyalty_program import get_loyalty_details
from erpnext.accounts.doctype.loyalty_program.test_loyalty_program import make_loyalty_program
from erpnext.accounts.doctype.sales_invoice.test_sales_invoice import create_sales_invoice
from erpnext.tests.utils import ERPNextTestSuite

PROGRAM = "_Test Adjustment Loyalty"
CUSTOMER = "Test Loyalty Customer"


class TestLoyaltyPointAdjustment(ERPNextTestSuite):
	def setUp(self):
		make_adjustment_program()
		frappe.db.set_value("Customer", CUSTOMER, "loyalty_program", PROGRAM)

	def test_opening_points_are_added_and_removed_on_cancel(self):
		expiry_date = add_days(today(), 100)
		adjustment = make_adjustment(
			is_opening=1, points=[{"loyalty_points": 1200, "expiry_date": expiry_date, "reason": "Migration"}]
		)

		entry = get_entries(adjustment)[0]
		self.assertEqual(entry.entry_type, "Opening")
		self.assertEqual(entry.loyalty_points, 1200)
		self.assertEqual(entry.purchase_amount, 0)
		self.assertEqual(entry.expiry_date, getdate(expiry_date))
		self.assertEqual(entry.discretionary_reason, "Migration")
		self.assertEqual(get_balance(), 1200)

		adjustment.cancel()
		entries = get_entries(adjustment)
		self.assertEqual(sorted(d.loyalty_points for d in entries), [-1200, 1200])
		self.assertTrue(all(d.is_cancelled for d in entries))
		self.assertEqual(get_balance(), 0)

	def test_row_without_a_reason_is_refused(self):
		for reason in ("", "  "):
			self.assertRaisesRegex(
				frappe.ValidationError,
				"enter a Reason",
				make_adjustment,
				points=[{"loyalty_points": 10, "reason": reason}],
			)

	def test_blank_expiry_date_takes_the_duration_of_the_program(self):
		adjustment = make_adjustment(points=[{"loyalty_points": 10, "reason": "Goodwill"}])

		entry = get_entries(adjustment)[0]
		self.assertEqual(entry.entry_type, "Adjustment")
		self.assertEqual(entry.expiry_date, getdate(add_days(today(), 365)))

	def test_customer_without_a_program_is_enrolled(self):
		frappe.db.set_value("Customer", CUSTOMER, "loyalty_program", None)
		make_adjustment(points=[{"loyalty_points": 10, "reason": "Goodwill"}])
		self.assertEqual(frappe.db.get_value("Customer", CUSTOMER, "loyalty_program"), PROGRAM)

	def test_cancel_is_refused_after_the_points_are_redeemed(self):
		adjustment = make_adjustment(is_opening=1, points=[{"loyalty_points": 100, "reason": "Migration"}])
		invoice = redeem_points(40)

		self.assertRaisesRegex(frappe.ValidationError, invoice.name, adjustment.cancel)

	def test_points_are_removed_from_the_earliest_expiry_first(self):
		later = make_lot(50, add_days(today(), 200))
		earlier = make_lot(15, add_days(today(), 100))

		removal = make_adjustment(points=[{"loyalty_points": -20, "reason": "Duplicate import"}])

		self.assertEqual(
			[(d.redeem_against, d.loyalty_points, d.entry_type) for d in get_entries(removal)],
			[(earlier, -15, "Adjustment"), (later, -5, "Adjustment")],
		)
		self.assertEqual(get_balance(), 45)

		removal.cancel()
		self.assertEqual(get_balance(), 65)

	def test_removing_more_than_available_is_refused(self):
		make_lot(30, add_days(today(), 100))

		self.assertRaisesRegex(
			frappe.ValidationError,
			"Only 30 points are available",
			make_adjustment,
			points=[{"loyalty_points": -50, "reason": "Fraud"}],
		)

	def test_opening_points_cannot_be_negative(self):
		self.assertRaisesRegex(
			frappe.ValidationError,
			"cannot be negative",
			make_adjustment,
			is_opening=1,
			points=[{"loyalty_points": -5, "reason": "Migration"}],
		)

	def test_accounts_manager_can_submit_and_cancel(self):
		for permission in ("create", "submit", "cancel"):
			roles = frappe.permissions.get_doctype_roles("Loyalty Point Adjustment", permission)
			self.assertEqual(roles, ["Accounts Manager"])


def make_adjustment_program():
	if not frappe.db.exists("Loyalty Program", PROGRAM):
		make_loyalty_program(
			loyalty_program_name=PROGRAM,
			from_date=add_days(today(), -500),
			expiry_duration=365,
			collection_rules=[{"tier_name": "Bronze", "collection_factor": 100, "min_spent": 0}],
		).insert()


def make_adjustment(do_not_submit=False, **values):
	adjustment = frappe.get_doc(
		{
			"doctype": "Loyalty Point Adjustment",
			"company": "_Test Company",
			"customer": CUSTOMER,
			"loyalty_program": PROGRAM,
			"posting_date": today(),
			**values,
		}
	).insert()
	if not do_not_submit:
		adjustment.submit()
	return adjustment


def make_lot(points, expiry_date, **values):
	adjustment = make_adjustment(
		points=[{"loyalty_points": points, "expiry_date": expiry_date, "reason": "Goodwill"}], **values
	)
	return get_entries(adjustment)[0].name


def get_entries(voucher):
	return frappe.get_all(
		"Loyalty Point Entry",
		filters={"voucher_type": voucher.doctype, "voucher_no": voucher.name},
		fields=["*"],
		order_by="creation asc",
	)


def get_balance(date=None, customer=CUSTOMER):
	return get_loyalty_details(customer, PROGRAM, date, "_Test Company")["loyalty_points"] or 0


def redeem_points(points, **values):
	invoice = create_sales_invoice(customer=CUSTOMER, qty=1, rate=1000, do_not_save=True, **values)
	invoice.redeem_loyalty_points = 1
	invoice.loyalty_points = points
	return invoice.insert().submit()
