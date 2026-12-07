app_name = "worksight_hrms"
app_title = "WorkSight HRMS"
app_publisher = "Hasnet"
app_description = "WorkSight API 1.0.0 and webhook integration for ERPNext HRMS attendance, timesheets, late/overtime, and payroll"
app_email = "afhamsathath2002@gmail.com"
app_license = "MIT"

required_apps = ["erpnext"]

add_to_apps_screen = [
	{
		"name": app_name,
		"logo": "/assets/worksight_hrms/images/worksight-logo.svg",
		"title": app_title,
		"route": "/desk/worksight-hrms",
	}
]

after_install = "worksight_hrms.worksight_hrms.install.after_install"
after_migrate = "worksight_hrms.worksight_hrms.install.after_migrate"

app_include_css = "/assets/worksight_hrms/css/worksight_desk.css"
app_include_js = "/assets/worksight_hrms/js/worksight_desk.js"

doctype_js = {
	"Employee": "public/js/employee_worksight.js",
}

doc_events = {
	"Company": {
		"after_insert": "worksight_hrms.worksight_hrms.install.on_company_insert",
	},
	"Attendance": {
		"before_submit": "worksight_hrms.worksight_hrms.services.attendance_processor.before_attendance_submit",
		"on_submit": "worksight_hrms.worksight_hrms.services.attendance_processor.on_attendance_submit",
		"on_cancel": "worksight_hrms.worksight_hrms.services.attendance_processor.on_attendance_cancel",
	},
	"WorkSight Late Record": {
		"on_submit": "worksight_hrms.worksight_hrms.services.payroll_sync.on_late_record_submit",
		"on_cancel": "worksight_hrms.worksight_hrms.services.payroll_sync.on_late_record_cancel",
	},
	"WorkSight Overtime Record": {
		"on_submit": "worksight_hrms.worksight_hrms.services.payroll_sync.on_overtime_record_submit",
		"on_cancel": "worksight_hrms.worksight_hrms.services.payroll_sync.on_overtime_record_cancel",
	},
}

scheduler_events = {
	"hourly": [
		"worksight_hrms.worksight_hrms.services.worksight_client.scheduled_sync_from_worksight",
	],
	"daily": [
		"worksight_hrms.worksight_hrms.services.payroll_sync.scheduled_sync_pending_records",
	],
}
