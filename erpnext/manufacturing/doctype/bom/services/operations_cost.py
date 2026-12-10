# Copyright (c) 2022, Frappe Technologies Pvt. Ltd. and Contributors
# License: GNU General Public License v3. See license.txt

"""Operating-cost helpers applied to Stock Entry / Job Card from a BOM.

Extracted from bom.py; bom.py re-exports them for backward compatibility.
"""

import frappe
from frappe import _
from frappe.query_builder import Field
from frappe.query_builder.functions import IfNull, Sum
from frappe.utils import cint, flt

import erpnext
from erpnext.accounts.default_accounts import OPERATING_COST, get_default_account


def add_additional_cost(stock_entry, work_order, job_card=None):
	# Add non stock items cost in the additional cost
	stock_entry.additional_costs = []
	expense_account = get_default_account(work_order.company, OPERATING_COST)
	add_non_stock_items_cost(stock_entry, work_order, expense_account, job_card=job_card)
	add_operations_cost(stock_entry, work_order, expense_account, job_card=job_card)


def add_non_stock_items_cost(stock_entry, work_order, expense_account, job_card=None):
	bom = frappe.get_doc("BOM", work_order.bom_no)
	table = _bom_items_table(work_order, job_card)
	rows = bom.get(table)
	if job_card:
		rows = [row for row in rows if _is_job_card_row(row, job_card, work_order)]
	item_amounts = _non_phantom_item_amounts(rows, table)
	cost = _non_stock_items_cost(item_amounts, stock_entry, bom)

	if cost:
		stock_entry.append(
			"additional_costs",
			{"expense_account": expense_account, "description": _("Non stock items"), "amount": cost},
		)


def _is_job_card_row(row, job_card, work_order):
	"""Whether the row is charged on this card's output; rows of no operation go to the last one."""
	if row.operation_row_id or row.operation:
		return job_card.is_own_material(row) or _is_carried_row(row, work_order, job_card)
	return job_card.finished_good == work_order.production_item


def _is_carried_row(row, work_order, job_card):
	operations = get_carried_operations(work_order, job_card)
	if row.operation_row_id:
		return cint(row.operation_row_id) in {cint(operation.idx) for operation in operations}
	return row.operation in {operation.operation for operation in operations}


def get_carried_operations(work_order, job_card):
	if not (work_order.skip_semi_finished_goods and job_card.finished_good == work_order.production_item):
		return []

	return [row for row in work_order.operations if not row.finished_good]


def get_costed_operations(work_order, job_card):
	return [
		row for row in work_order.operations if row.name == job_card.operation_id
	] + get_carried_operations(work_order, job_card)


def _bom_items_table(work_order, job_card):
	if work_order and not job_card:
		return "exploded_items" if work_order.get("use_multi_level_bom") else "items"
	return "items"


def _non_phantom_item_amounts(rows, table):
	items = frappe._dict()
	for d in rows:
		# Phantom item is exploded, so its cost is considered via its components
		if d.get("is_phantom_item"):
			continue

		items.setdefault(d.item_code, 0)
		items[d.item_code] += flt(d.base_amount if table == "items" else d.amount)
	return items


def _non_stock_items_cost(item_amounts, stock_entry, bom):
	non_stock_items = frappe.get_all(
		"Item",
		fields="name",
		filters=[["name", "in", list(item_amounts.keys())], [IfNull(Field("is_stock_item"), 0), "=", 0]],
		as_list=1,
	)

	cost = 0.0
	for name in non_stock_items:
		cost += flt(item_amounts.get(name[0])) * flt(stock_entry.fg_completed_qty) / flt(bom.quantity)
	return cost


def add_operating_cost_component_wise(stock_entry, work_order=None, op_expense_account=None, job_card=None):
	if not work_order:
		return False

	cost_added = False
	without_components = []
	for row in get_costed_operations(work_order, job_card) if job_card else work_order.operations:
		if not row.actual_operation_time:
			continue

		workstation_cost = _get_operating_components(row)
		if not workstation_cost:
			without_components.append(row)
		elif _add_operation_workstation_costs(
			stock_entry, work_order, row, workstation_cost, op_expense_account
		):
			cost_added = True

	if cost_added:
		for row in without_components:
			_add_operation_cost(stock_entry, work_order, row, op_expense_account)

	return cost_added


def _get_operating_components(row):
	# an operation planned on a Workstation Type has no workstation
	parent, parenttype = (
		(row.workstation, "Workstation") if row.workstation else (row.workstation_type, "Workstation Type")
	)
	return frappe.get_all(
		"Workstation Cost",
		fields=["operating_component", "operating_cost"],
		filters={"parent": parent, "parenttype": parenttype, "operating_cost": (">", 0)},
		order_by="idx",
	)


def _add_operation_workstation_costs(stock_entry, work_order, row, workstation_cost, op_expense_account):
	total_component_rate = sum(flt(wc.operating_cost) for wc in workstation_cost)
	if not (flt(row.actual_operating_cost) and total_component_rate):
		return False

	amount, qty = _get_operation_cost_and_qty(stock_entry, work_order, row)
	if amount <= 0:
		return False

	# A row per component, even a zero amount, so each records the qty consumed
	component_amounts = _split_by_component_rate(amount, workstation_cost, total_component_rate)
	for wc, component_amount in zip(workstation_cost, component_amounts, strict=True):
		expense_account = get_component_account(wc.operating_component, stock_entry.company)
		row_data = _workstation_cost_row(
			expense_account or op_expense_account, row, wc, component_amount, qty
		)
		stock_entry.append("additional_costs", row_data)
	return True


def _split_by_component_rate(amount, workstation_cost, total_component_rate):
	"""Amount per component by rate, rounded on the running total so the shares add up to it."""
	precision = frappe.get_precision("Landed Cost Taxes and Charges", "amount")
	amounts, allocated, cumulative_rate = [], 0.0, 0.0
	for wc in workstation_cost:
		cumulative_rate += flt(wc.operating_cost)
		cumulative_amount = flt(amount * cumulative_rate / total_component_rate, precision)
		amounts.append(flt(cumulative_amount - allocated, precision))
		allocated = cumulative_amount
	return amounts


def _workstation_cost_row(expense_account, row, wc, amount, qty):
	return {
		"expense_account": expense_account,
		"description": _("{0} Operating Cost for operation {1}").format(
			wc.operating_component, row.operation
		),
		"amount": amount,
		"has_operating_cost": 1,
		"operation_id": row.name,
		"operating_component": wc.operating_component,
		"qty": qty,
	}


@frappe.request_cache
def get_component_account(parent, company):
	return frappe.db.get_value(
		"Workstation Operating Component Account", {"parent": parent, "company": company}, "expense_account"
	)


def add_operations_cost(stock_entry, work_order=None, expense_account=None, job_card=None):
	from erpnext.stock.doctype.stock_entry.stock_entry import get_remaining_operating_cost

	remaining_operating_cost = get_remaining_operating_cost(work_order, stock_entry.bom_no)
	if remaining_operating_cost:
		_add_remaining_operating_cost(
			stock_entry, work_order, expense_account, job_card, remaining_operating_cost
		)

	_add_additional_operating_cost(stock_entry, work_order, expense_account, job_card)
	_add_corrective_operation_cost(stock_entry, work_order, expense_account, job_card)


def _add_remaining_operating_cost(stock_entry, work_order, expense_account, job_card, remaining_cost):
	from erpnext.stock.doctype.stock_entry.stock_entry import uses_sub_assembly_operating_cost

	if add_operating_cost_component_wise(stock_entry, work_order, expense_account, job_card=job_card):
		_add_fg_based_operating_cost(stock_entry, work_order, expense_account, job_card)
		return
	if job_card:
		for operation in get_costed_operations(work_order, job_card):
			_add_operation_cost(stock_entry, work_order, operation, expense_account)
		return

	if work_order.operations and not uses_sub_assembly_operating_cost(work_order, stock_entry.bom_no):
		for operation in work_order.operations:
			_add_operation_cost(stock_entry, work_order, operation, expense_account)
		_add_fg_based_operating_cost(stock_entry, work_order, expense_account)
		return

	_append_operating_cost(stock_entry, expense_account, remaining_cost * flt(stock_entry.fg_completed_qty))


def _add_operation_cost(stock_entry, work_order, operation, expense_account):
	amount, qty = _get_operation_cost_and_qty(stock_entry, work_order, operation)
	if amount > 0:
		_append_operating_cost(stock_entry, expense_account, amount, operation_id=operation.name, qty=qty)


def _get_operation_cost_and_qty(stock_entry, work_order, operation):
	from erpnext.stock.doctype.stock_entry.stock_entry import get_consumed_operating_cost

	qty = flt(stock_entry.fg_completed_qty)
	if not flt(operation.completed_qty):
		cost_per_unit = flt(operation.planned_operating_cost) / flt(work_order.qty) if work_order.qty else 0
		return cost_per_unit * qty, qty

	consumed = get_consumed_operating_cost(work_order.name, stock_entry.bom_no, operation.name)
	remaining_cost = flt(operation.actual_operating_cost) - sum(flt(row.consumed_cost) for row in consumed)
	remaining_qty = flt(operation.completed_qty) - max((flt(row.consumed_qty) for row in consumed), default=0)
	if remaining_qty <= 0:
		return 0, 0

	# a job card entry's loss is its operation's own, which completed qty leaves out
	if stock_entry.job_card:
		qty = flt(qty - flt(stock_entry.process_loss_qty), stock_entry.precision("fg_completed_qty"))

	qty = min(remaining_qty, qty)
	return remaining_cost / remaining_qty * qty, qty


def _append_operating_cost(stock_entry, expense_account, amount, **operation_fields):
	stock_entry.append(
		"additional_costs",
		{
			"expense_account": expense_account,
			"description": _("Operating Cost as per Work Order / BOM"),
			"amount": flt(amount, frappe.get_precision("Landed Cost Taxes and Charges", "amount")),
			"has_operating_cost": 1,
			**operation_fields,
		},
	)


def _add_fg_based_operating_cost(stock_entry, work_order, expense_account, job_card=None):
	"""FG-based costs of the multi-level BOM tree, next to the costs of its operations."""
	if job_card or not work_order.use_multi_level_bom:
		return

	unit_cost = get_op_cost_from_sub_assemblies(work_order.bom_no, skip_boms_with_operations=True)
	if unit_cost:
		_append_operating_cost(stock_entry, expense_account, unit_cost * flt(stock_entry.fg_completed_qty))


def makes_semi_finished_good(work_order, job_card=None) -> bool:
	"""Work order level costs go to the finished good, not to a semi-finished good of a job card."""
	return bool(job_card and job_card.finished_good and job_card.finished_good != work_order.production_item)


def _add_additional_operating_cost(stock_entry, work_order, expense_account, job_card=None):
	if not (work_order and work_order.additional_operating_cost and work_order.qty):
		return

	if makes_semi_finished_good(work_order, job_card):
		return

	per_unit = flt(work_order.additional_operating_cost) / flt(work_order.qty)
	if not per_unit:
		return

	stock_entry.append(
		"additional_costs",
		{
			"expense_account": expense_account,
			"description": "Additional Operating Cost",
			"amount": per_unit * flt(stock_entry.fg_completed_qty),
		},
	)


def _add_corrective_operation_cost(stock_entry, work_order, expense_account, job_card=None):
	if not (work_order and work_order.corrective_operation_cost and _corrective_cost_enabled()):
		return

	if makes_semi_finished_good(work_order, job_card):
		return

	max_qty = _max_operation_quantity(work_order) - work_order.produced_qty
	remaining = work_order.corrective_operation_cost - _utilised_corrective_cost(work_order)
	stock_entry.append(
		"additional_costs",
		{
			"expense_account": expense_account,
			"description": "Corrective Operation Cost",
			"has_corrective_cost": 1,
			"amount": remaining / max_qty * flt(stock_entry.fg_completed_qty),
		},
	)


def _max_operation_quantity(work_order):
	table = frappe.qb.DocType("Job Card")
	query = (
		frappe.qb.from_(table)
		.select(Sum(table.total_completed_qty).as_("qty"))
		.where(
			(table.docstatus == 1)
			& (table.work_order == work_order.name)
			& (table.is_corrective_job_card == 0)
		)
		.groupby(table.operation)
	)
	if work_order.track_semi_finished_goods:
		# semi-finished good quantities are not finished good units
		query = query.where(table.finished_good == work_order.production_item)

	return min([d.qty for d in query.run(as_dict=True)], default=0)


def _corrective_cost_enabled():
	return cint(
		frappe.db.get_single_value(
			"Manufacturing Settings", "add_corrective_operation_cost_in_finished_good_valuation"
		)
	)


def _utilised_corrective_cost(work_order):
	"""Corrective operation cost booked by Manufacture entries and Subcontracting Receipts, net of returns."""
	charges = frappe.qb.DocType("Landed Cost Taxes and Charges")
	on_entries = charges.parent.isin(_manufacture_stock_entries(work_order))
	on_receipts = (
		(charges.work_order == work_order.name)
		& (charges.parenttype == "Subcontracting Receipt")
		& (charges.docstatus == 1)
	)
	query = (
		frappe.qb.from_(charges)
		.select(Sum(charges.amount))
		.where((charges.has_corrective_cost == 1) & (on_entries | on_receipts))
	)
	return flt(query.run()[0][0])


def _manufacture_stock_entries(work_order):
	stock_entry = frappe.qb.DocType("Stock Entry")
	return (
		frappe.qb.from_(stock_entry)
		.select(stock_entry.name)
		.where(
			(stock_entry.docstatus == 1)
			& (stock_entry.work_order == work_order.name)
			& (stock_entry.purpose == "Manufacture")
		)
	)


def get_subcontracted_work_order_costs(work_order, qty_by_item_row):
	"""Additional cost rows of a Work Order for the finished goods of its subcontracted final operation."""
	row = {
		"expense_account": get_default_account(work_order.company, OPERATING_COST),
		"work_order": work_order.name,
	}
	additional_per_unit = flt(work_order.additional_operating_cost) / flt(work_order.qty)
	corrective_per_unit = _subcontracted_corrective_cost_per_unit(work_order, sum(qty_by_item_row.values()))
	qtys = list(qty_by_item_row.values())
	precision = frappe.get_precision(
		"Landed Cost Taxes and Charges", "amount", currency=erpnext.get_company_currency(work_order.company)
	)
	amounts = zip(
		qty_by_item_row,
		_split_per_unit_cost(additional_per_unit, qtys, precision),
		_split_per_unit_cost(corrective_per_unit, qtys, precision),
		strict=True,
	)

	costs = []
	for item_row, additional_amount, corrective_amount in amounts:
		if additional_per_unit:
			costs.append(
				{
					**row,
					"item_row": item_row,
					"description": "Additional Operating Cost",
					"amount": additional_amount,
				}
			)
		if corrective_per_unit:
			costs.append(
				{
					**row,
					"item_row": item_row,
					"description": "Corrective Operation Cost",
					"has_corrective_cost": 1,
					"amount": corrective_amount,
				}
			)
	return costs


def _split_per_unit_cost(per_unit_cost, qtys, precision):
	"""Cost of each qty, rounded on the running total so the shares add up to the cost of all qtys."""
	amounts, allocated, cumulative_qty = [], 0.0, 0.0
	for qty in qtys:
		cumulative_qty += qty
		cumulative_amount = flt(per_unit_cost * cumulative_qty, precision)
		amounts.append(flt(cumulative_amount - allocated, precision))
		allocated = cumulative_amount
	return amounts


def _subcontracted_corrective_cost_per_unit(work_order, receipt_qty):
	"""Corrective operation cost left, over the qty left to produce, but at least over this receipt's qty."""
	if not (work_order.corrective_operation_cost and _corrective_cost_enabled()):
		return 0

	# a subcontracted job card records no completed qty, so the Work Order qty is the limit
	remaining_qty = max(flt(work_order.qty) - _subcontracted_qty_received(work_order), receipt_qty)
	remaining_cost = flt(work_order.corrective_operation_cost) - _utilised_corrective_cost(work_order)
	return remaining_cost / remaining_qty


def _subcontracted_qty_received(work_order):
	"""Finished good qty received for the subcontracted final operation, process loss included."""
	job_card = frappe.qb.DocType("Job Card")
	item = frappe.qb.DocType("Subcontracting Receipt Item")
	returned = item.as_("returned")
	query = (
		frappe.qb.from_(item)
		.inner_join(job_card)
		.on(job_card.name == item.job_card)
		.left_join(returned)
		.on(returned.name == item.subcontracting_receipt_item)
		.select(Sum(item.qty + item.process_loss_qty))
		.where(
			(item.docstatus == 1)
			# a return from the rejected warehouse takes back no Work Order costs
			& (returned.rejected_warehouse.isnull() | (item.warehouse != returned.rejected_warehouse))
			& (job_card.work_order == work_order.name)
			& (job_card.is_subcontracted == 1)
			& (job_card.is_corrective_job_card == 0)
			& (job_card.finished_good == work_order.production_item)
		)
	)
	return flt(query.run()[0][0])


def get_op_cost_from_sub_assemblies(bom_no, op_cost=0, skip_boms_with_operations=False):
	"""Per unit operating cost of the BOM tree. Skipped BOMs are costed by Work Order operations."""
	conversion_rate = flt(frappe.get_cached_value("BOM", bom_no, "conversion_rate")) or 1
	unit_cost = _get_unit_operating_cost(bom_no, {}, skip_boms_with_operations)
	return flt(op_cost) + unit_cost * conversion_rate


def _get_unit_operating_cost(bom_no, unit_costs, skip_boms_with_operations=False):
	if bom_no in unit_costs:
		return unit_costs[bom_no]

	bom = frappe.get_cached_value(
		"BOM", bom_no, ["operating_cost", "quantity", "with_operations"], as_dict=True
	)
	quantity = flt(bom.quantity) or 1
	cost = 0 if skip_boms_with_operations and bom.with_operations else flt(bom.operating_cost) / quantity

	for row in frappe.get_all(
		"BOM Item",
		filters={"parent": bom_no, "parenttype": "BOM", "docstatus": 1, "bom_no": ("is", "set")},
		fields=["bom_no", "stock_qty"],
	):
		child_cost = _get_unit_operating_cost(row.bom_no, unit_costs, skip_boms_with_operations)
		cost += flt(row.stock_qty) / quantity * child_cost

	unit_costs[bom_no] = cost
	return cost


def get_secondary_items_from_sub_assemblies(bom_no, company, qty, secondary_items=None):
	from erpnext.manufacturing.doctype.bom.bom import get_bom_items_as_dict

	if not secondary_items:
		secondary_items = {}

	for row in _child_bom_items_with_qty(bom_no):
		if not row.bom_no:
			continue

		qty = flt(row.qty) * flt(qty)
		items = get_bom_items_as_dict(row.bom_no, company, qty=qty, fetch_exploded=0, fetch_secondary_items=1)
		secondary_items.update(items)
		get_secondary_items_from_sub_assemblies(row.bom_no, company, qty, secondary_items)

	return secondary_items


def _child_bom_items_with_qty(bom_no):
	return frappe.get_all(
		"BOM Item", filters={"parent": bom_no, "docstatus": 1}, fields=["bom_no", "qty"], order_by="idx asc"
	)
