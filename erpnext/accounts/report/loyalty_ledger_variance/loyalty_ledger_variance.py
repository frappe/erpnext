# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt

from functools import cached_property

import frappe
from frappe import _
from frappe.query_builder import Case
from frappe.query_builder.functions import Abs, Sum
from frappe.utils import cint, flt, get_link_to_form, getdate, today

from erpnext.accounts.doctype.loyalty_point_entry.loyalty_point_entry import get_expiry_date
from erpnext.accounts.doctype.loyalty_program.loyalty_program import get_tier, get_whole_points
from erpnext.accounts.doctype.sales_invoice.services.loyalty import get_spend


def execute(filters=None):
	filters = frappe._dict(filters or {})
	if not (filters.company and filters.from_date and filters.to_date):
		frappe.throw(_("Please select a Company, From Date and To Date."))

	return get_columns(), get_rows(filters)


def get_rows(filters):
	rows = InvoicePoints("Sales Invoice", filters).get_differences()
	rows += InvoicePoints("POS Invoice", filters).get_differences()
	return sorted(rows, key=lambda row: (row.posting_date, row.voucher_no))


class InvoicePoints:
	"""Compare the points of each invoice, calculated from the invoice and its returns, with its ledger rows."""

	def __init__(self, doctype, filters):
		self.doctype = doctype
		self.filters = filters
		self.table = frappe.qb.DocType(doctype)

	def get_differences(self) -> list[dict]:
		invoices = self.get_invoice_query("*").run(as_dict=True)
		if not invoices:
			return []

		self.returned_amounts = self.get_returned_amounts()
		self.entries = self.get_entries()
		self.corrected_points = self.get_corrected_points()

		rows = [self.get_row(invoice) for invoice in invoices]
		return [row for row in rows if row.difference and abs(row.difference) > row.tolerance]

	def get_invoice_query(self, *columns):
		invoice = self.table
		query = (
			frappe.qb.from_(invoice)
			.select(*columns)
			.where(
				(invoice.company == self.filters.company)
				& invoice.posting_date.between(self.filters.from_date, self.filters.to_date)
				& (invoice.docstatus == 1)
				& (invoice.is_return == 0)
				& invoice.loyalty_program.isnotnull()
				& (invoice.loyalty_program != "")
			)
		)
		if self.doctype == "Sales Invoice":
			# its points are on the POS Invoices
			query = query.where(invoice.is_consolidated == 0)

		for field in ("customer", "loyalty_program"):
			if self.filters.get(field):
				query = query.where(invoice[field] == self.filters.get(field))

		return query

	def get_returned_amounts(self) -> dict[str, float]:
		credit_note = frappe.qb.DocType(self.doctype).as_("credit_note")
		return dict(
			frappe.qb.from_(credit_note)
			.select(credit_note.return_against, Sum(Abs(credit_note.grand_total)))
			.where(
				(credit_note.docstatus == 1)
				& (credit_note.is_return == 1)
				& credit_note.return_against.isin(self.get_invoice_query(self.table.name))
			)
			.groupby(credit_note.return_against)
			.run()
		)

	def get_entries(self) -> dict[str, list]:
		"""Return the ledger rows of each invoice, together with the rows of its returns."""
		entry = frappe.qb.DocType("Loyalty Point Entry")
		voucher = frappe.qb.DocType(self.doctype).as_("voucher")
		invoice = Case().when(voucher.is_return == 1, voucher.return_against).else_(voucher.name)
		rows = (
			frappe.qb.from_(entry)
			.inner_join(voucher)
			.on(voucher.name == entry.voucher_no)
			.select(
				invoice.as_("invoice"),
				entry.entry_type,
				entry.loyalty_points,
				entry.loyalty_program_tier,
				entry.earn_rate,
				entry.expiry_date,
			)
			.where(
				(entry.voucher_type == self.doctype)
				& (entry.is_cancelled == 0)
				& (entry.entry_type != "Expiry")
				& invoice.isin(self.get_invoice_query(self.table.name))
			)
		).run(as_dict=True)

		entries = {}
		for row in rows:
			entries.setdefault(row.invoice, []).append(row)

		return entries

	def get_corrected_points(self) -> dict[str, int]:
		item = frappe.qb.DocType("Loyalty Point Adjustment Item")
		return dict(
			frappe.qb.from_(item)
			.select(item.against_voucher, Sum(item.loyalty_points))
			.where(
				(item.docstatus == 1)
				& (item.against_voucher_type == self.doctype)
				& item.against_voucher.isin(self.get_invoice_query(self.table.name))
			)
			.groupby(item.against_voucher)
			.run()
		)

	def get_row(self, invoice) -> dict:
		entries = self.entries.get(invoice.name, [])
		ledger_earned = sum(d.loyalty_points for d in entries if d.entry_type in ("Earn", "Earn Reversal"))
		ledger_redeemed = -sum(
			d.loyalty_points for d in entries if d.entry_type in ("Redeem", "Redeem Reversal")
		)
		earn_entry = next((d for d in entries if d.entry_type == "Earn"), None)
		program = frappe.get_cached_doc("Loyalty Program", invoice.loyalty_program)
		expiry_date = getdate(
			earn_entry.expiry_date
			if earn_entry
			else get_expiry_date(invoice.posting_date, program.expiry_duration)
		)

		returned_amount = flt(self.returned_amounts.get(invoice.name))
		total = flt(invoice.grand_total)
		returned_share = min(returned_amount / total, 1) if total > 0 else 0

		# nobody can use expired points, so a difference in them needs no correction
		earned = ledger_earned
		if expiry_date >= getdate(today()):
			earned = self.get_points_left(
				self.get_earned_points(invoice, program, earn_entry), returned_share
			)

		redeemed = self.get_points_left(
			cint(invoice.loyalty_points) if invoice.redeem_loyalty_points else 0, returned_share
		)
		corrected = cint(self.corrected_points.get(invoice.name))
		return frappe._dict(
			posting_date=invoice.posting_date,
			voucher_type=self.doctype,
			voucher_no=invoice.name,
			customer=invoice.customer,
			loyalty_program=invoice.loyalty_program,
			earned=earned,
			ledger_earned=ledger_earned,
			redeemed=redeemed,
			ledger_redeemed=ledger_redeemed,
			corrected=corrected,
			difference=(earned - redeemed) - (ledger_earned - ledger_redeemed) - corrected,
			expiry_date=expiry_date if expiry_date >= getdate(today()) else None,
			# a return rounds the points to whole points
			tolerance=1 if returned_share else 0,
		)

	def get_points_left(self, points: int, returned_share: float) -> int:
		return points - cint(flt(points * returned_share, 0))

	def get_earned_points(self, invoice, program, earn_entry) -> int:
		if not (earn_entry or self.should_earn(invoice, program)):
			return 0

		spend = get_spend(invoice)
		return max(get_whole_points(spend, self.get_earn_rate(invoice, program, earn_entry, spend)), 0)

	def should_earn(self, invoice, program) -> bool:
		return (
			not cint(invoice.get("dont_create_loyalty_points"))
			and invoice.is_opening != "Yes"
			and program.company == invoice.company
			and getdate(program.from_date) <= invoice.posting_date
			and (not program.to_date or getdate(program.to_date) >= invoice.posting_date)
		)

	def get_earn_rate(self, invoice, program, earn_entry, spend) -> float:
		if earn_entry and flt(earn_entry.earn_rate):
			return flt(earn_entry.earn_rate)

		if not program.collection_rules:
			return 1.0

		# older rows have the tier but not its rate
		tier = earn_entry and next(
			(d for d in program.collection_rules if d.tier_name == earn_entry.loyalty_program_tier), None
		)
		if not tier:
			# the ledger row already counts the spend of its own invoice
			spent = self.get_spend_until(invoice) + (0 if earn_entry else spend)
			tier = get_tier(program.collection_rules, spent)

		return flt(tier.collection_factor) or 1.0

	def get_spend_until(self, invoice) -> float:
		return sum(
			row.spend
			for row in self.spend_by_date
			if row.customer == invoice.customer
			and row.loyalty_program == invoice.loyalty_program
			and row.posting_date <= invoice.posting_date
		)

	@cached_property
	def spend_by_date(self) -> list[dict]:
		entry = frappe.qb.DocType("Loyalty Point Entry")
		return (
			frappe.qb.from_(entry)
			.select(
				entry.customer,
				entry.loyalty_program,
				entry.posting_date,
				Sum(entry.purchase_amount).as_("spend"),
			)
			.where(
				(entry.company == self.filters.company)
				& (entry.posting_date <= self.filters.to_date)
				& (entry.is_cancelled == 0)
				& entry.customer.isin(self.get_invoice_query(self.table.customer))
			)
			.groupby(entry.customer, entry.loyalty_program, entry.posting_date)
		).run(as_dict=True)


@frappe.whitelist(methods=["POST"])
def create_loyalty_point_adjustments(filters: str | dict, vouchers: str | list) -> list[str]:
	"""Create one draft Loyalty Point Adjustment for each customer and program, for a user to check and submit."""
	frappe.has_permission("Loyalty Point Adjustment", "create", throw=True)
	filters = frappe._dict(frappe.parse_json(filters))
	selected = {tuple(voucher) for voucher in frappe.parse_json(vouchers)}

	# the differences are calculated again, not taken from the browser
	rows = [d for d in execute(filters)[1] if (d.voucher_type, d.voucher_no) in selected]
	if not rows:
		frappe.throw(_("The selected invoices have no difference in Loyalty Points."))

	validate_no_draft_adjustments(rows)
	accounts = {}
	for row in rows:
		accounts.setdefault((row.customer, row.loyalty_program), []).append(row)

	return [make_adjustment(filters.company, *account, rows) for account, rows in accounts.items()]


def validate_no_draft_adjustments(rows):
	drafts = frappe.get_all(
		"Loyalty Point Adjustment Item",
		filters={"docstatus": 0, "against_voucher": ("in", [row.voucher_no for row in rows])},
		pluck="parent",
		distinct=True,
	)
	if drafts:
		links = ", ".join(get_link_to_form("Loyalty Point Adjustment", name) for name in drafts)
		frappe.throw(
			_("Submit or delete these draft adjustments of the selected invoices first: {0}").format(links)
		)


def make_adjustment(company, customer, loyalty_program, rows) -> str:
	adjustment = frappe.new_doc("Loyalty Point Adjustment")
	adjustment.update(
		{
			"company": company,
			"customer": customer,
			"loyalty_program": loyalty_program,
			"posting_date": today(),
			"points": [
				{
					"loyalty_points": row.difference,
					"expiry_date": row.expiry_date,
					"reason": _("Correction of {0}").format(row.voucher_no),
					"against_voucher_type": row.voucher_type,
					"against_voucher": row.voucher_no,
				}
				for row in rows
			],
		}
	)
	return adjustment.insert().name


def get_columns():
	def column(fieldname, label, fieldtype, width, options=None):
		return {
			"fieldname": fieldname,
			"label": label,
			"fieldtype": fieldtype,
			"options": options,
			"width": width,
		}

	return [
		column("posting_date", _("Posting Date"), "Date", 110),
		column("voucher_type", _("Voucher Type"), "Link", 120, "DocType"),
		column("voucher_no", _("Voucher No"), "Dynamic Link", 180, "voucher_type"),
		column("customer", _("Customer"), "Link", 180, "Customer"),
		column("loyalty_program", _("Loyalty Program"), "Link", 170, "Loyalty Program"),
		column("earned", _("Earned as per Invoice"), "Int", 160),
		column("ledger_earned", _("Earned in Ledger"), "Int", 140),
		column("redeemed", _("Redeemed as per Invoice"), "Int", 180),
		column("ledger_redeemed", _("Redeemed in Ledger"), "Int", 150),
		column("corrected", _("Corrected"), "Int", 100),
		column("difference", _("Difference"), "Int", 100),
	]
