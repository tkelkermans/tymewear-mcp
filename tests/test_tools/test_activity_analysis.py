from __future__ import annotations

import importlib
import json
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx
import pytest
from garmin_fit_sdk import Encoder

from tymewear_mcp.client.http import TymeClient

ACTIVITY_ID = "5ca66dc7-c21f-47c6-bd6d-cc7cea8c2b9e"


def _http_error(status: int, detail: str = "private upstream detail") -> httpx.HTTPStatusError:
    request = httpx.Request("GET", "https://api.tymewear.com/private?token=secret")
    response = httpx.Response(status, json={"detail": detail}, request=request)
    return httpx.HTTPStatusError(detail, request=request, response=response)


def _activity(*, duration_seconds: int = 3) -> dict[str, Any]:
    return {
        "id": ACTIVITY_ID,
        "name": "Morning Ride",
        "sport": "2",
        "sport_display": "Bike",
        "type": "0",
        "type_display": "Normal Activity",
        "data_type": "tyme-wear",
        "duration": f"00:00:{duration_seconds:02d}",
        "duration_seconds": duration_seconds,
        "unix_timestamp": 1786271495,
        "time_stamp": "2026-08-09T12:31:35Z",
        "tz_name": "CEST",
        "tz_offset": "2.0",
        "email": "athlete@example.test",
        "user_uuid": "user-private-uuid",
        "account_id": "account-private-uuid",
        "device_serial": "strap-private-serial",
        "callback_url": "https://example.test/callback?token=secret",
        "home_lat": 46.1,
        "home_long": 7.1,
    }


def _profile() -> dict[str, Any]:
    return {
        "id": 99999,
        "email": "athlete@example.test",
        "bike_ve_target_vt1": 58.7,
        "bike_ve_target_bp": 77.6,
        "bike_ve_target_vt2": 114.0,
        "bike_ve_target_vo2max": 158.3,
    }


def _wzd() -> dict[str, Any]:
    return {
        "thresholds_zone": {
            "VT1": {"HR": 131.0, "VE": 60.68, "confidence": "high"},
            "_quality": {"fit_r2": 0.965, "reason": "", "per_threshold_confidence": {"VT1": "high"}},
        },
        "steady_state_intensity": {"VT1": {"power": 132.9}},
        "zone_summary_table": {"Duration [sec]": {"Total": 3.0, "Zone 1": 1.0, "Zone 2": 2.0}},
        "min_max_used": {"HR_max": 179.0, "VE_max": 194.3},
    }


def _fit_bytes(records: list[dict[str, Any]]) -> bytes:
    encoder = Encoder()
    for record in records:
        encoder.write_mesg({"mesg_num": 20, **record})
    return encoder.close()


class ReadOnlyClient:
    def __init__(
        self,
        *,
        activity: Any | None = None,
        profile: Any | None = None,
        processed: Any | None = None,
        new_processed: Any | None = None,
        wzd: Any | None = None,
        fit: bytes | BaseException | None = None,
    ) -> None:
        self.responses = {
            f"/v2/api/activities/{ACTIVITY_ID}/": _activity() if activity is None else activity,
            "/v2/api/profile/": _profile() if profile is None else profile,
            f"/v2/api/activities/{ACTIVITY_ID}/processed-data/": [] if processed is None else processed,
            f"/v2/api/activities/{ACTIVITY_ID}/new-processed-data/": [] if new_processed is None else new_processed,
            f"/v2/api/activities/{ACTIVITY_ID}/workout-zone-detection/": _wzd() if wzd is None else wzd,
        }
        self.fit = _fit_bytes([]) if fit is None else fit
        self.read_paths: list[str] = []
        self.fit_reads: list[str] = []

    async def get(self, path: str, **kwargs: Any) -> Any:
        self.read_paths.append(path)
        if path not in self.responses:
            raise _http_error(404)
        result = self.responses[path]
        if isinstance(result, BaseException):
            raise result
        return result

    async def post_raw(self, path: str, **kwargs: Any) -> httpx.Response:
        self.fit_reads.append(path)
        assert path == "/v2/api/activities/export-fit/"
        assert kwargs == {"json": {"activity_id": ACTIVITY_ID}}
        if isinstance(self.fit, BaseException):
            raise self.fit
        return httpx.Response(200, content=self.fit, headers={"content-type": "application/octet-stream"})

    async def get_raw(self, path: str, **kwargs: Any) -> httpx.Response:
        self.fit_reads.append(path)
        if isinstance(self.fit, BaseException):
            raise self.fit
        return httpx.Response(200, content=self.fit, headers={"content-type": "application/octet-stream"})

    async def post(self, path: str, **kwargs: Any) -> Any:
        raise AssertionError(f"unsupported mutation POST called: {path}, {kwargs}")

    async def patch(self, path: str, **kwargs: Any) -> Any:
        raise AssertionError(f"unsupported mutation PATCH called: {path}, {kwargs}")

    async def delete(self, path: str, **kwargs: Any) -> Any:
        raise AssertionError(f"unsupported mutation DELETE called: {path}, {kwargs}")

    @staticmethod
    def sanitize(data: Any) -> Any:
        return TymeClient.sanitize(data)


async def _analyze(client: ReadOnlyClient, **kwargs: Any) -> dict[str, Any]:
    module = importlib.import_module("tymewear_mcp.tools.activity_analysis")
    analyze = getattr(module, "tw_get_activity_analysis", None)
    assert analyze is not None, "Task 4 requires the unregistered tw_get_activity_analysis callable"
    return await analyze(client, ACTIVITY_ID, **kwargs)


@pytest.mark.parametrize("include_location", ["false", 1, []])
async def test_include_location_requires_a_literal_bool_before_io(include_location: Any) -> None:
    client = ReadOnlyClient()

    with pytest.raises(ValueError, match="include_location must be a boolean"):
        await _analyze(client, include_location=include_location)

    assert client.read_paths == []
    assert client.fit_reads == []


@pytest.mark.parametrize(
    "channels",
    [
        [],
        ["!!!"],
        ["x" * 65],
        [f"channel_{index}" for index in range(33)],
    ],
)
async def test_channel_filters_are_normalized_and_bounded_before_io(channels: list[str]) -> None:
    client = ReadOnlyClient()

    with pytest.raises(ValueError, match="channels"):
        await _analyze(client, channels=channels)

    assert client.read_paths == []
    assert client.fit_reads == []


async def test_selects_each_channel_and_null_sample_independently_by_source_priority() -> None:
    started_at = datetime(2026, 8, 9, 10, 31, 35, tzinfo=timezone.utc)
    client = ReadOnlyClient(
        processed=[
            {"time": 0.2, "ve": 40.0, "hr": None},
            {"time": 1.2, "ve": 41.0, "hr": 151},
            {"time": 2.2, "ve": 42.0, "hr": None},
        ],
        new_processed=[
            {"elapsed_seconds": 0, "heart_rate": 141, "power": 250},
            {"elapsed_seconds": 1, "heart_rate": None, "power": None},
            {"elapsed_seconds": 2, "heart_rate": None, "power": 270},
        ],
        fit=_fit_bytes(
            [
                {"timestamp": started_at, "heart_rate": 131, "power": 230, "cadence": 80},
                {"timestamp": started_at + timedelta(seconds=1), "heart_rate": 132, "power": 231, "cadence": 81},
                {"timestamp": started_at + timedelta(seconds=2), "heart_rate": 133, "power": 232, "cadence": 82},
            ]
        ),
    )

    result = await _analyze(client)

    assert result["raw_samples"]["data"] == [
        {"elapsed_seconds": 0, "ventilation": 40.0, "heart_rate": 141, "power": 250, "cadence": 80},
        {"elapsed_seconds": 1, "ventilation": 41.0, "heart_rate": 151, "power": 231, "cadence": 81},
        {"elapsed_seconds": 2, "ventilation": 42.0, "heart_rate": 133, "power": 270, "cadence": 82},
    ]
    assert result["channels"]["ventilation"]["source"] == "processed_data"
    assert result["channels"]["heart_rate"]["source"] == "mixed"
    assert result["channels"]["heart_rate"]["provenance"]["selected_sample_counts"] == {
        "processed_data": 1,
        "new_processed_data": 1,
        "fit_export": 1,
    }
    assert result["channels"]["power"]["provenance"]["selected_sample_counts"] == {
        "new_processed_data": 2,
        "fit_export": 1,
    }
    assert result["channels"]["cadence"]["source_unit"] == "rpm"
    assert result["channels"]["cadence"]["canonical_unit"] == "rpm"
    assert result["channels"]["cadence"]["scale"] == 1
    assert result["channels"]["cadence"]["sample_count"] == 3
    assert result["channels"]["cadence"]["expected_count"] == 3
    assert result["channels"]["cadence"]["coverage_pct"] == 100.0
    assert result["channels"]["cadence"]["availability"]["state"] == "available"


def test_incompatible_units_are_not_silently_merged() -> None:
    module = importlib.import_module("tymewear_mcp.tools.activity_analysis")
    raw_samples, channels = module._merge_sources(
        {
            "processed_data": {
                "data": [{"time": 0, "ve": 40.0}],
                "channels": {"ve": {"source_unit": "L/min", "canonical_unit": "L/min", "scale": 1}},
            },
            "new_processed_data": {
                "data": [{"time": 1, "ve": 40000.0}],
                "channels": {"ve": {"source_unit": "mL/min", "canonical_unit": None, "scale": None}},
            },
            "fit_export": {"data": [], "channels": {}},
        },
        duration_seconds=2,
        requested_channels=["ventilation"],
        include_location=False,
        offset=0,
        limit=500,
    )

    assert raw_samples["data"] == [{"elapsed_seconds": 0, "ventilation": 40.0}]
    assert channels["ventilation"]["availability"] == {
        "state": "partial",
        "reason": "unit_conflict",
        "source": "processed_data",
    }
    assert channels["ventilation"]["rejected_unit_sample_count"] == 1


def test_unverified_custom_unit_channel_is_not_exposed_as_available() -> None:
    module = importlib.import_module("tymewear_mcp.tools.activity_analysis")
    raw_samples, channels = module._merge_sources(
        {
            "processed_data": {
                "data": [{"time": 0, "custom_metric": 42.0}],
                "channels": {
                    "custom_metric": {
                        "source_unit": "mL/min",
                        "canonical_unit": None,
                        "scale": None,
                    }
                },
            },
            "new_processed_data": {"data": [], "channels": {}},
            "fit_export": {"data": [], "channels": {}},
        },
        duration_seconds=1,
        requested_channels=["custom_metric"],
        include_location=False,
        offset=0,
        limit=500,
    )

    assert raw_samples["data"] == []
    assert channels["custom_metric"]["availability"]["reason"] == "unit_conflict"
    assert channels["custom_metric"]["rejected_unit_sample_count"] == 1


def test_fit_source_unit_spelling_is_retained_after_verified_canonicalization() -> None:
    module = importlib.import_module("tymewear_mcp.tools.activity_analysis")
    raw_samples, channels = module._merge_sources(
        {
            "processed_data": {"data": [], "channels": {}},
            "new_processed_data": {"data": [], "channels": {}},
            "fit_export": {
                "data": [{"elapsed_seconds": 0, "tyme_minute_volume": 42.0}],
                "channels": {
                    "tyme_minute_volume": {
                        "source_unit": "l/min",
                        "canonical_unit": "L/min",
                        "scale": 1,
                    }
                },
            },
        },
        duration_seconds=1,
        requested_channels=["ventilation"],
        include_location=False,
        offset=0,
        limit=500,
    )

    assert raw_samples["data"] == [{"elapsed_seconds": 0, "ventilation": 42.0}]
    assert channels["ventilation"]["source_unit"] == "l/min"
    assert channels["ventilation"]["canonical_unit"] == "L/min"
    assert channels["ventilation"]["scale"] == 1
    assert channels["ventilation"]["availability"]["state"] == "available"


@pytest.mark.parametrize(
    "unsafe_scale",
    [pytest.param(float("inf"), id="infinity"), pytest.param(10**10000, id="huge_integer")],
)
def test_unsafe_unit_metadata_and_nonfinite_scale_are_contained(unsafe_scale: int | float) -> None:
    module = importlib.import_module("tymewear_mcp.tools.activity_analysis")
    _, channels = module._merge_sources(
        {
            "processed_data": {
                "data": [{"time": 0, "hr": 140}],
                "channels": {
                    "hr": {
                        "source_unit": "https://example.test/token\nsecret",
                        "canonical_unit": "/private/tmp/unit",
                        "scale": unsafe_scale,
                    }
                },
            },
            "new_processed_data": {"data": [], "channels": {}},
            "fit_export": {"data": [], "channels": {}},
        },
        duration_seconds=1,
        requested_channels=["heart_rate"],
        include_location=False,
        offset=0,
        limit=500,
    )

    metadata = channels["heart_rate"]
    assert metadata["source_unit"] is None
    assert metadata["canonical_unit"] == "bpm"
    assert metadata["scale"] is None
    assert metadata["availability"]["state"] == "partial"
    assert metadata["availability"]["reason"] == "unsafe_unit_metadata"
    json.dumps(metadata, allow_nan=False)
    serialized = repr(metadata)
    assert "example.test" not in serialized
    assert "/private/tmp" not in serialized
    assert "secret" not in serialized


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {
            "available": True,
            "availability": {"state": "unavailable", "reason": "not_available", "source": "upstream"},
        },
        {
            "available": False,
            "availability": {"state": "available", "reason": "data_available", "source": "upstream"},
        },
    ],
)
def test_malformed_or_contradictory_capability_payload_is_unavailable(payload: dict[str, Any]) -> None:
    module = importlib.import_module("tymewear_mcp.tools.activity_analysis")

    assert module._capability(payload, source="processed_data", failure_reason="request_failed") == {
        "state": "unavailable",
        "reason": "malformed_upstream_payload",
        "source": "processed_data",
    }
    assert module._usable_dict(payload) == {}


def test_valid_available_empty_series_remains_usable_without_channels() -> None:
    module = importlib.import_module("tymewear_mcp.tools.activity_analysis")
    payload = {
        "available": True,
        "availability": {"state": "available", "reason": "data_available", "source": "processed_data"},
        "data": [],
        "channels": {},
    }

    assert module._capability(payload, source="processed_data", failure_reason="request_failed")["state"] == "available"
    assert module._usable_dict(payload) == payload


async def test_malformed_available_series_payloads_are_not_reported_green(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = importlib.import_module("tymewear_mcp.tools.activity_analysis")

    async def missing_series(*args: Any, **kwargs: Any) -> dict[str, Any]:
        return {"available": True}

    async def wrong_series(*args: Any, **kwargs: Any) -> dict[str, Any]:
        return {
            "available": True,
            "availability": {
                "state": "available",
                "reason": "data_available",
                "source": "fit_export",
            },
            "data": "not-a-series",
            "channels": {},
        }

    monkeypatch.setattr(module, "get_processed_data", missing_series)
    monkeypatch.setattr(module, "_decode_complete_fit", wrong_series)

    result = await _analyze(ReadOnlyClient())

    assert result["capabilities"]["processed_data"] == {
        "state": "unavailable",
        "reason": "malformed_upstream_payload",
        "source": "processed_data",
    }
    assert result["capabilities"]["fit_export"] == {
        "state": "unavailable",
        "reason": "malformed_upstream_payload",
        "source": "fit_export",
    }


async def test_fit_only_analysis_remains_available_when_processed_sources_are_missing() -> None:
    started_at = datetime(2026, 8, 9, 10, 31, 35, tzinfo=timezone.utc)
    client = ReadOnlyClient(
        processed=_http_error(404),
        new_processed=_http_error(404),
        fit=_fit_bytes([{"timestamp": started_at, "heart_rate": 142, "power": 275, "cadence": 88}]),
    )

    result = await _analyze(client, channels=["heart_rate", "power", "cadence"])

    assert result["capabilities"]["processed_data"]["state"] == "unavailable"
    assert result["capabilities"]["new_processed_data"]["state"] == "unavailable"
    assert result["capabilities"]["fit_export"]["state"] == "available"
    assert result["raw_samples"]["data"] == [
        {"elapsed_seconds": 0, "heart_rate": 142, "power": 275, "cadence": 88}
    ]
    assert all(result["channels"][name]["source"] == "fit_export" for name in ("heart_rate", "power", "cadence"))


async def test_wzd_summary_stays_available_without_processed_fit_or_raw_zone_labels() -> None:
    client = ReadOnlyClient(
        processed=_http_error(404),
        new_processed=_http_error(404),
        fit=_http_error(404),
    )

    result = await _analyze(client)

    assert result["capabilities"]["workout_zone_detection"]["state"] == "available"
    assert result["summary"]["thresholds"]["VT1"]["ve"] == 60.68
    assert result["summary"]["model_quality"]["fit_r2"] == 0.965
    assert result["raw_samples"]["data"] == []
    assert result["breakpoints"] != result["raw_samples"]
    assert result["capabilities"]["raw_zone_labels"] == {
        "state": "not_computed",
        "reason": "raw_zone_labels_not_reported",
        "source": "workout_zone_detection",
    }
    assert "zone_label" not in result["channels"]


async def test_optional_raw_zone_labels_do_not_force_top_level_partial() -> None:
    result = await _analyze(ReadOnlyClient())

    assert result["capabilities"]["raw_zone_labels"]["state"] == "not_computed"
    assert result["availability"] == {
        "state": "available",
        "reason": "analysis_available",
        "source": "activity_analysis",
    }


def test_wzd_times_zone_is_elapsed_axis_not_raw_zone_labels() -> None:
    module = importlib.import_module("tymewear_mcp.tools.activity_analysis")

    result = module._raw_zone_labels_capability({"times_zone": [0, 1, 2]})

    assert result == {
        "state": "not_computed",
        "reason": "raw_zone_labels_not_reported",
        "source": "workout_zone_detection",
    }


async def test_raw_zone_label_reason_reflects_unavailable_wzd_source() -> None:
    result = await _analyze(ReadOnlyClient(wzd=_http_error(404)))

    assert result["capabilities"]["workout_zone_detection"]["state"] == "unavailable"
    assert result["capabilities"]["raw_zone_labels"] == {
        "state": "unavailable",
        "reason": "workout_zone_detection_unavailable",
        "source": "workout_zone_detection",
    }


async def test_requested_missing_channel_is_explicit_and_not_inferred_from_other_arrays() -> None:
    client = ReadOnlyClient(
        processed=[{"time": 0, "ve": 40.0}, {"time": 1, "ve": 41.0}],
        new_processed=[],
        fit=_fit_bytes([]),
    )

    result = await _analyze(client, channels=["ventilation", "heart_rate"])

    assert result["channels"]["heart_rate"] == {
        "source": None,
        "source_unit": None,
        "canonical_unit": "bpm",
        "scale": None,
        "sample_count": 0,
        "expected_count": 3,
        "coverage_pct": 0.0,
        "provenance": {
            "selection": "per_channel_per_elapsed_second",
            "source_priority": ["processed_data", "new_processed_data", "activity_series", "fit_export"],
            "selected_sample_counts": {},
            "fields": {},
        },
        "availability": {
            "state": "unavailable",
            "reason": "requested_channel_not_available",
            "source": "activity_analysis",
        },
        "detail": (
            "No heart_rate samples were found in processed data, new processed data, "
            "the activity series, or the FIT export."
        ),
    }
    assert result["summary"]["raw_channel_completeness"]["channels"]["heart_rate"]["state"] == "unknown"


async def test_requested_channels_do_not_emit_elapsed_only_rows_from_unrequested_channels() -> None:
    started_at = datetime(2026, 8, 9, 10, 31, 35, tzinfo=timezone.utc)
    client = ReadOnlyClient(
        processed=[{"time": 0, "ve": 40.0}],
        new_processed=[],
        fit=_fit_bytes(
            [
                {"timestamp": started_at, "power": 230},
                {"timestamp": started_at + timedelta(seconds=1), "power": 231},
                {"timestamp": started_at + timedelta(seconds=2), "power": 232},
            ]
        ),
    )

    result = await _analyze(client, channels=["ventilation"])

    assert result["raw_samples"]["total_records"] == 1
    assert result["raw_samples"]["data"] == [{"elapsed_seconds": 0, "ventilation": 40.0}]


async def test_paginates_sorted_observed_union_after_merge_and_reports_filtered_outliers() -> None:
    started_at = datetime(2026, 8, 9, 10, 31, 35, tzinfo=timezone.utc)
    client = ReadOnlyClient(
        activity=_activity(duration_seconds=4),
        processed=[
            {"time": -1, "ve": 99.0},
            {"time": 0, "ve": 40.0},
            {"time": 2, "ve": 42.0},
            {"time": 75609, "ve": 100.0},
        ],
        new_processed=[],
        fit=_fit_bytes(
            [
                {"timestamp": started_at, "power": 230},
                {"timestamp": started_at + timedelta(seconds=1), "power": 231},
                {"timestamp": started_at + timedelta(seconds=2), "power": 232},
                {"timestamp": started_at + timedelta(seconds=3), "power": 233},
            ]
        ),
    )

    result = await _analyze(client, offset=1, limit=2)

    assert result["raw_samples"]["total_records"] == 4
    assert result["raw_samples"]["returned_records"] == 2
    assert result["raw_samples"]["data"] == [
        {"elapsed_seconds": 1, "power": 231},
        {"elapsed_seconds": 2, "ventilation": 42.0, "power": 232},
    ]
    assert result["raw_samples"]["next_offset"] == 3
    assert result["raw_samples"]["timeline"] == {
        "policy": "sorted_observed_seconds",
        "expected_count": 4,
        "observed_count": 4,
        "missing_expected_count": 0,
        "discarded_negative_count": 1,
        "discarded_after_duration_count": 1,
        "duration_tolerance_seconds": 2,
    }
    assert "75609" not in str(result["raw_samples"]["data"])


async def test_coverage_is_capped_and_tolerated_tail_samples_are_counted() -> None:
    client = ReadOnlyClient(
        activity=_activity(duration_seconds=3),
        processed=[{"time": second, "ve": 40.0 + second} for second in range(5)],
        new_processed=[],
        fit=_fit_bytes([]),
    )

    result = await _analyze(client, channels=["ventilation"])

    metadata = result["channels"]["ventilation"]
    assert metadata["sample_count"] == 5
    assert metadata["expected_count"] == 3
    assert metadata["coverage_pct"] == 100.0
    assert metadata["accepted_tail_count"] == 2


async def test_tolerated_tail_samples_do_not_fill_expected_duration_gaps() -> None:
    result = await _analyze(
        ReadOnlyClient(
            activity=_activity(duration_seconds=2),
            processed=[{"time": 2, "ve": 42.0}, {"time": 3, "ve": 43.0}],
            new_processed=[],
            fit=_fit_bytes([]),
        ),
        channels=["ventilation"],
    )

    metadata = result["channels"]["ventilation"]
    assert metadata["sample_count"] == 2
    assert metadata["accepted_tail_count"] == 2
    assert metadata["coverage_pct"] == 0.0
    assert metadata["availability"]["state"] == "partial"
    assert metadata["availability"]["reason"] == "channel_samples_have_gaps"
    assert result["raw_samples"]["timeline"]["missing_expected_count"] == 2


async def test_same_source_same_second_collision_is_deterministic() -> None:
    client = ReadOnlyClient(
        processed=[
            {"time": 0.1, "hr": 140},
            {"time": 0.4, "heart_rate": 199},
        ],
        new_processed=[],
        fit=_fit_bytes([]),
    )

    result = await _analyze(client, channels=["heart_rate"])

    assert result["raw_samples"]["data"] == [{"elapsed_seconds": 0, "heart_rate": 140}]
    assert result["merge_policy"]["same_source_collision"] == "first_non_null_by_record_then_field"


async def test_location_requires_opt_in_and_never_exposes_nonanalytic_sensitive_fields() -> None:
    processed = [
        {
            "time": 0,
            "ve": 40.0,
            "position_lat": 123456,
            "position_long": 654321,
            "home_lat": 46.1,
            "home_long": 7.1,
            "signed_url": "https://s3.example.test/private.fit?token=secret",
            "temp_path": "/private/tmp/private.fit",
            "raw_bytes": b"private-fit",
        }
    ]
    profile = {**_profile(), "bike_ve_target_vt1": "athlete@example.test"}
    wzd = _wzd()
    wzd["min_max_used"] = {
        "HR_max": 179.0,
        "callback_url": "https://example.test/callback?token=secret",
    }
    hidden = await _analyze(
        ReadOnlyClient(processed=processed, new_processed=[], fit=_fit_bytes([]), profile=profile, wzd=wzd)
    )
    visible = await _analyze(
        ReadOnlyClient(processed=processed, new_processed=[], fit=_fit_bytes([]), profile=profile, wzd=wzd),
        include_location=True,
    )

    assert "position_lat" not in hidden["channels"]
    assert visible["raw_samples"]["data"][0]["position_lat"] == 123456
    assert visible["raw_samples"]["data"][0]["position_long"] == 654321
    serialized = repr(visible)
    for private_value in (
        "athlete@example.test",
        "user-private-uuid",
        "account-private-uuid",
        "strap-private-serial",
        "callback",
        "home_lat",
        "home_long",
        "signed_url",
        "s3.example.test",
        "temp_path",
        "/private/tmp",
        "private-fit",
        "token=secret",
    ):
        assert private_value not in serialized


@pytest.mark.parametrize("bad_duration", [-1, float("nan"), "2"])
def test_invalid_zone_durations_have_stable_not_computed_capability(bad_duration: Any) -> None:
    module = importlib.import_module("tymewear_mcp.tools.activity_analysis")

    result = module._zone_reconciliation(
        {"Duration [sec]": {"Total": 3.0, "Zone 1": bad_duration}},
        3.0,
    )

    assert result["availability"] == {
        "state": "not_computed",
        "reason": "invalid_zone_durations",
        "source": "workout_zone_detection",
    }
    assert result["within_tolerance"] is None
    json.dumps(result, allow_nan=False)


def test_zone_derived_totals_must_remain_within_json_safe_numeric_bound() -> None:
    module = importlib.import_module("tymewear_mcp.tools.activity_analysis")
    safe_individual = 9_000_000_000_000_000

    result = module._zone_reconciliation(
        {
            "Duration [sec]": {
                "Total": safe_individual,
                "Zone 1": safe_individual,
                "Zone 2": safe_individual,
            }
        },
        safe_individual,
    )

    assert result["availability"] == {
        "state": "not_computed",
        "reason": "invalid_zone_durations",
        "source": "workout_zone_detection",
    }
    assert result["within_tolerance"] is None
    json.dumps(result, allow_nan=False)


async def test_unproven_processed_zone_fields_are_not_exposed_as_raw_channels() -> None:
    result = await _analyze(
        ReadOnlyClient(
            processed=[{"time": 0, "ve": 40.0, "zone": 2, "zone_label": 2}],
            new_processed=[],
            fit=_fit_bytes([]),
        )
    )

    assert "zone" not in result["channels"]
    assert "zone_label" not in result["channels"]
    assert result["capabilities"]["raw_zone_labels"]["state"] == "not_computed"


async def test_august9_timestamps_and_zone_seconds_reconcile_with_inclusive_tolerance() -> None:
    activity = _activity(duration_seconds=3231)
    wzd = _wzd()
    wzd["zone_summary_table"] = {
        "Duration [sec]": {"Total": 3230.0, "Zone 1": 848.0, "Zone 2": 1100.0, "Zone 3": 1281.0}
    }
    client = ReadOnlyClient(activity=activity, wzd=wzd, fit=_http_error(404))

    result = await _analyze(client)

    assert result["timestamps"]["utc"] == "2026-08-09T10:31:35Z"
    assert result["timestamps"]["local"] == "2026-08-09T12:31:35+02:00"
    assert result["timestamps"]["consistency"] == {"state": "conflict", "delta_seconds": 7200}
    assert result["summary"]["zones"]["reconciliation"] == {
        "availability": {
            "state": "available",
            "reason": "zone_duration_reconciled",
            "source": "workout_zone_detection",
        },
        "duration_seconds": 3231.0,
        "categorized_seconds": 3229.0,
        "uncategorized_seconds": 2.0,
        "uncategorized_method": "duration_minus_categorized",
        "reconciled_seconds": 3231.0,
        "delta_seconds": 0.0,
        "tolerance_seconds": 2,
        "comparison": "absolute_delta_lte",
        "within_tolerance": True,
    }


async def test_extreme_and_nonfinite_numerics_are_isolated_and_result_is_strict_json() -> None:
    huge = 10**10000
    activity = {
        **_activity(duration_seconds=3),
        "duration_seconds": float("nan"),
        "kcal_expenditure": float("inf"),
        "unix_timestamp": huge,
        "tz_offset": huge,
        "new_zone_vt1": "00:01",
        "new_zone_vt1_metrics": [None] * 12 + [huge] + [None] * 11 + [huge],
        "_omitted_fields": {"ext_hr": {"length": huge}},
    }
    profile = {**_profile(), "bike_ve_target_vt1": float("nan")}
    wzd = _wzd()
    wzd["thresholds_zone"]["VT1"]["VE"] = float("inf")
    wzd["zone_summary_table"] = {"Duration [sec]": {"Total": 3.0, "Zone 1": float("nan")}}
    client = ReadOnlyClient(
        activity=activity,
        profile=profile,
        wzd=wzd,
        processed=[
            {"time": huge, "ve": 99.0},
            {"time": 0, "ve": float("nan")},
            {"time": 1, "hr": 140},
        ],
        new_processed=[],
        fit=_fit_bytes([]),
    )

    try:
        result = await _analyze(client)
    except OverflowError:
        pytest.fail("one extreme numeric aborted the complete analysis")

    assert result["raw_samples"]["data"] == [{"elapsed_seconds": 1, "heart_rate": 140}]
    assert "duration_seconds" not in result["identity"]
    assert result["summary"]["raw_channel_completeness"]["channels"]["heart_rate"] == {
        "state": "unknown",
        "sample_count": None,
        "source_path": "activity.ext_hr",
        "method": "not_reported",
    }
    json.dumps(result, allow_nan=False)


async def test_source_controlled_names_are_bounded_and_sanitized_recursively() -> None:
    oversized = "x" * 300
    email_key = "athlete@example.test"
    wzd = _wzd()
    wzd["thresholds_zone"]["_quality"]["per_threshold_confidence"] = {
        "VT1": "high",
        email_key: "high",
        oversized: "high",
    }
    wzd["zone_summary_table"] = {
        "Duration [sec]": {
            "Total": 3.0,
            "Zone 1": 3.0,
            f"Zone {email_key}": 1.0,
            f"Zone {oversized}": 1.0,
        }
    }
    result = await _analyze(
        ReadOnlyClient(
            wzd=wzd,
            processed=[{"time": 0, "ve": 40.0, email_key: 1, oversized: 2}],
            new_processed=[],
            fit=_fit_bytes([]),
        )
    )

    serialized = repr(result)
    assert email_key not in serialized
    assert oversized not in serialized
    assert set(result["channels"]) == {"ventilation"}
    assert set(result["summary"]["model_quality"]["per_threshold_confidence"]) == {"VT1"}
    assert set(result["summary"]["zones"]["reported"]) == {"Zone 1"}


async def test_upstream_failures_are_isolated_and_raw_errors_are_not_returned() -> None:
    private_error = RuntimeError("/private/tmp/file.fit?X-Amz-Signature=secret")
    client = ReadOnlyClient(
        activity=private_error,
        profile=private_error,
        processed=private_error,
        new_processed=_http_error(403),
        wzd=private_error,
        fit=private_error,
    )

    result = await _analyze(client, channels=["heart_rate"])

    assert result["activity_id"] == ACTIVITY_ID
    assert result["raw_samples"]["data"] == []
    assert result["capabilities"]["activity_detail"]["reason"] == "upstream_request_failed"
    assert result["capabilities"]["new_processed_data"]["state"] == "permission_denied"
    assert result["capabilities"]["fit_export"]["reason"] == "fit_export_failed"
    serialized = repr(result)
    assert "/private/tmp" not in serialized
    assert "X-Amz-Signature" not in serialized
    assert "secret" not in serialized


def test_nested_threshold_metrics_and_breakpoints_use_safe_projection() -> None:
    module = importlib.import_module("tymewear_mcp.tools.activity_analysis")
    private_url = "https://example.test/callback?token=secret"

    thresholds = module._safe_thresholds(
        {
            "VT1": {
                "ve": private_url,
                "hr": 131,
                "metrics": {
                    "ve": {"value": private_url, "canonical_unit": "L/min"},
                    "hr": {"value": 131, "canonical_unit": "bpm"},
                },
            }
        }
    )
    project_breakpoints = getattr(module, "_safe_breakpoints", None)
    assert project_breakpoints is not None, "breakpoints require an explicit nested projection"
    breakpoints = project_breakpoints(
        {
            "vt1": {
                "availability": {"state": "available", "reason": "threshold_detected", "source": "safe"},
                "time": "1:02",
                "time_seconds": 62,
                "displayed_power_w": 250,
                "metrics": {
                    "elapsed": {"value": 62, "canonical_unit": "s", "source_path": private_url},
                    "secret": private_url,
                },
            }
        }
    )

    assert thresholds["VT1"]["metrics"] == {
        "hr": {"value": 131, "canonical_unit": "bpm"},
    }
    assert breakpoints["vt1"]["time_seconds"] == 62
    assert breakpoints["vt1"]["metrics"] == {
        "elapsed": {"value": 62, "canonical_unit": "s"},
    }
    assert private_url not in repr(thresholds)
    assert private_url not in repr(breakpoints)


def test_dashboard_fit_units_are_accepted_without_rescaling() -> None:
    module = importlib.import_module("tymewear_mcp.tools.activity_analysis")
    raw_samples, channels = module._merge_sources(
        {
            "processed_data": {"data": [], "channels": {}},
            "new_processed_data": {"data": [], "channels": {}},
            "fit_export": {
                "data": [
                    {
                        "elapsed_seconds": 899,
                        "tyme_minute_volume": 96.7,
                        "tyme_breath_rate": 38.8,
                        "tyme_tidal_volume": 255.4,
                    }
                ],
                "channels": {
                    "tyme_minute_volume": {"source_unit": "vol/min", "canonical_unit": None, "scale": None},
                    "tyme_breath_rate": {"source_unit": "brpm", "canonical_unit": None, "scale": None},
                    "tyme_tidal_volume": {"source_unit": "vol/br", "canonical_unit": None, "scale": None},
                },
            },
        },
        duration_seconds=3672,
        requested_channels=["ventilation", "breathing_rate", "tidal_volume"],
        include_location=False,
        offset=0,
        limit=10,
    )

    assert raw_samples["data"] == [
        {
            "elapsed_seconds": 899,
            "ventilation": 96.7,
            "breathing_rate": 38.8,
            "tidal_volume": 255.4,
        }
    ]
    assert channels["ventilation"]["availability"]["reason"] == "channel_samples_have_gaps"
    assert channels["ventilation"]["canonical_unit"] == "L/min"
    assert channels["ventilation"]["dashboard_unit"] == "vol/min"
    assert channels["ventilation"]["scale"] == 1
    assert channels["breathing_rate"]["canonical_unit"] == "breaths/min"
    assert channels["breathing_rate"]["dashboard_unit"] == "brpm"
    assert channels["tidal_volume"]["canonical_unit"] == "vol/breath"
    assert channels["tidal_volume"]["dashboard_unit"] == "vol/breath"
    assert "rejected_unit_sample_count" not in channels["ventilation"]


def test_unrecognized_unit_names_the_unit_when_nothing_is_usable() -> None:
    module = importlib.import_module("tymewear_mcp.tools.activity_analysis")
    raw_samples, channels = module._merge_sources(
        {
            "processed_data": {
                "data": [{"time": 0, "ve": 40.0}],
                "channels": {"ve": {"source_unit": "furlongs/min", "canonical_unit": None, "scale": None}},
            },
            "new_processed_data": {"data": [], "channels": {}},
            "fit_export": {"data": [], "channels": {}},
        },
        duration_seconds=1,
        requested_channels=["ventilation"],
        include_location=False,
        offset=0,
        limit=10,
    )

    assert raw_samples["data"] == []
    assert channels["ventilation"]["availability"]["reason"] == "unrecognized_unit"
    assert "furlongs/min" in channels["ventilation"]["detail"]
    assert channels["ventilation"]["sample_count"] == 0


def _dashboard_fit() -> bytes:
    developer_data_id = {
        "mesg_num": 207,
        "developer_data_index": 0,
        "application_id": [7] * 16,
    }
    descriptions = [
        (0, "tyme_minute_volume", "vol/min"),
        (1, "tyme_breath_rate", "brpm"),
        (2, "tyme_tidal_volume", "vol/br"),
    ]
    encoder = Encoder()
    for number, name, units in descriptions:
        encoder.add_developer_field(
            number,
            developer_data_id,
            {
                "mesg_num": 206,
                "developer_data_index": 0,
                "field_definition_number": number,
                "fit_base_type_id": 136,
                "field_name": name,
                "units": units,
            },
        )
    encoder.write_mesg(developer_data_id)
    for number, name, units in descriptions:
        encoder.write_mesg(
            {
                "mesg_num": 206,
                "developer_data_index": 0,
                "field_definition_number": number,
                "fit_base_type_id": 136,
                "field_name": name,
                "units": units,
            }
        )
    started = datetime(2026, 11, 14, 14, 7, tzinfo=timezone.utc)
    encoder.write_mesg(
        {
            "mesg_num": 19,
            "timestamp": started + timedelta(seconds=120),
            "start_time": started,
            "total_elapsed_time": 120.0,
            "total_timer_time": 120.0,
            "avg_power": 217,
        }
    )
    encoder.write_mesg(
        {
            "mesg_num": 20,
            "timestamp": started,
            "heart_rate": 139,
            "power": 217,
            "cadence": 90,
            "developer_fields": {0: 80.7, 1: 38.6, 2: 209.6},
        }
    )
    encoder.write_mesg(
        {
            "mesg_num": 20,
            "timestamp": started + timedelta(seconds=1),
            "heart_rate": 140,
            "power": 220,
            "cadence": 91,
            "developer_fields": {0: 96.7, 1: 38.8, 2: 255.4},
        }
    )
    return encoder.close()


async def test_dashboard_fit_units_reach_the_stream() -> None:
    from tymewear_mcp.tools.activity_stream import tw_get_activity_intervals, tw_get_activity_stream

    client = ReadOnlyClient(
        activity=_activity(duration_seconds=2),
        processed=[],
        new_processed=[],
        fit=_dashboard_fit(),
    )
    stream = await tw_get_activity_stream(client, ACTIVITY_ID, limit=10)
    intervals = await tw_get_activity_intervals(client, ACTIVITY_ID, detect="laps")

    assert stream["availability"]["state"] == "available"
    assert stream["summary"]["ventilation"]["min"] == pytest.approx(80.7, abs=0.05)
    assert stream["summary"]["ventilation"]["max"] == pytest.approx(96.7, abs=0.05)
    assert stream["summary"]["tidal_volume"]["max"] == pytest.approx(255.4, abs=0.05)
    assert stream["summary"]["heart_rate"]["min"] == pytest.approx(139, abs=0.05)
    assert stream["summary"]["power"]["min"] == pytest.approx(217, abs=0.05)
    assert stream["samples"][1]["breathing_rate"] == pytest.approx(38.8, abs=0.05)
    assert stream["samples"][1]["tidal_volume"] == pytest.approx(255.4, abs=0.05)
    assert stream["channels"]["ventilation"]["availability"]["reason"] == "channel_data_available"
    assert intervals["intervals"][0]["source"] == "fit_lap"
    assert intervals["intervals"][0]["end_seconds"] == 120
    assert intervals["intervals"][0]["stats"]["ventilation"]["sample_count"] == 2


def _series_columns() -> list[Any]:
    columns: list[Any] = [None] * 15
    columns[0] = [0, 1, 2]
    columns[5] = [1.1, 1.2, 1.3]  # rejected N/s/kg "Power"
    columns[6] = [39.0, 40.0, 41.0]
    columns[8] = [80.0, 90.0, 96.4]
    columns[9] = [220.0, 222.4, 224.0]
    columns[12] = [200.0, 228.0, 256.0]
    columns[13] = [139.0, 140.0, 141.0]
    columns[14] = [80, 81, 82]
    return columns


def _metrics_config() -> dict[str, list[Any]]:
    return {
        "Time": ["s", 0, "line", 0, "", 0],
        "Power": ["N/s/kg", 5, "line", 1, "", 0],
        "Breathing Rate": ["brpm", 6, "line", 1, "", 0],
        "Minute Volume": ["vol/min", 8, "line", 1, "", 0],
        "Tidal Volume": ["vol/br", 9, "line", 1, "", 0],
        "Bike Power": ["W", 12, "line", 1, "", 0],
        "Heart Rate": ["bpm", 13, "line", 1, "", 0],
        "Cadence": ["rpm", 14, "line", 1, "", 0],
        "VE Reserve": ["%", 20, "line", 9, "", 1],
    }


async def test_dashboard_activity_series_supplies_samples_when_legacy_routes_404() -> None:
    client = ReadOnlyClient(
        processed=_http_error(404),
        new_processed=_http_error(404),
        fit=_http_error(404),
    )
    client.responses["/metrics-config/"] = _metrics_config()
    client.responses[f"/v2/api/activities/{ACTIVITY_ID}/x/"] = {"x_length": 3, "x": _series_columns()}

    result = await _analyze(
        client,
        channels=["ventilation", "breathing_rate", "tidal_volume", "heart_rate", "power", "cadence"],
    )

    assert result["availability"]["state"] == "available"
    assert result["capabilities"]["processed_data"]["http_status"] == 404
    assert result["capabilities"]["activity_series"]["state"] == "available"
    assert result["capabilities"]["fit_export"]["state"] == "unavailable"
    assert [row["ventilation"] for row in result["raw_samples"]["data"]] == [80.0, 90.0, 96.4]
    assert result["raw_samples"]["data"][1]["heart_rate"] == 140.0
    assert result["raw_samples"]["data"][1]["power"] == 228.0
    assert result["raw_samples"]["data"][1]["tidal_volume"] == 222.4
    assert result["raw_samples"]["data"][1]["breathing_rate"] == 40.0
    assert result["channels"]["power"]["source"] == "activity_series"
    assert result["channels"]["tidal_volume"]["canonical_unit"] == "vol/breath"
    assert result["channels"]["ventilation"]["canonical_unit"] == "L/min"


async def test_legacy_processed_samples_still_outrank_the_activity_series() -> None:
    client = ReadOnlyClient(
        processed=[{"time": 0, "ve": 40.0}, {"time": 1, "ve": 41.0}, {"time": 2, "ve": 42.0}],
        new_processed=[],
        fit=_fit_bytes([]),
    )
    client.responses["/metrics-config/"] = _metrics_config()
    client.responses[f"/v2/api/activities/{ACTIVITY_ID}/x/"] = {"x_length": 3, "x": _series_columns()}

    result = await _analyze(client, channels=["ventilation"])

    assert [row["ventilation"] for row in result["raw_samples"]["data"]] == [40.0, 41.0, 42.0]
    assert result["channels"]["ventilation"]["source"] == "processed_data"
