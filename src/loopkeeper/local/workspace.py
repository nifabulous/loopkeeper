"""Stage a review workspace from git: diff, trusted blobs, signed manifest (spec 6.1 to 6.6).

Ported from player-stat-app ``scripts/local-loopkeeper-review.js``. Trusted
files are read only from the merge base via ``git ls-tree`` and
``git cat-file``, never from the working tree.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import os
import posixpath
import re
import secrets
import stat
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from ..attestation import sign_caller_attestation
from ..errors import ConfigError, TrustError
from ..prompt import PreviousFinding
from .base import base_candidates, resolve_commit, select_base
from .git import run_git, run_git_bytes, run_git_capped, stream_git
from .intent import ChangeIntent
from .paths import ensure_private_dir

POLICY_REL = ".github/codex/review-policy.md"
CONTEXT_LIST_REL = ".github/codex/context-files.txt"
DEFAULT_MAX_DIFF_BYTES = 80_000
MAX_DIFF_BYTES_LIMIT = 100_000
MAX_INPUT_BYTES = 120_000
LOCAL_KEY_ID = "local-default"
# Changed and untracked file lists go into the review input and the run record,
# so both the raw git output and the number of entries are capped.
MAX_FILE_LIST_BYTES = 256 * 1024
# Trusted inputs: at most this many context files, and the policy plus all
# context files together may not exceed MAX_INPUT_BYTES.
MAX_CONTEXT_FILES = 64
MAX_TRUST_KEY_BYTES = 64 * 1024
MAX_LISTED_FILES = 1000
TRUNCATION_NOTICE = "\n\n[truncated local diff at byte cap]\n"
# Full ref names, remote-tracking first: a local tag or branch named ``origin/main``
# cannot shadow them, a stale local ``main`` does not pull other people's merged work
# into the review, and the pre-push hook spells its bases the same way, so a hand
# review can satisfy the hook's cache.
# Diff options that stop repository attributes and user config from changing what
# the model sees: a committed ``.gitattributes`` with ``-diff`` or a textconv
# driver, or ``diff.external``, would otherwise replace the patch.
DIFF_OPTIONS = ("--no-color", "--text", "--no-ext-diff", "--no-textconv")
# A ref that names HEAD or a commit relative to it (HEAD, HEAD~1, @, @^, ...).
_HEAD_RELATIVE_RE = re.compile(r"^(?:HEAD|@)(?:[~^].*)?$", re.IGNORECASE)

# A revision from --base or --head: no leading "-" (git would read it as an
# option), no whitespace or control characters, bounded length.
_SAFE_REVISION_RE = re.compile(r"^[^-\s\x00-\x1f\x7f][^\s\x00-\x1f\x7f]{0,254}$")
_UNSAFE_PATH_RE = re.compile(r"[\x00-\x1f\x7f\\:]")
_OBJECT_SHA_RE = re.compile(r"^[0-9a-f]{40,64}$")


@dataclass(frozen=True)
class BaseRef:
    ref: str
    sha: str


@dataclass(frozen=True)
class CollectedDiff:
    branch: str
    head_sha: str
    tree_sha: str | None
    trusted_revision: str
    diff: str
    diff_truncated: bool
    changed_files: tuple[str, ...]
    untracked_files: tuple[str, ...]
    file_lists_truncated: bool = False


@dataclass(frozen=True)
class TrustedBlob:
    rel_path: str
    content: bytes
    sha256: str


@dataclass(frozen=True)
class TrustKey:
    path: Path
    key_id: str
    secret: bytes = field(repr=False)


@dataclass(frozen=True)
class StagedWorkspace:
    manifest_path: Path
    trusted_root: Path
    untrusted_root: Path
    manifest: dict[str, object]
    collected: CollectedDiff
    context_files: tuple[str, ...]
    signed: bool
    open_finding_count: int = 0


def check_revision(value: str, label: str) -> str:
    """Refuse a user-supplied revision that git could read as an option or that is malformed."""
    if not _SAFE_REVISION_RE.match(value):
        raise ConfigError(f"{label} {value!r} is not a safe git revision (no leading '-', spaces or control characters)")
    return value


def resolve_base(
    root: Path,
    requested: str | None,
    head_ref: str = "HEAD",
    remote: str | None = None,
    *,
    allow_same_head: bool = True,
) -> BaseRef:
    """``--base`` if given, else the shared closest-base resolver's selection.

    Refs relative to HEAD are refused: the trusted revision is the merge base, so a
    HEAD-relative base would let the author's own commits supply the review policy.
    """
    check_revision(head_ref, "--head")
    if requested is not None:
        check_revision(requested, "--base")
    if requested and _HEAD_RELATIVE_RE.match(requested):
        raise ConfigError(
            f'base ref "{requested}" is relative to HEAD; the trusted review policy would come from your own '
            "commits. Pass the branch you merge into, such as --base main"
        )
    if requested is not None:
        candidate_sha = resolve_commit(root, requested)
        if candidate_sha is None:
            raise ConfigError(f'base ref "{requested}" not found')
        return BaseRef(ref=requested, sha=candidate_sha)
    head_sha = resolve_commit(root, head_ref)
    if head_sha is None:
        raise ConfigError(f'head revision "{head_ref}" not found')
    try:
        selected = select_base(root, head_sha, remote=remote, allow_same_head=allow_same_head)
    except ConfigError:
        # Preserve the old diagnostic from collect_diff for an unrelated head:
        # a resolved candidate is still useful context even when no merge base exists.
        for candidate in base_candidates(root, remote):
            candidate_sha = resolve_commit(root, candidate)
            if candidate_sha is not None:
                merge_base = (run_git(root, ["merge-base", candidate_sha, head_sha], allow_failure=True) or "").strip()
                if not allow_same_head and merge_base == head_sha:
                    continue
                return BaseRef(ref=candidate, sha=candidate_sha)
        raise
    candidate_sha = resolve_commit(root, selected.ref)
    if candidate_sha is None:
        raise ConfigError(f'base ref "{selected.ref}" not found')
    return BaseRef(ref=selected.ref, sha=candidate_sha)


def slice_utf8(text: str, max_bytes: int) -> str:
    data = text.encode("utf-8")
    if len(data) <= max_bytes:
        return text
    end = max_bytes
    while end > 0 and (data[end] & 0xC0) == 0x80:
        end -= 1
    return data[:end].decode("utf-8")


def bound_utf8(text: str, max_bytes: int) -> tuple[str, bool]:
    """Cap *text* at *max_bytes* on a character boundary, notice included."""
    if len(text.encode("utf-8")) <= max_bytes:
        return text, False
    notice_bytes = len(TRUNCATION_NOTICE.encode("utf-8"))
    if max_bytes <= notice_bytes:
        return slice_utf8(TRUNCATION_NOTICE.lstrip(), max_bytes), True
    return slice_utf8(text, max_bytes - notice_bytes) + TRUNCATION_NOTICE, True


def normalize_safe_rel_path(raw: object) -> str:
    """Accept only canonical, relative, forward-slash repository paths."""
    rel = str(raw or "").strip()
    if not rel:
        raise TrustError("trusted path must be non-empty")
    if _UNSAFE_PATH_RE.search(rel) or rel.startswith("/"):
        raise TrustError(f"unsafe trusted path: {rel}")
    if any(segment in ("", ".", "..") for segment in rel.split("/")):
        raise TrustError(f"path traversal is not allowed in trusted path: {rel}")
    if posixpath.normpath(rel) != rel:
        raise TrustError(f"non-canonical trusted path: {rel}")
    return rel


def read_trusted_blob(
    root: Path, revision: str, raw_path: str, *, required: bool = True, max_bytes: int = MAX_INPUT_BYTES
) -> TrustedBlob | None:
    """Read a regular-file blob at *revision*. Symlinks and trees are refused.

    The blob's size is checked against *max_bytes* (the trusted input budget left)
    before its content is read.
    """
    rel = normalize_safe_rel_path(raw_path)
    listing = run_git_bytes(root, ["ls-tree", "-z", revision, "--", rel]).decode("utf-8", errors="replace")
    entry = next((item for item in listing.split("\0") if item), None)
    if entry is None:
        if not required:
            return None
        raise ConfigError(
            f"trusted file {rel} not found at {revision}; commit it and merge it into the base branch "
            "(reviews read setup files from the merge base, not the working tree)"
        )
    meta, _, entry_path = entry.partition("\t")
    parts = meta.split()
    if len(parts) != 3:
        raise TrustError(f"unexpected ls-tree output for trusted path: {rel}")
    mode, kind, object_sha = parts
    if entry_path != rel or kind != "blob" or mode not in ("100644", "100755") or not _OBJECT_SHA_RE.match(object_sha):
        raise TrustError(f"trusted path must be a regular non-symlink file blob at {revision}: {rel}")
    size_text = (run_git(root, ["cat-file", "-s", object_sha]) or "").strip()
    if not size_text.isdigit():
        raise TrustError(f"could not read the size of trusted file {rel} at {revision}")
    if int(size_text) > max_bytes:
        raise ConfigError(
            f"trusted file {rel} is larger than the {max_bytes} bytes left of the {MAX_INPUT_BYTES} byte "
            "trusted input limit (review policy plus context files)"
        )
    content = run_git_bytes(root, ["cat-file", "blob", object_sha])
    return TrustedBlob(rel_path=rel, content=content, sha256=hashlib.sha256(content).hexdigest())


def read_context_entries(root: Path, revision: str) -> list[str]:
    listing = read_trusted_blob(root, revision, CONTEXT_LIST_REL, required=False)
    if listing is None:
        return []
    try:
        text = listing.content.decode("utf-8")
    except UnicodeDecodeError:
        raise ConfigError(f"trusted file {CONTEXT_LIST_REL} is not UTF-8 at {revision}") from None
    entries: list[str] = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        rel = normalize_safe_rel_path(line)
        if rel not in entries:
            entries.append(rel)
            if len(entries) > MAX_CONTEXT_FILES:
                raise ConfigError(
                    f"trusted file {CONTEXT_LIST_REL} lists more than {MAX_CONTEXT_FILES} context files at {revision}"
                )
    return entries


def _lines(text: str | None) -> tuple[str, ...]:
    return tuple(line for line in (text or "").splitlines() if line)


def _capped_file_list(root: Path, args: list[str]) -> tuple[tuple[str, ...], bool]:
    """At most MAX_LISTED_FILES names from a NUL-separated git listing, and whether it was cut."""
    # A failed listing raises: an empty list would read as "no such files".
    data, truncated = run_git_capped(root, [*args, "-z"], MAX_FILE_LIST_BYTES)
    assert data is not None
    names = data.split(b"\0")
    if truncated:
        names = names[:-1]  # the last name may be cut mid-path
    entries = [name.decode("utf-8", errors="replace") for name in names if name]
    if len(entries) > MAX_LISTED_FILES:
        entries, truncated = entries[:MAX_LISTED_FILES], True
    return tuple(entries), truncated


def collect_diff(root: Path, base: BaseRef, head_ref: str, mode: str, max_diff_bytes: int) -> CollectedDiff:
    check_revision(head_ref, "--head")
    head_sha = (run_git(root, ["rev-parse", "--verify", f"{head_ref}^{{commit}}"]) or "").strip()
    current_sha = (run_git(root, ["rev-parse", "HEAD"]) or "").strip()
    if head_ref != "HEAD" and head_sha != current_sha and mode != "committed":
        raise ConfigError("--head for a non-checked-out commit requires --committed")
    branch = (run_git(root, ["rev-parse", "--abbrev-ref", "HEAD"]) or "").strip() if head_sha == current_sha else head_ref
    merge_base = (run_git(root, ["merge-base", base.sha, head_sha], allow_failure=True) or "").strip()
    if not merge_base:
        raise ConfigError(
            f"no merge base between {base.ref} and {head_sha[:12]}; refusing to choose a trusted revision"
        )
    if mode == "staged":
        target = ["--cached"]
    elif mode == "committed":
        target = [f"{merge_base}...{head_sha}"]
    else:
        target = [merge_base]
    # Read one byte past the cap: git is killed there, and bound_utf8 sees the
    # overflow and adds the truncation notice.
    raw_bytes, _ = run_git_capped(root, ["diff", *DIFF_OPTIONS, *target], max_diff_bytes + 1)
    raw_diff = (raw_bytes or b"").decode("utf-8", errors="replace")
    changed, changed_cut = _capped_file_list(root, ["diff", "--no-ext-diff", "--name-only", *target])
    untracked: tuple[str, ...] = ()
    untracked_cut = False
    if mode == "branch" and head_sha == current_sha:
        untracked, untracked_cut = _capped_file_list(root, ["ls-files", "--others", "--exclude-standard"])
    tree_sha = (run_git(root, ["rev-parse", f"{head_sha}^{{tree}}"]) or "").strip() if mode == "committed" else None
    diff, truncated = bound_utf8(raw_diff, max_diff_bytes)
    return CollectedDiff(
        branch=branch,
        head_sha=head_sha,
        tree_sha=tree_sha,
        trusted_revision=merge_base,
        diff=diff,
        diff_truncated=truncated,
        changed_files=changed,
        untracked_files=untracked,
        file_lists_truncated=changed_cut or untracked_cut,
    )


def worktree_snapshot(root: Path) -> str:
    """Digest of HEAD, index and working-tree content, plus untracked file stats.

    git output is streamed into the hash, never held whole, so the snapshot
    covers every change however large the diff is.
    """
    digest = hashlib.sha256()
    digest.update(run_git_bytes(root, ["rev-parse", "HEAD"]))
    stream_git(root, ["diff", "--cached", *DIFF_OPTIONS, "--binary"], digest.update)
    stream_git(root, ["diff", *DIFF_OPTIONS, "--binary"], digest.update)
    pending = bytearray()

    def add_untracked(chunk: bytes) -> None:
        pending.extend(chunk)
        *complete, rest = bytes(pending).split(b"\0")
        pending[:] = rest
        for raw in complete:
            if not raw:
                continue
            name = raw.decode("utf-8", errors="surrogateescape")
            try:
                st = os.lstat(root / name)
                digest.update(raw + f"\0{st.st_size}\0{st.st_mtime_ns}\n".encode("ascii"))
            except FileNotFoundError:
                digest.update(raw + b"\0missing\n")

    stream_git(root, ["ls-files", "--others", "--exclude-standard", "-z"], add_untracked)
    return digest.hexdigest()


def load_trust_key(path: Path, *, create: bool, repair_mode: bool) -> TrustKey | None:
    """Read (or with *create*, make) the local HMAC key file.

    The file format is ``{"schema": 1, "keys": {id: base64}}`` with a secret of
    at least 32 bytes. With *repair_mode*, an existing file is chmodded to 0600,
    as the JavaScript reference did. Without *create*, an absent file gives None.
    """
    if path.is_symlink():
        raise TrustError(f"trust key file must not be a symlink: {path}")
    if path.exists():
        return _read_trust_key(path, repair_mode=repair_mode)
    if not create:
        return None
    return _create_trust_key(path, repair_mode=repair_mode)


def _read_key_bytes(path: Path, *, repair_mode: bool) -> bytes:
    """Read a private, regular, non-symlink key file, at most MAX_TRUST_KEY_BYTES.

    It is opened with O_NOFOLLOW and O_NONBLOCK and checked with fstat on the
    open descriptor, so a FIFO, device or swapped-in link is refused, never read.
    """
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        raise TrustError(f"trust key file is unreadable ({exc.__class__.__name__}), or is a symlink: {path}") from None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise TrustError(f"trust key file must be a regular file: {path}")
        if repair_mode and st.st_mode & 0o077:
            os.fchmod(fd, 0o600)
        elif st.st_mode & 0o077:
            raise TrustError(f"trust key file must not be readable by group or others (chmod 600): {path}")
        data = os.read(fd, MAX_TRUST_KEY_BYTES + 1)
    finally:
        os.close(fd)
    if len(data) > MAX_TRUST_KEY_BYTES:
        raise TrustError(f"trust key file is larger than {MAX_TRUST_KEY_BYTES} bytes: {path}")
    return data


def _read_trust_key(path: Path, *, repair_mode: bool) -> TrustKey:
    if path.is_symlink():
        raise TrustError(f"trust key file must not be a symlink: {path}")
    raw = _read_key_bytes(path, repair_mode=repair_mode)
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise TrustError(f"invalid loopkeeper trust key file ({exc.__class__.__name__}): {path}") from None
    keys = parsed.get("keys") if isinstance(parsed, dict) else None
    if not isinstance(parsed, dict) or parsed.get("schema") != 1 or not isinstance(keys, dict) or not keys:
        raise TrustError(f"invalid loopkeeper trust key file: {path}")
    key_id, encoded = next(iter(keys.items()))
    try:
        secret = base64.b64decode(str(encoded), validate=True)
    except (binascii.Error, ValueError):
        raise TrustError(f"trust key {key_id!r} is not valid base64: {path}") from None
    if len(secret) < 32:
        raise TrustError(f"trust key {key_id!r} must be at least 32 bytes: {path}")
    return TrustKey(path=path, key_id=str(key_id), secret=secret)


def _create_trust_key(path: Path, *, repair_mode: bool) -> TrustKey:
    """Write a new key to a private temporary file, then hard-link it into place.

    ``os.link`` fails if *path* exists, so a concurrent first run either wins or
    reads the winner's complete file; nobody ever sees a partly written key.
    """
    ensure_private_dir(path.parent)
    secret = secrets.token_bytes(32)
    payload = json.dumps({"schema": 1, "keys": {LOCAL_KEY_ID: base64.b64encode(secret).decode("ascii")}}, indent=2)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(payload + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        try:
            os.link(tmp, path)
        except FileExistsError:
            return _read_trust_key(path, repair_mode=repair_mode)
    finally:
        try:
            tmp.unlink()
        except FileNotFoundError:
            pass
    return TrustKey(path=path, key_id=LOCAL_KEY_ID, secret=secret)


def build_manifest(
    *,
    repo: str,
    head_sha: str,
    trusted_revision: str,
    context_files: list[str],
    max_output_bytes: int,
    open_findings_file: str | None = None,
    intent_file: str | None = None,
) -> dict[str, object]:
    untrusted = {"metadata": "metadata.json", "diff": "diff.patch"}
    if open_findings_file is not None:
        untrusted["open_findings"] = open_findings_file
    if intent_file is not None:
        untrusted["intent"] = intent_file
    return {
        "manifest": 1,
        "kind": "review",
        "trust": {"mode": "caller-attested", "repo": repo, "head_sha": head_sha, "trusted_revision": trusted_revision},
        "trusted": {"policy": "review-policy.md", "contract": None, "context_files": list(context_files)},
        "untrusted": untrusted,
        "limits": {"max_input_bytes": MAX_INPUT_BYTES, "max_output_bytes": max_output_bytes},
    }


def _write_confined(root: Path, rel: str, content: bytes) -> None:
    safe = normalize_safe_rel_path(rel)
    base = root.resolve()
    dest = (base / safe).resolve()
    if base not in dest.parents:
        raise TrustError(f"trusted destination escapes root: {safe}")
    dest.parent.mkdir(parents=True, exist_ok=True)
    try:
        with open(dest, "xb") as handle:
            handle.write(content)
    except FileExistsError:
        raise ConfigError(f"duplicate trusted path in workspace: {safe}") from None


def _collect_stable(root: Path, base: BaseRef, head_ref: str, mode: str, max_diff_bytes: int) -> CollectedDiff:
    """Collect the diff; for branch/staged mode, retry once if the work tree moves (spec 6.4a)."""
    for attempt in range(2):
        before = worktree_snapshot(root) if mode != "committed" else None
        collected = collect_diff(root, base, head_ref, mode, max_diff_bytes)
        if before is None or worktree_snapshot(root) == before:
            return collected
        if attempt == 1:
            break
    raise ConfigError("the work tree changed while the diff was collected; try again when it is idle")


def stage_workspace(
    *,
    root: Path,
    work_dir: Path,
    repo_slug: str,
    base: BaseRef,
    head_ref: str,
    mode: str,
    max_diff_bytes: int,
    max_output_bytes: int,
    key: TrustKey | None,
    open_findings: Callable[[CollectedDiff], Sequence[PreviousFinding]] | None = None,
    intent: ChangeIntent | None = None,
) -> StagedWorkspace:
    """Write trusted/, untrusted/ and manifest.json under *work_dir*; sign when *key* is given."""
    collected = _collect_stable(root, base, head_ref, mode, max_diff_bytes)
    if not collected.diff.strip():
        hint = ""
        if collected.untracked_files:
            hint = f" (untracked files exist: {', '.join(collected.untracked_files)}; stage them with git add)"
        raise ConfigError(f"no diff found ({mode} against {base.ref}){hint}")

    trusted_root = work_dir / "trusted"
    untrusted_root = work_dir / "untrusted"
    trusted_root.mkdir(parents=True, exist_ok=True)
    untrusted_root.mkdir(parents=True, exist_ok=True)

    policy = read_trusted_blob(root, collected.trusted_revision, POLICY_REL)
    assert policy is not None
    _write_confined(trusted_root, "review-policy.md", policy.content)
    trusted_hashes = {"review-policy.md": policy.sha256}
    remaining = MAX_INPUT_BYTES - len(policy.content)
    context_files: list[str] = []
    for rel in read_context_entries(root, collected.trusted_revision):
        blob = read_trusted_blob(root, collected.trusted_revision, rel, max_bytes=remaining)
        assert blob is not None
        remaining -= len(blob.content)
        _write_confined(trusted_root, blob.rel_path, blob.content)
        context_files.append(blob.rel_path)
        trusted_hashes[blob.rel_path] = blob.sha256

    metadata = {
        "source": "loopkeeper local-review",
        "mode": mode,
        "baseRef": base.ref,
        "branch": collected.branch,
        "headSha": collected.head_sha,
        "trustedRevision": collected.trusted_revision,
        "trustedHashes": trusted_hashes,
        "changedFiles": list(collected.changed_files),
        "untrackedFiles": list(collected.untracked_files),
        "diffTruncated": collected.diff_truncated,
        "fileListsTruncated": collected.file_lists_truncated,
    }
    previous = tuple(open_findings(collected)) if open_findings is not None else ()
    previous_bytes = sum(len(finding.line.encode("utf-8")) + 1 for finding in previous)
    if previous_bytes > MAX_INPUT_BYTES:  # the manifest would refuse a bigger file with a less clear error
        raise ConfigError(
            f"{len(previous)} open findings from earlier reviews are {previous_bytes} bytes, more than a review"
            f" can carry ({MAX_INPUT_BYTES}); the review did not run"
        )
    open_findings_file = None
    if previous:
        open_findings_file = "open-findings.jsonl"
        (untrusted_root / open_findings_file).write_text(
            "".join(finding.line + "\n" for finding in previous), encoding="utf-8"
        )
    (untrusted_root / "metadata.json").write_text(json.dumps(metadata, indent=2) + "\n", encoding="utf-8")
    (untrusted_root / "diff.patch").write_text(collected.diff, encoding="utf-8")
    intent_file = None
    if intent is not None:
        intent_file = "change-intent.md"
        (untrusted_root / intent_file).write_text(intent.text, encoding="utf-8")

    manifest = build_manifest(
        repo=repo_slug,
        head_sha=collected.head_sha,
        trusted_revision=collected.trusted_revision,
        context_files=context_files,
        max_output_bytes=max_output_bytes,
        open_findings_file=open_findings_file,
        intent_file=intent_file,
    )
    if key is not None:
        manifest = sign_caller_attestation(manifest, key.key_id, key.secret)
    manifest_path = work_dir / "manifest.json"
    manifest_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    return StagedWorkspace(
        manifest_path=manifest_path,
        trusted_root=trusted_root,
        untrusted_root=untrusted_root,
        manifest=manifest,
        collected=collected,
        context_files=tuple(context_files),
        signed=key is not None,
        open_finding_count=len(previous),
    )
