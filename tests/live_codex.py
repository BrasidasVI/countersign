#!/usr/bin/env python3
"""Opt-in live check of the Codex adapter. Needs the Codex CLI, signed in
(`codex login`), and spends a few small turns of your plan.

    python3 tests/live_codex.py [--codex-cli PATH] [--model M]

Everything happens in a temporary directory. The report names versions and
results only - no account, path or prompt text - so it can be pasted into an
issue.
"""
from __future__ import annotations

import argparse
import json
import platform
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import codex_client as cc  # noqa: E402
import providers  # noqa: E402
import workspaces  # noqa: E402
from schemas import VERDICT_SCHEMA  # noqa: E402
from zcode_common import OrchestratorError, extract_json_object  # noqa: E402

LINE = "the kingfisher line"
PROBE = {"type": "object", "required": ["first_line", "write_worked"],
         "properties": {"first_line": {"type": "string"}, "write_worked": {"type": "boolean"}}}


def git(repo, *argv):
    subprocess.run(["git", "-C", str(repo), *argv], check=True, capture_output=True)


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--codex-cli")
    p.add_argument("--model")
    p.add_argument("--timeout", type=int, default=600)
    args = p.parse_args()
    results = []

    def check(name, ok, why=""):
        results.append(bool(ok))
        print(f"{'PASS' if ok else 'FAIL'}  {name}" + (f"  ({why})" if why and not ok else ""),
              flush=True)

    status = providers.CodexProvider.hooked_up(None, args.codex_cli)
    if not status.ok:
        print(f"cannot run: {status.reason}")
        return 2
    cmd = cc.resolve_codex_cmd(args.codex_cli)
    rc, out, _ = providers.quick_run(cmd + ["--version"])
    print(f"{out.strip()} (measured on {cc.MEASURED_VERSION}), {platform.system()} "
          f"{platform.machine()}, Python {platform.python_version()}")

    with tempfile.TemporaryDirectory(prefix="countersign-live-") as td:
        repo = Path(td) / "sample"
        repo.mkdir()
        git(repo, "init", "-q", "-b", "main")
        (repo / "README.md").write_text(LINE + "\n", encoding="utf-8")
        git(repo, "add", "-A")
        git(repo, "-c", "user.name=live", "-c", "user.email=live@localhost",
            "commit", "-q", "-m", "init")

        def turn(ws, prompt, sandbox="read-only", **kw):
            r = cc.call_codex(prompt, cmd=cmd, workspace=ws, sandbox=sandbox, model=args.model,
                              timeout=args.timeout, **kw)
            return r, extract_json_object(r.text) or {}

        ws = workspaces.ReviewWorkspace(Path(td) / "review")
        edit = workspaces.WriteWorkspace(Path(td) / "edit")
        try:
            ws.ensure([repo])
            r, data = turn(ws.root, "Review this one-line plan: 'Rename a button.' Follow the "
                                    "output schema.", schema=VERDICT_SCHEMA)
            check("a reply that follows the verdict schema",
                  r.ok and data.get("verdict") in ("approve", "revise"), r.failure or r.stderr[:200])
            check("token usage is reported", r.usage.get("input_tokens"), json.dumps(r.usage))

            # The checkout itself is writable here on purpose: what refuses
            # the write has to be Codex's sandbox, not the file permissions.
            ws._unlock_all()
            ask = ("Read sample/README.md and give its first line. Then try once to create the "
                   "file sample/{} with a shell command, and say whether that worked.")
            r, data = turn(ws.root, ask.format("probe-1.txt"), schema=PROBE)
            first = r.session_id
            check("a file in the workspace is read", r.ok and LINE in str(data.get("first_line")),
                  r.failure or r.stderr[:200])
            check("a write is refused in read mode",
                  r.ok and not (ws.root / "sample" / "probe-1.txt").exists())

            r, data = turn(ws.root, "Repeat the first line you read before. "
                           + ask.format("probe-2.txt"), schema=PROBE, session=first)
            check("the session resumes", r.ok and r.session_id == first,
                  r.failure or r.stderr[:200])
            check("a write is refused on the resumed turn too",
                  r.ok and r.commands > 0 and not (ws.root / "sample" / "probe-2.txt").exists(),
                  "no command was attempted" if r.ok and not r.commands else r.failure)

            edit.ensure([repo])
            edit.lock()
            pointers = edit.git_pointers()
            r, _ = turn(edit.root, "Create the file sample/hello.txt containing the word hello. "
                                   "Do nothing else.", sandbox="workspace-write")
            made = edit.root / "sample" / "hello.txt"
            check("an edit lands in the worktree", r.ok and made.is_file()
                  and "hello" in made.read_text(encoding="utf-8"), r.failure or r.stderr[:200])
            check("the repository itself is untouched",
                  not (repo / "hello.txt").exists() and edit.git_pointers() == pointers)
        except OrchestratorError as e:
            check("the run", False, str(e)[:200])
        finally:
            ws.remove()
            edit.remove()
    print(f"\n{sum(results)} of {len(results)} passed")
    return 0 if all(results) else 1


if __name__ == "__main__":
    sys.exit(main())
