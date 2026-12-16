# Backup and restore

Two things must be backed up together:

1. The database: `/var/lib/ridgeline-dispatch/ridgeline.db` (or your PostgreSQL database).
2. The encryption key: `/var/lib/ridgeline-dispatch/secret.key` (or the `RIDGELINE_SECRET_KEY` value).

Without the key, stored Towbook credentials and Pumble webhooks cannot be decrypted. Store the key separately from database backups, with the same care as a password.

## Backup (SQLite)

Safe while the service runs (uses SQLite's online backup):

```bash
sudo -u ridgeline bash -c 'set -a; . /etc/ridgeline-dispatch/ridgeline.env; \
  exec /opt/ridgeline-dispatch/venv/bin/ridgeline-dispatch backup /var/lib/ridgeline-dispatch/backup-$(date +%F).db'
```

Nightly with cron (`/etc/cron.d/ridgeline-backup`):

```
15 2 * * * ridgeline bash -c 'set -a; . /etc/ridgeline-dispatch/ridgeline.env; /opt/ridgeline-dispatch/venv/bin/ridgeline-dispatch backup /var/lib/ridgeline-dispatch/backup-$(date +\%a).db'
```

That keeps seven rotating copies. Copy them off the host. A Proxmox snapshot or vzdump of the container also captures the database and key together.

Docker:

```bash
docker compose exec ridgeline-dispatch ridgeline-dispatch backup /var/lib/ridgeline-dispatch/backup.db
docker compose cp ridgeline-dispatch:/var/lib/ridgeline-dispatch/backup.db ./backup.db
docker compose cp ridgeline-dispatch:/var/lib/ridgeline-dispatch/secret.key ./secret.key
```

## Backup (PostgreSQL)

```bash
pg_dump -Fc -d ridgeline > ridgeline-$(date +%F).dump
```

## Restore

```bash
systemctl stop ridgeline-dispatch
install -o ridgeline -g ridgeline -m 600 backup-2026-12-16.db /var/lib/ridgeline-dispatch/ridgeline.db
rm -f /var/lib/ridgeline-dispatch/ridgeline.db-wal /var/lib/ridgeline-dispatch/ridgeline.db-shm
install -o ridgeline -g ridgeline -m 600 secret.key /var/lib/ridgeline-dispatch/secret.key
systemctl start ridgeline-dispatch
```

Migrations run on start, so restoring an older backup into a newer version works. After a restore, the poller compares Towbook with the restored state. Status and pay changes since the backup are posted once as updates, and offers or calls created after the backup that are still listed in Towbook are posted as new. With a backup more than a few hours old, that can be a burst of posts. To avoid it, delete the `baseline_done` checkpoint before starting so the first poll is a silent initial synchronization again:

```bash
sqlite3 /var/lib/ridgeline-dispatch/ridgeline.db "delete from checkpoints where key='baseline_done';"
```

If the key is lost: restore the database, then re-enter the Towbook credentials and every webhook URL in the dashboard. History and settings are kept.

## Moving to a new host

Install on the new host, stop the service, copy the database and key as above, start it. Stop the old instance first so Towbook isn't polled twice and nothing is posted twice.
