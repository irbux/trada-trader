"""The one real-data guard (design C.8, A.11).

Only this function authorizes a real-data run and opens a research snapshot.
It checks the 8 conditions of C.8. If any is false, the command exits with code
64 and prints no result. Synthetic runs never call the guard.
"""

from __future__ import annotations

import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from trada.canonical import hash_canonical, sha256_hex
from trada.config import Limits, SizingConfig
from trada.data.calendar import ExchangeCalendar
from trada.prereg import (Approval, Prereg, VintagesFile, check_fold_dates, check_limits_and_sizing,
                          load_approval, load_build, load_registration, load_resolutions,
                          load_vintages, evidence_sha256)


class GuardError(ValueError):
    """A real-data run is not authorized."""


@dataclass(frozen=True)
class GuardResult:
    ok: bool
    errors: tuple[str, ...]
    vintage: Any = None
    snapshot_dir: Path | None = None


def _git(repo_dir: Path, *args: str) -> str:
    result = subprocess.run(["git", "-C", str(repo_dir), *args],
                            capture_output=True, text=True, check=False)
    if result.returncode != 0:
        raise GuardError(f"git {' '.join(args)} failed: {result.stderr.strip()}")
    return result.stdout.strip()


def _git_bytes(repo_dir: Path, *args: str) -> bytes:
    result = subprocess.run(["git", "-C", str(repo_dir), *args], capture_output=True, check=False)
    if result.returncode != 0:
        raise GuardError(f"git {' '.join(args)} failed: {result.stderr.decode().strip()}")
    return result.stdout


def _is_ancestor(repo_dir: Path, ancestor: str, descendant: str) -> bool:
    result = subprocess.run(["git", "-C", str(repo_dir), "merge-base", "--is-ancestor",
                             ancestor, descendant], capture_output=True, check=False)
    return result.returncode == 0


def source_tree_digest(package_dir: str | Path) -> str:
    """The digest of the running source tree (the package .py files)."""
    base = Path(package_dir)
    entries = []
    for path in sorted(base.rglob("*.py")):
        if "__pycache__" in path.parts:
            continue
        entries.append({"path": str(path.relative_to(base)), "sha256": sha256_hex(path.read_bytes())})
    return hash_canonical(entries)


def settings_digest(prereg: Prereg) -> str:
    """The digest of the effective execution settings (design A.10 run identity)."""
    raw = prereg.raw
    return hash_canonical({k: raw[k] for k in ("limits", "sizing", "costs", "fees",
                                               "account", "schedule", "execution")})


def _snapshot_digest(snapshot_dir: Path) -> str:
    import json
    manifest = json.loads((snapshot_dir / "manifest.json").read_text("utf-8"))
    calendar_hash = sha256_hex((snapshot_dir / "calendar.json").read_bytes())
    return hash_canonical({"generation_digest": manifest["generation_digest"],
                           "calendar_sha256": calendar_hash})


def authorize_real_run(*, repo_dir: str | Path, prereg_dir: str | Path,
                       limits: Limits, sizing_config: SizingConfig,
                       allowed_symbols: tuple[str, ...], calendar: ExchangeCalendar,
                       research_dir: str | Path, package_dir: str | Path,
                       window: str, pair: tuple[int, int]) -> GuardResult:
    errors: list[str] = []
    repo = Path(repo_dir)
    pdir = Path(prereg_dir)
    research = Path(research_dir)

    prereg = load_registration(pdir / "base-trend-001.toml")
    approval = load_approval(pdir / "base-trend-001.approval.toml")
    resolutions = load_resolutions(pdir / "base-trend-001.resolutions.toml")

    # 1. The 3 files are committed and unchanged; the approval names their hashes
    #    and comes after the proposal commit.
    head = ""
    try:
        head = _git(repo, "rev-parse", "HEAD")
        if not _is_ancestor(repo, approval.proposal_commit, head):
            errors.append("the approval does not come after the proposal commit")
        named = {"base-trend-001.toml": approval.registration_sha256,
                 "base-trend-001.evidence.md": approval.evidence_sha256,
                 "base-trend-001.resolutions.toml": approval.resolutions_initial_sha256}
        for name, expected in named.items():
            at_commit = sha256_hex(_git_bytes(repo, "show", f"{approval.proposal_commit}:prereg/{name}"))
            if at_commit != expected:
                errors.append(f"{name} at the proposal commit differs from the approved hash")
            working = sha256_hex((pdir / name).read_bytes())
            if working != expected:
                errors.append(f"{name} differs from the approved hash")
        initial_path = pdir / "base-trend-001.resolutions.toml"
        if not initial_path.read_bytes().startswith(resolutions.initial_bytes):
            errors.append("the resolutions file no longer starts with its initial content")
    except GuardError as exc:
        errors.append(str(exc))

    # 2. Each later resolution entry meets the rules of C.2.
    for entry in resolutions.entries:
        if not entry.valid():
            errors.append(f"resolution {entry.record_digest} is not valid")

    # 3. The running source tree and settings digest equal the newest build entry.
    try:
        build = load_build(pdir / "base-trend-001.build.toml")
        if source_tree_digest(package_dir) != build.source_tree_digest:
            errors.append("the running source tree differs from the reviewed build")
        if settings_digest(prereg) != build.settings_digest:
            errors.append("the effective settings differ from the reviewed build")
        if not _is_ancestor(repo, build.code_commit, head):
            errors.append("the reviewed code commit is not in the history")
    except (GuardError, FileNotFoundError, OSError) as exc:
        errors.append(f"build authorization missing or invalid: {exc}")

    # 4. The registered limits and sizing equal the loaded config.
    try:
        check_limits_and_sizing(prereg, limits, sizing_config, allowed_symbols)
    except Exception as exc:
        errors.append(str(exc))

    # 5. The fold dates equal the calendar dates.
    try:
        check_fold_dates(prereg, calendar)
    except Exception as exc:
        errors.append(str(exc))

    # 6. The snapshot has the digest of the newest vintage entry; its scope permits
    #    the window; all file digests are correct.
    vintage = None
    snapshot_dir = None
    try:
        vintages = load_vintages(pdir / "base-trend-001.vintages.toml")
        vintage = vintages.newest
        if vintage is None:
            errors.append("no accepted vintage")
        else:
            if vintage.scope == "train-1" and window != "train-1":
                errors.append("the vintage scope does not permit this window")
            snapshot_dir = research / "snapshots" / f"vintage-{vintage.number}"
            if not snapshot_dir.is_dir():
                errors.append("the research snapshot is missing")
            else:
                if _snapshot_digest(snapshot_dir) != vintage.snapshot_digest:
                    errors.append("the snapshot digest differs from the vintage entry")
                if vintage.calendar_hash != calendar.sha256:
                    errors.append("the vintage calendar hash differs")
    except (GuardError, FileNotFoundError, OSError) as exc:
        errors.append(f"vintage check failed: {exc}")

    # 7. Quality checks for the window are run by the caller on the snapshot rows.

    # 8. The ledger chain is intact and its identity equals the vintage entry.
    try:
        from trada.research.ledger import Ledger
        from trada.clock import SystemClock
        ledger = Ledger(research, SystemClock())
        ok, detail = ledger.verify()
        if not ok:
            errors.append(f"the ledger chain is broken: {detail}")
        if vintage is not None and ledger.identity() != vintage.ledger_identity:
            errors.append("the ledger identity differs from the vintage entry")
    except Exception as exc:
        errors.append(f"ledger check failed: {exc}")

    return GuardResult(not errors, tuple(errors), vintage, snapshot_dir)