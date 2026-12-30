frappe.ui.form.on("Payment Request", {
	setup: function (frm) {
		frm.set_query("party_type", function () {
			return {
				query: "erpnext.setup.doctype.party_type.party_type.get_party_type",
			};
		});

		if (frm.fields_dict.payment_account) {
			frm.set_query("payment_account", function () {
				return {
					query: "erpnext.accounts.doctype.payment_request.payment_request.get_payment_account",
					filters: {
						payment_gateway: frm.doc.payment_gateway,
						company: frm.doc.company,
					},
				};
			});
		}

		frm.set_query("print_format", function () {
			return { filters: { doc_type: frm.doc.reference_doctype, disabled: 0 } };
		});

		frm.set_query("bank_account", function () {
			return {
				query: "erpnext.accounts.doctype.payment_request.payment_request.get_bank_account_query",
				// inward is paid into a company account, outward into the party's account
				filters:
					frm.doc.payment_request_type == "Outward"
						? { party_type: frm.doc.party_type, party: frm.doc.party }
						: { company: frm.doc.company },
			};
		});
	},

	refresh(frm) {
		frm.set_df_property(
			"bank_account",
			"label",
			frm.doc.payment_request_type == "Outward" ? __("Party Bank Account") : __("Company Bank Account")
		);
		// the payment terms are shown as part of Transaction Details
		frm.fields_dict.transaction_details.wrapper.toggleClass(
			"hide-border",
			!!frm.doc.payment_reference?.length
		);
		if (frm.doc.status == "Failed") {
			frm.set_intro(__("Failure: {0}", [frm.doc.failed_reason]), "red");
		}
		add_payment_email_button(frm);
		add_payment_prompt_button(frm);
		add_payment_entry_button(frm);
	},

	async bank_account(frm) {
		// an inward request is paid either into a bank account or through a gateway
		if (frm.doc.payment_request_type == "Inward" && frm.doc.bank_account && frm.doc.payment_gateway) {
			await frm.set_value("payment_gateway", null);
			frappe.show_alert(__("Gateway details cleared, as a bank account is selected"));
		}
		collapse_unused_route(frm);
	},

	async payment_gateway(frm) {
		set_payment_account(frm);
		set_subscription(frm);
		if (frm.doc.payment_gateway && frm.doc.bank_account) {
			await frm.set_value("bank_account", null);
			frappe.show_alert(__("Bank details cleared, as a payment gateway is selected"));
		}
		collapse_unused_route(frm);
	},

	payment_account: function (frm) {
		if (!frm.doc.payment_account) {
			frm.set_value("payment_channel", null);
			return;
		}

		frappe.db.get_value(
			"Payment Gateway Account",
			{
				parent: frm.doc.payment_gateway,
				company: frm.doc.company,
				payment_account: frm.doc.payment_account,
			},
			["payment_channel", "message"],
			(r) => {
				frm.set_value("payment_channel", r?.payment_channel || null);
				if (r?.message) {
					frm.set_value("message", r.message);
				} else {
					set_default_message(frm);
				}
			},
			"Payment Gateway"
		);
	},

	is_a_subscription(frm) {
		if (frm.doc.is_a_subscription && frm.doc.reference_doctype && frm.doc.reference_name) {
			fetch_subscription_plans(frm, true).then((plans) => set_subscription_plans(frm, plans));
		}
	},
});

function collapse_unused_route(frm) {
	// a section the user opened stays open otherwise, even after they switch to the other route
	for (const fieldname of ["bank_account_details", "payment_details_section"]) {
		const section = frm.fields_dict[fieldname];
		if (section) section.expanded_by_user = false;
	}
	// a required field left empty keeps its section open, so first drop what the cleared gateway required
	frm.layout.refresh_dependency();
	frm.layout.refresh_section_collapse();
}

async function set_payment_account(frm) {
	const { payment_gateway, company } = frm.doc;
	frm.set_value("payment_account", null);

	let account;
	if (payment_gateway) {
		// the server picks in the same order when a gateway is named
		[account] = await frappe.db.get_list("Payment Gateway Account", {
			parent_doctype: "Payment Gateway",
			filters: { parenttype: "Payment Gateway", parent: payment_gateway, company },
			fields: ["payment_account"],
			order_by: "is_default desc, creation asc",
			limit: 1,
		});
		if (frm.doc.payment_gateway !== payment_gateway) return;
	}

	if (account) {
		// this also sets the channel and the message
		frm.set_value("payment_account", account.payment_account);
	} else {
		set_default_message(frm);
	}
}

function set_subscription(frm) {
	// only a gateway charges the plans
	if (!frm.doc.payment_gateway) {
		frm.set_value("is_a_subscription", 0);
		set_subscription_plans(frm, []);
		return;
	}

	// plans already in the table mean the user has made their choice, such as unticking the box
	if (frm.doc.subscription_plans?.length || !frm.doc.reference_doctype || !frm.doc.reference_name) return;

	fetch_subscription_plans(frm).then((plans) => {
		if (!plans.length || !frm.doc.payment_gateway) return;

		set_subscription_plans(frm, plans);
		// set directly, as ticking the box fetches the plans again
		frm.doc.is_a_subscription = 1;
		frm.refresh_field("is_a_subscription");
	});
}

function fetch_subscription_plans(frm, freeze = false) {
	return frappe
		.call({
			method: "erpnext.accounts.doctype.payment_request.payment_request.get_subscription_details",
			type: "GET",
			args: { reference_doctype: frm.doc.reference_doctype, reference_name: frm.doc.reference_name },
			freeze,
		})
		.then((r) => r.message || []);
}

function set_subscription_plans(frm, plans) {
	frm.clear_table("subscription_plans");
	plans.forEach(({ plan, qty }) => frm.add_child("subscription_plans", { plan, qty }));
	frm.refresh_field("subscription_plans");
}

function set_default_message(frm) {
	// the body shows the payment link or the bank details, so it follows the route
	const payment_gateway = frm.doc.payment_gateway;
	frappe.call({
		method: "erpnext.accounts.doctype.payment_request.payment_request.get_default_message",
		type: "GET",
		args: { payment_gateway },
		callback: (r) => {
			if (frm.doc.payment_gateway === payment_gateway) {
				frm.set_value("message", r.message);
			}
		},
	});
}

function add_payment_email_button(frm) {
	const can_email =
		frm.doc.docstatus == 1 &&
		frm.doc.payment_request_type == "Inward" &&
		frm.doc.payment_channel !== "Phone" &&
		(frm.doc.payment_gateway || frm.doc.account) &&
		!["Initiated", "Paid"].includes(frm.doc.status);
	if (!can_email) return;

	let sending_email = false;
	const label = frm.doc.__onload?.payment_email_sent
		? __("Resend Payment Email")
		: __("Send Payment Email");

	frm.add_custom_button(label, () => {
		if (sending_email || has_unsaved_changes(frm)) return;

		sending_email = true;
		frm.call("resend_payment_email")
			.then((r) => {
				if (!r.exc) {
					frappe.show_alert({ message: __("Email queued"), indicator: "green" });
					frm.reload_doc();
				}
			})
			.always(() => {
				sending_email = false;
			});
	});
}

function add_payment_prompt_button(frm) {
	if (frm.doc.docstatus != 1 || frm.doc.payment_channel !== "Phone" || frm.doc.status !== "Requested")
		return;

	frm.add_custom_button(__("Send Payment Prompt"), () => {
		if (has_unsaved_changes(frm)) return;

		frm.call({ method: "resend_payment_prompt", doc: frm.doc, freeze: true }).then((r) => {
			if (!r.exc) frm.reload_doc();
		});
	});
}

function has_unsaved_changes(frm) {
	// only the saved phone number or email address is used
	if (!frm.is_dirty()) return false;

	frappe.msgprint(__("Save your changes with Update first, then send."));
	return true;
}

function add_payment_entry_button(frm) {
	// a gateway records its own payment, the bank route is paid by hand or from a bank statement
	const pay_by_hand =
		frm.doc.payment_request_type == "Outward"
			? ["Initiated", "Partially Paid"].includes(frm.doc.status)
			: !frm.doc.payment_gateway && ["Requested", "Partially Paid"].includes(frm.doc.status);
	if (frm.doc.docstatus != 1 || !pay_by_hand) return;

	const create_payment_entry = () =>
		frappe.call({
			method: "erpnext.accounts.doctype.payment_request.payment_request.make_payment_entry",
			type: "GET",
			args: { docname: frm.doc.name },
			freeze: true,
			callback: (r) => {
				if (!r.exc) {
					frappe.model.sync(r.message);
					frappe.set_route("Form", r.message.doctype, r.message.name);
				}
			},
		});
	frm.add_custom_button(__("Create Payment Entry"), create_payment_entry, null, "primary");
}
