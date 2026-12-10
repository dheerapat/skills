"""Client for the credential-isolated PostgreSQL query broker.

This program never reads PostgreSQL environment variables or password files.
"""

import argparse
import csv
import json
import socket
import struct
import sys
import textwrap

DEFAULT_SOCKET = "/run/postgres-query/query.sock"
MAX_MESSAGE_BYTES = 1_048_576


def _read_exact(sock, length):
    chunks = []
    remaining = length
    while remaining:
        chunk = sock.recv(remaining)
        if not chunk:
            raise OSError("broker closed the connection before returning a complete response")
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def call_broker(socket_path, sql, timeout):
    request = json.dumps({"sql": sql, "timeout": timeout}, ensure_ascii=False).encode("utf-8")
    if len(request) > MAX_MESSAGE_BYTES:
        raise ValueError("request exceeds the 1 MiB broker limit")
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        connection.settimeout(timeout + 15)
        connection.connect(socket_path)
        connection.sendall(struct.pack("!I", len(request)) + request)
        length = struct.unpack("!I", _read_exact(connection, 4))[0]
        if length > 8 * 1024 * 1024:
            raise ValueError("broker response exceeded the 8 MiB limit")
        return json.loads(_read_exact(connection, length).decode("utf-8"))


def read_query(args):
    if args.file:
        if args.file == "-":
            query = sys.stdin.read(MAX_MESSAGE_BYTES + 1)
        else:
            with open(args.file, encoding="utf-8") as query_file:
                query = query_file.read(MAX_MESSAGE_BYTES + 1)
    elif args.query:
        query = args.query
    elif not sys.stdin.isatty():
        query = sys.stdin.read(MAX_MESSAGE_BYTES + 1)
    else:
        query = None
    if query is not None and len(query.encode("utf-8")) > MAX_MESSAGE_BYTES:
        raise ValueError("query exceeds the 1 MiB broker limit")
    return query


def format_csv(columns, rows, output):
    writer = csv.writer(output)
    writer.writerow(columns)
    for row in rows:
        writer.writerow([row.get(column) for column in columns])


def format_table(columns, rows, output):
    widths = [len(column) for column in columns]
    rendered = []
    for row in rows:
        values = [str(row.get(column)) for column in columns]
        rendered.append(values)
        for index, value in enumerate(values):
            widths[index] = max(widths[index], len(value))
    separator = "+" + "+".join("-" * (width + 2) for width in widths) + "+"
    header = "| " + " | ".join(column.ljust(width) for column, width in zip(columns, widths)) + " |"
    print(separator, file=output)
    print(header, file=output)
    print(separator.replace("-", "="), file=output)
    for values in rendered:
        print("| " + " | ".join(value.ljust(width) for value, width in zip(values, widths)) + " |", file=output)
    print(separator, file=output)


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Run a read-only PostgreSQL query through the local broker.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=textwrap.dedent("""\
            Examples:
              python3 scripts/query.py "SELECT now()"
              python3 scripts/query.py --file queries/latest-users.sql --format table
              echo "SELECT 1 AS test" | python3 scripts/query.py
        """),
    )
    parser.add_argument("query", nargs="?", help="SQL query (otherwise read from stdin)")
    parser.add_argument("--file", help="Read SQL from a file (use - for stdin)")
    parser.add_argument("--socket", default=DEFAULT_SOCKET, help="broker Unix socket")
    parser.add_argument("--timeout", type=int, default=30, help="query timeout in seconds (1-30)")
    parser.add_argument("--format", choices=("json", "csv", "table"), default="json")
    args = parser.parse_args(argv)

    if args.file and args.query:
        parser.error("pass either a query argument or --file, not both")
    if not 1 <= args.timeout <= 30:
        parser.error("--timeout must be between 1 and 30 seconds")
    try:
        query = read_query(args)
        if not query or not query.strip():
            parser.error("no query provided")
        response = call_broker(args.socket, query, args.timeout)
    except (OSError, ValueError, json.JSONDecodeError) as error:
        print(f"Error: broker request failed — {error}", file=sys.stderr)
        return 1

    if not response.get("ok"):
        print(f"Error: {response.get('error', 'broker rejected the request')}", file=sys.stderr)
        return response.get("code", 1) if response.get("code") in (1, 3) else 1

    columns = response.get("columns", [])
    rows = response.get("rows", [])
    if args.format == "json":
        json.dump(rows, sys.stdout, ensure_ascii=False, indent=2)
        print()
    elif args.format == "csv":
        format_csv(columns, rows, sys.stdout)
    else:
        format_table(columns, rows, sys.stdout)

    if response.get("truncated"):
        print("Warning: results truncated by broker row/size limits.", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
