# Copyright (c) 2018, Frappe Technologies Pvt. Ltd. and Contributors
# See license.txt

import frappe
from frappe.query_builder.functions import Sum
from frappe.utils import add_days, getdate, today

from erpnext.accounts.doctype.budget.test_budget import disable_snapshot_isolation
from erpnext.accounts.doctype.loyalty_point_entry.loyalty_point_entry import make_entry
from erpnext.accounts.doctype.loyalty_program.loyalty_program import (
	get_loyalty_details,
	validate_loyalty_points,
)
from erpnext.accounts.doctype.loyalty_program.test_loyalty_program import make_loyalty_program
from erpnext.accounts.doctype.sales_invoice.mapper import make_sales_return
from erpnext.accounts.doctype.sales_invoice.test_sales_invoice import create_sales_invoice
from erpnext.patches.v16_0.align_loyalty_point_entry_with_ledgers import (
	execute as align_loyalty_point_entry_with_ledgers,
)
from erpnext.patches.v16_0.align_loyalty_point_entry_with_ledgers import (
	label_entries,
	set_company_in_programs,
	submit_entries,
)
from erpnext.selling.doctype.sales_order.mapper import make_delivery_note, make_sales_invoice
from erpnext.selling.doctype.sales_order.test_sales_order import make_sales_order
from erpnext.stock.doctype.delivery_note.mapper import make_sales_invoice as make_invoice_from_delivery_note
from erpnext.tests.utils import ERPNextTestSuite, change_settings


class TestLoyaltyPointEntry(ERPNextTestSuite):
	def setUp(self):
		# Create test records
		self.loyalty_program_name = "Test Single Loyalty"
		self.customer_name = "Test Loyalty Customer"
		customer = frappe.get_doc("Customer", self.customer_name)
		customer.loyalty_program = self.loyalty_program_name
		customer.save()

	def create_test_invoice(self, redeem=None):
		if redeem:
			si = create_sales_invoice(customer=self.customer_name, qty=1, rate=100, do_not_save=True)
			si.redeem_loyalty_points = True
			si.loyalty_points = redeem
			return si.insert().submit()
		else:
			si = create_sales_invoice(customer=self.customer_name, qty=10, rate=1000, do_not_save=True)
			return si.insert().submit()

	def test_add_loyalty_points(self):
		self.create_test_invoice()
		doc = frappe.get_last_doc("Loyalty Point Entry")
		self.assertEqual(doc.loyalty_points, 10)

	def test_add_loyalty_points_with_discretionary_reason(self):
		doc = frappe.get_doc(
			{
				"doctype": "Loyalty Point Entry",
				"loyalty_program": "Test Single Loyalty",
				"loyalty_program_tier": "Bronce",
				"customer": self.customer_name,
				"voucher_type": "Sales Invoice",
				"loyalty_points": 75,
				"expiry_date": today(),
				"posting_date": today(),
				"company": "_Test Company",
				"discretionary_reason": "Customer Appreciation",
			}
		)
		doc.insert(ignore_permissions=True)
		self.assertEqual(doc.loyalty_points, 75)
		self.assertEqual(doc.discretionary_reason, "Customer Appreciation")

		# Verify the entry in the database
		entry = frappe.get_doc("Loyalty Point Entry", doc.name)
		self.assertEqual(entry.loyalty_points, 75)
		self.assertEqual(entry.discretionary_reason, "Customer Appreciation")

	def test_redeem_loyalty_points(self):
		self.create_test_invoice()
		self.create_test_invoice(redeem=7)
		doc = frappe.get_last_doc("Loyalty Point Entry")
		self.assertEqual(doc.loyalty_points, -7)

		# Check balance
		lpe = frappe.qb.DocType("Loyalty Point Entry")
		balance = (
			frappe.qb.from_(lpe).select(Sum(lpe.loyalty_points)).where(lpe.customer == self.customer_name)
		).run()[0][0]

		self.assertEqual(balance, 3)  # 10 added, 7 redeemed

	def test_earn_and_redeem_rows_are_typed(self):
		earn_invoice = self.create_test_invoice()
		redeem_invoice = self.create_test_invoice(redeem=7)

		earn = frappe.get_doc("Loyalty Point Entry", {"voucher_no": earn_invoice.name})
		self.assertEqual(earn.entry_type, "Earn")
		self.assertEqual(earn.docstatus, 1)
		self.assertEqual(earn.earn_rate, 1000)
		self.assertEqual(earn.amount, 10)

		redeem = frappe.get_doc(
			"Loyalty Point Entry", {"voucher_no": redeem_invoice.name, "entry_type": "Redeem"}
		)
		self.assertEqual(redeem.redeem_against, earn.name)
		self.assertEqual(redeem.loyalty_points, -7)
		self.assertEqual(redeem.amount, -7)
		self.assertEqual(redeem.purchase_amount, 0)

	def test_redemption_is_not_tier_spend(self):
		self.create_test_invoice()
		self.create_test_invoice(redeem=7)

		details = get_loyalty_details(self.customer_name, self.loyalty_program_name, company="_Test Company")

		# 10,000 earned on the first invoice and 100 - 7 on the second; the redemption adds nothing
		self.assertEqual(details.total_spent, 10093)

	def test_cancelled_rows_are_not_counted(self):
		self.create_test_invoice()
		cancelled = self.create_test_invoice()
		frappe.db.set_value("Loyalty Point Entry", {"voucher_no": cancelled.name}, "is_cancelled", 1)

		details = get_loyalty_details(self.customer_name, self.loyalty_program_name, company="_Test Company")

		self.assertEqual(details.loyalty_points, 10)
		self.assertEqual(details.total_spent, 10000)

	def test_patch_labels_rows_without_changing_balance(self):
		self.create_test_invoice()
		redeem_invoice = self.create_test_invoice(redeem=7)
		adjustment = frappe.get_doc(
			{
				"doctype": "Loyalty Point Entry",
				"loyalty_program": self.loyalty_program_name,
				"customer": self.customer_name,
				"loyalty_points": 5,
				"expiry_date": today(),
				"posting_date": today(),
				"company": "_Test Company",
				"discretionary_reason": "Opening balance",
			}
		).insert(ignore_permissions=True)

		# rows written before the patch have no type, and redemptions carry the invoice total
		lpe = frappe.qb.DocType("Loyalty Point Entry")
		frappe.qb.update(lpe).set(lpe.entry_type, "").where(lpe.customer == self.customer_name).run()
		frappe.db.set_value(
			"Loyalty Point Entry",
			{"voucher_no": redeem_invoice.name, "redeem_against": ["is", "set"]},
			"purchase_amount",
			100,
		)
		balance_before = self.get_balance()

		frappe.qb.update(lpe).set(lpe.docstatus, 0).where(lpe.customer == self.customer_name).run()

		label_entries()
		submit_entries()

		self.assertEqual(self.get_balance(), balance_before)
		self.assertFalse(
			frappe.db.exists("Loyalty Point Entry", {"customer": self.customer_name, "docstatus": 0})
		)
		self.assertEqual(
			frappe.db.get_value("Loyalty Point Entry", adjustment.name, "entry_type"), "Adjustment"
		)
		self.assertEqual(
			frappe.get_all(
				"Loyalty Point Entry",
				filters={"voucher_no": redeem_invoice.name},
				fields=["entry_type", "purchase_amount"],
				order_by="entry_type",
			),
			[{"entry_type": "Earn", "purchase_amount": 93}, {"entry_type": "Redeem", "purchase_amount": 0}],
		)

	def test_patch_can_run_again_after_new_rows_are_added(self):
		invoice = self.create_test_invoice()
		vouchers = {"voucher_type": "Sales Invoice", "voucher_no": invoice.name}

		align_loyalty_point_entry_with_ledgers()

		self.assertTrue(frappe.db.exists("Loyalty Point Entry", vouchers))

	def test_patch_sets_the_company_of_a_program_from_its_rows(self):
		self.create_test_invoice()
		frappe.db.set_value("Loyalty Program", self.loyalty_program_name, "company", None)

		set_company_in_programs()

		self.assertEqual(
			frappe.db.get_value("Loyalty Program", self.loyalty_program_name, "company"), "_Test Company"
		)

	def test_cancel_keeps_rows_and_adds_reverse_rows(self):
		self.create_test_invoice()
		redeem_invoice = self.create_test_invoice(redeem=7)
		rows = frappe.get_all(
			"Loyalty Point Entry", filters={"voucher_no": redeem_invoice.name}, pluck="name"
		)

		redeem_invoice.cancel()

		entries = frappe.get_all(
			"Loyalty Point Entry",
			filters={"voucher_no": redeem_invoice.name},
			fields=["name", "entry_type", "loyalty_points", "is_cancelled", "docstatus", "remarks"],
		)
		originals = [entry for entry in entries if entry.name in rows]
		mirrors = [entry for entry in entries if entry.name not in rows]

		# as in GL Entry: both sets are flagged, and each mirror keeps the type of the row it cancels
		self.assertTrue(all(entry.is_cancelled and entry.docstatus == 1 for entry in entries))
		self.assertEqual(
			sorted((entry.entry_type, -entry.loyalty_points) for entry in originals),
			sorted((entry.entry_type, entry.loyalty_points) for entry in mirrors),
		)
		self.assertTrue(
			all(entry.remarks == f"On cancellation of {redeem_invoice.name}" for entry in mirrors)
		)

		self.assertEqual(
			frappe.get_all(
				"Loyalty Point Entry",
				filters={"voucher_no": redeem_invoice.name},
				fields=[{"SUM": "loyalty_points", "as": "points"}],
			)[0].points,
			0,
		)
		self.assertEqual(self.get_balance(), 10)

	def test_cancel_invoice_paid_with_points_restores_them(self):
		self.create_test_invoice()
		# 100 - 7 earns 0 points, so the invoice has only a redemption to undo
		redeem_invoice = self.create_test_invoice(redeem=7)

		redeem_invoice.cancel()

		details = get_loyalty_details(self.customer_name, self.loyalty_program_name, company="_Test Company")
		self.assertEqual(details.loyalty_points, 10)

	def test_cancel_of_redeemed_earning_is_refused(self):
		earn_invoice = self.create_test_invoice()
		self.create_test_invoice(redeem=7)

		self.assertRaisesRegex(frappe.ValidationError, "has been redeemed", earn_invoice.cancel)

	def get_balance(self):
		lpe = frappe.qb.DocType("Loyalty Point Entry")
		return (
			frappe.qb.from_(lpe).select(Sum(lpe.loyalty_points)).where(lpe.customer == self.customer_name)
		).run()[0][0]


class TestConcurrentRedemption(ERPNextTestSuite):
	def test_second_redemption_sees_the_first(self):
		# committed, so a second connection can see the lot
		lot = make_entry(get_earn_row("Test Loyalty Customer", "Test Single Loyalty", 50))
		self.addCleanup(delete_points_rows, lot.name)
		frappe.db.commit()  # nosemgrep
		invoice = frappe.new_doc("Sales Invoice")
		invoice.update(
			{
				"company": "_Test Company",
				"customer": "Test Loyalty Customer",
				"loyalty_program": "Test Single Loyalty",
				"posting_date": today(),
				"grand_total": 1000,
				"rounded_total": 1000,
			}
		)

		primary_connection = frappe.local.db
		frappe.connect()
		secondary_connection = frappe.local.db
		try:
			disable_snapshot_isolation()
			frappe.get_all("Loyalty Point Entry", {"name": lot.name})  # starts the snapshot

			frappe.local.db = primary_connection
			redemption = get_earn_row("Test Loyalty Customer", "Test Single Loyalty", -50)
			make_entry({**redemption, "entry_type": "Redeem", "redeem_against": lot.name})
			frappe.db.commit()  # nosemgrep

			frappe.local.db = secondary_connection
			self.assertRaisesRegex(
				frappe.ValidationError, "enough Loyalty Points", validate_loyalty_points, invoice, 50
			)
		finally:
			secondary_connection.rollback()
			secondary_connection.close()
			frappe.local.db = primary_connection


class TestLoyaltyRedemptionAndReturns(ERPNextTestSuite):
	# the numbers of frappe/erpnext#68503: 1 point per 100 spent, 1 point is worth 1.00
	program = "_Test Redemption Rewards"
	customer = "_Test Redemption Customer"

	def setUp(self):
		make_loyalty_program(
			loyalty_program_name=self.program,
			from_date=add_days(today(), -90),
			expiry_duration=365,
			collection_rules=[{"tier_name": "Base", "collection_factor": 100, "min_spent": 0}],
		).insert()
		frappe.get_doc(
			{
				"doctype": "Customer",
				"customer_name": self.customer,
				"customer_group": "_Test Customer Group",
				"territory": "_Test Territory",
				"loyalty_program": self.program,
			}
		).insert()

	def test_redemption_takes_only_the_points_left_in_a_lot(self):
		lot_a = self.add_points(10, expiry_date=add_days(today(), 5))
		lot_b = self.add_points(10, expiry_date=add_days(today(), 30))

		self.make_invoice(qty=1, rate=50, redeem=6)
		self.make_invoice(qty=1, rate=50, redeem=6)

		self.assertEqual(self.get_points_taken_from(lot_a), 10)
		self.assertEqual(self.get_points_taken_from(lot_b), 2)
		self.assertEqual(self.get_points(on=add_days(today(), 6)), 8)

	def test_redemption_matches_lots_by_voucher_type_and_name(self):
		lot = self.add_points(50, voucher_type="POS Invoice")
		si = self.make_invoice(qty=1, redeem=50, do_not_submit=True)
		# a POS Invoice with the same name, as custom naming can give
		frappe.db.set_value("Loyalty Point Entry", lot, "voucher_no", si.name)

		si.submit()
		self.assertEqual(self.get_points_taken_from(lot), 50)

		si.cancel()
		self.assertEqual(frappe.db.get_value("Loyalty Point Entry", lot, "is_cancelled"), 0)

	def test_redemption_is_refused_when_the_points_cannot_be_taken(self):
		self.add_points(10, posting_date=add_days(today(), -40))
		# paid fully with the points, so it earns none of its own
		self.make_invoice(qty=1, rate=10, redeem=10)

		# dated before the invoice that has already spent the points
		self.assertRaisesRegex(
			frappe.ValidationError,
			"enough Loyalty Points",
			self.make_invoice,
			qty=1,
			redeem=5,
			posting_date=add_days(today(), -30),
		)

	def test_backdated_redemption_uses_only_lots_of_that_date(self):
		lot_x = self.add_points(50, posting_date=add_days(today(), -40))
		# earned after the invoice date, and expires first
		lot_y = self.add_points(50, posting_date=add_days(today(), -20), expiry_date=add_days(today(), 10))

		self.make_invoice(qty=1, rate=30, redeem=30, posting_date=add_days(today(), -30))

		self.assertEqual(self.get_points_taken_from(lot_x), 30)
		self.assertEqual(self.get_points_taken_from(lot_y), 0)
		self.assertEqual(self.get_points(on=add_days(today(), 11)), 20)

	def test_backdated_redemption_cannot_use_points_spent_later(self):
		self.add_points(10, posting_date=add_days(today(), -40))
		self.make_invoice(qty=1, rate=10, redeem=10)

		self.assertRaisesRegex(
			frappe.ValidationError,
			"enough Loyalty Points",
			self.make_invoice,
			qty=1,
			redeem=5,
			posting_date=add_days(today(), -30),
			do_not_submit=True,
		)

	def test_points_held_by_a_web_order_cannot_be_redeemed(self):
		self.add_points(50)
		so = make_sales_order(customer=self.customer, qty=1, rate=1000)
		so.db_set({"order_type": "Shopping Cart", "loyalty_points": 30})

		self.assertRaisesRegex(
			frappe.ValidationError,
			"Only 20 Loyalty Points",
			self.make_invoice,
			qty=1,
			redeem=50,
			do_not_submit=True,
		)
		self.make_invoice(qty=1, redeem=20)

	def test_credit_note_refunds_only_the_money_paid(self):
		invoice = self.make_redeeming_invoice()

		credit_note = self.make_return(invoice)

		self.assertEqual((credit_note.loyalty_points, credit_note.loyalty_amount), (-50, -50))
		# 10,000 sold, 9,950 payable and 9,950 credited back
		self.assertEqual(frappe.db.get_value("Sales Invoice", invoice.name, "outstanding_amount"), 9950)
		self.assertEqual(frappe.db.get_value("Sales Invoice", credit_note.name, "outstanding_amount"), -9950)
		credited = frappe.get_all(
			"Payment Ledger Entry",
			{"against_voucher_no": credit_note.name, "delinked": 0},
			pluck="amount",
		)
		self.assertEqual(sum(credited), -9950)
		self.assertEqual(self.get_points(), 50)

	def test_return_of_an_invoice_without_points_on_it_refunds_only_the_money(self):
		invoice = self.make_redeeming_invoice()
		frappe.db.set_value("Sales Invoice", invoice.name, "loyalty_points", 0)

		credit_note = self.make_return(invoice)

		self.assertEqual((credit_note.loyalty_points, credit_note.loyalty_amount), (-50, -50))
		self.assertEqual(credit_note.outstanding_amount, -9950)

	def test_return_reverses_the_loyalty_expense(self):
		invoice = self.make_redeeming_invoice()
		credit_note = self.make_return(invoice)
		# the same 50 points are spent again
		second_invoice = self.make_invoice(qty=1, rate=1000, redeem=50)

		entries = frappe.get_all(
			"GL Entry",
			{
				"account": "Loyalty - _TC",
				"voucher_no": ("in", [invoice.name, credit_note.name, second_invoice.name]),
				"is_cancelled": 0,
			},
			["debit", "credit"],
		)
		self.assertEqual(sum(entry.debit - entry.credit for entry in entries), 50)

	def test_partial_returns_reverse_their_share_of_the_points(self):
		invoice = self.make_redeeming_invoice()
		original_rows = self.get_rows(invoice)

		first_return = self.make_return(invoice, qty=1)

		# takes back 10 of the 99 earned, gives back 5 of the 50 redeemed and refunds 995
		self.assertEqual((first_return.loyalty_points, first_return.outstanding_amount), (-5, -995))
		self.assertEqual(self.get_rows(first_return), [("Earn Reversal", -10), ("Redeem Reversal", 5)])
		self.assertEqual(self.get_rows(invoice), original_rows)
		self.assertEqual(self.get_points(), 94)

		second_return = self.make_return(invoice, qty=9)
		self.assertEqual(self.get_rows(second_return), [("Earn Reversal", -89), ("Redeem Reversal", 45)])
		self.assertEqual(self.get_points(), 50)

	def test_cancelled_return_restores_the_balance(self):
		invoice = self.make_redeeming_invoice()
		rows = self.get_rows(invoice)

		self.make_return(invoice).cancel()

		self.assertEqual(self.get_rows(invoice), rows)
		self.assertEqual(self.get_points(), 99)

	def test_return_cannot_be_cancelled_after_its_points_are_spent_again(self):
		invoice = self.make_redeeming_invoice()
		credit_note = self.make_return(invoice)
		self.make_invoice(qty=1, rate=50, redeem=50)

		self.assertRaisesRegex(frappe.ValidationError, "gave back", credit_note.cancel)

	def test_return_after_the_points_were_spent_takes_them_from_other_lots(self):
		invoice = self.make_invoice_expiring_soon(qty=5)
		self.make_invoice(qty=10, redeem=50)  # spends them and earns 99

		self.make_return(invoice, qty=1)

		self.assertEqual(self.get_points(), 89)
		self.assertEqual(self.get_points(on=add_days(today(), 6)), 89)

	def test_return_with_no_points_left_leaves_a_negative_balance(self):
		invoice = self.make_invoice_expiring_soon(qty=5)
		self.make_invoice(qty=1, rate=50, redeem=50)

		self.make_return(invoice, qty=1)

		self.assertEqual(self.get_points(), -10)
		self.assertEqual(self.get_points(on=add_days(today(), 6)), -10)

	def make_invoice_expiring_soon(self, qty):
		invoice = self.make_invoice(qty=qty)
		frappe.db.set_value(
			"Loyalty Point Entry", {"voucher_no": invoice.name}, "expiry_date", add_days(today(), 5)
		)
		return invoice

	def test_return_creates_no_points_for_an_invoice_that_earns_none(self):
		invoice = self.make_invoice(qty=10, do_not_submit=True)
		invoice.dont_create_loyalty_points = 1
		invoice.submit()

		credit_note = self.make_return(invoice, qty=1)

		self.assertEqual(self.get_rows(invoice) + self.get_rows(credit_note), [])
		self.assertFalse(self.get_points())

	def test_return_keeps_the_earn_rate_of_the_sale(self):
		invoice = self.make_invoice(qty=10)  # earns 100 points
		program = frappe.get_doc("Loyalty Program", self.program)
		program.collection_rules[0].collection_factor = 50
		program.save()

		self.make_return(invoice, qty=1)

		self.assertEqual(self.get_points(), 90)

	def test_return_reverses_points_after_the_customer_left_the_program(self):
		invoice = self.make_redeeming_invoice()
		frappe.db.set_value("Customer", self.customer, "loyalty_program", None)

		credit_note = self.make_return(invoice, qty=1)

		self.assertEqual((credit_note.loyalty_program, credit_note.loyalty_points), (self.program, -5))
		self.assertEqual(self.get_points(), 94)

		credit_note.cancel()
		self.assertEqual(self.get_points(), 99)

	def test_return_keeps_the_tier_of_a_customer_who_left_the_program(self):
		invoice = self.make_redeeming_invoice()
		frappe.db.set_value(
			"Customer", self.customer, {"loyalty_program": None, "loyalty_program_tier": None}
		)

		self.make_return(invoice, qty=1)

		self.assertFalse(frappe.db.get_value("Customer", self.customer, "loyalty_program_tier"))

	def test_debt_is_settled_by_the_next_points_and_does_not_come_back(self):
		invoice = self.make_invoice_expiring_soon(qty=1)
		self.make_invoice(qty=1, rate=50, redeem=10)
		self.make_return(invoice)
		self.assertEqual(self.get_points(), -10)

		self.make_invoice(qty=1)

		self.assertEqual(self.get_points(), 0)
		self.assertEqual(self.get_points(on=add_days(today(), 400)), 0)

	def test_invoice_can_be_cancelled_after_a_return_of_another_invoice_took_its_points(self):
		first_invoice = self.make_invoice(qty=1)
		self.make_invoice(qty=1, rate=50, redeem=10)
		other_invoice = self.make_invoice(qty=1)
		self.make_return(first_invoice)
		self.assertEqual(self.get_points(), 0)

		other_invoice.cancel()

		# the 10 returned points are owed again
		self.assertEqual(self.get_points(), -10)

	def test_points_restored_to_an_expired_lot_can_be_redeemed(self):
		self.add_points(50, posting_date=add_days(today(), -30), expiry_date=add_days(today(), -5))
		invoice = self.make_invoice(qty=1, redeem=50, posting_date=add_days(today(), -10), set_posting_time=1)

		credit_note = self.make_return(invoice)

		self.assertEqual(credit_note.outstanding_amount, -950)
		self.assertEqual(self.get_points(), 50)
		restored = frappe.db.get_value(
			"Loyalty Point Entry",
			{"voucher_no": credit_note.name, "entry_type": "Redeem Reversal"},
			["redeem_against", "expiry_date"],
			as_dict=True,
		)
		self.assertFalse(restored.redeem_against)
		self.assertEqual(restored.expiry_date, getdate(add_days(today(), 365)))

	def test_opening_invoice_earns_no_points(self):
		invoice = self.make_invoice(qty=1, do_not_submit=True)
		invoice.is_opening = "Yes"
		invoice.items[0].income_account = "Temporary Opening - _TC"
		invoice.save().submit()

		self.assertEqual(self.get_rows(invoice), [])

	@change_settings("Accounts Settings", allow_multi_currency_invoices_against_single_party_account=1)
	def test_invoice_in_foreign_currency_uses_points_in_company_currency(self):
		self.add_points(100)
		invoice = self.make_invoice(
			qty=1, rate=100, currency="USD", conversion_rate=80, redeem=80, do_not_submit=True
		)
		# 100 USD is 8,000, and 80 points pay 1 USD
		self.assertEqual((invoice.loyalty_amount, invoice.outstanding_amount), (80, 7920))
		invoice.submit()

		self.assertEqual(self.get_rows(invoice), [("Earn", 79), ("Redeem", -80)])
		self.assertEqual(
			frappe.db.get_value(
				"GL Entry",
				{"voucher_no": invoice.name, "account": "Loyalty - _TC"},
				["debit", "debit_in_transaction_currency"],
			),
			(80, 1),
		)

		invoice = self.make_invoice(
			qty=1, rate=1, currency="USD", conversion_rate=80, redeem=20, do_not_submit=True
		)
		invoice.loyalty_points = 81
		self.assertRaises(frappe.ValidationError, invoice.save)

	def test_payment_schedule_leaves_out_the_part_paid_with_points(self):
		invoice = self.make_redeeming_invoice()

		self.assertEqual([row.payment_amount for row in invoice.payment_schedule], [9950])
		self.assertEqual([row.payment_amount for row in self.make_return(invoice).payment_schedule], [-9950])

	def test_partial_invoices_redeem_the_points_of_an_order_once(self):
		order = self.make_web_order(points=50, qty=2)

		first_invoice = make_sales_invoice(order.name)
		first_invoice.items[0].qty = 1
		first_invoice.insert().submit()
		self.assertEqual(first_invoice.loyalty_points, 50)

		self.assertFalse(make_sales_invoice(order.name).redeem_loyalty_points)
		# the open half of the order holds nothing any more
		self.make_invoice(qty=1, redeem=self.get_points())
		self.assertFalse(frappe.copy_doc(order, ignore_no_copy=False).loyalty_points)

	def test_one_invoice_redeems_the_points_of_all_its_orders(self):
		orders = [self.make_web_order(points=30), self.make_web_order(points=40)]

		invoice = make_sales_invoice(orders[0].name)
		invoice = make_sales_invoice(orders[1].name, target_doc=invoice)

		self.assertEqual(invoice.loyalty_points, 70)

	def test_invoice_of_a_delivered_order_redeems_its_points(self):
		order = self.make_web_order(points=50)
		delivery_note = make_delivery_note(order.name)
		delivery_note.insert().submit()

		invoice = make_invoice_from_delivery_note(delivery_note.name)

		self.assertEqual((invoice.redeem_loyalty_points, invoice.loyalty_points), (1, 50))

	def test_deleted_invoice_deletes_its_points_rows(self):
		invoice = self.make_invoice(qty=1)
		invoice.cancel()

		with change_settings("Accounts Settings", delete_linked_ledger_entries=1):
			frappe.delete_doc("Sales Invoice", invoice.name)

		self.assertFalse(frappe.db.exists("Loyalty Point Entry", {"voucher_no": invoice.name}))

	def make_web_order(self, points, qty=1):
		self.add_points(points)
		order = make_sales_order(customer=self.customer, qty=qty, rate=1000)
		order.db_set({"order_type": "Shopping Cart", "loyalty_points": points, "loyalty_amount": points})
		return order

	def get_rows(self, invoice):
		return sorted(
			(row.entry_type, row.loyalty_points)
			for row in frappe.get_all(
				"Loyalty Point Entry",
				{"voucher_type": invoice.doctype, "voucher_no": invoice.name, "is_cancelled": 0},
				["entry_type", "loyalty_points"],
			)
		)

	def make_redeeming_invoice(self):
		# frappe/erpnext#68503: INV-0 left 50 points, and INV-1 redeems them and earns 99
		self.add_points(50)
		return self.make_invoice(qty=10, rate=1000, redeem=50)

	def make_return(self, invoice, qty=None):
		credit_note = make_sales_return(invoice.name)
		if qty:
			credit_note.items[0].qty = -qty
		credit_note.insert()
		credit_note.submit()
		return credit_note

	def add_points(self, points, posting_date=None, expiry_date=None, voucher_type="Sales Invoice"):
		row = get_earn_row(self.customer, self.program, points)
		row["voucher_type"] = voucher_type
		row["posting_date"] = posting_date or row["posting_date"]
		row["expiry_date"] = expiry_date or row["expiry_date"]
		return make_entry(row).name

	def make_invoice(self, qty=10, rate=1000, redeem=0, do_not_submit=False, **fields):
		si = create_sales_invoice(customer=self.customer, qty=qty, rate=rate, do_not_save=True, **fields)
		if redeem:
			si.redeem_loyalty_points = 1
			si.loyalty_points = redeem
		si.insert()
		if not do_not_submit:
			si.submit()
		return si

	def get_points(self, on=None):
		return get_loyalty_details(self.customer, self.program, on, "_Test Company").get("loyalty_points")

	def get_points_taken_from(self, lot):
		rows = frappe.get_all(
			"Loyalty Point Entry", {"redeem_against": lot, "is_cancelled": 0}, pluck="loyalty_points"
		)
		return -sum(rows)


def get_earn_row(customer, loyalty_program, points):
	return {
		"company": "_Test Company",
		"customer": customer,
		"loyalty_program": loyalty_program,
		"entry_type": "Earn",
		"loyalty_points": points,
		"posting_date": today(),
		"expiry_date": add_days(today(), 365),
	}


def delete_points_rows(lot):
	lpe = frappe.qb.DocType("Loyalty Point Entry")
	frappe.qb.from_(lpe).delete().where((lpe.name == lot) | (lpe.redeem_against == lot)).run()
	frappe.db.commit()  # nosemgrep
