# Security

- **Read-only Towbook access**: GET-only allowlist in the HTTP adapter, network-level blocking of non-GET requests in the browser adapter, no write code paths. See towbook-integration.md.
- **Credentials at rest**: Towbook cookie, username, password and all Pumble webhook URLs are encrypted with Fernet (AES-128-CBC + HMAC-SHA256). The key is in `secret.key` (mode 600) or `RIDGELINE_SECRET_KEY`. Secrets are write-only in the dashboard.
- **Logs**: a redaction filter removes every stored secret value, cookie and authorization headers, password/token fields and webhook-looking URLs from all log lines and tracebacks.
- **Dashboard access**: binds to 127.0.0.1 by default; Docker publishes on 127.0.0.1 only. Use a VPN or TLS reverse proxy for remote access.
- **Authentication**: Argon2id password hashes, 12-character minimum, login throttling, signed HttpOnly SameSite=Strict session cookies (12 h), sessions revoked on password change or deactivation.
- **Authorization**: admin / dispatcher / viewer roles. Payout, company share, rate and raw Towbook data are removed server-side for non-admins, not just hidden in the page.
- **Requests**: CSRF tokens on every form, cross-origin POSTs refused, strict Content Security Policy, no framing.
- **Input handling**: all Towbook text is escaped in the dashboard and cleaned before posting (control characters removed, mass mentions defused, lengths capped). Search input is parameterised.
- **Driver channels**: never receive payout, company share or rate. Tests check every driver-channel post.
- **Files**: the service runs as an unprivileged user with `UMask=0077` and systemd sandboxing; the container runs as non-root, read-only, with all capabilities dropped.
- **Git**: `.gitignore` excludes `.env`, `ridgeline.env`, databases, `secret.key`, cookies and HAR files. Never commit them.
- **Audit**: logins, failed logins, settings, integration, webhook and user changes are recorded on the Users page (without secret values).
