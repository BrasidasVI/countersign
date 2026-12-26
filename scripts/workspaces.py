#!/usr/bin/env python3
"""workspaces - the private checkouts a headless provider works in.

Provider-neutral: worktrees, placed documents, the on-disk read-only lock and
the before/after snapshots. What only one CLI needs (the `agy` guard hook, a
schema file) lives with that CLI's adapter, as a subclass.

  ReviewWorkspace   read-only checkouts for reviews, revisions, deliberation
  WriteWorkspace    writable checkouts for implementation and audit fixes

Countersign's own files share the root with the checkouts, so a repository
whose name would collide with one of ours (a repository called "countersign",
for one) is checked out under another name. The names actually used are kept
in a state file OUTSIDE the workspace (state_path) rather than inside it: whatever runs in
the workspace cannot edit it, and cleaning up in a later process reads it
instead of guessing.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Optional

sys.path.insert(0, str(Path(__file__).resolve().parent))
from zcode_common import OrchestratorError  # noqa: E402

OWN_DIR = "countersign"
# Names at a workspace root that are ours (or that a provider's CLI, or git,
# would read configuration from). Compared case-insensitively: macOS would
# otherwise fold "Countersign" onto our directory.
RESERVED_NAMES = frozenset({OWN_DIR, ".agents", ".gemini", ".codex", ".git"})


def refuse_on_windows() -> None:
    if os.name == "nt":
        raise OrchestratorError(
            "isolated provider roles (Gemini, Codex) are not supported on Windows yet: "
            "the review checkout is made read-only with POSIX file permissions, which "
            "protect nothing there. Use claude or glm for this role.")


def checkout_names(repos: list) -> dict:
    """{resolved repo: directory name}: the repository's own name, unless that
    is reserved or already taken by another repository of the run."""
    names: dict = {}
    for repo in repos:
        repo = Path(repo).resolve()
        if repo in names:
            continue
        base = f"{repo.name}-repo" if repo.name.lower() in RESERVED_NAMES else repo.name
        name, n = base, 2
        used = {v.lower() for v in names.values()}
        while name.lower() in used:
            name, n = f"{base}-{n}", n + 1
        names[repo] = name
    return names


def state_path(root: Path) -> Path:
    """~/.countersign/wt/<key> -> ~/.countersign/wt-state/<key>.json; a root
    anywhere else (preflight, tests) keeps its file next to it."""
    root = Path(root)
    if root.parent.name == "wt":
        return root.parent.with_name("wt-state") / f"{root.name}.json"
    return root.with_name(root.name + ".json")


def _save_worktrees(root: Path, worktrees: dict) -> None:
    path = state_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(
        {"worktrees": {str(r): w.name for r, w in worktrees.items()}}, indent=1) + "\n",
        encoding="utf-8")


def _load_worktrees(root: Path) -> dict:
    try:
        saved = json.loads(state_path(root).read_text(encoding="utf-8"))["worktrees"]
        return {Path(r): Path(root) / name for r, name in saved.items()}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return {}


def drop_stale_own_checkout(root: Path) -> None:
    """Before names were reserved, a repository called "countersign" was checked
    out where our own files go. Such a leftover is a worktree, never ours."""
    own = Path(root) / OWN_DIR
    if (own / ".git").exists():
        shutil.rmtree(own, ignore_errors=True)


def _git(repo: Path, *argv: str, check: bool = True) -> str:
    try:
        proc = subprocess.run(["git", "-C", str(repo), *argv], capture_output=True,
                              text=True, encoding="utf-8", errors="replace", timeout=180)
    except (subprocess.TimeoutExpired, OSError) as e:
        raise OrchestratorError(f"git -C {repo} {' '.join(argv[:2])} failed: {e}")
    if check and proc.returncode != 0:
        raise OrchestratorError(
            f"git -C {repo} {' '.join(argv[:2])} failed: "
            f"{(proc.stderr or proc.stdout).strip()[:300]}")
    return proc.stdout


def _git_common_dir(repo: Path) -> Optional[str]:
    try:
        out = _git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir",
                   check=False).strip()
        return str(Path(out).resolve()) if out else None
    except OrchestratorError:
        return None


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def owner_snapshot(repos: list, ignore: list = ()) -> dict:
    """The owner's checkouts as a provider must leave them: per repository
    HEAD, the status entries (minus `ignore`, directories of ours inside the
    checkout) and the content hash of every locally changed file."""
    owner = {}
    for repo in repos:
        repo = Path(repo)
        prefixes = []
        for d in ignore:
            try:
                rel = Path(d).resolve().relative_to(repo.resolve()).as_posix()
            except ValueError:
                continue
            prefixes.append(rel + "/")
        lines = _git(repo, "status", "--porcelain", "-uall", check=False).splitlines()
        kept = [ln for ln in lines
                if not any(ln[3:].strip('"').startswith(p) for p in prefixes)]
        # The status line of a locally changed file reads the same however
        # its content changes (" M" or "??"), and a new plan is usually an
        # untracked file: hash everything git lists, or a rewrite of one of
        # them during the call would be invisible.
        local = {}
        for ln in kept:
            name = ln[3:].strip('"')
            if " -> " in name:                      # a staged rename: "old -> new"
                name = name.split(" -> ")[-1]
            try:
                path = repo / name
                local[name] = _sha256(path) if path.is_file() else "gone"
            except OSError:
                local[name] = "unreadable"
        owner[str(repo)] = (
            _git(repo, "rev-parse", "--verify", "HEAD", check=False).strip(),
            frozenset(kept), local)
    return owner


class _Writable:
    """`with ws.writable():` - our corner unlocked on entry, read-only again
    on exit, including on an exception."""

    def __init__(self, ws: "ReviewWorkspace"):
        self.ws = ws

    def __enter__(self):
        self.ws._chmod_ours(True)
        return self.ws

    def __exit__(self, *exc):
        self.ws.lock()
        return False


class ReviewWorkspace:
    """A reader's private, read-only checkout.

    <root>/countersign/<name>   the plan, or the patch for verify, copied in
    <root>/<repo name>/         one detached git worktree per linked repository
    state_path(root)            which directory holds which repository
    The root lives OUTSIDE the owner's checkout (~/.countersign/wt/<key>), so
    it is never crawled by another agent's search tools and never shows up as
    an embedded repository. The files carry no write permission (lock()), so
    whatever the provider's own sandbox or guard lets through still cannot
    change them. (Neither CLI writes anything under the root during a call -
    for agy measured over the live checks of 2026-12-07 - which is what allows
    the whole root to be locked.) What the reader must leave untouched beyond
    that: the owner's checkouts (HEAD + status + the content of every locally
    changed file). snapshot() before a call and snapshot() after; any
    difference means the reader changed something.
    """

    RECORD_PREFIX = "review"      # names the record save_diff() writes
    OWN_DIR = OWN_DIR

    def __init__(self, root: Path):
        self.root = Path(root)
        self.worktrees: dict = {}     # resolved repo path -> its worktree path
        self._placed: dict = {}       # source path -> name under countersign/
        self.locked = False

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        if self.root.exists():
            self.remove()
        return False

    @classmethod
    def for_run(cls, key_parts: list, prefix: str = "") -> "ReviewWorkspace":
        """The workspace for one plan in one set of repositories, keyed the way
        ~/.countersign/ws/<hash> is: the same plan and repos always map to the
        same directory, so a resumed conversation finds its files where it
        left them."""
        key = hashlib.md5("|".join(sorted(key_parts)).encode()).hexdigest()[:10]
        return cls(Path.home() / ".countersign" / "wt" / (f"{prefix}-{key}" if prefix else key))

    def load(self) -> "ReviewWorkspace":
        """Recover the checkouts an earlier process made here."""
        if not self.worktrees:
            self.worktrees = _load_worktrees(self.root)
        return self

    def ref(self, name: str) -> str:
        """A placed file's path as the reviewer sees it (relative to its cwd)."""
        return f"{self.OWN_DIR}/{name}"

    def ensure(self, repos: list) -> list:
        """Create or reuse the worktrees, each detached at its repo's HEAD and
        clean. Returns what it did, for the log."""
        refuse_on_windows()
        self.root.mkdir(parents=True, exist_ok=True)
        self._unlock_all()            # a previous run, or a crash mid-update, left it locked
        drop_stale_own_checkout(self.root)
        notes = []
        for repo, name in checkout_names(repos).items():
            common = _git_common_dir(repo)
            # --verify: a bare `rev-parse HEAD` echoes "HEAD" on failure
            head = (_git(repo, "rev-parse", "--verify", "HEAD", check=False).strip()
                    if common else "")
            if not head:
                raise OrchestratorError(
                    f"{repo} has no committed revision: this reviewer checks one "
                    "out to read (commit first, or review with --reviewer claude or glm)")
            worktree = self.root / name
            if worktree.is_symlink():
                worktree.unlink()
            if worktree.exists() and _git_common_dir(worktree) != common:
                notes.append(f"removed {worktree}: it was not a checkout of {repo}")
                shutil.rmtree(worktree, ignore_errors=True)
            if not worktree.exists():
                _git(repo, "worktree", "add", "--force", "--detach", str(worktree), head)
                notes.append(f"{name}: checked out {repo.name}@{head[:10]} "
                             "(detached, read-only)")
            elif _git(worktree, "rev-parse", "HEAD").strip() != head:
                _git(worktree, "checkout", "--detach", head)
                notes.append(f"{name}: moved to {repo.name}@{head[:10]}")
            if _git(worktree, "status", "--porcelain").strip():
                _git(worktree, "checkout", "--", ".")
                _git(worktree, "clean", "-fdx")
                notes.append(f"{name}: discarded changes left in the review checkout")
            self.worktrees[repo] = worktree
        _save_worktrees(self.root, self.worktrees)
        self.lock()
        return notes

    # -- read-only on disk -------------------------------------------------
    # The layer that needs no cooperation from the provider's CLI: the
    # whole workspace - the checkouts, the document copies, a guard file -
    # is stripped of write permission, so a write from inside a reviewer
    # session fails with "permission denied" even when no hook is loaded (a
    # hook that fails to execute protects nothing, 1.5.25). The engine opens
    # only its own corner (writable()) around its updates, and everything
    # before it deletes anything. A symlink is never followed: a checkout may
    # link to the owner's files, and those are not ours to touch.

    @staticmethod
    def _chmod(path: Path, writable: bool) -> None:
        if path.is_symlink():
            return
        try:
            mode = path.stat().st_mode & 0o7777
            new = (mode | 0o200) if writable else (mode & ~0o222)
            if new != mode:
                path.chmod(new)
        except FileNotFoundError:
            return                     # gone while we walked: nothing left to change
        except OSError as e:
            raise OrchestratorError(
                f"could not make the review workspace {'writable' if writable else 'read-only'} "
                f"({path}: {e}) - isolated roles need a filesystem that supports "
                "file permissions")

    def _chmod_tree(self, top: Path, writable: bool) -> None:
        """top and everything below it (top itself, when it is a file)."""
        if top.is_symlink():
            return
        if not top.is_dir():
            self._chmod(top, writable)
            return
        for dirpath, dirnames, filenames in os.walk(top, topdown=True):
            here = Path(dirpath)
            self._chmod(here, writable)
            for name in filenames:
                if not (here / name).is_symlink():
                    self._chmod(here / name, writable)
            dirnames[:] = [d for d in dirnames if not (here / d).is_symlink()]

    def _chmod_ours(self, writable: bool) -> None:
        """The root directory itself and everything in it that is not a
        checkout: the guard file and the document copies. A handful of files,
        however large the repositories are."""
        skip = {w.resolve() for w in self.worktrees.values()}
        self._chmod(self.root, writable)
        for entry in self.root.iterdir():
            if entry.resolve() not in skip:
                self._chmod_tree(entry, writable)

    def _unlock_all(self) -> None:
        self._chmod_tree(self.root, True)

    def lock(self) -> None:
        self._chmod_ours(False)
        for worktree in self.worktrees.values():
            self._chmod_tree(worktree, False)
        self.locked = True

    def is_locked(self) -> bool:
        """False when any part of the workspace accepts a write - a crash
        between two engine updates, or a filesystem that ignores the mode."""
        paths = [self.root, self.root / self.OWN_DIR, *self.worktrees.values()]
        try:
            return not any(p.exists() and os.stat(p).st_mode & 0o222 for p in paths)
        except OSError:
            return False

    def writable(self):
        """Context manager: our corner writable inside, read-only again
        after, including on an exception."""
        return _Writable(self)

    def read_only_proof(self) -> list:
        """Try, as this same user, to create a file at the root, in our
        document directory and in every checkout, and to append to the guard
        file. Returns where that SUCCEEDED - empty means the workspace really
        is read-only on disk (root ignores file modes: then nothing is)."""
        leaked = []
        targets = [self.root / "countersign-write-probe",
                   self.root / self.OWN_DIR / "countersign-write-probe"]
        targets += [w / "countersign-write-probe" for w in self.worktrees.values()]
        for target in targets:
            try:
                target.write_text("probe", encoding="utf-8")
            except OSError:
                continue
            leaked.append(str(target))
            try:
                target.unlink()
            except OSError:
                pass
        hook = self.root / ".agents" / "hooks.json"
        try:
            with hook.open("a", encoding="utf-8"):
                leaked.append(f"{hook} (writable)")
        except OSError:
            pass
        return leaked

    def place(self, source: Path, name: Optional[str] = None) -> str:
        """Copy a file of ours in (the plan, an intent doc, a patch) and return
        its workspace-relative reference. The same source keeps its name."""
        source = Path(source)
        if name is None:
            name = self._placed.get(source)
        if name is None:
            name, n = source.name, 2
            while name in self._placed.values():
                name, n = f"{source.stem}-{n}{source.suffix}", n + 1
        dest = self.root / self.OWN_DIR / name
        with self.writable():
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, dest)
        self._placed[source] = name
        return self.ref(name)

    def write_text(self, name: str, text: str) -> str:
        """A file of ours written in place (not copied); returns its
        workspace-relative reference."""
        dest = self.root / self.OWN_DIR / name
        with self.writable():
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(text, encoding="utf-8")
        return self.ref(name)

    def _own_state(self) -> dict:
        """Everything under the root except the worktrees, as path -> content
        hash ("dir" for a directory, "link:<target>" for a symlink)."""
        state = {}
        skip = {w.resolve() for w in self.worktrees.values()}

        def walk(directory: Path, prefix: str) -> None:
            try:
                entries = sorted(directory.iterdir())
            except OSError:
                return
            for entry in entries:
                rel = prefix + entry.name
                try:
                    if entry.is_symlink():
                        state[rel] = "link:" + os.readlink(entry)
                    elif entry.is_dir():
                        if entry.resolve() in skip:
                            continue
                        state[rel] = "dir"
                        walk(entry, rel + "/")
                    elif entry.is_file():
                        state[rel] = _sha256(entry)
                except OSError:
                    state[rel] = "unreadable"

        walk(self.root, "")
        return state

    def snapshot(self, owner_repos: list, ignore: list = ()) -> dict:
        """What the reviewer must leave alone: per worktree HEAD and every
        status entry (untracked and ignored included); the same minus ignored
        entries for the owner's checkouts (an editor may touch those), plus the
        content hash of every file git lists as changed there; and our own
        files under the root.

        `ignore` lists directories of OURS inside an owner's checkout (the
        plan's history dir: the guard's audit log lands there while the
        reviewer runs) - their status entries are left out, or countersign
        would flag its own bookkeeping as the reviewer's doing."""
        snap = {"worktree": {}, "owner": owner_snapshot(owner_repos, ignore), "own": self._own_state()}
        for worktree in self.worktrees.values():
            snap["worktree"][str(worktree)] = (
                _git(worktree, "rev-parse", "HEAD").strip(),
                frozenset(_git(worktree, "status", "--porcelain", "-uall",
                               "--ignored").splitlines()))
        return snap

    @staticmethod
    def changed(before: dict, after: dict) -> list:
        """Differences between two snapshots, as readable lines."""
        diffs = []
        for area, label in (("worktree", "review checkout"), ("owner", "your checkout")):
            b, a = before.get(area) or {}, after.get(area) or {}
            for path, (head, status, *rest) in b.items():
                if path not in a:
                    diffs.append(f"{label} {path}: gone")
                    continue
                new_head, new_status, *new_rest = a[path]
                if new_head != head:
                    diffs.append(f"{label} {path}: HEAD moved {head[:10]} -> {new_head[:10]}")
                fresh = sorted(new_status - status)
                diffs += [f"{label} {path}: {line.strip()}" for line in fresh]
                # content changes of files that were already listed above
                appeared = {ln[3:].strip('"').split(" -> ")[-1] for ln in fresh}
                old_hashes, new_hashes = (rest or [{}])[0], (new_rest or [{}])[0]
                for name in sorted(set(old_hashes) | set(new_hashes)):
                    if name in appeared or old_hashes.get(name) == new_hashes.get(name):
                        continue
                    what = ("modified" if name in old_hashes and name in new_hashes
                            else "created" if name in new_hashes else "removed")
                    diffs.append(f"{label} {path}: {name} (uncommitted file) {what}")
        b, a = before.get("own") or {}, after.get("own") or {}
        for path in sorted(set(b) | set(a)):
            if b.get(path) == a.get(path):
                continue
            what = "created" if path not in b else "removed" if path not in a else "modified"
            diffs.append(f"review workspace: {path} {what}")
        return diffs

    def save_diff(self, history_dir: Path, label: str) -> Optional[Path]:
        """The worktrees' status, working-tree diff and new files: the record
        of what a misbehaving reviewer did."""
        parts = []
        for worktree in self.worktrees.values():
            parts += [f"### {worktree}\n",
                      _git(worktree, "status", "--porcelain", "-uall", check=False),
                      _git(worktree, "diff", check=False)]
            for f in _git(worktree, "ls-files", "--others", "--exclude-standard",
                          check=False).split():
                path = worktree / f
                parts.append(f"\n--- new file: {f} ---\n")
                if path.is_file() and path.stat().st_size < 200_000:
                    parts.append(path.read_text(encoding="utf-8", errors="replace"))
        history_dir.mkdir(parents=True, exist_ok=True)
        out = history_dir / f"{self.RECORD_PREFIX}-repo-change-{label}.diff"
        out.write_text("\n".join(parts) if parts else "(no worktree)\n", encoding="utf-8")
        return out

    def remove(self) -> list:
        """Drop the worktrees and the root. Only for a workspace nothing will
        resume from; what could not be removed comes back as notes."""
        notes = []
        try:
            self._unlock_all()            # nothing can be deleted while read-only
        except OrchestratorError as e:
            notes.append(str(e))
        self.load()
        for repo, worktree in list(self.worktrees.items()):
            if Path(repo).is_dir():
                if worktree.exists():
                    _git(repo, "worktree", "remove", "--force", str(worktree), check=False)
                _git(repo, "worktree", "prune", check=False)
        shutil.rmtree(self.root, ignore_errors=True)
        if self.root.exists():
            notes.append(f"could not remove the review workspace {self.root}")
        else:
            state_path(self.root).unlink(missing_ok=True)
        self.worktrees.clear()
        return notes


class WriteWorkspace:
    """Isolated writable worktrees for implementation and audit-fix passes.

    <root>/countersign/<name>   placed plan / fix-plan files (locked read-only)
    <root>/<repo name>/         writable detached git worktree per target repo
    state_path(root)            which directory holds which repository
    The owner's checkout is NEVER edited while a provider runs here; only
    explicit apply (or a verified audit) lands changes into the owner's tree.
    """

    OWN_DIR = OWN_DIR

    def __init__(self, root: Path):
        self.root = Path(root)
        self.worktrees: dict = {}     # resolved owner repo -> worktree path
        self.bases: dict = {}         # resolved owner repo -> base commit sha
        self._placed: dict = {}

    @classmethod
    def for_run(cls, prefix: str, key_parts: list) -> "WriteWorkspace":
        key = hashlib.md5("|".join(sorted(key_parts)).encode()).hexdigest()[:10]
        return cls(Path.home() / ".countersign" / "wt" / f"{prefix}-{key}")

    def load(self) -> "WriteWorkspace":
        """Recover the checkouts an earlier process made here."""
        if not self.worktrees:
            self.worktrees = _load_worktrees(self.root)
        return self

    def writable(self):
        """Context manager: our own files writable inside, read-only after."""
        return _Writable(self)

    def lock(self) -> None:
        self._chmod_ours(False)

    def git_pointers(self) -> dict:
        """Each checkout's `.git` file. It names the directory git reads
        configuration (and so commands to run) from, and git is run in these
        checkouts afterwards: an edit pass must leave it as it was."""
        out = {}
        for wt in self.worktrees.values():
            pointer = wt / ".git"
            out[wt.name] = (pointer.read_bytes()
                            if pointer.is_file() and not pointer.is_symlink() else None)
        return out

    def ref(self, name: str) -> str:
        return f"{self.OWN_DIR}/{name}"

    def _chmod_ours(self, writable: bool) -> None:
        skip = {w.resolve() for w in self.worktrees.values()}
        for name in (".agents", self.OWN_DIR):
            p = self.root / name
            if p.exists() and p.resolve() not in skip:
                ReviewWorkspace._chmod_tree(ReviewWorkspace(self.root), p, writable)

    def ensure(self, repos: list, *, reset: bool = False,
               seed_diffs: Optional[dict] = None,
               revisions: Optional[dict] = None) -> list:
        """Create or reuse writable detached worktrees for `repos`.

        When `seed_diffs` maps resolved repo -> git diff text (e.g. Claude's
        uncommitted working-tree changes before an auditor applies a fix),
        the diff is applied onto a clean checkout and recorded as a temporary
        snapshot commit so `diff_since_base()` isolates the auditor's fix.
        `revisions` maps resolved repo -> commit to check out instead of HEAD.
        """
        refuse_on_windows()
        self.root.mkdir(parents=True, exist_ok=True)
        self._chmod_ours(True)
        drop_stale_own_checkout(self.root)
        notes = []
        for repo, name in checkout_names(repos).items():
            common = _git_common_dir(repo)
            want = (revisions or {}).get(repo) or "HEAD"
            head = (_git(repo, "rev-parse", "--verify", want, check=False).strip()
                    if common else "")
            if not head:
                raise OrchestratorError(
                    f"{repo} has no committed revision: an isolated worktree needs a "
                    "committed HEAD to branch from")
            wt = self.root / name
            if wt.is_symlink():
                wt.unlink()
            if wt.exists() and _git_common_dir(wt) != common:
                shutil.rmtree(wt, ignore_errors=True)
            if not wt.exists():
                _git(repo, "worktree", "add", "--force", "--detach", str(wt), head)
                notes.append(f"{name}: checked out {repo.name}@{head[:10]} (writable worktree)")
            elif reset:
                _git(wt, "reset", "--hard")
                _git(wt, "checkout", "--detach", head)
                _git(wt, "clean", "-fdx")
                notes.append(f"{name}: reset worktree to {repo.name}@{head[:10]}")
            base_sha = _git(wt, "rev-parse", "HEAD").strip()
            if seed_diffs and repo in seed_diffs and seed_diffs[repo].strip():
                proc = subprocess.run(
                    ["git", "-C", str(wt), "apply", "--whitespace=nowarn", "-"],
                    input=seed_diffs[repo], capture_output=True, text=True,
                    encoding="utf-8", errors="replace", timeout=60,
                )
                if proc.returncode != 0:
                    raise OrchestratorError(
                        f"could not seed audit-fix worktree for {repo.name}: "
                        f"{(proc.stderr or proc.stdout).strip()[:300]}")
                _git(wt, "add", "-A")
                _git(wt, "-c", "user.name=countersign-temp",
                     "-c", "user.email=countersign@local",
                     "commit", "--allow-empty", "--no-verify",
                     "-m", "countersign pre-fix baseline")
                base_sha = _git(wt, "rev-parse", "HEAD").strip()
                notes.append(f"{name}: seeded uncommitted working-tree state as pre-fix base {base_sha[:10]}")
            self.worktrees[repo] = wt
            self.bases[repo] = base_sha
        _save_worktrees(self.root, self.worktrees)
        return notes

    def place(self, source: Path, name: Optional[str] = None) -> str:
        source = Path(source)
        if name is None:
            name = self._placed.get(source) or source.name
        dest = self.root / self.OWN_DIR / name
        with self.writable():
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, dest)
        self._placed[source] = name
        return self.ref(name)

    def write_text(self, name: str, text: str) -> str:
        dest = self.root / self.OWN_DIR / name
        with self.writable():
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(text, encoding="utf-8")
        return self.ref(name)

    def collect_diffs(self) -> list:
        """Per-repo base..working-tree diff across all worktrees."""
        out = []
        for repo, wt in self.worktrees.items():
            base = self.bases.get(repo) or _git(wt, "rev-parse", "HEAD").strip()
            _git(wt, "add", "-A", "-N", "--", ".")
            diff = _git(wt, "diff", "--binary", base, "--", ".")
            names = [ln.strip() for ln in _git(
                wt, "diff", "--name-only", base, "--", ".").splitlines() if ln.strip()]
            out.append({
                "repo": repo, "worktree": wt, "base": base,
                "diff": diff, "paths": names,
            })
        return out

    def remove(self) -> list:
        notes = []
        try:
            self._chmod_ours(True)
        except OrchestratorError as e:
            notes.append(str(e))
        self.load()
        for repo, wt in list(self.worktrees.items()):
            if Path(repo).is_dir():
                if wt.exists():
                    _git(repo, "worktree", "remove", "--force", str(wt), check=False)
                _git(repo, "worktree", "prune", check=False)
        shutil.rmtree(self.root, ignore_errors=True)
        if self.root.exists():
            notes.append(f"could not remove write workspace {self.root}")
        else:
            state_path(self.root).unlink(missing_ok=True)
        self.worktrees.clear()
        self.bases.clear()
        return notes
