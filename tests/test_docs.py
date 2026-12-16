"""Documentation coverage: every module, class and function is documented."""

from __future__ import annotations

import ast
import re
from pathlib import Path

SOURCE = Path(__file__).resolve().parents[1] / "src" / "switchyard"
ROOT = Path(__file__).resolve().parents[1]
MODULE_MAP = ROOT / "docs" / "MODULES.md"


def test_source_has_docstrings_everywhere() -> None:
    missing: list[str] = []
    for path in sorted(SOURCE.rglob("*.py")):
        if "__pycache__" in path.parts:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        if not ast.get_docstring(tree):
            missing.append(f"{path.name}: module")
        for node in ast.walk(tree):
            if isinstance(
                node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)
            ) and not ast.get_docstring(node):
                missing.append(f"{path.name}:{node.lineno} {node.name}")
    assert not missing, "undocumented code:\n" + "\n".join(missing)


def test_module_map_lists_every_module() -> None:
    text = MODULE_MAP.read_text(encoding="utf-8")
    modules = sorted(
        f"`{path.with_suffix('').relative_to(SOURCE).as_posix()}.py`"
        for path in SOURCE.rglob("*.py")
        if path.name != "__init__.py"
    )
    missing = [module for module in modules if module not in text]
    assert not missing, f"add these modules to docs/MODULES.md: {missing}"


def test_module_map_test_links_exist() -> None:
    text = MODULE_MAP.read_text(encoding="utf-8")
    referenced = set(re.findall(r"`tests/(test_[a-z_]+\.py)`", text))
    missing = sorted(name for name in referenced if not (ROOT / "tests" / name).exists())
    assert not missing, f"docs/MODULES.md names missing test files: {missing}"
