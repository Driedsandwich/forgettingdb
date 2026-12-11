"""Exercise the lifecycle against real SQLite databases."""

import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from forgettingdb import FadeStore
from forgettingdb.periods import timestamp
from forgettingdb.store import Notice

EXAMPLE = Path(__file__).resolve().parents[1] / "examples" / "policy.toml"
STREET = "89 A distinct long street marker, apartment 12345"
BIRTH = "1987-04-22"
BASE_COLUMNS = "member_id TEXT PRIMARY KEY, street TEXT, city TEXT, pincode TEXT, state TEXT, "
BASE_COLUMNS += "birth_date TEXT, spend_inr INTEGER, legal_hold INTEGER"
EXEMPT_COLUMNS = ", account_login_id TEXT, wallet_token_balance INTEGER"


def at(year: int, month: int = 5, day: int = 13) -> datetime:
    return datetime(year, month, day, tzinfo=UTC)


class SQLiteFixture(unittest.TestCase):
    def setUp(self) -> None:
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.db = folder / "app.db"
        self.policy = folder / "policy.toml"
        self.policy.write_text(EXAMPLE.read_text(encoding="utf-8"), encoding="utf-8")
        self.now = at(2027)
        self.create_table()

    def create_table(self, *, exempt: bool = True) -> None:
        columns = BASE_COLUMNS + (EXEMPT_COLUMNS if exempt else "")
        self.query("DROP TABLE IF EXISTS members")
        self.query(f"CREATE TABLE members ({columns})")

    def query(self, sql: str, params: tuple[object, ...] = ()) -> list[tuple[Any, ...]]:
        with closing(sqlite3.connect(self.db)) as connection, connection:
            return connection.execute(sql, params).fetchall()

    def add(self, sid: str = "M1", *, hold: int = 0, exempt: bool = True,
            street: str | None = STREET) -> None:
        row = (sid, street, "Bhubaneswar", "751001", "Odisha", BIRTH, 2959, hold)
        if exempt:
            row += ("login-1", 17)
        placeholders = ", ".join("?" for _ in row)
        self.query(f"INSERT INTO members VALUES ({placeholders})", row)

    def open_store(self, on_notice: Notice | None = None, *, read_only: bool = False) -> FadeStore:
        return self.enterContext(FadeStore.open(self.db, self.policy, clock=lambda: self.now,
                                                on_notice=on_notice, read_only=read_only))

    def row(self, sid: str = "M1") -> tuple[Any, ...]:
        return self.query("SELECT * FROM members WHERE member_id = ?", (sid,))[0]

    def events(self) -> list[str]:
        return [row[0] for row in self.query("SELECT event FROM _fade_log ORDER BY id")]

class LifecycleTests(SQLiteFixture):
    def test_stage_boundaries_with_untouched_and_precommencement_subjects(self) -> None:
        self.add()
        self.add("M2")
        store = self.open_store()
        self.now = at(2027, 5, 12)
        store.touch("M2", "login")
        self.assertEqual(store.status("M2")["anchor"], at(2027))
        self.assertEqual(store.status("M1")["anchor"], at(2027))
        self.assertEqual(store.sweep(at(2027, 5, 12))["faded"], 0)
        self.assertEqual(store.sweep(at(2027))["faded"], 0)
        self.assertEqual(store.sweep(at(2028, 5, 12))["faded"], 0)
        self.assertEqual(self.row()[1], STREET)
        self.assertEqual(store.sweep(at(2028))["faded"], 6)
        self.assertEqual(self.row()[1:7], (None, "Bhubaneswar", "751001", "Odisha", "1987", 2000))
        self.assertEqual(store.sweep(at(2029) - timedelta(microseconds=1))["faded"], 0)
        self.assertEqual(store.sweep(at(2029))["faded"], 2)
        self.assertEqual(self.row()[1:5], (None, None, None, "Odisha"))

    def test_rights_and_use_anchor_is_latest(self) -> None:
        self.add()
        store = self.open_store()
        self.now = at(2027, 6)
        store.touch("M1", "login")
        self.now = at(2027, 7)
        store.touch("M1", "rights")
        status = store.status("M1")
        self.assertEqual(status["anchor"], at(2027, 7))
        self.assertEqual(status["last_approach_at"], at(2027, 6))
        self.assertEqual(status["last_rights_at"], at(2027, 7))
        self.now = at(2027, 8)
        store.touch("M1")
        self.assertEqual(store.status("M1")["anchor"], at(2027, 8))
        self.assertEqual(store.sweep(at(2028, 8) - timedelta(days=1))["faded"], 0)
        self.assertEqual(store.sweep(at(2028, 8))["faded"], 3)

    def test_all_stages_apply_in_order_and_never_reverse(self) -> None:
        policy = self.policy.read_text(encoding="utf-8").replace("[erase]", """
[[fields.birth_date]]
after = "2y"
action = "truncate_date"
to = "decade"

[[fields.spend_inr]]
after = "2y"
action = "bucket"
width = 2000

[[fields.state]]
after = "1y"
action = "keep_prefix"
n = 4

[[fields.state]]
after = "2y"
action = "keep_prefix"
n = 2

[erase]""")
        self.policy.write_text(policy, encoding="utf-8")
        self.add()
        self.query("UPDATE members SET spend_inr = -1001")
        store = self.open_store()
        self.assertEqual(store.sweep(at(2029))["faded"], 8)
        after = self.row()
        self.assertEqual(after[1:7], (None, None, None, "Od", "1980s", -2000))
        self.assertEqual(store.sweep(at(2028))["faded"], 0)
        self.assertEqual(store.sweep(at(2027))["faded"], 0)
        self.assertEqual(self.row(), after)
        levels = self.query("SELECT level FROM _fade_state")
        self.assertEqual(levels, [(2,), (2,), (2,), (2,)])
        self.assertEqual(self.query("SELECT from_level, to_level, rule_ref FROM _fade_log WHERE field = 'address' ORDER BY id"),
                         [(0, 1, "fields.address[0]"), (1, 2, "fields.address[1]")])

    def test_same_time_sweep_keeps_state_and_internal_work_keeps_processing_clock(self) -> None:
        self.add()
        self.add("M2")
        store = self.open_store()
        store.touch("M1")
        self.assertEqual(store.sweep(at(2028))["faded"], 6)
        snapshot = self.query("SELECT * FROM _fade_log ORDER BY id")
        repeat = store.sweep(at(2028))
        self.assertEqual(repeat["faded"], 0)
        self.assertEqual(repeat, store.sweep(at(2028)))
        self.assertEqual(self.query("SELECT * FROM _fade_log ORDER BY id"), snapshot)
        self.assertEqual(store.sweep(at(2030))["notices_sent"], 2)
        self.assertEqual(store.sweep(at(2030) + timedelta(hours=48))["erased"], 2)
        self.assertEqual(self.query("SELECT subject_id, last_processed_at FROM _fade_subjects ORDER BY subject_id"),
                         [("M1", timestamp(at(2027))), ("M2", None)])

    def test_recent_processing_blocks_fades_at_the_calendar_boundary(self) -> None:
        self.add()
        store = self.open_store()
        self.now = at(2028, 2, 29)
        store.processed("M1")
        self.assertEqual(store.status("M1")["anchor"], at(2027))
        self.assertTrue(store.status("M1")["blocked_by_min_retention"])
        ready = at(2029, 2, 28)
        self.assertEqual(store.sweep(ready - timedelta(microseconds=1))["skipped_min_retention"], 1)
        self.assertEqual(self.row()[1], STREET)
        self.assertEqual(store.sweep(ready)["faded"], 3)
        self.assertEqual(self.row()[1:3], (None, "Bhubaneswar"))

    def test_recent_processing_blocks_notice_and_erasure(self) -> None:
        self.add()
        self.add("M2")
        store = self.open_store()
        self.assertEqual(store.sweep(at(2030) - timedelta(days=2))["notices_sent"], 2)
        self.now = at(2030) - timedelta(days=1)
        store.processed("M1")
        self.add("M3")
        store.processed("M3")
        report = store.sweep(at(2030))
        self.assertEqual(report["skipped_min_retention"], 2)
        self.assertEqual(report["erased"], 1)
        self.assertEqual(report["notices_sent"], 0)
        self.assertEqual(self.row()[1], STREET)
        self.assertEqual(self.row("M3")[1], STREET)
        ready = at(2031) - timedelta(days=1)
        report = store.sweep(ready - timedelta(microseconds=1))
        self.assertEqual(report["skipped_min_retention"], 2)
        report = store.sweep(ready)
        self.assertEqual(report["erased"], 1)
        self.assertEqual(report["notices_sent"], 1)
        self.assertEqual(report["faded"], 0)

    def test_notice_once_then_touch_cancels_and_starts_a_new_cycle(self) -> None:
        self.add()
        calls: list[tuple[object, datetime]] = []

        def send(sid: object, erase_at: datetime) -> bool:
            calls.append((sid, erase_at))
            return True

        store = self.open_store(send)
        first_notice = at(2030) - timedelta(hours=48)
        self.assertEqual(store.sweep(first_notice - timedelta(microseconds=1))["notices_sent"], 0)
        self.assertEqual(store.sweep(first_notice)["notices_sent"], 1)
        self.assertEqual(store.sweep(first_notice)["notices_sent"], 0)
        self.assertEqual(store.sweep(first_notice + timedelta(hours=1))["notices_sent"], 0)
        self.now = first_notice + timedelta(hours=2)
        store.touch("M1", "rights")
        status = store.status("M1")
        self.assertIsNone(status["notice_status"])
        self.assertIsNone(status["notice_sent_at"])
        self.assertEqual(self.events()[-2:], ["notice_sent", "notice_cancelled"])
        self.assertEqual(store.sweep(at(2030))["erased"], 0)
        next_erase = self.now.replace(year=2033)
        self.assertEqual(store.sweep(next_erase - timedelta(hours=48))["notices_sent"], 1)
        self.assertEqual(calls, [("M1", at(2030)), ("M1", next_erase)])

    def test_late_sweep_bypasses_fades_and_waits_the_full_notice_period(self) -> None:
        self.add()
        store = self.open_store()
        late = at(2030, 6)
        first = store.sweep(late)
        self.assertEqual(first["notices_sent"], 1)
        self.assertEqual(first["faded"], 0)
        self.assertEqual(first["erased"], 0)
        self.assertEqual(self.row()[1], STREET)
        self.assertEqual(store.sweep(late + timedelta(hours=47, minutes=59))["erased"], 0)
        done = late + timedelta(hours=48)
        self.assertEqual(store.sweep(done)["erased"], 1)
        self.assertEqual(store.sweep(done)["erased"], 0)
        self.assertEqual(self.events(), ["notice_sent", "erase_blank"])

    def test_failed_and_raising_notices_retry_until_success(self) -> None:
        self.add()
        responses = iter((False, RuntimeError("Provider offline"), True))

        def send(_sid: object, _erase_at: datetime) -> bool:
            response = next(responses)
            if isinstance(response, Exception):
                raise response
            return response

        store = self.open_store(send)
        for day in (13, 15):
            report = store.sweep(at(2030, 5, day))
            self.assertEqual(report["notices_failed"], 1)
            self.assertEqual(report["erased"], 0)
            self.assertEqual(store.status("M1")["notice_status"], "failed")
            self.assertIsNone(store.status("M1")["notice_sent_at"])
        self.assertEqual(store.sweep(at(2030, 5, 16))["notices_sent"], 1)
        self.assertEqual(store.sweep(at(2030, 5, 17))["erased"], 0)
        self.assertEqual(store.sweep(at(2030, 5, 18))["erased"], 1)
        self.assertEqual(self.events(), ["notice_failed", "notice_failed", "notice_sent", "erase_blank"])

    def test_erasure_blanks_only_unprotected_columns_and_respects_legal_hold(self) -> None:
        self.add()
        self.add("M2", hold=1)
        held = self.row("M2")
        store = self.open_store()
        first = store.sweep(at(2029))
        self.assertEqual(first["skipped_legal_hold"], 1)
        self.assertEqual(first["faded"], 4)
        self.assertEqual(store.sweep(at(2030) - timedelta(days=2))["notices_sent"], 1)
        report = store.sweep(at(2030))
        self.assertEqual(report["skipped_legal_hold"], 1)
        self.assertEqual(report["erased"], 1)
        self.assertEqual(self.row(), ("M1", None, None, None, None, None, None, 0, "login-1", 17))
        self.assertEqual(self.row("M2"), held)
        self.assertTrue(store.status("M2")["legal_hold"])
        store.touch("M1")
        store.processed("M1")
        self.assertIsNone(store.status("M1")["last_processed_at"])
        self.assertIsNotNone(store.status("M1")["erased_at"])

    def test_erasure_deletes_row_when_configured_exempt_columns_are_absent(self) -> None:
        self.create_table(exempt=False)
        policy = self.policy.read_text(encoding="utf-8").replace('"member_id", ', "")
        self.policy.write_text(policy, encoding="utf-8")
        self.add(exempt=False)
        store = self.open_store()
        self.assertEqual(store.sweep(at(2030) - timedelta(days=2))["notices_sent"], 1)
        self.assertEqual(store.sweep(at(2030))["erased"], 1)
        self.assertEqual(self.query("SELECT * FROM members"), [])
        self.assertEqual(store.status("M1")["erased_at"], at(2030))
        self.assertEqual(self.events(), ["notice_sent", "erase"])

    def test_log_contains_no_prior_values_and_expires_after_calendar_retention(self) -> None:
        self.add()
        store = self.open_store()

        def count_matches(table: str, probe: str) -> int:
            columns = [row[1] for row in self.query(f"PRAGMA table_info({table})")]
            checks = " OR ".join(f'instr(CAST("{name}" AS TEXT), ?) > 0' for name in columns)
            return self.query(f"SELECT COUNT(*) FROM {table} WHERE {checks}", (probe,) * len(columns))[0][0]

        for probe in (STREET, BIRTH):
            self.assertEqual(count_matches("members", probe), 1, "The positive control must find the original value")
        changed = at(2028, 5, 15)
        self.assertEqual(store.sweep(changed)["faded"], 3)
        for probe in (STREET, BIRTH):
            self.assertEqual(count_matches("_fade_log", probe), 0)
        boundary = changed.replace(year=2029)
        self.assertEqual(store.sweep(boundary)["log_purged"], 0)
        self.assertEqual(store.sweep(boundary + timedelta(microseconds=1))["log_purged"], 3)
        self.assertEqual(self.events(), ["fade"])

    def test_log_retention_clamps_leap_day_and_keeps_the_exact_boundary(self) -> None:
        store = self.open_store()
        recorded = at(2028, 2, 29).replace(hour=10)
        self.query("INSERT INTO _fade_log (subject_id, event, rule_ref, at) VALUES (?, 'fade', ?, ?)",
                   ("M1", "fields.address[0]", timestamp(recorded)))
        boundary = at(2029, 2, 28).replace(hour=10)
        self.assertEqual(store.sweep(boundary)["log_purged"], 0)
        self.assertEqual(store.sweep(boundary + timedelta(microseconds=1))["log_purged"], 1)

    def test_sweep_rolls_back_work_on_constraint_failure(self) -> None:
        self.add()
        before = self.row()
        self.query("CREATE TRIGGER abort_birth BEFORE UPDATE OF birth_date ON members "
                   "BEGIN SELECT RAISE(ABORT, 'blocked'); END")
        store = self.open_store()
        with self.assertRaises(sqlite3.IntegrityError):
            store.sweep(at(2028))
        self.assertEqual(self.row(), before)
        for table in ("_fade_subjects", "_fade_state", "_fade_log"):
            self.assertEqual(self.query(f"SELECT * FROM {table}"), [])
        self.query("DROP TRIGGER abort_birth")
        self.assertEqual(store.sweep(at(2028))["faded"], 3)

    def test_read_only_views_include_untracked_subjects_and_preserve_database(self) -> None:
        self.add()
        self.add("M2", hold=1, street=None)
        disk = self.db.read_bytes()
        self.now = at(2028, 5, 12)
        read_store = self.open_store(read_only=True)
        self.assertEqual(read_store.status("M1")["fields"]["address"], {"level": 0, "next_at": at(2028)})
        self.assertEqual(read_store.exposure()["address"], {"detailed_count": 1, "levels": {0: 2, 1: 0, 2: 0}})
        steps = read_store.preview(1)
        self.assertEqual([(entry["subject_id"], entry["at"]) for entry in steps], [("M1", at(2028))] * 3)
        self.assertEqual(self.db.read_bytes(), disk)
        self.assertEqual(self.query("SELECT name FROM sqlite_schema WHERE name LIKE '_fade_%'"), [])
        read_store.close()
        calls = []

        def send(sid: object, erase_at: datetime) -> bool:
            calls.append((sid, erase_at))
            return True

        store = self.open_store(send)
        self.assertEqual(store.sweep(at(2028))["faded"], 3)
        self.assertEqual(store.exposure()["address"], {"detailed_count": 0, "levels": {0: 1, 1: 1, 2: 0}})
        late = at(2030) + timedelta(days=2)
        projected = store.preview(2, late)
        self.assertEqual([(entry["event"], entry["at"]) for entry in projected],
                         [("notice", late), ("erase_blank", late + timedelta(days=2))])
        self.assertEqual(calls, [])
        self.assertEqual(store.sweep(late)["notices_sent"], 1)
        self.assertEqual([entry["event"] for entry in store.preview(2, late)], ["erase_blank"])
        self.assertEqual(len(calls), 1)
