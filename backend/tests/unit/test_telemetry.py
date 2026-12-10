"""Trace-context helpers: parsing must be forgiving (bad input starts a new trace, never raises)."""

from __future__ import annotations

from factorypulse.core import telemetry

TP = "00-0af7651916cd43dd8448eb211c80319c-b7ad6b7169203331-01"


def test_trace_id_of() -> None:
    assert telemetry.trace_id_of(TP) == "0af7651916cd43dd8448eb211c80319c"
    assert telemetry.trace_id_of(None) is None
    assert telemetry.trace_id_of("garbage") is None


def test_context_from_valid_and_invalid() -> None:
    assert telemetry.context_from(TP) is not None
    assert telemetry.context_from(TP.encode()) is not None
    assert telemetry.context_from("00-00000000000000000000000000000000-0000000000000000-01") is None
    assert telemetry.context_from("not-a-traceparent") is None
    assert telemetry.context_from(None) is None


def test_property_traceparent_accepts_amqp_byte_keys() -> None:
    assert telemetry.property_traceparent({b"traceparent": TP.encode()}) == TP
    assert telemetry.property_traceparent({"traceparent": TP}) == TP
    assert telemetry.property_traceparent({b"other": b"x"}) is None
    assert telemetry.property_traceparent(None) is None


def test_span_with_a_remote_parent_continues_its_trace() -> None:
    telemetry.configure_telemetry("factorypulse-test")
    with telemetry.span("child", parent=TP) as s:
        assert format(s.get_span_context().trace_id, "032x") == telemetry.trace_id_of(TP)
        assert telemetry.trace_id_of(telemetry.current_traceparent()) == telemetry.trace_id_of(TP)
    with telemetry.span("fresh", parent="bogus") as s:
        assert s.get_span_context().is_valid
        assert format(s.get_span_context().trace_id, "032x") != telemetry.trace_id_of(TP)
