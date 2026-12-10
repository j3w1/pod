"""Reads from Git. Pod never copies what Git holds; it asks again when it needs the answer."""

import hashlib
import os
from pathlib import Path
import posixpath
import re
import subprocess

from .errors import PodError

SHA = re.compile(r"[0-9a-f]{40}")


def git(cwd: Path, *args: str, check: bool = True, no_replace: bool = False) -> subprocess.CompletedProcess:
    env = {**os.environ, "GIT_NO_REPLACE_OBJECTS": "1"} if no_replace else None
    try:
        done = subprocess.run(["git", *args], cwd=cwd, env=env, capture_output=True, timeout=120)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise PodError("git_unavailable", f"git {args[0]} did not complete: {exc}", fix="check the repository and retry") from exc
    if check and done.returncode != 0:
        raise PodError("git_failed", f"git {' '.join(args)}: {done.stderr.decode(errors='replace').strip()[:300]}",
                       fix="resolve the Git error and retry")
    return done


def _text(cwd: Path, *args: str, no_replace: bool = False) -> str:
    return git(cwd, *args, no_replace=no_replace).stdout.decode().strip()


def root(cwd: Path) -> Path:
    done = git(cwd, "rev-parse", "--show-toplevel", check=False)
    if done.returncode != 0:
        raise PodError("not_a_repository", f"{cwd} is not inside a Git worktree.", fix="run Pod from the objective's worktree")
    return Path(done.stdout.decode().strip())


def main_checkout(cwd: Path) -> Path:
    """The repository's main checkout, which Orca registers; a linked worktree is not a repository to Orca."""
    # -z separates fields with NUL, so a path holding a newline is read whole.
    listing = git(cwd, "worktree", "list", "--porcelain", "-z").stdout.decode().split("\0")
    first = listing[0] if listing else ""
    bare = len(listing) > 1 and listing[1] == "bare"
    return Path(first[len("worktree "):]) if first.startswith("worktree ") and not bare else root(cwd)


def repository(cwd: Path) -> tuple[str, str | None]:
    """A stable id for this repository's logs, and its GitHub `owner/name` when the origin names one."""
    url = git(cwd, "config", "--get", "remote.origin.url", check=False).stdout.decode().strip()
    match = re.search(r"github\.com[:/]+([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+?)(?:\.git)?/?$", url)
    if match:
        slug = f"{match[1]}/{match[2]}"
        return re.sub(r"[^a-z0-9._-]", "-", slug.lower().replace("/", "--")), slug
    common = Path(_text(cwd, "rev-parse", "--path-format=absolute", "--git-common-dir"))
    return "local-" + hashlib.sha256(str(common).encode()).hexdigest()[:16], None


def commit(cwd: Path, ref: str = "HEAD", *, no_replace: bool = False) -> str:
    done = git(cwd, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}", check=False, no_replace=no_replace)
    value = done.stdout.decode().strip()
    if done.returncode != 0 or not SHA.fullmatch(value):
        raise PodError("commit_unknown", f"{ref} does not name a commit in this repository.",
                       fix="fetch it or name an existing commit")
    return value


def known(cwd: Path, ref: str, *, no_replace: bool = False) -> str | None:
    """The commit a ref names, or None when this repository has no such ref."""
    try:
        return commit(cwd, ref, no_replace=no_replace)
    except PodError as exc:
        if exc.code != "commit_unknown":
            raise
        return None


def tree(cwd: Path, ref: str = "HEAD", *, no_replace: bool = False) -> str:
    return _text(cwd, "rev-parse", "--verify", f"{ref}^{{tree}}", no_replace=no_replace)


def branch(cwd: Path) -> str | None:
    value = git(cwd, "symbolic-ref", "--quiet", "--short", "HEAD", check=False).stdout.decode().strip()
    return value or None


def dirty(cwd: Path, *, untracked: bool = True, no_replace: bool = False) -> list[str]:
    """Paths with uncommitted changes, and untracked files unless told to leave them out."""
    out = git(cwd, "status", "--porcelain=v1", "-z", f"--untracked-files={'normal' if untracked else 'no'}",
              no_replace=no_replace).stdout.decode(errors="replace")
    return [item[3:] for item in out.split("\0") if item]


def _submodules(cwd: Path) -> list[tuple[str, str]]:
    """Gitlink paths in the index and their recorded commit SHAs, deduplicated and sorted by path."""
    out = git(cwd, "ls-files", "--stage", "-z", no_replace=True).stdout.decode(errors="surrogateescape")
    seen: dict[str, str] = {}
    for entry in out.split("\0"):
        if not entry or not entry.startswith("160000 "):
            continue
        meta, sep, rel = entry.partition("\t")
        if not sep or not rel:
            continue
        parts = meta.split()
        sha = parts[1] if len(parts) >= 2 else ""
        seen[rel] = "" if rel in seen else sha
    return sorted(seen.items())


def _tracked_state(cwd: Path, base: str | None, visited: set[Path]) -> str:
    if base == "HEAD":
        base = known(cwd, "HEAD", no_replace=True)
    status = git(cwd, "status", "--porcelain=v1", "-z", "--untracked-files=no",
                 "--ignore-submodules=untracked", no_replace=True).stdout
    cached_args = ("diff", "--binary", "--full-index", "--no-ext-diff", "--no-textconv", "--no-color",
                   "--no-renames", "--ignore-submodules=untracked", "--cached",
                   *([base] if base is not None else []), "--")
    cached = git(cwd, *cached_args, no_replace=True).stdout
    worktree = git(cwd, "diff", "--binary", "--full-index", "--no-ext-diff", "--no-textconv", "--no-color",
                   "--no-renames", "--ignore-submodules=untracked", "--", no_replace=True).stdout
    sub_entries: list[tuple[str, str, str, str]] = []
    for rel, expected in _submodules(cwd):
        sub_root = cwd / rel
        if sub_root.is_symlink() or not (sub_root.is_dir() and (sub_root / ".git").exists()):
            continue
        resolved = sub_root.resolve()
        if resolved in visited:
            continue
        sub_head = known(sub_root, "HEAD", no_replace=True)
        sub_tree = tree(sub_root, sub_head, no_replace=True) if sub_head is not None else ""
        sub_state = _tracked_state(sub_root, sub_head, visited | {resolved})
        if sub_head != expected or sub_state:
            sub_entries.append((rel, sub_head or "", sub_tree, sub_state))
    if not status and not cached and not worktree and not sub_entries:
        return ""
    digest = hashlib.sha256()
    digest.update(status)
    digest.update(b"\0--cached\0")
    digest.update(cached)
    digest.update(b"\0--worktree\0")
    digest.update(worktree)
    if sub_entries:
        digest.update(b"\0--submodules\0")
        for rel, sub_head, sub_tree, sub_state in sub_entries:
            rel_bytes = rel.encode(errors="surrogateescape")
            digest.update(f"{len(rel_bytes)}:".encode())
            digest.update(rel_bytes)
            digest.update(f"\0{sub_head}\0{sub_tree}\0{sub_state}\0".encode())
    return digest.hexdigest()


def tracked_state(cwd: Path, base: str | None = "HEAD") -> str:
    """A digest of every tracked change in the index and working tree against `base`, recursively into submodules, ignoring untracked files."""
    return _tracked_state(cwd, base, {cwd.resolve()})


def fetch(cwd: Path, remote: str, name: str) -> str | None:
    """Bring the remote branch up to date and return its commit; None when it cannot be read."""
    if git(cwd, "fetch", "--quiet", "--no-tags", remote, name, check=False).returncode != 0:
        return None
    done = git(cwd, "rev-parse", "--verify", "--quiet", "FETCH_HEAD^{commit}", check=False)
    return done.stdout.decode().strip() or None


def merge_base(cwd: Path, one: str, other: str) -> str | None:
    done = git(cwd, "merge-base", one, other, check=False)
    return done.stdout.decode().strip() or None


def is_ancestor(cwd: Path, older: str, newer: str) -> bool:
    return git(cwd, "merge-base", "--is-ancestor", older, newer, check=False).returncode == 0


def changed(cwd: Path, base: str, head: str) -> list[str]:
    """Every path whose content differs between two commits; a rename is both of its paths."""
    out = git(cwd, "diff", "--name-only", "--no-renames", "-z", base, head).stdout.decode(errors="surrogateescape")
    return sorted(item for item in out.split("\0") if item)


def blobs(cwd: Path, ref: str, paths_: list[str]) -> dict:
    """File mode and blob id per path at a commit, as one comparable value; a path absent there maps to None."""
    result = dict.fromkeys(paths_)
    if not paths_:
        return result
    out = git(cwd, "ls-tree", "-r", "-z", ref).stdout.decode(errors="surrogateescape")
    wanted = set(paths_)
    for item in out.split("\0"):
        if not item:
            continue
        meta, _, name = item.partition("\t")
        if name in wanted:
            result[name] = f"{meta.split()[0]} {meta.split()[2]}"
    return result


def identities(cwd: Path, ref: str, names: list[str]) -> dict:
    """What each path is at a commit, file or directory alike: a directory changes when anything under it does.

    `.` is the whole tree. A path absent at the commit maps to None.
    """
    result = dict.fromkeys(names)
    for name in names:
        if name == ".":
            result[name] = tree(cwd, ref)
            continue
        out = git(cwd, "ls-tree", "-z", ref, "--", name).stdout.decode(errors="surrogateescape")
        entry = next((item for item in out.split("\0") if item.partition("\t")[2] == name), None)
        result[name] = entry.partition("\t")[0] if entry else None
    return result


def show(cwd: Path, ref: str, name: str) -> str | None:
    """A file's text at a commit, or None when it is not there."""
    done = git(cwd, "show", f"{ref}:{name}", check=False)
    return done.stdout.decode(errors="replace") if done.returncode == 0 else None


def declared(values: list[str] | None, *, keep_root: bool = False) -> list[str]:
    """Declared paths in one spelling, relative to the repository root. A path that leaves it is refused.

    The root itself means the whole tree: an empty list for paths a worker may change, or `.` when
    `keep_root` asks for it by name.
    """
    result = []
    for value in values or []:
        if not value.strip():
            continue
        name = posixpath.normpath(value.strip())
        if name.startswith("/") or name == ".." or name.startswith("../"):
            raise PodError("path_invalid", f"{value!r} is not a path inside the repository.",
                           fix="name paths relative to the repository root, such as src/app")
        if name != ".":
            result.append(name)
        else:
            return ["."] if keep_root else []
    return result


def under(name: str, prefixes: list[str]) -> bool:
    """Whether a path is one of the declared paths or inside a declared directory."""
    return any(name == prefix.rstrip("/") or name.startswith(prefix.rstrip("/") + "/") or prefix in (".", "")
               for prefix in prefixes)


def overlap(one: list[str], other: list[str]) -> bool:
    """Whether two declared path sets can touch the same file. An empty set means the whole tree."""
    if not one or not other:
        return True
    return any(under(a.rstrip("/"), [b]) or under(b.rstrip("/"), [a]) for a in one for b in other)
