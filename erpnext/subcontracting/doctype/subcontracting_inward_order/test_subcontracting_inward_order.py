# Copyright (c) 2025, Frappe Technologies Pvt. Ltd. and Contributors
# See license.txt

import frappe

from erpnext.manufacturing.doctype.work_order.work_order import make_stock_entry as make_stock_entry_from_wo
from erpnext.selling.doctype.sales_order.sales_order import make_subcontracting_inward_order
from erpnext.selling.doctype.sales_order.test_sales_order import make_sales_order
from erpnext.stock.doctype.item.test_item import make_item
from erpnext.stock.doctype.stock_entry.stock_entry import take_reserved_entries
from erpnext.stock.doctype.stock_entry.stock_entry_utils import make_stock_entry
from erpnext.stock.doctype.warehouse.test_warehouse import create_warehouse
from erpnext.stock.serial_batch_bundle import get_batch_nos
from erpnext.subcontracting.doctype.subcontracting_order.test_subcontracting_order import (
	make_subcontracted_variant,
)
from erpnext.tests.permission_test_utils import (
	OTHER_COMPANY,
	as_user,
	make_company_fenced_user,
	make_fenced_user,
)
from erpnext.tests.utils import ERPNextTestSuite


class IntegrationTestSubcontractingInwardOrder(ERPNextTestSuite):
	"""
	Integration tests for SubcontractingInwardOrder.
	Use this class for testing interactions between multiple components.
	"""

	def setUp(self):
		create_test_data()
		make_stock_entry(
			item_code="Self RM", qty=100, to_warehouse="Stores - _TC", purpose="Material Receipt"
		)
		return super().setUp()

	def test_service_item_in_a_larger_uom_can_be_fully_subcontracted(self):
		item_list = [
			{
				"item_code": "Service Item 1",
				"qty": 1,
				"uom": "Box",
				"conversion_factor": 12,
				"fg_item": "Basic FG Item",
				"fg_item_qty": 12,
			}
		]
		so = make_sales_order(is_subcontracted=1, item_list=item_list)
		scio = make_subcontracting_inward_order(so.name)
		scio.items[0].delivery_warehouse = "_Test Warehouse - _TC"
		scio.submit()

		self.assertEqual(scio.items[0].qty, 12)

	def test_manufacture_cancel_releases_its_finished_good_reservation(self):
		so, scio = create_so_scio()
		frappe.new_doc("Stock Entry").update(scio.make_rm_stock_entry_inward()).submit()
		scio.reload()
		wo = frappe.get_doc("Work Order", scio.make_work_order()[0])
		wo.skip_transfer = 1
		wo.required_items[-1].source_warehouse = "Stores - _TC"
		wo.submit()
		manufacture = frappe.new_doc("Stock Entry").update(make_stock_entry_from_wo(wo.name, "Manufacture"))
		manufacture.submit()
		reservation = {"from_voucher_no": manufacture.name, "docstatus": 1}
		self.assertTrue(frappe.db.exists("Stock Reservation Entry", reservation))

		manufacture.cancel()

		self.assertFalse(frappe.db.exists("Stock Reservation Entry", reservation))

	def test_delivery_cancel_reopens_only_its_own_reservation(self):
		self.assertEqual(cancel_one_of_two_deliveries(-1), [(3, 3), (2, 0)])

	def test_first_delivery_cancel_reopens_only_its_own_reservation(self):
		self.assertEqual(cancel_one_of_two_deliveries(0), [(3, 0), (2, 2)])

	def test_delivery_cancel_replays_an_earlier_cancelled_delivery(self):
		scio = make_scio_with_two_manufactures()
		first = make_delivery_of_qty(scio, 3)
		second = make_delivery_of_qty(scio, 2)
		first.cancel()
		make_delivery_of_qty(scio, 3)
		second.cancel()

		self.assertEqual(get_delivered_reservations(scio), [(3, 3), (2, 0)])

	def test_customer_provided_item_cost_field(self):
		so, scio = create_so_scio()

		rm_in = frappe.new_doc("Stock Entry").update(scio.make_rm_stock_entry_inward())
		rm_in.save()
		for item in rm_in.get("items"):
			item.basic_rate = 10
		rm_in.append(
			"additional_costs",
			{
				"expense_account": "Freight and Forwarding Charges - _TC",
				"description": "Test",
				"amount": 100,
			},
		)
		rm_in.submit()

		for item in rm_in.get("items"):
			self.assertEqual(item.customer_provided_item_cost, 15)

	def test_customer_provided_item_cost_with_multiple_receipts(self):
		"""
		Validate that rate is calculated correctly (Weighted Average) when multiple receipts
		occur for the same SCIO Received Item.
		"""
		so, scio = create_so_scio()
		rm_item = "Basic RM"

		# Receipt 1: 5 Qty @ Unit Cost 10
		receive_customer_material(scio, rm_item, 5, 10)
		received_item = next(item for item in scio.received_items if item.rm_item_code == rm_item)
		self.assertEqual(received_item.rate, 10)

		# Receipt 2: 5 Qty @ Unit Cost 20
		rm_in_2 = receive_customer_material(scio, rm_item, 5, 20)

		# Check 2: Rate should be Weighted Average
		# (5 * 10 + 5 * 20) / 10 = 150 / 10 = 15
		received_item = next(item for item in scio.received_items if item.rm_item_code == rm_item)
		self.assertEqual(received_item.rate, 15)

		# Cancel Receipt 2: Rate should revert to original
		# (15 * 10 - 20 * 5) / 5 = 50 / 5 = 10
		rm_in_2.cancel()
		scio.reload()
		received_item = next(item for item in scio.received_items if item.rm_item_code == rm_item)
		self.assertEqual(received_item.received_qty, 5)
		self.assertEqual(received_item.rate, 10)

	def test_customer_provided_item_rate_with_return_between_receipts(self):
		"""Weight the average rate on the on-hand balance, not gross received_qty.

		Receive 10 @ 100, return 5, receive 6 @ 130:
		    balance-weighted (correct) = (5 * 100 + 6 * 130) / 11 = 116.36
		    gross-weighted   (wrong)   = (10 * 100 + 6 * 130) / 16 = 111.25
		"""
		so, scio = create_so_scio()
		rm_item = "Basic RM"

		# Receipt 1: 10 @ 100
		receive_customer_material(scio, rm_item, 10, 100)
		received_item = next(item for item in scio.received_items if item.rm_item_code == rm_item)
		self.assertEqual(received_item.rate, 100)

		# Return 5 to the customer
		rm_return = frappe.new_doc("Stock Entry").update(scio.make_rm_return())
		rm_return.items = [item for item in rm_return.items if item.item_code == rm_item]
		rm_return.items[0].qty = 5
		rm_return.items[0].transfer_qty = 5
		rm_return.submit()
		scio.reload()

		received_item = next(item for item in scio.received_items if item.rm_item_code == rm_item)
		self.assertEqual(received_item.returned_qty, 5)

		# Receipt 2: 6 @ 130 — must weight against the balance of 5, not gross 10
		receive_customer_material(scio, rm_item, 6, 130)
		received_item = next(item for item in scio.received_items if item.rm_item_code == rm_item)
		self.assertAlmostEqual(received_item.rate, (5 * 100 + 6 * 130) / 11, places=2)

	def test_add_extra_customer_provided_item(self):
		so, scio = create_so_scio()

		rm_in = frappe.new_doc("Stock Entry").update(scio.make_rm_stock_entry_inward())
		rm_in.save()
		rm_in.append(
			"items",
			{
				"item_code": "Basic RM 2",
				"qty": 5,
				"t_warehouse": rm_in.items[0].t_warehouse,
				"basic_rate": 10,
				"transfer_qty": 5,
				"uom": "Nos",
				"conversion_factor": 1,
				"against_fg": scio.items[0].name,
			},
		)
		rm_in.submit()

		scio.reload()
		self.assertTrue(
			next((item for item in scio.received_items if item.rm_item_code == "Basic RM 2"), None)
		)

	def test_stock_user_can_receive_extra_customer_provided_item(self):
		so, scio = create_so_scio()
		stock_user = make_fenced_user(
			"scio-extra-stock@example.com", ["Stock User", "Stock Manager", "Item Manager"]
		)

		with as_user(stock_user):
			rm_in = frappe.new_doc("Stock Entry").update(scio.make_rm_stock_entry_inward())
			for item in rm_in.items:
				item.basic_rate = 10
			rm_in.append(
				"items",
				{
					"item_code": "Basic RM 2",
					"qty": 5,
					"t_warehouse": rm_in.items[0].t_warehouse,
					"basic_rate": 10,
					"against_fg": scio.items[0].name,
				},
			)
			rm_in.insert()
			rm_in.submit()

		scio.reload()
		self.assertTrue(
			next((item for item in scio.received_items if item.rm_item_code == "Basic RM 2"), None)
		)

	def test_stock_user_can_cancel_receipt_of_extra_customer_provided_item(self):
		so, scio = create_so_scio()
		stock_user = make_fenced_user(
			"scio-extra-cancel@example.com", ["Stock User", "Stock Manager", "Item Manager"]
		)

		with as_user(stock_user):
			rm_in = frappe.new_doc("Stock Entry").update(scio.make_rm_stock_entry_inward())
			for item in rm_in.items:
				item.basic_rate = 10
			rm_in.append(
				"items",
				{
					"item_code": "Basic RM 2",
					"qty": 5,
					"t_warehouse": rm_in.items[0].t_warehouse,
					"basic_rate": 10,
					"against_fg": scio.items[0].name,
				},
			)
			rm_in.insert()
			rm_in.submit()
			rm_in.cancel()

		scio.reload()
		self.assertFalse(
			next((item for item in scio.received_items if item.rm_item_code == "Basic RM 2"), None)
		)

	def test_manufacturing_user_can_manufacture_with_extra_own_item(self):
		make_stock_entry(
			item_code="Self RM 2", qty=5, to_warehouse="Stores - _TC", purpose="Material Receipt"
		)
		so, scio = create_so_scio()
		frappe.new_doc("Stock Entry").update(scio.make_rm_stock_entry_inward()).submit()

		scio.reload()
		wo = frappe.get_doc("Work Order", scio.make_work_order()[0])
		wo.skip_transfer = 1
		next(
			item for item in wo.required_items if item.item_code == "Self RM"
		).source_warehouse = "Stores - _TC"
		wo.submit()
		manufacturing_user = make_fenced_user(
			"scio-extra-manufacturing@example.com", ["Manufacturing User", "Stock User"]
		)

		with as_user(manufacturing_user):
			manufacture = frappe.new_doc("Stock Entry").update(
				make_stock_entry_from_wo(wo.name, "Manufacture")
			)
			manufacture.append(
				"items",
				{"item_code": "Self RM 2", "qty": 5, "s_warehouse": "Stores - _TC", "basic_rate": 10},
			)
			manufacture.insert()
			manufacture.submit()

		scio.reload()
		self.assertTrue(
			next((item for item in scio.received_items if item.rm_item_code == "Self RM 2"), None)
		)

	def test_add_extra_item_during_manufacture(self):
		make_stock_entry(
			item_code="Self RM 2", qty=5, to_warehouse="Stores - _TC", purpose="Material Receipt"
		)
		so, scio = create_so_scio()
		frappe.new_doc("Stock Entry").update(scio.make_rm_stock_entry_inward()).submit()

		scio.reload()
		wo = frappe.get_doc("Work Order", scio.make_work_order()[0])
		wo.skip_transfer = 1
		next(
			item for item in wo.required_items if item.item_code == "Self RM"
		).source_warehouse = "Stores - _TC"
		wo.submit()

		manufacture = frappe.new_doc("Stock Entry").update(make_stock_entry_from_wo(wo.name, "Manufacture"))
		manufacture.save()
		frappe.new_doc(
			"Stock Entry Detail",
			parent=manufacture.name,
			parenttype="Stock Entry",
			parentfield="items",
			idx=6,
			item_code="Self RM 2",
			qty=5,
			s_warehouse="Stores - _TC",
			basic_rate=10,
			transfer_qty=5,
			uom="Nos",
			conversion_factor=1,
			cost_center="Main - _TC",
		).insert()
		manufacture.reload()
		manufacture.submit()
		scio.reload()
		self.assertTrue(
			next((item for item in scio.received_items if item.rm_item_code == "Self RM 2"), None)
		)

	def test_work_order_creation_qty(self):
		new_bom = frappe.copy_doc(frappe.get_doc("BOM", "BOM-Basic FG Item-001"))
		new_bom.items = new_bom.items[:3]
		new_bom.items[1].qty = 2
		new_bom.items[2].qty = 3
		new_bom.submit()
		sc_bom = frappe.get_doc("Subcontracting BOM", "SB-0001")
		sc_bom.finished_good_bom = new_bom.name
		sc_bom.save()

		so, scio = create_so_scio()

		rm_in = frappe.new_doc("Stock Entry").update(scio.make_rm_stock_entry_inward())
		rm_in.items[0].qty = 3
		rm_in.items[1].qty = 5
		rm_in.items[2].qty = 12
		rm_in.submit()

		scio.reload()
		wo = frappe.get_doc("Work Order", scio.make_work_order()[0])
		self.assertEqual(wo.qty, 2)

	def test_customer_material_on_two_bom_rows(self):
		new_bom = frappe.copy_doc(frappe.get_doc("BOM", "BOM-Basic FG Item-001"))
		new_bom.items = new_bom.items[:1]
		new_bom.append("items", {"item_code": "Basic RM", "qty": 2})
		new_bom.submit()
		sc_bom = frappe.get_doc("Subcontracting BOM", {"finished_good": "Basic FG Item"})
		sc_bom.finished_good_bom = new_bom.name
		sc_bom.save()

		so, scio = create_so_scio()
		frappe.new_doc("Stock Entry").update(scio.make_rm_stock_entry_inward()).submit()
		scio.reload()
		wo = frappe.get_doc("Work Order", scio.make_work_order()[0])
		wo.skip_transfer = 1
		wo.submit()
		manufacture = frappe.new_doc("Stock Entry").update(make_stock_entry_from_wo(wo.name, "Manufacture"))
		manufacture.save()
		manufacture.process_loss_qty = 1
		manufacture.items[-1].qty = 4
		manufacture.submit()

		scio.reload()
		self.assertEqual(
			[(d.required_qty, d.received_qty, d.work_order_qty, d.consumed_qty) for d in scio.received_items],
			[(15, 15, 15, 15)],
		)
		self.assertEqual([d.qty for d in scio.make_rm_stock_entry_inward().get("items")], [3])

	def test_raw_material_received_ignores_excess_of_one_material(self):
		so, scio = create_so_scio()
		rm_in = frappe.new_doc("Stock Entry").update(scio.make_rm_stock_entry_inward())
		rm_in.items = [item for item in rm_in.items if item.item_code == "Basic RM"]
		rm_in.items[0].qty = 20
		rm_in.submit()

		scio.reload()
		self.assertEqual(scio.per_raw_material_received, 25)

	def test_additional_material_alone_marks_order_ongoing(self):
		so, scio = create_so_scio()
		rm_in = frappe.new_doc("Stock Entry").update(scio.make_rm_stock_entry_inward())
		rm_in.items = []
		rm_in.append(
			"items",
			{
				"item_code": "Basic RM 2",
				"qty": 5,
				"t_warehouse": scio.customer_warehouse,
				"against_fg": scio.items[0].name,
			},
		)
		rm_in.submit()
		self.assertEqual(frappe.db.get_value(scio.doctype, scio.name, "status"), "Ongoing")

		rm_in.cancel()
		self.assertEqual(frappe.db.get_value(scio.doctype, scio.name, "status"), "Open")

	def test_rm_return(self):
		from erpnext.stock.serial_batch_bundle import get_batch_nos, get_serial_nos

		so, scio = create_so_scio()

		rm_in = frappe.new_doc("Stock Entry").update(scio.make_rm_stock_entry_inward())
		rm_in.items[3].qty = 2
		rm_in.submit()

		serial_nos = get_serial_nos(rm_in.items[3].serial_and_batch_bundle)
		batch_nos = list(get_batch_nos(rm_in.items[3].serial_and_batch_bundle).keys())

		scio.reload()
		rm_in = frappe.new_doc("Stock Entry").update(scio.make_rm_stock_entry_inward())
		backup = rm_in.items[-1]
		rm_in.items.clear()
		rm_in.items.append(backup)

		rm_in.items[0].qty = 1
		rm_in.submit()

		serial_nos += get_serial_nos(rm_in.items[0].serial_and_batch_bundle)
		batch_nos += list(get_batch_nos(rm_in.items[0].serial_and_batch_bundle).keys())

		scio.reload()
		rm_return = frappe.new_doc("Stock Entry").update(scio.make_rm_return())
		rm_return.submit()

		self.assertEqual(
			sorted(get_serial_nos(rm_return.items[-1].serial_and_batch_bundle)), sorted(serial_nos)
		)
		self.assertEqual(
			sorted(list(get_batch_nos(rm_return.items[-1].serial_and_batch_bundle).keys())), sorted(batch_nos)
		)

	def test_rm_return_of_batch_left_after_work_order(self):
		so, scio = create_so_scio()
		frappe.new_doc("Stock Entry").update(scio.make_rm_stock_entry_inward()).submit()
		scio.reload()
		wo = frappe.get_doc("Work Order", scio.make_work_order()[0])
		wo.skip_transfer = 1
		wo.required_items[-1].source_warehouse = "Stores - _TC"
		wo.qty = 3
		wo.submit()

		scio.reload()
		rm_return = frappe.new_doc("Stock Entry").update(scio.make_rm_return())
		rm_return.items = [item for item in rm_return.items if item.item_code == "RM with Batch"]
		rm_return.submit()

		self.assertEqual(rm_return.items[0].transfer_qty, 2)

	def test_rm_return_cancel_allowed_when_closed_work_order_used_another_batch(self):
		from erpnext.manufacturing.doctype.work_order.work_order import close_work_order
		from erpnext.stock.serial_batch_bundle import get_batch_nos

		so, scio = create_so_scio()
		rm_in = frappe.new_doc("Stock Entry").update(scio.make_rm_stock_entry_inward())
		batch_row = next(item for item in rm_in.items if item.item_code == "RM with Batch")
		batch_row.qty = 3
		rm_in.submit()
		returned_batch = next(iter(get_batch_nos(batch_row.serial_and_batch_bundle)))

		scio.reload()
		rm_return = frappe.new_doc("Stock Entry").update(scio.make_rm_return())
		rm_return.items = [item for item in rm_return.items if item.item_code == "RM with Batch"]
		rm_return.items[0].update(
			{
				"qty": 1,
				"use_serial_batch_fields": 1,
				"batch_no": returned_batch,
				"serial_and_batch_bundle": None,
			}
		)
		rm_return.submit()

		scio.reload()
		rm_in = frappe.new_doc("Stock Entry").update(scio.make_rm_stock_entry_inward())
		rm_in.items = [item for item in rm_in.items if item.item_code == "RM with Batch"]
		rm_in.submit()
		used_batch = next(iter(get_batch_nos(rm_in.items[0].serial_and_batch_bundle)))

		scio.reload()
		wo = frappe.get_doc("Work Order", scio.make_work_order()[0])
		wo.skip_transfer = 1
		wo.required_items[-1].source_warehouse = "Stores - _TC"
		wo.qty = 4
		wo.submit()
		manufacture = frappe.new_doc("Stock Entry").update(
			make_stock_entry_from_wo(wo.name, "Manufacture", 1)
		)
		batch_rows = [item for item in manufacture.items if item.item_code == "RM with Batch"]
		batch_rows[0].update(
			{
				"qty": 1,
				"use_serial_batch_fields": 1,
				"batch_no": used_batch,
				"serial_and_batch_bundle": None,
			}
		)
		for item in batch_rows[1:]:
			manufacture.remove(item)
		manufacture.submit()
		close_work_order(wo.name, "Closed")

		rm_return.reload()
		rm_return.cancel()
		self.assertEqual(rm_return.docstatus, 2)

	def test_rm_return_of_batch_received_twice(self):
		so, scio = create_so_scio()
		batch_no = receive_batch_twice(scio)[0]
		wo = frappe.get_doc("Work Order", scio.make_work_order()[0])
		wo.skip_transfer = 1
		wo.required_items[-1].source_warehouse = "Stores - _TC"
		wo.qty = 1
		wo.submit()

		scio.reload()
		rm_return = frappe.new_doc("Stock Entry").update(scio.make_rm_return())
		rm_return.items = [item for item in rm_return.items if item.item_code == "RM with Batch"]
		rm_return.submit()

		self.assertEqual(rm_return.items[0].transfer_qty, 4)
		entries = frappe.get_all(
			"Serial and Batch Entry",
			filters={
				"parenttype": "Stock Reservation Entry",
				"parent": [
					"in",
					frappe.get_all(
						"Stock Reservation Entry",
						{"voucher_detail_no": rm_return.items[0].scio_detail, "docstatus": 1},
						pluck="name",
					),
				],
				"batch_no": batch_no,
			},
			fields=["qty", "delivered_qty"],
		)
		self.assertEqual([entry.delivered_qty for entry in entries], [entry.qty for entry in entries])

	def test_part_rm_return_of_batch_received_in_two_lots(self):
		so, scio = create_so_scio()
		receive_batch_in_two_lots(scio)
		rm_return = frappe.new_doc("Stock Entry").update(scio.make_rm_return())
		rm_return.items = [item for item in rm_return.items if item.item_code == "RM with Batch"]
		rm_return.items[0].qty = 2
		rm_return.submit()

		bundle = rm_return.items[0].serial_and_batch_bundle
		self.assertEqual(abs(frappe.get_value("Serial and Batch Bundle", bundle, "total_qty")), 2)

	def test_rm_return_draft_with_raised_qty_takes_reserved_batches_up_to_new_qty(self):
		so, scio = create_so_scio()
		first_batch, second_batch = receive_batch_in_two_lots(scio)
		rm_return = frappe.new_doc("Stock Entry").update(scio.make_rm_return())
		rm_return.items = [item for item in rm_return.items if item.item_code == "RM with Batch"]
		rm_return.items[0].update({"qty": 2, "use_serial_batch_fields": 1})
		rm_return.save()

		rm_return.items[0].qty = 5
		rm_return.save()
		rm_return.submit()

		self.assertEqual(get_picked_batches(rm_return), [{first_batch: 3, second_batch: 2}])

	def test_fg_return_takes_batches_up_to_their_delivered_qty(self):
		first, second = (
			frappe.get_doc(doctype="Batch", item="RM with Batch", batch_id=frappe.generate_hash(length=10))
			.insert()
			.name
			for _ in range(2)
		)
		reservation = frappe.get_doc(
			doctype="Stock Reservation Entry",
			voucher_detail_no="_FG Return Row",
			docstatus=1,
			sb_entries=[
				{"batch_no": first, "warehouse": "_Test Warehouse - _TC", "qty": 5, "delivered_qty": 1},
				{"batch_no": second, "warehouse": "_Test Warehouse - _TC", "qty": 5, "delivered_qty": 2},
			],
		)
		reservation.db_insert()
		for entry in reservation.sb_entries:
			entry.parent = reservation.name
			entry.db_insert()

		fg_return = frappe.new_doc("Stock Entry", purpose="Subcontracting Return")
		fg_return.append("items", {"scio_detail": "_FG Return Row"})
		reserved = fg_return.get_reserved_entries_by_scio_detail()
		_, picked = take_reserved_entries(reserved["_FG Return Row"], 3)
		self.assertEqual(picked, {first: 1, second: 2})

	def test_rm_return_row_with_serial_no_takes_it_before_batch_only_rows(self):
		item_code = "RM with Serial and Batch"
		batch = frappe.get_doc(
			doctype="Batch", item=item_code, batch_id=frappe.generate_hash(length=10)
		).insert()
		first, second = (
			frappe.get_doc(
				doctype="Serial No",
				serial_no=frappe.generate_hash(length=10),
				item_code=item_code,
				batch_no=batch.name,
				company="_Test Company",
			).insert()
			for _ in range(2)
		)
		reservation = frappe.get_doc(
			doctype="Stock Reservation Entry",
			voucher_detail_no="_RM Return Row",
			docstatus=1,
			sb_entries=[
				{
					"serial_no": serial.name,
					"batch_no": batch.name,
					"warehouse": "_Test Warehouse - _TC",
					"qty": 1,
				}
				for serial in (first, second)
			],
		)
		reservation.db_insert()
		for entry in reservation.sb_entries:
			entry.parent = reservation.name
			entry.db_insert()

		rm_return = frappe.new_doc("Stock Entry", purpose="Return Raw Material to Customer")
		for name, entered in (("_batch_row", {}), ("_serial_row", {"serial_no": first.serial_no})):
			rm_return.append(
				"items",
				{
					"name": name,
					"scio_detail": "_RM Return Row",
					"item_code": item_code,
					"transfer_qty": 1,
					"use_serial_batch_fields": 1,
					"batch_no": batch.name,
					**entered,
				},
			)

		serial_nos, _ = rm_return.set_serial_batch_fields_for_subcontracting_inward()
		self.assertEqual(serial_nos, {"_batch_row": [second.name], "_serial_row": [first.name]})

	def test_rm_return_rows_of_one_batch_item_share_reserved_batches(self):
		so, scio = create_so_scio()
		first_batch, second_batch = receive_batch_in_two_lots(scio)
		rm_item = next(item for item in scio.received_items if item.rm_item_code == "RM with Batch")
		# unreserved stock of the first batch must not be returned while reserved stock is pending
		make_stock_entry(
			item_code="RM with Batch",
			qty=1,
			to_warehouse=rm_item.warehouse,
			purpose="Material Receipt",
			batch_no=first_batch,
			basic_rate=10,
		)

		rm_return = frappe.new_doc("Stock Entry").update(scio.make_rm_return())
		rm_return.items = [item for item in rm_return.items if item.item_code == "RM with Batch"]
		rm_return.items[0].qty = 2
		rm_return.append("items", rm_return.items[0].as_dict(no_default_fields=True))
		rm_return.submit()

		self.assertEqual(get_picked_batches(rm_return), [{first_batch: 2}, {first_batch: 1, second_batch: 1}])
		reserved = frappe.get_all(
			"Serial and Batch Entry",
			filters={
				"parenttype": "Stock Reservation Entry",
				"parent": [
					"in",
					frappe.get_all(
						"Stock Reservation Entry",
						{"voucher_detail_no": rm_item.name, "docstatus": 1},
						pluck="name",
					),
				],
			},
			fields=["batch_no", "qty", "delivered_qty"],
		)
		self.assertEqual(
			sorted((d.batch_no, d.qty, d.delivered_qty) for d in reserved),
			sorted([(first_batch, 3, 3), (second_batch, 2, 1)]),
		)

	def test_rm_return_row_with_reduced_bundle_releases_reserved_batches(self):
		so, scio = create_so_scio()
		first_batch, second_batch = receive_batch_in_two_lots(scio)
		rm_return = frappe.new_doc("Stock Entry").update(scio.make_rm_return())
		rm_return.items = [item for item in rm_return.items if item.item_code == "RM with Batch"]
		rm_return.items[0].qty = 4
		rm_return.insert()
		make_outward_bundles(rm_return)
		self.assertEqual(get_picked_batches(rm_return), [{first_batch: 3, second_batch: 1}])

		# the bundled row gives back 3 of its reserved qty to the new row
		rm_return.items[0].qty = 1
		new_row = rm_return.items[0].as_dict(no_default_fields=True)
		new_row.update({"qty": 4, "serial_and_batch_bundle": None, "use_serial_batch_fields": 1})
		rm_return.append("items", new_row)
		rm_return.submit()

		self.assertEqual(get_picked_batches(rm_return), [{first_batch: 1}, {first_batch: 2, second_batch: 2}])

	def test_rm_return_row_with_raised_bundle_takes_reserved_batches(self):
		so, scio = create_so_scio()
		first_batch, second_batch = receive_batch_in_two_lots(scio)
		rm_item = next(item for item in scio.received_items if item.rm_item_code == "RM with Batch")
		# unreserved stock of the first batch, which a pick without the reservation takes first
		make_stock_entry(
			item_code="RM with Batch",
			qty=1,
			to_warehouse=rm_item.warehouse,
			purpose="Material Receipt",
			batch_no=first_batch,
			basic_rate=10,
		)

		rm_return = frappe.new_doc("Stock Entry").update(scio.make_rm_return())
		rm_return.items = [item for item in rm_return.items if item.item_code == "RM with Batch"]
		rm_return.items[0].qty = 4
		rm_return.insert()
		make_outward_bundles(rm_return)
		self.assertEqual(get_picked_batches(rm_return), [{first_batch: 3, second_batch: 1}])

		rm_return.items[0].qty = 5
		rm_return.submit()

		self.assertEqual(get_picked_batches(rm_return), [{first_batch: 3, second_batch: 2}])

	def test_consumed_serial_and_batch_reservation(self):
		so, scio = create_so_scio()
		frappe.new_doc("Stock Entry").update(scio.make_rm_stock_entry_inward()).submit()
		scio.reload()
		wo = frappe.get_doc("Work Order", scio.make_work_order()[0])
		wo.skip_transfer = 1
		wo.required_items[-1].source_warehouse = "Stores - _TC"
		wo.submit()
		frappe.new_doc("Stock Entry").update(make_stock_entry_from_wo(wo.name, "Manufacture", 2)).submit()

		consumed_qty = frappe.db.get_value(
			"Stock Reservation Entry",
			{"voucher_no": wo.name, "item_code": "RM with Serial and Batch", "docstatus": 1},
			"consumed_qty",
		)
		self.assertEqual(consumed_qty, 2)

	def test_subcontracting_delivery(self):
		from erpnext.stock.serial_batch_bundle import get_serial_batch_list_from_item

		extra_serial, _ = get_serial_batch_list_from_item(
			make_stock_entry(
				item_code="FG Item with Serial",
				qty=1,
				to_warehouse="Stores - _TC",
				purpose="Material Receipt",
			).items[0]
		)
		so, scio = create_so_scio(service_item="Service Item 2", fg_item="FG Item with Serial")
		frappe.new_doc("Stock Entry").update(scio.make_rm_stock_entry_inward()).submit()

		scio.reload()
		wo = frappe.get_doc("Work Order", scio.make_work_order()[0])
		wo.skip_transfer = 1
		wo.required_items[-1].source_warehouse = "Stores - _TC"
		wo.submit()

		manufacture = frappe.new_doc("Stock Entry").update(make_stock_entry_from_wo(wo.name, "Manufacture"))
		manufacture.submit()

		serial_list, _ = get_serial_batch_list_from_item(
			next(item for item in manufacture.items if item.is_finished_item)
		)

		scio.reload()
		delivery = frappe.new_doc("Stock Entry").update(scio.make_subcontracting_delivery())
		delivery.items[0].use_serial_batch_fields = 1
		delivery.save()
		delivery_serial_list, _ = get_serial_batch_list_from_item(delivery.items[0])
		self.assertEqual(sorted(serial_list), sorted(delivery_serial_list))

		delivery_serial_list[-1] = extra_serial[0]
		delivery.items[0].serial_no = "\n".join(delivery_serial_list)
		self.assertRaises(frappe.ValidationError, delivery.submit)

	def test_subcontracting_delivery_draft_with_raised_qty_takes_more_reserved_serial_nos(self):
		from erpnext.stock.serial_batch_bundle import get_serial_batch_list_from_item

		so, scio = create_so_scio(service_item="Service Item 2", fg_item="FG Item with Serial")
		frappe.new_doc("Stock Entry").update(scio.make_rm_stock_entry_inward()).submit()

		scio.reload()
		wo = frappe.get_doc("Work Order", scio.make_work_order()[0])
		wo.skip_transfer = 1
		wo.required_items[-1].source_warehouse = "Stores - _TC"
		wo.submit()

		manufacture = frappe.new_doc("Stock Entry").update(make_stock_entry_from_wo(wo.name, "Manufacture"))
		manufacture.submit()
		serial_list, _ = get_serial_batch_list_from_item(
			next(item for item in manufacture.items if item.is_finished_item)
		)

		scio.reload()
		delivery = frappe.new_doc("Stock Entry").update(scio.make_subcontracting_delivery())
		delivery.items[0].update({"qty": 2, "use_serial_batch_fields": 1})
		delivery.save()
		self.assertEqual(len(get_serial_batch_list_from_item(delivery.items[0])[0]), 2)

		delivery.items[0].qty = 5
		delivery.save()
		delivery.submit()
		self.assertEqual(sorted(get_serial_batch_list_from_item(delivery.items[0])[0]), sorted(serial_list))

	def test_fg_item_fields(self):
		so, scio = create_so_scio()
		frappe.new_doc("Stock Entry").update(scio.make_rm_stock_entry_inward()).submit()

		scio.reload()
		wo = frappe.get_doc("Work Order", scio.make_work_order()[0])
		wo.skip_transfer = 1
		wo.required_items[-1].source_warehouse = "Stores - _TC"
		wo.submit()

		manufacture = frappe.new_doc("Stock Entry").update(make_stock_entry_from_wo(wo.name, "Manufacture"))
		manufacture.save()
		manufacture.fg_completed_qty = 5
		manufacture.process_loss_qty = 1
		manufacture.items[-1].qty = 4
		manufacture.submit()

		scio.reload()
		self.assertEqual(scio.items[0].qty, 5)
		self.assertEqual(scio.items[0].process_loss_qty, 1)
		self.assertEqual(scio.items[0].produced_qty, 4)
		rm_in = scio.make_rm_stock_entry_inward()
		for item in rm_in.get("items"):
			self.assertEqual(item.qty, 1)

		delivery = frappe.new_doc("Stock Entry").update(scio.make_subcontracting_delivery())
		delivery.items[0].qty = 5
		self.assertRaises(frappe.ValidationError, delivery.submit)
		delivery.items[0].qty = 2
		delivery.submit()

		scio.reload()
		fg_return = frappe.new_doc("Stock Entry").update(scio.make_subcontracting_return())
		self.assertEqual(fg_return.items[0].qty, 2)
		fg_return.items[0].qty = 1
		fg_return.items[0].t_warehouse = "Stores - _TC"
		fg_return.submit()

		scio.reload()
		self.assertEqual(scio.items[0].delivered_qty, 2)
		self.assertEqual(scio.items[0].returned_qty, 1)

	def test_subcontracting_return_refuses_batch_beyond_its_delivered_qty(self):
		so, scio = create_so_scio(service_item="Service Item 3", fg_item="FG Item with Batch")
		frappe.new_doc("Stock Entry").update(scio.make_rm_stock_entry_inward()).submit()
		scio.reload()
		wo = frappe.get_doc("Work Order", scio.make_work_order()[0])
		wo.skip_transfer = 1
		wo.required_items[-1].source_warehouse = "Stores - _TC"
		wo.submit()
		batches = []
		for qty in (3, 2):
			manufacture = frappe.new_doc("Stock Entry").update(
				make_stock_entry_from_wo(wo.name, "Manufacture", qty)
			)
			manufacture.submit()
			fg_row = next(item for item in manufacture.items if item.is_finished_item)
			batches.append(next(iter(get_batch_nos(fg_row.serial_and_batch_bundle))))
		scio.reload()
		frappe.new_doc("Stock Entry").update(scio.make_subcontracting_delivery()).submit()

		def make_return(qty, batch_no):
			scio.reload()
			fg_return = frappe.new_doc("Stock Entry").update(scio.make_subcontracting_return())
			fg_return.items[0].update(
				{
					"qty": qty,
					"t_warehouse": "Stores - _TC",
					"use_serial_batch_fields": 1,
					"batch_no": batch_no,
				}
			)
			return fg_return

		make_return(3, batches[0]).submit()
		self.assertRaisesRegex(frappe.ValidationError, "left to return", make_return(2, batches[0]).submit)
		make_return(2, batches[1]).submit()

	def test_process_loss_receipt_qty_for_multi_unit_bom(self):
		new_bom = frappe.copy_doc(frappe.get_doc("BOM", "BOM-Basic FG Item-001"))
		new_bom.quantity = 2
		for item in new_bom.items:
			item.qty = 2
		new_bom.submit()
		sc_bom = frappe.get_doc("Subcontracting BOM", {"finished_good": "Basic FG Item"})
		sc_bom.finished_good_bom = new_bom.name
		sc_bom.save()

		so, scio = create_so_scio()
		frappe.new_doc("Stock Entry").update(scio.make_rm_stock_entry_inward()).submit()

		scio.reload()
		wo = frappe.get_doc("Work Order", scio.make_work_order()[0])
		wo.skip_transfer = 1
		wo.required_items[-1].source_warehouse = "Stores - _TC"
		wo.submit()

		manufacture = frappe.new_doc("Stock Entry").update(make_stock_entry_from_wo(wo.name, "Manufacture"))
		manufacture.save()
		manufacture.process_loss_qty = 1
		manufacture.items[-1].qty = 4
		manufacture.submit()

		scio.reload()
		rm_in = scio.make_rm_stock_entry_inward()
		for item in rm_in.get("items"):
			self.assertEqual(item.qty, 1)

	@ERPNextTestSuite.change_settings("Selling Settings", {"allow_delivery_of_overproduced_qty": 1})
	@ERPNextTestSuite.change_settings(
		"Manufacturing Settings", {"overproduction_percentage_for_work_order": 20}
	)
	def test_over_production_delivery(self):
		so, scio = create_so_scio()
		frappe.new_doc("Stock Entry").update(scio.make_rm_stock_entry_inward()).submit()

		scio.reload()
		wo = frappe.get_doc("Work Order", scio.make_work_order()[0])
		wo.skip_transfer = 1
		wo.required_items[-1].source_warehouse = "Stores - _TC"
		wo.submit()

		manufacture = frappe.new_doc("Stock Entry").update(make_stock_entry_from_wo(wo.name, "Manufacture"))
		manufacture.items[-1].qty = 6
		manufacture.fg_completed_qty = 6
		manufacture.submit()

		scio.reload()
		self.assertEqual(scio.items[0].produced_qty, 6)
		self.assertEqual((scio.per_produced, scio.status), (120, "Produced"))

		delivery = frappe.new_doc("Stock Entry").update(scio.make_subcontracting_delivery())
		self.assertEqual(delivery.items[0].qty, 6)
		delivery.submit()

		scio.reload()
		self.assertEqual((scio.per_delivered, scio.status), (120, "Delivered"))

		frappe.db.set_single_value("Selling Settings", "allow_delivery_of_overproduced_qty", 0)
		delivery.cancel()
		scio.reload()
		delivery = frappe.new_doc("Stock Entry").update(scio.make_subcontracting_delivery())
		self.assertEqual(delivery.items[0].qty, 5)
		delivery.items[0].qty = 6
		self.assertRaises(frappe.ValidationError, delivery.submit)

	@ERPNextTestSuite.change_settings("Selling Settings", {"deliver_secondary_items": 1})
	def test_secondary_items_delivery(self):
		scio, wo = create_scio_with_secondary_item()
		frappe.new_doc("Stock Entry").update(make_stock_entry_from_wo(wo.name, "Manufacture")).submit()

		scio.reload()
		self.assertEqual(scio.secondary_items[0].item_code, "Basic RM 2")

		delivery = frappe.new_doc("Stock Entry").update(scio.make_subcontracting_delivery())
		self.assertEqual(delivery.items[-1].item_code, "Basic RM 2")

		frappe.db.set_single_value("Selling Settings", "deliver_secondary_items", 0)
		delivery = frappe.new_doc("Stock Entry").update(scio.make_subcontracting_delivery())
		self.assertNotEqual(delivery.items[-1].item_code, "Basic RM 2")

	@ERPNextTestSuite.change_settings("Selling Settings", {"deliver_secondary_items": 1})
	def test_manufacture_cancel_checks_all_rows_of_a_secondary_item(self):
		scio, wo = create_scio_with_secondary_item()
		frappe.new_doc("Stock Entry").update(make_stock_entry_from_wo(wo.name, "Manufacture", 1)).submit()

		manufacture = frappe.new_doc("Stock Entry").update(
			make_stock_entry_from_wo(wo.name, "Manufacture", 4)
		)
		secondary_row = next(item for item in manufacture.items if item.item_code == "Basic RM 2")
		secondary_row.qty = 3
		manufacture.append("items", secondary_row.as_dict(no_default_fields=True))
		manufacture.submit()
		make_stock_entry(
			item_code="Basic RM 2",
			qty=4,
			to_warehouse=secondary_row.t_warehouse,
			purpose="Material Receipt",
			rate=10,
		)

		scio.reload()
		self.assertEqual(scio.secondary_items[0].produced_qty, 7)
		delivery = frappe.new_doc("Stock Entry").update(scio.make_subcontracting_delivery())
		delivery.items = [item for item in delivery.items if item.item_code == "Basic RM 2"]
		delivery.items[0].qty = 4
		delivery.submit()

		manufacture.reload()
		self.assertRaisesRegex(frappe.ValidationError, "Secondary Item", manufacture.cancel)

	def test_secondary_item_on_two_manufacture_rows(self):
		scio, wo = create_scio_with_secondary_item()
		manufacture = frappe.new_doc("Stock Entry").update(make_stock_entry_from_wo(wo.name, "Manufacture"))
		secondary_row = next(item for item in manufacture.items if item.item_code == "Basic RM 2")
		secondary_row.qty = 3
		manufacture.append("items", frappe.copy_doc(secondary_row))
		manufacture.submit()

		scio.reload()
		self.assertEqual([row.produced_qty for row in scio.secondary_items], [6])

		manufacture.cancel()
		scio.reload()
		self.assertFalse(scio.secondary_items)

	def test_self_rm_billed_qty(self):
		so, scio = create_so_scio()
		frappe.new_doc("Stock Entry").update(scio.make_rm_stock_entry_inward()).submit()
		scio.reload()
		wo = frappe.get_doc("Work Order", scio.make_work_order()[0])
		wo.skip_transfer = 1
		wo.required_items[-1].source_warehouse = "Stores - _TC"
		wo.submit()
		frappe.new_doc("Stock Entry").update(make_stock_entry_from_wo(wo.name, "Manufacture")).submit()
		scio.reload()
		frappe.new_doc("Stock Entry").update(scio.make_subcontracting_delivery()).submit()
		scio.reload()

		from erpnext.selling.doctype.sales_order.sales_order import make_sales_invoice

		si = make_sales_invoice(so.name)
		self.assertEqual(si.items[-1].item_code, "Self RM")
		self.assertEqual(si.items[-1].qty, 5)
		si.items[-1].qty = 3
		si.submit()
		scio.reload()
		self.assertEqual(scio.received_items[-1].billed_qty, 3)

		si = make_sales_invoice(so.name)
		self.assertEqual(si.items[-1].qty, 2)
		si.submit()
		scio.reload()
		self.assertEqual(scio.received_items[-1].billed_qty, 5)

		scio.reload()
		si = make_sales_invoice(so.name)
		self.assertEqual(len(si.items), 0)

	def test_self_rm_consumed_from_two_warehouses_is_billed_once(self):
		from erpnext.selling.doctype.sales_order.mapper import make_sales_invoice

		so, scio, manufacture = make_manufacture_with_self_rm_from_two_warehouses(2)

		scio.reload()
		self.assertEqual(
			[
				(row.required_qty, row.consumed_qty)
				for row in scio.received_items
				if row.rm_item_code == "Self RM"
			],
			[(5, 5)],
		)
		si = make_sales_invoice(so.name)
		self.assertEqual([item.qty for item in si.items if item.item_code == "Self RM"], [5])

		manufacture.cancel()
		scio.reload()
		self.assertEqual(
			[row.consumed_qty for row in scio.received_items if row.rm_item_code == "Self RM"], [0]
		)

	def test_manufacture_cancel_refused_when_self_rm_billed_above_required(self):
		from erpnext.selling.doctype.sales_order.mapper import make_sales_invoice

		so, _scio, manufacture = make_manufacture_with_self_rm_from_two_warehouses(3)

		si = make_sales_invoice(so.name)
		self.assertEqual([item.qty for item in si.items if item.item_code == "Self RM"], [6])
		si.submit()
		self.assertRaises(frappe.ValidationError, manufacture.cancel)

	def test_own_material_on_two_manufacture_rows_is_counted_in_full(self):
		so, scio = create_so_scio()
		frappe.new_doc("Stock Entry").update(scio.make_rm_stock_entry_inward()).submit()
		scio.reload()
		wo = frappe.get_doc("Work Order", scio.make_work_order()[0])
		wo.skip_transfer = 1
		wo.required_items[-1].source_warehouse = "Stores - _TC"
		wo.submit()

		manufacture = frappe.new_doc("Stock Entry").update(make_stock_entry_from_wo(wo.name, "Manufacture"))
		own_row = next(item for item in manufacture.items if item.item_code == "Self RM")
		own_row.qty = 3
		manufacture.append("items", own_row.as_dict(no_default_fields=True))
		manufacture.submit()

		scio.reload()
		row = next(row for row in scio.received_items if row.rm_item_code == "Self RM")
		self.assertEqual(row.consumed_qty, 6)

	def test_billed_extra_material_on_two_manufacture_rows_blocks_cancel(self):
		make_stock_entry(
			item_code="_Test Item", qty=6, to_warehouse="Stores - _TC", purpose="Material Receipt"
		)
		scio, manufacture = make_manufacture_with_extra_material([3, 3])

		scio.reload()
		row = next(row for row in scio.received_items if row.rm_item_code == "_Test Item")
		self.assertEqual(row.consumed_qty, 6)
		frappe.db.set_value(row.doctype, row.name, "billed_qty", 3)
		self.assertRaises(frappe.ValidationError, manufacture.cancel)

	def test_extra_material_of_another_order_does_not_block_cancel(self):
		make_stock_entry(
			item_code="_Test Item", qty=11, to_warehouse="Stores - _TC", purpose="Material Receipt"
		)
		_scio, manufacture = make_manufacture_with_extra_material([3, 3])
		make_manufacture_with_extra_material([5])

		manufacture.cancel()

	def test_extra_items_reservation_transfer(self):
		so, scio = create_so_scio()
		rm_in = frappe.new_doc("Stock Entry").update(scio.make_rm_stock_entry_inward())
		rm_in.items[-2].qty = 7
		rm_in.submit()

		wo_list = []
		scio.reload()
		wo = frappe.get_doc("Work Order", scio.make_work_order()[0])
		wo.skip_transfer = 1
		wo.required_items[-1].source_warehouse = "Stores - _TC"
		wo.qty = 3
		wo.submit()
		wo_list.append(wo.name)
		self.assertEqual(wo.required_items[-2].stock_reserved_qty, 3)

		scio.reload()
		self.assertEqual(scio.received_items[-2].work_order_qty, 3)

		wo = frappe.get_doc("Work Order", scio.make_work_order()[0])
		wo.skip_transfer = 1
		wo.required_items[-1].source_warehouse = "Stores - _TC"
		wo.qty = 2
		wo.submit()
		wo_list.append(wo.name)

		from frappe.query_builder.functions import Sum

		table = frappe.qb.DocType("Stock Reservation Entry")
		query = (
			frappe.qb.from_(table)
			.select(Sum(table.reserved_qty))
			.where(
				(table.voucher_type == "Work Order")
				& (table.item_code == rm_in.items[-2].item_code)
				& (table.voucher_no.isin(wo_list))
			)
		)
		reserved_qty = query.run()[0][0]
		self.assertEqual(reserved_qty, 7)

	def test_close_partly_manufactured_work_order(self):
		from erpnext.manufacturing.doctype.work_order.work_order import close_work_order
		from erpnext.stock.doctype.stock_reservation_entry.stock_reservation_entry import (
			get_sre_reserved_qty_details_for_voucher,
		)

		so, scio = create_so_scio()
		frappe.new_doc("Stock Entry").update(scio.make_rm_stock_entry_inward()).submit()
		scio.reload()
		wo = frappe.get_doc("Work Order", scio.make_work_order()[0])
		wo.skip_transfer = 1
		wo.required_items[-1].source_warehouse = "Stores - _TC"
		wo.submit()
		frappe.new_doc("Stock Entry").update(make_stock_entry_from_wo(wo.name, "Manufacture", 2)).submit()

		close_work_order(wo.name, "Closed")

		self.assertEqual(frappe.db.get_value("Work Order", wo.name, "status"), "Closed")
		scio.reload()
		basic_rm = next(row for row in scio.received_items if row.rm_item_code == "Basic RM")
		self.assertEqual(basic_rm.work_order_qty, 2)
		reserved_qty = get_sre_reserved_qty_details_for_voucher("Subcontracting Inward Order", scio.name)
		self.assertEqual(reserved_qty[basic_rm.name], 3)

	def test_cancel_closed_work_order_releases_inward_allocation_once(self):
		from erpnext.manufacturing.doctype.work_order.work_order import close_work_order

		so, scio = create_so_scio()
		frappe.new_doc("Stock Entry").update(scio.make_rm_stock_entry_inward()).submit()
		scio.reload()
		wo = frappe.get_doc("Work Order", scio.make_work_order()[0])
		wo.skip_transfer = 1
		wo.required_items[-1].source_warehouse = "Stores - _TC"
		wo.submit()

		close_work_order(wo.name, "Closed")
		wo.reload()
		wo.cancel()

		scio.reload()
		basic_rm = next(row for row in scio.received_items if row.rm_item_code == "Basic RM")
		self.assertEqual(basic_rm.work_order_qty, 0)

	def test_cancel_closed_work_order_after_its_manufacture_is_cancelled(self):
		from erpnext.manufacturing.doctype.work_order.work_order import close_work_order

		so, scio = create_so_scio()
		frappe.new_doc("Stock Entry").update(scio.make_rm_stock_entry_inward()).submit()
		scio.reload()
		wo = frappe.get_doc("Work Order", scio.make_work_order()[0])
		wo.skip_transfer = 1
		wo.required_items[-1].source_warehouse = "Stores - _TC"
		wo.submit()
		manufacture = frappe.new_doc("Stock Entry").update(
			make_stock_entry_from_wo(wo.name, "Manufacture", 2)
		)
		manufacture.submit()
		close_work_order(wo.name, "Closed")

		for sre in frappe.get_all(
			"Stock Reservation Entry", {"from_voucher_no": manufacture.name, "docstatus": 1}, pluck="name"
		):
			frappe.get_doc("Stock Reservation Entry", sre).cancel()
		manufacture.reload()
		manufacture.cancel()
		wo.reload()
		wo.cancel()

		scio.reload()
		basic_rm = next(row for row in scio.received_items if row.rm_item_code == "Basic RM")
		self.assertEqual(basic_rm.work_order_qty, 0)

	def test_cancelled_manufacture_of_closed_work_order_frees_inward_reservation(self):
		from erpnext.manufacturing.doctype.work_order.work_order import close_work_order
		from erpnext.stock.doctype.stock_reservation_entry.stock_reservation_entry import (
			get_sre_reserved_qty_details_for_voucher,
		)

		so, scio = create_so_scio()
		frappe.new_doc("Stock Entry").update(scio.make_rm_stock_entry_inward()).submit()
		scio.reload()
		basic_rm = next(row for row in scio.received_items if row.rm_item_code == "Basic RM")
		bins = {
			rm.rm_item_code: frappe.db.get_value(
				"Bin", {"item_code": rm.rm_item_code, "warehouse": rm.warehouse}
			)
			for rm in scio.received_items
		}
		reserved_stock = {
			item: frappe.db.get_value("Bin", name, "reserved_stock") for item, name in bins.items()
		}
		wo = frappe.get_doc("Work Order", scio.make_work_order()[0])
		wo.skip_transfer = 1
		wo.required_items[-1].source_warehouse = "Stores - _TC"
		wo.submit()
		manufacture = frappe.new_doc("Stock Entry").update(
			make_stock_entry_from_wo(wo.name, "Manufacture", 2)
		)
		manufacture.submit()
		close_work_order(wo.name, "Closed")

		for sre in frappe.get_all(
			"Stock Reservation Entry", {"from_voucher_no": manufacture.name, "docstatus": 1}, pluck="name"
		):
			frappe.get_doc("Stock Reservation Entry", sre).cancel()
		manufacture.reload()
		manufacture.cancel()
		wo.reload()
		wo.cancel()

		reserved_qty = get_sre_reserved_qty_details_for_voucher("Subcontracting Inward Order", scio.name)
		self.assertEqual(reserved_qty[basic_rm.name], 5)
		for rm in scio.received_items:
			self.assertEqual(
				frappe.db.get_value("Bin", bins[rm.rm_item_code], "reserved_stock"),
				reserved_stock[rm.rm_item_code],
			)

		batch_rm = next(row for row in scio.received_items if row.rm_item_code == "RM with Batch")
		delivered = frappe.get_all(
			"Serial and Batch Entry",
			filters={
				"parent": [
					"in",
					frappe.get_all(
						"Stock Reservation Entry",
						{"voucher_detail_no": batch_rm.name, "docstatus": 1},
						pluck="name",
					),
				]
			},
			pluck="delivered_qty",
		)
		self.assertTrue(delivered)
		self.assertEqual(sum(delivered), 0)

	def test_cancelled_manufacture_gives_back_batch_received_twice_once(self):
		from erpnext.manufacturing.doctype.work_order.work_order import close_work_order

		so, scio = create_so_scio()
		batch_no = receive_batch_twice(scio)[0]
		wo = frappe.get_doc("Work Order", scio.make_work_order()[0])
		wo.skip_transfer = 1
		wo.required_items[-1].source_warehouse = "Stores - _TC"
		wo.qty = 4
		wo.submit()
		manufacture = frappe.new_doc("Stock Entry").update(
			make_stock_entry_from_wo(wo.name, "Manufacture", 1)
		)
		for item in manufacture.items:
			if item.item_code == "RM with Batch":
				item.update(
					{"use_serial_batch_fields": 1, "batch_no": batch_no, "serial_and_batch_bundle": None}
				)
		manufacture.submit()
		close_work_order(wo.name, "Closed")

		for sre in frappe.get_all(
			"Stock Reservation Entry", {"from_voucher_no": manufacture.name, "docstatus": 1}, pluck="name"
		):
			frappe.get_doc("Stock Reservation Entry", sre).cancel()
		manufacture.reload()
		manufacture.cancel()

		batch_rm = next(row for row in scio.received_items if row.rm_item_code == "RM with Batch")
		delivered = frappe.get_all(
			"Serial and Batch Entry",
			filters={
				"parenttype": "Stock Reservation Entry",
				"parent": [
					"in",
					frappe.get_all(
						"Stock Reservation Entry",
						{"voucher_detail_no": batch_rm.name, "docstatus": 1},
						pluck="name",
					),
				],
			},
			pluck="delivered_qty",
		)
		self.assertEqual(len(delivered), 2)
		self.assertEqual(sorted(delivered), [0, 0])

	def test_cancelled_transfer_of_closed_work_order_frees_inward_reservation(self):
		from erpnext.manufacturing.doctype.work_order.work_order import close_work_order
		from erpnext.stock.doctype.stock_reservation_entry.stock_reservation_entry import (
			get_sre_reserved_qty_details_for_voucher,
		)

		so, scio = create_so_scio()
		frappe.new_doc("Stock Entry").update(scio.make_rm_stock_entry_inward()).submit()
		scio.reload()
		wo = frappe.get_doc("Work Order", scio.make_work_order()[0])
		wo.wip_warehouse = "Work In Progress - _TC"
		next(
			item for item in wo.required_items if item.item_code == "Self RM"
		).source_warehouse = "Stores - _TC"
		wo.submit()
		transfer = frappe.new_doc("Stock Entry").update(
			make_stock_entry_from_wo(wo.name, "Material Transfer for Manufacture")
		)
		transfer.submit()
		close_work_order(wo.name, "Closed")

		for sre in frappe.get_all(
			"Stock Reservation Entry", {"from_voucher_no": transfer.name, "docstatus": 1}, pluck="name"
		):
			frappe.get_doc("Stock Reservation Entry", sre).cancel()
		transfer.reload()
		transfer.cancel()
		wo.reload()
		wo.cancel()

		reserved_qty = get_sre_reserved_qty_details_for_voucher("Subcontracting Inward Order", scio.name)
		for row in scio.received_items:
			if row.rm_item_code != "Self RM":
				self.assertEqual(reserved_qty[row.name], 5)

	def test_closed_work_order_keeps_batch_reservations_in_step_with_their_rows(self):
		from erpnext.manufacturing.doctype.work_order.work_order import close_work_order
		from erpnext.stock.serial_batch_bundle import get_batch_nos

		so, scio = create_so_scio()
		rm_in = frappe.new_doc("Stock Entry").update(scio.make_rm_stock_entry_inward())
		batch_row = next(item for item in rm_in.items if item.item_code == "RM with Batch")
		batch_row.qty = 2
		rm_in.submit()
		earlier_batch = next(iter(get_batch_nos(batch_row.serial_and_batch_bundle)))
		scio.reload()
		rm_in = frappe.new_doc("Stock Entry").update(scio.make_rm_stock_entry_inward())
		rm_in.items = [item for item in rm_in.items if item.item_code == "RM with Batch"]
		rm_in.submit()

		scio.reload()
		wo = frappe.get_doc("Work Order", scio.make_work_order()[0])
		wo.skip_transfer = 1
		wo.required_items[-1].source_warehouse = "Stores - _TC"
		wo.submit()
		manufacture = frappe.new_doc("Stock Entry").update(
			make_stock_entry_from_wo(wo.name, "Manufacture", 2)
		)
		batch_rows = [item for item in manufacture.items if item.item_code == "RM with Batch"]
		batch_rows[0].update(
			{
				"qty": 2,
				"use_serial_batch_fields": 1,
				"batch_no": earlier_batch,
				"serial_and_batch_bundle": None,
			}
		)
		for item in batch_rows[1:]:
			manufacture.remove(item)
		manufacture.submit()
		close_work_order(wo.name, "Closed")

		batch_rm = next(row for row in scio.received_items if row.rm_item_code == "RM with Batch")
		reservations = frappe.get_all(
			"Stock Reservation Entry",
			{"voucher_detail_no": batch_rm.name, "docstatus": 1},
			["name", "delivered_qty"],
		)
		self.assertEqual(len(reservations), 2)
		for sre in reservations:
			rows = frappe.get_all("Serial and Batch Entry", {"parent": sre.name}, pluck="delivered_qty")
			self.assertEqual(sum(rows), sre.delivered_qty)

	def test_work_order_takes_a_batch_received_twice_once(self):
		so, scio = create_so_scio()
		receive_batch_twice(scio)
		wo = frappe.get_doc("Work Order", scio.make_work_order()[0])
		wo.skip_transfer = 1
		wo.required_items[-1].source_warehouse = "Stores - _TC"
		wo.submit()

		batch_rm = next(row for row in scio.received_items if row.rm_item_code == "RM with Batch")
		delivered = [
			frappe.get_all("Serial and Batch Entry", {"parent": name}, pluck="delivered_qty")
			for name in frappe.get_all(
				"Stock Reservation Entry",
				{"voucher_detail_no": batch_rm.name, "docstatus": 1},
				pluck="name",
				order_by="creation",
			)
		]
		self.assertEqual(delivered, [[3], [2]])

	def test_manufacture_of_customer_batch_received_in_two_lots(self):
		so, scio = create_so_scio()
		rm_in = frappe.new_doc("Stock Entry").update(scio.make_rm_stock_entry_inward())
		rm_in.items = [item for item in rm_in.items if item.item_code != "RM with Batch"]
		rm_in.submit()
		for qty in (3, 2):
			lot = frappe.new_doc("Stock Entry").update(scio.make_rm_stock_entry_inward())
			lot.items = [item for item in lot.items if item.item_code == "RM with Batch"]
			lot.items[0].qty = qty
			lot.submit()
			scio.reload()
		wo = frappe.get_doc("Work Order", scio.make_work_order()[0])
		wo.skip_transfer = 1
		wo.required_items[-1].source_warehouse = "Stores - _TC"
		wo.submit()

		manufacture = frappe.new_doc("Stock Entry").update(make_stock_entry_from_wo(wo.name, "Manufacture"))
		self.assertEqual(len([item for item in manufacture.items if item.item_code == "RM with Batch"]), 2)
		manufacture.submit()

		scio.reload()
		row = next(row for row in scio.received_items if row.rm_item_code == "RM with Batch")
		self.assertEqual(row.consumed_qty, 5)

	def test_closing_work_order_gives_back_a_returned_batch_to_the_reservation_it_used(self):
		from erpnext.manufacturing.doctype.work_order.work_order import close_work_order

		so, scio = create_so_scio()
		batch_no = receive_batch_twice(scio)[0]
		wo = frappe.get_doc("Work Order", scio.make_work_order()[0])
		wo.skip_transfer = 1
		wo.required_items[-1].source_warehouse = "Stores - _TC"
		wo.qty = 1
		wo.submit()
		scio.reload()
		rm_return = frappe.new_doc("Stock Entry").update(scio.make_rm_return())
		rm_return.items = [item for item in rm_return.items if item.item_code == "RM with Batch"]
		rm_return.items[0].update(
			{"qty": 4, "use_serial_batch_fields": 1, "batch_no": batch_no, "serial_and_batch_bundle": None}
		)
		rm_return.submit()
		close_work_order(wo.name, "Closed")

		batch_rm = next(row for row in scio.received_items if row.rm_item_code == "RM with Batch")
		reservations = frappe.get_all(
			"Stock Reservation Entry",
			{"voucher_detail_no": batch_rm.name, "docstatus": 1},
			["name", "reserved_qty", "delivered_qty"],
		)
		self.assertEqual(len(reservations), 2)
		for sre in reservations:
			rows = frappe.get_all("Serial and Batch Entry", {"parent": sre.name}, ["qty", "delivered_qty"])
			self.assertEqual(
				sum(row.qty - row.delivered_qty for row in rows), sre.reserved_qty - sre.delivered_qty
			)
			self.assertEqual(sre.delivered_qty, 0)

	def test_closed_work_order_keeps_its_transferred_qty_allocated(self):
		from erpnext.manufacturing.doctype.work_order.work_order import close_work_order

		so, scio = create_so_scio()
		frappe.new_doc("Stock Entry").update(scio.make_rm_stock_entry_inward()).submit()
		scio.reload()
		wo = frappe.get_doc("Work Order", scio.make_work_order()[0])
		wo.wip_warehouse = "Work In Progress - _TC"
		next(
			item for item in wo.required_items if item.item_code == "Self RM"
		).source_warehouse = "Stores - _TC"
		wo.submit()
		frappe.new_doc("Stock Entry").update(
			make_stock_entry_from_wo(wo.name, "Material Transfer for Manufacture")
		).submit()
		frappe.new_doc("Stock Entry").update(make_stock_entry_from_wo(wo.name, "Manufacture", 2)).submit()
		close_work_order(wo.name, "Closed")

		scio.reload()
		basic_rm = next(row for row in scio.received_items if row.rm_item_code == "Basic RM")
		self.assertEqual(basic_rm.work_order_qty, 5)

	def test_work_order_stock_can_be_reserved_again_after_unreserving(self):
		from erpnext.manufacturing.doctype.work_order.work_order import (
			make_stock_reservation_entries,
			unreserve_stock_for_work_order,
		)

		so, scio = create_so_scio()
		frappe.new_doc("Stock Entry").update(scio.make_rm_stock_entry_inward()).submit()
		scio.reload()
		wo = frappe.get_doc("Work Order", scio.make_work_order()[0])
		wo.skip_transfer = 1
		wo.required_items[-1].source_warehouse = "Stores - _TC"
		wo.submit()
		reservations = frappe.get_all(
			"Stock Reservation Entry", {"voucher_no": wo.name, "docstatus": 1}, pluck="name"
		)
		self.assertTrue(reservations)
		unreserve_stock_for_work_order(wo, reservations)
		self.assertNotIn(
			frappe.db.get_value("Work Order", wo.name, "status"),
			("Stock Reserved", "Stock Partially Reserved"),
		)

		wo.reload()
		make_stock_reservation_entries(frappe.as_json({"name": wo.name}))

		self.assertEqual(
			len(frappe.get_all("Stock Reservation Entry", {"voucher_no": wo.name, "docstatus": 1})),
			len(reservations),
		)

	def test_work_order_reserves_extra_received_material_again_after_unreserving(self):
		from erpnext.manufacturing.doctype.work_order.work_order import (
			make_stock_reservation_entries,
			unreserve_stock_for_work_order,
		)

		so, scio = create_so_scio()
		rm_in = frappe.new_doc("Stock Entry").update(scio.make_rm_stock_entry_inward())
		rm_in.items[-2].qty = 7
		rm_in.submit()
		scio.reload()
		wo = frappe.get_doc("Work Order", scio.make_work_order()[0])
		wo.skip_transfer = 1
		wo.required_items[-1].source_warehouse = "Stores - _TC"
		wo.submit()
		reservations = frappe.get_all(
			"Stock Reservation Entry", {"voucher_no": wo.name, "docstatus": 1}, pluck="name"
		)
		unreserve_stock_for_work_order(wo, reservations)

		wo.reload()
		make_stock_reservation_entries(frappe.as_json({"name": wo.name}))

		self.assertEqual(
			frappe.db.get_value(
				"Stock Reservation Entry",
				{"voucher_no": wo.name, "item_code": rm_in.items[-2].item_code, "docstatus": 1},
				"reserved_qty",
			),
			7,
		)

	def test_return_extra_customer_material_held_by_work_order(self):
		scio, wo = make_work_order_with_extra_material()
		rm_return = frappe.new_doc("Stock Entry").update(scio.make_rm_return())
		self.assertEqual([(row.item_code, row.qty) for row in rm_return.items], [("Basic RM", 2)])
		rm_return.submit()

		self.assertEqual(
			frappe.db.get_value(
				"Work Order Item", {"parent": wo.name, "item_code": "Basic RM"}, "stock_reserved_qty"
			),
			5,
		)
		frappe.new_doc("Stock Entry").update(make_stock_entry_from_wo(wo.name, "Manufacture", 5)).submit()

	def test_cancelled_return_gives_work_order_back_its_reservation(self):
		scio, wo = make_work_order_with_extra_material()
		rm_return = frappe.new_doc("Stock Entry").update(scio.make_rm_return())
		rm_return.submit()
		rm_return.cancel()

		self.assertEqual(
			frappe.db.get_value(
				"Work Order Item", {"parent": wo.name, "item_code": "Basic RM"}, "stock_reserved_qty"
			),
			7,
		)
		manufacture = frappe.new_doc("Stock Entry").update(
			make_stock_entry_from_wo(wo.name, "Manufacture", 5)
		)
		next(row for row in manufacture.items if row.item_code == "Basic RM").qty = 7
		manufacture.submit()

	def test_return_customer_material_left_over_by_completed_work_order(self):
		scio, wo = make_work_order_with_extra_material()
		frappe.new_doc("Stock Entry").update(make_stock_entry_from_wo(wo.name, "Manufacture", 5)).submit()

		scio.reload()
		frappe.new_doc("Stock Entry").update(scio.make_rm_return()).submit()
		self.assertEqual(
			frappe.db.get_value(
				"Work Order Item", {"parent": wo.name, "item_code": "Basic RM"}, "stock_reserved_qty"
			),
			0,
		)

	def test_cancel_receipt_of_extra_material_held_by_completed_work_order(self):
		so, scio = create_so_scio()
		frappe.new_doc("Stock Entry").update(scio.make_rm_stock_entry_inward()).submit()
		scio.reload()
		extra_receipt = receive_customer_material(scio, "Basic RM", 2, 100)
		wo = submit_work_order(scio)
		frappe.new_doc("Stock Entry").update(make_stock_entry_from_wo(wo.name, "Manufacture", 5)).submit()

		extra_receipt.cancel()
		receive_customer_material(scio, "Basic RM", 2, 100)
		rm_return = frappe.new_doc("Stock Entry").update(scio.make_rm_return())
		rm_return.submit()
		rm_return.cancel()
		self.assertEqual(
			frappe.db.get_value(
				"Work Order Item", {"parent": wo.name, "item_code": "Basic RM"}, "stock_reserved_qty"
			),
			0,
		)

	def test_redo_cancelled_manufacture_using_extra_customer_material(self):
		scio, wo = make_work_order_with_extra_material()
		manufacture = frappe.new_doc("Stock Entry").update(
			make_stock_entry_from_wo(wo.name, "Manufacture", 5)
		)
		manufacture.submit()
		manufacture.cancel()

		redo = frappe.new_doc("Stock Entry").update(make_stock_entry_from_wo(wo.name, "Manufacture", 5))
		next(row for row in redo.items if row.item_code == "Basic RM").qty = 7
		redo.submit()

	def test_no_return_of_extra_customer_material_consumed_by_work_order(self):
		scio, wo = make_work_order_with_extra_material()
		manufacture = frappe.new_doc("Stock Entry").update(
			make_stock_entry_from_wo(wo.name, "Manufacture", 5)
		)
		next(row for row in manufacture.items if row.item_code == "Basic RM").qty = 7
		manufacture.submit()

		scio.reload()
		rm_return = frappe.new_doc("Stock Entry").update(scio.make_rm_return())
		self.assertFalse([row for row in rm_return.items if row.item_code == "Basic RM"])

	def test_cancelled_manufacture_of_closed_work_order_keeps_the_rest_consumed(self):
		from erpnext.manufacturing.doctype.work_order.work_order import (
			close_work_order,
			make_stock_reservation_entries,
			unreserve_stock_for_work_order,
		)
		from erpnext.stock.doctype.stock_reservation_entry.stock_reservation_entry import (
			get_sre_reserved_qty_details_for_voucher,
		)

		so, scio = create_so_scio()
		frappe.new_doc("Stock Entry").update(scio.make_rm_stock_entry_inward()).submit()
		scio.reload()
		wo = frappe.get_doc("Work Order", scio.make_work_order()[0])
		wo.skip_transfer = 1
		wo.required_items[-1].source_warehouse = "Stores - _TC"
		wo.submit()
		unreserve_stock_for_work_order(
			wo,
			frappe.get_all("Stock Reservation Entry", {"voucher_no": wo.name, "docstatus": 1}, pluck="name"),
		)
		wo.reload()
		make_stock_reservation_entries(frappe.as_json({"name": wo.name}))

		frappe.new_doc("Stock Entry").update(make_stock_entry_from_wo(wo.name, "Manufacture", 2)).submit()
		second = frappe.new_doc("Stock Entry").update(make_stock_entry_from_wo(wo.name, "Manufacture", 2))
		second.submit()
		close_work_order(wo.name, "Closed")
		for sre in frappe.get_all(
			"Stock Reservation Entry", {"from_voucher_no": second.name, "docstatus": 1}, pluck="name"
		):
			frappe.get_doc("Stock Reservation Entry", sre).cancel()
		second.reload()
		second.cancel()

		basic_rm = next(row for row in scio.received_items if row.rm_item_code == "Basic RM")
		reserved_qty = get_sre_reserved_qty_details_for_voucher("Subcontracting Inward Order", scio.name)
		self.assertEqual(reserved_qty[basic_rm.name], 3)

	def test_used_work_order_reservation_cannot_be_unreserved(self):
		from erpnext.manufacturing.doctype.work_order.work_order import cancel_stock_reservation_entries

		so, scio = create_so_scio()
		frappe.new_doc("Stock Entry").update(scio.make_rm_stock_entry_inward()).submit()
		scio.reload()
		wo = frappe.get_doc("Work Order", scio.make_work_order()[0])
		wo.skip_transfer = 1
		wo.required_items[-1].source_warehouse = "Stores - _TC"
		wo.submit()
		frappe.new_doc("Stock Entry").update(make_stock_entry_from_wo(wo.name, "Manufacture", 2)).submit()

		reservations = frappe.get_all(
			"Stock Reservation Entry", {"voucher_no": wo.name, "docstatus": 1}, pluck="name"
		)
		self.assertRaisesRegex(
			frappe.ValidationError,
			"Close the Work Order",
			cancel_stock_reservation_entries,
			frappe.as_json({"name": wo.name}),
			frappe.as_json(reservations),
		)

	def test_source_reservations_in_different_modes_are_recounted_separately(self):
		from erpnext.manufacturing.doctype.work_order.work_order import (
			unreserve_stock_for_work_order,
		)

		so, scio = create_so_scio()
		rm_in = frappe.new_doc("Stock Entry").update(scio.make_rm_stock_entry_inward())
		batch_row = next(item for item in rm_in.items if item.item_code == "RM with Batch")
		batch_row.qty = 3
		rm_in.submit()
		with self.change_settings("Stock Settings", auto_reserve_serial_and_batch=0):
			qty_reservation = frappe.get_doc(
				doctype="Stock Reservation Entry",
				company=scio.company,
				voucher_type="Subcontracting Inward Order",
				voucher_no=scio.name,
				voucher_detail_no=batch_row.scio_detail,
				item_code="RM with Batch",
				warehouse="Stores - _TC",
				stock_uom="Nos",
				voucher_qty=2,
				reserved_qty=2,
				available_qty=2,
				has_batch_no=1,
				reservation_based_on="Qty",
			).submit()

		scio.reload()
		wo = frappe.get_doc("Work Order", scio.make_work_order()[0])
		wo.skip_transfer = 1
		wo.required_items[-1].source_warehouse = "Stores - _TC"
		wo.qty = 2
		wo.submit()
		unreserve_stock_for_work_order(
			wo,
			frappe.get_all("Stock Reservation Entry", {"voucher_no": wo.name, "docstatus": 1}, pluck="name"),
		)

		delivered_qty = frappe.get_all(
			"Stock Reservation Entry",
			{"voucher_detail_no": batch_row.scio_detail, "docstatus": 1},
			pluck="delivered_qty",
		)
		self.assertEqual(delivered_qty, [0, 0])
		self.assertEqual(
			frappe.db.get_value("Stock Reservation Entry", qty_reservation.name, "status"), "Reserved"
		)

	def test_used_work_order_reservation_cannot_be_cancelled_directly(self):
		so, scio = create_so_scio()
		frappe.new_doc("Stock Entry").update(scio.make_rm_stock_entry_inward()).submit()
		scio.reload()
		wo = frappe.get_doc("Work Order", scio.make_work_order()[0])
		wo.skip_transfer = 1
		wo.required_items[-1].source_warehouse = "Stores - _TC"
		wo.submit()
		frappe.new_doc("Stock Entry").update(make_stock_entry_from_wo(wo.name, "Manufacture", 2)).submit()

		reservation = frappe.get_doc(
			"Stock Reservation Entry", {"voucher_no": wo.name, "docstatus": 1, "consumed_qty": (">", 0)}
		)
		self.assertRaisesRegex(frappe.ValidationError, "Close the Work Order", reservation.cancel)

	def test_rm_return_skips_own_materials(self):
		so, scio = create_so_scio()
		rm_in = frappe.new_doc("Stock Entry").update(scio.make_rm_stock_entry_inward())
		rm_in.items[0].qty = 7
		rm_in.submit()

		scio.reload()
		wo = frappe.get_doc("Work Order", scio.make_work_order()[0])
		wo.skip_transfer = 1
		wo.required_items[-1].source_warehouse = "Stores - _TC"
		wo.submit()

		scio.reload()
		rm_return = frappe.new_doc("Stock Entry").update(scio.make_rm_return())
		self.assertEqual([(item.item_code, item.qty) for item in rm_return.items], [("Basic RM", 2)])

	def test_rm_return_counts_every_row_of_one_received_item(self):
		so, scio = create_so_scio()
		frappe.new_doc("Stock Entry").update(scio.make_rm_stock_entry_inward()).submit()
		make_stock_entry(
			item_code="Basic RM", qty=5, to_warehouse=scio.customer_warehouse, purpose="Material Receipt"
		)
		scio.reload()
		rm_return = frappe.new_doc("Stock Entry").update(scio.make_rm_return())
		rm_return.items = [item for item in rm_return.items if item.item_code == "Basic RM"]
		rm_return.append("items", rm_return.items[0].as_dict(no_default_fields=True))
		self.assertRaises(frappe.ValidationError, rm_return.submit)

		rm_return.items[0].qty = 3
		rm_return.items[1].qty = 2
		rm_return.submit()
		scio.reload()
		self.assertEqual(scio.received_items[0].returned_qty, 5)

	def test_patch_recounts_returned_qty_of_split_returns(self):
		from erpnext.patches.v16_0.recalculate_returned_qty_of_customer_material_returned_in_parts import (
			execute,
		)

		so, scio = create_so_scio()
		frappe.new_doc("Stock Entry").update(scio.make_rm_stock_entry_inward()).submit()
		scio.reload()
		rm_return = frappe.new_doc("Stock Entry").update(scio.make_rm_return())
		rm_return.items = [item for item in rm_return.items if item.item_code == "Basic RM"]
		rm_return.append("items", rm_return.items[0].as_dict(no_default_fields=True))
		rm_return.items[0].qty = 3
		rm_return.items[1].qty = 2
		rm_return.submit()
		row = rm_return.items[0].scio_detail
		doctype = "Subcontracting Inward Order Received Item"

		# stored before split returns were summed
		frappe.db.set_value(doctype, row, "returned_qty", 2)
		execute()
		self.assertEqual(frappe.db.get_value(doctype, row, "returned_qty"), 5)

		# cancelled after the sum was deployed but before the patch ran
		rm_return.cancel()
		frappe.db.set_value(doctype, row, "returned_qty", -3)
		execute()
		self.assertEqual(frappe.db.get_value(doctype, row, "returned_qty"), 0)

	def test_partly_subcontracted_service_item_in_larger_uom(self):
		item_list = [
			{
				"item_code": "Service Item 1",
				"qty": 2,
				"uom": "Box",
				"conversion_factor": 10,
				"fg_item": "Basic FG Item",
				"fg_item_qty": 20,
			}
		]
		so = make_sales_order(is_subcontracted=1, item_list=item_list)
		scio = make_subcontracting_inward_order(so.name)
		scio.items[0].qty = 2
		scio.items[0].delivery_warehouse = "_Test Warehouse - _TC"
		scio.submit()

		scio = make_subcontracting_inward_order(so.name)
		self.assertEqual(scio.items[0].qty, 18)

	def test_draft_inward_order_follows_updated_sales_order_fg_qty(self):
		from erpnext.controllers.accounts_controller import update_child_qty_rate

		item_list = [
			{"item_code": "Service Item 1", "qty": 10, "fg_item": "Basic FG Item", "fg_item_qty": 10}
		]
		so = make_sales_order(is_subcontracted=1, item_list=item_list)
		scio = make_subcontracting_inward_order(so.name)
		scio.items[0].delivery_warehouse = "_Test Warehouse - _TC"
		scio.insert()

		row = so.items[0]
		trans_item = {
			"docname": row.name,
			"item_code": row.item_code,
			"qty": row.qty,
			"rate": row.rate,
			"fg_item": row.fg_item,
			"fg_item_qty": 5,
		}
		update_child_qty_rate("Sales Order", frappe.as_json([trans_item]), so.name)

		scio = frappe.get_doc(scio.doctype, scio.name)
		self.assertRaisesRegex(frappe.ValidationError, "higher than the available quantity", scio.submit)

	def test_service_row_keeps_the_sales_order_uom(self):
		item_list = [
			{
				"item_code": "Service Item 1",
				"qty": 2,
				"uom": "Box",
				"conversion_factor": 10,
				"rate": 500,
				"fg_item": "Basic FG Item",
				"fg_item_qty": 20,
			}
		]
		so = make_sales_order(is_subcontracted=1, item_list=item_list)
		scio = make_subcontracting_inward_order(so.name)
		scio.items[0].delivery_warehouse = "_Test Warehouse - _TC"
		scio.submit()

		service_item = scio.service_items[0]
		self.assertEqual((service_item.qty, service_item.uom, service_item.amount), (2, "Box", 1000))
		self.assertEqual(frappe.db.get_value("Sales Order Item", so.items[0].name, "subcontracted_qty"), 20)

	def test_partial_inward_order_keeps_service_fractions(self):
		item_list = [
			{
				"item_code": "Service Item 1",
				"qty": 1,
				"rate": 600,
				"fg_item": "Basic FG Item",
				"fg_item_qty": 6,
			}
		]
		so = make_sales_order(is_subcontracted=1, item_list=item_list)
		scio = make_subcontracting_inward_order(so.name)
		scio.items[0].qty = 1
		scio.items[0].delivery_warehouse = "_Test Warehouse - _TC"
		scio.submit()

		self.assertEqual(scio.service_items[0].amount, 100)
		self.assertEqual(make_subcontracting_inward_order(so.name).items[0].qty, 5)

	def test_cancel_with_an_uneven_fg_ratio_clears_subcontracted_qty(self):
		item_list = [
			{
				"item_code": "Service Item 1",
				"qty": 1,
				"uom": "Box",
				"conversion_factor": 10,
				"fg_item": "Basic FG Item",
				"fg_item_qty": 3,
			}
		]
		so = make_sales_order(is_subcontracted=1, item_list=item_list)
		scio = make_subcontracting_inward_order(so.name)
		scio.items[0].delivery_warehouse = "_Test Warehouse - _TC"
		scio.submit()
		self.assertEqual(frappe.db.get_value("Sales Order Item", so.items[0].name, "subcontracted_qty"), 10)

		frappe.get_doc(scio.doctype, scio.name).cancel()
		self.assertEqual(frappe.db.get_value("Sales Order Item", so.items[0].name, "subcontracted_qty"), 0)

	def test_receipt_cancel_keeps_other_receipt_reservation(self):
		from erpnext.stock.doctype.stock_reservation_entry.stock_reservation_entry import (
			get_sre_reserved_qty_details_for_voucher,
		)

		so, scio = create_so_scio()
		receipts = []
		for qty in (2, 3):
			scio.reload()
			rm_in = frappe.new_doc("Stock Entry").update(scio.make_rm_stock_entry_inward())
			rm_in.items = [item for item in rm_in.items if item.item_code == "Basic RM"]
			rm_in.items[0].qty = qty
			rm_in.submit()
			receipts.append(rm_in)

		receipts[0].cancel()

		reserved_qty = get_sre_reserved_qty_details_for_voucher("Subcontracting Inward Order", scio.name)
		self.assertEqual(reserved_qty.get(receipts[1].items[0].scio_detail), 3)

	def test_receipt_cancel_release_survives_work_order_close(self):
		from erpnext.manufacturing.doctype.work_order.work_order import close_work_order
		from erpnext.stock.doctype.stock_reservation_entry.stock_reservation_entry import (
			get_sre_reserved_qty_details_for_voucher,
		)

		so, scio = create_so_scio()
		first_receipt = frappe.new_doc("Stock Entry").update(scio.make_rm_stock_entry_inward())
		first_receipt.items = [item for item in first_receipt.items if item.item_code == "Basic RM"]
		first_receipt.items[0].qty = 2
		first_receipt.submit()
		scio.reload()
		frappe.new_doc("Stock Entry").update(scio.make_rm_stock_entry_inward()).submit()
		first_receipt.cancel()

		scio.reload()
		wo = frappe.get_doc("Work Order", scio.make_work_order()[0])
		wo.skip_transfer = 1
		wo.qty = 3
		wo.required_items[-1].source_warehouse = "Stores - _TC"
		wo.submit()
		close_work_order(wo.name, "Closed")

		reserved_qty = get_sre_reserved_qty_details_for_voucher("Subcontracting Inward Order", scio.name)
		self.assertEqual(reserved_qty[first_receipt.items[0].scio_detail], 3)

	def test_cancel_inward_order_after_its_receipts_are_cancelled(self):
		so, scio = create_so_scio()
		rm_in = frappe.new_doc("Stock Entry").update(scio.make_rm_stock_entry_inward())
		rm_in.submit()
		rm_in.cancel()

		scio.reload()
		scio.cancel()

		self.assertEqual(scio.docstatus, 2)
		self.assertFalse(
			frappe.db.exists("Stock Reservation Entry", {"voucher_no": scio.name, "docstatus": 1})
		)

	def test_self_rm_billed_qty_across_rows(self):
		from erpnext.selling.doctype.sales_order.sales_order import make_sales_invoice

		so, scio = create_delivered_so_scio()
		with self.change_settings("Selling Settings", allow_multiple_items=1):
			si = make_sales_invoice(so.name)
			si.items = [item for item in si.items if item.scio_detail]
			si.append("items", si.items[0].as_dict(no_default_fields=True))
			si.items[0].qty = 3
			si.items[1].qty = 3
			self.assertRaises(frappe.ValidationError, si.submit)

			si.items[1].qty = 2
			si.submit()

		scio.reload()
		self.assertEqual(scio.received_items[-1].billed_qty, 5)

	def test_credit_note_reduces_self_rm_billed_qty(self):
		from erpnext.controllers.sales_and_purchase_return import make_return_doc
		from erpnext.selling.doctype.sales_order.sales_order import make_sales_invoice

		so, scio = create_delivered_so_scio()
		si = make_sales_invoice(so.name)
		si.submit()
		make_return_doc("Sales Invoice", si.name).submit()

		scio.reload()
		self.assertEqual(scio.received_items[-1].billed_qty, 0)

	def test_work_order_qty_excludes_open_work_orders(self):
		so, scio = create_so_scio()
		rm_in = frappe.new_doc("Stock Entry").update(scio.make_rm_stock_entry_inward())
		for item in rm_in.items:
			item.qty *= 2
		rm_in.submit()

		scio.reload()
		wo = frappe.get_doc("Work Order", scio.make_work_order()[0])
		wo.skip_transfer = 1
		wo.required_items[-1].source_warehouse = "Stores - _TC"
		wo.qty = 3
		wo.submit()

		scio.reload()
		self.assertEqual(scio.get_production_items()[0]["qty"], 2)

	def test_status_api_allows_only_close_and_reopen(self):
		from erpnext.subcontracting.doctype.subcontracting_inward_order.subcontracting_inward_order import (
			update_subcontracting_inward_order_status,
		)

		so, scio = create_so_scio()
		self.assertRaises(
			frappe.ValidationError, update_subcontracting_inward_order_status, scio.name, "Delivered"
		)
		update_subcontracting_inward_order_status(scio.name, "Closed")
		self.assertEqual(frappe.db.get_value(scio.doctype, scio.name, "status"), "Closed")

		item_list = [{"item_code": "Service Item 1", "qty": 5, "fg_item": "Basic FG Item", "fg_item_qty": 5}]
		draft = make_subcontracting_inward_order(
			make_sales_order(is_subcontracted=1, item_list=item_list).name
		)
		draft.items[0].delivery_warehouse = "_Test Warehouse - _TC"
		draft.insert()
		self.assertRaises(
			frappe.ValidationError, update_subcontracting_inward_order_status, draft.name, "Closed"
		)

	def test_closing_sales_order_closes_all_inward_orders(self):
		from erpnext.selling.doctype.sales_order.sales_order import update_status

		item_list = [
			{"item_code": "Service Item 1", "qty": 10, "fg_item": "Basic FG Item", "fg_item_qty": 10}
		]
		so = make_sales_order(is_subcontracted=1, item_list=item_list)
		scio_names = []
		for qty in (4, 6):
			scio = make_subcontracting_inward_order(so.name)
			scio.items[0].qty = qty
			scio.items[0].delivery_warehouse = "_Test Warehouse - _TC"
			scio.submit()
			scio_names.append(scio.name)

		update_status("Closed", so.name)

		for name in scio_names:
			self.assertEqual(frappe.db.get_value("Subcontracting Inward Order", name, "status"), "Closed")

	def test_work_order_qty_not_editable_after_submit(self):
		so, scio = create_so_scio()
		scio.received_items[0].work_order_qty = 5
		self.assertRaises(frappe.UpdateAfterSubmitError, scio.save)

	def test_holding_sales_order_keeps_a_closed_inward_order_closed(self):
		from erpnext.selling.doctype.sales_order.sales_order import update_status
		from erpnext.subcontracting.doctype.subcontracting_inward_order.subcontracting_inward_order import (
			update_subcontracting_inward_order_status,
		)

		so, scio = create_so_scio()
		update_subcontracting_inward_order_status(scio.name, "Closed")

		update_status("On Hold", so.name)
		self.assertEqual(frappe.db.get_value("Sales Order", so.name, "status"), "On Hold")
		update_status("Draft", so.name)
		self.assertEqual(frappe.db.get_value(scio.doctype, scio.name, "status"), "Closed")

	def test_reopening_sales_order_keeps_a_closed_inward_order_closed(self):
		from erpnext.selling.doctype.sales_order.sales_order import update_status
		from erpnext.subcontracting.doctype.subcontracting_inward_order.subcontracting_inward_order import (
			update_subcontracting_inward_order_status,
		)

		so, scio = create_so_scio()
		update_subcontracting_inward_order_status(scio.name, "Closed")

		update_status("Closed", so.name)
		update_status("Draft", so.name)
		self.assertEqual(frappe.db.get_value(scio.doctype, scio.name, "status"), "Closed")

	def test_inward_order_from_closed_sales_order(self):
		from erpnext.selling.doctype.sales_order.sales_order import update_status

		item_list = [{"item_code": "Service Item 1", "qty": 5, "fg_item": "Basic FG Item", "fg_item_qty": 5}]
		so = make_sales_order(is_subcontracted=1, item_list=item_list)
		scio = make_subcontracting_inward_order(so.name)
		scio.items[0].delivery_warehouse = "_Test Warehouse - _TC"
		scio.insert()

		update_status("Closed", so.name)

		self.assertRaises(frappe.ValidationError, make_subcontracting_inward_order, so.name)
		self.assertRaises(frappe.ValidationError, scio.submit)

	def test_inward_order_refuses_two_rows_for_one_sales_order_item(self):
		item_list = [{"item_code": "Service Item 1", "qty": 5, "fg_item": "Basic FG Item", "fg_item_qty": 5}]
		so = make_sales_order(is_subcontracted=1, item_list=item_list)
		scio = make_subcontracting_inward_order(so.name)
		scio.items[0].delivery_warehouse = "_Test Warehouse - _TC"
		scio.append("items", scio.items[0].as_dict(no_default_fields=True))

		self.assertRaisesRegex(
			frappe.ValidationError, "Duplicate row 2 with same Sales Order Item", scio.submit
		)

	def test_delivery_mapper_qty(self):
		so, scio = create_so_scio()
		frappe.new_doc("Stock Entry").update(scio.make_rm_stock_entry_inward()).submit()
		scio.reload()
		wo = frappe.get_doc("Work Order", scio.make_work_order()[0])
		wo.skip_transfer = 1
		wo.required_items[-1].source_warehouse = "Stores - _TC"
		wo.submit()
		frappe.new_doc("Stock Entry").update(make_stock_entry_from_wo(wo.name, "Manufacture")).submit()
		scio.reload()
		delivery = frappe.new_doc("Stock Entry").update(scio.make_subcontracting_delivery())
		delivery.items[0].qty = 3
		delivery.submit()

		scio.reload()
		with self.change_settings("Selling Settings", allow_delivery_of_overproduced_qty=1):
			delivery = frappe.new_doc("Stock Entry").update(scio.make_subcontracting_delivery())
		self.assertEqual(delivery.items[0].qty, 2)
		delivery.submit()

		scio.reload()
		delivery = frappe.new_doc("Stock Entry").update(scio.make_subcontracting_delivery())
		self.assertFalse([item for item in delivery.items if item.is_finished_item])

	def test_delivery_and_return_limits_cover_every_row_of_one_item(self):
		so, scio = create_so_scio()
		frappe.new_doc("Stock Entry").update(scio.make_rm_stock_entry_inward()).submit()
		scio.reload()
		wo = frappe.get_doc("Work Order", scio.make_work_order()[0])
		wo.skip_transfer = 1
		wo.required_items[-1].source_warehouse = "Stores - _TC"
		wo.submit()
		frappe.new_doc("Stock Entry").update(make_stock_entry_from_wo(wo.name, "Manufacture")).submit()
		make_stock_entry(
			item_code="Basic FG Item",
			qty=5,
			to_warehouse="_Test Warehouse - _TC",
			purpose="Material Receipt",
			rate=100,
		)
		scio.reload()
		delivery = frappe.new_doc("Stock Entry").update(scio.make_subcontracting_delivery())
		delivery.append("items", delivery.items[0].as_dict(no_default_fields=True))
		self.assertRaises(frappe.ValidationError, delivery.submit)

		delivery.items = [delivery.items[0], delivery.items[-1]]
		delivery.items[0].qty = 3
		delivery.items[1].qty = 2
		delivery.submit()
		scio.reload()
		self.assertEqual(scio.items[0].delivered_qty, 5)

		fg_return = frappe.new_doc("Stock Entry").update(scio.make_subcontracting_return())
		fg_return.items[0].t_warehouse = "_Test Warehouse - _TC"
		fg_return.append("items", fg_return.items[0].as_dict(no_default_fields=True))
		self.assertRaises(frappe.ValidationError, fg_return.submit)

		fg_return.items[0].qty = 3
		fg_return.items[1].qty = 2
		fg_return.submit()
		scio.reload()
		self.assertEqual(scio.items[0].returned_qty, 5)

		fg_return.cancel()
		delivery.cancel()
		scio.reload()
		self.assertEqual((scio.items[0].delivered_qty, scio.items[0].returned_qty), (0, 0))

	def test_subcontracting_return_uses_delivery_expense_account(self):
		so, scio = create_delivered_so_scio()
		delivery_account = frappe.db.get_value(
			"Stock Entry Detail",
			{"scio_detail": scio.items[0].name, "docstatus": 1},
			"expense_account",
		)

		fg_return = frappe.new_doc("Stock Entry").update(scio.make_subcontracting_return())
		fg_return.items[0].qty = 2
		fg_return.items[0].t_warehouse = "_Test Warehouse - _TC"
		fg_return.save()

		self.assertEqual(fg_return.items[0].expense_account, delivery_account)

	def test_subcontracting_delivery_keeps_the_chosen_difference_account(self):
		so, scio = create_manufactured_so_scio()
		delivery = frappe.new_doc("Stock Entry").update(scio.make_subcontracting_delivery())
		delivery.save()
		self.assertEqual(
			delivery.items[0].expense_account,
			frappe.get_cached_value("Company", delivery.company, "default_expense_account"),
		)

		delivery.items[0].expense_account = "Freight and Forwarding Charges - _TC"
		delivery.save()
		self.assertEqual(delivery.items[0].expense_account, "Freight and Forwarding Charges - _TC")

	def test_subcontracting_return_uses_the_chosen_delivery_account(self):
		so, scio = create_manufactured_so_scio()
		delivery = frappe.new_doc("Stock Entry").update(scio.make_subcontracting_delivery())
		delivery.items[0].expense_account = "Freight and Forwarding Charges - _TC"
		delivery.submit()

		scio.reload()
		fg_return = frappe.new_doc("Stock Entry").update(scio.make_subcontracting_return())
		self.assertEqual(fg_return.items[0].expense_account, "Freight and Forwarding Charges - _TC")

	def test_subcontracting_return_account_over_several_deliveries(self):
		freight, marketing = "Freight and Forwarding Charges - _TC", "Marketing Expenses - _TC"
		so, scio = create_manufactured_so_scio()

		def deliver(qty, account):
			delivery = frappe.new_doc("Stock Entry").update(scio.make_subcontracting_delivery())
			delivery.items[0].update({"qty": qty, "expense_account": account})
			delivery.submit()
			scio.reload()
			return delivery

		def return_account():
			scio.reload()
			fg_return = frappe.new_doc("Stock Entry").update(scio.make_subcontracting_return())
			fg_return.items[0].update({"qty": 1, "t_warehouse": "_Test Warehouse - _TC"})
			fg_return.save()
			return fg_return.items[0].expense_account

		deliver(3, freight)
		second = deliver(2, freight)
		self.assertEqual(return_account(), freight)

		second.cancel()
		third = deliver(2, marketing)
		self.assertEqual(
			return_account(), frappe.get_cached_value("Company", scio.company, "default_expense_account")
		)

		third.cancel()
		self.assertEqual(return_account(), freight)

	def test_extra_receipt_of_bom_item_uses_existing_row(self):
		so, scio = create_so_scio()
		frappe.new_doc("Stock Entry").update(scio.make_rm_stock_entry_inward()).submit()

		scio.reload()
		rm_in = frappe.new_doc("Stock Entry").update(scio.make_rm_stock_entry_inward())
		rm_in.items = []
		rm_in.append(
			"items",
			{
				"item_code": "Basic RM",
				"qty": 4,
				"t_warehouse": scio.customer_warehouse,
				"against_fg": scio.items[0].name,
			},
		)
		rm_in.submit()

		scio.reload()
		rows = [row for row in scio.received_items if row.rm_item_code == "Basic RM"]
		self.assertEqual([row.received_qty for row in rows], [9])

		wo = frappe.get_doc("Work Order", scio.make_work_order()[0])
		wo.skip_transfer = 1
		wo.required_items[-1].source_warehouse = "Stores - _TC"
		wo.submit()

	def test_rm_return_cancel_blocked_by_later_work_order(self):
		so, scio = create_so_scio()
		batch_no = receive_batch_twice(scio)[0]
		rm_return = frappe.new_doc("Stock Entry").update(scio.make_rm_return())
		rm_return.items = [item for item in rm_return.items if item.item_code == "RM with Batch"]
		rm_return.items[0].update(
			{"qty": 1, "use_serial_batch_fields": 1, "batch_no": batch_no, "serial_and_batch_bundle": None}
		)
		rm_return.submit()

		scio.reload()
		wo = frappe.get_doc("Work Order", scio.make_work_order()[0])
		wo.skip_transfer = 1
		wo.required_items[-1].source_warehouse = "Stores - _TC"
		wo.qty = 1
		wo.submit()

		rm_return.reload()
		rm_return.select_print_heading = (
			frappe.get_doc(doctype="Print Heading", print_heading="_Test Return Heading")
			.insert(ignore_if_duplicate=True)
			.name
		)
		rm_return.save()

		self.assertRaisesRegex(frappe.ValidationError, "Cancel the Work Order first", rm_return.cancel)

	def test_closed_work_order_releases_the_allocation_of_material_returned_from_wip(self):
		from erpnext.manufacturing.doctype.work_order.work_order import (
			close_work_order,
			make_stock_return_entry,
		)

		so, scio = create_so_scio()
		frappe.new_doc("Stock Entry").update(scio.make_rm_stock_entry_inward()).submit()
		scio.reload()
		wo = frappe.get_doc("Work Order", scio.make_work_order()[0])
		wo.wip_warehouse = "Work In Progress - _TC"
		next(
			item for item in wo.required_items if item.item_code == "Self RM"
		).source_warehouse = "Stores - _TC"
		wo.submit()
		frappe.new_doc("Stock Entry").update(
			make_stock_entry_from_wo(wo.name, "Material Transfer for Manufacture")
		).submit()
		close_work_order(wo.name, "Closed")
		make_stock_return_entry(wo.name).submit()

		scio.reload()
		basic_rm = next(row for row in scio.received_items if row.rm_item_code == "Basic RM")
		self.assertEqual(basic_rm.work_order_qty, 0)

	def test_rm_return_cancel_blocked_by_later_closed_work_order(self):
		from erpnext.manufacturing.doctype.work_order.work_order import close_work_order

		so, scio = create_so_scio()
		batch_no = receive_batch_twice(scio)[0]
		rm_return = frappe.new_doc("Stock Entry").update(scio.make_rm_return())
		rm_return.items = [item for item in rm_return.items if item.item_code == "RM with Batch"]
		rm_return.items[0].update(
			{"qty": 1, "use_serial_batch_fields": 1, "batch_no": batch_no, "serial_and_batch_bundle": None}
		)
		rm_return.submit()

		scio.reload()
		wo = frappe.get_doc("Work Order", scio.make_work_order()[0])
		wo.skip_transfer = 1
		wo.required_items[-1].source_warehouse = "Stores - _TC"
		wo.qty = 2
		wo.submit()
		frappe.new_doc("Stock Entry").update(make_stock_entry_from_wo(wo.name, "Manufacture", 1)).submit()
		close_work_order(wo.name, "Closed")

		rm_return.reload()
		rm_return.select_print_heading = (
			frappe.get_doc(doctype="Print Heading", print_heading="_Test Return Heading")
			.insert(ignore_if_duplicate=True)
			.name
		)
		rm_return.save()

		self.assertRaisesRegex(frappe.ValidationError, "Cancel the Work Order first", rm_return.cancel)

	def test_cancel_rm_return_restores_each_batch_reservation(self):
		so, scio = create_so_scio()
		batch_no, batch_row = receive_batch_twice(scio)
		wo = frappe.get_doc("Work Order", scio.make_work_order()[0])
		wo.skip_transfer = 1
		wo.required_items[-1].source_warehouse = "Stores - _TC"
		wo.qty = 1
		wo.submit()

		def get_delivered_qty_per_reservation():
			return [
				frappe.db.get_value(
					"Serial and Batch Entry", {"parent": sre, "batch_no": batch_no}, "delivered_qty"
				)
				for sre in frappe.get_all(
					"Stock Reservation Entry",
					{
						"voucher_type": "Subcontracting Inward Order",
						"voucher_detail_no": batch_row.scio_detail,
						"docstatus": 1,
					},
					pluck="name",
					order_by="creation",
				)
			]

		delivered_before_return = get_delivered_qty_per_reservation()
		scio.reload()
		rm_return = frappe.new_doc("Stock Entry").update(scio.make_rm_return())
		rm_return.items = [item for item in rm_return.items if item.item_code == "RM with Batch"]
		rm_return.submit()
		rm_return.cancel()

		self.assertEqual(get_delivered_qty_per_reservation(), delivered_before_return)

	def test_rm_return_cancel_allowed_when_later_work_order_takes_another_batch(self):
		so, scio = create_so_scio()
		rm_in = frappe.new_doc("Stock Entry").update(scio.make_rm_stock_entry_inward())
		next(item for item in rm_in.items if item.item_code == "RM with Batch").qty = 3
		rm_in.submit()

		scio.reload()
		rm_return = frappe.new_doc("Stock Entry").update(scio.make_rm_return())
		rm_return.items = [item for item in rm_return.items if item.item_code == "RM with Batch"]
		rm_return.submit()

		scio.reload()
		rm_in = frappe.new_doc("Stock Entry").update(scio.make_rm_stock_entry_inward())
		rm_in.items = [item for item in rm_in.items if item.item_code == "RM with Batch"]
		rm_in.submit()

		scio.reload()
		wo = frappe.get_doc("Work Order", scio.make_work_order()[0])
		wo.skip_transfer = 1
		wo.required_items[-1].source_warehouse = "Stores - _TC"
		wo.qty = 1
		wo.submit()

		rm_return.cancel()
		self.assertEqual(rm_return.docstatus, 2)

	def test_plain_rm_return_cancel_allowed_after_later_work_order(self):
		so, scio = create_so_scio()
		frappe.new_doc("Stock Entry").update(scio.make_rm_stock_entry_inward()).submit()

		scio.reload()
		rm_return = frappe.new_doc("Stock Entry").update(scio.make_rm_return())
		rm_return.items = [item for item in rm_return.items if item.item_code == "Basic RM"]
		rm_return.items[0].qty = 1
		rm_return.submit()

		scio.reload()
		wo = frappe.get_doc("Work Order", scio.make_work_order()[0])
		wo.skip_transfer = 1
		wo.required_items[-1].source_warehouse = "Stores - _TC"
		wo.qty = 1
		wo.submit()

		rm_return.cancel()
		self.assertEqual(rm_return.docstatus, 2)

	def test_material_from_customer_keeps_fully_received_material_at_zero(self):
		for received_qty in (5, 7):
			with self.subTest(received_qty=received_qty):
				so, scio = create_so_scio()
				rm_in = frappe.new_doc("Stock Entry").update(scio.make_rm_stock_entry_inward())
				rm_in.items = [item for item in rm_in.items if item.item_code == "Basic RM"]
				rm_in.items[0].qty = received_qty
				rm_in.submit()

				scio.reload()
				rm_in = frappe.new_doc("Stock Entry").update(scio.make_rm_stock_entry_inward())
				row = next(item for item in rm_in.items if item.item_code == "Basic RM")
				self.assertEqual(row.qty, 0)
				self.assertTrue(row.scio_detail)

	def test_variant_without_bom_uses_template_bom(self):
		variant, template_bom = make_subcontracted_variant()
		item_list = [{"item_code": "Service Item 1", "qty": 5, "fg_item": variant.name, "fg_item_qty": 5}]

		so = make_sales_order(is_subcontracted=1, item_list=item_list)
		scio = make_subcontracting_inward_order(so.name)

		self.assertEqual(scio.items[0].bom, template_bom.name)

	def test_fg_reference_names_follow_inward_order_read_access(self):
		from erpnext.controllers.subcontracting_inward_controller import get_fg_reference_names

		so, scio = create_so_scio()
		args = ("Subcontracting Inward Order Item", "", "name", 0, 20)
		expected = [[scio.items[0].name, scio.items[0].item_code, scio.items[0].delivery_warehouse]]
		outside = make_company_fenced_user("scio-fg-outside@example.com", ["Stock User"], OTHER_COMPANY)
		inside = make_company_fenced_user("scio-fg-inside@example.com", ["Stock User"], "_Test Company")

		with as_user(outside):
			with self.assertRaises(frappe.PermissionError):
				get_fg_reference_names(*args, {"parent": scio.name})
			self.assertEqual(get_fg_reference_names(*args, {"parent": ["like", "%"]}), [])

		with as_user(inside):
			self.assertEqual(
				[list(row) for row in get_fg_reference_names(*args, {"parent": scio.name})], expected
			)


def create_manufactured_so_scio():
	so, scio = create_so_scio()
	frappe.new_doc("Stock Entry").update(scio.make_rm_stock_entry_inward()).submit()
	scio.reload()
	wo = frappe.get_doc("Work Order", scio.make_work_order()[0])
	wo.skip_transfer = 1
	wo.required_items[-1].source_warehouse = "Stores - _TC"
	wo.submit()
	frappe.new_doc("Stock Entry").update(make_stock_entry_from_wo(wo.name, "Manufacture")).submit()
	scio.reload()
	return so, scio


def create_delivered_so_scio():
	so, scio = create_manufactured_so_scio()
	frappe.new_doc("Stock Entry").update(scio.make_subcontracting_delivery()).submit()
	scio.reload()
	return so, scio


def create_scio_with_secondary_item():
	"""Make a Work Order (Skip Material Transfer) for an inward order whose BOM has a scrap item."""
	new_bom = frappe.copy_doc(frappe.get_doc("BOM", "BOM-Basic FG Item-001"))
	new_bom.secondary_items.append(
		frappe.new_doc("BOM Secondary Item", item_code="Basic RM 2", qty=1, secondary_item_type="Scrap")
	)
	new_bom.submit()
	sc_bom = frappe.get_doc("Subcontracting BOM", {"finished_good": "Basic FG Item"})
	sc_bom.finished_good_bom = new_bom.name
	sc_bom.save()

	so, scio = create_so_scio()
	frappe.new_doc("Stock Entry").update(scio.make_rm_stock_entry_inward()).submit()
	scio.reload()
	wo = frappe.get_doc("Work Order", scio.make_work_order()[0])
	wo.skip_transfer = 1
	wo.required_items[-1].source_warehouse = "Stores - _TC"
	wo.submit()
	return scio, wo


def receive_batch_twice(scio, first_qty=3):
	"""Receive the batch raw material in two entries that share one batch; the second takes the rest."""
	from erpnext.stock.serial_batch_bundle import get_batch_nos

	rm_in = frappe.new_doc("Stock Entry").update(scio.make_rm_stock_entry_inward())
	batch_row = next(item for item in rm_in.items if item.item_code == "RM with Batch")
	batch_row.qty = first_qty
	rm_in.submit()
	batch_no = next(iter(get_batch_nos(batch_row.serial_and_batch_bundle)))

	scio.reload()
	rm_in = frappe.new_doc("Stock Entry").update(scio.make_rm_stock_entry_inward())
	rm_in.items = [item for item in rm_in.items if item.item_code == "RM with Batch"]
	rm_in.items[0].update({"use_serial_batch_fields": 1, "batch_no": batch_no})
	rm_in.submit()

	scio.reload()
	return batch_no, batch_row


def receive_customer_material(scio, rm_item, qty, rate):
	"""Receive the material at the rate, also beyond its required qty."""
	received_item = next(item for item in scio.received_items if item.rm_item_code == rm_item)
	rm_in = frappe.new_doc("Stock Entry").update(scio.make_rm_stock_entry_inward())
	rm_in.items = []
	rm_in.append(
		"items",
		{
			"scio_detail": received_item.name,
			"item_code": rm_item,
			"qty": qty,
			"transfer_qty": qty,
			"basic_rate": rate,
			"t_warehouse": received_item.warehouse,
			"stock_uom": received_item.stock_uom,
		},
	)
	rm_in.submit()
	scio.reload()
	return rm_in


def make_work_order_with_extra_material():
	"""Receive 7 Basic RM for an order that needs 5 and make one Work Order for all of it."""
	so, scio = create_so_scio()
	rm_in = frappe.new_doc("Stock Entry").update(scio.make_rm_stock_entry_inward())
	next(row for row in rm_in.items if row.item_code == "Basic RM").qty = 7
	rm_in.submit()
	scio.reload()
	return scio, submit_work_order(scio)


def submit_work_order(scio):
	"""Submit a skip-transfer Work Order for the whole inward order item."""
	wo = frappe.get_doc("Work Order", scio.make_work_order()[0])
	wo.skip_transfer = 1
	wo.required_items[-1].source_warehouse = "Stores - _TC"
	wo.submit()
	return wo


def make_manufacture_with_extra_material(extra_qtys):
	_so, scio = create_so_scio()
	frappe.new_doc("Stock Entry").update(scio.make_rm_stock_entry_inward()).submit()
	scio.reload()
	wo = frappe.get_doc("Work Order", scio.make_work_order()[0])
	wo.skip_transfer = 1
	wo.required_items[-1].source_warehouse = "Stores - _TC"
	wo.submit()

	manufacture = frappe.new_doc("Stock Entry").update(make_stock_entry_from_wo(wo.name, "Manufacture"))
	for qty in extra_qtys:
		manufacture.append("items", {"item_code": "_Test Item", "qty": qty, "s_warehouse": "Stores - _TC"})
	manufacture.submit()
	return scio, manufacture


def make_outward_bundles(stock_entry):
	"""Pick the outward bundles of a draft, which this branch does only on submit."""
	stock_entry.docstatus = 1
	stock_entry.make_serial_and_batch_bundle_for_outward()
	stock_entry.docstatus = 0


def get_picked_batches(stock_entry):
	"""Batch qty in the bundle of each row."""
	from erpnext.stock.serial_batch_bundle import get_batch_nos

	return [
		{batch_no: abs(d.qty) for batch_no, d in get_batch_nos(row.serial_and_batch_bundle).items()}
		for row in stock_entry.items
	]


def receive_batch_in_two_lots(scio):
	"""Receive the batch raw material as 3, then the other 2 in a new batch; return both batches."""
	from erpnext.stock.serial_batch_bundle import get_batch_nos

	batches = []
	for qty in (3, 2):
		rm_in = frappe.new_doc("Stock Entry").update(scio.make_rm_stock_entry_inward())
		rm_in.items = [item for item in rm_in.items if item.item_code == "RM with Batch"]
		rm_in.items[0].qty = qty
		rm_in.submit()
		batches.append(next(iter(get_batch_nos(rm_in.items[0].serial_and_batch_bundle))))
		scio.reload()

	return batches


<<<<<<< HEAD
def create_so_scio(service_item="Service Item 1", fg_item="Basic FG Item"):
=======
def make_manufacture_with_extra_material(extra_qtys):
	_so, scio = create_so_scio()
	frappe.new_doc("Stock Entry").update(scio.make_rm_stock_entry_inward()).submit()
	scio.reload()
	wo = frappe.get_doc("Work Order", scio.make_work_order()[0])
	wo.skip_transfer = 1
	wo.required_items[-1].source_warehouse = "Stores - _TC"
	wo.submit()

	manufacture = frappe.new_doc("Stock Entry").update(make_stock_entry_from_wo(wo.name, "Manufacture"))
	for qty in extra_qtys:
		manufacture.append("items", {"item_code": "_Test Item", "qty": qty, "s_warehouse": "Stores - _TC"})
	manufacture.submit()
	return scio, manufacture


def make_manufacture_with_self_rm_from_two_warehouses(second_warehouse_qty):
	"""Manufacture taking 3 Self RM from Stores and the rest from _Test Warehouse 1."""
	make_stock_entry(
		item_code="Self RM",
		qty=second_warehouse_qty,
		to_warehouse="_Test Warehouse 1 - _TC",
		purpose="Material Receipt",
	)
	so, scio = create_so_scio()
	frappe.new_doc("Stock Entry").update(scio.make_rm_stock_entry_inward()).submit()
	scio.reload()
	wo = frappe.get_doc("Work Order", scio.make_work_order()[0])
	wo.skip_transfer = 1
	wo.required_items[-1].source_warehouse = "Stores - _TC"
	wo.submit()

	manufacture = frappe.new_doc("Stock Entry").update(make_stock_entry_from_wo(wo.name, "Manufacture"))
	self_rm = next(item for item in manufacture.items if item.item_code == "Self RM")
	self_rm.qty = 3
	second_warehouse = frappe.copy_doc(self_rm)
	second_warehouse.update({"qty": second_warehouse_qty, "s_warehouse": "_Test Warehouse 1 - _TC"})
	manufacture.append("items", second_warehouse)
	manufacture.submit()
	return so, scio, manufacture


def create_so_scio(service_item="Service Item 1", fg_item="Basic FG Item", warehouse="_Test Warehouse - _TC"):
>>>>>>> b4ec95d (test(subcontracting): share setup of own material consumed from two warehouses)
	item_list = [{"item_code": service_item, "qty": 5, "fg_item": fg_item, "fg_item_qty": 5}]
	so = make_sales_order(is_subcontracted=1, item_list=item_list)
	scio = make_subcontracting_inward_order(so.name)
	scio.items[0].delivery_warehouse = "_Test Warehouse - _TC"
	scio.submit()
	scio.reload()
	return so, scio


def create_test_data():
	make_subcontracted_items()
	make_raw_materials()
	make_service_items()
	make_bom_for_subcontracted_items()
	make_subcontracting_boms()
	create_warehouse("_Test Customer Warehouse - _TC", {"customer": "_Test Customer"})


def make_subcontracted_items():
	sub_contracted_items = {
		"Basic FG Item": {},
		"FG Item with Serial": {
			"has_serial_no": 1,
			"serial_no_series": "FGS.####",
		},
		"FG Item with Batch": {
			"has_batch_no": 1,
			"create_new_batch": 1,
			"batch_series": "FGB.####",
		},
		"FG Item with Serial and Batch": {
			"has_serial_no": 1,
			"serial_no_series": "FGS.####",
			"has_batch_no": 1,
			"create_new_batch": 1,
			"batch_series": "FGB.####",
		},
	}

	for item, properties in sub_contracted_items.items():
		if not frappe.db.exists("Item", item):
			properties.update({"is_stock_item": 1, "is_sub_contracted_item": 1})
			make_item(item, properties)


def make_raw_materials():
	customer_provided_raw_materials = {
		"Basic RM": {},
		"Basic RM 2": {},
		"RM with Serial": {"has_serial_no": 1, "serial_no_series": "RMS.####"},
		"RM with Batch": {
			"has_batch_no": 1,
			"create_new_batch": 1,
			"batch_number_series": "RMB.####",
		},
		"RM with Serial and Batch": {
			"has_serial_no": 1,
			"serial_no_series": "RMS.####",
			"has_batch_no": 1,
			"create_new_batch": 1,
			"batch_number_series": "RMB.####",
		},
	}

	for item, properties in customer_provided_raw_materials.items():
		if not frappe.db.exists("Item", item):
			properties.update({"is_stock_item": 1, "is_purchase_item": 0, "is_customer_provided_item": 1})
			make_item(item, properties)

	self_raw_materials = {
		"Self RM": {},
		"Self RM 2": {},
	}

	for item, properties in self_raw_materials.items():
		if not frappe.db.exists("Item", item):
			properties.update({"is_stock_item": 1, "valuation_rate": 10})
			make_item(item, properties)


def make_service_items():
	from erpnext.controllers.tests.test_subcontracting_controller import make_service_item

	service_items = {
		"Service Item 1": {},
		"Service Item 2": {},
		"Service Item 3": {},
		"Service Item 4": {},
	}

	for item, properties in service_items.items():
		make_service_item(item, properties)


def make_bom_for_subcontracted_items():
	from erpnext.manufacturing.doctype.production_plan.test_production_plan import make_bom

	boms = {
		"Basic FG Item": [
			"Basic RM",
			"RM with Serial",
			"RM with Batch",
			"RM with Serial and Batch",
			"Self RM",
		],
		"FG Item with Serial": [
			"Basic RM",
			"RM with Serial",
			"RM with Batch",
			"RM with Serial and Batch",
			"Self RM",
		],
		"FG Item with Batch": [
			"Basic RM",
			"RM with Serial",
			"RM with Batch",
			"RM with Serial and Batch",
			"Self RM",
		],
		"FG Item with Serial and Batch": [
			"Basic RM",
			"RM with Serial",
			"RM with Batch",
			"RM with Serial and Batch",
			"Self RM",
		],
	}

	for item_code, raw_materials in boms.items():
		if not frappe.db.exists("BOM", {"item": item_code}):
			make_bom(
				item=item_code, raw_materials=raw_materials, rate=100, currency="INR", set_as_default_bom=1
			)


def make_subcontracting_boms():
	subcontracting_boms = [
		{
			"finished_good": "Basic FG Item",
			"service_item": "Service Item 1",
		},
		{
			"finished_good": "FG Item with Serial",
			"service_item": "Service Item 2",
		},
		{
			"finished_good": "FG Item with Batch",
			"service_item": "Service Item 3",
		},
		{
			"finished_good": "FG Item with Serial and Batch",
			"service_item": "Service Item 4",
		},
	]

	for subcontracting_bom in subcontracting_boms:
		if not frappe.db.exists("Subcontracting BOM", {"finished_good": subcontracting_bom["finished_good"]}):
			doc = frappe.get_doc(
				{
					"doctype": "Subcontracting BOM",
					"finished_good": subcontracting_bom["finished_good"],
					"service_item": subcontracting_bom["service_item"],
					"is_active": 1,
				}
			)
			doc.insert()
			doc.save()


def cancel_one_of_two_deliveries(index):
	"""Deliver 3 and then 2, cancel delivery `index`; return each reservation's delivered qty."""
	scio = make_scio_with_two_manufactures()
	deliveries = [make_delivery_of_qty(scio, qty) for qty in (3, 2)]
	deliveries[index].cancel()
	return get_delivered_reservations(scio)


def make_scio_with_two_manufactures():
	"""Order with 3 and then 2 manufactured, each reserved for delivery."""
	so, scio = create_so_scio()
	frappe.new_doc("Stock Entry").update(scio.make_rm_stock_entry_inward()).submit()
	scio.reload()
	wo = frappe.get_doc("Work Order", scio.make_work_order()[0])
	wo.skip_transfer = 1
	wo.required_items[-1].source_warehouse = "Stores - _TC"
	wo.submit()
	for qty in (3, 2):
		frappe.new_doc("Stock Entry").update(make_stock_entry_from_wo(wo.name, "Manufacture", qty)).submit()

	return scio


def make_delivery_of_qty(scio, qty):
	scio.reload()
	delivery = frappe.new_doc("Stock Entry").update(scio.make_subcontracting_delivery())
	delivery.items[0].qty = qty
	return delivery.submit()


def get_delivered_reservations(scio):
	reservations = frappe.get_all(
		"Stock Reservation Entry",
		filters={"voucher_detail_no": scio.items[0].name, "docstatus": 1},
		fields=["reserved_qty", "delivered_qty"],
		order_by="creation",
		as_list=True,
	)
	return [tuple(reservation) for reservation in reservations]
