# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and Contributors
# License: GNU General Public License v3. See license.txt

from unittest.mock import patch

import frappe
from frappe.utils import flt

from erpnext.accounts.doctype.purchase_invoice.test_purchase_invoice import make_purchase_invoice
from erpnext.patches.v15_0.migrate_old_item_wise_tax_detail_data_to_table import (
	ItemTax,
	compile_docs,
	get_doc_details,
	get_items_for_docs,
)
from erpnext.tests.utils import ERPNextTestSuite

ITEM_COLUMN = ("Purchase Invoice Item", "apply_tds")
PARENT_COLUMN = ("Purchase Invoice", "base_tax_withholding_net_total")


class TestMigrateOldItemWiseTaxDetailData(ERPNextTestSuite):
	def test_withholding_is_allocated_when_legacy_columns_are_missing(self):
		"""Databases without the withholding columns must still spread an Actual TDS row over the items."""
		invoice = self.make_invoice()
		doc = self.compile_invoice(invoice, removed_columns={ITEM_COLUMN, PARENT_COLUMN})

		self.assertEqual({item.apply_tds for item in doc["items"]}, {1})
		self.assertEqual(doc.base_tax_withholding_net_total, 400)
		self.assertEqual(self.allocated_amounts(doc), [-30.0, -10.0])

	def test_withholding_base_skips_exempt_items_when_parent_column_is_missing(self):
		"""Without the parent column the base is the TDS items' total, so exempt items don't dilute it."""
		invoice = self.make_invoice()
		frappe.db.set_value("Purchase Invoice Item", invoice.items[1].name, "apply_tds", 0)
		doc = self.compile_invoice(invoice, removed_columns={PARENT_COLUMN})

		self.assertEqual(doc.base_tax_withholding_net_total, 100)
		self.assertEqual(self.allocated_amounts(doc), [-40.0, 0.0])

	def test_withholding_share_is_not_reused_by_later_actual_rows(self):
		"""An Actual row after the TDS row is still spread by each item's share of the net total."""
		invoice = self.make_invoice()
		frappe.db.set_value("Purchase Invoice Item", invoice.items[1].name, "apply_tds", 0)
		freight_row = frappe._dict(
			name="freight-row",
			parent=invoice.name,
			parenttype="Purchase Invoice",
			docstatus=1,
			charge_type="Actual",
			account_head="_Test Account Shipping Charges - _TC",
			rate=0,
			base_tax_amount_after_discount_amount=20,
			add_deduct_tax="Add",
		)
		doc = self.compile_invoice(invoice, removed_columns={PARENT_COLUMN}, extra_taxes=[freight_row])
		details = ItemTax().get_item_wise_tax_details(doc)

		amounts = {(row.tax_row, row.item_row): row.amount for row in details}
		first_item, second_item = (item.name for item in invoice.items)
		self.assertEqual(amounts[("tds-row", first_item)], -40.0)
		self.assertEqual(amounts[("tds-row", second_item)], 0.0)
		self.assertEqual(amounts[("freight-row", first_item)], 5.0)
		self.assertEqual(amounts[("freight-row", second_item)], 15.0)

	def test_item_amounts_add_up_to_the_posted_tax_after_rounding(self):
		"""Per-item rounding must not leave the item-wise total off from the posted tax row."""
		cases = [
			([33.33, 33.33, 33.34], 5.0),
			([-33.33, -33.33, -33.34], -5.0),  # credit note
			([0.3] * 7, 0.11),
			([0.3] * 100, 1.5),
		]
		for net_amounts, posted_tax in cases:
			with self.subTest(net_amounts=net_amounts[:3], lines=len(net_amounts)):
				details = ItemTax().get_item_wise_tax_details(self.make_rate_doc(net_amounts, posted_tax))
				amounts = [row.amount for row in details]

				self.assertEqual(flt(sum(amounts), 2), posted_tax)
				self.assertTrue(all(amount == flt(amount, 2) for amount in amounts))
				# no item takes a tax of the opposite sign to absorb the rounding
				self.assertTrue(all(amount * posted_tax >= 0 for amount in amounts))

	def test_exempt_items_keep_zero_tax_when_rounding_is_adjusted(self):
		"""Rounding differences stay on the taxable items, never on an exempt one."""
		item_tax_rates = [{"_Test Account VAT - _TC": 5}] * 2 + [{"_Test Account VAT - _TC": 0}]
		doc = self.make_rate_doc([10.1, 10.1, 50], 1.01, item_tax_rates=item_tax_rates)
		amounts = [row.amount for row in ItemTax().get_item_wise_tax_details(doc)]

		self.assertEqual(flt(sum(amounts), 2), 1.01)
		self.assertEqual(amounts[2], 0.0)
		self.assertTrue(all(amount > 0 for amount in amounts[:2]))

	def make_rate_doc(self, net_amounts, posted_tax, item_tax_rates=None):
		items = [
			frappe._dict(
				name=f"item-{idx}",
				item_code=f"_Test Item {idx}",
				base_net_amount=net_amount,
				item_tax_rate=frappe.as_json(item_tax_rates[idx]) if item_tax_rates else None,
			)
			for idx, net_amount in enumerate(net_amounts)
		]
		tax_row = frappe._dict(
			name="vat-row",
			parent="_Test Invoice",
			parenttype="Sales Invoice",
			docstatus=1,
			charge_type="On Net Total",
			account_head="_Test Account VAT - _TC",
			rate=5,
			base_tax_amount_after_discount_amount=posted_tax,
			item_wise_tax_detail=frappe.as_json({"_Test Item": [5, posted_tax]}),
			add_deduct_tax="Add",
		)
		return frappe._dict(
			company="_Test Company",
			tax_doctype="Sales Taxes and Charges",
			taxes=[tax_row],
			items=items,
			base_net_total=sum(net_amounts),
		)

	def make_invoice(self):
		invoice = make_purchase_invoice(qty=1, rate=100, do_not_submit=True)
		second_item = frappe.copy_doc(invoice.items[0])
		second_item.update({"item_code": "_Test Item 2", "item_name": "_Test Item 2", "rate": 300})
		invoice.append("items", second_item)
		invoice.items[0].apply_tds = 1
		invoice.items[1].apply_tds = 1
		invoice.submit()
		return invoice

	def compile_invoice(self, invoice, removed_columns, extra_taxes=()):
		has_column = frappe.db.has_column
		with patch.object(
			frappe.db,
			"has_column",
			side_effect=lambda doctype, column: (doctype, column) not in removed_columns
			and has_column(doctype, column),
		):
			items = get_items_for_docs([invoice.name], "Purchase Invoice")
			doc_info = get_doc_details([invoice.name], "Purchase Invoice")

		tds_row = frappe._dict(
			name="tds-row",
			parent=invoice.name,
			parenttype="Purchase Invoice",
			docstatus=1,
			charge_type="Actual",
			account_head="_Test Account Excise Duty - _TC",
			rate=0,
			base_tax_amount_after_discount_amount=40,
			add_deduct_tax="Deduct",
			is_tax_withholding_account=1,
		)
		return next(
			iter(
				compile_docs(
					doc_info, [tds_row, *extra_taxes], items, "Purchase Invoice", "Purchase Taxes and Charges"
				)
			)
		)

	def allocated_amounts(self, doc):
		return sorted(row.amount for row in ItemTax().get_item_wise_tax_details(doc))
