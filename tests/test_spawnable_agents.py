"""Tests for hydra_core.spawnable_agents, the ``spawnable-agents`` CLI and the
two doctor checks built on it.  Hermetic: records are injected; the real-tree
tests skip (naming the pack) when a sibling checkout is unavailable.
"""
from __future__ import annotations

import argparse
import shutil
from pathlib import Path

import pytest

from hydra_core import cli
from hydra_core import spawnable_agents as sa
from hydra_core.head_registry import HeadResolution, resolve_all_heads
from hydra_core.squad_loader import discover_squads

REPO_ROOT = Path(__file__).resolve().parents[1]
AGENTS = REPO_ROOT / "plugins" / "hydra" / "agents"
PERSONAS = ("hydra.md", "hydra-plaza.md")


def _rec(head, plugin="plug", squad="sq", **kw) -> HeadResolution:
    base = dict(
        squad=squad, head=head, plugin=plugin, agent_name=head,
        qualified_name=f"{plugin}:{head}", agent_path=Path("x") / f"{head}.md",
        rule="slug", frontmatter_name=head,
    )
    base.update(kw)
    return HeadResolution(**base)


def _unavailable(squad="sq", plugin="plug") -> HeadResolution:
    return _rec("h", plugin=plugin, squad=squad, agent_path=None,
                rule="unresolved",
                error="pack checkout unavailable: no such repo")


def _without(*slugs: str) -> dict:
    """Discovered-pack mapping holding every expected slug except slugs."""
    from hydra_core.native_packs import NATIVE_PACKS
    return {k: object() for k in NATIVE_PACKS if k not in slugs}


SYNTH = [_rec("alpha"), _rec("beta", plugin="other"), _rec("alpha", squad="sq2")]


@pytest.fixture(scope="module")
def real_records():
    packs = discover_squads(REPO_ROOT)
    recs = resolve_all_heads(packs)
    missing = sa.unavailable_packs(recs, packs)
    if missing:
        pytest.skip(f"pack checkout unavailable: {', '.join(missing)}")
    return recs


def _tmp_personas(tmp_path: Path) -> list[Path]:
    out = []
    for n in PERSONAS:
        dst = tmp_path / n
        shutil.copyfile(AGENTS / n, dst)
        out.append(dst)
    return out


def _synth_personas(tmp_path: Path) -> list[Path]:
    paths = _tmp_personas(tmp_path)
    sa.write_files(paths, sa.render_block(sa.spawnable_names(SYNTH)))
    return paths


def _args(**kw) -> argparse.Namespace:
    return argparse.Namespace(write=kw.get("write", False), check=kw.get("check", False))


# --- pure helpers ---------------------------------------------------------

def test_spawnable_names_sorted_deduped_and_skips_unresolved():
    recs = SYNTH + [_rec("beta", plugin="other"), _unavailable()]
    names = sa.spawnable_names(recs)
    assert names == sorted(set(names))
    assert "other:beta" in names and "plug:alpha" in names
    assert "plug:h" not in names
    for t in sa.ENGINE_AGENT_TYPES:
        assert f"hydra:{t}" in names


def test_render_block_shape():
    block = sa.render_block(["hydra:engineer"])
    assert block.splitlines()[0] == sa.BEGIN_MARKER
    assert block.splitlines()[-1] == sa.END_MARKER
    assert "- `hydra:engineer`" in block
    assert "—" not in block and "drift" not in block.lower()


# --- doctor check (a) -----------------------------------------------------

def test_agent_files_check_ok_on_real_tree(real_records):
    lines, fails = cli._doctor_agent_file_lines(AGENTS, real_records)
    assert fails == 0, lines
    assert lines and lines[0].startswith("OK:")


def test_extra_agent_file_fails_naming_offender(tmp_path, real_records):
    d = tmp_path / "agents"
    shutil.copytree(AGENTS, d)
    (d / "rogue.md").write_text("---\nname: rogue\n---\n", encoding="utf-8")
    lines, fails = cli._doctor_agent_file_lines(d, real_records)
    assert fails == 1
    fail_lines = [ln for ln in lines if ln.startswith("FAIL:")]
    assert len(fail_lines) == 1 and "rogue.md" in fail_lines[0]


# --- doctor check (b) -----------------------------------------------------

def test_spawnable_block_ok_on_real_tree(real_records):
    lines, fails = cli._doctor_spawnable_block_lines(
        sa.default_persona_paths(), real_records)
    assert fails == 0, lines
    assert lines[0].startswith("OK:")


def test_synthetic_block_ok(tmp_path):
    lines, fails = cli._doctor_spawnable_block_lines(_synth_personas(tmp_path), SYNTH)
    assert fails == 0 and lines[0].startswith("OK:")


def test_edited_block_fails_naming_file(tmp_path):
    paths = _synth_personas(tmp_path)
    text = paths[1].read_bytes().decode("utf-8")
    assert "- `other:beta`" in text
    paths[1].write_bytes(text.replace("- `other:beta`", "- `other:betta`").encode("utf-8"))
    lines, fails = cli._doctor_spawnable_block_lines(paths, SYNTH)
    assert fails == 1
    assert len(lines) == 1 and "hydra-plaza.md" in lines[0]
    assert lines[0].startswith("FAIL:")


def test_missing_markers_fails_naming_file(tmp_path):
    paths = _synth_personas(tmp_path)
    text = paths[0].read_bytes().decode("utf-8")
    text = text.replace(sa.BEGIN_MARKER, "").replace(sa.END_MARKER, "")
    paths[0].write_bytes(text.encode("utf-8"))
    lines, fails = cli._doctor_spawnable_block_lines(paths, SYNTH)
    assert fails == 1
    assert lines[0].startswith("FAIL:") and "hydra.md" in lines[0]
    assert "markers missing" in lines[0]


def test_block_check_warns_and_skips_when_pack_unavailable(tmp_path):
    paths = _tmp_personas(tmp_path)  # no block at all: would FAIL if compared
    lines, fails = cli._doctor_spawnable_block_lines(paths, SYNTH + [_unavailable("zed")])
    assert fails == 0
    assert len(lines) == 1 and lines[0].startswith("WARN:") and "zed" in lines[0]


def test_block_check_warns_and_skips_when_expected_pack_absent(tmp_path):
    paths = _tmp_personas(tmp_path)
    lines, fails = cli._doctor_spawnable_block_lines(
        paths, SYNTH, packs=_without("marketing-ops"))
    assert fails == 0
    assert len(lines) == 1 and lines[0].startswith("WARN:") and "marketing-ops" in lines[0]


# --- CLI -----------------------------------------------------------------

def test_cli_check_exit_codes(tmp_path, real_records, capsys):
    assert cli.main(["spawnable-agents", "--check"]) == 0
    paths = _tmp_personas(tmp_path)
    block = sa.render_block(sa.spawnable_names(real_records))
    sa.write_files(paths, block)
    assert cli._cmd_spawnable_agents(_args(check=True), records=real_records, paths=paths) == 0
    text = paths[0].read_bytes().decode("utf-8")
    paths[0].write_bytes(text.replace("- `hydra:engineer`", "- `hydra:engineerx`").encode("utf-8"))
    capsys.readouterr()
    rc = cli._cmd_spawnable_agents(_args(check=True), records=real_records, paths=paths)
    assert rc == 1
    assert "hydra.md" in capsys.readouterr().out


def test_cli_write_refuses_with_unavailable_pack(tmp_path, capsys):
    paths = _tmp_personas(tmp_path)
    before = [p.read_bytes() for p in paths]
    recs = SYNTH + [_unavailable("zed")]
    rc = cli._cmd_spawnable_agents(_args(write=True), records=recs, paths=paths)
    out = capsys.readouterr().out
    assert rc != 0
    assert "zed" in out
    assert [p.read_bytes() for p in paths] == before


def test_cli_write_refuses_when_expected_pack_absent_from_discovery(tmp_path, capsys):
    paths = _tmp_personas(tmp_path)
    before = [p.read_bytes() for p in paths]
    rc = cli._cmd_spawnable_agents(
        _args(write=True), records=SYNTH, paths=paths,
        packs=_without("marketing-ops", "marketing-creative"))
    out = capsys.readouterr().out
    assert rc == 1
    assert "marketing-ops" in out and "marketing-creative" in out
    assert [p.read_bytes() for p in paths] == before


def test_cli_check_exits_2_when_expected_pack_absent_from_discovery(tmp_path, capsys):
    paths = _tmp_personas(tmp_path)
    rc = cli._cmd_spawnable_agents(
        _args(check=True), records=SYNTH, paths=paths,
        packs=_without("marketing-ops"))
    out = capsys.readouterr().out
    assert rc == 2
    assert any(ln.startswith("WARN:") and "marketing-ops" in ln for ln in out.splitlines())


def test_absent_packs_defaults_to_native_packs_and_is_pure():
    from hydra_core.native_packs import NATIVE_PACKS
    assert sa.absent_packs(_without()) == []
    assert sa.absent_packs({}) == sorted(NATIVE_PACKS)
    assert sa.absent_packs({"a": 1}, expected=["a", "b"]) == ["b"]


def test_cli_check_exits_2_with_unavailable_pack(tmp_path, capsys):
    paths = _tmp_personas(tmp_path)
    rc = cli._cmd_spawnable_agents(
        _args(check=True), records=SYNTH + [_unavailable("zed")], paths=paths)
    out = capsys.readouterr().out
    assert rc == 2
    assert any(ln.startswith("WARN:") and "zed" in ln for ln in out.splitlines())


def test_write_preserves_frontmatter_and_line_endings(tmp_path):
    paths = _tmp_personas(tmp_path)
    before = [p.read_bytes() for p in paths]
    sa.write_files(paths, sa.render_block(sa.spawnable_names(SYNTH)))
    for old, p in zip(before, paths):
        new = p.read_bytes()
        eol = b"\r\n" if b"\r\n" in old else b"\n"
        end = old.index(eol + b"---" + eol, 3) + len(eol) + 3
        assert new[:end] == old[:end]
        assert new.count(b"\n") == new.count(eol)  # no mixed endings
        assert new.count(sa.BEGIN_MARKER.encode()) == 1
        assert new.count(sa.END_MARKER.encode()) == 1


def test_real_blocks_pass_persona_lint_and_list_engine_types():
    for n in PERSONAS:
        body = (AGENTS / n).read_text(encoding="utf-8")
        assert body.count(sa.BEGIN_MARKER) == 1 and body.count(sa.END_MARKER) == 1
        assert "—" not in body and "drift" not in body.lower()
        for t in sa.ENGINE_AGENT_TYPES:
            assert f"- `hydra:{t}`" in body


# --- doctor wiring ---------------------------------------------------------

def test_doctor_quick_skips_spawnable_checks(monkeypatch, tmp_path, capsys):
    from hydra_core import squad_loader
    monkeypatch.setattr(squad_loader, "USER_SQUAD_DIR", tmp_path)

    def must_not_run(*a, **k):
        raise AssertionError("must not run under --quick")

    monkeypatch.setattr(cli, "_doctor_agent_file_lines", must_not_run)
    monkeypatch.setattr(cli, "_doctor_spawnable_block_lines", must_not_run)
    cli._cmd_doctor(argparse.Namespace(project=str(REPO_ROOT), quick=True))
    out = capsys.readouterr().out
    assert "agent files" not in out and "spawnable-agents" not in out


def _run_doctor_full(monkeypatch, tmp_path, fails: int) -> int:
    from hydra_core import squad_loader
    monkeypatch.setattr(squad_loader, "USER_SQUAD_DIR", tmp_path)
    line = "FAIL: stub" if fails else "OK:   stub"
    monkeypatch.setattr(cli, "_doctor_agent_file_lines", lambda d, r: ([line], fails))
    monkeypatch.setattr(cli, "_doctor_spawnable_block_lines",
                        lambda p, r, packs=None: ([line], fails))
    import builtins
    real_import = builtins.__import__

    def fake_import(name, *a, **k):
        # No langgraph, and stop before the daemon probes: _cmd_doctor then
        # returns its fail_count verdict without touching any MCP server.
        if name in ("langgraph", "dispatcher"):
            raise ImportError(name)
        return real_import(name, *a, **k)

    monkeypatch.setattr(builtins, "__import__", fake_import)
    return cli._cmd_doctor(argparse.Namespace(project=str(REPO_ROOT), quick=False))


def test_doctor_full_adds_spawnable_fails(monkeypatch, tmp_path, capsys):
    baseline = _run_doctor_full(monkeypatch, tmp_path, 0)
    capsys.readouterr()
    assert baseline == 0, "baseline doctor must pass for the increment to be observable"
    rc = _run_doctor_full(monkeypatch, tmp_path, 1)
    out = capsys.readouterr().out
    assert "FAIL: stub" in out
    assert rc == 1
