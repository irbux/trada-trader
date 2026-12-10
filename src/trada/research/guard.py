"""The one real-data guard (design C.8, A.11).

Only this function authorizes a real-data run and opens a research snapshot.
It checks the 8 conditions of C.8 and binds the run to one immutable input: the
authorized registration, the reviewed code and effective settings, the
checksummed snapshot files, the accepted report and the ordered ledger records.
If any condition is false, the command exits with code 64 and prints no result.
"""

from __future__ import annotations

import json
import os
import subprocess
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any

from trada.canonical import hash_canonical, sha256_hex
from trada.config import Limits, SizingConfig
from trada.data.cache import (BAR_COLUMNS, EVENT_COLUMNS, bar_content_digest,
                              event_content_digest, generation_digest, _read_csv)
from trada.data.calendar import ExchangeCalendar
from trada.prereg import (Approval, Prereg, PreregError, VintagesFile, check_fold_dates,
                          check_limits_and_sizing, load_approval, load_build, load_registration,
                          load_resolutions, load_vintages)


class GuardError(ValueError):
    """A real-data run is not authorized."""


# The first training window and its warm-up end here (A.11). A train-1 snapshot is
# physically bounded to sessions up to and including this date (finding 5 / D.11).
TRAIN_CUTOFF = date(2011, 2, 1)


@dataclass(frozen=True)
class GuardResult:
    ok: bool
    errors: tuple[str, ...]
    vintage: Any = None
    snapshot_dir: Path | None = None
    registration: Prereg | None = None
    files: tuple[dict, ...] = ()
    acceptance_report_digest: str | None = None
    resolutions_sha256: str | None = None
    evidence_sha256: str | None = None
    vintages_sha256: str | None = None
    approval_commit: str | None = None
    initial_state_digest: str | None = None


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


def _added_commit(repo_dir: Path, rel_path: str) -> str:
    out = _git(repo_dir, "log", "--diff-filter=A", "--format=%H", "--", rel_path)
    lines = [l for l in out.splitlines() if l]
    if not lines:
        raise GuardError(f"{rel_path} is not committed")
    return lines[-1]


# The image mounts the deploy checkout read-only at one fixed path and sets this
# environment variable to it (finding 4). A real run's git conditions run there. The
# path lives in the image, not the public package; the CLI takes no checkout option.
DEPLOY_CHECKOUT_ENV = "TRADA_DEPLOY_CHECKOUT"


def deploy_checkout() -> Path:
    value = os.environ.get(DEPLOY_CHECKOUT_ENV)
    if not value:
        raise GuardError("TRADA_DEPLOY_CHECKOUT is not set; a real run needs the image deploy checkout")
    return Path(value)


def _working_matches_commit(repo: Path, commit: str, rel_path: str, working: Path) -> bool:
    """The working file bytes must equal the authorizing committed blob (finding 4)."""
    try:
        committed = _git_bytes(repo, "show", f"{commit}:{rel_path}")
        return sha256_hex(working.read_bytes()) == sha256_hex(committed)
    except (GuardError, OSError):
        return False


def source_tree_digest(package_dir: str | Path) -> str:
    """The digest of the running source tree, including the data adapter (S3)."""
    base = Path(package_dir)
    entries = []
    for path in sorted(base.rglob("*.py")):
        if "__pycache__" in path.parts:
            continue
        entries.append({"path": str(path.relative_to(base)), "sha256": sha256_hex(path.read_bytes())})
    fetch_dir = base.parent / "trada_fetch"
    if fetch_dir.is_dir():
        for path in sorted(fetch_dir.rglob("*.py")):
            if "__pycache__" in path.parts:
                continue
            entries.append({"path": "trada_fetch/" + str(path.relative_to(fetch_dir)),
                            "sha256": sha256_hex(path.read_bytes())})
    return hash_canonical(entries)


def settings_digest(prereg: Prereg, limits: Limits | None = None,
                    sizing_config: SizingConfig | None = None) -> str:
    """The digest of the effective execution settings the engine uses (A.10, S4)."""
    raw = prereg.raw
    limits_section: dict[str, Any] = dict(raw["limits"])
    if limits is not None:
        for key in limits_section:
            if hasattr(limits, key):
                value = getattr(limits, key)
                limits_section[key] = str(value) if not isinstance(value, (tuple, list, int)) else value
    sizing_section: dict[str, Any] = dict(raw["sizing"])
    if sizing_config is not None:
        for key in ("headroom", "rebalance_band", "min_order_notional_usd", "share_mode", "quantity_step"):
            value = getattr(sizing_config, key)
            sizing_section[key] = str(value) if not isinstance(value, str) else value
    return hash_canonical({"limits": limits_section, "sizing": sizing_section,
                           "costs": raw["costs"], "fees": raw["fees"], "account": raw["account"],
                           "schedule": raw["schedule"], "execution": raw["execution"]})


def _verify_snapshot(snapshot_dir: Path, vintage: Any, calendar: ExchangeCalendar
                     ) -> tuple[list[dict], str]:
    """Recompute the manifest, calendar, file set and every file digest (R4/S3)."""
    manifest = json.loads((snapshot_dir / "manifest.json").read_text("utf-8"))
    if generation_digest(manifest) != manifest.get("generation_digest"):
        raise GuardError("the snapshot generation digest does not match the manifest")
    calendar_hash = sha256_hex((snapshot_dir / "calendar.json").read_bytes())
    if calendar_hash != vintage.calendar_hash or calendar_hash != calendar.sha256:
        raise GuardError("the snapshot calendar hash differs from the vintage")
    listed = {(e["symbol"], e["kind"]) for e in manifest["files"]}
    present = set()
    for kind in ("bars", "events"):
        for path in (snapshot_dir / kind).glob("*.csv"):
            present.add((path.stem, kind))
    if present != listed:
        raise GuardError("the snapshot file set differs from the manifest")
    if manifest.get("scope") != vintage.scope:
        raise GuardError("the snapshot scope differs from the vintage entry")
    cutoff = manifest.get("cutoff_session")
    bounded = vintage.scope == "train-1"
    if bounded and cutoff != TRAIN_CUTOFF.isoformat():
        raise GuardError("the train-1 snapshot cutoff is not 2011-02-01")
    for entry in manifest["files"]:
        symbol, kind = entry["symbol"], entry["kind"]
        path = snapshot_dir / kind / f"{symbol}.csv"
        raw = path.read_bytes()
        if sha256_hex(raw) != entry["sha256"]:
            raise GuardError(f"{symbol} {kind}: file digest does not match the manifest")
        columns = BAR_COLUMNS if kind == "bars" else EVENT_COLUMNS
        rows = _read_csv(path, columns)
        content = bar_content_digest(rows) if kind == "bars" else event_content_digest(rows)
        if content != entry["content_digest"]:
            raise GuardError(f"{symbol} {kind}: content digest does not match the manifest")
        if len(rows) != entry["row_count"]:
            raise GuardError(f"{symbol} {kind}: row count differs from the manifest")
        if bounded:
            # The training input is physically bounded: no later row is present (D.11).
            date_key = "date" if kind == "bars" else "ex_date"
            for row in rows:
                if row[date_key] > cutoff:
                    raise GuardError(f"{symbol} {kind}: a row after the cutoff is present")
    snap_digest = hash_canonical({"generation_digest": manifest["generation_digest"],
                                  "calendar_sha256": calendar_hash})
    if snap_digest != vintage.snapshot_digest:
        raise GuardError("the snapshot digest differs from the vintage entry")
    return manifest["files"], snap_digest


def check_fetch_authorization(*, repo_dir: str | Path, prereg_dir: str | Path,
                              research_dir: str | Path, package_dir: str | Path,
                              limits: Limits | None = None,
                              sizing_config: SizingConfig | None = None,
                              need_ledger: bool = True) -> list[str]:
    """A.11 / Q1: fetch needs the committed approval (commit 2), the committed reviewed
    build (commit 3) and a ledger whose genesis matches the registration. It does NOT
    need a vintage. The build must be a valid, committed authorization, not an empty or
    uncommitted file (finding 1 / SME 6)."""
    errors: list[str] = []
    repo, pdir, research = Path(repo_dir), Path(prereg_dir), Path(research_dir)
    try:
        prereg = load_registration(pdir / "base-trend-001.toml")
    except (PreregError, OSError) as exc:
        return [f"the registration is missing or invalid: {exc}"]
    try:
        head = _git(repo, "rev-parse", "HEAD")
        approval = load_approval(pdir / "base-trend-001.approval.toml")
        if not _is_ancestor(repo, approval.proposal_commit, head):
            errors.append("the approval does not come after the proposal commit")
        approval_commit = _added_commit(repo, "prereg/base-trend-001.approval.toml")
        build = load_build(pdir / "base-trend-001.build.toml")
        build_commit = _added_commit(repo, "prereg/base-trend-001.build.toml")
        if approval_commit == build_commit:
            errors.append("the approval and the build must be distinct commits")
        elif not _is_ancestor(repo, approval_commit, build_commit):
            errors.append("the build authorization does not follow the approval commit")
        if not _is_ancestor(repo, build.code_commit, head):
            errors.append("the reviewed code commit is not in the history")
        if source_tree_digest(package_dir) != build.source_tree_digest:
            errors.append("the running source tree differs from the reviewed build")
        if limits is not None and sizing_config is not None:
            if settings_digest(prereg, limits, sizing_config) != build.settings_digest:
                errors.append("the effective settings differ from the reviewed build")
    except (GuardError, PreregError, FileNotFoundError, OSError) as exc:
        errors.append(f"the build authorization is missing, uncommitted or invalid: {exc}")
    if need_ledger:
        try:
            from trada.research.ledger import Ledger
            from trada.clock import SystemClock
            ledger = Ledger(research, SystemClock())
            ok, detail = ledger.verify()
            if not ok:
                errors.append(f"the ledger chain is broken: {detail}")
            records = ledger.records()
            if not records or records[0]["type"] != "genesis":
                errors.append("the ledger has no genesis record")
            else:
                g = records[0]["data"]
                if g.get("registration") != prereg.id or g.get("registration_sha256") != prereg.sha256:
                    errors.append("the ledger identity does not match the registration")
        except Exception as exc:
            errors.append(f"the ledger check failed: {exc}")
    return errors


def authorize_real_run(*, repo_dir: str | Path, prereg_dir: str | Path,
                       limits: Limits, sizing_config: SizingConfig | None,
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
    # The exact inputs the run identity is bound to (A.10, finding 11 / SME 11).
    resolutions_sha256 = resolutions.sha256
    try:
        evidence_sha256 = sha256_hex((pdir / "base-trend-001.evidence.md").read_bytes())
    except OSError:
        evidence_sha256 = None
    initial_state_digest = hash_canonical({"initial_equity_usd": str(prereg.initial_equity_usd),
                                           "positions": {}, "receivables": [], "pending": []})
    vintages_sha256 = None

    # 1. The 3 files are committed and unchanged; the approval names their hashes
    #    and comes after the proposal commit. The approval, build and vintage are
    #    committed authorizations in the required order (R5/S3).
    head = ""
    try:
        head = _git(repo, "rev-parse", "HEAD")
        # Image provenance (finding 4): the checkout HEAD equals TRADA_CODE_COMMIT and
        # the checkout is clean. No baked manifest replaces git.
        code_commit_env = os.environ.get("TRADA_CODE_COMMIT")
        if code_commit_env is None:
            errors.append("TRADA_CODE_COMMIT is not set; a real run needs the image code commit")
        elif head != code_commit_env:
            errors.append("the checkout HEAD differs from TRADA_CODE_COMMIT")
        if _git(repo, "status", "--porcelain"):
            errors.append("the checkout is not clean")
        if not _is_ancestor(repo, approval.proposal_commit, head):
            errors.append("the approval does not come after the proposal commit")
        named = {"base-trend-001.toml": approval.registration_sha256,
                 "base-trend-001.evidence.md": approval.evidence_sha256,
                 "base-trend-001.resolutions.toml": approval.resolutions_initial_sha256}
        for name, expected in named.items():
            at_commit = sha256_hex(_git_bytes(repo, "show", f"{approval.proposal_commit}:prereg/{name}"))
            if at_commit != expected:
                errors.append(f"{name} at the proposal commit differs from the approved hash")
            # The registration and evidence are frozen. The resolutions file may grow
            # by valid additions, so only its committed initial bytes are fixed (R18).
            if name != "base-trend-001.resolutions.toml":
                working = sha256_hex((pdir / name).read_bytes())
                if working != expected:
                    errors.append(f"{name} differs from the approved hash")
        # The resolutions file still starts with its committed initial content.
        initial_at_proposal = _git_bytes(repo, "show",
                                         f"{approval.proposal_commit}:prereg/base-trend-001.resolutions.toml")
        if not (pdir / "base-trend-001.resolutions.toml").read_bytes().startswith(initial_at_proposal):
            errors.append("the resolutions file no longer starts with its initial content")
        approval_commit = _added_commit(repo, "prereg/base-trend-001.approval.toml")
        if approval_commit == approval.proposal_commit:
            errors.append("the approval must be a distinct commit after the proposal")
        elif not _is_ancestor(repo, approval.proposal_commit, approval_commit):
            errors.append("the approval commit does not follow the proposal commit")
    except GuardError as exc:
        errors.append(str(exc))
        approval_commit = None

    # 2. Each later resolution entry meets the rules of C.2.
    for entry in resolutions.entries:
        if not entry.valid():
            errors.append(f"resolution {entry.record_digest} is not valid")

    # 3. The running source tree and effective settings equal the newest build entry.
    build_commit = None
    try:
        build = load_build(pdir / "base-trend-001.build.toml")
        if source_tree_digest(package_dir) != build.source_tree_digest:
            errors.append("the running source tree differs from the reviewed build")
        if settings_digest(prereg, limits, sizing_config) != build.settings_digest:
            errors.append("the effective settings differ from the reviewed build")
        if not _is_ancestor(repo, build.code_commit, head):
            errors.append("the reviewed code commit is not in the history")
        build_commit = _added_commit(repo, "prereg/base-trend-001.build.toml")
        if not _working_matches_commit(repo, build_commit, "prereg/base-trend-001.build.toml",
                                       pdir / "base-trend-001.build.toml"):
            errors.append("the working build file differs from its authorizing committed bytes")
        if approval_commit and build_commit == approval_commit:
            errors.append("the build must be a distinct commit after the approval")
        elif approval_commit and not _is_ancestor(repo, approval_commit, build_commit):
            errors.append("the build authorization does not follow the approval commit")
    except (GuardError, FileNotFoundError, OSError) as exc:
        errors.append(f"build authorization missing or invalid: {exc}")

    # 4. The registered limits and sizing equal the loaded config.
    if sizing_config is None:
        errors.append("the config supplies no [sizing] table; the registered sizing is required")
    else:
        try:
            check_limits_and_sizing(prereg, limits, sizing_config, allowed_symbols)
        except Exception as exc:
            errors.append(str(exc))

    # 5. The fold dates equal the calendar dates.
    try:
        check_fold_dates(prereg, calendar)
    except Exception as exc:
        errors.append(str(exc))

    # 6. The snapshot has the digest of the newest vintage entry, its scope permits
    #    the window, all file digests are correct, and the acceptance report matches.
    vintage = None
    snapshot_dir = None
    files: tuple[dict, ...] = ()
    acceptance_digest = None
    try:
        vintages = load_vintages(pdir / "base-trend-001.vintages.toml")
        vintages_sha256 = vintages.sha256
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
                verified_files, _ = _verify_snapshot(snapshot_dir, vintage, calendar)
                files = tuple(verified_files)
                # Every applied correction must have a valid matching resolution (Q-A).
                # A resolution with no matching applied record has no effect (T43).
                snap_manifest = json.loads((snapshot_dir / "manifest.json").read_text("utf-8"))
                applicable = {r.record_digest: r for r in resolutions.entries
                              if r.valid() and r.independent_source != "vendor"}
                for a in snap_manifest.get("resolutions_applied", []):
                    r = applicable.get(a.get("record_digest"))
                    if r is None or r.replacement_digest != a.get("replacement_digest"):
                        errors.append("a snapshot correction has no valid matching resolution (Q-A)")
                acceptance_path = research / "acceptance" / f"vintage-{vintage.number}" / "report.json"
                if not acceptance_path.is_file():
                    errors.append("the acceptance report is missing")
                else:
                    acceptance_digest = hash_canonical(json.loads(acceptance_path.read_text("utf-8")))
                    if acceptance_digest != vintage.acceptance_report_digest:
                        errors.append("the acceptance report digest differs from the vintage entry")
            vintage_commit = _added_commit(repo, "prereg/base-trend-001.vintages.toml")
            if not _working_matches_commit(repo, vintage_commit, "prereg/base-trend-001.vintages.toml",
                                           pdir / "base-trend-001.vintages.toml"):
                errors.append("the working vintages file differs from its authorizing committed bytes")
            if build_commit and vintage_commit == build_commit:
                errors.append("the vintage must be a distinct commit after the build")
            elif build_commit and not _is_ancestor(repo, build_commit, vintage_commit):
                errors.append("the vintage acceptance does not follow the build authorization")
    except (GuardError, FileNotFoundError, OSError) as exc:
        errors.append(f"vintage check failed: {exc}")

    # 7. Quality checks for the window are run by the caller on the snapshot rows.

    # 8. The ledger chain is intact, its identity equals the vintage entry, and the
    #    vintage acceptance is recorded (R17/S3).
    try:
        from trada.research.ledger import Ledger
        from trada.clock import SystemClock
        ledger = Ledger(research, SystemClock())
        ok, detail = ledger.verify()
        if not ok:
            errors.append(f"the ledger chain is broken: {detail}")
        if vintage is not None and ledger.identity() != vintage.ledger_identity:
            errors.append("the ledger identity differs from the vintage entry")
        records = ledger.records()
        frozen = any(r["type"] == "runner_frozen" for r in records)
        if vintage is not None and vintage.scope != "train-1" and not frozen:
            errors.append("a non-train-1 vintage needs a runner_frozen record (SME 6)")
        if vintage is not None:
            receipt = next((r for r in records
                            if r["type"] == "vintage_accepted"
                            and r["data"].get("number") == vintage.number), None)
            if receipt is None:
                errors.append("the ledger has no vintage_accepted record for this vintage")
            else:
                data = receipt["data"]
                if (data.get("snapshot_digest") != vintage.snapshot_digest
                        or data.get("acceptance_report_digest") != vintage.acceptance_report_digest
                        or data.get("scope") != vintage.scope):
                    errors.append("the vintage_accepted receipt does not match the vintage snapshot, report and scope")
                # T62: the first run_started is later than the vintage acceptance.
                starts = [r["seq"] for r in records if r["type"] == "run_started"]
                if starts and min(starts) <= receipt["seq"]:
                    errors.append("a run_started precedes the vintage_accepted record (T62)")
    except Exception as exc:
        errors.append(f"ledger check failed: {exc}")

    return GuardResult(not errors, tuple(errors), vintage, snapshot_dir, prereg, files,
                       acceptance_digest, resolutions_sha256, evidence_sha256, vintages_sha256,
                       approval_commit, initial_state_digest)
