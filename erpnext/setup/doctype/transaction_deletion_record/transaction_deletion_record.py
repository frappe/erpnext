# Copyright (c) 2021, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt

from collections import OrderedDict

import frappe
from frappe import _, qb
from frappe.desk.notifications import clear_notifications
from frappe.model.document import Document
from frappe.query_builder.functions import Sum
from frappe.utils import comma_and, create_batch, flt, get_link_to_form
from frappe.utils.background_jobs import get_job, is_job_enqueued
from frappe.utils.caching import request_cache

LEDGER_ENTRY_DOCTYPES = frozenset(
	(
		"GL Entry",
		"Payment Ledger Entry",
		"Stock Ledger Entry",
	)
)

DELETION_CACHE_TTL = 4 * 60 * 60  # 4 hours in seconds

PROTECTED_CORE_DOCTYPES = frozenset(
	(
		# Core Meta
		"DocType",
		"DocField",
		"Custom Field",
		"Property Setter",
		"DocPerm",
		"Custom DocPerm",
		# User & Permissions
		"User",
		"Role",
		"Has Role",
		"User Permission",
		"User Type",
		# System Configuration
		"Module Def",
		"Workflow",
		"Workflow State",
		"System Settings",
		# Critical System DocTypes
		"File",
		"Version",
		"Activity Log",
		"Error Log",
		"Scheduled Job Type",
		"Scheduled Job Log",
		"Server Script",
		"Client Script",
		"Data Import",
		"Data Export",
		"Report",
		"Print Format",
		"Email Template",
		"Assignment Rule",
		"Workspace",
		"Dashboard",
		"Access Log",
		# Transaction Deletion
		"Transaction Deletion Record",
		"Company",
	)
)


@frappe.whitelist()
def get_protected_doctypes():
	"""Get list of protected DocTypes that cannot be deleted (whitelisted for frontend)"""
	frappe.only_for("System Manager")
	return _get_protected_doctypes_internal()


@frappe.whitelist()
def get_company_link_fields(doctype_name: str):
	"""Get all Company Link field names for a DocType (whitelisted for frontend autocomplete)

	Args:
	        doctype_name: The DocType to check

	Returns:
	        list: List of field names that link to Company DocType, ordered by field index
	"""
	frappe.only_for("System Manager")
	if not doctype_name or not frappe.db.exists("DocType", doctype_name):
		return []

	return [
		field.fieldname
		for field in frappe.get_meta(doctype_name).get("fields", {"fieldtype": "Link", "options": "Company"})
	]


def _get_protected_doctypes_internal():
	"""Internal method to get protected doctypes"""
	protected = []

	for doctype in PROTECTED_CORE_DOCTYPES:
		if frappe.db.exists("DocType", doctype):
			protected.append(doctype)

	singles = frappe.get_all("DocType", filters={"issingle": 1}, pluck="name")
	protected.extend(singles)

	return protected


class TransactionDeletionRecord(Document):
	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		from erpnext.accounts.doctype.transaction_deletion_record_details.transaction_deletion_record_details import (
			TransactionDeletionRecordDetails,
		)
		from erpnext.setup.doctype.transaction_deletion_record_item.transaction_deletion_record_item import (
			TransactionDeletionRecordItem,
		)
		from erpnext.setup.doctype.transaction_deletion_record_to_delete.transaction_deletion_record_to_delete import (
			TransactionDeletionRecordToDelete,
		)

		amended_from: DF.Link | None
		clear_notifications_status: DF.Literal["Pending", "Completed", "Skipped"]
		company: DF.Link
		delete_bin_data_status: DF.Literal["Pending", "Completed", "Skipped"]
		delete_leads_and_addresses_status: DF.Literal["Pending", "Completed", "Skipped"]
		delete_transactions_status: DF.Literal["Pending", "Completed", "Skipped"]
		doctypes: DF.Table[TransactionDeletionRecordDetails]
		doctypes_to_be_ignored: DF.Table[TransactionDeletionRecordItem]
		doctypes_to_delete: DF.Table[TransactionDeletionRecordToDelete]
		error_log: DF.LongText | None
		initialize_doctypes_table_status: DF.Literal["Pending", "Completed", "Skipped"]
		process_in_single_transaction: DF.Check
		reset_company_default_values_status: DF.Literal["Pending", "Completed", "Skipped"]
		status: DF.Literal["Queued", "Running", "Failed", "Completed", "Cancelled"]
	# end: auto-generated types

	def __init__(self, *args, **kwargs):
		super().__init__(*args, **kwargs)
		self.batch_size = 5000
		# Tasks are listed by their execution order
		self.task_to_internal_method_map = OrderedDict(
			{
				"Delete Leads and Addresses": "delete_lead_addresses",
				"Reset Company Values": "reset_company_values",
				"Clear Notifications": "delete_notifications",
				"Initialize Summary Table": "initialize_doctypes_to_be_deleted_table",
				"Delete Transactions": "delete_company_transactions",
				"Delete Bins": "delete_bins",
			}
		)

	def on_discard(self):
		self.db_set("status", "Cancelled")

	def validate(self):
		frappe.only_for("System Manager")
		if not self.doctypes_to_be_ignored:
			self.populate_doctypes_to_be_ignored_table()
		self.validate_to_delete_list()

	def validate_to_delete_list(self):
		"""Validate To Delete list: existence, protection status, child table exclusion, duplicates"""
		if not self.doctypes_to_delete:
			return

		protected = _get_protected_doctypes_internal()
		excluded = {row.doctype_name for row in self.doctypes_to_be_ignored}
		seen_combinations = set()

		for item in self.doctypes_to_delete:
			if not frappe.db.exists("DocType", item.doctype_name):
				frappe.throw(_("DocType {0} does not exist").format(item.doctype_name))

			# Check for duplicates using composite key
			composite_key = (item.doctype_name, item.company_field or None)
			if composite_key in seen_combinations:
				field_desc = f" with company field '{item.company_field}'" if item.company_field else ""
				frappe.throw(
					_("Duplicate entry: {0}{1}").format(item.doctype_name, field_desc),
					title=_("Duplicate DocType"),
				)
			seen_combinations.add(composite_key)

			# Validate protected DocTypes
			if item.doctype_name in protected:
				frappe.throw(
					_("Cannot delete protected core DocType: {0}").format(item.doctype_name),
					title=_("Protected DocType"),
				)

			if item.doctype_name in excluded:
				frappe.throw(
					_("Cannot delete {0}, it is in the Excluded DocTypes list").format(item.doctype_name),
					title=_("Excluded DocType"),
				)

			is_child_table = frappe.db.get_value("DocType", item.doctype_name, "istable")
			if is_child_table:
				frappe.throw(
					_(
						"Cannot add child table {0} to deletion list. Child tables are automatically deleted with their parent DocTypes."
					).format(item.doctype_name),
					title=_("Child Table Not Allowed"),
				)

			is_virtual = frappe.db.get_value("DocType", item.doctype_name, "is_virtual")
			if is_virtual:
				frappe.throw(
					_(
						"Cannot delete virtual DocType: {0}. Virtual DocTypes do not have database tables."
					).format(item.doctype_name),
					title=_("Virtual DocType"),
				)

			valid_company_fields = self._get_company_link_fields(item.doctype_name)
			if valid_company_fields and not item.company_field:
				frappe.throw(
					_("Select a Company field for DocType {0}").format(item.doctype_name),
					title=_("Company Field Required"),
				)
			if item.company_field:
				if "company" not in valid_company_fields and len(valid_company_fields) > 1:
					frappe.throw(
						_("Cannot determine the owning company field for {0}").format(item.doctype_name),
						title=_("Ambiguous Company Field"),
					)
				if "company" in valid_company_fields and item.company_field != "company":
					frappe.throw(
						_("Only the owning company field may be used for {0}").format(item.doctype_name),
						title=_("Invalid Company Field"),
					)
				if item.company_field not in valid_company_fields:
					frappe.throw(
						_("Field '{0}' is not a valid Company link field for DocType {1}").format(
							item.company_field, item.doctype_name
						),
						title=_("Invalid Company Field"),
					)

	def _is_any_doctype_in_deletion_list(self, doctypes_list):
		"""Check if any DocType from the list is in the To Delete list"""
		if not self.doctypes_to_delete:
			return False

		deletion_doctypes = {d.doctype_name for d in self.doctypes_to_delete}
		return any(doctype in deletion_doctypes for doctype in doctypes_list)

	def generate_job_name_for_task(self, task=None):
		"""Generate unique job name for a specific task"""
		method = self.task_to_internal_method_map[task]
		return f"{self.name}_{method}"

	def generate_job_name_for_next_tasks(self, task=None):
		"""Generate job names for all tasks following the specified task"""
		job_names = []
		current_task_idx = list(self.task_to_internal_method_map).index(task)
		for idx, task in enumerate(self.task_to_internal_method_map.keys(), 0):
			if idx > current_task_idx:
				job_names.append(self.generate_job_name_for_task(task))
		return job_names

	def generate_job_name_for_all_tasks(self):
		"""Generate job names for all tasks in the deletion workflow"""
		job_names = []
		for task in self.task_to_internal_method_map.keys():
			job_names.append(self.generate_job_name_for_task(task))
		return job_names

	def before_submit(self):
		if queued_docs := frappe.db.get_all(
			"Transaction Deletion Record",
			filters={"status": ("in", ["Running", "Queued"]), "docstatus": 1},
			pluck="name",
		):
			frappe.throw(
				_(
					"Cannot start deletion. Another deletion {0} is already queued/running. Please wait for it to complete."
				).format(comma_and([get_link_to_form("Transaction Deletion Record", x) for x in queued_docs]))
			)

		if not self.doctypes_to_delete and not self.doctypes_to_be_ignored:
			frappe.throw(_("Please generate To Delete list before submitting"))

		if not self.doctypes_to_be_ignored:
			self.populate_doctypes_to_be_ignored_table()

	def reset_task_flags(self):
		self.clear_notifications_status = "Pending"
		self.delete_bin_data_status = "Pending"
		self.delete_leads_and_addresses_status = "Pending"
		self.delete_transactions_status = "Pending"
		self.initialize_doctypes_table_status = "Pending"
		self.reset_company_default_values_status = "Pending"

	def before_save(self):
		self.status = ""
		self.doctypes.clear()
		self.reset_task_flags()

	def on_submit(self):
		self.db_set("status", "Queued")
		self._start_deletion_tasks()

	def on_cancel(self):
		self.db_set("status", "Cancelled")
		self._clear_deletion_cache()

	def _set_deletion_cache(self):
		"""Set Redis cache flags for per-doctype validation"""
		for item in self.doctypes_to_delete:
			frappe.cache.set_value(
				f"deletion_running_doctype:{item.doctype_name}",
				self.name,
				expires_in_sec=DELETION_CACHE_TTL,
			)

	def _clear_deletion_cache(self):
		"""Clear Redis cache flags"""
		for item in self.doctypes_to_delete:
			key = f"deletion_running_doctype:{item.doctype_name}"
			if frappe.cache.get_value(key) == self.name:
				frappe.cache.delete_value(key)

	def _get_child_tables(self, doctype_name):
		"""Get list of child table DocType names for a given DocType

		Args:
		        doctype_name: The parent DocType to check

		Returns:
		        list: List of child table DocType names (Table field options)
		"""
		child_tables = frappe.get_all(
			"DocField",
			filters={"parent": doctype_name, "fieldtype": ["in", ["Table", "Table MultiSelect"]]},
			pluck="options",
		)

		if not child_tables:
			return []

		child_tables = frappe.get_all(
			"DocType",
			filters={"name": ["in", child_tables], "is_virtual": 0},
			pluck="name",
		)

		return child_tables

	def _get_to_delete_row_infos(self, doctype_name, company_field=None, company=None):
		"""Get child tables and document count for a To Delete list row

		Args:
		        doctype_name: The DocType to get information for
		        company_field: Optional company field name to filter by
		        company: Optional company value (defaults to self.company)

		Returns:
		        dict: {"child_doctypes": str, "document_count": int}
		"""
		company = company or self.company

		child_tables = self._get_child_tables(doctype_name)
		child_doctypes_str = ", ".join(child_tables) if child_tables else ""

		if company_field and company:
			doc_count = frappe.db.count(doctype_name, filters={company_field: company})
		else:
			doc_count = frappe.db.count(doctype_name)

		return {
			"child_doctypes": child_doctypes_str,
			"document_count": doc_count,
		}

	def _has_company_field(self, doctype_name):
		"""Check if DocType has a field specifically named 'company' linking to Company"""
		return frappe.db.exists(
			"DocField",
			{"parent": doctype_name, "fieldname": "company", "fieldtype": "Link", "options": "Company"},
		)

	def _get_company_link_fields(self, doctype_name):
		"""Get all Company Link field names for a DocType

		Args:
		        doctype_name: The DocType to check

		Returns:
		        list: List of field names that link to Company DocType, ordered by field index
		"""
		return [
			field.fieldname
			for field in frappe.get_meta(doctype_name).get(
				"fields", {"fieldtype": "Link", "options": "Company"}
			)
		]

	@frappe.whitelist()
	def generate_to_delete_list(self):
		"""Generate To Delete list with one row per company field"""
		self.doctypes_to_delete = []

		excluded = [d.doctype_name for d in self.doctypes_to_be_ignored]
		excluded.extend(_get_protected_doctypes_internal())
		excluded.append(self.doctype)  # Exclude self

		# Get all DocTypes that have Company link fields
		doctypes_with_company_field = frappe.get_all(
			"DocField",
			filters={"fieldtype": "Link", "options": "Company"},
			pluck="parent",
			distinct=True,
		)

		doctypes_with_company_field.extend(
			frappe.get_all(
				"Custom Field", filters={"fieldtype": "Link", "options": "Company"}, pluck="dt", distinct=True
			)
		)
		doctypes_with_company_field = list(dict.fromkeys(doctypes_with_company_field))

		# Filter to get only valid DocTypes (not child tables, not virtual, not excluded)
		doctypes_with_company = []
		for doctype_name in doctypes_with_company_field:
			if doctype_name in excluded:
				continue

			# Check if doctype exists and is not a child table or virtual
			if frappe.db.exists("DocType", doctype_name):
				meta = frappe.get_meta(doctype_name)
				if not meta.istable and not meta.is_virtual:
					doctypes_with_company.append(doctype_name)

		for doctype_name in doctypes_with_company:
			# Only the owning company field is safe for automatic deletion.
			company_fields = self._get_company_link_fields(doctype_name)
			if "company" not in company_fields:
				continue
			company_fields = ["company"]

			# Get child tables once (same for all company fields of this DocType)
			child_tables = self._get_child_tables(doctype_name)
			child_doctypes_str = ", ".join(child_tables) if child_tables else ""

			for company_field in company_fields:
				doc_count = frappe.db.count(doctype_name, {company_field: self.company})

				self.append(
					"doctypes_to_delete",
					{
						"doctype_name": doctype_name,
						"company_field": company_field,
						"document_count": doc_count,
						"child_doctypes": child_doctypes_str,
					},
				)

		self.save()
		return {"count": len(self.doctypes_to_delete)}

	@frappe.whitelist()
	def populate_doctype_details(
		self, doctype_name: str, company: str | None = None, company_field: str | None = None
	):
		"""Get child DocTypes and document count for specified DocType

		Args:
		        doctype_name: The DocType to get details for
		        company: Optional company value for filtering (defaults to self.company)
		        company_field: Optional company field name to use for filtering
		"""
		frappe.only_for("System Manager")

		if not doctype_name:
			return {}

		if not frappe.db.exists("DocType", doctype_name):
			frappe.throw(_("DocType {0} does not exist").format(doctype_name))

		is_child_table = frappe.db.get_value("DocType", doctype_name, "istable")
		if is_child_table:
			return {
				"child_doctypes": "",
				"document_count": 0,
				"error": _("{0} is a child table and will be deleted automatically with its parent").format(
					doctype_name
				),
			}

		try:
			return self._get_to_delete_row_infos(doctype_name, company_field=company_field, company=company)
		except Exception as e:
			frappe.log_error(
				f"Error in populate_doctype_details for {doctype_name}: {e!s}", "Transaction Deletion Record"
			)
			return {
				"child_doctypes": "",
				"document_count": 0,
				"error": _("Unable to fetch DocType details. Please contact system administrator."),
			}

	def export_to_delete_template_method(self):
		"""Export To Delete list as CSV template"""
		if not self.doctypes_to_delete:
			frappe.throw(_("Generate To Delete list first"))

		import csv
		from io import StringIO

		output = StringIO()
		writer = csv.writer(output)
		writer.writerow(["doctype_name", "company_field", "child_doctypes"])

		for item in self.doctypes_to_delete:
			writer.writerow([item.doctype_name, item.company_field or "", item.child_doctypes or ""])

		frappe.response["result"] = output.getvalue()
		frappe.response["type"] = "csv"
		frappe.response[
			"doctype"
		] = f"deletion_template_{self.company}_{frappe.utils.now_datetime().strftime('%Y%m%d')}"

	def import_to_delete_template_method(self, csv_content):
		"""Import CSV template and regenerate counts"""
		import csv
		from io import StringIO

		reader = csv.DictReader(StringIO(csv_content))

		if "doctype_name" not in (reader.fieldnames or []):
			frappe.throw(_("Invalid CSV format. Expected column: doctype_name"))

		protected = _get_protected_doctypes_internal()
		excluded = {row.doctype_name for row in self.doctypes_to_be_ignored}

		imported_rows = []
		skipped = []

		for row in reader:
			# csv.DictReader fills absent trailing fields with None, so the dict.get default
			# never fires: coerce to "" before stripping.
			doctype_name = (row.get("doctype_name") or "").strip()
			company_field = (row.get("company_field") or "").strip() or None

			if not doctype_name:
				continue

			if doctype_name in protected:
				skipped.append(_("{0}: Protected DocType").format(doctype_name))
				continue

			if doctype_name in excluded:
				skipped.append(_("{0}: Excluded DocType").format(doctype_name))
				continue

			if not frappe.db.exists("DocType", doctype_name):
				skipped.append(_("{0}: Not found").format(doctype_name))
				continue

			is_child = frappe.db.get_value("DocType", doctype_name, "istable")
			if is_child:
				skipped.append(_("{0}: Child table (auto-deleted with parent)").format(doctype_name))
				continue

			is_virtual = frappe.db.get_value("DocType", doctype_name, "is_virtual")
			if is_virtual:
				skipped.append(_("{0}: Virtual DocType (no database table)").format(doctype_name))
				continue

			db_company_fields = self._get_company_link_fields(doctype_name)
			if company_field and company_field not in db_company_fields:
				skipped.append(_("{0}: Invalid company field").format(doctype_name))
				continue
			import_company_field = ""
			if not db_company_fields:  # Case no company field exists
				details = self._get_to_delete_row_infos(doctype_name)
			elif (
				company_field and company_field in db_company_fields
			):  # Case it is provided by export and valid
				details = self._get_to_delete_row_infos(doctype_name, company_field)
				import_company_field = company_field
			else:  # Company field exists but not provided by export or invalid
				if "company" in db_company_fields:  # Check if 'company' is a valid field
					details = self._get_to_delete_row_infos(doctype_name, "company")
					import_company_field = "company"
				else:  # Fallback to first valid company field
					details = self._get_to_delete_row_infos(doctype_name, db_company_fields[0])
					import_company_field = db_company_fields[0]

			imported_rows.append(
				{
					"doctype_name": doctype_name,
					"company_field": import_company_field,
					"document_count": details["document_count"],
					"child_doctypes": details["child_doctypes"],
				}
			)

		imported_count = len(imported_rows)

		# Only replace the existing To Delete list once we have at least one valid row, so an
		# all-invalid CSV does not silently wipe a previously generated list.
		if imported_rows:
			self.doctypes_to_delete = []
			for imported_row in imported_rows:
				self.append("doctypes_to_delete", imported_row)
			self.save()

		if skipped:
			frappe.msgprint(
				_("Skipped {0} DocType(s):<br>{1}").format(len(skipped), "<br>".join(skipped)),
				title=_("Import Summary"),
				indicator="orange",
			)

		return {"imported": imported_count, "skipped": len(skipped)}

	def enqueue_task(self, task: str | None = None):
		"""Enqueue a deletion task for background execution"""
		if task and task in self.task_to_internal_method_map:
			job_names = self.generate_job_name_for_next_tasks(task=task)
			self.validate_running_task_for_doc(job_names=job_names)

			job_id = self.generate_job_name_for_task(task)

			if self.process_in_single_transaction:
				self.execute_task(task_to_execute=task)
			else:
				frappe.enqueue(
					"frappe.utils.background_jobs.run_doc_method",
					doctype=self.doctype,
					name=self.name,
					doc_method="execute_task",
					job_id=job_id,
					queue="long",
					enqueue_after_commit=True,
					task_to_execute=task,
				)

	def execute_task(self, task_to_execute: str | None = None):
		if task_to_execute:
			method = self.task_to_internal_method_map[task_to_execute]
			if task := getattr(self, method, None):
				try:
					task()
				except Exception:
					if self.process_in_single_transaction:
						self._clear_deletion_cache()
						raise
					frappe.db.rollback()
					traceback = frappe.get_traceback(with_context=True)
					if traceback:
						message = "Traceback: <br>" + traceback
						frappe.db.set_value(self.doctype, self.name, "error_log", message)
					frappe.db.set_value(self.doctype, self.name, "status", "Failed")
					self._clear_deletion_cache()

	def delete_notifications(self):
		self.validate_doc_status()
		if self.clear_notifications_status == "Pending":
			clear_notifications()
			self.db_set("clear_notifications_status", "Completed")
		self.enqueue_task(task="Initialize Summary Table")

	def populate_doctypes_to_be_ignored_table(self):
		doctypes_to_be_ignored_list = get_doctypes_to_be_ignored()
		for doctype in doctypes_to_be_ignored_list:
			self.append("doctypes_to_be_ignored", {"doctype_name": doctype})

	def validate_running_task_for_doc(self, job_names: list | None = None):
		# at most only one task should be runnning
		running_tasks = []
		for x in job_names:
			if is_job_enqueued(x):
				running_tasks.append(get_job(x).get_id())

		if running_tasks:
			frappe.throw(
				_("{0} is already running for {1}").format(
					comma_and([get_link_to_form("RQ Job", x) for x in running_tasks]), self.name
				)
			)

	def validate_doc_status(self):
		if self.status != "Running":
			frappe.throw(
				_("{0} is not running. Cannot trigger events for this document").format(
					get_link_to_form("Transaction Deletion Record", self.name)
				)
			)

	@frappe.whitelist(methods=["POST"])
	def start_deletion_tasks(self):
		self.reload()
		self.check_permission("write")
		if self.docstatus != 1 or self.status != "Failed":
			frappe.throw(
				_(
					"Only a submitted deletion with status Failed can be retried. {0} is {1} with status {2}."
				).format(
					self.name,
					_({0: "Draft", 1: "Submitted", 2: "Cancelled"}[self.docstatus]),
					_(self.status or "Not Set"),
				),
				title=_("Cannot Retry Deletion"),
			)
		self.validate_to_delete_list()
		self.before_submit()
		self.reset_task_flags()
		self.flags.ignore_validate_update_after_submit = True
		self.save()
		self._start_deletion_tasks()

	def _start_deletion_tasks(self):
		# This method is the entry point for the chain of events that follow
		self.db_set("status", "Running")
		self._set_deletion_cache()
		self.enqueue_task(task="Delete Leads and Addresses")

	def delete_bins(self):
		"""Rebuild derived stock balances after deleting their source transactions."""
		self.validate_doc_status()
		if self.delete_transactions_status != "Completed":
			self.enqueue_task(task="Delete Leads and Addresses")
			return
		if self.delete_bin_data_status == "Pending":
			stock_related_doctypes = [
				"Item",
				"Warehouse",
				"Stock Entry",
				"Delivery Note",
				"Purchase Receipt",
				"Stock Reconciliation",
				"Material Request",
				"Purchase Invoice",
				"Sales Invoice",
				"Stock Ledger Entry",
				"Serial and Batch Bundle",
				"Sales Order",
				"Purchase Order",
				"Work Order",
				"Production Plan",
				"Subcontracting Order",
				"Stock Reservation Entry",
			]

			if not self._is_any_doctype_in_deletion_list(stock_related_doctypes):
				self.db_set("delete_bin_data_status", "Skipped")
			else:
				from erpnext.stock.doctype.inventory_level.inventory_level import RECALCULATED_FIELDS
				from erpnext.stock.utils import get_bin

				bin_value_fields = (*RECALCULATED_FIELDS, "reserved_stock")
				warehouses = frappe.get_all("Warehouse", filters={"company": self.company}, pluck="name")
				item_warehouses = set()
				for doctype in ("Inventory Level", "Stock Ledger Entry"):
					item_warehouses.update(
						tuple(row)
						for row in frappe.get_all(
							doctype,
							filters={"warehouse": ["in", warehouses]},
							fields=["item_code", "warehouse"],
							distinct=True,
							as_list=True,
						)
					)
				for item_code, warehouse in sorted(item_warehouses):
					bin = get_bin(item_code, warehouse)
					bin.recalculate_values()
					bin.update_reserved_stock()
					# An empty Inventory Level equals a missing one; removing it keeps the Company deletable.
					# Filter on stored values so a concurrent stock update keeps its Inventory Level.
					if not any(flt(bin.get(field)) for field in bin_value_fields):
						frappe.db.delete(
							"Inventory Level", {"name": bin.name, **dict.fromkeys(bin_value_fields, 0)}
						)
				self.db_set("delete_bin_data_status", "Completed")
		self.db_set("status", "Completed")
		self.db_set("error_log", None)
		self._clear_deletion_cache()

	def delete_lead_addresses(self):
		"""Remove lead-only addresses and contacts while preserving shared records."""
		self.validate_doc_status()
		if self.delete_leads_and_addresses_status == "Pending":
			if not self._is_any_doctype_in_deletion_list(["Lead"]):
				self.db_set("delete_leads_and_addresses_status", "Skipped")
				self.enqueue_task(task="Reset Company Values")
				return

			leads = frappe.db.get_all("Lead", filters={"company": self.company}, pluck="name")
			if leads:
				for doctype in ("Address", "Contact"):
					self.delete_lead_linked_records(doctype, leads)

				customer = qb.DocType("Customer")
				qb.update(customer).set(customer.lead_name, None).where(customer.lead_name.isin(leads)).run()

			self.db_set("delete_leads_and_addresses_status", "Completed")
		self.enqueue_task(task="Reset Company Values")

	def delete_lead_linked_records(self, doctype, leads):
		linked_records = frappe.get_all(
			"Dynamic Link",
			filters={"parenttype": doctype, "link_doctype": "Lead", "link_name": ["in", leads]},
			pluck="parent",
		)
		if not linked_records:
			return

		dynamic_link = qb.DocType("Dynamic Link")
		other_links = (
			qb.from_(dynamic_link)
			.select(dynamic_link.parent)
			.where(
				(dynamic_link.parenttype == doctype)
				& dynamic_link.parent.isin(linked_records)
				& ((dynamic_link.link_doctype != "Lead") | dynamic_link.link_name.notin(leads))
			)
		)
		parent = qb.DocType(doctype)
		exclusive_records = (
			qb.from_(parent)
			.select(parent.name)
			.where(parent.name.isin(linked_records) & parent.name.notin(other_links))
			.run(pluck=True)
		)
		if exclusive_records:
			self.delete_version_log(doctype, exclusive_records)
			self.delete_communications(doctype, exclusive_records)
			self.delete_comments(doctype, exclusive_records)
			self.delete_document_references(doctype, exclusive_records)
			self.unlink_attachments(doctype, exclusive_records)
			self.delete_child_tables(doctype, exclusive_records)
			frappe.db.delete(doctype, {"name": ["in", exclusive_records]})
		frappe.db.delete(
			"Dynamic Link",
			{
				"parenttype": doctype,
				"link_doctype": "Lead",
				"link_name": ["in", leads],
			},
		)

	def reset_company_values(self):
		self.validate_doc_status()
		if self.reset_company_default_values_status == "Pending":
			sales_related_doctypes = [
				"Sales Order",
				"Sales Invoice",
				"Quotation",
				"Delivery Note",
			]

			if not self._is_any_doctype_in_deletion_list(sales_related_doctypes):
				self.db_set("reset_company_default_values_status", "Skipped")
				self.enqueue_task(task="Clear Notifications")
				return

			frappe.db.set_value(
				"Company",
				self.company,
				{
					"total_monthly_sales": 0,
					"sales_monthly_history": None,
					"transactions_annual_history": None,
				},
			)
			frappe.clear_document_cache("Company", self.company)
			self.db_set("reset_company_default_values_status", "Completed")
		self.enqueue_task(task="Clear Notifications")

	def initialize_doctypes_to_be_deleted_table(self):
		"""Initialize deletion table from To Delete list or fall back to original logic"""
		self.validate_doc_status()
		if self.initialize_doctypes_table_status == "Pending":
			# Use To Delete list if available (new behavior)
			if not self.doctypes_to_delete:
				frappe.throw(
					_("No DocTypes in To Delete list. Please generate or import the list before submitting."),
					title=_("Empty To Delete List"),
				)
			tables = self.get_all_child_doctypes()

			for to_delete_item in self.doctypes_to_delete:
				filters = (
					{to_delete_item.company_field: self.company} if to_delete_item.company_field else None
				)
				if frappe.db.count(to_delete_item.doctype_name, filters=filters) > 0:
					# Add parent DocType only - child tables are handled automatically
					# by delete_child_tables() when the parent is deleted
					# Use company_field directly from To Delete item
					existing = next(
						(
							row
							for row in self.doctypes
							if row.doctype_name == to_delete_item.doctype_name
							and row.docfield_name == to_delete_item.company_field
						),
						None,
					)
					if existing:
						existing.db_set("done", 0)
					else:
						self.populate_doctypes_table(
							tables, to_delete_item.doctype_name, to_delete_item.company_field, 0
						)
			self.db_set("initialize_doctypes_table_status", "Completed")
		self.enqueue_task(task="Delete Transactions")

	def delete_company_transactions(self):
		self.validate_doc_status()
		if self.delete_transactions_status == "Pending":
			protected_doctypes = _get_protected_doctypes_internal()

			for docfield in self.doctypes:
				if docfield.doctype_name != self.doctype and not docfield.done:
					if docfield.doctype_name in protected_doctypes:
						error_msg = (
							f"CRITICAL: Attempted to delete protected DocType: {docfield.doctype_name}"
						)
						frappe.log_error(error_msg, "Transaction Deletion Security")
						frappe.throw(
							_("Cannot delete protected core DocType: {0}").format(docfield.doctype_name),
							title=_("Protected DocType"),
						)

					# Get company_field from stored value (could be any Company link field)
					company_field = docfield.docfield_name

					if company_field:
						no_of_docs = self.get_number_of_docs_linked_with_specified_company(
							docfield.doctype_name, company_field
						)
					else:
						no_of_docs = frappe.db.count(docfield.doctype_name)

					if no_of_docs > 0:
						if company_field:
							reference_docs = frappe.get_all(
								docfield.doctype_name,
								filters={company_field: self.company},
								fields=["name"],
								order_by="name asc",
								limit=self.batch_size,
							)
						else:
							reference_docs = frappe.get_all(
								docfield.doctype_name,
								fields=["name"],
								order_by="name asc",
								limit=self.batch_size,
							)

						reference_doc_names = [r.name for r in reference_docs]
						batch_nos = self.get_affected_batches(docfield.doctype_name, reference_doc_names)

						self.delete_version_log(docfield.doctype_name, reference_doc_names)
						self.delete_communications(docfield.doctype_name, reference_doc_names)
						self.delete_comments(docfield.doctype_name, reference_doc_names)
						self.delete_document_references(docfield.doctype_name, reference_doc_names)
						self.unlink_attachments(docfield.doctype_name, reference_doc_names)
						self.delete_child_tables(docfield.doctype_name, reference_doc_names)
						self.delete_docs_linked_with_specified_company(
							docfield.doctype_name, reference_doc_names
						)
						self.recalculate_batch_quantities(batch_nos)
						processed = int(docfield.no_of_docs) + len(reference_doc_names)
						frappe.db.set_value(docfield.doctype, docfield.name, "no_of_docs", processed)
					else:
						frappe.db.set_value(docfield.doctype, docfield.name, "done", 1)

						to_delete_row = frappe.db.get_value(
							"Transaction Deletion Record To Delete",
							{
								"parent": self.name,
								"doctype_name": docfield.doctype_name,
								"company_field": company_field,
							},
							"name",
						)
						if to_delete_row:
							frappe.db.set_value(
								"Transaction Deletion Record To Delete", to_delete_row, "deleted", 1
							)

			pending_doctypes = frappe.db.get_all(
				"Transaction Deletion Record Details",
				filters={"parent": self.name, "done": 0},
				pluck="doctype_name",
			)
			if pending_doctypes:
				self.enqueue_task(task="Delete Transactions")
			else:
				self.db_set("delete_transactions_status", "Completed")
				self.db_set("delete_bin_data_status", "Pending")
				self.enqueue_task(task="Delete Bins")

	def get_doctypes_to_be_ignored_list(self):
		doctypes_to_be_ignored_list = frappe.get_all(
			"DocType", or_filters=[["issingle", "=", 1], ["is_virtual", "=", 1]], pluck="name"
		)
		for doctype in self.doctypes_to_be_ignored:
			doctypes_to_be_ignored_list.append(doctype.doctype_name)

		return doctypes_to_be_ignored_list

	def get_doctypes_with_company_field(self, doctypes_to_be_ignored_list):
		docfields = frappe.get_all(
			"DocField",
			filters={
				"fieldtype": "Link",
				"options": "Company",
				"parent": ["not in", doctypes_to_be_ignored_list],
			},
			fields=["parent", "fieldname"],
		)

		return docfields

	def get_all_child_doctypes(self):
		return frappe.get_all("DocType", filters={"istable": 1}, pluck="name")

	def get_number_of_docs_linked_with_specified_company(self, doctype, company_fieldname):
		return frappe.db.count(doctype, {company_fieldname: self.company})

	def get_company_field(self, doctype_name):
		"""Get company field name for a DocType"""
		return frappe.db.get_value(
			"DocField",
			{"parent": doctype_name, "fieldtype": "Link", "options": "Company"},
			"fieldname",
		)

	def populate_doctypes_table(self, tables, doctype, company_field, no_of_docs):
		"""Add doctype to processing tracker

		Args:
		        tables: List of child table DocType names (to exclude)
		        doctype: DocType name to track
		        company_field: Company link field name (or None)
		        no_of_docs: Initial count
		"""
		self.flags.ignore_validate_update_after_submit = True
		if doctype not in tables:
			self.append(
				"doctypes",
				{"doctype_name": doctype, "docfield_name": company_field, "no_of_docs": no_of_docs},
			)
		self.save(ignore_permissions=True)

	def delete_child_tables(self, doctype, reference_doc_names):
		child_tables = self._get_child_tables(doctype)

		for table in child_tables:
			frappe.db.delete(table, {"parenttype": doctype, "parent": ["in", reference_doc_names]})

	def delete_docs_linked_with_specified_company(self, doctype, reference_doc_names):
		frappe.db.delete(doctype, {"name": ("in", reference_doc_names)})

	def get_affected_batches(self, doctype, docnames):
		batches = set()
		if doctype == "Stock Ledger Entry":
			entries = frappe.get_all(
				doctype, filters={"name": ["in", docnames]}, fields=["batch_no", "serial_and_batch_bundle"]
			)
			batches.update(row.batch_no for row in entries if row.batch_no)
			bundles = [row.serial_and_batch_bundle for row in entries if row.serial_and_batch_bundle]
		elif doctype == "Serial and Batch Bundle":
			bundles = docnames
		else:
			return batches
		if bundles:
			batches.update(
				frappe.get_all(
					"Serial and Batch Entry",
					filters={
						"parenttype": "Serial and Batch Bundle",
						"parent": ["in", bundles],
						"batch_no": ["is", "set"],
					},
					pluck="batch_no",
				)
			)
		return batches

	def recalculate_batch_quantities(self, batch_nos):
		if not batch_nos:
			return
		sle = qb.DocType("Stock Ledger Entry")
		entry = qb.DocType("Serial and Batch Entry")
		legacy_quantities = (
			qb.from_(sle)
			.select(sle.batch_no, Sum(sle.actual_qty).as_("qty"))
			.where(
				(sle.is_cancelled == 0)
				& sle.batch_no.isin(batch_nos)
				& (sle.serial_and_batch_bundle.isnull() | (sle.serial_and_batch_bundle == ""))
			)
			.groupby(sle.batch_no)
		)
		bundle_quantities = (
			qb.from_(entry)
			.join(sle)
			.on(entry.parent == sle.serial_and_batch_bundle)
			.select(entry.batch_no, Sum(entry.qty).as_("qty"))
			.where(
				(sle.is_cancelled == 0)
				& (entry.parenttype == "Serial and Batch Bundle")
				& entry.batch_no.isin(batch_nos)
			)
			.groupby(entry.batch_no)
		)
		quantities = dict.fromkeys(batch_nos, 0)
		for query in (legacy_quantities, bundle_quantities):
			for row in query.run(as_dict=True):
				quantities[row.batch_no] += row.qty
		for batch_no, qty in quantities.items():
			frappe.db.set_value("Batch", batch_no, "batch_qty", qty, update_modified=False)

	def delete_document_references(self, doctype, docnames):
		for reference_doctype, doctype_field, name_field in (
			("ToDo", "reference_type", "reference_name"),
			("DocShare", "share_doctype", "share_name"),
			("Tag Link", "document_type", "document_name"),
			("Document Follow", "ref_doctype", "ref_docname"),
			("Notification Log", "document_type", "document_name"),
		):
			frappe.db.delete(reference_doctype, {doctype_field: doctype, name_field: ["in", docnames]})

	def delete_version_log(self, doctype, docnames):
		versions = qb.DocType("Version")
		qb.from_(versions).delete().where(
			(versions.ref_doctype == doctype) & (versions.docname.isin(docnames))
		).run()

	def delete_communications(self, doctype, reference_doc_names):
		communications = frappe.get_all(
			"Communication",
			filters={"reference_doctype": doctype, "reference_name": ["in", reference_doc_names]},
		)
		communication_names = [c.name for c in communications]

		if not communication_names:
			return

		for batch in create_batch(communication_names, self.batch_size):
			frappe.delete_doc("Communication", batch, ignore_permissions=True)

	def delete_comments(self, doctype, reference_doc_names):
		if reference_doc_names:
			comment = qb.DocType("Comment")
			qb.from_(comment).delete().where(
				(comment.reference_doctype == doctype) & (comment.reference_name.isin(reference_doc_names))
			).run()

	def unlink_attachments(self, doctype, reference_doc_names):
		files = frappe.get_all(
			"File",
			filters={"attached_to_doctype": doctype, "attached_to_name": ["in", reference_doc_names]},
		)
		file_names = [c.name for c in files]

		if not file_names:
			return

		folder = frappe.get_doc(
			{"doctype": "File", "file_name": "Transaction Deletion Review", "is_folder": 1, "folder": "Home"}
		).insert(ignore_permissions=True, ignore_if_duplicate=True)
		file = qb.DocType("File")

		for batch in create_batch(file_names, self.batch_size):
			qb.update(file).set(file.attached_to_doctype, None).set(file.attached_to_name, None).set(
				file.attached_to_field, None
			).set(file.folder, folder.name).where(file.name.isin(batch)).run()
		self.add_comment(
			"Info",
			_("Detached attachments are retained in {0} for review.").format(
				get_link_to_form("File", folder.name)
			),
		)


@frappe.whitelist()
def get_doctypes_to_be_ignored():
	doctypes_to_be_ignored = [
		"Account",
		"Cost Center",
		"Cost Center Allocation",
		"Warehouse",
		"Inventory Level",
		"Budget",
		"Party Account",
		"Employee",
		"Sales Taxes and Charges Template",
		"Purchase Taxes and Charges Template",
		"POS Profile",
		"BOM",
		"Company",
		"Bank Account",
		"Item Tax Template",
		"Mode of Payment",
		"Mode of Payment Account",
		"Item Default",
		"Customer",
		"Supplier",
		"Department",
		"Accounting Dimension Filter",
		"Accounting Period",
		"Asset Maintenance Team",
		"Authorization Rule",
		"Bank Transaction Rule",
		"Communication",
		"Dunning Type",
		"Email Account",
		"Email Digest",
		"Journal Entry Template",
		"Loyalty Program",
		"Plant Floor",
		"Pricing Rule",
		"Project",
		"Promotional Scheme",
		"Putaway Rule",
		"Shareholder",
		"Shipping Rule",
		"South Africa VAT Settings",
		"Tax Rule",
		"UAE VAT Settings",
		"Vehicle",
	]

	doctypes_to_be_ignored.extend(frappe.get_hooks("company_data_to_be_ignored") or [])

	return doctypes_to_be_ignored


@frappe.whitelist()
def export_to_delete_template(name: str):
	"""Export To Delete list as CSV via URL access"""
	frappe.only_for("System Manager")
	doc = frappe.get_doc("Transaction Deletion Record", name)
	doc.check_permission("read")
	return doc.export_to_delete_template_method()


@frappe.whitelist()
def process_import_template(transaction_deletion_record_name: str, file_url: str):
	"""Import CSV template and populate To Delete list"""
	import os

	doc = frappe.get_doc("Transaction Deletion Record", transaction_deletion_record_name)
	doc.check_permission("write")

	if not file_url or ".." in file_url:
		frappe.throw(_("Invalid file URL"))

	try:
		file_doc = frappe.get_doc("File", {"file_url": file_url})
	except frappe.DoesNotExistError:
		frappe.throw(_("File not found"))

	if (
		file_doc.attached_to_doctype != "Transaction Deletion Record"
		or file_doc.attached_to_name != transaction_deletion_record_name
	):
		frappe.throw(_("File does not belong to this Transaction Deletion Record"))

	if not file_doc.file_name or not file_doc.file_name.lower().endswith(".csv"):
		frappe.throw(_("Only CSV files are allowed"))

	file_path = file_doc.get_full_path()

	if not os.path.isfile(file_path):
		frappe.throw(_("File not found on server"))

	# nosemgrep: frappe-semgrep-rules.rules.security.frappe-security-file-traversal -- path comes from a File document or upload
	with open(file_path, encoding="utf-8") as f:
		csv_content = f.read()

	return doc.import_to_delete_template_method(csv_content)


@frappe.whitelist()
@request_cache
def is_deletion_doc_running(company: str | None = None, err_msg: str | None = None):
	"""Check if any deletion is running globally

	The company parameter is kept for backwards compatibility but is now ignored.
	"""
	running_deletion_job = frappe.db.get_value(
		"Transaction Deletion Record",
		{"docstatus": 1, "status": ("in", ["Running", "Queued"])},
		"name",
	)

	if not running_deletion_job:
		return

	frappe.throw(
		title=_("Deletion in Progress!"),
		msg=_("Transaction Deletion Record {0} is already running. {1}").format(
			get_link_to_form("Transaction Deletion Record", running_deletion_job), err_msg or ""
		),
	)


def check_for_running_deletion_job(doc, method=None):
	"""Hook function called on document validate - checks Redis cache for running deletions"""
	if doc.doctype in LEDGER_ENTRY_DOCTYPES:
		return

	if doc.doctype in PROTECTED_CORE_DOCTYPES:
		return

	deletion_name = frappe.cache.get_value(f"deletion_running_doctype:{doc.doctype}")

	if deletion_name:
		frappe.throw(
			title=_("Deletion in Progress!"),
			msg=_(
				"Transaction Deletion Record {0} is currently deleting {1}. Cannot save documents until deletion completes."
			).format(
				get_link_to_form("Transaction Deletion Record", deletion_name), frappe.bold(doc.doctype)
			),
		)
