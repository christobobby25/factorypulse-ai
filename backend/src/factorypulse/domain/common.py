"""Shared domain helpers: authorization guards, scope filters, cursor pagination, constraint mapping."""

from __future__ import annotations

import base64
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from sqlalchemy import ARRAY, ColumnElement, Select, Text, cast, false, literal, or_
from sqlalchemy.exc import IntegrityError

from factorypulse.core.errors import ConflictError, ForbiddenError, NotFoundError, ValidationProblem
from factorypulse.db.models import Ltree
from factorypulse.domain import audit
from factorypulse.domain.context import Ctx

MAX_LIMIT = 200


async def require(
    ctx: Ctx, permission: str, target_path: str, resource_type: str, resource_id: uuid.UUID | None
) -> None:
    """403 (audited) unless the principal holds ``permission`` over ``target_path``."""
    if not ctx.principal.has(permission, target_path):
        await audit.record_denial(ctx, permission, resource_type, resource_id)
        raise ForbiddenError(f"Missing permission {permission} for this resource")


def ltree_array(paths: Sequence[str]) -> ColumnElement[Any]:
    return cast(literal(list(paths), ARRAY(Text)), ARRAY(Ltree()))


def scope_filter(
    column: Any, paths: list[str] | None, *, include_ancestors: bool = False
) -> ColumnElement[bool] | None:
    """SQL predicate restricting rows to the principal's scopes. ``None`` = unrestricted."""
    if paths is None:
        return None
    if not paths:
        return false()
    inside = column.op("<@")(ltree_array(paths))
    if include_ancestors:
        return or_(inside, column.op("@>")(ltree_array(paths)))
    return inside  # type: ignore[no-any-return]


def encode_cursor(value: uuid.UUID) -> str:
    return base64.urlsafe_b64encode(value.bytes).decode().rstrip("=")


def decode_cursor(cursor: str) -> uuid.UUID:
    try:
        return uuid.UUID(bytes=base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)))
    except (ValueError, TypeError) as exc:
        raise ValidationProblem("Invalid cursor") from exc


@dataclass
class Page[T]:
    items: list[T]
    next_cursor: str | None


def paginate_by_id(stmt: Select[Any], id_column: Any, cursor: str | None, limit: int) -> Select[Any]:
    limit = max(1, min(limit, MAX_LIMIT))
    if cursor:
        stmt = stmt.where(id_column > decode_cursor(cursor))
    return stmt.order_by(id_column).limit(limit + 1)


def make_page[T](rows: list[T], limit: int, id_of: Any) -> Page[T]:
    limit = max(1, min(limit, MAX_LIMIT))
    if len(rows) > limit:
        rows = rows[:limit]
        return Page(rows, encode_cursor(id_of(rows[-1])))
    return Page(rows, None)


def like_pattern(q: str) -> str:
    escaped = q.replace("\\", "\\\\").replace("%", r"\%").replace("_", r"\_")
    return f"%{escaped}%"


def conflict_from_integrity(exc: IntegrityError, what: str) -> ConflictError | NotFoundError:
    code = getattr(exc.orig, "sqlstate", None)
    if code == "23505":  # unique_violation
        return ConflictError(f"A {what} with these identifying values already exists")
    if code == "23503":  # foreign_key_violation: referenced row missing *in this tenant*
        return NotFoundError("A referenced resource was not found")
    return ConflictError(f"The {what} violates a data constraint")
