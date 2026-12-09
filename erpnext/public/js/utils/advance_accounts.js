frappe.provide("erpnext.accounts");

// Advance account type -> the side it keeps, from `erpnext.ADVANCE_ACCOUNT_TYPES` on the server.
Object.defineProperty(erpnext.accounts, "ADVANCE_ACCOUNT_TYPES", {
	get: () => frappe.boot.advance_account_types || {},
});

erpnext.accounts.is_party_account_type = function (account_type) {
	return (
		["Receivable", "Payable"].includes(account_type) ||
		account_type in erpnext.accounts.ADVANCE_ACCOUNT_TYPES
	);
};

// Only customers and suppliers book advances in a separate account. With `keep_side`, any other
// party type gets its own side, as Employee advance accounts are Payable.
erpnext.accounts.get_advance_account_type = function (party_type, keep_side = false) {
	const side = frappe.boot.party_account_types?.[party_type];
	if (keep_side && !["Customer", "Supplier"].includes(party_type)) {
		return side;
	}
	return Object.keys(erpnext.accounts.ADVANCE_ACCOUNT_TYPES).find(
		(account_type) => erpnext.accounts.ADVANCE_ACCOUNT_TYPES[account_type] === side
	);
};
