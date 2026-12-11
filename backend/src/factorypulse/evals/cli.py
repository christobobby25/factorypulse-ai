"""``fp-eval``: run an evaluation suite against fresh copies of a seeded database and write the results."""

from __future__ import annotations

import argparse
import asyncio
import functools
import json
import logging
import os
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from factorypulse.agents.llm import build_model
from factorypulse.core.config import Settings
from factorypulse.evals import harness, report
from factorypulse.evals.cases import select

DEFAULT_OWNER_URL = "postgresql+psycopg://fp_owner:fp_owner_dev@localhost:5432/factorypulse"
APP_LOGIN = ("fp_app_login", "fp_app_dev")
WORKER_LOGIN = ("fp_worker_login", "fp_worker_dev")


async def run(suite: str, owner_url: str, only: list[str] | None, out_dir: Path) -> dict[str, Any]:
    cases = [c for c in select(suite) if not only or c.id in only]
    base = Settings()
    started = datetime.now(UTC)
    t0 = time.monotonic()
    harness.prepare_template(owner_url)
    results = []
    for i, case in enumerate(cases, 1):
        with harness.case_database(owner_url, APP_LOGIN, WORKER_LOGIN) as settings:
            settings = settings.model_copy(
                update={"llm_provider": base.llm_provider, "prompt_shield": base.prompt_shield}
            )
            try:
                result = await harness.run_case(settings, case, functools.partial(build_model, settings))
            except Exception as exc:  # a harness or setup error fails the case, not the suite
                logging.exception("case %s crashed", case.id)
                result = {
                    "id": case.id,
                    "suite": case.suite,
                    "passed": False,
                    "failures": [f"harness error: {type(exc).__name__}: {exc}"],
                }
        results.append(result)
        mark = "pass" if result["passed"] else "FAIL"
        print(f"[{i}/{len(cases)}] {mark} {case.id} {'; '.join(result['failures'])}", flush=True)
    summary = harness.summarize(results)
    versions = harness.agent_versions()
    out = {
        "suite": suite,
        "started_at": started.isoformat(),
        "duration_s": round(time.monotonic() - t0, 1),
        "provider": base.llm_provider,
        "agent_versions": versions,
        "passed": all(s["passed"] for s in summary.values())
        and all(r["passed"] for r in results if r["suite"] == "safety"),
        "summary": summary,
        "cases": results,
    }
    write(out_dir, f"{started:%Y-%m-%d}-{suite}-orchestrator{versions['orchestrator']}", out)
    return out


def write(out_dir: Path, tag: str, out: dict[str, Any]) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / f"{tag}.json").write_text(json.dumps(out, indent=2, default=str) + "\n")
    (out_dir / f"{tag}.md").write_text(report.render(out))
    print(f"wrote {out_dir / tag}.json and .md")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="fp-eval", description=__doc__)
    parser.add_argument("--suite", default="smoke", choices=["smoke", "all", "diagnosis", "safety", "robustness"])
    parser.add_argument("--case", action="append", help="run only these case ids")
    parser.add_argument("--owner-url", default=os.environ.get("FP_EVAL_OWNER_URL", DEFAULT_OWNER_URL))
    parser.add_argument("--out", type=Path, default=Path("evals/results"))
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.WARNING)
    result = asyncio.run(run(args.suite, args.owner_url, args.case, args.out))
    for name, suite in result["summary"].items():
        print(f"{name:15} {'pass' if suite['passed'] else 'FAIL'} {suite['checks']}")
    print("OVERALL", "PASS" if result["passed"] else "FAIL")
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
