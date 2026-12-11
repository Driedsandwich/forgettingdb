"""Test 9: compare the offline demo to an independent calendar model."""

import json
import re
import subprocess
import sys
import unittest
from calendar import monthrange
from datetime import date, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

from forgettingdb.demo.roster import make_roster


ROOT = Path(__file__).resolve().parents[1]
START = date(2027, 5, 13)
DAYS = (0, 366, 731, 1096, 1156)
STAGES = ("street", "city", "state", "erased", "hold")


def anniversary(day: int, years: int) -> int:
    last_used = START + timedelta(days=day)
    target_year = last_used.year + years
    target_day = min(last_used.day, monthrange(target_year, last_used.month)[1])
    return (date(target_year, last_used.month, target_day) - START).days


def reference(roster):
    """Count the stock policy's stages from uninterrupted inactivity intervals."""
    stop = DAYS[-1] + 1
    changes = [dict.fromkeys(STAGES, 0) for _ in range(stop)]
    erased = [0] * stop
    sent = [0] * stop
    cancelled = [0] * stop
    histories = []
    for activity in roster:
        group, scheduled = activity.group, activity.day
        level = 4 if group == "hold" else 0
        changes[0][STAGES[level]] += 1
        history = [[0, STAGES[level]]]
        histories.append(history)
        if group in ("daily", "monthly", "hold"):
            continue
        if group == "rights":
            anchors = [0, scheduled]
        elif group == "returning":
            anchors = [scheduled, anniversary(scheduled, 3) - 1]
        else:
            anchors = [scheduled]
        for start, next_touch in zip(anchors, anchors[1:] + [stop], strict=True):
            first, second, erase = (anniversary(start, years) for years in (1, 2, 3))
            for target, boundary in enumerate((first, second, erase), start=1):
                if boundary < next_touch and target > level:
                    changes[boundary][STAGES[level]] -= 1
                    changes[boundary][STAGES[target]] += 1
                    level = target
                    history.append([boundary, STAGES[level]])
            if erase - 2 < next_touch:
                sent[erase - 2] += 1
                if next_touch <= erase and next_touch < stop:
                    cancelled[next_touch] += 1
            if erase < next_touch:
                erased[erase] += 1
    expected = []
    counts = dict.fromkeys(STAGES, 0)
    total_erased = total_sent = total_cancelled = 0
    for day, delta in enumerate(changes):
        for stage in STAGES:
            counts[stage] += delta[stage]
        total_erased += erased[day]
        total_sent += sent[day]
        total_cancelled += cancelled[day]
        expected.append({
            "date": (START + timedelta(days=day)).isoformat(),
            "street_counts": {"keep": 1000, "erase_only": 1000 - total_erased,
                              "fade_erase": counts["street"] + counts["hold"]},
            "address_counts": counts.copy(),
            "notices_sent": total_sent,
            "notices_cancelled": total_cancelled,
        })
    return expected, histories


class DemoTests(unittest.TestCase):
    def test_09_packaged_policy_matches_example(self):
        packaged = ROOT / "src" / "forgettingdb" / "demo" / "policy.toml"
        self.assertEqual(packaged.read_bytes(), (ROOT / "examples" / "policy.toml").read_bytes())

    def test_09_daily_simulation_matches_independent_calendar_count(self):
        roster = make_roster()
        self.assertEqual(roster, make_roster())
        self.assertEqual([a.member.member_id for a in roster], [f"M{n:04d}" for n in range(1, 1001)])
        self.assertEqual(len({a.member.street for a in roster}), 1000)
        self.assertTrue(all(re.fullmatch(r"[0-9]{6}", a.member.pincode) for a in roster))
        expected, histories = reference(roster)

        with TemporaryDirectory() as folder:
            out = Path(folder) / "site"
            result = subprocess.run(
                [sys.executable, "-m", "forgettingdb", "demo", "--out", str(out), "--json"],
                cwd=ROOT, text=True, capture_output=True, check=False,
            )
            self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
            self.assertEqual(result.stderr, "")
            self.assertEqual(len(result.stdout.splitlines()), 1)
            self.assertEqual(json.loads(result.stdout), {
                "html": str(out / "index.html"), "data": str(out / "demo_data.json"),
                "days": 1157, "members": 1000,
            })
            payload = (out / "demo_data.json").read_text(encoding="utf-8")
            page = (out / "index.html").read_text(encoding="utf-8")
            self.assertEqual(page.split('<script id="demo-data" type="application/json">', 1)[1]
                             .split("</script>", 1)[0], payload)

        data = json.loads(payload)
        self.assertEqual(data["milestone_days"], list(DAYS))
        self.assertEqual(data["retention_days"], list(DAYS[:-1]))
        self.assertEqual(len(data["daily"]), len(expected))
        for day, (actual, target) in enumerate(zip(data["daily"], expected, strict=True)):
            self.assertEqual(actual, target, f"Day {day} ({target['date']})")
        self.assertEqual([item["changes"] for item in data["members"]], histories)
        self.assertGreater(data["daily"][1094]["notices_sent"], 0)
        self.assertGreater(data["daily"][1095]["notices_cancelled"], 0)
        self.assertEqual(data["daily"][1096]["address_counts"]["hold"], 20)
