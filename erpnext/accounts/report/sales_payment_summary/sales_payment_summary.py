# Copyright (c) 2013, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.query_builder import Case
from frappe.query_builder.functions import Coalesce, Min, Sum
from frappe.utils import cstr

from erpnext.accounts.report.utils import validate_date_range


def execute(filters=None):
	validate_date_range(filters)

	columns, data = [], []
	columns = get_columns(filters)
	data = (
		get_pos_sales_payment_data(filters)
		if filters.get("is_pos")
		else get_sales_payment_data(filters, columns)
	)
	return columns, data


def get_pos_columns():
	return [
		_("Date") + ":Date:80",
		{
			"label": _("Owner"),
			"fieldname": "owner",
			"fieldtype": "Link",
			"options": "User",
			"ignore_user_permissions": 1,
			"width": 200,
		},
		_("Payment Mode") + ":Data:240",
		_("Sales and Returns") + ":Currency/currency:120",
		_("Taxes") + ":Currency/currency:120",
		_("Payments") + ":Currency/currency:120",
		_("Warehouse") + ":Data:200",
		_("Cost Center") + ":Data:200",
	]


def get_columns(filters):
	if filters.get("is_pos"):
		return get_pos_columns()
	else:
		return [
			_("Date") + ":Date:80",
			{
				"label": _("Owner"),
				"fieldname": "owner",
				"fieldtype": "Link",
				"options": "User",
				"ignore_user_permissions": 1,
				"width": 200,
			},
			_("Payment Mode") + ":Data:240",
			_("Sales and Returns") + ":Currency/currency:120",
			_("Taxes") + ":Currency/currency:120",
			_("Payments") + ":Currency/currency:120",
		]


def get_pos_sales_payment_data(filters):
	sales_invoice_data = get_pos_invoice_data(filters)
	labels = get_pos_row_labels(filters)

	data = []
	for row in sales_invoice_data:
		label = labels.get(get_pos_row_key(row)) or frappe._dict()
		data.append(
			[
				row["posting_date"],
				row["owner"],
				label.mode_of_payment,
				row["net_total"],
				row["total_taxes"],
				row["paid_amount"],
				row["warehouse"],
				label.cost_center,
			]
		)

	return data


def get_sales_payment_data(filters, columns):
	data = []
	show_payment_detail = False

	sales_invoice_data = get_sales_invoice_data(filters)
	mode_of_payments = get_mode_of_payments(filters)
	mode_of_payment_details = get_mode_of_payment_details(filters)

	if filters.get("payment_detail"):
		show_payment_detail = True
	else:
		show_payment_detail = False

	for inv in sales_invoice_data:
		owner_posting_date = inv["owner"] + cstr(inv["posting_date"])
		if show_payment_detail:
			row = [inv.posting_date, inv.owner, " ", inv.net_total, inv.total_taxes, 0]
			data.append(row)
			for mop_detail in mode_of_payment_details.get(owner_posting_date, []):
				row = [inv.posting_date, inv.owner, mop_detail[0], 0, 0, mop_detail[1], 0]
				data.append(row)
		else:
			total_payment = 0
			for mop_detail in mode_of_payment_details.get(owner_posting_date, []):
				total_payment = total_payment + mop_detail[1]
			row = [
				inv.posting_date,
				inv.owner,
				", ".join(mode_of_payments.get(owner_posting_date, [])),
				inv.net_total,
				inv.total_taxes,
				total_payment,
			]
			data.append(row)
	return data


def apply_conditions(query, a, filters):
	"""Apply the same filters get_conditions() used to build, as parameterized qb .where() clauses.

	`a` is the field source for the Sales Invoice columns -- either the `tabSales Invoice`
	DocType or a subquery aliased `a` that selects those columns. This mirrors the previous
	raw SQL where every predicate was keyed on the `a` alias.
	"""
	if filters.get("from_date"):
		query = query.where(a.posting_date >= filters.get("from_date"))
	if filters.get("to_date"):
		query = query.where(a.posting_date <= filters.get("to_date"))
	if filters.get("company"):
		query = query.where(a.company == filters.get("company"))
	if filters.get("customer"):
		query = query.where(a.customer == filters.get("customer"))
	if filters.get("owner"):
		query = query.where(a.owner == filters.get("owner"))
	if filters.get("is_pos"):
		query = query.where(a.is_pos == filters.get("is_pos"))
	return query


def get_invoice_item_totals():
	"""One row per invoice: warehouse and cost_center off its first line."""
	sii = frappe.qb.DocType("Sales Invoice Item")
	grouped_items = (
		frappe.qb.from_(sii).select(sii.parent, Min(sii.idx).as_("representative_idx")).groupby(sii.parent)
	).as_("grouped_items")
	representative_item = frappe.qb.DocType("Sales Invoice Item").as_("representative_item")

	return (
		frappe.qb.from_(grouped_items)
		.inner_join(representative_item)
		.on(
			(representative_item.parent == grouped_items.parent)
			& (representative_item.idx == grouped_items.representative_idx)
		)
		.select(
			grouped_items.parent,
			representative_item.warehouse,
			representative_item.cost_center,
		)
	)


def get_invoice_totals():
	"""Invoice-level aggregates, grouped by the primary key so every plain column is dependent."""
	si = frappe.qb.DocType("Sales Invoice")

	return (
		frappe.qb.from_(si)
		.select(
			si.docstatus,
			si.company,
			si.customer,
			si.is_pos,
			si.name,
			si.posting_date,
			si.owner,
			si.creation,
			Sum(si.base_net_total).as_("net_total"),
			Sum(si.base_total_taxes_and_charges).as_("total_taxes"),
			Sum(si.base_paid_amount - si.base_change_amount).as_("paid_amount"),
			Sum(si.outstanding_amount).as_("outstanding_amount"),
		)
		.where(si.name.isin(get_permitted_invoices()))
		.groupby(si.name)
	)


def get_pos_row_key(row):
	return (row.owner, row.posting_date, row.warehouse)


def get_representative_payments():
	"""One payment line per invoice: the first the user entered."""
	sip = frappe.qb.DocType("Sales Invoice Payment")
	grouped_payments = (
		frappe.qb.from_(sip).select(sip.parent, Min(sip.idx).as_("representative_idx")).groupby(sip.parent)
	).as_("grouped_payments")
	representative_payment = frappe.qb.DocType("Sales Invoice Payment").as_("representative_payment")

	return (
		frappe.qb.from_(grouped_payments)
		.inner_join(representative_payment)
		.on(
			(representative_payment.parent == grouped_payments.parent)
			& (representative_payment.idx == grouped_payments.representative_idx)
		)
		.select(grouped_payments.parent, representative_payment.mode_of_payment.as_("mode_of_payment"))
	)


def get_pos_row_labels(filters):
	"""cost_center and mode_of_payment off the earliest invoice in each row.

	Ordered in Python rather than SQL, so no database collation applies to the tie-break.
	"""
	t1 = get_invoice_item_totals()
	t3 = get_representative_payments()
	a = get_invoice_totals()

	query = (
		frappe.qb.from_(t1)
		.left_join(t3)
		.on(t3.parent == t1.parent)
		.join(a)
		.on(t1.parent == a.name)
		.select(
			a.owner,
			a.posting_date,
			a.creation,
			a.name,
			t1.warehouse,
			t1.cost_center,
			t3.mode_of_payment,
		)
		.where(a.docstatus == 1)
	)
	query = apply_conditions(query, a, filters)

	labels = {}
	for row in query.run(as_dict=True):
		key = get_pos_row_key(row)
		current = labels.get(key)
		if current is None or (row.creation, row.name) < (current.creation, current.name):
			labels[key] = row

	return labels


def get_pos_invoice_data(filters):
	t1 = get_invoice_item_totals()
	a = get_invoice_totals()

	query = (
		frappe.qb.from_(t1)
		.join(a)
		.on(t1.parent == a.name)
		.select(
			a.posting_date,
			a.owner,
			Sum(a.net_total).as_("net_total"),
			Sum(a.total_taxes).as_("total_taxes"),
			Sum(a.paid_amount).as_("paid_amount"),
			Sum(a.outstanding_amount).as_("outstanding_amount"),
			t1.warehouse,
		)
		.where(a.docstatus == 1)
		.groupby(a.owner, a.posting_date, t1.warehouse)
		.orderby(a.owner, a.posting_date, t1.warehouse.isnotnull(), t1.warehouse)
	)
	query = apply_conditions(query, a, filters)

	return query.run(as_dict=True)


def get_sales_invoice_data(filters):
	a = frappe.qb.DocType("Sales Invoice")
	query = (
		frappe.qb.from_(a)
		.select(
			a.posting_date,
			a.owner,
			Sum(a.base_net_total).as_("net_total"),
			Sum(a.base_total_taxes_and_charges).as_("total_taxes"),
			Sum(a.base_paid_amount).as_("paid_amount"),
			Sum(a.outstanding_amount).as_("outstanding_amount"),
		)
		.where(a.docstatus == 1)
		.where(a.name.isin(get_permitted_invoices()))
		.groupby(a.owner, a.posting_date)
		.orderby(a.owner, a.posting_date)
	)
	query = apply_conditions(query, a, filters)
	return query.run(as_dict=True)


def get_mode_of_payments(filters):
	mode_of_payments = {}
	invoice_list = get_invoices(filters)
	invoice_names = [invoice["name"] for invoice in invoice_list]
	if invoice_list:
		# Branch 1: payments recorded directly on the Sales Invoice
		si1 = frappe.qb.DocType("Sales Invoice")
		sip = frappe.qb.DocType("Sales Invoice Payment")
		branch1 = (
			frappe.qb.from_(si1)
			.join(sip)
			.on(si1.name == sip.parent)
			.select(si1.owner, si1.posting_date, Coalesce(sip.mode_of_payment, "").as_("mode_of_payment"))
			.where(si1.docstatus == 1)
			.where(si1.name.isin(invoice_names))
		)

		# Branch 2: payments via Payment Entry referencing the invoice
		si2 = frappe.qb.DocType("Sales Invoice")
		pe = frappe.qb.DocType("Payment Entry")
		per = frappe.qb.DocType("Payment Entry Reference")
		branch2 = (
			frappe.qb.from_(si2)
			.join(per)
			.on(si2.name == per.reference_name)
			.join(pe)
			.on(pe.name == per.parent)
			.select(si2.owner, si2.posting_date, Coalesce(pe.mode_of_payment, "").as_("mode_of_payment"))
			.where(pe.docstatus == 1)
			.where(si2.name.isin(invoice_names))
		)

		# Branch 3: payments via Journal Entry referencing the invoice, keyed by the invoice like branch 2
		si3 = frappe.qb.DocType("Sales Invoice")
		je = frappe.qb.DocType("Journal Entry")
		jea = frappe.qb.DocType("Journal Entry Account")
		branch3 = (
			frappe.qb.from_(je)
			.join(jea)
			.on(je.name == jea.parent)
			.join(si3)
			.on(si3.name == jea.reference_name)
			.select(si3.owner, si3.posting_date, Coalesce(je.voucher_type, "").as_("mode_of_payment"))
			.where(je.docstatus == 1)
			.where(je.voucher_type != "Exchange Gain Or Loss")
			.where(jea.reference_type == "Sales Invoice")
			.where(jea.reference_name.isin(invoice_names))
		)

		# bare UNION => de-duplicated rows across the three branches
		inv_mop = (branch1.union(branch2).union(branch3)).run(as_dict=True)
		for d in inv_mop:
			mode_of_payments.setdefault(d["owner"] + cstr(d["posting_date"]), []).append(d.mode_of_payment)
	return mode_of_payments


def get_invoices(filters):
	a = frappe.qb.DocType("Sales Invoice")
	query = (
		frappe.qb.from_(a).select(a.name).where(a.docstatus == 1).where(a.name.isin(get_permitted_invoices()))
	)
	query = apply_conditions(query, a, filters)
	return query.run(as_dict=True)


def get_mode_of_payment_details(filters):
	mode_of_payment_details = {}
	invoice_list = get_invoices(filters)
	invoice_names = [invoice["name"] for invoice in invoice_list]
	if invoice_list:
		# Branch 1: amounts paid directly on the Sales Invoice
		si1 = frappe.qb.DocType("Sales Invoice")
		sip = frappe.qb.DocType("Sales Invoice Payment")
		mop1 = Coalesce(sip.mode_of_payment, "")
		branch1 = (
			frappe.qb.from_(si1)
			.join(sip)
			.on(si1.name == sip.parent)
			.select(
				si1.owner,
				si1.posting_date,
				mop1.as_("mode_of_payment"),
				Sum(sip.base_amount).as_("paid_amount"),
			)
			.where(si1.docstatus == 1)
			.where(si1.name.isin(invoice_names))
			.groupby(si1.owner, si1.posting_date, mop1)
		)

		# Branch 2: amounts allocated via Payment Entry
		si2 = frappe.qb.DocType("Sales Invoice")
		pe = frappe.qb.DocType("Payment Entry")
		per = frappe.qb.DocType("Payment Entry Reference")
		mop2 = Coalesce(pe.mode_of_payment, "")
		party_account_rate = (
			Case().when(pe.payment_type == "Receive", pe.source_exchange_rate).else_(pe.target_exchange_rate)
		)
		branch2 = (
			frappe.qb.from_(si2)
			.join(per)
			.on(si2.name == per.reference_name)
			.join(pe)
			.on(pe.name == per.parent)
			.select(
				si2.owner,
				si2.posting_date,
				mop2.as_("mode_of_payment"),
				Sum(per.allocated_amount * party_account_rate).as_("paid_amount"),
			)
			.where(pe.docstatus == 1)
			.where(si2.name.isin(invoice_names))
			.groupby(si2.owner, si2.posting_date, mop2)
		)

		# Branch 3: amounts credited via Journal Entry, keyed by the invoice like branch 2
		si3 = frappe.qb.DocType("Sales Invoice")
		je = frappe.qb.DocType("Journal Entry")
		jea = frappe.qb.DocType("Journal Entry Account")
		mop3 = Coalesce(je.voucher_type, "")
		branch3 = (
			frappe.qb.from_(je)
			.join(jea)
			.on(je.name == jea.parent)
			.join(si3)
			.on(si3.name == jea.reference_name)
			.select(
				si3.owner, si3.posting_date, mop3.as_("mode_of_payment"), Sum(jea.credit).as_("paid_amount")
			)
			.where(je.docstatus == 1)
			.where(je.voucher_type != "Exchange Gain Or Loss")
			.where(jea.reference_type == "Sales Invoice")
			.where(jea.reference_name.isin(invoice_names))
			.groupby(si3.owner, si3.posting_date, mop3)
		)

		# UNION ALL: equal totals from different sources must all be summed
		t = branch1.union_all(branch2).union_all(branch3)
		inv_mop_detail = (
			frappe.qb.from_(t)
			.select(
				t.owner,
				t.posting_date,
				t.mode_of_payment,
				Sum(t.paid_amount).as_("paid_amount"),
			)
			.groupby(t.owner, t.posting_date, t.mode_of_payment)
			.orderby(t.owner, t.posting_date, t.mode_of_payment.isnotnull(), t.mode_of_payment)
			.run(as_dict=True)
		)

		# change amount paid back in cash, subtracted from the matching mode-of-payment detail below
		sic = frappe.qb.DocType("Sales Invoice")
		sipc = frappe.qb.DocType("Sales Invoice Payment")
		mopc = Coalesce(sipc.mode_of_payment, "")
		inv_change_amount = (
			frappe.qb.from_(sic)
			.join(sipc)
			.on(sic.name == sipc.parent)
			.select(
				sic.owner,
				sic.posting_date,
				mopc.as_("mode_of_payment"),
				Sum(sic.base_change_amount).as_("change_amount"),
			)
			.where(sic.name.isin(invoice_names))
			.where(sipc.type == "Cash")
			.where(sic.base_change_amount > 0)
			.groupby(sic.owner, sic.posting_date, mopc)
			.run(as_dict=True)
		)

		for d in inv_change_amount:
			for det in inv_mop_detail:
				if (
					det["owner"] == d["owner"]
					and det["posting_date"] == d["posting_date"]
					and det["mode_of_payment"] == d["mode_of_payment"]
				):
					paid_amount = det["paid_amount"] - d["change_amount"]
					det["paid_amount"] = paid_amount

		for d in inv_mop_detail:
			mode_of_payment_details.setdefault(d["owner"] + cstr(d["posting_date"]), []).append(
				(d.mode_of_payment, d.paid_amount)
			)

	return mode_of_payment_details


def get_permitted_invoices():
	"""Sales Invoices the session user may read, as a subquery."""
	return frappe.qb.get_query("Sales Invoice", fields=["name"], ignore_permissions=False)
