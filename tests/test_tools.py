"""Tests for investigation tool execution (tools.py)."""

import json

import httpx
import pytest
import respx

from alert_triage.config import Settings
from alert_triage.tools import execute_tool


@pytest.fixture
def settings():
    return Settings()


@pytest.fixture
async def http():
    async with httpx.AsyncClient() as client:
        yield client


def _loki_result(streams):
    return {"data": {"result": streams}}


class TestQueryLoki:
    @respx.mock
    async def test_formats_log_lines(self, http, settings):
        respx.get("http://loki:3100/loki/api/v1/query_range").respond(
            json=_loki_result(
                [
                    {
                        "stream": {"container": "sonarr", "job": "docker"},
                        "values": [["1", "line one"], ["2", "line two"]],
                    }
                ]
            )
        )
        result = await execute_tool(
            "query_loki", {"query": '{container="sonarr"}'}, http, settings
        )
        assert result.splitlines() == [
            (
                "2 lines from 1970-01-01T00:00:00Z to 1970-01-01T00:00:00Z "
                "(UTC, oldest first)."
            ),
            "1970-01-01T00:00:00Z [container=sonarr] line one",
            "1970-01-01T00:00:00Z [container=sonarr] line two",
        ]

    @respx.mock
    @pytest.mark.parametrize(
        ("lookback", "expected_seconds"),
        [
            ("1h", 3600),
            ("30m", 1800),
            ("2d", 2 * 86400),
            ("1x", 3600),  # unknown unit falls back to hours
        ],
    )
    async def test_lookback_sets_query_range(
        self, http, settings, lookback, expected_seconds
    ):
        route = respx.get("http://loki:3100/loki/api/v1/query_range").respond(
            json=_loki_result([])
        )
        await execute_tool(
            "query_loki", {"query": "{}", "lookback": lookback}, http, settings
        )
        params = route.calls.last.request.url.params
        span_ns = int(params["end"]) - int(params["start"])
        assert span_ns == expected_seconds * int(1e9)

    async def test_malformed_lookback_returns_error_string(self, http, settings):
        result = await execute_tool(
            "query_loki", {"query": "{}", "lookback": "abc"}, http, settings
        )
        assert result.startswith("Error executing query_loki:")

    @respx.mock
    async def test_empty_result(self, http, settings):
        respx.get("http://loki:3100/loki/api/v1/query_range").respond(
            json=_loki_result([])
        )
        result = await execute_tool("query_loki", {"query": "{}"}, http, settings)
        assert result == "No log lines found for this query."

    @respx.mock
    async def test_limit_keeps_newest_and_says_so(self, http, settings):
        respx.get("http://loki:3100/loki/api/v1/query_range").respond(
            json=_loki_result(
                [{"stream": {"container": "a"}, "values": [["2", "l2"], ["1", "l1"]]}]
            )
        )
        result = await execute_tool(
            "query_loki", {"query": "{}", "limit": 1}, http, settings
        )
        header, *lines = result.splitlines()
        assert lines == ["1970-01-01T00:00:00Z [container=a] l2"]
        assert "Limit of 1 reached" in header

    @respx.mock
    async def test_streams_merged_chronologically_with_utc_timestamps(
        self, http, settings
    ):
        base = 1796457377 * 10**9  # 2026-12-05T07:56:17Z
        # Loki returns each stream newest-first; streams are not interleaved.
        respx.get("http://loki:3100/loki/api/v1/query_range").respond(
            json=_loki_result(
                [
                    {
                        "stream": {"container": "adguard"},
                        "values": [
                            [str(base + 30 * 10**9), "late"],
                            [str(base), "early"],
                        ],
                    },
                    {
                        "stream": {"container": "minecraft"},
                        "values": [[str(base + 15 * 10**9), "middle"]],
                    },
                ]
            )
        )
        result = await execute_tool("query_loki", {"query": "{}"}, http, settings)
        header, *lines = result.splitlines()
        assert lines == [
            "2026-12-05T07:56:17Z [container=adguard] early",
            "2026-12-05T07:56:32Z [container=minecraft] middle",
            "2026-12-05T07:56:47Z [container=adguard] late",
        ]
        assert "Limit of" not in header

    @respx.mock
    async def test_long_output_keeps_oldest_and_newest_lines(self, http, settings):
        values = [[str(i), f"line-{i:03d} " + "x" * 500] for i in range(40, 0, -1)]
        respx.get("http://loki:3100/loki/api/v1/query_range").respond(
            json=_loki_result([{"stream": {"container": "a"}, "values": values}])
        )
        result = await execute_tool("query_loki", {"query": "{}"}, http, settings)
        # Fits under the investigation loop's 4000-char cap, so nothing else
        # is cut off after this.
        assert len(result) < 4000
        _header, *lines = result.splitlines()
        assert "line-001" in lines[0]
        assert "line-040" in lines[-1]
        assert any("lines omitted here" in line for line in lines)
        # Individual lines are capped too.
        assert all(len(line) < 400 for line in lines)

    @respx.mock
    async def test_metric_query_uses_instant_endpoint(self, http, settings):
        range_route = respx.get("http://loki:3100/loki/api/v1/query_range")
        instant_route = respx.get("http://loki:3100/loki/api/v1/query").respond(
            json={
                "data": {
                    "resultType": "vector",
                    "result": [
                        {"metric": {"upstream_type": "main"}, "value": [1, "42"]},
                        {"metric": {"upstream_type": "bootstrap"}, "value": [1, "192"]},
                    ],
                }
            }
        )
        query = 'sum by (upstream_type) (count_over_time({container="adguard"} [15m]))'
        result = await execute_tool("query_loki", {"query": query}, http, settings)
        assert result == (
            '{"upstream_type":"main"} => 42\n{"upstream_type":"bootstrap"} => 192'
        )
        assert instant_route.called
        assert not range_route.called

    @respx.mock
    async def test_metric_query_empty_result(self, http, settings):
        respx.get("http://loki:3100/loki/api/v1/query").respond(
            json={"data": {"resultType": "vector", "result": []}}
        )
        result = await execute_tool(
            "query_loki", {"query": "sum(count_over_time({} [5m]))"}, http, settings
        )
        assert result == "No results for this query."


class TestQueryPrometheus:
    @respx.mock
    async def test_formats_metric_values(self, http, settings):
        respx.get("http://prometheus:9090/api/v1/query").respond(
            json={
                "data": {
                    "result": [{"metric": {"__name__": "up"}, "value": [1234, "1"]}]
                }
            }
        )
        result = await execute_tool("query_prometheus", {"query": "up"}, http, settings)
        assert result == '{"__name__":"up"} => 1'

    @respx.mock
    async def test_empty_result(self, http, settings):
        respx.get("http://prometheus:9090/api/v1/query").respond(
            json={"data": {"result": []}}
        )
        result = await execute_tool("query_prometheus", {"query": "up"}, http, settings)
        assert result == "No results for this query."


class TestGetDockerContainers:
    @respx.mock
    async def test_lists_containers(self, http, settings):
        respx.get("http://docker/containers/json").respond(
            json=[
                {
                    "Names": ["/sonarr"],
                    "State": "running",
                    "Status": "Up 3 days",
                    "Image": "img:1.0",
                }
            ]
        )
        result = await execute_tool("get_docker_containers", {}, http, settings)
        assert result == "sonarr: state=running, status=Up 3 days, image=img:1.0"

    @respx.mock
    async def test_name_filter_serialized(self, http, settings):
        route = respx.get("http://docker/containers/json").respond(json=[])
        result = await execute_tool(
            "get_docker_containers", {"name_filter": "son"}, http, settings
        )
        params = route.calls.last.request.url.params
        assert json.loads(params["filters"]) == {"name": ["son"]}
        assert result == "No containers found matching the filter."


class TestGetAlertDetails:
    @respx.mock
    async def test_formats_alerts(self, http, settings):
        respx.get("http://alertmanager:9093/api/v2/alerts").respond(
            json=[
                {
                    "labels": {"alertname": "DNSDown"},
                    "annotations": {"summary": "DNS is down"},
                    "status": {"state": "active"},
                    "startsAt": "2026-08-19T00:00:00Z",
                }
            ]
        )
        result = await execute_tool("get_alert_details", {}, http, settings)
        assert result == "[active] DNSDown — DNS is down (since 2026-08-19T00:00:00Z)"

    @respx.mock
    async def test_no_alerts(self, http, settings):
        respx.get("http://alertmanager:9093/api/v2/alerts").respond(json=[])
        result = await execute_tool("get_alert_details", {}, http, settings)
        assert result == "No active alerts in Alertmanager."

    @respx.mock
    async def test_excluded_alert_annotated(self, http, settings):
        respx.get("http://alertmanager:9093/api/v2/alerts").respond(
            json=[
                {
                    "labels": {"alertname": "Watchdog"},
                    "annotations": {"summary": "always firing"},
                    "status": {"state": "active"},
                    "startsAt": "2026-08-19T00:00:00Z",
                }
            ]
        )
        result = await execute_tool("get_alert_details", {}, http, settings)
        assert result.endswith("[excluded from triage]")


class TestErrorHandling:
    async def test_unknown_tool(self, http, settings):
        result = await execute_tool("bogus", {}, http, settings)
        assert result == "Unknown tool: bogus"

    @respx.mock
    async def test_http_error_returns_error_string(self, http, settings):
        respx.get("http://prometheus:9090/api/v1/query").respond(status_code=500)
        result = await execute_tool("query_prometheus", {"query": "up"}, http, settings)
        assert result.startswith("Error executing query_prometheus:")
