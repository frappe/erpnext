# Copyright (c) 2017, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt


import sys

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.query_builder.functions import Count, DateDiff, Sum
from frappe.utils import date_diff, flt

from erpnext.controllers.status_updater import COMPLETE_PERCENTAGE


class VariablePathNotFound(frappe.ValidationError):
	pass


class SupplierScorecardVariable(Document):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		description: DF.SmallText | None
		is_custom: DF.Check
		param_name: DF.Data
		path: DF.Data
		variable_label: DF.Data
	# end: auto-generated types

	def validate(self):
		self.validate_path_exists()

	def validate_path_exists(self):
		if "." in self.path:
			from erpnext.buying.doctype.supplier_scorecard_period.supplier_scorecard_period import (
				import_string_path,
			)

			import_string_path(self.path)

		else:
			if not hasattr(sys.modules[__name__], self.path):
				frappe.throw(_("Could not find path for {0}").format(self.path), VariablePathNotFound)


def get_total_workdays(scorecard):
	"""Gets the number of days in this period"""
	return date_diff(scorecard.end_date, scorecard.start_date) + 1


def get_item_workdays(scorecard):
	"""Gets the number of days in this period"""

	from frappe.query_builder.functions import Sum

	PO = frappe.qb.DocType("Purchase Order")
	PO_Item = frappe.qb.DocType("Purchase Order Item")

	query = (
		frappe.qb.from_(PO_Item)
		.join(PO)
		.on(PO_Item.parent == PO.name)
		.select(Sum(DateDiff(scorecard.end_date, PO_Item.schedule_date) * (PO_Item.qty)))
		.where(PO.supplier == scorecard.supplier)
		.where(PO.docstatus == 1)
		.where(PO_Item.received_qty < PO_Item.qty)
		.where(PO_Item.schedule_date[scorecard.start_date : scorecard.end_date])  # Équivalent du BETWEEN
	)

	result = query.run(as_list=True)
	total_item_days = result[0][0] if result and result[0][0] is not None else 0
	return total_item_days


def get_total_cost_of_shipments(scorecard):
	"""Gets the total cost of all shipments in the period (based on Purchase Orders)"""

	from frappe.query_builder.functions import Sum

	PO = frappe.qb.DocType("Purchase Order")
	PO_Item = frappe.qb.DocType("Purchase Order Item")

	query = (
		frappe.qb.from_(PO_Item)
		.join(PO)
		.on(PO_Item.parent == PO.name)
		.select(Sum(PO_Item.base_amount))
		.where(PO.supplier == scorecard.supplier)
		.where(PO_Item.schedule_date[scorecard.start_date : scorecard.end_date])  # Syntaxe BETWEEN
		.where(PO_Item.docstatus == 1)
	)

	result = query.run(as_list=True)
	total_cost = result[0][0] if result and result[0][0] is not None else 0
	return total_cost


def get_cost_of_delayed_shipments(scorecard):
	"""Gets the total cost of all delayed shipments in the period (based on Purchase Receipts - POs)"""
	return get_total_cost_of_shipments(scorecard) - get_cost_of_on_time_shipments(scorecard)


def get_cost_of_on_time_shipments(scorecard):
	"""Gets the total cost of all on_time shipments in the period (based on Purchase Receipts)"""

	from frappe.query_builder.functions import Sum

	PO = frappe.qb.DocType("Purchase Order")
	PO_Item = frappe.qb.DocType("Purchase Order Item")
	PR = frappe.qb.DocType("Purchase Receipt")
	PR_Item = frappe.qb.DocType("Purchase Receipt Item")

	query = (
		frappe.qb.from_(PR_Item)
		.join(PR)
		.on(PR_Item.parent == PR.name)
		.join(PO_Item)
		.on(PR_Item.purchase_order_item == PO_Item.name)
		.join(PO)
		.on(PO_Item.parent == PO.name)
		.select(Sum(PR_Item.base_amount))
		.where(PO.supplier == scorecard.supplier)
		.where(PO_Item.schedule_date[scorecard.start_date : scorecard.end_date])
		.where(PO_Item.schedule_date >= PR.posting_date)
		.where(PR_Item.docstatus == 1)
	)

	result = query.run(as_list=True)
	total_costs = result[0][0] if result and result[0][0] is not None else 0
	return total_costs


def get_total_days_late(scorecard):
	"""Gets the number of item days late in the period (based on Purchase Receipts vs POs)"""

	PO = frappe.qb.DocType("Purchase Order")
	PO_Item = frappe.qb.DocType("Purchase Order Item")
	PR = frappe.qb.DocType("Purchase Receipt")
	PR_Item = frappe.qb.DocType("Purchase Receipt Item")

	qty_in_order_uom = PR_Item.qty * PR_Item.conversion_factor / PO_Item.conversion_factor

	query_delivered = (
		frappe.qb.from_(PR_Item)
		.join(PR)
		.on(PR_Item.parent == PR.name)
		.join(PO_Item)
		.on(PR_Item.purchase_order_item == PO_Item.name)
		.join(PO)
		.on(PO_Item.parent == PO.name)
		.select(Sum(DateDiff(PR.posting_date, PO_Item.schedule_date) * qty_in_order_uom))
		.where(PO.supplier == scorecard.supplier)
		.where(PO_Item.schedule_date[scorecard.start_date : scorecard.end_date])
		.where(PO_Item.schedule_date < PR.posting_date)
		.where(PR_Item.docstatus == 1)
	)

	res_delivered = query_delivered.run(as_list=True)
	total_delivered_late_days = (
		res_delivered[0][0] if res_delivered and res_delivered[0][0] is not None else 0
	)

	query_missed = (
		frappe.qb.from_(PO_Item)
		.join(PO)
		.on(PO_Item.parent == PO.name)
		.select(
			Sum(DateDiff(scorecard.end_date, PO_Item.schedule_date) * (PO_Item.qty - PO_Item.received_qty))
		)
		.where(PO.supplier == scorecard.supplier)
		.where(PO.docstatus == 1)
		.where(PO_Item.received_qty < PO_Item.qty)
		.where(PO_Item.schedule_date[scorecard.start_date : scorecard.end_date])
	)

	res_missed = query_missed.run(as_list=True)
	total_missed_late_days = res_missed[0][0] if res_missed and res_missed[0][0] is not None else 0

	return total_missed_late_days + total_delivered_late_days


def get_on_time_shipments(scorecard):
	"""Counts PO lines (scheduled in the period) fully received, rejected qty included, on or before their schedule date.

	Counting in PO-line units keeps this consistent with get_total_shipments so that
	get_late_shipments (total - on time) stays non-negative even for split deliveries.
	"""

	PO = frappe.qb.DocType("Purchase Order")
	PO_Item = frappe.qb.DocType("Purchase Order Item")
	PR = frappe.qb.DocType("Purchase Receipt")
	PR_Item = frappe.qb.DocType("Purchase Receipt Item")

	rows = (
		frappe.qb.from_(PR_Item)
		.join(PR)
		.on(PR_Item.parent == PR.name)
		.join(PO_Item)
		.on(PR_Item.purchase_order_item == PO_Item.name)
		.join(PO)
		.on(PO_Item.parent == PO.name)
		.select(
			(PO_Item.qty * PO_Item.conversion_factor).as_("ordered"),
			Sum(PR_Item.received_qty * PR_Item.conversion_factor).as_("received_on_time"),
		)
		.where(PO.supplier == scorecard.supplier)
		.where(PO_Item.schedule_date[scorecard.start_date : scorecard.end_date])
		.where(PO_Item.schedule_date >= PR.posting_date)
		.where(PR_Item.docstatus == 1)
		.groupby(PO_Item.name, PO_Item.qty, PO_Item.conversion_factor)
	).run(as_dict=True)

	# fully received as the PO's per_received counts it; a unit-price line (no qty ordered) counts once received
	return sum(
		1
		for row in rows
		if not row.ordered or flt(row.received_on_time / row.ordered * 100, 6) >= COMPLETE_PERCENTAGE
	)


def get_late_shipments(scorecard):
	"""Gets the number of late shipments (counting each item) in the period (based on Purchase Receipts vs POs)"""
	return get_total_shipments(scorecard) - get_on_time_shipments(scorecard)


def get_total_received(scorecard):
	"""Gets the total number of received shipments in the period (based on Purchase Receipts)"""
	pr = frappe.qb.DocType("Purchase Receipt")
	pr_item = frappe.qb.DocType("Purchase Receipt Item")

	query = (
		frappe.qb.from_(pr)
		.join(pr_item)
		.on(pr_item.parent == pr.name)
		.select(Count(pr_item.base_amount))
		.where(pr.supplier == scorecard.supplier)
		.where(pr.posting_date[scorecard.start_date : scorecard.end_date])
		.where(pr_item.docstatus == 1)
	)

	result = query.run()
	return result[0][0] if result and result[0][0] else 0


def get_total_received_amount(scorecard):
	"""Gets the total amount (in company currency) received in the period (based on Purchase Receipts)"""
	pr = frappe.qb.DocType("Purchase Receipt")
	pr_item = frappe.qb.DocType("Purchase Receipt Item")

	query = (
		frappe.qb.from_(pr)
		.join(pr_item)
		.on(pr_item.parent == pr.name)
		.select(Sum(pr_item.received_qty * pr_item.base_rate))
		.where(pr.supplier == scorecard.supplier)
		.where(pr.posting_date[scorecard.start_date : scorecard.end_date])
		.where(pr_item.docstatus == 1)
	)

	result = query.run()
	return frappe.utils.flt(result[0][0]) if result else 0.0


def get_total_received_items(scorecard):
	"""Gets the total number of received shipments in the period (based on Purchase Receipts)"""
	pr = frappe.qb.DocType("Purchase Receipt")
	pr_item = frappe.qb.DocType("Purchase Receipt Item")

	query = (
		frappe.qb.from_(pr)
		.join(pr_item)
		.on(pr_item.parent == pr.name)
		.select(Sum(pr_item.received_qty))
		.where(pr.supplier == scorecard.supplier)
		.where(pr.posting_date[scorecard.start_date : scorecard.end_date])
		.where(pr_item.docstatus == 1)
	)

	result = query.run()
	return frappe.utils.flt(result[0][0]) if result else 0.0


def get_total_rejected_amount(scorecard):
	"""Gets the total amount (in company currency) rejected in the period (based on Purchase Receipts)"""
	pr = frappe.qb.DocType("Purchase Receipt")
	pr_item = frappe.qb.DocType("Purchase Receipt Item")

	query = (
		frappe.qb.from_(pr)
		.join(pr_item)
		.on(pr_item.parent == pr.name)
		.select(Sum(pr_item.rejected_qty * pr_item.base_rate))
		.where(pr.supplier == scorecard.supplier)
		.where(pr.posting_date[scorecard.start_date : scorecard.end_date])
		.where(pr_item.docstatus == 1)
	)

	result = query.run()
	return frappe.utils.flt(result[0][0]) if result else 0.0


def get_total_rejected_items(scorecard):
	"""Gets the total number of rejected items in the period (based on Purchase Receipts)"""
	pr = frappe.qb.DocType("Purchase Receipt")
	pr_item = frappe.qb.DocType("Purchase Receipt Item")

	query = (
		frappe.qb.from_(pr)
		.join(pr_item)
		.on(pr_item.parent == pr.name)
		.select(Sum(pr_item.rejected_qty))
		.where(pr.supplier == scorecard.supplier)
		.where(pr.posting_date[scorecard.start_date : scorecard.end_date])
		.where(pr_item.docstatus == 1)
	)

	result = query.run()
	return frappe.utils.flt(result[0][0]) if result else 0.0


def get_total_accepted_amount(scorecard):
	"""Gets the total amount (in company currency) accepted in the period (based on Purchase Receipts)"""
	pr = frappe.qb.DocType("Purchase Receipt")
	pr_item = frappe.qb.DocType("Purchase Receipt Item")

	query = (
		frappe.qb.from_(pr)
		.join(pr_item)
		.on(pr_item.parent == pr.name)
		.select(Sum(pr_item.qty * pr_item.base_rate))
		.where(pr.supplier == scorecard.supplier)
		.where(pr.posting_date[scorecard.start_date : scorecard.end_date])
		.where(pr_item.docstatus == 1)
	)

	result = query.run()
	return frappe.utils.flt(result[0][0]) if result else 0.0


def get_total_accepted_items(scorecard):
	"""Gets the total number of rejected items in the period (based on Purchase Receipts)"""
	pr = frappe.qb.DocType("Purchase Receipt")
	pr_item = frappe.qb.DocType("Purchase Receipt Item")

	query = (
		frappe.qb.from_(pr)
		.join(pr_item)
		.on(pr_item.parent == pr.name)
		.select(Sum(pr_item.qty))
		.where(pr.supplier == scorecard.supplier)
		.where(pr.posting_date[scorecard.start_date : scorecard.end_date])
		.where(pr_item.docstatus == 1)
	)

	result = query.run()
	return frappe.utils.flt(result[0][0]) if result else 0.0


def get_total_shipments(scorecard):
	"""Gets the total number of ordered shipments to arrive in the period (based on Purchase Receipts)"""
	po = frappe.qb.DocType("Purchase Order")
	po_item = frappe.qb.DocType("Purchase Order Item")

	query = (
		frappe.qb.from_(po)
		.join(po_item)
		.on(po_item.parent == po.name)
		.select(Count(po_item.base_amount))
		.where(po.supplier == scorecard.supplier)
		.where(po_item.schedule_date[scorecard.start_date : scorecard.end_date])
		.where(po_item.docstatus == 1)
	)

	result = query.run()
	return frappe.utils.cint(result[0][0]) if result else 0


def get_ordered_qty(scorecard):
	"""Returns the total number of ordered quantity (based on Purchase Orders)"""

	po = frappe.qb.DocType("Purchase Order")

	return (
		frappe.qb.from_(po)
		.select(Sum(po.total_qty))
		.where(
			(po.supplier == scorecard.supplier)
			& (po.docstatus == 1)
			& (po.transaction_date >= scorecard.get("start_date"))
			& (po.transaction_date <= scorecard.get("end_date"))
		)
	).run(as_list=True)[0][0] or 0


def get_invoiced_qty(scorecard):
	"""Returns the total number of invoiced quantity (based on Purchase Invoice)"""

	pi = frappe.qb.DocType("Purchase Invoice")

	return (
		frappe.qb.from_(pi)
		.select(Sum(pi.total_qty))
		.where(
			(pi.supplier == scorecard.supplier)
			& (pi.docstatus == 1)
			& (pi.posting_date >= scorecard.get("start_date"))
			& (pi.posting_date <= scorecard.get("end_date"))
		)
	).run(as_list=True)[0][0] or 0


def get_rfq_total_number(scorecard):
	"""Gets the total number of RFQs sent to supplier"""
	rfq = frappe.qb.DocType("Request for Quotation")
	rfq_item = frappe.qb.DocType("Request for Quotation Item")
	rfq_sup = frappe.qb.DocType("Request for Quotation Supplier")

	query = (
		frappe.qb.from_(rfq)
		.join(rfq_item)
		.on(rfq_item.parent == rfq.name)
		.join(rfq_sup)
		.on(rfq_sup.parent == rfq.name)
		.select(Count(rfq.name).distinct())
		.where(rfq_sup.supplier == scorecard.supplier)
		.where(rfq.transaction_date[scorecard.start_date : scorecard.end_date])
		.where(rfq_item.docstatus == 1)
	)

	result = query.run()
	return frappe.utils.cint(result[0][0]) if result else 0


def get_rfq_total_items(scorecard):
	"""Gets the total number of RFQ items sent to supplier"""
	rfq = frappe.qb.DocType("Request for Quotation")
	rfq_item = frappe.qb.DocType("Request for Quotation Item")
	rfq_sup = frappe.qb.DocType("Request for Quotation Supplier")

	query = (
		frappe.qb.from_(rfq)
		.join(rfq_item)
		.on(rfq_item.parent == rfq.name)
		.join(rfq_sup)
		.on(rfq_sup.parent == rfq.name)
		.select(Count(rfq_item.name))
		.where(rfq_sup.supplier == scorecard.supplier)
		.where(rfq.transaction_date[scorecard.start_date : scorecard.end_date])
		.where(rfq_item.docstatus == 1)
	)

	result = query.run()
	return frappe.utils.cint(result[0][0]) if result else 0


def get_sq_total_number(scorecard):
	"""Gets the total number of RFQ items sent to supplier"""
	rfq = frappe.qb.DocType("Request for Quotation")
	rfq_item = frappe.qb.DocType("Request for Quotation Item")
	rfq_sup = frappe.qb.DocType("Request for Quotation Supplier")
	sq = frappe.qb.DocType("Supplier Quotation")
	sq_item = frappe.qb.DocType("Supplier Quotation Item")

	query = (
		frappe.qb.from_(rfq)
		.join(rfq_item)
		.on(rfq_item.parent == rfq.name)
		.join(rfq_sup)
		.on(rfq_sup.parent == rfq.name)
		.join(sq_item)
		.on(sq_item.request_for_quotation_item == rfq_item.name)
		.join(sq)
		.on(sq_item.parent == sq.name)
		.select(Count(sq.name).distinct())
		.where(rfq_sup.supplier == scorecard.supplier)
		.where(sq.supplier == scorecard.supplier)
		.where(rfq.transaction_date[scorecard.start_date : scorecard.end_date])
		.where(rfq_item.docstatus == 1)
		.where(sq_item.docstatus == 1)
	)

	result = query.run()
	return frappe.utils.cint(result[0][0]) if result else 0


def get_sq_total_items(scorecard):
	"""Gets the total number of RFQ items sent to supplier"""
	rfq = frappe.qb.DocType("Request for Quotation")
	rfq_item = frappe.qb.DocType("Request for Quotation Item")
	rfq_sup = frappe.qb.DocType("Request for Quotation Supplier")
	sq = frappe.qb.DocType("Supplier Quotation")
	sq_item = frappe.qb.DocType("Supplier Quotation Item")

	query = (
		frappe.qb.from_(rfq)
		.join(rfq_item)
		.on(rfq_item.parent == rfq.name)
		.join(rfq_sup)
		.on(rfq_sup.parent == rfq.name)
		.join(sq_item)
		.on(sq_item.request_for_quotation_item == rfq_item.name)
		.join(sq)
		.on(sq_item.parent == sq.name)
		.select(Count(sq_item.name))
		.where(rfq_sup.supplier == scorecard.supplier)
		.where(sq.supplier == scorecard.supplier)
		.where(rfq.transaction_date[scorecard.start_date : scorecard.end_date])
		.where(rfq_item.docstatus == 1)
		.where(sq_item.docstatus == 1)
	)

	result = query.run()
	return frappe.utils.cint(result[0][0]) if result else 0


def get_rfq_response_days(scorecard):
	"""Gets the total number of days it has taken a supplier to respond to rfqs in the period"""
	rfq = frappe.qb.DocType("Request for Quotation")
	rfq_item = frappe.qb.DocType("Request for Quotation Item")
	rfq_sup = frappe.qb.DocType("Request for Quotation Supplier")
	sq = frappe.qb.DocType("Supplier Quotation")
	sq_item = frappe.qb.DocType("Supplier Quotation Item")

	responses = (
		frappe.qb.from_(rfq)
		.join(rfq_item)
		.on(rfq_item.parent == rfq.name)
		.join(rfq_sup)
		.on(rfq_sup.parent == rfq.name)
		.join(sq_item)
		.on(sq_item.request_for_quotation_item == rfq_item.name)
		.join(sq)
		.on(sq_item.parent == sq.name)
		.select(rfq.name, sq.name, DateDiff(sq.transaction_date, rfq.transaction_date))
		.distinct()
		.where(rfq_sup.supplier == scorecard.supplier)
		.where(sq.supplier == scorecard.supplier)
		.where(rfq.transaction_date[scorecard.start_date : scorecard.end_date])
		.where(rfq_item.docstatus == 1)
		.where(sq_item.docstatus == 1)
	).run()
	return sum(frappe.utils.cint(days) for _rfq, _sq, days in responses)
