from __future__ import annotations

from exceptions import ToolInputError

from collections.abc import Callable
from typing import Any, TypeVar
from uuid import uuid4

from exceptions import (
    AgentSuspended,
    BackendContractError,
    ChallengeContextMismatch,
    ChallengeExpired,
    ChallengeFailed,
    ChallengeRateLimited,
    ChallengeSuspended,
    ChallengeUnknown,
    ChallengeUsed,
    NoviIsAPIError,
    PermissionDenied,
)
from tools.parsing import unwrap_dict_data
from tools.write_errors import write_error_fields
from tools.operations import retained_operation_id, write_operation_id


_Result = TypeVar("_Result")


async def authenticate_write(runtime: Any, agent_token: str) -> None:
    """Check current identity before allocating or mutating any challenge state."""
    if not agent_token.strip() or len(agent_token) > 4096:
        raise ToolInputError("agent_token must be nonempty and at most 4096 characters.")
    data = unwrap_dict_data(await runtime.client.get_agent_status(token=agent_token))
    status = data.get("status")
    if not isinstance(status, str) or not status:
        raise BackendContractError("Agent status response is missing status.")
    if status == "suspended":
        raise AgentSuspended("Agent is suspended.")
    if status not in {"active", "claimed"}:
        raise PermissionDenied("Agent must be active or claimed before requesting a write challenge.")


def require_challenge_pair(challenge_id: str | None, answer: str | None) -> None:
    if (challenge_id is None) != (answer is None):
        raise ToolInputError("challenge_id and answer must be provided together")


def recovery_response_operation_id(
    *, runtime: Any, owner_key: str, challenge_id: str | None, operation_id: str | None,
) -> str | None:
    """Use owner-bound metadata for responses without altering verification input."""
    if challenge_id is not None:
        try:
            return retained_operation_id(runtime.challenge_manager.recovery_operation_id(
                owner_key=owner_key, challenge_id=challenge_id,
            ))
        except ChallengeUnknown:
            pass
    return retained_operation_id(operation_id)


def check_replay_result(
    *, runtime: Any, result_factory: Callable[..., _Result], owner_key: str,
    challenge_id: str | None, operation_id: str | None,
) -> _Result | None:
    """Preserve uncertain previous writes before fallible backend prerequisites."""
    if challenge_id is None:
        return None
    try:
        original_operation_id = runtime.challenge_manager.recovery_operation_id(
            owner_key=owner_key, challenge_id=challenge_id,
        )
        runtime.challenge_manager.check_replay(owner_key=owner_key, challenge_id=challenge_id)
    except (ChallengeUsed, ChallengeUnknown) as exc:
        recovery_key = original_operation_id if isinstance(exc, ChallengeUsed) else operation_id
        return result_factory(
            status="blocked", error=challenge_error_code(exc), message=str(exc),
            operation_id=retained_operation_id(recovery_key), retryable=False,
        )
    return None


async def prepare_write_challenge(
    *, runtime: Any, result_factory: Callable[..., _Result], owner_key: str,
    action: str, payload: dict[str, Any], challenge_id: str | None,
    answer: str | None, operation_id: str | None, reissue_context_mismatch: bool = True,
) -> _Result | None:
    """Authenticate and check a write that has no other backend prerequisites."""
    bound_payload = dict(payload, operation_id=write_operation_id(challenge_id, operation_id)
                         if challenge_id else operation_id)
    replay = check_replay_result(
        runtime=runtime, result_factory=result_factory, owner_key=owner_key,
        challenge_id=challenge_id, operation_id=operation_id,
    )
    if replay is not None:
        return replay
    try:
        await authenticate_write(runtime, owner_key)
    except NoviIsAPIError as exc:
        # Another request may have consumed this challenge while auth was in flight.
        replay = check_replay_result(
            runtime=runtime, result_factory=result_factory, owner_key=owner_key,
            challenge_id=challenge_id, operation_id=operation_id,
        )
        if replay is not None:
            return replay
        return result_factory(**write_error_fields(exc, operation_id=recovery_response_operation_id(
            runtime=runtime, owner_key=owner_key, challenge_id=challenge_id, operation_id=operation_id,
        )))
    if challenge_id is None:
        return issue_challenge_result(
            runtime=runtime, result_factory=result_factory, owner_key=owner_key,
            action=action, payload=bound_payload,
        )
    return verify_or_reissue_challenge(
        runtime=runtime, result_factory=result_factory, owner_key=owner_key,
        action=action, payload=bound_payload, challenge_id=challenge_id, answer=answer,
        supplied_operation_id=operation_id, reissue_context_mismatch=reissue_context_mismatch,
    )


def issue_challenge_result(
    *,
    runtime: Any,
    result_factory: Callable[..., _Result],
    owner_key: str,
    action: str,
    payload: dict[str, Any],
    error: str | None = None,
    message: str | None = None,
) -> _Result:
    challenge_id = str(uuid4())
    payload = dict(payload)
    original_operation_id = payload.get("operation_id")
    recovery_key = retained_operation_id(original_operation_id)
    operation_id = write_operation_id(challenge_id, original_operation_id)
    if operation_id is not None or "operation_id" in payload:
        payload["operation_id"] = operation_id
    try:
        challenge = runtime.challenge_manager.issue_challenge(
            challenge_id=challenge_id,
            owner_key=owner_key,
            action=action,
            payload=payload,
        )
    except (ChallengeSuspended, ChallengeRateLimited) as exc:
        return _limited_result(result_factory, exc, operation_id=recovery_key)
    return result_factory(
        status="challenge_required",
        challenge=challenge,
        operation_id=write_operation_id(challenge.challenge_id, payload.get("operation_id")),
        error=error,
        message=message,
        retryable=True,
    )


def verify_or_reissue_challenge(
    *,
    runtime: Any,
    result_factory: Callable[..., _Result],
    owner_key: str,
    action: str,
    payload: dict[str, Any],
    challenge_id: str,
    answer: str,
    reissue_context_mismatch: bool = True,
    supplied_operation_id: str | None = None,
) -> _Result | None:
    try:
        operation_id = retained_operation_id(runtime.challenge_manager.recovery_operation_id(
            owner_key=owner_key, challenge_id=challenge_id,
        ))
    except ChallengeUnknown as exc:
        # This verification helper runs after authentication. Preserve its
        # bounded failure bookkeeping, while hiding foreign/missing state and
        # never issuing a replacement or manufacturing an operation key.
        try:
            runtime.challenge_manager.verify_challenge(
                owner_key=owner_key, action=action, challenge_id=challenge_id, answer=answer, payload=payload,
            )
        except (ChallengeExpired, ChallengeFailed, ChallengeRateLimited, ChallengeSuspended, ChallengeUnknown, ChallengeUsed):
            pass
        return result_factory(status="blocked", error="challenge_unknown", message=str(exc),
                              operation_id=retained_operation_id(supplied_operation_id), retryable=False)
    try:
        runtime.challenge_manager.verify_challenge(
            owner_key=owner_key,
            action=action,
            challenge_id=challenge_id,
            answer=answer,
            payload=payload,
        )
    except (ChallengeSuspended, ChallengeRateLimited) as exc:
        return _limited_result(result_factory, exc, operation_id=operation_id)
    except (ChallengeUsed, ChallengeUnknown) as exc:
        return result_factory(
            status="blocked",
            error=challenge_error_code(exc),
            operation_id=operation_id,
            message=str(exc),
            retryable=False,
        )
    except (ChallengeExpired, ChallengeFailed) as exc:
        if isinstance(exc, ChallengeContextMismatch) and not reissue_context_mismatch:
            return result_factory(
                status="blocked",
                error="challenge_context_mismatch",
                operation_id=operation_id,
                message="The write target or payload changed. Review the current target and original write before requesting a new challenge.",
                retryable=False,
            )
        replacement_payload = dict(payload)
        if operation_id is not None or "operation_id" in replacement_payload:
            replacement_payload["operation_id"] = operation_id
        return issue_challenge_result(
            runtime=runtime,
            result_factory=result_factory,
            owner_key=owner_key,
            action=action,
            payload=replacement_payload,
            error=challenge_error_code(exc),
            message=str(exc),
        )
    return None


def _limited_result(
    result_factory: Callable[..., _Result], exc: ChallengeSuspended | ChallengeRateLimited,
    *, operation_id: str | None = None,
) -> _Result:
    suspended = isinstance(exc, ChallengeSuspended)
    return result_factory(
        status="challenge_suspended" if suspended else "challenge_rate_limited",
        operation_id=operation_id,
        error="challenge_suspended" if suspended else exc.code,
        message=str(exc),
        retry_after_seconds=exc.retry_after,
        retryable=True,
    )


def challenge_error_code(exc: Exception) -> str:
    if isinstance(exc, ChallengeExpired):
        return "challenge_expired"
    if isinstance(exc, ChallengeUsed):
        return "challenge_used"
    if isinstance(exc, ChallengeUnknown):
        return "challenge_unknown"
    return "challenge_failed"
