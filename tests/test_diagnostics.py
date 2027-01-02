import unittest

from traceweave.diagnostics import diagnose


class DiagnosticTests(unittest.TestCase):
    def test_known_application_errors_get_specific_non_automated_guidance(self):
        cases = (
            (b"ModuleNotFoundError: No module named 'flask'", "dependency_missing"),
            (b"Error: listen EADDRINUSE", "port_in_use"),
            (b"HTTP/1.1 401 Unauthorized", "http_unauthorized"),
            (b"sqlite3.OperationalError: database is locked", "database_locked"),
            (b"upstream request timeout", "connection_timeout"),
        )
        for raw, rule_id in cases:
            with self.subTest(rule_id=rule_id):
                result = diagnose(raw)
                self.assertEqual(result["status"], "identified")
                self.assertEqual(result["rule_id"], rule_id)
                self.assertTrue(result["recommended_actions"])
                self.assertFalse(result["automated"])

    def test_unrecognized_log_is_not_given_a_guessed_cause(self):
        result = diagnose(b"something unusual happened")
        self.assertEqual(result["status"], "unrecognized")
        self.assertIsNone(result["rule_id"])
        self.assertNotIn("something unusual", result["explanation"])
        self.assertFalse(result["automated"])

    def test_generic_not_found_message_is_not_misclassified_as_http_404(self):
        result = diagnose(b"User not found")
        self.assertEqual(result["status"], "unrecognized")


if __name__ == "__main__":
    unittest.main()
