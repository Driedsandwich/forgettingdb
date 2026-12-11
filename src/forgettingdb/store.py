"""Run the forgetting lifecycle alongside an existing SQLite table."""

import re
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from fractions import Fraction
from pathlib import Path
from typing import NotRequired, Self, TypedDict

from .periods import add_months, as_utc, read_timestamp, timestamp
from .policy import DATE_PRECISION, Policy, PolicyError, Stage, load_policy, sqlite_name

SubjectId = str | int
Clock = Callable[[], datetime]
Notice = Callable[[SubjectId, datetime], bool]

_SCHEMA = {
    "_fade_subjects": """(
        subject_id PRIMARY KEY NOT NULL,
        last_approach_at TEXT, last_rights_at TEXT, last_processed_at TEXT,
        notice_sent_at TEXT, notice_status TEXT CHECK (notice_status IN ('sent', 'failed')),
        erased_at TEXT
    )""",
    "_fade_state": """(
        subject_id NOT NULL, field TEXT NOT NULL, level INTEGER NOT NULL CHECK (level >= 0),
        PRIMARY KEY (subject_id, field)
    )""",
    "_fade_log": """(
        id INTEGER PRIMARY KEY, subject_id NOT NULL, event TEXT NOT NULL, field TEXT,
        from_level INTEGER, to_level INTEGER, rule_ref TEXT NOT NULL, at TEXT NOT NULL
    )""",
}


class SweepReport(TypedDict):
    faded: int
    notices_sent: int
    notices_failed: int
    erased: int
    skipped_legal_hold: int
    skipped_min_retention: int
    log_purged: int
    now: datetime
    wal_checkpoint: str


class PreviewEvent(TypedDict):
    subject_id: SubjectId
    event: str
    rule_ref: str
    at: datetime
    field: NotRequired[str]
    from_level: NotRequired[int]
    to_level: NotRequired[int]


@dataclass(frozen=True, slots=True)
class _Subject:
    subject_id: SubjectId
    legal_hold: bool
    last_approach_at: datetime | None
    last_rights_at: datetime | None
    last_processed_at: datetime | None
    notice_sent_at: datetime | None
    notice_status: str | None
    erased_at: datetime | None

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> Self:
        return cls(row["subject_id"], bool(row["legal_hold"]),
                   read_timestamp(row["last_approach_at"]), read_timestamp(row["last_rights_at"]),
                   read_timestamp(row["last_processed_at"]), read_timestamp(row["notice_sent_at"]),
                   row["notice_status"], read_timestamp(row["erased_at"]))


@dataclass(frozen=True, slots=True)
class _Timing:
    anchor: datetime
    retention_at: datetime
    erase_at: datetime
    notice_at: datetime


def _quote(identifier: str) -> str:
    return '"' + identifier.replace('"', '""') + '"'


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _record_notice(_subject_id: SubjectId, _erase_at: datetime) -> bool:
    return True


def _truncate(value: str, target: str) -> str:
    if re.fullmatch(r"[0-9]{3}0s", value):
        return value
    if re.fullmatch(r"[0-9]{4}", value) and int(value) >= 1:
        precision = "year"
    elif re.fullmatch(r"[0-9]{4}-[0-9]{2}(-[0-9]{2})?", value):
        date.fromisoformat(value if len(value) == 10 else value + "-01")
        precision = "month" if len(value) == 7 else "day"
    else:
        raise ValueError("Unrecognized date format")
    if precision != "day" and DATE_PRECISION[precision] >= DATE_PRECISION[target]:
        return value
    if target == "decade":
        return value[:3] + "0s"
    return value[:7] if target == "month" else value[:4]


def _reduce(value: object, stage: Stage) -> str | int | float | None:
    if value is None:
        return None
    if stage.to is not None:
        if isinstance(value, str):
            return _truncate(value, stage.to)
        if isinstance(value, int) and 1 <= value <= 9999:
            # A NUMERIC-affinity column may have stored a prior year as an integer.
            return _truncate(f"{value:04d}", stage.to)
    if stage.n is not None and isinstance(value, str):
        return value[:stage.n]
    if stage.width is not None and isinstance(value, (int, float)):
        bucket = (Fraction(str(value)) // stage.width) * stage.width
        return bucket.numerator if bucket.denominator == 1 else float(bucket)
    raise ValueError("Incompatible SQLite value type")


class FadeStore:
    """Apply a policy to a SQLite database using one transaction per sweep."""

    def __init__(self, db: sqlite3.Connection, policy: Policy, clock: Clock,
                 on_notice: Notice, read_only: bool) -> None:
        self._db = db
        self.policy = policy
        self._clock = clock
        self._on_notice = on_notice
        self._read_only = read_only
        self._table = "main." + _quote(policy.table)
        self._subject_key = _quote(policy.subject_key)
        self._blank_columns = self._validate_schema()
        self._erase_event = "erase_blank" if self._blank_columns is not None else "erase"
        hold = policy.erase.legal_hold_column
        hold_sql = f"CASE WHEN app.{_quote(hold)} THEN 1 ELSE 0 END" if hold else "0"
        self._subject_query = f"""
            SELECT app.{self._subject_key} AS subject_id, {hold_sql} AS legal_hold,
                   tracking.last_approach_at, tracking.last_rights_at, tracking.last_processed_at,
                   tracking.notice_sent_at, tracking.notice_status, tracking.erased_at
            FROM {self._table} AS app LEFT JOIN _fade_subjects AS tracking
                ON app.{self._subject_key} = tracking.subject_id
        """

    @classmethod
    def open(cls, db_path: str | Path, policy_path: str | Path, clock: Clock | None = None,
             on_notice: Notice | None = None, journal_mode: str = "delete", *,
             read_only: bool = False) -> Self:
        """Open an existing database and validate its columns against the policy."""
        policy = load_policy(policy_path)
        mode = journal_mode.lower()
        if mode not in {"delete", "wal"}:
            raise ValueError("journal_mode must be delete or wal")
        access = "ro" if read_only else "rw"
        uri = Path(db_path).resolve().as_uri() + f"?mode={access}"
        db = sqlite3.connect(uri, uri=True, isolation_level=None)
        db.row_factory = sqlite3.Row
        try:
            store = cls(db, policy, _utc_now if clock is None else clock,
                        _record_notice if on_notice is None else on_notice, read_only)
            db.execute("PRAGMA foreign_keys = ON")
            db.execute("PRAGMA secure_delete = ON")
            if not read_only:
                db.execute(f"PRAGMA journal_mode = {mode}").fetchone()
            store.secure_delete_enabled = db.execute("PRAGMA secure_delete").fetchone()[0] == 1
            store.journal_mode = db.execute("PRAGMA journal_mode").fetchone()[0]
            store._initialize()
        except BaseException:
            db.close()
            raise
        return store

    def _validate_schema(self) -> tuple[str, ...] | None:
        if sqlite_name(self.policy.table) in _SCHEMA:
            raise PolicyError("policy.table must refer to an application table")
        tables = self._db.execute("PRAGMA main.table_list")
        if not any(sqlite_name(row["name"]) == sqlite_name(self.policy.table)
                   and row["type"] == "table" for row in tables):
            raise PolicyError(f"Application table {self.policy.table!r} does not exist or is not an ordinary table")
        columns = {sqlite_name(row["name"]): row for row in self._db.execute(
            f"PRAGMA main.table_xinfo({_quote(self.policy.table)})")}
        protected = {sqlite_name(self.policy.subject_key)}
        hold = self.policy.erase.legal_hold_column
        if hold is not None:
            protected.add(sqlite_name(hold))
        for column in sorted(protected):
            if column not in columns:
                raise PolicyError(f"Required subject or legal hold column {column!r} does not exist")
        for field, stages in self.policy.fields.items():
            for index, stage in enumerate(stages):
                for column in stage.columns:
                    name = sqlite_name(column)
                    if name not in columns:
                        raise PolicyError(f"fields.{field}[{index}] refers to missing column {column!r}")
                    if name in protected or columns[name]["hidden"]:
                        raise PolicyError(f"fields.{field}[{index}] cannot fade protected or generated column {column!r}")
        exempt = columns.keys() & {sqlite_name(name) for name in self.policy.erase.exempt_columns}
        if not exempt:
            return None
        blanks = [row for name, row in columns.items() if name not in protected | exempt]
        if any(row["hidden"] for row in blanks):
            raise PolicyError("erase_blank cannot assign NULL to a generated column")
        return tuple(row["name"] for row in blanks)

    def _initialize(self) -> None:
        with self._transaction(write=not self._read_only):
            existing = {row[0] for row in self._db.execute("SELECT name FROM main.sqlite_schema WHERE type = 'table'")}
            for name, definition in _SCHEMA.items():
                if name not in existing:
                    namespace = "TEMP " if self._read_only else ""
                    self._db.execute(f"CREATE {namespace}TABLE {name} {definition}")
            if not self._read_only:
                self._db.execute("CREATE INDEX IF NOT EXISTS _fade_log_at ON _fade_log (at)")

    @contextmanager
    def _transaction(self, *, write: bool = False) -> Iterator[None]:
        self._db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
        try:
            yield
            self._db.commit()
        except BaseException:
            self._db.rollback()
            raise

    def close(self) -> None:
        """Close the underlying connection."""
        self._db.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def _now(self, now: datetime | None = None) -> datetime:
        return as_utc(self._clock() if now is None else now)

    def _subject(self, subject_id: SubjectId) -> _Subject:
        row = self._db.execute(self._subject_query + f" WHERE app.{self._subject_key} = ?",
                               (subject_id,)).fetchone()
        if row is None:
            row = self._db.execute("""
                SELECT *, 0 AS legal_hold FROM _fade_subjects
                WHERE erased_at IS NOT NULL AND (subject_id = ? OR CAST(subject_id AS TEXT) = ?)
                ORDER BY subject_id = ? DESC LIMIT 1
            """, (subject_id, subject_id, subject_id)).fetchone()
        if row is None:
            raise LookupError("Subject was not found")
        return _Subject.from_row(row)

    def _active_subjects(self) -> Iterator[_Subject]:
        rows = self._db.execute(self._subject_query + " WHERE tracking.erased_at IS NULL"
                                + f" ORDER BY app.{self._subject_key}")
        return (_Subject.from_row(row) for row in rows)

    def _track(self, subject_id: SubjectId) -> None:
        self._db.execute("INSERT INTO _fade_subjects (subject_id) VALUES (?) ON CONFLICT DO NOTHING",
                         (subject_id,))

    def _log(self, subject_id: SubjectId, event: str, ref: str, at: datetime,
             field: str | None = None, from_level: int | None = None,
             to_level: int | None = None) -> None:
        self._db.execute("""
            INSERT INTO _fade_log (subject_id, event, field, from_level, to_level, rule_ref, at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
        """, (subject_id, event, field, from_level, to_level, ref, timestamp(at)))

    def touch(self, subject_id: SubjectId, kind: str = "use") -> None:
        """Record an approach and cancel any pending notice cycle."""
        fields = {"login": "last_approach_at", "use": "last_approach_at", "rights": "last_rights_at"}
        if kind not in fields:
            raise ValueError("kind must be login, use, or rights")
        with self._transaction(write=True):
            subject = self._subject(subject_id)
            if subject.erased_at is not None:
                return
            now = self._now()
            self._track(subject.subject_id)
            self._db.execute(f"""
                UPDATE _fade_subjects SET {fields[kind]} = ?, last_processed_at = ?,
                    notice_sent_at = NULL, notice_status = NULL WHERE subject_id = ?
            """, (timestamp(now), timestamp(now), subject.subject_id))
            if subject.notice_status is not None:
                self._log(subject.subject_id, "notice_cancelled", "erase", now)

    def processed(self, subject_id: SubjectId) -> None:
        """Record application processing without moving the approach anchor."""
        with self._transaction(write=True):
            subject = self._subject(subject_id)
            if subject.erased_at is not None:
                return
            self._track(subject.subject_id)
            self._db.execute("UPDATE _fade_subjects SET last_processed_at = ? WHERE subject_id = ?",
                             (timestamp(self._now()), subject.subject_id))

    def _timing(self, subject: _Subject) -> _Timing:
        anchor = max(at for at in (self.policy.commencement, subject.last_approach_at,
                                   subject.last_rights_at) if at is not None)
        retention_at = (add_months(subject.last_processed_at, self.policy.min_retention)
                        if subject.last_processed_at is not None else datetime.min.replace(tzinfo=UTC))
        erase_at = add_months(anchor, self.policy.erase.after)
        return _Timing(anchor, retention_at, erase_at, erase_at - self.policy.erase.notice)

    def _levels(self, subject_id: SubjectId) -> dict[str, int]:
        rows = self._db.execute("SELECT field, level FROM _fade_state WHERE subject_id = ?", (subject_id,))
        return {row["field"]: row["level"] for row in rows}

    def _stage_times(self, stages: tuple[Stage, ...], level: int, timing: _Timing,
                     now: datetime) -> Iterator[tuple[int, Stage, datetime]]:
        for index in range(level, len(stages)):
            stage = stages[index]
            at = max(now, timing.retention_at, add_months(timing.anchor, stage.after))
            if at >= timing.notice_at:
                break
            yield index, stage, at

    def _fade(self, subject_id: SubjectId, field: str, index: int, stage: Stage, now: datetime) -> None:
        ref = f"fields.{field}[{index}]"
        if stage.action == "drop_columns":
            assignments = ", ".join(f"{_quote(column)} = NULL" for column in stage.columns)
            self._db.execute(f"UPDATE {self._table} SET {assignments} WHERE {self._subject_key} = ?", (subject_id,))
        else:
            column = _quote(stage.columns[0])
            row = self._db.execute(f"SELECT {column} FROM {self._table} WHERE {self._subject_key} = ?",
                                   (subject_id,)).fetchone()
            try:
                value = _reduce(row[0], stage)
            except (ValueError, OverflowError):
                raise ValueError(f"A stored value is incompatible with {ref}") from None
            self._db.execute(f"UPDATE {self._table} SET {column} = ? WHERE {self._subject_key} = ?",
                             (value, subject_id))
        self._db.execute("""
            INSERT INTO _fade_state (subject_id, field, level) VALUES (?, ?, ?)
            ON CONFLICT (subject_id, field) DO UPDATE SET level = excluded.level
        """, (subject_id, field, index + 1))
        self._log(subject_id, "fade", ref, now, field, index, index + 1)

    def _send_notice(self, subject_id: SubjectId, erase_at: datetime, now: datetime) -> bool:
        try:
            sent = bool(self._on_notice(subject_id, erase_at))
        except Exception:
            sent = False
        status = "sent" if sent else "failed"
        self._db.execute("UPDATE _fade_subjects SET notice_sent_at = ?, notice_status = ? WHERE subject_id = ?",
                         (timestamp(now) if sent else None, status, subject_id))
        self._log(subject_id, f"notice_{status}", "erase", now)
        return sent

    def _erase(self, subject_id: SubjectId, now: datetime) -> None:
        if self._blank_columns is None:
            self._db.execute(f"DELETE FROM {self._table} WHERE {self._subject_key} = ?", (subject_id,))
        elif self._blank_columns:
            assignments = ", ".join(f"{_quote(column)} = NULL" for column in self._blank_columns)
            self._db.execute(f"UPDATE {self._table} SET {assignments} WHERE {self._subject_key} = ?", (subject_id,))
        self._db.execute("UPDATE _fade_subjects SET erased_at = ? WHERE subject_id = ?",
                         (timestamp(now), subject_id))
        self._log(subject_id, self._erase_event, "erase", now)

    def _purge_log(self, now: datetime) -> int:
        retention = self.policy.log_retention
        if (now.year - 1) * 12 + now.month - 1 < retention:
            return 0
        month = add_months(now, -retention)
        # Include the whole cutoff month so clamped leap days are checked individually.
        rows = self._db.execute("SELECT id, at FROM _fade_log WHERE at < ?",
                                (f"{month.year:04d}-{month.month:02d}-32",))
        expired = []
        for row in rows:
            at = as_utc(datetime.fromisoformat(row["at"]))
            if add_months(at, retention) < now:
                expired.append((row["id"],))
        self._db.executemany("DELETE FROM _fade_log WHERE id = ?", expired)
        return len(expired)

    def sweep(self, now: datetime | None = None) -> SweepReport:
        """Apply due changes and purge logs in one database transaction.

        Delivery callbacks run before commit. A callback with external side
        effects can use the subject and erasure date to deduplicate retries.
        """
        now = self._now(now)
        report: SweepReport = {"faded": 0, "notices_sent": 0, "notices_failed": 0, "erased": 0,
                               "skipped_legal_hold": 0, "skipped_min_retention": 0,
                               "log_purged": 0, "now": now, "wal_checkpoint": "not_wal"}
        notices: list[tuple[SubjectId, datetime]] = []
        with self._transaction(write=True):
            self._db.execute(f"INSERT INTO _fade_subjects (subject_id) "
                             f"SELECT {self._subject_key} FROM {self._table} WHERE 1 ON CONFLICT DO NOTHING")
            # Materialize the SQLite result before modifying the table being scanned.
            for subject in list(self._active_subjects()):
                subject_id = subject.subject_id
                if subject.legal_hold:
                    report["skipped_legal_hold"] += 1
                    continue
                timing = self._timing(subject)
                if now < timing.retention_at:
                    report["skipped_min_retention"] += 1
                elif now >= timing.notice_at:
                    if subject.notice_status != "sent":
                        notices.append((subject_id, timing.erase_at))
                    elif (subject.notice_sent_at is not None
                          and now >= max(timing.erase_at, subject.notice_sent_at + self.policy.erase.notice)):
                        self._erase(subject_id, now)
                        report["erased"] += 1
                else:
                    levels = self._levels(subject_id)
                    for field, stages in self.policy.fields.items():
                        for index, stage, at in self._stage_times(stages, levels.get(field, 0), timing, now):
                            if at > now:
                                break
                            self._fade(subject_id, field, index, stage, now)
                            report["faded"] += 1
            report["log_purged"] = self._purge_log(now)
            # Deliver after other database work, which may fail on application constraints.
            for subject_id, erase_at in notices:
                if self._send_notice(subject_id, erase_at, now):
                    report["notices_sent"] += 1
                else:
                    report["notices_failed"] += 1
        if self.journal_mode == "wal":
            # secure_delete clears freed space, but in WAL mode the old page images stay in the
            # main file and the -wal file until a checkpoint copies the new pages back.
            busy = self._db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]
            report["wal_checkpoint"] = "busy" if busy else "complete"
        return report

    def status(self, subject_id: SubjectId) -> dict[str, object]:
        """Return the current levels, dates, and lifecycle gates for one subject."""
        now = self._now()
        with self._transaction():
            subject = self._subject(subject_id)
            timing = self._timing(subject)
            levels = self._levels(subject.subject_id)
            fields = {}
            for field, stages in self.policy.fields.items():
                level = levels.get(field, 0)
                next_at = None
                if subject.erased_at is None and not subject.legal_hold:
                    step = next(self._stage_times(stages, level, timing, now), None)
                    if step is not None:
                        next_at = step[2]
                fields[field] = {"level": level, "next_at": next_at}
        return {"subject_id": subject.subject_id, "fields": fields, "anchor": timing.anchor,
                "erase_at": timing.erase_at, "notice_sent_at": subject.notice_sent_at,
                "notice_status": subject.notice_status, "erased_at": subject.erased_at,
                "last_approach_at": subject.last_approach_at, "last_rights_at": subject.last_rights_at,
                "last_processed_at": subject.last_processed_at, "legal_hold": subject.legal_hold,
                "blocked_by_min_retention": now < timing.retention_at}

    def preview(self, days: int, now: datetime | None = None) -> list[PreviewEvent]:
        """Project changes through the horizon assuming timely sweeps and delivery."""
        if type(days) is not int or days < 0:
            raise ValueError("days must be a nonnegative integer")
        now = self._now(now)
        end = now + timedelta(days=days)
        events: list[PreviewEvent] = []
        with self._transaction():
            for subject in self._active_subjects():
                if subject.legal_hold:
                    continue
                sid = subject.subject_id
                timing = self._timing(subject)
                levels = self._levels(sid)
                for field, stages in self.policy.fields.items():
                    for index, _, at in self._stage_times(stages, levels.get(field, 0), timing, now):
                        if at > end:
                            break
                        events.append({"subject_id": sid, "event": "fade", "field": field,
                                       "at": at, "from_level": index, "to_level": index + 1,
                                       "rule_ref": f"fields.{field}[{index}]"})
                sent_at = subject.notice_sent_at
                if subject.notice_status != "sent" or sent_at is None:
                    sent_at = max(now, timing.retention_at, timing.notice_at)
                    if sent_at > end:
                        continue
                    events.append({"subject_id": sid, "event": "notice", "at": sent_at, "rule_ref": "erase"})
                erase_at = max(now, timing.retention_at, timing.erase_at, sent_at + self.policy.erase.notice)
                if erase_at <= end:
                    events.append({"subject_id": sid, "event": self._erase_event, "at": erase_at, "rule_ref": "erase"})
        return sorted(events, key=lambda event: event["at"])

    def exposure(self) -> dict[str, dict[str, int | dict[int, int]]]:
        """Count active subjects by level and those with level-zero data per field."""
        report: dict[str, dict[str, int | dict[int, int]]] = {}
        with self._transaction():
            for field, stages in self.policy.fields.items():
                present = " OR ".join(f"app.{_quote(column)} IS NOT NULL" for column in stages[0].columns)
                rows = self._db.execute(f"""
                    SELECT COALESCE(state.level, 0) AS level, COUNT(*) AS subjects,
                           SUM(CASE WHEN {present} THEN 1 ELSE 0 END) AS present
                    FROM {self._table} AS app
                    LEFT JOIN _fade_subjects AS tracking ON app.{self._subject_key} = tracking.subject_id
                    LEFT JOIN _fade_state AS state ON app.{self._subject_key} = state.subject_id AND state.field = ?
                    WHERE tracking.erased_at IS NULL GROUP BY COALESCE(state.level, 0)
                """, (field,))
                levels = dict.fromkeys(range(len(stages) + 1), 0)
                detailed_count = 0
                for row in rows:
                    levels[row["level"]] = row["subjects"]
                    if row["level"] == 0:
                        detailed_count = row["present"]
                report[field] = {"detailed_count": detailed_count, "levels": levels}
        return report
