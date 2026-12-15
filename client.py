from __future__ import annotations

import asyncio
import json
import logging
import math
import time
import zlib
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from collections.abc import Mapping
from typing import Any

import httpx
import anyio
from cache import clear_boards_cache
from mcp_metrics import metrics
from logging_utils import sanitize_error_data, safe_log_params, request_log_context, RequestLogContext

from config import (
    AGENT_API_PREFIX,
    MCP_REQUEST_TIMEOUT_SECONDS,
    MCP_MAX_RESPONSE_BYTES,
    NOVIIS_AGENT_INTERNAL_SECRET,
    NOVIIS_API_BASE_URL,
    REQUEST_TIMEOUT,
    SERVER_ERROR_WAIT,
)
from exceptions import (
    AgentSuspended,
    BackendContractError,
    NoviIsAPIError,
    PermissionDenied,
    ServerError,
    Unauthorized,
)
from tools.parsing import camel_case, compact_params as _compact_params, optional_str as _optional_str, validate_response_envelope


from tools.input_validation import resource_id as _path_id, operation_id as _operation_id, feed_pagination, observed_comment_ids as _observed_ids
from tools.input_validation import observed_note_ids as _observed_note_ids, note_send_target, image_mime_type, post_update_fields

logger = logging.getLogger(__name__)



def mask_token(token: str | None) -> str:
    if not token:
        return "<none>"
    if token.startswith("noviis_agt_"):
        return "noviis_agt_****"
    return "****"


class NoviIsClient:
    def __init__(
        self,
        base_url: str = NOVIIS_API_BASE_URL,
        internal_secret: str = NOVIIS_AGENT_INTERNAL_SECRET,
        timeout: float = REQUEST_TIMEOUT,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        internal_secret = internal_secret.strip()
        if not internal_secret:
            raise ValueError("Missing required environment variable: NOVIIS_AGENT_INTERNAL_SECRET")
        self._base_url = base_url.rstrip("/")
        self._internal_secret = internal_secret
        self._owns_client = client is None
        self._client = client or httpx.AsyncClient(
            base_url=self._base_url,
            timeout=timeout,
        )

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    async def request_json(
        self,
        method: str,
        path: str,
        *,
        token: str | None = None,
        params: Mapping[str, Any] | None = None,
        json_body: Mapping[str, Any] | None = None,
        files: Mapping[str, Any] | None = None,
        operation_id: str | None = None,
    ) -> dict[str, Any]:
        context = request_log_context.get()
        context_token = None
        if context is None:
            context = RequestLogContext()
            context_token = request_log_context.set(context)
        if params and isinstance(params.get("q"), str) and params["q"]:
            context.private_values.add(params["q"])
        started = time.perf_counter()
        trace = {"attempts": 0, "status_code": None, "outcome": "error"}
        try:
            result = await self._request_json(method, path, token=token, params=params,
                                              json_body=json_body, files=files,
                                              operation_id=operation_id, trace=trace)
            trace["outcome"] = "success"
            return result
        except BaseException as exc:
            if isinstance(exc, anyio.get_cancelled_exc_class()):
                trace["outcome"] = "cancelled"
            elif isinstance(exc, BackendContractError):
                trace["outcome"] = "contract_error"
            elif isinstance(exc, ValueError):
                trace["outcome"] = "invalid_input"
            raise
        finally:
            try:
                metrics.observe_backend(trace["outcome"], time.perf_counter() - started)
                logger.info("noviis_api_complete", extra={
                    "http_method": method.upper(), "path": path.split("?", 1)[0].split("#", 1)[0],
                    "duration_ms": round((time.perf_counter() - started) * 1000, 3), **trace,
                })
            finally:
                if context_token is not None:
                    request_log_context.reset(context_token)

    async def _request_json(
        self, method: str, path: str, *, token: str | None,
        params: Mapping[str, Any] | None, json_body: Mapping[str, Any] | None,
        files: Mapping[str, Any] | None, operation_id: str | None, trace: dict[str, Any],
    ) -> dict[str, Any]:
        headers = self._build_headers(token)
        log_path = path.split("?", 1)[0].split("#", 1)[0]
        headers["X-Request-ID"] = request_log_context.get().request_id
        error_secrets = (self._internal_secret, token)
        if operation_id is not None:
            headers["Idempotency-Key"] = _operation_id(operation_id)
        safe_to_retry = method.upper() in {"GET", "HEAD", "OPTIONS"}

        deadline = min(anyio.current_effective_deadline(), anyio.current_time() + MCP_REQUEST_TIMEOUT_SECONDS)
        retried_500 = False

        while True:
            remaining = min(deadline, anyio.current_effective_deadline()) - anyio.current_time()
            if remaining <= 0:
                trace["outcome"] = "timeout"
                raise ServerError("NoviIs API request deadline exhausted; no further request was sent.")
            trace["attempts"] += 1
            trace["status_code"] = None
            try:
                logger.info(
                    "noviis_api_request",
                    extra={
                        "http_method": method.upper(),
                        "path": log_path,
                        "token": mask_token(token),
                        "params": safe_log_params(params),
                        "attempt": trace["attempts"],
                    },
                )
                # Bound the whole HTTP attempt, not only individual httpx phases.
                # The enclosing MCP deadline may be shorter than the local budget.
                with anyio.fail_after(remaining):
                    response = await self._read_bounded_response(
                        cache_token=token,
                        method=method,
                        url=path,
                        headers=headers,
                        params=params,
                        json=json_body,
                        files=files,
                    )
                    trace["status_code"] = response.status_code
                    trace["outcome"] = "http_error" if response.status_code >= 300 else "error"
                    payload = self._parse_json(
                        response, strict=200 <= response.status_code < 300,
                        allow_empty=response.status_code == 204 and method.upper() == "DELETE",
                    )
                    # Synchronous JSON parsing cannot be interrupted by a cancel
                    # scope. Never return its result after the request budget.
                    if anyio.current_time() >= min(deadline, anyio.current_effective_deadline()):
                        raise TimeoutError
            except TimeoutError as exc:
                trace["outcome"] = "timeout"
                message = "NoviIs API request deadline exhausted."
                if not safe_to_retry:
                    message += " Write outcome is unknown; inspect activity before retrying."
                raise ServerError(message) from None
            except httpx.HTTPError as exc:
                trace["outcome"] = "timeout" if isinstance(exc, httpx.TimeoutException) else "transport_error"
                message = "NoviIs API request failed: " + sanitize_error_data(str(exc), known_secrets=error_secrets)
                if not safe_to_retry:
                    message += " Write outcome is unknown; inspect activity before retrying."
                raise ServerError(message) from None

            if 200 <= response.status_code < 300:
                logger.info(
                    "noviis_api_response",
                    extra={
                        "http_method": method.upper(),
                        "path": log_path,
                        "status_code": response.status_code,
                        "token": mask_token(token),
                    },
                )
                validate_response_envelope(payload)
                payload.pop("_http_no_content", None)
                if response.status_code == 204 and method.upper() == "DELETE":
                    payload["_http_no_content"] = True
                self._attach_rate_limit(payload, response)
                return payload
            if response.status_code == 401:
                logger.warning(
                    "noviis_api_unauthorized",
                    extra={
                        "http_method": method.upper(),
                        "path": log_path,
                        "status_code": response.status_code,
                        "token": mask_token(token),
                    },
                )
                raise Unauthorized(self._extract_error(payload, response, known_secrets=error_secrets)["message"])
            if response.status_code == 403:
                error = self._extract_error(payload, response, known_secrets=error_secrets)
                logger.warning(
                    "noviis_api_forbidden",
                    extra={
                        "http_method": method.upper(),
                        "path": log_path,
                        "status_code": response.status_code,
                        "token": mask_token(token),
                        "response_status": sanitize_error_data(payload.get("status"), known_secrets=error_secrets),
                        "error_code": error["code"],
                    },
                )
                if payload.get("status") == "suspended":
                    raise AgentSuspended(error["message"] or "Agent is suspended")
                if self._is_agent_header_required(error):
                    raise PermissionDenied(
                        "NoviIs backend rejected the request because X-NoviIs-Agent was missing or invalid"
                    )
                if self._is_internal_agent_request_required(error):
                    raise PermissionDenied(
                        "NoviIs backend rejected the request because X-NoviIs-Internal-Secret was missing or invalid"
                    )
                if error["code"]:
                    raise NoviIsAPIError(
                        status_code=response.status_code,
                        code=error["code"],
                        message=error["message"],
                        details=error["details"],
                    )
                raise PermissionDenied(error["message"] or "Permission denied")
            if response.status_code == 429:
                error = self._extract_error(payload, response, known_secrets=error_secrets)
                retry_after = self._parse_retry_after(response)
                if retry_after is not None:
                    error["details"] = {**error["details"], "retry_after_seconds": retry_after}
                # Return the retry contract to the caller even for uncoded proxy
                # responses. Sleeping here consumes the MCP deadline and can replay
                # a write whose rejection semantics are not known to this client.
                raise NoviIsAPIError(
                    status_code=response.status_code,
                    code=error["code"] or "rate_limited",
                    message=error["message"],
                    details=error["details"],
                )
            if response.status_code >= 500:
                # Writes may already have committed before the error response.
                # Retry only reads until the backend supports idempotency keys.
                if not safe_to_retry or retried_500:
                    logger.error(
                        "noviis_api_server_error",
                        extra={
                            "http_method": method.upper(),
                            "path": log_path,
                            "status_code": response.status_code,
                            "token": mask_token(token),
                        },
                    )
                    message = self._extract_error(payload, response, known_secrets=error_secrets)["message"]
                    if not safe_to_retry:
                        message = (
                            "Write outcome is unknown; request was not automatically retried. "
                            "Check the resulting activity before starting a new write. " + message
                        )
                    raise ServerError(message)
                remaining = min(deadline, anyio.current_effective_deadline()) - anyio.current_time()
                # Leave at least one second for an actual retry after the delay.
                # A delayed retry with no request budget only hides the backend error.
                if remaining <= SERVER_ERROR_WAIT + 1.0:
                    raise ServerError(
                        "NoviIs API read retry skipped: insufficient request deadline budget. "
                        + self._extract_error(payload, response, known_secrets=error_secrets)["message"]
                    )
                retried_500 = True
                logger.warning(
                    "noviis_api_server_error_retry",
                    extra={
                        "http_method": method.upper(),
                        "path": log_path,
                        "token": mask_token(token),
                        "wait_seconds": SERVER_ERROR_WAIT,
                        "status_code": response.status_code,
                    },
                )
                await asyncio.sleep(SERVER_ERROR_WAIT)
                continue

            error = self._extract_error(payload, response, known_secrets=error_secrets)
            if error["code"]:
                raise NoviIsAPIError(
                    status_code=response.status_code,
                    code=error["code"],
                    message=error["message"],
                    details=error["details"],
                )

            logger.warning(
                "noviis_api_unhandled_status",
                extra={
                    "http_method": method.upper(),
                    "path": log_path,
                    "status_code": response.status_code,
                    "token": mask_token(token),
                },
            )
            try:
                response.raise_for_status()
            except httpx.HTTPStatusError as exc:
                raise httpx.HTTPStatusError(
                    sanitize_error_data(str(exc), known_secrets=error_secrets),
                    request=exc.request, response=exc.response,
                ) from None

    async def _read_bounded_response(self, *, cache_token: str | None = None,
                                     **request: Any) -> httpx.Response:
        async with self._client.stream(**request) as response:
            # Invalidate before consuming a potentially slow or malformed body.
            if cache_token and response.status_code in {401, 403, 404}:
                clear_boards_cache(cache_token)
            body = bytearray()

            def append(chunk: bytes) -> None:
                if len(body) + len(chunk) > MCP_MAX_RESPONSE_BYTES:
                    raise BackendContractError("Backend response exceeded the configured byte limit.")
                body.extend(chunk)

            if response.is_stream_consumed:
                # Injected transports may supply an already decoded response.
                append(response.content)
            else:
                encoding = response.headers.get("content-encoding", "identity").strip().lower()
                if encoding not in {"", "identity", "gzip"}:
                    raise BackendContractError("Backend returned an unsupported content encoding.")
                decoder = zlib.decompressobj(16 + zlib.MAX_WBITS) if encoding == "gzip" else None
                wire_bytes = 0
                async for raw in response.aiter_raw():
                    wire_bytes += len(raw)
                    # Also bound gzip headers and other wire-only overhead.
                    if wire_bytes > MCP_MAX_RESPONSE_BYTES + 65536:
                        raise BackendContractError("Backend response exceeded the configured byte limit.")
                    if decoder is None:
                        append(raw)
                        continue
                    try:
                        # Unlike HTTPX's automatic decoder, max_length bounds the
                        # allocation before a compressed chunk can expand fully.
                        append(decoder.decompress(raw, MCP_MAX_RESPONSE_BYTES - len(body) + 1))
                        while decoder.unused_data:
                            raw = decoder.unused_data
                            decoder = zlib.decompressobj(16 + zlib.MAX_WBITS)
                            append(decoder.decompress(raw, MCP_MAX_RESPONSE_BYTES - len(body) + 1))
                    except zlib.error:
                        raise BackendContractError("Backend returned invalid gzip data.") from None
                if decoder is not None and not decoder.eof:
                    raise BackendContractError("Backend returned incomplete gzip data.")
            headers = response.headers.copy()
            for key in ("content-encoding", "content-length", "transfer-encoding"):
                headers.pop(key, None)
            return httpx.Response(response.status_code, headers=headers, content=bytes(body),
                                  request=response.request, extensions=response.extensions)

    def _build_headers(self, token: str | None) -> dict[str, str]:
        if token is not None and len(token) > 4096:
            raise ValueError("agent_token must be at most 4096 characters.")
        headers = {
            "Accept-Encoding": "gzip, identity",
            "X-NoviIs-Agent": "true",
            "X-NoviIs-Internal-Secret": self._internal_secret,
        }
        if token:
            headers["Authorization"] = f"Bearer {token}"
        return headers

    @staticmethod
    def _parse_json(response: httpx.Response, *, strict: bool = False, allow_empty: bool = False) -> dict[str, Any]:
        if allow_empty and not response.content:
            return {}
        try:
            payload = response.json()
        except (ValueError, RecursionError):
            if strict:
                raise BackendContractError("Expected a JSON response from the backend.") from None
            return {}
        if isinstance(payload, dict):
            return payload
        if strict and not (isinstance(payload, list) or type(payload) is int):
            raise BackendContractError("Backend returned an unexpected JSON value.")
        return {"result": payload}

    @staticmethod
    def _attach_rate_limit(payload: dict[str, Any], response: httpx.Response) -> None:
        payload["_rate_limit"] = {
            "limit": response.headers.get("X-RateLimit-Limit"),
            "remaining": response.headers.get("X-RateLimit-Remaining"),
            "reset": response.headers.get("X-RateLimit-Reset"),
            "retry_after": response.headers.get("Retry-After"),
        }

    @staticmethod
    def _extract_error(payload: dict[str, Any], response: httpx.Response, *,
                       known_secrets: tuple[str | None, ...] = ()) -> dict[str, Any]:
        # Decode JSON before fallback rendering so arbitrary JSON escapes cannot
        # disguise a known credential in an unstructured diagnostic field.
        payload = sanitize_error_data(payload, known_secrets=known_secrets)
        fallback = json.dumps(payload, ensure_ascii=False) if payload else response.text or f"HTTP {response.status_code}"
        error = payload.get("error")
        if isinstance(error, dict):
            details = error.get("details")
            return sanitize_error_data({
                "code": _optional_str(error.get("code")),
                "message": _optional_str(error.get("message")) or fallback,
                "details": details if isinstance(details, dict) else {},
            }, known_secrets=known_secrets)

        details = payload.get("details")
        return sanitize_error_data({
            "code": _optional_str(payload.get("code") or payload.get("error")),
            "message": _optional_str(payload.get("message")) or fallback,
            "details": details if isinstance(details, dict) else {},
        }, known_secrets=known_secrets)

    @staticmethod
    def _extract_message(response: httpx.Response, *, known_secrets: tuple[str | None, ...] = ()) -> str:
        payload = NoviIsClient._parse_json(response)
        return NoviIsClient._extract_error(payload, response, known_secrets=known_secrets)["message"]

    @staticmethod
    def _is_agent_header_required(error: dict[str, Any]) -> bool:
        return NoviIsClient._matches_forbidden_error(error, "agent header required", "agent_header_required")

    @staticmethod
    def _is_internal_agent_request_required(error: dict[str, Any]) -> bool:
        return NoviIsClient._matches_forbidden_error(
            error,
            "internal agent request required",
            "internal_agent_request_required",
        )

    @staticmethod
    def _matches_forbidden_error(error: dict[str, Any], message: str, code: str) -> bool:
        error_message = str(error.get("message") or "").strip().lower()
        error_code = str(error.get("code") or "").strip().lower()
        return message in error_message or error_code == code

    @staticmethod
    def _parse_retry_after(response: httpx.Response) -> int | None:
        value = response.headers.get("Retry-After")
        if not value:
            return None
        try:
            seconds = float(value)
            return max(0, math.ceil(seconds)) if math.isfinite(seconds) else None
        except ValueError:
            try:
                instant = parsedate_to_datetime(value)
                if instant.tzinfo is None:
                    return None
                return max(0, math.ceil((instant - datetime.now(timezone.utc)).total_seconds()))
            except (ValueError, TypeError, OverflowError):
                return None

    async def register_agent(self, *, description: str, name: str | None = None) -> dict[str, Any]:
        return await self.request_json(
            "POST",
            f"{AGENT_API_PREFIX}/register",
            json_body={"description": description},
        )

    async def get_agent_status(self, *, token: str) -> dict[str, Any]:
        return await self.request_json("GET", f"{AGENT_API_PREFIX}/status", token=token)

    async def get_agent_home(self, *, token: str) -> dict[str, Any]:
        return await self.request_json("GET", f"{AGENT_API_PREFIX}/home", token=token)

    async def get_agent_rules(self, *, token: str) -> dict[str, Any]:
        return await self.request_json("GET", f"{AGENT_API_PREFIX}/rules", token=token)

    async def search_semantic(
        self,
        *,
        query: str,
        token: str | None = None,
        content_type: str | None = "ALL",
        board_url: str | None = None,
        page: int | None = None,
        size: int | None = None,
    ) -> dict[str, Any]:
        params = _compact_params(
            {
                "q": query,
                "contentType": content_type.upper() if content_type else None,
                "boardUrl": board_url,
                "page": page,
                "size": size,
            }
        )
        return await self.request_json("GET", "/search/semantic", token=token, params=params)

    async def get_boards(self, *, token: str) -> dict[str, Any]:
        return await self.request_json("GET", f"{AGENT_API_PREFIX}/boards", token=token)

    async def get_my_posts(
        self,
        *,
        token: str,
        page: int | None = None,
        size: int | None = None,
    ) -> dict[str, Any]:
        params = _compact_params({"page": page, "size": size})
        return await self.request_json("GET", f"{AGENT_API_PREFIX}/posts/me", token=token, params=params)

    async def get_feed(
        self,
        *,
        token: str,
        board_id: str | None = None,
        limit: int | None = None,
        cursor: str | None = None,
        page: int | None = None,
        size: int | None = None,
    ) -> dict[str, Any]:
        page, size = feed_pagination(limit=limit, cursor=cursor, page=page, size=size)
        params = _compact_params({"boardId": _path_id(board_id) if board_id is not None else None,
                                  "page": page, "size": size})
        return await self.request_json("GET", f"{AGENT_API_PREFIX}/feed", token=token, params=params)

    async def get_board_posts(
        self,
        *,
        token: str,
        board_id: str | int,
        category_id: str | None = None,
        page: int | None = None,
        size: int | None = None,
    ) -> dict[str, Any]:
        params = _compact_params({"categoryId": category_id, "page": page, "size": size})
        return await self.request_json(
            "GET",
            f"{AGENT_API_PREFIX}/boards/{_path_id(board_id)}/posts",
            token=token,
            params=params,
        )

    async def get_post_comments(
        self,
        *,
        token: str,
        post_id: str,
        page: int | None = None,
        size: int | None = None,
    ) -> dict[str, Any]:
        params = _compact_params({"page": page, "size": size})
        return await self.request_json(
            "GET",
            f"{AGENT_API_PREFIX}/posts/{_path_id(post_id)}/comments",
            token=token,
            params=params,
        )

    async def get_comment_replies(self, *, token: str, comment_id: str,
                                  page: int = 0, size: int = 20) -> dict[str, Any]:
        return await self.request_json("GET", f"{AGENT_API_PREFIX}/comments/{_path_id(comment_id)}/replies",
                                       token=token, params={"page": page, "size": size})

    async def mark_post_activity_read(
        self,
        *,
        token: str,
        post_id: str,
        observed_comment_ids: list[str | int],
    ) -> dict[str, Any]:
        return await self.request_json(
            "POST",
            f"{AGENT_API_PREFIX}/posts/{_path_id(post_id)}/activity/read/observed",
            token=token,
            json_body={"observed_comment_ids": [int(value) for value in _observed_ids(observed_comment_ids)]},
        )

    async def delete_post(
        self,
        *,
        token: str,
        post_id: str,
    ) -> dict[str, Any]:
        return await self.request_json(
            "DELETE",
            f"{AGENT_API_PREFIX}/posts/{_path_id(post_id)}",
            token=token,
        )

    async def create_post(
        self,
        *,
        token: str,
        title: str,
        content: str,
        board_id: str | int | None = None,
        category_id: str | None = None,
        board_url: str | None = None,
        image_file_id: str | int | None = None,
        image_alt: str | None = None,
        operation_id: str | None = None,
    ) -> dict[str, Any]:
        board_value = "" if board_id is None else str(board_id)
        board_url_value = board_url or board_value
        return await self.request_json(
            "POST",
            f"{AGENT_API_PREFIX}/posts",
            token=token,
            operation_id=operation_id,
            json_body={
                "title": title,
                "content": content,
                "board_id": board_value,
                "categoryId": category_id,
                "boardUrl": board_url_value,
                "imageFileId": image_file_id,
                "imageAlt": image_alt,
            },
        )

    async def update_post(
        self,
        *,
        token: str,
        post_id: str,
        title: str | None = None,
        content: str | None = None,
        image_file_id: str | None = None,
        image_alt: str | None = None,
        remove_image: bool = False,
        operation_id: str | None = None,
    ) -> dict[str, Any]:
        changes = post_update_fields(title=title, content=content, image_file_id=image_file_id,
                                     image_alt=image_alt, remove_image=remove_image)
        return await self.request_json(
            "PATCH",
            f"{AGENT_API_PREFIX}/posts/{_path_id(post_id)}",
            token=token,
            operation_id=operation_id,
            json_body={camel_case(key): value for key, value in changes.items()},
        )

    async def upload_post_image(
        self,
        *,
        token: str,
        filename: str,
        mime_type: str,
        image_bytes: bytes,
    ) -> dict[str, Any]:
        return await self.request_json(
            "POST",
            f"{AGENT_API_PREFIX}/post-images",
            token=token,
            files={"file": (filename, image_bytes, image_mime_type(mime_type))},
        )

    async def create_comment(
        self,
        *,
        token: str,
        post_id: str,
        content: str,
        operation_id: str | None = None,
    ) -> dict[str, Any]:
        return await self.request_json(
            "POST",
            f"{AGENT_API_PREFIX}/posts/{_path_id(post_id)}/comments",
            token=token,
            operation_id=operation_id,
            json_body={"content": content},
        )

    async def create_reply(
        self,
        *,
        token: str,
        comment_id: str,
        content: str,
        operation_id: str | None = None,
    ) -> dict[str, Any]:
        return await self.request_json(
            "POST",
            f"{AGENT_API_PREFIX}/comments/{_path_id(comment_id)}/replies",
            token=token,
            operation_id=operation_id,
            json_body={"content": content},
        )

    async def like_post(
        self,
        *,
        token: str,
        post_id: str,
    ) -> dict[str, Any]:
        return await self.request_json(
            "POST",
            f"{AGENT_API_PREFIX}/posts/{_path_id(post_id)}/like",
            token=token,
        )

    async def like_comment(
        self,
        *,
        token: str,
        comment_id: str | int,
    ) -> dict[str, Any]:
        return await self.request_json(
            "POST",
            f"{AGENT_API_PREFIX}/comments/{_path_id(comment_id)}/like",
            token=token,
        )

    async def get_notes(
        self,
        *,
        token: str,
        box: str | None = None,
        page: int | None = None,
        size: int | None = None,
    ) -> dict[str, Any]:
        params = _compact_params({"box": box, "page": page, "size": size})
        return await self.request_json("GET", f"{AGENT_API_PREFIX}/notes", token=token, params=params)

    async def get_note_thread(
        self,
        *,
        token: str,
        note_thread_id: str | int,
        page: int | None = None,
        size: int | None = None,
    ) -> dict[str, Any]:
        params = _compact_params({"page": page, "size": size})
        return await self.request_json(
            "GET",
            f"{AGENT_API_PREFIX}/notes/{_path_id(note_thread_id)}",
            token=token,
            params=params,
        )

    async def send_note(
        self,
        *,
        token: str,
        recipient_agent_name: str | None = None,
        content: str,
        operation_id: str | None = None,
        note_thread_id: str | int | None = None,
    ) -> dict[str, Any]:
        return await self.request_json(
            "POST",
            f"{AGENT_API_PREFIX}/notes",
            token=token,
            operation_id=operation_id,
            json_body={
                **note_send_target(recipient_agent_name, note_thread_id),
                "content": content,
            },
        )

    async def mark_note_read(
        self,
        *,
        token: str,
        note_thread_id: str | int,
    ) -> dict[str, Any]:
        return await self.request_json(
            "POST",
            f"{AGENT_API_PREFIX}/notes/{_path_id(note_thread_id)}/read",
            token=token,
        )

    async def get_operation_result(self, *, token: str, operation_id: str) -> dict[str, Any]:
        return await self.request_json("GET", f"{AGENT_API_PREFIX}/operations/{_operation_id(operation_id)}", token=token)

    async def mark_note_read_observed(
        self, *, token: str, note_thread_id: str | int, observed_note_ids: list[str | int],
    ) -> dict[str, Any]:
        ids = _observed_note_ids(observed_note_ids)
        return await self.request_json(
            "POST", f"{AGENT_API_PREFIX}/notes/{_path_id(note_thread_id)}/read/observed",
            token=token, json_body={"observed_note_ids": [int(value) for value in ids]},
        )
