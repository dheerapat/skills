"""Shared SQL validation for the PostgreSQL query broker."""

import re

import sqlglot
from sqlglot import exp
from sqlglot.errors import ParseError


_FORBIDDEN_NAMES = [
    "Insert", "Update", "Delete", "Merge", "Upsert",
    "Create", "Alter", "Drop", "Truncate",
    "Copy", "Comment", "Grant", "Revoke",
    "Begin", "Commit", "Rollback", "Savepoint", "Release", "Transaction",
    "Set", "Call", "Vacuum", "Analyze", "Do", "Explain",
    "Prepare", "Execute", "Deallocate", "Reindex", "Import",
    "Cluster", "Checkpoint", "Declare", "Fetch", "Close",
    "Listen", "Notify", "Lock", "Refresh", "Command",
]
_FORBIDDEN = tuple(getattr(exp, name) for name in _FORBIDDEN_NAMES if hasattr(exp, name))
_EXPLAIN_OPTIONS = {
    "ANALYZE", "VERBOSE", "COSTS", "BUFFERS", "TIMING", "SUMMARY", "SETTINGS", "WAL", "FORMAT",
}


def is_explain_query(sql):
    """Return whether SQL begins with EXPLAIN, ignoring leading SQL comments."""
    text = sql.lstrip()
    while re.match(r"^/\*.*?\*/\s*|^--[^\n]*\n?\s*", text, re.S):
        text = re.sub(r"^(/\*.*?\*/|--[^\n]*\n?)\s*", "", text, count=1, flags=re.S)
    return bool(re.match(r"^EXPLAIN\b", text, re.I))


def _strip_explain(sql):
    """Return (is_explain, inner_statement) for EXPLAIN forms."""
    text = sql.lstrip()
    while re.match(r"^/\*.*?\*/\s*|^--[^\n]*\n?\s*", text, re.S):
        text = re.sub(r"^(/\*.*?\*/|--[^\n]*\n?)\s*", "", text, count=1, flags=re.S)
    if not re.match(r"^EXPLAIN\b", text, re.I):
        return False, None
    text = text[len("EXPLAIN"):].lstrip()

    if text.startswith("("):
        depth = 0
        in_single = in_double = False
        index = 0
        while index < len(text):
            char = text[index]
            if in_single:
                if char == "'" and (index == 0 or text[index - 1] != "\\"):
                    in_single = False
            elif in_double:
                if char == '"':
                    in_double = False
            elif char == "'":
                in_single = True
            elif char == '"':
                in_double = True
            elif char == "(":
                depth += 1
            elif char == ")":
                depth -= 1
                if depth == 0:
                    index += 1
                    break
            index += 1
        text = text[index:].lstrip()
    else:
        while True:
            match = re.match(r"[A-Za-z_]+\b", text)
            if match and match.group(0).upper() in _EXPLAIN_OPTIONS:
                text = text[match.end():].lstrip()
            else:
                break

    return True, text if text.strip() else None


def validate_read_only(sql):
    """Return None for one read-only SELECT (or EXPLAIN SELECT); otherwise an error."""
    is_explain, inner = _strip_explain(sql)
    if is_explain:
        if inner is None:
            return "EXPLAIN given no statement"
        error = validate_read_only(inner)
        return f"EXPLAIN must wrap a read-only SELECT ({error})" if error else None

    try:
        statements = sqlglot.parse(sql, read="postgres")
    except ParseError as error:
        return f"unparseable SQL ({error})"

    if not statements:
        return "empty query"
    if len(statements) != 1:
        return "multiple statements are not allowed (single statement only)"

    statement = statements[0]
    while isinstance(statement, exp.Paren):
        statement = statement.this
    if not isinstance(statement, (exp.Select, exp.With, exp.SetOperation)):
        return "not a SELECT query"

    for node in statement.walk():
        if any(issubclass(node.__class__, forbidden) for forbidden in _FORBIDDEN):
            snippet = node.sql()[:120] or node.__class__.__name__
            return f"not read-only (found: {snippet})"
    return None
