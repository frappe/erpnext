# SMS Gateway – Instructions

Complete documentation for the **SMS Gateway** module of ERPNext: what it does, how to install and configure
it, how every feature and field works, and how to extend it.

## Contents

1. [Overview](#1-overview)
2. [Requirements and installation](#2-requirements-and-installation)
3. [How it works](#3-how-it-works)
4. [Roles and permissions](#4-roles-and-permissions)
5. [Configuration](#5-configuration)
6. [Sending an SMS](#6-sending-an-sms)
7. [SMS List (the message log)](#7-sms-list-the-message-log)
8. [SMS Templates and approval](#8-sms-templates-and-approval)
9. [Reply links](#9-reply-links)
10. [Document links](#10-document-links)
11. [Order confirmation by SMS](#11-order-confirmation-by-sms)
12. [Dashboard and low-credit alerts](#12-dashboard-and-low-credit-alerts)
13. [Adding a provider](#13-adding-a-provider)
14. [Testing](#14-testing)
15. [Troubleshooting](#15-troubleshooting)

---

## 1. Overview

SMS Gateway sends SMS from ERPNext through a **provider layer**. It ships with adapters for **NextSMS** and
**Beem**, plus a stand-in provider for tests, and it is designed so that other providers can be added with one small
Python module.

Main features:

- Send an SMS from any form or list view, to the parties linked to a document or to a typed number.
- A send **queue** with retries, a fallback provider and delivery-status checks.
- **SMS Templates** (Jinja) with an approval workflow, so only reviewed text is sent.
- One-time public **reply links**: the recipient taps a link in the SMS and answers with a choice or free text.
- **Document links**: the SMS carries a link to a PDF or web page of the document (for example a Sales Order).
- **Order confirmation**: a Sales Order is confirmed (or denied) by the customer's approving contact over SMS.
- Frappe's built-in SMS path is replaced, so standard **Notifications** with the SMS channel go through the gateway.
- A workspace with number cards and a chart, balance reading and low-credit alerts.

## 2. Requirements and installation

**Requirements**

- A Frappe bench running ERPNext (develop / version 16 or newer).
- The Frappe **scheduler must be running** – messages are queued and sent by a job that runs every minute.
- An account with an SMS provider (NextSMS or Beem) and its API credentials.

**Install**

SMS Gateway is a module of ERPNext (`erpnext/sms_gateway`), so there is no separate app to install. After updating
ERPNext, run:

```bash
bench --site <site> migrate
```

New sites get the roles, workflow, custom fields and print formats on install; existing sites get them on the next
`migrate`, which also keeps the recipient sources and document-link defaults in step with the doctypes on your site. Frappe's built-in SMS Settings path is replaced only
while **Sending On** is ticked in SMS Gateway Settings.

Make sure the site can build public links: set `host_name` in `site_config.json` to the site's public URL, otherwise
reply links and document links point to an address phones cannot open (see [Troubleshooting](#15-troubleshooting)).

## 3. How it works

1. A user (or a Notification, or the order-confirmation code) asks the gateway to send a message.
2. The gateway normalises the phone number, renders the text, optionally creates a reply link or document link, and
   writes one **SMS List** row per recipient with status **Queued**.
3. A scheduled job (`send_due`, every minute) picks up queued rows and sends them in batches through the **default**
   provider. A temporary failure is retried; later retries use the **fallback** provider if one is configured.
4. After sending, the gateway asks the provider whether the message was delivered, at growing intervals, and sets the
   final status.
5. Every hour the gateway reads each provider's balance and raises a low-credit alert when it falls below the
   configured level.

The module registers itself on Frappe's `send_sms` hook, so SMS sent by Frappe itself
(for example by a Notification) is delivered through the same queue and logged in the same list.

## 4. Roles and permissions

| Role | Can |
|---|---|
| **SMS Sender** | Send SMS from any form or list, write templates (Draft) and send them for approval. Sees their own SMS. |
| **SMS Template Approver** | Approve, reject or retire templates. |
| **System Manager** | Everything, plus settings, providers, test SMS and low-credit alerts. |
| **Accounts User / Accounts Manager** | Record a phone confirmation for an order ([section 11](#11-order-confirmation-by-sms)). |

The module appears on the Apps screen for SMS Sender, SMS Template Approver and System Manager.

## 5. Configuration

### 5.1 SMS Provider (one record per provider account)

| Field | Notes |
|---|---|
| Provider Name | Free name; also the record ID. |
| Adapter | Module name of the adapter: `nextsms`, `beem`, or one you add ([section 13](#13-adding-a-provider)). `stand_in` is offered only when `sms_gateway_stand_in` is set in `site_config.json` (testing). |
| Api Token / Secret Key | Stored encrypted. An environment variable (or `<bench>/.env`) is used first when present: `NEXTSMS_API_KEY`, `BEEM_API_KEY`, `BEEM_SECRET_KEY`. |
| Sender ID | Required. The sender name shown on the phone. |
| Active | Only active providers are used. |
| Balance, Balance Read At, Low Credit Alerted | Read-only. The balance is read hourly. |

### 5.2 SMS Gateway Settings (single document)

| Field | Meaning |
|---|---|
| **Sending On** | Master switch. When off, nothing is queued or sent. |
| **Providers** | Table of providers, each with *Usage* **Default** or **Fallback**. The default is used first; the fallback is used on later retries. |
| **Recipient Sources** | Which document types can be SMS recipients and which field holds the mobile number. Defaults: Customer, Supplier, Contact, Employee, User, Lead, Job Applicant. *Reply Link Allowed* controls whether reply links may be sent to that type. |
| **Document Links** | Per document type: the *Print Format*, *Letter Head*, *Open As* (PDF or Web page) and *Link Valid (days)* used for a document link. Defaults are created for Sales Order and Sales Invoice. |
| Retries | Resends after a temporary failure (default 3), waiting 1, 4 and then 16 minutes. |
| Status Checks | How many times delivery status is checked (default 6, maximum 8), at 5, 10, 20, 40, 80 and 160 minutes. After the last check an unresolved message becomes **Unknown**. |
| Link Time (hours) | How long a reply link stays open (default 6). |
| Free-text Answers | How many free-text answers one link accepts (1–5, default 3). |
| Low-credit Level | Alert threshold for the provider balance (default 1000). |
| List Send Limit | Maximum number of SMS in one list action (0 means no limit). |
| **Order Confirmation** | *Hold Deliveries Until Order Confirmed*, *Also Hold Sales Invoice (Update Stock) and Pick List*, *Refuse Approver Number That Matches Staff*, *Order Confirmation Template* – see [section 11](#11-order-confirmation-by-sms). |

A **Send test SMS** action (System Manager) sends a fixed test message to your own mobile number only.

### 5.3 First-time checklist

1. Create an **SMS Provider** with your credentials, a sender ID, and tick *Active*.
2. Open **SMS Gateway Settings**, add the provider as *Default*, and switch **Sending On**.
3. Use **Send test SMS** and confirm the message arrives and its **SMS List** row reaches *Delivered*.
4. Assign **SMS Sender** to the users who may send, and **SMS Template Approver** to whoever approves templates.

## 6. Sending an SMS

### 6.1 From a form or list – **Send SMS**

The button is on every form and list view for users who may send.

1. **Recipients** – parties linked to the document are listed first (taken from the recipient sources). Tick who
   should receive it. Tick **Add a different number** to type one; numbers typed by hand are flagged as such.
2. **Template** (approved templates only) or type a **Message**.
3. **Link** – *None*, *Document link* ([section 10](#10-document-links)) or *Reply link* ([section 9](#9-reply-links)).
4. Optionally **Attach** a file.
5. **Send** – messages are queued and sent by the scheduler within a minute.

From a **list view**, the same dialog sends one SMS per selected document to the first party that has a mobile number,
subject to *List Send Limit*.

### 6.2 Phone numbers

Tanzanian numbers are normalised to `+255XXXXXXXXX`: `0700 100 101`, `700100101` and `255700100101` all work. The
provider receives `255XXXXXXXXX`. Numbers that cannot be converted are kept as written. Duplicate numbers in one send
are removed.

### 6.3 Automatic SMS (Notifications)

A standard **Notification** with the channel *SMS* is delivered through the gateway. Such a notification must use an
**approved SMS Template** – a field *SMS Template* is added to Notification – and the template's text becomes the
message.

## 7. SMS List (the message log)

Every message is one **SMS List** row (ID `SMS-YYYY-#####`). Rows are read-only.

| Field | Notes |
|---|---|
| Number, Text, Customer / Recipient Name | Who received it and what it said. |
| Recipient (type and name), Typed Number | The party, or the typed number. |
| How Made | Free text, Template, Automatic or Test. |
| Template, Document Type / Document, Link, Reply Link | Context of the message. |
| **Status** | **Queued** → **Sent** → **Delivered** or **Undelivered**; or **Failed**, **Unknown** (status never confirmed), **Cancelled**. |
| Tries, Next Try At, Checks Made, Next Check At | Retry and status-check schedule. |
| Provider, Provider Message ID, Error, Response | What the provider answered. |
| Sent By, Sent At, Send Batch | Who and when. Messages sent together share a batch. |

List actions:

- **Resend SMS** – queues a new SMS with the same text for selected messages that did not arrive. The old row is kept.
- **Cancel Sending** – stops messages still waiting. Anything the provider has already accepted cannot be recalled.

A message whose text contains a link a phone cannot open (localhost, a private IP, `.local`) fails immediately with a
clear reason. Set the site `host_name` to its public URL.

## 8. SMS Templates and approval

| Field | Notes |
|---|---|
| Template Name | Record ID. |
| Kind | **Plain**, **Choice** (the recipient picks one of the Choices) or **Free text** (the recipient types an answer). |
| For Document Type | Optional. The document type the template renders against. |
| Text | Jinja, for example `Dear {{ doc.customer_name }}, your order is ready.` |
| Choices | One per line (Choice kind). |
| Status / Version | Read-only. |
| Author, Approved By, Approved On, Rejection Reason | The approval trail. |

**Workflow "SMS Template Approval":**

```
Draft --Send for Approval (SMS Sender)--> Sent for approval --Approve (SMS Template Approver)--> Approved --Retire--> Retired
                                                   \--Reject (with reason)--> Draft
```

Only **Approved** templates can be used for sending.

## 9. Reply links

A reply link is a one-time public page (`/sms-reply?k=<key>`) that the recipient opens from the SMS.

- **Choice** links show buttons (an order confirmation shows **Confirm** and **Deny**). **Free text** links take a
  typed answer.
- Each link is an **SMS Link** record with: Kind, Purpose (*Reply* or *Order confirmation*), the SMS, the document, the
  person, the number it was sent to, the sender, **State** (*Open*, *Answered*, *Expired*, *Closed*), Valid Until,
  Max Answers, Answers (one JSON line each), Answer Count, Choices, Last Answered From and Closed Reason.
- Links expire after *Link Time (hours)*. **Resend link** sends a new SMS and closes the old link.
- The public page is rate limited and only shows the SMS text, the choices and the state of the link.

## 10. Document links

A *Document link* in an SMS opens `/sms-doc?k=<key>`: a PDF or web page of the document, using the print format and
letter head set under *Document Links* in the settings, valid for *Link Valid (days)*.

The print formats **SMS Sales Order** and **SMS Sales Invoice** (the latter with a delivery-notes summary) are
included.

## 11. Order confirmation by SMS

An optional feature that confirms a Sales Order with the customer by SMS.

**Setup**

1. In SMS Gateway Settings, set an **Order Confirmation Template** (a *Choice* template).
2. On each **Customer**, set an **Approving Contact**: a contact of that customer with a mobile number. One contact can
   approve for only one customer.
3. Optionally tick *Hold Deliveries Until Order Confirmed* and *Refuse Approver Number That Matches Staff* (blocks
   using a staff member's number as the approver).

The confirmation fields on Customer and Sales Order are permission level 1: visible to Sales and Accounts roles and
editable by Accounts and System Manager.

**Flow**

1. Submitting a Sales Order is refused if the customer has no approving contact with a mobile number.
2. After submit, an SMS with a **Confirm / Deny** link goes to the approver and the order's **Confirmation Status**
   becomes **Awaiting**.
3. **Confirm** sets *Confirmed by link*. **Deny** cancels the order (or puts it On Hold if it cannot be cancelled) and
   notifies Accounts users.
4. If the SMS fails or is undelivered, the order stays on the call list. Accounts then records **Confirmed by phone**
   with a note (anyone in Accounts except the order's creator).
5. With *Hold Deliveries Until Order Confirmed*, Delivery Notes (and optionally Sales Invoices with Update Stock, and
   Pick Lists) cannot be created for orders that are still Awaiting or Denied.

Sales Order fields added: Confirmation Status (Awaiting, Confirmed by link, Confirmed by phone, Denied), Confirmed By,
Note and Confirmation Time.

## 12. Dashboard and low-credit alerts

The **SMS Gateway** workspace shows number cards (used today, this month and in total; credit remaining; credit status),
a *messages per day* chart, and comparisons with earlier periods.

The balance is read hourly. When it falls below the *Low-credit Level*, System Managers get one notification per fall
(and a Raven message if Raven is installed).

## 13. Adding a provider

Copy `erpnext/sms_gateway/providers/_template.py` to `erpnext/sms_gateway/providers/<name>.py`, or register an adapter from another app
in its `hooks.py`:

```python
sms_gateway_adapters = {"name": "my_app.sms.name"}
```

Implement three functions:

```python
from erpnext.sms_gateway.providers import ProviderError

def send(provider, numbers, text):
    """-> [{"number", "ok", "message_id", "error", "retryable"}], one per number."""

def get_status(provider, message_id):
    """-> "Delivered" | "Undelivered" | "Pending" """

def get_balance(provider) -> float:
    ...
```

Raise `ProviderError(message, retryable=True | False)` for failures; a retryable error is retried and then moves to the
fallback provider. Read secrets with `provider.get_password("api_token")` or `provider.get_password("secret_key")` and
use `provider.sender_id`. Up to 500 numbers are sent per provider request.

Then create an **SMS Provider** with *Adapter* set to `<name>`.

## 14. Testing

Enable the stand-in provider in `site_config.json`:

```json
{ "sms_gateway_stand_in": 1 }
```

Then run:

```bash
bench --site <site> run-tests --module erpnext.sms_gateway.tests.test_gateway
bench --site <site> run-tests --module erpnext.sms_gateway.tests.test_orders
```

## 15. Troubleshooting

| Symptom | Check |
|---|---|
| Nothing is sent and rows stay **Queued** | Is the scheduler running and enabled for the site (`bench --site <site> scheduler status`)? Is **Sending On** ticked? Is at least one provider *Active* and listed in the settings? |
| Row is **Failed** with a link error | The text holds a link phones cannot open. Set `host_name` in `site_config.json` to the public URL. |
| Row is **Failed** with a provider error | Read the *Error* and *Response* fields. Check the API token, sender ID and balance. |
| Row ends as **Unknown** | The provider never confirmed delivery within the configured status checks. Check with the provider. |
| A user does not see **Send SMS** | The user needs the **SMS Sender** role. |
| A Notification is not delivered | It must use an **approved** SMS Template. |
| A Sales Order cannot be submitted | The customer has no approving contact with a mobile number. |
| No low-credit alerts | The provider must be *Active* and the balance readable; alerts fire once per fall below the level. |
