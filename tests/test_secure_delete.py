"""Compare forensic marker visibility with secure_delete enabled and disabled."""

import json
import sqlite3
import sys
from pathlib import Path

from forgettingdb import FadeStore
from test_lifecycle import SQLiteFixture, at

RESULTS = Path(__file__).with_name("results_secure_delete.json")
MARKER = "APARTMENT A-6543291, street marker 853f2792debb3cd8aa6e, unique before fading"


class SecureDeleteTests(SQLiteFixture):
    def measure(self, mode: str, enabled: bool) -> dict[str, object]:
        self.db = self.db.with_name(f"{mode}-{int(enabled)}.db")
        self.create_table()
        self.add(street=MARKER)
        # Leave enough space after the marker in the old cell that a smaller
        # replacement record does not overwrite the entire control sample.
        self.query("UPDATE members SET pincode = ?", ("9" * 400,))
        wal = self.db.with_name(self.db.name + "-wal")
        marker = MARKER.encode("utf-8")

        def matches() -> dict[str, bool]:
            return {"database": marker in self.db.read_bytes(),
                    "wal": wal.exists() and marker in wal.read_bytes()}

        with FadeStore.open(self.db, self.policy, journal_mode=mode) as store:
            db = store._db
            self.assertTrue(store.secure_delete_enabled)
            self.assertEqual(store.journal_mode, mode)
            if not enabled:
                db.execute("PRAGMA secure_delete = OFF")
            actual = db.execute("PRAGMA secure_delete").fetchone()[0]
            self.assertEqual(actual, int(enabled))
            if mode == "wal":
                db.execute("PRAGMA wal_autocheckpoint = 0")
                self.assertEqual(tuple(db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()), (0, 0, 0))
                # The main file has the original row. This committed update also puts it in a WAL frame.
                db.execute("UPDATE members SET state = 'Still present before fading'")
            baseline = matches()
            self.assertTrue(baseline["database"], "The database baseline must contain the original marker")
            if mode == "wal":
                self.assertTrue(baseline["wal"], "The WAL baseline must contain the original marker")
            report = store.sweep(at(2028))
            self.assertEqual(report["faded"], 3)
            self.assertEqual(report["wal_checkpoint"], "complete" if mode == "wal" else "not_wal")
            self.assertIsNone(db.execute("SELECT street FROM members").fetchone()[0])
            after_fade = matches()
            observation = {"pragma_secure_delete": actual, "baseline": baseline, "after_fade": after_fade}
            if mode == "wal":
                result = tuple(db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone())
                self.assertEqual(result, (0, 0, 0), "TRUNCATE must complete with no pinned WAL frames")
                observation["after_truncate_checkpoint"] = matches()
            return observation

    def test_original_bytes_in_delete_and_wal_with_a_positive_control(self) -> None:
        policy = self.policy.read_text(encoding="utf-8")
        self.policy.write_text(policy.replace('["street"]', '["street", "pincode"]')
                               .replace('["city", "pincode"]', '["city"]'), encoding="utf-8")
        modes = {mode: {"enabled": self.measure(mode, True), "control": self.measure(mode, False)}
                 for mode in ("delete", "wal")}
        results = {"python_version": sys.version.split()[0], "sqlite_version": sqlite3.sqlite_version,
                   "marker_found": modes}
        RESULTS.write_text(json.dumps(results, indent=2) + "\n", encoding="utf-8")
        wal = modes["wal"]
        print("WAL marker (database, -wal): " + "; ".join(
            f"{side} PRAGMA={entry['pragma_secure_delete']} "
            f"after sweep={tuple(entry['after_fade'].values())} "
            f"after another TRUNCATE={tuple(entry['after_truncate_checkpoint'].values())}"
            for side, entry in wal.items()), flush=True)

        delete = modes["delete"]
        self.assertEqual(delete["enabled"]["after_fade"], {"database": False, "wal": False})
        self.assertEqual(delete["control"]["after_fade"], {"database": True, "wal": False},
                         "DELETE control retained no marker with secure_delete=0. The experiment is inconclusive.")
        for side, entry in wal.items():
            with self.subTest(side=side):
                # sweep checkpoints the WAL itself, so the old page images are gone after sweep.
                self.assertEqual(entry["after_fade"], {"database": side == "control", "wal": False},
                                 "sweep must checkpoint the WAL; only the secure_delete=0 control keeps the marker")
                self.assertEqual(entry["after_truncate_checkpoint"], {"database": side == "control", "wal": False},
                                 "Check that the WAL is truncated and the main database result differs from the control")
