#!/usr/bin/env python3
"""Hydra gate-clearing shell guard (Hydra#97 / W3.4) -- Claude Code PreToolUse hook.

Stdlib only. Deliberately imports NOTHING from ``hydra_core`` (same
standalone pattern as ``hydra_hook.py``): ``GATE_CLEARING_TOOLS`` below is a
hand-mirrored literal, pinned against ``hydra_core.gate_clearing`` by a test.

Registered for the Bash and PowerShell tools. It reads the PreToolUse payload,
splits ``tool_input.command`` into segments with a dialect chosen by
``tool_name`` (both dialects when the name is missing/unknown; deny if either
denies), and exits 2 when a segment is a Hydra CLI invocation that can clear
a governance gate: resume / approve / capability / operator-key,
``budget --set``, or ``tool call`` of a gate-clearing (or statically
undeterminable) server/tool. Everything else is allowed (exit 0). Fail
closed: any exception or unparseable payload exits 2. The deny reason never
echoes the command beyond a fixed verb label.
"""
from __future__ import annotations

import json
import re
import sys
from typing import Any, Optional

# Mirrors {k for k, v in gate_clearing.GATE_CLEARING.items() if v.kind == "gate_clearing"}.
GATE_CLEARING_TOOLS: frozenset[tuple[str, str]] = frozenset({
    ("agentsmith", "agentsmith.constitution.attest"),
    ("agentsmith", "agentsmith.constitution.propose_amendment"),
    ("agentsmith", "agentsmith.quarantine.release"),
    ("eights", "eights.constitution.attest"),
    ("eights", "eights.constitution.propose_amendment"),
    ("eights", "eights.evolution.approve"),
    ("eights", "eights.evolution.commit"),
    ("eights", "eights.evolution.reject"),
    ("eights", "eights.evolution.rollback"),
    ("eights", "eights.evolution.unfreeze"),
    ("eights", "eights.governance.breaker.reset"),
    ("eights", "eights.governance.hitl.resolve"),
    ("hydra_control", "hydra.workflow.budget"),
    ("hydra_control", "hydra.workflow.resume"),
    ("pp_harness", "force_unlock"),
    ("pp_harness", "review_evolution_proposal"),
})

DENY_VERBS = frozenset({"resume", "approve", "capability", "operator-key"})
MAX_DEPTH = 6

Tok = tuple[str, bool]  # (text, dynamic: contains a variable / substitution)

# A redirection operator at the start of an unquoted token (Bash and PowerShell).
_REDIR = re.compile(r"(?:\d+|&|\*)?(?:>>|>\||>&|>|<<<|<<|<)")
_FD_ONLY = re.compile(r"(?:\d+|&|\*)?[<>&|]*")
_ASSIGN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_PYTHON = re.compile(r"^(python|pythonw|py|python3)(\d+(\.\d+)*)?$")
_SUFFIXES = (".exe", ".cmd", ".ps1", ".bat")
_PREFIXES = frozenset({
    "{", "!", "then", "do", "else", "elif", "if", "while", "until", "time",
    "exec", "command", "builtin", "export", "nohup", "env", ".",
})
_CD = frozenset({"cd", "chdir", "pushd", "set-location", "sl"})
_SHELLS = frozenset({
    "bash", "sh", "zsh", "dash", "pwsh", "powershell", "cmd", "eval",
    "iex", "invoke-expression",
})
_LAUNCHERS = frozenset({
    "start-process", "saps", "start", "call", "sudo", "xargs", "timeout",
    "nice", "invoke-command", "icm", "wsl", "runas", "setsid", "stdbuf",
})


class _Deny(Exception):
    pass


def _match_paren(s: str, start: int) -> int:
    """Index of the ')' matching the '(' at s[start]; ValueError if none."""
    depth = 0
    i = start
    n = len(s)
    while i < n:
        c = s[i]
        if c in "'\"":
            j = s.find(c, i + 1)
            if j < 0:
                raise ValueError("unterminated quote")
            i = j
        elif c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
            if depth == 0:
                return i
        i += 1
    raise ValueError("unbalanced paren")

_WORD_START = frozenset(" \t\r\n;|&()")


def _strip_comments(s: str, d: str) -> str:
    """Remove shell comments (per line) before segmenting; quotes keep ``#`` literal.

    Bash/PowerShell: an unquoted ``#`` at the start of a word/token runs to the
    end of the line. PowerShell also removes ``<# ... #>`` (possibly multi-line).
    A ``#`` inside a word (``a#b``) or inside quotes is literal.
    """
    out: list[str] = []
    i, n = 0, len(s)
    boundary = True
    ps = d == "ps"
    while i < n:
        c = s[i]
        if ps and c == "<" and s[i + 1:i + 2] == "#":
            j = s.find("#>", i + 2)
            i = n if j < 0 else j + 2
            out.append(" ")
            boundary = True
            continue
        if c == "#" and boundary:
            while i < n and s[i] not in "\r\n":
                i += 1
            continue
        if c == "\\" and not ps:
            out.append(s[i:i + 2])
            i += 2
            boundary = False
            continue
        if c == "`" and ps:
            out.append(s[i:i + 2])
            i += 2
            boundary = False
            continue
        if c == "'":
            j = s.find("'", i + 1)
            if j < 0:
                out.append(s[i:])
                break
            out.append(s[i:j + 1])
            i = j + 1
            boundary = False
            continue
        if c == '"':
            j = i + 1
            while j < n and s[j] != '"':
                j += 2 if (s[j] == "\\" and not ps) or (s[j] == "`" and ps) else 1
            out.append(s[i:j + 1])
            i = j + 1
            boundary = False
            continue
        out.append(c)
        boundary = c in _WORD_START or (ps and c in "{}")
        i += 1
    return "".join(out)


def _scan(s: str, d: str, depth: int = 0) -> list[list[Tok]]:
    """Split ``s`` into segments of tokens. ``d`` is 'bash' or 'ps'."""
    if depth > MAX_DEPTH:
        raise ValueError("too deep")
    s = _strip_comments(s, d)
    segs: list[list[Tok]] = []
    toks: list[Tok] = []
    buf: list[str] = []
    st: dict[str, Any] = {"has": False, "dyn": False, "q": None, "skip": False}

    def endtok() -> None:
        if st["has"]:
            text = "".join(buf)
            if st["skip"]:  # target of the previous redirection operator
                st["skip"] = False
            else:
                q = st["q"]
                m = _REDIR.match(text if q is None else text[:q])
                if m:  # unquoted redirection operator: drop it (and its target)
                    st["skip"] = len(text) == m.end()
                else:
                    toks.append((text, st["dyn"]))
        buf.clear()
        st["has"] = False
        st["dyn"] = False
        st["q"] = None

    def endseg() -> None:
        endtok()
        st["skip"] = False
        if toks:
            segs.append(list(toks))
        toks.clear()

    def add(ch: str) -> None:
        buf.append(ch)
        st["has"] = True

    def esc(ch: str) -> None:  # an escaped (hence literal) character
        if st["q"] is None:
            st["q"] = len(buf)
        add(ch)

    def quote_start() -> None:
        st["has"] = True
        if st["q"] is None:
            st["q"] = len(buf)

    def redir_tail() -> bool:  # buf is a bare unquoted redirection operator
        return st["q"] is None and st["has"] and _REDIR.fullmatch("".join(buf)) is not None

    def attached_redir() -> bool:
        """An unquoted ``<``/``>`` glued to a word: end the word, keep the fd prefix."""
        if not st["has"] or _FD_ONLY.fullmatch("".join(buf)):
            return False  # nothing attached, or already inside an operator
        text = "".join(buf)
        prefix = ""
        # Digits glued to a word stay in the word (`resume2>x`, `hydra2>x`); a fd
        # prefix is only a separate all-digit token (handled by _FD_ONLY above).
        # PowerShell `*>` is the one glued operator: `*` is not a command-name char.
        if st["q"] is None and d == "ps" and text.endswith("*") and text.rstrip("*"):
            prefix = "*"
            text = text.rstrip("*")
        buf[:] = [text]
        endtok()
        buf.extend(prefix)
        if prefix:
            st["has"] = True
        return True

    def subst(inner: str) -> None:
        segs.extend(_scan(inner, d, depth + 1))
        st["has"] = True
        st["dyn"] = True
        buf.append("$")

    i, n = 0, len(s)
    while i < n:
        c = s[i]
        nx = s[i + 1] if i + 1 < n else ""
        if c in " \t":
            endtok()
        elif c in "\r\n;":
            endseg()
        elif c == "\\" and d == "bash":
            if nx in ("\n", "\r"):  # line continuation: remove both characters
                i += 2 if not (nx == "\r" and s[i + 2:i + 3] == "\n") else 3
                continue
            if nx:
                esc(nx)  # backslash removed, next char literal
            i += 2
            continue
        elif c in "<>" and attached_redir():
            add(c)
        elif c in "|&" and (
            (c == "|" and redir_tail())  # `>|`
            or (c == "&" and (redir_tail() or (nx == ">" and not st["has"])))  # `>&`, `&>`
        ):
            add(c)
        elif c in "|&":
            if nx == c:
                endseg()
                i += 2
                continue
            if c == "&" and d == "ps" and not toks and not st["has"]:
                pass  # call operator
            else:
                endseg()
        elif c == "`":
            if d == "ps":
                if nx in ("\n", "\r"):  # continuation: remove both characters
                    i += 2 if not (nx == "\r" and s[i + 2:i + 3] == "\n") else 3
                    continue
                if nx:
                    esc(nx)
                i += 2
                continue
            j = s.find("`", i + 1)
            if j < 0:
                raise ValueError("unterminated backtick")
            subst(s[i + 1:j])
            i = j
        elif c == "$" and nx == "(":
            j = _match_paren(s, i + 1)
            subst(s[i + 2:j])
            i = j
        elif c == "$":
            add("$")
            st["dyn"] = True
        elif c in "()":
            endseg()
        elif c in "{}" and d == "ps":
            endseg()
        elif c == "'":
            quote_start()
            i += 1
            while True:
                j = s.find("'", i)
                if j < 0:
                    raise ValueError("unterminated quote")
                buf.append(s[i:j])
                if d == "ps" and s[j + 1:j + 2] == "'":
                    buf.append("'")
                    i = j + 2
                    continue
                i = j
                break
        elif c == '"':
            quote_start()
            i += 1
            while True:
                if i >= n:
                    raise ValueError("unterminated quote")
                q = s[i]
                q2 = s[i + 1] if i + 1 < n else ""
                if q == '"':
                    if d == "ps" and q2 == '"':
                        buf.append('"')
                        i += 2
                        continue
                    break
                if q == "\\" and d == "bash" and q2 in ('"', "\\", "$", "`"):
                    buf.append(q2)
                    i += 2
                    continue
                if q == "\\" and d == "bash" and q2 in ("\n", "\r"):  # continuation
                    i += 2 if not (q2 == "\r" and s[i + 2:i + 3] == "\n") else 3
                    continue
                if q == "`" and d == "ps":
                    if q2 not in ("\n", "\r"):
                        buf.append(q2)
                    i += 2 if not (q2 == "\r" and s[i + 2:i + 3] == "\n") else 3
                    continue
                if q == "$" and q2 == "(":
                    j = _match_paren(s, i + 1)
                    subst(s[i + 2:j])
                    i = j + 1
                    continue
                if q == "`" and d == "bash":
                    j = s.find("`", i + 1)
                    if j < 0:
                        raise ValueError("unterminated backtick")
                    subst(s[i + 1:j])
                    i = j + 1
                    continue
                if q == "$":
                    st["dyn"] = True
                buf.append(q)
                i += 1
        else:
            add(c)
        i += 1
    endseg()
    return segs


def _base(prog: str) -> str:
    b = prog.replace("\\", "/").rsplit("/", 1)[-1].lower()
    for suf in _SUFFIXES:
        if b.endswith(suf):
            return b[: -len(suf)]
    return b


def _check_hydra(args: list[Tok]) -> Optional[str]:
    idx = next((k for k, (t, _) in enumerate(args) if not t.startswith("-")), None)
    if idx is None:
        return None
    verb, vdyn = args[idx]
    if vdyn:
        return "undeterminable hydra verb"
    v = verb.lower()
    rest = args[idx + 1:]
    if v in DENY_VERBS:
        return v
    if v == "budget":
        for t, dyn in rest:
            head = t.split("=", 1)[0]
            if not dyn and len(head) >= 3 and head.startswith("--s") and "--set".startswith(head):
                return "budget --set"
        return None
    if v == "tool":
        sub = next(((t, dyn) for t, dyn in rest if not (t.startswith("-") and t != "-")), None)
        if sub is None:
            return None
        if sub[1]:
            return "tool (undeterminable)"
        if sub[0].lower() != "call":
            return None
        after = rest[rest.index(sub) + 1:]
        pos = [(t, dyn) for t, dyn in after if not (t.startswith("-") and t != "-")]
        if len(pos) < 2 or any(dyn or t == "-" for t, dyn in pos[:2]):
            return "tool call (target undeterminable)"
        if (pos[0][0], pos[1][0]) in GATE_CLEARING_TOOLS:
            return "tool call (gate-clearing)"
    return None


def _check_python(rest: list[Tok]) -> Optional[str]:
    i = 0
    while i < len(rest):
        t = rest[i][0]
        if t == "-m":
            if i + 1 < len(rest) and rest[i + 1][0] == "hydra_core.cli":
                return _check_hydra(rest[i + 2:])
            return None
        if t.startswith("-m") and len(t) > 2:
            return _check_hydra(rest[i + 1:]) if t[2:] == "hydra_core.cli" else None
        if t.startswith("-"):
            i += 2 if t in ("-W", "-X") else 1
            continue
        if t.replace("\\", "/").endswith("hydra_core/cli.py"):
            return _check_hydra(rest[i + 1:])
        return None
    return None


def _check_seg(seg: list[Tok], d: str, depth: int) -> Optional[str]:
    if depth > MAX_DEPTH:
        return "nesting too deep"
    toks = list(seg)
    while toks:
        t, dyn = toks[0]
        if d == "ps" and dyn and t.startswith("$"):  # `$x = hydra ...`
            if len(toks) > 1 and toks[1][0] == "=":
                toks = toks[2:]
                continue
        if not dyn and (_ASSIGN.match(t) or t.lower() in _PREFIXES):
            toks.pop(0)
            continue
        break
    if not toks:
        return None
    prog, pdyn = toks[0]
    rest = toks[1:]
    if pdyn:
        if any(not dyn and t.lower() in DENY_VERBS for t, dyn in rest):
            return "undeterminable program with gate verb"
        return None
    base = _base(prog)
    if base in _CD:
        return None
    if base in ("hydra", "hydra-cli"):
        return _check_hydra(rest)
    if _PYTHON.match(base):
        return _check_python(rest)
    if base in _SHELLS:
        for t, _ in rest:
            r = _analyze(t, "both", depth + 1)
            if r:
                return r
        return None
    if base in _LAUNCHERS:
        for j in range(1, min(len(toks), 8)):
            r = _check_seg(toks[j:], d, depth + 1)
            if r:
                return r
    return None


def _analyze(cmd: str, mode: str, depth: int = 0) -> Optional[str]:
    """Return a fixed deny label, or None to allow."""
    if depth > MAX_DEPTH:
        return "nesting too deep"
    dialects = ["bash", "ps"] if mode == "both" else [mode]
    for d in dialects:
        try:
            segs = _scan(cmd, d)
        except ValueError:
            # Fail closed without denying every unparsable command: deny only
            # when the escape/quote-normalized raw text still mentions hydra
            # (hydra, hydra-cli, hydra_core), e.g. `h\ydra re\sume`.
            if "hydra" in re.sub(r"[\\`'\"]", "", cmd).lower():
                return "unparseable hydra command"
            continue
        for seg in segs:
            r = _check_seg(seg, d, depth)
            if r:
                return r
    return None


def _run() -> int:
    raw = sys.stdin.buffer.read().decode("utf-8-sig")
    payload: Any = json.loads(raw)
    if not isinstance(payload, dict):
        raise ValueError("payload not an object")
    ti = payload.get("tool_input")
    if not isinstance(ti, dict) or not isinstance(ti.get("command"), str):
        raise ValueError("missing tool_input.command")
    name = payload.get("tool_name")
    mode = {"Bash": "bash", "PowerShell": "ps"}.get(name, "both") if isinstance(name, str) else "both"
    label = _analyze(ti["command"], mode)
    if label:
        sys.stderr.write(
            f"hydra gate guard: blocked ({label}). This Hydra command can clear a "
            "governance gate; ask the operator to run it. Command text withheld.\n"
        )
        return 2
    return 0


def main() -> int:
    try:
        return _run()
    except BaseException:  # noqa: BLE001 -- fail closed on anything
        try:
            sys.stderr.write("hydra gate guard: could not evaluate the command; blocked. Ask the operator.\n")
        except Exception:  # noqa: BLE001
            pass
        return 2


if __name__ == "__main__":
    sys.exit(main())
