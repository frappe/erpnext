# Copyright (c) 2022, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt

from collections import defaultdict

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.model.mapper import get_mapped_doc
from frappe.utils import comma_and, flt, get_datetime, get_link_to_form

from erpnext.accounts.doctype.accounting_dimension.accounting_dimension import get_accounting_dimensions

ROW_BASED_CHARGE_TYPES = ("On Previous Row Amount", "On Previous Row Total")


@frappe.whitelist()
def make_subcontract_return_against_rejected_warehouse(source_name: str):
	from erpnext.controllers.sales_and_purchase_return import make_return_doc

	return make_return_doc("Subcontracting Receipt", source_name, return_against_rejected_qty=True)


@frappe.whitelist()
def make_subcontract_return(source_name: str, target_doc: str | dict | Document | None = None):
	from erpnext.controllers.sales_and_purchase_return import make_return_doc

	return make_return_doc("Subcontracting Receipt", source_name, target_doc)


@frappe.whitelist(methods=["POST"])
def make_purchase_receipt(
	source_name: Document | str,
	target_doc: str | dict | Document | None = None,
	save: bool = False,
	submit: bool = False,
	notify: bool = False,
):
	if isinstance(source_name, str):
		source_doc = frappe.get_doc("Subcontracting Receipt", source_name, check_permission="read")
	else:
		source_doc = source_name

	if source_doc.is_return:
		return

	if source_doc.docstatus != 1:
		frappe.throw(
			_("Submit Subcontracting Receipt {0} before making a Purchase Receipt").format(source_doc.name)
		)

	receipt_rows = get_purchase_receipt_rows(source_doc.name)
	if receipt_rows and has_rows_without_order_line(source_doc):
		throw_purchase_receipt_already_made(receipt_rows[0].parent, source_doc.name)

	if not get_purchase_orders(source_doc):
		frappe.throw(
			_("Purchase Order Item reference is missing in Subcontracting Receipt {0}").format(
				source_doc.name
			)
		)

	qty_left = get_qty_left_after_returns(source_doc)
	service_qty_left = get_service_qty_left(source_doc, qty_left, receipt_rows)
	po_sr_items = defaultdict(list)
	purchase_orders = []
	for item in source_doc.items:
		left = qty_left[item.name]
		has_qty_left = flt(left.qty, item.precision("qty")) or flt(
			left.rejected_qty, item.precision("rejected_qty")
		)
		service_left = service_qty_left.get(item.purchase_order_item)
		if item.purchase_order and has_qty_left and (not service_left or service_left.received_qty > 0):
			po_sr_items[item.purchase_order_item].append(item)
			if item.purchase_order not in purchase_orders:
				purchase_orders.append(item.purchase_order)

	if not purchase_orders:
		if receipt_rows:
			throw_purchase_receipt_already_made(receipt_rows[0].parent, source_doc.name)
		frappe.throw(_("All items of Subcontracting Receipt {0} are returned").format(source_doc.name))

	if not can_combine_purchase_orders(purchase_orders):
		frappe.throw(get_uncombinable_orders_message(purchase_orders), title=_("Cannot Combine Orders"))

	def update_item(obj, target, source_parent):
		sr_items = po_sr_items[obj.name]

		target.update(
			{
				"qty": service_qty_left[obj.name].qty,
				"rejected_qty": service_qty_left[obj.name].rejected_qty,
				"warehouse": sr_items[0].warehouse,
				"rejected_warehouse": next(
					(item.rejected_warehouse for item in sr_items if item.rejected_warehouse), None
				),
				"subcontracting_receipt_item": sr_items[0].name,
			}
		)

	def post_process(source, target):
		target.set_missing_values()
		target.update(
			{
				"posting_date": source_doc.posting_date,
				"posting_time": source_doc.posting_time,
				"subcontracting_receipt": source_doc.name,
				"supplier_warehouse": source_doc.supplier_warehouse,
				"is_subcontracted": 1,
			}
		)

	target_doc = None
	first_order_charges = 0
	for po_name in purchase_orders:
		is_first_order = target_doc is None
		charges_before = len(target_doc.taxes) if target_doc else 0
		target_doc = get_mapped_doc(
			"Purchase Order",
			po_name,
			{
				"Purchase Order": {
					"doctype": "Purchase Receipt",
					"field_map": {"supplier_warehouse": "supplier_warehouse"},
					"validation": {
						"docstatus": ["=", 1],
					},
				},
				"Purchase Order Item": {
					"doctype": "Purchase Receipt Item",
					"field_map": {
						"name": "purchase_order_item",
						"parent": "purchase_order",
						"bom": "bom",
					},
					"postprocess": update_item,
					"condition": lambda doc: doc.name in po_sr_items,
				},
				"Purchase Taxes and Charges": {
					"doctype": "Purchase Taxes and Charges",
					"field_map": {"name": "purchase_order_charges"},
					"reset_value": is_first_order,
					# for POs created in earlier version with tax_withholding_row
					"condition": lambda doc: (
						not doc.is_tax_withholding_account and (is_first_order or doc.charge_type == "Actual")
					),
				},
			},
			target_doc,
			postprocess=post_process,
		)
		if is_first_order:
			first_order_charges = len(target_doc.taxes)
		else:
			merge_order_charges(target_doc, first_order_charges, charges_before)

	if receipt_rows:
		receipts = get_receipts_and_their_returns(receipt_rows)
		orders_on_receipts = {row.purchase_order for row in receipt_rows}
		remove_charges_on_receipts(
			target_doc,
			receipts,
			get_purchase_orders(source_doc),
			orders_on_receipts - set(purchase_orders),
		)
		remove_discount_on_receipts(target_doc, receipts)

	target_doc.calculate_taxes_and_totals()

	if not target_doc.get("items"):
		add_po_items_to_pr(po_sr_items, qty_left, target_doc)
		if not target_doc.get("items"):
			frappe.throw(
				_("No items of Subcontracting Receipt {0} are left to add to a Purchase Receipt").format(
					source_doc.name
				)
			)

	if (save or submit) and frappe.has_permission(target_doc.doctype, "create"):
		target_doc.save()

		if submit and frappe.has_permission(target_doc.doctype, "submit", target_doc):
			frappe.db.savepoint("submit_subcontracting_receipt")
			try:
				target_doc.submit()
			except Exception as e:
				frappe.db.rollback(save_point="submit_subcontracting_receipt")
				target_doc.add_comment("Comment", _("Submit Action Failed") + "<br><br>" + str(e))

		if notify:
			frappe.msgprint(
				_("Purchase Receipt {0} created.").format(
					get_link_to_form(target_doc.doctype, target_doc.name)
				),
				indicator="green",
				alert=True,
			)

	return target_doc


def get_received_qty(scr_doc) -> dict[str, dict]:
	"""Accepted and rejected qty of each receipt row; the job worker did the work on units lost in process too."""
	return {
		item.name: frappe._dict(
			qty=flt(item.qty) + flt(item.process_loss_qty), rejected_qty=flt(item.rejected_qty)
		)
		for item in scr_doc.items
	}


def get_qty_left_after_returns(scr_doc) -> dict[str, dict]:
	"""Accepted and rejected qty of each receipt row, less what submitted returns sent back."""
	from erpnext.controllers.sales_and_purchase_return import is_rejected_subcontracting_return

	rows = {item.name: item for item in scr_doc.items}
	qty_left = get_received_qty(scr_doc)

	# return qty is negative
	for returned in frappe.get_all(
		"Subcontracting Receipt Item",
		filters={"subcontracting_receipt_item": ["in", list(rows)], "docstatus": 1},
		fields=[
			"subcontracting_receipt_item",
			"qty",
			"rejected_qty",
			"warehouse",
			"return_qty_from_rejected_warehouse",
		],
	):
		row = rows[returned.subcontracting_receipt_item]
		left = qty_left[row.name]
		from_rejected = is_rejected_subcontracting_return(returned, row.rejected_warehouse)
		left["rejected_qty" if from_rejected else "qty"] += flt(returned.qty)
		left.rejected_qty += flt(returned.rejected_qty)

	return qty_left


def get_service_qty_left(scr_doc, qty_left: dict, receipt_rows: list) -> dict[str, dict]:
	"""Service qty by order line that is not on one of the Purchase Receipts in `receipt_rows`."""
	accepted, rejected = defaultdict(float), defaultdict(float)
	for item in scr_doc.items:
		accepted[item.purchase_order_item] += qty_left[item.name].qty
		rejected[item.purchase_order_item] += qty_left[item.name].rejected_qty

	accepted_on_receipts, received_on_receipts = defaultdict(float), defaultdict(float)
	for row in receipt_rows:
		accepted_on_receipts[row.purchase_order_item] += row.stock_qty_left
		received_on_receipts[row.purchase_order_item] += row.stock_qty_left + row.rejected_stock_qty_left

	precision = frappe.get_precision("Purchase Receipt Item", "qty")
	service_qty_left = {}
	for line in frappe.get_all(
		"Purchase Order Item",
		filters={"name": ["in", [name for name in accepted if name]], "fg_item_qty": [">", 0]},
		fields=["name", "qty", "fg_item_qty", "conversion_factor"],
	):
		ratio = line.qty / line.fg_item_qty
		# a receipt can have another conversion factor than the order
		conversion_factor = flt(line.conversion_factor) or 1
		# the receipts hold rounded qtys, so the whole qty is rounded before they are taken off
		total_qty = flt(ratio * (accepted[line.name] + rejected[line.name]), precision)
		accepted_qty = flt(ratio * accepted[line.name], precision)
		received = flt(total_qty - received_on_receipts[line.name] / conversion_factor, precision)
		# a receipt can reject units that were accepted here
		qty = min(
			max(flt(accepted_qty - accepted_on_receipts[line.name] / conversion_factor, precision), 0),
			received,
		)
		service_qty_left[line.name] = frappe._dict(
			qty=qty,
			rejected_qty=flt(received - qty, precision),
			received_qty=received,
			conversion_factor=conversion_factor,
		)

	return service_qty_left


def get_purchase_receipt_rows(
	subcontracting_receipt: str, exclude: str | None = None, for_update: bool = False
) -> list[dict]:
	"""Rows of the draft and submitted Purchase Receipts made against a Subcontracting Receipt."""
	receipt = frappe.qb.DocType("Purchase Receipt")
	row = frappe.qb.DocType("Purchase Receipt Item")
	query = (
		frappe.qb.from_(row)
		.inner_join(receipt)
		.on(receipt.name == row.parent)
		.select(
			row.name,
			row.parent,
			receipt.creation,
			row.docstatus,
			row.purchase_order,
			row.purchase_order_item,
			row.qty,
			row.rejected_qty,
			row.conversion_factor,
			row.amount_difference_with_purchase_invoice,
		)
		.where(
			(receipt.subcontracting_receipt == subcontracting_receipt)
			& (receipt.is_return == 0)
			& (receipt.docstatus < 2)
			& (receipt.name != (exclude or ""))
		)
	)
	if for_update:
		query = query.for_update()

	rows = query.run(as_dict=True)
	set_stock_qty_left(rows)
	return rows


def set_stock_qty_left(receipt_rows: list):
	"""Set the accepted and rejected stock qty of Purchase Receipt rows, less what Purchase Returns sent back."""
	rows = {row.name: row for row in receipt_rows}
	for row in receipt_rows:
		conversion_factor = flt(row.conversion_factor) or 1
		row.stock_qty_left = flt(row.qty) * conversion_factor
		row.rejected_stock_qty_left = flt(row.rejected_qty) * conversion_factor

	if not rows:
		return

	# return qty is negative
	for returned in frappe.get_all(
		"Purchase Receipt Item",
		filters={"purchase_receipt_item": ["in", list(rows)], "docstatus": 1},
		fields=[
			"purchase_receipt_item",
			"qty",
			"rejected_qty",
			"conversion_factor",
			"return_qty_from_rejected_warehouse",
		],
	):
		row = rows[returned.purchase_receipt_item]
		conversion_factor = flt(returned.conversion_factor) or 1
		qty_field = (
			"rejected_stock_qty_left" if returned.return_qty_from_rejected_warehouse else "stock_qty_left"
		)
		row[qty_field] += flt(returned.qty) * conversion_factor
		row.rejected_stock_qty_left += flt(returned.rejected_qty) * conversion_factor


def get_purchase_orders(scr_doc) -> list[str]:
	return list(dict.fromkeys(item.purchase_order for item in scr_doc.items if item.purchase_order))


def can_combine_purchase_orders(purchase_orders: list[str]) -> bool:
	"""One Purchase Receipt carries one currency, one set of rate-based taxes and one header discount."""
	return len(purchase_orders) < 2 or len(get_purchase_order_terms(purchase_orders)) == 1


def get_purchase_order_terms(purchase_orders: list[str]) -> set[tuple]:
	key_fields = get_charge_key_fields()
	taxes = get_purchase_taxes("Purchase Order", purchase_orders, key_fields)
	return {
		(order.currency, get_tax_terms(taxes[order.name], key_fields), get_discount_terms(order))
		for order in frappe.get_all(
			"Purchase Order",
			filters={"name": ["in", purchase_orders]},
			fields=[
				"name",
				"currency",
				"apply_discount_on",
				"additional_discount_percentage",
				"discount_amount",
			],
		)
	}


def get_purchase_taxes(doctype: str, names: list[str], key_fields: list[str]) -> dict[str, list]:
	taxes = defaultdict(list)
	for row in frappe.get_all(
		"Purchase Taxes and Charges",
		filters={
			"parenttype": doctype,
			"parent": ["in", names],
			"is_tax_withholding_account": 0,
		},
		fields=[
			"name",
			"parent",
			"charge_type",
			"row_id",
			"rate",
			"tax_amount",
			"included_in_print_rate",
			"purchase_order_charges",
			*key_fields,
		],
		order_by="idx",
	):
		taxes[row.parent].append(row)

	return taxes


def get_discount_terms(order) -> tuple:
	"""A percentage discount can be shared by orders; an amount discount belongs to its order alone."""
	if flt(order.additional_discount_percentage):
		return (order.apply_discount_on, flt(order.additional_discount_percentage))
	if flt(order.discount_amount):
		return (order.name,)
	return ()


def get_tax_terms(taxes: list, key_fields: list[str]) -> tuple:
	"""Rate-based taxes, plus the Actual charges when a tax is calculated on a previous row."""
	has_row_based_tax = any(row.charge_type in ROW_BASED_CHARGE_TYPES for row in taxes)

	return tuple(
		(
			row.charge_type,
			row.row_id,
			flt(row.rate),
			row.included_in_print_rate,
			*(row.get(field) for field in key_fields),
		)
		for row in taxes
		if has_row_based_tax or row.charge_type != "Actual"
	)


def get_charge_key_fields() -> list[str]:
	return [
		"account_head",
		"category",
		"add_deduct_tax",
		"cost_center",
		"project",
		*get_accounting_dimensions(),
	]


def get_charge_key(row, key_fields: list[str]) -> tuple:
	return tuple(row.get(field) or None for field in key_fields)


def get_uncombinable_orders_message(purchase_orders: list[str]) -> str:
	return _(
		"Purchase Orders {0} have different currencies, taxes or discounts, so they cannot share one Purchase Receipt. Make one Subcontracting Receipt for each Purchase Order."
	).format(comma_and([get_link_to_form("Purchase Order", name) for name in purchase_orders]))


def merge_order_charges(target_doc, first_order_charges: int, order_charges_start: int):
	"""Fold an order's Actual charges into the first order's rows, matching repeated charges by position."""
	key_fields = get_charge_key_fields()

	first_order_rows = defaultdict(list)
	for row in target_doc.taxes[:first_order_charges]:
		if row.charge_type == "Actual":
			first_order_rows[get_charge_key(row, key_fields)].append(row)

	for row in target_doc.taxes[order_charges_start:]:
		if matching_rows := first_order_rows.get(get_charge_key(row, key_fields)):
			first_row = matching_rows.pop(0)
			first_row.tax_amount = flt(first_row.tax_amount) + flt(row.tax_amount)
			first_row.purchase_order_charges = "\n".join([*get_order_rows(first_row), *get_order_rows(row)])
			target_doc.remove(row)

	for idx, row in enumerate(target_doc.taxes, 1):
		row.idx = idx


def get_receipts_and_their_returns(receipt_rows: list) -> list[str]:
	"""Returns take back charges and discount with negative amounts."""
	receipts = list({row.parent for row in receipt_rows})
	return receipts + frappe.get_all(
		"Purchase Receipt", filters={"return_against": ["in", receipts], "docstatus": 1}, pluck="name"
	)


def remove_charges_on_receipts(
	target_doc, receipts: list[str], orders: list[str], orders_without_qty_left: set[str]
):
	"""Take the fixed charges that are on the other Purchase Receipts off the orders' charges."""
	key_fields = get_charge_key_fields()
	order_taxes = get_purchase_taxes("Purchase Order", orders, key_fields)
	# the charges of orders with nothing left are taken first, they are not on this receipt
	orders = sorted(orders, key=lambda order: order not in orders_without_qty_left)
	order_charges = {
		tax.name: tax for order in orders for tax in order_taxes[order] if tax.charge_type == "Actual"
	}
	new_charges = [tax for tax in target_doc.taxes if tax.charge_type == "Actual"]
	# what is left of the row comes from a tax template
	for tax in new_charges:
		tax.tax_amount -= get_linked_amount(tax, order_charges)

	charged_by_key = take_linked_charges(order_charges, get_charges_on_receipts(receipts, key_fields))
	for key, amount in charged_by_key.items():
		charges = [tax for tax in order_charges.values() if get_charge_key(tax, key_fields) == key]
		charged_by_key[key] = take_from_charges(charges, amount)

	for tax in new_charges:
		tax.tax_amount += get_linked_amount(tax, order_charges)
		key = get_charge_key(tax, key_fields)
		charged_by_key[key] = take_from_charges([tax], charged_by_key[key])
		tax.tax_amount = flt(tax.tax_amount, tax.precision("tax_amount"))


def take_linked_charges(order_charges: dict, charges_on_receipts: dict) -> dict[tuple, float]:
	"""Take what receipts charged off the order rows they name, and return the rest by key.
	Rows added by hand, or made before the order rows were stored, name none."""
	charged_by_key = defaultdict(float)
	linked = {rows_and_key: tax for rows_and_key, tax in charges_on_receipts.items() if rows_and_key[0]}
	for (order_rows, key), tax in charges_on_receipts.items():
		if not order_rows:
			# a refund added by hand takes back the linked charges
			charges = [other for (_rows, other_key), other in linked.items() if other_key == key]
			charged_by_key[key] = -take_from_charges(charges, -tax.tax_amount)

	for (order_rows, key), tax in linked.items():
		charges = [charge for row, charge in order_charges.items() if row in order_rows]
		charged_by_key[key] += take_from_charges(charges, tax.tax_amount)

	return charged_by_key


def get_charges_on_receipts(receipts: list[str], key_fields: list[str]) -> dict[tuple, dict]:
	"""Fixed charges by the order rows they were made from, and their key. Rows of fewer orders come first."""
	charges = defaultdict(lambda: frappe._dict(tax_amount=0.0))
	for taxes in get_purchase_taxes("Purchase Receipt", receipts, key_fields).values():
		for tax in taxes:
			if tax.charge_type == "Actual":
				rows_and_key = (get_order_rows(tax), get_charge_key(tax, key_fields))
				charges[rows_and_key].tax_amount += flt(tax.tax_amount)

	return dict(sorted(charges.items(), key=lambda charge: len(charge[0][0])))


def get_order_rows(tax) -> tuple:
	return tuple((tax.purchase_order_charges or "").split())


def get_linked_amount(tax, order_charges: dict) -> float:
	# a tax template can hold rows of another order
	return sum(order_charges[row].tax_amount for row in get_order_rows(tax) if row in order_charges)


def take_from_charges(charges: list, amount: float) -> float:
	"""Take the amount off the charges in turn, and return what they do not cover."""
	for tax in charges:
		taken = get_shared_amount(tax.tax_amount, amount)
		tax.tax_amount -= taken
		amount -= taken

	return amount


def get_shared_amount(*amounts: float) -> float:
	"""The smallest amount, or 0 if the signs differ: a deduction can be negative."""
	if all(amount > 0 for amount in amounts) or all(amount < 0 for amount in amounts):
		return min(amounts, key=abs)

	return 0


def remove_discount_on_receipts(target_doc, receipts: list[str]):
	"""A fixed discount belongs to one order, and its receipts share it."""
	if flt(target_doc.additional_discount_percentage) or not flt(target_doc.discount_amount):
		return

	# mapping the order already took off the discount of submitted receipts
	discounts = frappe.get_all(
		"Purchase Receipt", filters={"name": ["in", receipts], "docstatus": 0}, pluck="discount_amount"
	)
	discount_left = max(flt(target_doc.discount_amount) - sum(flt(discount) for discount in discounts), 0)
	target_doc.discount_amount = flt(discount_left, target_doc.precision("discount_amount"))


def validate_purchase_receipt_qty(purchase_receipt):
	"""Purchase Receipts of one Subcontracting Receipt cannot add up to more than it received."""
	# locked, so two receipts submitted at once cannot take the same qty
	scr_doc = frappe.get_doc(
		"Subcontracting Receipt", purchase_receipt.subcontracting_receipt, for_update=True
	)
	receipt_rows = get_purchase_receipt_rows(scr_doc.name, exclude=purchase_receipt.name, for_update=True)
	if not receipt_rows:
		return

	if has_rows_without_order_line(scr_doc):
		throw_purchase_receipt_already_made(receipt_rows[0].parent, scr_doc.name)

	service_qty_left = get_service_qty_left(scr_doc, get_qty_left_after_returns(scr_doc), receipt_rows)
	stock_qty = defaultdict(float)
	for item in purchase_receipt.items:
		qty = flt(item.qty) + flt(item.rejected_qty)
		stock_qty[item.purchase_order_item] += qty * (flt(item.conversion_factor) or 1)

	for line, line_stock_qty in stock_qty.items():
		# the rows of a duplicated receipt have no order line
		left = service_qty_left[line].received_qty if line in service_qty_left else 0
		if left <= 0:
			receipts = [row.parent for row in receipt_rows if row.purchase_order_item == line]
			throw_purchase_receipt_already_made((receipts or [receipt_rows[0].parent])[0], scr_doc.name)
		qty = flt(
			line_stock_qty / service_qty_left[line].conversion_factor,
			purchase_receipt.precision("qty", "items"),
		)
		if qty > left:
			frappe.throw(
				_(
					"Only {0} is left to receive against Subcontracting Receipt {1}, but the qty is {2}"
				).format(left, get_link_to_form("Subcontracting Receipt", scr_doc.name), qty)
			)


def validate_purchase_return_cancellation(purchase_return):
	"""The returned qty can be on another Purchase Receipt by now."""
	scr_doc = frappe.get_doc(
		"Subcontracting Receipt", purchase_return.subcontracting_receipt, for_update=True
	)
	receipt_rows = get_purchase_receipt_rows(scr_doc.name, for_update=True)
	if len({row.parent for row in receipt_rows}) < 2:
		return

	left_of_received = get_service_qty_left(scr_doc, get_received_qty(scr_doc), receipt_rows)
	left_after_returns = get_service_qty_left(scr_doc, get_qty_left_after_returns(scr_doc), receipt_rows)
	returned_on = get_datetime(purchase_return.creation)
	lines_received_later = {row.purchase_order_item for row in receipt_rows if row.creation > returned_on}

	def is_over_received(line: str) -> bool:
		# without a later receipt, the receipts can hold goods that a Subcontract Return sent back since
		left = left_after_returns if line in lines_received_later else left_of_received
		return line in left and left[line].received_qty < 0

	if any(is_over_received(item.purchase_order_item) for item in purchase_return.items):
		frappe.throw(
			_(
				"Cannot cancel this Purchase Return because its qty is on another Purchase Receipt of Subcontracting Receipt {0}"
			).format(get_link_to_form("Subcontracting Receipt", scr_doc.name))
		)


def has_rows_without_order_line(scr_doc) -> bool:
	"""Receipts made before the order line was stored cannot tell which qty is on a Purchase Receipt."""
	return any(item.purchase_order and not item.purchase_order_item for item in scr_doc.items)


def throw_purchase_receipt_already_made(purchase_receipt: str, subcontracting_receipt: str):
	frappe.throw(
		_("Purchase Receipt {0} is already made against Subcontracting Receipt {1}").format(
			get_link_to_form("Purchase Receipt", purchase_receipt), subcontracting_receipt
		)
	)


def add_po_items_to_pr(po_sr_items, qty_left, target_doc):
	fg_items = defaultdict(float)
	for sr_items in po_sr_items.values():
		for item in sr_items:
			fg_items[(item.item_code, item.purchase_order)] += qty_left[item.name].qty

	po_docs = {po_name: frappe.get_doc("Purchase Order", po_name) for _item_code, po_name in fg_items}

	for (item_code, po_name), fg_qty in fg_items.items():
		order_items = [item for item in po_docs[po_name].items if item.fg_item == item_code and item.qty]
		for item in order_items:
			fg_qty_taken = fg_qty
			# the last line takes the rest, so an over receipt is left to its validation
			if item != order_items[-1]:
				open_qty = max(flt(item.qty) - flt(item.received_qty), 0)
				fg_qty_taken = min(fg_qty, open_qty * item.fg_item_qty / item.qty)

			fg_qty -= fg_qty_taken
			qty = flt(fg_qty_taken * item.qty / item.fg_item_qty, item.precision("qty"))
			if qty:
				target_doc.append(
					"items",
					{
						"item_code": item.item_code,
						"item_name": item.item_name,
						"description": item.description,
						"qty": qty,
						"uom": item.uom,
						"conversion_factor": item.conversion_factor,
						"rate": item.rate,
						"warehouse": item.warehouse,
						"purchase_order": item.parent,
						"purchase_order_item": item.name,
						"project": item.project,
						"cost_center": item.cost_center,
					},
				)
