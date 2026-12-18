# Remote Access to the HEX Control Plane

The web control plane (`hex up`) is a full-authority interface: whoever holds a
valid token can read tasks, logs and proof bundles, submit work and approve
privileged actions. Treat the token like a root password.

## Default: local only

`hex up` binds `127.0.0.1:8420` and is reachable only from this machine. The
dashboard is served at `http://127.0.0.1:8420/`.

## Enabling authentication

Set a token before starting the server:

```bash
export HEX_WEB_TOKEN="$(openssl rand -hex 32)"
hex up
```

Open `http://127.0.0.1:8420/?token=$HEX_WEB_TOKEN` once: the dashboard receives
the token and the server can also issue a signed session cookie
(`POST /v1/auth/session`, 12-hour TTL, HttpOnly, SameSite=Strict). Log out with
`DELETE /v1/auth/session` or by clearing the cookie.

## Reaching it from another device

Preferred order:

1. **SSH tunnel** (no exposure at all):
   `ssh -L 8420:127.0.0.1:8420 user@host` then open `http://127.0.0.1:8420/` on
   your laptop.
2. **Reverse proxy with TLS** (Caddy, nginx, Tailscale Serve): keep `hex up`
   bound to loopback and let the proxy terminate HTTPS.
3. **Direct bind** (`hex up --host 0.0.0.0`): allowed only when a token is
   configured - the server refuses an unauthenticated non-loopback bind - and
   still exposes plaintext HTTP, so put TLS in front of it.

The phone browser works against the same dashboard (responsive layout, SSE
live events); nothing extra is needed beyond reachability and the token.

## Threat model and operations

- Anyone with the token (or a live session cookie) has full control. Rotate the
  token by restarting the server with a new `HEX_WEB_TOKEN` (sessions are bound
  to the process secret and die with it).
- Every mutating API call and every login/logout attempt is written to the
  audit log (`<data dir>/audit.db`) and readable at `GET /v1/audit`.
- Keep the audit database and backups off machines you do not trust.
- If you suspect exposure: stop the server, rotate the token, review
  `GET /v1/audit`, and rotate any provider credentials the control plane could
  reach (the OS keychain vault is the source).
