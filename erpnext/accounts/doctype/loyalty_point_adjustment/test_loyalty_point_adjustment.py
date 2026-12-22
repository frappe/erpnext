# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and Contributors
# See license.txt

from unittest.mock import patch

import frappe
from frappe.utils import add_days, getdate, today

from erpnext.accounts.doctype.loyalty_point_entry.loyalty_point_entry import (
	make_expiry_entries,
	make_expiry_entry,
)
from erpnext.accounts.doctype.loyalty_program.loyalty_program import get_loyalty_details
from erpnext.accounts.doctype.loyalty_program.test_loyalty_program import make_loyalty_program
from erpnext.accounts.doctype.sales_invoice.mapper import make_sales_return
from erpnext.accounts.doctype.sales_invoice.test_sales_invoice import create_sales_invoice
from erpnext.selling.doctype.sales_order.test_sales_order import make_sales_order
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
		self.assertEqual(
			frappe.db.get_value("Customer", CUSTOMER, ["loyalty_program", "loyalty_program_tier"]),
			(PROGRAM, "Bronze"),
		)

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

	def test_points_held_by_a_web_order_cannot_be_removed(self):
		make_lot(50, add_days(today(), 100))
		so = make_sales_order(customer=CUSTOMER, qty=1, rate=1000)
		so.db_set({"order_type": "Shopping Cart", "loyalty_points": 30})

		self.assertRaisesRegex(
			frappe.ValidationError,
			"Only 20 points are available",
			make_adjustment,
			points=[{"loyalty_points": -50, "reason": "Fraud"}],
		)

	def test_points_can_leave_but_not_enter_a_program_the_customer_has_left(self):
		make_lot(50, add_days(today(), 100))
		frappe.db.set_value("Customer", CUSTOMER, "loyalty_program", "Test Single Loyalty")

		self.assertRaisesRegex(
			frappe.ValidationError,
			"Points can be added only to",
			make_adjustment,
			points=[{"loyalty_points": 10, "reason": "Goodwill"}],
		)
		make_adjustment(points=[{"loyalty_points": -50, "reason": "Moved"}])
		self.assertEqual(get_balance(), 0)

	def test_row_against_the_invoice_of_another_customer_is_refused(self):
		invoice = create_sales_invoice(customer="_Test Customer")

		self.assertRaisesRegex(
			frappe.ValidationError,
			"is not an invoice of Customer",
			make_adjustment,
			points=[
				{
					"loyalty_points": 10,
					"reason": "Correction",
					"against_voucher_type": "Sales Invoice",
					"against_voucher": invoice.name,
				}
			],
		)

	def test_opening_points_cannot_be_negative(self):
		self.assertRaisesRegex(
			frappe.ValidationError,
			"cannot be negative",
			make_adjustment,
			is_opening=1,
			points=[{"loyalty_points": -5, "reason": "Migration"}],
		)

	def test_expiry_job_writes_one_row_for_the_unused_points(self):
		lot = make_lot(99, add_days(today(), -1), posting_date=add_days(today(), -10))
		redeem_points(20, posting_date=add_days(today(), -5), set_posting_time=1)
		used_lot = make_lot(10, add_days(today(), -2), posting_date=add_days(today(), -10))
		make_adjustment(
			posting_date=add_days(today(), -5), points=[{"loyalty_points": -10, "reason": "Mistake"}]
		)
		balance = get_balance()

		run_expiry_job()
		run_expiry_job()

		self.assertEqual(get_expiry_points(lot), [-79])
		self.assertEqual(get_expiry_points(used_lot), [])
		self.assertEqual(get_balance(), balance)

	def test_expired_points_cannot_be_redeemed_before_the_job_runs(self):
		make_lot(99, add_days(today(), -1), posting_date=add_days(today(), -10))

		self.assertRaisesRegex(frappe.ValidationError, "enough Loyalty Points", redeem_points, 1)

	def test_cancel_after_expiry_removes_the_expiry_row(self):
		adjustment = make_adjustment(
			posting_date=add_days(today(), -10),
			points=[{"loyalty_points": 50, "expiry_date": add_days(today(), -1), "reason": "Goodwill"}],
		)
		lot = get_entries(adjustment)[0].name
		run_expiry_job()

		adjustment.cancel()

		self.assertEqual(get_expiry_points(lot), [])

	def test_return_after_expiry_takes_back_the_expired_points(self):
		later_lot = make_lot(30, add_days(today(), 100))
		invoice = create_sales_invoice(
			customer=CUSTOMER, qty=10, rate=100, posting_date=add_days(today(), -400), set_posting_time=1
		)
		lot = get_entries(invoice)[0].name
		run_expiry_job()
		self.assertEqual(get_expiry_points(lot), [-10])

		credit_note = make_sales_return(invoice.name)
		credit_note.items[0].qty = -5
		credit_note.insert().submit()

		self.assertEqual(
			[(d.redeem_against, d.loyalty_points) for d in get_entries(credit_note)], [(lot, -5)]
		)
		self.assertEqual(get_balance(), 30)
		run_expiry_job()
		self.assertEqual(get_expiry_points(lot), [-5])

		credit_note.cancel()
		run_expiry_job()
		self.assertEqual(get_expiry_points(lot), [-10])
		self.assertFalse(frappe.db.exists("Loyalty Point Entry", {"redeem_against": later_lot}))

		invoice.reload()
		invoice.cancel()
		self.assertEqual(get_expiry_points(lot), [])

	def test_a_lot_that_fails_does_not_stop_the_expiry_job(self):
		broken = make_lot(10, add_days(today(), -2), posting_date=add_days(today(), -10))
		lot = make_lot(20, add_days(today(), -1), posting_date=add_days(today(), -10))

		def expire(row):
			if row.name == broken:
				raise frappe.ValidationError("Cannot expire this lot")
			make_expiry_entry(row)

		with patch(f"{make_expiry_entries.__module__}.make_expiry_entry", side_effect=expire):
			commit, rollback = run_expiry_job()

		self.assertEqual(get_expiry_points(broken), [])
		self.assertEqual(get_expiry_points(lot), [-20])
		self.assertEqual((commit.call_count, rollback.call_count), (2, 1))
		self.assertTrue(
			frappe.get_all(
				"Error Log", filters={"reference_doctype": "Loyalty Point Entry", "reference_name": broken}
			)
		)

	def test_cancel_of_an_invoice_whose_points_expired(self):
		invoice = make_old_sale()
		run_expiry_job()
		self.assertEqual(get_expiry_points(get_entries(invoice)[0].name), [-10])

		invoice.cancel()

		entries = get_entries(invoice)
		self.assertTrue(all(d.is_cancelled for d in entries))
		self.assertEqual(
			sorted((d.entry_type, d.loyalty_points) for d in entries),
			[("Earn", -10), ("Earn", 10), ("Expiry", -10), ("Expiry", 10)],
		)
		self.assertEqual(get_balance(), 0)
		self.assertEqual(get_balance(add_days(today(), -400)), 0)

	def test_cancel_of_a_redemption_from_an_expired_lot(self):
		lot = make_lot(100, add_days(today(), -1), posting_date=add_days(today(), -10))
		redemption = redeem_points(30, posting_date=add_days(today(), -5), set_posting_time=1)
		run_expiry_job()
		self.assertEqual(get_expiry_points(lot), [-70])

		redemption.cancel()
		self.assertEqual(get_expiry_points(lot), [])

		run_expiry_job()
		self.assertEqual(get_expiry_points(lot), [-100])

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


def run_expiry_job():
	# the job commits each lot, which would keep the test records on the site
	with patch.object(frappe.db, "commit") as commit, patch.object(frappe.db, "rollback") as rollback:
		make_expiry_entries()

	return commit, rollback


def make_old_sale():
	return create_sales_invoice(
		customer=CUSTOMER, qty=10, rate=100, posting_date=add_days(today(), -400), set_posting_time=1
	)


def get_expiry_points(lot):
	return frappe.get_all(
		"Loyalty Point Entry",
		filters={"redeem_against": lot, "entry_type": "Expiry", "is_cancelled": 0},
		pluck="loyalty_points",
	)


def get_balance(date=None, customer=CUSTOMER):
	return get_loyalty_details(customer, PROGRAM, date, "_Test Company")["loyalty_points"] or 0


def redeem_points(points, **values):
	invoice = create_sales_invoice(customer=CUSTOMER, qty=1, rate=1000, do_not_save=True, **values)
	invoice.redeem_loyalty_points = 1
	invoice.loyalty_points = points
	return invoice.insert().submit()
