import frappe
from frappe.permissions import add_user_permission
from frappe.utils import add_days, nowdate

from erpnext.manufacturing.doctype.bom.test_bom import make_user_with_roles
from erpnext.stock.doctype.item.test_item import make_item
from erpnext.stock.doctype.stock_entry.stock_entry_utils import make_stock_entry
from erpnext.stock.page.stock_dashboard.stock_dashboard import (
	get_ageing,
	get_below_reorder,
	get_dashboard,
	get_movement_qty,
	get_stock_qty,
	get_valuation_differences,
)
from erpnext.tests.utils import ERPNextTestSuite


class TestStockDashboard(ERPNextTestSuite):
	def test_item_below_reorder_level_shows_shortfall(self):
		item = make_item(
			properties={
				"is_stock_item": 1,
				"reorder_levels": [
					{
						"warehouse": "_Test Warehouse - _TC",
						"warehouse_reorder_level": 900000,
						"warehouse_reorder_qty": 10,
						"material_request_type": "Purchase",
					}
				],
			}
		).name
		make_stock_entry(item_code=item, target="_Test Warehouse - _TC", qty=5, basic_rate=100)

		row = next(row for row in get_below_reorder("_Test Company")["rows"] if row.item_code == item)

		self.assertEqual((row.actual_qty, row.reorder_level, row.shortfall), (5, 900000, 899995))

	def test_rejects_unknown_period(self):
		self.assertRaises(frappe.ValidationError, get_dashboard, "_Test Company", 5)

	def test_needs_access_to_the_company(self):
		user = make_user_with_roles("stock-dashboard-other-company@example.com", "Stock User")
		add_user_permission("Company", "_Test Company 1", user)

		with self.set_user(user):
			self.assertRaises(frappe.PermissionError, get_dashboard, "_Test Company")

	def test_valuation_check_counts_item_warehouse_with_difference(self):
		item = make_item(properties={"is_stock_item": 1}).name
		entry = make_stock_entry(item_code=item, target="_Test Warehouse - _TC", qty=10, basic_rate=100)
		user = make_user_with_roles("stock-dashboard-valuation@example.com", "Stock User", "Stock Manager")

		with self.set_user(user):
			before = get_valuation_differences("_Test Company")["item_warehouses"]
			frappe.db.set_value(
				"Stock Ledger Entry", {"voucher_no": entry.name, "item_code": item}, "stock_value", 900
			)
			after = get_valuation_differences("_Test Company")["item_warehouses"]

		self.assertEqual(after, before + 1)

	def test_valuation_check_needs_report_access(self):
		user = make_user_with_roles("stock-dashboard-no-valuation@example.com", "Stock User")

		with self.set_user(user):
			self.assertFalse(get_dashboard("_Test Company")["health"]["valuation_comparison"])
			self.assertRaises(frappe.PermissionError, get_valuation_differences, "_Test Company")

	def test_stock_qty_adds_bin_qty_and_counts_items_in_stock(self):
		before = get_stock_qty("_Test Company")
		item = make_item(properties={"is_stock_item": 1}).name
		make_stock_entry(item_code=item, target="_Test Warehouse - _TC", qty=7, basic_rate=100)
		make_stock_entry(item_code=item, target="_Test Warehouse 1 - _TC", qty=5, basic_rate=100)

		after = get_stock_qty("_Test Company")

		self.assertEqual(after["qty"] - before["qty"], 12)
		self.assertEqual(after["items"] - before["items"], 1)

	def test_movement_qty_adds_received_and_issued_qty_in_period(self):
		from_date = add_days(nowdate(), -7)
		before = get_movement_qty("_Test Company", from_date)
		item = make_item(properties={"is_stock_item": 1}).name
		make_stock_entry(item_code=item, target="_Test Warehouse - _TC", qty=7, basic_rate=100)
		make_stock_entry(item_code=item, source="_Test Warehouse - _TC", qty=3)

		after = get_movement_qty("_Test Company", from_date)

		self.assertEqual(after["received"] - before["received"], 7)
		self.assertEqual(after["issued"] - before["issued"], 3)

	def test_ageing_adds_qty_of_recently_moved_stock(self):
		before = get_ageing("_Test Company")[0]
		item = make_item(properties={"is_stock_item": 1}).name
		make_stock_entry(item_code=item, target="_Test Warehouse - _TC", qty=9, basic_rate=100)

		after = get_ageing("_Test Company")[0]

		self.assertEqual((after["qty"] - before["qty"], after["value"] - before["value"]), (9, 900))
