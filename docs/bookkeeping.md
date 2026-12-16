# Billing, driver pay and reports

These pages are for admins only. Dispatchers and viewers never see payouts, company share, invoices or payouts to drivers. Everything here is stored in Ridgeline Admin's own database. Nothing is sent to Towbook or RelayFi, and no money is moved: you record what already happened.

## Where the numbers come from

- **Payout** is the dollar amount in the Towbook billing note (attribute 47 in the current mapping). If the note has no single dollar amount, the next payout field in the mapping is used (for example `invoiceTotal`). If none has an amount, the payout is `Pending`.
- **Driver pay** is the commission percentage of the payout (65% unless changed in Settings), rounded to the cent.
- **Company share** is the payout minus driver pay.

On any call page an admin can override the payout, the driver pay or the driver name. An override wins over Towbook until it is cleared. A payout override uses the current commission rate.

## Bookkeeping start date

Settings → Bookkeeping. Calls before this date still appear in reports, but they are not listed as needing an invoice and their driver pay is not counted as owed. Set it to the day you started using Ridgeline Admin so years of imported history do not show up as unpaid.

## Call status

Admins can set a call's status on its page: Completed, GOA, Cancelled, or one of the in-progress states. This is kept only in Ridgeline Admin. Towbook is not changed, and new Towbook updates never undo it. Choose **Use Towbook** to go back to Towbook's status. The calls list marks a status set by an admin with `*`.

Completed, GOA and Cancelled calls count as finished, so driver pay becomes owed. A cancelled call has a payout of $0.00 and pays the driver $0.00. For a cancellation fee, set the payout under More options; driver pay stays $0.00 unless you also enter an amount under **Driver pay for this call**. Cancelled calls with no payout are left out of report money figures and averages. Completed and GOA calls show up in the billing queue.

## Customer payments (RelayFi)

On a call page, the **Customer payment** box takes the RelayFi invoice number and the payment together: type the invoice number, check the amount (it starts at the payout), and press **Record payment**. **Save invoice # only** stores the number before the money arrives. Partial payments are fine.

The **Billing** page lists completed calls without an invoice number (you can type numbers for many calls at once) and invoices that still have a balance, with a payment line on each.

Close without payment (written off, no charge, paid outside Ridgeline), invoice date and amount, overrides and notes are under **More options** on the call page.

## Driver pay

- To change what one call pays the driver, enter it under **Driver pay for this call** on the call page. Leave it blank and press Set to go back to the automatic amount.
- On a call page, press **Mark paid to <driver>**. **Undo driver payment** reverses it.
- On the **Calls** list, tick the calls you paid and press **Mark paid to driver**. One payout is recorded per driver.
- On a driver's page, owed calls are ticked already; press **Mark selected paid**. Reference numbers and bonus or deduction lines are optional, under the details link.

A call cannot be paid twice. If Towbook later raises the payout, the difference shows as owed again. A payout covering several calls is undone from its payout page.

Drivers are matched by the name Towbook reports. If a call has the wrong driver, set it under More options on the call page.

## Reports

Pick a range (this month, last month, last 90 days, this year, last 12 months, all time, or custom dates). The page shows totals, a monthly payout chart, and rankings by service and by account. Rank by payout, company share, number of calls or average payout. Only finished calls with a known payout count toward money figures; the page says how many were left out.

**Download CSV** exports every call in the range with its money, invoice and payout status. The Calls page and the Payouts page have their own CSV exports.

## Retention

Calls and their bookkeeping are never deleted by the retention job. Only expired offers, old Pumble posts and events are cleaned up. Raw Towbook data is cleared after the raw retention period; bookkeeping does not need it.

Every change on these pages is written to the audit log under Users.

## Card numbers

Motor club billing notes can contain a card number, expiry and security code. Ridgeline Admin removes them as soon as Towbook data is read, before anything is stored, shown or logged, and cleans data stored by earlier versions on upgrade. The dollar amount in the note is kept.
