"""trada_fetch: the only network code (design C.2, Q8).

An isolated import namespace in the same distribution. Only the handler of
``trada fetch`` imports it, and only when the command runs. It uses urllib.request
and HTTPS only, with an injected opener so tests use a fake. The ``trada`` package
never imports this package. A real fetch refuses to run before commit 3 (the build
authorization), before the ledger exists and before a vintage is accepted (A.11).
"""

from __future__ import annotations

import os
from pathlib import Path

from trada_fetch.source import EodhdSource, FakeOpener


def _prerequisites() -> list[str]:
    """The order of steps of A.11: commit 3, the ledger and a vintage must exist."""
    missing: list[str] = []
    research = os.environ.get("TRADA_RESEARCH_DIR")
    if not research:
        missing.append("TRADA_RESEARCH_DIR is required")
        return missing
    research_dir = Path(research)
    if not (research_dir / "ledger" / "run-ledger.jsonl").exists():
        missing.append("the run ledger does not exist (trada research init)")
    prereg_dir = Path(os.environ.get("TRADA_PREREG_DIR", "prereg"))
    if not (prereg_dir / "base-trend-001.build.toml").exists():
        missing.append("the build authorization (commit 3) does not exist")
    if not (prereg_dir / "base-trend-001.vintages.toml").exists():
        missing.append("no accepted vintage (commit 4)")
    return missing


def main(command: str, *, source: str = "eodhd", opener=None) -> int:
    missing = _prerequisites()
    if missing:
        for item in missing:
            print(f"refused: {item}")
        return 64
    # The real fetch path is wired with the accepted vintage in trada-0005/0007.
    # The adapter and the acceptance procedure are built and tested with a fake opener.
    print(f"fetch {command} from {source}: the real download is wired after the vintage acceptance")
    return 0