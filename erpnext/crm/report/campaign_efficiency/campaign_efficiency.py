# Copyright (c) 2013, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt


import frappe
from frappe import _
from frappe.query_builder.functions import Sum
from frappe.utils import add_days, flt

from erpnext.accounts.report.utils import validate_date_range


def execute(filters=None):
	validate_date_range(filters)

	columns, data = [], []
	columns = get_columns("utm_campaign")
	data = get_lead_data(filters, "utm_campaign")
	return columns, data


def get_columns(based_on):
	return [
		{"fieldname": frappe.scrub(based_on), "label": _(based_on), "fieldtype": "Data", "width": 150},
		{"fieldname": "lead_count", "label": _("Lead Count"), "fieldtype": "Int", "width": 80},
		{"fieldname": "opp_count", "label": _("Opp Count"), "fieldtype": "Int", "width": 80},
		{"fieldname": "quot_count", "label": _("Quot Count"), "fieldtype": "Int", "width": 80},
		{"fieldname": "order_count", "label": _("Order Count"), "fieldtype": "Int", "width": 100},
		{"fieldname": "order_value", "label": _("Order Value"), "fieldtype": "Float", "width": 100},
		{"fieldname": "opp_lead", "label": _("Opp/Lead %"), "fieldtype": "Float", "width": 100},
		{"fieldname": "quot_lead", "label": _("Quot/Lead %"), "fieldtype": "Float", "width": 100},
		{"fieldname": "order_quot", "label": _("Order/Quot %"), "fieldtype": "Float", "width": 100},
	]


def get_lead_data(filters, based_on):
	filters = frappe._dict(filters or {})
	based_on_field = frappe.scrub(based_on)

	lead_filters = [[based_on_field, "is", "set"]]
	if filters.from_date:
		lead_filters.append(["creation", ">=", filters.from_date])
	if filters.to_date:
		# date(creation) <= to_date, i.e. anything created before the next day
		lead_filters.append(["creation", "<", add_days(filters.to_date, 1)])

	lead_details = frappe.get_list("Lead", filters=lead_filters, fields=[based_on_field, "name"])
	if not lead_details:
		return []

	lead_map = frappe._dict()
	for d in lead_details:
		lead_map.setdefault(d.get(based_on_field), []).append(d.name)

	party_map = get_party_map(lead_details, based_on_field)
	quot_counts = get_lead_quotation_count(party_map)
	opp_counts = get_lead_opp_count(party_map)
	order_counts = get_quotation_ordered_count(party_map)
	order_amounts = get_order_amount(party_map)

	data = []
	for based_on_value, leads in lead_map.items():
		row = {based_on_field: based_on_value, "lead_count": len(leads)}
		row["quot_count"] = quot_counts.get(based_on_value, 0)
		row["opp_count"] = opp_counts.get(based_on_value, 0)
		row["order_count"] = order_counts.get(based_on_value, 0)
		row["order_value"] = order_amounts.get(based_on_value) or 0

		row["opp_lead"] = flt(row["opp_count"]) / flt(row["lead_count"] or 1.0) * 100.0
		row["quot_lead"] = flt(row["quot_count"]) / flt(row["lead_count"] or 1.0) * 100.0

		row["order_quot"] = flt(row["order_count"]) / flt(row["quot_count"] or 1.0) * 100.0

		data.append(row)

	return data


def get_party_map(lead_details, based_on_field):
	"""Map each lead, and each customer converted from it, to its group value."""
	party_map = {("Lead", d.name): d.get(based_on_field) for d in lead_details}
	customers = frappe.get_list(
		"Customer",
		filters={"lead_name": ["in", [d.name for d in lead_details]]},
		fields=["name", "lead_name"],
	)
	for customer in customers:
		party_map[("Customer", customer.name)] = party_map[("Lead", customer.lead_name)]
	return party_map


def get_parties(party_map, party_type):
	return [name for ptype, name in party_map if ptype == party_type]


def get_lead_quotation_count(party_map):
	return count_by_party("Quotation", "quotation_to", party_map, {"docstatus": 1})


def get_lead_opp_count(party_map):
	return count_by_party("Opportunity", "opportunity_from", party_map)


def get_quotation_ordered_count(party_map):
	return count_by_party(
		"Quotation",
		"quotation_to",
		party_map,
		{"status": ["in", ["Ordered", "Partially Ordered"]]},
	)


def count_by_party(doctype, party_type_field, party_map, filters=None):
	"""Count documents made for the leads, or for the customers they were converted to, per group value."""
	counts = {}
	for party_type in ("Lead", "Customer"):
		parties = get_parties(party_map, party_type)
		if not parties:
			continue

		party_filters = {party_type_field: party_type, "party_name": ["in", parties]}
		for d in frappe.get_all(
			doctype,
			filters={**(filters or {}), **party_filters},
			fields=["party_name", {"COUNT": "*", "as": "count"}],
			group_by="party_name",
		):
			group = party_map[(party_type, d.party_name)]
			counts[group] = counts.get(group, 0) + d.count
	return counts


def get_order_amount(party_map):
	"""Sum of submitted Sales Order amounts made from the parties' quotations, per group value."""
	so_item = frappe.qb.DocType("Sales Order Item")
	quotation = frappe.qb.DocType("Quotation")
	leads = get_parties(party_map, "Lead")
	customers = get_parties(party_map, "Customer")
	party_condition = (quotation.quotation_to == "Lead") & quotation.party_name.isin(leads)
	if customers:
		party_condition |= (quotation.quotation_to == "Customer") & quotation.party_name.isin(customers)

	amounts = {}
	for party_type, party_name, amount in (
		frappe.qb.from_(so_item)
		.join(quotation)
		.on(so_item.prevdoc_docname == quotation.name)
		.select(quotation.quotation_to, quotation.party_name, Sum(so_item.base_net_amount))
		.where((so_item.docstatus == 1) & party_condition)
		.groupby(quotation.quotation_to, quotation.party_name)
		.run()
	):
		group = party_map[(party_type, party_name)]
		amounts[group] = flt(amounts.get(group)) + flt(amount)
	return amounts
