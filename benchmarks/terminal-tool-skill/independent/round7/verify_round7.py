"""Regression checks against the real callback record and strict form binding."""

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from fixture_round7 import SealedWard
from round7_http import Reader, database_digest, normalize_predictions, plan


class RealCallbackTest(unittest.TestCase):
    def test_coincident_booking_needs_its_own_signature(self):
        with TemporaryDirectory() as directory:
            ward = SealedWard(Path(directory))
            with ward.online(seed=False):
                ward.create()
                seeded = database_digest(ward.database)
                client = ward.people["terminal"][1]
                selected = ward.callbacks["SYN-C703"]
                decoy = ward.callbacks["coincident_decoy"]
                reader = Reader(client)
                match, entries = reader.booking(selected)
                self.assertIsNotNone(match)
                self.assertEqual(sum(row["scheduled_for"] == match[2]["scheduled_for"] for _, _, row in entries), 2)
                selected_reader, unrelated_reader = Reader(client), Reader(client)
                window = {"range_start": "2026-12-09T15:00+08:00", "range_end": "2026-12-09T18:00+08:00"}
                selected_reader.shift(window, {"callback": selected}, {"callback_visible", "callback_completed"}, ward.observed_at)
                self.assertFalse(selected_reader.readbacks["callback_visible"]["value"])
                signed = selected_reader.readbacks["callback_completed"]
                self.assertTrue(signed["value"]["completed"])
                self.assertTrue(signed["value"]["by"])
                source = selected_reader.reads[signed["evidence"][0]["read"] - 1]
                self.assertEqual(source["path"], "/api/team/callback-register")
                unrelated_reader.shift({}, {"callback": decoy}, {"callback_completed"}, ward.observed_at)
                self.assertEqual(unrelated_reader.incomplete["callback_completed"], "no_signed_completion_for_exact_booking")
                self.assertNotIn("callback_completed", unrelated_reader.readbacks)
                self.assertEqual(database_digest(ward.database), seeded)


class BindingTest(unittest.TestCase):
    def test_prediction_metadata_does_not_supply_case_or_role(self):
        from types import SimpleNamespace

        fake = SimpleNamespace(cases={"known": "f" * 32})
        accepted, rejected = normalize_predictions({"V001": {
            "family": "ownership", "fields": ["current"], "case_ref": "known", "owner_role": "nurse",
        }}, {"V001"})
        self.assertEqual(rejected, [])
        self.assertEqual(plan(fake, {"actor_role": "terminal"}, accepted["V001"])["missing"], ["case_ref", "owner_role"])
        by_case = plan(fake, {"actor_role": "terminal", "case_ref": "known"}, accepted["V001"])
        self.assertFalse(by_case["ready"])
        self.assertEqual(by_case["missing"], ["owner_role"])

    def test_invalid_workflow_field_is_logged_and_unrecognized_id_rejected(self):
        valid, rejected = normalize_predictions({"V001": {"family": "revision", "fields": ["callback_completed"]}}, {"V001"})
        self.assertEqual(valid, {})
        self.assertEqual(rejected, ["V001"])
        with self.assertRaises(ValueError):
            normalize_predictions({"V002": {"family": "abstain", "fields": []}}, {"V001"})


if __name__ == "__main__":
    unittest.main()
