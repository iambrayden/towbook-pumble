# Ridgeline Admin

Self-hosted back office for Ridgeline. It watches Towbook digital dispatch offers and calls (read-only), posts them to Pumble channels through incoming webhooks, and keeps the books Towbook does not: RelayFi invoice numbers, payments received, driver payouts and reports. It reports offers whether or not Ridgeline wins them and calculates driver commission.

Dispatching still happens in Towbook. Ridgeline Admin is where the office tracks what each call earned, whether it was billed and paid, and what each driver is owed.

It never accepts, declines, bids on, modifies, assigns or cancels anything in Towbook. Those actions stay in Towbook.

## Status of the integrations

| Piece | State |
| --- | --- |
| Mock adapter (synthetic data) | Complete and covered by the test suite |
| Commission engine, routing, retry queue, dashboard | Complete and tested |
| Towbook session adapter (read-only HTTP) | Built, **not yet validated against a live account** |
| Towbook browser adapter (Playwright) | Built, **not yet validated against a live account** |
| Pumble webhook payload | Built, **not yet validated against Pumble** |

Towbook publishes no API documentation for this, and neither towbook.com nor pumble.com could be reached from the environment this was built in. The Towbook endpoint paths come from the unofficial [ZRApps/towbook-mcp](https://github.com/ZRApps/towbook-mcp) project and are treated as unverified. The live adapters will not run until an admin confirms the field mapping with the built-in Probe tool. See [docs/towbook-integration.md](docs/towbook-integration.md) and [docs/pumble.md](docs/pumble.md).

## What gets posted where

| Channel | Audience | Events |
| --- | --- | --- |
| #dispatch | Drivers | New offers, awarded offers (only when Towbook confirms the award), new calls, manual calls |
| #call-updates | Drivers | Offer accepted (awaiting award), status changes, driver assigned, cancellations, pay updates |
| #completed-calls | Drivers | Completed calls |
| #missed-calls | Drivers | Expired, declined, not awarded, cancelled, and offers that vanished without a reported outcome |
| #dispatch-admin | Admins | Copies of the money-relevant events with Towbook payout, company share and rate; initial-sync summary |
| #dispatch-errors | Admins | Towbook sign-in needed, Towbook unreachable, configuration problems, recovery, Pumble delivery failures |

Driver channels show only the driver's pay, or `Pending` when Towbook has not reported a payout. Any channel can be disabled, or everything can go to one channel, with a setting for whether that channel is read by drivers (no financials) or by admins.

## Commission

Driver pay is 65% of the Towbook payout by default (editable under Settings). It is calculated with `Decimal` and rounded half-up to the cent; the company share is the payout minus driver pay, so the two always add up. A missing payout is stored as empty and shown as `Pending`, never `$0.00`. When the payout changes, pay is recalculated and a `Pay updated` post goes out.

## Back office

Admins only. See [docs/bookkeeping.md](docs/bookkeeping.md).

- **Calls**: every Towbook call with filters for date, account, service, driver, invoice status and driver pay status, plus CSV export.
- **Billing**: completed calls that still need a RelayFi invoice number (entered in bulk), unpaid invoices with one-line payment entry, and paid invoices.
- **Driver pay**: what each driver is owed, recording a payout against selected calls (with bonus or deduction lines), payout statements and voids.
- **Reports**: payout, company share and calls by service, by account (motor club or vendor), by driver and by month.

## Quick start

On Debian 12 / Ubuntu 22.04+ (for example a Proxmox LXC container), as root:

```bash
git clone https://github.com/iambrayden/towbook-pumble.git ridgeline-dispatch
cd ridgeline-dispatch
./deploy/install.sh
```

Or with Docker Compose:

```bash
cp config/ridgeline.env.example ridgeline.env && chmod 600 ridgeline.env
docker compose up -d --build
docker compose exec ridgeline-dispatch ridgeline-dispatch create-admin admin
```

The dashboard listens on `127.0.0.1:8080` only. Reach it through an SSH tunnel, a VPN, or a TLS reverse proxy. Details in [docs/installation.md](docs/installation.md).

To try it without Towbook, choose **Mock (synthetic data)** under Integration and use the scenario buttons.

## Updating

After the first install, admins can update from **Setup > Updates** in the dashboard: **Check for updates** lists the new commits on GitHub, and **Install update** runs `git pull --ff-only` and `./deploy/install.sh` in the folder you installed from.

The dashboard never runs those commands itself. It runs as the unprivileged `ridgeline` user and only writes a one-word request file (`check` or `update`) to `/var/lib/ridgeline-dispatch/update-request`. A root systemd unit, `ridgeline-update.path`, sees the file and starts `ridgeline-update.service`. That service runs the fixed script `/usr/local/sbin/ridgeline-update` (from `deploy/update.sh`) and writes its status and log to `/var/lib/ridgeline-update/`, which the dashboard reads. The source folder comes from `/etc/ridgeline-dispatch/update.conf`, written by the installer.

The installer sets this up, so run it by hand once after pulling this version. If an update fails, the Updates page shows the log, and you can still update over SSH as before:

```bash
cd /root/ridgeline-dispatch && git pull && ./deploy/install.sh
```

## Documentation

- [Installation](docs/installation.md)
- [Billing, driver pay and reports](docs/bookkeeping.md)
- [Towbook integration and validation](docs/towbook-integration.md)
- [Pumble setup](docs/pumble.md)
- [Configuration reference](docs/configuration.md)
- [Troubleshooting](docs/troubleshooting.md)
- [Backup and restore](docs/backup-restore.md)
- [Security](docs/security.md)

## Development

```bash
pip install -e '.[test]'
pytest
```

The tests use the mock adapter and a fake Pumble endpoint. They never contact Towbook or Pumble.
