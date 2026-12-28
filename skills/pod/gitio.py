"""Reads from Git. Pod never copies what Git holds; it asks again when it needs the answer."""

import hashlib
from pathlib import Path
import posixpath
import re
import subprocess

from .errors import PodError

SHA = re.compile(r"[0-9a-f]{40}")


def git(cwd: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    try:
        done = subprocess.run(["git", *args], cwd=cwd, capture_output=True, timeout=120)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise PodError("git_unavailable", f"git {args[0]} did not complete: {exc}", fix="check the repository and retry") from exc
    if check and done.returncode != 0:
        raise PodError("git_failed", f"git {' '.join(args)}: {done.stderr.decode(errors='replace').strip()[:300]}",
                       detail={"exit_code": done.returncode}, fix="resolve the Git error and retry")
    return done


def _text(cwd: Path, *args: str) -> str:
    return git(cwd, *args).stdout.decode().strip()


def root(cwd: Path) -> Path:
    done = git(cwd, "rev-parse", "--show-toplevel", check=False)
    if done.returncode != 0:
        raise PodError("not_a_repository", f"{cwd} is not inside a Git worktree.", fix="run Pod from the objective's worktree")
    return Path(done.stdout.decode().strip())


def _worktree_blocks(cwd: Path) -> list[str]:
    # -z separates fields with NUL, so a path holding a newline is read whole.
    out = git(cwd, "worktree", "list", "--porcelain", "-z").stdout.decode(errors="surrogateescape")
    blocks = out.removesuffix("\0\0").split("\0\0")
    if not out.endswith("\0\0") or any(not block.startswith("worktree /") for block in blocks):
        raise PodError("git_unavailable", "Git returned an incomplete worktree listing.")
    return blocks


def main_checkout(cwd: Path) -> Path:
    """The repository's main checkout, which Orca registers; a linked worktree is not a repository to Orca."""
    first, *fields = _worktree_blocks(cwd)[0].split("\0")
    return root(cwd) if "bare" in fields else Path(first.removeprefix("worktree "))


def worktrees(cwd: Path) -> list[dict]:
    """Every worktree Git lists, main first. The locked field holds the reason."""
    return [dict(field.partition(" ")[::2] for field in block.split("\0")) for block in _worktree_blocks(cwd)]


def repository(cwd: Path) -> tuple[str, str | None]:
    """A stable id for this repository's logs, and its GitHub `owner/name` when the origin names one."""
    url = git(cwd, "config", "--get", "remote.origin.url", check=False).stdout.decode().strip()
    match = re.search(r"github\.com[:/]+([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+?)(?:\.git)?/?$", url)
    if match:
        slug = f"{match[1]}/{match[2]}"
        return re.sub(r"[^a-z0-9._-]", "-", slug.lower().replace("/", "--")), slug
    common = Path(_text(cwd, "rev-parse", "--path-format=absolute", "--git-common-dir"))
    return "local-" + hashlib.sha256(str(common).encode()).hexdigest()[:16], None


def commit(cwd: Path, ref: str = "HEAD") -> str:
    done = git(cwd, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}", check=False)
    value = done.stdout.decode().strip()
    if done.returncode != 0 or not SHA.fullmatch(value):
        raise PodError("commit_unknown", f"{ref} does not name a commit in this repository.",
                       fix="fetch it or name an existing commit")
    return value


def known(cwd: Path, ref: str) -> str | None:
    """The commit a ref names, or None when this repository has no such ref."""
    try:
        return commit(cwd, ref)
    except PodError:
        return None


def branch_tip(cwd: Path, name: str | None) -> str | None:
    """Only a confirmed absent branch permits landing without a tip."""
    if not name:
        return None
    ref = f"refs/heads/{name}"
    done = git(cwd, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}", check=False)
    if done.returncode == 0:
        value = done.stdout.decode(errors="replace").strip()
        if SHA.fullmatch(value):
            return value
        raise PodError("git_unavailable", "Git returned an unreadable branch tip.")
    if done.returncode == 1 and not done.stderr:
        exists = git(cwd, "show-ref", "--exists", ref, check=False)
        if exists.returncode == 2:
            return None
        if exists.returncode:
            done = exists
    raise PodError("git_failed", "The local branch tip is unreadable.", {"exit_code": done.returncode})


def tree(cwd: Path, ref: str = "HEAD") -> str:
    return _text(cwd, "rev-parse", "--verify", f"{ref}^{{tree}}")


def branch(cwd: Path) -> str | None:
    value = git(cwd, "symbolic-ref", "--quiet", "--short", "HEAD", check=False).stdout.decode().strip()
    return value or None


def dirty(cwd: Path, *, untracked: bool = True) -> list[str]:
    """Paths with uncommitted changes, and untracked files unless told to leave them out."""
    out = git(cwd, "status", "--porcelain=v1", "-z", f"--untracked-files={'normal' if untracked else 'no'}").stdout.decode(errors="replace")
    return [item[3:] for item in out.split("\0") if item]


def fetch(cwd: Path, remote: str, name: str, *, check: bool = False) -> str | None:
    """Read the object id from this fetch, even if another reader fetches before we return."""
    source, dest = f"refs/heads/{name}", f"refs/remotes/{remote}/{name}"
    if git(cwd, "check-ref-format", source, check=check).returncode:
        return None
    # Ignore configured refspecs and never follow a symbolic destination into a local branch.
    symbolic = git(cwd, "symbolic-ref", "--quiet", dest, check=False)
    if symbolic.returncode != 1:
        if check and symbolic.returncode:
            raise PodError("git_failed", "The tracking ref could not be read.", {"exit_code": symbolic.returncode})
        return None
    done = git(cwd, "fetch", "--porcelain", "--verbose", "--no-tags", "--no-prune", "--no-write-fetch-head",
               "--refmap=", remote, f"+{source}:{dest}", check=check)
    if done.returncode:
        return None
    # Porcelain gives flag, old id, new id and destination. The fast-forward flag is a space.
    for line in done.stdout.decode().splitlines():
        fields = line[1:].split()
        if len(fields) == 3 and fields[2] == dest and SHA.fullmatch(fields[1]):
            return fields[1]
    return None


def merge_base(cwd: Path, one: str, other: str) -> str | None:
    done = git(cwd, "merge-base", one, other, check=False)
    return done.stdout.decode().strip() or None


def _decision(done, strict):
    if strict and done.returncode not in (0, 1):
        raise PodError("git_failed", "Git could not decide containment.", {"exit_code": done.returncode})
    return done.returncode == 0


def is_ancestor(cwd: Path, older: str, newer: str, *, strict=False) -> bool:
    return _decision(git(cwd, "merge-base", "--is-ancestor", older, newer, check=False), strict)


def holds(cwd: Path, head: str, work: str, *, strict=False) -> bool:
    """Whether a commit's work is in another: contained, or merging it would leave the other's tree as it is."""
    if is_ancestor(cwd, work, head, strict=strict):
        return True
    done = git(cwd, "merge-tree", "--write-tree", head, work, check=False)
    clean = _decision(done, strict)
    merged = done.stdout.decode(errors="replace").split("\n")[0]
    if strict and not SHA.fullmatch(merged):
        raise PodError("git_failed", "Git returned no merge tree.", {"exit_code": done.returncode or None})
    if not clean:
        return False
    target = tree(cwd, head)
    if strict and not SHA.fullmatch(target):
        raise PodError("git_unavailable", "Git returned an unreadable tree.")
    return merged == target


def remote_branch(cwd: Path, name: str) -> tuple[str | None, str | None]:
    """The remote's default branch and the commit its branch `name` is at, read now; None for one it does not have."""
    branch = f"refs/heads/{name}"
    lines = _text(cwd, "ls-remote", "--symref", "origin", "HEAD", branch).splitlines()
    default, refs = None, {}
    for line in lines:
        value, _, ref = line.partition("\t")
        if ref == "HEAD" and value.startswith("ref: refs/heads/"):
            default = value.removeprefix("ref: refs/heads/")
        elif ref and SHA.fullmatch(value):
            refs[ref] = value
        else:
            raise PodError("git_unavailable", "Git returned an unreadable remote ref.")
    if "HEAD" not in refs and branch not in refs:
        raise PodError("git_unavailable", "Git returned no remote refs.")
    return default, refs.get(branch)


def ignored(cwd: Path) -> list[str]:
    out = git(cwd, "status", "--porcelain=v1", "-z", "--ignored").stdout.decode(errors="replace")
    return [item[3:] for item in out.split("\0") if item.startswith("!! ")]


def changed(cwd: Path, base: str, head: str) -> list[str]:
    """Every path whose content differs between two commits; a rename is both of its paths."""
    out = git(cwd, "diff", "--name-only", "--no-renames", "--ignore-submodules=none", "-z", base, head).stdout.decode(errors="surrogateescape")
    return sorted(item for item in out.split("\0") if item)


def listing(cwd: Path, ref: str) -> dict[str, str]:
    """Every path at a commit with its file mode and blob id, as one comparable value."""
    out = git(cwd, "ls-tree", "-r", "-z", ref).stdout.decode(errors="surrogateescape")
    result = {}
    for item in out.split("\0"):
        if not item:
            continue
        meta, _, name = item.partition("\t")
        result[name] = f"{meta.split()[0]} {meta.split()[2]}"
    return result


def blobs(cwd: Path, ref: str, paths_: list[str], *, trees: dict | None = None) -> dict:
    """File mode and blob id per path at a commit, as one comparable value; a path absent there maps to None.

    `trees` is a caller's own cache of listings by ref, for one computation over one repository."""
    if not paths_:
        return dict.fromkeys(paths_)
    if trees is None:
        found = listing(cwd, ref)
    else:
        if ref not in trees:
            try:
                trees[ref] = listing(cwd, ref)
            except PodError as exc:      # an unreadable commit is tried once per command, not once per use
                trees[ref] = exc
        found = trees[ref]
        if isinstance(found, PodError):
            raise found
    return {name: found.get(name) for name in paths_}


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
