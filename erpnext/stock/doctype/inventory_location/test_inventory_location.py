# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt

import frappe
from frappe.permissions import add_user_permission
from frappe.utils import flt

from erpnext.controllers.sales_and_purchase_return import make_return_doc
from erpnext.stock.doctype.delivery_note.test_delivery_note import create_delivery_note
from erpnext.stock.doctype.item.test_item import make_item
from erpnext.stock.doctype.landed_cost_voucher.test_landed_cost_voucher import create_landed_cost_voucher
from erpnext.stock.doctype.purchase_receipt.test_purchase_receipt import make_purchase_receipt
from erpnext.stock.doctype.stock_entry.stock_entry_utils import make_stock_entry
from erpnext.stock.doctype.stock_reconciliation.test_stock_reconciliation import create_stock_reconciliation
from erpnext.stock.report.inventory_location_balance.inventory_location_balance import execute
from erpnext.stock.serial_batch_bundle import get_batch_nos, get_serial_nos
from erpnext.stock.serial_batch_identity import SerialBatchIdentity
from erpnext.stock.services.inventory_location_balance import (
	InventoryLocationError,
	get_location_qty_query,
	get_locations_of_serial_nos,
)
from erpnext.tests.utils import ERPNextTestSuite

WAREHOUSE = "_Test Warehouse - _TC"
OTHER_WAREHOUSE = "_Test Warehouse 1 - _TC"


class TestInventoryLocation(ERPNextTestSuite):
	def setUp(self):
		super().setUp()
		frappe.db.set_single_value("Stock Settings", "enable_rack_and_bin", 1)
		self.bin_a = make_location("TEST-A-01")
		self.bin_b = make_location("TEST-B-01")

	def make_plain_item(self):
		return make_item(properties={"is_stock_item": 1, "valuation_method": "FIFO"}).name

	def make_batch_item(self):
		return make_item(
			properties={
				"is_stock_item": 1,
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "LOC-BATCH-.#####",
			}
		).name

	def make_serial_item(self):
		return make_item(
			properties={"is_stock_item": 1, "has_serial_no": 1, "serial_no_series": "LOC-SN-.#####"}
		).name

	def receive(self, item, qty, location=None, rate=100, **args):
		"""`location` can be left out: the stock is then not in a bin."""
		return make_entry(item, qty, target=WAREHOUSE, rate=rate, to_inventory_location=location, **args)

	def issue(self, item, qty, location=None, **args):
		return make_entry(item, qty, source=WAREHOUSE, inventory_location=location, **args)

	def move(self, item, qty, source, target, **args):
		return make_entry(
			item,
			qty,
			source=WAREHOUSE,
			target=WAREHOUSE,
			inventory_location=source,
			to_inventory_location=target,
			**args,
		)

	def assert_blocked(self, method, *args, **kwargs):
		"""Undo what the blocked transaction has written, as a failed request does."""
		frappe.db.savepoint("blocked")
		self.assertRaises(InventoryLocationError, method, *args, **kwargs)
		frappe.db.rollback(save_point="blocked")

	def assert_locations(self, item, expected):
		self.assertEqual(get_qty_in_locations(item), expected)

	def test_receipt_and_issue_change_the_qty_of_the_location(self):
		item = self.make_plain_item()
		receipt = self.receive(item, 10, self.bin_a)
		self.issue(item, 4, self.bin_a)
		self.assert_locations(item, {self.bin_a: 6})
		self.assertFalse(
			frappe.db.exists(
				"Stock Ledger Entry", {"voucher_no": receipt.name, "inventory_bundle": ("is", "set")}
			)
		)

	def test_cancel_puts_the_stock_back(self):
		item = self.make_plain_item()
		receipt = self.receive(item, 10, self.bin_a)
		issue = self.issue(item, 4, self.bin_a)
		issue.cancel()
		self.assert_locations(item, {self.bin_a: 10})
		receipt.cancel()
		self.assert_locations(item, {})

	def test_issue_needs_enough_stock_in_the_location(self):
		item = self.make_plain_item()
		self.receive(item, 5, self.bin_a)
		self.receive(item, 5, self.bin_b)
		self.assert_blocked(self.issue, item, 6, self.bin_a)

	def test_issue_without_location_uses_only_stock_that_is_not_in_a_bin(self):
		item = self.make_plain_item()
		self.receive(item, 5)
		self.receive(item, 5, self.bin_a)
		self.issue(item, 5)
		self.assert_locations(item, {self.bin_a: 5})
		self.assert_blocked(self.issue, item, 1)

	def test_location_must_belong_to_the_warehouse_and_be_enabled(self):
		item = self.make_plain_item()
		other = make_location("TEST-OTHER-01", warehouse=OTHER_WAREHOUSE)
		self.assert_blocked(self.receive, item, 5, other)

		self.receive(item, 5, self.bin_a)
		frappe.db.set_value("Inventory Location", self.bin_a, "disabled", 1)
		self.assert_blocked(self.receive, item, 5, self.bin_a)
		self.issue(item, 5, self.bin_a)
		self.assert_locations(item, {})

	def test_move_changes_no_ledger_entry_and_no_value(self):
		item = self.make_plain_item()
		self.receive(item, 5, rate=100)
		self.receive(item, 5, rate=200)
		before = get_stock(item)

		# existing stock is put into a bin, and then moved on
		self.move(item, 5, None, self.bin_a)
		move = self.move(item, 2, self.bin_a, self.bin_b)
		self.assert_locations(item, {self.bin_a: 3, self.bin_b: 2})
		self.assertFalse(frappe.db.exists("Stock Ledger Entry", {"voucher_no": move.name}))
		self.assertFalse(frappe.db.exists("GL Entry", {"voucher_no": move.name}))
		self.assertEqual(get_stock(item), before)

		move.cancel()
		self.assert_locations(item, {self.bin_a: 5})

		# the oldest stock is still used first
		issue = self.issue(item, 5, self.bin_a)
		self.assertEqual(flt(issue.items[0].basic_rate), 100)

	def test_move_cannot_take_more_than_the_warehouse_has(self):
		item = self.make_plain_item()
		self.receive(item, 5)
		self.assert_blocked(self.move, item, 6, None, self.bin_a)
		self.assertRaises(frappe.ValidationError, self.move, item, 1, self.bin_a, self.bin_a)

	def test_receipt_cannot_be_cancelled_after_its_stock_is_moved(self):
		item = self.make_plain_item()
		receipt = self.receive(item, 5, self.bin_a)
		self.move(item, 5, self.bin_a, self.bin_b)
		self.assert_blocked(receipt.cancel)

	def test_transfer_to_another_warehouse(self):
		item = self.make_batch_item()
		self.receive(item, 5, self.bin_a)
		other = make_location("TEST-OTHER-02", warehouse=OTHER_WAREHOUSE)
		batch_no = frappe.db.get_value("Batch", {"item": item})
		make_entry(
			item,
			3,
			source=WAREHOUSE,
			target=OTHER_WAREHOUSE,
			inventory_location=self.bin_a,
			to_inventory_location=other,
			batch_no=batch_no,
			use_serial_batch_fields=1,
		)
		self.assert_locations(item, {self.bin_a: 2, other: 3})

	def test_batch_is_tracked_per_location(self):
		item = self.make_batch_item()
		first = get_batch(self.receive(item, 5, self.bin_a))
		second = get_batch(self.receive(item, 5, self.bin_b))
		batch = {"use_serial_batch_fields": 1}
		self.assert_blocked(self.issue, item, 1, self.bin_b, batch_no=first, **batch)
		self.assert_blocked(self.issue, item, 1, batch_no=first, **batch)

		self.move(item, 2, self.bin_a, self.bin_b, batch_no=first, **batch)
		self.issue(item, 1, self.bin_b, batch_no=second, **batch)
		self.assertEqual(
			get_qty_in_locations(item, by_batch=True),
			{(self.bin_a, first): 3, (self.bin_b, first): 2, (self.bin_b, second): 4},
		)

	def test_batch_qty_and_value_do_not_change_on_a_move(self):
		item = self.make_batch_item()
		batch_no = get_batch(self.receive(item, 5))
		move = self.move(item, 5, None, self.bin_a, batch_no=batch_no, use_serial_batch_fields=1)
		self.assertEqual(frappe.db.get_value("Batch", batch_no, "batch_qty"), 5)
		self.assertFalse(frappe.db.exists("Serial and Batch Valuation", {"voucher_no": move.name}))

		move.cancel()
		self.assertEqual(frappe.db.get_value("Batch", batch_no, "batch_qty"), 5)
		self.assert_locations(item, {})

	def test_serial_no_leaves_the_bin_it_is_in(self):
		item = self.make_serial_item()
		serial_nos = get_serials(self.receive(item, 3, self.bin_a))
		self.move_serial_nos(item, serial_nos[:1], self.bin_a, self.bin_b)
		self.assertEqual(
			get_locations_of_serial_nos(serial_nos),
			{serial_nos[0]: self.bin_b, serial_nos[1]: self.bin_a, serial_nos[2]: self.bin_a},
		)

		# one row takes serial nos from both bins
		issue = self.issue(item, 2, serial_no=get_labels(serial_nos[:2]), use_serial_batch_fields=1)
		self.assertEqual(get_locations_of_serial_nos(serial_nos), {serial_nos[2]: self.bin_a})
		issue.cancel()
		self.assert_locations(item, {self.bin_a: 2, self.bin_b: 1})

	def test_serial_no_cannot_be_taken_from_another_bin(self):
		item = self.make_serial_item()
		serial_nos = get_serials(self.receive(item, 1, self.bin_a))
		self.receive(item, 1, self.bin_b)
		self.assert_blocked(
			self.issue,
			item,
			1,
			self.bin_b,
			serial_no=get_labels(serial_nos[:1]),
			use_serial_batch_fields=1,
		)

	def test_move_of_serial_nos_needs_a_selection(self):
		item = self.make_serial_item()
		self.receive(item, 2, self.bin_a)
		self.assert_blocked(self.move, item, 1, self.bin_a, self.bin_b, use_serial_batch_fields=1)

	def move_serial_nos(self, item, serial_nos, source, target):
		return self.move(
			item,
			len(serial_nos),
			source,
			target,
			serial_no=get_labels(serial_nos),
			use_serial_batch_fields=1,
		)

	def test_reconciliation_keeps_serial_nos_in_their_bins(self):
		item = self.make_serial_item()
		serial_nos = get_serials(self.receive(item, 3, self.bin_a))
		create_stock_reconciliation(
			item_code=item,
			warehouse=WAREHOUSE,
			qty=2,
			rate=150,
			serial_no=get_labels(serial_nos[:2]),
			use_serial_batch_fields=1,
		)
		self.assertEqual(get_locations_of_serial_nos(serial_nos), dict.fromkeys(serial_nos[:2], self.bin_a))

	def test_reconciliation_cannot_go_below_the_qty_in_bins(self):
		item = self.make_plain_item()
		self.receive(item, 5, self.bin_a)
		self.receive(item, 5)
		create_stock_reconciliation(item_code=item, warehouse=WAREHOUSE, qty=5, rate=100)
		self.assert_blocked(
			create_stock_reconciliation,
			item_code=item,
			warehouse=WAREHOUSE,
			qty=4,
			rate=100,
		)

	def test_delivery_and_return(self):
		item = self.make_plain_item()
		self.receive(item, 10, self.bin_a)
		delivery_note = create_delivery_note(item_code=item, qty=4, warehouse=WAREHOUSE, do_not_save=True)
		delivery_note.items[0].inventory_location = self.bin_a
		delivery_note.submit()
		self.assert_locations(item, {self.bin_a: 6})

		sales_return = make_return_doc("Delivery Note", delivery_note.name)
		sales_return.items[0].inventory_location = self.bin_b
		sales_return.submit()
		self.assert_locations(item, {self.bin_a: 6, self.bin_b: 4})

	def test_purchase_receipt_puts_only_accepted_qty_into_the_location(self):
		item = self.make_plain_item()
		receipt = make_purchase_receipt(
			item_code=item,
			qty=8,
			rejected_qty=2,
			received_qty=10,
			warehouse=WAREHOUSE,
			rejected_warehouse=OTHER_WAREHOUSE,
			do_not_save=True,
		)
		receipt.items[0].inventory_location = self.bin_a
		receipt.submit()
		self.assert_locations(item, {self.bin_a: 8})

	def test_landed_cost_keeps_the_locations(self):
		for item in (self.make_plain_item(), self.make_batch_item(), self.make_serial_item()):
			with self.subTest(item=item):
				receipt = make_purchase_receipt(
					item_code=item, qty=4, rate=100, warehouse=WAREHOUSE, do_not_save=True
				)
				receipt.items[0].inventory_location = self.bin_a
				receipt.submit()
				create_landed_cost_voucher("Purchase Receipt", receipt.name, receipt.company, charges=40)
				self.assert_locations(item, {self.bin_a: 4})
				self.assertEqual(get_stock(item), (4, 440))

	def test_recreated_stock_ledger_keeps_the_locations(self):
		item = self.make_plain_item()
		receipt = self.receive(item, 3, self.bin_a)
		move = self.move(item, 1, self.bin_a, self.bin_b)
		for entry in (receipt, move):
			frappe.get_doc(
				doctype="Repost Item Valuation",
				based_on="Transaction",
				voucher_type="Stock Entry",
				voucher_no=entry.name,
				company=entry.company,
				posting_date=entry.posting_date,
				posting_time=entry.posting_time,
				recreate_stock_ledgers=1,
			).recreate_stock_ledger_entries()
			self.assert_locations(item, {self.bin_a: 2, self.bin_b: 1})

	def test_packed_item_is_taken_from_its_location(self):
		from erpnext.selling.doctype.product_bundle.test_product_bundle import make_product_bundle

		item = self.make_plain_item()
		product = make_item(properties={"is_stock_item": 0}).name
		make_product_bundle(parent=product, items=[item], qty=2)
		self.receive(item, 10, self.bin_a)
		delivery_note = create_delivery_note(
			item_code=product, qty=2, warehouse=WAREHOUSE, do_not_submit=True
		)
		delivery_note.packed_items[0].inventory_location = self.bin_a
		delivery_note.submit()
		self.assert_locations(item, {self.bin_a: 6})

	def test_move_row_can_be_mixed_with_a_transfer(self):
		item = self.make_plain_item()
		self.receive(item, 10, self.bin_a)
		entry = make_stock_entry(
			item_code=item, qty=3, source=WAREHOUSE, target=OTHER_WAREHOUSE, do_not_save=True
		)
		entry.items[0].inventory_location = self.bin_a
		entry.append(
			"items",
			{
				**{field: entry.items[0].get(field) for field in ("item_code", "uom", "stock_uom")},
				"qty": 2,
				"conversion_factor": 1,
				"s_warehouse": WAREHOUSE,
				"t_warehouse": WAREHOUSE,
				"inventory_location": self.bin_a,
				"to_inventory_location": self.bin_b,
			},
		)
		entry.insert()
		entry.submit()
		self.assert_locations(item, {self.bin_a: 5, self.bin_b: 2})
		self.assertEqual(get_stock(item)[0], 7)

		entry.cancel()
		self.assert_locations(item, {self.bin_a: 10})

	def test_additional_costs_are_not_allowed_on_a_move(self):
		item = self.make_plain_item()
		self.receive(item, 5, self.bin_a)
		entry = make_stock_entry(item_code=item, qty=1, source=WAREHOUSE, target=WAREHOUSE, do_not_save=True)
		entry.items[0].update({"inventory_location": self.bin_a, "to_inventory_location": self.bin_b})
		entry.append("additional_costs", {"description": "Freight", "amount": 10})
		self.assertRaises(frappe.ValidationError, entry.insert)

	def test_mixing_rules(self):
		first, second = self.make_plain_item(), self.make_plain_item()
		one_item = make_location("TEST-ONE-ITEM", allow_mixed_items=0)
		self.receive(first, 5, one_item)
		self.assert_blocked(self.receive, second, 5, one_item)
		self.issue(first, 5, one_item)
		self.receive(second, 5, one_item)

		batch_item = self.make_batch_item()
		one_batch = make_location("TEST-ONE-BATCH", allow_mixed_batches=0)
		self.receive(batch_item, 5, one_batch)
		self.receive(first, 5, one_batch)
		self.assert_blocked(self.receive, batch_item, 5, one_batch)

	def test_pos_invoice_needs_a_warehouse_without_locations(self):
		invoice = frappe.new_doc("POS Invoice")
		invoice.append("items", {"item_code": self.make_plain_item(), "warehouse": WAREHOUSE})
		self.assertRaises(frappe.ValidationError, invoice.validate_no_inventory_locations)

		invoice.items[0].warehouse = OTHER_WAREHOUSE
		invoice.validate_no_inventory_locations()

	def test_negative_stock_still_works_without_locations(self):
		frappe.db.set_single_value("Stock Settings", "allow_negative_stock", 1)
		item = self.make_plain_item()
		self.issue(item, 5)
		self.assertEqual(get_stock(item)[0], -5)

	def test_nothing_is_written_when_the_setting_is_off(self):
		frappe.db.set_single_value("Stock Settings", "enable_rack_and_bin", 0)
		item = self.make_plain_item()
		self.receive(item, 5, self.bin_a)
		self.assert_locations(item, {})

	def test_setting_cannot_be_turned_off_while_locations_are_used(self):
		self.receive(self.make_plain_item(), 5, self.bin_a)
		settings = frappe.get_doc("Stock Settings")
		settings.enable_rack_and_bin = 0
		self.assertRaises(frappe.ValidationError, settings.save)

	def test_report_shows_stock_in_and_outside_bins(self):
		item = self.make_plain_item()
		self.receive(item, 5, self.bin_a)
		self.receive(item, 3)
		_columns, data = execute({"company": "_Test Company", "item_code": item})
		self.assertEqual([(row.inventory_location, row.qty) for row in data], [(None, 3), (self.bin_a, 5)])

	def test_report_hides_locations_the_user_cannot_see(self):
		item = self.make_plain_item()
		self.receive(item, 5, self.bin_a)
		self.receive(item, 4, self.bin_b)
		self.receive(item, 3)
		user = "test@example.com"
		frappe.get_doc("User", user).add_roles("Stock User")
		add_user_permission("Inventory Location", self.bin_a, user)
		with self.set_user(user):
			_columns, data = execute({"company": "_Test Company", "item_code": item})

		self.assertEqual([(row.inventory_location, row.qty) for row in data], [(None, 3), (self.bin_a, 5)])

	def test_location_needs_a_warehouse_that_holds_stock(self):
		self.assertRaises(
			frappe.ValidationError, make_location, "TEST-GROUP", warehouse="_Test Warehouse Group - _TC"
		)


def make_location(code, warehouse=WAREHOUSE, **args):
	return (
		frappe.get_doc(doctype="Inventory Location", location_code=code, warehouse=warehouse, **args)
		.insert()
		.name
	)


def make_entry(item, qty, inventory_location=None, to_inventory_location=None, **args):
	row_values = {field: args.pop(field) for field in ("batch_no", "serial_no") if field in args}
	entry = make_stock_entry(item_code=item, qty=qty, do_not_save=True, **args)
	entry.items[0].update(
		{
			"inventory_location": inventory_location,
			"to_inventory_location": to_inventory_location,
			"use_serial_batch_fields": args.get("use_serial_batch_fields", 0),
			**row_values,
		}
	)
	entry.insert()
	entry.submit()
	return entry.reload()


def get_batch(entry):
	return get_batch_nos(entry.items[0].inventory_bundle).popitem()[0]


def get_serials(entry):
	return get_serial_nos(entry.items[0].inventory_bundle)


def get_labels(serial_nos):
	identity = SerialBatchIdentity("Serial No")
	return "\n".join(identity.get_label(serial_no) for serial_no in serial_nos)


def get_stock(item):
	entries = frappe.get_all(
		"Stock Ledger Entry",
		filters={"item_code": item, "warehouse": WAREHOUSE, "is_cancelled": 0},
		fields=["actual_qty", "stock_value_difference"],
	)
	return flt(sum(row.actual_qty for row in entries)), flt(
		sum(row.stock_value_difference for row in entries), 2
	)


def get_qty_in_locations(item, by_batch=False):
	entry = frappe.qb.DocType("Inventory Bundle Entry")
	fields = ["inventory_location", "batch_no"] if by_batch else ["inventory_location"]
	query = get_location_qty_query(*fields).where(entry.item_code == item)
	return {
		(row.inventory_location, row.batch_no) if by_batch else row.inventory_location: flt(row.qty)
		for row in query.run(as_dict=True)
		if flt(row.qty)
	}
