"""
Built-wheel tests for the `plumaden-mcp` distribution.

These run against a wheel installed into a clean virtualenv, not the repo
checkout. Importing from the checkout would pass even if the wheel forgot a
file, which is exactly the failure this is here to catch.

Slow (a wheel build plus a venv), so they carry the `packaging` marker and are
deselected by default:

    uv run pytest -m packaging
"""

import json
import os
import subprocess
import sys
import venv
import zipfile
from pathlib import Path

import pytest

PACKAGE_DIR = Path(__file__).resolve().parents[1]

pytestmark = pytest.mark.packaging


@pytest.fixture(scope="module")
def installed_wheel(tmp_path_factory):
    """Build the wheel and install it into a throwaway venv."""
    # These tests are deselected by default, so getting here means someone asked
    # for the `packaging` marker by name. Skipping on a missing tool would answer
    # that request with "5 skipped" — which reads as green while nothing was
    # verified, and is how a broken wheel would reach PyPI unnoticed.
    try:
        import build  # noqa: F401
    except ImportError:
        pytest.fail(
            "The `build` package is required to exercise the wheel. "
            "Install the dev group with `uv sync` or run `pip install build`.",
            pytrace=False,
        )

    dist = tmp_path_factory.mktemp("dist")
    subprocess.run(
        [sys.executable, "-m", "build", "--wheel", "--outdir", str(dist)],
        cwd=PACKAGE_DIR,
        check=True,
        capture_output=True,
    )
    wheels = list(dist.glob("*.whl"))
    assert len(wheels) == 1, f"expected one wheel, got {wheels}"

    env_dir = tmp_path_factory.mktemp("venv")
    venv.create(env_dir, with_pip=True)
    bin_dir = env_dir / ("Scripts" if os.name == "nt" else "bin")
    python = bin_dir / ("python.exe" if os.name == "nt" else "python")

    subprocess.run(
        [str(python), "-m", "pip", "install", "--quiet", str(wheels[0])],
        check=True,
        capture_output=True,
    )
    return {"python": python, "wheel": wheels[0], "bin_dir": bin_dir}


def _run(python, code):
    # cwd outside the repo so an accidental import of the checkout can't mask a
    # missing file in the wheel.
    result = subprocess.run(
        [str(python), "-c", code], capture_output=True, text=True, cwd=str(Path.home())
    )
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


def test_wheel_imports_without_the_repo(installed_wheel):
    out = _run(
        installed_wheel["python"],
        "import plumaden_mcp.server as s, plumaden_mcp.sdk as sdk;"
        "print(s.TOOL_POST, sdk.PlumadenClient.__name__)",
    )
    assert out == "plumaden_post PlumadenClient"


def test_wheel_ships_the_mit_license(installed_wheel):
    """Publishing under a declared license without shipping its text is a defect."""
    with zipfile.ZipFile(installed_wheel["wheel"]) as zf:
        licenses = [n for n in zf.namelist() if "LICENSE" in n.upper()]
        assert licenses, "wheel declares MIT but ships no LICENSE file"
        text = zf.read(licenses[0]).decode()

    assert "MIT License" in text


def test_wheel_has_no_django(installed_wheel):
    out = _run(
        installed_wheel["python"],
        "import importlib.util as u; print(u.find_spec('django') is None)",
    )
    assert out == "True"


def test_wheel_ships_the_publishing_guide(installed_wheel):
    """Package data is the classic thing a wheel silently drops."""
    out = _run(
        installed_wheel["python"],
        "from plumaden_mcp.server import load_publishing_guide, "
        "_PUBLISHING_GUIDE_FALLBACK as fb;"
        "g = load_publishing_guide();"
        "print(g != fb and g.startswith('# Publishing to Plumaden'))",
    )
    assert out == "True"


def test_wheel_exposes_every_tool(installed_wheel):
    """A dropped module would surface as a shrunken tool list, not an ImportError."""
    out = _run(
        installed_wheel["python"],
        "import plumaden_mcp.server as s, json;"
        "print(json.dumps(sorted(v for k, v in vars(s).items() "
        "if k.startswith('TOOL_') and isinstance(v, str))))",
    )
    tools = json.loads(out)
    assert "plumaden_post" in tools
    assert "plumaden_subscribe_tribe" in tools
    assert "plumaden_upload_image" in tools
    assert len(tools) >= 22


def test_wheel_installs_no_top_level_plumaden_package(installed_wheel):
    """The import package is plumaden_mcp. A top-level ``plumaden`` package would
    shadow, or be shadowed by, Plumaden's own server project in any environment
    that has both."""
    with zipfile.ZipFile(installed_wheel["wheel"]) as zf:
        roots = {n.split("/")[0] for n in zf.namelist() if not n.endswith(".dist-info/")}
    assert "plumaden" not in roots
    assert "plumaden_mcp" in roots


def test_console_script_is_installed(installed_wheel):
    script = installed_wheel["bin_dir"] / (
        "plumaden-mcp.exe" if os.name == "nt" else "plumaden-mcp"
    )
    assert script.exists(), "the plumaden-mcp entry point is missing from the wheel"
