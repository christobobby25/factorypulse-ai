"""Asset hierarchy API behaviour: CRUD, pagination, filtering, validation, concurrency, archiving."""

from collections.abc import Callable
from typing import Any

import pytest

from tests.conftest import first_id

pytestmark = pytest.mark.db
API = "/api/v1"


@pytest.fixture(scope="module")
def admin(auth: Callable[..., dict[str, str]]) -> dict[str, str]:
    return auth("org_admin")


def test_full_hierarchy_create_flow(client: Any, admin: dict[str, str]) -> None:
    f = client.post(
        f"{API}/factories",
        headers=admin,
        json={"code": "INT01", "name": "Integration Plant", "country": "US", "timezone": "America/Chicago"},
    )
    assert f.status_code == 201 and f.headers["etag"] == '"1"' and f.headers["location"].endswith(f.json()["id"])
    d = client.post(
        f"{API}/departments", headers=admin, json={"factory_id": f.json()["id"], "code": "D1", "name": "Dept"}
    )
    line = client.post(
        f"{API}/lines",
        headers=admin,
        json={"department_id": d.json()["id"], "code": "L1", "name": "Line", "target_units_per_hour": 100},
    )
    model = client.post(
        f"{API}/machine-models",
        headers=admin,
        json={
            "manufacturer": "IntCo",
            "model": "I-1",
            "machine_type": "CNC",
            "operating_profile": {
                "TEMPERATURE": {
                    "unit": "degC",
                    "nominal": 60,
                    "min_warn": 40,
                    "max_warn": 75,
                    "min_crit": 30,
                    "max_crit": 90,
                    "max_slope_per_min": 2,
                }
            },
        },
    )
    assert model.status_code == 201, model.text
    m = client.post(
        f"{API}/machines",
        headers=admin,
        json={
            "line_id": line.json()["id"],
            "machine_model_id": model.json()["id"],
            "asset_tag": "INT01-01-01",
            "name": "CNC 1",
            "line_position": 1,
            "criticality": "A",
        },
    )
    assert m.status_code == 201, m.text
    s = client.post(
        f"{API}/sensors",
        headers=admin,
        json={"machine_id": m.json()["id"], "sensor_type": "TEMPERATURE", "unit": "degC", "sample_hz": 1},
    )
    assert s.status_code == 201, s.text
    by_factory = client.get(f"{API}/sensors", headers=admin, params={"factory_id": f.json()["id"]}).json()["items"]
    assert [x["id"] for x in by_factory] == [s.json()["id"]]


def test_pagination_walks_every_row_once(
    client: Any, admin: dict[str, str], auth: Callable[..., dict[str, str]]
) -> None:
    # A seeded line (10 machines) rather than "first line", which other tests may have created.
    line = client.get(f"{API}/me", headers=auth("maintenance_technician")).json()["roles"][0]["scope_id"]
    seen: list[str] = []
    cursor = None
    pages = 0
    while True:
        params: dict[str, Any] = {"line_id": line, "limit": 3}
        if cursor:
            params["cursor"] = cursor
        body = client.get(f"{API}/machines", headers=admin, params=params).json()
        seen += [m["id"] for m in body["items"]]
        pages += 1
        cursor = body["next_cursor"]
        if not cursor:
            break
    assert len(seen) == len(set(seen)) == 10 and pages == 4


def test_filters_and_search(client: Any, admin: dict[str, str]) -> None:
    crit = client.get(f"{API}/machines", headers=admin, params={"criticality": "A", "limit": 200}).json()["items"]
    assert crit and all(m["criticality"] == "A" for m in crit)
    hits = client.get(f"{API}/machines", headers=admin, params={"q": "conveyor", "limit": 200}).json()["items"]
    assert hits and all("conveyor" in m["name"].lower() for m in hits)
    # LIKE wildcards in user input are literals, not patterns
    assert client.get(f"{API}/machines", headers=admin, params={"q": "%"}).json()["items"] == []


def test_unsupported_filter_is_422(client: Any, admin: dict[str, str]) -> None:
    r = client.get(f"{API}/factories", headers=admin, params={"line_id": first_id(client, admin, "lines")})
    assert r.status_code == 422 and "Unsupported filter" in r.json()["detail"]


@pytest.mark.parametrize(
    ("path", "body"),
    [
        ("factories", {"code": "BAD", "name": "x", "country": "usa", "timezone": "UTC"}),
        ("factories", {"code": "BAD", "name": "x", "country": "US", "timezone": "Mars/Olympus"}),
        ("factories", {"code": "has space", "name": "x", "country": "US", "timezone": "UTC"}),
        (
            "machine-models",
            {
                "manufacturer": "x",
                "model": "y",
                "machine_type": "CNC",
                "operating_profile": {
                    "TEMPERATURE": {
                        "unit": "degC",
                        "nominal": 50,
                        "min_warn": 60,
                        "max_warn": 70,
                        "min_crit": 0,
                        "max_crit": 90,
                    }
                },
            },
        ),
        (
            "machine-models",
            {"manufacturer": "x", "model": "y", "machine_type": "TOASTER", "operating_profile": {}},
        ),
    ],
)
def test_validation_errors_are_problem_json(
    client: Any, admin: dict[str, str], path: str, body: dict[str, Any]
) -> None:
    r = client.post(f"{API}/{path}", headers=admin, json=body)
    assert r.status_code == 422
    assert r.headers["content-type"] == "application/problem+json" and r.json()["errors"]


def test_duplicate_business_key_is_409(client: Any, admin: dict[str, str]) -> None:
    existing = client.get(f"{API}/factories", headers=admin).json()["items"][0]
    r = client.post(
        f"{API}/factories",
        headers=admin,
        json={"code": existing["code"], "name": "Dup", "country": "US", "timezone": "UTC"},
    )
    assert r.status_code == 409


def test_optimistic_concurrency(client: Any, admin: dict[str, str]) -> None:
    line = first_id(client, admin, "lines")
    url = f"{API}/lines/{line}"
    assert client.patch(url, headers=admin, json={"notes": "x"}).status_code == 428
    etag = client.get(url, headers=admin).headers["etag"]
    ok = client.patch(url, headers={**admin, "If-Match": etag}, json={"target_units_per_hour": 200})
    assert ok.status_code == 200 and ok.json()["target_units_per_hour"] == 200
    assert client.patch(url, headers={**admin, "If-Match": etag}, json={"notes": "stale"}).status_code == 412
    assert client.patch(url, headers={**admin, "If-Match": "abc"}, json={"notes": "x"}).status_code == 422


def test_archive_requires_children_archived_first(client: Any, admin: dict[str, str]) -> None:
    f = client.post(
        f"{API}/factories",
        headers=admin,
        json={"code": "ARCH1", "name": "Archive Plant", "country": "US", "timezone": "UTC"},
    ).json()
    d = client.post(f"{API}/departments", headers=admin, json={"factory_id": f["id"], "code": "D", "name": "D"}).json()
    r = client.delete(f"{API}/factories/{f['id']}", headers={**admin, "If-Match": '"1"'})
    assert r.status_code == 409 and "departments" in r.json()["detail"]
    assert client.delete(f"{API}/departments/{d['id']}", headers={**admin, "If-Match": '"1"'}).status_code == 200
    archived = client.delete(f"{API}/factories/{f['id']}", headers={**admin, "If-Match": '"1"'})
    assert archived.status_code == 200 and archived.json()["archived_at"]
    listed = [x["id"] for x in client.get(f"{API}/factories", headers=admin).json()["items"]]
    assert f["id"] not in listed
    with_archived = client.get(f"{API}/factories", headers=admin, params={"include_archived": True}).json()["items"]
    assert f["id"] in [x["id"] for x in with_archived]
    # cannot add children to an archived parent
    r = client.post(f"{API}/departments", headers=admin, json={"factory_id": f["id"], "code": "D2", "name": "D2"})
    assert r.status_code == 409


def test_mutations_are_audited_with_before_and_after(
    client: Any, admin: dict[str, str], auth: Callable[..., dict[str, str]]
) -> None:
    line = first_id(client, admin, "lines")
    etag = client.get(f"{API}/lines/{line}", headers=admin).headers["etag"]
    client.patch(f"{API}/lines/{line}", headers={**admin, "If-Match": etag}, json={"notes": "audited change"})
    events = client.get(
        f"{API}/audit-events", headers=auth("auditor"), params={"resource_id": line, "action": "line.update"}
    ).json()["items"]
    assert events[0]["details"]["after"] == {"notes": "audited change"}
    assert "notes" in events[0]["details"]["before"]
