# Copyright (c) 2015, Frappe Technologies Pvt. Ltd. and Contributors
# License: GNU General Public License v3. See license.txt


import json

import frappe
from frappe.query_builder import DocType, Order
from frappe.utils import cint
from frappe.utils.nestedset import get_root_of

from erpnext.accounts.doctype.pos_invoice.pos_invoice import get_item_group, get_stock_availability
from erpnext.accounts.doctype.pos_profile.pos_profile import get_child_nodes, get_item_groups
from erpnext.stock.get_item_details import get_conversion_factor
from erpnext.stock.utils import scan_barcode


def search_by_term(search_term, warehouse, price_list):
	result = search_for_serial_or_batch_or_barcode_number(search_term) or {}

	item_code = result.get("item_code", search_term)
	serial_no = result.get("serial_no", "")
	batch_no = result.get("batch_no", "")
	barcode = result.get("barcode", "")

	if not result:
		return

	item_doc = frappe.get_doc("Item", item_code)

	if not item_doc:
		return

	if item_doc.delivered_by_supplier:
		frappe.throw(
			_("Item {0} is delivered by the supplier (drop ship) and cannot be sold through POS.").format(
				frappe.bold(item_doc.name)
			)
		)

	item = {
		"barcode": barcode,
		"batch_no": batch_no,
		"description": item_doc.description,
		"is_stock_item": item_doc.is_stock_item,
		"item_code": item_doc.name,
		"item_group": item_doc.item_group,
		"item_image": item_doc.image,
		"item_name": item_doc.item_name,
		"serial_no": serial_no,
		"stock_uom": item_doc.stock_uom,
		"uom": item_doc.stock_uom,
	}

	if barcode:
		barcode_info = next(filter(lambda x: x.barcode == barcode, item_doc.get("barcodes", [])), None)
		if barcode_info and barcode_info.uom:
			uom = next(filter(lambda x: x.uom == barcode_info.uom, item_doc.uoms), {})
			item.update(
				{
					"uom": barcode_info.uom,
					"conversion_factor": uom.get("conversion_factor", 1),
				}
			)

	item_stock_qty, is_stock_item, is_negative_stock_allowed = get_stock_availability(item_code, warehouse)
	item_stock_qty = item_stock_qty // item.get("conversion_factor", 1)
	item.update({"actual_qty": item_stock_qty})

	price_filters = {
		"price_list": price_list,
		"item_code": item_code,
	}

	if batch_no:
		price_filters["batch_no"] = ["in", [batch_no, ""]]

	if serial_no:
		price_filters["uom"] = item_doc.stock_uom

	price = frappe.get_list(
		doctype="Item Price",
		filters=price_filters,
		fields=["uom", "currency", "price_list_rate", "batch_no"],
	)

	def __sort(p):
		p_uom = p.get("uom")
		p_batch = p.get("batch_no")
		batch_no = item.get("batch_no")

		if batch_no and p_batch and p_batch == batch_no:
			if p_uom == item.get("uom"):
				return 0
			elif p_uom == item.get("stock_uom"):
				return 1
			else:
				return 2

		if p_uom == item.get("uom"):
			return 3
		elif p_uom == item.get("stock_uom"):
			return 4
		else:
			return 5

	# sort by fallback preference. always pick exact uom and batch number match if available
	price = sorted(price, key=__sort)

	if len(price) > 0:
		p = price.pop(0)
		item.update(
			{
				"currency": p.get("currency"),
				"price_list_rate": p.get("price_list_rate"),
			}
		)

	return {"items": [item]}


def filter_result_items(result, pos_profile):
	if result and result.get("items"):
		pos_profile_doc = frappe.get_cached_doc("POS Profile", pos_profile)
		pos_item_groups = get_item_group(pos_profile_doc)
		if not pos_item_groups:
			return
		result["items"] = [item for item in result.get("items") if item.get("item_group") in pos_item_groups]


def check_pos_profile_access(pos_profile):
	"""The POS Profile is what entitles a caller to POS data — see the Bin/Item analysis on
	pos_invoice.get_stock_availability. Record-level when a profile is named, so a Company User
	Permission applies too."""
	# select-or-read: a bare check defaults to `read`, and the shipped POS Profile rows give
	# Sales Manager only `select`. Defaulting to read denies the role the page exists for.
	ptype = "select" if frappe.only_has_select_perm("POS Profile") else "read"

	if isinstance(pos_profile, str) and pos_profile:
		frappe.has_permission("POS Profile", ptype, doc=pos_profile, throw=True)
	else:
		frappe.has_permission("POS Profile", ptype, throw=True)


@frappe.whitelist()
def get_parent_item_group():
	# no profile is named here, so the POS Profile check is doctype level
	check_pos_profile_access(None)

	# Using get_all to ignore user permission
	item_group = frappe.get_all("Item Group", {"lft": 1, "is_group": 1}, pluck="name")
	if item_group:
		return item_group[0]


@frappe.whitelist()
def get_items(start, page_length, price_list, item_group, pos_profile, search_term=""):
	check_pos_profile_access(pos_profile)

	warehouse, hide_unavailable_items = frappe.db.get_value(
		"POS Profile", pos_profile, ["warehouse", "hide_unavailable_items"]
	)

	result = []

	if search_term:
		result = search_by_term(search_term, warehouse, price_list) or []
		filter_result_items(result, pos_profile)
		if result:
			return result

	if not frappe.db.exists("Item Group", item_group):
		item_group = get_root_of("Item Group")

	condition = get_conditions(search_term)
	condition += get_item_group_condition(pos_profile)

	lft, rgt = frappe.db.get_value("Item Group", item_group, ["lft", "rgt"])

	bin_join_selection, bin_join_condition = "", ""
	if hide_unavailable_items:
		bin_join_selection = "LEFT JOIN `tabBin` bin ON bin.item_code = item.name"
		bin_join_condition = "AND (item.is_stock_item = 0 OR (item.is_stock_item = 1 AND bin.warehouse = %(warehouse)s AND bin.actual_qty > 0))"

	items_data = frappe.db.sql(
		"""
		SELECT
			item.name AS item_code,
			item.item_name,
			item.description,
			item.stock_uom,
			item.image AS item_image,
			item.is_stock_item,
<<<<<<< HEAD
			item.sales_uom
		FROM
			`tabItem` item {bin_join_selection}
		WHERE
			item.disabled = 0
			AND item.has_variants = 0
			AND item.is_sales_item = 1
			AND item.is_fixed_asset = 0
			AND item.item_group in (SELECT name FROM `tabItem Group` WHERE lft >= {lft} AND rgt <= {rgt})
			AND {condition}
			{bin_join_condition}
		ORDER BY
			item.name asc
		LIMIT
			{page_length} offset {start}""".format(
			start=cint(start),
			page_length=cint(page_length),
			lft=cint(lft),
			rgt=cint(rgt),
			condition=condition,
			bin_join_selection=bin_join_selection,
			bin_join_condition=bin_join_condition,
		),
		{"warehouse": warehouse},
		as_dict=1,
=======
			item.sales_uom,
		)
		.where(
			(item.disabled == 0)
			& (item.has_variants == 0)
			& (item.is_sales_item == 1)
			& (item.is_fixed_asset == 0)
			& (
				item.delivered_by_supplier == 0
			)  # Drop-ship items are delivered by the supplier, but POS always updates stock.
			& (item.item_group.isin(item_group_subquery))
			& get_conditions(search_term, item)
		)
	)

	item_group_condition = get_item_group_condition(pos_profile, item)
	if item_group_condition is not None:
		query = query.where(item_group_condition)

	if hide_unavailable_items:
		bin_dt = frappe.qb.DocType("Bin")
		query = (
			query.left_join(bin_dt)
			.on(bin_dt.item_code == item.name)
			.where(
				(item.is_stock_item == 0)
				| ((item.is_stock_item == 1) & (bin_dt.warehouse == warehouse) & (bin_dt.actual_qty > 0))
			)
		)

	items_data = (
		query.orderby(item.name, order=Order.asc).limit(cint(page_length)).offset(cint(start)).run(as_dict=1)
>>>>>>> 8c78524 (fix(pos): prevent drop-ship items from being sold through pos)
	)

	# return (empty) list if there are no results
	if not items_data:
		return result

	current_date = frappe.utils.today()

	for item in items_data:
		item.actual_qty, _, is_negative_stock_allowed = get_stock_availability(item.item_code, warehouse)

		ItemPrice = DocType("Item Price")
		item_prices = (
			frappe.qb.from_(ItemPrice)
			.select(
				ItemPrice.price_list_rate,
				ItemPrice.currency,
				ItemPrice.uom,
				ItemPrice.batch_no,
				ItemPrice.valid_from,
				ItemPrice.valid_upto,
			)
			.where(ItemPrice.price_list == price_list)
			.where(ItemPrice.item_code == item.item_code)
			.where(ItemPrice.selling == 1)
			.where((ItemPrice.valid_from <= current_date) | (ItemPrice.valid_from.isnull()))
			.where((ItemPrice.valid_upto >= current_date) | (ItemPrice.valid_upto.isnull()))
			.orderby(ItemPrice.valid_from, order=Order.desc)
		).run(as_dict=True)

		stock_uom_price = next((d for d in item_prices if d.get("uom") == item.stock_uom), {})
		item_uom = item.stock_uom
		item_uom_price = stock_uom_price

		if item.sales_uom and item.sales_uom != item.stock_uom:
			item_uom = item.sales_uom
			sales_uom_price = next((d for d in item_prices if d.get("uom") == item.sales_uom), {})
			if sales_uom_price:
				item_uom_price = sales_uom_price

		if item_prices and not item_uom_price:
			item_uom = item_prices[0].get("uom")
			item_uom_price = item_prices[0]

		item_conversion_factor = get_conversion_factor(item.item_code, item_uom).get("conversion_factor")

		if item.stock_uom != item_uom:
			item.actual_qty = item.actual_qty // item_conversion_factor

		if item_uom_price and item_uom != item_uom_price.get("uom"):
			item_uom_price.price_list_rate = item_uom_price.price_list_rate * item_conversion_factor

		result.append(
			{
				**item,
				"price_list_rate": item_uom_price.get("price_list_rate"),
				"currency": item_uom_price.get("currency"),
				"uom": item_uom,
				"batch_no": item_uom_price.get("batch_no"),
			}
		)

	return {"items": result}


@frappe.whitelist()
def search_for_serial_or_batch_or_barcode_number(search_value: str) -> dict[str, str | None]:
	# POS-page wrapper around scan_barcode; the page's entitlement is the POS Profile.
	# select-or-read for the same reason as check_pos_profile_access: get_items() reaches this
	# in-process, so a bare read check denies POS search to Sales Manager.
	ptype = "select" if frappe.only_has_select_perm("POS Profile") else "read"
	frappe.has_permission("POS Profile", ptype, throw=True)

	return scan_barcode(search_value)


def get_conditions(search_term):
	condition = "("
	condition += """item.name like {search_term}
		or item.item_name like {search_term}""".format(search_term=frappe.db.escape("%" + search_term + "%"))
	condition += add_search_fields_condition(search_term)
	condition += ")"

	return condition


def add_search_fields_condition(search_term):
	condition = ""
	search_fields = frappe.get_all("POS Search Fields", fields=["fieldname"])
	if search_fields:
		for field in search_fields:
			condition += " or item.`{}` like {}".format(
				field["fieldname"], frappe.db.escape("%" + search_term + "%")
			)
	return condition


def get_item_group_condition(pos_profile):
	cond = "and 1=1"
	item_groups = get_item_groups(pos_profile)
	if item_groups:
		cond = "and item.item_group in (%s)" % (", ".join(["%s"] * len(item_groups)))

	return cond % tuple(item_groups)


@frappe.whitelist()
@frappe.validate_and_sanitize_search_inputs
def item_group_query(doctype, txt, searchfield, start, page_len, filters):
	pos_profile = filters.get("pos_profile")
	check_pos_profile_access(pos_profile)

	item_filters = [["name", "like", f"%{txt}%"]]
	if pos_profile:
		item_groups = get_item_groups(pos_profile)
		if item_groups:
			item_filters.append(["name", "in", item_groups])

	# get_list, not get_all: it adds the caller's Item Group User Permissions; a Desk User select row keeps everyone in
	return frappe.get_list(
		"Item Group",
		filters=item_filters,
		fields=["name"],
		limit_start=start,
		limit_page_length=page_len,
		order_by="name",
		as_list=True,
	)


@frappe.whitelist()
def check_opening_entry(user):
	# `user` was caller input, so anyone could enumerate another's open POS sessions; this is a POS Opening Entry question
	if user != frappe.session.user:
		frappe.has_permission("POS Opening Entry", throw=True)

	open_vouchers = frappe.db.get_all(
		"POS Opening Entry",
		filters={"user": user, "pos_closing_entry": ["in", ["", None]], "docstatus": 1},
		fields=["name", "company", "pos_profile", "period_start_date"],
		order_by="period_start_date desc",
	)

	return open_vouchers


@frappe.whitelist(methods=["POST"])
def create_opening_voucher(pos_profile: str, company: str, balance_details: str | list):
	# submit() enforces POS Opening Entry rights per document, but only after the profile and company
	# have been accepted from the caller — check the profile the session is being opened against.
	check_pos_profile_access(pos_profile)

	balance_details = json.loads(balance_details)

	new_pos_opening = frappe.get_doc(
		{
			"doctype": "POS Opening Entry",
			"period_start_date": frappe.utils.get_datetime(),
			"posting_date": frappe.utils.getdate(),
			"user": frappe.session.user,
			"pos_profile": pos_profile,
			"company": company,
		}
	)
	new_pos_opening.set("balance_details", balance_details)
	new_pos_opening.submit()

	return new_pos_opening.as_dict()


@frappe.whitelist()
def get_past_order_list(search_term, status, limit=20):
	fields = ["name", "grand_total", "currency", "customer", "customer_name", "posting_time", "posting_date"]
	invoice_list = []

	if search_term and status:
		invoices_by_customer = frappe.db.get_list(
			"POS Invoice",
			filters={"status": status},
			or_filters={
				"customer_name": ["like", f"%{search_term}%"],
				"customer": ["like", f"%{search_term}%"],
			},
			fields=fields,
			page_length=limit,
		)
		invoices_by_name = frappe.db.get_list(
			"POS Invoice",
			filters={"name": ["like", f"%{search_term}%"], "status": status},
			fields=fields,
			page_length=limit,
		)

		invoice_list = invoices_by_customer + invoices_by_name
	elif status:
		invoice_list = frappe.db.get_list(
			"POS Invoice", filters={"status": status}, fields=fields, page_length=limit
		)

	return invoice_list


@frappe.whitelist(methods=["POST"])
def set_customer_info(fieldname: str, customer: str, value: str = ""):
	customer_doc = frappe.get_doc("Customer", customer)
	customer_doc.check_permission("write")

	if fieldname == "loyalty_program":
		customer_doc.loyalty_program = value
	else:
		contact = customer_doc.get("customer_primary_contact")
		if not contact:
			Contact = DocType("Contact")
			DynamicLink = DocType("Dynamic Link")

			# Inner join with Contact DocType, to priorities records that have is_primary_contact set.
			query = (
				frappe.qb.from_(DynamicLink)
				.join(Contact)
				.on(DynamicLink.parent == Contact.name)
				.select(DynamicLink.parent)
				.where(
					(DynamicLink.link_name == customer)
					& (DynamicLink.parentfield == "links")
					& (DynamicLink.parenttype == "Contact")
					& (DynamicLink.link_doctype == "Customer")
				)
				.orderby(Contact.is_primary_contact, order=Order.desc)
			)

			contacts = query.run(pluck=DynamicLink.parent)

			contact = contacts[0] if contacts else None

		if not contact:
			new_contact = frappe.new_doc("Contact")
			new_contact.is_primary_contact = 1
			new_contact.first_name = customer
			new_contact.set("links", [{"link_doctype": "Customer", "link_name": customer}])
			new_contact.save()
			contact = new_contact.name

		def set_primary_phone_no_email(field, value):
			# Create new record instead deleting existing email or phone_no and setting the new row as primary.
			field_mapper = {
				"email_ids": {"field": "email_id", "primary": "is_primary"},
				"phone_nos": {"field": "phone", "primary": "is_primary_mobile_no"},
			}

			value_already_exists = False
			for d in contact_doc.get(field):
				if d.get(field_mapper[field].get("field")) == value and not value_already_exists:
					d.set(field_mapper[field]["primary"], 1)
					value_already_exists = True
					continue
				d.set(field_mapper[field]["primary"], 0)

			if not value_already_exists:
				contact_doc.append(
					field, {field_mapper[field]["field"]: value, field_mapper[field]["primary"]: 1}
				)

		contact_doc = frappe.get_doc("Contact", contact)
		# setting is_primary_contact = 1 on Contact to refetch the same contact incase it's removed from Customer records.
		contact_doc.set("is_primary_contact", 1)
		if fieldname == "email_id":
			set_primary_phone_no_email("email_ids", value)
		elif fieldname == "mobile_no":
			set_primary_phone_no_email("phone_nos", value)
		# Saving contact_doc to set mobile_no and email.
		contact_doc.save()

		# Auto-fetches from Contact DocType, no need to set values separately.
		customer_doc.customer_primary_contact = contact

	# using save method instead db.set_value which bypasses the validation for loyalty program
	# and auto sets the mobile_no and email field on customer records.
	customer_doc.save()


@frappe.whitelist()
def get_pos_profile_data(pos_profile):
	check_pos_profile_access(pos_profile)

	pos_profile = frappe.get_doc("POS Profile", pos_profile)
	pos_profile = pos_profile.as_dict()

	_customer_groups_with_children = []
	for row in pos_profile.customer_groups:
		children = get_child_nodes("Customer Group", row.customer_group)
		_customer_groups_with_children.extend(children)

	pos_profile.customer_groups = _customer_groups_with_children
	return pos_profile
