"""Load and validate the TOML policy independently of SQLite."""

import re
import tomllib
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from fractions import Fraction
from pathlib import Path

from .periods import parse_period

DATE_PRECISION = {"month": 0, "year": 1, "decade": 2}
_SQLITE_CASE = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")


class PolicyError(ValueError):
    """A policy cannot be parsed or applied to the configured table."""


@dataclass(frozen=True, slots=True)
class Stage:
    after: int
    action: str
    columns: tuple[str, ...] = ()
    to: str | None = None
    width: Fraction | None = None
    n: int | None = None


@dataclass(frozen=True, slots=True)
class Erase:
    after: int
    notice: timedelta
    exempt_columns: tuple[str, ...]
    legal_hold_column: str | None


@dataclass(frozen=True, slots=True)
class Policy:
    table: str
    subject_key: str
    commencement: datetime
    min_retention: int
    log_retention: int
    fields: dict[str, tuple[Stage, ...]]
    erase: Erase


def identifier(value: object, ref: str) -> str:
    if not isinstance(value, str) or not value or "\x00" in value:
        raise PolicyError(f"{ref} must be a nonempty SQLite identifier")
    return value


def sqlite_name(value: str) -> str:
    """Fold identifier case as SQLite does, for ASCII letters only."""
    return value.translate(_SQLITE_CASE)


def _table(value: object, ref: str) -> dict[str, object]:
    if not isinstance(value, dict):
        raise PolicyError(f"{ref} must be a TOML table")
    return value


def _columns(value: object, ref: str) -> tuple[str, ...]:
    if not isinstance(value, list):
        raise PolicyError(f"{ref} must be an array of column names")
    columns = tuple(identifier(column, ref) for column in value)
    if len({sqlite_name(column) for column in columns}) != len(columns):
        raise PolicyError(f"{ref} lists the same column more than once")
    return columns


def _period(value: object, ref: str, minimum: int, reason: str) -> int:
    try:
        months = parse_period(value)
    except ValueError as exc:
        raise PolicyError(f"{ref} {exc}") from exc
    if months < minimum:
        raise PolicyError(f"{ref} must be at least {minimum} months under {reason}")
    return months


def _commencement(value: object) -> datetime:
    if isinstance(value, str) and re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        try:
            return datetime.combine(date.fromisoformat(value), time(), tzinfo=UTC)
        except ValueError:
            pass
    raise PolicyError("policy.commencement must be a valid YYYY-MM-DD date string")


def _stage(value: object, field: str, ref: str, minimum: int) -> Stage:
    item = _table(value, ref)
    after = _period(item.get("after"), f"{ref}.after", minimum, "the Rule 8(3) retention floor")
    action = item.get("action")
    if action == "drop_columns":
        columns = _columns(item.get("columns"), f"{ref}.columns")
        if not columns:
            raise PolicyError(f"{ref}.columns must contain a column to drop")
        return Stage(after, action, columns)
    if action == "truncate_date":
        precision = item.get("to")
        if not isinstance(precision, str) or precision not in DATE_PRECISION:
            raise PolicyError(f"{ref}.to must be month, year, or decade")
        return Stage(after, action, (field,), to=precision)
    if action == "bucket":
        raw_width = item.get("width")
        if type(raw_width) not in (int, float):
            raise PolicyError(f"{ref}.width must be a finite positive number")
        try:
            width = Fraction(str(raw_width))
        except ValueError as exc:
            raise PolicyError(f"{ref}.width must be a finite positive number") from exc
        if width <= 0:
            raise PolicyError(f"{ref}.width must be a finite positive number")
        return Stage(after, action, (field,), width=width)
    if action == "keep_prefix":
        length = item.get("n")
        if type(length) is not int or length < 0:
            raise PolicyError(f"{ref}.n must be a nonnegative integer")
        return Stage(after, action, (field,), n=length)
    raise PolicyError(f"{ref}.action must be drop_columns, truncate_date, bucket, or keep_prefix")


def _check_progression(stages: tuple[Stage, ...], field: str) -> None:
    dropped: set[str] = set()
    for index, stage in enumerate(stages):
        ref = f"fields.{field}[{index}]"
        if stage.action == "drop_columns":
            columns = {sqlite_name(column) for column in stage.columns}
            if dropped.intersection(columns):
                raise PolicyError(f"{ref}.columns repeats a column dropped at an earlier stage")
            dropped.update(columns)
        if index == 0:
            continue
        previous = stages[index - 1]
        if stage.after <= previous.after:
            raise PolicyError(f"{ref}.after must increase strictly in calendar months")
        if stage.action != previous.action:
            raise PolicyError(f"{ref}.action must match the earlier stages for this field")
        if stage.to is not None and previous.to is not None:
            if DATE_PRECISION[stage.to] <= DATE_PRECISION[previous.to]:
                raise PolicyError(f"{ref}.to must reduce detail from month to year to decade")
        if stage.width is not None and previous.width is not None:
            if stage.width <= previous.width or stage.width % previous.width:
                raise PolicyError(f"{ref}.width must be a strictly larger multiple of the preceding width")
        if stage.n is not None and previous.n is not None and stage.n >= previous.n:
            raise PolicyError(f"{ref}.n must keep strictly fewer characters than the preceding stage")


def load_policy(path: str | Path) -> Policy:
    """Load the policy and enforce the configured Rule 8 retention interpretation."""
    try:
        with Path(path).open("rb") as source:
            doc = tomllib.load(source)
    except (tomllib.TOMLDecodeError, UnicodeDecodeError) as exc:
        raise PolicyError(f"Invalid TOML policy: {exc}") from exc

    settings = _table(doc.get("policy"), "policy")
    table = identifier(settings.get("table"), "policy.table")
    subject_key = identifier(settings.get("subject_key"), "policy.subject_key")
    commencement = _commencement(settings.get("commencement"))
    minimum = _period(settings.get("min_retention"), "policy.min_retention", 12, "Rule 8(3)")
    log_retention = _period(settings.get("log_retention"), "policy.log_retention", 12, "Rule 8(3)")

    fields: dict[str, tuple[Stage, ...]] = {}
    for field, items in _table(doc.get("fields", {}), "fields").items():
        identifier(field, "fields name")
        if not isinstance(items, list) or not items:
            raise PolicyError(f"fields.{field} must contain at least one stage")
        stages = tuple(_stage(item, field, f"fields.{field}[{index}]", minimum)
                       for index, item in enumerate(items))
        _check_progression(stages, field)
        fields[field] = stages

    settings = _table(doc.get("erase"), "erase")
    after = _period(settings.get("after"), "erase.after", minimum, "the Rule 8(3) retention floor")
    for field, stages in fields.items():
        if after <= stages[-1].after:
            raise PolicyError(f"erase.after must be longer than every stage in fields.{field}")
    hours = settings.get("notice_hours")
    if type(hours) is not int or hours < 48:
        raise PolicyError("erase.notice_hours must be an integer of at least 48 under the Rule 8 notice interval")
    try:
        notice = timedelta(hours=hours)
    except OverflowError as exc:
        raise PolicyError("erase.notice_hours is outside the supported datetime range") from exc
    exempt = _columns(settings.get("exempt_columns", []), "erase.exempt_columns")
    hold = identifier(settings["legal_hold_column"], "erase.legal_hold_column") if "legal_hold_column" in settings else None
    return Policy(table, subject_key, commencement, minimum, log_retention,
                  fields, Erase(after, notice, exempt, hold))
