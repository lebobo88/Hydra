"""Gateway tool references are 'paired, not absent' (Hydra#272 S4).

A gateway tool reaches the host under the gateway form and the plugin form (see
``hydra_core.tool_names``). Anything that names one form must name, or match,
the other. Each file type walked here has its own supported forms and check.

Out of scope (non-goals): names assembled by concatenation or f-strings, and
files outside the paths listed in ``_targets``.
"""
from __future__ import annotations

import importlib.util
import json
import re
import shutil
from pathlib import Path

import pytest
import yaml

from hydra_core import tool_names
from hydra_core.toolshed import build_default_shed

REPO = Path(__file__).resolve().parent.parent
HOOKS_REL = Path("plugins/hydra/hooks")
AGENTS_REL = Path("plugins/hydra/agents")
COV_REL = Path("covenant")
SETTINGS_REL = Path(".claude/settings.json")

_GW = tool_names.GATEWAY_PREFIX
_PLUGIN = tool_names.plugin_prefix("hydra")

#: A literal gateway name (or bare prefix, template, glob) in free text.
_LITERAL = re.compile(
    r"mcp__(?P<plugin>plugin_[A-Za-z0-9-]+(?:_[A-Za-z0-9-]+)*_)?"
    r"hydra_gateway__(?P<rest>[A-Za-z0-9_*{}<>-]*)")
#: A permission entry: an exact name, a glob, or the server-level rule.
_PERMISSION = re.compile(
    r"^mcp__(?P<plugin>plugin_[A-Za-z0-9-]+(?:_[A-Za-z0-9-]+)*_)?"
    r"hydra_gateway(?P<rest>(?:__.*)?)$")
_PLAIN_MATCHER = re.compile(r"^[A-Za-z0-9_|]+$")
_MIRROR = re.compile(r"^GATEWAY_PREFIX_RE\b[^\n=]*=", re.MULTILINE)


def _sanitise(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9_-]", "_", name)


_PROBES = sorted({
    (server, _sanitise(entry.name))
    for server, entries in build_default_shed()._catalog.items()
    for entry in entries
})


# ------------------------------------------------------------- pairing core


def _unpaired(refs: list[tuple[str, str | None, str]]) -> list[str]:
    """``refs`` are ``(text, plugin_segment_or_None, rest)``. Return one message
    per name whose twin is absent from the same collection."""
    gateway = {rest for _, plugin, rest in refs if plugin is None}
    hydra = {rest for _, plugin, rest in refs if plugin == "plugin_hydra_"}
    out: dict[str, str] = {}
    for text, plugin, rest in refs:
        if plugin is None and rest not in hydra:
            out[text] = f"{text} has no plugin twin"
        elif plugin is not None and rest not in gateway:
            out[text] = f"{text} has no gateway twin"
    return [out[k] for k in sorted(out)]


def _refs(pattern: re.Pattern[str], names) -> list[tuple[str, str | None, str]]:
    return [
        (m.group(0), m.group("plugin"), m.group("rest"))
        for name in names
        for m in pattern.finditer(name)
    ]


# ------------------------------------------------------------- per file type


def _matcher_problem(matcher: str) -> str | None:
    """Probe one hooks.json matcher, following the documented matcher rule."""
    if _PLAIN_MATCHER.match(matcher):  # exact-name list
        problems = _unpaired(_refs(_PERMISSION, matcher.split("|")))
        return "; ".join(problems) or None
    rx = re.compile(matcher)

    def hits(prefix: str) -> set[tuple[str, str]]:
        return {(s, t) for s, t in _PROBES if rx.search(f"{prefix}{s}__{t}")}

    forms = {
        "gateway": hits(_GW),
        "plugin 'hydra'": hits(_PLUGIN),
        "other plugin": hits(tool_names.plugin_prefix("other-x")),
    }
    fired = set().union(*forms.values())
    if fired:
        missed = [form for form, got in forms.items() if got != fired]
        return f"misses the {', '.join(missed)} form" if missed else None
    # A direct-only matcher is fine; one that matches nothing cannot be judged.
    return None if hits("mcp__") else "fires on no probe name"


def check_hooks_json(path: Path) -> list[str]:
    hooks = json.loads(path.read_text(encoding="utf-8"))["hooks"]
    out = []
    for event, groups in hooks.items():
        for group in groups:
            matcher = group.get("matcher", "")
            if "mcp__" not in matcher:
                continue
            problem = _matcher_problem(matcher)
            if problem:
                out.append(f"{event} matcher {matcher!r} {problem}")
    return out


def check_agent_md(path: Path) -> list[str]:
    """Frontmatter ``tools:`` entries and body prose are checked separately:
    a twin in prose does not grant a tool."""
    text = path.read_text(encoding="utf-8")
    front, body = "", text
    if text.startswith("---"):
        _, front, body = text.split("---", 2)
    tools = (yaml.safe_load(front) or {}).get("tools") or []
    if isinstance(tools, str):
        tools = tools.split(",")
    entries = [str(t).strip() for t in tools]
    return (
        [f"tools: {p}" for p in _unpaired(_refs(_PERMISSION, entries))]
        + [f"body: {p}" for p in _unpaired(_refs(_LITERAL, [body]))]
    )


def check_script(path: Path) -> list[str]:
    """``.ps1`` / ``.py``: paired literals, unless the file matches both forms
    through the shared fragment or the hook's mirrored constant."""
    text = path.read_text(encoding="utf-8-sig")
    if tool_names.GATEWAY_PREFIX_FRAGMENT in text or _MIRROR.search(text):
        return []
    return _unpaired(_refs(_LITERAL, [text]))


def check_cov(path: Path) -> list[str]:
    return _unpaired(_refs(_LITERAL, [path.read_text(encoding="utf-8")]))


def check_settings(path: Path) -> list[str]:
    """Each permission array pairs within itself: a ``deny`` twin sitting in
    ``allow`` is not a pair."""
    perms = json.loads(path.read_text(encoding="utf-8")).get("permissions") or {}
    return [
        f"permissions.{key}: {p}"
        for key in ("allow", "deny", "ask")
        for p in _unpaired(_refs(_PERMISSION, perms.get(key) or []))
    ]


def check_name_set(names) -> list[str]:
    """A generated set, checked by value."""
    return _unpaired(_refs(_PERMISSION, names))


# ------------------------------------------------------------------ scanner


def _targets(root: Path) -> list[tuple[Path, object]]:
    hooks = root / HOOKS_REL
    return (
        [(hooks / "hooks.json", check_hooks_json)]
        + [(p, check_agent_md) for p in sorted((root / AGENTS_REL).glob("*.md"))]
        + [(p, check_script) for p in sorted(hooks.glob("*.ps1"))]
        + [(p, check_script) for p in sorted(hooks.glob("*.py"))]
        + [(p, check_cov) for p in sorted((root / COV_REL).glob("*.cov"))]
        + [(root / SETTINGS_REL, check_settings)]
    )


def _hook_readonly_names() -> frozenset[str]:
    spec = importlib.util.spec_from_file_location(
        "hydra_hook_prefix_scanner", REPO / HOOKS_REL / "hydra_hook.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.READONLY_TOOL_NAMES


def scan(root: Path, generated=None) -> list[str]:
    """Every offender under ``root``, each prefixed with its file (or set)."""
    out = [
        f"{path.relative_to(root).as_posix()}: {problem}"
        for path, check in _targets(root)
        for problem in check(path)
    ]
    names = _hook_readonly_names() if generated is None else generated
    out += [f"hydra_hook.READONLY_TOOL_NAMES: {p}" for p in check_name_set(names)]
    return out


def assert_paired(offenders: list[str]) -> None:
    assert not offenders, "unpaired gateway references:\n" + "\n".join(offenders)


# -------------------------------------------------------------- live tree


def test_repo_gateway_references_are_paired():
    assert_paired(scan(REPO))


def test_scanner_walks_every_surface():
    """Guards against a glob that silently matches nothing."""
    walked = {p.relative_to(REPO).as_posix() for p, _ in _targets(REPO)}
    for rel in (
        "plugins/hydra/hooks/hooks.json",
        "plugins/hydra/agents/judge-same-vendor.md",
        "plugins/hydra/hooks/hydra-route-directive.ps1",
        "plugins/hydra/hooks/hydra_hook.py",
        "covenant/plan.cov",
        "covenant/plan-author.cov",
        ".claude/settings.json",
    ):
        assert rel in walked, rel
    hooks = json.loads((REPO / HOOKS_REL / "hooks.json").read_text(encoding="utf-8"))
    assert any("mcp__" in g.get("matcher", "") for g in hooks["hooks"]["PreToolUse"])
    assert any(n.startswith(_GW) for n in _hook_readonly_names())


def test_covenant_names_no_gateway_tool():
    covs = sorted((REPO / COV_REL).glob("*.cov"))
    assert covs
    for path in covs:
        assert not _LITERAL.findall(path.read_text(encoding="utf-8")), path.name


# -------------------------------------------------------------- mutations


@pytest.fixture
def tree(tmp_path: Path) -> Path:
    """Temp copy of exactly the files the scanner walks."""
    for path, _ in _targets(REPO):
        dest = tmp_path / path.relative_to(REPO)
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(path, dest)
    assert scan(tmp_path) == []
    return tmp_path


def _replace(path: Path, old: str, new: str) -> None:
    text = path.read_text(encoding="utf-8")
    assert text.count(old) == 1, (path.name, old)
    path.write_text(text.replace(old, new), encoding="utf-8")


def _append(path: Path, extra: str) -> None:
    path.write_text(path.read_text(encoding="utf-8") + extra, encoding="utf-8")


def _sole_offender(offenders: list[str], *needles: str) -> None:
    assert len(offenders) == 1, offenders
    for needle in needles:
        assert needle in offenders[0], offenders
    with pytest.raises(AssertionError, match="unpaired gateway references"):
        assert_paired(offenders)


def test_m1_gateway_only_hooks_matcher(tree):
    stamp = "^" + tool_names.GATEWAY_PREFIX_FRAGMENT + ".+$"
    reverted = f"^{_GW}.+$"
    _replace(tree / HOOKS_REL / "hooks.json", json.dumps(stamp), json.dumps(reverted))
    _sole_offender(scan(tree), "plugins/hydra/hooks/hooks.json", reverted, "plugin")


def test_m2_unpaired_literal_in_ps1(tree):
    planted = f"{_GW}eights__memory_query"
    _append(tree / HOOKS_REL / "hydra-route-directive.ps1",
            f'\nWrite-Output "Use {planted}"\n')
    _sole_offender(scan(tree), "hydra-route-directive.ps1", planted)


def test_m3_judge_tools_line_loses_a_twin(tree):
    twin = f"{_PLUGIN}pp_harness__get_rubric"
    _replace(tree / AGENTS_REL / "judge-same-vendor.md", f", {twin}", "")
    _sole_offender(
        scan(tree), "judge-same-vendor.md", f"{_GW}pp_harness__get_rubric",
        "no plugin twin")


def test_m4_generated_set_loses_a_twin(tree):
    names = _hook_readonly_names()
    entry = f"{_GW}eights__eights_memory_get"
    twin = f"{_PLUGIN}eights__eights_memory_get"
    assert {entry, twin} <= names
    _sole_offender(
        scan(tree, generated=names - {twin}), "READONLY_TOOL_NAMES", entry)


def test_unpaired_literal_in_covenant(tree):
    planted = f"{_GW}eights__memory_query"
    _append(tree / COV_REL / "plan.cov", f"\n{planted}\n")
    _sole_offender(scan(tree), "covenant/plan.cov", planted)


@pytest.mark.parametrize("key", ["allow", "deny", "ask"])
def test_settings_permission_glob_needs_its_twin_in_the_same_array(tree, key):
    gateway = f"{_GW}eights__memory_*"
    twin = f"{_PLUGIN}eights__memory_*"
    path = tree / SETTINGS_REL

    def write(perms: dict) -> None:
        path.write_text(json.dumps({"permissions": perms}), encoding="utf-8")

    write({key: [gateway, twin]})
    assert scan(tree) == []
    write({key: [gateway]})
    _sole_offender(scan(tree), f"permissions.{key}", gateway, "no plugin twin")
    write({key: [twin]})
    _sole_offender(scan(tree), f"permissions.{key}", twin, "no gateway twin")
    other = "allow" if key != "allow" else "deny"
    write({key: [gateway], other: [twin]})
    assert len(scan(tree)) == 2


def test_agent_body_prose_needs_its_twin(tree):
    planted = f"{_GW}eights__memory_query"
    _append(tree / AGENTS_REL / "judge-same-vendor.md", f"\nCall `{planted}`.\n")
    _sole_offender(scan(tree), "judge-same-vendor.md: body:", planted)


@pytest.mark.parametrize("exemption", [
    'P = r"' + tool_names.GATEWAY_PREFIX_FRAGMENT + '"',
    'GATEWAY_PREFIX_RE = re.compile("x")',
])
def test_script_with_both_form_matcher_is_accepted(tmp_path, exemption):
    path = tmp_path / "x.py"
    path.write_text(f"# {_GW}*\n", encoding="utf-8")
    assert len(check_script(path)) == 1
    path.write_text(f"# {_GW}*\n{exemption}\n", encoding="utf-8")
    assert check_script(path) == []
