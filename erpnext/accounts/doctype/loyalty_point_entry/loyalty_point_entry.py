# Copyright (c) 2018, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt


import frappe
from frappe import _
from frappe.model.document import Document
from frappe.utils import flt, get_link_to_form, now, today

exclude_from_linked_with = True

NO_EXPIRY_DATE = "9999-12-31"

# Only these rows count towards the spend that decides a customer's tier.
SPEND_ENTRY_TYPES = ("Earn", "Earn Reversal")

# Fields a reverse row takes from the row it cancels, with the opposite sign.
SIGNED_FIELDS = ("loyalty_points", "purchase_amount", "amount")

# Fields a reverse row takes from the row it cancels, unchanged.
COPIED_FIELDS = (
	"company",
	"customer",
	"loyalty_program",
	"loyalty_program_tier",
	"entry_type",
	"voucher_type",
	"voucher_no",
	"redeem_against",
	"earn_rate",
	"expiry_date",
	"posting_date",
	"discretionary_reason",
)


class LoyaltyPointEntry(Document):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		amount: DF.Currency
		company: DF.Link
		customer: DF.Link
		discretionary_reason: DF.Data | None
		earn_rate: DF.Float
		entry_type: DF.Literal[
			"", "Earn", "Redeem", "Earn Reversal", "Redeem Reversal", "Adjustment", "Opening", "Expiry"
		]
		expiry_date: DF.Date
		is_cancelled: DF.Check
		loyalty_points: DF.Int
		loyalty_program: DF.Link
		loyalty_program_tier: DF.Data | None
		posting_date: DF.Date
		purchase_amount: DF.Currency
		redeem_against: DF.Link | None
		remarks: DF.Text | None
		voucher_no: DF.DynamicLink | None
		voucher_type: DF.Link | None
	# end: auto-generated types

	def validate(self):
		if not self.entry_type:
			self.entry_type = self.get_default_entry_type()

		if self.entry_type not in SPEND_ENTRY_TYPES:
			self.purchase_amount = 0

	def get_default_entry_type(self):
		if self.redeem_against:
			return "Redeem"

		return "Earn" if self.voucher_no else "Adjustment"


def make_entry(args: dict) -> LoyaltyPointEntry:
	"""Submit one points row. Like GL Entry, a row is never changed or deleted later."""
	entry = frappe.new_doc("Loyalty Point Entry")
	entry.update(args)
	entry.flags.ignore_permissions = True
	if entry.is_cancelled:
		entry.flags.ignore_links = True
	entry.submit()
	return entry


def make_reverse_loyalty_point_entries(voucher_type: str, voucher_no: str) -> int:
	"""Flag the voucher's rows as cancelled, add flagged mirror rows, and return the number of rows cancelled."""
	entries = get_live_entries(voucher_type, voucher_no)
	if not entries:
		return 0

	set_as_cancel(voucher_type, voucher_no)
	for entry in entries:
		make_entry(get_reverse_entry(entry))

	return len(entries)


def validate_lots_not_used(voucher_type: str, voucher_no: str) -> None:
	lots = frappe.get_all(
		"Loyalty Point Entry",
		filters={
			"voucher_type": voucher_type,
			"voucher_no": voucher_no,
			"loyalty_points": (">", 0),
			"redeem_against": ("is", "not set"),
			"is_cancelled": 0,
		},
		pluck="name",
	)
	if not lots:
		return

	used = frappe.get_all(
		"Loyalty Point Entry",
		filters={"redeem_against": ("in", lots), "is_cancelled": 0},
		fields=["voucher_type", "voucher_no", "loyalty_points"],
	)
	# the voucher's own rows are cancelled with it
	used = [row for row in used if (row.voucher_type, row.voucher_no) != (voucher_type, voucher_no)]
	# points that a return gave back are not in use
	if sum(row.loyalty_points for row in used) >= 0:
		return

	used_by = sorted({(row.voucher_type, row.voucher_no) for row in used if row.loyalty_points < 0})
	frappe.throw(
		_(
			"{0} cannot be cancelled since a part of its Loyalty Points has been redeemed. First cancel {1}."
		).format(_(voucher_type), ", ".join(get_link_to_form(*voucher) for voucher in used_by))
	)


def set_as_cancel(voucher_type: str, voucher_no: str) -> None:
	lpe = frappe.qb.DocType("Loyalty Point Entry")
	(
		frappe.qb.update(lpe)
		.set(lpe.is_cancelled, 1)
		.set(lpe.modified, now())
		.set(lpe.modified_by, frappe.session.user)
		.where((lpe.voucher_type == voucher_type) & (lpe.voucher_no == voucher_no) & (lpe.is_cancelled == 0))
	).run()


def get_live_entries(voucher_type: str, voucher_no: str) -> list[dict]:
	lpe = frappe.qb.DocType("Loyalty Point Entry")
	return (
		frappe.qb.from_(lpe)
		.select("*")
		.where((lpe.voucher_type == voucher_type) & (lpe.voucher_no == voucher_no) & (lpe.is_cancelled == 0))
		.for_update()
	).run(as_dict=True)


def get_reverse_entry(entry: dict) -> dict:
	values = {field: entry[field] for field in COPIED_FIELDS}
	values.update({field: -1 * (entry[field] or 0) for field in SIGNED_FIELDS})
	values["remarks"] = f"On cancellation of {entry.voucher_no}"
	values["is_cancelled"] = 1
	return values


def get_open_lots(customer, loyalty_program, company, date=None) -> list[dict]:
	redeemed = get_redemption_details(customer, loyalty_program, company)
	lots = get_loyalty_point_entries(customer, loyalty_program, company, date)
	for lot in lots:
		# redeemed points are stored as negative numbers
		lot.available_points = lot.loyalty_points + flt(redeemed.get(lot.name))

	return [lot for lot in lots if lot.available_points > 0]


def get_loyalty_point_entries(customer, loyalty_program, company, expiry_date=None):
	if not expiry_date:
		expiry_date = today()

	# a locking read: a second redemption waits for the first, then sees its rows
	return frappe.qb.get_query(
		"Loyalty Point Entry",
		filters={
			"customer": customer,
			"loyalty_program": loyalty_program,
			"posting_date": ["<=", expiry_date],
			"expiry_date": [">=", expiry_date],
			"loyalty_points": [">", 0],
			# a lot is a row that no other row is written against
			"redeem_against": ["is", "not set"],
			"company": company,
			"is_cancelled": 0,
		},
		fields=[
			"name",
			"loyalty_points",
			"expiry_date",
			"loyalty_program_tier",
			"voucher_type",
			"voucher_no",
		],
		order_by="expiry_date asc",
		for_update=True,
	).run(as_dict=True)


def get_redemption_details(customer, loyalty_program, company):
	rows = frappe.qb.get_query(
		"Loyalty Point Entry",
		filters={
			"customer": customer,
			"loyalty_program": loyalty_program,
			"redeem_against": ["is", "set"],
			"company": company,
			"is_cancelled": 0,
		},
		fields=["redeem_against", "loyalty_points"],
		for_update=True,
	).run(as_dict=True)

	# summed here, because PostgreSQL cannot lock the rows of a grouped query
	redeemed = frappe._dict()
	for row in rows:
		redeemed[row.redeem_against] = redeemed.get(row.redeem_against, 0) + row.loyalty_points

	return redeemed
