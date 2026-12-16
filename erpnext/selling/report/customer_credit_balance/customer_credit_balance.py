# Copyright (c) 2015, Frappe Technologies Pvt. Ltd. and Contributors and contributors
# For license information, please see license.txt


import frappe
from frappe import _
from frappe.utils import flt

from erpnext.accounts.report.trial_balance.trial_balance import validate_company_permission
from erpnext.selling.doctype.customer.customer import get_credit_limit_settings, get_customer_outstanding


def execute(filters=None):
	if not filters:
		filters = {}
	validate_company_permission(filters.get("company"))
	# Check if customer id is according to naming series or customer name
	customer_naming_type = frappe.get_single_value("Selling Settings", "cust_master_name")
	columns = get_columns(customer_naming_type)

	data = []

	customer_list = get_details(filters)

	for d in customer_list:
		row = []
		credit_limit, bypass_credit_limit_check = get_credit_limit_settings(d.name, filters.get("company"))

		outstanding_amt = get_customer_outstanding(
			d.name, filters.get("company"), ignore_outstanding_sales_order=bypass_credit_limit_check
		)

		bal = flt(credit_limit) - flt(outstanding_amt)

		if customer_naming_type == "Naming Series":
			row = [
				d.name,
				d.customer_name,
				credit_limit,
				outstanding_amt,
				bal,
				bypass_credit_limit_check,
				d.is_frozen,
				d.disabled,
			]
		else:
			row = [
				d.name,
				credit_limit,
				outstanding_amt,
				bal,
				bypass_credit_limit_check,
				d.is_frozen,
				d.disabled,
			]

		if credit_limit:
			data.append(row)

	return columns, data


def get_columns(customer_naming_type):
	columns = [
		_("Customer") + ":Link/Customer:120",
		_("Credit Limit") + ":Currency:120",
		_("Outstanding Amt") + ":Currency:100",
		_("Credit Balance") + ":Currency:120",
		_("Bypass credit check at Sales Order") + ":Check:80",
		_("Is Frozen") + ":Check:80",
		_("Disabled") + ":Check:80",
	]

	if customer_naming_type == "Naming Series":
		columns.insert(1, _("Customer Name") + ":Data:120")

	return columns


def get_details(filters):
	company = filters.get("company")

	c = frappe.qb.DocType("Customer")
	ccl = frappe.qb.DocType("Customer Credit Limit")

	query = (
		frappe.qb.from_(c)
		.left_join(ccl)
		.on((ccl.parent == c.name) & (ccl.parenttype == "Customer") & (ccl.company == company))
		.select(c.name, c.customer_name, c.customer_group, c.is_frozen, c.disabled)
	)

	# customer filter is optional.
	if filters.get("customer"):
		query = query.where(c.name == filters.get("customer"))

	# without a company-wide limit, keep only customers with an own-row or group limit
	if not flt(frappe.get_cached_value("Company", company, "credit_limit")):
		gccl = frappe.qb.DocType("Customer Credit Limit").as_("gccl")
		groups_with_limit = (
			frappe.qb.from_(gccl)
			.select(gccl.parent)
			.where(
				(gccl.parenttype == "Customer Group") & (gccl.company == company) & (gccl.credit_limit > 0)
			)
		)
		query = query.where(ccl.name.isnotnull() | c.customer_group.isin(groups_with_limit))

	return query.run(as_dict=1)
