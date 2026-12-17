"""Time rules shared by Application jobs and standalone Python callbacks."""
from datetime import datetime, timezone
import logging
import math
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from croniter import croniter

from .types import ScheduleConfig

logger = logging.getLogger(__name__)
_UNITS = {"s": 1, "m": 60, "h": 3600, "d": 86400}


def _timezone(name):
    # Older persisted jobs can have an invalid zone. New writes reject it.
    if name:
        try:
            return ZoneInfo(name)
        except (ZoneInfoNotFoundError, ValueError, TypeError):
            pass
    return timezone.utc


def _timestamp(schedule: ScheduleConfig, now: float) -> float | None:
    value = schedule.at
    if not isinstance(value, str) or not value:
        return None
    relative = value.strip()
    try:
        if relative.startswith("+") and relative[-1] in _UNITS:
            return now + float(relative[1:-1]) * _UNITS[relative[-1]]
        dt = datetime.fromisoformat(value)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=_timezone(schedule.tz))
        return dt.timestamp()
    except ValueError:
        return None


def next_run_at(schedule: ScheduleConfig, now: float) -> float | None:
    """Find the next deadline strictly after the supplied clock reading."""
    if schedule.type == "at":
        timestamp = _timestamp(schedule, now)
        return timestamp if timestamp is not None and timestamp > now else None
    if schedule.type == "every":
        return now + (schedule.every_seconds or 60)
    if schedule.type == "cron" and schedule.expr:
        try:
            base = datetime.fromtimestamp(now, _timezone(schedule.tz))
            return croniter(schedule.expr.strip(), base).get_next(datetime).timestamp()
        except Exception as error:
            logger.error("Failed to parse cron expression %r: %s", schedule.expr, error)
    return None


def validated_schedule(data: dict, now: float) -> ScheduleConfig:
    """Validate before storing and freeze relative times across restarts."""
    schedule = ScheduleConfig.from_dict(data)
    if schedule.tz:
        try:
            ZoneInfo(schedule.tz)
        except (ZoneInfoNotFoundError, ValueError, TypeError) as exc:
            raise ValueError("Invalid schedule timezone") from exc
    if schedule.type == "every":
        value = schedule.every_seconds
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
            raise ValueError("every_seconds must be a finite positive number")
    elif schedule.type == "cron":
        if not schedule.expr or not croniter.is_valid(schedule.expr):
            raise ValueError("Invalid cron expression")
    elif schedule.type == "at":
        timestamp = next_run_at(schedule, now)
        if timestamp is None or not math.isfinite(timestamp):
            raise ValueError("at must specify a valid future time")
        schedule.at = datetime.fromtimestamp(timestamp, timezone.utc).isoformat()
    else:
        raise ValueError("Unknown schedule type")
    return schedule
