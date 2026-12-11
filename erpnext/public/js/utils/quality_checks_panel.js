frappe.provide("erpnext.utils");

const QUALITY_DOCUMENT_ABBREVIATIONS = {
	"Purchase Receipt": "PR",
	"Purchase Invoice": "PI",
	"Subcontracting Receipt": "SCR",
	"Goods Inward Note": "GIN",
	"Delivery Note": "DN",
	"Sales Invoice": "SI",
};

erpnext.utils.render_quality_checks = function (frm) {
	const wrapper = frm.fields_dict.quality_checks_html?.$wrapper;
	if (!wrapper) return;

	frappe.call({
		method: "erpnext.stock.services.quality_item_panel.get_quality_checks",
		args: { doctype: frm.doc.doctype, name: frm.doc.name },
		callback: (r) => {
			if (r.message) render_quality_checks(frm, wrapper, r.message);
		},
	});
};

function render_quality_checks(frm, wrapper, checks) {
	wrapper.html(`
		${trigger_table(checks.triggers)}
		${periodic_table(checks)}
	`);

	wrapper.find(".btn-new-quality-trigger").on("click", () => new_quality_record("Quality Trigger", frm));
	wrapper
		.find(".btn-new-periodic-check")
		.on("click", () => new_quality_record("Periodic Quality Check", frm));
}

function trigger_table(triggers) {
	const rows = (triggers || []).map(
		(row) => `
			<tr>
				<td>${frappe.utils.get_form_link("Quality Trigger", row.name, true)}</td>
				<td>${escape(row.source)}</td>
				<td>${event_summary(row.events)}</td>
				<td>${escape(row.template_label)}</td>
				<td>${indicator(row.enabled)}</td>
			</tr>`
	);
	if (!rows.length) {
		rows.push(
			`<tr><td colspan="5" class="text-muted">${escape(
				__("No quality trigger reaches this item.")
			)}</td></tr>`
		);
	}

	return `
		<div class="quality-checks">
			<div class="flex justify-between align-center">
				<h6 class="text-muted uppercase">${escape(__("Quality Triggers"))}</h6>
				<button class="btn btn-xs btn-default btn-new-quality-trigger">
					${escape(__("New Quality Trigger"))}
				</button>
			</div>
			<table class="table table-bordered table-condensed">
				<thead>
					<tr>
						<th>${escape(__("Trigger"))}</th>
						<th>${escape(__("From"))}</th>
						<th>${escape(__("Inspect On"))}</th>
						<th>${escape(__("Template"))}</th>
						<th>${escape(__("State"))}</th>
					</tr>
				</thead>
				<tbody>${rows.join("")}</tbody>
			</table>
			<p class="text-muted small">
				${escape(__("Most specific first. The first trigger that matches a movement decides it."))}
			</p>
		</div>`;
}

function periodic_table(checks) {
	const is_batch_item = checks.is_batch_item === false || checks.is_batch_item === 0;
	const rows = is_batch_item
		? []
		: (checks.periodic_checks || []).map(
				(row) => `
			<tr>
				<td>${frappe.utils.get_form_link("Periodic Quality Check", row.name, true)}</td>
				<td>${escape(row.source)}</td>
				<td>${escape(__("{0} days", [row.retest_interval_days]))}</td>
				<td>${escape(row.template_label)}</td>
				<td>${periodic_state(row)}</td>
			</tr>`
		  );
	if (is_batch_item) {
		rows.push(
			`<tr><td colspan="5" class="text-muted">${escape(
				__("Periodic checks need a batch item.")
			)}</td></tr>`
		);
	} else if (!rows.length) {
		rows.push(
			`<tr><td colspan="5" class="text-muted">${escape(
				__("No periodic check reaches this item.")
			)}</td></tr>`
		);
	}

	return `
		<div class="quality-checks">
			<div class="flex justify-between align-center">
				<h6 class="text-muted uppercase">${escape(__("Periodic Quality Checks"))}</h6>
				${
					is_batch_item
						? ""
						: `<button class="btn btn-xs btn-default btn-new-periodic-check">
							${escape(__("New Periodic Check"))}
						</button>`
				}
			</div>
			<table class="table table-bordered table-condensed">
				<thead>
					<tr>
						<th>${escape(__("Check"))}</th>
						<th>${escape(__("From"))}</th>
						<th>${escape(__("Every"))}</th>
						<th>${escape(__("Template"))}</th>
						<th>${escape(__("State"))}</th>
					</tr>
				</thead>
				<tbody>${rows.join("")}</tbody>
			</table>
		</div>`;
}

function periodic_state(row) {
	if (!row.enabled) return indicator(false);
	return `${indicator(true)} · ${escape(row.applies ? __("applies") : __("hidden"))}`;
}

function indicator(enabled) {
	return enabled
		? `<span class="indicator-pill green">${escape(__("On"))}</span>`
		: `<span class="indicator-pill grey">${escape(__("Off"))}</span>`;
}

function event_summary(events) {
	const parts = (events || []).map((event) => {
		const document = event_summary_document(event);
		const direction = event.direction === "Inbound" ? "⇣" : event.direction === "Outbound" ? "⇡" : "";
		const action = event.action ? escape(__(event.action)) : "";
		return `${document} ${direction} ${action}`.trim();
	});

	const shown = parts.slice(0, 2);
	if (parts.length > 2) shown.push(escape(__("+{0}", [parts.length - 2])));
	return shown.join(", ");
}

function event_summary_document(event) {
	if (event.document_type === "Stock Entry") {
		const stock_entry_type = event.stock_entry_type ? __(event.stock_entry_type) : __("Any");
		return `SE ${escape(stock_entry_type)}`;
	}

	const label = QUALITY_DOCUMENT_ABBREVIATIONS[event.document_type] || event.document_type;
	return escape(__(label));
}

function new_quality_record(doctype, frm) {
	const apply_on = frm.doc.doctype;
	frappe.route_options = {
		apply_on: apply_on,
		[apply_on === "Item" ? "item_code" : "item_group"]: frm.doc.name,
	};
	frappe.new_doc(doctype);
}

function escape(value) {
	return frappe.utils.escape_html(value ?? "");
}
