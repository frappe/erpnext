# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and contributors
# For license information, please see license.txt

from erpnext.selling.doctype.return_form.install import after_install


def execute():
	after_install()
