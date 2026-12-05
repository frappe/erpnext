from collections import defaultdict

import frappe
from frappe.utils import create_batch

FIELDS_SET_ON_EVERY_UPDATE = ("name", "docstatus", "modified", "modified_by")


class BundleEntryUpdate:
	def __init__(self, doc):
		self.doc = doc

	def update_changed_entries(self) -> bool:
		saved_entries = self.get_saved_entries()
		if saved_entries is None:
			return False

		for changes, names in self.group_by_changes(saved_entries).items():
			self.update_entries(dict(changes), names)

		return True

	def get_saved_entries(self):
		doc_before_save = self.doc.get_doc_before_save()
		if not doc_before_save:
			return None

		saved_entries = {row.name: row for row in doc_before_save.entries}
		names = {row.name for row in self.doc.entries if not row.is_new()}
		if len(names) != len(self.doc.entries) or names != set(saved_entries):
			return None

		return saved_entries

	def group_by_changes(self, saved_entries):
		groups = defaultdict(list)
		for row in self.doc.entries:
			groups[get_changed_values(row, saved_entries[row.name])].append(row.name)

		return groups

	def update_entries(self, changes, names):
		entry = frappe.qb.DocType("Serial and Batch Entry")
		for batch in create_batch(names, 1000):
			query = (
				frappe.qb.update(entry)
				.set(entry.docstatus, self.doc.docstatus)
				.set(entry.modified, self.doc.modified)
				.set(entry.modified_by, self.doc.modified_by)
				.where(entry.name.isin(batch))
			)
			for fieldname, value in changes.items():
				query = query.set(getattr(entry, fieldname), value)

			query.run()


def get_changed_values(row, saved_row):
	values = row.get_valid_dict(convert_dates_to_str=True, ignore_virtual=True)
	saved_values = saved_row.get_valid_dict(convert_dates_to_str=True, ignore_virtual=True)

	return tuple(
		sorted(
			(fieldname, value)
			for fieldname, value in values.items()
			if fieldname not in FIELDS_SET_ON_EVERY_UPDATE and value != saved_values.get(fieldname)
		)
	)
