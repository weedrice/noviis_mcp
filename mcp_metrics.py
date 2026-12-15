"""Fixed-cardinality Prometheus text exposition for the single-worker MCP service."""
from __future__ import annotations

import gc
import os
from pathlib import Path
import time


class _Latency:
    """One cumulative histogram shared by all operations of a given kind."""

    bounds = (0.01, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30)

    def __init__(self) -> None:
        self.counts = [0] * len(self.bounds)
        self.count = 0
        self.total = 0.0

    def observe(self, seconds: float) -> None:
        self.count += 1
        self.total += seconds
        for i, bound in enumerate(self.bounds):
            if seconds <= bound:
                self.counts[i] += 1

    def samples(self, name: str) -> list[str]:
        return [
            f"# TYPE {name} histogram",
            *(f'{name}_bucket{{le="{bound}"}} {count}' for bound, count in zip(self.bounds, self.counts)),
            f'{name}_bucket{{le="+Inf"}} {self.count}',
            f"{name}_count {self.count}",
            f"{name}_sum {self.total}",
        ]


def _resident_bytes() -> int | None:
    # ru_maxrss is a high water mark and cannot stand in for current RSS.
    try:
        pages = int(Path("/proc/self/statm").read_text(encoding="ascii").split()[1])
        return pages * os.sysconf("SC_PAGE_SIZE")
    except (OSError, AttributeError, ValueError, IndexError):
        return None


def _start_time() -> float:
    try:
        # Field 22 follows the parenthesized process name, which can contain spaces.
        fields = Path("/proc/self/stat").read_text(encoding="ascii").rsplit(")", 1)[1].split()
        uptime = float(Path("/proc/uptime").read_text(encoding="ascii").split()[0])
        return time.time() - uptime + int(fields[19]) / os.sysconf("SC_CLK_TCK")
    except (OSError, AttributeError, ValueError, IndexError):
        return time.time()


def _outcomes() -> dict[str, int]:
    return {"success": 0, "error": 0}


class Metrics:
    """Updates and snapshots are synchronous on the application's event loop."""

    def __init__(self) -> None:
        self.start_time = _start_time()
        self.tools = {"unknown": _outcomes()}
        self.tool_latency = _Latency()
        self.backend = _outcomes()
        self.backend_latency = _Latency()
        self.backend_timeouts = 0
        self.cache = {"hit": 0, "miss": 0}
        self.rejections = dict.fromkeys(("rate_limit", "concurrency", "body_size", "timeout"), 0)

    def register_tools(self, names: frozenset[str]) -> None:
        for name in sorted(names):
            self.tools.setdefault(name, _outcomes())

    def observe_tool(self, name: object, success: bool, seconds: float) -> None:
        # The SDK middleware runs before validation. Never create labels from input.
        tool = name if isinstance(name, str) and name in self.tools else "unknown"
        self.tools[tool]["success" if success else "error"] += 1
        self.tool_latency.observe(seconds)

    def observe_backend(self, outcome: str, seconds: float) -> None:
        self.backend["success" if outcome == "success" else "error"] += 1
        if outcome == "timeout":
            self.backend_timeouts += 1
        self.backend_latency.observe(seconds)

    def render(self, *, active: int, cache_bytes: int) -> str:
        lines = [
            "# TYPE process_start_time_seconds gauge",
            f"process_start_time_seconds {self.start_time}",
            "# TYPE process_cpu_seconds_total counter",
            f"process_cpu_seconds_total {time.process_time()}",
        ]
        rss = _resident_bytes()
        if rss is not None:
            lines += ["# TYPE process_resident_memory_bytes gauge", f"process_resident_memory_bytes {rss}"]
        lines += [
            "# TYPE python_gc_collections_total counter",
            *(f'python_gc_collections_total{{generation="{i}"}} {stats["collections"]}'
              for i, stats in enumerate(gc.get_stats())),
            "# TYPE noviis_mcp_requests_in_flight gauge",
            f"noviis_mcp_requests_in_flight {active}",
            "# TYPE noviis_mcp_rejections_total counter",
            *(f'noviis_mcp_rejections_total{{reason="{key}"}} {value}' for key, value in self.rejections.items()),
            "# TYPE noviis_mcp_board_cache_bytes gauge",
            f"noviis_mcp_board_cache_bytes {cache_bytes}",
            "# TYPE noviis_mcp_board_cache_requests_total counter",
            *(f'noviis_mcp_board_cache_requests_total{{outcome="{key}"}} {value}' for key, value in self.cache.items()),
            "# TYPE noviis_mcp_tool_calls_total counter",
            *(f'noviis_mcp_tool_calls_total{{tool="{tool}",outcome="{key}"}} {value}'
              for tool, counts in self.tools.items() for key, value in counts.items()),
            *self.tool_latency.samples("noviis_mcp_tool_duration_seconds"),
            "# TYPE noviis_mcp_backend_requests_total counter",
            *(f'noviis_mcp_backend_requests_total{{outcome="{key}"}} {value}' for key, value in self.backend.items()),
            "# TYPE noviis_mcp_backend_timeouts_total counter",
            f"noviis_mcp_backend_timeouts_total {self.backend_timeouts}",
            *self.backend_latency.samples("noviis_mcp_backend_duration_seconds"),
        ]
        return "\n".join(lines) + "\n"


metrics = Metrics()
