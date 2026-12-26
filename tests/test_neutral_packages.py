"""Code moved out of ``providers/libvirt`` because it is not libvirt's
imports no provider, so another VM provider can use it without loading
libvirt's package; and what it defines is imported from it."""

import ast
import pathlib

import boxman

ROOT = pathlib.Path(boxman.__file__).parent
NEUTRAL = ("hostnet", "images", "guest_identity.py", "project_context.py",
           "utils")


def _modules(names):
    for name in names:
        path = ROOT / name
        yield from [path] if path.is_file() else sorted(path.rglob("*.py"))


def _dotted(module):
    parts = module.relative_to(ROOT).with_suffix("").parts
    return ".".join(("boxman",) + parts).removesuffix(".__init__")


def _defined(module):
    """The names *module* defines at its top level."""
    names = set()
    for node in ast.parse(module.read_text()).body:
        if isinstance(node, (ast.FunctionDef, ast.ClassDef)):
            names.add(node.name)
        targets = (node.targets if isinstance(node, ast.Assign)
                   else [node.target] if isinstance(node, ast.AnnAssign) else [])
        names |= {target.id for target in targets if isinstance(target, ast.Name)}
    return names


def test_neutral_code_imports_no_provider():
    found = []
    for module in _modules(NEUTRAL):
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


def test_a_neutral_name_is_imported_from_its_home():
    """Not through a module that imported it: a provider module that still
    uses a moved name would go on serving it from the old path."""
    defined = {_dotted(module): _defined(module)
               for module in ROOT.rglob("*.py")}
    home = {}
    for module in _modules(NEUTRAL):
        for name in defined[_dotted(module)]:
            home.setdefault(name, set()).add(_dotted(module))
    found = []
    for module in sorted(ROOT.rglob("*.py")):
        package = _dotted(module).rpartition(".")[0]
        if module.name == "__init__.py":
            package = _dotted(module)
        for node in ast.walk(ast.parse(module.read_text())):
            if not isinstance(node, ast.ImportFrom):
                continue
            source = node.module or ""
            if node.level:
                base = package.split(".")[:len(package.split(".")) - node.level + 1]
                source = ".".join(base + ([source] if source else []))
            found += [f"{module.relative_to(ROOT)}:{node.lineno} "
                      f"{alias.name} from {source}"
                      for alias in node.names
                      if alias.name in home and source.startswith("boxman.")
                      and source not in home[alias.name]
                      and alias.name not in defined.get(source, ())]
    assert found == []
