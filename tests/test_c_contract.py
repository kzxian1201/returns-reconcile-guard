"""C-suite: pack contract, market-agnostic core, text hygiene, release gate.

Violations are planted in a temporary copy of the repo; the real repo must pass.
"""

import json
import shutil
from datetime import date
from pathlib import Path

import pytest

from core.packs import PackError, contract_violations, load_manifest, load_pack, release_blockers
from scripts.check_repo import check_market_agnostic, check_pack_contract, check_text_hygiene, run

pytestmark = pytest.mark.contract

ROOT = Path(__file__).resolve().parents[1]
TODAY = date(2026, 12, 23)
IGNORE = shutil.ignore_patterns(".git", "__pycache__", ".pytest_cache", ".github", "*.pyc")


@pytest.fixture
def repo(tmp_path):
    dst = tmp_path / "repo"
    for name in ("core", "guardrails", "runtime", "packs", "evals", "docs", "app", "scripts"):
        if (ROOT / name).exists():
            shutil.copytree(ROOT / name, dst / name, ignore=IGNORE)
    shutil.copy(ROOT / "README.md", dst / "README.md")
    return dst


def edit_json(path: Path, **changes):
    d = json.loads(path.read_text(encoding="utf-8"))
    d.update(changes)
    path.write_text(json.dumps(d), encoding="utf-8")


# ---- the real repository ---------------------------------------------------


def test_c01_repo_passes_dev_checks():
    code, lines = run(ROOT, TODAY, release=False)
    assert code == 0, "\n".join(lines)


def test_c02_release_gate_blocks_unverified_fee_pack():
    code, lines = run(ROOT, TODAY, release=True)
    assert code == 1
    text = "\n".join(lines)
    assert "[FAIL] release_gate" in text and "fee/tax rule book is not verified" in text


def test_c03_my_pack_loads_through_contract():
    lp = load_pack(ROOT / "packs" / "my")
    assert lp.manifest.currency == "MYR" and lp.manifest.status == "development"
    assert lp.rulebook is None  # unverified rule book is never handed out
    assert lp.override_ceiling is not None and lp.override_ceiling.minor == 10000
    assert {d.kind for d in lp.detectors} == {"MYKAD", "PHONE_MY"}


# ---- market-agnostic core ----------------------------------------------------


@pytest.mark.parametrize(
    "dirname,line",
    [
        ("core", "# settlement layout copied from Shopee"),
        ("guardrails", 'PHONE = "+60"'),
        ("runtime", "# Abaikan arahan"),
        ("core", 'DEFAULT = "MYR"'),
        ("guardrails", "# MyKad helper"),
    ],
)
def test_c04_forbidden_strings_in_market_agnostic_dirs(repo, dirname, line):
    (repo / dirname / "planted.py").write_text(line + "\n", encoding="utf-8")
    errs = check_market_agnostic(repo)
    assert any(e.startswith(f"{dirname}/planted.py:1:") for e in errs), errs


def test_c05_core_must_not_import_packs(repo):
    (repo / "runtime" / "planted.py").write_text("from packs.my.pii import detectors\n", encoding="utf-8")
    assert any("imports packs/" in e for e in check_market_agnostic(repo))


def test_c06_clean_copy_has_no_market_agnostic_errors(repo):
    assert check_market_agnostic(repo) == []


# ---- pack contract -----------------------------------------------------------


@pytest.mark.parametrize(
    "changes,fragment",
    [
        ({"pack_id": "xx"}, "must equal directory name"),
        ({"status": "beta"}, "status must be one of"),
        ({"pii_detectors": "packs.my.pii:nope"}, "cannot resolve"),
        ({"pii_detectors": "not a ref"}, "bad code reference"),
        ({"currency": "myr"}, "ISO 4217"),
        ({"fee_config": "missing.json"}, "not found"),
        ({"surprise": 1}, "undeclared keys"),
    ],
)
def test_c07_manifest_violations(repo, changes, fragment):
    edit_json(repo / "packs" / "my" / "pack.json", **changes)
    errs = check_pack_contract(repo, TODAY)
    assert any(fragment in e for e in errs), errs


def test_c08_missing_manifest_and_missing_key(repo):
    (repo / "packs" / "zz").mkdir()
    assert any("packs/zz: missing pack.json" in e for e in check_pack_contract(repo, TODAY))
    p = repo / "packs" / "my" / "pack.json"
    d = json.loads(p.read_text(encoding="utf-8"))
    del d["policy"]
    p.write_text(json.dumps(d), encoding="utf-8")
    with pytest.raises(PackError, match="missing keys"):
        load_manifest(repo / "packs" / "my")


def test_c09_synthetic_or_mismatched_rulebook_rejected(repo):
    fees = repo / "packs" / "my" / "fees.json"
    edit_json(fees, synthetic=True)
    assert any("must not be synthetic" in v for v in contract_violations(repo / "packs" / "my", TODAY))
    edit_json(fees, synthetic=False, currency="USD")
    assert contract_violations(repo / "packs" / "my", TODAY)


def _verified(fees: Path, valid_until: str):
    synthetic = json.loads((ROOT / "tests" / "fixtures" / "recon" / "rules_synthetic.json").read_text(encoding="utf-8"))
    edit_json(fees, verified=True, synthetic=False, verified_source="test-only placeholder source",
              verified_on="2026-12-01", valid_until=valid_until, versions=synthetic["versions"])


def test_c10_active_pack_must_be_releasable(repo):
    edit_json(repo / "packs" / "my" / "pack.json", status="active")
    errs = contract_violations(repo / "packs" / "my", TODAY)
    assert any("not releasable" in e and "not verified" in e for e in errs)


def test_c11_verified_in_date_pack_is_releasable_and_expiry_blocks(repo):
    pack = repo / "packs" / "my"
    edit_json(pack / "pack.json", status="active")
    _verified(pack / "fees.json", "2027-06-30")
    assert release_blockers(pack, TODAY) == []
    assert contract_violations(pack, TODAY) == []
    assert any("expired" in b for b in release_blockers(pack, date(2027, 7, 1)))


# ---- text hygiene ------------------------------------------------------------


@pytest.mark.parametrize(
    "rel,content,fragment",
    [
        ("docs/notes.md", "\u4e2d\u6587 notes", "non-English script"),
        ("core/x.py", "s = '\u00e9'\n", "must be ASCII"),
        ("docs/hidden.md", "a\u200bb", "raw invisible"),
    ],
)
def test_c12_text_hygiene_violations(repo, rel, content, fragment):
    (repo / rel).write_text(content, encoding="utf-8")
    assert any(fragment in e for e in check_text_hygiene(repo))


def test_c13_reference_archives_inside_repo_fail(repo):
    (repo / "refs.zip").write_bytes(b"PK")
    assert any("refs.zip" in e for e in check_text_hygiene(repo))
