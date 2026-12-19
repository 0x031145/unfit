"""Tests for edge cases in parsing, placing and verifying files."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path

import pytest

import unfit


def write(path: Path, data: bytes = b"x") -> Path:
    """Write bytes, creating parent folders."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def md5(data: bytes) -> str:
    """Return the MD5 hex digest of ``data``."""
    return hashlib.md5(data).hexdigest()


@pytest.mark.parametrize(
    ("pattern", "name", "matches"),
    [
        ("*.*", "README", True),
        ("*.*", "a.txt", True),
        ("data.*", "data", True),
        ("foo[1].*", "foo[1].txt", True),
        ("foo[1].*", "foo1.txt", False),
        ("?.pak", "a.pak", True),
        ("?.pak", "ab.pak", False),
        ("*.PAK", "a.pak", True),
    ],
)
def test_wildcards_follow_windows_rules(pattern: str, name: str, matches: bool) -> None:
    assert (unfit.wildcard_pattern(pattern).fullmatch(name) is not None) is matches


def test_wildcards_never_pick_unfit_scratch_files(tmp_path: Path) -> None:
    write(tmp_path / "data.bin")
    write(tmp_path / f"data.bin{unfit.PARTIAL_SUFFIX}")
    write(tmp_path / f"data.bin{unfit.WORK_SUFFIX}")

    assert unfit.matching_files(tmp_path, "data.*") == [tmp_path / "data.bin"]


@pytest.mark.parametrize("argument", ["-ioff=\u00b2", "-ioff=1"])
def test_raw_options_need_plain_digits_once(argument: str) -> None:
    with pytest.raises(unfit.UnfitError):
        unfit.raw_options(["in", "out", "-ioff=1", argument])


def test_raw_copy_rejects_an_offset_past_the_end(tmp_path: Path) -> None:
    source = write(tmp_path / "in.bin", b"0123")
    target = write(tmp_path / "out.bin", b"abcd")

    with pytest.raises(unfit.UnfitError, match="shorter than raw.exe expects"):
        unfit.raw_copy(source, target, {"ioff": 10})


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("del /s a.tmp", "unsupported del option /s"),
        ("move a.tmp *.out", "wildcards are not supported"),
        ('del "fitgirl2-path\\work\\\ufffd.bat" b\ufffd.tmp', "undecodable"),
    ],
)
def test_build_script_commands_are_checked_like_install_commands(
    text: str, message: str
) -> None:
    with pytest.raises(unfit.UnfitError, match=message):
        unfit.parse_step(text, "build01.bat:1")


def test_cmd_exe_with_extra_spaces_is_unwrapped() -> None:
    steps = unfit.parse_chain_text('cmd.exe  /c "del a.tmp&&del b.tmp"', "test:1")

    assert [step.args for step in steps] == [("a.tmp",), ("b.tmp",)]


def test_a_helper_outside_the_temp_folder_is_rejected() -> None:
    literals = ["{app}\\Game\\", "/C ", "{tmp}\\..\\x5.exe", "a b c", "{cmd}"]

    with pytest.raises(unfit.UnfitError, match="not allowed"):
        unfit.parse_installer_commands(literals)


def test_a_volume_name_with_a_slash_is_not_a_volume() -> None:
    assert unfit.INSTALLER_VOLUME.match("{src}\\../x.bin") is None


@pytest.mark.skipif(os.name != "posix", reason="needs symlinks")
def test_inputs_are_not_moved_through_a_linked_folder(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    root = tmp_path / "game"
    write(root / "a.pak")
    (root / "Paks").symlink_to(outside)
    step = unfit.Step("x5.exe", ("a.pak", "a.diff", "b.pak"), "x5.exe")
    command = unfit.InstallerCommand("test", "Paks", unfit.Chain("test", (step,)))
    write(root / "a.diff")

    with pytest.raises(unfit.UnfitError, match="leaves the destination"):
        unfit.place_installer_inputs(root, command)

    assert not any(outside.iterdir())


def test_root_fixups_copy_a_file_two_entries_need(tmp_path: Path) -> None:
    write(tmp_path / "x.dll", b"lib")
    manifest = {"a/x.dll": md5(b"lib"), "b/x.dll": md5(b"lib")}

    moves = unfit.plan_root_fixups(tmp_path, manifest)
    unfit.apply_moves(moves)

    assert (tmp_path / "a/x.dll").read_bytes() == b"lib"
    assert (tmp_path / "b/x.dll").read_bytes() == b"lib"


def test_root_fixups_leave_a_listed_file_in_place(tmp_path: Path) -> None:
    write(tmp_path / "x.pak", b"pak")
    manifest = {"x.pak": md5(b"pak"), "game/x.pak": md5(b"pak")}

    assert unfit.plan_root_fixups(tmp_path, manifest) == []


def test_root_fixups_reuse_a_folder_with_other_case(tmp_path: Path) -> None:
    (tmp_path / "game/data").mkdir(parents=True)
    write(tmp_path / "x.pak", b"pak")

    moves = unfit.plan_root_fixups(tmp_path, {"Game/Data/x.pak": md5(b"pak")})

    assert [move.source for move in moves] == [tmp_path / "x.pak"]
    assert moves[0].target.name == "x.pak"
    assert moves[0].target.parent.samefile(tmp_path / "game/data")
    unfit.apply_moves(moves)
    assert [entry.name for entry in tmp_path.iterdir()] == ["game"]
    assert (tmp_path / "game/data/x.pak").read_bytes() == b"pak"


@pytest.mark.skipif(
    os.name != "posix" or os.geteuid() == 0, reason="needs an unreadable file"
)
def test_an_unreadable_file_counts_as_bad(tmp_path: Path) -> None:
    locked = write(tmp_path / "locked.pak", b"data")
    write(tmp_path / "fine.pak", b"data")
    locked.chmod(0)
    manifest = {"locked.pak": md5(b"data"), "fine.pak": md5(b"data")}

    try:
        report = unfit.verify_against_manifest(tmp_path, manifest)
    finally:
        locked.chmod(0o644)

    assert report.ok == ["fine.pak"]
    assert [bad.path for bad in report.bad] == ["locked.pak"]
    assert report.bad[0].actual.startswith("<unreadable")


def test_a_named_wine_that_is_missing_is_an_error(tmp_path: Path) -> None:
    with pytest.raises(unfit.UnfitError, match="--wine is not an executable"):
        unfit.detect_wine(tmp_path / "nope")


def test_a_destination_that_is_a_file_is_rejected(tmp_path: Path) -> None:
    dest = write(tmp_path / "file")

    with pytest.raises(unfit.UnfitError, match="not a folder"):
        unfit.confirm_overwrite(dest, overwrite=True)


def test_batch_files_drop_echo_prefixes_and_stop_at_exit(tmp_path: Path) -> None:
    script = tmp_path / "tidy.bat"
    script.write_bytes(
        b"@echo off\r\n@del a.tmp\r\npause\r\nexit /b 0\r\ndel b.tmp\r\n"
    )

    steps = unfit.batch_steps(script)

    assert [(origin, step.args) for origin, step in steps] == [
        ("tidy.bat:2", ("a.tmp",))
    ]


def test_batch_files_with_jumps_are_not_replayed(tmp_path: Path) -> None:
    script = tmp_path / "tidy.bat"
    script.write_bytes(b"if exist a.tmp goto done\r\ndel b.tmp\r\n:done\r\n")

    with pytest.raises(unfit.UnfitError, match="unsupported command"):
        unfit.batch_steps(script)


def test_the_latest_temp_folder_holding_a_batch_file_wins(tmp_path: Path) -> None:
    write(tmp_path / "first/tidy.bat")
    write(tmp_path / "second/tidy.bat")

    found = unfit.find_batch_script(tmp_path, ["first", "second"], "tidy.bat")

    assert found == tmp_path / "second/tidy.bat"


def test_a_delete_only_command_counts_as_pending(tmp_path: Path) -> None:
    write(tmp_path / "Game/old.tmp")
    step = unfit.Step("del", ("old.tmp",))
    action = unfit.InstallerCommand("test", "Game", unfit.Chain("test", (step,)))

    assert unfit.has_pending_input(tmp_path, [action])
    (tmp_path / "Game/old.tmp").unlink()
    assert not unfit.has_pending_input(tmp_path, [action])


@pytest.mark.parametrize(
    ("data", "expected"),
    [
        (b"\xef\xbb\xbfdel caf\xc3\xa9.tmp\r\n", "del caf\u00e9.tmp"),
        (b"del caf\xe9.tmp\r\n", "del caf\u00e9.tmp"),
    ],
)
def test_scripts_are_read_as_utf8_or_windows_1252(
    tmp_path: Path, data: bytes, expected: str
) -> None:
    script = write(tmp_path / "build01.bat", data)

    assert unfit.read_script_lines(script) == [expected]


def test_thread_fills_ignore_dot_folders() -> None:
    literals = ["{tmp}\\", "/c ", "{tmp}\\fnr.exe", ".. fgrplc -1", "{cmd}"]

    assert unfit.parse_thread_fills(["", "", *literals, "", ""]) == []


def test_copy_onto_a_source_spelled_in_other_case_appends(tmp_path: Path) -> None:
    write(tmp_path / "A.bin", b"head")
    write(tmp_path / "B.bin", b"tail")
    context = unfit.PostInstallContext(
        root=tmp_path,
        scripts_root=tmp_path,
        wine=Path("wine"),
        xdelta=Path("xdelta3"),
        windows_root="Z:\\",
    )
    runner = unfit.ChainRunner(context, tmp_path, tmp_path / unfit.TRASH_DIR / "t")
    step = unfit.parse_shell_step("copy /b A.bin+B.bin a.bin", "test:1")

    runner.run(unfit.Chain("test:1", (step,)))

    assert (tmp_path / "A.bin").read_bytes() == b"headtail"
    assert not (tmp_path / unfit.TRASH_DIR / "t").exists()


def ignores_case(folder: Path) -> bool:
    """Tell whether ``folder``'s file system treats names differing in case as one."""
    probe = write(folder / "case-probe")
    try:
        return (folder / "CASE-PROBE").exists()
    finally:
        probe.unlink()


def test_names_differing_only_in_case_resolve_the_same_way_every_time(
    tmp_path: Path,
) -> None:
    if ignores_case(tmp_path):
        pytest.skip("the file system cannot hold names differing only in case")
    write(tmp_path / "data/x.pak")
    write(tmp_path / "Data/x.pak")

    assert unfit.find_ignoring_case(tmp_path, "data/x.pak") == tmp_path / "data/x.pak"
    assert unfit.find_ignoring_case(tmp_path, "DATA/x.pak") == tmp_path / "Data/x.pak"


def test_planning_rebuilds_the_file_index_at_most_once_per_batch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    chains = tuple(
        unfit.Chain(f"list:{number}", (unfit.Step("raw.exe", (f"{number}.bin", "a")),))
        for number in range(20)
    )
    batch = unfit.Batch("build01.bat:1", chains, parallel=True)
    context = unfit.PostInstallContext(
        root=tmp_path,
        scripts_root=tmp_path,
        wine=Path("wine"),
        xdelta=Path("xdelta3"),
        windows_root="Z:\\",
    )
    built: list[Path] = []
    original = unfit.FileIndex

    def counting_index(root: Path) -> unfit.FileIndex:
        built.append(root)
        return original(root)

    monkeypatch.setattr(unfit, "FileIndex", counting_index)
    tally = unfit.PostInstallTally()

    planned, _ = unfit.plan_batch(context, batch, original(tmp_path), tally)

    assert planned == []
    assert tally.skipped == 20
    assert len(built) == 1


def test_the_install_script_is_decoded_once_per_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    setup = write(tmp_path / "setup.exe", b"stub")
    calls: list[Path] = []

    def fake_header(path: Path) -> bytes:
        calls.append(path)
        return b""

    monkeypatch.setattr(unfit, "read_setup_header", fake_header)

    assert unfit.read_installer_commands(setup) == []
    assert unfit.read_installer_commands(setup) == []
    assert unfit.read_thread_fills(setup) == ()
    assert calls == [setup]
