from __future__ import annotations

import asyncio
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

import httpx
from starlette.testclient import TestClient

import cache
import client
from mcp_metrics import Metrics
import test_mcp_sessions as sessions
from tools.annotations import READ_ONLY_TOOLS, WRITE_TOOLS
import transport


class MetricsTest(unittest.TestCase):
    def setUp(self):
        self.metrics = Metrics()
        for module in (sessions.main, client, cache, transport):
            self.enterContext(patch.object(module, "metrics", self.metrics))

    def test_each_exported_family_has_one_nonempty_help_before_its_type(self):
        for rss in (None, 4096):
            with self.subTest(rss=rss), patch("mcp_metrics._resident_bytes", return_value=rss):
                lines = self.metrics.render(active=0, cache_bytes=0).splitlines()
                families = [line.split()[2] for line in lines if line.startswith("# TYPE ")]
                descriptions = [line.split(maxsplit=3) for line in lines if line.startswith("# HELP ")]
                self.assertEqual(len(set(families)), len(families))
                self.assertEqual([parts[2] for parts in descriptions], families)
                self.assertEqual("process_resident_memory_bytes" in families, rss is not None)
                for index, line in enumerate(lines):
                    if line.startswith("# TYPE "):
                        name = line.split()[2]
                        self.assertGreater(index, 0)
                        self.assertRegex(lines[index - 1], rf"^# HELP {name} \S+")

    def test_get_is_loopback_only_and_never_consumes_admission_or_sdk_resources(self):
        with patch.object(sessions.main, "MCP_REQUEST_LIMIT", 1), patch.object(sessions.main, "NoviIsClient") as factory:
            app = sessions.main.create_app()
            url = "http://127.0.0.1:8001"
            with TestClient(app, base_url=url, client=("127.0.0.1", 32323)) as http:
                for headers in ({"Host": "remote.example"}, {"X-Forwarded-For": "127.0.0.1"},
                                {"Origin": "https://remote.example"}, {"X-Real-IP": "127.0.0.1"}):
                    self.assertEqual(http.get("/metrics", headers=headers).status_code, 404)
                self.assertEqual(http.post("/metrics").status_code, 404)
                scrape = http.get("/metrics")
                self.assertEqual(scrape.status_code, 200)
                self.assertEqual(scrape.headers["cache-control"], "no-store")
                self.assertIn("text/plain; version=0.0.4", scrape.headers["content-type"])
                self.assertIn("noviis_mcp_requests_in_flight 0\n", scrape.text)
                self.assertIn("process_cpu_seconds_total ", scrape.text)
                self.assertIn("process_start_time_seconds ", scrape.text)
                self.assertIn('python_gc_collections_total{generation="0"} ', scrape.text)
                if sys.platform == "linux" and Path("/proc/self/statm").is_file():
                    self.assertRegex(scrape.text, r"process_resident_memory_bytes [1-9]\d+")
                for name in READ_ONLY_TOOLS | WRITE_TOOLS:
                    for outcome in ("success", "error"):
                        self.assertIn(f'noviis_mcp_tool_calls_total{{tool="{name}",outcome="{outcome}"}} 0\n',
                                      scrape.text)
                self.assertEqual(http.get("/invalid").status_code, 404)
                self.assertEqual(http.get("/invalid").status_code, 429)
                self.assertIn('noviis_mcp_rejections_total{reason="rate_limit"} 1\n', http.get("/metrics").text)
                factory.assert_not_called()
            with TestClient(sessions.main.create_app(), base_url=url, client=("192.0.2.2", 32323)) as http:
                self.assertEqual(http.get("/metrics").status_code, 404)

    def test_real_tool_calls_distinguish_is_error_and_logical_backend_outcomes(self):
        fixture = sessions.MCPSessionTest()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        headers = fixture.session()
        for token, failure in (("valid", False), ("sensitive_fake_token", True)):
            result = fixture.rpc(headers, "tools/call", {
                "name": "get_agent_status", "arguments": {"agent_token": token},
            })
            self.assertEqual(bool(result.get("isError")), failure)
        text = self.metrics.render(active=0, cache_bytes=0)
        self.assertNotIn("sensitive_fake_token", text)
        for outcome in ("success", "error"):
            self.assertIn(f'noviis_mcp_tool_calls_total{{tool="get_agent_status",outcome="{outcome}"}} 1\n', text)
            self.assertIn(f'noviis_mcp_backend_requests_total{{outcome="{outcome}"}} 1\n', text)
        self.assertIn("noviis_mcp_tool_duration_seconds_count 2\n", text)
        self.assertIn("noviis_mcp_backend_duration_seconds_count 2\n", text)

    def test_untrusted_tool_names_cannot_grow_labels_and_histograms_are_cumulative(self):
        for name in ({"private": "marker"}, 'sensitive_name"\n', ["bad"]):
            self.metrics.observe_tool(name, False, 0.25)
        self.metrics.observe_backend("timeout", 31)
        with patch("mcp_metrics._resident_bytes", return_value=None):
            text = self.metrics.render(active=2, cache_bytes=0)
        self.assertNotIn("process_resident_memory_bytes", text)
        self.assertNotIn("sensitive_name", text)
        self.assertNotIn("marker", text)
        self.assertIn('noviis_mcp_tool_calls_total{tool="unknown",outcome="error"} 3\n', text)
        self.assertIn('noviis_mcp_tool_duration_seconds_bucket{le="0.1"} 0\n', text)
        self.assertIn('noviis_mcp_tool_duration_seconds_bucket{le="0.25"} 3\n', text)
        self.assertIn('noviis_mcp_tool_duration_seconds_bucket{le="+Inf"} 3\n', text)
        self.assertIn("noviis_mcp_backend_timeouts_total 1\n", text)

    def test_cache_size_and_lookups_without_identity_labels(self):
        cache.clear_boards_cache()
        self.addCleanup(cache.clear_boards_cache)
        identity = "private-identity-marker"
        self.assertIsNone(cache.get_boards_cache(identity))
        cache.set_boards_cache([{"title": "test-board-marker"}], agent_token=identity)
        self.assertIsNotNone(cache.get_boards_cache(identity))
        text = self.metrics.render(active=0, cache_bytes=cache.boards_cache_bytes())
        self.assertIn('noviis_mcp_board_cache_requests_total{outcome="hit"} 1\n', text)
        self.assertIn('noviis_mcp_board_cache_requests_total{outcome="miss"} 1\n', text)
        self.assertRegex(text, r"noviis_mcp_board_cache_bytes [1-9]\d+")
        self.assertNotIn("marker", text)
        cache.clear_boards_cache(identity)
        self.assertEqual(cache.boards_cache_bytes(), 0)


class SaturationTest(unittest.IsolatedAsyncioTestCase):
    async def test_scrape_during_saturation_and_rejections(self):
        entered = asyncio.Event()
        release = asyncio.Event()

        async def slow(scope, receive, send):
            entered.set()
            await release.wait()
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b"ok"})

        metrics = Metrics()
        app = transport.RequestLimitMiddleware(
            transport.RequestSizeLimitMiddleware(slow, 5),
            max_concurrent=1, request_limit=10, window_seconds=60, timeout_seconds=10,
        )
        with patch.object(transport, "metrics", metrics):
            async with httpx.AsyncClient(base_url="http://127.0.0.1:8001", transport=httpx.ASGITransport(app=app)) as http:
                self.assertEqual((await http.post("/mcp", content="oversized")).status_code, 413)
                task = asyncio.create_task(http.post("/mcp", content="ok"))
                try:
                    await asyncio.wait_for(entered.wait(), timeout=5)
                    self.assertEqual((await http.post("/mcp")).status_code, 429)
                    self.assertIn("noviis_mcp_requests_in_flight 1\n", (await http.get("/metrics")).text)
                finally:
                    release.set()
                    await task
                release.clear()
                app.timeout_seconds = 0.01
                self.assertEqual((await http.post("/mcp")).status_code, 504)
                scrape = (await http.get("/metrics")).text
                for reason in ("body_size", "concurrency", "timeout"):
                    self.assertIn(f'noviis_mcp_rejections_total{{reason="{reason}"}} 1\n', scrape)
                self.assertIn("noviis_mcp_requests_in_flight 0\n", scrape)
