"""``Idempotency-Key`` replay (doc 05 §1): the first response to a (principal, key) is stored for 24 h, in the
same transaction as the change it reports. A retry with the same key and body gets that response again; the same
key with a different body is a client error."""

from __future__ import annotations

import hashlib
import json
from typing import Any

from sqlalchemy import text

from factorypulse.core.errors import ValidationProblem
from factorypulse.domain.context import Ctx

TTL = "24 hours"
MAX_KEY = 200


def request_hash(method: str, path: str, body: Any) -> str:
    canonical = json.dumps(body, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(f"{method} {path}\n{canonical}".encode()).hexdigest()


async def lookup(ctx: Ctx, key: str, req_hash: str) -> tuple[int, Any] | None:
    if not key or len(key) > MAX_KEY:
        raise ValidationProblem(f"Idempotency-Key must be 1-{MAX_KEY} characters")
    row = (
        await ctx.session.execute(
            text(f"""SELECT request_hash, status_code, response FROM api_idempotency
                    WHERE principal_id = :p AND key = :k AND created_at > now() - interval '{TTL}'"""),  # noqa: S608
            {"p": ctx.principal.user_id, "k": key},
        )
    ).first()
    if row is None:
        return None
    if row.request_hash != req_hash:
        raise ValidationProblem("This Idempotency-Key was already used for a different request")
    return int(row.status_code), row.response


async def store(ctx: Ctx, key: str, req_hash: str, status_code: int, response: Any) -> None:
    await ctx.session.execute(
        text("""
            DELETE FROM api_idempotency WHERE principal_id = :p AND key = :k;
        """),
        {"p": ctx.principal.user_id, "k": key},
    )
    await ctx.session.execute(
        text("""INSERT INTO api_idempotency (organization_id, principal_id, key, request_hash, status_code, response)
                VALUES (:o, :p, :k, :h, :s, CAST(:r AS jsonb))"""),
        {
            "o": ctx.org_id,
            "p": ctx.principal.user_id,
            "k": key,
            "h": req_hash,
            "s": status_code,
            "r": json.dumps(response, default=str),
        },
    )
