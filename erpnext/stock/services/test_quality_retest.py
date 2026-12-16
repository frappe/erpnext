# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and contributors
# License: GNU General Public License v3. See license.txt

import frappe
from frappe.utils import add_days, getdate, today

from erpnext.stock.doctype.item.test_item import make_item
from erpnext.stock.doctype.stock_entry.stock_entry_utils import make_stock_entry
from erpnext.stock.services.quality_retest import (
	get_periodic_check,
	process_periodic_retests,
	quarantine_batch_for_retest,
)
from erpnext.stock.services.test_quality_quarantine import (
	get_qty,
	make_qc_warehouse,
	submit_inspection_for_lot,
)
from erpnext.stock.services.test_quality_warehouse import make_warehouse
from erpnext.tests.utils import ERPNextTestSuite

INTERVAL = 30


def make_periodic_quality_check(item_code=None, item_group=None, **fields):
	doc = frappe.get_doc(
		{
			"doctype": "Periodic Quality Check",
			"apply_on": "Item Group" if item_group else "Item",
			"item_code": item_code,
			"item_group": item_group,
			"retest_interval_days": INTERVAL,
			**fields,
		}
	)
	doc.insert(ignore_permissions=True)
	return doc


def make_retest_item(series):
	return make_item(
		properties={
			"is_stock_item": 1,
			"has_batch_no": 1,
			"create_new_batch": 1,
			"batch_number_series": series,
		}
	).name


def make_item_group():
	name = f"_Test QC Retest Group {frappe.generate_hash(length=8)}"
	frappe.get_doc(
		{
			"doctype": "Item Group",
			"item_group_name": name,
			"parent_item_group": "All Item Groups",
			"is_group": 0,
		}
	).insert(ignore_permissions=True)
	return name


class TestQualityRetest(ERPNextTestSuite):
	def test_retest_date_is_initialised_for_new_batches(self):
		qc = make_qc_warehouse("_Test QC Retest Init WH")
		store = make_warehouse("_Test QC Retest Init Store", quality_warehouse=qc)
		item = make_retest_item("TQRI-.####")
		make_periodic_quality_check(item_code=item)

		make_stock_entry(item_code=item, qty=3, to_warehouse=store, purpose="Material Receipt", rate=100)
		batch = frappe.get_all("Batch", filters={"item": item}, pluck="name")[0]

		process_periodic_retests()

		next_date = frappe.db.get_value("Batch", batch, "next_quality_inspection_date")
		self.assertIsNotNone(next_date)
		self.assertGreater(getdate(next_date), getdate(today()))
		# not due: nothing was quarantined
		self.assertEqual(get_qty(item, store), 3)

	def test_overdue_batch_is_quarantined_on_the_initialising_sweep(self):
		qc = make_qc_warehouse("_Test QC Retest Overdue WH")
		store = make_warehouse("_Test QC Retest Overdue Store", quality_warehouse=qc)
		item = make_retest_item("TQRO-.####")
		make_periodic_quality_check(item_code=item)

		make_stock_entry(item_code=item, qty=2, to_warehouse=store, purpose="Material Receipt", rate=100)
		batch = frappe.get_all("Batch", filters={"item": item}, pluck="name")[0]
		# manufactured far past its interval, clock never initialised
		frappe.db.set_value("Batch", batch, "manufacturing_date", add_days(today(), -100))

		# one sweep: the date initialises AND the overdue batch quarantines —
		# it must not wait for a second run
		process_periodic_retests()
		self.assertEqual(get_qty(item, store), 0)
		self.assertEqual(get_qty(item, qc), 2)

	def test_manual_retest_transfer_is_refused_into_quarantine(self):
		qc = make_qc_warehouse("_Test QC Retest Manual WH")
		store = make_warehouse("_Test QC Retest Manual Store", quality_warehouse=qc)
		item = make_retest_item("TQRM-.####")
		check = make_periodic_quality_check(item_code=item)

		make_stock_entry(item_code=item, qty=2, to_warehouse=store, purpose="Material Receipt", rate=100)
		batch = frappe.get_all("Batch", filters={"item": item}, pluck="name")[0]
		frappe.db.set_value("Batch", batch, "next_quality_inspection_date", add_days(today(), -1))

		transfer = frappe.get_doc(
			{
				"doctype": "Stock Entry",
				"purpose": "Material Transfer",
				"stock_entry_type": "Material Transfer",
				"company": "_Test Company",
				"is_periodic_retest_transfer": 1,
				"periodic_quality_check": check.name,
				"items": [
					{
						"item_code": item,
						"qty": 2,
						"s_warehouse": store,
						"t_warehouse": qc,
						"batch_no": batch,
						"use_serial_batch_fields": 1,
					}
				],
			}
		)
		self.assertRaises(frappe.ValidationError, transfer.insert)

	def test_manual_retest_fields_are_reset_into_an_ordinary_warehouse(self):
		item = make_retest_item("TQRX-.####")
		check = make_periodic_quality_check(item_code=item)
		store = make_warehouse("_Test QC Retest Ordinary Store")
		target = make_warehouse("_Test QC Retest Ordinary Target")

		make_stock_entry(item_code=item, qty=1, to_warehouse=store, purpose="Material Receipt", rate=100)
		batch = frappe.get_all("Batch", filters={"item": item}, pluck="name")[0]

		transfer = frappe.get_doc(
			{
				"doctype": "Stock Entry",
				"purpose": "Material Transfer",
				"stock_entry_type": "Material Transfer",
				"company": "_Test Company",
				"is_periodic_retest_transfer": 1,
				"periodic_quality_check": check.name,
				"items": [
					{
						"item_code": item,
						"qty": 1,
						"s_warehouse": store,
						"t_warehouse": target,
						"batch_no": batch,
						"use_serial_batch_fields": 1,
					}
				],
			}
		)
		transfer.insert()
		self.assertEqual(transfer.is_periodic_retest_transfer, 0)
		self.assertFalse(transfer.periodic_quality_check)

	def test_due_batch_is_quarantined_and_decision_schedules_next_retest(self):
		qc = make_qc_warehouse("_Test QC Retest WH")
		store = make_warehouse("_Test QC Retest Store", quality_warehouse=qc)
		item = make_retest_item("TQRD-.####")
		check = make_periodic_quality_check(item_code=item)

		make_stock_entry(item_code=item, qty=5, to_warehouse=store, purpose="Material Receipt", rate=100)
		batch = frappe.get_all("Batch", filters={"item": item}, pluck="name")[0]
		frappe.db.set_value("Batch", batch, "next_quality_inspection_date", add_days(today(), -1))

		process_periodic_retests()

		# the due batch moved into the Quality Control warehouse and a lot was minted
		self.assertEqual(get_qty(item, store), 0)
		self.assertEqual(get_qty(item, qc), 5)
		lot = frappe.db.get_value(
			"Quality Control Lot",
			{"item_code": item, "quality_warehouse": qc, "status": "Under Inspection"},
			"name",
		)
		self.assertIsNotNone(lot)
		self.assertEqual(frappe.db.get_value("Quality Control Lot", lot, "batch_no"), batch)
		self.assertEqual(frappe.db.get_value("Quality Control Lot", lot, "quarantined_from_warehouse"), store)
		# the date is cleared while the batch is under inspection
		self.assertIsNone(frappe.db.get_value("Batch", batch, "next_quality_inspection_date"))

		# acceptance releases the stock back and schedules the next re-test
		inspection = submit_inspection_for_lot(lot, status="Accepted")
		# the inspection records the check that asked for it, which its Connections tab lists
		self.assertEqual(inspection.periodic_quality_check, check.name)
		self.assertIsNone(inspection.quality_trigger)
		self.assertEqual(frappe.db.count("Quality Inspection", {"periodic_quality_check": check.name}), 1)
		self.assertEqual(get_qty(item, store), 5)
		self.assertEqual(
			getdate(frappe.db.get_value("Batch", batch, "next_quality_inspection_date")),
			getdate(add_days(today(), INTERVAL)),
		)

	def test_non_batch_item_is_refused(self):
		item = make_item(properties={"is_stock_item": 1})
		self.assertRaises(frappe.ValidationError, make_periodic_quality_check, item_code=item.name)

	def test_second_enabled_check_on_the_same_item_is_refused(self):
		item = make_retest_item("TQRU-.####")
		make_periodic_quality_check(item_code=item)
		self.assertRaises(frappe.ValidationError, make_periodic_quality_check, item_code=item)

		# a disabled check does not compete with the enabled one
		make_periodic_quality_check(item_code=item, enabled=0)

	def test_second_enabled_check_on_the_same_group_is_refused(self):
		group = make_item_group()
		make_periodic_quality_check(item_group=group)
		self.assertRaises(frappe.ValidationError, make_periodic_quality_check, item_group=group)

	def test_item_check_beats_its_group_check(self):
		group = make_item_group()
		item = make_item(properties={"is_stock_item": 1, "has_batch_no": 1, "item_group": group}).name
		item_check = make_periodic_quality_check(item_code=item)
		make_periodic_quality_check(item_group=group)

		self.assertEqual(get_periodic_check(item).name, item_check.name)

	def test_expired_batch_is_skipped(self):
		qc = make_qc_warehouse("_Test QC Retest Expired WH")
		store = make_warehouse("_Test QC Retest Expired Store", quality_warehouse=qc)
		item = make_retest_item("TQRE-.####")
		make_periodic_quality_check(item_code=item)

		make_stock_entry(item_code=item, qty=2, to_warehouse=store, purpose="Material Receipt", rate=100)
		batch = frappe.get_all("Batch", filters={"item": item}, pluck="name")[0]
		frappe.db.set_value(
			"Batch",
			batch,
			{
				"manufacturing_date": add_days(today(), -100),
				"expiry_date": add_days(today(), -10),
			},
		)

		process_periodic_retests()

		self.assertEqual(get_qty(item, store), 2)
		self.assertEqual(get_qty(item, qc), 0)
		# an expired batch is left alone: its date is neither set nor cleared
		self.assertIsNone(frappe.db.get_value("Batch", batch, "next_quality_inspection_date"))

	def test_transfer_carries_the_periodic_quality_check(self):
		qc = make_qc_warehouse("_Test QC Retest Link WH")
		store = make_warehouse("_Test QC Retest Link Store", quality_warehouse=qc)
		item = make_retest_item("TQRL-.####")
		check = make_periodic_quality_check(item_code=item)

		make_stock_entry(item_code=item, qty=4, to_warehouse=store, purpose="Material Receipt", rate=100)
		batch = frappe.get_all("Batch", filters={"item": item}, pluck="name")[0]
		frappe.db.set_value("Batch", batch, "next_quality_inspection_date", add_days(today(), -1))

		self.assertTrue(quarantine_batch_for_retest(item, batch))

		transfers = frappe.get_all(
			"Stock Entry",
			filters={"periodic_quality_check": check.name, "is_periodic_retest_transfer": 1, "docstatus": 1},
			pluck="name",
		)
		self.assertEqual(len(transfers), 1)
		self.assertEqual(get_qty(item, qc), 4)
		lot = frappe.get_doc("Quality Control Lot", {"source_document": transfers[0]})
		self.assertEqual(lot.periodic_quality_check, check.name)

	def test_outbound_block_trigger_does_not_stop_a_retest_transfer(self):
		from erpnext.stock.doctype.quality_trigger.test_quality_trigger import make_quality_trigger

		qc = make_qc_warehouse("_Test QC Retest Block WH")
		store = make_warehouse("_Test QC Retest Block Store", quality_warehouse=qc)
		item = make_retest_item("TQRB-.####")
		make_periodic_quality_check(item_code=item)

		make_stock_entry(item_code=item, qty=3, to_warehouse=store, purpose="Material Receipt", rate=100)
		batch = frappe.get_all("Batch", filters={"item": item}, pluck="name")[0]
		frappe.db.set_value("Batch", batch, "next_quality_inspection_date", add_days(today(), -1))

		# stock leaving the store needs an inspection, but not to move into inspection
		make_quality_trigger(
			item_code=item,
			events=[{"document_type": "Stock Entry", "direction": "Outbound", "action": "Block"}],
			warehouse=store,
		)

		self.assertTrue(quarantine_batch_for_retest(item, batch))
		self.assertEqual(get_qty(item, store), 0)
		self.assertEqual(get_qty(item, qc), 3)
