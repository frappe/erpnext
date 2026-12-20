# Copyright (c) 2017, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt

import frappe
from frappe import _
from frappe.query_builder.functions import Sum
from frappe.utils import (
	add_months,
	cint,
	flt,
	get_datetime,
	get_link_to_form,
	getdate,
	time_diff_in_hours,
)

import erpnext
from erpnext.accounts.doctype.accounting_dimension.accounting_dimension import (
	get_accounting_dimensions,
)
from erpnext.accounts.general_ledger import make_gl_entries
from erpnext.assets.doctype.asset.asset import get_asset_account
from erpnext.assets.doctype.asset_activity.asset_activity import add_asset_activity
from erpnext.assets.doctype.asset_depreciation_schedule.asset_depreciation_schedule import (
	get_depr_schedule,
	make_new_active_asset_depr_schedules_and_cancel_current_ones,
)
from erpnext.controllers.accounts_controller import AccountsController
from erpnext.stock.serial_batch_bundle import set_bundle_header_values


class AssetRepair(AccountsController):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		from erpnext.assets.doctype.asset_repair_consumed_item.asset_repair_consumed_item import (
			AssetRepairConsumedItem,
		)

		actions_performed: DF.LongText | None
		amended_from: DF.Link | None
		asset: DF.Link
		asset_name: DF.ReadOnly | None
		asset_value_updated: DF.Check
		capitalize_repair_cost: DF.Check
		company: DF.Link | None
		completion_date: DF.Datetime | None
		cost_center: DF.Link | None
		description: DF.LongText | None
		downtime: DF.Data | None
		failure_date: DF.Datetime
		increase_in_asset_life: DF.Int
		naming_series: DF.Literal["ACC-ASR-.YYYY.-"]
		project: DF.Link | None
		purchase_invoice: DF.Link | None
		repair_cost: DF.Currency
		repair_status: DF.Literal["Pending", "Completed", "Cancelled"]
		stock_consumption: DF.Check
		stock_items: DF.Table[AssetRepairConsumedItem]
		total_repair_cost: DF.Currency
	# end: auto-generated types

	def validate(self):
		self.asset_doc = frappe.get_doc("Asset", self.asset)
		self.validate_asset()
		self.validate_dates()
		if self.get("stock_items"):
			self.set_stock_items_cost()
		self.calculate_total_repair_cost()
		self.validate_purchase_invoice_status()
		self.set_downtime()

	def validate_purchase_invoice_status(self):
		if self.purchase_invoice:
			docstatus = frappe.db.get_value("Purchase Invoice", self.purchase_invoice, "docstatus")
			if docstatus == 0:
				frappe.throw(
					_("{0} is still in Draft. Please submit it before saving the Asset Repair.").format(
						get_link_to_form("Purchase Invoice", self.purchase_invoice)
					)
				)

	def on_update(self):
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
		if self.completion_date and (getdate(self.failure_date) > getdate(self.completion_date)):
			frappe.throw(
				_("Completion Date can not be before Failure Date. Please adjust the dates accordingly.")
			)

	def update_status(self):
		if self.repair_status == "Pending" and self.asset_doc.status != "Out of Order":
			frappe.db.set_value("Asset", self.asset, "status", "Out of Order")
			add_asset_activity(
				self.asset,
				_("Asset out of order due to Asset Repair {0}").format(
					get_link_to_form("Asset Repair", self.name)
				),
			)
		else:
			self.asset_doc.set_status()

	def set_stock_items_cost(self):
		for item in self.get("stock_items"):
			item.total_value = flt(item.valuation_rate) * flt(item.consumed_quantity)

	def calculate_total_repair_cost(self):
		self.total_repair_cost = flt(self.repair_cost)

		total_value_of_stock_consumed = self.get_total_value_of_stock_consumed()
		self.total_repair_cost += total_value_of_stock_consumed

	def before_submit(self):
		self.check_repair_status()

		self.asset_doc.flags.increase_in_asset_value_due_to_repair = False

		if self.get("stock_consumption") or self.get("capitalize_repair_cost"):
			self.asset_doc.flags.increase_in_asset_value_due_to_repair = True

			if self.get("stock_consumption"):
				self.check_for_stock_items_and_warehouse()
				self.decrease_stock_quantity()
				self.set_consumed_items_cost_from_stock_entry()

			self.increase_asset_value()

			total_repair_cost = self.get_total_value_of_stock_consumed()
			if self.capitalize_repair_cost:
				total_repair_cost += self.repair_cost
			self.asset_doc.total_asset_cost += total_repair_cost
			self.asset_doc.additional_asset_cost += total_repair_cost

			if self.get("capitalize_repair_cost"):
				self.make_gl_entries()
				if self.asset_doc.calculate_depreciation and self.increase_in_asset_life:
					self.modify_depreciation_schedule()

				notes = _(
					"This schedule was created when Asset {0} was repaired through Asset Repair {1}."
				).format(
					get_link_to_form(self.asset_doc.doctype, self.asset_doc.name),
					get_link_to_form(self.doctype, self.name),
				)
				self.asset_doc.flags.ignore_validate_update_after_submit = True
				self.asset_doc.flags.ignore_permissions = True
				make_new_active_asset_depr_schedules_and_cancel_current_ones(
					self.asset_doc, notes, ignore_booked_entry=True
				)
				self.asset_doc.save()

				add_asset_activity(
					self.asset,
					_("Asset updated after completion of Asset Repair {0}").format(
						get_link_to_form("Asset Repair", self.name)
					),
				)

	def cancel_sabb(self):
		for row in self.stock_items:
			if sabb := row.serial_and_batch_bundle:
				row.db_set("serial_and_batch_bundle", None)
				doc = frappe.get_doc("Serial and Batch Bundle", sabb)
				doc.cancel()

	def before_cancel(self):
		self.asset_doc = frappe.get_doc("Asset", self.asset)

		self.asset_doc.flags.increase_in_asset_value_due_to_repair = False

		if self.get("stock_consumption") or self.get("capitalize_repair_cost"):
			self.asset_doc.flags.increase_in_asset_value_due_to_repair = True

			self.decrease_asset_value()

			total_repair_cost = self.get_total_value_of_stock_consumed()
			if self.capitalize_repair_cost:
				total_repair_cost += self.repair_cost
			self.asset_doc.total_asset_cost -= total_repair_cost
			self.asset_doc.additional_asset_cost -= total_repair_cost

			if self.get("capitalize_repair_cost"):
				self.ignore_linked_doctypes = ("GL Entry", "Stock Ledger Entry")
				self.make_gl_entries(cancel=True)
				if self.asset_doc.calculate_depreciation and self.increase_in_asset_life:
					self.revert_depreciation_schedule_on_cancellation()

				notes = _(
					"This schedule was created when Asset {0}'s Asset Repair {1} was cancelled."
				).format(
					get_link_to_form(self.asset_doc.doctype, self.asset_doc.name),
					get_link_to_form(self.doctype, self.name),
				)
				self.asset_doc.flags.ignore_validate_update_after_submit = True
				self.asset_doc.flags.ignore_permissions = True
				make_new_active_asset_depr_schedules_and_cancel_current_ones(
					self.asset_doc, notes, ignore_booked_entry=True
				)
				self.asset_doc.save()

				add_asset_activity(
					self.asset,
					_("Asset updated after cancellation of Asset Repair {0}").format(
						get_link_to_form("Asset Repair", self.name)
					),
				)

	def on_cancel(self):
		self.cancel_stock_entry()
		self.cancel_sabb()

	def cancel_stock_entry(self):
		stock_entry = frappe.db.get_value("Stock Entry", {"asset_repair": self.name, "docstatus": 1})
		if stock_entry:
			stock_entry = frappe.get_doc("Stock Entry", stock_entry)
			stock_entry.flags.ignore_permissions = True
			stock_entry.cancel()

	def after_delete(self):
		frappe.get_doc("Asset", self.asset).set_status()

	def check_repair_status(self):
		if self.repair_status == "Pending":
			frappe.throw(_("Please update Repair Status."))

	def set_downtime(self):
		# keep downtime in sync with the entered dates, regardless of edit order
		if self.repair_status == "Completed" and self.failure_date and self.completion_date:
			self.downtime = f"{get_downtime(self.failure_date, self.completion_date)} Hrs"
		else:
			self.downtime = None

	def check_for_stock_items_and_warehouse(self):
		if not self.get("stock_items"):
			frappe.throw(_("Please enter Stock Items consumed during the Repair."), title=_("Missing Items"))

	def increase_asset_value(self):
		total_value_of_stock_consumed = self.get_total_value_of_stock_consumed()

		if self.asset_doc.calculate_depreciation:
			for row in self.asset_doc.finance_books:
				row.value_after_depreciation += total_value_of_stock_consumed

				if self.capitalize_repair_cost:
					row.value_after_depreciation += self.repair_cost
		elif self.capitalize_repair_cost:
			self.update_value_after_depreciation(total_value_of_stock_consumed + flt(self.repair_cost))

	def decrease_asset_value(self):
		total_value_of_stock_consumed = self.get_total_value_of_stock_consumed()

		if self.asset_doc.calculate_depreciation:
			for row in self.asset_doc.finance_books:
				row.value_after_depreciation -= total_value_of_stock_consumed

				if self.capitalize_repair_cost:
					row.value_after_depreciation -= self.repair_cost
		elif self.capitalize_repair_cost:
			self.update_value_after_depreciation(-(total_value_of_stock_consumed + flt(self.repair_cost)))

	def update_value_after_depreciation(self, total_repair_cost: float):
		# repairs submitted before asset_value_updated existed never raised the value, so don't lower it
		if self.docstatus == 2 and not self.asset_value_updated:
			return

		self.asset_doc.value_after_depreciation += flt(total_repair_cost)
		if self.docstatus == 1:
			self.asset_value_updated = 1

	def get_total_value_of_stock_consumed(self):
		total_value_of_stock_consumed = 0
		if self.get("stock_consumption"):
			for item in self.get("stock_items"):
				total_value_of_stock_consumed += item.total_value

		return total_value_of_stock_consumed

	def decrease_stock_quantity(self):
		stock_entry = frappe.get_doc(
			{
				"doctype": "Stock Entry",
				"stock_entry_type": "Material Issue",
				"company": self.company,
				"set_posting_time": 1,
				"posting_date": get_datetime(self.completion_date).date(),
				"posting_time": get_datetime(self.completion_date).time(),
			}
		)
		stock_entry.asset_repair = self.name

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

		self.calculate_total_repair_cost()

	def validate_serial_no(self, stock_item):
		if not stock_item.serial_and_batch_bundle and frappe.get_cached_value(
			"Item", stock_item.item_code, "has_serial_no"
		):
			msg = f"Serial No Bundle is mandatory for Item {stock_item.item_code}"
			frappe.throw(msg, title=_("Missing Serial No Bundle"))

		if stock_item.serial_and_batch_bundle:
			values_to_update = {
				"type_of_transaction": "Outward",
				"voucher_type": "Stock Entry",
			}

			set_bundle_header_values(stock_item.serial_and_batch_bundle, values_to_update)

	def make_gl_entries(self, cancel=False):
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

		expense_accounts = _get_expense_accounts_for_purchase_invoice(self.purchase_invoice)

		if not expense_accounts:
			frappe.throw(
				_("No expense accounts found for Purchase Invoice {0}").format(self.purchase_invoice)
			)

		pi_expense_account = expense_accounts[0]

		gl_entries.append(
			self.get_gl_dict(
				{
					"account": fixed_asset_account,
					"debit": self.repair_cost,
					"debit_in_account_currency": self.repair_cost,
					"against": pi_expense_account,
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

		gl_entries.append(
			self.get_gl_dict(
				{
					"account": pi_expense_account,
					"credit": self.repair_cost,
					"credit_in_account_currency": self.repair_cost,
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

	def get_gl_entries_for_consumed_items(self, gl_entries, fixed_asset_account):
		if not (self.get("stock_consumption") and self.get("stock_items")):
			return

		# creating GL Entries for each row in Stock Items based on the Stock Entry created for it
		stock_entry = frappe.get_doc("Stock Entry", {"asset_repair": self.name})

		default_expense_account = None
		if not erpnext.is_perpetual_inventory_enabled(self.company):
			default_expense_account = frappe.get_cached_value(
				"Company", self.company, "default_expense_account"
			)
			if not default_expense_account:
				frappe.throw(_("Please set default Expense Account in Company {0}").format(self.company))

		for item in stock_entry.items:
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
							"against_voucher": stock_entry.name,
							"company": self.company,
						},
						item=self,
					)
				)

	def modify_depreciation_schedule(self):
		for row in self.asset_doc.finance_books:
			row.total_number_of_depreciations += self.increase_in_asset_life / row.frequency_of_depreciation

			self.asset_doc.flags.increase_in_asset_life = False
			extra_months = self.increase_in_asset_life % row.frequency_of_depreciation
			if extra_months != 0:
				self.calculate_last_schedule_date(self.asset_doc, row, extra_months)

	def set_last_schedule_date_for_extra_months(self):
		asset = self.asset_doc
		for row in asset.finance_books:
			asset.flags.increase_in_asset_life = False
			extra_months = self.increase_in_asset_life % row.frequency_of_depreciation
			if not extra_months:
				continue

			asset.flags.increase_in_asset_life = True
			depr_schedule = get_depr_schedule(asset.name, "Active", row.finance_book)
			last_schedule_date = depr_schedule[-1].schedule_date
			asset.to_date = add_months(last_schedule_date, extra_months)

			# the stored total already holds the period added when the repair crossed into it
			last_period_end = add_months(
				row.depreciation_start_date,
				(cint(row.total_number_of_depreciations) - cint(asset.opening_number_of_booked_depreciations))
				* cint(row.frequency_of_depreciation),
			)
			if getdate(asset.to_date) > getdate(last_period_end):
				# one step from the last schedule date, so a month end such as 29 February is kept
				asset.to_date = add_months(
					last_schedule_date, extra_months - cint(row.frequency_of_depreciation)
				)

		return asset.flags.increase_in_asset_life

	# to help modify depreciation schedule when increase_in_asset_life is not a multiple of frequency_of_depreciation
	def calculate_last_schedule_date(self, asset, row, extra_months):
		asset.flags.increase_in_asset_life = True
		number_of_pending_depreciations = cint(row.total_number_of_depreciations) - cint(
			asset.opening_number_of_booked_depreciations
		)

		depr_schedule = get_depr_schedule(asset.name, "Active", row.finance_book)

		# the Schedule Date in the final row of the old Depreciation Schedule
		last_schedule_date = depr_schedule[len(depr_schedule) - 1].schedule_date

		# the Schedule Date in the final row of the new Depreciation Schedule
		asset.to_date = add_months(last_schedule_date, extra_months)

		# the latest possible date at which the depreciation can occur, without increasing the Total Number of Depreciations
		# if depreciations happen yearly and the Depreciation Posting Date is 01-01-2020, this could be 01-01-2021, 01-01-2022...
		schedule_date = add_months(
			row.depreciation_start_date,
			number_of_pending_depreciations * cint(row.frequency_of_depreciation),
		)

		if asset.to_date > schedule_date:
			row.total_number_of_depreciations += 1

	def revert_depreciation_schedule_on_cancellation(self):
		for row in self.asset_doc.finance_books:
			row.total_number_of_depreciations -= self.increase_in_asset_life / row.frequency_of_depreciation

			self.asset_doc.flags.increase_in_asset_life = False
			extra_months = self.increase_in_asset_life % row.frequency_of_depreciation
			if extra_months != 0:
				self.calculate_last_schedule_date_before_modification(self.asset_doc, row, extra_months)

	def calculate_last_schedule_date_before_modification(self, asset, row, extra_months):
		asset.flags.increase_in_asset_life = True
		number_of_pending_depreciations = cint(row.total_number_of_depreciations) - cint(
			asset.opening_number_of_booked_depreciations
		)

		depr_schedule = get_depr_schedule(asset.name, "Active", row.finance_book)

		# the Schedule Date in the final row of the modified Depreciation Schedule
		last_schedule_date = depr_schedule[len(depr_schedule) - 1].schedule_date

		# the Schedule Date in the final row of the original Depreciation Schedule
		asset.to_date = add_months(last_schedule_date, -extra_months)

		# the latest possible date at which the depreciation can occur, without decreasing the Total Number of Depreciations
		# if depreciations happen yearly and the Depreciation Posting Date is 01-01-2020, this could be 01-01-2021, 01-01-2022...
		schedule_date = add_months(
			row.depreciation_start_date,
			(number_of_pending_depreciations - 1) * cint(row.frequency_of_depreciation),
		)

		if asset.to_date < schedule_date:
			row.total_number_of_depreciations -= 1


@frappe.whitelist()
def get_downtime(failure_date, completion_date):
	downtime = time_diff_in_hours(completion_date, failure_date)
	return round(downtime, 2)


@frappe.whitelist()
def get_repair_cost_for_purchase_invoice(purchase_invoice: str) -> float:
	"""
	Get the total repair cost from GL entries for a purchase invoice.
	Only considers expense accounts for non-stock, non-fixed-asset items.
	"""
	if not purchase_invoice:
		return 0.0

	frappe.has_permission("Purchase Invoice", "read", purchase_invoice, throw=True)

	expense_accounts = _get_expense_accounts_for_purchase_invoice(purchase_invoice)

	if not expense_accounts:
		return 0.0

	return _get_total_expense_amount(purchase_invoice, expense_accounts)


def _get_expense_accounts_for_purchase_invoice(purchase_invoice: str) -> list[str]:
	"""
	Get expense accounts for non-stock items from the purchase invoice.
	"""
	pi_items = frappe.get_all(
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


def _get_total_expense_amount(purchase_invoice: str, expense_accounts: list[str]) -> float:
	"""Get the total expense amount from GL entries for a purchase invoice and accounts."""
	if not expense_accounts:
		return 0.0

	gl_entry = frappe.qb.DocType("GL Entry")

	result = (
		frappe.qb.from_(gl_entry)
		.select((Sum(gl_entry.debit) - Sum(gl_entry.credit)).as_("total"))
		.where(
			(gl_entry.voucher_type == "Purchase Invoice")
			& (gl_entry.voucher_no == purchase_invoice)
			& (gl_entry.account.isin(expense_accounts))
			& (gl_entry.is_cancelled == 0)
		)
	).run(as_dict=True)

	return flt(result[0].total) if result else 0.0
