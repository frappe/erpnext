# Copyright (c) 2015, Frappe Technologies Pvt. Ltd. and Contributors
# License: GNU General Public License v3. See license.txt


import json
from collections import OrderedDict, defaultdict

import frappe
from frappe import _, qb
from frappe.query_builder import Case, Criterion, DocType
from frappe.query_builder.functions import (
	Cast_,
	Concat,
	IfNull,
	Length,
	Locate,
	Lower,
	Round,
	Substring,
	Sum,
)
from frappe.utils import cint, nowdate, unique
from pypika import CustomFunction, Order

import erpnext
from erpnext.selling.doctype.party_specific_item.party_specific_item import get_allowed_items_condition
from erpnext.selling.doctype.quotation.mapper import get_existing_customer_name
from erpnext.stock.doctype.company_restriction.company_restriction import get_restriction_criterion
from erpnext.stock.doctype.item.item import get_allowed_uoms
from erpnext.stock.doctype.item.item_search import get_item_search_candidates
from erpnext.stock.get_item_details import _get_item_tax_template
from erpnext.stock.utils import get_combine_datetime
from erpnext.utilities.query import get_filter_conditions_qb

BARCODE_MATCH_LIMIT = 1000


# searches for active employees
@frappe.whitelist()
@frappe.validate_and_sanitize_search_inputs
def employee_query(
	doctype: str,
	txt: str,
	searchfield: str,
	start: int,
	page_len: int,
	filters: dict | str | None = None,
):
	doctype = "Employee"
	fields = get_fields(doctype, ["name", "employee_name"])

	Employee = frappe.qb.DocType("Employee")
	search_str = f"%{txt}%"
	txt_no_percent = txt.replace("%", "")
	search_fields = list(dict.fromkeys([searchfield, *fields]))
	search_conditions = [Employee[field].like(search_str) for field in search_fields]

	query = frappe.qb.get_query(
		"Employee",
		fields=fields,
		filters=filters,
		ignore_permissions=False,
	)

	query = (
		query.where(Employee.status.isin(["Active", "Suspended"]))
		.where(Employee.docstatus < 2)
		.where(Criterion.any(search_conditions))
		.orderby(
			Case()
			.when(
				Locate(Lower(txt_no_percent), Lower(Employee.name)) > 0,
				Locate(Lower(txt_no_percent), Lower(Employee.name)),
			)
			.else_(99999)
		)
		.orderby(
			Case()
			.when(
				Locate(Lower(txt_no_percent), Lower(Employee.employee_name)) > 0,
				Locate(Lower(txt_no_percent), Lower(Employee.employee_name)),
			)
			.else_(99999)
		)
		.orderby(Employee.idx, order=Order.desc)
		.orderby(Employee.name)
		.orderby(Employee.employee_name)
		.limit(page_len)
		.offset(start)
	)

	return query.run()


def has_ignored_field(reference_doctype, doctype):
	meta = frappe.get_meta(reference_doctype)
	for field in meta.fields:
		if not field.ignore_user_permissions:
			continue
		if field.fieldtype == "Link" and field.options == doctype:
			return True
		elif field.fieldtype == "Dynamic Link":
			options = meta.get_link_doctype(field.fieldname)
			if not options:
				continue
			if isinstance(options, str):
				options = options.split("\n")
			if doctype in options or "DocType" in options:
				return True

	return False


# searches for leads which are not converted
@frappe.whitelist()
@frappe.validate_and_sanitize_search_inputs
def lead_query(
	doctype: str, txt: str, searchfield: str, start: int, page_len: int, filters: dict | None = None
):
	doctype = "Lead"
	fields = get_fields(doctype, ["name", "lead_name", "company_name"])

	Lead = frappe.qb.DocType("Lead")
	search_str = f"%{txt}%"
	txt_no_percent = txt.replace("%", "")

	searchfields = frappe.get_meta(doctype).get_search_fields()
	search_fields = list(dict.fromkeys([searchfield, "lead_name", "company_name", *searchfields]))
	search_conditions = [Lead[field].like(search_str) for field in search_fields]

	query = frappe.qb.get_query("Lead", fields=fields, filters=filters, ignore_permissions=False)

	query = (
		query.where(Lead.docstatus < 2)
		.where(Lead.status.isnull() | (Lead.status != "Converted"))
		.where(Criterion.any(search_conditions))
		.orderby(
			Case()
			.when(
				Locate(Lower(txt_no_percent), Lower(Lead.name)) > 0,
				Locate(Lower(txt_no_percent), Lower(Lead.name)),
			)
			.else_(99999)
		)
		.orderby(
			Case()
			.when(
				Locate(Lower(txt_no_percent), Lower(Lead.lead_name)) > 0,
				Locate(Lower(txt_no_percent), Lower(Lead.lead_name)),
			)
			.else_(99999)
		)
		.orderby(
			Case()
			.when(
				Locate(Lower(txt_no_percent), Lower(Lead.company_name)) > 0,
				Locate(Lower(txt_no_percent), Lower(Lead.company_name)),
			)
			.else_(99999)
		)
		.orderby(Lead.idx, order=Order.desc)
		.orderby(Lead.name)
		.orderby(Lead.lead_name)
		.limit(page_len)
		.offset(start)
	)

	return query.run()


@frappe.whitelist()
@frappe.validate_and_sanitize_search_inputs
def tax_account_query(doctype: str, txt: str, searchfield: str, start: int, page_len: int, filters: dict):
	company_currency = erpnext.get_company_currency(filters.get("company"))

	Account = frappe.qb.DocType("Account")

	def get_accounts(with_account_type_filter):
		query = frappe.qb.get_query("Account", fields=["name", "parent_account"], ignore_permissions=False)
		query = (
			query.where(Account.docstatus != 2)
			.where(Account.is_group == 0)
			.where(Account.company == filters.get("company"))
			.where(Account.disabled == filters.get("disabled", 0))
			.where(
				(Account.account_currency == company_currency)
				| Account.account_currency.isnull()
				| (Account.account_currency == "")
			)
			.where(Account[searchfield].like(f"%{txt}%"))
		)

		if with_account_type_filter:
			query = query.where(Account.account_type.isin(filters.get("account_type")))

		query = (
			query.orderby(Account.idx, order=Order.desc).orderby(Account.name).limit(page_len).offset(start)
		)

		return query.run()

	tax_accounts = get_accounts(True)

	if not tax_accounts:
		tax_accounts = get_accounts(False)

	return tax_accounts


@frappe.whitelist()
@frappe.validate_and_sanitize_search_inputs
def party_query(
	doctype: str,
	txt: str,
	searchfield: str,
	start: int,
	page_len: int,
	filters: dict | str | None = None,
):
	party_name_field = {"Customer": "customer_name", "Supplier": "supplier_name"}.get(doctype)
	if not party_name_field:
		frappe.throw(_("Invalid party type: {0}").format(doctype))

	filters = frappe.parse_json(filters) if filters else {}
	if not isinstance(filters, dict):
		frappe.throw(_("Party query filters must be a dictionary"))

	company = filters.pop("company", None)
	fields = get_fields(doctype, ["name", party_name_field])
	party = DocType(doctype)
	search_str = f"%{txt}%"
	txt_no_percent = txt.replace("%", "")
	search_fields = list(dict.fromkeys([searchfield, *fields]))
	search_conditions = [party[field].like(search_str) for field in search_fields]

	query = (
		frappe.qb.get_query(doctype, fields=fields, filters=filters, ignore_permissions=False)
		.where(party.docstatus < 2)
		.where(Criterion.any(search_conditions))
		.orderby(
			Case()
			.when(
				Locate(Lower(txt_no_percent), Lower(party.name)) > 0,
				Locate(Lower(txt_no_percent), Lower(party.name)),
			)
			.else_(99999)
		)
		.orderby(
			Case()
			.when(
				Locate(Lower(txt_no_percent), Lower(party[party_name_field])) > 0,
				Locate(Lower(txt_no_percent), Lower(party[party_name_field])),
			)
			.else_(99999)
		)
		.orderby(party.idx, order=Order.desc)
		.orderby(party.name)
		.orderby(party[party_name_field])
		.limit(page_len)
		.offset(start)
	)

	if company:
		query = query.where(get_restriction_criterion(doctype, [company]))

	return query.run()


@frappe.whitelist()
@frappe.validate_and_sanitize_search_inputs
def item_query(
	doctype: str,
	txt: str,
	searchfield: str,
	start: int,
	page_len: int,
	filters: dict | list | str | None = None,
	as_dict: bool = False,
):
	"""
	Fetch items for link fields
	"""
	doctype = "Item"

	filters = frappe.parse_json(filters)
	company = filters.pop("company", None) if isinstance(filters, dict) else None
	allowed_items_condition = None

	if filters and isinstance(filters, dict):
		if filters.get("customer") or filters.get("supplier"):
			party_type = "Customer" if filters.get("customer") else "Supplier"
			party = filters.get("customer") or filters.get("supplier")
			allowed_items_condition = get_allowed_items_condition(party_type, party)

			if filters.get("customer"):
				del filters["customer"]
			else:
				del filters["supplier"]
		else:
			filters.pop("customer", None)
			filters.pop("supplier", None)

	item = DocType(doctype)

	# Condition for the date
	eol = item.end_of_life
	date_conditions = [eol > nowdate(), eol.isnull()]
	#  Add the condition if the db can evaluate it
	if frappe.db.db_type not in ["postgres"]:
		date_conditions.append(eol == "0000-00-00")

	date_condition = Criterion.any(date_conditions)

	# Condition for the searchfields
	meta = frappe.get_meta("Item", cached=True)
	searchfields = meta.get_search_fields()
	query_select = []

	extra_searchfields = [field for field in searchfields if field not in ["name", "description"]]

	for field in extra_searchfields:
		query_select.append(item[field])

	if "description" in searchfields:
		# MariaDB's LENGTH counts bytes, postgres' counts characters
		byte_length = CustomFunction("OCTET_LENGTH", ["text"]) if frappe.db.db_type == "postgres" else Length
		description_col = (
			Case()
			.when(byte_length(item.description) > 40, Concat(Substring(item.description, 1, 40), "..."))
			.else_(item.description)
		).as_("description")

		query_select.append(description_col)

	fields_to_process = list(
		dict.fromkeys(
			searchfields
			+ [
				field
				for field in [
					searchfield or "name",
					"item_code",
					"item_group",
					"item_name",
				]
				if field not in searchfields
			]
		)
	)
	db_fields = [f.fieldname for f in meta.fields] + ["name"]
	search_str = f"%{txt}%"
	search_conditions = []
	searched_fields = []
	for fieldname in fields_to_process:
		if fieldname in db_fields:
			search_conditions.append(item[fieldname].like(search_str))
			searched_fields.append(fieldname)

	# Condition for the description
	if frappe.db.estimate_count("Item") < 50000 and "description" not in fields_to_process:
		search_conditions.append(item.description.like(search_str))
		searched_fields.append("description")

	candidates = get_item_search_candidates(txt, searched_fields)

	barcode_condition = get_barcode_condition(item, search_str, candidates)
	if barcode_condition is not None:
		search_conditions.append(barcode_condition)

	txt_no_percent = txt.replace("%", "")

	# Building the query
	query = (
		frappe.get_query(doctype, filters=filters, ignore_permissions=False)
		.select(*query_select)
		.where(item.docstatus < 2)
		.where(item.disabled == 0)
		.where(item.has_variants == 0)
		.where(date_condition)
		.where(Criterion.any(search_conditions))
		.orderby(
			Case()
			.when(
				Locate(Lower(txt_no_percent), Lower(item.name)) > 0,
				Locate(Lower(txt_no_percent), Lower(item.name)),
			)
			.else_(99999)
		)
		.orderby(
			Case()
			.when(
				Locate(Lower(txt_no_percent), Lower(item.item_name)) > 0,
				Locate(Lower(txt_no_percent), Lower(item.item_name)),
			)
			.else_(99999)
		)
		.orderby(item.idx, order=Order.desc)
		.orderby(item.name)
		.orderby(item.item_name)
		.limit(page_len)
		.offset(start)
	)

	if candidates is not None:
		if not candidates:
			return [] if as_dict else ()
		query = query.where(item.name.isin(candidates))

	if company:
		query = query.where(get_restriction_criterion("Item", [company]))

	if allowed_items_condition is not None:
		query = query.where(allowed_items_condition)

	return query.run(as_dict=as_dict)


def get_barcode_condition(item, search_str, candidates):
	"""Literal parents let Postgres use the trigram indexes; search candidates already narrow the scan."""
	barcode = DocType("Item Barcode")
	matches = frappe.qb.from_(barcode).select(barcode.parent).where(barcode.barcode.like(search_str))
	if candidates is not None:
		return item.name.isin(matches)

	parents = matches.limit(BARCODE_MATCH_LIMIT + 1).run(pluck=True)
	if len(parents) > BARCODE_MATCH_LIMIT:
		return item.name.isin(matches)

	return item.name.isin(unique(parents)) if parents else None


@frappe.whitelist()
@frappe.validate_and_sanitize_search_inputs
def subcontracted_item_query(
	doctype: str, txt: str, searchfield: str, start: int, page_len: int, filters: dict | str | None = None
):
	"""Sub-contracted stock items with a default BOM of their own or of their template."""
	subcontracted_filters = [
		["is_stock_item", "=", 1],
		"and",
		["is_sub_contracted_item", "=", 1],
		"and",
		[["default_bom", "is", "set"], "or", ["variant_of.default_bom", "is", "set"]],
	]
	return item_query(doctype, txt, searchfield, start, page_len, subcontracted_filters)


@frappe.whitelist()
@frappe.validate_and_sanitize_search_inputs
def bom(
	doctype: str, txt: str, searchfield: str, start: int, page_len: int, filters: dict | str | None = None
):
	doctype = "BOM"
	fields = get_fields(doctype, ["name", "item"])

	BOM = frappe.qb.DocType("BOM")
	txt_no_percent = txt.replace("%", "")

	query = frappe.qb.get_query("BOM", fields=fields, filters=filters, ignore_permissions=False)

	query = (
		query.where(BOM.docstatus == 1)
		.where(BOM.is_active == 1)
		.where(BOM[searchfield].like(f"%{txt}%"))
		.orderby(
			Case()
			.when(
				Locate(Lower(txt_no_percent), Lower(BOM.name)) > 0,
				Locate(Lower(txt_no_percent), Lower(BOM.name)),
			)
			.else_(99999)
		)
		.orderby(BOM.idx, order=Order.desc)
		.orderby(BOM.name)
		.limit(page_len or 20)
		.offset(start or 0)
	)

	return query.run()


@frappe.whitelist()
@frappe.validate_and_sanitize_search_inputs
def get_project_name(
	doctype: str, txt: str, searchfield: str, start: int, page_len: int, filters: dict | None = None
):
	proj = qb.DocType("Project")
	meta = frappe.get_meta(doctype)

	list_filters = [["status", "not in", ["Completed", "Cancelled", "On hold"]]]

	if filters:
		if filters.get("customer"):
			# an `in` containing "" renders as `ifnull(customer,'') in (...)`: this customer, or none
			list_filters.append(["customer", "in", [filters.get("customer"), ""]])

		if filters.get("company"):
			list_filters.append(["company", "=", filters.get("company")])

	# don't consider 'customer' and 'status' fields for pattern search, as they must be exactly matched
	# permlevel fields go too: get_list refuses to filter on one, which would fail the whole call
	searchfields = [
		x
		for x in meta.get_search_fields()
		if x not in ["customer", "status"] and not (meta.get_field(x) and meta.get_field(x).permlevel)
	]

	fields = get_fields(doctype, ["name", "project_name"])

	# get_list applies the doctype check and the caller's record-level conditions
	if not txt:
		# no search term means no relevance ordering, so the whole query is expressible here and
		# stays paginated in SQL rather than materialising every permitted name
		return frappe.get_list(
			"Project",
			filters=list_filters,
			fields=fields,
			order_by="idx desc, name",
			limit_start=start,
			limit_page_length=page_len,
			as_list=True,
		)

	# with a search term, resolve the (already LIKE-narrowed) permitted names and rank them below:
	# the relevance ordering is a CASE expression, which `order_by` rejects
	permitted = frappe.get_list(
		"Project",
		filters=list_filters,
		or_filters=[[x, "like", f"%{txt}%"] for x in searchfields],
		pluck="name",
		order_by="",
		limit_page_length=0,
	)

	if not permitted:
		return []

	q = (
		frappe.qb.from_(proj)
		.select(*[proj[fieldname] for fieldname in fields])
		.where(proj.name.isin(permitted))
	)

	# project_name containing search string 'txt' will be given higher precedence
	q = q.orderby(
		Case()
		.when(
			Locate(Lower(txt), Lower(proj.project_name)) > 0,
			Locate(Lower(txt), Lower(proj.project_name)),
		)
		.else_(99999)
	)
	q = q.orderby(proj.idx, order=Order.desc).orderby(proj.name)

	if page_len:
		q = q.limit(page_len)

	if start:
		q = q.offset(start)
	return q.run()


@frappe.whitelist()
@frappe.validate_and_sanitize_search_inputs
def get_delivery_notes_to_be_billed(
	doctype: str, txt: str, searchfield: str, start: int, page_len: int, filters: dict, as_dict: bool = False
):
	DeliveryNote = frappe.qb.DocType("Delivery Note")

	fields = get_fields(doctype, ["name", "customer", "posting_date"])

	original_dn = (
		frappe.qb.from_(DeliveryNote)
		.select(DeliveryNote.name)
		.where((DeliveryNote.docstatus == 1) & (DeliveryNote.is_return == 0) & (DeliveryNote.per_billed > 0))
	)

	query = frappe.qb.get_query(
		"Delivery Note",
		fields=fields,
		filters=filters,
		ignore_permissions=False,
	)

	query = (
		query.where(
			(DeliveryNote.docstatus == 1)
			& (DeliveryNote.status.notin(["Stopped", "Closed", "Return Issued"]))
			& (DeliveryNote[searchfield].like(f"%{txt}%"))
			& (
				((DeliveryNote.is_return == 0) & (DeliveryNote.per_billed < 100))
				| ((DeliveryNote.grand_total == 0) & (DeliveryNote.per_billed < 100))
				| (
					(DeliveryNote.is_return == 1)
					& (DeliveryNote.per_billed < 100)
					& (DeliveryNote.return_against.isin(original_dn))
				)
			)
		)
		.orderby(DeliveryNote[searchfield], order=Order.asc)
		.limit(page_len)
		.offset(start)
	)

	return query.run(as_dict=as_dict)


@frappe.whitelist()
@frappe.validate_and_sanitize_search_inputs
def get_delivery_notes_to_be_received(
	doctype: str, txt: str, searchfield: str, start: int, page_len: int, filters: dict, as_dict: bool = False
):
	from erpnext.stock.doctype.delivery_note.mapper import get_allowed_on_purchase_receipt

	filters = filters or {}
	receiving_company = filters.get("represents_company") or filters.get("company")
	if not receiving_company:
		return []

	# the receiver may not read the sender's DN, so gate on creating a PR for the receiving company
	frappe.has_permission("Purchase Receipt", "create", throw=True)
	allowed_companies = get_allowed_on_purchase_receipt("Company")
	if allowed_companies and receiving_company not in allowed_companies:
		frappe.throw(
			_("You are not permitted to receive into Company {0}").format(frappe.bold(receiving_company)),
			frappe.PermissionError,
		)

	DeliveryNote = frappe.qb.DocType("Delivery Note")
	DeliveryNoteItem = frappe.qb.DocType("Delivery Note Item")
	PackedItem = frappe.qb.DocType("Packed Item")
	BundleItem = frappe.qb.DocType("Delivery Note Item").as_("bundle_item")

	fields = get_fields(doctype, ["name", "customer", "posting_date", "company"])
	allowed_warehouses = get_allowed_on_purchase_receipt("Warehouse")

	bundle_rows = (
		frappe.qb.from_(PackedItem)
		.select(PackedItem.parent_detail_docname)
		.where(PackedItem.parenttype == "Delivery Note")
	)
	# returned_qty is in stock uom; mirrors get_pending_receipt_qty
	returned_qty = DeliveryNoteItem.returned_qty / (
		Case().when(DeliveryNoteItem.conversion_factor != 0, DeliveryNoteItem.conversion_factor).else_(1)
	)
	pending_dni = (
		frappe.qb.from_(DeliveryNoteItem)
		.select(DeliveryNoteItem.parent)
		.where(
			(DeliveryNoteItem.docstatus == 1)
			& (DeliveryNoteItem.closed == 0)
			& (DeliveryNoteItem.qty > (DeliveryNoteItem.received_qty + returned_qty))
			& (DeliveryNoteItem.name.notin(bundle_rows))
		)
	)

	# mirrors get_pending_component_qty: components still in transit after the bundle's returns
	bundle_qty = Case().when(BundleItem.stock_qty != 0, BundleItem.stock_qty).else_(BundleItem.qty)
	pending_pi = (
		frappe.qb.from_(PackedItem)
		.join(BundleItem)
		.on(BundleItem.name == PackedItem.parent_detail_docname)
		.select(PackedItem.parent)
		.where(
			(PackedItem.parenttype == "Delivery Note")
			& (PackedItem.docstatus == 1)
			& (BundleItem.closed == 0)
			& (bundle_qty != 0)
			& (PackedItem.qty * (1 - BundleItem.returned_qty / bundle_qty) > PackedItem.received_qty)
		)
	)

	query = frappe.qb.get_query(
		"Delivery Note",
		fields=fields,
		ignore_permissions=True,
	)

	query = query.where(
		(DeliveryNote.docstatus == 1)
		& (DeliveryNote.is_return == 0)
		& (DeliveryNote.is_internal_customer == 1)
		& (DeliveryNote.represents_company == receiving_company)
		& (DeliveryNote.status.notin(["Closed", "Stopped"]))
		& (DeliveryNote[searchfield].like(f"%{txt}%"))
		& (DeliveryNote.name.isin(pending_dni) | DeliveryNote.name.isin(pending_pi))
	)

	if allowed_warehouses:
		# the mapper rejects a receipt with any row outside the user's warehouses
		blocked_dni = pending_dni.where(DeliveryNoteItem.target_warehouse.notin(allowed_warehouses))
		blocked_pi = pending_pi.where(PackedItem.target_warehouse.notin(allowed_warehouses))
		query = query.where(DeliveryNote.name.notin(blocked_dni) & DeliveryNote.name.notin(blocked_pi))

	if allowed_suppliers := get_allowed_on_purchase_receipt("Supplier"):
		# the mapper sets the internal supplier that represents the sending company
		Supplier = frappe.qb.DocType("Supplier")
		sending_companies = (
			frappe.qb.from_(Supplier)
			.select(Supplier.represents_company)
			.where(
				Supplier.name.isin(allowed_suppliers)
				& (Supplier.is_internal_supplier == 1)
				& (Supplier.disabled == 0)
			)
		)
		query = query.where(DeliveryNote.company.isin(sending_companies))

	if delivery_note := filters.get("delivery_note"):
		query = query.where(DeliveryNote.name == delivery_note)

	if supplier := filters.get("supplier"):
		supplier_company = frappe.get_cached_value("Supplier", supplier, "represents_company")
		query = query.where(DeliveryNote.company == (supplier_company or ""))

	query = query.orderby(DeliveryNote[searchfield], order=Order.asc).limit(page_len).offset(start)

	return query.run(as_dict=as_dict)


@frappe.whitelist()
@frappe.validate_and_sanitize_search_inputs
def get_batch_no(doctype: str, txt: str, searchfield: str, start: int, page_len: int, filters: dict):
	doctype = "Batch"
	frappe.has_permission(doctype, "select", throw=True)
	meta = frappe.get_meta(doctype, cached=True)
	searchfields = [field for field in meta.get_search_fields() if field not in ("name", "batch_id")]
	page_len = 300

	batches = get_batches_from_stock_ledger_entries(searchfields, txt, filters, start, page_len)
	batches.extend(get_batches_from_serial_and_batch_bundle(searchfields, txt, filters, start, page_len))

	filtered_batches = get_filterd_batches(batches)

	if filters.get("is_inward"):
		filtered_batches.extend(get_empty_batches(filters, start, page_len, filtered_batches, txt))

	if not filtered_batches:
		return []
	numbers = dict(
		frappe.get_list(
			"Batch",
			filters={"name": ("in", [row[0] for row in filtered_batches]), "item": filters.get("item_code")},
			fields=["name", "batch_id"],
			as_list=True,
		)
	)
	return [(name, numbers[name], *details) for name, *details in filtered_batches if name in numbers]


def get_empty_batches(filters, start, page_len, filtered_batches=None, txt=None):
	batch = frappe.qb.DocType("Batch")
	query_filter = {"item": filters.get("item_code"), "disabled": 0}

	exclude_batches = [batch[0] for batch in filtered_batches] if filtered_batches else []
	if exclude_batches:
		query_filter["name"] = ("not in", exclude_batches)

	query = frappe.qb.get_query(
		"Batch",
		fields=["name", "batch_qty"],
		filters=query_filter,
		order_by="creation desc",
		offset=start,
		limit=page_len,
	)
	if txt:
		query = query.where(batch.batch_id.like(f"%{txt}%") | batch.name.like(f"%{txt}%"))
	return query.run(as_list=True)


def get_filterd_batches(data):
	batches = OrderedDict()

	for batch_data in data:
		if batch_data[0] not in batches:
			batches[batch_data[0]] = list(batch_data)
		else:
			batches[batch_data[0]][1] += batch_data[1]

	filterd_batch = []
	for _batch, batch_data in batches.items():
		if batch_data[1] > 0:
			filterd_batch.append(tuple(batch_data))

	return filterd_batch


def get_batches_from_stock_ledger_entries(searchfields, txt, filters, start=0, page_len=100):
	stock_ledger_entry = frappe.qb.DocType("Stock Ledger Entry")
	batch_table = frappe.qb.DocType("Batch")

	expiry_date = filters.get("posting_date") or nowdate()

	query = (
		frappe.qb.from_(stock_ledger_entry)
		.inner_join(batch_table)
		.on(batch_table.name == stock_ledger_entry.batch_no)
		.select(
			stock_ledger_entry.batch_no,
			Sum(stock_ledger_entry.actual_qty).as_("qty"),
		)
		.where(stock_ledger_entry.is_cancelled == 0)
		.where(
			(stock_ledger_entry.item_code == filters.get("item_code"))
			& (batch_table.disabled == 0)
			& (stock_ledger_entry.batch_no.isnotnull())
		)
		.groupby(stock_ledger_entry.batch_no, stock_ledger_entry.warehouse, batch_table.name)
		.having(Sum(stock_ledger_entry.actual_qty) != 0)
		.orderby(batch_table.batch_id)
		.orderby(stock_ledger_entry.warehouse)
		.offset(start)
		.limit(page_len)
	)

	if not filters.get("is_inward"):
		if filters.get("posting_date") and filters.get("posting_time"):
			query = query.where(
				stock_ledger_entry.posting_datetime
				<= get_combine_datetime(filters.get("posting_date"), filters.get("posting_time"))
			)

	if not filters.get("include_expired_batches"):
		query = query.where((batch_table.expiry_date >= expiry_date) | (batch_table.expiry_date.isnull()))

	query = query.select(
		Case()
		.when(batch_table.manufacturing_date.isnotnull(), Concat("MFG-", batch_table.manufacturing_date))
		.as_("manufacturing_date"),
		Case()
		.when(batch_table.expiry_date.isnotnull(), Concat("EXP-", batch_table.expiry_date))
		.as_("expiry_date"),
	)

	if filters.get("warehouse"):
		query = query.where(stock_ledger_entry.warehouse == filters.get("warehouse"))

	for field in searchfields:
		query = query.select(batch_table[field])

	if txt:
		txt_condition = batch_table.batch_id.like(f"%{txt}%")
		for field in [*searchfields, "name"]:
			txt_condition |= batch_table[field].like(f"%{txt}%")

		query = query.where(txt_condition)

	return query.run(as_list=1) or []


def get_batches_from_serial_and_batch_bundle(searchfields, txt, filters, start=0, page_len=100):
	bundle = frappe.qb.DocType("Serial and Batch Entry")
	stock_ledger_entry = frappe.qb.DocType("Stock Ledger Entry")
	batch_table = frappe.qb.DocType("Batch")

	expiry_date = filters.get("posting_date") or nowdate()

	bundle_query = (
		frappe.qb.from_(bundle)
		.inner_join(stock_ledger_entry)
		.on(bundle.parent == stock_ledger_entry.serial_and_batch_bundle)
		.inner_join(batch_table)
		.on(batch_table.name == bundle.batch_no)
		.select(
			bundle.batch_no,
			Sum(bundle.qty).as_("qty"),
		)
		.where(stock_ledger_entry.is_cancelled == 0)
		.where(
			(stock_ledger_entry.item_code == filters.get("item_code"))
			& (batch_table.disabled == 0)
			& (stock_ledger_entry.serial_and_batch_bundle.isnotnull())
		)
		.groupby(bundle.batch_no, bundle.warehouse, batch_table.name)
		.having(Sum(bundle.qty) != 0)
		.orderby(batch_table.batch_id)
		.orderby(bundle.warehouse)
		.offset(start)
		.limit(page_len)
	)

	if not filters.get("is_inward"):
		if filters.get("posting_date") and filters.get("posting_time"):
			bundle_query = bundle_query.where(
				stock_ledger_entry.posting_datetime
				<= get_combine_datetime(filters.get("posting_date"), filters.get("posting_time"))
			)

	if not filters.get("include_expired_batches"):
		bundle_query = bundle_query.where(
			(batch_table.expiry_date >= expiry_date) | (batch_table.expiry_date.isnull())
		)

	bundle_query = bundle_query.select(
		Case()
		.when(batch_table.manufacturing_date.isnotnull(), Concat("MFG-", batch_table.manufacturing_date))
		.as_("manufacturing_date"),
		Case()
		.when(batch_table.expiry_date.isnotnull(), Concat("EXP-", batch_table.expiry_date))
		.as_("expiry_date"),
	)

	if filters.get("warehouse"):
		bundle_query = bundle_query.where(stock_ledger_entry.warehouse == filters.get("warehouse"))

	for field in searchfields:
		bundle_query = bundle_query.select(batch_table[field])

	if txt:
		txt_condition = batch_table.batch_id.like(f"%{txt}%")
		for field in [*searchfields, "name"]:
			txt_condition |= batch_table[field].like(f"%{txt}%")

		bundle_query = bundle_query.where(txt_condition)

	return bundle_query.run(as_list=1)


@frappe.whitelist()
@frappe.validate_and_sanitize_search_inputs
def get_account_list(
	doctype: str, txt: str, searchfield: str, start: int, page_len: int, filters: dict | list
):
	doctype = "Account"
	filter_list = []

	if isinstance(filters, dict):
		for key, val in filters.items():
			if isinstance(val, list | tuple):
				filter_list.append([doctype, key, val[0], val[1]])
			else:
				filter_list.append([doctype, key, "=", val])
	elif isinstance(filters, list):
		filter_list.extend(filters)

	if "is_group" not in [d[1] for d in filter_list]:
		filter_list.append(["Account", "is_group", "=", "0"])

	if searchfield and txt:
		filter_list.append([doctype, searchfield, "like", "%%%s%%" % txt])

	return frappe.desk.reportview.execute(
		doctype,
		filters=filter_list,
		fields=["name", "parent_account"],
		limit_start=start,
		limit_page_length=page_len,
		as_list=True,
	)


@frappe.whitelist()
@frappe.validate_and_sanitize_search_inputs
def get_blanket_orders(doctype: str, txt: str, searchfield: str, start: int, page_len: int, filters: dict):
	party = filters.get("party")
	if filters.get("quotation_to"):
		party = get_existing_customer_name(filters.get("quotation_to"), party)

	bo_filters = [
		["docstatus", "=", 1],
		["status", "!=", "Closed"],
		["name", "like", f"%{txt}%"],
		["blanket_order_type", "=", filters.get("blanket_order_type")],
		["customer" if filters.get("blanket_order_type") == "Selling" else "supplier", "=", party],
		["company", "=", filters.get("company")],
	]

	if frappe.has_permission("Blanket Order", "read"):
		bo_filters.append(["Blanket Order Item", "item_code", "=", filters.get("item")])
		bo_filters.append(["Blanket Order Item", "closed", "=", 0])
	else:
		parents = frappe.get_all(
			"Blanket Order Item",
			filters={"item_code": filters.get("item"), "parenttype": "Blanket Order", "closed": 0},
			pluck="parent",
			distinct=True,
		)
		bo_filters.append(["name", "in", parents or [""]])

	if currency := filters.get("currency"):
		bo_filters.append(["currency", "=", currency])

	if transaction_date := filters.get("transaction_date"):
		bo_filters.append(["to_date", ">=", transaction_date])

	return frappe.get_list(
		"Blanket Order",
		filters=bo_filters,
		fields=["name", "blanket_order_type", "to_date"],
		group_by="name",
		limit_start=start,
		limit_page_length=page_len,
		as_list=True,
	)


@frappe.whitelist()
@frappe.validate_and_sanitize_search_inputs
def get_income_account(doctype: str, txt: str, searchfield: str, start: int, page_len: int, filters: dict):
	# income account can be any Credit account,
	# but can also be a Asset account with account_type='Income Account' in special circumstances.
	# Hence the first condition is an "OR"

	if not filters:
		filters = {}

	dt = "Account"

	acc = qb.DocType(dt)
	condition = [
		(acc.report_type.eq("Profit and Loss") | acc.account_type.isin(["Income Account", "Temporary"])),
		acc.is_group.eq(0),
		acc.disabled.eq(0),
	]
	if txt:
		condition.append(acc.name.like(f"%{txt}%"))

	if filters.get("company"):
		condition.append(acc.company.eq(filters.get("company")))

	return (
		frappe.qb.get_query(dt, fields=["name"], ignore_permissions=False)
		.where(Criterion.all(condition))
		.orderby(acc.idx, order=Order.desc)
		.orderby(acc.name)
		.run()
	)


@frappe.whitelist()
@frappe.validate_and_sanitize_search_inputs
def get_filtered_dimensions(
	doctype: str,
	txt: str,
	searchfield: str,
	start: int,
	page_len: int,
	filters: dict,
	reference_doctype: str | None = None,
):
	from erpnext.accounts.doctype.accounting_dimension_filter.accounting_dimension_filter import (
		get_dimension_filter_map,
	)

	dimension_filters = get_dimension_filter_map()
	dimension_filters = dimension_filters.get((filters.get("dimension"), filters.get("account")))
	query_filters = []
	or_filters = []
	fields = ["name"]

	searchfields = frappe.get_meta(doctype).get_search_fields()

	meta = frappe.get_meta(doctype)
	if meta.is_tree and meta.has_field("is_group"):
		query_filters.append(["is_group", "=", 0])

	if meta.has_field("disabled"):
		query_filters.append(["disabled", "!=", 1])

	if meta.has_field("company"):
		query_filters.append(["company", "=", filters.get("company")])

	for field in searchfields:
		df = meta.get_field(field)
		if not df or df.fieldtype != "Check":
			or_filters.append([field, "LIKE", "%%%s%%" % txt])
		if field not in fields:
			fields.append(field)

	if dimension_filters:
		if dimension_filters["allow_or_restrict"] == "Allow":
			query_selector = "in"
		else:
			query_selector = "not in"

		if len(dimension_filters["allowed_dimensions"]) == 1:
			dimensions = tuple(dimension_filters["allowed_dimensions"] * 2)
		else:
			dimensions = tuple(dimension_filters["allowed_dimensions"])

		query_filters.append(["name", query_selector, dimensions])

	output = frappe.get_list(
		doctype,
		fields=fields,
		filters=query_filters,
		or_filters=or_filters,
		as_list=1,
		reference_doctype=reference_doctype,
		limit_start=cint(start),
		limit_page_length=cint(page_len),
		order_by="name asc",
	)

	return [tuple(d) for d in dict.fromkeys(output)]


@frappe.whitelist()
@frappe.validate_and_sanitize_search_inputs
def get_expense_account(doctype: str, txt: str, searchfield: str, start: int, page_len: int, filters: dict):
	if not filters:
		filters = {}

	dt = "Account"

	acc = qb.DocType(dt)
	condition = [
		(
			acc.report_type.eq("Profit and Loss")
			| acc.account_type.isin(
				[
					"Expense Account",
					"Fixed Asset",
					"Temporary",
					"Asset Received But Not Billed",
					"Capital Work in Progress",
				]
			)
		),
		acc.is_group.eq(0),
		acc.disabled.eq(0),
	]
	if txt:
		condition.append(acc.name.like(f"%{txt}%"))

	if filters.get("company"):
		condition.append(acc.company.eq(filters.get("company")))

	return (
		frappe.qb.get_query(dt, fields=["name"], ignore_permissions=False)
		.where(Criterion.all(condition))
		.run()
	)


@frappe.whitelist()
@frappe.validate_and_sanitize_search_inputs
def warehouse_query(doctype: str, txt: str, searchfield: str, start: int, page_len: int, filters: list):
	# Should be used when item code is passed in filters.
	filter_dict = get_doctype_wise_filters(filters)

	warehouse_field, searchfield = _warehouse_display_field(searchfield)

	wh = frappe.qb.DocType("Warehouse")
	bin_dt = frappe.qb.DocType("Bin")

	# Bin filters go on the LEFT JOIN so warehouses without a matching Bin row are still returned
	join_condition = bin_dt.warehouse == wh.name
	for condition in get_filter_conditions_qb("Bin", filter_dict.get("Bin")):
		join_condition &= condition

	# Base the query on Warehouse so get_query applies its user-permission match conditions;
	# Bin is left-joined (its filters on the JOIN) so warehouses without a Bin row still match.
	query = (
		frappe.qb.get_query("Warehouse", fields=[warehouse_field], ignore_permissions=False)
		.left_join(bin_dt)
		.on(join_condition)
		.select(
			Concat("Actual Qty", " : ", IfNull(Round(bin_dt.actual_qty, 2), 0)).as_("actual_qty"),
		)
		.where(wh[searchfield].like(f"%{txt}%"))
		.where(IfNull(wh.warehouse_type, "") != "Quality")
	)

	if frappe.has_permission("Bin", "read"):
		query = (
			query.left_join(bin_dt)
			.on(join_condition)
			.select(
				Concat("Actual Qty", " : ", IfNull(Round(bin_dt.actual_qty, 2), 0)).as_("actual_qty"),
			)
			.orderby(IfNull(bin_dt.actual_qty, 0), order=Order.desc)
		)

	for condition in get_filter_conditions_qb("Warehouse", filter_dict.get("Warehouse")):
		query = query.where(condition)

	return query.orderby(wh[warehouse_field], order=Order.asc).limit(page_len).offset(start).run()


@frappe.whitelist()
@frappe.validate_and_sanitize_search_inputs
def warehouse_link_query(
	doctype: str, txt: str, searchfield: str, start: int, page_len: int, filters: dict | list | None = None
):
	"""Default link query for Warehouse (wired via standard_queries).

	Quality Control and Transit warehouses are entered by routing (quarantine,
	the transit flow) and left by controlled flows, never picked by hand — so
	every warehouse link hides both types unless the caller filters on warehouse
	types itself (the routing-target and in-transit default fields, the Quality
	Control Release dispatch, the quality reports).
	"""
	filters = _normalize_warehouse_filters(filters)
	# warehouse_type is NULL on ordinary warehouses, so its conditions must be
	# applied NULL-safely — pulled out here, IfNull-wrapped below
	type_conditions, filters = _pop_warehouse_type_conditions(filters)

	warehouse_field, searchfield = _warehouse_display_field(searchfield)

	wh = frappe.qb.DocType("Warehouse")
	query = (
		frappe.qb.get_query("Warehouse", fields=[warehouse_field], filters=filters, ignore_permissions=False)
		.where(wh[searchfield].like(f"%{txt}%"))
		.orderby(wh[warehouse_field])
		.limit(page_len)
		.offset(start)
	)

	warehouse_type = IfNull(wh.warehouse_type, "")
	if not type_conditions:
		query = query.where(warehouse_type.notin(["Quality", "Transit"]))
	for operator, value in type_conditions:
		operator = (operator or "=").lower()
		if operator == "=":
			query = query.where(warehouse_type == value)
		elif operator == "!=":
			query = query.where(warehouse_type != value)
		elif operator == "in":
			query = query.where(warehouse_type.isin(value))
		elif operator == "not in":
			query = query.where(warehouse_type.notin(value))
		else:
			frappe.throw(_("Unsupported warehouse_type filter operator: {0}").format(operator))

	return query.run()


def _warehouse_display_field(searchfield):
	"""Display and search on the Warehouse title field when it is shown in links."""
	meta = frappe.get_meta("Warehouse")
	if meta.get("show_title_field_in_link") and meta.get("title_field"):
		return meta.get("title_field"), meta.get("title_field")
	return "name", searchfield


def _normalize_warehouse_filters(filters):
	# link fields send dicts; erpnext.queries.* builders send
	# ["Warehouse", field, op, value] rows — strip the doctype element
	if not filters:
		return {}
	if isinstance(filters, dict):
		return filters
	return [list(row[1:]) if len(row) == 4 and row[0] == "Warehouse" else list(row) for row in filters]


def _pop_warehouse_type_conditions(filters):
	"""Split warehouse_type conditions off the caller's filters as (operator, value) pairs."""
	conditions = []
	if isinstance(filters, dict):
		value = filters.pop("warehouse_type", None)
		if value is not None:
			conditions.append(tuple(value) if isinstance(value, list | tuple) else ("=", value))
		return conditions, filters

	remaining = []
	for row in filters:
		if row and row[0] == "warehouse_type":
			conditions.append((row[1], row[2]))
		else:
			remaining.append(row)
	return conditions, remaining


def get_doctype_wise_filters(filters):
	# Helper function to seperate filters doctype_wise
	filter_dict = defaultdict(list)
	for row in filters:
		filter_dict[row[0]].append(row)
	return filter_dict


@frappe.whitelist()
@frappe.validate_and_sanitize_search_inputs
def get_batch_numbers(doctype: str, txt: str, searchfield: str, start: int, page_len: int, filters: dict):
	batch = frappe.qb.DocType("Batch")
	query = frappe.qb.get_query("Batch", fields=["name", "batch_id", "item"], ignore_permissions=False).where(
		(batch.disabled == 0)
		& (batch.expiry_date.isnull() | (batch.expiry_date >= nowdate()))
		& (batch.batch_id.like(f"%{txt}%") | batch.name.like(f"%{txt}%"))
	)

	if filters and filters.get("item"):
		query = query.where(batch.item == filters.get("item"))

	return query.orderby(batch.batch_id, batch.name).limit(page_len).offset(start).run()


@frappe.whitelist()
@frappe.validate_and_sanitize_search_inputs
def item_manufacturer_query(
	doctype: str, txt: str, searchfield: str, start: int, page_len: int, filters: dict
):
	item_code = filters.get("item_code")
	if not item_code or not isinstance(item_code, str):
		return []

	frappe.has_permission("Item", "read", item_code, throw=True)
	item_filters = [
		["manufacturer", "like", "%" + txt + "%"],
		["item_code", "=", item_code],
	]

	item_manufacturers = frappe.get_all(
		"Item Manufacturer",
		fields=["manufacturer", "manufacturer_part_no"],
		filters=item_filters,
		limit_start=start,
		limit_page_length=page_len,
		as_list=1,
	)
	return item_manufacturers


@frappe.whitelist()
@frappe.validate_and_sanitize_search_inputs
def get_purchase_receipts(doctype: str, txt: str, searchfield: str, start: int, page_len: int, filters: dict):
	pr_filters = [["docstatus", "=", 1], ["name", "like", f"%{txt}%"]]

	if filters and filters.get("item_code"):
		if frappe.has_permission("Purchase Receipt", "read"):
			# one indexed join, deduped by group_by below
			pr_filters.append(["Purchase Receipt Item", "item_code", "=", filters.get("item_code")])
		else:
			# a select-only caller may use this picker but may not filter on a child table, so resolve
			# the parents separately rather than losing the filter to a PermissionError
			parents = frappe.get_all(
				"Purchase Receipt Item",
				filters={"item_code": filters.get("item_code"), "parenttype": "Purchase Receipt"},
				pluck="parent",
				distinct=True,
			)
			pr_filters.append(["name", "in", parents or [""]])

	# get_list applies the select check and the caller's record-level conditions together.
	# group_by, not distinct: it dedupes the child join just the same, and frappe drops ORDER BY
	# from a distinct query on Postgres
	return frappe.get_list(
		"Purchase Receipt",
		filters=pr_filters,
		fields=["name"],
		group_by="name",
		order_by="name",
		limit_start=start,
		limit_page_length=page_len,
		as_list=True,
	)


@frappe.whitelist()
@frappe.validate_and_sanitize_search_inputs
def get_purchase_invoices(doctype: str, txt: str, searchfield: str, start: int, page_len: int, filters: dict):
	pi_filters = [["docstatus", "=", 1], ["name", "like", f"%{txt}%"]]

	if filters and filters.get("item_code"):
		if frappe.has_permission("Purchase Invoice", "read"):
			# one indexed join, deduped by group_by below
			pi_filters.append(["Purchase Invoice Item", "item_code", "=", filters.get("item_code")])
		else:
			# a select-only caller may use this picker but may not filter on a child table, so resolve
			# the parents separately rather than losing the filter to a PermissionError
			parents = frappe.get_all(
				"Purchase Invoice Item",
				filters={"item_code": filters.get("item_code"), "parenttype": "Purchase Invoice"},
				pluck="parent",
				distinct=True,
			)
			pi_filters.append(["name", "in", parents or [""]])

	# get_list applies the select check and the caller's record-level conditions together.
	# group_by, not distinct: it dedupes the child join just the same, and frappe drops ORDER BY
	# from a distinct query on Postgres
	return frappe.get_list(
		"Purchase Invoice",
		filters=pi_filters,
		fields=["name"],
		group_by="name",
		order_by="name",
		limit_start=start,
		limit_page_length=page_len,
		as_list=True,
	)


@frappe.whitelist()
@frappe.validate_and_sanitize_search_inputs
def get_doctypes_for_closing(
	doctype: str, txt: str, searchfield: str, start: int, page_len: int, filters: dict
):
	doctypes = frappe.get_hooks("period_closing_doctypes")
	if txt:
		doctypes = [d for d in doctypes if txt.lower() in d.lower()]
	return [(d,) for d in set(doctypes)]


@frappe.whitelist()
@frappe.validate_and_sanitize_search_inputs
def get_tax_template(doctype: str, txt: str, searchfield: str, start: int, page_len: int, filters: dict):
	item_code = filters.get("item_code")
	item_group = filters.get("item_group")
	if not isinstance(item_code, str) or not isinstance(item_group, str | None):
		frappe.throw(_("Invalid Item Code or Item Group"), frappe.PermissionError)

	frappe.has_permission("Item", "read", item_code, throw=True)
	item_doc = frappe.get_cached_doc("Item", item_code)
	company = filters.get("company")
	taxes = item_doc.taxes or []

	while item_group:
		item_group_doc = frappe.get_cached_doc("Item Group", item_group)
		taxes += item_group_doc.taxes or []
		item_group = item_group_doc.parent_item_group

	if not taxes:
		or_filters = []
		if txt:
			search_fields = ["name"]

			tax_template_doc = frappe.get_meta("Item Tax Template")

			if title_field := tax_template_doc.title_field:
				search_fields.append(title_field)
			if tax_template_doc.search_fields:
				search_fields.extend(tax_template_doc.get_search_fields())

			for f in search_fields:
				or_filters.append([doctype, f.strip(), "like", f"%{txt}%"])

		return frappe.get_list(
			"Item Tax Template",
			filters={"disabled": 0, "company": company},
			or_filters=or_filters,
			as_list=True,
		)

	else:
		valid_from = filters.get("valid_from")
		valid_from = valid_from[1] if isinstance(valid_from, list) else valid_from

		ctx = frappe._dict(
			{
				"item_code": item_code,
				"posting_date": valid_from,
				"tax_category": filters.get("tax_category"),
				"company": company,
				"base_net_rate": filters.get("base_net_rate"),
			}
		)

		taxes = _get_item_tax_template(ctx, taxes, for_validate=True)
		txt = txt.lower()
		templates = [d for d in set(taxes) if not txt or txt in d.lower()]
		if not templates:
			return []

		return frappe.get_list("Item Tax Template", filters={"name": ["in", templates]}, as_list=True)


def get_fields(doctype, fields=None):
	if fields is None:
		fields = []
	meta = frappe.get_meta(doctype)
	fields.extend(meta.get_search_fields())

	if meta.title_field and meta.title_field.strip() not in fields:
		fields.insert(1, meta.title_field.strip())

	return unique(fields)


@frappe.whitelist()
@frappe.validate_and_sanitize_search_inputs
def get_payment_terms_for_references(
	doctype: str, txt: str, searchfield: str, start: int, page_len: int, filters: dict
):
	terms = []
	if filters:
		reference = filters.get("reference")
		if not reference:
			return terms

		# only a plain name names one document: a filter operator (["like", "%"], ["!=", ""]) would
		# widen this past the document the caller named, and past the one being authorised below
		if not isinstance(reference, str):
			frappe.throw(_("Invalid reference"), frappe.PermissionError)

		# Payment Schedule is a child table and carries no permissions of its own, so the
		# document the schedule belongs to is what decides access to these rows
		# prefer the caller's own reference type; the lookup below cannot tell two parents of
		# different types apart when they share a name
		parenttype = filters.get("reference_doctype") or frappe.db.get_value(
			"Payment Schedule", {"parent": reference}, "parenttype"
		)
		if not parenttype:
			return terms

		frappe.has_permission(parenttype, doc=reference, throw=True)

		terms = frappe.db.get_all(
			"Payment Schedule",
			filters={"parent": reference, "parenttype": parenttype},
			fields=["payment_term"],
			limit=page_len,
			as_list=1,
		)
	return terms


@frappe.whitelist()
@frappe.validate_and_sanitize_search_inputs
def get_filtered_child_rows(
	doctype: str, txt: str, searchfield: str, start: int, page_len: int, filters: dict
):
	parent = filters.get("parent") if filters else None

	# a plain name, never a filter operator: ["like", "%"] here would span parents, and only one
	# of them would be the document authorised below
	if not parent or not isinstance(parent, str):
		frappe.throw(_("Parent document is required to search child rows"), frappe.PermissionError)

	# `doctype` is caller supplied, so it has to be a child table before it is worth checking:
	# any other doctype would put the caller's filters on a table this query never meant to read
	if not frappe.get_meta(doctype).istable:
		frappe.throw(_("{0} is not a child table").format(doctype), frappe.PermissionError)

	# child tables carry no permissions of their own, so the document the rows hang off is what
	# decides access. Read the parent type off the rows rather than off `filters`, so that the
	# document being authorised is always the one being returned.
	parenttype = frappe.db.get_value(doctype, {"parent": parent}, "parenttype")

	if not parenttype or not frappe.db.exists(parenttype, parent):
		return []

	frappe.has_permission(doctype, parent_doctype=parenttype, throw=True)

	# and on the parent record itself, so that User Permissions still apply
	frappe.has_permission(parenttype, doc=parent, throw=True)

	table = frappe.qb.DocType(doctype)
	query = (
		frappe.get_query(table, filters=filters, ignore_permissions=False, parent_doctype=parenttype)
		.select(
			Concat("#", table.idx, ", ", table.item_code),
		)
		.orderby(table.idx)
		.offset(start)
		.limit(page_len)
	)

	if txt:
		txt += "%"
		query = query.where(
			((Cast_(table.idx, "varchar").like(txt.replace("#", ""))) | (table.item_code.like(txt)))
			| (table.name.like(txt))
		)

	return query.run(as_dict=False)


@frappe.whitelist()
@frappe.validate_and_sanitize_search_inputs
def get_item_uom_query(doctype: str, txt: str, searchfield: str, start: int, page_len: int, filters: dict):
	if frappe.get_single_value("Stock Settings", "allow_uom_with_conversion_rate_defined_in_item"):
		item_code = filters.get("item_code")
		items = item_code and frappe.get_list(
			"Item", filters=[["name", "=", item_code]], fields=["name", "stock_uom", "variant_of"]
		)
		if not items:
			return []

		uoms = get_allowed_uoms(items)[items[0].name].items()
		return [[uom, factor] for uom, factor in uoms if txt.lower() in uom.lower()][start : start + page_len]

	return frappe.get_list(
		"UOM",
		filters={"name": ["like", f"%{txt}%"], "enabled": 1},
		fields=["name"],
		limit_start=start,
		limit_page_length=page_len,
		as_list=1,
	)


@frappe.whitelist()
@frappe.validate_and_sanitize_search_inputs
def get_warehouse_address(doctype: str, txt: str, searchfield: str, start: int, page_len: int, filters: dict):
	warehouse = filters.get("warehouse")
	if not warehouse or not isinstance(warehouse, str):
		return []

	frappe.has_permission("Warehouse", "read", warehouse, throw=True)
	table = frappe.qb.DocType(doctype)
	child_table = frappe.qb.DocType("Dynamic Link")

	query = (
		frappe.qb.from_(table)
		.inner_join(child_table)
		.on((table.name == child_table.parent) & (child_table.parenttype == doctype))
		.select(table.name)
		.where(
			(child_table.link_name == warehouse)
			& (table.disabled == 0)
			& (child_table.link_doctype == "Warehouse")
			& (table.name.like(f"%{txt}%"))
		)
		.offset(start)
		.limit(page_len)
	)
	return query.run(as_list=1)


@frappe.whitelist()
@frappe.validate_and_sanitize_search_inputs
def get_party_advance_accounts(
	doctype: str, txt: str, searchfield: str, start: int, page_len: int, filters: dict
):
	"""Advance accounts a Customer or Supplier default accounts row can be saved with: in the party's
	billing currency or the company currency, and in the currency of the row's account once one is set."""
	party_type = filters.get("party_type")
	if party_type not in ("Customer", "Supplier"):
		frappe.throw(_("Party Type must be Customer or Supplier"))

	company = filters.get("company")
	currencies = {
		filters.get("party_currency"),
		frappe.get_cached_value("Company", company, "default_currency"),
	}
	if account := filters.get("account"):
		# both accounts of the row must share a currency, which must itself be an allowed one
		currencies &= {frappe.get_cached_value("Account", account, "account_currency")}

	currencies = sorted(currency for currency in currencies if currency)
	if not currencies:
		return []

	return frappe.get_list(
		"Account",
		filters={
			"company": company,
			"account_type": "Receivable" if party_type == "Customer" else "Payable",
			"root_type": "Liability" if party_type == "Customer" else "Asset",
			"is_group": 0,
			"disabled": 0,
			"account_currency": ["in", currencies],
			"name": ["like", f"%{txt}%"],
		},
		fields=["name"],
		order_by="name",
		limit_start=start,
		limit_page_length=page_len,
		as_list=True,
	)
