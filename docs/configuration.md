# Configuration reference

## Environment (process settings)

Set in `/etc/ridgeline-dispatch/ridgeline.env` (systemd) or `ridgeline.env` (Docker). See `config/ridgeline.env.example`.

| Variable | Default | Meaning |
| --- | --- | --- |
| `RIDGELINE_DATA_DIR` | `/var/lib/ridgeline-dispatch` | Database (SQLite) and encryption key |
| `RIDGELINE_DATABASE_URL` | SQLite in the data dir | e.g. `postgresql+psycopg://user:pass@host/db` (install the `postgres` extra) |
| `RIDGELINE_SECRET_KEY` | read from `secret.key` | Fernet key for stored credentials |
| `RIDGELINE_SECRET_KEY_FILE` | `$DATA_DIR/secret.key` | Key file location; created with mode 600 on first start |
| `RIDGELINE_BIND_HOST` | `127.0.0.1` | Dashboard address |
| `RIDGELINE_BIND_PORT` | `8080` | Dashboard port |
| `RIDGELINE_COOKIE_SECURE` | `false` | Set `true` behind HTTPS |
| `RIDGELINE_TIMEZONE` | `America/Chicago` | Fallback timezone (the dashboard setting wins) |
| `RIDGELINE_LOG_LEVEL` | `INFO` | |
| `RIDGELINE_BOOTSTRAP_ADMIN_USER` / `_PASSWORD` | empty | Creates an admin on first start if no users exist. Remove afterwards. |

## Dashboard settings (stored in the database)

| Setting | Default | Notes |
| --- | --- | --- |
| Driver commission % | 65 | 0–100, decimals allowed. Applies to payouts recorded or changed afterwards. |
| Poll interval | 10 s | 5–15 s. Failures back off up to 5 min. |
| Timezone | America/Chicago | Used in posts and the dashboard |
| Initial sync window | 0 min | On first sync, also post open records received in the last N minutes |
| Channels enabled | all | A disabled channel gets nothing; events are still recorded |
| Single-channel mode | off | Everything to one webhook; choose driver or admin audience |
| Pumble text field | `text` | JSON field for the message |
| Seconds between posts | 1.0 | |
| Max attempts | 8 | Before a post is marked failed |
| Keep history | 90 days | Sent/failed posts, events, records no longer listed |
| Keep raw Towbook data | 14 days | Raw JSON stored with each record (admin view only) |

## Roles

| Role | Sees | Can change |
| --- | --- | --- |
| admin | Everything, including payout, company share, rate and raw Towbook data | Settings, integration, webhooks, users, retries |
| dispatcher | Calls (driver pay only), notification queue (driver channels only) | Nothing |
| viewer | Calls (driver pay only) | Nothing |

## Command line

```
ridgeline-dispatch serve                 # run dashboard and workers
ridgeline-dispatch migrate               # apply migrations
ridgeline-dispatch create-admin NAME [--role admin|dispatcher|viewer]
ridgeline-dispatch reset-password NAME
ridgeline-dispatch backup FILE           # online SQLite backup
ridgeline-dispatch retention             # run cleanup now (offers and old posts only; calls are kept)
```

For the systemd install, run these as the service user with the environment loaded:

```
sudo -u ridgeline bash -c 'set -a; . /etc/ridgeline-dispatch/ridgeline.env; exec /opt/ridgeline-dispatch/venv/bin/ridgeline-dispatch reset-password admin'
```
