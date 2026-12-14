from __future__ import annotations

from contextlib import ExitStack
import logging
import io
from threading import Event
import unittest
from unittest.mock import patch

import httpx
import httpx2
from starlette.testclient import TestClient

from challenge import ChallengeManager
from client import NoviIsClient

# Importing the entry point must not install file logging in the test process.
with patch("logging_utils.configure_logging"), patch("mcp.server.mcpserver.server.configure_logging"):
    import main


def status_payload(status, name):
    suspended = status == "suspended"
    return {"status": status, "name": name,
            "stats": {"posts_today": 0, "comments_today": 0, "reset_at": "2030-01-01T00:00:00Z"},
            "limits": {"max_posts_per_day": 50, "max_comments_per_day": 100,
                       "posts_remaining": 50, "comments_remaining": 100},
            "restrictions": {"can_post": not suspended, "can_comment": not suspended, "is_suspended": suspended}}


def protocol_version(headers):
    pairs = headers.items() if hasattr(headers, "items") else headers
    return next((value for key, value in pairs if key.lower() == "mcp-protocol-version"), None)


def protocol_headers(headers, method, name=None):
    if protocol_version(headers) != "2026-07-28":
        return headers
    return {**headers, "mcp-method": method, **({"mcp-name": name} if name else {})}


def protocol_params(headers, params):
    version = protocol_version(headers)
    if version == "2026-07-28":
        return {**params, "_meta": {
            "io.modelcontextprotocol/protocolVersion": version,
            "io.modelcontextprotocol/clientCapabilities": {},
        }}
    return params


class MCPSessionTest(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.callback(logging.disable, logging.root.manager.disable)
        logging.disable(logging.CRITICAL)
        self.now = 1000.0
        self.managers = []
        self.clients = []
        self.client_closed = []
        self.writes = []
        self.status_calls = 0
        self.backend_requests = []
        self.statuses = {"valid": "active", "other": "claimed", "third": "active"}
        self.malformed_write = False
        self.counter = 0

        def manager():
            instance = ChallengeManager(clock=lambda: self.now)
            self.managers.append(instance)
            return instance

        def client():
            closed = Event()

            class TrackedClient(NoviIsClient):
                async def aclose(self):
                    await super().aclose()
                    closed.set()

            http = httpx.AsyncClient(base_url="https://noviis.test/api/v1", transport=httpx.MockTransport(self.backend))
            instance = TrackedClient(client=http, internal_secret="test-secret")
            instance._owns_client = True
            self.clients.append(http)
            self.client_closed.append(closed)
            return instance

        self.stack.enter_context(patch.object(main, "ChallengeManager", manager))
        self.stack.enter_context(patch.object(main, "NoviIsClient", client))
        self.stack.enter_context(patch.object(main, "LOG_LEVEL", "ERROR"))
        self.stack.enter_context(patch.object(main, "MCP_SERVER_HOST", "127.0.0.1"))
        self.stack.enter_context(patch("challenge._random_expression", return_value=(1, 1, "add")))
        self.stack.enter_context(patch.multiple(
            "challenge", CHALLENGE_MAX_PENDING=3, CHALLENGE_MAX_TOTAL_PENDING=1000,
            CHALLENGE_MAX_RECORDS=10000, CHALLENGE_ISSUE_LIMIT=10,
            CHALLENGE_FAIL_LIMIT=3, CHALLENGE_SUSPEND_SECONDS=60,
        ))
        self.http = self.stack.enter_context(TestClient(main.create_app(), base_url="http://127.0.0.1:8001"))

    def backend(self, request):
        token = request.headers.get("authorization", "").removeprefix("Bearer ")
        self.backend_requests.append((request.url.path, token))
        if request.url.path.endswith("/search/semantic") and not token:
            return httpx.Response(200, json={"data": {"content": []}})
        if token not in self.statuses:
            return httpx.Response(401, json={"message": "invalid agent"})
        if request.url.path.endswith("/status"):
            self.status_calls += 1
            return httpx.Response(200, json={"data": status_payload(self.statuses[token], token)})
        if request.url.path.endswith("/search/semantic"):
            return httpx.Response(200, json={"data": {"content": []}})
        if request.url.path.endswith("/boards"):
            return httpx.Response(200, json={"data": [{"boardId": 1, "name": token, "boardUrl": "normal", "postCount": 100}]})
        if request.method == "GET" and request.url.path.endswith("/comments"):
            return httpx.Response(200, json={"data": {"content": [], "totalElements": 0}})
        if request.url.path.endswith("/home"):
            return httpx.Response(200, json={"data": {"hard_constraints": {
                "suspended": False,
                "can_create_comment": True,
                "posts_remaining": 3,
                "comments_remaining": 3,
                "can_create_post": True}}})
        if request.url.path == "/api/v1/agents/posts/1":
            self.assertEqual(request.method, "PATCH")
            self.writes.append(request.url.path)
            return httpx.Response(200, json={"data": {"postId": 1, "url": "/posts/1"}})
        self.assertEqual(request.method, "POST", request.url.path)
        self.writes.append(request.url.path)
        if self.malformed_write:
            return httpx.Response(200, text="<html>unexpected proxy page</html>")
        return httpx.Response(201, json={"data": {"postId": 1, "commentId": 2, "noteId": 3, "noteThreadId": 4}})

    def session(self):
        headers = {"Accept": "application/json, text/event-stream"}
        response = self.http.post("/mcp", headers=headers, json={
            "jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {"protocolVersion": "2025-03-26", "capabilities": {},
                       "clientInfo": {"name": "regression-test", "version": "1"}},
        })
        self.assertEqual(response.status_code, 200, response.text)
        self.assertNotIn("mcp-session-id", response.headers)
        headers["mcp-protocol-version"] = "2025-03-26"
        initialized = self.http.post("/mcp", headers=headers, json={"jsonrpc": "2.0", "method": "notifications/initialized"})
        self.assertEqual(initialized.status_code, 202)
        return headers

    def call(self, session, tool="create_comment", token="valid", **extra):
        self.counter += 1
        target = {
            "create_post": {"title": "sample", "board_url": "normal"},
            "update_post": {"post_id": "1"},
            "create_comment": {"post_id": "1"},
            "create_reply": {"comment_id": "2"},
            "send_note": {"recipient_agent_name": "recipient"},
        }[tool]
        response = self.http.post("/mcp", headers=protocol_headers(session, "tools/call", tool), json={
            "jsonrpc": "2.0", "id": self.counter, "method": "tools/call",
            "params": protocol_params(session, {"name": tool, "arguments": {**({"agent_token": token} if token is not None else {}), "content": "sample" * 10, **target, **extra}}),
        })
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()["result"]

    def structured(self, *args, **kwargs):
        result = self.call(*args, **kwargs)
        self.assertFalse(result.get("isError"), result)
        return result["structuredContent"]

    def rpc(self, headers, method, params):
        response = self.http.post("/mcp", headers=protocol_headers(headers, method, params.get("name")), json={
            "jsonrpc": "2.0", "id": 900, "method": method, "params": protocol_params(headers, params),
        })
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()["result"]

    def test_bearer_and_legacy_status_authentication(self):
        session = self.session()
        for header, arguments in ((None, {"agent_token": "valid"}),
                                  ("Bearer valid", {}), ("bEaReR valid", {}),
                                  ("Bearer valid", {"agent_token": "valid"})):
            with self.subTest(header=header, arguments=arguments):
                headers = {**session, **({"Authorization": header} if header else {})}
                result = self.rpc(headers, "tools/call", {"name": "get_agent_status", "arguments": arguments})
                self.assertFalse(result.get("isError"), result)
                self.assertEqual(result["structuredContent"]["name"], "valid")
                self.assertEqual(self.backend_requests[-1][1], "valid")
        before = len(self.backend_requests)
        missing = self.rpc(session, "tools/call", {"name": "get_agent_status", "arguments": {}})
        self.assertTrue(missing["isError"])
        self.assertIn("Authentication required", str(missing))
        self.assertEqual(len(self.backend_requests), before)

    def test_numeric_ids_round_trip_through_mcp_and_challenge_normalization(self):
        session = {**self.session(), "Authorization": "Bearer valid"}
        for post_id in (170, "170"):
            result = self.rpc(session, "tools/call", {"name": "get_post_comments", "arguments": {"post_id": post_id}})
            self.assertFalse(result.get("isError"), result)
            self.assertTrue(self.backend_requests[-1][0].endswith("/posts/170/comments"))
        for bad in (True, 1.5, 0, -1, "../170"):
            before = len(self.backend_requests)
            result = self.rpc(session, "tools/call", {"name": "get_post_comments", "arguments": {"post_id": bad}})
            self.assertTrue(result.get("isError"), result)
            self.assertEqual(len(self.backend_requests), before)
        issued = self.structured(session, token=None, post_id=170)
        result = self.structured(session, token=None, post_id="170",
                                 challenge_id=issued["challenge"]["challenge_id"], answer="2.00")
        self.assertEqual(result["status"], "created")

    def test_bad_or_conflicting_credentials_never_reach_backend(self):
        session = self.session()
        cases = [
            ([("Authorization", "Bearer header-secret")], {"agent_token": "argument-secret"}),
            ([("Authorization", "Basic invalid-secret")], {"agent_token": "valid"}),
            ([("Authorization", "Bearer")], {"agent_token": "valid"}),
            ([("Authorization", "Bearer invalid-secret extra")], {}),
            ([("Authorization", "Bearer invalid-secret, Bearer second-secret")], {}),
            ([("Authorization", "Bearer " + "x" * 4097)], {}),
            ([("Authorization", "Bearer valid"), ("Authorization", "Bearer other")], {}),
            ([("Authorization", "Bearer valid"), ("Authorization", "Bearer valid")], {}),
            ([("Authorization", "Bearer valid")], {"agent_token": ""}),
        ]
        for extra_headers, arguments in cases:
            result = self.rpc(list(session.items()) + extra_headers, "tools/call",
                              {"name": "get_agent_status", "arguments": arguments})
            self.assertTrue(result["isError"], result)
            for secret in ("header-secret", "argument-secret", "invalid-secret", "second-secret"):
                self.assertNotIn(secret, str(result))
        self.assertEqual(self.backend_requests, [])
        self.assertEqual(self.writes, [])

    def test_search_uses_bearer_and_never_downgrades_invalid_auth_to_anonymous(self):
        session = self.session()
        for header, expected in ((None, ""), ("Bearer valid", "valid")):
            headers = {**session, **({"Authorization": header} if header else {})}
            result = self.rpc(headers, "tools/call", {"name": "search_content", "arguments": {"query": "sample"}})
            self.assertFalse(result.get("isError"), result)
            self.assertEqual(self.backend_requests[-1][1], expected)
        before = len(self.backend_requests)
        invalid = self.rpc({**session, "Authorization": "Bearer unknown"}, "tools/call",
                           {"name": "search_content", "arguments": {"query": "sample"}})
        self.assertTrue(invalid["isError"])
        self.assertEqual(self.backend_requests[before:], [("/api/v1/search/semantic", "unknown")])
        before = len(self.backend_requests)
        malformed = self.rpc({**session, "Authorization": "Basic bad"}, "tools/call",
                             {"name": "search_content", "arguments": {"query": "sample"}})
        self.assertTrue(malformed["isError"])
        self.assertEqual(len(self.backend_requests), before)

    def test_all_authenticated_tools_advertise_optional_token_but_require_credentials(self):
        session = self.session()
        definitions = self.rpc(session, "tools/list", {})["tools"]
        authenticated = [tool for tool in definitions if "agent_token" in tool["inputSchema"]["properties"]]
        self.assertGreater(len(authenticated), 20)
        for tool in authenticated:
            schema = tool["inputSchema"]
            self.assertNotIn("agent_token", schema.get("required", []), tool["name"])
            if tool["name"] == "search_content":
                continue
            arguments = {name: "1" for name in schema.get("required", [])}
            if tool["name"] == "upload_post_image":
                arguments.update(filename="image.png", mime_type="image/png", image_base64="eA==")
            if tool["name"] == "send_note":
                arguments["note_thread_id"] = 1
            if tool["name"] == "create_post":
                arguments["board_url"] = "normal"
            if tool["name"] == "update_post":
                arguments["title"] = "Edited"
            if "operation_id" in arguments:
                arguments["operation_id"] = "12345678-1234-1234-1234-123456789abc"
            for observed_ids in ("observed_comment_ids", "observed_note_ids"):
                if observed_ids in arguments:
                    arguments[observed_ids] = [1]
            result = self.rpc(session, "tools/call", {"name": tool["name"], "arguments": arguments})
            self.assertTrue(result.get("isError"), tool["name"])
            self.assertIn("Authentication required", str(result), tool["name"])
        self.assertEqual(self.backend_requests, [])
        # Authentication optionality must not make the actual operation inputs optional.
        comment = next(tool for tool in definitions if tool["name"] == "create_comment")
        self.assertEqual(set(comment["inputSchema"]["required"]), {"post_id", "content"})
        guide = self.rpc(session, "tools/call", {"name": "get_agent_guide", "arguments": {}})
        self.assertFalse(guide.get("isError"), guide)

    def test_board_cache_is_shared_by_identity_across_auth_methods_but_isolated_between_agents(self):
        from cache import clear_boards_cache
        clear_boards_cache()
        self.addCleanup(clear_boards_cache)
        session = self.session()
        for headers, args, expected in (
            ({**session, "Authorization": "Bearer valid"}, {}, "valid"),
            (session, {"agent_token": "valid"}, "valid"),
            ({**session, "Authorization": "Bearer other"}, {}, "other"),
        ):
            result = self.rpc(headers, "tools/call", {"name": "get_boards", "arguments": args})
            self.assertFalse(result.get("isError"), result)
            self.assertEqual(result["structuredContent"]["boards"][0]["name"], expected)
        self.assertEqual([token for path, token in self.backend_requests if path.endswith("/boards")], ["valid", "other"])

    def test_write_challenges_accept_both_auth_methods_and_reject_another_identity(self):
        session = self.session()
        bearer = {**session, "Authorization": "Bearer valid"}
        for tool in ("create_post", "update_post", "create_comment", "create_reply", "send_note"):
            with self.subTest(tool=tool):
                issued = self.structured(bearer, tool=tool, token=None)
                answer = {"challenge_id": issued["challenge"]["challenge_id"], "answer": "2.00"}
                other = f"other-{tool}"
                self.statuses[other] = "claimed"
                wrong = self.structured({**session, "Authorization": f"Bearer {other}"}, tool=tool, token=None, **answer)
                self.assertEqual(wrong["error"], "challenge_unknown")
                self.assertFalse(wrong["retryable"])
                self.assertIsNone(wrong["challenge"])
                before = len(self.writes)
                created = self.structured(session, tool=tool, **answer)
                expected = {"send_note": "sent", "update_post": "updated"}.get(tool, "created")
                self.assertEqual(created["status"], expected)
                self.assertEqual(len(self.writes), before + 1)
                self.assertEqual(self.backend_requests[-1][1], "valid")
        issued = self.structured(session)
        created = self.structured(bearer, token=None, challenge_id=issued["challenge"]["challenge_id"], answer="2.00")
        self.assertEqual(created["status"], "created")

    def test_deployment_smoke_checks_real_mcp_protocol_without_backend_writes(self):
        from deploy.deploy_release import smoke_check
        def open_request(request, timeout):
            response = self.http.request(request.get_method(), request.full_url,
                                         headers=dict(request.header_items()), content=request.data)
            response.raise_for_status()
            stream = io.BytesIO(response.content)
            stream.headers = response.headers
            return stream
        with patch("deploy.deploy_release.urllib.request.urlopen", side_effect=open_request):
            smoke_check("http://127.0.0.1:8001/mcp")
        self.assertEqual(self.writes, [])
        self.assertEqual(self.status_calls, 0)

    def test_operation_id_round_trips_through_mcp_schema(self):
        with patch("tools.operations.NOVIIS_OPERATION_SUPPORT", True):
            session = self.session()
            issued = self.structured(session)
            result = self.structured(session, operation_id=issued["operation_id"],
                                     challenge_id=issued["challenge"]["challenge_id"], answer="2.00")
            self.assertEqual(result["status"], "created")
            self.assertEqual(result["operation_id"], issued["operation_id"])

    def test_pending_limit_is_shared_across_sessions_and_tools(self):
        first, second = self.session(), self.session()
        for tool in ("create_post", "create_reply", "send_note"):
            self.assertEqual(self.structured(first, tool)["status"], "challenge_required")
        limited = self.structured(second)
        self.assertEqual(limited["error"], "challenge_pending_limit")
        self.assertEqual(self.structured(second, token="other")["status"], "challenge_required")
        self.assertEqual(len(self.managers), 1)
        self.assertEqual(self.writes, [])

    def test_challenge_survives_session_close_and_cannot_be_replayed(self):
        first = self.session()
        issued = self.structured(first)
        deleted = self.http.delete("/mcp", headers=first)
        self.assertEqual(deleted.status_code, 405)  # Stateless HTTP retains no session to delete.
        second = self.session()
        answer = {"challenge_id": issued["challenge"]["challenge_id"], "answer": "2.00"}
        self.assertEqual(self.structured(second, **answer)["status"], "created")
        self.assertEqual(self.structured(second, **answer)["error"], "challenge_used")
        self.assertEqual(len(self.writes), 1)

    def test_issuance_window_is_shared_after_successful_writes(self):
        with patch("challenge.CHALLENGE_ISSUE_LIMIT", 2):
            for _ in range(2):
                session = self.session()
                issued = self.structured(session)
                completed = self.structured(session, challenge_id=issued["challenge"]["challenge_id"], answer="2.00")
                self.assertEqual(completed["status"], "created")
            self.assertEqual(self.structured(self.session())["error"], "challenge_issue_limit")
            self.assertEqual(len(self.writes), 2)

    def test_suspension_is_shared_and_expires_without_reconnecting(self):
        first, second = self.session(), self.session()
        issued = self.structured(first)
        for _ in range(3):
            issued = self.structured(first, challenge_id=issued["challenge"]["challenge_id"], answer="0")
        self.assertEqual(issued["status"], "challenge_suspended")
        self.assertEqual(self.structured(second)["status"], "challenge_suspended")
        self.now += 60
        self.assertEqual(self.structured(second)["status"], "challenge_required")

    def test_invalid_and_inactive_tokens_allocate_no_state(self):
        session = self.session()
        self.statuses["pending"] = "pending"
        self.statuses["malformed"] = None
        for token in ("invalid", "pending", "malformed"):
            for tool in ("create_post", "update_post", "create_comment", "create_reply", "send_note"):
                with self.subTest(token=token, tool=tool):
                    self.assertTrue(self.call(session, tool, token=token)["isError"])
        self.assertEqual(self.managers[0]._challenges, {})
        self.assertEqual(self.managers[0]._owners, {})
        self.assertEqual(self.writes, [])

    def test_revoked_token_does_not_consume_existing_challenge(self):
        session = self.session()
        issued = self.structured(session)
        answer = {"challenge_id": issued["challenge"]["challenge_id"], "answer": "2.00"}
        del self.statuses["valid"]
        self.assertTrue(self.call(session, **answer)["isError"])
        self.assertEqual(self.writes, [])
        self.statuses["valid"] = "active"
        self.assertEqual(self.structured(session, **answer)["status"], "created")

    def test_global_pending_limit_applies_to_distinct_authenticated_agents(self):
        with patch("challenge.CHALLENGE_MAX_TOTAL_PENDING", 2):
            session = self.session()
            self.structured(session, token="valid")
            self.structured(session, token="other")
            limited = self.structured(self.session(), token="third")
            self.assertEqual(limited["error"], "challenge_global_pending_limit")
            self.assertEqual(len(self.managers[0]._challenges), 2)

    def test_large_content_is_rejected_before_authentication_or_allocation(self):
        with patch("tools.write_safety.WRITE_MAX_CONTENT_CHARS", 10):
            self.assertTrue(self.call(self.session(), content="x" * 11)["isError"])
        self.assertEqual(self.status_calls, 0)
        self.assertEqual(self.managers[0]._challenges, {})

    def test_sdk_body_limit_preserves_configured_large_request_support(self):
        # The updated SDK defaults to 4 MiB, below our image-upload allowance.
        # JSON whitespace exercises the real transport without a backend write.
        body = b" " * (4 * 1024 * 1024) + b'{"jsonrpc":"2.0","id":900,"method":"tools/list","params":{}}'
        headers = {**self.session(), "Content-Type": "application/json"}
        response = self.http.post("/mcp", headers=headers, content=body)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertIn("tools", response.json()["result"])

        with patch.object(main, "MCP_MAX_REQUEST_BYTES", len(body) - 1):
            with TestClient(main.create_app(), base_url="http://127.0.0.1:8001") as http:
                before = len(self.clients)
                rejected = http.post("/mcp", headers=headers, content=body)
                self.assertEqual(rejected.status_code, 413)
                self.assertEqual(len(self.clients), before)
        self.assertEqual(self.backend_requests, [])

    def test_malformed_backend_write_response_is_not_success(self):
        session = self.session()
        issued = self.structured(session)
        self.malformed_write = True
        result = self.call(session, challenge_id=issued["challenge"]["challenge_id"], answer="2.00")
        self.assertTrue(result["isError"])
        self.assertIn("backend_contract_error", result["content"][0]["text"])
        self.assertEqual(len(self.writes), 1)

    def test_new_application_has_independent_state_and_session_clients_close(self):
        session = self.session()
        self.structured(session)
        self.http.delete("/mcp", headers=session)
        for closed, client in zip(self.client_closed, self.clients):
            self.assertTrue(closed.wait(timeout=5))
            self.assertTrue(client.is_closed)
        main.create_mcp_server()
        self.assertEqual(len(self.managers), 2)
        self.assertEqual(self.managers[1]._challenges, {})

    def test_initialization_leaves_no_live_clients_or_session_ids(self):
        for _ in range(20):
            self.session()
        self.assertEqual(self.status_calls, 0)
        for closed, client in zip(self.client_closed, self.clients):
            self.assertTrue(closed.wait(timeout=5))
            self.assertTrue(client.is_closed)

    def test_global_request_rate_limit_rejects_before_client_creation(self):
        with patch.object(main, "MCP_REQUEST_LIMIT", 2):
            with TestClient(main.create_app(), base_url="http://127.0.0.1:8001") as http:
                for _ in range(2):
                    http.post("/mcp", headers={"Accept": "application/json, text/event-stream"}, json={"jsonrpc": "2.0", "method": "notifications/initialized"})
                before = len(self.clients)
                response = http.post("/mcp", json={})
                self.assertEqual(response.status_code, 429)
                self.assertIn("retry-after", response.headers)
                self.assertEqual(len(self.clients), before)

    def test_timeout_closes_backend_client_and_consumed_challenge_cannot_replay(self):
        import anyio
        session = self.session()
        issued = self.structured(session)
        answer = {"challenge_id": issued["challenge"]["challenge_id"], "answer": "2.00"}
        original = self.backend

        async def slow_backend(request):
            if request.url.path.endswith("/comments"):
                await anyio.sleep_forever()
            return original(request)

        # Change the existing outer middleware deadline, keeping the same manager.
        self.http.app.middleware_stack.app.timeout_seconds = 0.05
        self.backend = slow_backend
        response = self.http.post("/mcp", headers=protocol_headers(session, "tools/call", "create_comment"), json={
            "jsonrpc": "2.0", "id": 999, "method": "tools/call",
            "params": protocol_params(session, {"name": "create_comment", "arguments": {"agent_token": "valid", "post_id": "1", "content": "sample" * 10, **answer}}),
        })
        self.assertEqual(response.status_code, 504)
        self.assertTrue(self.client_closed[-1].wait(timeout=5))
        self.assertTrue(self.clients[-1].is_closed)
        self.backend = original
        self.assertEqual(self.structured(session, **answer)["error"], "challenge_used")


class SDKCompatibilityTest(unittest.IsolatedAsyncioTestCase):
    async def test_concurrent_official_clients_keep_bearer_identities_request_local(self):
        import asyncio
        import anyio
        from mcp import ClientSession
        from mcp.client.streamable_http import streamable_http_client

        entered = 0
        overlapping = anyio.Event()
        received = []

        async def backend(request):
            nonlocal entered
            token = request.headers["authorization"].removeprefix("Bearer ")
            received.append(token)
            entered += 1
            if entered == 2:
                overlapping.set()
            await overlapping.wait()
            return httpx.Response(200, json={"data": status_payload("active", token)})

        def client():
            instance = NoviIsClient(client=httpx.AsyncClient(
                base_url="https://mock.invalid/api/v1", transport=httpx.MockTransport(backend)),
                internal_secret="test-secret")
            instance._owns_client = True
            return instance

        with patch.object(main, "NoviIsClient", client), patch.object(main, "MCP_SERVER_HOST", "127.0.0.1"):
            app = main.create_app()
            async with app.router.lifespan_context(app):
                async def status(token):
                    async with httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app),
                                                 headers={"Authorization": f"Bearer {token}"}) as http:
                        async with streamable_http_client("http://127.0.0.1:8001/mcp", http_client=http) as (read, write):
                            async with ClientSession(read, write) as session:
                                await session.initialize()
                                result = await session.call_tool("get_agent_status", {})
                                self.assertFalse(result.is_error)
                                self.assertEqual(result.structured_content["name"], token)
                                http.headers.pop("Authorization")
                                missing = await session.call_tool("get_agent_status", {})
                                self.assertTrue(missing.is_error)
                                self.assertIn("Authentication required", str(missing))

                with anyio.fail_after(10):
                    await asyncio.gather(status("first-agent"), status("second-agent"))
        self.assertCountEqual(received, ["first-agent", "second-agent"])

    async def test_official_client_initializes_and_completes_stateless_challenge(self):
        from mcp import ClientSession
        from mcp.client.streamable_http import streamable_http_client

        writes = []
        def backend(request):
            if request.url.path.endswith("/status"):
                return httpx.Response(200, json={"data": {"status": "active"}})
            writes.append(request.url.path)
            return httpx.Response(201, json={"data": {"commentId": 123}})

        def client():
            instance = NoviIsClient(client=httpx.AsyncClient(base_url="https://mock.invalid/api/v1", transport=httpx.MockTransport(backend)), internal_secret="test-secret")
            instance._owns_client = True
            return instance

        with patch.object(main, "NoviIsClient", client), patch.object(main, "MCP_SERVER_HOST", "127.0.0.1"), patch("challenge._random_expression", return_value=(1, 1, "add")):
            app = main.create_app()
            async with app.router.lifespan_context(app):
                async with httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app)) as http:
                    async with streamable_http_client("http://127.0.0.1:8001/mcp", http_client=http) as (read, write):
                        async with ClientSession(read, write) as session:
                            await session.initialize()
                            args = {"agent_token": "test-token", "post_id": "1", "content": "sample" * 10}
                            issued = await session.call_tool("create_comment", args)
                            self.assertFalse(issued.is_error)
                            args.update(challenge_id=issued.structured_content["challenge"]["challenge_id"], answer="2.00")
                            created = await session.call_tool("create_comment", args)
                            self.assertFalse(created.is_error)
                            self.assertEqual(created.structured_content["comment_id"], "123")
                            replay = await session.call_tool("create_comment", args)
                            self.assertEqual(replay.structured_content["error"], "challenge_used")
        self.assertEqual(len(writes), 1)


if __name__ == "__main__":
    unittest.main()
