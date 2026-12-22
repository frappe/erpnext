# Copyright (c) 2018, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt


import frappe
from frappe import _
from frappe.model.document import Document
from frappe.query_builder.functions import Coalesce, Sum
from frappe.utils import add_days, cint, flt, get_link_to_form, now, today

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

	cancel_expiry_entries([entry.redeem_against for entry in entries if entry.redeem_against])
	move_earn_reversals([entry.name for entry in entries if not entry.redeem_against])
	for account in {(entry.customer, entry.loyalty_program, entry.company) for entry in entries}:
		settle_points_debt(*account)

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
		filters={
			"redeem_against": ("in", lots),
			# points that a return took from the lot move to another lot, so they do not hold it
			"entry_type": ("not in", ("Expiry", "Earn Reversal")),
			"is_cancelled": 0,
		},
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


def delete_loyalty_point_entries(voucher_type: str, voucher_no: str) -> None:
	frappe.db.delete("Loyalty Point Entry", {"voucher_type": voucher_type, "voucher_no": voucher_no})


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


def make_expiry_entries() -> None:
	"""Scheduled job. Each lot is its own transaction: its locks end there, and a bad lot stops no other."""
	for lot in get_unused_lots(to_date=add_days(today(), -1)):
		try:
			make_expiry_entry(lot)
		except Exception:
			frappe.db.rollback()
			frappe.log_error(
				title="Loyalty points could not be expired",
				reference_doctype="Loyalty Point Entry",
				reference_name=lot.name,
			)

		frappe.db.commit()  # nosemgrep: a background job, not a request


def make_expiry_entry(lot: dict) -> None:
	# a locking read: a redemption or a second run of the job cannot use these points meanwhile
	rows = get_lot_rows(lot.name)
	points_left = sum(row.loyalty_points for row in rows)
	if points_left <= 0:
		return

	conversion_factor = frappe.db.get_value("Loyalty Program", lot.loyalty_program, "conversion_factor")
	make_entry(
		{
			"company": lot.company,
			"customer": lot.customer,
			"loyalty_program": lot.loyalty_program,
			"loyalty_program_tier": lot.loyalty_program_tier,
			"entry_type": "Expiry",
			"voucher_type": lot.voucher_type,
			"voucher_no": lot.voucher_no,
			"redeem_against": lot.name,
			"loyalty_points": -points_left,
			"amount": flt(-points_left * flt(conversion_factor)),
			"expiry_date": lot.expiry_date,
			# points given back after the expiry date expire on the day they come back
			"posting_date": max(add_days(lot.expiry_date, 1), *(row.posting_date for row in rows)),
		}
	)


def get_lot_rows(lot: str) -> list[dict]:
	lpe = frappe.qb.DocType("Loyalty Point Entry")
	return (
		frappe.qb.from_(lpe)
		.select(lpe.loyalty_points, lpe.posting_date)
		.where(((lpe.name == lot) | (lpe.redeem_against == lot)) & (lpe.is_cancelled == 0))
		.for_update()
	).run(as_dict=True)


def cancel_expiry_entries(lots: list[str]) -> None:
	"""A change to a lot makes its Expiry row wrong, so cancel it and let the daily job write it again."""
	if not lots:
		return

	entries = frappe.get_all(
		"Loyalty Point Entry",
		filters={"redeem_against": ("in", lots), "entry_type": "Expiry", "is_cancelled": 0},
		fields=["*"],
	)
	for entry in entries:
		reverse_entry(entry)


def reverse_entry(entry: dict) -> None:
	frappe.db.set_value("Loyalty Point Entry", entry.name, "is_cancelled", 1)
	make_entry(get_reverse_entry(entry))


def move_earn_reversals(lots: list[str]) -> None:
	"""Returns of other invoices can have taken points from these cancelled lots."""
	if not lots:
		return

	entries = frappe.get_all(
		"Loyalty Point Entry",
		filters={
			"redeem_against": ("in", lots),
			"entry_type": "Earn Reversal",
			"loyalty_points": ("<", 0),
			"is_cancelled": 0,
		},
		fields=["*"],
		order_by="creation",
	)
	for entry in entries:
		repost_earn_reversal(entry)


def settle_points_debt(customer: str, loyalty_program: str, company: str) -> None:
	"""Take the points that a return could not take from the lots that are open now.

	A debt never expires but a lot does, so an open debt would come back when the lot expires."""
	debts = frappe.get_all(
		"Loyalty Point Entry",
		filters={
			"customer": customer,
			"loyalty_program": loyalty_program,
			"company": company,
			"entry_type": "Earn Reversal",
			"redeem_against": ("is", "not set"),
			"loyalty_points": ("<", 0),
			"is_cancelled": 0,
		},
		fields=["*"],
		order_by="creation",
	)
	for debt in debts:
		if not get_open_lots(customer, loyalty_program, company):
			return

		repost_earn_reversal(debt)


def repost_earn_reversal(entry: dict) -> None:
	reverse_entry(entry)
	points = -entry.loyalty_points
	spend = entry.purchase_amount
	for lot, expiry_date, share in split_over_lots(
		entry.customer, entry.loyalty_program, entry.company, points
	):
		make_entry(
			{
				**{field: entry[field] for field in COPIED_FIELDS},
				"redeem_against": lot,
				"expiry_date": expiry_date,
				"loyalty_points": -share,
				"purchase_amount": spend,
				"amount": flt(entry.amount * share / points),
			}
		)
		spend = 0


def split_over_lots(customer, loyalty_program, company, points: int, date=None, exclude=None) -> list[tuple]:
	"""Return (lot, expiry date, points) to take. A lot of None is a debt that never expires."""
	parts = []
	for lot in get_open_lots(customer, loyalty_program, company, date):
		share = cint(min(points, lot.available_points))
		if lot.name != exclude and share > 0:
			parts.append((lot.name, lot.expiry_date, share))
			points -= share

	if points > 0:
		parts.append((None, NO_EXPIRY_DATE, points))

	return parts


def get_expiry_date(posting_date, expiry_duration):
	return add_days(posting_date, expiry_duration) if expiry_duration else NO_EXPIRY_DATE


def get_unused_lots(from_date=None, to_date=None, posted_until=None, **filters) -> list[dict]:
	"""Return lots that expire in the date range and still have points, without locking them."""
	lot = frappe.qb.DocType("Loyalty Point Entry").as_("lot")
	used = frappe.qb.DocType("Loyalty Point Entry").as_("used")
	points_left = lot.loyalty_points + Coalesce(Sum(used.loyalty_points), 0)

	columns = (
		lot.name,
		lot.company,
		lot.customer,
		lot.loyalty_program,
		lot.loyalty_program_tier,
		lot.voucher_type,
		lot.voucher_no,
		lot.expiry_date,
	)

	query = (
		frappe.qb.from_(lot)
		.left_join(used)
		.on((used.redeem_against == lot.name) & (used.is_cancelled == 0))
		.select(*columns, points_left.as_("points_left"))
		.where((lot.loyalty_points > 0) & (Coalesce(lot.redeem_against, "") == "") & (lot.is_cancelled == 0))
		.groupby(*columns, lot.loyalty_points)
		.having(points_left > 0)
		.orderby(lot.expiry_date)
		.orderby(lot.name)
	)
	if from_date:
		query = query.where(lot.expiry_date >= from_date)
	if to_date:
		query = query.where(lot.expiry_date <= to_date)
	if posted_until:
		query = query.where(lot.posting_date <= posted_until)
	for field, value in filters.items():
		if value:
			query = query.where(lot[field] == value)

	return query.run(as_dict=True)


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
