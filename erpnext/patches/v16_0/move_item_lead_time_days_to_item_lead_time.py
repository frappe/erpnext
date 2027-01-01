import frappe


def execute():
	if not frappe.db.has_column("Item", "lead_time_days"):
		return

	item = frappe.qb.DocType("Item")
	items = (
		frappe.qb.from_(item)
		.select(item.name, item.item_name, item.stock_uom, item.lead_time_days)
		.where(item.lead_time_days > 0)
	).run(as_dict=True)
	if not items:
		return

	lead_times = {
		row.item_code: row
		for row in frappe.get_all("Item Lead Time", fields=["name", "item_code", "purchase_time"])
	}
	purchase_times = {}
	for row in items:
		lead_time = lead_times.get(row.name)
		if not lead_time:
			create_item_lead_time(row)
		elif not lead_time.purchase_time:
			purchase_times[lead_time.name] = {"purchase_time": row.lead_time_days}

	if purchase_times:
		frappe.db.bulk_update("Item Lead Time", purchase_times, update_modified=False)


def create_item_lead_time(item):
	doc = frappe.new_doc("Item Lead Time")
	doc.update(
		{
			"item_code": item.name,
			"item_name": item.item_name,
			"stock_uom": item.stock_uom,
			"purchase_time": item.lead_time_days,
		}
	)
	doc.set_new_name()
	doc.db_insert()
