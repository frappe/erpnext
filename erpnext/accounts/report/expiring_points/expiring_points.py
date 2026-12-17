# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.utils import flt

from erpnext.accounts.doctype.loyalty_point_entry.loyalty_point_entry import get_unused_lots


def execute(filters=None):
	filters = frappe._dict(filters or {})
	if not (filters.company and filters.from_date and filters.to_date):
		frappe.throw(_("Please select a Company, From Date and To Date."))

	return get_columns(), get_rows(filters)


def get_rows(filters):
	rows = get_unused_lots(
		from_date=filters.from_date,
		to_date=filters.to_date,
		company=filters.company,
		customer=filters.customer,
		loyalty_program=filters.loyalty_program,
	)
	conversion_factors = dict(
		frappe.get_all("Loyalty Program", fields=["name", "conversion_factor"], as_list=True)
	)
	currency = frappe.get_cached_value("Company", filters.company, "default_currency")
	for row in rows:
		row.value = flt(row.points_left) * flt(conversion_factors.get(row.loyalty_program))
		row.currency = currency

	return rows


def get_columns():
	def column(fieldname, label, fieldtype, width, options=None):
		return {
			"fieldname": fieldname,
			"label": label,
			"fieldtype": fieldtype,
			"options": options,
			"width": width,
		}

	return [
		column("customer", _("Customer"), "Link", 180, "Customer"),
		column("loyalty_program", _("Loyalty Program"), "Link", 170, "Loyalty Program"),
		column("voucher_type", _("Voucher Type"), "Link", 160, "DocType"),
		column("voucher_no", _("Voucher No"), "Dynamic Link", 180, "voucher_type"),
		column("expiry_date", _("Expiry Date"), "Date", 110),
		column("points_left", _("Points Left"), "Int", 110),
		column("value", _("Value"), "Currency", 120, "currency"),
	]
