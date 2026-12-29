# Copyright (c) 2017, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.query_builder import DocType
from frappe.query_builder.functions import Sum
from frappe.utils import cint, flt, get_datetime, get_link_to_form, getdate, time_diff_in_hours

import erpnext
from erpnext.accounts.doctype.accounting_dimension.accounting_dimension import (
	get_accounting_dimensions,
)
from erpnext.accounts.general_ledger import make_gl_entries
from erpnext.assets.doctype.asset.asset import get_asset_account
from erpnext.assets.doctype.asset_activity.asset_activity import add_asset_activity
from erpnext.assets.doctype.asset_depreciation_schedule.asset_depreciation_schedule import (
	reschedule_depreciation,
)
from erpnext.controllers.accounts_controller import AccountsController


# nosemgrep: frappe-semgrep-rules.rules.frappe-modifying-but-not-comitting-other-method
class AssetRepair(AccountsController):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		from erpnext.assets.doctype.asset_repair_consumed_item.asset_repair_consumed_item import (
			AssetRepairConsumedItem,
		)
		from erpnext.assets.doctype.asset_repair_purchase_invoice.asset_repair_purchase_invoice import (
			AssetRepairPurchaseInvoice,
		)

		actions_performed: DF.LongText | None
		amended_from: DF.Link | None
		asset: DF.Link
		asset_name: DF.ReadOnly | None
		asset_value_updated: DF.Check
		capitalize_repair_cost: DF.Check
		company: DF.Link | None
		completion_date: DF.Datetime | None
		consumed_items_cost: DF.Currency
		cost_center: DF.Link | None
		description: DF.LongText | None
		downtime: DF.Data | None
		failure_date: DF.Datetime
		increase_in_asset_life: DF.Int
		invoices: DF.Table[AssetRepairPurchaseInvoice]
		naming_series: DF.Literal["ACC-ASR-.YYYY.-"]
		project: DF.Link | None
		repair_cost: DF.Currency
		repair_status: DF.Literal["Pending", "Completed", "Cancelled"]
		stock_items: DF.Table[AssetRepairConsumedItem]
		total_repair_cost: DF.Currency
	# end: auto-generated types

	def validate(self):
		self.asset_doc = frappe.get_lazy_doc("Asset", self.asset)
		self.validate_asset()
		self.validate_dates()
		self.validate_purchase_invoices()
		self.calculate_consumed_items_cost()
		self.calculate_repair_cost()
		self.calculate_total_repair_cost()
		self.check_repair_status()
		self.set_downtime()

	def on_update(self):
		# Logged in the save, as the status job only sees the final state of quick successive saves
		if self.has_value_changed("repair_status"):
			self.add_repair_activity(self.repair_status)
		# On submit the job is queued from on_submit, after this repair saves its asset
		if self.docstatus.is_draft():
			self.update_status()

	def validate_asset(self):
		if self.asset_doc.docstatus != 1:
			frappe.throw(_("Asset {0} must be submitted").format(get_link_to_form("Asset", self.asset)))
		if self.asset_doc.status in ("Sold", "Scrapped", "Capitalized"):
			frappe.throw(
				_("Asset {0} is in {1} status and cannot be repaired.").format(
					get_link_to_form("Asset", self.asset), self.asset_doc.status
				)
			)
		if self.asset_doc.get_status() == "Fully Depreciated":
			self.capitalize_repair_cost = 0
			self.increase_in_asset_life = 0

	def validate_dates(self):
		if self.repair_status == "Completed" and not self.completion_date:
			frappe.throw(_("Completion Date is mandatory for a completed Asset Repair"))

		if self.completion_date and (getdate(self.failure_date) > getdate(self.completion_date)):
			frappe.throw(
				_("Completion Date can not be before Failure Date. Please adjust the dates accordingly.")
			)

	def validate_purchase_invoices(self):
		self.validate_duplicate_purchase_invoices()
		self.validate_purchase_invoice_status()

		for d in self.invoices:
			self.validate_expense_account(d)
			self.validate_purchase_invoice_repair_cost(d)

	def validate_duplicate_purchase_invoices(self):
		# account wise duplicate check
		purchase_invoices = set()
		duplicates = []
		for row in self.invoices:
			key = (row.purchase_invoice, row.expense_account)
			if key in purchase_invoices:
				duplicates.append((row.idx, row.purchase_invoice, row.expense_account))
			else:
				purchase_invoices.add(key)

		if duplicates:
			duplicate_links = "".join(
				[
					f"<li>{_('Row #{0}:').format(idx)} {get_link_to_form('Purchase Invoice', pi)} - {frappe.bold(account)}</li>"
					for idx, pi, account in duplicates
				]
			)
			msg = _("The following rows are duplicates:") + f"<br><ul>{duplicate_links}</ul>"
			frappe.throw(msg)

	def validate_purchase_invoice_status(self):
		pi_names = [row.purchase_invoice for row in self.invoices]
		docstatus = frappe._dict(
			frappe.db.get_all(
				"Purchase Invoice",
				filters={"name": ["in", pi_names]},
				fields=["name", "docstatus"],
				as_list=True,
			)
		)

		invalid_invoice = []
		for row in self.invoices:
			if docstatus.get(row.purchase_invoice) != 1:
				invalid_invoice.append((row.idx, row.purchase_invoice))

		if invalid_invoice:
			invoice_links = "".join(
				[
					f"<li>{_('Row #{0}:').format(idx)} {get_link_to_form('Purchase Invoice', pi)}</li>"
					for idx, pi in invalid_invoice
				]
			)
			msg = _("The following Purchase Invoices are not submitted:") + f"<br><ul>{invoice_links}</ul>"
			frappe.throw(msg)

	def validate_expense_account(self, row):
		"""Validate that the expense account exists in the purchase invoice for non-stock items."""
		valid_accounts = _get_expense_accounts_for_purchase_invoice(row.purchase_invoice)
		if row.expense_account not in valid_accounts:
			frappe.throw(
				_(
					"Row #{0}: Expense account {1} is not valid for Purchase Invoice {2}. "
					"Only expense accounts from non-stock items are allowed."
				).format(
					row.idx,
					frappe.bold(row.expense_account),
					get_link_to_form("Purchase Invoice", row.purchase_invoice),
				)
			)

	def validate_purchase_invoice_repair_cost(self, row):
		"""Validate that repair cost doesn't exceed available amount."""
		available_amount = _get_unallocated_repair_cost(
			row.purchase_invoice, row.expense_account, exclude_asset_repair=self.name
		)

		row.repair_cost = flt(row.repair_cost, row.precision("repair_cost"))
		if row.repair_cost > available_amount:
			frappe.throw(
				_(
					"Row #{0}: Repair cost {1} exceeds available amount {2} for Purchase Invoice {3} and Account {4}"
				).format(
					row.idx,
					frappe.bold(frappe.format_value(row.repair_cost, {"fieldtype": "Currency"})),
					frappe.bold(frappe.format_value(available_amount, {"fieldtype": "Currency"})),
					get_link_to_form("Purchase Invoice", row.purchase_invoice),
					frappe.bold(row.expense_account),
				)
			)

	def add_repair_activity(self, event: str):
		subject = {
			"Pending": _("Asset out of order due to Asset Repair {0}"),
			"Completed": _("Asset Repair {0} marked as Completed"),
			"Cancelled": _("Asset Repair {0} marked as Cancelled"),
			"Discarded": _("Asset Repair {0} discarded"),
			"Deleted": _("Asset Repair {0} deleted"),
		}[event]
		self.add_asset_activity(subject.format(get_link_to_form("Asset Repair", self.name)))

	def update_status(self):
		frappe.enqueue(
			update_asset_status_after_repair,
			asset=self.asset,
			enqueue_after_commit=True,
			now=frappe.in_test,
		)

	def calculate_consumed_items_cost(self):
		consumed_items_cost = 0.0
		for item in self.get("stock_items"):
			item.total_value = flt(item.valuation_rate) * flt(item.consumed_quantity)
			consumed_items_cost += item.total_value
		self.consumed_items_cost = consumed_items_cost

	def calculate_repair_cost(self):
		self.repair_cost = sum(flt(pi.repair_cost) for pi in self.invoices)

	def calculate_total_repair_cost(self):
		self.total_repair_cost = flt(self.repair_cost) + flt(self.consumed_items_cost)

	def on_submit(self):
		self.decrease_stock_quantity()
		self.set_consumed_items_cost_from_stock_entry()

		if self.get("capitalize_repair_cost"):
			self.update_asset_value()
			self.set_increase_in_asset_life()

			depreciation_note = self.get_depreciation_note()
			reschedule_depreciation(self.asset_doc, depreciation_note)

			self.make_gl_entries()

		self.add_asset_activity()
		self.update_status()

	def cancel_sabb(self):
		for row in self.stock_items:
			if sabb := row.serial_and_batch_bundle:
				row.db_set("serial_and_batch_bundle", None)
				doc = frappe.get_doc("Serial and Batch Bundle", sabb)
				doc.cancel()

	def on_cancel(self):
		self.cancel_stock_entry()

		self.asset_doc = frappe.get_doc("Asset", self.asset)
		if self.get("capitalize_repair_cost"):
			self.update_asset_value()
			self.make_gl_entries(cancel=True)
			self.set_increase_in_asset_life()

			depreciation_note = self.get_depreciation_note()
			reschedule_depreciation(self.asset_doc, depreciation_note)

		self.add_asset_activity()
		self.cancel_sabb()

	def cancel_stock_entry(self):
		stock_entry = frappe.db.get_value("Stock Entry", {"asset_repair": self.name, "docstatus": 1})
		if stock_entry:
			stock_entry = frappe.get_doc("Stock Entry", stock_entry)
			stock_entry.flags.ignore_permissions = True
			stock_entry.cancel()

	def after_delete(self):
		self.close_pending_repair_activity("Deleted")
		self.update_status()

	def on_discard(self):
		self.close_pending_repair_activity("Discarded")
		self.update_status()

	def close_pending_repair_activity(self, event: str):
		if self.repair_status == "Pending":
			self.add_repair_activity(event)

	def check_repair_status(self):
		if self.repair_status != "Completed" and self.docstatus == 1:
			frappe.throw(_("Only an Asset Repair with Repair Status Completed can be submitted."))

	def set_downtime(self):
		# keep downtime in sync with the entered dates, regardless of edit order
		if self.repair_status == "Completed" and self.failure_date and self.completion_date:
			self.downtime = f"{get_downtime(self.failure_date, self.completion_date)} Hrs"
		else:
			self.downtime = None

	def update_asset_value(self):
		total_repair_cost = self.total_repair_cost if self.docstatus == 1 else -1 * self.total_repair_cost

		self.asset_doc.total_asset_cost += flt(total_repair_cost)
		self.asset_doc.additional_asset_cost += flt(total_repair_cost)

		if self.asset_doc.calculate_depreciation:
			for row in self.asset_doc.finance_books:
				row.value_after_depreciation += flt(total_repair_cost)
		else:
			self.update_value_after_depreciation(total_repair_cost)

		self.asset_doc.flags.ignore_validate_update_after_submit = True
		self.asset_doc.flags.ignore_permissions = True
		self.asset_doc.save()
		self.asset_doc.sync_value_after_depreciation()

	def update_value_after_depreciation(self, total_repair_cost: float):
		# repairs submitted before asset_value_updated existed never raised the value, so don't lower it
		if self.docstatus == 2 and not self.asset_value_updated:
			return

		self.asset_doc.value_after_depreciation += flt(total_repair_cost)
		if self.docstatus == 1:
			self.db_set("asset_value_updated", 1)

	def get_total_value_of_stock_consumed(self):
		return sum([flt(item.total_value) for item in self.get("stock_items")])

	def decrease_stock_quantity(self):
		if not self.get("stock_items"):
			return

		stock_entry = frappe.get_doc(
			{
				"doctype": "Stock Entry",
				"stock_entry_type": "Material Issue",
				"company": self.company,
				"asset_repair": self.name,
				"set_posting_time": 1,
				"posting_date": get_datetime(self.completion_date).date(),
				"posting_time": get_datetime(self.completion_date).time(),
			}
		)

		accounting_dimensions = {
			"cost_center": self.cost_center,
			"project": self.project,
			**{dimension: self.get(dimension) for dimension in get_accounting_dimensions()},
		}

		for stock_item in self.get("stock_items"):
			self.validate_serial_no(stock_item)

			stock_entry.append(
				"items",
				{
					"s_warehouse": stock_item.warehouse,
					"item_code": stock_item.item_code,
					"qty": stock_item.consumed_quantity,
					"basic_rate": stock_item.valuation_rate,
					"serial_and_batch_bundle": stock_item.serial_and_batch_bundle,
					**accounting_dimensions,
				},
			)

		stock_entry.flags.ignore_permissions = True
		stock_entry.insert()
		stock_entry.submit()

	def set_consumed_items_cost_from_stock_entry(self):
		"""Use the stock ledger's outgoing value, which the GL also uses, instead of the entered rate."""
		if not self.get("stock_items"):
			return

		stock_entry = frappe.db.get_value("Stock Entry", {"asset_repair": self.name, "docstatus": 1})
		stock_entry_items = frappe.get_all(
			"Stock Entry Detail",
			filters={"parent": stock_entry},
			fields=["valuation_rate", "amount"],
			order_by="idx",
		)
		for stock_item, stock_entry_item in zip(self.stock_items, stock_entry_items, strict=True):
			stock_item.valuation_rate = stock_entry_item.valuation_rate
			stock_item.total_value = stock_entry_item.amount
			stock_item.db_update()

		consumed_items_cost = self.get_total_value_of_stock_consumed()
		self.db_set(
			{
				"consumed_items_cost": consumed_items_cost,
				"total_repair_cost": flt(self.repair_cost) + consumed_items_cost,
			}
		)

	def validate_serial_no(self, stock_item):
		if not stock_item.serial_and_batch_bundle and frappe.get_cached_value(
			"Item", stock_item.item_code, "has_serial_no"
		):
			msg = f"Serial No Bundle is mandatory for Item {stock_item.item_code}"
			frappe.throw(_(msg), title=_("Missing Serial No Bundle"))

		if stock_item.serial_and_batch_bundle:
			values_to_update = {
				"type_of_transaction": "Outward",
				"voucher_type": "Stock Entry",
			}

			frappe.db.set_value(
				"Serial and Batch Bundle", stock_item.serial_and_batch_bundle, values_to_update
			)

	def make_gl_entries(self, cancel=False):
		if cancel:
			self.ignore_linked_doctypes = ("GL Entry", "Stock Ledger Entry")

		if flt(self.total_repair_cost) > 0:
			gl_entries = self.get_gl_entries()
			make_gl_entries(gl_entries, cancel)

	def get_gl_entries(self):
		gl_entries = []

		fixed_asset_account = get_asset_account("fixed_asset_account", asset=self.asset, company=self.company)
		self.get_gl_entries_for_repair_cost(gl_entries, fixed_asset_account)
		self.get_gl_entries_for_consumed_items(gl_entries, fixed_asset_account)

		return gl_entries

	def get_gl_entries_for_repair_cost(self, gl_entries, fixed_asset_account):
		if flt(self.repair_cost) <= 0:
			return

		debit_against_account = set()

		for pi in self.invoices:
			debit_against_account.add(pi.expense_account)
			gl_entries.append(
				self.get_gl_dict(
					{
						"account": pi.expense_account,
						"credit": pi.repair_cost,
						"credit_in_account_currency": pi.repair_cost,
						"against": fixed_asset_account,
						"voucher_type": self.doctype,
						"voucher_no": self.name,
						"cost_center": self.cost_center,
						"posting_date": self.completion_date,
						"company": self.company,
					},
					item=self,
				)
			)
		debit_against_account = ", ".join(debit_against_account)
		gl_entries.append(
			self.get_gl_dict(
				{
					"account": fixed_asset_account,
					"debit": self.repair_cost,
					"debit_in_account_currency": self.repair_cost,
					"against": debit_against_account,
					"voucher_type": self.doctype,
					"voucher_no": self.name,
					"cost_center": self.cost_center,
					"posting_date": self.completion_date,
					"against_voucher_type": "Asset",
					"against_voucher": self.asset,
					"company": self.company,
				},
				item=self,
			)
		)

	def get_gl_entries_for_consumed_items(self, gl_entries, fixed_asset_account):
		if not self.get("stock_items"):
			return

		# creating GL Entries for each row in Stock Items based on the Stock Entry created for it
		stock_entry_name = frappe.db.get_value("Stock Entry", {"asset_repair": self.name}, "name")
		stock_entry_items = frappe.get_all(
			"Stock Entry Detail", filters={"parent": stock_entry_name}, fields=["expense_account", "amount"]
		)

		default_expense_account = None
		if not erpnext.is_perpetual_inventory_enabled(self.company):
			default_expense_account = frappe.get_cached_value(
				"Company", self.company, "default_expense_account"
			)
			if not default_expense_account:
				frappe.throw(_("Please set default Expense Account in Company {0}").format(self.company))

		for item in stock_entry_items:
			if flt(item.amount) > 0:
				gl_entries.append(
					self.get_gl_dict(
						{
							"account": item.expense_account or default_expense_account,
							"credit": item.amount,
							"credit_in_account_currency": item.amount,
							"against": fixed_asset_account,
							"voucher_type": self.doctype,
							"voucher_no": self.name,
							"cost_center": self.cost_center,
							"posting_date": self.completion_date,
							"company": self.company,
						},
						item=self,
					)
				)

				gl_entries.append(
					self.get_gl_dict(
						{
							"account": fixed_asset_account,
							"debit": item.amount,
							"debit_in_account_currency": item.amount,
							"against": item.expense_account or default_expense_account,
							"voucher_type": self.doctype,
							"voucher_no": self.name,
							"cost_center": self.cost_center,
							"posting_date": self.completion_date,
							"against_voucher_type": "Stock Entry",
							"against_voucher": stock_entry_name,
							"company": self.company,
						},
						item=self,
					)
				)

	def set_increase_in_asset_life(self):
		if self.asset_doc.calculate_depreciation and cint(self.increase_in_asset_life) > 0:
			for row in self.asset_doc.finance_books:
				row.increase_in_asset_life = cint(row.increase_in_asset_life) + (
					cint(self.increase_in_asset_life) * (1 if self.docstatus == 1 else -1)
				)
				row.db_update()

	def get_depreciation_note(self):
		return _("This schedule was created when Asset {0} was repaired through Asset Repair {1}.").format(
			get_link_to_form(self.asset_doc.doctype, self.asset_doc.name),
			get_link_to_form(self.doctype, self.name),
		)

	def add_asset_activity(self, subject=None):
		if not subject:
			subject = _("Asset updated due to Asset Repair {0} {1}.").format(
				get_link_to_form(self.doctype, self.name),
				"submission" if self.docstatus == 1 else "cancellation",
			)

		add_asset_activity(self.asset, subject)


def update_asset_status_after_repair(asset: str) -> None:
	"""Set the asset status from its pending repairs, after a repair change commits.

	Takes no repair row locks. Each committed repair change enqueues this job, and the job
	started last sees every commit, so the status settles on the right value."""
	# set_status always writes the row, so on Postgres an older job's lock fails and it retries
	frappe.get_doc("Asset", asset, for_update=True).set_status()


def check_asset_repair_access(company=None):
	"""Both pickers below sit on the Asset Repair form, so that form is the boundary, not Purchase Invoice."""
	frappe.has_permission("Asset Repair", throw=True)

	if not isinstance(company, str) or not company:
		return

	from erpnext.stock.doctype.company_restriction.company_restriction import get_allowed_companies

	allowed_companies = get_allowed_companies(frappe.session.user, "Asset Repair")
	if allowed_companies and company not in allowed_companies:
		frappe.throw(_("Not permitted for {0}").format(company), frappe.PermissionError)


@frappe.whitelist()
def get_downtime(failure_date, completion_date):
	downtime = time_diff_in_hours(completion_date, failure_date)
	return round(downtime, 2)


@frappe.whitelist()
@frappe.validate_and_sanitize_search_inputs
def get_purchase_invoice(doctype, txt, searchfield, start, page_len, filters):
	"""
	Get Purchase Invoices that have expense accounts for non-stock items.
	Only returns invoices with at least one non-stock, non-fixed-asset item with an expense account.
	"""
	check_asset_repair_access(filters.get("company") if isinstance(filters, dict) else None)

	pi = DocType("Purchase Invoice")
	pi_item = DocType("Purchase Invoice Item")
	item = DocType("Item")

	query = (
		frappe.qb.from_(pi)
		.join(pi_item)
		.on(pi_item.parent == pi.name)
		.left_join(item)
		.on(item.name == pi_item.item_code)
		.select(pi.name)
		.distinct()
		.where(
			(pi.company == filters.get("company"))
			& (pi.docstatus == 1)
			& (pi_item.is_fixed_asset == 0)
			& (pi_item.expense_account.isnotnull())
			& (pi_item.expense_account != "")
			& ((pi_item.item_code.isnull()) | (item.is_stock_item == 0))
		)
	)

	if txt:
		query = query.where(pi.name.like(f"%{txt}%"))

	return query.run(as_list=1)


@frappe.whitelist()
@frappe.validate_and_sanitize_search_inputs
def get_expense_accounts(doctype, txt, searchfield, start, page_len, filters):
	"""
	Get expense accounts for non-stock (service) items from the purchase invoice.
	Used as a query function for link fields.
	"""
	purchase_invoice = filters.get("purchase_invoice")
	if not isinstance(purchase_invoice, str) or not purchase_invoice:
		return []

	company = frappe.db.get_value("Purchase Invoice", purchase_invoice, "company")
	if not company:
		return []

	check_asset_repair_access(company)

	expense_accounts = _get_expense_accounts_for_purchase_invoice(purchase_invoice)

	return [[account] for account in expense_accounts]


def _get_expense_accounts_for_purchase_invoice(purchase_invoice: str) -> list[str]:
	"""
	Get expense accounts for non-stock items from the purchase invoice.
	"""
	pi_items = frappe.db.get_all(
		"Purchase Invoice Item",
		filters={"parent": purchase_invoice},
		fields=["item_code", "expense_account", "is_fixed_asset"],
	)

	if not pi_items:
		return []

	# Get list of stock item codes from the invoice
	item_codes = {item.item_code for item in pi_items if item.item_code}
	stock_items = set()
	if item_codes:
		stock_items = set(
			frappe.db.get_all(
				"Item", filters={"name": ["in", list(item_codes)], "is_stock_item": 1}, pluck="name"
			)
		)

	expense_accounts = set()

	for item in pi_items:
		# Skip stock items - they use warehouse accounts
		if item.item_code and item.item_code in stock_items:
			continue

		# Skip fixed assets - they use asset accounts
		if item.is_fixed_asset:
			continue

		# Use expense account from Purchase Invoice Item
		if item.expense_account:
			expense_accounts.add(item.expense_account)

	return list(expense_accounts)


@frappe.whitelist()
def get_unallocated_repair_cost(
	purchase_invoice: str, expense_account: str, exclude_asset_repair: str | None = None
) -> float:
	"""
	Calculate the unused repair cost for a purchase invoice and expense account.
	"""
	if not purchase_invoice or not expense_account:
		return 0.0

	frappe.has_permission("Purchase Invoice", "read", purchase_invoice, throw=True)

	return _get_unallocated_repair_cost(purchase_invoice, expense_account, exclude_asset_repair)


def _get_unallocated_repair_cost(
	purchase_invoice: str, expense_account: str, exclude_asset_repair: str | None = None
) -> float:
	used_amount = get_allocated_repair_cost(purchase_invoice, expense_account, exclude_asset_repair)
	total_amount = get_total_expense_amount(purchase_invoice, expense_account)

	precision = frappe.get_precision("Asset Repair Purchase Invoice", "repair_cost")
	return flt(total_amount - used_amount, precision)


def validate_debit_note_against_repair_cost(debit_note) -> None:
	precision = frappe.get_precision("Asset Repair Purchase Invoice", "repair_cost")
	for account in {d.expense_account for d in debit_note.items if d.expense_account}:
		allocated_amount = get_allocated_repair_cost(
			debit_note.return_against, account, capitalized_only=True
		)
		if not allocated_amount:
			continue

		net_amount = get_total_expense_amount(
			debit_note.return_against, account, exclude_debit_note=debit_note.name
		)
		returnable_amount = net_amount - allocated_amount
		returned_amount = -get_net_expense_amount([debit_note.name], account)
		if flt(returned_amount - returnable_amount, precision) <= 0:
			continue

		previously_returned = get_net_expense_amount([debit_note.return_against], account) - net_amount
		frappe.throw(
			_(
				"Only {0} can be returned against Purchase Invoice {1} for Account {2}, as {3} has already been returned by Debit Notes and Asset Repairs have capitalized {4}"
			).format(
				frappe.bold(frappe.format_value(max(returnable_amount, 0), {"fieldtype": "Currency"})),
				get_link_to_form("Purchase Invoice", debit_note.return_against),
				frappe.bold(account),
				frappe.bold(frappe.format_value(previously_returned, {"fieldtype": "Currency"})),
				frappe.bold(frappe.format_value(allocated_amount, {"fieldtype": "Currency"})),
			)
		)


def get_allocated_repair_cost(
	purchase_invoice: str,
	expense_account: str,
	exclude_asset_repair: str | None = None,
	capitalized_only: bool = False,
) -> float:
	"""Get the total repair cost already allocated from submitted Asset Repairs."""
	asset_repair_pi = DocType("Asset Repair Purchase Invoice")

	query = (
		frappe.qb.from_(asset_repair_pi)
		.select(Sum(asset_repair_pi.repair_cost).as_("total"))
		.where(
			(asset_repair_pi.purchase_invoice == purchase_invoice)
			& (asset_repair_pi.expense_account == expense_account)
			& (asset_repair_pi.docstatus == 1)
		)
	)

	if exclude_asset_repair:
		query = query.where(asset_repair_pi.parent != exclude_asset_repair)

	if capitalized_only:
		asset_repair = DocType("Asset Repair")
		query = (
			query.join(asset_repair)
			.on(asset_repair.name == asset_repair_pi.parent)
			.where(asset_repair.capitalize_repair_cost == 1)
		)

	result = query.run(as_dict=True)

	return flt(result[0].total) if result else 0.0


def get_total_expense_amount(
	purchase_invoice: str, expense_account: str, exclude_debit_note: str | None = None
) -> float:
	"""Get the net expense posted to the account by a purchase invoice and its debit notes."""
	filters = {"return_against": purchase_invoice, "docstatus": 1}
	if exclude_debit_note:
		filters["name"] = ["!=", exclude_debit_note]

	debit_notes = frappe.get_all("Purchase Invoice", filters=filters, pluck="name")
	return get_net_expense_amount([purchase_invoice, *debit_notes], expense_account)


def get_net_expense_amount(purchase_invoices: list[str], expense_account: str) -> float:
	gl_entry = DocType("GL Entry")
	result = (
		frappe.qb.from_(gl_entry)
		.select((Sum(gl_entry.debit) - Sum(gl_entry.credit)).as_("total"))
		.where(
			(gl_entry.voucher_type == "Purchase Invoice")
			& (gl_entry.voucher_no.isin(purchase_invoices))
			& (gl_entry.account == expense_account)
			& (gl_entry.is_cancelled == 0)
		)
	).run(as_dict=True)

	return flt(result[0].total) if result else 0.0
