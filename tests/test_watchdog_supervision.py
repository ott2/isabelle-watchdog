"""The supervision loop itself, driven by a fake child.

The watchdog does not know it is watching Isabelle.  It watches a pipe and
decides, from the text arriving on it and the clock, whether to let the
process finish or kill its tree -- and which of three diagnoses to record.  A
shell script that prints the right lines at the right times therefore
exercises the real code path, in seconds rather than the minutes a real build
costs, and *without* needing Isabelle installed.

What this cannot check is whether Isabelle still says these things.  That is
`test_isabelle_integration.py`, and the two are complements: this one fails
when the watchdog's logic breaks, that one when Isabelle's output changes.

NOTE: killing a tree ends with `pkill -TERM -f poly` as a safety net for
orphaned Poly/ML processes.  Every timeout test here therefore signals any
process on the machine whose command line contains "poly" -- including an
unrelated interactive Isabelle session.  That is the tool's production
behaviour, not something the tests add.
"""
from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from isabelle_watchdog import watchdog as W

pytestmark = pytest.mark.slow

# Enough output to mark the build as started, so the (shorter) activity budget
# applies rather than the startup grace period.
STARTED = 'echo "Session Probe"; '

# Isabelle's long-running-command warning, verbatim in shape.  The elapsed
# field varies per emission; the (theory, line, command) triple does not, and
# that is what "stuck" means.
def warn(line: int = 12, cmd: str = "by", secs: str = "15.0") -> str:
    return (f'echo \'Probe: command "{cmd}" running for {secs}s '
            f'(line {line} of theory "Probe.Probe_A")\'; ')


# A sibling theory starting: the session progressing somewhere that is not the
# slow command.  Isabelle builds a session's theories in parallel, so this is
# what interleaves with the warnings above on any build bigger than a probe.
def sibling(name: str = "Probe_B") -> str:
    return f'echo "Probe: theory Probe.{name}"; '


# Isabelle's session announcements, verbatim in shape.  The verb carries the
# build graph: the heap is stored exactly when something else in the build
# depends on this session, and that flag picks the word (build_process.scala:95).
def building(name: str) -> str:
    return f'echo "Building {name} ..."; '


def running(name: str) -> str:
    return f'echo "Running {name} ..."; '


# The plan, printed before anything starts and only under `-v` (which
# `build.py` always passes).  Seeing one is what lets an empty session list
# mean "nothing was rebuilt" rather than "the output never said".
def plan(*names: str) -> str:
    return "".join(f'echo "Session Unsorted/{n}"; ' for n in names)


# A warning from a theory in some other session -- the dependency case.
def foreign_warn(session: str, theory: str, line: int = 444) -> str:
    return (f'echo \'{session}: command "by" running for 15.0s '
            f'(line {line} of theory "{session}.{theory}")\'; ')


# Longer than the watchdog's 1-second select() poll, so the timeout checks
# actually get a chance to run between emissions -- see the chatty-child test
# at the foot of this file for what happens when they do not.
QUIET = "sleep 1.2; "


# --------------------------------------------------------------- happy paths

def test_a_green_build_is_recorded_and_its_exit_code_passed_through(watchdog):
    run = watchdog("sh", "-c", STARTED + 'echo "Probe: theory Probe.Probe_A 100%"')
    assert run.code == 0, run
    rec = run.record
    assert rec["outcome"] == "ok"
    assert rec["exit_code"] == 0
    assert rec["timeout_reason"] is None
    assert rec["error_loci"] is None


def test_the_ok_line_names_the_sessions_a_green_build_went_on(watchdog):
    """Through the supervisor, so the arguments `_print_summary_ok` needs are
    the ones `supervise` actually has (#11)."""
    run = watchdog("sh", "-c", plan("Dep", "Probe") + (
        'echo "Building Dep ..."; '
        'echo "Finished Dep (0:01:58 elapsed time, 0:07:10 cpu time)"; '
        'echo "Running Probe ..."; '
        'echo "Probe: theory Probe.Probe_A 100%"; '
        'echo "Finished Probe (0:00:02 elapsed time, 0:00:02 cpu time)"; '
        'echo "0:02:09 elapsed time, 0:07:12 cpu time, factor 3.35"'))
    assert run.code == 0, run
    assert "OK  1 theories  2:09 elapsed  7:12 cpu  (built: Dep 1:58, Probe 2s)" \
        in run.out


def test_the_childs_exit_code_survives(watchdog):
    """Not normalised to 1: a caller distinguishing Isabelle's exit codes
    must still be able to."""
    assert watchdog("sh", "-c", STARTED + "exit 3").code == 3


def test_a_failure_records_its_head_and_loci(watchdog):
    run = watchdog("sh", "-c", STARTED + (
        'echo "*** Failed to finish proof:"; '
        'echo "*** At command \\"by\\" (line 9 of \\"thy/Probe_A.thy\\")"; '
        "exit 1"))
    assert run.code == 1, run
    rec = run.record
    assert rec["outcome"] == "fail"
    assert "Failed to finish proof" in rec["error_head"]
    assert rec["error_loci"] == [["thy/Probe_A.thy", "9"]]
    # A failed proof is not a budget problem, so no pointer to budget hints.
    assert W.HINTS_POINTER not in run.out, run


def test_the_budgets_in_force_are_recorded(watchdog):
    """Without them, "the proof got slower" and "the clock got tighter"
    produce identical records, and the second reads as a regression in the
    mathematics."""
    run = watchdog("sh", "-c", STARTED, WATCHDOG_TIMEOUT=7, WALL_TIMEOUT=11)
    limits = run.record["limits"]
    assert limits["activity_timeout"] == 7
    assert limits["wall_timeout"] == 11
    assert limits["startup_timeout"] == 27          # activity + 20
    assert limits["battery_factor_applied"] == 1.0


def test_the_log_name_can_be_overridden(watchdog):
    """So sequential stages do not clobber each other's output."""
    run = watchdog("sh", "-c", STARTED, LOG_NAME="stage-two.log")
    assert "Session Probe" in run.log_text("stage-two.log")
    assert run.record["log"] == "stage-two.log"


# ------------------------------------------------------------ the three kills

def test_a_silent_child_trips_the_activity_budget(watchdog):
    run = watchdog("sh", "-c", STARTED + "sleep 30",
                   WATCHDOG_TIMEOUT=2, WALL_TIMEOUT=60)
    assert run.code == 124, run
    rec = run.record
    assert rec["outcome"] == "timeout"
    assert rec["timeout_reason"] == "activity"
    assert "STUCK" in run.out


def test_startup_gets_a_longer_grace_than_the_activity_budget(watchdog):
    """Loading a heap produces no output for a while, and killing the build
    for that would make the watchdog unusable on any real session.  Until the
    first phase line the budget is activity + 20s."""
    run = watchdog("sh", "-c", 'sleep 4; echo "Session Probe"',
                   WATCHDOG_TIMEOUT=1, WALL_TIMEOUT=60)
    assert run.code == 0, run
    assert run.record["outcome"] == "ok"


def test_a_slow_but_talking_child_trips_the_wall(watchdog):
    """Activity alone cannot catch a build that is merely far too expensive:
    it is producing output the whole time."""
    run = watchdog("sh", "-c", STARTED + "while :; do sleep 1.4; echo tick; done",
                   WATCHDOG_TIMEOUT=30, WALL_TIMEOUT=4)
    assert run.code == 124, run
    assert run.record["timeout_reason"] == "wall"
    assert "TIMEOUT" in run.out
    # And points at the hints, which are written for exactly this reader.
    assert run.out.index(W.HINTS_POINTER) > run.out.index("TIMEOUT"), run


def test_three_warnings_on_one_line_is_a_loop_and_the_line_is_named(watchdog):
    """The kill worth having.

    Three consecutive warnings carrying the same (theory, line, command)
    triple mean a tactic is searching in a loop -- and unlike the other two
    kills, this one knows *where*.  The record must keep the line, because
    "the build hung" and "`by simp` at Probe_A:12 hung" are different amounts
    of help.
    """
    run = watchdog("sh", "-c", STARTED + (warn() + QUIET) * 3 + "sleep 20",
                   WATCHDOG_TIMEOUT=30, WALL_TIMEOUT=60,
                   LOOP_PROGRESS_THRESHOLD=3)
    assert run.code == 124, run
    rec = run.record
    assert rec["timeout_reason"] == "loop_progress"
    assert rec["error_loci"] == [["Probe.Probe_A", "12"]]
    assert "12" in rec["error_head"] and "by" in rec["error_head"]
    # Session-qualified, in the record and on the terminal alike: the theory
    # that hangs is not always one the operator has opened, and the qualifier
    # is what says so (github.com/ott2/isabelle-watchdog#3).
    assert "Probe.Probe_A" in rec["error_head"], rec["error_head"]
    assert 'LOOP  Probe.Probe_A: "by" looping on line 12' in run.out, run.out


def test_warnings_on_different_lines_are_progress_not_a_loop(watchdog):
    """A long build legitimately emits these -- one per slow command.  Only
    *consecutive* warnings on the same triple mean stuck, so the counter has
    to reset when the triple changes, or every slow session is a false loop."""
    body = "".join(warn(line=n) + QUIET for n in (12, 13, 14, 15))
    run = watchdog("sh", "-c", STARTED + body, WATCHDOG_TIMEOUT=30,
                   WALL_TIMEOUT=60, LOOP_PROGRESS_THRESHOLD=3)
    assert run.code == 0, run
    assert run.record["outcome"] == "ok"


def test_a_slow_command_beside_a_building_session_is_not_a_loop(watchdog):
    """The counter counts consecutive *lines*, not consecutive warnings.

    Isabelle builds a session's theories in parallel, so a merely slow command
    emits its warnings while the rest of the session visibly progresses.
    Counting only the warnings ignores everything between them and calls that
    a loop -- which killed a healthy AFP rebuild 73 seconds in, and Isabelle
    discards a session's heap image when rebuilding it, so the whole thing
    restarted from zero (github.com/ott2/isabelle-watchdog#1).

    Three warnings on one line, a threshold of three, and no kill: what
    decides it is the eleven characters of theory line in between.
    """
    body = (warn(secs="15.2") + QUIET + sibling("Probe_B") + sibling("Probe_C")
            + QUIET + warn(secs="17.2") + QUIET + sibling("Probe_D")
            + QUIET + warn(secs="19.2") + QUIET)
    run = watchdog("sh", "-c", STARTED + body, WATCHDOG_TIMEOUT=30,
                   WALL_TIMEOUT=60, LOOP_PROGRESS_THRESHOLD=3)
    assert run.code == 0, run
    assert run.record["outcome"] == "ok"
    assert "LOOP" not in run.out, run.out


def test_a_loop_is_still_caught_once_the_rest_of_the_session_quiesces(watchdog):
    """And the postponement is the whole cost -- the kill is not surrendered.

    The worry about resetting on progress is that a big parallel build would
    never trip the detector and would wait out the wall clock instead.  It
    trips it as soon as the claim becomes true: the other theories finish, the
    warnings stop being interleaved, and three of them land four seconds
    later.  Measured against a real looping `by` beside three theories
    building in parallel, that crossover was at 5.6s of a 75s capture.

    So the detector answers "is this command the only thing left happening",
    which is what a kill needs to know, rather than "has this command been
    slow three times", which it does not.
    """
    body = ((warn() + QUIET + sibling() + QUIET) * 2      # a parallel front...
            + (warn() + QUIET) * 3 + "sleep 20")          # ...that then closes
    run = watchdog("sh", "-c", STARTED + body, WATCHDOG_TIMEOUT=30,
                   WALL_TIMEOUT=60, LOOP_PROGRESS_THRESHOLD=3)
    assert run.code == 124, run
    rec = run.record
    assert rec["timeout_reason"] == "loop_progress"
    assert rec["error_loci"] == [["Probe.Probe_A", "12"]]


def test_a_wall_kill_names_the_line_without_calling_it_a_loop(watchdog):
    """The loop threshold was not reached, but a warning did land.

    Two things at once, and the second is the point.  There is no reason to
    make the operator grep for a culprit the watchdog already saw -- so the
    line is named.  But naming it is all the watchdog has earned here:
    `loop_key` is a *locus* and `loop_count` is the verdict, and the verdict
    was not reached.  Saying "looping on" anyway asserted the conclusion the
    detector had just declined to draw, and a reader acts on it -- one went
    hunting a runaway tactic in a dependency that was merely being
    re-elaborated (github.com/ott2/isabelle-watchdog#4).

    The word belongs to the loop kill above, and only to it.
    """
    run = watchdog("sh", "-c", STARTED + warn() + QUIET + "sleep 20",
                   WATCHDOG_TIMEOUT=30, WALL_TIMEOUT=4,
                   LOOP_PROGRESS_THRESHOLD=99)
    assert run.code == 124, run
    rec = run.record
    assert rec["timeout_reason"] == "wall"
    assert rec["error_loci"] == [["Probe.Probe_A", "12"]]
    assert '(last: "by" at Probe.Probe_A line 12' in run.out, run.out
    assert "loop" not in run.out.lower(), run.out


# --------------------------------------------- where the budget actually went

def test_a_timeout_inside_a_dependency_says_so_rather_than_blaming_the_theory(
        watchdog):
    """The report, end to end.

    A new session with an eight-theory workload timed out at 20s, and the
    summary named line 444 of `Multitape_Alphabet_Enlargement....` -- a
    theory in a *different* session, which Isabelle was re-elaborating from
    source because its heap was out of date.  The operator went looking for a
    looping proof in code they had never written
    (github.com/ott2/isabelle-watchdog#4).

    The budget was never theirs to spend, and nothing in the old summary said
    so.  Now the first note does, and it is derived from Isabelle's own verb
    rather than from any notion of a target the watchdog would have to be
    handed.
    """
    body = (plan("Dep", "Mine") + building("Dep")
            + foreign_warn("Dep", "Other_Peoples_Theory") + QUIET + "sleep 20")
    run = watchdog("sh", "-c", body, WATCHDOG_TIMEOUT=30, WALL_TIMEOUT=4,
                   LOOP_PROGRESS_THRESHOLD=99)
    assert run.code == 124, run
    rec = run.record
    assert rec["timeout_reason"] == "wall"
    assert "rebuilding dependency Dep" in run.out, run.out
    # And the observation survives into the corpus, not just the terminal: a
    # timeout spent on an ancestor and one spent on a proof that got harder
    # are otherwise the same record.  Same argument as `limits`/`contention`.
    assert [(s["name"], s["role"]) for s in rec["sessions"]] == [
        ("Dep", "dependency")]


def test_a_timeout_in_your_own_session_still_names_what_was_rebuilt_first(
        watchdog):
    """The other half of the same budget question.  Here the clock did reach
    your session -- so the theory named is yours and the note does not say
    otherwise -- but it arrived having already spent itself on an ancestor,
    which is still the first thing to know."""
    body = (plan("Dep", "Mine") + building("Dep") + QUIET + running("Mine")
            + foreign_warn("Mine", "Probe_A", 12) + QUIET + "sleep 20")
    run = watchdog("sh", "-c", body, WATCHDOG_TIMEOUT=30, WALL_TIMEOUT=6,
                   LOOP_PROGRESS_THRESHOLD=99)
    assert run.code == 124, run
    assert "rebuilt from source first: Dep" in run.out, run.out
    assert [(s["name"], s["role"]) for s in run.record["sessions"]] == [
        ("Dep", "dependency"), ("Mine", "target")]


def test_a_build_that_rebuilt_nothing_records_that_rather_than_silence(watchdog):
    """`[]` and `null` are different claims.  Everything loaded from heaps is
    a fact worth having -- it is the answer to 'did a rebuild eat this
    budget?' -- and it is only knowable because the plan lines were seen."""
    run = watchdog("sh", "-c", plan("Mine") + 'echo "Mine: theory Mine.T 100%"')
    assert run.code == 0, run
    assert run.record["sessions"] == []


def test_output_that_never_named_a_session_records_null_not_empty(watchdog):
    """The plan lines only appear under `-v`.  `build.py` always passes it; a
    bare `isabelle-watchdog isabelle build ...` need not, and then the honest
    record is that nothing was observed."""
    run = watchdog("sh", "-c", 'echo "Mine: theory Mine.T 100%"')
    assert run.code == 0, run
    assert run.record["sessions"] is None


# The trailing `isabelle build -b` is not run -- `sh -c SCRIPT` puts anything
# after SCRIPT in $0, $1, ... -- but it is the argv the watchdog inspects,
# which is where `-b` is read from.
_AS_A_B_BUILD = ("isabelle", "build", "-b")


def test_forcing_heaps_records_no_role_rather_than_the_wrong_one(watchdog):
    """`-b` sets `store_heap` for every session (build.scala:427 ->
    build_process.scala:1165), so Isabelle says `Building` throughout and its
    verb -- the only thing the role is derived from -- stops discriminating.

    The session the operator asked for was then filed `dependency`, which is
    the misdiagnosis #4 was about, stated in the words of its own fix.  `null`
    is what is actually known."""
    body = plan("Dep", "Mine") + building("Dep") + building("Mine")
    run = watchdog("sh", "-c", body, *_AS_A_B_BUILD)
    assert run.code == 0, run
    assert [(s["name"], s["role"]) for s in run.record["sessions"]] == [
        ("Dep", None), ("Mine", None)]


def test_forcing_heaps_still_records_which_sessions_and_when(watchdog):
    """Only the role is unknowable under `-b`.  Which sessions were elaborated
    and in what order is on the pipe either way, and it is the half a timeout
    audit needs most."""
    body = plan("Dep", "Mine") + building("Dep") + building("Mine")
    run = watchdog("sh", "-c", body, *_AS_A_B_BUILD)
    assert [s["name"] for s in run.record["sessions"]] == ["Dep", "Mine"]
    assert all(s["started_s"] is not None for s in run.record["sessions"])


def test_forcing_heaps_stops_the_summary_blaming_a_dependency(watchdog):
    """The other half, and the one a reader sees.  With every session reading
    `Building`, the note would have told an operator timing out in their own
    session that the budget went on a dependency -- naming the session they
    asked for as one they did not."""
    body = (plan("Dep", "Mine") + building("Dep") + QUIET + building("Mine")
            + foreign_warn("Mine", "Probe_A", 12) + QUIET + "sleep 20")
    run = watchdog("sh", "-c", body, *_AS_A_B_BUILD,
                   WATCHDOG_TIMEOUT=30, WALL_TIMEOUT=6,
                   LOOP_PROGRESS_THRESHOLD=99)
    assert run.code == 124, run
    assert "dependency" not in run.out, run.out
    assert "rebuilt from source first" not in run.out, run.out


# ------------------------------------------------------- reading the pipe itself

def test_a_burst_of_output_before_a_hang_is_read_in_full(watchdog):
    """Every line has to be seen, not just the first of each read.

    This was broken, and broken in the worst place.  `select()` polls the
    pipe while `readline()` read it through a buffered reader, which pulls a
    whole chunk into userspace and returns one line -- after which the pipe
    is empty, select reports not-ready, and the rest of the chunk is stranded
    until more output arrives.  A child that printed four lines and went
    quiet had exactly *one* of them logged.

    So the case it broke was precisely a burst followed by a hang: the error
    block and the progress warnings that name the stuck line arrive together,
    and everything after the first line was invisible to the log, to the
    error head, to the loci and to the loop detector.
    """
    burst = "".join(f'echo "*** At command \\"by\\" (line {n} of \\"A.thy\\")"; '
                    for n in (4, 5, 6, 7))
    run = watchdog("sh", "-c", STARTED + burst + "sleep 20",
                   WATCHDOG_TIMEOUT=30, WALL_TIMEOUT=3)
    assert run.code == 124, run
    log = run.log_text()
    assert all(f"line {n} of" in log for n in (4, 5, 6, 7)), log
    # ...and the timeout summary counts what it read.
    assert "(4 error loci)" in run.out


def test_a_child_that_never_stops_talking_is_still_measured(watchdog):
    """The wall clock has to apply to a build that is producing output.

    It did not: the budget checks lived in the branch taken when `select()`
    *timed out*, so a child emitting more than one line a second kept the
    pipe permanently ready and was never measured against the wall at all.
    `while :; do echo tick; done` ran unbounded under a 3-second budget --
    and "produces output continuously" is what a parallel Isabelle build with
    `-v` looks like.
    """
    run = watchdog("sh", "-c", STARTED + "while :; do echo tick; done",
                   WATCHDOG_TIMEOUT=60, WALL_TIMEOUT=3, timeout=90)
    assert run.code == 124, run
    assert run.record["timeout_reason"] == "wall"


def test_a_final_line_without_a_newline_is_not_dropped(watchdog):
    """`printf` with no trailing newline is how a truncated error block
    arrives, and it is still the error."""
    run = watchdog("sh", "-c", STARTED + 'printf "*** Undefined constant"; exit 1')
    assert run.record["error_head"] == "Undefined constant"


# ---------------------------------------------------------- the injected option

def test_the_progress_threshold_reaches_the_child(watchdog, stub_bin):
    """Injection is invisible until it is missing, and then it costs the
    stuck line on every hang with no error of any kind -- so check the option
    actually arrives on the command line."""
    stub_bin("isabelle", 'echo "Session Probe"; echo "ARGV: $*"')
    run = watchdog("isabelle", "build", "-d", "thy", "Probe",
                   PATH=f"{stub_bin.dir}{os.pathsep}{os.environ['PATH']}")
    assert run.code == 0, run
    assert "ARGV: build -o build_progress_threshold=15 -d thy Probe" in run.log_text()
    assert run.record["command"][:4] == ["isabelle", "build", "-o",
                                         "build_progress_threshold=15"]


# ------------------------------------------------------------------- battery

@pytest.mark.skipif(sys.platform != "darwin", reason="pmset is macOS-only")
def test_on_battery_all_three_budgets_scale(watchdog, stub_bin):
    """Scaling only the *budgets* would leave a battery-slow-but-fine command
    crossing the unscaled loop-warn threshold and being killed as a loop while
    the scaled budgets still had room.  All three move together or none do.

    Note this normalises to AC-equivalent time rather than bypassing the
    budget, so a genuine cost regression still trips.
    """
    stub_bin("pmset", "echo \"Now drawing from 'Battery Power'\"")
    run = watchdog("sh", "-c", STARTED,
                   WATCHDOG_TIMEOUT=5, WALL_TIMEOUT=10,
                   BUILD_PROGRESS_THRESHOLD=15, BATTERY_FACTOR=2.0,
                   PATH=f"{stub_bin.dir}{os.pathsep}{os.environ['PATH']}")
    assert run.code == 0, run
    rec = run.record
    assert rec["power"] == "battery"
    assert rec["limits"] == {
        "activity_timeout": 10, "wall_timeout": 20, "startup_timeout": 30,
        "loop_progress_threshold": 3, "build_progress_threshold": 30.0,
        "battery_factor_applied": 2.0, "load_factor_max": 4.0,
    }
    assert "budgets scaled x2" in run.out


@pytest.mark.skipif(sys.platform != "darwin", reason="pmset is macOS-only")
def test_on_ac_nothing_is_scaled(watchdog, stub_bin):
    stub_bin("pmset", "echo \"Now drawing from 'AC Power'\"")
    run = watchdog("sh", "-c", STARTED, WATCHDOG_TIMEOUT=5, BATTERY_FACTOR=2.0,
                   PATH=f"{stub_bin.dir}{os.pathsep}{os.environ['PATH']}")
    rec = run.record
    assert rec["power"] == "ac"
    assert rec["battery_factor"] == 1.0
    assert rec["limits"]["activity_timeout"] == 5


@pytest.mark.skipif(sys.platform != "darwin", reason="pmset is macOS-only")
def test_an_undetectable_power_state_scales_nothing(watchdog, stub_bin):
    """A failing `pmset` must read as "unknown", not as "on battery" -- a
    wrongly-doubled budget hides exactly the regression the tight wall clock
    exists to catch."""
    stub_bin("pmset", "exit 1")
    run = watchdog("sh", "-c", STARTED, WATCHDOG_TIMEOUT=5, BATTERY_FACTOR=2.0,
                   PATH=f"{stub_bin.dir}{os.pathsep}{os.environ['PATH']}")
    assert run.record["power"] == "unknown"
    assert run.record["limits"]["activity_timeout"] == 5


# ----------------------------------------------------------------- contention
#
# Battery is *assumed* from a machine state; contention is *measured* -- from
# what other processes on the machine used, since #8 (the build's own CPU
# moves with the proof, and judged the machine backwards).  These drive the
# measurement with a fake `ps`, which is the only way to hold it still: a real
# one reports whatever the machine happens to be doing while the suite runs.

CORES = W._cores() or 1


def cpu_stub(stub_bin, own_cs: int, others_cs: int = 0,
             others_for: "int | None" = None):
    """A fake `ps -Ao pid=,ppid=,time=` presenting a machine in a known state.

    The supervised child is reported at `own_cs` centiseconds of CPU for every
    second it has been alive -- a duty cycle of `own_cs / 100` -- and one
    invented process stands for all other work at `others_cs` per second of
    the child's life, for the first `others_for` seconds of it if given (the
    other job finishing) and throughout otherwise.  Every real process on the
    machine is reported as having used nothing, so the suite's own
    surroundings cannot leak into what the watchdog measures.  Any other `ps`
    invocation -- `orphaned_pids`, for one -- reaches the real `ps`.

    Pure `sh`, and that is a requirement rather than a style: this stands in
    for `ps` inside the supervisor's `select()` loop, which is the loop whose
    timing these tests are about.  A version that shelled out to `python3` to
    read a real clock cost 0.34 s per call on a Mac with a security agent in
    the exec path -- a hundred times the real thing -- and blocked the read
    loop for that long each sample, inflating the runs it was measuring.  A
    fixture must not perturb the quantity under test.

    **It reports against a clock, not a call counter**, and that is the whole
    of why these tests hold still.  Counting calls makes the presented duty
    `cs_per_call x calls-per-second`, and calls-per-second is not 1: on the
    machine above each exec costs 150-300 ms, so a nominal 1 s interval
    measured 2.3 s and every duty came out at 0.43x its nominal value -- which
    once put a nominal duty of 0.10 under STALL_DUTY and turned the build a
    test had set up into a *stalled* one.  Anchoring to the child's own elapsed
    time makes the sampler's cost change *when* samples land, not what they
    say.

    The child is found as the watchdog's child that is not this stub: the
    watchdog is this stub's parent.  `etime` is the field that answers "how
    long has this been alive", and its whole-second resolution is what is left
    of the error: both ends of a window are floored independently, so a window
    of span `t` reads within `1/t` of nominal in *either* direction -- around
    +/-40% at the 2-3 s spans these tests produce, and it does not grow with
    the machine.

    Two rules follow for adding a case.  Leave the build's own duty a factor of
    two clear of STALL_DUTY (0.05) on whichever side it must stay; and assert
    an exact `load_factor_applied` only where `min(cap, 1/(1-others/N))`
    saturates -- other work at 1.5x the core count does, even at -40% -- since
    an unsaturated factor inherits the residue and can only be given a band.
    """
    until = others_for if others_for is not None else 10 ** 9
    stub_bin("ps", f"""
PS=/bin/ps
[ -x "$PS" ] || PS=/usr/bin/ps
[ "$*" = "-Ao pid=,ppid=,time=" ] || exec $PS "$@"
cs() {{ printf '%d:%02d.%02d' $(($1 / 6000)) $(($1 / 100 % 60)) $(($1 % 100)); }}
secs_of() {{
    et=${{1#*-}}; s=0; old=$IFS; IFS=:
    for f in $et; do f=${{f#0}}; s=$((s * 60 + ${{f:-0}})); done
    IFS=$old; echo $s
}}
child_secs=0
$PS -Ao pid=,ppid=,etime= | {{
    while read pid ppid et; do
        if [ "$ppid" = "$PPID" ] && [ "$pid" != "$$" ]; then
            child_secs=$(secs_of "$et")
            echo "$pid $ppid $(cs $((child_secs * {own_cs})))"
        else
            echo "$pid $ppid 0:00.00"
        fi
    done
    busy=$child_secs; [ "$busy" -gt {until} ] && busy={until}
    echo "999999 1 $(cs $((busy * {others_cs})))"
}}
""")


def with_stub(stub_bin, **env):
    env["PATH"] = f"{stub_bin.dir}{os.pathsep}{os.environ['PATH']}"
    env.setdefault("CPU_SAMPLE_INTERVAL", 1.0)
    return env


# Other work at one and a half machines' worth: `1/(1 - others/N)` passes any
# cap there even at the stub's -40%, so the factor is exactly the cap.
SWAMPED = int(150 * CORES)


def test_a_build_sharing_the_machine_is_given_back_what_others_took(
        watchdog, stub_bin):
    """#8 itself: a parallel build at three cores' worth -- above the old
    one-core threshold, so the old rule owed it nothing -- on a machine other
    work has taken.  Unextended, a 3 s budget kills it at 3 s."""
    cpu_stub(stub_bin, 300, SWAMPED)
    run = watchdog("sh", "-c", STARTED + "sleep 5", WATCHDOG_TIMEOUT=30,
                   **with_stub(stub_bin, WALL_TIMEOUT=3, LOAD_FACTOR_MAX=4.0))
    assert run.code == 0, run                    # 3s charged at 1/4 > 5s wall
    c = run.record["contention"]
    assert c["verdict"] == "running"
    assert c["load_factor_applied"] == 4.0, c
    assert c["cores"] == CORES
    assert c["others_cpu_s"] > 0
    # What the budget was measured against, and the reason it lived.
    assert c["wall_charged_s"] < 3 < run.record["elapsed_s"], c


def test_a_build_alone_on_the_machine_still_trips_its_budget(watchdog, stub_bin):
    """The cost-regression signal.  A proof that got dearer burns more of its
    *own* CPU, which no longer moves the budget at all -- so however hard this
    build works, with nobody else on the machine it is killed on time."""
    cpu_stub(stub_bin, 300)                      # three cores, no other work
    run = watchdog("sh", "-c", STARTED + "sleep 20", WATCHDOG_TIMEOUT=30,
                   **with_stub(stub_bin, WALL_TIMEOUT=3, LOAD_FACTOR_MAX=4.0))
    assert run.code == 124, run
    rec = run.record
    assert rec["timeout_reason"] == "wall"
    assert rec["contention"]["verdict"] == "running"
    assert rec["contention"]["load_factor_applied"] == 1.0


def test_time_given_back_is_not_taken_away_when_the_machine_frees_up(
        watchdog, stub_bin):
    """The budget is charged, not multiplied.

    Other work holds the machine for the build's first six seconds and then
    stops.  Multiplying the whole budget by the *current* factor withdrew the
    extension as soon as the window emptied -- a 6 s budget against ~7 s of
    wall clock, killed the moment the other job finished.  Charged, those six
    seconds cost about a quarter of their length, and the build finishes.
    """
    cpu_stub(stub_bin, 300, SWAMPED, others_for=6)
    run = watchdog("sh", "-c", STARTED + "sleep 9", WATCHDOG_TIMEOUT=30,
                   **with_stub(stub_bin, WALL_TIMEOUT=6, LOAD_FACTOR_MAX=4.0))
    assert run.code == 0, run
    c = run.record["contention"]
    # Free at the end, and it lived anyway: the extension was kept.
    assert c["load_factor_applied"] < 4.0, c
    assert c["wall_charged_s"] < 6 < run.record["elapsed_s"], c


def test_a_stalled_tree_earns_no_extension(watchdog, stub_bin):
    """A build using no CPU is not being slowed, it is not working -- and a
    busy machine does not change that.  Extending it would hand a deadlock
    four times its deadline.

    It also sharpens the diagnosis: "no output" alone could be a build working
    quietly, and "no output and no CPU" could not.
    """
    cpu_stub(stub_bin, 0, SWAMPED)               # hung, on a swamped machine
    run = watchdog("sh", "-c", STARTED + "sleep 20", WATCHDOG_TIMEOUT=30,
                   **with_stub(stub_bin, WALL_TIMEOUT=3, LOAD_FACTOR_MAX=4.0))
    assert run.code == 124, run
    c = run.record["contention"]
    assert c["verdict"] == "stalled"
    assert c["load_factor_applied"] == 1.0
    # Scoped to the window it was measured over, and carrying the cumulative
    # figure beside it, because the unscoped version claimed more than the
    # measurement supports and was caught contradicting the record (#6).
    assert "no CPU in the last" in run.out, run
    assert "possibly a hang" in run.out, run


def test_the_cap_bounds_what_contention_can_buy(watchdog, stub_bin):
    """A budget that stretches without limit is not a budget."""
    cpu_stub(stub_bin, 300, SWAMPED)
    run = watchdog("sh", "-c", STARTED + "sleep 20", WATCHDOG_TIMEOUT=30,
                   **with_stub(stub_bin, WALL_TIMEOUT=3, LOAD_FACTOR_MAX=2.0))
    assert run.code == 124, run                  # charged at 1/2: ~6s, not 12s
    c = run.record["contention"]
    assert c["load_factor_applied"] == 2.0, c
    # And the kill says what moved the budget, in CPU-seconds rather than as
    # a share of a machine whose cores are not all alike.
    assert "other work used" in run.out, run


def test_the_measurement_can_be_switched_off(watchdog, stub_bin):
    """LOAD_FACTOR_MAX=1.0 skips the sampling entirely, `ps` calls included --
    the setting to reach for on a machine where this misbehaves."""
    cpu_stub(stub_bin, 300, SWAMPED)
    run = watchdog("sh", "-c", STARTED + "sleep 20", WATCHDOG_TIMEOUT=30,
                   **with_stub(stub_bin, WALL_TIMEOUT=3, LOAD_FACTOR_MAX=1.0))
    assert run.code == 124, run                  # killed on the nose
    c = run.record["contention"]
    assert c["verdict"] == "unknown" and c["cpu_time_s"] is None
    assert c["others_cpu_s"] is None


def test_an_unreadable_machine_changes_nothing(watchdog, stub_bin):
    """No `ps`, a platform without one.  Unmeasured contention has to behave
    exactly as it did before any of this existed, or a portability gap
    becomes a behaviour change."""
    stub_bin("ps", "exit 1")
    run = watchdog("sh", "-c", STARTED + "sleep 20", WATCHDOG_TIMEOUT=30,
                   **with_stub(stub_bin, WALL_TIMEOUT=3, LOAD_FACTOR_MAX=4.0))
    assert run.code == 124, run
    assert run.record["contention"]["verdict"] == "unknown"


def test_the_observations_are_recorded_not_just_the_factor(watchdog, stub_bin):
    """A record keeping only the applied factor could never answer "was that
    timeout a hard proof or a busy laptop" once the policy above it changed --
    and the policy just did.  Both sides of the machine are kept.

    Bands, because this is about the fields being *stored*, and the stub
    carries its whole-second residue in both directions (see `cpu_stub`).
    The arithmetic is settled by the pure tests.
    """
    cpu_stub(stub_bin, 50, int(50 * CORES))       # half a core; half a machine
    run = watchdog("sh", "-c", STARTED + "sleep 4", WATCHDOG_TIMEOUT=30,
                   **with_stub(stub_bin, WALL_TIMEOUT=6, LOAD_FACTOR_MAX=4.0))
    c = run.record["contention"]
    assert 0.25 <= c["duty_cycle"] <= 0.75
    assert 0.25 * CORES <= c["others_duty"] <= 0.75 * CORES
    assert c["cpu_time_s"] > 0 and c["others_cpu_s"] > 0
    assert c["cores"] == CORES
    assert c["verdict"] == "running"
    assert run.record["limits"]["load_factor_max"] == 4.0


def test_a_run_too_short_to_sample_claims_no_cpu_time(watchdog, stub_bin):
    """The pair has to be consistent, because a reader will trust the number.

    One sample is taken at spawn, as the baseline the first duty cycle is
    measured against.  It says what the tree had used a millisecond into the
    run -- nothing about the run.  Reporting it as `cpu_time_s` gave a 3.4 s
    build `0.02` beside a correctly-null `duty_cycle`: two fields describing
    the same run, one of which could not be true.  Null is the honest answer
    when nothing was measured, and it is the one `duty_cycle` already gives.
    """
    cpu_stub(stub_bin, 50, SWAMPED)
    # Sampling every 30 s, so only the spawn baseline is ever taken.
    run = watchdog("sh", "-c", STARTED + "sleep 1", WATCHDOG_TIMEOUT=30,
                   **with_stub(stub_bin, WALL_TIMEOUT=10, LOAD_FACTOR_MAX=4.0,
                               CPU_SAMPLE_INTERVAL=30.0))
    assert run.code == 0, run
    c = run.record["contention"]
    assert c["duty_cycle"] is None and c["others_duty"] is None
    assert c["cpu_time_s"] is None, "the spawn baseline reached the record"
    assert c["others_cpu_s"] is None
    assert c["verdict"] == "unknown"


# --------------------------------------------------------- the blast radius
#
# `kill_tree` used to end with `pkill -TERM -f poly`, a safety net for orphaned
# Poly/ML that also signalled every process on the machine matching that
# string.  One machine hosting several Isabelle projects is the ordinary case,
# and a profiling run of this suite killed three builds of another project
# mid-proof.  The net is now the child's process group, which reaches orphans
# without reaching anyone else.

def test_an_unrelated_process_named_poly_is_left_alone(watchdog):
    """The regression test for real damage, not a hypothetical.

    The decoy is a plain `sleep` whose *command line* contains "poly", which is
    all `pkill -f` ever matched on -- so it stands in for a stranger's
    `isabelle build` without needing Isabelle, or a stranger.
    """
    decoy = subprocess.Popen(["/bin/sh", "-c", ": poly decoy; exec sleep 30"])
    try:
        run = watchdog("sh", "-c", STARTED + "sleep 20",
                       WALL_TIMEOUT=3, WATCHDOG_TIMEOUT=30)
        assert run.code == 124, run          # the tree really was killed
        time.sleep(0.5)
        assert decoy.poll() is None, "an unrelated process was signalled"
    finally:
        decoy.kill()
        decoy.wait()


def test_a_child_in_its_own_session_is_still_reaped(watchdog):
    """What 0.6.1 leaked, and what Isabelle actually does.

    `contrib/bash_process-*/bash_process.c` opens *"Bash process with separate
    process group id"* and calls `setsid()` on every bash process Isabelle
    starts -- so its Poly/ML is never in our process group at all.  Killing the
    group *instead of* walking the descendants therefore reaped the wrapper and
    left a looping ML burning a core five minutes after the build was killed.

    Parentage is what still binds it, through the JVM, so the walk finds what
    the group cannot.  The two nets are not ordered by strength; this test and
    `test_an_orphan_is_still_reaped` are the two halves.
    """
    marker = "setsid-probe-marker"
    escape = (f'{sys.executable} -c "import os, time' '\n'
              'os.setsid()' '\n'
              f'time.sleep(37)  # {marker}" & ')
    run = watchdog("sh", "-c", STARTED + escape + "sleep 20",
                   WALL_TIMEOUT=3, WATCHDOG_TIMEOUT=30)
    assert run.code == 124, run
    time.sleep(1.0)
    left = subprocess.run(["pgrep", "-f", marker], capture_output=True, text=True)
    assert not left.stdout.strip(), f"a setsid'd child survived: {left.stdout!r}"


def test_an_orphan_in_its_own_session_is_swept_by_working_directory(watchdog,
                                                                    tmp_path):
    """The case *neither* net reaches, and the one that leaks under
    automation: Isabelle's ML outliving a JVM that died first, so it is both
    outside our process group (`setsid`) and outside our tree (no parent).

    `pkill -TERM -f poly` covered this by asking what a process is *called*,
    which is true of every Isabelle build on the machine.  `orphans_under`
    asks where it is *working*, which is true of ours and false of theirs.

    The probe calls `setsid` and lets its parent exit, which is exactly that
    shape, and runs with cwd inside the tree the watchdog was launched from.
    """
    marker = "sweep-probe-marker"
    escape = (f'{sys.executable} -c "import os, time' '\n'
              'os.setsid()' '\n'
              f'time.sleep(37)  # {marker}" & ')
    # The inner `sh` exits at once, orphaning the setsid'd probe.
    run = watchdog("sh", "-c", STARTED + f'sh -c \'{escape}\'; sleep 20',
                   WALL_TIMEOUT=3, WATCHDOG_TIMEOUT=30)
    assert run.code == 124, run
    time.sleep(1.5)
    left = subprocess.run(["pgrep", "-f", marker], capture_output=True, text=True)
    stragglers = left.stdout.split()
    for p in stragglers:                     # never leave one behind on failure
        subprocess.run(["kill", "-9", p], capture_output=True)
    assert not stragglers, f"an orphan outside our group survived: {stragglers}"


def test_the_sweep_ignores_orphans_that_predate_the_build():
    """The filter that keeps this from becoming `pkill` by another route.

    A machine has hundreds of orphans -- 273 on an idle desktop here, mostly
    XPC services -- so "orphaned" is not a filter at all.  An operator running
    from `$HOME` would sweep every one of them under their home directory
    without the spawn-time baseline, which is the same blast radius as the
    pattern this replaces, reached from the other direction.
    """
    before = W.orphaned_pids()
    # Everything currently parentless is excluded, so nothing can be swept.
    assert W.orphans_under(Path("/"), before) == []
    # And the sweep never reaches for this process or the one that ran it.
    assert os.getpid() not in W.orphans_under(Path("/"), set())
    assert os.getppid() not in W.orphans_under(Path("/"), set())


def test_a_working_directory_outside_the_root_is_not_ours(tmp_path):
    """Where the operator is standing is the whole discriminator: another
    project's build is orphaned in exactly the same way and must survive."""
    elsewhere = tmp_path / "someone-else"
    elsewhere.mkdir()
    probe = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(20)"],
                             cwd=elsewhere, start_new_session=True)
    try:
        # Claimed by a root that does not contain it, even with no baseline.
        assert probe.pid not in W.orphans_under(tmp_path / "ours", set())
        assert probe.poll() is None
    finally:
        probe.kill()
        probe.wait()


def test_an_orphan_is_still_reaped(watchdog):
    """What the pattern match was *for*, kept without it.

    The inner `sh` exits immediately, so its `sleep` is reparented to init and
    `get_descendants` -- which walks `pgrep -P`, i.e. parentage -- can no
    longer see it.  It stays in the process group the supervised child leads,
    because orphaning changes a parent and not a group, and that is the whole
    of why killing by group is a strict improvement.
    """
    marker = "orphan-probe-marker"
    run = watchdog("sh", "-c",
                   STARTED + f'sh -c "exec sleep 37 #{marker}" & sleep 20',
                   WALL_TIMEOUT=3, WATCHDOG_TIMEOUT=30)
    assert run.code == 124, run
    time.sleep(1.0)
    left = subprocess.run(["pgrep", "-f", marker], capture_output=True, text=True)
    assert not left.stdout.strip(), f"orphan survived: {left.stdout!r}"


def test_only_a_group_leader_may_be_signalled_by_group():
    """The guard that keeps a bug here from being catastrophic rather than
    merely wrong.

    `os.killpg` on a pid that is *not* a group leader signals whatever group
    it is in -- for an ordinarily-spawned child, ours: the watchdog, and the
    shell that ran it.  So `signal_group` establishes the precondition and
    refuses otherwise, and `kill_tree` falls back to the per-pid walk.
    """
    leader = subprocess.Popen(["sleep", "30"], start_new_session=True)
    ordinary = subprocess.Popen(["sleep", "30"])
    try:
        assert W.leads_own_group(leader.pid)
        assert not W.leads_own_group(ordinary.pid), "shares this test's group"
        # The refusal is the point: no signal is sent at all.
        assert W.signal_group(ordinary.pid, signal.SIGTERM) is False
        time.sleep(0.3)
        assert ordinary.poll() is None
        # And the leader's group really is signallable.
        assert W.signal_group(leader.pid, signal.SIGTERM) is True
    finally:
        for p in (leader, ordinary):
            p.kill()
            p.wait()


def test_a_pid_that_has_gone_is_not_an_error():
    """`kill_tree` races the tree exiting on its own -- a build that finished
    between the budget check and the kill.  Reported as "nothing to signal",
    not raised, and above all not retried against a recycled pid."""
    gone = subprocess.Popen(["true"], start_new_session=True)
    gone.wait()
    assert W.signal_group(gone.pid, signal.SIGTERM) is False


def test_a_worker_that_exits_cannot_take_its_cpu_back():
    """The defect behind #6, against a real tree and a real `ps`.

    `ps` reports the processes alive *now*, so summing the tree gives a total
    that falls when a child exits -- and Isabelle finishing a session's `poly`
    worker is exactly that, several times a build.  The duty cycle
    differentiates that total, so the fall arrived as a negative delta, was
    clamped to zero, and was published as `stalled`: "used no CPU" beside a
    recorded 35.88 CPU-seconds.

    No stub here, deliberately.  The bug lives in what the real `ps` does
    across a real process exiting, which is the one thing a fake `ps` holding a
    duty cycle still cannot reproduce -- and did not.

    The worker is killed at a moment this test chooses rather than left to
    exit on its own, and that is not tidiness.  Written the other way -- two
    spinners, one short, sampled on a timer -- whether the departure is even
    visible is a race between the worker's lifetime and `pgrep`'s cost: each
    sample pays several execs at 150-300 ms here, which stretched the interval
    to ~2.5 s, and over 2.5 s the *surviving* burner earned more than the
    departing one took away.  The live sum rose across a real departure and the
    run proved nothing.  Same lesson as `cpu_stub`: a fixture must not let the
    machine's exec latency decide what it measures.

    The `live` assertion is load-bearing for that reason.  Without it this
    passes on a run that never exercised its own subject, and a test that can
    be silently satisfied reads as passing forever.  So: prove the live sum
    fell, *then* claim the accounted total did not.
    """
    # `sys.executable` rather than `python3`: this must not depend on what a
    # PATH lookup finds.  A pure-shell spinner would fork a clock per
    # iteration and spend its life in the exec rather than on the CPU.
    burn = (f'{sys.executable} -c "import time' '\n'
            't = time.monotonic()' '\n'
            'while time.monotonic() - t < 30: pass"')
    proc = subprocess.Popen(
        ["/bin/sh", "-c", f"burn() {{ {burn}; }}; burn & burn & wait"])
    seen: dict[int, float] = {}
    doomed: list[int] = []
    try:
        time.sleep(3.0)                     # let both accrue real CPU
        t0 = time.monotonic()
        before = W.tree_cpu_by_pid(proc.pid)
        assert before is not None
        c0 = W.accumulate_tree_cpu(seen, before)

        # The workers, not the `sh` holding them: the parent is asleep in
        # `wait` and has used essentially nothing.
        workers = sorted(p for p, cpu in before.items() if cpu > 0.5)
        assert len(workers) == 2, before
        doomed = workers[:1]
        os.kill(doomed[0], signal.SIGKILL)
        time.sleep(0.5)                     # short, so the survivor earns little

        t1 = time.monotonic()
        after = W.tree_cpu_by_pid(proc.pid)
        assert after is not None
        c1 = W.accumulate_tree_cpu(seen, after)
    finally:
        for p in W.get_descendants(proc.pid):
            try:
                os.kill(p, signal.SIGKILL)
            except ProcessLookupError:
                pass
        proc.kill()
        proc.wait()

    # The defect, reproduced: summing the live tree loses the dead worker's
    # seconds, so the quantity the duty cycle differentiates went backwards.
    assert sum(after.values()) < sum(before.values()), (before, after)
    # The fix: those seconds were really spent, so they stay counted.
    assert c1 >= c0, (c0, c1)
    # And what the policy sees is a build doing a core's worth of work, which
    # is what the survivor was doing throughout -- not `stalled`.
    duty = W.duty_cycle([(t0, c0), (t1, c1)], min_span=0.1)
    assert duty is not None and W.contention(duty, 0.0, 8, 4.0)[0] != "stalled", duty


# --------------------------------------------------- capture never costs a build

def test_a_recorder_that_cannot_run_does_not_change_the_exit_code(
        watchdog, tmp_path, logs):
    """Run from somewhere that is not a git repository, so the recorder
    cannot do its job at all.

    The build must still report its own result.  This is the contract the
    whole `guard` module exists for, and the one property of this package
    that a refactor must never quietly lose: instrumentation is allowed to
    fail, and a failure in it is not allowed to be mistaken for a failure of
    the build.

    It asserted `build-record: skipped` and now asserts the precondition
    message, because this case stopped being a breakage: "there is no
    repository here" is something the operator can act on, so it says what
    and how rather than quoting a `CalledProcessError`.  The contract under
    test is unchanged -- exit 7 is still exit 7.
    """
    outside = tmp_path / "not-a-repo"
    outside.mkdir()
    run = watchdog("sh", "-c", STARTED + "exit 7", cwd=outside)
    assert run.code == 7, run
    assert run.records == []                       # nothing captured...
    assert "build-record: NOT recorded" in run.out          # ...and it says so
    assert "is not a git repository" in run.out             # ...and why
    assert "git init" in run.out                            # ...and what to do


# ------------------------------------------------------- where the records land

def test_the_watchdog_finds_the_project_corpus_unaided(watchdog, repo):
    """The 43sp incident, end to end and through both writers.

    With `WATCHDOG_LOG_DIR` unset -- a build run outside the Makefile that
    owns it -- the watchdog and the recorder each have to decide where the
    records go, and they used to decide by falling back to a built-in default
    rather than by looking.  In a project whose corpus is the *other* known
    layout that mints a second one: new instance id, empty history, and every
    record in it perfectly valid, so nothing downstream reports a problem.
    """
    (repo.root / "results/isabelle-logs").mkdir(parents=True)
    (repo.root / "results/isabelle-logs/builds.jsonl").write_text("")
    run = watchdog("sh", "-c", 'echo "Session Probe"', WATCHDOG_LOG_DIR=None)
    assert run.code == 0, run

    corpus = repo.root / "results/isabelle-logs/builds.jsonl"
    assert corpus.read_text().strip(), f"nothing was appended.\n{run}"
    # Not merely "the right one won" -- the wrong one must not come into
    # existence, because a stray empty corpus is what a later reader trips on.
    assert not (repo.root / "t/logs/builds.jsonl").exists()


def test_the_watchdog_log_lands_in_the_project_not_the_install(watchdog, repo):
    """`last-build.log` was placed relative to `__file__`.

    That named the project only while this script lived inside it; installed,
    it names site-packages.  The recorder's copy of the bug was fixed during
    consolidation and this one was missed -- it misplaces a log file rather
    than a payload, so nothing errors and no record ever looks wrong.
    """
    run = watchdog("sh", "-c", 'echo "Session Probe"', WATCHDOG_LOG_DIR=None)
    assert run.code == 0, run
    assert (repo.root / "t/logs/last-build.log").exists(), run


def test_creating_a_corpus_says_so(watchdog, repo):
    """The floor under the two tiers above.

    Resolution can only see layouts it knows and markers that were committed,
    so a project keeping its records somewhere else entirely still gets a
    fresh corpus minted.  One line naming the file is what turns that from
    silent into obvious -- "creating" where the operator expected "appending"
    is the whole of the bug.
    """
    first = watchdog("sh", "-c", 'echo "Session Probe"', WATCHDOG_LOG_DIR=None)
    assert "creating a new corpus" in first.out, first
    # Once per corpus, not once per build: a line every time would be noise,
    # and noise is not read.
    second = watchdog("sh", "-c", 'echo "Session Probe"', WATCHDOG_LOG_DIR=None)
    assert "creating a new corpus" not in second.out, second


# ------------------------------------------------------ capture, and turning it off

def test_capture_can_be_turned_off_without_losing_supervision(watchdog, logs):
    """The supervision is useful on its own -- killing a looping tactic and
    naming its line needs no dataset -- so a project that wants only that must
    be able to say so, rather than accumulating records it will never read."""
    run = watchdog("--no-record", "sh", "-c", STARTED + "exit 3")
    assert run.code == 3, run                       # ...it still supervised
    assert run.records == []                        # ...and recorded nothing
    assert (logs / "last-build.log").exists(), run  # ...but still logged


@pytest.mark.parametrize("off", ["0", "no", "false", "off"])
def test_the_environment_turns_capture_off_too(watchdog, off):
    """A flag suits one call; the variable suits a Makefile, which is how a
    project that never wants capture would express it."""
    run = watchdog("sh", "-c", 'echo "Session Probe"', BUILD_RECORD=off)
    assert run.code == 0, run
    assert run.records == []


def test_the_flag_beats_the_environment(watchdog):
    """Said on the command line, about this one call."""
    run = watchdog("--record", "sh", "-c", 'echo "Session Probe"',
                   BUILD_RECORD="0")
    assert run.records, run


def test_a_meaningless_setting_stops_before_the_build(watchdog, logs):
    run = watchdog("sh", "-c", 'echo "Session Probe"', BUILD_RECORD="fasle")
    assert run.code == 2, run
    assert "neither on nor off" in run.out
    assert not (logs / "last-build.log").exists()   # the build never started


def test_capture_off_does_not_resolve_a_corpus_at_all(watchdog, repo):
    """Two corpora make a *recording* writer refuse, because guessing would
    split a dataset.  With nothing being written there is no dataset to
    protect, and refusing to start a build over it would be the tail wagging
    the dog."""
    for layout in ("t/logs", "results/isabelle-logs"):
        (repo.root / layout).mkdir(parents=True)
        (repo.root / layout / "builds.jsonl").write_text("")
    run = watchdog("--no-record", "sh", "-c", 'echo "Session Probe"',
                   WATCHDOG_LOG_DIR=None)
    assert run.code == 0, run


# --------------------------------------------------------- the wrapper's own flags

def test_asking_for_help_does_not_run_help(watchdog):
    """`--help` was taken as the command to supervise: the one entry point
    named after the package, and asking it for help ran it."""
    run = watchdog("--help")
    assert run.code == 0, run
    assert "isabelle-watchdog" in run.out
    # The two things a project adopting this has to know are the marker and
    # the switch, so both have to be in the text it is pointed at.
    assert ".isabelle-watchdog" in run.out and "--no-record" in run.out


def test_only_leading_flags_belong_to_the_wrapper(watchdog, logs):
    """`env`, `nice` and `timeout` all draw the line here, and so must this:
    a flag after the command is the command's, or this wrapper silently eats
    options meant for `isabelle build`."""
    run = watchdog("sh", "-c", 'echo "got: $1"', "sh", "--no-record")
    assert run.code == 0, run
    assert "got: --no-record" in run.log_text()     # passed through, not eaten
    assert run.records, run                         # ...so capture stayed on


def test_a_double_dash_ends_the_wrappers_flags(watchdog):
    run = watchdog("--", "sh", "-c", 'echo "Session Probe"')
    assert run.code == 0, run
    assert run.records, run


def test_the_version_is_this_packages_not_the_wrappers_stdbufs(watchdog):
    """`--version` used to reach `stdbuf`, which the command is wrapped in, so
    it answered confidently with the wrong program's version."""
    for flag in ("-V", "--version"):
        run = watchdog(flag)
        assert run.code == 0, run
        assert "isabelle-watchdog" in run.out
        assert "stdbuf" not in run.out


def test_an_unknown_flag_does_not_become_the_command(watchdog, logs):
    """The bug behind the missing `--version`, and much the worse half.

    An unrecognised leading `-word` fell through to the child, so
    `isabelle-watchdog -V` supervised a program named `-V`: it resolved a log
    directory, **created a corpus**, and recorded the failure as an attempt.
    This project's own note on that failure class is that appending to the
    wrong file is loud while creating one is silent and looks exactly like a
    first build -- and a mistyped flag was enough to do it.

    So: an error, before anything runs, naming `--` for the case where a
    program really is called that.
    """
    run = watchdog("-Q", "sh", "-c", "true")
    assert run.code == 2, run
    assert "unrecognised option" in run.out and "'-Q'" in run.out
    assert "--" in run.out                         # says how to mean it
    assert not run.records, "a usage error minted a corpus"
    assert not (logs / "builds.jsonl").exists()
