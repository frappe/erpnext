# Copyright (c) 2015, Frappe Technologies Pvt. Ltd. and Contributors
# License: GNU General Public License v3. See license.txt

import json
from unittest.mock import patch

import frappe
import frappe.permissions
from frappe.core.doctype.user_permission.test_user_permission import create_user
from frappe.custom.doctype.custom_field.custom_field import create_custom_field
from frappe.query_builder.functions import Sum
from frappe.tests import change_settings
from frappe.utils import add_days, flt, getdate, nowdate, today

from erpnext.accounts.doctype.payment_request.payment_request import make_payment_request
from erpnext.accounts.party import get_party_details
from erpnext.controllers.accounts_controller import InvalidQtyError, get_due_date, update_child_qty_rate
from erpnext.maintenance.doctype.maintenance_schedule.test_maintenance_schedule import (
	make_maintenance_schedule,
)
from erpnext.maintenance.doctype.maintenance_visit.test_maintenance_visit import (
	make_maintenance_visit,
)
from erpnext.manufacturing.doctype.blanket_order.test_blanket_order import make_blanket_order
from erpnext.selling.doctype.product_bundle.product_bundle import make_new_version
from erpnext.selling.doctype.product_bundle.test_product_bundle import make_product_bundle
from erpnext.selling.doctype.sales_order.mapper import (
	create_pick_list,
	make_delivery_note,
	make_material_request,
	make_production_plan,
	make_purchase_order,
	make_raw_material_request,
	make_sales_invoice,
	make_work_orders,
)
from erpnext.selling.doctype.sales_order.sales_order import (
	WarehouseRequired,
	get_potentially_billable_sales_orders,
	has_potentially_billable_items,
)
from erpnext.stock.doctype.item.item import make_item_price
from erpnext.stock.doctype.item.test_item import make_item
from erpnext.stock.doctype.stock_entry.stock_entry_utils import make_stock_entry
from erpnext.stock.get_item_details import get_bin_details
from erpnext.stock.reorder_item import get_item_warehouse_projected_qty
from erpnext.stock.utils import InvalidWarehouseCompany
from erpnext.tests.utils import ERPNextTestSuite


class TestSalesOrder(ERPNextTestSuite):
	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		create_custom_field(
			"Sales Order",
			{
				"fieldname": "workflow_state",
				"label": "Workflow State",
				"fieldtype": "Link",
				"options": "Workflow State",
				"hidden": 1,
				"allow_on_submit": 1,
				"no_copy": 1,
			},
		)

	def test_group_warehouse_order_reserves_on_the_group_and_delivers_from_a_leaf(self):
		group = "_Test Warehouse Group - _TC"
		child = "_Test Warehouse Group-C1 - _TC"
		item = make_item(properties={"is_stock_item": 1}).name
		make_stock_entry(item_code=item, target=child, qty=10, rate=100)

		so = make_sales_order(item_code=item, qty=4, warehouse=group)
		self.assertEqual(so.items[0].warehouse, group)
		# projected when the order was saved, from the stock of the group's children
		self.assertEqual(so.items[0].projected_qty, 10)
		reserved_qty = lambda warehouse: flt(  # noqa: E731
			frappe.db.get_value("Bin", {"item_code": item, "warehouse": warehouse}, "reserved_qty")
		)
		self.assertEqual(reserved_qty(group), 4)
		self.assertEqual(reserved_qty(child), 0)
		# auto reorder for the group sees the stock of its children less the order
		self.assertEqual(get_item_warehouse_projected_qty({item: 1})[item][group], 6)

		# only the order takes a group: its invoice row does not carry it
		self.assertNotEqual(make_sales_invoice(so.name).items[0].warehouse, group)

		# and the delivery is refused until a leaf is chosen
		dn = make_delivery_note(so.name)
		self.assertRaisesRegex(frappe.ValidationError, "is a group warehouse", dn.save)

		dn.items[0].warehouse = child
		dn.submit()
		self.assertEqual(reserved_qty(group), 0)

	def test_group_warehouse_order_counts_for_the_warehouses_under_it(self):
		group = "_Test Warehouse Group - _TC"
		child = "_Test Warehouse Group-C1 - _TC"
		item = make_item(properties={"is_stock_item": 1}).name
		make_stock_entry(item_code=item, target=child, qty=10, rate=100)
		make_sales_order(item_code=item, qty=10, warehouse=group)

		# the stock is promised: the next order on the child or on the group has nothing left
		for warehouse in (child, group):
			so = make_sales_order(item_code=item, qty=1, warehouse=warehouse, do_not_submit=True)
			self.assertEqual(so.items[0].projected_qty, 0)

	def test_group_warehouse_order_is_not_shown_to_a_user_limited_to_a_child(self):
		group = "_Test Warehouse Group - _TC"
		child = "_Test Warehouse Group-C1 - _TC"
		item = make_item(properties={"is_stock_item": 1}).name
		make_stock_entry(item_code=item, target=child, qty=10, rate=100)
		make_sales_order(item_code=item, qty=10, warehouse=group)

		user = create_user("test_so_child_warehouse_user@example.com", "Sales User", "Stock User")
		frappe.permissions.add_user_permission("Warehouse", child, user.name)
		with self.set_user(user.name):
			so = make_sales_order(item_code=item, qty=1, warehouse=child, do_not_submit=True)

		self.assertEqual(so.items[0].projected_qty, 10)

	def test_group_warehouse_purchase_order_is_shared_by_auto_reorder(self):
		from erpnext.buying.doctype.purchase_order.test_purchase_order import create_purchase_order
		from erpnext.stock.reorder_item import _reorder_item

		children = ["_Test Warehouse Group-C1 - _TC", "_Test Warehouse Group-C2 - _TC"]
		levels = [
			{
				"warehouse": warehouse,
				"warehouse_reorder_level": 5,
				"warehouse_reorder_qty": 10,
				"material_request_type": "Purchase",
			}
			for warehouse in children
		]
		# 10 bought on the group cover one child, whichever comes first, and 20 cover both
		for ordered_qty, requested_qty in ((10, [10]), (20, [])):
			item = make_item(properties={"is_stock_item": 1, "reorder_levels": levels}).name
			create_purchase_order(item_code=item, qty=ordered_qty, warehouse="_Test Warehouse Group - _TC")
			requested = [
				row
				for material_request in _reorder_item() or []
				for row in material_request.items
				if row.item_code == item
			]
			self.assertEqual([row.qty for row in requested], requested_qty)
			self.assertTrue(all(row.warehouse in children for row in requested))

	@ERPNextTestSuite.change_settings("Selling Settings", {"validate_selling_price": 1})
	def test_group_warehouse_order_is_priced_against_the_stock_under_it(self):
		group = "_Test Warehouse Group - _TC"
		item = make_item(properties={"is_stock_item": 1}).name
		make_stock_entry(item_code=item, target="_Test Warehouse Group-C1 - _TC", qty=10, rate=100)
		make_stock_entry(item_code=item, target="_Test Warehouse Group-C2 - _TC", qty=10, rate=200)

		so = make_sales_order(item_code=item, qty=1, rate=160, warehouse=group, do_not_submit=True)
		self.assertEqual(so.items[0].valuation_rate, 150)
		self.assertEqual(so.items[0].gross_profit, 10)

		so.items[0].rate = 140
		self.assertRaisesRegex(frappe.ValidationError, "Selling rate for item .* is lower than its", so.save)

	def test_group_warehouse_order_is_picked_under_the_group_first(self):
		group = "_Test Warehouse Group - _TC"
		child = "_Test Warehouse Group-C1 - _TC"
		outside = "_Test Warehouse - _TC"
		item = make_item(properties={"is_stock_item": 1}).name
		make_stock_entry(item_code=item, target=outside, qty=10, rate=100)
		make_stock_entry(item_code=item, target=child, qty=3, rate=100)

		pick_list = create_pick_list(make_sales_order(item_code=item, qty=4, warehouse=group).name)
		pick_list.insert()
		# the stock under the group first, the rest from where it is
		self.assertEqual(
			[(row.warehouse, row.qty) for row in pick_list.locations], [(child, 3), (outside, 1)]
		)

	@ERPNextTestSuite.change_settings(
		"Stock Settings", {"enable_stock_reservation": 1, "auto_reserve_stock": 1}
	)
	def test_group_warehouse_order_is_produced_under_the_group(self):
		from erpnext.manufacturing.doctype.production_plan.test_production_plan import make_bom

		group = "_Test Warehouse Group - _TC"
		item = make_item(properties={"is_stock_item": 1}).name
		bom = make_bom(item=item, raw_materials=[make_item(properties={"is_stock_item": 1}).name])
		so = make_sales_order(item_code=item, qty=2, warehouse=group)
		row = {"item_code": item, "pending_qty": 2, "bom": bom.name, "warehouse": group, "description": item}
		row["sales_order_item"] = so.items[0].name

		# the target is left to be chosen, and has to be a leaf under the order's group
		work_order = frappe.get_doc(
			"Work Order", make_work_orders(json.dumps({"items": [row]}), so.name, so.company)[0]
		)
		self.assertFalse(work_order.fg_warehouse)
		for warehouse, error in (
			(group, "is a group warehouse"),
			("_Test Warehouse - _TC", "is not allowed"),
			("_Test Warehouse Group-C1 - _TC", None),
		):
			work_order.reload()
			work_order.update({"fg_warehouse": warehouse, "wip_warehouse": "_Test Warehouse - _TC"})
			if error:
				self.assertRaisesRegex(frappe.ValidationError, error, work_order.save)
			else:
				work_order.save()

	def test_group_warehouse_row_is_added_from_update_items(self):
		group = "_Test Warehouse Group - _TC"
		so = make_sales_order(item_code=make_item().name, qty=4, warehouse=group)
		rows = [
			{"item_code": so.items[0].item_code, "qty": 4, "rate": 100, "docname": so.items[0].name},
			{"item_code": make_item().name, "qty": 1, "rate": 100, "warehouse": group},
		]
		update_child_qty_rate("Sales Order", json.dumps(rows), so.name)

		so.reload()
		self.assertEqual(so.items[1].warehouse, group)

	def test_group_warehouse_is_refused_for_a_bundle_row(self):
		component = make_item(properties={"is_stock_item": 1}).name
		bundle = make_item(properties={"is_stock_item": 0}).name
		make_product_bundle(bundle, [component])

		so = make_sales_order(
			item_code=bundle, qty=2, warehouse="_Test Warehouse Group - _TC", do_not_save=True
		)
		self.assertRaisesRegex(frappe.ValidationError, "is a group warehouse", so.save)

	def test_group_warehouse_is_refused_for_a_bundle_row_beside_a_normal_row(self):
		group = "_Test Warehouse Group - _TC"
		component = make_item(properties={"is_stock_item": 1}).name
		bundle = make_item(properties={"is_stock_item": 0}).name
		make_product_bundle(bundle, [component])

		so = make_sales_order(item_code=make_item().name, qty=1, warehouse=group, do_not_save=True)
		so.append("items", {"item_code": bundle, "qty": 2, "rate": 100, "warehouse": group})
		self.assertRaisesRegex(frappe.ValidationError, "is a group warehouse", so.save)

	def test_group_warehouse_is_refused_as_an_order_target_warehouse(self):
		so = make_sales_order(do_not_save=True)
		so.items[0].target_warehouse = "_Test Warehouse Group - _TC"
		self.assertRaisesRegex(frappe.ValidationError, "is a group warehouse", so.save)

	@ERPNextTestSuite.change_settings(
		"Stock Settings",
		{
			"auto_insert_price_list_rate_if_missing": 1,
			"update_existing_price_list_rate": 1,
			"update_price_list_based_on": "Rate",
		},
	)
	def test_sales_order_expired_item_price(self):
		price_list = "_Test Price List"

		item_1 = make_item("_Test Expired Item 1", {"is_stock_item": 1})

		frappe.db.delete("Item Price", {"item_code": item_1.item_code})

		item_price = frappe.new_doc("Item Price")
		item_price.item_code = item_1.item_code
		item_price.price_list = price_list
		item_price.price_list_rate = 100
		item_price.valid_from = add_days(today(), -10)
		item_price.valid_upto = add_days(today(), -5)
		item_price.save()

		so = make_sales_order(
			item_code=item_1.item_code, qty=1, rate=1000, selling_price_list=price_list, do_not_save=True
		)
		so.save()
		so.reload()

		self.assertEqual(frappe.db.get_value("Item Price", item_price.name, "price_list_rate"), 100)
		self.assertEqual(
			frappe.db.count("Item Price", {"item_code": item_1.item_code, "price_list": price_list}),
			2,
		)
		all_item_prices = frappe.get_all(
			"Item Price", filters={"item_code": item_1.item_code}, order_by="valid_from desc"
		)
		self.assertEqual(frappe.db.get_value("Item Price", all_item_prices[0].name, "price_list_rate"), 1000)

	def test_sales_order_with_product_bundle_for_partial_material_request(self):
		from erpnext.selling.doctype.product_bundle.product_bundle import get_active_product_bundle

		product_bundle = frappe.get_doc(
			"Product Bundle", get_active_product_bundle("_Test Product Bundle Item")
		)
		so = make_sales_order(item_code=product_bundle.new_item_code, qty=2)
		mr = make_material_request(so.name)
		mr.items[0].qty = 4
		mr.items[1].qty = 2
		mr.items[0].schedule_date = today()
		mr.items[1].schedule_date = today()
		mr.save()
		mr.submit()
		mr.reload()
		self.assertEqual(mr.items[0].qty, 4)
		mr = make_material_request(so.name)
		self.assertEqual(mr.items[0].qty, 6)

	def test_bundle_component_requested_in_another_uom_records_the_stock_qty(self):
		component = make_item(
			"_Test Bundle Component In Box",
			{"is_stock_item": 1, "uoms": [{"uom": "Box", "conversion_factor": 10}]},
		).name
		bundle_item = make_item("_Test Bundle Of Boxed Component", {"is_stock_item": 0}).name
		make_product_bundle(bundle_item, [component], qty=10)

		so = make_sales_order(item_code=bundle_item, qty=2)
		mr = make_material_request(so.name)
		mr.items[0].update({"uom": "Box", "conversion_factor": 10, "qty": 1, "schedule_date": today()})
		mr.submit()

		self.assertEqual(frappe.db.get_value("Packed Item", so.packed_items[0].name, "requested_qty"), 10)
		self.assertEqual(make_material_request(so.name).items[0].qty, 10)

	def test_sales_order_with_full_material_request(self):
		so = make_sales_order(item_code="_Test Item", qty=5, do_not_submit=True)
		so.submit()
		mr = make_material_request(so.name)
		mr.save()
		mr.submit()
		mr.reload()
		self.assertRaises(frappe.ValidationError, make_material_request, so.name)

	@ERPNextTestSuite.change_settings("Selling Settings", {"skip_delivery_note_for_service_items": 1})
	def test_maintenance_order_completes_with_service_items(self):
		service_item = make_item("_Test Service Item For Skip DN", {"is_stock_item": 0}).name
		so = make_sales_order(item_code=service_item, qty=2, rate=100, do_not_submit=True)
		so.order_type = "Maintenance"
		so.save()
		so.submit()

		self.assertEqual(so.items[0].skip_delivery, 1)
		self.assertEqual(flt(so.per_delivered), 100)
		self.assertEqual(so.delivery_status, "Not Applicable")

		si = make_sales_invoice(so.name)
		si.insert()
		si.submit()

		so.reload()
		self.assertEqual(so.status, "Completed")

	@ERPNextTestSuite.change_settings("Selling Settings", {"skip_delivery_note_for_service_items": 1})
	def test_auto_skip_delivery_note_for_service_items(self):
		service_item = make_item("_Test Service Item For Skip DN", {"is_stock_item": 0}).name
		so = make_sales_order(item_code=service_item, qty=2, rate=100)
		so.reload()

		self.assertEqual(so.items[0].skip_delivery, 1)
		self.assertEqual(flt(so.per_delivered), 100)
		self.assertEqual(so.delivery_status, "Not Applicable")
		self.assertEqual(so.status, "To Bill")

		si = make_sales_invoice(so.name)
		si.insert()
		si.submit()

		so.reload()
		self.assertEqual(so.status, "Completed")

	@ERPNextTestSuite.change_settings("Selling Settings", {"skip_delivery_note_for_service_items": 1})
	def test_mixed_sales_order_with_service_items(self):
		service_item = make_item("_Test Service Item For Skip DN", {"is_stock_item": 0}).name
		make_stock_entry(item_code="_Test Item", target="_Test Warehouse - _TC", qty=10, rate=100)

		so = make_sales_order(
			item_list=[
				{
					"item_code": "_Test Item",
					"qty": 2,
					"rate": 100,
					"warehouse": "_Test Warehouse - _TC",
				},
				{"item_code": service_item, "qty": 1, "rate": 50},
			]
		)

		self.assertEqual(so.items[0].skip_delivery, 0)
		self.assertEqual(so.items[1].skip_delivery, 1)

		dn = make_delivery_note(so.name)
		self.assertEqual(len(dn.items), 1)
		self.assertEqual(dn.items[0].item_code, "_Test Item")
		dn.insert()
		dn.submit()

		so.reload()
		self.assertEqual(flt(so.per_delivered), 100)

		si = make_sales_invoice(so.name)
		si.insert()
		si.submit()

		so.reload()
		self.assertEqual(so.status, "Completed")

	@ERPNextTestSuite.change_settings(
		"Selling Settings",
		{"skip_delivery_note_for_service_items": 1, "dn_required": "Yes"},
	)
	def test_dn_required_allows_invoicing_skipped_service_rows(self):
		service_item = make_item("_Test Service Item For Skip DN", {"is_stock_item": 0}).name
		so = make_sales_order(item_code=service_item, qty=1, rate=100)
		self.assertEqual(so.items[0].skip_delivery, 1)

		si = make_sales_invoice(so.name)
		si.insert()
		si.submit()

		so.reload()
		self.assertEqual(so.status, "Completed")

	@ERPNextTestSuite.change_settings("Selling Settings", {"dn_required": "Yes"})
	def test_dn_required_allows_invoicing_drop_ship_rows(self):
		so = make_sales_order(
			item_list=[
				{
					"item_code": "_Test Item",
					"qty": 1,
					"rate": 100,
					"delivered_by_supplier": 1,
					"supplier": "_Test Supplier",
				}
			]
		)

		make_sales_invoice(so.name).insert()

	@ERPNextTestSuite.change_settings("Selling Settings", {"skip_delivery_note_for_service_items": 1})
	def test_no_skip_delivery_for_bundle_with_stock_items(self):
		make_item("_Test Bundle Parent For Skip DN", {"is_stock_item": 0})
		make_item("_Test Bundle Child For Skip DN", {"is_stock_item": 1})
		make_product_bundle("_Test Bundle Parent For Skip DN", ["_Test Bundle Child For Skip DN"], 1)

		so = make_sales_order(item_code="_Test Bundle Parent For Skip DN", qty=1, rate=100)

		self.assertEqual(so.items[0].skip_delivery, 0)

	def test_service_item_needs_delivery_when_setting_disabled(self):
		service_item = make_item("_Test Service Item For Skip DN", {"is_stock_item": 0}).name
		so = make_sales_order(item_code=service_item, qty=1, rate=100)

		self.assertEqual(so.items[0].skip_delivery, 0)
		self.assertEqual(flt(so.per_delivered), 0)

		si = make_sales_invoice(so.name)
		si.insert()
		si.submit()

		so.reload()
		self.assertEqual(so.status, "To Deliver")

	@ERPNextTestSuite.change_settings("Selling Settings", {"skip_delivery_note_for_service_items": 1})
	def test_stale_skip_delivery_cleared_after_setting_disabled(self):
		service_item = make_item("_Test Service Item For Skip DN", {"is_stock_item": 0}).name
		so = make_sales_order(item_code=service_item, qty=1, rate=100, do_not_submit=True)

		self.assertEqual(so.items[0].skip_delivery, 1)
		self.assertEqual(flt(so.per_delivered), 100)
		self.assertEqual(so.delivery_status, "Not Applicable")

		with self.change_settings("Selling Settings", {"skip_delivery_note_for_service_items": 0}):
			so.save()

		self.assertEqual(so.items[0].skip_delivery, 0)
		self.assertEqual(flt(so.per_delivered), 0)
		self.assertEqual(so.delivery_status, "Not Delivered")

	@ERPNextTestSuite.change_settings(
		"Selling Settings", {"allow_multiple_items": 1, "allow_negative_rates_for_items": 1}
	)
	def test_sales_order_with_negative_rate(self):
		"""
		Test if negative rate is allowed in Sales Order via doc submission and update items
		"""
		so = make_sales_order(qty=1, rate=100, do_not_save=True)
		so.append("items", {"item_code": "_Test Item", "qty": 1, "rate": -10})
		so.save()
		so.submit()

		first_item = so.get("items")[0]
		second_item = so.get("items")[1]
		trans_item = json.dumps(
			[
				{
					"item_code": first_item.item_code,
					"rate": first_item.rate,
					"qty": first_item.qty,
					"docname": first_item.name,
				},
				{
					"item_code": second_item.item_code,
					"rate": -20,
					"qty": second_item.qty,
					"docname": second_item.name,
				},
			]
		)
		update_child_qty_rate("Sales Order", trans_item, so.name)

	@ERPNextTestSuite.change_settings("Selling Settings", {"allow_negative_rates_for_items": 0})
	def test_sales_order_negative_grand_total_blocked_without_setting(self):
		so = make_sales_order(qty=1, rate=100, do_not_save=True)
		so.append("items", {"item_code": "_Test Item 2", "qty": 1, "rate": -150})
		self.assertRaises(frappe.ValidationError, so.save)

	@ERPNextTestSuite.change_settings("Selling Settings", {"allow_negative_rates_for_items": 1})
	def test_sales_order_negative_grand_total_allowed_with_setting(self):
		"""Use a negative rate to represent a credit while order quantities remain positive."""
		so = make_sales_order(qty=1, rate=100, do_not_save=True)
		so.append("items", {"item_code": "_Test Item 2", "qty": 1, "rate": -150})
		so.save()
		so.submit()
		self.assertEqual(so.docstatus, 1)
		self.assertTrue(so.base_grand_total < 0)

	@ERPNextTestSuite.change_settings("Selling Settings", {"allow_negative_rates_for_items": 0})
	def test_sales_order_negative_rate_error_links_to_selling_settings(self):
		so = make_sales_order(qty=1, rate=100, do_not_save=True)
		so.append("items", {"item_code": "_Test Item 2", "qty": 1, "rate": -10})
		so.save()

		with self.assertRaises(frappe.ValidationError):
			so.submit()

		self.assertIn("selling-settings", frappe.local.message_log[-1]["message"])

	@ERPNextTestSuite.change_settings("Selling Settings", {"allow_multiple_items": 1})
	def test_sales_order_qty(self):
		so = make_sales_order(qty=1, do_not_save=True)

		# NonNegativeError with qty=-1
		so.append(
			"items",
			{
				"item_code": "_Test Item",
				"qty": -1,
				"rate": 10,
			},
		)
		self.assertRaises(frappe.NonNegativeError, so.save)

		# InvalidQtyError with qty=0
		so.items[1].qty = 0
		self.assertRaises(InvalidQtyError, so.save)

		# No error with qty=1
		so.items[1].qty = 1
		so.save()
		self.assertEqual(so.items[0].qty, 1)

	def test_sales_order_zero_qty_cannot_be_forced_by_the_client(self):
		so = make_sales_order(qty=0, do_not_save=True)
		so.has_unit_price_items = 1

		self.assertRaises(InvalidQtyError, so.save)

	def test_sales_order_zero_qty(self):
		po = make_sales_order(qty=0, do_not_save=True)

		with change_settings("Selling Settings", {"allow_zero_qty_in_sales_order": 1}):
			po.save()
			self.assertEqual(po.items[0].qty, 0)

	def test_make_material_request(self):
		so = make_sales_order(do_not_submit=True)

		self.assertRaises(frappe.ValidationError, make_material_request, so.name)

		so.submit()
		mr = make_material_request(so.name)

		self.assertEqual(mr.material_request_type, "Purchase")
		self.assertEqual(len(mr.get("items")), len(so.get("items")))

		for item in mr.get("items"):
			actual_qty = get_bin_details(item.item_code, item.warehouse, mr.company, True).get(
				"actual_qty", 0
			)
			self.assertEqual(flt(item.actual_qty), actual_qty)

	def test_make_delivery_note(self):
		so = make_sales_order(do_not_submit=True)

		self.assertRaises(frappe.ValidationError, make_delivery_note, so.name)

		so.submit()
		dn = make_delivery_note(so.name)

		self.assertEqual(dn.doctype, "Delivery Note")
		self.assertEqual(len(dn.get("items")), len(so.get("items")))

	def test_over_delivery_of_fully_delivered_rows(self):
		item_list = []
		for item_name in ("_Test Over Delivery Item A", "_Test Over Delivery Item B"):
			item = make_item(item_name, {"is_stock_item": 1, "over_delivery_receipt_allowance": 50}).name
			make_stock_entry(item_code=item, target="_Test Warehouse - _TC", qty=20, rate=100)
			item_list.append(
				{"item_code": item, "qty": 10, "rate": 100, "warehouse": "_Test Warehouse - _TC"}
			)

		so = make_sales_order(item_list=item_list)
		first_row, second_row = (row.name for row in so.items)

		def deliver(*selected_rows):
			return make_delivery_note(so.name, kwargs={"filtered_children": list(selected_rows)})

		def get_mapped_rows(*selected_rows):
			return [(row.so_detail, row.qty) for row in deliver(*selected_rows).items]

		def has_over_deliverable_rows():
			so.load_from_db()
			so.run_method("onload")
			return so.get_onload("has_over_deliverable_rows")

		self.assertFalse(has_over_deliverable_rows())

		deliver(first_row).submit()
		self.assertTrue(has_over_deliverable_rows())
		self.assertEqual(get_mapped_rows(), [(second_row, 10)])
		self.assertEqual(get_mapped_rows(first_row, second_row), [(first_row, 5), (second_row, 10)])

		deliver(second_row).submit()
		self.assertEqual(get_mapped_rows(), [(first_row, 5), (second_row, 5)])

		deliver(first_row).submit()
		self.assertTrue(has_over_deliverable_rows())
		self.assertEqual(get_mapped_rows(), [(second_row, 5)])

		deliver(second_row).submit()
		self.assertFalse(has_over_deliverable_rows())
		self.assertEqual(get_mapped_rows(), [])

	@ERPNextTestSuite.change_settings("Stock Settings", {"over_delivery_receipt_allowance": 0})
	def test_over_delivery_of_bundle_is_blocked(self):
		# a bundle parent is non-stock, but its components move real stock, so it must obey the limit
		component = make_item(properties={"is_stock_item": 1}).name
		make_stock_entry(item_code=component, target="_Test Warehouse - _TC", qty=50, rate=100)
		bundle = make_item(properties={"is_stock_item": 0}).name
		make_product_bundle(bundle, [component], qty=2)

		so = make_sales_order(item_code=bundle, qty=2, warehouse="_Test Warehouse - _TC")

		dn = make_delivery_note(so.name)
		dn.items[0].qty = 5
		self.assertRaises(frappe.ValidationError, dn.submit)

	def test_cancel_releases_components_of_a_disabled_bundle(self):
		component = make_item(properties={"is_stock_item": 1}).name
		bundle = make_item(properties={"is_stock_item": 0}).name
		product_bundle = make_product_bundle(bundle, [component], qty=2)

		so = make_sales_order(item_code=bundle, qty=5, warehouse="_Test Warehouse - _TC")

		def reserved_qty():
			return frappe.db.get_value(
				"Bin", {"item_code": component, "warehouse": "_Test Warehouse - _TC"}, "reserved_qty"
			)

		self.assertEqual(reserved_qty(), 10)

		product_bundle.db_set("disabled", 1)
		frappe.get_doc("Sales Order", so.name).cancel()
		self.assertEqual(reserved_qty(), 0)

	def test_deleting_a_disabled_bundle_row_releases_its_components(self):
		component = make_item(properties={"is_stock_item": 1}).name
		bundle = make_item(properties={"is_stock_item": 0}).name
		product_bundle = make_product_bundle(bundle, [component], qty=2)

		so = make_sales_order(item_code=bundle, qty=5, warehouse="_Test Warehouse - _TC", do_not_submit=True)
		so.append("items", dict(so.items[0].as_dict(), name=None, item_code="_Test Item"))
		so.submit()

		def reserved_qty():
			return frappe.db.get_value(
				"Bin", {"item_code": component, "warehouse": "_Test Warehouse - _TC"}, "reserved_qty"
			)

		self.assertEqual(reserved_qty(), 10)

		product_bundle.db_set("disabled", 1)
		row = so.items[1]
		trans_item = [
			{
				"docname": row.name,
				"item_code": row.item_code,
				"qty": row.qty,
				"rate": row.rate,
				"conversion_factor": row.conversion_factor,
			}
		]
		update_child_qty_rate("Sales Order", json.dumps(trans_item), so.name)
		self.assertEqual(reserved_qty(), 0)

	def test_over_delivery_keeps_whole_number_uom_qty(self):
		item = make_item(
			"_Test Over Delivery Whole Item",
			{"is_stock_item": 1, "stock_uom": "_Test UOM", "over_delivery_receipt_allowance": 50},
		).name
		make_stock_entry(item_code=item, target="_Test Warehouse - _TC", qty=10, rate=100)
		so = make_sales_order(item_code=item, qty=3)
		make_delivery_note(so.name).submit()

		self.assertEqual([row.qty for row in make_delivery_note(so.name).items], [1])

	def test_make_production_plan(self):
		from erpnext.manufacturing.doctype.production_plan.test_production_plan import make_bom

		fg_item = make_item("Test PP FG Item", {"is_stock_item": 1}).name
		make_bom(item=fg_item, rate=100, raw_materials=["_Test Item"])

		so = make_sales_order(item_code=fg_item, do_not_submit=True)
		self.assertRaises(frappe.ValidationError, make_production_plan, so.name)

		so.submit()
		pp = make_production_plan(so.name)

		self.assertEqual(pp.doctype, "Production Plan")
		self.assertGreater(len(pp.get("po_items")), 0)
		self.assertEqual(pp.get("po_items")[0].sales_order, so.name)
		self.assertEqual(pp.get("sales_orders")[0].sales_order, so.name)
		self.assertEqual(getdate(pp.get("sales_orders")[0].sales_order_date), getdate(so.transaction_date))
		self.assertEqual(pp.get("sales_orders")[0].customer, so.customer)
		self.assertEqual(pp.get("sales_orders")[0].grand_total, so.base_grand_total)

	def test_make_sales_invoice(self):
		so = make_sales_order(do_not_submit=True)

		self.assertRaises(frappe.ValidationError, make_sales_invoice, so.name)

		so.submit()
		si = make_sales_invoice(so.name)

		self.assertEqual(len(si.get("items")), len(so.get("items")))
		self.assertEqual(len(si.get("items")), 1)

		si.insert()
		si.submit()

		si1 = make_sales_invoice(so.name)
		self.assertEqual(len(si1.get("items")), 0)

	def test_billing_within_rounding_of_full_completes_order(self):
		make_stock_entry(item_code="_Test Item", target="_Test Warehouse - _TC", qty=1, rate=100)
		so = make_sales_order(qty=1, rate=1000000)

		# 999999.99 / 1000000 rounds to 99.999999%, which already counts as fully billed
		si = make_sales_invoice(so.name)
		si.items[0].rate = 999999.99
		si.insert()
		si.submit()

		so.reload()
		self.assertEqual(so.per_billed, 100)
		self.assertEqual(so.billing_status, "Fully Billed")
		self.assertEqual(so.status, "To Deliver")

		make_delivery_note(so.name).submit()

		so.reload()
		self.assertEqual(so.status, "Completed")

	def test_update_items_sets_billing_status(self):
		so = make_sales_order(qty=10)
		si = make_sales_invoice(so.name)
		si.items[0].qty = 8
		si.submit()

		trans_item = [
			{
				"docname": so.items[0].name,
				"item_code": so.items[0].item_code,
				"qty": 8,
				"rate": so.items[0].rate,
			}
		]
		update_child_qty_rate("Sales Order", json.dumps(trans_item), so.name)

		so.reload()
		self.assertEqual(so.per_billed, 100)
		self.assertEqual(so.billing_status, "Fully Billed")

	def test_make_sales_invoice_for_pending_qty_with_item_billing_allowance(self):
		item = make_item(
			"_Test Over Billed Pending Qty Item",
			{"is_stock_item": 1, "over_billing_allowance": 0},
		).name
		so = make_sales_order(item_code=item, qty=390, rate=100)

		for _ in range(2):
			si = make_sales_invoice(so.name)
			si.get("items")[0].qty = 120
			si.get("items")[0].rate = 162.50
			si.insert()
			si.submit()

		so.load_from_db()
		self.assertEqual(flt(so.per_billed), 100)
		self.assertEqual(so.get("items")[0].billed_amt, so.get("items")[0].amount)

		filters = {"docstatus": 1, "company": so.company, "customer": so.customer}

		def is_offered(txt=""):
			rows = get_potentially_billable_sales_orders("Sales Order", txt, "name", 0, 50, filters)
			return so.name in [row.name for row in rows]

		with change_settings("Accounts Settings", {"over_billing_allowance": 100}):
			self.assertTrue(has_potentially_billable_items(so.name))
			self.assertTrue(is_offered())
			self.assertEqual(make_sales_invoice(so.name).get("items")[0].qty, 150)

		with change_settings("Accounts Settings", {"over_billing_allowance": 0}):
			self.assertFalse(has_potentially_billable_items(so.name))
			self.assertEqual(len(make_sales_invoice(so.name).get("items")), 0)

			frappe.db.set_value("Item", item, "over_billing_allowance", 100)

			so.run_method("onload")
			self.assertTrue(so.get_onload("has_potentially_billable_items"))
			self.assertTrue(is_offered(so.customer))

			si = make_sales_invoice(so.name)
			self.assertEqual(len(si.get("items")), 1)
			self.assertEqual(si.get("items")[0].qty, 150)

	def test_make_sales_invoice_skips_fully_invoiced_free_item(self):
		free_item = make_item("_Test Free Item", {"is_stock_item": 1}).name
		so = make_sales_order(qty=10, rate=100, do_not_submit=True)
		so.append("items", {"item_code": free_item, "qty": 5, "rate": 0, "warehouse": so.items[0].warehouse})
		so.submit()

		si = make_sales_invoice(so.name)
		self.assertEqual([row.qty for row in si.items], [10, 5])
		si.insert()
		si.submit()

		self.assertEqual(len(make_sales_invoice(so.name).items), 0)

	def test_fully_billed_order_is_not_offered_within_billing_allowance(self):
		item = make_item(
			"_Test Fully Billed Allowance Item",
			{"is_stock_item": 1, "over_billing_allowance": 0},
		).name
		so = make_sales_order(item_code=item, qty=10, rate=100)

		si = make_sales_invoice(so.name)
		si.insert()
		si.submit()

		so.load_from_db()
		self.assertEqual(flt(so.per_billed), 100)

		filters = {"docstatus": 1, "company": so.company, "customer": so.customer}

		with change_settings("Accounts Settings", {"over_billing_allowance": 100}):
			self.assertFalse(has_potentially_billable_items(so.name))

			rows = get_potentially_billable_sales_orders("Sales Order", "", "name", 0, 50, filters)
			self.assertNotIn(so.name, [row.name for row in rows])

			self.assertEqual(len(make_sales_invoice(so.name).get("items")), 0)

	def test_billable_orders_filtered_by_item_code(self):
		so = make_sales_order(qty=10, rate=100)

		def is_offered(item_code):
			filters = [
				["Sales Order", "docstatus", "=", 1],
				["Sales Order", "company", "=", so.company],
				["Sales Order", "customer", "=", so.customer],
				["Sales Order Item", "item_code", "=", item_code],
			]
			rows = get_potentially_billable_sales_orders("Sales Order", "", "name", 0, 50, filters)
			return so.name in [row.name for row in rows]

		self.assertTrue(is_offered(so.items[0].item_code))
		self.assertFalse(is_offered("_Test Item 2"))

	def test_full_qty_billed_below_amount_is_offered_with_zero_qty(self):
		so = make_sales_order(qty=1, rate=1000)

		si = make_sales_invoice(so.name)
		si.get("items")[0].rate = 400
		si.insert()
		si.submit()

		filters = {"docstatus": 1, "company": so.company, "customer": so.customer}
		rows = get_potentially_billable_sales_orders("Sales Order", "", "name", 0, 50, filters)
		self.assertIn(so.name, [row.name for row in rows])
		self.assertTrue(has_potentially_billable_items(so.name))

		si = make_sales_invoice(so.name)
		self.assertEqual([row.qty for row in si.get("items")], [0])
		self.assertEqual(len(make_sales_invoice(so.name, target_doc=si).get("items")), 1)

		si.get("items")[0].qty = 1
		si.get("items")[0].rate = 600
		si.insert()
		si.submit()

		so.load_from_db()
		self.assertEqual(flt(so.per_billed), 100)
		self.assertFalse(has_potentially_billable_items(so.name))

	def test_order_with_sub_precision_pending_qty_is_not_offered(self):
		item = make_item("_Test Sub Precision Qty Item", {"is_stock_item": 1}).name
		so = make_sales_order(item_code=item, qty=10, rate=100)

		si = make_sales_invoice(so.name)
		si.insert()
		si.submit()

		qty_precision = frappe.get_precision("Sales Order Item", "qty")
		billed_qty = 10 - 10 ** -(qty_precision + 1)
		frappe.db.set_value(
			"Sales Invoice Item", si.get("items")[0].name, "qty", billed_qty, update_modified=False
		)

		with change_settings("Accounts Settings", {"over_billing_allowance": 100}):
			self.assertFalse(has_potentially_billable_items(so.name))
			self.assertEqual(len(make_sales_invoice(so.name).get("items")), 0)

	def test_make_sales_invoice_after_return_and_redelivery(self):
		from erpnext.stock.doctype.delivery_note.mapper import make_sales_return

		so = make_sales_order(qty=10, rate=100)
		dn = create_dn_against_so(so.name, 10)

		dn_return = frappe.get_doc(make_sales_return(dn.name).as_dict())
		dn_return.insert()
		dn_return.submit()

		self.assertEqual(len(make_sales_invoice(so.name).get("items")), 0)

		create_dn_against_so(so.name, 10)

		so.load_from_db()
		item = so.get("items")[0]
		self.assertEqual(item.delivered_qty, 10)
		self.assertEqual(item.returned_qty, 10)

		si = make_sales_invoice(so.name)
		self.assertEqual(si.get("items")[0].qty, 10)

	def test_make_sales_invoice_bills_ordered_qty_for_partial_delivery(self):
		so = make_sales_order(qty=10, rate=100)
		create_dn_against_so(so.name, 4)

		si = make_sales_invoice(so.name)
		self.assertEqual(si.get("items")[0].qty, 10)

	def test_make_sales_invoice_after_partial_billing_return_and_redelivery(self):
		from erpnext.stock.doctype.delivery_note.mapper import make_sales_return

		so = make_sales_order(qty=10, rate=100)
		dn = create_dn_against_so(so.name, 10)

		si = make_sales_invoice(so.name)
		si.get("items")[0].qty = 4
		si.insert()
		si.submit()

		dn_return = frappe.get_doc(make_sales_return(dn.name).as_dict())
		dn_return.insert()
		dn_return.submit()
		create_dn_against_so(so.name, 5)

		so.load_from_db()
		item = so.get("items")[0]
		self.assertEqual(item.delivered_qty, 5)
		self.assertEqual(item.returned_qty, 10)
		self.assertEqual(item.billed_amt, 400)

		pending_invoice = make_sales_invoice(so.name)
		self.assertEqual(pending_invoice.get("items")[0].qty, 1)
		pending_invoice.insert()
		pending_invoice.submit()

		so.load_from_db()
		self.assertEqual(so.get("items")[0].billed_amt, 500)

	def test_order_neutral_credit_note_stays_out_of_later_billing(self):
		from erpnext.accounts.doctype.sales_invoice.mapper import make_sales_return

		so = make_sales_order(qty=10, rate=100)
		si = make_sales_invoice(so.name)
		si.items[0].qty = 6
		si.insert()
		si.submit()

		credit_note = make_sales_return(si.name)
		credit_note.items[0].qty = -2
		credit_note.update_billed_amount_in_sales_order = 0
		credit_note.submit()

		si = make_sales_invoice(so.name)
		si.items[0].qty = 4
		si.insert()
		si.submit()

		so.reload()
		self.assertEqual(so.items[0].billed_amt, 1000)
		self.assertEqual(so.per_billed, 100)

	def test_make_sales_invoice_after_update_stock_credit_note(self):
		from erpnext.accounts.doctype.sales_invoice.mapper import make_sales_return

		so = make_sales_order(qty=5, rate=100)
		si = make_sales_invoice(so.name)
		si.update_stock = 1
		si.insert()
		si.submit()

		credit_note = make_sales_return(si.name)
		credit_note.update_billed_amount_in_sales_order = 1
		credit_note.get("items")[0].qty = -2
		credit_note.insert()
		credit_note.submit()

		self.assertTrue(has_potentially_billable_items(so.name))
		pending_invoice = make_sales_invoice(so.name)
		self.assertEqual(pending_invoice.get("items")[0].qty, 2)

		pending_invoice.update_stock = 1
		pending_invoice.insert()
		pending_invoice.submit()

		self.assertFalse(has_potentially_billable_items(so.name))
		self.assertEqual(len(make_sales_invoice(so.name).get("items")), 0)

	def test_returned_qty_after_return_delivery_note_and_update_stock_credit_note(self):
		from erpnext.accounts.doctype.sales_invoice.mapper import make_sales_return as make_credit_note
		from erpnext.stock.doctype.delivery_note.mapper import make_sales_return

		for credit_note_first in (False, True):
			with self.subTest(credit_note_first=credit_note_first):
				so = make_sales_order(qty=5, rate=100)
				dn = create_dn_against_so(so.name, 2)
				si = make_sales_invoice(so.name)
				si.update_stock = 1
				si.get("items")[0].qty = 3
				si.insert()
				si.submit()

				dn_return = frappe.get_doc(make_sales_return(dn.name).as_dict())
				credit_note = make_credit_note(si.name)
				credit_note.update_billed_amount_in_sales_order = 1
				credit_note.get("items")[0].qty = -1

				for return_doc in [credit_note, dn_return] if credit_note_first else [dn_return, credit_note]:
					return_doc.insert()
					return_doc.submit()

				so.load_from_db()
				self.assertEqual(so.get("items")[0].returned_qty, 3)
				self.assertEqual(make_sales_invoice(so.name).get("items")[0].qty, 1)

	def test_delivery_progress_after_returns_in_stock_uom(self):
		from erpnext.accounts.doctype.sales_invoice.mapper import make_sales_return as make_credit_note
		from erpnext.stock.doctype.delivery_note.mapper import make_sales_return

		item = make_item(uoms=[{"uom": "Box", "conversion_factor": 12}])
		make_stock_entry(item_code=item.name, target="_Test Warehouse - _TC", qty=24, rate=10)
		so = make_sales_order(item_code=item.name, qty=2, uom="Box", rate=120)

		dn = make_delivery_note(so.name)
		dn.items[0].qty = 1
		dn.submit()
		dn_return = make_sales_return(dn.name)
		dn_return.items[0].update(
			{"uom": item.stock_uom, "conversion_factor": 1, "qty": -2, "rate": dn_return.items[0].rate / 12}
		)
		dn_return.submit()

		si = make_sales_invoice(so.name)
		si.update_stock = 1
		si.items[0].qty = 1
		si.submit()
		credit_note = make_credit_note(si.name)
		credit_note.items[0].update(
			{"uom": item.stock_uom, "conversion_factor": 1, "qty": -4, "rate": credit_note.items[0].rate / 12}
		)
		credit_note.submit()

		so.reload()
		self.assertEqual(so.items[0].delivered_qty, 1.5)
		self.assertEqual(so.items[0].returned_qty, 0.5)

	def test_make_sales_invoice_after_credit_note_in_stock_uom(self):
		from erpnext.accounts.doctype.sales_invoice.mapper import make_sales_return

		item = make_item(uoms=[{"uom": "Box", "conversion_factor": 12}])
		make_stock_entry(item_code=item.name, target="_Test Warehouse - _TC", qty=24, rate=10)
		so = make_sales_order(item_code=item.name, qty=2, uom="Box", rate=120)

		si = make_sales_invoice(so.name)
		si.update_stock = 1
		si.submit()
		credit_note = make_sales_return(si.name)
		credit_note.update_billed_amount_in_sales_order = 1
		credit_note.items[0].update({"uom": item.stock_uom, "conversion_factor": 1, "qty": -12, "rate": 10})
		credit_note.submit()

		self.assertTrue(has_potentially_billable_items(so.name))
		self.assertEqual(make_sales_invoice(so.name).items[0].qty, 1)

	def test_make_sales_invoice_after_partial_billing_multiple_items(self):
		so = make_sales_order(
			item_list=[
				{
					"item_code": "_Test Item",
					"warehouse": "_Test Warehouse - _TC",
					"qty": 10,
					"rate": 100,
				},
				{
					"item_code": "_Test FG Item",
					"warehouse": "_Test Warehouse - _TC",
					"qty": 10,
					"rate": 100,
				},
			]
		)

		si = make_sales_invoice(so.name)
		si.get("items")[0].qty = 4
		si.get("items")[1].qty = 6
		si.insert()
		si.submit()

		pending_invoice = make_sales_invoice(so.name)
		self.assertEqual(
			{item.so_detail: item.qty for item in pending_invoice.get("items")},
			{so.get("items")[0].name: 6, so.get("items")[1].name: 4},
		)

	def test_so_billed_amount_against_return_entry(self):
		from erpnext.accounts.doctype.sales_invoice.mapper import make_sales_return

		so = make_sales_order(do_not_submit=True)
		so.submit()

		si = make_sales_invoice(so.name)
		si.insert()
		si.submit()

		si1 = make_sales_return(si.name)
		si1.update_billed_amount_in_sales_order = 1
		si1.submit()
		so.load_from_db()
		self.assertEqual(so.per_billed, 0)

	@ERPNextTestSuite.change_settings(
		"Accounts Settings", {"automatically_fetch_payment_terms": 1}
	)  # Enable auto fetch
	def test_make_sales_invoice_with_terms(self):
		so = make_sales_order(do_not_submit=True)

		self.assertRaises(frappe.ValidationError, make_sales_invoice, so.name)

		so.update({"payment_terms_template": "_Test Payment Term Template"})

		so.save()
		so.submit()
		si = make_sales_invoice(so.name)

		self.assertEqual(len(si.get("items")), len(so.get("items")))
		self.assertEqual(len(si.get("items")), 1)

		si.insert()
		si.set("taxes", [])
		si.save()

		self.assertEqual(si.payment_schedule[0].payment_amount, 500.0)
		self.assertEqual(si.payment_schedule[0].due_date, so.transaction_date)
		self.assertEqual(si.payment_schedule[1].payment_amount, 500.0)
		self.assertEqual(si.payment_schedule[1].due_date, add_days(so.transaction_date, 30))

		si.submit()

		si1 = make_sales_invoice(so.name)
		self.assertEqual(len(si1.get("items")), 0)

	@ERPNextTestSuite.change_settings(
		"Accounts Settings", {"automatically_fetch_payment_terms": 1}
	)  # Enable auto fetch
	def test_auto_fetch_terms_enable(self):
		so = make_sales_order(do_not_submit=True)

		so.payment_terms_template = "_Test Payment Term Template"
		so.save()
		so.submit()

		si = make_sales_invoice(so.name)
		# Check if payment terms are copied from sales order to sales invoice
		self.assertTrue(si.payment_terms_template)
		si.insert()
		si.submit()

	@ERPNextTestSuite.change_settings(
		"Accounts Settings", {"automatically_fetch_payment_terms": 0}
	)  # Disable auto fetch
	def test_auto_fetch_terms_disable(self):
		so = make_sales_order(do_not_submit=True)

		so.payment_terms_template = "_Test Payment Term Template"
		so.save()
		so.submit()

		si = make_sales_invoice(so.name)
		# Check if payment terms are not copied from sales order to sales invoice
		self.assertFalse(si.payment_terms_template)
		si.insert()
		si.submit()

	def test_update_qty(self):
		so = make_sales_order()

		create_dn_against_so(so.name, 6)

		so.load_from_db()
		self.assertEqual(so.get("items")[0].delivered_qty, 6)

		# Check delivered_qty after make_sales_invoice without update_stock checked
		si1 = make_sales_invoice(so.name)
		si1.get("items")[0].qty = 6
		si1.insert()
		si1.submit()

		so.load_from_db()
		self.assertEqual(so.get("items")[0].delivered_qty, 6)

		# Check delivered_qty after make_sales_invoice with update_stock checked
		si2 = make_sales_invoice(so.name)
		si2.set("update_stock", 1)
		si2.get("items")[0].qty = 3
		si2.insert()
		si2.submit()

		so.load_from_db()
		self.assertEqual(so.get("items")[0].delivered_qty, 9)

	def test_return_against_sales_order(self):
		so = make_sales_order()

		dn = create_dn_against_so(so.name, 6)

		so.load_from_db()
		self.assertEqual(so.get("items")[0].delivered_qty, 6)

		# Check delivered_qty after make_sales_invoice with update_stock checked
		si2 = make_sales_invoice(so.name)
		si2.set("update_stock", 1)
		si2.get("items")[0].qty = 3
		si2.insert()
		si2.submit()

		so.load_from_db()

		self.assertEqual(so.get("items")[0].delivered_qty, 9)

		# Make return deliver note, sales invoice and check quantity
		from erpnext.accounts.doctype.sales_invoice.test_sales_invoice import create_sales_invoice
		from erpnext.stock.doctype.delivery_note.test_delivery_note import create_delivery_note

		dn1 = create_delivery_note(is_return=1, return_against=dn.name, qty=-3, do_not_submit=True)
		dn1.items[0].against_sales_order = so.name
		dn1.items[0].so_detail = so.items[0].name
		dn1.submit()

		si1 = create_sales_invoice(
			is_return=1, return_against=si2.name, qty=-1, update_stock=1, do_not_submit=True
		)
		si1.items[0].sales_order = so.name
		si1.items[0].so_detail = so.items[0].name
		si1.submit()

		so.load_from_db()
		self.assertEqual(so.get("items")[0].delivered_qty, 5)

	def test_reserved_qty_for_partial_delivery(self):
		make_stock_entry(target="_Test Warehouse - _TC", qty=10, rate=100)
		existing_reserved_qty = get_reserved_qty()

		so = make_sales_order()
		self.assertEqual(get_reserved_qty(), existing_reserved_qty + 10)

		dn = create_dn_against_so(so.name)
		self.assertEqual(get_reserved_qty(), existing_reserved_qty + 5)

		# close so
		so.load_from_db()
		so.update_status("Closed")
		self.assertEqual(get_reserved_qty(), existing_reserved_qty)

		# unclose so
		so.load_from_db()
		so.update_status("Draft")
		self.assertEqual(get_reserved_qty(), existing_reserved_qty + 5)

		dn.cancel()
		self.assertEqual(get_reserved_qty(), existing_reserved_qty + 10)

		# cancel
		so.load_from_db()
		so.cancel()
		self.assertEqual(get_reserved_qty(), existing_reserved_qty)

	def test_reserved_qty_for_over_delivery(self):
		make_stock_entry(target="_Test Warehouse - _TC", qty=10, rate=100)
		# set over-delivery allowance
		frappe.db.set_value("Item", "_Test Item", "over_delivery_receipt_allowance", 50)

		existing_reserved_qty = get_reserved_qty()

		so = make_sales_order()
		self.assertEqual(get_reserved_qty(), existing_reserved_qty + 10)

		dn = create_dn_against_so(so.name, 15)
		self.assertEqual(get_reserved_qty(), existing_reserved_qty)

		dn.cancel()
		self.assertEqual(get_reserved_qty(), existing_reserved_qty + 10)

	def test_reserved_qty_for_over_delivery_via_sales_invoice(self):
		make_stock_entry(target="_Test Warehouse - _TC", qty=10, rate=100)

		# set over-delivery allowance
		frappe.db.set_value("Item", "_Test Item", "over_delivery_receipt_allowance", 50)
		frappe.db.set_value("Item", "_Test Item", "over_billing_allowance", 20)

		existing_reserved_qty = get_reserved_qty()

		so = make_sales_order()
		self.assertEqual(get_reserved_qty(), existing_reserved_qty + 10)

		si = make_sales_invoice(so.name)
		si.update_stock = 1
		si.get("items")[0].qty = 12
		si.insert()
		si.submit()

		self.assertEqual(get_reserved_qty(), existing_reserved_qty)

		so.load_from_db()
		self.assertEqual(so.get("items")[0].delivered_qty, 12)
		self.assertEqual(so.per_delivered, 100)

		si.cancel()
		self.assertEqual(get_reserved_qty(), existing_reserved_qty + 10)

		so.load_from_db()
		self.assertEqual(so.get("items")[0].delivered_qty, 0)
		self.assertEqual(so.per_delivered, 0)

	def test_reserved_qty_for_partial_delivery_with_packing_list(self):
		make_stock_entry(target="_Test Warehouse - _TC", qty=10, rate=100)
		make_stock_entry(item="_Test Item Home Desktop 100", target="_Test Warehouse - _TC", qty=10, rate=100)

		existing_reserved_qty_item1 = get_reserved_qty("_Test Item")
		existing_reserved_qty_item2 = get_reserved_qty("_Test Item Home Desktop 100")

		so = make_sales_order(item_code="_Test Product Bundle Item")

		self.assertEqual(get_reserved_qty("_Test Item"), existing_reserved_qty_item1 + 50)
		self.assertEqual(get_reserved_qty("_Test Item Home Desktop 100"), existing_reserved_qty_item2 + 20)

		dn = create_dn_against_so(so.name)

		self.assertEqual(get_reserved_qty("_Test Item"), existing_reserved_qty_item1 + 25)
		self.assertEqual(get_reserved_qty("_Test Item Home Desktop 100"), existing_reserved_qty_item2 + 10)

		# close so
		so.load_from_db()
		so.update_status("Closed")

		self.assertEqual(get_reserved_qty("_Test Item"), existing_reserved_qty_item1)
		self.assertEqual(get_reserved_qty("_Test Item Home Desktop 100"), existing_reserved_qty_item2)

		# unclose so
		so.load_from_db()
		so.update_status("Draft")

		self.assertEqual(get_reserved_qty("_Test Item"), existing_reserved_qty_item1 + 25)
		self.assertEqual(get_reserved_qty("_Test Item Home Desktop 100"), existing_reserved_qty_item2 + 10)

		dn.cancel()
		self.assertEqual(get_reserved_qty("_Test Item"), existing_reserved_qty_item1 + 50)
		self.assertEqual(get_reserved_qty("_Test Item Home Desktop 100"), existing_reserved_qty_item2 + 20)

		so.load_from_db()
		so.cancel()
		self.assertEqual(get_reserved_qty("_Test Item"), existing_reserved_qty_item1)
		self.assertEqual(get_reserved_qty("_Test Item Home Desktop 100"), existing_reserved_qty_item2)

	def test_sales_order_on_hold(self):
		so = make_sales_order(item_code="_Test Product Bundle Item")
		so.db_set("status", "On Hold")
		si = make_sales_invoice(so.name)
		self.assertRaises(frappe.ValidationError, create_dn_against_so, so.name)
		self.assertRaises(frappe.ValidationError, si.submit)

	def test_reserved_qty_for_over_delivery_with_packing_list(self):
		make_stock_entry(target="_Test Warehouse - _TC", qty=10, rate=100)
		make_stock_entry(item="_Test Item Home Desktop 100", target="_Test Warehouse - _TC", qty=10, rate=100)

		# set over-delivery allowance
		frappe.db.set_value("Item", "_Test Product Bundle Item", "over_delivery_receipt_allowance", 50)

		existing_reserved_qty_item1 = get_reserved_qty("_Test Item")
		existing_reserved_qty_item2 = get_reserved_qty("_Test Item Home Desktop 100")

		so = make_sales_order(item_code="_Test Product Bundle Item")

		self.assertEqual(get_reserved_qty("_Test Item"), existing_reserved_qty_item1 + 50)
		self.assertEqual(get_reserved_qty("_Test Item Home Desktop 100"), existing_reserved_qty_item2 + 20)

		dn = create_dn_against_so(so.name, 15)

		self.assertEqual(get_reserved_qty("_Test Item"), existing_reserved_qty_item1)
		self.assertEqual(get_reserved_qty("_Test Item Home Desktop 100"), existing_reserved_qty_item2)

		dn.cancel()
		self.assertEqual(get_reserved_qty("_Test Item"), existing_reserved_qty_item1 + 50)
		self.assertEqual(get_reserved_qty("_Test Item Home Desktop 100"), existing_reserved_qty_item2 + 20)

	def test_update_child_adding_new_item(self):
		so = make_sales_order(item_code="_Test Item", qty=4)
		create_dn_against_so(so.name, 4)
		make_sales_invoice(so.name)

		prev_total = so.get("base_total")
		prev_total_in_words = so.get("base_in_words")

		# get reserved qty before update items
		reserved_qty_for_second_item = get_reserved_qty("_Test Item 2")

		first_item_of_so = so.get("items")[0]
		trans_item = json.dumps(
			[
				{
					"item_code": first_item_of_so.item_code,
					"rate": first_item_of_so.rate,
					"qty": first_item_of_so.qty,
					"docname": first_item_of_so.name,
				},
				{"item_code": "_Test Item 2", "rate": 200, "qty": 7},
			]
		)
		update_child_qty_rate("Sales Order", trans_item, so.name)

		so.reload()
		self.assertEqual(so.get("items")[-1].item_code, "_Test Item 2")
		self.assertEqual(so.get("items")[-1].rate, 200)
		self.assertEqual(so.get("items")[-1].qty, 7)
		self.assertEqual(so.get("items")[-1].amount, 1400)

		# reserved qty should increase after adding row
		self.assertEqual(get_reserved_qty("_Test Item 2"), reserved_qty_for_second_item + 7)

		self.assertEqual(so.status, "To Deliver and Bill")

		updated_total = so.get("base_total")
		updated_total_in_words = so.get("base_in_words")

		self.assertEqual(updated_total, prev_total + 1400)
		self.assertNotEqual(updated_total_in_words, prev_total_in_words)

	def test_update_child_refuses_a_new_item_that_is_not_sold(self):
		so = make_sales_order(item_code="_Test Item", qty=1)
		not_sold = make_item(properties={"is_sales_item": 0}).name
		trans_item = json.dumps(
			[
				{"docname": so.items[0].name, "item_code": "_Test Item", "qty": 1, "rate": so.items[0].rate},
				{"item_code": not_sold, "qty": 1, "rate": 10},
			]
		)

		self.assertRaisesRegex(
			frappe.ValidationError,
			"not marked as sales item",
			update_child_qty_rate,
			"Sales Order",
			trans_item,
			so.name,
		)

	def test_update_child_prices_a_new_item_sent_without_a_rate(self):
		so = make_sales_order(item_code="_Test Item", qty=1, rate=100)
		new_item = make_item(properties={"is_stock_item": 1}).name
		frappe.get_doc(
			{
				"doctype": "Item Price",
				"item_code": new_item,
				"price_list": so.selling_price_list,
				"price_list_rate": 250,
			}
		).insert()
		trans_item = json.dumps(
			[
				{"docname": so.items[0].name, "item_code": "_Test Item", "qty": 1, "rate": 100},
				{"item_code": new_item, "qty": 2},
			]
		)

		update_child_qty_rate("Sales Order", trans_item, so.name)

		so.reload()
		self.assertEqual((so.items[1].price_list_rate, so.items[1].rate), (250, 250))

	def test_update_child_adding_new_item_with_warehouse(self):
		so = make_sales_order(item_code="_Test Item", qty=4)

		first_item_of_so = so.get("items")[0]
		self.assertNotEqual(first_item_of_so.warehouse, "_Test Warehouse 2 - _TC")

		def get_trans_item(warehouse):
			return json.dumps(
				[
					{
						"item_code": first_item_of_so.item_code,
						"rate": first_item_of_so.rate,
						"qty": first_item_of_so.qty,
						"docname": first_item_of_so.name,
						"warehouse": warehouse,
					},
					{"item_code": "_Test Item 2", "rate": 200, "qty": 7, "warehouse": warehouse},
				]
			)

		self.assertRaises(
			InvalidWarehouseCompany,
			update_child_qty_rate,
			"Sales Order",
			get_trans_item("_Test Warehouse 2 - _TC1"),
			so.name,
		)

		if not frappe.db.exists("Warehouse", "_Test Disabled Warehouse - _TC"):
			frappe.get_doc(
				{
					"doctype": "Warehouse",
					"warehouse_name": "_Test Disabled Warehouse",
					"company": "_Test Company",
					"disabled": 1,
				}
			).insert()

		self.assertRaisesRegex(
			frappe.ValidationError,
			"Disabled Warehouse",
			update_child_qty_rate,
			"Sales Order",
			get_trans_item("_Test Disabled Warehouse - _TC"),
			so.name,
		)

		update_child_qty_rate("Sales Order", get_trans_item("_Test Warehouse 2 - _TC"), so.name)

		so.reload()
		# the new row picks up the warehouse selected in the dialog
		self.assertEqual(so.get("items")[-1].item_code, "_Test Item 2")
		self.assertEqual(so.get("items")[-1].warehouse, "_Test Warehouse 2 - _TC")
		# existing rows keep theirs, so their reserved qty stays in the same bin
		self.assertEqual(so.get("items")[0].warehouse, first_item_of_so.warehouse)

	def test_update_child_adding_new_item_without_any_default_warehouse(self):
		item_code = make_item("_Test Item Without Default Warehouse", {"is_stock_item": 1}).name
		so = make_sales_order(item_code="_Test Item", qty=4)
		existing_item = so.get("items")[0]

		# a company gets a default warehouse when its warehouses are created
		frappe.db.set_value("Company", so.company, "default_warehouse", None)

		def get_trans_items(warehouse=None):
			new_row = {"item_code": item_code, "rate": 200, "qty": 7}
			if warehouse:
				new_row["warehouse"] = warehouse

			return json.dumps(
				[
					{
						"item_code": existing_item.item_code,
						"rate": existing_item.rate,
						"qty": existing_item.qty,
						"docname": existing_item.name,
					},
					new_row,
				]
			)

		# no default in the Item Master, Item Group, Brand or Company
		self.assertRaisesRegex(
			frappe.ValidationError,
			"Cannot find a default warehouse",
			update_child_qty_rate,
			"Sales Order",
			get_trans_items(),
			so.name,
		)

		update_child_qty_rate("Sales Order", get_trans_items("_Test Warehouse - _TC"), so.name)

		so.reload()
		self.assertEqual(len(so.get("items")), 2)
		self.assertEqual(so.get("items")[0].warehouse, existing_item.warehouse)
		self.assertEqual(so.get("items")[-1].item_code, item_code)
		self.assertEqual(so.get("items")[-1].warehouse, "_Test Warehouse - _TC")

	def test_update_child_blocks_item_change_on_existing_row(self):
		so = make_sales_order(item_code="_Test Item", qty=4)
		trans_item = json.dumps(
			[{"item_code": "_Test Item 2", "rate": 100, "qty": 4, "docname": so.items[0].name}]
		)

		self.assertRaises(frappe.ValidationError, update_child_qty_rate, "Sales Order", trans_item, so.name)
		self.assertEqual(frappe.db.get_value("Sales Order Item", so.items[0].name, "item_code"), "_Test Item")

	def test_update_child_removing_item(self):
		so = make_sales_order(**{"item_list": [{"item_code": "_Test Item", "qty": 5, "rate": 1000}]})
		create_dn_against_so(so.name, 2)
		make_sales_invoice(so.name)

		# get reserved qty before update items
		reserved_qty_for_second_item = get_reserved_qty("_Test Item 2")

		# add an item so as to try removing items
		trans_item = json.dumps(
			[
				{"item_code": "_Test Item", "qty": 5, "rate": 1000, "docname": so.get("items")[0].name},
				{"item_code": "_Test Item 2", "qty": 2, "rate": 500},
			]
		)
		update_child_qty_rate("Sales Order", trans_item, so.name)
		so.reload()
		self.assertEqual(len(so.get("items")), 2)

		# reserved qty should increase after adding row
		self.assertEqual(get_reserved_qty("_Test Item 2"), reserved_qty_for_second_item + 2)

		# check if delivered items can be removed
		trans_item = json.dumps(
			[{"item_code": "_Test Item 2", "qty": 2, "rate": 500, "docname": so.get("items")[1].name}]
		)
		self.assertRaises(frappe.ValidationError, update_child_qty_rate, "Sales Order", trans_item, so.name)

		# remove last added item
		trans_item = json.dumps(
			[{"item_code": "_Test Item", "qty": 5, "rate": 1000, "docname": so.get("items")[0].name}]
		)
		update_child_qty_rate("Sales Order", trans_item, so.name)

		so.reload()
		self.assertEqual(len(so.get("items")), 1)

		# reserved qty should decrease (back to initial) after deleting row
		self.assertEqual(get_reserved_qty("_Test Item 2"), reserved_qty_for_second_item)

		self.assertEqual(so.status, "To Deliver and Bill")

	def test_update_child(self):
		so = make_sales_order(item_code="_Test Item", qty=4)
		create_dn_against_so(so.name, 4)
		make_sales_invoice(so.name)

		existing_reserved_qty = get_reserved_qty()

		trans_item = json.dumps(
			[{"item_code": "_Test Item", "rate": 200, "qty": 7, "docname": so.items[0].name}]
		)
		update_child_qty_rate("Sales Order", trans_item, so.name)

		so.reload()
		self.assertEqual(so.get("items")[0].rate, 200)
		self.assertEqual(so.get("items")[0].qty, 7)
		self.assertEqual(so.get("items")[0].amount, 1400)
		self.assertEqual(so.status, "To Deliver and Bill")

		self.assertEqual(get_reserved_qty(), existing_reserved_qty + 3)

		trans_item = json.dumps(
			[{"item_code": "_Test Item", "rate": 200, "qty": 2, "docname": so.items[0].name}]
		)
		self.assertRaises(frappe.ValidationError, update_child_qty_rate, "Sales Order", trans_item, so.name)

		other_so = make_sales_order(item_code="_Test Item", qty=4)
		trans_item = json.dumps(
			[
				{"item_code": "_Test Item", "rate": 200, "qty": 7, "docname": so.items[0].name},
				{"item_code": "_Test Item", "rate": 3, "qty": 9, "docname": other_so.items[0].name},
			]
		)
		self.assertRaises(frappe.ValidationError, update_child_qty_rate, "Sales Order", trans_item, so.name)
		self.assertEqual(frappe.db.get_value("Sales Order Item", other_so.items[0].name, "qty"), 4)

	def test_update_child_qty_with_conversion_factor_after_delivery(self):
		item = make_item(uoms=[{"uom": "Box", "conversion_factor": 5}])
		sales_order = make_sales_order(item_code=item.item_code, qty=6, uom="Box")
		create_dn_against_so(sales_order.name, 2)

		row = sales_order.items[0]
		trans_items = json.dumps(
			[
				{
					"item_code": row.item_code,
					"rate": row.rate,
					"qty": 4,
					"uom": row.uom,
					"conversion_factor": 2,
					"docname": row.name,
				}
			]
		)

		self.assertRaisesRegex(
			frappe.ValidationError,
			"Cannot set quantity less than delivered quantity",
			update_child_qty_rate,
			"Sales Order",
			trans_items,
			sales_order.name,
		)

	def test_unconfigured_uom_rejected_when_uoms_are_restricted(self):
		item = make_item(
			uoms=[{"uom": "Box", "conversion_factor": 12}, {"uom": "Kg", "conversion_factor": 1}]
		)
		# Simulate a legacy conversion factor that Item validation no longer permits.
		item.uoms[1].db_set("conversion_factor", 0)

		with self.change_settings("Stock Settings", {"allow_uom_with_conversion_rate_defined_in_item": 1}):
			for uom in ("Pair", "Kg"):
				self.assertRaises(
					frappe.ValidationError, make_sales_order, item_code=item.name, uom=uom, do_not_submit=True
				)
			make_sales_order(item_code=item.name, uom="Box", do_not_submit=True)

	def test_update_items_rejects_unconfigured_uom(self):
		item = make_item()
		so = make_sales_order(item_code=item.name, qty=2)
		trans_items = json.dumps(
			[
				{
					"docname": so.items[0].name,
					"item_code": item.name,
					"qty": 2,
					"rate": 100,
					"uom": "Box",
					"stock_uom": "Box",
				}
			]
		)

		with self.change_settings("Stock Settings", {"allow_uom_with_conversion_rate_defined_in_item": 1}):
			self.assertRaises(
				frappe.ValidationError, update_child_qty_rate, "Sales Order", trans_items, so.name
			)

	def test_update_items_allows_existing_unconfigured_uom(self):
		legacy_item = make_item(uoms=[{"uom": "Box", "conversion_factor": 2}])
		item = make_item()
		so = make_sales_order(
			item_list=[
				{
					"item_code": legacy_item.name,
					"qty": 2,
					"rate": 100,
					"uom": "Box",
					"warehouse": "_Test Warehouse - _TC",
				},
				{"item_code": item.name, "qty": 2, "rate": 100, "warehouse": "_Test Warehouse - _TC"},
			]
		)
		legacy_item.reload()
		legacy_item.uoms = [row for row in legacy_item.uoms if row.uom != "Box"]
		legacy_item.save()
		trans_items = json.dumps(
			[
				{"docname": row.name, "item_code": row.item_code, "qty": qty, "rate": 100, "uom": row.uom}
				for row, qty in zip(so.items, (2, 5), strict=True)
			]
		)

		with self.change_settings("Stock Settings", {"allow_uom_with_conversion_rate_defined_in_item": 1}):
			update_child_qty_rate("Sales Order", trans_items, so.name)

		so.reload()
		self.assertEqual(so.items[0].uom, "Box")
		self.assertEqual(so.items[0].conversion_factor, 2)
		self.assertEqual(so.items[1].qty, 5)

	def test_update_child_preserves_conversion_factor_precision(self):
		from erpnext.accounts.services.child_item_update import update_child_item_uom_and_weight

		item = make_item(properties={"stock_uom": "Kg"}, uoms=[{"uom": "Box", "conversion_factor": 2}])
		sales_order = make_sales_order(item_code=item.item_code, qty=6, uom="Box")
		conversion_factor = 1.123456789123
		row = sales_order.items[0]

		update_child_item_uom_and_weight(row, {"conversion_factor": conversion_factor})

		self.assertEqual(row.conversion_factor, conversion_factor)

	def test_update_child_respects_max_discount(self):
		item_code = make_item("_Test Item Max Discount Update", {"is_stock_item": 1, "max_discount": 10}).name
		so = make_sales_order(item_code=item_code, qty=3, rate=100, do_not_save=True)
		so.items[0].price_list_rate = 100
		so.insert()
		so.submit()

		trans_item = json.dumps([{"item_code": item_code, "rate": 50, "qty": 3, "docname": so.items[0].name}])
		self.assertRaisesRegex(
			frappe.ValidationError,
			"Maximum discount",
			update_child_qty_rate,
			"Sales Order",
			trans_item,
			so.name,
		)

	@ERPNextTestSuite.change_settings(
		"Selling Settings", {"maintain_same_sales_rate": 1, "maintain_same_rate_action": "Stop"}
	)
	def test_update_child_keeps_rate_same_as_quotation(self):
		from erpnext.selling.doctype.quotation.mapper import (
			make_sales_order as make_sales_order_from_quotation,
		)
		from erpnext.selling.doctype.quotation.test_quotation import make_quotation

		quotation = make_quotation(qty=3, rate=100)
		so = make_sales_order_from_quotation(quotation.name)
		so.delivery_date = add_days(nowdate(), 5)
		so.items[0].delivery_date = so.delivery_date
		so.submit()

		trans_item = json.dumps(
			[{"item_code": "_Test Item", "rate": 120, "qty": 3, "docname": so.items[0].name}]
		)
		self.assertRaisesRegex(
			frappe.ValidationError,
			"Rate must be same as Quotation",
			update_child_qty_rate,
			"Sales Order",
			trans_item,
			so.name,
		)

	def test_update_child_with_precision(self):
		from frappe.custom.doctype.property_setter.property_setter import make_property_setter
		from frappe.model.meta import get_field_precision

		precision = get_field_precision(frappe.get_meta("Sales Order Item").get_field("rate"))

		make_property_setter("Sales Order Item", "rate", "precision", 7, "Currency")
		so = make_sales_order(item_code="_Test Item", qty=4, rate=200.34664)

		trans_item = json.dumps(
			[{"item_code": "_Test Item", "rate": 200.34669, "qty": 4, "docname": so.items[0].name}]
		)
		update_child_qty_rate("Sales Order", trans_item, so.name)

		so.reload()
		self.assertEqual(so.items[0].rate, 200.34669)
		make_property_setter("Sales Order Item", "rate", "precision", precision, "Currency")

	def test_sales_invoice_does_not_show_an_address_the_user_cannot_read(self):
		from erpnext.crm.doctype.prospect.test_prospect import make_address
		from erpnext.selling.doctype.customer.test_customer import make_customer

		allowed, restricted = (make_address(address_title=title).name for title in ("Allowed", "Restricted"))
		test_user = create_user("test_so_address_perms@example.com", "Sales User", "Accounts User")
		frappe.permissions.add_user_permission("Address", allowed, test_user.name, applicable_for="Address")
		so = make_sales_order(customer=make_customer(frappe.generate_hash(length=10)))

		with self.set_user(test_user.name):
			self.assertTrue(make_sales_invoice(so.name).items)
			self.assertRaises(
				frappe.PermissionError,
				make_sales_invoice,
				so.name,
				target_doc={"doctype": "Sales Invoice", "shipping_address_name": restricted},
			)

	def test_update_child_perm(self):
		so = make_sales_order(item_code="_Test Item", qty=4)

		test_user = create_user("test_so_child_perms@example.com", "Accounts User")
		with self.set_user(test_user.name):
			# update qty
			trans_item = json.dumps(
				[{"item_code": "_Test Item", "rate": 200, "qty": 7, "docname": so.items[0].name}]
			)
			self.assertRaises(
				frappe.ValidationError, update_child_qty_rate, "Sales Order", trans_item, so.name
			)

			# add new item
			trans_item = json.dumps([{"item_code": "_Test Item", "rate": 100, "qty": 2}])
			self.assertRaises(
				frappe.ValidationError, update_child_qty_rate, "Sales Order", trans_item, so.name
			)

	def test_make_sales_invoice_checks_item_permission_of_target_rows(self):
		so = make_sales_order(item_code="_Test Item", qty=1)
		user = create_user("test_so_target_item_perm@example.com", "Sales User", "Accounts User").name
		frappe.permissions.add_user_permission("Item", "_Test Item", user, applicable_for="Item")
		target = {"doctype": "Sales Invoice", "items": [{"item_code": "_Test Item 2", "qty": 1}]}

		with self.set_user(user):
			self.assertRaises(frappe.PermissionError, make_sales_invoice, so.name, target_doc=target)

	def test_update_child_cannot_remove_item_linked_by_draft_purchase_order(self):
		so = make_sales_order(
			item_list=[
				{"item_code": "_Test Item", "qty": 5, "rate": 1000},
				{"item_code": "_Test Item 2", "qty": 2, "rate": 500},
			]
		)
		make_purchase_order(
			so.name,
			selected_items=[
				{"name": so.items[0].name, "item_code": "_Test Item", "supplier": "_Test Supplier"}
			],
		)

		kept_row = so.items[1]
		trans_item = json.dumps(
			[{"item_code": kept_row.item_code, "qty": 2, "rate": 500, "docname": kept_row.name}]
		)
		self.assertRaisesRegex(
			frappe.ValidationError,
			"already ordered on Purchase Order",
			update_child_qty_rate,
			"Sales Order",
			trans_item,
			so.name,
		)

	def test_update_child_cannot_remove_bundle_row_ordered_on_purchase_order(self):
		make_item("_Test Ordered Bundle", {"is_stock_item": 0})
		make_item("_Test Ordered Bundle Component", {"is_stock_item": 1})
		make_product_bundle("_Test Ordered Bundle", ["_Test Ordered Bundle Component"])
		bundle_row = {
			"item_code": "_Test Ordered Bundle",
			"warehouse": "",
			"qty": 2,
			"rate": 400,
			"delivered_by_supplier": 1,
			"supplier": "_Test Supplier",
		}
		so = make_sales_order(item_list=[bundle_row, {"item_code": "_Test Item", "qty": 1, "rate": 100}])
		purchase_order = make_purchase_order(
			so.name, selected_items=[{**bundle_row, "name": so.items[0].name}]
		)[0]
		purchase_order.set_warehouse = "_Test Warehouse - _TC"
		purchase_order.submit()

		kept_row = so.items[1]
		trans_item = json.dumps(
			[{"item_code": kept_row.item_code, "qty": 1, "rate": 100, "docname": kept_row.name}]
		)
		self.assertRaisesRegex(
			frappe.ValidationError,
			"already ordered on Purchase Order",
			update_child_qty_rate,
			"Sales Order",
			trans_item,
			so.name,
		)

	def test_update_child_removing_item_without_cancel_and_delete_perms(self):
		for workflow_name in frappe.get_all(
			"Workflow", filters={"document_type": "Sales Order", "is_active": 1}, pluck="name"
		):
			workflow = frappe.get_doc("Workflow", workflow_name)
			workflow.is_active = 0
			workflow.save()

		role = "_Test Sales Order Item Editor"
		if not frappe.db.exists("Role", role):
			frappe.get_doc({"doctype": "Role", "role_name": role, "desk_access": 1}).insert()

		frappe.permissions.add_permission("Sales Order", role, 0)
		for right, value in {
			"read": 1,
			"write": 1,
			"create": 1,
			"submit": 1,
			"cancel": 0,
			"delete": 0,
		}.items():
			frappe.permissions.update_permission_property("Sales Order", role, 0, right, value)
		frappe.clear_cache()

		so = make_sales_order(**{"item_list": [{"item_code": "_Test Item", "qty": 5, "rate": 1000}]})
		trans_item = json.dumps(
			[
				{"item_code": "_Test Item", "qty": 5, "rate": 1000, "docname": so.items[0].name},
				{"item_code": "_Test Item 2", "qty": 2, "rate": 500},
			]
		)
		update_child_qty_rate("Sales Order", trans_item, so.name)
		so.reload()
		self.assertEqual(len(so.items), 2)

		test_user = create_user("test_so_item_editor@example.com", role, "Accounts User", "Stock User")
		trans_item = json.dumps(
			[{"item_code": "_Test Item", "qty": 5, "rate": 1000, "docname": so.items[0].name}]
		)
		with self.set_user(test_user.name):
			update_child_qty_rate("Sales Order", trans_item, so.name)

		so.reload()
		self.assertEqual(len(so.items), 1)

	def test_update_child_qty_rate_with_workflow(self):
		from frappe.model.workflow import apply_workflow

		workflow = make_sales_order_workflow()
		so = make_sales_order(item_code="_Test Item", qty=1, rate=150, do_not_submit=1)
		apply_workflow(so, "Approve")

		user = "test@example.com"
		test_user = frappe.get_doc("User", user)
		test_user.add_roles("Sales User", "Test Junior Approver")
		with self.set_user(user):
			# user shouldn't be able to edit since grand_total will become > 200 if qty is doubled
			trans_item = json.dumps(
				[{"item_code": "_Test Item", "rate": 150, "qty": 2, "docname": so.items[0].name}]
			)
			self.assertRaises(
				frappe.ValidationError, update_child_qty_rate, "Sales Order", trans_item, so.name
			)

		user2 = "test2@example.com"
		test_user2 = frappe.get_doc("User", user2)
		test_user2.add_roles("Sales User", "Test Approver")

		with self.set_user(user2):
			# Test Approver is allowed to edit with grand_total > 200
			update_child_qty_rate("Sales Order", trans_item, so.name)
			so.reload()
			self.assertEqual(so.items[0].qty, 2)

		test_user.remove_roles("Sales User", "Test Junior Approver", "Test Approver")
		test_user2.remove_roles("Sales User", "Test Junior Approver", "Test Approver")
		workflow.is_active = 0
		workflow.save()

	def test_update_child_qty_rate_follows_allow_edit(self):
		from frappe.model.workflow import apply_workflow

		workflow = make_sales_order_edit_perm_workflow()
		so = make_sales_order(item_code="_Test Item", qty=1, rate=150, do_not_submit=1)
		apply_workflow(so, "Approve")

		trans_item = json.dumps(
			[{"item_code": "_Test Item", "rate": 150, "qty": 2, "docname": so.items[0].name}]
		)

		# Test Junior Approver performed the transition into Approved, but the state's
		# Only Allow Edit For is Test Approver — the mover must not be able to edit.
		mover = "test@example.com"
		mover_user = frappe.get_doc("User", mover)
		mover_user.add_roles("Sales User", "Test Junior Approver")
		with self.set_user(mover):
			self.assertRaises(
				frappe.ValidationError, update_child_qty_rate, "Sales Order", trans_item, so.name
			)

		# The configured allow_edit role can edit even without any transition rights.
		editor = "test2@example.com"
		editor_user = frappe.get_doc("User", editor)
		editor_user.add_roles("Sales User", "Test Approver")
		with self.set_user(editor):
			update_child_qty_rate("Sales Order", trans_item, so.name)
			so.reload()
			self.assertEqual(so.items[0].qty, 2)

		mover_user.remove_roles("Sales User", "Test Junior Approver", "Test Approver")
		editor_user.remove_roles("Sales User", "Test Junior Approver", "Test Approver")
		workflow.is_active = 0
		workflow.save()

	def test_material_request_for_product_bundle(self):
		# Create the Material Request from the sales order for the Packing Items
		# Check whether the material request has the correct packing item or not.
		if not frappe.db.exists("Item", "_Test Product Bundle Item New 1"):
			bundle_item = make_item("_Test Product Bundle Item New 1", {"is_stock_item": 0})
			bundle_item.append(
				"item_defaults", {"company": "_Test Company", "default_warehouse": "_Test Warehouse - _TC"}
			)
			bundle_item.save(ignore_permissions=True)

		make_item("_Packed Item New 2", {"is_stock_item": 1})
		make_product_bundle("_Test Product Bundle Item New 1", ["_Packed Item New 2"], 2)

		so = make_sales_order(
			item_code="_Test Product Bundle Item New 1",
		)

		mr = make_material_request(so.name)
		self.assertEqual(mr.items[0].item_code, "_Packed Item New 2")

	def test_inactive_bundle_version_requests_only_components(self):
		component = make_item(properties={"is_stock_item": 1}).name
		bundle = make_item(properties={"is_stock_item": 0}).name
		product_bundle = make_product_bundle(bundle, [component], qty=2)
		so = make_sales_order(item_code=bundle, qty=3, warehouse="_Test Warehouse - _TC")

		product_bundle.is_active = 0
		product_bundle.save()

		mr = make_material_request(so.name)
		self.assertEqual([(row.item_code, row.qty) for row in mr.items], [(component, 6)])
		mr.items[0].qty = 2
		mr.schedule_date = mr.items[0].schedule_date = so.delivery_date
		mr.submit()

		mr = make_material_request(so.name)
		self.assertEqual([(row.item_code, row.qty) for row in mr.items], [(component, 4)])

	def test_inactive_bundle_version_orders_only_components(self):
		component = make_item(properties={"is_stock_item": 1}).name
		bundle = make_item(properties={"is_stock_item": 0}).name
		product_bundle = make_product_bundle(bundle, [component], qty=2)
		so = make_sales_order(item_code=bundle, qty=3, warehouse="_Test Warehouse - _TC")

		product_bundle.is_active = 0
		product_bundle.save()

		po = make_purchase_order(so.name, [{"name": so.items[0].name, "supplier": "_Test Supplier"}])[0]
		self.assertEqual([(row.item_code, row.qty) for row in po.items], [(component, 6)])

	def test_item_made_bundle_after_order_keeps_order_date(self):
		component = make_item(properties={"is_stock_item": 1}).name
		item = make_item(properties={"is_stock_item": 0}).name
		so = make_sales_order(item_code=item, qty=3, warehouse="_Test Warehouse - _TC")
		make_product_bundle(item, [component], qty=2)

		po = make_purchase_order(so.name, [{"name": so.items[0].name, "supplier": "_Test Supplier"}])[0]
		self.assertEqual(getdate(po.items[0].schedule_date), getdate(so.items[0].delivery_date))

	def test_plain_row_stamped_with_old_bundle_version_orders_active_version(self):
		component = make_item(properties={"is_stock_item": 1}).name
		item = make_item(properties={"is_stock_item": 0}).name
		so = make_sales_order(item_code=item, qty=3, warehouse="_Test Warehouse - _TC")
		old_version = make_product_bundle(item, [component], qty=2).name
		so.items[0].db_set("product_bundle", old_version)
		new_version = make_new_version(old_version)
		new_version.insert()
		new_version.submit()

		po = make_purchase_order(so.name, [{"name": so.items[0].name, "supplier": "_Test Supplier"}])[0]
		self.assertEqual(po.items[0].product_bundle, new_version.name)

	def test_bin_details_of_packed_item(self):
		# test Update Items with product bundle
		if not frappe.db.exists("Item", "_Test Product Bundle Item New"):
			bundle_item = make_item("_Test Product Bundle Item New", {"is_stock_item": 0})
			bundle_item.append(
				"item_defaults", {"company": "_Test Company", "default_warehouse": "_Test Warehouse - _TC"}
			)
			bundle_item.save(ignore_permissions=True)

		make_item("_Packed Item New 1", {"is_stock_item": 1})
		make_product_bundle("_Test Product Bundle Item New", ["_Packed Item New 1"], 2)

		so = make_sales_order(
			item_code="_Test Product Bundle Item New",
			warehouse="_Test Warehouse - _TC",
			transaction_date=add_days(nowdate(), -1),
			do_not_submit=1,
		)

		make_stock_entry(item="_Packed Item New 1", target="_Test Warehouse - _TC", qty=120, rate=100)

		bin_details = frappe.db.get_value(
			"Bin",
			{"item_code": "_Packed Item New 1", "warehouse": "_Test Warehouse - _TC"},
			["actual_qty", "projected_qty", "ordered_qty"],
			as_dict=1,
		)

		so.transaction_date = nowdate()
		so.save()

		packed_item = so.packed_items[0]
		self.assertEqual(flt(bin_details.actual_qty), flt(packed_item.actual_qty))
		self.assertEqual(flt(bin_details.projected_qty), flt(packed_item.projected_qty))
		self.assertEqual(flt(bin_details.ordered_qty), flt(packed_item.ordered_qty))

	def test_update_child_product_bundle(self):
		# test Update Items with product bundle
		if not frappe.db.exists("Item", "_Product Bundle Item"):
			bundle_item = make_item("_Product Bundle Item", {"is_stock_item": 0})
			bundle_item.append(
				"item_defaults", {"company": "_Test Company", "default_warehouse": "_Test Warehouse - _TC"}
			)
			bundle_item.save(ignore_permissions=True)

		make_item("_Packed Item", {"is_stock_item": 1})
		make_product_bundle("_Product Bundle Item", ["_Packed Item"], 2)

		so = make_sales_order(item_code="_Test Item", warehouse=None)

		# get reserved qty of packed item
		existing_reserved_qty = get_reserved_qty("_Packed Item")

		added_item = json.dumps([{"item_code": "_Product Bundle Item", "rate": 200, "qty": 2}])
		update_child_qty_rate("Sales Order", added_item, so.name)

		so.reload()
		self.assertEqual(so.packed_items[0].qty, 4)

		# reserved qty in packed item should increase after adding bundle item
		self.assertEqual(get_reserved_qty("_Packed Item"), existing_reserved_qty + 4)

		# test uom and conversion factor change
		update_uom_conv_factor = json.dumps(
			[
				{
					"item_code": so.get("items")[0].item_code,
					"rate": so.get("items")[0].rate,
					"qty": so.get("items")[0].qty,
					"uom": "_Test UOM 1",
					"conversion_factor": 2,
					"docname": so.get("items")[0].name,
				}
			]
		)
		update_child_qty_rate("Sales Order", update_uom_conv_factor, so.name)

		so.reload()
		self.assertEqual(so.packed_items[0].qty, 8)

		# reserved qty in packed item should increase after changing bundle item uom
		self.assertEqual(get_reserved_qty("_Packed Item"), existing_reserved_qty + 8)

	@ERPNextTestSuite.change_settings("Selling Settings", {"allow_multiple_items": 1})
	def test_update_child_with_tax_template(self):
		"""
		Test Action: Create a SO with one item having its tax account head already in the SO.
		Add the same item + new item with tax template via Update Items.
		Expected result: First Item's tax row is updated. New tax row is added for second Item.
		"""
		if not frappe.db.exists("Item", "Test Item with Tax"):
			make_item(
				"Test Item with Tax",
				{
					"is_stock_item": 1,
				},
			)

		if not frappe.db.exists("Item Tax Template", {"title": "Test Update Items Template"}):
			frappe.get_doc(
				{
					"doctype": "Item Tax Template",
					"title": "Test Update Items Template",
					"company": "_Test Company",
					"taxes": [
						{
							"tax_type": "_Test Account Service Tax - _TC",
							"tax_rate": 10,
						}
					],
				}
			).insert()

		new_item_with_tax = frappe.get_doc("Item", "Test Item with Tax")

		new_item_with_tax.append(
			"taxes", {"item_tax_template": "Test Update Items Template - _TC", "valid_from": nowdate()}
		)
		new_item_with_tax.save()

		tax_template = "_Test Account Excise Duty @ 10 - _TC"
		item = "_Test Item Home Desktop 100"
		if not frappe.db.exists("Item Tax", {"parent": item, "item_tax_template": tax_template}):
			item_doc = frappe.get_doc("Item", item)
			item_doc.append("taxes", {"item_tax_template": tax_template, "valid_from": nowdate()})
			item_doc.save()
		else:
			# update valid from
			frappe.db.set_value(
				"Item Tax",
				{"parent": item, "item_tax_template": tax_template},
				"valid_from",
				today(),
				update_modified=False,
			)

		so = make_sales_order(item_code=item, qty=1, do_not_save=1)

		so.append(
			"taxes",
			{
				"account_head": "_Test Account Excise Duty - _TC",
				"charge_type": "On Net Total",
				"cost_center": "_Test Cost Center - _TC",
				"description": "Excise Duty",
				"doctype": "Sales Taxes and Charges",
				"rate": 10,
			},
		)
		so.insert()
		so.submit()

		self.assertEqual(so.taxes[0].tax_amount, 10)
		self.assertEqual(so.taxes[0].total, 110)

		frappe.db.set_value("Company", "_Test Company", "default_warehouse", "_Test Warehouse - _TC")

		items = json.dumps(
			[
				{"item_code": item, "rate": 100, "qty": 1, "docname": so.items[0].name},
				{
					"item_code": item,
					"rate": 200,
					"qty": 1,
				},  # added item whose tax account head already exists in PO
				{
					"item_code": new_item_with_tax.name,
					"rate": 100,
					"qty": 1,
				},  # added item whose tax account head  is missing in PO
			]
		)
		update_child_qty_rate("Sales Order", items, so.name)

		so.reload()
		self.assertEqual(so.taxes[0].tax_amount, 40)
		self.assertEqual(so.taxes[0].total, 440)
		self.assertEqual(so.taxes[1].account_head, "_Test Account Service Tax - _TC")
		self.assertEqual(so.taxes[1].tax_amount, 40)
		self.assertEqual(so.taxes[1].total, 480)

	def test_warehouse_user(self):
		test_user = create_user("test_so_warehouse_user@example.com", "Sales User", "Stock User")

		test_user_2 = frappe.get_doc("User", "test2@example.com")
		test_user_2.add_roles("Sales User", "Stock User")
		test_user_2.remove_roles("Sales Manager")

		frappe.permissions.add_user_permission("Warehouse", "_Test Warehouse 1 - _TC", test_user.name)
		frappe.permissions.add_user_permission("Warehouse", "_Test Warehouse 2 - _TC1", test_user_2.name)
		frappe.permissions.add_user_permission("Company", "_Test Company 1", test_user_2.name)

		with self.set_user(test_user.name):
			so = make_sales_order(
				company="_Test Company 1",
				customer="_Test Customer 1",
				warehouse="_Test Warehouse 2 - _TC1",
				do_not_save=True,
			)
			so.conversion_rate = 0.02
			so.plc_conversion_rate = 0.02
			self.assertRaises(frappe.PermissionError, so.insert)

		with self.set_user(test_user_2.name):
			so.insert()

		frappe.permissions.remove_user_permission("Warehouse", "_Test Warehouse 1 - _TC", test_user.name)
		frappe.permissions.remove_user_permission("Warehouse", "_Test Warehouse 2 - _TC1", test_user_2.name)
		frappe.permissions.remove_user_permission("Company", "_Test Company 1", test_user_2.name)

	def test_block_delivery_note_against_cancelled_sales_order(self):
		so = make_sales_order()

		dn = make_delivery_note(so.name)
		dn.insert()

		so.cancel()

		dn.load_from_db()

		self.assertRaises(frappe.CancelledLinkError, dn.submit)

	def test_service_type_product_bundle(self):
		make_item("_Test Service Product Bundle", {"is_stock_item": 0})
		make_item("_Test Service Product Bundle Item 1", {"is_stock_item": 0})
		make_item("_Test Service Product Bundle Item 2", {"is_stock_item": 0})

		make_product_bundle(
			"_Test Service Product Bundle",
			["_Test Service Product Bundle Item 1", "_Test Service Product Bundle Item 2"],
		)

		so = make_sales_order(item_code="_Test Service Product Bundle", warehouse=None)

		self.assertIn("_Test Service Product Bundle Item 1", [d.item_code for d in so.packed_items])
		self.assertIn("_Test Service Product Bundle Item 2", [d.item_code for d in so.packed_items])

	def test_mix_type_product_bundle(self):
		make_item("_Test Mix Product Bundle", {"is_stock_item": 0})
		make_item("_Test Mix Product Bundle Item 1", {"is_stock_item": 1})
		make_item("_Test Mix Product Bundle Item 2", {"is_stock_item": 0})

		make_product_bundle(
			"_Test Mix Product Bundle",
			["_Test Mix Product Bundle Item 1", "_Test Mix Product Bundle Item 2"],
		)

		self.assertRaises(
			WarehouseRequired, make_sales_order, item_code="_Test Mix Product Bundle", warehouse=""
		)

	def test_auto_insert_price(self):
		make_item("_Test Item for Auto Price List", {"is_stock_item": 0})
		make_item("_Test Item for Auto Price List with Discount Percentage", {"is_stock_item": 0})
		frappe.db.set_single_value(
			"Stock Settings",
			{
				"auto_insert_price_list_rate_if_missing": 1,
				"update_price_list_based_on": "Price List Rate",
			},
		)

		item_price = frappe.db.get_value(
			"Item Price", {"price_list": "_Test Price List", "item_code": "_Test Item for Auto Price List"}
		)
		if item_price:
			frappe.delete_doc("Item Price", item_price)

		make_sales_order(
			item_code="_Test Item for Auto Price List", selling_price_list="_Test Price List", rate=100
		)

		# ensure price gets inserted based on rate if price list rate is not defined by user
		self.assertEqual(
			frappe.db.get_value(
				"Item Price",
				{"price_list": "_Test Price List", "item_code": "_Test Item for Auto Price List"},
				"price_list_rate",
			),
			100,
		)

		# ensure price gets insterted based on user-defined *Price List Rate*
		# if update_price_list_based_on is set to Price List Rate
		make_sales_order(
			item_code="_Test Item for Auto Price List with Discount Percentage",
			selling_price_list="_Test Price List",
			price_list_rate=200,
			discount_percentage=20,
		)

		item_price = frappe.db.get_value(
			"Item Price",
			{
				"price_list": "_Test Price List",
				"item_code": "_Test Item for Auto Price List with Discount Percentage",
			},
			("name", "price_list_rate"),
			as_dict=True,
		)

		self.assertEqual(item_price.price_list_rate, 200)
		frappe.delete_doc("Item Price", item_price.name)

		frappe.db.set_single_value("Stock Settings", "update_price_list_based_on", "Rate")

		# ensure price gets insterted based on user-defined *Rate*
		# if update_price_list_based_on is set to Rate
		make_sales_order(
			item_code="_Test Item for Auto Price List with Discount Percentage",
			selling_price_list="_Test Price List",
			price_list_rate=200,
			discount_percentage=20,
		)

		item_price = frappe.db.get_value(
			"Item Price",
			{
				"price_list": "_Test Price List",
				"item_code": "_Test Item for Auto Price List with Discount Percentage",
			},
			("name", "price_list_rate"),
			as_dict=True,
		)

		self.assertEqual(item_price.price_list_rate, 160)
		frappe.delete_doc("Item Price", item_price.name)

		# do not update price list
		frappe.db.set_single_value("Stock Settings", "auto_insert_price_list_rate_if_missing", 0)

		item_price = frappe.db.get_value(
			"Item Price", {"price_list": "_Test Price List", "item_code": "_Test Item for Auto Price List"}
		)
		if item_price:
			frappe.delete_doc("Item Price", item_price)

		make_sales_order(
			item_code="_Test Item for Auto Price List", selling_price_list="_Test Price List", rate=100
		)

		self.assertEqual(
			frappe.db.get_value(
				"Item Price",
				{"price_list": "_Test Price List", "item_code": "_Test Item for Auto Price List"},
				"price_list_rate",
			),
			None,
		)

		frappe.db.set_single_value("Stock Settings", "auto_insert_price_list_rate_if_missing", 1)

	def test_update_existing_item_price(self):
		item_code = "_Test Item for Price List Updation"
		price_list = "_Test Price List"

		make_item(item_code, {"is_stock_item": 0})

		frappe.db.set_single_value(
			"Stock Settings",
			{
				"auto_insert_price_list_rate_if_missing": 1,
				"update_existing_price_list_rate": 1,
				"update_price_list_based_on": "Rate",
			},
		)

		# setup: price creation
		make_sales_order(item_code=item_code, selling_price_list=price_list, rate=100)

		# test price updation based on Rate
		make_sales_order(item_code=item_code, selling_price_list=price_list, rate=90)

		self.assertEqual(
			frappe.db.get_value(
				"Item Price",
				{"price_list": price_list, "item_code": item_code},
				"price_list_rate",
			),
			90,
		)

		frappe.db.set_single_value(
			"Stock Settings",
			{
				"update_price_list_based_on": "Price List Rate",
			},
		)

		# test price updation based on Price List Rate
		make_sales_order(
			item_code=item_code,
			selling_price_list=price_list,
			price_list_rate=200,
			discount_percentage=20,
		)

		self.assertEqual(
			frappe.db.get_value(
				"Item Price",
				{"price_list": price_list, "item_code": item_code},
				"price_list_rate",
			),
			200,
		)

		# reset `update_existing_price_list_rate` to 0
		frappe.db.set_single_value("Stock Settings", "update_existing_price_list_rate", 0)

	def test_drop_shipping(self):
		from erpnext.buying.doctype.purchase_order.purchase_order import update_status
		from erpnext.selling.doctype.sales_order.sales_order import update_status as so_update_status

		# make items
		po_item = make_item("_Test Item for Drop Shipping", {"is_stock_item": 1, "delivered_by_supplier": 1})
		dn_item = make_item("_Test Regular Item", {"is_stock_item": 1})

		so_items = [
			{
				"item_code": po_item.item_code,
				"warehouse": "",
				"qty": 2,
				"rate": 400,
				"delivered_by_supplier": 1,
				"supplier": "_Test Supplier",
			},
			{
				"item_code": dn_item.item_code,
				"warehouse": "_Test Warehouse - _TC",
				"qty": 2,
				"rate": 300,
				"conversion_factor": 1.0,
			},
		]

		if frappe.db.get_value("Item", "_Test Regular Item", "is_stock_item") == 1:
			make_stock_entry(item="_Test Regular Item", target="_Test Warehouse - _TC", qty=2, rate=100)

		# create so, po and dn
		so = make_sales_order(item_list=so_items, do_not_submit=True)
		so.submit()

		po = make_purchase_order(so.name, selected_items=[so_items[0]])[0]
		po.submit()

		dn = create_dn_against_so(so.name, delivered_qty=2)

		self.assertEqual(so.customer, po.customer)
		self.assertEqual(po.items[0].sales_order, so.name)
		self.assertEqual(po.items[0].item_code, po_item.item_code)
		self.assertEqual(dn.items[0].item_code, dn_item.item_code)
		# test po_item length
		self.assertEqual(len(po.items), 1)

		# test ordered_qty and reserved_qty for drop ship item
		bin_po_item = frappe.get_all(
			"Bin",
			filters={"item_code": po_item.item_code, "warehouse": "_Test Warehouse - _TC"},
			fields=["ordered_qty", "reserved_qty"],
		)

		ordered_qty = bin_po_item[0].ordered_qty if bin_po_item else 0.0
		reserved_qty = bin_po_item[0].reserved_qty if bin_po_item else 0.0

		# drop ship PO should not impact bin, test the same
		self.assertEqual(abs(flt(ordered_qty)), 0)
		self.assertEqual(abs(flt(reserved_qty)), 0)

		# test per_delivered status
		self.assertEqual(po.status, "To Receive and Bill")
		self.assertEqual(so.status, "To Deliver and Bill")
		po.update_dropship_received_qty([{"name": po.items[0].name, "qty_change": 2}])
		self.assertEqual(flt(frappe.db.get_value("Sales Order", so.name, "per_delivered"), 2), 100.00)
		po.load_from_db()
		so.reload()
		self.assertEqual(po.status, "To Bill")
		self.assertEqual(so.status, "To Bill")

		# test after closing so
		so.db_set("status", "Closed")
		so.update_reserved_qty()

		# test ordered_qty and reserved_qty for drop ship item after closing so
		bin_po_item = frappe.get_all(
			"Bin",
			filters={"item_code": po_item.item_code, "warehouse": "_Test Warehouse - _TC"},
			fields=["ordered_qty", "reserved_qty"],
		)

		ordered_qty = bin_po_item[0].ordered_qty if bin_po_item else 0.0
		reserved_qty = bin_po_item[0].reserved_qty if bin_po_item else 0.0

		self.assertEqual(abs(flt(ordered_qty)), 0)
		self.assertEqual(abs(flt(reserved_qty)), 0)

		# teardown
		so_update_status("Draft", so.name)
		dn.load_from_db()
		dn.cancel()
		po.cancel()
		so.load_from_db()
		so.cancel()

	def test_drop_shipping_delivery_progress_excludes_closed_rows(self):
		from erpnext.controllers.item_close import update_closed_status

		drop_ship_item = make_item(
			"_Test Drop Ship Closed Row Progress", {"is_stock_item": 1, "delivered_by_supplier": 1}
		)
		so = make_sales_order(qty=10, rate=100, do_not_save=True)
		so.append(
			"items",
			{
				"item_code": drop_ship_item.name,
				"qty": 10,
				"rate": 100,
				"delivery_date": so.delivery_date,
				"delivered_by_supplier": 1,
				"supplier": "_Test Supplier",
			},
		)
		so.submit()
		po = make_purchase_order(so.name, selected_items=[so.items[1].as_dict()])[0]
		po.submit()

		update_closed_status("Sales Order", so.name, [so.items[0].name], 1)
		po.update_dropship_received_qty([{"name": po.items[0].name, "qty_change": 5}])

		self.assertEqual(frappe.db.get_value("Sales Order", so.name, "per_delivered"), 50)

	@ERPNextTestSuite.change_settings("Selling Settings", {"skip_delivery_note_for_service_items": 1})
	def test_closing_row_keeps_skip_delivery_rows_out_of_delivery_progress(self):
		from erpnext.controllers.item_close import update_closed_status

		service_item = make_item("_Test Service Item For Skip DN", {"is_stock_item": 0}).name
		make_stock_entry(item_code="_Test Item", target="_Test Warehouse - _TC", qty=10, rate=100)
		so = make_sales_order(
			item_list=[
				{"item_code": "_Test Item", "qty": 10, "rate": 100, "warehouse": "_Test Warehouse - _TC"},
				{"item_code": service_item, "qty": 10, "rate": 100},
				{
					"item_code": "_Test Item Home Desktop 100",
					"qty": 5,
					"rate": 100,
					"warehouse": "_Test Warehouse - _TC",
				},
			]
		)
		dn = make_delivery_note(so.name)
		dn.items = [row for row in dn.items if row.so_detail == so.items[0].name]
		dn.submit()

		update_closed_status("Sales Order", so.name, [so.items[2].name], 1)

		self.assertEqual(frappe.db.get_value("Sales Order", so.name, "per_delivered"), 100)

	def test_drop_shipping_partial_order(self):
		from erpnext.selling.doctype.sales_order.sales_order import update_status as so_update_status

		# make items
		po_item1 = make_item(
			"_Test Item for Drop Shipping 1", {"is_stock_item": 1, "delivered_by_supplier": 1}
		)
		po_item2 = make_item(
			"_Test Item for Drop Shipping 2", {"is_stock_item": 1, "delivered_by_supplier": 1}
		)

		so_items = [
			{
				"item_code": po_item1.item_code,
				"warehouse": "",
				"qty": 2,
				"rate": 400,
				"delivered_by_supplier": 1,
				"supplier": "_Test Supplier",
			},
			{
				"item_code": po_item2.item_code,
				"warehouse": "",
				"qty": 2,
				"rate": 400,
				"delivered_by_supplier": 1,
				"supplier": "_Test Supplier",
			},
		]

		# create so and po
		so = make_sales_order(item_list=so_items, do_not_submit=True)
		so.submit()

		# create po for only one item
		po1 = make_purchase_order(so.name, selected_items=[so_items[0]])[0]
		po1.submit()

		self.assertEqual(so.customer, po1.customer)
		self.assertEqual(po1.items[0].sales_order, so.name)
		self.assertEqual(po1.items[0].item_code, po_item1.item_code)
		# test po item length
		self.assertEqual(len(po1.items), 1)

		# create po for remaining item
		po2 = make_purchase_order(so.name, selected_items=[so_items[1]])[0]
		po2.submit()

		# teardown
		so_update_status("Draft", so.name)

		po1.cancel()
		po2.cancel()
		so.load_from_db()
		so.cancel()

	@ERPNextTestSuite.change_settings("Stock Settings", {"allow_to_edit_stock_uom_qty_for_purchase": 1})
	def test_purchase_order_for_rest_of_row_ordered_in_parts(self):
		item = make_item(
			properties={"stock_uom": "Kg"}, uoms=[{"uom": "Box", "conversion_factor": 0.666666667}]
		)
		so = make_sales_order(item_code=item.name, qty=3, do_not_submit=True)
		so.items[0].update({"uom": "Box", "conversion_factor": 0.666666667})
		so.submit()

		selected_items = [{"name": so.items[0].name, "item_code": item.name}]
		for _ in range(2):
			po = make_purchase_order(so.name, selected_items=selected_items)[0]
			po.supplier = "_Test Supplier"
			po.items[0].qty = 1
			po.submit()

		po = make_purchase_order(so.name, selected_items=selected_items)[0]
		self.assertEqual(po.items[0].qty, 1)
		po.supplier = "_Test Supplier"
		po.submit()

		so.reload()
		self.assertEqual(so.items[0].ordered_qty, so.items[0].stock_qty)

	def test_drop_shipping_full_for_default_suppliers(self):
		"""Test if multiple POs are generated in one go against different default suppliers."""
		if not frappe.db.exists("Item", "_Test Item for Drop Shipping 1"):
			make_item("_Test Item for Drop Shipping 1", {"is_stock_item": 1, "delivered_by_supplier": 1})

		if not frappe.db.exists("Item", "_Test Item for Drop Shipping 2"):
			make_item("_Test Item for Drop Shipping 2", {"is_stock_item": 1, "delivered_by_supplier": 1})

		so_items = [
			{
				"item_code": "_Test Item for Drop Shipping 1",
				"warehouse": "",
				"qty": 2,
				"rate": 400,
				"delivered_by_supplier": 1,
				"supplier": "_Test Supplier",
			},
			{
				"item_code": "_Test Item for Drop Shipping 2",
				"warehouse": "",
				"qty": 2,
				"rate": 400,
				"delivered_by_supplier": 1,
				"supplier": "_Test Supplier 1",
			},
		]

		# create so and po
		so = make_sales_order(item_list=so_items, do_not_submit=True)
		so.submit()

		purchase_orders = make_purchase_order(so.name, selected_items=so_items)

		self.assertEqual(len(purchase_orders), 2)
		supplier_list = sorted([purchase_orders[0].supplier, purchase_orders[1].supplier])
		self.assertEqual(supplier_list, ["_Test Supplier", "_Test Supplier 1"])

	@ERPNextTestSuite.change_settings("Selling Settings", {"allow_multiple_items": 1})
	@ERPNextTestSuite.change_settings("Buying Settings", {"allow_multiple_items": 0})
	def test_purchase_order_supplier_selection_uses_sales_order_rows(self):
		so = make_sales_order(
			item_list=[
				{"item_code": "_Test Item", "qty": 2, "rate": 100, "warehouse": "_Test Warehouse - _TC"},
				{"item_code": "_Test Item", "qty": 3, "rate": 100, "warehouse": "_Test Warehouse - _TC"},
			]
		)
		selected_items = [
			{"name": row.name, "item_code": row.item_code, "supplier": supplier}
			for row, supplier in zip(so.items, ["_Test Supplier", "_Test Supplier 1"], strict=True)
		]

		purchase_orders = make_purchase_order(so.name, selected_items=selected_items)

		self.assertEqual(len(purchase_orders), 2)
		for purchase_order in purchase_orders:
			row = so.items[0] if purchase_order.supplier == "_Test Supplier" else so.items[1]
			self.assertEqual(len(purchase_order.items), 1)
			self.assertEqual(purchase_order.items[0].sales_order_item, row.name)
			self.assertEqual(purchase_order.items[0].qty, row.qty)

		purchase_orders = make_purchase_order(so.name, selected_items=selected_items[:1])
		self.assertEqual(len(purchase_orders), 1)
		self.assertEqual(len(purchase_orders[0].items), 1)
		self.assertEqual(purchase_orders[0].items[0].sales_order_item, so.items[0].name)

	@ERPNextTestSuite.change_settings("Selling Settings", {"allow_multiple_items": 1})
	def test_purchase_order_rejects_ambiguous_or_foreign_rows(self):
		so = make_sales_order(
			item_list=[
				{"item_code": "_Test Item", "qty": 2, "rate": 100, "warehouse": "_Test Warehouse - _TC"},
				{"item_code": "_Test Item", "qty": 3, "rate": 100, "warehouse": "_Test Warehouse - _TC"},
			]
		)
		other_so = make_sales_order()
		for row_name in (None, other_so.items[0].name):
			with self.subTest(row_name=row_name):
				with self.assertRaisesRegex(frappe.ValidationError, "Select a valid Sales Order row"):
					make_purchase_order(
						so.name,
						selected_items=[
							{"name": row_name, "item_code": "_Test Item", "supplier": "_Test Supplier"}
						],
					)

	@ERPNextTestSuite.change_settings("Selling Settings", {"allow_multiple_items": 1})
	@ERPNextTestSuite.change_settings("Buying Settings", {"allow_multiple_items": 0})
	def test_purchase_order_supplier_selection_uses_bundle_parent_rows(self):
		bundle = make_item("_Test Repeated Supplier Bundle", {"is_stock_item": 0})
		component = make_item("_Test Repeated Supplier Bundle Component", {"is_stock_item": 1})
		make_product_bundle(bundle.name, [component.name], qty=2)
		so = make_sales_order(
			item_list=[
				{"item_code": bundle.name, "qty": 2, "rate": 100, "warehouse": "_Test Warehouse - _TC"},
				{"item_code": bundle.name, "qty": 3, "rate": 100, "warehouse": "_Test Warehouse - _TC"},
			]
		)
		selected_items = [
			{"name": row.name, "item_code": row.item_code, "supplier": supplier}
			for row, supplier in zip(so.items, ["_Test Supplier", "_Test Supplier 1"], strict=True)
		]

		purchase_orders = make_purchase_order(so.name, selected_items=selected_items)

		self.assertEqual(len(purchase_orders), 2)
		for purchase_order in purchase_orders:
			row = so.items[0] if purchase_order.supplier == "_Test Supplier" else so.items[1]
			packed_item = so.get("packed_items", {"parent_detail_docname": row.name})[0]
			self.assertEqual(len(purchase_order.items), 1)
			self.assertEqual(purchase_order.items[0].sales_order_packed_item, packed_item.name)
			self.assertEqual(purchase_order.items[0].qty, row.qty * 2)

		purchase_orders = make_purchase_order(so.name, selected_items=selected_items[1:])
		self.assertEqual(len(purchase_orders), 1)
		self.assertEqual(purchase_orders[0].supplier, "_Test Supplier 1")
		self.assertEqual(len(purchase_orders[0].items), 1)
		self.assertEqual(purchase_orders[0].items[0].qty, 6)
		self.assertEqual(
			purchase_orders[0].items[0].sales_order_packed_item,
			so.get("packed_items", {"parent_detail_docname": so.items[1].name})[0].name,
		)

	def test_product_bundles_in_so_are_replaced_with_bundle_items_in_po(self):
		"""
		Tests if the the Product Bundles in the Items table of Sales Orders are replaced with
		their child items(from the Packed Items table) on creating a Purchase Order from it.
		"""
		product_bundle = make_item("_Test Product Bundle", {"is_stock_item": 0})
		make_item("_Test Bundle Item 1", {"is_stock_item": 1})
		make_item("_Test Bundle Item 2", {"is_stock_item": 1})

		make_product_bundle("_Test Product Bundle", ["_Test Bundle Item 1", "_Test Bundle Item 2"])

		so_items = [
			{
				"item_code": product_bundle.item_code,
				"warehouse": "",
				"qty": 2,
				"rate": 400,
				"delivered_by_supplier": 1,
				"supplier": "_Test Supplier",
			}
		]

		so = make_sales_order(item_list=so_items)

		purchase_order = make_purchase_order(so.name, selected_items=so_items)[0]

		self.assertEqual(purchase_order.items[0].item_code, "_Test Bundle Item 1")
		self.assertEqual(purchase_order.items[1].item_code, "_Test Bundle Item 2")

		# each Purchase Order row records the Product Bundle version it was packed from
		from erpnext.selling.doctype.product_bundle.product_bundle import get_active_product_bundle

		version = get_active_product_bundle("_Test Product Bundle")
		self.assertTrue(version and version.startswith("PB-"))
		self.assertEqual(purchase_order.items[0].product_bundle, version)
		self.assertEqual(purchase_order.items[1].product_bundle, version)

	def test_purchase_order_bundle_items_are_filtered_by_supplier(self):
		so_items = []
		for index, supplier in enumerate(["_Test Supplier", "_Test Supplier 1"], start=1):
			bundle = make_item(f"_Test Supplier Bundle {index}", {"is_stock_item": 0})
			component = make_item(f"_Test Supplier Bundle Component {index}", {"is_stock_item": 1})
			make_product_bundle(bundle.name, [component.name], qty=2)
			so_items.append(
				{
					"item_code": bundle.name,
					"warehouse": "_Test Warehouse - _TC",
					"qty": index + 1,
					"rate": 400,
					"supplier": supplier,
				}
			)
		so = make_sales_order(item_list=so_items)

		purchase_orders = make_purchase_order(so.name, selected_items=so_items)

		self.assertEqual(
			{po.supplier: [(item.item_code, item.qty) for item in po.items] for po in purchase_orders},
			{
				"_Test Supplier": [("_Test Supplier Bundle Component 1", 4)],
				"_Test Supplier 1": [("_Test Supplier Bundle Component 2", 6)],
			},
		)

	def test_purchase_order_updates_packed_item_ordered_qty(self):
		"""
		Tests if the packed item's `ordered_qty` is updated with the quantity of the Purchase Order
		"""
		product_bundle = make_item("_Test Product Bundle", {"is_stock_item": 0})
		make_item("_Test Bundle Item 1", {"is_stock_item": 1})
		make_item("_Test Bundle Item 2", {"is_stock_item": 1})

		make_product_bundle("_Test Product Bundle", ["_Test Bundle Item 1", "_Test Bundle Item 2"])

		so_items = [
			{
				"item_code": product_bundle.item_code,
				"warehouse": "",
				"qty": 2,
				"rate": 400,
				"delivered_by_supplier": 1,
				"supplier": "_Test Supplier",
			}
		]

		so = make_sales_order(item_list=so_items)

		purchase_order = make_purchase_order(so.name, selected_items=so_items)[0]
		purchase_order.supplier = "_Test Supplier"
		purchase_order.set_warehouse = "_Test Warehouse - _TC"
		purchase_order.save()
		purchase_order.submit()

		so.reload()
		self.assertEqual(so.packed_items[0].ordered_qty, 2)
		self.assertEqual(so.packed_items[1].ordered_qty, 2)

	def test_make_purchase_order_from_overdue_sales_order(self):
		so = make_sales_order(
			item_code="_Test Item",
			qty=10,
			transaction_date=add_days(nowdate(), -20),
			do_not_submit=True,
		)
		so.delivery_date = add_days(nowdate(), -10)
		for item in so.items:
			item.delivery_date = add_days(nowdate(), -10)
		so.save()
		so.submit()

		selected_items = [
			{"name": so.items[0].name, "item_code": so.items[0].item_code, "supplier": "_Test Supplier"}
		]
		po = make_purchase_order(so.name, selected_items=selected_items)[0]

		self.assertEqual(getdate(po.items[0].schedule_date), getdate(nowdate()))
		self.assertEqual(getdate(po.schedule_date), getdate(nowdate()))

	def test_ordered_qty_is_reset_when_cancelled_sales_order_is_unlinked(self):
		"""Cancelling a Sales Order unlinks its Purchase Orders, so `ordered_qty` must be recomputed."""
		selected_items = [{"item_code": "_Test Item", "supplier": "_Test Supplier"}]
		so = make_sales_order(item_code="_Test Item", qty=10)

		purchase_order = make_purchase_order(so.name, selected_items=selected_items)[0]
		purchase_order.schedule_date = add_days(nowdate(), 1)
		purchase_order.submit()

		so.reload()
		self.assertEqual(so.items[0].ordered_qty, 10)

		so.cancel()
		so.reload()
		self.assertEqual(so.items[0].ordered_qty, 0)

		amended_so = frappe.copy_doc(so)
		amended_so.amended_from = so.name
		amended_so.docstatus = 0
		amended_so.insert()
		amended_so.submit()

		self.assertEqual(amended_so.items[0].ordered_qty, 0)

		new_purchase_order = make_purchase_order(amended_so.name, selected_items=selected_items)[0]
		self.assertEqual(new_purchase_order.items[0].qty, 10)

	def test_reserved_qty_for_closing_so(self):
		bin = frappe.get_all(
			"Bin",
			filters={"item_code": "_Test Item", "warehouse": "_Test Warehouse - _TC"},
			fields=["reserved_qty"],
		)

		existing_reserved_qty = bin[0].reserved_qty if bin else 0.0

		so = make_sales_order(item_code="_Test Item", qty=1)

		self.assertEqual(
			get_reserved_qty(item_code="_Test Item", warehouse="_Test Warehouse - _TC"),
			existing_reserved_qty + 1,
		)

		so.update_status("Closed")

		self.assertEqual(
			get_reserved_qty(item_code="_Test Item", warehouse="_Test Warehouse - _TC"),
			existing_reserved_qty,
		)

	def test_create_so_with_margin(self):
		so = make_sales_order(item_code="_Test Item", qty=1, do_not_submit=True)
		so.items[0].price_list_rate = price_list_rate = 100
		so.items[0].margin_type = "Percentage"
		so.items[0].margin_rate_or_amount = 25
		# set rate to zero, so that it is recalculated on save
		so.items[0].rate = 0
		so.save()

		new_so = frappe.copy_doc(so)
		new_so.save(ignore_permissions=True)

		self.assertEqual(new_so.get("items")[0].rate, flt((price_list_rate * 25) / 100 + price_list_rate))
		new_so.items[0].margin_rate_or_amount = 25
		new_so.payment_schedule = []
		new_so.save()
		new_so.submit()

		self.assertEqual(new_so.get("items")[0].rate, flt((price_list_rate * 25) / 100 + price_list_rate))

	def test_terms_auto_added(self):
		so = make_sales_order(do_not_save=1)

		self.assertFalse(so.get("payment_schedule"))

		so.insert()

		self.assertTrue(so.get("payment_schedule"))

	def test_terms_not_copied(self):
		so = make_sales_order()
		self.assertTrue(so.get("payment_schedule"))

		si = make_sales_invoice(so.name)
		self.assertFalse(si.get("payment_schedule"))

	def test_terms_copied(self):
		so = make_sales_order(do_not_copy=1, do_not_save=1)
		so.payment_terms_template = "_Test Payment Term Template"
		so.insert()
		so.submit()
		self.assertTrue(so.get("payment_schedule"))

		si = make_sales_invoice(so.name)
		si.insert()
		self.assertTrue(si.get("payment_schedule"))

	def test_work_order_items_need_sales_order_read(self):
		from erpnext.selling.doctype.sales_order.sales_order import get_work_order_items
		from erpnext.tests.permission_test_utils import (
			OTHER_COMPANY,
			as_user,
			make_company_fenced_user,
			make_fenced_user,
		)

		so = make_sales_order(item_code="_Test FG Item", qty=10)
		expected = get_work_order_items(so.name)
		self.assertTrue(expected)

		with as_user(make_company_fenced_user("so-wo-items@example.com", ["Sales User"], so.company)):
			self.assertEqual(get_work_order_items(so.name), expected)

		for outsider in (
			make_fenced_user("so-wo-items-website@example.com", []),
			make_company_fenced_user("so-wo-items-fenced@example.com", ["Sales User"], OTHER_COMPANY),
		):
			with as_user(outsider):
				self.assertRaises(frappe.PermissionError, get_work_order_items, so.name)

	@ERPNextTestSuite.change_settings("Selling Settings", {"allow_multiple_items": 1})
	def test_make_work_order(self):
		from erpnext.selling.doctype.sales_order.sales_order import get_work_order_items

		# Make a new Sales Order
		so = make_sales_order(
			**{
				"item_list": [
					{"item_code": "_Test FG Item", "qty": 10, "rate": 100},
					{"item_code": "_Test FG Item", "qty": 20, "rate": 200},
				]
			}
		)

		# a closed row is not offered for work orders
		from erpnext.controllers.item_close import update_closed_status

		update_closed_status("Sales Order", so.name, [so.items[1].name], 1)
		self.assertNotIn(so.items[1].name, [i["sales_order_item"] for i in get_work_order_items(so.name)])
		update_closed_status("Sales Order", so.name, [so.items[1].name], 0)

		# Raise Work Orders
		po_items = []
		so_item_name = {}
		for item in get_work_order_items(so.name):
			po_items.append(
				{
					"warehouse": item.get("warehouse"),
					"item_code": item.get("item_code"),
					"pending_qty": item.get("pending_qty"),
					"sales_order_item": item.get("sales_order_item"),
					"bom": item.get("bom"),
					"description": item.get("description"),
				}
			)
			so_item_name[item.get("sales_order_item")] = item.get("pending_qty")
		make_work_orders(json.dumps({"items": po_items}), so.name, so.company)

		# Check if Work Orders were raised
		for item in so_item_name:
			wo = frappe.qb.DocType("Work Order")
			wo_qty = (
				frappe.qb.from_(wo)
				.select(Sum(wo.qty))
				.where((wo.sales_order == so.name) & (wo.sales_order_item == item))
			).run()
			self.assertEqual(wo_qty[0][0], so_item_name.get(item))

	def test_update_status_endpoint_rejects_invalid_status(self):
		from erpnext.selling.doctype.sales_order.sales_order import update_status

		so = make_sales_order()
		# only Draft / On Hold / Closed are allowed, and only on a submitted order
		self.assertRaises(frappe.ValidationError, update_status, "Cancelled", so.name)

		draft = make_sales_order(do_not_submit=1)
		self.assertRaises(frappe.ValidationError, update_status, "Closed", draft.name)

	@ERPNextTestSuite.change_settings("Selling Settings", {"allow_multiple_items": 1})
	def test_make_work_order_for_duplicate_product_bundle_rows(self):
		from erpnext.selling.doctype.sales_order.sales_order import get_work_order_items

		bundle_item = make_item("_Test Work Order Product Bundle", {"is_stock_item": 0}).name
		make_product_bundle(bundle_item, ["_Test FG Item"])

		first_delivery_date = add_days(today(), 5)
		second_delivery_date = add_days(today(), 10)
		so = make_sales_order(
			item_list=[
				{
					"item_code": bundle_item,
					"qty": 1,
					"rate": 100,
					"warehouse": "_Test Warehouse - _TC",
					"delivery_date": first_delivery_date,
				},
				{
					"item_code": bundle_item,
					"qty": 1,
					"rate": 100,
					"warehouse": "_Test Warehouse - _TC",
					"delivery_date": second_delivery_date,
				},
			]
		)

		items = [
			{
				"warehouse": item.get("warehouse"),
				"item_code": item.get("item_code"),
				"pending_qty": item.get("pending_qty"),
				"sales_order_item": item.get("sales_order_item"),
				"bom": item.get("bom"),
				"description": item.get("description"),
			}
			for item in get_work_order_items(so.name)
		]
		work_orders = make_work_orders(json.dumps({"items": items}), so.name, so.company)

		expected_delivery_dates = {
			packed_item.name: next(
				item.delivery_date for item in so.items if item.name == packed_item.parent_detail_docname
			)
			for packed_item in so.packed_items
		}
		self.assertEqual(len(work_orders), 2)
		for work_order_name in work_orders:
			work_order = frappe.get_doc("Work Order", work_order_name)
			self.assertEqual(
				getdate(work_order.expected_delivery_date),
				getdate(expected_delivery_dates[work_order.sales_order_item]),
			)

	def test_update_child_keeps_paid_payment_term_outstanding(self):
		from erpnext.accounts.doctype.payment_entry.test_payment_entry import (
			create_payment_terms_template,
			get_payment_entry,
		)

		create_payment_terms_template()
		for invoice_portion in (100, 0):
			with self.subTest(invoice_portion=invoice_portion):
				so = make_sales_order(qty=1, rate=1000, do_not_save=True)
				so.payment_terms_template = "Test Receivable Template"
				so.set("payment_schedule", [])
				so.append(
					"payment_schedule",
					{
						"payment_term": "Basic Amount Receivable",
						"due_date": so.delivery_date,
						"invoice_portion": invoice_portion,
						"payment_amount": 1000,
					},
				)
				so.insert()
				so.submit()

				pe = get_payment_entry("Sales Order", so.name, party_amount=400)
				pe.reference_no = "1"
				pe.reference_date = nowdate()
				pe.references[0].allocated_amount = 400
				pe.insert()
				pe.submit()

				item = so.items[0]
				trans_item = json.dumps(
					[{"item_code": item.item_code, "qty": 1, "rate": 1000, "docname": item.name}]
				)
				update_child_qty_rate("Sales Order", trans_item, so.name)

				term = frappe.get_doc("Sales Order", so.name).payment_schedule[0]
				self.assertEqual(term.paid_amount, 400)
				self.assertEqual(term.outstanding, 600)
				self.assertEqual(term.base_outstanding, 600)

	def test_advance_payment_entry_unlink_against_sales_order(self):
		from erpnext.accounts.doctype.payment_entry.test_payment_entry import get_payment_entry

		frappe.db.set_single_value("Accounts Settings", "unlink_advance_payment_on_cancelation_of_order", 0)

		so = make_sales_order()

		pe = get_payment_entry("Sales Order", so.name, bank_account="_Test Bank - _TC")
		pe.reference_no = "1"
		pe.reference_date = nowdate()
		pe.paid_from_account_currency = so.currency
		pe.paid_to_account_currency = so.currency
		pe.source_exchange_rate = 1
		pe.target_exchange_rate = 1
		pe.paid_amount = so.grand_total
		pe.save(ignore_permissions=True)
		pe.submit()

		so_doc = frappe.get_doc("Sales Order", so.name)

		self.assertRaises(frappe.LinkExistsError, so_doc.cancel)

	@ERPNextTestSuite.change_settings(
		"Accounts Settings", {"unlink_advance_payment_on_cancelation_of_order": 1}
	)
	def test_advance_paid_reset_on_sales_order_cancel(self):
		from erpnext.accounts.doctype.payment_entry.test_payment_entry import get_payment_entry

		so = make_sales_order()

		pe = get_payment_entry("Sales Order", so.name, bank_account="_Test Bank - _TC")
		pe.reference_no = "1"
		pe.reference_date = nowdate()
		pe.paid_amount = so.grand_total
		pe.save(ignore_permissions=True)
		pe.submit()

		so.reload()
		self.assertEqual(so.advance_paid, so.base_grand_total)
		so.cancel()

		so.reload()
		self.assertEqual(so.advance_paid, 0)
		self.assertEqual(so.advance_payment_status, "Not Requested")

	@ERPNextTestSuite.change_settings(
		"Accounts Settings", {"unlink_advance_payment_on_cancelation_of_order": 1}
	)
	def test_closed_sales_order_with_advance_cannot_be_cancelled(self):
		from erpnext.accounts.doctype.payment_entry.test_payment_entry import get_payment_entry

		so = make_sales_order()

		pe = get_payment_entry("Sales Order", so.name, bank_account="_Test Bank - _TC")
		pe.reference_no = "1"
		pe.reference_date = nowdate()
		pe.paid_amount = so.grand_total
		pe.save(ignore_permissions=True)
		pe.submit()

		so.reload()
		so.update_status("Closed")
		self.assertRaises(frappe.ValidationError, so.cancel)

	@ERPNextTestSuite.change_settings(
		"Accounts Settings", {"unlink_advance_payment_on_cancelation_of_order": 1}
	)
	def test_advance_paid_upon_payment_cancellation(self):
		from erpnext.accounts.doctype.payment_entry.test_payment_entry import get_payment_entry

		so = make_sales_order()

		pe = get_payment_entry("Sales Order", so.name, bank_account="_Test Bank - _TC")
		pe.reference_no = "1"
		pe.reference_date = nowdate()
		pe.paid_from_account_currency = so.currency
		pe.paid_to_account_currency = so.currency
		pe.source_exchange_rate = 1
		pe.target_exchange_rate = 1
		pe.paid_amount = so.grand_total
		pe.save(ignore_permissions=True)
		pe.submit()
		so.reload()

		self.assertEqual(so.advance_paid, so.base_grand_total)

		# cancel advance payment
		pe.reload()
		pe.cancel()

		so.reload()
		self.assertEqual(so.advance_paid, 0)

	def test_cancel_sales_order_after_cancel_payment_entry(self):
		from erpnext.accounts.doctype.payment_entry.test_payment_entry import get_payment_entry

		# make a sales order
		so = make_sales_order()

		# disable unlinking of payment entry
		frappe.db.set_single_value("Accounts Settings", "unlink_advance_payment_on_cancelation_of_order", 0)

		# create a payment entry against sales order
		pe = get_payment_entry("Sales Order", so.name, bank_account="_Test Bank - _TC")
		pe.reference_no = "1"
		pe.reference_date = nowdate()
		pe.paid_from_account_currency = so.currency
		pe.paid_to_account_currency = so.currency
		pe.source_exchange_rate = 1
		pe.target_exchange_rate = 1
		pe.paid_amount = so.grand_total
		pe.save(ignore_permissions=True)
		pe.submit()

		# Cancel payment entry
		po_doc = frappe.get_doc("Payment Entry", pe.name)
		po_doc.cancel()

		# Cancel sales order
		try:
			so_doc = frappe.get_doc("Sales Order", so.name)
			so_doc.cancel()
		except Exception:
			self.fail("Can not cancel sales order with linked cancelled payment entry")

	def test_work_order_pop_up_from_sales_order(self):
		"Test `get_work_order_items` in Sales Order picks the right BOM for items to manufacture."

		from erpnext.controllers.item_variant import create_variant
		from erpnext.manufacturing.doctype.production_plan.test_production_plan import make_bom
		from erpnext.selling.doctype.sales_order.sales_order import get_work_order_items

		make_item(  # template item
			"Test-WO-Tshirt",
			{
				"has_variants": 1,
				"variant_based_on": "Item Attribute",
				"attributes": [{"attribute": "Test Colour"}],
			},
		)
		make_item("Test-RM-Cotton")  # RM for BOM

		for colour in (
			"Red",
			"Green",
		):
			variant = create_variant("Test-WO-Tshirt", {"Test Colour": colour})
			variant.save()

		template_bom = make_bom(item="Test-WO-Tshirt", rate=100, raw_materials=["Test-RM-Cotton"])
		red_var_bom = make_bom(item="Test-WO-Tshirt-R", rate=100, raw_materials=["Test-RM-Cotton"])

		so = make_sales_order(
			**{
				"item_list": [
					{
						"item_code": "Test-WO-Tshirt-R",
						"qty": 1,
						"rate": 1000,
						"warehouse": "_Test Warehouse - _TC",
					},
					{
						"item_code": "Test-WO-Tshirt-G",
						"qty": 1,
						"rate": 1000,
						"warehouse": "_Test Warehouse - _TC",
					},
				]
			}
		)
		wo_items = get_work_order_items(so.name)

		self.assertEqual(wo_items[0].get("item_code"), "Test-WO-Tshirt-R")
		self.assertEqual(wo_items[0].get("bom"), red_var_bom.name)

		# Must pick Template Item BOM for Test-WO-Tshirt-G as it has no BOM
		self.assertEqual(wo_items[1].get("item_code"), "Test-WO-Tshirt-G")
		self.assertEqual(wo_items[1].get("bom"), template_bom.name)

	def test_request_for_raw_materials(self):
		from erpnext.selling.doctype.sales_order.sales_order import get_work_order_items

		item = make_item(
			"_Test Finished Item",
			{
				"is_stock_item": 1,
				"maintain_stock": 1,
				"valuation_rate": 500,
				"item_defaults": [{"default_warehouse": "_Test Warehouse - _TC", "company": "_Test Company"}],
			},
		)
		make_item(
			"_Test Raw Item A",
			{
				"maintain_stock": 1,
				"valuation_rate": 100,
				"item_defaults": [{"default_warehouse": "_Test Warehouse - _TC", "company": "_Test Company"}],
			},
		)
		make_item(
			"_Test Raw Item B",
			{
				"maintain_stock": 1,
				"valuation_rate": 200,
				"item_defaults": [{"default_warehouse": "_Test Warehouse - _TC", "company": "_Test Company"}],
			},
		)
		from erpnext.manufacturing.doctype.production_plan.test_production_plan import make_bom

		make_bom(item=item.item_code, rate=1000, raw_materials=["_Test Raw Item A", "_Test Raw Item B"])

		so = make_sales_order(**{"item_list": [{"item_code": item.item_code, "qty": 1, "rate": 1000}]})
		so.submit()
		mr_dict = frappe._dict()
		items = get_work_order_items(so.name, 1)
		mr_dict["items"] = items
		mr_dict["include_exploded_items"] = 0
		mr_dict["ignore_existing_ordered_qty"] = 1
		make_raw_material_request(mr_dict, so.company, so.name)
		mr = frappe.get_all("Material Request", fields=["name"], order_by="creation desc", limit=1)[0]
		mr_doc = frappe.get_doc("Material Request", mr.get("name"))
		self.assertEqual(mr_doc.items[0].sales_order, so.name)

	def test_request_for_raw_materials_keeps_planned_uom(self):
		from erpnext.manufacturing.doctype.production_plan.test_production_plan import make_bom
		from erpnext.selling.doctype.sales_order.sales_order import get_work_order_items

		frappe.db.set_value("UOM", "Box", "must_be_whole_number", 0)
		frappe.db.set_value("UOM", "Nos", "must_be_whole_number", 1)
		rm_item = make_item(
			"_Test SO Fraction Box RM",
			{
				"is_stock_item": 1,
				"stock_uom": "Nos",
				"purchase_uom": "Box",
				"uoms": [{"uom": "Nos", "conversion_factor": 1}, {"uom": "Box", "conversion_factor": 12}],
			},
		).name
		fg_item = make_item("_Test SO Fraction Box FG", {"is_stock_item": 1}).name
		make_bom(item=fg_item, raw_materials=[rm_item], rm_qty=13, currency="INR")

		so = make_sales_order(item_list=[{"item_code": fg_item, "qty": 1, "rate": 1000}])
		so.submit()
		mr_dict = frappe._dict(
			items=get_work_order_items(so.name, 1), include_exploded_items=0, ignore_existing_ordered_qty=1
		)
		mr = make_raw_material_request(mr_dict, so.company, so.name)

		self.assertEqual((mr.items[0].qty, mr.items[0].uom, mr.items[0].stock_qty), (13, "Nos", 13))

	def test_so_optional_blanket_order(self):
		"""
		Expected result: Blanket order Ordered Quantity should only be affected on Sales Order with against_blanket_order = 1.
		Second Sales Order should not add on to Blanket Orders Ordered Quantity.
		"""

		make_blanket_order(blanket_order_type="Selling", quantity=10, rate=10)

		so = make_sales_order(item_code="_Test Item", qty=5, against_blanket_order=1)
		so_doc = frappe.get_doc("Sales Order", so.get("name"))
		# To test if the SO has a Blanket Order
		self.assertTrue(so_doc.items[0].blanket_order)

		so = make_sales_order(item_code="_Test Item", qty=5, against_blanket_order=0)
		so_doc = frappe.get_doc("Sales Order", so.get("name"))
		# To test if the SO does NOT have a Blanket Order
		self.assertEqual(so_doc.items[0].blanket_order, None)

	def test_so_cancellation_when_si_drafted(self):
		"""
		Test to check if Sales Order gets cancelled if Sales Invoice is in Draft state
		Expected result: sales order should not get cancelled
		"""
		so = make_sales_order()
		so.submit()
		si = make_sales_invoice(so.name)
		si.save()

		self.assertRaises(frappe.ValidationError, so.cancel)

	def test_so_cancellation_after_si_submission(self):
		"""
		Test to check if Sales Order gets cancelled when linked Sales Invoice has been Submitted
		Expected result: Sales Order should not get cancelled
		"""
		so = make_sales_order()
		so.submit()
		si = make_sales_invoice(so.name)
		si.submit()

		so.load_from_db()
		self.assertRaises(frappe.LinkExistsError, so.cancel)

	def test_so_cancellation_after_dn_submission(self):
		"""
		Test to check if Sales Order gets cancelled when linked Delivery Note has been Submitted
		Expected result: Sales Order should not get cancelled
		"""
		so = make_sales_order()
		so.submit()
		dn = make_delivery_note(so.name)
		dn.submit()

		so.load_from_db()
		self.assertRaises(frappe.LinkExistsError, so.cancel)

	def test_so_cancellation_after_maintenance_schedule_submission(self):
		"""
		Expected result: Sales Order should not get cancelled
		"""
		so = make_sales_order()
		so.submit()
		ms = make_maintenance_schedule()
		ms.items[0].sales_order = so.name
		ms.submit()

		so.load_from_db()
		self.assertRaises(frappe.LinkExistsError, so.cancel)

	def test_so_cancellation_after_maintenance_visit_submission(self):
		"""
		Expected result: Sales Order should not get cancelled
		"""
		so = make_sales_order()
		so.submit()
		mv = make_maintenance_visit()
		mv.purposes[0].prevdoc_doctype = "Sales Order"
		mv.purposes[0].prevdoc_docname = so.name
		mv.submit()

		so.load_from_db()
		self.assertRaises(frappe.LinkExistsError, so.cancel)

	def test_so_cancellation_after_work_order_submission(self):
		"""
		Expected result: Sales Order should not get cancelled
		"""
		from erpnext.manufacturing.doctype.work_order.test_work_order import make_wo_order_test_record

		so = make_sales_order(item_code="_Test FG Item", qty=10)
		so.submit()
		make_wo_order_test_record(sales_order=so.name)

		so.load_from_db()
		self.assertRaises(frappe.LinkExistsError, so.cancel)

	@ERPNextTestSuite.change_settings("Accounts Settings", {"automatically_fetch_payment_terms": 1})
	def test_payment_terms_are_fetched_when_creating_sales_invoice(self):
		from erpnext.accounts.doctype.payment_entry.test_payment_entry import (
			create_payment_terms_template,
			get_payment_entry,
		)
		from erpnext.accounts.doctype.sales_invoice.test_sales_invoice import create_sales_invoice

		so = make_sales_order(uom="_Test UOM", do_not_save=1)
		create_payment_terms_template()
		so.payment_terms_template = "Test Receivable Template"
		so.submit()

		pe = get_payment_entry("Sales Order", so.name, party_amount=400)
		pe.reference_no = "1"
		pe.reference_date = nowdate()
		pe.submit()

		si = create_sales_invoice(qty=10, uom="_Test UOM", do_not_save=1)
		si.items[0].sales_order = so.name
		si.items[0].so_detail = so.items[0].name
		si.insert()

		self.assertEqual(so.payment_terms_template, si.payment_terms_template)
		compare_payment_schedules(self, so, si)
		self.assertFalse(any(term.paid_amount for term in si.payment_schedule))

	def test_zero_amount_sales_order_billing_status(self):
		from erpnext.accounts.doctype.sales_invoice.test_sales_invoice import create_sales_invoice

		so = make_sales_order(uom="_Test UOM", do_not_save=1)
		so.items[0].rate = so.items[0].price_list_rate = 0
		so.save()
		so.submit()

		self.assertEqual(so.net_total, 0)
		self.assertEqual(so.billing_status, "Not Billed")

		si = create_sales_invoice(qty=10, uom="_Test UOM", do_not_save=1)
		si.price_list = "_Test Price List"
		# a rate of 0 entered with no discount is kept, not replaced by the price list rate
		si.items[0].rate = 0
		si.items[0].sales_order = so.name
		si.items[0].so_detail = so.items[0].name
		si.save()
		si.submit()

		self.assertEqual(si.net_total, 0)
		so.load_from_db()
		self.assertEqual(so.billing_status, "Fully Billed")

	def test_so_billing_status_with_crnote_against_sales_return(self):
		"""
		| Step | Document creation                    |                               |
		|------+--------------------------------------+-------------------------------|
		|    1 | SO -> DN -> SI                       | SO Fully Billed and Completed |
		|    2 | DN -> Sales Return(Partial)          | SO 50% Delivered, 100% billed |
		|    3 | Sales Return(Partial) -> Credit Note | SO 50% Delivered, 50% billed  |

		"""
		from erpnext.accounts.doctype.sales_invoice.test_sales_invoice import create_sales_invoice

		so = make_sales_order(uom="_Test UOM", do_not_save=1)
		so.save()
		so.submit()

		self.assertEqual(so.billing_status, "Not Billed")

		dn1 = make_delivery_note(so.name)
		dn1.taxes_and_charges = ""
		dn1.taxes.clear()
		dn1.save().submit()

		si = create_sales_invoice(qty=10, uom="_Test UOM", do_not_save=1)
		si.items[0].sales_order = so.name
		si.items[0].so_detail = so.items[0].name
		si.items[0].delivery_note = dn1.name
		si.items[0].dn_detail = dn1.items[0].name
		si.save()
		si.submit()

		so.reload()
		self.assertEqual(so.billing_status, "Fully Billed")
		self.assertEqual(so.status, "Completed")

		from erpnext.stock.doctype.delivery_note.test_delivery_note import create_delivery_note

		dn1.reload()
		dn_ret = create_delivery_note(is_return=1, return_against=dn1.name, qty=-5, do_not_submit=True)
		dn_ret.items[0].against_sales_order = so.name
		dn_ret.items[0].so_detail = so.items[0].name
		dn_ret.submit()

		so.reload()
		self.assertEqual(so.per_billed, 100)
		self.assertEqual(so.per_delivered, 50)

		cr_note = create_sales_invoice(is_return=1, qty=-1, uom="_Test UOM", do_not_submit=True)
		cr_note.items[0].qty = -5
		cr_note.items[0].sales_order = so.name
		cr_note.items[0].so_detail = so.items[0].name
		cr_note.items[0].delivery_note = dn_ret.name
		cr_note.items[0].dn_detail = dn_ret.items[0].name
		cr_note.update_billed_amount_in_sales_order = True
		cr_note.submit()

		so.reload()
		self.assertEqual(so.per_billed, 50)
		self.assertEqual(so.per_delivered, 50)

	def test_so_back_updated_from_wo_via_mr(self):
		"SO -> MR (Manufacture) -> WO. Test if WO Qty is updated in SO."
		from erpnext.manufacturing.doctype.work_order.mapper import (
			make_stock_entry as make_se_from_wo,
		)
		from erpnext.stock.doctype.material_request.material_request import raise_work_orders

		so = make_sales_order(item_list=[{"item_code": "_Test FG Item", "qty": 2, "rate": 100}])

		mr = make_material_request(so.name)
		mr.material_request_type = "Manufacture"
		mr.schedule_date = today()
		mr.submit()

		# WO from MR
		wo_name = raise_work_orders(mr.name, mr.company)[0]
		wo = frappe.get_doc("Work Order", wo_name)
		wo.wip_warehouse = "Work In Progress - _TC"
		wo.skip_transfer = True

		self.assertEqual(wo.sales_order, so.name)
		self.assertEqual(wo.sales_order_item, so.items[0].name)

		wo.submit()
		make_stock_entry(
			item_code="_Test Item",
			target="_Test Warehouse - _TC",
			qty=4,
			basic_rate=100,  # Stock RM
		)
		make_stock_entry(
			item_code="_Test Item Home Desktop 100",  # Stock RM
			target="_Test Warehouse - _TC",
			qty=4,
			basic_rate=100,
		)

		se = frappe.get_doc(make_se_from_wo(wo.name, "Manufacture", 2))
		se.submit()  # Finish WO

		mr.reload()
		wo.reload()
		so.reload()
		self.assertEqual(so.items[0].work_order_qty, wo.produced_qty)
		self.assertEqual(mr.status, "Ordered")

	def test_sales_order_with_shipping_rule(self):
		from erpnext.accounts.doctype.shipping_rule.test_shipping_rule import create_shipping_rule

		shipping_rule = create_shipping_rule(
			shipping_rule_type="Selling", shipping_rule_name="Shipping Rule - Sales Invoice Test"
		)
		sales_order = make_sales_order(do_not_save=True)
		sales_order.shipping_rule = shipping_rule.name

		sales_order.items[0].qty = 1
		sales_order.save()
		self.assertEqual(sales_order.taxes[0].tax_amount, 50)

		sales_order.items[0].qty = 2
		sales_order.save()
		self.assertEqual(sales_order.taxes[0].tax_amount, 100)

		sales_order.items[0].qty = 3
		sales_order.save()
		self.assertEqual(sales_order.taxes[0].tax_amount, 200)

		sales_order.items[0].qty = 21
		sales_order.save()
		self.assertEqual(sales_order.taxes[0].tax_amount, 0)

	def test_sales_order_with_shipping_rule_without_cost_center(self):
		from erpnext import get_default_cost_center

		shipping_rule = frappe.get_doc(
			{
				"doctype": "Shipping Rule",
				"label": "Shipping Rule Without Cost Center - Sales Order Test",
				"shipping_rule_type": "Selling",
				"company": "_Test Company",
				"account": "_Test Account Shipping Charges - _TC",
				"calculate_based_on": "Fixed",
				"shipping_amount": 50,
			}
		).insert()
		sales_order = make_sales_order(do_not_save=True)
		sales_order.shipping_rule = shipping_rule.name
		company_cost_center = get_default_cost_center(sales_order.company)

		shipping_rule.apply(sales_order)
		self.assertEqual(len(sales_order.taxes), 1)
		self.assertIsNone(sales_order.taxes[0].cost_center)

		for cost_center in (None, "", company_cost_center):
			sales_order.taxes[0].cost_center = cost_center
			shipping_rule.apply(sales_order)
			self.assertEqual(len(sales_order.taxes), 1)
			self.assertEqual(sales_order.taxes[0].cost_center, cost_center)

		sales_order.taxes[0].cost_center = ""
		sales_order.save()
		sales_order.reload()
		shipping_rule.apply(sales_order)
		self.assertEqual(len(sales_order.taxes), 1)
		self.assertEqual(sales_order.taxes[0].cost_center, "")

	def test_sales_order_partial_advance_payment(self):
		from erpnext.accounts.doctype.payment_entry.test_payment_entry import (
			create_payment_entry,
			get_payment_entry,
		)
		from erpnext.selling.doctype.customer.test_customer import get_customer_dict

		# Make a customer
		customer = get_customer_dict("QA Logistics")
		frappe.get_doc(customer).insert()

		# Make a Sales Order
		so = make_sales_order(
			customer="QA Logistics",
			item_list=[
				{"item_code": "_Test Item", "qty": 1, "rate": 200},
				{"item_code": "_Test Item 2", "qty": 1, "rate": 300},
			],
		)

		# Create a advance payment against that Sales Order
		pe = get_payment_entry("Sales Order", so.name, bank_account="_Test Bank - _TC")
		pe.reference_no = "1"
		pe.reference_date = nowdate()
		pe.paid_from_account_currency = so.currency
		pe.paid_to_account_currency = so.currency
		pe.source_exchange_rate = 1
		pe.target_exchange_rate = 1
		pe.paid_amount = so.grand_total
		pe.save(ignore_permissions=True)
		pe.submit()

		# Make standalone advance payment entry
		create_payment_entry(
			payment_type="Receive",
			party_type="Customer",
			party="QA Logistics",
			paid_from="Debtors - _TC",
			paid_to="_Test Bank - _TC",
			save=1,
			submit=1,
		)

		si = make_sales_invoice(so.name)

		item = si.get("items")[1]
		si.remove(item)

		si.allocate_advances_automatically = 1
		si.save()

		self.assertEqual(len(si.get("advances")), 1)
		self.assertEqual(si.get("advances")[0].allocated_amount, 200)
		self.assertEqual(si.get("advances")[0].reference_name, pe.name)

		si.submit()
		pe.load_from_db()

		self.assertEqual(pe.references[0].reference_name, so.name)
		self.assertEqual(pe.references[0].allocated_amount, 300)
		self.assertEqual(pe.references[1].reference_name, si.name)
		self.assertEqual(pe.references[1].allocated_amount, 200)

	def test_delivered_item_material_request(self):
		"SO -> MR (Manufacture) -> WO. Test if WO Qty is updated in SO."

		so = make_sales_order(
			item_list=[
				{"item_code": "_Test FG Item", "qty": 10, "rate": 100, "warehouse": "Work In Progress - _TC"}
			]
		)

		make_stock_entry(item_code="_Test FG Item", target="Work In Progress - _TC", qty=4, basic_rate=100)

		dn = make_delivery_note(so.name)
		dn.items[0].qty = 4
		dn.submit()

		so.load_from_db()
		self.assertEqual(so.items[0].delivered_qty, 4)

		mr = make_material_request(so.name)
		mr.material_request_type = "Purchase"
		mr.schedule_date = today()
		mr.save()

		self.assertEqual(mr.items[0].qty, 6)

	def test_packed_items_for_partial_sales_order(self):
		# test Update Items with product bundle
		for product_bundle in [
			"_Test Product Bundle Item Partial 1",
			"_Test Product Bundle Item Partial 2",
		]:
			if not frappe.db.exists("Item", product_bundle):
				bundle_item = make_item(product_bundle, {"is_stock_item": 0})
				bundle_item.append(
					"item_defaults",
					{"company": "_Test Company", "default_warehouse": "_Test Warehouse - _TC"},
				)
				bundle_item.save(ignore_permissions=True)

		for product_bundle in ["_Packed Item Partial 1", "_Packed Item Partial 2"]:
			if not frappe.db.exists("Item", product_bundle):
				make_item(product_bundle, {"is_stock_item": 1, "stock_uom": "Nos"})

			make_stock_entry(item=product_bundle, target="_Test Warehouse - _TC", qty=2, rate=10)

		make_product_bundle("_Test Product Bundle Item Partial 1", ["_Packed Item Partial 1"], 1)

		make_product_bundle("_Test Product Bundle Item Partial 2", ["_Packed Item Partial 2"], 1)

		so = make_sales_order(
			item_code="_Test Product Bundle Item Partial 1",
			warehouse="_Test Warehouse - _TC",
			qty=1,
			uom="Nos",
			stock_uom="Nos",
			conversion_factor=1,
			transaction_date=nowdate(),
			delivery_note=nowdate(),
			do_not_submit=1,
		)

		so.append(
			"items",
			{
				"item_code": "_Test Product Bundle Item Partial 2",
				"warehouse": "_Test Warehouse - _TC",
				"qty": 1,
				"uom": "Nos",
				"stock_uom": "Nos",
				"conversion_factor": 1,
				"delivery_note": nowdate(),
			},
		)

		so.save()
		so.submit()

		dn = make_delivery_note(so.name)
		dn.remove(dn.items[1])
		dn.save()
		dn.submit()

		self.assertEqual(len(dn.items), 1)
		self.assertEqual(len(dn.packed_items), 1)
		self.assertEqual(dn.items[0].item_code, "_Test Product Bundle Item Partial 1")

		so.load_from_db()

		dn = make_delivery_note(so.name)
		dn.save()

		self.assertEqual(len(dn.items), 1)
		self.assertEqual(len(dn.packed_items), 1)
		self.assertEqual(dn.items[0].item_code, "_Test Product Bundle Item Partial 2")

	@ERPNextTestSuite.change_settings("Selling Settings", {"editable_bundle_item_rates": 1})
	def test_expired_rate_for_packed_item(self):
		bundle = "_Test Product Bundle 1"
		packed_item = "_Packed Item 1"

		# test Update Items with product bundle
		for product_bundle in [bundle]:
			if not frappe.db.exists("Item", product_bundle):
				bundle_item = make_item(product_bundle, {"is_stock_item": 0})
				bundle_item.append(
					"item_defaults",
					{"company": "_Test Company", "default_warehouse": "_Test Warehouse - _TC"},
				)
				bundle_item.save(ignore_permissions=True)

		for product_bundle in [packed_item]:
			if not frappe.db.exists("Item", product_bundle):
				make_item(product_bundle, {"is_stock_item": 0, "stock_uom": "Nos"})

		make_product_bundle(bundle, [packed_item], 1)

		for scenario in [
			{"valid_upto": add_days(nowdate(), -1), "expected_rate": 0.0},
			{"valid_upto": add_days(nowdate(), 1), "expected_rate": 111.0},
		]:
			with self.subTest(scenario=scenario):
				item_price = frappe.get_doc(
					{
						"doctype": "Item Price",
						"item_code": packed_item,
						"selling": 1,
						"price_list": "_Test Price List",
						"valid_from": add_days(nowdate(), -1),
						"valid_upto": scenario.get("valid_upto"),
						"price_list_rate": 111,
					}
				).save()

				so = frappe.new_doc("Sales Order")
				so.transaction_date = nowdate()
				so.delivery_date = nowdate()
				so.set_warehouse = ""
				so.company = "_Test Company"
				so.customer = "_Test Customer"
				so.currency = "INR"
				so.selling_price_list = "_Test Price List"
				so.append("items", {"item_code": bundle, "qty": 1})
				so.save()
				item_price.delete()

				self.assertEqual(len(so.items), 1)
				self.assertEqual(len(so.packed_items), 1)
				self.assertEqual(so.items[0].item_code, bundle)
				self.assertEqual(so.packed_items[0].item_code, packed_item)
				self.assertEqual(so.items[0].rate, scenario.get("expected_rate"))
				self.assertEqual(so.packed_items[0].rate, scenario.get("expected_rate"))

	def test_sales_order_advance_payment_status(self):
		from erpnext.accounts.doctype.payment_entry.test_payment_entry import get_payment_entry
		from erpnext.accounts.doctype.payment_request.payment_request import make_payment_request
		from erpnext.accounts.doctype.payment_request.test_payment_request import get_company_bank_account

		# Flow progressing to SI with payment entries "moved" from SO to SI
		so = make_sales_order(qty=1, rate=100, do_not_submit=True)
		# no-op; for optical consistency with how a webshop SO would look like
		so.order_type = "Shopping Cart"
		so.submit()
		self.assertEqual(frappe.db.get_value(so.doctype, so.name, "advance_payment_status"), "Not Requested")

		pr = make_payment_request(
			dt=so.doctype,
			dn=so.name,
			bank_account=get_company_bank_account(),
			make_sales_invoice=True,
			submit_doc=True,
			return_doc=True,
			mute_email=True,
		)
		self.assertEqual(frappe.db.get_value(so.doctype, so.name, "advance_payment_status"), "Requested")

		pe = pr.set_as_paid()
		pr.reload()  # status updated
		pe.reload()  # references moved to Sales Invoice
		self.assertEqual(pr.status, "Paid")
		self.assertEqual(pe.references[0].reference_doctype, "Sales Invoice")
		self.assertEqual(frappe.db.get_value(so.doctype, so.name, "advance_payment_status"), "Fully Paid")

		pe.cancel()
		pr.reload()
		self.assertEqual(pr.status, "Requested")
		so.reload()  # reload
		self.assertEqual(frappe.db.get_value(so.doctype, so.name, "advance_payment_status"), "Requested")

		pr.cancel()
		self.assertEqual(
			frappe.db.get_value(so.doctype, so.name, "advance_payment_status"), "Not Requested"
		)  # TODO: this might be a bug; handover has happened

		# Flow NOT progressing to SI with payment entries NOT "moved"
		so = make_sales_order(qty=1, rate=100)
		self.assertEqual(frappe.db.get_value(so.doctype, so.name, "advance_payment_status"), "Not Requested")

		pr = make_payment_request(
			dt=so.doctype,
			dn=so.name,
			bank_account=get_company_bank_account(),
			submit_doc=True,
			return_doc=True,
			mute_email=True,
		)
		self.assertEqual(frappe.db.get_value(so.doctype, so.name, "advance_payment_status"), "Requested")

		pe = get_payment_entry(so.doctype, so.name).save().submit()
		self.assertEqual(frappe.db.get_value(so.doctype, so.name, "advance_payment_status"), "Fully Paid")

		pe.reload()
		pe.cancel()
		self.assertEqual(
			frappe.db.get_value(so.doctype, so.name, "advance_payment_status"), "Requested"
		)  # here: reset

		pr.reload()
		pr.cancel()
		self.assertEqual(
			frappe.db.get_value(so.doctype, so.name, "advance_payment_status"), "Not Requested"
		)  # here: reset

	def test_invoice_cancellation_retains_advance_payment_request(self):
		from erpnext.accounts.doctype.payment_request.test_payment_request import get_company_bank_account

		frappe.db.set_single_value("Accounts Settings", "unlink_payment_on_cancellation_of_invoice", 1)
		company = frappe.get_doc("Company", "_Test Company")
		company.book_advance_payments_in_separate_party_account = 0
		company.save()
		so = make_sales_order(qty=1, rate=100)
		pr = make_payment_request(
			dt=so.doctype,
			dn=so.name,
			bank_account=get_company_bank_account(),
			submit_doc=True,
			return_doc=True,
			mute_email=True,
		)
		pe = pr.set_as_paid()
		si = make_sales_invoice(so.name)
		si.allocate_advances_automatically = 1
		si.save()
		si.submit()
		pe.reload()
		self.assertTrue(
			any(r.reference_name == si.name and r.payment_request == pr.name for r in pe.references)
		)
		payment_gl = frappe.get_all(
			"GL Entry",
			filters={"voucher_type": "Payment Entry", "voucher_no": pe.name, "is_cancelled": 0},
			fields=["account", "debit", "credit"],
			order_by="account, name",
		)
		self.assertTrue(payment_gl)
		payment_ledger_amount = sum(
			r.amount
			for r in frappe.get_all(
				"Payment Ledger Entry",
				filters={
					"voucher_type": "Payment Entry",
					"voucher_no": pe.name,
					"docstatus": 1,
					"delinked": 0,
				},
				fields=["amount"],
			)
		)
		self.assertNotEqual(payment_ledger_amount, 0)
		advance_ledger_before = frappe.get_all(
			"Advance Payment Ledger Entry",
			filters={"voucher_type": "Payment Entry", "voucher_no": pe.name, "docstatus": 1},
			fields=["against_voucher_type", "against_voucher_no", "amount", "base_amount", "delinked"],
		)
		self.assertEqual(len(advance_ledger_before), 1)
		self.assertEqual(advance_ledger_before[0].amount, -100)
		self.assertEqual(advance_ledger_before[0].against_voucher_no, so.name)

		si.cancel()
		pr.reload()
		pe.reload()
		self.assertEqual((pr.status, pr.outstanding_amount, pe.docstatus), ("Paid", 0, 1))
		self.assertEqual(
			frappe.get_all(
				"GL Entry",
				filters={"voucher_type": "Payment Entry", "voucher_no": pe.name, "is_cancelled": 0},
				fields=["account", "debit", "credit"],
				order_by="account, name",
			),
			payment_gl,
		)
		self.assertEqual(
			sum(
				r.amount
				for r in frappe.get_all(
					"Payment Ledger Entry",
					filters={
						"voucher_type": "Payment Entry",
						"voucher_no": pe.name,
						"docstatus": 1,
						"delinked": 0,
					},
					fields=["amount"],
				)
			),
			payment_ledger_amount,
		)
		advance_ledger_after = frappe.get_all(
			"Advance Payment Ledger Entry",
			filters={"voucher_type": "Payment Entry", "voucher_no": pe.name, "docstatus": 1},
			fields=["against_voucher_type", "against_voucher_no", "amount", "base_amount", "delinked"],
		)
		self.assertEqual(advance_ledger_after, advance_ledger_before)
		self.assertEqual(sum(r.allocated_amount for r in pe.references if r.reference_name == so.name), 100)
		self.assertTrue(
			all(
				r.total_amount and r.outstanding_amount and r.account
				for r in pe.references
				if r.reference_name == so.name
			)
		)
		with self.assertRaises(frappe.ValidationError):
			pr.create_payment_entry()
		replacement_invoice = make_sales_invoice(so.name)
		replacement_invoice.allocate_advances_automatically = 1
		replacement_invoice.save()
		replacement_invoice.submit()
		pr.reload()
		self.assertEqual((pr.status, pr.outstanding_amount), ("Paid", 0))
		replacement_invoice.cancel()

		pe.reload()
		pe.cancel()
		pr.reload()
		self.assertEqual((pr.status, pr.outstanding_amount), ("Requested", 100))
		gl_by_account = {}
		for row in frappe.get_all(
			"GL Entry",
			filters={"voucher_type": "Payment Entry", "voucher_no": pe.name},
			fields=["account", "debit", "credit"],
		):
			gl_by_account[row.account] = gl_by_account.get(row.account, 0) + row.debit - row.credit
		self.assertTrue(gl_by_account)
		self.assertTrue(all(amount == 0 for amount in gl_by_account.values()))
		self.assertEqual(
			sum(
				r.amount
				for r in frappe.get_all(
					"Payment Ledger Entry",
					filters={"voucher_type": "Payment Entry", "voucher_no": pe.name},
					fields=["amount"],
				)
			),
			0,
		)
		self.assertFalse(
			frappe.get_all(
				"Advance Payment Ledger Entry",
				filters={
					"voucher_type": "Payment Entry",
					"voucher_no": pe.name,
					"docstatus": 1,
					"delinked": 0,
				},
				limit=1,
			)
		)
		self.assertEqual(
			sum(
				r.amount
				for r in frappe.get_all(
					"Advance Payment Ledger Entry",
					filters={"voucher_type": "Payment Entry", "voucher_no": pe.name},
					fields=["amount"],
				)
			),
			0,
		)

	def test_partial_invoice_cancellation_restores_order_advance(self):
		from erpnext.accounts.doctype.payment_request.test_payment_request import get_company_bank_account

		frappe.db.set_single_value("Accounts Settings", "unlink_payment_on_cancellation_of_invoice", 1)
		so = make_sales_order(qty=2, rate=50)
		pr = make_payment_request(
			dt=so.doctype,
			dn=so.name,
			bank_account=get_company_bank_account(),
			submit_doc=True,
			return_doc=True,
			mute_email=True,
		)
		pe = pr.set_as_paid()
		si = make_sales_invoice(so.name)
		si.items[0].qty = 1
		si.allocate_advances_automatically = 1
		si.save()
		si.submit()
		pe.reload()
		self.assertEqual(sum(r.allocated_amount for r in pe.references if r.reference_name == si.name), 50)
		si.cancel()
		pe.reload()
		pr.reload()
		self.assertEqual(sum(r.allocated_amount for r in pe.references if r.reference_name == so.name), 100)
		self.assertEqual((pr.status, pr.outstanding_amount), ("Paid", 0))

	def test_pick_list_without_rejected_materials(self):
		serial_and_batch_item = make_item(
			"_Test Serial and Batch Item for Rejected Materials",
			properties={
				"has_serial_no": 1,
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "BAT-TSBIFRM-.#####",
				"serial_no_series": "SN-TSBIFRM-.#####",
			},
		).name

		serial_item = make_item(
			"_Test Serial Item for Rejected Materials",
			properties={
				"has_serial_no": 1,
				"serial_no_series": "SN-TSIFRM-.#####",
			},
		).name

		batch_item = make_item(
			"_Test Batch Item for Rejected Materials",
			properties={
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "BAT-TBIFRM-.#####",
			},
		).name

		normal_item = make_item("_Test Normal Item for Rejected Materials").name

		warehouse = "_Test Warehouse - _TC"
		rejected_warehouse = "_Test Dummy Rejected Warehouse - _TC"

		if not frappe.db.exists("Warehouse", rejected_warehouse):
			frappe.get_doc(
				{
					"doctype": "Warehouse",
					"warehouse_name": rejected_warehouse,
					"company": "_Test Company",
					"warehouse_group": "_Test Warehouse Group",
					"is_rejected_warehouse": 1,
				}
			).insert()

		se = make_stock_entry(item_code=normal_item, qty=1, to_warehouse=warehouse, do_not_submit=True)
		for item in [serial_and_batch_item, serial_item, batch_item]:
			se.append("items", {"item_code": item, "qty": 1, "t_warehouse": warehouse})

		se.save()
		se.submit()

		se = make_stock_entry(
			item_code=normal_item, qty=1, to_warehouse=rejected_warehouse, do_not_submit=True
		)
		for item in [serial_and_batch_item, serial_item, batch_item]:
			se.append("items", {"item_code": item, "qty": 1, "t_warehouse": rejected_warehouse})

		se.save()
		se.submit()

		so = make_sales_order(item_code=normal_item, qty=2, do_not_submit=True)

		for item in [serial_and_batch_item, serial_item, batch_item]:
			so.append("items", {"item_code": item, "qty": 2, "warehouse": warehouse})

		so.save()
		so.submit()

		pick_list = create_pick_list(so.name)

		pick_list.save()
		for row in pick_list.locations:
			self.assertEqual(row.qty, 1.0)
			self.assertNotEqual(row.warehouse, rejected_warehouse)
			self.assertEqual(row.warehouse, warehouse)

	def test_pick_list_for_batch(self):
		from erpnext.stock.doctype.pick_list.mapper import create_delivery_note

		batch_item = make_item(
			"_Test Batch Item for Pick LIST",
			properties={
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "BATCH-SDDTBIFRM-.#####",
			},
		).name

		warehouse = "_Test Warehouse - _TC"
		se = make_stock_entry(item_code=batch_item, qty=10, target=warehouse, use_serial_batch_fields=1)
		so = make_sales_order(item_code=batch_item, qty=10, warehouse=warehouse)
		pick_list = create_pick_list(so.name)

		pick_list.save()
		batch_no = frappe.get_all(
			"Serial and Batch Entry",
			filters={"parent": se.items[0].serial_and_batch_bundle},
			fields=["batch_no"],
		)[0].batch_no

		for row in pick_list.locations:
			self.assertEqual(row.qty, 10.0)
			self.assertEqual(row.warehouse, warehouse)
			self.assertEqual(row.batch_no, batch_no)

		pick_list.submit()

		dn = create_delivery_note(pick_list.name)
		for row in dn.items:
			self.assertEqual(row.qty, 10.0)
			self.assertEqual(row.warehouse, warehouse)
			self.assertEqual(row.batch_no, batch_no)

		dn.submit()
		dn.reload()

	def test_auto_update_price_list(self):
		item = make_item(
			"_Test Auto Update Price List Item",
		)

		frappe.db.set_single_value("Stock Settings", "auto_insert_price_list_rate_if_missing", 1)
		so = make_sales_order(
			item_code=item.name, currency="INR", qty=1, rate=100, price_list_rate=100, do_not_submit=True
		)
		so.save()

		item_price = frappe.db.get_value("Item Price", {"item_code": item.name}, "price_list_rate")
		self.assertEqual(item_price, 100)

		so = make_sales_order(
			item_code=item.name, currency="INR", qty=1, rate=200, price_list_rate=100, do_not_submit=True
		)
		so.save()

		item_price = frappe.db.get_value("Item Price", {"item_code": item.name}, "price_list_rate")
		self.assertEqual(item_price, 100)

		frappe.db.set_single_value("Stock Settings", "update_existing_price_list_rate", 1)
		so = make_sales_order(
			item_code=item.name, currency="INR", qty=1, rate=200, price_list_rate=200, do_not_submit=True
		)
		so.save()

		item_price = frappe.db.get_value("Item Price", {"item_code": item.name}, "price_list_rate")
		self.assertEqual(item_price, 200)

		frappe.db.set_single_value("Stock Settings", "update_existing_price_list_rate", 0)
		frappe.db.set_single_value("Stock Settings", "auto_insert_price_list_rate_if_missing", 0)

	def test_delivery_note_rate_on_change_of_warehouse(self):
		from erpnext.stock.doctype.warehouse.test_warehouse import create_warehouse

		item = make_item(
			"_Test Batch Item for Delivery Note Rate",
			{
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "BH-SDDTBIFRM-.#####",
			},
		)

		frappe.db.set_single_value("Stock Settings", "auto_insert_price_list_rate_if_missing", 1)
		so = make_sales_order(
			item_code=item.name, rate=27648.00, price_list_rate=27648.00, qty=1, do_not_submit=True
		)

		so.items[0].rate = 90
		so.save()
		self.assertEqual(so.items[0].discount_amount, 27558.0)
		so.submit()

		warehouse = create_warehouse("NW Warehouse FOR Rate", company=so.company)

		make_stock_entry(
			item_code=item.name,
			qty=2,
			target=warehouse,
			basic_rate=100,
			company=so.company,
			use_serial_batch_fields=1,
		)

		dn = make_delivery_note(so.name)
		dn.items[0].warehouse = warehouse
		dn.save()

		self.assertEqual(dn.items[0].rate, 90)

	def test_credit_limit_on_so_reopning(self):
		# set credit limit
		company = "_Test Company"
		customer = frappe.get_doc("Customer", "_Test Customer")
		customer.credit_limits = []
		customer.append(
			"credit_limits", {"company": company, "credit_limit": 1000, "bypass_credit_limit_check": False}
		)
		customer.save()

		so1 = make_sales_order(qty=9, rate=100, do_not_submit=True)
		so1.customer = customer.name
		so1.save().submit()

		so1.update_status("Closed")

		so2 = make_sales_order(qty=9, rate=100, do_not_submit=True)
		so2.customer = customer.name
		so2.save().submit()

		self.assertRaises(frappe.ValidationError, so1.update_status, "Draft")

	@ERPNextTestSuite.change_settings("Stock Settings", {"enable_stock_reservation": True})
	def test_warehouse_mapping_based_on_stock_reservation(self):
		warehouse = "Stores - _TC"
		warehouse_finished = "Finished Goods - _TC"

		so = frappe.new_doc("Sales Order")
		so.company = "_Test Company"
		so.customer = "_Test Customer"
		so.transaction_date = today()
		so.append(
			"items",
			{
				"item_code": "_Test Item",
				"qty": 10,
				"rate": 2000,
				"warehouse": "Stores - _TC",
				"delivery_date": today(),
			},
		)
		so.submit()

		# Create stock
		se = frappe.get_doc(
			{
				"doctype": "Stock Entry",
				"company": "_Test Company",
				"stock_entry_type": "Material Receipt",
				"posting_date": today(),
				"items": [
					{"item_code": "_Test Item", "t_warehouse": warehouse, "qty": 5},
					{"item_code": "_Test Item", "t_warehouse": warehouse_finished, "qty": 5},
				],
			}
		)
		se.submit()

		# Reserve stock on 2 different warehouses
		itm = so.items[0]
		so.create_stock_reservation_entries(
			[
				{
					"sales_order_item": itm.name,
					"item_code": itm.item_code,
					"warehouse": warehouse,
					"qty_to_reserve": 2,
				}
			]
		)
		so.create_stock_reservation_entries(
			[
				{
					"sales_order_item": itm.name,
					"item_code": itm.item_code,
					"warehouse": warehouse_finished,
					"qty_to_reserve": 3,
				}
			]
		)

		# Delivery note should auto-select warehouse based on reservation
		dn = make_delivery_note(so.name, kwargs={"for_reserved_stock": True})
		self.assertEqual(2, len(dn.items))
		self.assertEqual(dn.items[0].qty, 2)
		self.assertEqual(dn.items[0].warehouse, warehouse)
		self.assertEqual(dn.items[1].qty, 3)
		self.assertEqual(dn.items[1].warehouse, warehouse_finished)

		from erpnext.stock.doctype.warehouse.test_warehouse import create_warehouse

		warehouse = create_warehouse("Test Warehouse 1", company="_Test Company")

		make_stock_entry(
			item_code="_Test Item",
			target=warehouse,
			qty=5,
			company="_Test Company",
		)

		so = frappe.new_doc("Sales Order")
		so.reserve_stock = 1
		so.company = "_Test Company"
		so.customer = "_Test Customer"
		so.transaction_date = today()
		so.currency = "INR"
		so.append(
			"items",
			{
				"item_code": "_Test Item",
				"qty": 5,
				"rate": 2000,
				"warehouse": warehouse,
				"delivery_date": today(),
			},
		)
		so.submit()

		sres = frappe.get_all(
			"Stock Reservation Entry",
			filters={"voucher_no": so.name},
			fields=["name"],
		)

		self.assertEqual(len(sres), 1)
		sre_doc = frappe.get_doc("Stock Reservation Entry", sres[0].name)
		self.assertNotEqual(sre_doc.status, "Delivered")

		si = make_sales_invoice(so.name)
		si.update_stock = 1
		si.submit()
		sre_doc.reload()
		self.assertEqual(sre_doc.status, "Delivered")

	@ERPNextTestSuite.change_settings("Selling Settings", {"allow_zero_qty_in_sales_order": 1})
	def test_deliver_zero_qty_purchase_order(self):
		"""
		Test the flow of a Unit Price SO and DN creation against it until completion.
		Flow:
		SO Qty 0 -> Deliver +5 -> Update SO Qty +10 -> Deliver +5 -> SO is 100% delivered
		"""
		so = make_sales_order(qty=0)
		dn = make_delivery_note(so.name)

		self.assertEqual(dn.items[0].qty, 0)
		dn.items[0].qty = 5
		dn.submit()

		# Test SO impact after DN
		so.reload()
		self.assertEqual(so.items[0].delivered_qty, 5)
		self.assertFalse(so.per_delivered)
		self.assertEqual(so.status, "To Deliver and Bill")

		# Update SO Qty to final qty
		first_item_of_so = so.items[0]
		trans_item = json.dumps(
			[
				{
					"item_code": first_item_of_so.item_code,
					"rate": first_item_of_so.rate,
					"qty": 10,
					"docname": first_item_of_so.name,
				}
			]
		)
		update_child_qty_rate("Sales Order", trans_item, so.name)

		# Test: DN maps pending qty from SO
		dn2 = make_delivery_note(so.name)

		so.reload()
		self.assertEqual(so.items[0].qty, 10)
		self.assertEqual(dn2.items[0].qty, 5)

		dn2.submit()

		so.reload()
		self.assertEqual(so.items[0].delivered_qty, 10)
		self.assertEqual(so.per_delivered, 100.0)
		self.assertEqual(so.status, "To Bill")

	@ERPNextTestSuite.change_settings("Selling Settings", {"allow_zero_qty_in_sales_order": 1})
	def test_bill_zero_qty_sales_order(self):
		so = make_sales_order(qty=0)

		self.assertEqual(so.grand_total, 0)
		self.assertFalse(so.per_billed)
		self.assertEqual(so.items[0].qty, 0)
		self.assertEqual(so.items[0].rate, 100)

		si = make_sales_invoice(so.name)
		self.assertEqual(si.items[0].qty, 0)
		self.assertEqual(si.items[0].rate, 100)

		si.items[0].qty = 5
		si.submit()

		so.reload()
		self.assertEqual(so.items[0].amount, 0)
		self.assertEqual(so.items[0].billed_amt, si.grand_total)
		# SO still has qty 0, so billed % should be unset
		self.assertFalse(so.per_billed)
		self.assertEqual(so.status, "To Deliver and Bill")

	def test_item_tax_transfer_from_sales_to_purchase(self):
		item_tax = frappe.new_doc("Item Tax Template")
		item_tax.title = "Test Item Tax Template"
		item_tax.company = "_Test Company"
		item_tax.append("taxes", {"tax_type": "_Test Account Service Tax - _TC", "tax_rate": 2})
		item_tax.save()

		item_group = frappe.get_doc("Item Group", "_Test Item Group")
		item_group.append("taxes", {"item_tax_template": "Test Item Tax Template - _TC"})
		item_group.save()

		so = make_sales_order(item_code="_Test Item", qty=1, do_not_submit=1)
		so.append(
			"taxes",
			{
				"account_head": "_Test Account Service Tax - _TC",
				"charge_type": "On Net Total",
				"description": "TDS",
				"doctype": "Sales Taxes and Charges",
				"rate": 2,
			},
		)
		so.submit()

		po = make_purchase_order(so.name, selected_items=so.items)[0]
		po.supplier = "_Test Supplier"
		po.items[0].rate = 100
		po.submit()
		self.assertEqual(po.taxes[0].tax_amount, 2)

	def test_make_purchase_order_does_not_inherit_incoterm(self):
		for delivered_by_supplier in (0, 1):
			with self.subTest(delivered_by_supplier=delivered_by_supplier):
				so = make_sales_order(do_not_save=True)
				so.incoterm = "CIF"
				so.named_place = "Hamburg port"
				so.items[0].delivered_by_supplier = delivered_by_supplier
				so.items[0].supplier = "_Test Supplier"
				so.submit()

				po = make_purchase_order(so.name, selected_items=so.items)[0]

				self.assertFalse(po.incoterm)
				self.assertFalse(po.named_place)
				self.assertEqual(po.items[0].sales_order, so.name)
				self.assertEqual(po.supplier, "_Test Supplier")
				self.assertEqual(frappe.get_value("Sales Order", so.name, "incoterm"), "CIF")
				self.assertEqual(frappe.get_value("Sales Order", so.name, "named_place"), "Hamburg port")

	def test_make_purchase_order_does_not_inherit_party_fields(self):
		"""
		Customer-derived fields must not leak from a drop-ship SO into the PO.
		"""
		so_items = [
			{
				"item_code": "_Test Item",
				"warehouse": "",
				"qty": 1,
				"rate": 100,
				"delivered_by_supplier": 1,
				"supplier": "_Test Supplier",
			}
		]
		so = make_sales_order(item_list=so_items, do_not_submit=True)
		so.tax_category = "_Test Tax Category 1"
		so.language = "ar"
		so.payment_terms_template = "_Test Payment Term Template"
		so.submit()

		po = make_purchase_order(so.name, selected_items=so_items)[0]

		supplier = frappe.get_doc("Supplier", "_Test Supplier")
		self.assertEqual(po.tax_category or None, supplier.tax_category or None)
		self.assertEqual(po.language or None, supplier.language or None)
		self.assertEqual(po.payment_terms_template or None, supplier.payment_terms or None)

	def test_pending_quantity_after_update_item_during_invoice_creation(self):
		so = make_sales_order(qty=30, rate=100)

		si1 = make_sales_invoice(so.name)
		si1.get("items")[0].qty = 10
		si1.insert()
		si1.submit()

		first_item_of_so = so.get("items")[0]
		trans_item = json.dumps(
			[
				{
					"item_code": first_item_of_so.item_code,
					"rate": 1000,
					"qty": first_item_of_so.qty,
					"docname": first_item_of_so.name,
				},
			]
		)
		update_child_qty_rate("Sales Order", trans_item, so.name)

		si2 = make_sales_invoice(so.name)
		self.assertEqual(si2.items[0].qty, 20)

	@change_settings("Selling Settings", {"validate_selling_price": 1})
	def test_selling_price_validation_for_product_bundle(self):
		bundle = make_item("_Test Bundle For Selling Price Validation", {"is_stock_item": 0}).name
		component = make_item(
			"_Test Component For Selling Price Validation",
			{
				"is_stock_item": 1,
				"item_defaults": [{"company": "_Test Company", "default_warehouse": "_Test Warehouse - _TC"}],
			},
		).name
		make_stock_entry(item_code=component, target="_Test Warehouse - _TC", qty=1, basic_rate=100)
		make_product_bundle(bundle, [component])

		self.assertRaises(
			frappe.ValidationError, make_sales_order, item_code=bundle, qty=1, rate=1, do_not_submit=True
		)

	@change_settings("Selling Settings", {"validate_selling_price": 1, "editable_bundle_item_rates": 1})
	def test_selling_price_validation_for_bundle_priced_from_components(self):
		bundle = make_item("_Test Bundle Priced From Components", {"is_stock_item": 0}).name
		component = make_item("_Test Component Priced For Bundle", {"is_stock_item": 1}).name
		make_stock_entry(item_code=component, target="_Test Warehouse - _TC", qty=1, basic_rate=100)
		make_item_price(component, "Standard Selling", 400)
		make_product_bundle(bundle, [component])

		so = make_sales_order(item_code=bundle, qty=1, rate=1, do_not_submit=True)
		self.assertEqual(so.items[0].rate, 400)

	@change_settings("Selling Settings", {"validate_selling_price": 1})
	def test_selling_price_validation_for_bundle_row_version(self):
		bundle = make_item("_Test Bundle Checked From Its Version", {"is_stock_item": 0}).name
		component = make_item("_Test Component Checked From Its Version", {"is_stock_item": 1}).name
		make_stock_entry(item_code=component, target="_Test Warehouse - _TC", qty=1, basic_rate=100)
		row_version = make_bundle_version(bundle, [{"item_code": component, "qty": 1}])
		make_bundle_version(bundle, [{"item_code": component, "qty": 1}]).db_set("disabled", 1)

		so = make_sales_order(item_code=bundle, qty=1, rate=1, do_not_save=True)
		so.items[0].product_bundle = row_version.name
		self.assertRaises(frappe.ValidationError, so.insert)

	def test_product_bundle_valuation_rate_from_row_version(self):
		bundle = make_item("_Test Bundle Valued From Its Version", {"is_stock_item": 0}).name
		component = make_item("_Test Component Valued From Its Version", {"is_stock_item": 1}).name
		make_stock_entry(item_code=component, target="_Test Warehouse - _TC", qty=1, basic_rate=100)
		make_bundle_version(bundle, [{"item_code": component, "qty": 1}])
		so = make_sales_order(item_code=bundle, qty=1, rate=150, do_not_submit=True)

		make_bundle_version(bundle, [{"item_code": component, "qty": 10}])
		so.save()
		self.assertEqual(so.items[0].valuation_rate, 100)

	def test_product_bundle_valuation_rate_in_component_stock_uom(self):
		bundle = make_item("_Test Bundle Valued In Stock UOM", {"is_stock_item": 0}).name
		component = make_item(
			"_Test Component Valued In Stock UOM",
			{
				"is_stock_item": 1,
				"stock_uom": "Kg",
				"uoms": [{"uom": "Kg", "conversion_factor": 1}, {"uom": "Gram", "conversion_factor": 0.001}],
			},
		).name
		make_stock_entry(item_code=component, target="_Test Warehouse - _TC", qty=1, basic_rate=100)
		make_bundle_version(bundle, [{"item_code": component, "qty": 100, "uom": "Gram"}])

		so = make_sales_order(item_code=bundle, qty=1, rate=20, do_not_submit=True)
		self.assertEqual(so.items[0].valuation_rate, 10)

	@change_settings("Selling Settings", {"validate_selling_price": 1})
	def test_selling_price_validation_for_manufactured_item(self):
		"""
		Unit test to check the selling price validation for manufactured item, without last purchae rate in Item master.
		"""

		from erpnext.manufacturing.doctype.production_plan.test_production_plan import make_bom
		from erpnext.stock.doctype.warehouse.test_warehouse import create_warehouse

		# create a FG Item and RM Item
		rm_item = make_item(
			"_Test RM Item for SO selling validation",
			{"is_stock_item": 1, "valuation_rate": 100, "stock_uom": "Nos"},
		).name
		rm_warehouse = create_warehouse("_Test RM SPV Warehouse")
		fg_item = make_item("_Test FG Item for SO selling validation", {"is_stock_item": 1}).name
		fg_warehouse = create_warehouse("_Test FG SPV Warehouse")

		# create BOM and inward entry for RM Item
		bom_no = make_bom(item=fg_item, raw_materials=[rm_item]).name
		make_stock_entry(item_code=rm_item, target=rm_warehouse, qty=10, rate=100)

		# create a manufacture entry, so system won't update the last purchase rate in Item master.
		se = make_stock_entry(item_code=fg_item, qty=10, purpose="Manufacture", do_not_save=True)

		se.from_bom = 1
		se.use_multi_level_bom = 1
		se.bom_no = bom_no
		se.fg_completed_qty = 1
		se.from_warehouse = rm_warehouse
		se.to_warehouse = fg_warehouse

		se.get_items()
		se.save()
		se.submit()

		# check valuation of FG Item
		self.assertEqual(se.items[1].valuation_rate, 100)

		# create a SO for FG Item with selling rate than valuation rate.
		so = make_sales_order(item_code=fg_item, qty=10, rate=50, warehouse=fg_warehouse, do_not_save=1)
		self.assertRaises(frappe.ValidationError, so.save)

	@ERPNextTestSuite.change_settings(
		"Stock Settings", {"enable_stock_reservation": 1, "use_serial_batch_fields": 0}
	)
	def test_product_bundle_reservation(self):
		pb_item = make_item("Product Bundle Item", {"is_stock_item": 0})
		simple_item = make_item("Simple Item", {"is_stock_item": 1})
		sb_item = make_item(
			"Serial Batch Item",
			{
				"is_stock_item": 1,
				"has_serial_no": 1,
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "BAT-TSBIFRM-.#####",
				"serial_no_series": "SN-TSBIFRM-.#####",
			},
		)
		make_product_bundle(pb_item.name, [simple_item.name, sb_item.name])

		warehouse = "_Test Warehouse - _TC"

		make_stock_entry(
			item_code=simple_item.name,
			target=warehouse,
			qty=10,
		)

		# two different stock entries on purpose to get two batches
		make_stock_entry(
			item_code=sb_item.name,
			target=warehouse,
			qty=5,
		)
		make_stock_entry(
			item_code=sb_item.name,
			target=warehouse,
			qty=5,
		)

		so = make_sales_order(item_code=pb_item.name, do_not_submit=1)
		so.reserve_stock = 1
		for item in so.packed_items:
			item.reserve_stock = 1
		so.submit()

		from erpnext.stock.doctype.stock_reservation_entry.stock_reservation_entry import (
			get_sre_reserved_batch_nos_details,
			get_sre_reserved_qty_for_voucher_detail_no,
			get_sre_reserved_serial_nos_details,
		)

		for item in so.packed_items:
			self.assertEqual(
				get_sre_reserved_qty_for_voucher_detail_no(item.item_code, "Sales Order", so.name, item.name),
				item.qty,
			)

		sre_serial_nos = list(get_sre_reserved_serial_nos_details(sb_item.name, warehouse).keys())
		sre_batch_nos = list(get_sre_reserved_batch_nos_details(sb_item.name, warehouse).keys())

		dn = make_delivery_note(so.name, kwargs={"for_reserved_stock": True})
		dn.save()

		self.assertTrue(dn.packed_items[1].serial_and_batch_bundle)

		from erpnext.stock.serial_batch_bundle import get_batches_from_bundle, get_serial_nos

		serial_nos_in_bundle = get_serial_nos(dn.packed_items[1].serial_and_batch_bundle)
		batches_in_bundle = list(get_batches_from_bundle(dn.packed_items[1].serial_and_batch_bundle).keys())

		self.assertEqual(sre_serial_nos, serial_nos_in_bundle)
		self.assertCountEqual(sre_batch_nos, batches_in_bundle)

		dn.items[0].qty = 5
		dn.save()
		sabb_doc = frappe.get_doc("Serial and Batch Bundle", dn.packed_items[1].serial_and_batch_bundle)
		sabb_doc.entries = sabb_doc.entries[:5]
		sabb_doc.company = dn.company
		sabb_doc.save()
		dn.submit()

		serial_nos = set(sre_serial_nos) - set(get_serial_nos(sabb_doc.name))
		batch_nos = set(sre_batch_nos) - set(get_batches_from_bundle(sabb_doc.name).keys())

		dn1 = make_delivery_note(so.name, kwargs={"for_reserved_stock": True})
		dn1.save()

		self.assertTrue(dn1.packed_items[1].serial_and_batch_bundle)

		from erpnext.stock.serial_batch_bundle import get_batches_from_bundle, get_serial_nos

		serial_nos_in_bundle = set(get_serial_nos(dn1.packed_items[1].serial_and_batch_bundle))
		batches_in_bundle = set(get_batches_from_bundle(dn1.packed_items[1].serial_and_batch_bundle).keys())

		self.assertEqual(serial_nos, serial_nos_in_bundle)
		self.assertEqual(batch_nos, batches_in_bundle)

		dn.cancel()

		# test the same thing with sales invoice as well

		si = make_sales_invoice(so.name)
		si.update_stock = 1
		si.save()

		self.assertTrue(si.packed_items[1].serial_and_batch_bundle)

		from erpnext.stock.serial_batch_bundle import get_batches_from_bundle, get_serial_nos

		serial_nos_in_bundle = get_serial_nos(si.packed_items[1].serial_and_batch_bundle)
		batches_in_bundle = list(get_batches_from_bundle(si.packed_items[1].serial_and_batch_bundle).keys())

		self.assertEqual(sre_serial_nos, serial_nos_in_bundle)
		self.assertCountEqual(sre_batch_nos, batches_in_bundle)

		si.items[0].qty = 5
		si.save()
		sabb_doc = frappe.get_doc("Serial and Batch Bundle", si.packed_items[1].serial_and_batch_bundle)
		sabb_doc.entries = sabb_doc.entries[:5]
		sabb_doc.company = si.company
		sabb_doc.save()
		si.submit()

		serial_nos = set(sre_serial_nos) - set(get_serial_nos(sabb_doc.name))
		batch_nos = set(sre_batch_nos) - set(get_batches_from_bundle(sabb_doc.name).keys())

		si1 = make_delivery_note(so.name, kwargs={"for_reserved_stock": True})
		si1.save()

		self.assertTrue(si1.packed_items[1].serial_and_batch_bundle)

		from erpnext.stock.serial_batch_bundle import get_batches_from_bundle, get_serial_nos

		serial_nos_in_bundle = set(get_serial_nos(si1.packed_items[1].serial_and_batch_bundle))
		batches_in_bundle = set(get_batches_from_bundle(si1.packed_items[1].serial_and_batch_bundle).keys())

		self.assertEqual(serial_nos, serial_nos_in_bundle)
		self.assertEqual(batch_nos, batches_in_bundle)

	def test_sales_team_contribution_follows_grant_commission(self):
		"""Sales-person allocation tracks the grant-commission-eligible amount, not the gross total.

		The Item "Grant Commission" flag includes an item in both Sales Partner and Sales Person
		commission, so each sales person's allocated_amount is a share of
		amount_eligible_for_commission rather than net_total.
		"""
		previous_rates = {
			name: frappe.db.get_value("Sales Person", name, "commission_rate")
			for name in ("_Test Sales Person 1", "_Test Sales Person 2")
		}
		frappe.db.set_value("Sales Person", "_Test Sales Person 1", "commission_rate", 10)
		frappe.db.set_value("Sales Person", "_Test Sales Person 2", "commission_rate", 0)
		frappe.db.set_value("Item", "_Test Item", "grant_commission", 1)
		frappe.db.set_value("Item", "_Test FG Item", "grant_commission", 0)
		try:
			so = make_sales_order(
				do_not_save=True,
				item_list=[
					{"item_code": "_Test Item", "warehouse": "_Test Warehouse - _TC", "qty": 10, "rate": 100},
					{
						"item_code": "_Test FG Item",
						"warehouse": "_Test Warehouse - _TC",
						"qty": 10,
						"rate": 100,
					},
				],
			)
			so.append(
				"sales_team",
				{"sales_person": "_Test Sales Person 1", "allocated_percentage": 60, "commission_rate": 10},
			)
			so.append(
				"sales_team",
				{"sales_person": "_Test Sales Person 2", "allocated_percentage": 40, "commission_rate": 0},
			)
			so.save()

			self.assertEqual(so.net_total, 2000)
			self.assertEqual(so.amount_eligible_for_commission, 1000)  # only the grant_commission item

			first, second = so.sales_team
			# allocation follows the eligible amount (1000), not net_total (2000)
			self.assertEqual(first.allocated_amount, 600)
			self.assertEqual(first.incentives, 60)  # 600 * 10%
			self.assertEqual(second.allocated_amount, 400)
			self.assertEqual(second.incentives, 0)
		finally:
			for name, rate in previous_rates.items():
				frappe.db.set_value("Sales Person", name, "commission_rate", rate)
			# grant_commission defaults to 1 for both items; restore
			frappe.db.set_value("Item", "_Test Item", "grant_commission", 1)
			frappe.db.set_value("Item", "_Test FG Item", "grant_commission", 1)

	def test_sales_team_allocated_percentage_must_total_100(self):
		with self.subTest("partial allocation is rejected"):
			so = make_sales_order(do_not_save=True)
			so.append("sales_team", {"sales_person": "_Test Sales Person 1", "allocated_percentage": 60})
			self.assertRaises(frappe.ValidationError, so.save)

		with self.subTest("allocation totalling 100 is accepted"):
			so = make_sales_order(do_not_save=True)
			so.append("sales_team", {"sales_person": "_Test Sales Person 1", "allocated_percentage": 60})
			so.append("sales_team", {"sales_person": "_Test Sales Person 2", "allocated_percentage": 40})
			so.save()
			self.assertEqual(sum(d.allocated_percentage for d in so.sales_team), 100)

		with self.subTest("floating-point drift in the total is tolerated"):
			# 10.0 + 58.02 + 31.98 accumulates to 100.00000000000001 in binary floating point
			so = make_sales_order(do_not_save=True)
			for sales_person, percentage in (
				("_Test Sales Person", 10.0),
				("_Test Sales Person 1", 58.02),
				("_Test Sales Person 2", 31.98),
			):
				so.append("sales_team", {"sales_person": sales_person, "allocated_percentage": percentage})
			so.save()

	def test_sales_team_disabled_sales_person_rejected(self):
		frappe.db.set_value("Sales Person", "_Test Sales Person 2", "enabled", 0)
		try:
			so = make_sales_order(do_not_save=True)
			so.append("sales_team", {"sales_person": "_Test Sales Person 2", "allocated_percentage": 100})
			self.assertRaises(frappe.ValidationError, so.save)
		finally:
			frappe.db.set_value("Sales Person", "_Test Sales Person 2", "enabled", 1)

	def test_sales_team_disabled_sales_person_blocks_downstream(self):
		sales_person = "_Test Sales Person 2"

		so = make_sales_order(do_not_save=True)
		so.append("sales_team", {"sales_person": sales_person, "allocated_percentage": 100})
		so.submit()

		frappe.db.set_value("Sales Person", sales_person, "enabled", 0)
		try:
			with self.subTest("delivery note against the order is rejected"):
				self.assertRaisesRegex(frappe.ValidationError, "is disabled", make_delivery_note, so.name)

			with self.subTest("sales invoice against the order is rejected"):
				self.assertRaisesRegex(frappe.ValidationError, "is disabled", make_sales_invoice, so.name)
		finally:
			frappe.db.set_value("Sales Person", sales_person, "enabled", 1)

	def test_sales_partner_commission(self):
		"""Sales Partner commission: total_commission = amount_eligible_for_commission * rate / 100."""
		frappe.db.set_value("Item", "_Test Item", "grant_commission", 1)
		try:
			so = make_sales_order(qty=10, rate=100, do_not_save=True)
			so.sales_partner = "_Test Sales Partner India - 1"
			so.commission_rate = 7
			so.save()

			self.assertEqual(so.amount_eligible_for_commission, 1000)
			self.assertEqual(so.total_commission, 70)  # 1000 * 7%

			with self.subTest("commission rate above 100 is rejected"):
				so.commission_rate = 101
				self.assertRaises(frappe.ValidationError, so.save)
		finally:
			frappe.db.set_value("Item", "_Test Item", "grant_commission", 1)

	def test_commission_fields_not_copied_on_duplicate(self):
		"""Commission rate/amount fields are no_copy; only the sales partner carries to a copy."""
		frappe.db.set_value("Item", "_Test Item", "grant_commission", 1)
		try:
			so = make_sales_order(qty=10, rate=100, do_not_save=True)
			so.sales_partner = "_Test Sales Partner India - 1"
			so.commission_rate = 7
			so.save()
			self.assertEqual(so.total_commission, 70)

			# ignore_no_copy=False mirrors UI "Duplicate"/amend, which honour no_copy
			duplicate = frappe.copy_doc(so, ignore_no_copy=False)
			self.assertEqual(duplicate.sales_partner, "_Test Sales Partner India - 1")
			self.assertFalse(duplicate.commission_rate)
			self.assertFalse(duplicate.total_commission)
			self.assertFalse(duplicate.amount_eligible_for_commission)
		finally:
			frappe.db.set_value("Item", "_Test Item", "grant_commission", 1)

	def test_commission_rate_carried_through_mapper(self):
		"""commission_rate is no_copy, but Make Delivery Note / Sales Invoice still carries it."""
		from erpnext.selling.doctype.sales_order.mapper import make_delivery_note, make_sales_invoice

		original = frappe.db.get_value("Item", "_Test Item", "grant_commission")
		frappe.db.set_value("Item", "_Test Item", "grant_commission", 1)
		try:
			so = make_sales_order(qty=10, rate=100, do_not_save=True)
			so.sales_partner = "_Test Sales Partner India - 1"
			so.commission_rate = 7
			so.submit()

			# carried to the mapped (unsaved) documents even though the field is no_copy
			self.assertEqual(make_delivery_note(so.name).commission_rate, 7)
			self.assertEqual(make_sales_invoice(so.name).commission_rate, 7)
		finally:
			frappe.db.set_value("Item", "_Test Item", "grant_commission", original)

	def test_shipping_contact_person_flows_to_delivery_note_and_sales_invoice(self):
		billing_contact = "_Test Contact for _Test Customer-_Test Customer"
		shipping_contact = "_Test Contact 2 for _Test Customer-_Test Customer"

		so = make_sales_order(customer="_Test Customer", do_not_submit=True)
		so.contact_person = billing_contact
		so.shipping_contact_person = shipping_contact
		so.save()

		# fetch_from fills the display fields off the shipping contact, not the billing one
		self.assertEqual(so.shipping_contact_display, "_Test Contact 2 for _Test Customer")
		self.assertEqual(so.shipping_contact_email, "test_contact_two_customer@example.com")

		so.submit()

		dn = make_delivery_note(so.name)
		self.assertEqual(dn.contact_person, billing_contact)
		self.assertEqual(dn.shipping_contact_person, shipping_contact)

		si = make_sales_invoice(so.name)
		self.assertEqual(si.shipping_contact_person, shipping_contact)

	def test_get_party_details_blanks_shipping_contact(self):
		# unlike the billing contact there is no default to fall back on, so the keys must
		# still come back as None — that is what clears the previous party's contact on the form
		party_details = get_party_details(
			party="_Test Customer",
			party_type="Customer",
			company="_Test Company",
			doctype="Sales Order",
		)
		for fieldname in (
			"shipping_contact_person",
			"shipping_contact_display",
			"shipping_contact_mobile",
			"shipping_contact_email",
		):
			self.assertIn(fieldname, party_details)
			self.assertIsNone(party_details[fieldname])

		# purchase transactions have no such field, so the keys must not be added there
		purchase_details = get_party_details(
			party="_Test Supplier",
			party_type="Supplier",
			company="_Test Company",
			doctype="Purchase Order",
		)
		self.assertNotIn("shipping_contact_person", purchase_details)

	@ERPNextTestSuite.change_settings("Selling Settings", {"dont_reserve_sales_order_qty_on_sales_return": 1})
	def test_replacement_delivery_after_return_reserves_nothing(self):
		"""A row delivered again after a return must not take its negative share off other orders."""
		from erpnext.stock.doctype.delivery_note.mapper import make_sales_return

		item_code = make_item(properties={"is_stock_item": 1}).name
		make_stock_entry(item_code=item_code, target="_Test Warehouse - _TC", qty=100, basic_rate=10)
		make_sales_order(item_code=item_code, qty=5)
		so = make_sales_order(item_code=item_code, qty=10)
		dn = make_delivery_note(so.name)
		dn.submit()

		sales_return = make_sales_return(dn.name)
		sales_return.items[0].qty = -4
		sales_return.submit()
		make_delivery_note(so.name).submit()

		reserved_qty = frappe.db.get_value(
			"Bin", {"item_code": item_code, "warehouse": "_Test Warehouse - _TC"}, "reserved_qty"
		)
		self.assertEqual(reserved_qty, 5)

	def test_contact_details_follow_contact_person(self):
		first, second = (
			frappe.db.get_value("Contact", {"email_id": email})
			for email in ("test_contact_customer@example.com", "test_contact_two_customer@example.com")
		)
		so = make_sales_order(do_not_save=True)
		so.contact_person = second
		so.save()
		self.assertEqual(so.contact_email, "test_contact_two_customer@example.com")

		so.contact_person = first
		so.save()
		self.assertEqual(so.contact_email, "test_contact_customer@example.com")

	def test_sales_order_without_items_raises_mandatory_error(self):
		so = make_sales_order(do_not_save=True)
		so.items = []
		self.assertRaises(frappe.MandatoryError, so.insert)


def compare_payment_schedules(doc, doc1, doc2):
	for index, schedule in enumerate(doc1.get("payment_schedule")):
		posting_date = doc1.get("bill_date") or doc1.get("posting_date") or doc1.get("transaction_date")
		due_date = schedule.due_date
		if schedule.due_date_based_on:
			due_date = get_due_date(schedule, posting_date=posting_date)
		doc.assertEqual(schedule.payment_term, doc2.payment_schedule[index].payment_term)
		doc.assertEqual(due_date, doc2.payment_schedule[index].due_date)
		doc.assertEqual(schedule.invoice_portion, doc2.payment_schedule[index].invoice_portion)
		doc.assertEqual(schedule.payment_amount, doc2.payment_schedule[index].payment_amount)


def make_sales_order(**args):
	so = frappe.new_doc("Sales Order")
	args = frappe._dict(args)
	if args.transaction_date:
		so.transaction_date = args.transaction_date

	so.set_warehouse = ""  # no need to test set_warehouse permission since it only affects the client
	so.company = args.company or "_Test Company"
	so.customer = args.customer or "_Test Customer"
	so.currency = args.currency or "INR"
	so.po_no = args.po_no or ""
	so.is_subcontracted = args.is_subcontracted or 0
	if args.selling_price_list:
		so.selling_price_list = args.selling_price_list

	if "warehouse" not in args:
		args.warehouse = "_Test Warehouse - _TC"

	if args.item_list:
		for item in args.item_list:
			so.append("items", item)

	else:
		so.append(
			"items",
			{
				"item_code": args.item or args.item_code or "_Test Item",
				"warehouse": args.warehouse,
				"qty": args.qty if args.qty is not None else 10,
				"uom": args.uom or None,
				"price_list_rate": args.price_list_rate or None,
				"discount_percentage": args.discount_percentage or None,
				"rate": args.rate or (None if args.price_list_rate else 100),
				"against_blanket_order": args.against_blanket_order,
			},
		)

	so.delivery_date = add_days(so.transaction_date, 10)
	if not args.do_not_save:
		so.insert()
		if not args.do_not_submit:
			so.submit()
		else:
			so.payment_schedule = []
	else:
		so.payment_schedule = []

	return so


def create_dn_against_so(so, delivered_qty=0, do_not_submit=False):
	frappe.db.set_single_value("Stock Settings", "allow_negative_stock", 1)

	dn = make_delivery_note(so)
	dn.get("items")[0].qty = delivered_qty or 5
	dn.insert()
	if not do_not_submit:
		dn.submit()
	return dn


def get_reserved_qty(item_code="_Test Item", warehouse="_Test Warehouse - _TC"):
	return flt(frappe.db.get_value("Bin", {"item_code": item_code, "warehouse": warehouse}, "reserved_qty"))


def make_sales_order_workflow():
	if frappe.db.exists("Workflow", "SO Test Workflow"):
		doc = frappe.get_doc("Workflow", "SO Test Workflow")
		doc.set("is_active", 1)
		doc.save()
		return doc

	frappe.get_doc(doctype="Role", role_name="Test Junior Approver").insert(ignore_if_duplicate=True)
	frappe.get_doc(doctype="Role", role_name="Test Approver").insert(ignore_if_duplicate=True)
	frappe.cache().hdel("roles", frappe.session.user)

	workflow = frappe.get_doc(
		{
			"doctype": "Workflow",
			"workflow_name": "SO Test Workflow",
			"document_type": "Sales Order",
			"workflow_state_field": "workflow_state",
			"is_active": 1,
			"send_email_alert": 0,
		}
	)
	workflow.append("states", dict(state="Pending", allow_edit="All"))
	workflow.append("states", dict(state="Approved", allow_edit="Test Approver", doc_status=1))
	workflow.append(
		"transitions",
		dict(
			state="Pending",
			action="Approve",
			next_state="Approved",
			allowed="Test Junior Approver",
			allow_self_approval=1,
			condition="doc.grand_total < 200",
		),
	)
	workflow.append(
		"transitions",
		dict(
			state="Pending",
			action="Approve",
			next_state="Approved",
			allowed="Test Approver",
			allow_self_approval=1,
			condition="doc.grand_total > 200",
		),
	)
	workflow.insert(ignore_permissions=True)

	return workflow


def make_sales_order_edit_perm_workflow():
	if frappe.db.exists("Workflow", "SO Edit Perm Workflow"):
		doc = frappe.get_doc("Workflow", "SO Edit Perm Workflow")
		doc.set("is_active", 1)
		doc.save()
		return doc

	frappe.get_doc(doctype="Role", role_name="Test Junior Approver").insert(ignore_if_duplicate=True)
	frappe.get_doc(doctype="Role", role_name="Test Approver").insert(ignore_if_duplicate=True)
	frappe.cache().hdel("roles", frappe.session.user)

	workflow = frappe.get_doc(
		{
			"doctype": "Workflow",
			"workflow_name": "SO Edit Perm Workflow",
			"document_type": "Sales Order",
			"workflow_state_field": "workflow_state",
			"is_active": 1,
			"send_email_alert": 0,
		}
	)
	workflow.append("states", dict(state="Pending", allow_edit="All"))
	# Only Allow Edit For is Test Approver, while the transition into Approved is
	# performed by Test Junior Approver — the two roles are deliberately different.
	workflow.append("states", dict(state="Approved", allow_edit="Test Approver", doc_status=1))
	workflow.append(
		"transitions",
		dict(
			state="Pending",
			action="Approve",
			next_state="Approved",
			allowed="Test Junior Approver",
			allow_self_approval=1,
		),
	)
	workflow.insert(ignore_permissions=True)

	return workflow


def make_bundle_version(parent, items):
	bundle = frappe.get_doc({"doctype": "Product Bundle", "new_item_code": parent, "items": items})
	bundle.insert()
	bundle.submit()
	return bundle
