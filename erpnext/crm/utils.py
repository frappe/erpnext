import frappe
from frappe.desk.notifications import notify_mentions
from frappe.model.document import Document
from frappe.utils import cstr, get_datetime, now, today
from pypika import functions

# pre-sales statuses an event today moves to Open; others (Converted, Lost, ...) are kept
STATUSES_REOPENED_BY_EVENT = {"Lead": ("Lead", "Replied", "Interested"), "Opportunity": ("Replied",)}


def disable_opportunity_creation_on_contact_us_disabled(doc, method):
	if doc.is_disabled:
		frappe.db.set_single_value("CRM Settings", "enable_opportunity_creation_from_contact_us", 0)


def update_lead_phone_numbers(contact, method):
	"""Copy the contact's phone and mobile number to its Lead, including ones cleared on edit."""
	lead = contact.get_link_for("Lead")
	if not (lead and (contact.phone_nos or had_phone_numbers(contact))):
		return

	numbers = get_lead_phone_numbers(contact)
	current = frappe.db.get_value("Lead", lead, list(numbers), as_dict=True)
	if changed := {
		field: number for field, number in numbers.items() if (current.get(field) or "") != number
	}:
		frappe.db.set_value("Lead", lead, changed, update_modified=False)
		link_existing_conversations_of_lead(lead)


def get_lead_phone_numbers(contact) -> dict[str, str]:
	"""The primary phone and mobile number, or the first number for both when none is marked primary."""
	if contact.phone or contact.mobile_no or not contact.phone_nos:
		return {"phone": contact.phone or "", "mobile_no": contact.mobile_no or ""}

	first_number = contact.phone_nos[0].phone
	return {"phone": first_number, "mobile_no": first_number}


def had_phone_numbers(contact) -> bool:
	previous = contact.get_doc_before_save()
	return bool(previous and previous.phone_nos)


def link_existing_conversations_of_lead(lead: str):
	# db_set does not run the Lead's on_update hook that links past calls
	from erpnext.telephony.doctype.call_log.call_log import link_existing_conversations

	link_existing_conversations(frappe.get_doc("Lead", lead), "on_update")


def copy_comments(doctype, docname, doc, ignore_permissions=False):
	if not can_read_source(doctype, docname, ignore_permissions):
		return

	comments = frappe.db.get_values(
		"Comment",
		filters={"reference_doctype": doctype, "reference_name": docname, "comment_type": "Comment"},
		fieldname="*",
	)
	for comment in comments:
		comment = frappe.get_doc(comment.update({"doctype": "Comment"}))
		comment.name = None
		comment.reference_doctype = doc.doctype
		comment.reference_name = doc.name
		comment.insert(ignore_permissions=True)


def link_communications(doctype, docname, doc, ignore_permissions=False):
	if not can_read_source(doctype, docname, ignore_permissions):
		return

	communication_list = get_linked_communication_list(doctype, docname)

	for communication in communication_list:
		communication_doc = frappe.get_doc("Communication", communication)
		communication_doc.add_link(doc.doctype, doc.name, autosave=True)


def get_linked_communication_list(doctype, docname):
	communications = frappe.get_all(
		"Communication", filters={"reference_doctype": doctype, "reference_name": docname}, pluck="name"
	)
	communication_links = frappe.get_all(
		"Communication Link",
		{"link_doctype": doctype, "link_name": docname, "parent": ("not in", communications)},
		pluck="parent",
	)

	return communications + communication_links


def link_communications_with_prospect(communication, method):
	prospect = get_linked_prospect(communication.reference_doctype, communication.reference_name)

	if prospect:
		already_linked = any(
			[
				d.name
				for d in communication.get("timeline_links")
				if d.link_doctype == "Prospect" and d.link_name == prospect
			]
		)
		if not already_linked:
			row = communication.append("timeline_links")
			row.link_doctype = "Prospect"
			row.link_name = prospect
			row.db_update()


def update_modified_timestamp(communication, method):
	if communication.reference_doctype in ("Lead", "Opportunity") and communication.reference_name:
		if communication.sent_or_received == "Received" and frappe.db.get_single_value(
			"CRM Settings", "update_timestamp_on_new_communication"
		):
			frappe.db.set_value(
				dt=communication.reference_doctype,
				dn=communication.reference_name,
				field="modified",
				val=now(),
				update_modified=False,
			)


def get_linked_prospect(reference_doctype, reference_name):
	prospect = None
	if reference_doctype == "Lead":
		prospect = frappe.db.get_value("Prospect Lead", {"lead": reference_name}, "parent")

	elif reference_doctype == "Opportunity":
		opportunity_from, party_name = frappe.db.get_value(
			"Opportunity", reference_name, ["opportunity_from", "party_name"]
		)
		if opportunity_from == "Lead":
			prospect = frappe.db.get_value("Prospect Opportunity", {"opportunity": reference_name}, "parent")
		if opportunity_from == "Prospect":
			prospect = party_name

	return prospect


def link_events_with_prospect(event, method):
	if event.event_participants:
		ref_doctype = event.event_participants[0].reference_doctype
		ref_docname = event.event_participants[0].reference_docname
		prospect = get_linked_prospect(ref_doctype, ref_docname)
		if prospect:
			event.add_participant("Prospect", prospect)
			event.save()


def link_open_tasks(ref_doctype, ref_docname, doc, ignore_permissions=False):
	if not can_read_source(ref_doctype, ref_docname, ignore_permissions):
		return

	todos = get_open_todos(ref_doctype, ref_docname)

	for todo in todos:
		todo_doc = frappe.get_doc("ToDo", todo.name)
		todo_doc.reference_type = doc.doctype
		todo_doc.reference_name = doc.name
		todo_doc.save(ignore_permissions=ignore_permissions)


def link_open_events(ref_doctype, ref_docname, doc, ignore_permissions=False):
	if not can_read_source(ref_doctype, ref_docname, ignore_permissions):
		return

	events = get_open_events(ref_doctype, ref_docname)
	for event in events:
		event_doc = frappe.get_doc("Event", event.name)
		event_doc.add_participant(doc.doctype, doc.name)
		event_doc.save(ignore_permissions=ignore_permissions)


@frappe.whitelist()
def get_open_activities(ref_doctype, ref_docname):
	# both arguments are caller supplied and the ToDo/Event rows are read with get_all, so the
	# referenced document decides who may see its activities. doc= applies User Permissions.
	frappe.has_permission(ref_doctype, doc=ref_docname, throw=True)

	tasks = get_open_todos(ref_doctype, ref_docname)
	events = get_open_events(ref_doctype, ref_docname)
	tasks_history = get_closed_todos(ref_doctype, ref_docname)
	events_history = get_closed_events(ref_doctype, ref_docname)

	return {
		"tasks": tasks,
		"events": events,
		"tasks_history": tasks_history,
		"events_history": events_history,
	}


def get_closed_todos(ref_doctype, ref_docname):
	return get_filtered_todos(ref_doctype, ref_docname, status=("!=", "Open"))


def get_open_todos(ref_doctype, ref_docname):
	return get_filtered_todos(ref_doctype, ref_docname, status="Open")


def get_open_events(ref_doctype, ref_docname):
	return get_filtered_events(ref_doctype, ref_docname, open=True)


def get_closed_events(ref_doctype, ref_docname):
	return get_filtered_events(ref_doctype, ref_docname, open=False)


def can_read_source(doctype, docname, ignore_permissions=False):
	# whatever is carried forward belongs to the source document, so its read access decides
	return bool(ignore_permissions) or frappe.has_permission(doctype, "read", docname)


def get_filtered_todos(ref_doctype, ref_docname, status: str | tuple[str, str]):
	return frappe.get_all(
		"ToDo",
		filters={"reference_type": ref_doctype, "reference_name": ref_docname, "status": status},
		fields=[
			"name",
			"description",
			"allocated_to",
			"date",
		],
		order_by="date asc",
	)


def get_filtered_events(ref_doctype, ref_docname, open: bool):
	event = frappe.qb.DocType("Event")
	event_link = frappe.qb.DocType("Event Participants")

	if open:
		event_status_filter = event.status == "Open"
	else:
		event_status_filter = event.status != "Open"

	query = (
		frappe.qb.from_(event)
		.join(event_link)
		.on(event_link.parent == event.name)
		.select(
			event.name,
			event.subject,
			event.event_category,
			event.starts_on,
			event.ends_on,
			event.description,
		)
		.where(
			(event_link.reference_doctype == ref_doctype)
			& (event_link.reference_docname == ref_docname)
			& (event_status_filter)
		)
		.orderby(event.starts_on)
	)
	data = query.run(as_dict=True)

	return data


def open_leads_opportunities_based_on_todays_event():
	event = frappe.qb.DocType("Event")
	event_link = frappe.qb.DocType("Event Participants")

	query = (
		frappe.qb.from_(event)
		.join(event_link)
		.on(event_link.parent == event.name)
		.select(event_link.reference_doctype, event_link.reference_docname)
		.where(
			(event_link.reference_doctype.isin(["Lead", "Opportunity"]))
			& (event.status == "Open")
			& (functions.Date(event.starts_on) == today())
		)
	)
	data = query.run(as_dict=True)

	for d in data:
		frappe.db.set_value(
			d.reference_doctype,
			{"name": d.reference_docname, "status": ("in", STATUSES_REOPENED_BY_EVENT[d.reference_doctype])},
			"status",
			"Open",
		)


class CRMNote(Document):
	@frappe.whitelist()
<<<<<<< HEAD
	def add_note(self, note):
		self.append("notes", {"note": note, "added_by": frappe.session.user, "added_on": now()})
=======
	def add_note(self, note: str):
		self.append("notes", {"note": note})
>>>>>>> e3757ac (fix(crm): look up copied notes only on the source lead)
		self.save()
		notify_mentions(self.doctype, self.name, note)

	@frappe.whitelist()
	def edit_note(self, note: str, row_id: str):
		for d in self.notes:
			if cstr(d.name) == row_id:
				d.note = note
				break
		self.save()

	@frappe.whitelist()
	def delete_note(self, row_id):
		for d in self.notes:
			if cstr(d.name) == row_id:
				self.remove(d)
				break
		self.save()

	def set_note_authors(self):
		saved_notes = {}
		if previous := self.get_doc_before_save():
			saved_notes = {cstr(row.name): row for row in previous.notes}

		new_notes = []
		for row in self.notes:
			if saved := saved_notes.get(cstr(row.name)):
				row.added_by, row.added_on = saved.added_by, saved.added_on
			else:
				new_notes.append(row)

		lead_notes = self.get_lead_notes(new_notes)
		for row in new_notes:
			if not (row.added_by and row.added_on and get_note_key(row) in lead_notes):
				row.added_by, row.added_on = frappe.session.user, now()

	def get_lead_notes(self, new_notes: list[Document]) -> set[tuple]:
		leads = self.get_source_leads()
		if not (leads and any(row.added_by and row.added_on for row in new_notes)):
			return set()

		notes = frappe.get_all(
			"CRM Note",
			filters={"parenttype": "Lead", "parent": ("in", leads)},
			fields=["note", "added_by", "added_on"],
		)
		return {get_note_key(note) for note in notes}

	def get_source_leads(self) -> list[str]:
		return []


def get_note_key(row) -> tuple:
	return (row.note, row.added_by, get_datetime(row.added_on))
