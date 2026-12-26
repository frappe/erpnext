// Copyright (c) 2015, Frappe Technologies Pvt. Ltd. and Contributors
// License: GNU General Public License v3. See license.txt

frappe.provide("erpnext.utils");

const SALES_DOCTYPES = ["Quotation", "Sales Order", "Delivery Note", "Sales Invoice"];
const PURCHASE_DOCTYPES = ["Supplier Quotation", "Purchase Order", "Purchase Receipt", "Purchase Invoice"];

erpnext.utils.get_party_account_currency = function (party, company) {
	// the server allows only accounts in the billing currency, or in the company currency without one
	return party.default_currency || erpnext.get_currency(company);
};

erpnext.utils.get_party_details = function (frm, method, args, callback) {
	if (!method) {
		method = "erpnext.accounts.party.get_party_details";
	}

	if (!args) {
		if (has_customer_party(frm)) {
			let party_type = "Customer";
			if (frm.doc.quotation_to && ["Lead", "Prospect", "CRM Deal"].includes(frm.doc.quotation_to)) {
				party_type = frm.doc.quotation_to;
			}

			args = {
				party: frm.doc.customer || frm.doc.party_name,
				party_type: party_type,
				price_list: frappe.defaults.get_default("selling_price_list"),
			};
		} else if (frm.doc.supplier) {
			args = {
				party: frm.doc.supplier,
				party_type: "Supplier",
				bill_date: frm.doc.bill_date,
				price_list: frappe.defaults.get_default("buying_price_list"),
			};
		}

		if (!args) {
			if (SALES_DOCTYPES.includes(frm.doc.doctype)) {
				args = {
					party: frm.doc.customer || frm.doc.party_name,
					party_type: "Customer",
				};
			}

			if (PURCHASE_DOCTYPES.includes(frm.doc.doctype)) {
				args = {
					party: frm.doc.supplier,
					party_type: "Supplier",
				};
			}
		}

		if (!args || !args.party) return;

		args.posting_date = frm.doc.posting_date || frm.doc.transaction_date;
		args.fetch_payment_terms_template = cint(!frm.doc.ignore_default_payment_terms_template);
	}

	if (SALES_DOCTYPES.includes(frm.doc.doctype)) {
		if (!args.company_address && frm.doc.company_address) {
			args.company_address = frm.doc.company_address;
		}
	}

	if (PURCHASE_DOCTYPES.includes(frm.doc.doctype)) {
		if (!args.company_address && frm.doc.billing_address) {
			args.company_address = frm.doc.billing_address;
		}

		if (!args.shipping_address && frm.doc.shipping_address) {
			args.shipping_address = frm.doc.shipping_address;
		}

		if (!args.dispatch_address && frm.doc.dispatch_address) {
			args.dispatch_address = frm.doc.dispatch_address;
		}
	}

	const field = party_field(frm, args.party_type);
	const label = party_label(frm, args.party_type);

	if (frappe.meta.get_docfield(frm.doc.doctype, "taxes") && !args.posting_date) {
		undo_and_throw(
			frm,
			field,
			__("Cannot load {0} details", [label]),
			__("{0} is required to apply taxes. Set {0}, then select {1} again.", [date_label(frm), label])
		);
	}

	if (!frm.doc.company) {
		undo_and_throw(
			frm,
			field,
			__("Cannot load {0} details", [label]),
			__(
				"Company is required to load address, taxes, and payment terms. Set Company, then select {0} again.",
				[label]
			)
		);
	}

	// a reload of the same party (amend, mapping) keeps the doc's own template
	args.fallback_tax_template = cint(frm.doc.__taxes_party != args.party);
	// a new party starts from its own defaults, not the previous party's currency and price list
	if (frm.doc.__details_party == args.party) {
		args.currency = frm.doc.currency;
	} else {
		args.price_list = frappe.defaults.get_default(
			args.party_type == "Supplier" ? "buying_price_list" : "selling_price_list"
		);
	}
	args.company = frm.doc.company;
	args.doctype = frm.doc.doctype;
	frappe.call({
		method: method,
		type: "QUERY",
		args: args,
		callback: function (r) {
			if (r.message) {
				frm.tax_withholding_category = r.message.tax_withholding_category;
				frm.tax_withholding_group = r.message.tax_withholding_group;
				const tax_category = frm.doc.tax_category;
				const taxes_and_charges = frm.doc.taxes_and_charges;
				frm.doc.__taxes_party = args.party;
				frm.doc.__details_party = args.party;
				frm.updating_party_details = true;
				frappe.run_serially([
					() => frm.set_value(r.message),
					() => {
						frm.updating_party_details = false;
						// the tax_category trigger skips while party details are set
						if (
							cstr(frm.doc.tax_category) != cstr(tax_category) &&
							frm.cscript.update_item_tax_map
						) {
							frappe.run_serially([
								() => frm.cscript.update_item_tax_map(),
								() => frm.cscript.calculate_taxes_and_totals(),
							]);
						}
						// no template for the new party, so the previous one's rows go too
						if (
							taxes_and_charges &&
							!frm.doc.taxes_and_charges &&
							frm.cscript.calculate_taxes_and_totals
						) {
							// the shipping rule's row is not from the template
							frm.set_value(
								"taxes",
								(frm.doc.taxes || []).filter((tax) => tax.set_by_shipping_rule)
							);
							frm.cscript.calculate_taxes_and_totals();
						}
						if (callback) callback();
						frm.refresh();
						erpnext.utils.add_item(frm);
					},
				]);
			}
		},
	});
};

// the party the doc's taxes were set for
erpnext.utils.set_taxes_party = function (frm) {
	frm.doc.__taxes_party =
		frm.doc.doctype == "Purchase Order"
			? frm.doc.supplier
			: frm.doc.customer || frm.doc.party_name || frm.doc.supplier;
};

// the party whose currency and price list the doc carries
erpnext.utils.set_details_party = function (frm) {
	frm.doc.__details_party = has_customer_party(frm)
		? frm.doc.customer || frm.doc.party_name
		: frm.doc.supplier;
};

erpnext.utils.add_item = function (frm) {
	if (frm.is_new()) {
		var prev_route = frappe.get_prev_route();
		if (prev_route[1] === "Item" && !(frm.doc.items && frm.doc.items.length)) {
			// add row
			var item = frm.add_child("items");
			frm.refresh_field("items");

			// set item
			frappe.model.set_value(item.doctype, item.name, "item_code", prev_route[2]);
		}
	}
};

erpnext.utils.get_address_display = function (frm, address_field, display_field, is_your_company_address) {
	if (frm.updating_party_details) return;

	if (!address_field) {
		if (frm.doctype != "Purchase Order" && frm.doc.customer) {
			address_field = "customer_address";
		} else if (frm.doc.supplier) {
			address_field = "supplier_address";
		} else return;
	}

	if (!display_field) display_field = "address_display";
	if (frm.doc[address_field]) {
		frappe.call({
			method: "frappe.contacts.doctype.address.address.get_address_display",
			type: "GET",
			args: { address_dict: frm.doc[address_field] },
			callback: function (r) {
				if (r.message) {
					frm.set_value(display_field, r.message);
				}
			},
		});
	} else {
		frm.set_value(display_field, "");
	}
};

erpnext.utils.set_taxes_from_address = function (
	frm,
	triggered_from_field,
	billing_address_field,
	shipping_address_field
) {
	if (frm.updating_party_details) return;

	if (!frappe.meta.get_docfield(frm.doc.doctype, "taxes")) {
		return;
	}

	const trigger_label = frappe.meta.get_translated_label(frm.doc.doctype, triggered_from_field);

	if (!(frm.doc.customer || frm.doc.supplier || frm.doc.lead || frm.doc.party_name)) {
		undo_and_throw(
			frm,
			triggered_from_field,
			__("Cannot apply taxes from this address"),
			__("{0} is required to apply taxes. Set {0}, then select {1} again.", [
				party_label(frm),
				trigger_label,
			])
		);
	}

	if (!(frm.doc.posting_date || frm.doc.transaction_date)) {
		undo_and_throw(
			frm,
			triggered_from_field,
			__("Cannot apply taxes from this address"),
			__("{0} is required to apply taxes. Set {0}, then select {1} again.", [
				date_label(frm),
				trigger_label,
			])
		);
	}

	const [party_type, party] = address_party(frm, billing_address_field);

	frappe.call({
		method: "erpnext.accounts.party.get_address_tax_category",
		type: "GET",
		args: {
			billing_address: frm.doc[billing_address_field],
			shipping_address: frm.doc[shipping_address_field],
			party_type,
			party,
			pos_profile: frm.doc.is_pos ? frm.doc.pos_profile : "",
		},
		callback: function (r) {
			if (!r.exc) {
				if (frm.doc.tax_category != r.message) {
					frm.set_value("tax_category", r.message);
				} else {
					erpnext.utils.set_taxes(frm, triggered_from_field);
				}
			}
		},
	});
};

erpnext.utils.set_taxes = function (frm, triggered_from_field) {
	if (!frappe.meta.get_docfield(frm.doc.doctype, "taxes")) {
		return;
	}

	const trigger_label = frappe.meta.get_translated_label(frm.doc.doctype, triggered_from_field);

	if (!frm.doc.company) {
		undo_and_throw(
			frm,
			triggered_from_field,
			__("Cannot apply taxes"),
			__("Company is required to apply taxes. Set Company, then select {0} again.", [trigger_label])
		);
	}

	if (!(frm.doc.customer || frm.doc.supplier || frm.doc.lead || frm.doc.party_name)) {
		undo_and_throw(
			frm,
			triggered_from_field,
			__("Cannot apply taxes"),
			__("{0} is required to apply taxes. Set {0}, then select {1} again.", [
				party_label(frm),
				trigger_label,
			])
		);
	}

	if (!(frm.doc.posting_date || frm.doc.transaction_date)) {
		undo_and_throw(
			frm,
			triggered_from_field,
			__("Cannot apply taxes"),
			__("{0} is required to apply taxes. Set {0}, then select {1} again.", [
				date_label(frm),
				trigger_label,
			])
		);
	}

	var party_type, party;
	if (frm.doc.lead) {
		party_type = "Lead";
		party = frm.doc.lead;
	} else if (frm.doctype != "Purchase Order" && frm.doc.customer) {
		party_type = "Customer";
		party = frm.doc.customer;
	} else if (frm.doc.supplier) {
		party_type = "Supplier";
		party = frm.doc.supplier;
	} else if (frm.doc.quotation_to) {
		party_type = frm.doc.quotation_to;
		party = frm.doc.party_name;
	}

	frappe.call({
		method: "erpnext.accounts.party.set_taxes",
		type: "QUERY",
		args: {
			party: party,
			party_type: party_type,
			posting_date: frm.doc.posting_date || frm.doc.transaction_date,
			company: frm.doc.company,
			customer_group: frm.doc.customer_group,
			supplier_group: frm.doc.supplier_group,
			tax_category: frm.doc.tax_category,
			billing_address: party_type === "Supplier" ? frm.doc.supplier_address : frm.doc.customer_address,
			shipping_address:
				party_type === "Supplier" ? frm.doc.dispatch_address : frm.doc.shipping_address_name,
		},
		callback: function (r) {
			if (r.message) {
				frm.set_value("taxes_and_charges", r.message);
			}
		},
	});
};

erpnext.utils.get_contact_details = function (frm) {
	if (frm.updating_party_details) return;

	if (!frm.doc.contact_person) {
		reset_contact_fields(frm);
		return;
	}

	frappe.call({
		method: "frappe.contacts.doctype.contact.contact.get_contact_details",
		type: "GET",
		args: { contact: frm.doc.contact_person },
		callback: function (r) {
			if (r.message) frm.set_value(r.message);
		},
	});
};

erpnext.utils.get_employee_contact_details = function (frm) {
	if (frm.updating_party_details || frm.doc.party_type !== "Employee") return;

	if (!frm.doc.party) {
		reset_contact_fields(frm);
		return;
	}

	frappe.call({
		method: "erpnext.setup.doctype.employee.employee.get_contact_details",
		type: "GET",
		args: { employee: frm.doc.party },
		callback: function (r) {
			if (r.message) frm.set_value(r.message);
		},
	});
};

function reset_contact_fields(frm) {
	frm.set_value({
		contact_person: "",
		contact_display: "",
		contact_email: "",
		contact_mobile: "",
		contact_phone: "",
		contact_designation: "",
		contact_department: "",
	});
}

erpnext.utils.get_shipping_address = function (frm, callback) {
	if (frm.doc.company) {
		if (
			frm.doc.inter_company_order_reference ||
			frm.doc.internal_invoice_reference ||
			frm.doc.internal_order_reference
		) {
			if (callback) {
				return callback();
			}
		}
		frappe.call({
			method: "erpnext.accounts.custom.address.get_shipping_address",
			type: "GET",
			args: {
				company: frm.doc.company,
				address: frm.doc.shipping_address,
			},
			callback: function (r) {
				if (r.message) {
					frm.set_value("shipping_address", r.message[0]); //Address title or name
					frm.set_value("shipping_address_display", r.message[1]); //Address to be displayed on the page
				}

				if (callback) {
					return callback();
				}
			},
		});
	} else {
		frappe.msgprint(__("Select company first"));
	}
};

function has_customer_party(frm) {
	return (
		(frm.doctype != "Purchase Order" && frm.doc.customer) ||
		(frm.doc.party_name && ["Quotation", "Opportunity"].includes(frm.doc.doctype))
	);
}

function party_field(frm, party_type) {
	if (frappe.meta.get_docfield(frm.doc.doctype, "party_name")) {
		return "party_name";
	}
	if (party_type === "Customer") {
		return "customer";
	}
	if (party_type === "Supplier") {
		return "supplier";
	}
	if (party_type === "Lead") {
		return "lead";
	}
	return ["customer", "supplier", "lead"].find((field) => frappe.meta.get_docfield(frm.doc.doctype, field));
}

function address_party(frm, billing_address_field) {
	if (billing_address_field === "supplier_address") {
		return ["Supplier", frm.doc.supplier];
	}
	if (frm.doc.quotation_to) {
		return [frm.doc.quotation_to, frm.doc.party_name];
	}
	return ["Customer", frm.doc.customer];
}

function party_label(frm, party_type) {
	if (frm.doc.quotation_to) {
		return __(frm.doc.quotation_to);
	}
	return frappe.meta.get_translated_label(frm.doc.doctype, party_field(frm, party_type));
}

function date_label(frm) {
	const field = frappe.meta.get_docfield(frm.doc.doctype, "posting_date")
		? "posting_date"
		: "transaction_date";
	return frappe.meta.get_translated_label(frm.doc.doctype, field);
}

function undo_and_throw(frm, field, title, message) {
	frm.doc[field] = "";
	refresh_field(field);
	frappe.throw({ title, message });
}

// Kept for custom client scripts that call this public helper.
erpnext.utils.validate_mandatory = function (frm, label, value, trigger_on) {
	if (value) {
		return true;
	}
	undo_and_throw(frm, trigger_on, __("Mandatory"), __("Please enter {0} first", [label]));
	return false;
};
