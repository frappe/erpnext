# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and Contributors
# License: GNU General Public License v3. See license.txt

"""Collects the documents linked to a transaction, upstream and downstream, as a graph."""

from collections import defaultdict
from dataclasses import dataclass

import frappe
from frappe import _
from frappe.utils import getdate

import erpnext

MAX_DOCUMENTS = 100
MAX_LINKS_PER_QUERY = 1000


@dataclass(frozen=True)
class Stage:
	"""A doctype shown on the map, and the fields its card is filled from."""

	date: str
	party: str | None = None
	amount: str | None = None
	currency: str | None = None  # falls back to the company currency
	status: str | None = "status"  # falls back to the docstatus
	has_returns: bool = False
	delivery_date: str | None = None  # an undelivered document is overdue after this date

	@property
	def fields(self) -> list[str]:
		optional = [self.party, self.amount, self.currency, self.status, self.delivery_date]
		optional.append("is_return" if self.has_returns else None)
		return ["name", "docstatus", "company", self.date, *filter(None, optional)]


@dataclass(frozen=True)
class Link:
	"""`target` was made from `source`, and stores the reference to it in `fieldname`."""

	source: str
	target: str
	fieldname: str
	table: str | None = None
	type_field: str | None = None  # set when `fieldname` is a Dynamic Link


# Ordered left to right, as displayed.
STAGES = {
	"Quotation": Stage("transaction_date", "customer_name", "grand_total", "currency"),
	"Sales Order": Stage(
		"transaction_date", "customer_name", "grand_total", "currency", delivery_date="delivery_date"
	),
	"Material Request": Stage("transaction_date", "material_request_type"),
	"Request for Quotation": Stage("transaction_date"),
	"Supplier Quotation": Stage("transaction_date", "supplier_name", "grand_total", "currency"),
	"Purchase Order": Stage("transaction_date", "supplier_name", "grand_total", "currency"),
	"Purchase Receipt": Stage("posting_date", "supplier_name", "grand_total", "currency", has_returns=True),
	"Purchase Invoice": Stage("posting_date", "supplier_name", "grand_total", "currency", has_returns=True),
	"Pick List": Stage("creation", "customer_name"),
	"Stock Entry": Stage("posting_date", "stock_entry_type", "total_amount", status=None),
	"Delivery Note": Stage("posting_date", "customer_name", "grand_total", "currency", has_returns=True),
	"Sales Invoice": Stage("posting_date", "customer_name", "grand_total", "currency", has_returns=True),
	"Payment Request": Stage("transaction_date", "party_name", "grand_total", "currency"),
	"Payment Entry": Stage("posting_date", "party_name", "paid_amount", "paid_from_account_currency"),
	"Journal Entry": Stage("posting_date", "title", "total_debit", status=None),
}

# One payment can settle many unrelated orders, so the map does not continue through
# payments unless it was opened from one.
PAYMENT_DOCTYPES = ("Payment Entry", "Journal Entry")

PAYABLE_DOCTYPES = ("Sales Order", "Sales Invoice", "Purchase Order", "Purchase Invoice")

LINKS = (
	Link("Supplier Quotation", "Quotation", "supplier_quotation"),
	Link("Quotation", "Sales Order", "prevdoc_docname", "Sales Order Item"),
	Link("Sales Order", "Material Request", "sales_order", "Material Request Item"),
	Link("Material Request", "Request for Quotation", "material_request", "Request for Quotation Item"),
	Link("Material Request", "Supplier Quotation", "material_request", "Supplier Quotation Item"),
	Link("Request for Quotation", "Supplier Quotation", "request_for_quotation", "Supplier Quotation Item"),
	Link("Sales Order", "Purchase Order", "sales_order", "Purchase Order Item"),
	Link("Material Request", "Purchase Order", "material_request", "Purchase Order Item"),
	Link("Supplier Quotation", "Purchase Order", "supplier_quotation", "Purchase Order Item"),
	Link("Material Request", "Purchase Receipt", "material_request", "Purchase Receipt Item"),
	Link("Purchase Order", "Purchase Receipt", "purchase_order", "Purchase Receipt Item"),
	Link("Purchase Invoice", "Purchase Receipt", "purchase_invoice", "Purchase Receipt Item"),
	Link("Purchase Receipt", "Purchase Receipt", "return_against"),
	Link("Purchase Order", "Purchase Invoice", "purchase_order", "Purchase Invoice Item"),
	Link("Purchase Receipt", "Purchase Invoice", "purchase_receipt", "Purchase Invoice Item"),
	Link("Purchase Invoice", "Purchase Invoice", "return_against"),
	Link("Sales Order", "Pick List", "sales_order", "Pick List Item"),
	Link("Material Request", "Pick List", "material_request", "Pick List Item"),
	Link("Material Request", "Stock Entry", "material_request", "Stock Entry Detail"),
	Link("Purchase Receipt", "Stock Entry", "reference_purchase_receipt", "Stock Entry Detail"),
	Link("Pick List", "Stock Entry", "pick_list"),
	Link("Stock Entry", "Stock Entry", "outgoing_stock_entry"),
	Link("Sales Order", "Delivery Note", "against_sales_order", "Delivery Note Item"),
	Link("Pick List", "Delivery Note", "against_pick_list", "Delivery Note Item"),
	Link("Sales Invoice", "Delivery Note", "against_sales_invoice", "Delivery Note Item"),
	Link("Delivery Note", "Delivery Note", "return_against"),
	Link("Sales Order", "Sales Invoice", "sales_order", "Sales Invoice Item"),
	Link("Delivery Note", "Sales Invoice", "delivery_note", "Sales Invoice Item"),
	Link("Pick List", "Sales Invoice", "against_pick_list", "Sales Invoice Item"),
	Link("Sales Invoice", "Sales Invoice", "return_against"),
	Link("Payment Request", "Payment Entry", "payment_request", "Payment Entry Reference"),
	*(
		link
		for source in PAYABLE_DOCTYPES
		for link in (
			Link(source, "Payment Request", "reference_name", type_field="reference_doctype"),
			Link(
				source,
				"Payment Entry",
				"reference_name",
				"Payment Entry Reference",
				type_field="reference_doctype",
			),
			Link(
				source,
				"Journal Entry",
				"reference_name",
				"Journal Entry Account",
				type_field="reference_type",
			),
		)
	),
)

# (doctype, name)
DocKey = tuple[str, str]


@frappe.whitelist(methods=["GET"])
def get_relationship_map(doctype: str, name: str, include_cancelled: bool = False) -> dict:
	"""Return the documents linked to `name`, as stages, documents and links between them.

	Documents the user cannot read are left out, along with anything reachable only through them.
	"""
	if doctype not in STAGES:
		frappe.throw(_("Relationship Map is not available for {0}").format(_(doctype)))

	frappe.has_permission(doctype, doc=name, throw=True)
	return RelationshipMap(doctype, name, include_cancelled).build()


class RelationshipMap:
	def __init__(self, doctype: str, name: str, include_cancelled: bool = False):
		self.origin: DocKey = (doctype, name)
		self.include_cancelled = include_cancelled
		self.documents: dict[DocKey, dict] = {}
		self.links: set[tuple[DocKey, DocKey]] = set()
		self.truncated = False

	def build(self) -> dict:
		self.collect()

		documents = sorted(self.documents.values(), key=get_display_order)
		position = {(doc["doctype"], doc["name"]): index for index, doc in enumerate(documents)}
		links = remove_implied_links(
			[
				(position[source], position[target])
				for source, target in self.links
				if source in position and target in position
			],
			keep={index for key, index in position.items() if key[0] in PAYMENT_DOCTYPES},
		)

		return {
			"origin": position[self.origin],
			"stages": get_stages(documents),
			"documents": documents,
			"links": links,
			"truncated": self.truncated,
		}

	def collect(self):
		"""Walk outwards from the origin, so that the nearest documents win if the limit is hit."""
		frontier = self.add_documents({self.origin})
		while frontier:
			links = self.get_links(frontier)
			self.links |= links
			found = {key for link in links for key in link} - self.documents.keys()
			frontier = {key for key in self.add_documents(found) if key[0] not in PAYMENT_DOCTYPES}

	def add_documents(self, keys: set[DocKey]) -> set[DocKey]:
		names_by_doctype = defaultdict(list)
		for doctype, name in keys:
			names_by_doctype[doctype].append(name)

		added = set()
		for doctype in STAGES:
			if not (names := names_by_doctype.get(doctype)):
				continue

			for document in self.get_documents(doctype, names):
				if len(self.documents) >= MAX_DOCUMENTS:
					self.truncated = True
					return added

				key = (doctype, document["name"])
				self.documents[key] = document
				added.add(key)
		return added

	def get_documents(self, doctype: str, names: list[str]) -> list[dict]:
		if not frappe.has_permission(doctype, "read"):
			return []

		stage = STAGES[doctype]
		filters = {"name": ("in", names)}
		# the origin is fetched first, and is shown even if it is cancelled
		if self.documents and not self.include_cancelled:
			filters["docstatus"] = ("<", 2)

		rows = frappe.get_list(
			doctype,
			filters=filters,
			fields=stage.fields,
			order_by=f"{stage.date} asc, name asc",
			limit=MAX_DOCUMENTS + 1,
		)
		return [get_document(doctype, stage, row) for row in rows]

	def get_links(self, keys: set[DocKey]) -> set[tuple[DocKey, DocKey]]:
		names = defaultdict(list)
		for doctype, name in keys:
			names[doctype].append(name)

		found = set()
		for link in LINKS:
			if link.source in names:
				found |= self.query_links(link, source_names=names[link.source])
			if link.target in names:
				found |= self.query_links(link, target_names=names[link.target])
		return found

	def query_links(
		self, link: Link, source_names: list[str] | None = None, target_names: list[str] | None = None
	) -> set[tuple[DocKey, DocKey]]:
		table = frappe.qb.DocType(link.table or link.target)
		source = table[link.fieldname]
		target = table.parent if link.table else table.name

		query = frappe.qb.from_(table).select(source, target).distinct().limit(MAX_LINKS_PER_QUERY)
		if source_names:
			query = query.where(source.isin(source_names))
		else:
			query = query.where(target.isin(target_names) & source.isnotnull() & (source != ""))
		if link.table:
			query = query.where(table.parenttype == link.target)
		if link.type_field:
			query = query.where(table[link.type_field] == link.source)
		if source_names and not self.include_cancelled:
			query = query.where(table.docstatus < 2)

		rows = query.run()
		if len(rows) == MAX_LINKS_PER_QUERY:
			self.truncated = True
		return {((link.source, row[0]), (link.target, row[1])) for row in rows}


def get_document(doctype: str, stage: Stage, row: dict) -> dict:
	# fields hidden from the user by permission level are missing from the row
	currency = row.get(stage.currency) if stage.currency else None
	if stage.amount and not currency and row.get("company"):
		currency = erpnext.get_company_currency(row.company)

	return {
		"doctype": doctype,
		"name": row.name,
		"docstatus": row.docstatus,
		"is_return": bool(row.get("is_return")),
		"date": row.get(stage.date),
		"party": row.get(stage.party) if stage.party else None,
		"amount": row.get(stage.amount) if stage.amount else None,
		"currency": currency,
		"status": get_status(stage, row),
	}


def get_status(stage: Stage, row: dict) -> str:
	if row.docstatus != 1 or not stage.status or not row.get(stage.status):
		return ("Draft", "Submitted", "Cancelled")[row.docstatus]

	status = row.get(stage.status)
	delivery_date = row.get(stage.delivery_date) if stage.delivery_date else None
	# not stored in the status, but shown like this on the form and in the list
	if delivery_date and status.startswith("To Deliver") and getdate(delivery_date) < getdate():
		return "Overdue"
	return status


def get_display_order(document: dict) -> tuple:
	return (
		list(STAGES).index(document["doctype"]),
		document["is_return"],
		str(document["date"] or ""),
		document["name"],
	)


def get_stages(documents: list[dict]) -> list[dict]:
	"""Stages that have documents. Returns get their own, next to the documents they reverse."""
	return_labels = {
		"Purchase Receipt": _("Purchase Return"),
		"Purchase Invoice": _("Debit Note"),
		"Delivery Note": _("Sales Return"),
		"Sales Invoice": _("Credit Note"),
	}
	keys = dict.fromkeys((doc["doctype"], doc["is_return"]) for doc in documents)
	return [
		{
			"doctype": doctype,
			"is_return": is_return,
			"label": return_labels[doctype] if is_return else _(doctype),
		}
		for doctype, is_return in keys
	]


def remove_implied_links(links: list[tuple[int, int]], keep: set[int]) -> list[tuple[int, int]]:
	"""Drop links that a longer path already shows: an invoice made from a delivery note also
	refers to the sales order. Links to the targets in `keep` are never dropped.
	"""
	targets = defaultdict(set)
	for source, target in links:
		targets[source].add(target)

	# longest first, so that a shortcut is not kept alive by another shortcut
	for source, target in sorted(links, key=lambda link: (-abs(link[1] - link[0]), link)):
		if target in keep:
			continue
		targets[source].discard(target)
		if not is_reachable(targets, source, target):
			targets[source].add(target)

	return sorted((source, target) for source in targets for target in targets[source])


def is_reachable(targets: dict[int, set[int]], source: int, target: int) -> bool:
	visited, pending = {source}, [source]
	while pending:
		for neighbour in targets.get(pending.pop(), ()):
			if neighbour == target:
				return True
			if neighbour not in visited:
				visited.add(neighbour)
				pending.append(neighbour)
	return False
