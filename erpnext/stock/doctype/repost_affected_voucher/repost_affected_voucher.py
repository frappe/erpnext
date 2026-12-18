# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt

import frappe
from frappe.model.document import Document
from frappe.utils import add_days, now
from pypika.terms import PseudoColumn


class RepostAffectedVoucher(Document):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		gl_reposted: DF.Check
		name: DF.Int | None
		repost_item_valuation: DF.Link | None
		voucher_no: DF.DynamicLink | None
		voucher_type: DF.Link | None
	# end: auto-generated types

	@staticmethod
	def clear_old_logs(days=None):
		riv = frappe.qb.DocType("Repost Item Valuation")
		finished_reposts = (
			frappe.qb.from_(riv)
			.select(riv.name)
			.where(
				riv.status.isin(["Completed", "Skipped"]) & (riv.modified < add_days(now(), -(days or 30)))
			)
		)
		table = frappe.qb.DocType("Repost Affected Voucher")
		frappe.qb.from_(table).delete().where(table.repost_item_valuation.isin(finished_reposts)).run()


def on_doctype_update():
	frappe.db.add_unique(
		"Repost Affected Voucher",
		["repost_item_valuation", "voucher_type", "voucher_no"],
		constraint_name="unique_repost_voucher",
	)


def save_affected_vouchers(repost_item_valuation, vouchers):
	next_name, timestamp = get_next_name_term(), now()
	frappe.db.bulk_insert(
		"Repost Affected Voucher",
		["name", "creation", "modified", "repost_item_valuation", "voucher_type", "voucher_no"],
		[
			(next_name, timestamp, timestamp, repost_item_valuation, voucher_type, voucher_no)
			for voucher_type, voucher_no in vouchers
		],
		ignore_duplicates=True,
	)


def get_next_name_term():
	if frappe.db.db_type == "postgres":
		return PseudoColumn("""nextval('"repost_affected_voucher_id_seq"')""")

	return PseudoColumn("nextval(`repost_affected_voucher_id_seq`)")


def get_affected_vouchers(repost_item_valuation):
	table = frappe.qb.DocType("Repost Affected Voucher")
	return set(
		frappe.qb.from_(table)
		.select(table.voucher_type, table.voucher_no)
		.where(table.repost_item_valuation == repost_item_valuation)
		.run()
	)


def delete_affected_vouchers(repost_item_valuation):
	frappe.db.delete("Repost Affected Voucher", {"repost_item_valuation": repost_item_valuation})


def mark_gl_reposted(repost_item_valuation):
	table = frappe.qb.DocType("Repost Affected Voucher")
	(
		frappe.qb.update(table)
		.set(table.gl_reposted, 1)
		.where(table.repost_item_valuation == repost_item_valuation)
		.run()
	)
