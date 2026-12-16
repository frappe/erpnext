from frappe import _


def get_data():
	return {
		"fieldname": "job_card",
		"transactions": [
			{"label": _("Transactions"), "items": ["Material Request", "Stock Entry"]},
			{"label": _("Subcontracting"), "items": ["Purchase Order", "Subcontracting Order"]},
		],
	}
