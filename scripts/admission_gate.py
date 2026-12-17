#!/usr/bin/env python3
"""Mechanical Admission Gate & Context-ROI Gate for clean active repos (Rule v2.1.2).

Enforces deterministic gates on staged (or worktree) snapshots:
  G1. Reachability from declared entrypoints, valid entrypoint specs & zero parasitic __init__.py
  G2. Zero syntax errors, zero unresolved internal/third-party imports (strict module + symbol check)
  G3. Zero hardcoded legacy host paths (agent-workspace, 00_hq, ContentStudio-Mac, opc_coo)
  G4. Zero duplicate public top-level helper functions (unless explicitly allowed with rationale)
  G5. Zero symlinks escaping repo root
  G6. Strict CONTEXT_ROI.tsv completeness + mandatory registration of all auto-injected prompt builders
  G7. Zero sensitive files/secrets, oversized blobs, or frozen-path edits; flags gate/rule changes for review

Exit codes:
  0 -> PASS
  1 -> FAIL
"""
from __future__ import annotations

import argparse
import ast
import csv
import hashlib
import io
import json
import re
import shutil
import subprocess
import sys
import tempfile
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

RULE_VERSION = "2.1.2"
VALID_SEATS = {"CTO", "CRO", "CIO", "CPO", "CCO"}

LEGACY_PATH_RE = re.compile(
    r"/Users/" + r"alanli/(?:agent-workspace|00_hq|ContentStudio-Mac|\.local/state/opc_coo)"
)

SENSITIVE_FILENAME_RE = re.compile(
    r"(?:^|/)(?:\.env(?:\.(?!example$|template$|sample$)[^/]+)?|id_rsa(?:\.pub)?|.*\.pem|.*\.key|.*\.p12|.*\.sqlite3-(?:wal|shm))$"
)

SECRET_CONTENT_RES = [
    ("OPENAI_OR_SK_KEY", re.compile(r"\bsk-[A-Za-z0-9_-]{20,}\b")),
    ("GITHUB_PAT", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b")),
    ("PRIVATE_KEY_HEADER", re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH |DSA )?PRIVATE KEY-----")),
]

REQUIRED_ROI_COLS = (
    "target",
    "max_lines",
    "consumer_when",
    "decision_changed",
    "failure_prevented",
    "cost_bytes",
    "evidence",
    "disposition",
)

DEFAULT_ENTRYPOINTS = [
    "projects/quant-harness/ewm/research_os/shared_tools/ops/agy_bus_wakeup.py",
    "projects/quant-harness/ewm/research_os/shared_tools/research_bus.py",
    "projects/quant-harness/ewm/research_os/shared_tools/ops/window_rotator.py",
    "projects/quant-harness/ewm/research_os/shared_tools/bus_dispatcher.py",
    "projects/quant-harness/ewm/research_os/shared_tools/ops/live_account_pulse.py",
    "ops/opc-coo/roi_meter/failure_anti_resurrection_index.py",
    "ops/opc-coo/roi_meter/task_capsule_builder.py",
]

DEFAULT_PYTHON_ROOTS = ["projects/quant-harness", "ops/opc-coo/roi_meter"]


class SnapshotReader:
    """Reads either the Git staged index (default) or the working tree."""

    def __init__(self, repo: Path, mode: str) -> None:
        self.repo = repo
        self.mode = mode
        self._index_entries: dict[str, tuple[str, str]] = {}  # rel -> (git_mode, sha)
        if mode == "staged":
            out = subprocess.check_output(
                ["git", "-C", str(repo), "ls-files", "--stage"],
                text=True,
                stderr=subprocess.PIPE,
            )
            for line in out.splitlines():
                if not line.strip():
                    continue
                meta, rel = line.split("\t", 1)
                git_mode, obj_sha, _stage = meta.split(" ", 2)
                self._index_entries[rel] = (git_mode, obj_sha)

    def list_files(self) -> list[str]:
        if self.mode == "staged":
            return sorted(self._index_entries.keys())
        out = subprocess.check_output(["git", "-C", str(self.repo), "ls-files"], text=True)
        return sorted(out.splitlines())

    def exists(self, rel: str) -> bool:
        if self.mode == "staged":
            return rel in self._index_entries
        return (self.repo / rel).exists()

    def is_symlink(self, rel: str) -> bool:
        if self.mode == "staged":
            entry = self._index_entries.get(rel)
            return bool(entry and entry[0] == "120000")
        return (self.repo / rel).is_symlink()

    def read_bytes(self, rel: str) -> bytes:
        if self.mode == "staged":
            return subprocess.check_output(
                ["git", "-C", str(self.repo), "cat-file", "blob", f":{rel}"],
                stderr=subprocess.PIPE,
            )
        return (self.repo / rel).read_bytes()

    def read_text(self, rel: str) -> str:
        return self.read_bytes(rel).decode("utf-8-sig", errors="ignore")

    def symlink_target(self, rel: str) -> str:
        if self.mode == "staged":
            return self.read_text(rel).strip()
        return str((self.repo / rel).resolve())


def _load_config(repo: Path, snap: SnapshotReader, config_override: Path | None) -> dict:
    if config_override is not None:
        return json.loads(config_override.read_text(encoding="utf-8"))
    if snap.exists(".admission.json"):
        return json.loads(snap.read_text(".admission.json"))
    return {
        "schema_version": 1,
        "rule_version": RULE_VERSION,
        "repo_name": repo.name,
        "owner_seat": "UNKNOWN",
        "python_roots": DEFAULT_PYTHON_ROOTS,
        "entrypoints": [{"path": p, "caller": "default", "sample_input": "N/A", "expected_output": "N/A"} for p in DEFAULT_ENTRYPOINTS],
        "auto_injected_prompts": [],
        "frozen_paths": [],
        "max_file_bytes": 2 * 1024 * 1024,
        "extra_third_party": ["jsonschema", "pytest"],
        "allow_duplicate_helpers": {},
        "baseline_ignores": {},
        "context_roi_required": True,
    }


def _module_name(rel: str, python_roots: list[str]) -> str | None:
    if not rel.endswith(".py"):
        return None
    for root in python_roots:
        norm = root.strip("/")
        if norm in ("", "."):
            sub = rel
        elif rel.startswith(norm + "/"):
            sub = rel[len(norm) + 1 :]
        else:
            continue
        if sub == "__init__.py":
            return Path(norm).name if norm not in ("", ".") else None
        if sub.endswith("/__init__.py"):
            return sub[: -len("/__init__.py")].replace("/", ".")
        return sub[:-3].replace("/", ".")
    return None


def _is_try_wrapped(node: ast.AST, parents: dict[int, ast.AST]) -> bool:
    cur = node
    while id(cur) in parents:
        cur = parents[id(cur)]
        if isinstance(cur, ast.Try):
            return True
    return False


def _declared_third_party(snap: SnapshotReader, cfg: dict) -> set[str]:
    pkgs = {str(x).lower().replace("-", "_") for x in (cfg.get("extra_third_party") or [])}
    pkgs |= {p.replace("_", "") for p in list(pkgs)}
    pkg_aliases = {
        "pyyaml": "yaml",
        "pymupdf": "fitz",
        "pillow": "pil",
        "beautifulsoup4": "bs4",
        "python_dotenv": "dotenv",
        "opencv_python": "cv2",
        "opencv_python_headless": "cv2",
        "scikit_learn": "sklearn",
        "zxing_cpp": "zxingcpp",
    }
    if snap.exists("requirements.lock.txt"):
        for line in snap.read_text("requirements.lock.txt").splitlines():
            s = line.strip()
            if not s or s.startswith("#"):
                continue
            name = re.split(r"[=<>!~\[]", s, maxsplit=1)[0].strip().lower().replace("-", "_")
            if name:
                pkgs.add(name)
                pkgs.add(name.replace("_", ""))
                if name in pkg_aliases:
                    pkgs.add(pkg_aliases[name])
    if snap.exists("pyproject.toml"):
        txt = snap.read_text("pyproject.toml")
        for m in re.findall(r'"([A-Za-z0-9_.-]+)(?:[=<>!~\[\s";,])', txt):
            name = m.lower().replace("-", "_")
            pkgs.add(name)
            pkgs.add(name.replace("_", ""))
            if name in pkg_aliases:
                pkgs.add(pkg_aliases[name])
    return pkgs


def _extract_exported_symbols(tree: ast.AST) -> tuple[set[str], bool]:
    """Return top-level defined/imported/assigned names and whether __getattr__ exists."""
    names: set[str] = set()
    has_getattr = False
    for node in getattr(tree, "body", []):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(node.name)
            if node.name == "__getattr__":
                has_getattr = True
        elif isinstance(node, ast.Assign):
            for tgt in node.targets:
                if isinstance(tgt, ast.Name):
                    names.add(tgt.id)
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            names.add(node.target.id)
        elif isinstance(node, ast.Import):
            for a in node.names:
                names.add(a.asname or a.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom):
            for a in node.names:
                if a.name != "*":
                    names.add(a.asname or a.name)
    return names, has_getattr


def _load_and_validate_context_roi(snap: SnapshotReader) -> tuple[dict[str, dict], list[str]]:
    if not snap.exists("CONTEXT_ROI.tsv"):
        return {}, ["MISSING_CONTEXT_ROI_TSV"]
    raw_txt = snap.read_text("CONTEXT_ROI.tsv")
    reader = csv.DictReader(io.StringIO(raw_txt), delimiter="\t")
    fieldnames = reader.fieldnames or []
    missing_cols = [c for c in REQUIRED_ROI_COLS if c not in fieldnames]
    if missing_cols:
        return {}, [f"MISSING_HEADER_COLUMNS({','.join(missing_cols)})"]

    rows: dict[str, dict] = {}
    row_errors: list[str] = []
    for idx, row in enumerate(reader, start=2):
        target = (row.get("target") or "").strip()
        if not target:
            row_errors.append(f"ROW_{idx}_EMPTY_TARGET")
            continue
        for col in REQUIRED_ROI_COLS:
            val = row.get(col)
            if val is None or not str(val).strip():
                row_errors.append(f"{target}:EMPTY_{col.upper()}")
            elif col not in ("target", "max_lines", "cost_bytes") and len(str(val).strip()) < 3:
                row_errors.append(f"{target}:TOO_SHORT_{col.upper()}")
        try:
            ml = int((row.get("max_lines") or "").strip())
            if ml <= 0:
                row_errors.append(f"{target}:INVALID_MAX_LINES")
        except ValueError:
            row_errors.append(f"{target}:NON_INT_MAX_LINES")
        try:
            cb = int((row.get("cost_bytes") or "").strip())
            if cb < 0:
                row_errors.append(f"{target}:NEGATIVE_COST_BYTES")
        except ValueError:
            row_errors.append(f"{target}:NON_INT_COST_BYTES")
        rows[target] = row
    return rows, row_errors


def _discover_prompt_builders(rel: str, tree: ast.AST, raw_src: str) -> list[str]:
    found: list[str] = []
    fname = Path(rel).name
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef):
            seg = ast.get_source_segment(raw_src, node) or ""
            if (node.name.startswith("format_") and node.name.endswith("_prompt")) or "[SOURCE: SIDECAR_AUTO" in seg:
                found.append(f"{fname}:{node.name}")
    return found


def _line_fp(line: str) -> str:
    return hashlib.sha256(line.strip().encode("utf-8")).hexdigest()[:16]


def _find_node_bin() -> str | None:
    return shutil.which("node") or ("/opt/homebrew/bin/node" if Path("/opt/homebrew/bin/node").exists() else None)


def _is_governed_file(rel: str, extra_paths: set[str] | None = None) -> bool:
    name = Path(rel).name
    return (
        rel in (
            "scripts/admission_gate.py",
            ".admission.json",
            "CONTEXT_ROI.tsv",
            "scripts/verify",
            "scripts/setup_hooks.sh",
            "scripts/verify_clean_clone.py",
            ".admission_allowed_signers",
            ".admission_approval.schema.json",
        )
        or (extra_paths is not None and rel in extra_paths)
        or rel.startswith((".githooks/", ".github/workflows/"))
        or (rel.endswith(".py") and (name.startswith("test_admission") or "admission_gate" in name))
    )


def _compute_governed_digest(files: list[str], snap: SnapshotReader, extra_paths: set[str] | None = None) -> tuple[dict[str, str], str]:
    gov: dict[str, str] = {}
    for rel in sorted(files):
        if _is_governed_file(rel, extra_paths):
            gov[rel] = hashlib.sha256(snap.read_bytes(rel)).hexdigest()
    digest = hashlib.sha256(json.dumps(gov, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()
    return gov, digest


def audit_repo(
    repo: Path,
    mode: str = "staged",
    config_override: Path | None = None,
    require_approved: bool = False,
) -> dict:
    snap = SnapshotReader(repo, mode)
    cfg = _load_config(repo, snap, config_override)
    cfg_version = str(cfg.get("rule_version") or "").strip()
    version_mismatch = []
    if not cfg_version or cfg_version != RULE_VERSION:
        version_mismatch.append({"configured": cfg_version or "MISSING", "engine": RULE_VERSION})

    python_roots = cfg.get("python_roots") or DEFAULT_PYTHON_ROOTS
    baseline_ignores = cfg.get("baseline_ignores") or {}
    ignored_unreachable = set(baseline_ignores.get("unreachable_files") or [])
    ignored_parasitic = set(baseline_ignores.get("parasitic_via_init") or [])
    ignored_docs = set(baseline_ignores.get("unregistered_docs") or [])
    grandfathered_docs = baseline_ignores.get("grandfathered_docs") or {}
    ignored_dups = set(baseline_ignores.get("duplicate_helpers") or [])
    ignored_legacy_files = set(baseline_ignores.get("legacy_path_files") or [])
    legacy_path_fps = baseline_ignores.get("legacy_path_fingerprints") or {}
    ignored_oversized = baseline_ignores.get("oversized_files") or {}
    ignored_unresolved = set(baseline_ignores.get("unresolved_imports") or [])
    unresolved_import_counts = baseline_ignores.get("unresolved_import_counts") or {}
    ignored_sensitive = set(baseline_ignores.get("sensitive_files") or [])
    sensitive_fps = baseline_ignores.get("sensitive_fingerprints") or {}
    allow_init_reexports = set(cfg.get("allow_init_reexports") or [])

    files = snap.list_files()
    py_files = [f for f in files if f.endswith(".py")]
    mod_to_rel: dict[str, str] = {}
    for rel in py_files:
        m = _module_name(rel, python_roots)
        if m:
            mod_to_rel[m] = rel
    pkg_roots = {m.split(".")[0] for m in mod_to_rel}
    third_party = _declared_third_party(snap, cfg)
    stdlib = set(sys.stdlib_module_names)

    # Parse all python files once from snapshot
    parsed_trees: dict[str, ast.AST] = {}
    raw_sources: dict[str, str] = {}
    mod_exports: dict[str, tuple[set[str], bool]] = {}
    syntax_errors: list[dict] = []

    for rel in py_files:
        raw_src = snap.read_text(rel)
        raw_sources[rel] = raw_src
        try:
            tree = ast.parse(raw_src, filename=rel)
            parsed_trees[rel] = tree
            mod_exports[rel] = _extract_exported_symbols(tree)
        except SyntaxError as exc:
            syntax_errors.append({"file": rel, "line": exc.lineno or 0, "msg": exc.msg})

    # Validate entrypoint specs
    ep_entries = cfg.get("entrypoints") or []
    entrypoints: list[str] = []
    invalid_entrypoints: list[dict] = []
    for ep in ep_entries:
        if isinstance(ep, str):
            entrypoints.append(ep)
            continue
        p = str(ep.get("path") or "").strip()
        entrypoints.append(p)
        missing_ep = [k for k in ("path", "caller", "sample_input", "expected_output") if not str(ep.get(k) or "").strip()]
        if missing_ep or (p and not snap.exists(p)):
            invalid_entrypoints.append({"path": p, "missing_fields": missing_ep, "exists": snap.exists(p)})

    edges_with_init: dict[str, set[str]] = defaultdict(set)
    edges_no_init: dict[str, set[str]] = defaultdict(set)
    unresolved: list[dict] = []
    optional_declared: list[dict] = []

    def _resolve_import_mod(rel_file: str, mod: str) -> str | None:
        if mod in mod_to_rel:
            return mod_to_rel[mod]
        # Allow sibling module imports within the same directory (e.g. ops/ scripts)
        parent_dir = str(Path(rel_file).parent)
        if "." not in mod:
            sib = f"{parent_dir}/{mod}.py" if parent_dir != "." else f"{mod}.py"
            if snap.exists(sib):
                return sib
        return None

    for rel, tree in parsed_trees.items():
        raw_src = raw_sources[rel]
        src_lines = raw_src.splitlines()
        parents: dict[int, ast.AST] = {}
        for parent in ast.walk(tree):
            for child in ast.iter_child_nodes(parent):
                parents[id(child)] = parent

        pkg_parts = (_module_name(rel, python_roots) or "").split(".")
        is_init = Path(rel).name == "__init__.py"
        has_all_in_init = is_init and ("__all__" in mod_exports.get(rel, (set(), False))[0])
        allow_init_edge = (not is_init) or (rel in allow_init_reexports and has_all_in_init)

        def _rec_unresolved(ln_val: int, mod_val: str, try_val: bool, decl_opt: bool) -> None:
            if decl_opt:
                optional_declared.append({"file": rel, "line": ln_val, "import": mod_val, "optional_try_except": try_val})
            elif mod_val not in ignored_unresolved and f"{rel}:{mod_val}" not in ignored_unresolved:
                unresolved.append({"file": rel, "line": ln_val, "import": mod_val, "optional_try_except": try_val})

        for node in ast.walk(tree):
            ln = getattr(node, "lineno", 0)
            line_txt = src_lines[ln - 1] if 1 <= ln <= len(src_lines) else ""
            try_opt = _is_try_wrapped(node, parents)
            is_declared_opt = try_opt and ("OPTIONAL_EXTERNAL_HOOK:" in line_txt)

            if isinstance(node, ast.Import):
                for a in node.names:
                    mod = a.name
                    parts = mod.split(".")
                    top = parts[0]
                    mrel = _resolve_import_mod(rel, mod)
                    if mrel:
                        edges_with_init[rel].add(mrel)
                        if allow_init_edge:
                            edges_no_init[rel].add(mrel)
                    elif top in pkg_roots:
                        _rec_unresolved(ln, mod, try_opt, is_declared_opt)
                    elif top not in stdlib and top.lower() not in third_party:
                        _rec_unresolved(ln, mod, try_opt, is_declared_opt)

            elif isinstance(node, ast.ImportFrom):
                base_mod = node.module or ""
                if node.level > 0:
                    prefix = pkg_parts[: max(0, len(pkg_parts) - (0 if is_init else 1) - (node.level - 1))]
                    base_mod = ".".join([p for p in prefix if p] + ([base_mod] if base_mod else []))
                if not base_mod:
                    continue
                top = base_mod.split(".")[0]
                base_rel = _resolve_import_mod(rel, base_mod)
                if base_rel:
                    edges_with_init[rel].add(base_rel)
                    if allow_init_edge:
                        edges_no_init[rel].add(base_rel)
                    exported_names, has_getattr = mod_exports.get(base_rel, (set(), False))
                    for a in node.names:
                        if a.name == "*":
                            continue
                        cand = f"{base_mod}.{a.name}"
                        if cand in mod_to_rel:
                            crel = mod_to_rel[cand]
                            edges_with_init[rel].add(crel)
                            if allow_init_edge:
                                edges_no_init[rel].add(crel)
                        elif not has_getattr and a.name not in exported_names:
                            _rec_unresolved(ln, cand, try_opt, is_declared_opt)
                elif top in pkg_roots:
                    # Check if from package import submodule where package has no __init__ or submodule exists
                    any_hit = False
                    for a in node.names:
                        cand = f"{base_mod}.{a.name}"
                        if cand in mod_to_rel:
                            crel = mod_to_rel[cand]
                            edges_with_init[rel].add(crel)
                            if allow_init_edge:
                                edges_no_init[rel].add(crel)
                            any_hit = True
                        else:
                            _rec_unresolved(ln, cand, try_opt, is_declared_opt)
                    if not node.names and not any_hit:
                        _rec_unresolved(ln, base_mod, try_opt, is_declared_opt)
                elif top not in stdlib and top.lower() not in third_party:
                    _rec_unresolved(ln, base_mod, try_opt, is_declared_opt)

    def bfs(starts: list[str], graph: dict[str, set[str]]) -> set[str]:
        valid = [s for s in starts if snap.exists(s)]
        seen = set(valid)
        q = list(valid)
        while q:
            cur = q.pop(0)
            for nxt in graph.get(cur, ()):
                if nxt not in seen:
                    seen.add(nxt)
                    q.append(nxt)
        return seen

    reach_with_init = bfs(entrypoints, edges_with_init)
    reach_no_init = bfs(entrypoints, edges_no_init)

    def _add_pkg_markers(reach_set: set[str]) -> set[str]:
        out = set(reach_set)
        for rel in list(reach_set):
            for root in python_roots:
                norm = root.strip("/")
                if norm in ("", "."):
                    parts = Path(rel).parts
                    start_k = 1
                elif rel.startswith(norm + "/"):
                    parts = Path(rel).parts
                    start_k = len(Path(norm).parts) + 1
                else:
                    continue
                for k in range(start_k, len(parts)):
                    cand = str(Path(*parts[:k]) / "__init__.py")
                    if cand in mod_to_rel.values():
                        out.add(cand)
        return out

    reach_with_init = _add_pkg_markers(reach_with_init)
    reach_no_init = _add_pkg_markers(reach_no_init)
    code_non_test = [
        f
        for f in py_files
        if "test_" not in Path(f).name
        and Path(f).name != "conftest.py"
        and "/tests/" not in f
        and not f.startswith("tests/")
        and not f.startswith("scripts/")
    ]
    parasitic_via_init = sorted(
        f for f in code_non_test if f in reach_with_init and f not in reach_no_init and f not in ignored_parasitic
    )
    unreachable_all = sorted(
        f for f in code_non_test if f not in reach_with_init and f not in ignored_unreachable
    )

    # Filter unresolved imports by count-level baseline if configured
    if unresolved_import_counts:
        rem_counts: dict[str, Counter] = {
            f: Counter({k: int(v) for k, v in m.items()}) for f, m in unresolved_import_counts.items()
        }
        filtered_unresolved = []
        for rec in unresolved:
            fc = rem_counts.get(rec["file"])
            if fc and fc.get(rec["import"], 0) > 0:
                fc[rec["import"]] -= 1
            else:
                filtered_unresolved.append(rec)
        unresolved = filtered_unresolved

    # G2 polyglot syntax: node --check on ALL tracked JS/MJS/CJS + json.loads on ALL tracked .json
    js_exts = (".js", ".mjs", ".cjs")
    js_targets = {f for f in files if f.endswith(js_exts) and snap.exists(f)}
    try:
        staged_changed = subprocess.check_output(
            ["git", "-C", str(repo), "diff", "--cached", "--name-only"],
            text=True,
            stderr=subprocess.PIPE,
        ).splitlines()
    except subprocess.CalledProcessError:
        staged_changed = []
    for rel in staged_changed:
        if rel.endswith(js_exts) and snap.exists(rel):
            js_targets.add(rel)
    if js_targets:
        node_bin = _find_node_bin()
        if not node_bin:
            syntax_errors.append({"file": sorted(js_targets)[0], "line": 0, "msg": "G2_JS_CHECKER_MISSING(node not found)"})
        else:
            with tempfile.TemporaryDirectory(prefix="gate_js_") as js_td:
                js_td_path = Path(js_td)
                if snap.exists("package.json"):
                    (js_td_path / "package.json").write_bytes(snap.read_bytes("package.json"))
                written_js: list[tuple[str, Path]] = []
                for idx_js, rel in enumerate(sorted(js_targets)):
                    tmp_js = js_td_path / f"f_{idx_js}{Path(rel).suffix}"
                    tmp_js.write_bytes(snap.read_bytes(rel))
                    written_js.append((rel, tmp_js))

                def _check_js_file(item: tuple[str, Path]) -> dict | None:
                    rel_path, tmp_path = item
                    proc = subprocess.run([node_bin, "--check", str(tmp_path)], capture_output=True, text=True)
                    if proc.returncode != 0:
                        msg = (proc.stderr or proc.stdout).strip().splitlines()[:2]
                        return {"file": rel_path, "line": 0, "msg": "node --check: " + " | ".join(msg)}
                    return None

                with ThreadPoolExecutor(max_workers=min(8, len(written_js))) as pool:
                    for err in pool.map(_check_js_file, written_js):
                        if err is not None:
                            syntax_errors.append(err)
    json_targets = sorted({f for f in files if f.endswith(".json") and snap.exists(f)} | {f for f in staged_changed if f.endswith(".json") and snap.exists(f)})
    for rel in json_targets:
        try:
            json.loads(snap.read_text(rel))
        except json.JSONDecodeError as exc:
            syntax_errors.append({"file": rel, "line": exc.lineno, "msg": f"JSONDecodeError: {exc.msg}"})

    hardcoded_paths: list[dict] = []
    polyglot_code = [
        f
        for f in files
        if Path(f).suffix.lower() in (".py", ".mjs", ".cjs", ".js", ".ts", ".sh")
        and "test_" not in Path(f).name
        and "/tests/" not in f
        and "/test/" not in f
        and not f.startswith(("tests/", "test/", "scripts/"))
        and f not in ignored_legacy_files
    ]
    for rel in polyglot_code:
        txt_src = raw_sources.get(rel) or snap.read_text(rel)
        fp_budget = Counter({k: int(v) for k, v in (legacy_path_fps.get(rel) or {}).items()})
        for idx, line in enumerate(txt_src.splitlines(), 1):
            m = LEGACY_PATH_RE.findall(line)
            if m:
                fp = _line_fp(line)
                if fp_budget.get(fp, 0) > 0:
                    fp_budget[fp] -= 1
                    continue
                hardcoded_paths.append({
                    "file": rel,
                    "line": idx,
                    "fingerprint": fp,
                    "matched_prefixes": sorted(set(m)),
                    "snippet": line.strip()[:140],
                })

    allow_dups = cfg.get("allow_duplicate_helpers") or {}
    fn_locs: dict[str, list[str]] = defaultdict(list)
    for rel in code_non_test:
        tree = parsed_trees.get(rel)
        if not tree:
            continue
        for node in tree.body:
            if isinstance(node, ast.FunctionDef) and not node.name.startswith("_") and node.name != "main":
                fn_locs[node.name].append(rel)
    duplicate_helpers = {}
    for k, v in sorted(fn_locs.items()):
        if len(v) > 1 and k not in ignored_dups:
            allowed_files = set((allow_dups.get(k) or {}).get("files") or [])
            if not (allowed_files and set(v).issubset(allowed_files) and (allow_dups.get(k) or {}).get("rationale")):
                duplicate_helpers[k] = v

    escaping_symlinks: list[dict] = []
    repo_resolved = repo.resolve()
    for rel in files:
        if snap.is_symlink(rel):
            raw_tgt = snap.symlink_target(rel)
            tgt_path = (repo_resolved / Path(rel).parent / raw_tgt).resolve() if not Path(raw_tgt).is_absolute() else Path(raw_tgt).resolve()
            if not tgt_path.is_relative_to(repo_resolved):
                escaping_symlinks.append({"path": rel, "target": str(tgt_path)})

    # G6: Context-ROI + Auto-Injected Prompt Registration (supports grandfathered doc SHA-256 baseline)
    context_roi_required = bool(cfg.get("context_roi_required", True))
    roi_reg, roi_schema_errors = _load_and_validate_context_roi(snap) if context_roi_required else ({}, [])
    doc_files = [
        f
        for f in files
        if Path(f).suffix.lower() in (".md", ".txt")
        and not (Path(f).suffix.lower() == ".txt" and Path(f).name.startswith("requirements"))
        and Path(f).name not in ("LICENSE", "LICENSE.txt", "LICENSE.md", "THIRD_PARTY_NOTICES", "THIRD_PARTY_NOTICES.txt", "THIRD_PARTY_NOTICES.md")
    ]
    doc_audits: list[dict] = []
    for rel in doc_files:
        raw = snap.read_bytes(rel)
        raw_sha = hashlib.sha256(raw).hexdigest()
        txt = raw.decode("utf-8", errors="ignore")
        lines = txt.count("\n") + (1 if txt and not txt.endswith("\n") else 0)
        est_tokens = round(len(raw) / 3.5)
        reg = roi_reg.get(rel)
        is_grandfathered = (rel in grandfathered_docs and grandfathered_docs[rel] == raw_sha)
        reasons: list[str] = []
        if context_roi_required and rel not in ignored_docs and not is_grandfathered:
            if reg is None:
                reasons.append("UNREGISTERED_IN_CONTEXT_ROI_TSV")
            else:
                try:
                    max_lines = int((reg.get("max_lines") or "20").strip())
                except ValueError:
                    max_lines = 0
                if max_lines <= 0 or lines > max_lines:
                    reasons.append(f"EXCEEDS_MAX_LINES({lines}>{max_lines})")
                for err in roi_schema_errors:
                    if err.startswith(f"{rel}:"):
                        reasons.append(err.split(":", 1)[1])
        if rel not in ignored_legacy_files and not is_grandfathered:
            fp_budget_doc = Counter({k: int(v) for k, v in (legacy_path_fps.get(rel) or {}).items()})
            for line in txt.splitlines():
                if LEGACY_PATH_RE.search(line):
                    fp = _line_fp(line)
                    if fp_budget_doc.get(fp, 0) > 0:
                        fp_budget_doc[fp] -= 1
                    else:
                        reasons.append("CONTAINS_LEGACY_PATH")
                        break
        doc_audits.append({
            "file": rel,
            "lines": lines,
            "bytes": len(raw),
            "sha256": raw_sha,
            "est_tokens": est_tokens,
            "registered": reg is not None,
            "grandfathered_unchanged": is_grandfathered,
            "verdict": "PASS" if not reasons else "FAIL",
            "reasons": reasons,
        })

    # Discover all auto-injected prompt builders + configured prompt targets
    discovered_prompts: set[str] = set(cfg.get("auto_injected_prompts") or [])
    for rel in code_non_test:
        if rel in parsed_trees:
            discovered_prompts.update(_discover_prompt_builders(rel, parsed_trees[rel], raw_sources[rel]))
    prompt_audits: list[dict] = []
    if context_roi_required:
        for pt in sorted(discovered_prompts):
            reg = roi_reg.get(pt)
            reasons = []
            if reg is None:
                reasons.append("UNREGISTERED_AUTO_PROMPT")
            else:
                for err in roi_schema_errors:
                    if err.startswith(f"{pt}:"):
                        reasons.append(err.split(":", 1)[1])
            prompt_audits.append({"target": pt, "registered": reg is not None, "verdict": "PASS" if not reasons else "FAIL", "reasons": reasons})

    # Check any non-doc rows in CONTEXT_ROI.tsv that had schema errors
    other_roi_errors = [
        e for e in roi_schema_errors
        if not any(e.startswith(f"{d}:") for d in doc_files) and not any(e.startswith(f"{p}:") for p in discovered_prompts)
    ]

    # G7: Secrets, oversized blobs, frozen paths, gate-self-modification review triggers
    max_file_bytes = int(cfg.get("max_file_bytes") or 2 * 1024 * 1024)
    frozen_prefixes = [str(p).strip("/") for p in (cfg.get("frozen_paths") or []) if str(p).strip("/")]
    sensitive_hits: list[dict] = []
    oversized_files: list[dict] = []
    frozen_violations: list[str] = []

    for rel in files:
        if SENSITIVE_FILENAME_RE.search(rel):
            sensitive_hits.append({"file": rel, "reason": "SENSITIVE_FILENAME"})
        blob = snap.read_bytes(rel)
        size_limit = int(ignored_oversized.get(rel, max_file_bytes)) if isinstance(ignored_oversized, dict) else (max_file_bytes if rel not in ignored_oversized else len(blob))
        if len(blob) > size_limit:
            oversized_files.append({"file": rel, "bytes": len(blob), "limit": size_limit})
        if rel not in ignored_sensitive and (Path(rel).name.startswith(".env.") or rel.endswith((".py", ".json", ".md", ".txt", ".yml", ".yaml", ".toml", ".sh", ".env", ".mjs", ".cjs", ".js", ".ts"))):
            txt = blob.decode("utf-8", errors="ignore")
            fp_budget_s = Counter({k: int(v) for k, v in (sensitive_fps.get(rel) or {}).items()})
            for line in txt.splitlines():
                for label, pat in SECRET_CONTENT_RES:
                    if pat.search(line):
                        fp = _line_fp(line)
                        if not Path(rel).name.startswith(".env") and fp_budget_s.get(fp, 0) > 0:
                            fp_budget_s[fp] -= 1
                        else:
                            sensitive_hits.append({"file": rel, "reason": label, "fingerprint": fp})
        for fp in frozen_prefixes:
            if rel == fp or rel.startswith(fp + "/"):
                frozen_violations.append(rel)

    # G8: Persistent independent approval binding + schema + ssh-keygen -Y verify
    governed_extra = {str(p).strip() for p in (cfg.get("governed_extra_paths") or []) if str(p).strip()}
    governed_hashes, governed_digest = _compute_governed_digest(files, snap, governed_extra)
    approval_bytes = snap.read_bytes(".admission_approval.json") if snap.exists(".admission_approval.json") else b""
    try:
        approval_doc = json.loads(approval_bytes.decode("utf-8")) if approval_bytes else {}
    except Exception:
        approval_doc = {}
    schema_ok = True
    if snap.exists(".admission_approval.schema.json"):
        try:
            sch = json.loads(snap.read_text(".admission_approval.schema.json"))
            req_keys = sch.get("required") or []
            schema_ok = isinstance(approval_doc, dict) and all(k in approval_doc for k in req_keys)
        except Exception:
            schema_ok = False
    owner_seat = str(cfg.get("owner_seat") or "UNKNOWN")
    raw_reviewers = cfg.get("independent_reviewers")
    if raw_reviewers:
        allowed_reviewers = {str(s).strip() for s in raw_reviewers if str(s).strip()} & VALID_SEATS
    else:
        allowed_reviewers = set(VALID_SEATS)
    allowed_reviewers.discard(owner_seat)
    approver = str(approval_doc.get("approved_by_seat") or "").strip() if isinstance(approval_doc, dict) else ""
    receipt_id = str(approval_doc.get("approval_receipt_id") or "").strip() if isinstance(approval_doc, dict) else ""
    signer_principal = str(approval_doc.get("signer_principal") or "").strip() if isinstance(approval_doc, dict) else ""
    receipt_ok = bool(re.match(r"^[A-Z]{2,6}\.[A-Z0-9_.-]{4,}$", receipt_id))

    require_ssh_sig = bool(cfg.get("require_ssh_signature", False))
    ssh_sig_ok = not require_ssh_sig
    ssh_sig_reason = "NOT_REQUIRED" if not require_ssh_sig else "MISSING_ALLOWED_SIGNERS_OR_SIG"
    if require_ssh_sig and (
        approval_bytes
        and signer_principal
        and snap.exists(".admission_allowed_signers")
        and snap.exists(".admission_approval.json.sig")
    ):
        allowed_txt = snap.read_text(".admission_allowed_signers")
        has_key = any(ln.strip() and not ln.strip().startswith("#") for ln in allowed_txt.splitlines())
        if has_key:
            with tempfile.TemporaryDirectory(prefix="g8_sig_") as sig_td:
                sig_td_p = Path(sig_td)
                as_file = sig_td_p / "allowed_signers"
                sig_file = sig_td_p / "approval.sig"
                as_file.write_text(allowed_txt, encoding="utf-8")
                sig_file.write_bytes(snap.read_bytes(".admission_approval.json.sig"))
                vp = subprocess.run(
                    ["ssh-keygen", "-Y", "verify", "-f", str(as_file), "-I", signer_principal, "-n", "admission-approval", "-s", str(sig_file)],
                    input=approval_bytes,
                    capture_output=True,
                )
                ssh_sig_ok = (vp.returncode == 0)
                ssh_sig_reason = "VERIFIED" if ssh_sig_ok else f"SSH_VERIFY_FAILED(rc={vp.returncode})"
        else:
            ssh_sig_reason = "EMPTY_ALLOWED_SIGNERS"

    approval_valid = bool(
        schema_ok
        and allowed_reviewers
        and approver in allowed_reviewers
        and approval_doc.get("status") == "APPROVED"
        and receipt_ok
        and approval_doc.get("rule_version") == RULE_VERSION
        and approval_doc.get("governed_digest_sha256") == governed_digest
        and ssh_sig_ok
    )

    review_triggers: list[str] = []
    for rel in staged_changed:
        if (
            rel in (
                "scripts/admission_gate.py",
                ".admission.json",
                ".admission_approval.json",
                ".admission_approval.json.sig",
                ".admission_approval.schema.json",
                ".admission_allowed_signers",
                "CONTEXT_ROI.tsv",
                "scripts/verify",
                "scripts/setup_hooks.sh",
            )
            or rel in governed_extra
            or rel.startswith((".githooks/", ".github/workflows/"))
            or "test_" in Path(rel).name
        ):
            review_triggers.append(rel)

    gate_failures: list[str] = []
    if version_mismatch:
        gate_failures.append(f"G0_RULE_VERSION_MISMATCH({version_mismatch[0]['configured']}!={RULE_VERSION})")
    if invalid_entrypoints:
        gate_failures.append(f"G1_INVALID_ENTRYPOINT_SPEC({len(invalid_entrypoints)})")
    if parasitic_via_init:
        gate_failures.append(f"G1_PARASITIC_INIT_BLOAT({len(parasitic_via_init)} files)")
    if unreachable_all:
        gate_failures.append(f"G1_UNREACHABLE_CODE({len(unreachable_all)} files)")
    if syntax_errors:
        gate_failures.append(f"G2_SYNTAX_ERROR({len(syntax_errors)} files)")
    if unresolved:
        gate_failures.append(f"G2_UNRESOLVED_IMPORTS({len(unresolved)} sites)")
    if hardcoded_paths:
        gate_failures.append(f"G3_HARDCODED_LEGACY_PATHS({len(hardcoded_paths)} hits)")
    if duplicate_helpers:
        gate_failures.append(f"G4_DUPLICATE_PUBLIC_HELPERS({len(duplicate_helpers)} names)")
    if escaping_symlinks:
        gate_failures.append(f"G5_ESCAPING_SYMLINKS({len(escaping_symlinks)})")
    failing_docs = [d for d in doc_audits if d["verdict"] != "PASS"]
    failing_prompts = [p for p in prompt_audits if p["verdict"] != "PASS"]
    if failing_docs or failing_prompts or other_roi_errors:
        gate_failures.append(
            f"G6_CONTEXT_ROI_FAIL(docs={len(failing_docs)},prompts={len(failing_prompts)},schema={len(other_roi_errors)})"
        )
    if sensitive_hits:
        gate_failures.append(f"G7_SENSITIVE_OR_SECRET({len(sensitive_hits)})")
    if oversized_files:
        gate_failures.append(f"G7_OVERSIZED_FILE({len(oversized_files)})")
    if frozen_violations:
        gate_failures.append(f"G7_FROZEN_PATH_EDIT({len(frozen_violations)})")
    if require_approved and not approval_valid:
        gate_failures.append("G8_UNAPPROVED_GOVERNANCE_CHANGE")
        if require_ssh_sig and not ssh_sig_ok:
            gate_failures.append(f"G8_MISSING_OR_INVALID_SSH_SIGNATURE({ssh_sig_reason})")

    return {
        "rule_version": RULE_VERSION,
        "snapshot_mode": mode,
        "repo": str(repo),
        "owner_seat": owner_seat,
        "total_tracked_files": len(files),
        "code_non_test_files": len(code_non_test),
        "overall_verdict": "PASS" if not gate_failures else "FAIL",
        "gate_failures": gate_failures,
        "requires_independent_review": not approval_valid,
        "approval_status": "APPROVED" if approval_valid else "PENDING_INDEPENDENT_APPROVAL",
        "governed_digest_sha256": governed_digest,
        "governed_file_hashes": governed_hashes,
        "approval_record": approval_doc,
        "review_triggers": sorted(set(review_triggers)),
        "gate_1_reachability": {
            "invalid_entrypoints": invalid_entrypoints,
            "parasitic_via_init_count": len(parasitic_via_init),
            "parasitic_via_init_files": parasitic_via_init,
            "unreachable_from_entrypoints_count": len(unreachable_all),
            "unreachable_from_entrypoints_files": unreachable_all,
        },
        "gate_2_syntax_errors": syntax_errors,
        "gate_2_unresolved_imports": unresolved,
        "gate_2_optional_declared_hooks": optional_declared,
        "gate_3_hardcoded_legacy_paths": hardcoded_paths,
        "gate_4_duplicate_public_helpers": duplicate_helpers,
        "gate_5_escaping_symlinks": escaping_symlinks,
        "gate_6_context_roi_docs": doc_audits,
        "gate_6_context_roi_prompts": prompt_audits,
        "gate_6_roi_schema_errors": other_roi_errors,
        "gate_7_sensitive_hits": sensitive_hits,
        "gate_7_oversized_files": oversized_files,
        "gate_7_frozen_violations": frozen_violations,
    }


def _print_failure_details(res: dict) -> None:
    if any(f.startswith("G0_RULE_VERSION_MISMATCH") for f in res["gate_failures"]):
        print(f"  FAIL [G0_VERSION] {res['gate_failures'][0]}")
    if "G8_UNAPPROVED_GOVERNANCE_CHANGE" in res["gate_failures"]:
        print(f"  FAIL [G8_APPROVAL] status={res['approval_status']} digest={res['governed_digest_sha256']}")
    for item in res["gate_2_syntax_errors"]:
        print(f"  FAIL [G2_SYNTAX] {item['file']}:{item['line']} -> {item['msg']}")
    for item in res["gate_2_unresolved_imports"]:
        print(f"  FAIL [G2_IMPORT] {item['file']}:{item['line']} -> unresolved '{item['import']}'")
    for item in res["gate_3_hardcoded_legacy_paths"]:
        print(f"  FAIL [G3_LEGACY_PATH] {item['file']}:{item['line']} -> {item['matched_prefixes']}")
    for f in res["gate_1_reachability"]["unreachable_from_entrypoints_files"]:
        print(f"  FAIL [G1_UNREACHABLE] {f}")
    for d in res["gate_6_context_roi_docs"]:
        if d["verdict"] != "PASS":
            print(f"  FAIL [G6_DOC] {d['file']} -> {d['reasons']}")
    for p in res["gate_6_context_roi_prompts"]:
        if p["verdict"] != "PASS":
            print(f"  FAIL [G6_PROMPT] {p['target']} -> {p['reasons']}")
    for e in res["gate_6_roi_schema_errors"]:
        print(f"  FAIL [G6_SCHEMA] {e}")
    for s in res["gate_7_sensitive_hits"]:
        print(f"  FAIL [G7_SECRET] {s['file']} -> {s['reason']}")
    for o in res["gate_7_oversized_files"]:
        print(f"  FAIL [G7_SIZE] {o['file']} ({o['bytes']} > {o['limit']})")
    for fv in res["gate_7_frozen_violations"]:
        print(f"  FAIL [G7_FROZEN] {fv}")
    print("  REVERIFY: python3 -B scripts/admission_gate.py --staged .")


def main() -> int:
    parser = argparse.ArgumentParser(description="Mechanical Admission Gate for clean active repos")
    parser.add_argument("repo", type=Path)
    parser.add_argument("--staged", action="store_true", help="Inspect Git staged index (default behavior)")
    parser.add_argument("--mode", choices=["staged", "worktree"], default="staged")
    parser.add_argument("--config", type=Path, default=None, help="Optional override .admission.json path")
    parser.add_argument("--require-approved", action="store_true", help="Fail if .admission_approval.json lacks valid independent digest match")
    parser.add_argument("--json-out", type=Path)
    args = parser.parse_args()

    mode = "staged" if args.staged else args.mode
    res = audit_repo(args.repo.resolve(), mode=mode, config_override=args.config, require_approved=args.require_approved)
    encoded = json.dumps(res, ensure_ascii=False, indent=2)
    if args.json_out:
        args.json_out.parent.mkdir(parents=True, exist_ok=True)
        args.json_out.write_text(encoded, encoding="utf-8")
    print(f"ADMISSION_GATE={res['overall_verdict']} files={res['total_tracked_files']} failures={res['gate_failures']}")
    if res["overall_verdict"] != "PASS":
        _print_failure_details(res)
    return 0 if res["overall_verdict"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
