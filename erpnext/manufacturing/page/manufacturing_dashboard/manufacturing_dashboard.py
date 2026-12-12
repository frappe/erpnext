import frappe
from frappe import _
from frappe.query_builder import Case, DocType, Order
from frappe.query_builder.functions import Avg, Count, Date, Sum
from frappe.utils import add_days, flt, getdate, now_datetime

from erpnext.utilities.dashboard_page import (
	WEEK_CHOICES,
	can_read,
	check_company_access,
	get_choice,
	get_week_index,
	get_week_ranges,
)

OPEN_WORK_ORDER_STATUSES = [
	"Not Started",
	"In Process",
	"Stock Reserved",
	"Stock Partially Reserved",
	"Stopped",
]
HOURS_IN_DAY = 24


@frappe.whitelist(methods=["GET"])
def get_dashboard(company: str, weeks: int | str = 13) -> dict:
	check_company_access(company)
	frappe.has_permission("Work Order", "read", throw=True)
	ranges = get_week_ranges(get_choice(weeks, WEEK_CHOICES, "Period"))
	from_date = ranges[0][0]
	job_cards = can_read("Job Card")

	return {
		"currency": frappe.get_cached_value("Company", company, "default_currency"),
		"weeks": get_weekly_output(company, ranges),
		"open_work_orders": get_open_work_orders(company),
		"overdue_work_orders": get_overdue_work_orders(company),
		"process_loss": get_process_loss(company, from_date),
		"workstation_hours": get_workstation_hours(company) if job_cards else None,
		"operation_time": get_operation_time(company, from_date) if job_cards else None,
		"live_job_cards": get_live_job_cards(company) if job_cards else None,
		"downtime": get_downtime(from_date) if can_read("Downtime Entry") else None,
		"quality": get_quality(company, from_date) if can_read("Quality Inspection") else None,
	}


def get_workstation_capacity() -> dict[str, float]:
	working_hour = DocType("Workstation Working Hour")
	rows = (
		frappe.qb.from_(working_hour)
		.select(working_hour.parent, Sum(working_hour.hours))
		.where((working_hour.parenttype == "Workstation") & (working_hour.enabled == 1))
		.groupby(working_hour.parent)
		.run()
	)
	return {workstation: flt(hours) for workstation, hours in rows if flt(hours) > 0}


def get_weekly_output(company: str, ranges: list[tuple]) -> list[dict]:
	weeks = [
		{"week": start, "produced": 0, "produced_qty": 0, "completed": 0, "on_time": 0}
		for start, _end in ranges
	]
	if can_read("Stock Entry"):
		for row in get_production(company, ranges[0][0]):
			add_to_week(weeks, ranges, row.posting_date, produced=row.value, produced_qty=row.qty)

	for row in get_completed_work_orders(company, ranges[0][0]):
		add_to_week(weeks, ranges, row.day, completed=row.completed, on_time=row.on_time)
	return weeks


def add_to_week(weeks: list[dict], ranges: list[tuple], date, **values) -> None:
	index = get_week_index(ranges, date)
	if index is None:
		return
	for key, value in values.items():
		weeks[index][key] += flt(value)


def get_production(company: str, from_date) -> list[dict]:
	entry = DocType("Stock Entry")
	detail = DocType("Stock Entry Detail")
	return (
		frappe.qb.from_(entry)
		.join(detail)
		.on(detail.parent == entry.name)
		.select(entry.posting_date, Sum(detail.amount).as_("value"), Sum(detail.transfer_qty).as_("qty"))
		.where(
			(entry.posting_date >= from_date)
			& (entry.purpose == "Manufacture")
			& (entry.docstatus == 1)
			& (entry.company == company)
			& (detail.is_finished_item == 1)
		)
		.groupby(entry.posting_date)
		.run(as_dict=True)
	)


def get_completed_work_orders(company: str, from_date) -> list[dict]:
	work_order = DocType("Work Order")
	on_time = (
		Case()
		.when(work_order.planned_end_date.isnull(), 1)
		.when(work_order.actual_end_date <= work_order.planned_end_date, 1)
		.else_(0)
	)
	return (
		frappe.qb.from_(work_order)
		.select(
			Date(work_order.actual_end_date).as_("day"),
			Count(work_order.name).as_("completed"),
			Sum(on_time).as_("on_time"),
		)
		.where(
			(work_order.status == "Completed")
			& (work_order.company == company)
			& (work_order.actual_end_date >= from_date)
		)
		.groupby(Date(work_order.actual_end_date))
		.run(as_dict=True)
	)


def get_open_work_orders(company: str) -> list[dict]:
	work_order = DocType("Work Order")
	return (
		frappe.qb.from_(work_order)
		.select(work_order.status, Count(work_order.name).as_("count"))
		.where(
			(work_order.status.isin(OPEN_WORK_ORDER_STATUSES))
			& (work_order.docstatus == 1)
			& (work_order.company == company)
		)
		.groupby(work_order.status)
		.run(as_dict=True)
	)


def get_overdue_work_orders(company: str) -> dict:
	filters = {
		"status": ["in", OPEN_WORK_ORDER_STATUSES],
		"docstatus": 1,
		"company": company,
		"planned_end_date": ["<", now_datetime()],
	}
	rows = frappe.get_all(
		"Work Order",
		filters=filters,
		fields=["name", "production_item", "item_name", "qty", "produced_qty", "planned_end_date", "status"],
		order_by="planned_end_date asc",
		limit=10,
	)
	return {"count": frappe.db.count("Work Order", filters), "rows": rows}


def get_process_loss(company: str, from_date) -> list[dict]:
	work_order = DocType("Work Order")
	rows = (
		frappe.qb.from_(work_order)
		.select(
			work_order.production_item.as_("item"),
			Sum(work_order.process_loss_qty).as_("loss"),
			Sum(work_order.qty).as_("qty"),
		)
		.where(
			(work_order.status == "Completed")
			& (work_order.company == company)
			& (work_order.actual_end_date >= from_date)
		)
		.groupby(work_order.production_item)
		.having(Sum(work_order.process_loss_qty) > 0)
		.run(as_dict=True)
	)
	for row in rows:
		row.loss = flt(row.loss) / flt(row.qty) * 100 if flt(row.qty) else 0
	return sorted(rows, key=lambda row: row.loss, reverse=True)[:6]


def get_workstation_hours(company: str) -> dict:
	since = add_days(getdate(), -6)
	minutes = get_logged_minutes(company, since)
	totals = {}
	for row in minutes:
		totals[row.workstation] = totals.get(row.workstation, 0) + flt(row.minutes) / 60

	workstations = sorted(totals, key=totals.get, reverse=True)[:10]
	capacity = get_workstation_capacity()
	days = [add_days(since, offset) for offset in range(7)]
	hours = {(row.workstation, getdate(row.day)): flt(row.minutes) / 60 for row in minutes}

	return {
		"cells": [
			{"workstation": workstation, "day": day, "hours": hours.get((workstation, day), 0)}
			for workstation in workstations
			for day in days
		],
		"use": [
			{
				"workstation": workstation,
				"used": totals[workstation] / (capacity.get(workstation, HOURS_IN_DAY) * len(days)) * 100,
			}
			for workstation in workstations
		],
	}


def get_logged_minutes(company: str, since) -> list[dict]:
	job_card = DocType("Job Card")
	time_log = DocType("Job Card Time Log")
	return (
		frappe.qb.from_(job_card)
		.join(time_log)
		.on((time_log.parent == job_card.name) & (time_log.parenttype == "Job Card"))
		.select(
			job_card.workstation,
			Date(time_log.from_time).as_("day"),
			Sum(time_log.time_in_mins).as_("minutes"),
		)
		.where(
			(job_card.modified >= since)
			& (job_card.company == company)
			& (job_card.docstatus < 2)
			& (time_log.from_time >= since)
		)
		.groupby(job_card.workstation, Date(time_log.from_time))
		.run(as_dict=True)
	)


def get_operation_time(company: str, from_date) -> list[dict]:
	job_card = DocType("Job Card")
	return (
		frappe.qb.from_(job_card)
		.select(
			job_card.operation,
			Avg(job_card.time_required).as_("planned"),
			Avg(job_card.total_time_in_mins).as_("actual"),
		)
		.where(
			(job_card.docstatus == 1) & (job_card.company == company) & (job_card.posting_date >= from_date)
		)
		.groupby(job_card.operation)
		.orderby(Count(job_card.name), order=Order.desc)
		.limit(8)
		.run(as_dict=True)
	)


def get_live_job_cards(company: str) -> list[dict]:
	rows = frappe.get_all(
		"Job Card",
		filters={"docstatus": 0, "company": company, "status": ["in", ["Work In Progress", "On Hold"]]},
		fields=[
			"name",
			"operation",
			"workstation",
			"work_order",
			"for_quantity",
			"total_completed_qty",
			"status",
		],
		order_by="modified desc",
		limit=20,
	)
	operators = get_operators({row.name for row in rows})
	for row in rows:
		row.update(operators.get(row.name, {}))
	return rows


def get_operators(job_cards: set[str]) -> dict:
	if not job_cards:
		return {}

	time_log = DocType("Job Card Time Log")
	employee = DocType("Employee")
	rows = (
		frappe.qb.from_(time_log)
		.left_join(employee)
		.on(employee.name == time_log.employee)
		.select(time_log.parent, time_log.from_time, employee.employee_name)
		.where(
			(time_log.parent.isin(job_cards))
			& (time_log.parenttype == "Job Card")
			& (time_log.to_time.isnull())
		)
		.orderby(time_log.from_time)
		.run(as_dict=True)
	)
	return {row.parent: {"since": row.from_time, "operator": row.employee_name} for row in rows}


def get_downtime(from_date) -> list[dict]:
	downtime = DocType("Downtime Entry")
	rows = (
		frappe.qb.from_(downtime)
		.select(downtime.stop_reason.as_("reason"), Sum(downtime.downtime).as_("minutes"))
		.where(downtime.from_time >= from_date)
		.groupby(downtime.stop_reason)
		.run(as_dict=True)
	)
	return [{"reason": _(row.reason or "Not Set"), "hours": flt(row.minutes) / 60} for row in rows]


def get_quality(company: str, from_date) -> dict:
	filters = {"docstatus": 1, "company": company, "report_date": [">=", from_date]}
	rejected = {**filters, "status": "Rejected"}
	return {
		"inspected": frappe.db.count("Quality Inspection", filters),
		"rejected": frappe.db.count("Quality Inspection", rejected),
		"rows": frappe.get_all(
			"Quality Inspection",
			filters=rejected,
			fields=["name", "item_code", "item_name", "reference_type", "reference_name", "report_date"],
			order_by="report_date desc",
			limit=10,
		),
	}
