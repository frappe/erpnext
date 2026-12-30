# Copyright (c) 2015, Frappe Technologies Pvt. Ltd. and Contributors
# License: GNU General Public License v3. See license.txt


import json
from collections import defaultdict
from unittest.mock import patch

import frappe
from frappe.utils import add_days, cstr, flt, getdate, nowdate, nowtime, today

from erpnext.accounts.default_accounts import STOCK_DELIVERED_BUT_NOT_BILLED
from erpnext.accounts.doctype.account.test_account import get_inventory_account
from erpnext.accounts.doctype.cost_center.test_cost_center import create_cost_center
from erpnext.accounts.doctype.sales_invoice.mapper import make_sales_return as make_invoice_return
from erpnext.accounts.doctype.sales_invoice.test_sales_invoice import create_sales_invoice
from erpnext.accounts.utils import get_balance_on
from erpnext.controllers.accounts_controller import InvalidQtyError
from erpnext.controllers.sales_and_purchase_return import StockOverReturnError
from erpnext.selling.doctype.customer.customer import get_customer_outstanding
from erpnext.selling.doctype.product_bundle.test_product_bundle import make_product_bundle
from erpnext.selling.doctype.sales_order.test_sales_order import (
	compare_payment_schedules,
	create_dn_against_so,
	make_sales_order,
)
from erpnext.stock.doctype.delivery_note.mapper import (
	make_delivery_trip,
	make_sales_invoice,
	make_sales_return,
)
from erpnext.stock.doctype.delivery_trip.test_delivery_trip import create_driver
from erpnext.stock.doctype.item.test_item import make_item
from erpnext.stock.doctype.purchase_receipt.test_purchase_receipt import get_gl_entries
from erpnext.stock.doctype.serial_and_batch_bundle.test_serial_and_batch_bundle import (
	get_batch_from_bundle,
	get_serial_nos_from_bundle,
	get_serial_numbers_from_bundle,
	make_serial_batch_bundle,
)
from erpnext.stock.doctype.stock_entry.test_stock_entry import (
	get_qty_after_transaction,
	make_serialized_item,
	make_stock_entry,
)
from erpnext.stock.doctype.stock_reconciliation.test_stock_reconciliation import (
	create_stock_reconciliation,
	set_valuation_method,
)
from erpnext.stock.doctype.warehouse.test_warehouse import get_warehouse
from erpnext.stock.serial_batch_bundle import get_batches_from_bundle
from erpnext.stock.stock_ledger import get_previous_sle
from erpnext.tests.utils import ERPNextTestSuite


class TestDeliveryNote(ERPNextTestSuite):
	def setUp(self):
		self.load_test_records("Stock Entry")

	def get_perpetual_defaults(self):
		company = frappe.get_doc("Company", "_Test SDBNB Company")
		self.perpetual_company = company.name
		self.perpetual_account = company.get_default_account(STOCK_DELIVERED_BUT_NOT_BILLED)
		self.perpetual_cost_center = company.cost_center
		self.perpetual_warehouse = f"Stores - {company.abbr}"
		self.perpetual_expense_account = f"Cost of Goods Sold - {company.abbr}"
		self.perpetual_income_account = f"Sales - {company.abbr}"
		self.perpetual_debit_to = f"Debtors - {company.abbr}"

	def test_delivery_note_qty(self):
		dn = create_delivery_note(qty=0, do_not_save=True)
		with self.assertRaises(InvalidQtyError):
			dn.save()

		# No error with qty=1
		dn.items[0].qty = 1
		dn.save()
		self.assertEqual(dn.items[0].qty, 1)

	def test_credit_limit_with_sales_order_bypass(self):
		from erpnext.selling.doctype.customer.test_customer import make_customer

		customer = frappe.get_doc("Customer", make_customer("_Test Delivery Credit Bypass"))
		customer.append(
			"credit_limits",
			{"company": "_Test Company", "credit_limit": 1000, "bypass_credit_limit_check": 1},
		)
		customer.save()
		make_stock_entry(item_code="_Test Item", target="_Test Warehouse - _TC", qty=11, basic_rate=100)

		# A submitted standalone delivery is already in customer outstanding, so it is not counted twice.
		create_delivery_note(customer=customer.name, qty=3, rate=100)

		# Earlier unbilled deliveries against Sales Orders still count once the order check is bypassed.
		so = make_sales_order(customer=customer.name, qty=4, rate=100)
		create_dn_against_so(so.name, 4)
		so = make_sales_order(customer=customer.name, qty=4, rate=100)
		self.assertRaises(frappe.ValidationError, create_dn_against_so, so.name, 4)

	def test_customer_outstanding_uses_delivery_base_net_amount(self):
		from erpnext.selling.doctype.customer.customer import get_customer_outstanding
		from erpnext.selling.doctype.customer.test_customer import make_customer

		make_stock_entry(item_code="_Test Item", target="_Test Warehouse - _TC", qty=6, basic_rate=100)
		for customer, currency, conversion_rate, discount_percentage in (
			(make_customer("_Test Delivery Credit INR"), "INR", 1, 10),
			("_Test Customer USD", "USD", 80, 0),
			("_Test Customer USD", "USD", 80, 10),
		):
			with self.subTest(currency=currency, discount_percentage=discount_percentage):
				outstanding = get_customer_outstanding(customer, "_Test Company", True)
				dn = create_delivery_note(
					customer=customer, currency=currency, qty=2, rate=300, do_not_save=True
				)
				dn.conversion_rate = conversion_rate
				dn.apply_discount_on = "Net Total"
				dn.additional_discount_percentage = discount_percentage
				dn.insert()
				dn.submit()
				self.assertEqual(dn.base_grand_total, 600 * conversion_rate * (1 - discount_percentage / 100))
				self.assertAlmostEqual(
					get_customer_outstanding(customer, dn.company, True) - outstanding, dn.base_grand_total
				)

				# Billing moves exposure from the Delivery Note to the receivable without changing its total.
				for billed_qty in (1, 1):
					invoice = make_sales_invoice(dn.name)
					invoice.items[0].qty = billed_qty
					invoice.insert()
					invoice.submit()
					self.assertAlmostEqual(
						get_customer_outstanding(customer, dn.company, True) - outstanding,
						dn.base_grand_total,
					)

	def test_delivery_outstanding_clears_with_invoice_discount_and_exchange_rate(self):
		from erpnext.selling.doctype.customer.customer import get_customer_outstanding

		customer = "_Test Customer USD"
		make_stock_entry(item_code="_Test Item", target="_Test Warehouse - _TC", qty=2, basic_rate=100)
		outstanding = get_customer_outstanding(customer, "_Test Company", True)
		dn = create_delivery_note(customer=customer, currency="USD", qty=2, rate=300, do_not_save=True)
		dn.conversion_rate = 80
		dn.insert()
		dn.submit()

		billed_amount = 0
		for remaining_qty in (1, 0):
			invoice = make_sales_invoice(dn.name)
			invoice.items[0].qty = 1
			invoice.conversion_rate = 70
			invoice.apply_discount_on = "Net Total"
			invoice.additional_discount_percentage = 10
			invoice.insert()
			invoice.submit()
			self.assertEqual(invoice.base_grand_total, 18900)
			billed_amount += invoice.base_grand_total
			self.assertAlmostEqual(
				get_customer_outstanding(customer, dn.company, True) - outstanding,
				billed_amount + dn.base_grand_total * remaining_qty / 2,
			)

	def test_return_currency_must_match_original(self):
		make_stock_entry(item_code="_Test Item", target="_Test Warehouse - _TC", qty=1, basic_rate=100)
		dn = create_delivery_note(qty=1, rate=100)

		dn_return = make_sales_return(dn.name)
		dn_return.currency = "USD"
		self.assertRaisesRegex(frappe.ValidationError, "Currency must be same as", dn_return.insert)

	def test_customer_outstanding_excludes_returned_delivery_qty(self):
		make_stock_entry(item_code="_Test Item", target="_Test Warehouse - _TC", qty=4, basic_rate=100)
		outstanding = get_customer_outstanding("_Test Customer", "_Test Company", True)
		dn = create_delivery_note(qty=4, rate=100)

		dn_return = make_sales_return(dn.name)
		dn_return.items[0].qty = -3
		dn_return.insert()
		dn_return = frappe.get_doc("Delivery Note", dn_return.name)
		dn_return.submit()
		dn.reload()
		self.assertEqual(dn.items[0].returned_qty, 3)
		self.assertEqual(get_customer_outstanding("_Test Customer", dn.company, True) - outstanding, 100)

		invoice = make_sales_invoice(dn.name)
		invoice.submit()
		self.assertEqual(invoice.items[0].qty, 1)
		self.assertEqual(get_customer_outstanding("_Test Customer", dn.company, True) - outstanding, 100)

		invoice.reload()
		invoice.cancel()
		dn_return.cancel()
		dn.reload()
		self.assertEqual(dn.items[0].returned_qty, 0)
		self.assertEqual(get_customer_outstanding("_Test Customer", dn.company, True) - outstanding, 400)

		dn_return = make_sales_return(dn.name)
		dn_return.insert()
		frappe.get_doc("Delivery Note", dn_return.name).submit()
		self.assertEqual(get_customer_outstanding("_Test Customer", dn.company, True) - outstanding, 0)

	def test_customer_outstanding_after_billed_delivery_return(self):
		item = make_item(
			properties={
				"is_stock_item": 1,
				"stock_uom": "Nos",
				"uoms": [{"uom": "Box", "conversion_factor": 10}],
			}
		).name
		for credit_source, conversion_factor in (
			("Delivery Note", 1),
			("Delivery Note", 10),
			("Sales Invoice", 1),
		):
			with self.subTest(credit_source=credit_source, conversion_factor=conversion_factor):
				make_stock_entry(
					item_code=item, target="_Test Warehouse - _TC", qty=4 * conversion_factor, basic_rate=100
				)
				outstanding = get_customer_outstanding("_Test Customer", "_Test Company", True)
				dn = create_delivery_note(
					item_code=item, qty=4, rate=100 * conversion_factor, do_not_save=True
				)
				dn.items[0].update(
					{
						"uom": "Box" if conversion_factor == 10 else "Nos",
						"conversion_factor": conversion_factor,
					}
				)
				dn.insert()
				dn.submit()
				invoice = make_sales_invoice(dn.name)
				invoice.items[0].qty = 2
				invoice.submit()

				dn_return = make_sales_return(dn.name)
				dn_return.items[0].update(
					{"uom": "Nos", "conversion_factor": 1, "qty": -conversion_factor, "rate": 100}
				)
				dn_return.issue_credit_note = credit_source == "Delivery Note"
				dn_return.insert()
				dn_return = frappe.get_doc("Delivery Note", dn_return.name)
				dn_return.submit()
				dn.reload()
				self.assertEqual(dn.items[0].returned_qty, conversion_factor)

				if credit_source == "Delivery Note":
					credit_note = frappe.db.get_value(
						"Sales Invoice Item", {"dn_detail": dn_return.items[0].name, "docstatus": 1}, "parent"
					)
					self.assertTrue(credit_note)
					credit_note = frappe.get_doc("Sales Invoice", credit_note)
				else:
					credit_note = make_invoice_return(invoice.name)
					credit_note.items[0].qty = -1
					credit_note.submit()

				self.assertEqual(
					get_customer_outstanding("_Test Customer", dn.company, True) - outstanding,
					300 * conversion_factor,
				)
				credit_note.reload()
				credit_note.cancel()
				self.assertEqual(
					get_customer_outstanding("_Test Customer", dn.company, True) - outstanding,
					300 * conversion_factor,
				)
				dn_return.reload()
				dn_return.cancel()
				self.assertEqual(
					get_customer_outstanding("_Test Customer", dn.company, True) - outstanding,
					400 * conversion_factor,
				)

	@ERPNextTestSuite.change_settings(
		"Selling Settings", {"maintain_same_sales_rate": 1, "maintain_same_rate_action": "Stop"}
	)
	def test_maintain_same_rate_for_inter_company_customer(self):
		from erpnext.selling.doctype.customer.test_customer import create_internal_customer
		from erpnext.selling.doctype.sales_order.mapper import make_delivery_note as make_note_from_order

		customer = create_internal_customer("_Test Sister Customer", "_Test Company 1", "_Test Company")
		so = make_sales_order(customer=customer, rate=100)
		dn = frappe.get_doc(make_note_from_order(so.name))
		dn.items[0].rate = 150

		self.assertRaisesRegex(frappe.ValidationError, "Rate must be same as Sales Order", dn.insert)

	def test_over_billing_against_dn(self):
		frappe.db.set_single_value("Stock Settings", "allow_negative_stock", 1)

		dn = create_delivery_note(do_not_submit=True)
		self.assertRaises(frappe.ValidationError, make_sales_invoice, dn.name)

		dn.submit()
		si = make_sales_invoice(dn.name)
		self.assertEqual(len(si.get("items")), len(dn.get("items")))

		# modify amount
		si.get("items")[0].rate = 200
		self.assertRaises(frappe.ValidationError, frappe.get_doc(si).insert)

	def test_delivery_note_no_gl_entry(self):
		frappe.db.get_value("Warehouse", "_Test Warehouse - _TC", "company")
		make_stock_entry(target="_Test Warehouse - _TC", qty=5, basic_rate=100)

		stock_queue = json.loads(
			get_previous_sle(
				{
					"item_code": "_Test Item",
					"warehouse": "_Test Warehouse - _TC",
					"posting_date": nowdate(),
					"posting_time": nowtime(),
				}
			).stock_queue
			or "[]"
		)

		dn = create_delivery_note()

		sle = frappe.get_doc("Stock Ledger Entry", {"voucher_type": "Delivery Note", "voucher_no": dn.name})

		self.assertEqual(sle.stock_value_difference, flt(-1 * stock_queue[0][1], 2))

		self.assertFalse(get_gl_entries("Delivery Note", dn.name))

	def test_delivery_note_gl_entry_packing_item(self):
		frappe.db.get_value("Warehouse", "Stores - TCP1", "company")

		make_stock_entry(item_code="_Test Item", target="Stores - TCP1", qty=10, basic_rate=100)
		make_stock_entry(
			item_code="_Test Item Home Desktop 100", target="Stores - TCP1", qty=10, basic_rate=100
		)

		stock_in_hand_account = get_inventory_account("_Test Company with perpetual inventory")
		prev_bal = get_balance_on(stock_in_hand_account)

		dn = create_delivery_note(
			item_code="_Test Product Bundle Item",
			company="_Test Company with perpetual inventory",
			warehouse="Stores - TCP1",
			cost_center="Main - TCP1",
			expense_account="Cost of Goods Sold - TCP1",
		)

		stock_value_diff_rm1 = abs(
			frappe.db.get_value(
				"Stock Ledger Entry",
				{"voucher_type": "Delivery Note", "voucher_no": dn.name, "item_code": "_Test Item"},
				"stock_value_difference",
			)
		)

		stock_value_diff_rm2 = abs(
			frappe.db.get_value(
				"Stock Ledger Entry",
				{
					"voucher_type": "Delivery Note",
					"voucher_no": dn.name,
					"item_code": "_Test Item Home Desktop 100",
				},
				"stock_value_difference",
			)
		)

		stock_value_diff = stock_value_diff_rm1 + stock_value_diff_rm2

		gl_entries = get_gl_entries("Delivery Note", dn.name)
		self.assertTrue(gl_entries)

		expected_values = {
			stock_in_hand_account: [0.0, stock_value_diff],
			"Cost of Goods Sold - TCP1": [stock_value_diff, 0.0],
		}
		for _i, gle in enumerate(gl_entries):
			self.assertEqual([gle.debit, gle.credit], expected_values.get(gle.account))

		# check stock in hand balance
		bal = get_balance_on(stock_in_hand_account)
		self.assertEqual(flt(bal, 2), flt(prev_bal - stock_value_diff, 2))

		dn.cancel()

	def test_serialize_status(self):
		from frappe.model.naming import make_autoname

		serial_no = frappe.get_doc(
			{
				"doctype": "Serial No",
				"item_code": "_Test Serialized Item With Series",
				"serial_no": make_autoname("SRDD", "Serial No"),
				"company": "_Test Company",
			}
		)
		serial_no.save()

		bundle_id = make_serial_batch_bundle(
			frappe._dict(
				{
					"item_code": "_Test Serialized Item With Series",
					"warehouse": "_Test Warehouse - _TC",
					"qty": -1,
					"voucher_type": "Delivery Note",
					"serial_nos": [serial_no.name],
					"posting_date": today(),
					"posting_time": nowtime(),
					"type_of_transaction": "Outward",
					"do_not_save": True,
				}
			)
		)

		self.assertRaises(frappe.ValidationError, bundle_id.make_serial_and_batch_bundle)

	def check_serial_no_values(self, serial_no, field_values):
		serial_no = frappe.get_doc("Serial No", serial_no)
		for field, value in field_values.items():
			self.assertEqual(cstr(serial_no.get(field)), value)

	def test_delivery_note_return_against_denormalized_serial_no(self):
		from erpnext.stock.doctype.delivery_note.mapper import make_sales_return
		from erpnext.stock.doctype.serial_no.serial_no import get_serial_nos

		with patch.dict(frappe.flags, {"ignore_serial_batch_bundle_validation": True}):
			sn_item = "Old Serial NO Item Return Test - 1"
			make_item(
				sn_item,
				{
					"has_serial_no": 1,
					"serial_no_series": "OSN-.####",
					"is_stock_item": 1,
				},
			)

			serial_nos = [
				"OSN-1",
				"OSN-2",
				"OSN-3",
				"OSN-4",
				"OSN-5",
				"OSN-6",
				"OSN-7",
				"OSN-8",
				"OSN-9",
				"OSN-10",
				"OSN-11",
				"OSN-12",
			]

			for sn in serial_nos:
				if not frappe.db.exists("Serial No", sn):
					sn_doc = frappe.get_doc(
						{
							"doctype": "Serial No",
							"item_code": sn_item,
							"serial_no": sn,
							"company": "_Test Company",
						}
					)
					sn_doc.insert(set_name=sn)

			warehouse = "_Test Warehouse - _TC"
			company = frappe.db.get_value("Warehouse", warehouse, "company")
			se_doc = make_stock_entry(
				item_code=sn_item,
				company=company,
				target="_Test Warehouse - _TC",
				qty=12,
				basic_rate=100,
				do_not_submit=1,
			)

			se_doc.items[0].serial_no = "\n".join(serial_nos)

			frappe.flags.use_serial_and_batch_fields = True
			se_doc.submit()

			self.assertEqual(sorted(get_serial_nos(se_doc.items[0].serial_no)), sorted(serial_nos))

			dn = create_delivery_note(
				item_code=sn_item,
				qty=12,
				rate=500,
				warehouse=warehouse,
				company=company,
				expense_account="Cost of Goods Sold - _TC",
				cost_center="Main - _TC",
				do_not_submit=1,
			)

			dn.items[0].serial_no = "\n".join(serial_nos)
			dn.submit()
			dn.reload()

			self.assertTrue(dn.items[0].serial_no)

		# return entry
		dn1 = make_sales_return(dn.name)

		dn1.items[0].qty = -2
		dn1.items[0].serial_no = "\n".join(get_serial_nos(serial_nos)[0:2])
		dn1.submit()
		dn1.reload()

		returned_serial_nos1 = get_serial_nos_from_bundle(dn1.items[0].serial_and_batch_bundle)
		for serial_no in returned_serial_nos1:
			self.assertIn(serial_no, serial_nos)

		dn2 = make_sales_return(dn.name)

		dn2.items[0].qty = -2
		dn2.items[0].serial_no = "\n".join(get_serial_nos(serial_nos)[2:4])
		dn2.submit()
		dn2.reload()

		returned_serial_nos2 = get_serial_nos_from_bundle(dn2.items[0].serial_and_batch_bundle)
		for serial_no in returned_serial_nos2:
			self.assertIn(serial_no, serial_nos)
			self.assertNotIn(serial_no, returned_serial_nos1)

	@ERPNextTestSuite.change_settings("System Settings", {"float_precision": 2})
	def test_returns_of_parts_of_a_delivery_add_up_to_its_stock_qty(self):
		"""Returns of parts of a row whose stock qty rounds unevenly can return all of it."""
		dn = self.return_delivery_in_parts()

		dn.reload()
		self.assertEqual(dn.items[0].returned_qty, dn.items[0].stock_qty)
		self.assertEqual(dn.per_returned, 100)

	@ERPNextTestSuite.change_settings("System Settings", {"float_precision": 2})
	def test_returns_of_parts_of_a_delivery_put_back_only_its_stock_qty(self):
		"""Returns of parts of a row put back the stock it took out, whether the parts round up or down."""
		for conversion_factor in (0.3356, 0.3344):
			dn = self.return_delivery_in_parts(conversion_factor)
			stock_bin = {"item_code": dn.items[0].item_code, "warehouse": dn.items[0].warehouse}
			self.assertEqual(frappe.db.get_value("Inventory Level", stock_bin, "actual_qty"), 10)

	@ERPNextTestSuite.change_settings("System Settings", {"float_precision": 2})
	def test_returns_of_parts_of_a_delivery_to_another_warehouse_put_back_only_its_stock_qty(self):
		"""Returns of parts of a row to the sales return warehouse put back the stock the row took out."""
		frappe.db.set_value("Company", "_Test Company", "default_warehouse_for_sales_return", "Stores - _TC")
		dn = self.return_delivery_in_parts()
		stock_bin = {"item_code": dn.items[0].item_code, "warehouse": "Stores - _TC"}
		self.assertEqual(frappe.db.get_value("Inventory Level", stock_bin, "actual_qty"), 2.01)

	@ERPNextTestSuite.change_settings("Selling Settings", {"allow_multiple_items": 1})
	@ERPNextTestSuite.change_settings("System Settings", {"float_precision": 2})
	def test_rows_of_one_return_of_parts_of_a_delivery_put_back_only_its_stock_qty(self):
		"""Rows of one return of parts of a row share what the row took out (1.01 Kg and 1.00 Kg of 2.01 Kg)."""
		dn = self.deliver_for_returns_of_parts(0.3356)
		dn_return = make_sales_return(dn.name)
		dn_return.items[0].qty = -3
		dn_return.append("items", dn_return.items[0].as_dict(no_default_fields=True))
		dn_return.submit()

		stock_bin = {"item_code": dn.items[0].item_code, "warehouse": dn.items[0].warehouse}
		self.assertEqual(frappe.db.get_value("Inventory Level", stock_bin, "actual_qty"), 10)

	@ERPNextTestSuite.change_settings("Stock Settings", {"allow_to_edit_stock_uom_qty_for_sales": 1})
	@ERPNextTestSuite.change_settings("Selling Settings", {"allow_multiple_items": 1})
	@ERPNextTestSuite.change_settings("System Settings", {"float_precision": 2})
	def test_row_of_a_return_whose_stock_qty_rounds_to_nothing_puts_back_nothing(self):
		"""Of 505 Box at 0.004 Kg (2.02 Kg), rows of 502, 1 and 2 Box put back 2.01 Kg, nothing as the
		1 Box row's stock qty rounds to 0, and the 0.01 Kg left."""
		dn = self.deliver_for_returns_of_parts(0.004, 505)
		dn_return = make_sales_return(dn.name)
		row = dn_return.items[0].as_dict(no_default_fields=True)
		dn_return.items = []
		for qty in (-502, -1, -2):
			dn_return.append("items", row | {"qty": qty})
		dn_return.submit()

		posted_qty = [
			frappe.db.get_value("Stock Ledger Entry", {"voucher_detail_no": d.name}, "actual_qty") or 0
			for d in dn_return.items
		]
		self.assertEqual(posted_qty, [2.01, 0, 0.01])
		stock_bin = {"item_code": dn.items[0].item_code, "warehouse": dn.items[0].warehouse}
		self.assertEqual(frappe.db.get_value("Inventory Level", stock_bin, "actual_qty"), 10)

	def return_delivery_in_parts(self, conversion_factor=0.3356):
		"""Delivery of 6 Box out of 10 Kg in stock, returned as two parts of 3 Box, whose stock qty rounds
		unevenly: at 0.3356 Kg the parts round up (1.01 Kg each of 2.01 Kg), at 0.3344 Kg they round down
		(1.00 Kg each of 2.01 Kg)."""
		dn = self.deliver_for_returns_of_parts(conversion_factor)
		first_return = make_sales_return(dn.name)
		first_return.items[0].qty = -3
		first_return.submit()
		make_sales_return(dn.name).submit()
		return dn

	def deliver_for_returns_of_parts(self, conversion_factor, qty=6):
		"""Delivery of qty Box out of 10 Kg in stock of an item kept in Kg."""
		item = make_item(
			f"_Test Item For Returns Of Parts {conversion_factor}",
			{"stock_uom": "Kg", "uoms": [{"uom": "Box", "conversion_factor": conversion_factor}]},
		).name
		make_stock_entry(item_code=item, target="_Test Warehouse - _TC", qty=10, basic_rate=100)
		dn = create_delivery_note(item_code=item, qty=qty, rate=100, do_not_submit=True)
		dn.items[0].update({"uom": "Box", "conversion_factor": conversion_factor})
		dn.submit()
		return dn

	@ERPNextTestSuite.change_settings("Stock Settings", {"allow_to_edit_stock_uom_qty_for_sales": 1})
	def test_returns_of_parts_of_a_delivery_add_up_to_its_rounded_stock_qty(self):
		"""Same as above when each row rounds its stock qty."""
		self.test_returns_of_parts_of_a_delivery_add_up_to_its_stock_qty()

	@ERPNextTestSuite.change_settings("System Settings", {"float_precision": 2})
	@ERPNextTestSuite.change_settings("Stock Settings", {"allow_to_edit_stock_uom_qty_for_sales": 1})
	def test_last_part_of_a_delivery_returned_without_dn_detail_counts_at_its_stored_stock_qty(self):
		"""A row without dn_detail posts its rounded stock qty, so it cannot return more than was delivered."""
		item = make_item(
			"_Test Item For Unlinked Return Of Parts",
			{"stock_uom": "Kg", "uoms": [{"uom": "Box", "conversion_factor": 0.3356}]},
		).name
		make_stock_entry(item_code=item, target="_Test Warehouse - _TC", qty=10, basic_rate=100)
		dn = create_delivery_note(item_code=item, qty=6, rate=100, do_not_submit=True)
		dn.items[0].update({"uom": "Box", "conversion_factor": 0.3356})
		dn.submit()

		first_return = make_sales_return(dn.name)
		first_return.items[0].qty = -3
		first_return.submit()

		# 1.0068 Kg returned + 1.01 Kg stored by this row is more than the 2.01 Kg delivered
		last_return = make_sales_return(dn.name)
		last_return.items[0].dn_detail = None
		self.assertRaises(StockOverReturnError, last_return.submit)

	@ERPNextTestSuite.change_settings("System Settings", {"float_precision": 2})
	@ERPNextTestSuite.change_settings("Stock Settings", {"allow_to_edit_stock_uom_qty_for_sales": 1})
	def test_full_return_without_dn_detail_counts_at_its_stored_stock_qty(self):
		"""3 Box at 0.3356 Kg store 1.01 Kg, which an unlinked return of the 3 Box may put back."""
		item = make_item(
			"_Test Item For Unlinked Full Return",
			{"stock_uom": "Kg", "uoms": [{"uom": "Box", "conversion_factor": 0.3356}]},
		).name
		make_stock_entry(item_code=item, target="_Test Warehouse - _TC", qty=10, basic_rate=100)
		dn = create_delivery_note(item_code=item, qty=3, rate=100, do_not_submit=True)
		dn.items[0].update({"uom": "Box", "conversion_factor": 0.3356})
		dn.submit()

		dn_return = make_sales_return(dn.name)
		dn_return.items[0].dn_detail = None
		dn_return.submit()

	@ERPNextTestSuite.change_settings("System Settings", {"float_precision": 2})
	@ERPNextTestSuite.change_settings("Stock Settings", {"allow_to_edit_stock_uom_qty_for_sales": 1})
	def test_return_of_a_bundle_whose_stock_qty_rounds(self):
		"""A bundle row whose stock qty rounds returns its components at the qty they were packed at."""
		bundle = make_item(
			"_Test Bundle For Rounded Returns",
			{"is_stock_item": 0, "stock_uom": "Kg", "uoms": [{"uom": "Box", "conversion_factor": 0.3356}]},
		).name
		component = make_item("_Test Component For Rounded Returns", {"stock_uom": "Nos"}).name
		make_product_bundle(bundle, [component], qty=100)
		make_stock_entry(item_code=component, target="_Test Warehouse - _TC", qty=300, basic_rate=10)
		dn = create_delivery_note(item_code=bundle, qty=6, rate=100, do_not_submit=True)
		dn.items[0].update({"uom": "Box", "conversion_factor": 0.3356})
		dn.submit()

		make_sales_return(dn.name).submit()

		dn.reload()
		self.assertEqual(dn.per_returned, 100)

	@ERPNextTestSuite.change_settings("System Settings", {"float_precision": 2})
	@ERPNextTestSuite.change_settings("Stock Settings", {"allow_to_edit_stock_uom_qty_for_sales": 1})
	def test_bundle_return_counts_a_direct_component_row_at_its_stored_stock_qty(self):
		"""A component row without dn_detail counts at the rounded stock qty it posts in the bundle check."""
		bundle = make_item(
			"_Test Bundle For Direct Component Return", {"is_stock_item": 0, "stock_uom": "Kg"}
		).name
		component = make_item(
			"_Test Component For Direct Component Return",
			{"stock_uom": "Kg", "uoms": [{"uom": "Box", "conversion_factor": 0.3356}]},
		).name
		make_product_bundle(bundle, [component], qty=16.7)
		make_stock_entry(item_code=component, target="_Test Warehouse - _TC", qty=10, basic_rate=10)
		dn = create_delivery_note(item_code=bundle, qty=0.06, rate=100)

		dn_return = make_sales_return(dn.name)
		dn_return.items[0].qty = -0.04
		dn_return.append(
			"items",
			{
				"item_code": component,
				"qty": -1,
				"uom": "Box",
				"conversion_factor": 0.3356,
				"rate": 10,
				"warehouse": "_Test Warehouse - _TC",
			},
		)

		self.assertRaises(StockOverReturnError, dn_return.submit)

	def test_sales_return_for_non_bundled_items_partial(self):
		company = frappe.db.get_value("Warehouse", "Stores - TCP1", "company")

		make_stock_entry(item_code="_Test Item", target="Stores - TCP1", qty=50, basic_rate=100)

		actual_qty_0 = get_qty_after_transaction(warehouse="Stores - TCP1")

		dn = create_delivery_note(
			qty=5,
			rate=500,
			warehouse="Stores - TCP1",
			company=company,
			expense_account="Cost of Goods Sold - TCP1",
			cost_center="Main - TCP1",
		)

		actual_qty_1 = get_qty_after_transaction(warehouse="Stores - TCP1")
		self.assertEqual(actual_qty_0 - 5, actual_qty_1)

		# outgoing_rate
		outgoing_rate = (
			frappe.db.get_value(
				"Stock Ledger Entry",
				{"voucher_type": "Delivery Note", "voucher_no": dn.name},
				"stock_value_difference",
			)
			/ 5
		)

		# return entry
		dn1 = create_delivery_note(
			is_return=1,
			return_against=dn.name,
			qty=-2,
			rate=500,
			company=company,
			warehouse="Stores - TCP1",
			expense_account="Cost of Goods Sold - TCP1",
			cost_center="Main - TCP1",
			do_not_submit=1,
		)
		dn1.items[0].dn_detail = dn.items[0].name
		dn1.submit()

		actual_qty_2 = get_qty_after_transaction(warehouse="Stores - TCP1")

		self.assertEqual(actual_qty_1 + 2, actual_qty_2)

		incoming_rate, stock_value_difference = frappe.db.get_value(
			"Stock Ledger Entry",
			{"voucher_type": "Delivery Note", "voucher_no": dn1.name},
			["incoming_rate", "stock_value_difference"],
		)

		self.assertEqual(flt(incoming_rate, 3), abs(flt(outgoing_rate, 3)))
		stock_in_hand_account = get_inventory_account(company, dn1.items[0].warehouse)

		gle_warehouse_amount = frappe.db.get_value(
			"GL Entry",
			{"voucher_type": "Delivery Note", "voucher_no": dn1.name, "account": stock_in_hand_account},
			"debit",
		)

		self.assertEqual(gle_warehouse_amount, stock_value_difference)

		dn.load_from_db()

		# Check if Original DN updated
		self.assertEqual(dn.items[0].returned_qty, 2)
		self.assertEqual(dn.per_returned, 40)

		from erpnext.controllers.sales_and_purchase_return import make_return_doc

		return_dn_2 = make_return_doc("Delivery Note", dn.name)

		# Check if unreturned amount is mapped in 2nd return
		self.assertEqual(return_dn_2.items[0].qty, -3)

		si = make_sales_invoice(dn.name)
		si.submit()

		self.assertEqual(si.items[0].qty, 3)

		dn.load_from_db()
		# DN should be completed on billing all unreturned amount
		self.assertEqual(dn.items[0].billed_amt, 1500)
		self.assertEqual(dn.per_billed, 100)
		self.assertEqual(dn.status, "Completed")

		si.load_from_db()
		si.cancel()

		dn.load_from_db()
		self.assertEqual(dn.per_billed, 0)

		dn1.cancel()
		# cancelling the return now reverses returned_qty on the original DN, so refresh before cancel
		dn.load_from_db()
		dn.cancel()

	def test_sales_return_for_non_bundled_items_full(self):
		company = frappe.db.get_value("Warehouse", "Stores - TCP1", "company")

		make_item("Box", {"is_stock_item": 1})

		make_stock_entry(item_code="Box", target="Stores - TCP1", qty=10, basic_rate=100)

		dn = create_delivery_note(
			item_code="Box",
			qty=5,
			rate=500,
			warehouse="Stores - TCP1",
			company=company,
			expense_account="Cost of Goods Sold - TCP1",
			cost_center="Main - TCP1",
		)

		# return entry
		dn1 = create_delivery_note(
			item_code="Box",
			is_return=1,
			return_against=dn.name,
			qty=-5,
			rate=500,
			company=company,
			warehouse="Stores - TCP1",
			expense_account="Cost of Goods Sold - TCP1",
			cost_center="Main - TCP1",
			do_not_submit=1,
		)
		dn1.items[0].dn_detail = dn.items[0].name
		dn1.submit()

		dn.load_from_db()

		# Check if Original DN updated
		self.assertEqual(dn.items[0].returned_qty, 5)
		self.assertEqual(dn.per_returned, 100)
		self.assertEqual(dn.status, "Return Issued")

	def test_delivery_note_return_valuation_on_different_warehouse(self):
		from erpnext.stock.doctype.warehouse.test_warehouse import create_warehouse

		company = frappe.db.get_value("Warehouse", "Stores - TCP1", "company")
		item_code = "Test Return Valuation For DN"
		make_item("Test Return Valuation For DN", {"is_stock_item": 1})
		return_warehouse = create_warehouse("Returned Test Warehouse", company=company)

		make_stock_entry(item_code=item_code, target="Stores - TCP1", qty=5, basic_rate=150)

		dn = create_delivery_note(
			item_code=item_code,
			qty=5,
			rate=500,
			warehouse="Stores - TCP1",
			company=company,
			expense_account="Cost of Goods Sold - TCP1",
			cost_center="Main - TCP1",
		)

		dn.submit()
		self.assertEqual(dn.items[0].incoming_rate, 150)

		from erpnext.controllers.sales_and_purchase_return import make_return_doc

		return_dn = make_return_doc(dn.doctype, dn.name)
		return_dn.items[0].warehouse = return_warehouse
		return_dn.save().submit()

		self.assertEqual(return_dn.items[0].incoming_rate, 150)

	@ERPNextTestSuite.change_settings(
		"Stock Settings",
		{"use_serial_batch_fields": 1, "auto_create_serial_and_batch_bundle_for_outward": 1},
	)
	def test_sales_return_of_serial_batch_item_delivered_with_only_batch_no(self):
		item = make_item(
			properties={
				"is_stock_item": 1,
				"has_serial_no": 1,
				"serial_no_series": "TRSB-.#####",
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "TRSBB-.#####",
			}
		).name
		receipt = make_stock_entry(item_code=item, target="_Test Warehouse - _TC", qty=5, basic_rate=100)
		batch = get_batch_from_bundle(receipt.items[0].serial_and_batch_bundle)

		dn = create_delivery_note(item_code=item, qty=3, batch_no=batch, use_serial_batch_fields=1)
		delivered = get_serial_nos_from_bundle(dn.items[0].serial_and_batch_bundle)
		self.assertFalse(dn.items[0].serial_no)

		first_return = make_sales_return(dn.name)
		first_return.items[0].qty = -1
		first_return.submit()
		second_return = make_sales_return(dn.name)
		second_return.submit()

		first_serial_nos = get_serial_nos_from_bundle(first_return.items[0].serial_and_batch_bundle)
		second_serial_nos = get_serial_nos_from_bundle(second_return.items[0].serial_and_batch_bundle)
		self.assertEqual(second_return.items[0].qty, -2)
		self.assertEqual(sorted(first_serial_nos + second_serial_nos), sorted(delivered))
		self.assertEqual(get_batch_from_bundle(second_return.items[0].serial_and_batch_bundle), batch)
		self.assertEqual(frappe.db.count("Serial No", {"item_code": item}), 5)

	def test_sales_return_against_serial_batch_bundle(self):
		frappe.db.set_single_value(
			"Stock Settings", "do_not_update_serial_batch_on_creation_of_auto_bundle", 1
		)

		batch_item = make_item(
			"Test Sales Return Against Batch Item",
			properties={
				"has_batch_no": 1,
				"is_stock_item": 1,
				"create_new_batch": 1,
				"batch_number_series": "BATCH-TSRABII.#####",
			},
		).name

		serial_item = make_item(
			"Test Sales Return Against Serial NO Item",
			properties={
				"has_serial_no": 1,
				"is_stock_item": 1,
				"serial_no_series": "SN-TSRABII.#####",
			},
		).name

		make_stock_entry(item_code=batch_item, target="_Test Warehouse - _TC", qty=5, basic_rate=100)
		make_stock_entry(item_code=serial_item, target="_Test Warehouse - _TC", qty=5, basic_rate=100)

		dn = create_delivery_note(
			item_code=batch_item,
			qty=5,
			rate=500,
			warehouse="_Test Warehouse - _TC",
			expense_account="Cost of Goods Sold - _TC",
			cost_center="Main - _TC",
			use_serial_batch_fields=0,
			do_not_submit=1,
		)

		dn.append(
			"items",
			{
				"item_code": serial_item,
				"qty": 5,
				"rate": 500,
				"warehouse": "_Test Warehouse - _TC",
				"expense_account": "Cost of Goods Sold - _TC",
				"cost_center": "Main - _TC",
				"use_serial_batch_fields": 0,
			},
		)

		dn.save()
		for row in dn.items:
			self.assertFalse(row.use_serial_batch_fields)

		dn.submit()
		dn.reload()
		for row in dn.items:
			self.assertTrue(row.serial_and_batch_bundle)
			self.assertFalse(row.use_serial_batch_fields)
			self.assertFalse(row.serial_no)
			self.assertFalse(row.batch_no)

		from erpnext.controllers.sales_and_purchase_return import make_return_doc

		return_dn = make_return_doc(dn.doctype, dn.name)
		for row in return_dn.items:
			row.qty = -2
			row.use_serial_batch_fields = 0
		return_dn.save().submit()

		for row in return_dn.items:
			total_qty = frappe.db.get_value(
				"Serial and Batch Bundle", row.serial_and_batch_bundle, "total_qty"
			)

			self.assertEqual(total_qty, 2)

			doc = frappe.get_doc("Serial and Batch Bundle", row.serial_and_batch_bundle)
			if doc.has_serial_no:
				self.assertEqual(len(doc.entries), 2)

			for entry in doc.entries:
				if doc.has_batch_no:
					self.assertEqual(entry.qty, 2)
				else:
					self.assertEqual(entry.qty, 1)

		frappe.db.set_single_value(
			"Stock Settings", "do_not_update_serial_batch_on_creation_of_auto_bundle", 0
		)

	def test_return_single_item_from_bundled_items(self):
		company = frappe.db.get_value("Warehouse", "Stores - TCP1", "company")

		create_stock_reconciliation(
			item_code="_Test Item",
			warehouse="Stores - TCP1",
			qty=50,
			rate=100,
			company=company,
			expense_account="Temporary Opening - TCP1",
		)
		create_stock_reconciliation(
			item_code="_Test Item Home Desktop 100",
			warehouse="Stores - TCP1",
			qty=50,
			rate=100,
			company=company,
			expense_account="Temporary Opening - TCP1",
		)

		dn = create_delivery_note(
			item_code="_Test Product Bundle Item",
			qty=5,
			rate=500,
			company=company,
			warehouse="Stores - TCP1",
			expense_account="Cost of Goods Sold - TCP1",
			cost_center="Main - TCP1",
		)

		# Qty after delivery
		actual_qty_1 = get_qty_after_transaction(warehouse="Stores - TCP1")
		self.assertEqual(actual_qty_1, 25)

		# outgoing_rate
		outgoing_rate = (
			frappe.db.get_value(
				"Stock Ledger Entry",
				{"voucher_type": "Delivery Note", "voucher_no": dn.name, "item_code": "_Test Item"},
				"stock_value_difference",
			)
			/ 25
		)

		# return 'test item' from packed items
		dn1 = create_delivery_note(
			is_return=1,
			return_against=dn.name,
			qty=-10,
			rate=500,
			company=company,
			warehouse="Stores - TCP1",
			expense_account="Cost of Goods Sold - TCP1",
			cost_center="Main - TCP1",
		)

		# qty after return
		actual_qty_2 = get_qty_after_transaction(warehouse="Stores - TCP1")
		self.assertEqual(actual_qty_2, 35)

		# Check incoming rate for return entry
		incoming_rate, stock_value_difference = frappe.db.get_value(
			"Stock Ledger Entry",
			{"voucher_type": "Delivery Note", "voucher_no": dn1.name},
			["incoming_rate", "stock_value_difference"],
		)

		self.assertEqual(flt(incoming_rate, 3), abs(flt(outgoing_rate, 3)))
		stock_in_hand_account = get_inventory_account(company, dn1.items[0].warehouse)

		# Check gl entry for warehouse
		gle_warehouse_amount = frappe.db.get_value(
			"GL Entry",
			{"voucher_type": "Delivery Note", "voucher_no": dn1.name, "account": stock_in_hand_account},
			"debit",
		)

		self.assertEqual(gle_warehouse_amount, stock_value_difference)

	def test_return_entire_bundled_items(self):
		company = frappe.db.get_value("Warehouse", "Stores - TCP1", "company")

		create_stock_reconciliation(
			item_code="_Test Item",
			warehouse="Stores - TCP1",
			qty=50,
			rate=100,
			company=company,
			expense_account="Temporary Opening - TCP1",
		)
		create_stock_reconciliation(
			item_code="_Test Item Home Desktop 100",
			warehouse="Stores - TCP1",
			qty=50,
			rate=100,
			company=company,
			expense_account="Temporary Opening - TCP1",
		)

		actual_qty = get_qty_after_transaction(warehouse="Stores - TCP1")
		self.assertEqual(actual_qty, 50)

		dn = create_delivery_note(
			item_code="_Test Product Bundle Item",
			qty=5,
			rate=500,
			company=company,
			warehouse="Stores - TCP1",
			expense_account="Cost of Goods Sold - TCP1",
			cost_center="Main - TCP1",
		)

		# qty after return
		actual_qty = get_qty_after_transaction(warehouse="Stores - TCP1")
		self.assertEqual(actual_qty, 25)

		#  return bundled item
		dn1 = create_delivery_note(
			item_code="_Test Product Bundle Item",
			is_return=1,
			return_against=dn.name,
			qty=-2,
			rate=500,
			company=company,
			warehouse="Stores - TCP1",
			expense_account="Cost of Goods Sold - TCP1",
			cost_center="Main - TCP1",
		)

		# qty after return
		actual_qty = get_qty_after_transaction(warehouse="Stores - TCP1")
		self.assertEqual(actual_qty, 35)

		# Check incoming rate for return entry
		incoming_rate, stock_value_difference = frappe.db.get_value(
			"Stock Ledger Entry",
			{"voucher_type": "Delivery Note", "voucher_no": dn1.name},
			["incoming_rate", "stock_value_difference"],
		)

		self.assertEqual(incoming_rate, 100)
		stock_in_hand_account = get_inventory_account("_Test Company", dn1.items[0].warehouse)

		# Check gl entry for warehouse
		gle_warehouse_amount = frappe.db.get_value(
			"GL Entry",
			{"voucher_type": "Delivery Note", "voucher_no": dn1.name, "account": stock_in_hand_account},
			"debit",
		)

		self.assertEqual(gle_warehouse_amount, 1400)

	def test_return_bundle_voucher_detail_no_as_packed_item(self):
		"""Return bundle whose voucher_detail_no is the Packed Item (SLE-driven path) must still value on repost."""
		from erpnext.stock.doctype.delivery_note.mapper import make_sales_return

		warehouse = "_Test Warehouse - _TC"
		packed_item = make_item(
			properties={
				"is_stock_item": 1,
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "BATCH-DN-RET-VDN-.#####",
			}
		).name
		bundle_item = make_item(properties={"is_stock_item": 0, "is_sales_item": 1}).name
		make_product_bundle(bundle_item, [packed_item], qty=20)

		make_stock_entry(item_code=packed_item, target=warehouse, qty=60, basic_rate=35)

		dn = create_delivery_note(item_code=bundle_item, warehouse=warehouse, qty=3)

		return_dn = make_sales_return(dn.name)
		return_dn.items[0].qty = -2
		return_dn.submit()
		return_dn.reload()

		packed_row = return_dn.packed_items[0]
		bundle = frappe.get_doc("Serial and Batch Bundle", packed_row.serial_and_batch_bundle)

		# Reproduce the reported state: bundle points at the Packed Item (not the DN Item), valuation at 0.
		bundle.db_set("voucher_detail_no", packed_row.name)
		bundle.db_set({"avg_rate": 0, "total_amount": 0})
		for entry in bundle.entries:
			entry.db_set({"incoming_rate": 0, "stock_value_difference": 0})
		packed_row.db_set("incoming_rate", 0)
		frappe.db.set_value(
			"Stock Ledger Entry",
			{
				"voucher_type": "Delivery Note",
				"voucher_no": return_dn.name,
				"item_code": packed_item,
				"is_cancelled": 0,
			},
			{"incoming_rate": 0, "stock_value_difference": 0},
		)

		frappe.get_doc(
			doctype="Repost Item Valuation",
			based_on="Transaction",
			voucher_type="Delivery Note",
			voucher_no=return_dn.name,
			posting_date=return_dn.posting_date,
			posting_time=return_dn.posting_time,
		).submit()

		bundle.reload()
		self.assertEqual(flt(bundle.avg_rate), 35)

		incoming_rate, stock_value_difference = frappe.db.get_value(
			"Stock Ledger Entry",
			{
				"voucher_type": "Delivery Note",
				"voucher_no": return_dn.name,
				"item_code": packed_item,
				"is_cancelled": 0,
			},
			["incoming_rate", "stock_value_difference"],
		)
		self.assertEqual(flt(incoming_rate), 35)
		self.assertEqual(flt(stock_value_difference), 1400)

	def test_bin_details_of_packed_item(self):
		from erpnext.selling.doctype.product_bundle.test_product_bundle import make_product_bundle
		from erpnext.stock.doctype.item.test_item import make_item

		# test Update Items with product bundle
		if not frappe.db.exists("Item", "_Test Product Bundle Item New"):
			bundle_item = make_item("_Test Product Bundle Item New", {"is_stock_item": 0})
			bundle_item.append(
				"item_defaults", {"company": "_Test Company", "default_warehouse": "_Test Warehouse - _TC"}
			)
			bundle_item.save(ignore_permissions=True)

		make_item("_Packed Item New 1", {"is_stock_item": 1})
		make_product_bundle("_Test Product Bundle Item New", ["_Packed Item New 1"], 2)

		si = create_delivery_note(
			item_code="_Test Product Bundle Item New",
			update_stock=1,
			warehouse="_Test Warehouse - _TC",
			transaction_date=add_days(nowdate(), -1),
			do_not_submit=1,
		)

		make_stock_entry(item="_Packed Item New 1", target="_Test Warehouse - _TC", qty=120, rate=100)

		bin_details = frappe.db.get_value(
			"Inventory Level",
			{"item_code": "_Packed Item New 1", "warehouse": "_Test Warehouse - _TC"},
			["actual_qty", "projected_qty", "ordered_qty"],
			as_dict=1,
		)

		si.transaction_date = nowdate()
		si.save()

		packed_item = si.packed_items[0]
		self.assertEqual(flt(bin_details.actual_qty), flt(packed_item.actual_qty))
		self.assertEqual(flt(bin_details.projected_qty), flt(packed_item.projected_qty))
		self.assertEqual(flt(bin_details.ordered_qty), flt(packed_item.ordered_qty))

	def test_return_for_serialized_items(self):
		se = make_serialized_item(self)

		serial_no = [get_serial_nos_from_bundle(se.get("items")[0].serial_and_batch_bundle)[0]]

		dn = create_delivery_note(
			item_code="_Test Serialized Item With Series", rate=500, serial_no=serial_no
		)

		self.check_serial_no_values(serial_no, {"warehouse": ""})

		# return entry
		dn1 = create_delivery_note(
			item_code="_Test Serialized Item With Series",
			is_return=1,
			return_against=dn.name,
			qty=-1,
			rate=500,
			serial_no=serial_no,
		)

		self.check_serial_no_values(serial_no, {"warehouse": "_Test Warehouse - _TC"})

		dn1.cancel()

		self.check_serial_no_values(serial_no, {"warehouse": ""})

		# the return updated per_returned on the original DN, so refresh before cancelling it
		dn.load_from_db()
		dn.cancel()

		self.check_serial_no_values(
			serial_no,
			{"warehouse": "_Test Warehouse - _TC"},
		)

	def test_delivery_note_internal_transfer_serial_no_status(self):
		from erpnext.selling.doctype.customer.test_customer import create_internal_customer

		item = make_item(
			"_Test Item for Internal Transfer With Serial No Status",
			properties={"has_serial_no": 1, "is_stock_item": 1, "serial_no_series": "INT-SN-.####"},
		).name

		warehouse = "_Test Warehouse - _TC"
		target = "Stores - _TC"
		company = "_Test Company"
		customer = create_internal_customer(represents_company=company)
		rate = 42

		se = make_stock_entry(target=warehouse, qty=5, basic_rate=rate, item_code=item)
		serial_nos = get_serial_nos_from_bundle(se.get("items")[0].serial_and_batch_bundle)

		dn = create_delivery_note(
			item_code=item,
			company=company,
			customer=customer,
			qty=5,
			rate=500,
			warehouse=warehouse,
			target_warehouse=target,
			ignore_pricing_rule=0,
			use_serial_batch_fields=1,
			serial_no="\n".join(get_serial_numbers_from_bundle(se.items[0].serial_and_batch_bundle)),
		)

		for serial_no in serial_nos:
			sn = frappe.db.get_value("Serial No", serial_no, ["status", "warehouse"], as_dict=1)
			self.assertEqual(sn.status, "Active")
			self.assertEqual(sn.warehouse, target)

		dn.cancel()

		for serial_no in serial_nos:
			sn = frappe.db.get_value("Serial No", serial_no, ["status", "warehouse"], as_dict=1)
			self.assertEqual(sn.status, "Active")
			self.assertEqual(sn.warehouse, warehouse)

	def test_delivery_of_bundled_items_to_target_warehouse(self):
		company = frappe.db.get_value("Warehouse", "Stores - TCP1", "company")
		customer_name = "_Test Internal Customer 2"

		set_valuation_method("_Test Item", "FIFO")
		set_valuation_method("_Test Item Home Desktop 100", "FIFO")

		target_warehouse = get_warehouse(
			company=company, abbr="TCP1", warehouse_name="_Test Customer Warehouse"
		).name

		for warehouse in ("Stores - TCP1", target_warehouse):
			create_stock_reconciliation(
				item_code="_Test Item",
				warehouse=warehouse,
				company=company,
				expense_account="Temporary Opening - TCP1",
				qty=500,
				rate=100,
			)
			create_stock_reconciliation(
				item_code="_Test Item Home Desktop 100",
				company=company,
				expense_account="Temporary Opening - TCP1",
				warehouse=warehouse,
				qty=500,
				rate=100,
			)

		dn = create_delivery_note(
			item_code="_Test Product Bundle Item",
			company="_Test Company with perpetual inventory",
			customer=customer_name,
			cost_center="Main - TCP1",
			expense_account="Cost of Goods Sold - TCP1",
			qty=5,
			rate=500,
			warehouse="Stores - TCP1",
			target_warehouse=target_warehouse,
		)

		# qty after delivery
		actual_qty_at_source = get_qty_after_transaction(warehouse="Stores - TCP1")
		self.assertEqual(actual_qty_at_source, 475)

		actual_qty_at_target = get_qty_after_transaction(warehouse=target_warehouse)
		self.assertEqual(actual_qty_at_target, 525)

		# stock value diff for source warehouse for "_Test Item"
		stock_value_difference = frappe.db.get_value(
			"Stock Ledger Entry",
			{
				"voucher_type": "Delivery Note",
				"voucher_no": dn.name,
				"item_code": "_Test Item",
				"warehouse": "Stores - TCP1",
			},
			"stock_value_difference",
		)

		# stock value diff for target warehouse
		stock_value_difference1 = frappe.db.get_value(
			"Stock Ledger Entry",
			{
				"voucher_type": "Delivery Note",
				"voucher_no": dn.name,
				"item_code": "_Test Item",
				"warehouse": target_warehouse,
			},
			"stock_value_difference",
		)

		self.assertEqual(abs(stock_value_difference), stock_value_difference1)

		# Check gl entries
		gl_entries = get_gl_entries("Delivery Note", dn.name)
		self.assertTrue(gl_entries)

		stock_value_difference = abs(
			frappe.get_all(
				"Stock Ledger Entry",
				filters={
					"voucher_type": "Delivery Note",
					"voucher_no": dn.name,
					"warehouse": "Stores - TCP1",
				},
				fields=[{"SUM": "stock_value_difference", "as": "svd"}],
			)[0].svd
		)

		expected_values = {
			"Stock In Hand - TCP1": [0.0, stock_value_difference],
			target_warehouse: [stock_value_difference, 0.0],
		}
		for _i, gle in enumerate(gl_entries):
			self.assertEqual([gle.debit, gle.credit], expected_values.get(gle.account))

	def test_closed_delivery_note(self):
		from erpnext.stock.doctype.delivery_note.delivery_note import update_delivery_note_status

		make_stock_entry(target="Stores - TCP1", qty=5, basic_rate=100)

		dn = create_delivery_note(
			company="_Test Company with perpetual inventory",
			warehouse="Stores - TCP1",
			cost_center="Main - TCP1",
			expense_account="Cost of Goods Sold - TCP1",
			do_not_submit=True,
		)

		dn.submit()

		update_delivery_note_status(dn.name, "Closed")
		self.assertEqual(frappe.db.get_value("Delivery Note", dn.name, "status"), "Closed")

		# The original instance still has the status from before the Delivery Note was closed.
		dn.update_billing_percentage()
		self.assertEqual(frappe.db.get_value("Delivery Note", dn.name, "status"), "Closed")

		# Check cancelling closed delivery note
		dn.load_from_db()
		dn.cancel()
		self.assertEqual(dn.status, "Cancelled")

	def test_sales_order_reference_validation(self):
		so = make_sales_order(po_no="12345")
		dn = create_dn_against_so(so.name, delivered_qty=2, do_not_submit=True)
		dn.items[0].against_sales_order = None
		self.assertRaises(frappe.ValidationError, dn.save)
		dn.reload()
		dn.items[0].so_detail = None
		self.assertRaises(frappe.ValidationError, dn.save)

	def test_dn_billing_status_case1(self):
		# SO -> DN -> SI
		so = make_sales_order(po_no="12345")
		dn = create_dn_against_so(so.name, delivered_qty=2)

		self.assertEqual(dn.status, "To Bill")
		self.assertEqual(dn.per_billed, 0)

		# Testing if Customer's Purchase Order No was rightly copied
		self.assertEqual(dn.po_no, so.po_no)

		si = make_sales_invoice(dn.name)
		si.submit()

		# Testing if Customer's Purchase Order No was rightly copied
		self.assertEqual(dn.po_no, si.po_no)

		dn.load_from_db()
		self.assertEqual(dn.get("items")[0].billed_amt, 200)
		self.assertEqual(dn.per_billed, 100)
		self.assertEqual(dn.status, "Completed")

	def test_make_sales_invoice_after_return_and_credit_note_in_stock_uom(self):
		from erpnext.accounts.doctype.sales_invoice.mapper import make_sales_return as make_credit_note
		from erpnext.stock.doctype.delivery_note.mapper import make_sales_return

		item = make_item(uoms=[{"uom": "Box", "conversion_factor": 4}])
		so = make_sales_order(item_code=item.name, qty=2, uom="Box")
		dn = create_dn_against_so(so.name, 2)

		dn_return = make_sales_return(dn.name)
		dn_return.items[0].update(
			{"uom": item.stock_uom, "conversion_factor": 1, "qty": -4, "rate": dn_return.items[0].rate / 4}
		)
		dn_return.submit()

		si = make_sales_invoice(dn.name)
		self.assertEqual(si.items[0].qty, 1)
		si.submit()

		credit_note = make_credit_note(si.name)
		credit_note.items[0].update(
			{"uom": item.stock_uom, "conversion_factor": 1, "qty": -1, "rate": credit_note.items[0].rate / 4}
		)
		credit_note.submit()
		self.assertEqual(make_sales_invoice(dn.name).items[0].qty, 0.25)

	def test_dn_is_completed_when_unbilled_item_is_returned(self):
		from erpnext.stock.doctype.delivery_note.mapper import make_sales_return

		make_stock_entry(target="_Test Warehouse - _TC", qty=1, basic_rate=100)
		make_stock_entry(item_code="_Test Item 2", target="_Test Warehouse - _TC", qty=1, basic_rate=100)

		dn = create_delivery_note(do_not_submit=True)
		dn.append(
			"items",
			{
				"item_code": "_Test Item 2",
				"warehouse": "_Test Warehouse - _TC",
				"qty": 1,
				"rate": 100,
				"conversion_factor": 1,
				"allow_zero_valuation_rate": 1,
				"expense_account": "Cost of Goods Sold - _TC",
				"cost_center": "_Test Cost Center - _TC",
			},
		)
		dn.submit()

		si = make_sales_invoice(dn.name)
		si.set("items", [item for item in si.items if item.item_code == "_Test Item"])
		si.insert()
		si.submit()

		dn.reload()
		self.assertEqual(dn.per_billed, 50)
		self.assertEqual(dn.status, "Partially Billed")

		return_dn = make_sales_return(dn.name)
		return_dn.set("items", [item for item in return_dn.items if item.item_code == "_Test Item 2"])
		return_dn.insert()
		# Mimic the submit request, which reconstructs the document from client data.
		return_dn = frappe.get_doc(return_dn.as_dict())
		return_dn.submit()

		dn.reload()
		self.assertEqual(dn.items[1].returned_qty, 1)
		self.assertEqual(dn.per_billed, 100)
		self.assertEqual(dn.status, "Completed")

		return_dn.cancel()

		dn.reload()
		self.assertEqual(dn.items[1].returned_qty, 0)
		self.assertEqual(dn.per_billed, 50)
		self.assertEqual(dn.status, "Partially Billed")

	def test_billing_status_repair_patch(self):
		"""Returns submitted before #58869 left the original Delivery Note's per_billed stale.

		The repair patch recalculates such notes: a directly invoiced one whose remaining
		qty was returned becomes Completed, an uninvoiced Sales Order linked one goes back
		to To Bill.
		"""
		from erpnext.patches.v16_0 import recalculate_returned_delivery_note_billing_status as patch
		from erpnext.stock.doctype.delivery_note.mapper import make_sales_return

		# Delivery Note invoiced for 2 of 5 qty, the remaining 3 returned -> fully billed
		make_stock_entry(target="_Test Warehouse - _TC", qty=5, basic_rate=100)
		dn = create_delivery_note(qty=5)

		si = make_sales_invoice(dn.name)
		si.items[0].qty = 2
		si.insert()
		si.submit()

		dn_return = make_sales_return(dn.name)
		dn_return.items[0].qty = -3
		dn_return.insert()
		# Mimic the submit request, which reconstructs the document from client data.
		frappe.get_doc(dn_return.as_dict()).submit()

		dn.load_from_db()
		self.assertEqual(dn.items[0].returned_qty, 3)
		self.assertEqual(dn.per_billed, 100)

		# Sales Order linked Delivery Note, nothing invoiced, partly returned -> unbilled
		so = make_sales_order(qty=10)
		so_dn = create_dn_against_so(so.name, delivered_qty=5)

		so_dn_return = make_sales_return(so_dn.name)
		so_dn_return.items[0].qty = -2
		so_dn_return.insert()
		frappe.get_doc(so_dn_return.as_dict()).submit()

		so_dn.load_from_db()
		self.assertEqual(so_dn.items[0].returned_qty, 2)
		self.assertEqual(so_dn.per_billed, 0)

		# Mimic the state left behind by a return submitted before the fix
		for name, per_billed in ((dn.name, 40), (so_dn.name, 50)):
			frappe.db.set_value(
				"Delivery Note",
				name,
				{"per_billed": per_billed, "status": "Partially Billed"},
				update_modified=False,
			)

		patch.execute()

		dn.load_from_db()
		self.assertEqual(dn.per_billed, 100)
		self.assertEqual(dn.status, "Completed")

		so_dn.load_from_db()
		self.assertEqual(so_dn.per_billed, 0)
		self.assertEqual(so_dn.status, "To Bill")

	def test_dn_billing_status_case2(self):
		# SO -> SI and SO -> DN1, DN2
		from erpnext.selling.doctype.sales_order.mapper import (
			make_delivery_note,
			make_sales_invoice,
		)

		so = make_sales_order(po_no="12345")

		si = make_sales_invoice(so.name)
		si.get("items")[0].qty = 5
		si.insert()
		si.submit()

		# Testing if Customer's Purchase Order No was rightly copied
		self.assertEqual(so.po_no, si.po_no)

		frappe.db.set_single_value("Stock Settings", "allow_negative_stock", 1)

		dn1 = make_delivery_note(so.name)
		dn1.get("items")[0].qty = 2
		dn1.submit()

		# Testing if Customer's Purchase Order No was rightly copied
		self.assertEqual(so.po_no, dn1.po_no)

		dn2 = make_delivery_note(so.name)
		dn2.get("items")[0].qty = 3
		dn2.submit()

		# Testing if Customer's Purchase Order No was rightly copied
		self.assertEqual(so.po_no, dn2.po_no)

		dn1.load_from_db()
		self.assertEqual(dn1.get("items")[0].billed_amt, 200)
		self.assertEqual(dn1.per_billed, 100)
		self.assertEqual(dn1.status, "Completed")

		self.assertEqual(dn2.get("items")[0].billed_amt, 300)
		self.assertEqual(dn2.per_billed, 100)
		self.assertEqual(dn2.status, "Completed")

	def test_mapping_same_dn_twice_is_idempotent(self):
		# "Get Items From > Delivery Note" passes the in-progress invoice back as target_doc.
		# Selecting the same DN again must not append a second row for the same dn_detail.
		dn = create_delivery_note(qty=5)

		si = make_sales_invoice(dn.name)
		self.assertEqual(len(si.items), 1)
		self.assertEqual(si.items[0].qty, 5)

		si = make_sales_invoice(dn.name, target_doc=si)
		self.assertEqual(len(si.items), 1)
		self.assertEqual(si.items[0].qty, 5)

		# a partly reduced draft row still tops up to the delivered qty
		si.items[0].qty = 2
		si = make_sales_invoice(dn.name, target_doc=si)
		self.assertEqual(len(si.items), 2)
		self.assertEqual([d.qty for d in si.items], [2, 3])

	def test_dn_billing_falls_back_to_qty_when_amount_is_short(self):
		# SO -> DN (qty 5 @ 100 => amount 500), invoiced fully but at a lower rate.
		# The invoiced amount (400) stays below the delivery amount (500), so billing
		# is measured by quantity and the DN still reaches 100% once fully invoiced.
		so = make_sales_order(po_no="12345")
		dn = create_dn_against_so(so.name, delivered_qty=5)

		self.assertEqual(dn.status, "To Bill")
		self.assertEqual(dn.per_billed, 0)

		# Partial quantity invoiced at a reduced rate -> billed by qty fraction (2 / 5).
		si1 = make_sales_invoice(dn.name)
		si1.items[0].qty = 2
		si1.items[0].rate = 80
		si1.insert()
		si1.submit()

		dn.load_from_db()
		self.assertEqual(dn.items[0].billed_amt, 160)
		self.assertEqual(dn.per_billed, 40)
		self.assertEqual(dn.status, "Partially Billed")

		# Remaining quantity invoiced; total invoiced amount (400) is still below the
		# delivery amount (500), yet all 5 qty are billed -> fully billed.
		si2 = make_sales_invoice(dn.name)
		si2.items[0].qty = 3
		si2.items[0].rate = 80
		si2.insert()
		si2.submit()

		dn.load_from_db()
		self.assertEqual(dn.items[0].billed_amt, 400)
		self.assertEqual(dn.per_billed, 100)
		self.assertEqual(dn.status, "Completed")

	def test_dn_qty_billing_ignores_credit_note_that_does_not_update_dn(self):
		from erpnext.accounts.doctype.sales_invoice.mapper import make_sales_return

		so = make_sales_order(po_no="12345", qty=5)
		dn = create_dn_against_so(so.name, delivered_qty=5)

		si = make_sales_invoice(dn.name)
		si.items[0].rate = 80
		si.insert()
		si.submit()

		dn.load_from_db()
		self.assertEqual(dn.per_billed, 100)

		credit_note = make_sales_return(si.name)
		credit_note.update_billed_amount_in_delivery_note = 0
		credit_note.items[0].qty = -2
		credit_note.items[0].stock_qty = -2
		credit_note.insert()
		credit_note.submit()

		dn.load_from_db()
		dn.update_billing_percentage(update_modified=False)
		dn.load_from_db()
		self.assertEqual(dn.items[0].billed_amt, 400)
		self.assertEqual(dn.get_invoiced_qty_map()[dn.items[0].name], 5)
		self.assertEqual(dn.per_billed, 100)

	def test_dn_billing_falls_back_to_qty_for_so_linked_invoice(self):
		# SO (qty 5 @ 100) -> two DNs (3 + 2) -> one SI from the SO at a lower rate; the SI
		# links via so_detail, so invoiced qty is split across the DNs FIFO to 100% each.
		from erpnext.selling.doctype.sales_order.mapper import make_sales_invoice as make_si_from_so

		so = make_sales_order(po_no="12345", qty=5)
		dn1 = create_dn_against_so(so.name, delivered_qty=3)
		dn2 = create_dn_against_so(so.name, delivered_qty=2)

		si = make_si_from_so(so.name)
		for item in si.items:
			item.rate = 80
		si.insert()
		si.submit()

		dn1.load_from_db()
		dn2.load_from_db()

		# Amount FIFO: dn1 absorbs 300, dn2 gets the remaining 100 of the 400 billed.
		self.assertEqual(dn1.items[0].billed_amt, 300)
		self.assertEqual(dn2.items[0].billed_amt, 100)

		# Qty FIFO: dn1 3/3, dn2 2/2 -> both fully billed despite dn2's short amount.
		self.assertEqual(dn1.per_billed, 100)
		self.assertEqual(dn1.status, "Completed")
		self.assertEqual(dn2.per_billed, 100)
		self.assertEqual(dn2.status, "Completed")

	def test_so_linked_qty_fifo_is_net_of_returns(self):
		# SO qty 10 -> DN1 5 (2 returned) + DN2 2 -> SI-from-SO for 5 units. DN1's FIFO
		# capacity must be its net qty (3), so the 5 invoiced units split 3/2 and both
		# DNs reach 100%; a gross-qty cap would give DN1 all 5 and leave DN2 at 0%.
		from erpnext.selling.doctype.sales_order.mapper import make_sales_invoice as make_si_from_so
		from erpnext.stock.doctype.delivery_note.mapper import make_sales_return

		so = make_sales_order(po_no="12345", qty=10)
		dn1 = create_dn_against_so(so.name, delivered_qty=5)

		ret = make_sales_return(dn1.name)
		ret.items[0].qty = -2
		ret.items[0].stock_qty = -2
		ret.submit()
		# nudge the is_return status_updater so DN1's returned_qty is set (auto on submit in prod)
		frappe.get_doc("Delivery Note", ret.name).update_prevdoc_status()

		dn2 = create_dn_against_so(so.name, delivered_qty=2)

		si = make_si_from_so(so.name)
		si.items[0].qty = 5
		si.insert()
		si.submit()

		dn1.load_from_db()
		dn2.load_from_db()
		self.assertEqual(dn1.items[0].returned_qty, 2)
		self.assertEqual(dn1.per_billed, 100)
		self.assertEqual(dn1.status, "Completed")
		self.assertEqual(dn2.per_billed, 100)
		self.assertEqual(dn2.status, "Completed")

	@ERPNextTestSuite.change_settings("Accounts Settings", {"delete_linked_ledger_entries": True})
	def test_sales_invoice_qty_after_return(self):
		from erpnext.stock.doctype.delivery_note.mapper import make_sales_return

		item = make_item(
			"Test Sales Invoice Qty After Return",
			properties={"is_stock_item": 1, "stock_uom": "Nos"},
		)

		make_stock_entry(item_code=item.name, target="_Test Warehouse - _TC", qty=10, basic_rate=100)

		dn = create_delivery_note(item_code=item.name, qty=10)

		dnr1 = make_sales_return(dn.name)
		dnr1.get("items")[0].qty = -3
		dnr1.save().submit()

		dnr2 = make_sales_return(dn.name)
		dnr2.get("items")[0].qty = -2
		dnr2.save().submit()

		si = make_sales_invoice(dn.name)
		si.save().submit()

		self.assertEqual(si.get("items")[0].qty, 5)

		si.reload().cancel().delete()
		dnr2.reload().cancel().delete()
		dnr1.reload().cancel().delete()
		dn.reload().cancel().delete()

	def test_dn_billing_status_case3(self):
		# SO -> DN1 -> SI and SO -> SI and SO -> DN2
		from erpnext.selling.doctype.sales_order.mapper import make_delivery_note
		from erpnext.selling.doctype.sales_order.mapper import (
			make_sales_invoice as make_sales_invoice_from_so,
		)

		frappe.db.set_single_value("Stock Settings", "allow_negative_stock", 1)

		so = make_sales_order(po_no="12345")

		dn1 = make_delivery_note(so.name)
		dn1.get("items")[0].qty = 2
		dn1.submit()

		# Testing if Customer's Purchase Order No was rightly copied
		self.assertEqual(dn1.po_no, so.po_no)

		si1 = make_sales_invoice(dn1.name)
		si1.submit()

		# Testing if Customer's Purchase Order No was rightly copied
		self.assertEqual(dn1.po_no, si1.po_no)

		dn1.load_from_db()
		self.assertEqual(dn1.per_billed, 100)

		si2 = make_sales_invoice_from_so(so.name)
		si2.get("items")[0].qty = 4
		si2.submit()

		# Testing if Customer's Purchase Order No was rightly copied
		self.assertEqual(si2.po_no, so.po_no)

		dn2 = make_delivery_note(so.name)
		dn2.get("items")[0].qty = 5
		dn2.submit()

		# Testing if Customer's Purchase Order No was rightly copied
		self.assertEqual(dn2.po_no, so.po_no)

		dn1.load_from_db()
		self.assertEqual(dn1.get("items")[0].billed_amt, 200)
		self.assertEqual(dn1.per_billed, 100)
		self.assertEqual(dn1.status, "Completed")

		self.assertEqual(dn2.get("items")[0].billed_amt, 400)
		self.assertEqual(dn2.per_billed, 80)
		# Since 20% of DN2 is yet to be billed, it should be classified as partially billed.
		self.assertEqual(dn2.status, "Partially Billed")

	def test_dn_billing_status_case4(self):
		# SO -> SI -> DN
		from erpnext.accounts.doctype.sales_invoice.mapper import make_delivery_note
		from erpnext.selling.doctype.sales_order.mapper import make_sales_invoice

		so = make_sales_order(po_no="12345")

		si = make_sales_invoice(so.name)
		si.submit()

		# Testing if Customer's Purchase Order No was rightly copied
		self.assertEqual(so.po_no, si.po_no)

		dn = make_delivery_note(si.name)
		dn.submit()

		# Testing if Customer's Purchase Order No was rightly copied
		self.assertEqual(dn.po_no, si.po_no)

		self.assertEqual(dn.get("items")[0].billed_amt, 1000)
		self.assertEqual(dn.per_billed, 100)
		self.assertEqual(dn.status, "Completed")

	def test_dn_billing_status_case5(self):
		# SO -> SI(with update stock partial invoice)
		# SO -> DN
		from erpnext.selling.doctype.sales_order.mapper import make_delivery_note, make_sales_invoice

		so = make_sales_order(po_no="12345")

		si = make_sales_invoice(so.name)
		si.get("items")[0].qty = 5
		si.update_stock = 1
		si.submit()

		# Testing if Customer's Purchase Order No was rightly copied
		self.assertEqual(so.po_no, si.po_no)

		dn = make_delivery_note(so.name)
		dn.submit()

		self.assertEqual(dn.get("items")[0].billed_amt, 0)
		self.assertEqual(dn.per_billed, 0)
		self.assertEqual(dn.status, "To Bill")

	def test_credit_note_against_so_bills_no_later_dn(self):
		from erpnext.accounts.doctype.sales_invoice.mapper import make_delivery_note as make_dn_from_si
		from erpnext.selling.doctype.sales_order.mapper import make_delivery_note as make_dn_from_so
		from erpnext.selling.doctype.sales_order.mapper import make_sales_invoice as make_si_from_so

		frappe.db.set_single_value("Stock Settings", "allow_negative_stock", 1)
		so = make_sales_order(qty=10)
		si = make_si_from_so(so.name)
		si.items[0].qty = 5
		si.submit()
		make_dn_from_si(si.name).submit()

		credit_note = make_invoice_return(si.name)
		credit_note.items[0].qty = -2
		credit_note.submit()

		dn = make_dn_from_so(so.name)
		dn.submit()
		self.assertEqual(dn.items[0].billed_amt, 0)
		self.assertEqual(dn.per_billed, 0)

	def test_zero_amount_dn_is_billed_by_qty(self):
		from erpnext.accounts.doctype.sales_invoice.mapper import make_delivery_note as make_dn_from_si
		from erpnext.selling.doctype.sales_order.mapper import make_delivery_note as make_dn_from_so
		from erpnext.selling.doctype.sales_order.mapper import make_sales_invoice as make_si_from_so

		item = make_item(properties={"is_stock_item": 0}).name

		def submit_at_zero_rate(doc):
			doc.items[0].rate = doc.items[0].price_list_rate = 0
			doc.submit()
			return doc

		# SO -> SI for 2 of 5 -> DN for 5
		so = submit_at_zero_rate(make_sales_order(item_code=item, qty=5, do_not_save=True))
		si = make_si_from_so(so.name)
		si.items[0].qty = 2
		si.submit()
		dn = make_dn_from_so(so.name)
		dn.submit()
		self.assertEqual(dn.per_billed, 40)

		# SI -> DN
		si = submit_at_zero_rate(create_sales_invoice(item_code=item, qty=5, do_not_save=True))
		dn = make_dn_from_si(si.name)
		dn.submit()
		self.assertEqual(dn.per_billed, 100)

		# SO -> DN -> SI, then cancel the SI
		so = submit_at_zero_rate(make_sales_order(item_code=item, qty=5, do_not_save=True))
		dn = make_dn_from_so(so.name)
		dn.submit()
		si = make_sales_invoice(dn.name)
		si.submit()
		dn.reload()
		self.assertEqual(dn.per_billed, 100)

		si.cancel()
		dn.reload()
		self.assertEqual(dn.per_billed, 0)

		# Invoiced 1 of 5 at a rate: still billed by qty
		si = make_sales_invoice(dn.name)
		si.items[0].qty = 1
		si.items[0].rate = 100
		si.submit()
		dn.reload()
		self.assertEqual(dn.per_billed, 20)

	def test_return_in_stock_uom_is_billed_in_row_uom(self):
		from erpnext.selling.doctype.sales_order.mapper import make_sales_invoice as make_si_from_so

		# returned_qty is in stock UOM: 1 Box returned is 4 units, not 4 Boxes
		item = make_item(
			properties={"valuation_rate": 100}, uoms=[{"uom": "Box", "conversion_factor": 4}]
		).name

		def bill_and_return_one_of_two_boxes(rate, invoice_from_so):
			so = make_sales_order(item_code=item, qty=2, uom="Box", do_not_save=True)
			so.items[0].rate = so.items[0].price_list_rate = rate
			so.submit()
			dn = create_dn_against_so(so.name, 2)

			si = make_si_from_so(so.name) if invoice_from_so else make_sales_invoice(dn.name)
			si.items[0].qty = 1
			si.submit()

			dn_return = make_sales_return(dn.name)
			dn_return.items[0].qty = -1
			dn_return.submit()

			dn.reload()
			self.assertEqual(dn.items[0].returned_qty, 4)
			self.assertEqual(dn.per_billed, 100)

		bill_and_return_one_of_two_boxes(rate=100, invoice_from_so=False)
		# Zero-amount, invoiced against the Sales Order: billed by qty
		bill_and_return_one_of_two_boxes(rate=0, invoice_from_so=True)

	def test_delivery_trip(self):
		dn = create_delivery_note()
		dt = make_delivery_trip(dn.name)
		self.assertEqual(dn.name, dt.delivery_stops[0].delivery_note)
		dt.delivery_stops[0].customer_address = "fake string"
		dt.flags.ignore_mandatory = True
		dt.save()
		dn.reload()
		self.assertEqual(dn.delivery_trip, dt.name)

		dn = create_delivery_note(do_not_submit=True)
		dt = make_delivery_trip(dn.name)
		self.assertEqual(dn.name, dt.delivery_stops[0].delivery_note)
		dt.driver = create_driver().name
		self.assertRaisesRegex(
			frappe.exceptions.ValidationError,
			r"^Delivery Notes should not be in draft state when submitting a Delivery Trip.*",
			dt.submit,
		)

	def test_delivery_note_with_cost_center(self):
		from erpnext.accounts.doctype.cost_center.test_cost_center import create_cost_center

		cost_center = "_Test Cost Center for BS Account - TCP1"
		create_cost_center(
			cost_center_name="_Test Cost Center for BS Account",
			company="_Test Company with perpetual inventory",
		)

		set_valuation_method("_Test Item", "FIFO")

		make_stock_entry(target="Stores - TCP1", qty=5, basic_rate=100)

		stock_in_hand_account = get_inventory_account("_Test Company with perpetual inventory")
		dn = create_delivery_note(
			company="_Test Company with perpetual inventory",
			warehouse="Stores - TCP1",
			expense_account="Cost of Goods Sold - TCP1",
			cost_center=cost_center,
		)

		gl_entries = get_gl_entries("Delivery Note", dn.name)
		self.assertTrue(gl_entries)

		expected_values = {
			dn.items[0].expense_account: {"cost_center": cost_center},
			stock_in_hand_account: {"cost_center": cost_center},
		}
		for _i, gle in enumerate(gl_entries):
			self.assertEqual(expected_values[gle.account]["cost_center"], gle.cost_center)

	def test_delivery_note_cost_center_with_balance_sheet_account(self):
		cost_center = "Main - TCP1"

		set_valuation_method("_Test Item", "FIFO")

		make_stock_entry(target="Stores - TCP1", qty=5, basic_rate=100)

		stock_in_hand_account = get_inventory_account("_Test Company with perpetual inventory")
		dn = create_delivery_note(
			company="_Test Company with perpetual inventory",
			warehouse="Stores - TCP1",
			cost_center="Main - TCP1",
			expense_account="Cost of Goods Sold - TCP1",
			do_not_submit=1,
		)

		dn.get("items")[0].cost_center = None
		dn.submit()

		gl_entries = get_gl_entries("Delivery Note", dn.name)

		self.assertTrue(gl_entries)
		expected_values = {
			dn.items[0].expense_account: {"cost_center": cost_center},
			stock_in_hand_account: {"cost_center": cost_center},
		}
		for _i, gle in enumerate(gl_entries):
			self.assertEqual(expected_values[gle.account]["cost_center"], gle.cost_center)

	def test_make_sales_invoice_from_dn_for_returned_qty(self):
		from erpnext.selling.doctype.sales_order.mapper import make_delivery_note
		from erpnext.stock.doctype.delivery_note.mapper import make_sales_invoice

		so = make_sales_order(qty=2)
		so.submit()

		dn = make_delivery_note(so.name)
		dn.submit()

		dn1 = create_delivery_note(is_return=1, return_against=dn.name, qty=-1, do_not_submit=True)
		dn1.items[0].against_sales_order = so.name
		dn1.items[0].so_detail = so.items[0].name
		dn1.items[0].dn_detail = dn.items[0].name
		dn1.submit()

		si = make_sales_invoice(dn.name)
		self.assertEqual(si.items[0].qty, 1)

	@ERPNextTestSuite.change_settings("Selling Settings", {"allow_multiple_items": 1})
	def test_make_sales_invoice_from_dn_with_returned_qty_duplicate_items(self):
		from erpnext.stock.doctype.delivery_note.mapper import make_sales_invoice

		dn = create_delivery_note(qty=8, do_not_submit=True)
		dn.append(
			"items",
			{
				"item_code": "_Test Item",
				"warehouse": "_Test Warehouse - _TC",
				"qty": 1,
				"rate": 100,
				"conversion_factor": 1.0,
				"expense_account": "Cost of Goods Sold - _TC",
				"cost_center": "_Test Cost Center - _TC",
			},
		)
		dn.submit()

		si1 = make_sales_invoice(dn.name)
		si1.items[0].qty = 4
		si1.items.pop(1)
		si1.save()
		si1.submit()

		dn1 = create_delivery_note(is_return=1, return_against=dn.name, qty=-2, do_not_submit=True)
		dn1.items[0].dn_detail = dn.items[0].name
		dn1.submit()

		si2 = make_sales_invoice(dn.name)
		self.assertEqual(si2.items[0].qty, 2)
		self.assertEqual(si2.items[1].qty, 1)

	@ERPNextTestSuite.change_settings(
		"Stock Settings",
		{"use_serial_batch_fields": 0, "auto_create_serial_and_batch_bundle_for_outward": 1},
	)
	def test_bundle_rows_of_a_repeated_serialized_component_get_their_own_serial_nos(self):
		bundle = make_item(properties={"is_stock_item": 0}).name
		component = make_item(
			properties={"is_stock_item": 1, "has_serial_no": 1, "serial_no_series": "TRSC-.#####"}
		).name
		product_bundle = frappe.get_doc({"doctype": "Product Bundle", "new_item_code": bundle})
		product_bundle.append("items", {"item_code": component, "qty": 1})
		product_bundle.append("items", {"item_code": component, "qty": 2})
		product_bundle.insert().submit()
		make_stock_entry(item_code=component, target="_Test Warehouse - _TC", qty=10, basic_rate=100)

		dn = create_delivery_note(item_code=bundle, qty=1)

		serial_nos = [get_serial_nos_from_bundle(row.serial_and_batch_bundle) for row in dn.packed_items]
		self.assertEqual([len(numbers) for numbers in serial_nos], [1, 2])
		self.assertFalse(set(serial_nos[0]) & set(serial_nos[1]))

	@ERPNextTestSuite.change_settings(
		"Stock Settings",
		{"use_serial_batch_fields": 0, "auto_create_serial_and_batch_bundle_for_outward": 1},
	)
	def test_bundle_rows_of_a_repeated_batched_component_do_not_overdraw_a_batch(self):
		self.assertEqual(sorted(self.deliver_bundle_of_a_repeated_batched_component().values()), [1, 2])

	@ERPNextTestSuite.change_settings(
		"Stock Settings",
		{"use_serial_batch_fields": 1, "auto_create_serial_and_batch_bundle_for_outward": 1},
	)
	def test_bundle_rows_of_a_repeated_batched_component_do_not_overdraw_a_batch_with_batch_fields(self):
		self.assertEqual(sorted(self.deliver_bundle_of_a_repeated_batched_component().values()), [1, 2])

	def deliver_bundle_of_a_repeated_batched_component(self):
		"""Return the qty picked from each batch by a bundle of 1 and 2 of the same batched component."""
		bundle = make_item(properties={"is_stock_item": 0}).name
		component = make_item(
			properties={
				"is_stock_item": 1,
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "TRBC-.#####",
			}
		).name
		product_bundle = frappe.get_doc({"doctype": "Product Bundle", "new_item_code": bundle})
		product_bundle.append("items", {"item_code": component, "qty": 1})
		product_bundle.append("items", {"item_code": component, "qty": 2})
		product_bundle.insert().submit()
		make_stock_entry(item_code=component, target="_Test Warehouse - _TC", qty=2, basic_rate=100)
		make_stock_entry(item_code=component, target="_Test Warehouse - _TC", qty=10, basic_rate=100)

		dn = create_delivery_note(item_code=bundle, qty=1)

		picked = defaultdict(float)
		for row in dn.packed_items:
			for entry in frappe.get_all(
				"Serial and Batch Entry",
				filters={"parent": row.serial_and_batch_bundle},
				fields=["batch_no", "qty"],
			):
				picked[entry.batch_no] += abs(entry.qty)
		return picked

	@ERPNextTestSuite.change_settings(
		"Stock Settings",
		{"use_serial_batch_fields": 1, "auto_create_serial_and_batch_bundle_for_outward": 1},
	)
	@ERPNextTestSuite.change_settings("Selling Settings", {"allow_multiple_items": 1})
	def test_auto_picked_row_skips_batch_qty_of_a_row_with_batch_no_without_batch_fields(self):
		item, first_batch = self.make_item_with_two_batches("TRBF-.#####")

		# e.g. through the REST API: a batch_no without use_serial_batch_fields
		self.assert_auto_picked_row_skips_first_row_batch_qty(item, first_batch, {"batch_no": first_batch})

	@ERPNextTestSuite.change_settings(
		"Stock Settings",
		{"use_serial_batch_fields": 1, "auto_create_serial_and_batch_bundle_for_outward": 1},
	)
	@ERPNextTestSuite.change_settings("Selling Settings", {"allow_multiple_items": 1})
	def test_auto_picked_row_skips_batch_qty_of_a_row_with_bundle(self):
		item, first_batch = self.make_item_with_two_batches("TRBS-.#####")

		# e.g. through the REST API: a draft bundle without use_serial_batch_fields
		bundle = make_serial_batch_bundle(
			{
				"item_code": item,
				"warehouse": "_Test Warehouse - _TC",
				"voucher_type": "Delivery Note",
				"qty": 8,
				"batches": frappe._dict({first_batch: 8}),
				"type_of_transaction": "Outward",
				"do_not_submit": True,
			}
		)
		self.assert_auto_picked_row_skips_first_row_batch_qty(
			item, first_batch, {"serial_and_batch_bundle": bundle.name}
		)

	@ERPNextTestSuite.change_settings(
		"Stock Settings",
		{"use_serial_batch_fields": 1, "auto_create_serial_and_batch_bundle_for_outward": 1},
	)
	@ERPNextTestSuite.change_settings("Selling Settings", {"allow_multiple_items": 1})
	def test_auto_set_batch_skips_batch_qty_of_a_row_in_another_warehouse(self):
		item, first_batch = self.make_item_with_two_batches("TRBW-.#####")
		make_stock_entry(
			item_code=item,
			target="_Test Warehouse 1 - _TC",
			qty=10,
			basic_rate=100,
			batch_no=first_batch,
			use_serial_batch_fields=1,
		)

		dn = create_delivery_note(item_code=item, qty=8, do_not_save=True)
		dn.items[0].batch_no = first_batch
		dn.append(
			"items",
			{**dn.items[0].as_dict(), "name": None, "idx": None, "qty": 5, "batch_no": None},
		)
		dn.items[1].update({"warehouse": "_Test Warehouse 1 - _TC", "use_serial_batch_fields": 1})
		dn.insert()

		self.assertEqual(dn.items[1].batch_no, first_batch)

	def make_item_with_two_batches(self, batch_number_series):
		"""Batched item received in two batches of 10."""
		item = make_item(
			properties={
				"is_stock_item": 1,
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": batch_number_series,
			}
		).name
		se = make_stock_entry(item_code=item, target="_Test Warehouse - _TC", qty=10, basic_rate=100)
		make_stock_entry(item_code=item, target="_Test Warehouse - _TC", qty=10, basic_rate=100)
		return item, get_batch_from_bundle(se.items[0].serial_and_batch_bundle)

	def assert_auto_picked_row_skips_first_row_batch_qty(self, item, first_batch, first_row):
		"""Second row (5, auto-picked) gets only the 2 left of first_batch after the first row (8)."""
		dn = create_delivery_note(item_code=item, qty=8, do_not_save=True)
		dn.items[0].update({**first_row, "use_serial_batch_fields": 0})
		dn.append(
			"items",
			{
				**dn.items[0].as_dict(),
				"name": None,
				"idx": None,
				"qty": 5,
				"batch_no": None,
				"serial_and_batch_bundle": None,
			},
		)
		dn.items[1].use_serial_batch_fields = 1
		dn.insert()
		dn.submit()

		self.assertEqual(get_batches_from_bundle(dn.items[1].serial_and_batch_bundle)[first_batch], -2)

	@ERPNextTestSuite.change_settings(
		"Stock Settings",
		{"use_serial_batch_fields": 1, "auto_create_serial_and_batch_bundle_for_outward": 1},
	)
	@ERPNextTestSuite.change_settings("Selling Settings", {"allow_multiple_items": 1})
	def test_auto_set_batch_skips_batch_qty_of_a_later_row_without_stock_qty(self):
		self.assert_auto_set_batch_skips_later_row_without_stock_qty({"qty": 8})

	@ERPNextTestSuite.change_settings(
		"Stock Settings",
		{"use_serial_batch_fields": 1, "auto_create_serial_and_batch_bundle_for_outward": 1},
	)
	@ERPNextTestSuite.change_settings("Selling Settings", {"allow_multiple_items": 1})
	def test_auto_set_batch_skips_batch_qty_of_a_later_row_without_conversion_factor(self):
		self.assert_auto_set_batch_skips_later_row_without_stock_qty(
			{"qty": 4, "uom": "Box", "conversion_factor": None}
		)

	@ERPNextTestSuite.change_settings(
		"Stock Settings",
		{"use_serial_batch_fields": 1, "auto_create_serial_and_batch_bundle_for_outward": 1},
	)
	@ERPNextTestSuite.change_settings("Selling Settings", {"allow_multiple_items": 1})
	def test_auto_set_batch_counts_a_later_row_without_uom_in_default_sales_uom(self):
		dn = self.assert_auto_set_batch_skips_later_row_without_stock_qty(
			{"qty": 4, "uom": None, "conversion_factor": None}, sales_uom="Box"
		)
		self.assertEqual(dn.items[1].stock_qty, 8)

	@ERPNextTestSuite.change_settings(
		"Stock Settings",
		{"use_serial_batch_fields": 1, "auto_create_serial_and_batch_bundle_for_outward": 1},
	)
	@ERPNextTestSuite.change_settings("Selling Settings", {"allow_multiple_items": 1})
	def test_auto_set_batch_counts_a_later_row_in_stock_uom_at_conversion_factor_1(self):
		self.assert_auto_set_batch_skips_later_row_without_stock_qty({"qty": 8, "conversion_factor": 0.5})

	def assert_auto_set_batch_skips_later_row_without_stock_qty(self, later_row, sales_uom=None):
		item = make_item(
			properties={
				"is_stock_item": 1,
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "TRLS-.#####",
				"sales_uom": sales_uom,
			},
			uoms=[{"uom": "Box", "conversion_factor": 2}],
		)
		first = make_stock_entry(item_code=item.name, target="_Test Warehouse - _TC", qty=10, basic_rate=100)
		second = make_stock_entry(item_code=item.name, target="_Test Warehouse - _TC", qty=10, basic_rate=100)
		first_batch = get_batch_from_bundle(first.items[0].serial_and_batch_bundle)
		second_batch = get_batch_from_bundle(second.items[0].serial_and_batch_bundle)

		# e.g. through the REST API: rows without stock_qty
		dn = create_delivery_note(item_code=item.name, qty=5, do_not_save=True)
		dn.items[0].uom = item.stock_uom
		dn.append(
			"items",
			{**dn.items[0].as_dict(), "name": None, "idx": None, "batch_no": first_batch, **later_row},
		)
		for row in dn.items:
			row.update({"use_serial_batch_fields": 1, "stock_qty": None})
		dn.insert()
		dn.submit()

		self.assertEqual(
			get_batches_from_bundle(dn.items[0].serial_and_batch_bundle), {first_batch: -2, second_batch: -3}
		)
		return dn

	@ERPNextTestSuite.change_settings(
		"Stock Settings",
		{"use_serial_batch_fields": 1, "auto_create_serial_and_batch_bundle_for_outward": 1},
	)
	@ERPNextTestSuite.change_settings("Selling Settings", {"allow_multiple_items": 1})
	def test_auto_set_batch_covering_a_fractional_stock_qty_exactly(self):
		item = make_item(
			properties={
				"is_stock_item": 1,
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "TRFQ-.#####",
				"stock_uom": "Kg",
			},
			uoms=[{"uom": "Box", "conversion_factor": 0.1}],
		)
		se = make_stock_entry(item_code=item.name, target="_Test Warehouse - _TC", qty=1, basic_rate=100)
		batch = get_batch_from_bundle(se.items[0].serial_and_batch_bundle)

		dn = create_delivery_note(item_code=item.name, qty=0.7, do_not_save=True)
		dn.items[0].update({"uom": "Kg", "batch_no": batch, "use_serial_batch_fields": 1})
		# 3 x 0.1 is 0.30000000000000004 and the batch has 0.3 left
		dn.append(
			"items",
			{**dn.items[0].as_dict(), "name": None, "idx": None, "qty": 3, "uom": "Box", "batch_no": None},
		)
		dn.items[1].update({"conversion_factor": 0.1, "stock_qty": None})
		dn.insert()

		self.assertEqual(dn.items[1].batch_no, batch)

	@ERPNextTestSuite.change_settings(
		"Stock Settings",
		{"use_serial_batch_fields": 1, "auto_create_serial_and_batch_bundle_for_outward": 1},
	)
	@ERPNextTestSuite.change_settings("Selling Settings", {"allow_multiple_items": 1})
	def test_auto_set_batch_counts_a_packed_item_at_its_bundle_row_qty_now(self):
		item, bundle, first_batch, second_batch = make_bundle_of_a_batch_item("TRPQ-.#####")

		dn = create_delivery_note(item_code=bundle, qty=5, do_not_submit=True)
		dn.packed_items[0].update({"batch_no": first_batch, "use_serial_batch_fields": 1})
		dn.save()
		dn.items[0].qty = 10
		dn.append("items", get_serial_batch_item_row(item, 5))
		dn.save()
		dn.submit()

		self.assertEqual(dn.items[1].batch_no, second_batch)

	@ERPNextTestSuite.change_settings(
		"Stock Settings",
		{"use_serial_batch_fields": 1, "auto_create_serial_and_batch_bundle_for_outward": 1},
	)
	@ERPNextTestSuite.change_settings("Selling Settings", {"allow_multiple_items": 1})
	def test_auto_set_batch_skips_a_packed_item_of_a_removed_bundle_row(self):
		item, bundle, first_batch, _second_batch = make_bundle_of_a_batch_item("TRPR-.#####")

		dn = create_delivery_note(item_code=bundle, qty=10, do_not_submit=True)
		dn.packed_items[0].update({"batch_no": first_batch, "use_serial_batch_fields": 1})
		dn.save()
		dn.set("items", [get_serial_batch_item_row(item, 5)])
		dn.save()

		self.assertEqual(dn.items[0].batch_no, first_batch)

	@ERPNextTestSuite.change_settings(
		"Stock Settings",
		{
			"use_serial_batch_fields": 1,
			"auto_create_serial_and_batch_bundle_for_outward": 1,
			"allow_to_edit_stock_uom_qty_for_sales": 1,
		},
	)
	@ERPNextTestSuite.change_settings("Selling Settings", {"allow_multiple_items": 1})
	def test_auto_set_batch_counts_a_packed_item_at_its_rounded_bundle_row_stock_qty(self):
		conversion_factor = 0.666666667
		item = make_item(
			properties={
				"is_stock_item": 1,
				"stock_uom": "Kg",
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "TRPU-.#####",
			}
		).name
		bundle = make_item(
			properties={
				"is_stock_item": 0,
				"stock_uom": "Kg",
				"uoms": [{"uom": "Box", "conversion_factor": conversion_factor}],
			}
		).name
		make_product_bundle(bundle, [item], qty=10)
		# leaves 1 Kg free only if the packed qty is counted from the unrounded bundle stock qty
		batch_qty = flt(10 * conversion_factor, frappe.get_precision("Packed Item", "qty")) + 1
		batch = get_batch_from_bundle(
			make_stock_entry(item_code=item, target="_Test Warehouse - _TC", qty=batch_qty, basic_rate=100)
			.items[0]
			.serial_and_batch_bundle
		)

		dn = create_delivery_note(item_code=bundle, qty=1, do_not_submit=True)
		dn.items[0].update({"uom": "Box", "conversion_factor": conversion_factor})
		dn.save()
		dn.packed_items[0].update({"batch_no": batch, "use_serial_batch_fields": 1})
		dn.append("items", get_serial_batch_item_row(item, 1))
		dn.save()

		self.assertNotEqual(dn.items[1].batch_no, batch)

	@ERPNextTestSuite.change_settings(
		"Stock Settings",
		{"use_serial_batch_fields": 1, "auto_create_serial_and_batch_bundle_for_outward": 1},
	)
	@ERPNextTestSuite.change_settings("Selling Settings", {"allow_multiple_items": 1})
	def test_auto_set_batch_skips_batch_qty_taken_by_a_packed_item(self):
		item, bundle, first_batch, second_batch = make_bundle_of_a_batch_item("TRPI-.#####")

		dn = create_delivery_note(item_code=bundle, qty=10, do_not_submit=True)
		dn.packed_items[0].update({"batch_no": first_batch, "use_serial_batch_fields": 1})
		dn.append("items", get_serial_batch_item_row(item, 5))
		dn.save()

		self.assertEqual(dn.items[1].batch_no, second_batch)

	@ERPNextTestSuite.change_settings(
		"Stock Settings",
		{
			"use_serial_batch_fields": 1,
			"auto_create_serial_and_batch_bundle_for_outward": 1,
			"allow_to_edit_stock_uom_qty_for_sales": 1,
		},
	)
	@ERPNextTestSuite.change_settings("Selling Settings", {"allow_multiple_items": 1})
	def test_auto_set_batch_counts_a_row_at_its_rounded_stock_qty(self):
		self.assert_auto_set_batch_counts_a_row_at_its_rounded_stock_qty()

	@ERPNextTestSuite.change_settings(
		"Stock Settings",
		{
			"use_serial_batch_fields": 1,
			"auto_create_serial_and_batch_bundle_for_outward": 1,
			"allow_to_edit_stock_uom_qty_for_sales": 0,
		},
	)
	@ERPNextTestSuite.change_settings("Selling Settings", {"allow_multiple_items": 1})
	def test_auto_set_batch_counts_a_row_at_its_rounded_bundle_qty(self):
		# the stored stock qty stays 0.335 when it is not editable
		self.assert_auto_set_batch_counts_a_row_at_its_rounded_stock_qty()

	def assert_auto_set_batch_counts_a_row_at_its_rounded_stock_qty(self):
		item = make_item(
			properties={
				"is_stock_item": 1,
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "TRRS-.#####",
				"stock_uom": "Kg",
			},
			uoms=[{"uom": "Box", "conversion_factor": 0.335}],
		)
		first = make_stock_entry(
			item_code=item.name, target="_Test Warehouse - _TC", qty=0.99, basic_rate=100
		)
		second = make_stock_entry(item_code=item.name, target="_Test Warehouse - _TC", qty=5, basic_rate=100)
		first_batch = get_batch_from_bundle(first.items[0].serial_and_batch_bundle)
		second_batch = get_batch_from_bundle(second.items[0].serial_and_batch_bundle)

		dn = create_delivery_note(item_code=item.name, qty=1, do_not_save=True)
		dn.items[0].update(
			{"uom": "Box", "conversion_factor": 0.335, "batch_no": first_batch, "use_serial_batch_fields": 1}
		)
		dn.insert()

		# the first row takes 0.34 (not 0.335) of the first batch, so 0.65 is left
		dn.append(
			"items",
			{
				**dn.items[0].as_dict(),
				"name": None,
				"idx": None,
				"qty": 0.66,
				"uom": "Kg",
				"conversion_factor": 1,
				"batch_no": None,
			},
		)
		dn.save()
		dn.submit()

		self.assertEqual(
			get_batches_from_bundle(dn.items[1].serial_and_batch_bundle),
			{first_batch: -0.65, second_batch: -0.01},
		)

	@ERPNextTestSuite.change_settings(
		"Stock Settings",
		{"use_serial_batch_fields": 1, "auto_create_serial_and_batch_bundle_for_outward": 1},
	)
	@ERPNextTestSuite.change_settings("Selling Settings", {"allow_multiple_items": 1})
	def test_auto_set_batch_counts_the_current_qty_of_a_row_with_stale_stock_qty(self):
		item = make_item(
			properties={
				"is_stock_item": 1,
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "TRSQ-.#####",
			}
		).name
		first = make_stock_entry(item_code=item, target="_Test Warehouse - _TC", qty=10, basic_rate=100)
		second = make_stock_entry(item_code=item, target="_Test Warehouse - _TC", qty=10, basic_rate=100)
		first_batch = get_batch_from_bundle(first.items[0].serial_and_batch_bundle)
		second_batch = get_batch_from_bundle(second.items[0].serial_and_batch_bundle)

		dn = create_delivery_note(item_code=item, qty=4, do_not_save=True)
		dn.items[0].update({"batch_no": first_batch, "use_serial_batch_fields": 1})
		dn.insert()

		# e.g. through the API: stock_qty stays 4 until validate
		dn.items[0].qty = 8
		dn.append("items", {**dn.items[0].as_dict(), "name": None, "idx": None, "qty": 5, "batch_no": None})
		dn.save()
		dn.submit()

		self.assertEqual(
			get_batches_from_bundle(dn.items[1].serial_and_batch_bundle), {first_batch: -2, second_batch: -3}
		)

	@ERPNextTestSuite.change_settings(
		"Stock Settings",
		{"use_serial_batch_fields": 1, "auto_create_serial_and_batch_bundle_for_outward": 1},
	)
	@ERPNextTestSuite.change_settings("Selling Settings", {"allow_multiple_items": 1})
	def test_auto_set_batch_skips_rows_of_other_warehouses(self):
		item = make_item(
			properties={
				"is_stock_item": 1,
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "TROW-.#####",
			}
		).name
		first = make_stock_entry(item_code=item, target="_Test Warehouse - _TC", qty=10, basic_rate=100)
		make_stock_entry(item_code=item, target="_Test Warehouse - _TC", qty=10, basic_rate=100)
		first_batch = get_batch_from_bundle(first.items[0].serial_and_batch_bundle)
		make_stock_entry(
			item_code=item,
			source="_Test Warehouse - _TC",
			target="_Test Warehouse 1 - _TC",
			qty=5,
			batch_no=first_batch,
			use_serial_batch_fields=1,
		)

		dn = create_delivery_note(
			item_code=item, qty=5, warehouse="_Test Warehouse 1 - _TC", do_not_save=True
		)
		dn.items[0].update({"batch_no": first_batch, "use_serial_batch_fields": 1})
		dn.append(
			"items",
			{
				"item_code": item,
				"qty": 5,
				"rate": 100,
				"warehouse": "_Test Warehouse - _TC",
				"use_serial_batch_fields": 1,
			},
		)
		dn.save()

		self.assertEqual(dn.items[1].batch_no, first_batch)

	@ERPNextTestSuite.change_settings(
		"Stock Settings",
		{"use_serial_batch_fields": 1, "auto_create_serial_and_batch_bundle_for_outward": 1},
	)
	@ERPNextTestSuite.change_settings("Selling Settings", {"allow_multiple_items": 1})
	def test_auto_set_batch_counts_a_later_row_without_a_warehouse(self):
		item = make_item(properties={"is_stock_item": 1, "has_batch_no": 1, "create_new_batch": 1}).name
		first = make_stock_entry(item_code=item, target="_Test Warehouse - _TC", qty=10, basic_rate=100)
		second = make_stock_entry(item_code=item, target="_Test Warehouse - _TC", qty=10, basic_rate=100)
		first_batch = get_batch_from_bundle(first.items[0].serial_and_batch_bundle)

		dn = create_delivery_note(item_code=item, qty=5, do_not_save=True)
		dn.set_warehouse = "_Test Warehouse - _TC"
		dn.items[0].use_serial_batch_fields = 1
		dn.append(
			"items",
			{
				"item_code": item,
				"qty": 10,
				"rate": 100,
				"batch_no": first_batch,
				"use_serial_batch_fields": 1,
			},
		)
		dn.save()

		self.assertEqual(dn.items[0].batch_no, get_batch_from_bundle(second.items[0].serial_and_batch_bundle))

	@ERPNextTestSuite.change_settings(
		"Stock Settings",
		{"use_serial_batch_fields": 0, "auto_create_serial_and_batch_bundle_for_outward": 1},
	)
	@ERPNextTestSuite.change_settings("Selling Settings", {"allow_multiple_items": 1})
	def test_bundle_row_added_later_skips_batch_qty_of_saved_packed_rows(self):
		component = make_item(
			properties={
				"is_stock_item": 1,
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "TRBL-.#####",
			}
		).name
		bundle = make_item(properties={"is_stock_item": 0}).name
		make_product_bundle(bundle, [component])
		make_stock_entry(item_code=component, target="_Test Warehouse - _TC", qty=2, basic_rate=100)
		make_stock_entry(item_code=component, target="_Test Warehouse - _TC", qty=10, basic_rate=100)

		dn = create_delivery_note(item_code=bundle, qty=2, do_not_submit=True)
		dn.save()
		self.assertFalse(dn.packed_items[0].serial_and_batch_bundle)

		dn.append(
			"items",
			{
				"item_code": bundle,
				"qty": 1,
				"rate": 100,
				"warehouse": "_Test Warehouse - _TC",
				"cost_center": dn.items[0].cost_center,
				"expense_account": dn.items[0].expense_account,
			},
		)
		dn.submit()

		self.assertEqual(dn.docstatus, 1)

	@ERPNextTestSuite.change_settings(
		"Stock Settings",
		{"use_serial_batch_fields": 0, "auto_create_serial_and_batch_bundle_for_outward": 1},
	)
	@ERPNextTestSuite.change_settings("Selling Settings", {"allow_multiple_items": 1})
	def test_packed_row_skips_batch_qty_of_a_packed_row_bundle_set_on_the_draft(self):
		component = make_item(
			properties={
				"is_stock_item": 1,
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "TRBD-.#####",
			}
		).name
		bundle = make_item(properties={"is_stock_item": 0}).name
		make_product_bundle(bundle, [component])
		se = make_stock_entry(item_code=component, target="_Test Warehouse - _TC", qty=2, basic_rate=100)
		make_stock_entry(item_code=component, target="_Test Warehouse - _TC", qty=10, basic_rate=100)
		first_batch = get_batch_from_bundle(se.items[0].serial_and_batch_bundle)

		dn = create_delivery_note(item_code=bundle, qty=2, do_not_submit=True)
		dn.packed_items[0].serial_and_batch_bundle = make_serial_batch_bundle(
			{
				"item_code": component,
				"warehouse": "_Test Warehouse - _TC",
				"qty": -2,
				"batches": frappe._dict({first_batch: 2}),
				"voucher_type": "Delivery Note",
				"type_of_transaction": "Outward",
				"do_not_submit": True,
			}
		).name
		dn.append(
			"items",
			{
				"item_code": bundle,
				"qty": 1,
				"rate": 100,
				"warehouse": "_Test Warehouse - _TC",
				"cost_center": dn.items[0].cost_center,
				"expense_account": dn.items[0].expense_account,
			},
		)
		dn.submit()

		self.assertNotEqual(get_batch_from_bundle(dn.packed_items[1].serial_and_batch_bundle), first_batch)

	@ERPNextTestSuite.change_settings(
		"Stock Settings",
		{"use_serial_batch_fields": 0, "auto_create_serial_and_batch_bundle_for_outward": 1},
	)
	def test_packed_row_bundle_follows_bundle_qty_changed_on_a_saved_draft(self):
		component = make_item(
			properties={
				"is_stock_item": 1,
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "TRBQ-.#####",
			}
		).name
		bundle = make_item(properties={"is_stock_item": 0}).name
		make_product_bundle(bundle, [component])
		make_stock_entry(item_code=component, target="_Test Warehouse - _TC", qty=10, basic_rate=100)

		dn = create_delivery_note(item_code=bundle, qty=1, do_not_submit=True)
		dn.save()
		dn.items[0].qty = 2
		dn.save()
		dn.submit()

		self.assertEqual(
			frappe.db.get_value(
				"Serial and Batch Bundle", dn.packed_items[0].serial_and_batch_bundle, "total_qty"
			),
			-2,
		)

	def make_bundle_of_serial_batch_component(self):
		component = make_item(
			properties={
				"is_stock_item": 1,
				"has_serial_no": 1,
				"serial_no_series": "TPSE-.#####",
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "TPBE-.#####",
			}
		).name
		bundle = make_item(properties={"is_stock_item": 0}).name
		make_product_bundle(bundle, [component])
		se = make_stock_entry(item_code=component, target="_Test Warehouse - _TC", qty=2, basic_rate=100)
		batch_no = get_batch_from_bundle(se.items[0].serial_and_batch_bundle)
		return bundle, batch_no

	@ERPNextTestSuite.change_settings(
		"Stock Settings",
		{"use_serial_batch_fields": 0, "auto_create_serial_and_batch_bundle_for_outward": 1},
	)
	def test_packed_row_bundle_made_at_submit_leaves_out_an_expired_batch(self):
		bundle, batch_no = self.make_bundle_of_serial_batch_component()
		frappe.db.set_value("Batch", batch_no, "expiry_date", add_days(today(), -1))

		dn = create_delivery_note(item_code=bundle, qty=1, do_not_submit=True)
		self.assertRaisesRegex(frappe.ValidationError, "Serial No / Batch No are mandatory", dn.submit)

	@ERPNextTestSuite.change_settings(
		"Stock Settings",
		{"use_serial_batch_fields": 0, "auto_create_serial_and_batch_bundle_for_outward": 1},
	)
	def test_packed_row_bundle_made_at_submit_rejects_a_disabled_batch(self):
		bundle, batch_no = self.make_bundle_of_serial_batch_component()
		frappe.db.set_value("Batch", batch_no, "disabled", 1)

		dn = create_delivery_note(item_code=bundle, qty=1, do_not_submit=True)
		self.assertRaisesRegex(frappe.ValidationError, "is disabled", dn.submit)

	@ERPNextTestSuite.change_settings("Stock Settings", {"use_serial_batch_fields": 1})
	def test_packed_row_on_batch_fields_rejects_an_expired_batch(self):
		from erpnext.exceptions import BatchExpiredError

		component = make_item(
			properties={
				"is_stock_item": 1,
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "TPFE-.#####",
			}
		).name
		bundle = make_item(properties={"is_stock_item": 0}).name
		make_product_bundle(bundle, [component])
		se = make_stock_entry(item_code=component, target="_Test Warehouse - _TC", qty=10, basic_rate=100)
		batch_no = get_batch_from_bundle(se.items[0].serial_and_batch_bundle)
		frappe.db.set_value("Batch", batch_no, "expiry_date", add_days(today(), -1))

		dn = create_delivery_note(item_code=bundle, qty=1, do_not_submit=True)
		dn.packed_items[0].batch_no = batch_no
		self.assertRaises(BatchExpiredError, dn.save)

	@ERPNextTestSuite.change_settings(
		"Stock Settings",
		{"use_serial_batch_fields": 0, "auto_create_serial_and_batch_bundle_for_outward": 1},
	)
	def test_packed_row_skips_batch_qty_an_item_row_takes_by_batch_no(self):
		component = make_item(
			properties={
				"is_stock_item": 1,
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "TRBF-.#####",
			}
		).name
		bundle = make_item(properties={"is_stock_item": 0}).name
		make_product_bundle(bundle, [component])
		se = make_stock_entry(item_code=component, target="_Test Warehouse - _TC", qty=2, basic_rate=100)
		make_stock_entry(item_code=component, target="_Test Warehouse - _TC", qty=10, basic_rate=100)

		dn = create_delivery_note(
			item_code=component,
			qty=2,
			batch_no=get_batch_from_bundle(se.items[0].serial_and_batch_bundle),
			use_serial_batch_fields=1,
			do_not_save=True,
		)
		dn.append(
			"items",
			{
				"item_code": bundle,
				"qty": 1,
				"rate": 100,
				"warehouse": "_Test Warehouse - _TC",
				"cost_center": dn.items[0].cost_center,
				"expense_account": dn.items[0].expense_account,
			},
		)
		dn.insert()
		dn.submit()

		self.assertEqual(dn.docstatus, 1)

	@ERPNextTestSuite.change_settings(
		"Stock Settings",
		{"use_serial_batch_fields": 0, "auto_create_serial_and_batch_bundle_for_outward": 1},
	)
	def test_packed_row_of_removed_bundle_row_does_not_hold_batch_qty(self):
		component = make_item(
			properties={
				"is_stock_item": 1,
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "TRBR-.#####",
			}
		).name
		removed_bundle = make_item(properties={"is_stock_item": 0}).name
		kept_bundle = make_item(properties={"is_stock_item": 0}).name
		make_product_bundle(removed_bundle, [component])
		make_product_bundle(kept_bundle, [component])
		make_stock_entry(item_code=component, target="_Test Warehouse - _TC", qty=3, basic_rate=100)

		dn = create_delivery_note(item_code=removed_bundle, qty=2, do_not_submit=True)
		dn.save()
		dn.append(
			"items",
			{
				"item_code": kept_bundle,
				"qty": 2,
				"rate": 100,
				"warehouse": "_Test Warehouse - _TC",
				"cost_center": dn.items[0].cost_center,
				"expense_account": dn.items[0].expense_account,
			},
		)
		dn.save()
		dn.remove(dn.items[0])
		dn.submit()

		self.assertEqual(dn.docstatus, 1)

	@ERPNextTestSuite.change_settings(
		"Stock Settings",
		{"use_serial_batch_fields": 0, "auto_create_serial_and_batch_bundle_for_outward": 1},
	)
	def test_item_row_skips_serial_nos_of_packed_row_of_same_item(self):
		component = make_item(
			properties={"is_stock_item": 1, "has_serial_no": 1, "serial_no_series": "TRIP-.#####"}
		).name
		dn = self.make_dn_with_item_and_bundle_of(component, receipts=[10])

		item_serial_nos = get_serial_nos_from_bundle(dn.items[0].serial_and_batch_bundle)
		packed_serial_nos = get_serial_nos_from_bundle(dn.packed_items[0].serial_and_batch_bundle)
		self.assertFalse(set(item_serial_nos) & set(packed_serial_nos))

	@ERPNextTestSuite.change_settings(
		"Stock Settings",
		{"use_serial_batch_fields": 0, "auto_create_serial_and_batch_bundle_for_outward": 1},
	)
	def test_item_row_skips_batch_qty_of_packed_row_of_same_item(self):
		component = make_item(
			properties={
				"is_stock_item": 1,
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "TRIPB-.#####",
			}
		).name
		dn = self.make_dn_with_item_and_bundle_of(component, receipts=[1, 10])

		self.assertEqual(dn.docstatus, 1)

	def make_dn_with_item_and_bundle_of(self, component, receipts):
		bundle = make_item(properties={"is_stock_item": 0}).name
		product_bundle = frappe.get_doc({"doctype": "Product Bundle", "new_item_code": bundle})
		product_bundle.append("items", {"item_code": component, "qty": 1})
		product_bundle.insert().submit()
		for qty in receipts:
			make_stock_entry(item_code=component, target="_Test Warehouse - _TC", qty=qty, basic_rate=100)

		dn = create_delivery_note(item_code=component, qty=1, do_not_submit=True)
		dn.append(
			"items",
			{
				"item_code": bundle,
				"qty": 1,
				"rate": 100,
				"warehouse": "_Test Warehouse - _TC",
				"cost_center": dn.items[0].cost_center,
				"expense_account": dn.items[0].expense_account,
			},
		)
		dn.submit()
		dn.reload()
		return dn

	@ERPNextTestSuite.change_settings(
		"Stock Settings",
		{"use_serial_batch_fields": 0, "auto_create_serial_and_batch_bundle_for_outward": 1},
	)
	def test_item_row_picks_serial_no_of_removed_packed_row(self):
		component = make_item(
			properties={"is_stock_item": 1, "has_serial_no": 1, "serial_no_series": "TRIPR-.#####"}
		).name
		bundle = make_item(properties={"is_stock_item": 0}).name
		make_product_bundle(bundle, [component])
		make_stock_entry(item_code=component, target="_Test Warehouse - _TC", qty=1, basic_rate=100)

		dn = create_delivery_note(item_code=bundle, qty=1, do_not_submit=True)
		dn.save()
		dn.items[0].item_code = component
		dn.submit()

		self.assertEqual(dn.docstatus, 1)

	@ERPNextTestSuite.change_settings(
		"Stock Settings",
		{"use_serial_batch_fields": 0, "auto_create_serial_and_batch_bundle_for_outward": 1},
	)
	def test_packed_row_of_removed_bundle_row_does_not_hold_serial_nos(self):
		component = make_item(
			properties={"is_stock_item": 1, "has_serial_no": 1, "serial_no_series": "TRSR-.#####"}
		).name
		removed_bundle = make_item(properties={"is_stock_item": 0}).name
		kept_bundle = make_item(properties={"is_stock_item": 0}).name
		make_product_bundle(removed_bundle, [component])
		make_product_bundle(kept_bundle, [component])
		make_stock_entry(item_code=component, target="_Test Warehouse - _TC", qty=3, basic_rate=100)

		dn = create_delivery_note(item_code=removed_bundle, qty=2, do_not_submit=True)
		dn.save()
		dn.append(
			"items",
			{
				"item_code": kept_bundle,
				"qty": 2,
				"rate": 100,
				"warehouse": "_Test Warehouse - _TC",
				"cost_center": dn.items[0].cost_center,
				"expense_account": dn.items[0].expense_account,
			},
		)
		dn.save()
		dn.remove(dn.items[0])
		dn.save()
		dn.submit()

		self.assertEqual(len(get_serial_nos_from_bundle(dn.packed_items[0].serial_and_batch_bundle)), 2)

	@ERPNextTestSuite.change_settings(
		"Stock Settings", {"auto_create_serial_and_batch_bundle_for_outward": 1}
	)
	def test_packed_item_incoming_rate_is_of_the_batch_picked_on_submit(self):
		bundle = make_bundle_received_at_two_rates(
			{"has_batch_no": 1, "create_new_batch": 1, "batch_number_series": "DNPBR-.#####"}
		)

		for use_serial_batch_fields in (0, 1):
			with self.subTest(use_serial_batch_fields=use_serial_batch_fields):
				frappe.db.set_single_value(
					"Stock Settings", "use_serial_batch_fields", use_serial_batch_fields
				)
				dn = create_delivery_note(item_code=bundle, qty=1)

				# rate of the first batch, not the average of both
				self.assertEqual(
					frappe.db.get_value("Packed Item", dn.packed_items[0].name, "incoming_rate"), 10
				)

	@ERPNextTestSuite.change_settings(
		"Stock Settings", {"auto_create_serial_and_batch_bundle_for_outward": 1}
	)
	def test_packed_item_incoming_rate_of_serial_nos_valued_as_a_pool(self):
		bundle = make_bundle_received_at_two_rates(
			{
				"has_serial_no": 1,
				"serial_no_series": "DNPSP-.#####",
				"use_serial_no_wise_valuation": 0,
				"valuation_method": "Moving Average",
			}
		)

		dn = create_delivery_note(item_code=bundle, qty=1)

		# the moving average, not the zero of a bundle without serial no rates
		self.assertEqual(frappe.db.get_value("Packed Item", dn.packed_items[0].name, "incoming_rate"), 25)

	def test_draft_saved_before_stock_arrives_takes_the_posted_cost_on_submit(self):
		item = make_item(properties={"is_stock_item": 1, "valuation_rate": 300}).name
		posting_date = add_days(nowdate(), -1)

		dn = create_delivery_note(
			item_code=item, qty=5, posting_date=posting_date, posting_time="10:00:00", do_not_submit=True
		)
		self.assertEqual(dn.items[0].incoming_rate, 300)

		make_stock_entry(
			item_code=item,
			target="_Test Warehouse - _TC",
			qty=5,
			basic_rate=200,
			posting_date=posting_date,
			posting_time="11:00:00",
		)

		dn.reload()
		dn.posting_time = "12:00:00"
		dn.submit()

		self.assertEqual(frappe.db.get_value("Delivery Note Item", dn.items[0].name, "incoming_rate"), 200)

	def test_delivery_note_bundle_with_batched_item(self):
		frappe.db.set_single_value("Stock Settings", "use_serial_batch_fields", 0)

		batched_bundle = make_item("_Test Batched bundle", {"is_stock_item": 0})
		batched_item = make_item(
			"_Test Batched Item",
			{
				"is_stock_item": 1,
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "TESTBATCHIUU.#####",
			},
		)
		make_product_bundle(parent=batched_bundle.name, items=[batched_item.name])
		make_stock_entry(item_code=batched_item.name, target="_Test Warehouse - _TC", qty=10, basic_rate=42)

		dn = create_delivery_note(item_code=batched_bundle.name, qty=1)
		dn.load_from_db()

		batch_no = get_batch_from_bundle(dn.packed_items[0].serial_and_batch_bundle)
		packed_name = dn.packed_items[0].name
		self.assertTrue(batch_no)

		dn.cancel()

		# Cancel the reposting entry
		reposting_entries = frappe.get_all("Repost Item Valuation", filters={"docstatus": 1})
		for entry in reposting_entries:
			doc = frappe.get_doc("Repost Item Valuation", entry.name)
			doc.cancel()
			doc.delete()

		frappe.db.set_single_value("Accounts Settings", "delete_linked_ledger_entries", 1)

		dn.reload()
		dn.delete()

		bundle = frappe.db.get_value("Serial and Batch Bundle", {"voucher_detail_no": packed_name}, "name")
		self.assertFalse(bundle)

		frappe.db.set_single_value("Stock Settings", "use_serial_batch_fields", 1)
		frappe.db.set_single_value("Accounts Settings", "delete_linked_ledger_entries", 0)

	@ERPNextTestSuite.change_settings("Accounts Settings", {"automatically_fetch_payment_terms": 1})
	def test_payment_terms_are_fetched_when_creating_sales_invoice(self):
		from erpnext.accounts.doctype.payment_entry.test_payment_entry import (
			create_payment_terms_template,
		)
		from erpnext.accounts.doctype.sales_invoice.test_sales_invoice import create_sales_invoice

		so = make_sales_order(uom="_Test UOM", do_not_save=1)
		create_payment_terms_template()
		so.payment_terms_template = "Test Receivable Template"
		so.submit()

		dn = create_dn_against_so(so.name, delivered_qty=10)

		si = create_sales_invoice(qty=10, uom="_Test UOM", do_not_save=1)
		si.items[0].delivery_note = dn.name
		si.items[0].dn_detail = dn.items[0].name
		si.items[0].sales_order = so.name
		si.items[0].so_detail = so.items[0].name

		si.insert()
		si.submit()

		self.assertEqual(so.payment_terms_template, si.payment_terms_template)
		compare_payment_schedules(self, so, si)

	def test_return_allowed_when_sales_order_required(self):
		from erpnext.stock.doctype.delivery_note.mapper import make_sales_return

		make_stock_entry(target="_Test Warehouse - _TC", qty=5, basic_rate=100)
		dn = create_delivery_note(qty=2)

		with self.change_settings("Selling Settings", {"so_required": "Yes"}):
			dn_return = make_sales_return(dn.name)
			dn_return.submit()

		self.assertEqual(dn_return.docstatus, 1)

	def test_returned_qty_in_return_dn(self):
		# SO ---> SI ---> DN
		#                 |
		#                 |---> DN(Partial Sales Return) ---> SI(Credit Note)
		#                 |
		#                 |---> DN(Partial Sales Return) ---> SI(Credit Note)

		from erpnext.accounts.doctype.sales_invoice.mapper import make_delivery_note
		from erpnext.selling.doctype.sales_order.mapper import make_sales_invoice

		so = make_sales_order(qty=10)
		si = make_sales_invoice(so.name)
		si.insert()
		si.submit()
		dn = make_delivery_note(si.name)
		dn.insert()
		dn.submit()
		self.assertEqual(dn.items[0].returned_qty, 0)
		self.assertEqual(dn.per_billed, 100)

		from erpnext.stock.doctype.delivery_note.mapper import make_sales_invoice

		dn1 = create_delivery_note(is_return=1, return_against=dn.name, qty=-3)
		si1 = make_sales_invoice(dn1.name)
		si1.update_billed_amount_in_delivery_note = True
		si1.insert()
		si1.submit()
		dn1.reload()
		self.assertEqual(dn1.items[0].returned_qty, 0)
		self.assertEqual(dn1.per_billed, 100)

		dn2 = create_delivery_note(is_return=1, return_against=dn.name, qty=-4)
		si2 = make_sales_invoice(dn2.name)
		si2.update_billed_amount_in_delivery_note = True
		si2.insert()
		si2.submit()
		dn2.reload()
		self.assertEqual(dn2.items[0].returned_qty, 0)
		self.assertEqual(dn2.per_billed, 100)

	def test_internal_transfer_with_valuation_only(self):
		from erpnext.selling.doctype.customer.test_customer import create_internal_customer

		item = make_item().name
		warehouse = "_Test Warehouse - _TC"
		target = "Stores - _TC"
		company = "_Test Company"
		customer = create_internal_customer(represents_company=company)
		rate = 42

		# Create item price and pricing rule
		frappe.get_doc(
			{
				"item_code": item,
				"price_list": "Standard Selling",
				"price_list_rate": 1000,
				"doctype": "Item Price",
			}
		).insert()

		frappe.get_doc(
			{
				"doctype": "Pricing Rule",
				"title": frappe.generate_hash(),
				"apply_on": "Item Code",
				"price_or_product_discount": "Price",
				"selling": 1,
				"company": company,
				"margin_type": "Percentage",
				"margin_rate_or_amount": 10,
				"apply_discount_on": "Grand Total",
				"items": [
					{
						"item_code": item,
					}
				],
			}
		).insert()

		make_stock_entry(target=warehouse, qty=5, basic_rate=rate, item_code=item)
		dn = create_delivery_note(
			item_code=item,
			company=company,
			customer=customer,
			qty=5,
			rate=500,
			warehouse=warehouse,
			target_warehouse=target,
			ignore_pricing_rule=0,
			do_not_save=True,
			do_not_submit=True,
		)

		dn.append(
			"taxes",
			{
				"charge_type": "On Net Total",
				"account_head": "_Test Account Service Tax - _TC",
				"description": "Tax 1",
				"rate": 14,
				"cost_center": "_Test Cost Center - _TC",
				"included_in_print_rate": 1,
			},
		)

		self.assertEqual(dn.items[0].rate, 500)  # haven't saved yet
		dn.save()
		self.assertEqual(dn.ignore_pricing_rule, 1)
		self.assertEqual(dn.taxes[0].included_in_print_rate, 0)

		# rate should reset to incoming rate
		self.assertEqual(dn.items[0].rate, rate)

		# rate should reset again if discounts are fiddled with
		dn.items[0].margin_type = "Amount"
		dn.items[0].margin_rate_or_amount = 50
		dn.save()

		self.assertEqual(dn.items[0].rate, rate)
		self.assertEqual(dn.items[0].net_rate, rate)

	def test_internal_transfer_carries_the_batch_into_transit(self):
		"""Material sent to an in-transit warehouse keeps the batch it left the source warehouse with."""
		from erpnext.selling.doctype.customer.test_customer import create_internal_customer

		company = "_Test Company"
		warehouse = "_Test Warehouse - _TC"
		transit_warehouse = "Stores - _TC"
		item = make_item(
			properties={
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "_T-TRANSIT-BATCH-.####",
			}
		).name
		customer = create_internal_customer(represents_company=company)

		make_stock_entry(target=warehouse, qty=5, basic_rate=100, item_code=item)

		dn = create_delivery_note(
			item_code=item,
			company=company,
			customer=customer,
			qty=5,
			rate=100,
			warehouse=warehouse,
			target_warehouse=transit_warehouse,
		)

		packages = {
			d.warehouse: d.name
			for d in frappe.get_all(
				"Serial and Batch Bundle", filters={"voucher_no": dn.name}, fields=["name", "warehouse"]
			)
		}
		sent_batch = frappe.db.get_value(
			"Serial and Batch Entry", {"parent": packages[warehouse]}, "batch_no"
		)
		received_batch = frappe.db.get_value(
			"Serial and Batch Entry", {"parent": packages[transit_warehouse]}, "batch_no"
		)

		self.assertEqual(received_batch, sent_batch)
		self.assertEqual(frappe.db.count("Batch", {"item": item}), 1)

	def test_internal_transfer_of_a_bundle_with_a_repeated_component(self):
		"""A component listed twice on a bundle keeps its batch on both packed rows."""
		from erpnext.selling.doctype.customer.test_customer import create_internal_customer

		company = "_Test Company"
		warehouse = "_Test Warehouse - _TC"
		transit_warehouse = "Stores - _TC"
		component = make_item(
			properties={
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "_T-REPEATED-BATCH-.####",
			}
		).name
		bundle_item = make_item(properties={"is_stock_item": 0}).name

		product_bundle = frappe.get_doc({"doctype": "Product Bundle", "new_item_code": bundle_item})
		product_bundle.append("items", {"item_code": component, "qty": 1})
		product_bundle.append("items", {"item_code": component, "qty": 2})
		product_bundle.insert()
		product_bundle.submit()

		make_stock_entry(target=warehouse, qty=20, basic_rate=100, item_code=component)
		customer = create_internal_customer(represents_company=company)

		dn = create_delivery_note(
			item_code=bundle_item,
			company=company,
			customer=customer,
			qty=5,
			rate=100,
			warehouse=warehouse,
			target_warehouse=transit_warehouse,
		)

		received = frappe.get_all(
			"Serial and Batch Bundle",
			filters={"voucher_no": dn.name, "warehouse": transit_warehouse},
			pluck="total_qty",
		)
		self.assertEqual(sorted(received), [5, 10])
		self.assertEqual(frappe.db.count("Batch", {"item": component}), 1)

	def test_internal_transfer_of_a_bundle_moves_component_value_into_transit(self):
		from erpnext.selling.doctype.customer.test_customer import create_internal_customer

		company = "_Test Company"
		warehouse = "_Test Warehouse - _TC"
		transit_warehouse = "Stores - _TC"
		component = make_item(properties={"valuation_method": "FIFO"}).name
		bundle_item = make_item(
			properties={"is_stock_item": 0, "uoms": [{"uom": "Box", "conversion_factor": 12}]}
		).name
		make_product_bundle(bundle_item, [component], qty=1)
		customer = create_internal_customer(represents_company=company)

		make_stock_entry(target=warehouse, qty=12, basic_rate=10, item_code=component)
		make_stock_entry(target=warehouse, qty=88, basic_rate=20, item_code=component)

		dn = create_delivery_note(
			item_code=bundle_item,
			company=company,
			customer=customer,
			qty=1,
			rate=100,
			warehouse=warehouse,
			target_warehouse=transit_warehouse,
			do_not_submit=True,
		)
		dn.items[0].uom = "Box"
		dn.items[0].conversion_factor = 12
		dn.save()
		dn.submit()

		stock_value_difference = {
			d.warehouse: d.stock_value_difference
			for d in frappe.get_all(
				"Stock Ledger Entry",
				filters={"voucher_no": dn.name, "is_cancelled": 0},
				fields=["warehouse", "stock_value_difference"],
			)
		}
		self.assertEqual(stock_value_difference[warehouse], -120)
		self.assertEqual(stock_value_difference[transit_warehouse], 120)

	def test_internal_transfer_return_carries_the_batch_back(self):
		"""Material coming back from an in-transit warehouse returns under the batch it left with."""
		from erpnext.selling.doctype.customer.test_customer import create_internal_customer

		company = "_Test Company"
		warehouse = "_Test Warehouse - _TC"
		transit_warehouse = "Stores - _TC"
		item = make_item(
			properties={
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "_T-RETURNED-BATCH-.####",
			}
		).name
		customer = create_internal_customer(represents_company=company)

		make_stock_entry(target=warehouse, qty=5, basic_rate=100, item_code=item)

		dn = create_delivery_note(
			item_code=item,
			company=company,
			customer=customer,
			qty=5,
			rate=100,
			warehouse=warehouse,
			target_warehouse=transit_warehouse,
		)

		returned = create_delivery_note(
			item_code=item,
			company=company,
			customer=customer,
			qty=-5,
			rate=100,
			warehouse=warehouse,
			target_warehouse=transit_warehouse,
			is_return=1,
			return_against=dn.name,
		)

		received_package = frappe.db.get_value(
			"Serial and Batch Bundle", {"voucher_no": returned.name, "warehouse": warehouse}
		)
		self.assertEqual(
			frappe.db.get_value("Serial and Batch Entry", {"parent": received_package}, "batch_no"),
			frappe.db.get_value(
				"Serial and Batch Entry",
				{
					"parent": frappe.db.get_value(
						"Serial and Batch Bundle", {"voucher_no": dn.name, "warehouse": warehouse}
					)
				},
				"batch_no",
			),
		)
		self.assertEqual(frappe.db.count("Batch", {"item": item}), 1)

	def test_internal_transfer_of_an_item_that_cannot_create_batches(self):
		"""An item whose batches are made by hand travels through an in-transit warehouse."""
		from erpnext.selling.doctype.customer.test_customer import create_internal_customer

		company = "_Test Company"
		warehouse = "_Test Warehouse - _TC"
		transit_warehouse = "Stores - _TC"
		item = make_item(properties={"has_batch_no": 1, "create_new_batch": 0}).name
		batch = frappe.get_doc({"doctype": "Batch", "batch_id": f"_T-MANUAL-{item}", "item": item}).insert()
		customer = create_internal_customer(represents_company=company)

		make_stock_entry(target=warehouse, qty=5, basic_rate=100, item_code=item, batch_no=batch.name)

		with self.change_settings("Stock Settings", auto_create_serial_and_batch_bundle_for_outward=1):
			dn = create_delivery_note(
				item_code=item,
				company=company,
				customer=customer,
				qty=5,
				rate=100,
				warehouse=warehouse,
				target_warehouse=transit_warehouse,
			)

		received_package = frappe.db.get_value(
			"Serial and Batch Bundle", {"voucher_no": dn.name, "warehouse": transit_warehouse}
		)
		self.assertEqual(
			frappe.db.get_value("Serial and Batch Entry", {"parent": received_package}, "batch_no"),
			batch.name,
		)

	def test_ledger_balance_matches_the_qty_posted_in_a_fractional_uom(self):
		frappe.get_doc({"doctype": "UOM", "uom_name": "_Test Third"}).insert(ignore_if_duplicate=True)
		item = make_item(
			properties={"stock_uom": "Kg"}, uoms=[{"uom": "_Test Third", "conversion_factor": 0.3333333}]
		).name
		make_stock_entry(item_code=item, target="_Test Warehouse - _TC", qty=1, basic_rate=10)

		for _ in range(3):
			dn = create_delivery_note(item_code=item, qty=1, rate=50, do_not_save=True)
			dn.items[0].update({"uom": "_Test Third", "conversion_factor": 0.3333333})
			dn.submit()

		entries = frappe.get_all(
			"Stock Ledger Entry",
			filters={"item_code": item, "is_cancelled": 0},
			fields=["actual_qty", "qty_after_transaction"],
			order_by="posting_datetime, creation",
		)
		precision = frappe.get_precision("Stock Ledger Entry", "qty_after_transaction")
		self.assertEqual(
			entries[-1].qty_after_transaction, flt(sum(row.actual_qty for row in entries), precision)
		)

	def test_cancel_reverses_a_qty_posted_below_ledger_precision(self):
		item = make_item(properties={"stock_uom": "Kg"}).name
		make_stock_entry(item_code=item, target="_Test Warehouse - _TC", qty=1, basic_rate=10)
		dn = create_delivery_note(item_code=item, qty=1, rate=50)

		sub_precision_qty = 0.4 / 10 ** frappe.get_precision("Stock Ledger Entry", "actual_qty")
		frappe.db.set_value("Delivery Note Item", dn.items[0].name, "stock_qty", sub_precision_qty)
		frappe.db.set_value("Stock Ledger Entry", {"voucher_no": dn.name}, "actual_qty", -sub_precision_qty)

		frappe.get_doc("Delivery Note", dn.name).cancel()

		self.assertFalse(frappe.db.exists("Stock Ledger Entry", {"voucher_no": dn.name, "is_cancelled": 0}))

	def test_internal_transfer_precision_gle(self):
		from erpnext.selling.doctype.customer.test_customer import create_internal_customer

		item = make_item(properties={"valuation_method": "Moving Average"}).name
		company = "_Test Company with perpetual inventory"
		warehouse = "Stores - TCP1"
		target = "Finished Goods - TCP1"
		customer = create_internal_customer(represents_company=company)
		create_cost_center(cost_center_name="_Test Cost Center", company=company)

		# average rate = 128.015
		rates = [101.45, 150.46, 138.25, 121.9]

		for rate in rates:
			make_stock_entry(item_code=item, target=warehouse, qty=1, rate=rate)

		dn = create_delivery_note(
			item_code=item,
			company=company,
			customer=customer,
			qty=4,
			warehouse=warehouse,
			target_warehouse=target,
			cost_center="_Test Cost Center - TCP1",
		)
		self.assertFalse(frappe.db.exists("GL Entry", {"voucher_no": dn.name, "voucher_type": dn.doctype}))

	def test_batch_expiry_for_delivery_note(self):
		from erpnext.controllers.sales_and_purchase_return import make_return_doc
		from erpnext.stock.doctype.purchase_receipt.test_purchase_receipt import make_purchase_receipt

		item = make_item(
			"_Test Batch Item For Return Check",
			{
				"is_purchase_item": 1,
				"is_stock_item": 1,
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "TBIRC.#####",
			},
		)

		pi = make_purchase_receipt(qty=1, item_code=item.name)

		pr_batch_no = get_batch_from_bundle(pi.items[0].serial_and_batch_bundle)
		dn = create_delivery_note(qty=1, item_code=item.name, batch_no=pr_batch_no)

		dn.load_from_db()
		batch_no = get_batch_from_bundle(dn.items[0].serial_and_batch_bundle)
		self.assertTrue(batch_no)

		frappe.db.set_value("Batch", batch_no, "expiry_date", add_days(today(), -1))

		return_dn = make_return_doc(dn.doctype, dn.name)
		return_dn.save().submit()

		self.assertEqual(return_dn.docstatus, 1)

	def test_reserve_qty_on_sales_return(self):
		frappe.db.set_single_value("Selling Settings", "dont_reserve_sales_order_qty_on_sales_return", 0)
		self.reserved_qty_check()

	def test_dont_reserve_qty_on_sales_return(self):
		frappe.db.set_single_value("Selling Settings", "dont_reserve_sales_order_qty_on_sales_return", 1)
		self.reserved_qty_check()

	def reserved_qty_check(self):
		from erpnext.controllers.sales_and_purchase_return import make_return_doc
		from erpnext.selling.doctype.sales_order.mapper import make_delivery_note
		from erpnext.stock.stock_balance import get_reserved_qty

		dont_reserve_qty = frappe.db.get_single_value(
			"Selling Settings", "dont_reserve_sales_order_qty_on_sales_return"
		)

		item = make_item().name
		warehouse = "_Test Warehouse - _TC"
		qty_to_reserve = 5

		so = make_sales_order(item_code=item, qty=qty_to_reserve)

		# Make qty avl for test.
		make_stock_entry(item_code=item, to_warehouse=warehouse, qty=10, basic_rate=100)

		# Test that item qty has been reserved on submit of sales order.
		self.assertEqual(get_reserved_qty(item, warehouse), qty_to_reserve)

		dn = make_delivery_note(so.name)
		dn.save().submit()

		# Test that item qty is no longer reserved since qty has been delivered.
		self.assertEqual(get_reserved_qty(item, warehouse), 0)

		dn_return = make_return_doc("Delivery Note", dn.name)
		dn_return.save().submit()

		returned = frappe.get_doc("Delivery Note", dn_return.name)
		returned.update_prevdoc_status()

		# Test that item qty is not reserved on sales return, if selling setting don't reserve qty is checked.
		self.assertEqual(get_reserved_qty(item, warehouse), 0 if dont_reserve_qty else qty_to_reserve)

	def test_non_internal_transfer_delivery_note(self):
		from erpnext.stock.doctype.warehouse.test_warehouse import create_warehouse

		dn = create_delivery_note(do_not_submit=True)
		warehouse = create_warehouse("Internal Transfer Warehouse", company=dn.company)
		dn.items[0].db_set("target_warehouse", warehouse)

		dn.reload()

		self.assertEqual(dn.items[0].target_warehouse, warehouse)

		dn.save()
		dn.reload()
		self.assertFalse(dn.items[0].target_warehouse)

	def test_serial_no_status(self):
		from erpnext.stock.doctype.purchase_receipt.test_purchase_receipt import make_purchase_receipt

		item = make_item(
			"Test Serial Item For Status",
			{"has_serial_no": 1, "is_stock_item": 1, "serial_no_series": "TESTSERIAL.#####"},
		)

		item_code = item.name
		pi = make_purchase_receipt(qty=1, item_code=item.name)
		pi.reload()
		serial_no = get_serial_nos_from_bundle(pi.items[0].serial_and_batch_bundle)

		self.assertEqual(frappe.db.get_value("Serial No", serial_no, "status"), "Active")

		dn = create_delivery_note(qty=1, item_code=item_code, serial_no=serial_no)
		dn.reload()
		self.assertEqual(frappe.db.get_value("Serial No", serial_no, "status"), "Delivered")

	def test_sales_return_valuation_for_moving_average(self):
		item_code = make_item(
			"_Test Item Sales Return with MA", {"is_stock_item": 1, "valuation_method": "Moving Average"}
		).name

		make_stock_entry(
			item_code=item_code,
			target="_Test Warehouse - _TC",
			qty=5,
			basic_rate=100.0,
			posting_date=add_days(nowdate(), -5),
		)
		dn = create_delivery_note(item_code=item_code, qty=5, rate=500, posting_date=add_days(nowdate(), -4))
		self.assertEqual(dn.items[0].incoming_rate, 100.0)

		make_stock_entry(
			item_code=item_code,
			target="_Test Warehouse - _TC",
			qty=5,
			basic_rate=200.0,
			posting_date=add_days(nowdate(), -3),
		)
		make_stock_entry(
			item_code=item_code,
			target="_Test Warehouse - _TC",
			qty=5,
			basic_rate=300.0,
			posting_date=add_days(nowdate(), -2),
		)

		dn1 = create_delivery_note(
			is_return=1,
			item_code=item_code,
			return_against=dn.name,
			qty=-5,
			rate=500,
			company=dn.company,
			expense_account="Cost of Goods Sold - _TC",
			cost_center="Main - _TC",
			do_not_submit=1,
			posting_date=add_days(nowdate(), -1),
		)

		# (300 * 5) + (200 * 5) = 2500
		# 2500 / 10 = 250

		self.assertAlmostEqual(dn1.items[0].incoming_rate, 250.0)

	def test_sales_return_valuation_for_moving_average_case2(self):
		# Make DN return
		# Make Bakcdated Purchase Receipt and check DN return valuation rate
		# The rate should be recalculate based on the backdated purchase receipt
		frappe.flags.print_debug_messages = False
		item_code = make_item(
			"_Test Item Sales Return with MA Case2",
			{"is_stock_item": 1, "valuation_method": "Moving Average", "stock_uom": "Nos"},
		).name

		make_stock_entry(
			item_code=item_code,
			target="_Test Warehouse - _TC",
			qty=5,
			basic_rate=100.0,
			posting_date=add_days(nowdate(), -5),
		)

		dn = create_delivery_note(
			item_code=item_code,
			warehouse="_Test Warehouse - _TC",
			qty=5,
			rate=500,
			posting_date=add_days(nowdate(), -4),
		)

		returned_dn = create_delivery_note(
			is_return=1,
			item_code=item_code,
			return_against=dn.name,
			qty=-5,
			rate=500,
			company=dn.company,
			warehouse="_Test Warehouse - _TC",
			expense_account="Cost of Goods Sold - _TC",
			cost_center="Main - _TC",
			posting_date=add_days(nowdate(), -1),
		)

		self.assertAlmostEqual(returned_dn.items[0].incoming_rate, 100.0)

		# Make backdated purchase receipt
		make_stock_entry(
			item_code=item_code,
			target="_Test Warehouse - _TC",
			qty=5,
			basic_rate=200.0,
			posting_date=add_days(nowdate(), -3),
		)

		returned_dn.reload()
		self.assertAlmostEqual(returned_dn.items[0].incoming_rate, 200.0)

	def test_batch_with_non_stock_uom(self):
		frappe.db.set_single_value("Stock Settings", "auto_create_serial_and_batch_bundle_for_outward", 1)

		item = make_item(
			properties={
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "TESTBATCH.#####",
				"stock_uom": "Nos",
			}
		)
		if not frappe.db.exists("UOM Conversion Detail", {"parent": item.name, "uom": "Kg"}):
			item.append("uoms", {"uom": "Kg", "conversion_factor": 5.0})
			item.save()

		item_code = item.name

		make_stock_entry(item_code=item_code, target="_Test Warehouse - _TC", qty=5, basic_rate=100.0)
		dn = create_delivery_note(
			item_code=item_code, qty=1, rate=500, warehouse="_Test Warehouse - _TC", do_not_save=True
		)
		dn.items[0].uom = "Kg"
		dn.items[0].conversion_factor = 5.0

		dn.save()
		dn.submit()

		self.assertEqual(dn.items[0].stock_qty, 5.0)
		voucher_detail_no = dn.items[0].name
		delivered_batch_qty = frappe.db.get_value(
			"Serial and Batch Bundle", {"voucher_detail_no": voucher_detail_no}, "total_qty"
		)
		self.assertEqual(abs(delivered_batch_qty), 5.0)

		frappe.db.set_single_value("Stock Settings", "auto_create_serial_and_batch_bundle_for_outward", 0)

	def test_internal_transfer_for_non_stock_item(self):
		from erpnext.selling.doctype.customer.test_customer import create_internal_customer
		from erpnext.selling.doctype.sales_order.mapper import make_delivery_note

		item = make_item(properties={"is_stock_item": 0}).name
		warehouse = "_Test Warehouse - _TC"
		target = "Stores - _TC"
		company = "_Test Company"
		customer = create_internal_customer(represents_company=company)
		rate = 100

		so = make_sales_order(item_code=item, qty=1, rate=rate, customer=customer, warehouse=warehouse)
		dn = make_delivery_note(so.name)
		dn.items[0].target_warehouse = target
		dn.save().submit()

		self.assertEqual(so.items[0].rate, rate)
		self.assertEqual(dn.items[0].rate, so.items[0].rate)

	def test_use_serial_batch_fields_for_packed_items(self):
		bundle_item = make_item("Test _Packed Product Bundle Item ", {"is_stock_item": 0})
		serial_item = make_item(
			"Test _Packed Serial Item ",
			{"is_stock_item": 1, "has_serial_no": 1, "serial_no_series": "SN-TESTSERIAL-.#####"},
		)
		batch_item = make_item(
			"Test _Packed Batch Item ",
			{
				"is_stock_item": 1,
				"has_batch_no": 1,
				"batch_number_series": "BATCH-TESTSERIAL-.#####",
				"create_new_batch": 1,
			},
		)
		make_product_bundle(parent=bundle_item.name, items=[serial_item.name, batch_item.name])

		item_details = {}
		for item in [serial_item, batch_item]:
			se = make_stock_entry(item_code=item.name, target="_Test Warehouse - _TC", qty=5, basic_rate=100)
			item_details[item.name] = se.items[0].serial_and_batch_bundle

		dn = create_delivery_note(item_code=bundle_item.name, qty=1, do_not_submit=True)
		serial_no = ""
		for row in dn.packed_items:
			row.use_serial_batch_fields = 1

			if row.item_code == serial_item.name:
				serial_and_batch_bundle = item_details[serial_item.name]
				row.serial_no = get_serial_numbers_from_bundle(serial_and_batch_bundle)[3]
				serial_no = row.serial_no
			else:
				serial_and_batch_bundle = item_details[batch_item.name]
				row.batch_no = get_batch_from_bundle(serial_and_batch_bundle)

		dn.submit()
		dn.load_from_db()

		for row in dn.packed_items:
			self.assertTrue(row.serial_no or row.batch_no)
			self.assertTrue(row.serial_and_batch_bundle)

			if row.serial_no:
				self.assertEqual(row.serial_no, serial_no)

	def test_delivery_note_legacy_serial_no_valuation(self):
		from erpnext.stock.doctype.serial_no.serial_no import get_serial_nos

		with patch.dict(frappe.flags, {"ignore_serial_batch_bundle_validation": True}):
			sn_item = "Old Serial NO Item Valuation Test - 2"
			make_item(
				sn_item,
				{
					"has_serial_no": 1,
					"serial_no_series": "SN-SOVOSN-.####",
					"is_stock_item": 1,
				},
			)

			serial_nos = [
				"SN-SOVOSN-1234",
				"SN-SOVOSN-2234",
			]

			for sn in serial_nos:
				if not frappe.db.exists("Serial No", sn):
					sn_doc = frappe.get_doc(
						{
							"doctype": "Serial No",
							"item_code": sn_item,
							"serial_no": sn,
							"company": "_Test Company",
						}
					)
					sn_doc.insert(set_name=sn)

			warehouse = "_Test Warehouse - _TC"
			company = frappe.db.get_value("Warehouse", warehouse, "company")
			se_doc = make_stock_entry(
				item_code=sn_item,
				company=company,
				target="_Test Warehouse - _TC",
				qty=2,
				basic_rate=150,
				do_not_submit=1,
				use_serial_batch_fields=0,
			)
			se_doc.submit()

			se_doc.items[0].db_set("serial_no", "\n".join(serial_nos))

			sle_data = frappe.get_all(
				"Stock Ledger Entry",
				filters={"voucher_no": se_doc.name, "voucher_type": "Stock Entry"},
			)[0]

			sle_doc = frappe.get_doc("Stock Ledger Entry", sle_data.name)
			self.assertFalse(sle_doc.serial_no)
			sle_doc.db_set("serial_no", "\n".join(serial_nos))
			sle_doc.reload()
			self.assertTrue(sle_doc.serial_no)
			self.assertFalse(sle_doc.is_cancelled)

			for sn in serial_nos:
				sn_doc = frappe.get_doc("Serial No", sn)
				sn_doc.db_set(
					{
						"status": "Active",
						"warehouse": warehouse,
					}
				)

			self.assertEqual(sorted(get_serial_nos(se_doc.items[0].serial_no)), sorted(serial_nos))

		se_doc = make_stock_entry(
			item_code=sn_item,
			company=company,
			target="_Test Warehouse - _TC",
			qty=2,
			basic_rate=200,
		)

		serial_nos.extend(get_serial_numbers_from_bundle(se_doc.items[0].serial_and_batch_bundle))

		dn = create_delivery_note(
			item_code=sn_item,
			qty=3,
			rate=500,
			warehouse=warehouse,
			company=company,
			expense_account="Cost of Goods Sold - _TC",
			cost_center="Main - _TC",
			use_serial_batch_fields=1,
			serial_no="\n".join(serial_nos[0:3]),
		)

		dn.reload()

		sle_data = frappe.get_all(
			"Stock Ledger Entry",
			filters={"voucher_no": dn.name, "voucher_type": "Delivery Note"},
			fields=["stock_value_difference", "actual_qty"],
		)[0]

		self.assertEqual(sle_data.actual_qty, 3 * -1)
		self.assertEqual(sle_data.stock_value_difference, 500.0 * -1)

		dn = create_delivery_note(
			item_code=sn_item,
			qty=1,
			rate=500,
			warehouse=warehouse,
			company=company,
			expense_account="Cost of Goods Sold - _TC",
			cost_center="Main - _TC",
			use_serial_batch_fields=1,
			serial_no=serial_nos[-1],
		)

		dn.reload()

		sle_data = frappe.get_all(
			"Stock Ledger Entry",
			filters={"voucher_no": dn.name, "voucher_type": "Delivery Note"},
			fields=["stock_value_difference", "actual_qty"],
		)[0]

		self.assertEqual(sle_data.actual_qty, 1 * -1)
		self.assertEqual(sle_data.stock_value_difference, 200.0 * -1)

	def test_sales_return_batch_no_for_batched_item_in_dn(self):
		from erpnext.stock.doctype.delivery_note.mapper import make_sales_return

		item_code = make_item(
			"Test Batched Item for Sales Return 11",
			properties={
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "B11-TESTBATCH.#####",
				"is_stock_item": 1,
			},
		).name

		se = make_stock_entry(item_code=item_code, target="_Test Warehouse - _TC", qty=5, basic_rate=100)

		batch_no = get_batch_from_bundle(se.items[0].serial_and_batch_bundle)
		dn = create_delivery_note(
			item_code=item_code,
			qty=5,
			rate=500,
			use_serial_batch_fields=0,
			batch_no=batch_no,
		)

		dn_return = make_sales_return(dn.name)
		dn_return.save().submit()
		returned_batch_no = get_batch_from_bundle(dn_return.items[0].serial_and_batch_bundle)
		self.assertEqual(batch_no, returned_batch_no)

	def test_sales_return_cannot_return_more_of_a_batch_than_delivered(self):
		from erpnext.stock.doctype.delivery_note.mapper import make_sales_return

		item = make_item(
			"_Test Batch Return Limit Item",
			properties={
				"has_batch_no": 1,
				"create_new_batch": 1,
				"is_stock_item": 1,
				"batch_number_series": "BRL-DN-.#####",
			},
		).name
		batches = []
		for rate in (100, 200):
			se = make_stock_entry(item_code=item, target="_Test Warehouse - _TC", qty=5, basic_rate=rate)
			batches.append(get_batch_from_bundle(se.items[0].serial_and_batch_bundle))

		dn = create_delivery_note(
			item_code=item, qty=5, rate=1000, batch_no=batches[0], batches={batches[0]: 3, batches[1]: 2}
		)

		def make_batch_return(qty):
			sales_return = make_sales_return(dn.name)
			sales_return.items[0].qty = -qty
			sales_return.items[0].serial_and_batch_bundle = None
			sales_return.items[0].use_serial_batch_fields = 1
			sales_return.items[0].batch_no = batches[0]
			return sales_return.save()

		make_batch_return(3).submit()
		self.assertRaises(frappe.ValidationError, make_batch_return(2).submit)

	def test_sales_return_rate_of_a_batch_held_in_two_bundle_entries(self):
		from erpnext.stock.doctype.delivery_note.mapper import make_sales_return

		item = make_item(properties={"has_batch_no": 1, "is_stock_item": 1, "valuation_method": "FIFO"}).name
		batch = frappe.get_doc(
			{"doctype": "Batch", "item": item, "batch_id": frappe.generate_hash()}
		).insert()
		batch.db_set("use_batchwise_valuation", 0)
		for qty, rate in ((2, 100), (3, 200)):
			make_stock_entry(
				item_code=item,
				target="_Test Warehouse - _TC",
				qty=qty,
				basic_rate=rate,
				batch_no=batch.name,
				use_serial_batch_fields=1,
			)
		dn = create_delivery_note(
			item_code=item, qty=5, rate=500, batch_no=batch.name, use_serial_batch_fields=1
		)

		# the bundle validation refuses a repeated batch, so split the entry in the database
		entry = frappe.get_doc("Serial and Batch Bundle", dn.items[0].serial_and_batch_bundle).entries[0]
		entry.db_set({"qty": -2, "incoming_rate": 100, "stock_value_difference": -200})
		frappe.get_doc(
			{
				**entry.as_dict(),
				"name": None,
				"qty": -3,
				"incoming_rate": 200,
				"stock_value_difference": -600,
				"idx": 2,
			}
		).db_insert()

		sales_return = make_sales_return(dn.name)
		sales_return.items[0].qty = -3
		sales_return.items[0].serial_and_batch_bundle = None
		sales_return.items[0].use_serial_batch_fields = 1
		sales_return.items[0].batch_no = batch.name
		sales_return.save().submit()

		# the batch delivered 800 for 5, so 3 come back at 160 each
		self.assertEqual(
			frappe.db.get_value(
				"Stock Ledger Entry",
				{"voucher_no": sales_return.name, "is_cancelled": 0},
				"stock_value_difference",
			),
			480,
		)

	def test_sales_return_of_a_batch_held_in_two_bundle_entries(self):
		from erpnext.stock.doctype.delivery_note.mapper import make_sales_return

		item = make_item(
			properties={
				"has_batch_no": 1,
				"create_new_batch": 1,
				"is_stock_item": 1,
				"batch_number_series": "BTE-DN-.#####",
			},
		).name
		se = make_stock_entry(item_code=item, target="_Test Warehouse - _TC", qty=5, basic_rate=100)
		batch_no = get_batch_from_bundle(se.items[0].serial_and_batch_bundle)
		dn = create_delivery_note(
			item_code=item, qty=5, rate=500, use_serial_batch_fields=0, batch_no=batch_no
		)

		# the bundle validation refuses a repeated batch, so split the entry in the database
		entry = frappe.get_doc("Serial and Batch Bundle", dn.items[0].serial_and_batch_bundle).entries[0]
		entry.db_set("qty", -2)
		frappe.get_doc({**entry.as_dict(), "name": None, "qty": -3, "idx": 2}).db_insert()

		sales_return = make_sales_return(dn.name)
		sales_return.save().submit()
		self.assertEqual(sales_return.items[0].qty, -5)

	def test_partial_sales_return_batch_no_for_batched_item_in_dn(self):
		from erpnext.stock.doctype.delivery_note.mapper import make_sales_return

		item_code = make_item(
			"Test Partial Batched Item for Sales Return 11",
			properties={
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "BPART11-TESTBATCH.#####",
				"is_stock_item": 1,
			},
		).name

		se = make_stock_entry(item_code=item_code, target="_Test Warehouse - _TC", qty=5, basic_rate=100)

		batch_no = get_batch_from_bundle(se.items[0].serial_and_batch_bundle)
		dn = create_delivery_note(
			item_code=item_code,
			qty=5,
			rate=500,
			use_serial_batch_fields=0,
			batch_no=batch_no,
		)

		dn_return = make_sales_return(dn.name)
		dn_return.items[0].qty = 3 * -1
		dn_return.save().submit()

		returned_batch_no = get_batch_from_bundle(dn_return.items[0].serial_and_batch_bundle)
		self.assertEqual(batch_no, returned_batch_no)
		sabb_qty = frappe.db.get_value(
			"Serial and Batch Bundle", dn_return.items[0].serial_and_batch_bundle, "total_qty"
		)
		self.assertEqual(sabb_qty, 3)

		dn_return = make_sales_return(dn.name)
		dn_return.items[0].qty = 2 * -1
		dn_return.save().submit()

		returned_batch_no = get_batch_from_bundle(dn_return.items[0].serial_and_batch_bundle)
		self.assertEqual(batch_no, returned_batch_no)

		sabb_qty = frappe.db.get_value(
			"Serial and Batch Bundle", dn_return.items[0].serial_and_batch_bundle, "total_qty"
		)
		self.assertEqual(sabb_qty, 2)

	def test_sales_return_serial_no_for_serial_item_in_dn(self):
		from erpnext.stock.doctype.delivery_note.mapper import make_sales_return

		item_code = make_item(
			"Test Serial Item for Sales Return 11",
			properties={
				"has_serial_no": 1,
				"serial_no_series": "SNN11-TESTBATCH.#####",
				"is_stock_item": 1,
			},
		).name

		se = make_stock_entry(item_code=item_code, target="_Test Warehouse - _TC", qty=5, basic_rate=100)

		serial_nos = get_serial_nos_from_bundle(se.items[0].serial_and_batch_bundle)
		dn = create_delivery_note(
			item_code=item_code,
			qty=5,
			rate=500,
			use_serial_batch_fields=0,
			serial_no=serial_nos,
		)

		dn_return = make_sales_return(dn.name)
		dn_return.save().submit()
		returned_serial_nos = get_serial_nos_from_bundle(dn_return.items[0].serial_and_batch_bundle)
		self.assertEqual(serial_nos, returned_serial_nos)

	def test_same_posting_date_and_posting_time(self):
		item_code = make_item(
			"Test Same Posting Datetime Item",
			properties={
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "SS-ART11-TESTBATCH.#####",
				"is_stock_item": 1,
			},
		).name

		se = make_stock_entry(
			item_code=item_code,
			target="_Test Warehouse - _TC",
			qty=100,
			basic_rate=50,
			posting_date=add_days(nowdate(), -1),
		)

		batch_no = get_batch_from_bundle(se.items[0].serial_and_batch_bundle)

		posting_date = today()
		posting_time = nowtime()
		dn1 = create_delivery_note(
			posting_date=posting_date,
			posting_time=posting_time,
			item_code=item_code,
			rate=300,
			qty=25,
			batch_no=batch_no,
			use_serial_batch_fields=1,
		)

		dn2 = create_delivery_note(
			posting_date=posting_date,
			posting_time=posting_time,
			item_code=item_code,
			rate=300,
			qty=25,
			batch_no=batch_no,
			use_serial_batch_fields=1,
		)

		dn3 = create_delivery_note(
			posting_date=posting_date,
			posting_time=posting_time,
			item_code=item_code,
			rate=300,
			qty=25,
			batch_no=batch_no,
			use_serial_batch_fields=1,
		)

		dn4 = create_delivery_note(
			posting_date=posting_date,
			posting_time=posting_time,
			item_code=item_code,
			rate=300,
			qty=25,
			batch_no=batch_no,
			use_serial_batch_fields=1,
		)

		for dn in [dn1, dn2, dn3, dn4]:
			sles = frappe.get_all(
				"Stock Ledger Entry",
				fields=["stock_value_difference", "actual_qty"],
				filters={"is_cancelled": 0, "voucher_no": dn.name, "docstatus": 1},
			)

			for sle in sles:
				self.assertEqual(sle.actual_qty, 25.0 * -1)
				self.assertEqual(sle.stock_value_difference, 25.0 * 50 * -1)

		dn5 = create_delivery_note(
			posting_date=posting_date,
			posting_time=posting_time,
			item_code=item_code,
			rate=300,
			qty=25,
			batch_no=batch_no,
			use_serial_batch_fields=1,
			do_not_submit=True,
		)

		self.assertRaises(frappe.ValidationError, dn5.submit)

	def test_warranty_expiry_date_for_serial_item(self):
		item_code = make_item(
			"Test Warranty Expiry Date Item",
			properties={
				"has_serial_no": 1,
				"serial_no_series": "TWE.#####",
				"is_stock_item": 1,
				"warranty_period": 100,
			},
		).name

		se = make_stock_entry(
			item_code=item_code,
			target="_Test Warehouse - _TC",
			qty=2,
			basic_rate=50,
			posting_date=nowdate(),
		)

		serial_nos = get_serial_nos_from_bundle(se.items[0].serial_and_batch_bundle)
		create_delivery_note(
			item_code=item_code,
			qty=2,
			rate=300,
			use_serial_batch_fields=0,
			serial_no=serial_nos,
		)

		for row in serial_nos:
			sn = frappe.get_doc("Serial No", row)
			self.assertEqual(getdate(sn.warranty_expiry_date), getdate(add_days(nowdate(), 100)))
			self.assertEqual(sn.status, "Delivered")
			self.assertEqual(sn.warranty_period, 100)

	def test_batch_return_dn(self):
		from erpnext.stock.doctype.delivery_note.mapper import make_sales_return

		item_code = make_item(
			"Test Batch Return DN Item 1",
			properties={
				"has_batch_no": 1,
				"valuation_method": "Moving Average",
				"create_new_batch": 1,
				"batch_number_series": "TBRDN1-.#####",
				"is_stock_item": 1,
			},
		).name

		se = make_stock_entry(item_code=item_code, target="_Test Warehouse - _TC", qty=5, basic_rate=100)

		batch_no = get_batch_from_bundle(se.items[0].serial_and_batch_bundle)
		dn = create_delivery_note(
			item_code=item_code,
			qty=5,
			rate=500,
			use_serial_batch_fields=1,
			batch_no=batch_no,
		)

		dn_return = make_sales_return(dn.name)
		dn_return.save().submit()

		self.assertEqual(dn_return.items[0].qty, 5 * -1)

		returned_batch_no = get_batch_from_bundle(dn_return.items[0].serial_and_batch_bundle)
		self.assertEqual(batch_no, returned_batch_no)

		stock_value_difference = frappe.db.get_value(
			"Stock Ledger Entry",
			{"voucher_no": dn_return.name, "voucher_type": "Delivery Note"},
			"stock_value_difference",
		)

		self.assertEqual(stock_value_difference, 100.0 * 5)

	def test_delivery_note_return_valuation_without_use_serial_batch_field(self):
		from erpnext.stock.doctype.delivery_note.mapper import make_sales_return

		batch_item = make_item(
			"_Test Delivery Note Return Valuation Batch Item",
			properties={
				"has_batch_no": 1,
				"create_new_batch": 1,
				"is_stock_item": 1,
				"batch_number_series": "BRTN-DNN-BI-.#####",
			},
		).name

		serial_item = make_item(
			"_Test Delivery Note Return Valuation Serial Item",
			properties={"has_serial_no": 1, "is_stock_item": 1, "serial_no_series": "SRTN-DNN-TP-.#####"},
		).name

		batches = {}
		serial_nos = []
		for qty, rate in {3: 300, 2: 100}.items():
			se = make_stock_entry(
				item_code=batch_item, target="_Test Warehouse - _TC", qty=qty, basic_rate=rate
			)
			batches[get_batch_from_bundle(se.items[0].serial_and_batch_bundle)] = qty

		for qty, rate in {2: 100, 1: 50}.items():
			make_stock_entry(item_code=serial_item, target="_Test Warehouse - _TC", qty=qty, basic_rate=rate)
			serial_nos.extend(get_serial_nos_from_bundle(se.items[0].serial_and_batch_bundle))

		dn = create_delivery_note(
			item_code=batch_item,
			qty=5,
			rate=1000,
			use_serial_batch_fields=0,
			batches=batches,
			do_not_submit=True,
		)

		bundle_id = make_serial_batch_bundle(
			frappe._dict(
				{
					"item_code": serial_item,
					"warehouse": dn.items[0].warehouse,
					"qty": 3,
					"voucher_type": "Delivery Note",
					"serial_nos": serial_nos,
					"posting_date": dn.posting_date,
					"posting_time": dn.posting_time,
					"type_of_transaction": "Outward",
					"do_not_submit": True,
				}
			)
		).name

		dn.append(
			"items",
			{
				"item_code": serial_item,
				"qty": 3,
				"rate": 700,
				"base_rate": 700,
				"item_name": serial_item,
				"uom": "Nos",
				"stock_uom": "Nos",
				"conversion_factor": 1,
				"warehouse": dn.items[0].warehouse,
				"use_serial_batch_fields": 0,
				"serial_and_batch_bundle": bundle_id,
			},
		)

		dn.save()
		dn.submit()
		dn.reload()

		batch_no_valuation = defaultdict(float)
		serial_no_valuation = defaultdict(float)

		for row in dn.items:
			if row.serial_and_batch_bundle:
				bundle_data = frappe.get_all(
					"Serial and Batch Entry",
					filters={"parent": row.serial_and_batch_bundle},
					fields=["incoming_rate", "serial_no", "batch_no"],
				)

				for d in bundle_data:
					if d.batch_no:
						batch_no_valuation[d.batch_no] = d.incoming_rate
					elif d.serial_no:
						serial_no_valuation[d.serial_no] = d.incoming_rate

		return_entry = make_sales_return(dn.name)

		return_entry.save()
		return_entry.submit()
		return_entry.reload()

		for row in return_entry.items:
			if row.item_code == batch_item:
				bundle_data = frappe.get_all(
					"Serial and Batch Entry",
					filters={"parent": row.serial_and_batch_bundle},
					fields=["incoming_rate", "batch_no"],
				)

				for d in bundle_data:
					self.assertEqual(d.incoming_rate, batch_no_valuation[d.batch_no])
			else:
				bundle_data = frappe.get_all(
					"Serial and Batch Entry",
					filters={"parent": row.serial_and_batch_bundle},
					fields=["incoming_rate", "serial_no"],
				)

				for d in bundle_data:
					self.assertEqual(d.incoming_rate, serial_no_valuation[d.serial_no])

	@ERPNextTestSuite.change_settings("Selling Settings", {"allow_multiple_items": 1})
	def test_delivery_note_return_valuation_with_use_serial_batch_field(self):
		from erpnext.stock.doctype.delivery_note.mapper import make_sales_return

		batch_item = make_item(
			"_Test Delivery Note Return Valuation WITH Batch Item",
			properties={
				"has_batch_no": 1,
				"create_new_batch": 1,
				"is_stock_item": 1,
				"batch_number_series": "BRTN-DNN-BIW-.#####",
			},
		).name

		serial_item = make_item(
			"_Test Delivery Note Return Valuation WITH Serial Item",
			properties={"has_serial_no": 1, "is_stock_item": 1, "serial_no_series": "SRTN-DNN-TPW-.#####"},
		).name

		batches = []
		serial_nos = []
		for qty, rate in {3: 300, 2: 100}.items():
			se = make_stock_entry(
				item_code=batch_item, target="_Test Warehouse - _TC", qty=qty, basic_rate=rate
			)
			batches.append(get_batch_from_bundle(se.items[0].serial_and_batch_bundle))

		for qty, rate in {2: 100, 1: 50}.items():
			se = make_stock_entry(
				item_code=serial_item, target="_Test Warehouse - _TC", qty=qty, basic_rate=rate
			)
			serial_nos.extend(get_serial_numbers_from_bundle(se.items[0].serial_and_batch_bundle))

		dn = create_delivery_note(
			item_code=batch_item,
			qty=3,
			rate=1000,
			use_serial_batch_fields=1,
			batch_no=batches[0],
			do_not_submit=True,
		)

		dn.append(
			"items",
			{
				"item_code": batch_item,
				"qty": 2,
				"rate": 1000,
				"base_rate": 1000,
				"item_name": batch_item,
				"uom": dn.items[0].uom,
				"stock_uom": dn.items[0].uom,
				"conversion_factor": 1,
				"warehouse": dn.items[0].warehouse,
				"use_serial_batch_fields": 1,
				"batch_no": batches[1],
			},
		)

		dn.append(
			"items",
			{
				"item_code": serial_item,
				"qty": 2,
				"rate": 700,
				"base_rate": 700,
				"item_name": serial_item,
				"uom": "Nos",
				"stock_uom": "Nos",
				"conversion_factor": 1,
				"warehouse": dn.items[0].warehouse,
				"use_serial_batch_fields": 1,
				"serial_no": "\n".join(serial_nos[0:2]),
			},
		)

		dn.append(
			"items",
			{
				"item_code": serial_item,
				"qty": 1,
				"rate": 700,
				"base_rate": 700,
				"item_name": serial_item,
				"uom": "Nos",
				"stock_uom": "Nos",
				"conversion_factor": 1,
				"warehouse": dn.items[0].warehouse,
				"use_serial_batch_fields": 1,
				"serial_no": serial_nos[-1],
			},
		)

		dn.save()
		dn.submit()
		dn.reload()

		batch_no_valuation = defaultdict(float)
		serial_no_valuation = defaultdict(float)

		for row in dn.items:
			if row.serial_and_batch_bundle:
				bundle_data = frappe.get_all(
					"Serial and Batch Entry",
					filters={"parent": row.serial_and_batch_bundle},
					fields=["incoming_rate", "serial_no", "batch_no"],
				)

				for d in bundle_data:
					if d.batch_no:
						batch_no_valuation[d.batch_no] = d.incoming_rate
					elif d.serial_no:
						serial_no_valuation[d.serial_no] = d.incoming_rate

		return_entry = make_sales_return(dn.name)

		return_entry.save()
		return_entry.submit()
		return_entry.reload()

		for row in return_entry.items:
			if row.item_code == batch_item:
				bundle_data = frappe.get_all(
					"Serial and Batch Entry",
					filters={"parent": row.serial_and_batch_bundle},
					fields=["incoming_rate", "batch_no"],
				)

				for d in bundle_data:
					self.assertEqual(d.incoming_rate, batch_no_valuation[d.batch_no])
			else:
				bundle_data = frappe.get_all(
					"Serial and Batch Entry",
					filters={"parent": row.serial_and_batch_bundle},
					fields=["incoming_rate", "serial_no"],
				)

				for d in bundle_data:
					self.assertEqual(d.incoming_rate, serial_no_valuation[d.serial_no])

	@ERPNextTestSuite.change_settings(
		"Stock Settings",
		{"use_serial_batch_fields": 1, "auto_create_serial_and_batch_bundle_for_outward": 1},
	)
	@ERPNextTestSuite.change_settings("Selling Settings", {"allow_multiple_items": 1})
	def test_auto_set_serial_no_skips_serial_nos_taken_by_a_packed_item(self):
		item, bundle, serial_nos = make_bundle_of_a_serial_item("TRPS-.#####")

		dn = create_delivery_note(item_code=bundle, qty=2, do_not_submit=True)
		dn.packed_items[0].update({"serial_no": "\n".join(serial_nos[:2]), "use_serial_batch_fields": 1})
		dn.append("items", get_serial_batch_item_row(item, 1))
		dn.save()

		self.assertEqual(dn.items[1].serial_no, serial_nos[2])

	@ERPNextTestSuite.change_settings(
		"Stock Settings",
		{"use_serial_batch_fields": 1, "auto_create_serial_and_batch_bundle_for_outward": 1},
	)
	@ERPNextTestSuite.change_settings("Selling Settings", {"allow_multiple_items": 1})
	def test_auto_set_serial_no_skips_a_packed_item_of_a_removed_bundle_row(self):
		item, bundle, serial_nos = make_bundle_of_a_serial_item("TRPX-.#####")

		dn = create_delivery_note(item_code=bundle, qty=1, do_not_submit=True)
		dn.packed_items[0].update({"serial_no": serial_nos[0], "use_serial_batch_fields": 1})
		dn.save()
		dn.set("items", [get_serial_batch_item_row(item, 3)])
		dn.save()

		self.assertEqual(sorted(dn.items[0].serial_no.split("\n")), sorted(serial_nos))

	@ERPNextTestSuite.change_settings(
		"Stock Settings",
		{"use_serial_batch_fields": 1, "auto_create_serial_and_batch_bundle_for_outward": 1},
	)
	@ERPNextTestSuite.change_settings("Selling Settings", {"allow_multiple_items": 1})
	def test_auto_set_serial_no_skips_serial_nos_taken_by_a_packed_item_of_a_new_mapped_dn(self):
		from erpnext.selling.doctype.sales_order.mapper import make_delivery_note

		item, bundle, serial_nos = make_bundle_of_a_serial_item("TRMP-.#####")
		so = make_sales_order(item_code=bundle, qty=2, warehouse="_Test Warehouse - _TC")

		dn = make_delivery_note(so.name)
		dn.packed_items[0].update({"serial_no": "\n".join(serial_nos[:2]), "use_serial_batch_fields": 1})
		dn.append("items", get_serial_batch_item_row(item, 1))
		dn.insert()

		self.assertEqual(dn.items[1].serial_no, serial_nos[2])

	def test_auto_set_serial_batch_for_draft_dn(self):
		frappe.db.set_single_value("Stock Settings", "auto_create_serial_and_batch_bundle_for_outward", 1)
		frappe.db.set_single_value("Stock Settings", "pick_serial_and_batch_based_on", "FIFO")

		batch_item = make_item(
			"_Test Auto Set Serial Batch Draft DN",
			properties={
				"has_batch_no": 1,
				"create_new_batch": 1,
				"is_stock_item": 1,
				"batch_number_series": "TAS-BASD-.#####",
			},
		)

		serial_item = make_item(
			"_Test Auto Set Serial Batch Draft DN Serial Item",
			properties={"has_serial_no": 1, "is_stock_item": 1, "serial_no_series": "TAS-SASD-.#####"},
		)

		batch_serial_item = make_item(
			"_Test Auto Set Serial Batch Draft DN Batch Serial Item",
			properties={
				"has_batch_no": 1,
				"has_serial_no": 1,
				"is_stock_item": 1,
				"create_new_batch": 1,
				"batch_number_series": "TAS-BSD-.#####",
				"serial_no_series": "TAS-SSD-.#####",
			},
		)

		for item in [batch_item, serial_item, batch_serial_item]:
			make_stock_entry(item_code=item.name, target="_Test Warehouse - _TC", qty=5, basic_rate=100)

		dn = create_delivery_note(
			item_code=batch_item.name,
			qty=5,
			rate=500,
			use_serial_batch_fields=1,
			do_not_submit=True,
		)

		for item in [serial_item, batch_serial_item]:
			dn.append(
				"items",
				{
					"item_code": item.name,
					"qty": 5,
					"rate": 500,
					"base_rate": 500,
					"item_name": item.name,
					"uom": "Nos",
					"stock_uom": "Nos",
					"conversion_factor": 1,
					"warehouse": dn.items[0].warehouse,
					"use_serial_batch_fields": 1,
				},
			)

		dn.save()
		for row in dn.items:
			if row.item_code == batch_item.name:
				self.assertTrue(row.batch_no)

			if row.item_code == serial_item.name:
				self.assertTrue(row.serial_no)

			if row.item_code == batch_serial_item.name:
				self.assertTrue(row.batch_no)
				self.assertFalse(row.serial_no)

		dn.submit()
		dn.reload()
		row = next(row for row in dn.items if row.item_code == batch_serial_item.name)
		entries = frappe.get_all(
			"Serial and Batch Entry", {"parent": row.serial_and_batch_bundle}, ["serial_no", "batch_no"]
		)
		self.assertEqual(len({d.serial_no for d in entries if d.serial_no}), 5)
		self.assertEqual({d.batch_no for d in entries}, {row.batch_no})

	def test_delivery_note_return_for_batch_item_with_different_warehouse(self):
		from erpnext.stock.doctype.delivery_note.mapper import make_sales_return
		from erpnext.stock.doctype.warehouse.test_warehouse import create_warehouse

		batch_item = make_item(
			"_Test Delivery Note Return Valuation WITH Batch Item",
			properties={
				"has_batch_no": 1,
				"create_new_batch": 1,
				"is_stock_item": 1,
				"batch_number_series": "BRTN-DNN-BIW-.#####",
			},
		).name

		batches = []
		for qty, rate in {5: 300}.items():
			se = make_stock_entry(
				item_code=batch_item, target="_Test Warehouse - _TC", qty=qty, basic_rate=rate
			)
			batches.append(get_batch_from_bundle(se.items[0].serial_and_batch_bundle))

		warehouse = create_warehouse("Sales Return Test Warehouse 1", company="_Test Company")

		dn = create_delivery_note(
			item_code=batch_item,
			qty=5,
			rate=1000,
			use_serial_batch_fields=1,
			batch_no=batches[0],
			do_not_submit=True,
		)

		self.assertEqual(dn.items[0].warehouse, "_Test Warehouse - _TC")

		dn.save()
		dn.submit()
		dn.reload()

		batch_no_valuation = defaultdict(float)

		for row in dn.items:
			if row.serial_and_batch_bundle:
				bundle_data = frappe.get_all(
					"Serial and Batch Entry",
					filters={"parent": row.serial_and_batch_bundle},
					fields=["incoming_rate", "serial_no", "batch_no"],
				)

				for d in bundle_data:
					if d.batch_no:
						batch_no_valuation[d.batch_no] = d.incoming_rate

		return_entry = make_sales_return(dn.name)
		return_entry.items[0].warehouse = warehouse

		return_entry.save()
		return_entry.submit()
		return_entry.reload()

		for row in return_entry.items:
			self.assertEqual(row.warehouse, warehouse)
			bundle_data = frappe.get_all(
				"Serial and Batch Entry",
				filters={"parent": row.serial_and_batch_bundle},
				fields=["incoming_rate", "batch_no"],
			)

			for d in bundle_data:
				self.assertEqual(d.incoming_rate, batch_no_valuation[d.batch_no])

	def test_delivery_note_per_billed_after_return(self):
		from erpnext.selling.doctype.sales_order.mapper import make_delivery_note

		so = make_sales_order(qty=2)
		dn = make_delivery_note(so.name)
		dn.submit()
		self.assertEqual(dn.per_billed, 0)
		self.assertEqual(dn.status, "To Bill")

		si = make_sales_invoice(dn.name)
		si.location = "Test Location"
		si.submit()

		dn_return = create_delivery_note(is_return=1, return_against=dn.name, qty=-2, do_not_submit=True)
		dn_return.items[0].dn_detail = dn.items[0].name
		dn_return.submit()

		returned = frappe.get_doc("Delivery Note", dn_return.name)
		returned.update_prevdoc_status()
		dn.load_from_db()
		dn.update_billing_percentage(update_modified=False)
		dn.load_from_db()
		self.assertEqual(dn.per_billed, 100)
		self.assertEqual(dn.per_returned, 100)
		self.assertEqual(returned.status, "Return")

	def _assert_credit_note_from_return_dn_resets_per_billed(self, so, dn):
		"""Given a fully billed Sales Order and a submitted Delivery Note that delivers it,
		a credit note made from the return of that Delivery Note must reset per_billed to 0
		while leaving the delivery quantities exactly as the return already set them."""
		from erpnext.stock.doctype.delivery_note.mapper import make_sales_return

		so.load_from_db()
		self.assertEqual(so.per_delivered, 100)
		self.assertEqual(so.per_billed, 100)

		return_dn = make_sales_return(dn.name)
		return_dn.insert()
		return_dn.submit()

		# the return reverses the delivery quantities
		so.load_from_db()
		self.assertEqual(so.per_delivered, 0)
		self.assertEqual(so.items[0].delivered_qty, 0)

		credit_note = make_sales_invoice(return_dn.name)
		self.assertTrue(credit_note.is_return)
		self.assertTrue(credit_note.update_billed_amount_in_sales_order)
		# A Delivery Note-linked invoice can't update stock (validate_delivery_note), so the
		# credit note only rolls back billing and never re-reverses the delivery quantities.
		self.assertFalse(credit_note.update_stock)
		credit_note.insert()
		credit_note.submit()

		# per_billed is reset, and the delivery state stays exactly as the return left it
		so.load_from_db()
		self.assertEqual(so.per_billed, 0)
		self.assertEqual(so.per_delivered, 0)
		self.assertEqual(so.items[0].delivered_qty, 0)
		# delivered_qty is the net; returned_qty is the gross returned (full return of 2)
		self.assertEqual(so.items[0].returned_qty, 2)

		# Cancelling the credit note should restore the billed amount on the Sales Order.
		credit_note.cancel()
		so.load_from_db()
		self.assertEqual(so.per_billed, 100)

	def test_sales_order_per_billed_after_credit_note_from_return_dn(self):
		# Reported flow: SO -> SI (from SO) -> DN (from SI) -> return DN -> credit note.
		# The DN carries si_detail in this path.
		from erpnext.accounts.doctype.sales_invoice.mapper import make_delivery_note
		from erpnext.selling.doctype.sales_order.mapper import make_sales_invoice as make_si_from_so

		make_stock_entry(item_code="_Test Item", target="_Test Warehouse - _TC", qty=10, basic_rate=100)

		so = make_sales_order(qty=2)

		si = make_si_from_so(so.name)
		si.insert()
		si.submit()

		dn = make_delivery_note(si.name)
		dn.insert()
		dn.submit()

		self._assert_credit_note_from_return_dn_resets_per_billed(so, dn)

	def test_sales_order_per_billed_after_credit_note_from_so_derived_dn(self):
		# SO billed and delivered separately (SO -> SI, SO -> DN), then return DN -> credit note.
		# SO per_billed rolls back via the status_updater in update_prevdoc_status.
		from erpnext.selling.doctype.sales_order.mapper import (
			make_delivery_note as make_dn_from_so,
		)
		from erpnext.selling.doctype.sales_order.mapper import (
			make_sales_invoice as make_si_from_so,
		)

		make_stock_entry(item_code="_Test Item", target="_Test Warehouse - _TC", qty=10, basic_rate=100)

		so = make_sales_order(qty=2)

		si = make_si_from_so(so.name)
		si.insert()
		si.submit()

		dn = make_dn_from_so(so.name)
		dn.insert()
		dn.submit()

		self.assertIsNone(dn.items[0].si_detail)

		self._assert_credit_note_from_return_dn_resets_per_billed(so, dn)

	def test_packed_item_serial_no_status(self):
		from erpnext.selling.doctype.product_bundle.test_product_bundle import make_product_bundle
		from erpnext.stock.doctype.item.test_item import make_item

		# test Update Items with product bundle
		if not frappe.db.exists("Item", "_Test Product Bundle Item New 1"):
			bundle_item = make_item("_Test Product Bundle Item New 1", {"is_stock_item": 0})
			bundle_item.append(
				"item_defaults", {"company": "_Test Company", "default_warehouse": "_Test Warehouse - _TC"}
			)
			bundle_item.save(ignore_permissions=True)

		make_item(
			"_Packed Item New Sn Item",
			{"is_stock_item": 1, "has_serial_no": 1, "serial_no_series": "SN-PACKED-NEW-.#####"},
		)
		make_product_bundle("_Test Product Bundle Item New 1", ["_Packed Item New Sn Item"], 1)

		make_stock_entry(item="_Packed Item New Sn Item", target="_Test Warehouse - _TC", qty=5, rate=100)

		dn = create_delivery_note(
			item_code="_Test Product Bundle Item New 1",
			warehouse="_Test Warehouse - _TC",
			qty=5,
		)

		dn.reload()

		serial_nos = []
		for row in dn.packed_items:
			self.assertTrue(row.serial_and_batch_bundle)
			doc = frappe.get_doc("Serial and Batch Bundle", row.serial_and_batch_bundle)
			for row in doc.entries:
				status = frappe.db.get_value("Serial No", row.serial_no, "status")
				self.assertEqual(status, "Delivered")
				serial_nos.append(row.serial_no)

		dn.cancel()

		for row in serial_nos:
			status = frappe.db.get_value("Serial No", row, "status")
			self.assertEqual(status, "Active")

	def test_sales_return_for_product_bundle(self):
		from erpnext.selling.doctype.product_bundle.test_product_bundle import make_product_bundle
		from erpnext.stock.doctype.delivery_note.mapper import make_sales_return
		from erpnext.stock.doctype.item.test_item import make_item

		rm_items = []
		for item_code, properties in {
			"_Packed Service Item": {"is_stock_item": 0},
			"_Packed FG Item New 1": {
				"is_stock_item": 1,
				"has_serial_no": 1,
				"serial_no_series": "SN-PACKED-1-.#####",
			},
			"_Packed FG Item New 2": {
				"is_stock_item": 1,
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "BATCH-PACKED-2-.#####",
			},
			"_Packed FG Item New 3": {
				"is_stock_item": 1,
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "BATCH-PACKED-3-.#####",
				"has_serial_no": 1,
				"serial_no_series": "SN-PACKED-3-.#####",
			},
		}.items():
			if not frappe.db.exists("Item", item_code):
				make_item(item_code, properties)

			if item_code != "_Packed Service Item":
				rm_items.append(item_code)

				se = make_stock_entry(
					item=item_code, target="_Test Warehouse - _TC", qty=5, rate=100, do_not_submit=True
				)
				se.append("items", {**se.items[0].as_dict(no_default_fields=True), "basic_rate": 200})
				se.submit()

		make_product_bundle("_Packed Service Item", rm_items)
		dn = create_delivery_note(
			item_code="_Packed Service Item",
			warehouse="_Test Warehouse - _TC",
			qty=5,
		)

		serial_batch_map = {}
		for row in dn.packed_items:
			self.assertTrue(row.serial_and_batch_bundle)
			if row.item_code not in serial_batch_map:
				serial_batch_map[row.item_code] = frappe._dict(
					{
						"serial_nos": [],
						"batches": defaultdict(int),
						"serial_no_valuation": defaultdict(float),
						"batch_no_valuation": defaultdict(float),
					}
				)

			doc = frappe.get_doc("Serial and Batch Bundle", row.serial_and_batch_bundle)
			for entry in doc.entries:
				if entry.serial_no:
					serial_batch_map[row.item_code].serial_nos.append(entry.serial_no)
					serial_batch_map[row.item_code].serial_no_valuation[entry.serial_no] = entry.incoming_rate
				if entry.batch_no:
					serial_batch_map[row.item_code].batches[entry.batch_no] += entry.qty
					serial_batch_map[row.item_code].batch_no_valuation[entry.batch_no] = entry.incoming_rate

		dn1 = make_sales_return(dn.name)
		dn1.items[0].qty = -2
		dn1.submit()
		dn1.reload()

		for row in dn1.packed_items:
			doc = frappe.get_doc("Serial and Batch Bundle", row.serial_and_batch_bundle)
			for entry in doc.entries:
				if entry.serial_no:
					self.assertIn(entry.serial_no, serial_batch_map[row.item_code].serial_nos)
					self.assertEqual(
						entry.incoming_rate,
						serial_batch_map[row.item_code].serial_no_valuation[entry.serial_no],
					)
					serial_batch_map[row.item_code].serial_nos.remove(entry.serial_no)
					serial_batch_map[row.item_code].serial_no_valuation.pop(entry.serial_no)

				elif entry.batch_no:
					serial_batch_map[row.item_code].batches[entry.batch_no] += entry.qty
					self.assertIn(entry.batch_no, serial_batch_map[row.item_code].batches)
					self.assertEqual(entry.qty, 2.0)
					self.assertEqual(
						entry.incoming_rate,
						serial_batch_map[row.item_code].batch_no_valuation[entry.batch_no],
					)

		dn2 = make_sales_return(dn.name)
		dn2.items[0].qty = -3
		dn2.submit()
		dn2.reload()

		for row in dn2.packed_items:
			doc = frappe.get_doc("Serial and Batch Bundle", row.serial_and_batch_bundle)
			for entry in doc.entries:
				if entry.serial_no:
					self.assertIn(entry.serial_no, serial_batch_map[row.item_code].serial_nos)
					self.assertEqual(
						entry.incoming_rate,
						serial_batch_map[row.item_code].serial_no_valuation[entry.serial_no],
					)
					serial_batch_map[row.item_code].serial_nos.remove(entry.serial_no)
					serial_batch_map[row.item_code].serial_no_valuation.pop(entry.serial_no)

				elif entry.batch_no:
					serial_batch_map[row.item_code].batches[entry.batch_no] += entry.qty
					self.assertEqual(serial_batch_map[row.item_code].batches[entry.batch_no], 0.0)

					self.assertIn(entry.batch_no, serial_batch_map[row.item_code].batches)

					self.assertEqual(entry.qty, 3.0)
					self.assertEqual(
						entry.incoming_rate,
						serial_batch_map[row.item_code].batch_no_valuation[entry.batch_no],
					)

	def test_negative_stock_with_higher_precision(self):
		original_flt_precision = frappe.db.get_default("float_precision")
		frappe.db.set_single_value("System Settings", "float_precision", 7)

		item_code = make_item(
			"Test Negative Stock High Precision Item", properties={"is_stock_item": 1, "valuation_rate": 1}
		).name
		dn = create_delivery_note(
			item_code=item_code,
			qty=0.0000010,
			do_not_submit=True,
		)

		self.assertRaises(frappe.ValidationError, dn.submit)

		frappe.db.set_single_value("System Settings", "float_precision", original_flt_precision)

	def test_different_rate_for_same_serial_nos(self):
		item_code = make_item(
			"Test Different Rate Serial No Item",
			properties={"is_stock_item": 1, "has_serial_no": 1, "serial_no_series": "DRSN-.#####"},
		).name

		se = make_stock_entry(item_code=item_code, target="_Test Warehouse - _TC", qty=1, basic_rate=100)
		serial_nos = get_serial_numbers_from_bundle(se.items[0].serial_and_batch_bundle)

		dn = create_delivery_note(
			item_code=item_code,
			qty=1,
			rate=300,
			use_serial_batch_fields=1,
			serial_no="\n".join(serial_nos),
		)

		dn.reload()

		sabb = frappe.get_doc("Serial and Batch Bundle", dn.items[0].serial_and_batch_bundle)
		for entry in sabb.entries:
			self.assertEqual(entry.incoming_rate, 100)

		make_stock_entry(
			item_code=item_code,
			target="_Test Warehouse - _TC",
			qty=1,
			basic_rate=200,
			use_serial_batch_fields=1,
			serial_no="\n".join(serial_nos),
		)
		dn1 = create_delivery_note(
			item_code=item_code,
			qty=1,
			rate=300,
			use_serial_batch_fields=1,
			serial_no="\n".join(serial_nos),
		)

		dn1.reload()

		sabb = frappe.get_doc("Serial and Batch Bundle", dn1.items[0].serial_and_batch_bundle)
		for entry in sabb.entries:
			self.assertEqual(entry.incoming_rate, 200)

		doc = frappe.new_doc("Repost Item Valuation")
		doc.voucher_type = "Stock Entry"
		doc.voucher_no = se.name
		doc.submit()

		sabb = frappe.get_doc("Serial and Batch Bundle", dn.items[0].serial_and_batch_bundle)
		for entry in sabb.entries:
			self.assertEqual(entry.incoming_rate, 100)

		sabb = frappe.get_doc("Serial and Batch Bundle", dn1.items[0].serial_and_batch_bundle)
		for entry in sabb.entries:
			self.assertEqual(entry.incoming_rate, 200)

	def test_sdbnb_gl_entry_on_delivery_note(self):
		"""Test that DN GL entries use SDBNB account when configured on the company."""
		self.get_perpetual_defaults()
		item_code = make_item("SDBNB Test Item", properties={"is_stock_item": 1}).name
		make_stock_entry(
			item_code=item_code,
			target=self.perpetual_warehouse,
			qty=10,
			basic_rate=100,
			company=self.perpetual_company,
		)

		dn = create_delivery_note(
			item_code=item_code,
			qty=5,
			rate=150,
			company=self.perpetual_company,
			warehouse=self.perpetual_warehouse,
			cost_center=self.perpetual_cost_center,
			expense_account=self.perpetual_expense_account,
		)

		# DN expense_account should be overridden to SDBNB
		dn.reload()
		self.assertEqual(dn.items[0].expense_account, self.perpetual_account)

		# Verify DN GL entries use SDBNB account (not COGS)
		gl_entries = get_gl_entries("Delivery Note", dn.name)
		self.assertTrue(gl_entries)

		stock_in_hand_account = get_inventory_account(self.perpetual_company)
		expected_values = {
			self.perpetual_account: {"debit": True},
			stock_in_hand_account: {"credit": True},
		}
		for gle in gl_entries:
			self.assertIn(gle.account, expected_values)
			if expected_values[gle.account].get("debit"):
				self.assertGreater(gle.debit, 0)
			if expected_values[gle.account].get("credit"):
				self.assertGreater(gle.credit, 0)

	def test_sdbnb_reversal_on_sales_invoice(self):
		"""Test that SI created from DN reverses SDBNB entries (credits SDBNB, debits COGS)."""
		self.get_perpetual_defaults()
		item_code = make_item("SDBNB Reversal Test Item", properties={"is_stock_item": 1}).name
		make_stock_entry(
			item_code=item_code,
			target=self.perpetual_warehouse,
			qty=10,
			basic_rate=100,
			company=self.perpetual_company,
		)

		dn = create_delivery_note(
			item_code=item_code,
			qty=5,
			rate=150,
			company=self.perpetual_company,
			warehouse=self.perpetual_warehouse,
			cost_center=self.perpetual_cost_center,
			expense_account=self.perpetual_expense_account,
		)

		si = make_sales_invoice(dn.name)
		si.submit()

		# Get the stock value difference from the DN's SLE
		sle = frappe.db.get_value(
			"Stock Ledger Entry",
			{
				"voucher_type": "Delivery Note",
				"voucher_no": dn.name,
				"item_code": item_code,
				"is_cancelled": 0,
			},
			["stock_value_difference", "actual_qty"],
			as_dict=True,
		)

		valuation_rate = abs(flt(sle.stock_value_difference) / flt(sle.actual_qty))
		expected_amount = flt(valuation_rate * 5)  # SI qty = 5

		# SI GL entries should have SDBNB reversal
		si_gl_entries = get_gl_entries("Sales Invoice", si.name)
		self.assertTrue(si_gl_entries)
		self.assertGreater(
			sum(gle.debit for gle in si_gl_entries if gle.account == self.perpetual_expense_account), 0
		)
		sdbnb_credit = sum(gle.credit for gle in si_gl_entries if gle.account == self.perpetual_account)
		cogs_debit = sum(gle.debit for gle in si_gl_entries if gle.account == self.perpetual_expense_account)

		self.assertEqual(flt(sdbnb_credit, 2), flt(expected_amount, 2))
		self.assertEqual(flt(cogs_debit, 2), flt(expected_amount, 2))

	def test_sdbnb_partial_billing(self):
		"""Test SDBNB reversal for partial invoicing - only billed qty should be reversed."""
		self.get_perpetual_defaults()
		item_code = make_item("SDBNB Partial Bill Item", properties={"is_stock_item": 1}).name
		make_stock_entry(
			item_code=item_code,
			target=self.perpetual_warehouse,
			qty=10,
			basic_rate=100,
			company=self.perpetual_company,
		)

		dn = create_delivery_note(
			item_code=item_code,
			qty=10,
			rate=150,
			company=self.perpetual_company,
			warehouse=self.perpetual_warehouse,
			cost_center=self.perpetual_cost_center,
			expense_account=self.perpetual_expense_account,
		)

		# Create SI from DN and reduce qty to 4 (partial billing)
		si = make_sales_invoice(dn.name)
		si.items[0].qty = 4
		si.save()
		si.submit()

		# Get valuation rate from DN's SLE
		sle = frappe.db.get_value(
			"Stock Ledger Entry",
			{
				"voucher_type": "Delivery Note",
				"voucher_no": dn.name,
				"item_code": item_code,
				"is_cancelled": 0,
			},
			["stock_value_difference", "actual_qty"],
			as_dict=True,
		)

		valuation_rate = abs(flt(sle.stock_value_difference) / flt(sle.actual_qty))
		expected_amount = flt(valuation_rate * 4)  # Only 4 out of 10

		si_gl_entries = get_gl_entries("Sales Invoice", si.name)
		sdbnb_credit = sum(gle.credit for gle in si_gl_entries if gle.account == self.perpetual_account)

		self.assertEqual(flt(sdbnb_credit, 2), flt(expected_amount, 2))

	def test_sdbnb_disabled_for_sales_return(self):
		"""Test that sales return DN uses default expense account when disable_sdbnb_in_sr is enabled."""
		self.get_perpetual_defaults()
		frappe.db.set_value("Company", self.perpetual_company, "disable_sdbnb_in_sr", 1)

		try:
			item_code = make_item("SDBNB Return Disable Item", properties={"is_stock_item": 1}).name
			make_stock_entry(
				item_code=item_code,
				target=self.perpetual_warehouse,
				qty=10,
				basic_rate=100,
				company=self.perpetual_company,
			)

			dn = create_delivery_note(
				item_code=item_code,
				qty=5,
				rate=150,
				company=self.perpetual_company,
				warehouse=self.perpetual_warehouse,
				cost_center=self.perpetual_cost_center,
				expense_account=self.perpetual_expense_account,
			)

			# Original DN should use SDBNB
			dn.reload()
			self.assertEqual(dn.items[0].expense_account, self.perpetual_account)

			return_dn = create_delivery_note(
				item_code=item_code,
				qty=-3,
				rate=150,
				company=self.perpetual_company,
				warehouse=self.perpetual_warehouse,
				cost_center=self.perpetual_cost_center,
				expense_account=self.perpetual_expense_account,
				is_return=1,
				return_against=dn.name,
			)

			# Return DN should not use SDBNB (disable_sdbnb_in_sr is on)
			return_dn.reload()
			self.assertNotEqual(return_dn.items[0].expense_account, self.perpetual_account)
		finally:
			frappe.db.set_value("Company", self.perpetual_company, "disable_sdbnb_in_sr", 0)

	def test_sdbnb_enabled_for_sales_return(self):
		"""Test that sales return DN uses SDBNB account when disable_sdbnb_in_sr is off."""
		self.get_perpetual_defaults()
		item_code = make_item("SDBNB Return Enable Item", properties={"is_stock_item": 1}).name
		make_stock_entry(
			item_code=item_code,
			target=self.perpetual_warehouse,
			qty=10,
			basic_rate=100,
			company=self.perpetual_company,
		)

		dn = create_delivery_note(
			item_code=item_code,
			qty=5,
			rate=150,
			company=self.perpetual_company,
			warehouse=self.perpetual_warehouse,
			cost_center=self.perpetual_cost_center,
			expense_account=self.perpetual_expense_account,
		)

		return_dn = create_delivery_note(
			item_code=item_code,
			qty=-3,
			rate=150,
			company=self.perpetual_company,
			warehouse=self.perpetual_warehouse,
			cost_center=self.perpetual_cost_center,
			expense_account=self.perpetual_expense_account,
			is_return=1,
			return_against=dn.name,
		)

		# Return DN should also use SDBNB since disable flag is off by default
		return_dn.reload()
		self.assertEqual(return_dn.items[0].expense_account, self.perpetual_account)

	def test_sdbnb_no_reversal_with_update_stock(self):
		"""Test that SI with update_stock=1 (standalone, no DN link) does NOT create SDBNB GL entries."""
		self.get_perpetual_defaults()
		item_code = make_item("SDBNB Update Stock Item", properties={"is_stock_item": 1}).name
		make_stock_entry(
			item_code=item_code,
			target=self.perpetual_warehouse,
			qty=10,
			basic_rate=100,
			company=self.perpetual_company,
		)

		# Create standalone SI with update_stock=1 (no DN link)
		si = create_sales_invoice(
			company=self.perpetual_company,
			currency="INR",
			debit_to=self.perpetual_debit_to,
			income_account=self.perpetual_income_account,
			update_stock=1,
			item_code=item_code,
			qty=5,
			rate=150,
			warehouse=self.perpetual_warehouse,
			cost_center=self.perpetual_cost_center,
			expense_account=self.perpetual_expense_account,
		)

		# SI GL entries should not have SDBNB account
		si_gl_entries = get_gl_entries("Sales Invoice", si.name)
		sdbnb_entries = [gle for gle in si_gl_entries if gle.account == self.perpetual_account]
		self.assertEqual(len(sdbnb_entries), 0)

	def test_sdbnb_skip_for_dn_against_sales_invoice(self):
		"""Test that DN items with against_sales_invoice reference skips SDBNB account assignment."""
		from erpnext.accounts.doctype.sales_invoice.mapper import (
			make_delivery_note as make_dn_from_si,
		)

		self.get_perpetual_defaults()

		item_code = make_item("SDBNB Against SI Item", properties={"is_stock_item": 1}).name
		make_stock_entry(
			item_code=item_code,
			target=self.perpetual_warehouse,
			qty=10,
			basic_rate=100,
			company=self.perpetual_company,
		)

		si = create_sales_invoice(
			company=self.perpetual_company,
			currency="INR",
			debit_to=self.perpetual_debit_to,
			income_account=self.perpetual_income_account,
			update_stock=0,
			item_code=item_code,
			qty=5,
			rate=150,
			warehouse=self.perpetual_warehouse,
			cost_center=self.perpetual_cost_center,
			expense_account=self.perpetual_expense_account,
		)

		dn = make_dn_from_si(si.name)
		self.assertEqual(dn.items[0].expense_account, self.perpetual_expense_account)
		dn.submit()

		# DN items created from SI have against_sales_invoice set,
		# so SDBNB should be skipped
		dn.reload()
		self.assertEqual(dn.items[0].expense_account, self.perpetual_expense_account)

	def test_sdbnb_non_stock_item_skipped(self):
		"""Test that non-stock items are not assigned SDBNB account."""
		self.get_perpetual_defaults()
		non_stock_item = make_item(
			"SDBNB Non Stock Item",
			properties={"is_stock_item": 0},
		).name

		dn = create_delivery_note(
			company=self.perpetual_company,
			item_code=non_stock_item,
			warehouse=self.perpetual_warehouse,
			qty=5,
			rate=150,
			cost_center=self.perpetual_cost_center,
			expense_account=self.perpetual_expense_account,
			do_not_submit=True,
		)

		# Non-stock item should retain original expense_account, not SDBNB
		self.assertNotEqual(dn.items[0].expense_account, self.perpetual_account)
		self.assertEqual(dn.items[0].expense_account, self.perpetual_expense_account)

	def test_sdbnb_reposting_with_fifo(self):
		"""Test that backdated inward entry triggers reposting and updates SDBNB GL entries (FIFO)."""
		self.get_perpetual_defaults()
		item_code = make_item(
			"SDBNB Repost FIFO Item", properties={"is_stock_item": 1, "valuation_method": "FIFO"}
		).name

		posting_date = add_days(nowdate(), -1)

		# Inward 10 qty @ 100
		make_stock_entry(
			item_code=item_code,
			target=self.perpetual_warehouse,
			qty=10,
			basic_rate=100,
			company=self.perpetual_company,
			posting_date=posting_date,
		)

		# DN 5 qty → FIFO consumes 5 @ 100 → stock_value_diff = -500
		dn = create_delivery_note(
			item_code=item_code,
			qty=5,
			rate=150,
			company=self.perpetual_company,
			warehouse=self.perpetual_warehouse,
			cost_center=self.perpetual_cost_center,
			expense_account=self.perpetual_expense_account,
			posting_date=posting_date,
		)

		# Verify initial DN GL: SDBNB Dr 500, Stock In Hand Cr 500
		dn_gl = get_gl_entries("Delivery Note", dn.name)
		sdbnb_debit = sum(gle.debit for gle in dn_gl if gle.account == self.perpetual_account)
		self.assertEqual(flt(sdbnb_debit, 2), 500.0)

		# SI from DN
		si = make_sales_invoice(dn.name)
		si.set_posting_time = 1
		si.posting_date = posting_date
		si.submit()

		# Verify initial SI GL: SDBNB Cr 500, COGS Dr 500
		si_gl = get_gl_entries("Sales Invoice", si.name)
		sdbnb_credit = sum(gle.credit for gle in si_gl if gle.account == self.perpetual_account)
		cogs_debit = sum(gle.debit for gle in si_gl if gle.account == self.perpetual_expense_account)
		self.assertEqual(flt(sdbnb_credit, 2), 500.0)
		self.assertEqual(flt(cogs_debit, 2), 500.0)

		# Backdated inward: 5 qty @ 50 → FIFO queue becomes [[5,50],[10,100]]
		# DN now consumes 5@50 from front → stock_value_diff = -250
		make_stock_entry(
			item_code=item_code,
			target=self.perpetual_warehouse,
			qty=5,
			basic_rate=50,
			company=self.perpetual_company,
			posting_date=add_days(posting_date, -1),
		)

		# After repost: DN GL should reflect new valuation (250 instead of 500)
		dn_gl = get_gl_entries("Delivery Note", dn.name)
		sdbnb_debit = sum(gle.debit for gle in dn_gl if gle.account == self.perpetual_account)
		self.assertEqual(flt(sdbnb_debit, 2), 250.0)

		# After repost: SI GL should also reflect new valuation
		si_gl = get_gl_entries("Sales Invoice", si.name)
		sdbnb_credit = sum(gle.credit for gle in si_gl if gle.account == self.perpetual_account)
		cogs_debit = sum(gle.debit for gle in si_gl if gle.account == self.perpetual_expense_account)
		self.assertEqual(flt(sdbnb_credit, 2), 250.0)
		self.assertEqual(flt(cogs_debit, 2), 250.0)

	def test_sdbnb_reposting_with_moving_average(self):
		"""Test that backdated inward entry triggers reposting and updates SDBNB GL entries (Moving Average)."""
		self.get_perpetual_defaults()
		item_code = make_item(
			"SDBNB Repost MA Item", properties={"is_stock_item": 1, "valuation_method": "Moving Average"}
		).name

		posting_date = add_days(nowdate(), -1)

		# Inward 10 qty @ 100 → avg = 100
		make_stock_entry(
			item_code=item_code,
			target=self.perpetual_warehouse,
			qty=10,
			basic_rate=100,
			company=self.perpetual_company,
			posting_date=posting_date,
		)

		# DN 5 qty → avg = 100 → stock_value_diff = -500
		dn = create_delivery_note(
			item_code=item_code,
			qty=5,
			rate=150,
			company=self.perpetual_company,
			warehouse=self.perpetual_warehouse,
			cost_center=self.perpetual_cost_center,
			expense_account=self.perpetual_expense_account,
			posting_date=posting_date,
		)

		# Verify initial DN GL: SDBNB Dr 500, Stock In Hand Cr 500
		dn_gl = get_gl_entries("Delivery Note", dn.name)
		sdbnb_debit = sum(gle.debit for gle in dn_gl if gle.account == self.perpetual_account)
		self.assertEqual(flt(sdbnb_debit, 2), 500.0)

		# SI from DN
		si = make_sales_invoice(dn.name)
		si.set_posting_time = 1
		si.posting_date = posting_date
		si.submit()

		# Verify initial SI GL: SDBNB Cr 500, COGS Dr 500
		si_gl = get_gl_entries("Sales Invoice", si.name)
		sdbnb_credit = sum(gle.credit for gle in si_gl if gle.account == self.perpetual_account)
		cogs_debit = sum(gle.debit for gle in si_gl if gle.account == self.perpetual_expense_account)
		self.assertEqual(flt(sdbnb_credit, 2), 500.0)
		self.assertEqual(flt(cogs_debit, 2), 500.0)

		# Backdated inward: 5 qty @ 50
		# Moving avg becomes: (5*50 + 10*100) / 15 = 1250/15 ≈ 83.33
		# DN 5 qty → reposted stock_value_diff ≈ -416.67
		make_stock_entry(
			item_code=item_code,
			target=self.perpetual_warehouse,
			qty=5,
			basic_rate=50,
			company=self.perpetual_company,
			posting_date=add_days(posting_date, -1),
		)

		# Read actual stock_value_difference from reposted SLE
		sle = frappe.db.get_value(
			"Stock Ledger Entry",
			{
				"voucher_type": "Delivery Note",
				"voucher_no": dn.name,
				"item_code": item_code,
				"is_cancelled": 0,
			},
			"stock_value_difference",
		)
		expected_amount = abs(flt(sle, 2))

		# DN GL should reflect new moving average valuation
		dn_gl = get_gl_entries("Delivery Note", dn.name)
		sdbnb_debit = sum(gle.debit for gle in dn_gl if gle.account == self.perpetual_account)
		self.assertEqual(flt(sdbnb_debit, 2), expected_amount)
		self.assertLess(expected_amount, 500.0)

		# SI GL should also reflect new valuation
		si_gl = get_gl_entries("Sales Invoice", si.name)
		sdbnb_credit = sum(gle.credit for gle in si_gl if gle.account == self.perpetual_account)
		cogs_debit = sum(gle.debit for gle in si_gl if gle.account == self.perpetual_expense_account)
		self.assertEqual(flt(sdbnb_credit, 2), expected_amount)
		self.assertEqual(flt(cogs_debit, 2), expected_amount)

	@ERPNextTestSuite.change_settings("Selling Settings", {"validate_selling_price": 1})
	def test_validate_selling_price(self):
		item_code = make_item("VSP Item", properties={"is_stock_item": 1}).name
		make_stock_entry(item_code=item_code, target="_Test Warehouse - _TC", qty=1, basic_rate=10)
		make_stock_entry(item_code=item_code, target="_Test Warehouse - _TC", qty=1, basic_rate=1)

		dn = create_delivery_note(
			item_code=item_code,
			qty=1,
			rate=9,
			do_not_save=True,
		)
		self.assertRaises(frappe.ValidationError, dn.save)
		dn.items[0].incoming_rate = 0
		dn.items[0].stock_qty = 2
		dn.save()

	def test_validate_proj_cust_matches_project_customer(self):
		"""validate_proj_cust must reject a DN whose customer differs from the project's customer,
		and accept one when the project has no customer (the ifnull(customer,'')='' / `is not set`
		branch of the converted or_filters)."""
		mismatch_project = frappe.get_doc(
			{
				"doctype": "Project",
				"project_name": "_Test DN Project Mismatch",
				"company": "_Test Company",
				"customer": "_Test Customer 1",
			}
		).insert()
		dn = create_delivery_note(customer="_Test Customer", do_not_save=True)
		dn.project = mismatch_project.name
		with self.assertRaises(frappe.ValidationError) as cm:
			dn.insert()
		self.assertIn("does not belong to project", str(cm.exception))

		# A project with no customer must pass via the empty-string/NULL or_filters branch.
		open_project = frappe.get_doc(
			{
				"doctype": "Project",
				"project_name": "_Test DN Project No Customer",
				"company": "_Test Company",
			}
		).insert()
		self.assertFalse(open_project.customer)
		dn2 = create_delivery_note(customer="_Test Customer", do_not_save=True)
		dn2.project = open_project.name
		dn2.insert()  # must not raise
		self.assertTrue(dn2.name)

	def test_check_next_docstatus_blocks_cancel_with_submitted_invoice(self):
		"""check_next_docstatus must block cancelling a DN once a submitted Sales Invoice draws from
		it — covers the converted child-table get_all (Sales Invoice Item, docstatus=1)."""
		dn = create_delivery_note()  # submitted, simple _Test Item
		si = make_sales_invoice(dn.name)
		si.insert()
		si.submit()

		dn.load_from_db()
		with self.assertRaises(frappe.ValidationError) as cm:
			dn.cancel()
		self.assertIn("has already been submitted", str(cm.exception))

	def test_cancel_packing_slips_cancels_submitted_slips(self):
		"""cancel_packing_slips must cancel the DN's submitted Packing Slips — covers the converted
		get_all(pluck=name) lookup and the pluck-aware iteration."""
		from erpnext.stock.doctype.delivery_note.mapper import make_packing_slip
		from erpnext.stock.doctype.delivery_note.services.packing import PackingService

		dn = create_delivery_note(do_not_submit=True)  # draft, so a Packing Slip can be mapped
		ps = make_packing_slip(dn.name)
		ps.save()
		ps.submit()
		dn.submit()
		self.assertEqual(frappe.db.get_value("Packing Slip", ps.name, "docstatus"), 1)

		PackingService(dn).cancel_packing_slips()

		self.assertEqual(frappe.db.get_value("Packing Slip", ps.name, "docstatus"), 2)

	def test_delivery_note_made_from_invoice_is_not_billed_again(self):
		from erpnext.accounts.doctype.sales_invoice.mapper import make_delivery_note as make_dn_from_invoice

		make_stock_entry(item_code="_Test Item", target="_Test Warehouse - _TC", qty=5, basic_rate=100)
		invoice = create_sales_invoice(qty=5, rate=500)
		delivery_note = make_dn_from_invoice(invoice.name)
		delivery_note.insert()
		delivery_note.submit()

		self.assertRaises(frappe.ValidationError, make_sales_invoice, delivery_note.name)

		second_invoice = create_sales_invoice(qty=5, rate=500, do_not_save=True)
		second_invoice.items[0].delivery_note = delivery_note.name
		second_invoice.items[0].dn_detail = delivery_note.items[0].name
		self.assertRaises(frappe.ValidationError, second_invoice.insert)

	def test_credit_note_from_return_covers_only_billed_qty(self):
		from erpnext.stock.doctype.delivery_note.mapper import make_sales_return

		make_stock_entry(item_code="_Test Item", target="_Test Warehouse - _TC", qty=10, basic_rate=100)
		delivery_note = create_delivery_note(qty=5, rate=500)

		unbilled_return = make_sales_return(delivery_note.name)
		unbilled_return.items[0].qty = -2
		unbilled_return.issue_credit_note = 1
		unbilled_return.submit()
		self.assertFalse(frappe.db.exists("Sales Invoice Item", {"dn_detail": unbilled_return.items[0].name}))

		invoice = make_sales_invoice(delivery_note.name)
		invoice.items[0].qty = 2
		invoice.insert()
		invoice.submit()

		billed_return = make_sales_return(delivery_note.name)
		billed_return.items[0].qty = -3
		billed_return.issue_credit_note = 1
		billed_return.submit()
		credited_qty = frappe.db.get_value(
			"Sales Invoice Item", {"dn_detail": billed_return.items[0].name, "docstatus": 1}, "qty"
		)
		self.assertEqual(credited_qty, -2)

	def test_return_deducted_on_original_invoice_is_billed(self):
		from erpnext.controllers.queries import get_delivery_notes_to_be_billed
		from erpnext.stock.doctype.delivery_note.mapper import make_sales_return

		make_stock_entry(item_code="_Test Item", target="_Test Warehouse - _TC", qty=10, basic_rate=100)
		delivery_note = create_delivery_note(qty=10, rate=500)

		deducted_return = make_sales_return(delivery_note.name)
		deducted_return.items[0].qty = -2
		deducted_return.submit()

		invoice = make_sales_invoice(delivery_note.name)
		self.assertEqual(invoice.items[0].qty, 8)
		invoice.submit()

		deducted_return.reload()
		self.assertEqual(deducted_return.per_billed, 100)
		self.assertEqual(deducted_return.status, "Completed")
		to_bill = get_delivery_notes_to_be_billed(
			"Delivery Note", deducted_return.name, "name", 0, 20, {"is_return": 1}
		)
		self.assertFalse(to_bill)
		self.assertRaises(frappe.ValidationError, make_sales_invoice, deducted_return.name)

		# A return made after the full invoice still needs a credit note.
		later_return = make_sales_return(delivery_note.name)
		later_return.items[0].qty = -3
		later_return.submit()
		self.assertEqual(later_return.per_billed, 0)
		self.assertEqual(make_sales_invoice(later_return.name).items[0].qty, -3)

		invoice.reload()
		invoice.cancel()
		deducted_return.reload()
		self.assertEqual(deducted_return.per_billed, 0)

	def test_fractional_return_deducted_on_original_invoice_is_billed(self):
		from erpnext.stock.doctype.delivery_note.mapper import make_sales_return

		item = make_item(properties={"stock_uom": "Kg"}).name
		make_stock_entry(item_code=item, target="_Test Warehouse - _TC", qty=1, basic_rate=100)
		delivery_note = create_delivery_note(item_code=item, qty=1, rate=500)

		returns = []
		for qty in (-0.1, -0.7):
			deducted_return = make_sales_return(delivery_note.name)
			deducted_return.items[0].qty = qty
			deducted_return.submit()
			returns.append(deducted_return)

		invoice = make_sales_invoice(delivery_note.name)
		self.assertEqual(invoice.items[0].qty, 0.2)
		invoice.submit()

		for deducted_return in returns:
			deducted_return.reload()
			self.assertEqual(deducted_return.per_billed, 100)

	def test_return_in_another_unit_deducted_on_original_invoice_is_billed(self):
		from erpnext.stock.doctype.delivery_note.mapper import make_sales_return

		item = make_item(
			properties={
				"is_stock_item": 1,
				"stock_uom": "Nos",
				"uoms": [{"uom": "Box", "conversion_factor": 10}],
			}
		).name
		make_stock_entry(item_code=item, target="_Test Warehouse - _TC", qty=20, basic_rate=100)
		delivery_note = create_delivery_note(item_code=item, qty=2, rate=1000, do_not_submit=True)
		delivery_note.items[0].update({"uom": "Box", "conversion_factor": 10})
		delivery_note.submit()

		deducted_return = make_sales_return(delivery_note.name)
		deducted_return.items[0].update({"uom": "Nos", "conversion_factor": 1, "qty": -10, "rate": 100})
		deducted_return.submit()

		invoice = make_sales_invoice(delivery_note.name)
		self.assertEqual(invoice.items[0].qty, 1)
		invoice.submit()

		deducted_return.reload()
		self.assertEqual(deducted_return.per_billed, 100)
		self.assertRaises(frappe.ValidationError, make_sales_invoice, deducted_return.name)

	def test_full_return_of_unbilled_delivery_is_settled(self):
		from erpnext.stock.doctype.delivery_note.mapper import make_sales_return

		make_stock_entry(item_code="_Test Item", target="_Test Warehouse - _TC", qty=10, basic_rate=100)
		delivery_note = create_delivery_note(qty=10, rate=500)
		full_return = make_sales_return(delivery_note.name)
		full_return.submit()

		# Nothing was billed and nothing is left to bill, so no credit note is due.
		full_return.reload()
		self.assertEqual(full_return.per_billed, 100)
		self.assertEqual(full_return.status, "Completed")
		self.assertRaises(frappe.ValidationError, make_sales_invoice, full_return.name)
		delivery_note.reload()
		self.assertEqual(delivery_note.per_billed, 0)
		self.assertEqual(delivery_note.status, "Return Issued")

	def test_full_return_of_delivery_made_from_invoice_is_not_settled(self):
		from erpnext.accounts.doctype.sales_invoice.mapper import make_delivery_note as make_dn_from_invoice
		from erpnext.stock.doctype.delivery_note.mapper import make_sales_return

		make_stock_entry(item_code="_Test Item", target="_Test Warehouse - _TC", qty=5, basic_rate=100)
		invoice = create_sales_invoice(qty=5, rate=500)
		delivery_note = make_dn_from_invoice(invoice.name)
		delivery_note.insert()
		delivery_note.submit()
		full_return = make_sales_return(delivery_note.name)
		full_return.submit()

		# The invoice billed the delivery, so the return needs a credit note.
		full_return.reload()
		self.assertEqual(full_return.per_billed, 0)
		self.assertEqual(make_sales_invoice(full_return.name).items[0].qty, -5)

	def test_full_return_of_delivery_billed_through_sales_order_is_not_settled(self):
		from erpnext.selling.doctype.sales_order.mapper import make_sales_invoice as make_si_from_so
		from erpnext.stock.doctype.delivery_note.mapper import make_sales_return

		so = make_sales_order(qty=10)
		make_si_from_so(so.name).submit()
		delivery_note = create_dn_against_so(so.name, delivered_qty=10)
		full_return = make_sales_return(delivery_note.name)
		full_return.submit()

		# The Sales Order invoice billed the delivery, so the return needs a credit note.
		full_return.reload()
		self.assertEqual(full_return.per_billed, 0)
		self.assertEqual(make_sales_invoice(full_return.name).items[0].qty, -10)

	def test_return_after_mixed_dn_and_so_billing_is_not_settled(self):
		from erpnext.selling.doctype.sales_order.mapper import make_sales_invoice as make_si_from_so
		from erpnext.stock.doctype.delivery_note.mapper import make_sales_return

		so = make_sales_order(qty=10)
		delivery_note = create_dn_against_so(so.name, delivered_qty=10)

		dn_invoice = make_sales_invoice(delivery_note.name)
		dn_invoice.items[0].qty = 8
		dn_invoice.submit()
		so_invoice = make_si_from_so(so.name)
		self.assertEqual(so_invoice.items[0].qty, 2)
		so_invoice.submit()

		# All 10 were billed, so the return needs a credit note for its full qty.
		sales_return = make_sales_return(delivery_note.name)
		sales_return.items[0].qty = -2
		sales_return.submit()
		self.assertEqual(sales_return.per_billed, 0)
		self.assertEqual(make_sales_invoice(sales_return.name).items[0].qty, -2)

	def test_return_deducted_on_sales_order_invoice_is_billed(self):
		from erpnext.selling.doctype.sales_order.mapper import make_sales_invoice as make_si_from_so
		from erpnext.stock.doctype.delivery_note.mapper import make_sales_return

		so = make_sales_order(qty=10)
		delivery_note = create_dn_against_so(so.name, delivered_qty=10)
		deducted_return = make_sales_return(delivery_note.name)
		deducted_return.items[0].qty = -2
		deducted_return.submit()

		so_invoice = make_si_from_so(so.name)
		self.assertEqual(so_invoice.items[0].qty, 8)
		so_invoice.submit()

		deducted_return.reload()
		self.assertEqual(deducted_return.per_billed, 100)
		self.assertRaises(frappe.ValidationError, make_sales_invoice, deducted_return.name)

	def test_return_settled_on_split_delivery_with_so_billing(self):
		from erpnext.selling.doctype.sales_order.mapper import make_sales_invoice as make_si_from_so
		from erpnext.stock.doctype.delivery_note.mapper import make_sales_return

		so = make_sales_order(qty=10)
		first_delivery = create_dn_against_so(so.name, delivered_qty=5)
		deducted_return = make_sales_return(first_delivery.name)
		deducted_return.items[0].qty = -2
		deducted_return.submit()
		dn_invoice = make_sales_invoice(first_delivery.name)
		self.assertEqual(dn_invoice.items[0].qty, 3)
		dn_invoice.submit()

		create_dn_against_so(so.name, delivered_qty=5)
		so_invoice = make_si_from_so(so.name)
		so_invoice.items[0].qty = 5
		so_invoice.submit()

		# Billing through the Sales Order covers the second delivery, not the deducted return.
		deducted_return.reload()
		self.assertEqual(deducted_return.per_billed, 100)
		self.assertRaises(frappe.ValidationError, make_sales_invoice, deducted_return.name)

	def test_return_settled_when_sales_order_is_also_billed_with_update_stock(self):
		from erpnext.selling.doctype.sales_order.mapper import make_sales_invoice as make_si_from_so
		from erpnext.stock.doctype.delivery_note.mapper import make_sales_return

		make_stock_entry(item_code="_Test Item", target="_Test Warehouse - _TC", qty=5, basic_rate=100)
		so = make_sales_order(qty=10)
		stock_invoice = make_si_from_so(so.name)
		stock_invoice.update_stock = 1
		stock_invoice.items[0].qty = 5
		stock_invoice.items[0].warehouse = "_Test Warehouse - _TC"
		stock_invoice.submit()

		delivery_note = create_dn_against_so(so.name, delivered_qty=5)
		deducted_return = make_sales_return(delivery_note.name)
		deducted_return.items[0].qty = -2
		deducted_return.submit()
		dn_invoice = make_sales_invoice(delivery_note.name)
		self.assertEqual(dn_invoice.items[0].qty, 3)
		dn_invoice.submit()

		# The invoice with stock update delivers its own qty, so it does not over-bill the row.
		deducted_return.reload()
		self.assertEqual(deducted_return.per_billed, 100)
		self.assertEqual(deducted_return.status, "Completed")
		self.assertRaises(frappe.ValidationError, make_sales_invoice, deducted_return.name)

	def test_return_stays_settled_when_sibling_delivery_has_unsettled_return(self):
		from erpnext.stock.doctype.delivery_note.mapper import make_sales_return

		so = make_sales_order(qty=10)
		first_delivery = create_dn_against_so(so.name, delivered_qty=5)
		deducted_return = make_sales_return(first_delivery.name)
		deducted_return.items[0].qty = -2
		deducted_return.submit()
		make_sales_invoice(first_delivery.name).submit()

		second_delivery = create_dn_against_so(so.name, delivered_qty=5)
		make_sales_invoice(second_delivery.name).submit()
		billed_return = make_sales_return(second_delivery.name)
		billed_return.items[0].qty = -2
		billed_return.submit()

		# Only the return after the full invoice needs a credit note.
		deducted_return.reload()
		self.assertEqual(deducted_return.per_billed, 100)
		self.assertRaises(frappe.ValidationError, make_sales_invoice, deducted_return.name)
		self.assertEqual(make_sales_invoice(billed_return.name).items[0].qty, -2)

	def test_return_settled_again_when_sibling_delivery_is_submitted(self):
		from erpnext.selling.doctype.sales_order.mapper import make_sales_invoice as make_si_from_so
		from erpnext.stock.doctype.delivery_note.mapper import make_sales_return

		so = make_sales_order(qty=10)
		first_delivery = create_dn_against_so(so.name, delivered_qty=5)
		deducted_return = make_sales_return(first_delivery.name)
		deducted_return.items[0].qty = -2
		deducted_return.submit()
		make_sales_invoice(first_delivery.name).submit()

		so_invoice = make_si_from_so(so.name)
		so_invoice.items[0].qty = 5
		so_invoice.submit()
		deducted_return.reload()
		self.assertEqual(deducted_return.per_billed, 0)

		# The second delivery takes up the Sales Order billing, so the return is settled again.
		create_dn_against_so(so.name, delivered_qty=5)
		deducted_return.reload()
		self.assertEqual(deducted_return.per_billed, 100)

	def test_overbilled_qty_is_shared_between_returns_of_sibling_deliveries(self):
		from erpnext.selling.doctype.sales_order.mapper import make_sales_invoice as make_si_from_so
		from erpnext.stock.doctype.delivery_note.mapper import make_sales_return

		so = make_sales_order(qty=10)
		so_invoice = make_si_from_so(so.name)
		so_invoice.items[0].qty = 2
		so_invoice.submit()

		returns = []
		for _i in range(2):
			delivery_note = create_dn_against_so(so.name, delivered_qty=5)
			sales_return = make_sales_return(delivery_note.name)
			sales_return.items[0].qty = -2
			sales_return.submit()
			returns.append(sales_return)
			dn_invoice = make_sales_invoice(delivery_note.name)
			self.assertEqual(dn_invoice.items[0].qty, 3)
			dn_invoice.submit()

		# Billed 8 for a net delivery of 6: the 2 over-billed through the Sales Order cover the
		# first return, so only that one needs a credit note.
		first_return, second_return = returns
		first_return.reload()
		self.assertEqual(first_return.per_billed, 0)
		self.assertEqual(make_sales_invoice(first_return.name).items[0].qty, -2)
		second_return.reload()
		self.assertEqual(second_return.per_billed, 100)
		self.assertRaises(frappe.ValidationError, make_sales_invoice, second_return.name)

	def test_return_in_another_unit_settled_when_sales_order_billing_goes_to_next_delivery(self):
		from erpnext.selling.doctype.sales_order.mapper import make_sales_invoice as make_si_from_so
		from erpnext.stock.doctype.delivery_note.mapper import make_sales_return

		item = make_item(
			properties={
				"is_stock_item": 1,
				"stock_uom": "Nos",
				"uoms": [{"uom": "Box", "conversion_factor": 10}],
			}
		).name
		so = make_sales_order(item_code=item, qty=10, rate=1000, uom="Box")
		so_invoice = make_si_from_so(so.name)
		so_invoice.items[0].qty = 3
		so_invoice.submit()

		delivery_note = create_dn_against_so(so.name, delivered_qty=5)
		deducted_return = make_sales_return(delivery_note.name)
		deducted_return.items[0].update({"uom": "Nos", "conversion_factor": 1, "qty": -10, "rate": 100})
		deducted_return.submit()
		make_sales_invoice(delivery_note.name).submit()
		create_dn_against_so(so.name, delivered_qty=5)

		# Billed 7 boxes for a net delivery of 9: nothing is over-billed, whatever the unit of the return.
		deducted_return.reload()
		self.assertEqual(deducted_return.per_billed, 100)
		self.assertRaises(frappe.ValidationError, make_sales_invoice, deducted_return.name)

	def test_credit_note_for_a_return_in_another_unit(self):
		from erpnext.stock.doctype.delivery_note.mapper import make_sales_return

		item = make_item(
			properties={
				"is_stock_item": 1,
				"stock_uom": "Nos",
				"uoms": [{"uom": "Box", "conversion_factor": 10}],
			}
		).name
		make_stock_entry(item_code=item, target="_Test Warehouse - _TC", qty=10, basic_rate=100)
		delivery_note = create_delivery_note(item_code=item, qty=1, rate=1000, do_not_submit=True)
		delivery_note.items[0].update({"uom": "Box", "conversion_factor": 10})
		delivery_note.submit()
		make_sales_invoice(delivery_note.name).submit()

		sales_return = make_sales_return(delivery_note.name)
		sales_return.items[0].update({"uom": "Nos", "conversion_factor": 1, "qty": -10, "rate": 100})
		sales_return.issue_credit_note = 1
		sales_return.submit()

		credited_qty = frappe.db.get_value(
			"Sales Invoice Item", {"dn_detail": sales_return.items[0].name, "docstatus": 1}, "qty"
		)
		self.assertEqual(credited_qty, -10)

	def test_credit_note_for_a_return_row_without_its_delivery_row(self):
		from erpnext.stock.doctype.delivery_note.mapper import make_sales_return

		make_stock_entry(item_code="_Test Item", target="_Test Warehouse - _TC", qty=10, basic_rate=100)
		delivery_note = create_delivery_note(qty=5, rate=500)
		make_sales_invoice(delivery_note.name).submit()

		sales_return = make_sales_return(delivery_note.name)
		sales_return.items[0].update({"qty": -2, "dn_detail": None})
		sales_return.issue_credit_note = 1
		sales_return.submit()

		credited_qty = frappe.db.get_value(
			"Sales Invoice Item", {"dn_detail": sales_return.items[0].name, "docstatus": 1}, "qty"
		)
		self.assertEqual(credited_qty, -2)

	@ERPNextTestSuite.change_settings("Selling Settings", {"allow_multiple_items": 1})
	def test_linked_return_row_keeps_its_credit_before_unlinked_rows(self):
		from erpnext.stock.doctype.delivery_note.mapper import make_sales_return

		make_stock_entry(item_code="_Test Item", target="_Test Warehouse - _TC", qty=10, basic_rate=100)
		delivery_note = create_delivery_note(qty=5, rate=500, do_not_submit=True)
		delivery_note.append("items", delivery_note.items[0].as_dict().copy().update({"name": None}))
		delivery_note.submit()
		make_sales_invoice(delivery_note.name).submit()

		sales_return = make_sales_return(delivery_note.name)
		sales_return.items[0].update({"qty": -5, "dn_detail": None})
		sales_return.items[1].update({"qty": -5, "dn_detail": delivery_note.items[0].name})
		sales_return.issue_credit_note = 1
		sales_return.submit()

		credited_qty = sum(
			frappe.get_all(
				"Sales Invoice Item",
				filters={"dn_detail": ("in", [d.name for d in sales_return.items]), "docstatus": 1},
				pluck="qty",
			)
		)
		self.assertEqual(credited_qty, -10)

	def test_unlinked_returns_are_not_credited_twice(self):
		from erpnext.stock.doctype.delivery_note.mapper import make_sales_return

		make_stock_entry(item_code="_Test Item", target="_Test Warehouse - _TC", qty=10, basic_rate=100)
		delivery_note = create_delivery_note(qty=5, rate=500)
		invoice = make_sales_invoice(delivery_note.name)
		invoice.items[0].qty = 2
		invoice.submit()

		credited = []
		for _i in range(2):
			sales_return = make_sales_return(delivery_note.name)
			sales_return.items[0].update({"qty": -2, "dn_detail": None})
			sales_return.issue_credit_note = 1
			sales_return.submit()
			credited.append(
				frappe.db.get_value(
					"Sales Invoice Item", {"dn_detail": sales_return.items[0].name, "docstatus": 1}, "qty"
				)
			)

		self.assertEqual(credited, [-2, None])

	def make_two_row_delivery_note_billed(self, billed_qty):
		make_stock_entry(item_code="_Test Item", target="_Test Warehouse - _TC", qty=10, basic_rate=100)
		delivery_note = create_delivery_note(qty=5, rate=500, do_not_submit=True)
		delivery_note.append("items", delivery_note.items[0].as_dict().copy().update({"name": None}))
		delivery_note.submit()
		invoice = make_sales_invoice(delivery_note.name)
		for row in invoice.items:
			row.qty = billed_qty
		invoice.submit()
		return delivery_note

	def make_credited_return(self, delivery_note, qty, dn_detail):
		from erpnext.stock.doctype.delivery_note.mapper import make_sales_return

		sales_return = make_sales_return(delivery_note.name)
		sales_return.items = sales_return.items[:1]
		sales_return.items[0].update({"qty": qty, "dn_detail": dn_detail})
		sales_return.issue_credit_note = 1
		sales_return.submit()
		return frappe.db.get_value(
			"Sales Invoice Item", {"dn_detail": sales_return.items[0].name, "docstatus": 1}, "qty"
		)

	@ERPNextTestSuite.change_settings("Selling Settings", {"allow_multiple_items": 1})
	def test_returns_linked_to_different_rows_are_both_credited(self):
		delivery_note = self.make_two_row_delivery_note_billed(5)

		first = self.make_credited_return(delivery_note, -5, delivery_note.items[0].name)
		second = self.make_credited_return(delivery_note, -5, delivery_note.items[1].name)

		self.assertEqual([first, second], [-5, -5])

	@ERPNextTestSuite.change_settings("Selling Settings", {"allow_multiple_items": 1})
	def test_linked_and_unlinked_credits_stay_within_billed_qty(self):
		delivery_note = self.make_two_row_delivery_note_billed(2)

		credited = [
			self.make_credited_return(delivery_note, -2, delivery_note.items[0].name),
			self.make_credited_return(delivery_note, -2, None),
			self.make_credited_return(delivery_note, -2, None),
		]

		self.assertEqual(credited, [-2, -2, None])

	def test_credit_note_after_a_reduced_rate_invoice(self):
		from erpnext.stock.doctype.delivery_note.mapper import make_sales_return

		make_stock_entry(item_code="_Test Item", target="_Test Warehouse - _TC", qty=10, basic_rate=100)
		delivery_note = create_delivery_note(qty=5, rate=500)
		invoice = make_sales_invoice(delivery_note.name)
		invoice.items[0].update({"qty": 2, "rate": 400})
		invoice.insert()
		invoice.submit()

		billed_return = make_sales_return(delivery_note.name)
		billed_return.items[0].qty = -2
		billed_return.issue_credit_note = 1
		billed_return.submit()

		credited_qty = frappe.db.get_value(
			"Sales Invoice Item", {"dn_detail": billed_return.items[0].name, "docstatus": 1}, "qty"
		)
		self.assertEqual(credited_qty, -2)

	def test_return_credit_keeps_billing_when_invoice_credit_does_not_update_it(self):
		from erpnext.controllers.sales_and_purchase_return import make_return_doc
		from erpnext.stock.doctype.delivery_note.mapper import make_sales_return

		make_stock_entry(item_code="_Test Item", target="_Test Warehouse - _TC", qty=10, basic_rate=100)
		delivery_note = create_delivery_note(qty=5, rate=500)
		invoice = make_sales_invoice(delivery_note.name)
		invoice.items[0].rate = 400
		invoice.insert()
		invoice.submit()

		invoice_credit = make_return_doc("Sales Invoice", invoice.name)
		invoice_credit.items[0].qty = -2
		invoice_credit.update_billed_amount_in_delivery_note = 0
		invoice_credit.insert()
		invoice_credit.submit()

		goods_return = make_sales_return(delivery_note.name)
		goods_return.issue_credit_note = 1
		goods_return.submit()

		credited_qty = frappe.db.get_value(
			"Sales Invoice Item", {"dn_detail": goods_return.items[0].name, "docstatus": 1}, "qty"
		)
		self.assertEqual(credited_qty, -5)

	def test_invoice_credit_in_another_unit_counts_in_the_delivery_unit(self):
		from erpnext.controllers.sales_and_purchase_return import make_return_doc
		from erpnext.stock.doctype.delivery_note.mapper import make_sales_return
		from erpnext.stock.doctype.item.test_item import make_item

		item = make_item(
			properties={"is_stock_item": 1, "uoms": [{"uom": "Box", "conversion_factor": 10}]}
		).name
		make_stock_entry(item_code=item, target="_Test Warehouse - _TC", qty=50, basic_rate=10)
		delivery_note = create_delivery_note(item_code=item, qty=50, rate=50)
		invoice = make_sales_invoice(delivery_note.name)
		invoice.insert()
		invoice.submit()

		invoice_credit = make_return_doc("Sales Invoice", invoice.name)
		invoice_credit.items[0].update({"uom": "Box", "conversion_factor": 10, "qty": -1, "rate": 50})
		invoice_credit.update_billed_amount_in_delivery_note = 1
		invoice_credit.insert()
		invoice_credit.submit()

		goods_return = make_sales_return(delivery_note.name)
		goods_return.issue_credit_note = 1
		goods_return.submit()

		credited_qty = frappe.db.get_value(
			"Sales Invoice Item", {"dn_detail": goods_return.items[0].name, "docstatus": 1}, "qty"
		)
		self.assertEqual(credited_qty, -40)

	def test_return_credit_leaves_out_credits_made_from_the_invoice(self):
		from erpnext.controllers.sales_and_purchase_return import make_return_doc
		from erpnext.stock.doctype.delivery_note.mapper import make_sales_return

		make_stock_entry(item_code="_Test Item", target="_Test Warehouse - _TC", qty=10, basic_rate=100)
		delivery_note = create_delivery_note(qty=5, rate=500)
		invoice = make_sales_invoice(delivery_note.name)
		invoice.items[0].qty = 3
		invoice.insert()
		invoice.submit()
		make_return_doc("Sales Invoice", invoice.name).submit()

		goods_return = make_sales_return(delivery_note.name)
		goods_return.items[0].qty = -3
		goods_return.issue_credit_note = 1
		goods_return.submit()

		self.assertFalse(
			frappe.db.exists("Sales Invoice Item", {"dn_detail": goods_return.items[0].name, "docstatus": 1})
		)

	def test_return_credit_includes_sales_order_billing(self):
		from erpnext.selling.doctype.sales_order.mapper import make_delivery_note
		from erpnext.selling.doctype.sales_order.mapper import make_sales_invoice as make_invoice_from_order
		from erpnext.selling.doctype.sales_order.test_sales_order import make_sales_order
		from erpnext.stock.doctype.delivery_note.mapper import make_sales_return

		make_stock_entry(item_code="_Test Item", target="_Test Warehouse - _TC", qty=10, basic_rate=100)
		sales_order = make_sales_order(item_code="_Test Item", qty=5, rate=500)
		delivery_note = make_delivery_note(sales_order.name)
		delivery_note.submit()

		invoice = make_sales_invoice(delivery_note.name)
		invoice.items[0].qty = 2
		invoice.insert()
		invoice.submit()
		order_invoice = make_invoice_from_order(sales_order.name)
		order_invoice.items[0].qty = 3
		order_invoice.insert()
		order_invoice.submit()

		goods_return = make_sales_return(delivery_note.name)
		goods_return.items[0].qty = -5
		goods_return.issue_credit_note = 1
		goods_return.submit()

		credited_qty = frappe.db.get_value(
			"Sales Invoice Item", {"dn_detail": goods_return.items[0].name, "docstatus": 1}, "qty"
		)
		self.assertEqual(credited_qty, -5)

	def assert_return_is_settled(self, sales_return):
		sales_return.reload()
		self.assertEqual(sales_return.per_billed, 100)
		self.assertRaises(frappe.ValidationError, make_sales_invoice, sales_return.name)

	def make_box_item(self):
		return make_item(
			properties={
				"is_stock_item": 1,
				"stock_uom": "Nos",
				"uoms": [{"uom": "Box", "conversion_factor": 10}],
			}
		).name

	@ERPNextTestSuite.change_settings("Stock Settings", {"allow_negative_stock": 1})
	def test_credit_one_piece_of_returned_box(self):
		from erpnext.stock.doctype.delivery_note.mapper import make_sales_return
		from erpnext.stock.doctype.delivery_note.services.billing_status import get_creditable_stock_qty

		item = make_item(
			properties={
				"is_stock_item": 1,
				"stock_uom": "Nos",
				"uoms": [{"uom": "Box", "conversion_factor": 3}],
			}
		).name
		delivery = create_delivery_note(item_code=item, qty=9, rate=100)
		invoice = make_sales_invoice(delivery.name)
		invoice.items[0].qty = 1
		invoice.submit()

		sales_return = make_sales_return(delivery.name)
		sales_return.items[0].update({"qty": -1, "uom": "Box", "conversion_factor": 3, "rate": 300})
		sales_return.submit()
		self.assertEqual(get_creditable_stock_qty(sales_return)[sales_return.items[0].name], 1)
		credit = make_sales_invoice(sales_return.name)
		credit.items[0].update({"qty": -1, "uom": "Nos", "conversion_factor": 1, "rate": 100})
		credit.submit()

	def test_credit_full_return_of_fractional_qty_billed_on_sales_order(self):
		"""The billed amount is rounded: 1.4 Kg at 0.33 is 0.46, but all 1.4 Kg were billed."""
		from erpnext.selling.doctype.sales_order.mapper import make_sales_invoice as make_si_from_so
		from erpnext.stock.doctype.delivery_note.mapper import make_sales_return

		item = make_item(properties={"is_stock_item": 1, "stock_uom": "Kg"}).name
		so = make_sales_order(item_code=item, qty=1.4, rate=0.33)
		delivery = create_dn_against_so(so.name, delivered_qty=1.4)
		make_si_from_so(so.name).submit()
		self.assertEqual(delivery.items[0].amount, 0.46)

		sales_return = make_sales_return(delivery.name)
		sales_return.submit()

		credit = make_sales_invoice(sales_return.name)
		self.assertEqual(credit.items[0].qty, -1.4)
		credit.submit()

	def test_credit_validation_batches_returns(self):
		from frappe.tests import IntegrationTestCase

		from erpnext.stock.doctype.delivery_note.mapper import make_sales_return
		from erpnext.stock.doctype.delivery_note.services.billing_status import validate_credit_of_returns

		make_stock_entry(item_code="_Test Item", target="_Test Warehouse - _TC", qty=10, basic_rate=100)
		delivery = create_delivery_note(qty=10, rate=500)
		make_sales_invoice(delivery.name).submit()
		credit = None
		for _ in range(4):
			sales_return = make_sales_return(delivery.name)
			sales_return.items[0].qty = -1
			sales_return.submit()
			credit = make_sales_invoice(sales_return.name, credit)

		self.assertEqual(len(credit.items), 4)
		with IntegrationTestCase.assertQueryCount(self, 12):
			validate_credit_of_returns(credit)

	def test_returns_share_invoiced_qty_on_one_credit_note(self):
		from erpnext.stock.doctype.delivery_note.mapper import make_sales_return

		make_stock_entry(item_code="_Test Item", target="_Test Warehouse - _TC", qty=10, basic_rate=100)
		delivery = create_delivery_note(qty=10, rate=500)
		invoice = make_sales_invoice(delivery.name)
		invoice.items[0].qty = 2
		invoice.submit()
		first = make_sales_return(delivery.name)
		first.items[0].qty = -2
		first.submit()
		second = make_sales_return(delivery.name)
		second.items[0].qty = -2
		second.submit()

		credit = make_sales_invoice(first.name)
		credit = make_sales_invoice(second.name, credit)
		self.assertEqual([row.qty for row in credit.items], [-2])
		credit.items[0].qty = -1
		credit = make_sales_invoice(second.name, credit)
		self.assertEqual([row.qty for row in credit.items], [-1, -1])
		for row in credit.items:
			row.qty = -2
		with self.assertRaisesRegex(frappe.ValidationError, "can still be credited"):
			credit.submit()

	def test_draft_credit_note_is_rejected_after_invoice_deducts_the_return(self):
		"""A draft credit note of a return cannot be submitted after a later invoice deducted the return."""
		from erpnext.stock.doctype.delivery_note.mapper import make_sales_return

		make_stock_entry(item_code="_Test Item", target="_Test Warehouse - _TC", qty=10, basic_rate=100)
		delivery_note = create_delivery_note(qty=10, rate=500)
		invoice = make_sales_invoice(delivery_note.name)
		invoice.items[0].qty = 4
		invoice.submit()

		sales_return = make_sales_return(delivery_note.name)
		sales_return.items[0].qty = -2
		sales_return.submit()
		credit_note = make_sales_invoice(sales_return.name)
		self.assertEqual(credit_note.items[0].qty, -2)
		credit_note.insert()

		remaining_invoice = make_sales_invoice(delivery_note.name)
		self.assertEqual(remaining_invoice.items[0].qty, 4)
		remaining_invoice.submit()
		sales_return.reload()
		self.assertEqual(sales_return.per_billed, 100)

		# The second invoice already deducted both returned units.
		credit_note.reload()
		self.assertRaises(frappe.ValidationError, credit_note.submit)

	def test_return_after_credited_return_is_not_credited_again(self):
		"""A later return is settled by the invoice and needs no credit after an earlier return was credited."""
		from erpnext.stock.doctype.delivery_note.mapper import make_sales_return

		make_stock_entry(item_code="_Test Item", target="_Test Warehouse - _TC", qty=10, basic_rate=100)
		delivery_note = create_delivery_note(qty=10, rate=500)
		invoice = make_sales_invoice(delivery_note.name)
		invoice.items[0].qty = 8
		invoice.submit()

		credited_return = make_sales_return(delivery_note.name)
		credited_return.items[0].qty = -1
		credited_return.issue_credit_note = 1
		credited_return.submit()
		self.assertEqual(
			frappe.db.get_value("Sales Invoice Item", {"dn_detail": credited_return.items[0].name}, "qty"), -1
		)

		# The customer keeps 7 and is billed for 7.
		later_return = make_sales_return(delivery_note.name)
		later_return.items[0].qty = -2
		later_return.issue_credit_note = 1
		later_return.submit()
		self.assertFalse(frappe.db.exists("Sales Invoice Item", {"dn_detail": later_return.items[0].name}))
		self.assert_return_is_settled(later_return)

	def test_return_in_boxes_deducted_on_sales_order_invoice_is_settled(self):
		"""A return in boxes is settled when the Sales Order invoice deducts it."""
		from erpnext.selling.doctype.sales_order.mapper import make_sales_invoice as make_si_from_so
		from erpnext.stock.doctype.delivery_note.mapper import make_sales_return

		item = self.make_box_item()
		so = make_sales_order(item_code=item, qty=5, rate=1000, uom="Box")
		delivery_note = create_dn_against_so(so.name, delivered_qty=5)
		sales_return = make_sales_return(delivery_note.name)
		sales_return.items[0].qty = -1
		sales_return.submit()

		so_invoice = make_si_from_so(so.name)
		self.assertEqual(so_invoice.items[0].qty, 4)
		so_invoice.submit()

		self.assert_return_is_settled(sales_return)

	@ERPNextTestSuite.change_settings("Stock Settings", {"allow_negative_stock": 1})
	def test_invoice_credit_in_pieces_covers_return_in_boxes(self):
		"""An invoice credit in pieces covers a return of the same qty in boxes."""
		from erpnext.controllers.sales_and_purchase_return import make_return_doc
		from erpnext.stock.doctype.delivery_note.mapper import make_sales_return

		item = self.make_box_item()
		delivery_note = create_delivery_note(item_code=item, qty=10, rate=1000, do_not_submit=True)
		delivery_note.items[0].update({"uom": "Box", "conversion_factor": 10})
		delivery_note.submit()
		invoice = make_sales_invoice(delivery_note.name)
		invoice.submit()

		invoice_credit = make_return_doc("Sales Invoice", invoice.name)
		invoice_credit.items[0].update({"uom": "Nos", "conversion_factor": 1, "qty": -10, "rate": 100})
		invoice_credit.update_billed_amount_in_delivery_note = 1
		invoice_credit.submit()

		sales_return = make_sales_return(delivery_note.name)
		sales_return.items[0].qty = -1
		sales_return.issue_credit_note = 1
		sales_return.submit()

		self.assertFalse(frappe.db.exists("Sales Invoice Item", {"dn_detail": sales_return.items[0].name}))
		self.assert_return_is_settled(sales_return)

	def test_return_after_sales_order_invoice_credit_is_settled(self):
		"""A Sales Order invoice credit that updates the order billing covers a later return."""
		from erpnext.controllers.sales_and_purchase_return import make_return_doc
		from erpnext.selling.doctype.sales_order.mapper import make_sales_invoice as make_si_from_so
		from erpnext.stock.doctype.delivery_note.mapper import make_sales_return

		so = make_sales_order(qty=10)
		delivery_note = create_dn_against_so(so.name, delivered_qty=10)
		so_invoice = make_si_from_so(so.name)
		so_invoice.items[0].qty = 8
		so_invoice.submit()

		invoice_credit = make_return_doc("Sales Invoice", so_invoice.name)
		invoice_credit.items[0].qty = -2
		invoice_credit.update_billed_amount_in_sales_order = 1
		invoice_credit.update_billed_amount_in_delivery_note = 1
		invoice_credit.submit()

		# Net billing and net delivery are both 6.
		sales_return = make_sales_return(delivery_note.name)
		sales_return.items[0].qty = -4
		sales_return.issue_credit_note = 1
		sales_return.submit()

		self.assertFalse(frappe.db.exists("Sales Invoice Item", {"dn_detail": sales_return.items[0].name}))
		self.assert_return_is_settled(sales_return)

	def test_invoice_credit_stays_with_its_delivery(self):
		from erpnext.accounts.doctype.sales_invoice.mapper import make_delivery_note as make_dn_from_invoice
		from erpnext.controllers.sales_and_purchase_return import make_return_doc
		from erpnext.selling.doctype.sales_order.mapper import make_sales_invoice as make_si_from_so
		from erpnext.stock.doctype.delivery_note.mapper import make_sales_return
		from erpnext.stock.doctype.delivery_note.services.billing_status import get_invoiced_qty_based_on_so

		so = make_sales_order(qty=10)
		invoice = make_si_from_so(so.name)
		invoice.items[0].qty = 5
		invoice.submit()
		first = create_dn_against_so(so.name, delivered_qty=5)
		second = make_dn_from_invoice(invoice.name)
		second.submit()
		make_si_from_so(so.name).submit()

		credit = make_return_doc("Sales Invoice", invoice.name)
		credit.items[0].qty = -2
		credit.update_billed_amount_in_sales_order = 1
		credit.update_billed_amount_in_delivery_note = 1
		credit.submit()
		first.reload()
		second.reload()
		self.assertEqual(first.per_billed, 100)
		self.assertEqual(second.per_billed, 60)
		qty = get_invoiced_qty_based_on_so({so.items[0].name})
		self.assertEqual(qty, {first.items[0].name: 5, second.items[0].name: 3})

		sales_return = make_sales_return(second.name)
		sales_return.items[0].qty = -2
		sales_return.submit()
		self.assert_return_is_settled(sales_return)

	def test_sales_order_invoice_of_another_delivery_does_not_settle_return(self):
		"""A Sales Order invoice that made a later delivery does not bill or settle an earlier delivery."""
		from erpnext.accounts.doctype.sales_invoice.mapper import make_delivery_note as make_dn_from_invoice
		from erpnext.selling.doctype.sales_order.mapper import make_sales_invoice as make_si_from_so
		from erpnext.stock.doctype.delivery_note.mapper import make_sales_return

		so = make_sales_order(qty=10)
		so_invoice = make_si_from_so(so.name)
		so_invoice.items[0].qty = 5
		so_invoice.submit()

		first_delivery = create_dn_against_so(so.name, delivered_qty=5)
		second_delivery = make_dn_from_invoice(so_invoice.name)
		second_delivery.insert()
		second_delivery.submit()

		sales_return = make_sales_return(first_delivery.name)
		sales_return.items[0].qty = -2
		sales_return.submit()

		# The invoice belongs to the second delivery, so the first one is not billed yet.
		sales_return.reload()
		self.assertEqual(sales_return.per_billed, 0)
		first_delivery.reload()
		self.assertEqual(first_delivery.per_billed, 0)
		self.assertEqual(make_sales_invoice(first_delivery.name).items[0].qty, 3)

	def test_sales_order_invoice_covers_delivery_from_invoice_and_from_order(self):
		"""An invoice that made a partial delivery still bills its rest for a delivery from the order."""
		from erpnext.accounts.doctype.sales_invoice.mapper import make_delivery_note as make_dn_from_invoice
		from erpnext.selling.doctype.sales_order.mapper import make_sales_invoice as make_si_from_so

		so = make_sales_order(qty=10)
		so_invoice = make_si_from_so(so.name)
		so_invoice.submit()

		first_delivery = make_dn_from_invoice(so_invoice.name)
		first_delivery.items[0].qty = 5
		first_delivery.insert()
		first_delivery.submit()
		second_delivery = create_dn_against_so(so.name, delivered_qty=5)

		for delivery in (first_delivery, second_delivery):
			delivery.reload()
			self.assertEqual(delivery.per_billed, 100)
			self.assertEqual(delivery.items[0].billed_amt, delivery.items[0].amount)

	def test_return_of_delivery_from_invoice_stays_with_its_invoice(self):
		"""An uncredited return of a delivery made from an invoice does not free billing for other deliveries."""
		from erpnext.accounts.doctype.sales_invoice.mapper import make_delivery_note as make_dn_from_invoice
		from erpnext.selling.doctype.sales_order.mapper import make_sales_invoice as make_si_from_so
		from erpnext.stock.doctype.delivery_note.mapper import make_sales_return
		from erpnext.stock.doctype.delivery_note.services.billing_status import get_invoiced_qty_based_on_so

		so = make_sales_order(qty=10)
		first_invoice = make_si_from_so(so.name)
		first_invoice.items[0].qty = 5
		first_invoice.submit()
		first_delivery = make_dn_from_invoice(first_invoice.name)
		first_delivery.insert()
		first_delivery.submit()

		second_delivery = create_dn_against_so(so.name, delivered_qty=5)
		second_invoice = make_si_from_so(so.name)
		second_invoice.items[0].qty = 2
		second_invoice.submit()

		first_return = make_sales_return(first_delivery.name)
		first_return.items[0].qty = -2
		first_return.submit()
		second_return = make_sales_return(second_delivery.name)
		second_return.items[0].qty = -2
		second_return.submit()

		# The first invoice billed the 2 units returned from the first delivery: credit them.
		self.assertEqual(make_sales_invoice(first_return.name).items[0].qty, -2)
		# The second delivery keeps 3 and is billed for 2.
		billed_qty = get_invoiced_qty_based_on_so([so.items[0].name])
		self.assertEqual(billed_qty[second_delivery.items[0].name], 2)

	def test_settled_return_of_free_items_leaves_billing_selector(self):
		"""A zero-value return that the invoice settled is not offered for billing."""
		from erpnext.controllers.queries import get_delivery_notes_to_be_billed
		from erpnext.stock.doctype.delivery_note.mapper import make_sales_return

		make_stock_entry(item_code="_Test Item", target="_Test Warehouse - _TC", qty=10, basic_rate=100)
		delivery_note = create_delivery_note(qty=10, rate=0)
		sales_return = make_sales_return(delivery_note.name)
		sales_return.items[0].qty = -2
		sales_return.submit()

		invoice = make_sales_invoice(delivery_note.name)
		self.assertEqual(invoice.items[0].qty, 8)
		invoice.submit()

		self.assert_return_is_settled(sales_return)
		to_bill = get_delivery_notes_to_be_billed(
			"Delivery Note", sales_return.name, "name", 0, 20, {"is_return": 1}
		)
		self.assertFalse(to_bill)

	def test_sibling_returns_share_settlement_reads(self):
		"""Refreshing unchanged returns shares settlement queries and writes nothing."""
		from frappe.tests import IntegrationTestCase

		from erpnext.stock.doctype.delivery_note.mapper import make_sales_return
		from erpnext.stock.doctype.delivery_note.services.billing_status import (
			update_billing_percentage_of_returns,
		)

		so = make_sales_order(qty=50)
		deliveries = []
		returns = []
		for _ in range(4):
			delivery = create_dn_against_so(so.name, delivered_qty=5)
			deliveries.append(delivery.name)
			sales_return = make_sales_return(delivery.name)
			sales_return.items[0].qty = -1
			sales_return.submit()
			returns.append(sales_return.name)

		invoice = make_sales_invoice(deliveries[0])
		self.assertEqual(invoice.items[0].qty, 4)
		invoice.submit()

		def return_statuses():
			return {
				row.name: (row.per_billed, row.status, row.modified)
				for row in frappe.get_all(
					"Delivery Note",
					filters={"name": ("in", returns)},
					fields=["name", "per_billed", "status", "modified"],
				)
			}

		before = return_statuses()
		self.assertEqual(before[returns[0]][:2], (100, "Completed"))
		for name in returns[1:]:
			self.assertEqual(before[name][:2], (0, "Return"))

		# Allow shared settlement reads plus, per return, one load of the parent and its
		# items and two billing queries. The status rules must not load other child tables.
		with (
			IntegrationTestCase.assertQueryCount(self, 10 + 4 * len(returns)),
			IntegrationTestCase.assertQueryCount(self, 0, query_type=("update",)),
		):
			update_billing_percentage_of_returns(set(deliveries), already_updated=set())

		self.assertEqual(return_statuses(), before)

		invoice.reload()
		invoice.cancel()
		after_cancel = return_statuses()
		for name in returns:
			self.assertEqual(after_cancel[name][:2], (0, "Return"))

	def test_inter_company_receipt_converts_returned_stock_qty(self):
		from erpnext.stock.doctype.delivery_note.mapper import (
			make_inter_company_purchase_receipt,
			make_sales_return,
		)
		from erpnext.stock.doctype.purchase_receipt.test_purchase_receipt import (
			make_purchase_receipt,
		)

		company = "_Test Company with perpetual inventory"
		receipt = make_purchase_receipt(warehouse="Stores - TCP1", company=company, qty=50)
		delivery_note = create_delivery_note(
			item_code=receipt.items[0].item_code,
			company=company,
			customer="_Test Internal Customer 2",
			cost_center="Main - TCP1",
			expense_account="Cost of Goods Sold - TCP1",
			qty=5,
			rate=500,
			warehouse="Stores - TCP1",
			target_warehouse="Work In Progress - TCP1",
			do_not_submit=True,
		)
		delivery_note.items[0].update({"uom": "_Test UOM 1", "conversion_factor": 10})
		delivery_note.submit()

		sales_return = make_sales_return(delivery_note.name)
		sales_return.items[0].update({"qty": -1, "target_warehouse": "Work In Progress - TCP1"})
		sales_return.insert()
		frappe.get_doc("Delivery Note", sales_return.name).submit()

		self.assertEqual(make_inter_company_purchase_receipt(delivery_note.name).items[0].qty, 4)

	def test_inter_company_receipt_excludes_returned_qty(self):
		from erpnext.stock.doctype.delivery_note.mapper import (
			make_inter_company_purchase_receipt,
			make_sales_return,
		)
		from erpnext.stock.doctype.purchase_receipt.test_purchase_receipt import (
			make_purchase_receipt,
		)

		company = "_Test Company with perpetual inventory"
		receipt = make_purchase_receipt(warehouse="Stores - TCP1", company=company, qty=10)
		kwargs = {
			"item_code": receipt.items[0].item_code,
			"company": company,
			"customer": "_Test Internal Customer 2",
			"cost_center": "Main - TCP1",
			"expense_account": "Cost of Goods Sold - TCP1",
			"rate": 500,
			"warehouse": "Stores - TCP1",
			"target_warehouse": "Work In Progress - TCP1",
		}
		delivery_note = create_delivery_note(qty=10, **kwargs)
		sales_return = make_sales_return(delivery_note.name)
		sales_return.items[0].update({"qty": -4, "target_warehouse": "Work In Progress - TCP1"})
		sales_return.insert()
		frappe.get_doc("Delivery Note", sales_return.name).submit()

		inter_company_receipt = make_inter_company_purchase_receipt(delivery_note.name)
		self.assertEqual(inter_company_receipt.items[0].qty, 6)

		inter_company_receipt.items[0].update(
			{"qty": 10, "from_warehouse": "Work In Progress - TCP1", "warehouse": "Stores - TCP1"}
		)
		self.assertRaises(frappe.ValidationError, inter_company_receipt.submit)

	def test_inter_company_receipt_receives_bundle_components(self):
		from erpnext.stock.doctype.delivery_note.mapper import make_inter_company_purchase_receipt
		from erpnext.stock.doctype.purchase_receipt.test_purchase_receipt import (
			make_purchase_receipt,
		)

		company = "_Test Company with perpetual inventory"
		transit_warehouse = "Work In Progress - TCP1"
		component = make_item(properties={"is_stock_item": 1}).name
		bundle_item = make_item(properties={"is_stock_item": 0}).name
		make_product_bundle(bundle_item, [component], qty=2)
		make_purchase_receipt(item_code=component, warehouse="Stores - TCP1", company=company, qty=10)

		delivery_note = create_delivery_note(
			item_code=bundle_item,
			company=company,
			customer="_Test Internal Customer 2",
			cost_center="Main - TCP1",
			expense_account="Cost of Goods Sold - TCP1",
			qty=3,
			rate=500,
			warehouse="Stores - TCP1",
			target_warehouse=transit_warehouse,
		)

		receipt = make_inter_company_purchase_receipt(delivery_note.name)
		self.assertEqual([(row.item_code, row.qty) for row in receipt.items], [(component, 6)])
		receipt.items[0].warehouse = "Stores - TCP1"
		receipt.submit()

		self.assertEqual(
			flt(
				frappe.db.get_value(
					"Inventory Level", {"item_code": component, "warehouse": transit_warehouse}, "actual_qty"
				)
			),
			0,
		)
		self.assertEqual(
			frappe.db.get_value("Packed Item", delivery_note.packed_items[0].name, "received_qty"), 6
		)
		self.assertRaises(frappe.ValidationError, make_inter_company_purchase_receipt, delivery_note.name)

		from erpnext.controllers.sales_and_purchase_return import make_return_doc

		receipt_return = make_return_doc("Purchase Receipt", receipt.name)
		receipt_return.submit()
		self.assertEqual(
			frappe.db.get_value("Packed Item", delivery_note.packed_items[0].name, "received_qty"), 0
		)
		self.assertEqual(
			[row.qty for row in make_inter_company_purchase_receipt(delivery_note.name).items], [6]
		)

	def test_inter_company_receipt_return_reopens_delivery_note_row(self):
		from erpnext.controllers.sales_and_purchase_return import make_return_doc
		from erpnext.stock.doctype.delivery_note.mapper import make_inter_company_purchase_receipt
		from erpnext.stock.doctype.purchase_receipt.test_purchase_receipt import (
			make_purchase_receipt,
		)

		company = "_Test Company with perpetual inventory"
		transit_warehouse = "Work In Progress - TCP1"
		item = make_item(properties={"is_stock_item": 1}).name
		make_purchase_receipt(item_code=item, warehouse="Stores - TCP1", company=company, qty=10)
		delivery_note = create_delivery_note(
			item_code=item,
			company=company,
			customer="_Test Internal Customer 2",
			cost_center="Main - TCP1",
			expense_account="Cost of Goods Sold - TCP1",
			qty=10,
			rate=500,
			warehouse="Stores - TCP1",
			target_warehouse=transit_warehouse,
		)

		receipt = make_inter_company_purchase_receipt(delivery_note.name)
		receipt.items[0].warehouse = "Stores - TCP1"
		receipt.submit()
		self.assertEqual(
			frappe.db.get_value("Delivery Note Item", delivery_note.items[0].name, "received_qty"), 10
		)

		receipt_return = make_return_doc("Purchase Receipt", receipt.name)
		self.assertEqual(receipt_return.items[0].delivery_note_item, delivery_note.items[0].name)
		receipt_return.submit()
		self.assertEqual(
			frappe.db.get_value("Delivery Note Item", delivery_note.items[0].name, "received_qty"), 0
		)
		self.assertEqual(
			flt(
				frappe.db.get_value(
					"Inventory Level", {"item_code": item, "warehouse": transit_warehouse}, "actual_qty"
				)
			),
			10,
		)
		self.assertEqual(
			[row.qty for row in make_inter_company_purchase_receipt(delivery_note.name).items], [10]
		)

	def test_inter_company_receipt_return_of_a_batch_item_keeps_its_own_package(self):
		from erpnext.controllers.sales_and_purchase_return import make_return_doc
		from erpnext.stock.doctype.delivery_note.mapper import make_inter_company_purchase_receipt

		company = "_Test Company with perpetual inventory"
		warehouse = "Stores - TCP1"
		transit_warehouse = "Work In Progress - TCP1"
		item = make_item(
			properties={
				"is_stock_item": 1,
				"has_batch_no": 1,
				"create_new_batch": 1,
				"batch_number_series": "_T-ICR-BATCH-.####",
			}
		).name
		make_stock_entry(item_code=item, target=warehouse, company=company, qty=10, basic_rate=100)
		delivery_note = create_delivery_note(
			item_code=item,
			company=company,
			customer="_Test Internal Customer 2",
			cost_center="Main - TCP1",
			expense_account="Cost of Goods Sold - TCP1",
			qty=10,
			rate=100,
			warehouse=warehouse,
			target_warehouse=transit_warehouse,
		)

		receipt = make_inter_company_purchase_receipt(delivery_note.name)
		receipt.items[0].warehouse = warehouse
		receipt.submit()

		receipt_return = make_return_doc("Purchase Receipt", receipt.name)
		receipt_return.submit()
		batch = frappe.db.get_value("Batch", {"item": item}, "name")
		for returned_warehouse, qty in ((warehouse, 0), (transit_warehouse, 10)):
			package = frappe.db.get_value(
				"Serial and Batch Bundle",
				{"voucher_no": receipt_return.name, "warehouse": returned_warehouse, "docstatus": 1},
			)
			self.assertEqual(
				frappe.db.get_value("Serial and Batch Entry", {"parent": package}, "batch_no"), batch
			)
			self.assertEqual(
				flt(
					frappe.db.get_value(
						"Inventory Level", {"item_code": item, "warehouse": returned_warehouse}, "actual_qty"
					)
				),
				qty,
			)
		self.assertEqual(
			frappe.db.get_value("Delivery Note Item", delivery_note.items[0].name, "received_qty"), 0
		)

	def test_internal_return_keeps_target_warehouse(self):
		from erpnext.selling.doctype.customer.test_customer import create_internal_customer
		from erpnext.stock.doctype.delivery_note.mapper import make_sales_return

		item = make_item(properties={"is_stock_item": 1}).name
		make_stock_entry(target="_Test Warehouse - _TC", qty=5, basic_rate=100, item_code=item)
		delivery_note = create_delivery_note(
			item_code=item,
			company="_Test Company",
			customer=create_internal_customer(represents_company="_Test Company"),
			qty=5,
			rate=100,
			warehouse="_Test Warehouse - _TC",
			target_warehouse="Stores - _TC",
		)

		sales_return = make_sales_return(delivery_note.name)
		self.assertEqual(sales_return.items[0].target_warehouse, "Stores - _TC")

		sales_return.items[0].target_warehouse = "_Test Warehouse 1 - _TC"
		self.assertRaises(frappe.ValidationError, sales_return.insert)

	def test_unbilled_return_stays_on_sdbnb_when_disabled_for_returns(self):
		from erpnext.stock.doctype.delivery_note.mapper import make_sales_return

		self.get_perpetual_defaults()
		frappe.db.set_value("Company", self.perpetual_company, "disable_sdbnb_in_sr", 1)
		item_code = make_item(properties={"is_stock_item": 1}).name
		make_stock_entry(
			item_code=item_code,
			target=self.perpetual_warehouse,
			qty=20,
			basic_rate=100,
			company=self.perpetual_company,
		)
		kwargs = {
			"item_code": item_code,
			"qty": 10,
			"rate": 150,
			"company": self.perpetual_company,
			"warehouse": self.perpetual_warehouse,
			"cost_center": self.perpetual_cost_center,
			"expense_account": self.perpetual_expense_account,
		}

		expense_accounts = []
		for billed in (False, True):
			delivery_note = create_delivery_note(**kwargs)
			if billed:
				make_sales_invoice(delivery_note.name).submit()

			sales_return = make_sales_return(delivery_note.name)
			sales_return.items[0].qty = -4
			sales_return.insert()
			expense_accounts.append(sales_return.items[0].expense_account)

		self.assertEqual(expense_accounts[0], self.perpetual_account)
		self.assertNotEqual(expense_accounts[1], self.perpetual_account)

	def test_closed_delivery_note_cannot_be_invoiced(self):
		from erpnext.stock.doctype.delivery_note.delivery_note import update_delivery_note_status

		make_stock_entry(item_code="_Test Item", target="_Test Warehouse - _TC", qty=5, basic_rate=100)
		draft = create_delivery_note(qty=1, do_not_submit=True)
		self.assertRaises(frappe.ValidationError, update_delivery_note_status, draft.name, "Closed")

		delivery_note = create_delivery_note(qty=4, rate=500)
		invoice = make_sales_invoice(delivery_note.name)
		update_delivery_note_status(delivery_note.name, "Closed")

		self.assertRaises(frappe.ValidationError, make_sales_invoice, delivery_note.name)
		self.assertRaises(frappe.ValidationError, invoice.insert)

	def test_trip_and_transport_details_are_not_copied(self):
		make_stock_entry(item_code="_Test Item", target="_Test Warehouse - _TC", qty=5, basic_rate=100)
		delivery_note = create_delivery_note(qty=1, do_not_save=True)
		delivery_note.update({"lr_no": "LR-001", "lr_date": nowdate(), "vehicle_no": "MH-01-1234"})

		duplicate = frappe.copy_doc(delivery_note, ignore_no_copy=False)
		self.assertEqual((duplicate.lr_no, duplicate.lr_date, duplicate.vehicle_no), (None, None, None))

		delivery_note.insert()
		delivery_note.submit()
		delivery_trip = make_delivery_trip(delivery_note.name)
		delivery_trip.delivery_stops[0].customer_address = "fake string"
		delivery_trip.flags.ignore_mandatory = True
		delivery_trip.save()
		delivery_note.reload()
		self.assertEqual(delivery_note.delivery_trip, delivery_trip.name)

		delivery_note.cancel()
		amended = frappe.copy_doc(delivery_note)
		amended.update({"docstatus": 0, "amended_from": delivery_note.name})
		amended.insert()
		self.assertIsNone(amended.delivery_trip)

	@ERPNextTestSuite.change_settings("Stock Settings", {"use_serial_batch_fields": 1})
	def test_stock_ledger_preview_uses_serial_nos_of_packed_rows(self):
		from erpnext.controllers.ledger_preview import get_stock_ledger_preview

		component = make_item(
			properties={"is_stock_item": 1, "has_serial_no": 1, "serial_no_series": "TSLPP-.#####"}
		).name
		bundle = make_item(properties={"is_stock_item": 0}).name
		make_product_bundle(bundle, [component], qty=2)
		make_stock_entry(item_code=component, target="_Test Warehouse - _TC", qty=3, basic_rate=100)
		make_stock_entry(item_code=component, target="_Test Warehouse - _TC", qty=2, basic_rate=500)
		costlier_serial_nos = frappe.get_all(
			"Serial No", {"item_code": component}, pluck="serial_no", order_by="serial_no"
		)[3:]

		dn = create_delivery_note(item_code=bundle, qty=1, do_not_submit=True)
		dn.packed_items[0].serial_no = "\n".join(costlier_serial_nos)
		dn.save()

		columns, data = get_stock_ledger_preview(dn, frappe._dict(company=dn.company))
		stock_value_difference = [column["name"] for column in columns].index("Value Change")
		self.assertEqual(data[0][stock_value_difference], -1000)

	@ERPNextTestSuite.change_settings(
		"Stock Settings",
		{"use_serial_batch_fields": 0, "auto_create_serial_and_batch_bundle_for_outward": 1},
	)
	def test_stock_ledger_preview_of_return_uses_returned_serial_nos(self):
		from erpnext.controllers.ledger_preview import get_stock_ledger_preview

		item = make_item(
			properties={"is_stock_item": 1, "has_serial_no": 1, "serial_no_series": "TSLPR-.#####"}
		).name
		make_stock_entry(item_code=item, target="_Test Warehouse - _TC", qty=3, basic_rate=100)
		dn = create_delivery_note(item_code=item, qty=1)
		dn_return = make_sales_return(dn.name)
		dn_return.save()

		columns, data = get_stock_ledger_preview(dn_return, frappe._dict(company=dn_return.company))
		in_qty = [column["name"] for column in columns].index("In Qty")
		self.assertEqual(data[0][in_qty], 1)

	def test_sales_team_disabled_sales_person_carried_over(self):
		sales_person = "_Test Sales Person 2"
		other_sales_person = "_Test Sales Person 1"

		dn = create_delivery_note(do_not_submit=True)
		dn.append("sales_team", {"sales_person": sales_person, "allocated_percentage": 100})
		dn.submit()

		frappe.db.set_value("Sales Person", sales_person, "enabled", 0)
		frappe.db.set_value("Sales Person", other_sales_person, "enabled", 0)
		try:
			with self.subTest("invoice against the delivery note is allowed"):
				si = make_sales_invoice(dn.name)
				si.save()
				self.assertEqual([d.sales_person for d in si.sales_team], [sales_person])

			with self.subTest("sales person newly assigned on the invoice is rejected"):
				si = make_sales_invoice(dn.name)
				si.sales_team = []
				si.append("sales_team", {"sales_person": other_sales_person, "allocated_percentage": 100})
				self.assertRaisesRegex(frappe.ValidationError, "is disabled", si.save)
		finally:
			frappe.db.set_value("Sales Person", sales_person, "enabled", 1)
			frappe.db.set_value("Sales Person", other_sales_person, "enabled", 1)

	def test_stand_alone_return_of_bundle_keeps_component_rate_on_repost(self):
		component = make_item(properties={"is_stock_item": 1}).name
		bundle = make_item(properties={"is_stock_item": 0}).name
		make_product_bundle(bundle, [component])
		make_stock_entry(item_code=component, target="_Test Warehouse - _TC", qty=5, basic_rate=55)

		return_dn = create_delivery_note(item_code=bundle, qty=-2, rate=999, is_return=1)
		repost_transaction(return_dn)

		incoming_rate = frappe.db.get_value(
			"Stock Ledger Entry",
			{"voucher_no": return_dn.name, "item_code": component, "is_cancelled": 0},
			"incoming_rate",
		)
		self.assertEqual(incoming_rate, 55)

	def test_stand_alone_return_of_bundle_keeps_repeated_component_value_on_repost(self):
		component = make_item(properties={"is_stock_item": 1}).name
		bundle = make_item(properties={"is_stock_item": 0}).name
		make_product_bundle(bundle, [component, component])

		return_dn = create_delivery_note(item_code=bundle, qty=-1, rate=70, is_return=1, do_not_submit=True)
		for packed_item, incoming_rate in zip(return_dn.packed_items, (40, 100), strict=True):
			packed_item.db_set("incoming_rate", incoming_rate)
		return_dn.reload().submit()
		repost_transaction(return_dn)

		stock_value = frappe.get_all(
			"Stock Ledger Entry",
			{"voucher_no": return_dn.name, "is_cancelled": 0},
			pluck="stock_value_difference",
		)
		self.assertEqual(sum(stock_value), 140)


def repost_transaction(voucher):
	frappe.get_doc(
		doctype="Repost Item Valuation",
		based_on="Transaction",
		voucher_type=voucher.doctype,
		voucher_no=voucher.name,
		posting_date=voucher.posting_date,
		posting_time=voucher.posting_time,
	).submit()


def make_bundle_of_a_batch_item(batch_number_series):
	"""A batch item with two batches of 10 in _Test Warehouse - _TC and a Product Bundle of it."""
	item = make_item(
		properties={
			"is_stock_item": 1,
			"has_batch_no": 1,
			"create_new_batch": 1,
			"batch_number_series": batch_number_series,
		}
	).name
	bundle = make_item(properties={"is_stock_item": 0}).name
	make_product_bundle(bundle, [item])
	batches = [
		get_batch_from_bundle(
			make_stock_entry(item_code=item, target="_Test Warehouse - _TC", qty=10, basic_rate=100)
			.items[0]
			.serial_and_batch_bundle
		)
		for _ in range(2)
	]
	return item, bundle, *batches


def make_bundle_received_at_two_rates(properties):
	"""A Product Bundle of a stock item received in _Test Warehouse - _TC as 2 @ 10, then 2 @ 40."""
	item = make_item(properties={"is_stock_item": 1, **properties}).name
	bundle = make_item(properties={"is_stock_item": 0}).name
	make_product_bundle(bundle, [item])
	for days, rate in ((-2, 10), (-1, 40)):
		make_stock_entry(
			item_code=item,
			target="_Test Warehouse - _TC",
			qty=2,
			basic_rate=rate,
			posting_date=add_days(nowdate(), days),
		)
	return bundle


def get_serial_batch_item_row(item, qty):
	return {
		"item_code": item,
		"qty": qty,
		"rate": 100,
		"warehouse": "_Test Warehouse - _TC",
		"use_serial_batch_fields": 1,
	}


def make_bundle_of_a_serial_item(serial_no_series):
	"""A serial item with 3 serial nos in _Test Warehouse - _TC and a Product Bundle of it."""
	item = make_item(
		properties={"is_stock_item": 1, "has_serial_no": 1, "serial_no_series": serial_no_series}
	).name
	bundle = make_item(properties={"is_stock_item": 0}).name
	make_product_bundle(bundle, [item])
	se = make_stock_entry(item_code=item, target="_Test Warehouse - _TC", qty=3, basic_rate=100)
	return item, bundle, get_serial_numbers_from_bundle(se.items[0].serial_and_batch_bundle)


def create_delivery_note(**args):
	dn = frappe.new_doc("Delivery Note")
	args = frappe._dict(args)
	dn.posting_date = args.posting_date or nowdate()
	dn.posting_time = args.posting_time or nowtime()
	dn.set_posting_time = 1

	dn.company = args.company or "_Test Company"
	dn.customer = args.customer or "_Test Customer"
	dn.currency = args.currency or "INR"
	dn.is_return = args.is_return
	dn.return_against = args.return_against

	bundle_id = None
	if not args.use_serial_batch_fields and (args.get("batch_no") or args.get("serial_no")):
		type_of_transaction = args.type_of_transaction or "Outward"

		if dn.is_return:
			type_of_transaction = "Inward"

		qty = args.qty if args.get("qty") is not None else 1
		qty *= -1 if type_of_transaction == "Outward" else 1
		batches = {}
		if args.get("batch_no"):
			batches = frappe._dict({args.batch_no: qty})

		if args.get("batches"):
			batches = frappe._dict(args.batches)

		bundle_id = make_serial_batch_bundle(
			frappe._dict(
				{
					"item_code": args.item or args.item_code or "_Test Item",
					"warehouse": args.warehouse or "_Test Warehouse - _TC",
					"qty": qty,
					"batches": batches,
					"voucher_type": "Delivery Note",
					"serial_nos": args.serial_no,
					"posting_date": dn.posting_date,
					"posting_time": dn.posting_time,
					"type_of_transaction": type_of_transaction,
					"do_not_submit": True,
				}
			)
		).name

	dn.append(
		"items",
		{
			"item_code": args.item or args.item_code or "_Test Item",
			"warehouse": args.warehouse or "_Test Warehouse - _TC",
			"qty": args.get("qty", 1),
			"rate": args.get("rate", 100),
			"conversion_factor": 1.0,
			"serial_and_batch_bundle": bundle_id,
			"allow_zero_valuation_rate": args.allow_zero_valuation_rate or 1,
			"expense_account": args.expense_account or "Cost of Goods Sold - _TC",
			"cost_center": args.cost_center or "_Test Cost Center - _TC",
			"target_warehouse": args.target_warehouse,
			"use_serial_batch_fields": args.use_serial_batch_fields,
			"serial_no": args.serial_no if args.use_serial_batch_fields else None,
			"batch_no": args.batch_no if args.use_serial_batch_fields else None,
		},
	)

	if not args.do_not_save:
		dn.insert()
		if not args.do_not_submit:
			dn.submit()

		dn.load_from_db()

	return dn
