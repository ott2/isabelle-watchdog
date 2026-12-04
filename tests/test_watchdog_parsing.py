"""What the watchdog reads out of Isabelle's output, and what it prints back.

Everything here is a pure function over text.  That is worth saying, because
it is why they can be tested at all: the supervision loop's judgements are
*derived* from these, so a corpus full of missing error loci and a build that
hangs without naming a line are both, ultimately, a regex not matching a
string.

`test_isabelle_integration.py` checks the other half -- whether Isabelle still
emits the strings these assume.  Neither test replaces the other.
"""
from __future__ import annotations

import pytest

from isabelle_watchdog import watchdog as W


# ------------------------------------------------ the injected progress threshold

def test_the_threshold_lands_immediately_after_build():
    """Right after the subcommand, so a later `--` or a session name cannot
    swallow it."""
    got = W.inject_progress_threshold(["isabelle", "build", "-d", "t", "S"], 15)
    assert got == ["isabelle", "build", "-o", "build_progress_threshold=15",
                   "-d", "t", "S"]


def test_an_absolute_launcher_is_still_recognised():
    """`isabelle` is often reached by full path (`~/.local/bin/isabelle`), and
    matching the whole argv[0] against the literal string would silently skip
    injection there -- costing the stuck line on every hang, with no error."""
    got = W.inject_progress_threshold(["/Applications/Isabelle.app/bin/isabelle",
                                       "build", "S"], 15)
    assert got[2:4] == ["-o", "build_progress_threshold=15"]


@pytest.mark.parametrize("argv", [
    ["isabelle", "console"],                      # not a build
    ["sh", "-c", "echo hi"],                      # not isabelle
    ["isabelle"],                                 # nothing to inject into
    [],
])
def test_anything_that_is_not_an_isabelle_build_is_left_alone(argv):
    assert W.inject_progress_threshold(argv, 15) == argv


@pytest.mark.parametrize("value,want", [
    (15, "15"), (15.0, "15"), (30.0, "30"), (22.5, "22.5"),
])
def test_the_threshold_is_formatted_without_a_stray_decimal(value, want):
    """`%g`, because battery scaling makes this a float.  Isabelle takes
    `build_progress_threshold=30.0` too, but the value is echoed into the log
    header and read back by a human comparing it with the constant."""
    got = W.inject_progress_threshold(["isabelle", "build", "S"], value)
    assert got[3] == f"build_progress_threshold={want}"


# ------------------------------------------------------------------ error loci

AT_COMMAND = ('*** At command "by" (line 1441 of '
              '"~/projects/ndtht/t/ar/AlphabetReduction.thy")')
AT_LEMMA = ('*** At command "lemma" (line 41 of '
            '"~/projects/ndtht/t/ae/Wrap_Convention.thy")')


def test_loci_are_deduped_and_keep_first_appearance_order():
    """The parallel checker elaborates every reachable obligation, so one
    failed build reports the same locus repeatedly and several distinct ones
    -- and the FAIL summary shows only the first error block."""
    loci = W._error_loci([AT_COMMAND, "*** something", AT_LEMMA, AT_COMMAND])
    assert loci == [("~/projects/ndtht/t/ar/AlphabetReduction.thy", "1441"),
                    ("~/projects/ndtht/t/ae/Wrap_Convention.thy", "41")]


def test_the_theory_path_is_kept_whole():
    """Shortening here was fine while the only consumer was a terminal and
    wrong once the loci went into the record: the `t/<session>/` prefix is
    exactly what attribution reads, and 11 base names have lived in more than
    one session directory."""
    (path, _), = W._error_loci([AT_COMMAND])
    assert path.endswith("t/ar/AlphabetReduction.thy")


def test_output_with_no_markers_yields_no_loci():
    assert W._error_loci(["*** Failed to finish proof:", "*** goal (1 subgoal):"]) == []
    assert W._count_error_loci([]) == 0


# ------------------------------------------------------------------ error head

def test_the_head_keeps_the_first_two_error_lines():
    head = W._first_error(["Session Probe", "*** Undefined constant: \"foo\"",
                           "*** At command \"lemma\" (line 4)", "*** third"])
    assert head == 'Undefined constant: "foo" | At command "lemma" (line 4)'


def test_blank_error_lines_do_not_count():
    """`***` on its own is padding in Isabelle's output; letting it fill one
    of the two slots would spend half the head on nothing."""
    assert W._first_error(["*** ", "***", "*** real one"]) == "real one"


def test_a_clean_build_has_no_head():
    assert W._first_error(["Session Probe", "Finished Probe"]) == ""


# --------------------------------------------------------------- session names

@pytest.mark.parametrize("argv,want", [
    (["isabelle", "build", "-d", "t", "-o", "x=1", "-v", "S1", "S2"], ["S1", "S2"]),
    (["isabelle", "build", "S"], ["S"]),
    (["isabelle", "build", "-j", "4"], []),
    (["isabelle", "console"], []),                # no `build` at all
    # `-R` and `-N` are boolean.  The hand-written table this replaced filed
    # them as value-taking, so `-R` swallowed whatever came next and the real
    # session name was never reached.
    (["isabelle", "build", "-R", "-d", "t", "S"], ["S"]),
    (["isabelle", "build", "-N", "S"], ["S"]),
    # A value option may carry its value attached (getopts.scala:60).
    (["isabelle", "build", "-dt", "S"], ["S"]),
])
def test_session_names_skip_flags_and_their_values(argv, want):
    """These names drive `isabelle build_log -H Error`, which is the
    authoritative error source -- the console stream elides long messages.
    Mistaking `4` for a session name would query a session that does not
    exist and silently fall back to the elided text."""
    assert W._session_names(argv) == want


# ------------------------------------------------------- were heaps forced?

@pytest.mark.parametrize("argv,want", [
    (["isabelle", "build", "-d", "t", "-v", "S"], False),
    (["isabelle", "build", "-d", "t", "-v", "-b", "S"], True),
    # getopts.scala:56 -- a boolean option bundles, so `-b` need not be its
    # own token.  `"-b" in argv` misses both of these.
    (["isabelle", "build", "-bv", "S"], True),
    (["isabelle", "build", "-vb", "S"], True),
    # ...and getopts.scala:60 -- a value option's value may be attached, so a
    # `b` inside a token is not a flag.  `-dbase` is `-d base`.
    (["isabelle", "build", "-dbase", "S"], False),
    (["isabelle", "build", "-o", "build_progress_threshold=15", "S"], False),
    # Option processing stops at the first non-option token
    # (getopts.scala's fallthrough), so this `-b` sets nothing.
    (["isabelle", "build", "S", "-b"], False),
    (["isabelle", "build", "--", "-b"], False),
])
def test_whether_isabelle_will_store_every_heap(argv, want):
    """`-b` decides whether the `sessions` field's roles mean anything, so
    unlike the session names above -- which only enrich an error message --
    getting this wrong writes a false claim into a record."""
    assert W.stores_all_heaps(argv) is want


# ------------------------------------------------------------- the loop warning

def test_the_loop_warning_parses_into_a_triple():
    """The one line that names the stuck command.  Its elapsed field changes
    on every emission and the triple does not, which is what makes
    'consecutive matches' mean 'stuck' rather than 'still working'."""
    m = W.LOOP_RE.match('Probe: command "by" running for 25.674s '
                        '(line 1488 of theory "Probe.AlphabetReduction")')
    assert m is not None
    assert m.groups() == ("by", "25.674", "1488", "Probe.AlphabetReduction")


def test_a_progress_line_for_a_different_command_does_not_match_the_loop_shape():
    assert W.LOOP_RE.match("Probe: theory Probe.Probe_A 50%") is None


# ------------------------------------------------------------------- summaries

def test_a_timeout_head_names_the_line_when_one_is_known():
    """Session-qualified, `Probe.Probe_A` and not `Probe_A`.

    This string is the record's `error_head`, read long after the build by
    someone who cannot ask which session it was.  A stale dependency heap
    silently adds its parent sessions to the plan, so the stuck theory need
    not be one the operator has ever opened -- and then the qualifier is the
    only thing that says so (github.com/ott2/isabelle-watchdog#3).
    """
    head = W._timeout_head("loop_progress", ("Probe.Probe_A", "12", "by"),
                           "19.9", 40)
    assert head == 'loop_progress: "by" line 12 of Probe.Probe_A (19.9s)'


def test_a_bare_wall_timeout_has_no_locus_to_name():
    """The case the wall budget exists to cover: nothing ever reported a
    line, so the record says so rather than inventing one."""
    assert W._timeout_head("wall", None, "", 40) == "wall timeout (40s wall)"


def test_the_log_line_leads_with_the_stuck_command(tmp_path):
    """A hang's first question is 'where', and the log path is printed first
    so `make build | head -3` still captures it."""
    line = W._log_line(tmp_path / "b.log", [], ("Probe.Probe_A", "12", "by"))
    assert line.endswith("(stuck at Probe.Probe_A line 12)")


def test_a_wall_kill_says_where_the_build_was_not_that_it_was_stuck(tmp_path):
    """"Stuck" is a claim, and only two of the three kills earn it.

    A loop kill and an activity kill both mean nothing else was happening.  A
    wall kill means only that the clock ran out -- the command may have been
    working perfectly, in a dependency Isabelle was re-elaborating.  Saying
    `stuck at` there is a verdict on a theory that was fine, and it is the
    phrase the report quoted (github.com/ott2/isabelle-watchdog#4).
    """
    key = ("Probe.Probe_A", "12", "by")
    assert W._log_line(tmp_path / "b.log", [], key, "wall").endswith(
        "(last at Probe.Probe_A line 12)")
    for reason in ("loop_progress", "activity"):
        assert W._log_line(tmp_path / "b.log", [], key, reason).endswith(
            "(stuck at Probe.Probe_A line 12)")


# ------------------------------------------------- where the budget actually went

def test_isabelles_own_verb_says_which_sessions_are_dependencies():
    """`Building` vs `Running` is not a turn of phrase: Isabelle stores a
    session's heap exactly when something else in the build depends on it
    (build_process.scala:95), and prints the verb from that flag.  So the
    dependency/target split is Isabelle's answer, read off the pipe, rather
    than ours re-derived from an argv the watchdog may not even have."""
    m = W.SESSION_BUILD_RE.match("Building HOL-Library ...")
    assert m.groups() == ("Building", "HOL-Library")
    m = W.SESSION_BUILD_RE.match("Running FSM_Tests ...")
    assert m.groups() == ("Running", "FSM_Tests")
    # `build_log_verbose`/NUMA add a parenthetical before the `...`
    m = W.SESSION_BUILD_RE.match("Building MTTM (started 0:00:03 on node 1) ...")
    assert m.groups() == ("Building", "MTTM")


@pytest.mark.parametrize("line", [
    "Running out of ideas",                       # no trailing `...`
    "Probe: theory Probe.Building 100%",          # not at the start
    "Session AFP/MTTM",                           # the plan, not a start
])
def test_a_line_that_merely_starts_with_the_word_is_not_a_session_start(line):
    assert W.SESSION_BUILD_RE.match(line) is None


def test_the_session_comes_from_the_qualifier_and_is_never_guessed():
    """#3 made the qualifier unconditional for display; this is what it buys
    beyond display.  An unqualified name cannot answer 'which session', so
    the honest answer is nothing at all -- a guessed session in a diagnosis
    is worse than an absent one."""
    assert W._stuck_session(("FSM_Tests.Util", "1650", "by")) == "FSM_Tests"
    assert W._stuck_session(None, "FSM_Tests.Util") == "FSM_Tests"
    assert W._stuck_session(None, "Util") == ""
    assert W._stuck_session(None, "") == ""


def test_a_timeout_inside_a_dependency_says_so_first():
    """The report's case: a 20s budget spent re-elaborating an ancestor, and
    a summary naming line 444 of a theory the operator does not own.  What
    they could not reconstruct is that a second session was involved at all,
    so that is what the note says (github.com/ott2/isabelle-watchdog#4)."""
    built = [("Multitape_Alphabet_Enlargement", "dependency", 0.4),
             ("Nondeterministic_Time_Hierarchy", "target", 55.1)]
    assert W._budget_note(built, "Multitape_Alphabet_Enlargement") == (
        "the budget went on rebuilding dependency "
        "Multitape_Alphabet_Enlargement, not on the session you asked for")


def test_a_timeout_in_your_own_session_still_names_what_came_first():
    """Not the report's case, but the same budget: the clock reached your
    session having already spent itself elsewhere, and the summary should
    not leave you to work that out from the log."""
    built = [("MTTM", "dependency", 0.4), ("Mine", "target", 30.0)]
    assert W._budget_note(built, "Mine") == "rebuilt from source first: MTTM"


@pytest.mark.parametrize("built,stuck", [
    ([], "Mine"),                              # nothing observed -- say nothing
    ([("Mine", "target", 0.2)], "Mine"),       # one session, and it is yours
    ([("Mine", "target", 0.2)], ""),           # no qualifier to reason from
])
def test_nothing_is_added_when_there_is_nothing_to_add(built, stuck):
    """A note that fires on an ordinary single-session timeout is noise, and
    noise beside a kill is what stops the useful notes being read."""
    assert W._budget_note(built, stuck) == ""


def test_with_heaps_forced_the_note_declines_to_guess():
    """Under `-b` every session stores a heap, so Isabelle says `Building`
    throughout and the verb stops discriminating.  The roles are then `None`,
    and the note must fall silent rather than read the session you asked for
    as a dependency -- which is #4's own misdiagnosis, in the wording of its
    fix."""
    built = [("MTTM", None, 0.4), ("Mine", None, 30.0)]
    assert W._budget_note(built, "Mine") == ""
    assert W._budget_note(built, "MTTM") == ""


# ------------------------------------------- where the budget went before that
#
# `_budget_note` answers "whose session ate the clock".  `_startup_note` covers
# the case it cannot speak to at all: the clock went before any session began.

def test_a_budget_half_spent_before_the_first_session_says_so():
    """The reported case: the target session started 19.9s into a 40s budget,
    so the proof was measured against half the budget its operator set, and
    nothing in the summary said so (#6)."""
    built = [("Nondeterministic_Time_Hierarchy", "target", 19.9)]
    assert W._startup_note(built, 40) == (
        "19.9s of the 40s budget went before Nondeterministic_Time_Hierarchy "
        "started — Isabelle startup, not proof time")


def test_it_survives_heaps_being_forced():
    """`_budget_note` has to fall silent under `-b`, because Isabelle's verb
    stops carrying a role.  This note reads a *timestamp*, which `-b` does not
    touch -- so the one case where the other note cannot speak is exactly the
    one where this must."""
    assert W._startup_note([("Mine", None, 22.0)], 40).startswith("22s of the")


@pytest.mark.parametrize("built,wall", [
    ([("Mine", "target", 3.0)], 40),      # 7.5% -- the budget is what you set
    ([("Mine", "target", 9.9)], 40),      # just under the quarter share
    ([], 40),                             # no session announced at all
    ([("Mine", "target", 30.0)], 0),      # no budget to take a share of
])
def test_an_ordinary_startup_is_not_worth_a_clause(built, wall):
    """Noise beside a kill is what stops the useful notes being read.  Below a
    quarter, the budget the proof got is essentially the one configured, and
    the operator's next move is unchanged by hearing the number."""
    assert W._startup_note(built, wall) == ""


# ---------------------------------------------- what the machine gave, in words

def test_a_stall_is_scoped_to_the_window_and_carries_what_contradicts_it():
    """The old wording made three claims and could support one: "used no CPU"
    (measured over a window, not the run), "a hang" (an inference), "not a busy
    machine" (an alternative never tested).  Printed beside a recorded
    `cpu_time_s` of 27.73 in a 40.5s run, it read as a broken tool -- and sent
    the reporter away from the log, which had the answer (#6)."""
    rec = {"verdict": "stalled", "duty_cycle": 0.0, "cpu_time_s": 27.73}
    assert W._contention_note(rec, 40.5, 15.0) == (
        "no CPU in the last 15s, 27.73s of CPU in 40s wall — possibly a hang")


def test_a_stall_with_nothing_measured_omits_the_figure_rather_than_inventing():
    """`cpu_time_s` is null on a run too short to sample twice.  A note that
    filled that with 0 would state, as an observation, the very thing the
    reader is being asked to check."""
    rec = {"verdict": "stalled", "duty_cycle": 0.0, "cpu_time_s": None}
    assert W._contention_note(rec, 40.5, 15.0) == (
        "no CPU in the last 15s — possibly a hang")


def test_a_budget_that_moved_says_what_moved_it():
    """Raw CPU-seconds, not a share: "4 of 8 cores" reads as four idle ones,
    which on a machine whose other four are efficiency cores is wrong."""
    rec = {"verdict": "running", "cpu_time_s": 398.0, "others_cpu_s": 610.0,
           "load_factor_applied": 2.0, "wall_charged_s": 74.0}
    assert W._contention_note(rec, 148.0, 15.0) == (
        "other work used 610s of CPU in 148s wall, "
        "so 74s counted against the wall budget")


@pytest.mark.parametrize("rec", [
    None,
    {"verdict": "unknown", "cpu_time_s": None},
    {"verdict": "running", "cpu_time_s": 40.0, "others_cpu_s": 2.0,
     "load_factor_applied": 1.03, "wall_charged_s": 39.0},   # background only
])
def test_a_budget_that_did_not_move_needs_no_clause(rec):
    assert W._contention_note(rec, 40.0, 15.0) == ""


@pytest.mark.parametrize("lines,tail", [
    ([], ""),
    ([AT_COMMAND], " (1 error locus)"),
    ([AT_COMMAND, AT_LEMMA], " (2 error loci)"),
])
def test_the_log_line_counts_loci_the_summary_did_not_show(tmp_path, lines, tail):
    assert W._log_line(tmp_path / "b.log", lines) == f"log: {tmp_path / 'b.log'}{tail}"


def test_the_fail_summary_prints_the_log_path_before_the_error(capsys, tmp_path):
    """So that `head -N` on a long error block still yields the log path."""
    W._print_summary_fail([AT_COMMAND, "*** Failed to finish proof:"],
                          tmp_path / "b.log")
    out = capsys.readouterr().out.splitlines()
    assert out[0].startswith("log: ")
    assert out[1].startswith("FAIL  AlphabetReduction.thy:1441")


def test_the_fail_summary_still_says_something_with_no_error_lines(capsys, tmp_path):
    W._print_summary_fail(["some unstructured output"], tmp_path / "b.log")
    assert "FAIL  some unstructured output" in capsys.readouterr().out


def test_success_prints_no_log_path(capsys, tmp_path):
    """Printing it after `OK` invites the eye to look for something to do."""
    W._print_summary_ok(["Probe: theory Probe.Probe_A 100%"], tmp_path / "b.log")
    out = capsys.readouterr().out
    assert out.startswith("OK")
    assert "log:" not in out


# Issue #11, as Isabelle printed it: an ancestor two levels up changed, so
# the run rebuilt `Nondeterministic_Time_Hierarchy` before reaching the
# target.  Lines in the shape of a real `-v` log.
ANCESTOR_REBUILD = [
    "Session AFP/Nondeterministic_Time_Hierarchy",
    "Session Unsorted/Oracle_Check_NTH",
    "Building Nondeterministic_Time_Hierarchy ...",
    "Nondeterministic_Time_Hierarchy: theory Nondeterministic_Time_Hierarchy.A 100%",
    "Timing Nondeterministic_Time_Hierarchy (8 threads, 115.204s elapsed time, "
    "430.100s cpu time, 38.204s GC time, factor 3.73)",
    "Finished Nondeterministic_Time_Hierarchy (0:01:58 elapsed time, "
    "0:07:10 cpu time, factor 3.64)",
    "Running Oracle_Check_NTH ...",
    "Oracle_Check_NTH: theory Oracle_Check_NTH.Oracle_Check_NTH 100%",
    "Timing Oracle_Check_NTH (8 threads, 1.912s elapsed time, 2.104s cpu time, "
    "0.100s GC time, factor 1.10)",
    "Finished Oracle_Check_NTH (0:00:02 elapsed time, 0:00:02 cpu time, factor 1.05)",
    "Finished at Fri Nov 14 22:47:12 GMT 2026",
    "0:02:09 elapsed time, 0:07:12 cpu time, factor 3.35",
]
BUILT = [("Nondeterministic_Time_Hierarchy", "dependency", 4.1),
         ("Oracle_Check_NTH", "target", 122.3)]


def test_an_ancestor_rebuild_is_timed_as_the_whole_build(capsys, tmp_path):
    """It printed the last `Timing` line -- the target's own 2s -- for a
    two-minute build, which beside the next up-to-date build's 2s said the
    ancestor had never been rebuilt (#11)."""
    W._print_summary_ok(ANCESTOR_REBUILD, tmp_path / "b.log", BUILT, True, 130.0)
    out = capsys.readouterr().out.strip()
    assert out.startswith("OK  2 theories  2:09 elapsed  7:12 cpu")
    assert out.endswith("(built: Nondeterministic_Time_Hierarchy 1:58, "
                        "Oracle_Check_NTH 2s)")


def test_names_every_session_even_when_roles_are_unknown(capsys, tmp_path):
    """Under `-b` the role is null; nothing here asks which was the target,
    so the line does not change."""
    built = [(n, None, t) for n, _, t in BUILT]
    W._print_summary_ok(ANCESTOR_REBUILD, tmp_path / "b.log", built, True)
    assert "(built: Nondeterministic_Time_Hierarchy 1:58, Oracle_Check_NTH 2s)" \
        in capsys.readouterr().out


def test_one_session_keeps_the_plain_line(capsys, tmp_path):
    lines = ["Session Unsorted/Probe", "Running Probe ...",
             "Probe: theory Probe.Probe_A 100%",
             "Timing Probe (8 threads, 1.912s elapsed time, 2.104s cpu time, "
             "0.1s GC time, factor 1.10)",
             "Finished Probe (0:00:02 elapsed time, 0:00:02 cpu time, factor 1.05)",
             "0:00:09 elapsed time, 0:00:02 cpu time, factor 0.22"]
    W._print_summary_ok(lines, tmp_path / "b.log", [("Probe", "target", 3.0)], True)
    assert capsys.readouterr().out.strip() == "OK  1 theories  9s elapsed  2s cpu"


def test_nothing_rebuilt_says_up_to_date_rather_than_a_time(capsys, tmp_path):
    """Its seconds are Isabelle starting up and checking heaps; printed as
    `elapsed` they read as a build."""
    lines = ["Session AFP/Nondeterministic_Time_Hierarchy",
             "Finished at Fri Nov 14 22:49:39 GMT 2026",
             "0:00:02 elapsed time, 0:00:01 cpu time, factor 0.50"]
    W._print_summary_ok(lines, tmp_path / "b.log", [], True, 4.4)
    assert capsys.readouterr().out.strip() == \
        "OK  up to date: no session needed rebuilding"


def test_without_the_plan_nothing_is_claimed_about_rebuilding(capsys, tmp_path):
    """No `Session` lines (a bare watchdog run without `-v`): an empty
    session list is then "the output never said", not "up to date"."""
    W._print_summary_ok(["Probe: theory Probe.Probe_A 100%"], tmp_path / "b.log",
                        [], False, 3.4)
    assert capsys.readouterr().out.strip() == "OK  1 theories  3s elapsed"


@pytest.mark.parametrize("secs,want", [(2, "2s"), (59.6, "1:00"), (118, "1:58"),
                                       (3723, "1:02:03")])
def test_durations_read_at_a_glance(secs, want):
    assert W._duration(secs) == want


# ------------------------------------------------------------------- odds and ends

def test_ansi_escapes_are_stripped_before_matching():
    """Isabelle colours its progress output, and an escape sequence in front
    of `***` would defeat every pattern above."""
    assert W.strip_ansi("\x1b[32m*** At command\x1b[0m") == "*** At command"


def test_power_state_is_unknown_on_an_unsupported_platform(monkeypatch):
    """Guessing would be worse than not scaling: a wrongly-applied factor
    doubles every budget and hides a real regression."""
    monkeypatch.setattr(W.sys, "platform", "sunos5")
    assert W.on_battery() is None


# ------------------------------------------------------------- power, on Linux

def supplies(root, **kinds):
    """Build a fake /sys/class/power_supply."""
    for name, (typ, online) in kinds.items():
        d = root / name
        d.mkdir(parents=True)
        (d / "type").write_text(typ + "\n")
        if online is not None:
            (d / "online").write_text(str(online) + "\n")
    return root


def test_linux_mains_offline_is_battery(tmp_path):
    supplies(tmp_path, AC=("Mains", 0), BAT0=("Battery", None))
    assert W._on_battery_linux(tmp_path) is True


def test_linux_mains_online_is_ac(tmp_path):
    supplies(tmp_path, AC=("Mains", 1), BAT0=("Battery", None))
    assert W._on_battery_linux(tmp_path) is False


def test_a_desktop_with_no_mains_supply_is_unknown(tmp_path):
    """"No battery" and "on battery" must not be confused, and a machine that
    cannot run on battery needs no scaling either way."""
    supplies(tmp_path)
    assert W._on_battery_linux(tmp_path) is None


def test_no_sysfs_at_all_is_unknown(tmp_path):
    assert W._on_battery_linux(tmp_path / "nope") is None


# --------------------------------------------------------------- contention
#
# The measurement that load average could not provide: a dimensionless duty
# cycle, so a threshold expressed in it is not fitted to one machine.

@pytest.mark.parametrize("field, secs", [
    ("  0:01.22", 1.22),          # macOS
    ("00:00:01", 1.0),            # Linux
    ("12:34.00", 754.0),
    ("01:00:00", 3600.0),
    ("2-03:00:00", 183600.0),     # Linux, days
    ("", None),
    ("garbage", None),
])
def test_ps_time_is_read_in_both_platform_formats(field, secs):
    """One parser for both deliberately: a watchdog that silently measured
    nothing on Linux would simply never see contention there."""
    assert W._parse_ps_time(field) == secs


def test_a_duty_cycle_needs_two_samples_far_enough_apart():
    assert W.duty_cycle([]) is None
    assert W.duty_cycle([(0.0, 0.0)]) is None
    assert W.duty_cycle([(0.0, 0.0), (0.5, 0.5)], min_span=2.0) is None


def test_a_duty_cycle_is_cpu_seconds_per_wall_second():
    """Dimensionless by construction -- 1.0 is a whole core on any machine,
    which is the whole reason this is measurable rather than calibrated."""
    assert W.duty_cycle([(0.0, 0.0), (10.0, 10.0)]) == 1.0
    assert W.duty_cycle([(0.0, 0.0), (10.0, 2.5)]) == 0.25
    assert W.duty_cycle([(0.0, 5.0), (10.0, 45.0)]) == 4.0    # a parallel build


def test_a_duty_cycle_is_measured_over_the_window_it_is_given():
    """The window matters because the question differs by kill condition: a
    build that ran flat out for a minute and then hung has a healthy whole-run
    duty cycle and a dead recent one."""
    ran_then_hung = [(0.0, 0.0), (30.0, 30.0), (40.0, 30.0)]
    assert W.duty_cycle(ran_then_hung) == 0.75                # whole run: fine
    assert W.duty_cycle(ran_then_hung[1:]) == 0.0             # recent: stopped


# ------------------------------------------------ the total has to be monotonic
#
# The duty cycle differentiates the tree's CPU total, so everything above rests
# on that total never falling.  `ps` reports the tree that exists *now*, which
# is not the same quantity -- see #6, where the difference was published as a
# `stalled` verdict on a build that had used 35.88 CPU-seconds.

def test_a_process_that_exits_keeps_the_cpu_it_used():
    """The correct accounting, not a workaround: those seconds were really
    spent, by this build.  A `poly` worker finishing a session is the ordinary
    instance, several times a build."""
    seen: dict[int, float] = {}
    assert W.accumulate_tree_cpu(seen, {10: 2.0, 11: 3.0}) == 5.0
    assert W.accumulate_tree_cpu(seen, {10: 4.0, 11: 3.0}) == 7.0
    assert W.accumulate_tree_cpu(seen, {10: 6.0}) == 9.0        # 11 exited
    assert W.accumulate_tree_cpu(seen, {10: 8.0, 12: 1.0}) == 12.0   # a new one


def test_a_reused_pid_cannot_make_the_total_fall():
    """Vanishingly unlikely across a 40s window, and it would reintroduce
    exactly the negative step this exists to remove.  Over-counting is the safe
    direction: it reads as `running` and grants no extension, where
    under-counting is the false `stalled`."""
    seen = {10: 9.0}
    assert W.accumulate_tree_cpu(seen, {10: 0.1}) == 9.0


def test_a_falling_total_is_unmeasurable_rather_than_idle():
    """Belt to the accumulator's braces.  `max(0.0, ...)` used to sit here, and
    a clamp is exactly the wrong shape: it turns a broken measurement into the
    most confident verdict the policy has.  None reads as `unknown`, which
    grants no extension either -- the conservative behaviour survives, the
    false diagnosis does not."""
    assert W.duty_cycle([(0.0, 30.0), (10.0, 20.0)]) is None
    assert W.contention(None, 0.0, 8, cap=4.0) == ("unknown", 1.0)
    # An *equal* total is a real flat window, and still measures zero.
    assert W.duty_cycle([(0.0, 30.0), (10.0, 30.0)]) == 0.0


@pytest.mark.parametrize("out, expected", [
    ("  1234     1   0:01.22\n  1235  1234   0:02.00\n",          # macOS
     {1234: (1, 1.22), 1235: (1234, 2.0)}),
    ("1234 1 00:00:01\n", {1234: (1, 1.0)}),                        # Linux
    ("", None),                                      # nothing to read
    ("garbage\n", None),                             # no pid column at all
    ("  1234  1   0:01.22\ngarbage\n", {1234: (1, 1.22)}),  # a bad row skipped
])
def test_the_sampler_reads_pid_parent_and_time(monkeypatch, out, expected):
    """Pid so a departure is not mistaken for the tree using less; parent so
    one reading of the whole machine can be split into this build's and
    everyone else's."""
    monkeypatch.setattr(W.subprocess, "check_output", lambda *a, **k: out)
    assert W.machine_cpu() == expected


def test_the_tree_is_found_by_parentage_and_the_rest_is_other_work():
    table = {100: (1, 0.5),       # the watchdog: excluded, not competing work
             200: (100, 1.0),     # the build
             201: (200, 5.0),     # its JVM
             202: (201, 9.0),     # an ML under the JVM, setsid or not
             300: (1, 7.0),       # somebody else's eprover
             301: (100, 0.01)}    # the `ps` taking this very sample
    ours: set[int] = set()
    tree, others = W.split_machine(table, 200, ours, exclude={100, 301})
    assert tree == {200: 1.0, 201: 5.0, 202: 9.0}
    assert others == {300: 7.0}


def test_an_orphaned_worker_stays_this_builds():
    """Isabelle's ML outliving its JVM is reparented to init and leaves the
    parent walk.  Counted as other work, the build would be compensated for
    its own CPU."""
    ours: set[int] = set()
    W.split_machine({200: (1, 1.0), 202: (200, 9.0)}, 200, ours)
    tree, others = W.split_machine({200: (1, 1.0), 202: (1, 12.0)}, 200, ours)
    assert tree == {200: 1.0, 202: 12.0}
    assert others == {}


def test_a_new_grandchild_of_a_known_process_is_still_found():
    """The walk has to descend through processes already known to be ours, or
    a session's fresh worker under an old JVM would read as somebody else."""
    ours: set[int] = set()
    W.split_machine({200: (1, 1.0), 201: (200, 2.0)}, 200, ours)
    tree, others = W.split_machine(
        {200: (1, 1.0), 201: (200, 2.0), 203: (201, 4.0)}, 200, ours)
    assert 203 in tree and not others


def test_other_work_is_counted_per_process_not_as_a_live_sum():
    """Machine-wide, something exits every second.  A sum over live processes
    would fall each time; per pid, a departure costs only what it did since
    the last sample, and that loss under-compensates -- the safe direction."""
    before = {1: 10.0, 2: 20.0, 3: 5.0}
    after = {1: 12.0, 3: 6.0, 4: 1.5}     # 2 exited, 4 is new
    assert W.others_cpu_delta(before, after) == pytest.approx(2.0 + 1.0 + 1.5)


def test_a_reused_pid_is_counted_as_the_new_process_it_is():
    assert W.others_cpu_delta({7: 50.0}, {7: 0.3}) == pytest.approx(0.3)


@pytest.mark.parametrize("own, others, verdict, factor", [
    (None, 0.0, "unknown", 1.0),
    (3.0, None, "unknown", 1.0),
    (0.0, 6.0, "stalled", 1.0),      # hung on a busy machine: still nothing
    (0.01, 0.0, "stalled", 1.0),
    (3.0, 0.0, "running", 1.0),      # alone on the machine
    (3.0, 4.0, "running", 2.0),      # #8's evening: half the machine taken
    (1.0, 6.0, "running", 4.0),      # three quarters taken
    (1.0, 7.0, "running", 4.0),      # 1/(1-7/8) = 8, capped
    (1.0, 8.0, "running", 4.0),      # all of it: the cap, not a division by 0
])
def test_the_factor_follows_what_other_work_took(own, others, verdict, factor):
    assert W.contention(own, others, 8, cap=4.0) == (verdict, factor)


def test_the_builds_own_cpu_does_not_move_the_factor():
    """The property #8 is about.  A build's own CPU moves with the proof as
    much as with the machine, so it cannot be what the budget reads: a
    parallel build at 2.7 cores on a contended machine and one at 0.5 of a core
    winding down on an idle one were judged backwards by it."""
    assert W.contention(2.7, 4.0, 8, 4.0) == W.contention(0.5, 4.0, 8, 4.0)
    assert W.contention(0.5, 0.0, 8, 4.0) == ("running", 1.0)


def test_a_proof_that_got_dearer_still_trips_its_budget():
    """The cost-regression signal: a harder proof burns more of its own CPU,
    and other work's CPU does not rise because of it."""
    assert W.contention(6.0, 0.4, 8, 4.0)[1] < 1.1


def test_a_quiet_machine_needs_no_threshold_to_stay_quiet():
    """Half a core of background on eight reads 1.07 -- close enough to 1 that
    a gate below some share would be a constant fitted to nothing."""
    assert W.contention(3.0, 0.5, 8, 4.0)[1] == pytest.approx(1 / (1 - 0.5 / 8))


def test_the_cap_is_honoured():
    """A budget that stretches without limit is not a budget."""
    assert W.contention(1.0, 6.0, 8, cap=2.0)[1] == 2.0
    assert W.contention(1.0, 6.0, 8, cap=1.0)[1] == 1.0   # 1.0 disables


def test_an_unknown_core_count_scales_nothing():
    assert W.contention(3.0, 4.0, None, 4.0) == ("unknown", 1.0)
