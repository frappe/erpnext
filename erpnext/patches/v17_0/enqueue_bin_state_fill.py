import frappe


def execute():
	frappe.enqueue(
		"erpnext.stock.bin_state.fill_bin_state",
		queue="long",
		job_id="fill_bin_state",
		deduplicate=True,
		enqueue_after_commit=True,
	)
