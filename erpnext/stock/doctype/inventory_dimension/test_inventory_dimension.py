# Copyright (c) 2022, Frappe Technologies Pvt. Ltd. and Contributors
# See license.txt

from functools import partial
from unittest.mock import patch

import frappe
from frappe.custom.doctype.custom_field.custom_field import create_custom_field
from frappe.utils import nowdate, nowtime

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
from erpnext.stock.doctype.stock_entry.stock_entry_utils import make_stock_entry
from erpnext.stock.doctype.stock_ledger_entry.stock_ledger_entry import (
	InventoryDimensionNegativeStockError,
	SerialNoInventoryDimensionError,
)
from erpnext.stock.doctype.warehouse.test_warehouse import create_warehouse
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

	def test_mandatory_dimension_skipped_on_stock_reconciliation_with_existing_stock(self):
		from erpnext.stock.doctype.stock_reconciliation.test_stock_reconciliation import (
			create_stock_reconciliation,
		)

		dimension = create_inventory_dimension(
			reference_document="Pallet",
			dimension_name="Pallet Reco Mandatory",
			apply_to_all_doctypes=1,
		)
		item_code = make_item(properties={"is_stock_item": 1}).name
		warehouse = "_Test Warehouse - _TC"

		dimension.db_set("reqd", 1)
		try:
			# Opening entry (current_qty == 0) still enforces the mandatory dimension.
			opening = create_stock_reconciliation(
				item_code=item_code,
				warehouse=warehouse,
				purpose="Opening Stock",
				expense_account="Temporary Opening - _TC",
				qty=5,
				rate=100,
				do_not_save=True,
			)
			self.assertRaisesRegex(
				frappe.ValidationError, "is mandatory for the Inventory Dimension", opening.save
			)

			# Receive stock with the mandatory dimension, then reconcile existing non-batch stock without it.
			if not frappe.db.exists("Pallet", "Pallet Reco Value"):
				frappe.get_doc({"doctype": "Pallet", "pallet_name": "Pallet Reco Value"}).insert(
					ignore_permissions=True
				)
			pr = make_purchase_receipt(
				item_code=item_code, warehouse=warehouse, qty=5, rate=100, do_not_save=True
			)
			pr.items[0].pallet_reco_mandatory = "Pallet Reco Value"
			pr.submit()

			reco = create_stock_reconciliation(
				item_code=item_code,
				warehouse=warehouse,
				purpose="Stock Reconciliation",
				qty=8,
				rate=100,
				do_not_save=True,
			)
			reco.save()
			reco.submit()
			self.assertEqual(reco.docstatus, 1)
		finally:
			dimension.db_set("reqd", 0)

	def test_stock_reconciliation_with_fetch_from_parent_mandatory_dimension(self):
		from erpnext.stock.doctype.stock_reconciliation.test_stock_reconciliation import (
			create_stock_reconciliation,
		)

		dimension = create_inventory_dimension(
			reference_document="Cost Center",
			dimension_name="Cost Center Reco",
			apply_to_all_doctypes=0,
			istable=1,
			document_type="Stock Reconciliation Item",
			fetch_from_parent="cost_center",
		)
		item_code = make_item(properties={"is_stock_item": 1, "valuation_method": "Moving Average"}).name
		warehouse = "_Test Warehouse - _TC"

		dimension.db_set("reqd", 1)
		try:
			pr = make_purchase_receipt(item_code=item_code, warehouse=warehouse, qty=5, rate=100)
			self.assertEqual(pr.docstatus, 1)

			reco = create_stock_reconciliation(
				item_code=item_code,
				warehouse=warehouse,
				purpose="Stock Reconciliation",
				qty=8,
				rate=100,
				do_not_save=True,
			)
			reco.cost_center = "Main - _TC"
			reco.save()
			reco.submit()

			self.assertEqual(
				frappe.db.get_value("Bin", {"item_code": item_code, "warehouse": warehouse}, "actual_qty"),
				8.0,
			)
			self.assertFalse(
				frappe.db.get_value(
					"Stock Ledger Entry",
					{"voucher_no": reco.name, "is_cancelled": 0},
					dimension.target_fieldname,
				)
			)
		finally:
			dimension.db_set("reqd", 0)

	def test_stock_reconciliation_outward_dimension_excluded_on_opening_entry(self):
		from erpnext.stock.doctype.stock_reconciliation.test_stock_reconciliation import (
			create_stock_reconciliation,
		)

		dimension = create_inventory_dimension(
			reference_document="Pallet",
			dimension_name="Pallet Outward Only Reco",
			apply_to_all_doctypes=0,
			document_type="Stock Reconciliation Item",
			type_of_transaction="Outward",
		)
		item_code = make_item(properties={"is_stock_item": 1}).name
		warehouse = "_Test Warehouse - _TC"

		if not frappe.db.exists("Pallet", "Pallet Outward Value"):
			frappe.get_doc({"doctype": "Pallet", "pallet_name": "Pallet Outward Value"}).insert(
				ignore_permissions=True
			)

		reco = create_stock_reconciliation(
			item_code=item_code,
			warehouse=warehouse,
			purpose="Stock Reconciliation",
			qty=5,
			rate=100,
			do_not_save=True,
		)
		reco.items[0].pallet_outward_only_reco = "Pallet Outward Value"
		reco.save()
		reco.submit()

		sle = frappe.db.get_value(
			"Stock Ledger Entry",
			{"voucher_no": reco.name, "is_cancelled": 0},
			["qty_after_transaction", "stock_value", dimension.target_fieldname],
			as_dict=True,
		)
		self.assertEqual(sle.qty_after_transaction, 5.0)
		self.assertEqual(sle.stock_value, 500.0)
		self.assertFalse(sle.get(dimension.target_fieldname))

	def test_standard_cost_opening_reconciliation_preserves_balance_with_dimension(self):
		from erpnext.stock.doctype.stock_reconciliation.test_stock_reconciliation import (
			create_stock_reconciliation,
		)
		from erpnext.stock.stock_ledger import update_entries_after

		dimension = create_inventory_dimension(
			reference_document="Cost Center",
			dimension_name="Cost Center Std Reco",
			apply_to_all_doctypes=0,
			istable=1,
			document_type="Stock Reconciliation Item",
			fetch_from_parent="cost_center",
		)
		item_code = make_item(properties={"is_stock_item": 1, "valuation_method": "Standard Cost"}).name
		warehouse = "_Test Warehouse - _TC"
		frappe.get_doc(
			{
				"doctype": "Item Standard Cost",
				"item_code": item_code,
				"company": "_Test Company",
				"standard_rate": 100,
			}
		).insert().submit()

		# Existing later receipt of 3, followed by a backdated opening of 5 with parent-fetched dimension.
		later_pr = make_purchase_receipt(
			item_code=item_code,
			warehouse=warehouse,
			qty=3,
			rate=100,
			posting_date=nowdate(),
			posting_time="12:00:00",
		)
		self.assertEqual(later_pr.docstatus, 1)

		reco = create_stock_reconciliation(
			item_code=item_code,
			warehouse=warehouse,
			purpose="Stock Reconciliation",
			posting_date=nowdate(),
			posting_time="10:00:00",
			qty=5,
			rate=100,
			do_not_save=True,
		)
		reco.cost_center = "Main - _TC"
		reco.save()
		reco.submit()

		sle = frappe.db.get_value(
			"Stock Ledger Entry",
			{"voucher_no": reco.name, "is_cancelled": 0},
			["name", "qty_after_transaction", "stock_value", dimension.target_fieldname],
			as_dict=True,
		)
		self.assertEqual(sle.qty_after_transaction, 5.0)
		self.assertEqual(sle.stock_value, 500.0)
		self.assertEqual(sle.get(dimension.target_fieldname), "Main - _TC")
		self.assertEqual(
			frappe.db.get_value("Bin", {"item_code": item_code, "warehouse": warehouse}, "actual_qty"),
			8.0,
		)

		# Legacy (pre-PR) rows stored actual_qty=0 with qty_after_transaction=5; replay must preserve 5.
		frappe.db.set_value("Stock Ledger Entry", sle.name, {"actual_qty": 0.0, "qty_after_transaction": 5.0})
		update_entries_after(
			{
				"item_code": item_code,
				"warehouse": warehouse,
				"posting_date": "1900-01-01",
				"posting_time": "00:00:00",
			},
			allow_negative_stock=0,
		)
		self.assertEqual(
			frappe.db.get_value("Stock Ledger Entry", sle.name, "qty_after_transaction"),
			5.0,
		)

	def test_bundle_batch_reconciliation_keeps_fetch_from_parent_negative_stock_check(self):
		from erpnext.stock.doctype.stock_reconciliation.test_stock_reconciliation import (
			create_stock_reconciliation,
		)

		dimension = create_inventory_dimension(
			reference_document="Cost Center",
			dimension_name="Cost Center Bundle Reco",
			apply_to_all_doctypes=0,
			istable=1,
			document_type="Stock Reconciliation Item",
			fetch_from_parent="cost_center",
			validate_negative_stock=0,
		)
		try:
			dimension.db_set("validate_negative_stock", 1)
			item_code = make_item(
				properties={"is_stock_item": 1, "has_batch_no": 1, "create_new_batch": 1}
			).name
			warehouse = "_Test Warehouse - _TC"

			pr = make_purchase_receipt(item_code=item_code, warehouse=warehouse, qty=5, rate=100)
			self.assertEqual(pr.docstatus, 1)
			batch_no = frappe.db.get_value(
				"Serial and Batch Entry", {"parent": pr.items[0].serial_and_batch_bundle}, "batch_no"
			)

			reco = create_stock_reconciliation(
				item_code=item_code,
				warehouse=warehouse,
				purpose="Stock Reconciliation",
				batch_no=batch_no,
				qty=2,
				rate=100,
				do_not_save=True,
			)
			reco.cost_center = "Main - _TC"
			reco.save()
			self.assertRaises(InventoryDimensionNegativeStockError, reco.submit)
		finally:
			dimension.db_set("validate_negative_stock", 0)

	def test_bundle_batch_reconciliation_evaluates_outward_dimension_per_leg(self):
		from erpnext.stock.doctype.stock_reconciliation.test_stock_reconciliation import (
			create_stock_reconciliation,
		)

		dimension = create_inventory_dimension(
			reference_document="Cost Center",
			dimension_name="Cost Center Outward Bundle",
			apply_to_all_doctypes=0,
			istable=1,
			document_type="Stock Reconciliation Item",
			type_of_transaction="Outward",
			fetch_from_parent="cost_center",
		)
		item_code = make_item(properties={"is_stock_item": 1, "has_batch_no": 1, "create_new_batch": 1}).name
		warehouse = "_Test Warehouse - _TC"

		pr = make_purchase_receipt(item_code=item_code, warehouse=warehouse, qty=5, rate=100)
		batch_no = frappe.db.get_value(
			"Serial and Batch Entry", {"parent": pr.items[0].serial_and_batch_bundle}, "batch_no"
		)

		reco = create_stock_reconciliation(
			item_code=item_code,
			warehouse=warehouse,
			purpose="Stock Reconciliation",
			batch_no=batch_no,
			qty=2,
			rate=100,
			do_not_save=True,
		)
		reco.cost_center = "Main - _TC"
		reco.save()
		reco.submit()

		sles = frappe.get_all(
			"Stock Ledger Entry",
			filters={"voucher_no": reco.name, "is_cancelled": 0},
			fields=["actual_qty", dimension.target_fieldname],
			order_by="actual_qty asc",
		)
		self.assertEqual(len(sles), 2)
		self.assertEqual(sles[0].actual_qty, -5.0)
		self.assertEqual(sles[0].get(dimension.target_fieldname), "Main - _TC")
		self.assertEqual(sles[1].actual_qty, 2.0)
		self.assertFalse(sles[1].get(dimension.target_fieldname))

	def test_serialized_reconciliation_with_inward_only_parent_dimension(self):
		from erpnext.stock.doctype.stock_reconciliation.test_stock_reconciliation import (
			create_stock_reconciliation,
		)

		dimension = create_inventory_dimension(
			reference_document="Cost Center",
			dimension_name="Cost Center Inward Serial",
			apply_to_all_doctypes=0,
			istable=1,
			document_type="Stock Reconciliation Item",
			type_of_transaction="Inward",
			fetch_from_parent="cost_center",
		)
		item_code = make_item(
			properties={"is_stock_item": 1, "has_serial_no": 1, "serial_no_series": "SERID-.####"}
		).name
		warehouse = "_Test Warehouse - _TC"

		opening = create_stock_reconciliation(
			item_code=item_code,
			warehouse=warehouse,
			purpose="Stock Reconciliation",
			qty=1,
			rate=100,
			do_not_save=True,
		)
		opening.cost_center = "Main - _TC"
		opening.save()
		opening.submit()
		opening.reload()

		sn1 = frappe.db.get_value(
			"Serial and Batch Entry", {"parent": opening.items[0].serial_and_batch_bundle}, "serial_no"
		)
		self.assertTrue(sn1)
		sn2 = (
			frappe.get_doc(
				{"doctype": "Serial No", "serial_no": frappe.generate_hash(length=10), "item_code": item_code}
			)
			.insert(ignore_permissions=True)
			.name
		)

		reco = create_stock_reconciliation(
			item_code=item_code,
			warehouse=warehouse,
			purpose="Stock Reconciliation",
			use_serial_batch_fields=1,
			serial_no=f"{sn1}\n{sn2}",
			qty=2,
			rate=100,
			do_not_save=True,
		)
		reco.cost_center = "Main - _TC"
		reco.save()
		reco.submit()

		sles = frappe.get_all(
			"Stock Ledger Entry",
			filters={"voucher_no": reco.name, "is_cancelled": 0},
			fields=["actual_qty", dimension.target_fieldname],
			order_by="actual_qty asc",
		)
		self.assertEqual(len(sles), 2)
		self.assertEqual(sles[0].actual_qty, -1.0)
		self.assertFalse(sles[0].get(dimension.target_fieldname))
		self.assertEqual(sles[1].actual_qty, 2.0)
		self.assertEqual(sles[1].get(dimension.target_fieldname), "Main - _TC")

	def test_standard_cost_dimension_reconciliation_cancel_shifts_future_balance(self):
		from frappe.utils import add_days

		from erpnext.stock.doctype.stock_reconciliation.test_stock_reconciliation import (
			create_stock_reconciliation,
		)

		create_inventory_dimension(
			reference_document="Cost Center",
			dimension_name="Cost Center Std Reco",
			apply_to_all_doctypes=0,
			istable=1,
			document_type="Stock Reconciliation Item",
			fetch_from_parent="cost_center",
		)
		warehouse = "_Test Warehouse - _TC"

		def make_standard_cost_item():
			item_code = make_item(properties={"is_stock_item": 1, "valuation_method": "Standard Cost"}).name
			frappe.get_doc(
				{
					"doctype": "Item Standard Cost",
					"item_code": item_code,
					"company": "_Test Company",
					"effective_date": add_days(nowdate(), -5),
					"standard_rate": 100,
				}
			).insert(ignore_permissions=True).submit()
			return item_code

		# 1. Additive opening (+5) followed by PR (+4 => 12 after backdated +3 PR): cancel must shift by -5 to 7.
		item_additive = make_standard_cost_item()
		reco_add = create_stock_reconciliation(
			item_code=item_additive,
			warehouse=warehouse,
			purpose="Stock Reconciliation",
			posting_date=nowdate(),
			posting_time="10:00:00",
			qty=5,
			rate=100,
			do_not_save=True,
		)
		reco_add.cost_center = "Main - _TC"
		reco_add.save()
		reco_add.submit()

		later_add = make_purchase_receipt(
			item_code=item_additive,
			warehouse=warehouse,
			qty=4,
			rate=100,
			posting_date=nowdate(),
			posting_time="12:00:00",
		)
		make_purchase_receipt(
			item_code=item_additive,
			warehouse=warehouse,
			qty=3,
			rate=100,
			posting_date=nowdate(),
			posting_time="08:00:00",
		)
		reco_add.reload()
		self.assertEqual(reco_add.items[0].current_qty, 3.0)
		reco_add.cancel()
		self.assertEqual(
			frappe.db.get_value(
				"Stock Ledger Entry",
				{"voucher_no": later_add.name, "is_cancelled": 0},
				"qty_after_transaction",
			),
			7.0,
		)
		self.assertEqual(
			frappe.db.get_value("Bin", {"item_code": item_additive, "warehouse": warehouse}, "actual_qty"),
			7.0,
		)

		# 2. Legacy balance-setting row (actual_qty=0, qty_after_transaction=5) preceded by +3 PR: cancel shifts by -2 (7 -> 5).
		item_legacy = make_standard_cost_item()
		reco_leg = create_stock_reconciliation(
			item_code=item_legacy,
			warehouse=warehouse,
			purpose="Stock Reconciliation",
			posting_date=nowdate(),
			posting_time="10:00:00",
			qty=5,
			rate=100,
			do_not_save=True,
		)
		reco_leg.cost_center = "Main - _TC"
		reco_leg.save()
		reco_leg.submit()
		frappe.db.set_value(
			"Stock Ledger Entry",
			{"voucher_no": reco_leg.name, "is_cancelled": 0},
			{"actual_qty": 0.0, "qty_after_transaction": 5.0},
		)

		later_leg = make_purchase_receipt(
			item_code=item_legacy,
			warehouse=warehouse,
			qty=2,
			rate=100,
			posting_date=nowdate(),
			posting_time="12:00:00",
		)
		make_purchase_receipt(
			item_code=item_legacy,
			warehouse=warehouse,
			qty=3,
			rate=100,
			posting_date=nowdate(),
			posting_time="08:00:00",
		)
		reco_leg.reload()
		self.assertEqual(reco_leg.items[0].current_qty, 3.0)
		reco_leg.cancel()
		self.assertEqual(
			frappe.db.get_value(
				"Stock Ledger Entry",
				{"voucher_no": later_leg.name, "is_cancelled": 0},
				"qty_after_transaction",
			),
			5.0,
		)
		self.assertEqual(
			frappe.db.get_value("Bin", {"item_code": item_legacy, "warehouse": warehouse}, "actual_qty"),
			5.0,
		)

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


def create_inventory_dimension(**args):
	args = frappe._dict(args)

	if frappe.db.exists("Inventory Dimension", args.dimension_name):
		return frappe.get_doc("Inventory Dimension", args.dimension_name)

	doc = frappe.new_doc("Inventory Dimension")
	doc.update(args)

	if not args.do_not_save:
		doc.insert(ignore_permissions=True)

	return doc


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
