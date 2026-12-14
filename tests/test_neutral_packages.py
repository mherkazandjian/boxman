"""Code moved out of ``providers/libvirt`` because it is not libvirt's
imports no provider, so another VM provider can use it without loading
libvirt's package."""

import ast
import pathlib

import boxman

ROOT = pathlib.Path(boxman.__file__).parent
NEUTRAL = ("images", "guest_identity.py", "utils")


def test_neutral_code_imports_no_provider():
    found = []
    for name in NEUTRAL:
        path = ROOT / name
        for module in [path] if path.is_file() else sorted(path.rglob("*.py")):
            for node in ast.walk(ast.parse(module.read_text())):
                if isinstance(node, ast.ImportFrom):
                    names = [f"{node.module or ''}.{alias.name}"
                             for alias in node.names]
                elif isinstance(node, ast.Import):
                    names = [alias.name for alias in node.names]
                else:
                    continue
                found += [f"{module.relative_to(ROOT)}:{node.lineno} {imported}"
                          for imported in names
                          if "providers" in imported.split(".")]
    assert found == []
