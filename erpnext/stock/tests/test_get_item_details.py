import frappe
from frappe.utils import today

from erpnext.stock.get_item_details import (
	get_batch_qty,
	get_bin_details,
	get_conversion_factor,
	get_item_details,
	get_price_list_currency_and_exchange_rate,
	get_projected_qty,
	get_valuation_rate,
	validate_conversion_rate,
)
from erpnext.stock.utils import get_latest_stock_qty
from erpnext.tests.permission_test_utils import as_user, assert_refused, make_fenced_user
from erpnext.tests.utils import ERPNextTestSuite


class TestGetItemDetail(ERPNextTestSuite):
	def test_missing_uom_conversion_is_not_assumed(self):
		from erpnext.stock.doctype.item.test_item import make_item

		uom = "_Test Missing UOM Conversion"
		if not frappe.db.exists("UOM", uom):
			frappe.get_doc({"doctype": "UOM", "uom_name": uom}).insert()

		item = make_item(properties={"stock_uom": "Nos"})
		self.assertEqual(get_conversion_factor(item.name, uom)["conversion_factor"], 1.0)

		with self.assertRaises(frappe.ValidationError):
			get_item_details(
				frappe._dict(
					item_code=item.name,
					uom=uom,
					qty=5,
					company="_Test Company",
					doctype="Sales Order",
					customer="_Test Customer",
					currency="INR",
					conversion_rate=1,
					price_list="Standard Selling",
					price_list_currency="INR",
					plc_conversion_rate=1,
					ignore_pricing_rule=1,
				)
			)

	def test_missing_uom_conversion_is_assumed_for_non_stock_item(self):
		from erpnext.stock.doctype.item.test_item import make_item

		uom = "_Test Missing UOM Conversion"
		if not frappe.db.exists("UOM", uom):
			frappe.get_doc({"doctype": "UOM", "uom_name": uom}).insert()

		item = make_item(properties={"is_stock_item": 0, "stock_uom": "Nos"})
		self.assertEqual(get_conversion_factor(item.name, uom)["conversion_factor"], 1.0)

		details = get_item_details(
			frappe._dict(
				item_code=item.name,
				uom=uom,
				qty=5,
				company="_Test Company",
				doctype="Sales Order",
				customer="_Test Customer",
				currency="INR",
				conversion_rate=1,
				price_list="Standard Selling",
				price_list_currency="INR",
				plc_conversion_rate=1,
				ignore_pricing_rule=1,
			)
		)

		self.assertEqual(details.conversion_factor, 1.0)

	def test_variant_with_own_stock_uom_skips_template_uom_conversion(self):
		from erpnext.controllers.item_variant import create_variant
		from erpnext.stock.doctype.item.test_item import make_item

		frappe.db.set_single_value("Item Variant Settings", "allow_different_uom", 1)
		template = make_item(
			properties={"stock_uom": "Nos", "has_variants": 1, "attributes": [{"attribute": "Test Size"}]},
			uoms=[{"uom": "Kg", "conversion_factor": 2}],
		)
		variant = create_variant(template.name, {"Test Size": "Large"})
		variant.stock_uom = "Gram"
		variant.uoms = []
		variant.insert()

		# the template's Kg row is per Nos, so a Gram variant uses the global Kg to Gram factor
		self.assertEqual(get_conversion_factor(variant.name, "Kg")["conversion_factor"], 1000)

	def test_get_item_detail_purchase_order(self):
		args = frappe._dict(
			{
				"item_code": "_Test Item",
				"company": "_Test Company 1",
				"customer": "_Test Customer",
				"currency": "USD",
				"conversion_rate": 1.0,
				"price_list_currency": "USD",
				"plc_conversion_rate": 1.0,
				"doctype": "Purchase Order",
				"name": None,
				"supplier": "_Test Supplier",
				"transaction_date": None,
				"price_list": "_Test Buying Price List",
				"is_subcontracted": 0,
				"ignore_pricing_rule": 1,
				"qty": 1,
			}
		)
		details = get_item_details(args)
		self.assertEqual(details.get("price_list_rate"), 100)

	def test_item_tax_info_needs_item_code_as_text(self):
		from erpnext.stock.doctype.item.test_item import make_item
		from erpnext.stock.get_item_details import get_item_tax_info

		template = "_Test Account Excise Duty @ 10 - _TC"
		item = make_item(properties={"taxes": [{"item_tax_template": template}]})
		kwargs = {"doc": {"company": "_Test Company"}, "tax_category": "", "item_tax_templates": {"row": "x"}}

		self.assertRaisesRegex(
			frappe.ValidationError,
			"Invalid Item Code",
			get_item_tax_info,
			item_codes=[[{"item_name": ["=", item.item_name]}, "row"]],
			**kwargs,
		)
		details = get_item_tax_info(item_codes=[[item.name, "row"]], **kwargs)
		self.assertEqual(details["row"]["item_tax_template"], template)
		self.assertEqual(
			frappe.parse_json(details["row"]["item_tax_rate"]), {"_Test Account Excise Duty - _TC": 10}
		)

	def test_bin_details_for_selling_doctypes(self):
		from erpnext.stock.doctype.item.test_item import make_item
		from erpnext.stock.doctype.purchase_receipt.test_purchase_receipt import make_purchase_receipt

		item_code = make_item(properties={"is_stock_item": 1}).name

		make_purchase_receipt(item_code=item_code, warehouse="_Test Warehouse - _TC", qty=100, rate=100)
		make_purchase_receipt(item_code=item_code, warehouse="_Test Warehouse 1 - _TC", qty=50, rate=100)

		args = frappe._dict(
			{
				"item_code": item_code,
				"warehouse": "_Test Warehouse - _TC",
				"company": "_Test Company",
				"customer": "_Test Customer",
				"currency": "INR",
				"conversion_rate": 1.0,
				"price_list": "_Test Price List",
				"price_list_currency": "INR",
				"plc_conversion_rate": 1.0,
				"transaction_date": None,
				"name": None,
				"ignore_pricing_rule": 1,
				"qty": 1,
			}
		)

		for doctype in ("Sales Order", "Quotation", "Sales Invoice", "Delivery Note", "Purchase Order"):
			with self.subTest(doctype=doctype):
				details = get_item_details(args.copy().update({"doctype": doctype}))

				self.assertEqual(details.get("actual_qty"), 100)
				self.assertEqual(details.get("company_total_stock"), 150)

	def test_company_total_stock_read_only_for_rows_with_the_field(self):
		from erpnext.stock.doctype.item.test_item import make_item
		from erpnext.stock.doctype.purchase_receipt.test_purchase_receipt import make_purchase_receipt

		item_code = make_item(properties={"is_stock_item": 1}).name
		make_purchase_receipt(item_code=item_code, warehouse="_Test Warehouse - _TC", qty=100, rate=100)
		make_purchase_receipt(item_code=item_code, warehouse="_Test Warehouse 1 - _TC", qty=50, rate=100)

		args = frappe._dict(
			{
				"item_code": item_code,
				"warehouse": "_Test Warehouse - _TC",
				"company": "_Test Company",
				"currency": "INR",
				"conversion_rate": 1.0,
				"price_list_currency": "INR",
				"plc_conversion_rate": 1.0,
				"transaction_date": None,
				"name": None,
				"ignore_pricing_rule": 1,
				"qty": 1,
			}
		)

		receipt_row = get_item_details(
			args.copy().update(
				{
					"doctype": "Purchase Receipt",
					"child_doctype": "Purchase Receipt Item",
					"supplier": "_Test Supplier",
					"price_list": "_Test Buying Price List",
				}
			)
		)
		self.assertEqual(receipt_row.get("actual_qty"), 100)
		self.assertIsNone(receipt_row.get("company_total_stock"))

		order_row = get_item_details(
			args.copy().update(
				{
					"doctype": "Sales Order",
					"child_doctype": "Sales Order Item",
					"customer": "_Test Customer",
					"price_list": "_Test Price List",
				}
			)
		)
		self.assertEqual(order_row.get("company_total_stock"), 150)

	def make_stock_item_in_two_warehouses(self):
		"""Stock item defaulting to `_Test Warehouse - _TC` (rate 100), also stocked in `_Test Warehouse 1 - _TC` (rate 50)."""
		from erpnext.stock.doctype.item.test_item import make_item
		from erpnext.stock.doctype.purchase_receipt.test_purchase_receipt import make_purchase_receipt

		item_defaults = [{"company": "_Test Company", "default_warehouse": "_Test Warehouse - _TC"}]
		item_code = make_item(properties={"is_stock_item": 1, "item_defaults": item_defaults}).name
		make_purchase_receipt(item_code=item_code, warehouse="_Test Warehouse - _TC", qty=1, rate=100)
		make_purchase_receipt(item_code=item_code, warehouse="_Test Warehouse 1 - _TC", qty=1, rate=50)
		return item_code

	def make_warehouse_fenced_user(self, roles):
		"""User allowed only `_Test Warehouse 1 - _TC`, applied to Warehouse alone so Item and transaction checks pass."""
		user = make_fenced_user("_test_warehouse_fenced_user@example.com", roles)
		frappe.get_doc(
			{
				"doctype": "User Permission",
				"user": user,
				"allow": "Warehouse",
				"for_value": "_Test Warehouse 1 - _TC",
				"apply_to_all_doctypes": 0,
				"applicable_for": "Warehouse",
			}
		).insert(ignore_permissions=True)
		return user

	def test_get_valuation_rate_applies_warehouse_user_permission(self):
		from erpnext.stock.doctype.item.test_item import make_item

		item_code = self.make_stock_item_in_two_warehouses()
		item_defaults = [{"company": "_Test Company", "default_warehouse": "_Test Warehouse - _TC"}]
		service_item = make_item(properties={"is_stock_item": 0, "item_defaults": item_defaults}).name

		with as_user(self.make_warehouse_fenced_user(["Stock User"])):
			assert_refused(self, get_valuation_rate, item_code, "_Test Company", "_Test Warehouse - _TC")
			assert_refused(self, get_valuation_rate, item_code, "_Test Company")
			self.assertEqual(
				get_valuation_rate(item_code, "_Test Company", "_Test Warehouse 1 - _TC"),
				{"valuation_rate": 50},
			)
			self.assertEqual(get_valuation_rate(service_item, "_Test Company"), {"valuation_rate": 0.0})

	def test_get_item_details_applies_warehouse_user_permission(self):
		ctx = frappe._dict(
			{
				"item_code": self.make_stock_item_in_two_warehouses(),
				"company": "_Test Company",
				"doctype": "Sales Order",
				"customer": "_Test Customer",
				"currency": "INR",
				"conversion_rate": 1.0,
				"ignore_pricing_rule": 1,
				"qty": 1,
			}
		)

		with as_user(self.make_warehouse_fenced_user(["Sales User"])):
			details = get_item_details(ctx.copy())
			self.assertIsNone(details.warehouse)
			self.assertEqual(details.valuation_rate, 0)

			assert_refused(
				self,
				get_item_details,
				ctx.copy().update({"warehouse": "_Test Warehouse - _TC"}),
				overwrite_warehouse=False,
			)
			details = get_item_details(
				ctx.copy().update({"warehouse": "_Test Warehouse 1 - _TC"}), overwrite_warehouse=False
			)
			self.assertEqual(details.valuation_rate, 50)
			self.assertEqual(details.actual_qty, 1)

	def get_material_transfer_details(self, item_code, from_warehouse):
		ctx = {
			"item_code": item_code,
			"company": "_Test Company",
			"doctype": "Material Request",
			"material_request_type": "Material Transfer",
			"warehouse": "_Test Warehouse 1 - _TC",
			"from_warehouse": from_warehouse,
			"transaction_date": today(),
			"currency": "INR",
			"conversion_rate": 1.0,
			"ignore_pricing_rule": 1,
			"qty": 1,
		}
		return get_item_details(ctx, overwrite_warehouse=False)

	def test_material_request_source_warehouse_hides_stock_outside_user_permission(self):
		item_code = self.make_stock_item_in_two_warehouses()

		with as_user(self.make_warehouse_fenced_user(["Stock User", "Purchase User"])):
			for from_warehouse, actual_qty in (("_Test Warehouse - _TC", 0), ("_Test Warehouse 1 - _TC", 1)):
				with self.subTest(from_warehouse=from_warehouse):
					details = self.get_material_transfer_details(item_code, from_warehouse)
					self.assertEqual(details.actual_qty, actual_qty)

	def test_material_request_source_warehouse_hides_stock_outside_company_permission(self):
		from erpnext.stock.doctype.item.test_item import make_item
		from erpnext.stock.doctype.stock_entry.stock_entry_utils import make_stock_entry

		item_code = make_item(properties={"is_stock_item": 1}).name
		make_stock_entry(item_code=item_code, to_warehouse="Stores - TCP1", qty=1, rate=100)
		user = make_fenced_user(
			"_test_company_fenced_user@example.com",
			["Stock User", "Purchase User"],
			[("Company", "_Test Company")],
		)

		with as_user(user):
			self.assertEqual(self.get_material_transfer_details(item_code, "Stores - TCP1").actual_qty, 0)

	def test_stock_qty_methods_apply_warehouse_user_permission(self):
		item_code = self.make_stock_item_in_two_warehouses()

		with as_user(self.make_warehouse_fenced_user(["Stock User"])):
			for method in (get_bin_details, get_projected_qty, get_latest_stock_qty):
				with self.subTest(method=method.__name__):
					assert_refused(self, method, item_code, "_Test Warehouse - _TC")
					method(item_code, "_Test Warehouse 1 - _TC")

			assert_refused(self, get_batch_qty, "_Test Batch", "_Test Warehouse - _TC", item_code)

	def test_service_end_date_needs_item_code_as_text(self):
		from erpnext.stock.doctype.item.test_item import make_item
		from erpnext.stock.get_item_details import calculate_service_end_date

		item = make_item(properties={"is_stock_item": 0, "enable_deferred_revenue": 1, "no_of_months": 12})
		ctx = {"doctype": "Sales Invoice", "company": "_Test Company", "service_start_date": "2026-01-15"}

		self.assertRaisesRegex(
			frappe.ValidationError,
			"Invalid Item Code",
			calculate_service_end_date,
			dict(ctx, item_code={"item_name": ["=", item.item_name]}),
		)
		details = calculate_service_end_date(dict(ctx, item_code=item.name))
		self.assertEqual(str(details["service_end_date"]), "2027-01-14")
		self.assertEqual(details["enable_deferred_revenue"], 1)

	# making this test in get_item_details test file as feat/fix is present in that method
	def test_fetch_price_from_list_rate_on_doc_save(self):
		# create item
		item = frappe.get_doc(
			{
				"doctype": "Item",
				"item_code": "Test Item with Batch",
				"item_name": "Test Item with Batch",
				"item_group": "All Item Groups",
				"is_stock_item": 1,
				"has_batch_no": 1,
			}
		).insert()

		# create batch
		batch = frappe.get_doc(
			{
				"doctype": "Batch",
				"batch_id": "BATCH01",
				"item": item.name,
			}
		).insert()

		# create item price
		frappe.get_doc(
			{
				"doctype": "Item Price",
				"price_list": "Standard Selling",
				"item_code": item.item_code,
				"price_list_rate": 50,
				"batch_no": batch.name,
			}
		).insert()

		# create purchase receipt to have some stock for delivery
		from erpnext.stock.doctype.purchase_receipt.test_purchase_receipt import make_purchase_receipt

		make_purchase_receipt(
			item_code=item.item_code,
			warehouse="_Test Warehouse - _TC",
			qty=100,
			rate=100,
			batch_no=batch.name,
		)

		# creating sales order just to create delivery note from it
		from erpnext.selling.doctype.sales_order.test_sales_order import make_sales_order

		so = make_sales_order(item_code=item.item_code, qty=2, rate=75)

		from erpnext.selling.doctype.sales_order.mapper import make_delivery_note

		dn = make_delivery_note(so.name)

		# Test 1 : On creation of DN, item's batch won't be fetched and rate will remaing the same as in SO
		self.assertIsNone(dn.items[0].batch_no)
		self.assertEqual(dn.items[0].rate, 75)

		# Test 2 : On saving the DN, item's batch will be fetched and rate will be updated from Item Price
		dn.save()
		self.assertEqual(dn.items[0].batch_no, batch.name)
		self.assertEqual(dn.items[0].rate, 50)

	def test_maintain_same_rate_keeps_source_rate_on_refetch(self):
		"""#57436: with "maintain same rate" on, re-fetching a PR row mapped from a
		PO must keep the PO rate instead of pulling a newer, higher Item Price.

		The rate is validated on save, so it can never persist changed; assert the
		fetched rate directly to prove the newer Item Price is never picked up.
		"""
		from erpnext.buying.doctype.purchase_order.mapper import make_purchase_receipt
		from erpnext.buying.doctype.purchase_order.test_purchase_order import create_purchase_order
		from erpnext.stock.doctype.item.test_item import make_item

		def set_maintain_same_rate(value):
			frappe.db.set_single_value("Buying Settings", "maintain_same_rate", value)
			frappe.clear_cache(doctype="Buying Settings")

		set_maintain_same_rate(1)

		item_code = make_item(properties={"is_stock_item": 1}).name
		po = create_purchase_order(item_code=item_code, qty=1, rate=100)

		# The PO may auto-insert an Item Price at 100; bump it to the newer, higher rate.
		item_price = frappe.db.get_value(
			"Item Price", {"item_code": item_code, "price_list": "Standard Buying"}
		)
		if item_price:
			frappe.db.set_value("Item Price", item_price, "price_list_rate", 120)
		else:
			frappe.get_doc(
				{
					"doctype": "Item Price",
					"price_list": "Standard Buying",
					"item_code": item_code,
					"price_list_rate": 120,
				}
			).insert()

		pr = make_purchase_receipt(po.name)
		pr.insert()

		def fetch_price_list_rate():
			ctx = frappe._dict(
				{
					"item_code": item_code,
					"doctype": "Purchase Receipt",
					"name": pr.name,
					"company": pr.company,
					"supplier": pr.supplier,
					"currency": pr.currency,
					"conversion_rate": 1.0,
					"price_list": "Standard Buying",
					"price_list_currency": pr.currency,
					"plc_conversion_rate": 1.0,
					"warehouse": pr.items[0].warehouse,
					"uom": pr.items[0].uom,
					"stock_uom": pr.items[0].stock_uom,
					"qty": pr.items[0].qty,
					"child_doctype": pr.items[0].doctype,
					"child_docname": pr.items[0].name,
					"is_return": 0,
					"is_internal_supplier": 0,
					"ignore_pricing_rule": 1,
				}
			)
			return get_item_details(ctx, pr).get("price_list_rate")

		# Rate stays at the PO rate; the newer Item Price (120) is not fetched.
		self.assertEqual(fetch_price_list_rate(), 100)

		# Control: without the setting the newer Item Price would be fetched.
		set_maintain_same_rate(0)
		self.assertEqual(fetch_price_list_rate(), 120)

	def test_maintain_same_rate_survives_refetch_with_discount(self):
		"""A mapped Purchase Receipt row that carries a source discount (rate != price
		list rate) must keep its rate when the row is re-fetched, so maintain-same-rate
		lets the document save. process_item_selection runs the same recompute the desk
		mirrors, so it covers the "discount discarded on refresh" concern end to end.
		"""
		from frappe.utils import flt

		from erpnext.buying.doctype.purchase_order.mapper import make_purchase_receipt
		from erpnext.buying.doctype.purchase_order.test_purchase_order import create_purchase_order

		item, price_list = "_Test Item", "_Test Buying Price List"
		original = frappe.db.get_single_value("Buying Settings", "maintain_same_rate")
		original_action = frappe.db.get_single_value("Buying Settings", "maintain_same_rate_action")
		frappe.db.set_single_value("Buying Settings", "maintain_same_rate", 1)
		frappe.db.set_single_value("Buying Settings", "maintain_same_rate_action", "Stop")
		frappe.clear_cache(doctype="Buying Settings")

		try:
			for label, adjustment in (
				("percentage", {"discount_percentage": 10}),
				("amount", {"discount_amount": 10}),
			):
				with self.subTest(discount=label):
					# a controlled discounted PO: list rate 100, effective rate 90
					frappe.flags.dont_fetch_price_list_rate = True
					po = create_purchase_order(item_code=item, qty=1, do_not_save=True)
					po.buying_price_list = price_list
					po.items[0].price_list_rate = 100
					po.items[0].update(adjustment)
					po.items[0].rate = 90
					po.insert()
					po.submit()
					frappe.flags.dont_fetch_price_list_rate = False

					# a newer Item Price must not leak onto the mapped row on re-fetch
					item_price = frappe.db.get_value(
						"Item Price", {"item_code": item, "price_list": price_list}
					)
					if item_price:
						frappe.db.set_value("Item Price", item_price, "price_list_rate", 250)

					pr = make_purchase_receipt(po.name)
					pr.insert()
					pr.process_item_selection(item_idx=pr.items[0].idx)

					self.assertEqual(flt(pr.items[0].rate), 90)
					pr.save()  # must not raise the maintain-same-rate check
		finally:
			frappe.db.set_single_value("Buying Settings", "maintain_same_rate", original)
			frappe.db.set_single_value("Buying Settings", "maintain_same_rate_action", original_action)
			frappe.clear_cache(doctype="Buying Settings")
			frappe.flags.dont_fetch_price_list_rate = False

	def test_apply_price_list_keeps_source_rate_when_maintain_same_rate(self):
		"""#57436: the bulk apply_price_list path (price list / party / conversion rate
		change) must also keep the source rate on mapped rows, not just re-fetch of a
		single row. Here a PR row carries its PO rate (175) while the current price list
		rate is 100; the bulk apply must keep 175.
		"""
		from frappe.utils import flt, nowdate

		from erpnext.buying.doctype.purchase_order.test_purchase_order import create_purchase_order
		from erpnext.stock.get_item_details import apply_price_list

		item_code = "_Test Item"
		price_list = "_Test Buying Price List"

		original = frappe.db.get_single_value("Buying Settings", "maintain_same_rate")
		frappe.db.set_single_value("Buying Settings", "maintain_same_rate", 1)
		frappe.clear_cache(doctype="Buying Settings")

		try:
			po = create_purchase_order(item_code=item_code, rate=175, qty=1)

			row_name = "pr-row-1"
			pr_doc = {
				"doctype": "Purchase Receipt",
				"items": [
					{
						"name": row_name,
						"item_code": item_code,
						"purchase_order_item": po.items[0].name,
						"price_list_rate": 175,
						"rate": 175,
					}
				],
			}
			ctx = frappe._dict(
				doctype="Purchase Receipt",
				supplier=po.supplier,
				company=po.company,
				currency=po.currency,
				conversion_rate=1.0,
				price_list=price_list,
				plc_conversion_rate=1.0,
				transaction_date=nowdate(),
				items=[
					frappe._dict(
						doctype="Purchase Receipt Item",
						parenttype="Purchase Receipt",
						item_code=item_code,
						child_docname=row_name,
						qty=1,
						uom=po.items[0].uom,
						stock_uom=po.items[0].stock_uom,
						conversion_factor=1.0,
					)
				],
			)

			result = apply_price_list(ctx, doc=pr_doc)
			self.assertEqual(flt(result["children"][0].get("price_list_rate")), 175)
		finally:
			frappe.db.set_single_value("Buying Settings", "maintain_same_rate", original)
			frappe.clear_cache(doctype="Buying Settings")

	def test_maintain_same_rate_keeps_source_discount_on_refetch(self):
		"""A mapped source row with a discount has rate != price_list_rate. Re-fetch must
		return the source's rate and discount, not just the pre-discount price, or the
		recomputed rate diverges from the reference and fails maintain-same-rate on save.
		"""
		from frappe.utils import flt

		from erpnext.buying.doctype.purchase_order.test_purchase_order import create_purchase_order

		item_code = "_Test Item"
		price_list = "_Test Buying Price List"

		original = frappe.db.get_single_value("Buying Settings", "maintain_same_rate")
		frappe.db.set_single_value("Buying Settings", "maintain_same_rate", 1)
		frappe.clear_cache(doctype="Buying Settings")

		try:
			# source PO carries the discount: list rate 100, 10% off, effective rate 90
			frappe.flags.dont_fetch_price_list_rate = True
			po = create_purchase_order(item_code=item_code, qty=1, do_not_save=True)
			po.buying_price_list = price_list
			po.items[0].price_list_rate = 100
			po.items[0].discount_percentage = 10
			po.items[0].rate = 90
			po.insert()
			po.submit()
			frappe.flags.dont_fetch_price_list_rate = False

			row_name = "pr-row-1"
			pr_doc = {
				"doctype": "Purchase Receipt",
				"items": [
					{"name": row_name, "item_code": item_code, "purchase_order_item": po.items[0].name}
				],
			}
			ctx = frappe._dict(
				item_code=item_code,
				doctype="Purchase Receipt",
				company=po.company,
				supplier=po.supplier,
				currency=po.currency,
				conversion_rate=1.0,
				price_list=price_list,
				price_list_currency=po.currency,
				plc_conversion_rate=1.0,
				warehouse="_Test Warehouse - _TC",
				uom=po.items[0].uom,
				stock_uom=po.items[0].stock_uom,
				qty=1,
				child_docname=row_name,
				is_return=0,
				is_internal_supplier=0,
				ignore_pricing_rule=1,
			)

			out = get_item_details(ctx, pr_doc)
			self.assertEqual(flt(out.get("price_list_rate")), 100)
			self.assertEqual(flt(out.get("rate")), 90)
			self.assertEqual(flt(out.get("discount_percentage")), 10)
		finally:
			frappe.db.set_single_value("Buying Settings", "maintain_same_rate", original)
			frappe.clear_cache(doctype="Buying Settings")
			frappe.flags.dont_fetch_price_list_rate = False

	def test_refetch_restores_source_rate_after_target_edit(self):
		"""Editing a mapped row's rate then re-fetching must restore the persisted source
		rate (read from the linked row), not lock in the edit, so the document still saves.
		"""
		from frappe.utils import flt

		from erpnext.buying.doctype.purchase_order.mapper import make_purchase_receipt
		from erpnext.buying.doctype.purchase_order.test_purchase_order import create_purchase_order

		item = "_Test Item"
		original = frappe.db.get_single_value("Buying Settings", "maintain_same_rate")
		original_action = frappe.db.get_single_value("Buying Settings", "maintain_same_rate_action")
		frappe.db.set_single_value("Buying Settings", "maintain_same_rate", 1)
		frappe.db.set_single_value("Buying Settings", "maintain_same_rate_action", "Stop")
		frappe.clear_cache(doctype="Buying Settings")

		try:
			po = create_purchase_order(item_code=item, qty=1, rate=90)
			pr = make_purchase_receipt(po.name)
			pr.insert()

			# user edits the mapped row to a non-source rate
			pr.items[0].price_list_rate = 200
			pr.items[0].rate = 200

			# a re-fetch must restore the persisted source (PO) rate, not keep the edit
			pr.process_item_selection(item_idx=pr.items[0].idx)
			self.assertEqual(flt(pr.items[0].rate), 90)
			pr.save()  # must not raise the maintain-same-rate check
		finally:
			frappe.db.set_single_value("Buying Settings", "maintain_same_rate", original)
			frappe.db.set_single_value("Buying Settings", "maintain_same_rate_action", original_action)
			frappe.clear_cache(doctype="Buying Settings")

	def test_rate_lock_source_lookup_checks_permission(self):
		"""The lock reads source pricing via a direct DB read, so it must not disclose a
		source document's pricing to a caller who cannot read that document.
		"""
		from erpnext.buying.doctype.purchase_order.test_purchase_order import create_purchase_order
		from erpnext.stock.get_item_details import get_rate_locked_source_row

		original = frappe.db.get_single_value("Buying Settings", "maintain_same_rate")
		frappe.db.set_single_value("Buying Settings", "maintain_same_rate", 1)
		frappe.clear_cache(doctype="Buying Settings")

		role, email = "_Test Role Without PO Access", "_test_rate_lock_probe@example.com"
		try:
			po = create_purchase_order(item_code="_Test Item", qty=1, rate=90)
			pr_doc = {
				"doctype": "Purchase Receipt",
				"items": [{"name": "r1", "item_code": "_Test Item", "purchase_order_item": po.items[0].name}],
			}
			ctx = frappe._dict(doctype="Purchase Receipt", child_docname="r1")

			# an authorized caller receives the source row
			self.assertIsNotNone(get_rate_locked_source_row(ctx.copy(), dict(pr_doc)))

			if not frappe.db.exists("Role", role):
				frappe.get_doc({"doctype": "Role", "role_name": role, "desk_access": 1}).insert(
					ignore_permissions=True
				)
			if not frappe.db.exists("User", email):
				frappe.get_doc(
					{
						"doctype": "User",
						"email": email,
						"first_name": "Probe",
						"send_welcome_email": 0,
						"roles": [{"role": role}],
					}
				).insert(ignore_permissions=True)

			frappe.set_user(email)
			# a caller who cannot read the Purchase Order gets nothing
			self.assertIsNone(get_rate_locked_source_row(ctx.copy(), dict(pr_doc)))
		finally:
			frappe.set_user("Administrator")
			frappe.db.set_single_value("Buying Settings", "maintain_same_rate", original)
			frappe.clear_cache(doctype="Buying Settings")

	@ERPNextTestSuite.change_settings("Buying Settings", {"maintain_same_rate": 1, "allow_multiple_items": 1})
	def test_rate_lock_checks_source_permission_once_per_document(self):
		from unittest.mock import patch

		from frappe.utils import add_days, nowdate

		from erpnext.buying.doctype.purchase_order.test_purchase_order import create_purchase_order
		from erpnext.stock.get_item_details import get_rate_locked_source_row

		po = create_purchase_order(
			rm_items=[
				{
					"item_code": "_Test Item",
					"warehouse": "_Test Warehouse - _TC",
					"qty": 1,
					"rate": 90,
					"schedule_date": add_days(nowdate(), 1),
				}
				for _ in range(2)
			]
		)

		with patch("frappe.has_permission", wraps=frappe.has_permission) as has_permission:
			for row in po.items:
				ctx = frappe._dict(doctype="Purchase Receipt", purchase_order_item=row.name)
				self.assertIsNotNone(get_rate_locked_source_row(ctx, {"doctype": "Purchase Receipt"}))

		has_permission.assert_called_once()

	def test_rate_lock_matches_unsaved_mapped_row(self):
		from erpnext.buying.doctype.purchase_order.test_purchase_order import create_purchase_order
		from erpnext.stock.get_item_details import get_rate_locked_source_row

		original = frappe.db.get_single_value("Buying Settings", "maintain_same_rate")
		frappe.db.set_single_value("Buying Settings", "maintain_same_rate", 1)
		frappe.clear_cache(doctype="Buying Settings")

		try:
			first_po = create_purchase_order(rate=100)
			second_po = create_purchase_order(rate=200)
			pr_doc = {
				"doctype": "Purchase Receipt",
				"items": [
					{"name": None, "purchase_order_item": first_po.items[0].name},
					{"name": None, "purchase_order_item": second_po.items[0].name},
				],
			}
			ctx = frappe._dict(
				doctype="Purchase Receipt",
				child_docname=None,
				purchase_order_item=second_po.items[0].name,
			)

			source_row = get_rate_locked_source_row(ctx, pr_doc)
			self.assertEqual(source_row.rate, 200)
		finally:
			frappe.db.set_single_value("Buying Settings", "maintain_same_rate", original)
			frappe.clear_cache(doctype="Buying Settings")

	@ERPNextTestSuite.change_settings("Buying Settings", {"maintain_same_rate": 1})
	def test_rate_lock_for_inter_company_supplier(self):
		from erpnext.accounts.doctype.sales_invoice.test_sales_invoice import create_internal_supplier
		from erpnext.buying.doctype.purchase_order.test_purchase_order import create_purchase_order
		from erpnext.stock.get_item_details import get_rate_locked_source_row

		supplier = create_internal_supplier("_Test Sister Supplier", "_Test Company 1", "_Test Company")
		po = create_purchase_order(supplier=supplier, rate=90)
		ctx = frappe._dict(
			doctype="Purchase Receipt", is_internal_supplier=1, purchase_order_item=po.items[0].name
		)
		pr_doc = {
			"doctype": "Purchase Receipt",
			"company": po.company,
			"represents_company": "_Test Company 1",
		}

		self.assertEqual(get_rate_locked_source_row(ctx.copy(), pr_doc).rate, 90)

		pr_doc["represents_company"] = po.company
		self.assertIsNone(get_rate_locked_source_row(ctx.copy(), pr_doc))

	@ERPNextTestSuite.change_settings("Selling Settings", {"maintain_same_sales_rate": 0})
	def test_mapped_row_keeps_source_rate_the_user_cannot_write(self):
		from erpnext.selling.doctype.sales_order.mapper import make_delivery_note
		from erpnext.selling.doctype.sales_order.test_sales_order import make_sales_order

		user = self.make_user_without_rate_access("Delivery Note Item")
		first_so = make_sales_order(price_list_rate=2000, discount_percentage=10)
		second_so = make_sales_order(price_list_rate=2000, discount_percentage=10)

		with as_user(user):
			dn = make_delivery_note(first_so.name).insert()
			dn = make_delivery_note(second_so.name, target_doc=dn).save()

		self.assertEqual([row.rate for row in dn.items], [1800, 1800])

	@ERPNextTestSuite.change_settings("Selling Settings", {"maintain_same_sales_rate": 0})
	def test_mapped_row_keeps_the_rate_of_the_document_it_was_mapped_from(self):
		from erpnext.selling.doctype.sales_order.mapper import make_delivery_note
		from erpnext.selling.doctype.sales_order.test_sales_order import make_sales_order
		from erpnext.stock.doctype.delivery_note.mapper import make_sales_invoice

		user = self.make_user_without_rate_access("Sales Invoice Item")
		dns = []
		for _ in range(2):
			dn = make_delivery_note(make_sales_order(rate=1800).name)
			dn.items[0].rate = 1700
			dns.append(dn.insert().submit())

		with as_user(user):
			si = make_sales_invoice(dns[0].name).insert()
			si = make_sales_invoice(dns[1].name, target_doc=si).save()

		self.assertEqual([row.rate for row in si.items], [1700, 1700])

	def test_return_row_keeps_source_rate_the_user_cannot_write(self):
		from erpnext.stock.doctype.delivery_note.mapper import make_sales_return
		from erpnext.stock.doctype.delivery_note.test_delivery_note import create_delivery_note

		user = self.make_user_without_rate_access("Delivery Note Item")
		dn = create_delivery_note(rate=1800)

		with as_user(user):
			return_dn = make_sales_return(dn.name).insert()
			return_dn.process_item_selection(item_idx=1)

		self.assertEqual(return_dn.items[0].rate, 1800)

	def test_return_row_in_another_uom_converts_the_source_rate(self):
		from erpnext.stock.doctype.delivery_note.test_delivery_note import create_delivery_note
		from erpnext.stock.doctype.item.test_item import make_item
		from erpnext.stock.get_item_details import get_rate_locked_source_row

		user = self.make_user_without_rate_access("Delivery Note Item")
		item = make_item(properties={"is_stock_item": 0, "uoms": [{"uom": "Box", "conversion_factor": 12}]})
		dn = create_delivery_note(item_code=item.name, qty=1, rate=2400, do_not_save=True)
		dn.items[0].update({"uom": "Box", "conversion_factor": 12})
		dn.submit()
		ctx = frappe._dict(
			doctype="Delivery Note",
			item_code=item.name,
			is_return=1,
			dn_detail=dn.items[0].name,
			uom="Nos",
			conversion_factor=1,
		)
		return_doc = {"doctype": "Delivery Note", "is_return": 1, "return_against": dn.name}

		with as_user(user):
			self.assertEqual(get_rate_locked_source_row(ctx, return_doc).rate, 200)

			ctx.update({"uom": "Box", "conversion_factor": 10})
			self.assertEqual(get_rate_locked_source_row(ctx, return_doc).rate, 2000)

			return_doc["return_against"] = None
			self.assertIsNone(get_rate_locked_source_row(ctx, return_doc))

	def test_receipt_in_another_uom_converts_the_invoice_rate(self):
		from erpnext.accounts.doctype.purchase_invoice.test_purchase_invoice import make_purchase_invoice
		from erpnext.stock.doctype.item.test_item import make_item
		from erpnext.stock.get_item_details import get_rate_locked_source_row

		user = self.make_user_without_rate_access("Purchase Receipt Item")
		item = make_item(properties={"is_stock_item": 1, "uoms": [{"uom": "Box", "conversion_factor": 12}]})
		pi = make_purchase_invoice(item_code=item.name, qty=1, rate=2400, do_not_save=True)
		pi.items[0].update({"uom": "Box", "conversion_factor": 12})
		pi.submit()
		ctx = frappe._dict(
			doctype="Purchase Receipt", item_code=item.name, purchase_invoice_item=pi.items[0].name
		)

		for same_rate in (0, 1):
			with self.change_settings("Buying Settings", {"maintain_same_rate": same_rate}), as_user(user):
				ctx.update({"uom": "Nos", "conversion_factor": 1})
				self.assertEqual(get_rate_locked_source_row(ctx, {"doctype": "Purchase Receipt"}).rate, 200)

				ctx.update({"uom": "Box", "conversion_factor": 10})
				self.assertEqual(get_rate_locked_source_row(ctx, {"doctype": "Purchase Receipt"}).rate, 2400)

				changed_item = frappe._dict(ctx, item_code="_Test Item")
				self.assertIsNone(get_rate_locked_source_row(changed_item, {"doctype": "Purchase Receipt"}))

	def test_maintain_same_rate_takes_the_order_rate_before_the_invoice_rate(self):
		from erpnext.accounts.doctype.purchase_invoice.test_purchase_invoice import make_purchase_invoice
		from erpnext.buying.doctype.purchase_order.test_purchase_order import create_purchase_order
		from erpnext.stock.get_item_details import get_rate_locked_source_row

		user = self.make_user_without_rate_access("Purchase Receipt Item")
		pi = make_purchase_invoice(rate=1600)
		po = create_purchase_order(rate=2000)
		pr = {"doctype": "Purchase Receipt"}
		ctx = frappe._dict(pr, item_code="_Test Item", purchase_invoice_item=pi.items[0].name)

		with self.change_settings("Buying Settings", {"maintain_same_rate": 1}):
			# only a user who cannot write the rate needs the invoice rate
			self.assertIsNone(get_rate_locked_source_row(ctx, pr))
			with as_user(user):
				invoice_row = get_rate_locked_source_row(ctx, pr)
			self.assertEqual(invoice_row.rate, 1600)
			self.assertFalse(invoice_row.skip_pricing_rules)

			ctx.purchase_order_item = po.items[0].name
			with as_user(user):
				self.assertEqual(get_rate_locked_source_row(ctx, pr).rate, 2000)

		with self.change_settings("Buying Settings", {"maintain_same_rate": 0}), as_user(user):
			self.assertEqual(get_rate_locked_source_row(ctx, pr).rate, 1600)

	@ERPNextTestSuite.change_settings("Selling Settings", {"maintain_same_sales_rate": 0})
	def test_order_in_another_currency_converts_the_quotation_rate(self):
		from erpnext.selling.doctype.quotation.test_quotation import make_quotation
		from erpnext.stock.get_item_details import get_rate_locked_source_row

		user = self.make_user_without_rate_access("Sales Order Item")
		quotation = make_quotation(rate=20, currency="USD", do_not_save=True)
		quotation.conversion_rate = 80
		quotation.submit()
		ctx = frappe._dict(
			doctype="Sales Order",
			item_code=quotation.items[0].item_code,
			company=quotation.company,
			quotation_item=quotation.items[0].name,
			prevdoc_docname=quotation.name,
			currency="INR",
			conversion_rate=1,
		)
		order = {"doctype": "Sales Order", "customer": quotation.party_name}

		with as_user(user):
			self.assertEqual(get_rate_locked_source_row(ctx, order).rate, 1600)

			ctx.update({"currency": "EUR", "conversion_rate": 0})
			with self.assertRaises(frappe.ValidationError):
				get_rate_locked_source_row(ctx, order)

	@ERPNextTestSuite.change_settings("Selling Settings", {"maintain_same_sales_rate": 0})
	def test_only_the_submitted_quotation_of_the_row_sets_the_rate(self):
		from erpnext.selling.doctype.quotation.test_quotation import make_quotation
		from erpnext.stock.get_item_details import get_rate_locked_source_row

		user = self.make_user_without_rate_access("Sales Order Item")
		quotation = make_quotation(rate=20, do_not_submit=True)
		ctx = frappe._dict(
			doctype="Sales Order",
			item_code=quotation.items[0].item_code,
			quotation_item=quotation.items[0].name,
			prevdoc_docname=quotation.name,
		)
		order = {"doctype": "Sales Order", "customer": quotation.party_name}

		with as_user(user):
			self.assertIsNone(get_rate_locked_source_row(ctx, order))

		quotation.submit()
		with as_user(user):
			self.assertEqual(get_rate_locked_source_row(ctx, order).rate, 20)

			self.assertIsNone(get_rate_locked_source_row(ctx, {**order, "customer": "_Test Customer 1"}))

			ctx.prevdoc_docname = None
			self.assertIsNone(get_rate_locked_source_row(ctx, order))

	@ERPNextTestSuite.change_settings("Buying Settings", {"maintain_same_rate": 0})
	def test_inter_company_row_keeps_the_counterpart_rate(self):
		from erpnext.selling.doctype.sales_order.test_sales_order import make_sales_order
		from erpnext.stock.get_item_details import get_rate_locked_source_row

		user = self.make_user_without_rate_access("Purchase Order Item", ["Purchase User", "Sales User"])
		company = "_Test Company with perpetual inventory"
		so, other_so = (
			make_sales_order(
				company=company, customer="_Test Internal Customer 2", warehouse="Stores - TCP1", rate=1800
			)
			for _ in range(2)
		)
		ctx = frappe._dict(
			doctype="Purchase Order",
			item_code=so.items[0].item_code,
			sales_order_item=so.items[0].name,
		)
		po = {"doctype": "Purchase Order", "company": company}

		with as_user(user):
			# a row that is only bought for the order must not take its selling rate
			self.assertIsNone(get_rate_locked_source_row(ctx, po))

			po["inter_company_order_reference"] = so.name
			self.assertEqual(get_rate_locked_source_row(ctx, po).rate, 1800)

			# an order for another company is not the counterpart
			self.assertIsNone(get_rate_locked_source_row(ctx, {**po, "company": "_Test Company"}))

			po["inter_company_order_reference"] = other_so.name
			self.assertIsNone(get_rate_locked_source_row(ctx, po))

	def test_pricing_rule_limit_uses_the_list_price_when_the_counterpart_has_none(self):
		from erpnext.accounts.doctype.pricing_rule.test_pricing_rule import make_pricing_rule
		from erpnext.buying.doctype.purchase_order.test_purchase_order import create_purchase_order
		from erpnext.stock.doctype.item.test_item import make_item

		user = self.make_user_without_rate_access("Sales Order Item", ["Purchase User", "Sales User"])
		company = "_Test Company with perpetual inventory"
		item_code = make_item(properties={"stock_uom": "Nos"}).name
		frappe.get_doc(
			doctype="Item Price", item_code=item_code, price_list="_Test Price List", price_list_rate=2000
		).insert()
		po = create_purchase_order(
			company=company,
			supplier="_Test Internal Supplier 2",
			warehouse="Stores - TCP1",
			item_code=item_code,
			qty=1,
			rate=1800,
		)
		po.items[0].db_set("price_list_rate", 0)
		# the company comes from the supplier, not from the copy on the order
		po.db_set("represents_company", None)
		make_pricing_rule(
			company=company, selling=1, item_code=item_code, min_amt=1900, discount_percentage=10
		)

		so = {"doctype": "Sales Order", "company": company, "inter_company_order_reference": po.name}
		ctx = frappe._dict(
			so,
			item_code=item_code,
			qty=1,
			uom="Nos",
			conversion_factor=1,
			currency="INR",
			conversion_rate=1,
			price_list="_Test Price List",
			price_list_currency="INR",
			plc_conversion_rate=1,
			transaction_date=today(),
			purchase_order_item=po.items[0].name,
		)

		with as_user(user):
			details = get_item_details(ctx, so)

		self.assertEqual(details.price_list_rate, 1800)
		self.assertEqual(details.discount_percentage, 10)

	def make_user_without_rate_access(
		self, item_doctype, roles=("Stock User", "Sales User", "Accounts User")
	):
		from frappe.custom.doctype.property_setter.property_setter import make_property_setter

		for fieldname in ("price_list_rate", "discount_percentage", "discount_amount", "rate"):
			make_property_setter(item_doctype, fieldname, "permlevel", 1, "Int")
		self.addCleanup(frappe.clear_cache, doctype=item_doctype)
		return make_fenced_user("_test_rate_permlevel_user@example.com", roles)

	@ERPNextTestSuite.change_settings("Selling Settings", {"maintain_same_sales_rate": 1})
	def test_delivery_note_to_sales_invoice_keeps_item_rates(self):
		from erpnext.stock.doctype.delivery_note.mapper import make_sales_invoice
		from erpnext.stock.doctype.delivery_note.test_delivery_note import create_delivery_note

		first_item, first_batches = self.make_batched_item_with_stock([1])
		second_item, second_batches = self.make_batched_item_with_stock([1])
		dn = create_delivery_note(
			item_code=first_item,
			qty=1,
			rate=100,
			batch_no=first_batches[0],
			use_serial_batch_fields=1,
			do_not_save=True,
		)
		dn.append(
			"items",
			{
				"item_code": second_item,
				"warehouse": "_Test Warehouse - _TC",
				"qty": 1,
				"rate": 200,
				"conversion_factor": 1,
				"batch_no": second_batches[0],
				"use_serial_batch_fields": 1,
			},
		)
		dn.insert()
		dn.submit()

		si = make_sales_invoice(dn.name)
		self.assertEqual([item.rate for item in si.items], [100, 200])

	@ERPNextTestSuite.change_settings(
		"Selling Settings", {"maintain_same_sales_rate": 1, "maintain_same_rate_action": "Stop"}
	)
	@ERPNextTestSuite.change_settings(
		"Stock Settings", {"auto_create_serial_and_batch_bundle_for_outward": 1}
	)
	def test_auto_picked_batch_keeps_sales_order_rate(self):
		from erpnext.selling.doctype.sales_order.mapper import make_delivery_note
		from erpnext.selling.doctype.sales_order.test_sales_order import make_sales_order

		item_code, batches = self.make_batched_item_with_stock([1])
		frappe.get_doc(
			{
				"doctype": "Item Price",
				"price_list": "Standard Selling",
				"item_code": item_code,
				"batch_no": batches[0],
				"price_list_rate": 200,
			}
		).insert()

		so = make_sales_order(item_code=item_code, qty=1, rate=100)
		dn = make_delivery_note(so.name)
		dn.items[0].use_serial_batch_fields = 1
		dn.save()

		self.assertEqual(dn.items[0].batch_no, batches[0])
		self.assertEqual(dn.items[0].rate, 100)

	def make_batched_item_with_stock(self, quantities, uoms=None, **properties):
		from erpnext.stock.doctype.item.test_item import make_item
		from erpnext.stock.doctype.serial_and_batch_bundle.test_serial_and_batch_bundle import (
			get_batch_from_bundle,
		)
		from erpnext.stock.doctype.stock_entry.test_stock_entry import make_stock_entry

		properties.update({"has_batch_no": 1, "create_new_batch": 1, "batch_number_series": "FBQ-.#####"})
		item_code = make_item(properties=properties, uoms=uoms).name
		batches = []
		for qty in quantities:
			se = make_stock_entry(
				item_code=item_code, target="_Test Warehouse - _TC", qty=qty, basic_rate=100
			)
			batches.append(get_batch_from_bundle(se.items[0].serial_and_batch_bundle))

		return item_code, batches

	def get_item_details_for_row(self, item_code, qty, items=None, batch_no=None, **fields):
		ctx = frappe._dict(
			{
				"doctype": "Delivery Note",
				"item_code": item_code,
				"company": "_Test Company",
				"warehouse": "_Test Warehouse - _TC",
				"qty": qty,
				"batch_no": batch_no,
				"use_serial_batch_fields": 1,
				"price_list": "_Test Price List",
				"currency": "INR",
				"conversion_rate": 1.0,
				"price_list_currency": "INR",
				"plc_conversion_rate": 1.0,
				"ignore_pricing_rule": 1,
				**fields,
			}
		)
		doc = {"doctype": "Delivery Note", "selling_price_list": "_Test Price List", "items": items or []}
		return get_item_details(ctx, doc=doc)

	def get_picked_batch_no(self, item_code, qty, items=None):
		return self.get_item_details_for_row(item_code, qty, items).get("batch_no")

	def test_batch_no_set_only_when_first_batch_covers_qty(self):
		from erpnext.stock.doctype.delivery_note.test_delivery_note import create_delivery_note

		item_code, batches = self.make_batched_item_with_stock([2, 3, 14])
		first_batch_row = [{"batch_no": batches[0], "qty": 2, "stock_qty": 2}]

		with self.change_settings(
			"Stock Settings",
			{"pick_serial_and_batch_based_on": "FIFO", "auto_create_serial_and_batch_bundle_for_outward": 1},
		):
			self.assertEqual(self.get_picked_batch_no(item_code, 2), batches[0])
			self.assertEqual(self.get_picked_batch_no(item_code, 3, items=first_batch_row), batches[1])
			self.assertIsNone(self.get_picked_batch_no(item_code, 5))
			self.assertIsNone(self.get_picked_batch_no(item_code, 20))

			dn = create_delivery_note(item_code=item_code, qty=5, use_serial_batch_fields=1)
			dn.reload()
			entries = frappe.get_all(
				"Serial and Batch Entry", {"parent": dn.items[0].serial_and_batch_bundle}, ["batch_no", "qty"]
			)
			self.assertEqual({d.batch_no: d.qty for d in entries}, {batches[0]: -2, batches[1]: -3})

	def test_serial_nos_picked_across_batches_when_no_batch_covers_qty(self):
		from erpnext.stock.doctype.delivery_note.test_delivery_note import create_delivery_note
		from erpnext.stock.doctype.serial_and_batch_bundle.test_serial_and_batch_bundle import (
			get_serial_numbers_from_bundle,
		)

		item_code, batches = self.make_batched_item_with_stock(
			[2, 3], has_serial_no=1, serial_no_series="FBQ-SN-.#####"
		)

		with self.change_settings(
			"Stock Settings",
			{"pick_serial_and_batch_based_on": "FIFO", "auto_create_serial_and_batch_bundle_for_outward": 1},
		):
			details = self.get_item_details_for_row(item_code, 5)
			self.assertIsNone(details.get("batch_no"))
			self.assertFalse(details.get("serial_no"))

			dn = create_delivery_note(item_code=item_code, qty=5, use_serial_batch_fields=1)
			dn.reload()
			self.assertEqual(len(get_serial_numbers_from_bundle(dn.items[0].serial_and_batch_bundle)), 5)

	def test_serial_nos_auto_picked_from_selected_batch(self):
		from erpnext.stock.doctype.delivery_note.test_delivery_note import create_delivery_note

		item_code, batches = self.make_batched_item_with_stock(
			[2, 3], has_serial_no=1, serial_no_series="SBP-SN-.#####"
		)

		with self.change_settings(
			"Stock Settings",
			{"pick_serial_and_batch_based_on": "FIFO", "auto_create_serial_and_batch_bundle_for_outward": 1},
		):
			details = self.get_item_details_for_row(item_code, 3, batch_no=batches[1])
			self.assertFalse(details.get("serial_no"))

			dn = create_delivery_note(
				item_code=item_code, qty=3, use_serial_batch_fields=1, batch_no=batches[1]
			)
			dn.reload()
			self.assertFalse(dn.items[0].serial_no)

			entries = frappe.get_all(
				"Serial and Batch Entry",
				{"parent": dn.items[0].serial_and_batch_bundle},
				["serial_no", "batch_no"],
			)
			self.assertEqual(len({d.serial_no for d in entries if d.serial_no}), 3)
			self.assertEqual({d.batch_no for d in entries}, {batches[1]})

	def test_reserved_serial_nos_picked_for_sales_order_delivery(self):
		from erpnext.selling.doctype.sales_order.mapper import make_delivery_note
		from erpnext.selling.doctype.sales_order.test_sales_order import make_sales_order
		from erpnext.stock.doctype.serial_and_batch_bundle.test_serial_and_batch_bundle import (
			get_serial_numbers_from_bundle,
		)

		item_code, batches = self.make_batched_item_with_stock(
			[2], has_serial_no=1, serial_no_series="SRV-SN-.#####"
		)

		with self.change_settings(
			"Stock Settings",
			{
				"pick_serial_and_batch_based_on": "FIFO",
				"auto_create_serial_and_batch_bundle_for_outward": 1,
				"enable_stock_reservation": 1,
				"allow_negative_stock": 0,
			},
		):
			so = make_sales_order(
				item_code=item_code, warehouse="_Test Warehouse - _TC", qty=2, rate=100, do_not_submit=True
			)
			so.reserve_stock = 1
			so.items[0].reserve_stock = 1
			so.submit()

			dn = make_delivery_note(so.name)
			dn.items[0].use_serial_batch_fields = 1
			dn.items[0].serial_no = None
			dn.insert()
			self.assertFalse(dn.items[0].serial_no)

			dn.submit()
			self.assertEqual(len(get_serial_numbers_from_bundle(dn.items[0].serial_and_batch_bundle)), 2)

	@ERPNextTestSuite.change_settings("Selling Settings", {"allow_multiple_items": 1})
	def test_rows_of_same_item_get_different_serial_nos(self):
		from erpnext.stock.doctype.delivery_note.test_delivery_note import create_delivery_note

		item_code, batches = self.make_batched_item_with_stock(
			[5], has_serial_no=1, serial_no_series="SRD-SN-.#####"
		)

		with self.change_settings(
			"Stock Settings",
			{"pick_serial_and_batch_based_on": "FIFO", "auto_create_serial_and_batch_bundle_for_outward": 1},
		):
			dn = create_delivery_note(
				item_code=item_code, qty=2, use_serial_batch_fields=1, do_not_submit=True
			)
			first_row = dn.items[0].as_dict()
			dn.append("items", {k: v for k, v in first_row.items() if k not in ("name", "idx")})
			dn.save()
			dn.submit()

			picked = frappe.get_all(
				"Serial and Batch Entry",
				{"parent": ("in", [row.serial_and_batch_bundle for row in dn.items])},
				pluck="serial_no",
			)
			self.assertEqual(len(picked), 4)
			self.assertEqual(len(set(picked)), 4)

	def test_serial_nos_picked_for_float_noise_stock_qty(self):
		from erpnext.stock.doctype.item.test_item import make_item
		from erpnext.stock.doctype.stock_entry.test_stock_entry import make_stock_entry

		item_code = make_item(
			properties={
				"has_serial_no": 1,
				"serial_no_series": "FNS-SN-.#####",
				"stock_uom": "Nos",
				"uoms": [
					{"uom": "Nos", "conversion_factor": 1},
					{"uom": "_Test UOM 1", "conversion_factor": 100},
				],
			}
		).name
		make_stock_entry(item_code=item_code, target="_Test Warehouse - _TC", qty=100, basic_rate=100)

		with self.change_settings("Stock Settings", {"auto_create_serial_and_batch_bundle_for_outward": 1}):
			details = self.get_item_details_for_row(item_code, 0.57, uom="_Test UOM 1", conversion_factor=100)

		self.assertEqual(details.stock_qty, 57)
		self.assertEqual(len(details.serial_no.split()), 57)

	def test_reserved_serial_nos_follow_selected_batch(self):
		from erpnext.selling.doctype.sales_order.mapper import make_delivery_note
		from erpnext.selling.doctype.sales_order.test_sales_order import make_sales_order

		item_code, batches = self.make_batched_item_with_stock(
			[2, 2], has_serial_no=1, serial_no_series="SRB-SN-.#####"
		)

		with self.change_settings(
			"Stock Settings",
			{
				"pick_serial_and_batch_based_on": "FIFO",
				"auto_create_serial_and_batch_bundle_for_outward": 1,
				"enable_stock_reservation": 1,
				"allow_negative_stock": 0,
			},
		):
			so = make_sales_order(
				item_code=item_code, warehouse="_Test Warehouse - _TC", qty=4, rate=100, do_not_submit=True
			)
			so.reserve_stock = 1
			so.items[0].reserve_stock = 1
			so.submit()

			dn = make_delivery_note(so.name)
			dn.items[0].update(
				{"qty": 2, "use_serial_batch_fields": 1, "batch_no": batches[1], "serial_no": None}
			)
			dn.insert()
			dn.submit()

			picked_batches = frappe.get_all(
				"Serial and Batch Entry", {"parent": dn.items[0].serial_and_batch_bundle}, pluck="batch_no"
			)
			self.assertEqual(picked_batches, [batches[1], batches[1]])

	def test_item_row_and_product_bundle_get_different_serial_nos(self):
		from erpnext.selling.doctype.product_bundle.test_product_bundle import make_product_bundle
		from erpnext.stock.doctype.delivery_note.test_delivery_note import create_delivery_note
		from erpnext.stock.doctype.item.test_item import make_item

		item_code, batches = self.make_batched_item_with_stock(
			[3], has_serial_no=1, serial_no_series="SPB-SN-.#####"
		)
		bundle_item = make_item(properties={"is_stock_item": 0}).name
		make_product_bundle(bundle_item, [item_code])

		with self.change_settings(
			"Stock Settings",
			{
				"pick_serial_and_batch_based_on": "FIFO",
				"auto_create_serial_and_batch_bundle_for_outward": 1,
				"use_serial_batch_fields": 1,
			},
		):
			dn = create_delivery_note(
				item_code=item_code, qty=1, use_serial_batch_fields=1, do_not_submit=True
			)
			first_row = dn.items[0].as_dict()
			dn.append(
				"items",
				{k: v for k, v in first_row.items() if k not in ("name", "idx", "batch_no", "serial_no")}
				| {"item_code": bundle_item, "item_name": bundle_item},
			)
			dn.save()
			dn.submit()
			dn.reload()

			bundles = [
				row.serial_and_batch_bundle
				for row in dn.items + dn.packed_items
				if row.serial_and_batch_bundle
			]
			picked = frappe.get_all("Serial and Batch Entry", {"parent": ("in", bundles)}, pluck="serial_no")
			self.assertEqual(len(picked), 2)
			self.assertEqual(len(set(picked)), 2)

	def test_same_document_rows_reduce_batch_by_stock_qty(self):
		item_code, batches = self.make_batched_item_with_stock(
			[10], uoms=[{"uom": "Box", "conversion_factor": 5}]
		)
		box_row = [{"batch_no": batches[0], "uom": "Box", "qty": 1, "stock_qty": 5}]

		with self.change_settings(
			"Stock Settings",
			{"pick_serial_and_batch_based_on": "FIFO", "auto_create_serial_and_batch_bundle_for_outward": 1},
		):
			self.assertEqual(self.get_picked_batch_no(item_code, 5, items=box_row), batches[0])
			self.assertIsNone(self.get_picked_batch_no(item_code, 6, items=box_row))

	def test_price_not_uom_dependent_is_applied_to_item_rows(self):
		"""An Item Price saved for the stock UOM is scaled to the row UOM unless the Price List
		is marked Price Not UOM Dependent."""
		item_code = self.make_multi_uom_item()
		price_list = self.make_selling_price_list("_Test UOM Price List")
		self.make_item_price(item_code, price_list.name, 100)

		for not_uom_dependent, expected_rate in ((0, 1000), (1, 100)):
			with self.subTest(price_not_uom_dependent=not_uom_dependent):
				price_list.price_not_uom_dependent = not_uom_dependent
				price_list.save()
				details = get_item_details(self.get_uom_rate_context(item_code, price_list.name))
				self.assertEqual(details.price_list_rate, expected_rate)

	def test_party_price_in_stock_uom_comes_before_general_price_in_row_uom(self):
		from erpnext.stock.get_item_details import apply_price_list

		item_code = self.make_multi_uom_item()
		price_list = self.make_selling_price_list("_Test UOM Price List")
		self.make_item_price(item_code, price_list.name, 100, uom="_Test UOM 1")
		self.make_item_price(item_code, price_list.name, 8, uom="_Test UOM", customer="_Test Customer")

		details = get_item_details(self.get_uom_rate_context(item_code, price_list.name))

		self.assertEqual(details.price_list_rate, 80)

		# the bulk path must resolve a missing conversion factor before pricing
		row = frappe._dict(
			doctype="Sales Order Item", item_code=item_code, uom="_Test UOM 1", stock_uom="_Test UOM", qty=1
		)
		ctx = self.get_uom_rate_context(item_code, price_list.name)
		ctx.pop("conversion_factor")
		ctx.items = [row]
		self.assertEqual(apply_price_list(ctx)["children"][0].price_list_rate, 80)

	def test_party_price_in_stock_uom_fits_packing_unit_in_stock_qty(self):
		item_code = self.make_multi_uom_item()
		price_list = self.make_selling_price_list("_Test UOM Price List")
		self.make_item_price(item_code, price_list.name, 9, uom="_Test UOM")
		self.make_item_price(item_code, price_list.name, 100, uom="_Test UOM 1")
		self.make_item_price(
			item_code, price_list.name, 8, uom="_Test UOM", customer="_Test Customer", packing_unit=10
		)

		for qty, expected_rate in ((1, 80), (1.5, 100)):
			with self.subTest(qty=qty):
				ctx = self.get_uom_rate_context(item_code, price_list.name)
				ctx.qty = qty
				self.assertEqual(get_item_details(ctx).price_list_rate, expected_rate)

	def test_party_price_in_stock_uom_packing_unit_uses_row_stock_qty_precision(self):
		from unittest.mock import patch

		from erpnext.stock.get_item_details import apply_price_list

		item_code = self.make_multi_uom_item()
		price_list = self.make_selling_price_list("_Test UOM Price List")
		self.make_item_price(item_code, price_list.name, 100, uom="_Test UOM 1")
		self.make_item_price(
			item_code, price_list.name, 8, uom="_Test UOM", customer="_Test Customer", packing_unit=10
		)
		ctx = self.get_uom_rate_context(item_code, price_list.name)
		# stock qty 9.99996 falls short of the packing unit at a stock qty precision of 6
		ctx.qty = 0.999996

		get_precision = frappe.get_precision

		def get_row_precision(doctype, fieldname, *args, **kwargs):
			if (doctype, fieldname) == ("Sales Order Item", "stock_qty"):
				return 6
			return get_precision(doctype, fieldname, *args, **kwargs)

		with patch("frappe.get_precision", side_effect=get_row_precision):
			self.assertEqual(get_item_details(ctx.copy()).price_list_rate, 100)

			ctx.items = [
				frappe._dict(
					doctype="Sales Order Item",
					item_code=item_code,
					uom="_Test UOM 1",
					stock_uom="_Test UOM",
					conversion_factor=10,
					qty=ctx.qty,
				)
			]
			self.assertEqual(apply_price_list(ctx)["children"][0].price_list_rate, 100)

	def test_party_price_in_stock_uom_for_a_context_without_a_row_doctype(self):
		from erpnext.stock.get_item_details import get_price_list_rate_for

		item_code = self.make_multi_uom_item()
		price_list = self.make_selling_price_list("_Test UOM Price List")
		self.make_item_price(item_code, price_list.name, 100, uom="_Test UOM 1")
		self.make_item_price(item_code, price_list.name, 8, uom="_Test UOM", customer="_Test Customer")
		ctx = dict(self.get_uom_rate_context(item_code, price_list.name), stock_uom="_Test UOM")

		# a plain dict without a doctype, and a doctype whose rows have no stock qty
		for doctype in (None, "Blanket Order"):
			with self.subTest(doctype=doctype):
				self.assertEqual(get_price_list_rate_for(dict(ctx, doctype=doctype), item_code), 80)

	def test_party_price_in_stock_uom_packing_unit_skips_a_stock_qty_rounding_to_zero(self):
		from erpnext.stock.get_item_details import get_price_list_rate_for

		item_code = self.make_multi_uom_item()
		price_list = self.make_selling_price_list("_Test UOM Price List")
		self.make_item_price(item_code, price_list.name, 100, uom="_Test UOM 1")
		self.make_item_price(
			item_code, price_list.name, 8, uom="_Test UOM", customer="_Test Customer", packing_unit=1
		)
		ctx = self.get_uom_rate_context(item_code, price_list.name)
		# the stock qty rounds to 0 at any stock qty precision
		ctx.update(stock_uom="_Test UOM", conversion_factor=1e-10)

		self.assertEqual(get_price_list_rate_for(ctx, item_code), 100)

	def test_fallback_price_list_uses_its_own_uom_setting(self):
		item_code = self.make_multi_uom_item()
		selected_list = self.make_selling_price_list("_Test UOM Price List", not_uom_dependent=1)
		default_list = self.make_selling_price_list("_Test UOM Default Price List", not_uom_dependent=0)
		self.make_item_price(item_code, default_list.name, 100)

		with self.change_settings(
			"Selling Settings",
			{"fallback_to_default_price_list": 1, "selling_price_list": default_list.name},
		):
			details = get_item_details(self.get_uom_rate_context(item_code, selected_list.name))

		self.assertEqual(details.price_list_rate, 1000)

	def test_last_purchase_rate_fallback_in_row_uom(self):
		item_code = self.make_item_with_last_purchase_fallback()

		details = get_item_details(
			{
				"item_code": item_code,
				"company": "_Test Company",
				"supplier": "_Test Supplier 1",
				"doctype": "Purchase Order",
				"currency": "INR",
				"conversion_rate": 1,
				"price_list": "Standard Buying",
				"price_list_currency": "INR",
				"plc_conversion_rate": 1,
				"uom": "_Test UOM 1",
				"conversion_factor": 10,
				"qty": 1,
			}
		)

		self.assertEqual(details.rate, 100)

	def test_apply_price_list_fallback_without_conversion_factor(self):
		from erpnext.stock.get_item_details import apply_price_list

		item_code = self.make_item_with_last_purchase_fallback()

		details = apply_price_list(
			{
				"doctype": "Purchase Order",
				"company": "_Test Company",
				"supplier": "_Test Supplier 1",
				"currency": "INR",
				"conversion_rate": 1,
				"buying_price_list": "Standard Buying",
				"price_list_currency": "INR",
				"plc_conversion_rate": 1,
				"items": [
					{
						"doctype": "Purchase Order Item",
						"item_code": item_code,
						"uom": "_Test UOM 1",
						"stock_uom": "_Test UOM",
						"qty": 1,
					}
				],
			}
		)

		self.assertEqual(details["children"][0].rate, 100)

	def make_item_with_last_purchase_fallback(self) -> str:
		from erpnext.buying.doctype.purchase_order.test_purchase_order import create_purchase_order

		item_code = self.make_multi_uom_item()
		create_purchase_order(item_code=item_code, qty=10, rate=10)
		# a zero price makes the row fall back to the last purchase rate
		frappe.db.delete("Item Price", {"item_code": item_code})
		self.make_item_price(item_code, "Standard Buying", 0)
		return item_code

	def test_exchange_rates_follow_the_doctype_side(self):
		for exchange_rate, for_buying in ((90, 1), (95, 0)):
			frappe.get_doc(
				{
					"doctype": "Currency Exchange",
					"date": today(),
					"from_currency": "EUR",
					"to_currency": "INR",
					"exchange_rate": exchange_rate,
					"for_buying": for_buying,
					"for_selling": not for_buying,
				}
			).insert()
		price_list = frappe.get_doc(
			{"doctype": "Price List", "price_list_name": "_Test EUR Buying", "currency": "EUR", "buying": 1}
		).insert()

		details = get_price_list_currency_and_exchange_rate(
			frappe._dict(
				doctype="Supplier Quotation",
				price_list=price_list.name,
				company="_Test Company",
				transaction_date=today(),
			)
		)

		self.assertEqual(details.plc_conversion_rate, 90)

		for doctype, expected_rate in (("Supplier Quotation", 90), ("Sales Order", 95)):
			ctx = frappe._dict(
				doctype=doctype,
				company="_Test Company",
				currency="EUR",
				conversion_rate=1,
				transaction_date=today(),
			)
			validate_conversion_rate(ctx, frappe.get_meta(doctype))
			self.assertEqual(ctx.conversion_rate, expected_rate)

	def make_multi_uom_item(self) -> str:
		from erpnext.stock.doctype.item.test_item import make_item

		return make_item(
			properties={
				"stock_uom": "_Test UOM",
				"uoms": [
					{"uom": "_Test UOM", "conversion_factor": 1},
					{"uom": "_Test UOM 1", "conversion_factor": 10},
				],
			}
		).name

	def make_selling_price_list(self, name: str, not_uom_dependent: int = 0):
		price_list = frappe.get_doc(
			{"doctype": "Price List", "price_list_name": name, "currency": "INR", "selling": 1}
		).insert(ignore_if_duplicate=True)
		price_list.price_not_uom_dependent = not_uom_dependent
		return price_list.save()

	def make_item_price(self, item_code: str, price_list: str, rate: float, **fields) -> None:
		frappe.get_doc(
			{
				"doctype": "Item Price",
				"item_code": item_code,
				"price_list": price_list,
				"price_list_rate": rate,
				**fields,
			}
		).insert()

	def get_uom_rate_context(self, item_code: str, price_list: str) -> frappe._dict:
		return frappe._dict(
			{
				"item_code": item_code,
				"company": "_Test Company",
				"customer": "_Test Customer",
				"currency": "INR",
				"conversion_rate": 1.0,
				"price_list": price_list,
				"price_list_currency": "INR",
				"plc_conversion_rate": 1.0,
				"doctype": "Sales Order",
				"uom": "_Test UOM 1",
				"conversion_factor": 10,
				"ignore_pricing_rule": 1,
				"qty": 1,
			}
		)

	@ERPNextTestSuite.change_settings("Currency Exchange Settings", {"disabled": 1})
	def test_missing_price_list_exchange_rate_is_not_taken_as_1(self):
		frappe.db.delete("Currency Exchange", {"from_currency": "EUR", "to_currency": "INR"})
		frappe.db.delete("Currency Exchange", {"from_currency": "INR", "to_currency": "EUR"})
		price_list = frappe.get_doc(
			{"doctype": "Price List", "price_list_name": "_Test EUR Selling", "currency": "EUR", "selling": 1}
		).insert()
		self.make_item_price("_Test Item", price_list.name, 100)
		ctx = frappe._dict(
			item_code="_Test Item",
			doctype="Sales Order",
			company="_Test Company",
			customer="_Test Customer",
			currency="INR",
			conversion_rate=1,
			price_list=price_list.name,
			transaction_date=today(),
			qty=1,
		)

		self.assertEqual(get_price_list_currency_and_exchange_rate(ctx).plc_conversion_rate, 0)
		with self.assertRaises(frappe.ValidationError):
			get_item_details(ctx)

		# a price list in the transaction currency takes its exchange rate
		ctx.update(currency="EUR", conversion_rate=90)
		self.assertEqual(get_price_list_currency_and_exchange_rate(ctx).plc_conversion_rate, 90)

	@ERPNextTestSuite.change_settings("Currency Exchange Settings", {"disabled": 1})
	def test_apply_price_list_returns_currency_when_exchange_rate_is_missing(self):
		"""The form needs the new price list currency to show the exchange rate field."""
		self.assert_exchange_rate_can_be_entered()

	@ERPNextTestSuite.change_settings("Currency Exchange Settings", {"disabled": 1})
	def test_missing_exchange_rate_with_a_removed_rate_pricing_rule(self):
		"""Dropping a Rate rule must not ask for the exchange rate before the form can show the field."""
		from erpnext.accounts.doctype.pricing_rule.test_pricing_rule import make_pricing_rule

		rule = make_pricing_rule(selling=1, rate_or_discount="Rate", rate=5)
		rule.for_price_list = "_Test Price List"
		rule.save()

		self.assert_exchange_rate_can_be_entered(pricing_rules=frappe.as_json([rule.name]), price_list_rate=5)

	@ERPNextTestSuite.change_settings("Currency Exchange Settings", {"disabled": 1})
	def test_missing_exchange_rate_does_not_hold_back_a_row_without_a_price(self):
		"""Its pricing rules do not need the exchange rate, so the old price list's discount goes."""
		from erpnext.accounts.doctype.pricing_rule.test_pricing_rule import make_pricing_rule
		from erpnext.stock.doctype.item.test_item import make_item
		from erpnext.stock.get_item_details import apply_price_list

		price_list = frappe.get_doc(
			{"doctype": "Price List", "price_list_name": "_Test EUR Selling", "currency": "EUR", "selling": 1}
		).insert()
		item_code = make_item(properties={"is_stock_item": 0}).name
		rule = make_pricing_rule(selling=1, item_code=item_code, discount_percentage=10)
		rule.for_price_list = "_Test Price List"
		rule.save()

		result = apply_price_list(
			frappe._dict(
				doctype="Sales Order",
				company="_Test Company",
				customer="_Test Customer",
				currency="INR",
				conversion_rate=1,
				price_list=price_list.name,
				price_list_currency="INR",
				transaction_date=today(),
				items=[
					frappe._dict(
						doctype="Sales Order Item",
						parenttype="Sales Order",
						item_code=item_code,
						uom="Nos",
						stock_uom="Nos",
						qty=1,
						price_list_rate=40,
						discount_percentage=10,
						pricing_rules=frappe.as_json([rule.name]),
					)
				],
			)
		)
		row = result["children"][0]
		self.assertEqual((row.rate, row.discount_percentage, row.pricing_rules), (40, 0, ""))

	def test_missing_exchange_rate_is_looked_up_once_for_all_rows(self):
		from unittest.mock import patch

		from erpnext.selling.doctype.sales_order.test_sales_order import make_sales_order
		from erpnext.stock.doctype.item.test_item import make_item

		price_list = frappe.get_doc(
			{"doctype": "Price List", "price_list_name": "_Test EUR Selling", "currency": "EUR", "selling": 1}
		).insert()
		item_code = make_item(properties={"is_stock_item": 0}).name
		so = make_sales_order(
			item_list=[{"item_code": item_code, "qty": 1, "rate": 5} for _ in range(3)], do_not_save=True
		)
		so.selling_price_list = price_list.name
		so.price_list_currency = None
		so.plc_conversion_rate = 0

		lookups = []

		def no_rate(from_currency, to_currency, *args, **kwargs):
			if from_currency == to_currency:
				return 1
			lookups.append(from_currency)
			return 0

		with (
			patch("erpnext.controllers.accounts_controller.get_exchange_rate", side_effect=no_rate),
			patch("erpnext.stock.get_item_details.get_exchange_rate", side_effect=no_rate),
		):
			so.set_missing_values(for_validate=True)

		self.assertEqual(lookups, ["EUR"])

	@ERPNextTestSuite.change_settings(
		"Selling Settings", {"fallback_to_default_price_list": 1, "selling_price_list": "Standard Selling"}
	)
	def test_missing_exchange_rate_does_not_block_the_fallback_price_list(self):
		from erpnext.stock.doctype.item.test_item import make_item

		price_list = frappe.get_doc(
			{"doctype": "Price List", "price_list_name": "_Test EUR Selling", "currency": "EUR", "selling": 1}
		).insert()
		item_code = make_item(properties={"is_stock_item": 0}).name
		self.make_item_price(item_code, "Standard Selling", 70)

		details = get_item_details(
			frappe._dict(
				item_code=item_code,
				doctype="Sales Order",
				company="_Test Company",
				customer="_Test Customer",
				currency="INR",
				conversion_rate=1,
				price_list=price_list.name,
				price_list_currency="EUR",
				plc_conversion_rate=0,
				transaction_date=today(),
				qty=1,
			)
		)
		self.assertEqual(details.price_list_rate, 70)

	def assert_exchange_rate_can_be_entered(self, **row) -> None:
		from erpnext.stock.get_item_details import apply_price_list

		frappe.db.delete("Currency Exchange", {"from_currency": "EUR", "to_currency": "INR"})
		frappe.db.delete("Currency Exchange", {"from_currency": "INR", "to_currency": "EUR"})
		price_list = frappe.get_doc(
			{"doctype": "Price List", "price_list_name": "_Test EUR Selling", "currency": "EUR", "selling": 1}
		).insert()
		self.make_item_price("_Test Item", price_list.name, 100)

		def apply(price_list_currency, plc_conversion_rate):
			return apply_price_list(
				frappe._dict(
					doctype="Sales Order",
					company="_Test Company",
					customer="_Test Customer",
					currency="INR",
					conversion_rate=1,
					price_list=price_list.name,
					price_list_currency=price_list_currency,
					plc_conversion_rate=plc_conversion_rate,
					transaction_date=today(),
					items=[
						frappe._dict(
							doctype="Sales Order Item",
							parenttype="Sales Order",
							item_code="_Test Item",
							uom="_Test UOM",
							stock_uom="_Test UOM",
							conversion_factor=1,
							qty=1,
							**row,
						)
					],
				)
			)

		# the price list was just changed from an INR one, so the form has cleared the rate
		result = apply("INR", "")
		self.assertEqual(result["parent"].price_list_currency, "EUR")
		self.assertEqual(result["parent"].plc_conversion_rate, 0)
		self.assertEqual(result["children"], [])

		# the user types the rate
		result = apply("EUR", 0.5)
		self.assertEqual(result["children"][0].price_list_rate, 50)

	def test_apply_price_list_keeps_normalised_transaction_type_for_rows(self):
		"""A row in `items` must not replace the context's transaction type, which the
		Pricing Rule query uses as a column name."""
		from unittest.mock import patch

		from erpnext.accounts.doctype.pricing_rule import utils as pricing_rule_utils
		from erpnext.accounts.doctype.pricing_rule.test_pricing_rule import make_pricing_rule
		from erpnext.stock.get_item_details import apply_price_list

		pricing_rule = make_pricing_rule(
			title="_Test Row Transaction Type Rule", selling=1, discount_percentage=10
		)
		self.addCleanup(frappe.delete_doc_if_exists, "Pricing Rule", pricing_rule.name)

		ctx = frappe._dict(
			doctype="Sales Order",
			company="_Test Company",
			customer="_Test Customer",
			currency="INR",
			conversion_rate=1.0,
			price_list="_Test Price List",
			plc_conversion_rate=1.0,
			transaction_date=today(),
			items=[
				frappe._dict(
					doctype="Sales Order Item",
					item_code="_Test Item",
					qty=1,
					uom="_Test UOM",
					conversion_factor=1.0,
					transaction_type="not_a_column",
				)
			],
		)
		with patch.object(
			pricing_rule_utils, "_get_pricing_rules", wraps=pricing_rule_utils._get_pricing_rules
		) as get_pricing_rules:
			apply_price_list(ctx)

		self.assertEqual(
			{call.args[1].transaction_type for call in get_pricing_rules.call_args_list}, {"selling"}
		)

	def test_item_tax_info_needs_template_permission(self):
		from erpnext.stock.doctype.item.test_item import make_item
		from erpnext.stock.get_item_details import get_item_tax_info

		item = make_item(
			properties={"taxes": [{"item_tax_template": "_Test Account Excise Duty @ 10 - _TC"}]}
		)
		kwargs = {
			"doc": {"company": "_Test Company"},
			"tax_category": "",
			"item_codes": [[item.name, "row"]],
			"item_tax_templates": {"row": "x"},
		}
		expected = get_item_tax_info(**kwargs)
		self.assertEqual(expected["row"]["item_tax_template"], "_Test Account Excise Duty @ 10 - _TC")

		other_company_user = make_fenced_user(
			"_test_tax_info_other_company@example.com", ["Sales User"], [("Company", "_Test Company 1")]
		)
		for user in (other_company_user, make_fenced_user("_test_tax_info_no_role@example.com", [])):
			with as_user(user):
				assert_refused(self, get_item_tax_info, **kwargs)

		with as_user(make_fenced_user("_test_tax_info_sales@example.com", ["Sales User"])):
			self.assertEqual(get_item_tax_info(**kwargs), expected)

	def test_batch_and_serial_item_details_without_doc(self):
		"""``doc`` is optional, so a Delivery Note row of a batch or serial item works without it."""
		from erpnext.stock.doctype.item.test_item import make_item
		from erpnext.stock.doctype.stock_entry.stock_entry_utils import make_stock_entry

		warehouse = "_Test Warehouse - _TC"
		batch_item = make_item(
			properties={
				"is_stock_item": 1,
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "TGID-B-.#####",
			}
		).name
		serial_item = make_item(
			properties={"is_stock_item": 1, "has_serial_no": 1, "serial_no_series": "TGID-S-.#####"}
		).name
		for item_code in (batch_item, serial_item):
			make_stock_entry(item_code=item_code, target=warehouse, qty=10, basic_rate=10)

		ctx = {
			"company": "_Test Company",
			"doctype": "Delivery Note",
			"customer": "_Test Customer",
			"qty": 2,
			"warehouse": warehouse,
			"use_serial_batch_fields": 1,
			"currency": "INR",
			"price_list": "Standard Selling",
			"price_list_currency": "INR",
			"plc_conversion_rate": 1,
			"conversion_rate": 1,
			"transaction_date": today(),
		}

		batch_no = frappe.db.get_value("Batch", {"item": batch_item})
		frappe.get_doc(
			{
				"doctype": "Item Price",
				"item_code": batch_item,
				"price_list": "Standard Selling",
				"batch_no": batch_no,
				"price_list_rate": 99,
			}
		).insert()

		details = get_item_details(dict(ctx, item_code=batch_item))
		self.assertEqual((details.batch_no, details.price_list_rate), (batch_no, 99))
		self.assertEqual(len(get_item_details(dict(ctx, item_code=serial_item)).serial_no.split("\n")), 2)
