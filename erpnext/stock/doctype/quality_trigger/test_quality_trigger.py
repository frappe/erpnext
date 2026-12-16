# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt

import frappe

from erpnext.stock.doctype.item.test_item import make_item
from erpnext.stock.services.quality_events import get_event_directions
from erpnext.stock.services.quality_scope import records_for_item
from erpnext.tests.utils import ERPNextTestSuite

TEST_SUPPLIER = "_Test Supplier"
TEST_CUSTOMER = "_Test Customer"


def make_quality_trigger(item_code=None, item_group=None, events=None, **fields):
	for singular, plural, child_field in (
		("warehouse", "warehouses", "warehouse"),
		("supplier", "suppliers", "supplier"),
		("customer", "customers", "customer"),
	):
		if singular in fields:
			value = fields.pop(singular)
		elif plural in fields:
			value = fields.pop(plural)
		else:
			continue
		if not value:
			fields[plural] = []
		elif isinstance(value, str):
			fields[plural] = [{child_field: value}]
		else:
			fields[plural] = [{child_field: item} for item in value]
	doc = frappe.get_doc(
		{
			"doctype": "Quality Trigger",
			"apply_on": "Item Group" if item_group else "Item",
			"item_code": item_code,
			"item_group": item_group,
			"events": events or [{"document_type": "Purchase Receipt"}],
			**fields,
		}
	)
	doc.insert(ignore_permissions=True)
	return doc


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


class TestQualityTrigger(ERPNextTestSuite):
	def test_direction_is_locked_per_document(self):
		item = make_test_item()
		trigger = make_quality_trigger(item_code=item.name, events=[{"document_type": "Purchase Receipt"}])
		# Purchase Receipt is inbound-only: direction and action are set for the user
		self.assertEqual(trigger.events[0].direction, "Inbound")
		self.assertEqual(trigger.events[0].action, "Quarantine")
		self.assertEqual(trigger.title, f"{item.name} – Purchase Receipt")

		self.assertRaises(
			frappe.ValidationError,
			make_quality_trigger,
			item_code=item.name,
			events=[{"document_type": "Purchase Receipt", "direction": "Outbound"}],
		)

		# a Delivery Note may inspect the delivery or the customer return
		delivery = make_quality_trigger(
			item_code=item.name,
			events=[{"document_type": "Delivery Note", "direction": "Outbound"}],
		)
		self.assertEqual(delivery.events[0].action, "Block")
		self.assertRaises(
			frappe.ValidationError,
			make_quality_trigger,
			item_code=item.name,
			events=[{"document_type": "Delivery Note"}],
		)

	def test_direction_is_locked_per_stock_entry_purpose(self):
		item = make_test_item()
		receipt = make_quality_trigger(
			item_code=item.name,
			events=[{"document_type": "Stock Entry", "stock_entry_type": "Material Receipt"}],
		)
		self.assertEqual(receipt.events[0].direction, "Inbound")

		issue = make_quality_trigger(
			item_code=item.name,
			events=[{"document_type": "Stock Entry", "stock_entry_type": "Material Issue"}],
		)
		self.assertEqual(issue.events[0].direction, "Outbound")
		self.assertEqual(issue.events[0].action, "Block")

		# a transfer moves both ways, so the direction is the user's choice
		self.assertRaises(
			frappe.ValidationError,
			make_quality_trigger,
			item_code=item.name,
			events=[{"document_type": "Stock Entry", "stock_entry_type": "Material Transfer"}],
		)
		transfer = make_quality_trigger(
			item_code=item.name,
			events=[
				{
					"document_type": "Stock Entry",
					"stock_entry_type": "Material Transfer",
					"direction": "Outbound",
				}
			],
		)
		self.assertEqual(transfer.events[0].direction, "Outbound")

	def test_quarantine_is_refused_on_outbound(self):
		item = make_test_item()
		self.assertRaises(
			frappe.ValidationError,
			make_quality_trigger,
			item_code=item.name,
			events=[{"document_type": "Delivery Note", "direction": "Outbound", "action": "Quarantine"}],
		)
		# Inbound on a Delivery Note is the customer return, and can be held
		returned = make_quality_trigger(
			item_code=item.name,
			events=[{"document_type": "Delivery Note", "direction": "Inbound", "action": "Quarantine"}],
		)
		self.assertEqual(returned.events[0].action, "Quarantine")

	def test_goods_inward_note_cannot_quarantine(self):
		item = make_test_item()
		self.assertRaises(
			frappe.ValidationError,
			make_quality_trigger,
			item_code=item.name,
			events=[{"document_type": "Goods Inward Note", "action": "Quarantine"}],
		)
		trigger = make_quality_trigger(
			item_code=item.name,
			events=[{"document_type": "Goods Inward Note", "action": "Block"}],
		)
		self.assertEqual(trigger.events[0].direction, "Inbound")

	def test_quality_warehouse_cannot_scope_a_trigger(self):
		from erpnext.stock.services.test_quality_quarantine import make_qc_store, make_qc_warehouse

		qc = make_qc_warehouse("_Test QC Scope WH")
		item = make_test_item()

		# only routing puts stock into a Quality Control Warehouse, so a trigger names the store
		self.assertRaisesRegex(
			frappe.ValidationError,
			"Quality or Rejected",
			make_quality_trigger,
			item_code=item.name,
			warehouse=qc,
		)
		make_quality_trigger(item_code=item.name, warehouse=make_qc_store(qc))

	def test_supplier_needs_a_buying_event(self):
		item = make_test_item()
		self.assertRaises(
			frappe.ValidationError,
			make_quality_trigger,
			item_code=item.name,
			supplier=TEST_SUPPLIER,
			events=[{"document_type": "Delivery Note", "direction": "Outbound"}],
		)
		trigger = make_quality_trigger(
			item_code=item.name,
			supplier=TEST_SUPPLIER,
			events=[{"document_type": "Purchase Receipt"}],
		)
		self.assertEqual([row.supplier for row in trigger.suppliers], [TEST_SUPPLIER])

	def test_customer_needs_a_selling_event(self):
		item = make_test_item()
		self.assertRaises(
			frappe.ValidationError,
			make_quality_trigger,
			item_code=item.name,
			customer=TEST_CUSTOMER,
			events=[{"document_type": "Purchase Receipt"}],
		)
		trigger = make_quality_trigger(
			item_code=item.name,
			customer=TEST_CUSTOMER,
			events=[{"document_type": "Delivery Note", "direction": "Inbound"}],
		)
		self.assertEqual([row.customer for row in trigger.customers], [TEST_CUSTOMER])

	def test_quality_warehouse_anywhere_in_the_list_is_refused(self):
		from erpnext.stock.services.test_quality_quarantine import make_qc_store, make_qc_warehouse

		qc = make_qc_warehouse("_Test QC Scope List WH")
		item = make_test_item()
		self.assertRaisesRegex(
			frappe.ValidationError,
			"Quality or Rejected",
			make_quality_trigger,
			item_code=item.name,
			warehouse=[make_qc_store(qc), qc],
		)

	def test_overlapping_filter_lists_are_duplicates(self):
		item = make_test_item()
		make_quality_trigger(
			item_code=item.name,
			warehouse=["_Test Warehouse - _TC", "_Test Warehouse 1 - _TC"],
		)

		self.assertRaises(
			frappe.ValidationError,
			make_quality_trigger,
			item_code=item.name,
			warehouse=["_Test Warehouse 1 - _TC", "_Test Warehouse 2 - _TC"],
		)
		# a disjoint list cannot match the same movement
		make_quality_trigger(item_code=item.name, warehouse=["_Test Warehouse 2 - _TC"])

		supplier_item = make_test_item()
		make_quality_trigger(
			item_code=supplier_item.name,
			supplier=["_Test Supplier", "_Test Supplier 1"],
		)
		self.assertRaises(
			frappe.ValidationError,
			make_quality_trigger,
			item_code=supplier_item.name,
			supplier=["_Test Supplier 1", "_Test Supplier 2"],
		)
		make_quality_trigger(item_code=supplier_item.name, supplier=["_Test Supplier 2"])

	def test_duplicate_trigger_is_refused(self):
		item = make_test_item()
		make_quality_trigger(
			item_code=item.name,
			warehouse="_Test Warehouse - _TC",
			events=[{"document_type": "Purchase Receipt"}],
		)

		self.assertRaises(
			frappe.ValidationError,
			make_quality_trigger,
			item_code=item.name,
			warehouse="_Test Warehouse - _TC",
			events=[{"document_type": "Purchase Receipt"}],
		)

		# a condition makes the trigger its own rule
		conditional = make_quality_trigger(
			item_code=item.name,
			warehouse="_Test Warehouse - _TC",
			condition="row.qty > 100",
			events=[{"document_type": "Purchase Receipt"}],
		)
		self.assertEqual(conditional.condition, "row.qty > 100")

		# a different warehouse cannot match the same movement
		make_quality_trigger(
			item_code=item.name,
			warehouse="_Test Warehouse 1 - _TC",
			events=[{"document_type": "Purchase Receipt"}],
		)

	def test_blank_stock_entry_type_overlaps_every_type(self):
		item = make_test_item()
		make_quality_trigger(
			item_code=item.name,
			events=[{"document_type": "Stock Entry", "direction": "Outbound", "action": "Block"}],
		)

		self.assertRaises(
			frappe.ValidationError,
			make_quality_trigger,
			item_code=item.name,
			events=[
				{
					"document_type": "Stock Entry",
					"stock_entry_type": "Material Transfer",
					"direction": "Outbound",
					"action": "Block",
				}
			],
		)

	def test_repeated_event_in_one_trigger_is_refused(self):
		item = make_test_item()
		self.assertRaises(
			frappe.ValidationError,
			make_quality_trigger,
			item_code=item.name,
			events=[{"document_type": "Purchase Receipt"}, {"document_type": "Purchase Receipt"}],
		)

	def test_condition_must_compile(self):
		item = make_test_item()
		self.assertRaises(
			frappe.ValidationError,
			make_quality_trigger,
			item_code=item.name,
			condition="doc.qty >",
		)
		self.assertRaisesRegex(
			frappe.ValidationError,
			"not available",
			make_quality_trigger,
			item_code=item.name,
			condition="missing_name > 1",
		)
		trigger = make_quality_trigger(item_code=item.name, condition="doc.is_return or row.qty > 100")
		self.assertTrue(trigger.condition)

	def test_same_row_warning_for_transfer_block_both_directions(self):
		item = make_test_item()
		for purpose in ("Material Transfer", "Material Transfer for Manufacture"):
			with self.subTest(purpose=purpose):
				stock_entry_type = make_stock_entry_type(purpose)
				frappe.clear_messages()
				make_quality_trigger(
					item_code=item.name,
					events=[
						{
							"document_type": "Stock Entry",
							"stock_entry_type": stock_entry_type,
							"direction": "Inbound",
							"action": "Block",
						},
						{
							"document_type": "Stock Entry",
							"stock_entry_type": stock_entry_type,
							"direction": "Outbound",
							"action": "Block",
						},
					],
				)
				messages = [str(message) for message in frappe.message_log]
				self.assertTrue(any("Same Row Inspected Twice" in message for message in messages))
				self.assertTrue(any("Add to Transit" in message for message in messages))

	def test_same_row_warning_with_blank_stock_entry_type(self):
		item = make_test_item()
		stock_entry_type = make_stock_entry_type("Material Transfer")
		frappe.clear_messages()
		make_quality_trigger(
			item_code=item.name,
			events=[
				{
					"document_type": "Stock Entry",
					"direction": "Inbound",
					"action": "Block",
				},
				{
					"document_type": "Stock Entry",
					"stock_entry_type": stock_entry_type,
					"direction": "Outbound",
					"action": "Block",
				},
			],
		)
		self.assertTrue(any("Same Row Inspected Twice" in str(m) for m in frappe.message_log))

	def test_no_same_row_warning_for_manufacture(self):
		item = make_test_item()
		stock_entry_type = make_stock_entry_type("Manufacture")
		frappe.clear_messages()
		make_quality_trigger(
			item_code=item.name,
			events=[
				{
					"document_type": "Stock Entry",
					"stock_entry_type": stock_entry_type,
					"direction": "Inbound",
					"action": "Block",
				},
				{
					"document_type": "Stock Entry",
					"stock_entry_type": stock_entry_type,
					"direction": "Outbound",
					"action": "Block",
				},
			],
		)
		self.assertFalse(any("Same Row Inspected Twice" in str(m) for m in frappe.message_log))

	def test_no_same_row_warning_with_add_to_transit(self):
		item = make_test_item()
		stock_entry_type = make_stock_entry_type("Material Transfer", add_to_transit=1)
		frappe.clear_messages()
		make_quality_trigger(
			item_code=item.name,
			events=[
				{
					"document_type": "Stock Entry",
					"stock_entry_type": stock_entry_type,
					"direction": "Inbound",
					"action": "Block",
				},
				{
					"document_type": "Stock Entry",
					"stock_entry_type": stock_entry_type,
					"direction": "Outbound",
					"action": "Block",
				},
			],
		)
		self.assertFalse(any("Same Row Inspected Twice" in str(m) for m in frappe.message_log))

	def test_no_same_row_warning_when_one_event_warns(self):
		item = make_test_item()
		stock_entry_type = make_stock_entry_type("Material Transfer")
		frappe.clear_messages()
		make_quality_trigger(
			item_code=item.name,
			events=[
				{
					"document_type": "Stock Entry",
					"stock_entry_type": stock_entry_type,
					"direction": "Inbound",
					"action": "Block",
				},
				{
					"document_type": "Stock Entry",
					"stock_entry_type": stock_entry_type,
					"direction": "Outbound",
					"action": "Warn",
				},
			],
		)
		self.assertFalse(any("Same Row Inspected Twice" in str(m) for m in frappe.message_log))

	def test_custom_stock_entry_type_uses_its_purpose(self):
		item = make_test_item()
		stock_entry_type = make_stock_entry_type("Repack")
		trigger = make_quality_trigger(
			item_code=item.name,
			events=[
				{
					"document_type": "Stock Entry",
					"stock_entry_type": stock_entry_type,
					"direction": "Outbound",
				}
			],
		)
		self.assertEqual(trigger.events[0].direction, "Outbound")

		# Repack moves both ways: the opposite direction is valid as well
		make_quality_trigger(
			item_code=item.name,
			events=[
				{
					"document_type": "Stock Entry",
					"stock_entry_type": stock_entry_type,
					"direction": "Inbound",
				}
			],
		)

	def test_quality_control_release_cannot_trigger(self):
		item = make_test_item()
		self.assertRaises(
			frappe.ValidationError,
			make_quality_trigger,
			item_code=item.name,
			events=[
				{
					"document_type": "Stock Entry",
					"stock_entry_type": "Quality Control Release",
					"direction": "Inbound",
				}
			],
		)

	def test_records_for_item_are_most_specific_first(self):
		root = make_item_group(is_group=1)
		leaf = make_item_group(parent=root)
		item = make_test_item(item_group=leaf)

		item_record = make_quality_trigger(
			item_code=item.name, events=[{"document_type": "Purchase Receipt"}]
		)
		plain_leaf = make_quality_trigger(
			item_group=leaf,
			events=[{"document_type": "Delivery Note", "direction": "Outbound"}],
		)
		conditional_leaf = make_quality_trigger(
			item_group=leaf,
			condition="row.qty > 100",
			events=[{"document_type": "Purchase Invoice"}],
		)
		root_record = make_quality_trigger(
			item_group=root,
			events=[{"document_type": "Stock Entry", "stock_entry_type": "Material Receipt"}],
		)

		records = records_for_item("Quality Trigger", item.name)
		self.assertEqual(
			[record.name for record in records],
			[item_record.name, conditional_leaf.name, plain_leaf.name, root_record.name],
		)
		# the child rows travel with the record
		self.assertEqual(records[0].events[0].document_type, "Purchase Receipt")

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
