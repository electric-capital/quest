"""Syntax validation for all Python source files in the project.

Walks the project tree and compiles every .py file in memory via Python's
built-in ``compile()`` (no .pyc disk writes or temp dirs), grouped by
top-level directory so syntax errors surface alongside the rest of the test
suite without creating hundreds of parametrized pytest items.
"""

from collections import defaultdict
import os
from pathlib import Path
import traceback

import pytest

PROJECT_ROOT = Path(__file__).parent.parent.resolve()

EXCLUDED_DIRS = {
    ".venv",
    "venv",
    "__pycache__",
    ".git",
    "node_modules",
    "data",
    ".pytest_cache",
    "devplans",
}


def _collect_python_files(root: Path = PROJECT_ROOT) -> list[Path]:
    """Walk ``root`` and return all .py files, excluding non-source dirs."""
    files = []
    for dirpath, dirs, filenames in os.walk(root):
        dirs[:] = [d for d in dirs if d not in EXCLUDED_DIRS]
        dirs.sort()
        for filename in sorted(filenames):
            if filename.endswith(".py"):
                files.append(Path(dirpath) / filename)
    return files


def _collect_python_file_groups(
    root: Path = PROJECT_ROOT,
) -> list[tuple[str, list[Path]]]:
    """Group all project .py files by top-level directory, sorted deterministically."""
    grouped: dict[str, list[Path]] = defaultdict(list)
    for filepath in _collect_python_files(root):
        rel = filepath.relative_to(root)
        group = rel.parts[0] if len(rel.parts) > 1 else "(root)"
        grouped[group].append(filepath)
    return sorted(grouped.items())


def _check_python_files(files: list[Path], root: Path = PROJECT_ROOT) -> list[str]:
    """Compile each file in memory and return formatted errors for all failures.

    Passing raw bytes to ``compile(..., dont_inherit=True)`` matches
    ``py_compile`` / ``SourceFileLoader.source_to_code``: PEP 263 coding
    cookies, UTF-8 BOMs, invalid UTF-8 bytes, null bytes, and syntax errors
    are all handled identically without writing ``.pyc`` files to disk.
    """
    errors: list[str] = []
    for filepath in files:
        try:
            source = filepath.read_bytes()
            compile(source, str(filepath), "exec", dont_inherit=True)
        except (SyntaxError, ValueError) as exc:
            rel = filepath.relative_to(root) if filepath.is_relative_to(root) else filepath
            detail = "".join(traceback.format_exception_only(type(exc), exc)).strip()
            errors.append(f"{rel}:\n{detail}")
    return errors


_python_file_groups = _collect_python_file_groups()


@pytest.mark.parametrize(
    ("group", "files"),
    _python_file_groups,
    ids=[group for group, _ in _python_file_groups],
)
def test_syntax(group: str, files: list[Path]) -> None:
    """Every .py file in the group must have valid Python syntax."""
    errors = _check_python_files(files)
    assert not errors, (
        f"Syntax errors in {group} ({len(errors)} file(s)):\n\n"
        + "\n\n".join(errors)
    )


def test_check_python_files_reports_all_errors(tmp_path: Path) -> None:
    """Verify encoding handling and that all broken files are reported together."""
    ok_utf8 = tmp_path / "ok_utf8.py"
    ok_utf8.write_bytes(b"x = 'caf\xc3\xa9'\n")

    ok_bom = tmp_path / "ok_bom.py"
    ok_bom.write_bytes(b"\xef\xbb\xbfx = 1\n")

    ok_latin1 = tmp_path / "ok_latin1.py"
    ok_latin1.write_bytes(b"# -*- coding: latin-1 -*-\ns = '\xe9'\n")

    bad_syntax = tmp_path / "bad_syntax.py"
    bad_syntax.write_bytes(b"def broken(:\n    pass\n")

    bad_utf8 = tmp_path / "bad_utf8.py"
    bad_utf8.write_bytes(b"s = '\xff'\n")

    bad_null = tmp_path / "bad_null.py"
    bad_null.write_bytes(b"x = 1\x00\n")

    assert _check_python_files([ok_utf8, ok_bom, ok_latin1], root=tmp_path) == []

    errors = _check_python_files(
        [ok_utf8, bad_syntax, ok_latin1, bad_utf8, bad_null],
        root=tmp_path,
    )
    assert len(errors) == 3
    assert any(e.startswith("bad_syntax.py:") for e in errors)
    assert any(e.startswith("bad_utf8.py:") for e in errors)
    assert any(e.startswith("bad_null.py:") for e in errors)
