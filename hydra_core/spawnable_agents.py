"""Spawnable-agent list for the Hydra orchestrator persona files.

Pure helpers (no provider SDK, no network).  The list is every agent the
orchestrator may spawn: the engine agent types Hydra itself emits, plus every
head the head registry resolves.  It is rendered between marker comments in
``hydra.md`` and ``hydra-plaza.md`` and kept current by
``hydra spawnable-agents --write`` / ``--check`` and by ``hydra doctor``.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

# The names host_bridge.py puts in a host_action's ``agent_type``. They are the
# plugin-qualified forms Claude Code spawns. The pp ``record_attempt`` ledger
# field is a different contract and keeps the bare ``engineer``.
ENGINEER_AGENT = "hydra:engineer"
JUDGE_CROSS_AGENT = "hydra:judge-cross-vendor"
JUDGE_SAME_AGENT = "hydra:judge-same-vendor"

# The engine agent types (engineer, the two judges; bare, ``spawnable_names``
# adds the prefix) and the planning lead named in native_packs.py.
ENGINE_AGENT_TYPES: tuple[str, ...] = (
    "engineer",
    "judge-cross-vendor",
    "judge-same-vendor",
    "plan-author",
)
ORCHESTRATOR_AGENTS: tuple[str, ...] = ("hydra", "hydra-plaza")

BEGIN_MARKER = "<!-- BEGIN GENERATED: spawnable-agents -->"
END_MARKER = "<!-- END GENERATED: spawnable-agents -->"
REGENERATE_LINE = (
    "Regenerate with `python -m hydra_core.cli spawnable-agents --write`; "
    "do not edit by hand."
)
UNAVAILABLE_PREFIX = "pack checkout unavailable"
_SECTION_HEADING = "## Spawnable agents"
_SECTION_INTRO = "These are the agents I may spawn, as `plugin:agent` names."
_ANCHOR_HEADING = "## Supervisor role"


def default_agents_dir() -> Path:
    return Path(__file__).resolve().parents[1] / "plugins" / "hydra" / "agents"


def default_persona_paths() -> list[Path]:
    d = default_agents_dir()
    return [d / f"{n}.md" for n in ORCHESTRATOR_AGENTS]


def spawnable_names(resolutions: Iterable[Any]) -> list[str]:
    names = {f"hydra:{t}" for t in ENGINE_AGENT_TYPES}
    for rec in resolutions:
        if rec.rule != "unresolved":
            names.add(rec.qualified_name)
    return sorted(names)


def absent_packs(packs: Mapping[str, Any], expected: Iterable[str] | None = None) -> list[str]:
    """Expected claude-native slugs with no discovered pack, sorted.

    expected defaults to the NATIVE_PACKS slugs.  A pack that discovery
    never saw yields no resolution record at all, so it must be reconciled here.
    """
    if expected is None:
        from .native_packs import NATIVE_PACKS
        expected = NATIVE_PACKS
    return sorted(s for s in set(expected) if s not in packs)


def unavailable_packs(
    resolutions: Iterable[Any],
    packs: Mapping[str, Any] | None = None,
    expected: Iterable[str] | None = None,
) -> list[str]:
    """Squad slugs that are unavailable.

    Slugs whose records carry the 'pack checkout unavailable' error, plus (when
    the discovered packs mapping is given) every expected slug absent from
    it.  Without packs only the record errors count.
    """
    out: list[str] = []
    for rec in resolutions:
        if (rec.error or "").startswith(UNAVAILABLE_PREFIX) and rec.squad not in out:
            out.append(rec.squad)
    if packs is not None:
        for slug in absent_packs(packs, expected):
            if slug not in out:
                out.append(slug)
    return out


def render_block(names: Sequence[str]) -> str:
    lines = [BEGIN_MARKER, REGENERATE_LINE]
    lines.extend(f"- `{n}`" for n in names)
    lines.append(END_MARKER)
    return "\n".join(lines)


def _has_markers(text: str) -> bool:
    b = text.find(BEGIN_MARKER)
    return b != -1 and text.find(END_MARKER, b) != -1


def replace_block(text: str, block: str) -> str:
    """Replace the marked block, or insert it below the supervisor section.

    ``text`` and ``block`` use ``\\n``; callers preserve the file's own line
    endings.
    """
    if _has_markers(text):
        b = text.find(BEGIN_MARKER)
        e = text.find(END_MARKER, b) + len(END_MARKER)
        return text[:b] + block + text[e:]
    section = f"{_SECTION_HEADING}\n\n{_SECTION_INTRO}\n\n{block}\n"
    a = text.find(_ANCHOR_HEADING)
    if a != -1:
        nxt = text.find("\n## ", a + len(_ANCHOR_HEADING))
        if nxt != -1:
            return text[: nxt + 1] + section + "\n" + text[nxt + 1:]
    return text.rstrip("\n") + "\n\n" + section


def _read(path: Path) -> tuple[str, str]:
    """Return ``(text with \\n endings, original eol)``."""
    raw = path.read_bytes().decode("utf-8")
    eol = "\r\n" if "\r\n" in raw else "\n"
    return raw.replace("\r\n", "\n"), eol


def write_files(paths: Iterable[Path], block: str) -> None:
    for p in paths:
        text, eol = _read(Path(p))
        new = replace_block(text, block)
        Path(p).write_bytes(new.replace("\n", eol).encode("utf-8"))


def check_files(paths: Iterable[Path], block: str) -> list[str]:
    """Offenders as ``'<file>: markers missing'`` / ``'<file>: block out of date'``."""
    out: list[str] = []
    for p in paths:
        p = Path(p)
        text, _ = _read(p)
        if not _has_markers(text):
            out.append(f"{p.name}: markers missing")
            continue
        b = text.find(BEGIN_MARKER)
        e = text.find(END_MARKER, b) + len(END_MARKER)
        if text[b:e] != block:
            out.append(f"{p.name}: block out of date")
    return out
