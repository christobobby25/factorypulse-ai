"""Knowledge retrieval for agents (doc 06 §6): equipment manuals, SOPs and troubleshooting guides.

Two backends behind ``search``:

* ``postgres`` (default, zero cost): ``knowledge_documents`` with a weighted ``tsvector`` and a GIN index. Ranked
  by ``ts_rank_cd`` over an OR of the query's terms, so a long natural-language query still finds partial matches.
* ``azure_search``: the Azure AI Search ``knowledge`` index (hybrid BM25 + vector with the semantic ranker in the
  reference design). Keyless with the workload identity. Validated in Terraform only (ADR-0007).

In both, the tenant filter is **mandatory and applied here, never by the model**: RLS for PostgreSQL, an
``organization_id`` filter for AI Search. Results are trimmed to the caller's scopes (organization-wide documents,
plus documents of factories the caller can see), and document text is returned as untrusted data.
"""

from __future__ import annotations

import uuid
from typing import Any

import httpx
from sqlalchemy import text

from factorypulse.core.config import get_settings
from factorypulse.domain.context import Ctx

SEARCH_SQL = """
    WITH q AS (SELECT CAST(replace(plainto_tsquery('english', :q)::text, ' & ', ' | ') AS tsquery) AS query)
    SELECT k.id, k.doc_type, k.machine_type, k.title, k.content, k.source,
           ts_rank_cd(k.tsv, q.query) + CASE WHEN k.machine_type = :mt THEN 0.5 ELSE 0 END AS score
    FROM knowledge_documents k, q
    WHERE k.tsv @@ q.query {filters}
    ORDER BY score DESC, k.title
    LIMIT :limit
"""


async def search(
    ctx: Ctx, *, query: str, machine_type: str | None, doc_type: str | None, limit: int
) -> list[dict[str, Any]]:
    paths = ctx.principal.allowed_paths("asset:read")
    if paths == []:
        return []
    if get_settings().knowledge_backend == "azure_search":
        return await AzureSearchKnowledge.from_settings().search(
            ctx.org_id, query=query, machine_type=machine_type, doc_type=doc_type, paths=paths, limit=limit
        )
    filters, params = [], {"q": query, "mt": machine_type or "", "limit": limit}
    if paths is not None:
        # Organization-wide documents sit at the org root, an ancestor of every grant; factory documents need a
        # grant covering the factory (or one inside it).
        filters.append(
            "AND (k.scope_path @> ANY(CAST(:paths AS ltree[])) OR k.scope_path <@ ANY(CAST(:paths AS ltree[])))"
        )
        params["paths"] = list(paths)
    if doc_type:
        filters.append("AND k.doc_type = :dt")
        params["dt"] = doc_type
    rows = await ctx.session.execute(text(SEARCH_SQL.format(filters=" ".join(filters))), params)
    return [
        {
            "document_id": str(r.id),
            "title": r.title,
            "doc_type": r.doc_type,
            "machine_type": r.machine_type,
            "score": round(float(r.score), 4),
            "content": r.content,
        }
        for r in rows
    ]


class AzureSearchKnowledge:
    API_VERSION = "2024-07-01"

    def __init__(self, endpoint: str, index: str, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self.url = f"{endpoint.rstrip('/')}/indexes/{index}/docs/search?api-version={self.API_VERSION}"
        self.transport = transport

    @classmethod
    def from_settings(cls) -> AzureSearchKnowledge:
        settings = get_settings()
        if not settings.search_endpoint:
            raise ValueError("FP_KNOWLEDGE_BACKEND=azure_search needs FP_SEARCH_ENDPOINT")
        return cls(settings.search_endpoint, settings.search_index)

    @staticmethod
    def filter_expression(org_id: uuid.UUID, paths: list[str] | None, doc_type: str | None) -> str:
        """OData filter: the tenant always; scope trimming by factory (``factory_path`` is empty for org-wide
        documents). Values are uuids, ltree paths and a validated enum, so no user text reaches the filter."""
        parts = [f"organization_id eq '{org_id}'"]
        if paths is not None:
            factories = sorted({".".join(p.split(".")[:2]) for p in paths if "." in p})
            allowed = ",".join(factories)
            parts.append(f"(factory_path eq '' or search.in(factory_path, '{allowed}', ','))")
        if doc_type:
            parts.append(f"doc_type eq '{doc_type}'")
        return " and ".join(parts)

    async def search(
        self,
        org_id: uuid.UUID,
        *,
        query: str,
        machine_type: str | None,
        doc_type: str | None,
        paths: list[str] | None,
        limit: int,
    ) -> list[dict[str, Any]]:
        from factorypulse.core.azure import TokenCache

        token = await TokenCache("https://search.azure.com/.default").aget()
        body = {
            "search": f"{query} {machine_type or ''}".strip(),
            "filter": self.filter_expression(org_id, paths, doc_type),
            "top": limit,
            "select": "id,doc_type,machine_type,title,content",
            "queryType": "semantic",
            "semanticConfiguration": "default",
        }
        async with httpx.AsyncClient(timeout=10.0, transport=self.transport) as client:
            resp = await client.post(self.url, json=body, headers={"Authorization": f"Bearer {token}"})
            resp.raise_for_status()
        return [
            {
                "document_id": d["id"],
                "title": d.get("title"),
                "doc_type": d.get("doc_type"),
                "machine_type": d.get("machine_type"),
                "score": d.get("@search.rerankerScore") or d.get("@search.score"),
                "content": d.get("content") or "",
            }
            for d in resp.json().get("value", [])
        ]
