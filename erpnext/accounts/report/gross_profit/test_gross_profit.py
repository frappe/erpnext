from unittest.mock import patch

import frappe
from frappe import qb
from frappe.utils import add_days, flt, get_first_day, get_last_day, nowdate

from erpnext.accounts.doctype.accounting_dimension.accounting_dimension import BLANK_ACCOUNTING_DIMENSION
from erpnext.accounts.doctype.sales_invoice.mapper import make_delivery_note, make_sales_return
from erpnext.accounts.doctype.sales_invoice.test_sales_invoice import create_sales_invoice
from erpnext.accounts.report.gross_profit import gross_profit
from erpnext.accounts.report.gross_profit.gross_profit import GrossProfitGenerator, execute
from erpnext.selling.doctype.product_bundle.test_product_bundle import make_product_bundle
from erpnext.stock.doctype.delivery_note.mapper import make_sales_invoice
from erpnext.stock.doctype.delivery_note.test_delivery_note import create_delivery_note
from erpnext.stock.doctype.item.test_item import create_item
from erpnext.stock.doctype.stock_entry.stock_entry_utils import make_stock_entry
from erpnext.tests.utils import ERPNextTestSuite


class TestGrossProfit(ERPNextTestSuite):
	def test_dimension_filter_preserves_native_sales_invoice_filter(self):
		dimension = frappe.get_doc(
			{"doctype": "Accounting Dimension", "document_type": "Sales Invoice"}
		).insert()
		# Custom field DDL commits the dimension, so its deletion must be committed too
		self.addCleanup(frappe.db.commit)  # nosemgrep
		self.addCleanup(dimension.delete)
		self.assertEqual(dimension.fieldname, "sales_invoice")

		invoice_with_dimension = self.create_sales_invoice(do_not_save=True, do_not_submit=True)
		invoice_with_blank_dimension = self.create_sales_invoice(do_not_save=True, do_not_submit=True)
		invoice_with_dimension.insert()
		invoice_with_blank_dimension.insert()
		invoice_with_dimension.items[0].sales_invoice = invoice_with_blank_dimension.name
		invoice_with_dimension.save().submit()
		invoice_with_blank_dimension.submit()

		filters = frappe._dict(
			company=self.company,
			from_date=invoice_with_dimension.posting_date,
			to_date=invoice_with_dimension.posting_date,
			group_by="Invoice",
		)

		filters.sales_invoice = invoice_with_dimension.name
		vouchers = {row.get("sales_invoice") for row in execute(filters)[1] if row.get("indent") == 0}
		self.assertEqual(vouchers, {invoice_with_dimension.name})

		filters.pop("sales_invoice")
		filters.accounting_dimension_sales_invoice = [invoice_with_blank_dimension.name]
		vouchers = {row.get("sales_invoice") for row in execute(filters)[1] if row.get("indent") == 0}
		self.assertEqual(vouchers, {invoice_with_dimension.name})

		filters.accounting_dimension_sales_invoice = [BLANK_ACCOUNTING_DIMENSION]
		vouchers = {row.get("sales_invoice") for row in execute(filters)[1] if row.get("indent") == 0}
		self.assertEqual(vouchers, {invoice_with_blank_dimension.name})

	def test_blank_and_multiple_tree_filters(self):
		invoice = self.create_sales_invoice()
		for fieldname, doctype in (("warehouse", "Warehouse"), ("item_group", "Item Group")):
			value = invoice.items[0].get(fieldname)
			parent = frappe.db.get_value(doctype, value, "parent_" + fieldname)
			for stored_value in (None, "", value):
				frappe.db.set_value(invoice.items[0].doctype, invoice.items[0].name, fieldname, stored_value)
				if fieldname == "item_group":
					frappe.db.set_value("Item", invoice.items[0].item_code, fieldname, stored_value)
				for selected, expected in (
					([BLANK_ACCOUNTING_DIMENSION], not stored_value),
					([value], bool(stored_value)),
					([parent], bool(stored_value)),
					([parent, value], bool(stored_value)),
					([BLANK_ACCOUNTING_DIMENSION, parent], True),
					(value, bool(stored_value)),
				):
					with self.subTest(fieldname=fieldname, stored_value=stored_value, selected=selected):
						filters = frappe._dict(
							company=invoice.company,
							from_date=invoice.posting_date,
							to_date=invoice.posting_date,
							group_by="Invoice",
						)
						filters[fieldname] = selected
						vouchers = {row.get("sales_invoice") for row in execute(filters)[1]}
						self.assertEqual(invoice.name in vouchers, expected)
			frappe.db.set_value(invoice.items[0].doctype, invoice.items[0].name, fieldname, value)
			if fieldname == "item_group":
				frappe.db.set_value("Item", invoice.items[0].item_code, fieldname, value)

	def setUp(self):
		self.company = "_Test Company"
		self.cost_center = "Main - _TC"
		self.warehouse = "Stores - _TC"
		self.finished_warehouse = "Finished Goods - _TC"
		self.income_account = "Sales - _TC"
		self.expense_account = "Cost of Goods Sold - _TC"
		self.debit_to = "Debtors - _TC"
		self.item = "_Test Item"
		self.item2 = "_Test Item Home Desktop 100"
		self.bundle = "_Test Product Bundle Item"
		self.customer = "_Test Customer"

	def create_sales_invoice(
		self, qty=1, rate=100, posting_date=None, do_not_save=False, do_not_submit=False
	):
		"""
		Helper function to populate default values in sales invoice
		"""
		if posting_date is None:
			posting_date = nowdate()

		sinv = create_sales_invoice(
			qty=qty,
			rate=rate,
			company=self.company,
			customer=self.customer,
			item_code=self.item,
			item_name=self.item,
			cost_center=self.cost_center,
			warehouse=self.warehouse,
			debit_to=self.debit_to,
			parent_cost_center=self.cost_center,
			update_stock=0,
			currency="INR",
			is_pos=0,
			is_return=0,
			return_against=None,
			income_account=self.income_account,
			expense_account=self.expense_account,
			do_not_save=do_not_save,
			do_not_submit=do_not_submit,
		)
		return sinv

	def append_copy_of_first_item(self, sales_invoice):
		"""Append a copy of the first item row with its own idx, so rows load in a fixed order."""
		row = frappe.copy_doc(sales_invoice.items[0], ignore_no_copy=False)
		row.idx = None
		return sales_invoice.append("items", row)

	def create_delivery_note(
		self, item=None, qty=1, rate=100, posting_date=None, do_not_save=False, do_not_submit=False
	):
		"""
		Helper function to populate default values in Delivery Note
		"""
		if posting_date is None:
			posting_date = nowdate()

		dnote = create_delivery_note(
			company=self.company,
			customer=self.customer,
			currency="INR",
			item=item or self.item,
			qty=qty,
			rate=rate,
			cost_center=self.cost_center,
			warehouse=self.warehouse,
			return_against=None,
			expense_account=self.expense_account,
			do_not_save=do_not_save,
			do_not_submit=do_not_submit,
		)
		return dnote

	def clear_old_entries(self):
		doctype_list = [
			"Sales Invoice",
			"GL Entry",
			"Payment Ledger Entry",
			"Stock Entry",
			"Stock Ledger Entry",
			"Delivery Note",
		]
		for doctype in doctype_list:
			qb.from_(qb.DocType(doctype)).delete().where(qb.DocType(doctype).company == self.company).run()

	def test_invoice_without_only_delivery_note(self):
		"""
		Test buying amount for Invoice without `update_stock` flag set but has Delivery Note
		"""
		se = make_stock_entry(
			company=self.company,
			item_code=self.item,
			target=self.warehouse,
			qty=1,
			basic_rate=100,
			do_not_submit=True,
		)
		item = se.items[0]
		se.append(
			"items",
			{
				"item_code": item.item_code,
				"s_warehouse": item.s_warehouse,
				"t_warehouse": item.t_warehouse,
				"qty": 1,
				"basic_rate": 200,
				"conversion_factor": item.conversion_factor or 1.0,
				"transfer_qty": flt(item.qty) * (flt(item.conversion_factor) or 1.0),
				"serial_no": item.serial_no,
				"batch_no": item.batch_no,
				"cost_center": item.cost_center,
				"expense_account": item.expense_account,
			},
		)
		se = se.save().submit()

		sinv = create_sales_invoice(
			qty=1,
			rate=100,
			company=self.company,
			customer=self.customer,
			item_code=self.item,
			item_name=self.item,
			cost_center=self.cost_center,
			warehouse=self.warehouse,
			debit_to=self.debit_to,
			parent_cost_center=self.cost_center,
			update_stock=0,
			currency="INR",
			income_account=self.income_account,
			expense_account=self.expense_account,
		)

		filters = frappe._dict(
			company=self.company, from_date=nowdate(), to_date=nowdate(), group_by="Invoice"
		)

		columns, data = execute(filters=filters)

		# Without Delivery Note, buying rate should be 150
		expected_entry_without_dn = {
			"parent_invoice": sinv.name,
			"currency": "INR",
			"sales_invoice": self.item,
			"customer": self.customer,
			"posting_date": frappe.utils.datetime.date.fromisoformat(nowdate()),
			"item_code": self.item,
			"item_name": self.item,
			"warehouse": "Stores - _TC",
			"qty": 1.0,
			"avg._selling_rate": 100.0,
			"valuation_rate": 150.0,
			"selling_amount": 100.0,
			"buying_amount": 150.0,
			"gross_profit": -50.0,
			"gross_profit_%": -50.0,
		}
		gp_entry = [x for x in data if x.parent_invoice == sinv.name]
		report_output = {k: v for k, v in gp_entry[0].items() if k in expected_entry_without_dn}
		self.assertEqual(report_output, expected_entry_without_dn)

		# make delivery note
		dn = make_delivery_note(sinv.name)
		dn.items[0].qty = 1
		dn = dn.save().submit()

		columns, data = execute(filters=filters)

		# Without Delivery Note, buying rate should be 100
		expected_entry_with_dn = {
			"parent_invoice": sinv.name,
			"currency": "INR",
			"sales_invoice": self.item,
			"customer": self.customer,
			"posting_date": frappe.utils.datetime.date.fromisoformat(nowdate()),
			"item_code": self.item,
			"item_name": self.item,
			"warehouse": "Stores - _TC",
			"qty": 1.0,
			"avg._selling_rate": 100.0,
			"valuation_rate": 100.0,
			"selling_amount": 100.0,
			"buying_amount": 100.0,
			"gross_profit": 0.0,
			"gross_profit_%": 0.0,
		}
		gp_entry = [x for x in data if x.parent_invoice == sinv.name]
		report_output = {k: v for k, v in gp_entry[0].items() if k in expected_entry_with_dn}
		self.assertEqual(report_output, expected_entry_with_dn)

	def test_bundled_delivery_note_with_different_warehouses(self):
		"""
		Test Delivery Note with bundled item. Packed Item from the bundle having different warehouses
		"""
		se = make_stock_entry(
			company=self.company,
			item_code=self.item,
			target=self.warehouse,
			qty=1,
			basic_rate=100,
			do_not_submit=True,
		)
		item = se.items[0]
		se.append(
			"items",
			{
				"item_code": self.item2,
				"s_warehouse": "",
				"t_warehouse": self.finished_warehouse,
				"qty": 2,
				"basic_rate": 100,
				"conversion_factor": item.conversion_factor or 1.0,
				"transfer_qty": flt(item.qty) * (flt(item.conversion_factor) or 1.0),
				"serial_no": item.serial_no,
				"batch_no": item.batch_no,
				"cost_center": item.cost_center,
				"expense_account": item.expense_account,
			},
		)
		se = se.save().submit()

		# Make a Delivery note with Product bundle
		# Packed Items will have different warehouses
		dnote = self.create_delivery_note(item=self.bundle, qty=1, rate=200, do_not_submit=True)
		dnote.packed_items[1].warehouse = self.finished_warehouse
		dnote = dnote.submit()

		# make Sales Invoice for above delivery note
		sinv = make_sales_invoice(dnote.name)
		sinv = sinv.save().submit()

		filters = frappe._dict(
			company=self.company,
			from_date=nowdate(),
			to_date=nowdate(),
			group_by="Invoice",
			sales_invoice=sinv.name,
		)

		columns, data = execute(filters=filters)
		self.assertGreater(len(data), 0)

	def test_order_connected_dn_and_inv(self):
		from erpnext.selling.doctype.sales_order.test_sales_order import make_sales_order

		"""
			Test gp calculation when invoice and delivery note aren't directly connected.
			SO -- INV
			|
			DN
		"""
		se = make_stock_entry(
			company=self.company,
			item_code=self.item,
			target=self.warehouse,
			qty=3,
			basic_rate=100,
			do_not_submit=True,
		)
		item = se.items[0]
		se.append(
			"items",
			{
				"item_code": item.item_code,
				"s_warehouse": item.s_warehouse,
				"t_warehouse": item.t_warehouse,
				"qty": 10,
				"basic_rate": 200,
				"conversion_factor": item.conversion_factor or 1.0,
				"transfer_qty": flt(item.qty) * (flt(item.conversion_factor) or 1.0),
				"serial_no": item.serial_no,
				"batch_no": item.batch_no,
				"cost_center": item.cost_center,
				"expense_account": item.expense_account,
			},
		)
		se = se.save().submit()

		so = make_sales_order(
			customer=self.customer,
			company=self.company,
			warehouse=self.warehouse,
			item=self.item,
			qty=4,
			do_not_save=False,
			do_not_submit=False,
		)

		from erpnext.selling.doctype.sales_order.mapper import (
			make_delivery_note,
			make_sales_invoice,
		)

		make_delivery_note(so.name).submit()
		sinv = make_sales_invoice(so.name).submit()

		filters = frappe._dict(
			company=self.company, from_date=nowdate(), to_date=nowdate(), group_by="Invoice"
		)

		columns, data = execute(filters=filters)
		expected_entry = {
			"parent_invoice": sinv.name,
			"currency": "INR",
			"sales_invoice": self.item,
			"customer": self.customer,
			"posting_date": frappe.utils.datetime.date.fromisoformat(nowdate()),
			"item_code": self.item,
			"item_name": self.item,
			"warehouse": "Stores - _TC",
			"qty": 4.0,
			"avg._selling_rate": 100.0,
			"valuation_rate": 125.0,
			"selling_amount": 400.0,
			"buying_amount": 500.0,
			"gross_profit": -100.0,
			"gross_profit_%": -25.0,
		}
		gp_entry = [x for x in data if x.parent_invoice == sinv.name]
		report_output = {k: v for k, v in gp_entry[0].items() if k in expected_entry}
		self.assertEqual(report_output, expected_entry)

	@ERPNextTestSuite.change_settings("Selling Settings", {"allow_multiple_items": True})
	def test_crnote_against_invoice_with_multiple_instances_of_same_item(self):
		"""
		Item Qty for Sales Invoices with multiple instances of same item go in the -ve. Ideally, the credit noteshould cancel out the invoice items.
		"""

		# Invoice with an item added twice
		sinv = self.create_sales_invoice(qty=1, rate=100, posting_date=nowdate(), do_not_submit=True)
		self.append_copy_of_first_item(sinv)
		sinv = sinv.save().submit()

		# Create Credit Note for Invoice
		cr_note = make_sales_return(sinv.name)
		cr_note = cr_note.save().submit()

		filters = frappe._dict(
			company=self.company, from_date=nowdate(), to_date=nowdate(), group_by="Invoice"
		)

		columns, data = execute(filters=filters)
		expected_entry = {
			"parent_invoice": sinv.name,
			"currency": "INR",
			"sales_invoice": self.item,
			"customer": self.customer,
			"posting_date": frappe.utils.datetime.date.fromisoformat(nowdate()),
			"item_code": self.item,
			"item_name": self.item,
			"warehouse": "Stores - _TC",
			"qty": 0.0,
			"avg._selling_rate": 100.0,
			"valuation_rate": 100.0,
			"selling_amount": 0.0,
			"buying_amount": 0.0,
			"gross_profit": 0.0,
			"gross_profit_%": 0.0,
		}
		gp_entry = [x for x in data if x.parent_invoice == sinv.name]
		# Both items of Invoice should have '0' qty
		self.assertEqual(len(gp_entry), 2)
		report_output = {k: v for k, v in gp_entry[0].items() if k in expected_entry}
		self.assertEqual(report_output, expected_entry)
		report_output = {k: v for k, v in gp_entry[1].items() if k in expected_entry}
		self.assertEqual(report_output, expected_entry)

	def test_standalone_cr_notes(self):
		"""
		Standalone cr notes will be reported as usual
		"""
		# Make Cr Note
		sinv = self.create_sales_invoice(
			qty=-1, rate=200, posting_date=nowdate(), do_not_save=True, do_not_submit=True
		)
		sinv.is_return = 1
		sinv.items[0].allow_zero_valuation_rate = 1
		sinv = sinv.save().submit()

		filters = frappe._dict(
			company=self.company,
			from_date=nowdate(),
			to_date=nowdate(),
			group_by="Invoice",
			include_returned_invoices=1,
		)

		columns, data = execute(filters=filters)
		expected_entry = {
			"parent_invoice": sinv.name,
			"currency": "INR",
			"sales_invoice": self.item,
			"customer": self.customer,
			"posting_date": frappe.utils.datetime.date.fromisoformat(nowdate()),
			"item_code": self.item,
			"item_name": self.item,
			"warehouse": "Stores - _TC",
			"qty": -1.0,
			"avg._selling_rate": 200.0,
			"valuation_rate": 100.0,
			"selling_amount": -200.0,
			"buying_amount": -100.0,
			"gross_profit": -100.0,
			"gross_profit_%": -50.0,
		}
		gp_entry = [x for x in data if x.parent_invoice == sinv.name]
		report_output = {k: v for k, v in gp_entry[0].items() if k in expected_entry}
		self.assertEqual(report_output, expected_entry)

	def test_different_rates_in_si_and_dn(self):
		from erpnext.selling.doctype.sales_order.test_sales_order import make_sales_order

		"""
			Test gp calculation when invoice and delivery note differ in qty and aren't connected
			SO -- INV
			|
			DN
		"""
		se = make_stock_entry(
			company=self.company,
			item_code=self.item,
			target=self.warehouse,
			qty=3,
			basic_rate=700,
			do_not_submit=True,
		)
		item = se.items[0]
		se.append(
			"items",
			{
				"item_code": item.item_code,
				"s_warehouse": item.s_warehouse,
				"t_warehouse": item.t_warehouse,
				"qty": 10,
				"basic_rate": 700,
				"conversion_factor": item.conversion_factor or 1.0,
				"transfer_qty": flt(item.qty) * (flt(item.conversion_factor) or 1.0),
				"serial_no": item.serial_no,
				"batch_no": item.batch_no,
				"cost_center": item.cost_center,
				"expense_account": item.expense_account,
			},
		)
		se = se.save().submit()

		so = make_sales_order(
			customer=self.customer,
			company=self.company,
			warehouse=self.warehouse,
			item=self.item,
			rate=800,
			qty=10,
			do_not_save=False,
			do_not_submit=False,
		)

		from erpnext.selling.doctype.sales_order.mapper import (
			make_delivery_note,
			make_sales_invoice,
		)

		dn1 = make_delivery_note(so.name)
		dn1.items[0].qty = 4
		dn1.items[0].rate = 800
		dn1.save().submit()

		dn2 = make_delivery_note(so.name)
		dn2.items[0].qty = 6
		dn2.items[0].rate = 800
		dn2.save().submit()

		sinv = make_sales_invoice(so.name)
		sinv.items[0].qty = 4
		sinv.items[0].rate = 800
		sinv.save().submit()

		filters = frappe._dict(
			company=self.company, from_date=nowdate(), to_date=nowdate(), group_by="Invoice"
		)

		columns, data = execute(filters=filters)
		expected_entry = {
			"parent_invoice": sinv.name,
			"currency": "INR",
			"sales_invoice": self.item,
			"customer": self.customer,
			"posting_date": frappe.utils.datetime.date.fromisoformat(nowdate()),
			"item_code": self.item,
			"item_name": self.item,
			"warehouse": "Stores - _TC",
			"qty": 4.0,
			"avg._selling_rate": 800.0,
			"valuation_rate": 700.0,
			"selling_amount": 3200.0,
			"buying_amount": 2800.0,
			"gross_profit": 400.0,
			"gross_profit_%": 12.5,
		}
		gp_entry = [x for x in data if x.parent_invoice == sinv.name]
		report_output = {k: v for k, v in gp_entry[0].items() if k in expected_entry}
		self.assertEqual(report_output, expected_entry)

	def test_valuation_rate_without_previous_sle(self):
		"""
		Test Valuation rate calculation when stock ledger is empty and invoices are against different warehouses
		"""
		stock_settings = frappe.get_doc("Stock Settings")
		stock_settings.valuation_method = "FIFO"
		stock_settings.save()

		item = create_item(
			item_code="_Test Wirebound Notebook",
			is_stock_item=1,
		)
		item.allow_negative_stock = True
		item.save()
		self.item = item.item_code

		item.reload()
		item.valuation_rate = 1900
		item.save()
		sinv1 = self.create_sales_invoice(qty=1, rate=2000, posting_date=nowdate(), do_not_submit=True)
		sinv1.update_stock = 1
		sinv1.set_warehouse = self.warehouse
		sinv1.items[0].warehouse = self.warehouse
		sinv1.save().submit()

		item.reload()
		item.valuation_rate = 1800
		item.save()
		sinv2 = self.create_sales_invoice(qty=1, rate=2000, posting_date=nowdate(), do_not_submit=True)
		sinv2.update_stock = 1
		sinv2.set_warehouse = self.finished_warehouse
		sinv2.items[0].warehouse = self.finished_warehouse
		sinv2.save().submit()

		filters = frappe._dict(
			company=self.company, from_date=nowdate(), to_date=nowdate(), group_by="Invoice"
		)
		columns, data = execute(filters=filters)

		item_from_sinv1 = [x for x in data if x.parent_invoice == sinv1.name]
		self.assertEqual(len(item_from_sinv1), 1)
		self.assertEqual(1900, item_from_sinv1[0].valuation_rate)

		item_from_sinv2 = [x for x in data if x.parent_invoice == sinv2.name]
		self.assertEqual(len(item_from_sinv2), 1)
		self.assertEqual(1800, item_from_sinv2[0].valuation_rate)

	def test_gross_profit_groupby_invoices(self):
		create_sales_invoice(
			qty=1,
			rate=200,
			company=self.company,
			customer=self.customer,
			item_code=self.item,
			item_name=self.item,
			cost_center=self.cost_center,
			warehouse=self.warehouse,
			debit_to=self.debit_to,
			parent_cost_center=self.cost_center,
			update_stock=0,
			currency="INR",
			income_account=self.income_account,
			expense_account=self.expense_account,
		)

		filters = frappe._dict(
			company=self.company, from_date=nowdate(), to_date=nowdate(), group_by="Invoice"
		)

		_, data = execute(filters=filters)
		total = data[-1]

		self.assertEqual(total.selling_amount, 200.0)
		self.assertEqual(total.buying_amount, 100.0)
		self.assertEqual(total.gross_profit, 100.0)
		self.assertEqual(total.get("gross_profit_%"), 50.0)

	def test_profit_for_later_period_return(self):
		month_start_date, month_end_date = get_first_day(nowdate()), get_last_day(nowdate())

		sales_inv_date = month_start_date
		return_inv_date = add_days(month_end_date, 1)

		# create sales invoice on month start date
		sinv = self.create_sales_invoice(qty=1, rate=200, do_not_save=True, do_not_submit=True)
		sinv.set_posting_time = 1
		sinv.posting_date = sales_inv_date
		sinv.save().submit()

		# create credit note on next month start date
		cr_note = make_sales_return(sinv.name)
		cr_note.set_posting_time = 1
		cr_note.posting_date = return_inv_date
		cr_note.save().submit()

		# apply filters for invoiced period
		filters = frappe._dict(
			company=self.company, from_date=month_start_date, to_date=month_start_date, group_by="Invoice"
		)

		_, data = execute(filters=filters)
		total = data[-1]

		self.assertEqual(total.selling_amount, 200.0)
		self.assertEqual(total.buying_amount, 100.0)
		self.assertEqual(total.gross_profit, 100.0)
		self.assertEqual(total.get("gross_profit_%"), 50.0)

		# extend filters upto returned period
		filters.update({"to_date": return_inv_date})

		_, data = execute(filters=filters)
		total = data[-1]

		self.assertEqual(total.selling_amount, 0.0)
		self.assertEqual(total.buying_amount, 0.0)
		self.assertEqual(total.gross_profit, 0.0)
		self.assertEqual(total.get("gross_profit_%"), 0.0)

		# apply filters only on returned period
		filters.update({"from_date": return_inv_date, "to_date": return_inv_date})
		_, data = execute(filters=filters)
		total = data[-1]

		self.assertEqual(total.selling_amount, -200.0)
		self.assertEqual(total.buying_amount, -100.0)
		self.assertEqual(total.gross_profit, -100.0)
		self.assertEqual(total.get("gross_profit_%"), -50.0)

	def test_blank_and_multiple_sales_person_filters(self):
		invoices = []
		for people in (
			[],
			["_Test Sales Person"],
			["_Test Sales Person 1"],
			["_Test Sales Person", "_Test Sales Person 1"],
		):
			invoice = self.create_sales_invoice(do_not_save=True)
			invoice.set("sales_team", [])
			for person in people:
				invoice.append(
					"sales_team", {"sales_person": person, "allocated_percentage": 100 / len(people)}
				)
			invoice.submit()
			invoices.append(invoice)

		for selected, expected in (
			([BLANK_ACCOUNTING_DIMENSION], {invoices[0].name}),
			(["_Test Sales Person"], {invoices[1].name, invoices[3].name}),
			(["_Test Sales Person", "_Test Sales Person 1"], {invoice.name for invoice in invoices[1:]}),
			(
				[BLANK_ACCOUNTING_DIMENSION, "_Test Sales Person"],
				{invoices[0].name, invoices[1].name, invoices[3].name},
			),
			("_Test Sales Person", {invoices[1].name, invoices[3].name}),
		):
			with self.subTest(selected=selected):
				filters = frappe._dict(
					company=self.company,
					from_date=nowdate(),
					to_date=nowdate(),
					group_by="Invoice",
					sales_person=selected,
				)
				rows = execute(filters)[1]
				invoice_rows = [row for row in rows if row.get("sales_invoice") and row.indent == 0]
				self.assertEqual({row.sales_invoice for row in invoice_rows}, expected)
				self.assertEqual(len(invoice_rows), len(expected))
				if expected:
					self.assertEqual(rows[-1].selling_amount, 100 * len(expected))

	def test_sales_person_wise_gross_profit(self):
		sales_person = frappe.get_doc("Sales Person", "_Test Sales Person")

		posting_date = get_first_day(nowdate())
		qty = 10
		rate = 100

		sinv = self.create_sales_invoice(qty=qty, rate=rate, do_not_save=True, do_not_submit=True)
		sinv.set_posting_time = 1
		sinv.posting_date = posting_date
		sinv.append(
			"sales_team",
			{
				"sales_person": sales_person.name,
				"allocated_percentage": 100,
				"allocated_amount": 1000.0,
				"commission_rate": 5,
				"incentives": 5,
			},
		)
		sinv.save().submit()

		filters = frappe._dict(
			company=self.company, from_date=posting_date, to_date=posting_date, group_by="Sales Person"
		)

		_, data = execute(filters=filters)
		total = data[-1]

		self.assertEqual(total[5], 1000.0)  # selling amount
		self.assertEqual(total[6], 1000.0)  # buying amount
		self.assertEqual(total[7], 0.0)  # gross profit
		self.assertEqual(total[8], 0.0)  # gross profit %

	def test_sales_person_total_counts_shared_invoice_once(self):
		sinv = self.create_sales_invoice(qty=10, rate=100, do_not_save=True)
		for sales_person in ("_Test Sales Person", "_Test Sales Person 1"):
			sinv.append("sales_team", {"sales_person": sales_person, "allocated_percentage": 50})
		sinv.submit()

		filters = dict(company=self.company, from_date=nowdate(), to_date=nowdate(), sales_invoice=sinv.name)
		_, data = execute(frappe._dict(filters, group_by="Sales Person"))

		self.assertEqual(data[-1][5], 1000)
		self.assertEqual(data[-1][6], 1000)

	def test_sales_person_total_keeps_invoices_billing_one_delivery_row(self):
		item = create_item("_Test Gross Profit Partly Billed Item").name
		make_stock_entry(company=self.company, item_code=item, target=self.warehouse, qty=4, basic_rate=50)
		dnote = self.create_delivery_note(item=item, qty=4, rate=100)
		for _ in range(2):
			sinv = make_sales_invoice(dnote.name)
			sinv.items[0].qty = 2
			sinv.append("sales_team", {"sales_person": "_Test Sales Person", "allocated_percentage": 100})
			sinv.save().submit()

		filters = dict(company=self.company, from_date=nowdate(), to_date=nowdate(), item_code=item)
		_, data = execute(frappe._dict(filters, group_by="Sales Person"))

		self.assertEqual(data[-1][5], 400)
		self.assertEqual(data[-1][6], 200)

	def test_drop_ship(self):
		from erpnext.selling.doctype.sales_order.mapper import make_sales_invoice

		so = self.create_drop_ship_order()
		si = make_sales_invoice(so.name).submit()

		filters = frappe._dict(
			company=si.company, from_date=si.posting_date, to_date=si.posting_date, group_by="Invoice"
		)

		_, data = execute(filters=filters)
		self.assertEqual(data[1].buying_amount, 800)
		self.assertIsNone(data[1].buying_rate)
		self.assertEqual(data[1]["gross_profit_%"], 20)

	def test_drop_ship_not_yet_billed_by_supplier(self):
		from erpnext.selling.doctype.sales_order.mapper import make_sales_invoice

		so = self.create_drop_ship_order(buying_rate=70, bill_purchase_order=False)
		si = make_sales_invoice(so.name)
		si.items[0].delivered_by_supplier = 1
		si.submit()

		self.assertEqual(self.get_invoice_buying_amount(si.name), 700)

	def test_drop_ship_partial_billing_and_return(self):
		from erpnext.selling.doctype.sales_order.mapper import make_sales_invoice

		so = self.create_drop_ship_order()
		first_invoice = make_sales_invoice(so.name)
		first_invoice.items[0].qty = 4
		first_invoice.submit()
		second_invoice = make_sales_invoice(so.name).submit()

		filters = frappe._dict(
			company=first_invoice.company,
			from_date=first_invoice.posting_date,
			to_date=first_invoice.posting_date,
			group_by="Invoice",
		)
		_, data = execute(filters=filters)
		invoice_rows = {
			row.parent_invoice: row
			for row in data
			if row.parent_invoice in {first_invoice.name, second_invoice.name} and row.indent == 1
		}
		self.assertEqual(invoice_rows[first_invoice.name].buying_amount, 320)
		self.assertEqual(invoice_rows[second_invoice.name].buying_amount, 480)

		sales_return = make_sales_return(first_invoice.name)
		sales_return.items[0].qty = -2
		sales_return.submit()

		_, data = execute(filters=filters)
		first_invoice_row = next(
			row for row in data if row.parent_invoice == first_invoice.name and row.indent == 1
		)
		self.assertEqual(first_invoice_row.qty, 2)
		self.assertEqual(first_invoice_row.buying_amount, 160)
		self.assertEqual(first_invoice_row.gross_profit, 40)

	def test_drop_ship_return_matches_sales_invoice_item(self):
		from erpnext.buying.doctype.purchase_order.mapper import make_purchase_invoice
		from erpnext.selling.doctype.sales_order.mapper import make_purchase_order, make_sales_invoice
		from erpnext.selling.doctype.sales_order.test_sales_order import make_sales_order
		from erpnext.stock.doctype.item.test_item import make_item

		item = make_item(
			"_Test Drop Ship Consolidated Return Item",
			properties={"is_stock_item": 1, "delivered_by_supplier": 1},
		)
		sales_orders = []
		for qty, selling_rate, buying_rate in [(4, 100, 50), (6, 200, 80)]:
			sales_order = make_sales_order(item=item.name, qty=qty, rate=selling_rate, do_not_submit=True)
			sales_order.items[0].delivered_by_supplier = 1
			sales_order.items[0].supplier = "_Test Supplier"
			sales_order.submit()
			sales_orders.append(sales_order)

			purchase_order = make_purchase_order(sales_order.name, selected_items=[sales_order.items[0]])[0]
			purchase_order.items[0].rate = buying_rate
			purchase_order.supplier = "_Test Supplier"
			purchase_order.submit()
			make_purchase_invoice(purchase_order.name).submit()

		sales_invoice = make_sales_invoice(sales_orders[0].name)
		sales_invoice = make_sales_invoice(sales_orders[1].name, target_doc=sales_invoice).submit()
		sales_return = make_sales_return(sales_invoice.name)
		sales_return.set("items", [sales_return.items[0]])
		sales_return.items[0].qty = -1
		sales_return.submit()

		filters = frappe._dict(
			company=sales_invoice.company,
			from_date=sales_invoice.posting_date,
			to_date=sales_invoice.posting_date,
			group_by="Invoice",
		)
		_, data = execute(filters=filters)
		invoice_rows = [row for row in data if row.parent_invoice == sales_invoice.name and row.indent == 1]
		invoice_rows.sort(key=lambda row: row["avg._selling_rate"])
		self.assertEqual([row.qty for row in invoice_rows], [3, 6])
		self.assertEqual([row.buying_amount for row in invoice_rows], [150, 480])

	def test_return_matches_sales_invoice_item_for_delivery_note(self):
		make_stock_entry(
			company=self.company,
			item_code=self.item,
			target=self.warehouse,
			qty=4,
			basic_rate=50,
		)
		delivery_note = self.create_delivery_note(qty=4, rate=100)
		sales_invoice = make_sales_invoice(delivery_note.name).submit()
		sales_return = make_sales_return(sales_invoice.name)
		sales_return.items[0].qty = -1
		sales_return.submit()

		filters = frappe._dict(
			company=sales_invoice.company,
			from_date=sales_invoice.posting_date,
			to_date=sales_invoice.posting_date,
			group_by="Invoice",
		)
		_, data = execute(filters=filters)
		invoice_row = next(
			row for row in data if row.parent_invoice == sales_invoice.name and row.indent == 1
		)
		self.assertEqual(invoice_row.qty, 3)
		self.assertEqual(invoice_row.selling_amount, 300)

	def test_return_combines_linked_and_legacy_item_buckets(self):
		sales_invoice = self.create_sales_invoice(qty=4, rate=100)
		linked_return = make_sales_return(sales_invoice.name)
		linked_return.items[0].qty = -1
		linked_return.submit()

		legacy_return = make_sales_return(sales_invoice.name)
		legacy_return.items[0].qty = -1
		legacy_return.submit()
		frappe.db.set_value("Sales Invoice Item", legacy_return.items[0].name, "sales_invoice_item", None)

		filters = frappe._dict(
			company=sales_invoice.company,
			from_date=sales_invoice.posting_date,
			to_date=sales_invoice.posting_date,
			group_by="Invoice",
		)
		_, data = execute(filters=filters)
		invoice_row = next(
			row for row in data if row.parent_invoice == sales_invoice.name and row.indent == 1
		)
		self.assertEqual(invoice_row.qty, 2)
		self.assertEqual(invoice_row.selling_amount, 200)

	@ERPNextTestSuite.change_settings("Selling Settings", {"allow_multiple_items": True})
	def test_legacy_return_prefers_item_without_linked_return(self):
		sales_invoice = self.create_sales_invoice(qty=2, rate=100, do_not_submit=True)
		second_item = self.append_copy_of_first_item(sales_invoice)
		second_item.rate = 200
		sales_invoice.submit()

		linked_return = make_sales_return(sales_invoice.name)
		linked_return.set("items", [linked_return.items[0]])
		linked_return.items[0].qty = -1
		linked_return.submit()

		legacy_return = make_sales_return(sales_invoice.name)
		legacy_return.set("items", [legacy_return.items[1]])
		legacy_return.items[0].qty = -1
		legacy_return.submit()
		frappe.db.set_value("Sales Invoice Item", legacy_return.items[0].name, "sales_invoice_item", None)

		filters = frappe._dict(
			company=sales_invoice.company,
			from_date=sales_invoice.posting_date,
			to_date=sales_invoice.posting_date,
			group_by="Invoice",
		)
		_, data = execute(filters=filters)
		invoice_rows = [row for row in data if row.parent_invoice == sales_invoice.name and row.indent == 1]
		invoice_rows.sort(key=lambda row: row["avg._selling_rate"])
		self.assertEqual([row.qty for row in invoice_rows], [1, 1])
		self.assertEqual([row.selling_amount for row in invoice_rows], [100, 200])

	def test_legacy_return_remainder_spills_into_linked_item(self):
		invoice = "SINV-TEST-RETURN-ALLOCATION"
		linked_item = "SINV-ITEM-LINKED"
		unlinked_item = "SINV-ITEM-LEGACY"
		generator = GrossProfitGenerator.__new__(GrossProfitGenerator)
		generator.currency_precision = 3
		generator.filters = frappe._dict(group_by="Invoice")
		generator.returned_invoices = frappe._dict(
			{invoice: frappe._dict({linked_item: [frappe._dict(qty=-1, base_amount=-100)]})}
		)
		generator.legacy_returned_invoices = frappe._dict(
			{invoice: frappe._dict({self.item: [frappe._dict(qty=-2, base_amount=-200)]})}
		)
		linked_row = frappe._dict(
			parent=invoice,
			item_code=self.item,
			item_row=linked_item,
			is_return=False,
			qty=3,
			base_amount=300,
			buying_rate=50,
			delivered_by_supplier=False,
		)
		unlinked_row = frappe._dict(
			parent=invoice,
			item_code=self.item,
			item_row=unlinked_item,
			is_return=False,
			qty=1,
			base_amount=100,
			buying_rate=50,
			delivered_by_supplier=False,
		)

		generator.si_list = [unlinked_row, linked_row]
		generator.allocate_legacy_return_items()
		generator.update_return_invoices(linked_row, linked_item)
		generator.update_return_invoices(unlinked_row, unlinked_item)

		self.assertEqual((linked_row.qty, linked_row.base_amount), (1, 100))
		self.assertEqual((unlinked_row.qty, unlinked_row.base_amount), (0, 0))

	def test_legacy_return_ignores_skipped_group_rows(self):
		invoice = "SINV-TEST-SKIPPED-RETURN-ALLOCATION"
		visible_item = "SINV-ITEM-WITH-PROJECT"
		skipped_item = "SINV-ITEM-WITHOUT-PROJECT"
		generator = GrossProfitGenerator.__new__(GrossProfitGenerator)
		generator.currency_precision = 3
		generator.filters = frappe._dict(group_by="Project")
		generator.returned_invoices = frappe._dict(
			{invoice: frappe._dict({visible_item: [frappe._dict(qty=-1, base_amount=-100)]})}
		)
		generator.legacy_returned_invoices = frappe._dict(
			{invoice: frappe._dict({self.item: [frappe._dict(qty=-1, base_amount=-100)]})}
		)
		visible_row = frappe._dict(
			parent=invoice,
			item_code=self.item,
			item_row=visible_item,
			is_return=False,
			project="_Test Project",
			qty=2,
			base_amount=200,
			buying_rate=50,
			delivered_by_supplier=False,
		)
		skipped_row = frappe._dict(
			parent=invoice,
			item_code=self.item,
			item_row=skipped_item,
			is_return=False,
			project=None,
			qty=1,
		)

		generator.si_list = [visible_row, skipped_row]
		generator.allocate_legacy_return_items()
		generator.update_return_invoices(visible_row, visible_item)

		self.assertNotIn(skipped_item, generator.returned_invoices[invoice])
		self.assertEqual((visible_row.qty, visible_row.base_amount), (0, 0))

	def test_monthly_group_allocates_legacy_return(self):
		invoice = "SINV-TEST-MONTHLY-RETURN-ALLOCATION"
		item_row = "SINV-ITEM-MONTHLY-RETURN"
		generator = GrossProfitGenerator.__new__(GrossProfitGenerator)
		generator.currency_precision = 3
		generator.filters = frappe._dict(group_by="Monthly")
		generator.returned_invoices = frappe._dict()
		generator.legacy_returned_invoices = frappe._dict(
			{invoice: frappe._dict({self.item: [frappe._dict(qty=-1, base_amount=-100)]})}
		)
		invoice_row = frappe._dict(
			parent=invoice,
			item_code=self.item,
			item_row=item_row,
			is_return=False,
			posting_date=nowdate(),
			qty=1,
			base_amount=100,
			buying_rate=50,
			delivered_by_supplier=False,
		)

		generator.si_list = [invoice_row]
		generator.allocate_legacy_return_items()
		generator.update_return_invoices(invoice_row, item_row)

		self.assertEqual((invoice_row.qty, invoice_row.base_amount), (0, 0))

	def test_return_remainder_stays_available_for_next_row(self):
		invoice = "SINV-TEST-RETURN-REMAINDER"
		item_row = "SINV-ITEM-RETURN-REMAINDER"
		returned_item = frappe._dict(qty=-2, base_amount=-200)
		generator = GrossProfitGenerator.__new__(GrossProfitGenerator)
		generator.currency_precision = 3
		generator.returned_invoices = frappe._dict({invoice: frappe._dict({item_row: [returned_item]})})
		first_row = frappe._dict(
			parent=invoice,
			item_code=self.item,
			qty=1,
			base_amount=100,
			buying_rate=50,
			delivered_by_supplier=False,
		)
		second_row = first_row.copy()

		generator.update_return_invoices(first_row, item_row)
		self.assertEqual((returned_item.qty, returned_item.base_amount), (-1, -100))

		generator.update_return_invoices(second_row, item_row)
		self.assertEqual((returned_item.qty, returned_item.base_amount), (0, 0))
		self.assertEqual((first_row.qty, second_row.qty), (0, 0))

	def sell_and_return(self, item, rate=460, return_updates_stock=0, return_date=None):
		"""Sell one unit with Update Stock on, then make a full credit note."""
		sales_invoice = self.create_sales_invoice(rate=rate, do_not_save=True)
		sales_invoice.items[0].item_code = item
		sales_invoice.items[0].item_name = item
		sales_invoice.update_stock = 1
		sales_invoice.submit()

		sales_return = make_sales_return(sales_invoice.name)
		sales_return.update_stock = return_updates_stock
		if return_date:
			sales_return.set_posting_time = 1
			sales_return.posting_date = return_date
		sales_return.submit()
		return sales_invoice, sales_return

	def get_item_row(self, item, from_date=None, to_date=None):
		filters = frappe._dict(
			company=self.company,
			from_date=from_date or nowdate(),
			to_date=to_date or from_date or nowdate(),
			group_by="Item Code",
			item_code=item,
		)
		return next(row for row in GrossProfitGenerator(filters).grouped_data if row.item_code == item)

	def test_return_without_restock_keeps_buying_amount(self):
		"""A credit note that does not put the stock back must not reverse the cost of goods sold."""
		for return_updates_stock, expected_buying_amount in ((0, 190.0), (1, 0.0)):
			with self.subTest(return_updates_stock=return_updates_stock):
				item = create_item(f"_Test Gross Profit Return Restock {return_updates_stock}").name
				make_stock_entry(
					company=self.company, item_code=item, target=self.warehouse, qty=1, basic_rate=190
				)
				self.sell_and_return(item, return_updates_stock=return_updates_stock)

				item_row = self.get_item_row(item)
				self.assertEqual(item_row.qty, 0)
				self.assertEqual(item_row.base_amount, 0)
				self.assertEqual(item_row.buying_amount, expected_buying_amount)
				self.assertEqual(item_row.gross_profit, -expected_buying_amount)

	def test_bundle_return_without_restock_keeps_buying_amount(self):
		bundle = self.make_stocked_bundle()
		self.sell_and_return(bundle, rate=200)

		item_row = self.get_item_row(bundle)
		self.assertEqual(item_row.base_amount, 0)
		self.assertEqual(item_row.buying_amount, 130)
		self.assertEqual(item_row.gross_profit, -130)

	def test_non_stock_item_return_has_no_buying_amount(self):
		"""The ledger has no cost of goods sold for a service, so its return leaves no cost behind."""
		from erpnext.accounts.doctype.purchase_invoice.test_purchase_invoice import make_purchase_invoice

		item = create_item("_Test Gross Profit Returned Service", is_stock_item=0).name
		make_purchase_invoice(item_code=item, qty=10, rate=90, cost_center=self.cost_center)
		self.sell_and_return(item, rate=200)

		item_row = self.get_item_row(item)
		self.assertEqual(item_row.base_amount, 0)
		self.assertEqual(item_row.buying_amount, 0)
		self.assertEqual(item_row.gross_profit, 0)

	def test_later_period_return_without_restock_has_no_buying_amount(self):
		"""A credit note in its own row reverses the cost only if it puts the stock back."""
		return_date = add_days(nowdate(), 1)
		for return_updates_stock, expected_buying_amount in ((0, 0.0), (1, -190.0)):
			with self.subTest(return_updates_stock=return_updates_stock):
				item = create_item(f"_Test Gross Profit Later Return {return_updates_stock}").name
				make_stock_entry(
					company=self.company, item_code=item, target=self.warehouse, qty=2, basic_rate=190
				)
				self.sell_and_return(item, return_updates_stock=return_updates_stock, return_date=return_date)

				item_row = self.get_item_row(item, from_date=return_date)
				self.assertEqual(item_row.base_amount, -460)
				self.assertEqual(item_row.buying_amount, expected_buying_amount)
				self.assertEqual(item_row.gross_profit, -460 - expected_buying_amount)

				# Both periods together match the cost left in the ledger
				item_row = self.get_item_row(item, from_date=nowdate(), to_date=return_date)
				self.assertEqual(item_row.buying_amount, 190 + expected_buying_amount)

	@ERPNextTestSuite.change_settings("Selling Settings", {"allow_multiple_items": True})
	def test_return_keeps_buying_amount_of_unreturned_row(self):
		unreturned_item = create_item(
			"_Test Gross Profit Unreturned Item", warehouse=self.warehouse, company=self.company
		)
		make_stock_entry(
			company=self.company,
			item_code=unreturned_item.name,
			target=self.warehouse,
			qty=40000,
			basic_rate=33.33333,
		)
		sales_invoice = self.create_sales_invoice(qty=1, rate=100, do_not_submit=True)
		second_item = self.append_copy_of_first_item(sales_invoice)
		second_item.item_code = unreturned_item.name
		second_item.item_name = unreturned_item.name
		second_item.qty = 30000
		sales_invoice.submit()

		sales_return = make_sales_return(sales_invoice.name)
		sales_return.set("items", [sales_return.items[0]])
		sales_return.items[0].qty = -1
		sales_return.submit()

		filters = frappe._dict(
			company=sales_invoice.company,
			from_date=sales_invoice.posting_date,
			to_date=sales_invoice.posting_date,
			group_by="Invoice",
		)
		_, data = execute(filters=filters)
		invoice_row = next(
			row
			for row in data
			if row.parent_invoice == sales_invoice.name and row.item_code == unreturned_item.name
		)
		self.assertEqual(invoice_row.qty, 30000)
		self.assertEqual(invoice_row.buying_amount, 999999.9)

	def create_drop_ship_order(self, qty=10, selling_rate=100, buying_rate=80, bill_purchase_order=True):
		from erpnext.buying.doctype.purchase_order.mapper import make_purchase_invoice
		from erpnext.selling.doctype.sales_order.mapper import make_purchase_order
		from erpnext.selling.doctype.sales_order.test_sales_order import make_sales_order
		from erpnext.stock.doctype.item.test_item import make_item

		item = make_item("_Test Drop Ship Item", properties={"is_stock_item": 1, "delivered_by_supplier": 1})
		so = make_sales_order(item=item.name, qty=qty, rate=selling_rate)
		purchase_order = make_purchase_order(so.name, selected_items=[so.items[0]])[0]
		purchase_order.items[0].rate = buying_rate
		purchase_order.supplier = "_Test Supplier"
		purchase_order.submit()
		if bill_purchase_order:
			make_purchase_invoice(purchase_order.name).submit()

		return so

	def create_rate_adjustment_debit_note(self, against_invoice, adjustment_rate, item_code=None):
		"""Create a rate adjustment debit note with no stock movement."""
		dn = self.create_sales_invoice(qty=1, rate=adjustment_rate, do_not_save=True, do_not_submit=True)
		if item_code:
			dn.items[0].item_code = item_code
			dn.items[0].item_name = item_code
		dn.is_debit_note = 1
		dn.return_against = against_invoice.name
		dn.items[0].allow_zero_valuation_rate = 1
		return dn.save().submit()

	def test_debit_note_has_zero_buying_amount_and_full_gross_profit(self):
		"""
		Rate adjustment debit note (is_debit_note=1) should show buying_amount=0
		since there is no stock movement. Gross profit equals the adjustment amount
		and gross profit % equals 100%.
		"""
		make_stock_entry(
			company=self.company,
			item_code=self.item,
			target=self.warehouse,
			qty=1,
			basic_rate=100,
		)

		sinv = self.create_sales_invoice(qty=1, rate=200, do_not_submit=True)
		sinv.update_stock = 1
		sinv = sinv.save().submit()

		debit_note = self.create_rate_adjustment_debit_note(sinv, adjustment_rate=20)

		filters = frappe._dict(
			company=self.company,
			from_date=nowdate(),
			to_date=nowdate(),
			group_by="Invoice",
		)

		columns, data = execute(filters=filters)

		dn_item_rows = [
			x for x in data if x.get("parent_invoice") == debit_note.name and x.get("indent") == 1.0
		]
		self.assertEqual(len(dn_item_rows), 1)

		dn_row = dn_item_rows[0]
		self.assertEqual(dn_row.buying_amount, 0.0)
		self.assertEqual(dn_row.selling_amount, 20.0)
		self.assertEqual(dn_row.gross_profit, 20.0)
		self.assertEqual(dn_row["gross_profit_%"], 100.0)

	def test_original_invoice_unaffected_by_rate_adjustment_debit_note(self):
		"""
		The original invoice's GP should be derived solely from its own selling
		amount and COGS — the rate adjustment debit note must not alter it.
		"""
		make_stock_entry(
			company=self.company,
			item_code=self.item,
			target=self.warehouse,
			qty=1,
			basic_rate=100,
		)

		sinv = self.create_sales_invoice(qty=1, rate=200, do_not_submit=True)
		sinv.update_stock = 1
		sinv = sinv.save().submit()

		self.create_rate_adjustment_debit_note(sinv, adjustment_rate=20)

		filters = frappe._dict(
			company=self.company,
			from_date=nowdate(),
			to_date=nowdate(),
			group_by="Invoice",
		)

		columns, data = execute(filters=filters)

		sinv_item_rows = [x for x in data if x.get("parent_invoice") == sinv.name and x.get("indent") == 1.0]
		self.assertEqual(len(sinv_item_rows), 1)

		sinv_row = sinv_item_rows[0]
		self.assertEqual(sinv_row.selling_amount, 200.0)
		self.assertEqual(sinv_row.buying_amount, 100.0)
		self.assertEqual(sinv_row.gross_profit, 100.0)
		self.assertEqual(sinv_row["gross_profit_%"], 50.0)

	def test_debit_note_qty_not_inflated_in_grouped_report(self):
		"""
		When grouped by Item Code, the debit note (qty=0) must not inflate
		the group's qty or buying_amount. The selling amount and average
		selling rate correctly reflect the rate adjustment.
		"""
		item = create_item("_Test Rate Adjustment Debit Note Item")

		make_stock_entry(
			company=self.company,
			item_code=item.item_code,
			target=self.warehouse,
			qty=1,
			basic_rate=100,
		)

		sinv = create_sales_invoice(
			qty=1,
			rate=200,
			company=self.company,
			customer=self.customer,
			item_code=item.item_code,
			item_name=item.item_code,
			cost_center=self.cost_center,
			warehouse=self.warehouse,
			debit_to=self.debit_to,
			parent_cost_center=self.cost_center,
			update_stock=1,
			currency="INR",
			income_account=self.income_account,
			expense_account=self.expense_account,
		)

		self.create_rate_adjustment_debit_note(sinv, adjustment_rate=20, item_code=item.item_code)

		filters = frappe._dict(
			company=self.company,
			from_date=nowdate(),
			to_date=nowdate(),
			group_by="Item Code",
		)

		columns, data = execute(filters=filters)

		# group_by="Item Code" column order:
		# [item_code, item_name, brand, description, qty, base_rate,
		#  buying_rate, base_amount, buying_amount, gross_profit, gross_profit_percent, currency]
		item_row = next((row for row in data if row[0] == item.item_code), None)
		self.assertIsNotNone(item_row)

		qty, base_rate, buying_amount, base_amount, gross_profit, gp_percent = (
			item_row[4],
			item_row[5],
			item_row[8],
			item_row[7],
			item_row[9],
			item_row[10],
		)

		self.assertEqual(qty, 1.0)  # debit note adds qty=0, not inflated
		self.assertEqual(buying_amount, 100.0)  # only original invoice COGS
		self.assertEqual(base_amount, 220.0)  # 200 (original) + 20 (adjustment)
		self.assertEqual(base_rate, 220.0)  # avg selling rate = 220/1
		self.assertEqual(gross_profit, 120.0)  # 220 - 100
		self.assertAlmostEqual(gp_percent, 54.545, places=2)  # 120/220 * 100

	def test_restricted_user_sees_only_permitted_customers(self):
		item = create_item("_Test Gross Profit Permission Item", is_stock_item=0).name
		for customer, rate in ((self.customer, 500), ("_Test Customer 1", 9000)):
			create_sales_invoice(
				company=self.company,
				customer=customer,
				item_code=item,
				rate=rate,
				cost_center=self.cost_center,
				debit_to=self.debit_to,
				income_account=self.income_account,
				expense_account=self.expense_account,
			)
		frappe.get_doc(
			{
				"doctype": "User Permission",
				"user": "test@example.com",
				"allow": "Customer",
				"for_value": self.customer,
			}
		).insert()

		frappe.set_user("test@example.com")
		try:
			filters = dict(company=self.company, from_date=nowdate(), to_date=nowdate(), item_code=item)
			_, data = execute(frappe._dict(filters, group_by="Item Code"))
		finally:
			frappe.set_user("Administrator")

		self.assertEqual(data[-1][7], 500)

	def test_bundle_delivery_note_billed_in_parts(self):
		bundle = self.make_stocked_bundle()
		dnote = self.create_delivery_note(item=bundle, qty=4, rate=500)

		for _ in range(2):
			sinv = make_sales_invoice(dnote.name)
			sinv.items[0].qty = 2
			sinv.save().submit()
			self.assertEqual(self.get_invoice_buying_amount(sinv.name), 260)

	def test_bundle_invoiced_before_delivery(self):
		bundle = self.make_stocked_bundle()
		sinv = create_sales_invoice(
			company=self.company,
			customer=self.customer,
			item_code=bundle,
			qty=3,
			rate=500,
			cost_center=self.cost_center,
			warehouse=self.warehouse,
			debit_to=self.debit_to,
			income_account=self.income_account,
			expense_account=self.expense_account,
		)
		make_delivery_note(sinv.name).submit()

		self.assertEqual(self.get_invoice_buying_amount(sinv.name), 390)

	def test_bundle_so_to_si_and_so_to_dn(self):
		"""Gross Profit should resolve bundle component costs when SI and DN both come from a SO."""
		from erpnext.selling.doctype.sales_order.mapper import make_delivery_note, make_sales_invoice
		from erpnext.selling.doctype.sales_order.test_sales_order import make_sales_order

		bundle = self.make_stocked_bundle()
		so = make_sales_order(
			customer=self.customer,
			company=self.company,
			warehouse=self.warehouse,
			item=bundle,
			qty=2,
			rate=500,
		)

		# Create SI from SO (no direct DN link, update_stock disabled)
		sinv = make_sales_invoice(so.name).submit()

		# Create DN from SO (no direct SI link)
		make_delivery_note(so.name).submit()

		# Bundle components are valued at 100 and 30 each, qty=2 => (100+30)*2 = 260
		with patch.object(frappe.db, "get_value", wraps=frappe.db.get_value) as get_value:
			self.assertEqual(self.get_invoice_buying_amount(sinv.name), 260)

		quantity_lookups = [
			call
			for call in get_value.call_args_list
			if call.args[:1] == ("Delivery Note Item",) and call.args[2:3] == ("stock_qty",)
		]
		self.assertFalse(quantity_lookups, "Bundle delivery quantities are already loaded")

	def test_bundle_so_partial_billing(self):
		"""Two partial invoices of 2 bundles each from a 4-bundle delivery should report 260 each, not 520."""
		from erpnext.selling.doctype.sales_order.mapper import make_delivery_note, make_sales_invoice
		from erpnext.selling.doctype.sales_order.test_sales_order import make_sales_order

		bundle = self.make_stocked_bundle()
		so = make_sales_order(
			customer=self.customer,
			company=self.company,
			warehouse=self.warehouse,
			item=bundle,
			qty=4,
			rate=500,
		)

		# Deliver all 4 bundles: (100 + 30) * 4 = 520 total cost
		make_delivery_note(so.name).submit()

		# Invoice 1: 2 bundles
		sinv1 = make_sales_invoice(so.name)
		sinv1.items[0].qty = 2
		sinv1.save().submit()

		# Invoice 2: 2 bundles
		sinv2 = make_sales_invoice(so.name)
		sinv2.items[0].qty = 2
		sinv2.save().submit()

		# Each invoice should report 260 (520 * 2 / 4)
		self.assertEqual(self.get_invoice_buying_amount(sinv1.name), 260)
		self.assertEqual(self.get_invoice_buying_amount(sinv2.name), 260)

	def test_bundle_so_standalone_credit_note(self):
		"""A 1-bundle standalone credit note against an SO should report negative cost (-130)."""
		from erpnext.selling.doctype.sales_order.mapper import make_delivery_note
		from erpnext.selling.doctype.sales_order.test_sales_order import make_sales_order

		bundle = self.make_stocked_bundle()
		so = make_sales_order(
			customer=self.customer,
			company=self.company,
			warehouse=self.warehouse,
			item=bundle,
			qty=4,
			rate=500,
		)
		make_delivery_note(so.name).submit()

		# Create standalone credit note for 1 bundle linked to the SO
		cr_note = self.create_sales_invoice(
			qty=-1, rate=500, posting_date=nowdate(), do_not_save=True, do_not_submit=True
		)
		cr_note.is_return = 1
		cr_note.items[0].item_code = bundle
		cr_note.items[0].sales_order = so.name
		cr_note.items[0].so_detail = so.items[0].name
		cr_note.save().submit()

		filters = dict(
			company=self.company,
			from_date=nowdate(),
			to_date=nowdate(),
			sales_invoice=cr_note.name,
			include_returned_invoices=1,
		)
		_, data = execute(frappe._dict(filters, group_by="Invoice"))
		self.assertEqual(data[-1].buying_amount, -130)

	def test_bundle_so_with_fully_returned_delivery_credit_note(self):
		"""When a delivery is fully returned and a credit note is created against the SO,
		buying amount should report negative component cost (-520), not 0."""
		from erpnext.selling.doctype.sales_order.mapper import make_delivery_note
		from erpnext.selling.doctype.sales_order.test_sales_order import make_sales_order
		from erpnext.stock.doctype.delivery_note.mapper import make_sales_return as make_dn_return

		bundle = self.make_stocked_bundle()
		so = make_sales_order(
			customer=self.customer,
			company=self.company,
			warehouse=self.warehouse,
			item=bundle,
			qty=4,
			rate=500,
		)
		dnote = make_delivery_note(so.name).submit()
		make_dn_return(dnote.name).submit()

		cr_note = self.create_sales_invoice(
			qty=-4, rate=500, posting_date=nowdate(), do_not_save=True, do_not_submit=True
		)
		cr_note.is_return = 1
		cr_note.items[0].item_code = bundle
		cr_note.items[0].sales_order = so.name
		cr_note.items[0].so_detail = so.items[0].name
		cr_note.save().submit()

		filters = dict(
			company=self.company,
			from_date=nowdate(),
			to_date=nowdate(),
			sales_invoice=cr_note.name,
			include_returned_invoices=1,
		)
		_, data = execute(frappe._dict(filters, group_by="Invoice"))
		self.assertEqual(data[-1].buying_amount, -520)

	def test_so_non_bundle_skips_bundle_delivery_query(self):
		"""Non-bundle Sales Order invoices should not query bundle deliveries even when bundles exist."""
		from erpnext.selling.doctype.sales_order.mapper import make_delivery_note, make_sales_invoice
		from erpnext.selling.doctype.sales_order.test_sales_order import make_sales_order

		bundle = self.make_stocked_bundle()
		self.create_delivery_note(item=bundle, qty=1, rate=500)

		item = create_item("_Test Gross Profit Regular SO Item").name
		make_stock_entry(company=self.company, item_code=item, target=self.warehouse, qty=2, basic_rate=100)
		so = make_sales_order(
			customer=self.customer, company=self.company, warehouse=self.warehouse, item=item, qty=2, rate=200
		)
		make_delivery_note(so.name).submit()
		sinv = make_sales_invoice(so.name).submit()

		with patch.object(frappe.db, "sql", wraps=frappe.db.sql) as sql:
			self.assertEqual(self.get_invoice_buying_amount(sinv.name), 200)

		so_bundle_queries = [
			call
			for call in sql.call_args_list
			if "Delivery Note Item" in str(call.args[0])
			and "so_detail" in str(call.args[0])
			and "against_sales_invoice" in str(call.args[0])
		]
		self.assertFalse(so_bundle_queries)

	def test_sales_order_delivered_in_parts_uses_qty_weighted_rate(self):
		from erpnext.selling.doctype.sales_order.mapper import make_delivery_note, make_sales_invoice
		from erpnext.selling.doctype.sales_order.test_sales_order import make_sales_order

		item = create_item("_Test Gross Profit Partly Delivered Item").name
		make_stock_entry(company=self.company, item_code=item, target=self.warehouse, qty=1, basic_rate=100)
		so = make_sales_order(
			customer=self.customer, company=self.company, warehouse=self.warehouse, item=item, qty=4
		)

		delivered_value = 0
		for qty in (1, 3):
			make_stock_entry(
				company=self.company, item_code=item, target=self.warehouse, qty=qty, basic_rate=300
			)
			dnote = make_delivery_note(so.name)
			dnote.items[0].qty = qty
			dnote.submit()
			delivered_value += dnote.items[0].stock_qty * dnote.items[0].incoming_rate
		sinv = make_sales_invoice(so.name).submit()

		self.assertEqual(self.get_invoice_buying_amount(sinv.name), flt(delivered_value, 2))

	def test_sales_order_with_fully_returned_delivery_uses_valuation_rate(self):
		from erpnext.selling.doctype.sales_order.mapper import make_delivery_note
		from erpnext.selling.doctype.sales_order.test_sales_order import make_sales_order
		from erpnext.stock.doctype.delivery_note.mapper import make_sales_return

		item = create_item("_Test Gross Profit Returned Delivery Item").name
		make_stock_entry(company=self.company, item_code=item, target=self.warehouse, qty=2, basic_rate=100)
		so = make_sales_order(
			customer=self.customer, company=self.company, warehouse=self.warehouse, item=item, qty=2, rate=100
		)
		dnote = make_delivery_note(so.name).submit()
		# full return restores the stock and leaves the summed delivered qty for the SO line at zero
		make_sales_return(dnote.name).submit()

		# a fully returned SO has nothing left to bill, so link the invoice row to the SO line directly
		# to exercise the zero-delivered-qty fallback to the valuation rate
		sinv = create_sales_invoice(
			company=self.company,
			customer=self.customer,
			item_code=item,
			qty=2,
			rate=100,
			warehouse=self.warehouse,
			cost_center=self.cost_center,
			debit_to=self.debit_to,
			income_account=self.income_account,
			expense_account=self.expense_account,
			do_not_save=True,
		)
		sinv.items[0].sales_order = so.name
		sinv.items[0].so_detail = so.items[0].name
		sinv.submit()

		self.assertEqual(self.get_invoice_buying_amount(sinv.name), 200)

	def test_payment_term_group_keeps_invoice_without_schedule(self):
		item = create_item("_Test Gross Profit No Terms Item", is_stock_item=0).name
		sinv = create_sales_invoice(
			company=self.company,
			customer=self.customer,
			item_code=item,
			rate=500,
			cost_center=self.cost_center,
			debit_to=self.debit_to,
			income_account=self.income_account,
			expense_account=self.expense_account,
		)
		# POS invoices have no payment schedule
		frappe.db.delete("Payment Schedule", {"parent": sinv.name})

		filters = dict(company=self.company, from_date=nowdate(), to_date=nowdate(), sales_invoice=sinv.name)
		_, data = execute(frappe._dict(filters, group_by="Payment Term"))

		self.assertEqual(data[-1][1], 500)

	def test_project_group_uses_item_project(self):
		project = frappe.get_doc(
			{"doctype": "Project", "project_name": "_Test Gross Profit Project", "company": self.company}
		).insert()
		sinv = self.create_sales_invoice(rate=500, do_not_save=True)
		sinv.items[0].project = project.name
		sinv.submit()

		filters = dict(company=self.company, from_date=nowdate(), to_date=nowdate(), project=[project.name])
		_, data = execute(frappe._dict(filters, group_by="Project"))

		self.assertEqual(data[0][0], project.name)
		self.assertEqual(data[-1][1], 500)

	def test_undelivered_invoices_use_valuation_rate_of_their_date(self):
		item = create_item("_Test Gross Profit Moving Average Item")
		item.db_set("valuation_method", "Moving Average")
		earlier_date = add_days(nowdate(), -8)

		invoices = []
		for posting_date, rate in ((earlier_date, 100), (nowdate(), 300)):
			make_stock_entry(
				company=self.company,
				item_code=item.name,
				target=self.warehouse,
				qty=2,
				basic_rate=rate,
				posting_date=posting_date,
			)
			sinv = self.create_sales_invoice(qty=2, rate=500, posting_date=posting_date, do_not_save=True)
			sinv.items[0].item_code = item.name
			invoices.append(sinv.submit())

		filters = dict(company=self.company, from_date=earlier_date, to_date=nowdate(), item_code=item.name)
		with patch.object(
			gross_profit, "_get_incoming_rate", wraps=gross_profit._get_incoming_rate
		) as rate_lookup:
			_, data = execute(frappe._dict(filters, group_by="Invoice"))
		buying_amounts = {row.sales_invoice: row.buying_amount for row in data if row.indent == 0}

		self.assertEqual(buying_amounts[invoices[0].name], 200)
		self.assertEqual(buying_amounts[invoices[1].name], 400)
		self.assertTrue(rate_lookup.call_args_list)
		self.assertTrue(all(call.args[0].get("item_code") for call in rate_lookup.call_args_list))

	def test_invoice_warehouse_changed_after_mapping_from_delivery_note(self):
		item = create_item("_Test Gross Profit Warehouse Item").name
		for warehouse in (self.warehouse, self.finished_warehouse):
			make_stock_entry(company=self.company, item_code=item, target=warehouse, qty=5, basic_rate=100)

		dnote = self.create_delivery_note(item=item, qty=4, rate=200)
		sinv = make_sales_invoice(dnote.name)
		sinv.items[0].warehouse = self.finished_warehouse
		sinv.save().submit()

		self.assertEqual(self.get_invoice_buying_amount(sinv.name), 400)

	def test_non_stock_item_uses_discounted_purchase_rate(self):
		from erpnext.accounts.doctype.purchase_invoice.test_purchase_invoice import make_purchase_invoice

		item = create_item("_Test Gross Profit Discounted Service", is_stock_item=0).name
		purchase_invoice = make_purchase_invoice(
			item_code=item, qty=10, rate=100, cost_center=self.cost_center, do_not_save=True
		)
		purchase_invoice.additional_discount_percentage = 10
		purchase_invoice.submit()

		sinv = self.create_sales_invoice(rate=200, do_not_save=True)
		sinv.items[0].item_code = item
		sinv.submit()

		self.assertEqual(self.get_invoice_buying_amount(sinv.name), 90)

	def make_stocked_bundle(self):
		"""Bundle of one unit each of two components valued at 100 and 30."""
		components = []
		for rate in (100, 30):
			item = create_item(f"_Test Gross Profit Bundle Component {rate}").name
			make_stock_entry(
				company=self.company, item_code=item, target=self.warehouse, qty=20, basic_rate=rate
			)
			components.append(item)

		bundle = create_item("_Test Gross Profit Bundle", is_stock_item=0).name
		make_product_bundle(bundle, components)
		return bundle

	def get_invoice_buying_amount(self, sales_invoice):
		filters = dict(
			company=self.company, from_date=nowdate(), to_date=nowdate(), sales_invoice=sales_invoice
		)
		_, data = execute(frappe._dict(filters, group_by="Invoice"))
		return data[-1].buying_amount
