"""Hydra#217: `hydra budget <wf> --set` refuses a no-key caller state-free."""
from __future__ import annotations

import argparse
import json
from unittest.mock import MagicMock
from uuid import uuid4

import pytest

from hydra_core import cli


@pytest.fixture
def no_key(monkeypatch, tmp_path):
    monkeypatch.setenv("HYDRA_HOME", str(tmp_path / "home"))  # no key file here
    monkeypatch.delenv("HYDRA_OPERATOR_KEY", raising=False)
    built: list = []

    def fake_build(*a, **k):
        built.append((a, k))
        return MagicMock()

    monkeypatch.setattr("hydra_core.supervisor.build_supervisor", fake_build)
    return built


def _args(tmp_path, wf, set_usd):
    return argparse.Namespace(
        project=str(tmp_path), workflow_id=wf, set_usd=set_usd, operator=None)


def test_set_without_key_refused_before_build_supervisor(no_key, tmp_path, capsys):
    wf = str(uuid4())
    rc = cli._cmd_budget(_args(tmp_path, wf, "250"))
    captured = capsys.readouterr()
    assert rc == 1
    body = json.loads(captured.err)
    assert body["ok"] is False
    assert body["error"] == "operator_identity_required"
    assert body["workflow_id"] == wf
    assert "hydra operator-key init" in body["message"]
    assert captured.out == ""
    assert no_key == []


def test_read_only_budget_not_refused_by_precheck(no_key, tmp_path, capsys):
    wf = str(uuid4())
    cli._cmd_budget(_args(tmp_path, wf, None))
    assert len(no_key) == 1  # build_supervisor was reached
    assert "operator_identity_required" not in capsys.readouterr().err
