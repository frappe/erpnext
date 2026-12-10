import frappe
from frappe.desk.form.save import savedocs
from frappe.utils import flt

from erpnext.buying.doctype.purchase_order.test_purchase_order import create_purchase_order
from erpnext.controllers.sales_and_purchase_return import make_return_doc
from erpnext.controllers.taxes_and_totals import get_itemised_tax_breakup_data
from erpnext.tests.utils import ERPNextTestSuite, change_settings


class TestTaxesAndTotals(ERPNextTestSuite):
	def setUp(self):
		self.doc = frappe.get_doc(
			{
				"doctype": "Sales Invoice",
				"customer": "_Test Customer",
				"company": "_Test Company",
				"currency": "INR",
				"conversion_rate": 1,
				"items": [
					{
						"item_code": "_Test Item",
						"qty": 1,
						"rate": 100,
						"income_account": "Sales - _TC",
						"expense_account": "Cost of Goods Sold - _TC",
						"cost_center": "_Test Cost Center - _TC",
					}
				],
				"taxes": [],
			}
		)

	def test_item_wise_tax_detail(self):
		# Test On Net Total
		self.doc.append(
			"taxes",
			{
				"charge_type": "On Net Total",
				"account_head": "_Test Account VAT - _TC",
				"cost_center": "_Test Cost Center - _TC",
				"description": "VAT",
				"rate": 10,
			},
		)

		# Test On Previous Row Amount
		self.doc.append(
			"taxes",
			{
				"charge_type": "On Previous Row Amount",
				"account_head": "_Test Account Service Tax - _TC",
				"cost_center": "_Test Cost Center - _TC",
				"description": "Service Tax",
				"rate": 14,
				"row_id": 1,
			},
		)

		# Test On Previous Row Total
		self.doc.append(
			"taxes",
			{
				"charge_type": "On Previous Row Total",
				"account_head": "_Test Account Customs Duty - _TC",
				"cost_center": "_Test Cost Center - _TC",
				"description": "Customs Duty",
				"rate": 5,
				"row_id": 2,
			},
		)

		# Test On Item Quantity
		self.doc.append(
			"taxes",
			{
				"charge_type": "On Item Quantity",
				"account_head": "_Test Account Shipping Charges - _TC",
				"cost_center": "_Test Cost Center - _TC",
				"description": "Shipping",
				"rate": 50,
			},
		)
		self.doc.save()

		expected_values = [
			{
				"item_row": self.doc.items[0].name,
				"tax_row": self.doc.taxes[0].name,
				"rate": 10.0,
				"amount": 10.0,
				"taxable_amount": 100.0,
			},
			{
				"item_row": self.doc.items[0].name,
				"tax_row": self.doc.taxes[1].name,
				"rate": 14.0,
				"amount": 1.4,
				"taxable_amount": 10.0,
			},
			{
				"item_row": self.doc.items[0].name,
				"tax_row": self.doc.taxes[2].name,
				"rate": 5.0,
				"amount": 5.57,
				"taxable_amount": 111.4,
			},
			{
				"item_row": self.doc.items[0].name,
				"tax_row": self.doc.taxes[3].name,
				"rate": 50.0,
				"amount": 50.0,
				"taxable_amount": 0.0,
			},
		]

		actual_values = [
			{
				"item_row": row.item_row,
				"tax_row": row.tax_row,
				"rate": row.rate,
				"amount": row.amount,
				"taxable_amount": row.taxable_amount,
			}
			for row in self.doc.item_wise_tax_details
		]

		self.assertEqual(actual_values, expected_values)

	def test_update_after_submit_with_item_wise_tax_details(self):
		po = create_purchase_order(do_not_save=True)
		po.append(
			"taxes",
			{
				"charge_type": "On Net Total",
				"account_head": "_Test Account Excise Duty - _TC",
				"cost_center": "_Test Cost Center - _TC",
				"description": "Excise Duty",
				"rate": 10,
			},
		)
		po.set_missing_values()
		po.insert()
		po.submit()

		details = [(d.item_row, d.tax_row, d.amount) for d in po.item_wise_tax_details]
		self.assertTrue(details)

		# like the form, send the submitted document back for Update instead of calling save()
		data = po.as_dict()
		data["group_same_items"] = 1

		response = frappe.local.response
		self.addCleanup(setattr, frappe.local, "response", response)
		self.addCleanup(frappe.clear_messages)

		savedocs(data, "Update")

		po.reload()
		self.assertEqual(po.group_same_items, 1)
		self.assertEqual([(d.item_row, d.tax_row, d.amount) for d in po.item_wise_tax_details], details)

	@change_settings("Selling Settings", {"allow_multiple_items": 1})
	def test_item_wise_tax_detail_high_conversion_rate(self):
		"""
		With a high conversion rate (e.g. USD -> KRW ~1300), independently rounding
		each item's base tax amount causes per-item errors that accumulate and exceed
		the 0.5-unit safety threshold, raising a validation error.

		Error diffusion fixes this: the cumulative base total after the last item
		equals base_tax_amount_after_discount_amount exactly, so the sum of all
		per-item amounts is always exact regardless of item count or rate magnitude.

		Analytically with conversion_rate=1300, rate=7.77 x3 items, VAT 16%:
		per-item txn tax = 1.2432
		OLD independent: flt(1.2432 * 1300, 2) = 1616.16 -> sum 4848.48
		expected base:   flt(flt(3.7296, 2) * 1300, 0) = flt(3.73 * 1300, 0) = 4849
		diff = 0.52 -> exceeds 0.5 threshold -> would throw with old code
		"""
		doc = frappe.get_doc(
			{
				"doctype": "Sales Invoice",
				"customer": "_Test Customer",
				"company": "_Test Company",
				"currency": "USD",
				"debit_to": "_Test Receivable USD - _TC",
				"conversion_rate": 1300,
				"items": [
					{
						"item_code": "_Test Item",
						"qty": 1,
						"rate": 7.77,
						"income_account": "Sales - _TC",
						"expense_account": "Cost of Goods Sold - _TC",
						"cost_center": "_Test Cost Center - _TC",
					},
					{
						"item_code": "_Test Item",
						"qty": 1,
						"rate": 7.77,
						"income_account": "Sales - _TC",
						"expense_account": "Cost of Goods Sold - _TC",
						"cost_center": "_Test Cost Center - _TC",
					},
					{
						"item_code": "_Test Item",
						"qty": 1,
						"rate": 7.77,
						"income_account": "Sales - _TC",
						"expense_account": "Cost of Goods Sold - _TC",
						"cost_center": "_Test Cost Center - _TC",
					},
				],
				"taxes": [
					{
						"charge_type": "On Net Total",
						"account_head": "_Test Account VAT - _TC",
						"cost_center": "_Test Cost Center - _TC",
						"description": "VAT",
						"rate": 16,
					},
					{
						"charge_type": "On Previous Row Amount",
						"account_head": "_Test Account Service Tax - _TC",
						"cost_center": "_Test Cost Center - _TC",
						"description": "Service Tax",
						"rate": 10,
						"row_id": 1,
					},
				],
			}
		)
		doc.save()

		details_by_tax = {}
		for detail in doc.item_wise_tax_details:
			bucket = details_by_tax.setdefault(detail.tax_row, 0.0)
			details_by_tax[detail.tax_row] = bucket + detail.amount

		for tax in doc.taxes:
			self.assertEqual(details_by_tax[tax.name], tax.base_tax_amount_after_discount_amount)

	@change_settings("Selling Settings", {"allow_multiple_items": 1})
	def test_rounding_in_item_wise_tax_details(self):
		"""
		This test verifies the amounts are properly rounded.
		"""
		doc = frappe.get_doc(
			{
				"doctype": "Sales Invoice",
				"customer": "_Test Customer",
				"company": "_Test Company",
				"currency": "INR",
				"conversion_rate": 1,
				"items": [
					{
						"item_code": "_Test Item",
						"qty": 5,
						"rate": 20,
						"income_account": "Sales - _TC",
						"expense_account": "Cost of Goods Sold - _TC",
						"cost_center": "_Test Cost Center - _TC",
					},
					{
						"item_code": "_Test Item",
						"qty": 3,
						"rate": 19,
						"income_account": "Sales - _TC",
						"expense_account": "Cost of Goods Sold - _TC",
						"cost_center": "_Test Cost Center - _TC",
					},
					{
						"item_code": "_Test Item",
						"qty": 1,
						"rate": 1000,
						"income_account": "Sales - _TC",
						"expense_account": "Cost of Goods Sold - _TC",
						"cost_center": "_Test Cost Center - _TC",
					},
				],
				"taxes": [
					{
						"charge_type": "On Net Total",
						"account_head": "_Test Account VAT - _TC",
						"cost_center": "_Test Cost Center - _TC",
						"description": "VAT",
						"rate": 9,
					},
				],
			}
		)
		doc.save()

		# item 1: taxable=100, tax=9.0; item 2: taxable=57, tax=5.13; item 3: taxable=1000, tax=90.0
		# error diffusion: 14.13 - 9.0 = 5.130000000000001 without rounding
		for detail in doc.item_wise_tax_details:
			self.assertEqual(detail.amount, flt(detail.amount, detail.precision("amount")))

	def test_item_wise_tax_detail_with_multi_currency_with_single_item(self):
		"""
		When the tax amount (in transaction currency) has more decimals than
		the field precision, rounding must happen *before* multiplying by
		conversion_rate — the same order used by _set_in_company_currency.
		"""
		doc = frappe.get_doc(
			{
				"doctype": "Sales Invoice",
				"customer": "_Test Customer",
				"company": "_Test Company",
				"currency": "USD",
				"debit_to": "_Test Receivable USD - _TC",
				"conversion_rate": 129.99,
				"items": [
					{
						"item_code": "_Test Item",
						"qty": 1,
						"rate": 47.41,
						"income_account": "Sales - _TC",
						"expense_account": "Cost of Goods Sold - _TC",
						"cost_center": "_Test Cost Center - _TC",
					}
				],
				"taxes": [
					{
						"charge_type": "On Net Total",
						"account_head": "_Test Account VAT - _TC",
						"cost_center": "_Test Cost Center - _TC",
						"description": "VAT",
						"rate": 16,
					},
				],
			}
		)
		doc.save()

		tax = doc.taxes[0]
		detail = doc.item_wise_tax_details[0]
		self.assertEqual(detail.amount, tax.base_tax_amount_after_discount_amount)

	@change_settings("Selling Settings", {"allow_multiple_items": 1})
	def test_not_applicable_tax_in_item_tax_template(self):
		"""Test that items with 'not applicable' tax don't contribute to net amount of that tax."""
		template_7pct = frappe.get_doc(
			{
				"doctype": "Item Tax Template",
				"title": "_Test VAT 7% Template",
				"company": "_Test Company",
				"taxes": [
					{
						"tax_type": "_Test Account VAT - _TC",
						"tax_rate": 7,
					},
					{
						"tax_type": "_Test Account Service Tax - _TC",
						"tax_rate": 0,
						"not_applicable": 1,
					},
				],
			}
		).insert(ignore_if_duplicate=True)

		template_19pct = frappe.get_doc(
			{
				"doctype": "Item Tax Template",
				"title": "_Test VAT 19% Template",
				"company": "_Test Company",
				"taxes": [
					{
						"tax_type": "_Test Account VAT - _TC",
						"tax_rate": 0,
					},
					{
						"tax_type": "_Test Account Service Tax - _TC",
						"tax_rate": 19,
					},
				],
			}
		).insert(ignore_if_duplicate=True)

		self.doc.items[0].item_tax_template = template_7pct.name

		self.doc.append(
			"items",
			{
				"item_code": "_Test Item",
				"qty": 1,
				"rate": 100,
				"income_account": "Sales - _TC",
				"expense_account": "Cost of Goods Sold - _TC",
				"cost_center": "_Test Cost Center - _TC",
				"item_tax_template": template_19pct.name,
			},
		)

		self.doc.append(
			"taxes",
			{
				"charge_type": "On Net Total",
				"account_head": "_Test Account VAT - _TC",
				"cost_center": "_Test Cost Center - _TC",
				"description": "VAT 7%",
				"rate": 7,
			},
		)

		self.doc.append(
			"taxes",
			{
				"charge_type": "On Net Total",
				"account_head": "_Test Account Service Tax - _TC",
				"cost_center": "_Test Cost Center - _TC",
				"description": "VAT 19%",
				"rate": 19,
			},
		)

		self.doc.save()

		# VAT 7%: Both items contribute (Item 2 has 0% rate, not "not applicable")
		self.assertEqual(self.doc.taxes[0].net_amount, 200.0)
		# Service Tax 19%: Only Item 2 contributes (Item 1 has not_applicable)
		self.assertEqual(self.doc.taxes[1].net_amount, 100.0)

		expected_values = [
			{
				"item_row": self.doc.items[0].name,
				"tax_row": self.doc.taxes[0].name,
				"rate": 7.0,
				"amount": 7.0,
				"taxable_amount": 100.0,
			},
			{
				"item_row": self.doc.items[1].name,
				"tax_row": self.doc.taxes[0].name,
				"rate": 0.0,
				"amount": 0.0,
				"taxable_amount": 100.0,
			},
			{
				"item_row": self.doc.items[1].name,
				"tax_row": self.doc.taxes[1].name,
				"rate": 19.0,
				"amount": 19.0,
				"taxable_amount": 100.0,
			},
		]

		actual_values = [
			{
				"item_row": row.item_row,
				"tax_row": row.tax_row,
				"rate": row.rate,
				"amount": row.amount,
				"taxable_amount": row.taxable_amount,
			}
			for row in self.doc.item_wise_tax_details
		]

		self.assertEqual(actual_values, expected_values)

	def test_not_applicable_tax_in_item_tax_template_with_different_items(self):
		"""Test that items with 'not applicable' tax don't contribute to net amount of that tax."""
		template_7pct = frappe.get_doc(
			{
				"doctype": "Item Tax Template",
				"title": "_Test VAT 7% Template",
				"company": "_Test Company",
				"taxes": [
					{
						"tax_type": "_Test Account VAT - _TC",
						"tax_rate": 7,
					},
					{
						"tax_type": "_Test Account Service Tax - _TC",
						"tax_rate": 0,
						"not_applicable": 1,
					},
				],
			}
		).insert(ignore_if_duplicate=True)

		template_19pct = frappe.get_doc(
			{
				"doctype": "Item Tax Template",
				"title": "_Test VAT 19% Template",
				"company": "_Test Company",
				"taxes": [
					{
						"tax_type": "_Test Account VAT - _TC",
						"tax_rate": 0,
						"not_applicable": 1,
					},
					{
						"tax_type": "_Test Account Service Tax - _TC",
						"tax_rate": 19,
					},
				],
			}
		).insert(ignore_if_duplicate=True)

		self.doc.items[0].item_tax_template = template_7pct.name

		self.doc.append(
			"items",
			{
				"item_code": "_Test Item 2",
				"qty": 1,
				"rate": 100,
				"income_account": "Sales - _TC",
				"expense_account": "Cost of Goods Sold - _TC",
				"cost_center": "_Test Cost Center - _TC",
				"item_tax_template": template_19pct.name,
			},
		)

		self.doc.append(
			"taxes",
			{
				"charge_type": "On Net Total",
				"account_head": "_Test Account VAT - _TC",
				"cost_center": "_Test Cost Center - _TC",
				"description": "VAT 7%",
				"rate": 0,
			},
		)

		self.doc.append(
			"taxes",
			{
				"charge_type": "On Net Total",
				"account_head": "_Test Account Service Tax - _TC",
				"cost_center": "_Test Cost Center - _TC",
				"description": "VAT 19%",
				"rate": 0,
			},
		)

		self.doc.save()

		# VAT 7%: Only Item 1 contributes (Item 2 has not_applicable)
		self.assertEqual(self.doc.taxes[0].net_amount, 100.0)
		# Service Tax 19%: Only Item 2 contributes (Item 1 has not_applicable)
		self.assertEqual(self.doc.taxes[1].net_amount, 100.0)

		expected_values = [
			{
				"item_row": self.doc.items[0].name,
				"tax_row": self.doc.taxes[0].name,
				"rate": 7.0,
				"amount": 7.0,
				"taxable_amount": 100.0,
			},
			{
				"item_row": self.doc.items[1].name,
				"tax_row": self.doc.taxes[1].name,
				"rate": 19.0,
				"amount": 19.0,
				"taxable_amount": 100.0,
			},
		]

		actual_values = [
			{
				"item_row": row.item_row,
				"tax_row": row.tax_row,
				"rate": row.rate,
				"amount": row.amount,
				"taxable_amount": row.taxable_amount,
			}
			for row in self.doc.item_wise_tax_details
		]

		self.assertEqual(actual_values, expected_values)

	@change_settings("Selling Settings", {"allow_multiple_items": 1})
	def test_actual_tax_with_zero_net_total(self):
		self.doc.items[0].rate = 0
		self.doc.append(
			"items",
			{
				"item_code": "_Test Item",
				"qty": 1,
				"rate": 0,
				"income_account": "Sales - _TC",
				"expense_account": "Cost of Goods Sold - _TC",
				"cost_center": "_Test Cost Center - _TC",
			},
		)
		self.doc.append(
			"taxes",
			{
				"charge_type": "Actual",
				"account_head": "_Test Account VAT - _TC",
				"cost_center": "_Test Cost Center - _TC",
				"description": "VAT",
				"tax_amount": 10,
			},
		)
		self.doc.save()

		self.assertEqual(self.doc.net_total, 0)
		self.assertEqual(self.doc.taxes[0].tax_amount, 10)
		self.assertEqual(self.doc.grand_total, 10)

		# the whole amount lands on the last item row
		self.assertEqual([row.taxable_amount for row in self.doc.item_wise_tax_details], [0, 0])
		self.assertEqual([row.amount for row in self.doc.item_wise_tax_details], [0, 10])

		tax_breakup = get_itemised_tax_breakup_data(self.doc)
		self.assertEqual(tax_breakup[0]["VAT"].tax_amount, 10)

	def make_doc_with_exempt_last_item(self, rates):
		template = frappe.get_doc(
			{
				"doctype": "Item Tax Template",
				"title": "_Test VAT Not Applicable",
				"company": "_Test Company",
				"taxes": [{"tax_type": "_Test Account VAT - _TC", "tax_rate": 0, "not_applicable": 1}],
			}
		).insert(ignore_if_duplicate=True)

		self.doc.items[0].rate = rates[0]
		self.doc.append(
			"items",
			{
				"item_code": "_Test Item",
				"qty": 1,
				"rate": rates[1],
				"income_account": "Sales - _TC",
				"expense_account": "Cost of Goods Sold - _TC",
				"cost_center": "_Test Cost Center - _TC",
				"item_tax_template": template.name,
			},
		)
		self.doc.append(
			"taxes",
			{
				"charge_type": "Actual",
				"account_head": "_Test Account VAT - _TC",
				"cost_center": "_Test Cost Center - _TC",
				"description": "VAT",
				"tax_amount": 10,
			},
		)
		self.doc.save()
		return self.doc

	@change_settings("Selling Settings", {"allow_multiple_items": 1})
	def test_actual_tax_skips_not_applicable_item(self):
		doc = self.make_doc_with_exempt_last_item([100, 100])

		self.assertEqual(doc.taxes[0].tax_amount, 10)
		self.assertEqual(len(doc.item_wise_tax_details), 1)
		self.assertEqual(doc.item_wise_tax_details[0].item_row, doc.items[0].name)
		self.assertEqual(doc.item_wise_tax_details[0].amount, 10)

	@change_settings("Selling Settings", {"allow_multiple_items": 1})
	def test_actual_tax_with_zero_value_items_and_not_applicable_item(self):
		doc = self.make_doc_with_exempt_last_item([0, 0])

		self.assertEqual(doc.net_total, 0)
		self.assertEqual(doc.grand_total, 10)
		self.assertEqual(len(doc.item_wise_tax_details), 1)
		self.assertEqual(doc.item_wise_tax_details[0].item_row, doc.items[0].name)
		self.assertEqual(doc.item_wise_tax_details[0].amount, 10)

	def make_doc_with_cascading_tax(self, charge_type):
		exempt_from = {}
		for title, account in [
			("_Test Service Tax Not Applicable", "_Test Account Service Tax - _TC"),
			("_Test VAT Not Applicable", "_Test Account VAT - _TC"),
		]:
			exempt_from[account] = frappe.get_doc(
				{
					"doctype": "Item Tax Template",
					"title": title,
					"company": "_Test Company",
					"taxes": [{"tax_type": account, "tax_rate": 0, "not_applicable": 1}],
				}
			).insert(ignore_if_duplicate=True)

		self.doc.items[0].item_tax_template = exempt_from["_Test Account Service Tax - _TC"].name
		self.doc.append(
			"items",
			{
				"item_code": "_Test Item",
				"qty": 1,
				"rate": 100,
				"income_account": "Sales - _TC",
				"expense_account": "Cost of Goods Sold - _TC",
				"cost_center": "_Test Cost Center - _TC",
				"item_tax_template": exempt_from["_Test Account VAT - _TC"].name,
			},
		)
		self.doc.extend(
			"taxes",
			[
				{
					"charge_type": "Actual",
					"account_head": "_Test Account VAT - _TC",
					"cost_center": "_Test Cost Center - _TC",
					"description": "VAT",
					"tax_amount": 10,
				},
				{
					"charge_type": charge_type,
					"row_id": 1,
					"account_head": "_Test Account Service Tax - _TC",
					"cost_center": "_Test Cost Center - _TC",
					"description": "Service Tax",
					"rate": 10,
				},
			],
		)
		self.doc.disable_rounded_total = 1
		self.doc.save()
		self.doc.submit()
		return self.doc

	def get_gl_map(self, doc):
		gl_entries = frappe.get_all(
			"GL Entry",
			filters={"voucher_type": doc.doctype, "voucher_no": doc.name, "is_cancelled": 0},
			fields=["account", "debit", "credit"],
		)
		return {d.account: d.debit - d.credit for d in gl_entries}

	@change_settings("Selling Settings", {"allow_multiple_items": 1})
	def test_actual_tax_cascading_on_previous_row_total(self):
		doc = self.make_doc_with_cascading_tax("On Previous Row Total")

		# exempt item 2 gets no VAT share, so service tax is 10% of 100
		self.assertEqual(doc.taxes[1].tax_amount, 10)
		self.assertEqual(doc.grand_total, 220)

		gl_map = self.get_gl_map(doc)
		self.assertEqual(gl_map["_Test Account VAT - _TC"], -10)
		self.assertEqual(gl_map["_Test Account Service Tax - _TC"], -10)
		self.assertEqual(gl_map[doc.debit_to], 220)

	@change_settings("Selling Settings", {"allow_multiple_items": 1})
	def test_actual_tax_cascading_on_previous_row_amount(self):
		doc = self.make_doc_with_cascading_tax("On Previous Row Amount")

		# exempt item 2 has no VAT amount to charge service tax on
		self.assertEqual(doc.taxes[1].tax_amount, 0)
		self.assertEqual(doc.grand_total, 210)

		gl_map = self.get_gl_map(doc)
		self.assertEqual(gl_map["_Test Account VAT - _TC"], -10)
		self.assertNotIn("_Test Account Service Tax - _TC", gl_map)
		self.assertEqual(gl_map[doc.debit_to], 210)

	def make_full_return(self, doc):
		return_doc = make_return_doc(doc.doctype, doc.name)
		return_doc.save()
		return_doc.submit()
		return return_doc

	@change_settings("Selling Settings", {"allow_multiple_items": 1})
	def test_full_return_reverses_actual_tax_cascading_rows(self):
		doc = self.make_doc_with_cascading_tax("On Previous Row Total")
		return_doc = self.make_full_return(doc)

		self.assertEqual(return_doc.taxes[1].tax_amount, -10)
		self.assertEqual(return_doc.grand_total, -220)

		gl_map = self.get_gl_map(doc)
		for account, amount in self.get_gl_map(return_doc).items():
			self.assertEqual(gl_map[account] + amount, 0)

	@change_settings("Selling Settings", {"allow_multiple_items": 1})
	def test_full_return_recomputes_cascading_rows_of_old_split_invoice(self):
		doc = self.make_doc_with_cascading_tax("On Previous Row Total")
		# amounts as saved by the old split, where the exempt item took a VAT share
		doc.taxes[1].db_set({"tax_amount": 10.5, "total": 220.5})
		doc.db_set("grand_total", 220.5)

		return_doc = self.make_full_return(doc)

		# the return uses the new split, it does not copy the original amounts
		self.assertEqual(return_doc.taxes[1].tax_amount, -10)
		self.assertEqual(return_doc.grand_total, -220)
