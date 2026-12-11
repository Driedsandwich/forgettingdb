"""Command-line interface and machine-readable command descriptions."""

import argparse
import json
import sqlite3
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, TextIO

from .periods import as_utc
from .policy import PolicyError, load_policy
from .store import FadeStore, Notice, SubjectId


class _UsageError(ValueError):
    pass


class _Parser(argparse.ArgumentParser):
    json_help = False

    def error(self, message: str) -> None:
        raise _UsageError(message)

    def print_help(self, file: TextIO | None = None) -> None:
        if self.json_help:
            print(json.dumps({"help": self.format_help()}), file=file)
        else:
            super().print_help(file)


def _parse_now(value: str) -> datetime:
    try:
        return as_utc(datetime.fromisoformat(value))
    except (ValueError, OverflowError):
        raise argparse.ArgumentTypeError("expected an ISO 8601 timestamp with a UTC offset") from None


def _parse_days(value: str) -> int:
    try:
        days = int(value)
    except ValueError:
        days = -1
    if not 0 <= days < datetime.max.toordinal():
        raise argparse.ArgumentTypeError("expected a nonnegative day count in the datetime range")
    return days


@dataclass(frozen=True, slots=True)
class _Argument:
    flag: str
    help: str
    schema: dict[str, Any]
    parse: Callable[[str], object] | None = None
    required: bool = False

    def add(self, parser: argparse.ArgumentParser) -> None:
        if self.parse is None:
            parser.add_argument(self.flag, action="store_true", help=self.help)
        else:
            parser.add_argument(self.flag, type=self.parse, required=self.required, help=self.help)

    def describe(self) -> dict[str, object]:
        return {"flag": self.flag, "description": self.help, "required": self.required, "value": self.schema}


def _object(properties: dict[str, Any], optional: Sequence[str] = ()) -> dict[str, Any]:
    return {"type": "object", "properties": properties,
            "required": [name for name in properties if name not in optional], "additionalProperties": False}


def _mapping(values: dict[str, Any]) -> dict[str, Any]:
    return {"type": "object", "additionalProperties": values}


_STRING = {"type": "string"}
_BOOL = {"type": "boolean"}
_COUNT = {"type": "integer", "minimum": 0}
_DATETIME = {"type": "string", "format": "date-time"}
_NULLABLE_TIME = {"type": ["string", "null"], "format": "date-time"}
_SUBJECT = {"type": ["string", "integer"]}
_NOTICE = _object({"subject_id": _SUBJECT, "erase_at": _DATETIME})
_SWEEP = _object({**dict.fromkeys(("faded", "notices_sent", "notices_failed", "erased",
                                  "skipped_legal_hold", "skipped_min_retention", "log_purged"), _COUNT),
                  "now": _DATETIME,
                  "wal_checkpoint": {"type": "string", "enum": ["not_wal", "complete", "busy"]}})
_STATUS = _object({
    "subject_id": _SUBJECT,
    "fields": _mapping(_object({"level": _COUNT, "next_at": _NULLABLE_TIME})),
    "anchor": _DATETIME, "erase_at": _DATETIME, "notice_sent_at": _NULLABLE_TIME,
    "notice_status": {"enum": [None, "sent", "failed"]}, "erased_at": _NULLABLE_TIME,
    "last_approach_at": _NULLABLE_TIME, "last_rights_at": _NULLABLE_TIME, "last_processed_at": _NULLABLE_TIME,
    "legal_hold": _BOOL, "blocked_by_min_retention": _BOOL,
})
_PREVIEW = {"type": "array", "items": _object({
    "subject_id": _SUBJECT, "event": {"enum": ["fade", "notice", "erase", "erase_blank"]},
    "rule_ref": _STRING, "at": _DATETIME, "field": _STRING, "from_level": _COUNT, "to_level": _COUNT,
}, optional=("field", "from_level", "to_level"))}
_EXPOSURE = _mapping(_object({"detailed_count": _COUNT, "levels": _mapping(_COUNT)}))
_CHECK = _object({"valid": {"const": True}})
_DEMO = _object({"html": _STRING, "data": _STRING, "days": _COUNT, "members": _COUNT})
_ERROR = _object({"error": _STRING, "exit_code": {"enum": [1, 2]}})
_DESCRIBE = _object({
    "program": _STRING, "exit_codes": _mapping(_STRING), "error_schema": {"type": "object"},
    "commands": {"type": "array", "items": _object({
        "name": _STRING, "description": _STRING,
        "arguments": {"type": "array", "items": _object({"flag": _STRING, "description": _STRING,
                                                            "required": _BOOL, "value": {"type": "object"}})},
        "output_schema": {"type": "object"}, "notice_output_schema": {"type": "object"},
    }, optional=("notice_output_schema",))},
})

_DB = _Argument("--db", "Path to an existing SQLite database.", _STRING, Path, required=True)
_POLICY = _Argument("--policy", "Path to the TOML policy.", _STRING, Path, required=True)
_JSON = _Argument("--json", "Write one JSON value to stdout.", {**_BOOL, "default": False})
_HELP = _Argument("--help", "Show usage and exit. Also accepts -h.", {**_BOOL, "default": False})

_COMMANDS = {
    "sweep": ("Apply due policy changes.", (_DB, _POLICY,
        _Argument("--now", "Use this aware ISO 8601 timestamp in place of the current UTC time.", _DATETIME, _parse_now),
        _Argument("--notice-out", "Append each notice as one JSON line. By default notices only go to the audit log.",
                  _STRING, Path)), _SWEEP),
    "status": ("Show current levels and lifecycle dates for a subject.", (_DB, _POLICY,
        _Argument("--subject", "Subject identifier in the application table.", _STRING, str, required=True)), _STATUS),
    "preview": ("Project future changes without writing to the database.", (_DB, _POLICY,
        _Argument("--days", "Inclusive horizon in days from the current UTC time.", _COUNT, _parse_days, required=True)),
        _PREVIEW),
    "exposure": ("Count active subjects by level and count level-zero subjects with a value.",
                 (_DB, _POLICY), _EXPOSURE),
    "check-policy": ("Validate the TOML policy without opening a database.", (_POLICY,), _CHECK),
    "demo": ("Run the example demo and build an offline HTML page.", (
        _Argument("--out", "Directory for index.html and demo_data.json.", _STRING, Path, required=True),
    ), _DEMO),
    "describe": ("Describe the CLI for automated callers.", (), _DESCRIBE),
}


def _describe() -> dict[str, object]:
    commands = []
    for name, (description, arguments, output) in _COMMANDS.items():
        entry = {"name": name, "description": description,
                 "arguments": [arg.describe() for arg in (*arguments, _JSON, _HELP)], "output_schema": output}
        if name == "sweep":
            entry["notice_output_schema"] = _NOTICE
        commands.append(entry)
    return {"program": "forgettingdb", "commands": commands, "error_schema": _ERROR,
            "exit_codes": {"0": "Success", "1": "Operational error", "2": "Argument or policy error"}}


def _parser(json_requested: bool) -> _Parser:
    parser = _Parser(prog="forgettingdb", description="Calendar-based fading and erasure for SQLite.",
                     allow_abbrev=False)
    parser.json_help = json_requested
    commands = parser.add_subparsers(dest="command", required=True)
    for name, (description, arguments, _) in _COMMANDS.items():
        command = commands.add_parser(name, help=description, description=description, allow_abbrev=False)
        command.json_help = json_requested
        for argument in (*arguments, _JSON):
            argument.add(command)
    return parser


def _iso(value: object) -> str:
    if isinstance(value, datetime):
        return value.isoformat()
    raise TypeError(f"Cannot serialize {type(value).__name__}")


def _file_notice(path: Path) -> Notice:
    def append(subject_id: SubjectId, erase_at: datetime) -> bool:
        with path.open("a", encoding="utf-8") as output:
            output.write(json.dumps({"subject_id": subject_id, "erase_at": erase_at}, default=_iso) + "\n")
        return True

    return append


def _run(args: argparse.Namespace) -> object:
    if args.command == "describe":
        return _describe()
    if args.command == "check-policy":
        load_policy(args.policy)
        return {"valid": True}
    if args.command == "demo":
        from .demo import write_demo

        return write_demo(args.out)
    if args.command == "sweep":
        notice = _file_notice(args.notice_out) if args.notice_out is not None else None
        with FadeStore.open(args.db, args.policy, on_notice=notice) as store:
            return store.sweep(args.now)
    with FadeStore.open(args.db, args.policy, read_only=True) as store:
        if args.command == "status":
            return store.status(args.subject)
        if args.command == "preview":
            try:
                return store.preview(args.days)
            except OverflowError as exc:
                raise _UsageError("--days extends beyond the datetime range") from exc
        return store.exposure()


def main(argv: Sequence[str] | None = None) -> int:
    """Run a command and return its documented exit status."""
    argv = list(sys.argv[1:] if argv is None else argv)
    json_requested = "--json" in argv
    try:
        args = _parser(json_requested).parse_args(argv)
        result = _run(args)
        print(json.dumps(result, ensure_ascii=True, default=_iso, indent=None if args.json else 2))
        return 0
    except (PolicyError, _UsageError) as exc:
        code, error = 2, str(exc)
    except (OSError, sqlite3.Error, ValueError, LookupError, OverflowError, TypeError) as exc:
        code, error = 1, str(exc)
    if json_requested:
        print(json.dumps({"error": error, "exit_code": code}))
    else:
        print(f"forgettingdb: {error}", file=sys.stderr)
    return code
