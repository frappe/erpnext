# Copyright (c) 2015, Frappe Technologies Pvt. Ltd. and Contributors
# License: GNU General Public License v3. See license.txt


import json
from datetime import timedelta

import frappe
from frappe import _
from frappe.core.utils import get_parent_doc
from frappe.desk.form.assign_to import close_all_assignments
from frappe.email.inbox import link_communication_to_document
from frappe.model.document import Document
from frappe.model.mapper import get_mapped_doc
from frappe.query_builder import Interval
from frappe.query_builder.functions import Now
from frappe.utils import (
	date_diff,
	get_datetime,
	getdate,
	now_datetime,
	parse_addr,
	split_emails,
	time_diff_in_seconds,
)
from frappe.utils.user import is_website_user

# without an SLA, an Issue is resolved as by an SLA fulfilled on these statuses and paused on none
RESOLVED_STATUSES = ("Resolved", "Closed")


class Issue(Document):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		agreement_status: DF.Literal["First Response Due", "Resolution Due", "Fulfilled", "Failed"]
		attachment: DF.Attach | None
		avg_response_time: DF.Duration | None
		company: DF.Link | None
		contact: DF.Link | None
		content_type: DF.Data | None
		customer: DF.Link | None
		customer_name: DF.Data | None
		description: DF.TextEditor | None
		email_account: DF.Link | None
		first_responded_on: DF.Datetime | None
		first_response_time: DF.Duration | None
		issue_split_from: DF.Link | None
		issue_type: DF.Link | None
		lead: DF.Link | None
		naming_series: DF.Literal["ISS-.YYYY.-"]
		on_hold_since: DF.Datetime | None
		opening_date: DF.Date | None
		opening_time: DF.Time | None
		priority: DF.Link | None
		project: DF.Link | None
		raised_by: DF.Data | None
		resolution_details: DF.TextEditor | None
		resolution_time: DF.Duration | None
		response_by: DF.Datetime | None
		service_level_agreement: DF.Link | None
		service_level_agreement_creation: DF.Datetime | None
		sla_resolution_by: DF.Datetime | None
		sla_resolution_date: DF.Datetime | None
		status: DF.Literal["Open", "Replied", "On Hold", "Resolved", "Closed"]
		subject: DF.Data
		total_hold_time: DF.Duration | None
		user_resolution_time: DF.Duration | None
		via_customer_portal: DF.Check
	# end: auto-generated types

	def validate(self):
		if self.is_new() and self.via_customer_portal:
			self.flags.create_communication = True

		# a web form saves with ignore_permissions, so its submitter is never trusted with these fields
		if is_website_user() or frappe.flags.in_web_form:
			self.restore_staff_only_fields()

		if frappe.flags.in_web_form and self.is_new():
			self.raised_by = frappe.session.user
		elif not self.raised_by:
			self.raised_by = frappe.session.user

		self.set_lead_contact(self.raised_by)
		self.set_opening_time()

	def before_save(self) -> None:
		# runs after the SLA validate hook, so service_level_agreement is final here
		if not self.service_level_agreement:
			self.record_resolution_metrics()

	def on_update(self):
		# Add a communication in the issue timeline
		if self.flags.create_communication and self.via_customer_portal:
			self.create_communication()
			self.flags.communication_created = None

	def on_change(self):
		# after the on_update hooks, so an Assignment Rule without a close condition can't reopen them
		if self.status in ("Resolved", "Closed") and self.has_value_changed("status"):
			close_all_assignments(self.doctype, self.name, ignore_permissions=True)

	def restore_staff_only_fields(self):
		"""Customer and status are set by the support team, not by portal or web form users."""
		doc_before_save = self.get_doc_before_save()
		self.customer = doc_before_save.customer if doc_before_save else None
		self.status = doc_before_save.status if doc_before_save else "Open"

	def set_opening_time(self) -> None:
		if not self.opening_time:
			self.opening_time = get_datetime(self.creation).time()

	def record_resolution_metrics(self) -> None:
		from erpnext.support.doctype.service_level_agreement.service_level_agreement import (
			handle_status_change,
		)

		handle_status_change(self, True, hold_statuses=[], fulfillment_statuses=RESOLVED_STATUSES)

	def set_lead_contact(self, email_id):
		import email.utils

		email_id = email.utils.parseaddr(email_id)[1]
		if email_id:
			if not self.lead:
				self.lead = frappe.db.get_value("Lead", {"email_id": email_id})

			if not self.contact and not self.customer:
				self.contact = frappe.db.get_value(
					"Contact Email", {"email_id": email_id, "parenttype": "Contact"}, "parent"
				)

				if self.contact:
					contact = frappe.get_doc("Contact", self.contact)
					self.customer = contact.get_link_for("Customer")

			if not self.company:
				self.company = frappe.db.get_value("Lead", self.lead, "company") or frappe.db.get_default(
					"Company"
				)

	def create_communication(self):
		communication = frappe.new_doc("Communication")
		communication.update(
			{
				"communication_type": "Communication",
				"communication_medium": "Email",
				"sent_or_received": "Received",
				"email_status": "Open",
				"subject": self.subject,
				"sender": self.raised_by,
				"content": self.description,
				"status": "Linked",
				"reference_doctype": "Issue",
				"reference_name": self.name,
			}
		)
		communication.flags.ignore_permissions = True
		communication.flags.ignore_mandatory = True
		communication.save()

	def get_timeline_communications(self, after=None, after_name=None):
		"""Return the Communications on this Issue's timeline, split by how they are attached.

		Mirrors the two sources `frappe.desk.form.load.get_communication_data` reads, since
		Split is offered on every timeline item. `after` matches `communication_date`, what
		the timeline is ordered by, not `creation`: a pulled email is created when fetched.

		`communication_date` is not unique and the timeline carries no secondary sort, so the
		boundary is the pair (communication_date, name) rather than the date alone. Without the
		tie-break, two messages written in the same second both move however the split point was
		chosen, and one of them can be a message shown below it.
		"""
		date_filter = {"communication_date": (">=", after)} if after else {}

		def at_or_after(rows):
			if not after or not after_name:
				return {row.name for row in rows}
			return {row.name for row in rows if (row.communication_date, row.name) >= (after, after_name)}

		referenced = at_or_after(
			frappe.get_all(
				"Communication",
				filters={"reference_doctype": "Issue", "reference_name": self.name, **date_filter},
				fields=["name", "communication_date"],
			)
		)

		link_parents = frappe.get_all(
			"Communication Link",
			filters={"link_doctype": "Issue", "link_name": self.name},
			pluck="parent",
		)
		linked = (
			at_or_after(
				frappe.get_all(
					"Communication",
					filters={"name": ("in", link_parents), **date_filter},
					fields=["name", "communication_date"],
				)
			)
			if link_parents
			else set()
		)

		return referenced, linked

	@frappe.whitelist(methods=["POST"])
	def split_issue(self, subject: str, communication_id: str):
		self.check_permission("write")

		referenced, linked = self.get_timeline_communications()
		if communication_id not in referenced | linked:
			frappe.throw(
				_("Communication {0} is not on the timeline of Issue {1}").format(
					communication_id, self.name
				),
				frappe.PermissionError,
			)

		comm_to_split_from = frappe.get_doc("Communication", communication_id)

		# Bug: Pressing enter doesn't send subject
		from copy import deepcopy

		replicated_issue = deepcopy(self)
		replicated_issue.subject = subject
		replicated_issue.issue_split_from = self.name
		replicated_issue.first_response_time = 0
		replicated_issue.first_responded_on = None
		replicated_issue.creation = now_datetime()
		replicated_issue.opening_time = None
		replicated_issue.status = "Open"
		replicated_issue.opening_date = getdate()
		replicated_issue.resolution_time = None
		replicated_issue.user_resolution_time = None
		replicated_issue.sla_resolution_date = None
		replicated_issue.on_hold_since = None
		replicated_issue.total_hold_time = None

		# Reset SLA
		if replicated_issue.service_level_agreement:
			replicated_issue.service_level_agreement_creation = now_datetime()
			replicated_issue.service_level_agreement = None
			replicated_issue.agreement_status = "First Response Due"
			replicated_issue.response_by = None
			replicated_issue.sla_resolution_by = None

		frappe.get_doc(replicated_issue).insert()

		# Move the whole timeline from the split point on: Communications referencing this Issue and those
		# joined to it only through a Timeline Link.
		referenced, linked = self.get_timeline_communications(
			after=comm_to_split_from.communication_date, after_name=comm_to_split_from.name
		)

		for name in sorted(referenced | linked):
			doc = frappe.get_doc("Communication", name)

			if name in referenced:
				doc.reference_name = replicated_issue.name

			# A Timeline Link is this Issue's own handle on the Communication, so it moves with the split.
			# Its reference belongs to another document and is left alone.
			for link in doc.timeline_links:
				if link.link_doctype == "Issue" and link.link_name == self.name:
					link.link_name = replicated_issue.name

			doc.save(ignore_permissions=True)

		frappe.get_doc(
			{
				"doctype": "Comment",
				"comment_type": "Info",
				"reference_doctype": "Issue",
				"reference_name": replicated_issue.name,
				"content": " - Split the Issue from <a href='/app/Form/Issue/{}'>{}</a>".format(
					self.name, frappe.bold(self.name)
				),
			}
		).insert(ignore_permissions=True)

		return replicated_issue.name


def get_list_context(context=None):
	return {
		"title": _("Issues"),
		"get_list": get_issue_list,
		"row_template": "templates/includes/issue_row.html",
		"show_sidebar": True,
		"show_search": True,
		"no_breadcrumbs": True,
	}


def get_issue_list(doctype, txt, filters, limit_start, limit_page_length=20, order_by=None):
	from frappe.www.list import get_list

	from erpnext.controllers.website_list_for_contact import get_parents_for_user

	user = frappe.session.user
	ignore_permissions = False
	if is_website_user() and user != "Guest":
		if not filters:
			filters = {}

		if customers := get_parents_for_user("Customer"):
			filters["customer"] = ["in", customers]
		else:
			filters["raised_by"] = user

		ignore_permissions = True

	return get_list(
		doctype, txt, filters, limit_start, limit_page_length, ignore_permissions=ignore_permissions
	)


@frappe.whitelist(methods=["POST"])
def set_multiple_status(names, status):
	for name in frappe.parse_json(names):
		if not isinstance(name, str):
			frappe.throw(_("Invalid name"), frappe.PermissionError)

		set_status(name, status)


@frappe.whitelist(methods=["POST"])
def set_status(name, status):
	frappe.has_permission("Issue", "write", name, throw=True)
	issue = frappe.get_doc("Issue", name)
	issue.status = status
	issue.save()


def auto_close_tickets():
	"""
	Auto-close replied support tickets as defined on `close_issue_after_days` in Support Settings.
	Disables the feature if `close_issue_after_days` is set to 0.
	"""
	auto_close_after_days = frappe.db.get_single_value("Support Settings", "close_issue_after_days")

	if not auto_close_after_days:
		return

	table = frappe.qb.DocType("Issue")
	issues = (
		frappe.qb.from_(table)
		.select(table.name)
		.where(
			(table.modified < (Now() - Interval(days=auto_close_after_days))) & (table.status == "Replied")
		)
	).run(pluck=True)

	for issue in issues:
		doc = frappe.get_doc("Issue", issue)
		doc.status = "Closed"
		doc.flags.ignore_permissions = True
		doc.flags.ignore_mandatory = True
		doc.save()


def has_website_permission(doc, ptype, user, verbose=False):
	from erpnext.controllers.website_list_for_contact import has_website_permission

	if user == "Guest":
		return False

	if doc.raised_by == user:
		return True

	# other issues of the customer can be viewed, but only the user's own issues can be changed
	return ptype in ("read", "print") and has_website_permission(doc, ptype, user, verbose)


def update_issue(contact, method):
	"""Called when Contact is deleted"""
	frappe.db.sql("""UPDATE `tabIssue` set contact='' where contact=%s""", contact.name)


@frappe.whitelist()
def make_task(source_name, target_doc=None):
	return get_mapped_doc("Issue", source_name, {"Issue": {"doctype": "Task"}}, target_doc)


@frappe.whitelist(methods=["POST"])
def make_issue_from_communication(communication: str, ignore_communication_links: bool = False):
	"""raise a issue from email"""

	# Communication grants read to `All` only for the owner and carries a has_permission hook, so doc=
	# is what decides access.
	frappe.has_permission("Communication", doc=communication, throw=True)

	doc = frappe.get_doc("Communication", communication)
	issue = frappe.get_doc(
		{
			"doctype": "Issue",
			"subject": doc.subject,
			"description": doc.content,
			"communication_medium": doc.communication_medium,
			"raised_by": get_customer_email(doc),
			"raised_by_phone": doc.phone_no or "",
		}
	).insert()

	link_communication_to_document(doc, "Issue", issue.name, ignore_communication_links)

	return issue.name


def get_customer_email(communication) -> str:
	"""The sender of a received mail, or the first recipient of a sent one."""
	if communication.sent_or_received == "Sent":
		recipients = split_emails(communication.recipients)
		return parse_addr(recipients[0])[1] if recipients else ""
	return communication.sender or ""


def get_time_in_timedelta(time):
	"""
	Converts datetime.time(10, 36, 55, 961454) to datetime.timedelta(seconds=38215)
	"""
	return timedelta(hours=time.hour, minutes=time.minute, seconds=time.second)


def set_first_response_time(communication, method):
	if communication.get("reference_doctype") == "Issue":
		issue = get_parent_doc(communication)
		if is_first_response(issue) and issue.service_level_agreement:
			first_response_time = calculate_first_response_time(issue, get_datetime(issue.first_responded_on))
			issue.db_set("first_response_time", first_response_time)


def reopen_issue_without_sla(communication: Document, method: str | None = None) -> None:
	"""Clears the resolution metrics of an Issue without an SLA that a received mail reopens.

	communication.py reopens it with db_set, which skips the controller; the SLA hook does
	the same for an Issue with an SLA."""
	if communication.get("reference_doctype") != "Issue" or communication.sent_or_received != "Received":
		return

	issue = get_parent_doc(communication)
	if not issue or issue.service_level_agreement or not issue.sla_resolution_date:
		return

	# handle_status_change reads the previous status from the database
	previous_status = issue.get_doc_before_save().status
	frappe.db.set_value("Issue", issue.name, "status", previous_status, update_modified=False)
	issue.save(ignore_permissions=True)


def is_first_response(issue):
	responses = frappe.get_all(
		"Communication", filters={"reference_name": issue.name, "sent_or_received": "Sent"}
	)
	if len(responses) == 1:
		return True
	return False


def calculate_first_response_time(issue, first_responded_on):
	issue_creation_date = get_datetime(issue.service_level_agreement_creation or issue.creation)
	issue_creation_time = get_time_in_seconds(issue_creation_date)
	first_responded_on_in_seconds = get_time_in_seconds(first_responded_on)
	support_hours = frappe.get_cached_doc(
		"Service Level Agreement", issue.service_level_agreement
	).support_and_resolution

	if getdate(issue_creation_date) == getdate(first_responded_on):
		if is_work_day(issue_creation_date, support_hours):
			start_time, end_time = get_working_hours(issue_creation_date, support_hours)

			# issue creation and response on the same day during working hours
			if is_during_working_hours(issue_creation_date, support_hours) and is_during_working_hours(
				first_responded_on, support_hours
			):
				return get_elapsed_time(issue_creation_date, first_responded_on)

			# issue creation is during working hours, but first response was after working hours
			elif is_during_working_hours(issue_creation_date, support_hours):
				return get_elapsed_time(issue_creation_time, end_time)

			# issue creation was before working hours but first response is during working hours
			elif is_during_working_hours(first_responded_on, support_hours):
				return get_elapsed_time(start_time, first_responded_on_in_seconds)

			# both issue creation and first response were after working hours
			else:
				return 1.0  # this should ideally be zero, but it gets reset when the next response is sent if the value is zero

		else:
			return 1.0

	else:
		# response on the next day
		if date_diff(first_responded_on, issue_creation_date) == 1:
			first_response_time = 0
		else:
			first_response_time = calculate_initial_frt(
				issue_creation_date, date_diff(first_responded_on, issue_creation_date) - 1, support_hours
			)

		# time taken on day of issue creation
		if is_work_day(issue_creation_date, support_hours):
			start_time, end_time = get_working_hours(issue_creation_date, support_hours)

			if is_during_working_hours(issue_creation_date, support_hours):
				first_response_time += get_elapsed_time(issue_creation_time, end_time)
			elif is_before_working_hours(issue_creation_date, support_hours):
				first_response_time += get_elapsed_time(start_time, end_time)

		# time taken on day of first response
		if is_work_day(first_responded_on, support_hours):
			start_time, end_time = get_working_hours(first_responded_on, support_hours)

			if is_during_working_hours(first_responded_on, support_hours):
				first_response_time += get_elapsed_time(start_time, first_responded_on_in_seconds)
			elif not is_before_working_hours(first_responded_on, support_hours):
				first_response_time += get_elapsed_time(start_time, end_time)

		if first_response_time:
			return first_response_time
		else:
			return 1.0


def get_time_in_seconds(date):
	return timedelta(hours=date.hour, minutes=date.minute, seconds=date.second)


def get_working_hours(date, support_hours):
	if is_work_day(date, support_hours):
		weekday = frappe.utils.get_weekday(date)
		for day in support_hours:
			if day.workday == weekday:
				return day.start_time, day.end_time


def is_work_day(date, support_hours):
	weekday = frappe.utils.get_weekday(date)
	for day in support_hours:
		if day.workday == weekday:
			return True
	return False


def is_during_working_hours(date, support_hours):
	start_time, end_time = get_working_hours(date, support_hours)
	time = get_time_in_seconds(date)
	if time >= start_time and time <= end_time:
		return True
	return False


def get_elapsed_time(start_time, end_time):
	return round(time_diff_in_seconds(end_time, start_time), 2)


def calculate_initial_frt(issue_creation_date, days_in_between, support_hours):
	initial_frt = 0
	for i in range(days_in_between):
		date = issue_creation_date + timedelta(days=(i + 1))
		if is_work_day(date, support_hours):
			start_time, end_time = get_working_hours(date, support_hours)
			initial_frt += get_elapsed_time(start_time, end_time)

	return initial_frt


def is_before_working_hours(date, support_hours):
	start_time, end_time = get_working_hours(date, support_hours)
	time = get_time_in_seconds(date)
	if time < start_time:
		return True
	return False


def get_holidays(holiday_list_name):
	holiday_list = frappe.get_cached_doc("Holiday List", holiday_list_name)
	holidays = [holiday.holiday_date for holiday in holiday_list.holidays]
	return holidays
