# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and contributors
# License: GNU General Public License v3. See license.txt

"""Shared warehouse helpers for the quality test suites."""

import frappe

from erpnext.tests.utils import ERPNextTestSuite


def ensure_quality_warehouse_type():
	if not frappe.db.exists("Warehouse Type", "Quality"):
		frappe.get_doc({"doctype": "Warehouse Type", "name": "Quality"}).insert(ignore_permissions=True)


def make_warehouse(name, warehouse_type=None, quality_warehouse=None):
	full = f"{name} - _TC"
	if not frappe.db.exists("Warehouse", full):
		frappe.get_doc(
			{
				"doctype": "Warehouse",
				"warehouse_name": name,
				"company": "_Test Company",
				"warehouse_type": warehouse_type,
				"quality_warehouse": quality_warehouse,
			}
		).insert(ignore_permissions=True)
	return full


class TestQualityWarehouseConfiguration(ERPNextTestSuite):
	def test_quality_warehouse_target_must_be_quality_type(self):
		ensure_quality_warehouse_type()
		plain_target = make_warehouse("_Test QW Plain Target")  # no warehouse type
		store = frappe.get_doc("Warehouse", make_warehouse("_Test QW Config Store"))

		# pointing at an untyped warehouse would route stock into an unlocked
		# destination and break submission downstream — refused at config time
		store.quality_warehouse = plain_target
		self.assertRaises(frappe.ValidationError, store.save)

		store.reload()
		store.quality_warehouse = make_warehouse("_Test QW Typed Target", warehouse_type="Quality")
		store.save()

	def test_quality_warehouse_must_belong_to_the_same_company(self):
		from erpnext.stock.doctype.warehouse.test_warehouse import create_warehouse

		ensure_quality_warehouse_type()
		other_company_qc = create_warehouse(
			"_Test QW Other Company QC", {"warehouse_type": "Quality"}, company="_Test Company 1"
		)
		store = frappe.get_doc("Warehouse", make_warehouse("_Test QW Company Store"))

		# routing on submit moves stock into it after the company checks have run
		store.quality_warehouse = other_company_qc
		self.assertRaisesRegex(frappe.ValidationError, "belongs to", store.save)
