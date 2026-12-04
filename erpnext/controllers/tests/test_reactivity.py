import frappe
from frappe import qb
from frappe.utils import add_days, today

from erpnext.tests.utils import ERPNextTestSuite


class TestReactivity(ERPNextTestSuite):
	def test_01_basic_item_details(self):
		# set Item Price
		frappe.get_doc(
			{
				"doctype": "Item Price",
				"item_code": "_Test Item",
				"price_list": "Standard Selling",
				"price_list_rate": 90,
				"selling": True,
				"rate": 90,
				"valid_from": today(),
			}
		).insert()

		si = frappe.get_doc(
			{
				"doctype": "Sales Invoice",
				"company": "_Test Company",
				"customer": "_Test Customer",
				"debit_to": "Debtors - _TC",
				"posting_date": today(),
				"cost_center": "Main - _TC",
				"currency": "INR",
				"conversion_rate": 1,
				"selling_price_list": "Standard Selling",
			}
		)
		itm = si.append("items")
		itm.item_code = "_Test Item"
		si.process_item_selection(itm.idx)
		self.assertEqual(itm.rate, 90)

		df = qb.DocType("DocField")
		_res = (
			qb.from_(df).select(df.fieldname).where(df.parent.eq("Sales Invoice Item") & df.reqd.eq(1)).run()
		)
		for field in _res:
			with self.subTest(field=field):
				self.assertIsNotNone(itm.get(field[0]))
		si.save().submit()

	def test_item_change_clears_stale_item_details(self):
		from erpnext.selling.doctype.sales_order.test_sales_order import make_sales_order
		from erpnext.stock.doctype.item.test_item import make_item

		old_item = make_item(properties={"is_stock_item": 0, "stock_uom": "Nos"})
		new_item = make_item(
			properties={
				"is_stock_item": 0,
				"stock_uom": "Kg",
				"weight_per_unit": 2,
				"weight_uom": "Kg",
			}
		)
		sales_order = make_sales_order(item_code=old_item.name, do_not_submit=True)

		item = sales_order.items[0]
		self.assertEqual(item.uom, "Nos")
		row_state = (item.qty, item.warehouse, item.delivery_date)

		sales_order.ignore_pricing_rule = 1
		item.weight_per_unit = 10
		item.weight_uom = "Nos"
		item.barcode = "OLD-BARCODE"
		item.pricing_rules = "OLD-PRICING-RULE"
		item.item_code = new_item.name
		sales_order.process_item_selection(item.idx, reset_item_details=True)

		self.assertEqual(item.uom, "Kg")
		self.assertEqual(item.stock_uom, "Kg")
		self.assertEqual(item.conversion_factor, 1)
		self.assertEqual(item.weight_per_unit, 2)
		self.assertEqual(item.weight_uom, "Kg")
		self.assertIsNone(item.barcode)
		self.assertFalse(item.pricing_rules)
		self.assertEqual((item.qty, item.warehouse, item.delivery_date), row_state)

	def test_programmatic_item_selection_preserves_explicit_uom(self):
		from erpnext.accounts.doctype.sales_invoice.test_sales_invoice import create_sales_invoice
		from erpnext.stock.doctype.item.test_item import make_item

		item = make_item(
			properties={
				"is_stock_item": 0,
				"stock_uom": "Kg",
				"sales_uom": "Nos",
				"weight_per_unit": 2,
				"weight_uom": "Kg",
			},
			uoms=[{"uom": "Nos", "conversion_factor": 10}],
		)
		sales_invoice = create_sales_invoice(item_code=item.name, uom="Kg", do_not_save=True)

		sales_invoice.process_item_selection(sales_invoice.items[0].idx)

		self.assertEqual(sales_invoice.items[0].uom, "Kg")
		self.assertEqual(sales_invoice.items[0].conversion_factor, 1)
		self.assertEqual(sales_invoice.items[0].stock_qty, sales_invoice.items[0].qty)

	def add_optional_items_table(self):
		from frappe.custom.doctype.custom_field.custom_field import create_custom_fields

		create_custom_fields(
			{
				"Sales Order": [
					{
						"fieldname": "optional_items",
						"label": "Optional Items",
						"fieldtype": "Table",
						"options": "Sales Order Item",
						"insert_after": "items",
					}
				]
			}
		)
		self.addCleanup(frappe.clear_cache, doctype="Sales Order")
		self.addCleanup(frappe.delete_doc, "Custom Field", "Sales Order-optional_items")

	def make_sales_order_with_optional_items(self, item_code, optional_item_codes):
		from erpnext.selling.doctype.sales_order.test_sales_order import make_sales_order

		self.add_optional_items_table()
		sales_order = make_sales_order(item_code=item_code, uom="Kg", rate=500, do_not_save=True)
		for optional_item_code in optional_item_codes:
			sales_order.append("optional_items", {"item_code": optional_item_code, "qty": 1})

		return sales_order

	def test_item_selection_updates_the_row_in_its_own_child_table(self):
		from erpnext.stock.doctype.item.test_item import make_item

		item = make_item(properties={"is_stock_item": 0, "stock_uom": "Kg"})
		optional_item = make_item(properties={"is_stock_item": 0, "stock_uom": "Nos"})
		sales_order = self.make_sales_order_with_optional_items(item.name, [item.name, optional_item.name])

		standard_row = sales_order.items[0]
		row_state = (standard_row.item_code, standard_row.uom, standard_row.rate)
		edited_row = sales_order.optional_items[1]

		sales_order.process_item_selection(
			edited_row.idx, reset_item_details=True, parentfield="optional_items"
		)

		self.assertEqual(edited_row.item_name, optional_item.item_name)
		self.assertEqual(edited_row.uom, "Nos")
		self.assertEqual((standard_row.item_code, standard_row.uom, standard_row.rate), row_state)

	def test_item_selection_ignores_a_row_that_is_gone(self):
		from erpnext.stock.doctype.item.test_item import make_item

		item = make_item(properties={"is_stock_item": 0, "stock_uom": "Kg"})
		sales_order = self.make_sales_order_with_optional_items(item.name, [])

		sales_order.process_item_selection(len(sales_order.items) + 1)

		self.assertEqual(len(sales_order.items), 1)

	def test_item_selection_rejects_a_field_that_is_not_a_child_table(self):
		from erpnext.stock.doctype.item.test_item import make_item

		item = make_item(properties={"is_stock_item": 0, "stock_uom": "Kg"})
		sales_order = self.make_sales_order_with_optional_items(item.name, [])

		self.assertRaises(
			frappe.ValidationError, sales_order.process_item_selection, 1, parentfield="company"
		)

	def test_item_selection_checks_the_party_it_prices(self):
		from erpnext.selling.doctype.sales_order.test_sales_order import make_sales_order
		from erpnext.tests.permission_test_utils import as_user, make_fenced_user

		user = make_fenced_user(
			"_test_item_selection_party@example.com", ["Sales User"], [("Customer", "_Test Customer")]
		)
		sales_order = make_sales_order(item_code="_Test Item", do_not_save=True)
		sales_order.customer = None

		with as_user(user):
			sales_order.party_name = "_Test Customer"
			sales_order.process_item_selection(1)

			# party_name is not a Sales Order field, so only the pricing check sees it
			sales_order.party_name = "_Test Customer 1"
			self.assertRaises(frappe.PermissionError, sales_order.process_item_selection, 1)

			sales_order.party_name = "_Test Customer"
			sales_order.selling_price_list = "Standard Buying"
			self.assertRaises(frappe.PermissionError, sales_order.process_item_selection, 1)

	def test_free_item_is_added_to_the_table_that_earned_it(self):
		from erpnext.accounts.doctype.pricing_rule.test_pricing_rule import make_pricing_rule
		from erpnext.stock.doctype.item.test_item import make_item

		item = make_item(properties={"is_stock_item": 0, "stock_uom": "Kg"})
		optional_item = make_item(properties={"is_stock_item": 0, "stock_uom": "Kg"})
		free_item = make_item(properties={"is_stock_item": 0, "stock_uom": "Kg"})
		make_pricing_rule(
			title=f"_Test Free Item Rule {optional_item.name}",
			selling=1,
			item_code=optional_item.name,
			price_or_product_discount="Product",
			free_item=free_item.name,
			free_qty=1,
		)
		sales_order = self.make_sales_order_with_optional_items(item.name, [optional_item.name])

		sales_order.process_item_selection(sales_order.optional_items[0].idx, parentfield="optional_items")

		self.assertEqual([row.item_code for row in sales_order.items], [item.name])
		self.assertEqual(
			[row.item_code for row in sales_order.optional_items],
			[optional_item.name, free_item.name],
		)

	@ERPNextTestSuite.change_settings(
		"Accounts Settings", {"fetch_valuation_rate_for_internal_transaction": 1}
	)
	def test_internal_delivery_takes_the_outgoing_fifo_rate(self):
		from erpnext.stock.doctype.item.test_item import make_item
		from erpnext.stock.doctype.stock_entry.stock_entry_utils import make_stock_entry

		company, warehouse = "_Test Company with perpetual inventory", "Stores - TCP1"
		item = make_item(properties={"is_stock_item": 1, "valuation_method": "FIFO"}).name
		for days, rate in ((-20, 100), (-10, 200), (0, 300)):
			make_stock_entry(
				item_code=item,
				target=warehouse,
				qty=10,
				basic_rate=rate,
				company=company,
				posting_date=add_days(today(), days),
			)
		# a later issue uses up the 100 layer, so the current outgoing rate is 200
		make_stock_entry(
			item_code=item, source=warehouse, qty=10, company=company, posting_date=add_days(today(), -2)
		)

		delivery_note = frappe.get_doc(
			{
				"doctype": "Delivery Note",
				"company": company,
				"customer": "_Test Internal Customer 2",
				"is_internal_customer": 1,
				"set_posting_time": 1,
				"posting_date": add_days(today(), -5),
				"posting_time": "12:00:00",
				"currency": "INR",
				"conversion_rate": 1,
				"selling_price_list": "Standard Selling",
			}
		)
		row = delivery_note.append("items", {"item_code": item, "qty": 5, "warehouse": warehouse})
		delivery_note.process_item_selection(row.idx)

		# FIFO cost of the 5 units that leave on the posting date, not the queue average of 150
		self.assertEqual(row.rate, 100)

	def test_item_change_on_save_fetches_the_new_item_details(self):
		sales_order, new_item = make_order_with_changed_item()

		sales_order.save()

		item = sales_order.items[0]
		self.assertEqual(
			(item.item_name, item.uom, item.conversion_factor, item.stock_qty, item.price_list_rate),
			(new_item.item_name, "Box", 12, 24, 360),
		)

	def test_item_change_on_save_keeps_values_sent_with_it(self):
		sales_order, _new_item = make_order_with_changed_item()
		sales_order.items[0].update({"rate": 77, "qty": 3})

		sales_order.save()

		item = sales_order.items[0]
		self.assertEqual((item.uom, item.rate, item.qty), ("Box", 77, 3))

	def test_item_change_on_save_keeps_the_pricing_sent_with_it(self):
		sales_order, _new_item = make_order_with_changed_item()
		sales_order.items[0].rate = 50

		sales_order.save()

		# the new item's details are fetched, not its price
		item = sales_order.items[0]
		self.assertEqual((item.uom, item.stock_qty, item.price_list_rate, item.rate), ("Box", 24, 0, 50))

	def test_item_change_on_save_keeps_the_details_the_form_fetched(self):
		sales_order, _new_item = make_order_with_changed_item()
		sales_order.process_item_selection(1, reset_item_details=True)
		# the user switches back to the previous row's UOM
		sales_order.items[0].update({"uom": "Nos", "conversion_factor": 1})

		sales_order.save()

		item = sales_order.items[0]
		self.assertEqual((item.uom, item.conversion_factor, item.stock_qty), ("Nos", 1, 2))

	def test_item_change_on_save_removes_the_previous_items_free_item(self):
		from erpnext.accounts.doctype.pricing_rule.test_pricing_rule import make_pricing_rule
		from erpnext.selling.doctype.sales_order.test_sales_order import make_sales_order
		from erpnext.stock.doctype.item.test_item import make_item

		old_item, new_item = make_item().name, make_item().name
		make_pricing_rule(
			item_code=old_item,
			selling=1,
			price_or_product_discount="Product",
			free_item="_Test Item",
			free_qty=1,
		)
		sales_order = make_sales_order(item_code=old_item, qty=2, do_not_submit=True)
		self.assertEqual(len(sales_order.items), 2)

		sales_order.items[0].item_code = new_item
		sales_order.save()

		self.assertEqual([row.item_code for row in sales_order.items], [new_item])

	def test_uom_change_on_save_fetches_its_conversion_factor_and_price(self):
		sales_order = make_order_in_boxes(discount_percentage=10, rate=27)
		sales_order.items[0].uom = "Box"
		sales_order.save()

		item = sales_order.items[0]
		self.assertEqual(
			(
				item.conversion_factor,
				item.stock_qty,
				item.price_list_rate,
				item.discount_percentage,
				item.rate,
			),
			(12, 24, 360, 10, 324),
		)

	def test_uom_change_on_save_keeps_a_conversion_factor_sent_with_it(self):
		sales_order = make_order_in_boxes(rate=30)
		sales_order.items[0].update({"uom": "Box", "conversion_factor": 10})
		sales_order.save()

		item = sales_order.items[0]
		self.assertEqual((item.conversion_factor, item.price_list_rate), (10, 300))

	def test_uom_change_on_save_keeps_the_pricing_sent_with_it(self):
		sales_order = make_order_in_boxes(rate=30)
		sales_order.items[0].update({"uom": "Box", "rate": 300})
		sales_order.save()

		# the new UOM's factor is fetched, not its price
		item = sales_order.items[0]
		self.assertEqual(
			(item.conversion_factor, item.stock_qty, item.price_list_rate, item.rate), (12, 24, 30, 300)
		)

	def test_uom_change_on_save_keeps_the_price_of_a_free_item(self):
		sales_order = make_order_in_boxes(is_free_item=1, rate=0, discount_percentage=100)
		sales_order.items[0].uom = "Box"
		sales_order.save()

		item = sales_order.items[0]
		self.assertEqual(
			(item.conversion_factor, item.stock_qty, item.price_list_rate, item.rate), (12, 24, 30, 0)
		)

	def test_uom_change_on_save_keeps_a_full_discount(self):
		sales_order = make_order_in_boxes(rate=30)
		for row in ({"discount_percentage": 100}, {"uom": "Box"}):
			sales_order.items[0].update(row)
			sales_order.save()

		item = sales_order.items[0]
		self.assertEqual((item.discount_percentage, item.rate), (100, 0))

	@ERPNextTestSuite.change_settings("Stock Settings", {"auto_insert_price_list_rate_if_missing": 0})
	def test_uom_change_on_save_keeps_the_rate_of_a_row_without_a_price(self):
		from erpnext.selling.doctype.sales_order.test_sales_order import make_sales_order
		from erpnext.stock.doctype.item.test_item import make_item

		item = make_item(
			properties={
				"stock_uom": "Nos",
				"uoms": [{"uom": "Nos", "conversion_factor": 1}, {"uom": "Box", "conversion_factor": 12}],
			}
		).name
		sales_order = make_sales_order(item_code=item, qty=2, uom="Nos", rate=100, do_not_submit=True)
		sales_order.items[0].uom = "Box"
		sales_order.save()

		item = sales_order.items[0]
		self.assertEqual((item.conversion_factor, item.rate), (12, 100))

	def test_price_list_change_on_save_fetches_the_new_price(self):
		from erpnext.selling.doctype.sales_order.test_sales_order import make_sales_order
		from erpnext.stock.doctype.item.test_item import make_item

		item = make_item(properties={"is_stock_item": 1}).name
		price_list = frappe.get_doc(
			{"doctype": "Price List", "price_list_name": "_Test Reactivity Price List", "selling": 1}
		).insert(ignore_if_duplicate=True)
		for name, rate in (("Standard Selling", 100), (price_list.name, 80)):
			frappe.get_doc(
				{"doctype": "Item Price", "item_code": item, "price_list": name, "price_list_rate": rate}
			).insert()
		sales_order = make_sales_order(
			item_code=item, qty=2, selling_price_list="Standard Selling", do_not_save=True
		)
		sales_order.items[0].update({"discount_percentage": 10, "rate": 90})
		sales_order.insert()

		sales_order.selling_price_list = price_list.name
		sales_order.save()

		item_row = sales_order.items[0]
		self.assertEqual(
			(item_row.price_list_rate, item_row.discount_percentage, item_row.rate), (80, 10, 72)
		)

	def test_price_list_change_on_save_keeps_a_free_item_free(self):
		from erpnext.selling.doctype.sales_order.test_sales_order import make_sales_order
		from erpnext.stock.doctype.item.test_item import make_item

		item = make_item().name
		price_list = frappe.get_doc(
			{"doctype": "Price List", "price_list_name": "_Test Reactivity Price List", "selling": 1}
		).insert(ignore_if_duplicate=True)
		frappe.get_doc(
			{"doctype": "Item Price", "item_code": item, "price_list": price_list.name, "price_list_rate": 80}
		).insert()
		sales_order = make_sales_order(item_code=item, qty=1, do_not_save=True)
		sales_order.items[0].update({"is_free_item": 1, "rate": 0})
		sales_order.insert()

		sales_order.selling_price_list = price_list.name
		sales_order.save()

		self.assertEqual(sales_order.items[0].rate, 0)

	def test_batch_change_on_save_fetches_the_batch_price(self):
		from erpnext.stock.doctype.delivery_note.test_delivery_note import create_delivery_note
		from erpnext.stock.doctype.item.test_item import make_item
		from erpnext.stock.doctype.stock_entry.test_stock_entry import make_stock_entry

		item = make_item(properties={"is_stock_item": 1, "has_batch_no": 1}).name
		batches = [
			frappe.get_doc({"doctype": "Batch", "batch_id": f"{item}-{idx}", "item": item}).insert().name
			for idx in (1, 2)
		]
		for batch, rate in ((None, 100), (batches[1], 60)):
			frappe.get_doc(
				{
					"doctype": "Item Price",
					"item_code": item,
					"price_list": "Standard Selling",
					"batch_no": batch,
					"price_list_rate": rate,
				}
			).insert()
		for batch in batches:
			entry = make_stock_entry(
				item_code=item, target="_Test Warehouse - _TC", qty=5, basic_rate=10, do_not_save=True
			)
			entry.items[0].update({"use_serial_batch_fields": 1, "batch_no": batch})
			entry.insert().submit()

		delivery_note = create_delivery_note(
			item_code=item, qty=1, use_serial_batch_fields=1, batch_no=batches[0], do_not_save=True
		)
		delivery_note.selling_price_list = "Standard Selling"
		delivery_note.insert()

		delivery_note.items[0].batch_no = batches[1]
		delivery_note.save()

		self.assertEqual((delivery_note.items[0].price_list_rate, delivery_note.items[0].rate), (60, 60))

	def test_party_change_on_save_fetches_its_price_list_and_group(self):
		from erpnext.selling.doctype.sales_order.test_sales_order import make_sales_order
		from erpnext.stock.doctype.item.test_item import make_item

		price_list = frappe.get_doc(
			{"doctype": "Price List", "price_list_name": "_Test Party Price List", "selling": 1}
		).insert(ignore_if_duplicate=True)
		customer = frappe.get_doc(
			{
				"doctype": "Customer",
				"customer_name": "_Test Reactivity Customer",
				"customer_group": "_Test Customer Group 1",
				"territory": "_Test Territory Rest Of The World",
				"default_price_list": price_list.name,
			}
		).insert(ignore_if_duplicate=True)
		item = make_item(properties={"is_stock_item": 1}).name
		for name, rate in (("Standard Selling", 100), (price_list.name, 80)):
			frappe.get_doc(
				{"doctype": "Item Price", "item_code": item, "price_list": name, "price_list_rate": rate}
			).insert()
		sales_order = make_sales_order(
			item_code=item, qty=1, selling_price_list="Standard Selling", do_not_submit=True
		)

		sales_order.update({"customer": customer.name, "customer_address": None})
		sales_order.save()

		self.assertEqual(
			(
				sales_order.selling_price_list,
				sales_order.customer_group,
				sales_order.territory,
				sales_order.items[0].rate,
			),
			(price_list.name, "_Test Customer Group 1", "_Test Territory Rest Of The World", 80),
		)

	def test_party_change_on_save_keeps_the_price_list_if_the_new_party_has_none(self):
		from erpnext.buying.doctype.purchase_order.test_purchase_order import create_purchase_order

		purchase_order = create_purchase_order(do_not_save=True)
		purchase_order.buying_price_list = "Standard Buying"
		purchase_order.insert()

		purchase_order.supplier = "_Test Supplier 1"
		purchase_order.save()

		self.assertEqual(purchase_order.buying_price_list, "Standard Buying")

	def test_qty_change_on_save_fetches_a_pack_price(self):
		from erpnext.selling.doctype.sales_order.test_sales_order import make_sales_order

		item = make_pack_priced_item()
		sales_order = make_sales_order(
			item_code=item, qty=12, selling_price_list="Standard Selling", do_not_submit=True
		)
		frappe.db.set_value("Item Price", {"item_code": item}, "price_list_rate", 90)

		# a qty that fits no pack keeps the price, as in the form
		for qty, rate in ((13, 100), (24, 90)):
			sales_order.items[0].qty = qty
			sales_order.save()
			self.assertEqual(sales_order.items[0].rate, rate)

	def test_qty_change_on_save_keeps_the_price_of_a_mapped_row(self):
		from erpnext.selling.doctype.sales_order.mapper import make_delivery_note
		from erpnext.selling.doctype.sales_order.test_sales_order import make_sales_order

		item = make_pack_priced_item()
		sales_order = make_sales_order(item_code=item, qty=24, selling_price_list="Standard Selling")
		frappe.db.set_value("Item Price", {"item_code": item}, "price_list_rate", 90)
		delivery_note = make_delivery_note(sales_order.name).insert()

		delivery_note.items[0].qty = 12
		delivery_note.save()

		self.assertEqual(delivery_note.items[0].rate, 100)

	def test_qty_and_discount_change_on_save_discounts_the_pack_price(self):
		from erpnext.selling.doctype.sales_order.test_sales_order import make_sales_order

		item = make_pack_priced_item()
		sales_order = make_sales_order(
			item_code=item, qty=12, selling_price_list="Standard Selling", do_not_submit=True
		)
		sales_order.items[0].update({"qty": 24, "discount_percentage": 10})
		sales_order.save()

		self.assertEqual(sales_order.items[0].rate, 90)

	def test_price_change_on_save_works_out_the_rate_again(self):
		from erpnext.selling.doctype.sales_order.test_sales_order import make_sales_order

		sales_order = make_sales_order(qty=1, price_list_rate=100, do_not_submit=True)
		for row, rate in (
			({"discount_percentage": 10}, 90),
			({"discount_amount": 15}, 85),
			({"discount_percentage": 20}, 80),
			({"discount_percentage": 0}, 100),
			({"margin_type": "Percentage", "margin_rate_or_amount": 20}, 120),
			({"margin_type": ""}, 100),
			({"price_list_rate": 50}, 50),
		):
			with self.subTest(row=row):
				sales_order.items[0].update(row)
				sales_order.save()
				self.assertEqual(sales_order.items[0].rate, rate)

	def test_price_list_change_on_save_works_the_rate_out_from_a_discount_sent_with_it(self):
		from erpnext.selling.doctype.sales_order.test_sales_order import make_sales_order
		from erpnext.stock.doctype.item.test_item import make_item

		item = make_item().name
		price_list = frappe.get_doc(
			{"doctype": "Price List", "price_list_name": "_Test Reactivity Price List", "selling": 1}
		).insert(ignore_if_duplicate=True)
		for name in ("Standard Selling", price_list.name):
			frappe.get_doc(
				{"doctype": "Item Price", "item_code": item, "price_list": name, "price_list_rate": 100}
			).insert()
		sales_order = make_sales_order(item_code=item, qty=1, rate=90, do_not_save=True)
		sales_order.items[0].discount_percentage = 10
		sales_order.insert()

		sales_order.selling_price_list = price_list.name
		sales_order.items[0].discount_percentage = 25
		sales_order.save()

		self.assertEqual(sales_order.items[0].rate, 75)

	def test_price_change_on_save_keeps_a_rate_sent_with_it(self):
		from erpnext.selling.doctype.sales_order.test_sales_order import make_sales_order

		sales_order = make_sales_order(qty=1, price_list_rate=100, do_not_submit=True)
		sales_order.items[0].update({"discount_percentage": 10, "rate": 85})
		sales_order.save()

		item = sales_order.items[0]
		self.assertEqual((item.rate, item.discount_amount), (85, 15))

	def test_rate_cleared_on_save_takes_the_valuation_rate_on_a_standalone_debit_note(self):
		from erpnext.accounts.doctype.purchase_invoice.test_purchase_invoice import make_purchase_invoice
		from erpnext.stock.doctype.item.test_item import make_item
		from erpnext.stock.doctype.stock_entry.stock_entry_utils import make_stock_entry

		item = make_item(properties={"is_stock_item": 1}).name
		make_stock_entry(item_code=item, target="_Test Warehouse - _TC", qty=10, basic_rate=42)
		debit_note = make_purchase_invoice(
			item_code=item, qty=-2, price_list_rate=1000, is_return=1, update_stock=1, do_not_save=True
		)
		debit_note.items[0].rate = 0
		debit_note.insert()

		# the valuation rate is the saved rate, so only the discount the debit note clears changes
		debit_note.items[0].rate = 0
		debit_note.save()

		self.assertEqual(debit_note.items[0].rate, 42)


def make_order_with_changed_item():
	"""A saved Sales Order whose row item is changed to one sold in boxes of 12 at 30 a unit."""
	from erpnext.selling.doctype.sales_order.test_sales_order import make_sales_order
	from erpnext.stock.doctype.item.test_item import make_item

	old_item = make_item(properties={"is_stock_item": 1, "stock_uom": "Nos"}).name
	new_item = make_item(
		properties={
			"is_stock_item": 1,
			"stock_uom": "Nos",
			"sales_uom": "Box",
			"uoms": [{"uom": "Nos", "conversion_factor": 1}, {"uom": "Box", "conversion_factor": 12}],
		}
	)
	frappe.get_doc(
		{
			"doctype": "Item Price",
			"item_code": new_item.name,
			"price_list": "Standard Selling",
			"uom": "Nos",
			"price_list_rate": 30,
		}
	).insert()

	sales_order = make_sales_order(
		item_code=old_item, qty=2, selling_price_list="Standard Selling", do_not_submit=True
	)
	sales_order.items[0].item_code = new_item.name
	return sales_order, new_item


def make_order_in_boxes(**row):
	"""A saved Sales Order of 2 Nos of an item priced 30 a Nos, also sold in boxes of 12."""
	from erpnext.selling.doctype.sales_order.test_sales_order import make_sales_order
	from erpnext.stock.doctype.item.test_item import make_item

	item = make_item(
		properties={
			"is_stock_item": 1,
			"stock_uom": "Nos",
			"uoms": [{"uom": "Nos", "conversion_factor": 1}, {"uom": "Box", "conversion_factor": 12}],
		}
	).name
	frappe.get_doc(
		{
			"doctype": "Item Price",
			"item_code": item,
			"price_list": "Standard Selling",
			"uom": "Nos",
			"price_list_rate": 30,
		}
	).insert()

	sales_order = make_sales_order(
		item_code=item, qty=2, uom="Nos", selling_price_list="Standard Selling", do_not_save=True
	)
	sales_order.items[0].update(row)
	return sales_order.insert()


def make_pack_priced_item():
	"""An item priced 100 in Standard Selling for whole packs of 12 only."""
	from erpnext.stock.doctype.item.test_item import make_item

	item = make_item(properties={"is_stock_item": 1}).name
	frappe.get_doc(
		{
			"doctype": "Item Price",
			"item_code": item,
			"price_list": "Standard Selling",
			"price_list_rate": 100,
			"packing_unit": 12,
		}
	).insert()
	return item
