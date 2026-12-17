# Copyright (c) 2020, Frappe Technologies Pvt. Ltd. and Contributors
# See license.txt

from datetime import date, timedelta

import frappe
from frappe.utils import add_days, today

from erpnext.stock.doctype.delivery_note.delivery_note import make_shipment
from erpnext.tests.utils import ERPNextTestSuite


class TestShipment(ERPNextTestSuite):
	def test_shipment_from_delivery_note(self):
		delivery_note = create_test_delivery_note()
		delivery_note.submit()
		shipment = create_test_shipment([delivery_note])
		shipment.submit()
		second_shipment = make_shipment(delivery_note.name)
		self.assertEqual(second_shipment.value_of_goods, delivery_note.base_grand_total)
		self.assertEqual(len(second_shipment.shipment_delivery_note), 1)
		self.assertEqual(second_shipment.shipment_delivery_note[0].delivery_note, delivery_note.name)

	@ERPNextTestSuite.change_settings("Selling Settings", {"allow_multiple_items": 1})
	def test_shipment_from_multi_item_delivery_note(self):
		delivery_note = create_test_delivery_note(do_not_insert=True)
		company = get_shipment_company()
		create_material_receipt(get_shipment_item(company.name), company.name)
		item = delivery_note.items[0].as_dict().copy()
		item.update({"name": None, "qty": 3})
		delivery_note.append("items", item)
		delivery_note.insert()
		delivery_note.submit()

		shipment = make_shipment(delivery_note.name)

		self.assertEqual(len(shipment.shipment_delivery_note), 1)
		self.assertEqual(shipment.shipment_delivery_note[0].grand_total, delivery_note.base_grand_total)

	def test_delivery_note_rows_are_validated(self):
		delivery_note = create_test_delivery_note()
		delivery_note.submit()

		shipment = create_test_shipment([delivery_note], do_not_insert=True)
		shipment.shipment_delivery_note[0].grand_total = 250000
		shipment.value_of_goods = 0
		shipment.insert()
		self.assertEqual(shipment.shipment_delivery_note[0].grand_total, delivery_note.base_grand_total)
		self.assertEqual(shipment.value_of_goods, delivery_note.base_grand_total)
		shipment.submit()

		duplicate_row = create_test_shipment([delivery_note, delivery_note], do_not_insert=True)
		self.assertRaises(frappe.ValidationError, duplicate_row.insert)

		draft_note = create_test_delivery_note()
		self.assertRaises(frappe.ValidationError, create_test_shipment, [draft_note])

	def test_delivery_note_in_more_than_one_shipment(self):
		"""One delivery can be split into parcels or be shipped again, for example after a loss."""
		delivery_note = create_test_delivery_note()
		delivery_note.submit()

		half_value = delivery_note.base_grand_total / 2
		for _i in range(2):
			shipment = create_test_shipment([delivery_note], do_not_insert=True)
			shipment.value_of_goods = half_value
			shipment.insert()
			shipment.submit()

			# Each Shipment declares only the value of its own part of the delivery.
			self.assertEqual(shipment.value_of_goods, half_value)
			self.assertEqual(shipment.shipment_delivery_note[0].grand_total, delivery_note.base_grand_total)

	def test_calculated_value_of_goods_follows_delivery_notes(self):
		first_note = create_test_delivery_note()
		first_note.submit()
		second_note = create_test_delivery_note()
		second_note.submit()

		shipment = create_test_shipment([first_note], do_not_insert=True)
		shipment.value_of_goods = 0
		shipment.insert()
		self.assertEqual(shipment.value_of_goods, first_note.base_grand_total)

		shipment.append("shipment_delivery_note", {"delivery_note": second_note.name})
		shipment.save()
		self.assertEqual(shipment.value_of_goods, first_note.base_grand_total + second_note.base_grand_total)

		shipment.value_of_goods = 100
		shipment.save()
		shipment.remove(shipment.shipment_delivery_note[1])
		shipment.save()
		self.assertEqual(shipment.value_of_goods, 100)

	def test_shipment_to_other_customer_than_delivery_note(self):
		"""A customer can order goods and let us ship them to their own customer."""
		delivery_note = create_test_delivery_note(do_not_insert=True)
		delivery_note.customer = "_Test Customer"
		delivery_note.insert()
		delivery_note.submit()

		shipment = create_test_shipment([delivery_note])
		shipment.submit()

		self.assertNotEqual(shipment.delivery_customer, delivery_note.customer)
		self.assertEqual(shipment.docstatus, 1)

	def test_company_contact_needs_shipment_access(self):
		from frappe.core.doctype.user_permission.test_user_permission import create_user

		from erpnext.stock.doctype.shipment.shipment import get_company_contact

		user = create_user("test_shipment_contact@example.com", "Website Manager")
		frappe.set_user(user.name)
		try:
			self.assertRaises(frappe.PermissionError, get_company_contact, "Administrator")
		finally:
			frappe.set_user("Administrator")

		self.assertNotIn("gender", get_company_contact("Administrator"))

	def test_company_contact_for_user_without_user_read_access(self):
		from frappe.core.doctype.user_permission.test_user_permission import create_user

		from erpnext.stock.doctype.shipment.shipment import get_company_contact

		user = create_user("test_shipment_stock_user@example.com", "Stock Manager")
		user.db_set("phone", "9876543210")
		frappe.set_user(user.name)
		try:
			contact = get_company_contact(user.name)
		finally:
			frappe.set_user("Administrator")

		self.assertEqual(contact.full_name, user.full_name)
		self.assertEqual(contact.phone, "9876543210")

	def test_return_delivery_note_cannot_be_shipped(self):
		from erpnext.stock.doctype.delivery_note.delivery_note import make_sales_return

		delivery_note = create_test_delivery_note()
		delivery_note.submit()
		return_note = make_sales_return(delivery_note.name)
		return_note.submit()

		self.assertRaises(frappe.ValidationError, make_shipment, return_note.name)

	def test_parcel_count_and_dimensions_are_validated(self):
		delivery_note = create_test_delivery_note()
		delivery_note.submit()

		for parcel in ({"count": 0}, {"count": -3}, {"length": -10}):
			shipment = create_test_shipment([delivery_note], do_not_insert=True)
			shipment.shipment_parcel[0].update(parcel)
			self.assertRaises(frappe.ValidationError, shipment.insert)

	def test_delivery_contact_optional_for_company_destination(self):
		field = frappe.get_meta("Shipment").get_field("delivery_contact_name")
		self.assertEqual(field.mandatory_depends_on, "eval: doc.delivery_to_type !== 'Company'")

	def test_parties_addresses_and_contacts_are_validated(self):
		delivery_note = create_test_delivery_note()
		delivery_note.submit()

		missing_party = create_test_shipment([delivery_note], do_not_insert=True)
		missing_party.delivery_customer = None
		self.assertRaises(frappe.ValidationError, missing_party.insert)

		other_address = create_test_shipment([delivery_note], do_not_insert=True)
		other_address.delivery_address_name = get_shipment_company_address("_Test Company").name
		self.assertRaises(frappe.ValidationError, other_address.insert)

		past_pickup = create_test_shipment([delivery_note], do_not_insert=True)
		past_pickup.pickup_date = add_days(today(), -30)
		self.assertRaises(frappe.ValidationError, past_pickup.insert)

		shipment = create_test_shipment([delivery_note])
		self.assertEqual(
			(shipment.pickup, shipment.delivery_to), ("_Test Company", get_shipment_customer().name)
		)

		shipment.submit()
		shipment.pickup_date = add_days(today(), -30)
		self.assertRaises(frappe.ValidationError, shipment.save)

	def test_get_total_weight(self):
		shipment = frappe.new_doc("Shipment")
		shipment.extend(
			"shipment_parcel",
			[
				{"length": 5, "width": 5, "height": 5, "weight": 5, "count": 5},
				{"length": 5, "width": 5, "height": 5, "weight": 10, "count": 1},
			],
		)
		self.assertEqual(shipment.get_total_weight(), 35)


def create_test_delivery_note(do_not_insert=False):
	company = get_shipment_company()
	customer = get_shipment_customer()
	item = get_shipment_item(company.name)
	posting_date = date.today() + timedelta(days=1)

	create_material_receipt(item, company.name)
	delivery_note = frappe.new_doc("Delivery Note")
	delivery_note.company = company.name
	delivery_note.posting_date = posting_date.strftime("%Y-%m-%d")
	delivery_note.posting_time = "10:00"
	delivery_note.customer = customer.name
	delivery_note.append(
		"items",
		{
			"item_code": item.name,
			"item_name": item.item_name,
			"description": "Test delivery note for shipment",
			"qty": 5,
			"uom": "Nos",
			"warehouse": "Stores - _TC",
			"rate": item.standard_rate,
			"cost_center": "Main - _TC",
		},
	)
	if not do_not_insert:
		delivery_note.insert()
	return delivery_note


def create_test_shipment(delivery_notes=None, do_not_insert=False):
	company = get_shipment_company()
	company_address = get_shipment_company_address(company.name)
	customer = get_shipment_customer()
	customer_address = get_shipment_customer_address(customer.name)
	customer_contact = get_shipment_customer_contact(customer.name)
	posting_date = date.today() + timedelta(days=5)

	shipment = frappe.new_doc("Shipment")
	shipment.pickup_from_type = "Company"
	shipment.pickup_company = company.name
	shipment.pickup_address_name = company_address.name
	shipment.delivery_to_type = "Customer"
	shipment.delivery_customer = customer.name
	shipment.delivery_address_name = customer_address.name
	shipment.delivery_contact_name = customer_contact.name
	shipment.pallets = "No"
	shipment.shipment_type = "Goods"
	shipment.value_of_goods = 1000
	shipment.pickup_type = "Pickup"
	shipment.pickup_date = posting_date.strftime("%Y-%m-%d")
	shipment.pickup_from = "09:00"
	shipment.pickup_to = "17:00"
	shipment.description_of_content = "unit test entry"
	for delivery_note in delivery_notes:
		shipment.append("shipment_delivery_note", {"delivery_note": delivery_note.name})
	shipment.append("shipment_parcel", {"length": 5, "width": 5, "height": 5, "weight": 5, "count": 5})
	if not do_not_insert:
		shipment.insert()
	return shipment


def get_shipment_customer_contact(customer_name):
	contact_fname = "Customer Shipment"
	contact_lname = "Testing"
	customer_name = contact_fname + " " + contact_lname
	contacts = frappe.get_all("Contact", fields=["name"], filters={"name": customer_name})
	if len(contacts):
		return contacts[0]
	else:
		return create_customer_contact(contact_fname, contact_lname)


def get_shipment_customer_address(customer_name):
	address_title = customer_name + " address 123"
	customer_address = frappe.get_all("Address", fields=["name"], filters={"address_title": address_title})
	if len(customer_address):
		return customer_address[0]
	else:
		return create_shipment_address(address_title, customer_name, 81929, "Customer", customer_name)


def get_shipment_customer():
	customer_name = "Shipment Customer"
	customer = frappe.get_all("Customer", fields=["name"], filters={"name": customer_name})
	if len(customer):
		return customer[0]
	else:
		return create_shipment_customer(customer_name)


def get_shipment_company_address(company_name):
	address_title = company_name + " address 123"
	addresses = frappe.get_all("Address", fields=["name"], filters={"address_title": address_title})
	if len(addresses):
		return addresses[0]
	else:
		return create_shipment_address(address_title, company_name, 80331, "Company", company_name)


def get_shipment_company():
	return frappe.get_doc("Company", "_Test Company")


def get_shipment_item(company_name):
	item_name = "Testing Shipment item"
	items = frappe.get_all(
		"Item",
		fields=["name", "item_name", "item_code", "standard_rate"],
		filters={"item_name": item_name},
	)
	if len(items):
		return items[0]
	else:
		return create_shipment_item(item_name, company_name)


def create_shipment_address(address_title, company_name, postal_code, link_doctype=None, link_name=None):
	address = frappe.new_doc("Address")
	address.address_title = address_title
	address.address_type = "Shipping"
	address.address_line1 = company_name + " address line 1"
	address.city = "Random City"
	address.postal_code = postal_code
	address.country = "Germany"
	if link_doctype:
		address.append("links", {"link_doctype": link_doctype, "link_name": link_name})
	address.insert()
	return address


def create_customer_contact(fname, lname):
	customer = frappe.new_doc("Contact")
	customer.customer_name = fname + " " + lname
	customer.first_name = fname
	customer.last_name = lname
	customer.is_primary_contact = 1
	customer.is_billing_contact = 1
	customer.append("email_ids", {"email_id": "randomme@email.com", "is_primary": 1})
	customer.append("phone_nos", {"phone": "123123123", "is_primary_phone": 1, "is_primary_mobile_no": 1})
	customer.status = "Passive"
	customer.append("links", {"link_doctype": "Customer", "link_name": get_shipment_customer().name})
	customer.insert()
	return customer


def create_shipment_customer(customer_name):
	customer = frappe.new_doc("Customer")
	customer.customer_name = customer_name
	customer.customer_type = "Company"
	customer.customer_group = "Individual"
	customer.territory = "All Territories"
	customer.insert()
	return customer


def create_material_receipt(item, company):
	posting_date = date.today()
	stock = frappe.new_doc("Stock Entry")
	stock.company = company
	stock.stock_entry_type = "Material Receipt"
	stock.posting_date = posting_date.strftime("%Y-%m-%d")
	stock.append(
		"items",
		{
			"t_warehouse": "Stores - _TC",
			"item_code": item.name,
			"qty": 5,
			"uom": "Nos",
			"basic_rate": item.standard_rate,
			"cost_center": "Main - _TC",
		},
	)
	stock.insert()
	stock.submit()


def create_shipment_item(item_name, company_name):
	item = frappe.new_doc("Item")
	item.item_name = item_name
	item.item_code = item_name
	item.item_group = "All Item Groups"
	item.stock_uom = "Nos"
	item.standard_rate = 50
	item.append("item_defaults", {"company": company_name, "default_warehouse": "Stores - _TC"})
	item.insert()
	return item
