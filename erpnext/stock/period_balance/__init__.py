import datetime

import frappe
from frappe.query_builder import DatePart
from frappe.query_builder.functions import Extract
from frappe.utils import add_months, cint, get_datetime, get_first_day, getdate


def is_period_balance_maintained():
	return bool(frappe.get_single_value("Stock Reposting Settings", "period_balance_fill_started_on"))


def is_period_balance_used():
	return bool(cint(frappe.get_single_value("Stock Reposting Settings", "use_period_balance")))


def get_period_start(posting_datetime):
	return get_first_day(getdate(posting_datetime))


def get_next_period_start(period_start):
	return add_months(getdate(period_start), 1)


def get_period_datetime(period_start):
	return datetime.datetime.combine(getdate(period_start), datetime.time.min)


def get_month_terms(datetime_field):
	return Extract(DatePart.year, datetime_field), Extract(DatePart.month, datetime_field)


def get_period_start_of_month(year, month):
	return datetime.date(cint(year), cint(month), 1)


def get_range_condition(datetime_field, from_date=None, to_date=None):
	condition = datetime_field.isnotnull()
	if from_date:
		condition &= datetime_field >= get_period_datetime(from_date)
	if to_date:
		condition &= datetime_field < get_period_datetime(to_date)

	return condition


def is_before(entry, other):
	entry_key = (get_datetime(entry.posting_datetime), get_datetime(entry.creation))
	return entry_key < (get_datetime(other.posting_datetime), get_datetime(other.creation))
