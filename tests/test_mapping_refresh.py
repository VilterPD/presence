import contextlib
import io
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from db import DB
import presence_sync as sync


OLD = "christine.herzog-simonis@example.com"
NEW = "christine.simonis@example.com"


def absence(uid, email):
    return {"_id": uid, "email": email}


def threecx(uid=73, email=OLD, number="17"):
    return {"Id": uid, "EmailAddress": email, "Number": number}


class MappingTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = str(Path(self.directory.name) / "presence.db")
        self.db = DB(self.path)
        self.db.ensure_schema()

    def refresh(self, absences, users, expected=0):
        env = {
            "ROLE": "primary", "DB_PATH": self.path,
            "ABSENCE_API_ID": "test", "ABSENCE_API_KEY": "test",
            "THREECX_PBX_FQDN": "example.com",
            "THREECX_CLIENT_ID": "test", "THREECX_CLIENT_SECRET": "test",
        }
        output = io.StringIO()
        with (
            patch.dict(os.environ, env),
            patch.object(sync.AbsenceClient, "list_users", return_value=absences),
            patch.object(sync.ThreeCXClient, "token", return_value="test"),
            patch.object(sync.ThreeCXClient, "list_users", return_value=users),
            contextlib.redirect_stdout(output),
            contextlib.redirect_stderr(output),
        ):
            self.assertEqual(sync.main(), expected, output.getvalue())
        return output.getvalue()

    def test_legacy_transfer_and_second_refresh(self):
        uid = self.db.upsert_user(
            email=OLD, absence_user_id="obsolete", threecx_user_id=73, extension="17"
        )
        self.db.upsert_user(email=NEW, absence_user_id="current")
        self.db.mark_applied_profile(uid, "Away")
        self.refresh([absence("current", NEW)], [threecx()])
        self.refresh([absence("current", NEW)], [threecx()])
        row = self.db.get_user_by_extension("17")
        self.assertEqual((row["id"], row["absence_user_id"]), (uid, "current"))
        self.assertIsNone(self.db.get_user_by_email(NEW)["absence_user_id"])
        self.assertEqual(self.db.get_last_applied_profile(uid), "Away")

    def test_existing_ids_survive_address_changes(self):
        self.db.upsert_user(email=OLD, absence_user_id="current", threecx_user_id=73, extension="17")
        self.refresh([absence("current", "renamed@example.com")], [threecx(email="new@example.com")])
        row = self.db.get_user_by_extension("17")
        self.assertEqual(row["email"], OLD)
        self.assertEqual(row["absence_email"], "renamed@example.com")
        self.assertEqual(row["threecx_email"], "new@example.com")

    def test_exact_email_precedes_double_surname(self):
        self.refresh([absence("exact", OLD.upper()), absence("similar", NEW)], [threecx()])
        self.assertEqual(self.db.get_user_by_extension("17")["absence_user_id"], "exact")

    def test_ambiguity_in_either_direction(self):
        cases = [
            ([absence("a", NEW), absence("b", "christine.herzog@example.com")], [threecx()]),
            ([absence("a", NEW)], [threecx(), threecx(74, "christine.simonis-moser@example.com", "18")]),
        ]
        for absences, users in cases:
            with self.subTest(users=users):
                self.assertIn("Ambiguous", self.refresh(absences, users))
                self.assertIsNone(self.db.get_user_by_extension("17")["absence_user_id"])

    def test_claimed_account_is_preserved(self):
        self.db.upsert_user(email=NEW, absence_user_id="claimed", threecx_user_id=74, extension="18")
        self.refresh([absence("claimed", NEW)], [threecx(), threecx(74, NEW, "18")])
        self.assertIsNone(self.db.get_user_by_extension("17")["absence_user_id"])
        self.assertEqual(self.db.get_user_by_extension("18")["absence_user_id"], "claimed")

    def test_rejects_duplicates_and_empty_lists_without_writes(self):
        cases = [
            ([], [threecx()]),
            ([absence("a", NEW)], []),
            ([absence("a", NEW), absence("b", NEW.upper())], [threecx()]),
            ([absence("a", NEW)], [threecx(), threecx(74)]),
            ([absence("a", NEW), absence("a", OLD)], [threecx()]),
        ]
        for absences, users in cases:
            with self.subTest(absences=absences, users=users):
                self.refresh(absences, users, expected=1)
                self.assertEqual(self.db.list_active_users(), [])

    def test_transaction_rolls_back_transfer_after_failure(self):
        self.db.upsert_user(email=OLD, absence_user_id="obsolete", threecx_user_id=73, extension="17")
        self.db.upsert_user(email=NEW, absence_user_id="current")
        original = DB.upsert_user

        def fail_after_write(db, **kwargs):
            original(db, **kwargs)
            raise RuntimeError("simulated failure after transferring the ID")

        with patch.object(DB, "upsert_user", fail_after_write):
            self.refresh([absence("current", NEW)], [threecx()], expected=1)
        self.assertEqual(self.db.get_user_by_email(OLD)["absence_user_id"], "obsolete")
        self.assertEqual(self.db.get_user_by_email(NEW)["absence_user_id"], "current")

    def test_matching_boundaries(self):
        self.assertTrue(sync.double_surname_match(OLD, NEW))
        self.assertTrue(sync.double_surname_match(NEW, OLD))
        for other in (
            "caroline.simonis@example.com", "christine.simonis@example.net",
            "christine.simo@example.com", "christine.simonis-moser@example.com",
            "christine.simonis2@example.com",
        ):
            self.assertFalse(sync.double_surname_match(OLD, other), other)

    def test_paginated_absence_response_with_total_count(self):
        client = sync.AbsenceClient("https://example.com", "test", "test")
        pages = [
            {"data": [absence("a", OLD), absence("b", NEW)], "count": 3},
            {"data": [absence("c", "other@example.com")], "count": 3},
        ]
        with patch.object(client, "post_json", side_effect=pages) as post:
            self.assertEqual(len(client.list_users(limit=2)), 3)
            self.assertEqual(post.call_count, 2)

    def test_malformed_user_responses_raise(self):
        client = sync.AbsenceClient("https://example.com", "test", "test")
        with patch.object(client, "post_json", return_value={"error": "invalid"}):
            with self.assertRaises(ValueError):
                client.list_users()
        client = sync.ThreeCXClient("example.com", "test", "test")
        with patch.object(client, "xapi_get", return_value={}):
            with self.assertRaises(ValueError):
                client.list_users("test")


if __name__ == "__main__":
    unittest.main()
