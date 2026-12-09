"""Per-second series from the dashboard activity chart endpoint.

The dashboard no longer draws VE, breathing rate, tidal volume, heart rate, or
power from ``processed-data`` / ``new-processed-data``. Those routes 404. The
chart loads ``GET /metrics-config/`` (metric name, unit, column index) and then
``GET /v2/api/activities/{id}/x/?metrics=<column indexes>``. Column 0 is the
elapsed-time axis. ``x`` is addressable by that column index, either as an
array or as an object keyed by the index.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from typing import Any

import httpx

from tymewear_mcp.client.http import TymeClient
from tymewear_mcp.tools._availability import feature_available, unavailable_from_http_error
from tymewear_mcp.tools.ventilation_units import normalize_unit_token, resolve_source_unit

_SOURCE = "activity_series"
_UNAVAILABLE_REASON = "activity_series_not_available"
_NAME_BREAKS = re.compile(r"[^a-z0-9]+")

# Preferred dashboard metric names, then less specific fallbacks.
_CHANNEL_NAMES: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {
    "ventilation": (("minute volume", "minute ventilation"), ("ventilation", "ve")),
    "breathing_rate": (("breathing rate", "breath rate"), ("br",)),
    "tidal_volume": (("tidal volume",), ("vt",)),
    "heart_rate": (("heart rate",), ("hr", "external heart rate")),
    "power": (("power", "bike power"), ("external bike power",)),
    "cadence": (("cadence",), ()),
}
_ACCEPTED_UNITS: dict[str, frozenset[str]] = {
    "ventilation": frozenset(
        {
            "l/min",
            "vol/min",
            "volume/min",
            "lpm",
            "liter/min",
            "litre/min",
            "liters/min",
            "litres/min",
        }
    ),
    "breathing_rate": frozenset({"brpm", "br/min", "breaths/min", "breaths/minute", "breath/min"}),
    "tidal_volume": frozenset(
        {
            "vol/br",
            "vol/breath",
            "vol/breaths",
            "volume/br",
            "volume/breath",
            "l",
            "liter",
            "litre",
            "liters",
            "litres",
        }
    ),
    "heart_rate": frozenset({"bpm", "b/min", "beats/min"}),
    "power": frozenset({"w", "watt", "watts"}),
    "cadence": frozenset({"rpm", "spm", "st/min", "rev/min"}),
}
_DEFAULT_UNITS = {
    "ventilation": "vol/min",
    "breathing_rate": "brpm",
    "tidal_volume": "vol/br",
    "heart_rate": "bpm",
    "power": "W",
    "cadence": "rpm",
}
_CANONICAL_WHEN_UNRESOLVED = {
    "heart_rate": "bpm",
    "power": "W",
    "cadence": "rpm",
}
_RECORD_FIELDS = {
    "ventilation": "minute_volume",
    "breathing_rate": "breathing_rate",
    "tidal_volume": "tyme_tidal_volume",
    "heart_rate": "heart_rate",
    "power": "power",
    "cadence": "cadence",
}
_LITRE_TOKENS = frozenset({"l", "liter", "litre", "liters", "litres"})
_TIME_NAMES = frozenset({"time", "elapsed", "elapsed time", "elapsed seconds"})


@dataclass(frozen=True)
class SeriesColumn:
    """One metrics-config column chosen for a canonical stream channel."""

    channel: str
    name: str
    unit: str
    column_index: int
    field: str


def _normalize_name(value: str) -> str:
    return _NAME_BREAKS.sub(" ", value.casefold()).strip()


def _column_index(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if isinstance(value, float) and not value.is_integer():
        return None
    index = int(value)
    if index < 0:
        return None
    return index


def _metric_rows(payload: Any) -> list[tuple[str, str, int]]:
    data = payload
    if isinstance(payload, dict):
        nested = next(
            (payload[key] for key in ("metrics", "data", "results") if isinstance(payload.get(key), dict)),
            None,
        )
        if nested is not None and any(isinstance(item, (list, tuple, dict)) for item in nested.values()):
            data = nested
    if not isinstance(data, dict):
        return []
    rows: list[tuple[str, str, int]] = []
    for name, raw in data.items():
        if not isinstance(name, str):
            continue
        unit = ""
        index_value: Any = None
        if isinstance(raw, (list, tuple)) and len(raw) >= 2:
            unit = raw[0] if isinstance(raw[0], str) else ""
            index_value = raw[1]
        elif isinstance(raw, dict):
            raw_unit = raw.get("unit", "")
            unit = raw_unit if isinstance(raw_unit, str) else ""
            index_value = raw.get("columnIndex", raw.get("column_index"))
        else:
            continue
        index = _column_index(index_value)
        if index is None:
            continue
        rows.append((name, unit, index))
    return rows


def _unit_token(unit: str) -> str:
    return normalize_unit_token(unit) if unit else ""


def _accepted_unit(channel: str, unit: str) -> str | None:
    token = _unit_token(unit)
    if not token:
        return _DEFAULT_UNITS[channel]
    if "%" in token or token not in _ACCEPTED_UNITS[channel]:
        return None
    if channel == "power":
        return "W"
    if channel == "heart_rate":
        return "bpm"
    if channel == "cadence":
        return "rpm"
    return unit


def select_series_columns(payload: Any) -> dict[str, SeriesColumn]:
    """Pick the dashboard columns that correspond to the stream channels."""
    grouped: dict[str, list[tuple[int, int, str, str, int]]] = {channel: [] for channel in _CHANNEL_NAMES}
    for name, unit, index in _metric_rows(payload):
        normalized = _normalize_name(name)
        if normalized in _TIME_NAMES:
            continue
        for channel, (preferred, fallback) in _CHANNEL_NAMES.items():
            if normalized in preferred:
                rank = (0, preferred.index(normalized))
            elif normalized in fallback:
                rank = (1, fallback.index(normalized))
            else:
                continue
            accepted = _accepted_unit(channel, unit)
            if accepted is None:
                continue
            grouped[channel].append((rank[0], rank[1], name, accepted, index))
    selected: dict[str, SeriesColumn] = {}
    for channel, candidates in grouped.items():
        if not candidates:
            continue
        _primary, _order, name, unit, index = min(candidates)
        field = _RECORD_FIELDS[channel]
        if channel == "tidal_volume" and _unit_token(unit) in _LITRE_TOKENS:
            field = "tv"
        selected[channel] = SeriesColumn(
            channel=channel,
            name=name,
            unit=unit,
            column_index=index,
            field=field,
        )
    return selected


def _time_column_index(payload: Any) -> int:
    for name, _unit, index in _metric_rows(payload):
        if _normalize_name(name) in _TIME_NAMES:
            return index
    return 0


def _finite(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        number = float(value)
    elif isinstance(value, str):
        try:
            number = float(value)
        except ValueError:
            return None
    else:
        return None
    if not math.isfinite(number):
        return None
    return number


def _column_values(payload: dict[str, Any], index: int) -> list[Any] | None:
    raw_x = payload.get("x")
    column: Any = None
    if isinstance(raw_x, list):
        if 0 <= index < len(raw_x):
            column = raw_x[index]
    elif isinstance(raw_x, dict):
        column = raw_x.get(str(index))
    if not isinstance(column, list):
        return None
    flags = payload.get("x_has_data")
    if isinstance(flags, list) and index < len(flags) and flags[index] is False:
        return None
    return column


def _elapsed_seconds(values: list[float | None]) -> list[int | None]:
    finite = [value for value in values if value is not None]
    if not finite:
        return [None] * len(values)
    scaled = values
    if max(finite) >= 1_000_000_000:
        origin = min(finite)
        scaled = [None if value is None else value - origin for value in values]
    else:
        deltas = [
            right - left
            for left, right in zip(finite, finite[1:], strict=False)
            if right > left
        ]
        if deltas and finite[-1] > 1000:
            deltas.sort()
            median = deltas[len(deltas) // 2]
            if 500 <= median <= 2000:
                scaled = [None if value is None else value / 1000.0 for value in values]
    return [None if value is None else int(round(value)) for value in scaled]


def _inventory(column: SeriesColumn, sample_count: int, total: int) -> dict[str, Any]:
    resolved = resolve_source_unit(column.channel, column.unit)
    if resolved is not None:
        canonical: str | None = resolved.canonical_unit
        scale: int | None = resolved.scale
    else:
        canonical = _CANONICAL_WHEN_UNRESOLVED.get(column.channel)
        scale = 1 if canonical is not None else None
    return {
        "source_unit": column.unit,
        "canonical_unit": canonical,
        "scale": scale,
        "sample_count": sample_count,
        "expected_count": total,
        "coverage_pct": round(sample_count / total * 100, 2) if total else 0.0,
    }


def records_from_series(
    payload: dict[str, Any],
    columns: dict[str, SeriesColumn],
    *,
    time_index: int,
) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
    """Turn an ``/x/`` payload into elapsed-second records and a channel inventory."""
    raw_time = _column_values(payload, time_index)
    length_hint = payload.get("x_length")
    width = len(raw_time) if raw_time is not None else 0
    if isinstance(length_hint, int) and not isinstance(length_hint, bool) and length_hint > width:
        width = length_hint
    for column in columns.values():
        values = _column_values(payload, column.column_index)
        if values is not None:
            width = max(width, len(values))
    if width == 0:
        return [], {}

    if raw_time is None:
        elapsed = list(range(width))
    else:
        parsed_time = [_finite(raw_time[index]) if index < len(raw_time) else None for index in range(width)]
        parsed_elapsed = _elapsed_seconds(parsed_time)
        elapsed = [index if second is None else second for index, second in enumerate(parsed_elapsed)]

    parsed_columns: dict[str, list[float | None]] = {}
    for column in columns.values():
        values = _column_values(payload, column.column_index) or []
        parsed_columns[column.field] = [
            _finite(values[index]) if index < len(values) else None for index in range(width)
        ]

    records: list[dict[str, Any]] = []
    counts = {column.field: 0 for column in columns.values()}
    for index, second in enumerate(elapsed):
        if second < 0:
            continue
        row: dict[str, Any] = {"time": second}
        for field, values in parsed_columns.items():
            value = values[index]
            if value is None:
                continue
            row[field] = value
            counts[field] += 1
        if len(row) > 1:
            records.append(row)

    inventory = {
        column.field: _inventory(column, counts[column.field], len(records))
        for column in columns.values()
        if counts[column.field]
    }
    return records, inventory


def _unavailable(error: httpx.HTTPStatusError | None = None) -> dict[str, Any]:
    if error is not None:
        return unavailable_from_http_error(
            error,
            default_reason=_UNAVAILABLE_REASON,
            source=_SOURCE,
        )
    return {
        "available": False,
        "reason": _UNAVAILABLE_REASON,
        "availability": {
            "state": "unavailable",
            "reason": _UNAVAILABLE_REASON,
            "source": _SOURCE,
        },
    }


async def get_activity_series(client: TymeClient, activity_id: str) -> dict[str, Any]:
    """Load dashboard chart columns for one activity.

    Legacy processed-data routes stay untouched. Callers merge this series
    behind them so an older account that still receives those payloads keeps
    the same samples.
    """
    try:
        config_payload = client.sanitize(await client.get("/metrics-config/"))
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code in {403, 404}:
            return _unavailable(exc)
        raise
    columns = select_series_columns(config_payload)
    if not columns:
        return _unavailable()
    indexes = sorted({_time_column_index(config_payload), *(column.column_index for column in columns.values())})
    try:
        series_payload = client.sanitize(
            await client.get(
                f"/v2/api/activities/{activity_id}/x/",
                params={"metrics": ",".join(str(index) for index in indexes)},
            )
        )
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code in {403, 404}:
            return _unavailable(exc)
        raise
    if not isinstance(series_payload, dict):
        return _unavailable()
    records, inventory = records_from_series(
        series_payload,
        columns,
        time_index=_time_column_index(config_payload),
    )
    if not records:
        return _unavailable()
    return {
        **feature_available(source=_SOURCE),
        "total_records": len(records),
        "channels": inventory,
        "data": records,
    }
