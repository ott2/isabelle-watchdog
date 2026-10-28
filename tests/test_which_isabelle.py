"""Which Isabelle ran the build (#9).

A record already says which watchdog wrote it, on what host, on what power --
but not which Isabelle it ran, and a project building one session under two
releases into one corpus cannot otherwise tell a release's regression from
its own.  Like `writer_version`, the field cannot be back-filled.

Read from the files Isabelle's own `lib/scripts/getsettings` reads, without
starting a process.  These tests build a fake install with that layout, which
is the whole of what is being relied on; the real installs checked when this
was written (Isabelle2025-2 and Isabelle2026) matched it, including
Isabelle2026's `etc` being a symlink and its files carrying no newline.
"""
from __future__ import annotations

import os
from pathlib import Path

import pytest

from isabelle_watchdog import record


def _install(root: Path, identifier: "str | None" = "Isabelle2026",
             ident: "str | None" = "096842708b28") -> Path:
    """A fake Isabelle home with an executable `bin/isabelle`."""
    (root / "bin").mkdir(parents=True)
    tool = root / "bin" / "isabelle"
    tool.write_text("#!/bin/sh\nexit 0\n")
    tool.chmod(0o755)
    (root / "etc").mkdir()
    if identifier is not None:
        (root / "etc" / "ISABELLE_IDENTIFIER").write_text(identifier)
    if ident is not None:
        (root / "etc" / "ISABELLE_ID").write_text(ident + "\n")
    return tool


@pytest.fixture
def on_path(monkeypatch):
    def put(directory: Path) -> None:
        monkeypatch.setenv("PATH", f"{directory}{os.pathsep}/usr/bin:/bin")
    monkeypatch.delenv("ISABELLE_IDENTIFIER", raising=False)
    return put


def test_a_release_names_its_tool_identifier_and_changeset(tmp_path, on_path):
    tool = _install(tmp_path / "Isabelle2026.app")
    on_path(tool.parent)
    assert record.isabelle_of(["isabelle", "build", "S"]) == {
        "tool": str(tool.resolve()),
        "identifier": "Isabelle2026",
        "id": "096842708b28",
    }


def test_the_tool_is_resolved_through_symlinks_as_isabelle_does(tmp_path,
                                                                 on_path):
    """`~/.local/bin/isabelle -> /Applications/…/bin/isabelle` is the ordinary
    install, and Isabelle finds its home from the link's *target* -- so the
    files read have to be the target's, not those beside the link."""
    tool = _install(tmp_path / "Isabelle2025-2.app", "Isabelle2025-2",
                    "89701cf1768e")
    links = tmp_path / "local-bin"
    links.mkdir()
    (links / "isabelle").symlink_to(tool)
    on_path(links)
    got = record.isabelle_of(["isabelle", "build", "S"])
    assert got["tool"] == str(tool.resolve())
    assert got["identifier"] == "Isabelle2025-2"


def test_an_etc_that_is_itself_a_symlink_is_followed(tmp_path, on_path):
    """Isabelle2026.app's `etc` points into `Contents/Resources/etc`."""
    home = tmp_path / "Isabelle2026.app"
    tool = _install(home)
    real = home / "Contents" / "Resources"
    real.mkdir(parents=True)
    (home / "etc").rename(real / "etc")
    (home / "etc").symlink_to(Path("Contents/Resources/etc"))
    on_path(tool.parent)
    assert record.isabelle_of(["isabelle"])["identifier"] == "Isabelle2026"


def test_the_environment_overrides_the_identifier_as_getsettings_does(
        tmp_path, on_path, monkeypatch):
    """Set deliberately to separate user homes, and then it is what Isabelle
    used -- heaps included -- so it is what the record should say."""
    tool = _install(tmp_path / "home")
    on_path(tool.parent)
    monkeypatch.setenv("ISABELLE_IDENTIFIER", "Isabelle2026-fork")
    assert record.isabelle_of(["isabelle"])["identifier"] == "Isabelle2026-fork"


def test_an_empty_environment_value_is_unset_as_getsettings_reads_it(
        tmp_path, on_path, monkeypatch):
    """`[ -z "$ISABELLE_IDENTIFIER" ]` -- empty means "read the file"."""
    tool = _install(tmp_path / "home")
    on_path(tool.parent)
    monkeypatch.setenv("ISABELLE_IDENTIFIER", "")
    assert record.isabelle_of(["isabelle"])["identifier"] == "Isabelle2026"


def test_a_repository_clone_has_an_identifier_and_no_changeset(tmp_path,
                                                               on_path):
    """A clone after `Admin/init` has ISABELLE_IDENTIFIER but no ISABELLE_ID.
    `hg id` would supply one; null is honest, and spawns nothing."""
    tool = _install(tmp_path / "isabelle", "Isabelle2026-fork", None)
    on_path(tool.parent)
    got = record.isabelle_of(["isabelle"])
    assert got["identifier"] == "Isabelle2026-fork" and got["id"] is None


def test_a_shim_still_says_what_ran(tmp_path, on_path):
    """A wrapper on PATH that is not Isabelle's own launcher: its grandparent
    holds no `etc/`, so only `tool` is known -- and that is still worth
    saying."""
    shim_dir = tmp_path / "shims" / "bin"
    shim_dir.mkdir(parents=True)
    shim = shim_dir / "isabelle"
    shim.write_text("#!/bin/sh\nexec /somewhere/else \"$@\"\n")
    shim.chmod(0o755)
    on_path(shim_dir)
    assert record.isabelle_of(["isabelle"]) == {
        "tool": str(shim.resolve()), "identifier": None, "id": None}


def test_an_isabelle_not_on_path_is_known_to_be_unknown(tmp_path, on_path):
    """The build itself fails in this case.  Every part null -- but a dict,
    because this *was* an Isabelle invocation, which is a different claim
    from the next test's."""
    on_path(tmp_path)
    assert record.isabelle_of(["isabelle", "build"]) == {
        "tool": None, "identifier": None, "id": None}


@pytest.mark.parametrize("argv", [[], ["sh", "-c", "true"], ["make", "all"]])
def test_a_command_that_is_not_isabelle_records_null(argv):
    """The watchdog supervises any argv.  Same test as the one that decides
    whether to inject `build_progress_threshold`: the basename."""
    assert record.isabelle_of(argv) is None


def test_an_absolute_path_is_resolved_as_given(tmp_path, on_path):
    tool = _install(tmp_path / "Isabelle2026.app")
    on_path(tmp_path)                        # not on PATH; named outright
    assert record.isabelle_of([str(tool), "build"])["id"] == "096842708b28"
