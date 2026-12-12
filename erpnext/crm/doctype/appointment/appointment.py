# Copyright (c) 2019, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt


from collections import Counter
from datetime import timedelta
from urllib.parse import urlencode

import frappe
from frappe import _
from frappe.desk.form.assign_to import _add as add_assignment
from frappe.desk.form.assign_to import clear as clear_assignments
from frappe.model.document import Document
from frappe.share import add_docshare
from frappe.utils import add_to_date, cint, date_diff, get_datetime, get_url, getdate, now, now_datetime
from frappe.utils.data import sha256_hash
from frappe.utils.html_utils import escape_html

from erpnext.setup.doctype.holiday_list.holiday_list import is_holiday

WEEKDAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]


# nosemgrep: frappe-semgrep-rules.rules.frappe-modifying-but-not-comitting-other-method -- create_calendar_event persists calendar_event through self.save()
class Appointment(Document):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		appointment_with: DF.Link | None
		calendar_event: DF.Link | None
		created_through_portal: DF.Check
		customer_details: DF.LongText | None
		customer_email: DF.Data
		customer_name: DF.Data
		customer_phone_number: DF.Data | None
		customer_skype: DF.Data | None
		email_verified: DF.Check
		party: DF.DynamicLink | None
		scheduled_time: DF.Datetime
		status: DF.Literal["Open", "Unverified", "Closed"]
		verification_token: DF.Data | None
	# end: auto-generated types

	def check_if_latest(self):
		# frappe locks this appointment's row here: take the capacity lock first, so concurrent
		# saves lock in the same order and the overlapping-row locks cannot deadlock
		lock_booking_capacity()
		super().check_if_latest()

	def validate(self):
		self.validate_appointment_with()
		self.validate_calendar_event()
		self.validate_status_update()
		if self.has_value_changed("scheduled_time"):
			self.validate_schedule()

		# unverified and closed appointments hold no capacity: check it again when they open
		if self.has_value_changed("scheduled_time") or (
			self.status == "Open" and self.has_value_changed("status")
		):
			self.validate_available_time_slot()

	def validate_schedule(self):
		self.validate_backdated_booking()

		if is_appointment_scheduling_enabled():
			self.validate_advanced_booking()
			self.validate_holiday()
			self.validate_slot_timing()

	def validate_appointment_with(self):
		if self.appointment_with and self.appointment_with not in ("Customer", "Lead"):
			frappe.throw(_("Appointment With must be a Customer or a Lead"))

	def validate_calendar_event(self):
		previous = self.get_doc_before_save()
		linked_event = previous.calendar_event if previous else None
		if not self.calendar_event or self.calendar_event == linked_event:
			return

		if self.calendar_event == self.flags.created_calendar_event:
			return

		frappe.throw(
			_("Calendar Event is set by the appointment and cannot be set by hand."),
			title=_("Not Allowed"),
		)

	def validate_status_update(self):
		if not self.has_value_changed("status"):
			return

		if not self.created_through_portal:
			if self.status == "Unverified":
				frappe.throw(_("Appointments created manually cannot have 'Unverified' status."))
			return

		if self.status == "Unverified" and self.email_verified:
			frappe.throw(_("A verified appointment cannot be moved back to 'Unverified' status."))

		if self.status == "Open" and not self.email_verified:
			frappe.throw(
				_("An appointment booked through the portal can only be opened via email verification.")
			)

	def validate_backdated_booking(self):
		if get_datetime(self.scheduled_time) < now_datetime():
			frappe.throw(_("Appointment cannot be scheduled for a past time."))

	def validate_advanced_booking(self):
		advance_booking_days = cint(get_booking_settings().advance_booking_days)

		if advance_booking_days and date_diff(self.scheduled_time, now_datetime()) > advance_booking_days:
			frappe.throw(
				_("Appointment can only be scheduled up to {0} day(s) in advance.").format(
					advance_booking_days
				)
			)

	def validate_holiday(self):
		holiday_list = get_booking_settings().holiday_list

		if not holiday_list:
			frappe.throw(_("Please add a valid Holiday List on Appointment Booking Settings."))

		if is_holiday(holiday_list, getdate(self.scheduled_time)):
			frappe.throw(_("Appointment cannot be scheduled on a holiday."))

	def validate_slot_timing(self):
		settings = get_booking_settings()
		if not settings.availability_of_slots:
			frappe.throw(_("No availability of slots are found. Please add on Appointment Booking Settings."))

		scheduled_time = get_datetime(self.scheduled_time)
		day_of_week = WEEKDAYS[scheduled_time.weekday()]
		slot_start = timedelta(
			hours=scheduled_time.hour, minutes=scheduled_time.minute, seconds=scheduled_time.second
		)
		slot_end = slot_start + timedelta(minutes=cint(settings.appointment_duration))

		containing_slots = [
			slot
			for slot in settings.availability_of_slots
			if slot.day_of_week == day_of_week and slot.from_time <= slot_start and slot_end <= slot.to_time
		]
		if not containing_slots:
			frappe.throw(_("Appointment must be scheduled within the available slot timings."))

		self.validate_on_slot_grid(
			[slot_start - slot.from_time for slot in containing_slots], slot_end - slot_start
		)

	def validate_on_slot_grid(self, offsets: list[timedelta], duration: timedelta):
		"""Portal bookings must start on a slot the portal offers, not between two."""
		if self.created_through_portal and duration and all(offset % duration for offset in offsets):
			frappe.throw(_("Appointment must start at the beginning of an available slot."))

	def validate_available_time_slot(self):
		# locking the capacity setting serializes all capacity checks: locking only the Open
		# rows misses Unverified bookings of the same slot being verified at the same time
		number_of_agents = lock_booking_capacity()
		if not number_of_agents:
			return

		booked = count_overlapping_appointments(
			self.scheduled_time,
			cint(get_booking_settings().appointment_duration),
			exclude_appointment=self.name,
			for_update=True,
		)

		if booked >= number_of_agents:
			frappe.throw(_("Time slot is not available"))

	def before_insert(self):
		# Set status to "Unverified" for new Appointments.
		if self.created_through_portal:
			self.status = "Unverified"
			return

		self.link_customer_lead()

	def after_insert(self):
		if not self.created_through_portal and self.party:
			self.auto_assign()
			self.create_calendar_event()
			return

		# Send email to confirm
		self.send_confirmation_email()

	def on_update(self):
		# capture transitions before nested saves during materialization
		# refresh the before-save snapshot
		status_changed = self.has_value_changed("status")
		email_just_verified = bool(
			self.created_through_portal and self.email_verified
		) and self.has_value_changed("email_verified")

		self.link_auto_assign_and_create_calendar_event()

		if email_just_verified:
			self.send_appointment_confirmed_email()

		if status_changed:
			self.update_event_and_assignments_status()

	def on_trash(self):
		# the Event only references the party, not the appointment,
		# so it must be cleaned up explicitly
		if not self.calendar_event:
			return

		event = self.calendar_event
		self.db_set("calendar_event", None, update_modified=False)
		frappe.delete_doc("Event", event, ignore_permissions=True)

	def send_confirmation_email(self):
		self.send_email_to_customer(
			template="confirm_appointment",
			subject=_("Appointment Confirmation"),
			args={"link": self._get_verify_url(), "expiry_minutes": get_verification_link_expiry()},
		)
		frappe.msgprint(_("Please check your email to confirm the appointment."))

	def send_appointment_confirmed_email(self):
		self.send_email_to_customer(
			template="appointment_confirmed",
			subject=_("Appointment Confirmed"),
			args={"scheduled_time": frappe.utils.format_datetime(self.scheduled_time)},
			reference_doctype="Appointment",
			reference_name=self.name,
		)

	def send_email_to_customer(self, template, subject, args, **kwargs):
		frappe.sendmail(
			recipients=[self.customer_email],
			template=template,
			args={"full_name": self.customer_name, "site_url": get_url(allow_header_override=False), **args},
			subject=subject,
			**kwargs,
		)

	def link_auto_assign_and_create_calendar_event(self):
		if self.is_new() or (self.created_through_portal and not self.email_verified):
			return

		if not self.calendar_event:
			# first materialization: link the party, assign an agent, create the event
			self.link_customer_lead()
			self.auto_assign()
			self.create_calendar_event()

		self.sync_calendar_event()
		self.reassign_if_agent_busy()

	def reassign_if_agent_busy(self):
		"""On reschedule, move the appointment to a free agent if its agent is busy at the new time."""
		if not self.has_value_changed("scheduled_time"):
			return

		current_agents = self.get_assigned_agents()
		if not current_agents:
			return

		busy_agents = get_busy_agents(self.scheduled_time, exclude_appointment=self.name)
		if not busy_agents.intersection(current_agents):
			return

		if agent := self.get_free_agent(busy_agents):
			clear_assignments(self.doctype, self.name, ignore_permissions=True)
			self.assign_agent(agent)

	def sync_calendar_event(self):
		if not self.calendar_event or not self.has_value_changed("scheduled_time"):
			return

		cal_event = frappe.get_doc("Event", self.calendar_event)
		cal_event.starts_on = self.scheduled_time
		cal_event.save(ignore_permissions=True)

	def update_event_and_assignments_status(self):
		"""Close or reopen the calendar event and assignments along with the appointment."""
		if self.status == "Unverified":
			return

		is_closed = self.status == "Closed"
		new_status = "Closed" if is_closed else "Open"

		if self.calendar_event:
			frappe.db.set_value("Event", self.calendar_event, "status", new_status)

		# only move ToDos between Open and Closed - never touch Cancelled ones
		todo_filters = {
			"reference_type": "Appointment",
			"reference_name": self.name,
			"status": "Open" if is_closed else "Closed",
		}
		frappe.db.set_value("ToDo", todo_filters, "status", new_status)

	def link_customer_lead(self):
		if not self.party:
			customer = self.find_party_by_email("Customer")
			self.appointment_with = "Customer" if customer else "Lead"
			self.party = customer or self.find_party_by_email("Lead")

		self.create_lead_and_link()

	def find_party_by_email(self, doctype):
		party = frappe.get_all(doctype, filters={"email_id": self.customer_email}, limit=1, pluck="name")
		return party[0] if party else self.find_party_by_contact_email(doctype)

	def find_party_by_contact_email(self, doctype: str) -> str | None:
		contacts = frappe.get_all(
			"Contact Email",
			filters={"email_id": self.customer_email, "parenttype": "Contact"},
			pluck="parent",
		)
		if not contacts:
			return None

		party = frappe.get_all(
			"Dynamic Link",
			filters={"parenttype": "Contact", "parent": ("in", contacts), "link_doctype": doctype},
			pluck="link_name",
			limit=1,
		)
		return party[0] if party else None

	def create_lead_and_link(self):
		# Return if already linked
		if self.party:
			return

		lead = frappe.get_doc(
			{
				"doctype": "Lead",
				"lead_name": self.customer_name,
				"email_id": self.customer_email,
				"phone": self.customer_phone_number,
			}
		)

		if self.customer_details:
			lead.append(
				"notes",
				{
					"note": escape_html(self.customer_details),
					"added_by": frappe.session.user,
					"added_on": now(),
				},
			)

		self.party = lead.insert(ignore_permissions=True).name

	def get_assigned_agents(self) -> list[str]:
		"""Users the appointment is assigned to, read from the database.

		A Desk save does not send `_assign`, and assigning an agent only updates the database."""
		return frappe.parse_json(frappe.db.get_value(self.doctype, self.name, "_assign") or "[]")

	def auto_assign(self):
		if self.get_assigned_agents():
			return

		if agent := self.get_free_agent(get_busy_agents(self.scheduled_time, exclude_appointment=self.name)):
			self.assign_agent(agent)

	def get_free_agent(self, busy_agents: set[str]) -> str | None:
		"""Whoever handles the party's latest opportunity, else the least loaded agent, if not busy."""
		existing_assignee = self.get_assignee_from_latest_opportunity()
		if existing_assignee and existing_assignee not in busy_agents:
			return existing_assignee

		agents = _get_agents_sorted_by_asc_workload(getdate(self.scheduled_time))
		return next((agent for agent in agents if agent not in busy_agents), None)

	def get_assignee_from_latest_opportunity(self):
		if not self.party or not frappe.db.exists("Lead", self.party):
			return None
		if not frappe.has_permission("Opportunity", "read"):
			return None

		opportunities = frappe.get_list(
			"Opportunity",
			filters={"party_name": self.party},
			fields=["_assign"],
			order_by="creation desc",
			limit=1,
		)
		assignees = opportunities and frappe.parse_json(opportunities[0]._assign or "[]")
		return assignees[0] if assignees else None

	def assign_agent(self, agent):
		if not frappe.has_permission(doc=self, user=agent):
			add_docshare(self.doctype, self.name, agent, flags={"ignore_share_permission": True})

		# the assigning user may be the Guest verifying a portal booking
		add_assignment(
			{"doctype": self.doctype, "name": self.name, "assign_to": [agent]}, ignore_permissions=True
		)

	def create_calendar_event(self):
		if self.calendar_event:
			return

		event = frappe.get_doc(
			{
				"doctype": "Event",
				"subject": f"Appointment with {self.customer_name}",
				"starts_on": self.scheduled_time,
				"status": "Open",
				"event_type": "Public",
				"send_reminder": cint(get_booking_settings().email_reminders),
				"event_participants": self.get_event_participants(),
			}
		).insert(ignore_permissions=True)

		self.calendar_event = self.flags.created_calendar_event = event.name
		self.save(ignore_permissions=True)

	def get_event_participants(self):
		participants = [dict(reference_doctype=self.appointment_with, reference_docname=self.party)]

		for agent in self.get_assigned_agents():
			if employee := _get_employee_from_user(agent):
				participants.append(dict(reference_doctype="Employee", reference_docname=employee.name))

		return participants

	def _get_verify_url(self):
		key = self.generate_verification_key()
		return get_url("/book_appointment/verify?" + urlencode({"key": key}), allow_header_override=False)

	def generate_verification_key(self):
		# store only the hash; the raw key lives solely in the emailed link
		key = frappe.generate_hash()
		self.db_set("verification_token", sha256_hash(key), update_modified=False)
		return key


def get_booking_settings():
	return frappe.get_cached_doc("Appointment Booking Settings")


def lock_booking_capacity() -> int:
	"""Read the number of agents with a row lock, held until commit."""
	return cint(
		frappe.db.get_single_value("Appointment Booking Settings", "number_of_agents", for_update=True)
	)


def is_appointment_scheduling_enabled():
	return bool(cint(get_booking_settings().enable_scheduling))


def get_verification_link_expiry():
	"""Verification link expiry window in minutes."""
	return cint(get_booking_settings().verification_link_expiry_duration)


def count_overlapping_appointments(
	scheduled_time, appointment_duration, exclude_appointment=None, for_update=False
):
	"""Count Open appointments whose duration window overlaps `scheduled_time`.
	With `for_update`, the range stays locked until commit, serializing concurrent bookings."""
	# select the rows (not COUNT) so `for_update` stays valid: PostgreSQL
	# rejects `FOR UPDATE` combined with an aggregate function
	appointment = frappe.qb.DocType("Appointment")
	query = (
		frappe.qb.from_(appointment)
		.select(appointment.name)
		.where(appointment.scheduled_time > add_to_date(scheduled_time, minutes=-appointment_duration))
		.where(appointment.scheduled_time < add_to_date(scheduled_time, minutes=appointment_duration))
		.where(appointment.status.notin(["Closed", "Unverified"]))
	)

	if exclude_appointment:
		query = query.where(appointment.name != exclude_appointment)

	if for_update:
		query = query.for_update()

	return len(query.run())


def handle_expired_unverified_appointments():
	"""Close or delete Unverified appointments whose verification link has expired."""
	expiry = get_verification_link_expiry()
	if not expiry:
		return

	cutoff = add_to_date(now_datetime(), minutes=-expiry)
	filters = {"status": "Unverified", "creation": ("<", cutoff)}
	action = get_booking_settings().action_for_expired_unverified_appointments or "Mark as Closed"

	if action == "Mark as Closed":
		frappe.db.set_value("Appointment", filters, "status", "Closed")
	elif action == "Delete Permanently":
		for name in frappe.get_all("Appointment", filters=filters, pluck="name"):
			frappe.delete_doc("Appointment", name, ignore_permissions=True)


def _get_agents_sorted_by_asc_workload(date):
	# count only the given day's assignments; scheduled_time is indexed so the
	# date range is resolved in SQL instead of scanning every appointment ever
	workload = Counter(agent.user for agent in get_booking_settings().agent_list)
	assigns = frappe.get_all(
		"Appointment",
		filters=[
			["_assign", "is", "set"],
			["scheduled_time", ">=", getdate(date)],
			["scheduled_time", "<", add_to_date(getdate(date), days=1)],
		],
		pluck="_assign",
	)

	for assign in assigns:
		assignees = frappe.parse_json((assign or "").strip() or "[]")
		if assignees and assignees[0] in workload:
			workload[assignees[0]] += 1

	return [agent for agent, _workload in reversed(workload.most_common())]


def get_busy_agents(scheduled_time, exclude_appointment: str | None = None) -> set[str]:
	"""Agents already assigned to a non-Closed appointment overlapping `scheduled_time`."""
	duration = _get_appointment_duration()
	assigns = frappe.get_all(
		"Appointment",
		filters=[
			["scheduled_time", ">", add_to_date(scheduled_time, minutes=-duration)],
			["scheduled_time", "<", add_to_date(scheduled_time, minutes=duration)],
			["status", "!=", "Closed"],
			["name", "!=", exclude_appointment or ""],
		],
		pluck="_assign",
	)
	return {assignee for assign in assigns for assignee in frappe.parse_json(assign or "[]")}


def _check_agent_availability(agent_email, scheduled_time):
	return agent_email not in get_busy_agents(scheduled_time)


def get_booked_slot_times(from_time, to_time):
	"""scheduled_times of Open appointments within (from_time, to_time), for slot availability."""
	return frappe.get_all(
		"Appointment",
		filters=[
			["scheduled_time", ">", from_time],
			["scheduled_time", "<", to_time],
			["status", "not in", ["Closed", "Unverified"]],
		],
		pluck="scheduled_time",
	)


def _get_appointment_duration():
	return cint(get_booking_settings().appointment_duration)


def _get_employee_from_user(user):
	employee_docname = frappe.db.get_value("Employee", {"user_id": user})
	return frappe.get_doc("Employee", employee_docname) if employee_docname else None
