# Copyright (c) 2022, Frappe Technologies Pvt. Ltd. and Contributors
# See license.txt

import json
from unittest.mock import patch

import frappe
from frappe.tests.utils import FrappeTestCase, change_settings
from frappe.utils import add_days, add_to_date, cint, flt, nowtime, today

from erpnext.stock.doctype.item.test_item import make_item
from erpnext.stock.doctype.serial_and_batch_bundle.serial_and_batch_bundle import (
	SerialNoDuplicateError,
	add_serial_batch_ledgers,
	combine_datetime,
	get_available_batches_qty,
	get_qty_based_available_batches,
	get_serial_batch_ledgers,
	get_serial_nos_based_on_posting_date,
	get_type_of_transaction,
	make_batch_nos,
	make_serial_nos,
	parse_serial_nos,
	update_available_batches,
)
from erpnext.stock.doctype.stock_entry.stock_entry_utils import make_stock_entry
from erpnext.tests.permission_test_utils import as_user, assert_refused, insert_test_record, make_fenced_user


class TestSerialandBatchBundle(FrappeTestCase):
	def test_item_code_warehouse_posting_datetime_index_is_dropped(self):
		if frappe.db.db_type != "mariadb":
			self.skipTest("MariaDB index names")

		self.assertTrue(frappe.db.has_index("tabSerial and Batch Bundle", "voucher_no_voucher_type_index"))
		self.assertFalse(
			frappe.db.has_index(
				"tabSerial and Batch Bundle", "item_code_warehouse_posting_datetime_creation_index"
			)
		)

	def test_return_row_loads_the_returned_voucher_batches(self):
		from erpnext.controllers.sales_and_purchase_return import make_return_doc
		from erpnext.stock.doctype.purchase_receipt.test_purchase_receipt import make_purchase_receipt

		item_code = make_item(
			properties={
				"is_stock_item": 1,
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "RTB-.#####",
			}
		).name
		receipt = make_purchase_receipt(item_code=item_code, qty=4, rejected_qty=2, rate=10)
		batch_no = frappe.db.get_value(
			"Serial and Batch Entry", {"parent": receipt.items[0].serial_and_batch_bundle}, "batch_no"
		)
		# a request hands the row over as a plain dict
		return_row = dict(make_return_doc("Purchase Receipt", receipt.name).items[0].as_dict())

		ledgers = get_serial_batch_ledgers(item_code=item_code, child_row=return_row)
		self.assertEqual([row.get("batch_no") for row in ledgers], [batch_no])

		from_rejected_warehouse = make_return_doc(
			"Purchase Receipt", receipt.name, return_against_rejected_qty=True
		).items[0]
		for rejected_row in (
			{**return_row, "qty": 0, "is_rejected": 1},
			dict(from_rejected_warehouse.as_dict()),
		):
			rejected = get_serial_batch_ledgers(item_code=item_code, child_row=rejected_row)
			self.assertEqual(
				[(row.qty, row.warehouse) for row in rejected], [(2, receipt.items[0].rejected_warehouse)]
			)

	def test_voucher_no_and_voucher_type_are_indexed(self):
		self.assertTrue(frappe.db.has_index("tabSerial and Batch Bundle", "voucher_no_voucher_type_index"))
		self.assertFalse(
			frappe.db.get_column_index("tabSerial and Batch Bundle", "voucher_type", unique=False)
		)

	def test_serial_no_is_indexed_with_posting_datetime(self):
		if frappe.db.db_type != "mariadb":
			self.skipTest("MariaDB index names")

		self.assertTrue(frappe.db.has_index("tabSerial and Batch Entry", "serial_no_posting_datetime_index"))
		self.assertFalse(frappe.db.get_column_index("tabSerial and Batch Entry", "serial_no", unique=False))
		self.assertFalse(
			frappe.db.has_index("tabSerial and Batch Entry", "warehouse_serial_no_posting_datetime_index")
		)

	def test_serial_availability_at_posting_cutoff(self):
		from erpnext.stock.doctype.stock_reconciliation.stock_reconciliation import get_stock_balance_for

		item_code = make_item(
			properties={"is_stock_item": 1, "has_serial_no": 1, "serial_no_series": "SAC-.#####"}
		).name
		warehouse = "_Test Warehouse - _TC"
		posting_date = add_days(today(), -3)
		receipt = make_stock_entry(
			item_code=item_code,
			target=warehouse,
			qty=3,
			basic_rate=100,
			posting_date=posting_date,
			posting_time="08:00:00",
			use_serial_batch_fields=1,
		)
		serial_nos = get_serial_nos_from_bundle(receipt.items[0].serial_and_batch_bundle)
		issue = make_stock_entry(
			item_code=item_code,
			source=warehouse,
			qty=1,
			serial_no=serial_nos[0],
			posting_date=posting_date,
			posting_time="10:00:00",
			use_serial_batch_fields=1,
		)

		balance = get_stock_balance_for(item_code, warehouse, posting_date, "09:00:00")
		self.assertEqual(balance["qty"], 3)
		self.assertCountEqual(balance["serial_nos"].split("\n"), serial_nos)

		balance = get_stock_balance_for(item_code, warehouse, posting_date, "11:00:00")
		self.assertEqual(balance["qty"], 2)
		self.assertCountEqual(balance["serial_nos"].split("\n"), serial_nos[1:])

		available = get_serial_nos_based_on_posting_date(
			frappe._dict(
				item_code=item_code,
				warehouse=warehouse,
				posting_datetime=combine_datetime(posting_date, "11:00:00"),
			),
			[serial_nos[1]],
		)
		self.assertCountEqual(available, [serial_nos[2]])

		issue.cancel()
		balance = get_stock_balance_for(item_code, warehouse, posting_date, "11:00:00")
		self.assertEqual(balance["qty"], 3)
		self.assertCountEqual(balance["serial_nos"].split("\n"), serial_nos)

	def test_transfer_saves_entry_rates_with_one_update_per_rate(self):
		item_code = make_item(
			"_Test Serial Grouped Rate Item",
			{"has_serial_no": 1, "serial_no_series": "TEST-SER-GRR-.#####", "is_stock_item": 1},
		).name
		receipt = make_stock_entry(item_code=item_code, qty=5, rate=100, target="_Test Warehouse - _TC")
		serial_nos = get_serial_nos_from_bundle(receipt.items[0].serial_and_batch_bundle)

		with patch.object(frappe.db, "sql", wraps=frappe.db.sql) as queries:
			transfer = make_stock_entry(
				item_code=item_code,
				qty=5,
				source="_Test Warehouse - _TC",
				target="_Test Warehouse 1 - _TC",
				serial_no=serial_nos,
				use_serial_batch_fields=1,
			)

		rate_updates = [
			call
			for call in queries.call_args_list
			if " ".join(str(call.args[0]).replace('"', "`").split()).startswith(
				"UPDATE `tabSerial and Batch Entry` SET `incoming_rate`"
			)
		]
		self.assertEqual(len(rate_updates), 1)

		for actual_qty in (-1, 1):
			bundle = frappe.db.get_value(
				"Stock Ledger Entry",
				{"voucher_no": transfer.name, "actual_qty": actual_qty * 5, "is_cancelled": 0},
				"serial_and_batch_bundle",
			)
			entries = frappe.get_all(
				"Serial and Batch Entry",
				filters={"parent": bundle},
				fields=["incoming_rate", "stock_value_difference"],
			)
			self.assertEqual(len(entries), 5)
			for entry in entries:
				self.assertEqual(flt(entry.incoming_rate), 100)
				self.assertEqual(flt(entry.stock_value_difference), 100 * actual_qty)

	@change_settings(
		"Stock Settings",
		{
			"use_serial_batch_fields": 1,
			"auto_create_serial_and_batch_bundle_for_outward": 1,
			"pick_serial_and_batch_based_on": "FIFO",
		},
	)
	def test_auto_picked_batch_skips_batch_held_by_a_later_row(self):
		item_code = make_item(
			"_Test Batch Held By Later Row Item",
			{
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "TBHLR-.#####",
				"is_stock_item": 1,
			},
		).name
		warehouse = "_Test Warehouse - _TC"
		first = make_stock_entry(item_code=item_code, qty=5, rate=100, target=warehouse)
		second = make_stock_entry(item_code=item_code, qty=5, rate=100, target=warehouse)
		first_batch = get_batch_from_bundle(first.items[0].serial_and_batch_bundle)
		second_batch = get_batch_from_bundle(second.items[0].serial_and_batch_bundle)

		delivery = frappe.new_doc("Delivery Note")
		delivery.update({"company": "_Test Company", "customer": "_Test Customer"})
		for batch_no in (None, first_batch):
			delivery.append(
				"items",
				{
					"item_code": item_code,
					"warehouse": warehouse,
					"qty": 5,
					"rate": 150,
					"use_serial_batch_fields": cint(bool(batch_no)),
					"batch_no": batch_no,
				},
			)
		delivery.insert()

		with patch.object(frappe.db, "sql", wraps=frappe.db.sql) as queries:
			delivery.submit()

		self.assertFalse(
			[
				call
				for call in queries.call_args_list
				if "IN (SELECT `serial_and_batch_bundle`" in str(call.args[0])
			]
		)
		bundles = [
			frappe.db.get_value(
				"Stock Ledger Entry",
				{"voucher_detail_no": row.name, "is_cancelled": 0},
				"serial_and_batch_bundle",
			)
			for row in delivery.items
		]
		self.assertEqual([get_batch_from_bundle(bundle) for bundle in bundles], [second_batch, first_batch])

	def test_cancel_marks_bundle_entries_cancelled_by_parent(self):
		item_code = make_item(
			"_Test Serial Cancel By Parent Item",
			{"has_serial_no": 1, "serial_no_series": "TEST-SER-CNP-.#####", "is_stock_item": 1},
		).name
		receipt = make_stock_entry(item_code=item_code, qty=3, rate=100, target="_Test Warehouse - _TC")
		bundle = receipt.items[0].serial_and_batch_bundle

		with patch.object(frappe.db, "sql", wraps=frappe.db.sql) as queries:
			receipt.cancel()

		entry_updates = [
			" ".join(str(call.args[0]).split())
			for call in queries.call_args_list
			if str(call.args[0]).startswith("UPDATE `tabSerial and Batch Entry`")
		]
		self.assertTrue(entry_updates)
		for query in entry_updates:
			self.assertNotIn("`voucher_no`", query.partition(" WHERE ")[2])

		self.assertEqual(frappe.db.get_value("Serial and Batch Bundle", bundle, "is_cancelled"), 1)
		self.assertEqual(
			frappe.get_all("Serial and Batch Entry", filters={"parent": bundle}, pluck="is_cancelled"),
			[1, 1, 1],
		)

	@change_settings("Stock Settings", {"allow_existing_serial_no": 1})
	def test_serial_availability_after_receiving_an_issued_serial_again(self):
		from erpnext.stock.doctype.stock_reconciliation.stock_reconciliation import get_stock_balance_for

		item_code = make_item(
			properties={"is_stock_item": 1, "has_serial_no": 1, "serial_no_series": "SAR-.#####"}
		).name
		warehouse = "_Test Warehouse - _TC"
		posting_date = add_days(today(), -3)
		receipt = make_stock_entry(
			item_code=item_code,
			target=warehouse,
			qty=1,
			basic_rate=100,
			posting_date=posting_date,
			posting_time="08:00:00",
			use_serial_batch_fields=1,
		)
		serial_no = get_serial_nos_from_bundle(receipt.items[0].serial_and_batch_bundle)[0]
		make_stock_entry(
			item_code=item_code,
			source=warehouse,
			qty=1,
			serial_no=serial_no,
			posting_date=posting_date,
			posting_time="09:00:00",
			use_serial_batch_fields=1,
		)
		balance = get_stock_balance_for(item_code, warehouse, posting_date, "09:30:00")
		self.assertEqual(balance["qty"], 0)
		self.assertFalse(balance["serial_nos"])

		make_stock_entry(
			item_code=item_code,
			target=warehouse,
			qty=1,
			basic_rate=100,
			serial_no=serial_no,
			posting_date=posting_date,
			posting_time="10:00:00",
			use_serial_batch_fields=1,
		)
		balance = get_stock_balance_for(item_code, warehouse, posting_date, "11:00:00")
		self.assertEqual(balance["qty"], 1)
		self.assertEqual(balance["serial_nos"], serial_no)

	def test_naming_for_sabb(self):
		frappe.db.set_single_value(
			"Stock Settings", "set_serial_and_batch_bundle_naming_based_on_naming_series", 1
		)

		serial_item_code = "New Serial No Valuation 11"
		make_item(
			serial_item_code,
			{
				"has_serial_no": 1,
				"serial_no_series": "TEST-A-SER-VAL-.#####",
				"is_stock_item": 1,
			},
		)

		for sn in ["TEST-A-SER-VAL-00001", "TEST-A-SER-VAL-00002"]:
			if not frappe.db.exists("Serial No", sn):
				frappe.get_doc(
					{
						"doctype": "Serial No",
						"serial_no": sn,
						"item_code": serial_item_code,
					}
				).insert(ignore_permissions=True)

		bundle_doc = make_serial_batch_bundle(
			{
				"item_code": serial_item_code,
				"warehouse": "_Test Warehouse - _TC",
				"voucher_type": "Stock Entry",
				"posting_date": today(),
				"posting_time": nowtime(),
				"qty": 10,
				"serial_nos": ["TEST-A-SER-VAL-00001", "TEST-A-SER-VAL-00002"],
				"type_of_transaction": "Inward",
				"do_not_submit": True,
			}
		)

		self.assertTrue(bundle_doc.name.startswith("SABB-"))

		frappe.db.set_single_value(
			"Stock Settings", "set_serial_and_batch_bundle_naming_based_on_naming_series", 0
		)

		bundle_doc = make_serial_batch_bundle(
			{
				"item_code": serial_item_code,
				"warehouse": "_Test Warehouse - _TC",
				"voucher_type": "Stock Entry",
				"posting_date": today(),
				"posting_time": nowtime(),
				"qty": 10,
				"serial_nos": ["TEST-A-SER-VAL-00001", "TEST-A-SER-VAL-00002"],
				"type_of_transaction": "Inward",
				"do_not_submit": True,
			}
		)

		self.assertFalse(bundle_doc.name.startswith("SABB-"))

	def test_inward_outward_serial_valuation(self):
		from erpnext.stock.doctype.delivery_note.test_delivery_note import create_delivery_note
		from erpnext.stock.doctype.purchase_receipt.test_purchase_receipt import make_purchase_receipt

		serial_item_code = "New Serial No Valuation 1"
		make_item(
			serial_item_code,
			{
				"has_serial_no": 1,
				"serial_no_series": "TEST-SER-VAL-.#####",
				"is_stock_item": 1,
			},
		)

		pr = make_purchase_receipt(
			item_code=serial_item_code, warehouse="_Test Warehouse - _TC", qty=1, rate=500
		)

		serial_no1 = get_serial_nos_from_bundle(pr.items[0].serial_and_batch_bundle)[0]

		pr = make_purchase_receipt(
			item_code=serial_item_code, warehouse="_Test Warehouse - _TC", qty=1, rate=300
		)

		serial_no2 = get_serial_nos_from_bundle(pr.items[0].serial_and_batch_bundle)[0]

		dn = create_delivery_note(
			item_code=serial_item_code,
			warehouse="_Test Warehouse - _TC",
			qty=1,
			rate=1500,
			serial_no=[serial_no2],
		)

		stock_value_difference = frappe.db.get_value(
			"Stock Ledger Entry",
			{"voucher_no": dn.name, "is_cancelled": 0, "voucher_type": "Delivery Note"},
			"stock_value_difference",
		)

		self.assertEqual(flt(stock_value_difference, 2), -300)

		dn = create_delivery_note(
			item_code=serial_item_code,
			warehouse="_Test Warehouse - _TC",
			qty=1,
			rate=1500,
			serial_no=[serial_no1],
		)

		stock_value_difference = frappe.db.get_value(
			"Stock Ledger Entry",
			{"voucher_no": dn.name, "is_cancelled": 0, "voucher_type": "Delivery Note"},
			"stock_value_difference",
		)

		self.assertEqual(flt(stock_value_difference, 2), -500)

	@patch("erpnext.stock.serial_batch_bundle.SERIAL_NO_QUERY_BATCH_SIZE", 1)
	def test_outward_serial_valued_at_latest_inward_rate_in_warehouse(self):
		item_code = make_item(
			"_Test Serial Latest Inward Rate Item",
			{"has_serial_no": 1, "serial_no_series": "TEST-SER-LIR-.#####", "is_stock_item": 1},
		).name
		warehouse = "_Test Warehouse - _TC"

		receipt = make_stock_entry(
			item_code=item_code, qty=2, rate=100, target=warehouse, posting_date=add_days(today(), -10)
		)
		serial_nos = [
			frappe.db.get_value("Serial No", name, "serial_no")
			for name in get_serial_nos_from_bundle(receipt.items[0].serial_and_batch_bundle)
		]
		for days, rate, target, source in ((-8, 0, None, warehouse), (-6, 150, warehouse, None)):
			make_stock_entry(
				item_code=item_code,
				qty=2,
				rate=rate,
				target=target,
				source=source,
				serial_no=serial_nos,
				posting_date=add_days(today(), days),
				use_serial_batch_fields=1,
			)

		issue = make_stock_entry(
			item_code=item_code,
			qty=2,
			source=warehouse,
			serial_no=serial_nos,
			posting_date=add_days(today(), -2),
			use_serial_batch_fields=1,
		)

		stock_value_difference = frappe.db.get_value(
			"Stock Ledger Entry", {"voucher_no": issue.name, "is_cancelled": 0}, "stock_value_difference"
		)
		self.assertEqual(flt(stock_value_difference, 2), -300)

	def test_outward_serial_rate_ignores_inward_of_other_warehouse(self):
		from erpnext.stock.serial_batch_bundle import SerialNoValuation

		item_code, serial_no_ids = self.make_serials_received_again_in_other_warehouse()
		sle = frappe._dict(
			{"item_code": item_code, "warehouse": "_Test Warehouse - _TC", "serial_nos": serial_no_ids}
		)
		with patch.object(frappe.db, "sql", wraps=frappe.db.sql) as queries:
			self.assertEqual(SerialNoValuation(sle=sle).stock_value_change, 200)

		if frappe.db.db_type == "mariadb":
			query, values = next(
				call.args[:2]
				for call in queries.call_args_list
				if "`incoming_rate`" in str(call.args[0])
				and "FROM `tabSerial and Batch Entry`" in str(call.args[0])
			)
			plan = frappe.db.sql(f"EXPLAIN {query}", values, as_dict=True)[0]
			self.assertNotIn("warehouse_serial_no_posting_datetime_index", plan.possible_keys or "")

	def make_serials_received_again_in_other_warehouse(self):
		item_code = make_item(
			"_Test Serial Rate Other Warehouse Item",
			{"has_serial_no": 1, "serial_no_series": "TEST-SER-ROW-.#####", "is_stock_item": 1},
		).name
		warehouse = "_Test Warehouse - _TC"
		receipt = make_stock_entry(
			item_code=item_code, qty=2, rate=100, target=warehouse, posting_date=add_days(today(), -10)
		)
		serial_no_ids = get_serial_nos_from_bundle(receipt.items[0].serial_and_batch_bundle)
		serial_nos = [frappe.db.get_value("Serial No", name, "serial_no") for name in serial_no_ids]
		for days, rate, target, source in (
			(-8, 0, None, warehouse),
			(-6, 150, "_Test Warehouse 1 - _TC", None),
		):
			make_stock_entry(
				item_code=item_code,
				qty=2,
				rate=rate,
				target=target,
				source=source,
				serial_no=serial_nos,
				posting_date=add_days(today(), days),
				use_serial_batch_fields=1,
			)

		return item_code, serial_no_ids

<<<<<<< HEAD
=======
	def test_transfer_saves_entry_rates_with_one_update_per_rate(self):
		item_code = make_item(
			"_Test Serial Grouped Rate Item",
			{"has_serial_no": 1, "serial_no_series": "TEST-SER-GRR-.#####", "is_stock_item": 1},
		).name
		receipt = make_stock_entry(item_code=item_code, qty=5, rate=100, target="_Test Warehouse - _TC")
		serial_nos = [
			frappe.db.get_value("Serial No", name, "serial_no")
			for name in get_serial_nos_from_bundle(receipt.items[0].serial_and_batch_bundle)
		]

		with patch.object(frappe.db, "sql", wraps=frappe.db.sql) as queries:
			transfer = make_stock_entry(
				item_code=item_code,
				qty=5,
				source="_Test Warehouse - _TC",
				target="_Test Warehouse 1 - _TC",
				serial_no=serial_nos,
				use_serial_batch_fields=1,
			)

		rate_updates = [
			query
			for query in get_query_texts(queries)
			if query.startswith("UPDATE `tabSerial and Batch Entry` SET `incoming_rate`")
		]
		self.assertEqual(len(rate_updates), 1)

		for actual_qty in (-1, 1):
			bundle = frappe.db.get_value(
				"Stock Ledger Entry",
				{"voucher_no": transfer.name, "actual_qty": actual_qty * 5, "is_cancelled": 0},
				"serial_and_batch_bundle",
			)
			entries = frappe.get_all(
				"Serial and Batch Entry",
				filters={"parent": bundle},
				fields=["incoming_rate", "stock_value_difference"],
			)
			self.assertEqual(len(entries), 5)
			for entry in entries:
				self.assertEqual(flt(entry.incoming_rate), 100)
				self.assertEqual(flt(entry.stock_value_difference), 100 * actual_qty)

	def test_auto_created_serial_bundle_is_inserted_once(self):
		from erpnext.stock.doctype.purchase_receipt.test_purchase_receipt import make_purchase_receipt

		item_code = make_item(
			"_Test Serial Insert Once Item",
			{"has_serial_no": 1, "serial_no_series": "TEST-SER-INO-.#####", "is_stock_item": 1},
		).name

		with patch.object(frappe.db, "sql", wraps=frappe.db.sql) as queries:
			receipt = make_purchase_receipt(item_code=item_code, qty=5, rate=100)

		entry_rewrites = [
			query
			for query in get_query_texts(queries)
			if query.startswith("UPDATE `tabSerial and Batch Entry` SET `owner`")
		]
		self.assertEqual(len(entry_rewrites), 0)

		bundle = frappe.db.get_value(
			"Stock Ledger Entry", {"voucher_no": receipt.name, "is_cancelled": 0}, "serial_and_batch_bundle"
		)
		self.assertEqual(bundle, receipt.items[0].serial_and_batch_bundle)
		self.assertEqual(frappe.db.get_value("Serial and Batch Bundle", bundle, "docstatus"), 1)
		entries = frappe.get_all(
			"Serial and Batch Entry",
			filters={"parent": bundle},
			fields=["docstatus", "incoming_rate", "stock_value_difference"],
		)
		self.assertEqual(len(entries), 5)
		for entry in entries:
			self.assertEqual(entry.docstatus, 1)
			self.assertEqual(flt(entry.incoming_rate), 100)
			self.assertEqual(flt(entry.stock_value_difference), 100)

	@ERPNextTestSuite.change_settings(
		"Stock Settings",
		{
			"use_serial_batch_fields": 1,
			"auto_create_serial_and_batch_bundle_for_outward": 1,
			"pick_serial_and_batch_based_on": "FIFO",
		},
	)
	def test_auto_picked_batch_skips_batch_held_by_a_later_row(self):
		item_code = make_item(
			"_Test Batch Held By Later Row Item",
			{
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "TBHLR-.#####",
				"is_stock_item": 1,
			},
		).name
		warehouse = "_Test Warehouse - _TC"
		first = make_stock_entry(item_code=item_code, qty=5, rate=100, target=warehouse)
		second = make_stock_entry(item_code=item_code, qty=5, rate=100, target=warehouse)
		first_batch = get_batch_from_bundle(first.items[0].serial_and_batch_bundle)
		second_batch = get_batch_from_bundle(second.items[0].serial_and_batch_bundle)

		delivery = frappe.new_doc("Delivery Note")
		delivery.update({"company": "_Test Company", "customer": "_Test Customer"})
		for batch_no in (None, first_batch):
			delivery.append(
				"items",
				{
					"item_code": item_code,
					"warehouse": warehouse,
					"qty": 5,
					"rate": 150,
					"use_serial_batch_fields": cint(bool(batch_no)),
					"batch_no": batch_no,
				},
			)
		delivery.insert()

		with patch.object(frappe.db, "sql", wraps=frappe.db.sql) as queries:
			delivery.submit()

		self.assertFalse(
			[query for query in get_query_texts(queries) if "IN (SELECT `serial_and_batch_bundle`" in query]
		)
		bundles = [
			frappe.db.get_value(
				"Stock Ledger Entry",
				{"voucher_detail_no": row.name, "is_cancelled": 0},
				"serial_and_batch_bundle",
			)
			for row in delivery.items
		]
		self.assertEqual([get_batch_from_bundle(bundle) for bundle in bundles], [second_batch, first_batch])

	def test_cancel_marks_bundle_entries_cancelled_by_parent(self):
		item_code = make_item(
			"_Test Serial Cancel By Parent Item",
			{"has_serial_no": 1, "serial_no_series": "TEST-SER-CNP-.#####", "is_stock_item": 1},
		).name
		receipt = make_stock_entry(item_code=item_code, qty=3, rate=100, target="_Test Warehouse - _TC")
		bundle = receipt.items[0].serial_and_batch_bundle

		with patch.object(frappe.db, "sql", wraps=frappe.db.sql) as queries:
			receipt.cancel()

		entry_updates = [
			query
			for query in get_query_texts(queries)
			if query.startswith("UPDATE `tabSerial and Batch Entry`")
		]
		self.assertTrue(entry_updates)
		for query in entry_updates:
			self.assertNotIn("`voucher_no`=", query)

		self.assertEqual(frappe.db.get_value("Serial and Batch Bundle", bundle, "is_cancelled"), 1)
		self.assertEqual(
			frappe.get_all("Serial and Batch Entry", filters={"parent": bundle}, pluck="is_cancelled"),
			[1, 1, 1],
		)

	def test_bundle_submit_updates_entries_in_one_query(self):
		item_code = make_item(
			"_Test Serial Submit Update Item",
			{"has_serial_no": 1, "serial_no_series": "TEST-SER-SUB-.#####", "is_stock_item": 1},
		).name
		receipt = make_stock_entry(item_code=item_code, qty=5, rate=100, target="_Test Warehouse - _TC")
		serial_nos = [
			frappe.db.get_value("Serial No", name, "serial_no")
			for name in get_serial_nos_from_bundle(receipt.items[0].serial_and_batch_bundle)
		]

		with patch.object(frappe.db, "sql", wraps=frappe.db.sql) as queries:
			transfer = make_stock_entry(
				item_code=item_code,
				qty=5,
				source="_Test Warehouse - _TC",
				target="_Test Warehouse 1 - _TC",
				serial_no=serial_nos,
				use_serial_batch_fields=1,
			)

		row_by_row_writes = [
			query
			for query in get_query_texts(queries)
			if query.startswith(
				("UPDATE `tabSerial and Batch Entry` SET `owner`", "DELETE FROM `tabSerial and Batch Entry`")
			)
		]
		self.assertEqual(len(row_by_row_writes), 0)

		bundle = frappe.db.get_value(
			"Stock Ledger Entry",
			{"voucher_no": transfer.name, "actual_qty": -5, "is_cancelled": 0},
			"serial_and_batch_bundle",
		)
		entries = frappe.get_all(
			"Serial and Batch Entry",
			filters={"parent": bundle},
			fields=["docstatus", "incoming_rate", "stock_value_difference"],
		)
		self.assertEqual(len(entries), 5)
		for entry in entries:
			self.assertEqual(entry.docstatus, 1)
			self.assertEqual(flt(entry.incoming_rate), 100)
			self.assertEqual(flt(entry.stock_value_difference), -100)

	def test_batch_quantity_queries_list_each_batch_once(self):
		item_code = make_item(
			"_Test Serial Batch Quantity Query Item",
			{
				"has_serial_no": 1,
				"serial_no_series": "TEST-SBQ-SER-.#####",
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "TEST-SBQ-BAT-.#####",
				"is_stock_item": 1,
			},
		).name
		receipt = make_stock_entry(item_code=item_code, qty=5, rate=100, target="_Test Warehouse - _TC")
		batch_no = get_batch_from_bundle(receipt.items[0].serial_and_batch_bundle)
		serial_nos = [
			frappe.db.get_value("Serial No", name, "serial_no")
			for name in get_serial_nos_from_bundle(receipt.items[0].serial_and_batch_bundle)
		]
		issue = make_stock_entry(
			item_code=item_code,
			qty=5,
			source="_Test Warehouse - _TC",
			serial_no=serial_nos,
			batch_no=batch_no,
			use_serial_batch_fields=1,
		)
		bundle = frappe.get_doc(
			"Serial and Batch Bundle",
			frappe.db.get_value(
				"Stock Ledger Entry", {"voucher_no": issue.name, "is_cancelled": 0}, "serial_and_batch_bundle"
			),
		)
		self.assertEqual([d.batch_no for d in bundle.entries], [batch_no] * 5)

		with patch.object(frappe.db, "sql", wraps=frappe.db.sql) as queries:
			BundleBatchStock(bundle).validate_future_batch_quantity()

		batch_counts = [
			list(call.args[1].values()).count(batch_no)
			for call in queries.call_args_list
			if len(call.args) > 1 and isinstance(call.args[1], dict) and batch_no in call.args[1].values()
		]
		self.assertEqual(batch_counts, [1, 1, 1, 1])

	def test_saving_draft_bundle_keeps_changed_and_removed_entries(self):
		item_code = make_item(
			"_Test Batch Draft Update Item",
			{
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "TST-BDU-.#####",
				"is_stock_item": 1,
			},
		).name
		batches = frappe._dict()
		for batch_id, qty in (("TST-BDU-A", 2), ("TST-BDU-B", 3), ("TST-BDU-C", 4)):
			if not frappe.db.exists("Batch", {"item": item_code, "batch_id": batch_id}):
				frappe.get_doc(
					{"doctype": "Batch", "batch_id": batch_id, "item": item_code, "company": "_Test Company"}
				).insert(ignore_permissions=True)
			batches[frappe.db.get_value("Batch", {"item": item_code, "batch_id": batch_id}, "name")] = qty

		bundle = make_serial_batch_bundle(
			{
				"item_code": item_code,
				"warehouse": "_Test Warehouse - _TC",
				"voucher_type": "Stock Entry",
				"qty": 9,
				"batches": batches,
				"type_of_transaction": "Inward",
				"do_not_submit": True,
			}
		)

		bundle = frappe.get_doc("Serial and Batch Bundle", bundle.name)
		bundle.entries[0].qty = 5
		bundle.save()
		saved_qty = frappe.get_all("Serial and Batch Entry", filters={"parent": bundle.name}, pluck="qty")
		self.assertEqual(sorted(saved_qty), [3, 4, 5])

		bundle.remove(bundle.entries[1])
		bundle.save()
		saved_qty = frappe.get_all("Serial and Batch Entry", filters={"parent": bundle.name}, pluck="qty")
		self.assertEqual(sorted(saved_qty), [4, 5])

	def test_bundle_entries_are_inserted_in_one_query(self):
		item_code = make_item(
			"_Test Serial Bulk Insert Item",
			{"has_serial_no": 1, "serial_no_series": "TEST-SER-BLK-.#####", "is_stock_item": 1},
		).name

		with patch.object(frappe.db, "bulk_insert", wraps=frappe.db.bulk_insert) as bulk_insert:
			receipt = make_stock_entry(item_code=item_code, qty=5, rate=100, target="_Test Warehouse - _TC")

		entry_inserts = [
			call for call in bulk_insert.call_args_list if call.args[0] == "Serial and Batch Entry"
		]
		self.assertEqual([len(call.args[2]) for call in entry_inserts], [5])

		bundle = receipt.items[0].serial_and_batch_bundle
		entries = frappe.get_all(
			"Serial and Batch Entry",
			filters={"parent": bundle},
			fields=["serial_no", "qty", "idx", "parenttype", "parentfield", "docstatus", "incoming_rate"],
			order_by="idx",
		)
		self.assertEqual(len(entries), 5)
		self.assertEqual(len({entry.serial_no for entry in entries}), 5)
		self.assertEqual([entry.idx for entry in entries], [1, 2, 3, 4, 5])
		for entry in entries:
			self.assertEqual(entry.qty, 1)
			self.assertEqual(entry.parenttype, "Serial and Batch Bundle")
			self.assertEqual(entry.parentfield, "entries")
			self.assertEqual(entry.docstatus, 1)
			self.assertEqual(flt(entry.incoming_rate), 100)

	def test_entry_added_to_saved_draft_bundle_is_inserted(self):
		item_code = make_item(
			"_Test Batch Draft Add Item",
			{
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "TST-BDA-.#####",
				"is_stock_item": 1,
			},
		).name
		batches = []
		for batch_id in ("TST-BDA-A", "TST-BDA-B"):
			if not frappe.db.exists("Batch", {"item": item_code, "batch_id": batch_id}):
				frappe.get_doc(
					{"doctype": "Batch", "batch_id": batch_id, "item": item_code, "company": "_Test Company"}
				).insert(ignore_permissions=True)
			batches.append(frappe.db.get_value("Batch", {"item": item_code, "batch_id": batch_id}, "name"))

		bundle = make_serial_batch_bundle(
			{
				"item_code": item_code,
				"warehouse": "_Test Warehouse - _TC",
				"voucher_type": "Stock Entry",
				"qty": 2,
				"batches": frappe._dict({batches[0]: 2}),
				"type_of_transaction": "Inward",
				"do_not_submit": True,
			}
		)

		bundle = frappe.get_doc("Serial and Batch Bundle", bundle.name)
		bundle.append("entries", {"batch_no": batches[1], "qty": 3})
		bundle.save()

		saved = frappe.get_all(
			"Serial and Batch Entry", filters={"parent": bundle.name}, fields=["batch_no", "qty"]
		)
		self.assertEqual({row.batch_no: row.qty for row in saved}, {batches[0]: 2, batches[1]: 3})

>>>>>>> 7900cf7 (test(stock): count the batch walk's queries directly)
	def test_repost_values_serial_without_later_inward_on_same_posting_datetime(self):
		item_code = make_item(
			"_Test Serial Same Posting Datetime Item",
			{"has_serial_no": 1, "serial_no_series": "TEST-SER-SPD-.#####", "is_stock_item": 1},
		).name
		warehouse = "_Test Warehouse - _TC"

		receipt = make_stock_entry(
			item_code=item_code, qty=1, rate=100, target=warehouse, posting_date=add_days(today(), -10)
		)
		serial_nos = get_serial_nos_from_bundle(receipt.items[0].serial_and_batch_bundle)
		same_time = {
			"item_code": item_code,
			"qty": 1,
			"serial_no": serial_nos,
			"use_serial_batch_fields": 1,
			"posting_date": add_days(today(), -5),
			"posting_time": "12:00:00",
		}
		issue = make_stock_entry(source=warehouse, **same_time)
		make_stock_entry(target=warehouse, rate=150, **same_time)

		make_stock_entry(
			item_code=item_code, qty=1, rate=80, target=warehouse, posting_date=add_days(today(), -7)
		)

		stock_value_difference = frappe.db.get_value(
			"Stock Ledger Entry", {"voucher_no": issue.name, "is_cancelled": 0}, "stock_value_difference"
		)
		self.assertEqual(flt(stock_value_difference, 2), -100)

	def test_serial_issued_on_posting_datetime_of_its_receipt_takes_receipt_rate(self):
		item_code = make_item(
			"_Test Serial Same Posting Datetime Receipt Item",
			{"has_serial_no": 1, "serial_no_series": "TEST-SER-SPR-.#####", "is_stock_item": 1},
		).name
		warehouse = "_Test Warehouse - _TC"
		posting = {"posting_date": add_days(today(), -5), "posting_time": "12:00:00"}

		receipt = make_stock_entry(item_code=item_code, qty=1, rate=120, target=warehouse, **posting)
		issue = make_stock_entry(
			item_code=item_code,
			qty=1,
			source=warehouse,
			serial_no=get_serial_nos_from_bundle(receipt.items[0].serial_and_batch_bundle),
			use_serial_batch_fields=1,
			**posting,
		)

		make_stock_entry(
			item_code=item_code, qty=1, rate=80, target=warehouse, posting_date=add_days(today(), -7)
		)

		stock_value_difference = frappe.db.get_value(
			"Stock Ledger Entry", {"voucher_no": issue.name, "is_cancelled": 0}, "stock_value_difference"
		)
		self.assertEqual(flt(stock_value_difference, 2), -120)

	def test_inward_outward_batch_valuation(self):
		from erpnext.stock.doctype.delivery_note.test_delivery_note import create_delivery_note
		from erpnext.stock.doctype.purchase_receipt.test_purchase_receipt import make_purchase_receipt

		batch_item_code = "New Batch No Valuation 1"
		make_item(
			batch_item_code,
			{
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "TEST-BATTCCH-VAL-.#####",
				"is_stock_item": 1,
			},
		)

		pr = make_purchase_receipt(
			item_code=batch_item_code, warehouse="_Test Warehouse - _TC", qty=10, rate=500
		)

		batch_no1 = get_batch_from_bundle(pr.items[0].serial_and_batch_bundle)

		pr = make_purchase_receipt(
			item_code=batch_item_code, warehouse="_Test Warehouse - _TC", qty=10, rate=300
		)

		batch_no2 = get_batch_from_bundle(pr.items[0].serial_and_batch_bundle)

		dn = create_delivery_note(
			item_code=batch_item_code,
			warehouse="_Test Warehouse - _TC",
			qty=10,
			rate=1500,
			batch_no=batch_no2,
		)

		stock_value_difference = frappe.db.get_value(
			"Stock Ledger Entry",
			{"voucher_no": dn.name, "is_cancelled": 0, "voucher_type": "Delivery Note"},
			"stock_value_difference",
		)

		self.assertEqual(flt(stock_value_difference, 2), -3000)

		dn = create_delivery_note(
			item_code=batch_item_code,
			warehouse="_Test Warehouse - _TC",
			qty=10,
			rate=1500,
			batch_no=batch_no1,
		)

		stock_value_difference = frappe.db.get_value(
			"Stock Ledger Entry",
			{"voucher_no": dn.name, "is_cancelled": 0, "voucher_type": "Delivery Note"},
			"stock_value_difference",
		)

		self.assertEqual(flt(stock_value_difference, 2), -5000)

	def test_old_batch_valuation(self):
		frappe.flags.ignore_serial_batch_bundle_validation = True
		frappe.flags.use_serial_and_batch_fields = True
		batch_item_code = "Old Batch Item Valuation 1"
		make_item(
			batch_item_code,
			{
				"has_batch_no": 1,
				"batch_number_series": "TEST-OLD-BAT-VAL-.#####",
				"create_new_batch": 1,
				"is_stock_item": 1,
				"valuation_method": "FIFO",
			},
		)

		batch_id = "Old Batch 1"
		if not frappe.db.exists("Batch", batch_id):
			batch_doc = frappe.get_doc(
				{
					"doctype": "Batch",
					"batch_id": batch_id,
					"item": batch_item_code,
					"use_batchwise_valuation": 0,
				}
			).insert(ignore_permissions=True)

			self.assertTrue(batch_doc.use_batchwise_valuation)
			batch_doc.db_set(
				{
					"use_batchwise_valuation": 0,
					"batch_qty": 30,
				}
			)

		stock_queue = []
		qty_after_transaction = 0
		balance_value = 0
		for qty, valuation in {10: 100, 20: 200}.items():
			stock_queue.append([qty, valuation])
			qty_after_transaction += qty
			balance_value += qty * valuation

			doc = frappe.get_doc(
				{
					"doctype": "Stock Ledger Entry",
					"posting_date": today(),
					"posting_time": nowtime(),
					"batch_no": batch_id,
					"incoming_rate": valuation,
					"qty_after_transaction": qty_after_transaction,
					"stock_value_difference": valuation * qty,
					"stock_value": balance_value,
					"balance_value": balance_value,
					"valuation_rate": balance_value / qty_after_transaction,
					"actual_qty": qty,
					"item_code": batch_item_code,
					"warehouse": "_Test Warehouse - _TC",
					"stock_queue": json.dumps(stock_queue),
					"company": "_Test Company",
				}
			)

			doc.set_posting_datetime()
			doc.flags.ignore_permissions = True
			doc.flags.ignore_mandatory = True
			doc.flags.ignore_links = True
			doc.flags.ignore_validate = True
			doc.submit()
			doc.reload()

		frappe.flags.ignore_serial_batch_bundle_validation = False
		frappe.flags.use_serial_and_batch_fields = False

		se = make_stock_entry(
			item_code=batch_item_code,
			source="_Test Warehouse - _TC",
			qty=10,
			use_serial_batch_fields=True,
			batch_no=batch_id,
		)

		sle = frappe.db.get_value(
			"Stock Ledger Entry",
			{"item_code": batch_item_code, "is_cancelled": 0, "voucher_no": se.name},
			["stock_value_difference", "stock_queue"],
			as_dict=True,
		)

		self.assertEqual(flt(sle.stock_value_difference), 1000.00 * -1)
		self.assertEqual(json.loads(sle.stock_queue), [[20, 200]])

		se = make_stock_entry(
			item_code=batch_item_code,
			target="_Test Warehouse - _TC",
			qty=10,
			rate=100,
			batch_no=batch_id,
			use_serial_batch_fields=True,
		)

		sle = frappe.db.get_value(
			"Serial and Batch Entry",
			{"parent": se.items[0].serial_and_batch_bundle, "docstatus": 1},
			["stock_value_difference", "stock_queue"],
			as_dict=True,
		)

		self.assertEqual(flt(sle.stock_value_difference), 1000.00)
		self.assertEqual(json.loads(sle.stock_queue), [[20, 200], [10, 100]])

		se = make_stock_entry(
			item_code=batch_item_code,
			target="_Test Warehouse - _TC",
			qty=10,
			rate=100,
			use_serial_batch_fields=True,
		)

		sle = frappe.db.get_value(
			"Stock Ledger Entry",
			{"item_code": batch_item_code, "is_cancelled": 0, "voucher_no": se.name},
			["stock_value_difference", "stock_queue"],
			as_dict=True,
		)

		self.assertEqual(flt(sle.stock_value_difference), 1000.00)
		self.assertEqual(json.loads(sle.stock_queue), [[20, 200], [10, 100]])

		se = make_stock_entry(
			item_code=batch_item_code,
			source="_Test Warehouse - _TC",
			qty=30,
			use_serial_batch_fields=False,
		)

		sle = frappe.db.get_value(
			"Stock Ledger Entry",
			{"item_code": batch_item_code, "is_cancelled": 0, "voucher_no": se.name},
			["stock_value_difference", "stock_queue", "stock_value"],
			as_dict=True,
		)

		self.assertEqual(flt(sle.stock_value_difference), 5000.00 * -1)
		self.assertFalse(json.loads(sle.stock_queue or "[]"))
		self.assertEqual(flt(sle.stock_value), 1000.0)

		se = make_stock_entry(
			item_code=batch_item_code,
			source="_Test Warehouse - _TC",
			qty=10,
			use_serial_batch_fields=False,
		)

		sle = frappe.db.get_value(
			"Stock Ledger Entry",
			{"item_code": batch_item_code, "is_cancelled": 0, "voucher_no": se.name},
			["stock_value_difference", "stock_queue", "stock_value"],
			as_dict=True,
		)

		self.assertEqual(flt(sle.stock_value_difference), 1000.00 * -1)
		self.assertFalse(json.loads(sle.stock_queue or "[]"))
		self.assertEqual(flt(sle.stock_value), 0.0)

	def test_old_moving_avg_item_with_without_batchwise_valuation(self):
		frappe.flags.ignore_serial_batch_bundle_validation = True
		frappe.flags.use_serial_and_batch_fields = True
		batch_item_code = "Old Batch Item Valuation 2"
		make_item(
			batch_item_code,
			{
				"has_batch_no": 1,
				"batch_number_series": "TEST-OLD2-BAT-VAL-.#####",
				"create_new_batch": 1,
				"is_stock_item": 1,
				"valuation_method": "Moving Average",
			},
		)

		non_batchwise_val_batches = [
			"TEST-OLD2-BAT-VAL-00001",
			"TEST-OLD2-BAT-VAL-00002",
			"TEST-OLD2-BAT-VAL-00003",
			"TEST-OLD2-BAT-VAL-00004",
		]

		for batch_id in non_batchwise_val_batches:
			if not frappe.db.exists("Batch", batch_id):
				batch_doc = frappe.get_doc(
					{
						"doctype": "Batch",
						"batch_id": batch_id,
						"item": batch_item_code,
						"use_batchwise_valuation": 0,
					}
				).insert(ignore_permissions=True)

				self.assertTrue(batch_doc.use_batchwise_valuation)
				batch_doc.db_set(
					{
						"use_batchwise_valuation": 0,
						"batch_qty": 20,
					}
				)

		qty_after_transaction = 0
		balance_value = 0
		i = 0
		for batch_id in non_batchwise_val_batches:
			i += 1
			qty = 20
			valuation = 100 * i
			qty_after_transaction += qty
			balance_value += qty * valuation

			doc = frappe.get_doc(
				{
					"doctype": "Stock Ledger Entry",
					"posting_date": today(),
					"posting_time": nowtime(),
					"batch_no": batch_id,
					"incoming_rate": valuation,
					"qty_after_transaction": qty_after_transaction,
					"stock_value_difference": valuation * qty,
					"stock_value": balance_value,
					"balance_value": balance_value,
					"valuation_rate": balance_value / qty_after_transaction,
					"actual_qty": qty,
					"item_code": batch_item_code,
					"warehouse": "_Test Warehouse - _TC",
					"company": "_Test Company",
				}
			)

			doc.set_posting_datetime()
			doc.flags.ignore_permissions = True
			doc.flags.ignore_mandatory = True
			doc.flags.ignore_links = True
			doc.flags.ignore_validate = True
			doc.submit()
			doc.reload()

		frappe.flags.ignore_serial_batch_bundle_validation = False
		frappe.flags.use_serial_and_batch_fields = False

		se = make_stock_entry(
			item_code=batch_item_code,
			target="_Test Warehouse - _TC",
			qty=30,
			rate=355,
			use_serial_batch_fields=True,
		)

		se = make_stock_entry(
			item_code=batch_item_code,
			source="_Test Warehouse - _TC",
			qty=70,
			use_serial_batch_fields=True,
		)

		sle = frappe.db.get_value(
			"Stock Ledger Entry",
			{"item_code": batch_item_code, "is_cancelled": 0, "voucher_no": se.name},
			["qty_after_transaction", "stock_value"],
			as_dict=True,
		)

		self.assertEqual(flt(sle.stock_value), 14000.0)
		self.assertEqual(flt(sle.qty_after_transaction), 40.0)

		se = make_stock_entry(
			item_code=batch_item_code,
			target="_Test Warehouse - _TC",
			qty=10,
			rate=200,
			use_serial_batch_fields=True,
		)

		se = make_stock_entry(
			item_code=batch_item_code,
			source="_Test Warehouse - _TC",
			qty=50,
			use_serial_batch_fields=True,
		)

		sle = frappe.db.get_value(
			"Stock Ledger Entry",
			{"item_code": batch_item_code, "is_cancelled": 0, "voucher_no": se.name},
			["qty_after_transaction", "stock_value"],
			as_dict=True,
		)

		self.assertEqual(flt(sle.stock_value), 0.0)
		self.assertEqual(flt(sle.qty_after_transaction), 0.0)

	def test_moving_avg_item_with_mixed_batchwise_valuation(self):
		"""A Moving Average item holding both batchwise and non batchwise batches.

		The non batchwise batches were consumed at the pooled warehouse rate before batch
		level valuation existed, so the sum of their stock value differences no longer
		tracks the sum of their quantities. Valuing a later outward off that drained pool
		used to hand back a negative rate, which the callers read as abs() and used to
		overdraw the warehouse, driving stock value negative.
		"""
		frappe.db.set_single_value("Stock Settings", "do_not_use_batchwise_valuation", 0)

		item_code = "Old Batch Item Mixed Valuation 1"
		make_item(
			item_code,
			{
				"has_batch_no": 1,
				"batch_number_series": "TEST-MIX-BAT-VAL-.#####",
				"create_new_batch": 1,
				"is_stock_item": 1,
				"valuation_method": "Moving Average",
			},
		)

		warehouse = "_Test Warehouse - _TC"
		non_batchwise_batch = "TEST-MIX-BAT-VAL-00001"
		batchwise_batch = "TEST-MIX-BAT-VAL-00002"

		for batch_id, use_batchwise_valuation in (
			(non_batchwise_batch, 0),
			(batchwise_batch, 1),
		):
			if not frappe.db.exists("Batch", batch_id):
				batch_doc = frappe.get_doc(
					{
						"doctype": "Batch",
						"batch_id": batch_id,
						"item": item_code,
						"use_batchwise_valuation": use_batchwise_valuation,
					}
				).insert(ignore_permissions=True)

				batch_doc.db_set("use_batchwise_valuation", use_batchwise_valuation)

		# put the flags back even if a submit raises, so they cannot leak into later tests
		previous_flags = (
			frappe.flags.ignore_serial_batch_bundle_validation,
			frappe.flags.use_serial_and_batch_fields,
		)
		frappe.flags.ignore_serial_batch_bundle_validation = True
		frappe.flags.use_serial_and_batch_fields = True

		# Legacy ledger, written the way the pre batch-level-valuation code posted it:
		#   in  20 @ 50  of the non batchwise batch  -> warehouse 20 qty / 1000
		#   in  20 @ 450 of the batchwise batch      -> warehouse 40 qty / 10000, rate 250
		#   out 20       of the non batchwise batch, priced at the pooled rate of 250
		# which leaves the non batchwise batch with a pool of -4000 value against 0 qty.
		legacy_entries = [
			(non_batchwise_batch, 20, 1000, 20, 1000),
			(batchwise_batch, 20, 9000, 40, 10000),
			(non_batchwise_batch, -20, -5000, 20, 5000),
		]

		try:
			for batch_id, qty, svd, qty_after_transaction, stock_value in legacy_entries:
				doc = frappe.get_doc(
					{
						"doctype": "Stock Ledger Entry",
						"posting_date": today(),
						"posting_time": nowtime(),
						"batch_no": batch_id,
						"incoming_rate": (svd / qty) if qty > 0 else 0,
						"qty_after_transaction": qty_after_transaction,
						"stock_value_difference": svd,
						"stock_value": stock_value,
						"balance_value": stock_value,
						"valuation_rate": stock_value / qty_after_transaction,
						"actual_qty": qty,
						"item_code": item_code,
						"warehouse": warehouse,
					}
				)

				doc.set_posting_datetime()
				doc.flags.ignore_permissions = True
				doc.flags.ignore_mandatory = True
				doc.flags.ignore_links = True
				doc.flags.ignore_validate = True
				doc.submit()
		finally:
			(
				frappe.flags.ignore_serial_batch_bundle_validation,
				frappe.flags.use_serial_and_batch_fields,
			) = previous_flags

		# Refill the drained non batchwise batch, then consume it back out.
		make_stock_entry(
			item_code=item_code,
			target=warehouse,
			qty=10,
			rate=50,
			batch_no=non_batchwise_batch,
			use_serial_batch_fields=True,
		)

		se = make_stock_entry(
			item_code=item_code,
			source=warehouse,
			qty=10,
			batch_no=non_batchwise_batch,
			use_serial_batch_fields=True,
		)

		sle = frappe.db.get_value(
			"Stock Ledger Entry",
			{"item_code": item_code, "is_cancelled": 0, "voucher_no": se.name},
			["qty_after_transaction", "stock_value", "stock_value_difference"],
			as_dict=True,
		)

		self.assertEqual(flt(sle.qty_after_transaction), 20.0)

		# The non batchwise batch is left holding a pool of -3500 against 10 qty, so its
		# own rate works out to -350. That used to be taken as abs() = 350 and the 10 units
		# drew 3500 out of the warehouse, against the 50 each they were actually bought at.
		# The drained pool is rejected now and the warehouse rate of 5500 / 30 is used.
		self.assertEqual(flt(sle.stock_value_difference, 2), -1833.33)
		self.assertEqual(flt(sle.stock_value, 2), 3666.67)
		self.assertGreaterEqual(flt(sle.stock_value), 0.0)

		# a batch is never valued at a negative rate, and the rate stored on the ledger
		# entry stays in step with the sign every reader applies to it
		bundle = frappe.db.get_value(
			"Stock Ledger Entry",
			{"item_code": item_code, "is_cancelled": 0, "voucher_no": se.name},
			"serial_and_batch_bundle",
		)

		incoming_rate = frappe.db.get_value(
			"Serial and Batch Entry",
			{"parent": bundle, "batch_no": non_batchwise_batch},
			"incoming_rate",
		)

		self.assertGreaterEqual(flt(incoming_rate), 0.0)
		self.assertEqual(flt(incoming_rate, 2), 183.33)

	def _make_legacy_sle(self, item_code, warehouse, batch_no, qty, svd, qty_after, stock_value):
		doc = frappe.get_doc(
			{
				"doctype": "Stock Ledger Entry",
				"posting_date": add_days(today(), -5),
				"posting_time": nowtime(),
				"batch_no": batch_no,
				"incoming_rate": (svd / qty) if qty > 0 else 0,
				"qty_after_transaction": qty_after,
				"stock_value_difference": svd,
				"stock_value": stock_value,
				"balance_value": stock_value,
				"valuation_rate": stock_value / qty_after,
				"actual_qty": qty,
				"item_code": item_code,
				"warehouse": warehouse,
			}
		)

		doc.set_posting_datetime()
		doc.flags.ignore_permissions = True
		doc.flags.ignore_mandatory = True
		doc.flags.ignore_links = True
		doc.flags.ignore_validate = True
		doc.submit()

	def _make_mixed_valuation_item(self, item_code, series, batches):
		frappe.db.set_single_value("Stock Settings", "do_not_use_batchwise_valuation", 0)

		make_item(
			item_code,
			{
				"has_batch_no": 1,
				"batch_number_series": series,
				"create_new_batch": 1,
				"is_stock_item": 1,
				"valuation_method": "Moving Average",
			},
		)

		for batch_id, use_batchwise_valuation in batches:
			if not frappe.db.exists("Batch", batch_id):
				batch_doc = frappe.get_doc(
					{
						"doctype": "Batch",
						"batch_id": batch_id,
						"item": item_code,
						"use_batchwise_valuation": use_batchwise_valuation,
					}
				).insert(ignore_permissions=True)

				batch_doc.db_set("use_batchwise_valuation", use_batchwise_valuation)

	def test_moving_avg_non_batchwise_batch_without_history(self):
		"""A non batchwise batch that no balance query can find any history for.

		The pool comes back empty, so the batch used to be valued at a rate of zero: the
		qty would leave the warehouse while none of the value did, quietly inflating the
		valuation rate of everything left behind. It falls back to the pooled rate now.

		Driven through BatchNoValuation directly because SerialandBatchBundle.validate
		rejects an outward for a batch with no stock before valuation is ever reached, so
		this branch is only live for reposts and legacy batch_no field entries.
		"""
		from erpnext.stock.serial_batch_bundle import BatchNoValuation
		from erpnext.stock.utils import get_combine_datetime

		item_code = "Old Batch Item Mixed Valuation 2"
		warehouse = "_Test Warehouse - _TC"
		non_batchwise_batch = "TEST-MIX2-BAT-VAL-00001"
		batchwise_batch = "TEST-MIX2-BAT-VAL-00002"

		self._make_mixed_valuation_item(
			item_code,
			"TEST-MIX2-BAT-VAL-.#####",
			[(non_batchwise_batch, 0), (batchwise_batch, 1)],
		)

		# only the batchwise batch ever receives stock, so the non batchwise one has no
		# history at all for the balance queries to pick up
		previous_flags = (
			frappe.flags.ignore_serial_batch_bundle_validation,
			frappe.flags.use_serial_and_batch_fields,
		)
		frappe.flags.ignore_serial_batch_bundle_validation = True
		frappe.flags.use_serial_and_batch_fields = True

		try:
			self._make_legacy_sle(item_code, warehouse, batchwise_batch, 20, 4000, 20, 4000)
		finally:
			(
				frappe.flags.ignore_serial_batch_bundle_validation,
				frappe.flags.use_serial_and_batch_fields,
			) = previous_flags

		sle = frappe._dict(
			{
				"item_code": item_code,
				"warehouse": warehouse,
				"company": "_Test Company",
				"actual_qty": -5,
				"posting_date": today(),
				"posting_time": nowtime(),
				"batch_nos": {non_batchwise_batch: frappe._dict({"qty": -5})},
			}
		)
		sle.posting_datetime = get_combine_datetime(sle.posting_date, sle.posting_time)

		sn_obj = BatchNoValuation(sle=sle, item_code=item_code, warehouse=warehouse)

		# the warehouse holds 20 @ 200, so the 5 units have to take value out with them
		self.assertEqual(flt(sn_obj.batch_avg_rate[non_batchwise_batch], 2), 200.0)
		self.assertEqual(flt(sn_obj.stock_value_change, 2), -1000.0)

	def test_moving_avg_non_batchwise_batch_equal_timestamp_bundles(self):
		"""Pins the valuation of two bundles posted at the very same instant.

		The bundle balance query and the stock ledger balance query disagreed on whether an
		entry sharing the outward's timestamp came before it, so one pool could have its qty
		and its value summed as of two different points in time. Telling the two apart needs
		a bundle whose creation and whose SLE's creation straddle the outward, which does
		not arise from ordinary vouchers, so this pins the equal-timestamp result rather
		than reproducing that divergence.
		"""
		item_code = "Old Batch Item Mixed Valuation 3"
		warehouse = "_Test Warehouse - _TC"
		non_batchwise_batch = "TEST-MIX3-BAT-VAL-00001"

		self._make_mixed_valuation_item(item_code, "TEST-MIX3-BAT-VAL-.#####", [(non_batchwise_batch, 0)])

		previous_flags = (
			frappe.flags.ignore_serial_batch_bundle_validation,
			frappe.flags.use_serial_and_batch_fields,
		)
		frappe.flags.ignore_serial_batch_bundle_validation = True
		frappe.flags.use_serial_and_batch_fields = True

		try:
			self._make_legacy_sle(item_code, warehouse, non_batchwise_batch, 10, 1000, 10, 1000)
		finally:
			(
				frappe.flags.ignore_serial_batch_bundle_validation,
				frappe.flags.use_serial_and_batch_fields,
			) = previous_flags

		posting_date, posting_time = today(), "10:00:00"

		make_stock_entry(
			item_code=item_code,
			target=warehouse,
			qty=10,
			rate=300,
			batch_no=non_batchwise_batch,
			posting_date=posting_date,
			posting_time=posting_time,
			use_serial_batch_fields=True,
		)

		se = make_stock_entry(
			item_code=item_code,
			source=warehouse,
			qty=10,
			batch_no=non_batchwise_batch,
			posting_date=posting_date,
			posting_time=posting_time,
			use_serial_batch_fields=True,
		)

		sle = frappe.db.get_value(
			"Stock Ledger Entry",
			{"item_code": item_code, "is_cancelled": 0, "voucher_no": se.name},
			["qty_after_transaction", "stock_value", "stock_value_difference"],
			as_dict=True,
		)

		# the inward sharing the timestamp counts, so the pool is (1000 + 3000) / 20 = 200
		self.assertEqual(flt(sle.qty_after_transaction), 10.0)
		self.assertEqual(flt(sle.stock_value_difference, 2), -2000.0)

	def test_old_serial_no_valuation(self):
		from erpnext.stock.doctype.purchase_receipt.test_purchase_receipt import make_purchase_receipt

		serial_no_item_code = "Old Serial No Item Valuation 1"
		make_item(
			serial_no_item_code,
			{
				"has_serial_no": 1,
				"serial_no_series": "TEST-SER-VALL-.#####",
				"is_stock_item": 1,
			},
		)

		make_purchase_receipt(
			item_code=serial_no_item_code, warehouse="_Test Warehouse - _TC", qty=1, rate=500
		)

		frappe.flags.ignore_serial_batch_bundle_validation = True
		frappe.flags.use_serial_and_batch_fields = True

		serial_no_id = "Old Serial No 1"
		if not frappe.db.exists("Serial No", serial_no_id):
			sn_doc = frappe.get_doc(
				{
					"doctype": "Serial No",
					"serial_no": serial_no_id,
					"item_code": serial_no_item_code,
					"company": "_Test Company",
				}
			).insert(ignore_permissions=True)

			sn_doc.db_set(
				{
					"warehouse": "_Test Warehouse - _TC",
					"purchase_rate": 100,
				}
			)

		doc = frappe.get_doc(
			{
				"doctype": "Stock Ledger Entry",
				"posting_date": today(),
				"posting_time": nowtime(),
				"serial_no": serial_no_id,
				"incoming_rate": 100,
				"qty_after_transaction": 1,
				"stock_value_difference": 100,
				"balance_value": 100,
				"valuation_rate": 100,
				"actual_qty": 1,
				"item_code": serial_no_item_code,
				"warehouse": "_Test Warehouse - _TC",
				"company": "_Test Company",
			}
		)

		doc.flags.ignore_permissions = True
		doc.flags.ignore_mandatory = True
		doc.flags.ignore_links = True
		doc.flags.ignore_validate = True
		doc.submit()

		bundle_doc = make_serial_batch_bundle(
			{
				"item_code": serial_no_item_code,
				"warehouse": "_Test Warehouse - _TC",
				"voucher_type": "Stock Entry",
				"posting_date": today(),
				"posting_time": nowtime(),
				"qty": -1,
				"serial_nos": [serial_no_id],
				"type_of_transaction": "Outward",
				"do_not_submit": True,
			}
		)

		bundle_doc.reload()
		for row in bundle_doc.entries:
			self.assertEqual(flt(row.stock_value_difference, 2), -100.00)

		frappe.flags.ignore_serial_batch_bundle_validation = False
		frappe.flags.use_serial_and_batch_fields = False

	def test_batch_not_belong_to_serial_no(self):
		from erpnext.stock.doctype.purchase_receipt.test_purchase_receipt import make_purchase_receipt

		serial_and_batch_code = "New Serial No Valuation 1"
		make_item(
			serial_and_batch_code,
			{
				"has_serial_no": 1,
				"serial_no_series": "TEST-SER-VALL-.#####",
				"is_stock_item": 1,
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "TEST-SNBAT-VAL-.#####",
			},
		)

		pr = make_purchase_receipt(
			item_code=serial_and_batch_code, warehouse="_Test Warehouse - _TC", qty=1, rate=500
		)

		serial_no = get_serial_nos_from_bundle(pr.items[0].serial_and_batch_bundle)[0]

		pr = make_purchase_receipt(
			item_code=serial_and_batch_code, warehouse="_Test Warehouse - _TC", qty=1, rate=300
		)

		batch_no = get_batch_from_bundle(pr.items[0].serial_and_batch_bundle)

		doc = frappe.get_doc(
			{
				"doctype": "Serial and Batch Bundle",
				"item_code": serial_and_batch_code,
				"warehouse": "_Test Warehouse - _TC",
				"voucher_type": "Stock Entry",
				"posting_date": today(),
				"posting_time": nowtime(),
				"qty": -1,
				"type_of_transaction": "Outward",
			}
		)

		doc.append(
			"entries",
			{
				"batch_no": batch_no,
				"serial_no": serial_no,
				"qty": -1,
			},
		)

		# Batch does not belong to serial no
		self.assertRaises(frappe.exceptions.ValidationError, doc.save)

	def test_auto_delete_draft_serial_and_batch_bundle(self):
		serial_and_batch_code = "New Serial No Auto Delete 1"
		make_item(
			serial_and_batch_code,
			{
				"has_serial_no": 1,
				"serial_no_series": "TEST-SER-VALL-.#####",
				"is_stock_item": 1,
			},
		)

		ste = make_stock_entry(
			item_code=serial_and_batch_code,
			target="_Test Warehouse - _TC",
			qty=1,
			rate=500,
			do_not_submit=True,
		)

		serial_no = "SN-TEST-AUTO-DEL"
		if not frappe.db.exists("Serial No", serial_no):
			frappe.get_doc(
				{
					"doctype": "Serial No",
					"serial_no": serial_no,
					"item_code": serial_and_batch_code,
					"company": "_Test Company",
				}
			).insert(ignore_permissions=True)

		bundle_doc = make_serial_batch_bundle(
			{
				"item_code": serial_and_batch_code,
				"warehouse": "_Test Warehouse - _TC",
				"voucher_type": "Stock Entry",
				"posting_date": ste.posting_date,
				"posting_time": ste.posting_time,
				"qty": 1,
				"serial_nos": [serial_no],
				"type_of_transaction": "Inward",
				"do_not_submit": True,
			}
		)

		bundle_doc.reload()
		ste.items[0].serial_and_batch_bundle = bundle_doc.name
		ste.save()
		ste.reload()

		ste.delete()
		self.assertFalse(frappe.db.exists("Serial and Batch Bundle", bundle_doc.name))

	def test_serial_and_batch_bundle_company(self):
		from erpnext.stock.doctype.purchase_receipt.test_purchase_receipt import make_purchase_receipt

		item = make_item(
			"Test Serial and Batch Bundle Company Item",
			properties={
				"has_serial_no": 1,
				"serial_no_series": "TT-SER-VAL-.#####",
			},
		).name

		pr = make_purchase_receipt(
			item_code=item,
			warehouse="_Test Warehouse - _TC",
			qty=3,
			rate=500,
			do_not_submit=True,
		)

		entries = []
		for serial_no in ["TT-SER-VAL-00001", "TT-SER-VAL-00002", "TT-SER-VAL-00003"]:
			entries.append(frappe._dict({"serial_no": serial_no, "qty": 1}))

			if not frappe.db.exists("Serial No", serial_no):
				frappe.get_doc(
					{
						"doctype": "Serial No",
						"serial_no": serial_no,
						"item_code": item,
					}
				).insert(ignore_permissions=True)

		item_row = pr.items[0]
		item_row.type_of_transaction = "Inward"
		item_row.is_rejected = 0
		sn_doc = add_serial_batch_ledgers(entries, item_row, pr, "_Test Warehouse - _TC")
		self.assertEqual(sn_doc.company, "_Test Company")

		pr.company = "_Test Company 1"
		for fieldname in ("serial_and_batch_bundle", "rejected_serial_and_batch_bundle"):
			item_row.serial_and_batch_bundle = None
			item_row.rejected_serial_and_batch_bundle = None
			item_row.set(fieldname, sn_doc.name)

			with self.subTest(fieldname=fieldname):
				with self.assertRaisesRegex(
					frappe.ValidationError,
					"Company _Test Company 1 does not match with the company _Test Company",
				):
					pr.validate_warehouse_of_sabb()

	def test_auto_cancel_serial_and_batch(self):
		item_code = make_item(
			properties={"has_serial_no": 1, "serial_no_series": "ATC-TT-SER-VAL-.#####"}
		).name

		se = make_stock_entry(
			item_code=item_code,
			target="_Test Warehouse - _TC",
			qty=5,
			rate=500,
		)

		bundle = se.items[0].serial_and_batch_bundle
		docstatus = frappe.db.get_value("Serial and Batch Bundle", bundle, "docstatus")
		self.assertEqual(docstatus, 1)

		se.cancel()
		docstatus = frappe.db.get_value("Serial and Batch Bundle", bundle, "docstatus")
		self.assertEqual(docstatus, 2)

	def test_submitted_bundle_entries_cannot_be_mutated(self):
		# A submitted Serial and Batch Bundle is the immutable source of truth for the stock
		# ledger, live batch availability and repost/valuation replay. update_serial_batch_no_ledgers
		# (which the whitelisted add_serial_batch_ledgers delegates to for an existing bundle) must
		# refuse to rebuild -- and thereby inflate -- the quantities of an already submitted bundle.
		from erpnext.stock.doctype.serial_and_batch_bundle.serial_and_batch_bundle import (
			update_serial_batch_no_ledgers,
		)

		item_code = make_item(
			properties={
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "TAMPER-SBB-.#####",
			}
		).name

		se = make_stock_entry(
			item_code=item_code,
			target="_Test Warehouse - _TC",
			qty=10,
			rate=100,
		)

		bundle = se.items[0].serial_and_batch_bundle
		self.assertEqual(frappe.db.get_value("Serial and Batch Bundle", bundle, "docstatus"), 1)

		original = frappe.db.get_value(
			"Serial and Batch Entry", {"parent": bundle}, ["name", "batch_no", "qty"], as_dict=True
		)
		self.assertEqual(original.qty, 10)

		# Attempt to forge the submitted bundle: keep the same batch but inflate qty. The guard
		# fires immediately after the bundle is loaded (docstatus check), so child_row / parent_doc
		# only need the minimal fields the function reads.
		tampered_entries = [{"batch_no": original.batch_no, "qty": 1000}]
		child_row = frappe._dict({"name": se.items[0].name})
		parent_doc = frappe._dict({"posting_date": today(), "posting_time": nowtime()})

		self.assertRaises(
			frappe.ValidationError,
			update_serial_batch_no_ledgers,
			bundle,
			tampered_entries,
			child_row,
			parent_doc,
		)

		# The on-disk quantity must be untouched by the rejected mutation attempt.
		self.assertEqual(
			frappe.db.get_value("Serial and Batch Entry", original.name, "qty"),
			10,
		)

	def test_batch_duplicate_entry(self):
		item_code = make_item(properties={"has_batch_no": 1}).name

		batch_id = "TEST-BATTCCH-VAL-00001"
		batch_nos = [{"batch_no": batch_id, "qty": 1}]

		make_batch_nos(item_code, batch_nos)
		self.assertTrue(frappe.db.exists("Batch", batch_id))
		batch = frappe.db.get_value(
			"Batch",
			batch_id,
			["use_batchwise_valuation", "item_name", "stock_uom", "manufacturing_date"],
			as_dict=True,
		)
		item_details = frappe.db.get_value("Item", item_code, ["item_name", "stock_uom"], as_dict=True)
		self.assertEqual(batch.use_batchwise_valuation, 1)
		self.assertEqual(batch.item_name, item_details.item_name)
		self.assertEqual(batch.stock_uom, item_details.stock_uom)
		self.assertIsNone(batch.manufacturing_date)

		batch_id = "TEST-BATTCCH-VAL-00001"
		batch_nos = [{"batch_no": batch_id, "qty": 1}]

		# Shouldn't throw duplicate entry error
		make_batch_nos(item_code, batch_nos)
		self.assertTrue(frappe.db.exists("Batch", batch_id))

	def test_serial_no_duplicate_entry(self):
		item_code = make_item(properties={"has_serial_no": 1}).name

		serial_no_id = "TEST-SNID-VAL-00001"
		serial_nos = [{"serial_no": serial_no_id, "qty": 1}]

		make_serial_nos(item_code, serial_nos)
		self.assertTrue(frappe.db.exists("Serial No", serial_no_id))

		serial_no_id = "TEST-SNID-VAL-00001"
		serial_nos = [{"batch_no": serial_no_id, "qty": 1}]

		# Shouldn't throw duplicate entry error
		make_serial_nos(item_code, serial_nos)
		self.assertTrue(frappe.db.exists("Serial No", serial_no_id))

	@change_settings("Stock Settings", {"auto_create_serial_and_batch_bundle_for_outward": 1})
	def test_duplicate_serial_and_batch_bundle(self):
		from erpnext.stock.doctype.purchase_receipt.test_purchase_receipt import make_purchase_receipt

		item_code = make_item(properties={"is_stock_item": 1, "has_serial_no": 1}).name

		serial_no = f"{item_code}-001"
		serial_nos = [{"serial_no": serial_no, "qty": 1}]
		make_serial_nos(item_code, serial_nos)

		pr1 = make_purchase_receipt(item=item_code, qty=1, rate=500, serial_no=[serial_no])
		pr2 = make_purchase_receipt(item=item_code, qty=1, rate=500, do_not_save=True)

		pr1.reload()
		pr2.items[0].serial_and_batch_bundle = pr1.items[0].serial_and_batch_bundle

		self.assertRaises(frappe.exceptions.ValidationError, pr2.save)

	def test_serial_no_valuation_for_legacy_ledgers(self):
		sn_item = make_item(
			"Test Serial No Valuation for Legacy Ledgers",
			properties={"has_serial_no": 1, "serial_no_series": "SNN-TSNVL-.#####"},
		).name

		serial_nos = []
		for serial_no in [f"{sn_item}-0001", f"{sn_item}-0002"]:
			if not frappe.db.exists("Serial No", serial_no):
				sn_doc = frappe.get_doc(
					{
						"doctype": "Serial No",
						"serial_no": serial_no,
						"item_code": sn_item,
					}
				).insert(ignore_permissions=True)
				serial_nos.append(serial_no)

		frappe.flags.ignore_serial_batch_bundle_validation = True

		qty_after_transaction = 0.0
		stock_value = 0.0
		for row in [{"qty": 2, "rate": 100}, {"qty": -2, "rate": 100}, {"qty": 2, "rate": 200}]:
			row = frappe._dict(row)
			qty_after_transaction += row.qty
			stock_value += row.rate * row.qty

			doc = frappe.get_doc(
				{
					"doctype": "Stock Ledger Entry",
					"posting_date": today(),
					"posting_time": nowtime(),
					"incoming_rate": row.rate if row.qty > 0 else 0,
					"qty_after_transaction": qty_after_transaction,
					"stock_value_difference": row.rate * row.qty,
					"stock_value": stock_value,
					"valuation_rate": row.rate,
					"actual_qty": row.qty,
					"item_code": sn_item,
					"warehouse": "_Test Warehouse - _TC",
					"serial_no": "\n".join(serial_nos),
					"company": "_Test Company",
				}
			)
			doc.set_posting_datetime()
			doc.flags.ignore_permissions = True
			doc.flags.ignore_mandatory = True
			doc.flags.ignore_links = True
			doc.flags.ignore_validate = True
			doc.submit()

			for sn in serial_nos:
				sn_doc = frappe.get_doc("Serial No", sn)
				if row.qty > 0:
					sn_doc.db_set("warehouse", "_Test Warehouse - _TC")
				else:
					sn_doc.db_set("warehouse", "")

		frappe.flags.ignore_serial_batch_bundle_validation = False

		se = make_stock_entry(
			item_code=sn_item,
			qty=2,
			source="_Test Warehouse - _TC",
			serial_no="\n".join(serial_nos),
			use_serial_batch_fields=True,
			do_not_submit=True,
		)

		se.save()
		se.submit()

		stock_value_difference = frappe.db.get_value(
			"Stock Ledger Entry",
			{"voucher_no": se.name, "is_cancelled": 0, "voucher_type": "Stock Entry"},
			"stock_value_difference",
		)

		self.assertEqual(flt(stock_value_difference, 2), 400.0 * -1)

		se = make_stock_entry(
			item_code=sn_item,
			qty=1,
			rate=353,
			target="_Test Warehouse - _TC",
		)

		serial_no = get_serial_nos_from_bundle(se.items[0].serial_and_batch_bundle)[0]

		se = make_stock_entry(
			item_code=sn_item,
			qty=1,
			source="_Test Warehouse - _TC",
			serial_no=serial_no,
			use_serial_batch_fields=True,
		)

		stock_value_difference = frappe.db.get_value(
			"Stock Ledger Entry",
			{"voucher_no": se.name, "is_cancelled": 0, "voucher_type": "Stock Entry"},
			"stock_value_difference",
		)

		self.assertEqual(flt(stock_value_difference, 2), 353.0 * -1)

	def test_pick_serial_nos_for_batch_item(self):
		item_code = make_item(
			"Test Pick Serial Nos for Batch Item 1",
			properties={
				"is_stock_item": 1,
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "PSNBI-TSNVL-.#####",
				"has_serial_no": 1,
				"serial_no_series": "SN-PSNBI-TSNVL-.#####",
			},
		).name

		se = make_stock_entry(
			item_code=item_code,
			qty=10,
			target="_Test Warehouse - _TC",
			rate=500,
		)

		batch1 = get_batch_from_bundle(se.items[0].serial_and_batch_bundle)
		serial_nos1 = get_serial_nos_from_bundle(se.items[0].serial_and_batch_bundle)

		se = make_stock_entry(
			item_code=item_code,
			qty=10,
			target="_Test Warehouse - _TC",
			rate=500,
		)

		batch2 = get_batch_from_bundle(se.items[0].serial_and_batch_bundle)
		serial_nos2 = get_serial_nos_from_bundle(se.items[0].serial_and_batch_bundle)

		se = make_stock_entry(
			item_code=item_code,
			qty=10,
			source="_Test Warehouse - _TC",
			use_serial_batch_fields=True,
			batch_no=batch2,
		)

		serial_nos = get_serial_nos_from_bundle(se.items[0].serial_and_batch_bundle)
		self.assertEqual(serial_nos, serial_nos2)

		se = make_stock_entry(
			item_code=item_code,
			qty=10,
			source="_Test Warehouse - _TC",
			use_serial_batch_fields=True,
			batch_no=batch1,
		)

		serial_nos = get_serial_nos_from_bundle(se.items[0].serial_and_batch_bundle)
		self.assertEqual(serial_nos, serial_nos1)

	def test_auto_create_serial_and_batch_bundle_for_outward_for_batch_item(self):
		item_code = make_item(
			"Test Auto Create Batch Bundle for Outward 1",
			properties={
				"is_stock_item": 1,
				"has_batch_no": 1,
				"batch_number_series": "ACSBBO-TACSB-.#####",
			},
		).name

		if not frappe.db.exists("Batch", "ACSBBO-TACSB-00001"):
			frappe.get_doc(
				{
					"doctype": "Batch",
					"batch_id": "ACSBBO-TACSB-00001",
					"item": item_code,
					"company": "_Test Company",
				}
			).insert(ignore_permissions=True)

		make_stock_entry(
			item_code=item_code,
			qty=10,
			target="_Test Warehouse - _TC",
			rate=500,
			use_serial_batch_fields=True,
			batch_no="ACSBBO-TACSB-00001",
		)

		dispatch = make_stock_entry(
			item_code=item_code,
			qty=10,
			target="_Test Warehouse - _TC",
			rate=500,
			do_not_submit=True,
		)

		original_value = frappe.db.get_single_value(
			"Stock Settings", "auto_create_serial_and_batch_bundle_for_outward"
		)

		frappe.db.set_single_value("Stock Settings", "auto_create_serial_and_batch_bundle_for_outward", 0)
		self.assertRaises(frappe.ValidationError, dispatch.submit)

		frappe.db.set_single_value("Stock Settings", "auto_create_serial_and_batch_bundle_for_outward", 1)
		dispatch.submit()

		frappe.db.set_single_value(
			"Stock Settings", "auto_create_serial_and_batch_bundle_for_outward", original_value
		)

	def test_voucher_detail_no(self):
		item_code = make_item(
			"Test Voucher Detail No 1",
			properties={
				"is_stock_item": 1,
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "TST-VDN-.#####",
			},
		).name

		se = make_stock_entry(
			item_code=item_code,
			qty=10,
			target="_Test Warehouse - _TC",
			rate=500,
			use_serial_batch_fields=True,
			do_not_submit=True,
		)

		if not frappe.db.exists("Batch", "TST-ACSBBO-TACSB-00001"):
			frappe.get_doc(
				{
					"doctype": "Batch",
					"batch_id": "TST-ACSBBO-TACSB-00001",
					"item": item_code,
					"company": "_Test Company",
				}
			).insert(ignore_permissions=True)

		bundle_doc = make_serial_batch_bundle(
			{
				"item_code": item_code,
				"warehouse": "_Test Warehouse - _TC",
				"voucher_type": "Stock Entry",
				"posting_date": today(),
				"posting_time": nowtime(),
				"qty": 10,
				"batches": frappe._dict({"TST-ACSBBO-TACSB-00001": 10}),
				"type_of_transaction": "Inward",
				"do_not_submit": True,
			}
		)

		se.append(
			"items",
			{
				"item_code": item_code,
				"t_warehouse": "_Test Warehouse - _TC",
				"stock_uom": "Nos",
				"stock_qty": 10,
				"conversion_factor": 1,
				"uom": "Nos",
				"basic_rate": 500,
				"qty": 10,
				"use_serial_batch_fields": 0,
				"serial_and_batch_bundle": bundle_doc.name,
			},
		)

		se.save()

		bundle_doc = frappe.get_doc("Serial and Batch Bundle", bundle_doc.name)
		self.assertEqual(bundle_doc.voucher_detail_no, se.items[1].name)

		se.remove(se.items[1])
		se.save()
		self.assertTrue(len(se.items) == 1)
		se.submit()

		bundle_doc.reload()
		self.assertTrue(bundle_doc.docstatus == 0)
		self.assertRaises(frappe.ValidationError, bundle_doc.submit)

	@change_settings("Stock Settings", {"do_not_use_batchwise_valuation": 0})
	def test_amended_material_receipt_rate_after_batch_selection(self):
		warehouse = "_Test Warehouse - _TC"
		for valuation_method in ("FIFO", "Moving Average"):
			with self.subTest(valuation_method=valuation_method):
				item = make_item(
					properties={
						"is_stock_item": 1,
						"has_batch_no": 1,
						"stock_uom": "Nos",
						"valuation_method": valuation_method,
					}
				)
				batches = [
					frappe.get_doc(
						{"doctype": "Batch", "item": item.name, "batch_id": f"{item.name}-{index}"}
					)
					.insert()
					.name
					for index in range(2)
				]
				for index, (batch, qty) in enumerate(((batches[0], 10), (batches[1], 10), (batches[0], 5))):
					receipt = make_stock_entry(
						item_code=item.name,
						company="_Test Company",
						to_warehouse=warehouse,
						qty=qty,
						rate=10,
						batch_no=batch,
						posting_date=add_days(today(), index - 2),
						posting_time="10:00:00",
					)

				receipt.cancel()
				amended = frappe.copy_doc(receipt, ignore_no_copy=False)
				amended.amended_from = receipt.name
				amended.docstatus = 0
				row = amended.items[0]
				row.batch_no = None
				row.serial_and_batch_bundle = None
				row.use_serial_batch_fields = 0

				# The selector returns an unpriced bundle and copies its rate to the receipt row.
				bundle = add_serial_batch_ledgers(
					[{"batch_no": batches[1], "qty": 5}],
					row.as_dict(),
					amended.as_dict(),
					warehouse,
				)
				row.serial_and_batch_bundle = bundle.name
				row.basic_rate = bundle.avg_rate
				amended.insert()
				self.assertEqual(row.basic_rate, 10)
				self.assertEqual(row.basic_amount, 50)

				amended.submit()
				ledger = frappe.get_doc("Stock Ledger Entry", {"voucher_no": amended.name, "is_cancelled": 0})
				self.assertEqual(ledger.incoming_rate, 10)
				self.assertEqual(ledger.stock_value_difference, 50)
				self.assertEqual(ledger.stock_value, 250)

	def test_stock_queue_for_return_entry_with_non_batchwise_valuation(self):
		from erpnext.controllers.sales_and_purchase_return import make_return_doc
		from erpnext.stock.doctype.purchase_receipt.test_purchase_receipt import make_purchase_receipt

		batch_item_code = "Old Batch Return Queue Test"
		make_item(
			batch_item_code,
			{
				"has_batch_no": 1,
				"batch_number_series": "TEST-RET-Q-.#####",
				"create_new_batch": 1,
				"is_stock_item": 1,
				"valuation_method": "FIFO",
			},
		)

		batch_id = "Old Batch Return Queue 1"
		if not frappe.db.exists("Batch", batch_id):
			batch_doc = frappe.get_doc(
				{
					"doctype": "Batch",
					"batch_id": batch_id,
					"item": batch_item_code,
					"use_batchwise_valuation": 0,
				}
			).insert(ignore_permissions=True)

			batch_doc.db_set(
				{
					"use_batchwise_valuation": 0,
					"batch_qty": 0,
				}
			)

		# Create initial stock with FIFO queue: [[10, 100], [20, 200]]
		make_stock_entry(
			item_code=batch_item_code,
			target="_Test Warehouse - _TC",
			qty=10,
			rate=100,
			batch_no=batch_id,
			use_serial_batch_fields=True,
		)

		make_stock_entry(
			item_code=batch_item_code,
			target="_Test Warehouse - _TC",
			qty=20,
			rate=200,
			batch_no=batch_id,
			use_serial_batch_fields=True,
		)

		# Purchase Receipt: inward 5 @ 300
		pr = make_purchase_receipt(
			item_code=batch_item_code,
			warehouse="_Test Warehouse - _TC",
			qty=5,
			rate=300,
			batch_no=batch_id,
			use_serial_batch_fields=True,
		)

		sle = frappe.db.get_value(
			"Stock Ledger Entry",
			{"item_code": batch_item_code, "is_cancelled": 0, "voucher_no": pr.name},
			["stock_queue"],
			as_dict=True,
		)

		# Stock queue should now be [[10, 100], [20, 200], [5, 300]]
		self.assertEqual(json.loads(sle.stock_queue), [[10, 100], [20, 200], [5, 300]])

		# Purchase Return: return 5 against the PR
		return_pr = make_return_doc("Purchase Receipt", pr.name)
		return_pr.submit()

		return_sle = frappe.db.get_value(
			"Stock Ledger Entry",
			{"item_code": batch_item_code, "is_cancelled": 0, "voucher_no": return_pr.name},
			["stock_queue"],
			as_dict=True,
		)

		self.assertEqual(json.loads(return_sle.stock_queue), [[10, 100], [20, 200]])

	def test_reference_voucher_on_cancel(self):
		"""
		When a source document is cancelled, the reference voucher field
		in the respective serial or batch document should be nullified.
		"""

		item_code = make_item(
			"Serial Item",
			properties={
				"is_stock_item": 1,
				"has_serial_no": 1,
				"serial_no_series": "SERIAL.#####",
			},
		).name

		se = make_stock_entry(
			item_code=item_code,
			qty=1,
			target="_Test Warehouse - _TC",
		)
		serial_no = get_serial_nos_from_bundle(se.items[0].serial_and_batch_bundle)[0]
		self.assertEqual(frappe.get_value("Serial No", serial_no, "purchase_document_no"), se.name)

		se.cancel()
		self.assertIsNone(frappe.get_value("Serial No", serial_no, "purchase_document_no"))

		se1 = frappe.copy_doc(se, ignore_no_copy=False)
		se1.items[0].serial_no = serial_no
		se1.submit()

		self.assertEqual(frappe.get_value("Serial No", serial_no, "purchase_document_no"), se1.name)

	def _assert_legacy_return_valuation(self, item_code, props, batch_no=None):
		"""Return against a legacy serial/batch receipt (no Serial and Batch Bundle) must value outgoing stock from the original ledger rate."""
		from erpnext.controllers.sales_and_purchase_return import make_return_doc
		from erpnext.stock.doctype.purchase_receipt.test_purchase_receipt import make_purchase_receipt

		make_item(item_code, props)
		if batch_no and not frappe.db.exists("Batch", batch_no):
			frappe.get_doc({"doctype": "Batch", "batch_id": batch_no, "item": item_code}).insert()

		pr = make_purchase_receipt(
			item_code=item_code, qty=10, rate=100, batch_no=batch_no, use_serial_batch_fields=True
		)

		# Simulate a receipt migrated from an older version: serial nos / batch tracked via the
		# deprecated fields on the Stock Ledger Entry, with no Serial and Batch Bundle.
		serial_nos = []
		for row in pr.items:
			if row.serial_and_batch_bundle:
				serial_nos = frappe.get_all(
					"Serial and Batch Entry",
					filters={"parent": row.serial_and_batch_bundle},
					pluck="serial_no",
				)
				frappe.db.delete("Serial and Batch Bundle", {"name": row.serial_and_batch_bundle})
				frappe.db.set_value("Purchase Receipt Item", row.name, "serial_and_batch_bundle", None)

		serial_nos = [sn for sn in serial_nos if sn]
		legacy = {"serial_and_batch_bundle": None}
		if batch_no:
			legacy["batch_no"] = batch_no
		if serial_nos:
			legacy["serial_no"] = "\n".join(serial_nos)
		for sle in frappe.get_all("Stock Ledger Entry", filters={"voucher_no": pr.name}, pluck="name"):
			frappe.db.set_value("Stock Ledger Entry", sle, legacy)

		rt = make_return_doc("Purchase Receipt", pr.name)
		rt.items[0].qty = -4
		rt.items[0].received_qty = -4
		rt.items[0].use_serial_batch_fields = 1
		if batch_no:
			rt.items[0].batch_no = batch_no
		if serial_nos:
			rt.items[0].serial_no = "\n".join(serial_nos[:4])
		rt.submit()

		difference_in_stock_value = frappe.db.get_value(
			"Stock Ledger Entry",
			{"voucher_no": rt.name, "is_cancelled": 0, "voucher_type": "Purchase Receipt"},
			"stock_value_difference",
		)
		# 4 units returned at the original ledger rate of 100 -> -400 (must not be zero)
		self.assertEqual(flt(difference_in_stock_value, 2), -400.0)

	def test_return_valuation_for_legacy_batch_without_bundle(self):
		self._assert_legacy_return_valuation(
			"Test Legacy Batch Return Valuation",
			{
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "LBRV-.#####",
				"is_stock_item": 1,
			},
			batch_no="LBRV-BATCH-0001",
		)

	def test_return_valuation_for_legacy_serial_without_bundle(self):
		self._assert_legacy_return_valuation(
			"Test Legacy Serial Return Valuation",
			{"has_serial_no": 1, "serial_no_series": "LSRV-.#####", "is_stock_item": 1},
		)

	def test_return_valuation_for_legacy_serial_and_batch_without_bundle(self):
		self._assert_legacy_return_valuation(
			"Test Legacy Serial Batch Return Valuation",
			{
				"has_serial_no": 1,
				"serial_no_series": "LSBRV-.#####",
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "LSBRVB-.#####",
				"is_stock_item": 1,
			},
			batch_no="LSBRV-BATCH-0001",
		)

	def test_repost_keeps_zero_rate_of_returned_serial(self):
		from erpnext.stock.doctype.delivery_note.delivery_note import make_sales_return
		from erpnext.stock.doctype.delivery_note.test_delivery_note import create_delivery_note

		item_code = make_item(
			"_Test Zero Rate Serial Return Item",
			{"has_serial_no": 1, "serial_no_series": "TEST-SER-ZRR-.#####", "is_stock_item": 1},
		).name
		warehouse = "_Test Warehouse - _TC"

		free_receipt = make_stock_entry(
			item_code=item_code,
			qty=1,
			rate=0,
			target=warehouse,
			posting_date=add_days(today(), -10),
			do_not_save=True,
		)
		free_receipt.items[0].allow_zero_valuation_rate = 1
		free_receipt.submit()
		free_receipt.reload()
		paid_receipt = make_stock_entry(
			item_code=item_code, qty=1, rate=100, target=warehouse, posting_date=add_days(today(), -10)
		)
		free_serial_no = get_serial_nos_from_bundle(free_receipt.items[0].serial_and_batch_bundle)[0]
		paid_serial_no = get_serial_nos_from_bundle(paid_receipt.items[0].serial_and_batch_bundle)[0]

		delivery_note = create_delivery_note(
			item_code=item_code,
			qty=2,
			warehouse=warehouse,
			serial_no="\n".join([free_serial_no, paid_serial_no]),
			use_serial_batch_fields=1,
			posting_date=add_days(today(), -5),
		)
		sales_return = make_sales_return(delivery_note.name)
		sales_return.set_posting_time = 1
		sales_return.posting_date = add_days(today(), -4)
		sales_return.items[0].serial_and_batch_bundle = None
		sales_return.items[0].use_serial_batch_fields = 1
		sales_return.items[0].serial_no = "\n".join([paid_serial_no, free_serial_no])
		sales_return.submit()

		make_stock_entry(
			item_code=item_code, qty=1, rate=50, target=warehouse, posting_date=add_days(today(), -8)
		)

		stock_value_difference = frappe.db.get_value(
			"Stock Ledger Entry",
			{"voucher_no": sales_return.name, "is_cancelled": 0},
			"stock_value_difference",
		)
		self.assertEqual(flt(stock_value_difference, 2), 100)

	def _setup_negative_batch_item(self, item_code, batches):
		make_item(item_code, properties={"is_stock_item": 1, "has_batch_no": 1})
		for batch_no in batches:
			if not frappe.db.exists("Batch", batch_no):
				frappe.get_doc(
					{"doctype": "Batch", "batch_id": batch_no, "item": item_code, "company": "_Test Company"}
				).insert(ignore_permissions=True)

	def _allow_negative_stock_temporarily(self):
		for field in ("allow_negative_stock", "allow_negative_stock_for_batch"):
			original = frappe.db.get_single_value("Stock Settings", field)
			frappe.db.set_single_value("Stock Settings", field, 1)
			self.addCleanup(frappe.db.set_single_value, "Stock Settings", field, original)

	def _disable_negative_stock(self):
		frappe.db.set_single_value("Stock Settings", "allow_negative_stock", 0)
		frappe.db.set_single_value("Stock Settings", "allow_negative_stock_for_batch", 0)

	def test_historical_negative_batch_stock_does_not_block_outward(self):
		from unittest.mock import patch

		from erpnext.stock.doctype.serial_and_batch_bundle.serial_and_batch_bundle import (
			BatchNegativeStockError,
			SerialandBatchBundle,
		)

		item_code = "Test Hist Neg Batch Item"
		ballast_batch, batch_no = "THNB-BALLAST-001", "THNB-BATCH-001"
		self._setup_negative_batch_item(item_code, [ballast_batch, batch_no])
		warehouse = "_Test Warehouse - _TC"

		self._allow_negative_stock_temporarily()
		make_stock_entry(
			item_code=item_code,
			qty=1000,
			rate=100,
			target=warehouse,
			use_serial_batch_fields=True,
			batch_no=ballast_batch,
			posting_date=add_days(today(), -730),
			posting_time="10:00:00",
		)
		make_stock_entry(
			item_code=item_code,
			qty=100,
			rate=100,
			target=warehouse,
			use_serial_batch_fields=True,
			batch_no=batch_no,
			posting_date=add_days(today(), -365),
			posting_time="10:00:00",
		)
		with patch.object(SerialandBatchBundle, "validate_negative_batch"):
			make_stock_entry(
				item_code=item_code,
				qty=5,
				source=warehouse,
				use_serial_batch_fields=True,
				batch_no=batch_no,
				posting_date=add_days(today(), -730),
				posting_time="11:00:00",
			)
		self._disable_negative_stock()

		make_stock_entry(
			item_code=item_code,
			qty=10,
			source=warehouse,
			use_serial_batch_fields=True,
			batch_no=batch_no,
		)

		outward = make_stock_entry(
			item_code=item_code,
			qty=200,
			source=warehouse,
			use_serial_batch_fields=True,
			batch_no=batch_no,
			do_not_submit=True,
		)
		self.assertRaises(BatchNegativeStockError, outward.submit)

	def test_backdated_outward_cannot_make_future_batch_stock_negative(self):
		from erpnext.stock.stock_ledger import NegativeStockError

		item_code = "Test Future Neg Batch Item"
		ballast_batch, batch_no = "TFNB-BALLAST-001", "TFNB-BATCH-001"
		self._setup_negative_batch_item(item_code, [ballast_batch, batch_no])
		warehouse = "_Test Warehouse - _TC"

		make_stock_entry(
			item_code=item_code,
			qty=1000,
			rate=100,
			target=warehouse,
			use_serial_batch_fields=True,
			batch_no=ballast_batch,
			posting_date=add_days(today(), -365),
			posting_time="10:00:00",
		)
		make_stock_entry(
			item_code=item_code,
			qty=100,
			rate=100,
			target=warehouse,
			use_serial_batch_fields=True,
			batch_no=batch_no,
			posting_date=add_days(today(), -365),
			posting_time="11:00:00",
		)
		make_stock_entry(
			item_code=item_code,
			qty=90,
			source=warehouse,
			use_serial_batch_fields=True,
			batch_no=batch_no,
			posting_date=add_days(today(), -180),
			posting_time="10:00:00",
		)
		make_stock_entry(
			item_code=item_code,
			qty=60,
			rate=100,
			target=warehouse,
			use_serial_batch_fields=True,
			batch_no=batch_no,
			posting_date=add_days(today(), -30),
			posting_time="10:00:00",
		)

		make_stock_entry(
			item_code=item_code,
			qty=5,
			source=warehouse,
			use_serial_batch_fields=True,
			batch_no=batch_no,
			posting_date=add_days(today(), -240),
			posting_time="10:00:00",
		)

		backdated = make_stock_entry(
			item_code=item_code,
			qty=50,
			source=warehouse,
			use_serial_batch_fields=True,
			batch_no=batch_no,
			posting_date=add_days(today(), -240),
			posting_time="11:00:00",
			do_not_submit=True,
		)
		self.assertRaises(NegativeStockError, backdated.submit)

	def test_cancelling_backdated_inward_cannot_make_future_batch_stock_negative(self):
		from erpnext.stock.stock_ledger import NegativeStockError

		item_code = "Test Cancel Inward Neg Batch Item"
		ballast_batch, batch_no = "TCINB-BALLAST-001", "TCINB-BATCH-001"
		self._setup_negative_batch_item(item_code, [ballast_batch, batch_no])
		warehouse = "_Test Warehouse - _TC"

		def make_entry(batch, qty, days, is_inward=True):
			return make_stock_entry(
				item_code=item_code,
				qty=qty,
				rate=100,
				target=warehouse if is_inward else None,
				source=None if is_inward else warehouse,
				use_serial_batch_fields=True,
				batch_no=batch,
				posting_date=add_days(today(), days),
				posting_time="10:00:00",
			)

		make_entry(ballast_batch, 1000, -10)
		make_entry(batch_no, 12, -10)
		backdated = make_entry(batch_no, 3, -6)
		make_entry(batch_no, 15, -4, is_inward=False)
		make_entry(batch_no, 20, -1)

		# the batch ends at 20, but the issue would go to -3 without the backdated receipt
		self.assertRaises(NegativeStockError, backdated.cancel)

	def _make_batch_entry(self, item_code, batch_no, qty, days, posting_time, is_inward=True):
		return make_stock_entry(
			item_code=item_code,
			qty=qty,
			rate=100,
			target="_Test Warehouse - _TC" if is_inward else None,
			source=None if is_inward else "_Test Warehouse - _TC",
			use_serial_batch_fields=True,
			batch_no=batch_no,
			posting_date=add_days(today(), days),
			posting_time=posting_time,
		)

	def _make_batch_repack(self, item_code, batch_no, days, posting_time):
		"""Take 10 of the batch out and put 10 of it back."""
		row = {
			"item_code": item_code,
			"qty": 10,
			"basic_rate": 100,
			"batch_no": batch_no,
			"use_serial_batch_fields": 1,
		}
		return frappe.get_doc(
			{
				"doctype": "Stock Entry",
				"purpose": "Repack",
				"stock_entry_type": "Repack",
				"company": "_Test Company",
				"set_posting_time": 1,
				"posting_date": add_days(today(), days),
				"posting_time": posting_time,
				"items": [
					{**row, "s_warehouse": "_Test Warehouse - _TC"},
					{**row, "t_warehouse": "_Test Warehouse - _TC", "is_finished_item": 1},
				],
			}
		).submit()

	def test_backdated_repack_of_a_batch_into_itself(self):
		item_code = "Test Backdated Batch Repack Item"
		ballast_batch, batch_no = self._setup_negative_batch_item(
			item_code, ["TBBR-BALLAST-001", "TBBR-BATCH-001"]
		)
		self._make_batch_entry(item_code, ballast_batch, 100, -10, "09:00:00")
		self._make_batch_entry(item_code, batch_no, 10, -3, "10:00:00")
		self._make_batch_entry(item_code, batch_no, 5, -2, "10:00:00")
		self._make_batch_entry(item_code, batch_no, 15, -2, "11:00:00", is_inward=False)

		# the batch goes 10 -> 10 -> 15 -> 0
		repack = self._make_batch_repack(item_code, batch_no, -3, "11:00:00")
		self.assertEqual(repack.docstatus, 1)

	def test_batch_quantity_check_follows_ledger_order(self):
		item_code = "Test Batch Check Ledger Order Item"
		batch_no = "TBCLO-BATCH-001"
		self._setup_negative_batch_item(item_code, [batch_no])
		posting = {"posting_date": add_days(today(), -2), "posting_time": "10:00:00"}

		# the issue's bundle is saved before the receipt at the same time is posted
		issue = make_stock_entry(
			item_code=item_code,
			qty=3,
			source="_Test Warehouse - _TC",
			batch_no=batch_no,
			do_not_submit=True,
			**posting,
		)
		make_stock_entry(
			item_code=item_code,
			qty=5,
			rate=100,
			target="_Test Warehouse - _TC",
			use_serial_batch_fields=True,
			batch_no=batch_no,
			**posting,
		)

		issue.reload()
		issue.submit()
		self.assertEqual(issue.docstatus, 1)

	def test_batch_quantity_check_sums_entries_before_posting_time(self):
		item_code = "Test Batch Quantity Before Posting Item"
		batch_no = "TBQBP-BATCH-001"
		self._setup_negative_batch_item(item_code, [batch_no])
		warehouse = "_Test Warehouse - _TC"

		for qty, days, is_inward in ((100, -10, True), (30, -5, False), (20, -1, True)):
			make_stock_entry(
				item_code=item_code,
				qty=qty,
				rate=100,
				target=warehouse if is_inward else None,
				source=None if is_inward else warehouse,
				use_serial_batch_fields=True,
				batch_no=batch_no,
				posting_date=add_days(today(), days),
				posting_time="10:00:00",
			)

		outward = make_stock_entry(
			item_code=item_code,
			qty=10,
			source=warehouse,
			use_serial_batch_fields=True,
			batch_no=batch_no,
			posting_date=add_days(today(), -3),
			posting_time="10:00:00",
		)
		bundle = frappe.get_doc("Serial and Batch Bundle", outward.items[0].serial_and_batch_bundle)
		posting_datetime = frappe.utils.get_datetime(bundle.posting_datetime)

		self.assertEqual(bundle.get_batchwise_qty_before(posting_datetime), {batch_no: 70})
		self.assertEqual(
			sorted(flt(row.qty) for row in bundle.get_available_qty_from_sabb(posting_datetime)), [-10, 20]
		)
		self.assertEqual(bundle.get_batchwise_available_qty(), {batch_no: 80})

	def test_same_new_serial_on_two_rows_of_one_receipt_is_refused(self):
		item_code = make_item(properties={"is_stock_item": 1, "has_serial_no": 1}).name
		serial_no = f"{item_code}-SN1"

		entry = frappe.new_doc("Stock Entry")
		entry.purpose = "Material Receipt"
		entry.company = "_Test Company"
		entry.set_stock_entry_type()
		for _row in range(2):
			entry.append(
				"items",
				{
					"item_code": item_code,
					"qty": 1,
					"t_warehouse": "_Test Warehouse - _TC",
					"basic_rate": 100,
					"serial_no": serial_no,
					"use_serial_batch_fields": 1,
				},
			)
		entry.insert()

		self.assertRaises(SerialNoDuplicateError, entry.submit)

	def test_serial_and_batch_item_refuses_a_batch_of_another_item(self):
		item_code = make_item(properties={"is_stock_item": 1, "has_serial_no": 1, "has_batch_no": 1}).name
		other_item = make_item(properties={"is_stock_item": 1, "has_batch_no": 1}).name
		foreign_batch = frappe.get_doc(
			{"doctype": "Batch", "item": other_item, "batch_id": f"{other_item}-LOT"}
		).insert()

		entry = frappe.new_doc("Stock Entry")
		entry.purpose = "Material Receipt"
		entry.company = "_Test Company"
		entry.set_stock_entry_type()
		entry.append(
			"items",
			{
				"item_code": item_code,
				"qty": 2,
				"t_warehouse": "_Test Warehouse - _TC",
				"basic_rate": 100,
				"serial_no": f"{item_code}-1\n{item_code}-2",
				"batch_no": foreign_batch.name,
				"use_serial_batch_fields": 1,
			},
		)
		entry.insert()

		self.assertRaises(frappe.ValidationError, entry.submit)

	@change_settings("Stock Settings", {"pick_serial_and_batch_based_on": "Expiry"})
	def test_expiry_picks_serials_of_the_batch_that_expires_first(self):
		from erpnext.stock.doctype.serial_and_batch_bundle.serial_and_batch_bundle import (
			get_available_serial_nos,
		)

		item_code = make_item(properties={"is_stock_item": 1, "has_serial_no": 1, "has_batch_no": 1}).name
		for suffix, days in (("LATE", 60), ("SOON", 5)):
			batch = frappe.get_doc(
				{
					"doctype": "Batch",
					"item": item_code,
					"batch_id": f"{item_code}-{suffix}",
					"expiry_date": add_days(today(), days),
				}
			).insert()
			make_stock_entry(
				item_code=item_code,
				target="_Test Warehouse - _TC",
				qty=2,
				basic_rate=100,
				serial_no="\n".join(f"{item_code}-{suffix}{i}" for i in range(2)),
				batch_no=batch.name,
				use_serial_batch_fields=1,
			)

		picked = get_available_serial_nos(
			frappe._dict(
				item_code=item_code,
				warehouse="_Test Warehouse - _TC",
				qty=2,
				based_on="Expiry",
				has_batch_no=1,
			)
		)
		self.assertEqual(
			{frappe.db.get_value("Batch", row.batch_no, "batch_id") for row in picked}, {f"{item_code}-SOON"}
		)

	def test_bundle_cannot_be_submitted_apart_from_its_voucher(self):
		item_code = make_item(properties={"is_stock_item": 1, "has_batch_no": 1}).name
		batch = frappe.get_doc(
			{"doctype": "Batch", "item": item_code, "batch_id": f"{item_code}-B1"}
		).insert()
		receipt = make_stock_entry(
			item_code=item_code,
			target="_Test Warehouse - _TC",
			qty=10,
			basic_rate=100,
			batch_no=batch.name,
			use_serial_batch_fields=1,
		)

		bundle = frappe.get_doc(
			{
				"doctype": "Serial and Batch Bundle",
				"company": "_Test Company",
				"item_code": item_code,
				"warehouse": "_Test Warehouse - _TC",
				"type_of_transaction": "Inward",
				"voucher_type": "Stock Entry",
				"voucher_no": receipt.name,
				"voucher_detail_no": receipt.items[0].name,
				"entries": [{"batch_no": batch.name, "qty": 10}],
			}
		).insert()

		self.assertRaises(frappe.ValidationError, bundle.submit)

	def test_draft_cannot_take_over_bundle_of_another_draft(self):
		from erpnext.stock.doctype.purchase_receipt.test_purchase_receipt import make_purchase_receipt

		item_code = make_item(
			"Test Bundle Takeover Batch Item", properties={"is_stock_item": 1, "has_batch_no": 1}
		).name

		receipts = []
		for batch_id in ("TEST-TAKEOVER-A", "TEST-TAKEOVER-B"):
			batch_no = frappe.get_doc(doctype="Batch", item=item_code, batch_id=batch_id).insert().name
			receipt = make_purchase_receipt(item_code=item_code, qty=2, do_not_save=True)
			receipt.items[0].use_serial_batch_fields = 0
			receipt.insert()
			receipt.items[0].serial_and_batch_bundle = make_serial_batch_bundle(
				{
					"item_code": item_code,
					"warehouse": receipt.items[0].warehouse,
					"voucher_type": "Purchase Receipt",
					"voucher_no": receipt.name,
					"qty": 2,
					"rate": 100,
					"batches": frappe._dict({batch_no: 2}),
					"do_not_submit": True,
				}
			).name
			receipt.save()
			receipts.append(receipt)

		first, second = receipts
		second.items[0].serial_and_batch_bundle = first.items[0].serial_and_batch_bundle
		self.assertRaisesRegex(frappe.ValidationError, "belongs to Purchase Receipt", second.save)

	def test_entries_keep_the_bundle_header_values(self):
		from erpnext.stock.doctype.purchase_receipt.test_purchase_receipt import make_purchase_receipt

		item_code = make_item(
			properties={
				"is_stock_item": 1,
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "SBEH-.#####",
			}
		).name
		receipt = make_purchase_receipt(item_code=item_code, qty=3, rate=10)
		bundle = receipt.items[0].serial_and_batch_bundle
		self.assert_entries_match_bundle(bundle)
		self.assertEqual(frappe.db.get_value("Serial and Batch Entry", {"parent": bundle}, "is_cancelled"), 0)

		receipt.cancel()
		self.assert_entries_match_bundle(bundle)
		self.assertEqual(frappe.db.get_value("Serial and Batch Entry", {"parent": bundle}, "is_cancelled"), 1)

	def test_backdated_batch_entry_before_a_batch_reconciliation(self):
		from erpnext.stock.doctype.stock_reconciliation.test_stock_reconciliation import (
			create_stock_reconciliation,
		)
		from erpnext.stock.utils import get_stock_balance

		item_code = make_item(
			properties={
				"is_stock_item": 1,
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "SBER-.#####",
			}
		).name
		warehouse = "_Test Warehouse - _TC"
		receipt = make_stock_entry(
			item_code=item_code, target=warehouse, qty=10, basic_rate=100, posting_date=add_days(today(), -5)
		)
		batch_no = get_batch_from_bundle(receipt.items[0].serial_and_batch_bundle)
		reco = create_stock_reconciliation(
			item_code=item_code,
			warehouse=warehouse,
			qty=20,
			rate=100,
			batch_no=batch_no,
			posting_date=add_days(today(), -1),
		)
		self.assert_entries_match_bundle(reco.items[0].current_serial_and_batch_bundle)

		make_stock_entry(
			item_code=item_code, target=warehouse, qty=5, basic_rate=100, posting_date=add_days(today(), -3)
		)

		self.assertEqual(get_stock_balance(item_code, warehouse), 25)

	def assert_entries_match_bundle(self, bundle):
		fields = [
			"posting_datetime",
			"voucher_type",
			"voucher_no",
			"voucher_detail_no",
			"type_of_transaction",
			"is_cancelled",
			"item_code",
			"creation",
			"docstatus",
		]
		expected = frappe.db.get_value("Serial and Batch Bundle", bundle, fields, as_dict=True)
		for entry in frappe.get_all("Serial and Batch Entry", filters={"parent": bundle}, fields=fields):
			self.assertEqual(entry, expected)


def get_batch_from_bundle(bundle):
	from erpnext.stock.serial_batch_bundle import get_batch_nos

	batches = get_batch_nos(bundle)

	return next(iter(batches.keys()))


def get_serial_nos_from_bundle(bundle):
	from erpnext.stock.serial_batch_bundle import get_serial_nos

	serial_nos = get_serial_nos(bundle)
	return sorted(serial_nos) if serial_nos else []


def make_serial_batch_bundle(kwargs):
	from erpnext.stock.serial_batch_bundle import SerialBatchCreation

	if isinstance(kwargs, dict):
		kwargs = frappe._dict(kwargs)

	type_of_transaction = "Inward" if kwargs.qty > 0 else "Outward"
	if kwargs.get("type_of_transaction"):
		type_of_transaction = kwargs.get("type_of_transaction")

	posting_datetime = None
	if kwargs.get("posting_date"):
		posting_datetime = combine_datetime(kwargs.posting_date, kwargs.posting_time or nowtime())

	company = kwargs.get("company")
	if not company and kwargs.get("warehouse"):
		company = frappe.get_cached_value("Warehouse", kwargs.warehouse, "company")

	sb = SerialBatchCreation(
		{
			"item_code": kwargs.item_code,
			"warehouse": kwargs.warehouse,
			"voucher_type": kwargs.voucher_type,
			"voucher_no": kwargs.voucher_no,
			"posting_datetime": posting_datetime,
			"qty": kwargs.qty,
			"avg_rate": kwargs.rate,
			"batches": kwargs.batches,
			"serial_nos": kwargs.serial_nos,
			"type_of_transaction": type_of_transaction,
			"company": company or "_Test Company",
			"do_not_submit": kwargs.do_not_submit,
			"ignore_sabb_validation": kwargs.ignore_sabb_validation or False,
		}
	)

	if not kwargs.get("do_not_save"):
		return sb.make_serial_and_batch_bundle()

	return sb


class TestSerialandBatchBundleLogic(FrappeTestCase):
	"""Pure helpers and in-memory document validations, covering branches the
	integration suite doesn't reach (no stock-ledger / serial / batch fixtures)."""

	def test_serial_availability_nets_legacy_outward_before_inward(self):
		# Historical data can contain this order; current document validations need not allow it.
		movements = [
			(1, ["AVAILABLE"]),
			(-1, ["DELIVERED-1"]),
			(1, ["DELIVERED-1"]),
			(-1, ["DELIVERED-2"]),
			(1, ["DELIVERED-2"]),
		]
		for use_bundles in (False, True):
			with self.subTest(use_bundles=use_bundles):
				entries = []
				bundles = {}
				for index, (qty, serials) in enumerate(movements):
					bundle = f"BUNDLE-{index}" if use_bundles else None
					entries.append(
						frappe._dict(
							actual_qty=qty,
							serial_no="\n".join(serials) if not use_bundles else None,
							serial_and_batch_bundle=bundle,
						)
					)
					if bundle:
						bundles[bundle] = serials

				module = "erpnext.stock.doctype.serial_and_batch_bundle.serial_and_batch_bundle"
				with (
					patch(f"{module}.get_stock_ledgers_for_serial_nos", return_value=entries),
					patch(f"{module}.get_bundle_wise_serial_nos", return_value=bundles),
				):
					self.assertEqual(get_serial_nos_based_on_posting_date(frappe._dict(), []), ["AVAILABLE"])

	def test_parse_serial_nos_splits_and_trims(self):
		self.assertEqual(parse_serial_nos("SN1\nSN2"), ["SN1", "SN2"])
		self.assertEqual(parse_serial_nos("SN1, SN2 , SN3"), ["SN1", "SN2", "SN3"])
		# blanks are dropped and an existing list is returned unchanged
		self.assertEqual(parse_serial_nos("SN1,,\n , SN2"), ["SN1", "SN2"])
		self.assertEqual(parse_serial_nos(["SN1", "SN2"]), ["SN1", "SN2"])

	def test_get_qty_based_available_batches_allocates_across_batches(self):
		batches = [
			frappe._dict(batch_no="B1", qty=10, warehouse="W"),
			frappe._dict(batch_no="B2", qty=5, warehouse="W"),
		]
		# 12 consumes B1 fully then 2 from B2
		result = get_qty_based_available_batches(batches, 12)
		self.assertEqual([(b.batch_no, b.qty) for b in result], [("B1", 10), ("B2", 2)])
		# 8 is satisfied by B1 alone; B2 is not touched
		result = get_qty_based_available_batches(batches, 8)
		self.assertEqual([(b.batch_no, b.qty) for b in result], [("B1", 8)])

	def test_get_qty_based_available_batches_leaves_no_float_remainder(self):
		batches = [
			frappe._dict(batch_no="B1", qty=0.7, warehouse="W"),
			frappe._dict(batch_no="B2", qty=0.3, warehouse="W"),
			frappe._dict(batch_no="B3", qty=0.5, warehouse="W"),
		]
		result = get_qty_based_available_batches(batches, 1.0)
		self.assertEqual([(b.batch_no, b.qty) for b in result], [("B1", 0.7), ("B2", 0.3)])

	def test_update_available_batches_nets_reservations_without_float_noise(self):
		batches = [frappe._dict(batch_no="B1", qty=1.0, warehouse="W")]
		update_available_batches(batches, {("B1", "W"): frappe._dict(qty=-0.8, warehouse="W")})
		self.assertEqual(batches[0].qty, 0.2)

	def test_get_available_batches_qty_aggregates_by_batch(self):
		batches = [
			frappe._dict(batch_no="B1", qty=10),
			frappe._dict(batch_no="B2", qty=5),
			frappe._dict(batch_no="B1", qty=3),
		]
		agg = get_available_batches_qty(batches)
		self.assertEqual(agg["B1"], 13)
		self.assertEqual(agg["B2"], 5)

	def test_get_type_of_transaction_derives_direction(self):
		def se(**kw):
			return get_type_of_transaction(frappe._dict(doctype="Stock Entry"), frappe._dict(**kw))

		self.assertEqual(se(s_warehouse="W"), "Outward")  # issuing from a source warehouse
		self.assertEqual(se(), "Inward")  # only a target warehouse
		self.assertEqual(
			get_type_of_transaction(frappe._dict(doctype="Purchase Receipt"), frappe._dict()), "Inward"
		)
		self.assertEqual(
			get_type_of_transaction(frappe._dict(doctype="Stock Reconciliation"), frappe._dict()), "Inward"
		)
		# a purchase return reverses the direction to Outward
		self.assertEqual(
			get_type_of_transaction(frappe._dict(doctype="Purchase Receipt", is_return=1), frappe._dict()),
			"Outward",
		)

	def test_duplicate_serial_no_in_entries_is_rejected(self):
		doc = frappe.new_doc("Serial and Batch Bundle")
		doc.append("entries", {"serial_no": "SN1"})
		doc.append("entries", {"serial_no": "SN1"})
		self.assertRaises(frappe.ValidationError, doc.validate_duplicate_serial_and_batch_no)

	def test_duplicate_batch_no_in_entries_is_rejected(self):
		doc = frappe.new_doc("Serial and Batch Bundle")
		doc.append("entries", {"batch_no": "B1"})
		doc.append("entries", {"batch_no": "B1"})
		self.assertRaises(frappe.ValidationError, doc.validate_duplicate_serial_and_batch_no)

	def test_voucher_no_is_mandatory(self):
		doc = frappe.new_doc("Serial and Batch Bundle")
		self.assertRaises(frappe.ValidationError, doc.validate_serial_and_batch_data)

	def test_calculate_total_qty_normalizes_and_signs(self):
		inward = frappe.new_doc("Serial and Batch Bundle")
		inward.type_of_transaction = "Inward"
		inward.append("entries", {"qty": 5})
		inward.append("entries", {"qty": 3})
		inward.calculate_total_qty(save=False)
		self.assertEqual(inward.total_qty, 8)

		# Outward flips the sign
		outward = frappe.new_doc("Serial and Batch Bundle")
		outward.type_of_transaction = "Outward"
		outward.append("entries", {"qty": 5})
		outward.calculate_total_qty(save=False)
		self.assertEqual(outward.total_qty, -5)

		# a serialized bundle normalizes each row qty to 1
		serialized = frappe.new_doc("Serial and Batch Bundle")
		serialized.has_serial_no = 1
		serialized.type_of_transaction = "Inward"
		serialized.append("entries", {"qty": 5})
		serialized.calculate_total_qty(save=False)
		self.assertEqual(serialized.total_qty, 1)

	def test_get_bundle_wise_serial_nos(self):
		from erpnext.stock.doctype.serial_and_batch_bundle.serial_and_batch_bundle import (
			get_bundle_wise_serial_nos,
		)

		item_code = make_item(properties={"has_serial_no": 1, "serial_no_series": "TEST-BWSN-.#####"}).name

		bundles = []
		for _ in range(2):
			se = make_stock_entry(
				item_code=item_code,
				target="_Test Warehouse - _TC",
				qty=3,
				rate=100,
			)
			bundles.append(se.items[0].serial_and_batch_bundle)

		data = [frappe._dict(serial_and_batch_bundle=bundle) for bundle in bundles]

		self.assertEqual(get_bundle_wise_serial_nos([], {}), {})

		bundle_wise_serial_nos = get_bundle_wise_serial_nos(data, {})
		for bundle in bundles:
			self.assertEqual(sorted(bundle_wise_serial_nos[bundle]), get_serial_nos_from_bundle(bundle))

		# check_serial_nos must restrict the result to the requested serial nos
		serial_no = get_serial_nos_from_bundle(bundles[0])[0]
		bundle_wise_serial_nos = get_bundle_wise_serial_nos(
			data, {"check_serial_nos": True, "serial_nos": [serial_no]}
		)

		self.assertNotIn(bundles[1], bundle_wise_serial_nos)
		self.assertEqual(bundle_wise_serial_nos[bundles[0]], [serial_no])

	def test_lifo_purchase_return_from_non_batchwise_batch(self):
		from erpnext.controllers.sales_and_purchase_return import make_return_doc
		from erpnext.stock.doctype.purchase_receipt.test_purchase_receipt import make_purchase_receipt

		item_code = make_item(
			"LIFO Non Batchwise Return Item",
			{
				"has_batch_no": 1,
				"batch_number_series": "LIFO-NBR-.#####",
				"is_stock_item": 1,
				"valuation_method": "LIFO",
			},
		).name

		batch_id = "LIFO-NBR-A"
		frappe.get_doc({"doctype": "Batch", "batch_id": batch_id, "item": item_code}).insert(
			set_name=batch_id
		)
		frappe.db.set_value("Batch", batch_id, "use_batchwise_valuation", 0)

		receipts = [
			make_purchase_receipt(
				item_code=item_code,
				warehouse="_Test Warehouse - _TC",
				qty=10,
				rate=rate,
				batch_no=batch_id,
				use_serial_batch_fields=True,
			)
			for rate in (100, 200)
		]

		purchase_return = make_return_doc("Purchase Receipt", receipts[0].name)
		purchase_return.items[0].qty = -5
		purchase_return.items[0].received_qty = -5
		purchase_return.submit()

		sle = frappe.db.get_value(
			"Stock Ledger Entry",
			{"voucher_no": purchase_return.name, "is_cancelled": 0},
			["stock_value", "stock_queue"],
			as_dict=True,
		)
		self.assertEqual(sle.stock_value, 2500)
		self.assertEqual(json.loads(sle.stock_queue), [[5, 100], [10, 200]])

	def test_lifo_issue_from_non_batchwise_batch(self):
		item_code = make_item(
			"LIFO Non Batchwise Valuation Item",
			{
				"has_batch_no": 1,
				"batch_number_series": "LIFO-NBW-.#####",
				"is_stock_item": 1,
				"valuation_method": "LIFO",
			},
		).name

		for batch_id, rate in (("LIFO-NBW-A", 100), ("LIFO-NBW-B", 200)):
			frappe.get_doc({"doctype": "Batch", "batch_id": batch_id, "item": item_code}).insert(
				set_name=batch_id
			)
			frappe.db.set_value("Batch", batch_id, "use_batchwise_valuation", 0)
			make_stock_entry(
				item_code=item_code,
				target="_Test Warehouse - _TC",
				qty=10,
				rate=rate,
				batch_no=batch_id,
				use_serial_batch_fields=True,
			)

		issue = make_stock_entry(
			item_code=item_code,
			source="_Test Warehouse - _TC",
			qty=5,
			batch_no="LIFO-NBW-A",
			use_serial_batch_fields=True,
		)

		sle = frappe.db.get_value(
			"Stock Ledger Entry",
			{"voucher_no": issue.name, "is_cancelled": 0},
			["stock_value_difference", "stock_queue"],
			as_dict=True,
		)
		self.assertEqual(sle.stock_value_difference, -1000)
		self.assertEqual(json.loads(sle.stock_queue), [[10, 100], [5, 200]])

	@change_settings("Stock Settings", {"auto_create_serial_and_batch_bundle_for_outward": 1})
	def test_batchwise_valuation_for_same_posting_datetime_entries(self):
		# an inward at a different rate and multiple outward rows with the same
		# item and warehouse share the same posting datetime, the tie-breaking
		# must include the same-timestamp entries which are already part of the
		# ledger and must not let the outward rows count each other
		item_code = make_item(
			"Test Batchwise Same Posting Datetime Item 1",
			properties={
				"is_stock_item": 1,
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "TBSPD-ITEM1-.#####",
				"valuation_method": "FIFO",
			},
		).name

		warehouse = "_Test Warehouse - _TC"

		receipt = make_stock_entry(
			item_code=item_code,
			qty=10,
			rate=100,
			target=warehouse,
			posting_date=add_days(today(), -5),
			posting_time="12:00:00",
		)

		batch_no = get_batch_from_bundle(receipt.items[0].serial_and_batch_bundle)
		self.assertTrue(frappe.db.get_value("Batch", batch_no, "use_batchwise_valuation"))

		# same posting datetime as the outward rows below, at a different rate
		make_stock_entry(
			item_code=item_code,
			qty=20,
			rate=250,
			target=warehouse,
			batch_no=batch_no,
			use_serial_batch_fields=1,
			posting_date=add_days(today(), -3),
			posting_time="12:00:00",
		)

		issue = make_stock_entry(
			item_code=item_code,
			qty=2,
			source=warehouse,
			posting_date=add_days(today(), -3),
			posting_time="12:00:00",
			do_not_save=True,
		)

		for qty in [3, 4]:
			issue.append(
				"items",
				{
					"item_code": item_code,
					"s_warehouse": warehouse,
					"qty": qty,
					"conversion_factor": 1,
				},
			)

		issue.save()
		issue.submit()

		# (10 * 100 + 20 * 250) / 30 = 200
		self.assert_batchwise_outgoing_rate(item_code, outgoing_rate=200.0, balance_value=4200.0)

		# backdated receipt reposts the same posting datetime cluster
		make_stock_entry(
			item_code=item_code,
			qty=10,
			rate=100,
			target=warehouse,
			batch_no=batch_no,
			use_serial_batch_fields=1,
			posting_date=add_days(today(), -4),
			posting_time="12:00:00",
		)

		# (20 * 100 + 20 * 250) / 40 = 175
		self.assert_batchwise_outgoing_rate(item_code, outgoing_rate=175.0, balance_value=5425.0)

	@change_settings("Stock Settings", {"auto_create_serial_and_batch_bundle_for_outward": 1})
	def test_batchwise_valuation_when_bundle_created_before_the_sle(self):
		# a bundle can be created (drafted) much before / after its SLE, the
		# tie-breaking for the same posting datetime entries must follow the
		# SLE creation and not the bundle creation
		item_code = make_item(
			"Test Batchwise Same Posting Datetime Item 2",
			properties={
				"is_stock_item": 1,
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "TBSPD-ITEM2-.#####",
				"valuation_method": "FIFO",
			},
		).name

		warehouse = "_Test Warehouse - _TC"

		receipt = make_stock_entry(
			item_code=item_code,
			qty=10,
			rate=100,
			target=warehouse,
			posting_date=add_days(today(), -5),
			posting_time="12:00:00",
		)

		batch_no = get_batch_from_bundle(receipt.items[0].serial_and_batch_bundle)

		# inward at a different rate, same posting datetime as the outward below
		inward = make_stock_entry(
			item_code=item_code,
			qty=10,
			rate=200,
			target=warehouse,
			batch_no=batch_no,
			use_serial_batch_fields=1,
			posting_date=add_days(today(), -3),
			posting_time="12:00:00",
		)

		outward = make_stock_entry(
			item_code=item_code,
			qty=10,
			source=warehouse,
			posting_date=add_days(today(), -3),
			posting_time="12:00:00",
		)

		# simulate the inward's bundle drafted after the outward's SLE, the
		# bundle creation timeline no longer matches the SLE creation timeline
		outward_sle_creation = frappe.db.get_value(
			"Stock Ledger Entry",
			{"voucher_no": outward.name, "is_cancelled": 0},
			"creation",
		)

		frappe.db.set_value(
			"Serial and Batch Bundle",
			inward.items[0].serial_and_batch_bundle,
			"creation",
			add_to_date(outward_sle_creation, minutes=30),
			update_modified=False,
		)

		repost = frappe.get_doc(
			{
				"doctype": "Repost Item Valuation",
				"based_on": "Item and Warehouse",
				"item_code": item_code,
				"warehouse": warehouse,
				"posting_date": add_days(today(), -6),
				"posting_time": "00:00:00",
				"allow_negative_stock": 1,
			}
		)

		repost.submit()

		# (10 * 100 + 10 * 200) / 20 = 150, the inward precedes the outward as
		# per the SLE creation even though its bundle was created afterwards
		self.assert_batchwise_outgoing_rate(item_code, outgoing_rate=150.0, balance_value=1500.0)

	def assert_batchwise_outgoing_rate(self, item_code, outgoing_rate, balance_value):
		sl_entries = frappe.get_all(
			"Stock Ledger Entry",
			filters={"item_code": item_code, "is_cancelled": 0},
			fields=["actual_qty", "stock_value_difference", "stock_value"],
			order_by="posting_datetime, creation",
		)

		for sle in sl_entries:
			if sle.actual_qty > 0:
				continue

			self.assertEqual(flt(sle.stock_value_difference, 2), flt(sle.actual_qty * outgoing_rate, 2))

		self.assertEqual(flt(sl_entries[-1].stock_value, 2), flt(balance_value, 2))


class TestSerialandBatchBundlePermissions(FrappeTestCase):
	def setUp(self):
		self.item = "_Test Item"
		for batch in ("UP-BATCH-IN", "UP-BATCH-OUT"):
			insert_test_record("Batch", {"name": batch, "batch_id": batch, "item": self.item})
		for serial_no in ("UP-SERIAL-IN", "UP-SERIAL-OUT"):
			insert_test_record(
				"Serial No", {"name": serial_no, "serial_no": serial_no, "item_code": self.item}
			)
		self.batch_in = self.insert_bundle("_Test Warehouse - _TC", batch_no="UP-BATCH-IN")
		self.batch_out = self.insert_bundle("_Test Warehouse - _TC", batch_no="UP-BATCH-OUT")
		self.serial_in = self.insert_bundle("_Test Warehouse - _TC", serial_no="UP-SERIAL-IN")
		self.serial_out = self.insert_bundle("_Test Warehouse - _TC", serial_no="UP-SERIAL-OUT")
		self.draft_bundle = self.insert_bundle("Stores - _TC", batch_no="UP-BATCH-IN", docstatus=0)

	def tearDown(self):
		frappe.db.rollback()

	def insert_bundle(self, warehouse, batch_no=None, serial_no=None, docstatus=1):
		bundle = insert_test_record(
			"Serial and Batch Bundle",
			{
				"company": "_Test Company",
				"item_code": self.item,
				"warehouse": warehouse,
				"type_of_transaction": "Inward",
				"voucher_type": "Stock Entry",
				"has_batch_no": 1 if batch_no else 0,
				"has_serial_no": 1 if serial_no else 0,
				"docstatus": docstatus,
			},
		)
		insert_test_record(
			"Serial and Batch Entry",
			{
				"parent": bundle,
				"parenttype": "Serial and Batch Bundle",
				"parentfield": "entries",
				"idx": 1,
				"qty": 1,
				"warehouse": warehouse,
				"batch_no": batch_no,
				"serial_no": serial_no,
			},
		)
		return bundle

	def ledger_values(self, user, names):
		values = []
		with as_user(user):
			for row in get_serial_batch_ledgers(name=names):
				values.append(row.batch_no or row.serial_no)
		values.sort()
		return values

	def update_kwargs(self, bundle):
		return {
			"entries": frappe.as_json([{"batch_no": "UP-BATCH-IN", "qty": 1}]),
			"child_row": frappe.as_json(
				{"doctype": "Stock Entry Detail", "name": "UP-ROW", "serial_and_batch_bundle": bundle}
			),
			"doc": frappe.as_json({"doctype": "Stock Entry", "posting_date": today()}),
			"warehouse": "Stores - _TC",
		}

	def test_get_serial_batch_ledgers_drops_batches_outside_the_fence(self):
		fenced = make_fenced_user("sbb-batch@example.com", ["Stock User"], [("Batch", "UP-BATCH-IN")])
		self.assertEqual(self.ledger_values(fenced, [self.batch_in, self.batch_out]), ["UP-BATCH-IN"])

	def test_get_serial_batch_ledgers_drops_serial_nos_outside_the_fence(self):
		fenced = make_fenced_user("sbb-serial@example.com", ["Stock User"], [("Serial No", "UP-SERIAL-IN")])
		self.assertEqual(self.ledger_values(fenced, [self.serial_in, self.serial_out]), ["UP-SERIAL-IN"])

	def test_get_serial_batch_ledgers_keeps_every_row_for_an_unfenced_stock_user(self):
		user = make_fenced_user("sbb-ledger-open@example.com", ["Stock User"])
		names = [self.batch_in, self.batch_out, self.serial_in, self.serial_out]
		self.assertEqual(
			self.ledger_values(user, names), ["UP-BATCH-IN", "UP-BATCH-OUT", "UP-SERIAL-IN", "UP-SERIAL-OUT"]
		)

	def test_get_serial_batch_ledgers_filters_bundles_outside_the_warehouse_fence(self):
		fenced = make_fenced_user(
			"sbb-warehouse@example.com", ["Stock User"], [("Warehouse", "Stores - _TC")]
		)
		self.assertEqual(self.ledger_values(fenced, [self.batch_in, self.batch_out]), [])

	def test_add_serial_batch_ledgers_refuses_a_bundle_outside_the_warehouse_fence(self):
		fenced = make_fenced_user(
			"sbb-update-fenced@example.com", ["Stock User"], [("Warehouse", "_Test Warehouse - _TC")]
		)
		with as_user(fenced):
			assert_refused(self, add_serial_batch_ledgers, **self.update_kwargs(self.draft_bundle))

	def bundle_state(self):
		state = []
		for bundle in frappe.get_all(
			"Serial and Batch Bundle",
			fields=["name", "modified", "voucher_no", "voucher_detail_no", "total_qty"],
			order_by="name",
		):
			state.append(bundle)
		for entry in frappe.get_all(
			"Serial and Batch Entry",
			fields=["name", "parent", "modified", "qty", "batch_no", "serial_no"],
			order_by="name",
		):
			state.append(entry)
		return state

	def filter_update_kwargs(self, bundle):
		kwargs = self.update_kwargs(bundle)
		kwargs["entries"] = frappe.as_json([{"batch_no": "UP-BATCH-FILTER", "qty": 1}])
		return kwargs

	def test_add_serial_batch_ledgers_leaves_existing_bundles_alone_for_a_filter_name(self):
		self.item = make_item("_Test SBB Filter Item", {"has_batch_no": 1, "is_stock_item": 1}).name
		insert_test_record(
			"Batch", {"name": "UP-BATCH-FILTER", "batch_id": "UP-BATCH-FILTER", "item": self.item}
		)
		draft = self.insert_bundle("Stores - _TC", batch_no="UP-BATCH-FILTER", docstatus=0)
		fenced = make_fenced_user(
			"sbb-update-fenced@example.com", ["Stock User"], [("Warehouse", "_Test Warehouse - _TC")]
		)
		before = self.bundle_state()
		for user in (fenced, "Administrator"):
			for bundle in ({"name": ["like", "%"]}, {"name": draft}):
				with as_user(user):
					try:
						add_serial_batch_ledgers(**self.filter_update_kwargs(bundle))
					except (frappe.PermissionError, frappe.ValidationError):
						pass
		after = self.bundle_state()
		for row in before:
			self.assertIn(row, after)

		modified = frappe.db.get_value("Serial and Batch Bundle", draft, "modified")
		add_serial_batch_ledgers(**self.filter_update_kwargs(draft))
		self.assertNotEqual(frappe.db.get_value("Serial and Batch Bundle", draft, "modified"), modified)

	def test_add_serial_batch_ledgers_allows_a_bundle_inside_the_warehouse_fence(self):
		fenced = make_fenced_user(
			"sbb-update-in-fence@example.com", ["Stock User"], [("Warehouse", "Stores - _TC")]
		)
		with as_user(fenced):
			try:
				add_serial_batch_ledgers(**self.update_kwargs(self.draft_bundle))
			except frappe.PermissionError:
				self.fail("a user inside the fence was refused")
			except frappe.ValidationError:
				pass


class TestBatchPickerPermissions(FrappeTestCase):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		cls.warehouses = ("_Test Warehouse - _TC", "_Test Warehouse 1 - _TC")
		cls.batch_item = make_item(
			"_Test Batch Picker Item",
			{
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "BPP-.#####",
				"is_stock_item": 1,
			},
		).name
		cls.serial_item = make_item(
			"_Test Serial Picker Item",
			{"has_serial_no": 1, "serial_no_series": "BPPS-.#####", "is_stock_item": 1},
		).name
		for warehouse in cls.warehouses:
			make_stock_entry(item_code=cls.batch_item, target=warehouse, qty=5, rate=100)
			make_stock_entry(item_code=cls.serial_item, target=warehouse, qty=3, rate=100)
		cls.fenced = make_fenced_user(
			"batch-picker-fenced@example.com", ["Stock User"], [("Warehouse", cls.warehouses[1])]
		)
		cls.no_stock_role = make_fenced_user("batch-picker-projects@example.com", ["Projects User"])
		cls.website_user = make_fenced_user("batch-picker-website@example.com", [])

	def get_auto_data(self, item, flag, qty, warehouse=None):
		from erpnext.stock.doctype.serial_and_batch_bundle.serial_and_batch_bundle import get_auto_data

		rows = get_auto_data(item_code=item, qty=qty, warehouse=warehouse, **{flag: 1})
		return [(row.warehouse, row.get("qty", 1)) for row in rows]

	def get_batch_qty(self, warehouse=None):
		from erpnext.controllers.queries import get_batch_no

		filters = {"item_code": self.batch_item, "warehouse": warehouse}
		return sum(row[1] for row in get_batch_no("Batch", "", "name", 0, 20, filters))

	def test_get_auto_data_fills_quantity_from_allowed_warehouses(self):
		self.assertEqual(self.get_auto_data(self.batch_item, "has_batch_no", 5), [(self.warehouses[0], 5)])
		self.assertEqual(
			self.get_auto_data(self.serial_item, "has_serial_no", 2), [(self.warehouses[0], 1)] * 2
		)
		with as_user(self.fenced):
			self.assertEqual(
				self.get_auto_data(self.batch_item, "has_batch_no", 4), [(self.warehouses[1], 4)]
			)
			self.assertEqual(
				self.get_auto_data(self.serial_item, "has_serial_no", 2), [(self.warehouses[1], 1)] * 2
			)
			self.assertRaises(
				frappe.PermissionError,
				self.get_auto_data,
				self.batch_item,
				"has_batch_no",
				1,
				self.warehouses[0],
			)

		for user in (self.no_stock_role, self.website_user):
			with as_user(user):
				self.assertRaises(
					frappe.PermissionError, self.get_auto_data, self.batch_item, "has_batch_no", 1
				)

	def test_get_batch_no_returns_only_allowed_warehouses(self):
		self.assertEqual(self.get_batch_qty(), 10)
		with as_user(self.fenced):
			self.assertEqual(self.get_batch_qty(), 5)
			self.assertEqual(self.get_batch_qty(self.warehouses[1]), 5)
			self.assertRaises(frappe.PermissionError, self.get_batch_qty, self.warehouses[0])

		for user in (self.no_stock_role, self.website_user):
			with as_user(user):
				self.assertRaises(frappe.PermissionError, self.get_batch_qty)
				self.assertRaises(frappe.PermissionError, self.get_batch_qty, self.warehouses[1])

	def test_batch_pickers_check_item_permission(self):
		with as_user(
			make_fenced_user("batch-picker-item@example.com", ["Stock User"], [("Item", self.serial_item)])
		):
			self.assertRaises(frappe.PermissionError, self.get_auto_data, self.batch_item, "has_batch_no", 1)
			self.assertRaises(frappe.PermissionError, self.get_batch_qty)
			self.assertEqual(
				self.get_auto_data(self.serial_item, "has_serial_no", 1), [(self.warehouses[0], 1)]
			)
