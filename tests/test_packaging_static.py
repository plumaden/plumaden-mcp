"""
Static packaging guards for the `plumaden-mcp` distribution.

Fast (pure AST, no build) so they run on every PR. The slow build-and-install
checks live in test_wheel_contents.py behind the `packaging` marker.
"""

import ast
import sys
import tomllib
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
PACKAGE_DIR = REPO_ROOT
MCP_SOURCE_DIRS = [REPO_ROOT / "src" / "plumaden_mcp"]

FORBIDDEN_ROOTS = {"django", "rest_framework", "celery", "psycopg", "pgvector"}

pytestmark = pytest.mark.unit


def _iter_source_files():
    for directory in MCP_SOURCE_DIRS:
        for path in sorted(directory.rglob("*.py")):
            if "tests" in path.parts or "__pycache__" in path.parts:
                continue
            yield path


def _imported_roots(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    roots: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            roots.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            # Relative imports (level > 0) stay inside the package.
            if node.level == 0 and node.module:
                roots.add(node.module.split(".")[0])
    return roots


def test_mcp_server_and_sdk_never_import_django():
    """This package runs on the user's machine and installs without Plumaden's
    server stack. A server-side import would only break for users once the wheel
    is on PyPI, so it is refused here.
    """
    offenders = []
    for path in _iter_source_files():
        bad = _imported_roots(path) & FORBIDDEN_ROOTS
        if bad:
            offenders.append(f"{path.relative_to(REPO_ROOT)} imports {sorted(bad)}")

    assert not offenders, "server-side imports leaked into the standalone package:\n" + "\n".join(
        offenders
    )


def test_declared_dependencies_cover_the_third_party_imports():
    """Every third-party import root must be a declared runtime dependency."""
    metadata = tomllib.loads((PACKAGE_DIR / "pyproject.toml").read_text())
    declared = {
        dep.split(">")[0].split("<")[0].split("=")[0].split("[")[0].strip().lower()
        for dep in metadata["project"]["dependencies"]
    }
    # Import root -> distribution name, where the two differ.
    root_to_dist = {
        "algosdk": "py-algorand-sdk",
        "urllib3": "requests",  # transitively guaranteed by requests
    }
    stdlib = set(sys.stdlib_module_names)

    missing = set()
    for path in _iter_source_files():
        for root in _imported_roots(path):
            if root in stdlib or root == "plumaden_mcp":
                continue
            dist = root_to_dist.get(root, root)
            if dist.lower() not in declared:
                missing.add(f"{root} (from {path.name})")

    assert not missing, f"undeclared runtime dependencies: {sorted(missing)}"


def test_version_has_one_source():
    """pyproject.toml reads the version from plumaden_mcp/__init__.py, and the SDK
    re-exports that same object, so the three can never disagree."""
    package = tomllib.loads((PACKAGE_DIR / "pyproject.toml").read_text())
    assert package["project"]["name"] == "plumaden-mcp"
    assert "version" in package["project"]["dynamic"]
    assert "version" not in package["project"]
    assert package["tool"]["hatch"]["version"]["path"] == "src/plumaden_mcp/__init__.py"
    assert package["project"]["requires-python"] == ">=3.11"

    import plumaden_mcp
    from plumaden_mcp import sdk

    assert sdk.__version__ is plumaden_mcp.__version__


def test_python_classifiers_match_the_ci_matrix():
    """Every Python version CI tests is advertised on PyPI, and nothing more."""
    import re

    pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    advertised = {
        c.rsplit(" :: ", 1)[1]
        for c in pyproject["project"]["classifiers"]
        if re.fullmatch(r"Programming Language :: Python :: 3\.\d+", c)
    }
    ci = (REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    matrix = re.search(r"python:\s*\[([^\]]*)\]", ci)
    assert matrix, "ci.yml has no python matrix"
    tested = {v.strip().strip("\"'") for v in matrix.group(1).split(",")}
    assert advertised == tested
