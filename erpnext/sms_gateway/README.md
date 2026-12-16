# SMS Gateway – User Guide

A Frappe/ERPNext app that sends SMS through a **provider layer** (NextSMS and Beem adapters, plus a test stand-in),
with a send queue, retries and delivery checks, templates with an approval workflow, one-time **reply links**,
document links, and **order confirmation** of Sales Orders by SMS.

Part of ERPNext (Selling-related features use Sales Order, Customer, Delivery Note, etc.).

---

## 1. Roles

| Role | Can |
|---|---|
| **SMS Sender** | Send SMS from any form or list, write templates (Draft), send them for approval. Sees own SMS. |
| **SMS Template Approver** | Approve, reject or retire templates. |
| System Manager | Everything, plus settings, providers, test SMS and low-credit alerts. |
| Accounts User / Accounts Manager | Record a phone confirmation for an order (see §8). |

The app appears on the Apps screen for SMS Sender, SMS Template Approver and System Manager.

---

## 2. Setup (System Manager)

### 2.1 SMS Provider
One record per provider account.

| Field | Notes |
|---|---|
| Provider Name | Free name (also the record ID). |
| Adapter | Module name of the adapter: `nextsms`, `beem`, or one you add (see §10). `stand_in` is available only when `sms_gateway_stand_in` is set in `site_config.json` (testing). |
| Api Token / Secret Key | Stored encrypted. An environment variable (or `<bench>/.env`) is used first when present: `NEXTSMS_API_KEY`, `BEEM_API_KEY`, `BEEM_SECRET_KEY`. |
| Sender ID | Required; the sender name shown on the phone. |
| Active | Only active providers are used. |
| Balance, Balance Read At, Low Credit Alerted | Read-only; the balance is read hourly. |

### 2.2 SMS Gateway Settings (single)
| Field | Meaning |
|---|---|
| **Sending On** | Master switch. When off nothing is queued or sent. |
| **Providers** | Table of providers with *Usage* **Default** or **Fallback**. The default is used first; the fallback is used on later retries. |
| **Recipient Sources** | Which document types can be SMS recipients and which field holds the mobile number (defaults: Customer, Supplier, Contact, Employee, User, Lead, Job Applicant). *Reply Link Allowed* controls whether reply links may be sent to that type. |
| **Document Links** | Per document type: the *Print Format*, *Letter Head*, *Open As* (PDF / Web page) and *Link Valid (days)* used for the "document link" in an SMS. Defaults are created for Sales Order and Sales Invoice. |
| Retries | Resends after a temporary failure (default 3). Waits 1, 4, then 16 minutes between tries. |
| Status Checks | How many times delivery status is checked (default 6, max 8) at 5, 10, 20, 40, 80, 160 minutes. After the last check an unresolved SMS becomes **Unknown**. |
| Link Time (hours) | How long a reply link stays open (default 6). |
| Free-text Answers | How many free-text answers one link accepts (1–5, default 3). |
| Low-credit Level | Alert threshold for the provider balance (default 1000). |
| List Send Limit | Maximum SMS in one list action (0 = no limit). |
| **Order Confirmation** | See §8: *Hold Deliveries Until Order Confirmed*, *Also Hold Sales Invoice (Update Stock) and Pick List*, *Refuse Approver Number That Matches Staff*, *Order Confirmation Template*. |

A **Send test SMS** action (System Manager) sends a fixed test message only to your own mobile.

---

## 3. Sending an SMS

### 3.1 From a form or list – **Send SMS**
The button is on every form and list for users who may send.

1. **Recipients** – parties linked to the document are listed first (from the recipient sources); tick who to send to.
   Tick **Add a different number** to type one. Numbers typed by hand are flagged as such.
2. **Template** (approved templates only) or type a **Message**.
3. **Link** – *None*, *Document link* (opens the document as PDF/web page, per Document Links), or *Reply link* (§6).
4. Optionally **Attach** a file.
5. **Send** – messages are queued and sent by the scheduler within a minute.

From a **list view** the same dialog sends one SMS per selected document to its first party that has a mobile number
(subject to *List Send Limit*).

### 3.2 Phone numbers
Tanzanian numbers are normalised to `+255XXXXXXXXX` (`0700 100 101`, `700100101`, `255700100101` all work); the
provider receives `255XXXXXXXXX`. Numbers that cannot be converted are kept as written. Duplicates in one send are removed.

### 3.3 Automatic SMS (Notifications)
Frappe's built-in SMS path is replaced, so a standard **Notification** with channel *SMS* goes through the gateway.
Such a notification must use an **approved SMS template** (a field *SMS Template* is added to Notification);
its text becomes the message.

---

## 4. SMS List (the log)
Every message is one **SMS List** row (`SMS-YYYY-#####`), read-only.

| Field | Notes |
|---|---|
| Number, Text, Customer / Recipient Name | Who and what. |
| Recipient (type + name), Typed Number | The party, or a typed number. |
| How Made | Free text, Template, Automatic or Test. |
| Template, Document Type / Document, Link, Reply Link | Context. |
| **Status** | **Queued** → **Sent** → **Delivered** / **Undelivered**; or **Failed**, **Unknown** (status never confirmed), **Cancelled**. |
| Tries, Next Try At, Checks Made, Next Check At | Retry and status-check schedule. |
| Provider, Provider Message ID, Error, Response | What the provider answered. |
| Sent By, Sent At, Send Batch | Who and when; messages sent together share a batch. |

List actions: **Resend SMS** (queues a new SMS with the same text for selected ones that did not arrive; the old row is kept)
and **Cancel Sending** (stops SMS still waiting; anything already taken by the provider cannot be recalled).
A message whose text contains a link a phone cannot open (localhost, private IP, `.local`) fails immediately with a clear
reason – set the site `host_name` to its public URL.

---

## 5. SMS Template
| Field | Notes |
|---|---|
| Template Name | Record ID. |
| Kind | **Plain**, **Choice** (recipient picks one of the Choices) or **Free text** (recipient types an answer). |
| For Document Type | Optional; the document the template renders against. |
| Text | Jinja, e.g. `Dear {{ doc.customer_name }}, …`. |
| Choices | One per line (Choice kind). |
| Status / Version | Read-only. |
| Author, Approved By, Approved On, Rejection Reason | Approval trail. |

**Workflow "SMS Template Approval":** Draft → *Send for Approval* (SMS Sender) → Sent for approval →
*Approve* (SMS Template Approver) → **Approved** → *Retire* → Retired. *Reject* returns it to Draft with a reason.
Only approved templates can be used for sending.

---

## 6. Reply links
A reply link is a one-time public page (`/sms-reply?k=<key>`) the recipient opens from the SMS.

* **Choice** links show buttons (an order confirmation shows **Confirm / Deny**). **Free text** links take a typed answer.
* Each link is an **SMS Link** record: Kind, Purpose (*Reply* or *Order confirmation*), the SMS, document, person,
  number it was sent to, sender, **State** (*Open / Answered / Expired / Closed*), Valid Until, Max Answers,
  Answers (one JSON line each), Answer Count, Choices, Last Answered From, Closed Reason.
* Links expire after *Link Time (hours)*. **Resend link** sends a new SMS and closes the old link.
* The public endpoint is rate limited and only shows the SMS text, the choices and the link state.

## 7. Document links
A *Document link* in an SMS opens `/sms-doc?k=<key>`: a PDF or web page of the document using the print format and
letter head set in *Document Links*, valid for *Link Valid (days)*. Print formats **SMS Sales Order** and **SMS Sales Invoice**
(with a delivery-notes summary) are included.

---

## 8. Order confirmation (optional)
Confirms a Sales Order with the customer by SMS.

**Setup:** set an *Order Confirmation Template* in Settings. On each **Customer** set an **Approving Contact**
(a contact of that customer with a mobile number; one contact can approve for only one customer). Those fields and the
confirmation fields on Sales Order are permission level 1 (visible to Sales and Accounts roles, editable by Accounts / System Manager).
*Refuse Approver Number That Matches Staff* blocks using a staff member's number.

**Flow**
1. Submitting a Sales Order is refused if the customer has no approving contact with a mobile number.
2. After submit an SMS with a **Confirm / Deny** link goes to the approver; the order's **Confirmation Status** becomes **Awaiting**.
3. **Confirm** → *Confirmed by link*. **Deny** → the order is cancelled (or put On Hold if it cannot be cancelled) and
   Accounts users are notified.
4. If the SMS fails or is undelivered the order stays on the call list; Accounts records **Confirmed by phone** with a
   note (anyone in Accounts except the order's creator).
5. With *Hold Deliveries Until Order Confirmed*, Delivery Notes (and optionally Sales Invoices with Update Stock, and
   Pick Lists) cannot be created for orders still Awaiting or Denied.

Sales Order fields: Confirmation Status (Awaiting / Confirmed by link / Confirmed by phone / Denied), Confirmed By, Note, Confirmation Time.

---

## 9. Dashboard and alerts
**SMS Gateway** workspace with number cards (used today, this month, in total, credit remaining, credit status),
a *messages per day* chart, and comparisons with earlier periods. The balance is read hourly; when it falls below
the low-credit level System Managers get a notification once per fall (and a Raven message if Raven is installed).

---

## 10. Adding a provider
Copy `erpnext/sms_gateway/providers/_template.py` to `erpnext/sms_gateway/providers/<name>.py` (or register an adapter from another app:
`sms_gateway_adapters = {"name": "my_app.sms.name"}` in `hooks.py`). Implement:

```python
def send(provider, numbers, text):  # -> [{"number","ok","message_id","error","retryable"}]
def get_status(provider, message_id):  # -> "Delivered" | "Undelivered" | "Pending"
def get_balance(provider) -> float
```
Raise `ProviderError(message, retryable=True|False)` for failures. Then create an SMS Provider with *Adapter* = `<name>`.
Up to 500 numbers are sent per provider request.

---

## 11. Installation
SMS Gateway is a module of ERPNext. New sites get the roles, workflow, custom fields and print formats on install;
existing sites get them on the next `bench migrate`. Frappe's built-in SMS Settings path is only replaced while
**Sending On** is ticked in SMS Gateway Settings; while it is off, SMS are sent exactly as before.
For tests set `sms_gateway_stand_in` in `site_config.json` to enable the stand-in provider, then run
`bench --site <site> run-tests --module erpnext.sms_gateway.tests.test_gateway`.
