# Copyright (c) 2015, Frappe Technologies Pvt. Ltd. and Contributors
# License: GNU General Public License v3. See license.txt


import json

import frappe
from frappe import _
from frappe.model.meta import get_field_precision
from frappe.query_builder import Tuple
from frappe.query_builder.functions import IfNull, Sum
from frappe.utils import cint, cstr, flt, get_link_to_form, get_time, getdate, nowdate, nowtime

import erpnext
from erpnext import require_user_permission
from erpnext.stock.doctype.inventory_dimension.inventory_dimension import get_inventory_dimensions
from erpnext.stock.doctype.serial_and_batch_bundle.serial_and_batch_bundle import get_available_serial_nos
from erpnext.stock.doctype.warehouse.warehouse import get_child_warehouses
from erpnext.stock.serial_batch_bundle import BatchNoValuation, SerialNoValuation
from erpnext.stock.valuation import FIFOValuation, LIFOValuation

BarcodeScanResult = dict[str, str | None]
BIN_LOCK_WAIT_TIMEOUT = 600


class InvalidWarehouseCompany(frappe.ValidationError):
	pass


class PendingRepostingError(frappe.ValidationError):
	pass


def get_stock_value_from_bin(warehouse=None, item_code=None):
	values = {}
	conditions = ""
	if warehouse:
		conditions += """ and `tabBin`.warehouse in (
						select w2.name from `tabWarehouse` w1
						join `tabWarehouse` w2 on
						w1.name = %(warehouse)s
						and w2.lft between w1.lft and w1.rgt
						) """

		values["warehouse"] = warehouse

	if item_code:
		conditions += " and `tabBin`.item_code = %(item_code)s"

		values["item_code"] = item_code

	query = (
		"""select sum(stock_value) from `tabBin`, `tabItem` where 1 = 1
		and `tabItem`.name = `tabBin`.item_code and ifnull(`tabItem`.disabled, 0) = 0 %s"""
		% conditions
	)

	stock_value = frappe.db.sql(query, values)

	return stock_value


def get_stock_value_on(
	warehouses: list | str | None = None,
	posting_date: str | None = None,
	item_code: str | None = None,
	company: str | None = None,
) -> float:
	if not posting_date:
		posting_date = nowdate()

	sle = frappe.qb.DocType("Stock Ledger Entry")
	query = (
		frappe.qb.from_(sle)
		.select(IfNull(Sum(sle.stock_value_difference), 0))
		.where((sle.posting_date <= posting_date) & (sle.is_cancelled == 0))
	)

	if warehouses:
		if isinstance(warehouses, str):
			warehouses = [warehouses]

		warehouses = set(warehouses)
		for wh in list(warehouses):
			if frappe.db.get_value("Warehouse", wh, "is_group"):
				warehouses.update(get_child_warehouses(wh))

		query = query.where(sle.warehouse.isin(warehouses))

	if item_code:
		query = query.where(sle.item_code == item_code)

	if company:
		query = query.where(sle.company == company)

	return query.run(as_list=True)[0][0]


def check_company(company: str | None) -> None:
	"""Keep a company-restricted caller inside their own companies; a no-op for everyone else."""
	if not company:
		return

	from erpnext.stock.doctype.company_restriction.company_restriction import get_allowed_companies

	allowed_companies = get_allowed_companies(frappe.session.user, "Item")
	if allowed_companies and company not in allowed_companies:
		frappe.throw(_("Not permitted for {0}").format(company), frappe.PermissionError)


@frappe.whitelist()
def get_stock_balance(
	item_code,
	warehouse,
	posting_date=None,
	posting_time=None,
	with_valuation_rate=False,
	with_serial_no=False,
	inventory_dimensions_dict=None,
):
	frappe.has_permission("Item", "read", throw=True)
	require_user_permission("Item", item_code)
	require_user_permission("Warehouse", warehouse)

	return _get_stock_balance(
		item_code,
		warehouse,
		posting_date,
		posting_time,
		with_valuation_rate,
		with_serial_no,
		inventory_dimensions_dict,
	)


def _get_stock_balance(
	item_code,
	warehouse,
	posting_date=None,
	posting_time=None,
	with_valuation_rate=False,
	with_serial_no=False,
	inventory_dimensions_dict=None,
):
	"""Returns stock balance quantity at given warehouse on given posting date or current date.

	If `with_valuation_rate` is True, will return tuple (qty, rate)"""

	from erpnext.stock.stock_ledger import get_previous_sle

	frappe.has_permission("Item", "read", throw=True)

	if posting_date is None:
		posting_date = nowdate()
	if posting_time is None:
		posting_time = nowtime()

	args = {
		"item_code": item_code,
		"warehouse": warehouse,
		"posting_date": posting_date,
		"posting_time": posting_time,
	}

	extra_cond = ""

	if inventory_dimensions_dict:
		inventory_dimensions_fieldname = [d.get("fieldname") for d in get_inventory_dimensions()]

		for field, value in inventory_dimensions_dict.items():
			if field not in inventory_dimensions_fieldname:
				frappe.throw(
					_("{0} is not a valid {1} fieldname.").format(
						frappe.bold(field), frappe.bold("Inventory Dimension")
					)
				)
			args[field] = value
			extra_cond += f" and {field} = %({field})s"

	last_entry = get_previous_sle(args, extra_cond=extra_cond)

	if with_valuation_rate:
		if with_serial_no:
			serial_no_details = get_available_serial_nos(
				frappe._dict(
					{
						"item_code": item_code,
						"warehouse": warehouse,
						"posting_datetime": get_combine_datetime(posting_date, posting_time),
						"ignore_warehouse": 1,
						"ignore_reserved_stock": True,
					}
				)
			)

			serial_nos = ""
			if serial_no_details:
				serial_nos = "\n".join(d.serial_no for d in serial_no_details)

			return (
				(last_entry.qty_after_transaction, last_entry.valuation_rate, serial_nos)
				if last_entry
				else (0.0, 0.0, None)
			)
		else:
			return (last_entry.qty_after_transaction, last_entry.valuation_rate) if last_entry else (0.0, 0.0)
	else:
		return last_entry.qty_after_transaction if last_entry else 0.0


def get_serial_nos_data(serial_nos):
	from erpnext.stock.doctype.serial_no.serial_no import get_serial_nos

	return get_serial_nos(serial_nos)


@frappe.whitelist()
def get_latest_stock_qty(item_code: str, warehouse: str | None = None):
	# Same guard as get_stock_balance above, which returns the same Bin quantity. Loser-free for the
	# only caller: Work Order write is held by Manufacturing User, who holds Item read.
	frappe.has_permission("Item", "read", throw=True)
	if warehouse:
		erpnext.require_user_permission("Warehouse", warehouse)

	values, condition = [item_code], ""
	if warehouse:
		lft, rgt, is_group = frappe.db.get_value("Warehouse", warehouse, ["lft", "rgt", "is_group"])

		if is_group:
			values.extend([lft, rgt])
			condition += "and exists (\
				select name from `tabWarehouse` wh where wh.name = tabBin.warehouse\
				and wh.lft >= %s and wh.rgt <= %s)"

		else:
			values.append(warehouse)
			condition += " AND warehouse = %s"

	actual_qty = frappe.db.sql(
		f"""select sum(actual_qty) from tabBin
		where item_code=%s {condition}""",
		values,
	)[0][0]

	return actual_qty


def get_latest_stock_qty_for_items(items_by_warehouse: dict[str, set[str]]) -> dict[tuple[str, str], float]:
	if not items_by_warehouse:
		return {}

	frappe.has_permission("Item", "read", throw=True)
	bin_dt = frappe.qb.DocType("Bin")
	quantities = {}
	for warehouse, item_codes in items_by_warehouse.items():
		query = (
			frappe.qb.from_(bin_dt)
			.select(bin_dt.item_code, Sum(bin_dt.actual_qty))
			.where(bin_dt.item_code.isin(item_codes))
			.where(get_bin_warehouse_condition(warehouse))
			.groupby(bin_dt.item_code)
		)

		for item_code, qty in query.run():
			quantities[item_code, warehouse] = qty

	return quantities


def get_bin_warehouse_condition(warehouse):
	bin_dt = frappe.qb.DocType("Bin")
	lft, rgt, is_group = frappe.db.get_value("Warehouse", warehouse, ["lft", "rgt", "is_group"])
	if not is_group:
		return bin_dt.warehouse == warehouse

	wh = frappe.qb.DocType("Warehouse")
	return bin_dt.warehouse.isin(frappe.qb.from_(wh).select(wh.name).where((wh.lft >= lft) & (wh.rgt <= rgt)))


def get_latest_stock_balance():
	bin_map = {}
	for d in frappe.db.sql(
		"""SELECT item_code, warehouse, stock_value as stock_value
		FROM tabBin""",
		as_dict=1,
	):
		bin_map.setdefault(d.warehouse, {}).setdefault(d.item_code, flt(d.stock_value))

	return bin_map


def get_bin_qty_map(rows) -> dict[tuple[str, str], frappe._dict]:
	item_codes = set()
	warehouses = set()
	for row in rows:
		if row.item_code and row.warehouse:
			item_codes.add(row.item_code)
			warehouses.add(row.warehouse)

	if not item_codes:
		return {}

	bins = frappe.get_all(
		"Bin",
		filters={"item_code": ["in", item_codes], "warehouse": ["in", warehouses]},
		fields=["item_code", "warehouse", "actual_qty", "projected_qty", "reserved_stock"],
	)

	return {(bin.item_code, bin.warehouse): bin for bin in bins}


def get_bin(item_code, warehouse):
	bin = frappe.db.get_value("Bin", {"item_code": item_code, "warehouse": warehouse})
	if not bin:
		bin_obj = _create_bin(item_code, warehouse)
	else:
		bin_obj = frappe.get_doc("Bin", bin)
	bin_obj.flags.ignore_permissions = True
	return bin_obj


def get_or_make_bin(item_code: str, warehouse: str) -> str:
	bin_record = frappe.db.get_value("Bin", {"item_code": item_code, "warehouse": warehouse})

	if not bin_record:
		bin_obj = _create_bin(item_code, warehouse)
		bin_record = bin_obj.name
	return bin_record


def lock_bins(item_warehouses):
	if not item_warehouses:
		return

	bin = frappe.qb.DocType("Bin")
	bin_names = (
		frappe.qb.from_(bin)
		.select(bin.name)
		.where(Tuple(bin.item_code, bin.warehouse).isin(sorted(item_warehouses)))
		.run(pluck=True)
	)
	if not bin_names:
		return

	query, params = (
		frappe.qb.from_(bin).select(bin.name).where(bin.name.isin(bin_names)).orderby(bin.name).for_update()
	).walk()
	frappe.db.sql(get_bin_lock_wait_clause() + query, params)


def get_bin_lock_wait_clause():
	if frappe.db.db_type != "mariadb":
		return ""

	timeout = cint(frappe.conf.bin_lock_wait_timeout) or BIN_LOCK_WAIT_TIMEOUT
	return f"SET STATEMENT innodb_lock_wait_timeout={timeout} FOR "


def _create_bin(item_code, warehouse):
	"""Create a bin and take care of concurrent inserts."""

	bin_creation_savepoint = "create_bin"
	try:
		frappe.db.savepoint(bin_creation_savepoint)
		bin_obj = frappe.get_doc(doctype="Bin", item_code=item_code, warehouse=warehouse)
		bin_obj.flags.ignore_permissions = 1
		bin_obj.insert()
	except frappe.UniqueValidationError:
		frappe.db.rollback(save_point=bin_creation_savepoint)  # preserve transaction in postgres
		bin_obj = frappe.get_last_doc("Bin", {"item_code": item_code, "warehouse": warehouse})

	return bin_obj


@frappe.whitelist()
def get_incoming_rate(args: dict | str, raise_error_if_no_rate: bool = True, fallbacks: bool = True):
	"""Whitelisted entry point: authorise the caller, then compute the rate."""
	args = frappe.parse_json(args)

	# `select`, not `read`: reached from every sales and buying form, and Accounts Manager holds no
	# Item read. doc= so the named item is checked, not merely the doctype.
	item_code = args.get("item_code") if isinstance(args, dict | frappe._dict) else None
	warehouse = args.get("warehouse") if isinstance(args, dict | frappe._dict) else None

	if item_code:
		frappe.has_permission("Item", ptype="select", doc=item_code, throw=True)
	else:
		frappe.has_permission("Item", ptype="select", throw=True)

	# scoped by User Permissions alone: Accounts Manager reaches this holding no Warehouse row at all.
	# Only unscoped rules apply -- an `applicable_for` rule governs that doctype's documents, and a
	# rate is not one. Not args["voucher_type"]: it is caller-supplied, so it cannot select the scope.
	if warehouse:
		from frappe.permissions import get_user_permissions

		if warehouse_permissions := get_user_permissions(frappe.session.user).get("Warehouse"):
			allowed_warehouses = {
				perm.get("doc")
				for perm in warehouse_permissions
				if perm.get("doc") and not perm.get("applicable_for")
			}
			if allowed_warehouses and warehouse not in allowed_warehouses:
				frappe.throw(_("Not permitted for {0}").format(warehouse), frappe.PermissionError)

	# the caller-supplied company selects the standard rate of a Standard Cost item
	if isinstance(args, dict | frappe._dict):
		check_company(args.get("company"))

	if warehouse:
		check_company(frappe.get_cached_value("Warehouse", warehouse, "company"))

	return _get_incoming_rate(args, raise_error_if_no_rate, fallbacks)


def _get_incoming_rate(args: dict | str, raise_error_if_no_rate: bool = True, fallbacks: bool = True):
	"""Get Incoming Rate based on valuation method"""
	from erpnext.stock.stock_ledger import get_previous_sle, get_valuation_rate

	if isinstance(args, str):
		args = json.loads(args)

	if not args.get("posting_datetime") and args.get("posting_date"):
		args["posting_datetime"] = get_combine_datetime(args.get("posting_date"), args.get("posting_time"))

	posting_datetime = args.get("posting_datetime")

	in_rate = None

	item_details = frappe.get_cached_value(
		"Item",
		args.get("item_code"),
		["has_serial_no", "has_batch_no", "use_serial_no_wise_valuation"],
		as_dict=1,
	)

	skip_serial_batch_valuation = bool(
		item_details and item_details.has_serial_no and not item_details.use_serial_no_wise_valuation
	)

	if isinstance(args, dict):
		args = frappe._dict(args)

	valuation_method = get_valuation_method(args.get("item_code"), args.get("company"))
	skip_batch_valuation = valuation_method == "Standard Cost" or (
		frappe.get_single_value("Stock Settings", "do_not_use_batchwise_valuation")
		and not has_batchwise_valued_batch(args.get("batch_no"), args.get("serial_and_batch_bundle"))
	)

	if valuation_method == "Standard Cost":
		from erpnext.stock.doctype.item_standard_cost.item_standard_cost import get_item_standard_rate

		in_rate = get_item_standard_rate(args.get("item_code"), args.get("company"), args.get("posting_date"))
	elif (
		item_details
		and item_details.has_serial_no
		and args.get("serial_and_batch_bundle")
		and not skip_serial_batch_valuation
	):
		args.actual_qty = args.qty
		sn_obj = SerialNoValuation(
			sle=args,
			warehouse=args.get("warehouse"),
			item_code=args.get("item_code"),
		)

		return sn_obj.get_incoming_rate()

	elif (
		item_details
		and item_details.has_batch_no
		and args.get("serial_and_batch_bundle")
		and not skip_batch_valuation
		and not skip_serial_batch_valuation
	):
		args.actual_qty = args.qty
		batch_obj = BatchNoValuation(
			sle=args,
			warehouse=args.get("warehouse"),
			item_code=args.get("item_code"),
		)

		return batch_obj.get_incoming_rate()

	elif (
		(args.get("serial_no") or "").strip()
		and not args.get("serial_and_batch_bundle")
		and not skip_serial_batch_valuation
	):
		args.actual_qty = args.qty
		args.serial_nos = get_serial_nos_data(args.get("serial_no"))

		sn_obj = SerialNoValuation(sle=args, warehouse=args.get("warehouse"), item_code=args.get("item_code"))

		return sn_obj.get_incoming_rate()
	elif (
		args.get("batch_no")
		and not args.get("serial_and_batch_bundle")
		and not skip_batch_valuation
		and not skip_serial_batch_valuation
	):
		args.actual_qty = args.qty
		args.batch_nos = frappe._dict({args.batch_no: args})

		batch_obj = BatchNoValuation(
			sle=args,
			warehouse=args.get("warehouse"),
			item_code=args.get("item_code"),
		)

		return batch_obj.get_incoming_rate()
	else:
		previous_sle = get_previous_sle({**args, "serial_no": None})
		if valuation_method in ("FIFO", "LIFO"):
			if previous_sle:
				previous_stock_queue = json.loads(previous_sle.get("stock_queue", "[]") or "[]")
				in_rate = (
					_get_fifo_lifo_rate(previous_stock_queue, args.get("qty") or 0, valuation_method)
					if previous_stock_queue
					else None
				)
		elif valuation_method == "Moving Average":
			in_rate = previous_sle.get("valuation_rate")

	if in_rate is None:
		voucher_no = args.get("voucher_no") or args.get("name")
		in_rate = get_valuation_rate(
			args.get("item_code"),
			args.get("warehouse"),
			args.get("voucher_type"),
			voucher_no,
			args.get("allow_zero_valuation"),
			currency=erpnext.get_company_currency(args.get("company")),
			company=args.get("company"),
			fallbacks=fallbacks,
			raise_error_if_no_rate=raise_error_if_no_rate,
			posting_datetime=posting_datetime,
			creation=args.get("creation"),
		)

	return flt(in_rate)


def has_batchwise_valued_batch(batch_no: str | None, serial_and_batch_bundle: str | None) -> bool:
	"""Pooling applies to Moving Average batches only; FIFO batches keep batch-wise valuation."""
	batches = [batch_no] if batch_no else []
	if serial_and_batch_bundle:
		batches = frappe.get_all(
			"Serial and Batch Entry", {"parent": serial_and_batch_bundle}, pluck="batch_no"
		)

	return (
		bool(batches)
		and frappe.db.exists("Batch", {"name": ("in", batches), "use_batchwise_valuation": 1}) is not None
	)


def get_avg_purchase_rate(serial_nos):
	"""get average value of serial numbers"""

	serial_nos = get_valid_serial_nos(serial_nos)
	return flt(
		frappe.db.sql(
			"""select avg(purchase_rate) from `tabSerial No`
		where name in (%s)"""
			% ", ".join(["%s"] * len(serial_nos)),
			tuple(serial_nos),
		)[0][0]
	)


def is_serial_no_wise_valuation_disabled(item_code) -> bool:
	item_details = frappe.get_cached_value(
		"Item", item_code, ["has_serial_no", "use_serial_no_wise_valuation"], as_dict=1
	)

	return bool(item_details and item_details.has_serial_no and not item_details.use_serial_no_wise_valuation)


@frappe.request_cache
def get_valuation_method(item_code, company=None):
	"""get valuation method from item or default"""
	val_method = frappe.get_cached_value("Item", item_code, "valuation_method")
	if not val_method:
		val_method = (
			frappe.get_cached_value("Company", company, "valuation_method")
			if company
			else frappe.get_single_value("Stock Settings", "valuation_method") or "FIFO"
		)
	return val_method


def clear_valuation_method_cache():
	cache = getattr(frappe.local, "request_cache", None)
	if not cache:
		return

	cache.pop(getattr(get_valuation_method, "__wrapped__", get_valuation_method), None)


def get_fifo_rate(previous_stock_queue, qty):
	"""get FIFO (average) Rate from Queue"""
	return _get_fifo_lifo_rate(previous_stock_queue, qty, "FIFO")


def get_lifo_rate(previous_stock_queue, qty):
	"""get LIFO (average) Rate from Queue"""
	return _get_fifo_lifo_rate(previous_stock_queue, qty, "LIFO")


def _get_fifo_lifo_rate(previous_stock_queue, qty, method):
	ValuationKlass = LIFOValuation if method == "LIFO" else FIFOValuation

	stock_queue = ValuationKlass(previous_stock_queue)
	if flt(qty) >= 0:
		total_qty, total_value = stock_queue.get_total_stock_and_value()
		return total_value / total_qty if total_qty else 0.0
	else:
		popped_bins = stock_queue.remove_stock(abs(flt(qty)))

		total_qty, total_value = ValuationKlass(popped_bins).get_total_stock_and_value()
		return total_value / total_qty if total_qty else 0.0


def get_valid_serial_nos(sr_nos, qty=0, item_code=""):
	"""split serial nos, validate and return list of valid serial nos"""
	# TODO: remove duplicates in client side
	serial_nos = cstr(sr_nos).strip().replace(",", "\n").split("\n")

	valid_serial_nos = []
	for val in serial_nos:
		if val:
			val = val.strip()
			if val in valid_serial_nos:
				frappe.throw(_("Serial number {0} entered more than once").format(val))
			else:
				valid_serial_nos.append(val)

	if qty and len(valid_serial_nos) != abs(qty):
		frappe.throw(_("{0} valid serial nos for Item {1}").format(abs(qty), item_code))

	return valid_serial_nos


def validate_warehouse_company(warehouse, company):
	warehouse_company = frappe.db.get_value("Warehouse", warehouse, "company", cache=True)
	if warehouse_company and warehouse_company != company:
		frappe.throw(
			_("Warehouse {0} does not belong to company {1}").format(warehouse, company),
			InvalidWarehouseCompany,
		)


def is_group_warehouse(warehouse, item_code=None):
	if not frappe.db.get_value("Warehouse", warehouse, "is_group", cache=True):
		return

	if item_code:
		message = _(
			"Warehouse {0} of item {1} is a group warehouse. Select a warehouse that is not a group."
		).format(frappe.bold(warehouse), frappe.bold(item_code))
	else:
		message = _("Warehouse {0} is a group warehouse. Select a warehouse that is not a group.").format(
			frappe.bold(warehouse)
		)

	frappe.throw(message, title=_("Group Warehouse"))


def validate_disabled_warehouse(warehouse):
	if frappe.db.get_value("Warehouse", warehouse, "disabled", cache=True):
		frappe.throw(
			_("Disabled Warehouse {0} cannot be used for this transaction.").format(
				get_link_to_form("Warehouse", warehouse)
			)
		)


def update_included_uom_in_report(columns, result, include_uom, conversion_factors):
	if not include_uom or not conversion_factors:
		return

	is_dict_obj = False
	if isinstance(result[0], dict):
		is_dict_obj = True

	convertible_columns = {}
	for idx, d in enumerate(columns):
		key = d.get("fieldname") if is_dict_obj else idx
		if d.get("convertible"):
			convertible_columns.setdefault(key, d.get("convertible"))

			# Add new column to show qty/rate as per the selected UOM
			columns.insert(
				idx + 1,
				{
					"label": "{} (per {})".format(d.get("label"), include_uom),
					"fieldname": "{}_{}".format(d.get("fieldname"), frappe.scrub(include_uom)),
					"fieldtype": "Currency" if d.get("convertible") == "rate" else "Float",
				},
			)

	update_dict_values = []
	for row_idx, row in enumerate(result):
		data = row.items() if is_dict_obj else enumerate(row)
		for key, value in data:
			if key not in convertible_columns:
				continue
			conversion_factor = conversion_factors[row_idx]
			if not conversion_factor:
				new_value = None
			elif convertible_columns.get(key) == "rate":
				new_value = flt(value) * conversion_factor
			else:
				new_value = flt(value) / conversion_factor

			if not is_dict_obj:
				row.insert(key + 1, new_value)
			else:
				new_key = f"{key}_{frappe.scrub(include_uom)}"
				update_dict_values.append([row, new_key, new_value])

	for data in update_dict_values:
		row, key, value = data
		row[key] = value


def add_additional_uom_columns(columns, result, include_uom, conversion_factors):
	if not include_uom or not conversion_factors:
		return

	convertible_column_map = {}
	for col_idx in list(reversed(range(0, len(columns)))):
		col = columns[col_idx]
		if isinstance(col, dict) and col.get("convertible") in ["rate", "qty"]:
			next_col = col_idx + 1
			columns.insert(next_col, col.copy())
			columns[next_col]["fieldname"] += "_alt"
			convertible_column_map[col.get("fieldname")] = frappe._dict(
				{"converted_col": columns[next_col]["fieldname"], "for_type": col.get("convertible")}
			)
			if col.get("convertible") == "rate":
				columns[next_col]["label"] += f" (per {include_uom})"
			else:
				columns[next_col]["label"] += f" ({include_uom})"

	for row_idx, row in enumerate(result):
		for convertible_col, data in convertible_column_map.items():
			conversion_factor = conversion_factors.get(row.get("item_code"))
			for_type = data.for_type
			value_before_conversion = row.get(convertible_col)
			if not conversion_factor:
				row[data.converted_col] = None
			elif for_type == "rate":
				row[data.converted_col] = flt(value_before_conversion) * conversion_factor
			else:
				row[data.converted_col] = flt(value_before_conversion) / conversion_factor

		result[row_idx] = row


def get_incoming_outgoing_rate_for_cancel(item_code, voucher_type, voucher_no, voucher_detail_no):
	outgoing_rate = frappe.db.sql(
		"""SELECT CASE WHEN actual_qty = 0 THEN 0 ELSE abs(stock_value_difference / actual_qty) END
		FROM `tabStock Ledger Entry`
		WHERE voucher_type = %s and voucher_no = %s
			and item_code = %s and voucher_detail_no = %s
			ORDER BY CREATION DESC limit 1""",
		(voucher_type, voucher_no, item_code, voucher_detail_no),
	)

	outgoing_rate = outgoing_rate[0][0] if outgoing_rate else 0.0

	return outgoing_rate


def is_reposting_item_valuation_in_progress():
	reposting_in_progress = frappe.db.exists(
		"Repost Item Valuation", {"docstatus": 1, "status": ["in", ["Queued", "In Progress"]]}
	)
	if reposting_in_progress:
		frappe.msgprint(
			_("Item valuation reposting in progress. Report might show incorrect item valuation."), alert=1
		)


def check_pending_reposting(posting_date: str, company: str | None = None, throw_error: bool = True) -> bool:
	"""Check if there are pending reposting job till the specified posting date."""

	filters = {
		"docstatus": 1,
		"status": ["in", ["Queued", "In Progress"]],
		"posting_date": ["<=", posting_date],
	}
	if company:
		filters["company"] = company

	reposting_pending = frappe.db.exists("Repost Item Valuation", filters)
	if reposting_pending and throw_error:
		msg = _(
			"Stock/Accounts can not be frozen as processing of backdated entries is going on. Please try again later."
		)
		frappe.msgprint(
			msg,
			raise_exception=PendingRepostingError,
			title="Stock Reposting Ongoing",
			indicator="red",
			primary_action={
				"label": _("Show pending entries"),
				"client_action": "erpnext.route_to_pending_reposts",
				"args": filters,
			},
		)

	return bool(reposting_pending)


@frappe.whitelist()
def scan_barcode(search_value: str, ctx: dict | str | None = None) -> BarcodeScanResult:
	# Reached from barcode_scanner.js on every form with a scan field, so `select` for the same reason
	# as get_incoming_rate.
	frappe.has_permission("Item", ptype="select", throw=True)

	def authorised(data):
		# the scan resolves to one Item and that is what the caller receives, so authorise the resolved row.
		if data and data.get("item_code"):
			frappe.has_permission("Item", ptype="select", doc=data.get("item_code"), throw=True)
		return data

	def set_cache(data: BarcodeScanResult):
		frappe.cache().set_value(f"erpnext:barcode_scan:{search_value}", data, expires_in_sec=120)
		_update_item_info(data, ctx)

	def get_cache() -> BarcodeScanResult | None:
		data = frappe.cache().get_value(f"erpnext:barcode_scan:{search_value}")
		if not data:
			return

		_update_item_info(data, ctx)
		return data

	if ctx is None:
		ctx = frappe._dict()

	if scan_data := get_cache():
		return authorised(scan_data)

	# search barcode no
	barcode_data = frappe.db.get_value(
		"Item Barcode",
		{"barcode": search_value},
		["barcode", "parent as item_code", "uom"],
		as_dict=True,
	)
	if barcode_data:
		set_cache(barcode_data)
		return authorised(barcode_data)

	# search serial no
	serial_no_data = frappe.db.get_value(
		"Serial No",
		search_value,
		["name as serial_no", "item_code", "batch_no"],
		as_dict=True,
	)
	if serial_no_data:
		set_cache(serial_no_data)
		return authorised(serial_no_data)

	# search batch no
	batch_no_data = frappe.db.get_value(
		"Batch",
		search_value,
		["name as batch_no", "item as item_code"],
		as_dict=True,
	)
	if batch_no_data:
		if frappe.get_cached_value("Item", batch_no_data.item_code, "has_serial_no"):
			frappe.throw(
				_(
					"Batch No {0} is linked with Item {1} which has serial no. Please scan serial no instead."
				).format(search_value, batch_no_data.item_code)
			)

		set_cache(batch_no_data)
		return authorised(batch_no_data)

	warehouse = frappe.get_cached_value("Warehouse", search_value, ("name", "disabled"), as_dict=True)
	if warehouse and not warehouse.disabled:
		warehouse_data = {"warehouse": warehouse.name}
		set_cache(warehouse_data)
		return warehouse_data

	return {}


def _update_item_info(scan_result: dict[str, str | None], ctx: dict | None = None) -> dict[str, str | None]:
	from erpnext.stock.get_item_details import get_item_warehouse_

	item_code = scan_result.get("item_code")
	if not item_code:
		return scan_result

	if item_info := frappe.get_cached_value(
		"Item",
		item_code,
		("has_batch_no", "has_serial_no"),
		as_dict=True,
	):
		scan_result.update(item_info)

	if ctx and (
		warehouse := get_item_warehouse_(ctx, frappe._dict(name=item_code), overwrite_warehouse=True)
	):
		scan_result["default_warehouse"] = warehouse

	return scan_result


def get_combine_datetime(posting_date, posting_time):
	import datetime

	if isinstance(posting_date, str):
		posting_date = getdate(posting_date)

	if isinstance(posting_time, str):
		posting_time = get_time(posting_time)

	if isinstance(posting_time, datetime.timedelta):
		posting_time = (datetime.datetime.min + posting_time).time()

	return datetime.datetime.combine(posting_date, posting_time)


@frappe.request_cache
def get_default_stock_uom() -> str | None:
	if default_uom := frappe.get_cached_value("Stock Settings", None, "stock_uom"):
		return default_uom

	acceptable_default_uoms = dict.fromkeys(
		(
			"Nos",
			# In the past, we used to create translated UOMs during initial setup.
			# These could either be in the system language...
			_("Nos", frappe.get_system_settings("language")),
			# or the current user's language
			_("Nos"),
		)
	)

	available_default_uoms = frappe.db.get_values(
		"UOM", {"name": ("in", tuple(acceptable_default_uoms))}, pluck="name"
	)

	return next((uom for uom in acceptable_default_uoms if uom in available_default_uoms), None)


def get_stock_value_precision() -> int:
	return get_field_precision(frappe.get_meta("Stock Ledger Entry").get_field("stock_value"))
