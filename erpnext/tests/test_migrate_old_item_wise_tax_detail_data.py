# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and Contributors
# License: GNU General Public License v3. See license.txt

from unittest.mock import patch

import frappe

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
	def test_actual_tax_uses_stored_item_amounts(self):
		doc = self.make_tax_doc(
			[("Item A", 100, None), ("Item B", 100, None)],
			charge_type="Actual",
			rate=0,
			tax_amount=10,
			item_wise_tax_detail={"Item A": [0, 5], "Item B": [0, 5]},
		)
		self.assertEqual(self.allocated_amounts(doc), [5.0, 5.0])

	def test_actual_tax_is_split_over_lines_of_the_same_item(self):
		doc = self.make_tax_doc(
			[("Item A", 100, None), ("Item A", 300, None), ("Item B", 100, None)],
			charge_type="Actual",
			rate=0,
			tax_amount=-25,
			item_wise_tax_detail={"Item A": [0, -20], "Item B": [0, -5]},
		)
		self.assertEqual(self.allocated_amounts(doc), [-15.0, -5.0, -5.0])

	def test_exempt_line_of_a_taxed_item_gets_no_tax(self):
		doc = self.make_tax_doc(
			[("Item A", 100, None), ("Item A", 100, {"_Test Account VAT - _TC": 0}), ("Item B", 200, None)],
			charge_type="On Net Total",
			rate=5,
			tax_amount=15,
			item_wise_tax_detail={"Item A": [0, 5], "Item B": [5, 10]},
		)
		self.assertEqual(self.allocated_amounts(doc), [0.0, 5.0, 10.0])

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

	def make_tax_doc(self, items, charge_type, rate, tax_amount, item_wise_tax_detail):
		tax_row = frappe._dict(
			name="vat-row",
			parent="_Test Invoice",
			parenttype="Purchase Invoice",
			docstatus=1,
			charge_type=charge_type,
			account_head="_Test Account VAT - _TC",
			rate=rate,
			base_tax_amount_after_discount_amount=tax_amount,
			item_wise_tax_detail=frappe.as_json(item_wise_tax_detail),
			add_deduct_tax="Add",
		)
		return frappe._dict(
			company="_Test Company",
			tax_doctype="Purchase Taxes and Charges",
			base_net_total=sum(net_amount for _, net_amount, _ in items),
			taxes=[tax_row],
			items=[
				frappe._dict(
					name=f"item-{idx}",
					item_code=item_code,
					base_net_amount=net_amount,
					qty=1,
					item_tax_rate=frappe.as_json(item_tax_rate or {}),
				)
				for idx, (item_code, net_amount, item_tax_rate) in enumerate(items)
			],
		)
