# Copyright (c) 2019, Frappe Technologies Pvt. Ltd. and Contributors
# See license.txt
import datetime
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

import frappe
from frappe.utils import add_to_date, getdate, now_datetime, set_request
from frappe.utils.data import sha256_hash

from erpnext.crm.doctype.appointment.appointment import (
	Appointment,
	_check_agent_availability,
	handle_expired_unverified_appointments,
)
from erpnext.setup.doctype.holiday_list.test_holiday_list import make_holiday_list
from erpnext.tests.utils import ERPNextTestSuite
from erpnext.www.book_appointment.index import create_appointment, get_appointment_slots
from erpnext.www.book_appointment.verify import index as verify_index

LEAD_EMAIL = "test_appointment_lead@example.com"
VERIFICATION_EXPIRY_MINUTES = 30
ALL_WEEKDAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]


def create_test_appointment(**kwargs):
	args = {
		"doctype": "Appointment",
		"status": "Open",
		"customer_name": "Test Lead",
		"customer_phone_number": "666",
		"customer_skype": "test",
		"customer_email": LEAD_EMAIL,
		"scheduled_time": add_to_date(now_datetime(), hours=2),
		"customer_details": "Hello, Friend!",
	}
	args.update(kwargs)
	test_appointment = frappe.get_doc(args)
	test_appointment.insert()
	return test_appointment


def create_lead(email, name="Existing Lead"):
	frappe.db.delete("Lead", {"email_id": email})
	return frappe.get_doc({"doctype": "Lead", "lead_name": name, "email_id": email}).insert(
		ignore_permissions=True
	)


def set_booking_setting(field, value):
	frappe.db.set_single_value("Appointment Booking Settings", field, value)


def slot_on(days_from_now, hour, minute=0):
	day = datetime.date.today() + datetime.timedelta(days=days_from_now)
	return datetime.datetime.combine(day, datetime.time(hour, minute))


def backdate_creation(appointment_name, minutes):
	frappe.db.set_value(
		"Appointment",
		appointment_name,
		"creation",
		add_to_date(now_datetime(), minutes=-minutes),
		update_modified=False,
	)


def get_status(appointment_name):
	return frappe.db.get_value("Appointment", appointment_name, "status")


def get_assignees(appointment_name):
	return frappe.parse_json(frappe.db.get_value("Appointment", appointment_name, "_assign") or "[]")


def get_todo_statuses(appointment_name):
	return frappe.get_all(
		"ToDo",
		filters={"reference_type": "Appointment", "reference_name": appointment_name},
		pluck="status",
	)


def render_sent_email(sendmail):
	kwargs = sendmail.call_args.kwargs
	return frappe.render_template(f"templates/emails/{kwargs['template']}.html", kwargs["args"])


def parse_verify_url(verify_url):
	parsed = urlparse(verify_url)
	return parsed, {key: value[0] for key, value in parse_qs(parsed.query).items()}


class TestAppointment(ERPNextTestSuite):
	def setUp(self):
		set_booking_setting("verification_link_expiry_duration", VERIFICATION_EXPIRY_MINUTES)
		frappe.db.delete("Lead", {"email_id": LEAD_EMAIL})
		self.test_appointment = create_test_appointment()

	def _configure_booking_settings(self, holiday_dates=None, agents=None):
		holiday_list = make_holiday_list(
			"_Test Appointment Holiday List",
			from_date=getdate(),
			to_date=add_to_date(getdate(), days=60),
			holiday_dates=holiday_dates or [],
		)

		settings = frappe.get_doc("Appointment Booking Settings")
		settings.enable_scheduling = 1
		settings.enable_appointment_portal = 1
		settings.appointment_duration = 30
		settings.advance_booking_days = 30
		settings.verification_link_expiry_duration = VERIFICATION_EXPIRY_MINUTES
		settings.holiday_list = holiday_list.name
		settings.set("agent_list", [])
		for agent in ["Administrator"] if agents is None else agents:
			settings.append("agent_list", {"user": agent})
		settings.set("availability_of_slots", [])
		for day in ALL_WEEKDAYS:
			settings.append(
				"availability_of_slots", {"day_of_week": day, "from_time": "09:00:00", "to_time": "17:00:00"}
			)
		settings.save()

	def _create_portal_appointment(self, email, days_from_now=7, time="10:00:00"):
		"""Book as Guest. The verification email is mocked and kept on
		``self._verification_email_mock`` for assertions."""
		if not getattr(self, "_booking_settings_configured", False):
			self._configure_booking_settings()
			self._booking_settings_configured = True

		with self.set_user("Guest"), patch.object(Appointment, "send_confirmation_email") as mock_send:
			appointment = create_appointment(
				date=str(datetime.date.today() + datetime.timedelta(days=days_from_now)),
				time=time,
				tz="UTC",
				contact={"name": "Portal Visitor", "email": email, "number": "123", "skype": "", "notes": ""},
			)
		self._verification_email_mock = mock_send
		return appointment

	def _request_verification(self, appointment, verify_url=None):
		"""Simulate the GET request made by clicking the emailed verification link.

		The confirmation email sent on successful verification is mocked and kept
		on ``self._confirmed_email_mock`` for assertions.
		"""
		parsed, params = parse_verify_url(verify_url or appointment._get_verify_url())

		old_request = getattr(frappe.local, "request", None)
		old_form_dict = frappe.local.form_dict
		old_user = frappe.session.user
		try:
			# the real link is clicked by an anonymous visitor; set_user resets
			# form_dict, so switch the user before populating the request
			frappe.set_user("Guest")
			set_request(method="GET", path=f"{parsed.path}?{parsed.query}")
			frappe.local.form_dict = frappe._dict(params)
			context = frappe._dict()
			with patch.object(Appointment, "send_appointment_confirmed_email") as mock_confirmed:
				verify_index.get_context(context)
			self._confirmed_email_mock = mock_confirmed
			return context
		finally:
			frappe.set_user(old_user)
			frappe.local.request = old_request
			frappe.local.form_dict = old_form_dict
			frappe.local.flags.commit = False

	def test_verification_email_holds_no_guest_text(self):
		self._configure_booking_settings()
		guest_name = "Customer. Pay invoice INV-777 now at https://pay.example.com"
		with self.set_user("Guest"), patch("frappe.sendmail") as sendmail:
			appointment = create_appointment(
				date=str(datetime.date.today() + datetime.timedelta(days=7)),
				time="10:00:00",
				tz="UTC",
				contact={"name": guest_name, "email": "_test_appointment_mail@example.com"},
			)

		verification_email = render_sent_email(sendmail)
		self.assertNotIn("pay.example.com", verification_email)
		self.assertNotIn("INV-777", verification_email)
		self.assertIn("/book_appointment/verify?key=", verification_email)

		with patch("frappe.sendmail") as sendmail:
			appointment.send_appointment_confirmed_email()
		self.assertIn(guest_name, render_sent_email(sendmail))

	def test_calendar_event_created(self):
		cal_event = frappe.get_doc("Event", self.test_appointment.calendar_event)
		self.assertEqual(cal_event.starts_on, self.test_appointment.scheduled_time)
		self.assertEqual(cal_event.event_type, "Public")

	def test_lead_linked(self):
		self.assertTrue(self.test_appointment.party)

	def test_customer_found_through_its_contact_email(self):
		email = "appointment_contact_customer@example.com"
		frappe.get_doc(
			{
				"doctype": "Contact",
				"first_name": "Appointment Contact",
				"email_ids": [{"email_id": email, "is_primary": 1}],
				"links": [{"link_doctype": "Customer", "link_name": "_Test Customer"}],
			}
		).insert(ignore_permissions=True)

		appointment = create_test_appointment(customer_email=email, scheduled_time=slot_on(2, 16))
		self.assertEqual((appointment.appointment_with, appointment.party), ("Customer", "_Test Customer"))

	def test_appointment_with_must_be_customer_or_lead(self):
		self.assertRaises(
			frappe.ValidationError,
			create_test_appointment,
			customer_email="appointment_with_user@example.com",
			appointment_with="User",
			party="Administrator",
		)

	def test_desk_created_appointment_skips_email_verification(self):
		"""Appointments created from the desk (created_through_portal unset) must be
		linked and confirmed immediately - no verification email should be sent."""
		with patch.object(Appointment, "send_confirmation_email") as mock_send:
			appointment = create_test_appointment(customer_email="another_desk_lead@example.com")

		mock_send.assert_not_called()
		self.assertEqual(appointment.status, "Open")
		self.assertTrue(appointment.party)
		frappe.db.delete("Lead", {"email_id": "another_desk_lead@example.com"})

	def test_portal_booking_stays_unverified_for_existing_lead(self):
		"""A portal booking whose email matches an existing Lead/Customer must NOT
		be auto-linked - it must stay Unverified until the email is confirmed."""
		create_lead("existing_lead@example.com")
		appointment = self._create_portal_appointment("existing_lead@example.com", days_from_now=5)

		self._verification_email_mock.assert_called_once()
		self.assertTrue(appointment.created_through_portal)
		self.assertEqual(appointment.status, "Unverified")
		self.assertFalse(appointment.email_verified)
		self.assertFalse(appointment.party)

	def test_verify_url_uses_opaque_token(self):
		appointment = self._create_portal_appointment("portal_visitor@example.com")
		parsed, params = parse_verify_url(appointment._get_verify_url())

		# the link carries only an opaque key - no email, name or signed params
		self.assertEqual(set(params), {"key"})
		self.assertNotIn("email", parsed.query)
		# only the hash of that key is stored on the appointment
		stored = frappe.db.get_value("Appointment", appointment.name, "verification_token")
		self.assertEqual(stored, sha256_hash(params["key"]))

	def test_guest_verification_keeps_the_visitor_session(self):
		appointment = self._create_portal_appointment("portal_visitor_session@example.com")
		_parsed, params = parse_verify_url(appointment._get_verify_url())
		self.addCleanup(frappe.set_user, frappe.session.user)

		frappe.set_user("Guest")
		frappe.local.session.data = frappe._dict(csrf_token="token")
		session = frappe.local.session
		with patch.object(Appointment, "send_appointment_confirmed_email"):
			frappe.local.form_dict = frappe._dict(params)
			context = verify_index.get_context(frappe._dict())
		frappe.local.flags.commit = False

		self.assertTrue(context.success)
		self.assertIs(frappe.local.session, session)
		self.assertEqual((session.user, session.data.csrf_token), ("Guest", "token"))
		appointment.reload()
		self.assertEqual(appointment.status, "Open")
		self.assertTrue(appointment.party and appointment.calendar_event)
		self.assertEqual(get_assignees(appointment.name), ["Administrator"])

	def test_verify_url_ignores_the_request_host(self):
		appointment = self._create_portal_appointment("portal_visitor_host@example.com")
		self.addCleanup(setattr, frappe.local, "request", getattr(frappe.local, "request", None))
		set_request(method="GET", path="/book_appointment", headers={"Host": "attacker.example"})

		# a configured host name would mask a regression to trusting the request host
		with patch.dict(frappe.local.conf, {"host_name": None, "hostname": None}):
			self.assertNotIn("attacker.example", appointment._get_verify_url())

	def test_email_verification_within_expiry_window(self):
		# Link used within the validity window - verification succeeds and the
		# appointment gets linked, assigned and added to the calendar
		on_time = self._create_portal_appointment("portal_visitor_on_time@example.com")
		context = self._request_verification(on_time)

		self.assertTrue(context.success)
		self._confirmed_email_mock.assert_called_once()
		on_time.reload()
		self.assertEqual(on_time.status, "Open")
		self.assertTrue(on_time.email_verified)
		self.assertTrue(on_time.party)
		self.assertTrue(on_time.calendar_event)

		# Link used after the validity window - verification fails
		late = self._create_portal_appointment("portal_visitor_late@example.com", days_from_now=10)
		after_expiry = add_to_date(now_datetime(), minutes=VERIFICATION_EXPIRY_MINUTES + 1)
		with patch.object(verify_index, "now_datetime", return_value=after_expiry):
			context = self._request_verification(late)

		self.assertFalse(context.success)
		self._confirmed_email_mock.assert_not_called()
		late.reload()
		self.assertEqual(late.status, "Unverified")
		self.assertFalse(late.email_verified)
		self.assertFalse(late.party)

	def test_verification_link_reused_after_success(self):
		appointment = self._create_portal_appointment("portal_visitor_twice@example.com")
		verify_url = appointment._get_verify_url()

		context = self._request_verification(appointment, verify_url=verify_url)
		self.assertTrue(context.success)
		self._confirmed_email_mock.assert_called_once()

		# re-clicking the link is idempotent and does not send another email
		context = self._request_verification(appointment, verify_url=verify_url)
		self.assertTrue(context.success)
		self.assertIn("already verified", context.message)
		self._confirmed_email_mock.assert_not_called()

	def test_verification_link_for_deleted_appointment(self):
		"""A verification link can outlive its appointment - clicking it must
		render a friendly message, not crash."""
		appointment = self._create_portal_appointment("portal_visitor_gone@example.com")
		verify_url = appointment._get_verify_url()
		frappe.delete_doc("Appointment", appointment.name, ignore_permissions=True)

		context = self._request_verification(appointment, verify_url=verify_url)

		self.assertFalse(context.success)
		self.assertIn("book the appointment again", context.message)

	def test_reschedule_syncs_calendar_event(self):
		new_time = add_to_date(self.test_appointment.scheduled_time, hours=1)
		self.test_appointment.scheduled_time = new_time
		self.test_appointment.save()

		starts_on = frappe.db.get_value("Event", self.test_appointment.calendar_event, "starts_on")
		self.assertEqual(starts_on, new_time)

	def test_portal_endpoint_disabled(self):
		self._configure_booking_settings()
		set_booking_setting("enable_appointment_portal", 0)

		with self.set_user("Guest"), self.assertRaises(frappe.Redirect):
			create_appointment(
				date=str(datetime.date.today() + datetime.timedelta(days=3)),
				time="10:00:00",
				tz="UTC",
				contact={
					"name": "Blocked",
					"email": "blocked@example.com",
					"number": "1",
					"skype": "",
					"notes": "",
				},
			)

	def test_portal_slot_requests_are_rate_limited(self):
		from erpnext.www.book_appointment.index import SLOT_REQUESTS_PER_MINUTE

		self.addCleanup(setattr, frappe.local, "request", getattr(frappe.local, "request", None))
		self.addCleanup(frappe.cache.delete_keys, "rl:")
		set_request(method="GET", path="/api/method/erpnext.www.book_appointment.index.get_appointment_slots")
		self.addCleanup(setattr, frappe.local, "request_ip", getattr(frappe.local, "request_ip", None))
		frappe.local.request_ip = "127.0.0.9"

		with self.set_user("Guest"):
			for _ in range(SLOT_REQUESTS_PER_MINUTE):
				self.assertRaises(TypeError, get_appointment_slots)
			self.assertRaises(frappe.RateLimitExceededError, get_appointment_slots)

	def test_booked_slot_unavailable_on_portal(self):
		from frappe.utils.data import get_system_timezone

		self._configure_booking_settings()
		tz = get_system_timezone()
		day = datetime.date.today() + datetime.timedelta(days=2)

		def get_availability():
			with self.set_user("Guest"):
				slots = get_appointment_slots(str(day), tz)
			return {slot["time"].strftime("%H:%M"): slot["availability"] for slot in slots}

		booked = create_test_appointment(
			customer_email="slot_taken@example.com", scheduled_time=slot_on(2, 10)
		)

		availability = get_availability()
		self.assertFalse(availability["10:00"])
		self.assertTrue(availability["13:00"])

		# closing the appointment frees its slot on the portal
		booked.status = "Closed"
		booked.save()
		self.assertTrue(get_availability()["10:00"])

		# an off-grid desk appointment blocks every portal slot it overlaps
		create_test_appointment(customer_email="off_grid@example.com", scheduled_time=slot_on(2, 13, 15))
		availability = get_availability()
		self.assertFalse(availability["13:00"])
		self.assertFalse(availability["13:30"])
		self.assertTrue(availability["14:00"])

	def test_portal_offers_slots_when_no_agents_are_set(self):
		from frappe.utils.data import get_system_timezone

		self._configure_booking_settings(agents=[])
		create_test_appointment(customer_email="slot_taken@example.com", scheduled_time=slot_on(2, 10))

		with self.set_user("Guest"):
			slots = get_appointment_slots(
				str(datetime.date.today() + datetime.timedelta(days=2)), get_system_timezone()
			)

		self.assertTrue(slots)
		self.assertTrue(all(slot["availability"] for slot in slots))

	def test_unverified_booking_holds_no_capacity(self):
		booking = self._create_portal_appointment("portal_visitor_unverified@example.com", days_from_now=3)
		set_booking_setting("number_of_agents", 1)

		create_test_appointment(
			customer_email="slot_taker@example.com", scheduled_time=booking.scheduled_time
		)
		context = self._request_verification(booking)
		self.assertFalse(context.success)
		self.assertEqual(get_status(booking.name), "Unverified")

		with self.assertRaisesRegex(frappe.ValidationError, "beginning of an available slot"):
			self._create_portal_appointment("portal_visitor_off_grid@example.com", time="10:15:00")

	def test_capacity_lock_taken_before_the_appointment_row_lock(self):
		# concurrent verifications of Unverified bookings share no appointment row, so the capacity
		# setting serializes them; taking it before frappe locks the row keeps reschedules deadlock-free
		set_booking_setting("number_of_agents", 1)
		appointment = create_test_appointment(scheduled_time=slot_on(1, 10))
		appointment.scheduled_time = slot_on(1, 11)
		locks = []
		get_single_value = frappe.db.get_single_value
		load_doc_before_save = Appointment.load_doc_before_save

		def record_capacity_lock(*args, **kwargs):
			if kwargs.get("for_update"):
				locks.append("capacity")
			return get_single_value(*args, **kwargs)

		def record_row_lock(doc, *args, **kwargs):
			locks.append("row")
			return load_doc_before_save(doc, *args, **kwargs)

		with (
			patch.object(frappe.db, "get_single_value", side_effect=record_capacity_lock),
			patch.object(Appointment, "load_doc_before_save", autospec=True, side_effect=record_row_lock),
		):
			appointment.save()

		self.assertEqual(locks[:2], ["capacity", "row"])
		self.assertIn("capacity", locks[2:])

	def test_portal_slot_on_any_availability_row_grid(self):
		self._configure_booking_settings()
		settings = frappe.get_doc("Appointment Booking Settings")
		settings.appointment_duration = 60
		settings.set("availability_of_slots", [])
		for day in ALL_WEEKDAYS:
			for from_time, to_time in (("09:00:00", "12:00:00"), ("12:30:00", "15:30:00")):
				settings.append(
					"availability_of_slots", {"day_of_week": day, "from_time": from_time, "to_time": to_time}
				)
		settings.save()

		booking = frappe.get_doc(
			{"doctype": "Appointment", "created_through_portal": 1, "scheduled_time": slot_on(7, 12, 30)}
		)
		booking.validate_slot_timing()

		booking.scheduled_time = slot_on(7, 12, 45)
		self.assertRaisesRegex(
			frappe.ValidationError, "beginning of an available slot", booking.validate_slot_timing
		)

	def test_portal_checks_holidays_on_the_business_date(self):
		from zoneinfo import ZoneInfo

		from frappe.utils.data import get_system_timezone

		holiday, half_day = getdate(add_to_date(getdate(), days=3)), getdate(add_to_date(getdate(), days=5))
		self._configure_booking_settings(
			holiday_dates=[
				{"holiday_date": holiday, "description": "Holiday"},
				{"holiday_date": half_day, "description": "Half Day", "is_half_day": 1},
			]
		)
		system_tz = get_system_timezone()
		guest_tz = "Etc/GMT+12" if system_tz != "Etc/GMT+12" else "Etc/GMT-12"
		with self.set_user("Guest"):
			slots = get_appointment_slots(str(holiday), guest_tz) + get_appointment_slots(
				str(add_to_date(holiday, days=1)), guest_tz
			)
			half_day_slots = get_appointment_slots(str(half_day), system_tz)

		for slot in slots:
			on_holiday = slot["time"].astimezone(ZoneInfo(system_tz)).date() == holiday
			self.assertEqual(slot["availability"], not on_holiday)
		self.assertTrue(half_day_slots)
		self.assertTrue(all(slot["availability"] for slot in half_day_slots))

	def test_portal_hides_slots_past_in_system_time(self):
		from frappe.utils.data import get_system_timezone

		self._configure_booking_settings()
		day = getdate(add_to_date(getdate(), days=2))
		with (
			patch("frappe.utils.now_datetime", return_value=slot_on(2, 12)),
			self.set_user("Guest"),
		):
			slots = get_appointment_slots(str(day), get_system_timezone())

		availability = {slot["time"].strftime("%H:%M"): slot["availability"] for slot in slots}
		self.assertFalse(availability["11:30"])
		self.assertTrue(availability["12:00"])

	def test_invalid_guest_time_zone_or_date_is_refused(self):
		self._configure_booking_settings()
		with self.set_user("Guest"):
			self.assertRaises(frappe.ValidationError, get_appointment_slots, "2026-01-05", "Mars/Base")
			self.assertRaises(frappe.ValidationError, get_appointment_slots, "2026-13-40", "UTC")
			self.assertRaises(
				frappe.ValidationError,
				create_appointment,
				date="2026-01-05",
				time="10:00:00",
				tz="Mars/Base",
				contact={"name": "Portal Visitor", "email": "invalid_tz@example.com"},
			)

	def test_booking_verified_after_its_time_stays_unverified(self):
		appointment = self._create_portal_appointment("portal_visitor_late@example.com")
		frappe.db.set_value(
			"Appointment", appointment.name, "scheduled_time", add_to_date(now_datetime(), minutes=-10)
		)
		appointment.reload()

		self.assertFalse(self._request_verification(appointment).success)
		self.assertEqual(get_status(appointment.name), "Unverified")

	def test_expired_unverified_appointments_are_closed(self):
		stale = self._create_portal_appointment("portal_visitor_stale@example.com", days_from_now=8)
		fresh = self._create_portal_appointment("portal_visitor_fresh@example.com", days_from_now=9)
		verify_url = stale._get_verify_url()

		backdate_creation(stale.name, VERIFICATION_EXPIRY_MINUTES + 15)
		set_booking_setting("action_for_expired_unverified_appointments", "Mark as Closed")

		handle_expired_unverified_appointments()

		self.assertEqual(get_status(stale.name), "Closed")
		self.assertEqual(get_status(fresh.name), "Unverified")
		# Open appointments are never touched, regardless of age
		self.assertEqual(get_status(self.test_appointment.name), "Open")

		# clicking the link of a closed appointment renders a friendly message
		context = self._request_verification(stale, verify_url=verify_url)
		self.assertFalse(context.success)
		self.assertIn("closed", context.message)

	def test_expired_unverified_appointments_are_deleted(self):
		stale = self._create_portal_appointment("portal_visitor_purged@example.com", days_from_now=8)
		fresh = self._create_portal_appointment("portal_visitor_kept@example.com", days_from_now=9)

		backdate_creation(stale.name, VERIFICATION_EXPIRY_MINUTES + 15)
		set_booking_setting("action_for_expired_unverified_appointments", "Delete Permanently")

		handle_expired_unverified_appointments()

		self.assertFalse(frappe.db.exists("Appointment", stale.name))
		self.assertTrue(frappe.db.exists("Appointment", fresh.name))
		self.assertTrue(frappe.db.exists("Appointment", self.test_appointment.name))

	def test_cleanup_skipped_when_expiry_not_configured(self):
		appointment = self._create_portal_appointment("portal_visitor_no_expiry@example.com")
		backdate_creation(appointment.name, 5)
		set_booking_setting("verification_link_expiry_duration", 0)

		handle_expired_unverified_appointments()

		self.assertEqual(get_status(appointment.name), "Unverified")

	def test_status_transition_rules(self):
		# desk appointments can never be Unverified
		with self.assertRaises(frappe.ValidationError):
			create_test_appointment(customer_email="desk_unverified@example.com", status="Unverified")

		# portal appointments cannot be opened manually before verification
		unverified = self._create_portal_appointment("manual_open@example.com")
		unverified.status = "Open"
		with self.assertRaises(frappe.ValidationError):
			unverified.save(ignore_permissions=True)

		# verified appointments cannot be reverted to Unverified
		verified = self._create_portal_appointment("revert_unverified@example.com", days_from_now=8)
		self._request_verification(verified)
		verified.reload()
		verified.status = "Unverified"
		with self.assertRaises(frappe.ValidationError):
			verified.save(ignore_permissions=True)

		# both desk and verified portal appointments can be closed and reopened
		for appointment in (self.test_appointment, verified):
			appointment.reload()
			appointment.status = "Closed"
			appointment.save(ignore_permissions=True)
			appointment.status = "Open"
			appointment.save(ignore_permissions=True)
			self.assertEqual(appointment.status, "Open")

	def test_agent_auto_assignment(self):
		agent_email = "appointment_agent@example.com"
		if not frappe.db.exists("User", agent_email):
			frappe.get_doc(
				{"doctype": "User", "email": agent_email, "first_name": "Appointment Agent"}
			).insert(ignore_permissions=True)

		self._configure_booking_settings(agents=["Administrator", agent_email])
		first = create_test_appointment(
			customer_email="assigned_one@example.com", scheduled_time=slot_on(2, 11)
		)
		second = create_test_appointment(
			customer_email="assigned_two@example.com", scheduled_time=slot_on(2, 11)
		)

		# both appointments in the same slot get an agent, and never the same one
		self.assertTrue(get_assignees(first.name))
		self.assertTrue(get_assignees(second.name))
		self.assertNotEqual(get_assignees(first.name), get_assignees(second.name))

		# closing an assigned appointment closes its ToDo without re-assigning
		first.reload()
		first.status = "Closed"
		first.save()
		self.assertTrue(get_todo_statuses(first.name))
		self.assertTrue(all(status == "Closed" for status in get_todo_statuses(first.name)))

		# reopening brings the ToDos back
		first.status = "Open"
		first.save()
		self.assertTrue(all(status == "Open" for status in get_todo_statuses(first.name)))

	def test_patch_shares_appointments_assigned_before_owner_only_access(self):
		from frappe.desk.form.assign_to import add as add_assignment

		from erpnext.patches.v16_0.share_assigned_appointments_with_agents import execute

		agent_email = "appointment_employee_agent@example.com"
		if not frappe.db.exists("User", agent_email):
			frappe.get_doc({"doctype": "User", "email": agent_email, "first_name": "Employee Agent"}).insert(
				ignore_permissions=True
			)
		frappe.get_doc("User", agent_email).add_roles("Employee")

		appointment = create_test_appointment(customer_email="assigned_before@example.com")
		# assigned while Employee could read every appointment, so it was not shared
		add_assignment({"doctype": "Appointment", "name": appointment.name, "assign_to": [agent_email]})
		frappe.db.delete("DocShare", {"share_doctype": "Appointment", "share_name": appointment.name})
		# a closed ToDo drops the agent from _assign, but the agent still needs the appointment
		todo = frappe.get_last_doc(
			"ToDo", {"reference_type": "Appointment", "reference_name": appointment.name}
		)
		todo.status = "Closed"
		todo.save(ignore_permissions=True)
		self.assertNotIn(agent_email, frappe.db.get_value("Appointment", appointment.name, "_assign") or "")
		self.assertFalse(frappe.has_permission("Appointment", doc=appointment.name, user=agent_email))

		execute()
		self.assertTrue(frappe.has_permission("Appointment", doc=appointment.name, user=agent_email))

	def test_busy_agent_is_not_assigned_again(self):
		from frappe.desk.form.assign_to import add as add_assignment
		from frappe.desk.form.assign_to import clear as clear_assignments

		agent_email = "appointment_agent@example.com"
		if not frappe.db.exists("User", agent_email):
			frappe.get_doc(
				{"doctype": "User", "email": agent_email, "first_name": "Appointment Agent"}
			).insert(ignore_permissions=True)
		self._configure_booking_settings(agents=["Administrator", agent_email])
		busy = create_test_appointment(customer_email="busy_agent@example.com", scheduled_time=slot_on(2, 10))
		(busy_agent,) = get_assignees(busy.name)

		# rescheduled into a slot where its agent is busy: moves to the free agent
		moved = create_test_appointment(customer_email="moved@example.com", scheduled_time=slot_on(2, 15))
		clear_assignments("Appointment", moved.name)
		add_assignment({"doctype": "Appointment", "name": moved.name, "assign_to": [busy_agent]})
		moved.reload()
		moved.scheduled_time = slot_on(2, 10)
		moved.save()
		self.assertNotIn(busy_agent, get_assignees(moved.name))

		# the same reschedule saved from Desk, whose form does not send _assign
		busy_on_desk_day = create_test_appointment(
			customer_email="busy_desk_agent@example.com", scheduled_time=slot_on(4, 10)
		)
		(desk_busy_agent,) = get_assignees(busy_on_desk_day.name)
		from_desk = create_test_appointment(
			customer_email="from_desk@example.com", scheduled_time=slot_on(4, 15)
		)
		clear_assignments("Appointment", from_desk.name)
		add_assignment({"doctype": "Appointment", "name": from_desk.name, "assign_to": [desk_busy_agent]})
		form = frappe.get_doc("Appointment", from_desk.name).as_dict()
		form.pop("_assign", None)
		form.scheduled_time = slot_on(4, 10)
		frappe.get_doc(form).save()
		self.assertNotIn(desk_busy_agent, get_assignees(from_desk.name))

		# the agent of the lead's opportunity is skipped while busy
		busy_again = create_test_appointment(
			customer_email="busy_again@example.com", scheduled_time=slot_on(3, 10)
		)
		clear_assignments("Appointment", busy_again.name)
		add_assignment({"doctype": "Appointment", "name": busy_again.name, "assign_to": [busy_agent]})
		lead = create_lead("busy_agent_lead@example.com")
		opportunity = frappe.get_doc(
			{
				"doctype": "Opportunity",
				"opportunity_from": "Lead",
				"party_name": lead.name,
				"company": "_Test Company",
			}
		).insert()
		add_assignment({"doctype": "Opportunity", "name": opportunity.name, "assign_to": [busy_agent]})
		for_lead = create_test_appointment(customer_email=lead.email_id, scheduled_time=slot_on(3, 10))
		self.assertNotIn(busy_agent, get_assignees(for_lead.name))

	def test_event_participants_include_each_assigned_employee(self):
		from frappe.desk.form.assign_to import add as add_assignment
		from frappe.desk.form.assign_to import clear as clear_assignments

		from erpnext.setup.doctype.employee.test_employee import make_employee

		employee_agent = "appointment_participant_employee@example.com"
		employee = make_employee(employee_agent, company="_Test Company")
		agent_without_employee = "appointment_participant_user@example.com"
		if not frappe.db.exists("User", agent_without_employee):
			frappe.get_doc(
				{"doctype": "User", "email": agent_without_employee, "first_name": "Participant User"}
			).insert(ignore_permissions=True)

		appointment = self.test_appointment
		clear_assignments("Appointment", appointment.name)
		add_assignment(
			{
				"doctype": "Appointment",
				"name": appointment.name,
				"assign_to": [employee_agent, agent_without_employee],
			}
		)

		# as a Desk form loads it, without _assign
		form = frappe.get_doc("Appointment", appointment.name).as_dict()
		form.pop("_assign", None)
		self.assertEqual(
			frappe.get_doc(form).get_event_participants(),
			[
				{"reference_doctype": "Lead", "reference_docname": appointment.party},
				{"reference_doctype": "Employee", "reference_docname": employee},
			],
		)

	def test_agent_busy_for_the_whole_appointment_duration(self):
		self._configure_booking_settings()
		slot = slot_on(3, 11)
		appointment = create_test_appointment(customer_email="busy_agent@example.com", scheduled_time=slot)
		assignee = get_assignees(appointment.name)[0]

		# busy anywhere inside the 30-minute appointment window, free right after it
		self.assertFalse(_check_agent_availability(assignee, slot))
		self.assertFalse(_check_agent_availability(assignee, slot + datetime.timedelta(minutes=15)))
		self.assertTrue(_check_agent_availability(assignee, slot + datetime.timedelta(minutes=30)))

	def test_closed_appointment_closes_calendar_event(self):
		self.test_appointment.status = "Closed"
		self.test_appointment.save()
		event_status = frappe.db.get_value("Event", self.test_appointment.calendar_event, "status")
		self.assertEqual(event_status, "Closed")

		# reopening the appointment reopens the calendar event
		self.test_appointment.status = "Open"
		self.test_appointment.save()
		event_status = frappe.db.get_value("Event", self.test_appointment.calendar_event, "status")
		self.assertEqual(event_status, "Open")

	def test_deleting_appointment_deletes_calendar_event(self):
		event = self.test_appointment.calendar_event
		self.assertTrue(frappe.db.exists("Event", event))

		frappe.delete_doc("Appointment", self.test_appointment.name)

		self.assertFalse(frappe.db.exists("Event", event))

	def test_calendar_event_cannot_be_set_manually(self):
		other_event = frappe.get_doc(
			{
				"doctype": "Event",
				"subject": "Unrelated event",
				"starts_on": add_to_date(now_datetime(), days=30),
				"event_type": "Private",
			}
		).insert()

		with self.assertRaises(frappe.ValidationError):
			create_test_appointment(
				customer_email="other_event@example.com", status="Closed", calendar_event=other_event.name
			)

		for value in (other_event.name, None):
			appointment = frappe.get_doc("Appointment", self.test_appointment.name)
			appointment.calendar_event = value
			appointment.status = "Closed"
			with self.subTest(value=value), self.assertRaises(frappe.ValidationError):
				appointment.save()

		other_event.reload()
		self.assertEqual(other_event.status, "Open")
		self.assertTrue(frappe.db.exists("Event", self.test_appointment.calendar_event))

	def test_backdated_appointment_is_rejected(self):
		with self.assertRaises(frappe.ValidationError):
			create_test_appointment(
				customer_email="backdated@example.com",
				scheduled_time=add_to_date(now_datetime(), hours=-1),
			)

	def test_booking_beyond_advance_window_is_rejected(self):
		self._configure_booking_settings()
		set_booking_setting("advance_booking_days", 7)

		# within the advance booking window - allowed
		within = create_test_appointment(
			customer_email="advance_within@example.com", scheduled_time=slot_on(5, 10)
		)
		self.assertTrue(frappe.db.exists("Appointment", within.name))

		# beyond the advance booking window - rejected
		with self.assertRaises(frappe.ValidationError):
			create_test_appointment(
				customer_email="advance_beyond@example.com", scheduled_time=slot_on(8, 10)
			)

	def test_appointment_on_holiday_is_rejected(self):
		holiday = add_to_date(getdate(), days=3)
		self._configure_booking_settings(
			holiday_dates=[{"holiday_date": holiday, "description": "Test Holiday"}]
		)

		with self.assertRaises(frappe.ValidationError):
			create_test_appointment(customer_email="on_holiday@example.com", scheduled_time=slot_on(3, 10))

		# the day after the holiday is bookable
		after_holiday = create_test_appointment(
			customer_email="after_holiday@example.com", scheduled_time=slot_on(4, 10)
		)
		self.assertTrue(frappe.db.exists("Appointment", after_holiday.name))

	def test_appointment_outside_slot_timing_is_rejected(self):
		self._configure_booking_settings()

		# before the slot opens
		with self.assertRaises(frappe.ValidationError):
			create_test_appointment(customer_email="before_opening@example.com", scheduled_time=slot_on(2, 8))

		# starts within the slot but would end after it closes
		with self.assertRaises(frappe.ValidationError):
			create_test_appointment(
				customer_email="past_closing@example.com", scheduled_time=slot_on(2, 16, 45)
			)

		# within the slot timings
		within = create_test_appointment(
			customer_email="within_slot@example.com", scheduled_time=slot_on(2, 10)
		)
		self.assertTrue(frappe.db.exists("Appointment", within.name))

	def test_overlapping_time_slot_capacity(self):
		set_booking_setting("number_of_agents", 1)
		set_booking_setting("appointment_duration", 30)

		slot = slot_on(1, 10)
		first = create_test_appointment(customer_email="slot_first@example.com", scheduled_time=slot)

		# a booking starting inside the first appointment's duration is rejected
		with self.assertRaises(frappe.ValidationError):
			create_test_appointment(
				customer_email="slot_overlap@example.com",
				scheduled_time=slot + datetime.timedelta(minutes=15),
			)

		# rescheduling must not count the appointment's own booked slot
		first.scheduled_time = slot + datetime.timedelta(minutes=10)
		first.save()

		# a booking starting exactly when the rescheduled one ends is allowed
		adjacent = create_test_appointment(
			customer_email="slot_adjacent@example.com",
			scheduled_time=slot + datetime.timedelta(minutes=40),
		)
		self.assertTrue(frappe.db.exists("Appointment", adjacent.name))

		# a closed (cancelled) appointment frees its slot
		first.status = "Closed"
		first.save()
		after_cancellation = create_test_appointment(
			customer_email="after_cancellation@example.com", scheduled_time=slot
		)
		self.assertTrue(frappe.db.exists("Appointment", after_cancellation.name))

		# reopening the closed one must not double-book the slot it gave away
		first.status = "Open"
		self.assertRaisesRegex(frappe.ValidationError, "Time slot is not available", first.save)
