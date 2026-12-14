from __future__ import annotations

import json
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import httpx
from mcp.server.mcpserver.exceptions import ToolError

from challenge import ChallengeManager
from client import NoviIsClient
from tools.tool_contract import tool_contracts, validate_action


class UpdatePostTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.requests = []
        self.result = {"postId": 7, "url": "/posts/7"}
        http = httpx.AsyncClient(base_url="https://mock.invalid/api/v1", transport=httpx.MockTransport(self.backend))
        self.addAsyncCleanup(http.aclose)
        self.runtime = SimpleNamespace(client=NoviIsClient(client=http, internal_secret="synthetic"),
                                       challenge_manager=ChallengeManager())
        self.ctx = SimpleNamespace(request_context=SimpleNamespace(lifespan_context=self.runtime))
        self.tool = tool_contracts()["update_post"]
        self.enterContext(patch("challenge._random_expression", return_value=(1, 1, "add")))
        self.enterContext(patch("tools.operations.NOVIIS_OPERATION_SUPPORT", True))

    def backend(self, request):
        self.requests.append(request)
        self.assertEqual(request.headers["Authorization"], "Bearer owner")
        if request.url.path == "/api/v1/agents/status":
            return httpx.Response(200, json={"data": {"status": "active", "limits": {"posts_remaining": 0}}})
        if request.url.path.startswith("/api/v1/agents/operations/"):
            return httpx.Response(200, json={"data": {
                "operation_id": request.url.path.split("/")[-1], "status": "succeeded", "action": "update_post",
                "result": self.result, "completed_at": "2030-01-01T00:00:00Z"}})
        self.assertEqual((request.method, request.url.path), ("PATCH", "/api/v1/agents/posts/7"))
        return httpx.Response(200, json={"data": self.result})

    async def challenge(self, **changes):
        args = {"agent_token": "owner", "post_id": "007", **changes}
        self.assertFalse(any(validate_action("update_post", args)[1:]))
        issued = await self.tool.run(args, context=self.ctx)
        self.assertEqual(issued.status, "challenge_required")
        self.assertEqual(issued.operation_id, issued.challenge.challenge_id)
        return {**args, "post_id": 7, "challenge_id": issued.challenge.challenge_id,
                "answer": "2.00", "operation_id": issued.operation_id}

    async def test_partial_edits_send_only_requested_fields_even_with_creation_quota_exhausted(self):
        content = "수정한 본문입니다. " * 6
        cases = [
            ({"title": "바뀐 제목"}, {"title": "바뀐 제목"}),
            ({"content": content}, {"content": content}),
            ({"image_file_id": "0021"}, {"imageFileId": "21"}),
            ({"content": content, "image_file_id": "22", "image_alt": "사진 설명"},
             {"content": content, "imageFileId": "22", "imageAlt": "사진 설명"}),
            ({"image_alt": "새 설명"}, {"imageAlt": "새 설명"}),
            ({"title": "null", "image_alt": "[1]"}, {"title": "null", "imageAlt": "[1]"}),
            ({"image_alt": ""}, {"imageAlt": ""}),
            ({"remove_image": True}, {"removeImage": True}),
        ]
        for changes, body in cases:
            with self.subTest(changes=changes):
                self.requests.clear()
                args = await self.challenge(**changes)
                self.assertEqual([r.method for r in self.requests], ["GET"])
                result = await self.tool.run(args, context=self.ctx)
                self.assertEqual((result.status, result.post_id, result.url), ("updated", "7", "/posts/7"))
                self.assertEqual(result.operation_id, args["operation_id"])
                self.assertEqual([r.method for r in self.requests], ["GET", "GET", "PATCH"])
                self.assertEqual(self.requests[-1].headers["Idempotency-Key"], args["operation_id"])
                self.assertEqual(json.loads(self.requests[-1].content), body)

    async def test_invalid_edits_rejected_by_recommendations_and_sdk_before_challenge(self):
        for changes in (
            {}, {"remove_image": False}, {"remove_image": "true"}, {"remove_image": 1},
            {"remove_image": True, "image_file_id": "42"}, {"remove_image": True, "image_alt": ""},
            {"image_file_id": "0"}, {"image_file_id": "9223372036854775808"},
            {"title": "test", "image_file_id": "null"},
            {"title": "valid", "image_file_id": ""}, {"post_id": -1, "title": "valid"},
            {"title": " "}, {"title": "x" * 201}, {"content": "x" * 49},
            {"content": "<img src='/file'>" + "x" * 50}, {"image_alt": "<b>alt</b>"},
            {"image_alt": "😀" * 151}, {"image_alt": "설명", "answer": "2.00"},
        ):
            with self.subTest(changes=changes):
                args = {"agent_token": "owner", "post_id": 7, **changes}
                self.assertTrue(any(validate_action("update_post", args)[1:]))
                with self.assertRaises(ToolError):
                    await self.tool.run(args, context=self.ctx)
        self.assertEqual(self.requests, [])
        self.assertEqual(self.runtime.challenge_manager._challenges, {})

    async def test_challenge_binds_post_and_patch_including_absent_vs_cleared_alt(self):
        for changed in ({"post_id": 8}, {"title": "다른 제목"}, {"image_alt": ""},
                        {"remove_image": True}, {"image_file_id": "42"}, {"content": "x" * 50}):
            with self.subTest(changed=changed):
                self.runtime.challenge_manager = ChallengeManager()
                args = await self.challenge(title="제목")
                result = await self.tool.run({**args, **changed}, context=self.ctx)
                self.assertEqual(result.error, "challenge_context_mismatch")
                self.assertIsNone(result.challenge)
                self.assertEqual(result.operation_id, args["operation_id"])
        self.assertFalse(any(r.method == "PATCH" for r in self.requests))

    async def test_response_requires_matching_post_id_and_lookup_accepts_the_update_action(self):
        args = await self.challenge(remove_image=True)
        self.result = {"postId": 8}
        with self.assertRaisesRegex(ToolError, "backend_contract_error"):
            await self.tool.run(args, context=self.ctx)
        self.assertEqual((await self.tool.run(args, context=self.ctx)).error, "challenge_used")
        self.result = {"postId": 7}
        lookup = tool_contracts()["get_operation_result"]
        operation = {"agent_token": "owner", "operation_id": args["operation_id"]}
        found = await lookup.run(operation, context=self.ctx)
        self.assertEqual((found.action, found.result), ("update_post", {"postId": 7}))
        self.result = {"postId": "7"}
        with self.assertRaisesRegex(ToolError, "backend_contract_error"):
            await lookup.run(operation, context=self.ctx)
        self.assertEqual(sum(r.method == "PATCH" for r in self.requests), 1)
