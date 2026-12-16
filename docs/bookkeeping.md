# Billing, driver pay and reports

These pages are for admins only. Dispatchers and viewers never see payouts, company share, invoices or payouts to drivers. Everything here is stored in Ridgeline Admin's own database. Nothing is sent to Towbook or RelayFi, and no money is moved: you record what already happened.

## Where the numbers come from

- **Payout** is the dollar amount in the Towbook billing note (attribute 47 in the current mapping). If the note has no single amount, the payout is `Pending`.
- **Driver pay** is the commission percentage of the payout (65% unless changed in Settings), rounded to the cent.
- **Company share** is the payout minus driver pay.

On any call page an admin can override the payout, the driver pay or the driver name. An override wins over Towbook until it is cleared. A payout override uses the current commission rate.

## Bookkeeping start date

Settings → Bookkeeping. Calls before this date still appear in reports, but they are not listed as needing an invoice and their driver pay is not counted as owed. Set it to the day you started using Ridgeline Admin so years of imported history do not show up as unpaid.

## Billing (RelayFi)

1. **Needs invoice** lists completed calls without an invoice number, oldest first. Type the RelayFi invoice number next to each call you billed, pick the invoice date, and press **Save invoice numbers**. Rows left empty are skipped. Several calls can share one invoice number.
2. **Unpaid** lists invoiced calls with a balance. When RelayFi shows the money arrived, record it on that row: the amount defaults to the balance. Partial payments are fine.
3. A call can be closed without payment (written off, no charge, paid outside Ridgeline) from its page.

The invoice amount defaults to the payout. Set it on the call page if the RelayFi invoice was for a different amount.

## Driver pay

**Driver pay** shows what each driver is owed on finished calls. Open a driver to see the owed calls, tick the ones you paid, add any bonus or deduction (use a minus sign for a deduction), and press **Record payout**. The payout gets a statement page you can print.

- A call cannot be paid twice. Once its owed amount is covered it drops off the list.
- If Towbook later raises the payout, the difference shows as owed again (`Partly paid`).
- A payout recorded by mistake can be voided. It stays in the history marked void and its calls show as owed again.

Drivers are matched by the name Towbook reports. If a call has the wrong driver, set the driver on the call page.

## Reports

Pick a range (this month, last month, last 90 days, this year, last 12 months, all time, or custom dates). The page shows totals, a monthly payout chart, and rankings by service and by account. Rank by payout, company share, number of calls or average payout. Only finished calls with a known payout count toward money figures; the page says how many were left out.

**Download CSV** exports every call in the range with its money, invoice and payout status. The Calls page and the Payouts page have their own CSV exports.

## Retention

Calls and their bookkeeping are never deleted by the retention job. Only expired offers, old Pumble posts and events are cleaned up. Raw Towbook data is cleared after the raw retention period; bookkeeping does not need it.

Every change on these pages is written to the audit log under Users.
