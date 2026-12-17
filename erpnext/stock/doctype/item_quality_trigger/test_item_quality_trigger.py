# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt

import itertools

import frappe

from erpnext.stock.doctype.item.test_item import make_item
from erpnext.stock.services.quality_events import BUYING, SELLING, get_event_directions
from erpnext.stock.services.quality_scope import records_for_item
from erpnext.tests.utils import ERPNextTestSuite

TEST_SUPPLIER = "_Test Supplier"
TEST_CUSTOMER = "_Test Customer"


def make_quality_trigger(item_code=None, item_group=None, events=None, **fields):
	"""Add Quality Triggers rows to an Item or Item Group and save it.

	One row per event and per listed warehouse, supplier and customer. A supplier
	goes only on buying rows and a customer only on selling rows."""
	parent = frappe.get_doc("Item Group" if item_group else "Item", item_group or item_code)
	filters = {name: _as_list(fields.pop(name, None) or fields.pop(f"{name}s", None)) for name in FILTERS}

	rows = []
	for event in events or [{"document_type": "Purchase Receipt"}]:
		for warehouse, supplier, customer in itertools.product(*filters.values()):
			document_type = event.get("document_type")
			row = {
				**fields,
				**event,
				"warehouse": warehouse,
				"supplier": supplier if document_type in BUYING else None,
				"customer": customer if document_type in SELLING else None,
			}
			rows.append(parent.append("quality_triggers", row))
	parent.save(ignore_permissions=True)
	return rows


FILTERS = ("warehouse", "supplier", "customer")


def _as_list(value):
	if not value:
		return [None]
	return [value] if isinstance(value, str) else list(value)


def add_trigger_rows(parent_doctype, parent_name, rows):
	parent = frappe.get_doc(parent_doctype, parent_name)
	for row in rows:
		parent.append("quality_triggers", row)
	parent.save(ignore_permissions=True)
	return parent.quality_triggers


def make_test_item(item_group=None):
	item_code = f"_Test QC Trigger Item {frappe.generate_hash(length=8)}"
	properties = {"is_stock_item": 1}
	if item_group:
		properties["item_group"] = item_group
	return make_item(item_code=item_code, properties=properties)


def make_item_group(parent="All Item Groups", is_group=0):
	name = f"_Test QC Group {frappe.generate_hash(length=8)}"
	frappe.get_doc(
		{
			"doctype": "Item Group",
			"item_group_name": name,
			"parent_item_group": parent,
			"is_group": is_group,
		}
	).insert(ignore_permissions=True)
	return name


def make_stock_entry_type(purpose, add_to_transit=0):
	return (
		frappe.get_doc(
			{
				"doctype": "Stock Entry Type",
				"name": f"_Test {purpose} {frappe.generate_hash(length=8)}",
				"purpose": purpose,
				"add_to_transit": add_to_transit,
			}
		)
		.insert(ignore_permissions=True)
		.name
	)


def stock_entry_event(stock_entry_type, direction, action):
	return {
		"document_type": "Stock Entry",
		"stock_entry_type": stock_entry_type,
		"direction": direction,
		"action": action,
	}


class TestItemQualityTrigger(ERPNextTestSuite):
	def add_rows(self, item, *rows):
		return add_trigger_rows("Item", item.name, rows)

	def test_direction_is_locked_per_document(self):
		item = make_test_item()
		(receipt,) = self.add_rows(item, {"document_type": "Purchase Receipt"})
		# Purchase Receipt is inbound-only: direction and action are set for the user
		self.assertEqual(receipt.direction, "Inbound")
		self.assertEqual(receipt.action, "Quarantine")

		self.assertRaises(
			frappe.ValidationError,
			self.add_rows,
			make_test_item(),
			{"document_type": "Purchase Receipt", "direction": "Outbound"},
		)

		# a Delivery Note may inspect the delivery or the customer return
		(delivery,) = self.add_rows(
			make_test_item(), {"document_type": "Delivery Note", "direction": "Outbound"}
		)
		self.assertEqual(delivery.action, "Block")
		self.assertRaises(
			frappe.ValidationError, self.add_rows, make_test_item(), {"document_type": "Delivery Note"}
		)

	def test_direction_is_locked_per_stock_entry_purpose(self):
		item = make_test_item()
		receipt, issue = self.add_rows(
			item,
			{"document_type": "Stock Entry", "stock_entry_type": "Material Receipt"},
			{"document_type": "Stock Entry", "stock_entry_type": "Material Issue"},
		)
		self.assertEqual(receipt.direction, "Inbound")
		self.assertEqual(issue.direction, "Outbound")
		self.assertEqual(issue.action, "Block")

		# a transfer moves both ways, so the direction is the user's choice
		self.assertRaises(
			frappe.ValidationError,
			self.add_rows,
			make_test_item(),
			{"document_type": "Stock Entry", "stock_entry_type": "Material Transfer"},
		)
		(transfer,) = self.add_rows(
			make_test_item(),
			{
				"document_type": "Stock Entry",
				"stock_entry_type": "Material Transfer",
				"direction": "Outbound",
			},
		)
		self.assertEqual(transfer.direction, "Outbound")

	def test_stock_entry_type_is_cleared_on_other_documents(self):
		(row,) = self.add_rows(
			make_test_item(), {"document_type": "Purchase Receipt", "stock_entry_type": "Material Receipt"}
		)
		self.assertIsNone(row.stock_entry_type)

	def test_quarantine_is_refused_on_outbound(self):
		self.assertRaises(
			frappe.ValidationError,
			self.add_rows,
			make_test_item(),
			{"document_type": "Delivery Note", "direction": "Outbound", "action": "Quarantine"},
		)
		# Inbound on a Delivery Note is the customer return, and can be held
		(returned,) = self.add_rows(
			make_test_item(),
			{"document_type": "Delivery Note", "direction": "Inbound", "action": "Quarantine"},
		)
		self.assertEqual(returned.action, "Quarantine")

	def test_goods_inward_note_cannot_quarantine(self):
		self.assertRaises(
			frappe.ValidationError,
			self.add_rows,
			make_test_item(),
			{"document_type": "Goods Inward Note", "action": "Quarantine"},
		)
		(row,) = self.add_rows(make_test_item(), {"document_type": "Goods Inward Note", "action": "Block"})
		self.assertEqual(row.direction, "Inbound")

	def test_quality_warehouse_cannot_scope_a_trigger(self):
		from erpnext.stock.services.test_quality_quarantine import make_qc_store, make_qc_warehouse

		qc = make_qc_warehouse("_Test QC Scope WH")

		# only routing puts stock into a Quality Control Warehouse, so a trigger names the store
		self.assertRaisesRegex(
			frappe.ValidationError,
			"Quality or Rejected",
			self.add_rows,
			make_test_item(),
			{"document_type": "Purchase Receipt", "warehouse": qc},
		)
		self.add_rows(make_test_item(), {"document_type": "Purchase Receipt", "warehouse": make_qc_store(qc)})

	def test_supplier_needs_a_buying_document(self):
		self.assertRaises(
			frappe.ValidationError,
			self.add_rows,
			make_test_item(),
			{"document_type": "Delivery Note", "direction": "Outbound", "supplier": TEST_SUPPLIER},
		)
		(row,) = self.add_rows(
			make_test_item(), {"document_type": "Purchase Receipt", "supplier": TEST_SUPPLIER}
		)
		self.assertEqual(row.supplier, TEST_SUPPLIER)

	def test_customer_needs_a_selling_document(self):
		self.assertRaises(
			frappe.ValidationError,
			self.add_rows,
			make_test_item(),
			{"document_type": "Purchase Receipt", "customer": TEST_CUSTOMER},
		)
		(row,) = self.add_rows(
			make_test_item(),
			{"document_type": "Delivery Note", "direction": "Inbound", "customer": TEST_CUSTOMER},
		)
		self.assertEqual(row.customer, TEST_CUSTOMER)

	def test_overlapping_rows_are_refused(self):
		item = make_test_item()
		make_quality_trigger(
			item_code=item.name, warehouse=["_Test Warehouse - _TC", "_Test Warehouse 1 - _TC"]
		)

		self.assertRaises(
			frappe.ValidationError,
			make_quality_trigger,
			item_code=item.name,
			warehouse="_Test Warehouse 1 - _TC",
		)
		# a blank warehouse matches every warehouse, so it overlaps as well
		self.assertRaises(frappe.ValidationError, make_quality_trigger, item_code=item.name)
		# a different warehouse cannot match the same movement
		make_quality_trigger(item_code=item.name, warehouse="_Test Warehouse 2 - _TC")
		# a condition makes the row its own rule
		(conditional,) = make_quality_trigger(
			item_code=item.name, warehouse="_Test Warehouse - _TC", condition="row.qty > 100"
		)
		self.assertEqual(conditional.condition, "row.qty > 100")

		supplier_item = make_test_item()
		make_quality_trigger(item_code=supplier_item.name, supplier=["_Test Supplier", "_Test Supplier 1"])
		self.assertRaises(
			frappe.ValidationError,
			make_quality_trigger,
			item_code=supplier_item.name,
			supplier="_Test Supplier 1",
		)
		make_quality_trigger(item_code=supplier_item.name, supplier="_Test Supplier 2")

	def test_repeated_row_is_refused(self):
		self.assertRaises(
			frappe.ValidationError,
			self.add_rows,
			make_test_item(),
			{"document_type": "Purchase Receipt"},
			{"document_type": "Purchase Receipt"},
		)

	def test_blank_stock_entry_type_overlaps_every_type(self):
		self.assertRaises(
			frappe.ValidationError,
			self.add_rows,
			make_test_item(),
			{"document_type": "Stock Entry", "direction": "Outbound", "action": "Block"},
			stock_entry_event("Material Transfer", "Outbound", "Block"),
		)

	def test_overlap_is_checked_on_an_item_group(self):
		group = make_item_group()
		add_trigger_rows("Item Group", group, [{"document_type": "Purchase Receipt"}])
		self.assertRaises(
			frappe.ValidationError,
			add_trigger_rows,
			"Item Group",
			group,
			[{"document_type": "Purchase Receipt", "action": "Warn"}],
		)

	def test_condition_must_compile(self):
		self.assertRaises(
			frappe.ValidationError,
			self.add_rows,
			make_test_item(),
			{"document_type": "Purchase Receipt", "condition": "doc.qty >"},
		)
		self.assertRaisesRegex(
			frappe.ValidationError,
			"not available",
			self.add_rows,
			make_test_item(),
			{"document_type": "Purchase Receipt", "condition": "missing_name > 1"},
		)
		(row,) = self.add_rows(
			make_test_item(),
			{"document_type": "Purchase Receipt", "condition": "doc.is_return or row.qty > 100"},
		)
		self.assertTrue(row.condition)

	def test_same_row_warning_for_transfer_block_both_directions(self):
		for purpose in ("Material Transfer", "Material Transfer for Manufacture"):
			with self.subTest(purpose=purpose):
				stock_entry_type = make_stock_entry_type(purpose)
				frappe.clear_messages()
				self.add_rows(
					make_test_item(),
					stock_entry_event(stock_entry_type, "Inbound", "Block"),
					stock_entry_event(stock_entry_type, "Outbound", "Block"),
				)
				messages = [str(message) for message in frappe.message_log]
				self.assertTrue(any("Same Row Inspected Twice" in message for message in messages))
				self.assertTrue(any("Add to Transit" in message for message in messages))

	def test_same_row_warning_with_blank_stock_entry_type(self):
		stock_entry_type = make_stock_entry_type("Material Transfer")
		frappe.clear_messages()
		self.add_rows(
			make_test_item(),
			{"document_type": "Stock Entry", "direction": "Inbound", "action": "Block"},
			stock_entry_event(stock_entry_type, "Outbound", "Block"),
		)
		self.assertTrue(any("Same Row Inspected Twice" in str(m) for m in frappe.message_log))

	def test_no_same_row_warning_for_manufacture_transit_or_warn(self):
		cases = {
			"manufacture": (make_stock_entry_type("Manufacture"), "Block"),
			"add to transit": (make_stock_entry_type("Material Transfer", add_to_transit=1), "Block"),
			"one row warns": (make_stock_entry_type("Material Transfer"), "Warn"),
		}
		for case, (stock_entry_type, outbound_action) in cases.items():
			with self.subTest(case=case):
				frappe.clear_messages()
				self.add_rows(
					make_test_item(),
					stock_entry_event(stock_entry_type, "Inbound", "Block"),
					stock_entry_event(stock_entry_type, "Outbound", outbound_action),
				)
				self.assertFalse(any("Same Row Inspected Twice" in str(m) for m in frappe.message_log))

	def test_custom_stock_entry_type_uses_its_purpose(self):
		stock_entry_type = make_stock_entry_type("Repack")
		# Repack moves both ways: each direction is valid
		outbound, inbound = self.add_rows(
			make_test_item(),
			{"document_type": "Stock Entry", "stock_entry_type": stock_entry_type, "direction": "Outbound"},
			{"document_type": "Stock Entry", "stock_entry_type": stock_entry_type, "direction": "Inbound"},
		)
		self.assertEqual((outbound.direction, inbound.direction), ("Outbound", "Inbound"))

	def test_quality_control_release_cannot_trigger(self):
		self.assertRaises(
			frappe.ValidationError,
			self.add_rows,
			make_test_item(),
			{
				"document_type": "Stock Entry",
				"stock_entry_type": "Quality Control Release",
				"direction": "Inbound",
			},
		)

	def test_missing_quality_warehouse_is_warned(self):
		frappe.clear_messages()
		self.add_rows(
			make_test_item(),
			{"document_type": "Purchase Receipt", "warehouse": "_Test Warehouse 1 - _TC"},
		)
		self.assertTrue(any("No Quality Control Warehouse" in str(m) for m in frappe.message_log))

	def test_records_for_item_are_most_specific_first(self):
		root = make_item_group(is_group=1)
		leaf = make_item_group(parent=root)
		item = make_test_item(item_group=leaf)

		(item_row,) = make_quality_trigger(item_code=item.name)
		plain_leaf, conditional_leaf = add_trigger_rows(
			"Item Group",
			leaf,
			[
				{"document_type": "Delivery Note", "direction": "Outbound"},
				{"document_type": "Purchase Invoice", "condition": "row.qty > 100"},
			],
		)
		(root_row,) = make_quality_trigger(
			item_group=root,
			events=[{"document_type": "Stock Entry", "stock_entry_type": "Material Receipt"}],
		)

		records = records_for_item("Item Quality Trigger", item.name)
		self.assertEqual(
			[record.name for record in records],
			[item_row.name, conditional_leaf.name, plain_leaf.name, root_row.name],
		)
		self.assertEqual(records[0].document_type, "Purchase Receipt")

	def test_describe_names_the_event_and_filters(self):
		(row,) = self.add_rows(
			make_test_item(),
			{
				"document_type": "Purchase Receipt",
				"warehouse": "_Test Warehouse - _TC",
				"supplier": TEST_SUPPLIER,
			},
		)
		self.assertEqual(
			row.describe(),
			f"Purchase Receipt · Inbound · Quarantine · Warehouse: _Test Warehouse - _TC · Supplier: {TEST_SUPPLIER}",
		)

	def test_registry_lists_documents_directions_and_filters(self):
		registry = get_event_directions()
		self.assertIn("Stock Entry", registry["documents"])
		self.assertEqual(registry["directions"]["Purchase Receipt"], ["Inbound"])
		self.assertEqual(registry["directions"]["Delivery Note"], ["Inbound", "Outbound"])
		self.assertEqual(registry["stock_entry_directions"]["Material Receipt"], ["Inbound"])
		self.assertNotIn("Quality Control Release", registry["stock_entry_directions"])
		self.assertTrue(registry["filters"]["Delivery Note"]["customer"])
		self.assertFalse(registry["filters"]["Delivery Note"]["supplier"])
		self.assertTrue(registry["filters"]["Purchase Receipt"]["transfer_type"])
		self.assertFalse(registry["filters"]["Stock Entry"]["supplier"])
