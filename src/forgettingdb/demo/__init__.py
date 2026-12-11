"""Build the offline Forgetting DB demo using two disposable SQLite databases."""

import json
import re
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

from .. import FadeStore, load_policy
from ..periods import add_months, timestamp
from ..policy import Policy
from ..store import Clock as StoreClock, Notice
from .roster import GROUPS, Activity, make_roster

DAY = timedelta(days=1)
STAGES = ("street", "city", "state", "erased", "hold")
POLICY_PATH = Path("examples/policy.toml")
SECTION = re.compile(r"(?m)^[ \t]*(\[\[[^\]\n]+\]\]|\[[^\]\n]+\])[ \t]*(?:#[^\n]*)?$")


@dataclass
class ReplayClock:
    now: datetime

    def __call__(self) -> datetime:
        return self.now


class _ReplayStore(FadeStore):
    def __init__(self, db: sqlite3.Connection, policy: Policy, clock: StoreClock,
                 on_notice: Notice, read_only: bool) -> None:
        super().__init__(db, policy, clock, on_notice, read_only)
        # Both databases are disposable. Avoid a disk sync for each simulated visit.
        db.execute("PRAGMA synchronous = OFF")


def _policy_parts(source: str) -> tuple[str, str]:
    sections = list(SECTION.finditer(source))
    erase_only, excerpt = [], []
    for index, heading in enumerate(sections):
        end = sections[index + 1].start() if index + 1 < len(sections) else len(source)
        block = source[heading.start():end].strip()
        header = heading[1]
        if header in ("[policy]", "[erase]"):
            erase_only.append(block)
        if header in ("[[fields.address]]", "[erase]"):
            excerpt.append(block)
    return "\n\n".join(erase_only) + "\n", "\n\n".join(excerpt)


def _seed(path: Path, roster: list[Activity]) -> None:
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("""
            CREATE TABLE members (
                member_id TEXT PRIMARY KEY, street TEXT, city TEXT, state TEXT, pincode TEXT,
                birth_date TEXT, spend_inr INTEGER, account_login_id TEXT,
                wallet_token_balance INTEGER, legal_hold INTEGER
            )
        """)
        db.executemany("INSERT INTO members VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                       (activity.member.row() for activity in roster))


def _address_stage(street: str | None, city: str | None, state: str | None, hold: int) -> str:
    if hold:
        return "hold"
    if street is not None:
        return "street"
    if city is not None:
        return "city"
    if state is not None:
        return "state"
    return "erased"


def _simulate(policy_path: Path) -> dict:
    policy = load_policy(policy_path)
    start = policy.commencement
    clock = ReplayClock(start)
    roster = make_roster()
    transitions: list[list[list[int | str]]] = [[] for _ in roster]
    daily = []
    notices = cancellations = 0
    comparison, excerpt = _policy_parts(policy_path.read_text(encoding="utf-8"))
    with TemporaryDirectory(prefix="forgettingdb-demo-") as folder:
        root = Path(folder)
        erase_policy = root / "erase.toml"
        erase_policy.write_text(comparison, encoding="utf-8")
        fade_path, erase_path = root / "fade.db", root / "erase.db"
        _seed(fade_path, roster)
        _seed(erase_path, roster)
        with (
            _ReplayStore.open(fade_path, policy_path, clock=clock, journal_mode="wal") as fade,
            _ReplayStore.open(erase_path, erase_policy, clock=clock, journal_mode="wal") as erase,
            closing(sqlite3.connect(fade_path)) as fade_rows,
            closing(sqlite3.connect(erase_path)) as erase_rows,
        ):
            # One sweep per UTC date. Return the day after the notice sweep.
            return_days = {
                activity.member.member_id:
                    (add_months(start + activity.day * DAY, policy.erase.after) - start).days
                    - policy.erase.notice // DAY + 1
                for activity in roster if activity.group == "returning"
            }
            last_day = (add_months(start, 36) - start).days + 60
            for day in range(last_day + 1):
                clock.now = start + day * DAY
                for activity in roster:
                    member_id = activity.member.member_id
                    kind = activity.touch_on(day, return_days.get(member_id))
                    if kind is not None:
                        fade.touch(member_id, kind)
                        erase.touch(member_id, kind)
                notices += fade.sweep()["notices_sent"]
                erase.sweep()
                # Touch records cancellation in the audit log before this day's sweep.
                cancellations += fade_rows.execute(
                    "SELECT COUNT(*) FROM _fade_log WHERE at = ? AND event = 'notice_cancelled'",
                    (timestamp(clock.now),),
                ).fetchone()[0]

                counts = dict.fromkeys(STAGES, 0)
                exposed = 0
                rows = fade_rows.execute("SELECT street, city, state, legal_hold FROM members ORDER BY member_id")
                for history, row in zip(transitions, rows, strict=True):
                    stage = _address_stage(*row)
                    counts[stage] += 1
                    exposed += row[0] is not None
                    if not history or history[-1][1] != stage:
                        history.append([day, stage])
                erase_count = erase_rows.execute("SELECT COUNT(street) FROM members").fetchone()[0]
                daily.append({
                    "date": clock.now.date().isoformat(),
                    "street_counts": {"keep": len(roster), "erase_only": erase_count, "fade_erase": exposed},
                    "address_counts": counts,
                    "notices_sent": notices,
                    "notices_cancelled": cancellations,
                })

    return {
        "commencement": start.date().isoformat(),
        "retention_days": [0, *((add_months(start, stage.after) - start).days
                                for stage in policy.fields["address"]),
                           (add_months(start, policy.erase.after) - start).days],
        "milestone_days": [0, *((add_months(start, months) - start).days for months in (12, 24, 36)), last_day],
        "policy_excerpt": excerpt,
        "groups": [{"id": group, "label": label, "count": count} for group, label, count in GROUPS],
        "members": [{"id": activity.member.member_id, "label": activity.member.label, "group": activity.group,
                     "changes": history} for activity, history in zip(roster, transitions, strict=True)],
        "daily": daily,
    }


def write_demo(out: Path) -> dict[str, str | int]:
    """Write the example policy's simulation as JSON and as a standalone HTML page."""
    policy_path = POLICY_PATH if POLICY_PATH.is_file() else Path(__file__).resolve().parents[3] / POLICY_PATH
    data = _simulate(policy_path)
    payload = json.dumps(data, ensure_ascii=False, separators=(",", ":")).replace("<", r"\u003c") + "\n"
    template = Path(__file__).with_name("page.html").read_text(encoding="utf-8")
    page = template.replace("<!-- DEMO DATA -->", payload, 1)
    out.mkdir(parents=True, exist_ok=True)
    html_path, json_path = out / "index.html", out / "demo_data.json"
    with TemporaryDirectory(prefix=".demo-", dir=out) as folder:
        staged = Path(folder)
        (staged / html_path.name).write_text(page, encoding="utf-8")
        (staged / json_path.name).write_text(payload, encoding="utf-8")
        (staged / json_path.name).replace(json_path)
        (staged / html_path.name).replace(html_path)
    return {"html": str(html_path), "data": str(json_path), "days": len(data["daily"]), "members": len(data["members"])}
