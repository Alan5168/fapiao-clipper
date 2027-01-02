"""Admission gate: remaining static checks work; governance edits need no approval file."""
from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
GATE = REPO / "scripts" / "admission_gate.py"

_spec = importlib.util.spec_from_file_location("admission_gate_under_test", GATE)
assert _spec is not None and _spec.loader is not None
_gate_mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_gate_mod)
audit_repo = _gate_mod.audit_repo

_GIT_IDENTITY = [
    "-c",
    "user.email=test@example.com",
    "-c",
    "user.name=test",
]


def _git(tmp_path: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *_GIT_IDENTITY, *args],
        cwd=tmp_path,
        check=check,
        capture_output=True,
        text=True,
    )


def _minimal_admission(repo_name: str, entry_path: str) -> dict:
    return {
        "schema_version": 1,
        "rule_version": "2.1.2",
        "repo_name": repo_name,
        "owner_seat": "CPO",
        "python_roots": ["."],
        "entrypoints": [
            {
                "path": entry_path,
                "caller": "test",
                "sample_input": "x",
                "expected_output": "y",
            }
        ],
        "allow_init_reexports": [],
        "auto_injected_prompts": [],
        "frozen_paths": [],
        "max_file_bytes": 2097152,
        "extra_third_party": [],
        "allow_duplicate_helpers": {},
        "baseline_ignores": {},
        "context_roi_required": False,
        "engine_sha256": "0" * 64,
        "verify_sha256": "0" * 64,
    }


def test_gate_cli_has_no_require_approved_flag() -> None:
    help_text = subprocess.check_output(
        [sys.executable, "-B", str(GATE), "--help"],
        text=True,
    )
    assert "--require-approved" not in help_text
    assert "admission_approval" not in help_text


def test_repo_passes_without_admission_approval_json() -> None:
    assert not (REPO / ".admission_approval.json").exists()
    res = audit_repo(REPO, mode="worktree")
    assert res["overall_verdict"] == "PASS"
    assert res["gate_failures"] == []
    assert "approval_status" not in res
    assert "governed_digest_sha256" not in res


def test_governance_path_edit_is_not_g8_blocked(tmp_path: Path) -> None:
    """Changing a governed path must not require .admission_approval.json."""
    _git(tmp_path, "init")
    (tmp_path / "scripts").mkdir()

    (tmp_path / "main.py").write_text("def main() -> None:\n    print('ok')\n", encoding="utf-8")
    admission = _minimal_admission("tmp-gate", "main.py")
    (tmp_path / ".admission.json").write_text(json.dumps(admission, indent=2) + "\n", encoding="utf-8")
    (tmp_path / "scripts" / "admission_gate.py").write_bytes(GATE.read_bytes())

    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-m", "init")

    admission["repo_name"] = "tmp-gate-edited"
    (tmp_path / ".admission.json").write_text(json.dumps(admission, indent=2) + "\n", encoding="utf-8")
    _git(tmp_path, "add", ".admission.json")

    assert not (tmp_path / ".admission_approval.json").exists()
    res = audit_repo(tmp_path, mode="staged")
    assert res["overall_verdict"] == "PASS", res["gate_failures"]
    assert ".admission.json" in res["review_triggers"]
    assert not any(str(f).startswith("G8_") for f in res["gate_failures"])


def test_static_syntax_check_still_fails(tmp_path: Path) -> None:
    _git(tmp_path, "init")
    (tmp_path / "scripts").mkdir()
    (tmp_path / "broken.py").write_text("def nope(\n", encoding="utf-8")
    admission = _minimal_admission("tmp-gate-syntax", "broken.py")
    (tmp_path / ".admission.json").write_text(json.dumps(admission, indent=2) + "\n", encoding="utf-8")
    (tmp_path / "scripts" / "admission_gate.py").write_bytes(GATE.read_bytes())
    _git(tmp_path, "add", "-A")

    res = audit_repo(tmp_path, mode="staged")
    assert res["overall_verdict"] == "FAIL"
    assert any(str(f).startswith("G2_SYNTAX_ERROR") for f in res["gate_failures"])
    assert not any(str(f).startswith("G8_") for f in res["gate_failures"])


def test_cli_rejects_unknown_require_approved() -> None:
    proc = subprocess.run(
        [sys.executable, "-B", str(GATE), "--require-approved", "--staged", str(REPO)],
        capture_output=True,
        text=True,
    )
    assert proc.returncode != 0
    assert "unrecognized arguments: --require-approved" in (proc.stderr or "")
