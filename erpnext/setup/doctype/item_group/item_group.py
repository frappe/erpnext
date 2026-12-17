# Copyright (c) 2021, Frappe Technologies Pvt. Ltd. and Contributors
# License: GNU General Public License v3. See license.txt


import frappe
from frappe import _
from frappe.permissions import has_user_permission
from frappe.utils.nestedset import NestedSet, get_root_of

from erpnext.accounts.default_accounts import (
	COST_OF_GOODS_SOLD,
	DEFERRED_EXPENSE,
	DEFERRED_REVENUE,
	EXPENSES_ADDED_TO_STOCK,
	EXPENSES_ADDED_TO_STOCK_CONTRA,
	INCOME,
	INVENTORY,
	PAYMENT_DISCOUNT,
	PROVISIONAL,
	PURCHASE_EXPENSE,
	PURCHASE_EXPENSE_CONTRA,
)
from erpnext.stock.services.quality_rule_validation import validate_quality_rules


class ItemGroup(NestedSet):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		from erpnext.stock.doctype.item_default.item_default import ItemDefault
		from erpnext.stock.doctype.item_quality_retest.item_quality_retest import ItemQualityRetest
		from erpnext.stock.doctype.item_quality_trigger.item_quality_trigger import ItemQualityTrigger
		from erpnext.stock.doctype.item_tax.item_tax import ItemTax
		from erpnext.stock.doctype.periodic_quality_check_summary.periodic_quality_check_summary import (
			PeriodicQualityCheckSummary,
		)
		from erpnext.stock.doctype.quality_trigger_summary.quality_trigger_summary import (
			QualityTriggerSummary,
		)

		applicable_periodic_checks: DF.Table[PeriodicQualityCheckSummary]
		applicable_quality_triggers: DF.Table[QualityTriggerSummary]
		image: DF.AttachImage | None
		is_group: DF.Check
		item_group_defaults: DF.Table[ItemDefault]
		item_group_name: DF.Data
		lft: DF.Int
		old_parent: DF.Link | None
		parent_item_group: DF.Link | None
		quality_retests: DF.Table[ItemQualityRetest]
		quality_triggers: DF.Table[ItemQualityTrigger]
		rgt: DF.Int
		taxes: DF.Table[ItemTax]
	# end: auto-generated types

	@property
	def applicable_quality_triggers(self):
		from erpnext.stock.services.quality_item_panel import applicable_quality_triggers

		return applicable_quality_triggers("Item Group", None if self.is_new() else self.name)

	@property
	def applicable_periodic_checks(self):
		from erpnext.stock.services.quality_item_panel import applicable_periodic_checks

		return applicable_periodic_checks("Item Group", None if self.is_new() else self.name)

	def validate(self):
		if not self.parent_item_group and not frappe.in_test:
			root = get_root_of(self.doctype)
			if root and root != self.name:
				self.parent_item_group = root
		self.validate_item_group_defaults()
		self.check_item_tax()
		validate_quality_rules(self)

	def check_item_tax(self):
		"""Check whether Tax Rate is not entered twice for same Tax Type"""
		check_list = []
		for d in self.get("taxes"):
			if d.item_tax_template:
				if (d.item_tax_template, d.tax_category) in check_list:
					frappe.throw(
						_("{0} entered twice {1} in Item Taxes").format(
							frappe.bold(d.item_tax_template),
							_("for tax category {0}").format(frappe.bold(d.tax_category))
							if d.tax_category
							else "",
						)
					)
				else:
					check_list.append((d.item_tax_template, d.tax_category))

	def on_update(self):
		NestedSet.on_update(self)
		self.validate_one_root()
		self.delete_child_item_groups_key()

	def on_trash(self):
		NestedSet.on_trash(self, allow_root_deletion=True)
		self.delete_child_item_groups_key()

	def delete_child_item_groups_key(self):
		frappe.cache().hdel("child_item_groups", self.name)

	def validate_item_group_defaults(self):
		from erpnext.stock.doctype.item.item import validate_item_defaults

		validate_item_defaults(self.item_group_defaults)


def get_child_item_groups(item_group_name):
	item_group = frappe.get_cached_value("Item Group", item_group_name, ["lft", "rgt"], as_dict=1)

	child_item_groups = [
		d.name
		for d in frappe.get_all(
			"Item Group", filters={"lft": (">=", item_group.lft), "rgt": ("<=", item_group.rgt)}
		)
	]

	return child_item_groups or {}


def get_item_group_defaults(item, company):
	item = frappe.get_cached_doc("Item", item)
	item_group = frappe.get_cached_doc("Item Group", item.item_group)

	for d in item_group.item_group_defaults or []:
		if d.company == company:
			row = d.as_dict(no_private_properties=True)
			row.pop("name")
			return row

	return frappe._dict()


@frappe.whitelist()
def get_company_resolved_defaults(company: str) -> dict:
	"""
	Returns effective default values for a company by checking:
	1. Company document
	2. Accounts Settings (for deferred account fallbacks)
	"""
	if not company:
		return {}

	company_doc = frappe.get_cached_doc("Company", company)
	check_company_defaults_permission(company_doc)

	return {
		"default_warehouse": company_doc.get("default_warehouse"),
		"default_inventory_account": company_doc.get_default_account(INVENTORY),
		"buying_cost_center": company_doc.get("cost_center"),
		"selling_cost_center": company_doc.get("cost_center"),
		"expense_account": company_doc.get_default_account(COST_OF_GOODS_SOLD),
		"income_account": company_doc.get_default_account(INCOME),
		"default_provisional_account": company_doc.get_default_account(PROVISIONAL),
		"purchase_expense_account": company_doc.get_default_account(PURCHASE_EXPENSE),
		"default_cogs_account": company_doc.get_default_account(COST_OF_GOODS_SOLD),
		"deferred_expense_account": company_doc.get_default_account(DEFERRED_EXPENSE),
		"deferred_revenue_account": company_doc.get_default_account(DEFERRED_REVENUE),
		"default_discount_account": company_doc.get_default_account(PAYMENT_DISCOUNT),
		"purchase_expense_contra_account": company_doc.get_default_account(PURCHASE_EXPENSE_CONTRA),
		"expenses_added_to_stock_account": company_doc.get_default_account(EXPENSES_ADDED_TO_STOCK),
		"expenses_added_to_stock_contra_account": company_doc.get_default_account(
			EXPENSES_ADDED_TO_STOCK_CONTRA
		),
		"default_price_list": "",
		"default_supplier": "",
	}


def check_company_defaults_permission(company_doc) -> None:
	if frappe.has_permission("Company", "read", company_doc):
		return

	# Item Manager edits Item and Item Group defaults without Company read access
	can_edit_defaults = frappe.has_permission("Item Group", "write") or frappe.has_permission("Item", "write")
	if can_edit_defaults and has_user_permission(company_doc):
		return

	frappe.throw(
		_("Not permitted to read the defaults of Company {0}").format(frappe.bold(company_doc.name)),
		frappe.PermissionError,
	)
