from frappe import _


def get_data():
	return {
		"fieldname": "periodic_quality_check",
		"transactions": [
			{
				"label": _("Re-test"),
				"items": ["Stock Entry", "Quality Control Lot", "Quality Inspection"],
			},
		],
	}
