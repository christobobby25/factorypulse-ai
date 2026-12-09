# ADR-0002: Python stream-processor instead of Azure Stream Analytics (v1)

* Status: Proposed · Date: 2026-12-08

## Context
Detection must be windowed, per-machine-profile aware, deduplicated and measurable against simulator ground truth. Azure Stream Analytics (ASA) is billed per streaming-unit hour while running, has limited local/CI testability, and keeps detector logic outside our unit-test suite.

## Decision
A Python **stream-processor** (async `azure-eventhub` consumer, blob checkpointing, partition key = machine) does dedup, tumbling windows, feature extraction and detectors. **ADX** handles analytics: update policies, materialized views, and scheduled `series_decompose_anomalies` scans run from Azure Functions. ASA is not deployed in v1.

## Consequences
* Detectors are plain Python, unit-tested and evaluated for precision and recall in CI.
* We own scaling: KEDA on Event Hubs lag; at most 32 replicas (one per partition).
* M10 benchmarks must prove 5k msg/s. If they don't, we add ASA (or a compiled hot path) for windowed aggregation only, keeping detector contracts unchanged.
