# ADR-0005: IoT Hub for device realism, Event Hubs gateway path for high-volume benchmarks

* Status: Proposed · Date: 2026-12-08

## Context
The target is 5,000 telemetry messages/s, about 432M messages/day. IoT Hub meters daily messages per unit (published quotas: S1 400k, S2 6M, S3 300M per unit per day, metered in 4 KB chunks). Sustaining 5k msg/s through IoT Hub would need about 2 S3 units, a cost far beyond a demo budget (verify current pricing).

## Decision
* **Device path:** simulator → IoT Hub (S1) → message route → Event Hubs `telemetry`, for a representative subset of machines with real device identities. This shows device provisioning, identity and routing.
* **Gateway path:** simulator in "edge gateway" mode publishes batched telemetry straight to Event Hubs `telemetry` with the same schema. Used for large-profile load and benchmarks; it models an IoT Edge / OPC UA gateway aggregating a plant.
* Downstream consumers cannot tell which path an event took (identical schema and properties, plus a `ingress_path` property for diagnostics).

## Consequences
* Benchmarks measure the real streaming pipeline at full rate without paying for IoT Hub S3.
* The benchmark report must state clearly which path was used.
