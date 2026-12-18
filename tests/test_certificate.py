"""Each certificate status of design note 9.2."""

from __future__ import annotations

from datetime import timedelta

import pytest

from trada.canonical import canonical_dumps, hash_canonical
from trada.certificate import basic_certificate_check, CertificateContext
from trada.models import Mode

from tests.support.builders import halts, make_env, NOW


IDENTITY = {"strategy": "base", "version": "1"}


def write(path, *, result="pass", demo=False, created_at="2026-12-01T00:00:00Z",
          identity=None, tamper=False, drop=None):
    doc = {"result": result, "demo": demo, "created_at": created_at,
           "identity": IDENTITY if identity is None else identity}
    doc["content_hash"] = hash_canonical(doc)
    if tamper:
        doc["result"] = "pass" if result == "fail" else "fail"
    if drop:
        del doc[drop]
    path.write_text(canonical_dumps(doc))


def run(path, identity=IDENTITY, now=NOW, max_age=90):
    return basic_certificate_check(CertificateContext(path, now, identity, max_age))


@pytest.fixture
def cert(tmp_path):
    return tmp_path / "certificate.json"


def test_ok(cert):
    write(cert)
    result = run(cert)
    assert result.status == "ok" and not result.exploratory and not result.blocks_paper
    assert result.certificate_hash.startswith("sha256:")


def test_demo_blocks(cert):
    write(cert, demo=True)
    result = run(cert)
    assert result.status == "demo" and result.blocks_paper


def test_missing(cert):
    result = run(cert)
    assert result.status == "missing" and result.exploratory and not result.blocks_paper


def test_unreadable_json(cert):
    cert.write_text("{not json")
    assert run(cert).status == "unreadable"


def test_unreadable_missing_field(cert):
    write(cert, drop="identity")
    assert run(cert).status == "unreadable"


def test_hash_mismatch(cert):
    write(cert, tamper=True)
    assert run(cert).status == "hash_mismatch"


def test_failed(cert):
    write(cert, result="fail")
    assert run(cert).status == "failed"


def test_future_dated(cert):
    write(cert, created_at="2026-12-08T00:00:00Z")
    assert run(cert).status == "future_dated"


def test_expired(cert):
    write(cert, created_at="2026-09-01T00:00:00Z")
    assert run(cert).status == "expired"


def test_age_at_the_limit_is_ok(cert):
    write(cert, created_at="2026-09-08T14:40:00Z")
    assert run(cert).status == "ok"
    assert run(cert, now=NOW + timedelta(seconds=1)).status == "expired"


def test_identity_unknown(cert):
    write(cert)
    assert run(cert, identity=None).status == "identity_unknown"


def test_identity_mismatch(cert):
    write(cert)
    assert run(cert, identity={"strategy": "other"}).status == "identity_mismatch"


def test_every_status_except_ok_is_exploratory(cert):
    write(cert, result="fail")
    assert run(cert).exploratory


def _demo_cert(path, **broken):
    doc = {"result": "pass", "demo": True, "created_at": "2026-12-01T00:00:00Z", "identity": {}}
    doc["content_hash"] = hash_canonical(doc)
    doc.update(broken)
    for key, value in list(doc.items()):
        if value is None:
            del doc[key]
    path.write_text(canonical_dumps(doc))


@pytest.mark.parametrize("broken", [
    {"created_at": "not-a-date"}, {"identity": None}, {"result": "maybe"},
    {"content_hash": "sha256:" + "0" * 64}])
def test_demo_with_another_malformed_field_is_still_demo(tmp_path, broken):
    path = tmp_path / "certificate.json"
    _demo_cert(path, **broken)
    result = basic_certificate_check(CertificateContext(path, NOW, None, 90))
    assert result.status == "demo" and result.blocks_paper


def test_demo_with_a_malformed_field_blocks_the_session(tmp_path):
    env = make_env(tmp_path)
    _demo_cert(env.state.path / "certificate.json", created_at="not-a-date")
    result = env.runner().run(Mode.PAPER)
    assert result.outcome == "HALTED" and result.exit_code == 3
    checks = {c["name"]: c for c in env.records("preflight")[0]["data"]["checks"]}
    assert checks["certificate"]["ok"] is False and checks["certificate"]["detail"] == "demo"
    assert halts(env) == ["preflight_failed"]
    assert env.sim.sim_order_count() == 0


def _write_demo_with_float(path):
    doc = {"result": "pass", "demo": True, "created_at": "2026-12-01T00:00:00Z", "identity": {}}
    doc["content_hash"] = hash_canonical(doc)
    text = canonical_dumps(doc)[:-1] + ',"score":0.5}'
    path.write_text(text)


def test_demo_certificate_with_a_fractional_value_is_demo(tmp_path):
    path = tmp_path / "certificate.json"
    _write_demo_with_float(path)
    result = basic_certificate_check(CertificateContext(path, NOW, None, 90))
    assert result.status == "demo" and result.blocks_paper


def test_non_demo_certificate_with_a_fractional_value_is_unreadable(tmp_path):
    path = tmp_path / "certificate.json"
    path.write_text('{"result":"pass","demo":false,"created_at":"2026-12-01T00:00:00Z",'
                    '"identity":{},"content_hash":"x","score":0.5}')
    assert basic_certificate_check(CertificateContext(path, NOW, None, 90)).status == "unreadable"


def test_demo_certificate_with_a_fractional_value_blocks_the_session(tmp_path):
    env = make_env(tmp_path)
    _write_demo_with_float(env.state.path / "certificate.json")
    result = env.runner().run(Mode.PAPER)
    assert result.outcome == "HALTED" and result.exit_code == 3
    assert env.records("certificate_check")[0]["data"]["status"] == "demo"
    assert env.records("submission_start") == []
    assert env.sim.sim_order_count() == 0
