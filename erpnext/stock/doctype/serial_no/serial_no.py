# Copyright (c) 2015, Frappe Technologies Pvt. Ltd. and Contributors
# License: GNU General Public License v3. See license.txt


import json

import frappe
from frappe import ValidationError, _
from frappe.model.naming import make_autoname
from frappe.query_builder.functions import Coalesce
from frappe.utils import cint, cstr, escape_html, getdate, nowdate, safe_json_loads

from erpnext import require_permission
from erpnext.controllers.stock_controller import StockController
from erpnext.stock.serial_batch_identity import SerialBatchIdentity


class SerialNoCannotCreateDirectError(ValidationError):
	pass


class SerialNoCannotCannotChangeError(ValidationError):
	pass


class SerialNoWarehouseError(ValidationError):
	pass


STOCK_MANAGED_FIELDS = (
	"item_code",
	"warehouse",
	"batch_no",
	"status",
	"company",
	"customer",
	"purchase_rate",
)


class SerialNo(StockController):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		amc_expiry_date: DF.Date | None
		asset: DF.Link | None
		asset_status: DF.Literal["", "Issue", "Receipt", "Transfer"]
		batch_no: DF.Link | None
		brand: DF.Link | None
		company: DF.Link
		customer: DF.Link | None
		description: DF.Text | None
		employee: DF.Link | None
		item_code: DF.Link
		item_group: DF.Link | None
		item_name: DF.Data | None
		location: DF.Link | None
		maintenance_status: DF.Literal["", "Under Warranty", "Out of Warranty", "Under AMC", "Out of AMC"]
		posting_date: DF.Date | None
		purchase_rate: DF.Float
		reference_doctype: DF.Link | None
		reference_name: DF.DynamicLink | None
		serial_no: DF.Data
		status: DF.Literal["", "Active", "Inactive", "Consumed", "Delivered", "Expired"]
		warehouse: DF.Link | None
		warranty_expiry_date: DF.Date | None
		warranty_period: DF.Int
		work_order: DF.Link | None
	# end: auto-generated types

	def __init__(self, *args, **kwargs):
		super().__init__(*args, **kwargs)
		self.via_stock_ledger = False

	def show_unique_validation_message(self, error):
		SerialBatchIdentity("Serial No").raise_duplicate(error, self.item_code, self.serial_no)
		super().show_unique_validation_message(error)

	def before_naming(self):
		self.serial_no = cstr(self.serial_no).strip()

	def validate(self):
		if self.get("__islocal") and self.warehouse and not self.via_stock_ledger:
			frappe.throw(
				_(
					"New Serial No cannot have Warehouse. Warehouse must be set by Stock Entry or Purchase Receipt"
				),
				SerialNoCannotCreateDirectError,
			)

		self.set_maintenance_status()
		self.validate_warehouse()

	def validate_warehouse(self):
		if self.get("__islocal") or self.via_stock_ledger:
			return

		for fieldname in STOCK_MANAGED_FIELDS:
			if self.has_value_changed(fieldname):
				frappe.throw(
					_("{0} cannot be changed for Serial No.").format(_(self.meta.get_label(fieldname))),
					SerialNoCannotCannotChangeError,
				)

	def set_maintenance_status(self):
		self.maintenance_status = get_maintenance_status(self.warranty_expiry_date, self.amc_expiry_date)

	def on_trash(self):
		for serial_nos in frappe.get_all(
			"Stock Ledger Entry",
			filters={"serial_no": ["like", f"%{self.name}%"], "item_code": self.item_code, "is_cancelled": 0},
			pluck="serial_no",
		):
			if self.name.upper() in (serial_no.upper() for serial_no in get_serial_nos(serial_nos)):
				frappe.throw(
					_("Cannot delete Serial No {0}, as it is used in stock transactions").format(
						escape_html(self.serial_no)
					)
				)


def get_available_serial_nos(serial_no_series, qty, item_code, doc=None) -> list[str]:
	serial_nos = []
	for _i in range(cint(qty)):
		serial_nos.append(get_new_serial_number(serial_no_series, item_code, doc))

	return serial_nos


def get_new_serial_number(series, item_code, doc=None):
	sr_no = make_autoname(series, "Serial No", doc)
	identity = SerialBatchIdentity("Serial No")
	while identity.get_records(item_code, [sr_no], ["name"]):
		sr_no = make_autoname(series, "Serial No", doc)
	return sr_no


def get_items_html(serial_nos, item_code):
	body = ", ".join(serial_nos)
	return f"""<details><summary>
		<b>{item_code}:</b> {len(serial_nos)} Serial Numbers <span class="caret"></span>
	</summary>
	<div class="small">{body}</div></details>
	"""


def get_serial_nos(serial_no):
	if isinstance(serial_no, list):
		return serial_no

	return [s.strip() for s in cstr(serial_no).strip().replace(",", "\n").split("\n") if s.strip()]


def get_serial_nos_from_sle_list(bundles):
	table = frappe.qb.DocType("Serial and Batch Entry")
	query = frappe.qb.from_(table).select(table.parent, table.serial_no).where(table.parent.isin(bundles))
	data = query.run(as_dict=True)

	result = {}
	for d in data:
		result.setdefault(d.parent, []).append(d.serial_no)
	return result


def clean_serial_no_string(serial_no: str) -> str:
	if not serial_no:
		return ""

	serial_no_list = get_serial_nos(serial_no)
	return "\n".join(serial_no_list)


def update_maintenance_status():
	serial_nos = frappe.get_all(
		"Serial No",
		filters={"maintenance_status": ["not in", ["Out of Warranty", "Out of AMC"]]},
		or_filters=[["amc_expiry_date", "<", nowdate()], ["warranty_expiry_date", "<", nowdate()]],
		fields=["name", "warranty_expiry_date", "amc_expiry_date"],
	)

	names_by_status = {}
	for serial_no in serial_nos:
		status = get_maintenance_status(serial_no.warranty_expiry_date, serial_no.amc_expiry_date)
		names_by_status.setdefault(status, []).append(serial_no.name)

	for status, names in names_by_status.items():
		frappe.db.set_value("Serial No", {"name": ("in", names)}, "maintenance_status", status)


def get_maintenance_status(warranty_expiry_date, amc_expiry_date):
	today = getdate(nowdate())
	status = None

	if warranty_expiry_date and getdate(warranty_expiry_date) < today:
		status = "Out of Warranty"

	if amc_expiry_date and getdate(amc_expiry_date) < today:
		status = "Out of AMC"

	if amc_expiry_date and getdate(amc_expiry_date) >= today:
		status = "Under AMC"

	if warranty_expiry_date and getdate(warranty_expiry_date) >= today:
		status = "Under Warranty"

	return status


@frappe.whitelist()
def auto_fetch_serial_number(
	qty: int,
	item_code: str,
	warehouse: str,
	posting_date: str | None = None,
	batch_nos: str | list[str] | None = None,
	for_doctype: str | None = None,
	exclude_sr_nos: str | None = None,
	as_numbers: bool = False,
) -> list[str]:
	frappe.has_permission("Item", "select", doc=item_code, throw=True)
	require_permission("Warehouse", warehouse, "select")
	filters = frappe._dict({"item_code": item_code, "warehouse": warehouse})

	if exclude_sr_nos is None:
		exclude_sr_nos = []
	else:
		exclude_sr_nos = safe_json_loads(exclude_sr_nos)
		exclude_sr_nos = get_serial_nos(clean_serial_no_string("\n".join(exclude_sr_nos)))

	if batch_nos:
		batch_nos_list = safe_json_loads(batch_nos)
		if isinstance(batch_nos_list, list):
			filters.batch_no = batch_nos_list
		else:
			filters.batch_no = [batch_nos]

	if posting_date:
		filters.expiry_date = posting_date

	serial_numbers = []
	if for_doctype == "POS Invoice":
		from erpnext.stock.serial_batch_bundle.availability.reservations import (
			get_reserved_serial_nos_for_pos,
		)

		exclude_sr_nos.extend(get_reserved_serial_nos_for_pos(filters))

	serial_numbers = fetch_serial_numbers(filters, qty, do_not_include=exclude_sr_nos)

	serial_ids = [d.name for d in serial_numbers]
	numbers = SerialBatchIdentity("Serial No").get_number_map(serial_ids, item_code=item_code)
	serial_ids = sorted((name for name in serial_ids if name in numbers), key=numbers.get)
	return [numbers[name] if as_numbers else name for name in serial_ids]


@frappe.whitelist()
def get_pos_reserved_serial_nos(filters: str | dict):
	from erpnext.stock.serial_batch_bundle.availability.reservations import get_reserved_serial_nos_for_pos

	filters = frappe._dict(frappe.parse_json(filters))
	frappe.has_permission("POS Invoice", "read", throw=True)
	frappe.has_permission("Item", "select", doc=filters.item_code, throw=True)
	require_permission("Warehouse", filters.warehouse, "select")
	serial_ids = get_reserved_serial_nos_for_pos(frappe._dict(item_code=filters.item_code))
	if not serial_ids:
		return []

	return frappe.get_all(
		"Serial No",
		filters={"name": ("in", serial_ids), "item_code": filters.item_code, "warehouse": filters.warehouse},
		pluck="serial_no",
	)


def fetch_serial_numbers(filters, qty, do_not_include=None):
	if do_not_include is None:
		do_not_include = []

	batch_nos = filters.get("batch_no")
	expiry_date = filters.get("expiry_date")
	serial_no = frappe.qb.DocType("Serial No")

	query = (
		frappe.qb.from_(serial_no)
		.select(serial_no.name)
		.where((serial_no.item_code == filters["item_code"]) & (serial_no.warehouse == filters["warehouse"]))
		.orderby(serial_no.creation)
		.limit(qty or 1)
	)

	if do_not_include:
		query = query.where(serial_no.name.notin(do_not_include))

	if batch_nos:
		query = query.where(serial_no.batch_no.isin(batch_nos))

	if expiry_date:
		batch = frappe.qb.DocType("Batch")
		query = (
			query.left_join(batch)
			.on(serial_no.batch_no == batch.name)
			.where(Coalesce(batch.expiry_date, "4000-12-31") >= expiry_date)
		)

	serial_numbers = query.run(as_dict=True)
	return serial_numbers


def get_serial_nos_for_outward(kwargs):
	from erpnext.stock.serial_batch_bundle.availability.serial_nos import get_available_serial_nos

	serial_nos = get_available_serial_nos(kwargs)

	if not serial_nos:
		return []

	return [d.serial_no for d in serial_nos]


def on_doctype_update():
	frappe.db.add_index("Serial No", ["item_code", "warehouse", "creation"])
	SerialBatchIdentity("Serial No").add_unique_constraint()
