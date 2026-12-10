"""Interactively configure the broker's non-secret DB settings and private pgpass."""

import getpass
import json
import os
import pwd
import sys
import tempfile
from pathlib import Path

CONFIG_PATH = Path("/etc/postgres-query/config.json")
PASSFILE_PATH = Path("/var/lib/postgres-query/pgpass")
SERVICE_USER = "pgqueryd"


def atomic_write(path, content, mode, uid, gid):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.chown(temp_name, uid, gid)
        os.chmod(temp_name, mode)
        os.replace(temp_name, path)
    except Exception:
        try:
            os.unlink(temp_name)
        except FileNotFoundError:
            pass
        raise


def pgpass_escape(value):
    return value.replace("\\", "\\\\").replace(":", "\\:")


def ask(label, default=None):
    suffix = f" [{default}]" if default is not None else ""
    value = input(f"{label}{suffix}: ").strip()
    return value if value else default


def main():
    if os.geteuid() != 0:
        print("Run this configuration wizard with sudo so it can write service-owned files.", file=sys.stderr)
        return 1
    if not sys.stdin.isatty():
        print("Run interactively; the database password must be entered at a private terminal prompt.", file=sys.stderr)
        return 1
    try:
        account = pwd.getpwnam(SERVICE_USER)
    except KeyError:
        print("The pgqueryd service account is missing; run install.sh first.", file=sys.stderr)
        return 1

    try:
        host = ask("PostgreSQL host")
        port_text = ask("PostgreSQL port", "5432")
        dbname = ask("Database name")
        username = ask("Read-only PostgreSQL role")
        sslmode = ask("SSL mode (disable/allow/prefer/require/verify-ca/verify-full)", "verify-full")
        if not host or not dbname or not username:
            raise ValueError("host, database name, and username are required")
        if any("\n" in item or "\r" in item or "\x00" in item for item in (host, dbname, username)):
            raise ValueError("connection fields cannot contain newlines or NUL characters")
        port = int(port_text)
        if not 1 <= port <= 65535:
            raise ValueError("port must be from 1 to 65535")
        if sslmode not in {"disable", "allow", "prefer", "require", "verify-ca", "verify-full"}:
            raise ValueError("invalid SSL mode")

        password = getpass.getpass("Database password (input hidden): ")
        confirmation = getpass.getpass("Confirm database password: ")
        if not password:
            raise ValueError("password cannot be empty")
        if password != confirmation:
            raise ValueError("passwords did not match")
        if "\n" in password or "\r" in password or "\x00" in password:
            raise ValueError("password cannot contain newline or NUL characters")

        service_group = __import__("grp").getgrnam("pgqueryd").gr_gid
        config = {
            "host": host,
            "port": port,
            "dbname": dbname,
            "user": username,
            "sslmode": sslmode,
        }
        pgpass = ":".join(pgpass_escape(value) for value in (host, str(port), dbname, username, password)) + "\n"
        atomic_write(CONFIG_PATH, json.dumps(config, indent=2) + "\n", 0o640, 0, service_group)
        atomic_write(PASSFILE_PATH, pgpass, 0o600, account.pw_uid, account.pw_gid)
        print(f"Wrote non-secret connection settings to {CONFIG_PATH}.")
        print(f"Wrote the private password file for {SERVICE_USER}; the agent account cannot read it.")
        return 0
    except (EOFError, KeyboardInterrupt):
        print("\nConfiguration cancelled; no new configuration was written.", file=sys.stderr)
        return 1
    except (ValueError, OSError, KeyError) as error:
        print(f"Configuration failed: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
