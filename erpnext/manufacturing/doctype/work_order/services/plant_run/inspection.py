import frappe
from frappe import _


def submit_quality_inspection(job_card_name: str, readings: list[dict] | None = None):
	"""Submit an In Process Quality Inspection for a draft Job Card and link it to the Job Card."""
	frappe.has_permission("Quality Inspection", "submit", throw=True)
	job_card = frappe.get_doc("Job Card", job_card_name)
	job_card.check_permission("write")
	if job_card.docstatus != 0:
		frappe.throw(_("Quality Inspection can be added only to a draft Job Card"))
	if is_inspection_submitted(job_card):
		return

	inspection = make_quality_inspection(job_card)
	set_readings(inspection, readings or [])
	inspection.insert()
	inspection.submit()
	job_card.db_set("quality_inspection", inspection.name)


def is_inspection_submitted(job_card):
	if not job_card.quality_inspection:
		return False
	return frappe.db.get_value("Quality Inspection", job_card.quality_inspection, "docstatus") == 1


def make_quality_inspection(job_card):
	template = job_card.quality_inspection_template or frappe.get_cached_value(
		"Operation", job_card.operation, "quality_inspection_template"
	)
	if not template:
		frappe.throw(_("No Quality Inspection Template is configured for this operation."))

	inspection = frappe.new_doc("Quality Inspection")
	inspection.update(
		{
			"inspection_type": "In Process",
			"reference_type": "Job Card",
			"reference_name": job_card.name,
			"item_code": job_card.finished_good or job_card.production_item,
			"bom_no": job_card.bom_no,
			"quality_inspection_template": template,
			"sample_size": 1,
			"inspected_by": frappe.session.user,
		}
	)
	inspection.get_item_specification_details()
	return inspection


def set_readings(inspection, readings):
	"""Measured values are judged by the Quality Inspection; other checks take the given status."""
	entries = {entry.get("specification"): entry for entry in readings}
	for reading in inspection.readings:
		entry = entries.get(reading.specification)
		if not entry:
			continue
		value = entry.get("reading_value")
		is_measured = reading.numeric or reading.formula_based_criteria
		if not is_measured:
			reading.manual_inspection = 1
			reading.status = entry.get("status") or "Accepted"
		if value not in (None, ""):
			reading.reading_value = value
			if is_measured:
				reading.reading_1 = value
