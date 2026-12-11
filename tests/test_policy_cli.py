"""Validate policies, calendar arithmetic, and the command line contract."""

import json
import subprocess
import sys
import unittest
from datetime import UTC, datetime

from forgettingdb import FadeStore, PolicyError, load_policy
from forgettingdb.periods import add_months, as_utc, parse_period
from test_lifecycle import SQLiteFixture, at


class CalendarTests(unittest.TestCase):
    def test_calendar_addition_and_month_comparison(self) -> None:
        self.assertEqual(add_months(at(2028, 2, 29), parse_period("1y")), at(2029, 2, 28))
        self.assertEqual(add_months(at(2027, 1, 31), parse_period("1m")), at(2027, 2, 28))
        self.assertEqual(add_months(at(2028, 1, 31), parse_period("1m")), at(2028, 2, 29))
        self.assertEqual(parse_period("2y"), parse_period("24m"))
        self.assertEqual(add_months(at(2028, 12, 31).replace(hour=6), 1), at(2029, 1, 31).replace(hour=6))

    def test_rejects_days_bad_periods_and_naive_timestamps(self) -> None:
        for value in ("365d", "24h", "1y2m", "-1y", "1.5y", 12):
            with self.subTest(value=value), self.assertRaises(ValueError):
                parse_period(value)
        with self.assertRaisesRegex(ValueError, "timezone-aware"):
            as_utc(datetime(2027, 5, 13))
        self.assertEqual(as_utc(datetime.fromisoformat("2027-05-13T03:00:00+03:00")), at(2027))


class PolicyAndCliTests(SQLiteFixture):
    def test_rejects_invalid_policy_periods_with_the_context(self) -> None:
        template = self.policy.read_text(encoding="utf-8")
        cases = (
            ('min_retention = "1y"', 'min_retention = "11m"', r'min_retention.*Rule 8\(3\)'),
            ('log_retention = "1y"', 'log_retention = "11m"', r'log_retention.*Rule 8\(3\)'),
            ('min_retention = "1y"', 'min_retention = "13m"', r'fields.address\[0\].after.*Rule 8\(3\)'),
            ('after = "3y"', 'after = "11m"', r'erase.after.*Rule 8\(3\)'),
            ('after = "3y"', 'after = "24m"', "erase.after must be longer"),
            ('after = "2y"', 'after = "12m"', "increase strictly"),
            ('after = "2y"', 'after = "730d"', "calendar period"),
            ('notice_hours = 48', 'notice_hours = 47', "at least 48"),
        )
        for before, after, reason in cases:
            with self.subTest(replacement=after):
                self.policy.write_text(template.replace(before, after), encoding="utf-8")
                with self.assertRaisesRegex(PolicyError, reason):
                    load_policy(self.policy)

    def test_rejects_increasing_detail_or_mixed_actions(self) -> None:
        template = self.policy.read_text(encoding="utf-8")
        for field, action, args, reason in (
            ("address", "drop_columns", 'columns = ["Street"]', "earlier stage"),
            ("birth_date", "truncate_date", 'to = "month"', "reduce detail"),
            ("spend_inr", "bucket", "width = 500", "larger multiple"),
            ("spend_inr", "bucket", "width = 1500", "larger multiple"),
            ("birth_date", "keep_prefix", "n = 8", "must match"),
        ):
            with self.subTest(field=field, action=action, args=args):
                stage = f'[[fields.{field}]]\nafter = "30m"\naction = "{action}"\n{args}\n\n'
                self.policy.write_text(template.replace("[erase]", stage + "[erase]"), encoding="utf-8")
                with self.assertRaisesRegex(PolicyError, reason):
                    load_policy(self.policy)
        stages = '''[[fields.state]]
        after = "1y"
        action = "keep_prefix"
        n = 3
        [[fields.state]]
        after = "2y"
        action = "keep_prefix"
        n = 4

        '''
        self.policy.write_text(template.replace("[erase]", stages + "[erase]"), encoding="utf-8")
        with self.assertRaisesRegex(PolicyError, "fewer characters"):
            load_policy(self.policy)

    def test_required_schema_objects_are_checked_when_opening(self) -> None:
        template = self.policy.read_text(encoding="utf-8")
        for name in ("members", "member_id", "street", "birth_date", "legal_hold"):
            with self.subTest(name=name):
                altered = template.replace(f'"{name}"', '"absent"').replace(f"fields.{name}", "fields.absent")
                self.policy.write_text(altered, encoding="utf-8")
                load_policy(self.policy)
                with self.assertRaisesRegex(PolicyError, "absent"):
                    FadeStore.open(self.db, self.policy)
        self.policy.write_text(template, encoding="utf-8")
        with FadeStore.open(self.db, self.policy) as store:
            self.assertTrue(store.secure_delete_enabled)
            self.assertEqual(store.journal_mode, "delete")

    def test_quoted_table_and_columns_and_integer_subject_id(self) -> None:
        self.query('CREATE TABLE "order" ("line item" INTEGER PRIMARY KEY, "text" TEXT)')
        self.query('INSERT INTO "order" VALUES (42, \'Private value\')')
        self.policy.write_text('''[policy]
        table = "order"
        subject_key = "line item"
        commencement = "2027-05-13"
        min_retention = "12m"
        log_retention = "1y"
        [[fields.text]]
        after = "1y"
        action = "keep_prefix"
        n = 1
        [erase]
        after = "3y"
        notice_hours = 48
        exempt_columns = []
        ''', encoding="utf-8")
        code, status = self.command("status", *self.common(), "--subject", "42")
        self.assertEqual(code, 0)
        self.assertEqual(status["subject_id"], 42)
        with FadeStore.open(self.db, self.policy, lambda: at(2027)) as store:
            store.touch(42)
            self.assertEqual(store.sweep(at(2028))["faded"], 1)
            self.assertEqual(self.query('SELECT text FROM "order"'), [("P",)])
            store.sweep(at(2030, 5, 11))
            self.assertEqual(store.sweep(at(2030))["erased"], 1)
        code, status = self.command("status", *self.common(), "--subject", "42")
        self.assertEqual(code, 0)
        self.assertIsNotNone(status["erased_at"])

    def test_date_progression_with_sqlite_numeric_affinity(self) -> None:
        self.query("CREATE TABLE profiles (id INTEGER PRIMARY KEY, birth_date DATE)")
        self.query("INSERT INTO profiles VALUES (1, '1987-04-22')")
        self.policy.write_text('''[policy]
        table = "profiles"
        subject_key = "id"
        commencement = "2027-05-13"
        min_retention = "1y"
        log_retention = "1y"
        [[fields.birth_date]]
        after = "1y"
        action = "truncate_date"
        to = "month"
        [[fields.birth_date]]
        after = "18m"
        action = "truncate_date"
        to = "year"
        [[fields.birth_date]]
        after = "2y"
        action = "truncate_date"
        to = "decade"
        [erase]
        after = "3y"
        notice_hours = 48
        ''', encoding="utf-8")
        with FadeStore.open(self.db, self.policy) as store:
            for when, expected in ((at(2028), "1987-04"), (at(2028, 11), 1987), (at(2029), "1980s")):
                self.assertEqual(store.sweep(when)["faded"], 1)
                self.assertEqual(self.query("SELECT birth_date FROM profiles"), [(expected,)])

    def command(self, *args: str) -> tuple[int, object]:
        result = subprocess.run([sys.executable, "-m", "forgettingdb", *args, "--json"],
                                capture_output=True, text=True, check=False)
        self.assertEqual(result.stderr, "")
        self.assertEqual(len(result.stdout.splitlines()), 1)
        return result.returncode, json.loads(result.stdout)

    def common(self) -> tuple[str, ...]:
        return "--db", str(self.db), "--policy", str(self.policy)

    def test_cli_actions_and_describe(self) -> None:
        self.add()
        code, manifest = self.command("describe")
        self.assertEqual(code, 0)
        commands = {entry["name"]: entry for entry in manifest["commands"]}
        self.assertEqual(set(commands), {"sweep", "status", "preview", "exposure", "check-policy", "demo", "describe"})
        self.assertEqual(set(manifest["exit_codes"]), {"0", "1", "2"})
        self.assertEqual(set(commands["sweep"]["notice_output_schema"]["required"]), {"subject_id", "erase_at"})
        self.assertEqual(self.command("check-policy", "--policy", str(self.policy)), (0, {"valid": True}))
        code, projection = self.command("preview", *self.common(), "--days", "0")
        self.assertEqual(code, 0)
        self.assertIsInstance(projection, list)
        code, report = self.command("exposure", *self.common())
        self.assertEqual(code, 0)
        self.assertEqual(report["address"]["detailed_count"], 1)
        out = self.policy.with_name("notices.jsonl")
        out.write_text('{"existing": true}\n', encoding="utf-8")
        for count in (1, 0):
            code, result = self.command("sweep", *self.common(), "--now", "2030-05-13T00:00:00Z",
                                        "--notice-out", str(out))
            self.assertEqual(code, 0)
            self.assertEqual(result["notices_sent"], count)
            self.assertEqual(result["now"], "2030-05-13T00:00:00+00:00")
        lines = out.read_text(encoding="utf-8").splitlines()
        self.assertEqual([json.loads(line) for line in lines], [{"existing": True},
                         {"subject_id": "M1", "erase_at": "2030-05-13T00:00:00+00:00"}])
        code, status = self.command("status", *self.common(), "--subject", "M1")
        self.assertEqual((code, status["notice_status"]), (0, "sent"))

    def test_cli_errors_are_single_json_with_the_documented_exit_status(self) -> None:
        for args, expected in ((["preview", *self.common(), "--days", "-1"], 2),
                               (["sweep", *self.common(), "--now", "2030-01-01"], 2),
                               (["status", *self.common()], 2),
                               (["status", *self.common(), "--subject", "missing"], 1)):
            with self.subTest(args=args):
                code, result = self.command(*args)
                self.assertEqual(code, expected)
                self.assertEqual(result["exit_code"], expected)
                self.assertTrue(result["error"])
        self.policy.write_text("[bad", encoding="utf-8")
        code, result = self.command("check-policy", "--policy", str(self.policy))
        self.assertEqual(code, 2)
        self.assertIn("Invalid TOML", result["error"])
