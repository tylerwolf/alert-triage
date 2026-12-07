"""Tool definitions and execution for alert investigation."""

import json
import time
from datetime import UTC, datetime

import httpx

from .config import Settings

TOOLS = [
    {
        "name": "query_loki",
        "description": (
            "Query container logs via Loki's LogQL API. "
            'Use LogQL syntax, e.g. {container="sonarr"} for all sonarr logs, '
            'or {container="sonarr"} |= "error" to filter. '
            "Returns the newest `limit` log lines from the last `lookback` "
            "period, oldest first, each prefixed with its authoritative UTC "
            "timestamp. Long output is cut in the middle, keeping the oldest "
            "and newest returned lines; a header says when lines were left "
            "out. Log lines are only a sample: to learn how often or when "
            "something happened, send a metric query instead, e.g. "
            'sum by (container) (count_over_time({container=~".+"} |= "timeout" [15m])). '
            "Metric queries (anything not starting with a stream selector) "
            "are evaluated once at the current time, so put the window in the "
            "range selector; `limit` and `lookback` are ignored for them."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": 'LogQL query, e.g. {container="sonarr"} |= "error"',
                },
                "limit": {
                    "type": "integer",
                    "description": "Max log lines to return (default 50)",
                    "default": 50,
                },
                "lookback": {
                    "type": "string",
                    "description": "Time range to search, e.g. '1h', '30m', '6h' (default '1h')",
                    "default": "1h",
                },
            },
            "required": ["query"],
        },
    },
    {
        "name": "query_prometheus",
        "description": (
            "Query Prometheus metrics via PromQL. Supports instant queries. "
            "Use for checking current metric values, e.g. "
            'up{job="blackbox"}, container_memory_usage_bytes, node_cpu_seconds_total.'
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": 'PromQL query, e.g. up{job="blackbox"}',
                }
            },
            "required": ["query"],
        },
    },
    {
        "name": "get_docker_containers",
        "description": (
            "List Docker containers with their status, health, and resource usage. "
            "Can filter by container name. Returns container ID, name, state, status, "
            "and image for each container."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "name_filter": {
                    "type": "string",
                    "description": "Filter containers by name (substring match). Leave empty for all containers.",
                }
            },
            "required": [],
        },
    },
    {
        "name": "get_alert_details",
        "description": (
            "Get current active alerts from Alertmanager. "
            "Returns all firing and pending alerts with their labels, annotations, "
            "and timing information."
        ),
        "input_schema": {"type": "object", "properties": {}, "required": []},
    },
]


# The investigation loop cuts tool output at 4000 characters from the end.
# Loki output is budgeted below that here so the cut is deliberate (middle
# out, oldest and newest lines kept) instead of dropping everything but the
# newest few lines.
LOKI_MAX_CHARS = 3600
LOKI_MAX_LINE_CHARS = 300


def _utc(ts_ns: int) -> str:
    return datetime.fromtimestamp(ts_ns / 1e9, tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _format_loki_logs(data: dict, limit: int) -> str:
    """Merge streams chronologically and fit them to the output budget."""
    entries = []
    for stream in data.get("data", {}).get("result", []):
        container = stream.get("stream", {}).get("container")
        label = f"[container={container}]" if container else "[]"
        for ts, line in stream.get("values", []):
            entries.append((int(ts), label, line))
    if not entries:
        return "No log lines found for this query."
    # Loki returns each stream newest-first; merge them into one timeline.
    entries.sort(key=lambda e: e[0])
    limit_hit = len(entries) >= limit
    entries = entries[-limit:]

    lines = []
    for ts, label, line in entries:
        if len(line) > LOKI_MAX_LINE_CHARS:
            line = line[:LOKI_MAX_LINE_CHARS] + "…"
        lines.append(f"{_utc(ts)} {label} {line}")

    header = (
        f"{len(lines)} lines from {_utc(entries[0][0])} to {_utc(entries[-1][0])} "
        "(UTC, oldest first)."
    )
    if limit_hit:
        header += (
            f" Limit of {limit} reached: older matching lines in the lookback "
            "are NOT shown. Narrow the filter or count with a metric query "
            "before drawing conclusions about what is absent."
        )

    if sum(len(line) + 1 for line in lines) > LOKI_MAX_CHARS:
        half = LOKI_MAX_CHARS // 2
        head, tail = [], []
        used = 0
        for line in lines:
            if used + len(line) + 1 > half:
                break
            head.append(line)
            used += len(line) + 1
        used = 0
        for line in reversed(lines[len(head) :]):
            if used + len(line) + 1 > half:
                break
            tail.append(line)
            used += len(line) + 1
        tail.reverse()
        omitted = len(lines) - len(head) - len(tail)
        lines = [*head, f"... {omitted} lines omitted here ...", *tail]

    return "\n".join([header, *lines])


def _format_loki_metric(data: dict) -> str:
    payload = data.get("data", {})
    results = payload.get("result", [])
    if not results:
        return "No results for this query."
    if payload.get("resultType") == "scalar":
        return str(results[1])
    lines = []
    for r in results:
        metric_str = json.dumps(r.get("metric", {}), separators=(",", ":"))
        lines.append(f"{metric_str} => {r.get('value', [None, None])[1]}")
    return "\n".join(lines)


async def execute_tool(
    name: str, input_data: dict, http: httpx.AsyncClient, settings: Settings
) -> str:
    """Execute a tool call and return the result as a string."""
    try:
        if name == "query_loki":
            query = input_data["query"]
            limit = input_data.get("limit", 50)
            lookback = input_data.get("lookback", "1h")
            unit = lookback[-1]
            value = int(lookback[:-1])
            seconds = value * {"s": 1, "m": 60, "h": 3600, "d": 86400}.get(unit, 3600)
            now_ns = int(time.time() * 1e9)
            start_ns = now_ns - (seconds * int(1e9))
            if not query.lstrip().startswith("{"):
                # Metric query: an instant evaluation gives one number per
                # series, which is what "how many / which kind" needs.
                resp = await http.get(
                    f"{settings.loki_url}/loki/api/v1/query",
                    params={"query": query, "time": str(now_ns)},
                    timeout=15.0,
                )
                resp.raise_for_status()
                return _format_loki_metric(resp.json())
            resp = await http.get(
                f"{settings.loki_url}/loki/api/v1/query_range",
                params={
                    "query": query,
                    "start": str(start_ns),
                    "end": str(now_ns),
                    "limit": str(limit),
                },
                timeout=15.0,
            )
            resp.raise_for_status()
            return _format_loki_logs(resp.json(), limit)

        elif name == "query_prometheus":
            query = input_data["query"]
            resp = await http.get(
                f"{settings.prometheus_url}/api/v1/query",
                params={"query": query},
                timeout=15.0,
            )
            resp.raise_for_status()
            data = resp.json()
            results = data.get("data", {}).get("result", [])
            if not results:
                return "No results for this query."
            lines = []
            for r in results:
                metric = r.get("metric", {})
                val = r.get("value", [None, None])
                metric_str = json.dumps(metric, separators=(",", ":"))
                lines.append(f"{metric_str} => {val[1]}")
            return "\n".join(lines)

        elif name == "get_docker_containers":
            name_filter = input_data.get("name_filter", "")
            params = {}
            if name_filter:
                params["filters"] = json.dumps({"name": [name_filter]})
            transport = httpx.AsyncHTTPTransport(uds=settings.docker_socket)
            async with httpx.AsyncClient(
                transport=transport, base_url="http://docker"
            ) as docker:
                resp = await docker.get("/containers/json", params=params, timeout=10.0)
                resp.raise_for_status()
                containers = resp.json()
            if not containers:
                return "No containers found matching the filter."
            lines = []
            for c in containers:
                names = ", ".join(n.lstrip("/") for n in c.get("Names", []))
                state = c.get("State", "unknown")
                status = c.get("Status", "unknown")
                image = c.get("Image", "unknown")
                lines.append(f"{names}: state={state}, status={status}, image={image}")
            return "\n".join(lines)

        elif name == "get_alert_details":
            resp = await http.get(
                f"{settings.alertmanager_url}/api/v2/alerts", timeout=10.0
            )
            resp.raise_for_status()
            alerts = resp.json()
            if not alerts:
                return "No active alerts in Alertmanager."
            lines = []
            for a in alerts:
                labels = a.get("labels", {})
                annotations = a.get("annotations", {})
                status = a.get("status", {}).get("state", "unknown")
                starts_at = a.get("startsAt", "unknown")
                excluded_note = (
                    " [excluded from triage]"
                    if labels.get("alertname") in settings.excluded_alert_names
                    else ""
                )
                lines.append(
                    f"[{status}] {labels.get('alertname', '?')} — "
                    f"{annotations.get('summary', 'no summary')} "
                    f"(since {starts_at}){excluded_note}"
                )
            return "\n".join(lines)

        else:
            return f"Unknown tool: {name}"

    except Exception as e:
        return f"Error executing {name}: {e}"
