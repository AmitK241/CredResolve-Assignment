# Compliance policy CP-7: Customer calling hours for collections

Owner: Head of Compliance. Applies to every agent and team placing recovery or reminder calls.

## Rule
Recovery calls to customers are permitted only between 08:00 and 19:00 in the customer's local time
(India Standard Time for all current portfolios). The dialer enforces this window from the
`call_window_start` / `call_window_end` keys in `config/call_policy.yaml` of the dialer service.

## Basis
The window follows the legal team's reading of TRAI calling-hours regulations and RBI fair-practices
guidance for recovery agents. Calling outside it exposes the company to regulatory penalties and
customer complaints. Blocking a call after 19:00 is intended behaviour, not a defect.

## Exceptions and team overrides
`team_overrides_enabled` is false by default. A team-level window (for example the north team's 20:00
entry) only takes effect if overrides are enabled AND the team entry carries a Compliance approval
reference (`approval_ref`). Requests to extend calling hours must go to the Head of Compliance as a
policy change request; engineering must not change the window without that approval.

## What the dialer shows
When a call is blocked the dialer logs `call_blocked` with `reason=outside_call_window` and
`policy_id=CP-7`, and agents see "Call blocked: outside call window".
