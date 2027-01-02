# Copyright (c) 2015, Frappe Technologies Pvt. Ltd. and Contributors
# License: GNU General Public License v3. See license.txt


from math import ceil

import frappe
from frappe import _
from frappe.utils import add_days, cint, escape_html, flt, nowdate
from frappe.utils.nestedset import get_ancestors_of

import erpnext

ITEM_FIELDS = (
	"name",
	"stock_uom",
	"purchase_uom",
	"description",
	"item_name",
	"item_group",
	"brand",
	"variant_of",
	"has_variants",
	"lead_time_days",
)


def reorder_item():
	"""Reorder item if stock reaches reorder level"""
	# if initial setup not completed, return
	if not (frappe.db.a_row_exists("Company") and frappe.db.a_row_exists("Fiscal Year")):
		return

	if cint(frappe.db.get_single_value("Stock Settings", "auto_indent")):
		return _reorder_item()


def _reorder_item():
	material_requests = {"Purchase": {}, "Transfer": {}, "Material Issue": {}, "Manufacture": {}}
	warehouse_company = frappe._dict(
		frappe.get_all("Warehouse", filters={"disabled": 0}, fields=["name", "company"], as_list=True)
	)
	default_company = erpnext.get_default_company() or frappe.db.get_value("Company", {}, "name")

	items_to_consider = get_items_for_reorder()

	if not items_to_consider:
		return

	item_warehouse_projected_qty = get_item_warehouse_projected_qty(items_to_consider)
	# an order on a group may be received in or delivered from any warehouse under it
	group_warehouse_qty, warehouse_parent_map = get_group_warehouse_qty(items_to_consider)

	def add_to_material_request(**kwargs):
		if isinstance(kwargs, dict):
			kwargs = frappe._dict(kwargs)

		if kwargs.warehouse not in warehouse_company:
			# a disabled warehouse
			return

		reorder_level = flt(kwargs.reorder_level)
		reorder_qty = flt(kwargs.reorder_qty)

		# projected_qty will be 0 if Bin does not exist
		if kwargs.warehouse_group:
			projected_qty = flt(
				item_warehouse_projected_qty.get(kwargs.item_code, {}).get(kwargs.warehouse_group)
			)
		else:
			projected_qty = flt(item_warehouse_projected_qty.get(kwargs.item_code, {}).get(kwargs.warehouse))

		# what the row would request, as worked out below
		required_qty = 0.0
		if (reorder_level or reorder_qty) and projected_qty <= reorder_level:
			required_qty = reorder_qty
			if projected_qty + reorder_qty <= reorder_level:
				required_qty += reorder_level - projected_qty

		taken_qty = take_group_warehouse_qty(
			group_warehouse_qty.get(kwargs.item_code),
			warehouse_parent_map,
			kwargs.warehouse_group or kwargs.warehouse,
			required_qty,
		)
		if required_qty and taken_qty >= required_qty:
			# what is ordered on a group above covers the row
			return

		projected_qty += taken_qty

		original_reorder_qty = reorder_qty
		if (reorder_level or reorder_qty) and projected_qty <= reorder_level:
			if projected_qty + reorder_qty <= reorder_level:
				reorder_qty += reorder_level - projected_qty

			company = warehouse_company.get(kwargs.warehouse) or default_company

			material_requests[kwargs.material_request_type].setdefault(company, []).append(
				{
					"item_code": kwargs.item_code,
					"warehouse": kwargs.warehouse,
					"reorder_qty": reorder_qty,
					"item_details": kwargs.item_details,
					"projected_on_hand": projected_qty,
					"reorder_level": reorder_level,
					"original_reorder_qty": original_reorder_qty,
				}
			)

	for item_code, reorder_levels in items_to_consider.items():
		for d in reorder_levels:
			if d.has_variants:
				continue

			add_to_material_request(
				item_code=item_code,
				warehouse=d.warehouse,
				reorder_level=d.warehouse_reorder_level,
				reorder_qty=d.warehouse_reorder_qty,
				material_request_type=d.material_request_type,
				warehouse_group=d.warehouse_group,
				item_details=frappe._dict(
					{
						"item_code": item_code,
						"name": item_code,
						"item_name": d.item_name,
						"item_group": d.item_group,
						"brand": d.brand,
						"description": d.description,
						"stock_uom": d.stock_uom,
						"purchase_uom": d.purchase_uom,
						"lead_time_days": d.lead_time_days,
					}
				),
			)

	if material_requests:
		return create_material_request(material_requests)


def _item_is_alive(item_table):
	# An item counts as alive when end_of_life is unset, in the future, or the MariaDB zero-date
	# '0000-00-00'. On postgres '0000-00-00' is an invalid date literal and a "not set" end_of_life
	# is NULL (already covered by IS NULL), so add the zero-date term on MariaDB only.
	alive = item_table.end_of_life.isnull() | (item_table.end_of_life > nowdate())
	if frappe.db.db_type != "postgres":
		alive |= item_table.end_of_life == "0000-00-00"
	return alive


def get_items_for_reorder() -> dict[str, list]:
	reorder_table = frappe.qb.DocType("Item Reorder")
	item_table = frappe.qb.DocType("Item")

	query = (
		frappe.qb.from_(reorder_table)
		.inner_join(item_table)
		.on(reorder_table.parent == item_table.name)
		.select(
			reorder_table.warehouse,
			reorder_table.warehouse_group,
			reorder_table.material_request_type,
			reorder_table.warehouse_reorder_level,
			reorder_table.warehouse_reorder_qty,
			*[item_table[field] for field in ITEM_FIELDS],
		)
		.where((item_table.disabled == 0) & (item_table.is_stock_item == 1) & _item_is_alive(item_table))
	)

	data = query.run(as_dict=True)
	itemwise_reorder = frappe._dict({})
	for d in data:
		itemwise_reorder.setdefault(d.name, []).append(d)

	itemwise_reorder = get_reorder_levels_for_variants(itemwise_reorder)

	return itemwise_reorder


def get_reorder_levels_for_variants(itemwise_reorder):
	item_table = frappe.qb.DocType("Item")

	query = (
		frappe.qb.from_(item_table)
		.select(*[item_table[field] for field in ITEM_FIELDS])
		.where(
			(item_table.disabled == 0)
			& (item_table.is_stock_item == 1)
			& _item_is_alive(item_table)
			& (item_table.variant_of.notnull())
		)
	)

	variants_item = query.run(as_dict=True)
	for row in variants_item:
		if not itemwise_reorder.get(row.name) and itemwise_reorder.get(row.variant_of):
			# the template's levels with the variant's own item details
			itemwise_reorder[row.name] = [
				frappe._dict(level, **row) for level in itemwise_reorder.get(row.variant_of)
			]

	return itemwise_reorder


def get_item_warehouse_projected_qty(items_to_consider):
	item_warehouse_projected_qty = {}
	items_to_consider = list(items_to_consider.keys())

	warehouse_parent_map = frappe._dict(
		frappe.get_all("Warehouse", fields=["name", "parent_warehouse"], as_list=True)
	)

	for item_code, warehouse, projected_qty in frappe.get_all(
		"Bin",
		filters={"item_code": ["in", items_to_consider], "warehouse": ["is", "set"]},
		fields=["item_code", "warehouse", "projected_qty"],
		as_list=True,
	):
		warehouse_qty = item_warehouse_projected_qty.setdefault(item_code, {})

		# a group warehouse can have a Bin of its own, for the sales orders taken on it:
		# add every Bin to its warehouse and to each parent, in whichever order they come
		while warehouse:
			warehouse_qty[warehouse] = warehouse_qty.get(warehouse, 0) + flt(projected_qty)
			warehouse = warehouse_parent_map.get(warehouse)

	return item_warehouse_projected_qty


def get_group_warehouse_qty(items_to_consider) -> tuple[dict, dict]:
	"""Projected qty kept on group warehouses themselves, per item, and each warehouse's parent."""
	warehouse_parent_map, groups = {}, []
	for name, parent_warehouse, is_group in frappe.get_all(
		"Warehouse", fields=["name", "parent_warehouse", "is_group"], as_list=True
	):
		warehouse_parent_map[name] = parent_warehouse
		if is_group:
			groups.append(name)

	group_qty = {}
	if groups:
		for item_code, warehouse, projected_qty in frappe.get_all(
			"Bin",
			filters={"item_code": ["in", list(items_to_consider)], "warehouse": ["in", groups]},
			fields=["item_code", "warehouse", "projected_qty"],
			as_list=True,
		):
			group_qty.setdefault(item_code, {})[warehouse] = flt(projected_qty)

	return group_qty, warehouse_parent_map


def take_group_warehouse_qty(
	group_qty: dict | None, warehouse_parent_map: dict, warehouse: str, required_qty: float
) -> float:
	"""Qty ordered on the groups above a warehouse that one reorder row takes, so no other row counts it."""
	taken = 0.0
	group = warehouse_parent_map.get(warehouse)
	while group and group_qty:
		qty = flt(group_qty.get(group))
		# incoming qty covers what the row needs; qty owed on the group goes to the first row under it
		share = max(min(qty, required_qty - taken), 0.0) if qty > 0 else qty
		group_qty[group] = qty - share
		taken += share
		group = warehouse_parent_map.get(group)

	return taken


def get_purchase_conversion_factors(items):
	"""Conversion factor of each item's purchase UOM, by (item, UOM)."""
	purchase_uoms = {
		(item.name, item.purchase_uom)
		for item in (d.get("item_details") for d in items)
		if item.purchase_uom and item.purchase_uom != item.stock_uom
	}
	if not purchase_uoms:
		return {}

	rows = frappe.get_all(
		"UOM Conversion Detail",
		filters={
			"parent": ("in", list({item for item, _uom in purchase_uoms})),
			"uom": ("in", list({uom for _item, uom in purchase_uoms})),
		},
		fields=["parent", "uom", "conversion_factor"],
		as_list=True,
	)
	return {(parent, uom): conversion_factor for parent, uom, conversion_factor in rows}


def create_material_request(material_requests):
	"""Create indent on reaching reorder level"""
	mr_list = []
	exceptions_list = []

	company_wise_mr = frappe._dict({})
	for request_type in material_requests:
		for company in material_requests[request_type]:
			frappe.db.savepoint("reorder_mr")
			try:
				items = material_requests[request_type][company]
				if not items:
					continue

				mr = frappe.new_doc("Material Request")
				mr.update(
					{
						"company": company,
						"auto_created_via_reorder": 1,
						"transaction_date": nowdate(),
						"material_request_type": "Material Transfer"
						if request_type == "Transfer"
						else request_type,
					}
				)

				conversion_factors = (
					get_purchase_conversion_factors(items) if request_type == "Purchase" else {}
				)
				for d in items:
					d = frappe._dict(d)
					item = d.get("item_details")
					uom = item.stock_uom
					conversion_factor = 1.0

					if request_type == "Purchase":
						uom = item.purchase_uom or item.stock_uom
						if uom != item.stock_uom:
							conversion_factor = conversion_factors.get((item.name, uom)) or 1.0

					must_be_whole_number = frappe.db.get_value("UOM", uom, "must_be_whole_number", cache=True)
					qty = d.reorder_qty / conversion_factor
					if must_be_whole_number:
						qty = ceil(qty)

					mr.append(
						"items",
						{
							"doctype": "Material Request Item",
							"item_code": d.item_code,
							"schedule_date": add_days(nowdate(), cint(item.lead_time_days)),
							"qty": qty,
							"conversion_factor": conversion_factor,
							"uom": uom,
							"stock_uom": item.stock_uom,
							"warehouse": d.warehouse,
							"item_name": item.item_name,
							"description": item.description,
							"item_group": item.item_group,
							"brand": item.brand,
							"reorder_qty": d.original_reorder_qty,
							"projected_on_hand": d.projected_on_hand,
							"reorder_level": d.reorder_level,
						},
					)

				schedule_dates = [d.schedule_date for d in mr.items]
				mr.schedule_date = max(schedule_dates or [nowdate()])
				mr.flags.ignore_mandatory = True
				mr.insert()
				mr.submit()
				mr_list.append(mr)

				company_wise_mr.setdefault(company, []).append(mr)

			except Exception as exception:
				frappe.db.rollback(save_point="reorder_mr")
				exceptions_list.append(exception)
				frappe.log_error(title="Unable to create material request")

	if company_wise_mr:
		if getattr(frappe.local, "reorder_email_notify", None) is None:
			frappe.local.reorder_email_notify = cint(
				frappe.db.get_single_value("Stock Settings", "reorder_email_notify")
			)

		if frappe.local.reorder_email_notify:
			send_email_notification(company_wise_mr)

	if exceptions_list:
		notify_errors(exceptions_list)

	return mr_list


def send_email_notification(company_wise_mr):
	"""Notify user about auto creation of indent"""

	for company, mr_list in company_wise_mr.items():
		email_list = get_email_list(company)

		if not email_list:
			continue

		msg = frappe.render_template("templates/emails/reorder_item.html", {"mr_list": mr_list})

		frappe.sendmail(recipients=email_list, subject=_("Auto Material Requests Generated"), message=msg)


def get_email_list(company):
	users = get_comapny_wise_users(company)
	user_table = frappe.qb.DocType("User")
	role_table = frappe.qb.DocType("Has Role")

	query = (
		frappe.qb.from_(user_table)
		.inner_join(role_table)
		.on(user_table.name == role_table.parent)
		.select(user_table.email)
		.where(
			(role_table.role.isin(["Purchase Manager", "Stock Manager"]))
			& (user_table.name.notin(["Administrator", "All", "Guest"]))
			& (user_table.enabled == 1)
			& (user_table.docstatus < 2)
		)
	)

	if users:
		query = query.where(user_table.name.isin(users))
	elif restricted_users := get_company_restricted_users(company):
		query = query.where(user_table.name.notin(restricted_users))

	emails = query.run(as_dict=True)

	return list(set([email.email for email in emails]))


def get_comapny_wise_users(company):
	# single company: no explicit permission needed, everyone has access
	if frappe.db.count("Company") == 1:
		return []

	permissions = frappe.get_all(
		"User Permission",
		filters={"allow": "Company", "for_value": ("in", [company, *get_ancestors_of("Company", company)])},
		or_filters={"apply_to_all_doctypes": 1, "applicable_for": "Material Request"},
		fields=["user", "for_value", "hide_descendants"],
	)
	return list({d.user for d in permissions if d.for_value == company or not d.hide_descendants})


def get_company_restricted_users(company):
	if frappe.db.count("Company") == 1:
		return []

	permissions = frappe.get_all(
		"User Permission",
		filters={"allow": "Company"},
		or_filters={"apply_to_all_doctypes": 1, "applicable_for": "Material Request"},
		fields=["user", "for_value", "hide_descendants"],
	)
	ancestors = set(get_ancestors_of("Company", company))
	allowed_users = {
		d.user
		for d in permissions
		if d.for_value == company or (d.for_value in ancestors and not d.hide_descendants)
	}
	return list({d.user for d in permissions} - allowed_users)


def notify_errors(exceptions_list):
	subject = _("[Important] [ERPNext] Auto Reorder Errors")
	content = (
		_("Dear System Manager,")
		+ "<br>"
		+ _(
			"An error occurred for certain Items while creating Material Requests based on Re-order level. Please rectify these issues :"
		)
		+ "<br>"
	)

	for exception in exceptions_list:
		try:
			error_message = f"<div class='small text-muted'>{escape_html(str(exception))}</div><br>"
			content += error_message
		except Exception:
			frappe.log_error(title="Failed to format auto reorder exception", message=frappe.get_traceback())

	content += _("Regards,") + "<br>" + _("Administrator")

	from frappe.email import sendmail_to_system_managers

	sendmail_to_system_managers(subject, content)
