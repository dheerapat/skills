import os
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))

from query_core import validate_read_only  # noqa: E402
from query_server import QueryServer  # noqa: E402


class ReadOnlyValidationTests(unittest.TestCase):
    def test_accepts_select_cte_set_operation_and_explain(self):
        accepted = (
            "SELECT 1",
            "WITH rows AS (SELECT 1 AS n) SELECT n FROM rows",
            "SELECT 1 UNION SELECT 2",
            "EXPLAIN (ANALYZE, BUFFERS) SELECT 1",
        )
        for sql in accepted:
            with self.subTest(sql=sql):
                self.assertIsNone(validate_read_only(sql))

    def test_rejects_mutations_locks_and_multiple_statements(self):
        rejected = (
            "INSERT INTO t VALUES (1)",
            "WITH x AS (DELETE FROM t RETURNING *) SELECT * FROM x",
            "SELECT 1 FOR UPDATE",
            "SELECT 1; SELECT 2",
            "EXPLAIN DELETE FROM t",
            "BEGIN",
        )
        for sql in rejected:
            with self.subTest(sql=sql):
                self.assertIsNotNone(validate_read_only(sql))


class BrokerRequestTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.socket_path = os.path.join(self.tempdir.name, "broker.sock")
        self.server = QueryServer(self.socket_path, {}, "/unused/passfile")

    def tearDown(self):
        self.server.server_close()
        self.tempdir.cleanup()

    def test_rejected_request_does_not_attempt_database_connection(self):
        response, status = self.server.execute_request({"sql": "DROP TABLE secrets"})
        self.assertEqual(status, 3)
        self.assertFalse(response["ok"])
        self.assertIn("rejected", response["error"])

    def test_request_schema_and_timeout_are_bounded(self):
        for request in (
            {"sql": "SELECT 1", "password": "do-not-accept"},
            {"sql": "SELECT 1", "timeout": 31},
            {"sql": "SELECT 1", "timeout": True},
            {"sql": ""},
        ):
            with self.subTest(request=request):
                response, status = self.server.execute_request(request)
                self.assertEqual(status, 3)
                self.assertFalse(response["ok"])


if __name__ == "__main__":
    unittest.main()
