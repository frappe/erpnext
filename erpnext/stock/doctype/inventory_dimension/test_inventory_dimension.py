# Copyright (c) 2022, Frappe Technologies Pvt. Ltd. and Contributors
# See license.txt

from functools import partial
from unittest.mock import patch

import frappe
from frappe.custom.doctype.custom_field.custom_field import create_custom_field
from frappe.tests.utils import FrappeTestCase, change_settings
from frappe.utils import add_days, nowdate, nowtime

from erpnext.stock.doctype.delivery_note.test_delivery_note import create_delivery_note
from erpnext.stock.doctype.inventory_dimension.inventory_dimension import (
	CanNotBeChildDoc,
	CanNotBeDefaultDimension,
	DoNotChangeError,
	delete_dimension,
	get_evaluated_inventory_dimension,
	get_parent_fields,
)
from erpnext.stock.doctype.item.test_item import create_item, make_item
from erpnext.stock.doctype.purchase_receipt.test_purchase_receipt import make_purchase_receipt
from erpnext.stock.doctype.stock_entry.stock_entry_utils import make_stock_entry
from erpnext.stock.doctype.stock_ledger_entry.stock_ledger_entry import (
	InventoryDimensionNegativeStockError,
	SerialNoInventoryDimensionError,
)
from erpnext.stock.doctype.warehouse.test_warehouse import create_warehouse


class TestInventoryDimension(FrappeTestCase):
	def setUp(self):
		prepare_test_data()
		create_store_dimension()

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

	def test_condition_with_invalid_syntax_is_not_saved(self):
		for condition in ("doc.qty > > 0", "(doc.qty > 0"):
			doc = frappe.get_doc(
				{
					"doctype": "Inventory Dimension",
					"dimension_name": "_Test Invalid Condition",
					"reference_document": "Store",
					"apply_to_all_doctypes": 0,
					"document_type": "Stock Entry Detail",
					"condition": condition,
				}
			)
			self.assertRaisesRegex(frappe.ValidationError, "Invalid python code", doc.insert)

		doc.condition = "doc.qty > 0"
		doc.validate_condition()

	def test_condition_is_saved_without_surrounding_spaces(self):
		doc = frappe.get_doc({"doctype": "Inventory Dimension", "condition": " doc.qty > 0\n"})
		doc.validate_condition()

		self.assertEqual(doc.condition, "doc.qty > 0")

	def test_condition_of_dimension_for_all_documents_does_not_block_saving(self):
		doc = frappe.get_doc(
			{"doctype": "Inventory Dimension", "apply_to_all_doctypes": 1, "condition": "doc.qty > > 0"}
		)
		doc.validate_condition()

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
		self.assertTrue({"Stock Entry Detail", "Stock Ledger Entry"} <= doctypes)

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
		frappe.clear_cache(doctype="Inventory Dimension")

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
		frappe.clear_cache(doctype="Inventory Dimension")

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

		frappe.reload_doc("stock", "doctype", "purchase_receipt_item")
		frappe.reload_doc("stock", "doctype", "delivery_note_item")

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

		self.assertTrue(
			frappe.db.get_value(
				"Custom Field", {"fieldname": "pallet_75", "dt": "Delivery Note Item", "reqd": 1}, "name"
			)
		)

		doc.load_from_db
		doc.reqd = 0
		doc.save()

	def test_new_mandatory_dimension_keeps_document_field_mandatory(self):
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
		self.assertEqual((document_field["fieldname"], document_field["reqd"]), ("pallet_mandatory_new", 1))
		self.assertEqual(ledger_field["reqd"], 0)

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
			self.assertEqual(
				frappe.db.get_value(
					"Custom Field",
					{"fieldname": "pallet_invoice", "dt": "Sales Invoice Item"},
					["reqd", "mandatory_depends_on"],
				),
				(0, "eval:parent.update_stock"),
			)

			invoice = create_sales_invoice(do_not_save=True)
			invoice.save()
		finally:
			dimension.reqd = 0
			dimension.save()

	def test_dimension_condition_limits_rows(self):
		dimension = frappe._dict(name="Pallet", condition="doc.qty > 100", type_of_transaction="Both")
		module = "erpnext.stock.doctype.inventory_dimension.inventory_dimension"
		with patch(f"{module}.get_document_wise_inventory_dimensions", return_value=[dimension]):
			for qty, expected in ((5, []), (150, [dimension])):
				row = frappe._dict(doctype="Purchase Receipt Item", docstatus=1, qty=qty)
				self.assertEqual(
					get_evaluated_inventory_dimension(row, frappe._dict(actual_qty=qty)), expected
				)

		stock_entry = make_stock_entry(
			item_code="_Test Item", target="_Test Warehouse - _TC", qty=7, basic_rate=100, do_not_submit=True
		)
		row = stock_entry.items[0]
		dimension = frappe._dict(
			name="Pallet",
			condition="parent.purpose == 'Material Receipt' and doc.qty == 7 and doc.doctype == 'Stock Entry Detail'",
			type_of_transaction="Both",
		)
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

	def test_check_mandatory_depends_on_dimensions(self):
		doc = create_inventory_dimension(
			reference_document="Pallet",
			type_of_transaction="Outward",
			dimension_name="Pallet",
			apply_to_all_doctypes=0,
			document_type="Stock Entry Detail",
		)

		doc.mandatory_depends_on = "t_warehouse"
		doc.save()

		self.assertTrue(
			frappe.db.get_value(
				"Custom Field",
				{"fieldname": "pallet", "dt": "Stock Entry Detail", "mandatory_depends_on": "t_warehouse"},
				"name",
			)
		)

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
		from erpnext.stock.doctype.delivery_note.delivery_note import make_inter_company_purchase_receipt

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

	def test_validate_negative_stock_for_inventory_dimension(self):
		frappe.local.inventory_dimensions = {}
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
		frappe.local.inventory_dimensions = {}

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
			dimension_name="Empty Serial Rack",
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
		issue.items[0].empty_serial_rack = "Rack 1"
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
			dimension_name="Required Serial Rack",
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
		receipt.items[0].to_required_serial_rack = "Rack 1"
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
			apply_to_all_doctypes=1,
			dimension_name="Legacy Serial Rack",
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
		receipt.items[0].to_legacy_serial_rack = "Rack 2"
		receipt.save()
		receipt.submit()

		frappe.db.set_value(
			"Stock Ledger Entry",
			{"voucher_no": receipt.name, "actual_qty": (">", 0), "is_cancelled": 0},
			{"serial_and_batch_bundle": None, "serial_no": f"Other Legacy Serial, {serial_no}"},
		)

		issue = make_stock_entry(
			item_code=item.name,
			from_warehouse=warehouse,
			qty=1,
			serial_no=serial_no,
			use_serial_batch_fields=1,
			do_not_submit=True,
		)
		issue.items[0].legacy_serial_rack = "Rack 1"
		issue.save()

		self.assertRaises(SerialNoInventoryDimensionError, issue.submit)

	def test_backdated_issue_cannot_make_later_dimension_balance_negative(self):
		from frappe.utils import add_days

		item_code = make_item(properties={"is_stock_item": 1}).name
		inv_dimension = create_inventory_dimension(
			apply_to_all_doctypes=1,
			dimension_name="Inv Site",
			reference_document="Inv Site",
			document_type="Inv Site",
			validate_negative_stock=1,
		)
		inv_dimension.db_set("validate_negative_stock", 1)
		frappe.clear_cache(doctype="Inventory Dimension")
		with change_settings("Stock Settings", {"allow_negative_stock": 0}):
			warehouse = create_warehouse("Negative Stock Warehouse")

			make_stock_entry(
				item_code=item_code, target=warehouse, qty=20, posting_date=add_days(nowdate(), -10)
			)
			for qty, days, field in ((10, -5, "to_inv_site"), (-8, -1, "inv_site"), (-5, -3, "inv_site")):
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
		with change_settings("Stock Settings", {"allow_negative_stock": 0}):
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
		for dimension_name, validate_negative_stock in (("Inv Site", 1), ("Rack", 0)):
			create_inventory_dimension(
				apply_to_all_doctypes=1,
				dimension_name=dimension_name,
				reference_document=dimension_name,
				document_type=dimension_name,
			).db_set("validate_negative_stock", validate_negative_stock)
		frappe.clear_cache(doctype="Inventory Dimension")
		with change_settings("Stock Settings", {"allow_negative_stock": 0}):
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

			issue = make_stock_entry(
				item_code=item_code,
				source=warehouse,
				qty=10,
				posting_date=add_days(nowdate(), -1),
				do_not_submit=True,
			)
			issue.items[0].update({"inv_site": "Site 1", "rack": "Rack 1"})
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
				{"inv_site": "Site 1", "to_inv_site": "Site 1", "rack": "Rack 1", "to_rack": "Rack 2"}
			)
			transfer.submit()

			self.assertEqual(transfer.docstatus, 1)

	def test_cancel_opening_stock_after_its_dimension_stock_was_issued(self):
		from erpnext.stock.doctype.stock_reconciliation.test_stock_reconciliation import (
			create_stock_reconciliation,
		)

		warehouse = setup_site_dimension_with_negative_stock_check()[1]
		item_code = "Test Opening Cancel Inventory Dimension Item"
		create_item(item_code)
		with change_settings("Stock Settings", {"allow_negative_stock": 1}):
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
		frappe.db.set_single_value("Stock Settings", "allow_negative_stock", 0)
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
		frappe.local.inventory_dimensions = {}
		frappe.clear_cache(doctype="Inventory Dimension")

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


def get_voucher_sl_entries(voucher_no, fields):
	return frappe.get_all(
		"Stock Ledger Entry", filters={"voucher_no": voucher_no}, fields=fields, order_by="creation"
	)


def create_store_dimension():
	if not frappe.db.exists("DocType", "Store"):
		frappe.get_doc(
			{
				"doctype": "DocType",
				"name": "Store",
				"module": "Stock",
				"custom": 1,
				"naming_rule": "By fieldname",
				"autoname": "field:store_name",
				"fields": [{"label": "Store Name", "fieldname": "store_name", "fieldtype": "Data"}],
				"permissions": [
					{
						"role": "System Manager",
						"permlevel": 0,
						"read": 1,
						"write": 1,
						"create": 1,
						"delete": 1,
					}
				],
			}
		).insert(ignore_permissions=True)

	for store in ["Store 1", "Store 2"]:
		if not frappe.db.exists("Store", store):
			frappe.get_doc({"doctype": "Store", "store_name": store}).insert(ignore_permissions=True)


def prepare_test_data():
	if not frappe.db.exists("DocType", "Shelf"):
		frappe.get_doc(
			{
				"doctype": "DocType",
				"name": "Shelf",
				"module": "Stock",
				"custom": 1,
				"naming_rule": "By fieldname",
				"autoname": "field:shelf_name",
				"fields": [{"label": "Shelf Name", "fieldname": "shelf_name", "fieldtype": "Data"}],
				"permissions": [
					{
						"role": "System Manager",
						"permlevel": 0,
						"read": 1,
						"write": 1,
						"create": 1,
						"delete": 1,
					}
				],
			}
		).insert(ignore_permissions=True)

	for shelf in ["Shelf 1", "Shelf 2"]:
		if not frappe.db.exists("Shelf", shelf):
			frappe.get_doc({"doctype": "Shelf", "shelf_name": shelf}).insert(ignore_permissions=True)

	create_warehouse("Shelf Warehouse")

	if not frappe.db.exists("DocType", "Rack"):
		frappe.get_doc(
			{
				"doctype": "DocType",
				"name": "Rack",
				"module": "Stock",
				"custom": 1,
				"naming_rule": "By fieldname",
				"autoname": "field:rack_name",
				"fields": [{"label": "Rack Name", "fieldname": "rack_name", "fieldtype": "Data"}],
				"permissions": [
					{
						"role": "System Manager",
						"permlevel": 0,
						"read": 1,
						"write": 1,
						"create": 1,
						"delete": 1,
					}
				],
			}
		).insert(ignore_permissions=True)

	for rack in ["Rack 1", "Rack 2"]:
		if not frappe.db.exists("Rack", rack):
			frappe.get_doc({"doctype": "Rack", "rack_name": rack}).insert(ignore_permissions=True)

	create_warehouse("Rack Warehouse")

	if not frappe.db.exists("DocType", "Pallet"):
		frappe.get_doc(
			{
				"doctype": "DocType",
				"name": "Pallet",
				"module": "Stock",
				"custom": 1,
				"naming_rule": "By fieldname",
				"autoname": "field:pallet_name",
				"fields": [{"label": "Pallet Name", "fieldname": "pallet_name", "fieldtype": "Data"}],
				"permissions": [
					{
						"role": "System Manager",
						"permlevel": 0,
						"read": 1,
						"write": 1,
						"create": 1,
						"delete": 1,
					}
				],
			}
		).insert(ignore_permissions=True)

	if not frappe.db.exists("DocType", "Inv Site"):
		frappe.get_doc(
			{
				"doctype": "DocType",
				"name": "Inv Site",
				"module": "Stock",
				"custom": 1,
				"naming_rule": "By fieldname",
				"autoname": "field:site_name",
				"fields": [{"label": "Site Name", "fieldname": "site_name", "fieldtype": "Data"}],
				"permissions": [
					{
						"role": "System Manager",
						"permlevel": 0,
						"read": 1,
						"write": 1,
						"create": 1,
						"delete": 1,
					}
				],
			}
		).insert(ignore_permissions=True)

	for site in ["Site 1", "Site 2"]:
		if not frappe.db.exists("Inv Site", site):
			frappe.get_doc({"doctype": "Inv Site", "site_name": site}).insert(ignore_permissions=True)


def create_inventory_dimension(**args):
	args = frappe._dict(args)

	if frappe.db.exists("Inventory Dimension", args.dimension_name):
		doc = frappe.get_doc("Inventory Dimension", args.dimension_name)
	else:
		doc = frappe.new_doc("Inventory Dimension")
		doc.update(args)

		if not args.do_not_save:
			doc.insert(ignore_permissions=True)

	frappe.local.inventory_dimensions = {}
	frappe.clear_cache(doctype="Inventory Dimension")

	return doc


def prepare_data_for_internal_transfer():
	from erpnext.accounts.doctype.sales_invoice.test_sales_invoice import create_internal_supplier
	from erpnext.selling.doctype.customer.test_customer import create_internal_customer
	from erpnext.stock.doctype.purchase_receipt.test_purchase_receipt import make_purchase_receipt
	from erpnext.stock.doctype.warehouse.test_warehouse import create_warehouse

	company = "_Test Company with perpetual inventory"

	customer = create_internal_customer(
		"_Test Internal Customer 2",
		company,
		company,
	)

	supplier = create_internal_supplier(
		"_Test Internal Supplier 2",
		company,
		company,
	)

	for store in ["Inter Transfer Store 1", "Inter Transfer Store 2", "Inter Transfer Store 3"]:
		if not frappe.db.exists("Store", store):
			frappe.get_doc({"doctype": "Store", "store_name": store}).insert(ignore_permissions=True)

	warehouse = create_warehouse("_Test Internal Warehouse New A", company=company)

	to_warehouse = create_warehouse("_Test Internal Warehouse GIT A", company=company)

	pr_doc = make_purchase_receipt(company=company, warehouse=warehouse, qty=10, rate=100, do_not_submit=True)
	pr_doc.items[0].store = "Inter Transfer Store 1"
	pr_doc.submit()

	if not frappe.db.get_value("Company", company, "unrealized_profit_loss_account"):
		account = "Unrealized Profit and Loss - TCP1"
		if not frappe.db.exists("Account", account):
			frappe.get_doc(
				{
					"doctype": "Account",
					"account_name": "Unrealized Profit and Loss",
					"parent_account": "Direct Income - TCP1",
					"company": company,
					"is_group": 0,
					"account_type": "Income Account",
				}
			).insert()

		frappe.db.set_value("Company", company, "unrealized_profit_loss_account", account)

	cost_center = frappe.db.get_value("Company", company, "cost_center") or frappe.db.get_value(
		"Cost Center", {"company": company}, "name"
	)

	expene_account = frappe.db.get_value(
		"Company", company, "stock_adjustment_account"
	) or frappe.db.get_value("Account", {"company": company, "account_type": "Expense Account"}, "name")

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
