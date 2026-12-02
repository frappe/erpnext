# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt

from collections import defaultdict

import frappe
from frappe import _
from frappe.utils import escape_html

BOM_FIELDS = [
	"name",
	"item",
	"item_name",
	"quantity",
	"uom",
	"company",
	"docstatus",
	"is_active",
	"is_default",
	"is_phantom_bom",
	"base_raw_material_cost",
	"base_operating_cost",
	"base_total_cost",
]
BOM_ITEM_FIELDS = [
	"parent",
	"item_code",
	"item_name",
	"bom_no",
	"is_phantom_item",
	"do_not_explode",
	"qty",
	"uom",
	"conversion_factor",
	"stock_qty",
	"stock_uom",
	"base_rate",
	"base_amount",
]
OPERATION_FIELDS = [
	"parent",
	"operation",
	"workstation",
	"time_in_mins",
	"base_hour_rate",
	"base_operating_cost",
]


@frappe.whitelist(methods=["GET"])
def get_bom_tree(bom: str) -> dict:
	"""Every level of `bom`, for the BOM Browser.

	Quantities are per the parent BOM's quantity. Each row has its qty in the row UOM and its
	stock qty in the stock UOM, so the browser can show both.
	"""
	if not frappe.db.exists("BOM", bom):
		frappe.throw(_("BOM {0} not found").format(escape_html(bom)), frappe.DoesNotExistError)

	frappe.has_permission("BOM", "read", bom, throw=True)
	return BOMTree(bom).as_dict()


@frappe.whitelist(methods=["GET"])
def get_boms(txt: str | None = None) -> list[dict]:
	"""Submitted BOMs the user can read, default BOMs first."""
	or_filters = None
	if txt:
		like = f"%{txt}%"
		or_filters = [["name", "like", like], ["item", "like", like], ["item_name", "like", like]]

	return frappe.get_list(
		"BOM",
		fields=[
			"name",
			"item",
			"item_name",
			"quantity",
			"uom",
			"is_active",
			"is_default",
			"base_total_cost",
			"modified",
		],
		filters={"docstatus": 1},
		or_filters=or_filters,
		order_by="is_default desc, modified desc",
		limit=100,
	)


class BOMTree:
	"""Loads a BOM and every BOM below it with one query per level."""

	def __init__(self, bom: str):
		self.root = bom
		self.boms: dict[str, dict] = {}
		self.rows: dict[str, list] = defaultdict(list)
		self.operations: dict[str, list] = defaultdict(list)

	def as_dict(self) -> dict:
		self.load()
		if self.root not in self.boms:
			frappe.throw(
				_("Not permitted to read BOM {0}").format(escape_html(self.root)), frappe.PermissionError
			)

		stock = self.get_stock()
		root = self.boms[self.root]
		root["actual_qty"] = stock.get(root.item, 0) if stock is not None else None

		return {
			"bom": root,
			"currency": frappe.get_cached_value("Company", root.company, "default_currency"),
			"items": self.get_children(self.root, stock, {self.root}),
			"boms": {
				name: {"item_name": bom.item_name, "quantity": bom.quantity, "uom": bom.uom}
				for name, bom in self.boms.items()
			},
			"operations": self.operations,
			"show_stock": stock is not None,
		}

	def load(self):
		pending = {self.root}
		seen = set()
		while pending:
			seen |= pending
			readable = self.load_boms(pending)
			rows = (
				frappe.get_all(
					"BOM Item",
					filters={"parenttype": "BOM", "parent": ["in", readable]},
					fields=BOM_ITEM_FIELDS,
					order_by="parent, idx",
				)
				if readable
				else []
			)
			for row in rows:
				self.rows[row.parent].append(row)
			pending = {row.bom_no for row in rows if row.bom_no} - seen

	def load_boms(self, names: set[str]) -> list[str]:
		"""Loads the BOMs in `names` the user can read. A sub-BOM they cannot read stays closed."""
		for bom in frappe.get_list("BOM", filters={"name": ["in", list(names)]}, fields=BOM_FIELDS):
			self.boms[bom.name] = bom

		readable = [name for name in names if name in self.boms]
		if not readable:
			return readable

		operations = frappe.get_all(
			"BOM Operation",
			filters={"parenttype": "BOM", "parent": ["in", readable]},
			fields=OPERATION_FIELDS,
			order_by="parent, idx",
		)
		for operation in operations:
			self.operations[operation.pop("parent")].append(operation)

		return readable

	def get_children(self, bom: str, stock: dict | None, ancestors: set[str]) -> list[dict]:
		parent = self.boms[bom]
		children = []
		for row in self.rows.get(bom, []):
			node = row.copy()
			node.pop("parent")
			node["parent_bom_qty"] = parent.quantity
			node["parent_bom_uom"] = parent.uom
			node["actual_qty"] = stock.get(row.item_code, 0) if stock is not None else None
			node["children"] = []
			# A recursive BOM fails validation, but the guard keeps a bad row from looping forever.
			if row.bom_no in self.boms and row.bom_no not in ancestors:
				node["children"] = self.get_children(row.bom_no, stock, ancestors | {row.bom_no})
			children.append(node)

		return children

	def get_stock(self) -> dict | None:
		"""Actual qty in the stock UOM, summed over the warehouses of the BOM's company."""
		if not frappe.has_permission("Bin", "read"):
			return None

		item_codes = {row.item_code for rows in self.rows.values() for row in rows}
		item_codes.add(self.boms[self.root].item)

		company = self.boms[self.root].company
		warehouses = frappe.get_all("Warehouse", filters={"company": company, "is_group": 0}, pluck="name")
		if not warehouses:
			return {}

		# ignore_permissions=False, so User Permissions on Warehouse apply to the totals
		query = frappe.qb.get_query(
			"Bin",
			fields=["item_code", {"SUM": "actual_qty", "as": "actual_qty"}],
			filters={"item_code": ["in", list(item_codes)], "warehouse": ["in", warehouses]},
			group_by="item_code",
			ignore_permissions=False,
		)
		return {row.item_code: row.actual_qty for row in query.run(as_dict=True)}
