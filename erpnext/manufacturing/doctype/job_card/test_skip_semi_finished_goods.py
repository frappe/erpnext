import frappe
from frappe.utils import add_days, flt, today

from erpnext.manufacturing.doctype.job_card.mapper import make_stock_entry as make_transfer_entry
from erpnext.manufacturing.doctype.routing.test_routing import setup_operations
from erpnext.manufacturing.doctype.work_order.test_work_order import make_wo_order_test_record
from erpnext.stock.doctype.item.test_item import make_item
from erpnext.stock.doctype.stock_entry.stock_entry_utils import make_stock_entry
from erpnext.tests.utils import ERPNextTestSuite

MIXING = {"operation": "_Test Skip SFG Mixing", "workstation": "_Test Workstation Without Costs"}
PACKING = {"operation": "_Test Skip SFG Packing", "workstation": "_Test Workstation Without Costs"}


class TestSkipSemiFinishedGoods(ERPNextTestSuite):
	def setUp(self):
		self.company, self.warehouse, self.hour_rates = "_Test Company", "Stores - _TC", (600, 300)
		setup_operations([MIXING, PACKING])
		self.flour = make_item("_Test Skip SFG Flour", {"is_stock_item": 1, "valuation_method": "FIFO"}).name
		self.carton = make_item("_Test Skip SFG Carton", {"is_stock_item": 1}).name
		self.cake = make_item("_Test Skip SFG Cake", {"is_stock_item": 1}).name

	def make_bom(self, **values):
		bom = frappe.get_doc(
			{
				"doctype": "BOM",
				"item": self.cake,
				"company": self.company,
				"currency": "INR",
				"quantity": 1,
				"with_operations": 1,
				"track_semi_finished_goods": 1,
				"skip_semi_finished_goods": 1,
				"items": [
					{"item_code": self.flour, "qty": 2, "rate": 100, "operation_row_id": 1},
					{"item_code": self.carton, "qty": 1, "rate": 50, "operation_row_id": 2},
				],
				"operations": [
					dict(MIXING, time_in_mins=60, hour_rate=self.hour_rates[0], sequence_id=1),
					dict(PACKING, time_in_mins=60, hour_rate=self.hour_rates[1], sequence_id=2),
				],
				**values,
			}
		)
		return bom.insert()

	def make_work_order(self, qty=5, **values):
		bom = self.make_bom(**values)
		bom.submit()
		make_stock_entry(
			item_code=self.flour,
			target=self.warehouse,
			qty=2 * qty,
			basic_rate=100,
			posting_date=add_days(today(), -2),
		)
		make_stock_entry(item_code=self.carton, target=self.warehouse, qty=qty, basic_rate=50)
		return make_wo_order_test_record(
			production_item=self.cake,
			bom_no=bom.name,
			qty=qty,
			company=self.company,
			skip_transfer=1,
			source_warehouse=self.warehouse,
			wip_warehouse=self.warehouse,
			fg_warehouse=self.warehouse,
		)

	def complete_step(self, work_order, index, qty, hour):
		job_card = frappe.get_doc(
			"Job Card", {"work_order": work_order.name, "operation_id": work_order.operations[index].name}
		)
		job_card.for_quantity = qty
		job_card.append(
			"time_logs",
			{
				"from_time": f"2024-03-0{hour} 08:00:00",
				"to_time": f"2024-03-0{hour} 09:00:00",
				"completed_qty": qty,
			},
		)
		job_card.submit()
		return job_card

	def make_entry(self, job_card, qty=None):
		job_card.reload()
		entry = frappe.get_doc(job_card.make_stock_entry_for_semi_fg_item())
		if qty:
			for row in entry.items:
				row.qty = row.transfer_qty = row.qty * qty / entry.fg_completed_qty
			entry.fg_completed_qty = qty

		entry.submit()
		return entry

	def get_finished_good_value(self, entry):
		return flt(
			frappe.db.get_value(
				"Stock Ledger Entry",
				{"voucher_no": entry.name, "item_code": self.cake, "is_cancelled": 0},
				"stock_value_difference",
			)
		)

	def test_bom_keeps_output_item_only_on_last_step(self):
		bom = self.make_bom()
		self.assertEqual([row.finished_good for row in bom.operations], [None, self.cake])
		self.assertEqual([row.is_final_finished_good for row in bom.operations], [0, 1])

	def test_bom_needs_last_step_at_the_end(self):
		bom = self.make_bom()
		bom.operations[0].is_final_finished_good = 1
		bom.operations[1].is_final_finished_good = 0
		self.assertRaises(frappe.ValidationError, bom.save)

	def test_bom_rejects_subcontracted_step_without_item(self):
		bom = self.make_bom()
		bom.operations[0].is_subcontracted = 1
		self.assertRaises(frappe.ValidationError, bom.save)

	@ERPNextTestSuite.change_settings("Manufacturing Settings", {"material_consumption": 0})
	def test_skipped_step_consumes_its_materials(self):
		work_order = self.make_work_order()
		job_card = self.complete_step(work_order, 0, 5, 1)
		entry = self.make_entry(job_card)

		self.assertEqual(entry.purpose, "Material Consumption for Manufacture")
		self.assertEqual([(row.item_code, row.qty) for row in entry.items], [(self.flour, 10)])
		job_card.reload()
		self.assertEqual(job_card.items[0].consumed_qty, 10)
		self.assertEqual(job_card.manufactured_qty, 5)
		self.assertEqual(job_card.status, "Completed")

	def test_skipped_step_consumes_what_was_transferred(self):
		frappe.db.set_single_value("Manufacturing Settings", "backflush_raw_materials_based_on", "BOM")
		frappe.db.set_single_value("Manufacturing Settings", "job_card_excess_transfer", 1)
		work_order = self.make_work_order(backflush_based_on="Material Transferred for Manufacture")
		work_order.cancel()
		work_order = frappe.copy_doc(work_order)
		work_order.update({"skip_transfer": 0, "wip_warehouse": "_Test Warehouse - _TC"})
		for row in work_order.operations:
			row.skip_material_transfer = 0
		work_order.submit()
		job_card = frappe.get_doc(
			"Job Card", {"work_order": work_order.name, "operation_id": work_order.operations[0].name}
		)
		make_stock_entry(item_code=self.flour, target=self.warehouse, qty=1, basic_rate=100)
		transfer = frappe.get_doc(make_transfer_entry(job_card.name))
		transfer.items[0].qty = transfer.items[0].transfer_qty = 11
		transfer.submit()

		entry = self.make_entry(self.complete_step(work_order, 0, 5, 1))
		self.assertEqual([(row.item_code, row.qty) for row in entry.items], [(self.flour, 11)])

	def test_last_step_carries_cost_of_skipped_step(self):
		work_order = self.make_work_order()
		self.make_entry(self.complete_step(work_order, 0, 5, 1))
		entry = self.make_entry(self.complete_step(work_order, 1, 5, 2))

		carried = [(row.operation_id, row.amount) for row in entry.additional_costs if row.has_carried_cost]
		self.assertEqual(carried, [(work_order.operations[0].name, 1000)])
		self.assertEqual(self.get_finished_good_value(entry), 1000 + 250 + 600 + 300)

	def test_carried_cost_follows_repost_of_consumed_material(self):
		work_order = self.make_work_order()
		consumption = self.make_entry(self.complete_step(work_order, 0, 5, 1))
		entry = self.make_entry(self.complete_step(work_order, 1, 5, 2))

		make_stock_entry(
			item_code=self.flour,
			target=self.warehouse,
			qty=10,
			basic_rate=160,
			posting_date=add_days(today(), -3),
		)

		consumed_value = frappe.db.get_value(
			"Stock Ledger Entry",
			{"voucher_no": consumption.name, "is_cancelled": 0},
			"stock_value_difference",
		)
		self.assertEqual(consumed_value, -1600)
		entry.reload()
		carried = [row.amount for row in entry.additional_costs if row.has_carried_cost]
		self.assertEqual(carried, [1600])
		self.assertEqual(self.get_finished_good_value(entry), 1600 + 250 + 600 + 300)

	def test_partial_entries_carry_their_share(self):
		work_order = self.make_work_order()
		self.make_entry(self.complete_step(work_order, 0, 5, 1))
		job_card = self.complete_step(work_order, 1, 5, 2)
		first = self.make_entry(job_card, qty=2)
		second = self.make_entry(job_card)

		self.assertEqual([row.amount for row in first.additional_costs if row.has_carried_cost], [400])
		self.assertEqual([row.amount for row in second.additional_costs if row.has_carried_cost], [600])

	def test_consumption_entry_cannot_be_cancelled_while_carried(self):
		work_order = self.make_work_order()
		consumption = self.make_entry(self.complete_step(work_order, 0, 5, 1))
		self.make_entry(self.complete_step(work_order, 1, 5, 2))

		consumption.reload()
		self.assertRaises(frappe.ValidationError, consumption.cancel)

	def test_difference_account_of_consumption_entry_is_fixed_while_carried(self):
		self.company, self.warehouse, self.hour_rates = (
			"_Test Company with perpetual inventory",
			"Stores - TCP1",
			(0, 0),
		)
		work_order = self.make_work_order()
		consumption = self.make_entry(self.complete_step(work_order, 0, 5, 1))
		self.make_entry(self.complete_step(work_order, 1, 5, 2))

		consumption.reload()
		consumption.items[0].expense_account = "Miscellaneous Expenses - TCP1"
		self.assertRaisesRegex(frappe.ValidationError, "carries the cost", consumption.save)

	def test_last_step_carries_whole_cost_after_process_loss(self):
		work_order = self.make_work_order()
		job_card = frappe.get_doc(
			"Job Card", {"work_order": work_order.name, "operation_id": work_order.operations[0].name}
		)
		job_card.append("time_logs", {"from_time": "2024-03-01 08:00:00"})
		job_card.save()
		job_card.complete_job_card(
			qty=4, for_quantity=5, pending_qty=0, process_loss_qty=1, end_time="2024-03-01 09:00:00"
		)
		job_card.reload()
		job_card.submit()
		self.make_entry(job_card)
		entry = self.make_entry(self.complete_step(work_order, 1, 4, 2))

		self.assertEqual([row.amount for row in entry.additional_costs if row.has_carried_cost], [1000])

	def test_carried_cost_moves_out_of_stock_adjustment_account(self):
		self.company, self.warehouse, self.hour_rates = (
			"_Test Company with perpetual inventory",
			"Stores - TCP1",
			(0, 0),
		)
		work_order = self.make_work_order()
		consumption = self.make_entry(self.complete_step(work_order, 0, 5, 1))
		entry = self.make_entry(self.complete_step(work_order, 1, 5, 2))

		balances = {}
		for row in frappe.get_all(
			"GL Entry",
			filters={"voucher_no": ("in", [consumption.name, entry.name]), "is_cancelled": 0},
			fields=["voucher_no", "account", "debit", "credit"],
		):
			balances[row.account] = balances.get(row.account, 0) + row.debit - row.credit

		self.assertEqual(balances.get("Stock Adjustment - TCP1", 0), 0)
		self.assertEqual(balances["Stock In Hand - TCP1"], 0)
