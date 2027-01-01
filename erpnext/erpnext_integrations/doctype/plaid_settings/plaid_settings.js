// Copyright (c) 2018, Frappe Technologies Pvt. Ltd. and contributors
// For license information, please see license.txt

frappe.provide("erpnext.integrations");

frappe.ui.form.on("Plaid Settings", {
	enabled: function (frm) {
		frm.toggle_reqd("plaid_client_id", frm.doc.enabled);
		frm.toggle_reqd("plaid_secret", frm.doc.enabled);
		frm.toggle_reqd("plaid_env", frm.doc.enabled);
	},

	refresh: function (frm) {
		if (frm.doc.enabled) {
			frm.add_custom_button(__("Link a new bank account"), () => {
				new erpnext.integrations.plaidLink(frm);
			});

			frm.add_custom_button(
				__("Sync Now"),
				() => {
					frappe.call({
						method: "erpnext.erpnext_integrations.doctype.plaid_settings.plaid_settings.enqueue_synchronization",
						freeze: true,
						callback: () => {
							let bank_transaction_link = frappe.utils.get_form_link(
								"Bank Transaction",
								"",
								true,
								__("Bank Transaction")
							);

							frappe.msgprint({
								title: __("Sync Started"),
								message: __(
									"The sync has started in the background, please check the {0} list for new records.",
									[bank_transaction_link]
								),
								alert: 1,
							});
						},
					});
				},
				null,
				"primary"
			);
		}
	},
});

erpnext.integrations.plaidLink = class plaidLink {
	constructor(parent) {
		this.frm = parent;
		this.plaidUrl = "https://cdn.plaid.com/link/v2/stable/link-initialize.js";
		this.init_config();
	}

	async init_config() {
		this.product = ["transactions"];
		this.plaid_env = this.frm.doc.plaid_env;
		this.client_name = frappe.boot.sitename;
		this.token = await this.get_link_token();
		this.init_plaid();
	}

	async get_link_token() {
		const token = await this.frm.call("get_link_token").then((resp) => resp.message);
		if (!token) {
			frappe.throw(__("Cannot retrieve link token. Check Error Log for more information"));
		}
		return token;
	}

	init_plaid() {
		const me = this;
		me.loadScript(me.plaidUrl)
			.then(() => {
				me.onScriptLoaded(me);
			})
			.then(() => {
				if (me.linkHandler) {
					me.linkHandler.open();
				}
			})
			.catch((error) => {
				me.onScriptError(error);
			});
	}

	loadScript(src) {
		return new Promise(function (resolve, reject) {
			if (document.querySelector('script[src="' + src + '"]')) {
				resolve();
				return;
			}
			const el = document.createElement("script");
			el.type = "text/javascript";
			el.async = true;
			el.src = src;
			el.addEventListener("load", resolve);
			el.addEventListener("error", reject);
			el.addEventListener("abort", reject);
			document.head.appendChild(el);
		});
	}

	onScriptLoaded(me) {
		me.linkHandler = Plaid.create({
			// eslint-disable-line no-undef
			clientName: me.client_name,
			product: me.product,
			env: me.plaid_env,
			token: me.token,
			onSuccess: (token, response) => me.plaid_success(token, response),
		});
	}

	onScriptError(error) {
		frappe.msgprint(
			__(
				"There was an issue connecting to Plaid's authentication server. Check browser console for more information"
			)
		);
		console.log(error);
	}

	async plaid_success(token, response) {
		const method = "erpnext.erpnext_integrations.doctype.plaid_settings.plaid_settings";
		const data = await frappe.xcall(`${method}.get_plaid_accounts_to_link`, { response });
		const bank = frappe.utils.escape_html(response.institution.name);

		const dialog = new frappe.ui.Dialog({
			title: __("Link Accounts of {0}", [bank]),
			size: "large",
			fields: [
				{
					fieldtype: "HTML",
					fieldname: "help",
					options: this.get_link_help(bank, data.is_linked),
				},
				{
					fieldtype: "Table",
					fieldname: "accounts",
					label: __("Accounts"),
					cannot_add_rows: true,
					cannot_delete_rows: true,
					in_place_edit: true,
					data: data.accounts.map((account) => ({
						id: account.id,
						account: account.mask ? `${account.name} ••••${account.mask}` : account.name,
						company: account.company,
						bank_account: account.bank_account,
					})),
					fields: [
						{ fieldtype: "Data", fieldname: "id", hidden: 1 },
						{
							fieldtype: "Data",
							fieldname: "account",
							label: __("Account"),
							read_only: 1,
							in_list_view: 1,
							columns: 3,
						},
						{
							fieldtype: "Link",
							fieldname: "company",
							options: "Company",
							label: __("Company"),
							in_list_view: 1,
							columns: 3,
						},
						{
							fieldtype: "Link",
							fieldname: "bank_account",
							options: "Bank Account",
							label: __("Existing Bank Account"),
							in_list_view: 1,
							columns: 4,
							get_query: () => ({ filters: { is_company_account: 1, disabled: 0 } }),
						},
					],
				},
			],
			primary_action_label: __("Link Accounts"),
			primary_action: ({ accounts }) => {
				this.confirm_replace(data, accounts, () => {
					frappe
						.xcall(`${method}.link_bank_accounts`, { token, response, accounts }, "POST", {
							freeze: true,
						})
						.then(() => {
							dialog.hide();
							frappe.show_alert({ message: __("Bank accounts linked"), indicator: "green" });
						});
				});
			},
		});
		dialog.show();
	}

	get_link_help(bank, is_linked) {
		let help = __(
			"Select a Company for each account, or an existing Bank Account to link it to. A new Bank Account is created only when no existing Bank Account is selected."
		);
		if (is_linked) {
			help +=
				"<br><br>" + __("{0} is already linked. Linking it again replaces its connection.", [bank]);
		}
		return `<p class="text-muted">${help}</p>`;
	}

	confirm_replace(data, accounts, link) {
		const selected = accounts.map((row) => row.bank_account);
		const disconnected = data.linked_bank_accounts.filter((name) => !selected.includes(name));
		if (!data.is_linked || !disconnected.length) {
			link();
			return;
		}

		const names = disconnected.map((name) => `<li>${frappe.utils.escape_html(name)}</li>`).join("");
		frappe.confirm(
			__(
				"These Bank Accounts are not selected and will stop syncing after the connection is replaced:"
			) +
				`<ul>${names}</ul>` +
				__("Do you want to continue?"),
			link
		);
	}
};
