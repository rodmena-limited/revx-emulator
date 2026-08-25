"""House rules enforced as tests: file-size cap, no GitHub CI, no key material in the tree."""

from __future__ import annotations

import importlib.util
import subprocess
from pathlib import Path
from types import ModuleType

REPO = Path(__file__).resolve().parents[2]


def _load_line_cap() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "check_line_cap", REPO / "scripts" / "check_line_cap.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_no_source_file_over_hard_cap() -> None:
    hard, soft = _load_line_cap().scan([REPO / "src", REPO / "tests", REPO / "scripts"])
    assert hard == [], hard
    assert soft == [], soft  # keep the soft cap clean too; refactor before 500


def test_line_cap_scanner_can_go_red(tmp_path: Path) -> None:
    (tmp_path / "big.py").write_text("x = 1\n" * 551)
    (tmp_path / "warm.py").write_text("x = 1\n" * 501)
    (tmp_path / "ok.py").write_text("x = 1\n" * 500)
    hard, soft = _load_line_cap().scan([tmp_path])
    assert [h.split(":")[0] for h in hard] == [str(tmp_path / "big.py")]
    assert [s.split(":")[0] for s in soft] == [str(tmp_path / "warm.py")]


def test_no_github_workflows() -> None:
    assert not (REPO / ".github" / "workflows").exists()
    assert (REPO / ".rodmena" / "ci.yml").exists()


def test_secret_scan_green_on_repo_and_red_on_planted_key(tmp_path: Path) -> None:
    script = REPO / "scripts" / "check_secrets.sh"
    clean = subprocess.run(
        ["sh", str(script), str(REPO)], capture_output=True, text=True, check=False
    )
    assert clean.returncode == 0, clean.stdout + clean.stderr
    (tmp_path / "leak.txt").write_text(
        "-----BEGIN PRIVATE KEY-----\nMC4CAQAwBQYDK2VwBCIEIA==\n-----END PRIVATE KEY-----\n"
    )
    planted = subprocess.run(
        ["sh", str(script), str(tmp_path)], capture_output=True, text=True, check=False
    )
    assert planted.returncode == 1 and "leak.txt" in planted.stdout
