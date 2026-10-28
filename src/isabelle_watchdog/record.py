#!/usr/bin/env python3
"""build_record.py — trajectory capture for `make build` (prototype).

On every build the watchdog calls `record(...)` here, which appends one
JSON line to `t/logs/builds.jsonl` capturing the attempt: its outcome,
timing, error head, provenance, the commit it built against
(`git_head`), and — the payload — the **incremental diff** of the
tracked-file changes since the previous attempt.  Episodes (runs of
attempts ending in a success) are materialised into portable per-episode
files by `python -m isabelle_watchdog.export`; see logging-design.md §16.

Design choices (see logging-design.md §§12–16 for the full design):

  - **Source deltas by allowlist, tracked or not** (seeded from HEAD):
    `git add -u` and then `git add -A`, both over `SOURCE_PATHSPECS`
    (`*.thy`, `ROOT`, `ROOTS`), so a theory git has not seen yet is
    captured from its first edit and an edit to the build scripts is not
    captured at all.  The allowlist reached the tracked pass late: until
    then a proof trajectory carried every change to the Makefile, the
    tooling and the prose docs, which are not proof steps — not what the
    prover read, and not what a corpus about proving is for.  What *did*
    change outside the sources is still reported, as names and line
    counts in `other_changed`, so an outcome flip with an empty source
    diff can still be explained; the patches themselves are in the
    repository's history, which is where they belong.  Capture was
    tracked-only until 2026-07-27, which silently blinded it during
    exactly the highest-value work: while a new theory is authored its
    every edit is invisible, the snapshot tree never moves, and a whole
    fail→fix run records as a sequence of empty diffs.  On the first
    month of data that accounted for 26 of the 28 fail→ok flips that
    appeared to change nothing at all (logging-design.md §13.1).  The
    allowlist is narrow on purpose: scratch scripts, draft memos and
    editor backups are not proof deltas and must not enter the dataset.
  - **The diff is the payload, kept as text — not a git ref chain.**
    Earlier prototypes chained snapshots on `refs/attempts/*`; that store
    is local-only and unshareable (logging-design.md §16).  Instead each
    record carries the incremental diff directly, anchored to the public
    `git_head` commit, so an episode is a portable file needing no git
    object store to interpret.  A throwaway tree object is written only to
    *compute* the diff (its id is kept as an integrity / no-op anchor); no
    commit chain is retained.
  - **Per-instance attribution.**  Each record carries a stable
    `instance_id` (minted once in gitignored `t/logs/instance-id`) plus
    host/contributor/origin provenance, so trajectories from parallel
    worktrees / clones agglomerate by file union (logging-design.md §16).
  - **A note carries the reasoning the diff cannot.**  The diff records
    what changed; nothing recorded what the engineer believed was wrong,
    what they were testing, or what they expected.  That is the half a
    reader cannot reconstruct — an edit's effect is recoverable from the
    sources forever, its rationale only while someone remembers it.  Write
    `<LOG_DIR>/next-note.md` before building (or pass `BUILD_NOTE=...`);
    the attempt consumes it, so a note is attached to exactly the build it
    was written for and never drifts onto a later one.  Optional: absent
    notes record as null rather than blocking anything.

    Notes are free text, with four recognised section keys — `diagnosis:`,
    `change:`, `expect:`, `ref:` — parsed into `note_fields` for querying
    while `note` keeps the text verbatim.  `expect:` is the field worth the
    trouble: a *prediction*, recorded before the outcome is known, is the
    one signal in a build corpus that says whether the engineer understood
    the system or was guessing, and it can be scored automatically against
    `outcome`.  Because that only holds if the note predates the build,
    `note_pre_build` records whether it did, rather than assuming it.

  - **Never breaks the build.**  `record(...)` swallows every error
    into a one-line stderr warning; the caller's exit code is
    untouched.  Trajectory capture must never cost a build.

Inspect captured data with `trajectory list`; `trajectory notes`
shows the notes against their outcomes.
"""

import difflib
import fnmatch
import json
import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

from . import __version__
from . import corpus
from .guard import ATTEMPT_LOST, run_guarded

def _project_dir() -> Path:
    """The repository whose sources this build is about.

    Was `Path(__file__).parent.parent` -- correct only while this script sat
    inside the application it recorded.  From its own repository that names
    the *tooling*, and the failure is silent in the worst way: the recorder
    happily snapshots the wrong repo, writes a faithful diff of it, and
    `trajectory.py check` then calls every such record `sound`, because the
    payload really does regenerate.  A corpus of perfectly-verified diffs of
    the wrong project is harder to notice than a crash and worse to inherit.

    The build ran in the project directory, so ask git where that is.  $PWD
    is the one thing that reliably distinguishes "the proof I am building"
    from "the tool I am building it with".
    """
    p = subprocess.run(["git", "rev-parse", "--show-toplevel"],
                       capture_output=True, text=True)
    return Path(p.stdout.strip()) if p.returncode == 0 else Path.cwd()


PROJECT_DIR = _project_dir()
# Where the records go, resolved the same way the readers resolve them
# (corpus.py): $WATCHDOG_LOG_DIR, then the project's committed marker, then an
# existing corpus under a known layout, and only then a default.  Falling
# straight to `PROJECT_DIR / "t" / "logs"` was the second half of the bug the
# reader's half already fixed -- a build run outside 43sp's Makefile, which
# owns the variable, created a second corpus rather than appending to the one
# in `results/isabelle-logs/`.  A writer that guesses is worse than a reader
# that guesses: the reader reports the wrong number, the writer makes one.
LOG_DIR = corpus.resolve_log_dir()
BUILDS_JSONL = LOG_DIR / corpus.BASENAME
# Throwaway index for snapshotting, kept under gitignored t/logs/ so it
# never lands in a snapshot or a commit.  Per-call, removed after use.
ATTEMPT_INDEX = LOG_DIR / ".attempt-index"
# Stable per-working-copy id, minted once and persisted (gitignored).
# Distinguishes parallel worktrees / clones so their trajectories pool
# without collision (logging-design.md §16).
INSTANCE_ID_FILE = LOG_DIR / "instance-id"
# The previous attempt's (tree, git_head), so the next attempt's diff is
# incremental vs the prior attempt — except when a commit moved HEAD in
# between, where we re-baseline on the new HEAD so committed content never
# leaks into an attempt's diff (logging-design.md §16).  Gitignored.
LAST_ATTEMPT_FILE = LOG_DIR / ".last-attempt"

# The source classes that decide whether a build runs and what it proves.
# Deliberately an allowlist — a new theory must be visible from its first
# edit, but a scratch script or a draft memo must not enter the dataset before
# anyone has decided to keep it.  Git pathspec globs, so `*` crosses directory
# separators.  Overridable for projects whose sources are not Isabelle
# theories; the fallback below keeps such a project from being silently
# blinded if the list matches nothing.
SOURCE_PATHSPECS = (os.environ.get("BUILD_SOURCE_PATHSPECS") or "").split() \
                   or ["*.thy", "*ROOT", "*ROOTS"]

# The note attached to the next attempt.  Written before the build, consumed by
# it.  Kept under LOG_DIR so it inherits whatever gitignore already covers the
# logs, and so a pending note is visible next to the corpus it will join.
NOTE_FILE = Path(os.environ.get("BUILD_NOTE_FILE") or (LOG_DIR / "next-note.md"))

# Recognised section keys.  Deliberately few: `diagnosis` (what I think is
# wrong), `change` (what I am doing about it), `expect` (what I predict will
# happen), `ref` (a pointer — an insight id, an issue, a prior attempt).
# Anything unrecognised is still captured, under "notes".
NOTE_KEYS = ("diagnosis", "change", "expect", "ref")
# Allow a leading markdown marker so the file reads as prose either way.
NOTE_KEY_RE = re.compile(r"^\s*[-*#]{0,3}\s*([A-Za-z_]+)\s*:\s*(.*)$")
# A one-liner is the common case from a command line, where newlines are
# awkward to type and easy to mangle through a shell.  `; ` or `. ` immediately
# before a recognised key is treated as a line break, so
#   -m 'diagnosis: X; change: Y; expect: ok'
#   -m 'diagnosis: X. change: Y. expect: ok'
# both parse as the three-line form.  The lookahead keeps it precise: the
# punctuation is only a separator when a section key follows it, so prose
# keeps its own semicolons and full stops.
#
# The period was not a separator until 2026-08-21, and the omission cost more
# than it looks: a full-sentence diagnosis ends in one, so
# `diagnosis: the floor lands mid-distribution. expect: ok` swallowed the
# prediction into the diagnosis and the note scored as unpredicted.  `expect:`
# is the only self-scoring field in the corpus, and every note that loses it
# silently *lowers* the measured prediction rate rather than erroring
# (github.com/ott2/isabelle-watchdog#2).
#
# A period needs the trailing space that a semicolon does not, because a period
# is also a decimal point and a filename separator: `;expect:` can only be
# someone typing quickly, where `v1.2.ref:` or `notes.ref:` are ordinary text.
# Requiring the space costs nothing a human would write and rules those out.
INLINE_SPLIT_RE = re.compile(
    r"(?:;[ \t]*|\.[ \t]+)(?=(?:" + "|".join(NOTE_KEYS) + r")[ \t]*:)",
    re.IGNORECASE)
# The same keys, wherever they appear.  Used only by the linter, to tell "you
# did not write `expect:`" apart from "you wrote it mid-sentence, so it was
# captured as prose" -- see `lint_note`.
KEY_ANYWHERE_RE = re.compile(
    r"\b(" + "|".join(NOTE_KEYS) + r")[ \t]*:", re.IGNORECASE)
# Anchored at the start of `expect:`, so the convention is `expect: ok — why`.
# Searching the whole section would read "expect: no timeout this time, ok" as
# predicting a timeout; an unscored note is better than a miscounted one.
OUTCOME_RE = re.compile(r"^\W*(ok|fail|timeout)\b", re.IGNORECASE)


def _read_setting(path: Path) -> "str | None":
    """One of Isabelle's `etc/` files, stripped; None if absent or empty."""
    try:
        return path.read_text().strip() or None
    except OSError:
        return None


def isabelle_of(argv: "list[str]") -> "dict | None":
    """Which Isabelle `argv` runs: `{tool, identifier, id}`, or None (#9).

    None when the command is not Isabelle at all -- the watchdog supervises any
    argv, and the test is the one `inject_progress_threshold` uses, the
    basename.  A dict whose parts are None when it is Isabelle and a part
    cannot be determined: "not an Isabelle build" and "an Isabelle build we
    could not identify" are different claims, and a reader filtering by
    release needs to tell them apart.

    Read from the files Isabelle's own `lib/scripts/getsettings` reads, so no
    process is started -- `isabelle version` would answer too, at the cost of
    a JVM per build.  `bin/isabelle` finds its home as the grandparent of
    itself *after* resolving symlinks, so `tool` is resolved the same way and
    the same files are read.  `identifier` honours a non-empty
    `$ISABELLE_IDENTIFIER` over the file, as getsettings does (`[ -z ... ]`):
    set deliberately, it is what Isabelle used, heaps included.  `id` is the
    release's changeset, and a repository clone has none -- `hg id` would
    supply one, and None is the honest answer without spawning it.

    The environment and PATH read here are the child's: it inherits both.
    """
    if not argv or Path(argv[0]).name != "isabelle":
        return None
    try:
        found = shutil.which(argv[0])
        tool = Path(os.path.realpath(found)) if found else None
    except (OSError, ValueError):
        tool = None
    if tool is None:
        return {"tool": None, "identifier": None, "id": None}
    etc = tool.parent.parent / "etc"
    return {
        "tool": str(tool),
        "identifier": (os.environ.get("ISABELLE_IDENTIFIER")
                       or _read_setting(etc / "ISABELLE_IDENTIFIER")),
        "id": _read_setting(etc / "ISABELLE_ID"),
    }


class CaptureUnavailable(Exception):
    """A precondition capture cannot supply for itself, and the operator can.

    Distinct from the guard's `FAILED` path, which means something broke
    unexpectedly.  These two mean capture was never going to work here, the
    reason is stable, and there is a specific thing to do about it -- so the
    warning says that thing instead of quoting an exception.  Same class as
    `build.py`'s "no session to build": configuration, decided before
    anything runs, with the fix in the message.

    It still only warns.  Trajectory capture must never cost a build, and a
    project that wanted supervision and not a corpus is not misconfigured.
    """


# Both say what is missing, why capture needs it, and the one command that
# fixes it -- and both name the way out for someone who only wanted the
# watchdog.  The condition persists until acted on, so this repeats every
# build; going quiet after the first is how the reported failure went
# unnoticed for five attempts.
NO_REPOSITORY = (
    "{dir} is not a git repository.\n"
    "  A record is a diff anchored to a commit, so there is nothing here to "
    "capture\n"
    "  against.  `git init` and commit your theories -- or set BUILD_RECORD=0 "
    "if\n"
    "  supervision was all you wanted, and this stops."
)
NO_COMMITS = (
    "{dir} has no commits yet.\n"
    "  A record anchors its diff to a public commit -- that anchoring is what "
    "makes\n"
    "  a corpus portable -- so capture starts at the first one.  Commit, and "
    "every\n"
    "  attempt from there is captured.\n"
    "  (Set BUILD_RECORD=0 if supervision was all you wanted, and this stops.)"
)


class GitFailed(subprocess.CalledProcessError):
    """A git command that failed, carrying git's own account of why.

    `CalledProcessError.__str__` reports the argv and the exit status and
    nothing else, so a capture failure reached the operator as

        build-record: skipped (CalledProcessError: Command '['git', 'add',
        '-u', '--', '*.thy', '*ROOT']' returned non-zero exit status 128.)

    while the one line that identified the fault --
    `fatal: pathspec '*.thy' did not match any files` -- had been captured
    and then dropped on the floor.  A downstream project read that warning,
    could not tell what it was signalling, and lost five attempts before the
    cause was found; git had said exactly what was wrong the whole time.

    Subclasses rather than replaces, so the `except CalledProcessError`
    callers that expect a command to fail keep working unchanged.
    """

    def __str__(self) -> str:
        detail = " ".join((self.stderr or "").split())
        return f"{super().__str__()} {detail}" if detail else super().__str__()


def _run_git(args: list[str], env: dict | None, check: bool):
    p = subprocess.run(["git", *args], cwd=PROJECT_DIR, env=env,
                       capture_output=True, text=True)
    if check and p.returncode != 0:
        raise GitFailed(p.returncode, ["git", *args], p.stdout, p.stderr)
    return p


def _git(args: list[str], env: dict | None = None) -> str:
    """Run a git command from the project root, return stripped stdout.

    Raises GitFailed (a CalledProcessError) on non-zero exit; callers that
    expect a command to fail (e.g. resolving a not-yet-created ref) catch
    it."""
    return _run_git(args, env, check=True).stdout.strip()


def _git_raw(args: list[str], env: dict | None = None) -> str:
    """Like _git but returns stdout VERBATIM -- for payloads where trailing
    whitespace is significant.

    A unified diff renders a blank source line as a context line holding a
    single space, so `.strip()` silently deletes any run of blank lines at the
    end of the last hunk.  The hunk header then promises more lines than the
    body carries and `git apply` rejects the whole patch as corrupt -- which,
    since replay is sequential, also desynchronises every later attempt.  This
    was measured: 2 of 19 records in the 43sp corpus lost trailing context that
    way and took 5 of 19 down with them."""
    return _run_git(args, env, check=True).stdout


def _git_opt(args: list[str]) -> str:
    """Like _git but returns "" instead of raising on non-zero exit — for
    optional provenance (user.email, origin url) that may be unset, so a
    missing value never drops the whole record."""
    return _run_git(args, None, check=False).stdout.strip()


def _instance_id() -> str:
    """A stable, globally-unique id for this working copy.

    Minted once (64-bit random hex — UUID-grade collision-free with no
    central registry) and persisted in gitignored t/logs/instance-id, so
    parallel worktrees and independent clones each own a distinct id and
    their trajectories merge by union (logging-design.md §16)."""
    if INSTANCE_ID_FILE.exists():
        existing = INSTANCE_ID_FILE.read_text().strip()
        if existing:
            return existing
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    new_id = secrets.token_hex(8)
    INSTANCE_ID_FILE.write_text(new_id + "\n")
    return new_id


def _read_last_attempt() -> tuple[str | None, str | None, str | None]:
    """The previous attempt's (tree, git_head, full_tree).

    The third field was added later, so a file written by an older version
    parses with it as None and the first attempt after an upgrade simply
    reports no non-source changes rather than failing."""
    if LAST_ATTEMPT_FILE.exists():
        parts = LAST_ATTEMPT_FILE.read_text().strip().split("\t")
        if len(parts) >= 2 and parts[0]:
            return parts[0], parts[1], (parts[2] if len(parts) > 2 else None)
    return None, None, None


def _write_last_attempt(tree: str, head: str, full_tree: str) -> None:
    LAST_ATTEMPT_FILE.write_text(f"{tree}\t{head}\t{full_tree}\n")


def capture_blocker(project: Path) -> str | None:
    """Why capture cannot work in `project`, or None if it can.

    Public and taking a path, because `isabelle-build --where` asks the same
    question at the other end of the timeline.  `--where` exists to answer
    "what will adopting this do to my repo" *before* the first build, and
    "nothing, until you commit something" is exactly that answer -- learning
    it from a warning after the fact is how this is usually found out.

    Its own subprocess calls rather than `_git_opt`, which is pinned to
    `PROJECT_DIR`: the caller may be asking about a directory that is not the
    one this module resolved at import.
    """
    def out(args: list[str]) -> str:
        return subprocess.run(["git", *args], cwd=project,
                              capture_output=True, text=True).stdout.strip()

    if out(["rev-parse", "--verify", "-q", "HEAD"]):
        return None
    # `--is-inside-work-tree` is the discriminator: `true` in a repository
    # whose branch is merely unborn, a fatal outside one.
    if out(["rev-parse", "--is-inside-work-tree"]) != "true":
        return NO_REPOSITORY.format(dir=project)
    return NO_COMMITS.format(dir=project)


def _head_or_why_not() -> str:
    """HEAD's commit, or raise `CaptureUnavailable` saying what is missing.

    Both states this separates were fatal a moment later and identically
    unhelpful: `git rev-parse HEAD` says `fatal: not a git repository` in one
    and prints back the word `HEAD` in the other, and either arrived wrapped
    in a `CalledProcessError` beside a green build.  A brand-new
    formalisation is exactly where a `git init` with nothing committed yet
    happens, which is exactly where the attempts are worth most -- the same
    observation that made the untracked-pathspec bug expensive.

    The probe here *replaces* the `rev-parse HEAD` that was on this line, so
    a healthy build costs the same one process it always did; the diagnosis
    is deferred to the path that is about to print a paragraph anyway.
    """
    head = _git_opt(["rev-parse", "--verify", "-q", "HEAD"])
    if head:
        return head
    raise CaptureUnavailable(capture_blocker(PROJECT_DIR)
                             or NO_REPOSITORY.format(dir=PROJECT_DIR))


def _have_tree(obj: str | None) -> bool:
    """Whether this object store can still reach `obj` as a tree.

    The chain pointer names throwaway tree objects that nothing references,
    so they are unreachable by design and can go at any `git gc --prune` —
    and they are strictly local: a clone never receives them, because nothing
    points at them to fetch.

    Both matter, because a missing base is not a recoverable error here.
    `git diff <gone> <tree>` is fatal, so the record is lost, and the pointer
    is rewritten only *after* a record lands — so the same stale base is read
    again next build, and every subsequent attempt is lost too.  A project
    that committed `.last-attempt` (reasonably enough: it sits beside
    `builds.jsonl`, which certainly is data) would capture nothing at all in
    a fresh clone, silently and permanently.

    Re-baselining on HEAD instead costs one over-large diff, once.  It is the
    same trade as a mid-flight commit, which re-baselines for a different
    reason, and the same direction as everything else here: capturing too
    much is recoverable, capturing nothing is not.
    """
    if not obj:
        return False
    return _run_git(["cat-file", "-e", f"{obj}^{{tree}}"], None,
                    check=False).returncode == 0


def _matching_pathspecs(env: dict, *, tracked_only: bool = False) -> list[str]:
    """The subset of SOURCE_PATHSPECS matching at least one file git would
    stage, so the caller never hands `git add` a pathspec that matches
    nothing — which is fatal, exit 128, and not covered by --ignore-errors.

    **The two passes need different denominators, and conflating them cost a
    downstream project its first five attempts.**  `git add -A -- <spec>` can
    stage anything tracked-or-untracked-but-not-ignored, which is the default
    here.  `git add -u -- <spec>` can only ever stage something *tracked*, so
    a spec matching untracked files alone passes an --others filter and then
    kills the very command the filter exists to protect.

    That is not an edge case: it is a project's first theory.  Before any
    `.thy` or `ROOT` is committed, every source pathspec matches only
    untracked files, so pass 1 was fatal on the first build of every new
    formalisation — the case capture matters most for, and the one where
    there is no earlier record to notice the gap against.
    """
    listing = ["ls-files", "--cached"] if tracked_only else \
              ["ls-files", "--cached", "--others", "--exclude-standard"]
    out = []
    for spec in SOURCE_PATHSPECS:
        listed = _run_git([*listing, "--", spec], env, check=False)
        if listed.returncode == 0 and listed.stdout.strip():
            out.append(spec)
    return out


def _snapshot_tree(sources_only: bool) -> str:
    """Write the working tree's build-relevant state to a tree object.

    Two staging passes into a throwaway index seeded from HEAD (seeding
    from HEAD, rather than an empty index, is what keeps phantom
    deletions out):

      1. `git add -u [-- <SOURCE_PATHSPECS>]` — tracked files' modifications
         and deletions.
      2. `git add -A -- <SOURCE_PATHSPECS>` — new files git has not seen yet,
         restricted to the build-relevant source classes.

    Pass 2 exists because tracked-only capture is blind exactly where
    the data is most valuable: while a new theory is being authored, its
    every edit is invisible, the snapshot tree never moves, and a whole
    fail→fix run records as empty diffs (logging-design.md §13.1).  It
    is a narrow allowlist rather than a bare `git add -A` so that
    scratch scripts, draft memos, editor backups and stray artefacts
    stay out of the dataset — `.gitignore` alone is not a tight enough
    filter for files nobody has decided to keep yet.

    `sources_only` applies that same allowlist to pass 1, which until now was
    unrestricted — so a proof trajectory carried every edit to the build
    scripts, the Makefile and the prose docs alongside the theories.  Those
    are not proof steps: they are not what the prover read, they do not
    belong in a corpus about proving, and on this project they were 7 of 37
    records and the single largest payload in the file.  The index is still
    seeded from HEAD, so the tree stays complete — it simply does not absorb
    modifications outside the source classes.  A full snapshot is still taken
    separately, to report *that* something else changed without shipping it.

    If the allowlist matches nothing at all — a project whose sources are not
    Isabelle theories and that has not set BUILD_SOURCE_PATHSPECS — pass 1
    falls back to unrestricted, because capturing too much is recoverable and
    capturing nothing is not.

    The real index and working tree are untouched (GIT_INDEX_FILE
    override)."""
    env = {**os.environ, "GIT_INDEX_FILE": str(ATTEMPT_INDEX)}
    ATTEMPT_INDEX.unlink(missing_ok=True)
    try:
        _git(["read-tree", "HEAD"], env=env)
        # The pathspecs must be filtered to those that actually match:
        # `git add` exits 128 on a pathspec matching nothing, and
        # --ignore-errors does NOT cover that (it covers unreadable files).
        # A project with no ROOTS file, or none of a whole source class,
        # would otherwise lose every record to a fatal on that one pathspec.
        # Each pass is filtered against what *it* can stage; see
        # `_matching_pathspecs` for why one filter for both was wrong.
        present = _matching_pathspecs(env)
        if sources_only and present:
            # Pass 1 may only be given specs matching something tracked.  An
            # empty list is not the no-allowlist fallback below — it is the
            # ordinary state of a project whose theories are all still
            # untracked, where there is simply nothing for `-u` to update
            # and pass 2 stages the lot.
            tracked = _matching_pathspecs(env, tracked_only=True)
            if tracked:
                _git(["add", "-u", "--", *tracked], env=env)
        else:
            _git(["add", "-u"], env=env)
        # --ignore-errors so an unreadable stray file cannot cost a build.
        if present:
            _git(["add", "-A", "--ignore-errors", "--", *present], env=env)
        return _git(["write-tree"], env=env)
    finally:
        ATTEMPT_INDEX.unlink(missing_ok=True)


def _is_source(path: str) -> bool:
    """Whether a path falls under the source allowlist.  fnmatch's `*` crosses
    `/` just as a git pathspec glob does, so the two agree."""
    return any(fnmatch.fnmatch(path, spec) for spec in SOURCE_PATHSPECS)


def _other_changed(base: str, tree: str) -> list[list] | None:
    """Non-source files that changed since the previous attempt, as
    [path, added, deleted] — the *fact* of the change without its content.

    Focusing the payload would otherwise lose a real signal: an attempt whose
    outcome flipped with an empty source diff is a puzzle, and "the Makefile's
    timeout budget changed" is the answer.  Names and line counts are a few
    dozen bytes and answer it; the patch is kilobytes and belongs in the
    repository's own history, where it already is."""
    out = []
    for line in _git(["diff", "--numstat", base, tree]).splitlines():
        parts = line.split("\t")
        if len(parts) == 3 and not _is_source(parts[2]):
            add, dele, path = parts
            out.append([path, None if add == "-" else int(add),
                        None if dele == "-" else int(dele)])
    return out or None


def _parse_note(text: str) -> dict | None:
    """Split a note into its recognised sections, forgivingly.

    A line `diagnosis: ...` opens a section that runs until the next
    recognised key, so a section can be a paragraph.  Text before the first
    key lands under "notes", and a note using no keys at all is captured whole
    the same way — a format that rejects free prose collects nothing, and the
    raw text is stored verbatim regardless.  The parse is a convenience for
    querying, never the record of what was written."""
    fields: dict[str, str] = {}
    key: str | None = None
    buf: list[str] = []
    preamble: list[str] = []
    for line in INLINE_SPLIT_RE.sub("\n", text).splitlines():
        m = NOTE_KEY_RE.match(line)
        if m and m.group(1).lower() in NOTE_KEYS:
            if key is not None:
                fields[key] = "\n".join(buf).strip()
            key, buf = m.group(1).lower(), [m.group(2)]
        elif key is not None:
            buf.append(line)
        else:
            preamble.append(line)
    if key is not None:
        fields[key] = "\n".join(buf).strip()
    leftover = "\n".join(preamble).strip()
    if leftover:
        fields["notes"] = leftover
    return {k: v for k, v in fields.items() if v} or None


def _predicted_outcome(fields: dict | None) -> str | None:
    """The outcome the note predicted, if it named one unambiguously.

    Two deliberate restrictions, both to keep the calibration statistic
    honest.  Only `expect:` counts — an outcome mentioned in passing inside a
    diagnosis is not a prediction.  And it must *open* the section, so the
    convention is `expect: fail — reasoning`; a note whose expectation is
    buried in prose scores as unpredicted rather than as a guess about what
    its author meant."""
    if not fields:
        return None
    m = OUTCOME_RE.match(fields.get("expect", ""))
    return m.group(1).lower() if m else None


def lint_note(text: str) -> list[str]:
    """Advisory complaints about a note's format.  Never blocks a build.

    That restraint is the whole design.  A linter that can refuse a build
    teaches the operator to route around the recorded entry point and run the
    prover directly, which costs the *diff* as well as the note — trading the
    irreplaceable half of the record for tidier prose in the half that is
    optional anyway.  So: complain at write time, record the complaints, and
    capture whatever was written.

    A complaint also has to be true of the note the operator is looking at, not
    just of the parse.  Telling someone their note has no `expect:` while
    `expect: ok` is visible in it reads as a broken linter, and the reasonable
    response — ignoring the warnings — is the expensive one, because the near-
    miss check above is the only thing standing between `expects:` and a
    section that silently does not exist."""
    out: list[str] = []
    fields = _parse_note(text) or {}
    seen_keys = [k for k in fields if k in NOTE_KEYS]
    # Keys the note contains but the parse did not turn into sections: written
    # mid-sentence, and captured as prose.
    stranded = sorted({m.group(1).lower() for m in KEY_ANYWHERE_RE.finditer(text)}
                      - set(fields))

    # Near-miss section keys: `expects:` or `diagnose:` silently become prose,
    # which looks identical to a note that simply omitted the section.
    for line in INLINE_SPLIT_RE.sub("\n", text).splitlines():
        m = NOTE_KEY_RE.match(line)
        if m and m.group(1).lower() not in NOTE_KEYS:
            near = difflib.get_close_matches(m.group(1).lower(), NOTE_KEYS, 1, 0.6)
            if near:
                out.append(f"line starts `{m.group(1)}:` — did you mean "
                           f"`{near[0]}:`?  Unrecognised keys are kept as prose.")

    if stranded:
        keys = ", ".join(f"`{k}:`" for k in stranded)
        out.append(f"{keys} {'is' if len(stranded) == 1 else 'are'} in the note "
                   f"but mid-section, so captured as prose.  A section opens the "
                   f"note or a line, or follows `; ` or `. ` — `, expect: ok` "
                   f"does not.")
    elif not seen_keys:
        out.append("no recognised section (diagnosis/change/expect/ref); "
                   "captured whole as free text, which is fine but not queryable.")

    if "expect" in fields:
        if _predicted_outcome(fields) is None:
            out.append("`expect:` does not open with ok/fail/timeout, so the "
                       "prediction cannot be scored.  Write `expect: fail — why`.")
    elif seen_keys and "expect" not in stranded:
        out.append("no `expect:` — the prediction is the one field that can be "
                   "scored against the outcome automatically.")
    return out


def _read_note(elapsed_s: float):
    """The note for this attempt as (text, source, pre_build, age_s).

    `BUILD_NOTE` wins over the note file so a one-liner can override a stale
    pending note.  Nothing is consumed here: the file is removed only once the
    record is safely on disk, so a capture that fails does not also destroy
    the reasoning it was meant to carry.

    The last two elements are the integrity bits that make `expect:` worth
    having.  A note written *after* the build finished is a summary, and its
    prediction is not a prediction; comparing the file's mtime against the
    build's start (now minus its elapsed time) distinguishes the two without
    trusting anyone.  `age_s` is how long the note sat before the build picked
    it up — a note left pending across an hour of further editing is
    technically pre-build and describes something else, and only the age
    exposes that.  Both are None for `BUILD_NOTE`, which is set before the
    process starts and so is neither post-hoc nor stale — provided it is
    passed per-invocation rather than exported into a shell, which is why the
    single-call form is the recommended route."""
    env_note = (os.environ.get("BUILD_NOTE") or "").strip()
    if env_note:
        return env_note, "env", None, None
    try:
        if NOTE_FILE.exists():
            text = NOTE_FILE.read_text()
            if text.strip():
                started = time.time() - (elapsed_s or 0.0)
                mtime = NOTE_FILE.stat().st_mtime
                return text, "file", mtime <= started, round(started - mtime, 1)
    except OSError:
        pass
    return None, None, None, None


def record(*, argv: list[str], outcome: str, exit_code: int,
           timeout_reason: str, elapsed_s: float, error_head: str,
           log_name: str, power: str = "unknown",
           battery_factor: float = 1.0,
           error_loci: "list[list[str]] | None" = None,
           limits: "dict | None" = None,
           contention: "dict | None" = None,
           sessions: "list[dict] | None" = None) -> None:
    """Capture one build attempt.  Never raises into the caller (the
    shared `run_guarded` swallows and warns on any failure)."""
    def go() -> None:
        try:
            _record(argv, outcome, exit_code, timeout_reason,
                    elapsed_s, error_head, log_name, power, battery_factor,
                    error_loci or [], limits, contention, sessions)
        except CaptureUnavailable as why:
            # Inside the guard, not before it: the reporting path is
            # instrumentation too, and must not be the thing that breaks a
            # build.
            print(f"build-record: NOT recorded -- {why}", file=sys.stderr)
    run_guarded("build-record", go, lost=ATTEMPT_LOST)


def _record(argv, outcome, exit_code, timeout_reason,
            elapsed_s, error_head, log_name,
            power="unknown", battery_factor=1.0, error_loci=None,
            limits=None, contention=None, sessions=None) -> None:
    # First, and before anything is created: a project that cannot be
    # captured should not acquire an `instance-id` for a corpus it will
    # never have.
    head = _head_or_why_not()
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    instance = _instance_id()
    branch = _git(["rev-parse", "--abbrev-ref", "HEAD"]) or "DETACHED"
    head_tree = _git(["rev-parse", "HEAD^{tree}"])

    # Snapshot the tracked working tree to a tree object purely to diff it;
    # the id is kept as an integrity / no-op-rebuild anchor, but no commit
    # chain is retained (logging-design.md §16 — episodes are portable
    # patch files, not a git ref chain).
    tree = _snapshot_tree(sources_only=True)
    tree_full = _snapshot_tree(sources_only=False)

    # The payload: the incremental change this attempt introduced.  Normally
    # that is vs the previous attempt's tree; but if HEAD moved since then (a
    # mid-flight commit — committing a failing state as a rewind point, or any
    # commit), re-baseline on the new HEAD's tree so the committed content is
    # excluded and the diff stays the small uncommitted edit.
    last_tree, last_head, last_full = _read_last_attempt()
    # `_have_tree` is the third condition and not an optimisation: a chain
    # pointer naming an object this store cannot reach makes the diff below
    # fatal, and because the pointer is only rewritten once a record lands,
    # that loses every attempt from here on rather than one.
    same_run = last_head == head and _have_tree(last_tree)
    base = last_tree if same_run else head_tree
    # _git_raw, not _git: trailing blank context lines are part of the patch.
    diff = _git_raw(["diff", "--no-color", "-M", base, tree])
    # Same baseline logic, over the unfiltered snapshot, for the report of
    # what changed outside the sources.
    other = _other_changed(last_full if (same_run and _have_tree(last_full))
                           else head_tree, tree_full)
    _write_last_attempt(tree, head, tree_full)

    note, note_source, note_pre_build, note_age_s = _read_note(elapsed_s)
    note_fields = _parse_note(note) if note else None

    build_id = datetime.now().strftime("%Y%m%d-%H%M%S-%f")[:-3]

    # Provenance for cross-instance agglomeration: the (instance_id,
    # build_id) pair is the global key; host/contributor/origin attribute a
    # record once federated (logging-design.md §16).  Optional lookups use
    # _git_opt so an unset user.email / missing origin never drops a record.
    hostname = socket.gethostname()
    contributor = _git_opt(["config", "user.email"]) or "unknown"
    origin_url = _git_opt(["config", "remote.origin.url"])

    rec = {
        "build_id": build_id,
        "instance_id": instance,             # this working copy
        # What wrote this record.  Third key, because it qualifies how to read
        # every one below it: a corpus is read years after it was written, and
        # the meaning of a field can change under a release even when its
        # shape does not.  0.6.0 is the worked example — `contention.duty_cycle`
        # and `.verdict` mean something materially different before and after
        # it, and until this field existed the only thing distinguishing the
        # two eras was `isabelle-watchdog -V` on the machine that wrote them,
        # which is not in the corpus and does not survive pooling records from
        # several machines (github.com/ott2/isabelle-watchdog#7).
        #
        # **The package version, not a schema number.**  A separate
        # `schema_version` would be an inventory beside the thing it
        # inventories, hand-bumped and free to drift — the failure this
        # project has already paid for twice, in the audits catalogue and the
        # attribution lists, both since replaced by derivation.  This one
        # cannot drift: it is read from the installed metadata, which is
        # generated from the single `version` in pyproject.toml.  It
        # over-discriminates, in that a release changing nothing about records
        # still bumps it, and that costs a reader nothing — `>= "0.6.0"`
        # answers correctly either way, and the changelog says which releases
        # actually mattered.
        #
        # It cannot be back-filled, which is the whole argument for adding it
        # before the next era rather than after: absence means "written before
        # 0.6.1" and nothing finer.  `0+unknown` means the writer was an
        # uninstalled source tree, which is its own useful fact.  One wart
        # inherited from `-V`: an editable install serves the metadata it was
        # made with, so a developer who bumps the version and does not re-run
        # `pip install -e .` writes the old number — see CLAUDE.md's
        # *Packaging*.  That is a claim in a payload rather than a message,
        # which this project holds to a higher bar, and the honest mitigation
        # is that it can only happen on a developer's own machine, which
        # `docs/working-on-the-tooling.md` already points at a scratch corpus.
        "writer_version": __version__,
        "timestamp": datetime.now().isoformat(timespec="seconds"),
        "branch": branch,
        "hostname": hostname,
        "contributor": contributor,          # git config user.email or "unknown"
        "origin_url": origin_url or None,     # the clone this came from
        "command": argv,
        # Which Isabelle that command ran (#9).  Beside `command` because it
        # qualifies it, and recorded for #7's reason one level down: a corpus
        # pooling builds under two releases otherwise mixes their timings
        # silently, and cannot tell a release's regression from the theory's.
        # Cannot be back-filled; absence means "written before 0.7.0".
        "isabelle": isabelle_of(argv),
        "outcome": outcome,                  # ok | fail | timeout
        "exit_code": exit_code,
        "timeout_reason": timeout_reason or None,
        "elapsed_s": round(elapsed_s, 1),
        # Power state and the scaling factor the watchdog applied to its
        # timeouts (battery runs ~factor times slower).  elapsed_s_ac is
        # elapsed_s normalised to AC-equivalent seconds so timings compare
        # across power states; on AC / unknown the factor is 1.0 and
        # elapsed_s_ac == elapsed_s.
        "power": power,                      # battery | ac | unknown
        "battery_factor": battery_factor,
        "elapsed_s_ac": round(elapsed_s / battery_factor, 1)
                        if battery_factor else round(elapsed_s, 1),
        "error_head": error_head or None,
        # Every `(theory, line)` the build reported an error at, whole:
        # a path for a compile error, a session-qualified name for a
        # watchdog kill.  The head keeps only the first two `***` lines,
        # which for a failed proof are truncated goal text, so 210 records
        # in the corpus name no file at all and analysis had to re-derive
        # attribution from weaker signals (logging-design.md §13.2.1).
        # Costs ~30 bytes against a 9.5 kB mean record — the diff is 95%
        # of the corpus and the error fields 0.5%, so there is no reason
        # to be sparing with the cheap half.
        "error_loci": [list(x) for x in error_loci] or None,
        # The watchdog budgets actually in force, effective (post battery
        # scaling).  Without them an outcome change cannot be attributed: a
        # build that times out because the theory got slower and one that
        # times out because the Makefile halved WALL_TIMEOUT record
        # identically, and the second reads as a proof regression.  The
        # harness's own parameters are part of the experiment's conditions.
        "limits": limits,
        # What the machine actually gave this build, as opposed to what the
        # budgets allowed it: tree CPU seconds, the duty cycle they imply, and
        # the factor that was in force when a kill fired.  The *observations*
        # are stored, not just the derived factor, because the policy above
        # them will change and these will not -- and because "that timeout was
        # a hard proof" and "that timeout was a busy laptop" are otherwise
        # indistinguishable in the corpus, which is the same failure `limits`
        # exists to prevent one layer up.  None on a machine where it could
        # not be read, which is not the same as zero.
        "contention": contention,
        # Which sessions Isabelle elaborated from source, in start order, as
        # `{name, role, started_s}` — `role` being Isabelle's own word for
        # it (`Building` = a dependency whose heap is stored, `Running` = a
        # leaf of the plan).  The third confound in the same family as the
        # two above: a build that timed out re-elaborating an out-of-date
        # ancestor and one that timed out on a proof that got harder are
        # otherwise identical records, and the timeout audit's whole
        # question is telling those two apart.  `[]` means nothing was
        # rebuilt; `null` means the output was not verbose enough to say.
        "sessions": sessions,
        "git_head": head,                  # commit built against (episode baseline / mid-flight-commit marker)
        "head_dirty": tree != head_tree,     # False = rebuild of an unchanged tree
        "tree": tree,                        # source snapshot id (integrity / no-op anchor)
        "diff": diff,                        # incremental SOURCE change vs the previous attempt
        # Non-source files that changed too, as [path, +lines, -lines].  The
        # fact, not the content: enough to explain an outcome flip that the
        # source diff cannot, without putting build scripts and prose into a
        # corpus about proving.  Their patches are in the repository history.
        "other_changed": other,
        # WHY this attempt looks the way it does.  The diff is a complete
        # record of *what* changed and no record at all of the reasoning that
        # produced it — the diagnosis of the last failure, the hypothesis
        # being tested, the prediction.  That reasoning is the expensive part
        # and the only part not reconstructible afterwards: a reader can
        # re-derive what an edit did, never why it was believed to help, and
        # never what its author expected to happen.  Null when no note was
        # left, which is honest; a stale note wrongly attached to a later
        # attempt would be worse than none, so the file is consumed on use.
        "note": note,                        # verbatim, exactly as written
        "note_fields": note_fields,          # parsed sections, for querying
        "note_predicted": _predicted_outcome(note_fields),   # ok | fail | timeout
        "note_source": note_source,          # file | env
        "note_pre_build": note_pre_build,    # False = written after the fact
        "note_age_s": note_age_s,            # how long it sat pending; large = stale
        # Advisory only, and recorded rather than enforced: it makes note
        # quality measurable across a corpus without ever having refused a
        # build over it (see lint_note).
        "note_lint": (lint_note(note) or None) if note else None,
        "log": log_name,
    }
    # Say so when a corpus comes into existence.  Resolution now looks before
    # it creates, but it can only see layouts it knows and markers that were
    # committed; a project keeping its records somewhere else entirely still
    # gets a fresh one minted here.  Creating is the event worth announcing —
    # it happens once per corpus, and "creating" where the operator expected
    # "appending" is the whole of the bug, visible in one line.
    if not BUILDS_JSONL.exists():
        print(f"build-record: creating a new corpus at {BUILDS_JSONL}",
              file=sys.stderr)
    with open(BUILDS_JSONL, "a") as fh:
        fh.write(json.dumps(rec) + "\n")

    # Consume the note only now.  Had the append above raised, the note would
    # stay on disk and attach to the next attempt — a duplicated note is
    # recoverable, a deleted one is not.
    if note_source == "file":
        NOTE_FILE.unlink(missing_ok=True)
