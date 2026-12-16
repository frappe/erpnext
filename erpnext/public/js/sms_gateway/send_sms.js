// Send SMS on every form and list. Raven is not installed on this site, so the button is added through
// the "form-refresh" event Frappe triggers for every form (a "*" doctype_js is not supported).
(function () {
	let allowed = null;
	const check = () =>
		allowed !== null
			? Promise.resolve(allowed)
			: frappe.call("erpnext.sms_gateway.api.can_send").then((r) => (allowed = !!r.message));

	function recipient_dialog(opts) {
		// opts: {doctype, name, names (list send), title}
		let attachment = null;
		const d = new frappe.ui.Dialog({
			title: __("Send SMS"),
			fields: [
				{ fieldtype: "HTML", fieldname: "parties" },
				{ fieldname: "different", fieldtype: "Check", label: __("Add a different number") },
				{ fieldname: "extra_number", fieldtype: "Data", label: __("Phone number"),
					hidden: 1 },
				{ fieldtype: "Section Break" },
				{ fieldname: "template", fieldtype: "Link", options: "SMS Template", label: __("Template"),
					get_query: () => ({ filters: { status: "Approved" } }) },
				{ fieldname: "text", fieldtype: "Small Text", label: __("Message") },
				{ fieldname: "link", fieldtype: "Select", label: __("Link"),
					options: [
						{ label: __("None"), value: "none" },
						{ label: __("{0} link", [__(opts.doctype)]), value: "document" },
						{ label: __("Reply link"), value: "reply" },
					], default: "document" },
				{ fieldname: "attach_btn", fieldtype: "Button", label: __("Attach") },
				{ fieldname: "attached", fieldtype: "HTML" },
			],
			primary_action_label: __("Send"),
			primary_action(values) {
				const chosen = [];
				if (values.different) {
					if (!values.extra_number) return frappe.msgprint(__("Enter the number to send to."));
					chosen.push({ number: values.extra_number });
				} else {
					d.$wrapper.find(".sms-party:checked").each(function () {
						const $c = $(this);
						chosen.push({ doctype: $c.data("dt"), name: String($c.data("name")), number: $c.data("number") || "" });
					});
				}
				if (!chosen.length && !opts.names) return frappe.msgprint(__("Choose a recipient."));
				const args = opts.names
					? { doctype: opts.doctype, names: JSON.stringify(opts.names), text: values.text || "",
						template: values.template, link: values.link, attachment }
					: { doctype: opts.doctype, name: opts.name, recipients: JSON.stringify(chosen),
						text: values.text || "", template: values.template, link: values.link, attachment };
				frappe.call({
					method: opts.names ? "erpnext.sms_gateway.api.send_list" : "erpnext.sms_gateway.api.send",
					args, freeze: true,
					callback(r) {
						d.hide();
						frappe.show_alert({ message: __("{0} SMS queued", [(r.message.messages || []).length]), indicator: "green" });
					},
				});
			},
		});
		d.fields_dict.attach_btn.input && $(d.fields_dict.attach_btn.input).on("click", () => {
			new frappe.ui.FileUploader({
				doctype: opts.doctype, docname: opts.name, as_dataurl: false, make_attachments_public: true,
				restrictions: {},
				on_success(file) {
					attachment = file.file_url;
					d.fields_dict.attached.$wrapper.html(
						`<p class="text-muted small">${__("Attached")}: ${frappe.utils.escape_html(file.file_name || file.file_url)}</p>`);
				},
			});
		});
		// one recipient at a time (radio buttons); the number is shown, not editable
		let party_rows = [];
		const toggle_different = () => {
			const on = !!d.get_value("different");
			d.set_df_property("extra_number", "hidden", on ? 0 : 1);
			if (on) {
				d.fields_dict.parties.$wrapper.empty(); // remove the default numbers completely
				d.$wrapper.find(".sms-party").remove();
				d.fields_dict.extra_number.$input && d.fields_dict.extra_number.$input.focus();
			} else {
				d.set_value("extra_number", "");
				draw(party_rows);
			}
		};
		const draw = (rows) => {
			party_rows = rows;
			if (d.get_value("different")) return;
			const html = rows.map((p, i) => `<div class="mb-1">
				<label><input type="radio" name="sms-party" class="sms-party" data-dt="${frappe.utils.escape_html(p.doctype)}"
				data-name="${frappe.utils.escape_html(p.name)}" data-number="${frappe.utils.escape_html(p.number || "")}"
				${i === 0 ? "checked" : ""}> ${__(p.doctype)}: ${frappe.utils.escape_html(p.name)}
				<span class="text-muted">${frappe.utils.escape_html(p.number || __("No mobile number"))}</span></label></div>`).join("");
			d.fields_dict.parties.$wrapper.html(html || `<p class="text-muted">${__("No parties on this document.")}</p>`);
		};
		if (opts.names) {
			d.fields_dict.parties.$wrapper.html(`<p>${__("{0} documents selected", [opts.names.length])}</p>`);
			d.set_df_property("different", "hidden", 1);
		} else {
			frappe.call("erpnext.sms_gateway.api.get_parties", { doctype: opts.doctype, name: opts.name })
				.then((r) => draw(r.message || []));
			frappe.call("erpnext.sms_gateway.api.get_link_refs", { doctype: opts.doctype, name: opts.name }).then((r) => {
				const options = [{ label: __("None"), value: "none" }]
					.concat((r.message || []).map((x) => ({ label: __("{0} link", [__(x.doctype)]),
						value: x.doctype === opts.doctype ? "document" : `doc:${x.doctype}::${x.name}` })))
					.concat([{ label: __("Reply link"), value: "reply" }]);
				d.set_df_property("link", "options", options);
				d.set_value("link", "document");
			});
		}
		d.show();
		d.$wrapper.on("change", "[data-fieldname='different']", toggle_different);
	}

	function add_button(frm) {
		if (!frm || !frm.doc || frm.is_new() || !frm.doc.name || !frm.page) return;
		frm.remove_custom_button(__("Send SMS"));
		frm.add_custom_button(__("Send SMS"), () =>
			recipient_dialog({ doctype: frm.doctype, name: frm.doc.name })
		);
	}

	// Frappe clears the button bar at the end of refresh_header() and reuses one form object for many
	// documents, so the button is added again after every header refresh, for every doctype and docstatus
	// (draft, submitted, cancelled). The first form of a page load does not know yet whether the user may
	// send, so the "form-refresh" event finishes the job once the answer arrives.
	const fp = frappe.ui.form.Form && frappe.ui.form.Form.prototype;
	if (fp && !fp.__sms_patched) {
		fp.__sms_patched = true;
		const orig_header = fp.refresh_header;
		fp.refresh_header = function () {
			const r = orig_header.apply(this, arguments);
			if (allowed === true) add_button(this);
			return r;
		};
	}
	$(document).on("form-refresh", function (e, frm) {
		if (!frm || !frm.doc) return;
		const name = frm.doc.name;
		check().then((ok) => {
			if (ok && frm.doc && frm.doc.name === name && !(frm.custom_buttons || {})[__("Send SMS")]) {
				add_button(frm);
			}
		});
	});

	// every list gets a "Send SMS" action
	const proto = frappe.views.ListView && frappe.views.ListView.prototype;
	if (proto && !proto.__sms_patched) {
		proto.__sms_patched = true;
		const orig = proto.get_actions_menu_items;
		proto.get_actions_menu_items = function () {
			const items = orig.call(this);
			const lv = this;
			items.push({
				label: __("Send SMS"),
				standard: true,
				action: () => check().then((ok) => {
					if (!ok) return frappe.msgprint(__("You may not send SMS."));
					recipient_dialog({ doctype: lv.doctype, names: lv.get_checked_items(true) });
				}),
			});
			return items;
		};
	}
})();
