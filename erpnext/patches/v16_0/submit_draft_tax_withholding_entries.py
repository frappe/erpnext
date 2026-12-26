import frappe


def execute():
	"""Tax Withholding Entries reopened under a submitted or cancelled document were left as drafts."""
	parents = {}
	for row in frappe.get_all(
		"Tax Withholding Entry", filters={"docstatus": 0}, fields=["parent", "parenttype"]
	):
		if row.parenttype and row.parent:
			parents.setdefault(row.parenttype, set()).add(row.parent)

	entry = frappe.qb.DocType("Tax Withholding Entry")
	for parenttype, names in parents.items():
		for docstatus in (1, 2):
			matched = frappe.get_all(
				parenttype, filters={"name": ("in", list(names)), "docstatus": docstatus}, pluck="name"
			)
			if matched:
				frappe.qb.update(entry).set(entry.docstatus, docstatus).where(
					(entry.parenttype == parenttype) & entry.parent.isin(matched) & (entry.docstatus == 0)
				).run()
