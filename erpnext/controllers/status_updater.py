# Copyright (c) 2015, Frappe Technologies Pvt. Ltd. and Contributors
# License: GNU General Public License v3. See license.txt


import frappe
from frappe import _
from frappe.model.document import Document
from frappe.query_builder.functions import IfNull, Sum
from frappe.utils import comma_or, flt, get_link_to_form, getdate, now, nowdate, safe_div

from erpnext.controllers.item_close import closed_rows_settle, has_closable_items

# percentages at or above this count as complete; anything short of it is rounding
COMPLETE_PERCENTAGE = 99.999999


class OverAllowanceError(frappe.ValidationError):
	pass


def validate_status(status, options):
	if status not in options:
		frappe.throw(_("Status must be one of {0}").format(comma_or(options)))


status_map = {
	"Lead": [
		["Open", "eval:self.status in ('Opportunity', 'Quotation', 'Lost Quotation')"],
		["Lost Quotation", "has_lost_quotation"],
		["Opportunity", "has_opportunity"],
		["Quotation", "has_quotation"],
		["Converted", "has_customer"],
	],
	"Opportunity": [
		["Open", "eval:self.status=='Quotation'"],
		["Lost", "eval:self.status=='Lost'"],
		["Lost", "has_lost_quotation"],
		["Quotation", "has_active_quotation"],
		["Converted", "has_ordered_quotation"],
		["Closed", "eval:self.status=='Closed'"],
	],
	"Quotation": [
		["Draft", None],
		["Open", "eval:self.docstatus==1"],
		["Lost", "eval:self.status=='Lost'"],
		["Partially Ordered", "is_partially_ordered"],
		["Ordered", "is_fully_ordered"],
		["Cancelled", "eval:self.docstatus==2"],
	],
	"Supplier Quotation": [
		["Draft", None],
		["Submitted", "eval:self.docstatus==1"],
		[
			"Expired",
			"eval:self.docstatus==1 and self.valid_till and getdate(self.valid_till) < getdate(nowdate())",
		],
		["Stopped", "eval:self.status=='Stopped'"],
		["Partially Ordered", "is_partially_ordered"],
		["Ordered", "is_fully_ordered"],
		["Cancelled", "eval:self.docstatus==2"],
	],
	"Sales Order": [
		["Draft", None],
		[
			"To Deliver and Bill",
			"eval:self.per_delivered < 100 and self.per_billed < 100 and self.docstatus == 1",
		],
		[
			"To Bill",
			"eval:(self.per_delivered >= 100 or self.skip_delivery_note) and self.per_billed < 100 and self.docstatus == 1",
		],
		[
			"To Deliver",
			"eval:self.per_delivered < 100 and self.per_billed >= 100 and self.docstatus == 1 and not self.skip_delivery_note",
		],
		[
			"To Pay",
			"eval:self.advance_payment_status == 'Requested' and self.docstatus == 1",
		],
		[
			"Completed",
			"eval:(self.per_delivered >= 100 or self.skip_delivery_note) and self.per_billed >= 100 and self.docstatus == 1",
		],
		["Cancelled", "eval:self.docstatus==2"],
		["Closed", "eval:self.status=='Closed' and self.docstatus != 2"],
		["On Hold", "eval:self.status=='On Hold'"],
	],
	"Purchase Order": [
		["Draft", None],
		["To Bill", "eval:self.per_received >= 100 and self.per_billed < 100 and self.docstatus == 1"],
		[
			"To Receive",
			"eval:self.per_received < 100 and self.per_billed == 100 and self.docstatus == 1",
		],
		[
			"To Receive and Bill",
			"eval:self.per_received < 100 and self.per_billed < 100 and self.docstatus == 1",
		],
		[
			"To Pay",
			"eval:self.advance_payment_status == 'Initiated' and self.docstatus == 1",
		],
		[
			"Completed",
			"eval:self.per_received >= 100 and self.per_billed == 100 and self.docstatus == 1",
		],
		["Delivered", "eval:self.status=='Delivered'"],
		["Cancelled", "eval:self.docstatus==2"],
		["On Hold", "eval:self.status=='On Hold'"],
		["Closed", "eval:self.status=='Closed' and self.docstatus != 2"],
	],
	"Delivery Note": [
		["Draft", None],
		["To Bill", "eval:self.per_billed == 0 and self.docstatus == 1"],
		["Partially Billed", "eval:self.per_billed < 100 and self.per_billed > 0 and self.docstatus == 1"],
		["Completed", "eval:self.per_billed == 100 and self.docstatus == 1"],
		["Return Issued", "eval:self.per_returned == 100 and self.docstatus == 1"],
		["Return", "eval:self.is_return == 1 and self.per_billed == 0 and self.docstatus == 1"],
		["Cancelled", "eval:self.docstatus==2"],
		["Closed", "eval:self.status=='Closed' and self.docstatus != 2"],
	],
	"Purchase Receipt": [
		["Draft", None],
		["To Bill", "eval:self.per_billed == 0 and self.docstatus == 1"],
		["Partly Billed", "eval:self.per_billed > 0 and self.per_billed < 100 and self.docstatus == 1"],
		["Return", "eval:self.is_return == 1 and self.per_billed == 0 and self.docstatus == 1"],
		["Return Issued", "eval:self.per_returned == 100 and self.docstatus == 1"],
		[
			"Completed",
			"eval:(self.per_billed >= 100 and self.docstatus == 1) or (self.docstatus == 1 and self.grand_total == 0 and self.per_returned != 100 and self.is_return == 0)",
		],
		["Cancelled", "eval:self.docstatus==2"],
		["Closed", "eval:self.status=='Closed' and self.docstatus != 2"],
	],
	"Material Request": [
		["Draft", None],
		["Stopped", "eval:self.status == 'Stopped'"],
		["Cancelled", "eval:self.docstatus == 2"],
		["Pending", "eval:self.status != 'Stopped' and self.per_ordered == 0 and self.docstatus == 1"],
		[
			"Ordered",
			"eval:self.status != 'Stopped' and self.per_ordered == 100 and self.docstatus == 1 and self.material_request_type in ['Purchase', 'Manufacture', 'Subcontracting']",
		],
		[
			"Transferred",
			"eval:self.status != 'Stopped' and self.per_ordered == 100 and self.docstatus == 1 and self.material_request_type == 'Material Transfer'",
		],
		[
			"Issued",
			"eval:self.status != 'Stopped' and self.per_ordered == 100 and self.docstatus == 1 and self.material_request_type == 'Material Issue'",
		],
		[
			"Received",
			"eval:self.status != 'Stopped' and self.docstatus == 1 and ((self.per_received == 100 and self.material_request_type == 'Purchase') or (self.per_ordered == 100 and self.material_request_type == 'Customer Provided'))",
		],
		[
			"Partially Received",
			"eval:self.status != 'Stopped' and self.per_received > 0 and self.per_received < 100 and self.docstatus == 1 and self.material_request_type == 'Purchase'",
		],
		[
			"Partially Received",
			"eval:self.status != 'Stopped' and self.per_ordered < 100 and self.per_ordered > 0 and self.docstatus == 1 and self.material_request_type in ['Material Transfer', 'Customer Provided']",
		],
		[
			"Partially Ordered",
			"eval:self.status != 'Stopped' and self.per_ordered < 100 and self.per_ordered > 0 and self.per_received < 100 and self.docstatus == 1 and self.material_request_type not in ['Material Transfer', 'Customer Provided']",
		],
	],
	"POS Opening Entry": [
		["Draft", None],
		["Open", "eval:self.docstatus == 1 and not self.pos_closing_entry"],
		["Closed", "eval:self.docstatus == 1 and self.pos_closing_entry"],
		["Cancelled", "eval:self.docstatus == 2"],
	],
	"POS Closing Entry": [
		["Draft", None],
		["Submitted", "eval:self.docstatus == 1"],
		["Queued", "eval:self.status == 'Queued'"],
		["Failed", "eval:self.status == 'Failed'"],
		["Cancelled", "eval:self.docstatus == 2"],
	],
	"Transaction Deletion Record": [
		["Draft", None],
		["Completed", "eval:self.docstatus == 1"],
	],
	"Pick List": [
		["Draft", None],
		["Open", "eval:self.docstatus == 1"],
		["Completed", "is_fully_transferred"],
		["Partially Transferred", "is_partially_transferred"],
		[
			"Partly Delivered",
			"eval:self.purpose == 'Delivery' and self.delivery_status == 'Partly Delivered'",
		],
		["Completed", "eval:self.purpose == 'Delivery' and self.delivery_status == 'Fully Delivered'"],
		["Cancelled", "eval:self.docstatus == 2"],
	],
	"Blanket Order": [
		["Draft", None],
		["Submitted", "eval:self.docstatus == 1"],
		["Closed", "eval:self.status == 'Closed' and self.docstatus == 1"],
		["Cancelled", "eval:self.docstatus == 2"],
	],
}


class StatusUpdater(Document):
	"""
	Updates the status of the calling records
	Delivery Note: Update Delivered Qty, Update Percent and Validate over delivery
	Sales Invoice: Update Billed Amt, Update Percent and Validate over billing
	Installation Note: Update Installed Qty, Update Percent Qty and Validate over installation
	"""

	def on_discard(self):
		if self.meta.has_field("status"):
			self.db_set("status", "Cancelled")

	def update_prevdoc_status(self):
		self.validate_closed_source_items()
		self.update_qty()
		self.validate_qty()

	def get_closed_source_links(self):
		"""Row links that must not point at a closed source row.

		`status_updater` covers documents whose progress it already tracks.
		Delivery Note and Purchase Receipt are billed through their own services
		instead, so their invoices declare the link in `closed_source_links`.
		"""
		links = [
			(
				args["source_dt"],
				args["join_field"],
				args["target_dt"],
				args["target_parent_dt"],
				args.get("closed_check_exclude_if_field"),
			)
			for args in self.status_updater
			if args.get("target_dt")
			and args.get("target_parent_dt")
			and has_closable_items(args["target_parent_dt"])
		]

		return links + [(*link, None) for link in getattr(self, "closed_source_links", [])]

	def validate_closed_source_items(self):
		"""Block submitting against rows that were closed on the source document."""
		# returns are allowed against a closed document too
		if self.docstatus != 1 or self.get("is_return"):
			return

		for (
			source_dt,
			join_field,
			target_dt,
			target_parent_dt,
			exclude_if_field,
		) in self.get_closed_source_links():
			if not frappe.get_meta(target_dt).has_field("closed"):
				continue

			row_idx = {}
			for d in self.get_all_children(source_dt):
				if d.get(join_field) and not (exclude_if_field and d.get(exclude_if_field)):
					row_idx[d.get(join_field)] = d.idx

			if not row_idx:
				continue

			closed_rows = frappe.get_all(
				target_dt,
				filters={"name": ("in", list(row_idx)), "closed": 1},
				fields=["name", "item_code", "parent"],
			)

			for row in closed_rows:
				frappe.throw(
					_("Row #{0}: Item {1} is closed in {2} {3} and cannot be processed further").format(
						row_idx[row.name],
						frappe.bold(row.item_code),
						_(target_parent_dt),
						frappe.bold(row.parent),
					)
				)

	def set_status(self, update=False, status=None, update_modified=True):
		if self.is_new():
			if self.get("amended_from"):
				self.status = "Draft"
			return

		if self.doctype not in status_map:
			return
		_status = self.status
		# TODO: revise accidential complexity where update has a double meaning, see below
		self.status = status if status else self.status
		new_status = self.get_status()["status"]

		if new_status != _status:
			if new_status not in ("Cancelled", "Partially Ordered", "Ordered", "Issued", "Transferred"):
				self.add_comment("Label", _(new_status))

			self.status = new_status
			if update:
				self.db_set("status", new_status, update_modified=update_modified)

	def get_status(self):
		"""
		Get the status of the document.

		Returns:
		dict: A dictionary containing the status. This allows callers to receive
		a dictionary for efficient bulk updates, for example when `per_billed`
		and other status fields also need to be updated.

		Note:
		Can be overriden on a doctype to implement more localized status updater logic.

		Example:
		{
		"status": "Draft",
		"per_billed": 50,
		"billing_status": "Partly Billed"
		}
		"""
		if self.doctype not in status_map:
			return {
				"status": self.get("status")
			}  # sometimes status field is not present on certain DocTypes such as Stock Entry

		sl = status_map[self.doctype][:]
		sl.reverse()
		# status conditions read parent fields only, so don't load child tables of a lazy doc
		doc = self.get_valid_dict()

		for s in sl:
			if not s[1]:
				return {"status": s[0]}
			elif s[1].startswith("eval:"):
				if frappe.safe_eval(
					s[1][5:],
					None,
					{
						"self": doc,
						"getdate": getdate,
						"nowdate": nowdate,
						"get_value": frappe.db.get_value,
					},
				):
					return {"status": s[0]}
			elif getattr(self, s[1])():
				return {"status": s[0]}

		return {"status": self.status}

	def validate_qty(self):
		"""Validates qty at row level"""
		selling_doctypes = ("Sales Order", "Sales Invoice", "Delivery Note")
		buying_doctypes = ("Purchase Order", "Purchase Invoice", "Purchase Receipt")

		for args in self.status_updater:
			if "target_ref_field" not in args:
				continue

			# Reset per-args so each config block uses its own allowance source without
			# leaking cached values from a previous config block.
			self.item_allowance = {}
			self.global_qty_allowance = None
			self.global_amount_allowance = None

			items_to_validate = []
			selling_negative_rate_allowed = frappe.get_single_value(
				"Selling Settings", "allow_negative_rates_for_items"
			)
			buying_negative_rate_allowed = frappe.get_single_value(
				"Buying Settings", "allow_negative_rates_for_items"
			)

			# get unique transactions to update
			for d in self.get_all_children():
				if hasattr(d, "qty") and flt(d.qty) < 0 and not self.get("is_return"):
					frappe.throw(_("For an item {0}, quantity must be a positive number").format(d.item_code))

				if hasattr(d, "qty") and flt(d.qty) > 0 and self.get("is_return"):
					frappe.throw(_("For an item {0}, quantity must be a negative number").format(d.item_code))

				if (not selling_negative_rate_allowed and self.doctype in selling_doctypes) or (
					not buying_negative_rate_allowed and self.doctype in buying_doctypes
				):
					if hasattr(d, "item_code") and hasattr(d, "rate") and flt(d.rate) < 0:
						frappe.throw(
							_(
								"For item {0}, rate must be a positive number. To allow negative rates, enable {1} in {2}"
							).format(
								frappe.bold(d.item_code),
								frappe.bold(_("`Allow Negative rates for Items`")),
								get_link_to_form(
									"Selling Settings"
									if self.doctype in selling_doctypes
									else "Buying Settings"
								),
							),
						)

				if d.doctype == args["source_dt"] and d.get(args["join_field"]):
					items_to_validate.append(
						frappe._dict(
							{
								"name": d.get(args["join_field"]),
								"production_plan_sub_assembly_item": d.get(
									"production_plan_sub_assembly_item"
								),
								"idx": d.idx,
								"child_doc": d,
							}
						)
					)

			# a later return can lower the installation limit below an already-installed qty;
			# cancelling a note only reduces it, so don't re-enforce the limit on cancel
			skip_on_cancel = self.docstatus == 2 and args.get("overflow_type") == "installation"

			if self.get("is_return") and args.get("overflow_type") == "billing":
				if args.get("billing_flag") and not self.get(args["billing_flag"]):
					# the return never changes the order's billed amount
					items_to_validate = []
				elif self.docstatus != 2:
					# a return row lowers billing unless its rate is negative, so check only rows that add to it;
					# use qty and rate since the stored amount is stale when one field is set through the api
					items_to_validate = [
						d
						for d in items_to_validate
						if flt(d.child_doc.get("qty")) * flt(d.child_doc.get("rate")) > 0
					]

			if items_to_validate and args.get("validate_overflow") is not False and not skip_on_cancel:
				pp_sub_assembly_items = [
					item.production_plan_sub_assembly_item
					for item in items_to_validate
					if item.production_plan_sub_assembly_item
				]

				pp_subcontract_items = []
				if pp_sub_assembly_items:
					pp_subcontract_items = frappe.db.get_all(
						"Production Plan Sub Assembly Item",
						filters={
							"name": ("in", pp_sub_assembly_items),
							"type_of_manufacturing": "Subcontract",
						},
						pluck="name",
					)

				regular_items = []
				pp_items = []

				for item in items_to_validate:
					if item.production_plan_sub_assembly_item in pp_subcontract_items:
						pp_items.append(item.name)
					else:
						regular_items.append(item.name)

				item_details = []

				# Query regular items with item_code field
				if regular_items:
					item_details.extend(self.fetch_items_with_pending_qty(args, "item_code", regular_items))

				# Query production plan items with production_item field
				if pp_items and args.get("target_dt") in ["Production Plan Sub Assembly Item"]:
					item_details.extend(self.fetch_items_with_pending_qty(args, "production_item", pp_items))

				item_lookup = {item.name: item for item in item_details}

				for child_item in items_to_validate:
					item = item_lookup.get(child_item.name)

					if item:
						item["idx"] = child_item.idx
						item["target_ref_field"] = args["target_ref_field"].replace("_", " ")

						# if not item[args['target_ref_field']]:
						# 	msgprint(_("Note: System will not check over-delivery and over-booking for Item {0} as quantity or amount is 0").format(item.item_code))
						if args.get("no_allowance"):
							item["reduce_by"] = item[args["target_field"]] - item[args["target_ref_field"]]
							if item["reduce_by"] > 0.01:
								self.limits_crossed_error(args, item, "qty")

						elif item[args["target_ref_field"]]:
							self.check_overflow_with_allowance(item, args)

						elif (
							args.get("overflow_type") == "installation"
							and flt(item[args["target_field"]]) > 0
						):
							# nothing left to install (e.g. fully returned) but a positive qty was entered
							item["reduce_by"] = flt(item[args["target_field"]])
							self.limits_crossed_error(args, item, "qty")

	def fetch_items_with_pending_qty(self, args, item_field, items):
		doctype = frappe.qb.DocType(args["target_dt"])
		item_field_col = doctype[item_field]
		target_field = doctype[args["target_field"]]

		is_qty_check = "qty" in args["target_ref_field"]
		is_installation = args.get("overflow_type") == "installation"

		# installation consumes delivered-minus-returned qty, not the raw delivered qty
		# (returned_qty is in stock UOM, so bring it back to the row's sales UOM)
		if is_installation:
			target_ref_value = (
				doctype[args["target_ref_field"]] - doctype.returned_qty / doctype.conversion_factor
			)
		else:
			target_ref_value = doctype[args["target_ref_field"]]

		query = (
			frappe.qb.from_(doctype)
			.select(
				doctype.name,
				item_field_col.as_("item_code"),
				target_ref_value.as_(args["target_ref_field"]),
				target_field,
				doctype.parenttype,
				doctype.parent,
			)
			.where(target_ref_value < target_field)
			.where(doctype.name.isin(items))
			.where(doctype.docstatus == 1)
		)

		# installation is not a stock movement, so bundles and non-stock items are installable too
		if is_qty_check and not is_installation:
			item_table = frappe.qb.DocType("Item")
			bundle = frappe.qb.DocType("Product Bundle")
			# a bundle parent is non-stock, but its packed items move real stock, so limit it like a stock item
			active_bundle_items = (
				frappe.qb.from_(bundle)
				.select(bundle.new_item_code)
				.where((bundle.is_active == 1) & (bundle.docstatus == 1) & (bundle.disabled == 0))
			)
			is_limited = (item_table.is_stock_item == 1) | item_field_col.isin(active_bundle_items)
			if args["target_dt"] == "Purchase Order Item":
				# a subcontracted service row is received with its finished goods, so limit it too
				is_limited |= IfNull(doctype.fg_item, "") != ""

			query = query.join(item_table).on(item_table.name == item_field_col).where(is_limited)

		return query.run(as_dict=True)

	def check_overflow_with_allowance(self, item, args):
		"""
		Checks if there is overflow considering a relaxation allowance.
		"""
		qty_or_amount = "qty" if "qty" in args["target_ref_field"] else "amount"
		global_qty_allowance_field = args.get("global_allowance_field", "over_delivery_receipt_allowance")
		global_qty_allowance_doctype = args.get("global_allowance_doctype", "Stock Settings")
		item_qty_allowance_field = args.get("item_allowance_field", "over_delivery_receipt_allowance")

		# check if overflow is within allowance
		(
			allowance,
			self.item_allowance,
			self.global_qty_allowance,
			self.global_amount_allowance,
		) = get_allowance_for(
			item["item_code"],
			self.item_allowance,
			self.global_qty_allowance,
			self.global_amount_allowance,
			qty_or_amount,
			global_qty_allowance_field,
			global_qty_allowance_doctype,
			item_qty_allowance_field,
		)

		role = None
		if qty_or_amount == "qty":
			if args.get("overflow_type") in ("delivery", "receipt"):
				role = frappe.get_single_value("Stock Settings", "role_allowed_to_over_deliver_receive")
		else:
			role = frappe.get_single_value("Accounts Settings", "role_allowed_to_over_bill")

		overflow_percent = (
			(item[args["target_field"]] - item[args["target_ref_field"]]) / item[args["target_ref_field"]]
		) * 100

		if overflow_percent - allowance > 0.01:
			item["max_allowed"] = flt(item[args["target_ref_field"]] * (100 + allowance) / 100)
			item["reduce_by"] = item[args["target_field"]] - item["max_allowed"]

			if role not in frappe.get_roles():
				self.limits_crossed_error(args, item, qty_or_amount)
			else:
				self.warn_about_bypassing_with_role(item, qty_or_amount, role)

	def limits_crossed_error(self, args, item, qty_or_amount):
		"""Raise exception for limits crossed"""
		if (
			self.doctype in ["Sales Invoice", "Delivery Note"]
			and qty_or_amount == "amount"
			and self.is_internal_customer
		):
			return

		elif (
			self.doctype in ["Purchase Invoice", "Purchase Receipt"]
			and qty_or_amount == "amount"
			and self.is_internal_supplier
		):
			return

		if args["target_dt"] != "Packed Item":
			if args.get("target_dt") == "Material Request Item":
				action_msg = _('To allow over ordering, update "Over Order Allowance" in Buying Settings.')
			elif qty_or_amount == "qty":
				action_msg = _(
					'To allow over receipt / delivery, update "Over Receipt/Delivery Allowance" in Stock Settings or the Item.'
				)
			else:
				action_msg = _(
					'To allow over billing, update "Over Billing Allowance" in Accounts Settings or the Item.'
				)
		else:
			action_msg = None

		frappe.throw(
			_(
				"This document is over limit by {0} {1} for item {4}. Are you making another {3} against the same {2}?"
			).format(
				frappe.bold(_(item["target_ref_field"].title())),
				frappe.bold(item["reduce_by"]),
				frappe.bold(_(args.get("target_dt"))),
				frappe.bold(_(self.doctype)),
				frappe.bold(item.get("item_code")),
			)
			+ ("<br><br>" + action_msg if action_msg else ""),
			OverAllowanceError,
			title=_("Limit Crossed"),
		)

	def warn_about_overflow(self):
		"""Warn about rows over the target qty where going over is allowed."""
		for args in self.status_updater:
			if args.get("warn_on_overflow"):
				self.warn_about_rows_over_target_qty(args)

	def warn_about_rows_over_target_qty(self, args):
		join_field = args["join_field"]
		# the source row holds its qty in the same field as the target row
		qty_field = args["target_ref_field"]
		rows_by_target = {}
		for row in self.get("items"):
			if row.get(join_field):
				rows_by_target.setdefault(row.get(join_field), []).append(row)

		if not rows_by_target:
			return

		targets = frappe.get_all(
			args["target_dt"],
			filters={"name": ("in", list(rows_by_target))},
			fields=["name", "parent", "parenttype", qty_field, args["target_field"]],
		)
		precision = frappe.get_precision(args["target_dt"], qty_field)

		for target in sorted(targets, key=lambda target: rows_by_target[target.name][0].idx):
			rows = rows_by_target[target.name]
			ordered_qty = flt(target[args["target_field"]])
			# a submitted document's rows are already in the target's ordered qty
			if self.docstatus.is_draft():
				ordered_qty += sum(flt(row.get(qty_field)) for row in rows)

			over_qty = flt(ordered_qty - flt(target[qty_field]), precision)
			if over_qty > 0:
				uom = rows[0].stock_uom if qty_field == "stock_qty" else rows[0].uom
				frappe.msgprint(
					_(
						"Row #{0}: Item {1} exceeds the quantity in {2} {3} by {4} {5}, counting all documents made against it."
					).format(
						rows[0].idx,
						frappe.bold(rows[0].item_code),
						_(target.parenttype),
						get_link_to_form(target.parenttype, target.parent),
						frappe.bold(over_qty),
						uom,
					),
					title=_("Quantity Exceeded"),
					indicator="orange",
				)

	def warn_about_bypassing_with_role(self, item, qty_or_amount, role):
		if qty_or_amount == "qty":
			msg = _("Over Receipt/Delivery of {0} {1} ignored for item {2} because you have {3} role.")
		else:
			msg = _("Overbilling of {0} {1} ignored for item {2} because you have {3} role.")

		frappe.msgprint(
			msg.format(
				_(item["target_ref_field"].title()),
				frappe.bold(item["reduce_by"]),
				frappe.bold(item.get("item_code")),
				role,
			),
			indicator="orange",
			alert=True,
		)

	def update_qty(self, update_modified=True):
		"""Updates qty or amount at row level

		:param update_modified: If true, updates `modified` and `modified_by` for target parent doc
		"""
		for args in self.status_updater:
			# condition to include current record (if submit or no if cancel)
			if self.docstatus == 1:
				args["cond"] = " or parent=%s" % frappe.db.escape(self.name)
			else:
				args["cond"] = " and parent!=%s" % frappe.db.escape(self.name)

			self._update_children(args, update_modified)

			if "percent_join_field" in args or "percent_join_field_parent" in args:
				self._update_percent_field_in_targets(args, update_modified)

		from erpnext.manufacturing.doctype.blanket_order.blanket_order import (
			refresh_blanket_orders_of_fulfilled_rows,
		)

		refresh_blanket_orders_of_fulfilled_rows(self)

	def _update_children(self, args, update_modified):
		"""Update quantities or amount in child table"""
		rows = [d for d in self.get_all_children() if d.doctype == args["source_dt"]]
		detail_ids = {d.get(args["join_field"]) for d in rows if d.get(args["join_field"])}
		source_values = self._get_source_values(args, detail_ids)
		second_source_values = self._get_second_source_values(args, detail_ids)

		for d in rows:
			self._update_modified(args, update_modified)

			# updates qty in the child table
			args["detail_id"] = d.get(args["join_field"])

			if args["detail_id"]:
				args["source_dt_value"] = source_values.get(args["detail_id"]) or 0.0
				if second_source_value := second_source_values.get(args["detail_id"]):
					args["source_dt_value"] += flt(second_source_value)

				round_total = args.get("round_to_target_precision")
				if callable(round_total):
					round_total = round_total(d)

				if round_total:
					args["source_dt_value"] = flt(
						args["source_dt_value"], frappe.get_precision(args["target_dt"], args["target_field"])
					)

				target_value = args["source_dt_value"]
				if args.get("target_conversion_factor"):
					target_value = f"{target_value} / {args['target_conversion_factor']}"

				# nosemgrep: frappe-semgrep-rules.rules.security.frappe-sql-format-injection -- fields come from the controller's status_updater config
				frappe.db.sql(
					"""update `tab{target_dt}`
					set {target_field} = {target_value} {update_modified}
					where name=%(detail_id)s""".format(target_value=target_value, **args),
					{"detail_id": args["detail_id"]},
				)

	@staticmethod
	def _get_source_values(args, detail_ids) -> dict:
		"""Sum of the source field of submitted rows, by join field."""
		if not detail_ids:
			return {}

		# nosemgrep: frappe-semgrep-rules.rules.security.frappe-sql-format-injection -- fields come from the controller's status_updater config
		return dict(
			frappe.db.sql(
				"""
				select `{join_field}`, sum({source_field})
					from `tab{source_dt}` where `{join_field}` in %(detail_ids)s
					and (docstatus=1 {cond}) {extra_cond}
					group by `{join_field}`
				""".format(**{**args, "extra_cond": args.get("extra_cond") or ""}),
				{"detail_ids": tuple(detail_ids)},
			)
		)

	@staticmethod
	def _get_second_source_values(args, detail_ids) -> dict:
		"""Sum of the second source field of submitted rows, by second join field."""
		if not (
			detail_ids
			and args.get("second_source_dt")
			and args.get("second_source_field")
			and args.get("second_join_field")
		):
			return {}

		# nosemgrep: frappe-semgrep-rules.rules.security.frappe-sql-format-injection -- fields come from the controller's status_updater config
		return dict(
			frappe.db.sql(
				"""
				select `{second_join_field}`, sum({second_source_field})
					from `tab{second_source_dt}` where `{second_join_field}` in %(detail_ids)s
					and (`tab{second_source_dt}`.docstatus=1) {second_source_extra_cond}
					group by `{second_join_field}`
				""".format(
					**{**args, "second_source_extra_cond": args.get("second_source_extra_cond") or ""}
				),
				{"detail_ids": tuple(detail_ids)},
			)
		)

	@staticmethod
	def _calculate_target_parent_percentage(
		name,
		target_parent_dt,
		target_dt,
		target_ref_field,
		target_field,
		target_parent_field=None,
		exclude_field=None,
	):
		filters = {"parent": name, "parenttype": target_parent_dt}
		if exclude_field:
			filters[exclude_field] = 0

		tracks_closed_rows = closed_rows_settle(target_parent_dt, target_dt, target_parent_field)

		fields = [target_ref_field, target_field]
		if tracks_closed_rows:
			fields.append("closed")

		child_records = frappe.get_all(
			target_dt,
			filters=filters,
			fields=fields,
		)

		if exclude_field and not child_records:
			return 100

		# For operator dicts, the alias is in the "as" key; for strings, use the field name directly
		ref_key = target_ref_field.get("as") if isinstance(target_ref_field, dict) else target_ref_field

		# A closed row is written off, so it leaves the denominator rather than
		# counting as done. The percentage stays a true measure of what was
		# actually received, delivered or billed against what is still expected.
		# Once every row is written off there is nothing left to measure against,
		# so fall back to the whole table and report what actually happened.
		open_records = [r for r in child_records if not (tracks_closed_rows and r["closed"])]
		basis = open_records or child_records

		sum_ref = sum(abs(record[ref_key]) for record in basis)

		if sum_ref > 0:
			percentage = round(
				sum(min(abs(record[target_field]), abs(record[ref_key])) for record in basis) / sum_ref * 100,
				6,
			)
		else:
			percentage = 0

		return percentage

	@staticmethod
	def _snap_full_percentage(percentage):
		# status rules check for a full 100
		return 100 if flt(percentage) >= COMPLETE_PERCENTAGE else percentage

	@staticmethod
	def _determine_status(percentage, keyword):
		if percentage < 0.001:
			return f"Not {keyword}"
		elif percentage >= COMPLETE_PERCENTAGE:
			return f"Fully {keyword}"
		else:
			return f"Partly {keyword}"

	def _update_percent_field_in_targets(self, args, update_modified=True):
		"""Update percent field in parent transaction"""
		if args.get("percent_join_field_parent"):
			# if reference to target doc where % is to be updated, is
			# in source doc's parent form, consider percent_join_field_parent
			if name := self.get(args["percent_join_field_parent"]):
				args["name"] = name
				self._update_percent_field(args, update_modified)
		else:
			distinct_transactions = set(
				d.get(args["percent_join_field"]) for d in self.get_all_children(args["source_dt"])
			)

			for name in distinct_transactions:
				if name:
					args["name"] = name
					self._update_percent_field(args, update_modified)

	def _update_percent_field(self, args, update_modified=True, target=None):
		"""Update percent field in parent transaction.

		Pass `target` when the caller already holds the document to update, loaded from the
		database and not changed in memory since.
		"""

		update_data = {}

		if args.get("target_parent_field"):
			if args.get("billing_percentage") is not None:
				update_data[args.get("target_parent_field")] = args["billing_percentage"]
			else:
				update_data[args.get("target_parent_field")] = self._calculate_target_parent_percentage(
					args["name"],
					args["target_parent_dt"],
					args["target_dt"],
					args["target_ref_field"],
					args["target_field"],
					args["target_parent_field"],
					args.get("exclude_field"),
				)
			update_data[args.get("target_parent_field")] = self._snap_full_percentage(
				update_data[args.get("target_parent_field")]
			)
			# update field
			if args.get("status_field"):
				update_data[args.get("status_field")] = self._determine_status(
					update_data[args.get("target_parent_field")], args["keyword"]
				)

		if update_data:
			target = target or frappe.get_lazy_doc(args["target_parent_dt"], args["name"])
			previous_data = {fieldname: target.get(fieldname) for fieldname in update_data}
			target.update(update_data)  # status calculus might depend on it
			status = target.get_status()
			if status.get("status"):
				for fieldname in status:
					previous_data.setdefault(fieldname, target.get(fieldname))
				update_data.update(status)

			# Nothing to write, and the write would lock and load the full document again.
			if not update_modified and update_data == previous_data:
				return

			target.db_set(update_data, update_modified=update_modified, notify=True)

	def _update_modified(self, args, update_modified):
		if not update_modified:
			args["update_modified"] = ""
			return

		args["update_modified"] = ", modified = {}, modified_by = {}".format(
			frappe.db.escape(now()), frappe.db.escape(frappe.session.user)
		)

	def update_billing_status_for_zero_amount_refdoc(self, ref_dt):
		ref_fieldname = frappe.scrub(ref_dt)

		ref_docs = [item.get(ref_fieldname) for item in (self.get("items") or []) if item.get(ref_fieldname)]
		if not ref_docs:
			return

		zero_amount_refdocs = frappe.get_all(
			ref_dt,
			filters={"docstatus": 1, "base_net_total": 0, "name": ["in", ref_docs]},
			pluck="name",
		)

		if zero_amount_refdocs:
			self.update_billing_status(zero_amount_refdocs, ref_dt, ref_fieldname)

	def update_billing_status(self, zero_amount_refdoc, ref_dt, ref_fieldname):
		for ref_dn in zero_amount_refdoc:
			ref_item = frappe.qb.DocType(f"{ref_dt} Item")
			ref_doc_qty = flt(
				frappe.qb.from_(ref_item)
				.select(Sum(ref_item.qty))
				.where(ref_item.parent == ref_dn)
				.run()[0][0]
			)

			doc_item = frappe.qb.DocType(f"{self.doctype} Item")
			billed_qty = flt(
				frappe.qb.from_(doc_item)
				.select(Sum(doc_item.qty))
				.where((doc_item[ref_fieldname] == ref_dn) & (doc_item.docstatus == 1))
				.run()[0][0]
			)

			per_billed = self._snap_full_percentage(safe_div(min(ref_doc_qty, billed_qty), ref_doc_qty) * 100)

			ref_doc = frappe.get_lazy_doc(ref_dt, ref_dn)

			ref_doc.db_set("per_billed", per_billed)

			# set billling status
			if hasattr(ref_doc, "billing_status"):
				if ref_doc.per_billed < 0.001:
					ref_doc.db_set("billing_status", "Not Billed")
				elif ref_doc.per_billed >= COMPLETE_PERCENTAGE:
					ref_doc.db_set("billing_status", "Fully Billed")
				else:
					ref_doc.db_set("billing_status", "Partly Billed")

			ref_doc.set_status(update=True)


def get_allowance_for(
	item_code,
	item_allowance=None,
	global_qty_allowance=None,
	global_amount_allowance=None,
	qty_or_amount="qty",
	global_qty_allowance_field="over_delivery_receipt_allowance",
	global_qty_allowance_doctype="Stock Settings",
	item_qty_allowance_field="over_delivery_receipt_allowance",
):
	"""
	Returns the allowance for the item, if not set, returns global allowance.

	Args:
	        item_code: The item to get allowance for.
	        item_allowance: Cached per-item allowances from a previous call.
	        global_qty_allowance: Cached global qty allowance from a previous call.
	        global_amount_allowance: Cached global amount allowance from a previous call.
	        qty_or_amount: Whether to return qty or amount allowance.
	        global_qty_allowance_field: The field name on the settings doctype to use for the global qty allowance.
	        global_qty_allowance_doctype: The settings doctype to read the global qty allowance from.
	        item_qty_allowance_field: The field name on the Item doctype to use for the item-level qty allowance override.
	"""
	if item_allowance is None:
		item_allowance = {}
	if qty_or_amount == "qty":
		if item_allowance.get(item_code, frappe._dict()).get("qty"):
			return (
				item_allowance[item_code].qty,
				item_allowance,
				global_qty_allowance,
				global_amount_allowance,
			)
	else:
		if item_allowance.get(item_code, frappe._dict()).get("amount"):
			return (
				item_allowance[item_code].amount,
				item_allowance,
				global_qty_allowance,
				global_amount_allowance,
			)

	qty_allowance, over_billing_allowance = frappe.get_cached_value(
		"Item", item_code, [item_qty_allowance_field, "over_billing_allowance"]
	)

	if qty_or_amount == "qty" and not qty_allowance:
		if global_qty_allowance is None:
			global_qty_allowance = flt(
				frappe.get_single_value(global_qty_allowance_doctype, global_qty_allowance_field)
			)
		qty_allowance = global_qty_allowance
	elif qty_or_amount == "amount" and not over_billing_allowance:
		if global_amount_allowance is None:
			global_amount_allowance = flt(
				frappe.get_cached_value("Accounts Settings", None, "over_billing_allowance")
			)
		over_billing_allowance = global_amount_allowance

	if qty_or_amount == "qty":
		allowance = qty_allowance
		item_allowance.setdefault(item_code, frappe._dict()).setdefault("qty", qty_allowance)
	else:
		allowance = over_billing_allowance
		item_allowance.setdefault(item_code, frappe._dict()).setdefault("amount", over_billing_allowance)

	return allowance, item_allowance, global_qty_allowance, global_amount_allowance
