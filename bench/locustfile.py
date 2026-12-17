"""Locust load test (M10): concurrent operations users against the API, on the large-profile benchmark database.

Each virtual user signs in as one of the seeded operations identities (dev issuer), then behaves like the web
app: dashboards, machine state and telemetry charts, line health, incidents, approvals and the notification poll.
Think time is 1-3 s per user, as a person clicking through pages (the pages themselves poll every 15-30 s).

    uvx --from locust locust -f bench/locustfile.py --headless -u 100 -r 10 -t 5m \\
        --host http://localhost:8000 --csv bench/results/<date>-locust

Environment:
    FP_BENCH_END   end of the telemetry windows (ISO 8601, default: now)
"""

from __future__ import annotations

import itertools
import os
import random
from datetime import UTC, datetime, timedelta
from typing import Any

from locust import HttpUser, between, events, task

ROLES = {
    "plant_manager",
    "maintenance_manager",
    "production_manager",
    "maintenance_technician",
    "data_analyst",
    "org_admin",
}
_identities: itertools.cycle[dict[str, Any]] | None = None


@events.test_start.add_listener
def _load_identities(environment: Any, **_: Any) -> None:
    global _identities
    import requests  # ships with Locust (uvx runs it in its own environment)

    resp = requests.get(f"{environment.host}/api/v1/dev-auth/users", timeout=10)
    resp.raise_for_status()
    chosen = [u for u in resp.json() if u["role"] in ROLES]
    if not chosen:
        raise SystemExit("no operations identities: is the stack on the benchmark DB (make bench-up)?")
    random.Random(7).shuffle(chosen)  # noqa: S311  # load-test sampling
    _identities = itertools.cycle(chosen)


def _end() -> datetime:
    raw = os.environ.get("FP_BENCH_END")
    return datetime.fromisoformat(raw.replace("Z", "+00:00")) if raw else datetime.now(UTC)


class OperationsUser(HttpUser):
    wait_time = between(1, 3)

    def on_start(self) -> None:
        assert _identities is not None
        who = next(_identities)
        token = self.client.post(
            "/api/v1/dev-auth/token",
            json={"oid": who["oid"], "email": who["email"], "name": who["name"]},
            name="POST /dev-auth/token",
        ).json()["access_token"]
        self.client.headers["Authorization"] = f"Bearer {token}"
        self.role = who["role"]
        self.rng = random.Random()  # noqa: S311  # load-test sampling
        self.machines = [m["id"] for m in self.client.get("/api/v1/machines?limit=100", name="GET /machines").json()["items"]]
        self.lines = [x["id"] for x in self.client.get("/api/v1/lines?limit=100", name="GET /lines").json()["items"]]

    def _window(self, hours: float) -> dict[str, str]:
        end = _end()
        return {"from": (end - timedelta(hours=hours)).isoformat(), "to": end.isoformat()}

    @task(3)
    def dashboard(self) -> None:
        self.client.get("/api/v1/dashboards/summary", name="GET /dashboards/summary")

    @task(3)
    def machine_states(self) -> None:
        self.client.get("/api/v1/machine-states?limit=50", name="GET /machine-states")

    @task(4)
    def telemetry_last_hour(self) -> None:
        if self.machines:
            self.client.get(
                f"/api/v1/machines/{self.rng.choice(self.machines)}/telemetry",
                params={"sensor_type": "TEMPERATURE", "bin_seconds": 10, **self._window(1)},
                name="GET /machines/{id}/telemetry (1 h, 10 s)",
            )

    @task(2)
    def telemetry_day(self) -> None:
        if self.machines:
            self.client.get(
                f"/api/v1/machines/{self.rng.choice(self.machines)}/telemetry",
                params={"sensor_type": "VIBRATION", "bin_seconds": 300, **self._window(24)},
                name="GET /machines/{id}/telemetry (24 h, 5 min)",
            )

    @task(2)
    def line_health(self) -> None:
        if self.lines:
            self.client.get(
                f"/api/v1/lines/{self.rng.choice(self.lines)}/health",
                params=self._window(1),
                name="GET /lines/{id}/health (1 h)",
            )

    @task(1)
    def machine_detail(self) -> None:
        if self.machines:
            self.client.get(f"/api/v1/machines/{self.rng.choice(self.machines)}", name="GET /machines/{id}")

    @task(2)
    def incidents(self) -> None:
        self.client.get("/api/v1/incidents?open_only=true&limit=25", name="GET /incidents")

    @task(1)
    def approvals(self) -> None:
        self.client.get("/api/v1/approvals?status=PENDING&limit=25", name="GET /approvals")

    @task(3)
    def notifications(self) -> None:
        self.client.get("/api/v1/notifications?limit=15", name="GET /notifications")

    @task(1)
    def production(self) -> None:
        self.client.get("/api/v1/production-metrics/summary?group_by=line", name="GET /production-metrics/summary")
