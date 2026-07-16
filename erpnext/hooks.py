app_name = "erpnext"
app_title = "ERPNext"
app_publisher = "Frappe Technologies Pvt. Ltd."
app_description = """ERP made simple"""
app_icon = "fa fa-th"
app_color = "#e74c3c"
app_email = "hello@frappe.io"
app_license = "GNU General Public License (v3)"
source_link = "https://github.com/frappe/erpnext"
app_logo_url = "/assets/erpnext/images/erpnext-logo.svg"
app_home = "/desk/home"

add_to_apps_screen = [
	{
		"name": app_name,
		"logo": "/assets/erpnext/images/erpnext-logo.svg",
		"title": app_title,
		"route": app_home,
		"setup_wizard_text": "Let's give your business a home.",
		"has_permission": "erpnext.check_app_permission",
		"sequence_id": 1,
	}
]

# Modules that are only accessible via code and not via the UI. These modules are not shown in the sidebar or in the modules list.
code_only_modules = {
	# Integrations and Utilities are a handful of settings and tools each, so they sit in the Setup
	# sidebar with the rest of the configuration rather than taking two places in the dock.
	"ERPNext Integrations": ["Setup"],
	"Utilities": ["Setup"],
	"Telephony": ["Setup"],
	# Its one doctype, Communication Medium, describes how a call reaches someone, so it sits in
	# the Integrations section beside the call settings rather than in a shell of its own.
	"Communication": ["Setup"],
	"EDI": ["Setup"],
	"Bulk Transaction": ["Setup"],
	# Subcontracting is sending work out to be manufactured, so its orders and receipts live in the
	# Manufacturing sidebar.
	"Subcontracting": ["Manufacturing"],
	# Its records are country-specific tax settings and returns, so they sit with the rest of the
	# tax setup and reports in Accounts.
	"Regional": ["Accounts"],
	# Maintenance schedules and visits are after-sales upkeep of what was sold, so they live in a
	# Maintenance section of the Quality sidebar.
	"Maintenance": ["Quality Management"],
}

develop_version = "17.x.x-develop"

app_include_js = "erpnext.bundle.js"
app_include_css = "erpnext.bundle.css"
web_include_css = "erpnext-web.bundle.css"
email_css = "email_erpnext.bundle.css"

app_include_icons = [
	"/assets/erpnext/icons/pos-icons.svg",
	"/assets/erpnext/icons/module-icons.svg",
]

web_include_icons = [
	"/assets/erpnext/icons/pos-icons.svg",
]

doctype_js = {
	"Address": "public/js/address.js",
	"Customer": [
		"public/js/party_overview.js",
		"public/js/customer_overview.js",
		"public/js/party_items.js",
	],
	"Supplier": [
		"public/js/party_overview.js",
		"public/js/supplier_overview.js",
		"public/js/party_items.js",
	],
	"Sales Order": "public/js/sales_order_proforma.js",
	"Communication": "public/js/communication.js",
	"Event": "public/js/event.js",
	"Newsletter": "public/js/newsletter.js",
	"Contact": "public/js/contact.js",
}
doctype_list_js = {
	"Code List": [
		"edi/doctype/code_list/code_list_import.js",
	],
	"Common Code": [
		"edi/doctype/code_list/code_list_import.js",
	],
}

page_js = {"print": "public/js/print.js"}

extend_doctype_class = {"Address": "erpnext.accounts.custom.address.ERPNextAddress"}

override_whitelisted_methods = {
	"frappe.www.contact.send_message": "erpnext.templates.utils.send_message",
	"erpnext.accounts.doctype.accounting_dimension.accounting_dimension.get_dimensions": "erpnext.accounts.doctype.accounting_dimension.accounting_dimension.get_dimensions_for_user",
}

welcome_email = "erpnext.setup.utils.welcome_email"

# setup wizard
setup_wizard_requires = "assets/erpnext/js/setup_wizard.js"
setup_wizard_stages = "erpnext.setup.setup_wizard.setup_wizard.get_setup_stages"

before_install = "erpnext.setup.utils.validate_payments_compatibility"
after_install = "erpnext.setup.install.after_install"

after_app_install = "erpnext.setup.install.after_app_install"
after_app_uninstall = "erpnext.setup.install.after_app_uninstall"
after_migrate = "erpnext.setup.doctype.territory.territory.restrict_customer_territory_permissions"

before_migrate = "erpnext.setup.utils.validate_payments_compatibility"

# patches that must stop the migration when they fail, even with `bench migrate --skip-failing`
never_skip_patches = [
	"erpnext.patches.v16_0.update_serial_batch_entries",
	"erpnext.patches.v16_0.move_sub_assembly_rate_setting_to_bom_item",
]

boot_session = "erpnext.startup.boot.boot_session"
notification_config = "erpnext.startup.notifications.get_notification_config"
filters_config = "erpnext.startup.filters.get_filters_config"
additional_print_settings = "erpnext.controllers.print_settings.get_print_settings"

on_session_creation = "erpnext.portal.utils.create_customer_or_supplier"

treeviews = [
	"Account",
	"Cost Center",
	"Warehouse",
	"Item Group",
	"Customer Group",
	"Supplier Group",
	"Sales Person",
	"Territory",
	"Department",
]

demo_master_doctypes = [
	"item_group",
	"item",
	"customer_group",
	"supplier_group",
	"customer",
	"supplier",
]

jinja = {
	"methods": [
		"erpnext.stock.serial_batch_bundle.get_serial_or_batch_nos",
	],
}

# website
webform_list_context = "erpnext.controllers.website_list_for_contact.get_webform_list_context"

calendars = ["Task", "Work Order", "Sales Order", "Holiday List", "ToDo"]

website_generators = ["BOM", "Sales Partner"]

website_context = {
	"favicon": "/assets/erpnext/images/erpnext-favicon.svg",
	"splash_image": "/assets/erpnext/images/erpnext-logo.svg",
}

# nosemgrep
website_route_rules = [
	{"from_route": "/orders", "to_route": "Sales Order"},
	{
		"from_route": "/orders/<path:name>",
		"to_route": "order",
		"defaults": {"doctype": "Sales Order", "parents": [{"label": "Orders", "route": "orders"}]},
	},
	{"from_route": "/invoices", "to_route": "Sales Invoice"},
	{
		"from_route": "/invoices/<path:name>",
		"to_route": "order",
		"defaults": {
			"doctype": "Sales Invoice",
			"parents": [{"label": "Invoices", "route": "invoices"}],
		},
	},
	{"from_route": "/supplier-quotations", "to_route": "Supplier Quotation"},
	{
		"from_route": "/supplier-quotations/<path:name>",
		"to_route": "order",
		"defaults": {
			"doctype": "Supplier Quotation",
			"parents": [{"label": "Supplier Quotation", "route": "supplier-quotations"}],
		},
	},
	{"from_route": "/purchase-orders", "to_route": "Purchase Order"},
	{
		"from_route": "/purchase-orders/<path:name>",
		"to_route": "order",
		"defaults": {
			"doctype": "Purchase Order",
			"parents": [{"label": "Purchase Order", "route": "purchase-orders"}],
		},
	},
	{
		"from_route": "/purchase-orders/<path:name>",
		"to_route": "order",
		"defaults": {
			"doctype": "Purchase Order",
			"parents": [{"label": "Purchase Order", "route": "purchase-orders"}],
		},
	},
	{"from_route": "/purchase-invoices", "to_route": "Purchase Invoice"},
	{
		"from_route": "/purchase-invoices/<path:name>",
		"to_route": "order",
		"defaults": {
			"doctype": "Purchase Invoice",
			"parents": [{"label": "Purchase Invoice", "route": "purchase-invoices"}],
		},
	},
	{"from_route": "/quotations", "to_route": "Quotation"},
	{
		"from_route": "/quotations/<path:name>",
		"to_route": "order",
		"defaults": {
			"doctype": "Quotation",
			"parents": [{"label": "Quotations", "route": "quotations"}],
		},
	},
	{"from_route": "/shipments", "to_route": "Delivery Note"},
	{
		"from_route": "/shipments/<path:name>",
		"to_route": "order",
		"defaults": {
			"doctype": "Delivery Note",
			"parents": [{"label": "Shipments", "route": "shipments"}],
		},
	},
	{"from_route": "/rfq", "to_route": "Request for Quotation"},
	{
		"from_route": "/rfq/<path:name>",
		"to_route": "rfq",
		"defaults": {
			"doctype": "Request for Quotation",
			"parents": [{"label": "Request for Quotation", "route": "rfq"}],
		},
	},
	{"from_route": "/addresses", "to_route": "Address"},
	{
		"from_route": "/addresses/<path:name>",
		"to_route": "addresses",
		"defaults": {"doctype": "Address", "parents": [{"label": "Addresses", "route": "addresses"}]},
	},
	{"from_route": "/boms", "to_route": "BOM"},
	{"from_route": "/timesheets", "to_route": "Timesheet"},
	{"from_route": "/material-requests", "to_route": "Material Request"},
	{
		"from_route": "/material-requests/<path:name>",
		"to_route": "material_request_info",
		"defaults": {
			"doctype": "Material Request",
			"parents": [{"label": "Material Request", "route": "material-requests"}],
		},
	},
	{"from_route": "/project", "to_route": "Project"},
	{"from_route": "/tasks", "to_route": "Task"},
	{"from_route": "/banking/<path:app_path>", "to_route": "banking"},
]

standard_navbar_items = [
	{
		"item_label": "Delete Demo Data",
		"item_type": "Action",
		"action": "erpnext.demo.clear_demo();",
		"is_standard": 1,
		"condition": "eval: frappe.boot.sysdefaults.demo_company && frappe.boot.sysdefaults.demo_company.length > 0",
		"icon": "trash",
	},
]

standard_portal_menu_items = [
	{"title": "Projects", "route": "/project", "reference_doctype": "Project", "role": "Customer"},
	{
		"title": "Request for Quotations",
		"route": "/rfq",
		"reference_doctype": "Request for Quotation",
		"role": "Supplier",
	},
	{
		"title": "Supplier Quotation",
		"route": "/supplier-quotations",
		"reference_doctype": "Supplier Quotation",
		"role": "Supplier",
	},
	{
		"title": "Purchase Orders",
		"route": "/purchase-orders",
		"reference_doctype": "Purchase Order",
		"role": "Supplier",
	},
	{
		"title": "Purchase Invoices",
		"route": "/purchase-invoices",
		"reference_doctype": "Purchase Invoice",
		"role": "Supplier",
	},
	{
		"title": "Quotations",
		"route": "/quotations",
		"reference_doctype": "Quotation",
		"role": "Customer",
	},
	{
		"title": "Orders",
		"route": "/orders",
		"reference_doctype": "Sales Order",
		"role": "Customer",
	},
	{
		"title": "Invoices",
		"route": "/invoices",
		"reference_doctype": "Sales Invoice",
		"role": "Customer",
	},
	{
		"title": "Shipments",
		"route": "/shipments",
		"reference_doctype": "Delivery Note",
		"role": "Customer",
	},
	{"title": "Issues", "route": "/issues", "reference_doctype": "Issue", "role": "Customer"},
	{"title": "Addresses", "route": "/addresses", "reference_doctype": "Address", "role": "Customer"},
	{
		"title": "Timesheets",
		"route": "/timesheets",
		"reference_doctype": "Timesheet",
		"role": "Customer",
	},
	{"title": "Newsletter", "route": "/newsletters", "reference_doctype": "Newsletter"},
	{
		"title": "Material Request",
		"route": "/material-requests",
		"reference_doctype": "Material Request",
		"role": "Customer",
	},
	{"title": "Appointment Booking", "route": "/book_appointment"},
]

sounds = [
	{"name": "incoming-call", "src": "/assets/erpnext/sounds/incoming-call.mp3", "volume": 0.2},
	{"name": "call-disconnect", "src": "/assets/erpnext/sounds/call-disconnect.mp3", "volume": 0.2},
	{"name": "numpad-touch", "src": "/assets/erpnext/sounds/numpad-touch.mp3", "volume": 0.8},
]

permission_query_conditions = {
	"Employee": "erpnext.setup.doctype.employee.employee.get_permission_query_conditions",
	"Asset Activity": "erpnext.assets.doctype.asset_activity.asset_activity.get_permission_query_conditions",
	"Contract": "erpnext.crm.doctype.contract.contract.get_permission_query_conditions",
	"Item": "erpnext.stock.doctype.company_restriction.company_restriction.get_permission_query_conditions",
	"Customer": "erpnext.stock.doctype.company_restriction.company_restriction.get_permission_query_conditions",
	"Supplier": "erpnext.stock.doctype.company_restriction.company_restriction.get_permission_query_conditions",
	"Voice Call Settings": "erpnext.telephony.doctype.voice_call_settings.voice_call_settings.get_permission_query_conditions",
	"Call Log": "erpnext.telephony.doctype.call_log.call_log.get_permission_query_conditions",
	"Activity Cost": "erpnext.controllers.linked_company_permission.get_permission_query_conditions",
	"Asset Maintenance Log": "erpnext.controllers.linked_company_permission.get_permission_query_conditions",
	"Asset Shift Allocation": "erpnext.controllers.linked_company_permission.get_permission_query_conditions",
	"Bank Guarantee": "erpnext.controllers.linked_company_permission.get_permission_query_conditions",
	"Delivery Schedule Item": "erpnext.controllers.linked_company_permission.get_permission_query_conditions",
	"Packing Slip": "erpnext.controllers.linked_company_permission.get_permission_query_conditions",
	"Process Payment Reconciliation Log": "erpnext.controllers.linked_company_permission.get_permission_query_conditions",
	"Process Period Closing Voucher": "erpnext.controllers.linked_company_permission.get_permission_query_conditions",
	"Process Subscription": "erpnext.controllers.linked_company_permission.get_permission_query_conditions",
	"Project Update": "erpnext.controllers.linked_company_permission.get_permission_query_conditions",
	"*": "erpnext.stock.doctype.company_restriction.company_restriction.get_inherited_permission_query_conditions",
}

has_permission = {
	"Employee": "erpnext.setup.doctype.employee.employee.has_permission",
	"Asset Activity": "erpnext.assets.doctype.asset_activity.asset_activity.has_permission",
	"Contract": "erpnext.crm.doctype.contract.contract.has_permission",
	"Item": "erpnext.stock.doctype.company_restriction.company_restriction.has_permission",
	"Customer": "erpnext.stock.doctype.company_restriction.company_restriction.has_permission",
	"Supplier": "erpnext.stock.doctype.company_restriction.company_restriction.has_permission",
	"Voice Call Settings": "erpnext.telephony.doctype.voice_call_settings.voice_call_settings.has_permission",
	"Call Log": "erpnext.telephony.doctype.call_log.call_log.has_permission",
	"Activity Cost": "erpnext.controllers.linked_company_permission.has_permission",
	"Asset Maintenance Log": "erpnext.controllers.linked_company_permission.has_permission",
	"Asset Shift Allocation": "erpnext.controllers.linked_company_permission.has_permission",
	"Bank Guarantee": "erpnext.controllers.linked_company_permission.has_permission",
	"Delivery Schedule Item": "erpnext.controllers.linked_company_permission.has_permission",
	"Packing Slip": "erpnext.controllers.linked_company_permission.has_permission",
	"Process Payment Reconciliation Log": "erpnext.controllers.linked_company_permission.has_permission",
	"Process Period Closing Voucher": "erpnext.controllers.linked_company_permission.has_permission",
	"Process Subscription": "erpnext.controllers.linked_company_permission.has_permission",
	"Project Update": "erpnext.controllers.linked_company_permission.has_permission",
	"*": "erpnext.stock.doctype.company_restriction.company_restriction.has_inherited_permission",
}

has_website_permission = {
	"Sales Order": "erpnext.controllers.website_list_for_contact.has_website_permission",
	"Quotation": "erpnext.controllers.website_list_for_contact.has_website_permission",
	"Sales Invoice": "erpnext.controllers.website_list_for_contact.has_website_permission",
	"Supplier Quotation": "erpnext.controllers.website_list_for_contact.has_website_permission",
	"Purchase Order": "erpnext.controllers.website_list_for_contact.has_website_permission",
	"Purchase Invoice": "erpnext.controllers.website_list_for_contact.has_website_permission",
	"Material Request": "erpnext.controllers.website_list_for_contact.has_website_permission",
	"Delivery Note": "erpnext.controllers.website_list_for_contact.has_website_permission",
	"Issue": "erpnext.support.doctype.issue.issue.has_website_permission",
	"Timesheet": "erpnext.controllers.website_list_for_contact.has_website_permission",
}


period_closing_doctypes = [
	"Sales Invoice",
	"Purchase Invoice",
	"Journal Entry",
	"Bank Clearance",
	"Stock Entry",
	"Dunning",
	"Invoice Discounting",
	"Payment Entry",
	"Period Closing Voucher",
	"Process Deferred Accounting",
	"Asset",
	"Asset Capitalization",
	"Asset Repair",
	"Delivery Note",
	"Landed Cost Voucher",
	"Purchase Receipt",
	"Stock Reconciliation",
	"Subcontracting Receipt",
]

sqlite_search = ["erpnext.stock.doctype.item.item_search.ItemSearch"]

doc_events = {
	"*": {
		"validate": [
			"erpnext.support.doctype.service_level_agreement.service_level_agreement.apply",
			"erpnext.setup.doctype.transaction_deletion_record.transaction_deletion_record.check_for_running_deletion_job",
			"erpnext.stock.doctype.company_restriction.company_restriction.validate_transaction_company",
		],
	},
	tuple(period_closing_doctypes): {
		"validate": "erpnext.accounts.doctype.accounting_period.accounting_period.validate_accounting_period_on_doc_save",
	},
	("Item", "Customer", "Supplier"): {
		"validate": "erpnext.stock.doctype.company_restriction.company_restriction.validate_allowed_companies",
	},
	"Stock Entry": {
		"on_submit": "erpnext.stock.doctype.material_request.material_request.update_completed_and_requested_qty",
		"on_cancel": "erpnext.stock.doctype.material_request.material_request.update_completed_and_requested_qty",
	},
	("Item", "Item Group"): {
		"validate": "erpnext.stock.doctype.item_quality_trigger.item_quality_trigger.validate_item_quality_triggers",
	},
	(
		"Purchase Receipt",
		"Purchase Invoice",
		"Stock Entry",
		"Subcontracting Receipt",
		# customer returns bring stock back in and can quarantine it
		"Delivery Note",
		"Sales Invoice",
	): {
		"on_submit": [
			"erpnext.stock.services.quality_trigger_resolution.validate_inspected_serial_consistency",
			"erpnext.stock.services.quality_quarantine.create_quality_control_lots",
		],
		"before_cancel": "erpnext.stock.services.quality_quarantine.block_cancel_when_lot_decided",
		"on_cancel": "erpnext.stock.services.quality_quarantine.handle_source_document_cancel",
	},
	("Purchase Receipt", "Purchase Invoice", "Subcontracting Receipt"): {
		"before_submit": "erpnext.stock.services.quality_returns.update_lots_for_purchase_return",
		"on_submit": "erpnext.stock.services.quality_returns.update_lots_for_purchase_return",
		"on_cancel": "erpnext.stock.services.quality_returns.update_lots_for_purchase_return",
	},
	("Purchase Receipt", "Subcontracting Receipt"): {
		"before_submit": [
			"erpnext.stock.services.goods_inward.validate_custody_claims",
			"erpnext.stock.services.goods_inward.update_goods_inward_note_on_receipt",
		],
		"on_submit": "erpnext.stock.services.goods_inward.update_goods_inward_note_on_receipt",
		"on_cancel": "erpnext.stock.services.goods_inward.update_goods_inward_note_on_receipt",
	},
	"Stock Reconciliation": {
		"validate": "erpnext.stock.services.quality_quarantine.block_stock_reconciliation_on_quality_warehouse",
	},
	"Quality Inspection": {
		"on_submit": "erpnext.stock.services.quality_release.process_inspection_result",
		"on_cancel": "erpnext.stock.services.quality_release.reverse_inspection_result",
	},
	"User": {
		"after_insert": "frappe.contacts.doctype.contact.contact.update_contact",
		"validate": "erpnext.setup.doctype.employee.employee.validate_employee_role",
		"on_update": "erpnext.portal.utils.set_default_role",
	},
	"Communication": {
		"on_update": [
			"erpnext.support.doctype.service_level_agreement.service_level_agreement.on_communication_update",
			"erpnext.support.doctype.issue.issue.set_first_response_time",
			"erpnext.support.doctype.issue.issue.reopen_issue_without_sla",
		],
		"after_insert": [
			"erpnext.crm.utils.link_communications_with_prospect",
			"erpnext.crm.utils.update_modified_timestamp",
		],
	},
	"Event": {
		"after_insert": "erpnext.crm.utils.link_events_with_prospect",
	},
	"Contact Us Settings": {
		"on_update": "erpnext.crm.utils.disable_opportunity_creation_on_contact_us_disabled",
	},
	"Sales Invoice": {
		"on_submit": [
			"erpnext.regional.italy.utils.sales_invoice_on_submit",
		],
		"on_cancel": [
			"erpnext.regional.italy.utils.sales_invoice_on_cancel",
		],
		"on_trash": "erpnext.regional.check_deletion_permission",
	},
	"Purchase Invoice": {
		"validate": [
			"erpnext.regional.united_arab_emirates.utils.update_grand_total_for_rcm",
			"erpnext.regional.united_arab_emirates.utils.validate_returns",
		],
		# a stock-updating invoice receives like a receipt: it draws from and
		# books back onto Goods Inward Notes, and must respect their claims
		"before_submit": [
			"erpnext.stock.services.goods_inward.validate_custody_claims",
			"erpnext.stock.services.goods_inward.update_goods_inward_note_on_receipt",
		],
		"on_submit": "erpnext.stock.services.goods_inward.update_goods_inward_note_on_receipt",
		"on_cancel": "erpnext.stock.services.goods_inward.update_goods_inward_note_on_receipt",
	},
	"Payment Entry": {
		"on_trash": "erpnext.regional.check_deletion_permission",
	},
	"Company": {
		"after_rename": "erpnext.regional.rename_vat_settings",
	},
	"Address": {
		"validate": [
			"erpnext.regional.italy.utils.set_state_code",
		],
	},
	"Contact": {
		"on_trash": "erpnext.support.doctype.issue.issue.update_issue",
		"on_update": "erpnext.telephony.doctype.call_log.call_log.link_existing_conversations",
		"validate": ["erpnext.crm.utils.update_lead_phone_numbers"],
	},
	"Lead": {
		"on_update": "erpnext.telephony.doctype.call_log.call_log.link_existing_conversations",
	},
	"Email Unsubscribe": {
		"after_insert": "erpnext.crm.doctype.email_campaign.email_campaign.unsubscribe_recipient"
	},
	"Integration Request": {
		"validate": "erpnext.accounts.doctype.payment_request.payment_request.validate_payment"
	},
	# after the controller's validate and the doctype's own validate hooks above, so the terms see the values they set
	(
		"Quotation",
		"Sales Order",
		"Delivery Note",
		"Sales Invoice",
		"POS Invoice",
		"Supplier Quotation",
		"Purchase Order",
		"Purchase Receipt",
		"Purchase Invoice",
		"Material Request",
		"Request for Quotation",
	): {
		"validate": "erpnext.setup.doctype.terms_and_conditions.terms_and_conditions.set_terms",
	},
}

# function should expect the variable and doc as arguments
naming_series_variables_list = ["FY", "TFY", "ABBR", "MM", "DD", "YY", "YYYY", "JJJ", "WW"]
naming_series_variables = {
	variable: "erpnext.accounts.utils.parse_naming_series_variable"
	for variable in naming_series_variables_list
}

auto_cancel_exempted_doctypes = [
	"Payment Entry",
	"GL Entry",
	"Stock Ledger Entry",
	"Payment Ledger Entry",
	"Advance Payment Ledger Entry",
	"Account Closing Balance",
	"Asset Depreciation Schedule",
]

scheduler_events = {
	"cron": {
		"0/15 * * * *": [
			"erpnext.manufacturing.doctype.bom_update_log.bom_update_log.resume_bom_cost_update_jobs",
			"erpnext.stock.doctype.repost_item_valuation.repost_item_valuation.run_parallel_reposting",
		],
		# Daily but offset by 45 minutes
		"45 0 * * *": [],
	},
	"hourly": [
		"erpnext.projects.doctype.project.project.hourly_reminder",
		"erpnext.support.doctype.service_level_agreement.service_level_agreement.fail_overdue_agreements",
	],
	"hourly_long": [],
	"hourly_maintenance": [
		"erpnext.crm.doctype.appointment.appointment.handle_expired_unverified_appointments",
		"erpnext.stock.doctype.repost_item_valuation.repost_item_valuation.repost_entries",
		"erpnext.utilities.bulk_transaction.retry",
		"erpnext.projects.doctype.project.project.collect_project_status",
		"erpnext.projects.doctype.project.project.project_status_update_reminder",
		"erpnext.erpnext_integrations.doctype.plaid_settings.plaid_settings.automatic_synchronization",
		"erpnext.utilities.doctype.video.video.update_youtube_data",
		"erpnext.accounts.doctype.bank_transaction_rule.bank_transaction_rule.scheduler_run_rule_evaluation",
	],
	"daily": [
		"erpnext.stock.services.quality_retest.process_periodic_retests",
		"erpnext.stock.services.quality_quarantine.remind_pending_quality_inspections",
	],
	"daily_long": [],
	"daily_maintenance": [
		"erpnext.support.doctype.issue.issue.auto_close_tickets",
		"erpnext.crm.doctype.opportunity.opportunity.auto_close_opportunity",
		"erpnext.controllers.accounts_controller.update_invoice_status",
		"erpnext.accounts.doctype.fiscal_year.fiscal_year.auto_create_fiscal_year",
		"erpnext.projects.doctype.task.task.set_tasks_as_overdue",
		"erpnext.stock.doctype.serial_no.serial_no.update_maintenance_status",
		"erpnext.buying.doctype.supplier_scorecard.supplier_scorecard.refresh_scorecards",
		"erpnext.setup.doctype.company.company.cache_companies_monthly_sales_history",
		"erpnext.assets.doctype.asset.asset.update_maintenance_status",
		"erpnext.assets.doctype.asset.asset.make_post_gl_entry",
		"erpnext.crm.doctype.contract.contract.update_status_for_contracts",
		"erpnext.projects.doctype.project.project.update_project_sales_billing",
		"erpnext.projects.doctype.project.project.send_project_status_email_to_users",
		"erpnext.quality_management.doctype.quality_review.quality_review.review",
		"erpnext.support.doctype.service_level_agreement.service_level_agreement.check_agreement_status",
		"erpnext.crm.doctype.email_campaign.email_campaign.send_email_to_leads_or_contacts",
		"erpnext.crm.doctype.email_campaign.email_campaign.set_email_campaign_status",
		"erpnext.selling.doctype.quotation.quotation.set_expired_status",
		"erpnext.buying.doctype.supplier_quotation.supplier_quotation.set_expired_status",
		"erpnext.accounts.doctype.process_statement_of_accounts.process_statement_of_accounts.send_auto_email",
		"erpnext.accounts.utils.auto_create_exchange_rate_revaluation_daily",
		"erpnext.accounts.utils.run_ledger_health_checks",
		"erpnext.assets.doctype.asset_maintenance_log.asset_maintenance_log.update_asset_maintenance_log_status",
		"erpnext.stock.reorder_item.reorder_item",
		"erpnext.accounts.doctype.process_subscription.process_subscription.create_subscription_process",
		"erpnext.setup.doctype.email_digest.email_digest.send",
		"erpnext.manufacturing.doctype.bom_update_tool.bom_update_tool.auto_update_latest_price_in_all_boms",
		"erpnext.crm.utils.open_leads_opportunities_based_on_todays_event",
		"erpnext.assets.doctype.asset.depreciation.post_depreciation_entries",
	],
	"weekly": [
		"erpnext.accounts.utils.auto_create_exchange_rate_revaluation_weekly",
		"erpnext.stock.stock_ledger_audit.audit_stock_ledger_entries",
	],
	"monthly_long": [
		"erpnext.accounts.deferred_revenue.process_deferred_accounting",
		"erpnext.accounts.utils.auto_create_exchange_rate_revaluation_monthly",
	],
}

email_brand_image = "assets/erpnext/images/erpnext-logo.jpg"

default_mail_footer = """
	<span>
		Sent via
		<a class="text-muted" href="https://frappe.io/erpnext?source=via_email_footer" target="_blank">
			ERPNext
		</a>
	</span>
"""

get_translated_dict = {("doctype", "Global Defaults"): "frappe.geo.country_info.get_translated_dict"}

get_site_info = "erpnext.utilities.get_site_info"

payment_gateway_enabled = "erpnext.accounts.utils.create_payment_gateway_account"

communication_doctypes = ["Customer", "Supplier"]

advance_payment_receivable_doctypes = ["Sales Order"]
advance_payment_payable_doctypes = ["Purchase Order"]

invoice_doctypes = ["Sales Invoice", "Purchase Invoice"]

# Default accounts of a Company. Other apps add their own purposes the same way.
company_default_accounts = ["erpnext.accounts.default_accounts.get_erpnext_purposes"]

bank_reconciliation_doctypes = [
	"Payment Entry",
	"Journal Entry",
	"Purchase Invoice",
	"Sales Invoice",
]

accounting_dimension_doctypes = [
	"GL Entry",
	"Payment Ledger Entry",
	"Sales Invoice",
	"Purchase Invoice",
	"Payment Entry",
	"Asset",
	"Stock Entry",
	"Budget",
	"Delivery Note",
	"Sales Invoice Item",
	"Purchase Invoice Item",
	"Purchase Order Item",
	"Sales Order Item",
	"Journal Entry Account",
	"Journal Entry Template Account",
	"Material Request Item",
	"Delivery Note Item",
	"Purchase Receipt Item",
	"Stock Entry Detail",
	"Payment Entry Deduction",
	"Sales Taxes and Charges",
	"Purchase Taxes and Charges",
	"Shipping Rule",
	"Landed Cost Item",
	"Landed Cost Taxes and Charges",
	"Asset Value Adjustment",
	"Asset Repair",
	"Asset Capitalization",
	"Loyalty Program",
	"Stock Reconciliation",
	"POS Profile",
	"Opening Invoice Creation Tool",
	"Opening Invoice Creation Tool Item",
	"Subscription",
	"Subscription Plan",
	"POS Invoice",
	"POS Invoice Item",
	"Purchase Order",
	"Purchase Receipt",
	"Sales Order",
	"Subcontracting Order",
	"Subcontracting Order Item",
	"Subcontracting Receipt",
	"Subcontracting Receipt Item",
	"Account Closing Balance",
	"Supplier Quotation",
	"Supplier Quotation Item",
	"Request for Quotation Item",
	"Payment Reconciliation",
	"Payment Reconciliation Allocation",
	"Payment Request",
	"Asset Movement Item",
	"Asset Depreciation Schedule",
	"Advance Taxes and Charges",
]

subscription_doctypes = ["Sales Invoice", "Purchase Invoice", "Payment Request", "POS Invoice"]

get_matching_queries = (
	"erpnext.accounts.doctype.bank_reconciliation_tool.bank_reconciliation_tool.get_matching_queries"
)

get_amounts_not_reflected_in_system_for_bank_reconciliation_statement = "erpnext.accounts.report.bank_reconciliation_statement.bank_reconciliation_statement.get_amounts_not_reflected_in_system_for_bank_reconciliation_statement"

get_payment_entries_for_bank_clearance = (
	"erpnext.accounts.doctype.bank_clearance.bank_clearance.get_payment_entries_for_bank_clearance"
)

get_entries_for_bank_clearance_summary = "erpnext.accounts.report.bank_clearance_summary.bank_clearance_summary.get_entries_for_bank_clearance_summary"

get_entries_for_bank_reconciliation_statement = "erpnext.accounts.report.bank_reconciliation_statement.bank_reconciliation_statement.get_entries_for_bank_reconciliation_statement"

regional_overrides = {
	"France": {"erpnext.tests.test_regional.test_method": "erpnext.regional.france.utils.test_method"},
	"United Arab Emirates": {
		"erpnext.controllers.taxes_and_totals.update_itemised_tax_data": "erpnext.regional.united_arab_emirates.utils.update_itemised_tax_data",
		"erpnext.accounts.doctype.purchase_invoice.purchase_invoice.make_regional_gl_entries": "erpnext.regional.united_arab_emirates.utils.make_regional_gl_entries",
	},
	"Saudi Arabia": {
		"erpnext.controllers.taxes_and_totals.update_itemised_tax_data": "erpnext.regional.united_arab_emirates.utils.update_itemised_tax_data"
	},
	"Italy": {
		"erpnext.controllers.taxes_and_totals.update_itemised_tax_data": "erpnext.regional.italy.utils.update_itemised_tax_data",
		"erpnext.controllers.accounts_controller.validate_regional": "erpnext.regional.italy.utils.sales_invoice_validate",
	},
}
user_data_fields = [
	{
		"doctype": "Lead",
		"filter_by": "email_id",
		"redact_fields": ["phone", "mobile_no", "fax", "website", "lead_name"],
	},
	{
		"doctype": "Opportunity",
		"filter_by": "contact_email",
		"redact_fields": ["contact_mobile", "contact_display", "customer_name"],
	},
]


# ERPNext doctypes for Global Search
global_search_doctypes = {
	"Default": [
		{"doctype": "Customer", "index": 0},
		{"doctype": "Supplier", "index": 1},
		{"doctype": "Item", "index": 2},
		{"doctype": "Sales Invoice", "index": 3},
		{"doctype": "Purchase Invoice", "index": 4},
		{"doctype": "Sales Order", "index": 5},
		{"doctype": "Purchase Order", "index": 6},
		{"doctype": "Quotation", "index": 7},
		{"doctype": "Delivery Note", "index": 8},
		{"doctype": "Purchase Receipt", "index": 9},
		{"doctype": "Payment Entry", "index": 10},
		{"doctype": "Journal Entry", "index": 11},
		{"doctype": "Lead", "index": 12},
		{"doctype": "Opportunity", "index": 13},
		{"doctype": "Supplier Quotation", "index": 14},
		{"doctype": "Material Request", "index": 15},
		{"doctype": "Stock Entry", "index": 16},
		{"doctype": "Work Order", "index": 17},
		{"doctype": "BOM", "index": 18},
		{"doctype": "Project", "index": 19},
		{"doctype": "Task", "index": 20},
		{"doctype": "Issue", "index": 21},
		{"doctype": "Asset", "index": 22},
		{"doctype": "Serial No", "index": 23},
		{"doctype": "Batch", "index": 24},
		{"doctype": "Employee", "index": 25},
	],
}

ignore_links_on_delete = [
	"Asset Activity",
	"Tax Withholding Entry",
]

additional_timeline_content = {"*": ["erpnext.telephony.doctype.call_log.call_log.get_linked_call_logs"]}


extend_bootinfo = [
	"erpnext.support.doctype.service_level_agreement.service_level_agreement.add_sla_doctypes",
	"erpnext.startup.boot.bootinfo",
]


default_log_clearing_doctypes = {
	"Repost Item Valuation": 60,
}

export_python_type_annotations = True

# Send non-GET requests for ERPNext's endpoints as native `application/json`
# bodies instead of form-encoded, per-key JSON-stringified values.
use_json_request_body = True

fields_for_group_similar_items = ["qty", "amount"]

# Translation
# ------------
# List of apps whose translatable strings should be excluded from this app's translations.
ignore_translatable_strings_from = ["frappe"]
require_type_annotated_api_methods = True

repost_allowed_doctypes = [
	"Sales Invoice",
	"Purchase Invoice",
	"Journal Entry",
	"Payment Entry",
	"Purchase Receipt",
]


# Data Import
# -----------
# Import a Customer or Supplier with its contacts and addresses in one file.
data_import_providers = {
	"Customer": "erpnext.utilities.party_import_provider.PartyImportProvider",
	"Supplier": "erpnext.utilities.party_import_provider.PartyImportProvider",
}

# Expose method source code through the API discovery endpoints. Safe for open
# source apps and helps API clients understand what a method does.
expose_discovery_source = True

# Financial Report Template
# -------------------------
# Methods that "Custom API" rows of a Financial Report Template can call, as exact dotted paths.
# A method must also be whitelisted and permit GET. It runs as the user who runs the report,
# so it must check that user's permissions and must not change data.
# financial_report_template_methods = ["my_app.financial_reports.get_kpi_data"]
financial_report_template_methods = []
