# Towbook integration

## What is known and what is not

Towbook does not publish an API for reading digital dispatch offers or calls, and its documentation could not be reached while this was built. Nothing here should be read as Towbook documentation.

The only reference used is the unofficial [ZRApps/towbook-mcp](https://github.com/ZRApps/towbook-mcp) project (last commit 2026-11-12). It reads the same JSON endpoints the Towbook web app calls, using a session cookie copied from a logged-in browser. Its own README says those endpoints "can change when TowBook ships a new frontend" and calls at least one of them unconfirmed. From it, this project takes only:

- the host `https://app.towbook.com`,
- GET-only access with the session cookie and an optional `X-Company` header,
- the paths below, as candidates,
- login-redirect and 401/403 detection as signs of an expired session.

| Path | Used for | Status |
| --- | --- | --- |
| `/api/callRequests/` | Incoming digital dispatch requests (offers) | Unverified |
| `/api/callRequests/{id}/details` | One request | Unverified, not polled by default |
| `/api/calls/?view=board` | Active dispatch board | Unverified |
| `/api/calls/completed`, `/api/calls/cancelled`, `/api/calls/Current` | Other call lists | Unverified, not polled by default |
| `/api/companydispatchstatuses` | Connection test | Unverified |

No response structure is assumed. Every field comes through a mapping you confirm (below).

## Why offers and calls are both polled

The dispatch board shows calls Ridgeline has. Offers that were declined, expired, or awarded to another company never reach it. So the integration polls the offer list (call requests) as well as the call lists. Do not remove the offer path.

## Read-only enforcement

- The HTTP adapter can only issue GET requests, only to `app.towbook.com`, only to the allowlisted paths. Anything else raises before a request is made. Redirects are not followed.
- The browser adapter aborts every request the page makes with a method other than GET, HEAD or OPTIONS. The only exception is a POST to the configured login URL while logging in.
- There is no code path for accept, decline, bid, modify, assign or cancel. The tests check this.

## Method 1: official API

No official API for this data was found. If Towbook offers one to your account, its documentation would be needed to add an adapter; nothing in this project guesses at it.

## Method 2: session cookie (recommended to try first)

1. Log in to Towbook in Chrome or Firefox and open the dispatch page.
2. Open developer tools → Network → filter Fetch/XHR, reload.
3. Click a request to `app.towbook.com` such as `callRequests/` and copy the value of the `Cookie` request header (only the value).
4. In Ridgeline: **Integration → Credentials → Session cookie**, paste, and save with method **Towbook session**.
5. **Test connection**. It requests `/api/companydispatchstatuses` and reports only whether the session was accepted.

The cookie is stored encrypted and never displayed or logged. It expires when you log out of Towbook or when Towbook ends the session. When that happens, #dispatch-errors gets a "Towbook sign-in needed" post, polling backs off, and the dashboard shows `auth expired` until you paste a new cookie.

## Method 3: browser monitor

Use this if the cookie method is not workable. Install with `./deploy/install.sh --browser` (or `RIDGELINE_INSTALL_BROWSER=true` for Docker).

1. **Pages to open**: the Towbook pages that show incoming requests (the Request Log) and the dispatch board, as full `https://app.towbook.com/...` URLs copied from your browser.
2. Either paste a session cookie, or enter username and password plus the login URL and the CSS selectors for the username field, password field and submit button, which you read from the login page with developer tools. None of these are pre-filled because the login page has not been inspected.
3. The monitor opens each page, waits a few seconds, and records the JSON responses the page itself requested from allowlisted paths. It does not click anything inside the app.

## Validating the field mapping (required for methods 2 and 3)

1. Save the integration with the template mapping (`"validated": false`).
2. Press **Probe endpoints**. For each endpoint it shows the key names and value types (not values), how many items it found, and the distinct raw status strings.
3. Edit the mapping:
   - `list_keys`: where the list sits if the response is an object, e.g. `["items"]`.
   - `fields`: for each field, the dotted paths to try, first match wins, e.g. `"account": ["account.name", "billToAccountName"]`.
   - `offer_status` / `call_status`: map each raw status string you saw to one of
     - offers: `pending`, `accepted`, `awarded`, `not_awarded`, `declined`, `expired`, `cancelled`
     - calls: `waiting`, `dispatched`, `enroute`, `on_scene`, `towing`, `destination`, `completed`, `cancelled`
4. Map a raw status to `awarded` only when Towbook uses it to confirm the job is yours. A status meaning "we accepted" maps to `accepted`, which posts "waiting for award confirmation from Towbook".
5. Set `"validated": true`, save, **Poll now**, and compare the Calls page with Towbook.

Unmapped statuses become `unknown` and are posted as "Offer status changed" with the raw text. Unmapped fields stay empty: pay shows `Pending`, text fields are omitted. Timestamps without a timezone are left empty rather than guessed.

If Towbook changes its frontend, the Probe output will change. Re-run it after any posting gaps or `config error` states.

## Offers that disappear

If an offer drops out of the request list without a terminal status, it is posted to #missed-calls as "Offer no longer listed in Towbook (outcome not reported)". It is not labelled expired, declined or awarded, because Towbook did not say which.

## The mock adapter

**Mock (synthetic data)** produces invented offers and calls. With "generate demo activity" on it moves them through statuses on its own; the scenario buttons on the Integration page drive each case by hand (new offer, no payout, accept, award, not awarded, decline, expire, payout change, manual call, auth expiry, network outage).

## Importing call history

**Integration → Import call history** copies past calls into the call history so they can be searched in the dashboard. It does not post anything to Pumble, and it does not change calls Ridgeline already tracks.

- Source: `GET /api/calls/search?startDate=…&endDate=…` (from the unofficial reference; unverified). Run **Probe** first and check the `history search (yesterday and today)` entry returns items.
- Dates are sent in the **Towbook date format** (default `%m/%d/%Y`, e.g. 01/31/2026). If the probe search returns an error or nothing on a day you know had calls, try `%Y-%m-%d`.
- The range is fetched a window at a time (7 days by default) with a pause between requests. Windows overlap by a day and duplicates are skipped, so it doesn't matter whether Towbook treats the end date as inclusive.
- If a window returns at least the split threshold (100 by default), it is split in half and fetched again, in case Towbook caps search results. A single day that still reaches the threshold is flagged in the progress list, because some calls on that day may be missing.
- Progress is saved. Stop and Resume are available; after a restart the import shows `interrupted` and can be resumed. An expired Towbook session pauses it.
- Imported calls use the same field mapping (including billing-note payouts) and are kept when old history is cleaned up.
- Call dates come from `received_at`. Towbook's `createDate` has no timezone, so it is ignored unless the mapping sets `"naive_time_zone"` (for example `"America/Chicago"`). Check one call's time in the dashboard against Towbook before relying on it.
- Offers are not included: the search covers calls only, and declined or expired offers from before Ridgeline was installed cannot be recovered this way.

## Payout fallbacks and services from notes

`payout` can list several paths. They are tried in order and the first real amount wins: text fields count only with exactly one `$` amount (when `payout_from_text` is true), number fields are read as they are, and zero is skipped when `payout_zero_is_missing` is true. For example:

```json
"payout": ["attributes[attributeId=47].value", "invoiceTotal"]
```

When the service is a placeholder such as `See Notes...`, the service is read from a `Service Needed: ...` line in the call notes (`notes` by default; set `service_notes` to another path). `Service Needed: Tire Change - Has Spare` becomes `Tire Change`.

Towbook call times such as `createDate` carry no timezone. They are read in the timezone from Settings (America/Chicago by default) unless the mapping sets `naive_time_zone`.

Re-running the history import fills in missing payouts, call dates and placeholder services on calls already stored. Everything else on those calls is left alone.
