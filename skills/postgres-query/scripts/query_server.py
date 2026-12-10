# /// script
# dependencies = [
#   "psycopg[binary]>=3.2,<4",
#   "sqlglot>=25,<31",
# ]
# requires-python = ">=3.10"
# ///

"""Credential-isolated PostgreSQL query broker over a Unix-domain socket."""

import argparse
import json
import os
import signal
import socket
import socketserver
import stat
import struct
import sys
import threading
from pathlib import Path

try:
    import psycopg
except ImportError:
    print("Missing dependency: psycopg", file=sys.stderr)
    raise

from query_core import is_explain_query, validate_read_only

MAX_REQUEST_BYTES = 1_048_576
MAX_RESPONSE_BYTES = 8 * 1024 * 1024
MAX_ROWS = 1_000
MAX_TIMEOUT_SECONDS = 30
DEFAULT_TIMEOUT_SECONDS = 30
CONNECT_TIMEOUT_SECONDS = 10
CONFIG_PATH = "/etc/postgres-query/config.json"
PASSFILE_PATH = "/var/lib/postgres-query/pgpass"
SOCKET_PATH = "/run/postgres-query/query.sock"


def _read_exact(sock, length):
    chunks = []
    remaining = length
    while remaining:
        chunk = sock.recv(remaining)
        if not chunk:
            raise EOFError("client disconnected before sending a complete message")
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def _send_message(sock, payload):
    encoded = json.dumps(payload, ensure_ascii=False, default=_json_default).encode("utf-8")
    if len(encoded) > MAX_RESPONSE_BYTES:
        encoded = json.dumps({
            "ok": False,
            "code": 1,
            "error": "response exceeded the broker size limit",
        }).encode("utf-8")
    sock.sendall(struct.pack("!I", len(encoded)) + encoded)


def _json_default(value):
    if isinstance(value, (bytes, bytearray, memoryview)):
        return bytes(value).hex()
    if hasattr(value, "isoformat"):
        return value.isoformat()
    return str(value)


def _load_config(path):
    config_path = Path(path)
    info = config_path.stat()
    if info.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
        raise RuntimeError(f"config must not be group- or world-writable: {config_path}")
    if info.st_uid not in (0, os.geteuid()):
        raise RuntimeError(f"config must be owned by root or the broker account: {config_path}")

    with config_path.open(encoding="utf-8") as handle:
        config = json.load(handle)
    allowed = {"host", "port", "dbname", "user", "sslmode"}
    if not isinstance(config, dict) or set(config) - allowed:
        raise RuntimeError("config contains unsupported keys")
    for key in ("host", "dbname", "user"):
        if not isinstance(config.get(key), str) or not config[key]:
            raise RuntimeError(f"config requires a non-empty {key}")
    port = config.get("port", 5432)
    if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
        raise RuntimeError("config port must be an integer from 1 to 65535")
    sslmode = config.get("sslmode", "verify-full")
    if sslmode not in {"disable", "allow", "prefer", "require", "verify-ca", "verify-full"}:
        raise RuntimeError("config has an invalid sslmode")
    return {
        "host": config["host"],
        "port": port,
        "dbname": config["dbname"],
        "user": config["user"],
        "sslmode": sslmode,
    }


def _verify_passfile(path):
    passfile = Path(path)
    info = passfile.stat()
    if info.st_uid != os.geteuid():
        raise RuntimeError(f"passfile must be owned by the broker account: {passfile}")
    if stat.S_IMODE(info.st_mode) != 0o600:
        raise RuntimeError(f"passfile must have mode 0600: {passfile}")
    if not stat.S_ISREG(info.st_mode):
        raise RuntimeError(f"passfile must be a regular file: {passfile}")


class QueryHandler(socketserver.StreamRequestHandler):
    timeout = 5

    def handle(self):
        try:
            header = _read_exact(self.request, 4)
            length = struct.unpack("!I", header)[0]
            if length < 1 or length > MAX_REQUEST_BYTES:
                self._error("request size is invalid", 3)
                return
            payload = _read_exact(self.request, length)
            request = json.loads(payload.decode("utf-8"))
            response, exit_code = self.server.execute_request(request)
            _send_message(self.request, response)
            if exit_code == 1:
                print("query request failed", file=sys.stderr)
        except Exception as error:
            print(f"broker request rejected: {type(error).__name__}", file=sys.stderr)
            try:
                self._error("invalid or incomplete broker request", 3)
            except OSError:
                pass

    def _error(self, message, code):
        _send_message(self.request, {"ok": False, "code": code, "error": message})


class QueryServer(socketserver.UnixStreamServer):
    allow_reuse_address = False
    request_queue_size = 16

    def __init__(self, socket_path, config, passfile):
        self.db_config = config
        self.passfile = passfile
        super().__init__(socket_path, QueryHandler)

    def execute_request(self, request):
        if not isinstance(request, dict) or set(request) - {"sql", "timeout"}:
            return ({"ok": False, "code": 3, "error": "request must contain only sql and timeout"}, 3)
        sql = request.get("sql")
        if not isinstance(sql, str) or not sql.strip():
            return ({"ok": False, "code": 3, "error": "request requires non-empty SQL"}, 3)
        timeout = request.get("timeout", DEFAULT_TIMEOUT_SECONDS)
        if isinstance(timeout, bool) or not isinstance(timeout, int) or not 1 <= timeout <= MAX_TIMEOUT_SECONDS:
            return ({"ok": False, "code": 3, "error": f"timeout must be an integer from 1 to {MAX_TIMEOUT_SECONDS}"}, 3)

        invalid = validate_read_only(sql)
        if invalid:
            return ({"ok": False, "code": 3, "error": f"query rejected — {invalid}"}, 3)

        try:
            return self._execute_sql(sql, timeout), 0
        except PrivilegeRejected as error:
            return ({"ok": False, "code": 3, "error": str(error)}, 3)
        except Exception as error:
            # Exception messages can contain connection metadata; never log or
            # return them across the agent-facing socket.
            print(f"database request failed: {type(error).__name__}", file=sys.stderr)
            return ({"ok": False, "code": 1, "error": f"database request failed ({type(error).__name__})"}, 1)

    def _execute_sql(self, sql, timeout):
        conn = psycopg.connect(
            **self.db_config,
            connect_timeout=CONNECT_TIMEOUT_SECONDS,
            passfile=self.passfile,
        )
        try:
            with conn.transaction():
                with conn.cursor() as cur:
                    cur.execute("SET TRANSACTION READ ONLY")
                    cur.execute("SELECT set_config('statement_timeout', %s, true)", (str(timeout * 1000),))
                    cur.execute(
                        "SELECT r.rolsuper, r.rolcreaterole, r.rolcreatedb, r.rolbypassrls, r.rolreplication, "
                        "EXISTS (SELECT 1 FROM pg_roles elevated "
                        "WHERE (elevated.rolsuper OR elevated.rolcreaterole OR elevated.rolcreatedb "
                        "OR elevated.rolbypassrls OR elevated.rolreplication) "
                        "AND pg_has_role(current_user, elevated.oid, 'MEMBER')) "
                        "FROM pg_roles r WHERE r.rolname = current_user"
                    )
                    privilege_row = cur.fetchone()
                    if privilege_row is None:
                        raise PrivilegeRejected("query rejected — cannot verify session role in pg_roles")
                    if any(privilege_row):
                        raise PrivilegeRejected("query rejected — session role or a granted role has elevated privileges")

                columns, rows, truncated = self._fetch_result(conn, sql)
                return {
                    "ok": True,
                    "columns": columns,
                    "rows": rows,
                    "truncated": truncated,
                }
        finally:
            conn.close()

    @staticmethod
    def _fetch_result(conn, sql):
        # Server-side cursors bound client memory for normal SELECTs. EXPLAIN is
        # a utility command and cannot be declared as a cursor, but returns a
        # small plan result and is still bounded by the response limit.
        if is_explain_query(sql):
            cur = conn.cursor()
        else:
            cur = conn.cursor(name="postgres_query_result")
        rows = []
        result_bytes = 2
        truncated = False
        try:
            cur.execute(sql)
            columns = [description.name for description in (cur.description or [])]
            while len(rows) <= MAX_ROWS:
                batch = cur.fetchmany(min(100, MAX_ROWS + 1 - len(rows)))
                if not batch:
                    break
                for record in batch:
                    row = {
                        key: _json_default(value) if isinstance(value, (bytes, bytearray, memoryview)) or hasattr(value, "isoformat") else value
                        for key, value in zip(columns, record)
                    }
                    row_size = len(json.dumps(row, ensure_ascii=False, default=_json_default).encode("utf-8")) + 1
                    if len(rows) >= MAX_ROWS or result_bytes + row_size > MAX_RESPONSE_BYTES - 1024:
                        truncated = True
                        return columns, rows, truncated
                    rows.append(row)
                    result_bytes += row_size
            return columns, rows, truncated
        finally:
            cur.close()


class PrivilegeRejected(Exception):
    pass


def _prepare_socket_path(path):
    socket_path = Path(path)
    if not socket_path.parent.is_dir():
        raise RuntimeError(f"socket directory does not exist: {socket_path.parent}")
    try:
        info = socket_path.lstat()
    except FileNotFoundError:
        return
    if not stat.S_ISSOCK(info.st_mode):
        raise RuntimeError(f"refusing to remove non-socket path: {socket_path}")
    # Connecting first prevents unlinking an active broker's socket.
    probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        probe.settimeout(1)
        probe.connect(str(socket_path))
    except OSError:
        socket_path.unlink()
    else:
        raise RuntimeError(f"another broker is already listening at {socket_path}")
    finally:
        probe.close()


def main(argv=None):
    # Connection parameters and password path are passed explicitly; never let
    # libpq consume settings (especially PGPASSWORD/PGSERVICE) from the service
    # manager or a manually launched process environment.
    for name in tuple(os.environ):
        if name.startswith("PG"):
            os.environ.pop(name, None)

    parser = argparse.ArgumentParser(description="Run the credential-isolated PostgreSQL query broker.")
    parser.add_argument("--config", default=CONFIG_PATH)
    parser.add_argument("--passfile", default=PASSFILE_PATH)
    parser.add_argument("--socket", default=SOCKET_PATH)
    args = parser.parse_args(argv)

    try:
        config = _load_config(args.config)
        _verify_passfile(args.passfile)
        _prepare_socket_path(args.socket)
        with QueryServer(args.socket, config, args.passfile) as server:
            os.chmod(args.socket, 0o660)
            print(f"PostgreSQL query broker listening on {args.socket}", file=sys.stderr)
            stopping = threading.Event()
            signal.signal(signal.SIGTERM, lambda *_: stopping.set())
            signal.signal(signal.SIGINT, lambda *_: stopping.set())
            serve_thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.5})
            serve_thread.start()
            stopping.wait()
            server.shutdown()
            serve_thread.join()
    except Exception as error:
        print(f"broker startup failed: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
