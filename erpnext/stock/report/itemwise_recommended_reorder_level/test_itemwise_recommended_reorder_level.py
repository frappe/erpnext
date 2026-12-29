# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and Contributors
# See license.txt

import frappe
from frappe.utils import flt

from erpnext.stock.doctype.stock_entry.stock_entry_utils import make_stock_entry
from erpnext.stock.report.itemwise_recommended_reorder_level.itemwise_recommended_reorder_level import (
	execute,
)
from erpnext.tests.utils import ERPNextTestSuite

WAREHOUSE = "Stores - _TC"


class TestItemwiseRecommendedReorderLevel(ERPNextTestSuite):
	def run_report(self, **extra):
		filters = frappe._dict({"from_date": "2026-06-01", "to_date": "2026-06-10"})
		filters.update(extra)
		return execute(filters)[1]

	def find_row(self, data, item_code):
		for row in data:
			if row[0] == item_code:
				return row
		return None

	def make_lead_time(self, item_code, **kwargs):
		frappe.get_doc({"doctype": "Item Lead Time", "item_code": item_code, **kwargs}).insert()

	def test_consumption_drives_recommendation(self):
		item = "_Test Item"
		frappe.db.set_value("Item", item, "safety_stock", 5)
		self.make_lead_time(
			item,
			purchase_time=10,
			supplier_lead_times=[
				{"supplier": "_Test Supplier", "purchase_time": 2, "buffer_time": 1, "is_default": 1}
			],
		)

		# Receive stock, then issue a known total across dates inside the report window.
		make_stock_entry(item_code=item, to_warehouse=WAREHOUSE, qty=100, rate=10, posting_date="2026-06-01")
		make_stock_entry(item_code=item, from_warehouse=WAREHOUSE, qty=20, posting_date="2026-06-03")
		make_stock_entry(item_code=item, from_warehouse=WAREHOUSE, qty=30, posting_date="2026-06-07")

		data = self.run_report(item_group="All Item Groups")
		row = self.find_row(data, item)
		self.assertIsNotNone(row, msg=f"Item {item} not found in report")

		float_precision = frappe.db.get_default("float_precision")
		# Window 2026-06-01..2026-06-10 inclusive => diff = 10 days.
		diff = 10
		total_outgoing = 50.0  # 20 + 30 issued
		expected_avg = flt(total_outgoing / diff, float_precision)  # 5.0
		expected_reorder = (expected_avg * 3) + 5  # avg * lead_time_days + safety_stock = 20

		# Row shape: [item, item_name, item_group, brand, description,
		#   safety_stock, lead_time_days, consumed, delivered, total_outgoing,
		#   avg_daily_outgoing, reorder_level]
		self.assertEqual(flt(row[7]), total_outgoing)  # consumed
		self.assertEqual(flt(row[8]), 0.0)  # delivered
		self.assertEqual(flt(row[9]), total_outgoing)  # total outgoing
		self.assertEqual(flt(row[10]), expected_avg)  # avg daily outgoing
		self.assertEqual(flt(row[11]), expected_reorder)  # reorder level

	def test_no_consumption_yields_zero_outgoing(self):
		item = "_Test Item 2"
		frappe.db.set_value("Item", item, "safety_stock", 5)
		self.make_lead_time(item, purchase_time=3)
		make_stock_entry(item_code=item, to_warehouse=WAREHOUSE, qty=100, rate=10, posting_date="2026-06-01")

		row = self.find_row(self.run_report(), item)
		self.assertIsNotNone(row)
		self.assertEqual(flt(row[9]), 0.0)  # total outgoing
		self.assertEqual(flt(row[10]), 0.0)  # avg daily outgoing
		# With no consumption, reorder level falls back to safety_stock only.
		self.assertEqual(flt(row[11]), 5.0)

	def test_bundle_deliveries_count_for_their_components(self):
		from erpnext.stock.doctype.delivery_note.test_delivery_note import create_delivery_note
		from erpnext.stock.doctype.packed_item.test_packed_item import create_product_bundle

		bundle, components = create_product_bundle([1])
		make_stock_entry(
			item_code=components[0], to_warehouse=WAREHOUSE, qty=10, rate=100, posting_date="2026-06-01"
		)
		create_delivery_note(item_code=bundle, qty=5, warehouse=WAREHOUSE, posting_date="2026-06-05")

		row = self.find_row(self.run_report(), components[0])

		self.assertEqual(flt(row[8]), 5)

	def test_purchase_returns_are_not_consumption(self):
		from erpnext.stock.doctype.item.test_item import make_item
		from erpnext.stock.doctype.purchase_receipt.mapper import make_purchase_return
		from erpnext.stock.doctype.purchase_receipt.test_purchase_receipt import make_purchase_receipt

		item = make_item(properties={"is_stock_item": 1}).name
		receipt = make_purchase_receipt(item_code=item, qty=10, rate=10, posting_date="2026-06-02")
		purchase_return = make_purchase_return(receipt.name)
		purchase_return.items[0].qty = -2
		purchase_return.posting_date = "2026-06-03"
		purchase_return.set_posting_time = 1
		purchase_return.submit()

		row = self.find_row(self.run_report(), item)

		self.assertEqual(flt(row[7]), 0)

	def test_stock_reconciliation_is_not_consumption(self):
		from erpnext.stock.doctype.item.test_item import make_item
		from erpnext.stock.doctype.stock_reconciliation.test_stock_reconciliation import (
			create_stock_reconciliation,
		)

		batch_item = make_item(properties={"has_batch_no": 1}).name
		batch_no = frappe.get_doc(doctype="Batch", item=batch_item, batch_id=f"{batch_item}-01").insert().name
		plain_item = make_item(properties={"is_stock_item": 1}).name
		make_stock_entry(
			item_code=batch_item,
			to_warehouse=WAREHOUSE,
			qty=10,
			rate=10,
			batch_no=batch_no,
			posting_date="2026-06-02",
		)
		make_stock_entry(
			item_code=plain_item, to_warehouse=WAREHOUSE, qty=10, rate=10, posting_date="2026-06-02"
		)

		# a batch row is posted as an outgoing leg for the old qty followed by the new qty
		reco = create_stock_reconciliation(
			item_code=batch_item,
			warehouse=WAREHOUSE,
			qty=12,
			rate=10,
			batch_no=batch_no,
			posting_date="2026-06-05",
		)
		self.assertTrue(
			frappe.db.exists(
				"Stock Ledger Entry", {"voucher_no": reco.name, "actual_qty": -10, "is_cancelled": 0}
			)
		)
		create_stock_reconciliation(
			item_code=plain_item, warehouse=WAREHOUSE, qty=7, rate=10, posting_date="2026-06-05"
		)

		data = self.run_report()
		for item in (batch_item, plain_item):
			row = self.find_row(data, item)
			self.assertEqual((flt(row[7]), flt(row[9])), (0, 0))  # consumed, total outgoing

	def consumed_today(self, item_code):
		from frappe.utils import today

		row = self.find_row(self.run_report(from_date=today(), to_date=today()), item_code)
		return flt(row[7]) if row else 0

	def test_subcontracting_receipt_consumption_counts_but_its_return_does_not(self):
		import copy

		from erpnext.controllers.sales_and_purchase_return import make_return_doc
		from erpnext.controllers.tests.test_subcontracting_controller import (
			get_rm_items,
			get_subcontracting_order,
			make_stock_in_entry,
			make_stock_transfer_entry,
		)
		from erpnext.subcontracting.doctype.subcontracting_order.subcontracting_order import (
			make_subcontracting_receipt,
		)

		sco = get_subcontracting_order()
		rm_items = get_rm_items(sco.supplied_items)
		itemwise_details = make_stock_in_entry(rm_items=rm_items)
		make_stock_transfer_entry(
			sco_no=sco.name, rm_items=rm_items, itemwise_details=copy.deepcopy(itemwise_details)
		)
		receipt = make_subcontracting_receipt(sco.name)
		receipt.save()
		raw_material = receipt.supplied_items[0].rm_item_code
		finished_good = receipt.items[0].item_code
		before = {item: self.consumed_today(item) for item in (raw_material, finished_good)}

		receipt.submit()
		make_return_doc("Subcontracting Receipt", receipt.name).submit()

		expected_rm = sum(
			row.consumed_qty for row in receipt.supplied_items if row.rm_item_code == raw_material
		)
		self.assertEqual(self.consumed_today(raw_material) - before[raw_material], expected_rm)
		self.assertEqual(self.consumed_today(finished_good), before[finished_good])

	def test_from_date_after_to_date_is_refused_with_the_right_message(self):
		self.assertRaisesRegex(
			frappe.ValidationError,
			"From Date must be before To Date",
			self.run_report,
			from_date="2026-06-10",
			to_date="2026-06-01",
		)
