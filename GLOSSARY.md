# ERPNext

The business vocabulary of ERPNext. A term here means one thing everywhere in the code, commits and PRs.

## Documents and parties

**Voucher**:
A submitted document that writes ledger entries, such as a **Sales Invoice**, **Stock Entry** or **Journal Entry**.
_Avoid_: Transaction (when you mean one document)

**Submit / Cancel / Amend**:
A **Voucher** writes its ledger entries only on submit. Cancel reverses them. Amend makes a new draft copy of a cancelled document.
_Avoid_: Post, delete, edit after submit

**Posting Date**:
The date a **Voucher** takes effect in the ledgers. It can differ from the date the document was created.

**Back-dated Voucher**:
A **Voucher** whose posting date and time comes before existing entries for the same item and warehouse, or the same account.
_Avoid_: Past entry

**Company**:
The legal entity that owns every **Voucher**, **Account** and **Warehouse**. Every ledger is kept per company.

**Party**:
The other side of a receivable or payable: a **Customer**, **Supplier**, Employee or Shareholder.

**Item**:
Anything bought, sold, made or kept in stock. A stock item has a **Stock Ledger**; a non-stock item (a service) does not.
_Avoid_: Product, SKU

**Stock UOM**:
The unit an **Item**'s stock is kept in. Other units turn into it with a **Conversion Factor**.

## Accounts

**Account**:
One head in the **Chart of Accounts**. Group accounts hold other accounts; only leaf accounts take entries.
_Avoid_: Ledger (for a single head)

**General Ledger**:
All accounting entries (**GL Entry**) of a **Company**, one row per account per **Voucher** side.
_Avoid_: GL (in user-facing text)

**Payment Ledger**:
A ledger of receivable and payable amounts per **Party** and against-voucher. **Outstanding Amount** is read from it.

**Outstanding Amount**:
What is still to be paid or received on an invoice after payments, **Credit Notes** and reconciliation.

**Advance**:
A payment made before the invoice it settles. It is allocated to the invoice later.

**Reconciliation**:
Matching payments, **Advances** and **Credit Notes** against invoices to reduce **Outstanding Amount**.
_Avoid_: Matching, knocking off

**Credit Note / Debit Note**:
A return **Sales Invoice** (Credit Note) or return **Purchase Invoice** (Debit Note). It reverses part or all of an invoice.
_Avoid_: Return invoice

**Exchange Gain/Loss**:
The difference booked when a foreign-currency invoice is paid at a different exchange rate than it was booked at.

**Cost Center**:
A tree of units that income and expense are reported by.

**Accounting Dimension**:
An extra reporting axis on ledger entries, such as Project or Branch, added on top of **Cost Center**.

**Period Closing Voucher**:
The **Voucher** that closes income and expense into equity at the end of a **Fiscal Year**.

**Deferred Revenue / Deferred Expense**:
Income or expense invoiced at once but booked over a service period.

## Stock

**Warehouse**:
A place that holds stock. Group warehouses hold other warehouses; only leaf warehouses hold stock.

**Stock Ledger**:
All **Stock Ledger Entries** of a **Company**. The source of truth for stock quantity and value.

**Stock Ledger Entry (SLE)**:
One change of stock for one **Item** in one **Warehouse** by one **Voucher** row. It carries the balance quantity, value and **Stock Queue** after the change.

**Bin**:
The current stock balance of one **Item** in one **Warehouse**, together with ordered, requested, planned, reserved and **Projected Qty**. It is a summary, not a ledger.

**Actual Qty**:
The quantity physically in a **Warehouse** at a point in time.
_Avoid_: Stock qty, balance (when ambiguous)

**Projected Qty**:
**Actual Qty** plus what is ordered, requested and planned, minus what is reserved.

**Inward / Outward**:
A movement that adds stock (Inward) or removes it (Outward).
_Avoid_: In/out, incoming/outgoing (for the movement itself)

**Valuation Method**:
How an outward movement is costed: FIFO, Moving Average, LIFO or Standard Cost. Set per **Item** or globally.

**Valuation Rate**:
The cost of one **Stock UOM** of an **Item** in a **Warehouse** at a point in time.
_Avoid_: Cost price, buying rate

**Incoming Rate**:
The rate at which an inward movement adds stock.

**Stock Queue**:
The FIFO or LIFO list of quantity and rate pairs that values the next outward movement.

**Stock Value Difference**:
The change in stock value made by one **SLE**. It is what the **General Ledger** books for stock.

**Perpetual Inventory**:
The setting under which every stock movement also writes **GL Entries**.

**Repost**:
Recalculating **SLEs** and **GL Entries** after a **Back-dated Voucher**, or after a **Voucher**'s values change. A **Repost Item Valuation** document queues it.
_Avoid_: Recalculate, re-run

**Serial No**:
A unique unit of an **Item**, tracked one by one.

**Batch**:
A lot of an **Item** that shares an expiry date or origin.
_Avoid_: Lot

**Serial and Batch Bundle**:
The list of **Serial Nos** or **Batches**, with quantities, moved by one **Voucher** row.
_Avoid_: Bundle (alone; it clashes with **Product Bundle**)

**Stock Reservation**:
A hard hold of **Actual Qty** in a **Warehouse** for a **Sales Order**, **Work Order**, **Production Plan** or subcontracting order, recorded as a Stock Reservation Entry. It blocks other outward movements.
_Avoid_: Reserved Qty (that is the soft **Bin** figure from open **Sales Orders**)

**Stock Entry**:
A **Voucher** that moves stock for a stated purpose: Material Receipt, Material Issue, Material Transfer, Manufacture, Repack, Send to Subcontractor, and others.

**Stock Reconciliation**:
A **Voucher** that sets the **Actual Qty** and **Valuation Rate** of an **Item** to counted values. It also opens stock balances.

**Landed Cost Voucher**:
A **Voucher** that adds freight, duty and similar costs to the **Valuation Rate** of received items.

**Internal Transfer**:
A sale or purchase between two **Companies** of one group, or between two branches of one company, that moves stock at **Valuation Rate**.
_Avoid_: Inter-company sale (for same-company branch moves)

## Selling and buying

**Sales cycle**:
Quotation → **Sales Order** → **Delivery Note** → **Sales Invoice** → payment.

**Purchase cycle**:
**Material Request** → Request for Quotation → Supplier Quotation → **Purchase Order** → **Purchase Receipt** → **Purchase Invoice** → payment.

**Material Request**:
An internal request to buy, transfer, issue or manufacture an **Item**.
_Avoid_: Indent, requisition

**Return**:
A **Delivery Note** or **Purchase Receipt** that sends stock back against an earlier one. The invoice side of a return is a **Credit Note** or **Debit Note**.
_Avoid_: Reverse delivery

**Update Stock**:
An invoice that also moves stock, without a separate **Delivery Note** or **Purchase Receipt**.
_Avoid_: POS invoice (unless it is one)

**Product Bundle**:
A sellable **Item** made of other items. Selling it moves the component items (**Packed Items**), not the bundle itself.
_Avoid_: Kit, bundle (alone)

**Packed Item**:
A component row of a **Product Bundle** on a sales document. It is the row that moves stock.

**Drop Ship**:
A sale where the **Supplier** delivers straight to the **Customer**, so no stock passes through a **Warehouse**.

**Pricing Rule**:
A rule that sets a price, discount or free item when its conditions match.

**Price List**:
A list of item rates for selling, buying or both.

## Manufacturing

**BOM (Bill of Materials)**:
The raw materials, **Operations** and **Secondary Items** needed to make one quantity of an **Item**.
_Avoid_: Recipe, formula

**Exploded Items**:
A **BOM**'s raw materials with every sub-assembly BOM opened down to purchased items.

**Secondary Item**:
An output of a **BOM** besides the main finished good: a co-product, by-product, scrap or additional finished good.
_Avoid_: Scrap item (unless it is scrap)

**Operation**:
One step of making an **Item**, done at a **Workstation**.

**Work Order**:
An order to make a quantity of an **Item** from its **BOM**.
_Avoid_: Production Order (old name)

**Job Card**:
The record of one **Operation** of a **Work Order**: time, workstation and quantity done.

**Production Plan**:
A plan that turns **Sales Orders** or **Material Requests** into **Work Orders**, sub-assembly orders and new **Material Requests**.

**Backflush**:
Consuming raw materials automatically when finished goods are made, based on the **BOM** or on what was transferred to the **Work Order**.

**WIP Warehouse**:
The **Warehouse** that holds raw materials while a **Work Order** is in progress.

## Subcontracting

**Subcontracting Order**:
An order to a **Supplier** to make an **Item** from raw materials we send. It follows a service **Purchase Order**.
_Avoid_: Job work order

**Subcontracting Receipt**:
The **Voucher** that receives finished goods from a subcontractor and consumes the raw materials sent.

**Supplied Items**:
The raw materials sent to a subcontractor for a **Subcontracting Order**.

**Subcontracting Inward Order**:
An order where we are the subcontractor: a **Customer** sends raw materials and we make items for them.

## Quality

**Quality Trigger**:
A row of the Quality Triggers table on an **Item** or an Item Group. It says which movements of the item, or of every item in the group, need a quality inspection, and what happens to the stock until it is decided: block, warn or quarantine. The item's rows are checked first, then the rows of each Item Group from the nearest to the root.
_Avoid_: Inspection rule

**Periodic Re-test**:
A row of the Periodic Re-tests table on an **Item** or an Item Group. It says how many days a stored **Batch** waits before it moves into a **Quality Control Warehouse** for a new inspection. The item's row wins over any Item Group row.
_Avoid_: Periodic Quality Check, re-inspection rule

**Quality Control Warehouse**:
A **Warehouse** that holds quarantined stock until an inspection releases it or returns it. Its stock cannot be used.
_Avoid_: QC warehouse (in user-facing text), Quarantine warehouse

**Quality Control Lot**:
The quantity of one **Item**, and of one **Batch** if it has one, that one **Voucher** moved into a **Quality Control Warehouse**. It waits for one inspection decision.
_Avoid_: Lot (alone; it clashes with **Batch**), QC Lot

**Inspection Point**:
One movement of one **Voucher** row, inbound or outbound, that a **Quality Trigger** says must be inspected, with the action that applies to it.
_Avoid_: Required trigger, resolved trigger

**Inspection Plan**:
All the **Inspection Points** of one **Voucher**, worked out from the warehouses the user entered, before any quarantine routing. Not related to **Production Plan**.
_Avoid_: Quality plan

## Projects

**Project**:
A body of work for a **Customer** or for the **Company** itself. It collects **Tasks**, **Timesheets**, purchases and materials so their cost can be set against what is billed.
_Avoid_: Job, engagement

**Task**:
One piece of work in a **Project**. A group task holds sub-tasks; a task can depend on other tasks or be a milestone.
_Avoid_: Activity, to-do

**Project Template**:
A set of **Tasks** copied into each new **Project** made from it.

**% Completed**:
The progress of a **Project**: set by hand, or worked out from its **Tasks** by count, progress or weight.

**Timesheet**:
Time an employee logged against **Activity Types**, and optionally **Projects** and **Tasks**. Its billable time can be billed on a **Sales Invoice**.

**Billing Hours**:
The part of logged hours that is charged to the **Customer**. It can be less than the hours worked.
_Avoid_: Billable hours (when you mean hours worked)

**Activity Type**:
A kind of work logged on a **Timesheet**, such as Planning or Execution, with default billing and costing rates.

**Activity Cost**:
The billing and costing rate of one **Activity Type** for one employee. It overrides the **Activity Type** rates.

**Costing Rate / Billing Rate**:
What an hour of work costs the **Company** (Costing Rate), and what it charges the **Customer** for it (Billing Rate).

**Project Costing**:
A **Project**'s total cost (**Timesheets**, purchase invoices, consumed materials) set against its billed amount to give its gross margin.

**Project Update**:
A progress update collected from the project team on a set schedule.

## Assets

**Asset**:
A fixed asset owned by a **Company**, bought or made, and depreciated over time.

**Depreciation Schedule**:
The planned depreciation entries of an **Asset** over its life.

**Asset Capitalization**:
A **Voucher** that turns stock items, services or other assets into a new **Asset**.
