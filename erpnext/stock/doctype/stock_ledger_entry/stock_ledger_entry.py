# Copyright (c) 2015, Frappe Technologies Pvt. Ltd. and Contributors
# License: GNU General Public License v3. See license.txt


from datetime import date

import frappe
from frappe import _
from frappe.core.doctype.role.role import get_users
from frappe.model.document import Document
from frappe.model.naming import make_autoname
from frappe.query_builder.functions import IfNull, Max, Min, Sum
from frappe.utils import (
	add_days,
	cint,
	cstr,
	flt,
	formatdate,
	get_datetime,
	get_link_to_form,
	get_user_display_id,
	getdate,
)

from erpnext.accounts.utils import get_fiscal_year
from erpnext.controllers.item_variant import ItemTemplateCannotHaveStock
from erpnext.stock.doctype.inventory_dimension.inventory_dimension import get_inventory_dimensions
from erpnext.stock.doctype.serial_no.serial_no import get_serial_nos as get_parsed_serial_nos
from erpnext.stock.serial_batch_bundle import SerialBatchBundle, get_serial_nos
from erpnext.stock.serial_batch_bundle.availability.serial_nos import get_legacy_serial_no_condition
from erpnext.stock.serial_batch_identity import SerialBatchIdentity
from erpnext.stock.stock_ledger import get_datetime_limit_condition
from erpnext.stock.valuation_adjustment import get_later_than, validate_no_later_adjustment_entry


class StockFreezeError(frappe.ValidationError):
	pass


class BackDatedStockTransaction(frappe.ValidationError):
	pass


class InventoryDimensionNegativeStockError(frappe.ValidationError):
	pass


class SerialNoInventoryDimensionError(frappe.ValidationError):
	pass


exclude_from_linked_with = True


class StockLedgerEntry(Document):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		actual_qty: DF.Float
		auto_created_serial_and_batch_bundle: DF.Check
		batch_no: DF.Data | None
		company: DF.Link | None
		dependant_sle_voucher_detail_no: DF.Data | None
		fiscal_year: DF.Data | None
		has_batch_no: DF.Check
		has_serial_no: DF.Check
		incoming_rate: DF.Currency
		is_adjustment_entry: DF.Check
		is_cancelled: DF.Check
		item_code: DF.Link | None
		outgoing_rate: DF.Currency
		posting_date: DF.Date | None
		posting_datetime: DF.Datetime | None
		posting_time: DF.Time | None
		project: DF.Link | None
		qty_after_transaction: DF.Float
		recalculate_rate: DF.Check
		serial_and_batch_bundle: DF.Link | None
		serial_no: DF.LongText | None
		stock_queue: DF.LongText | None
		stock_uom: DF.Link | None
		stock_value: DF.Currency
		stock_value_difference: DF.Currency
		valuation_rate: DF.Currency
		voucher_detail_no: DF.Data | None
		voucher_no: DF.DynamicLink | None
		voucher_type: DF.Link | None
		warehouse: DF.Link | None
	# end: auto-generated types

	def autoname(self):
		"""Hash even when a v11 Property Setter sets a series: a series locks its counter row on every insert."""
		if self.meta.autoname != "hash":
			self.name = make_autoname("hash", self.doctype)

	def validate(self):
		self.flags.ignore_submit_comment = True
		from erpnext.stock.utils import validate_disabled_warehouse, validate_warehouse_company

		self.set_posting_datetime()
		self.validate_mandatory()
		self.validate_batch()
		validate_disabled_warehouse(self.warehouse)
		validate_warehouse_company(self.warehouse, self.company)
		self.scrub_posting_time()
		self.validate_and_set_fiscal_year()
		self.block_transactions_against_group_warehouse()
		self.validate_with_last_transaction_posting_time()
		validate_no_later_adjustment_entry(self)
		self.validate_inventory_dimension_negative_stock()
		self.validate_serial_no_inventory_dimension()

	def set_posting_datetime(self):
		from erpnext.stock.utils import get_combine_datetime

		self.posting_datetime = get_combine_datetime(self.posting_date, self.posting_time)

	def validate_inventory_dimension_negative_stock(self):
		if self.is_cancelled or self.actual_qty >= 0:
			return

		dimensions = self._get_inventory_dimensions()
		if not dimensions:
			return

		flt_precision = cint(frappe.db.get_default("float_precision")) or 2
		available_qty = self.get_available_qty_after_prev_transaction(dimensions)

		diff = flt(available_qty + flt(self.actual_qty), flt_precision)  # qty after current transaction
		if diff < 0:
			self.throw_validation_error(diff, dimensions)

		if not self.flags.defer_future_dimension_check:
			self.validate_future_inventory_dimension_balance(diff, dimensions, flt_precision)

	def validate_no_later_count_without_dimension(self):
		"""A later count without dimensions keeps its total, so no dimension may have stock before it."""
		# the count of a batch or serial number is checked with its bundle
		if self.is_repost_entry or any(
			frappe.get_cached_value("Item", self.item_code, ["has_serial_no", "has_batch_no"])
		):
			return

		dimensions = get_inventory_dimensions()
		values = {
			dimension.fieldname: {"value": self.get(dimension.fieldname), "name": dimension.dimension_name}
			for dimension in dimensions
			if dimension.apply_to_all_doctypes and self.get(dimension.fieldname)
		}
		if not values:
			return

		checks = [{fieldname: dimension} for fieldname, dimension in values.items()]
		if len(values) > 1:
			# opposite quantities can cancel out in the total of one dimension
			checks.append(values)

		for count in self.get_later_counts_without_dimension(dimensions):
			for check in checks:
				if self.get_dimension_qty_before(count, check):
					self.throw_later_count_error(count, check.values())

	def throw_later_count_error(self, count, dimensions):
		frappe.throw(
			_(
				"{0} counts the stock of Item {1} in {2} without the inventory dimension {3}, so an earlier entry cannot change the stock of {4}. Cancel the Stock Reconciliation first."
			).format(
				get_link_to_form("Stock Reconciliation", count.voucher_no),
				frappe.bold(self.item_code),
				frappe.bold(self.warehouse),
				frappe.bold(", ".join(dimension["name"] for dimension in dimensions)),
				frappe.bold(", ".join(cstr(dimension["value"]) for dimension in dimensions)),
			),
			title=_("Stock Reconciliation Exists for a Later Date"),
		)

	def get_later_counts_without_dimension(self, dimensions) -> list[dict]:
		sle = frappe.qb.DocType("Stock Ledger Entry")
		query = (
			frappe.qb.from_(sle)
			.select(sle.voucher_no, sle.posting_date, sle.posting_time, sle.creation)
			.where(
				(sle.item_code == self.item_code)
				& (sle.warehouse == self.warehouse)
				& (sle.voucher_type == "Stock Reconciliation")
				& (sle.is_cancelled == 0)
				& (sle.is_adjustment_entry == 0)
				& get_later_than(sle, self)
			)
			.orderby(sle.posting_datetime)
			.orderby(sle.creation)
		)
		# a count with a dimension adds to the balance instead of setting it
		for dimension in dimensions:
			query = query.where(IfNull(sle[dimension.fieldname], "") == "")

		return self.with_current_read(query).run(as_dict=True)

	def get_dimension_qty_before(self, count, dimensions) -> float:
		sle = frappe.qb.DocType("Stock Ledger Entry")
		query = (
			self.get_dimension_sle_query(sle, dimensions)
			.select(Sum(sle.actual_qty))
			.where(get_datetime_limit_condition(sle, count))
		)
		return flt(self.with_current_read(query).run()[0][0], self.precision("actual_qty"))

	@staticmethod
	def with_current_read(query):
		"""See what was committed since this transaction started, locking only the item and warehouse."""
		if frappe.db.db_type != "mariadb":
			return query

		return query.force_index("item_code_warehouse_posting_datetime_creation_index").for_update()

	def validate_future_dimension_balance_after_voucher(self):
		if self.actual_qty >= 0 or (self.is_cancelled and self.is_repost_entry):
			return

		dimensions = self._get_inventory_dimensions()
		if not dimensions:
			return

		flt_precision = cint(frappe.db.get_default("float_precision")) or 2
		balance = flt(self.get_available_qty_after_prev_transaction(dimensions), flt_precision)
		# the cancelled inward entry is out of the balance already, so the balance must cover what left
		if self.is_cancelled and balance < 0:
			self.throw_validation_error(balance, dimensions)

		self.validate_future_inventory_dimension_balance(balance, dimensions, flt_precision)

	@property
	def is_repost_entry(self) -> bool:
		"""A repost cancels the entries of a voucher and posts them again, so the balance comes back."""
		return bool(self.get("via_landed_cost_voucher") or frappe.flags.recreating_stock_ledger)

	def validate_future_inventory_dimension_balance(self, balance, dimensions, precision):
		for actual_qty in self.get_future_dimension_qty(dimensions):
			balance = flt(balance + flt(actual_qty), precision)
			if balance < 0:
				self.throw_validation_error(balance, dimensions)

	def get_available_qty_after_prev_transaction(self, dimensions):
		sle = frappe.qb.DocType("Stock Ledger Entry")
		available_qty = (
			self.get_dimension_sle_query(sle, dimensions)
			.select(Sum(sle.actual_qty))
			.where(sle.posting_datetime <= self.posting_datetime)
			.run()
		)

		return available_qty[0][0] or 0

	def get_future_dimension_qty(self, dimensions):
		sle = frappe.qb.DocType("Stock Ledger Entry")
		return (
			self.get_dimension_sle_query(sle, dimensions)
			.select(Sum(sle.actual_qty))
			.where(sle.posting_datetime > self.posting_datetime)
			.groupby(sle.posting_datetime, sle.voucher_type, sle.voucher_no)
			.orderby(sle.posting_datetime)
			.orderby(Min(sle.creation))
			.run(pluck=True)
		)

	def get_dimension_sle_query(self, sle, dimensions):
		query = frappe.qb.from_(sle).where(
			(sle.item_code == self.item_code)
			& (sle.warehouse == self.warehouse)
			& (sle.company == self.company)
			& (sle.is_cancelled == 0)
		)

		for dimension, values in dimensions.items():
			query = query.where(sle[dimension] == values.get("value"))

		return query

	def throw_validation_error(self, diff, dimensions):
		msg = _(
			"{0} units of {1} are required in {2} with the inventory dimension: {3} on {4} {5} for {6} to complete the transaction."
		).format(
			abs(diff),
			frappe.get_desk_link("Item", self.item_code),
			frappe.get_desk_link("Warehouse", self.warehouse),
			frappe.bold(
				", ".join([f"{dimension}: {values.get('value')}" for dimension, values in dimensions.items()])
			),
			self.posting_date,
			self.posting_time,
			frappe.get_desk_link(self.voucher_type, self.voucher_no),
		)

		frappe.throw(
			msg, title=_("Inventory Dimension Negative Stock"), exc=InventoryDimensionNegativeStockError
		)

	def _get_inventory_dimensions(self):
		inv_dimensions = get_inventory_dimensions()
		inv_dimension_dict = {}
		for dimension in inv_dimensions:
			if not dimension.get("validate_negative_stock") or not self.get(dimension.fieldname):
				continue

			dimension["value"] = self.get(dimension.fieldname)
			inv_dimension_dict.setdefault(dimension.fieldname, dimension)

		return inv_dimension_dict

	def validate_serial_no_inventory_dimension(self):
		if self.is_cancelled or self.actual_qty >= 0 or not self.has_serial_no:
			return

		dimensions = get_inventory_dimensions()
		if not dimensions:
			return

		serial_nos = get_serial_nos(self.serial_and_batch_bundle)
		if not serial_nos and self.serial_no:
			serial_nos = get_parsed_serial_nos(self.serial_no)

		if not serial_nos:
			return

		for serial_no, values in self.get_last_inward_dimensions(serial_nos, dimensions).items():
			mismatches = []
			for dimension in dimensions:
				fieldname = dimension.fieldname
				# a blank value and NULL both mean the dimension is not set
				expected_value = values.get(fieldname) or None
				actual_value = self.get(fieldname) or None
				if expected_value != actual_value:
					mismatches.append(
						_('{0}: expected "{1}", got "{2}"').format(
							dimension.dimension_name,
							expected_value or _("Not Set"),
							actual_value or _("Not Set"),
						)
					)

			if mismatches:
				frappe.throw(
					_("Serial No {0} is not available in the selected inventory dimensions: {1}").format(
						frappe.bold(SerialBatchIdentity("Serial No").get_label(serial_no)),
						frappe.bold(", ".join(mismatches)),
					),
					title=_("Incorrect Inventory Dimension"),
					exc=SerialNoInventoryDimensionError,
				)

	def get_last_inward_dimensions(self, serial_nos, dimensions):
		sle = frappe.qb.DocType("Stock Ledger Entry")
		serial_entry = frappe.qb.DocType("Serial and Batch Entry")
		dimension_fields = [sle[dimension.fieldname].as_(dimension.fieldname) for dimension in dimensions]
		legacy_serial_condition = (
			sle.serial_and_batch_bundle.isnull() | (sle.serial_and_batch_bundle == "")
		) & get_legacy_serial_no_condition(sle, serial_nos, r"[\n,][[:space:]]*({})[[:space:]]*[\n,]")

		rows = (
			frappe.qb.from_(sle)
			.left_join(serial_entry)
			.on(serial_entry.parent == sle.serial_and_batch_bundle)
			.select(
				serial_entry.serial_no.as_("bundle_serial_no"),
				sle.serial_no.as_("legacy_serial_nos"),
				*dimension_fields,
			)
			.where(
				(serial_entry.serial_no.isin(serial_nos) | legacy_serial_condition)
				& (sle.item_code == self.item_code)
				& (sle.actual_qty > 0)
				& (sle.is_cancelled == 0)
				& (sle.posting_datetime <= self.posting_datetime)
			)
			.orderby(sle.posting_datetime, order=frappe.qb.desc)
			.orderby(sle.creation, order=frappe.qb.desc)
		).run(as_dict=True)

		serial_nos = set(serial_nos)
		last_inward_dimensions = {}
		for row in rows:
			row_serial_nos = (
				[row.bundle_serial_no]
				if row.bundle_serial_no
				else get_parsed_serial_nos(row.legacy_serial_nos)
			)
			for serial_no in serial_nos.intersection(row_serial_nos):
				last_inward_dimensions.setdefault(serial_no, row)

		return last_inward_dimensions

	def on_submit(self):
		self.check_stock_frozen_date()

		# Added to handle few test cases where serial_and_batch_bundles are not required
		if frappe.in_test and frappe.flags.ignore_serial_batch_bundle_validation:
			return

		# a write-off moves no serial no or batch; the reset of an Adjustment Entry does
		if self.is_adjustment_entry and not self.serial_and_batch_bundle:
			return

		if not self.get("via_landed_cost_voucher"):
			SerialBatchBundle(
				sle=self,
				item_code=self.item_code,
				warehouse=self.warehouse,
				company=self.company,
			)

		self.validate_serial_batch_no_bundle()

	def validate_mandatory(self):
		mandatory = ["warehouse", "posting_date", "voucher_type", "voucher_no", "company"]
		for k in mandatory:
			if not self.get(k):
				frappe.throw(_("{0} is required").format(self.meta.get_translated_label(k)))

		if self.voucher_type != "Stock Reconciliation" and not self.actual_qty:
			frappe.throw(_("Actual Qty is mandatory"))

	def validate_serial_batch_no_bundle(self):
		if self.is_cancelled == 1:
			return

		item_detail = frappe.get_cached_value(
			"Item",
			self.item_code,
			["has_serial_no", "has_batch_no", "is_stock_item", "has_variants", "stock_uom"],
			as_dict=1,
		)

		values_to_be_change = {}
		if self.has_batch_no != item_detail.has_batch_no:
			values_to_be_change["has_batch_no"] = item_detail.has_batch_no

		if self.has_serial_no != item_detail.has_serial_no:
			values_to_be_change["has_serial_no"] = item_detail.has_serial_no

		if values_to_be_change:
			self.db_set(values_to_be_change)

		if not item_detail:
			frappe.throw(_("Item {0} not found").format(self.item_code))

		if item_detail.has_variants:
			frappe.throw(
				_("Stock cannot exist for Item {0} since it has variants").format(self.item_code),
				ItemTemplateCannotHaveStock,
			)

		if item_detail.is_stock_item != 1:
			frappe.throw(_("Item {0} must be a stock Item").format(self.item_code))

		if item_detail.has_serial_no or item_detail.has_batch_no:
			if not self.serial_and_batch_bundle:
				frappe.throw(_("Serial No / Batch No are mandatory for Item {0}").format(self.item_code))

		if self.serial_and_batch_bundle and not item_detail.has_serial_no and not item_detail.has_batch_no:
			frappe.throw(_("Serial No and Batch No are not allowed for Item {0}").format(self.item_code))

	def check_stock_frozen_date(self):
		check_stock_frozen_date(self.posting_date)

	def scrub_posting_time(self):
		if not self.posting_time or self.posting_time == "00:0":
			self.posting_time = "00:00"

	def validate_batch(self):
		if self.batch_no and self.voucher_type != "Stock Entry":
			if (self.voucher_type in ["Purchase Receipt", "Purchase Invoice"] and self.actual_qty < 0) or (
				self.voucher_type in ["Delivery Note", "Sales Invoice"] and self.actual_qty > 0
			):
				return

			expiry_date = frappe.db.get_value("Batch", self.batch_no, "expiry_date")
			if expiry_date:
				if getdate(self.posting_date) > getdate(expiry_date):
					frappe.throw(
						_("Batch {0} of Item {1} has expired.").format(
							SerialBatchIdentity("Batch").get_label(self.batch_no), self.item_code
						)
					)

	def validate_and_set_fiscal_year(self):
		if not self.fiscal_year:
			self.fiscal_year = get_fiscal_year(self.posting_date, company=self.company)[0]
		else:
			from erpnext.accounts.utils import validate_fiscal_year

			validate_fiscal_year(
				self.posting_date, self.fiscal_year, self.company, self.meta.get_label("posting_date"), self
			)

	def block_transactions_against_group_warehouse(self):
		from erpnext.stock.utils import is_group_warehouse

		is_group_warehouse(self.warehouse, self.item_code)

	def validate_with_last_transaction_posting_time(self):
		authorized_role = frappe.get_single_value(
			"Stock Settings", "role_allowed_to_create_edit_back_dated_transactions"
		)
		if authorized_role:
			authorized_users = get_users(authorized_role)
			if authorized_users and frappe.session.user not in authorized_users:
				sle = frappe.qb.DocType("Stock Ledger Entry")
				last_transaction_time = (
					frappe.qb.from_(sle)
					.select(Max(sle.posting_datetime))
					.where(
						(sle.docstatus == 1)
						& (sle.is_cancelled == 0)
						& (sle.item_code == self.item_code)
						& (sle.warehouse == self.warehouse)
					)
					.run()
				)[0][0]

				cur_doc_posting_datetime = "{} {}".format(
					self.posting_date,
					self.get("posting_time") or "00:00:00",
				)

				if last_transaction_time and get_datetime(cur_doc_posting_datetime) < get_datetime(
					last_transaction_time
				):
					msg = _("Last Stock Transaction for item {0} under warehouse {1} was on {2}.").format(
						frappe.bold(self.item_code),
						frappe.bold(self.warehouse),
						frappe.bold(last_transaction_time),
					)

					msg += "<br><br>" + _(
						"You are not authorized to make/edit Stock Transactions for Item {0} under warehouse {1} before this time."
					).format(frappe.bold(self.item_code), frappe.bold(self.warehouse))

					msg += "<br><br>" + _("Please contact any of the following users for this transaction.")
					msg += "<br>" + "<br>".join(get_user_display_id(user) for user in authorized_users)
					frappe.throw(msg, BackDatedStockTransaction, title=_("Backdated Stock Entry"))

	def on_cancel(self):
		msg = _("Individual Stock Ledger Entry cannot be cancelled.")
		msg += "<br>" + _("Please cancel related transaction.")
		frappe.throw(msg)


def on_doctype_update():
	frappe.db.add_index("Stock Ledger Entry", ["voucher_no", "voucher_type"])
	frappe.db.add_index("Stock Ledger Entry", ["item_code", "warehouse", "posting_datetime", "creation"])

	if frappe.db.db_type == "postgres":
		# Postgres-only partial index for date-range stock reports (Stock Ledger / Stock Balance)
		# that scan across all items: they filter `is_cancelled = 0` and sort by posting_datetime.
		# The existing item_code-leading composite can't serve an all-items date scan. `where` is a
		# no-op on MariaDB, so this is added only on postgres.
		frappe.db.add_index(
			"Stock Ledger Entry",
			["company", "posting_datetime", "creation"],
			index_name="sle_active_posting",
			where="is_cancelled = 0",
		)


def check_stock_frozen_date(posting_date):
	stock_settings = frappe.get_cached_doc("Stock Settings")

	if stock_settings.stock_frozen_upto:
		if (
			getdate(posting_date) <= getdate(stock_settings.stock_frozen_upto)
			and stock_settings.stock_auth_role not in frappe.get_roles()
		):
			throw_stock_freeze_error(
				_(
					"Stock transactions on or before {0} are frozen because {1} in {2} is set to this date. Change the date, or ask a user with the role set in {3} to post this transaction."
				),
				formatdate(stock_settings.stock_frozen_upto),
				"stock_frozen_upto",
			)

	stock_frozen_upto_days = cint(stock_settings.stock_frozen_upto_days)
	if stock_frozen_upto_days:
		older_than_x_days_ago = add_days(getdate(posting_date), stock_frozen_upto_days) <= date.today()
		if older_than_x_days_ago and stock_settings.stock_auth_role not in frappe.get_roles():
			throw_stock_freeze_error(
				_(
					"Stock transactions that are {0} or more days old are frozen because of {1} in {2}. Change the number of days, or ask a user with the role set in {3} to post this transaction."
				),
				stock_frozen_upto_days,
				"stock_frozen_upto_days",
			)


def throw_stock_freeze_error(message, value, fieldname):
	meta = frappe.get_meta("Stock Settings")
	frappe.throw(
		message.format(
			frappe.bold(value),
			frappe.bold(_(meta.get_label(fieldname))),
			get_link_to_form("Stock Settings", "Stock Settings"),
			frappe.bold(_(meta.get_label("stock_auth_role"))),
		),
		StockFreezeError,
		title=_("Stock Frozen"),
	)
