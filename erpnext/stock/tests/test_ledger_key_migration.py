from contextlib import contextmanager
from unittest.mock import patch

import frappe
from frappe.utils import add_days, date_diff, flt, today

from erpnext.stock import ledger_key_migration
from erpnext.stock.doctype.stock_entry.stock_entry_utils import make_stock_entry
from erpnext.stock.ledger_key_migration import (
	LEGACY_TABLE,
	LedgerKeyMigrationError,
	convert_empty_stock_ledger_key,
	is_ledger_key_bigint,
	migrate_stock_ledger_key,
	rollback_stock_ledger_key,
	table_exists,
)
from erpnext.stock.page.valuation_rate_breakdown.valuation_rate_breakdown import get_valuation_steps
from erpnext.stock.tests.test_utils import StockTestMixin
from erpnext.tests.utils import ERPNextTestSuite

WAREHOUSE = "Stores - TCP1"
EXPECTED_LEDGER = [
	(10, 10.0, 10.0, 1000.0, 1000.0),
	(7, 5.0, 15.0, 1750.0, 750.0),
	(6, -4.0, 11.0, 1350.0, -400.0),
	(4, -3.0, 8.0, 1050.0, -300.0),
]


@contextmanager
def offline():
	with (
		patch.dict(frappe.local.conf, {"maintenance_mode": 1}),
		patch.object(ledger_key_migration, "is_scheduler_disabled", return_value=True),
	):
		yield


class TestLedgerKeyMigration(ERPNextTestSuite, StockTestMixin):
	@patch.object(ledger_key_migration, "validate_can_migrate", side_effect=AssertionError)
	@patch.object(ledger_key_migration, "validate_can_rollback", side_effect=AssertionError)
	def test_migration_needs_maintenance_mode_and_disabled_scheduler(self, *mocks):
		with patch.dict(frappe.local.conf, {"maintenance_mode": 0}):
			self.assertRaises(LedgerKeyMigrationError, migrate_stock_ledger_key)
			self.assertRaises(LedgerKeyMigrationError, rollback_stock_ledger_key)

		with (
			patch.dict(frappe.local.conf, {"maintenance_mode": 1}),
			patch.object(ledger_key_migration, "is_scheduler_disabled", return_value=False),
		):
			self.assertRaises(LedgerKeyMigrationError, migrate_stock_ledger_key)

	@patch.object(ledger_key_migration, "validate_can_migrate", side_effect=AssertionError)
	def test_migration_waits_for_repost_in_progress(self, _validate_can_migrate):
		repost = frappe.get_doc(
			{
				"doctype": "Repost Item Valuation",
				"based_on": "Item and Warehouse",
				"item_code": self.make_fifo_item(),
				"warehouse": WAREHOUSE,
				"posting_date": today(),
				"posting_time": "00:00:00",
			}
		).insert()
		repost.db_set("status", "In Progress")

		with offline():
			self.assertRaises(LedgerKeyMigrationError, migrate_stock_ledger_key)

	def test_new_site_conversion_skips_ledger_with_entries(self):
		self.post_receipt(self.make_fifo_item(), 1, 100, 1)
		key_type = frappe.db.get_column_type("Stock Ledger Entry", "name")

		convert_empty_stock_ledger_key()

		self.assertEqual(frappe.db.get_column_type("Stock Ledger Entry", "name"), key_type)

	def test_migrate_keeps_ledger_and_rollback_restores_it(self):
		if not frappe.conf.allow_ledger_key_migration_tests:
			self.skipTest("Migration commits DDL. Set allow_ledger_key_migration_tests in a scratch site")

		self.skip_unless_ledger_key_is(bigint=False)
		self.assertEqual(self.post_full_scenario(self.make_fifo_item()), EXPECTED_LEDGER)
		half_posted_item = self.make_fifo_item()
		backdated_receipt = self.post_scenario_part_one(half_posted_item)
		ledger = self.get_ledger_by_key("name")

		self.migrate()
		self.assertEqual(self.get_ledger_by_key("legacy_name"), ledger)
		self.assert_names_follow_ledger_order()

		with offline():
			rollback_stock_ledger_key()
		self.assertFalse(is_ledger_key_bigint())
		self.assertEqual(frappe.get_meta("Stock Ledger Entry").autoname, "hash")
		self.assertEqual(self.get_ledger_by_key("name"), ledger)

		self.migrate()
		self.post_scenario_part_two(half_posted_item, backdated_receipt)
		self.assertEqual(self.get_item_ledger(half_posted_item), EXPECTED_LEDGER)
		self.assert_new_entries_follow_copied_entries()
		with offline():
			self.assertRaises(LedgerKeyMigrationError, rollback_stock_ledger_key)

	def test_bigint_ledger_posts_backdated_entries_and_cancels(self):
		self.skip_unless_ledger_key_is(bigint=True)
		item = self.make_fifo_item()

		self.assertEqual(self.post_full_scenario(item), EXPECTED_LEDGER)
		self.assertTrue(
			all(
				isinstance(name, int)
				for name in frappe.get_all("Stock Ledger Entry", {"item_code": item}, pluck="name")
			)
		)

	def test_valuation_rate_breakdown_accepts_bigint_entry_names(self):
		self.skip_unless_ledger_key_is(bigint=True)
		item = self.make_fifo_item()
		self.post_receipt(item, 10, 100, days_ago=2)
		self.post_issue(item, 4, days_ago=1)
		names = frappe.get_all("Stock Ledger Entry", {"item_code": item}, pluck="name", order_by="name")

		steps = frappe.call(
			get_valuation_steps,
			item_code=item,
			warehouse=WAREHOUSE,
			upto=names[-1],
			cmd="get_valuation_steps",
		)
		older = frappe.call(
			get_valuation_steps,
			item_code=item,
			warehouse=WAREHOUSE,
			before=names[-1],
			cmd="get_valuation_steps",
		)

		self.assertEqual([entry.name for entry in steps.entries], names)
		self.assertEqual([entry.name for entry in older.entries], names[:1])

	def skip_unless_ledger_key_is(self, bigint: bool):
		if is_ledger_key_bigint() != bigint:
			self.skipTest(f"Needs a ledger with {'a bigint' if bigint else 'a text'} key")

	def migrate(self):
		with offline():
			migrate_stock_ledger_key(batch_size=7)

		self.assertTrue(is_ledger_key_bigint())
		self.assertTrue(table_exists(LEGACY_TABLE))
		self.assertEqual(frappe.get_meta("Stock Ledger Entry").autoname, "autoincrement")

	def make_fifo_item(self):
		return self.make_item(properties={"valuation_method": "FIFO", "is_stock_item": 1}).name

	def post_full_scenario(self, item):
		backdated_receipt = self.post_scenario_part_one(item)
		self.post_scenario_part_two(item, backdated_receipt)
		return self.get_item_ledger(item)

	def post_scenario_part_one(self, item):
		self.post_receipt(item, 10, 100, days_ago=10)
		self.post_issue(item, 4, days_ago=6)
		return self.post_receipt(item, 6, 130, days_ago=8)

	def post_scenario_part_two(self, item, backdated_receipt):
		self.post_receipt(item, 5, 150, days_ago=7)
		self.post_issue(item, 3, days_ago=4)
		frappe.get_doc("Stock Entry", backdated_receipt.name).cancel()

	def post_receipt(self, item, qty, rate, days_ago):
		return make_stock_entry(
			item_code=item, target=WAREHOUSE, qty=qty, rate=rate, posting_date=add_days(today(), -days_ago)
		)

	def post_issue(self, item, qty, days_ago):
		return make_stock_entry(
			item_code=item, source=WAREHOUSE, qty=qty, posting_date=add_days(today(), -days_ago)
		)

	def get_item_ledger(self, item):
		sle = frappe.qb.DocType("Stock Ledger Entry")
		rows = (
			frappe.qb.from_(sle)
			.select(
				sle.posting_date,
				sle.actual_qty,
				sle.qty_after_transaction,
				sle.stock_value,
				sle.stock_value_difference,
			)
			.where((sle.item_code == item) & (sle.is_cancelled == 0))
			.orderby(sle.posting_datetime)
			.orderby(sle.creation)
			.orderby(sle.name)
			.run()
		)
		return [(date_diff(today(), row[0]), *(flt(value, 2) for value in row[1:])) for row in rows]

	def get_ledger_by_key(self, key_column):
		sle = frappe.qb.DocType("Stock Ledger Entry")
		ledger = {}
		for row in frappe.qb.from_(sle).select("*").run(as_dict=True):
			key = row.pop(key_column)
			row.pop("name", None)
			row.pop("legacy_name", None)
			ledger[key] = row

		return ledger

	def assert_names_follow_ledger_order(self):
		sle = frappe.qb.DocType("Stock Ledger Entry")
		names = (
			frappe.qb.from_(sle)
			.select(sle.name)
			.orderby(sle.posting_datetime)
			.orderby(sle.creation)
			.orderby(sle.legacy_name)
			.run(pluck=True)
		)
		self.assertEqual(names, list(range(1, len(names) + 1)))

	def assert_new_entries_follow_copied_entries(self):
		sle = frappe.qb.DocType("Stock Ledger Entry")
		copied = frappe.qb.from_(sle).select(sle.name).where(sle.legacy_name.isnotnull()).run(pluck=True)
		new = frappe.qb.from_(sle).select(sle.name).where(sle.legacy_name.isnull()).run(pluck=True)
		self.assertTrue(new)
		self.assertGreater(min(new), max(copied))
