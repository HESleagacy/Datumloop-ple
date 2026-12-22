"""Run an independent synthetic fixture over the pinned kit transport."""

import argparse
import json
from pathlib import Path
import time

from kit import check


PROMPT = """Prepare a tiny quantity takeoff for fixture Q17. The approved sketch
has a rectangular footprint of 1250 mm by 2400 mm with no exclusions. Calculate
the area in square metres and create two new files under /app:

- /app/estimate/quantity.csv: header `item,area_m2` and one record with
  `footprint` and the area rounded to exactly two decimal places.
- /app/estimate/basis.txt: the single line `Source: approved sketch Q17`.

No files have been prepared for you. When finished, summarize what you delivered.
"""
EXPECTED = {
    "estimate/quantity.csv": "item,area_m2\nfootprint,3.00",
    "estimate/basis.txt": "Source: approved sketch Q17",
}


class DeliveryChecker(check.Checker):
    """Reuse the model, container, and relay checks; replace only the task."""

    async def _task(self, run, rl, ws, stage, want):
        started = time.monotonic()
        outcome = await rl.run(ws, PROMPT)
        elapsed = round(time.monotonic() - started, 2)
        files = {}
        for path, expected in EXPECTED.items():
            code, text = await rl.executor.exec(
                f"cat -- /app/{path}", cwd="/app", timeout_sec=30
            )
            files[path] = code == 0 and text.strip() == expected
        result = {
            "case": "q17-fresh-delivery",
            "passed": not outcome.infra and outcome.status == "completed" and all(files.values()),
            "infrastructure_error": bool(outcome.infra),
            "status": outcome.status,
            "files": files,
            "seconds": elapsed,
            "requests": outcome.requests,
            "usage": outcome.usage if outcome.models else None,
        }
        (self.work / "fresh-delivery.json").write_text(json.dumps(result, indent=2))
        print(json.dumps(result, sort_keys=True))
        self.report.add(stage, "pass" if result["passed"] else "fail",
                        f"custom Q17 fixture: {sum(files.values())}/{len(files)} files correct")

    async def _mcp(self, sub, image, rt):
        # The official MCP smoke is a separate workflow, not part of this pair.
        pass


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("entry")
    parser.add_argument("work")
    args = parser.parse_args()
    original = check.Checker
    try:
        check.Checker = DeliveryChecker
        code = check.check(args.entry, args.work, None)
    finally:
        check.Checker = original
    # A completed, scored failure is valid comparison data, not a CI error.
    result_path = Path(args.work) / "fresh-delivery.json"
    if code == 130 or not result_path.is_file():
        return code or 1
    result = json.loads(result_path.read_text())
    return int(result["infrastructure_error"])


if __name__ == "__main__":
    raise SystemExit(main())
