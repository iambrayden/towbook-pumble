# Troubleshooting

Start with the header badge ("Towbook: …"), the Overview page, and the logs (`journalctl -u ridgeline-dispatch -f` or `docker compose logs -f`). Logs never contain passwords, cookies, tokens or webhook URLs.

| Symptom | Likely cause | Fix |
| --- | --- | --- |
| Badge says **disabled** | No integration method chosen | Integration → pick a method |
| **config error**: "mapping has not been validated" | Live adapter selected before the mapping was confirmed | Follow the validation steps in towbook-integration.md |
| **config error**: "No Towbook field mapping" | Mapping box was empty when saved | Paste the template, run Probe, edit, validate |
| **auth expired** | Towbook session ended (logout, timeout, password change) | Paste a fresh cookie, or check browser-login settings. Monitoring resumes on the next poll and a "recovered" post is sent |
| **unavailable**, growing failure count | Network, DNS, Towbook outage, HTTP 429/5xx | Check `curl -I https://app.towbook.com` from the host. Polling backs off up to 5 min and recovers by itself |
| Offers appear in Towbook but not in Ridgeline | Offer path missing or wrong list key | Probe; confirm `/api/callRequests/` returns items and `offer.list_keys` points at them |
| Everything shows status **unknown** | Raw statuses not mapped | Copy the `status_values` from Probe into `offer_status` / `call_status` |
| Pay always **Pending** | Payout field not mapped, or Towbook doesn't report it for that request | Find the amount key in Probe and add it to `fields.payout` |
| Nothing posted after first start | Expected: the initial sync stores existing records silently | Wait for new activity; check #dispatch-admin for the sync summary |
| Posts stuck as **queued** | Webhook missing for that channel, or Pumble errors | Notifications page shows `last error`; send a test message |
| Posts **failed** | Retries exhausted | Fix the webhook, then Notifications → Retry all failed |
| A channel gets nothing | Channel disabled, or no webhook stored | Settings → Channels |
| `/readyz` returns 503 | Database down or poller stalled | Check disk space and logs; restart the service |
| "Stored secret could not be decrypted" | `secret.key` replaced or lost | Restore the original key (see backup-restore.md) or re-enter credentials and webhooks |
| Locked out after 5 bad logins | Login throttle (5 tries / 5 min per user and address) | Wait 5 minutes, or `ridgeline-dispatch reset-password` |
| Forgot admin password | | `ridgeline-dispatch reset-password <user>` on the server |
| Browser adapter: "Playwright is not installed" | Installed without `--browser` | `./deploy/install.sh --browser` or rebuild with `RIDGELINE_INSTALL_BROWSER=true` |
| Browser adapter: "no allowlisted JSON requests" | Pages don't load the expected data, or the session isn't logged in | Check page URLs and login selectors; open the pages yourself and note the XHR paths |
| Log shows "Blocked POST request from Towbook page" | The page tried to send a write; the read-only guard stopped it | No action needed. Frequent blocks may mean a page auto-submits something; choose a different page |

## Checking the database directly

```
sqlite3 /var/lib/ridgeline-dispatch/ridgeline.db \
  "select status, count(*) from outbox group by status;"
```
