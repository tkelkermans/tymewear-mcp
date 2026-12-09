"""Dashboard /x/ series parsing."""

from __future__ import annotations

from typing import Any

import httpx
import pytest

from tymewear_mcp.tools.activity_series import (
    get_activity_series,
    records_from_series,
    select_series_columns,
)


def _config() -> dict[str, list[Any]]:
    return {
        "Time": ["s", 0, "line", 0, "", 0],
        "Power": ["N/s/kg", 5, "line", 1, "", 0],
        "Breathing Rate": ["brpm", 6, "line", 2, "", 0],
        "Minute Volume": ["vol/min", 8, "line", 3, "", 0],
        "Tidal Volume": ["volume/br", 9, "line", 4, "", 0],
        "Bike Power": ["Watts", 12, "line", 5, "", 0],
        "Heart Rate": ["bpm", 13, "line", 6, "", 0],
        "Disabled": ["bpm", -1, "line", 7, "", 0],
    }


def test_selects_watt_bike_power_over_specific_force_power() -> None:
    selected = select_series_columns(_config())

    assert selected["power"].name == "Bike Power"
    assert selected["power"].unit == "W"
    assert selected["power"].column_index == 12
    assert selected["ventilation"].column_index == 8
    assert selected["tidal_volume"].field == "tyme_tidal_volume"
    assert "Disabled" not in {column.name for column in selected.values()}


def test_named_watt_power_wins_when_both_power_columns_are_watts() -> None:
    config = _config()
    config["Power"] = ["W", 5, "line", 1, "", 0]

    selected = select_series_columns(config)

    assert selected["power"].name == "Power"
    assert selected["power"].column_index == 5


def test_dict_shaped_series_uses_column_indexes_and_elapsed_time() -> None:
    columns = select_series_columns(_config())
    records, inventory = records_from_series(
        {
            "x_length": 3,
            "x": {
                "0": [0, 1, 2],
                "8": [88.0, 89.0, None],
                "12": [228, 229, 230],
                "13": [140, 141, 142],
            },
        },
        columns,
        time_index=0,
    )

    assert [row["time"] for row in records] == [0, 1, 2]
    assert records[0]["minute_volume"] == 88.0
    assert records[2]["power"] == 230
    assert "minute_volume" not in records[2]
    assert inventory["power"]["canonical_unit"] == "W"
    assert inventory["minute_volume"]["canonical_unit"] == "L/min"
    assert inventory["heart_rate"]["sample_count"] == 3


def test_unix_and_millisecond_clocks_become_elapsed_seconds() -> None:
    columns = select_series_columns({"Heart Rate": ["bpm", 1, "line", 0, "", 0]})
    unix_records, _inventory = records_from_series(
        {"x": [[1_700_000_000, 1_700_000_001, 1_700_000_002], [80, 81, 82]]},
        columns,
        time_index=0,
    )
    milli_records, _milli_inventory = records_from_series(
        {"x": [[0, 1000, 2000], [80, 81, 82]]},
        columns,
        time_index=0,
    )

    assert [row["time"] for row in unix_records] == [0, 1, 2]
    assert [row["time"] for row in milli_records] == [0, 1, 2]


def test_missing_metrics_config_is_unavailable() -> None:
    assert select_series_columns({"note": "not a column"}) == {}


class _Client:
    def __init__(self, responses: dict[str, Any]) -> None:
        self.responses = responses
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def get(self, path: str, **kwargs: Any) -> Any:
        self.calls.append((path, kwargs))
        result = self.responses[path]
        if isinstance(result, Exception):
            raise result
        return result

    @staticmethod
    def sanitize(data: Any) -> Any:
        return data


def _http_error(status: int) -> httpx.HTTPStatusError:
    request = httpx.Request("GET", "https://api.tymewear.com/x")
    response = httpx.Response(status, request=request)
    return httpx.HTTPStatusError("missing", request=request, response=response)


@pytest.mark.asyncio
async def test_get_activity_series_requests_only_selected_columns() -> None:
    client = _Client(
        {
            "/metrics-config/": _config(),
            "/v2/api/activities/activity-1/x/": {
                "x_length": 2,
                "x_has_data": [True] * 14,
                "x": {
                    "0": [0, 1],
                    "6": [30, 31],
                    "8": [70, 71],
                    "9": [200, 201],
                    "12": [210, 220],
                    "13": [120, 121],
                },
            },
        }
    )

    result = await get_activity_series(client, "activity-1")  # type: ignore[arg-type]

    assert result["available"] is True
    assert result["total_records"] == 2
    assert result["data"][1]["power"] == 220
    metrics = client.calls[1][1]["params"]["metrics"].split(",")
    assert metrics[0] == "0"
    assert "12" in metrics
    assert "5" not in metrics


@pytest.mark.asyncio
async def test_series_http_404_is_an_unavailable_capability() -> None:
    client = _Client({"/metrics-config/": _http_error(404)})

    result = await get_activity_series(client, "activity-1")  # type: ignore[arg-type]

    assert result["available"] is False
    assert result["availability"]["reason"] == "activity_series_not_available"
    assert result["availability"]["http_status"] == 404
