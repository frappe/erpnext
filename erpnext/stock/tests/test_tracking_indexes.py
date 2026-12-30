# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt

from unittest.mock import patch

import frappe

from erpnext.stock.doctype.inventory_bundle_entry import inventory_bundle_entry
from erpnext.stock.serial_batch_bundle import tracking_indexes
from erpnext.tests.utils import ERPNextTestSuite

BATCH_INDEX = ["warehouse", "batch_no", "posting_datetime"]
SERIAL_INDEX = ["serial_no", "posting_datetime"]


class TestTrackingIndexes(ERPNextTestSuite):
	def get_added_indexes(self, serial_no, batch, rack_and_bin=0, existing=()):
		"""Adding a real index commits the test transaction."""
		frappe.db.set_single_value(
			"Stock Settings",
			{"enable_serial_no": serial_no, "enable_batch": batch, "enable_rack_and_bin": rack_and_bin},
		)
		with (
			patch.object(
				tracking_indexes, "has_index", lambda doctype, fields, index_name: fields in existing
			),
			patch.object(frappe.db, "add_index") as add_index,
		):
			inventory_bundle_entry.on_doctype_update()

		return [call.args for call in add_index.call_args_list]

	def test_only_batch_index_is_added_when_only_batch_is_enabled(self):
		self.assertEqual(
			self.get_added_indexes(serial_no=0, batch=1), [("Inventory Bundle Entry", BATCH_INDEX, None)]
		)

	def test_location_indexes_are_added_when_rack_and_bin_is_enabled(self):
		names = [index[2] for index in self.get_added_indexes(serial_no=0, batch=0, rack_and_bin=1)]
		self.assertEqual(names, ["item_location_qty_index", "location_item_qty_index"])

	def test_no_index_is_added_when_tracking_is_disabled(self):
		self.assertEqual(self.get_added_indexes(serial_no=0, batch=0), [])

	def test_existing_index_is_not_added_again(self):
		self.assertEqual(
			self.get_added_indexes(serial_no=1, batch=1, existing=[BATCH_INDEX]),
			[("Inventory Bundle Entry", SERIAL_INDEX, None)],
		)

	def test_index_job_is_queued_only_for_missing_indexes(self):
		for has_index, queued in ((True, 0), (False, 1)):
			with (
				self.subTest(has_index=has_index),
				patch.object(tracking_indexes, "has_index", return_value=has_index),
				patch.object(frappe, "enqueue") as enqueue,
			):
				frappe.get_doc("Stock Settings").save()
				jobs = [
					call
					for call in enqueue.call_args_list
					if call.args and call.args[0] == tracking_indexes.add_indexes_for_enabled_settings
				]
				self.assertEqual(len(jobs), queued)

	def test_has_index_reads_the_database(self):
		self.assertFalse(tracking_indexes.has_index("Inventory Bundle Entry", ["qty", "idx"]))
		self.assertTrue(tracking_indexes.has_index("Inventory Bundle Entry", BATCH_INDEX))
