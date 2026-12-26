# Copyright (c) 2022, Frappe Technologies Pvt. Ltd. and Contributors
# See license.txt

from functools import partial
from unittest.mock import patch

import frappe
from frappe.custom.doctype.custom_field.custom_field import create_custom_field
from frappe.utils import add_days, flt, nowdate, nowtime

from erpnext.accounts.default_accounts import STOCK_ADJUSTMENT, get_default_account
from erpnext.stock.doctype.delivery_note.test_delivery_note import create_delivery_note
from erpnext.stock.doctype.inventory_dimension.inventory_dimension import (
	CanNotBeChildDoc,
	CanNotBeDefaultDimension,
	DoNotChangeError,
	delete_dimension,
	get_evaluated_inventory_dimension,
	get_mandatory_dimension_fields,
	get_parent_fields,
)
from erpnext.stock.doctype.item.test_item import create_item, make_item
from erpnext.stock.doctype.purchase_receipt.test_purchase_receipt import make_purchase_receipt
from erpnext.stock.doctype.serial_and_batch_bundle.test_serial_and_batch_bundle import (
	get_batch_from_bundle,
	get_serial_nos_from_bundle,
)
from erpnext.stock.doctype.stock_entry.stock_entry_utils import make_stock_entry
from erpnext.stock.doctype.stock_ledger_entry.stock_ledger_entry import (
	InventoryDimensionNegativeStockError,
	SerialNoInventoryDimensionError,
)
from erpnext.stock.doctype.warehouse.test_warehouse import create_warehouse
from erpnext.stock.stock_ledger import NegativeStockError
from erpnext.tests.utils import ERPNextTestSuite


class TestInventoryDimension(ERPNextTestSuite):
	def test_validate_inventory_dimension(self):
		# Can not be child doc
		inv_dim1 = create_inventory_dimension(
			reference_document="Stock Entry Detail",
			type_of_transaction="Outward",
			dimension_name="Stock Entry",
			apply_to_all_doctypes=0,
			istable=0,
			document_type="Stock Entry",
			do_not_save=True,
		)

		self.assertRaises(CanNotBeChildDoc, inv_dim1.insert)

		inv_dim1 = create_inventory_dimension(
			reference_document="Batch",
			type_of_transaction="Outward",
			dimension_name="Batch",
			apply_to_all_doctypes=0,
			document_type="Stock Entry Detail",
			do_not_save=True,
		)

		self.assertRaises(CanNotBeDefaultDimension, inv_dim1.insert)

	def test_fetch_from_parent_must_be_a_parent_field(self):
		doc = frappe.get_doc(
			{
				"doctype": "Inventory Dimension",
				"dimension_name": "_Test Fetch From Parent",
				"reference_document": "Project",
				"apply_to_all_doctypes": 1,
				"fetch_from_parent": "customer",
			}
		)
		self.assertRaises(frappe.ValidationError, doc.insert)

	def test_condition_with_invalid_syntax_is_not_saved(self):
		for fieldname in ("condition", "mandatory_depends_on_backend"):
			for condition in ("doc.qty > > 0", "(doc.qty > 0"):
				doc = frappe.get_doc(
					{
						"doctype": "Inventory Dimension",
						"dimension_name": "_Test Invalid Condition",
						"reference_document": "Store",
						"apply_to_all_doctypes": 0,
						"document_type": "Stock Entry Detail",
						fieldname: condition,
					}
				)
				self.assertRaisesRegex(frappe.ValidationError, "Invalid python code", doc.insert)

			doc.set(fieldname, "doc.qty > 0")
			doc.validate_conditions()

	def test_condition_is_saved_without_surrounding_spaces(self):
		doc = frappe.get_doc(
			{
				"doctype": "Inventory Dimension",
				"condition": " doc.qty > 0\n",
				"mandatory_depends_on_backend": "\tdoc.qty > 0",
			}
		)
		doc.validate_conditions()

		self.assertEqual(doc.condition, "doc.qty > 0")
		self.assertEqual(doc.mandatory_depends_on_backend, "doc.qty > 0")

	def test_condition_not_in_use_does_not_block_saving(self):
		doc = frappe.get_doc(
			{
				"doctype": "Inventory Dimension",
				"apply_to_all_doctypes": 1,
				"reqd": 1,
				"condition": "doc.qty > > 0",
				"mandatory_depends_on_backend": "(doc.qty > 0",
			}
		)
		doc.validate_conditions()

	def test_delete_inventory_dimension(self):
		inv_dim1 = create_inventory_dimension(
			reference_document="Shelf",
			type_of_transaction="Outward",
			dimension_name="From Shelf",
			apply_to_all_doctypes=0,
			document_type="Stock Entry Detail",
			condition="parent.purpose == 'Material Issue'",
		)

		inv_dim1.save()

		custom_field = frappe.db.get_value(
			"Custom Field", {"fieldname": "from_shelf", "dt": "Stock Entry Detail"}, "name"
		)

		self.assertTrue(custom_field)

		delete_dimension(inv_dim1.name)

		custom_field = frappe.db.get_value(
			"Custom Field", {"fieldname": "from_shelf", "dt": "Stock Entry Detail"}, "name"
		)

		self.assertFalse(custom_field)

	def test_delete_dimension_removes_only_its_own_custom_fields(self):
		dimension = create_inventory_dimension(
			reference_document="Shelf",
			dimension_name="Shelf Cleanup",
			apply_to_all_doctypes=1,
			do_not_save=True,
		)
		dimension.set_source_and_target_fieldname()
		custom_field_filters = []
		get_all = frappe.get_all

		def record_custom_field_filters(doctype, *args, **kwargs):
			if doctype == "Custom Field":
				custom_field_filters.append(kwargs["filters"])
				return []
			return get_all(doctype, *args, **kwargs)

		with patch("frappe.get_all", side_effect=record_custom_field_filters):
			dimension.delete_custom_fields()

		doctypes = {filters.get("dt") for filters in custom_field_filters}
		self.assertNotIn(None, doctypes)
		self.assertNotIn("Customer", doctypes)
		self.assertTrue({"Stock Entry Detail", "Stock Ledger Entry", "Stock Closing Balance"} <= doctypes)

		with patch.object(type(dimension), "has_stock_ledger", return_value=[frappe._dict(name="SLE")]):
			self.assertRaises(DoNotChangeError, dimension.on_trash)

	def test_stock_manager_can_create_dimension_fields(self):
		from frappe.core.doctype.user_permission.test_user_permission import create_user

		dimension = create_inventory_dimension(
			reference_document="Pallet",
			dimension_name="Pallet Stock Manager",
			apply_to_all_doctypes=0,
			document_type="Delivery Note Item",
			do_not_save=True,
		)
		dimension.set_source_and_target_fieldname()
		user = create_user("test_dimension_manager@example.com", "Stock Manager")

		field_filters = {"dt": "Delivery Note Item", "fieldname": dimension.source_fieldname}
		frappe.set_user(user.name)
		try:
			with patch("frappe.db.updatedb"):
				dimension.add_custom_fields()
				self.assertTrue(frappe.db.exists("Custom Field", field_filters))

				dimension.delete_custom_fields()
				self.assertFalse(frappe.db.exists("Custom Field", field_filters))

			self.assertEqual(frappe.session.user, user.name)
		finally:
			frappe.set_user("Administrator")

	def test_parent_fields_need_inventory_dimension_access(self):
		from frappe.core.doctype.user_permission.test_user_permission import create_user

		projects_user = create_user("dimension-parent-fields-projects@example.com", "Projects User").name
		stock_user = create_user("dimension-parent-fields-stock@example.com", "Stock User").name
		self.addCleanup(frappe.set_user, "Administrator")

		frappe.set_user(projects_user)
		self.assertRaises(frappe.PermissionError, get_parent_fields, "Stock Entry Detail", "Warehouse")

		frappe.set_user(stock_user)
		fields = [field.value for field in get_parent_fields("Stock Entry Detail", "Warehouse")]
		self.assertIn("from_warehouse", fields)

	def test_inventory_dimension(self):
		create_warehouse("Shelf Warehouse")
		warehouse = "Shelf Warehouse - _TC"
		item_code = "_Test Item"

		inv_dim1 = create_inventory_dimension(
			reference_document="Shelf",
			type_of_transaction="Outward",
			dimension_name="Shelf",
			apply_to_all_doctypes=0,
			document_type="Stock Entry Detail",
			condition="parent.purpose == 'Material Issue'",
		)

		inv_dim1.reqd = 0
		inv_dim1.save()

		create_inventory_dimension(
			reference_document="Shelf",
			type_of_transaction="Inward",
			dimension_name="To Shelf",
			apply_to_all_doctypes=0,
			document_type="Stock Entry Detail",
			condition="parent.purpose == 'Material Receipt'",
		)

		inward = make_stock_entry(
			item_code=item_code,
			target=warehouse,
			qty=5,
			basic_rate=10,
			do_not_save=True,
			purpose="Material Receipt",
		)

		inward.items[0].to_shelf = "Shelf 1"
		inward.save()
		inward.submit()
		inward.load_from_db()

		sle_data = frappe.db.get_value(
			"Stock Ledger Entry", {"voucher_no": inward.name}, ["to_shelf", "warehouse"], as_dict=1
		)

		self.assertEqual(inward.items[0].to_shelf, "Shelf 1")
		self.assertEqual(sle_data.warehouse, warehouse)
		self.assertEqual(sle_data.to_shelf, "Shelf 1")

		outward = make_stock_entry(
			item_code=item_code,
			source=warehouse,
			qty=3,
			basic_rate=10,
			do_not_save=True,
			purpose="Material Issue",
		)

		outward.items[0].shelf = "Shelf 1"
		outward.save()
		outward.submit()
		outward.load_from_db()

		sle_shelf = frappe.db.get_value("Stock Ledger Entry", {"voucher_no": outward.name}, "shelf")
		self.assertEqual(sle_shelf, "Shelf 1")

		inv_dim1.load_from_db()
		inv_dim1.apply_to_all_doctypes = 1

		self.assertTrue(inv_dim1.has_stock_ledger())
		self.assertRaises(DoNotChangeError, inv_dim1.save)

	def test_inventory_dimension_for_purchase_receipt_and_delivery_note(self):
		inv_dimension = create_inventory_dimension(
			reference_document="Rack", dimension_name="Rack", apply_to_all_doctypes=1
		)

		inv_dimension.db_set("fetch_from_parent", "Rack")

		self.assertEqual(inv_dimension.type_of_transaction, "Both")
		self.assertEqual(inv_dimension.fetch_from_parent, "Rack")

		create_custom_field(
			"Purchase Receipt", dict(fieldname="rack", label="Rack", fieldtype="Link", options="Rack")
		)

		create_custom_field(
			"Delivery Note", dict(fieldname="rack", label="Rack", fieldtype="Link", options="Rack")
		)

		pr_doc = make_purchase_receipt(qty=2, do_not_submit=True)
		pr_doc.rack = "Rack 1"
		pr_doc.save()
		pr_doc.submit()

		pr_doc.load_from_db()

		self.assertEqual(pr_doc.items[0].rack, "Rack 1")
		sle_rack = frappe.db.get_value(
			"Stock Ledger Entry",
			{"voucher_detail_no": pr_doc.items[0].name, "voucher_type": pr_doc.doctype},
			"rack",
		)

		self.assertEqual(sle_rack, "Rack 1")

		dn_doc = create_delivery_note(qty=2, do_not_submit=True)
		dn_doc.rack = "Rack 1"
		dn_doc.save()
		dn_doc.submit()

		dn_doc.load_from_db()

		self.assertEqual(dn_doc.items[0].rack, "Rack 1")
		sle_rack = frappe.db.get_value(
			"Stock Ledger Entry",
			{"voucher_detail_no": dn_doc.items[0].name, "voucher_type": dn_doc.doctype},
			"rack",
		)

		self.assertEqual(sle_rack, "Rack 1")

	def test_check_standard_dimensions(self):
		create_inventory_dimension(
			reference_document="Project",
			type_of_transaction="Outward",
			dimension_name="Project",
			apply_to_all_doctypes=0,
			document_type="Stock Ledger Entry",
		)

		self.assertFalse(
			frappe.db.get_value("Custom Field", {"fieldname": "project", "dt": "Stock Ledger Entry"}, "name")
		)

	def test_check_mandatory_dimensions(self):
		doc = create_inventory_dimension(
			reference_document="Pallet",
			type_of_transaction="Outward",
			dimension_name="Pallet 75",
			apply_to_all_doctypes=0,
			document_type="Delivery Note Item",
		)

		doc.reqd = 1
		doc.save()

		# Mandatory enforcement is now done server-side, so the custom field must NOT be `reqd`.
		self.assertFalse(
			frappe.db.get_value(
				"Custom Field", {"fieldname": "pallet_75", "dt": "Delivery Note Item"}, "reqd"
			)
		)

		item_code = "Test Mandatory Dimension Item"
		create_item(item_code)
		warehouse = create_warehouse("Mandatory Dimension Warehouse")

		dn_doc = create_delivery_note(item_code=item_code, qty=5, warehouse=warehouse, do_not_save=True)

		# Dimension value missing -> server-side validation should block the document.
		self.assertRaises(frappe.ValidationError, dn_doc.save)

		draft = create_delivery_note(item_code=item_code, qty=5, warehouse=warehouse, do_not_save=True)
		draft.flags.ignore_mandatory = True
		draft.save()
		self.assertRaisesRegex(
			frappe.ValidationError, "is mandatory for the Inventory Dimension", draft.submit
		)

		if not frappe.db.exists("Pallet", "Pallet 75 Value"):
			frappe.get_doc({"doctype": "Pallet", "pallet_name": "Pallet 75 Value"}).insert(
				ignore_permissions=True
			)

		dn_doc.items[0].pallet_75 = "Pallet 75 Value"
		dn_doc.save()

		doc.reqd = 0
		doc.save()

	def test_new_mandatory_dimension_leaves_fields_optional(self):
		doc = create_inventory_dimension(
			reference_document="Pallet",
			dimension_name="Pallet Mandatory New",
			apply_to_all_doctypes=0,
			document_type="Delivery Note Item",
			reqd=1,
			do_not_save=True,
		)
		doc.set_source_and_target_fieldname()

		module = "erpnext.stock.doctype.inventory_dimension.inventory_dimension"
		with patch(f"{module}.create_dimension_custom_fields") as create_custom_fields:
			doc.add_custom_fields()

		custom_fields = create_custom_fields.call_args[0][0]
		document_field = custom_fields["Delivery Note Item"][1]
		ledger_field = custom_fields["Stock Ledger Entry"][0]
		self.assertEqual(document_field["fieldname"], "pallet_mandatory_new")
		self.assertFalse(document_field.get("reqd") or document_field.get("mandatory_depends_on"))
		self.assertFalse(ledger_field.get("reqd") or ledger_field.get("mandatory_depends_on"))

	def test_mandatory_dimension_skipped_on_invoice_without_update_stock(self):
		from erpnext.accounts.doctype.sales_invoice.test_sales_invoice import create_sales_invoice

		dimension = create_inventory_dimension(
			reference_document="Pallet",
			dimension_name="Pallet Invoice",
			apply_to_all_doctypes=0,
			document_type="Sales Invoice Item",
		)
		dimension.reqd = 1
		dimension.save()
		# Custom field DDL commits, so keep later invoice tests free of this mandatory dimension
		try:
			self.assertEqual(
				frappe.db.get_value(
					"Custom Field",
					{"fieldname": "inventory_dimension", "dt": "Sales Invoice Item"},
					"depends_on",
				),
				"eval:parent.update_stock",
			)

			invoice = create_sales_invoice(do_not_save=True)
			invoice.save()

			invoice.update_stock = 1
			self.assertRaisesRegex(
				frappe.ValidationError, "is mandatory for the Inventory Dimension", invoice.save
			)
		finally:
			dimension.reqd = 0
			dimension.save()

	def test_mandatory_dimension_skipped_on_pos_invoice_without_update_stock(self):
		create_inventory_dimension(
			reference_document="Store", dimension_name="Store", apply_to_all_doctypes=1
		)
		pos_invoice = frappe.get_doc(
			{"doctype": "POS Invoice", "update_stock": 0, "items": [{"item_code": "_Test Item", "qty": 1}]}
		)
		with patch_mandatory_store_dimension():
			pos_invoice.validate_inventory_dimension_mandatory()

			pos_invoice.update_stock = 1
			self.assertRaisesRegex(
				frappe.ValidationError,
				"is mandatory for the Inventory Dimension",
				pos_invoice.validate_inventory_dimension_mandatory,
			)

	def test_mandatory_dimension_of_fully_rejected_purchase_receipt_row(self):
		create_inventory_dimension(
			reference_document="Store", dimension_name="Store", apply_to_all_doctypes=1
		)
		purchase_receipt = make_purchase_receipt(
			qty=0,
			rejected_qty=5,
			received_qty=5,
			rejected_warehouse="_Test Warehouse 1 - _TC",
			do_not_save=True,
		)
		row = purchase_receipt.items[0]
		with patch_mandatory_store_dimension():
			self.assertRaisesRegex(
				frappe.ValidationError,
				"Rejected Store",
				purchase_receipt.validate_inventory_dimension_mandatory,
			)

			row.rejected_store = "Store 1"
			purchase_receipt.validate_inventory_dimension_mandatory()

			row.qty = 5
			self.assertRaisesRegex(
				frappe.ValidationError,
				"is mandatory for the Inventory Dimension",
				purchase_receipt.validate_inventory_dimension_mandatory,
			)

	def test_reconciliation_of_stock_with_a_dimension_is_refused(self):
		from erpnext.stock.doctype.stock_reconciliation.test_stock_reconciliation import (
			create_stock_reconciliation,
		)

		create_inventory_dimension(
			reference_document="Store", dimension_name="Store", apply_to_all_doctypes=1
		)
		store = create_store("Reconciliation Store")
		item_code = make_item().name
		warehouse = "_Test Warehouse - _TC"
		receipt = make_stock_entry(
			item_code=item_code, target=warehouse, qty=10, rate=100, do_not_submit=True
		)
		receipt.items[0].to_store = store
		receipt.submit()

		reconcile = partial(create_stock_reconciliation, item_code=item_code, warehouse=warehouse)
		# a new qty, then only a new rate
		for row in ({"qty": 12, "rate": 100}, {"qty": 10, "rate": 120}):
			self.assertRaisesRegex(
				frappe.ValidationError, "have stock with the inventory dimension", reconcile, **row
			)

		issue = make_stock_entry(item_code=item_code, source=warehouse, qty=10, do_not_submit=True)
		issue.items[0].store = store
		issue.submit()
		make_stock_entry(item_code=item_code, target=warehouse, qty=5, rate=100)

		# the stock left has no dimension
		reconciliation = reconcile(qty=8, rate=100)
		self.assertEqual(
			get_voucher_sl_entries(reconciliation.name, ["qty_after_transaction"])[0].qty_after_transaction, 8
		)

	def test_reconciliation_at_zero_total_checks_stock_with_a_dimension(self):
		from erpnext.stock.doctype.stock_reconciliation.test_stock_reconciliation import (
			create_stock_reconciliation,
		)

		create_inventory_dimension(
			reference_document="Store", dimension_name="Store", apply_to_all_doctypes=1
		)
		store = create_store("Reconciliation Store")
		item_code = make_item().name
		warehouse = "_Test Warehouse - _TC"
		receipt = make_stock_entry(
			item_code=item_code, target=warehouse, qty=10, rate=100, do_not_submit=True
		)
		receipt.items[0].to_store = store
		receipt.submit()
		# without the store, so the store keeps its 10
		make_stock_entry(item_code=item_code, source=warehouse, qty=10)

		reconciliation = create_stock_reconciliation(
			item_code=item_code, warehouse=warehouse, qty=2, rate=100, do_not_save=True
		)
		self.assertRaisesRegex(
			frappe.ValidationError, "have stock with the inventory dimension", reconciliation.insert
		)

		# the store has 10, although the total after its last entry is zero
		reconciliation.items[0].store = store
		self.assertRaisesRegex(frappe.ValidationError, "performing opening entries", reconciliation.insert)

		# an entry with a dimension adds to it
		reconciliation.items[0].store = create_store("Other Reconciliation Store")
		reconciliation.insert()

	def test_reconciliation_of_a_batch_at_zero_total_checks_stock_with_a_dimension(self):
		from erpnext.stock.doctype.stock_reconciliation.test_stock_reconciliation import (
			create_stock_reconciliation,
		)

		create_inventory_dimension(
			reference_document="Store", dimension_name="Store", apply_to_all_doctypes=1
		)
		store = create_store("Reconciliation Store")
		warehouse = "_Test Warehouse - _TC"
		item_code = make_item(
			properties={"has_batch_no": 1, "create_new_batch": 1, "batch_number_series": "RCZ-.#####"}
		).name
		receipt = make_stock_entry(
			item_code=item_code, target=warehouse, qty=10, rate=100, do_not_submit=True
		)
		receipt.items[0].to_store = store
		receipt.submit()
		receipt.reload()
		batch = {
			"batch_no": get_batch_from_bundle(receipt.items[0].serial_and_batch_bundle),
			"use_serial_batch_fields": 1,
		}
		# without the store, so the store keeps its 10
		make_stock_entry(item_code=item_code, source=warehouse, qty=10, **batch)

		for selected_store, message in (
			(None, "have stock with the inventory dimension"),
			(store, "without the selected inventory dimension"),
		):
			reconciliation = create_stock_reconciliation(
				item_code=item_code, warehouse=warehouse, qty=2, rate=100, do_not_save=True, **batch
			)
			reconciliation.items[0].store = selected_store
			self.assertRaisesRegex(frappe.ValidationError, message, reconciliation.insert)

	def test_reconciliation_checks_stock_that_cancels_out_in_the_total_of_a_dimension(self):
		from erpnext.stock.doctype.stock_reconciliation.test_stock_reconciliation import (
			create_stock_reconciliation,
		)

		for reference_document, dimension_name in (("Store", "Store"), ("Cost Center", "Reco Cost Center")):
			create_inventory_dimension(
				reference_document=reference_document, dimension_name=dimension_name, apply_to_all_doctypes=1
			)

		store, other_store = create_store("Reconciliation Store"), create_store("Other Reconciliation Store")
		cost_center, other_cost_center = "_Test Cost Center - _TC", "_Test Cost Center 2 - _TC"
		warehouse = "_Test Warehouse - _TC"

		def move(item_code, qty, store, cost_center, **batch):
			entry = make_stock_entry(
				item_code=item_code,
				target=warehouse if qty > 0 else None,
				source=warehouse if qty < 0 else None,
				qty=abs(qty),
				rate=100,
				do_not_submit=True,
				**batch,
			)
			prefix = "to_" if qty > 0 else ""
			entry.items[0].update({f"{prefix}store": store, f"{prefix}reco_cost_center": cost_center})
			entry.submit()

		def assert_refused(message, item_code, dimensions, **batch):
			reconciliation = create_stock_reconciliation(
				item_code=item_code, warehouse=warehouse, qty=8, rate=100, do_not_save=True, **batch
			)
			reconciliation.items[0].update(dimensions)
			self.assertRaisesRegex(frappe.ValidationError, message, reconciliation.insert)

		item_code = make_item().name
		move(item_code, 5, store, None)
		move(item_code, -5, store, cost_center)
		assert_refused("performing opening entries", item_code, {"store": store})

		item_code = make_item(properties={"has_batch_no": 1}).name
		batch = {
			"batch_no": frappe.get_doc(doctype="Batch", item=item_code, batch_id=item_code).insert().name,
			"use_serial_batch_fields": 1,
		}
		# the total of each store and of each cost center is zero
		move(item_code, 5, store, cost_center, **batch)
		move(item_code, 5, other_store, other_cost_center, **batch)
		move(item_code, -5, store, other_cost_center, **batch)
		move(item_code, -5, other_store, cost_center, **batch)
		assert_refused(
			"without the selected inventory dimension",
			item_code,
			{"store": store, "reco_cost_center": cost_center},
			**batch,
		)

	def test_backdated_entry_with_a_dimension_before_a_reconciliation_is_refused(self):
		from erpnext.stock.doctype.stock_reconciliation.test_stock_reconciliation import (
			create_stock_reconciliation,
		)

		create_inventory_dimension(
			reference_document="Store", dimension_name="Store", apply_to_all_doctypes=1
		)
		item_code = make_item().name
		receive = partial(make_stock_entry, item_code=item_code, target="_Test Warehouse - _TC", rate=100)
		receive(qty=10, posting_date=add_days(nowdate(), -5))
		reconciliation = create_stock_reconciliation(
			item_code=item_code, qty=5, rate=100, posting_date=add_days(nowdate(), -3)
		)
		# without the dimension it is allowed
		receive(qty=2, posting_date=add_days(nowdate(), -4))

		def receive_in_store(days):
			receipt = receive(qty=8, posting_date=add_days(nowdate(), days), do_not_submit=True)
			receipt.items[0].to_store = create_store("Reconciliation Store")
			receipt.submit()

		self.assertRaisesRegex(
			frappe.ValidationError,
			"without the inventory dimension",
			receive_in_store,
			-4,
		)
		receive_in_store(-2)

		reconciliation.cancel()
		receive_in_store(-4)

	def test_backdated_transfer_that_cancels_out_in_the_total_of_each_dimension_is_refused(self):
		from erpnext.stock.doctype.stock_reconciliation.test_stock_reconciliation import (
			create_stock_reconciliation,
		)

		for reference_document, dimension_name in (("Store", "Store"), ("Cost Center", "Reco Cost Center")):
			create_inventory_dimension(
				reference_document=reference_document, dimension_name=dimension_name, apply_to_all_doctypes=1
			)

		stores = create_store("Reconciliation Store"), create_store("Other Reconciliation Store")
		cost_centers = "_Test Cost Center - _TC", "_Test Cost Center 2 - _TC"
		item_code, warehouse = make_item().name, "_Test Warehouse - _TC"
		make_stock_entry(
			item_code=item_code, target=warehouse, qty=10, rate=100, posting_date=add_days(nowdate(), -5)
		)
		create_stock_reconciliation(
			item_code=item_code, qty=5, rate=100, posting_date=add_days(nowdate(), -3)
		)

		transfer = make_stock_entry(
			item_code=item_code,
			source=warehouse,
			target=warehouse,
			qty=4,
			posting_date=add_days(nowdate(), -4),
			do_not_save=True,
		)
		transfer.append("items", transfer.items[0].as_dict(no_default_fields=True))
		# the stores swap their cost centers, so the total of each one stays zero
		for row, store, source, target in zip(
			transfer.items, stores, cost_centers, reversed(cost_centers), strict=True
		):
			row.update(
				{"store": store, "to_store": store, "reco_cost_center": source, "to_reco_cost_center": target}
			)

		self.assertRaisesRegex(frappe.ValidationError, "without the inventory dimension", transfer.submit)

	def test_cancellation_before_a_reconciliation_without_the_dimension(self):
		from erpnext.stock.doctype.stock_reconciliation.test_stock_reconciliation import (
			create_stock_reconciliation,
		)

		create_inventory_dimension(
			reference_document="Store", dimension_name="Store", apply_to_all_doctypes=1
		)
		store = create_store("Reconciliation Store")
		warehouse = "_Test Warehouse - _TC"
		posting = {"posting_date": add_days(nowdate(), -3), "posting_time": "10:00:00"}

		def move(item_code, fieldname=None, **args):
			entry = make_stock_entry(item_code=item_code, qty=10, do_not_submit=True, **posting, **args)
			if fieldname:
				entry.items[0].set(fieldname, store)
			entry.submit()
			return entry.reload()

		receive = partial(move, target=warehouse, rate=100)
		reconcile = partial(create_stock_reconciliation, qty=8, rate=100, **posting)

		# all at the same time: the reconciliation is later, as it was made later
		item_code = make_item().name
		receive(item_code, "to_store")
		issue = move(item_code, "store", source=warehouse)
		receive(item_code)
		reconcile(item_code=item_code)
		self.assertRaisesRegex(frappe.ValidationError, "without the inventory dimension", issue.cancel)

		# the reconciliation of one batch does not count the others
		batch_item = make_item(
			properties={"has_batch_no": 1, "create_new_batch": 1, "batch_number_series": "RCD-.#####"}
		).name
		receive(batch_item, "to_store")
		in_store = receive(batch_item, "to_store")
		counted = receive(batch_item)
		reconcile(
			item_code=batch_item,
			batch_no=get_batch_from_bundle(counted.items[0].serial_and_batch_bundle),
			use_serial_batch_fields=1,
			reconcile_all_serial_batch=0,
		)
		in_store.cancel()
		self.assertEqual(in_store.docstatus, 2)

	def test_reconciliation_checks_the_dimension_of_the_counted_batch(self):
		from erpnext.stock.doctype.stock_reconciliation.test_stock_reconciliation import (
			create_stock_reconciliation,
		)

		create_inventory_dimension(
			reference_document="Store", dimension_name="Store", apply_to_all_doctypes=1
		)
		store = create_store("Reconciliation Store")
		warehouse = "_Test Warehouse - _TC"
		item_code = make_item(
			properties={"has_batch_no": 1, "create_new_batch": 1, "batch_number_series": "RCB-.#####"}
		).name
		batches = []
		for to_store in (store, None):
			receipt = make_stock_entry(
				item_code=item_code, target=warehouse, qty=10, rate=100, do_not_submit=True
			)
			receipt.items[0].to_store = to_store
			receipt.submit()
			receipt.reload()
			batches.append(get_batch_from_bundle(receipt.items[0].serial_and_batch_bundle))

		batch_in_store, other_batch = batches
		reconcile = partial(
			create_stock_reconciliation,
			item_code=item_code,
			warehouse=warehouse,
			rate=100,
			reconcile_all_serial_batch=0,
		)
		# the batch in the row, then in a bundle
		for use_serial_batch_fields, qty in ((1, 8), (0, 6)):
			count = partial(reconcile, qty=qty, use_serial_batch_fields=use_serial_batch_fields)
			self.assertRaisesRegex(
				frappe.ValidationError,
				"have stock with the inventory dimension",
				count,
				batch_no=batch_in_store,
			)

			reconciliation = count(batch_no=other_batch)
			entries = get_voucher_sl_entries(reconciliation.name, ["store", "qty_after_transaction"])
			self.assertFalse(any(entry.store for entry in entries))
			self.assertEqual(entries[-1].qty_after_transaction, 10 + qty)

		for use_serial_batch_fields, qty in ((1, 9), (0, 7)):
			count = partial(
				reconcile, qty=qty, use_serial_batch_fields=use_serial_batch_fields, do_not_save=True
			)
			# the batch has no stock in the store
			reconciliation = count(batch_no=other_batch)
			reconciliation.items[0].store = store
			self.assertRaisesRegex(
				frappe.ValidationError, "without the selected inventory dimension", reconciliation.insert
			)

			reconciliation = count(batch_no=batch_in_store)
			reconciliation.items[0].store = store
			reconciliation.submit()
			entries = get_voucher_sl_entries(reconciliation.name, ["store", "qty_after_transaction"])
			self.assertEqual({entry.store for entry in entries}, {store})
			# the other batch has 6
			self.assertEqual(entries[-1].qty_after_transaction, 6 + qty)

		# the batch is counted twice, once with a dimension and once without it
		reconciliation = reconcile(
			qty=12, batch_no=batch_in_store, use_serial_batch_fields=1, do_not_save=True
		)
		reconciliation.append("items", reconciliation.items[0].as_dict(no_default_fields=True) | {"qty": 8})
		reconciliation.items[0].store = store
		self.assertRaisesRegex(frappe.ValidationError, "combination already entered", reconciliation.insert)

		# all batches are counted, whatever batch the row still names
		reconciliation = reconcile(qty=0, reconcile_all_serial_batch=1, do_not_save=True)
		reconciliation.items[0].batch_no = other_batch
		self.assertRaisesRegex(
			frappe.ValidationError, "have stock with the inventory dimension", reconciliation.insert
		)

	def test_reconciliation_of_stock_without_the_mandatory_dimension(self):
		from erpnext.stock.doctype.stock_reconciliation.test_stock_reconciliation import (
			create_stock_reconciliation,
		)

		create_inventory_dimension(
			reference_document="Store", dimension_name="Store", apply_to_all_doctypes=1
		)
		new_item, stocked_item = make_item().name, make_item().name
		make_stock_entry(item_code=stocked_item, target="_Test Warehouse - _TC", qty=5, rate=100)

		with patch_mandatory_store_dimension():
			self.assertRaisesRegex(
				frappe.ValidationError,
				"is mandatory for the Inventory Dimension",
				create_stock_reconciliation,
				item_code=new_item,
				qty=8,
				rate=100,
			)
			reconciliation = create_stock_reconciliation(item_code=stocked_item, qty=8, rate=100)

		self.assertEqual(
			get_voucher_sl_entries(reconciliation.name, ["qty_after_transaction"])[0].qty_after_transaction, 8
		)

		# the ledger is not checked for a dimension set up only for Stock Reconciliation
		with patch_mandatory_store_dimension(apply_to_all_doctypes=0):
			self.assertRaisesRegex(
				frappe.ValidationError,
				"is mandatory for the Inventory Dimension",
				create_stock_reconciliation,
				item_code=stocked_item,
				qty=9,
				rate=100,
			)

	def test_reconciliation_adds_a_serial_no_only_with_the_mandatory_dimension(self):
		from erpnext.stock.doctype.stock_reconciliation.test_stock_reconciliation import (
			create_stock_reconciliation,
		)

		create_inventory_dimension(
			reference_document="Store", dimension_name="Store", apply_to_all_doctypes=1
		)
		item_code = make_item(properties={"has_serial_no": 1, "serial_no_series": "RMS-.#####"}).name
		receipt = make_stock_entry(item_code=item_code, target="_Test Warehouse - _TC", qty=1, rate=100)
		receipt.reload()
		serial_nos = get_serial_nos_from_bundle(receipt.items[0].serial_and_batch_bundle)
		new_serial_no = frappe.get_doc(
			{
				"doctype": "Serial No",
				"serial_no": "RMS-NEW",
				"item_code": item_code,
				"company": "_Test Company",
			}
		).insert()

		reconcile = partial(
			create_stock_reconciliation, item_code=item_code, rate=120, reconcile_all_serial_batch=0
		)
		with patch_mandatory_store_dimension():
			self.assertRaisesRegex(
				frappe.ValidationError,
				"is mandatory for the Inventory Dimension",
				reconcile,
				qty=2,
				serial_no=[*serial_nos, new_serial_no.name],
			)
			self.assertEqual(reconcile(qty=1, serial_no=serial_nos).docstatus, 1)

	def test_reconciliation_counts_serial_no_without_the_dimension_of_another(self):
		from erpnext.stock.doctype.stock_reconciliation.test_stock_reconciliation import (
			create_stock_reconciliation,
		)

		create_inventory_dimension(
			reference_document="Store", dimension_name="Store", apply_to_all_doctypes=1
		)
		warehouse = "_Test Warehouse - _TC"
		item_code = make_item(properties={"has_serial_no": 1, "serial_no_series": "RCS-.#####"}).name
		for to_store in (create_store("Reconciliation Store"), None):
			receipt = make_stock_entry(
				item_code=item_code, target=warehouse, qty=1, rate=100, do_not_submit=True
			)
			receipt.items[0].to_store = to_store
			receipt.submit()
			receipt.reload()

		serial_nos = get_serial_nos_from_bundle(receipt.items[0].serial_and_batch_bundle)
		reconciliation = create_stock_reconciliation(
			item_code=item_code,
			warehouse=warehouse,
			qty=1,
			rate=120,
			serial_no=serial_nos,
			reconcile_all_serial_batch=0,
		)
		entries = get_voucher_sl_entries(reconciliation.name, ["store", "actual_qty"])
		self.assertEqual(
			[(entry.store or None, entry.actual_qty) for entry in entries], [(None, -1), (None, 1)]
		)

	def test_reconciliation_of_a_batch_under_a_dimension_with_autoincrement_names(self):
		from erpnext.stock.doctype.stock_reconciliation.test_stock_reconciliation import (
			create_stock_reconciliation,
		)
		from erpnext.stock.utils import get_stock_balance

		dimension = create_inventory_dimension(
			reference_document="Ledger Health", dimension_name="Reco Health", apply_to_all_doctypes=1
		)
		# set in the database only, so that the rollback keeps it out of other tests
		dimension.db_set("fetch_from_parent", "parent_health")
		frappe.local.request_cache.clear()

		value = frappe.get_doc(doctype="Ledger Health").insert().name
		self.assertIsInstance(value, int)
		warehouse = "_Test Warehouse - _TC"
		for on_row in (True, False):
			item_code = make_item(
				properties={"has_batch_no": 1, "create_new_batch": 1, "batch_number_series": "RCA-.#####"}
			).name
			receipt = make_stock_entry(
				item_code=item_code, target=warehouse, qty=10, rate=100, do_not_submit=True
			)
			receipt.items[0].to_reco_health = value
			receipt.submit()
			receipt.reload()

			reconciliation = create_stock_reconciliation(
				item_code=item_code,
				qty=8,
				rate=100,
				batch_no=get_batch_from_bundle(receipt.items[0].serial_and_batch_bundle),
				use_serial_batch_fields=1,
				do_not_save=True,
			)
			if on_row:
				reconciliation.items[0].reco_health = value
			else:
				reconciliation.parent_health = value
			reconciliation.submit()

			entries = get_voucher_sl_entries(reconciliation.name, ["reco_health"])
			self.assertEqual({entry.reco_health for entry in entries}, {str(value)})
			self.assertEqual(get_stock_balance(item_code, warehouse), 8)

	def test_reconciliation_takes_the_dimension_from_parent_only_for_a_batch_that_has_it(self):
		from erpnext.stock.doctype.stock_reconciliation.test_stock_reconciliation import (
			create_stock_reconciliation,
		)

		dimension = create_inventory_dimension(
			reference_document="Cost Center", dimension_name="Reco Cost Center", apply_to_all_doctypes=1
		)
		batch_item = make_item(
			properties={"has_batch_no": 1, "create_new_batch": 1, "batch_number_series": "RCC-.#####"}
		).name
		cost_center = "_Test Cost Center - _TC"
		item_code = make_item().name
		make_stock_entry(item_code=item_code, target="_Test Warehouse - _TC", qty=5, rate=100)
		# the total of the item after the count, 8 are received of each batch
		rows = [({"item_code": item_code}, None, 6)]
		for value, total_qty in ((cost_center, 14), (None, 12)):
			receipt = make_stock_entry(
				item_code=batch_item, target="_Test Warehouse - _TC", qty=8, rate=100, do_not_submit=True
			)
			receipt.items[0].to_reco_cost_center = value
			receipt.submit()
			receipt.reload()
			batch_no = get_batch_from_bundle(receipt.items[0].serial_and_batch_bundle)
			rows.append(
				(
					{"item_code": batch_item, "batch_no": batch_no, "use_serial_batch_fields": 1},
					value,
					total_qty,
				)
			)

		# set in the database only, so that the rollback keeps it out of other tests
		dimension.db_set("fetch_from_parent", "Cost Center")
		frappe.local.request_cache.clear()
		for row, expected, total_qty in rows:
			reconciliation = create_stock_reconciliation(
				qty=6, rate=100, cost_center=cost_center, reconcile_all_serial_batch=0, **row
			)
			entries = get_voucher_sl_entries(
				reconciliation.name, ["reco_cost_center", "qty_after_transaction"]
			)
			self.assertEqual({entry.reco_cost_center or None for entry in entries}, {expected})
			self.assertEqual(entries[-1].qty_after_transaction, total_qty)

	def test_opening_count_with_the_dimension_of_the_parent_posts_its_qty(self):
		from erpnext.stock.doctype.stock_reconciliation.test_stock_reconciliation import (
			create_stock_reconciliation,
		)

		dimension = create_inventory_dimension(
			reference_document="Cost Center", dimension_name="Reco Cost Center", apply_to_all_doctypes=1
		)
		# set in the database only, so that the rollback keeps it out of other tests
		dimension.db_set("fetch_from_parent", "Cost Center")
		frappe.local.request_cache.clear()

		cost_center = "_Test Cost Center - _TC"
		reconciliation = create_stock_reconciliation(
			item_code=make_item().name, qty=8, rate=100, cost_center=cost_center
		)
		entry = get_voucher_sl_entries(
			reconciliation.name, ["reco_cost_center", "actual_qty", "qty_after_transaction", "stock_value"]
		)[0]
		self.assertEqual(entry.reco_cost_center, cost_center)
		self.assertEqual((entry.actual_qty, entry.qty_after_transaction, entry.stock_value), (8, 8, 800))

		# a receipt that another user posts after the count was validated
		reconciliation = create_stock_reconciliation(
			item_code=make_item().name, qty=8, rate=100, cost_center=cost_center, do_not_submit=True
		)
		with patch.object(
			type(reconciliation),
			"get_earlier_entries",
			lambda self, row, for_update=False: [("New Entry", 5)] if for_update else [],
		):
			self.assertRaisesRegex(frappe.ValidationError, "in the meantime", reconciliation.submit)

	def test_standard_cost_opening_count_with_a_dimension(self):
		from erpnext.stock.doctype.stock_reconciliation.test_stock_reconciliation import (
			create_stock_reconciliation,
		)
		from erpnext.stock.utils import get_stock_balance

		# an older dimension has another fieldname in the ledger than in the row
		create_inventory_dimension(
			reference_document="Store",
			dimension_name="Counted Store",
			target_fieldname="ledger_store",
			apply_to_all_doctypes=1,
		)
		store = create_store("Reconciliation Store")
		warehouse = "_Test Warehouse - _TC"
		item_code = make_item(properties={"valuation_method": "Standard Cost"}).name

		def reconcile(qty, days):
			reconciliation = create_stock_reconciliation(
				item_code=item_code,
				qty=qty,
				rate=100,
				posting_date=add_days(nowdate(), days),
				do_not_save=True,
			)
			reconciliation.items[0].counted_store = store
			reconciliation.submit()
			return reconciliation

		def receive(qty, days):
			make_stock_entry(
				item_code=item_code, target=warehouse, qty=qty, posting_date=add_days(nowdate(), days)
			)

		reconciliation = reconcile(8, -3)
		entry = get_voucher_sl_entries(
			reconciliation.name, ["ledger_store", "actual_qty", "qty_after_transaction", "stock_value"]
		)[0]
		self.assertEqual(
			(entry.ledger_store, entry.actual_qty, entry.qty_after_transaction, entry.stock_value),
			(store, 8, 8, 800),
		)

		receive(2, -2)
		self.assertEqual(get_stock_balance(item_code, warehouse), 10)

		# as an older repost of an entry before the count left it
		reconciliation.items[0].db_set("current_qty", 5)
		reconciliation.reload()
		reconciliation.cancel()
		self.assertEqual(get_stock_balance(item_code, warehouse), 2)

	def test_entries_around_counts_with_a_dimension(self):
		from erpnext.stock.doctype.stock_reconciliation.test_stock_reconciliation import (
			create_stock_reconciliation,
		)
		from erpnext.stock.report.stock_ledger_invariant_check.stock_ledger_invariant_check import get_data

		create_inventory_dimension(
			reference_document="Store", dimension_name="Store", apply_to_all_doctypes=1
		)
		warehouse = "_Test Warehouse - _TC"
		item_code = make_item(properties={"valuation_method": "Standard Cost"}).name
		frappe.get_doc(
			{
				"doctype": "Item Standard Cost",
				"item_code": item_code,
				"company": "_Test Company",
				"effective_date": add_days(nowdate(), -9),
				"standard_rate": 100,
			}
		).submit()

		counts = []
		for store, qty, days in (("Store A", 8, -5), ("Store B", 4, -4)):
			count = create_stock_reconciliation(
				item_code=item_code,
				qty=qty,
				rate=100,
				posting_date=add_days(nowdate(), days),
				do_not_save=True,
			)
			count.items[0].store = create_store(store)
			count.submit()
			counts.append(count)

		make_stock_entry(item_code=item_code, target=warehouse, qty=5, posting_date=add_days(nowdate(), -7))
		counts[0].reload()
		row = counts[0].items[0]
		self.assertEqual((row.current_qty, flt(row.quantity_difference), row.amount_difference), (0, 8, 800))
		entries = get_data(frappe._dict(item_code=item_code, warehouse=warehouse))
		self.assertEqual([entry.expected_qty_after_transaction for entry in entries], [5, 13, 17])
		self.assertFalse(any(entry.difference_in_qty for entry in entries))

		make_stock_entry(item_code=item_code, source=warehouse, qty=12, posting_date=add_days(nowdate(), -3))
		self.assertRaises(NegativeStockError, counts[0].cancel)

	def test_recreate_ledger_of_a_standard_cost_revaluation_with_the_dimension_of_the_parent(self):
		from erpnext.stock.doctype.item_standard_cost.test_item_standard_cost import (
			create_item_standard_cost,
		)
		from erpnext.stock.utils import get_stock_balance

		dimension = create_inventory_dimension(
			reference_document="Cost Center", dimension_name="Reco Cost Center", apply_to_all_doctypes=1
		)
		# set in the database only, so that the rollback keeps it out of other tests
		dimension.db_set("fetch_from_parent", "Cost Center")
		frappe.local.request_cache.clear()

		item_code = make_item(properties={"valuation_method": "Standard Cost"}).name
		create_item_standard_cost(item_code, 100, effective_date=add_days(nowdate(), -5))
		make_stock_entry(
			item_code=item_code,
			target="_Test Warehouse - _TC",
			qty=10,
			posting_date=add_days(nowdate(), -3),
		)
		standard_cost = create_item_standard_cost(item_code, 120, effective_date=nowdate())

		recreate_reconciliation_ledger(standard_cost.revaluation_entry)
		self.assertEqual(
			get_stock_balance(item_code, "_Test Warehouse - _TC", with_valuation_rate=True), (10, 120)
		)

	def test_recreate_ledger_of_a_count_with_a_dimension_left_out_by_its_condition(self):
		from erpnext.stock.doctype.stock_reconciliation.test_stock_reconciliation import (
			create_stock_reconciliation,
		)
		from erpnext.stock.utils import get_stock_balance

		create_inventory_dimension(
			reference_document="Store", dimension_name="Store", apply_to_all_doctypes=1
		)
		dimension = create_inventory_dimension(
			reference_document="Cost Center", dimension_name="Reco Cost Center", apply_to_all_doctypes=1
		)
		# set in the database only, so that the rollback keeps it out of other tests
		dimension.db_set(
			{
				"apply_to_all_doctypes": 0,
				"document_type": "Stock Reconciliation Item",
				"condition": "doc.qty > 10",
			}
		)
		frappe.local.request_cache.clear()

		item_code = make_item().name
		store, cost_center = create_store("Reconciliation Store"), "_Test Cost Center - _TC"
		reconciliation = create_stock_reconciliation(item_code=item_code, qty=8, rate=100, do_not_save=True)
		reconciliation.items[0].store = store
		reconciliation.submit()
		# older versions posted the count without the dimension that its condition leaves out
		reconciliation.items[0].db_set("reco_cost_center", cost_center)

		recreate_reconciliation_ledger(reconciliation.name)
		entry = frappe.db.get_value(
			"Stock Ledger Entry",
			{"voucher_no": reconciliation.name, "is_cancelled": 0},
			["store", "reco_cost_center", "actual_qty"],
		)
		self.assertEqual(entry, (store, None, 8))
		self.assertEqual(get_stock_balance(item_code, "_Test Warehouse - _TC"), 8)

		# a dimension that was posted is not dropped
		dimension.db_set("condition", "doc.qty > 5")
		frappe.local.request_cache.clear()
		recreate_reconciliation_ledger(reconciliation.name)
		dimension.db_set("condition", "doc.qty > 10")
		frappe.local.request_cache.clear()
		self.assertRaisesRegex(
			frappe.ValidationError,
			"cannot be used for this row",
			recreate_reconciliation_ledger,
			reconciliation.name,
		)

	def test_recreate_ledger_of_a_count_that_moved_no_qty(self):
		from erpnext.stock.doctype.stock_reconciliation.test_stock_reconciliation import (
			create_stock_reconciliation,
		)
		from erpnext.stock.utils import get_stock_balance

		dimension = create_inventory_dimension(
			reference_document="Cost Center", dimension_name="Reco Cost Center", apply_to_all_doctypes=1
		)
		# set in the database only, so that the rollback keeps it out of other tests
		dimension.db_set(
			{
				"apply_to_all_doctypes": 0,
				"document_type": "Stock Reconciliation Item",
				"istable": 1,
				"fetch_from_parent": "Cost Center",
			}
		)
		frappe.local.request_cache.clear()

		warehouse = "_Test Warehouse - _TC"
		item_code = make_item().name
		make_stock_entry(item_code=item_code, target=warehouse, qty=10, rate=100)
		cost_center = "_Test Cost Center - _TC"
		reconciliation = create_stock_reconciliation(
			item_code=item_code, qty=10, rate=120, cost_center=cost_center
		)
		# as an older version posted it
		reconciliation.items[0].db_set("reco_cost_center", cost_center)
		entry = {"voucher_no": reconciliation.name}
		frappe.db.set_value("Stock Ledger Entry", entry, "reco_cost_center", cost_center)
		recreate_reconciliation_ledger(reconciliation.name)
		entry = frappe.db.get_value(
			"Stock Ledger Entry",
			{"voucher_no": reconciliation.name, "is_cancelled": 0},
			["reco_cost_center", "actual_qty"],
		)
		self.assertEqual(entry, (cost_center, 0))
		self.assertEqual(get_stock_balance(item_code, warehouse), 10)

	def test_count_whose_dimension_condition_is_false_is_refused(self):
		from erpnext.stock.doctype.stock_reconciliation.test_stock_reconciliation import (
			create_stock_reconciliation,
		)
		from erpnext.stock.utils import get_stock_balance

		dimension = create_inventory_dimension(
			reference_document="Store", dimension_name="Store", apply_to_all_doctypes=1
		)
		# set in the database only, so that the rollback keeps it out of other tests
		dimension.db_set(
			{
				"apply_to_all_doctypes": 0,
				"document_type": "Stock Reconciliation Item",
				"condition": "doc.qty > 10",
			}
		)
		frappe.local.request_cache.clear()

		item_code = make_item().name
		make_stock_entry(item_code=item_code, target="_Test Warehouse - _TC", qty=8, rate=100)
		reconciliation = create_stock_reconciliation(item_code=item_code, qty=9, rate=100, do_not_save=True)
		reconciliation.items[0].store = create_store("Reconciliation Store")
		self.assertRaisesRegex(frappe.ValidationError, "cannot be used for this row", reconciliation.submit)

		# a dimension of another document does not apply to the row
		dimension.db_set("document_type", "Stock Entry Detail")
		frappe.local.request_cache.clear()
		reconciliation = create_stock_reconciliation(item_code=item_code, qty=9, rate=100, do_not_save=True)
		reconciliation.items[0].store = "Reconciliation Store"
		reconciliation.submit()
		self.assertEqual(reconciliation.items[0].current_qty, 8)
		self.assertEqual(get_stock_balance(item_code, "_Test Warehouse - _TC"), 9)

	def test_opening_count_with_a_dimension_equal_to_the_stock_of_the_warehouse(self):
		from erpnext.stock.doctype.stock_reconciliation.test_stock_reconciliation import (
			create_stock_reconciliation,
		)
		from erpnext.stock.utils import get_stock_balance

		create_inventory_dimension(
			reference_document="Store", dimension_name="Store", apply_to_all_doctypes=1
		)
		item_code = make_item().name
		for store in ("Reconciliation Store", "Other Reconciliation Store"):
			reconciliation = create_stock_reconciliation(
				item_code=item_code, qty=8, rate=100, do_not_save=True
			)
			reconciliation.items[0].store = create_store(store)
			reconciliation.submit()

		self.assertEqual(get_stock_balance(item_code, "_Test Warehouse - _TC"), 16)

	def test_recreate_ledger_of_a_count_that_was_skipped(self):
		from erpnext.stock.doctype.stock_reconciliation.test_stock_reconciliation import (
			create_stock_reconciliation,
		)
		from erpnext.stock.utils import get_stock_balance

		create_inventory_dimension(
			reference_document="Store", dimension_name="Store", apply_to_all_doctypes=1
		)
		warehouse = "_Test Warehouse - _TC"
		item_code, other_item = make_item().name, make_item().name
		make_stock_entry(item_code=item_code, target=warehouse, qty=8, rate=100)
		reconciliation = create_stock_reconciliation(item_code=item_code, qty=8, rate=100, do_not_save=True)
		reconciliation.items[0].store = create_store("Reconciliation Store")
		reconciliation.append(
			"items", {"item_code": other_item, "warehouse": warehouse, "qty": 5, "valuation_rate": 100}
		)
		reconciliation.submit()
		# older versions posted no entry for a count that equals the stock of the warehouse
		frappe.db.delete("Stock Ledger Entry", {"voucher_no": reconciliation.name, "item_code": item_code})

		recreate_reconciliation_ledger(reconciliation.name)
		self.assertEqual(get_stock_balance(item_code, warehouse), 8)
		self.assertEqual(get_stock_balance(other_item, warehouse), 5)

	def test_zero_count_with_a_dimension_is_refused(self):
		from erpnext.stock.doctype.stock_reconciliation.test_stock_reconciliation import (
			create_stock_reconciliation,
		)

		create_inventory_dimension(
			reference_document="Store", dimension_name="Store", apply_to_all_doctypes=1
		)
		for valuation_method in ("Standard Cost", "FIFO", "Moving Average"):
			item_code = make_item(properties={"valuation_method": valuation_method}).name
			create_stock_reconciliation(
				item_code=item_code, qty=8, rate=100, posting_date=add_days(nowdate(), -1)
			)
			reconciliation = create_stock_reconciliation(
				item_code=item_code, qty=0, rate=120, do_not_save=True
			)
			reconciliation.items[0].store = create_store("Reconciliation Store")
			self.assertRaisesRegex(frappe.ValidationError, "to count as 0", reconciliation.insert)

	def test_value_without_stock_is_written_off_with_a_dimension(self):
		from erpnext.stock.doctype.stock_reconciliation.test_stock_reconciliation import (
			create_stock_reconciliation,
		)

		create_inventory_dimension(
			reference_document="Store", dimension_name="Store", apply_to_all_doctypes=1
		)
		item_code = make_item().name
		warehouse = "_Test Warehouse - _TC"
		posting_date = add_days(nowdate(), -1)
		receipt = make_stock_entry(
			item_code=item_code, target=warehouse, qty=10, rate=100, posting_date=posting_date
		)
		make_stock_entry(item_code=item_code, source=warehouse, qty=10, posting_date=posting_date)
		frappe.db.set_value(
			"Stock Ledger Entry", {"voucher_no": receipt.name}, "stock_value_difference", 1500
		)

		reconciliation = create_stock_reconciliation(item_code=item_code, qty=0, rate=0, do_not_save=True)
		reconciliation.items[0].update(
			{"store": create_store("Reconciliation Store"), "allow_zero_valuation_rate": 1}
		)
		reconciliation.submit()
		entry = get_voucher_sl_entries(reconciliation.name, ["actual_qty", "stock_value_difference"])[0]
		self.assertEqual((entry.actual_qty, entry.stock_value_difference), (0, -500))

	def test_recreate_ledger_of_a_write_off_with_a_count_of_the_same_item(self):
		from erpnext.stock.doctype.stock_reconciliation.test_stock_reconciliation import (
			create_stock_reconciliation,
		)

		create_inventory_dimension(
			reference_document="Store", dimension_name="Store", apply_to_all_doctypes=1
		)
		item_code = make_item().name
		warehouse = "_Test Warehouse - _TC"
		posting_date = add_days(nowdate(), -1)
		receipt = make_stock_entry(
			item_code=item_code, target=warehouse, qty=10, rate=100, posting_date=posting_date
		)
		make_stock_entry(item_code=item_code, source=warehouse, qty=10, posting_date=posting_date)
		frappe.db.set_value(
			"Stock Ledger Entry", {"voucher_no": receipt.name}, "stock_value_difference", 1500
		)
		reconciliation = create_stock_reconciliation(item_code=item_code, qty=0, rate=0, do_not_save=True)
		reconciliation.items[0].update(
			{"store": create_store("Reconciliation Store"), "allow_zero_valuation_rate": 1}
		)
		reconciliation.append(
			"items", {"item_code": item_code, "warehouse": warehouse, "qty": 3, "valuation_rate": 100}
		)
		reconciliation.submit()
		reconciliation.reload().recalculate_difference_amount_from_ledger()
		recreate_reconciliation_ledger(reconciliation.name)

		written_off = {
			"voucher_no": reconciliation.name,
			"is_adjustment_entry": 1,
			"is_cancelled": 0,
		}
		self.assertEqual(
			frappe.db.get_value("Stock Ledger Entry", written_off, "stock_value_difference"), -500
		)

	def test_standard_cost_zero_count_with_a_dimension_of_another_doctype(self):
		from erpnext.stock.doctype.stock_reconciliation.test_stock_reconciliation import (
			create_stock_reconciliation,
		)
		from erpnext.stock.utils import get_stock_balance

		item_code = make_item(properties={"valuation_method": "Standard Cost"}).name
		create_stock_reconciliation(
			item_code=item_code, qty=8, rate=100, posting_date=add_days(nowdate(), -1)
		)
		dimension = create_inventory_dimension(
			reference_document="Store", dimension_name="Store", apply_to_all_doctypes=1
		)
		# the rows of a Stock Reconciliation have a standard field with the same name
		# set in the database only, so that the rollback keeps it out of other tests
		dimension.db_set(
			{
				"apply_to_all_doctypes": 0,
				"document_type": "Stock Entry Detail",
				"source_fieldname": "item_group",
			}
		)
		frappe.local.request_cache.clear()

		create_stock_reconciliation(item_code=item_code, qty=0, rate=120)
		self.assertEqual(get_stock_balance(item_code, "_Test Warehouse - _TC"), 0)

	def test_count_with_a_dimension_before_a_row_without_one(self):
		from erpnext.stock.doctype.stock_reconciliation.test_stock_reconciliation import (
			create_stock_reconciliation,
		)
		from erpnext.stock.utils import get_stock_balance

		create_inventory_dimension(
			reference_document="Store", dimension_name="Store", apply_to_all_doctypes=1
		)
		item_code = make_item().name
		make_stock_entry(item_code=item_code, target="_Test Warehouse - _TC", qty=8, rate=100)
		reconciliation = create_stock_reconciliation(item_code=item_code, qty=9, rate=100, do_not_save=True)
		reconciliation.items[0].store = create_store("Reconciliation Store")
		reconciliation.append(
			"items",
			{"item_code": item_code, "warehouse": "_Test Warehouse - _TC", "qty": 3, "valuation_rate": 100},
		)
		reconciliation.submit()
		self.assertEqual(get_stock_balance(item_code, "_Test Warehouse - _TC"), 12)

		reconciliation.cancel()
		self.assertEqual(get_stock_balance(item_code, "_Test Warehouse - _TC"), 8)

	def test_count_of_existing_stock_with_a_dimension_only_for_reconciliation(self):
		from erpnext.stock.doctype.stock_reconciliation.test_stock_reconciliation import (
			create_stock_reconciliation,
		)

		dimension = create_inventory_dimension(
			reference_document="Cost Center", dimension_name="Reco Cost Center", apply_to_all_doctypes=1
		)
		# set in the database only, so that the rollback keeps it out of other tests
		dimension.db_set(
			{
				"fetch_from_parent": "Cost Center",
				"apply_to_all_doctypes": 0,
				"document_type": "Stock Reconciliation Item",
			}
		)
		frappe.local.request_cache.clear()

		item_code = make_item().name
		make_stock_entry(item_code=item_code, target="_Test Warehouse - _TC", qty=5, rate=100)
		reconciliation = create_stock_reconciliation(
			item_code=item_code, qty=8, rate=100, cost_center="_Test Cost Center - _TC"
		)
		entry = get_voucher_sl_entries(reconciliation.name, ["reco_cost_center", "qty_after_transaction"])[0]
		self.assertFalse(entry.reco_cost_center)
		self.assertEqual(entry.qty_after_transaction, 8)

	def test_posted_count_does_not_take_the_dimension_of_the_parent_later(self):
		from erpnext.stock.doctype.stock_reconciliation.test_stock_reconciliation import (
			create_stock_reconciliation,
		)

		dimension = create_inventory_dimension(
			reference_document="Cost Center", dimension_name="Reco Cost Center", apply_to_all_doctypes=1
		)
		item_code = make_item().name
		make_stock_entry(item_code=item_code, target="_Test Warehouse - _TC", qty=5, rate=100)

		# set in the database only, so that the rollback keeps it out of other tests
		dimension.db_set("fetch_from_parent", "Cost Center")
		frappe.local.request_cache.clear()
		reconciliation = create_stock_reconciliation(
			item_code=item_code, qty=8, rate=100, cost_center="_Test Cost Center - _TC"
		)
		# as the repost leaves it once the receipt is cancelled
		reconciliation.items[0].db_set("current_qty", 0)

		frappe.get_doc(
			{
				"doctype": "Repost Item Valuation",
				"based_on": "Transaction",
				"voucher_type": reconciliation.doctype,
				"voucher_no": reconciliation.name,
				"recreate_stock_ledgers": 1,
			}
		).recreate_stock_ledger_entries()

		entry = frappe.db.get_value(
			"Stock Ledger Entry",
			{"voucher_no": reconciliation.name, "is_cancelled": 0},
			["reco_cost_center", "qty_after_transaction"],
			as_dict=True,
		)
		self.assertFalse(entry.reco_cost_center)
		self.assertEqual(entry.qty_after_transaction, 8)

		reconciliation.reload()
		reconciliation.cancel()
		entries = get_voucher_sl_entries(reconciliation.name, ["reco_cost_center"])
		self.assertFalse(any(entry.reco_cost_center for entry in entries))

	def test_dimension_condition_limits_rows(self):
		dimension = frappe._dict(name="Pallet", condition="doc.qty > 100", type_of_transaction="Both")
		module = "erpnext.stock.doctype.inventory_dimension.inventory_dimension"
		with patch(f"{module}.get_document_wise_inventory_dimensions", return_value=[dimension]):
			for qty, expected in ((5, []), (150, [dimension])):
				row = frappe._dict(doctype="Purchase Receipt Item", docstatus=1, qty=qty)
				self.assertEqual(
					get_evaluated_inventory_dimension(row, frappe._dict(actual_qty=qty)), expected
				)

	def test_dimension_condition_reads_field_values_only(self):
		stock_entry = make_stock_entry(
			item_code="_Test Item", target="_Test Warehouse - _TC", qty=7, basic_rate=100, do_not_submit=True
		)
		row = stock_entry.items[0]
		dimension = frappe._dict(
			name="Pallet",
			condition="parent.purpose == 'Material Receipt' and doc.qty == 7 and doc.doctype == 'Stock Entry Detail'",
			type_of_transaction="Both",
		)
		module = "erpnext.stock.doctype.inventory_dimension.inventory_dimension"
		with patch(f"{module}.get_document_wise_inventory_dimensions", return_value=[dimension]):
			evaluate = partial(
				get_evaluated_inventory_dimension, row, frappe._dict(actual_qty=7), stock_entry
			)
			self.assertEqual(evaluate(), [dimension])

			dimension.condition = "parent.db_set('remarks', 'Changed by condition') or True"
			self.assertRaises(TypeError, evaluate)

		self.assertNotEqual(
			frappe.db.get_value("Stock Entry", stock_entry.name, "remarks"), "Changed by condition"
		)

	def test_check_mandatory_depends_on_backend(self):
		doc = create_inventory_dimension(
			reference_document="Pallet",
			type_of_transaction="Outward",
			dimension_name="Pallet Backend",
			apply_to_all_doctypes=0,
			document_type="Delivery Note Item",
		)

		doc.reqd = 0
		doc.mandatory_depends_on_backend = "doc.qty > 0"
		doc.save()

		# The condition is enforced server-side, the custom field must not carry field-level `reqd`.
		self.assertFalse(
			frappe.db.get_value(
				"Custom Field", {"fieldname": "pallet_backend", "dt": "Delivery Note Item"}, "reqd"
			)
		)

		item_code = "Test Backend Dimension Item"
		create_item(item_code)
		warehouse = create_warehouse("Backend Dimension Warehouse")

		dn_doc = create_delivery_note(item_code=item_code, qty=5, warehouse=warehouse, do_not_save=True)

		# qty > 0 -> backend condition is met, so the dimension is mandatory and blocks the save.
		self.assertRaises(frappe.ValidationError, dn_doc.save)

		if not frappe.db.exists("Pallet", "Pallet Backend Value"):
			frappe.get_doc({"doctype": "Pallet", "pallet_name": "Pallet Backend Value"}).insert(
				ignore_permissions=True
			)

		dn_doc.items[0].pallet_backend = "Pallet Backend Value"
		dn_doc.save()

		# Reset so the always-true condition does not make the dimension mandatory for
		# subsequent Delivery Note tests sharing the same test database.
		doc.mandatory_depends_on_backend = ""
		doc.save()

	def test_backend_condition_keeps_the_source_field_gate(self):
		dimension = frappe._dict(
			source_fieldname="pallet", reqd=0, mandatory_depends_on_backend="doc.qty > 0"
		)
		fields = dict(get_mandatory_dimension_fields("Stock Entry Detail", dimension))
		self.assertEqual(fields["pallet"], "(doc.s_warehouse) and (doc.qty > 0)")

	def test_for_purchase_sales_and_stock_transaction(self):
		from erpnext.controllers.sales_and_purchase_return import make_return_doc

		create_inventory_dimension(
			reference_document="Store",
			type_of_transaction="Outward",
			dimension_name="Store",
			apply_to_all_doctypes=1,
		)

		item_code = "Test Inventory Dimension Item"
		create_item(item_code)
		warehouse = create_warehouse("Store Warehouse")
		rj_warehouse = create_warehouse("RJ Warehouse")

		if not frappe.db.exists("Store", "Rejected Store"):
			frappe.get_doc({"doctype": "Store", "store_name": "Rejected Store"}).insert(
				ignore_permissions=True
			)

		# Purchase Receipt -> Inward in Store 1
		pr_doc = make_purchase_receipt(
			item_code=item_code,
			warehouse=warehouse,
			qty=10,
			rejected_qty=5,
			rate=100,
			rejected_warehouse=rj_warehouse,
			do_not_submit=True,
		)

		pr_doc.items[0].store = "Store 1"
		pr_doc.items[0].rejected_store = "Rejected Store"
		pr_doc.save()
		pr_doc.submit()

		entries = frappe.get_all(
			"Stock Ledger Entry",
			filters={"voucher_no": pr_doc.name, "warehouse": warehouse},
			fields=["store"],
			order_by="creation",
		)

		self.assertEqual(entries[0].store, "Store 1")

		entries = frappe.get_all(
			"Stock Ledger Entry",
			filters={"voucher_no": pr_doc.name, "warehouse": rj_warehouse},
			fields=["store"],
			order_by="creation",
		)

		self.assertEqual(entries[0].store, "Rejected Store")

		# Stock Entry -> Transfer from Store 1 to Store 2
		se_doc = make_stock_entry(
			item_code=item_code, qty=10, from_warehouse=warehouse, to_warehouse=warehouse, do_not_save=True
		)

		se_doc.items[0].store = "Store 1"
		se_doc.items[0].to_store = "Store 2"

		se_doc.save()
		se_doc.submit()

		entries = get_voucher_sl_entries(se_doc.name, ["warehouse", "store", "incoming_rate", "actual_qty"])

		for entry in entries:
			self.assertEqual(entry.warehouse, warehouse)
			if entry.actual_qty > 0:
				self.assertEqual(entry.store, "Store 2")
				self.assertEqual(entry.incoming_rate, 100.0)
			else:
				self.assertEqual(entry.store, "Store 1")

		# Delivery Note -> Outward from Store 2

		dn_doc = create_delivery_note(item_code=item_code, qty=10, warehouse=warehouse, do_not_save=True)

		dn_doc.items[0].store = "Store 2"
		dn_doc.save()
		dn_doc.submit()

		entries = get_voucher_sl_entries(dn_doc.name, ["warehouse", "store", "actual_qty"])

		self.assertEqual(entries[0].warehouse, warehouse)
		self.assertEqual(entries[0].store, "Store 2")
		self.assertEqual(entries[0].actual_qty, -10.0)

		return_dn = make_return_doc("Delivery Note", dn_doc.name)
		return_dn.submit()
		entries = get_voucher_sl_entries(return_dn.name, ["warehouse", "store", "actual_qty"])

		self.assertEqual(entries[0].warehouse, warehouse)
		self.assertEqual(entries[0].store, "Store 2")
		self.assertEqual(entries[0].actual_qty, 10.0)

		se_doc = make_stock_entry(
			item_code=item_code, qty=10, from_warehouse=warehouse, to_warehouse=warehouse, do_not_save=True
		)

		se_doc.items[0].store = "Store 2"
		se_doc.items[0].to_store = "Store 1"

		se_doc.save()
		se_doc.submit()

		return_pr = make_return_doc("Purchase Receipt", pr_doc.name)
		return_pr.submit()
		entries = get_voucher_sl_entries(return_pr.name, ["warehouse", "store", "actual_qty"])

		self.assertEqual(entries[0].warehouse, warehouse)
		self.assertEqual(entries[0].store, "Store 1")
		self.assertEqual(entries[0].actual_qty, -10.0)

	def test_inter_transfer_return_against_inventory_dimension(self):
		from erpnext.controllers.sales_and_purchase_return import make_return_doc
		from erpnext.stock.doctype.delivery_note.mapper import make_inter_company_purchase_receipt

		data = prepare_data_for_internal_transfer()

		dn_doc = create_delivery_note(
			customer=data.customer,
			company=data.company,
			warehouse=data.from_warehouse,
			target_warehouse=data.to_warehouse,
			qty=5,
			cost_center=data.cost_center,
			expense_account=data.expense_account,
			do_not_submit=True,
		)

		dn_doc.items[0].store = "Inter Transfer Store 1"
		dn_doc.items[0].to_store = "Inter Transfer Store 2"
		dn_doc.save()
		dn_doc.submit()

		for d in get_voucher_sl_entries(dn_doc.name, ["store", "actual_qty"]):
			if d.actual_qty > 0:
				self.assertEqual(d.store, "Inter Transfer Store 2")
			else:
				self.assertEqual(d.store, "Inter Transfer Store 1")

		pr_doc = make_inter_company_purchase_receipt(dn_doc.name)
		pr_doc.items[0].warehouse = data.store_warehouse
		pr_doc.items[0].from_store = "Inter Transfer Store 2"
		pr_doc.items[0].store = "Inter Transfer Store 3"
		pr_doc.save()
		pr_doc.submit()

		for d in get_voucher_sl_entries(pr_doc.name, ["store", "actual_qty"]):
			if d.actual_qty > 0:
				self.assertEqual(d.store, "Inter Transfer Store 3")
			else:
				self.assertEqual(d.store, "Inter Transfer Store 2")

		return_doc = make_return_doc("Purchase Receipt", pr_doc.name)
		return_doc.submit()

		for d in get_voucher_sl_entries(return_doc.name, ["store", "actual_qty"]):
			if d.actual_qty > 0:
				self.assertEqual(d.store, "Inter Transfer Store 2")
			else:
				self.assertEqual(d.store, "Inter Transfer Store 3")

		dn_doc.load_from_db()

		return_doc1 = make_return_doc("Delivery Note", dn_doc.name)
		return_doc1.posting_date = nowdate()
		return_doc1.posting_time = nowtime()
		return_doc1.items[0].target_warehouse = dn_doc.items[0].target_warehouse
		return_doc1.items[0].warehouse = dn_doc.items[0].warehouse
		return_doc1.save()
		return_doc1.submit()

		for d in get_voucher_sl_entries(return_doc1.name, ["store", "actual_qty"]):
			if d.actual_qty > 0:
				self.assertEqual(d.store, "Inter Transfer Store 1")
			else:
				self.assertEqual(d.store, "Inter Transfer Store 2")

	def test_internal_transfer_receipt_takes_transit_dimension_of_delivery_note(self):
		from erpnext.stock.doctype.delivery_note.mapper import make_inter_company_purchase_receipt

		create_inventory_dimension(
			reference_document="Store",
			type_of_transaction="Outward",
			dimension_name="Store",
			apply_to_all_doctypes=1,
		)
		data = prepare_data_for_internal_transfer()
		dn_doc = create_delivery_note(
			customer=data.customer,
			company=data.company,
			warehouse=data.from_warehouse,
			target_warehouse=data.to_warehouse,
			qty=5,
			cost_center=data.cost_center,
			expense_account=data.expense_account,
			do_not_submit=True,
		)
		dn_doc.items[0].store = "Inter Transfer Store 1"
		dn_doc.items[0].to_store = "Inter Transfer Store 2"
		dn_doc.submit()

		pr_doc = make_inter_company_purchase_receipt(dn_doc.name)
		self.assertEqual(pr_doc.items[0].from_store, "Inter Transfer Store 2")

		pr_doc.items[0].warehouse = data.store_warehouse
		pr_doc.items[0].store = "Inter Transfer Store 3"
		pr_doc.submit()

		transit_entry = [
			d for d in get_voucher_sl_entries(pr_doc.name, ["store", "actual_qty"]) if d.actual_qty < 0
		]
		self.assertEqual(transit_entry[0].store, "Inter Transfer Store 2")

	def test_validate_negative_stock_for_inventory_dimension(self):
		item_code = "Test Negative Inventory Dimension Item"
		frappe.db.set_single_value("Stock Settings", "allow_negative_stock", 1)
		create_item(item_code)

		inv_dimension = create_inventory_dimension(
			apply_to_all_doctypes=1,
			dimension_name="Inv Site",
			reference_document="Inv Site",
			document_type="Inv Site",
			validate_negative_stock=1,
		)
		inv_dimension.db_set("validate_negative_stock", 1)
		frappe.clear_cache(doctype="Inventory Dimension")

		warehouse = create_warehouse("Negative Stock Warehouse")

		# Try issuing 10 qty, more than available stock against inventory dimension
		doc = make_stock_entry(item_code=item_code, source=warehouse, qty=10, do_not_submit=True)
		doc.items[0].inv_site = "Site 1"
		self.assertRaises(InventoryDimensionNegativeStockError, doc.submit)

		# cancel the stock entry
		doc.reload()
		if doc.docstatus == 1:
			doc.cancel()

		# Receive 10 qty against inventory dimension
		doc = make_stock_entry(item_code=item_code, target=warehouse, qty=10, do_not_submit=True)
		doc.items[0].to_inv_site = "Site 1"
		doc.submit()

		# check inventory dimension value in stock ledger entry
		site_name = frappe.get_all(
			"Stock Ledger Entry", filters={"voucher_no": doc.name, "is_cancelled": 0}, fields=["inv_site"]
		)[0].inv_site

		self.assertEqual(site_name, "Site 1")

		# Receive another 100 qty without inventory dimension
		doc = make_stock_entry(item_code=item_code, target=warehouse, qty=100)

		# Try issuing 100 qty, more than available stock against inventory dimension
		# Note: total available qty for the item is 110, but against inventory dimension, only 10 qty is available
		doc = make_stock_entry(item_code=item_code, source=warehouse, qty=100, do_not_submit=True)
		doc.items[0].inv_site = "Site 1"
		self.assertRaises(InventoryDimensionNegativeStockError, doc.submit)

		# disable validate_negative_stock for inventory dimension
		inv_dimension.reload()
		inv_dimension.db_set("validate_negative_stock", 0)
		frappe.clear_cache(doctype="Inventory Dimension")

		# Try issuing 100 qty, more than available stock against inventory dimension
		doc = make_stock_entry(item_code=item_code, source=warehouse, qty=100, do_not_submit=True)
		doc.items[0].inv_site = "Site 1"
		doc.submit()
		self.assertEqual(doc.docstatus, 1)

		# check inventory dimension value in stock ledger entry
		site_name = frappe.get_all(
			"Stock Ledger Entry", filters={"voucher_no": doc.name, "is_cancelled": 0}, fields=["inv_site"]
		)[0].inv_site

		self.assertEqual(site_name, "Site 1")

	def test_serial_no_cannot_be_issued_from_incorrect_inventory_dimension(self):
		item = make_item(
			"Test Serialized Inventory Dimension Item",
			{"has_serial_no": 1, "is_stock_item": 1},
		)
		serial_no = "Test Serialized Inventory Dimension Serial No"
		warehouse = create_warehouse("Serialized Inventory Dimension Warehouse")

		create_inventory_dimension(
			apply_to_all_doctypes=0,
			document_type="Stock Entry Detail",
			dimension_name="Serial Rack",
			reference_document="Rack",
			validate_negative_stock=0,
		)

		receipt = make_stock_entry(
			item_code=item.name,
			to_warehouse=warehouse,
			qty=1,
			serial_no=serial_no,
			use_serial_batch_fields=1,
			do_not_submit=True,
		)
		receipt.items[0].to_serial_rack = "Rack 1"
		receipt.save()
		receipt.submit()

		transfer = make_stock_entry(
			item_code=item.name,
			from_warehouse=warehouse,
			to_warehouse=warehouse,
			qty=1,
			serial_no=serial_no,
			use_serial_batch_fields=1,
			do_not_submit=True,
		)
		transfer.items[0].serial_rack = "Rack 1"
		transfer.items[0].to_serial_rack = "Rack 2"
		transfer.save()
		transfer.submit()

		issue = make_stock_entry(
			item_code=item.name,
			from_warehouse=warehouse,
			qty=1,
			serial_no=serial_no,
			use_serial_batch_fields=1,
			do_not_submit=True,
		)
		issue.items[0].serial_rack = "Rack 1"
		issue.save()

		self.assertRaises(SerialNoInventoryDimensionError, issue.submit)
		self.assertFalse(
			frappe.db.exists(
				"Stock Ledger Entry",
				{"voucher_no": issue.name, "is_cancelled": 0},
			)
		)

	def test_serial_no_cannot_move_from_empty_inventory_dimension(self):
		item = make_item(
			"Test Serialized Empty Inventory Dimension Item",
			{"has_serial_no": 1, "is_stock_item": 1},
		)
		serial_no = "Test Serialized Empty Inventory Dimension Serial No"
		warehouse = create_warehouse("Serialized Empty Inventory Dimension Warehouse")

		create_inventory_dimension(
			apply_to_all_doctypes=1,
			dimension_name="Serial Rack",
			reference_document="Rack",
			validate_negative_stock=0,
		)

		make_stock_entry(
			item_code=item.name,
			to_warehouse=warehouse,
			qty=1,
			serial_no=serial_no,
			use_serial_batch_fields=1,
		)

		issue = make_stock_entry(
			item_code=item.name,
			from_warehouse=warehouse,
			qty=1,
			serial_no=serial_no,
			use_serial_batch_fields=1,
			do_not_submit=True,
		)
		issue.items[0].serial_rack = "Rack 1"
		issue.save()

		self.assertRaises(SerialNoInventoryDimensionError, issue.submit)

	def test_serial_no_cannot_be_issued_without_inventory_dimension(self):
		item = make_item(
			"Test Serialized Required Inventory Dimension Item",
			{"has_serial_no": 1, "is_stock_item": 1},
		)
		serial_no = "Test Serialized Required Inventory Dimension Serial No"
		warehouse = create_warehouse("Serialized Required Inventory Dimension Warehouse")

		create_inventory_dimension(
			apply_to_all_doctypes=1,
			dimension_name="Serial Rack",
			reference_document="Rack",
			validate_negative_stock=0,
		)

		receipt = make_stock_entry(
			item_code=item.name,
			to_warehouse=warehouse,
			qty=1,
			serial_no=serial_no,
			use_serial_batch_fields=1,
			do_not_submit=True,
		)
		receipt.items[0].to_serial_rack = "Rack 1"
		receipt.save()
		receipt.submit()

		issue = make_stock_entry(
			item_code=item.name,
			from_warehouse=warehouse,
			qty=1,
			serial_no=serial_no,
			use_serial_batch_fields=1,
			do_not_submit=True,
		)
		issue.save()

		self.assertRaises(SerialNoInventoryDimensionError, issue.submit)
		self.assertFalse(
			frappe.db.exists(
				"Stock Ledger Entry",
				{"voucher_no": issue.name, "is_cancelled": 0},
			)
		)

	def test_end_transit_takes_serial_no_from_transit_inventory_dimension(self):
		from erpnext.stock.doctype.stock_entry.stock_entry import make_stock_in_entry

		item = make_item(
			"Test Serialized Transit Inventory Dimension Item",
			{"has_serial_no": 1, "is_stock_item": 1},
		)
		serial_no = "Test Serialized Transit Inventory Dimension Serial No"
		warehouse = create_warehouse("Serialized Transit Dimension Source Warehouse")
		transit_warehouse = create_warehouse(
			"Serialized Transit Dimension Transit Warehouse", properties={"warehouse_type": "Transit"}
		)
		target_warehouse = create_warehouse("Serialized Transit Dimension Target Warehouse")

		create_inventory_dimension(
			apply_to_all_doctypes=0,
			document_type="Stock Entry Detail",
			dimension_name="Serial Rack",
			reference_document="Rack",
			validate_negative_stock=0,
		)

		receipt = make_stock_entry(
			item_code=item.name,
			to_warehouse=warehouse,
			qty=1,
			serial_no=serial_no,
			use_serial_batch_fields=1,
			do_not_submit=True,
		)
		receipt.items[0].to_serial_rack = "Rack 1"
		receipt.save()
		receipt.submit()

		# the serial no reaches transit without a rack
		transit_entry = make_stock_entry(
			item_code=item.name,
			from_warehouse=warehouse,
			to_warehouse=transit_warehouse,
			qty=1,
			serial_no=serial_no,
			use_serial_batch_fields=1,
			add_to_transit=1,
			do_not_submit=True,
		)
		transit_entry.items[0].serial_rack = "Rack 1"
		transit_entry.save()
		transit_entry.submit()

		end_transit_entry = make_stock_in_entry(transit_entry.name)
		self.assertFalse(end_transit_entry.items[0].serial_rack)

		end_transit_entry.items[0].t_warehouse = target_warehouse
		end_transit_entry.save()
		end_transit_entry.submit()

		self.assertEqual(end_transit_entry.docstatus, 1)

	def test_blank_inventory_dimension_matches_unset_dimension(self):
		item = make_item(
			"Test Serialized Blank Inventory Dimension Item",
			{"has_serial_no": 1, "is_stock_item": 1},
		)
		serial_no = "Test Serialized Blank Inventory Dimension Serial No"
		warehouse = create_warehouse("Serialized Blank Inventory Dimension Warehouse")

		create_inventory_dimension(
			apply_to_all_doctypes=0,
			document_type="Stock Entry Detail",
			dimension_name="Serial Rack",
			reference_document="Rack",
			validate_negative_stock=0,
		)

		make_stock_entry(
			item_code=item.name,
			to_warehouse=warehouse,
			qty=1,
			serial_no=serial_no,
			use_serial_batch_fields=1,
		)

		issue = make_stock_entry(
			item_code=item.name,
			from_warehouse=warehouse,
			qty=1,
			serial_no=serial_no,
			use_serial_batch_fields=1,
			do_not_submit=True,
		)
		issue.items[0].serial_rack = ""
		issue.save()
		issue.submit()

		self.assertEqual(issue.docstatus, 1)

	def test_serial_no_inventory_dimension_with_legacy_inward_sle(self):
		item = make_item(
			"Test Serialized Legacy Inventory Dimension Item",
			{"has_serial_no": 1, "is_stock_item": 1},
		)
		serial_no = "Test Serialized Legacy Inventory Dimension Serial No"
		warehouse = create_warehouse("Serialized Legacy Inventory Dimension Warehouse")

		create_inventory_dimension(
			apply_to_all_doctypes=0,
			document_type="Stock Entry Detail",
			dimension_name="Serial Rack",
			reference_document="Rack",
			validate_negative_stock=0,
		)

		receipt = make_stock_entry(
			item_code=item.name,
			to_warehouse=warehouse,
			qty=1,
			serial_no=serial_no,
			use_serial_batch_fields=1,
			do_not_submit=True,
		)
		receipt.items[0].to_serial_rack = "Rack 2"
		receipt.save()
		receipt.submit()
		serial_id = frappe.db.get_value("Serial No", {"item_code": item.name, "serial_no": serial_no}, "name")

		frappe.db.set_value(
			"Stock Ledger Entry",
			{"voucher_no": receipt.name, "actual_qty": (">", 0), "is_cancelled": 0},
			{"serial_and_batch_bundle": None, "serial_no": f"Other Legacy Serial, {serial_id}"},
		)

		issue = make_stock_entry(
			item_code=item.name,
			from_warehouse=warehouse,
			qty=1,
			serial_no=serial_no,
			use_serial_batch_fields=1,
			do_not_submit=True,
		)
		issue.items[0].serial_rack = "Rack 1"
		issue.save()

		self.assertRaises(SerialNoInventoryDimensionError, issue.submit)

	def test_backdated_issue_cannot_make_later_dimension_balance_negative(self):
		from frappe.utils import add_days

		item_code = make_item(properties={"is_stock_item": 1}).name
		inv_dimension = create_inventory_dimension(
			apply_to_all_doctypes=0,
			document_type="Stock Entry Detail",
			dimension_name="SE Site",
			reference_document="Inv Site",
			validate_negative_stock=1,
		)
		inv_dimension.db_set("validate_negative_stock", 1)
		frappe.clear_cache(doctype="Inventory Dimension")
		with ERPNextTestSuite.change_settings("Stock Settings", {"allow_negative_stock": 0}):
			warehouse = create_warehouse("Negative Stock Warehouse")

			make_stock_entry(
				item_code=item_code, target=warehouse, qty=20, posting_date=add_days(nowdate(), -10)
			)
			for qty, days, field in ((10, -5, "to_se_site"), (-8, -1, "se_site"), (-5, -3, "se_site")):
				kwargs = {"target": warehouse} if qty > 0 else {"source": warehouse}
				doc = make_stock_entry(
					item_code=item_code,
					qty=abs(qty),
					posting_date=add_days(nowdate(), days),
					do_not_submit=True,
					**kwargs,
				)
				doc.items[0].set(field, "Site 1")
				if days == -3:
					self.assertRaises(InventoryDimensionNegativeStockError, doc.submit)
				else:
					doc.submit()

	def test_backdated_issue_before_a_transfer_within_the_dimension_is_allowed(self):
		from frappe.utils import add_days

		item_code = make_item(properties={"is_stock_item": 1}).name
		for dimension_name, validate_negative_stock in (("Inv Site", 1), ("Rack", 0)):
			create_inventory_dimension(
				apply_to_all_doctypes=1,
				dimension_name=dimension_name,
				reference_document=dimension_name,
				document_type=dimension_name,
			).db_set("validate_negative_stock", validate_negative_stock)
		frappe.clear_cache(doctype="Inventory Dimension")
		with ERPNextTestSuite.change_settings("Stock Settings", {"allow_negative_stock": 0}):
			warehouse = create_warehouse("Negative Stock Warehouse")

			for site in ("Site 1", "Site 2"):
				receipt = make_stock_entry(
					item_code=item_code,
					target=warehouse,
					qty=10,
					posting_date=add_days(nowdate(), -10),
					do_not_submit=True,
				)
				receipt.items[0].update({"to_inv_site": site, "to_rack": "Rack 1"})
				receipt.submit()

			transfer = make_stock_entry(
				item_code=item_code,
				source=warehouse,
				target=warehouse,
				qty=10,
				posting_date=add_days(nowdate(), -2),
				do_not_submit=True,
			)
			transfer.items[0].update(
				{"inv_site": "Site 1", "to_inv_site": "Site 1", "rack": "Rack 1", "to_rack": "Rack 2"}
			)
			transfer.submit()

			issue = make_stock_entry(
				item_code=item_code,
				source=warehouse,
				qty=1,
				posting_date=add_days(nowdate(), -5),
				do_not_submit=True,
			)
			issue.items[0].update({"inv_site": "Site 1", "rack": "Rack 1"})
			issue.submit()
			self.assertEqual(issue.docstatus, 1)

	def test_backdated_transfer_keeping_checked_dimension_is_allowed(self):
		from frappe.utils import add_days

		item_code = make_item(properties={"is_stock_item": 1}).name
		for dimension_name, reference_document, validate_negative_stock in (
			("SE Site", "Inv Site", 1),
			("SE Rack", "Rack", 0),
		):
			create_inventory_dimension(
				apply_to_all_doctypes=0,
				document_type="Stock Entry Detail",
				dimension_name=dimension_name,
				reference_document=reference_document,
			).db_set("validate_negative_stock", validate_negative_stock)
		frappe.clear_cache(doctype="Inventory Dimension")
		with ERPNextTestSuite.change_settings("Stock Settings", {"allow_negative_stock": 0}):
			warehouse = create_warehouse("Negative Stock Warehouse")

			for site in ("Site 1", "Site 2"):
				receipt = make_stock_entry(
					item_code=item_code,
					target=warehouse,
					qty=10,
					posting_date=add_days(nowdate(), -10),
					do_not_submit=True,
				)
				receipt.items[0].update({"to_se_site": site, "to_se_rack": "Rack 1"})
				receipt.submit()

			issue = make_stock_entry(
				item_code=item_code,
				source=warehouse,
				qty=10,
				posting_date=add_days(nowdate(), -1),
				do_not_submit=True,
			)
			issue.items[0].update({"se_site": "Site 1", "se_rack": "Rack 1"})
			issue.submit()

			transfer = make_stock_entry(
				item_code=item_code,
				source=warehouse,
				target=warehouse,
				qty=5,
				posting_date=add_days(nowdate(), -5),
				do_not_submit=True,
			)
			transfer.items[0].update(
				{"se_site": "Site 1", "to_se_site": "Site 1", "se_rack": "Rack 1", "to_se_rack": "Rack 2"}
			)
			transfer.submit()

			self.assertEqual(transfer.docstatus, 1)

	def test_cancel_receipt_after_its_dimension_stock_was_issued(self):
		item_code, warehouse = setup_site_dimension_with_negative_stock_check()
		receipt = make_stock_entry(
			item_code=item_code,
			target=warehouse,
			qty=10,
			posting_date=add_days(nowdate(), -5),
			do_not_submit=True,
		)
		receipt.items[0].to_inv_site = "Site 1"
		receipt.submit()

		other_receipt = make_stock_entry(
			item_code=item_code,
			target=warehouse,
			qty=10,
			posting_date=add_days(nowdate(), -5),
			do_not_submit=True,
		)
		other_receipt.items[0].to_inv_site = "Site 2"
		other_receipt.submit()

		issue = make_stock_entry(
			item_code=item_code,
			source=warehouse,
			qty=8,
			posting_date=add_days(nowdate(), -1),
			do_not_submit=True,
		)
		issue.items[0].inv_site = "Site 1"
		issue.submit()

		# the warehouse still holds 12, but Site 1 would go to -8
		frappe.db.savepoint("cancel_receipt")
		self.assertRaises(InventoryDimensionNegativeStockError, receipt.cancel)
		frappe.db.rollback(save_point="cancel_receipt")

		other_receipt.cancel()
		self.assertEqual(other_receipt.docstatus, 2)

	def test_landed_cost_on_receipt_after_its_dimension_stock_was_issued(self):
		from erpnext.stock.doctype.landed_cost_voucher.test_landed_cost_voucher import (
			create_landed_cost_voucher,
		)

		item_code, warehouse = setup_site_dimension_with_negative_stock_check()
		receipt = make_purchase_receipt(
			item_code=item_code, warehouse=warehouse, qty=10, rate=100, do_not_submit=True
		)
		receipt.items[0].inv_site = "Site 1"
		receipt.submit()

		issue = make_stock_entry(item_code=item_code, source=warehouse, qty=10, do_not_submit=True)
		issue.items[0].inv_site = "Site 1"
		issue.submit()

		create_landed_cost_voucher("Purchase Receipt", receipt.name, receipt.company)
		self.assertEqual(
			frappe.db.get_value(
				"Stock Ledger Entry",
				{"voucher_no": receipt.name, "is_cancelled": 0},
				"inv_site",
			),
			"Site 1",
		)

	def test_cancel_opening_stock_after_its_dimension_stock_was_issued(self):
		from erpnext.stock.doctype.stock_reconciliation.test_stock_reconciliation import (
			create_stock_reconciliation,
		)

		item_code, warehouse = setup_site_dimension_with_negative_stock_check()
		with self.change_settings("Stock Settings", {"allow_negative_stock": 1}):
			opening = create_stock_reconciliation(
				item_code=item_code,
				warehouse=warehouse,
				qty=10,
				rate=100,
				posting_date=add_days(nowdate(), -5),
				do_not_submit=True,
			)
			opening.items[0].inv_site = "Site 1"
			opening.submit()

			receipt = make_stock_entry(
				item_code=item_code,
				target=warehouse,
				qty=10,
				posting_date=add_days(nowdate(), -4),
				do_not_submit=True,
			)
			receipt.items[0].to_inv_site = "Site 2"
			receipt.submit()

			issue = make_stock_entry(
				item_code=item_code,
				source=warehouse,
				qty=8,
				posting_date=add_days(nowdate(), -1),
				do_not_submit=True,
			)
			issue.items[0].inv_site = "Site 1"
			issue.submit()

			# the warehouse still holds 12, but Site 1 would go to -8
			self.assertRaises(InventoryDimensionNegativeStockError, opening.cancel)

	def test_recreate_stock_ledger_of_receipt_after_its_dimension_stock_was_issued(self):
		item_code, warehouse = setup_site_dimension_with_negative_stock_check()
		receipt = make_purchase_receipt(
			item_code=item_code, warehouse=warehouse, qty=10, rate=100, do_not_submit=True
		)
		receipt.items[0].inv_site = "Site 1"
		receipt.submit()

		issue = make_stock_entry(item_code=item_code, source=warehouse, qty=10, do_not_submit=True)
		issue.items[0].inv_site = "Site 1"
		issue.submit()

		frappe.get_doc(
			{
				"doctype": "Repost Item Valuation",
				"based_on": "Transaction",
				"voucher_type": receipt.doctype,
				"voucher_no": receipt.name,
				"posting_date": receipt.posting_date,
				"posting_time": receipt.posting_time,
				"company": receipt.company,
				"recreate_stock_ledgers": 1,
			}
		).submit()

		self.assertEqual(
			frappe.db.get_value(
				"Stock Ledger Entry",
				{"voucher_no": receipt.name, "is_cancelled": 0},
				"inv_site",
			),
			"Site 1",
		)
		self.assertFalse(frappe.flags.recreating_stock_ledger)

	def test_validate_negative_stock_with_multiple_dimension(self):
		item_code = "Test Negative Multi Inventory Dimension Item"
		create_item(item_code)

		inv_dimension_1 = create_inventory_dimension(
			apply_to_all_doctypes=1,
			dimension_name="Inv Site",
			reference_document="Inv Site",
			document_type="Inv Site",
			validate_negative_stock=1,
		)
		inv_dimension_1.db_set("validate_negative_stock", 1)

		inv_dimension_2 = create_inventory_dimension(
			apply_to_all_doctypes=1,
			dimension_name="Rack",
			reference_document="Rack",
			document_type="Rack",
			validate_negative_stock=1,
		)
		inv_dimension_2.db_set("validate_negative_stock", 1)

		pr_doc = make_purchase_receipt(item_code=item_code, qty=30, do_not_submit=True)
		pr_doc.items[0].inv_site = "Site 1"
		pr_doc.items[0].rack = "Rack 1"
		pr_doc.save()
		pr_doc.submit()

		pr_doc = make_purchase_receipt(item_code=item_code, qty=15, do_not_submit=True)
		pr_doc.items[0].inv_site = "Site 1"
		pr_doc.items[0].rack = "Rack 2"
		pr_doc.save()
		pr_doc.submit()

		pr_doc = make_purchase_receipt(item_code=item_code, qty=30, do_not_submit=True)
		pr_doc.items[0].inv_site = "Site 2"
		pr_doc.items[0].rack = "Rack 1"
		pr_doc.save()
		pr_doc.submit()

		pr_doc = make_purchase_receipt(item_code=item_code, qty=25, do_not_submit=True)
		pr_doc.items[0].inv_site = "Site 2"
		pr_doc.items[0].rack = "Rack 2"
		pr_doc.save()
		pr_doc.submit()

		dn_doc = create_delivery_note(item_code=item_code, qty=35, do_not_submit=True)
		dn_doc.items[0].inv_site = "Site 2"
		dn_doc.items[0].rack = "Rack 1"
		dn_doc.save()
		self.assertRaises(InventoryDimensionNegativeStockError, dn_doc.submit)

	@ERPNextTestSuite.change_settings("Selling Settings", {"allow_multiple_items": 1})
	def test_validate_negative_stock_for_multiple_rows_in_single_voucher(self):
		item_code = "Test Negative Inventory Dimension Multi Row Item"
		create_item(item_code)

		inv_dimension = create_inventory_dimension(
			apply_to_all_doctypes=1,
			dimension_name="Inv Site",
			reference_document="Inv Site",
			document_type="Inv Site",
			validate_negative_stock=1,
		)
		inv_dimension.db_set("validate_negative_stock", 1)

		for site in ["Site 1", "Site 2"]:
			pr_doc = make_purchase_receipt(item_code=item_code, qty=100, do_not_submit=True)
			pr_doc.items[0].inv_site = site
			pr_doc.submit()

		dn_doc = create_delivery_note(item_code=item_code, qty=60, do_not_submit=True)
		dn_doc.items[0].inv_site = "Site 1"
		dn_doc.append("items", dn_doc.items[0].as_dict(no_default_fields=True, no_child_table_fields=True))
		self.assertRaises(InventoryDimensionNegativeStockError, dn_doc.submit)


def get_voucher_sl_entries(voucher_no, fields):
	return frappe.get_all(
		"Stock Ledger Entry", filters={"voucher_no": voucher_no}, fields=fields, order_by="creation"
	)


def setup_site_dimension_with_negative_stock_check():
	item_code = "Test Cancel Inventory Dimension Item"
	create_item(item_code)
	dimension = create_inventory_dimension(
		apply_to_all_doctypes=1,
		dimension_name="Inv Site",
		reference_document="Inv Site",
		document_type="Inv Site",
	)
	dimension.db_set("validate_negative_stock", 1)
	frappe.clear_cache(doctype="Inventory Dimension")

	return item_code, create_warehouse("Cancel Dimension Warehouse")


def create_inventory_dimension(**args):
	args = frappe._dict(args)

	if frappe.db.exists("Inventory Dimension", args.dimension_name):
		return frappe.get_doc("Inventory Dimension", args.dimension_name)

	doc = frappe.new_doc("Inventory Dimension")
	doc.update(args)

	if not args.do_not_save:
		doc.insert(ignore_permissions=True)

	return doc


def recreate_reconciliation_ledger(voucher_no):
	frappe.get_doc(
		{
			"doctype": "Repost Item Valuation",
			"based_on": "Transaction",
			"voucher_type": "Stock Reconciliation",
			"voucher_no": voucher_no,
			"recreate_stock_ledgers": 1,
		}
	).recreate_stock_ledger_entries()


def create_store(store_name):
	if not frappe.db.exists("Store", store_name):
		frappe.get_doc({"doctype": "Store", "store_name": store_name}).insert(ignore_permissions=True)

	return store_name


def patch_mandatory_store_dimension(apply_to_all_doctypes=1):
	dimension = frappe._dict(
		name="Store",
		source_fieldname="store",
		reqd=1,
		mandatory_depends_on_backend=None,
		apply_to_all_doctypes=apply_to_all_doctypes,
	)
	return patch(
		"erpnext.controllers.stock_controller.get_mandatory_inventory_dimensions", return_value=[dimension]
	)


def prepare_data_for_internal_transfer():
	from erpnext.stock.doctype.purchase_receipt.test_purchase_receipt import make_purchase_receipt
	from erpnext.stock.doctype.warehouse.test_warehouse import create_warehouse

	company = "_Test Company with perpetual inventory"

	customer = "_Test Internal Customer 2"
	supplier = "_Test Internal Supplier 2"

	for store in ["Inter Transfer Store 1", "Inter Transfer Store 2", "Inter Transfer Store 3"]:
		if not frappe.db.exists("Store", store):
			frappe.get_doc({"doctype": "Store", "store_name": store}).insert(ignore_permissions=True)

	warehouse = create_warehouse("_Test Internal Warehouse New A", company=company)

	to_warehouse = create_warehouse("_Test Internal Warehouse GIT A", company=company)

	pr_doc = make_purchase_receipt(company=company, warehouse=warehouse, qty=10, rate=100, do_not_submit=True)
	pr_doc.items[0].store = "Inter Transfer Store 1"
	pr_doc.submit()

	cost_center = frappe.db.get_value("Company", company, "cost_center") or frappe.db.get_value(
		"Cost Center", {"company": company}, "name"
	)

	expene_account = get_default_account(company, STOCK_ADJUSTMENT) or frappe.db.get_value(
		"Account", {"company": company, "account_type": "Expense Account"}, "name"
	)

	return frappe._dict(
		{
			"from_warehouse": warehouse,
			"to_warehouse": to_warehouse,
			"customer": customer,
			"supplier": supplier,
			"company": company,
			"cost_center": cost_center,
			"expene_account": expene_account,
			"store_warehouse": frappe.db.get_value(
				"Warehouse", {"name": ("like", "Store%"), "company": company}, "name"
			),
		}
	)
