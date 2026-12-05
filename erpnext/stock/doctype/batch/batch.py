# Copyright (c) 2015, Frappe Technologies Pvt. Ltd. and Contributors
# License: GNU General Public License v3. See license.txt


import datetime
from collections import OrderedDict, defaultdict

import frappe
from frappe import _
from frappe.model.document import Document
from frappe.model.naming import make_autoname, revert_series_if_last
from frappe.utils import cint, cstr, flt, get_link_to_form, nowtime, today
from frappe.utils.data import DateTimeLikeObject, add_days

import erpnext
from erpnext.stock.serial_batch_bundle.availability.batches import (
	get_batch_qty_for_stock,
	update_available_batches,
)
from erpnext.stock.serial_batch_bundle.availability.reservations import get_reserved_batches_for_pos
from erpnext.stock.serial_batch_identity import SerialBatchIdentity
from erpnext.stock.utils import get_combine_datetime


class UnableToSelectBatchError(frappe.ValidationError):
	pass


def get_name_from_hash(item_code):
	"""
	Get a name for a Batch by generating a unique hash.
	:return: The hash that was generated.
	"""
	temp = None
	while not temp:
		temp = frappe.generate_hash()[:7].upper()
		if batch_id_exists(item_code, temp):
			temp = None

	return temp


def batch_id_exists(item_code, batch_id):
	return bool(SerialBatchIdentity("Batch").get_records(item_code, [batch_id], ["name"]))


def batch_uses_naming_series():
	"""
	Verify if the Batch is to be named using a naming series
	:return: bool
	"""
	use_naming_series = cint(frappe.get_single_value("Stock Settings", "use_naming_series"))
	return bool(use_naming_series)


def _get_batch_prefix():
	"""
	Get the naming series prefix set in Stock Settings.

	It does not do any sanity checks so make sure to use it after checking if the Batch
	is set to use naming series.
	:return: The naming series.
	"""
	naming_series_prefix = frappe.get_single_value("Stock Settings", "naming_series_prefix")
	if not naming_series_prefix:
		naming_series_prefix = "BATCH-"

	return naming_series_prefix


def _make_naming_series_key(prefix):
	"""
	Make naming series key for a Batch.

	Naming series key is in the format [prefix].[#####]
	:param prefix: Naming series prefix gotten from Stock Settings
	:return: The derived key. If no prefix is given, an empty string is returned
	"""
	if not str(prefix):
		return ""
	else:
		parts = (part if part.startswith("{") else part.upper() for part in prefix.split("."))
		return ".".join(parts) + ".#####"


def get_batch_naming_series():
	"""
	Get naming series key for a Batch.

	Naming series key is in the format [prefix].[#####]
	:return: The naming series or empty string if not available
	"""
	series = ""
	if batch_uses_naming_series():
		prefix = _get_batch_prefix()
		key = _make_naming_series_key(prefix)
		series = key

	return series


class Batch(Document):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		allow_negative_stock_for_batch: DF.Check
		batch_id: DF.Data
		batch_qty: DF.Float
		description: DF.SmallText | None
		disabled: DF.Check
		expiry_date: DF.Date | None
		image: DF.AttachImage | None
		item: DF.Link
		item_name: DF.Data | None
		manufacturing_date: DF.Date | None
		parent_batch: DF.Link | None
		produced_qty: DF.Float
		qty_to_produce: DF.Float
		reference_doctype: DF.Link | None
		reference_name: DF.DynamicLink | None
		stock_uom: DF.Link | None
		supplier: DF.Link | None
		use_batchwise_valuation: DF.Check
	# end: auto-generated types

	def show_unique_validation_message(self, error):
		SerialBatchIdentity("Batch").raise_duplicate(error, self.item, self.batch_id)
		super().show_unique_validation_message(error)

	def before_naming(self):
		"""Generate the physical batch number separately from the document ID."""

		self.batch_id = cstr(self.batch_id).strip()
		if self.batch_id:
			return

		create_new_batch, batch_number_series = frappe.db.get_value(
			"Item", self.item, ["create_new_batch", "batch_number_series"]
		)

		if not create_new_batch:
			frappe.throw(_("Batch ID is mandatory"), frappe.MandatoryError)

		while not self.batch_id:
			if batch_number_series:
				self.batch_id = make_autoname(batch_number_series, doc=self)
			elif batch_uses_naming_series():
				self.batch_id = self.get_name_from_naming_series()
			else:
				self.batch_id = get_name_from_hash(self.item)

			# User might have manually created a batch with next number
			if batch_id_exists(self.item, self.batch_id):
				self.batch_id = None

	def onload(self):
		self.image = frappe.db.get_value("Item", self.item, "image")

	def after_delete(self):
		revert_series_if_last(get_batch_naming_series(), self.batch_id, self)

	def validate(self):
		self.item_has_batch_enabled()
		self.set_batchwise_valuation()
		self.validate_from_to_dates("manufacturing_date", "expiry_date")

	def item_has_batch_enabled(self):
		if frappe.db.get_value("Item", self.item, "has_batch_no") == 0:
			frappe.throw(_("The selected item cannot have Batch"))

	@frappe.whitelist()
	def recalculate_batch_qty(self):
		self.check_permission("write")

		batches = get_batch_qty_for_stock(
			batch_no=self.name,
			item_code=self.item,
			for_stock_levels=True,
			consider_negative_batches=True,
			ignore_reserved_stock=True,
		)

		batch_qty = 0.0
		if batches:
			for row in batches:
				batch_qty += row.get("qty")

		if self.batch_qty != batch_qty:
			self.db_set("batch_qty", batch_qty)

		frappe.msgprint(_("Batch Qty updated to {0}").format(batch_qty), alert=True)

	def get_company(self):
		if self.flags.company:
			return self.flags.company

		if (
			self.reference_doctype
			and self.reference_name
			and frappe.get_meta(self.reference_doctype).has_field("company")
		):
			if company := frappe.db.get_value(self.reference_doctype, self.reference_name, "company"):
				return company

		return erpnext.get_default_company()

	def set_batchwise_valuation(self):
		from erpnext.stock.utils import get_valuation_method

		if self.is_new():
			if get_valuation_method(
				self.item, self.get_company()
			) == "Moving Average" and frappe.get_single_value(
				"Stock Settings", "do_not_use_batchwise_valuation"
			):
				self.use_batchwise_valuation = 0
				return

			self.use_batchwise_valuation = 1

	def before_save(self):
		self.set_manufacturing_date()
		self.set_expiry_date()

	def set_manufacturing_date(self):
		if self.manufacturing_date:
			return

		if (
			self.reference_doctype
			and self.reference_name
			and frappe.get_meta(self.reference_doctype).has_field("posting_date")
		):
			self.manufacturing_date = frappe.db.get_value(
				self.reference_doctype, self.reference_name, "posting_date"
			)

		self.manufacturing_date = self.manufacturing_date or today()

	def set_expiry_date(self):
		has_expiry_date, shelf_life_in_days = frappe.db.get_value(
			"Item", self.item, ["has_expiry_date", "shelf_life_in_days"]
		)

		if not self.expiry_date and has_expiry_date and shelf_life_in_days:
			self.expiry_date = add_days(self.manufacturing_date, shelf_life_in_days)

		if has_expiry_date and not self.expiry_date:
			frappe.throw(
				msg=_("Please set {0} for Batched Item {1}, which is used to set {2} on Submit.").format(
					frappe.bold(_("Shelf Life in Days")),
					get_link_to_form("Item", self.item),
					frappe.bold(_("Batch Expiry Date")),
				),
				title=_("Expiry Date Mandatory"),
			)

	def get_name_from_naming_series(self):
		"""
		Get a name generated for a Batch from the Batch's naming series.
		:return: The string that was generated.
		"""
		naming_series_prefix = _get_batch_prefix()
		key = _make_naming_series_key(naming_series_prefix)
		name = make_autoname(key, doc=self)

		return name


def on_doctype_update():
	SerialBatchIdentity("Batch").add_unique_constraint()


@frappe.whitelist()
def get_batch_qty(
	batch_no: str | None = None,
	warehouse: str | None = None,
	item_code: str | None = None,
	creation: DateTimeLikeObject | None = None,
	posting_datetime: DateTimeLikeObject | None = None,
	posting_date: DateTimeLikeObject | None = None,
	posting_time: datetime.timedelta | None = None,
	ignore_voucher_nos: list | None = None,
	for_stock_levels: bool = False,
	consider_negative_batches: bool = False,
	do_not_check_future_batches: bool = False,
	ignore_reserved_stock: bool = False,
):
	"""Returns batch actual qty if warehouse is passed,
	        or returns dict of qty by warehouse if warehouse is None

	The user must pass either batch_no or batch_no + warehouse or item_code + warehouse

	:param batch_no: Optional - give qty for this batch no
	:param warehouse: Optional - give qty for this warehouse
	:param item_code: Optional - give qty for this item
	:param for_stock_levels: True consider expired batches"""

	frappe.has_permission("Batch", "select", throw=True)

	if warehouse:
		erpnext.require_user_permission("Warehouse", warehouse)

	batches = get_batch_qty_for_stock(
		batch_no=batch_no,
		warehouse=warehouse,
		item_code=item_code,
		creation=creation,
		posting_datetime=posting_datetime,
		posting_date=posting_date,
		posting_time=posting_time,
		ignore_voucher_nos=ignore_voucher_nos,
		for_stock_levels=for_stock_levels,
		consider_negative_batches=consider_negative_batches,
		do_not_check_future_batches=do_not_check_future_batches,
		ignore_reserved_stock=ignore_reserved_stock,
	)

	if warehouse or not batches:
		return batches

	warehouses = set(
		frappe.get_list(
			"Warehouse",
			filters={"name": ("in", {row.warehouse for row in batches})},
			pluck="name",
			limit=0,
		)
	)
	return [row for row in batches if row.warehouse in warehouses]


@frappe.whitelist()
def get_batch_stock_levels(batch_no: str, item_code: str):
	"""Stock of the batch in each warehouse, less open POS sales, even if it is expired or disabled."""
	if not batch_no:
		frappe.throw(_("Batch No is required"))

	frappe.has_permission("Batch", "read", batch_no, throw=True)
	batches = get_batch_qty(
		batch_no=batch_no,
		item_code=item_code,
		for_stock_levels=True,
		consider_negative_batches=True,
		ignore_reserved_stock=True,
	)
	pos_sales = get_reserved_batches_for_pos(frappe._dict(batch_no=batch_no, item_code=item_code))
	update_available_batches(batches, pos_sales, add_missing=False)
	return batches


@frappe.whitelist()
def get_batches_by_oldest(item_code: str, warehouse: str):
	"""Returns the oldest batch and qty for the given item_code and warehouse"""
	frappe.has_permission("Batch", "select", throw=True)

	batches = get_batch_qty(item_code=item_code, warehouse=warehouse)
	if not batches:
		return []

	expiry_dates = dict(
		frappe.get_all(
			"Batch",
			filters={"name": ["in", {batch.batch_no for batch in batches}]},
			fields=["name", "expiry_date"],
			as_list=True,
		)
	)
	batches_dates = [[batch, expiry_dates.get(batch.batch_no)] for batch in batches]
	batches_dates.sort(key=lambda tup: (tup[1] is None, tup[1]))
	return batches_dates


@frappe.whitelist(methods=["POST"])
def split_batch(batch_no: str, item_code: str, warehouse: str, qty: float, new_batch_id: str | None = None):
	"""Split the batch into a new batch"""
	company = frappe.db.get_value("Warehouse", warehouse, "company")
	batch = make_split_batch(batch_no, item_code, new_batch_id, company)
	qty = flt(qty)

	from_bundle_id = make_batch_bundle(
		item_code=item_code,
		warehouse=warehouse,
		batches=frappe._dict({batch_no: qty}),
		company=company,
		type_of_transaction="Outward",
		qty=qty,
	)

	if frappe.get_cached_value("Item", item_code, "has_serial_no"):
		# move the picked serial nos into the new batch instead of creating new ones
		to_bundle_id = make_split_serial_bundle(item_code, warehouse, company, from_bundle_id, batch.name)
	else:
		to_bundle_id = make_batch_bundle(
			item_code=item_code,
			warehouse=warehouse,
			batches=frappe._dict({batch.name: qty}),
			company=company,
			type_of_transaction="Inward",
			qty=qty,
		)

	stock_entry = frappe.get_doc(
		doctype="Stock Entry",
		purpose="Repack",
		company=company,
		items=[
			dict(
				item_code=item_code,
				qty=qty,
				s_warehouse=warehouse,
				serial_and_batch_bundle=from_bundle_id,
			),
			dict(item_code=item_code, qty=qty, t_warehouse=warehouse, serial_and_batch_bundle=to_bundle_id),
		],
	)
	stock_entry.set_stock_entry_type()
	stock_entry.insert()
	stock_entry.submit()

	return batch.name


def make_split_batch(batch_no, item_code, new_batch_id=None, company=None):
	source_batch = frappe.db.get_value(
		"Batch",
		batch_no,
		["manufacturing_date", "expiry_date", "supplier", "use_batchwise_valuation"],
		as_dict=True,
	)

	batch = frappe.get_doc(
		doctype="Batch", item=item_code, batch_id=new_batch_id, parent_batch=batch_no, **source_batch
	)
	batch.flags.company = company
	return batch.insert()


def make_batch_bundle(
	item_code: str,
	warehouse: str,
	batches: dict[str, float],
	company: str,
	type_of_transaction: str,
	qty: float,
):
	from erpnext.stock.serial_batch_bundle import SerialBatchCreation

	return (
		SerialBatchCreation(
			{
				"item_code": item_code,
				"warehouse": warehouse,
				"posting_datetime": get_combine_datetime(today(), nowtime()),
				"voucher_type": "Stock Entry",
				"qty": qty,
				"type_of_transaction": type_of_transaction,
				"company": company,
				"batches": batches,
				"do_not_submit": True,
			}
		)
		.make_serial_and_batch_bundle()
		.name
	)


def make_split_serial_bundle(item_code, warehouse, company, from_bundle_id, batch_no):
	from erpnext.stock.serial_batch_bundle import get_serial_nos

	bundle = frappe.get_doc(
		{
			"doctype": "Serial and Batch Bundle",
			"item_code": item_code,
			"warehouse": warehouse,
			"company": company,
			"voucher_type": "Stock Entry",
			"type_of_transaction": "Inward",
			"posting_datetime": get_combine_datetime(today(), nowtime()),
			"entries": [
				{"serial_no": serial_no, "batch_no": batch_no, "qty": 1}
				for serial_no in get_serial_nos(from_bundle_id)
			],
		}
	)
	return bundle.save().name


def validate_serial_no_with_batch(serial_nos, item_code):
	identity = SerialBatchIdentity("Serial No")
	if frappe.get_cached_value("Serial No", serial_nos[0], "item_code") != item_code:
		frappe.throw(
			_("The serial no {0} does not belong to item {1}").format(
				get_link_to_form("Serial No", serial_nos[0], identity.get_label(serial_nos[0])),
				get_link_to_form("Item", item_code),
			)
		)

	serial_no_link = ",".join(get_link_to_form("Serial No", sn, identity.get_label(sn)) for sn in serial_nos)

	message = _("Serial Nos") if len(serial_nos) > 1 else _("Serial No")
	frappe.throw(_("There is no batch found against the {0}: {1}").format(message, serial_no_link))


def make_batch(kwargs):
	if frappe.db.get_value("Item", kwargs.item, "has_batch_no"):
		kwargs.doctype = "Batch"
		# auto-created like serial nos, so the voucher's user needs no Batch permissions
		return frappe.get_doc(kwargs).insert(ignore_permissions=True).name


@frappe.whitelist()
def get_pos_reserved_batch_qty(filters: dict | str):
	import json

	frappe.has_permission("Batch", "select", throw=True)

	filters = frappe.parse_json(filters)

	p = frappe.qb.DocType("POS Invoice").as_("p")
	item = frappe.qb.DocType("POS Invoice Item").as_("item")
	sum_qty = frappe.query_builder.functions.Sum(item.stock_qty).as_("qty")

	reserved_batch_qty = (
		frappe.qb.from_(p)
		.from_(item)
		.select(sum_qty)
		.where(
			(p.name == item.parent)
			& (p.consolidated_invoice.isnull())
			& (p.status != "Consolidated")
			& (p.docstatus == 1)
			& (item.docstatus == 1)
			& (item.item_code == filters.get("item_code"))
			& (item.warehouse == filters.get("warehouse"))
			& (item.batch_no == filters.get("batch_no"))
		)
		.run()
	)

	flt_reserved_batch_qty = flt(reserved_batch_qty[0][0])
	return flt_reserved_batch_qty


def get_available_batches(kwargs):
	from erpnext.stock.serial_batch_bundle.availability.batches import get_auto_batch_nos
	from erpnext.stock.utils import get_combine_datetime

	if kwargs.get("posting_date"):
		kwargs["posting_datetime"] = get_combine_datetime(
			kwargs.get("posting_date"), kwargs.get("posting_time")
		)

	batchwise_qty = OrderedDict()

	batches = get_auto_batch_nos(kwargs)
	for batch in batches:
		key = batch.get("batch_no")
		if kwargs.get("based_on_warehouse"):
			key = (batch.get("batch_no"), batch.get("warehouse"))

		if key not in batchwise_qty:
			batchwise_qty[key] = batch.get("qty")
		else:
			batchwise_qty[key] += batch.get("qty")

	return batchwise_qty


def get_batch_no(bundle_id):
	from erpnext.stock.serial_batch_bundle import get_batch_nos

	batches = defaultdict(float)

	for batch_id, d in get_batch_nos(bundle_id).items():
		batches[batch_id] += abs(d.get("qty"))

	return batches
