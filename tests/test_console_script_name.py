"""Hydra#215: the pip console script must not shadow the plugin launcher `hydra`."""

import tomllib
from pathlib import Path

_PYPROJECT = Path(__file__).resolve().parent.parent / "pyproject.toml"


def _scripts() -> dict[str, str]:
    with _PYPROJECT.open("rb") as fh:
        data = tomllib.load(fh)
    return data["project"]["scripts"]


def test_pip_console_script_is_hydra_cli_not_hydra() -> None:
    scripts = _scripts()
    assert "hydra" not in scripts
    assert scripts["hydra-cli"] == "hydra_core.cli:main"
