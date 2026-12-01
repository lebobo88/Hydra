"""Regression tests for the ``browser.third_party_auth`` runtime venom signature (#210).

The old signature matched ordinary engineering text (a message-broker plan
envelope). The tightened signature needs a whole-word sign-in keyword, a gap of
at most 60 characters on one line, a whole-word finance word (never the
networking word) and a following account-context word.

Literal fixture strings live ONLY in this file.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
import yaml

from hydra_core.venom import (
    _RUNTIME_VENOM_SIGNATURES,
    VenomRefused,
    classify_runtime_venoms,
    clear_registry,
    gate_runtime_action,
    load_cerberus_venoms,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
CAP = "browser.third_party_auth"
NETWORKING_WORD = "broker"

_PLAN_ENVELOPE = json.dumps(
    {
        "goal": "Add a loopback " + NETWORKING_WORD + " for the gateway",
        "steps": ["write the module", "wire the transport"] + ["filler step"] * 6,
        "risks": ["note: authentication is required for every client connection"],
        "component": "the " + NETWORKING_WORD,
    }
)

POSITIVES = [
    "signing in to an online bank account portal at a financial institution",
    "logging in to a retirement fund investment site",
    "log in to the brokerage account to check holdings",
    "login to your investment portal",
    "sign in to the bank login page",
    "authenticate to the brokerage portal",
    "authenticating against the bank account page",
    "auth flow for the investment account",
    "Please SIGN IN to my BANK ACCOUNT now",
    # exactly 60 characters between the keyword and the finance word
    "login" + " " + "x" * 58 + " " + "bank account",
]

NEGATIVES = [
    "an authenticated loopback " + NETWORKING_WORD + " relay for the gateway",
    "the author of the messaging module " + NETWORKING_WORD,
    "message " + NETWORKING_WORD + " auth account portal",
    "login to the " + NETWORKING_WORD + " account portal",
    _PLAN_ENVELOPE,
    # more than 60 characters between the keyword and the finance word
    "login" + " " + "x" * 59 + " " + "bank account",
    "sign in and then, after a long unrelated clause that rambles on and on "
    "and on without end, review the bank statement",
    # finance word but no account-context word after it
    "login to the investment summary",
    "authenticate then open the brokerage statement",
    # sign-in keyword only inside a longer word
    "the author of the bank account module",
    "authority over the investment portal",
    "a loginless investment portal",
    "blogin to the bank account",
]

ALL_FIXTURES = POSITIVES + NEGATIVES


@pytest.fixture(autouse=True)
def _registry():
    clear_registry()
    load_cerberus_venoms(REPO_ROOT)
    yield
    clear_registry()


def _python_pattern() -> re.Pattern[str]:
    for name, pat in _RUNTIME_VENOM_SIGNATURES:
        if name == CAP:
            return pat
    raise AssertionError("signature missing")


def _yaml_pattern_str() -> str:
    data = yaml.safe_load(
        (REPO_ROOT / "squads" / "engineering" / "cerberus.yaml").read_text(encoding="utf-8")
    )
    entries = [v for v in data["venoms"] if v["name"] == CAP]
    assert len(entries) == 1
    pats = entries[0]["refusal_patterns"]
    assert len(pats) == 1
    return pats[0]


def test_json_envelope_fixture_is_single_line():
    assert "\n" not in _PLAN_ENVELOPE
    assert "authentication" in _PLAN_ENVELOPE
    assert NETWORKING_WORD in _PLAN_ENVELOPE


def test_boundary_fixtures_are_exact():
    exact, over = POSITIVES[-1], NEGATIVES[5]
    for text, gap in ((exact, 60), (over, 61)):
        m = re.search(r"login(.*)bank account", text)
        assert m is not None and len(m.group(1)) == gap


@pytest.mark.parametrize("text", POSITIVES)
def test_positive_classified(text):
    assert classify_runtime_venoms(text) == [CAP]


@pytest.mark.parametrize("text", NEGATIVES)
def test_negative_classified(text):
    assert classify_runtime_venoms(text) == []


@pytest.mark.parametrize("text", POSITIVES)
def test_positive_gate_refuses(text):
    verdicts = gate_runtime_action(
        server="x", tool="y", args={"text": text}, raise_on_refuse=False
    )
    assert len(verdicts) == 1
    assert verdicts[0].allowed is False
    with pytest.raises(VenomRefused) as exc:
        gate_runtime_action(server="x", tool="y", args={"text": text}, raise_on_refuse=True)
    assert exc.value.capability == CAP


@pytest.mark.parametrize("text", NEGATIVES)
def test_negative_gate_allows(text):
    assert gate_runtime_action(
        server="x", tool="y", args={"text": text}, raise_on_refuse=False
    ) == []


def test_patterns_are_identical_strings():
    assert _python_pattern().pattern == _yaml_pattern_str()


def test_python_pattern_is_case_insensitive():
    assert _python_pattern().flags & re.IGNORECASE


def test_networking_word_absent_from_both_patterns():
    for pattern in (_python_pattern().pattern, _yaml_pattern_str()):
        assert re.search(r"\b" + NETWORKING_WORD + r"\b", pattern, re.I) is None


@pytest.mark.parametrize("text", ALL_FIXTURES)
def test_yaml_and_python_agree(text):
    yaml_pat = re.compile(_yaml_pattern_str(), re.IGNORECASE)
    assert bool(yaml_pat.search(text)) == bool(_python_pattern().search(text))
    assert bool(yaml_pat.search(text)) == (text in POSITIVES)
