"""House rule: source files stay <= 500 lines (soft) and never exceed 550 (hard).

Usage: python scripts/check_line_cap.py DIR [DIR ...]
Exit 1 when any *.py file under the given directories exceeds the hard cap.
Files between the soft and hard caps are reported as warnings.
"""

from __future__ import annotations

import sys
from pathlib import Path

SOFT_CAP = 500
HARD_CAP = 550


def count_lines(path: Path) -> int:
    with path.open("rb") as fh:
        return sum(1 for _ in fh)


def scan(
    roots: list[Path], soft: int = SOFT_CAP, hard: int = HARD_CAP
) -> tuple[list[str], list[str]]:
    """Return (hard_violations, soft_warnings) as human-readable strings."""
    hard_hits: list[str] = []
    soft_hits: list[str] = []
    for root in roots:
        for py in sorted(root.rglob("*.py")):
            n = count_lines(py)
            if n > hard:
                hard_hits.append(f"{py}: {n} lines > hard cap {hard}")
            elif n > soft:
                soft_hits.append(f"{py}: {n} lines > soft cap {soft}")
    return hard_hits, soft_hits


def main(argv: list[str]) -> int:
    roots = [Path(a) for a in argv] or [Path("src")]
    hard_hits, soft_hits = scan(roots)
    for line in soft_hits:
        print(f"WARN {line}")
    for line in hard_hits:
        print(f"FAIL {line}")
    if hard_hits:
        return 1
    print(f"ok: no file over {HARD_CAP} lines under {', '.join(str(r) for r in roots)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
