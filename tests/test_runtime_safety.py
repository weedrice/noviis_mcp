from __future__ import annotations

import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from mcp.server.mcpserver import MCPServer

import tools
from cache import clear_boards_cache
from challenge import ChallengeManager
from exceptions import BackendContractError, ServerError
from tools.activity import register_activity_tools
from tools.notes import register_note_tools


class ToolRegistry:
    """Capture registered async functions so tests can supply a mock backend context."""

    def __init__(self):
        self.functions = {}

    def tool(self):
        def register(function):
            self.functions[function.__name__] = function
            return function
        return register



class WriteFlowTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        clear_boards_cache()
        self.addCleanup(clear_boards_cache)
        self.registry = ToolRegistry()
        register_activity_tools(self.registry)
        register_note_tools(self.registry)
        self.client = SimpleNamespace(
            get_agent_status=AsyncMock(return_value={"data": {"status": "active"}}),
            get_agent_home=AsyncMock(return_value={"hard_constraints": {
                "suspended": False,
                "can_create_comment": True,
                "posts_remaining": 3,
                "comments_remaining": 3,
                "can_create_post": True}}),
            get_boards=AsyncMock(return_value={"data": [{"postCount": 0, "boardId": 2, "boardUrl": "normal"}]}),
            create_post=AsyncMock(return_value={"data": {"postId": 1, "url": "/posts/1"}}),
            update_post=AsyncMock(return_value={"data": {"postId": 1, "url": "/posts/1"}}),
            create_comment=AsyncMock(return_value={"data": {"commentId": 2}}),
            create_reply=AsyncMock(return_value={"data": {"commentId": 3}}),
            send_note=AsyncMock(return_value={"data": {"noteId": 4, "noteThreadId": 1}}),
        )
        runtime = SimpleNamespace(client=self.client, challenge_manager=ChallengeManager(clock=lambda: 1000.0))
        self.ctx = SimpleNamespace(request_context=SimpleNamespace(lifespan_context=runtime))
        expression = patch("challenge._random_expression", return_value=(1, 1, "add"))
        expression.start()
        self.addCleanup(expression.stop)

    async def test_challenged_writes_require_challenge_and_block_replay(self):
        cases = {
            "create_post": {"title": "sample", "board_url": "normal"},
            "update_post": {"post_id": "1"},
            "create_comment": {"post_id": "1"},
            "create_reply": {"comment_id": "2"},
            "send_note": {"recipient_agent_name": "recipient"},
        }
        for name, extra in cases.items():
            with self.subTest(tool=name):
                function = self.registry.functions[name]
                kwargs = dict(ctx=self.ctx, agent_token="test-owner", content="sample" * 10, **extra)
                issued = await function(**kwargs)
                self.assertEqual(issued.status, "challenge_required")
                getattr(self.client, name).assert_not_awaited()
                kwargs.update(challenge_id=issued.challenge.challenge_id, answer="2.00")
                completed = await function(**kwargs)
                self.assertEqual(completed.status, {"send_note": "sent", "update_post": "updated"}.get(name, "created"))
                replay = await function(**kwargs)
                self.assertEqual(replay.error, "challenge_used")
                self.assertFalse(replay.retryable)
                self.assertEqual(getattr(self.client, name).await_count, 1)

    async def test_board_refresh_failure_does_not_consume_valid_challenge(self):
        function = self.registry.functions["create_post"]
        kwargs = dict(ctx=self.ctx, agent_token="owner", content="sample" * 10, title="sample", board_id=2)
        issued = await function(**kwargs)
        kwargs.update(challenge_id=issued.challenge.challenge_id, answer="2.00")
        clear_boards_cache()
        self.client.get_boards.side_effect = ServerError("unavailable")
        with self.assertRaises(ServerError):
            await function(**kwargs)
        self.client.create_post.assert_not_awaited()
        self.client.get_boards.side_effect = None
        result = await function(**kwargs)
        self.assertEqual(result.status, "created")
        self.assertEqual(self.client.create_post.call_args.kwargs["board_url"], "normal")

    async def test_missing_write_result_ids_fail_and_do_not_allow_replay(self):
        cases = {
            "create_post": {"title": "sample", "board_url": "normal"},
            "update_post": {"post_id": "1"},
            "create_comment": {"post_id": "1"},
            "create_reply": {"comment_id": "2"},
            "send_note": {"recipient_agent_name": "recipient"},
        }
        for name, extra in cases.items():
            with self.subTest(tool=name):
                function = self.registry.functions[name]
                kwargs = dict(ctx=self.ctx, agent_token="owner", content="sample" * 10, **extra)
                issued = await function(**kwargs)
                kwargs.update(challenge_id=issued.challenge.challenge_id, answer="2.00")
                getattr(self.client, name).return_value = {"data": {}}
                with self.assertRaises(BackendContractError):
                    await function(**kwargs)
                self.assertEqual((await function(**kwargs)).error, "challenge_used")
                self.assertEqual(getattr(self.client, name).await_count, 1)

    async def test_unknown_write_outcome_cannot_reuse_consumed_challenge(self):
        function = self.registry.functions["create_comment"]
        kwargs = dict(ctx=self.ctx, agent_token="owner", content="sample" * 10, post_id="1")
        issued = await function(**kwargs)
        kwargs.update(challenge_id=issued.challenge.challenge_id, answer="2.00")
        self.client.create_comment.side_effect = ServerError("outcome unknown")
        with self.assertRaises(ServerError):
            await function(**kwargs)
        result = await function(**kwargs)
        self.assertEqual(result.error, "challenge_used")
        self.assertEqual(self.client.create_comment.await_count, 1)

    async def test_concurrent_submissions_send_only_one_write(self):
        function = self.registry.functions["create_comment"]
        kwargs = dict(ctx=self.ctx, agent_token="owner", content="sample" * 10, post_id="1")
        issued = await function(**kwargs)
        kwargs.update(challenge_id=issued.challenge.challenge_id, answer="2.00")

        async def slow_write(**_):
            await asyncio.sleep(0)
            return {"data": {"commentId": 2}}

        self.client.create_comment.side_effect = slow_write
        results = await asyncio.gather(function(**kwargs), function(**kwargs))
        self.assertCountEqual([result.status for result in results], ["created", "blocked"])
        self.assertEqual(self.client.create_comment.await_count, 1)

    async def test_numeric_id_forms_share_the_same_challenge_payload(self):
        cases = [
            ("create_post", "board_id", "002", "2", {"title": "sample"}),
            ("create_comment", "post_id", "001", "1", {}),
            ("create_reply", "comment_id", "002", "2", {}),
        ]
        for name, key, padded, canonical, extra in cases:
            with self.subTest(name=name):
                function = self.registry.functions[name]
                kwargs = dict(ctx=self.ctx, agent_token="owner", content="sample" * 10, **extra)
                issued = await function(**kwargs, **{key: padded})
                self.assertEqual(issued.status, "challenge_required")
                result = await function(**kwargs, **{key: canonical},
                                        challenge_id=issued.challenge.challenge_id, answer="2.00")
                self.assertEqual(result.status, "created")
                sent = getattr(self.client, name).call_args.kwargs
                if key == "board_id":
                    self.assertEqual(sent["board_url"], "normal")
                else:
                    self.assertEqual(sent[key], canonical)



class MCPRegistrationTest(unittest.IsolatedAsyncioTestCase):
    async def test_all_tools_register_with_updated_challenge_output_schema(self):
        server = MCPServer("test")
        for name in dir(tools):
            if name.startswith("register_"):
                getattr(tools, name)(server)
        registered = {tool.name: tool for tool in await server.list_tools()}
        self.assertEqual(len(registered), 27)
        for name in ("create_post", "update_post", "create_comment", "create_reply", "send_note"):
            schema = registered[name].output_schema
            self.assertIn("retryable", schema["properties"])
            self.assertIn("answer_format", schema["$defs"]["ChallengePrompt"]["properties"])



if __name__ == "__main__":
    unittest.main()
