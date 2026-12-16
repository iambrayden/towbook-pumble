import argparse
import getpass
import logging
import os
import sys

from .config import get_settings
from .logging_utils import setup_logging


def _db():
    os.umask(0o077)
    from .db import Database
    from .migrations import migrate

    settings = get_settings()
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    db = Database(settings.resolved_database_url())
    migrate(db.engine)
    return settings, db


def cmd_serve(_args) -> int:
    import uvicorn

    os.umask(0o077)
    from .web.app import create_app

    settings = get_settings()
    setup_logging(settings.log_level)
    app = create_app(settings)
    config = uvicorn.Config(app, host=settings.bind_host, port=settings.bind_port, log_config=None,
                            proxy_headers=False, timeout_graceful_shutdown=25)
    server = uvicorn.Server(config)
    if settings.bind_host not in ("127.0.0.1", "::1", "localhost"):
        logging.getLogger(__name__).warning(
            "Dashboard is listening on %s. Keep it behind a firewall or VPN; it is not meant to face the internet.", settings.bind_host)
    server.run()
    return 0


def cmd_migrate(_args) -> int:
    setup_logging("INFO")
    _, db = _db()
    from .migrations import current_version

    with db.engine.connect() as conn:
        print(f"Schema version {current_version(conn)}")
    return 0


def _read_password(prompt: str) -> str:
    env = os.environ.get("RIDGELINE_NEW_PASSWORD")
    if env:
        return env
    first = getpass.getpass(prompt)
    second = getpass.getpass("Repeat password: ")
    if first != second:
        raise SystemExit("Passwords do not match")
    return first


def cmd_create_admin(args) -> int:
    setup_logging("WARNING")
    _, db = _db()
    from .security import create_user

    password = _read_password(f"Password for {args.username}: ")
    try:
        create_user(db, args.username, password, args.role)
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    print(f"Created {args.role} account {args.username}")
    return 0


def cmd_reset_password(args) -> int:
    setup_logging("WARNING")
    _, db = _db()
    from sqlalchemy import func, select

    from .models import User
    from .security import hash_password

    password = _read_password(f"New password for {args.username}: ")
    with db.session() as s:
        user = s.scalar(select(User).where(func.lower(User.username) == args.username.lower()))
        if not user:
            print("No such user", file=sys.stderr)
            return 1
        try:
            user.password_hash = hash_password(password)
        except ValueError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 1
        user.session_version += 1
        user.active = True
    print("Password updated")
    return 0


def cmd_backup(args) -> int:
    settings, db = _db()
    url = settings.resolved_database_url()
    if not url.startswith("sqlite"):
        print("For PostgreSQL use pg_dump; see docs/backup-restore.md", file=sys.stderr)
        return 1
    import sqlite3

    src = sqlite3.connect(url.removeprefix("sqlite:///"))
    dst = sqlite3.connect(args.output)
    with dst:
        src.backup(dst)
    src.close()
    dst.close()
    os.chmod(args.output, 0o600)
    print(f"Database copied to {args.output}. Back up the encryption key file separately: {settings.resolved_key_file()}")
    return 0


def cmd_retention(_args) -> int:
    settings, db = _db()
    from .crypto import SecretBox
    from .store import Store
    from .workers import run_retention

    print(run_retention(Store(db, SecretBox.from_file(settings.resolved_key_file()))))
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="ridgeline-dispatch")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("serve", help="Run the dashboard and background workers").set_defaults(func=cmd_serve)
    sub.add_parser("migrate", help="Apply database migrations").set_defaults(func=cmd_migrate)
    p = sub.add_parser("create-admin", help="Create a user (admin by default)")
    p.add_argument("username")
    p.add_argument("--role", default="admin", choices=["admin", "dispatcher", "viewer"])
    p.set_defaults(func=cmd_create_admin)
    p = sub.add_parser("reset-password", help="Reset a user's password")
    p.add_argument("username")
    p.set_defaults(func=cmd_reset_password)
    p = sub.add_parser("backup", help="Copy the SQLite database safely while running")
    p.add_argument("output")
    p.set_defaults(func=cmd_backup)
    sub.add_parser("retention", help="Run retention cleanup now").set_defaults(func=cmd_retention)
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
