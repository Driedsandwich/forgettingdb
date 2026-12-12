# Forgetting DB

**Less address detail to leak. Scheduled forgetting for SQLite.**

[Repository](https://github.com/Driedsandwich/forgettingdb) · [Interactive demo](https://driedsandwich.github.io/forgettingdb/)

Forgetting DB is a Python library and CLI that progressively removes detail from an existing SQLite table before scheduled erasure. It uses Python 3.11+ and the standard library only, including `sqlite3` and `tomllib`; there are no third-party dependencies.

In the demo, a leak on day 548 would expose **235 street-level addresses under Forgetting DB, against 1,000 under each of the two baselines** (Keep everything and Erase at 3 years only). These are fixed-seed results for 1,000 example members.

Validation includes **27 passing unit tests**, raw-file forensic checks in SQLite DELETE and WAL modes, and an independent replay check covering **all 1,157 demo days**.

## Why: Rule 8 and the leak before the deadline

India's Digital Personal Data Protection Rules, 2025 were published as G.S.R. 846(E) on 13 November 2025. Under Rule 1(4), Rules 3 and 5–16 come into force eighteen months after publication, in May 2027.

Rule 8(1) and the Third Schedule set a three-year erasure period for data that these classes of platform process for the purposes the Schedule lists:

| Class | Registered users in India |
| --- | --- |
| E-commerce entities | At least 2 crore |
| Online gaming intermediaries | At least 50 lakh |
| Social media intermediaries | At least 2 crore |

The three-year period runs from the latest of three dates: the user's last approach to the platform for that purpose (the demo treats each visit as one), their last exercise of a data right, or commencement of the Rules. Retention required by another law is an exception. Letting users access their account and use virtual tokens issued by the platform are not among the listed purposes, so this schedule does not reach data kept only for those.

Rule 8(2) requires telling the user, at least 48 hours before the erasure period ends, that the data will be erased unless they log in, otherwise contact the platform for that purpose, or exercise their rights. Rule 8(3) requires the personal data, associated traffic data and other logs of processing for the purposes listed in its Seventh Schedule to be kept for at least one year from the processing.

Keeping every detail until an erasure deadline leaves an earlier exposure problem: a database leak can still reveal inactive members' full street addresses. The example forgetting schedule adds intermediate steps:

| Time since the member's activity clock | Address detail retained |
| --- | --- |
| Before one calendar year | Street, city, state and PIN code |
| After one calendar year | City, state and PIN code; street is set to NULL |
| After two calendar years | State only; city and PIN code are set to NULL |
| At the three-year erasure point, once the notice gates are satisfied | Non-exempt fields are blanked; exempt columns remain |

**The fade steps are an engineering choice, not a requirement of the Rules. Not legal advice.**

## Quick start

Use Python 3.11 or newer from the repository root. These commands run without an installation step:

```bash
PYTHONPATH=src python3 -m forgettingdb check-policy --policy examples/policy.toml
PYTHONPATH=src python3 -m forgettingdb demo --out site
PYTHONPATH=src python3 -m forgettingdb describe --json
```

The first command validates the example policy without opening a database. The second generates `site/index.html` and `site/demo_data.json`; open `site/index.html` to explore the demo. The third describes every CLI command, its options and JSON output for AI agents.

To integrate the library with an existing table:

1. Configure the table, subject key, commencement date, fade steps, exempt columns and legal-hold column in TOML.
2. Validate the policy with `check-policy`.
3. Connect user activity to `touch` and actual notice delivery to `on_notice`.
4. Inspect `status`, `preview` and `exposure`; run `sweep` to apply due changes and inspect its WAL checkpoint result.

**Delivering the notice is your application's job.** `sweep` calls your `on_notice` callback; a failed delivery is retried on the next sweep. The CLI's `--notice-out` JSON lines and the audit log record notices but do not send a message to anyone.

After `python3 -m pip install .`, the same commands run as `forgettingdb check-policy …`, `forgettingdb demo …` and so on.

## Rules in TOML

Rule 8(3) asks for personal data and logs of processing for its listed purposes to be kept for at least one year. The example adds its own one-year floor, `min_retention = "1y"`: nothing in a member's row fades or is erased within one calendar year of the last time that member's data was processed. This floor is a cautious design choice prompted by Rule 8(3), not a requirement of it. The intermediate fade steps are engineering choices too.

The demo replays `examples/policy.toml`. The package ships an identical copy so that `demo` also works after `pip install`, and a test checks that the two files match:

```toml
[policy]
table = "members"
subject_key = "member_id"
commencement = "2027-05-13"   # Example date; decide your own reading of Rule 1(4).
min_retention = "1y"           # Rule 8(3) reading: nothing fades or is erased within 1 calendar year of the last processing.
log_retention = "1y"           # How long processing logs are kept (shorter than 1 year is rejected).

[[fields.address]]
# After 1 year: drop the street;
# keep city, state and pincode.
after = "1y"
action = "drop_columns"
columns = ["street"]

[[fields.address]]
# After 2 years: keep state only.
after = "2y"
action = "drop_columns"
columns = ["city", "pincode"]

[[fields.birth_date]]
after = "1y"
action = "truncate_date"
to = "year"

[[fields.spend_inr]]
after = "1y"
action = "bucket"
width = 1000

[erase]
after = "3y"
notice_hours = 48
exempt_columns = ["member_id", "account_login_id", "wallet_token_balance"]
legal_hold_column = "legal_hold"
```

Periods use calendar years and months, such as `"1y"` and `"6m"`. Adding one year to 29 February lands on 28 February.

| Step kind | Effect |
| --- | --- |
| `drop_columns` | Set the specified columns to NULL. |
| `truncate_date` | Reduce a date to month, year or decade. |
| `bucket` | Round a number down to a configured width. |
| `keep_prefix` | Keep the first n characters. |

`check-policy` rejects a step earlier than `min_retention`. The example's one-year setting is a reading of Rule 8(3); it is not a general legal determination about when every field may be changed. For example, a draft policy that faded phone numbers after six months was rejected by this check. Separately, `log_retention` controls how long audit entries are kept; values shorter than one year are rejected.

All four example policies pass validation: `examples/policy.toml`, `examples/ecommerce.toml`, `examples/gaming.toml` and `examples/social.toml`. The last three correspond to the Third Schedule classes.

## CLI

Run the commands below with `PYTHONPATH=src python3 -m forgettingdb` from the repository root, or as `forgettingdb` after `pip install .`. Uppercase terms are argument names in the command syntax; square brackets mark optional arguments.

| Command and arguments | Purpose |
| --- | --- |
| `sweep --db DB --policy POLICY [--now ISO8601] [--notice-out FILE] [--json]` | Apply due changes. `--notice-out` appends each notice as one JSON line; otherwise notices only go to the audit log. In WAL mode, also run a TRUNCATE checkpoint and report its result. |
| `status --db DB --policy POLICY --subject ID [--json]` | Show current levels and lifecycle dates for one subject. |
| `preview --db DB --policy POLICY --days N [--json]` | Project future changes without writing. |
| `exposure --db DB --policy POLICY [--json]` | For each field, count subjects not yet erased at each level (0 = no fade step applied yet) and how many level-0 subjects still hold a value. |
| `check-policy --policy POLICY [--json]` | Validate the TOML without opening a database. |
| `demo --out DIR [--json]` | Run the example demo and write `index.html` and `demo_data.json`. |
| `describe [--json]` | Describe every command, its options and JSON output for AI agents. |

| Exit code | Meaning |
| --- | --- |
| `0` | Success |
| `1` | Operational error |
| `2` | Argument or policy error |

With `--json`, error objects contain `error` and `exit_code`.

## Minimal Python integration

This function records a login and sweeps an existing database whose table matches the example policy. Pass the database path, the returning member's subject ID and the application's delivery callback:

```python
from forgettingdb import FadeStore


def record_login_and_sweep(db_path, subject_id, on_notice):
    store = FadeStore.open(
        db_path,
        "examples/policy.toml",
        on_notice=on_notice,
    )
    try:
        store.touch(subject_id, "login")
        return store.sweep()
    finally:
        store.close()
```

The callback signature is `on_notice(subject_id, erase_at)`. Return a truthy value only when the application has sent the notice. A falsy return or exception records `notice_failed` and causes a retry on the next sweep. The function accepts this callback from the application; it does not implement message delivery itself.

`touch(subject_id, kind="use")` accepts `"login"`, `"use"` or `"rights"`; it records the user's return and cancels a pending notice cycle. `processed(subject_id)` records the application's own processing without moving the activity clock.

The opening signature is `FadeStore.open(db_path, policy_path, clock=None, on_notice=None, journal_mode="delete", *, read_only=False)`. Other entry points are `sweep(now=None)`, `status(subject_id)`, `preview(days, now=None)`, `exposure()`, `close()`, `load_policy(path)` and `PolicyError`.

## Use from AI agents

| Resource | Purpose |
| --- | --- |
| `describe --json` | Machine-readable command, option and JSON-output descriptions; covered by the tests. |
| `llms.txt` | Agent-facing file at the repository root. |
| `docs/AGENT_USAGE.md` | Agent usage documentation. |

## How it works

1. **Respect legal hold.** Rows whose configured `legal_hold` column is true are never touched.
2. **Use the user's clock.** Take the latest of last approach, last exercise of rights and commencement. The library's own processing never counts as user activity.
3. **Apply scheduled steps.** Evaluate the TOML schedule using calendar years and months.
4. **Send the notice through the application.** When the notice point is reached, `sweep` calls `on_notice(subject_id, erase_at)`. A truthy return records `notice_sent`; a falsy return or exception records `notice_failed` and is retried on the next sweep.
5. **Wait for both erasure gates.** Erasure occurs only after a notice has actually been sent, and no earlier than both the erase date and 48 hours after the send time. `touch` cancels a pending notice cycle with `notice_cancelled` when the user returns.
6. **Preserve exemptions or delete the row.** If any configured `exempt_columns` exist in the table, set every other column to NULL except the subject key and legal-hold column; keep the row and record `erase_blank`. If none of the exempt columns exist, delete the row and record `erase`.
7. **Record actions without old values.** `_fade_log` records `fade`, `notice_sent`, `notice_failed`, `notice_cancelled`, `erase_blank` and `erase`. `sweep` purges log rows older than `log_retention`.
8. **Overwrite freed bytes and checkpoint WAL.** Enable `PRAGMA secure_delete=ON`. In WAL mode, `sweep` also runs `PRAGMA wal_checkpoint(TRUNCATE)` and reports `wal_checkpoint` as `complete`, `busy` or `not_wal`.

## Tests and forensic results

### Unit tests

**27 unit tests pass** on macOS with Python 3.11.15 and 3.15.2. The first 26 (all but the packaged-policy check) also passed on Linux with Python 3.14.4.

| Operating system | Python versions | Tests |
| --- | --- | ---: |
| macOS | 3.11.15 and 3.15.2 | 27 |
| Linux | 3.14.4 | 26 |

Coverage includes calendar arithmetic, policy validation, fade steps, the 48-hour notice and its cancellation, erasure with exempt columns, legal hold, idempotent sweeps, log purging, the CLI and `describe --json`, the WAL forensic check, the three-year demo replay and the packaged demo policy matching `examples/policy.toml`.

### Forensic checks

The forensic test inserts a unique marker into the street column and searches raw database bytes for it.

| Configuration and observation point | Result |
| --- | --- |
| Rollback-journal (`DELETE`) mode; secure deletion on; immediately after fading | Marker absent from the database file. |
| `DELETE` mode; secure deletion off; after fading | Marker still present in the database file. |
| WAL mode; secure deletion on; immediately after the fading transaction | Marker still present in both the main database and the `-wal` file. |
| WAL mode; secure deletion on; after a TRUNCATE checkpoint | Marker absent from the checked files. |
| Updated `sweep` in WAL mode; secure deletion on | Marker absent after the sweep. |
| Updated `sweep` in WAL mode; secure deletion off | Control still contains the marker. |
| Updated `sweep` with the checkpoint line removed | Two assertions fail. |

The WAL finding led to the checkpoint being added to `sweep`, which reports `wal_checkpoint` as `complete`, `busy` or `not_wal`. Only `complete` means the checkpoint finished; `busy` means another connection held the WAL and the cleanup must be retried. These checks establish the result for the unique marker and the files inspected; they do not establish removal from every possible copy of the data.

### Independent demo replay

The replay test checks **all 1,157 days, from day 0 through day 1,156**. It compares every daily count and every member's stage history with an independent calendar computation that does not call the library.

## Demo comparison

The demo uses **1,000 example members**, with IDs only and no names, city and state drawn from ten Indian city/state pairs, and a fixed random seed.

| Group on the demo page | Members | What they do |
| --- | ---: | --- |
| Daily use | 80 | Use the app every day. |
| A few visits a month | 120 | Visit every 11 days. |
| Stopped using the app | 630 | Stop on day 0 or within the first 180 days. |
| Returned after notice | 80 | Stop, receive the 48-hour notice, then come back the next day; the erase is cancelled. |
| Legal hold | 20 | Stop, but their rows are on legal hold. |
| Exercised a right | 70 | Stop, then use a data right once between days 300 and 550, which restarts their clock. |

The same roster is replayed day by day under three policies: **Keep everything**, **Erase at 3 years only** and **Forgetting DB (fade + erase)**. The erase-only policy keeps full detail until the three-year erasure date, with no earlier fading; it is a comparison baseline, not a compliance determination.

Day 0 is **13 May 2027**, the example commencement date. The replay ends on day **1,156, 12 July 2030**. Because 29 February 2028 falls within the replay, the calendar anniversaries are days **366, 731 and 1,096**.

### Street-level addresses a leak would expose

| Day | Date | Keep everything | Erase at 3 years only | Forgetting DB (fade + erase) |
| --- | --- | ---: | ---: | ---: |
| 0 | 13 May 2027 | 1,000 | 1,000 | 1,000 |
| 366 (1 year) | 13 May 2028 | 1,000 | 1,000 | 745 |
| 548 (page default) | 11 November 2028 | 1,000 | 1,000 | 235 |
| 731 (2 years) | 13 May 2029 | 1,000 | 1,000 | 220 |
| 1,096 (3 years) | 13 May 2030 | 1,000 | 820 | 220 |
| 1,156 (last day) | 12 July 2030 | 1,000 | 656 | 220 |

Forgetting DB still has 745 street-level addresses on day 366 because each member's clock starts from their own last activity. Members fade on different days. The remaining 220 are the 200 members who keep using the app (daily or a few visits a month) plus the 20 on legal hold.

The first notices go out on day 1,094, 48 hours before the first 3-year erase.

### Notices and returns

These are cumulative counts for the Forgetting DB policy:

| Day | Notices sent | Erasures cancelled because the member returned |
| --- | ---: | ---: |
| 1,096 | 204 | 21 |
| 1,156 | 427 | 80 |

### Demo page

The page is one static HTML file with no external requests. It includes:

- A three-year band showing the steps.
- A day slider with play; the default view is day 548.
- A three-line chart of street-level addresses exposed on each day.
- A 1,000-cell grid whose shapes and colours both mark each stage.
- Notes that explain the final 220, the "Returned after notice" and "Exercised a right" groups, and the first notice day, all computed from the data.
- A table view.

At 1,920, 1,045 and 390 px wide the page has no horizontal overflow and no text below 15 px. Regenerating it from the fixed seed gives byte-identical files in about 13 seconds.

## Limitations

- The library targets existing SQLite tables. The tested environments are the Python and operating-system versions listed above.
- The demo compares the same fixed-seed roster of example members. Its address counts describe that example, not adoption or outcomes in a deployed service.
- The intermediate fade schedule and example commencement date are configuration choices, not legal determinations. Assess purposes, thresholds, retention obligations and exemptions for the intended use.
- `on_notice` relies on the application's delivery callback reporting truthfully whether it sent the notice. CLI notice output to a JSON-lines file or audit log does not by itself deliver a message to a person.
- A checkpoint result of `busy` must not be described as completed cleanup. The forensic checks concern the unique marker in the checked SQLite files.
- Dropping the street still leaves city, state and PIN code, which can narrow down a person when combined with other data. The street-level count measures one kind of exposure; it is not a measure of anonymity.
- The forensic checks cover the main database file and its `-wal` file. They do not cover backups, other copies, full-text-search shadow tables, or the storage device below the file system.
- Audit logs omit old values and are purged according to `log_retention`; they are not an indefinitely retained history.
- If a notice is first sent less than 48 hours before the erasure date, erasure waits until 48 hours after it was sent. The notice still comes before erasure, but it is late against the 48-hour lead time.

## Not legal advice

**Not legal advice.** Forgetting DB does not establish or guarantee compliance. Applicability, purposes, thresholds, commencement, retention required by other law, exceptions and notification obligations require their own assessment. The intermediate fade steps are not requirements of Rule 8.

## Licence

MIT.

## Built at HackOdisha 6.0

Solo entry for the online 36-hour hackathon on Devfolio. Build window: **12 December 2026, 00:00 IST to 13 December 2026, 12:00 IST**.

### Pre-event preparation and AI declaration

In October 2026, preparation consisted of a design memo covering the library, rule mapping and test list, a README outline, a video storyboard and a submission-text outline. No code was prepared.

On the evening of 11 December 2026 IST, about two hours before the start, an AI image-generation tool made PNG mockups: three black-and-white layout options and three colour-palette options for the demo page. No code was prepared at this stage.

All code was written during the build window by AI coding agents:

- **OpenAI Codex** wrote the implementation, tests and demo page from written specifications.
- **Anthropic's Claude** wrote those specifications, reviewed every change, ran the tests on macOS and made smaller fixes itself: the WAL checkpoint in `sweep`, shipping the demo policy inside the package, the demo page's wording and readability fixes, and translation of code comments into English.
- **ChatGPT** prepared drafts of the README and the submission text; Claude edited them against the code and test results.
- **The demo video** was assembled by Claude with scripts from screen recordings of the demo page and real terminal output. Claude wrote the captions, using a ChatGPT caption draft as one input. The video has captions and no voice.
