# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and Contributors
# See license.txt

import frappe
from frappe.utils import add_days, flt, today

from erpnext.controllers.tests.test_subcontracting_controller import (
	get_rm_items,
	get_subcontracting_order,
	make_stock_in_entry,
	make_stock_transfer_entry,
)
from erpnext.manufacturing.doctype.production_plan.test_production_plan import make_bom
from erpnext.manufacturing.doctype.routing.test_routing import setup_operations
from erpnext.manufacturing.doctype.work_order.mapper import make_stock_entry as make_work_order_entry
from erpnext.manufacturing.doctype.work_order.test_work_order import make_wo_order_test_record
from erpnext.stock.doctype.delivery_note.test_delivery_note import create_delivery_note
from erpnext.stock.doctype.item.test_item import make_item
from erpnext.stock.doctype.serial_and_batch_bundle.api import update_serial_batch_no_ledgers
from erpnext.stock.doctype.serial_and_batch_bundle.services.batch_stock import BatchNegativeStockError
from erpnext.stock.doctype.serial_and_batch_bundle.test_serial_and_batch_bundle import (
	get_batch_from_bundle,
	make_serial_batch_bundle,
)
from erpnext.stock.doctype.stock_entry.services.serial_batch import (
	get_fg_mapping,
	get_fg_target,
	get_fg_values,
	get_raw_material_entries,
	get_voucher_fg_mapping,
	set_fg_mapping,
	set_voucher_fg_mapping,
)
from erpnext.stock.doctype.stock_entry.stock_entry_utils import make_stock_entry
from erpnext.stock.doctype.stock_reconciliation.test_stock_reconciliation import (
	create_stock_reconciliation,
)
from erpnext.stock.report.serial_no_and_batch_traceability.serial_no_and_batch_traceability import (
	execute,
)
from erpnext.stock.serial_batch_bundle import SerialBatchCreation
from erpnext.subcontracting.doctype.subcontracting_inward_order.test_subcontracting_inward_order import (
	create_so_scio,
)
from erpnext.subcontracting.doctype.subcontracting_order.subcontracting_order import (
	make_subcontracting_receipt,
)
from erpnext.subcontracting.doctype.subcontracting_receipt.test_subcontracting_receipt import (
	make_return_subcontracting_receipt,
)
from erpnext.tests.utils import ERPNextTestSuite

TRANSFERRED_BACKFLUSH = {
	"backflush_raw_materials_of_subcontract_based_on": "Material Transferred for Subcontract"
}

SERIAL_ITEM = "_Test Serialized Item With Series"


class TestSerialNoAndBatchTraceability(ERPNextTestSuite):
	def run_report(self, **extra):
		filters = frappe._dict({"company": "_Test Company"})
		filters.update(extra)
		return execute(filters)[1]

	def get_received_serial_no(self, receipt):
		bundle = frappe.db.get_value(
			"Stock Entry Detail",
			{"parent": receipt.name, "item_code": SERIAL_ITEM},
			"serial_and_batch_bundle",
		)
		return frappe.db.get_value("Serial and Batch Entry", {"parent": bundle}, "serial_no")

	def test_serial_movements_traced(self):
		"""Backward trace should surface the receipt voucher the serial came in through."""
		receipt = make_stock_entry(
			item_code=SERIAL_ITEM,
			to_warehouse="Stores - _TC",
			qty=2,
			rate=100,
			posting_date="2026-06-01",
			company="_Test Company",
		)
		serial_no = self.get_received_serial_no(receipt)

		rows = self.run_report(
			item_code=SERIAL_ITEM,
			serial_nos=[serial_no],
			traceability_direction="Backward",
		)

		traced = {row["reference_name"]: row for row in rows if row.get("reference_name")}
		self.assertIn(receipt.name, traced)

		receipt_row = traced[receipt.name]
		self.assertEqual(receipt_row["serial_no"], serial_no)
		self.assertEqual(
			receipt_row["serial_no_number"], frappe.db.get_value("Serial No", serial_no, "serial_no")
		)
		self.assertEqual(receipt_row["item_code"], SERIAL_ITEM)
		self.assertEqual(receipt_row["reference_doctype"], "Stock Entry")
		self.assertEqual(receipt_row["warehouse"], "Stores - _TC")
		self.assertEqual(receipt_row["direction"], "Backward")
		self.assertGreater(receipt_row["qty"], 0)

	def test_forward_and_backward_directions(self):
		"""'Both' should trace backward to the receipt and forward to the outward delivery."""
		receipt = make_stock_entry(
			item_code=SERIAL_ITEM,
			to_warehouse="Stores - _TC",
			qty=2,
			rate=100,
			posting_date="2026-06-01",
			company="_Test Company",
		)
		serial_no = self.get_received_serial_no(receipt)

		delivery_note = create_delivery_note(
			item_code=SERIAL_ITEM,
			qty=1,
			serial_no=frappe.db.get_value("Serial No", serial_no, "serial_no"),
			use_serial_batch_fields=1,
			warehouse="Stores - _TC",
			customer="_Test Customer",
			posting_date="2026-06-03",
			company="_Test Company",
		)

		rows = self.run_report(
			item_code=SERIAL_ITEM,
			serial_nos=[serial_no],
			traceability_direction="Both",
		)

		traced = {row["reference_name"]: row for row in rows if row.get("reference_name")}

		self.assertIn(receipt.name, traced)
		self.assertEqual(traced[receipt.name]["direction"], "Backward")

		self.assertIn(delivery_note.name, traced)
		forward_row = traced[delivery_note.name]
		self.assertEqual(forward_row["reference_doctype"], "Delivery Note")
		self.assertEqual(forward_row["serial_no"], serial_no)
		self.assertEqual(
			forward_row["serial_no_number"], frappe.db.get_value("Serial No", serial_no, "serial_no")
		)
		self.assertEqual(forward_row["direction"], "Forward")
		self.assertEqual(forward_row["customer"], delivery_note.customer)
		self.assertLess(forward_row["qty"], 0)

	def make_rm_item(self, batch=False):
		if batch:
			return make_item(
				"_Test Traceability RM Batch Item",
				{
					"has_batch_no": 1,
					"create_new_batch": 1,
					"batch_number_series": "TRC-RMB-.#####",
					"is_stock_item": 1,
				},
			).name

		return make_item(
			"_Test Traceability RM Serial Item",
			{"has_serial_no": 1, "serial_no_series": "TRC-RM-.#####", "is_stock_item": 1},
		).name

	def make_fg_item(self, batch=False):
		if batch:
			return make_item(
				"_Test Traceability FG Batch Item",
				{
					"has_batch_no": 1,
					"create_new_batch": 1,
					"batch_number_series": "TRC-FGB-.#####",
					"is_stock_item": 1,
				},
			).name

		return make_item(
			"_Test Traceability FG Serial Item",
			{"has_serial_no": 1, "serial_no_series": "TRC-FG-.#####", "is_stock_item": 1},
		).name

	def receive(self, item_code, qty=3):
		receipt = make_stock_entry(
			item_code=item_code, to_warehouse="Stores - _TC", qty=qty, rate=100, company="_Test Company"
		)
		return frappe.get_all(
			"Serial and Batch Entry",
			{"parent": receipt.items[0].serial_and_batch_bundle},
			pluck="serial_no",
		)

	def make_repack(self, raw_materials, finished_goods, submit=True):
		"""raw_materials / finished_goods: [(item_code, qty, serial nos for a user created bundle or None)]"""
		repack = frappe.new_doc("Stock Entry")
		repack.update({"purpose": "Repack", "stock_entry_type": "Repack", "company": "_Test Company"})

		for item_code, qty, serial_nos in raw_materials:
			repack.append(
				"items",
				{
					"item_code": item_code,
					"qty": qty,
					"s_warehouse": "Stores - _TC",
					"uom": "Nos",
					"stock_uom": "Nos",
					"conversion_factor": 1.0,
					"serial_and_batch_bundle": serial_nos
					and self.make_bundle(item_code, "Stores - _TC", -qty, serial_nos),
				},
			)

		for item_code, qty, serial_nos in finished_goods:
			repack.append(
				"items",
				{
					"item_code": item_code,
					"qty": qty,
					"t_warehouse": "Finished Goods - _TC",
					"uom": "Nos",
					"stock_uom": "Nos",
					"conversion_factor": 1.0,
					# several finished goods need their rates set by hand
					"set_basic_rate_manually": 1 if len(finished_goods) > 1 else 0,
					"basic_rate": 100,
					"serial_and_batch_bundle": serial_nos
					and self.make_bundle(item_code, "Finished Goods - _TC", qty, serial_nos),
				},
			)

		repack.save()
		if submit:
			repack.submit()

		return repack

	def make_bundle(self, item_code, warehouse, qty, serial_nos):
		"""A bundle the user creates first and links to the draft entry."""
		return make_serial_batch_bundle(
			{
				"item_code": item_code,
				"warehouse": warehouse,
				"qty": qty,
				"rate": 100,
				"serial_nos": serial_nos,
				"voucher_type": "Stock Entry",
				"posting_date": today(),
				"do_not_submit": True,
			}
		).name

	def new_fg_serial_nos(self, item_code, qty=3):
		"""Serial nos the user creates for the finished goods; the site's naming decides their names."""
		return [
			frappe.get_doc(
				{
					"doctype": "Serial No",
					"serial_no": f"TRC-FGM-{frappe.generate_hash(length=8).upper()}",
					"item_code": item_code,
					"company": "_Test Company",
				}
			)
			.insert()
			.name
			for _ in range(qty)
		]

	def get_rm_serials_by_fg_serial(self, fg_item, fg_serial_nos):
		rows = self.run_report(item_code=fg_item, serial_nos=fg_serial_nos, traceability_direction="Backward")

		rm_serials_by_fg = {}
		current_fg = None
		for row in rows:
			if row.get("indent") == 0:
				current_fg = row.get("serial_no")
				rm_serials_by_fg.setdefault(current_fg, set())
			elif row.get("indent") == 1 and (row.get("serial_no") or row.get("batch_no")):
				rm_serials_by_fg[current_fg].add(row.get("serial_no") or row.get("batch_no"))

		return rm_serials_by_fg

	def get_forward_fg_rows(self, item_code, repack, **filters):
		rows = self.run_report(item_code=item_code, traceability_direction="Forward", **filters)
		return [row for row in rows if row.get("reference_name") == repack.name and row["indent"] == 0]

	@ERPNextTestSuite.change_settings(
		"Stock Settings",
		{"auto_create_serial_and_batch_bundle_for_outward": 1, "auto_map_raw_materials_to_finished_goods": 1},
	)
	def test_auto_mapping_on_submit(self):
		"""Auto created bundles: each finished good serial gets one raw material serial, in order."""
		rm_item, fg_item = self.make_rm_item(), self.make_fg_item()
		rm_serial_nos = self.receive(rm_item)
		repack = self.make_repack([(rm_item, 3, None)], [(fg_item, 3, None)])

		fg_serial_nos = [row.value for row in get_fg_values(repack.name)]
		raw_materials = get_raw_material_entries(repack.name)
		self.assertEqual({row.serial_no for row in raw_materials}, set(rm_serial_nos))
		# in the order the raw material serial nos were picked
		self.assertEqual([row.fg_serial_no for row in raw_materials], fg_serial_nos)

		rm_serials_by_fg = self.get_rm_serials_by_fg_serial(fg_item, fg_serial_nos)
		for row in raw_materials:
			self.assertEqual(rm_serials_by_fg[row.fg_serial_no], {row.serial_no})

	def test_draft_mapping_is_kept_on_submit(self):
		"""User created bundles are mapped on draft; the mapping is kept and locked on submit."""
		rm_item, fg_item = self.make_rm_item(), self.make_fg_item()
		rm_serial_nos = self.receive(rm_item)
		fg_serial_nos = self.new_fg_serial_nos(fg_item)
		repack = self.make_repack([(rm_item, 3, rm_serial_nos)], [(fg_item, 3, fg_serial_nos)], submit=False)

		mapping = get_fg_mapping(repack.name)
		self.assertEqual([row.value for row in mapping["fg_values"]], fg_serial_nos)
		# shown by the physical serial no, which differs from the name when serial nos are hash named
		self.assertEqual(
			[row.label for row in mapping["fg_values"]],
			[frappe.db.get_value("Serial No", name, "serial_no") for name in fg_serial_nos],
		)

		# map in reverse order, so it differs from what the auto mapping would do
		expected = dict(zip(rm_serial_nos, reversed(fg_serial_nos), strict=True))
		set_fg_mapping(repack.name, {row.name: expected[row.serial_no] for row in mapping["raw_materials"]})

		repack.reload()
		repack.submit()

		raw_materials = get_raw_material_entries(repack.name)
		self.assertEqual({row.serial_no: row.fg_serial_no for row in raw_materials}, expected)
		self.assertRaises(frappe.ValidationError, set_fg_mapping, repack.name, {raw_materials[0].name: None})

		rm_serials_by_fg = self.get_rm_serials_by_fg_serial(fg_item, fg_serial_nos)
		for rm_serial_no, fg_serial_no in expected.items():
			self.assertEqual(rm_serials_by_fg[fg_serial_no], {rm_serial_no})

		fg_rows = self.get_forward_fg_rows(rm_item, repack, serial_nos=[rm_serial_nos[0]])
		self.assertEqual(
			[(row["serial_no"], row["qty"]) for row in fg_rows], [(expected[rm_serial_nos[0]], 1)]
		)

	def test_serial_batch_selector_keeps_the_fg_mapping(self):
		rm_item, fg_item = self.make_rm_item(), self.make_fg_item()
		rm_serial_nos = self.receive(rm_item)
		fg_serial_nos = self.new_fg_serial_nos(fg_item)
		repack = self.make_repack([(rm_item, 3, rm_serial_nos)], [(fg_item, 3, fg_serial_nos)], submit=False)
		expected = dict(zip(rm_serial_nos, reversed(fg_serial_nos), strict=True))
		set_fg_mapping(
			repack.name,
			{row.name: expected[row.serial_no] for row in get_fg_mapping(repack.name)["raw_materials"]},
		)

		# the selector saves the bundle again with new entries
		rm_row = repack.items[0]
		update_serial_batch_no_ledgers(
			rm_row.serial_and_batch_bundle,
			[{"serial_no": serial_no} for serial_no in rm_serial_nos],
			rm_row,
			repack,
			warehouse="Stores - _TC",
		)

		entries = frappe.get_all(
			"Serial and Batch Entry",
			filters={"parent": rm_row.serial_and_batch_bundle},
			fields=["serial_no", "fg_serial_no"],
		)
		self.assertEqual({row.serial_no: row.fg_serial_no for row in entries}, expected)

	def test_qty_change_keeps_the_fg_mapping_of_a_batch(self):
		raw, fg_item = self.make_batch_item("TRKR"), self.make_fg_item()
		raw_batch = self.get_batch(
			make_stock_entry(item_code=raw, to_warehouse="Stores - _TC", qty=5, rate=100), 0
		)
		fg_serial_nos = self.new_fg_serial_nos(fg_item, qty=2)
		repack = self.make_repack([(raw, 4, None)], [(fg_item, 2, fg_serial_nos)], submit=False)
		repack.items[0].serial_and_batch_bundle = make_serial_batch_bundle(
			frappe._dict(
				{
					"item_code": raw,
					"warehouse": "Stores - _TC",
					"qty": -4,
					"batches": frappe._dict({raw_batch: 4}),
					"voucher_type": "Stock Entry",
					"type_of_transaction": "Outward",
					"do_not_submit": True,
				}
			)
		).name
		repack.save()
		raw_entry = get_fg_mapping(repack.name)["raw_materials"][0]
		set_fg_mapping(repack.name, {raw_entry.name: fg_serial_nos[0]})

		# a new qty rebuilds the bundle, as a subcontracting receipt does for its supplied items
		SerialBatchCreation(
			{
				"item_code": raw,
				"warehouse": "Stores - _TC",
				"serial_and_batch_bundle": repack.items[0].serial_and_batch_bundle,
				"type_of_transaction": "Outward",
				"qty": -3,
			}
		).update_serial_and_batch_entries()

		entries = frappe.get_all(
			"Serial and Batch Entry",
			filters={"parent": repack.items[0].serial_and_batch_bundle},
			fields=["batch_no", "qty", "fg_serial_no"],
		)
		self.assertEqual(
			[(row.batch_no, row.qty, row.fg_serial_no) for row in entries],
			[(raw_batch, -3, fg_serial_nos[0])],
		)

	@ERPNextTestSuite.change_settings("Stock Settings", {"auto_map_raw_materials_to_finished_goods": 1})
	def test_partly_mapped_draft_is_completed_on_submit(self):
		"""Raw materials left unmapped on draft are mapped to the remaining finished goods on submit."""
		rm_item, fg_item = self.make_rm_item(), self.make_fg_item()
		rm_serial_nos = self.receive(rm_item)
		fg_serial_nos = self.new_fg_serial_nos(fg_item)
		repack = self.make_repack([(rm_item, 3, rm_serial_nos)], [(fg_item, 3, fg_serial_nos)], submit=False)

		# the bundle row order is what the mapping on submit follows
		raw_materials = get_fg_mapping(repack.name)["raw_materials"]
		rm_serial_nos = [row.serial_no for row in raw_materials]
		set_fg_mapping(repack.name, {raw_materials[0].name: fg_serial_nos[2]})

		repack.reload()
		repack.submit()

		self.assertEqual(
			{row.serial_no: row.fg_serial_no for row in get_raw_material_entries(repack.name)},
			{
				rm_serial_nos[0]: fg_serial_nos[2],
				rm_serial_nos[1]: fg_serial_nos[0],
				rm_serial_nos[2]: fg_serial_nos[1],
			},
		)

	@ERPNextTestSuite.change_settings("Stock Settings", {"auto_map_raw_materials_to_finished_goods": 0})
	def test_draft_mapping_kept_when_auto_mapping_is_disabled(self):
		"""With auto mapping off, the draft mapping is kept and the rest is left unmapped."""
		rm_item, fg_item = self.make_rm_item(), self.make_fg_item()
		rm_serial_nos = self.receive(rm_item)
		fg_serial_nos = self.new_fg_serial_nos(fg_item)
		repack = self.make_repack([(rm_item, 3, rm_serial_nos)], [(fg_item, 3, fg_serial_nos)], submit=False)

		# the bundle row order is what the mapping on submit follows
		raw_materials = get_fg_mapping(repack.name)["raw_materials"]
		rm_serial_nos = [row.serial_no for row in raw_materials]
		set_fg_mapping(repack.name, {raw_materials[0].name: fg_serial_nos[2]})

		repack.reload()
		repack.submit()

		self.assertEqual(
			{row.serial_no: row.fg_serial_no for row in get_raw_material_entries(repack.name)},
			{rm_serial_nos[0]: fg_serial_nos[2], rm_serial_nos[1]: None, rm_serial_nos[2]: None},
		)

	@ERPNextTestSuite.change_settings(
		"Stock Settings",
		{"auto_create_serial_and_batch_bundle_for_outward": 1, "auto_map_raw_materials_to_finished_goods": 0},
	)
	def test_unmapped_raw_materials_can_be_mapped_after_submit(self):
		"""Auto created bundles get their raw material rows on submit, so the rows left unmapped can be mapped then."""
		rm_item, fg_item = self.make_rm_item(), self.make_fg_item()
		self.receive(rm_item)
		repack = self.make_repack([(rm_item, 3, None)], [(fg_item, 3, None)])

		mapping = get_fg_mapping(repack.name)
		fg_serial_nos = [row.value for row in mapping["fg_values"]]
		raw_materials = mapping["raw_materials"]
		self.assertEqual([row.fg_serial_no for row in raw_materials], [None, None, None])

		set_fg_mapping(repack.name, {raw_materials[0].name: fg_serial_nos[2]})
		set_fg_mapping(
			repack.name,
			{raw_materials[1].name: fg_serial_nos[0], raw_materials[2].name: fg_serial_nos[1]},
		)

		expected = {
			raw_materials[0].serial_no: fg_serial_nos[2],
			raw_materials[1].serial_no: fg_serial_nos[0],
			raw_materials[2].serial_no: fg_serial_nos[1],
		}
		self.assertEqual(
			{row.serial_no: row.fg_serial_no for row in get_raw_material_entries(repack.name)}, expected
		)

		# a mapped raw material is fixed once the entry is submitted
		self.assertRaises(
			frappe.ValidationError, set_fg_mapping, repack.name, {raw_materials[0].name: fg_serial_nos[0]}
		)
		self.assertRaises(frappe.ValidationError, set_fg_mapping, repack.name, {raw_materials[0].name: None})

		rm_serials_by_fg = self.get_rm_serials_by_fg_serial(fg_item, fg_serial_nos)
		for rm_serial_no, fg_serial_no in expected.items():
			self.assertEqual(rm_serials_by_fg[fg_serial_no], {rm_serial_no})

		repack.cancel()
		self.assertRaises(frappe.ValidationError, get_fg_mapping, repack.name)

	@ERPNextTestSuite.change_settings(
		"Stock Settings",
		{"auto_create_serial_and_batch_bundle_for_outward": 1, "auto_map_raw_materials_to_finished_goods": 1},
	)
	def test_auto_mapping_to_fg_batch(self):
		"""A single finished good batch takes every raw material, both directions."""
		rm_item, fg_item = self.make_rm_item(), self.make_fg_item(batch=True)
		rm_serial_nos = self.receive(rm_item)
		repack = self.make_repack([(rm_item, 3, None)], [(fg_item, 3, None)])

		fg_values = get_fg_values(repack.name)
		self.assertEqual([row.fg_field for row in fg_values], ["fg_batch_no"])
		fg_batch_no = fg_values[0].value
		self.assertEqual(fg_values[0].label, frappe.db.get_value("Batch", fg_batch_no, "batch_id"))
		self.assertEqual({row.fg_batch_no for row in get_raw_material_entries(repack.name)}, {fg_batch_no})

		rows = self.run_report(item_code=fg_item, batches=[fg_batch_no], traceability_direction="Backward")
		self.assertEqual(
			{row["serial_no"] for row in rows if row.get("indent") == 1 and row.get("serial_no")},
			set(rm_serial_nos),
		)

		fg_rows = self.get_forward_fg_rows(rm_item, repack, serial_nos=[rm_serial_nos[0]])
		self.assertEqual([(row["batch_no"], row["qty"]) for row in fg_rows], [(fg_batch_no, 3)])

	@ERPNextTestSuite.change_settings(
		"Stock Settings",
		{"auto_create_serial_and_batch_bundle_for_outward": 1, "auto_map_raw_materials_to_finished_goods": 1},
	)
	def test_auto_mapping_across_serial_and_batch_finished_goods(self):
		"""A Repack making a serialized and a batch tracked item maps across both, to the right item."""
		rm_item = self.make_rm_item()
		serial_fg_item, batch_fg_item = self.make_fg_item(), self.make_fg_item(batch=True)
		self.receive(rm_item)
		repack = self.make_repack([(rm_item, 3, None)], [(serial_fg_item, 2, None), (batch_fg_item, 1, None)])

		fg_values = get_fg_values(repack.name)
		self.assertEqual(
			[(row.item_code, row.fg_field) for row in fg_values],
			[
				(serial_fg_item, "fg_serial_no"),
				(serial_fg_item, "fg_serial_no"),
				(batch_fg_item, "fg_batch_no"),
			],
		)

		raw_materials = get_raw_material_entries(repack.name)
		self.assertEqual(
			[row.fg_serial_no or row.fg_batch_no for row in raw_materials],
			[row.value for row in fg_values],
		)

		# the last picked raw material went into the batch tracked finished good
		fg_rows = self.get_forward_fg_rows(rm_item, repack, serial_nos=[raw_materials[2].serial_no])
		self.assertEqual(
			[(row["item_code"], row["batch_no"], row["qty"]) for row in fg_rows],
			[(batch_fg_item, fg_values[2].value, 1)],
		)

	@ERPNextTestSuite.change_settings(
		"Stock Settings",
		{"auto_create_serial_and_batch_bundle_for_outward": 1, "auto_map_raw_materials_to_finished_goods": 1},
	)
	def test_batch_raw_material_stays_with_every_finished_good(self):
		"""A batch used across several finished good serials is not auto mapped to just one of them."""
		rm_item, batch_rm_item, fg_item = (
			self.make_rm_item(),
			self.make_rm_item(batch=True),
			self.make_fg_item(),
		)
		self.receive(rm_item)
		self.receive(batch_rm_item)
		rm_batch_no = frappe.get_all(
			"Batch", {"item": batch_rm_item}, pluck="name", order_by="creation desc"
		)[0]

		repack = self.make_repack([(rm_item, 3, None), (batch_rm_item, 3, None)], [(fg_item, 3, None)])
		fg_serial_nos = [row.value for row in get_fg_values(repack.name)]

		batch_entries = [
			row for row in get_raw_material_entries(repack.name) if row.item_code == batch_rm_item
		]
		self.assertEqual([(row.fg_serial_no, row.fg_batch_no) for row in batch_entries], [(None, None)])

		for rm_values in self.get_rm_serials_by_fg_serial(fg_item, fg_serial_nos).values():
			self.assertIn(rm_batch_no, rm_values)

		# the serialized raw material is fully mapped, which must not shrink the batch's finished goods
		fg_rows = self.get_forward_fg_rows(batch_rm_item, repack, batches=[rm_batch_no])
		self.assertEqual([(row["serial_no"], row["qty"]) for row in fg_rows], [(None, 3)])

	def test_fg_mapping_validations(self):
		rm_item, fg_item = self.make_rm_item(), self.make_fg_item()
		rm_serial_nos = self.receive(rm_item)
		repack = self.make_repack(
			[(rm_item, 3, rm_serial_nos)], [(fg_item, 3, self.new_fg_serial_nos(fg_item))], submit=False
		)
		raw_materials = get_fg_mapping(repack.name)["raw_materials"]

		# a raw material serial is not a finished good of the entry
		self.assertRaises(
			frappe.ValidationError,
			set_fg_mapping,
			repack.name,
			{raw_materials[0].name: raw_materials[1].serial_no},
		)
		self.assertRaises(frappe.ValidationError, set_fg_mapping, repack.name, {"not-a-row": ""})

		# the mapping must be a dictionary, also when sent as JSON
		self.assertRaises(
			frappe.ValidationError, set_fg_mapping, repack.name, frappe.as_json([raw_materials[0].name])
		)

		# a bundle that belongs to another voucher can't be changed through this entry
		bundle = frappe.db.get_value("Serial and Batch Entry", raw_materials[0].name, "parent")
		frappe.db.set_value("Serial and Batch Bundle", bundle, "voucher_no", "MAT-STE-OTHER")
		self.assertRaises(frappe.ValidationError, set_fg_mapping, repack.name, {raw_materials[0].name: None})

	def test_fg_target_with_shared_serial_and_batch_name(self):
		"""A serial no and a batch no with the same name are kept apart."""
		fg_targets = {("fg_serial_no", "FG-001"), ("fg_batch_no", "FG-001"), ("fg_batch_no", "B-1")}

		self.assertEqual(get_fg_target("B-1", fg_targets, "SE"), ("fg_batch_no", "B-1"))
		self.assertEqual(
			get_fg_target({"fg_field": "fg_batch_no", "value": "FG-001"}, fg_targets, "SE"),
			("fg_batch_no", "FG-001"),
		)
		self.assertEqual(
			get_fg_target({"fg_field": "fg_serial_no", "value": "FG-001"}, fg_targets, "SE"),
			("fg_serial_no", "FG-001"),
		)
		self.assertEqual(get_fg_target(None, fg_targets, "SE"), (None, None))
		self.assertRaises(frappe.ValidationError, get_fg_target, "FG-001", fg_targets, "SE")
		self.assertRaises(
			frappe.ValidationError,
			get_fg_target,
			{"fg_field": "fg_serial_no", "value": "B-1"},
			fg_targets,
			"SE",
		)

	@ERPNextTestSuite.change_settings(
		"Stock Settings", {"auto_create_serial_and_batch_bundle_for_outward": 1}
	)
	def test_raw_batches_show_their_own_consumed_qty(self):
		raw_item = make_item(
			properties={
				"is_stock_item": 1,
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "TRQ-.#####",
			}
		).name
		fg_item = self.make_fg_item(batch=True)
		raw_batches = []
		for qty in (4, 6):
			receipt = make_stock_entry(item_code=raw_item, to_warehouse="Stores - _TC", qty=qty, rate=100)
			raw_batches.append(
				frappe.db.get_value(
					"Serial and Batch Entry", {"parent": receipt.items[0].serial_and_batch_bundle}, "batch_no"
				)
			)

		repack = self.make_repack([(raw_item, 10, None)], [(fg_item, 2, None)])
		repack.reload()
		fg_batch = frappe.db.get_value(
			"Serial and Batch Entry", {"parent": repack.items[1].serial_and_batch_bundle}, "batch_no"
		)

		rows = self.run_report(item_code=fg_item, batches=[fg_batch], traceability_direction="Backward")

		self.assertEqual(
			sorted((row["batch_no"], row["qty"]) for row in rows if row.get("indent") == 1),
			sorted([(raw_batches[0], 4), (raw_batches[1], 6)]),
		)

	def test_batch_filter_lists_serial_nos_of_a_serial_and_batch_item(self):
		item = make_item(
			properties={
				"is_stock_item": 1,
				"has_serial_no": 1,
				"serial_no_series": "TRSB-.#####",
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "TRSBB-.#####",
			}
		).name
		receipt = make_stock_entry(item_code=item, to_warehouse="Stores - _TC", qty=2, rate=100)
		entries = frappe.get_all(
			"Serial and Batch Entry",
			filters={"parent": receipt.items[0].serial_and_batch_bundle},
			fields=["serial_no", "batch_no"],
		)

		rows = self.run_report(
			item_code=item, batches=[entries[0].batch_no], traceability_direction="Backward"
		)

		self.assertEqual(
			sorted(row["serial_no"] for row in rows if row.get("serial_no")),
			sorted(e.serial_no for e in entries),
		)

	@ERPNextTestSuite.change_settings(
		"Stock Settings", {"auto_create_serial_and_batch_bundle_for_outward": 1}
	)
	def test_backward_trace_uses_the_entry_that_produced_the_batch(self):
		raw_item = make_item(
			properties={
				"is_stock_item": 1,
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "TRW-.#####",
			}
		).name
		fg_item = self.make_fg_item(batch=True)
		make_stock_entry(item_code=raw_item, to_warehouse="Stores - _TC", qty=4, rate=100)
		repack = self.make_repack([(raw_item, 4, None)], [(fg_item, 2, None)])
		repack.reload()
		fg_batch = frappe.db.get_value(
			"Serial and Batch Entry", {"parent": repack.items[1].serial_and_batch_bundle}, "batch_no"
		)
		frappe.db.set_value(
			"Batch", fg_batch, {"reference_doctype": "Work Order", "reference_name": "WO-0001"}
		)

		rows = self.run_report(item_code=fg_item, batches=[fg_batch], traceability_direction="Backward")

		self.assertEqual(
			[(row["item_code"], row["qty"]) for row in rows if row.get("indent") == 1], [(raw_item, 4)]
		)

	@ERPNextTestSuite.change_settings(
		"Stock Settings", {"auto_create_serial_and_batch_bundle_for_outward": 1}
	)
	def test_forward_trace_follows_the_finished_good_to_the_customer(self):
		raw_item = make_item(
			properties={
				"is_stock_item": 1,
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "TRF-.#####",
			}
		).name
		fg_item = self.make_fg_item(batch=True)
		receipt = make_stock_entry(item_code=raw_item, to_warehouse="Stores - _TC", qty=4, rate=100)
		raw_batch = frappe.db.get_value(
			"Serial and Batch Entry", {"parent": receipt.items[0].serial_and_batch_bundle}, "batch_no"
		)
		repack = self.make_repack([(raw_item, 4, None)], [(fg_item, 2, None)])
		repack.reload()
		fg_batch = frappe.db.get_value(
			"Serial and Batch Entry", {"parent": repack.items[1].serial_and_batch_bundle}, "batch_no"
		)
		delivery_note = create_delivery_note(
			item_code=fg_item,
			qty=1,
			batch_no=fg_batch,
			use_serial_batch_fields=1,
			warehouse="Finished Goods - _TC",
			customer="_Test Customer",
			company="_Test Company",
		)

		rows = self.run_report(item_code=raw_item, batches=[raw_batch], traceability_direction="Forward")

		self.assertIn(
			(delivery_note.name, "_Test Customer"),
			[(row.get("reference_name"), row.get("customer")) for row in rows],
		)

	def test_forward_trace_ends_where_the_batch_leaves_stock(self):
		item = self.make_batch_item("TRI")
		batch = self.get_batch(
			make_stock_entry(item_code=item, to_warehouse="Stores - _TC", qty=4, rate=100), 0
		)
		make_stock_entry(
			item_code=item,
			from_warehouse="Stores - _TC",
			to_warehouse="Finished Goods - _TC",
			qty=4,
			batch_no=batch,
			use_serial_batch_fields=1,
		)
		issue = make_stock_entry(
			item_code=item,
			from_warehouse="Finished Goods - _TC",
			qty=1,
			batch_no=batch,
			use_serial_batch_fields=1,
		)

		rows = self.run_report(item_code=item, batches=[batch], traceability_direction="Forward")

		self.assertEqual([row["reference_name"] for row in rows if row.get("item_code")], [issue.name])

	def test_forward_trace_shows_an_issue_from_each_warehouse(self):
		item = self.make_batch_item("TRH")
		batch = self.get_batch(
			make_stock_entry(item_code=item, to_warehouse="Stores - _TC", qty=4, rate=100), 0
		)
		make_stock_entry(
			item_code=item,
			from_warehouse="Stores - _TC",
			to_warehouse="Finished Goods - _TC",
			qty=1,
			batch_no=batch,
			use_serial_batch_fields=1,
		)
		issue = frappe.new_doc("Stock Entry")
		issue.update(
			{"purpose": "Material Issue", "stock_entry_type": "Material Issue", "company": "_Test Company"}
		)
		for warehouse, qty in (("Stores - _TC", 2), ("Stores - _TC", 1), ("Finished Goods - _TC", 1)):
			issue.append(
				"items",
				{
					"item_code": item,
					"qty": qty,
					"s_warehouse": warehouse,
					"batch_no": batch,
					"use_serial_batch_fields": 1,
				},
			)
		issue.submit()

		rows = self.run_report(item_code=item, batches=[batch], traceability_direction="Forward")

		self.assertCountEqual(
			[(row["warehouse"], row["qty"]) for row in rows if row.get("reference_name") == issue.name],
			[("Stores - _TC", -3), ("Finished Goods - _TC", -1)],
		)

	def test_forward_trace_ends_at_a_transfer_without_a_target_warehouse(self):
		item = self.make_batch_item("TRT")
		batch = self.get_batch(
			make_stock_entry(item_code=item, to_warehouse="Stores - _TC", qty=4, rate=100), 0
		)
		transfer = frappe.new_doc("Stock Entry")
		transfer.update(
			{
				"purpose": "Send to Subcontractor",
				"stock_entry_type": "Send to Subcontractor",
				"company": "_Test Company",
			}
		)
		transfer.append(
			"items",
			{
				"item_code": item,
				"qty": 3,
				"s_warehouse": "Stores - _TC",
				"batch_no": batch,
				"use_serial_batch_fields": 1,
			},
		)
		transfer.submit()

		rows = self.run_report(item_code=item, batches=[batch], traceability_direction="Forward")

		self.assertEqual(
			[row["qty"] for row in rows if row.get("reference_name") == transfer.name],
			[-3],
		)

	def test_forward_trace_shows_the_customer_only_to_users_who_can_read_the_invoice(self):
		from frappe.core.doctype.user_permission.test_user_permission import create_user

		from erpnext.accounts.doctype.sales_invoice.test_sales_invoice import create_sales_invoice

		item = self.make_batch_item("TRV")
		batch = self.get_batch(
			make_stock_entry(item_code=item, to_warehouse="Stores - _TC", qty=4, rate=100), 0
		)
		invoice = create_sales_invoice(
			item_code=item, qty=1, update_stock=1, warehouse="Stores - _TC", batch_no=batch
		)

		def get_customer():
			rows = self.run_report(item_code=item, batches=[batch], traceability_direction="Forward")
			return next(row.get("customer") for row in rows if row.get("reference_name") == invoice.name)

		self.assertEqual(get_customer(), invoice.customer)
		with self.set_user(create_user("traceability_stock_user@example.com", "Stock User").name):
			self.assertIsNone(get_customer())

	def test_forward_trace_hides_the_deliveries_of_a_customer_the_user_may_not_see(self):
		from frappe.core.doctype.user_permission.test_user_permission import create_user
		from frappe.desk.query_report import run

		from erpnext.stock.doctype.delivery_note.test_delivery_note import create_delivery_note

		item = self.make_batch_item("TRU")
		batch = self.get_batch(
			make_stock_entry(item_code=item, to_warehouse="Stores - _TC", qty=4, rate=100), 0
		)
		deliveries = [
			create_delivery_note(
				item_code=item, qty=1, warehouse="Stores - _TC", batch_no=batch, customer=customer
			).name
			for customer in ("_Test Customer", "_Test Customer 1")
		]
		# a Manufacturing User cannot read a Delivery Note
		for role, customer in (("Stock User", "_Test Customer 1"), ("Manufacturing User", None)):
			user = create_user(f"traceability_{frappe.scrub(role)}@example.com", role).name
			frappe.permissions.add_user_permission("Customer", "_Test Customer 1", user)

			with self.set_user(user):
				rows = run(
					"Serial No and Batch Traceability",
					{"item_code": item, "batches": [batch], "traceability_direction": "Forward"},
				)["result"]

			self.assertEqual(
				[(row["reference_name"], row["customer"]) for row in rows if row.get("item_code")],
				[(deliveries[1], customer)],
			)

	def test_forward_trace_shows_what_a_stock_reconciliation_wrote_off(self):
		item = self.make_batch_item("TRW")
		batch = self.get_batch(
			make_stock_entry(item_code=item, to_warehouse="Stores - _TC", qty=10, rate=100), 0
		)
		# a new rate takes out the whole batch and puts it back, which writes nothing off
		create_stock_reconciliation(
			item_code=item, warehouse="Stores - _TC", qty=10, rate=120, batch_no=batch
		)
		written_off = create_stock_reconciliation(
			item_code=item, warehouse="Stores - _TC", qty=9, rate=120, batch_no=batch
		)

		rows = self.run_report(item_code=item, batches=[batch], traceability_direction="Forward")

		self.assertEqual(
			[(row["reference_name"], row["qty"]) for row in rows if row.get("item_code")],
			[(written_off.name, -1)],
		)

	def test_forward_trace_skips_a_pick_list(self):
		item = self.make_batch_item("TRK")
		batch = self.get_batch(
			make_stock_entry(item_code=item, to_warehouse="Stores - _TC", qty=10, rate=100), 0
		)
		pick_list = frappe.get_doc(
			{
				"doctype": "Pick List",
				"company": "_Test Company",
				"purpose": "Material Transfer",
				"locations": [{"item_code": item, "qty": 3, "stock_qty": 3, "conversion_factor": 1}],
			}
		)
		pick_list.set_item_locations()
		pick_list.submit()

		# the pick list's bundle moves no stock
		rows = self.run_report(item_code=item, batches=[batch], traceability_direction="Forward")

		self.assertEqual([row for row in rows if row.get("item_code")], [])

	def test_forward_trace_shows_the_serial_no_a_stock_reconciliation_wrote_off_from_a_batch(self):
		item = make_item(
			properties={
				"is_stock_item": 1,
				"has_serial_no": 1,
				"serial_no_series": "TRWS-.#####",
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "TRWSB-.#####",
			}
		).name
		receipt = make_stock_entry(item_code=item, to_warehouse="Stores - _TC", qty=3, rate=100)
		entries = frappe.get_all(
			"Serial and Batch Entry",
			filters={"parent": receipt.items[0].serial_and_batch_bundle},
			fields=["serial_no", "batch_no"],
			order_by="serial_no",
		)
		batch = entries[0].batch_no
		written_off = create_stock_reconciliation(
			item_code=item,
			warehouse="Stores - _TC",
			qty=2,
			rate=100,
			batch_no=batch,
			serial_no=[entry.serial_no for entry in entries[:2]],
		)

		# traced by batch, without an item, the batch is not split into its serial nos
		rows = self.run_report(batches=[batch], traceability_direction="Forward")

		self.assertEqual(
			[(row["reference_name"], row["serial_no"], row["qty"]) for row in rows if row.get("item_code")],
			[(written_off.name, entries[2].serial_no, -1)],
		)

	def test_forward_trace_of_a_serial_no_named_like_a_batch(self):
		item = make_item(
			properties={
				"is_stock_item": 1,
				"has_serial_no": 1,
				"serial_no_series": "TRSN-.#####",
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "TRSNB-.#####",
			}
		).name
		receipt = make_stock_entry(item_code=item, to_warehouse="Stores - _TC", qty=2, rate=100)
		entries = frappe.get_all(
			"Serial and Batch Entry",
			filters={"parent": receipt.items[0].serial_and_batch_bundle},
			fields=["serial_no", "batch_no"],
			order_by="serial_no",
		)
		make_stock_entry(item_code=item, from_warehouse="Stores - _TC", qty=2, batch_no=entries[0].batch_no)

		# documents from before serial nos and batches had their own ids can share a name
		serial_no = entries[0].serial_no
		sabe = frappe.qb.DocType("Serial and Batch Entry")
		frappe.qb.update(sabe).set(sabe.batch_no, serial_no).where(sabe.batch_no == entries[0].batch_no).run()

		rows = self.run_report(serial_nos=[serial_no], traceability_direction="Forward")

		self.assertEqual(
			[(row["serial_no"], row["qty"]) for row in rows if row.get("item_code")], [(serial_no, -1)]
		)

	def make_batch_item(self, prefix):
		return make_item(
			properties={
				"is_stock_item": 1,
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": f"{prefix}-.#####",
			}
		).name

	def get_batch(self, entry, idx):
		return frappe.db.get_value(
			"Serial and Batch Entry", {"parent": entry.items[idx].serial_and_batch_bundle}, "batch_no"
		)

	def make_batch_repack(self, raw, finished_good, qty, source="Stores - _TC"):
		repack = frappe.new_doc("Stock Entry")
		repack.update({"purpose": "Repack", "stock_entry_type": "Repack", "company": "_Test Company"})
		for (item_code, batch_no, item_qty), warehouse in (
			(raw, "s_warehouse"),
			(finished_good, "t_warehouse"),
		):
			repack.append(
				"items",
				{
					"item_code": item_code,
					"qty": item_qty,
					warehouse: source if warehouse == "s_warehouse" else "Finished Goods - _TC",
					"use_serial_batch_fields": 1,
					"batch_no": batch_no,
					"basic_rate": 100,
				},
			)
		repack.insert()
		repack.submit()
		repack.reload()
		return repack

	@ERPNextTestSuite.change_settings("Stock Settings", {"auto_map_raw_materials_to_finished_goods": 1})
	def test_backward_trace_scales_raw_qty_of_a_partly_used_batch(self):
		raw_item, middle_item, fg_item = (self.make_batch_item(p) for p in ("TRS-R", "TRS-M", "TRS-F"))
		raw_batch = self.get_batch(
			make_stock_entry(item_code=raw_item, to_warehouse="Stores - _TC", qty=20, rate=100), 0
		)
		first = self.make_batch_repack((raw_item, raw_batch, 20), (middle_item, None, 10), 10)
		middle_batch = self.get_batch(first, 1)
		second = self.make_batch_repack(
			(middle_item, middle_batch, 2), (fg_item, None, 2), 2, source="Finished Goods - _TC"
		)

		rows = self.run_report(
			item_code=fg_item, batches=[self.get_batch(second, 1)], traceability_direction="Backward"
		)

		self.assertEqual(
			[(row["item_code"], row["indent"], row["qty"]) for row in rows if row.get("indent")],
			[(middle_item, 1, 2), (raw_item, 2, 4)],
		)

	def test_forward_trace_gives_customers_to_every_entry_making_the_batch(self):
		raw_item, fg_item = self.make_batch_item("TRB-R"), self.make_batch_item("TRB-F")
		raw_batch = self.get_batch(
			make_stock_entry(item_code=raw_item, to_warehouse="Stores - _TC", qty=4, rate=100), 0
		)
		fg_batch = self.get_batch(self.make_batch_repack((raw_item, raw_batch, 2), (fg_item, None, 2), 2), 1)
		self.make_batch_repack((raw_item, raw_batch, 2), (fg_item, fg_batch, 2), 2)
		delivery_note = create_delivery_note(
			item_code=fg_item,
			qty=1,
			batch_no=fg_batch,
			use_serial_batch_fields=1,
			warehouse="Finished Goods - _TC",
			customer="_Test Customer",
			company="_Test Company",
		)

		rows = self.run_report(item_code=raw_item, batches=[raw_batch], traceability_direction="Forward")

		self.assertEqual(
			[row.get("customer") for row in rows if row.get("reference_name") == delivery_note.name],
			["_Test Customer", "_Test Customer"],
		)

	@ERPNextTestSuite.change_settings("Stock Settings", {"auto_map_raw_materials_to_finished_goods": 1})
	def test_backward_trace_sums_every_output_row_of_the_batch(self):
		raw_item, fg_item = self.make_batch_item("TRO-R"), self.make_batch_item("TRO-F")
		raw_batch = self.get_batch(
			make_stock_entry(item_code=raw_item, to_warehouse="Stores - _TC", qty=10, rate=100), 0
		)
		fg_batch = (
			frappe.get_doc({"doctype": "Batch", "item": fg_item, "batch_id": frappe.generate_hash(length=10)})
			.insert()
			.name
		)
		repack = frappe.new_doc("Stock Entry")
		repack.update({"purpose": "Repack", "stock_entry_type": "Repack", "company": "_Test Company"})
		rows = [(raw_item, raw_batch, 10, "s_warehouse", "Stores - _TC")]
		rows += [(fg_item, fg_batch, qty, "t_warehouse", "Finished Goods - _TC") for qty in (4, 6)]
		for item_code, batch_no, qty, field, warehouse in rows:
			repack.append(
				"items",
				{
					"item_code": item_code,
					"qty": qty,
					field: warehouse,
					"use_serial_batch_fields": 1,
					"batch_no": batch_no,
					"set_basic_rate_manually": 1,
					"basic_rate": 100,
				},
			)
		repack.insert()
		repack.submit()

		data = self.run_report(item_code=fg_item, batches=[fg_batch], traceability_direction="Backward")

		self.assertEqual(
			[(row["item_code"], row["qty"]) for row in data if row.get("item_code")],
			[(fg_item, 10), (raw_item, 10)],
		)

	def test_backward_trace_reaches_materials_of_an_intermediate_batch(self):
		raw, intermediate, finished_good = (self.make_batch_item(p) for p in ("TRL", "TRM", "TRN"))
		receipt = make_stock_entry(item_code=raw, to_warehouse="Stores - _TC", qty=4, rate=100)
		first = self.make_batch_repack((raw, self.get_batch(receipt, 0), 4), (intermediate, None, 2), 2)
		intermediate_batch = self.get_batch(first, 1)
		frappe.db.set_value(
			"Batch", intermediate_batch, {"reference_doctype": "Work Order", "reference_name": "WO-0002"}
		)
		second = self.make_batch_repack(
			(intermediate, intermediate_batch, 2), (finished_good, None, 1), 1, source="Finished Goods - _TC"
		)

		rows = self.run_report(
			item_code=finished_good,
			batches=[self.get_batch(second, 1)],
			traceability_direction="Backward",
		)

		self.assertIn(raw, [row["item_code"] for row in rows if row.get("indent") == 2])

	def test_backward_trace_of_a_batch_repacked_into_itself(self):
		item = self.make_batch_item("TRP")
		receipt = make_stock_entry(item_code=item, to_warehouse="Stores - _TC", qty=4, rate=100)
		batch = self.get_batch(receipt, 0)
		self.make_batch_repack((item, batch, 4), (item, batch, 4), 4)

		rows = self.run_report(item_code=item, batches=[batch], traceability_direction="Backward")

		self.assertIn(receipt.name, [row.get("reference_name") for row in rows])

	@ERPNextTestSuite.change_settings("Stock Settings", {"auto_map_raw_materials_to_finished_goods": 1})
	def test_backward_trace_splits_qty_across_entries_that_made_a_batch(self):
		raw, intermediate, finished_good = (self.make_batch_item(p) for p in ("TRS", "TRT", "TRU"))
		receipt = make_stock_entry(item_code=raw, to_warehouse="Stores - _TC", qty=10, rate=100)
		raw_batch = self.get_batch(receipt, 0)
		intermediate_batch = (
			frappe.get_doc(
				{"doctype": "Batch", "item": intermediate, "batch_id": frappe.generate_hash(length=10)}
			)
			.insert()
			.name
		)
		makers = [
			self.make_batch_repack((raw, raw_batch, qty), (intermediate, intermediate_batch, qty), qty).name
			for qty in (6, 4)
		]
		consumer = self.make_batch_repack(
			(intermediate, intermediate_batch, 5), (finished_good, None, 5), 5, source="Finished Goods - _TC"
		)

		rows = self.run_report(
			item_code=finished_good,
			batches=[self.get_batch(consumer, 1)],
			traceability_direction="Backward",
		)

		intermediate_rows = {
			row["reference_name"]: row["qty"] for row in rows if row.get("item_code") == intermediate
		}
		self.assertEqual(intermediate_rows, {makers[0]: 3, makers[1]: 2})
		self.assertEqual(sorted(row["qty"] for row in rows if row.get("item_code") == raw), [2, 3])

	def make_work_order(self, finished_good, materials, qty, operations=None):
		"""materials: [(item_code, qty per unit)], each on its own operation when operations are given"""
		bom = frappe.get_doc(
			{
				"doctype": "BOM",
				"item": finished_good,
				"company": "_Test Company",
				"currency": "INR",
				"quantity": 1,
				"items": [
					{"item_code": item_code, "qty": item_qty, "rate": 100, "operation_row_id": idx + 1}
					for idx, (item_code, item_qty) in enumerate(materials)
				],
			}
		)
		if operations:
			setup_operations(operations)
			bom.update({"with_operations": 1, "track_semi_finished_goods": 1, "skip_semi_finished_goods": 1})
			for idx, operation in enumerate(operations):
				bom.append("operations", dict(operation, time_in_mins=60, sequence_id=idx + 1))

		bom.insert().submit()
		return make_wo_order_test_record(
			production_item=finished_good,
			bom_no=bom.name,
			qty=qty,
			stock_uom="Nos",
			skip_transfer=1,
			source_warehouse="Stores - _TC",
		)

	def make_work_order_entry(self, work_order, purpose, qty, **posting):
		entry = frappe.get_doc(make_work_order_entry(work_order.name, purpose, qty))
		entry.update(dict(posting, set_posting_time=bool(posting)))
		entry.insert().submit()
		return entry

	def complete_job_cards(self, work_order):
		entries = []
		for idx, operation in enumerate(work_order.operations):
			job_card = frappe.get_doc(
				"Job Card", {"work_order": work_order.name, "operation_id": operation.name}
			)
			job_card.append(
				"time_logs",
				{
					"from_time": f"2024-03-0{idx + 1} 08:00:00",
					"to_time": f"2024-03-0{idx + 1} 09:00:00",
					"completed_qty": work_order.qty,
				},
			)
			job_card.submit()
			job_card.reload()
			entries.append(frappe.get_doc(job_card.make_stock_entry_for_semi_fg_item()).submit())

		return entries

	def get_fg_batch(self, entry):
		bundle = frappe.db.get_value(
			"Stock Entry Detail", {"parent": entry.name, "is_finished_item": 1}, "serial_and_batch_bundle"
		)
		return frappe.db.get_value("Serial and Batch Entry", {"parent": bundle}, "batch_no")

	def get_traced_rows(self, item_code, batch, direction):
		rows = self.run_report(item_code=item_code, batches=[batch], traceability_direction=direction)
		return [row for row in rows if row.get("item_code")]

	@ERPNextTestSuite.change_settings("Manufacturing Settings", {"material_consumption": 1})
	def test_trace_follows_material_consumed_for_a_work_order(self):
		raw, finished_good = self.make_batch_item("TRMC"), self.make_batch_item("TRMF")
		raw_batch = self.get_batch(
			make_stock_entry(item_code=raw, to_warehouse="Stores - _TC", qty=8, rate=100), 0
		)
		work_order = self.make_work_order(finished_good, [(raw, 2)], qty=4)
		self.make_work_order_entry(work_order, "Material Consumption for Manufacture", 4)
		fg_batches = [
			self.get_fg_batch(self.make_work_order_entry(work_order, "Manufacture", 2)) for _ in range(2)
		]

		for fg_batch in fg_batches:
			rows = self.get_traced_rows(finished_good, fg_batch, "Backward")
			self.assertEqual(
				[(row["batch_no"], row["qty"]) for row in rows if row["indent"] == 1], [(raw_batch, 4)]
			)

		rows = self.get_traced_rows(raw, raw_batch, "Forward")
		self.assertEqual(sorted(row["batch_no"] for row in rows if row["indent"] == 0), sorted(fg_batches))
		# the only consumed batch went into every finished good
		self.assertFalse(any(row["is_estimated"] for row in rows))

	@ERPNextTestSuite.change_settings("Manufacturing Settings", {"material_consumption": 1})
	def test_direct_and_separate_consumption_share_the_finished_output(self):
		raw, fg = self.make_batch_item("TRMXR"), self.make_batch_item("TRMXF")
		batch = self.get_batch(
			make_stock_entry(item_code=raw, to_warehouse="Stores - _TC", qty=2, rate=100), 0
		)
		order = self.make_work_order(fg, [(raw, 1)], qty=2)
		consumption = self.make_work_order_entry(order, "Material Consumption for Manufacture", 1)
		output = self.make_work_order_entry(order, "Manufacture", 2)
		rows = self.get_traced_rows(raw, batch, "Forward")
		self.assertEqual([row["qty"] for row in rows if row["indent"] == 0], [2])
		self.assertCountEqual(
			[row["reference_name"] for row in rows if row["indent"] == 1], [consumption.name, output.name]
		)

	@ERPNextTestSuite.change_settings("Manufacturing Settings", {"material_consumption": 1})
	def test_forward_trace_shows_a_batch_consumed_from_each_warehouse(self):
		raw, fg = self.make_batch_item("TRTWR"), self.make_batch_item("TRTWF")
		batch = self.get_batch(
			make_stock_entry(item_code=raw, to_warehouse="Stores - _TC", qty=5, rate=100), 0
		)
		make_stock_entry(
			item_code=raw, from_warehouse="Stores - _TC", to_warehouse="_Test Warehouse - _TC", qty=2
		)
		order = self.make_work_order(fg, [(raw, 1)], qty=5)
		consumption = frappe.get_doc(
			make_work_order_entry(order.name, "Material Consumption for Manufacture", 5)
		)
		consumption.items[0].qty = 3
		consumption.append("items", {"item_code": raw, "qty": 2, "s_warehouse": "_Test Warehouse - _TC"})
		consumption.insert().submit()
		self.make_work_order_entry(order, "Manufacture", 5)

		rows = self.get_traced_rows(raw, batch, "Forward")
		self.assertCountEqual([row["qty"] for row in rows if row["indent"] == 1], [-3, -2])

	@ERPNextTestSuite.change_settings("Manufacturing Settings", {"material_consumption": 1})
	def test_backward_trace_keeps_the_qty_of_a_material_consumed_in_stages(self):
		first_raw, second_raw = self.make_batch_item("TRSTA"), self.make_batch_item("TRSTB")
		fg = self.make_batch_item("TRSTF")
		for item_code in (first_raw, second_raw):
			make_stock_entry(item_code=item_code, to_warehouse="Stores - _TC", qty=10, rate=100)
		order = self.make_work_order(fg, [(first_raw, 1), (second_raw, 1)], qty=10)

		# the second material misses the first stage, so the last entry covers goods already covered
		for qty, consumed in ((5, {first_raw: 5}), (5, {first_raw: 5, second_raw: 5}), (10, {second_raw: 5})):
			entry = frappe.get_doc(
				make_work_order_entry(order.name, "Material Consumption for Manufacture", qty)
			)
			entry.items = [row for row in entry.items if row.item_code in consumed]
			for row in entry.items:
				row.qty = consumed[row.item_code]
			entry.insert().submit()

		output = self.make_work_order_entry(order, "Manufacture", 10)
		rows = self.get_traced_rows(fg, self.get_fg_batch(output), "Backward")
		self.assertEqual([row["qty"] for row in rows if row["item_code"] == second_raw], [5, 5])

	@ERPNextTestSuite.change_settings(
		"Manufacturing Settings",
		{"material_consumption": 1, "complete_work_order_based_on": "Manufactured Qty + Process Loss Qty"},
	)
	def test_process_loss_is_not_still_to_be_made(self):
		raw, fg = self.make_batch_item("TRPLR"), self.make_batch_item("TRPLF")
		make_stock_entry(item_code=raw, to_warehouse="Stores - _TC", qty=12, rate=100)
		order = self.make_work_order(fg, [(raw, 1)], qty=12)
		lossy = frappe.get_doc(make_work_order_entry(order.name, "Manufacture", 2))
		next(row for row in lossy.items if row.is_finished_item).qty = 1
		lossy.insert().submit()

		# both entries cover the 10 left, each with half of the material
		for qty in (5, 10):
			entry = frappe.get_doc(
				make_work_order_entry(order.name, "Material Consumption for Manufacture", qty)
			)
			entry.items[0].qty = 5
			entry.insert().submit()

		output = self.make_work_order_entry(order, "Manufacture", 10)
		self.assertEqual(
			[qty for _, qty in self.get_backward_materials(fg, self.get_fg_batch(output))], [5, 5]
		)

	@ERPNextTestSuite.change_settings("Manufacturing Settings", {"material_consumption": 1})
	def test_alternative_item_covers_the_material_it_replaces(self):
		raw, alternative, fg = (self.make_batch_item(prefix) for prefix in ("TRALA", "TRALB", "TRALF"))
		for item_code in (raw, alternative):
			make_stock_entry(item_code=item_code, to_warehouse="Stores - _TC", qty=5, rate=100)
		frappe.db.set_value("Item", raw, "allow_alternative_item", 1)
		frappe.get_doc(
			{"doctype": "Item Alternative", "item_code": raw, "alternative_item_code": alternative}
		).insert()
		order = self.make_work_order(fg, [(raw, 1)], qty=10)
		order.db_set("allow_alternative_item", 1)

		for item_code in (raw, alternative):
			entry = frappe.get_doc(
				make_work_order_entry(order.name, "Material Consumption for Manufacture", 5)
			)
			entry.items = entry.items[:1]
			entry.items[0].update({"item_code": item_code, "original_item": raw, "qty": 5})
			entry.insert().submit()

		# half of the goods, so half of each material
		output = self.make_work_order_entry(order, "Manufacture", 5)
		self.assertEqual(
			[qty for _, qty in self.get_backward_materials(fg, self.get_fg_batch(output))], [2.5, 2.5]
		)

		# which half got the alternative is not recorded
		self.make_work_order_entry(order, "Manufacture", 5)
		estimates = self.get_forward_estimates(alternative, self.get_batch(entry, 0))
		self.assertEqual([is_estimated for _, is_estimated in estimates], [True, True])

	@ERPNextTestSuite.change_settings("Manufacturing Settings", {"material_consumption": 1})
	def test_direct_and_separate_consumption_share_each_finished_serial(self):
		raw, fg = self.make_batch_item("TRMSR"), self.make_fg_item()
		batch = self.get_batch(
			make_stock_entry(item_code=raw, to_warehouse="Stores - _TC", qty=2, rate=100), 0
		)
		order = self.make_work_order(fg, [(raw, 1)], qty=2)
		consumption = self.make_work_order_entry(order, "Material Consumption for Manufacture", 1)
		output = self.make_work_order_entry(order, "Manufacture", 2)

		rows = self.get_traced_rows(raw, batch, "Forward")
		self.assertCountEqual(
			[row["serial_no"] for row in rows if row["indent"] == 0],
			[row.value for row in get_fg_values(output.name)],
		)
		self.assertCountEqual(
			[row["reference_name"] for row in rows if row["indent"] == 1],
			[consumption.name, output.name] * 2,
		)

	@ERPNextTestSuite.change_settings("Manufacturing Settings", {"material_consumption": 1})
	def test_later_consumption_is_not_shared_with_earlier_production(self):
		raw, fg = self.make_batch_item("TRLCR"), self.make_batch_item("TLCFG")
		for qty in (2, 1, 1):
			make_stock_entry(item_code=raw, to_warehouse="Stores - _TC", qty=qty, rate=100)
		order = self.make_work_order(fg, [(raw, 1)], qty=4)
		self.make_work_order_entry(order, "Material Consumption for Manufacture", 2)
		self.make_work_order_entry(order, "Manufacture", 2)
		late = self.make_work_order_entry(order, "Material Consumption for Manufacture", 1)
		output = self.make_work_order_entry(order, "Manufacture", 2)

		batch = self.get_batch(late.reload(), 0)
		rows = self.get_traced_rows(fg, self.get_fg_batch(output), "Backward")
		self.assertEqual([row["qty"] for row in rows if row["batch_no"] == batch], [1])

	@ERPNextTestSuite.change_settings("Manufacturing Settings", {"material_consumption": 1})
	def test_consumed_batch_reaches_each_finished_serial(self):
		raw, fg = self.make_batch_item("TLCSR"), self.make_fg_item()
		first = self.get_batch(
			make_stock_entry(item_code=raw, to_warehouse="Stores - _TC", qty=1, rate=100), 0
		)
		make_stock_entry(item_code=raw, to_warehouse="Stores - _TC", qty=1, rate=100)
		order = self.make_work_order(fg, [(raw, 1)], qty=2)
		self.make_work_order_entry(order, "Material Consumption for Manufacture", 2)
		output = self.make_work_order_entry(order, "Manufacture", 2)
		serials = [row.value for row in get_fg_values(output.name)]
		rows = self.get_traced_rows(raw, first, "Forward")
		self.assertCountEqual([row["serial_no"] for row in rows if row["indent"] == 0], serials)
		self.assertEqual(len(serials), 2)
		self.assertTrue(all(row["is_estimated"] for row in rows if row["indent"] == 0))

	@ERPNextTestSuite.change_settings("Manufacturing Settings", {"material_consumption": 1})
	def test_consumption_is_traced_to_the_finished_goods_made_after_it(self):
		raw, finished_good = self.make_batch_item("TRCA"), self.make_batch_item("TRCB")
		yesterday = add_days(today(), -1)
		first, second = (
			self.get_batch(
				make_stock_entry(
					item_code=raw,
					to_warehouse="Stores - _TC",
					qty=1,
					rate=100,
					posting_date=yesterday,
					posting_time=posting_time,
				),
				0,
			)
			for posting_time in ("08:00:00", "08:30:00")
		)
		work_order = self.make_work_order(finished_good, [(raw, 1)], qty=2)
		fg_batches = []
		for purpose, posting_time in (
			("Manufacture", "09:00:00"),
			("Material Consumption for Manufacture", "10:00:00"),
			("Manufacture", "11:00:00"),
		):
			entry = self.make_work_order_entry(
				work_order, purpose, 1, posting_date=yesterday, posting_time=posting_time
			)
			if purpose == "Manufacture":
				fg_batches.append(self.get_fg_batch(entry))

		rows = self.get_traced_rows(raw, second, "Forward")
		self.assertEqual([row["batch_no"] for row in rows if row["indent"] == 0], [fg_batches[1]])
		for fg_batch, raw_batch in zip(fg_batches, (first, second), strict=True):
			rows = self.get_traced_rows(finished_good, fg_batch, "Backward")
			self.assertEqual([row["batch_no"] for row in rows if row["indent"] == 1], [raw_batch])

	def make_consumption_sequence(self, prefix, purposes):
		"""A raw batch of one unit for each consumption entry, and a work order for as many, whose entries of
		the given purposes post an hour apart from 09:00; its consumption entries consume every raw material."""
		raw, finished_good = self.make_batch_item(f"{prefix}R"), self.make_batch_item(f"{prefix}F")
		yesterday = add_days(today(), -1)
		qty = purposes.count("Material Consumption for Manufacture")
		raw_batches = [
			self.get_batch(
				make_stock_entry(
					item_code=raw,
					to_warehouse="Stores - _TC",
					qty=1,
					rate=100,
					posting_date=yesterday,
					posting_time=posting_time,
				),
				0,
			)
			for posting_time in (f"08:{minute:02d}:00" for minute in range(0, qty * 10, 10))
		]
		work_order = self.make_work_order(finished_good, [(raw, 1)], qty=qty)
		fg_batches = []
		for hour, purpose in enumerate(purposes, start=9):
			entry = frappe.get_doc(make_work_order_entry(work_order.name, purpose, 1))
			entry.update(dict(posting_date=yesterday, posting_time=f"{hour}:00:00", set_posting_time=1))
			if purpose == "Manufacture":
				entry.items = [row for row in entry.items if row.t_warehouse]
			entry.insert().submit()
			if purpose == "Manufacture":
				fg_batches.append(self.get_fg_batch(entry))

		return finished_good, raw_batches, fg_batches

	def get_backward_materials(self, finished_good, fg_batch):
		rows = self.get_traced_rows(finished_good, fg_batch, "Backward")
		return [(row["batch_no"], row["qty"]) for row in rows if row["indent"] == 1]

	@ERPNextTestSuite.change_settings("Manufacturing Settings", {"material_consumption": 1})
	def test_consumptions_before_the_same_manufacture_share_the_goods_still_to_be_made(self):
		finished_good, (first, second), fg_batches = self.make_consumption_sequence(
			"TRCS",
			("Material Consumption for Manufacture", "Material Consumption for Manufacture", "Manufacture"),
		)

		self.assertCountEqual(
			self.get_backward_materials(finished_good, fg_batches[0]), [(first, 0.5), (second, 0.5)]
		)

	@ERPNextTestSuite.change_settings("Manufacturing Settings", {"material_consumption": 1})
	def test_material_shared_with_goods_still_to_be_made_is_estimated(self):
		consumption, manufacture = "Material Consumption for Manufacture", "Manufacture"
		for purposes, is_estimated in (
			((consumption, consumption, manufacture), True),
			((consumption, manufacture), False),
		):
			finished_good, _, fg_batches = self.make_consumption_sequence("TRLO", purposes)
			rows = self.get_traced_rows(finished_good, fg_batches[0], "Backward")
			self.assertEqual(
				{bool(row["is_estimated"]) for row in rows if row["indent"] == 1}, {is_estimated}
			)

	@ERPNextTestSuite.change_settings("Stock Settings", {"auto_map_raw_materials_to_finished_goods": 0})
	def test_only_materials_shared_with_goods_outside_the_trace_are_estimated(self):
		raw = self.make_batch_item("TRGR")
		untracked = make_item(properties={"is_stock_item": 1}).name
		finished_good = make_item(
			properties={
				"is_stock_item": 1,
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "TRGF-.#####",
				"has_serial_no": 1,
				"serial_no_series": "TRGS-.#####",
			}
		).name
		self.receive(raw, 6)

		for other_goods, batch_is_estimated in (([], False), ([(untracked, 1, None)], True)):
			repack = self.make_repack([(raw, 3, None)], [(finished_good, 2, None), *other_goods])
			repack.reload()
			unit = frappe.get_all(
				"Serial and Batch Entry",
				{"parent": repack.items[1].serial_and_batch_bundle},
				["serial_no", "batch_no"],
			)[0]
			for filters, is_estimated in (
				({"batches": [unit.batch_no]}, batch_is_estimated),
				({"serial_nos": [unit.serial_no]}, True),
			):
				rows = self.run_report(traceability_direction="Backward", **filters)
				self.assertEqual(
					[bool(row["is_estimated"]) for row in rows if row.get("indent") == 1], [is_estimated]
				)

	@ERPNextTestSuite.change_settings("Manufacturing Settings", {"material_consumption": 1})
	def test_consumption_run_is_shared_alike_by_the_finished_goods_made_after_it(self):
		consumption = "Material Consumption for Manufacture"
		finished_good, (first, second, third), fg_batches = self.make_consumption_sequence(
			"TRCR", (consumption, consumption, "Manufacture", consumption, "Manufacture")
		)

		# the later run's consumption does not change the earlier run's shares
		for fg_batch, later in zip(fg_batches, ([], [(third, 1)]), strict=True):
			self.assertCountEqual(
				self.get_backward_materials(finished_good, fg_batch), [(first, 0.5), (second, 0.5), *later]
			)

	@ERPNextTestSuite.change_settings("Manufacturing Settings", {"material_consumption": 1})
	def test_backward_trace_of_a_batch_named_like_a_consumed_serial_no(self):
		raw, finished_good = self.make_rm_item(), self.make_batch_item("TRSM")
		receipt = make_stock_entry(item_code=raw, to_warehouse="Stores - _TC", qty=1, rate=100)
		serial_no = frappe.db.get_value(
			"Serial and Batch Entry", {"parent": receipt.items[0].serial_and_batch_bundle}, "serial_no"
		)
		work_order = self.make_work_order(finished_good, [(raw, 1)], qty=1)
		self.make_work_order_entry(work_order, "Material Consumption for Manufacture", 1)
		fg_batch = self.get_fg_batch(self.make_work_order_entry(work_order, "Manufacture", 1))
		frappe.rename_doc("Batch", fg_batch, serial_no, force=True)

		rows = self.get_traced_rows(finished_good, serial_no, "Backward")
		self.assertEqual(
			[(row["serial_no"], row["reference_name"]) for row in rows if row["indent"] == 1],
			[(serial_no, receipt.name)],
		)

	def test_backward_trace_of_a_batch_reaches_the_entry_that_made_a_moved_serial_no(self):
		raw, subassembly = make_item(properties={"is_stock_item": 1}).name, self.make_rm_item()
		finished_good = self.make_batch_item("TRSU")
		make_stock_entry(item_code=raw, to_warehouse="Stores - _TC", qty=1, rate=100)
		work_order = self.make_work_order(subassembly, [(raw, 1)], qty=1)
		manufacture = self.make_work_order_entry(work_order, "Manufacture", 1)
		make_stock_entry(
			item_code=subassembly,
			from_warehouse=manufacture.items[-1].t_warehouse,
			to_warehouse="Stores - _TC",
			qty=1,
		)
		work_order = self.make_work_order(finished_good, [(subassembly, 1)], qty=1)
		fg_batch = self.get_fg_batch(self.make_work_order_entry(work_order, "Manufacture", 1))

		rows = self.get_traced_rows(finished_good, fg_batch, "Backward")
		self.assertEqual([row["reference_name"] for row in rows if row["indent"] == 1], [manufacture.name])

	def test_backward_trace_counts_consumption_of_every_skipped_operation(self):
		raw, paint, finished_good = (self.make_batch_item(prefix) for prefix in ("TRSA", "TRSB", "TRSC"))
		raw_batch = self.get_batch(
			make_stock_entry(item_code=raw, to_warehouse="Stores - _TC", qty=10, rate=100), 0
		)
		make_stock_entry(item_code=paint, to_warehouse="Stores - _TC", qty=5, rate=100)
		operations = [
			{
				"operation": f"_Test Traceability Operation {idx}",
				"workstation": "_Test Workstation Without Costs",
			}
			for idx in range(3)
		]
		work_order = self.make_work_order(finished_good, [(raw, 1), (raw, 1), (paint, 1)], 5, operations)
		manufacture = self.complete_job_cards(work_order)[-1]

		rows = self.get_traced_rows(finished_good, self.get_fg_batch(manufacture), "Backward")
		self.assertEqual(
			sorted((row["batch_no"], row["qty"]) for row in rows if row["item_code"] == raw),
			[(raw_batch, 5), (raw_batch, 5)],
		)

	def make_subcontracted_batch_item(self, prefix, raw_item, scrap_item=None):
		item = make_item(
			properties={
				"is_stock_item": 1,
				"is_sub_contracted_item": 1,
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": f"{prefix}-.#####",
			}
		).name
		bom = make_bom(item=item, raw_materials=[raw_item], do_not_save=True)
		if scrap_item:
			bom.append(
				"secondary_items",
				{
					"item_code": scrap_item,
					"secondary_item_type": "Scrap",
					"qty": 1,
					"stock_qty": 1,
					"valuation_type": "Valuation Rate",
				},
			)
		bom.insert()
		bom.submit()
		return item

	def make_receipt(self, item, raw_item, raw_batch=None, quantities=(10,), raw_batches=None):
		"""Draft receipt of item, a row per qty, made from raw_batch, from raw_batches ({batch: qty})
		or from a newly received raw material."""
		sco = get_subcontracting_order(
			include_exploded_items=0,
			service_items=[
				{
					"warehouse": "_Test Warehouse - _TC",
					"item_code": "Subcontracted Service Item 1",
					"qty": qty,
					"rate": 50,
					"fg_item": item,
					"fg_item_qty": qty,
				}
				for qty in quantities
			],
		)
		rm_items = get_rm_items(sco.supplied_items)
		if raw_batch:
			raw_batches = {raw_batch: sum(quantities)}

		if raw_batches:
			for row in rm_items:
				row["warehouse"] = "_Test Warehouse - _TC"
			itemwise_details = {raw_item: frappe._dict(serial_no=[], batch_no=raw_batches)}
		else:
			itemwise_details = make_stock_in_entry(rm_items=rm_items)

		make_stock_transfer_entry(sco_no=sco.name, rm_items=rm_items, itemwise_details=itemwise_details)
		return make_subcontracting_receipt(sco.name)

	def receive_in_batches(self, receipt, prefix, quantities):
		"""Receive the receipt's finished good in new batches of the given quantities."""
		row = receipt.items[0]
		batches = [
			frappe.get_doc({"doctype": "Batch", "item": row.item_code, "batch_id": f"{prefix}-{idx}"})
			.insert()
			.name
			for idx in range(len(quantities))
		]
		row.serial_and_batch_bundle = make_serial_batch_bundle(
			frappe._dict(
				{
					"item_code": row.item_code,
					"warehouse": row.warehouse,
					"qty": sum(quantities),
					"batches": frappe._dict(zip(batches, quantities, strict=True)),
					"voucher_type": "Subcontracting Receipt",
					"type_of_transaction": "Inward",
					"do_not_submit": True,
				}
			)
		).name
		return batches

	def pick_supplied_batch(self, receipt):
		"""Pick the supplied batch in a bundle, so the draft receipt can be mapped."""
		row = receipt.supplied_items[0]
		row.use_serial_batch_fields = 0
		row.serial_and_batch_bundle = make_serial_batch_bundle(
			frappe._dict(
				{
					"item_code": row.rm_item_code,
					"warehouse": receipt.supplier_warehouse,
					"qty": -row.consumed_qty,
					"batches": frappe._dict({row.batch_no: row.consumed_qty}),
					"voucher_type": "Subcontracting Receipt",
					"type_of_transaction": "Outward",
					"do_not_submit": True,
				}
			)
		).name

	def submit_receipt(self, receipt):
		receipt.submit()
		receipt.reload()
		return (
			get_batch_from_bundle(receipt.supplied_items[0].serial_and_batch_bundle),
			get_batch_from_bundle(receipt.items[0].serial_and_batch_bundle),
		)

	@ERPNextTestSuite.change_settings("Buying Settings", TRANSFERRED_BACKFLUSH)
	def test_trace_through_a_chain_of_subcontracting_receipts(self):
		raw = self.make_batch_item("TRCR")
		middle = self.make_subcontracted_batch_item("TRCM", raw)
		finished_good = self.make_subcontracted_batch_item("TRCF", middle)
		raw_batch, middle_batch = self.submit_receipt(self.make_receipt(middle, raw))
		second = self.make_receipt(finished_good, middle, raw_batch=middle_batch)
		_middle_batch, fg_batch = self.submit_receipt(second)

		rows = self.get_traced_rows(finished_good, fg_batch, "Backward")
		self.assertEqual(
			[(row["batch_no"], row["indent"], row["qty"]) for row in rows],
			[(fg_batch, 0, 10), (middle_batch, 1, 10), (raw_batch, 2, 10)],
		)

		rows = self.get_traced_rows(raw, raw_batch, "Forward")
		self.assertIn((fg_batch, second.name), [(row["batch_no"], row["reference_name"]) for row in rows])

	def test_trace_skips_a_receipt_of_a_company_the_user_cannot_see(self):
		from frappe.core.doctype.user_permission.test_user_permission import create_user
		from frappe.permissions import add_user_permission

		raw = self.make_batch_item("TRKR")
		middle = self.make_subcontracted_batch_item("TRKM", raw)
		receipt = self.make_receipt(middle, raw)
		raw_batch, middle_batch = self.submit_receipt(receipt)
		user = create_user("traceability_receipt_company_user@example.com", "Stock User")
		add_user_permission("Company", "_Test Company 1", user.name, applicable_for="Subcontracting Receipt")

		with self.set_user(user.name):
			backward = self.get_traced_rows(middle, middle_batch, "Backward")
			forward = self.get_traced_rows(raw, raw_batch, "Forward")

		self.assertNotIn(raw_batch, [row["batch_no"] for row in backward])
		self.assertNotIn(receipt.name, [row["reference_name"] for row in forward])

	def test_backward_trace_skips_a_later_receipt_of_a_company_the_user_cannot_see(self):
		from frappe.core.doctype.user_permission.test_user_permission import create_user
		from frappe.permissions import add_user_permission

		raw = self.make_batch_item("TRHR")
		finished_good = self.make_subcontracted_batch_item("TRHF", raw)
		first = self.make_receipt(finished_good, raw)
		_raw_batch, fg_batch = self.submit_receipt(first)
		second = self.make_receipt(finished_good, raw)
		second.items[0].update({"use_serial_batch_fields": 1, "batch_no": fg_batch})
		second.submit()
		second.db_set("company", "_Test Company 1")
		user = create_user("traceability_later_receipt_user@example.com", "Stock User")
		add_user_permission("Company", "_Test Company", user.name, applicable_for="Subcontracting Receipt")

		with self.set_user(user.name):
			rows = self.get_traced_rows(finished_good, fg_batch, "Backward")

		self.assertEqual([row["reference_name"] for row in rows if row["indent"] == 0], [first.name])

	@ERPNextTestSuite.change_settings("Buying Settings", TRANSFERRED_BACKFLUSH)
	def test_backward_trace_shares_a_receipt_row_between_its_batches(self):
		raw = self.make_batch_item("TRPR")
		finished_good = self.make_subcontracted_batch_item("TRPF", raw)
		receipt = self.make_receipt(finished_good, raw)
		batches = self.receive_in_batches(receipt, "TRP", (6, 4))
		raw_batch, _fg_batch = self.submit_receipt(receipt)

		rows = self.get_traced_rows(finished_good, batches[1], "Backward")
		self.assertEqual(
			[(row["batch_no"], row["qty"]) for row in rows if row["indent"] == 1], [(raw_batch, 4)]
		)

	@ERPNextTestSuite.change_settings("Buying Settings", TRANSFERRED_BACKFLUSH)
	def test_forward_trace_reaches_secondary_items_of_the_receipt_row(self):
		raw = self.make_batch_item("TRSR")
		scrap = make_item(properties={"is_stock_item": 1}).name
		finished_good = self.make_subcontracted_batch_item("TRSF", raw, scrap_item=scrap)
		receipt = self.make_receipt(finished_good, raw)
		receipt.save()
		receipt.get_secondary_items()
		raw_batch, _fg_batch = self.submit_receipt(receipt)

		rows = self.get_traced_rows(raw, raw_batch, "Forward")
		self.assertEqual(
			sorted(row["item_code"] for row in rows if row["indent"] == 0), sorted([finished_good, scrap])
		)

	@ERPNextTestSuite.change_settings("Buying Settings", TRANSFERRED_BACKFLUSH)
	def test_backward_trace_from_a_scrap_item_received_before_v16(self):
		raw, scrap = self.make_batch_item("TROLDR"), self.make_batch_item("TROLDS")
		finished_good = self.make_subcontracted_batch_item("TROLDF", raw, scrap_item=scrap)
		receipt = self.make_receipt(finished_good, raw)
		receipt.save()
		receipt.get_secondary_items()
		raw_batch, _fg_batch = self.submit_receipt(receipt)
		scrap_row = next(row for row in receipt.items if row.item_code == scrap)
		# migration sets only the valuation type
		scrap_row.db_set("secondary_item_type", None)

		rows = self.get_traced_rows(
			scrap, get_batch_from_bundle(scrap_row.serial_and_batch_bundle), "Backward"
		)
		self.assertIn(raw_batch, [row["batch_no"] for row in rows if row["indent"] == 1])

	@ERPNextTestSuite.change_settings("Buying Settings", TRANSFERRED_BACKFLUSH)
	def test_forward_trace_ends_at_a_subcontracting_return(self):
		raw = self.make_batch_item("TRRR")
		finished_good = self.make_subcontracted_batch_item("TRRF", raw)
		receipt = self.make_receipt(finished_good, raw)
		_raw_batch, fg_batch = self.submit_receipt(receipt)
		receipt_return = make_return_subcontracting_receipt(scr_name=receipt.name, qty=-4)

		rows = self.get_traced_rows(finished_good, fg_batch, "Forward")
		self.assertEqual([(row["reference_name"], row["indent"]) for row in rows], [(receipt_return.name, 0)])

	@ERPNextTestSuite.change_settings("Buying Settings", TRANSFERRED_BACKFLUSH)
	def test_forward_trace_skips_a_delivery_made_before_the_receipt(self):
		raw = self.make_batch_item("TRER")
		finished_good = self.make_subcontracted_batch_item("TREF", raw)
		_first_raw_batch, fg_batch = self.submit_receipt(self.make_receipt(finished_good, raw))
		self.deliver_batch(finished_good, fg_batch)
		second = self.make_receipt(finished_good, raw)
		second.items[0].update({"use_serial_batch_fields": 1, "batch_no": fg_batch})
		raw_batch, _fg_batch = self.submit_receipt(second)
		later = self.deliver_batch(finished_good, fg_batch)

		rows = self.get_traced_rows(raw, raw_batch, "Forward")
		self.assertEqual(
			[row["reference_name"] for row in rows if row["reference_doctype"] == "Delivery Note"], [later]
		)

	def test_forward_trace_skips_a_delivery_made_before_the_repack(self):
		raw, finished_good = self.make_batch_item("TRQR"), self.make_batch_item("TRQF")
		raw_batches = [
			self.get_batch(make_stock_entry(item_code=raw, to_warehouse="Stores - _TC", qty=5, rate=100), 0)
			for _idx in range(2)
		]
		first = self.make_batch_repack((raw, raw_batches[0], 5), (finished_good, None, 5), 5)
		fg_batch = self.get_batch(first, 1)
		self.deliver_batch(finished_good, fg_batch, "Finished Goods - _TC")
		self.make_batch_repack((raw, raw_batches[1], 5), (finished_good, fg_batch, 5), 5)
		later = self.deliver_batch(finished_good, fg_batch, "Finished Goods - _TC")

		rows = self.get_traced_rows(raw, raw_batches[1], "Forward")
		self.assertEqual(
			[row["reference_name"] for row in rows if row["reference_doctype"] == "Delivery Note"], [later]
		)

	@ERPNextTestSuite.change_settings("Buying Settings", TRANSFERRED_BACKFLUSH)
	def test_backward_trace_skips_a_receipt_made_after_the_batch_was_consumed(self):
		raw = self.make_batch_item("TRWR")
		middle = self.make_subcontracted_batch_item("TRWM", raw)
		finished_good = self.make_batch_item("TRWF")
		first = self.make_receipt(middle, raw)
		_raw_batch, middle_batch = self.submit_receipt(first)
		consumer = self.make_batch_repack(
			(middle, middle_batch, 4), (finished_good, None, 4), 4, source="_Test Warehouse - _TC"
		)
		second = self.make_receipt(middle, raw)
		second.items[0].update({"use_serial_batch_fields": 1, "batch_no": middle_batch})
		second.submit()

		rows = self.get_traced_rows(finished_good, self.get_batch(consumer, 1), "Backward")
		self.assertEqual(
			[(row["reference_name"], row["qty"]) for row in rows if row["item_code"] == middle],
			[(first.name, 4)],
		)

	def deliver_batch(self, item, batch, warehouse="_Test Warehouse - _TC"):
		return create_delivery_note(
			item_code=item,
			qty=2,
			warehouse=warehouse,
			batch_no=batch,
			use_serial_batch_fields=1,
		).name

	@ERPNextTestSuite.change_settings("Buying Settings", TRANSFERRED_BACKFLUSH)
	def test_trace_counts_the_rejected_part_of_a_batch(self):
		raw = self.make_batch_item("TRJR")
		finished_good = self.make_subcontracted_batch_item("TRJF", raw)
		receipt = self.make_receipt(finished_good, raw)
		row = receipt.items[0]
		row.qty, row.rejected_qty, row.rejected_warehouse = 8, 2, "_Test Rejected Warehouse - _TC"
		fg_batch = frappe.get_doc({"doctype": "Batch", "item": finished_good, "batch_id": "TRJ-1"}).insert()
		for field, warehouse, qty in (
			("serial_and_batch_bundle", row.warehouse, 8),
			("rejected_serial_and_batch_bundle", row.rejected_warehouse, 2),
		):
			bundle = make_serial_batch_bundle(
				frappe._dict(
					{
						"item_code": finished_good,
						"warehouse": warehouse,
						"qty": qty,
						"batches": frappe._dict({fg_batch.name: qty}),
						"voucher_type": "Subcontracting Receipt",
						"type_of_transaction": "Inward",
						"do_not_submit": True,
					}
				)
			)
			row.set(field, bundle.name)
		raw_batch, _fg_batch = self.submit_receipt(receipt)

		rows = self.get_traced_rows(finished_good, fg_batch.name, "Backward")
		self.assertEqual(
			[(row["batch_no"], row["qty"]) for row in rows if row["indent"] == 1], [(raw_batch, 10)]
		)

		rows = self.get_traced_rows(raw, raw_batch, "Forward")
		# one row for the batch, which is in the accepted and the rejected warehouse
		self.assertEqual(
			[(row["batch_no"], row.get("warehouse"), row["qty"]) for row in rows if row["indent"] == 0],
			[(fg_batch.name, None, 10)],
		)

	@ERPNextTestSuite.change_settings("Buying Settings", {**TRANSFERRED_BACKFLUSH, "allow_multiple_items": 1})
	def test_forward_trace_adds_up_receipt_rows_that_made_a_batch(self):
		raw = self.make_batch_item("TRLR")
		raw_batch = self.get_batch(
			make_stock_entry(item_code=raw, to_warehouse="_Test Warehouse - _TC", qty=10, rate=100), 0
		)
		finished_good = self.make_subcontracted_batch_item("TRLF", raw)
		receipt = self.make_receipt(finished_good, raw, raw_batch=raw_batch, quantities=(6, 4))
		fg_batch = frappe.get_doc({"doctype": "Batch", "item": finished_good, "batch_id": "TRL-1"}).insert()
		for row in receipt.items:
			row.serial_and_batch_bundle = make_serial_batch_bundle(
				frappe._dict(
					{
						"item_code": finished_good,
						"warehouse": row.warehouse,
						"qty": row.qty,
						"batches": frappe._dict({fg_batch.name: row.qty}),
						"voucher_type": "Subcontracting Receipt",
						"type_of_transaction": "Inward",
						"do_not_submit": True,
					}
				)
			).name
		receipt.submit()

		rows = self.get_traced_rows(raw, raw_batch, "Forward")
		self.assertEqual(
			[(row["batch_no"], row["qty"]) for row in rows], [(fg_batch.name, 10), (raw_batch, -10)]
		)

	@ERPNextTestSuite.change_settings("Buying Settings", TRANSFERRED_BACKFLUSH)
	def test_forward_trace_counts_the_rejected_qty_of_an_untracked_finished_good(self):
		raw = self.make_batch_item("TRUR")
		finished_good = make_item(properties={"is_stock_item": 1, "is_sub_contracted_item": 1}).name
		make_bom(item=finished_good, raw_materials=[raw])
		receipt = self.make_receipt(finished_good, raw)
		row = receipt.items[0]
		row.qty, row.rejected_qty, row.rejected_warehouse = 8, 2, "_Test Rejected Warehouse - _TC"
		receipt.submit()
		raw_batch = get_batch_from_bundle(receipt.supplied_items[0].serial_and_batch_bundle)

		rows = self.get_traced_rows(raw, raw_batch, "Forward")
		self.assertEqual(
			[(row["qty"], row["warehouse"]) for row in rows if row["item_code"] == finished_good],
			[(10, None)],
		)

	def test_backward_trace_skips_a_source_entry_of_another_company(self):
		from frappe.core.doctype.user_permission.test_user_permission import create_user
		from frappe.permissions import add_user_permission

		raw, finished_good = self.make_batch_item("TROR"), self.make_batch_item("TROF")
		other = make_stock_entry(
			item_code=raw, company="_Test Company 1", to_warehouse="Stores - _TC1", qty=1, basic_rate=100
		)
		raw_batch = self.get_batch(other, 0)
		receipt = make_stock_entry(
			item_code=raw,
			to_warehouse="Stores - _TC",
			qty=4,
			basic_rate=100,
			batch_no=raw_batch,
			use_serial_batch_fields=1,
		)
		repack = self.make_batch_repack((raw, raw_batch, 4), (finished_good, None, 2), 2)
		user = create_user("traceability_company_user@example.com", "Stock User")
		add_user_permission("Company", "_Test Company", user.name)

		with self.set_user(user.name):
			rows = self.get_traced_rows(finished_good, self.get_batch(repack, 1), "Backward")

		references = {row.get("reference_name") for row in rows}
		self.assertIn(receipt.name, references)
		self.assertNotIn(other.name, references)

	@ERPNextTestSuite.change_settings("Stock Settings", {"auto_map_raw_materials_to_finished_goods": 1})
	def test_qty_shared_by_finished_goods_is_estimated(self):
		rm_item, batch_rm_item, fg_item = (
			self.make_rm_item(),
			self.make_rm_item(batch=True),
			self.make_fg_item(),
		)
		self.receive(rm_item)
		self.receive(batch_rm_item)
		repack = self.make_repack([(rm_item, 3, None), (batch_rm_item, 3, None)], [(fg_item, 3, None)])

		rows = self.run_report(
			item_code=fg_item,
			serial_nos=[get_fg_values(repack.name)[0].value],
			traceability_direction="Backward",
		)

		# the serial raw material is mapped to its finished good, the batch is shared by all three
		self.assertEqual(
			sorted((row["item_code"], bool(row["is_estimated"])) for row in rows if row.get("indent") == 1),
			sorted([(rm_item, False), (batch_rm_item, True)]),
		)

	def get_material_shares(self, **filters):
		rows = self.run_report(traceability_direction="Backward", **filters)
		return [(row["indent"], row["qty"], bool(row["is_estimated"])) for row in rows if row.get("indent")]

	@ERPNextTestSuite.change_settings("Stock Settings", {"auto_map_raw_materials_to_finished_goods": 0})
	def test_backward_trace_shares_unmapped_serial_nos_between_finished_goods(self):
		raw, fg = self.make_rm_item(), self.make_fg_item()
		self.receive(raw, qty=2)
		output = self.make_work_order_entry(self.make_work_order(fg, [(raw, 1)], qty=2), "Manufacture", 2)

		self.assertEqual(
			self.get_material_shares(item_code=fg, serial_nos=[get_fg_values(output.name)[0].value]),
			[(1, 0.5, True), (1, 0.5, True)],
		)

	@ERPNextTestSuite.change_settings("Stock Settings", {"auto_map_raw_materials_to_finished_goods": 0})
	def test_backward_trace_shares_the_serial_nos_of_a_partly_used_batch(self):
		raw, middle, fg = self.make_rm_item(), self.make_batch_item("TRSP"), self.make_batch_item("TRSF")
		self.receive(raw, qty=2)
		output = self.make_work_order_entry(self.make_work_order(middle, [(raw, 1)], qty=2), "Manufacture", 2)
		middle_batch = self.get_fg_batch(output)
		repack = self.make_batch_repack(
			(middle, middle_batch, 1), (fg, None, 1), 1, source=output.items[-1].t_warehouse
		)

		self.assertEqual(
			self.get_material_shares(item_code=middle, batches=[middle_batch]), [(1, 1, False), (1, 1, False)]
		)
		self.assertEqual(
			self.get_material_shares(item_code=fg, batches=[self.get_batch(repack, 1)]),
			[(1, 1, False), (2, 0.5, True), (2, 0.5, True)],
		)

	@ERPNextTestSuite.change_settings("Stock Settings", {"auto_map_raw_materials_to_finished_goods": 0})
	def test_backward_trace_of_a_batch_of_serialized_finished_goods_shares_serial_nos(self):
		raw = self.make_rm_item()
		fg = make_item(
			properties={
				"is_stock_item": 1,
				"has_serial_no": 1,
				"serial_no_series": "TRSN-.#####",
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "TRSNB-.#####",
			}
		).name
		self.receive(raw, qty=2)
		order = self.make_work_order(fg, [(raw, 1)], qty=2)
		entry = frappe.get_doc(make_work_order_entry(order.name, "Manufacture", 2))
		row = entry.items[-1]
		row.qty = 1
		entry.append("items", frappe.copy_doc(row).as_dict())
		entry.insert().submit()

		self.assertEqual(
			self.get_material_shares(batches=[self.get_batch(entry.reload(), -1)]),
			[(1, 0.5, True), (1, 0.5, True)],
		)

	@ERPNextTestSuite.change_settings("Stock Settings", {"auto_map_raw_materials_to_finished_goods": 0})
	def test_backward_trace_shares_the_materials_of_a_repack_without_a_bom(self):
		serial_item, batch_item = self.make_rm_item(), self.make_batch_item("TRRB")
		finished_goods = [(self.make_batch_item("TRRF"), 1, None), (self.make_batch_item("TRRG"), 3, None)]
		self.receive(serial_item, qty=1)
		self.receive(batch_item, qty=4)
		repack = self.make_repack([(serial_item, 1, None), (batch_item, 4, None)], finished_goods).reload()

		for (item_code, qty, _), row in zip(finished_goods, repack.items[2:], strict=True):
			batch = get_batch_from_bundle(row.serial_and_batch_bundle)
			self.assertCountEqual(
				self.get_material_shares(item_code=item_code, batches=[batch]),
				[(1, qty / 4, True), (1, qty, True)],
			)

	@ERPNextTestSuite.change_settings("Stock Settings", {"auto_map_raw_materials_to_finished_goods": 0})
	def test_backward_trace_counts_only_the_qty_a_repack_brought_into_its_own_batch(self):
		item = self.make_batch_item("TRRS")
		batch = self.get_batch(
			make_stock_entry(item_code=item, to_warehouse="Finished Goods - _TC", qty=10, rate=100), 0
		)
		self.make_batch_repack((item, batch, 10), (item, batch, 2), 2, source="Finished Goods - _TC")

		rows = self.get_traced_rows(item, batch, "Backward")
		self.assertEqual([(row["indent"], row["qty"]) for row in rows], [(0, 2), (1, 10)])

	def make_entry_with_scrap(self, work_order, scrap_item, batch_no=None, scrap_qty=1, finished_qty=2):
		entry = frappe.get_doc(make_work_order_entry(work_order.name, "Manufacture", 2))
		entry.append(
			"items",
			{
				"item_code": scrap_item,
				"t_warehouse": "Stores - _TC",
				"qty": scrap_qty,
				"uom": "Nos",
				"stock_uom": "Nos",
				"conversion_factor": 1,
				"secondary_item_type": "Scrap",
			},
		)
		entry.items[-2].qty = finished_qty
		if batch_no:
			for row in [row for row in entry.items if row.t_warehouse and row.item_code == scrap_item]:
				row.update(
					{"use_serial_batch_fields": 1, "batch_no": batch_no, "t_warehouse": "Stores - _TC"}
				)
		entry.insert().submit()
		return self.get_batch(entry.reload(), -1)

	@ERPNextTestSuite.change_settings("Stock Settings", {"auto_map_raw_materials_to_finished_goods": 0})
	def test_backward_trace_of_a_secondary_item_shows_whole_serial_nos(self):
		raw, fg = self.make_rm_item(), self.make_batch_item("TRSG")
		# a scrapped finished good comes in with a batch of its own
		for scrap_item in (self.make_batch_item("TRSB"), fg):
			self.receive(raw, qty=2)
			batch = self.make_entry_with_scrap(self.make_work_order(fg, [(raw, 1)], qty=2), scrap_item)
			self.assertEqual(
				self.get_material_shares(item_code=scrap_item, batches=[batch]),
				[(1, 1, False), (1, 1, False)],
			)

	@ERPNextTestSuite.change_settings("Stock Settings", {"auto_map_raw_materials_to_finished_goods": 1})
	def test_backward_trace_of_a_secondary_item_shows_materials_mapped_to_the_finished_good(self):
		raw, fg, scrap = self.make_rm_item(), self.make_batch_item("TRSR"), self.make_batch_item("TRSS")
		self.receive(raw, qty=2)
		batch = self.make_entry_with_scrap(self.make_work_order(fg, [(raw, 1)], qty=2), scrap)
		self.assertEqual(
			self.get_material_shares(item_code=scrap, batches=[batch]), [(1, 1, False), (1, 1, False)]
		)

	@ERPNextTestSuite.change_settings("Stock Settings", {"auto_map_raw_materials_to_finished_goods": 1})
	def test_backward_trace_of_a_batch_with_its_scrap_shows_one_unit_of_each_mapped_serial_no(self):
		raw, fg = self.make_rm_item(), self.make_batch_item("TRSM")
		self.receive(raw, qty=2)
		batch = frappe.get_doc({"doctype": "Batch", "item": fg, "batch_id": "TRSM-SCRAP"}).insert().name
		self.make_entry_with_scrap(self.make_work_order(fg, [(raw, 1)], qty=2), fg, batch)
		self.assertEqual(
			self.get_material_shares(item_code=fg, batches=[batch]), [(1, 1, False), (1, 1, False)]
		)

	def test_backward_trace_shares_a_batch_with_its_scrap_by_all_its_units(self):
		raw, middle, fg = (self.make_batch_item(prefix) for prefix in ("TRXR", "TRXM", "TRXF"))
		self.receive(raw, qty=6)
		batch = frappe.get_doc({"doctype": "Batch", "item": middle, "batch_id": "TRXM-SCRAP"}).insert().name
		self.make_entry_with_scrap(self.make_work_order(middle, [(raw, 3)], qty=2), middle, batch)
		self.assertEqual(self.get_material_shares(item_code=middle, batches=[batch]), [(1, 6, False)])

		# one of the 3 units, 2 finished and 1 scrap
		repack = self.make_batch_repack((middle, batch, 1), (fg, None, 1), 1)
		self.assertEqual(
			self.get_material_shares(item_code=fg, batches=[self.get_batch(repack, 1)]),
			[(1, 1, False), (2, 2, False)],
		)

	@ERPNextTestSuite.change_settings("Stock Settings", {"auto_map_raw_materials_to_finished_goods": 1})
	def test_backward_trace_of_a_batch_with_the_scrap_of_its_process_loss_shows_all_materials(self):
		raw, middle, fg = (self.make_batch_item(prefix) for prefix in ("TRPR", "TRPM", "TRPF"))
		self.receive(raw, qty=6)
		batch = frappe.get_doc({"doctype": "Batch", "item": middle, "batch_id": "TRPM-SCRAP"}).insert().name
		work_order = self.make_work_order(middle, [(raw, 3)], qty=2)
		self.make_entry_with_scrap(work_order, middle, batch, finished_qty=1)
		self.assertEqual(self.get_material_shares(item_code=middle, batches=[batch]), [(1, 6, False)])

		# one of the 2 units, 1 finished and 1 scrap
		repack = self.make_batch_repack((middle, batch, 1), (fg, None, 1), 1)
		self.assertEqual(
			self.get_material_shares(item_code=fg, batches=[self.get_batch(repack, 1)]),
			[(1, 1, False), (2, 3, False)],
		)

	@ERPNextTestSuite.change_settings("Manufacturing Settings", {"material_consumption": 1})
	def test_backward_trace_of_a_scrapped_finished_good_shows_whole_consumed_serial_nos(self):
		raw, fg = self.make_rm_item(), self.make_batch_item("TRSH")
		self.receive(raw, qty=2)
		order = self.make_work_order(fg, [(raw, 1)], qty=2)
		self.make_work_order_entry(order, "Material Consumption for Manufacture", 2)
		batch = self.make_entry_with_scrap(order, fg)
		self.assertEqual(
			self.get_material_shares(item_code=fg, batches=[batch]), [(1, 1, False), (1, 1, False)]
		)

	@ERPNextTestSuite.change_settings("Manufacturing Settings", {"material_consumption": 1})
	def test_backward_trace_of_a_by_product_shows_separately_consumed_serial_nos(self):
		raw, fg, by_product = self.make_rm_item(), self.make_batch_item("TRBC"), self.make_batch_item("TRBY")
		self.receive(raw, qty=2)
		order = self.make_work_order(fg, [(raw, 1)], qty=2)
		self.make_work_order_entry(order, "Material Consumption for Manufacture", 2)
		batch = self.make_entry_with_scrap(order, by_product)
		self.assertEqual(
			self.get_material_shares(item_code=by_product, batches=[batch]), [(1, 1, False), (1, 1, False)]
		)

	def test_backward_trace_of_a_secondary_item_shares_a_raw_batch_by_its_own_qty(self):
		raw, fg, scrap = (self.make_batch_item(prefix) for prefix in ("TRWR", "TRWF", "TRWS"))
		self.receive(raw, qty=6)
		batch = self.make_entry_with_scrap(self.make_work_order(fg, [(raw, 3)], qty=2), scrap, scrap_qty=2)
		self.assertEqual(self.get_material_shares(item_code=scrap, batches=[batch]), [(1, 6, False)])

		repack = self.make_batch_repack((scrap, batch, 1), (fg, None, 1), 1)
		self.assertEqual(
			self.get_material_shares(item_code=fg, batches=[self.get_batch(repack, 1)]),
			[(1, 1, False), (2, 3, True)],
		)

	def test_backward_trace_of_a_raw_batch_that_comes_back_as_scrap_counts_the_scrap_only(self):
		raw, fg = self.make_batch_item("TRZR"), self.make_batch_item("TRZF")
		receipt = make_stock_entry(item_code=raw, to_warehouse="Stores - _TC", qty=4, rate=100)
		batch = self.get_batch(receipt, 0)
		self.make_entry_with_scrap(self.make_work_order(fg, [(raw, 2)], qty=2), raw, batch)

		rows = self.get_traced_rows(raw, batch, "Backward")
		self.assertEqual([(row["indent"], row["qty"]) for row in rows], [(0, 1), (1, 4)])

	@ERPNextTestSuite.change_settings("Manufacturing Settings", {"material_consumption": 1})
	def test_backward_trace_of_a_by_product_shows_the_consumption_of_its_own_run(self):
		raw, fg, by_product = (self.make_batch_item(prefix) for prefix in ("TRVR", "TRVF", "TRVB"))
		self.receive(raw, qty=12)
		order = self.make_work_order(fg, [(raw, 3)], qty=4)
		self.make_work_order_entry(order, "Material Consumption for Manufacture", 4)
		for _ in range(2):
			batch = self.make_entry_with_scrap(order, by_product)
			self.assertEqual(self.get_material_shares(item_code=by_product, batches=[batch]), [(1, 6, True)])

		# the run gave 1 of the 4 units used, the others were bought
		make_stock_entry(
			item_code=by_product,
			to_warehouse="Stores - _TC",
			qty=3,
			rate=100,
			batch_no=batch,
			use_serial_batch_fields=1,
		)
		repack = self.make_batch_repack((by_product, batch, 4), (fg, None, 1), 1)
		self.assertEqual(
			self.get_material_shares(item_code=fg, batches=[self.get_batch(repack, 1)]),
			[(1, 4, False), (2, 6, True)],
		)

	@ERPNextTestSuite.change_settings("Stock Settings", {"auto_map_raw_materials_to_finished_goods": 0})
	@ERPNextTestSuite.change_settings("Buying Settings", TRANSFERRED_BACKFLUSH)
	def test_backward_trace_shares_serial_nos_with_a_part_of_a_batch_received_with_its_scrap(self):
		raw, fg = self.make_rm_item(), self.make_batch_item("TRSPF")
		finished_good = self.make_subcontracted_batch_item("TRSPM", raw)
		receipt = self.make_receipt(finished_good, raw, quantities=(2,))
		receipt.save()
		batch = self.receive_in_batches(receipt, "TRSPM", [1, 1])[0]
		main_row = receipt.items[0]
		receipt.append(
			"items",
			{
				"item_code": finished_good,
				"qty": 2,
				"received_qty": 2,
				"warehouse": main_row.warehouse,
				"secondary_item_type": "Scrap",
				"reference_name": main_row.name,
				"use_serial_batch_fields": 1,
				"batch_no": batch,
			},
		)
		receipt.submit()
		self.assertEqual(
			self.get_material_shares(item_code=finished_good, batches=[batch]), [(1, 1, True), (1, 1, True)]
		)

		repack = self.make_batch_repack(
			(finished_good, batch, 1), (fg, None, 1), 1, source=main_row.warehouse
		)
		rows = self.get_material_shares(item_code=fg, batches=[self.get_batch(repack, 1)])
		# a third of the batch has a third of each serial no
		self.assertEqual(
			[(flt(qty, 2), is_estimated) for _, qty, is_estimated in rows],
			[(1, False), (0.33, True), (0.33, True)],
		)

	@ERPNextTestSuite.change_settings("Buying Settings", TRANSFERRED_BACKFLUSH)
	def test_backward_trace_of_a_subcontracting_receipt_shares_serial_nos_with_finished_goods_only(self):
		raw, scrap = self.make_rm_item(), self.make_serial_item("TRSCS")
		finished_good = self.make_subcontracted_batch_item("TRSCF", raw, scrap_item=scrap)
		receipt = self.make_receipt(finished_good, raw, quantities=(2,))
		receipt.save()
		receipt.get_secondary_items()
		fg_batch = self.receive_in_batches(receipt, "TRSCF", [1, 1])[0]
		receipt.submit()
		receipt.reload()

		self.assertEqual(
			self.get_material_shares(item_code=finished_good, batches=[fg_batch]),
			[(1, 0.5, True), (1, 0.5, True)],
		)
		# both raw serial nos went into the run each scrap unit came from
		scrap_row = next(row for row in receipt.items if row.item_code == scrap)
		scrap_serial = frappe.db.get_value(
			"Serial and Batch Entry", {"parent": scrap_row.serial_and_batch_bundle}, "serial_no"
		)
		self.assertEqual(
			[
				qty
				for _indent, qty, _is_estimated in self.get_material_shares(
					item_code=scrap, serial_nos=[scrap_serial]
				)
			],
			[1, 1],
		)

	@ERPNextTestSuite.change_settings("Stock Settings", {"auto_map_raw_materials_to_finished_goods": 1})
	def test_backward_trace_of_mapped_parts_of_a_serial_no_is_exact(self):
		raw, fg = self.make_rm_item(), self.make_fg_item()
		self.receive(raw, qty=2)
		order = self.make_work_order(fg, [(raw, 2)], qty=1)
		self.make_work_order_entry(order, "Manufacture", 1)
		disassembly = self.make_work_order_entry(order, "Disassemble", 1)
		part = get_raw_material_entries(disassembly.name, is_disassembly=True)[0]

		# half of the finished good, and half of each serial no it was made from
		self.assertEqual(
			self.get_material_shares(item_code=raw, serial_nos=[part.serial_no]),
			[(1, 0.5, False), (2, 0.5, False), (2, 0.5, False)],
		)

	def test_estimate_carries_down_to_earlier_materials(self):
		raw, middle, finished_good = (self.make_batch_item(prefix) for prefix in ("TRER", "TREM", "TREF"))
		raw_batch = self.get_batch(
			make_stock_entry(item_code=raw, to_warehouse="Stores - _TC", qty=2, rate=100), 0
		)
		middle_batch = self.get_batch(self.make_batch_repack((raw, raw_batch, 2), (middle, None, 2), 2), 1)
		make_stock_entry(
			item_code=middle,
			from_warehouse="Finished Goods - _TC",
			to_warehouse="Stores - _TC",
			qty=2,
			batch_no=middle_batch,
			use_serial_batch_fields=1,
		)
		repack = self.make_repack([(middle, 2, None)], [(finished_good, 1, None), (finished_good, 1, None)])
		repack.reload()

		rows = self.get_traced_rows(finished_good, self.get_batch(repack, 1), "Backward")
		self.assertEqual(
			[(row["item_code"], row["indent"], bool(row["is_estimated"])) for row in rows],
			[(finished_good, 0, False), (middle, 1, True), (raw, 2, True)],
		)

		rows = self.get_traced_rows(middle, middle_batch, "Backward")
		self.assertEqual(
			[(row["item_code"], bool(row["is_estimated"])) for row in rows], [(middle, False), (raw, False)]
		)

	def test_batch_used_up_from_several_makers_is_not_estimated(self):
		raw, intermediate, finished_good = (self.make_batch_item(p) for p in ("TRUA", "TRUB", "TRUC"))
		raw_batch = self.get_batch(
			make_stock_entry(item_code=raw, to_warehouse="Stores - _TC", qty=10, rate=100), 0
		)
		intermediate_batch = (
			frappe.get_doc(
				{"doctype": "Batch", "item": intermediate, "batch_id": frappe.generate_hash(length=10)}
			)
			.insert()
			.name
		)
		for qty in (6, 4):
			self.make_batch_repack((raw, raw_batch, qty), (intermediate, intermediate_batch, qty), qty)
		consumer = self.make_batch_repack(
			(intermediate, intermediate_batch, 10), (finished_good, None, 5), 5, source="Finished Goods - _TC"
		)

		rows = self.get_traced_rows(finished_good, self.get_batch(consumer, 1), "Backward")
		self.assertEqual(
			sorted(
				(row["qty"], bool(row["is_estimated"])) for row in rows if row["item_code"] == intermediate
			),
			[(4, False), (6, False)],
		)

	@ERPNextTestSuite.change_settings("Buying Settings", TRANSFERRED_BACKFLUSH)
	@ERPNextTestSuite.change_settings("Stock Settings", {"auto_map_raw_materials_to_finished_goods": 1})
	def test_receipt_maps_supplied_batch_to_its_only_finished_good_batch(self):
		raw = self.make_batch_item("TRMR")
		finished_good = self.make_subcontracted_batch_item("TRMF", raw)
		receipt = self.make_receipt(finished_good, raw)
		_raw_batch, fg_batch = self.submit_receipt(receipt)

		self.assertEqual(
			frappe.db.get_value(
				"Serial and Batch Entry",
				{"parent": receipt.supplied_items[0].serial_and_batch_bundle},
				"fg_batch_no",
			),
			fg_batch,
		)

	@ERPNextTestSuite.change_settings("Buying Settings", TRANSFERRED_BACKFLUSH)
	@ERPNextTestSuite.change_settings("Stock Settings", {"auto_map_raw_materials_to_finished_goods": 1})
	def test_mapped_supplied_batch_still_reaches_secondary_items(self):
		raw, scrap = self.make_batch_item("TRAR"), self.make_batch_item("TRAS")
		finished_good = self.make_subcontracted_batch_item("TRAF", raw, scrap_item=scrap)
		receipt = self.make_receipt(finished_good, raw)
		receipt.save()
		receipt.get_secondary_items()
		raw_batch, _fg_batch = self.submit_receipt(receipt)
		scrap_row = next(row for row in receipt.items if row.secondary_item_type)
		scrap_batch = get_batch_from_bundle(scrap_row.serial_and_batch_bundle)

		rows = self.get_traced_rows(raw, raw_batch, "Forward")
		self.assertEqual(
			sorted(row["item_code"] for row in rows if row["indent"] == 0), sorted([finished_good, scrap])
		)

		rows = self.get_traced_rows(scrap, scrap_batch, "Backward")
		self.assertEqual([row["batch_no"] for row in rows if row["indent"] == 1], [raw_batch])

	@ERPNextTestSuite.change_settings("Buying Settings", TRANSFERRED_BACKFLUSH)
	@ERPNextTestSuite.change_settings("Stock Settings", {"auto_map_raw_materials_to_finished_goods": 1})
	def test_batch_traces_to_supplied_items_mapped_to_its_serial_nos(self):
		raw = make_item(
			properties={"is_stock_item": 1, "has_serial_no": 1, "serial_no_series": "TRBR-.#####"}
		).name
		finished_good = self.make_subcontracted_batch_item("TRBF", raw)
		frappe.db.set_value("Item", finished_good, {"has_serial_no": 1, "serial_no_series": "TRBS-.#####"})
		receipt = self.make_receipt(finished_good, raw)
		receipt.submit()
		receipt.reload()
		fg_batch = get_batch_from_bundle(receipt.items[0].serial_and_batch_bundle)
		entries = frappe.get_all(
			"Serial and Batch Entry",
			filters={"parent": receipt.supplied_items[0].serial_and_batch_bundle},
			fields=["serial_no", "fg_serial_no"],
		)
		self.assertTrue(all(entry.fg_serial_no for entry in entries))

		rows = self.run_report(batches=[fg_batch], traceability_direction="Backward")
		self.assertCountEqual(
			[(row["serial_no"], bool(row["is_estimated"])) for row in rows if row.get("indent") == 1],
			[(entry.serial_no, False) for entry in entries],
		)

	@ERPNextTestSuite.change_settings("Buying Settings", TRANSFERRED_BACKFLUSH)
	@ERPNextTestSuite.change_settings(
		"Stock Settings",
		{
			"auto_map_raw_materials_to_finished_goods": 1,
			"use_serial_batch_fields": 0,
			"auto_create_serial_and_batch_bundle_for_outward": 1,
		},
	)
	def test_auto_mapping_shares_serial_nos_by_the_qty_of_each_batch(self):
		raw = make_item(
			properties={"is_stock_item": 1, "has_serial_no": 1, "serial_no_series": "TRQS-.#####"}
		).name
		finished_good = self.make_subcontracted_batch_item("TRQB", raw)
		receipt = self.make_receipt(finished_good, raw)
		batches = self.receive_in_batches(receipt, "TRQB", (6, 4))
		receipt.insert()
		receipt.reload()
		filters = {"parent": receipt.supplied_items[0].serial_and_batch_bundle}
		entries = frappe.get_all("Serial and Batch Entry", filters=filters, order_by="idx", pluck="name")
		set_voucher_fg_mapping("Subcontracting Receipt", receipt.name, {entries[0]: batches[1]})
		receipt.submit()

		mapped = frappe.get_all(
			"Serial and Batch Entry", filters=filters, order_by="idx", pluck="fg_batch_no"
		)
		self.assertEqual(mapped, [batches[1], *[batches[0]] * 6, *[batches[1]] * 3])

	@ERPNextTestSuite.change_settings("Stock Settings", {"auto_map_raw_materials_to_finished_goods": 1})
	def test_auto_mapping_shares_serial_nos_evenly_between_stock_uoms(self):
		raw = make_item(
			properties={"is_stock_item": 1, "has_serial_no": 1, "serial_no_series": "TREV-.#####"}
		).name
		make_stock_entry(item_code=raw, target="Stores - _TC", qty=10, basic_rate=100)
		in_kg, in_nos = self.make_batch_item("TREK"), self.make_batch_item("TREN")
		frappe.db.set_value("Item", in_kg, "stock_uom", "Kg")
		frappe.clear_document_cache("Item", in_kg)
		repack = self.make_repack([(raw, 10, None)], [(in_kg, 1000, None), (in_nos, 1, None)])
		repack.reload()

		mapped = frappe.get_all(
			"Serial and Batch Entry",
			filters={"parent": repack.items[0].serial_and_batch_bundle},
			order_by="idx",
			pluck="fg_batch_no",
		)
		self.assertEqual(mapped, [self.get_batch(repack, 1)] * 5 + [self.get_batch(repack, 2)] * 5)

	@ERPNextTestSuite.change_settings("Buying Settings", TRANSFERRED_BACKFLUSH)
	def test_mapping_dialog_gets_the_qty_without_a_batch(self):
		raw = self.make_batch_item("TRPR")
		for prefix, quantities, pending in (("TRPA", (4, 2), [4, 4]), ("TRPB", (6,), [0])):
			receipt = self.make_receipt(self.make_subcontracted_batch_item(prefix, raw), raw)
			row = receipt.items[0]
			row.qty, row.rejected_qty, row.rejected_warehouse = 6, 4, "_Test Rejected Warehouse - _TC"
			self.receive_in_batches(receipt, prefix, quantities)
			receipt.insert()

			# the rejected units take the accepted batch on submit when there is only one
			fg_values = get_voucher_fg_mapping("Subcontracting Receipt", receipt.name)["fg_values"]
			self.assertEqual([row.pending_qty for row in fg_values], pending)

	@ERPNextTestSuite.change_settings("Buying Settings", TRANSFERRED_BACKFLUSH)
	@ERPNextTestSuite.change_settings("Stock Settings", {"auto_map_raw_materials_to_finished_goods": 0})
	def test_mapped_supplied_serial_nos_trace_to_their_finished_good_batch(self):
		raw = make_item(
			properties={"is_stock_item": 1, "has_serial_no": 1, "serial_no_series": "TRMS-.#####"}
		).name
		finished_good = self.make_subcontracted_batch_item("TRMB", raw)
		receipt = self.make_receipt(finished_good, raw)
		batches = self.receive_in_batches(receipt, "TRMB", (6, 4))
		receipt.submit()
		receipt.reload()
		entries = frappe.get_all(
			"Serial and Batch Entry",
			filters={"parent": receipt.supplied_items[0].serial_and_batch_bundle},
			fields=["name", "serial_no"],
			order_by="idx",
		)

		set_voucher_fg_mapping(
			"Subcontracting Receipt",
			receipt.name,
			{entry.name: batches[0] if idx < 6 else batches[1] for idx, entry in enumerate(entries)},
		)

		rows = self.get_traced_rows(finished_good, batches[1], "Backward")
		self.assertEqual(
			sorted((row["serial_no"], bool(row["is_estimated"])) for row in rows if row["indent"] == 1),
			sorted((entry.serial_no, False) for entry in entries[6:]),
		)

		rows = self.run_report(
			item_code=raw, serial_nos=[entries[0].serial_no], traceability_direction="Forward"
		)
		self.assertEqual([row["batch_no"] for row in rows if row.get("indent") == 0], [batches[0]])

	def make_split_receipt(
		self, prefix, raw, raw_batch=None, quantities=(6, 4), scrap_item=None, fg_quantities=None
	):
		"""Draft receipt whose supplied batch is split between finished good batches of the given quantities.

		fg_quantities: quantities of the finished good batches, when there are more than the split parts
		"""
		finished_good = self.make_subcontracted_batch_item(f"{prefix}F", raw, scrap_item=scrap_item)
		receipt = self.make_receipt(finished_good, raw, raw_batch=raw_batch)
		batches = self.receive_in_batches(receipt, prefix, fg_quantities or quantities)
		receipt.save()
		receipt.get_secondary_items()
		receipt.save()
		self.pick_supplied_batch(receipt)
		receipt.save()
		raw_entry = frappe.get_all(
			"Serial and Batch Entry",
			filters={"parent": receipt.supplied_items[0].serial_and_batch_bundle},
			fields=["name", "batch_no"],
		)[0]

		set_voucher_fg_mapping(
			"Subcontracting Receipt",
			receipt.name,
			{
				raw_entry.name: [
					{"target": batch, "qty": qty} for batch, qty in zip(batches, quantities, strict=False)
				]
			},
		)
		receipt.reload()
		return receipt, batches, raw_entry

	@ERPNextTestSuite.change_settings("Buying Settings", TRANSFERRED_BACKFLUSH)
	def test_batch_split_between_finished_goods_traces_exactly(self):
		raw = self.make_batch_item("TRXR")
		receipt, batches, raw_entry = self.make_split_receipt("TRX", raw)
		finished_good = receipt.items[0].item_code
		receipt.submit()

		for batch, qty in zip(batches, (6, 4), strict=True):
			rows = self.get_traced_rows(finished_good, batch, "Backward")
			self.assertEqual(
				[
					(row["batch_no"], row["qty"], bool(row["is_estimated"]))
					for row in rows
					if row["indent"] == 1
				],
				[(raw_entry.batch_no, qty, False)],
			)

	@ERPNextTestSuite.change_settings("Buying Settings", TRANSFERRED_BACKFLUSH)
	def test_split_batch_skips_a_receipt_of_a_company_the_user_cannot_see(self):
		from frappe.core.doctype.user_permission.test_user_permission import create_user
		from frappe.permissions import add_user_permission

		raw = self.make_batch_item("TRUR")
		receipt, _batches, raw_entry = self.make_split_receipt("TRU", raw)
		receipt.submit()
		user = create_user("traceability_split_company_user@example.com", "Stock User")
		add_user_permission("Company", "_Test Company 1", user.name, applicable_for="Subcontracting Receipt")

		with self.set_user(user.name):
			rows = self.get_traced_rows(raw, raw_entry.batch_no, "Forward")

		self.assertNotIn(receipt.name, [row["reference_name"] for row in rows])

	@ERPNextTestSuite.change_settings("Buying Settings", TRANSFERRED_BACKFLUSH)
	def test_batch_of_a_whole_number_item_is_split_into_whole_units(self):
		raw = self.make_batch_item("TRWR")
		frappe.db.set_value("UOM", frappe.db.get_value("Item", raw, "stock_uom"), "must_be_whole_number", 1)

		with self.assertRaisesRegex(frappe.ValidationError, "can only be split into whole"):
			self.make_split_receipt("TRW", raw, quantities=(6.5, 3.5))

		# nor by editing the parts of a split on the bundle
		receipt, _batches, _raw_entry = self.make_split_receipt("TRV", raw)
		bundle = frappe.get_doc("Serial and Batch Bundle", receipt.supplied_items[0].serial_and_batch_bundle)
		for entry, qty in zip(bundle.entries, (6.5, 3.5), strict=True):
			entry.qty = qty
		self.assertRaisesRegex(frappe.ValidationError, "can only be split into whole", bundle.save)

	@ERPNextTestSuite.change_settings("Buying Settings", TRANSFERRED_BACKFLUSH)
	def test_secondary_item_traces_every_part_of_a_split_batch(self):
		raw, scrap = self.make_batch_item("TRZR"), self.make_batch_item("TRZS")
		receipt, _batches, raw_entry = self.make_split_receipt("TRZ", raw, scrap_item=scrap)
		receipt.submit()
		receipt.reload()
		scrap_row = next(row for row in receipt.items if row.secondary_item_type)

		rows = self.get_traced_rows(
			scrap, get_batch_from_bundle(scrap_row.serial_and_batch_bundle), "Backward"
		)
		self.assertEqual(
			[(row["batch_no"], row["qty"]) for row in rows if row["indent"] == 1], [(raw_entry.batch_no, 10)]
		)

		rows = self.get_traced_rows(raw, raw_entry.batch_no, "Forward")
		scrap_at = next(
			idx for idx, row in enumerate(rows) if row["indent"] == 0 and row["item_code"] == scrap
		)
		self.assertEqual(
			(rows[scrap_at + 1]["batch_no"], rows[scrap_at + 1]["qty"]), (raw_entry.batch_no, -10)
		)

	@ERPNextTestSuite.change_settings("Buying Settings", TRANSFERRED_BACKFLUSH)
	def test_split_part_can_be_split_again_while_another_part_moves(self):
		raw = self.make_batch_item("TRVR")
		receipt, batches, _raw_entry = self.make_split_receipt("TRV", raw, fg_quantities=(3, 3, 2, 2))
		bundle = receipt.supplied_items[0].serial_and_batch_bundle
		first, second = frappe.get_all(
			"Serial and Batch Entry", filters={"parent": bundle}, pluck="name", order_by="idx"
		)

		# the part of the first finished good is split into both, and the other part moves to the third
		set_voucher_fg_mapping(
			"Subcontracting Receipt",
			receipt.name,
			{
				first: [{"target": batches[0], "qty": 3}, {"target": batches[1], "qty": 3}],
				second: batches[2],
			},
		)

		self.assertEqual(
			self.get_bundle_parts(bundle), sorted([(-3, batches[0]), (-3, batches[1]), (-4, batches[2])])
		)

		# two parts split again in one save, each taking the other's finished good
		part_by_fg = dict(
			frappe.get_all(
				"Serial and Batch Entry",
				filters={"parent": bundle},
				fields=["fg_batch_no", "name"],
				as_list=True,
			)
		)
		set_voucher_fg_mapping(
			"Subcontracting Receipt",
			receipt.name,
			{
				part_by_fg[batches[0]]: [{"target": batches[1], "qty": 1}, {"target": batches[3], "qty": 2}],
				part_by_fg[batches[1]]: [{"target": batches[0], "qty": 3}],
			},
		)

		self.assertEqual(
			self.get_bundle_parts(bundle),
			sorted([(-1, batches[1]), (-2, batches[3]), (-3, batches[0]), (-4, batches[2])]),
		)

	def get_bundle_parts(self, bundle):
		parts = frappe.get_all(
			"Serial and Batch Entry", filters={"parent": bundle}, fields=["qty", "fg_batch_no"]
		)
		return sorted((part.qty, part.fg_batch_no) for part in parts)

	@ERPNextTestSuite.change_settings("Buying Settings", TRANSFERRED_BACKFLUSH)
	def test_batch_split_must_add_up_and_go_into_different_finished_goods(self):
		raw = self.make_batch_item("TRYR")
		receipt, batches, raw_entry = self.make_split_receipt("TRY", raw)
		parts = frappe.get_all(
			"Serial and Batch Entry",
			filters={"parent": receipt.supplied_items[0].serial_and_batch_bundle},
			fields=["name", "qty", "incoming_rate"],
			order_by="idx",
		)
		self.assertEqual([part.qty for part in parts], [-6, -4])
		self.assertGreater(parts[0].incoming_rate, 0)
		self.assertEqual(parts[1].incoming_rate, parts[0].incoming_rate)

		# both parts mapped to one finished good
		self.assertRaises(
			frappe.ValidationError,
			set_voucher_fg_mapping,
			"Subcontracting Receipt",
			receipt.name,
			{parts[1].name: batches[0]},
		)

		# parts that do not add up to the entry
		self.assertRaises(
			frappe.ValidationError,
			set_voucher_fg_mapping,
			"Subcontracting Receipt",
			receipt.name,
			{raw_entry.name: [{"target": batches[0], "qty": 1}, {"target": batches[1], "qty": 1}]},
		)

	@ERPNextTestSuite.change_settings("Buying Settings", TRANSFERRED_BACKFLUSH)
	def test_parts_of_a_split_batch_cannot_take_more_than_its_stock(self):
		raw = self.make_batch_item("TRNR")
		receipt, _batches, raw_entry = self.make_split_receipt("TRN", raw)
		make_stock_entry(
			item_code=raw,
			from_warehouse=receipt.supplier_warehouse,
			qty=2,
			batch_no=raw_entry.batch_no,
			use_serial_batch_fields=1,
		)

		# each part of 6 and 4 fits in the 8 left, but not both
		self.assertRaises(BatchNegativeStockError, receipt.submit)

	@ERPNextTestSuite.change_settings("Buying Settings", TRANSFERRED_BACKFLUSH)
	@ERPNextTestSuite.change_settings("Stock Settings", {"auto_map_raw_materials_to_finished_goods": 1})
	def test_parts_of_a_split_batch_add_up_in_the_backward_trace(self):
		raw = self.make_batch_item("TRYR")
		finished_good = self.make_subcontracted_batch_item("TRYF", raw)
		receipt = self.make_receipt(finished_good, raw)
		(batch,) = self.receive_in_batches(receipt, "TRY", (10,))
		receipt.save()
		self.pick_supplied_batch(receipt)
		receipt.save()
		raw_entry = frappe.get_all(
			"Serial and Batch Entry",
			filters={"parent": receipt.supplied_items[0].serial_and_batch_bundle},
			fields=["name", "batch_no"],
		)[0]
		# one part is left unmapped
		set_voucher_fg_mapping(
			"Subcontracting Receipt",
			receipt.name,
			{raw_entry.name: [{"target": batch, "qty": 6}, {"target": None, "qty": 4}]},
		)
		receipt.reload()
		receipt.submit()
		self.assertCountEqual(
			self.get_bundle_parts(receipt.supplied_items[0].serial_and_batch_bundle),
			[(-6, batch), (-4, None)],
		)

		rows = self.get_traced_rows(finished_good, batch, "Backward")
		self.assertEqual(
			[(row["batch_no"], row["qty"]) for row in rows if row["indent"] == 1], [(raw_entry.batch_no, 10)]
		)

	def test_serial_batch_selector_keeps_each_part_of_a_split_batch(self):
		raw = self.make_batch_item("TRKS")
		receipt, batches, raw_entry = self.make_split_receipt("TRKS", raw)
		supplied = receipt.supplied_items[0]
		bundle = supplied.serial_and_batch_bundle

		def save_parts(quantities):
			update_serial_batch_no_ledgers(
				bundle,
				[{"batch_no": raw_entry.batch_no, "qty": qty} for qty in quantities],
				frappe._dict(name=supplied.name, item_code=supplied.rm_item_code),
				receipt,
				warehouse=receipt.supplier_warehouse,
			)

		# the parts come back in another order
		save_parts([4, 6])
		self.assertEqual(self.get_bundle_parts(bundle), [(-6, batches[0]), (-4, batches[1])])

		# the bundle form adds entries without a sign
		doc = frappe.get_doc("Serial and Batch Bundle", bundle)
		doc.set("entries", [{"batch_no": raw_entry.batch_no, "qty": qty} for qty in (4, 6)])
		doc.save()
		self.assertEqual(self.get_bundle_parts(bundle), [(-6, batches[0]), (-4, batches[1])])

		# a part left unmapped stays unmapped
		part = frappe.get_all("Serial and Batch Entry", filters={"parent": bundle, "qty": -4}, pluck="name")[
			0
		]
		set_voucher_fg_mapping("Subcontracting Receipt", receipt.name, {part: None})
		save_parts([6, 4])
		self.assertEqual(self.get_bundle_parts(bundle), [(-6, batches[0]), (-4, None)])

		# new quantities no longer match the finished goods, so the batch is left to split again
		save_parts([7, 3])
		self.assertEqual(self.get_bundle_parts(bundle), [(-10, None)])

	def test_mapping_to_a_finished_good_no_longer_made_blocks_submit(self):
		rm_item, fg_item = self.make_rm_item(), self.make_fg_item()
		rm_serial_nos = self.receive(rm_item)
		fg_serial_nos = self.new_fg_serial_nos(fg_item)
		repack = self.make_repack([(rm_item, 3, rm_serial_nos)], [(fg_item, 3, fg_serial_nos)], submit=False)
		set_fg_mapping(
			repack.name,
			{row.name: fg_serial_nos[0] for row in get_fg_mapping(repack.name)["raw_materials"][:1]},
		)

		# the tracked finished good is replaced by an untracked one
		repack.reload()
		finished_row = repack.items[1]
		finished_row.item_code = make_item(properties={"is_stock_item": 1}).name
		finished_row.serial_and_batch_bundle = None
		repack.save()

		self.assertRaises(frappe.ValidationError, repack.submit)

	@ERPNextTestSuite.change_settings("Buying Settings", TRANSFERRED_BACKFLUSH)
	def test_qty_rebuild_keeps_the_parts_of_a_split_batch(self):
		raw = self.make_batch_item("TRKQ")
		receipt, batches, _raw_entry = self.make_split_receipt("TRKQ", raw)
		supplied = receipt.supplied_items[0]

		# the rebuild gives the batch one entry of the same qty
		SerialBatchCreation(
			{
				"item_code": supplied.rm_item_code,
				"warehouse": receipt.supplier_warehouse,
				"serial_and_batch_bundle": supplied.serial_and_batch_bundle,
				"type_of_transaction": "Outward",
				"qty": -10,
			}
		).update_serial_and_batch_entries()

		self.assertEqual(
			self.get_bundle_parts(supplied.serial_and_batch_bundle), [(-6, batches[0]), (-4, batches[1])]
		)

	def get_item_batch(self, entry, item_code):
		bundle = frappe.db.get_value(
			"Stock Entry Detail", {"parent": entry.name, "item_code": item_code}, "serial_and_batch_bundle"
		)
		return frappe.db.get_value("Serial and Batch Entry", {"parent": bundle}, "batch_no")

	def get_trace(self, item_code, batch, direction):
		return [
			(row["indent"], row["batch_no"], row["reference_name"], row["qty"])
			for row in self.get_traced_rows(item_code, batch, direction)
		]

	def test_forward_trace_follows_a_finished_good_into_its_disassembled_parts(self):
		raw, finished_good = self.make_batch_item("TRDR"), self.make_batch_item("TRDF")
		raw_batch = self.get_batch(
			make_stock_entry(item_code=raw, to_warehouse="Stores - _TC", qty=8, rate=100), 0
		)
		work_order = self.make_work_order(finished_good, [(raw, 1)], qty=4)
		production = self.make_work_order_entry(work_order, "Manufacture", 4)
		fg_batch = self.get_fg_batch(production)
		# The issue bundle predates recovery, but its ledger entry follows recovery at the same time.
		issue = make_stock_entry(
			item_code=raw,
			from_warehouse="Stores - _TC",
			qty=1,
			batch_no=raw_batch,
			posting_date=production.posting_date,
			posting_time=production.posting_time,
			do_not_submit=True,
		)
		disassembly = self.make_work_order_entry(
			work_order, "Disassemble", 2, posting_date=issue.posting_date, posting_time=issue.posting_time
		)
		issue.submit()

		# The later recovery cannot be a source for this Manufacture.
		sources = self.get_trace(finished_good, fg_batch, "Backward")
		self.assertEqual(
			[(batch, qty) for depth, batch, _ref, qty in sources if depth == 1], [(raw_batch, 4)]
		)
		backward = self.get_trace(raw, raw_batch, "Backward")
		self.assertIn((0, raw_batch, disassembly.name, 2), backward)
		# listed once for the traced batch, not again below the Disassemble
		self.assertEqual(
			[row for row in self.get_trace(raw, raw_batch, "Forward") if row[2] == issue.name],
			[(0, raw_batch, issue.name, -1)],
		)

		# the part given back keeps its batch, whose consumption in the Manufacture entry is left out
		self.assertEqual(
			self.get_trace(finished_good, fg_batch, "Forward"),
			[
				(0, raw_batch, disassembly.name, 2),
				(1, fg_batch, disassembly.name, -2),
				(1, raw_batch, issue.name, -1),
			],
		)
		# a single finished good batch gave every part
		self.assertFalse(
			any(row["is_estimated"] for row in self.get_traced_rows(finished_good, fg_batch, "Forward"))
		)

	def make_bom_disassembly(self, part=None, fg_rows=(2,)):
		"""A Disassemble entry from a BOM taking apart one unit of the first finished good batch and the rest of
		the second one, on a row for each of fg_rows."""
		part, finished_good = part or self.make_batch_item("TRDP"), self.make_batch_item("TRDG")
		scrap = self.make_batch_item("TRDS")
		make_stock_entry(item_code=scrap, target="_Test Warehouse - _TC", qty=50, basic_rate=10)
		fg_batches = [
			self.get_batch(
				make_stock_entry(
					item_code=finished_good, target="_Test Warehouse - _TC", qty=qty, basic_rate=100
				),
				0,
			)
			for qty in (1, 2)
		]
		bom = make_bom(item=finished_good, raw_materials=[part], rm_qty=2, scrap_items=[scrap], scrap_qty=10)
		disassembly = make_stock_entry(
			item_code=finished_good, qty=sum(fg_rows), purpose="Disassemble", do_not_save=True
		)
		disassembly.update(
			{
				"company": "_Test Company",
				"from_bom": 1,
				"bom_no": bom.name,
				"use_multi_level_bom": 0,
				"fg_completed_qty": sum(fg_rows),
				"from_warehouse": "_Test Warehouse - _TC",
				"to_warehouse": "_Test Warehouse - _TC",
			}
		)
		disassembly.get_items()
		fg_row = next(row for row in disassembly.items if row.is_finished_item)
		fg_row.qty = fg_rows[0]
		for qty in fg_rows[1:]:
			disassembly.append("items", dict(fg_row.as_dict(no_default_fields=True), qty=qty))
		disassembly.insert().submit()
		return part, self.get_item_batch(disassembly, part), fg_batches, disassembly

	def test_backward_trace_of_a_part_batch_made_by_a_disassemble(self):
		part, part_batch, fg_batches, _disassembly = self.make_bom_disassembly()

		# one unit of each finished good batch was taken apart, the scrap given up is no source
		rows = self.get_traced_rows(part, part_batch, "Backward")
		self.assertCountEqual(
			[(row["indent"], row["batch_no"], row["qty"], bool(row["is_estimated"])) for row in rows],
			[(0, part_batch, 4, False), (1, fg_batches[0], 1, True), (1, fg_batches[1], 1, True)],
		)

	def test_forward_trace_ends_at_a_secondary_item_given_up_by_a_disassemble(self):
		_part, _part_batch, _fg_batches, disassembly = self.make_bom_disassembly()
		scrap = next(
			row.item_code for row in disassembly.items if row.s_warehouse and not row.is_finished_item
		)

		rows = self.get_traced_rows(scrap, self.get_item_batch(disassembly, scrap), "Forward")
		self.assertEqual([(row["indent"], row["reference_name"]) for row in rows], [(0, disassembly.name)])

	def make_reused_part(self, part, finished_good, cycles, **posting):
		"""Take the finished good apart after each Manufacture entry but the last, which uses the part again."""
		receipt = make_stock_entry(item_code=part, to_warehouse="Stores - _TC", qty=5, rate=100)
		work_order = self.make_work_order(finished_good, [(part, 1)], qty=cycles + 1)
		entries = [receipt]
		for _ in range(cycles):
			entries.append(self.make_work_order_entry(work_order, "Manufacture", 1, **posting))
			entries.append(self.make_work_order_entry(work_order, "Disassemble", 1, **posting))
		return [*entries, self.make_work_order_entry(work_order, "Manufacture", 1, **posting)]

	def test_trace_of_a_part_disassembled_many_times_does_not_repeat_itself(self):
		raw, finished_good = self.make_batch_item("TRCR"), self.make_batch_item("TRCF")
		entries = self.make_reused_part(raw, finished_good, cycles=4)
		raw_batch = self.get_batch(entries[0], 0)

		backward = self.get_trace(raw, raw_batch, "Backward")
		self.assertEqual(
			[(depth, name) for depth, _batch, name, _qty in backward],
			[
				(0, entries[0].name),
				*[
					row
					for idx in (1, 3, 5, 7)
					for row in (
						(0, entries[idx + 1].name),
						(1, entries[idx].name),
						(2, entries[0].name),
					)
				],
			],
		)
		forward = self.get_trace(raw, raw_batch, "Forward")
		self.assertEqual(
			[name for depth, _batch, name, _qty in forward if depth == 0],
			[entry.name for entry in entries[1::2]],
		)
		self.assertEqual(max(depth for depth, *_row in forward), 2)

	def make_serial_item(self, prefix):
		return make_item(
			properties={"is_stock_item": 1, "has_serial_no": 1, "serial_no_series": f"{prefix}-.#####"}
		).name

	def trace_last_finished_serial_no(self, finished_good, entries):
		serial_no = frappe.db.get_value(
			"Serial and Batch Entry",
			{"voucher_no": entries[-1].name, "item_code": finished_good},
			"serial_no",
		)
		rows = self.run_report(
			item_code=finished_good, serial_nos=[serial_no], traceability_direction="Backward"
		)
		return [(row["indent"], row["reference_name"], flt(row["qty"], 2)) for row in rows]

	def test_backward_trace_of_a_reused_serial_no_follows_its_last_disassemble(self):
		part, finished_good = self.make_serial_item("TRSP"), self.make_serial_item("TRSF")
		# entries of the same time are told apart by the order they were submitted in
		entries = self.make_reused_part(
			part, finished_good, cycles=2, posting_date=add_days(today(), 1), posting_time="10:00:00"
		)

		self.assertEqual(
			self.trace_last_finished_serial_no(finished_good, entries),
			[(depth, entry.name, 1) for depth, entry in enumerate(reversed(entries))],
		)

		serial_no = frappe.db.get_value(
			"Serial and Batch Entry", {"voucher_no": entries[-1].name, "item_code": part}, "serial_no"
		)
		rows = self.run_report(item_code=part, serial_nos=[serial_no], traceability_direction="Backward")
		self.assertEqual(
			[(row["indent"], row["reference_name"]) for row in rows if row.get("item_code")],
			[
				(0, entries[0].name),
				*((depth, entry.name) for depth, entry in enumerate(reversed(entries[:-1]))),
			],
		)

	def test_backward_trace_of_a_reused_batch_in_a_serialized_finished_good_shows_its_receipt(self):
		part, finished_good = self.make_batch_item("TRBP"), self.make_serial_item("TRBF")
		entries = self.make_reused_part(part, finished_good, cycles=1)
		receipt, production, disassembly, last_production = entries

		self.assertEqual(
			self.trace_last_finished_serial_no(finished_good, entries),
			[
				(0, last_production.name, 1),
				(1, receipt.name, 0.83),
				(1, disassembly.name, 0.17),
				(2, production.name, 0.17),
				(3, receipt.name, 0.17),
			],
		)

	def test_trace_of_a_disassemble_entry_follows_its_manufacture_entry(self):
		raw, finished_good = self.make_batch_item("TRSM"), self.make_batch_item("TRSN")
		raw_batches = [
			self.get_batch(make_stock_entry(item_code=raw, to_warehouse="Stores - _TC", qty=2, rate=100), 0)
			for _ in range(2)
		]
		work_order = self.make_work_order(finished_good, [(raw, 1)], qty=4)
		fg_batch = frappe.get_doc({"doctype": "Batch", "item": finished_good, "batch_id": "TRSN-1"}).insert()
		productions = []
		for raw_batch in raw_batches:
			entry = frappe.get_doc(make_work_order_entry(work_order.name, "Manufacture", 2))
			for row in entry.items:
				row.update(
					{
						"use_serial_batch_fields": 1,
						"batch_no": fg_batch.name if row.is_finished_item else raw_batch,
					}
				)
			productions.append(entry.insert().submit())

		disassembly = frappe.get_doc(
			make_work_order_entry(work_order.name, "Disassemble", 1, source_stock_entry=productions[0].name)
		)
		disassembly.insert().submit()

		self.assertEqual(
			[row for row in self.get_trace(raw, raw_batches[0], "Backward") if row[0]],
			[
				(1, fg_batch.name, productions[0].name, 1),
				(2, raw_batches[0], frappe.db.get_value("Batch", raw_batches[0], "reference_name"), 1),
			],
		)
		for raw_batch, is_taken_apart in zip(raw_batches, (True, False), strict=True):
			vouchers = {row[2] for row in self.get_trace(raw, raw_batch, "Forward")}
			self.assertEqual(disassembly.name in vouchers, is_taken_apart)

	def test_trace_of_a_finished_good_given_back_and_taken_apart_again(self):
		raw, part, finished_good = (
			self.make_batch_item("TRGR"),
			self.make_serial_item("TRGP"),
			self.make_batch_item("TRGF"),
		)
		receipt = make_stock_entry(item_code=raw, to_warehouse="Stores - _TC", qty=1, rate=100)
		part_order = self.make_work_order(part, [(raw, 1)], qty=1)
		part_order.db_set("fg_warehouse", "Stores - _TC")
		order = self.make_work_order(finished_good, [(part, 1)], qty=1)
		entries = [
			receipt,
			self.make_work_order_entry(part_order, "Manufacture", 1),
			self.make_work_order_entry(order, "Manufacture", 1),
			self.make_work_order_entry(order, "Disassemble", 1),
			self.make_work_order_entry(part_order, "Disassemble", 1),
		]

		self.assertEqual(
			[(row[0], row[2]) for row in self.get_trace(raw, self.get_batch(receipt, 0), "Backward")],
			[
				(0, receipt.name),
				*((depth, entry.name) for depth, entry in enumerate(reversed(entries))),
			],
		)

	def test_backward_trace_of_a_disassembled_part_mapped_to_a_finished_good(self):
		part, part_batch, fg_batches, disassembly = self.make_bom_disassembly()
		[entry] = get_raw_material_entries(disassembly.name, is_disassembly=True)
		set_voucher_fg_mapping("Stock Entry", disassembly.name, {entry.name: fg_batches[1]})

		rows = self.get_traced_rows(part, part_batch, "Backward")
		self.assertCountEqual(
			[(row["indent"], row["batch_no"], row["qty"], bool(row["is_estimated"])) for row in rows],
			[(0, part_batch, 4, False), (1, fg_batches[1], 1, False)],
		)

	def test_backward_trace_shares_a_finished_good_among_all_its_parts(self):
		part = make_item(
			properties={"is_stock_item": 1, "has_serial_no": 1, "serial_no_series": "TRDQ-.#####"}
		).name
		_part, _part_batch, fg_batches, disassembly = self.make_bom_disassembly(part)
		entry = get_raw_material_entries(disassembly.name, is_disassembly=True)[0]
		set_voucher_fg_mapping("Stock Entry", disassembly.name, {entry.name: fg_batches[0]})

		# the unit of the first finished good batch gave two of the four parts, one of them mapped to it
		rows = self.run_report(
			item_code=part, serial_nos=[entry.serial_no], traceability_direction="Backward"
		)
		self.assertEqual(
			[(row["batch_no"], row["qty"]) for row in rows if row.get("indent") == 1], [(fg_batches[0], 0.5)]
		)

	def test_backward_trace_respects_unequal_mapped_parts(self):
		part = make_item(
			properties={"is_stock_item": 1, "has_serial_no": 1, "serial_no_series": "TRDUQ-.#####"}
		).name
		_part, _batch, goods, disassembly = self.make_bom_disassembly(part)
		entries = get_raw_material_entries(disassembly.name, is_disassembly=True)
		set_voucher_fg_mapping(
			"Stock Entry",
			disassembly.name,
			{entry.name: goods[0] if i == 0 else goods[1] for i, entry in enumerate(entries)},
		)
		rows = self.run_report(
			item_code=part, serial_nos=[entries[0].serial_no], traceability_direction="Backward"
		)
		self.assertEqual(
			[(row["batch_no"], row["qty"]) for row in rows if row.get("indent") == 1], [(goods[0], 1)]
		)

	def test_backward_trace_shares_a_finished_good_taken_apart_on_two_rows(self):
		part = self.make_serial_item("TRDW")
		_part, _batch, fg_batches, disassembly = self.make_bom_disassembly(part, fg_rows=(1, 1, 1))
		entry = get_raw_material_entries(disassembly.name, is_disassembly=True)[0]
		set_voucher_fg_mapping("Stock Entry", disassembly.name, {entry.name: fg_batches[1]})

		# two of the three units are of this batch, so it gave four of the six parts
		rows = self.run_report(
			item_code=part, serial_nos=[entry.serial_no], traceability_direction="Backward"
		)
		self.assertEqual(
			[(row["batch_no"], row["qty"], row["is_estimated"]) for row in rows if row.get("indent") == 1],
			[(fg_batches[1], 0.25, True)] * 2,
		)

	def test_backward_trace_shares_the_unmapped_parts_between_finished_goods_that_lack_parts(self):
		part = self.make_serial_item("TRDL")
		_part, _batch, fg_batches, disassembly = self.make_bom_disassembly(part, fg_rows=(3,))
		entries = get_raw_material_entries(disassembly.name, is_disassembly=True)
		# one unit of the first batch has four of the six parts, two units of the second have one
		mapping = {entry.name: fg_batches[0] for entry in entries[:4]} | {entries[4].name: fg_batches[1]}
		set_voucher_fg_mapping("Stock Entry", disassembly.name, mapping)

		rows = self.run_report(
			item_code=part, serial_nos=[entries[4].serial_no], traceability_direction="Backward"
		)
		self.assertEqual(
			[(row["batch_no"], row["qty"], row["is_estimated"]) for row in rows if row.get("indent") == 1],
			[(fg_batches[1], 1, True)],
		)

	def test_forward_trace_marks_a_batch_only_partly_mapped_to_the_finished_good(self):
		raw, finished_good = self.make_batch_item("TRSU"), self.make_batch_item("TRSV")
		self.receive_batches(raw, 4, count=1)
		work_order = self.make_work_order(finished_good, [(raw, 1)], qty=4)
		fg_batch = self.get_fg_batch(self.make_work_order_entry(work_order, "Manufacture", 2))
		self.make_work_order_entry(work_order, "Manufacture", 2)
		disassembly = self.make_work_order_entry(work_order, "Disassemble", 4)
		_mapped, entry = get_raw_material_entries(disassembly.name, is_disassembly=True)
		frappe.db.set_value("Serial and Batch Entry", entry.name, "fg_batch_no", None)

		# the unmapped part of the raw material batch came out of either finished good
		[(_raw_batch, is_estimated)] = self.get_forward_estimates(finished_good, fg_batch)
		self.assertTrue(is_estimated)

	def test_forward_trace_marks_the_unmapped_part_of_a_partly_mapped_disassembly(self):
		part = make_item(
			properties={"is_stock_item": 1, "has_serial_no": 1, "serial_no_series": "TRDU-.#####"}
		).name
		_part, _part_batch, fg_batches, disassembly = self.make_bom_disassembly(part)
		entries = get_raw_material_entries(disassembly.name, is_disassembly=True)
		set_voucher_fg_mapping(
			"Stock Entry",
			disassembly.name,
			{entries[0].name: fg_batches[0], entries[2].name: fg_batches[1], entries[3].name: fg_batches[1]},
		)
		finished_good = next(row.item_code for row in disassembly.items if row.is_finished_item)

		# the unmapped part came out of either finished good
		rows = self.get_traced_rows(finished_good, fg_batches[0], "Forward")
		self.assertCountEqual(
			[(row["serial_no"], bool(row["is_estimated"])) for row in rows if row["indent"] == 0],
			[(entries[0].serial_no, False), (entries[1].serial_no, True)],
		)

	def test_trace_shows_the_customer_of_a_subcontracting_inward_order(self):
		from frappe.core.doctype.user_permission.test_user_permission import create_user

		sales_order, inward_order = create_so_scio()
		receipt = frappe.new_doc("Stock Entry").update(inward_order.make_rm_stock_entry_inward())
		receipt.submit()
		batch = self.get_item_batch(receipt, "RM with Batch")
		inward_order.reload()
		rm_return = frappe.new_doc("Stock Entry").update(inward_order.make_rm_return())
		rm_return.items = [item for item in rm_return.items if item.item_code == "RM with Batch"]
		rm_return.submit()

		for direction, entry in (("Backward", receipt), ("Forward", rm_return)):
			rows = self.get_traced_rows("RM with Batch", batch, direction)
			self.assertEqual(
				[(row["reference_name"], row.get("customer")) for row in rows],
				[(entry.name, sales_order.customer)],
			)

		# a user who cannot read the inward order does not see its customer
		user = create_user("traceability_manufacturing_user@example.com", "Manufacturing User")
		with self.set_user(user.name):
			rows = self.get_traced_rows("RM with Batch", batch, "Backward")
		self.assertEqual(
			[(row["reference_name"], row.get("customer")) for row in rows], [(receipt.name, None)]
		)

	def get_forward_estimates(self, item_code, batch):
		rows = self.get_traced_rows(item_code, batch, "Forward")
		return sorted((row["batch_no"], bool(row["is_estimated"])) for row in rows if row["indent"] == 0)

	def receive_batches(self, item_code, qty, warehouse="Stores - _TC", count=2):
		return [
			self.get_batch(
				make_stock_entry(item_code=item_code, to_warehouse=warehouse, qty=qty, rate=100), 0
			)
			for _ in range(count)
		]

	def test_forward_trace_follows_the_parts_given_back_for_each_disassembled_finished_good(self):
		raw, finished_good = self.make_batch_item("TRSR"), self.make_batch_item("TRSF")
		raw_batches = self.receive_batches(raw, 2)
		work_order = self.make_work_order(finished_good, [(raw, 1)], qty=4)
		fg_batches = [
			self.get_fg_batch(self.make_work_order_entry(work_order, "Manufacture", 2)) for _ in range(2)
		]
		self.make_work_order_entry(work_order, "Disassemble", 3)

		# each Manufacture entry made one finished good batch, so the part each gave back is known
		for fg_batch, raw_batch in zip(fg_batches, raw_batches, strict=True):
			self.assertEqual(self.get_forward_estimates(finished_good, fg_batch), [(raw_batch, False)])

	def test_forward_trace_follows_the_parts_of_finished_goods_taken_apart_on_separate_rows(self):
		raw, finished_good = self.make_batch_item("TRSD"), self.make_batch_item("TRSE")
		raw_batches = self.receive_batches(raw, 2)
		work_order = self.make_work_order(finished_good, [(raw, 1)], qty=4)
		fg_batches = [
			self.get_fg_batch(self.make_work_order_entry(work_order, "Manufacture", 2)) for _ in range(2)
		]
		disassembly = frappe.get_doc(make_work_order_entry(work_order.name, "Disassemble", 3))
		fg_row = next(row for row in disassembly.items if row.is_finished_item)
		fg_row.qty = 2
		disassembly.append("items", dict(fg_row.as_dict(no_default_fields=True), qty=1))
		disassembly.insert().submit()

		# each Manufacture entry made one finished good batch, so the part each gave back is known
		self.assertEqual(self.get_forward_estimates(finished_good, fg_batches[0]), [(raw_batches[0], False)])

	@ERPNextTestSuite.change_settings("Buying Settings", TRANSFERRED_BACKFLUSH)
	def test_forward_trace_marks_finished_goods_sharing_supplied_batches(self):
		raw = self.make_batch_item("TRSS")
		raw_batches = self.receive_batches(raw, 5, warehouse="_Test Warehouse - _TC")
		item = self.make_subcontracted_batch_item("TRSG", raw)
		receipt = self.make_receipt(item, raw, raw_batches=dict.fromkeys(raw_batches, 5))
		fg_batches = self.receive_in_batches(receipt, "TRSG", [6, 4])
		receipt.submit()

		self.assertEqual(
			self.get_forward_estimates(raw, raw_batches[0]), sorted((batch, True) for batch in fg_batches)
		)

	@ERPNextTestSuite.change_settings("Buying Settings", TRANSFERRED_BACKFLUSH)
	def test_forward_trace_of_the_only_supplied_batch_is_exact(self):
		raw = self.make_batch_item("TRSO")
		raw_batch = self.receive_batches(raw, 10, warehouse="_Test Warehouse - _TC", count=1)[0]
		item = self.make_subcontracted_batch_item("TRSP", raw)
		receipt = self.make_receipt(item, raw, raw_batch=raw_batch)
		fg_batches = self.receive_in_batches(receipt, "TRSP", [6, 4])
		receipt.submit()

		# the only supplied batch went into both finished good batches
		self.assertEqual(
			self.get_forward_estimates(raw, raw_batch), sorted((batch, False) for batch in fg_batches)
		)

	@ERPNextTestSuite.change_settings("Manufacturing Settings", {"material_consumption": 1})
	def test_forward_trace_marks_finished_goods_sharing_consumed_batches(self):
		raw, finished_good = self.make_batch_item("TRSC"), self.make_batch_item("TRSM")
		raw_batches = self.receive_batches(raw, 4)
		work_order = self.make_work_order(finished_good, [(raw, 2)], qty=4)
		self.make_work_order_entry(work_order, "Material Consumption for Manufacture", 4)
		fg_batches = [
			self.get_fg_batch(self.make_work_order_entry(work_order, "Manufacture", 2)) for _ in range(2)
		]

		self.assertEqual(
			self.get_forward_estimates(raw, raw_batches[0]), sorted((batch, True) for batch in fg_batches)
		)

	@ERPNextTestSuite.change_settings("Manufacturing Settings", {"material_consumption": 1})
	def test_forward_trace_marks_goods_sharing_direct_and_separate_consumption(self):
		raw, finished_good = self.make_batch_item("TRDS"), self.make_fg_item()
		raw_batches = self.receive_batches(raw, 1)
		work_order = self.make_work_order(finished_good, [(raw, 1)], qty=2)
		self.make_work_order_entry(work_order, "Material Consumption for Manufacture", 1)
		self.make_work_order_entry(work_order, "Manufacture", 2)

		for raw_batch in raw_batches:
			self.assertEqual(self.get_forward_estimates(raw, raw_batch), [(None, True)] * 2)

	@ERPNextTestSuite.change_settings("Manufacturing Settings", {"material_consumption": 1})
	def test_batch_consumed_after_the_finished_goods_does_not_make_them_estimated(self):
		consumption = "Material Consumption for Manufacture"
		_finished_good, raw_batches, fg_batches = self.make_consumption_sequence(
			"TRLT", [consumption, "Manufacture", "Manufacture", consumption]
		)
		raw = frappe.db.get_value("Batch", raw_batches[0], "item")
		self.assertEqual(
			self.get_forward_estimates(raw, raw_batches[0]), sorted((batch, False) for batch in fg_batches)
		)

	@ERPNextTestSuite.change_settings("Buying Settings", TRANSFERRED_BACKFLUSH)
	def test_secondary_rows_of_the_same_item_are_not_estimated(self):
		raw, secondary_item = self.make_batch_item("TRSI"), self.make_batch_item("TRSJ")
		raw_batches = self.receive_batches(raw, 5, warehouse="_Test Warehouse - _TC")
		item = self.make_subcontracted_batch_item("TRSK", raw)
		bom = make_bom(item=item, raw_materials=[raw], do_not_save=True)
		for secondary_item_type in ("Scrap", "By-Product"):
			bom.append(
				"secondary_items",
				{
					"item_code": secondary_item,
					"secondary_item_type": secondary_item_type,
					"qty": 1,
					"stock_qty": 1,
					"valuation_type": "Valuation Rate",
				},
			)
		bom.insert().submit()
		frappe.db.set_value("Item", item, "default_bom", bom.name)
		receipt = self.make_receipt(item, raw, raw_batches=dict.fromkeys(raw_batches, 5))
		receipt.save()
		receipt.get_secondary_items()
		receipt.submit()

		# every supplied batch went into the finished good and into each secondary row
		estimates = self.get_forward_estimates(raw, raw_batches[0])
		self.assertEqual([is_estimated for _, is_estimated in estimates], [False] * 3)

	@ERPNextTestSuite.change_settings("Manufacturing Settings", {"material_consumption": 1})
	def test_finished_good_made_before_the_second_consumption_is_exact(self):
		consumption = "Material Consumption for Manufacture"
		_finished_good, raw_batches, fg_batches = self.make_consumption_sequence(
			"TRLS", [consumption, "Manufacture", consumption, "Manufacture"]
		)
		raw = frappe.db.get_value("Batch", raw_batches[0], "item")
		self.assertEqual(
			self.get_forward_estimates(raw, raw_batches[0]),
			sorted(zip(fg_batches, (False, True), strict=True)),
		)
