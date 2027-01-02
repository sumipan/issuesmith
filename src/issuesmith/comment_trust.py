"""Decide which marked Issue comments may be believed.

This module owns the trust decision and nothing else. It never parses a
marker: each marker keeps its owner module, which passes a classifier
``kind_of(body) -> CommentKind | None`` that returns ``None`` for a comment
without a line marker. Comments without a marker are always kept.
"""

from __future__ import annotations

import enum
import logging
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass

from ghdag.forge import LocalForge

from issuesmith import forge_api
from issuesmith.errors import IssuesmithError

logger = logging.getLogger(__name__)

LOCAL_LOGIN = "local"
_UNKNOWN_TTL_SECONDS = 300.0
_WRITE_PERMISSIONS = frozenset({"admin", "write"})


class CommentKind(str, enum.Enum):
    ANDON_RECORD = "andon_record"
    ANDON_ANSWER = "andon_answer"
    ANDON_NOTE = "andon_note"
    RESULT = "result"
    PIPELINE_BRANCH = "pipeline_branch"
    CONSOLIDATION = "consolidation"


class SkipReason(str, enum.Enum):
    NO_AUTHOR = "no_author"
    NO_WRITE_PERMISSION = "no_write_permission"
    PERMISSION_UNREADABLE = "permission_unreadable"
    TOKEN_LOGIN_UNREADABLE = "token_login_unreadable"


@dataclass(frozen=True)
class SkippedComment:
    comment_id: object
    author: str
    kind: CommentKind
    reason: SkipReason


@dataclass(frozen=True)
class TrustedComments:
    comments: tuple[dict, ...]
    skipped: tuple[SkippedComment, ...]

    @property
    def trust_blocked(self) -> bool:
        return any(
            s.reason in (SkipReason.PERMISSION_UNREADABLE, SkipReason.TOKEN_LOGIN_UNREADABLE)
            for s in self.skipped
        )


class CommentTrustUnavailableError(IssuesmithError, RuntimeError):
    """Comment authors could not be checked, so marked comments are not believed."""

    code = "FAILED"

    def __init__(self, message: str, *, hint: str | None = None) -> None:
        super().__init__(
            message,
            hint=hint
            or "let the token read viewer.login and repository collaborator permissions "
            "(repos/<repo>/collaborators/<login>/permission)",
        )


# key -> (value, expires_at); expires_at None means the answer is definite.
_cache_lock = threading.Lock()
_permission_cache: dict[tuple[str, str], tuple[str | None, float | None]] = {}
_token_login_cache: dict[str, tuple[str | None, float | None]] = {}


def reset_trust_cache() -> None:
    with _cache_lock:
        _permission_cache.clear()
        _token_login_cache.clear()


def _comment_author_login(comment: dict) -> str:
    author = comment.get("author") if isinstance(comment, dict) else None
    if isinstance(author, str):
        # ghdag GitHubClient.get_issue_comments() flattens author to a login string
        return author
    if isinstance(author, dict):
        login = author.get("login")
        return str(login) if login else ""
    user = comment.get("user") if isinstance(comment, dict) else None
    if isinstance(user, dict):
        login = user.get("login")
        return str(login) if login else ""
    return ""


def _cached(cache: dict, key):
    with _cache_lock:
        entry = cache.get(key)
        if entry is None:
            return False, None
        value, expires = entry
        if expires is not None and time.monotonic() >= expires:
            del cache[key]
            return False, None
        return True, value


def _store(cache: dict, key, value: str | None) -> None:
    expires = None if value is not None else time.monotonic() + _UNKNOWN_TTL_SECONDS
    with _cache_lock:
        cache[key] = (value, expires)


def _repo_of(client: object) -> str:
    return str(getattr(client, "repo", "") or "")


def _token_login(client: object) -> str | None:
    key = _repo_of(client).casefold()
    hit, value = _cached(_token_login_cache, key)
    if hit:
        return value
    login: str | None = None
    try:
        data = client.graphql("query{viewer{login}}")  # type: ignore[attr-defined]
        viewer = data.get("viewer") if isinstance(data, dict) else None
        raw = viewer.get("login") if isinstance(viewer, dict) else None
        login = str(raw) if raw else None
    except Exception as exc:
        logger.warning("comment trust: could not read viewer.login (%s)", type(exc).__name__)
    _store(_token_login_cache, key, login)
    return login


def _permission(client: object, login: str) -> str | None:
    """Return the permission, ``"none"`` for a definite 404, or ``None`` if unknown."""
    repo = _repo_of(client)
    if not repo:
        return None
    key = (repo.casefold(), login.casefold())
    hit, value = _cached(_permission_cache, key)
    if hit:
        return value
    result: str | None
    try:
        data = forge_api.api_request(client, f"repos/{repo}/collaborators/{login}/permission")
        raw = data.get("permission") if isinstance(data, dict) else None
        result = str(raw).lower() if raw else None
    except Exception as exc:
        result = "none" if getattr(exc, "status_code", None) == 404 else None
        if result is None:
            logger.warning(
                "comment trust: could not read permission of %s (%s)", login, type(exc).__name__
            )
    _store(_permission_cache, key, result)
    return result


def _decide(client: object, author: str, is_local: bool) -> SkipReason | None:
    if not author:
        return SkipReason.NO_AUTHOR
    if is_local:
        return None if author == LOCAL_LOGIN else SkipReason.NO_WRITE_PERMISSION
    token = _token_login(client)
    if token is not None and author.casefold() == token.casefold():
        return None
    permission = _permission(client, author)
    if permission is None:
        return SkipReason.PERMISSION_UNREADABLE
    if permission in _WRITE_PERMISSIONS:
        return None
    if token is None:
        return SkipReason.TOKEN_LOGIN_UNREADABLE
    return SkipReason.NO_WRITE_PERMISSION


def trusted_comments(
    client: object,
    issue_number: int,
    comments: list[dict],
    *,
    kind_of: Callable[[str], CommentKind | None],
) -> TrustedComments:
    is_local = isinstance(client, LocalForge)
    kept: list[dict] = []
    skipped: list[SkippedComment] = []
    for comment in comments:
        body = comment.get("body") if isinstance(comment, dict) else None
        kind = kind_of(body if isinstance(body, str) else str(body or ""))
        if kind is None:
            kept.append(comment)
            continue
        author = _comment_author_login(comment)
        reason = _decide(client, author, is_local)
        if reason is None:
            kept.append(comment)
            continue
        comment_id = comment.get("id") if isinstance(comment, dict) else None
        skipped.append(SkippedComment(comment_id, author, kind, reason))
        logger.warning(
            "comment trust: Issue #%s comment %s by %r (kind=%s) skipped: %s. "
            "Give the author write permission, or let the token read viewer.login "
            "and collaborator permissions.",
            issue_number,
            comment_id,
            author,
            kind.value,
            reason.value,
        )
    return TrustedComments(tuple(kept), tuple(skipped))


__all__ = [
    "CommentKind",
    "CommentTrustUnavailableError",
    "SkipReason",
    "SkippedComment",
    "TrustedComments",
    "reset_trust_cache",
    "trusted_comments",
]
