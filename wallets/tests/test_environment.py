"""Smoke tests for the required development environment, not business rules."""
import sys

from django.db import connection
from django.test import SimpleTestCase, TransactionTestCase


class RuntimeTests(SimpleTestCase):
    def test_required_python_version(self):
        self.assertEqual(sys.version_info[:2], (3, 12))


class DatabaseEnvironmentTests(TransactionTestCase):
    def test_postgresql_connection(self):
        self.assertEqual(connection.vendor, "postgresql")
        with connection.cursor() as cursor:
            cursor.execute("SELECT 1")
            self.assertEqual(cursor.fetchone(), (1,))
