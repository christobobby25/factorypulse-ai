"""IoT Hub HTTPS transport: device registration, SAS signing and batch format, against a mocked hub."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import uuid
from datetime import UTC, datetime
from urllib.parse import parse_qs, quote

import httpx
import pytest

from factorypulse.events.models import MachineRunState, MachineTelemetry
from factorypulse.simulator.transports import IoTHubTransport

HOST = "iot-fp-free.azure-devices.net"
KEY = b"0123456789abcdef0123456789abcdef"


def _msg(i: int) -> MachineTelemetry:
    return MachineTelemetry(
        event_id=uuid.uuid4(),
        org_id=uuid.uuid4(),
        factory_id=uuid.uuid4(),
        line_id=uuid.uuid4(),
        machine_id=uuid.uuid4(),
        seq=i,
        ts=datetime(2026, 1, 1, tzinfo=UTC),
        state=MachineRunState.RUNNING,
        operating_hours=1.0,
        production_count=i,
        readings=[],
    )


class FakeHub:
    def __init__(self, *, registered: bool = False) -> None:
        self.registered = registered
        self.calls: list[httpx.Request] = []
        self.batches: list[list[dict]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(request)
        path = request.url.path
        device = {
            "deviceId": "fp-sim-gateway",
            "authentication": {"symmetricKey": {"primaryKey": base64.b64encode(KEY).decode()}},
        }
        if path == "/devices/fp-sim-gateway" and request.method == "PUT":
            assert request.headers["Authorization"] == "Bearer aad-token"
            if self.registered:
                return httpx.Response(409, json={"Message": "DeviceAlreadyExists"})
            self.registered = True
            return httpx.Response(200, json=device)
        if path == "/devices/fp-sim-gateway" and request.method == "GET":
            return httpx.Response(200, json=device)
        if path == "/devices/fp-sim-gateway/messages/events":
            self._check_sas(request.headers["Authorization"])
            assert request.headers["Content-Type"] == "application/vnd.microsoft.iothub.json"
            self.batches.append(json.loads(request.content))
            return httpx.Response(204)
        return httpx.Response(404)

    @staticmethod
    def _check_sas(header: str) -> None:
        assert header.startswith("SharedAccessSignature ")
        fields = {
            k: v[0] for k, v in parse_qs(header.removeprefix("SharedAccessSignature "), keep_blank_values=True).items()
        }
        assert fields["sr"] == f"{HOST}/devices/fp-sim-gateway"  # parse_qs has undone the URL encoding
        signed = f"{quote(fields['sr'], safe='')}\n{fields['se']}"  # the hub signs the encoded resource URI
        expected = hmac.new(KEY, signed.encode(), hashlib.sha256)
        assert base64.b64decode(fields["sig"]) == expected.digest()


async def _token() -> str:
    return "aad-token"


def _transport(hub: FakeHub) -> IoTHubTransport:
    return IoTHubTransport(HOST, registry_token=_token, transport=httpx.MockTransport(hub))


def test_registers_once_and_sends_batches() -> None:
    asyncio.run(_registers_once())


async def _registers_once() -> None:
    hub = FakeHub()
    t = _transport(hub)
    messages = [_msg(i) for i in range(250)]
    await t.send(messages)
    await t.send(messages[:3])
    await t.close()

    assert [len(b) for b in hub.batches] == [100, 100, 50, 3]
    assert sum(1 for c in hub.calls if c.method == "PUT") == 1  # key and SAS token are cached
    assert t.sent == 253
    entry = hub.batches[0][0]
    assert entry["base64Encoded"] is True
    assert MachineTelemetry.model_validate_json(base64.b64decode(entry["body"])) == messages[0]
    props = entry["properties"]
    assert props["ce_type"] == MachineTelemetry.TYPE
    assert props["ce_id"] == str(messages[0].event_id)
    assert props["orgid"] == str(messages[0].org_id)
    assert props["ingress_path"] == "device"


def test_existing_device_key_is_read() -> None:
    asyncio.run(_existing_device())


async def _existing_device() -> None:
    hub = FakeHub(registered=True)
    t = _transport(hub)
    await t.send([_msg(1)])
    await t.close()
    assert [c.method for c in hub.calls] == ["PUT", "GET", "POST"]
    assert len(hub.batches) == 1


def test_send_failure_raises() -> None:
    asyncio.run(_send_failure())


async def _send_failure() -> None:
    t = IoTHubTransport(HOST, registry_token=_token, transport=httpx.MockTransport(lambda r: httpx.Response(401)))
    with pytest.raises(httpx.HTTPStatusError):
        await t.send([_msg(1)])
    await t.close()
