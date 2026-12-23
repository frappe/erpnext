# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and contributors
# License: GNU General Public License v3. See license.txt

import frappe
from frappe.utils import nowdate

from erpnext.buying.doctype.purchase_order.test_purchase_order import create_purchase_order
from erpnext.stock.doctype.item.test_item import make_item
from erpnext.stock.services.goods_inward import make_receipt_from_goods_inward_note
from erpnext.tests.utils import ERPNextTestSuite


def make_inward_warehouse(name="_Test Factory Gate"):
	from erpnext.stock.services.test_quality_warehouse import make_warehouse

	return make_warehouse(name)


def receive_from_note(note, qty=None):
	receipt = make_receipt_from_goods_inward_note(note.name)
	if qty is not None:
		receipt.items[0].qty = qty
		receipt.items[0].received_qty = qty
	receipt.insert(ignore_permissions=True)
	receipt.submit()
	return receipt


def make_goods_inward_note(order, qty=None, submit=True):
	note = frappe.get_doc(
		{
			"doctype": "Goods Inward Note",
			"order_type": "Purchase Order",
			"order": order.name,
			"warehouse": make_inward_warehouse(),
		}
	)
	note.get_items_from_order()
	if qty is not None:
		for row in note.items:
			row.qty = qty
	note.insert(ignore_permissions=True)
	if submit:
		note.submit()
	return note


def submit_custody_inspection(note, item_code, status="Accepted", decided_quantity=None):
	"""A manual custody verdict on the note's row of the item."""
	inspection = frappe.get_doc(
		{
			"doctype": "Quality Inspection",
			"inspection_type": "Incoming",
			"reference_type": "Goods Inward Note",
			"reference_name": note.name,
			"item_code": item_code,
			"manual_inspection": 1,
			"status": status,
			"sample_size": 0,
			"decided_quantity": decided_quantity,
			"report_date": nowdate(),
			"inspected_by": frappe.session.user,
		}
	)
	inspection.insert(ignore_permissions=True)
	inspection.submit()
	return inspection


class TestGoodsInwardNote(ERPNextTestSuite):
	def test_note_prefills_from_the_order_and_tracks_custody(self):
		item = make_item(properties={"is_stock_item": 1}).name
		order = create_purchase_order(item_code=item, qty=10)

		note = make_goods_inward_note(order)
		self.assertEqual(note.supplier, order.supplier)
		self.assertEqual(len(note.items), 1)
		self.assertEqual(note.items[0].qty, 10)
		self.assertEqual(note.status, "In Custody")

		# the consignment moves: the same note follows it
		note.db_set("warehouse", make_inward_warehouse("_Test Customs Area"))

		# a second note for the same order only offers what no open note holds
		second = frappe.get_doc(
			{
				"doctype": "Goods Inward Note",
				"order_type": "Purchase Order",
				"order": order.name,
				"warehouse": make_inward_warehouse(),
			}
		)
		second.get_items_from_order()
		self.assertEqual(second.items, [])

	def test_receipt_is_capped_to_custody_and_books_back(self):
		item = make_item(properties={"is_stock_item": 1}).name
		order = create_purchase_order(item_code=item, qty=10)
		note = make_goods_inward_note(order, qty=6)

		receipt = make_receipt_from_goods_inward_note(note.name)
		self.assertEqual(len(receipt.items), 1)
		self.assertEqual(receipt.items[0].qty, 6)
		self.assertEqual(receipt.items[0].goods_inward_note, note.name)

		# receiving more than custody holds is refused
		receipt.items[0].qty = 7
		receipt.items[0].received_qty = 7
		receipt.insert(ignore_permissions=True)
		self.assertRaises(frappe.ValidationError, receipt.submit)

		receipt.reload()
		receipt.items[0].qty = 4
		receipt.items[0].received_qty = 4
		receipt.save(ignore_permissions=True)
		receipt.submit()

		note.reload()
		self.assertEqual(note.items[0].received_qty, 4)
		self.assertEqual(note.status, "Partially Received")

		# the rest follows on a second receipt; the note closes
		second = make_receipt_from_goods_inward_note(note.name)
		self.assertEqual(second.items[0].qty, 2)
		second.insert(ignore_permissions=True)
		second.submit()
		note.reload()
		self.assertEqual(note.status, "Received")

		# cancelling a receipt gives the quantity back to custody
		second.cancel()
		note.reload()
		self.assertEqual(note.items[0].received_qty, 4)
		self.assertEqual(note.status, "Partially Received")

	def test_note_speaks_the_orders_unit_of_measure(self):
		item = make_item(properties={"is_stock_item": 1})
		item.append("uoms", {"uom": "Box", "conversion_factor": 10})
		item.save()

		order = create_purchase_order(
			rm_items=[
				{
					"item_code": item.name,
					"warehouse": "_Test Warehouse - _TC",
					"qty": 2,
					"uom": "Box",
					"conversion_factor": 10,
					"rate": 100,
					"schedule_date": nowdate(),
				}
			]
		)

		# arrivals, receipts and capacities all live in the order row's unit,
		# with the stock equivalent shown beside the count
		note = make_goods_inward_note(order)
		self.assertEqual(note.items[0].qty, 2)
		self.assertEqual(note.items[0].uom, "Box")
		self.assertEqual(note.items[0].conversion_factor, 10)
		self.assertEqual(note.items[0].stock_qty, 20)

		receipt = make_receipt_from_goods_inward_note(note.name)
		self.assertEqual(receipt.items[0].qty, 2)
		self.assertEqual(receipt.items[0].uom, "Box")

	def test_custody_rows_decide_pieces_not_boxes(self):
		item = make_item(
			properties={
				"is_stock_item": 1,
				"has_serial_no": 1,
				"serial_no_series": "BOX-SN-.#####",
			}
		)
		item.append("uoms", {"uom": "Box", "conversion_factor": 10})
		item.save()

		order = create_purchase_order(
			rm_items=[
				{
					"item_code": item.name,
					"warehouse": "_Test Warehouse - _TC",
					"qty": 2,
					"uom": "Box",
					"conversion_factor": 10,
					"rate": 100,
					"schedule_date": nowdate(),
				}
			]
		)
		note = make_goods_inward_note(order)

		def sample_inspection(**values):
			inspection = frappe.get_doc(
				{
					"doctype": "Quality Inspection",
					"inspection_type": "Incoming",
					"reference_type": "Goods Inward Note",
					"reference_name": note.name,
					"item_code": item.name,
					"manual_inspection": 1,
					"status": "Accepted",
					"sample_size": 1,
					"report_date": nowdate(),
					"inspected_by": frappe.session.user,
					**values,
				}
			)
			return inspection

		# custody inspects physical stock units: 2 boxes hold 20 pieces, and a
		# partial verdict decides pieces of them
		partial = sample_inspection(decided_quantity=5)
		partial.insert(ignore_permissions=True)
		partial.submit()

		# bounded by the stock quantity still undecided (15 of 20 remain)
		oversized = sample_inspection(decided_quantity=16)
		oversized.insert(ignore_permissions=True)
		self.assertRaises(frappe.ValidationError, oversized.submit)

	def test_disabled_warehouse_is_refused(self):
		location = make_inward_warehouse("_Test Closed Yard")
		frappe.db.set_value("Warehouse", location, "disabled", 1)

		item = make_item(properties={"is_stock_item": 1}).name
		order = create_purchase_order(item_code=item, qty=2)
		note = frappe.get_doc(
			{
				"doctype": "Goods Inward Note",
				"order_type": "Purchase Order",
				"order": order.name,
				"warehouse": location,
			}
		)
		note.get_items_from_order()
		self.assertRaises(frappe.ValidationError, note.insert)

	def test_warehouse_of_another_company_is_refused(self):
		from erpnext.stock.doctype.warehouse.test_warehouse import create_warehouse

		warehouse = create_warehouse("_Test GIN Other Company WH", company="_Test Company 1")
		item = make_item(properties={"is_stock_item": 1}).name
		order = create_purchase_order(item_code=item, qty=2)
		note = frappe.get_doc(
			{
				"doctype": "Goods Inward Note",
				"order_type": "Purchase Order",
				"order": order.name,
				"warehouse": warehouse,
			}
		)
		note.get_items_from_order()
		self.assertRaises(frappe.ValidationError, note.insert)

	def make_manual_note(self, item, qty=3, supplier="_Test Supplier", submit=True):
		note = frappe.get_doc(
			{
				"doctype": "Goods Inward Note",
				"company": "_Test Company",
				"supplier": supplier,
				"warehouse": make_inward_warehouse(),
				"items": [
					{
						"item_code": item,
						"qty": qty,
						"uom": frappe.db.get_value("Item", item, "stock_uom"),
					}
				],
			}
		)
		note.insert(ignore_permissions=True)
		if submit:
			note.submit()
		return note

	def test_note_without_order_submits_and_books_receipt(self):
		item = make_item(properties={"is_stock_item": 1}).name
		note = self.make_manual_note(item, qty=3)

		self.assertFalse(note.order_type)
		self.assertFalse(note.order)
		self.assertEqual(note.status, "In Custody")

		receipt = make_receipt_from_goods_inward_note(note.name)
		self.assertEqual(receipt.doctype, "Purchase Receipt")
		self.assertEqual(receipt.supplier, "_Test Supplier")
		self.assertEqual(receipt.items[0].item_code, item)
		self.assertEqual(receipt.items[0].qty, 3)
		self.assertEqual(receipt.items[0].goods_inward_note, note.name)
		# item details arrive before the form opens, as on a receipt mapped from an order
		self.assertTrue(receipt.items[0].item_name)
		self.assertTrue(receipt.items[0].stock_uom)
		receipt.insert(ignore_permissions=True)
		receipt.submit()

		note.reload()
		self.assertEqual(note.items[0].received_qty, 3)
		self.assertEqual(note.status, "Received")

		receipt.cancel()
		note.reload()
		self.assertEqual(note.items[0].received_qty, 0)
		self.assertEqual(note.status, "In Custody")

	def test_invoice_without_order_updates_stock_and_books_back(self):
		from erpnext.stock.services.goods_inward import make_invoice_from_goods_inward_note

		item = make_item(properties={"is_stock_item": 1}).name
		note = self.make_manual_note(item, qty=2)

		invoice = make_invoice_from_goods_inward_note(note.name)
		self.assertEqual(invoice.doctype, "Purchase Invoice")
		self.assertEqual(invoice.update_stock, 1)
		self.assertEqual(invoice.supplier, "_Test Supplier")
		self.assertEqual(invoice.items[0].item_code, item)
		self.assertEqual(invoice.items[0].qty, 2)
		invoice.insert(ignore_permissions=True)
		invoice.submit()

		note.reload()
		self.assertEqual(note.items[0].received_qty, 2)
		self.assertEqual(note.status, "Received")

	def test_custody_verdicts_cover_a_note_without_an_order(self):
		from erpnext.stock.doctype.item_quality_trigger.test_item_quality_trigger import make_quality_trigger
		from erpnext.stock.services.test_quality_warehouse import make_warehouse

		item = make_item(properties={"is_stock_item": 1}).name
		make_quality_trigger(
			item_code=item,
			events=[
				{"document_type": "Goods Inward Note", "direction": "Inbound", "action": "Block"},
				{"document_type": "Purchase Receipt", "direction": "Inbound", "action": "Block"},
			],
		)
		note = self.make_manual_note(item, qty=4)
		submit_custody_inspection(note, item, decided_quantity=3)
		submit_custody_inspection(note, item, status="Rejected", decided_quantity=1)

		# rows without an order are matched to their verdicts by item: the accepted
		# units come in accepted, and the receipt needs no inspection of its own
		receipt = make_receipt_from_goods_inward_note(note.name)
		row = receipt.items[0]
		self.assertEqual((row.qty, row.rejected_qty), (3, 1))
		row.rejected_warehouse = row.rejected_warehouse or make_warehouse(
			"_Test Custody Rejects", warehouse_type="Rejected"
		)
		receipt.insert(ignore_permissions=True)
		receipt.submit()
		self.assertFalse(receipt.items[0].quality_inspection)

		# rows of two items on one note keep their own verdicts: taking the
		# rejected item as accepted is refused even if the accepted one is rejected
		other = make_item(properties={"is_stock_item": 1}).name
		make_quality_trigger(
			item_code=other,
			events=[{"document_type": "Goods Inward Note", "direction": "Inbound", "action": "Block"}],
		)
		second = self.make_manual_note(item, qty=2, submit=False)
		second.append(
			"items", {"item_code": other, "qty": 2, "uom": frappe.db.get_value("Item", other, "stock_uom")}
		)
		second.submit()
		submit_custody_inspection(second, item)
		submit_custody_inspection(second, other, status="Rejected")
		swapped = make_receipt_from_goods_inward_note(second.name)
		for row in swapped.items:
			accepted = row.item_code == other
			row.qty, row.rejected_qty, row.received_qty = (2 if accepted else 0), (0 if accepted else 2), 2
			row.rejected_warehouse = row.rejected_warehouse or make_warehouse(
				"_Test Custody Rejects", warehouse_type="Rejected"
			)
		swapped.insert(ignore_permissions=True)
		self.assertRaisesRegex(frappe.ValidationError, "custody verdicts", swapped.submit)

	def test_note_without_supplier_cannot_be_received(self):
		item = make_item(properties={"is_stock_item": 1}).name
		note = self.make_manual_note(item, supplier=None)
		with self.assertRaisesRegex(frappe.ValidationError, "Supplier"):
			make_receipt_from_goods_inward_note(note.name)

	def test_order_requires_order_type(self):
		item = make_item(properties={"is_stock_item": 1}).name
		order = create_purchase_order(item_code=item, qty=2)
		note = frappe.get_doc(
			{
				"doctype": "Goods Inward Note",
				"order": order.name,
				"warehouse": make_inward_warehouse(),
				"items": [
					{"item_code": item, "qty": 1, "uom": frappe.db.get_value("Item", item, "stock_uom")}
				],
			}
		)
		self.assertRaises(frappe.ValidationError, note.insert)

	def test_subcontracting_order_type_requires_order(self):
		item = make_item(properties={"is_stock_item": 1}).name
		note = frappe.get_doc(
			{
				"doctype": "Goods Inward Note",
				"order_type": "Subcontracting Order",
				"warehouse": make_inward_warehouse(),
				"items": [
					{"item_code": item, "qty": 1, "uom": frappe.db.get_value("Item", item, "stock_uom")}
				],
			}
		)
		self.assertRaises(frappe.ValidationError, note.insert)

	def test_stock_updating_invoice_path(self):
		from erpnext.stock.services.goods_inward import make_invoice_from_goods_inward_note

		item = make_item(properties={"is_stock_item": 1}).name
		order = create_purchase_order(item_code=item, qty=10)
		note = make_goods_inward_note(order, qty=6)

		# receive and bill in one document, capped to custody like a receipt
		invoice = make_invoice_from_goods_inward_note(note.name)
		self.assertEqual(invoice.doctype, "Purchase Invoice")
		self.assertEqual(invoice.update_stock, 1)
		self.assertEqual(invoice.items[0].qty, 6)
		self.assertEqual(invoice.items[0].goods_inward_note, note.name)

		# without Update Stock the goods never become stock — refused
		invoice.update_stock = 0
		invoice.items[0].qty = 4
		invoice.items[0].received_qty = 4
		invoice.insert(ignore_permissions=True)
		self.assertRaises(frappe.ValidationError, invoice.submit)

		invoice.reload()
		invoice.update_stock = 1
		invoice.save(ignore_permissions=True)
		invoice.submit()

		# the invoice books back onto the note like a receipt would
		note.reload()
		self.assertEqual(note.items[0].received_qty, 4)
		self.assertEqual(note.status, "Partially Received")
		second = make_invoice_from_goods_inward_note(note.name)
		self.assertEqual(second.items[0].qty, 2)

		# and cancellation gives the quantity back to custody
		invoice.cancel()
		note.reload()
		self.assertEqual(note.items[0].received_qty, 0)
		self.assertEqual(note.status, "In Custody")

	def test_outside_receipts_respect_custody_claims(self):
		from erpnext.buying.doctype.purchase_order.mapper import (
			make_purchase_invoice,
			make_purchase_receipt,
		)

		item = make_item(properties={"is_stock_item": 1}).name
		order = create_purchase_order(item_code=item, qty=10)
		make_goods_inward_note(order, qty=6)

		# a direct receipt ignoring the note may only take what custody does not claim
		direct = make_purchase_receipt(order.name)
		direct.items[0].qty = 5
		direct.items[0].received_qty = 5
		direct.insert(ignore_permissions=True)
		self.assertRaises(frappe.ValidationError, direct.submit)

		direct.reload()
		direct.items[0].qty = 4
		direct.items[0].received_qty = 4
		direct.save(ignore_permissions=True)
		direct.submit()

		# a stock-updating invoice receives like a receipt — same rule
		invoice = make_purchase_invoice(order.name)
		invoice.update_stock = 1
		invoice.items[0].qty = 1
		invoice.insert(ignore_permissions=True)
		self.assertRaises(frappe.ValidationError, invoice.submit)

	def test_received_custody_verdict_cannot_be_cancelled(self):
		from erpnext.stock.doctype.item_quality_trigger.test_item_quality_trigger import make_quality_trigger
		from erpnext.stock.services.test_quality_quarantine import unit_reading_rows

		item = make_item(properties={"is_stock_item": 1})
		make_quality_trigger(
			item_code=item.name,
			events=[{"document_type": "Goods Inward Note", "direction": "Inbound", "action": "Block"}],
			inspection_basis="Each Quantity",
		)

		order = create_purchase_order(item_code=item.name, qty=4)
		note = make_goods_inward_note(order)

		def batch():
			inspection = frappe.get_doc(
				{
					"doctype": "Quality Inspection",
					"inspection_type": "Incoming",
					"reference_type": "Goods Inward Note",
					"reference_name": note.name,
					"child_row_reference": note.items[0].name,
					"item_code": item.name,
					"inspection_basis": "Each Quantity",
					"unit_quantity": 2,
					"unit_readings": unit_reading_rows({1: ["Accepted"], 2: ["Accepted"]}),
					"report_date": nowdate(),
					"inspected_by": frappe.session.user,
				}
			)
			inspection.insert(ignore_permissions=True)
			inspection.submit()
			return inspection

		first = batch()
		batch()
		receipt = receive_from_note(note)

		# the received units stand on this verdict: it may not be cancelled
		self.assertRaises(frappe.ValidationError, first.cancel)

		# cancelling the receipt puts the goods back in custody — then it may
		receipt.cancel()
		first.reload()
		first.cancel()

	def test_closed_order_keeps_custody_with_a_pointer(self):
		item = make_item(properties={"is_stock_item": 1}).name
		order = create_purchase_order(item_code=item, qty=5)
		note = make_goods_inward_note(order)

		frappe.db.set_value("Purchase Order", order.name, "status", "Closed")
		self.assertRaises(frappe.ValidationError, make_receipt_from_goods_inward_note, note.name)

		frappe.db.set_value("Purchase Order", order.name, "status", "To Receive and Bill")
		receipt = make_receipt_from_goods_inward_note(note.name)
		self.assertEqual(receipt.items[0].qty, 5)

	def test_purchase_return_frees_the_order_claim(self):
		item = make_item(properties={"is_stock_item": 1}).name
		order = create_purchase_order(item_code=item, qty=5)
		note = make_goods_inward_note(order)
		receipt = receive_from_note(note)
		note.reload()
		self.assertEqual(note.status, "Received")

		# a reject goes back to the supplier the formal way: a purchase return
		from erpnext.controllers.sales_and_purchase_return import make_return_doc

		return_doc = make_return_doc("Purchase Receipt", receipt.name)
		return_doc.items[0].qty = -1
		return_doc.items[0].received_qty = -1
		return_doc.insert(ignore_permissions=True)
		return_doc.submit()

		# the return's negative quantities free the claim: its replacement
		# may arrive on a new note
		replacement = make_goods_inward_note(order, submit=False)
		self.assertEqual(replacement.items[0].qty, 1)
		replacement.submit()

	def test_arrivals_may_not_overshoot_the_order(self):
		item = make_item(properties={"is_stock_item": 1}).name
		order = create_purchase_order(item_code=item, qty=5)
		note = make_goods_inward_note(order)

		# a duplicated note would claim the same five units twice
		duplicate = frappe.copy_doc(note)
		self.assertRaises(frappe.ValidationError, duplicate.insert)

		# even a single unit on top overshoots the order
		excess = frappe.get_doc(
			{
				"doctype": "Goods Inward Note",
				"order_type": "Purchase Order",
				"order": order.name,
				"warehouse": make_inward_warehouse(),
				"items": [
					{
						"item_code": item,
						"qty": 1,
						"uom": frappe.db.get_value("Item", item, "stock_uom"),
					}
				],
			}
		)
		self.assertRaises(frappe.ValidationError, excess.insert)

	def test_dialog_quantity_becomes_the_decided_tranche(self):
		from erpnext.controllers.stock_controller import make_quality_inspections

		item = make_item(properties={"is_stock_item": 1}).name
		order = create_purchase_order(item_code=item, qty=5)
		note = make_goods_inward_note(order)

		# the dialog offers the undecided remainder; the user inspects a tranche
		row = note.items[0].as_dict()
		row["qty"] = 2
		created = make_quality_inspections(note.company, "Goods Inward Note", note.name, [row])
		inspection = frappe.get_doc("Quality Inspection", created[0])
		self.assertEqual(inspection.decided_quantity, 2)

	def test_inspection_offers_only_what_is_in_custody(self):
		from erpnext.controllers.stock_controller import check_item_quality_inspection

		item = make_item(properties={"is_stock_item": 1}).name
		order = create_purchase_order(item_code=item, qty=5)
		note = make_goods_inward_note(order)
		receive_from_note(note, qty=2)
		note.reload()

		# the dialog proposes what may still be inspected, not what arrived
		rows = check_item_quality_inspection("Goods Inward Note", note.docstatus, [note.items[0].as_dict()])
		self.assertEqual(rows[0]["qty"], 3)

		# and so does the inspection form itself
		inspection = frappe.get_doc(
			{
				"doctype": "Quality Inspection",
				"inspection_type": "Incoming",
				"reference_type": "Goods Inward Note",
				"reference_name": note.name,
				"child_row_reference": note.items[0].name,
				"item_code": item,
			}
		)
		self.assertEqual(inspection.get_qty_under_inspection(), 3)

	def test_sample_may_not_exceed_what_is_in_custody(self):
		item = make_item(properties={"is_stock_item": 1}).name
		order = create_purchase_order(item_code=item, qty=5)
		note = make_goods_inward_note(order)
		receive_from_note(note, qty=2)
		note.reload()

		# a sample of seven cannot describe the three units in custody — and the
		# consistency check fires on save, not only at submission
		inspection = frappe.get_doc(
			{
				"doctype": "Quality Inspection",
				"inspection_type": "Incoming",
				"reference_type": "Goods Inward Note",
				"reference_name": note.name,
				"item_code": item,
				"manual_inspection": 1,
				"status": "Accepted",
				"sample_size": 7,
				"report_date": nowdate(),
				"inspected_by": frappe.session.user,
			}
		)
		self.assertRaises(frappe.ValidationError, inspection.insert)

		inspection.sample_size = 3
		inspection.insert(ignore_permissions=True)
		inspection.submit()

	def test_each_quantity_inspection_decides_in_batches(self):
		from erpnext.controllers.stock_controller import check_item_quality_inspection
		from erpnext.stock.doctype.item_quality_trigger.test_item_quality_trigger import make_quality_trigger
		from erpnext.stock.services.test_quality_quarantine import unit_reading_rows

		item = make_item(properties={"is_stock_item": 1})
		make_quality_trigger(
			item_code=item.name,
			events=[{"document_type": "Goods Inward Note", "direction": "Inbound", "action": "Block"}],
			inspection_basis="Each Quantity",
		)

		order = create_purchase_order(item_code=item.name, qty=4)
		note = make_goods_inward_note(order)

		def batch(unit_results):
			inspection = frappe.get_doc(
				{
					"doctype": "Quality Inspection",
					"inspection_type": "Incoming",
					"reference_type": "Goods Inward Note",
					"reference_name": note.name,
					"child_row_reference": note.items[0].name,
					"item_code": item.name,
					"inspection_basis": "Each Quantity",
					"unit_quantity": len(unit_results),
					"unit_readings": unit_reading_rows(unit_results),
					"report_date": nowdate(),
					"inspected_by": frappe.session.user,
				}
			)
			inspection.insert(ignore_permissions=True)
			return inspection

		# the first tranche decides two of the four units, rejecting one
		batch({1: ["Accepted"], 2: ["Rejected"]}).submit()

		# the decided tranche is receivable at once: one accepted, one rejected
		from erpnext.stock.services.test_quality_warehouse import make_warehouse

		note.reload()
		receipt = make_receipt_from_goods_inward_note(note.name)
		row = receipt.items[0]
		self.assertEqual(row.received_qty, 2)
		self.assertEqual(row.qty, 1)
		self.assertEqual(row.rejected_qty, 1)
		row.rejected_warehouse = row.rejected_warehouse or make_warehouse(
			"_Test Custody Rejects", warehouse_type="Rejected"
		)
		receipt.insert(ignore_permissions=True)
		receipt.submit()
		note.reload()
		self.assertEqual(note.items[0].received_qty, 2)
		self.assertEqual(note.status, "Partially Received")

		# the dialog keeps offering the row, with the undecided remainder
		rows = check_item_quality_inspection("Goods Inward Note", note.docstatus, [note.items[0].as_dict()])
		self.assertEqual(rows[0]["qty"], 2)
		self.assertFalse(rows[0]["quality_inspection"])

		# no batch may decide more units than remain undecided
		oversized = batch({1: ["Accepted"], 2: ["Accepted"], 3: ["Accepted"]})
		self.assertRaises(frappe.ValidationError, oversized.submit)
		oversized.reload()
		oversized.delete()

		batch({1: ["Accepted"], 2: ["Accepted"]}).submit()

		# fully decided: the rest follows, clean of rejections already booked
		second = make_receipt_from_goods_inward_note(note.name)
		self.assertEqual(second.items[0].received_qty, 2)
		self.assertEqual(second.items[0].qty, 2)
		self.assertEqual(second.items[0].rejected_qty, 0)
		second.insert(ignore_permissions=True)
		second.submit()
		note.reload()
		self.assertEqual(note.status, "Received")

	def test_mixed_bases_decide_in_tranches(self):
		from erpnext.stock.doctype.item_quality_trigger.test_item_quality_trigger import make_quality_trigger
		from erpnext.stock.services.test_quality_quarantine import unit_reading_rows

		item = make_item(properties={"is_stock_item": 1})
		make_quality_trigger(
			item_code=item.name,
			events=[{"document_type": "Goods Inward Note", "direction": "Inbound", "action": "Block"}],
		)

		order = create_purchase_order(item_code=item.name, qty=4)
		note = make_goods_inward_note(order)

		# a sample verdict over the first tranche only — not the whole row
		sample = frappe.get_doc(
			{
				"doctype": "Quality Inspection",
				"inspection_type": "Incoming",
				"reference_type": "Goods Inward Note",
				"reference_name": note.name,
				"item_code": item.name,
				"inspection_basis": "Sample",
				"manual_inspection": 1,
				"status": "Accepted",
				"sample_size": 2,
				"decided_quantity": 5,
				"report_date": nowdate(),
				"inspected_by": frappe.session.user,
			}
		)
		sample.insert(ignore_permissions=True)
		# it cannot decide more than is undecided
		self.assertRaises(frappe.ValidationError, sample.submit)

		sample.reload()
		sample.decided_quantity = 2
		sample.save(ignore_permissions=True)
		sample.submit()

		# the decided tranche is receivable; the rest still waits
		receipt = make_receipt_from_goods_inward_note(note.name)
		self.assertEqual(receipt.items[0].received_qty, 2)
		self.assertEqual(receipt.items[0].qty, 2)

		# the remainder is decided per unit — bases mix freely across tranches
		batch = frappe.get_doc(
			{
				"doctype": "Quality Inspection",
				"inspection_type": "Incoming",
				"reference_type": "Goods Inward Note",
				"reference_name": note.name,
				"child_row_reference": note.items[0].name,
				"item_code": item.name,
				"inspection_basis": "Each Quantity",
				"unit_quantity": 2,
				"unit_readings": unit_reading_rows({1: ["Accepted"], 2: ["Rejected"]}),
				"report_date": nowdate(),
				"inspected_by": frappe.session.user,
			}
		)
		batch.insert(ignore_permissions=True)
		batch.submit()

		receipt = make_receipt_from_goods_inward_note(note.name)
		row = receipt.items[0]
		self.assertEqual(row.received_qty, 4)
		self.assertEqual(row.qty, 3)
		self.assertEqual(row.rejected_qty, 1)

	def test_sample_after_batches_covers_only_the_remainder(self):
		from erpnext.stock.doctype.item_quality_trigger.test_item_quality_trigger import make_quality_trigger
		from erpnext.stock.services.test_quality_quarantine import unit_reading_rows

		item = make_item(properties={"is_stock_item": 1})
		make_quality_trigger(
			item_code=item.name,
			events=[{"document_type": "Goods Inward Note", "direction": "Inbound", "action": "Block"}],
			inspection_basis="Each Quantity",
		)

		order = create_purchase_order(item_code=item.name, qty=3)
		note = make_goods_inward_note(order)

		# one unit decided per-unit; it passes
		first = frappe.get_doc(
			{
				"doctype": "Quality Inspection",
				"inspection_type": "Incoming",
				"reference_type": "Goods Inward Note",
				"reference_name": note.name,
				"child_row_reference": note.items[0].name,
				"item_code": item.name,
				"inspection_basis": "Each Quantity",
				"unit_quantity": 1,
				"unit_readings": unit_reading_rows({1: ["Accepted"]}),
				"report_date": nowdate(),
				"inspected_by": frappe.session.user,
			}
		)
		first.insert(ignore_permissions=True)
		first.submit()

		# the inspector fails the rest on a sample — without naming the row
		sample = frappe.get_doc(
			{
				"doctype": "Quality Inspection",
				"inspection_type": "Incoming",
				"reference_type": "Goods Inward Note",
				"reference_name": note.name,
				"item_code": item.name,
				"inspection_basis": "Sample",
				"manual_inspection": 1,
				"status": "Rejected",
				"sample_size": 2,
				"report_date": nowdate(),
				"inspected_by": frappe.session.user,
			}
		)
		sample.insert(ignore_permissions=True)
		# it binds to the same row, the earlier inspection notwithstanding
		self.assertEqual(sample.child_row_reference, note.items[0].name)

		# three sampled units cannot describe the two undecided ones — on save
		sample.sample_size = 3
		self.assertRaises(frappe.ValidationError, sample.save)

		sample.reload()
		sample.submit()

		# the rejection covers only the remainder the sample decided
		receipt = make_receipt_from_goods_inward_note(note.name)
		row = receipt.items[0]
		self.assertEqual(row.received_qty, 3)
		self.assertEqual(row.qty, 1)
		self.assertEqual(row.rejected_qty, 2)

	def test_block_trigger_gates_the_receipt_not_the_note(self):
		from erpnext.stock.doctype.item_quality_trigger.test_item_quality_trigger import make_quality_trigger

		item = make_item(properties={"is_stock_item": 1})
		make_quality_trigger(
			item_code=item.name,
			events=[{"document_type": "Goods Inward Note", "direction": "Inbound", "action": "Block"}],
		)

		# arrival is a fact: the note submits with no inspection in sight
		order = create_purchase_order(item_code=item.name, qty=4)
		note = make_goods_inward_note(order)

		# but the goods may not become stock until the custody verdict is in
		self.assertRaises(frappe.ValidationError, make_receipt_from_goods_inward_note, note.name)

		# nor may a hand-built receipt slip past the gate
		from erpnext.buying.doctype.purchase_order.mapper import make_purchase_receipt

		sneak = make_purchase_receipt(order.name)
		sneak.items[0].goods_inward_note = note.name
		sneak.insert(ignore_permissions=True)
		self.assertRaises(frappe.ValidationError, sneak.submit)
		sneak.reload()
		sneak.delete()

		inspection = frappe.get_doc(
			{
				"doctype": "Quality Inspection",
				"inspection_type": "Incoming",
				"reference_type": "Goods Inward Note",
				"reference_name": note.name,
				"item_code": item.name,
				"manual_inspection": 1,
				"status": "Accepted",
				"sample_size": 1,
				"report_date": nowdate(),
				"inspected_by": frappe.session.user,
			}
		)
		inspection.insert(ignore_permissions=True)
		inspection.submit()

		note.reload()
		from erpnext.stock.doctype.goods_inward_note.goods_inward_note import get_custody_split

		verdicts = get_custody_split([note.items[0].name])[note.items[0].name]
		self.assertEqual(verdicts.decided, 4)

		receipt = make_receipt_from_goods_inward_note(note.name)
		self.assertEqual(receipt.items[0].qty, 4)

		# the custody verdict already decided these goods: the receipt must not
		# demand a second inspection of its own
		receipt.insert(ignore_permissions=True)
		receipt.submit()
		self.assertEqual(receipt.docstatus, 1)

	def test_custody_rejection_rides_the_receipt_as_rejected_qty(self):
		from erpnext.stock.doctype.item_quality_trigger.test_item_quality_trigger import make_quality_trigger
		from erpnext.stock.services.test_quality_quarantine import unit_reading_rows
		from erpnext.stock.services.test_quality_warehouse import make_warehouse

		item = make_item(properties={"is_stock_item": 1})
		make_quality_trigger(
			item_code=item.name,
			events=[{"document_type": "Goods Inward Note", "direction": "Inbound", "action": "Block"}],
			inspection_basis="Each Quantity",
		)

		order = create_purchase_order(item_code=item.name, qty=3)
		note = make_goods_inward_note(order)

		# inspected in custody, against the submitted note
		inspection = frappe.get_doc(
			{
				"doctype": "Quality Inspection",
				"inspection_type": "Incoming",
				"reference_type": "Goods Inward Note",
				"reference_name": note.name,
				"item_code": item.name,
				"inspection_basis": "Each Quantity",
				"unit_quantity": 3,
				"unit_readings": unit_reading_rows({1: ["Accepted"], 2: ["Accepted"], 3: ["Rejected"]}),
				"report_date": nowdate(),
				"inspected_by": frappe.session.user,
			}
		)
		inspection.insert(ignore_permissions=True)
		inspection.submit()
		note.reload()

		# the verdict prefills the split: the full delivery is received, the
		# rejected unit as rejected quantity bound for a Rejected warehouse
		receipt = make_receipt_from_goods_inward_note(note.name)
		row = receipt.items[0]
		self.assertEqual(row.received_qty, 3)
		self.assertEqual(row.qty, 2)
		self.assertEqual(row.rejected_qty, 1)

		rejects = row.rejected_warehouse or make_warehouse("_Test Custody Rejects", warehouse_type="Rejected")
		row.rejected_warehouse = rejects
		receipt.insert(ignore_permissions=True)
		receipt.submit()

		# everything left custody: accepted into stock, rejected into Rejected
		note.reload()
		self.assertEqual(note.items[0].received_qty, 3)
		self.assertEqual(note.status, "Received")
		self.assertEqual(
			frappe.db.get_value(
				"Stock Ledger Entry",
				{"voucher_no": receipt.name, "warehouse": rejects, "is_cancelled": 0},
				"actual_qty",
			),
			1,
		)

		# a second receipt has nothing left to propose
		self.assertRaises(frappe.ValidationError, make_receipt_from_goods_inward_note, note.name)

	def test_custody_verdict_skips_requarantine_at_the_receipt(self):
		from erpnext.stock.doctype.item_quality_trigger.test_item_quality_trigger import make_quality_trigger
		from erpnext.stock.services.test_quality_quarantine import make_qc_store, make_qc_warehouse

		qc = make_qc_warehouse("_Test QC Custody WH")
		store = make_qc_store(qc)
		item = make_item(properties={"is_stock_item": 1})
		make_quality_trigger(
			item_code=item.name,
			events=[{"document_type": "Goods Inward Note", "direction": "Inbound", "action": "Warn"}],
		)
		make_quality_trigger(
			item_code=item.name,
			events=[{"document_type": "Purchase Receipt", "direction": "Inbound", "action": "Quarantine"}],
			warehouse=store,
		)

		order = create_purchase_order(item_code=item.name, qty=2, warehouse=store)
		note = make_goods_inward_note(order)

		inspection = frappe.get_doc(
			{
				"doctype": "Quality Inspection",
				"inspection_type": "Incoming",
				"reference_type": "Goods Inward Note",
				"reference_name": note.name,
				"item_code": item.name,
				"manual_inspection": 1,
				"status": "Accepted",
				"sample_size": 1,
				"report_date": nowdate(),
				"inspected_by": frappe.session.user,
			}
		)
		inspection.insert(ignore_permissions=True)
		inspection.submit()
		note.reload()

		# already decided in custody: the receipt is not routed to quarantine
		receipt = make_receipt_from_goods_inward_note(note.name)
		receipt.insert(ignore_permissions=True)
		receipt.submit()
		self.assertNotEqual(receipt.items[0].warehouse, qc)
		self.assertEqual(
			frappe.get_all("Quality Control Lot", filters={"source_document": receipt.name}, pluck="name"),
			[],
		)

	def test_batch_tracked_item_inspects_in_custody_without_a_batch(self):
		item = make_item(
			properties={
				"is_stock_item": 1,
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "GIN-BATCH-.#####",
			}
		).name
		order = create_purchase_order(item_code=item, qty=2)
		note = make_goods_inward_note(order)

		# custody precedes stock identity: no batch exists to record yet
		inspection = frappe.get_doc(
			{
				"doctype": "Quality Inspection",
				"inspection_type": "Incoming",
				"reference_type": "Goods Inward Note",
				"reference_name": note.name,
				"item_code": item,
				"manual_inspection": 1,
				"status": "Accepted",
				"sample_size": 1,
				"report_date": nowdate(),
				"inspected_by": frappe.session.user,
			}
		)
		inspection.insert(ignore_permissions=True)
		inspection.submit()
		self.assertEqual(inspection.docstatus, 1)

	def test_serialized_item_inspects_in_custody_with_typed_serials(self):
		item = make_item(
			properties={
				"is_stock_item": 1,
				"has_serial_no": 1,
				"serial_no_series": "GIN-SN-.#####",
			}
		).name
		order = create_purchase_order(item_code=item, qty=2)
		note = make_goods_inward_note(order)

		# the supplier's printed serials exist on paper only — no Serial No
		# records exist before the receipt creates them
		inspection = frappe.get_doc(
			{
				"doctype": "Quality Inspection",
				"inspection_type": "Incoming",
				"reference_type": "Goods Inward Note",
				"reference_name": note.name,
				"item_code": item,
				"manual_inspection": 1,
				"status": "Accepted",
				"serial_no": "SUP-SN-0001\nSUP-SN-0002",
				"report_date": nowdate(),
				"inspected_by": frappe.session.user,
			}
		)
		inspection.insert(ignore_permissions=True)
		inspection.submit()
		self.assertEqual(inspection.sample_size, 2)

	def test_subcontracted_purchase_order_is_refused(self):
		from erpnext.controllers.tests.test_subcontracting_controller import (
			get_subcontracting_order,
		)

		service_items = [
			{
				"warehouse": "_Test Warehouse - _TC",
				"item_code": "Subcontracted Service Item 1",
				"qty": 2,
				"rate": 100,
				"fg_item": "_Test FG Item",
				"fg_item_qty": 2,
			},
		]
		sco = get_subcontracting_order(service_items=service_items)

		# the goods arrive against the Subcontracting Order, not its purchase order
		note = frappe.get_doc(
			{
				"doctype": "Goods Inward Note",
				"order_type": "Purchase Order",
				"order": sco.purchase_order,
				"warehouse": make_inward_warehouse(),
			}
		)
		self.assertRaises(frappe.ValidationError, note.insert)

	def test_subcontracting_receipt_path(self):
		import copy

		from erpnext.controllers.tests.test_subcontracting_controller import (
			get_rm_items,
			get_subcontracting_order,
			make_stock_in_entry,
			make_stock_transfer_entry,
			set_backflush_based_on,
		)

		set_backflush_based_on("BOM")
		service_items = [
			{
				"warehouse": "_Test Warehouse - _TC",
				"item_code": "Subcontracted Service Item 1",
				"qty": 6,
				"rate": 100,
				"fg_item": "_Test FG Item",
				"fg_item_qty": 6,
			},
		]
		sco = get_subcontracting_order(service_items=service_items)
		rm_items = get_rm_items(sco.supplied_items)
		itemwise_details = make_stock_in_entry(rm_items=rm_items)
		make_stock_transfer_entry(
			sco_no=sco.name,
			rm_items=rm_items,
			itemwise_details=copy.deepcopy(itemwise_details),
		)

		# the job worker's truck arrives with the finished goods
		note = frappe.get_doc(
			{
				"doctype": "Goods Inward Note",
				"order_type": "Subcontracting Order",
				"order": sco.name,
				"warehouse": make_inward_warehouse(),
			}
		)
		note.get_items_from_order()
		note.insert(ignore_permissions=True)
		note.submit()
		self.assertEqual(note.supplier, sco.supplier)
		self.assertEqual(note.items[0].item_code, "_Test FG Item")
		self.assertEqual(note.items[0].qty, 6)

		# the receipt comes through the order's own mapper: supplied items intact
		receipt = make_receipt_from_goods_inward_note(note.name)
		self.assertEqual(receipt.doctype, "Subcontracting Receipt")
		self.assertEqual(receipt.items[0].qty, 6)
		self.assertEqual(receipt.items[0].goods_inward_note, note.name)

		# partial receipt books back onto the note
		receipt.items[0].qty = 4
		receipt.items[0].received_qty = 4
		receipt.save(ignore_permissions=True)
		# raw materials backflush as usual: custody changes nothing downstream
		self.assertTrue(receipt.supplied_items)
		receipt.submit()
		note.reload()
		self.assertEqual(note.items[0].received_qty, 4)
		self.assertEqual(note.status, "Partially Received")

		# the remainder may not be exceeded
		second = make_receipt_from_goods_inward_note(note.name)
		self.assertEqual(second.items[0].qty, 2)
		second.items[0].qty = 3
		second.items[0].received_qty = 3
		second.save(ignore_permissions=True)
		self.assertRaises(frappe.ValidationError, second.submit)

		second.reload()
		second.items[0].qty = 2
		second.items[0].received_qty = 2
		second.save(ignore_permissions=True)
		second.submit()
		note.reload()
		self.assertEqual(note.status, "Received")

		# cancelling the receipt gives the quantity back to custody
		second.cancel()
		note.reload()
		self.assertEqual(note.items[0].received_qty, 4)
		self.assertEqual(note.status, "Partially Received")

	def test_goods_awaiting_receipt_report(self):
		from erpnext.stock.report.goods_awaiting_receipt.goods_awaiting_receipt import execute

		item = make_item(properties={"is_stock_item": 1}).name
		order = create_purchase_order(item_code=item, qty=7)
		note = make_goods_inward_note(order)

		_columns, rows = execute({"item_code": item})
		row = next(r for r in rows if r["goods_inward_note"] == note.name)
		self.assertEqual(row["awaiting_qty"], 7)
		self.assertEqual(row["warehouse"], make_inward_warehouse())

		manual_item = make_item(properties={"is_stock_item": 1}).name
		manual = self.make_manual_note(manual_item, qty=2)
		_columns, rows = execute({"item_code": manual_item})
		manual_row = next(r for r in rows if r["goods_inward_note"] == manual.name)
		self.assertEqual(manual_row["awaiting_qty"], 2)
		self.assertEqual(manual_row["order"], None)

	def test_custody_split_rounds_tranches(self):
		from erpnext.controllers.stock_controller import check_item_quality_inspection
		from erpnext.stock.doctype.goods_inward_note.goods_inward_note import get_custody_split

		item = make_item(properties={"is_stock_item": 1}).name
		order = create_purchase_order(item_code=item, qty=1)
		note = make_goods_inward_note(order)

		# 0.7 + 0.2 + 0.1 falls just short of 1 in floating point
		for decided_quantity in (0.7, 0.2, 0.1):
			submit_custody_inspection(note, item, decided_quantity=decided_quantity)

		row = note.items[0].name
		split = get_custody_split([row])[row]
		self.assertEqual(split.decided, 1)
		self.assertEqual(split.undecided, 0)
		self.assertEqual(split.undecided_in_custody, 0)

		rows = check_item_quality_inspection("Goods Inward Note", note.docstatus, [note.items[0].as_dict()])
		self.assertEqual(rows[0]["qty"], 0)
		self.assertEqual(rows[0]["quality_inspection"], "fully decided")

	def test_partial_custody_verdict_leaves_the_receipt_trigger_in_force(self):
		from erpnext.stock.doctype.item_quality_trigger.test_item_quality_trigger import make_quality_trigger
		from erpnext.stock.services.test_quality_quarantine import (
			make_qc_store,
			make_qc_warehouse,
			quality_control_lots_for,
		)

		qc = make_qc_warehouse("_Test QC Partial Custody WH")
		store = make_qc_store(qc)
		item = make_item(properties={"is_stock_item": 1}).name
		make_quality_trigger(
			item_code=item,
			events=[{"document_type": "Purchase Receipt", "direction": "Inbound", "action": "Quarantine"}],
			warehouse=store,
		)

		order = create_purchase_order(item_code=item, qty=10, warehouse=store)
		note = make_goods_inward_note(order)
		submit_custody_inspection(note, item, decided_quantity=1)

		# one unit decided in custody: the other nine still need the receipt's trigger
		receipt = receive_from_note(note)
		self.assertEqual(receipt.items[0].warehouse, qc)
		lots = quality_control_lots_for(receipt.name, "Purchase Receipt")
		self.assertEqual(sum(lot.received_qty for lot in lots), 10)

	def test_block_custody_rejection_cannot_be_received_as_accepted(self):
		from erpnext.stock.doctype.item_quality_trigger.test_item_quality_trigger import make_quality_trigger
		from erpnext.stock.services.test_quality_warehouse import make_warehouse

		item = make_item(properties={"is_stock_item": 1}).name
		make_quality_trigger(
			item_code=item,
			events=[{"document_type": "Goods Inward Note", "direction": "Inbound", "action": "Block"}],
		)

		order = create_purchase_order(item_code=item, qty=10)
		note = make_goods_inward_note(order)
		submit_custody_inspection(note, item, status="Rejected")

		receipt = make_receipt_from_goods_inward_note(note.name)
		row = receipt.items[0]
		self.assertEqual(row.qty, 0)
		self.assertEqual(row.rejected_qty, 10)

		# booking the rejected units as accepted defies the custody verdict
		row.qty, row.rejected_qty, row.received_qty = 10, 0, 10
		receipt.insert(ignore_permissions=True)
		self.assertRaises(frappe.ValidationError, receipt.submit)

		# honouring it, the units go to a Rejected warehouse
		receipt.reload()
		row = receipt.items[0]
		row.qty, row.rejected_qty = 0, 10
		row.rejected_warehouse = row.rejected_warehouse or make_warehouse(
			"_Test Custody Rejects", warehouse_type="Rejected"
		)
		receipt.save(ignore_permissions=True)
		receipt.submit()
		self.assertEqual(receipt.docstatus, 1)
