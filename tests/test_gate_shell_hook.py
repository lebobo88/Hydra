"""Hydra#97 (W3.4): the gate-clearing shell guard hook, run as a subprocess."""
from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
HOOK = ROOT / "plugins" / "hydra" / "hooks" / "hydra_gate_shell.py"
FIX = Path(__file__).parent / "fixtures" / "pretooluse_shell"
BS = "\\"  # a single backslash
U = "-".join(["11111111", "2222", "3333", "4444", "555555555555"])  # a workflow-id-shaped uuid


def _run(raw: str | bytes) -> subprocess.CompletedProcess:
    data = raw.encode() if isinstance(raw, str) else raw
    return subprocess.run([sys.executable, "-I", str(HOOK)], input=data,
                          capture_output=True, timeout=30)


def _payload(tool_name: str | None, command: str) -> str:
    p = json.loads((FIX / "bash_base.json").read_text(encoding="utf-8"))
    if tool_name is None:
        del p["tool_name"]
    else:
        p["tool_name"] = tool_name
    p["tool_input"]["command"] = command
    return json.dumps(p)


BASH_DENY = [
    "hydra tool call hydra_control hydra.workflow.resume '{}'",
    f"hydra resume {U} --action approve --gate-only",
    f"hydra approve {U}",
    f"hydra-cli resume {U} --action approve",
    f"python -m hydra_core.cli resume {U} --action approve",
    f"hydra budget {U} --set 250",
    f"hydra budget {U} --se 250",
    "cd x && hydra tool call eights eights.evolution.approve '{}'",
    f'"C:/py/python.exe" -m hydra_core.cli approve {U}',
    "hydra tool call $S $T -",
    "hydra capability mint --server s --tool t",
    "hydra operator-key init --generate",
    f"echo $(hydra approve {U})",
    f"bash -c 'hydra approve {U}'",
    f"hydra approve {U}; echo done",
    f"hydra 'approve {U}",  # unparsable quoting around a hydra form
    f"hydra re{BS}sume {U}",  # backslash escape outside quotes
    f"h{BS}ydra resume {U}",
    f"hydra {BS}\nresume {U}",  # backslash-newline continuation
    f'hydra "re{BS}\nsume" {U}',
    f"2>/dev/null hydra resume {U}",  # redirection before the program
    f">/dev/null 2>&1 hydra approve {U}",
    f"hydra resume {U} 2>&1",
    f"&>/dev/null hydra approve {U}",
    f">|/tmp/x hydra approve {U}",
    f"</dev/null hydra approve {U}",
    f">> log.txt hydra approve {U}",
    f"2>&1 hydra approve {U}",
    f"echo 'x; hydra resume {U}",  # unparsable, mentions hydra after normalization
    f"h{BS}ydra re{BS}sume 'x {U}",
]
# Attached redirections (fix 1) and comments (fix 2): valid in both dialects.
BOTH_DENY = [
    f"hydra>/dev/null resume {U}",
    f"hydra resume {U} 2>/dev/null",
    f"hydra resume {U}2>/dev/null",  # digits stay in the id; still a resume
    f"hydra>>log approve {U}",
    f"hydra</dev/null approve {U}",
    f"hydra 2>&1 resume {U}",
    f"echo ok; hydra resume {U} # note",
    f"echo 'a#b'; hydra approve {U}",
    f"echo ok # c\nhydra resume {U}",  # a comment ends at the line end
    f"echo a#b; hydra resume {U}",
]
BOTH_ALLOW = [
    f"echo ok # ; hydra resume {U}",
    "echo a#b",
    f"echo ok # hydra approve {U}\ngit status",
    "python3>/dev/null -c pass",
    # Digits glued to a word stay in the word (not an fd prefix).
    f"hydra2>&1 resume {U}",  # program is hydra2
    f"hydra resume2>/dev/null {U}",
    f"hydra2>/dev/null resume {U}",
    f"hydra approve2>&1 {U}",
]
BASH_ALLOW = [
    f"hydra status {U}",
    "hydra tool list",
    f"hydra budget {U}",
    "hydra tool call pp_harness record_attempt '{}'",
    "python -m hydra_core.cli squads",
    "git status",
    "echo resume",
    "echo 'unterminated",  # unparsable but no hydra form: allowed
    "cat > \"C:/x/notes.md\" <<'EOF'\ndon't stop; it's fine\nEOF",
    "git log --oneline -3 2>&1 | tail -1",
    f"python -m hydra_core.cli step {U} 2>&1 | grep -E '\"state\"'",
    "python -m pytest -q tests/test_a*.py 2>&1 | tail -3",
    "GH_TOKEN=\"$(gh auth token --user x)\" gh issue list -R o/r --search \"hydra resume\"",
    f"python -m hydra_core.cli submit-host-result {U} --run-id R --call-key K --result f.md",
    "echo 'it''s",  # unparsable, no hydra: allowed
]
PS_DENY = [
    f'& "C:\\py\\python.exe" -m hydra_core.cli resume {U}',
    f"cd x; hydra approve {U}",
    f"Get-Date | hydra-cli resume {U} --action approve",
    "& 'C:\\Program Files\\hydra\\plugins\\hydra\\bin\\hydra.cmd' tool call hydra_control hydra.workflow.resume '{}'",
    "hydra.ps1 operator-key init --generate",
    f"cd x && hydra approve {U}",
    f"Get-Date\nhydra approve {U}",
    f"Write-Output $(hydra approve {U})",
    f"hydra `\nresume {U}",  # backtick-newline continuation
    f"hydra `\r\nresume {U}",
    f"hydra res`ume {U}",  # backtick escape
    f"h`ydra approve {U}",
    f"2>$null hydra resume {U}",
    f"*>&1 hydra approve {U}",
    f">$null hydra approve {U}",
    f"hydra resume {U} 2>&1",
    f">/dev/null 2>&1 hydra approve {U}",
    f"Write-Output 'x; hydra resume {U}",
]
PS_ONLY_DENY = [
    f"hydra*>$null resume {U}",
    f"hydra*>&1 approve {U}",
    f"<# c #> hydra approve {U}",
    f"<# a\nb #> hydra approve {U}",
    f"<# x #> echo ok; hydra resume {U}",
]
PS_ONLY_ALLOW = [
    f"hydra resume2>" + "$" + f"null {U}",
    f"<# ; hydra resume {U} #> Get-Date",
    f"<# a\nhydra resume {U}\n#> Get-Date",
]
PS_ALLOW = [
    f"hydra status {U}",
    "hydra tool list",
    "Get-ChildItem; git status",
    "Write-Output resume",
    "git log --oneline -3 2>&1 | Select-Object -Last 1",
    "Write-Output 'unterminated",
]


@pytest.mark.parametrize("tool,cmd", [("Bash", c) for c in BASH_DENY + BOTH_DENY]
                         + [("PowerShell", c) for c in PS_DENY + BOTH_DENY + PS_ONLY_DENY]
                         + [(None, "hydra approve x"), ("Weird", "hydra approve x")])
def test_denies(tool, cmd):
    r = _run(_payload(tool, cmd))
    assert r.returncode == 2, (tool, cmd, r.stderr)
    assert b"ask the operator" in r.stderr.lower()
    assert U.encode() not in r.stderr and b"hydra approve" not in r.stderr


@pytest.mark.parametrize("tool,cmd", [("Bash", c) for c in BASH_ALLOW + BOTH_ALLOW]
                         + [("PowerShell", c) for c in PS_ALLOW + BOTH_ALLOW + PS_ONLY_ALLOW])
def test_allows(tool, cmd):
    r = _run(_payload(tool, cmd))
    assert r.returncode == 0, (tool, cmd, r.stderr)


@pytest.mark.parametrize("name", ["malformed.json", "missing_tool_input.json"])
def test_bad_payloads_fail_closed(name):
    assert _run((FIX / name).read_bytes()).returncode == 2


@pytest.mark.parametrize("raw", [b"", b"[]", b"\xff\xfe"])
def test_garbage_stdin_fails_closed(raw):
    assert _run(raw).returncode == 2


def _hook_module():
    spec = importlib.util.spec_from_file_location("hydra_gate_shell_under_test", HOOK)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_mirror_matches_real_table():
    from hydra_core import gate_clearing

    real = {k for k, v in gate_clearing.GATE_CLEARING.items() if v.kind == "gate_clearing"}
    assert real and _hook_module().GATE_CLEARING_TOOLS == real


def test_hook_imports_nothing_from_hydra_core():
    assert "hydra_core" not in "\n".join(
        ln for ln in HOOK.read_text(encoding="utf-8").splitlines() if ln.startswith(("import ", "from "))
    )


def test_hooks_json_registers_fail_closed():
    pre = json.loads((ROOT / "plugins/hydra/hooks/hooks.json").read_text(encoding="utf-8"))["hooks"]["PreToolUse"]
    matchers = [g["matcher"] for g in pre if "matcher" in g]
    assert "Bash|PowerShell" not in matchers
    for name in ("Bash", "PowerShell"):
        groups = [g for g in pre if g.get("matcher") == name]
        assert len(groups) == 1, name
        guard = [h for h in groups[0]["hooks"] if "hydra_gate_shell.py" in h["command"]]
        assert len(guard) == 1 and guard[0]["onFailure"] == "block", name
    bash = next(g for g in pre if g.get("matcher") == "Bash")
    assert any(h["command"].endswith('hydra-block-bash-writes.ps1"') for h in bash["hooks"])
