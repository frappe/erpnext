# Return Request (Return Form) – User Guide

A Frappe/ERPNext app that adds a **Return Form** (shown to users as a *Return Request*) to the Selling module.
A customer's return is requested on this form, goes through a three-step approval workflow, and an approved
request can then be turned into a Delivery Note return and/or a Credit Note.

Requires ERPNext. Document IDs are numbered `RR-0001`, `RR-0002`, …

---

## 1. Roles

| Role | Purpose |
|---|---|
| **Store Person** | Fills in the request and gives the first approval. |
| **Store Manager** | Second approval. |
| **CFO** | Final approval. |
| System Manager | Full access (administration). |

The three roles are created automatically on install/migrate. Assign them to users in **User → Roles**.
Approvers also need read access to Customer, Delivery Note and Item (for example via *Accounts User* or *Stock User*).

*Comments / Recommendations* is visible only to the people filling in the request (Store Person, Stock User,
Sales User, System Manager), not to the Store Manager or CFO.

---

## 2. Creating a request

Three ways:

1. **New Return Form** – open *Selling → Return Form → Add*, then pick a **Delivery Note**.
   The form fills itself in (see "Autofill").
2. **Create → Return Request** on a submitted **Delivery Note**, **Sales Invoice** or **Sales Order**.
   A new Return Form opens, pre-filled from that document. ERPNext's own *Sales Return* /
   *Return / Credit Note* buttons are replaced by this one, so no "Is Return" document is created.
   For a Sales Order the form is built from the Delivery Note (or, if none, the Sales Invoice) made against it.
3. Fill the form in by hand.

### Autofill when a Delivery Note is chosen
Choosing a Delivery Note fills: customer, company, customer address and phone, all products still returnable
(quantity, rate, UOM, warehouse), and a *Delivery Details* row (dispatch date, vehicle, driver).
It does **not** fill the Invoice Number. Changing the Delivery Note refills the form.

---

## 3. Fields

### Header
| Field | Notes |
|---|---|
| Date | Posting date (required). |
| Company | Required; defaults to the user's company. |
| Delivery Note | Submitted Delivery Note of the same customer. Triggers autofill. |
| Status | Read-only: Draft, Approved, Not Approved, Completed (a return/credit note exists) or Cancelled. |

### 1. Customer Details
| Field | Notes |
|---|---|
| Customer Name | Required. |
| Customer Address | Defaults to the customer's primary address; the address text is stored on the form. |
| Contact Number | Defaults to the customer's mobile number. |
| Invoice Number | Optional link to a submitted Sales Invoice of the same customer. |
| Sales Order | Optional link; filled automatically when started from a Sales Order or when the source documents belong to one. |

### 2. Product Details (table)
| Column | Notes |
|---|---|
| Product Name | Item (required). |
| Quantity Returned | Required, must be greater than zero. Cannot exceed the quantity delivered/invoiced minus what other live Return Forms already return. |
| Price @ | Rate; defaults to the delivered rate or the item's standard rate. |
| Amount Returned | Read-only: quantity × price. |
| UOM, Return Warehouse | Optional. |

*Total Quantity* and *Total Return Amount* are calculated on save.

### 3. Reason for Return
Tick at least one: **Damaged on delivery**, **Wrong product**, **Wrong quantity**, **Other** (with a text box).
The form cannot be saved without a reason.

### 4. Store Delivery Details & Driver Confirmation (table)
Date goods dispatched, date goods returned (cannot be before dispatch), vehicle (registration number fills in),
driver (name and contact fill in; a driver linked to the vehicle's employee is suggested), driver signature, and
date & time goods returned (filled when the driver signs).

### Comments / Recommendations
Free text for the person filling in the request (see Roles).

### Linked Documents (read-only)
*Delivery Note (Return)* and *Credit Note* – set when those documents are created from the request and submitted.

### Approval Progress (bottom of the form)
Three cards, one per role, showing **Approved**, **Rejected**, **Pending**, **Waiting** or **Not reached**,
who acted and when. If the request was rejected, the **Reason for rejection** is shown below the cards.

---

## 4. Approval workflow

```
Draft ──Approve (Store Person)──▶ Pending Store Manager ──Approve (Store Manager)──▶ Pending CFO ──Approve (CFO)──▶ Approved
  │                                    │                                                 │
  └──Reject──▶ Not Approved ◀──Reject──┴─────────────────────Reject────────────────────┘
```

* The request only moves on when the current person approves. If the Store Person does not approve, it never
  reaches the Store Manager; if the Store Manager does not, it never reaches the CFO.
* **Reject** opens a pop-up asking for a **reason** (required). The reason is saved and shown on the form and print.
* **Reopen** – a rejected request can be reopened by the Store Person, Store Manager or CFO. An *approved*
  request can be reopened by any of them too, as long as no Delivery Note return or Credit Note has been made.
  Reopening returns the request to Draft and resets all three approvals.
* An approved request is locked (only System Manager can edit) until reopened.

---

## 5. After approval

On an **Approved** request, use the **Create** menu:

* **Delivery Note Return** – creates a return Delivery Note for the returned products against the original Delivery Note.
* **Credit Note** – creates a return Sales Invoice (credit note) against the original Sales Invoice.

When either is submitted the request shows the link and its status becomes **Completed**. Cancelling that
document sets the request back to **Approved**.

Return Forms also appear in the *Connections* panel of the Delivery Note, Sales Invoice, Sales Order and Customer.

---

## 6. Print format

**Returned Goods Form** is the default print format: customer details, products, reasons, delivery & driver
confirmation, comments (requesters only), the approvals table with names, status and dates, the rejection reason
if any, and standard notes.

---

## 7. Validation summary

* At least one product, with quantity > 0.
* Returned quantity may not exceed what was sold, counting other live Return Forms.
* The Delivery Note / Sales Invoice / Sales Order must belong to the chosen customer; Delivery Note and Sales Invoice must be submitted.
* At least one reason for return.
* Return date not before dispatch date.
* A rejection needs a reason.
* A Delivery Note return / Credit Note can only be created from an approved request.

---

## 8. Installation

Part of ERPNext's Selling module. New sites get the roles, the "Return Form Approval" workflow and the
"Returned Goods Form" print format on install; existing sites get them from the migration patch
`erpnext.patches.v16_0.create_return_form_workflow`.
