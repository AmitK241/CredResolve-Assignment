# Product overview: Collections platform

The collections platform supports field and tele-calling agents who recover loan repayments.

## Collections dashboard
Shows money collected per day and per agent for a date range, from the `payments` table. Operations
leads use it for daily stand-ups; finance reconciles it against bank settlement files (the "ledger").
API: `GET /api/collections/summary?date_from&date_to` returns `total_collected`, `count`, `by_agent`.
Report dates are business days in India Standard Time (IST, UTC+05:30). Payment timestamps are stored in UTC.

## Payments
Each payment has a status: `success`, `failed` (never settled) or `reversed` (settled, then returned
to the customer, for example a bank chargeback). Auto-debit (NACH) batches run overnight, mostly between
00:00 and 05:30 IST.

## Dialer
Agents place calls to customers from the dialer. Calls are logged in `call_logs` with duration and outcome
(connected, no_answer, promise_to_pay, busy, wrong_number). Call windows are governed by the call policy.

## Customer messaging
Payment reminders and receipts are sent over SMS and WhatsApp through a messaging provider.

## Reports
Operations can view dashboards in the browser. There is no self-serve export today; finance receives a
nightly CSV by email.

## Agent productivity (current state)
Productivity is reviewed weekly by team leads using call counts and collected amount per agent.
No handle-time or first-call-resolution metric is tracked today.
