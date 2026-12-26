"""Audit routes with eagerly evaluated annotations for locally scoped dependencies."""

import json
import logging
from collections.abc import AsyncGenerator, Awaitable, Callable, Mapping
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Annotated, LiteralString, Protocol, TypedDict

import httpx
from fastapi import Depends, FastAPI, Header, HTTPException, Query
from pydantic import BaseModel

from .config import Settings
from .json_data import json_object
from .mute_ledger import MemberBusyError, MuteLedger
from .database import database_integer
from .repository import AuditRepository, OutstandingBan, edited_content_notice
from .telegram_init_data import InitDataError, TelegramIdentity, verify_init_data

logger = logging.getLogger(__name__)
logger.addHandler(logging.NullHandler())


class ReviewAction(BaseModel):
    note: str = ""
    # Of the message as the administrator saw it. Older pages do not send it and have to be reloaded.
    content_version: int | None = None
    # Of the event as it was shown. Checked if sent, so that a page from before another decision
    # does not overturn it unseen.
    review_status: str | None = None
    # Likewise: changes with every ban, unban and decision, also one that was only partly carried out.
    decision_version: int | None = None


GroupAdminChecker = Callable[[int, int], Awaitable[bool]]


class AuditModerationGateway(Protocol):
    async def ban_member(self, chat_id: int, user_id: int) -> None: ...

    async def delete_message(self, chat_id: int, message_id: int) -> None:
        """Returns as well if the message is already gone."""
        ...

    async def unban_member(self, chat_id: int, user_id: int) -> None: ...

    async def restore_permissions(self, chat_id: int, user_id: int) -> None: ...


class TelegramCallError(RuntimeError):
    """Telegram refused a request. Says why, without the address, which has the Bot's token in it."""

    def __init__(self, method: str, status_code: int, description: str) -> None:
        super().__init__(f"Telegram {method} rejected ({status_code}): {description}")
        self.status_code: int = status_code
        self.description: str = description


def _was_refused(error: Exception) -> bool:
    """Whether the request certainly had no effect. After a timeout or a server error nobody knows."""
    if isinstance(error, TelegramCallError):
        return 400 <= error.status_code < 500
    return not isinstance(error, (httpx.HTTPError, OSError))


class TelegramAuditModerationGateway:
    """Telegram actions executed by the separately deployed audit-api service."""

    def __init__(self, bot_token: str) -> None:
        self.bot_token: str = bot_token

    async def _call(self, method: str, payload: dict[str, object]) -> None:
        async with httpx.AsyncClient(timeout=10.0) as client:
            response = await client.post(
                f"https://api.telegram.org/bot{self.bot_token}/{method}", json=payload
            )
        try:
            result = json_object(response.content)
        except (ValueError, TypeError):  # not from the Bot API itself, such as a proxy's error page
            result = {}
        if not response.is_success or result.get("ok") is not True:
            raise TelegramCallError(method, response.status_code, str(result.get("description", "unknown error")))

    async def ban_member(self, chat_id: int, user_id: int) -> None:
        if user_id < 0:  # a channel that somebody posts as
            await self._call("banChatSenderChat", {"chat_id": chat_id, "sender_chat_id": user_id})
            return
        await self._call("banChatMember", {"chat_id": chat_id, "user_id": user_id})

    async def delete_message(self, chat_id: int, message_id: int) -> None:
        try:
            await self._call("deleteMessage", {"chat_id": chat_id, "message_id": message_id})
        except TelegramCallError as error:
            if "message to delete not found" not in error.description.casefold():
                raise
            logger.info("audit_api.message_already_absent chat_id=%s message_id=%s", chat_id, message_id)

    async def unban_member(self, chat_id: int, user_id: int) -> None:
        if user_id < 0:
            await self._call("unbanChatSenderChat", {"chat_id": chat_id, "sender_chat_id": user_id})
            return
        await self._call("unbanChatMember", {"chat_id": chat_id, "user_id": user_id, "only_if_banned": True})

    async def restore_permissions(self, chat_id: int, user_id: int) -> None:
        if user_id < 0:  # a channel is either banned or not
            return
        await self._call(
            "restrictChatMember",
            {
                "chat_id": chat_id,
                "user_id": user_id,
                "permissions": {
                    "can_send_messages": True,
                    "can_send_audios": True,
                    "can_send_documents": True,
                    "can_send_photos": True,
                    "can_send_videos": True,
                    "can_send_video_notes": True,
                    "can_send_voice_notes": True,
                    "can_send_polls": True,
                    "can_send_other_messages": True,
                    "can_add_web_page_previews": True,
                    "can_change_info": False,
                    "can_invite_users": True,
                    "can_pin_messages": False,
                    "can_manage_topics": False,
                },
            },
        )


def create_app(
    settings: Settings,
    repository: AuditRepository,
    group_admin_checker: GroupAdminChecker | None = None,
    moderation_gateway: AuditModerationGateway | None = None,
) -> FastAPI:
    app = FastAPI(title="Misaka Guard Audit API", version="0.1.0")
    checker = group_admin_checker or _build_group_admin_checker(settings)
    gateway = moderation_gateway or TelegramAuditModerationGateway(settings.telegram_bot_token)

    async def require_scoped_admin(
        chat_id: Annotated[int, Query()],
        init_data: Annotated[str, Header(alias="X-Telegram-Init-Data")],
    ) -> TelegramIdentity:
        try:
            identity = verify_init_data(init_data, settings.telegram_bot_token)
        except InitDataError as error:
            logger.warning("audit_api.invalid_init_data reason=%s", error)
            raise HTTPException(status_code=401, detail=str(error)) from error
        if chat_id not in settings.allowed_group_ids:
            logger.warning("audit_api.scope_denied user_id=%s chat_id=%s", identity.user_id, chat_id)
            raise HTTPException(status_code=403, detail="Chat is not enabled for audit")
        is_allowed = identity.user_id in settings.admin_user_ids or await checker(identity.user_id, chat_id)
        if not is_allowed:
            logger.warning("audit_api.access_denied user_id=%s chat_id=%s", identity.user_id, chat_id)
            raise HTTPException(status_code=403, detail="Telegram user is not an administrator")
        return identity

    def healthcheck() -> dict[str, str]:
        return {"status": "ok"}

    _ = app.get("/healthz")(healthcheck)

    def summary(
        chat_id: Annotated[int, Query()],
        _admin: Annotated[TelegramIdentity, Depends(require_scoped_admin)],
    ) -> dict[str, int]:
        rows = repository.query_all(
            "SELECT action, COUNT(*) AS count FROM moderation_events WHERE chat_id = %s GROUP BY action",
            (chat_id,),
        )
        counts = {str(row["action"]): database_integer(row["count"]) for row in rows}
        return {
            "permanent_bans": counts.get("permanent_ban", 0),
            "pending_review": counts.get("needs_review", 0),
            "quarantined": counts.get("quarantine", 0),
            "total": sum(counts.values()),
        }

    _ = app.get("/v1/audit/summary")(summary)

    def list_events(
        chat_id: Annotated[int, Query()],
        _admin: Annotated[TelegramIdentity, Depends(require_scoped_admin)],
        status: str | None = None,
        action_filter: Annotated[str | None, Query(alias="filter")] = None,
        query: Annotated[str | None, Query(max_length=100)] = None,
        before_id: Annotated[int | None, Query(gt=0)] = None,
        limit: Annotated[int, Query(ge=1, le=100)] = 30,
    ) -> dict[str, object]:
        clauses: list[LiteralString] = ["chat_id = %s"]
        parameters: list[object] = [chat_id]
        if before_id is not None:
            clauses.append("id < %s")
            parameters.append(before_id)
        if status:
            clauses.append("review_status = %s")
            parameters.append(status)
        if action_filter == "banned":
            clauses.append("action = %s")
            parameters.append("permanent_ban")
        elif action_filter == "review":
            clauses.append("(action = %s OR action = %s)")
            parameters.extend(["needs_review", "quarantine"])
        elif action_filter == "restored":
            # Not a message that was only allowed: that says nothing about the member.
            clauses.append("(action = %s OR (review_status = %s AND action <> %s))")
            parameters.extend(["release", "false_positive", "allow"])
        elif action_filter == "allowed":
            clauses.append("action = %s")
            parameters.append("allow")
        elif action_filter:
            raise HTTPException(status_code=422, detail="Unknown audit filter")
        if query:
            clauses.append("(raw_text LIKE %s OR username LIKE %s)")
            parameters.extend([f"%{query}%", f"%{query}%"])
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"""
            SELECT id, chat_id, message_id, user_id, username, raw_text, normalized_text,
                   urls_json, signals_json, verdict_json, action, review_status,
                   reviewed_by_user_id, reviewed_at, created_at, updated_at,
                   content_version, ban_carried_out, decision_version, flagged_text,
                   CASE WHEN EXISTS (
                       SELECT 1 FROM blocked_indicators WHERE indicator_type='telegram_user_id'
                         AND indicator_value=CAST(moderation_events.user_id AS TEXT)
                   ) THEN 1 ELSE 0 END AS member_blocked
            FROM moderation_events {where}
            ORDER BY id DESC LIMIT %s
        """
        # One extra row tells the client whether another cursor page exists.
        parameters.append(limit + 1)
        rows = repository.query_all(sql, parameters)
        has_more = len(rows) > limit
        page = rows[:limit]
        return {
            "items": [_serialize_event(row) for row in page],
            "next_before_id": page[-1]["id"] if has_more and page else None,
        }

    _ = app.get("/v1/audit/events")(list_events)

    def get_event(
        event_id: int,
        chat_id: Annotated[int, Query()],
        _admin: Annotated[TelegramIdentity, Depends(require_scoped_admin)],
    ) -> dict[str, object]:
        row = repository.query_one(
            "SELECT * FROM moderation_events WHERE id = %s AND chat_id = %s",
            (event_id, chat_id),
        )
        if row is None:
            raise HTTPException(status_code=404, detail="Audit event not found")
        return _serialize_event(row)

    _ = app.get("/v1/audit/events/{event_id}")(get_event)

    @asynccontextmanager
    async def member_turn(chat_id: int, user_id: int) -> AsyncGenerator[Callable[[], None]]:
        """One decision about a member at a time, from the first request to its stored result.

        Shared with the Bot, so its own actions wait as well. The value proves that the turn is
        still ours: a result that something newer has overtaken must not be stored.
        """
        ledger = MuteLedger(repository)
        try:
            async with ledger.member_lock(chat_id, user_id, wait_seconds=30.0, settled=False) as lock:
                yield lambda: ledger.confirm(lock)
        except MemberBusyError as error:
            raise HTTPException(status_code=409, detail="正在处理该用户的另一项操作，请稍后再试") from error

    async def confirm_ban(
        event_id: int,
        body: ReviewAction,
        chat_id: Annotated[int, Query()],
        admin: Annotated[TelegramIdentity, Depends(require_scoped_admin)],
    ) -> dict[str, object]:
        event = _get_event_target(repository, event_id, chat_id)
        version = _displayed_version(event, body)
        async with member_turn(chat_id, event["user_id"]) as still_ours:
            event = _get_event_target(repository, event_id, chat_id)
            _ = _displayed_version(event, body)  # it may have been edited while this waited for its turn
            # Carried out for this event before, and nobody has tried to lift it: only the rest is left to do.
            if repository.outstanding_ban(event_id, chat_id) is not OutstandingBan.STANDS:
                announced = repository.begin_ban(event_id, chat_id)
                try:
                    await gateway.ban_member(chat_id, event["user_id"])
                except Exception as error:
                    logger.exception("audit_api.confirm_ban_telegram_failed event_id=%s", event_id)
                    if not _was_refused(error):
                        raise HTTPException(
                            status_code=502, detail="未能确认 Telegram 是否已封禁，审计记录未更新，请重新确认封禁或恢复"
                        ) from error
                    still_ours()
                    if announced:
                        repository.cancel_ban(event_id, chat_id)
                    raise HTTPException(status_code=502, detail="Telegram 封禁失败，审计记录未更新") from error
                still_ours()
                # At once: the member is banned, whatever becomes of the message and its review.
                repository.block_user(
                    event["user_id"], "管理员在审计页确认封禁", datetime.now(timezone.utc).isoformat(),
                    banned_for=(event_id, chat_id),
                )
            if repository.moderation_event_version(event_id, chat_id) != version:
                raise _edited_meanwhile(
                    repository, event_id, chat_id, "已封禁该用户。", banned=True
                )  # and nobody has seen what would be deleted now
            try:
                await gateway.delete_message(chat_id, event["message_id"])
            except Exception as error:
                logger.exception("audit_api.confirm_ban_delete_failed event_id=%s", event_id)
                raise HTTPException(
                    status_code=502,
                    detail="已封禁该用户，但原消息删除失败，本条仍为待复核。再次确认只会重试删除，也可先在群内手动删除",
                ) from error
            still_ours()
            confirmed = _update_review(
                repository, event_id, chat_id, version, "confirmed", "permanent_ban", admin, done="已封禁该用户。"
            )
            # As on the card: only the version that was decided about leaves the group context.
            _ = repository.invalidate_group_message(
                chat_id, event["message_id"], "invalidated", datetime.now(timezone.utc).isoformat()
            )
            return confirmed

    _ = app.post("/v1/audit/events/{event_id}/confirm-ban")(confirm_ban)

    async def restore(
        event_id: int,
        body: ReviewAction,
        chat_id: Annotated[int, Query()],
        admin: Annotated[TelegramIdentity, Depends(require_scoped_admin)],
    ) -> dict[str, object]:
        event = _get_event_target(repository, event_id, chat_id)
        version = _displayed_version(event, body)
        async with member_turn(chat_id, event["user_id"]) as still_ours:
            _ = _displayed_version(_get_event_target(repository, event_id, chat_id), body)
            if repository.verification_in_progress(chat_id, event["user_id"]):
                # Telegram has one restriction per member, and now it is the one of the verification.
                raise HTTPException(
                    status_code=409,
                    detail="该成员正在进行入群验证，暂不能恢复权限。请先在群内的验证消息中处理；如只需解除封禁，请用 /unban。",
                )
            doubted = repository.doubt_bans(chat_id, event["user_id"])
            try:
                await gateway.unban_member(chat_id, event["user_id"])
            except Exception as error:
                logger.exception("audit_api.restore_unban_failed event_id=%s", event_id)
                if not _was_refused(error):
                    raise HTTPException(
                        status_code=502, detail="未能确认 Telegram 是否已解除封禁，审计记录未更新，请重新恢复或确认封禁"
                    ) from error
                still_ours()
                repository.trust_bans(chat_id, doubted)
                raise HTTPException(status_code=502, detail="Telegram 解除封禁失败，审计记录未更新") from error
            try:
                await gateway.restore_permissions(chat_id, event["user_id"])
            except Exception as error:
                logger.exception("audit_api.restore_permissions_failed event_id=%s", event_id)
                raise HTTPException(
                    status_code=502,
                    detail="已解除 Telegram 封禁，但恢复发言权限失败，该用户仍在封禁名单中。请重新恢复或确认封禁",
                ) from error
            still_ours()
            _ = repository.unblock_user(event["user_id"], chat_id)
            return _update_review(
                repository, event_id, chat_id, version, "false_positive", "release", admin, done="已恢复该用户的权限。"
            )

    _ = app.post("/v1/audit/events/{event_id}/restore")(restore)

    return app


def _build_group_admin_checker(settings: Settings) -> GroupAdminChecker:
    async def is_group_administrator(user_id: int, chat_id: int) -> bool:
        if chat_id not in settings.allowed_group_ids:
            return False
        async with httpx.AsyncClient(timeout=5.0) as client:
            try:
                response = await client.get(
                    f"https://api.telegram.org/bot{settings.telegram_bot_token}/getChatMember",
                    params={"chat_id": chat_id, "user_id": user_id},
                )
                _ = response.raise_for_status()
                result = json_object(response.content)
                member = result.get("result")
                status = member.get("status") if isinstance(member, dict) else None
                return result.get("ok") is True and status in {"creator", "owner", "administrator"}
            except (httpx.HTTPError, ValueError, TypeError):
                logger.warning(
                    "audit_api.group_admin_lookup_failed chat_id=%s user_id=%s", chat_id, user_id
                )
        return False

    return is_group_administrator


def _serialize_event(row: Mapping[str, object]) -> dict[str, object]:
    event = dict(row)
    for key in ("urls_json", "signals_json", "verdict_json"):
        if event[key]:
            value = event.pop(key)
            event[key.removesuffix("_json")] = json.loads(value) if isinstance(value, str) else value
        else:
            event[key.removesuffix("_json")] = None
            _ = event.pop(key)
    return event


class _EventTarget(TypedDict):
    user_id: int
    message_id: int
    content_version: int
    review_status: str
    decision_version: int


def _get_event_target(repository: AuditRepository, event_id: int, chat_id: int) -> _EventTarget:
    row = repository.query_one(
        """
        SELECT user_id, message_id, content_version, review_status, decision_version
        FROM moderation_events WHERE id=%s AND chat_id=%s
        """,
        (event_id, chat_id),
    )
    if row is None:
        raise HTTPException(status_code=404, detail="Audit event not found")
    return {
        "user_id": database_integer(row["user_id"]),
        "message_id": database_integer(row["message_id"]),
        "content_version": database_integer(row["content_version"]),
        "review_status": str(row["review_status"]),
        "decision_version": database_integer(row["decision_version"]),
    }


def _displayed_version(event: _EventTarget, body: ReviewAction) -> int:
    """The version that was decided about; refused unless it is still the present one."""
    if body.content_version is None:
        raise HTTPException(status_code=409, detail="审计页面版本过旧，未执行任何操作。请重新打开页面后再处理")
    if body.content_version != event["content_version"]:
        raise HTTPException(status_code=409, detail="该消息已被编辑，未执行任何操作。请按最新内容重新处理")
    if body.review_status is not None and body.review_status != event["review_status"]:
        raise HTTPException(status_code=409, detail="该消息的审核状态已改变，未执行任何操作。请按最新状态重新处理")
    if body.decision_version is not None and body.decision_version != event["decision_version"]:
        raise HTTPException(status_code=409, detail="该成员或消息已有新的处理，未执行任何操作。请按最新状态重新处理")
    return body.content_version


def _edited_meanwhile(repository: AuditRepository, event_id: int, chat_id: int, done: str, *, banned: bool) -> HTTPException:
    notice = edited_content_notice(repository.edited_content(event_id, chat_id), banned=banned)
    return HTTPException(status_code=409, detail=f"{done}该消息在处理期间被编辑，{notice}")


def _update_review(
    repository: AuditRepository,
    event_id: int,
    chat_id: int,
    version: int,
    review_status: str,
    action: str,
    admin: TelegramIdentity,
    *,
    done: str,
) -> dict[str, object]:
    reviewed_at = datetime.now(timezone.utc).isoformat()
    updated = repository.execute_write(
        """UPDATE moderation_events SET review_status=%s, action=%s,
        reviewed_by_user_id=%s, reviewed_at=%s, updated_at=%s, review_claim=NULL, decision_version=decision_version+1
        WHERE id=%s AND chat_id=%s AND content_version=%s""",
        (review_status, action, admin.user_id, reviewed_at, reviewed_at, event_id, chat_id, version),
    )
    if updated != 1:
        logger.warning("audit_api.review_version_superseded event_id=%s version=%s action=%s", event_id, version, action)
        raise _edited_meanwhile(repository, event_id, chat_id, done, banned=action == "permanent_ban")
    logger.info(
        "audit_api.review_updated event_id=%s action=%s review_status=%s operator=%s",
        event_id, action, review_status, admin.user_id,
    )
    return {"id": event_id, "review_status": review_status, "action": action, "operator": admin.user_id}
