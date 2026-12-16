import json

import frappe
from frappe.tests import IntegrationTestCase
from frappe.utils import add_to_date, now_datetime

from erpnext.sms_gateway import api, gateway, links
from erpnext.sms_gateway import numbers as nums
from erpnext.sms_gateway.providers import nextsms, stand_in


def msg(name):
	return frappe.get_doc("SMS List", name)


def make_due(name):
	frappe.db.set_value("SMS List", name, {"next_try_at": add_to_date(now_datetime(), minutes=-1)})


def fresh_settings(case):
	"""Read settings from the database, not the cache shared with a running bench."""
	from unittest import mock
	fn = lambda: frappe.get_doc("SMS Gateway Settings")
	for target in ("erpnext.sms_gateway.gateway.settings", "erpnext.sms_gateway.links.settings"):
		p = mock.patch(target, fn)
		p.start()
		case.addCleanup(p.stop)


class SMSGatewayTestCase(IntegrationTestCase):
	def setUp(self):
		frappe.set_user("Administrator")
		fresh_settings(self)
		stand_in.reset()
		s = frappe.get_doc("SMS Gateway Settings")
		s.enabled = 1
		s.set("providers", [{"provider": "Stand-in", "usage": "Default"}])  # tests never touch real providers
		s.retries = 3
		s.status_checks = 6
		s.save()
		frappe.clear_cache()
		self.provider = "Stand-in"

	def tearDown(self):
		frappe.set_user("Administrator")
		frappe.db.rollback()

	def send_one(self, number="0700 100 101", text="hello"):
		return gateway.queue_sms([{"number": number, "typed": 1}], text)[0]


class TestNumbers(IntegrationTestCase):
	def test_T001_number_forms(self):
		for raw in ("0700 100 101", "+255 700 100 101", "255700100101", "700100101", "0255700100101"[:0] or "0700-100-101"):
			self.assertEqual(nums.normalize(raw), ("+255700100101", True), raw)
		self.assertEqual(nums.normalize("12345"), ("12345", False))
		self.assertEqual(nums.provider_form("+255700100101"), "255700100101")


class TestNextSMSAdapter(IntegrationTestCase):
	"""Recorded, made-up responses only."""

	def test_T002_send_body_and_parse(self):
		prov = frappe._dict(sender_id="TESTCO")
		body = nextsms.build_send_body(prov, ["+255700100101"], "hi")
		self.assertEqual(body["messages"][0]["to"], "255700100101")
		data = {"messages": [{"to": "255700100101", "messageId": "9999", "status": {"groupName": "PENDING"}},
			{"to": "255700100102", "status": {"groupName": "REJECTED", "description": "Invalid"}}]}
		r = nextsms.parse_send_response(["+255700100101", "+255700100102"], data)
		self.assertTrue(r[0]["ok"]); self.assertEqual(r[0]["message_id"], "9999")
		self.assertFalse(r[1]["ok"]); self.assertFalse(r[1]["retryable"])

	def test_T003_status_parse(self):
		self.assertEqual(nextsms.parse_status({"results": [{"status": {"groupName": "DELIVERED"}}]}), "Delivered")
		self.assertEqual(nextsms.parse_status({"results": [{"status": {"groupName": "REJECTED"}}]}), "Undelivered")
		self.assertEqual(nextsms.parse_status({"results": []}), "Pending")


class TestSending(SMSGatewayTestCase):
	def test_T010_send_marks_sent_and_records_request(self):
		n = self.send_one()
		gateway.send_due()
		m = msg(n)
		self.assertEqual(m.status, "Sent")
		self.assertTrue(m.provider_message_id.startswith("STANDIN-"))
		self.assertEqual(stand_in.requests()[0]["numbers"], ["+255700100101"])

	def test_T020_retries(self):
		stand_in.configure(down=2)
		n = self.send_one()
		gateway.send_due()
		m = msg(n)
		self.assertEqual((m.status, m.tries), ("Queued", 1))
		make_due(n); gateway.send_due()
		self.assertEqual(msg(n).tries, 2)
		make_due(n); gateway.send_due()
		self.assertEqual(msg(n).status, "Sent")

	def test_T021_retries_run_out(self):
		stand_in.configure(down=99)
		n = self.send_one()
		for _ in range(5):
			make_due(n); gateway.send_due()
		m = msg(n)
		self.assertEqual(m.status, "Failed")
		self.assertEqual(m.tries, 4)  # one try plus 3 retries

	def test_T022_refused_number_not_retried(self):
		stand_in.configure(refuse_numbers=["+255700100101"])
		n = self.send_one()
		gateway.send_due()
		self.assertEqual(msg(n).status, "Failed")
		self.assertEqual(msg(n).tries, 0)

	def test_T023_never_second_send(self):
		n = self.send_one()
		gateway.send_due()
		before = len([r for r in stand_in.requests() if r["kind"] == "send"])
		make_due(n)
		frappe.db.set_value("SMS List", n, "status", "Queued")  # even if state is wrongly reset
		gateway.send_due()
		self.assertEqual(len([r for r in stand_in.requests() if r["kind"] == "send"]), before)

	def test_T030_status_delivered(self):
		n = self.send_one()
		gateway.send_due()
		frappe.db.set_value("SMS List", n, "next_check_at", add_to_date(now_datetime(), minutes=-1))
		gateway.check_due()
		self.assertEqual(msg(n).status, "Delivered")

	def test_T031_status_unknown_after_checks(self):
		stand_in.configure(pending=True)
		n = self.send_one()
		gateway.send_due()
		for _ in range(6):
			frappe.db.set_value("SMS List", n, "next_check_at", add_to_date(now_datetime(), minutes=-1))
			gateway.check_due()
		m = msg(n)
		self.assertEqual((m.status, m.checks_made), ("Unknown", 6))

	def test_T032_undelivered(self):
		n = self.send_one()
		gateway.send_due()
		stand_in.configure(undelivered=[msg(n).provider_message_id])
		frappe.db.set_value("SMS List", n, "next_check_at", add_to_date(now_datetime(), minutes=-1))
		gateway.check_due()
		self.assertEqual(msg(n).status, "Undelivered")

	def test_T040_message_cannot_be_edited_or_deleted(self):
		n = self.send_one()
		m = msg(n)
		m.text = "changed"
		self.assertRaises(frappe.PermissionError, m.save)
		self.assertRaises(frappe.PermissionError, lambda: frappe.get_doc({"doctype": "SMS List", "number": "1", "text": "x"}).insert())

	def test_T041_low_balance_alerts_once(self):
		stand_in.configure(balance=10)
		s = frappe.get_doc("SMS Gateway Settings"); s.low_credit_level = 1000; s.save(); frappe.clear_cache()
		before = frappe.db.count("Notification Log", {"subject": ["like", "SMS credit is low%"]})
		gateway.read_balances()
		gateway.read_balances()
		after = frappe.db.count("Notification Log", {"subject": ["like", "SMS credit is low%"]})
		users = after - before
		gateway.read_balances()
		self.assertEqual(frappe.db.count("Notification Log", {"subject": ["like", "SMS credit is low%"]}) - before, users)
		self.assertEqual(frappe.db.get_value("SMS Provider", "Stand-in", "balance"), 10)

	def test_T042_send_sms_hook_routes_through_gateway(self):
		hooks = frappe.get_hooks("send_sms")
		self.assertIn("erpnext.sms_gateway.gateway.send_sms_hook", hooks)
		from frappe.core.doctype.sms_settings.sms_settings import send_sms
		send_sms(["0700 100 102"], "via hook", success_msg=False)
		self.assertEqual(frappe.db.get_value("SMS List", {"number": "+255700100102"}, "how_made"), "Automatic")

	def test_T043_gateway_off_blocks(self):
		s = frappe.get_doc("SMS Gateway Settings"); s.enabled = 0; s.save(); frappe.clear_cache()
		self.assertRaises(frappe.ValidationError, self.send_one)


class TestTemplatesAndPermissions(SMSGatewayTestCase):
	def make_template(self, name="T-test-1"):
		t = frappe.get_doc({"doctype": "SMS Template", "template_name": name, "text": "Hello {{ doc.name }}", "kind": "Plain"})
		t.insert()
		return t

	def test_T050_author_cannot_approve(self):
		t = self.make_template()
		t.send_for_approval()
		self.assertRaises(frappe.ValidationError, t.approve)

	def test_T051_other_approver_approves_and_edit_blocked(self):
		t = self.make_template("T-test-2")
		t.send_for_approval()
		frappe.set_user("Administrator")
		frappe.db.set_value("SMS Template", t.name, "author", "someone@example.com")
		t.reload(); t.approve()
		self.assertEqual(t.status, "Approved")
		t.text = "other"
		self.assertRaises(frappe.ValidationError, t.save)

	def test_T052_only_approved_templates_render(self):
		t = self.make_template("T-test-3")
		self.assertRaises(frappe.ValidationError, t.render)

	def test_T053_sender_role_required(self):
		frappe.set_user("Guest")
		self.assertRaises(frappe.PermissionError, api.send, None, None, "[]", "x")
		frappe.set_user("Administrator")

	def test_T054_typed_number_marked_by_server(self):
		r = api.send(None, None, json.dumps([{"number": "0700 100 103"}]), "typed")
		self.assertEqual(frappe.db.get_value("SMS List", r["messages"][0], "typed_number"), 1)

	def test_T055_no_number_skipped(self):
		self.assertRaises(frappe.ValidationError, api.send, None, None, json.dumps([{"number": " "}]), "x")


class TestLinks(SMSGatewayTestCase):
	def make(self, kind="Choice", hours=6):
		lk = links.make_link(kind=kind, number="+255700100101", choices="Confirm\nDeny", hours=hours)
		return lk

	def test_T060_choice_link_one_answer(self):
		lk = self.make()
		links.submit_answer(lk.key, "Confirm")
		self.assertRaises(frappe.ValidationError, links.submit_answer, lk.key, "Deny")
		self.assertEqual(frappe.db.get_value("SMS Link", lk.name, "state"), "Answered")

	def test_T061_bad_choice_and_bad_key(self):
		lk = self.make()
		self.assertRaises(frappe.ValidationError, links.submit_answer, lk.key, "Maybe")
		self.assertRaises(frappe.PermissionError, links.submit_answer, "nope", "Confirm")

	def test_T062_expired(self):
		lk = self.make()
		frappe.db.set_value("SMS Link", lk.name, "valid_until", add_to_date(now_datetime(), hours=-1))
		self.assertRaises(frappe.ValidationError, links.submit_answer, lk.key, "Confirm")

	def test_T063_free_text_limit(self):
		lk = self.make("Free text")
		for i in range(3):
			links.submit_answer(lk.key, f"a{i}")
		self.assertRaises(frappe.ValidationError, links.submit_answer, lk.key, "a4")

	def test_T064_page_shows_only_text(self):
		lk = self.make()
		page = links.link_for_page(lk.key)
		self.assertEqual(set(page), {"state", "kind", "text", "choices"})
