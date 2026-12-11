# Integrate Forgetting DB with an SQLite app

Use Python 3.11 or later. From a checkout, `PYTHONPATH=src python3 -m forgettingdb` invokes the same CLI as the installed `forgettingdb` command.

1. Write a TOML policy for the existing application table. Start with [the example](../examples/policy.toml). Set the table, subject identifier, commencement date, field actions and calendar periods, notice interval, exempt columns, and optional legal hold column. The subject identifier should uniquely identify each member. Columns that the policy blanks must accept NULL.
2. Run `check-policy` to validate the TOML. It validates the policy without opening SQLite. Use a copy of the application's database to check the table and column configuration with `preview`.
3. Connect the app's lifecycle events. Call `touch` after successful login or use and when the app receives a rights event. Call `processed` to record other processing when it should affect only the minimum retention floor. Use the same subject ID as the application table.
4. Run `preview` over the intended horizon. Review each event and its `rule_ref`. The command reads the database and projects from the current UTC time, assuming timely sweeps and successful notices.
5. Schedule `sweep` against the application database once the policy and preview are approved. Preserve the application database's usual operational controls. A sweep applies due policy changes, updates lifecycle state, and purges expired audit entries in one SQLite transaction.

```python
from forgettingdb import FadeStore

with FadeStore.open("app.db", "policy.toml") as store:
    store.touch("M0001", "login")  # use "use" or "rights" for those app events
```

A returning member or rights event can cancel a pending erasure. The app must collect any details it needs again after fading. Previously faded data cannot be recovered through `touch`.

CLI sweeps without `--notice-out` record notices in the audit log. With `--notice-out FILE`, each successful file append records one JSON line with `subject_id` and `erase_at`. Neither mode contacts the member. For live delivery, connect `FadeStore.open(..., on_notice=callback)` to your app's notice service. Return true on success and make retries idempotent using the subject ID and erasure date. The callback runs before the database transaction commits.

## Captured CLI output

These outputs were captured using a disposable `app.db` with a single example member `M0001` and the example policy copied to `policy.toml`. The fixture used commencement `2025-12-12`, the example's ten member columns, and no recorded use or rights events. The preview ran on `2026-12-11` UTC. Live previews use the invocation date.

### Validate the policy

```sh
forgettingdb check-policy --policy policy.toml --json
```

```json
{"valid": true}
```

### Preview the next 30 days

```sh
forgettingdb preview --db app.db --policy policy.toml --days 30 --json
```

```json
[{"subject_id": "M0001", "event": "fade", "field": "address", "at": "2026-12-12T00:00:00+00:00", "from_level": 0, "to_level": 1, "rule_ref": "fields.address[0]"}, {"subject_id": "M0001", "event": "fade", "field": "birth_date", "at": "2026-12-12T00:00:00+00:00", "from_level": 0, "to_level": 1, "rule_ref": "fields.birth_date[0]"}, {"subject_id": "M0001", "event": "fade", "field": "spend_inr", "at": "2026-12-12T00:00:00+00:00", "from_level": 0, "to_level": 1, "rule_ref": "fields.spend_inr[0]"}]
```

### Apply the due changes to the test copy

```sh
forgettingdb sweep --db app.db --policy policy.toml --now 2026-12-12T00:00:00Z --json
```

```json
{"faded": 3, "notices_sent": 0, "notices_failed": 0, "erased": 0, "skipped_legal_hold": 0, "skipped_min_retention": 0, "log_purged": 0, "now": "2026-12-12T00:00:00+00:00", "wal_checkpoint": "not_wal"}
```

`faded` counts field transitions. Scheduled production sweeps can omit `--now` to use the current UTC clock.

### Inspect a subject

```sh
forgettingdb status --db app.db --policy policy.toml --subject M0001 --json
```

```json
{"subject_id": "M0001", "fields": {"address": {"level": 1, "next_at": "2027-12-12T00:00:00+00:00"}, "birth_date": {"level": 1, "next_at": null}, "spend_inr": {"level": 1, "next_at": null}}, "anchor": "2025-12-12T00:00:00+00:00", "erase_at": "2028-12-12T00:00:00+00:00", "notice_sent_at": null, "notice_status": null, "erased_at": null, "last_approach_at": null, "last_rights_at": null, "last_processed_at": null, "legal_hold": false, "blocked_by_min_retention": false}
```

### Count exposure by field

```sh
forgettingdb exposure --db app.db --policy policy.toml --json
```

```json
{"address": {"detailed_count": 0, "levels": {"0": 0, "1": 1, "2": 0}}, "birth_date": {"detailed_count": 0, "levels": {"0": 0, "1": 1}}, "spend_inr": {"detailed_count": 0, "levels": {"0": 0, "1": 1}}}
```

`levels` uses strings for level numbers in JSON. `detailed_count` counts active subjects at level zero with a value in the first stage's columns.

### Discover commands and output schemas

```sh
forgettingdb describe --json
```

Find the command by `name` in `commands`. Read its `arguments` and `output_schema` before constructing the invocation. The `sweep` entry also has `notice_output_schema` for individual `--notice-out` entries. The following command prints the command names and exit codes from that manifest.

```sh
forgettingdb describe --json | python3 -c 'import json, sys; d = json.load(sys.stdin); print(json.dumps(dict(program=d["program"], commands=[c["name"] for c in d["commands"]], exit_codes=d["exit_codes"])))'
```

```json
{"program": "forgettingdb", "commands": ["sweep", "status", "preview", "exposure", "check-policy", "demo", "describe"], "exit_codes": {"0": "Success", "1": "Operational error", "2": "Argument or policy error"}}
```

### Run the offline example demo

From the repository root:

```sh
forgettingdb demo --out site/ --json
```

```json
{"html": "site/index.html", "data": "site/demo_data.json", "days": 1157, "members": 1000}
```

Open `site/index.html` locally. The browser replays the embedded results of the example policy (the package ships the same file as `examples/policy.toml`). In the standalone JSON, array index in `daily` is the day number. Each frame contains the UTC date, the three `street_counts`, the five `address_counts`, and cumulative notice and cancellation counts for the fade-and-erase run. The street exposure count includes held rows whose street is still present. Each member's `changes` contains pairs of day and address stage, starting on day zero.

### Handle errors

```sh
forgettingdb preview --db app.db --policy policy.toml --days -1 --json
```

```json
{"error": "argument --days: expected a nonnegative day count in the datetime range", "exit_code": 2}
```

With `--json`, parse one value from stdout and inspect the process exit code before consuming a successful result. The error code is also in the JSON body.

Forgetting DB is not legal advice or a compliance guarantee. Application-side copies, backups, and exports remain the application's responsibility.
