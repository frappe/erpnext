import frappe
from frappe.tests import IntegrationTestCase
from frappe.utils import add_days, nowdate

from erpnext.sms_gateway import api, gateway, links, order_confirmation as oc
from erpnext.sms_gateway.providers import stand_in


def fresh_settings(case):
	"""Read settings from the database, not the cache shared with a running bench."""
	from unittest import mock
	fn = lambda: frappe.get_doc("SMS Gateway Settings")
	for target in ("erpnext.sms_gateway.gateway.settings", "erpnext.sms_gateway.links.settings"):
		p = mock.patch(target, fn)
		p.start()
		case.addCleanup(p.stop)


class TestOrderConfirmation(IntegrationTestCase):
	def setUp(self):
		frappe.set_user("Administrator")
		fresh_settings(self)
		stand_in.reset()
		if not frappe.db.get_value("Item", {"is_stock_item": 1, "disabled": 0}):
			self.skipTest("no stock item on this site")
		self.item = frappe.db.get_value("Item", {"is_stock_item": 1, "disabled": 0}, "name")
		self.company = frappe.db.get_value("Company", {}, "name")
		self.wh = frappe.db.get_value("Warehouse", {"company": self.company, "is_group": 0}, "name")
		self.customer = self.make_customer()
		self.contact = self.make_contact(self.customer, "0700 100 191")
		frappe.db.set_value("Customer", self.customer, "sms_approving_contact", self.contact)
		self.template = self.make_template()
		s = frappe.get_doc("SMS Gateway Settings")
		s.enabled = 1
		s.set("providers", [{"provider": "Stand-in", "usage": "Default"}])
		s.delivery_hold = 1
		s.order_template = self.template
		s.save()
		frappe.clear_cache()

	def tearDown(self):
		frappe.set_user("Administrator")
		frappe.db.rollback()

	def make_customer(self):
		c = frappe.get_doc({"doctype": "Customer", "customer_name": "Test Customer A Ltd",
			"customer_group": frappe.db.get_value("Customer Group", {"is_group": 0}, "name"),
			"territory": frappe.db.get_value("Territory", {"is_group": 0}, "name")})
		c.insert(ignore_permissions=True)
		return c.name

	def make_contact(self, customer, mobile):
		c = frappe.get_doc({"doctype": "Contact", "first_name": "Test Approver",
			"mobile_no": mobile, "phone_nos": [{"phone": mobile, "is_primary_mobile_no": 1}],
			"links": [{"link_doctype": "Customer", "link_name": customer}]})
		c.insert(ignore_permissions=True)
		return c.name

	def make_template(self):
		t = frappe.get_doc({"doctype": "SMS Template", "template_name": "Order confirmation (test)",
			"kind": "Choice", "choices": "Confirm\nDeny", "text": "Please confirm order {{ doc.name }}"})
		t.insert()
		frappe.db.set_value("SMS Template", t.name, {"status": "Approved", "author": "x@example.com"})
		return t.name

	def make_order(self, submit=True):
		so = frappe.get_doc({"doctype": "Sales Order", "customer": self.customer, "company": self.company,
			"transaction_date": nowdate(), "delivery_date": add_days(nowdate(), 5),
			"items": [{"item_code": self.item, "qty": 1, "rate": 100, "warehouse": self.wh,
				"delivery_date": add_days(nowdate(), 5)}]})
		so.insert(ignore_permissions=True)
		if submit:
			so.submit()
		return so

	def test_T070_submit_sends_confirmation(self):
		so = self.make_order()
		so.reload()
		self.assertEqual(so.sms_confirmation_status, "Awaiting")
		m = frappe.get_all("SMS List", filters={"reference_name": so.name}, fields=["number", "reply_link", "text"])
		self.assertEqual(len(m), 1)
		self.assertEqual(m[0].number, "+255700100191")
		self.assertIn("/sms-reply?k=", m[0].text)

	def test_T071_refused_without_approver(self):
		frappe.db.set_value("Customer", self.customer, "sms_approving_contact", None)
		self.assertRaises(frappe.ValidationError, self.make_order)

	def test_T072_delivery_hold_until_confirmed(self):
		so = self.make_order()
		dn = frappe.get_doc({"doctype": "Delivery Note", "customer": self.customer, "company": self.company,
			"items": [{"item_code": self.item, "qty": 1, "rate": 100, "warehouse": self.wh,
				"against_sales_order": so.name, "so_detail": so.items[0].name}]})
		self.assertRaises(frappe.ValidationError, dn.insert)
		lk = frappe.get_doc("SMS Link", frappe.db.get_value("SMS Link", {"reference_name": so.name}))
		links.submit_answer(lk.key, "Confirm")
		so.reload()
		self.assertEqual(so.sms_confirmation_status, "Confirmed by link")
		dn.insert()  # no longer refused

	def test_T073_deny_cancels(self):
		so = self.make_order()
		lk = frappe.db.get_value("SMS Link", {"reference_name": so.name}, "key")
		links.submit_answer(lk, "Deny")
		so.reload()
		self.assertEqual(so.sms_confirmation_status, "Denied")
		self.assertEqual(so.docstatus, 2)

	def test_T074_phone_confirmation_rules(self):
		so = self.make_order()
		self.assertRaises(frappe.PermissionError, oc.confirm_by_phone, so.name, "called")  # creator
		self.assertRaises(frappe.ValidationError, self._as_other, so.name, "")

	def _as_other(self, order, note):
		frappe.db.set_value("Sales Order", order, "owner", "other@example.com")
		return oc.confirm_by_phone(order, note)

	def test_T075_staff_number_refused_for_approver(self):
		frappe.db.set_value("User", "Administrator", "mobile_no", "0700 100 199")
		c2 = self.make_contact(self.customer, "0700 100 199")
		cust = frappe.get_doc("Customer", self.customer)
		cust.sms_approving_contact = c2
		self.assertRaises(frappe.ValidationError, cust.save)
