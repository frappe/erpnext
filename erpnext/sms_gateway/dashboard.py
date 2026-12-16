"""Numbers for the SMS Dashboard cards (custom Number Card methods)."""
import frappe
from frappe.utils import add_days, add_months, cint, flt, get_first_day, getdate, nowdate

from erpnext.sms_gateway import gateway

# "Used" = the provider took the message. Queued and Failed ones did not use credit.
USED = ["Sent", "Delivered", "Undelivered", "Unknown"]


def _used(since=None):
	filters = {"status": ["in", USED]}
	if since:
		filters["creation"] = [">=", since]
	return frappe.db.count("SMS List", filters)


def _default_provider():
	provs = gateway._providers_in_order()
	return provs[0] if provs else None


@frappe.whitelist()
def used_today(**kwargs):
	return {"value": _used(getdate(nowdate())), "fieldtype": "Int"}


@frappe.whitelist()
def used_this_month(**kwargs):
	return {"value": _used(get_first_day(nowdate())), "fieldtype": "Int"}


@frappe.whitelist()
def used_total(**kwargs):
	return {"value": _used(), "fieldtype": "Int"}


@frappe.whitelist()
def credit_remaining(**kwargs):
	p = _default_provider()
	bal = flt(frappe.db.get_value("SMS Provider", p.name, "balance")) if p else 0
	return {"value": round(bal), "fieldtype": "Int", "route_options": {}, "route": ["Form", "SMS Provider", p.name] if p else []}


@frappe.whitelist()
def credit_status(**kwargs):
	"""LOW once the default provider is under the low-credit level."""
	p = _default_provider()
	if not p:
		return {"value": "No provider", "fieldtype": "Data"}
	level = flt(gateway.settings().low_credit_level)
	bal = flt(frappe.db.get_value("SMS Provider", p.name, "balance"))
	return {"value": "LOW - top up" if bal < level else "OK", "fieldtype": "Data"}


@frappe.whitelist()
def credit_level(**kwargs):
	return {"value": round(flt(gateway.settings().low_credit_level)), "fieldtype": "Int"}


def _count_between(start, end):
	"""Messages the provider took, created on [start, end)."""
	return cint(frappe.db.sql(
		"select count(*) from `tabSMS List` where status in %s and creation >= %s and creation < %s",
		(USED, start, end),
	)[0][0])


def _pct(now, before):
	"""Whole-number change. 0 when both are 0, None when there was nothing before but there is now."""
	if not before:
		return 0 if not now else None
	return round((now - before) / before * 100)


@frappe.whitelist()
def insights():
	"""Everything the dashboard script adds on top of the number cards: sparkline, comparisons,
	chart headlines and the low-credit flag."""
	today = getdate(nowdate())
	tomorrow = add_days(today, 1)

	spark = [{"d": str(add_days(today, -i)), "n": _count_between(add_days(today, -i), add_days(today, -i + 1))}
		for i in range(13, -1, -1)]

	yesterday = _count_between(add_days(today, -1), today)
	used_today = _count_between(today, tomorrow)

	month_start = get_first_day(today)
	prev_start = add_months(month_start, -1)
	elapsed = (today - month_start).days + 1
	this_month = _count_between(month_start, tomorrow)
	prev_month = _count_between(prev_start, add_days(prev_start, elapsed))

	last30 = _count_between(add_days(today, -29), tomorrow)
	prev30 = _count_between(add_days(today, -59), add_days(today, -29))
	trend = _pct(last30, prev30)

	total = frappe.db.count("SMS List")
	delivered = frappe.db.count("SMS List", {"status": "Delivered"})
	delivered_pct = round(delivered / total * 100) if total else None

	p = _default_provider()
	bal = flt(frappe.db.get_value("SMS Provider", p.name, "balance")) if p else 0
	level = flt(gateway.settings().low_credit_level)

	return {
		"low": bool(p) and bal < level,
		"level": round(level),
		"balance": round(bal),
		"spark": spark,
		"deltas": {
			"Used Today": {"pct": _pct(used_today, yesterday), "now": used_today, "vs": "yesterday"},
			"Used This Month": {"pct": _pct(this_month, prev_month), "now": this_month, "vs": "last month"},
		},
		"charts": {
			"Messages Per Day": {
				"headline": "Sending is steady" if trend in (None, 0) else
					f"Sending is {'up' if trend > 0 else 'down'} {abs(trend)}%",
				"sub": "Last 30 days",
				"last": used_today,
			},
			"Messages By Status": {
				"headline": f"{delivered_pct}% of messages delivered" if delivered_pct is not None else "No messages yet",
				"sub": "All time",
			},
		},
	}
