# Copyright (c) 2023, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt
import gzip
import json
from decimal import Decimal

import frappe
from frappe import _
from frappe.desk.form.load import get_attachments
from frappe.model.document import Document
from frappe.utils import (
	add_days,
	flt,
	get_date_str,
	get_link_to_form,
	getdate,
	now_datetime,
	nowdate,
	nowtime,
	parse_json,
)
from frappe.utils.background_jobs import enqueue
from frappe.utils.caching import request_cache

from erpnext.stock.doctype.inventory_dimension.inventory_dimension import get_inventory_dimensions

SCOPE_FIELDS = ("warehouse", "item_code", "item_group", "warehouse_type")
DECIMAL_ZERO = Decimal("0")
# Closing balance qty/value columns store 9 decimal places (DECIMAL(21, 9)).
STORED_SCALE = Decimal("0.000000001")


def to_decimal(value) -> Decimal:
	if isinstance(value, Decimal):
		return value
	if not value:
		return DECIMAL_ZERO
	return Decimal(str(value))


def apply_unscoped_filters(filters):
	meta = frappe.get_meta("Stock Closing Entry")
	for fieldname in SCOPE_FIELDS:
		if meta.has_field(fieldname):
			filters[fieldname] = ("is", "not set")

	return filters


def get_closing_entry_for_closed_period(company):
	closed_upto = frappe.db.get_value(
		"Period Closing Voucher", {"docstatus": 1, "company": company}, [{"MAX": "period_end_date"}]
	)
	if not closed_upto:
		return None

	return _get_completed_closing_entry(company, str(closed_upto))


def mark_closing_entries_outdated(company, posting_date):
	names = frappe.db.get_values(
		"Stock Closing Entry",
		{
			"company": company,
			"docstatus": 1,
			"status": "Completed",
			"to_date": (">=", posting_date),
		},
		"name",
		for_update=True,
		skip_locked=True,
		pluck=True,
	)
	for name in names:
		frappe.db.set_value("Stock Closing Entry", name, "status", "Outdated")


def has_closing_entry_to_coordinate(company, posting_date):
	return frappe.db.exists(
		"Stock Closing Entry",
		{
			"company": company,
			"docstatus": 1,
			"status": ("in", ["Queued", "In Progress", "Completed"]),
			"to_date": (">=", posting_date),
		},
	)


def lock_company_for_closing(company):
	frappe.db.get_value("Company", company, "name", for_update=True)


@request_cache
def _get_completed_closing_entry(company, closed_upto):
	filters = apply_unscoped_filters(
		{
			"company": company,
			"docstatus": 1,
			"status": "Completed",
			"to_date": ("<=", closed_upto),
		}
	)

	return frappe.db.get_value(
		"Stock Closing Entry",
		filters,
		["name", "to_date"],
		order_by="to_date desc",
		as_dict=True,
	)


class StockClosingEntry(Document):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		amended_from: DF.Link | None
		company: DF.Link
		from_date: DF.Date | None
		naming_series: DF.Literal["CBAL-.#####"]
		status: DF.Literal["Draft", "Queued", "In Progress", "Completed", "Outdated", "Failed", "Cancelled"]
		to_date: DF.Date
	# end: auto-generated types

	def on_discard(self):
		self.db_set("status", "Cancelled")

	def before_save(self):
		self.set_status()

	def set_status(self, save=False):
		self.status = "Queued"
		if self.docstatus == 2:
			self.status = "Cancelled"

		if self.docstatus == 0:
			self.status = "Draft"

		if save:
			self.db_set("status", self.status)

	def validate(self):
		self.validate_to_date()
		self.set_from_date()
		self.validate_duplicate()

	def validate_to_date(self):
		if self.to_date and getdate(self.to_date) > getdate(nowdate()):
			frappe.throw(_("To Date cannot be a future date"))

	def set_from_date(self):
		"""Closing balances are chained, so a closing always starts the day after the previous one
		ends, or from the first stock ledger entry when it is the company's first closing."""

		if not self.to_date:
			frappe.throw(_("To Date is mandatory"))

		previous = frappe.db.get_value(
			"Stock Closing Entry",
			{"company": self.company, "docstatus": 1, "name": ("!=", self.name)},
			["name", "to_date"],
			order_by="to_date desc",
			as_dict=True,
		)

		if previous:
			if getdate(previous.to_date) >= getdate(self.to_date):
				frappe.throw(
					_("To Date must be after {0}, the To Date of the last Stock Closing Entry {1}").format(
						frappe.bold(frappe.format(previous.to_date, "Date")),
						get_link_to_form("Stock Closing Entry", previous.name),
					)
				)

			self.from_date = add_days(previous.to_date, 1)
			return

		first_posting_date = frappe.db.get_value(
			"Stock Ledger Entry",
			{"company": self.company, "is_cancelled": 0, "docstatus": 1},
			[{"MIN": "posting_date"}],
		)

		self.from_date = first_posting_date or self.to_date
		if getdate(self.from_date) > getdate(self.to_date):
			self.from_date = self.to_date

	def validate_duplicate(self):
		table = frappe.qb.DocType("Stock Closing Entry")

		query = (
			frappe.qb.from_(table)
			.select(table.name)
			.where(
				(table.docstatus == 1)
				& (table.company == self.company)
				# two date ranges overlap when each starts on or before the other ends;
				# this also catches one range being fully contained within the other
				& (table.from_date <= self.to_date)
				& (table.to_date >= self.from_date)
			)
		)

		for fieldname in SCOPE_FIELDS:
			if self.get(fieldname):
				query = query.where(table[fieldname] == self.get(fieldname))

		query = query.run(as_dict=True)

		if query and query[0].name:
			name = get_link_to_form("Stock Closing Entry", query[0].name)
			frappe.throw(
				_("Stock Closing Entry {0} already exists for the selected date range").format(name),
				title=_("Duplicate Stock Closing Entry"),
			)

	def on_submit(self):
		self.set_status(save=True)
		self.enqueue_job()

	def before_cancel(self):
		self.validate_later_closing_entry()

	def on_cancel(self):
		self.validate_closed_period_lock()
		self.set_status(save=True)
		self.remove_stock_closing()

	def validate_later_closing_entry(self):
		# A later closing is built on top of this one's balance, so cancelling this one would leave
		# the later balance resting on figures that no longer exist.
		if later_entry := self.get_later_closing_entry():
			frappe.throw(
				_(
					"Cannot cancel Stock Closing Entry {0} because the later Stock Closing Entry {1} is built on it. Cancel {1} first."
				).format(self.name, get_link_to_form("Stock Closing Entry", later_entry)),
				title=_("Later Stock Closing Entry Exists"),
			)

	def validate_later_closing_entry_for_regenerate(self):
		if later_entry := self.get_later_closing_entry():
			frappe.throw(
				_(
					"Cannot regenerate Stock Closing Entry {0} because the later Stock Closing Entry {1} is built on it. Cancel {1} first."
				).format(self.name, get_link_to_form("Stock Closing Entry", later_entry)),
				title=_("Later Stock Closing Entry Exists"),
			)

	def get_later_closing_entry(self):
		return frappe.db.get_value(
			"Stock Closing Entry",
			{
				"company": self.company,
				"docstatus": 1,
				"to_date": (">", self.to_date),
				"name": ("!=", self.name),
			},
			"name",
			order_by="to_date desc",
		)

	def validate_closed_period_lock(self):
		pcv = frappe.db.get_value(
			"Period Closing Voucher",
			{"company": self.company, "docstatus": 1, "period_end_date": (">=", self.to_date)},
			"name",
		)

		if pcv:
			frappe.throw(
				_(
					"Stock Closing Entry {0} belongs to a closed accounting period. Cancel the Period Closing Voucher {1} first."
				).format(self.name, get_link_to_form("Period Closing Voucher", pcv)),
				title=_("Closed Period"),
			)

	def validate_submitted(self):
		if self.docstatus != 1:
			frappe.throw(
				_("Stock Closing Entry {0} must be submitted to generate the closing balance").format(
					self.name
				)
			)

	def validate_no_pending_reposts(self):
		from erpnext.stock.utils import PendingRepostingError

		if self.has_pending_reposts():
			frappe.throw(
				self.get_pending_reposts_message(),
				PendingRepostingError,
				title=_("Stock Reposting Ongoing"),
			)

	def has_pending_reposts(self):
		from erpnext.stock.utils import check_pending_reposting

		return check_pending_reposting(self.to_date, self.company, throw_error=False)

	def has_ledger_changes_since(self, started_at):
		sle = frappe.qb.DocType("Stock Ledger Entry")
		return bool(
			frappe.qb.from_(sle)
			.select(sle.name)
			.where(
				(sle.company == self.company)
				& (sle.posting_date <= self.to_date)
				& (sle.modified >= started_at)
			)
			.limit(1)
			.for_update()
			.run()
		)

	def has_pending_reposts_now(self):
		riv = frappe.qb.DocType("Repost Item Valuation")
		return bool(
			frappe.qb.from_(riv)
			.select(riv.name)
			.where(
				(riv.docstatus == 1)
				& (riv.status.isin(["Queued", "In Progress"]))
				& (riv.posting_date <= self.to_date)
				& (riv.company == self.company)
			)
			.limit(1)
			.for_update()
			.run()
		)

	def get_pending_reposts_message(self):
		return _(
			"Cannot generate the closing balance of Stock Closing Entry {0} while Repost Item Valuation entries dated on or before {1} are pending. Try again once they are completed."
		).format(self.name, frappe.bold(frappe.format(self.to_date, "Date")))

	def remove_stock_closing(self):
		table = frappe.qb.DocType("Stock Closing Balance")
		frappe.qb.from_(table).delete().where(table.stock_closing_entry == self.name).run()

	@frappe.whitelist(methods=["POST"])
	def enqueue_job(self):
		self.check_permission("write")
		self.validate_submitted()
		self.validate_no_pending_reposts()

		self.db_set("status", "In Progress")
		enqueue(
			prepare_closing_stock_balance,
			name=self.name,
			queue="long",
			timeout=1500,
			enqueue_after_commit=True,
		)
		frappe.msgprint(
			_(
				"Stock Closing Entry {0} has been queued for processing, the system will take some time to complete it."
			).format(self.name)
		)

	@frappe.whitelist(methods=["POST"])
	def regenerate_closing_balance(self):
		self.check_permission("write")
		self.validate_submitted()

		self.validate_closed_period_lock()
		self.validate_later_closing_entry_for_regenerate()
		self.remove_stock_closing()
		self.enqueue_job()

	def create_stock_closing_balance_entries(self):
		from erpnext.stock.utils import get_combine_datetime

		stk_cl_obj = StockClosing(self.company, self.from_date, self.to_date)

		entries = stk_cl_obj.get_stock_closing_entries()
		for key in entries:
			row = entries[key]

			if row.actual_qty == 0.0 and row.stock_value_difference == 0.0:
				continue

			if row.fifo_queue is not None:
				row.fifo_queue = json.dumps(row.fifo_queue)

			set_stock_value_and_valuation_rate(row)
			new_doc = frappe.new_doc("Stock Closing Balance")
			new_doc.update(row)
			new_doc.posting_date = self.to_date
			new_doc.posting_time = nowtime()
			new_doc.posting_datetime = get_combine_datetime(self.to_date, new_doc.posting_time)
			new_doc.stock_closing_entry = self.name
			new_doc.company = self.company
			new_doc.save(ignore_permissions=True)

	def get_prepared_data(self):
		if attachments := get_attachments(self.doctype, self.name):
			attachment = attachments[0]
			attached_file = frappe.get_doc("File", attachment.name)

			data = gzip.decompress(attached_file.get_content())
			data = json.loads(data.decode("utf-8"))

			return parse_json(data)

		return frappe._dict({})


def set_stock_value_and_valuation_rate(row):
	row.stock_value = flt(row.stock_value_difference)
	row.valuation_rate = flt(row.stock_value / row.actual_qty) if row.actual_qty else 0.0


def prepare_closing_stock_balance(name):
	if not is_submitted_closing_entry(name):
		return

	doc = frappe.get_doc("Stock Closing Entry", name)
	if doc.has_pending_reposts():
		doc.db_set("status", "Failed")
		doc.log_error(title=_("Stock Closing Entry Failed"), message=doc.get_pending_reposts_message())
		return

	doc.db_set("status", "In Progress")
	started_at = now_datetime()

	try:
		doc.create_stock_closing_balance_entries()
		if not is_submitted_closing_entry(name, for_update=True):
			doc.remove_stock_closing()
			doc.db_set("status", "Cancelled")
			return

		lock_company_for_closing(doc.company)
		is_outdated = doc.has_ledger_changes_since(started_at) or doc.has_pending_reposts_now()
		doc.db_set("status", "Outdated" if is_outdated else "Completed")
	except Exception:
		frappe.db.rollback()
		doc.db_set("status", "Failed")
		doc.log_error(title="Stock Closing Entry Failed")


def is_submitted_closing_entry(name, for_update=False):
	return frappe.db.get_value("Stock Closing Entry", name, "docstatus", for_update=for_update) == 1


class StockClosing:
	def __init__(self, company, from_date, to_date, **kwargs):
		self.company = company
		self.from_date = from_date
		self.to_date = to_date
		self.kwargs = kwargs
		self.inv_dimensions = get_inventory_dimensions()
		self.last_closing_balance = self.get_last_stock_closing_entry()

	def get_stock_closing_entries(self):
		sl_entries = self.get_sle_entries()

		closing_stock = frappe._dict()
		counted_sles = set()
		for row in sl_entries:
			dimensions_keys = self.get_keys(row)
			for dimension_key in dimensions_keys:
				for dimension_fields, dimension_values in dimension_key.items():
					key = dimension_values
					value_difference = self.get_value_difference(row, dimension_fields, key, counted_sles)

					if key in closing_stock:
						actual_qty = to_decimal(row.sabb_qty if row.sabb_qty is not None else row.actual_qty)
						closing_stock[key].actual_qty += actual_qty
						closing_stock[key].stock_value_difference += value_difference

						if (
							row.sabb_qty is None
							and not row.actual_qty
							and row.qty_after_transaction is not None
						):
							closing_stock[key].actual_qty = to_decimal(row.qty_after_transaction)

						fifo_queue = closing_stock[key].fifo_queue
						if fifo_queue is not None:
							self.update_fifo_queue(fifo_queue, actual_qty, row.posting_date)
							closing_stock[key].fifo_queue = fifo_queue
					else:
						entries = self.get_initialized_entry(row, dimension_fields, value_difference)
						closing_stock[key] = entries

		for entry in closing_stock.values():
			entry.actual_qty = float(entry.actual_qty.quantize(STORED_SCALE))
			entry.stock_value_difference = float(entry.stock_value_difference.quantize(STORED_SCALE))
			if entry.fifo_queue is not None:
				entry.fifo_queue = [
					[float(slot[0].quantize(STORED_SCALE)), slot[1]] for slot in entry.fifo_queue
				]

		return closing_stock

	def get_value_difference(self, row, dimension_fields, key, counted_sles):
		"""Value `row` contributes to `key`.

		The Serial and Batch Entry join fans a batched Stock Ledger Entry out into one row per batch,
		so batch and inventory dimension keys are built from those per-batch values. The item +
		warehouse total instead stays on the Stock Ledger Entry's own `stock_value_difference`, which
		is the basis an `is_adjustment_entry` write-off is computed against (see
		`get_stock_value_difference`). Summing per-batch values there would subtract that write-off
		from a batch total that already nets out and strand a phantom balance value in the closing.
		"""
		if dimension_fields != ("item_code", "warehouse"):
			if row.sabb_stock_value_difference is not None:
				return to_decimal(row.sabb_stock_value_difference)
			return to_decimal(row.stock_value_difference)

		# Only the first of an entry's fanned out rows carries the entry level value.
		if row.name:
			if (key, row.name) in counted_sles:
				return DECIMAL_ZERO

			counted_sles.add((key, row.name))

		return to_decimal(row.stock_value_difference)

	def update_fifo_queue(self, fifo_queue, actual_qty, posting_date):
		actual_qty = to_decimal(actual_qty)
		if actual_qty > DECIMAL_ZERO:
			fifo_queue.append([actual_qty, get_date_str(posting_date)])
			return

		qty_to_consume = abs(actual_qty)
		while qty_to_consume > DECIMAL_ZERO and fifo_queue:
			if fifo_queue[0][0] > qty_to_consume:
				fifo_queue[0][0] -= qty_to_consume
				break

			qty_to_consume -= fifo_queue[0][0]
			fifo_queue.pop(0)

	def get_initial_fifo_queue(self, row, actual_qty, has_serial_no):
		if has_serial_no:
			return None

		if row.from_closing_balance and row.fifo_queue:
			fifo_queue = [[to_decimal(slot[0]), slot[1]] for slot in json.loads(row.fifo_queue)]
			if (
				actual_qty
				and fifo_queue
				and not flt(sum((slot[0] for slot in fifo_queue), DECIMAL_ZERO) - actual_qty, 6)
			):
				return fifo_queue

		return [[actual_qty, get_date_str(row.posting_date)]] if actual_qty else []

	def get_initialized_entry(self, row, dimension_fields, value_difference):
		item_details = frappe.get_cached_value(
			"Item", row.item_code, ["item_group", "item_name", "stock_uom", "has_serial_no"], as_dict=1
		)

		inventory_dimension_key = None
		if dimension_fields not in [("item_code", "warehouse"), ("item_code", "warehouse", "batch_no")]:
			inventory_dimension_key = json.dumps(dimension_fields)

		# A carried forward Stock Closing Balance row has no qty_after_transaction, so an item that
		# closed at zero qty (what an is_adjustment_entry write-off leaves behind) would seed the
		# entry with None and break the next closing's `actual_qty +=`.
		actual_qty = to_decimal(
			row.sabb_qty if row.sabb_qty is not None else row.actual_qty or row.qty_after_transaction
		)

		entry = frappe._dict(
			{
				"item_code": row.item_code,
				"warehouse": row.warehouse,
				"actual_qty": actual_qty,
				"stock_value_difference": value_difference,
				"item_group": item_details.item_group,
				"item_name": item_details.item_name,
				"stock_uom": item_details.stock_uom,
				"inventory_dimension_key": inventory_dimension_key,
				"fifo_queue": self.get_initial_fifo_queue(row, actual_qty, item_details.has_serial_no),
			}
		)

		if row.sabb_batch_no:
			row.batch_no = row.sabb_batch_no

		# To update dimensions
		for field in dimension_fields:
			if row.get(field):
				entry[field] = row.get(field)

		return entry

	def get_sle_entries(self):
		sl_entries = []
		if self.last_closing_balance:
			self.from_date = add_days(self.last_closing_balance.to_date, 1)
			closing_balances = self.get_entries(
				"Stock Closing Balance",
				fields=[
					"name",
					"item_code",
					"warehouse",
					"posting_date",
					"posting_time",
					"posting_datetime",
					"batch_no",
					"inventory_dimension_key",
					"actual_qty",
					"valuation_rate",
					"stock_value",
					"stock_value_difference",
					"fifo_queue",
				],
				filters={
					"company": self.company,
					"stock_closing_entry": self.last_closing_balance.name,
				},
			)

			for row in closing_balances:
				row.from_closing_balance = True

			sl_entries += closing_balances

		if not self.last_closing_balance:
			self.from_date = "1900-01-01"

		sl_entries += self.get_entries(
			"Stock Ledger Entry",
			fields=[
				"name",
				"item_code",
				"warehouse",
				"posting_date",
				"posting_time",
				"posting_datetime",
				"batch_no",
				"actual_qty",
				"valuation_rate",
				"stock_value",
				"stock_value_difference",
				"qty_after_transaction",
				"stock_uom",
			],
			filters={
				"company": self.company,
				"posting_date": [self.from_date, self.to_date],
				# `is_cancelled` defines live stock (like get_stock_value_on); docstatus would drop legacy docstatus=0 SLEs.
				"is_cancelled": 0,
			},
		)

		return sl_entries

	def get_entries(self, doctype, fields, filters, **kwargs):
		"""Get Stock Ledger Entries for the given filters."""

		for dimension in self.inv_dimensions:
			if dimension.fieldname not in fields:
				fields.append(dimension.fieldname)

		table = frappe.qb.DocType(doctype)
		query = frappe.qb.from_(table).select(*fields).orderby(table.posting_datetime)

		if filters:
			for field, value in filters.items():
				if field == "posting_date":
					query = query.where(table[field].between(value[0], value[1]))
				elif isinstance(value, list) or isinstance(value, tuple):
					query = query.where(table[field].isin(value))
				else:
					query = query.where(table[field] == value)

		for key, value in kwargs.items():
			if value:
				if isinstance(value, list) or isinstance(value, tuple):
					query = query.where(table[key].isin(value))
				else:
					query = query.where(table[key] == value)

		if doctype == "Stock Ledger Entry":
			sabb_table = frappe.qb.DocType("Serial and Batch Entry")
			query = query.left_join(sabb_table).on(
				(sabb_table.parent == table.serial_and_batch_bundle) & (table.has_batch_no == 1)
			)
			query = query.select(sabb_table.batch_no.as_("sabb_batch_no"))
			query = query.select(sabb_table.qty.as_("sabb_qty"))
			query = query.select(sabb_table.stock_value_difference.as_("sabb_stock_value_difference"))

		return query.run(as_dict=True)

	def get_last_stock_closing_entry(self):
		entries = frappe.get_all(
			"Stock Closing Entry",
			fields=["name", "to_date"],
			filters={
				"company": self.company,
				"to_date": ["<", self.from_date],
				"docstatus": 1,
				"status": "Completed",
			},
			order_by="to_date desc, creation desc",
			limit=1,
		)

		return entries[0] if entries else frappe._dict()

	def get_keys(self, row):
		# A carried forward balance is already a total for exactly one key. Spreading a batch or
		# inventory dimension row onto the item and warehouse key as well would add it on top of
		# the item and warehouse row that already includes it.
		if row.from_closing_balance:
			if row.inventory_dimension_key:
				fields = tuple(json.loads(row.inventory_dimension_key))
			elif row.batch_no:
				fields = ("item_code", "warehouse", "batch_no")
			else:
				fields = ("item_code", "warehouse")

			return [{fields: tuple(row.get(field) for field in fields)}]

		keys = []

		keys.append({("item_code", "warehouse"): (row.item_code, row.warehouse)})

		if row.batch_no:
			keys.append(
				{("item_code", "warehouse", "batch_no"): (row.item_code, row.warehouse, row.batch_no)}
			)

		if row.sabb_batch_no:
			keys.append(
				{("item_code", "warehouse", "batch_no"): (row.item_code, row.warehouse, row.sabb_batch_no)}
			)

		dimension_fields = []
		dimension_values = []
		for dimension in self.inv_dimensions:
			if row.get(dimension.fieldname):
				keys.append(
					{
						("item_code", "warehouse", dimension.fieldname): (
							row.item_code,
							row.warehouse,
							row.get(dimension.fieldname),
						)
					}
				)

				dimension_fields.append(dimension.fieldname)
				dimension_values.append(row.get(dimension.fieldname))

		if dimension_fields and len(dimension_fields) > 1:
			keys.append(
				{
					("item_code", "warehouse", *dimension_fields): (
						row.item_code,
						row.warehouse,
						*dimension_values,
					)
				}
			)

		return keys

	def get_stock_closing_balance(self, kwargs, for_batch=False):
		if not self.last_closing_balance:
			return []

		stock_closing_entry = self.last_closing_balance.name
		if isinstance(kwargs, dict):
			kwargs = frappe._dict(kwargs)

		table = frappe.qb.DocType("Stock Closing Balance")
		query = frappe.qb.from_(table).select("*").where(table.stock_closing_entry == stock_closing_entry)

		for key, value in kwargs.items():
			if key == "inventory_dimension_key":
				if isinstance(value, tuple) and value[0] == "is" and value[1] == "not set":
					query = query.where(
						table.inventory_dimension_key.isnull() | (table.inventory_dimension_key == "")
					)
			elif isinstance(value, list) or isinstance(value, tuple):
				query = query.where(table[key].isin(value))
			else:
				query = query.where(table[key] == value)

		if for_batch:
			query = query.where(table.batch_no.isnotnull())
			query = query.where(
				table.inventory_dimension_key.isnull() | (table.inventory_dimension_key == "")
			)

		return query.run(as_dict=True)
