import frappe


def execute():
	frappe.reload_doc("stock", "doctype", "inventory_level")

	frappe.db.sql(
		"""
        UPDATE `tabInventory Level` b
        INNER JOIN `tabWarehouse` w ON b.warehouse = w.name
        SET b.company = w.company
        WHERE b.company IS NULL OR b.company = ''
    """
	)
