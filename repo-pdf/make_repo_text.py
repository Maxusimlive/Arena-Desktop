"""Bundle the whole repository into ONE plain-text file.

Every text file in the working tree (source, configs, docs, the analysis
prompt) is concatenated with a file-path header, so the result can be
handed to an AI as a single upload. Binary files, generated artifacts and
the delivered PDF/zip outputs are skipped.

Usage: python3 repo-pdf/make_repo_text.py
Output: repo-pdf/Arena-Desktop-full.txt
"""

import datetime
import pathlib
import subprocess

ROOT = pathlib.Path("/home/user/Arena-Desktop")
OUT = ROOT / "repo-pdf" / "Arena-Desktop-full.txt"

# Directories and files that are never part of the source bundle.
EXCLUDE_DIRS = {
    ".git", "dist", "build", "__pycache__", ".pytest_cache", ".mypy_cache",
    ".ruff_cache", ".code-review-graph", ".claude", ".venv", "node_modules",
    ".cache", ".local", ".next", ".nuxt", ".parcel-cache", ".playwright-cli",
    ".tox", ".turbo", ".svelte-kit", ".output", "out", "target", "coverage",
    "repo-pdf",
}
EXCLUDE_NAMES = {"Arena_desktop_v2026.1208.2_asar_sources.zip"}
EXCLUDE_SUFFIXES = {
    ".pdf", ".zip", ".ico", ".png", ".jpg", ".jpeg", ".gif", ".webp",
    ".exe", ".dll", ".so", ".dylib", ".bin", ".pyc", ".pyo", ".whl",
}

branch = subprocess.run(["git", "rev-parse", "--abbrev-ref", "HEAD"],
                        cwd=ROOT, capture_output=True, text=True).stdout.strip()
head = subprocess.run(["git", "rev-parse", "--short", "HEAD"],
                      cwd=ROOT, capture_output=True, text=True).stdout.strip()

SEP = "=" * 78


def is_text(path: pathlib.Path) -> bool:
    if path.suffix.lower() in EXCLUDE_SUFFIXES:
        return False
    try:
        data = path.read_bytes()
    except OSError:
        return False
    if b"\x00" in data[:8192]:          # quick binary sniff
        return False
    try:
        data.decode("utf-8")
        return True
    except UnicodeDecodeError:
        return False


parts = []
count = 0
bytes_total = 0

for path in sorted(ROOT.rglob("*")):
    if not path.is_file():
        continue
    rel = path.relative_to(ROOT)
    parts_rel = rel.parts
    if any(part in EXCLUDE_DIRS for part in parts_rel[:-1]):
        continue
    if rel.name in EXCLUDE_NAMES:
        continue
    if not is_text(path):
        continue
    text = path.read_text(encoding="utf-8")
    lines = text.count("\n") + 1
    header = f"# {rel}  ({lines:,} lines, {len(text):,} bytes)"
    parts.append(f"{SEP}\n{header}\n{SEP}\n\n{text.rstrip()}\n")
    count += 1
    bytes_total += len(text)

banner = (
    "Arena-Desktop — полный проект (весь репозиторий в одном текстовом файле)\n"
    f"branch : {branch}\n"
    f"commit : {head}\n"
    f"date   : {datetime.date.today().isoformat()}\n"
    f"files  : {count}\n"
    f"source bytes : {bytes_total:,}\n\n"
    "Содержимое: каждый файл начинается с заголовка '# <path>' и разделителя.\n"
    "Промпт анализа Direct-режима лежит в начале, под заголовком docs/PROMPT_DIRECT_MODE_ANALYSIS.md.\n"
)

OUT.parent.mkdir(parents=True, exist_ok=True)
OUT.write_text(banner + "\n".join(parts), encoding="utf-8")
print(f"files bundled : {count}")
print(f"text bytes    : {bytes_total:,}")
print(f"output        : {OUT} ({OUT.stat().st_size:,} bytes = "
      f"{OUT.stat().st_size / 1048576:.2f} MB)")
