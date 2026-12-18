"""The registration id parameter: draft 3.4 tests 7 to 12 and the PR #10 follow-ups (item d).

The guard, fetch and the CLI select the 6 files of one registration by its id. Each other
file must name that id. The lineage check takes the 1 named predecessor file, and the
schema-8 loader compares the calendar name and version with the calendar file. Each test
fails on 2dd7f54.
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

import trada
from trada.cli import main
from trada.clock import SystemClock
from trada.config import load_limits, SizingConfig
from trada.prereg import (
    check_lineage,
    check_registration_names,
    load_registration,
    load_vintages,
    PreregError,
    registration_paths,
)
from trada.research.guard import (
    authorize_real_run,
    check_fetch_authorization,
    settings_digest,
    source_tree_digest,
)
from trada.research.ledger import Ledger

from tests.support.fetch_env import _accepted, _delivery, _fetch_env, _guarded, _refused_records


REPO = Path(__file__).resolve().parent.parent


PREREG = REPO / "prereg"


PKG = Path(trada.__file__).resolve().parent


BT1_FILES = ("base-trend-001.toml", "base-trend-001.evidence.md", "base-trend-001.resolutions.toml",
             "base-trend-001.approval.toml", "base-trend-001.build.toml")


BT2_FILES = ("base-trend-002.toml", "base-trend-002.evidence.md", "base-trend-002.resolutions.toml",
             "base-trend-002.approval.toml")


def _sizing(p):
    return SizingConfig(p.sizing.headroom, p.sizing.rebalance_band, p.sizing.min_order_notional_usd,
                        p.sizing.share_mode, p.sizing.quantity_step)


def write_build(prereg_dir: Path, registration_id: str) -> None:
    """A build entry (commit 3) for the running tree and the shipped config."""
    p = load_registration(prereg_dir / f"{registration_id}.toml")
    limits, _ = load_limits(REPO / "config" / "limits.toml")
    (prereg_dir / f"{registration_id}.build.toml").write_text(
        'schema = "trada/prereg-build/1"\n'
        f'registration = "{registration_id}"\n'
        'code_commit = "0000000"\n'
        f'source_tree_digest = "{source_tree_digest(PKG)}"\n'
        f'settings_digest = "{settings_digest(p, limits, _sizing(p))}"\n'
        'review_references = ["qa"]\nauthorized_by = "irbux"\nauthorized_on = "2026-12-12"\n')


def two_registration_folder(tmp_path: Path) -> Path:
    """A folder with the shipped files of both registrations and a base-trend-002 build."""
    folder = tmp_path / "repo" / "prereg"
    folder.mkdir(parents=True)
    for name in BT1_FILES + BT2_FILES:
        shutil.copy(PREREG / name, folder / name)
    shutil.copytree(REPO / "config", tmp_path / "repo" / "config")
    write_build(folder, "base-trend-002")
    return folder


def _fetch_errors(folder: Path, research: Path, registration_id="base-trend-002", need_ledger=False):
    p = load_registration(folder / f"{registration_id}.toml")
    limits, _ = load_limits(REPO / "config" / "limits.toml")
    errors, _ = check_fetch_authorization(prereg_dir=folder, research_dir=research, package_dir=PKG,
                                          registration_id=registration_id, limits=limits,
                                          sizing_config=_sizing(p), need_ledger=need_ledger)
    return errors


def test_7_registration_paths_give_the_6_names(tmp_path):
    paths = registration_paths(tmp_path, "base-trend-002")
    assert [p.name for p in (paths.registration, paths.evidence, paths.resolutions,
                             paths.approval, paths.build, paths.vintages)] == [
        "base-trend-002.toml", "base-trend-002.evidence.md", "base-trend-002.resolutions.toml",
        "base-trend-002.approval.toml", "base-trend-002.build.toml", "base-trend-002.vintages.toml"]
    assert all(p.parent == tmp_path for p in (paths.registration, paths.vintages))


@pytest.mark.parametrize("bad", ["../base-trend-001", "a/b", "a\\b", "", None, "Base-Trend-002",
                                 "base_trend", "-base", "base--trend", "base-trend-002.toml"])
def test_7_registration_paths_refuse_a_bad_id(tmp_path, bad):
    with pytest.raises(PreregError, match="registration id"):
        registration_paths(tmp_path, bad)


def test_8_changed_base_trend_001_sidecars_change_no_result(tmp_path):
    folder = two_registration_folder(tmp_path)
    research = tmp_path / "research"
    assert _fetch_errors(folder, research) == []
    for name in BT1_FILES[1:]:
        (folder / name).write_text((folder / name).read_text() + "\n# changed\n")
    (folder / "base-trend-001.vintages.toml").write_text("not toml [[[")
    assert _fetch_errors(folder, research) == []


def test_8_changed_base_trend_001_registration_fails_the_lineage(tmp_path):
    folder = two_registration_folder(tmp_path)
    reg = folder / "base-trend-001.toml"
    reg.write_text(reg.read_text() + "\n# changed\n")
    errors = _fetch_errors(folder, tmp_path / "research")
    assert any("lineage" in e and "predecessor SHA-256" in e for e in errors), errors


@pytest.mark.parametrize("kind", ["approval", "resolutions", "build"])
def test_9_a_base_trend_001_file_under_a_base_trend_002_name_is_refused(tmp_path, kind):
    folder = two_registration_folder(tmp_path)
    ext = {"approval": "approval.toml", "resolutions": "resolutions.toml", "build": "build.toml"}[kind]
    if kind == "build":
        write_build(folder, "base-trend-001")
    shutil.copy(folder / f"base-trend-001.{ext}", folder / f"base-trend-002.{ext}")
    errors = _fetch_errors(folder, tmp_path / "research")
    assert any(f"the {kind} file names the registration 'base-trend-001'" in e for e in errors), errors


def test_9_a_base_trend_001_vintages_file_is_refused_by_its_registration_key(tmp_path):
    folder = two_registration_folder(tmp_path)
    vintages = folder / "base-trend-002.vintages.toml"
    vintages.write_text('schema = "trada/prereg-vintages/1"\nregistration = "base-trend-001"\n')
    p = load_registration(folder / "base-trend-002.toml")
    with pytest.raises(PreregError, match="vintages file names the registration 'base-trend-001'"):
        check_registration_names(p, vintages=load_vintages(vintages))
    research = tmp_path / "research"
    limits, _ = load_limits(REPO / "config" / "limits.toml")
    from tests.support.backtest import calendar
    result = authorize_real_run(prereg_dir=folder, registration_id="base-trend-002", limits=limits,
                                sizing_config=_sizing(p), allowed_symbols=limits.allowed_symbols,
                                calendar=calendar(), research_dir=research, package_dir=PKG,
                                window="train-1", pair=(1, 0))
    assert not result.ok
    assert any("vintages file names the registration 'base-trend-001'" in e for e in result.errors)


def test_9_a_vintages_file_with_2_sources_is_refused(tmp_path):
    entry = ('[[entry]]\nnumber = {n}\nsnapshot_digest = "sha256:x"\nsource = "{src}"\nplan = "p"\n'
             'schema = "s"\nretrieval_time = "t"\ncalendar_hash = "c"\nscope = "train-1"\n'
             'ledger_identity = "l"\nacceptance_report_digest = "a"\naccepted_by = "irbux"\n'
             'accepted_on = "2026-12-12"\nreason = "r"\npredecessor = {p}\n')
    path = tmp_path / "v.toml"
    head = 'schema = "trada/prereg-vintages/1"\nregistration = "base-trend-002"\n'
    path.write_text(head + entry.format(n=1, src="eodhd", p=0) + entry.format(n=2, src="eodhd", p=1))
    assert len(load_vintages(path).entries) == 2
    path.write_text(head + entry.format(n=1, src="eodhd", p=0) + entry.format(n=2, src="other", p=1))
    with pytest.raises(PreregError, match="source of entry 1"):
        load_vintages(path)


def test_10_real_backtest_refuses_a_prereg_whose_stem_is_not_its_id(tmp_path, monkeypatch, capsys):
    from trada.cli import main
    folder = two_registration_folder(tmp_path)
    shutil.copy(folder / "base-trend-002.toml", folder / "renamed.toml")
    research = tmp_path / "research"
    research.mkdir()
    monkeypatch.setenv("TRADA_RESEARCH_DIR", str(research))
    monkeypatch.setenv("TRADA_CODE_COMMIT", "abc1234")
    code = main(["--config", str(folder.parent / "config" / "trada.toml"), "backtest",
                 "--prereg", str(folder / "renamed.toml"), "--window", "train-1", "--json"])
    assert code == 64
    assert "does not carry its id 'base-trend-002'" in capsys.readouterr().err


def test_10_research_init_refuses_a_prereg_whose_stem_is_not_its_id(tmp_path, monkeypatch, capsys):
    from trada.cli import main
    folder = two_registration_folder(tmp_path)
    shutil.copy(folder / "base-trend-002.toml", folder / "renamed.toml")
    research = tmp_path / "research"
    monkeypatch.setenv("TRADA_RESEARCH_DIR", str(research))
    code = main(["--config", str(folder.parent / "config" / "trada.toml"), "research",
                 "--prereg", str(folder / "renamed.toml"), "init"])
    assert code == 64
    assert "does not carry its id" in capsys.readouterr().err
    assert not (research / "run-ledger.jsonl").exists()


def test_research_init_starts_a_base_trend_002_ledger(tmp_path, monkeypatch, capsys):
    from trada.cli import main
    from trada.research.ledger import Ledger
    from trada.clock import SystemClock
    folder = two_registration_folder(tmp_path)
    research = tmp_path / "research"
    monkeypatch.setenv("TRADA_RESEARCH_DIR", str(research))
    code = main(["--config", str(folder.parent / "config" / "trada.toml"), "research",
                 "--prereg", str(folder / "base-trend-002.toml"), "init"])
    assert code == 0, capsys.readouterr()
    genesis = Ledger(research, SystemClock()).records()[0]["data"]
    assert genesis["registration"] == "base-trend-002"


def test_11_a_base_trend_001_ledger_refuses_base_trend_002_fetch_and_run(tmp_path):
    from trada.clock import SystemClock
    from trada.research.ledger import init_ledger
    from tests.support.backtest import calendar
    folder = two_registration_folder(tmp_path)
    research = tmp_path / "research"
    research.mkdir()
    p1 = load_registration(folder / "base-trend-001.toml")
    init_ledger(research, SystemClock(), p1.id, p1.sha256)
    errors = _fetch_errors(folder, research, need_ledger=True)
    assert "the ledger identity does not match the registration" in errors
    p2 = load_registration(folder / "base-trend-002.toml")
    limits, _ = load_limits(REPO / "config" / "limits.toml")
    result = authorize_real_run(prereg_dir=folder, registration_id="base-trend-002", limits=limits,
                                sizing_config=_sizing(p2), allowed_symbols=limits.allowed_symbols,
                                calendar=calendar(), research_dir=research, package_dir=PKG,
                                window="train-1", pair=(1, 0))
    assert not result.ok
    assert "the ledger genesis names a different registration" in result.errors


def test_fetch_refuses_a_missing_registration_id(tmp_path, monkeypatch, capsys):
    import trada_fetch
    monkeypatch.delenv("TRADA_REGISTRATION", raising=False)
    monkeypatch.setenv("TRADA_RESEARCH_DIR", str(tmp_path / "r"))
    monkeypatch.setenv("TRADA_CACHE_DIR", str(tmp_path / "c"))
    assert trada_fetch.main("check") == 64
    assert "registration id is required" in capsys.readouterr().out


def test_fetch_selects_the_registration_by_its_id(tmp_path, monkeypatch, capsys):
    import trada_fetch
    folder = two_registration_folder(tmp_path)
    monkeypatch.setenv("TRADA_PREREG_DIR", str(folder))
    monkeypatch.setenv("TRADA_RESEARCH_DIR", str(tmp_path / "research"))
    monkeypatch.setenv("TRADA_CACHE_DIR", str(tmp_path / "cache"))
    # base-trend-001 has no ledger here; the refusal names the base-trend-002 ledger check.
    for registration_id in ("base-trend-002", "../base-trend-001"):
        assert trada_fetch.main("check", registration=registration_id) == 64
    out = capsys.readouterr().out
    assert "registration id '../base-trend-001'" in out


def test_12_no_fixed_registration_name_in_the_source():
    hits = [str(path.relative_to(REPO)) for path in (REPO / "src").rglob("*.py")
            if "base-trend-" in path.read_text("utf-8")]
    assert hits == []


def test_d_schema_8_loader_refuses_a_calendar_name_with_another_case(tmp_path):
    text = (PREREG / "base-trend-002.toml").read_text()
    assert 'name = "XNYS"' in text
    copy = tmp_path / "base-trend-002.toml"
    copy.write_text(text.replace('name = "XNYS"', 'name = "xnys"', 1))
    with pytest.raises(PreregError, match="calendar name/version"):
        load_registration(copy)


def test_d_a_renamed_copy_of_the_predecessor_is_not_the_named_predecessor(tmp_path):
    folder = tmp_path / "prereg"
    folder.mkdir()
    shutil.copy(PREREG / "base-trend-002.toml", folder / "base-trend-002.toml")
    p2 = load_registration(folder / "base-trend-002.toml")
    # Only a renamed copy holds the predecessor bytes.
    shutil.copy(PREREG / "base-trend-001.toml", folder / "old-draft.toml")
    with pytest.raises(PreregError, match="renamed copy"):
        check_lineage(p2, folder)
    # The named file is changed and a renamed copy keeps the original bytes.
    changed = (PREREG / "base-trend-001.toml").read_text() + "\n# changed\n"
    (folder / "base-trend-001.toml").write_text(changed)
    with pytest.raises(PreregError, match="renamed copy"):
        check_lineage(p2, folder)
    # The named predecessor file alone passes.
    (folder / "old-draft.toml").unlink()
    shutil.copy(PREREG / "base-trend-001.toml", folder / "base-trend-001.toml")
    check_lineage(p2, folder)


APPROVED = "base-trend-001.toml"


def _sibling(repo, text):
    path = repo / "prereg" / "sibling-draft.toml"
    path.write_text(text, encoding="utf-8")
    return path


def _lookback_sibling(repo):
    # The reviewer's valid sibling: variant 4 uses a 188-session lookback, not 189.
    text = (repo / "prereg" / APPROVED).read_text()
    text = text.replace("lookback_sessions = [252, 189, 126]",
                        "lookback_sessions = [252, 189, 188, 126]")
    text = text.replace("[189, 3]", "[188, 3]")
    return _sibling(repo, text)


def _five_variant_draft(repo):
    # The SME's valid five-variant draft from the same directory.
    text = (repo / "prereg" / APPROVED).read_text()
    text = text.replace("order = [[252, 4], [252, 3], [189, 4], [189, 3], [126, 4], [126, 3]]",
                        "order = [[252, 4], [252, 3], [189, 4], [189, 3], [126, 4]]")
    text = text.replace("cumulative_trials = 6", "cumulative_trials = 5")
    text = text.replace("\ntrials = 6", "\ntrials = 5")
    return _sibling(repo, text)


def test_sibling_lookback_registration_is_refused(tmp_path, monkeypatch, capsys):
    p = load_registration(REPO / "prereg" / APPROVED)
    repo, research, p, head = _accepted(tmp_path, monkeypatch, _delivery(p))
    sibling = _lookback_sibling(repo)
    load_registration(sibling)  # the draft itself is a valid registration
    ledger = Ledger(research, SystemClock())
    n = len(ledger.records())
    code, o, e, books = _guarded(repo, monkeypatch, capsys, variant="4", reg=sibling)
    assert code == 64, (code, o, e)
    assert not books
    refused, starts = _refused_records(ledger, n)
    assert len(refused) == 1 and not starts
    assert "score" not in o


def test_five_variant_draft_runs_no_partial_grid(tmp_path, monkeypatch, capsys):
    p = load_registration(REPO / "prereg" / APPROVED)
    repo, research, p, head = _accepted(tmp_path, monkeypatch, _delivery(p))
    draft = _five_variant_draft(repo)
    load_registration(draft)
    ledger = Ledger(research, SystemClock())
    n = len(ledger.records())
    code, o, e, books = _guarded(repo, monkeypatch, capsys, variant="all", reg=draft)
    assert code == 64, (code, o, e)
    assert not books
    refused, starts = _refused_records(ledger, n)
    assert len(refused) == 1 and not starts


def test_approved_file_runs_all_six(tmp_path, monkeypatch, capsys):
    p = load_registration(REPO / "prereg" / APPROVED)
    repo, research, p, head = _accepted(tmp_path, monkeypatch, _delivery(p))
    code, o, e, books = _guarded(repo, monkeypatch, capsys, variant="all")
    assert code == 0, (code, o, e)
    assert len(books) == 6
    doc = json.loads(o)
    assert len(doc["selection"]["variants"]) == 6


def test_init_refuses_a_sibling_registration(tmp_path, monkeypatch, capsys):
    repo, research = _fetch_env(tmp_path, monkeypatch, with_ledger=False)
    sibling = _lookback_sibling(repo)
    monkeypatch.chdir(repo)
    cfg = str(repo / "config" / "trada.toml")
    code = main(["--config", cfg, "research", "--prereg", str(sibling), "init"])
    capsys.readouterr()
    assert code == 64
    assert not (research / "ledger" / "run-ledger.jsonl").exists()
    # The approved file initializes the ledger (anchor).
    code = main(["--config", cfg, "research", "--prereg", str(repo / "prereg" / APPROVED), "init"])
    capsys.readouterr()
    assert code == 0
    assert (research / "ledger" / "run-ledger.jsonl").exists()
