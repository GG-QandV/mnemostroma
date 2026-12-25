#!/usr/bin/env python3
# SPDX-License-Identifier: FSL-1.1-MIT
"""strip_logs_v2.py — removes log_event calls and their imports,
then copies the files from Repo A to Repo C for the public sync.

Handles single-line and multi-line calls:
    await log_event(ctx, "x", "y", {"k": v})
    await log_event(
        ctx, "x", "y", {
            "k": v,
        }
    )

Использование:
    # Проверить без записи:
    python scripts/strip_logs_v2.py --dry-run src/mnemostroma/tools/read.py

    # Стрипнуть и скопировать один файл:
    python scripts/strip_logs_v2.py src/mnemostroma/tools/read.py /path/to/repo-c/src/mnemostroma/tools/read.py

    # Стрипнуть и скопировать директорию (--dir также копирует non-.py ассеты:
    # systemd-юниты, JS расширения, JSON, .gitkeep — с пропуском кэша/мусора/A-only):
    python scripts/strip_logs_v2.py --dir src/mnemostroma/ /path/to/repo-c/src/mnemostroma/

    # Только .py, без копирования ассетов:
    python scripts/strip_logs_v2.py --dir src/mnemostroma/ /path/to/repo-c/src/mnemostroma/ --no-assets
"""
import sys
import re
import shutil
from pathlib import Path


def strip_log_events(source: str) -> tuple[str, int]:
    """Remove await log_event(...) calls and log_event imports.

    Использует счётчик скобок для корректной обработки многострочных вызовов.

    Returns:
        (result_source, removed_count)
    """
    lines = source.splitlines(keepends=True)
    result = []
    removed = 0
    i = 0

    # log_event may be imported under an alias (`as _le_stop`): look for that name too.
    names = {'log_event', '_log_event'} | set(re.findall(r'\blog_event\s+as\s+(\w+)', source))
    LOG_EVENT_RE = re.compile(
        r'^\s*(?:await\s+)?(?:' + '|'.join(sorted(map(re.escape, names))) + r')\s*\('
    )
    IMPORT_FROM_RE = re.compile(r'^(\s*from\s+\S+\s+import\s+)([^(#\n]+?)(\s*(?:#.*)?\n?)$')
    WRAPPER_OPEN_RE = re.compile(r'^\s*(?:await\s+)?[\w.]+\(\s*$')
    WRAPPER_CLOSE_RE = re.compile(r'^\s*\)\s*$')
    IMPORT_LOG_EVENT_RE = re.compile(r'^\s*import\s+.*\blog_event\b')

    while i < len(lines):
        line = lines[i]

        # Only log_event goes from `from ... import ...`; the rest (LogWriter and
        # others) is still needed after stripping.
        imp = IMPORT_FROM_RE.match(line)
        if imp:
            parts = [p.strip() for p in imp.group(2).split(',') if p.strip()]
            kept = [p for p in parts if p.split()[0] != 'log_event']
            if len(kept) != len(parts):
                removed += 1
                if kept:
                    result.append(imp.group(1) + ', '.join(kept) + imp.group(3))
                i += 1
                continue

        if IMPORT_LOG_EVENT_RE.match(line):
            removed += 1
            i += 1
            continue

        # Начало вызова log_event — считаем скобки до закрывающей )
        if LOG_EVENT_RE.match(line):
            depth = line.count('(') - line.count(')')
            removed += 1
            i += 1
            while depth > 0 and i < len(lines):
                depth += lines[i].count('(') - lines[i].count(')')
                removed += 1
                i += 1
            # `await asyncio.shield(\n log_event(...)\n)`: a wrapper without its
            # argument raises TypeError, so it goes together with the call.
            if (result and WRAPPER_OPEN_RE.match(result[-1])
                    and i < len(lines) and WRAPPER_CLOSE_RE.match(lines[i])):
                result.pop()
                i += 1
            continue

        result.append(line)
        i += 1

    return ''.join(result), removed


_BLOCK_HEADER_RE = re.compile(
    r'^(\s*)(if|elif|else|try|except|finally|with|for|while|def|class)\b.*:\s*$'
)


def _fix_empty_blocks(source: str) -> str:
    """Insert 'pass' after block headers that have no body.

    Needed because strip_log_events can leave 'if foo:' with nothing below it.
    """
    lines = source.splitlines(keepends=True)
    result = []
    i = 0
    while i < len(lines):
        line = lines[i]
        m = _BLOCK_HEADER_RE.match(line)
        if m:
            indent = m.group(1)
            # Look ahead: skip blank lines, check if next non-blank line
            # has indent <= current (i.e. block body is missing)
            j = i + 1
            while j < len(lines) and lines[j].strip() == '':
                j += 1
            # Determine if block has no body
            if j >= len(lines):
                # EOF — block is empty
                result.append(line)
                result.append(f"{indent}    pass\n")
                i += 1
                continue
            next_indent = len(lines[j]) - len(lines[j].lstrip())
            current_indent = len(indent)
            if next_indent <= current_indent:
                # Next real line is not indented further → empty block
                result.append(line)
                result.append(f"{indent}    pass\n")
                i += 1
                continue
        result.append(line)
        i += 1
    return ''.join(result)


def process_file(src: Path, dst: Path | None, dry_run: bool = False) -> int:
    """Стрипнуть src и записать в dst (или in-place если dst is None)."""
    source = src.read_text(encoding='utf-8')
    stripped, count = strip_log_events(source)
    if count:
        stripped = _fix_empty_blocks(stripped)

    if dry_run:
        if count:
            print(f"[dry-run] {src}: {count} вызов(ов) будет удалено")
        return count

    target = dst if dst is not None else src
    if dst is not None:
        target.parent.mkdir(parents=True, exist_ok=True)

    target.write_text(stripped, encoding='utf-8')

    if count:
        print(f"  stripped {count:>2} вызов(ов)  {src}{f' -> {dst}' if dst else ''}")
    else:
        if dst:
            shutil.copy2(src, dst)
            print(f"  copied             {src} -> {dst}")
    return count


_PRIVATE_MARKER_RE = re.compile(r'#\s*@mnemostroma-private')


def _check_private_markers(src_dir: Path) -> list[str]:
    """Scan for @mnemostroma-private markers. Return list of offending files."""
    offending: list[str] = []
    for f in sorted(src_dir.rglob('*.py')):
        text = f.read_text(encoding='utf-8')
        if _PRIVATE_MARKER_RE.search(text):
            offending.append(str(f.relative_to(src_dir)))
    return offending


# Non-.py ассеты при синке: копируются как есть, но не всё.
# .py обрабатывается strip_log_events отдельно.
_ASSET_SKIP_DIRS = frozenset({
    "__pycache__", ".git", ".mypy_cache", ".pytest_cache", ".ruff_cache",
    "node_modules", ".venv", "venv",
})
_ASSET_SKIP_NAMES = frozenset({".DS_Store", "Thumbs.db", "vitest.config.js"})


def _is_skipped_asset(rel: Path) -> bool:
    """True для кэша/мусора/дев-обвязки/A-only, которые в Repo C не попадают.

    Публичному пакету нужны рантайм-ассеты (systemd-юниты, JS расширения, JSON,
    py.typed), но не build-артефакты, не тесты и не внутренние спеки.
    """
    name = rel.name
    parts = rel.parts
    if name in _ASSET_SKIP_NAMES:
        return True
    if name.endswith((".pyc", ".pyo", ".bak", ".orig", ".rej", ".tmp")):
        return True
    if ".bak." in name:                       # upstream_router.py.bak.1783967339
        return True
    if name.endswith(".spec.md"):             # mcp_http_adapter.spec.md — A-only
        return True
    if name.startswith("SPEC") and name.endswith(".md"):
        return True
    if any(p.endswith(".egg-info") for p in parts):   # build-артефакт
        return True
    if "extension" in parts and "tests" in parts:     # дев-тесты расширения
        return True
    if "migrations" in parts:                 # *.sql нигде не читается рантаймом
        return True
    return False


def copy_assets(src_dir: Path, dst_dir: Path, dry_run: bool = False) -> int:
    """Копирует non-.py файлы дерева (юниты, JS, JSON, .gitkeep) из A в C.

    Нужно потому, что strip_log_events обрабатывает только *.py, а публичному
    пакету нужны и другие файлы: systemd-юниты (`cli/commands.py` ставит их из
    пакета), провайдеры браузерного расширения, config_default.json и т.п.
    Кэш, редакторский мусор, .bak и A-only *.spec.md пропускаются.
    """
    copied = 0
    for src_file in sorted(src_dir.rglob('*')):
        if not src_file.is_file():
            continue
        rel = src_file.relative_to(src_dir)
        if any(part in _ASSET_SKIP_DIRS for part in rel.parts):
            continue
        if rel.suffix == '.py':
            continue
        if _is_skipped_asset(rel):
            continue
        dst = dst_dir / rel
        if dry_run:
            print(f"[dry-run] copy asset {rel}")
        else:
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src_file, dst)
            print(f"  copied asset       {rel}")
        copied += 1
    return copied


def main():
    args = sys.argv[1:]
    dry_run = '--dry-run' in args
    assets_enabled = '--no-assets' not in args
    args = [a for a in args if a not in ('--dry-run', '--no-assets')]

    if not args:
        print(__doc__)
        sys.exit(1)

    total = 0
    assets = 0

    if '--dir' in args:
        idx = args.index('--dir')
        src_dir = Path(args[idx + 1])
        dst_dir = Path(args[idx + 2])

        # Проверка на private-маркеры перед sync
        offending = _check_private_markers(src_dir)
        if offending:
            print("ERROR: @mnemostroma-private markers found — refusing to sync to Repo C")
            for f in offending:
                print(f"  {f}")
            print("\nRemove or exclude these files before syncing.")
            sys.exit(1)

        for src_file in sorted(src_dir.rglob('*.py')):
            rel = src_file.relative_to(src_dir)
            total += process_file(src_file, dst_dir / rel, dry_run)

        if assets_enabled:
            assets = copy_assets(src_dir, dst_dir, dry_run)

    elif len(args) == 1:
        # Только dry-run / in-place strip
        p = Path(args[0])
        if p.is_dir():
            for f in sorted(p.rglob('*.py')):
                total += process_file(f, None, dry_run)
        else:
            total += process_file(p, None, dry_run)

    elif len(args) == 2:
        total += process_file(Path(args[0]), Path(args[1]), dry_run)

    else:
        print(__doc__)
        sys.exit(1)

    print(f"\nИтого удалено: {total} вызов(ов)")
    if assets_enabled:
        print(f"Итого скопировано ассетов: {assets}")
    if dry_run:
        print("(dry-run, файлы не изменены)")


if __name__ == '__main__':
    main()
