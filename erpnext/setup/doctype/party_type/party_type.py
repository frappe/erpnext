# Copyright (c) 2015, Frappe Technologies and contributors
# For license information, please see license.txt


import frappe
from frappe import _
from frappe.model.document import Document
from frappe.query_builder import DocType


class PartyType(Document):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		account_type: DF.Literal["Payable", "Receivable"]
		party_type: DF.Link
	# end: auto-generated types

	def validate(self):
		if not self.is_new() and self.has_value_changed("account_type"):
			if frappe.db.exists("GL Entry", {"party_type": self.name}):
				frappe.throw(
					_("Cannot change Account Type for {0} after ledger entries exist").format(self.name)
				)


@frappe.whitelist()
@frappe.validate_and_sanitize_search_inputs
def get_party_type(doctype: str, txt: str, searchfield: str, start: int, page_len: int, filters: dict):
	PartyType = DocType("Party Type")
	get_party_type_query = frappe.qb.from_(PartyType).select(PartyType.name).orderby(PartyType.name)

	condition_list = []

	account = filters.get("account") if filters else None
	if account:
		ptype = "select" if frappe.only_has_select_perm("Account") else "read"
		if not isinstance(account, str) or not frappe.has_permission("Account", ptype, doc=account):
			return []

		account_type = frappe.db.get_value("Account", account, "account_type")
		if account_type in ["Receivable", "Payable"]:
			# Include Employee regardless of its configured account_type, but still respect the text filter
			condition_list.append((PartyType.account_type == account_type) | (PartyType.name == "Employee"))
		elif account_type:
			condition_list.append(PartyType.account_type == account_type)
		# an account without an Account Type can take any party type, as Journal Entry allows it

	for condition in condition_list:
		get_party_type_query = get_party_type_query.where(condition)

	if frappe.local.lang == "en":
		get_party_type_query = get_party_type_query.where(getattr(PartyType, searchfield).like(f"%{txt}%"))
		get_party_type_query = get_party_type_query.limit(page_len)
		get_party_type_query = get_party_type_query.offset(start)

		result = get_party_type_query.run()
	else:
		result = get_party_type_query.run()
		test_str = txt.lower()
		result = [row for row in result if test_str in frappe._(row[0]).lower()]
		result = result[start : start + page_len]

	return result or []
