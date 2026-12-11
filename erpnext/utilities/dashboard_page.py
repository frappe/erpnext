import frappe
from frappe import _
from frappe.utils import add_days, cint, getdate

from erpnext.accounts.report.trial_balance.trial_balance import validate_company_permission

WEEK_CHOICES = (4, 8, 13)
DAY_CHOICES = (7, 14, 28)


def check_company_access(company: str) -> None:
	if not frappe.db.exists("Company", company):
		frappe.throw(_("Company {0} does not exist").format(company), frappe.DoesNotExistError)
	validate_company_permission(company)


def can_read(*doctypes: str) -> bool:
	return all(frappe.has_permission(doctype, "read") for doctype in doctypes)


def get_choice(value: int | str, choices: tuple[int, ...], label: str) -> int:
	value = cint(value)
	if value not in choices:
		frappe.throw(
			_("{0} must be one of {1}").format(_(label), ", ".join(str(choice) for choice in choices))
		)
	return value


def get_week_ranges(weeks: int) -> list[tuple]:
	today = getdate()
	return [
		(add_days(today, -7 * (weeks - index) + 1), add_days(today, -7 * (weeks - index - 1)))
		for index in range(weeks)
	]


def get_week_index(ranges: list[tuple], date) -> int | None:
	date = getdate(date)
	for index, (start, end) in enumerate(ranges):
		if start <= date <= end:
			return index
	return None


def get_top_rows(rows: list[dict], key: str, value: str, limit: int) -> list[dict]:
	rows = sorted(rows, key=lambda row: row[value], reverse=True)
	top = rows[:limit]
	rest = sum(row[value] for row in rows[limit:])
	if rest:
		top.append({key: _("Others"), value: rest})
	return top
