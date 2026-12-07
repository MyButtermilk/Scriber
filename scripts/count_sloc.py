"""Deterministic production SLOC counter for Scriber.

Counts non-blank, non-comment code lines across:
  - src/
  - Frontend/client/src/
  - Frontend/src-tauri/src/
  - native/

Excludes:
  - Blank lines, comments, and standalone Python docstrings
  - Tests (tests/, __tests__/, *.test.*, *.spec.*, *_test.rs, test_*.py)
  - Generated and vendored files (vendor/, third_party/, target/, dist/, *.generated.*, *.d.ts)
  - Translations/locales (Frontend/client/src/i18n/translations/, locales/)
"""

from __future__ import annotations

import argparse
import io
import json
import re
import tokenize
from collections import Counter
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]

DEFAULT_ROOTS = (
    "src",
    "Frontend/client/src",
    "Frontend/src-tauri/src",
    "native",
)

CODE_EXTS = frozenset({".py", ".ts", ".tsx", ".js", ".jsx", ".css", ".rs", ".c", ".cc", ".cpp", ".h", ".hpp"})

EXCLUDED_DIR_NAMES = frozenset(
    {
        "__pycache__",
        "node_modules",
        "target",
        "dist",
        "build",
        "tests",
        "__tests__",
        "test",
        "fixtures",
        "vendor",
        "third_party",
        "upstream",
    }
)


def exclusion_reason(rel: Path) -> str | None:
    parts = [part.lower() for part in rel.parts]
    name = rel.name.lower()
    for part in parts[:-1]:
        if part in EXCLUDED_DIR_NAMES:
            return f"dir:{part}"
    rel_posix = rel.as_posix().lower()
    if any(tok in rel_posix for tok in ("/i18n/locales/", "/i18n/catalogs/", "/i18n/translations/", "/locales/")):
        return "i18n"
    if re.search(r"/(de|en|catalog|translations)\.(ts|tsx|js|json)$", rel_posix) and "/i18n/" in rel_posix:
        return "i18n"
    if any(tok in name for tok in (".test.", ".spec.", ".stories.", ".generated.", ".min.")):
        return "test/gen"
    if name.endswith(".d.ts") or name.startswith("test_") or name.endswith("_test.rs") or name.endswith("_test.py"):
        return "test/dts"
    return None


def count_python_sloc(text: str) -> tuple[int, int]:
    phys = len(text.splitlines())
    code_lines: set[int] = set()
    try:
        tokens = list(tokenize.generate_tokens(io.StringIO(text).readline))
    except tokenize.TokenError:
        sloc = sum(1 for ln in text.splitlines() if ln.strip() and not ln.strip().startswith("#"))
        return phys, sloc

    prev_tok_type = tokenize.INDENT
    for tok_type, _tok_str, (sline, _), (eline, _), _ in tokens:
        if tok_type in (
            tokenize.NL,
            tokenize.NEWLINE,
            tokenize.INDENT,
            tokenize.DEDENT,
            tokenize.COMMENT,
            tokenize.ENCODING,
            tokenize.ENDMARKER,
        ):
            continue
        if tok_type == tokenize.STRING and prev_tok_type in (
            tokenize.INDENT,
            tokenize.NEWLINE,
            tokenize.DEDENT,
            tokenize.ENCODING,
        ):
            prev_tok_type = tok_type
            continue
        for ln in range(sline, eline + 1):
            code_lines.add(ln)
        prev_tok_type = tok_type
    return phys, len(code_lines)


def count_c_like_sloc(text: str, ext: str) -> tuple[int, int]:
    phys = len(text.splitlines())
    out_chars: list[str] = []
    i = 0
    n = len(text)
    in_block = False
    in_line = False
    in_string: str | None = None
    allow_line_comment = ext != ".css"

    while i < n:
        ch = text[i]
        nxt = text[i + 1] if i + 1 < n else ""
        if in_line:
            if ch == "\n":
                in_line = False
                out_chars.append("\n")
            i += 1
            continue
        if in_block:
            if ch == "*" and nxt == "/":
                in_block = False
                i += 2
            else:
                if ch == "\n":
                    out_chars.append("\n")
                i += 1
            continue
        if in_string is not None:
            out_chars.append(ch)
            if ch == "\\" and i + 1 < n:
                out_chars.append(nxt)
                i += 2
                continue
            if ch == in_string:
                in_string = None
            i += 1
            continue
        if ch == "/" and nxt == "*":
            in_block = True
            i += 2
            continue
        if allow_line_comment and ch == "/" and nxt == "/":
            in_line = True
            i += 2
            continue
        if ch in ('"', "'", "`") and not (ext == ".rs" and ch == "'"):
            in_string = ch
            out_chars.append(ch)
            i += 1
            continue
        out_chars.append(ch)
        i += 1

    sloc = sum(1 for ln in "".join(out_chars).splitlines() if ln.strip())
    return phys, sloc


def collect_sloc(repo_root: Path = REPO_ROOT, roots: tuple[str, ...] = DEFAULT_ROOTS) -> dict[str, object]:
    records: list[dict[str, object]] = []
    by_root: Counter[str] = Counter()
    by_root_phys: Counter[str] = Counter()
    excluded: Counter[str] = Counter()

    for root_str in roots:
        root_path = repo_root / root_str
        if not root_path.exists():
            continue
        for path in sorted(root_path.rglob("*")):
            if not path.is_file():
                continue
            ext = path.suffix.lower()
            if ext not in CODE_EXTS:
                continue
            rel = path.relative_to(repo_root)
            reason = exclusion_reason(rel)
            if reason is not None:
                excluded[reason] += 1
                continue
            text = path.read_text(encoding="utf-8", errors="replace")
            phys, sloc = count_python_sloc(text) if ext == ".py" else count_c_like_sloc(text, ext)
            records.append({"path": rel.as_posix(), "root": root_str, "ext": ext, "sloc": sloc, "phys": phys})
            by_root[root_str] += sloc
            by_root_phys[root_str] += phys

    records.sort(key=lambda r: (-int(r["sloc"]), str(r["path"])))
    over_limit = [r for r in records if int(r["sloc"]) > 1500]
    return {
        "total_files": len(records),
        "total_sloc": sum(int(r["sloc"]) for r in records),
        "total_phys": sum(int(r["phys"]) for r in records),
        "by_root_sloc": {r: by_root[r] for r in roots},
        "by_root_phys": {r: by_root_phys[r] for r in roots},
        "excluded_files": dict(excluded),
        "files_over_1500_sloc": len(over_limit),
        "over_1500": over_limit,
        "top_10": records[:10],
        "top_20": records[:20],
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Count Scriber production SLOC.")
    parser.add_argument("--json", action="store_true", help="Emit JSON summary.")
    parser.add_argument("--top", type=int, default=10, help="Number of top files to print (default: 10).")
    args = parser.parse_args()

    summary = collect_sloc()
    if args.json:
        print(json.dumps(summary, indent=2))
        return 0

    print(
        f"TOTAL SLOC: {summary['total_sloc']:,} "
        f"(phys={summary['total_phys']:,}, files={summary['total_files']}, "
        f"over_1500={summary['files_over_1500_sloc']})"
    )
    print("By root:")
    for root, sloc in summary["by_root_sloc"].items():
        phys = summary["by_root_phys"][root]
        print(f"  {root:26s} sloc={sloc:7,}  phys={phys:7,}")
    top_n = max(1, min(args.top, 20))
    print(f"Top {top_n} files:")
    for idx, rec in enumerate(summary["top_20"][:top_n], 1):
        flag = " [>1500]" if int(rec["sloc"]) > 1500 else ""
        print(f"  {idx:2d}. {int(rec['sloc']):6,} SLOC ({int(rec['phys']):6,} phys)  {rec['path']}{flag}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
