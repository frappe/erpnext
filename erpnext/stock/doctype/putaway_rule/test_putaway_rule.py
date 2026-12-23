# Copyright (c) 2020, Frappe Technologies Pvt. Ltd. and Contributors
# See license.txt

import frappe
from frappe.tests.utils import FrappeTestCase, change_settings

from erpnext.stock.doctype.batch.test_batch import make_new_batch
from erpnext.stock.doctype.item.test_item import make_item
from erpnext.stock.doctype.purchase_receipt.test_purchase_receipt import make_purchase_receipt
from erpnext.stock.doctype.serial_and_batch_bundle.test_serial_and_batch_bundle import (
	get_batch_from_bundle,
	get_serial_nos_from_bundle,
)
from erpnext.stock.doctype.stock_entry.test_stock_entry import make_stock_entry
from erpnext.stock.doctype.warehouse.test_warehouse import create_warehouse
from erpnext.stock.get_item_details import get_conversion_factor


class TestPutawayRule(FrappeTestCase):
	def setUp(self):
		if not frappe.db.exists("Item", "_Rice"):
			make_item(
				"_Rice", {"is_stock_item": 1, "has_batch_no": 1, "create_new_batch": 1, "stock_uom": "Kg"}
			)

		if not frappe.db.exists("Warehouse", {"warehouse_name": "Rack 1"}):
			create_warehouse("Rack 1")
		if not frappe.db.exists("Warehouse", {"warehouse_name": "Rack 2"}):
			create_warehouse("Rack 2")

		self.warehouse_1 = frappe.db.get_value("Warehouse", {"warehouse_name": "Rack 1"})
		self.warehouse_2 = frappe.db.get_value("Warehouse", {"warehouse_name": "Rack 2"})

		if not frappe.db.exists("UOM", "Bag"):
			new_uom = frappe.new_doc("UOM")
			new_uom.uom_name = "Bag"
			new_uom.save()

	def tearDown(self):
		frappe.db.rollback()

	def assertUnchangedItemsOnResave(self, doc):
		"""Check if same items remain even after reapplication of rules.

		This is required since some business logic like subcontracting
		depends on `name` of items to be same if item isn't changed.
		"""
		doc.reload()
		old_items = {d.name for d in doc.items}
		doc.save()
		new_items = {d.name for d in doc.items}
		self.assertSetEqual(old_items, new_items)

	def test_putaway_rule_resolves_a_missing_conversion_factor(self):
		from erpnext.stock.doctype.putaway_rule.putaway_rule import apply_putaway_rule

		item_code = make_item(
			properties={
				"is_stock_item": 1,
				"stock_uom": "Nos",
				"uoms": [{"uom": "Box", "conversion_factor": 10}],
			}
		).name
		create_putaway_rule(item_code=item_code, warehouse=self.warehouse_1, capacity=100)

		rows = apply_putaway_rule(
			"Purchase Receipt",
			[{"item_code": item_code, "qty": 2, "uom": "Box", "warehouse": "_Test Warehouse - _TC"}],
			"_Test Company",
			sync="true",
		)

		self.assertEqual([(row.qty, row.stock_qty) for row in rows], [(2, 20)])

	def test_putaway_rules_priority(self):
		"""Test if rule is applied by priority, irrespective of free space."""
		rule_1 = create_putaway_rule(item_code="_Rice", warehouse=self.warehouse_1, capacity=200, uom="Kg")
		rule_2 = create_putaway_rule(
			item_code="_Rice", warehouse=self.warehouse_2, capacity=300, uom="Kg", priority=2
		)

		pr = make_purchase_receipt(item_code="_Rice", qty=300, apply_putaway_rule=1, do_not_submit=1)
		self.assertEqual(len(pr.items), 2)
		self.assertEqual(pr.items[0].qty, 200)
		self.assertEqual(pr.items[0].warehouse, self.warehouse_1)
		self.assertEqual(pr.items[1].qty, 100)
		self.assertEqual(pr.items[1].warehouse, self.warehouse_2)

		self.assertUnchangedItemsOnResave(pr)

		pr.delete()
		rule_1.delete()
		rule_2.delete()

	def test_putaway_rules_with_same_priority(self):
		"""Test if rule with more free space is applied,
		among two rules with same priority and capacity."""
		rule_1 = create_putaway_rule(item_code="_Rice", warehouse=self.warehouse_1, capacity=500, uom="Kg")
		rule_2 = create_putaway_rule(item_code="_Rice", warehouse=self.warehouse_2, capacity=500, uom="Kg")

		# out of 500 kg capacity, occupy 100 kg in warehouse_1
		stock_receipt = make_stock_entry(item_code="_Rice", target=self.warehouse_1, qty=100, basic_rate=50)

		pr = make_purchase_receipt(item_code="_Rice", qty=700, apply_putaway_rule=1, do_not_submit=1)
		self.assertEqual(len(pr.items), 2)
		self.assertEqual(pr.items[0].qty, 500)
		# warehouse_2 has 500 kg free space, it is given priority
		self.assertEqual(pr.items[0].warehouse, self.warehouse_2)
		self.assertEqual(pr.items[1].qty, 200)
		# warehouse_1 has 400 kg free space, it is given less priority
		self.assertEqual(pr.items[1].warehouse, self.warehouse_1)

		stock_receipt.cancel()
		pr.delete()
		rule_1.delete()
		rule_2.delete()

	def test_putaway_rules_with_insufficient_capacity(self):
		"""Test if qty exceeding capacity, is handled."""
		rule_1 = create_putaway_rule(item_code="_Rice", warehouse=self.warehouse_1, capacity=100, uom="Kg")
		rule_2 = create_putaway_rule(item_code="_Rice", warehouse=self.warehouse_2, capacity=200, uom="Kg")

		pr = make_purchase_receipt(item_code="_Rice", qty=350, apply_putaway_rule=1, do_not_submit=1)
		self.assertEqual(len(pr.items), 2)
		self.assertEqual(pr.items[0].qty, 200)
		self.assertEqual(pr.items[0].warehouse, self.warehouse_2)
		self.assertEqual(pr.items[1].qty, 100)
		self.assertEqual(pr.items[1].warehouse, self.warehouse_1)
		# total 300 assigned, 50 unassigned

		pr.delete()
		rule_1.delete()
		rule_2.delete()

	def test_putaway_rules_multi_uom(self):
		"""Test rules applied on uom other than stock uom."""
		item = frappe.get_doc("Item", "_Rice")
		if not frappe.db.get_value("UOM Conversion Detail", {"parent": "_Rice", "uom": "Bag"}):
			item.append("uoms", {"uom": "Bag", "conversion_factor": 1000})
			item.save()

		rule_1 = create_putaway_rule(item_code="_Rice", warehouse=self.warehouse_1, capacity=3, uom="Bag")
		self.assertEqual(rule_1.stock_capacity, 3000)
		rule_2 = create_putaway_rule(item_code="_Rice", warehouse=self.warehouse_2, capacity=4, uom="Bag")
		self.assertEqual(rule_2.stock_capacity, 4000)

		# populate 'Rack 1' with 1 Bag, making the free space 2 Bags
		stock_receipt = make_stock_entry(item_code="_Rice", target=self.warehouse_1, qty=1000, basic_rate=50)

		pr = make_purchase_receipt(
			item_code="_Rice",
			qty=6,
			uom="Bag",
			stock_uom="Kg",
			conversion_factor=1000,
			apply_putaway_rule=1,
			do_not_submit=1,
		)
		self.assertEqual(len(pr.items), 2)
		self.assertEqual(pr.items[0].qty, 4)
		self.assertEqual(pr.items[0].warehouse, self.warehouse_2)
		self.assertEqual(pr.items[1].qty, 2)
		self.assertEqual(pr.items[1].warehouse, self.warehouse_1)

		stock_receipt.cancel()
		pr.delete()
		rule_1.delete()
		rule_2.delete()

	def test_putaway_rules_multi_uom_whole_uom(self):
		"""Test if whole UOMs are handled."""
		item = frappe.get_doc("Item", "_Rice")
		if not frappe.db.get_value("UOM Conversion Detail", {"parent": "_Rice", "uom": "Bag"}):
			item.append("uoms", {"uom": "Bag", "conversion_factor": 1000})
			item.save()

		frappe.db.set_value("UOM", "Bag", "must_be_whole_number", 1)

		# Putaway Rule in different UOM
		rule_1 = create_putaway_rule(item_code="_Rice", warehouse=self.warehouse_1, capacity=1, uom="Bag")
		self.assertEqual(rule_1.stock_capacity, 1000)
		# Putaway Rule in Stock UOM
		rule_2 = create_putaway_rule(item_code="_Rice", warehouse=self.warehouse_2, capacity=500)
		self.assertEqual(rule_2.stock_capacity, 500)
		# total capacity is 1500 Kg

		pr = make_purchase_receipt(
			item_code="_Rice",
			qty=2,
			uom="Bag",
			stock_uom="Kg",
			conversion_factor=1000,
			apply_putaway_rule=1,
			do_not_submit=1,
		)
		self.assertEqual(len(pr.items), 1)
		self.assertEqual(pr.items[0].qty, 1)
		self.assertEqual(pr.items[0].warehouse, self.warehouse_1)
		# leftover space was for 500 kg (0.5 Bag)
		# Since Bag is a whole UOM, 1(out of 2) Bag will be unassigned

		self.assertUnchangedItemsOnResave(pr)

		pr.delete()
		rule_1.delete()
		rule_2.delete()

	def test_putaway_rules_skip_undersized_whole_uom_rule(self):
		item = frappe.get_doc("Item", "_Rice")
		if not frappe.db.get_value("UOM Conversion Detail", {"parent": item.name, "uom": "Bag"}):
			item.append("uoms", {"uom": "Bag", "conversion_factor": 1000})
			item.save()

		frappe.db.set_value("UOM", "Bag", "must_be_whole_number", 1)
		rule_1 = create_putaway_rule(
			item_code=item.name, warehouse=self.warehouse_1, capacity=500, uom="Kg", priority=1
		)
		rule_2 = create_putaway_rule(
			item_code=item.name, warehouse=self.warehouse_2, capacity=2000, uom="Kg", priority=2
		)

		pr = make_purchase_receipt(
			item_code=item.name,
			qty=2,
			uom="Bag",
			stock_uom="Kg",
			conversion_factor=1000,
			apply_putaway_rule=1,
			do_not_submit=1,
		)

		self.assertEqual(len(pr.items), 1)
		self.assertEqual(pr.items[0].warehouse, self.warehouse_2)
		self.assertEqual(pr.items[0].putaway_rule, rule_2.name)
		self.assertEqual(pr.items[0].qty, 2)
		self.assertEqual(pr.items[0].stock_qty, 2000)

		pr.delete()
		rule_1.delete()
		rule_2.delete()

	def test_putaway_rules_with_reoccurring_item(self):
		"""Test rules on same item entered multiple times with different rate."""
		rule_1 = create_putaway_rule(item_code="_Rice", warehouse=self.warehouse_1, capacity=200, uom="Kg")
		# total capacity is 200 Kg

		pr = make_purchase_receipt(item_code="_Rice", qty=100, apply_putaway_rule=1, do_not_submit=1)
		pr.append(
			"items",
			{
				"item_code": "_Rice",
				"warehouse": "_Test Warehouse - _TC",
				"qty": 200,
				"uom": "Kg",
				"stock_uom": "Kg",
				"stock_qty": 200,
				"received_qty": 200,
				"rate": 100,
				"conversion_factor": 1.0,
			},
		)  # same item entered again in PR but with different rate
		pr.save()
		self.assertEqual(len(pr.items), 2)
		self.assertEqual(pr.items[0].qty, 100)
		self.assertEqual(pr.items[0].warehouse, self.warehouse_1)
		self.assertEqual(pr.items[0].putaway_rule, rule_1.name)
		# same rule applied to second item row
		# with previous assignment considered
		self.assertEqual(pr.items[1].qty, 100)  # 100 unassigned in second row from 200
		self.assertEqual(pr.items[1].warehouse, self.warehouse_1)
		self.assertEqual(pr.items[1].putaway_rule, rule_1.name)

		self.assertUnchangedItemsOnResave(pr)

		pr.delete()
		rule_1.delete()

	def test_validate_over_receipt_in_warehouse(self):
		"""Test if overreceipt is blocked in the presence of putaway rules."""
		rule_1 = create_putaway_rule(item_code="_Rice", warehouse=self.warehouse_1, capacity=200, uom="Kg")

		pr = make_purchase_receipt(item_code="_Rice", qty=300, apply_putaway_rule=1, do_not_submit=1)
		self.assertEqual(len(pr.items), 1)
		self.assertEqual(pr.items[0].qty, 200)  # 100 is unassigned fro 300 Kg
		self.assertEqual(pr.items[0].warehouse, self.warehouse_1)
		self.assertEqual(pr.items[0].putaway_rule, rule_1.name)

		# force overreceipt and disable apply putaway rule in PR
		pr.items[0].qty = 300
		pr.items[0].stock_qty = 300
		pr.apply_putaway_rule = 0
		self.assertRaises(frappe.ValidationError, pr.save)

		pr.delete()
		rule_1.delete()

	def test_sales_return_over_capacity_is_refused(self):
		from erpnext.accounts.doctype.sales_invoice.test_sales_invoice import create_sales_invoice
		from erpnext.controllers.sales_and_purchase_return import make_return_doc
		from erpnext.stock.doctype.delivery_note.test_delivery_note import create_delivery_note

		item = make_item(properties={"is_stock_item": 1}).name
		make_stock_entry(item_code=item, target=self.warehouse_1, qty=20, basic_rate=100)
		args = {"item_code": item, "warehouse": self.warehouse_1, "qty": 5}
		vouchers = [create_delivery_note(**args), create_sales_invoice(**args, update_stock=1)]
		create_putaway_rule(item_code=item, warehouse=self.warehouse_1, capacity=13)  # 10 in stock

		for voucher in vouchers:
			sales_return = make_return_doc(voucher.doctype, voucher.name)
			self.assertRaisesRegex(
				frappe.ValidationError, "is being received into Warehouse", sales_return.save
			)

			sales_return = make_return_doc(voucher.doctype, voucher.name)
			sales_return.items[0].qty = -1
			sales_return.submit()

	def test_return_of_a_product_bundle_over_capacity_is_refused(self):
		from erpnext.controllers.sales_and_purchase_return import make_return_doc
		from erpnext.selling.doctype.product_bundle.test_product_bundle import make_product_bundle
		from erpnext.stock.doctype.delivery_note.test_delivery_note import create_delivery_note

		component = make_item(properties={"is_stock_item": 1}).name
		bundle = make_item(properties={"is_stock_item": 0}).name
		make_product_bundle(bundle, [component], qty=2)
		make_stock_entry(item_code=component, target=self.warehouse_1, qty=10, basic_rate=100)
		delivery_note = create_delivery_note(item_code=bundle, warehouse=self.warehouse_1, qty=3)
		create_putaway_rule(item_code=component, warehouse=self.warehouse_1, capacity=9)  # 4 in stock

		delivery_return = make_return_doc("Delivery Note", delivery_note.name)
		self.assertRaisesRegex(
			frappe.ValidationError, "is being received into Warehouse", delivery_return.submit
		)

	def test_internal_transfer_over_capacity_is_refused(self):
		from erpnext.selling.doctype.customer.test_customer import create_internal_customer
		from erpnext.stock.doctype.delivery_note.test_delivery_note import create_delivery_note

		item = make_item(properties={"is_stock_item": 1}).name
		make_stock_entry(item_code=item, target=self.warehouse_1, qty=5, basic_rate=100)
		create_putaway_rule(item_code=item, warehouse=self.warehouse_2, capacity=4)
		delivery_note = create_delivery_note(
			item_code=item,
			customer=create_internal_customer(represents_company="_Test Company"),
			warehouse=self.warehouse_1,
			target_warehouse=self.warehouse_2,
			qty=5,
			do_not_save=1,
		)
		self.assertRaisesRegex(frappe.ValidationError, "is being received into Warehouse", delivery_note.save)

	def test_rejected_qty_over_capacity_is_refused(self):
		item = make_item(properties={"is_stock_item": 1}).name
		create_putaway_rule(item_code=item, warehouse=self.warehouse_1, capacity=4)
		args = {"item_code": item, "qty": 1, "rejected_warehouse": self.warehouse_1, "do_not_save": 1}

		receipt = make_purchase_receipt(**args, rejected_qty=5)
		self.assertRaisesRegex(frappe.ValidationError, "is being received into Warehouse", receipt.save)

		make_purchase_receipt(**args, rejected_qty=4).submit()

	def test_stock_moved_within_a_full_warehouse_is_allowed(self):
		item = make_item(properties={"is_stock_item": 1}).name
		make_stock_entry(item_code=item, target=self.warehouse_1, qty=10, basic_rate=100)
		create_putaway_rule(item_code=item, warehouse=self.warehouse_1, capacity=10)

		# as Split Batch does
		repack = make_stock_entry(
			item_code=item, source=self.warehouse_1, qty=4, purpose="Repack", do_not_save=1
		)
		repack.append("items", {"item_code": item, "t_warehouse": self.warehouse_1, "qty": 4})
		repack.submit()

	def test_reconciliation_counts_only_the_stock_it_adds(self):
		from erpnext.stock.doctype.stock_reconciliation.test_stock_reconciliation import (
			create_stock_reconciliation,
		)

		item = make_item(
			properties={"is_stock_item": 1, "has_batch_no": 1, "create_new_batch": 1, "stock_uom": "Kg"}
		).name
		batches = [
			get_batch_from_bundle(
				make_stock_entry(item_code=item, target=self.warehouse_1, qty=qty, basic_rate=100)
				.items[0]
				.serial_and_batch_bundle
			)
			for qty in (10, 5)
		]
		create_putaway_rule(item_code=item, warehouse=self.warehouse_1, capacity=16, uom="Kg")
		args = {
			"item_code": item,
			"warehouse": self.warehouse_1,
			"batch_no": batches[1],
			"rate": 100,
			"use_serial_batch_fields": 1,
			"reconcile_all_serial_batch": 0,
			"do_not_save": 1,
		}

		# the other batch holds 10 of the 16
		reconciliation = create_stock_reconciliation(**args, qty=7)
		self.assertRaisesRegex(
			frappe.ValidationError, "is being received into Warehouse", reconciliation.save
		)

		create_stock_reconciliation(**args, qty=6).submit()

		# a warehouse over its capacity can still be corrected downwards
		frappe.db.set_value("Putaway Rule", {"item_code": item}, "stock_capacity", 3)
		create_stock_reconciliation(**args, qty=4).submit()

	def test_putaway_rule_on_stock_entry_material_transfer(self):
		"""Test if source warehouse is considered while applying rules."""
		rule_1 = create_putaway_rule(
			item_code="_Rice", warehouse=self.warehouse_1, capacity=200, uom="Kg"
		)  # higher priority
		rule_2 = create_putaway_rule(
			item_code="_Rice", warehouse=self.warehouse_2, capacity=100, uom="Kg", priority=2
		)

		stock_entry = make_stock_entry(
			item_code="_Rice",
			source=self.warehouse_1,
			qty=200,
			target="_Test Warehouse - _TC",
			purpose="Material Transfer",
			apply_putaway_rule=1,
			do_not_submit=1,
		)

		stock_entry_item = stock_entry.get("items")[0]

		# since source warehouse is Rack 1, rule 1 (for Rack 1) will be avoided
		# even though it has more free space and higher priority
		self.assertEqual(stock_entry_item.t_warehouse, self.warehouse_2)
		self.assertEqual(stock_entry_item.qty, 100)  # unassigned 100 out of 200 Kg
		self.assertEqual(stock_entry_item.putaway_rule, rule_2.name)

		self.assertUnchangedItemsOnResave(stock_entry)

		stock_entry.delete()
		rule_1.delete()
		rule_2.delete()

	def test_putaway_rule_on_stock_entry_material_transfer_reoccuring_item(self):
		"""Test if reoccuring item is correctly considered."""
		rule_1 = create_putaway_rule(item_code="_Rice", warehouse=self.warehouse_1, capacity=300, uom="Kg")
		rule_2 = create_putaway_rule(
			item_code="_Rice", warehouse=self.warehouse_2, capacity=600, uom="Kg", priority=2
		)

		# create SE with first row having source warehouse as Rack 2
		stock_entry = make_stock_entry(
			item_code="_Rice",
			source=self.warehouse_2,
			qty=200,
			target="_Test Warehouse - _TC",
			purpose="Material Transfer",
			apply_putaway_rule=1,
			do_not_submit=1,
		)

		# Add rows with source warehouse as Rack 1
		stock_entry.extend(
			"items",
			[
				{
					"item_code": "_Rice",
					"s_warehouse": self.warehouse_1,
					"t_warehouse": "_Test Warehouse - _TC",
					"qty": 100,
					"basic_rate": 50,
					"conversion_factor": 1.0,
					"transfer_qty": 100,
				},
				{
					"item_code": "_Rice",
					"s_warehouse": self.warehouse_1,
					"t_warehouse": "_Test Warehouse - _TC",
					"qty": 200,
					"basic_rate": 60,
					"conversion_factor": 1.0,
					"transfer_qty": 200,
				},
			],
		)

		stock_entry.save()

		# since source warehouse was Rack 2, exclude rule_2
		self.assertEqual(stock_entry.items[0].t_warehouse, self.warehouse_1)
		self.assertEqual(stock_entry.items[0].qty, 200)
		self.assertEqual(stock_entry.items[0].putaway_rule, rule_1.name)

		# since source warehouse was Rack 1, exclude rule_1 even though it has
		# higher priority
		self.assertEqual(stock_entry.items[1].t_warehouse, self.warehouse_2)
		self.assertEqual(stock_entry.items[1].qty, 100)
		self.assertEqual(stock_entry.items[1].putaway_rule, rule_2.name)

		self.assertEqual(stock_entry.items[2].t_warehouse, self.warehouse_2)
		self.assertEqual(stock_entry.items[2].qty, 200)
		self.assertEqual(stock_entry.items[2].putaway_rule, rule_2.name)

		self.assertUnchangedItemsOnResave(stock_entry)

		stock_entry.delete()
		rule_1.delete()
		rule_2.delete()

	def test_putaway_rule_on_stock_entry_material_transfer_batch_serial_item(self):
		"""Test if batch and serial items are split correctly."""
		if not frappe.db.exists("Item", "Water Bottle"):
			make_item(
				"Water Bottle",
				{
					"is_stock_item": 1,
					"has_batch_no": 1,
					"create_new_batch": 1,
					"has_serial_no": 1,
					"serial_no_series": "BOTTL-.####",
					"stock_uom": "Nos",
				},
			)

		rule_1 = create_putaway_rule(
			item_code="Water Bottle", warehouse=self.warehouse_1, capacity=3, uom="Nos"
		)
		rule_2 = create_putaway_rule(
			item_code="Water Bottle", warehouse=self.warehouse_2, capacity=2, uom="Nos"
		)

		make_new_batch(batch_id="BOTTL-BATCH-1", item_code="Water Bottle")

		pr = make_purchase_receipt(item_code="Water Bottle", qty=5, do_not_submit=1)
		pr.save()
		pr.submit()
		pr.load_from_db()

		batch_no = get_batch_from_bundle(pr.items[0].serial_and_batch_bundle)
		serial_nos = get_serial_nos_from_bundle(pr.items[0].serial_and_batch_bundle)

		stock_entry = make_stock_entry(
			item_code="Water Bottle",
			source="_Test Warehouse - _TC",
			qty=5,
			serial_no=serial_nos,
			target="Finished Goods - _TC",
			purpose="Material Transfer",
			apply_putaway_rule=1,
			do_not_save=1,
		)
		stock_entry.submit()
		stock_entry.load_from_db()

		self.assertEqual(stock_entry.items[0].t_warehouse, self.warehouse_1)
		self.assertEqual(stock_entry.items[0].qty, 3)
		self.assertEqual(stock_entry.items[0].putaway_rule, rule_1.name)
		self.assertEqual(
			get_serial_nos_from_bundle(stock_entry.items[0].serial_and_batch_bundle), serial_nos[0:3]
		)
		self.assertEqual(get_batch_from_bundle(stock_entry.items[0].serial_and_batch_bundle), batch_no)

		self.assertEqual(stock_entry.items[1].t_warehouse, self.warehouse_2)
		self.assertEqual(stock_entry.items[1].qty, 2)
		self.assertEqual(stock_entry.items[1].putaway_rule, rule_2.name)
		self.assertEqual(
			get_serial_nos_from_bundle(stock_entry.items[1].serial_and_batch_bundle), serial_nos[3:5]
		)
		self.assertEqual(get_batch_from_bundle(stock_entry.items[1].serial_and_batch_bundle), batch_no)

		self.assertUnchangedItemsOnResave(stock_entry)

		stock_entry.load_from_db()
		stock_entry.cancel()

		rivs = frappe.get_all("Repost Item Valuation", filters={"voucher_no": stock_entry.name})
		for row in rivs:
			riv_doc = frappe.get_doc("Repost Item Valuation", row.name)
			riv_doc.cancel()
			riv_doc.delete()

		frappe.db.set_single_value("Accounts Settings", "delete_linked_ledger_entries", 1)

		stock_entry.delete()
		pr.cancel()
		rule_1.delete()
		rule_2.delete()

	def test_putaway_rule_on_stock_entry_material_receipt(self):
		"""Test if rules are applied in Stock Entry of type Receipt."""
		rule_1 = create_putaway_rule(
			item_code="_Rice", warehouse=self.warehouse_1, capacity=200, uom="Kg"
		)  # more capacity
		rule_2 = create_putaway_rule(item_code="_Rice", warehouse=self.warehouse_2, capacity=100, uom="Kg")

		stock_entry = make_stock_entry(
			item_code="_Rice",
			qty=100,
			target="_Test Warehouse - _TC",
			purpose="Material Receipt",
			apply_putaway_rule=1,
			do_not_submit=1,
		)

		stock_entry_item = stock_entry.get("items")[0]

		self.assertEqual(stock_entry_item.t_warehouse, self.warehouse_1)
		self.assertEqual(stock_entry_item.qty, 100)
		self.assertEqual(stock_entry_item.putaway_rule, rule_1.name)

		self.assertUnchangedItemsOnResave(stock_entry)

		stock_entry.delete()
		rule_1.delete()
		rule_2.delete()

	def test_submit_is_refused_when_the_saved_qty_no_longer_fits(self):
		create_putaway_rule(item_code="_Rice", warehouse=self.warehouse_1, capacity=200, uom="Kg")
		stock_entry = make_stock_entry(
			item_code="_Rice",
			qty=150,
			target="_Test Warehouse - _TC",
			purpose="Material Receipt",
			apply_putaway_rule=1,
			do_not_submit=1,
		)
		pr = make_purchase_receipt(item_code="_Rice", qty=150, apply_putaway_rule=1, do_not_submit=1)
		make_stock_entry(item_code="_Rice", qty=100, target=self.warehouse_1, purpose="Material Receipt")

		for doc in (stock_entry, pr):
			doc.reload()
			self.assertRaises(frappe.ValidationError, doc.submit)
			doc.reload()
			self.assertEqual(doc.items[0].qty, 150)

	def test_submit_a_fractional_qty_split_across_rules(self):
		create_putaway_rule(item_code="_Rice", warehouse=self.warehouse_1, capacity=0.7, uom="Kg")
		create_putaway_rule(item_code="_Rice", warehouse=self.warehouse_2, capacity=0.1, uom="Kg", priority=2)

		# Submitted in one step, so the first split runs on submit
		pr = make_purchase_receipt(item_code="_Rice", qty=0.8, apply_putaway_rule=1, do_not_save=1)
		pr.submit()

		self.assertEqual(
			[(d.qty, d.warehouse) for d in pr.items], [(0.7, self.warehouse_1), (0.1, self.warehouse_2)]
		)

	def test_submit_is_refused_for_a_shortfall_below_stock_precision(self):
		item = frappe.get_doc("Item", "_Rice")
		if not frappe.db.get_value("UOM Conversion Detail", {"parent": "_Rice", "uom": "Gram"}):
			item.append("uoms", {"uom": "Gram", "conversion_factor": 0.001})
			item.save()
		create_putaway_rule(item_code="_Rice", warehouse=self.warehouse_1, capacity=1, uom="Kg")

		# 0.4 Gram left over is 0.0004 Kg, below the stock qty precision
		pr = make_purchase_receipt(
			item_code="_Rice",
			qty=1000.4,
			uom="Gram",
			conversion_factor=0.001,
			apply_putaway_rule=1,
			do_not_save=1,
		)

		self.assertRaises(frappe.ValidationError, pr.submit)

	def test_submit_is_refused_for_a_shortfall_below_row_precision(self):
		item = frappe.get_doc("Item", "_Rice")
		if not frappe.db.get_value("UOM Conversion Detail", {"parent": "_Rice", "uom": "Tonne"}):
			item.append("uoms", {"uom": "Tonne", "conversion_factor": 1000})
			item.save()
		create_putaway_rule(item_code="_Rice", warehouse=self.warehouse_1, capacity=2999.6, uom="Kg")

		# 0.4 Kg left over is 0.0004 Tonne, below the row qty precision
		stock_entry = make_stock_entry(
			item_code="_Rice",
			qty=3,
			conversion_factor=1000,
			target="_Test Warehouse - _TC",
			purpose="Material Receipt",
			apply_putaway_rule=1,
			do_not_save=1,
		)
		stock_entry.items[0].uom = "Tonne"

		self.assertRaises(frappe.ValidationError, stock_entry.submit)

	@change_settings("System Settings", {"float_precision": 2})
	def test_split_is_refused_when_its_rounded_rows_add_up_to_less(self):
		item_code = make_item(
			properties={
				"is_stock_item": 1,
				"stock_uom": "Kg",
				"uoms": [{"uom": "_Test UOM 1", "conversion_factor": 1.2356}],
			}
		).name
		create_putaway_rule(item_code=item_code, warehouse=self.warehouse_1, capacity=1.2349)
		create_putaway_rule(item_code=item_code, warehouse=self.warehouse_2, capacity=10, priority=2)

		# 1.2356 Kg is 1.24 on the row, but the Rack 1 row rounds to 1.23 and the rest to zero
		stock_entry = make_stock_entry(
			item_code=item_code,
			qty=1,
			conversion_factor=1.2356,
			target="_Test Warehouse - _TC",
			purpose="Material Receipt",
			apply_putaway_rule=1,
			do_not_save=1,
		)
		stock_entry.items[0].uom = "_Test UOM 1"

		self.assertRaisesRegex(frappe.ValidationError, "After rounding", stock_entry.submit)

	def test_rejected_qty_is_kept_when_the_accepted_qty_rounds_to_zero(self):
		from erpnext.stock.doctype.putaway_rule.putaway_rule import apply_putaway_rule

		create_putaway_rule(item_code="_Rice", warehouse=self.warehouse_1, capacity=200, uom="Kg")
		row = {"item_code": "_Rice", "uom": "Kg", "warehouse": "_Test Warehouse - _TC"}

		rows = apply_putaway_rule(
			"Purchase Receipt",
			[{**row, "qty": 0.0001, "rejected_qty": 5}, {**row, "qty": 100, "rejected_qty": 0}],
			"_Test Company",
			sync=True,
		)

		self.assertEqual(
			[(item.rejected_qty, item.warehouse) for item in rows],
			[(5, "_Test Warehouse - _TC"), (0, self.warehouse_1)],
		)

	def test_warehouse_capacity_dashbord(self):
		from erpnext.stock.dashboard.warehouse_capacity_dashboard import get_data

		item = "_Rice"
		rule = create_putaway_rule(item_code=item, warehouse=self.warehouse_1, capacity=500, uom="Kg")

		capacities = get_data(warehouse=self.warehouse_1)
		for capacity in capacities:
			if capacity.item_code == item and capacity.warehouse == self.warehouse_1:
				self.assertEqual(capacity.stock_capacity, 500)

		get_data(warehouse=self.warehouse_1)
		rule.delete()

	def test_putaway_rule_can_be_disabled_when_stock_exceeds_its_capacity(self):
		item = make_item(properties={"is_stock_item": 1}).name
		make_stock_entry(item_code=item, target=self.warehouse_1, qty=10, basic_rate=100)
		rule = create_putaway_rule(item_code=item, warehouse=self.warehouse_1, capacity=10)
		frappe.db.set_value("Putaway Rule", rule.name, {"capacity": 6, "stock_capacity": 6})
		rule.reload()

		rule.disable = 1
		rule.save()
		self.assertEqual(frappe.db.get_value("Putaway Rule", rule.name, "disable"), 1)

		rule.disable = 0
		self.assertRaises(frappe.ValidationError, rule.save)

	def make_item_with_two_batches(self):
		"""Receive batch 1 before batch 2 so a FIFO auto-pick would take batch 1."""
		item = make_item(properties={"is_stock_item": 1, "has_batch_no": 1}).name
		batches = []
		for suffix, rate in (("B1", 10), ("B2", 20)):
			batch_no = make_new_batch(batch_id=f"{item}-{suffix}", item_code=item).name
			make_stock_entry(
				item_code=item, qty=10, rate=rate, target="_Test Warehouse - _TC", batch_no=batch_no
			)
			batches.append(batch_no)

		return item, batches

	def test_putaway_rule_splits_the_picked_batch_bundle(self):
		"""Each split row keeps the batch the user picked instead of an auto-picked one."""
		from erpnext.stock.doctype.batch.batch import get_batch_qty

		item, (batch_1, batch_2) = self.make_item_with_two_batches()
		rule_1 = create_putaway_rule(item_code=item, warehouse=self.warehouse_1, capacity=3)
		rule_2 = create_putaway_rule(item_code=item, warehouse=self.warehouse_2, capacity=2)

		stock_entry = make_stock_entry(
			item_code=item,
			qty=5,
			source="_Test Warehouse - _TC",
			target="Finished Goods - _TC",
			batch_no=batch_2,
			purpose="Material Transfer",
			apply_putaway_rule=1,
			do_not_save=1,
		)
		picked_bundle = stock_entry.items[0].serial_and_batch_bundle
		stock_entry.submit()
		stock_entry.load_from_db()

		self.assertEqual(
			[(row.t_warehouse, row.qty, row.putaway_rule) for row in stock_entry.items],
			[(self.warehouse_1, 3, rule_1.name), (self.warehouse_2, 2, rule_2.name)],
		)
		self.assertEqual(stock_entry.items[0].serial_and_batch_bundle, picked_bundle)
		for row in stock_entry.items:
			self.assertEqual(get_batch_from_bundle(row.serial_and_batch_bundle), batch_2)

		self.assertEqual(get_batch_qty(batch_1, "_Test Warehouse - _TC", item), 10)
		self.assertEqual(get_batch_qty(batch_2, "_Test Warehouse - _TC", item), 5)
		self.assertEqual(get_batch_qty(batch_2, self.warehouse_1, item), 3)
		self.assertEqual(get_batch_qty(batch_2, self.warehouse_2, item), 2)

		self.assertUnchangedItemsOnResave(stock_entry)

	def test_putaway_rule_keeps_the_picked_bundle_when_only_the_target_changes(self):
		from erpnext.stock.doctype.batch.batch import get_batch_qty

		item, (_batch_1, batch_2) = self.make_item_with_two_batches()
		create_putaway_rule(item_code=item, warehouse=self.warehouse_1, capacity=100)

		stock_entry = make_stock_entry(
			item_code=item,
			qty=5,
			source="_Test Warehouse - _TC",
			target="Finished Goods - _TC",
			batch_no=batch_2,
			purpose="Material Transfer",
			apply_putaway_rule=1,
			do_not_save=1,
		)
		picked_bundle = stock_entry.items[0].serial_and_batch_bundle
		stock_entry.submit()
		stock_entry.load_from_db()

		self.assertEqual(stock_entry.items[0].t_warehouse, self.warehouse_1)
		self.assertEqual(stock_entry.items[0].serial_and_batch_bundle, picked_bundle)
		self.assertEqual(get_batch_qty(batch_2, self.warehouse_1, item), 5)

	def test_putaway_rule_preview_leaves_the_saved_bundle_alone(self):
		"""The form's checkbox previews the split; the saved row must keep its full bundle."""
		from erpnext.stock.doctype.batch.batch import get_batch_qty
		from erpnext.stock.doctype.putaway_rule.putaway_rule import apply_putaway_rule

		item, (_batch_1, batch_2) = self.make_item_with_two_batches()
		create_putaway_rule(item_code=item, warehouse=self.warehouse_1, capacity=3)
		create_putaway_rule(item_code=item, warehouse=self.warehouse_2, capacity=2)

		stock_entry = make_stock_entry(
			item_code=item,
			qty=5,
			source="_Test Warehouse - _TC",
			target="Finished Goods - _TC",
			batch_no=batch_2,
			purpose="Material Transfer",
			do_not_submit=1,
		)
		picked_bundle = stock_entry.items[0].serial_and_batch_bundle

		rows = apply_putaway_rule(
			"Stock Entry",
			frappe.as_json([row.as_dict() for row in stock_entry.items]),
			stock_entry.company,
			sync=True,
			purpose="Material Transfer",
		)

		self.assertEqual(
			[(row.t_warehouse, row.qty) for row in rows], [(self.warehouse_1, 3), (self.warehouse_2, 2)]
		)
		bundles = [row.serial_and_batch_bundle for row in rows]
		self.assertNotIn(picked_bundle, bundles)
		self.assertEqual([get_batch_from_bundle(bundle) for bundle in bundles], [batch_2, batch_2])
		self.assertEqual([self.bundle_qty(bundle) for bundle in bundles], [3, 2])
		self.assertEqual(self.bundle_qty(picked_bundle), 5)

		stock_entry.reload()
		stock_entry.submit()
		self.assertEqual(stock_entry.items[0].serial_and_batch_bundle, picked_bundle)
		self.assertEqual(get_batch_qty(batch_2, "Finished Goods - _TC", item), 5)

	def bundle_qty(self, bundle):
		return abs(frappe.db.get_value("Serial and Batch Bundle", bundle, "total_qty"))

	def test_putaway_rule_preview_refuses_a_bundle_the_user_cannot_read(self):
		"""The preview copies the bundle for the caller, so it must not copy one they cannot read."""
		from frappe.core.doctype.user.test_user import test_user
		from frappe.permissions import add_permission, update_permission_property

		from erpnext.stock.doctype.putaway_rule.putaway_rule import apply_putaway_rule

		role = "_Test Putaway Bundle Owner"
		if not frappe.db.exists("Role", role):
			frappe.get_doc({"doctype": "Role", "role_name": role, "desk_access": 1}).insert()

		for doctype in ("Stock Entry", "Item", "Serial and Batch Bundle"):
			add_permission(doctype, role)
			for right in ("read", "write", "create"):
				update_permission_property(doctype, role, 0, right, 1)
		update_permission_property("Serial and Batch Bundle", role, 0, "if_owner", 1)
		frappe.clear_cache()

		item, (_batch_1, batch_2) = self.make_item_with_two_batches()
		create_putaway_rule(item_code=item, warehouse=self.warehouse_1, capacity=3)
		create_putaway_rule(item_code=item, warehouse=self.warehouse_2, capacity=2)
		stock_entry = make_stock_entry(
			item_code=item,
			qty=5,
			source="_Test Warehouse - _TC",
			target="Finished Goods - _TC",
			batch_no=batch_2,
			purpose="Material Transfer",
			do_not_submit=1,
		)

		with test_user(first_name="putaway-bundle-owner", roles=[role]) as user, self.set_user(user.name):
			self.assertRaises(
				frappe.PermissionError,
				apply_putaway_rule,
				"Stock Entry",
				frappe.as_json([row.as_dict() for row in stock_entry.items]),
				stock_entry.company,
				sync=True,
				purpose="Material Transfer",
			)

	def test_putaway_rule_moves_the_receipt_bundle_to_the_rule_warehouse(self):
		from erpnext.stock.doctype.batch.batch import get_batch_qty

		item, (_batch_1, batch_2) = self.make_item_with_two_batches()
		create_putaway_rule(item_code=item, warehouse=self.warehouse_1, capacity=100)

		stock_entry = make_stock_entry(
			item_code=item,
			qty=5,
			rate=20,
			target="_Test Warehouse - _TC",
			batch_no=batch_2,
			purpose="Material Receipt",
			apply_putaway_rule=1,
			do_not_save=1,
		)
		picked_bundle = stock_entry.items[0].serial_and_batch_bundle
		stock_entry.submit()
		stock_entry.load_from_db()

		self.assertEqual(stock_entry.items[0].t_warehouse, self.warehouse_1)
		self.assertEqual(stock_entry.items[0].serial_and_batch_bundle, picked_bundle)
		self.assertEqual(
			frappe.db.get_value("Serial and Batch Bundle", picked_bundle, "warehouse"), self.warehouse_1
		)
		self.assertEqual(get_batch_qty(batch_2, self.warehouse_1, item), 5)

	def test_putaway_rule_keeps_the_rejected_bundle_on_the_first_row_only(self):
		from erpnext.stock.doctype.putaway_rule.putaway_rule import _apply_putaway_rule

		item = make_item(properties={"is_stock_item": 1}).name
		create_putaway_rule(item_code=item, warehouse=self.warehouse_1, capacity=3)
		create_putaway_rule(item_code=item, warehouse=self.warehouse_2, capacity=10, priority=2)

		rows = [
			{
				"doctype": "Purchase Receipt Item",
				"item_code": item,
				"qty": 5,
				"conversion_factor": 1,
				"warehouse": "_Test Warehouse - _TC",
				"rejected_qty": 2,
				"rejected_warehouse": "_Test Rejected Warehouse - _TC",
				"rejected_serial_and_batch_bundle": "REJECTED-BUNDLE",
			}
		]
		_apply_putaway_rule("Purchase Receipt", rows, "_Test Company")

		self.assertEqual(
			[(row.qty, row.rejected_qty, row.rejected_serial_and_batch_bundle) for row in rows],
			[(3, 2, "REJECTED-BUNDLE"), (2, 0, "")],
		)

	def test_putaway_rule_keeps_the_rejected_qty(self):
		item = make_item(properties={"is_stock_item": 1}).name
		create_putaway_rule(item_code=item, warehouse=self.warehouse_1, capacity=100)

		pr = make_purchase_receipt(
			item_code=item,
			qty=8,
			rejected_qty=2,
			rejected_warehouse="_Test Rejected Warehouse - _TC",
			apply_putaway_rule=1,
			do_not_submit=1,
		)

		self.assertEqual(
			[(row.warehouse, row.qty, row.rejected_qty, row.received_qty) for row in pr.items],
			[(self.warehouse_1, 8, 2, 10)],
		)

	def test_putaway_rule_keeps_rows_sent_without_stock_qty(self):
		ruled_item = make_item(properties={"is_stock_item": 1}).name
		other_item = make_item(properties={"is_stock_item": 1}).name
		create_putaway_rule(item_code=ruled_item, warehouse=self.warehouse_1, capacity=100)

		pr = frappe.get_doc(
			{
				"doctype": "Purchase Receipt",
				"company": "_Test Company",
				"supplier": "_Test Supplier",
				"apply_putaway_rule": 1,
				"items": [
					{"item_code": item, "qty": 5, "rate": 100, "warehouse": "_Test Warehouse - _TC"}
					for item in (ruled_item, other_item)
				],
			}
		).insert()

		self.assertEqual(
			sorted((row.item_code, row.warehouse) for row in pr.items),
			sorted([(ruled_item, self.warehouse_1), (other_item, "_Test Warehouse - _TC")]),
		)

	def test_putaway_rule_capacity_is_set_before_it_is_checked(self):
		item = make_item(
			properties={
				"is_stock_item": 1,
				"stock_uom": "Nos",
				"uoms": [{"uom": "Box", "conversion_factor": 10}],
			}
		).name
		make_stock_entry(item_code=item, target=self.warehouse_1, qty=10, basic_rate=100)

		rule = frappe.get_doc(
			{
				"doctype": "Putaway Rule",
				"company": "_Test Company",
				"item_code": item,
				"warehouse": self.warehouse_1,
				"capacity": 100,
			}
		).insert()

		rule.capacity = 5
		self.assertRaises(frappe.ValidationError, rule.save)

		rule.reload()
		rule.update({"uom": "Box", "capacity": 3, "conversion_factor": 1000})
		rule.save()
		self.assertEqual((rule.conversion_factor, rule.stock_capacity), (10, 30))

	def test_putaway_rule_needs_an_enabled_ledger_warehouse_and_a_stock_item(self):
		stock_item = make_item(properties={"is_stock_item": 1}).name
		non_stock_item = make_item(properties={"is_stock_item": 0}).name
		disabled_warehouse = create_warehouse("_Test Putaway Disabled", {"disabled": 1})

		for item, warehouse in (
			(stock_item, "_Test Warehouse Group - _TC"),
			(stock_item, disabled_warehouse),
			(non_stock_item, self.warehouse_1),
		):
			self.assertRaises(
				frappe.ValidationError, create_putaway_rule, item_code=item, warehouse=warehouse, capacity=10
			)

	def test_putaway_rule_splits_serials_by_stock_qty(self):
		from erpnext.stock.doctype.putaway_rule.putaway_rule import _apply_putaway_rule

		item = make_item(
			properties={
				"is_stock_item": 1,
				"has_serial_no": 1,
				"stock_uom": "Nos",
				"uoms": [{"uom": "Box", "conversion_factor": 2}],
			}
		).name
		create_putaway_rule(item_code=item, warehouse=self.warehouse_1, capacity=4)
		create_putaway_rule(item_code=item, warehouse=self.warehouse_2, capacity=10, priority=2)

		rows = _apply_putaway_rule(
			"Purchase Receipt",
			[
				{
					"doctype": "Purchase Receipt Item",
					"item_code": item,
					"qty": 3,
					"uom": "Box",
					"conversion_factor": 2,
					"warehouse": "_Test Warehouse - _TC",
					"serial_no": "\n".join(f"{item}-SN{i}" for i in range(6)),
				}
			],
			"_Test Company",
			sync="true",
		)

		self.assertEqual([len(row.serial_no.split("\n")) for row in rows], [4, 2])

	def test_putaway_rule_free_space_is_shared_across_source_warehouses(self):
		from erpnext.stock.doctype.putaway_rule.putaway_rule import _apply_putaway_rule

		item = make_item(properties={"is_stock_item": 1}).name
		create_putaway_rule(item_code=item, warehouse=self.warehouse_1, capacity=10)

		rows = _apply_putaway_rule(
			"Stock Entry",
			[
				{
					"doctype": "Stock Entry Detail",
					"item_code": item,
					"qty": 10,
					"conversion_factor": 1,
					"s_warehouse": source_warehouse,
				}
				for source_warehouse in ("_Test Warehouse - _TC", "_Test Warehouse 1 - _TC")
			],
			"_Test Company",
			sync="true",
			purpose="Material Transfer",
		)

		self.assertEqual(sum(row.qty for row in rows if row.t_warehouse == self.warehouse_1), 10)


def create_putaway_rule(**args):
	args = frappe._dict(args)
	putaway = frappe.new_doc("Putaway Rule")

	putaway.disable = args.disable or 0
	putaway.company = args.company or "_Test Company"
	putaway.item_code = args.item or args.item_code or "_Test Item"
	putaway.warehouse = args.warehouse
	putaway.priority = args.priority or 1
	putaway.capacity = args.capacity or 1
	putaway.stock_uom = frappe.db.get_value("Item", putaway.item_code, "stock_uom")
	putaway.uom = args.uom or putaway.stock_uom
	putaway.conversion_factor = get_conversion_factor(putaway.item_code, putaway.uom)["conversion_factor"]

	if not args.do_not_save:
		putaway.save()

	return putaway
