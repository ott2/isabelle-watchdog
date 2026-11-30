"""corpus.py — where a corpus lives, and what a corpus is.

The two frontends grew in different projects and each answered these
questions for itself.  They did not answer them the same way:
`attempts.py` defaulted to `<project>/t/logs/builds.jsonl`,
`trajectory.py` to `<project>/results/isabelle-logs/builds.jsonl`, and both
computed `<project>` from **the tool's own location** — so moving the
scripts into their own repository silently repointed every default at the
tool repo, which holds no corpus at all.  `trajectory.py --repo` had the
same shape and the same fault, and there it was worse than a wrong path:
the tool repo *is* a git repository, so the "is this a git repo" guard
still passed and `check` would have reported every payload `unverified`
rather than failing.

The rule this module encodes: **a default is resolved from where the
operator is standing, never from where the tool is installed.**  A tool
that answers "the corpus of the project I was installed beside" has one
correct deployment; one that answers "the corpus of the project I am
standing in" has no wrong ones.

The same reasoning already cost 43sp a bug once in the other direction:
when its Makefile owned `WATCHDOG_LOG_DIR`, `bin/build` run directly
recorded into the recorder's built-in default instead — a second corpus, a
second instance id, and a build that looked unrecorded because its records
were somewhere else.  Reader and writer must agree on the location, so the
reader honours `WATCHDOG_LOG_DIR` too.

That fixed the reader and left the writer guessing, which cost 43sp the
*same* bug a second time: with the variable unset, the recorder still fell
back to a built-in `t/logs`, so a build run outside the Makefile minted a
fresh corpus in a project whose real one sits in `results/isabelle-logs/`.
Hence `resolve_log_dir()` — the writer now looks before it creates, using
the same discovery the reader uses, and only mints a corpus where a project
genuinely has none.  **A default is a last resort, not a first guess.**
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import NamedTuple

try:
    import fcntl
except ImportError:                     # not POSIX: appends go unlocked
    fcntl = None

# The variable the watchdog and build_record already honour.  Reading it here
# is what makes the reader land where the writer wrote.
ENV_LOG_DIR = "WATCHDOG_LOG_DIR"
# A direct override, for pointing a reader at a pooled or archived corpus that
# no writer owns.
ENV_CORPUS = "TRAJECTORY_CORPUS"

BASENAME = "builds.jsonl"

# A committed, project-owned declaration of the log directory, deliberately
# symmetric with `.isabelle-query` (same file shape, same search, same place):
# a project that already carries one marker to tell a tool where its theories
# are should not learn a second convention to tell this one where its records
# go.  First non-blank, non-comment line names the directory, relative to the
# marker itself.
#
# This is the tier discovery cannot reach.  Discovery answers "where is the
# corpus that already exists", so it is silent about a fresh clone (no corpus
# yet, and the first build would mint one in the default place rather than the
# project's) and about any layout not listed below.  A marker is checked in, so
# a clone is configured before its first build and the layout is stated rather
# than pattern-matched.
MARKER_NAME = ".isabelle-watchdog"

# Layouts seen in the wild, tried under the *current* project, not the tool's.
# Kept so an operator standing in either source project gets what they always
# got; new projects should drop a marker or set WATCHDOG_LOG_DIR rather than
# adopt one of these.
LEGACY_LAYOUTS = ("t/logs", "results/isabelle-logs")

# Where a corpus is created when a project has none and says nothing.  Only
# ever reached after the marker and discovery have both come up empty, which
# is the whole point: as an unconditional default it put a second corpus in
# 43sp, whose real one is the other layout above.
DEFAULT_LAYOUT = "t/logs"

# The day capture stopped being tracked-only (logging-design.md §13.1).  Until
# then a `git add -u` snapshot could not see a theory that had never been
# committed, so every edit made while a new theory was being authored recorded
# as an empty diff -- 26 of the first month's 28 otherwise-inexplicable fail->ok
# flips.
#
# A property of the *data*, not of either reader, which is why it lives here
# rather than in the one that noticed it first.  Both `trajectory check` and
# `trajectory audit zerodiff` have to date a record to say what an empty
# payload means, and a second copy of this string would eventually disagree
# about which records are explained and which are open questions.
UNTRACKED_CAPTURE_FIX = "2026-07-27"


class CorpusError(Exception):
    """No corpus could be resolved, or the one named does not exist."""


# ------------------------------------------------------------------ location

# Keyed on the resolved directory asked about, not on "the answer", so a
# process that changes directory still gets a correct one.  Resolution asks
# this question two or three times per call, and on a Mac with a security
# agent in the exec path a `git` invocation costs ~0.5s -- enough to be worth
# not paying twice for an answer that cannot change under a fixed directory.
_ROOTS: dict[Path, Path] = {}


def project_root(start: Path | None = None) -> Path:
    """The git top level containing `start` (default: cwd), or `start` itself.

    Deliberately *not* derived from `__file__`: see the module docstring.
    """
    start = (start or Path.cwd()).resolve()
    if start in _ROOTS:
        return _ROOTS[start]
    p = subprocess.run(["git", "-C", str(start), "rev-parse", "--show-toplevel"],
                       capture_output=True, text=True)
    if p.returncode != 0:
        # Not cached: a directory can become a repository (`git init`, a
        # clone finishing) and the fallback is a guess, not an answer.  Only
        # a real top level is stable enough to remember.
        return start
    _ROOTS[start] = Path(p.stdout.strip())
    return _ROOTS[start]


def find_marker(start: Path | None = None) -> Path | None:
    """The nearest `.isabelle-watchdog`, at or above `start`, within the project.

    Bounded at the project root, unlike `.isabelle-query`'s unbounded walk.
    The difference is what happens when the search overshoots: a wrong session
    directory yields an empty index and an obviously wrong answer, whereas a
    wrong log directory *creates a dataset in it* and pools two projects'
    trajectories into one corpus.  Projects are routinely nested here
    (`~/projects/claudecode/ndtht`), so a stray marker in a parent must not
    capture every repository beneath it.
    """
    here = (start or Path.cwd()).resolve()
    root = project_root(here).resolve()
    chain = [here, *here.parents]
    chain = chain[:chain.index(root) + 1] if root in chain else [here]
    for d in chain:
        marker = d / MARKER_NAME
        if marker.is_file():
            return marker
    return None


# Keys a marker may carry beyond the bare log-directory line.  Deliberately
# few, and an unrecognised one is an error: `sessions:` for `session:` would
# otherwise be accepted and do nothing, which is the failure this whole file
# is about.  `log_dir:` is *not* a key -- the bare line is the log directory,
# and offering two spellings of one setting invites a file that says both.
MARKER_KEYS = ("session", "dir")
_MARKER_KEY_RE = re.compile(r"^([A-Za-z_]+)\s*:\s*(.*)$")


def read_marker(marker: Path) -> dict:
    """What a marker declares: `log_dir`, `session`, `dir` — any may be None.

    The format grew rather than changed, so a marker written before this
    reads identically: the first non-blank, non-comment line that is *not* a
    `key: value` is the log directory, relative to the marker.  Ordering does
    not matter, which is why the bare line is identified by shape rather than
    by being first.

        # where this project keeps its build trajectories
        results/isabelle-logs
        session: SPSlowdown
        dir: isabelle

    A marker that declares *nothing* is an error rather than a no-op — the
    same reasoning that makes a missing `--attribution` file fatal in
    `attempts.py`. One that declares only a session is fine: it simply has no
    opinion about where records go, and resolution carries on past it.
    """
    out = {"log_dir": None, "session": None, "dir": None}
    for line in marker.read_text().splitlines():
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        m = _MARKER_KEY_RE.match(s)
        if m:
            key, value = m.group(1).lower(), m.group(2).strip()
            if key not in MARKER_KEYS:
                raise CorpusError(
                    f"{marker}: unrecognised key {key!r} "
                    f"(recognised: {', '.join(MARKER_KEYS)}; the log "
                    f"directory is a bare line, not a key)")
            out[key] = value or None
        elif out["log_dir"] is None:
            p = Path(s).expanduser()
            out["log_dir"] = p if p.is_absolute() else (marker.parent / p)
    if not any(out.values()):
        raise CorpusError(
            f"{marker} declares nothing.\n"
            "  A bare line names the log directory holding builds.jsonl, "
            "relative to the marker\n  — e.g. 't/logs'; `session:` and `dir:` "
            "name what to build.")
    return out


def declared() -> list[Path]:
    """Corpora something *stated*, in descending order of authority.

    Two kinds of statement, ranked the way they are meant: the operator's
    environment beats the project's committed marker, so a pooled or archived
    corpus can be read from inside a project that declares its own.

    These are instructions rather than discoveries, so they short-circuit the
    search the way an explicit path argument does, and none of them can be
    ambiguous.
    """
    out: list[Path] = []
    if os.environ.get(ENV_CORPUS):
        out.append(Path(os.environ[ENV_CORPUS]).expanduser())
    if os.environ.get(ENV_LOG_DIR):
        out.append(Path(os.environ[ENV_LOG_DIR]).expanduser() / BASENAME)
    marker = find_marker()
    if marker is not None:
        declared_dir = read_marker(marker)["log_dir"]
        # A marker may declare only what to build, and say nothing about
        # where records go.  That is not a failure to parse -- it is a file
        # with no opinion on this question, so resolution carries on past it.
        if declared_dir is not None:
            out.append(declared_dir / BASENAME)
    return out


def discovered(start: Path | None = None) -> list[Path]:
    """Corpora found by looking, under the project the caller is standing in."""
    root = project_root(start)
    return [root / layout / BASENAME for layout in LEGACY_LAYOUTS]


def candidates() -> list[Path]:
    """Every place a corpus might be, in descending order of authority."""
    return declared() + discovered()


def _distinct_existing(paths: list[Path]) -> list[Path]:
    """Those that exist, one per underlying file.

    Distinct *routes* to the same file are not an ambiguity, and the routes
    coincide constantly: a corpus normally *is* a symlink into a separate
    trajectory repository, so both known layouts can legitimately name one
    file.  Reporting that as a choice between two corpora made every reader
    unusable in 43sp, whose Makefile points WATCHDOG_LOG_DIR at one of the
    layouts -- a case the declared tier now short-circuits before reaching
    here, though the symlink one still arrives.
    """
    out, seen = [], set()
    for c in paths:
        if not c.exists():
            continue
        key = c.resolve()
        if key not in seen:
            seen.add(key)
            out.append(c)
    return out


def resolve(given: str | os.PathLike | None = None) -> Path:
    """The corpus to read.

    An explicit path is taken as given and must exist -- a typo must fail
    rather than fall through to a default, which would answer a different
    question and look like a real result.
    """
    if given is not None:
        path = Path(given).expanduser()
        if not path.exists():
            raise CorpusError(f"no such corpus: {path}")
        return path

    # A declared corpus wins outright, in the order it was declared.
    # $TRAJECTORY_CORPUS exists precisely to read a pooled or archived corpus
    # that no writer owns, and it could not do that while it merely *competed*
    # with whatever the project happened to have on disk: standing in a
    # project with its own builds.jsonl, pointing the variable at the pool
    # reported "several corpora found" and refused to read either.  Ambiguity
    # is a property of *guessing*, and none of these is a guess.
    #
    # A declared location that holds no corpus yet is simply not a candidate,
    # rather than an assertion that none exists: a project declares where its
    # records will go before its first build has written any.
    for c in declared():
        if c.exists():
            return c

    found = _distinct_existing(discovered())
    if len(found) == 1:
        return found[0]
    if not found:
        tried = "\n".join(f"    {c}" for c in candidates())
        raise CorpusError(
            f"no corpus found. Name one explicitly, set ${ENV_CORPUS} or "
            f"${ENV_LOG_DIR},\n  or commit a {MARKER_NAME} naming the log "
            f"directory.\n  tried:\n{tried}")
    # Genuinely different files, though: two layouts both populated under one
    # project is ambiguous, and picking by priority would quietly answer about
    # whichever this tool happened to rank first.  Both halves of a split
    # corpus is a real possibility.
    listed = "\n".join(f"    {c}  ->  {c.resolve()}" for c in found)
    raise CorpusError(
        f"several corpora found; name the one you mean:\n{listed}")


def resolve_log_dir(start: Path | None = None, *, recording: bool = True) -> Path:
    """Where a *writer* should put its records.

    Unlike `resolve()`, finding nothing is not an error: a project with no
    corpus gets one created, which is how every corpus began.  What *is* an
    error is being unable to tell which of two existing ones is meant --
    unless `recording` is false, in which case there is no dataset to protect
    and the question has shrunk to "where does `last-build.log` go".  Refusing
    to start a build over an ambiguity that cannot affect anything would be
    the tail wagging the dog.

    The reader's tiers, plus a fourth the reader has no use for:

      1. `$WATCHDOG_LOG_DIR` — the operator's instruction.
      2. the project's committed `.isabelle-watchdog` marker.
      3. an existing corpus under one of the known layouts.  This is the tier
         that was missing, and its absence is a bug you cannot see: appending
         to the wrong file is loud, but *creating* the wrong file is silent
         and looks exactly like a first build.
      4. `DEFAULT_LAYOUT`, for a project that genuinely has no corpus.

    `$TRAJECTORY_CORPUS` is deliberately absent.  It is documented as a reader
    override, for pointing a view at a corpus this project does not own;
    honouring it here would mean that reading someone else's dataset silently
    redirects your next build's records into it.  A variable that changes
    where data is *written* should never be one people set casually to look
    at something.
    """
    if os.environ.get(ENV_LOG_DIR):
        return Path(os.environ[ENV_LOG_DIR]).expanduser()

    marker = find_marker(start)
    if marker is not None:
        declared_dir = read_marker(marker)["log_dir"]
        if declared_dir is not None:
            return declared_dir

    found = _distinct_existing(discovered(start))
    if len(found) == 1:
        return found[0].parent
    if found and recording:
        # Refusing is not the same failure as a capture that breaks a build,
        # and must not be softened into one.  This is a configuration error,
        # decided before anything runs, with the fix in the message -- the
        # class `build.py` already puts "no session to build" in.  Guessing
        # instead would split an irreplaceable dataset in a way nothing
        # downstream can detect, since each half is internally consistent.
        listed = "\n".join(f"    {c}  ->  {c.resolve()}" for c in found)
        raise CorpusError(
            f"several corpora under {project_root(start)}; say which to "
            f"record into.\n  Set ${ENV_LOG_DIR}, or commit a {MARKER_NAME} "
            f"naming the log directory.\n{listed}")

    return project_root(start) / DEFAULT_LAYOUT


def resolve_repo(given: str | os.PathLike | None = None) -> Path:
    """The source repository the diffs came from.

    Needed only by the subcommands that verify or materialise payloads
    (`check`, `repair`, `replay`, `extract`); the rest read the corpus alone
    and must not be made to supply one.
    """
    repo = Path(given).expanduser() if given is not None else project_root()
    if not (repo / ".git").exists():
        raise CorpusError(f"{repo} is not a git repository (use --repo)")
    return repo


# -------------------------------------------------------------------- loading

#
# One damaged line must cost one record, never the corpus.  The reader used to
# be `json.loads` over every line, so a single torn append -- a full disk, a
# killed process, two builds writing at once -- made every reader raise, and
# the next append glued itself onto the torn tail, turning one damaged record
# into two.  (The idea is Riegeli's, as EnvLogger uses it: a reader must be able
# to step past a bad region and say where it was.)  Records are large enough
# for this to be more than theory: ndtht holds diffs of several megabytes.
#
# A torn line needs no checksum to detect: JSON that was cut off does not
# parse, and a payload that parses but is wrong is `check`'s business, against
# the record's own tree id.

class Line(NamedTuple):
    """One non-blank line of a corpus, parsed or not."""
    number: int                 # 1-based, counting blank lines, as `sed -n Np` does
    offset: int                 # byte offset of its first byte
    raw: bytes                  # as stored, newline included when there is one
    record: "dict | None"       # None when the line is not a record
    error: "str | None"         # why not

    @property
    def damaged(self) -> bool:
        return self.record is None

    def describe(self) -> str:
        head = self.raw[:60].decode("utf-8", "replace").rstrip("\n")
        return (f"line {self.number} (byte {self.offset}, {len(self.raw)} bytes): "
                f"{self.error} -- starts {head!r}")


@contextlib.contextmanager
def locked(path: Path, exclusive: bool):
    """An advisory lock on the corpus itself, held for the duration.

    Writers append under an exclusive lock and readers read under a shared one,
    so a reader never sees half of an append in progress -- an incomplete
    final line is then genuinely torn, not merely early.  On the file itself
    rather than a sidecar: a `.lock` file would be one more thing in the
    corpus's own git repository.  Best-effort where `flock` is unavailable."""
    fd = os.open(path, os.O_RDONLY)
    try:
        if fcntl is not None:
            fcntl.flock(fd, fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH)
        yield fd
    finally:
        os.close(fd)        # releases the lock


def lines(path: Path) -> list[Line]:
    """Every non-blank line of the corpus, in file order, damaged ones included.

    Read as bytes: a write cut off inside a multi-byte character would make a
    text-mode read fail on the *whole file*, which is the failure being
    removed.  Blank lines carry nothing and are skipped, as they always were."""
    with locked(Path(path), exclusive=False):
        return lines_unlocked(path)


def lines_unlocked(path: Path) -> list[Line]:
    """`lines`, for a caller already holding the lock.  `flock` belongs to an
    open file, not a process, so taking the shared lock again from here while
    this process holds the exclusive one would wait on itself forever."""
    data = Path(path).read_bytes()
    out, pos, number = [], 0, 0
    while pos < len(data):
        end = data.find(b"\n", pos)
        stop = len(data) if end < 0 else end + 1
        raw, number = data[pos:stop], number + 1
        if raw.strip():
            out.append(_parse(number, pos, raw, terminated=end >= 0))
        pos = stop
    return out


def _parse(number: int, offset: int, raw: bytes, terminated: bool) -> Line:
    try:
        rec = json.loads(raw)
    except ValueError as e:              # JSONDecodeError and UnicodeDecodeError
        why = (f"incomplete final line, no newline ({e.__class__.__name__}) -- "
               "a write was cut off" if not terminated else
               f"not JSON ({e})")
        return Line(number, offset, raw, None, why)
    if not isinstance(rec, dict):
        return Line(number, offset, raw, None,
                    f"JSON, but a {type(rec).__name__}, not a record")
    return Line(number, offset, raw, rec, None)


def scan(path: Path) -> "tuple[list[dict], list[Line]]":
    """The records, and the lines that are not records."""
    ls = lines(path)
    return [l.record for l in ls if not l.damaged], [l for l in ls if l.damaged]


def warn_damaged(path: Path, damaged: "list[Line]", shown: int = 10) -> None:
    """One stderr line per damaged line, so no reader skips one silently."""
    for l in damaged[:shown]:
        print(f"corpus: {path} {l.describe()} -- skipped, not a record",
              file=sys.stderr)
    if len(damaged) > shown:
        print(f"corpus: … and {len(damaged) - shown} more damaged lines "
              "(`trajectory check` lists them all)", file=sys.stderr)


def load(path: Path) -> list[dict]:
    """Records in file order, which is chronological within one instance.

    A line that is not a record is skipped *and reported*; the records either
    side of it are unaffected."""
    records, damaged = scan(path)
    warn_damaged(path, damaged)
    return records


def record_key(rec: dict) -> tuple:
    """What identifies a record across a rewrite of its payload."""
    return (rec.get("instance_id"), rec.get("build_id"))


def append(path: Path, rec: dict) -> None:
    """Append one record as one line, so that nothing earlier can damage it.

    Three guards, each against a way an append has gone or could go wrong:

    - **Exclusive lock**, so two builds finishing together cannot interleave
      and a reader holding the shared one never sees half a line.
    - **Start a new line if the file does not end in one.**  A torn earlier
      append then stays one damaged line instead of absorbing this record.
    - **Re-check the file after the lock is granted.**  `repair` replaces the
      corpus by renaming a new file over it; a writer that opened the old one
      and waited on its lock would otherwise append to a file no longer at
      this path, and the record would be lost with no error anywhere."""
    data = (json.dumps(rec) + "\n").encode()
    while True:
        fd = os.open(path, os.O_RDWR | os.O_APPEND | os.O_CREAT, 0o644)
        try:
            if fcntl is not None:
                fcntl.flock(fd, fcntl.LOCK_EX)
            st = os.fstat(fd)
            try:
                now = os.stat(path)
            except FileNotFoundError:
                continue
            if (now.st_dev, now.st_ino) != (st.st_dev, st.st_ino):
                continue                 # replaced while we waited: use the new one
            sep = (b"\n" if st.st_size and os.pread(fd, 1, st.st_size - 1) != b"\n"
                   else b"")
            view = memoryview(sep + data)
            while view:                  # os.write may write less than asked
                view = view[os.write(fd, view):]
            return
        finally:
            os.close(fd)


# ------------------------------------------------------------------ the writer

def _release(version: str) -> "tuple[int, ...] | None":
    """The leading numeric segment of a version, or None if there isn't one.

    Only the release segment, deliberately.  A full PEP 440 ordering would be
    the fourth-largest thing in this file and would exist to sort
    `0.1.0.dev0`, which predates `writer_version` and so cannot appear in the
    field this serves.
    """
    parts: list[int] = []
    for piece in version.split("."):
        if not piece.isdigit():
            break
        parts.append(int(piece))
    return tuple(parts) or None


def writer_at_least(rec: dict, version: str) -> bool:
    """Was this record written by `version` or later?

    **Because `>=` on the strings is wrong, and wrong late.**
    `"0.10.0" >= "0.6.0"` is False -- "1" sorts before "6" -- so the obvious
    filter works for exactly as long as the minor number stays single-digit
    and then silently starts excluding the newest records, which is the half
    of the corpus a reader asking an era question most wants. That is a
    filter that reports fewer records rather than an error, which is the
    shape of defect this project keeps finding the expensive way.

    False for a record with no `writer_version` (written before the field) and
    for `0+unknown` (an uninstalled source tree, which cannot say). Both mean
    *cannot confirm*, and the conservative direction is to exclude: a reader
    asking "which records carry post-0.6.0 semantics" must not be told yes by
    one that does not know. Same rule as a null duty cycle reading `unknown`
    rather than `stalled`.
    """
    got, want = _release(rec.get("writer_version") or ""), _release(version)
    if got is None or want is None:
        return False
    # Pad so (0, 6) and (0, 6, 0) compare equal rather than by length.
    n = max(len(got), len(want))
    return got + (0,) * (n - len(got)) >= want + (0,) * (n - len(want))


# ------------------------------------------------------------------- episodes

def episodes(recs: list[dict]) -> list[list[dict]]:
    """Maximal runs of non-ok attempts closed by an ok (logging-design.md
    §12.4).  A trailing run with no closing ok is returned as an open episode.

    Boundaries are SUCCESSES, not commits: a mid-flight commit (committing a
    failing state as a rewind point) is just an attempt whose `git_head`
    differs from the previous one, not a boundary.

    Segmentation is chronological, **not** per working copy, even on a pooled
    log (several instances unioned by concatenation, logging-design.md §16.5).
    That is deliberate: worktrees are used sequentially here, so an unfinished
    run on one instance genuinely continues on the next — in the
    main→stac/wip pool the handoff shows the same session failing at the same
    `by` line on either side of the seam, one repair, two working copies.
    Splitting by instance would cut that trajectory in half.

    The assumption that fails is *concurrent* instances, whose records
    interleave; then a run really would splice unrelated work.
    `interleaving(recs)` measures it, and the views warn when it is non-zero.
    """
    out: list[list[dict]] = []
    cur: list[dict] = []
    for rec in recs:
        cur.append(rec)
        if rec["outcome"] == "ok":
            out.append(cur)
            cur = []
    if cur:
        out.append(cur)
    return out


def interleaving(recs: list[dict]) -> tuple[int, int]:
    """(instances, interleave excess) for a possibly-pooled log.

    Sequential handoff between n instances costs exactly n-1 switches between
    consecutive records; anything beyond that is genuine concurrency, which
    chronological episode segmentation cannot model.
    """
    ids = [r.get("instance_id") for r in recs]
    switches = sum(1 for a, b in zip(ids, ids[1:]) if a != b)
    return len(set(ids)), max(0, switches - (len(set(ids)) - 1))
