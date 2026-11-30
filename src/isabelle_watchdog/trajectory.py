#!/usr/bin/env python3
"""Read, measure and repair a build-trajectory corpus.

Works against any corpus written by `build_record.py`, in any project: the
source repository is named with `--repo`, and every base tree is resolved from
the record's own `git_head`, so a corpus that starts partway into a project's
history -- or that re-baselines on mid-flight commits -- is handled correctly.

The measuring and reading commands are implemented in `attempts.py` and the
integrity ones here; the split is historical (two projects, two scripts) and
is not something a caller should have to know.  `trajectory --help` groups
them by the question they answer, `audit` among them -- the validation suite
for these statistics was reachable only by someone who already knew it was
there, which for a suite guarding published numbers is not reachable at all.

BASE TREE PER RECORD.  `build_record` anchors each diff on the previous
attempt's snapshot tree, *except* when HEAD has moved since (a commit landed
mid-run), in which case it re-baselines on the new HEAD's tree so the committed
content stays out of the payload.  Treating a corpus as one flat chain
therefore desynchronises at the first commit.  This tool applies the same rule
in reverse.

THE SNAPSHOT ID IS THE CHECKSUM.  Each record stores `tree`, the id of the
snapshot it was computed from -- a hash of that snapshot's entire content.
The recorder built each snapshot as `read-tree HEAD` plus the staged
allowlist, and stored the full-tree diff between consecutive snapshots.  So
starting from the record's commit and applying the payloads in order
(`git apply --cached`, in a scratch index) rebuilds every snapshot, and
`write-tree` recomputes its id.  A payload is `sound` when it rebuilds the
recorded id and its hunks are well-formed.

That rests on the corpus and the commits it names, and on nothing else.  It
used to rest on the snapshot tree objects themselves (`git diff <base>
<tree>`, compared with the payload), which nothing references, so `git gc`
deletes them after two weeks and a record's verdict went from `sound` to
`unverified` with no change to the record.  Those objects are now consulted
only to *recover* the content of a record already found defective.  Records
are out of reach only when their commit is: history rewritten, or not fetched.

Regeneration is NOT byte-stable over time -- see `normalise` -- so where a
repair does regenerate, the comparison canonicalises the one field that
drifts, and a repair appends only the missing tail rather than overwriting
the record.

TWO INDEPENDENT AXES.  *Payload integrity* asks whether the diff faithfully
records what the snapshot saw; *capture coverage* asks whether the snapshot saw
the edit at all.  Regeneration settles only the first.  A record whose snapshot
never moved has a perfectly faithful empty payload and may still have missed
the whole edit, so empty payloads are judged on coverage, never on bytes.

DEFECT CLASSES (`check`):

  sound              payload rebuilds the recorded snapshot id from its base,
                     and its hunks are well-formed.
  truncated          the signature of a diff passed through `.strip()`, which
                     eats the trailing newline and any trailing run of
                     whitespace-only context lines (a blank source line is a
                     context line holding a single space).  Exactly
                     repairable: either the stored payload is a prefix of a
                     regeneration, or restoring that tail rebuilds the
                     recorded id -- which needs no snapshot object at all.
  divergent          does not rebuild its snapshot, and differs from a
                     regeneration other than by truncation.  Repairable by
                     regeneration while the snapshot object survives, but
                     report it: it means something other than the `.strip()`
                     bug.
  unverified         no chain of payloads from a commit reaches the record: its
                     commit is not in the repository's history, or an earlier
                     record in the same commit's run did not rebuild and its
                     content is unknown.  The detail says which.  Deliberately
                     NOT called sound: hunk accounting cannot see a lost
                     `+`/`-` line that leaves the counts balanced.
  stripped?          as `unverified`, but the final hunk body is short by an
                     equal number of old and new lines, so whole trailing
                     context lines are missing.  Repairable only under
                     `--heuristic`, and only as blank lines.
  damaged            does not rebuild its snapshot and cannot be repaired: a
                     hunk body short by an unequal number (a `+`/`-` line went
                     missing, which `.strip()` cannot do), or a payload that
                     rebuilds some other tree with no object to regenerate
                     from.  Guessing the content would be fabrication.
  empty-consistent   empty payload, and the rebuilt base is the recorded
                     snapshot id.
                     Nothing changed -- a plain rebuild with no source edits,
                     not a defect.
  empty-recoverable  empty payload but the snapshot id differs from the rebuilt
                     base.  Recoverable by regeneration while the snapshot
                     object survives; `empty-lost-objects` once it does not.
  empty-blind        empty payload, snapshot tree unchanged, yet the outcome
                     flips between `fail` and `ok`.  A prover is deterministic
                     on identical sources, so the sources must have changed and
                     the snapshot did not see them.  The payload is faithful;
                     the *capture* missed the edit.  Unrecoverable -- the
                     content was never captured.  Two causes, dated apart by
                     `check`: before 2026-07-27 it is the tracked-only gap,
                     which was a recorder bug and is fixed; after it, a source
                     path outside `$BUILD_SOURCE_PATHSPECS`, which is a
                     deliberate narrowing and so a question rather than a
                     fault.  Flips involving `timeout` are excluded, a timeout
                     being wall-clock dependent and so able to differ on
                     identical input.

ATTRIBUTING AN OUTCOME.  An outcome is only interpretable against the
conditions that produced it, so each record also carries the watchdog budgets
in force (`limits`) and the non-source files that changed (`other_changed`).
`flips` uses both: without them an `ok -> timeout` whose source diff is empty
is indistinguishable from a proof that got slower, when the cause may have been
a Makefile edit halving `WALL_TIMEOUT`.

CORPUS is optional everywhere: it defaults to $TRAJECTORY_CORPUS, then
$WATCHDOG_LOG_DIR/builds.jsonl (the variable the watchdog and the recorder
already honour, so a reader lands where the writer wrote), then the directory
named by a committed .isabelle-watchdog marker, then the known layouts under
the project the caller is standing in.  The first three are declarations and
win outright; only the last can be ambiguous.  See corpus.py.

Usage:
    trajectory check    [CORPUS] [--repo PATH]
    trajectory repair   [CORPUS] [--repo PATH] [--apply] [--heuristic]
    trajectory replay   [CORPUS] [--repo PATH] [--from N] [--to N]   (check, over a range)
    trajectory extract  [CORPUS] N DEST [--repo PATH]
    trajectory list     [CORPUS] [-n N] [--all]
    trajectory show     [CORPUS] BUILD_ID [--full]
    trajectory episodes [CORPUS] [-n N] [--diffs] [--full] [--all]
    trajectory notes    [CORPUS] [--raw] [--loci]
    trajectory classify [CORPUS] BUILD_ID [-v]
    trajectory lengths  [CORPUS] [--fit] [--by-project] [--csv|--json]
    trajectory size     [CORPUS] [--compare DIR...] [--json]
    trajectory progress [CORPUS]
    trajectory flips    [CORPUS]
    trajectory audit    [NAME] [-i CORPUS] [...]
"""

from __future__ import annotations

import argparse
import collections
import importlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from . import __version__
from . import corpus

HUNK = re.compile(r"^@@ -\d+(?:,(\d+))? \+\d+(?:,(\d+))? @@")

# The subcommands that rebuild snapshots from the project's commits, and so
# genuinely need `--repo`.  The rest read the corpus alone; requiring a
# repository of them made a reader of a shared or archived corpus supply one
# it had no reason to have.
NEEDS_REPO = ("check", "repair", "replay", "extract")

NOTE_REGENERATED = ("payload restored from a re-diff of the recorded base and "
                    "snapshot tree objects; only the lost tail was appended")
NOTE_HEURISTIC = ("trailing blank context lines restored from the hunk header; the tree "
                  "objects were unavailable, so this is inferred rather than regenerated")
NOTE_VERIFIED_TAIL = ("final newline and trailing blank context lines restored; "
                      "the result rebuilds the recorded snapshot tree id exactly")


# --------------------------------------------------------------------------- git

def git(repo: Path, args: list[str], **kw) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(repo), *args],
                          capture_output=True, text=True, **kw)


def have_objects(repo: Path, ids) -> set[str]:
    """Which of `ids` exist in `repo`, in one batch call."""
    ids = sorted({i for i in ids if i})
    if not ids:
        return set()
    p = git(repo, ["cat-file", "--batch-check"], input="\n".join(ids) + "\n")
    return {f[0] for f in (l.split() for l in p.stdout.splitlines())
            if len(f) >= 2 and f[1] in ("tree", "commit", "blob")}


def head_trees(repo: Path, commits) -> dict[str, str]:
    """commit id -> its tree id, in one batch call.

    Parsed as **bytes**, because the size in each `--batch` header is a byte
    count.  Walking a decoded string by it overshoots by one character per
    surplus byte of UTF-8 in the commit message, and the search for the next
    header then skipped that commit.  The commit dropped out of the result, and
    `classify` reported its records as having lost their objects (#10).

    The stream is consumed in order, one header at a time, rather than
    searched: git answers every query line in input order, either
    `<id> <type> <size>` plus body, or `<id> missing` / `<id> ambiguous`.
    """
    commits = sorted({c for c in commits if c})
    if not commits:
        return {}
    stream = subprocess.run(["git", "-C", str(repo), "cat-file", "--batch"],
                            input=("\n".join(commits) + "\n").encode(),
                            capture_output=True).stdout
    out, pos = {}, 0
    for c in commits:
        nl = stream.find(b"\n", pos)
        if nl < 0:
            break
        header = stream[pos:nl].split()
        pos = nl + 1
        if len(header) != 3:            # missing, ambiguous: no body follows
            continue
        size = int(header[2])
        body = stream[pos:pos + size]
        pos += size + 1                 # the body is followed by one LF
        if header[1] == b"commit":
            m = re.match(rb"tree ([0-9a-f]{40,64})", body)
            if m:
                out[c] = m.group(1).decode()
    return out


INDEX_LINE = re.compile(r"(?m)^index ([0-9a-f]+)\.\.([0-9a-f]+)")


def normalise(diff: str) -> str:
    """Canonicalise the parts of a diff that are not stable over time.

    `core.abbrev` defaults to `auto`, so the object ids on an `index` line are
    abbreviated to a length that grows with the repository.  A payload recorded
    when the repo was smaller therefore regenerates *differently* today -- two
    bytes longer per index line -- with no corruption whatever.  Comparing raw
    bytes would reclassify every such record as damaged and, worse, invite a
    "repair" that rewrites healthy history.

    Truncating both sides to the shortest abbreviation git ever emits removes
    the only field that drifts, and it appears solely in the header of each
    file section -- never in the trailing whitespace that `.strip()` ate -- so
    a tail computed on normalised text is byte-identical to the real one."""
    return INDEX_LINE.sub(lambda m: f"index {m.group(1)[:7]}..{m.group(2)[:7]}", diff)


# --------------------------------------------------------------- corpus analysis

def hunk_shortfalls(diff: str) -> list[tuple[str, int, int]]:
    """(header, old_missing, new_missing) for every hunk whose body is short."""
    lines, i, out = diff.split("\n"), 0, []
    while i < len(lines):
        m = HUNK.match(lines[i])
        if not m:
            i += 1
            continue
        want_old, want_new = int(m.group(1) or 1), int(m.group(2) or 1)
        header = lines[i]
        i += 1
        old = new = 0
        while i < len(lines) and (old < want_old or new < want_new):
            line = lines[i]
            if line.startswith("+"):
                new += 1
            elif line.startswith("-"):
                old += 1
            elif line.startswith(" ") or line == "":
                old += 1
                new += 1
            elif line.startswith("\\"):
                pass
            else:
                break
            i += 1
        if old < want_old or new < want_new:
            out.append((header, want_old - old, want_new - new))
    return out


class Reconstruction:
    """Snapshots rebuilt from a commit and the payloads after it.

    The recorder made each snapshot as `read-tree HEAD`, stage the allowlist,
    `write-tree`, and stored the full-tree diff between consecutive snapshots.
    So from the commit's tree, `git apply --cached` of each payload in turn
    rebuilds every snapshot, and `write-tree` recomputes its id -- a hash of
    the whole snapshot's content, which the record already carries as `tree`.

    Everything happens in a scratch index and a scratch object directory that
    reads the project's store through `alternates`, so nothing is written to
    the project, and no working tree is involved: `.gitignore` and
    `export-ignore` never get a say in what the snapshot contains.
    """

    def __init__(self, repo: Path):
        self.repo = repo
        common = git(repo, ["rev-parse", "--git-common-dir"]).stdout.strip()
        self.dir = Path(tempfile.mkdtemp(prefix="trajectory-"))
        (self.dir / "objects").mkdir()
        self.env = {**os.environ,
                    "GIT_INDEX_FILE": str(self.dir / "index"),
                    "GIT_OBJECT_DIRECTORY": str(self.dir / "objects"),
                    "GIT_ALTERNATE_OBJECT_DIRECTORIES":
                        str((Path(repo) / common / "objects").resolve())}

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        shutil.rmtree(self.dir, ignore_errors=True)

    def run(self, args: list[str], **kw) -> subprocess.CompletedProcess:
        return subprocess.run(["git", "-C", str(self.repo), *args],
                              capture_output=True, text=True, env=self.env, **kw)

    def load(self, tree: str) -> bool:
        return self.run(["read-tree", tree]).returncode == 0

    def apply(self, diff: str) -> tuple[str | None, str]:
        """Apply `diff` to the index; the resulting tree id, or None and why."""
        p = self.run(["apply", "--cached", "--whitespace=nowarn", "-"],
                     input=diff if diff.endswith("\n") else diff + "\n")
        if p.returncode:
            return None, (p.stderr.strip().splitlines() or ["git apply failed"])[0]
        return self.run(["write-tree"]).stdout.strip() or None, ""

    def diff(self, base: str, tree: str) -> str | None:
        p = self.run(["diff", "--no-color", "-M", base, tree])
        return p.stdout if p.returncode == 0 else None

    def materialise(self, tree: str, dest: Path) -> int:
        """Write `tree` out as files, from `ls-tree` + `cat-file` rather than
        `git archive`, which would silently drop anything `export-ignore`d."""
        listing = self.run(["ls-tree", "-r", tree]).stdout.splitlines()
        for line in listing:
            meta, path = line.split("\t", 1)
            _mode, kind, oid = meta.split()
            if kind != "blob":
                continue
            out = dest / path
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_bytes(subprocess.run(
                ["git", "-C", str(self.repo), "cat-file", "blob", oid],
                capture_output=True, env=self.env).stdout)
        return len(listing)


def starts_segment(records: list[dict], i: int) -> bool:
    """Whether record `i` was diffed against its commit's tree rather than
    against the previous attempt's snapshot (build_record's re-baseline rule)."""
    if i == 0:
        return True
    prev = records[i - 1]
    return prev.get("tree") is None or prev.get("git_head") != records[i].get("git_head")


def restore_tail(diff: str, n: int) -> str:
    """`diff` with its final newline and `n` blank context lines restored --
    what `.strip()` removes, and so the shape of its repair."""
    return (diff if diff.endswith("\n") else diff + "\n") + " \n" * n


def tail_shortfall(diff: str) -> int | None:
    """How many blank context lines `.strip()` could have taken from `diff`:
    0 if only the final newline is missing, None if the damage is not that
    shape (an unequal shortfall, or one in more than one hunk), and also None
    for a payload with no defect of the kind at all."""
    short = hunk_shortfalls(diff)
    if not short:
        return None if diff.endswith("\n") else 0
    if len(short) == 1 and short[0][1] == short[0][2]:
        return short[0][1]
    return None


def _chain(records: list[dict], repo: Path, rc: Reconstruction,
           lo: int = 0, hi: int | None = None):
    """Yield one verdict per record in records[lo..hi]; `lo` must start a segment.

    A verdict rests on the corpus and the commits it names, and on nothing
    else.  Snapshot tree objects are consulted only to *recover* content for a
    record already found defective -- never to decide whether one is sound --
    so a verdict does not change when `git gc` prunes them.
    """
    hi = len(records) - 1 if hi is None else hi
    heads = head_trees(repo, [records[i].get("git_head") for i in range(lo, hi + 1)
                              if starts_segment(records, i)])
    stored = have_objects(repo, [records[i].get("tree") for i in range(lo, hi + 1)])
    state, why = None, ""
    for i in range(lo, hi + 1):
        rec = records[i]
        head, tree, diff = rec.get("git_head"), rec.get("tree"), rec.get("diff") or ""
        if starts_segment(records, i):
            state = heads.get(head)
            if state is None or not rc.load(state):
                state = None
                why = (f"commit {head[:12]} is not in this repository's history"
                       if head else "the record names no git_head")
        v = {"i": i, "outcome": rec.get("outcome"), "base": state, "tree": tree}

        if state is None:
            # Nothing reaches this record from a commit, so the payload can
            # only be judged against itself.  Never call that `sound`: hunk
            # accounting cannot see a lost `+`/`-` line that leaves the counts
            # balanced.
            short = hunk_shortfalls(diff) if diff.strip() else []
            if not short:
                v["class"], v["detail"] = "unverified", why
            elif all(a == b for _, a, b in short) and len(short) == 1:
                v["class"] = "stripped?"
                v["detail"] = f"{short[0][1]} trailing context line(s) missing"
            else:
                v["class"] = "damaged"
                v["detail"] = "; ".join(f"{h}: -{a}/+{b}" for h, a, b in short)
            yield v
            continue

        if tree is None:
            v["class"], v["detail"] = "unverified", "no snapshot tree recorded"
            state, why = None, f"follows record {i}, which records no snapshot tree"
            yield v
            continue

        # Payload integrity and capture coverage are orthogonal.  A record
        # whose snapshot never moved has a *faithful* empty payload -- the
        # recorder did its job -- and yet may still have missed the edit
        # entirely, if the file being edited was outside the snapshot's
        # allowlist.  Reconstruction can only ever certify the first; the
        # outcome flip is what detects the second.
        if not diff.strip():
            if state == tree:
                prev = records[i - 1] if i else None
                oa, ob = (prev.get("outcome") if prev else None), rec.get("outcome")
                if prev and oa != ob and "timeout" not in (oa, ob):
                    v["class"] = "empty-blind"
                    v["detail"] = f"{oa} -> {ob} with an unchanged snapshot"
                else:
                    v["class"] = "empty-consistent"
                yield v
                continue
            regen = rc.diff(state, tree) if tree in stored else None
            if regen and regen.strip():
                v["class"], v["repair"] = "empty-recoverable", regen
                v["detail"] = f"{len(regen.splitlines())} lines recoverable"
            else:
                v["class"] = "empty-lost-objects"
                v["detail"] = "the snapshot moved, but the payload is empty"
            state, why = _carry(rc, tree, i, regen is not None)
            yield v
            continue

        # Sound means both halves: the payload rebuilds the recorded id, and
        # its hunks are well-formed.  `git apply` accepts a payload that went
        # through `.strip()` and rebuilds the right tree from it, so the id
        # alone would certify a payload whose headers promise lines its body
        # no longer has.
        got, err = rc.apply(diff)
        short = hunk_shortfalls(diff)
        if got == tree and not short and diff.endswith("\n"):
            v["class"], state = "sound", tree
            yield v
            continue

        # A defect, established by the chain alone.  What follows decides only
        # how it can be repaired -- and whether the content of this snapshot is
        # still known by its id, which is what lets the chain go on past it.
        base, known = state, got == tree
        regen = rc.diff(base, tree) if tree in stored else None
        if regen is not None:
            ns, nr = normalise(diff), normalise(regen)
            if nr.startswith(ns):
                # Append only what was lost, so the record keeps its original
                # abbreviations and every historically accurate byte.
                v["class"], v["repair"] = "truncated", diff + nr[len(ns):]
                v["detail"] = f"{len(nr) - len(ns)} byte(s) lost from the tail"
            else:
                v["class"], v["repair"] = "divergent", regen
                v["detail"] = f"stored {len(diff)}B, regenerated {len(regen)}B"
            known = True
        elif (n := tail_shortfall(diff)) is not None and rc.load(base) \
                and rc.apply(restore_tail(diff, n))[0] == tree:
            # The `.strip()` repair, confirmed: with the tail restored the
            # payload rebuilds exactly the recorded snapshot id, so the repair
            # is no longer an inference.
            v["class"], v["repair"] = "truncated", restore_tail(diff, n)
            v["repair_note"] = NOTE_VERIFIED_TAIL
            v["detail"] = (f"final newline and {n} trailing context line(s) lost; "
                           "restoring them rebuilds the recorded snapshot")
            known = True
        else:
            failed = err or f"rebuilds tree {(got or '?')[:12]}, not the recorded {tree[:12]}"
            v["class"] = "damaged"
            v["detail"] = ("; ".join(f"{h}: -{a}/+{b}" for h, a, b in short)
                           if short else f"does not reproduce its snapshot: {failed}")
        state, why = _carry(rc, tree, i, known)
        yield v


def _carry(rc: Reconstruction, tree: str, i: int, known: bool):
    """The chain's state after a defective record `i`.

    If the snapshot's content is still known -- rebuilt to its id, or present
    as an object -- the next record has an exact base and the chain goes on.
    Otherwise everything after it in this commit's run is out of reach."""
    if known and rc.load(tree):
        return tree, ""
    return None, f"follows record {i}, whose payload did not reproduce its snapshot"


def classify(records: list[dict], repo: Path, verbose: bool = False) -> list[dict]:
    """One verdict per record, by rebuilding each snapshot from its commit."""
    with Reconstruction(repo) as rc:
        return list(_chain(records, repo, rc))


CLEAN = ("sound", "empty-consistent")
EXACT = ("truncated", "divergent", "empty-recoverable")
UNRECOVERABLE = ("damaged", "empty-blind", "empty-lost-objects")

# The records whose snapshot was rebuilt exactly -- what `extract` can write out.
REBUILT = ("sound", "empty-consistent", "empty-blind")

# Payloads that do not faithfully record their snapshot.  `empty-blind` is not
# among them: its payload is faithful, it is the capture that missed the edit.
PAYLOAD_DEFECTS = ("truncated", "divergent", "empty-recoverable", "stripped?",
                   "damaged", "empty-lost-objects")

# `unverified` is neither clean nor broken -- no chain from a commit reaches
# it.  It is reported separately so a corpus never looks healthier than the
# evidence supports.
UNJUDGED = ("unverified",)


# ------------------------------------------------------------------- subcommands

def cmd_check(records, repo, args) -> int:
    """Report every verdict; exit 1 if any payload fails to record its snapshot.

    `unverified` and `empty-blind` do not fail it: the first is unjudged, the
    second a faithful payload of a capture that missed an edit."""
    verdicts = classify(records, repo)
    lo = getattr(args, "start", None) or 0
    hi = getattr(args, "stop", None)
    verdicts = [v for v in verdicts if v["i"] >= lo and (hi is None or v["i"] <= hi)]
    counts = collections.Counter(v["class"] for v in verdicts)
    shown = 0
    for v in verdicts:
        if v["class"] in CLEAN:
            continue
        if shown < 40:
            print(f"  {v['i']:>4} [{v['outcome']:>7}]  {v['class']:<18} {v.get('detail','')}")
        shown += 1
    if shown > 40:
        print(f"  … and {shown - 40} more")
    print(f"\n{len(verdicts)} records:")
    for k, n in counts.most_common():
        print(f"  {n:>5}  {k}")
    exact = sum(counts[k] for k in EXACT)
    heur = counts["stripped?"]
    lost = sum(counts[k] for k in UNRECOVERABLE)
    unjudged = sum(counts[k] for k in UNJUDGED)
    if exact:
        print(f"\n{exact} exactly repairable: `repair --apply`.")
    if heur:
        print(f"{heur} repairable only by inference (no commit reaches them): add `--heuristic`.")
    if unjudged:
        print(f"{unjudged} unverified -- well-formed, but no chain of payloads from a "
              "commit reaches them:")
        for line in _unjudged_causes(v for v in verdicts if v["class"] in UNJUDGED):
            print(f"  {line}")
    if counts["empty-blind"]:
        blind = [v for v in verdicts if v["class"] == "empty-blind"]
        old = sum(1 for v in blind
                  if (records[v["i"]].get("timestamp") or "")
                  < corpus.UNTRACKED_CAPTURE_FIX)
        print(f"{len(blind)} empty payloads are FAITHFUL but BLIND: the snapshot "
              "did not move, yet the\n  outcome flipped between fail and ok.  A "
              "prover is deterministic on identical\n  sources, so the edit was to "
              "a file the snapshot did not see.  Unrecoverable\n  either way -- the "
              "content was never captured -- but the two causes are\n  different "
              "questions, so they are counted apart.")
        # Telling every reader to "widen the allowlist" was wrong twice over:
        # it contradicted a narrowing the recorder makes deliberately, and on
        # both real corpora the population is almost entirely the pre-fix
        # tracked-only gap, where there is no allowlist question to answer.
        if old:
            print(f"\n  {old} predate {corpus.UNTRACKED_CAPTURE_FIX}, when capture "
                  "was tracked-only: a theory being\n  authored was invisible until "
                  "its first commit.  Nothing to change -- the\n  recorder was "
                  "fixed, and these records cannot be.")
        if len(blind) - old:
            print(f"\n  {len(blind) - old} were recorded after it, so the edit was "
                  "to a path $BUILD_SOURCE_PATHSPECS\n  does not admit (default "
                  "`*.thy *ROOT *ROOTS`).  That default is narrow on\n  purpose, so "
                  "widening it is a decision about this project rather than a\n  fix "
                  "-- `trajectory show` on the flip says which files changed.")
    if lost - counts["empty-blind"]:
        print(f"{lost - counts['empty-blind']} unrecoverable for other reasons.")
    damaged = getattr(args, "damaged", None) or []
    if damaged:
        # Not records, so not numbered among them: the record numbers above
        # count only lines that parse.  Named by line, which `sed -n Np` reads.
        print(f"\n{len(damaged)} line(s) of the corpus are not records -- a write was "
              "cut off or\n  the line was damaged.  The records around them are "
              "unaffected; the content\n  of these is whatever reached the disk.  "
              "A corpus in git has its earlier\n  state in `git log -p`:")
        for l in damaged:
            print(f"  {l.describe()}")
    return 1 if damaged or any(counts[k] for k in PAYLOAD_DEFECTS) else 0


def _unjudged_causes(verdicts) -> list[str]:
    """Why each unverified record is out of reach, grouped, most common first."""
    anchors, follows, other = collections.Counter(), 0, collections.Counter()
    for v in verdicts:
        d = v.get("detail", "")
        if d.endswith("is not in this repository's history"):
            anchors[d.split()[1]] += 1
        elif d.startswith("follows record"):
            follows += 1
        else:
            other[d] += 1
    out = []
    if anchors:
        out.append(f"{sum(anchors.values())} under {len(anchors)} commit(s) not in this "
                   "repository's history -- rewritten, or not fetched here: "
                   + ", ".join(sorted(anchors)))
    if follows:
        out.append(f"{follows} after a record whose payload did not reproduce its "
                   "snapshot -- repair that one and check again")
    out.extend(f"{n} {d}" for d, n in other.most_common())
    return out


def cmd_repair(records, repo, args) -> int:
    verdicts = classify(records, repo)
    changed = []
    for v in verdicts:
        rec = records[v["i"]]
        if v["class"] in EXACT:
            before = len(rec.get("diff") or "")
            rec["diff"] = v["repair"]
            rec["diff_repaired"] = v.get("repair_note", NOTE_REGENERATED)
            print(f"  {v['i']:>4} [{v['outcome']:>7}]  {v['class']:<18} "
                  f"{before} -> {len(v['repair'])} bytes")
            changed.append(v["i"])
        elif v["class"] == "stripped?" and args.heuristic:
            n = hunk_shortfalls(rec["diff"])[0][1]
            rec["diff"] = restore_tail(rec["diff"], n)
            rec["diff_repaired"] = NOTE_HEURISTIC
            print(f"  {v['i']:>4} [{v['outcome']:>7}]  stripped?          "
                  f"inferred {n} trailing context line(s)")
            changed.append(v["i"])

    if not changed:
        print("nothing to repair.")
        return 0
    if not args.apply:
        print(f"\n(dry run -- {len(changed)} records would change; pass --apply)")
        return 0

    # resolve() first: a corpus is usually a symlink into a trajectory repo, and
    # writing through the link would replace the *link* with a regular file and
    # orphan the real one.  The atomic rename below must target the real path.
    corpus_path = Path(args.corpus).resolve()

    # Corpora normally live in their own git repo, which is a better backup than
    # a .bak file -- so only fall back to one when git cannot serve as the net.
    net = git_safety_net(corpus_path)
    backup = None
    if net is None or args.backup:
        backup = corpus_path.with_suffix(".jsonl.bak")
        shutil.copy2(corpus_path, backup)

    # Classifying took minutes, and a build may have appended meanwhile.  Under
    # the writers' lock, read the file again and write only if it still holds
    # exactly the records repaired: renaming over a newer file would delete
    # an attempt with no error anywhere.  Writers waiting on the lock notice
    # the rename and append to the new file (`corpus.append`).
    tmp = corpus_path.with_suffix(".jsonl.new")
    with corpus.locked(corpus_path, exclusive=True):
        current = corpus.lines_unlocked(corpus_path)
        if ([corpus.record_key(l.record) for l in current if not l.damaged]
                != [corpus.record_key(r) for r in records]):
            print(f"\nnot written: {corpus_path} changed while repair ran (a build "
                  "was\n  recorded?).  Nothing was lost; run `repair --apply` again.",
                  file=sys.stderr)
            if backup:
                backup.unlink(missing_ok=True)
            return 1
        repaired = iter(records)
        with open(tmp, "wb") as fh:
            for l in current:
                # A damaged line is kept as it is and where it is: it is not
                # this command's to judge, and dropping it would destroy the
                # one copy of whatever reached the disk.
                if l.damaged:
                    fh.write(l.raw if l.raw.endswith(b"\n") else l.raw + b"\n")
                else:
                    fh.write(json.dumps(next(repaired)).encode() + b"\n")
        tmp.replace(corpus_path)

    print(f"\nwrote {corpus_path}\n  {len(changed)} records repaired")
    if backup:
        print(f"  backup at {backup}")
    else:
        # Relative to the repo ROOT, not the corpus's own directory: a corpus
        # usually sits in a subdirectory, so the bare filename would not resolve.
        try:
            rel = corpus_path.relative_to(net)
        except ValueError:
            rel = corpus_path
        print(f"  revert with: git -C {net} checkout -- {rel}")
    return 0


def git_safety_net(corpus_path: Path) -> Path | None:
    """The repo root that can restore `corpus_path`, or None if git cannot.

    Requires the file to be both tracked *and* unmodified: a tracked file that
    is already dirty has a committed state that is not the pre-repair state, so
    reverting to it would discard whatever else is pending."""
    d = corpus_path.parent
    if git(d, ["ls-files", "--error-unmatch", corpus_path.name]).returncode != 0:
        return None
    if git(d, ["diff", "--quiet", "--", corpus_path.name]).returncode != 0:
        print(f"note: {corpus_path.name} is already modified relative to git, so the "
              "committed\n      copy is not the pre-repair state -- writing a .bak too.")
        return None
    root = git(d, ["rev-parse", "--show-toplevel"]).stdout.strip()
    return Path(root) if root else None


def cmd_replay(records, repo, args) -> int:
    """`check`, for a range of records.

    `replay` used to be the second route -- apply the payloads instead of
    re-diffing -- but it needed the snapshot objects too.  Applying from the
    commit is now what `check` does for every record, so the two are one
    verification; this keeps the name, the range and the exit status."""
    return cmd_check(records, repo, args)


FILE_HEADER = re.compile(r"^\+\+\+ b/(.*)$")
HUNK_FULL = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
LOCI_IN_HEAD = [re.compile(r'\(line (\d+) of "([^"]+)"\)'),
                re.compile(r"line (\d+) of (\S+)")]


def theory_key(name: str) -> str:
    """Collapse the several ways a theory is named into one key.

    A compile error cites a path (`…/isabelle/SP_Slowdown.thy`); a watchdog kill
    cites a session-qualified name (`SPSlowdown.SP_Slowdown`); a diff cites a
    repo-relative path.  All three must compare equal or every transition looks
    like a cross-file edit."""
    b = Path(name).name
    return b[:-4] if b.endswith(".thy") else b.rsplit(".", 1)[-1]


def error_loci(rec: dict) -> list[tuple[str, int]]:
    """(theory, line) pairs, from `error_loci` or parsed out of `error_head`.

    Older corpora predate the `error_loci` field and carry only the first two
    `***` lines, so roughly half their failures name no location at all."""
    if rec.get("error_loci"):
        return [(theory_key(f), int(l)) for f, l in rec["error_loci"]]
    head = rec.get("error_head") or ""
    for pat in LOCI_IN_HEAD:
        found = [(theory_key(m.group(2)), int(m.group(1))) for m in pat.finditer(head)]
        if found:
            return found
    return []


def hunks_by_theory(diff: str) -> dict[str, list[tuple[int, int, int, int]]]:
    out, cur = collections.defaultdict(list), None
    for line in diff.split("\n"):
        m = FILE_HEADER.match(line)
        if m:
            cur = theory_key(m.group(1))
            continue
        m = HUNK_FULL.match(line)
        if m and cur:
            out[cur].append((int(m.group(1)), int(m.group(2) or 1),
                             int(m.group(3)), int(m.group(4) or 1)))
    return dict(out)


def map_line(hunks, ln: int) -> int | None:
    """Where old line `ln` ends up after the edit; None if the edit covers it.

    Without this correction an insertion anywhere above the error makes the
    error's line number grow, and 'the error moved later in the file' fires on
    pure drift rather than on progress."""
    delta = 0
    for old_start, old_len, new_start, new_len in sorted(hunks):
        if ln < old_start:
            break
        if old_start <= ln < old_start + old_len:
            return None
        delta = (new_start + new_len) - (old_start + old_len)
    return ln + delta


def cmd_progress(records, repo, args) -> int:
    """Classify each fail -> next-attempt transition: did the edit make progress?

    Line numbers alone cannot settle this (see INSIGHTS.md #19); the output
    separates what they *can* decide from what needs the error text."""
    tally = collections.Counter()
    for i in range(1, len(records)):
        prev, cur = records[i - 1], records[i]
        if prev.get("outcome") == "ok":
            continue                                   # a new trajectory starts
        pl = error_loci(prev)
        hunks = hunks_by_theory(cur.get("diff") or "")
        if not pl or not hunks:
            tally["unclassifiable (no locus, or no edit)"] += 1
            continue
        theory, old_line = min(pl, key=lambda x: x[1])
        old_line = min(ln for f, ln in pl if f == theory)
        if theory not in hunks:
            tally["edit was in a different theory"] += 1
            continue
        hs = hunks[theory]
        mapped = map_line(hs, old_line)

        if cur.get("outcome") == "ok":
            tally["OK  · edit covered the failing line" if mapped is None
                  else "OK  · failing line untouched (the fix was elsewhere)"] += 1
            continue
        cl = [ln for f, ln in error_loci(cur) if f == theory]
        if not cl:
            tally["error left the theory"] += 1
            continue
        new_line = min(cl)
        inside = any(ns <= new_line < ns + nl for _, _, ns, nl in hs)
        if mapped is None:
            if inside:
                # The edit rewrote the failing proof and it still fails there.
                # Whether that is partial progress or none is exactly what line
                # numbers cannot say -- fall back to the error text.
                moved = (prev.get("error_head") or "") != (cur.get("error_head") or "")
                tally["still failing in the edited region, DIFFERENT error"
                      if moved else
                      "still failing in the edited region, SAME error"] += 1
            else:
                tally["edited the failing line; error moved off it"] += 1
        elif new_line > mapped:
            tally["error advanced past the edit"] += 1
        elif new_line == mapped:
            tally["error at the same drift-corrected line"] += 1
        else:
            tally["error retreated (something earlier broke)"] += 1

    total = sum(tally.values())
    print(f"{total} transitions out of a fail:\n")
    for k, n in tally.most_common():
        print(f"  {n:>5}  {k}")
    return 0


def cmd_notes(records, repo, args) -> int:
    """Show the reasoning attached to each attempt, scored against what happened.

    The scoring is the point.  A note that predicted `ok` and got `fail` marks
    a place where the engineer's model of the system was wrong, which is
    exactly the record worth re-reading; a corpus of notes without outcomes
    attached is a diary, and diaries are not evidence."""
    noted = [(i, r) for i, r in enumerate(records) if r.get("note")]
    if not noted:
        print(f"{len(records)} records, none carry a note.\n"
              f"Write a note before building — see `make note`.")
        return 0

    scored = hits = posthoc = 0
    for i, rec in noted:
        outcome = rec.get("outcome")
        pred = rec.get("note_predicted")
        mark = ""
        if pred:
            scored += 1
            if pred == outcome:
                hits += 1
                mark = f"  predicted {pred} ✓"
            else:
                mark = f"  predicted {pred}, got {outcome}  <-- SURPRISE"
        if rec.get("note_pre_build") is False:
            posthoc += 1
            mark += "  [written after the build: not a prediction]"
        print(f"\n#{i}  {outcome}  {rec.get('elapsed_s')}s"
              f"  {rec.get('timestamp', '')}{mark}")
        fields = rec.get("note_fields") or {}
        if args.raw or not fields:
            for line in (rec.get("note") or "").strip().splitlines():
                print(f"    {line}")
        else:
            for key in ("diagnosis", "change", "expect", "ref", "notes"):
                if key in fields:
                    body = [ln.strip() for ln in fields[key].splitlines()] or [""]
                    print(f"    {key + ':':<11}{body[0]}")
                    for line in body[1:]:
                        print(f"    {'':<11}{line}")
        if args.loci:
            for thy, ln in error_loci(rec):
                print(f"      -> {thy}:{ln}")

    print(f"\n{len(noted)}/{len(records)} records carry a note.")
    if scored:
        print(f"{hits}/{scored} predictions correct "
              f"({100 * hits // scored}%); {scored - hits} surprises.")
    else:
        print("No note named an expected outcome (`expect: ok|fail|timeout`).")
    if posthoc:
        print(f"{posthoc} note(s) postdate their build and are summaries, "
              f"not predictions — excluded from nothing, but read them as such.")
    return 0


def limit_changes(prev: dict, rec: dict) -> list[str]:
    """Watchdog budgets that differ between two attempts, as 'key old->new'."""
    a, b = prev.get("limits") or {}, rec.get("limits") or {}
    if not a or not b:
        return []
    return [f"{k} {a.get(k)}->{b.get(k)}" for k in sorted(set(a) | set(b))
            if a.get(k) != b.get(k)]


def cmd_flips(records, repo, args) -> int:
    """Attribute every outcome change to something that actually changed.

    The case this exists for: a build flips ok -> timeout and the theory was
    never touched, because the Makefile halved WALL_TIMEOUT.  Recorded as
    outcome plus source diff alone, that is indistinguishable from a proof
    that got slower, and reads as a regression in the mathematics.  With the
    budgets in the record it is a one-line attribution."""
    rows = []
    for i in range(1, len(records)):
        prev, rec = records[i - 1], records[i]
        if prev.get("outcome") == rec.get("outcome"):
            continue
        causes = []
        if (rec.get("diff") or "").strip():
            thys = sorted(theory_key(p) for p in paths_in_diff(rec["diff"])[0])
            causes.append("sources: " + ", ".join(thys[:4]))
        for ch in limit_changes(prev, rec):
            causes.append("LIMIT " + ch)
        for path, add, dele in (rec.get("other_changed") or []):
            causes.append(f"non-source: {path} +{add}/-{dele}")
        if prev.get("limits") is None or rec.get("limits") is None:
            causes.append("limits not recorded for one side")
        rows.append((i, prev, rec, causes))

    if not rows:
        print(f"{len(records)} records, no outcome changes.")
        return 0

    for i, prev, rec, causes in rows:
        head = (f"#{i-1} {prev.get('outcome')} -> #{i} {rec.get('outcome')}"
                f"  ({rec.get('elapsed_s')}s")
        lim = rec.get("limits") or {}
        if rec.get("outcome") == "timeout":
            head += f", {rec.get('timeout_reason')}"
            if lim.get("wall_timeout"):
                head += f", wall {lim['wall_timeout']}s"
        print(head + ")")
        if not causes:
            print("    UNEXPLAINED — no source change, no budget change, "
                  "nothing else touched")
        for c in causes:
            print(f"    {c}")
        if rec.get("note_fields", {}) and (rec.get("note_fields") or {}).get("diagnosis"):
            print(f"    note: {rec['note_fields']['diagnosis'].splitlines()[0]}")

    unexplained = sum(1 for *_, c in rows if not c)
    blamed = sum(1 for *_, c in rows if any(x.startswith("LIMIT") for x in c))
    print(f"\n{len(rows)} outcome changes; {blamed} involve a budget change, "
          f"{unexplained} unexplained.")
    return 0


def paths_in_diff(diff: str) -> tuple[set[str], set[str]]:
    """Paths the patch reads (a/ side) and writes (b/ side)."""
    pre, post = set(), set()
    for line in diff.split("\n"):
        for marker, bucket in (("--- ", pre), ("+++ ", post)):
            if line.startswith(marker):
                p = line[len(marker):].strip()
                if p == "/dev/null":
                    continue
                bucket.add(p[2:] if p[:2] in ("a/", "b/") else p)
    return pre, post


def cmd_extract(records, repo, args) -> int:
    """Materialise the snapshot of one record, faithfully.

    From the tree object if it survives, else rebuilt from its commit and the
    payloads since -- the same chain `check` verifies, and only when that chain
    reproduces the recorded tree id, so what is written out is the snapshot and
    not a guess at it."""
    n = int(args.n)
    tree = records[n].get("tree")
    with Reconstruction(repo) as rc:
        if not tree or tree not in have_objects(repo, [tree]):
            lo = n
            while not starts_segment(records, lo):
                lo -= 1
            v = list(_chain(records, repo, rc, lo, n))[-1]
            if v["class"] not in REBUILT:
                why = v.get("detail") or v["class"]
                print(f"record {n} cannot be rebuilt ({v['class']}: {why})",
                      file=sys.stderr)
                return 1
        dest = Path(args.dest)
        if dest.exists():
            shutil.rmtree(dest)
        dest.mkdir(parents=True)
        count = rc.materialise(tree, dest)
    print(f"record {n} [{records[n].get('outcome')}]: {count} paths -> {dest}")
    return 0


# --------------------------------------------------------------------- CLI

# The subcommands came from two scripts written in two projects, and the two
# sets do not overlap by a single name -- thirteen distinct verbs over one
# file format.  That is the argument for one command rather than two: nobody
# choosing between `attempts show` and `trajectory extract` was ever choosing
# between tools, only trying to remember which script had the verb.
#
# Grouped by the question asked, not by the script of origin.  `progress` and
# `flips` came from the integrity tool and `lengths` from the statistics one,
# but all three measure the corpus rather than audit it.
GROUPS = (
    ("integrity", "is the corpus intact, and what exactly happened?",
     ("check", "repair", "replay", "extract")),
    ("reading", "what does a particular attempt or run say?",
     ("list", "show", "episodes", "notes", "classify")),
    ("measuring", "what does the corpus say about the work?",
     ("lengths", "size", "progress", "flips")),
    # The fourth question is about the answers to the other three.  The audits
    # were reachable only as `python -m isabelle_watchdog.audits.<name>`, which
    # is to say reachable only by someone who already knew they existed --
    # nothing in `--help` said so.  A validation suite nobody can find is one
    # nobody runs, and these guard exactly the numbers that get published.
    ("auditing", "do these readers' own statistics hold up?",
     ("audit",)),
)

HELP = {
    "check":    "rebuild every snapshot from its commit and compare (read-only)",
    "repair":   "restore the payloads check found exactly repairable",
    "replay":   "check, for a range of records",
    "extract":  "write one record's snapshot to a directory",
    "list":     "recent attempts, one line each",
    "show":     "full record + the attempt's diff",
    "episodes": "fail-runs closed by a success",
    "notes":    "show attached reasoning, scored against outcomes",
    "classify": "why a delta counts as code or doc-only",
    "lengths":  "histogram of trajectory lengths (the power-law view)",
    "size":     "byte accounting for a project-size breakdown",
    "progress": "classify whether each edit made progress",
    "flips":    "attribute every outcome change to a cause",
    "audit":    "re-derive a published statistic a second way",
}

# Views that count trajectories, and so have to decide whether a prose-only
# edit is an attempt.  The rest read individual records and never ask.
FILTERS_DOC_ONLY = ("list", "episodes", "lengths")

# Views that label a trajectory with the development it belongs to, and so
# both need the fitted attribution and can be steered by a project's
# overrides.  Only `lengths --by-project` does, among the subcommands here;
# the audits attribute much more and fit for themselves.  Offering the flag
# more widely would imply it did something, which is the fault `--repo` had.
ATTRIBUTES = ("lengths",)


def _attempts():
    """The reading and measuring views.

    Was an importlib.spec_from_file_location load, back when `attempts.py`
    was a script rather than a module.  Loading a file that way gives it no
    parent package, so its own `from . import corpus` cannot resolve -- the
    shim outlived the problem it solved and became one.

    A missing `isabelle-layout` exits with the message rather than a
    traceback, which is what the rest of this CLI does with a condition the
    operator can fix -- `no corpus found` lists what it tried and all three
    remedies.  This path was the exception, and it was the one most likely to
    be met: `check` and the builds themselves do not route through here, so
    an absent dependency presents as "the writer works, the readers don't",
    which reads like a corpus problem rather than an install problem.

    The message rides on the exception (`roots.MISSING_LAYOUT`) rather than
    being restated here: reading it off a constant would mean importing
    `roots`, which is the very import that fails.
    """
    try:
        from . import attempts
    except ModuleNotFoundError as exc:
        if exc.name != "isabelle_layout":
            raise
        print(f"FAIL: {exc}", file=sys.stderr)
        raise SystemExit(2)             # as every other fixable failure exits
    return attempts


def _add_audit(sub) -> None:
    """`audit [NAME] [ARGS…]`, deliberately unlike every other subcommand.

    An audit resolves its own corpus and fits its own attribution -- it
    attributes far more than any reader here does -- so it takes `-i CORPUS`
    rather than this parser's positional, and each has flags of its own.
    REMAINDER hands those over untouched.  Restating six argument lists here
    would give this parser a second opinion about them, and a second opinion
    is a thing that drifts; the cost is that a flag must follow NAME.
    """
    s = sub.add_parser("audit", description=HELP["audit"],
                       usage="trajectory audit [NAME] [ARGS ...]")
    s.add_argument("name", nargs="?", default=None,
                   help="which audit to run; omit to list them")
    s.add_argument("rest", nargs=argparse.REMAINDER, metavar="ARGS",
                   help="passed to the audit itself; `NAME -h` lists them")


def cmd_audit(args) -> int:
    """List the audits, or run one.

    Not routed through `main`'s corpus resolution and loading: an audit that
    was handed pre-loaded records would still resolve and load for itself
    (it fits attribution over the whole corpus first), so the work would be
    done twice and, worse, the two resolutions could differ.
    """
    from . import audits
    entries = audits.catalogue()
    known = dict(entries)
    if args.name is None:
        print("Audits of the readers' own measurement decisions.  Each\n"
              "re-derives its quantity a second way rather than re-running\n"
              "the same code path, so agreement is evidence, not tautology.\n")
        for name, gloss in entries:
            print(f"    {name:<13} {gloss}")
        print("\n    trajectory audit NAME [-i CORPUS] [...]"
              "        (`NAME -h` for its own flags)")
        return 0
    if args.name not in known:
        print(f"FAIL: no audit named {args.name!r}.  Known: "
              f"{', '.join(known)}", file=sys.stderr)
        return 2
    mod = importlib.import_module(f"{__package__}.audits.{args.name}")
    # Each audit's `main` parses `sys.argv` itself.  Give it an argv whose
    # program name is how the user actually got here, so its own `--help`
    # and errors quote a command that can be run again.
    saved, sys.argv = sys.argv, [f"trajectory audit {args.name}", *args.rest]
    try:
        return mod.main()
    finally:
        sys.argv = saved


def build_parser() -> argparse.ArgumentParser:
    epilog = "\n".join(
        [""] + [f"{title} -- {gloss}\n" +
                "\n".join(f"    {c:<10} {HELP[c]}" for c in cmds)
                for title, gloss, cmds in GROUPS])
    # The module docstring is the design rationale, several screens of it, and
    # printing all of that for `--help` buries the thing the reader wanted.
    # The first paragraph says what the tool is; the epilog says what it does.
    ap = argparse.ArgumentParser(
        description=__doc__.split("\n\n")[0], epilog=epilog,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    # Before the required subcommand: argparse runs the version action as soon
    # as it sees the flag, so `trajectory -V` answers rather than complaining
    # that COMMAND is missing.
    ap.add_argument("-V", "--version", action="version",
                    version=f"trajectory (isabelle-watchdog) {__version__}")
    # The grouped epilog is the command list, so argparse's own flat one would
    # just repeat it in a worse order.  Omitting `help=` (rather than setting
    # it to SUPPRESS, which argparse prints literally here) is what keeps a
    # subcommand out of that listing while leaving it callable.
    sub = ap.add_subparsers(dest="cmd", required=True, metavar="COMMAND")

    for _, _, cmds in GROUPS:
        for name in cmds:
            if name == "audit":
                _add_audit(sub)
                continue
            s = sub.add_parser(name, description=HELP[name])
            s.add_argument("corpus", nargs="?", default=None,
                           help="builds.jsonl to read (default: "
                                "$TRAJECTORY_CORPUS, else "
                                "$WATCHDOG_LOG_DIR/builds.jsonl, else the "
                                "directory a committed .isabelle-watchdog "
                                "names, else the known layouts under the "
                                "current project)")
            if name in NEEDS_REPO:
                s.add_argument("--repo", default=None,
                               help="source git repository the diffs came "
                                    "from (default: the git top level of the "
                                    "current directory)")
            if name in FILTERS_DOC_ONLY:
                s.add_argument("--all", action="store_true",
                               help="include doc-only deltas "
                                    "(default: code only)")
            if name in ATTRIBUTES:
                s.add_argument("--attribution", metavar="FILE", default=None,
                               help="JSON of attribution facts this corpus "
                                    "cannot show -- directory renames, and "
                                    "targets built against rather than worked "
                                    "on (default: $TRAJECTORY_ATTRIBUTION)")
            if name == "repair":
                s.add_argument("--apply", action="store_true",
                               help="write the corpus back")
                s.add_argument("--heuristic", action="store_true",
                               help="also infer lost context lines where "
                                    "objects are gone")
                s.add_argument("--backup", action="store_true",
                               help="write a .bak even when git can restore "
                                    "the corpus")
            if name == "replay":
                s.add_argument("--from", dest="start", type=int)
                s.add_argument("--to", dest="stop", type=int)
            if name == "notes":
                s.add_argument("--raw", action="store_true",
                               help="print notes verbatim instead of by section")
                s.add_argument("--loci", action="store_true",
                               help="also show the error loci each attempt "
                                    "reported")
            if name == "extract":
                s.add_argument("n", help="record index")
                s.add_argument("dest", help="destination directory")
            if name in ("list", "episodes"):
                s.add_argument("-n", type=int,
                               default=30 if name == "list" else 10,
                               help="how many to show; 0 shows all")
            if name == "episodes":
                s.add_argument("--diffs", action="store_true",
                               help="interleave each attempt's diff under its "
                                    "outcome")
                s.add_argument("--full", action="store_true",
                               help="with --diffs, full diff instead of a stat "
                                    "summary")
            if name in ("show", "classify"):
                s.add_argument("build_id")
            if name == "show":
                s.add_argument("--full", action="store_true",
                               help="full diff instead of a stat summary")
            if name == "classify":
                s.add_argument("-v", "--verbose", action="store_true",
                               help="show the changed code projections behind "
                                    "the verdict")
            if name == "lengths":
                s.add_argument("-n", type=int, default=0,
                               help="use only the last N trajectories; "
                                    "0 = all (default)")
                s.add_argument("--csv", action="store_true",
                               help="emit CSV for plotting")
                s.add_argument("--json", action="store_true", help="emit JSON")
                s.add_argument("--fit", action="store_true",
                               help="fit the two regimes: one-shot spike + "
                                    "repair tail, power law vs geometric")
                s.add_argument("--by-project", action="store_true",
                               help="split by development -- separate results, "
                                    "not one pool")
            if name == "size":
                s.add_argument("--compare", nargs="*", default=[], metavar="DIR",
                               help="also size the git-tracked .thy under these "
                                    "trees")
                s.add_argument("--json", action="store_true", help="emit JSON")
    return ap


def dispatch_attempts(name, records, path, args) -> int:
    """Adapt the statistics commands, whose signatures predate this parser."""
    A = _attempts()
    every = getattr(args, "all", False)
    if name == "list":
        A.cmd_list(records, args.n, every)
    elif name == "show":
        A.cmd_show(records, args.build_id, args.full)
    elif name == "classify":
        A.cmd_classify(records, args.build_id, args.verbose)
    elif name == "episodes":
        A.cmd_episodes(records, args.n, every, diffs=args.diffs, full=args.full)
    elif name == "lengths":
        A.cmd_lengths(records, args.n, every,
                      "csv" if args.csv else "json" if args.json else "text",
                      do_fit=args.fit, by_project=args.by_project)
    elif name == "size":
        A.cmd_size(records, path, args.compare,
                   "json" if args.json else "text")
    return 0


def main() -> int:
    args = build_parser().parse_args()

    # Before the corpus is touched: `audit` owns its own resolution, and
    # `audit` with no name is a listing that needs no corpus at all.
    if args.cmd == "audit":
        return cmd_audit(args)

    try:
        path = corpus.resolve(args.corpus)
        repo = (corpus.resolve_repo(getattr(args, "repo", None))
                if args.cmd in NEEDS_REPO else None)
    except corpus.CorpusError as e:
        print(f"FAIL: {e}", file=sys.stderr)
        return 2

    # `repair` re-derives the path from args so it can resolve() symlinks
    # itself; hand it the resolved one rather than the None it may have been
    # given.
    args.corpus = str(path)
    records, args.damaged = corpus.scan(path)
    # `check` lists them itself, with its exit status; everyone else is told
    # once, so no view drops a line silently.
    if args.cmd not in ("check", "replay"):
        corpus.warn_damaged(path, args.damaged)
    if not records:
        print(f"no attempts recorded yet ({path} is empty)", file=sys.stderr)
        return 1

    # Attribution is a property of the corpus -- which directories hold
    # theories, which build target goes with which -- so it is derived once,
    # here, and the view then asks about one episode at a time.  Only for the
    # views that need it: fitting walks every diff in the corpus, which is
    # wasted work for `check`, and a view that needs it but did not ask fails
    # loudly (`fitted()` raises) rather than quietly labelling from nothing.
    if args.cmd in ATTRIBUTES:
        try:
            _attempts().fit_attribution(records, args.attribution)
        except corpus.CorpusError as e:
            print(f"FAIL: {e}", file=sys.stderr)
            return 2

    own = {"check": cmd_check, "repair": cmd_repair, "replay": cmd_replay,
           "progress": cmd_progress, "notes": cmd_notes, "flips": cmd_flips,
           "extract": cmd_extract}
    if args.cmd in own:
        return own[args.cmd](records, repo, args)
    return dispatch_attempts(args.cmd, records, path, args)


if __name__ == "__main__":
    sys.exit(main())
