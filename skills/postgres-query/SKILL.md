---
name: postgres-query
description: Run read-only PostgreSQL queries through a local broker. PostgreSQL credentials are held by a separate OS account and are not available to the agent account.
---

# PostgreSQL Query Skill

Run PostgreSQL `SELECT` queries through a local Unix-domain socket broker. The agent-facing client has no PostgreSQL connection code, does not read `PG*` variables or password files, and does not receive the DB password. A separate `pgqueryd` OS account owns the password file and runs the broker. The broker enforces query validation, a role privilege gate, and a read-only transaction on every request.

**Threat boundary:** this protects DB credentials only when the agent runs under an unprivileged OS account distinct from `pgqueryd`, with no sudo/root, Docker, or equivalent administrative access, and the broker is installed into root-owned paths. This can be your usual login account if it has no such privileges; a separate agent login is optional. An account that can become root or control a rootful Docker daemon can read the broker's secrets. This does not prevent the agent from querying data that the DB role is allowed to read; returned rows are visible to the agent.

## Prerequisites

- Linux with systemd
- Python 3.10+ and [uv](https://docs.astral.sh/uv/)
- Network access from the broker service to PostgreSQL
- A dedicated PostgreSQL login role with only the required read access

## One-time setup — user action required

### 1. Create a dedicated PostgreSQL role

Do not use a superuser, admin account, or a role that inherits write/admin privileges. Create a login with only the access it needs. For example, run this through a trusted DBA/admin session outside the agent:

```sql
CREATE ROLE readonly_user LOGIN PASSWORD 'set-this-outside-the-agent';
GRANT CONNECT ON DATABASE your_db TO readonly_user;
GRANT USAGE ON SCHEMA public TO readonly_user;
GRANT SELECT ON ALL TABLES IN SCHEMA public TO readonly_user;
ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT ON TABLES TO readonly_user;
```

Review role memberships and callable functions/extensions too. The broker rejects roles with elevated PostgreSQL role flags (including through membership), but generic `SELECT` access can expose all permitted rows and some callable functions may have side effects.

### 2. Review and run the installer manually

The agent can run under your usual login account, provided it has no sudo/root, Docker, or equivalent administrative access. The installer checks common privileged groups, sudo rules, and access to rootful container-engine sockets; it refuses accounts that fail those checks. If your usual account is privileged, use a separate unprivileged agent account or remove those privileges before using this credential-isolation setup. A remote PostgreSQL host does not change this local OS permission requirement.

The installer creates the `pgqueryd` service account, installs the broker/client and Python dependencies into root-owned locations, creates a client group, and prompts for connection details. The password prompt is hidden; the password is stored only in `/var/lib/postgres-query/pgpass` (owned by `pgqueryd`, mode `0600`). It is not stored in the agent account's environment or configuration file. The default SSL mode is `verify-full`; choose a less strict mode only if your database TLS setup requires it.

Before installing, remove or securely move any `~/.pgpass` belonging to `AGENT_USER`; the installer refuses to proceed while that file exists. From a trusted root/admin terminal, set `AGENT_USER` to the account that will run the agent (it can be your usual login account). Review the installer and its inputs before running it. **Do not blindly run a script from an agent-writable checkout:** an agent could modify the script before the user runs it.

```bash
AGENT_USER=dheeto UV_BIN=/absolute/path/to/uv bash /path/to/skills/postgres-query/install.sh
```

The installer configures and starts `postgres-query-broker.service` and adds `AGENT_USER` to `postgres-query-client`. Log out/in or restart the agent so the new group membership takes effect.

If configuration was cancelled, complete it from a trusted terminal:

```bash
sudo /usr/local/libexec/postgres-query/venv/bin/python /usr/local/libexec/postgres-query/configure.py
sudo systemctl enable --now postgres-query-broker.service
```

### 3. Remove the old direct credential path

Before restarting the agent:

- Remove `PGPASSWORD` and any DB credential exports from the agent's shell/session configuration.
- Stop the old agent session and start a fresh one without DB credentials in its environment.

The installer refuses to proceed while `AGENT_USER` has a `~/.pgpass`; it cannot safely decide which entries to delete. The broker does not use or read the agent's `PG*` environment.

## Usage

Use the bundled **client**. It connects only to `/run/postgres-query/query.sock`; it has no host, user, password, connection-string, or environment-variable overrides.

```bash
python3 /usr/local/libexec/postgres-query/query.py "SELECT now()"
python3 /usr/local/libexec/postgres-query/query.py \
  "SELECT id, created_at, status FROM orders ORDER BY created_at DESC LIMIT 10" \
  --format table
python3 /usr/local/libexec/postgres-query/query.py --file queries/report.sql --format csv
```

Queries can also be piped through stdin. Output formats are `json` (default), `csv`, and `table`.

Options:

| Option | Description |
| --- | --- |
| `--timeout SEC` | Query timeout from 1 to 30 seconds (default 30). |
| `--socket PATH` | Override the local socket path for testing/custom local installs. Does not accept a database connection string. |
| `--format FORMAT` | `json`, `csv`, or `table`. |

The server caps responses at 1,000 rows and 8 MiB; results beyond those limits are truncated and reported on stderr.

## What the broker enforces

- Each request is statically validated as one read-only `SELECT` (CTEs and set operations are supported). `EXPLAIN` is allowed only around a read-only `SELECT`. Writes, transaction control, locking reads, multiple statements, malformed SQL, and unsupported request fields are rejected before execution.
- Before every user query, the broker verifies the session role in `pg_roles` and rejects elevated role flags on the role or its granted roles.
- Every user query runs in a PostgreSQL `READ ONLY` transaction, with a server-side statement timeout. Connections use the broker-owned passfile and a 10-second connect timeout.
- The protocol accepts only bounded JSON requests containing SQL and a timeout. It has no facility to read files, execute commands, choose credentials, or change broker configuration.
- Server code and dependencies are copied into root-owned locations. The systemd service runs as `pgqueryd`, with filesystem/process hardening; the client account can connect to the socket but cannot read the broker's passfile or process memory under the stated OS-account assumptions.

Static SQL validation is not a full sandbox for database functions. The DBA should restrict the role's privileges and review executable functions/extensions. This broker also does not restrict the agent from reading or transmitting data that the role is authorized to return.

## Troubleshooting

If troubleshooting, ask the administrator to run these commands; the agent account intentionally has no sudo access:

```bash
sudo systemctl status postgres-query-broker.service
sudo systemctl restart postgres-query-broker.service
```

A missing socket usually means the broker is not running or the agent needs a fresh login/session after group membership changed. Query/connection failures are deliberately sanitized at the agent-facing socket so service diagnostics do not disclose connection details.
