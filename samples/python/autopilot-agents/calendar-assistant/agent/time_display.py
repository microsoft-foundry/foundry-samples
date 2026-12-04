"""Shared local-time display helpers."""

from datetime import datetime
from zoneinfo import ZoneInfo


def _is_repeated_wall_time(value: datetime) -> bool:
    if not isinstance(value.tzinfo, ZoneInfo):
        return False
    local = value.replace(tzinfo=None)
    return (
        local.replace(tzinfo=value.tzinfo, fold=0).utcoffset()
        != local.replace(tzinfo=value.tzinfo, fold=1).utcoffset()
    )


def zone_label(value: datetime) -> str:
    name = value.tzname()
    if name:
        return name
    offset = value.strftime("%z")
    return f"UTC{offset[:3]}:{offset[3:]}" if offset else "UTC"


def interval_needs_zone_labels(start: datetime, end: datetime) -> bool:
    return (
        _is_repeated_wall_time(start)
        or _is_repeated_wall_time(end)
        or end.replace(tzinfo=None) <= start.replace(tzinfo=None)
    )
