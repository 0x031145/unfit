"""Tests for packs that ship an external decompressor in a volume of its own."""

from __future__ import annotations

import os
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

import pytest

import unfit

pytestmark = pytest.mark.skipif(
    os.name != "posix", reason="the fake wine binary is a POSIX script"
)


@pytest.fixture(autouse=True)
def answer_unpacking_lines(sandbox: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Let the fake extractor go on only after unfit has handled each volume line.

    The real extractor spends minutes on a volume after announcing it; the
    fake would otherwise delete its work folder before unfit looks into it.
    """
    handshake = sandbox / "handshake"
    monkeypatch.setenv("FAKE_WINE_HANDSHAKE", str(handshake))
    original = unfit.run_streaming

    def run_streaming(
        command: Sequence[str],
        log_path: Path,
        *,
        on_line: Callable[[str], None] | None = None,
        **options: Any,
    ) -> int:
        def answer(line: str) -> None:
            if on_line is not None:
                on_line(line)
            if unfit.starts_volume(line):
                handshake.touch()

        return original(command, log_path, on_line=answer, **options)

    monkeypatch.setattr(unfit, "run_streaming", run_streaming)


# Stand-in for wine + fitgirl-extractor, shaped like a repack
# whose fg-02.bin holds tools\xtool.exe, and fg-01.bin can only be unpacked
# when that tool sits next to the running extractor. arc.ini appears in the
# work folder while the extractor runs and is deleted when it exits.
FAKE_WINE = r"""#!/usr/bin/env python3
import hashlib
import os
import shutil
import sys
import time
from pathlib import Path


# Announce a volume, then wait until unfit has handled the line.
def started(volume):
    print(f"==> Unpacking {volume}", flush=True)
    handshake = Path(os.environ["FAKE_WINE_HANDSHAKE"])
    deadline = time.monotonic() + 10
    while not handshake.exists() and time.monotonic() < deadline:
        time.sleep(0.01)
    handshake.unlink(missing_ok=True)

args = sys.argv[1:]
if args == ["--version"]:
    print("wine-11.0 (fake)")
    raise SystemExit(0)
extractor = Path(args[0])
if "--list" in args:
    print("    1 files, 1 MB unpacked, 1 MB packed")
    raise SystemExit(0)
dest = Path(args[args.index("-d") + 1])
only = [args[index + 1] for index, arg in enumerate(args) if arg == "--only"]
skipped = [args[index + 1] for index, arg in enumerate(args) if arg == "--exclude"]
volumes = only or [
    name for name in ["fg-01.bin", "fg-02.bin"] if name not in skipped
]

print("==> Unpacking installer files from setup.exe", flush=True)
work = dest / ".fgtmp/setup/tmp"
work.mkdir(parents=True, exist_ok=True)
(work / "arc.ini").write_text(
    "[External compressor:example]\r\n"
    "header    = 0\r\n"
    "unpackcmd = tools\\xtool.exe decode -t100p - - <stdin> <stdout>\r\n"
)

code = 0
for volume in volumes:
    started(volume)
    if volume == "fg-02.bin":
        (dest / "tools").mkdir(exist_ok=True)
        (dest / "tools/xtool.exe").write_bytes(b"tool")
        print(f"==> {volume}: 1 files in 0 s")
    elif (extractor.parent / "tools/xtool.exe").is_file():
        (dest / "game.pak").write_bytes(b"game data")
        print(f"==> {volume}: 1 files in 0 s")
    else:
        (dest / "game.pak").write_bytes(b"half")
        print("    ERROR: archive data corrupted (decompression fails)")
        print(f"WARNING: {volume} failed (result -1): archive data corrupted")
        code = 1

redist = dest / "_Redist"
redist.mkdir(exist_ok=True)
digest = hashlib.md5(b"game data").hexdigest()
(redist / "fitgirl.md5").write_text(f"{digest} *..\\game.pak\n")
shutil.rmtree(dest / ".fgtmp")
if only:
    for name in os.environ.get("FAKE_WINE_RETRY_FAILURES", "").split():
        print(f"WARNING: {name} failed (result -1)")
    code = int(os.environ.get("FAKE_WINE_RETRY_CODE", code))
raise SystemExit(code)
"""


# The same repack, but the tool is a bare program name in arc.ini
# (``rpf.exe``) that fg-02.bin unpacks into the game folder root.
FAKE_WINE_LOOSE = (
    FAKE_WINE.replace("tools\\\\xtool.exe decode", "rpf.exe decode")
    .replace('(dest / "tools").mkdir(exist_ok=True)\n        ', "")
    .replace('(dest / "tools/xtool.exe")', '(dest / "rpf.exe")')
    .replace('(extractor.parent / "tools/xtool.exe")', '(extractor.parent / "rpf.exe")')
)


def make_runner(
    make_pack: Callable[[str, Sequence[str]], Path],
    make_wine: Callable[[str], Path],
    extractor_stub: Path,
    wine_script: str,
) -> Callable[[Path], int]:
    """Return a runner for unfit on a two-volume pack with the fakes."""
    pack = make_pack("Tool Game [FitGirl Repack]", ["fg-01.bin", "fg-02.bin"])
    wine = make_wine(wine_script)

    def run(dest: Path) -> int:
        return unfit.main(
            [
                str(pack),
                "-d",
                str(dest),
                "--wine",
                str(wine),
                "--extractor",
                str(extractor_stub),
                "--no-progress",
            ]
        )

    return run


@pytest.fixture
def run_unfit(
    make_pack: Callable[[str, Sequence[str]], Path],
    make_wine: Callable[[str], Path],
    extractor_stub: Path,
) -> Callable[[Path], int]:
    """Return a runner for the pack whose tool lives in a folder."""
    return make_runner(make_pack, make_wine, extractor_stub, FAKE_WINE)


@pytest.fixture
def run_unfit_loose(
    make_pack: Callable[[str, Sequence[str]], Path],
    make_wine: Callable[[str], Path],
    extractor_stub: Path,
) -> Callable[[Path], int]:
    """Return a runner for the pack whose tool is a bare program."""
    return make_runner(make_pack, make_wine, extractor_stub, FAKE_WINE_LOOSE)


def test_failed_volume_is_retried_with_the_tools_next_to_the_extractor(
    sandbox: Path,
    run_unfit: Callable[[Path], int],
    capsys: pytest.CaptureFixture[str],
) -> None:
    dest = sandbox / "game"

    code = run_unfit(dest)
    output = capsys.readouterr().out

    assert code == 0, output
    assert "retrying fg-01.bin with the installer tools tools\\" in output
    assert (dest / "game.pak").read_bytes() == b"game data"
    assert not (dest / "tools").exists(), "installer tools leave the game folder"
    assert not (dest / unfit.TOOL_STAGING_DIR).exists()
    assert "removed installer tools tools\\" in output
    assert "1 ok, 0 bad, 0 missing" in output
    assert "fg-01.bin: retry succeeded" in output
    assert output.endswith(
        "done: 2 of 2 volume(s) unpacked (fg-01.bin needed a retry), 1 files verified\n"
    )


# An install script that unpacks fg-02.bin into its temp folder, then the game.
TOOLS_FIRST_LITERALS = (
    "{tmp}\\arc.ini",
    "{tmp}\\unarc.dll",
    "{tmp}\\",
    "{src}\\fg-02.bin",
    "{tmp}\\arc.ini",
    "{tmp}\\unarc.dll",
    "{app}\\",
    "{src}\\fg-01.bin",
)


@pytest.mark.parametrize(
    ("script", "tool"), [(FAKE_WINE, "tools"), (FAKE_WINE_LOOSE, "rpf.exe")]
)
def test_a_tool_volume_is_unpacked_first_when_the_installer_does_so(
    sandbox: Path,
    make_pack: Callable[[str, Sequence[str]], Path],
    make_wine: Callable[[str], Path],
    extractor_stub: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    script: str,
    tool: str,
) -> None:
    monkeypatch.setattr(unfit, "setup_literals", lambda *_key: TOOLS_FIRST_LITERALS)
    run = make_runner(make_pack, make_wine, extractor_stub, script)
    dest = sandbox / "game"

    code = run(dest)
    output = capsys.readouterr().out

    assert code == 0, output
    assert "unpacking fg-02.bin first, as the installer does" in output
    assert output.index("Unpacking fg-02.bin") < output.index("Unpacking fg-01.bin")
    assert output.count("==> Unpacking fg-0") == 2, "every volume is unpacked once"
    assert "corrupted" not in output
    assert "retry" not in output
    assert (dest / "game.pak").read_bytes() == b"game data"
    assert not (dest / tool).exists(), "installer tools leave the game folder"
    assert not (dest / unfit.TOOL_STAGING_DIR).exists()
    assert output.endswith("done: 2 of 2 volume(s) unpacked, 1 files verified\n")


def test_dry_run_tells_which_volume_goes_first(
    sandbox: Path,
    make_pack: Callable[[str, Sequence[str]], Path],
    make_wine: Callable[[str], Path],
    extractor_stub: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(unfit, "setup_literals", lambda *_key: TOOLS_FIRST_LITERALS)
    pack = make_pack("Tool Game [FitGirl Repack]", ["fg-01.bin", "fg-02.bin"])
    tools = ["--wine", str(make_wine(FAKE_WINE)), "--extractor", str(extractor_stub)]

    code = unfit.main([str(pack), "-d", str(sandbox / "game"), *tools, "--dry-run"])

    assert code == 0
    assert "a real run unpacks fg-02.bin first" in capsys.readouterr().out


def test_a_stopped_extractor_ends_the_run_after_the_tool_volume(
    sandbox: Path,
    run_unfit: Callable[[Path], int],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(unfit, "setup_literals", lambda *_key: TOOLS_FIRST_LITERALS)
    monkeypatch.setenv("FAKE_WINE_RETRY_CODE", "2")

    code = run_unfit(sandbox / "game")
    output, errors = capsys.readouterr()

    assert code == 1
    assert "Unpacking fg-01.bin" not in output
    assert "failed: the extractor stopped with status 2" in errors


def test_parse_lead_volumes_stops_at_the_first_game_volume() -> None:
    late_tools = (*TOOLS_FIRST_LITERALS[4:], *TOOLS_FIRST_LITERALS[:4])

    assert unfit.parse_lead_volumes(TOOLS_FIRST_LITERALS) == ["fg-02.bin"]
    assert unfit.parse_lead_volumes(late_tools) == []
    assert unfit.parse_lead_volumes(TOOLS_FIRST_LITERALS[:4]) == []


def test_lead_volumes_are_only_those_this_run_unpacks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(unfit, "setup_literals", lambda *_key: TOOLS_FIRST_LITERALS)
    setup = tmp_path / "setup.exe"
    setup.write_bytes(b"stub")
    game, tools = tmp_path / "fg-01.bin", tmp_path / "FG-02.bin"

    assert unfit.read_lead_volumes(setup, [game, tools]) == ("FG-02.bin",)
    assert unfit.read_lead_volumes(setup, [game]) == ()
    assert unfit.read_lead_volumes(tmp_path / "missing.exe", [game, tools]) == ()


def test_overwrite_keeps_a_tool_folder_that_was_there_before(
    sandbox: Path,
    make_pack: Callable[[str, Sequence[str]], Path],
    make_wine: Callable[[str], Path],
    extractor_stub: Path,
) -> None:
    pack = make_pack("Tool Game [FitGirl Repack]", ["fg-01.bin", "fg-02.bin"])
    dest = sandbox / "game"
    (dest / "tools").mkdir(parents=True)
    (dest / "tools/notes.txt").write_text("mine")

    code = unfit.main(
        [
            str(pack),
            "-d",
            str(dest),
            "--wine",
            str(make_wine(FAKE_WINE)),
            "--extractor",
            str(extractor_stub),
            "--no-progress",
            "--overwrite",
        ]
    )

    assert code == 0
    assert (dest / "game.pak").read_bytes() == b"game data"
    assert (dest / "tools/notes.txt").read_text() == "mine"


def test_failed_volume_is_retried_with_a_bare_tool_program_next_to_the_extractor(
    sandbox: Path,
    run_unfit_loose: Callable[[Path], int],
    capsys: pytest.CaptureFixture[str],
) -> None:
    dest = sandbox / "game"

    code = run_unfit_loose(dest)
    output = capsys.readouterr().out

    assert code == 0, output
    assert "retrying fg-01.bin with the installer tools rpf.exe" in output
    assert (dest / "game.pak").read_bytes() == b"game data"
    assert not (dest / "rpf.exe").exists(), "installer tools leave the game folder"
    assert not (dest / unfit.TOOL_STAGING_DIR).exists()
    assert "removed installer tools rpf.exe" in output


def test_parse_arc_tool_files_keeps_bare_program_names_only() -> None:
    text = (
        "[External compressor:a]\r\nunpackcmd = rpf.exe -t100p <stdin> <stdout>\r\n"
        "[External compressor:b]\r\nunpackcmd = precomp043 -o x\r\n"
        "[External compressor:c]\r\nunpackcmd = tools\\\\xtool.exe decode\r\n"
        "[External compressor:d]\r\nunpackcmd = C:\\\\a.exe x\r\n"
        '[External compressor:e]\r\nunpackcmd = "q.exe" x\r\n'
        "[External compressor:f]\r\npackcmd = packer.exe a\r\n"
    )
    assert unfit.parse_arc_tool_files(text) == {"rpf.exe", "precomp043", "q.exe"}


def test_find_tool_files_skips_files_the_manifest_owns(tmp_path: Path) -> None:
    for name in ("RPF.exe", "precomp043.exe", "game.exe", "other.exe"):
        (tmp_path / name).write_bytes(b"x")
    (tmp_path / "_Redist").mkdir()
    digest = "0" * 32
    (tmp_path / "_Redist/fitgirl.md5").write_text(f"{digest} *..\\game.exe\n")

    found = unfit.find_tool_files(tmp_path, {"rpf.exe", "precomp043", "game.exe"})

    assert found == [tmp_path / "RPF.exe", tmp_path / "precomp043.exe"]


def test_parse_arc_tool_dirs_keeps_relative_folders_only() -> None:
    text = (
        "[External compressor:xt]\r\n"
        "unpackcmd = xtool.exe decode - - <stdin> <stdout>\r\n"
        "[External compressor:alpha]\r\n"
        "unpackcmd = tools\\xtool.exe decode -t100p - - <stdin> <stdout>\r\n"
        "[External compressor:beta]\r\n"
        "UnpackCmd=helpers\\xtool.exe decode\r\n"
        '[External compressor:q]\r\nunpackcmd = "q dir\\q.exe" x\r\n'
        "[External compressor:abs]\r\nunpackcmd = C:\\tools\\a.exe x\r\n"
        "[External compressor:up]\r\nunpackcmd = ..\\up\\a.exe x\r\n"
        "[External compressor:pack]\r\npackcmd = packer\\p.exe a\r\n"
    )
    assert unfit.parse_arc_tool_dirs(text) == {"tools", "helpers", "q dir"}


def test_find_tool_dirs_skips_folders_the_manifest_owns(tmp_path: Path) -> None:
    (tmp_path / "helpers").mkdir()
    (tmp_path / "TOOLS").mkdir()
    (tmp_path / "bin").mkdir()
    (tmp_path / "other").mkdir()
    (tmp_path / "_Redist").mkdir()
    digest = "0" * 32
    (tmp_path / "_Redist/fitgirl.md5").write_text(f"{digest} *..\\bin\\game.exe\n")

    found = unfit.find_tool_dirs(tmp_path, {"tools", "helpers", "bin"})

    assert found == [tmp_path / "TOOLS", tmp_path / "helpers"]


def test_collect_failed_volume_reads_extractor_warnings() -> None:
    failed: list[str] = []
    unfit.collect_failed_volume(
        "WARNING: fg-01.bin failed (result -1): archive data corrupted\n", failed
    )
    unfit.collect_failed_volume("    ERROR: archive data corrupted\n", failed)
    unfit.collect_failed_volume("WARNING: fg-01.bin failed (result -1)\n", failed)
    assert failed == ["fg-01.bin"]


def test_build_extract_command_passes_only() -> None:
    command = unfit.build_extract_command(
        unfit.Toolchain(Path("/wine"), Path("/exe")),
        Path("/pack"),
        Path("/dest"),
        unfit.ExtractFlags(only=("fg-01.bin",)),
    )
    assert command[-2:] == ["--only", "fg-01.bin"]


@pytest.mark.parametrize(
    ("exit_code", "failures", "reported"),
    [
        (7, "", "none"),
        (0, "fg-01.bin", "fg-01.bin"),
        (7, "fg-01.bin", "fg-01.bin"),
        (0, "fg-01.bin fg-02.bin", "fg-01.bin, fg-02.bin"),
        (0, "", ""),
    ],
)
def test_retry_diagnostics_when_manifest_matches(
    sandbox: Path,
    run_unfit: Callable[[Path], int],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    exit_code: int,
    failures: str,
    reported: str,
) -> None:
    monkeypatch.setenv("FAKE_WINE_RETRY_CODE", str(exit_code))
    monkeypatch.setenv("FAKE_WINE_RETRY_FAILURES", failures)

    status = run_unfit(sandbox / "game")
    output = capsys.readouterr()
    assert "1 ok, 0 bad, 0 missing" in output.out
    if not reported:
        assert status == 0
        assert "retry for " not in output.err
        assert "extraction failed" not in output.err
        return

    assert status == 1
    assert (
        f"retry for fg-01.bin: extractor exit code {exit_code}, "
        f"reported failures: {reported}"
    ) in output.err
    assert "extraction failed (status 1)" in output.err
    assert "failed: fg-01.bin did not unpack (log: " in output.err
    assert "retry succeeded" not in output.out
    assert "done:" not in output.out
    assert output.out.count("retrying fg-01.bin with the installer tools") == 1


# Stand-in for wine + fitgirl-extractor, shaped like a repack whose install
# script fills a thread count into arc.ini, and whose extractor always reads
# arc.ini before unfit has filled it in: fg-01.bin fails at first, and only a
# retry through the worker mode with a filled copy of the tools succeeds.
FAKE_WINE_FILL = r"""#!/usr/bin/env python3
import hashlib
import os
import shutil
import sys
import time
from pathlib import Path


# Announce a volume, then wait until unfit has handled the line.
def started(volume):
    print(f"==> Unpacking {volume}", flush=True)
    handshake = Path(os.environ["FAKE_WINE_HANDSHAKE"])
    deadline = time.monotonic() + 10
    while not handshake.exists() and time.monotonic() < deadline:
        time.sleep(0.01)
    handshake.unlink(missing_ok=True)

def unix(path):
    return Path(path[2:].replace("\\", "/"))

args = sys.argv[1:]
if args == ["--version"]:
    print("wine-11.0 (fake)")
    raise SystemExit(0)
if args[0] == "winepath.exe":
    print("Z:" + args[2].replace("/", "\\"))
    raise SystemExit(0)
if "--list" in args:
    print("    1 files, 1 MB unpacked, 1 MB packed")
    raise SystemExit(0)

if args[1] == "--worker":
    tools, archive = unix(args[2]), unix(args[4])
    dest = unix(next(arg[3:] for arg in args if arg.startswith("-dp")))
    config = unix(next(arg[4:] for arg in args if arg.startswith("-cfg")))
    assert config.parent == tools and (tools / "CLS-x.dll").read_bytes() == b"patched"
    assert unix(next(arg[2:] for arg in args if arg.startswith("-w"))).is_dir()
    if b"fgrplc" in config.read_bytes() or archive.name != "fg-01.bin":
        print("ERROR archive data corrupted (decompression fails)")
        print("RESULT -1")
        raise SystemExit(0)
    (dest / "game.pak").write_bytes(b"game data")
    print("FILE 9 game.pak")
    print("RESULT 0")
    raise SystemExit(0)

dest = Path(args[args.index("-d") + 1])
print("==> Unpacking installer files from setup.exe", flush=True)
work = dest / ".fgtmp/setup/tmp"
work.mkdir(parents=True, exist_ok=True)
(work / "arc.ini").write_bytes(b"unpackcmd = bzip3.exe -dc -j fgrplc - -\r\n")
(work / "CLS-x.dll").write_bytes(b"patched")
code = 0
for volume in ["fg-01.bin", "fg-02.bin"]:
    started(volume)
    if volume == "fg-01.bin":
        (dest / "game.pak").write_bytes(b"half")
        print(f"WARNING: {volume} failed (result -1): archive data corrupted")
        code = 1
    else:
        print(f"==> {volume}: 1 files in 0 s")
redist = dest / "_Redist"
redist.mkdir(exist_ok=True)
digest = hashlib.md5(b"game data").hexdigest()
(redist / "fitgirl.md5").write_text(f"{digest} *..\\game.pak\n")
shutil.rmtree(dest / ".fgtmp")
raise SystemExit(code)
"""

# The same repack, but the extractor reads arc.ini after unfit has handled the
# volume line, as the real one does.
FAKE_WINE_FILL_IN_TIME = FAKE_WINE_FILL.replace(
    'if volume == "fg-01.bin":',
    'if volume == "fg-01.bin" and b"fgrplc" not in (work / "arc.ini").read_bytes():\n'
    '        (dest / "game.pak").write_bytes(b"game data")\n'
    '        print(f"==> {volume}: 1 files in 0 s")\n'
    '    elif volume == "fg-01.bin":',
)

FILL_LITERALS = ["{tmp}\\", "/C ", "{tmp}\\fnr.exe", " arc.ini fgrplc -1", "{cmd}"]


def test_failed_volume_is_retried_with_the_thread_count_filled_in(
    sandbox: Path,
    make_pack: Callable[[str, Sequence[str]], Path],
    make_wine: Callable[[str], Path],
    extractor_stub: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fills = tuple(unfit.parse_thread_fills(FILL_LITERALS))
    monkeypatch.setattr(unfit, "read_thread_fills", lambda _setup: fills)
    run = make_runner(make_pack, make_wine, extractor_stub, FAKE_WINE_FILL)
    dest = sandbox / "game"

    code = run(dest)
    output = capsys.readouterr().out

    assert code == 0, output
    assert "retrying fg-01.bin with fgrplc in arc.ini filled in" in output
    assert "==> fg-01.bin: 1 files" in output
    assert (dest / "game.pak").read_bytes() == b"game data"
    assert not (dest / unfit.EXTRACTOR_WORK_DIR).exists()
    assert not list((sandbox / "state/staging").glob("*")), "the copy is removed"
    assert "1 ok, 0 bad, 0 missing" in output
    assert "fg-01.bin: retry succeeded" in output
    assert output.endswith(
        "done: 2 of 2 volume(s) unpacked (fg-01.bin needed a retry), 1 files verified\n"
    )


def test_thread_count_is_filled_in_before_the_first_volume(
    sandbox: Path,
    make_pack: Callable[[str, Sequence[str]], Path],
    make_wine: Callable[[str], Path],
    extractor_stub: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fills = tuple(unfit.parse_thread_fills(FILL_LITERALS))
    monkeypatch.setattr(unfit, "read_thread_fills", lambda _setup: fills)
    run = make_runner(make_pack, make_wine, extractor_stub, FAKE_WINE_FILL_IN_TIME)
    dest = sandbox / "game"

    code = run(dest)
    output = capsys.readouterr().out

    assert code == 0, output
    assert "filled in fgrplc in arc.ini, as the installer does" in output
    assert "retry" not in output
    assert "failed" not in output
    assert (dest / "game.pak").read_bytes() == b"game data"
    assert output.endswith("done: 2 of 2 volume(s) unpacked, 1 files verified\n")


def test_thread_filler_waits_until_the_installer_files_are_ready(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(os, "cpu_count", lambda: 8)
    tools = tmp_path / unfit.EXTRACTOR_TOOLS
    tools.mkdir(parents=True)
    config = tools / "arc.ini"
    config.write_bytes(b"-j fgrplc")
    fills = [unfit.ThreadFill("arc.ini", "fgrplc", -1)]
    filler = unfit.ThreadFiller(tmp_path, fills, unfit.ProgressBar(enabled=False))

    for line in (
        "==> Running under Wine 11.0\n",
        "==> Unpacking installer files from setup.exe\n",
        "some innoextract warning\n",
    ):
        filler.on_line(line)
    early = config.read_bytes()
    filler.on_line("==> Filled installer placeholders in CLS.ini\n")

    assert early == b"-j fgrplc"
    assert config.read_bytes() == b"-j 7"
    assert filler.filled == tuple(fills)
    assert [entry.name for entry in tools.iterdir()] == ["arc.ini"]


def test_thread_filler_leaves_the_retry_to_help_when_it_cannot_write(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    def refuse(_tools: Path, _fills: Sequence[unfit.ThreadFill]) -> None:
        raise PermissionError("read-only")

    monkeypatch.setattr(unfit, "apply_thread_fills", refuse)
    fills = [unfit.ThreadFill("arc.ini", "fgrplc", -1)]
    filler = unfit.ThreadFiller(tmp_path, fills, unfit.ProgressBar(enabled=False))

    filler.on_line("==> Unpacking installer files from setup.exe\n")
    filler.on_line("==> Unpacking fg-01.bin\n")

    assert filler.filled == ()
    assert "cannot fill in thread counts before unpacking: read-only" in caplog.text


def test_a_failing_worker_retry_fails_the_run(
    sandbox: Path,
    make_pack: Callable[[str, Sequence[str]], Path],
    make_wine: Callable[[str], Path],
    extractor_stub: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fills = (unfit.ThreadFill("arc.ini", "notthere", -1),)
    other = (unfit.ThreadFill("arc.ini", "fgrplc", 0), *fills)
    monkeypatch.setattr(unfit, "read_thread_fills", lambda _setup: other)
    script = FAKE_WINE_FILL.replace('archive.name != "fg-01.bin"', "True")
    run = make_runner(make_pack, make_wine, extractor_stub, script)

    code = run(sandbox / "game")
    output, errors = capsys.readouterr()

    assert code == 1
    assert "failed: fg-01.bin did not unpack, 1 bad and 0 missing file(s)" in errors
    assert "done:" not in output
    assert "retry for fg-01.bin: worker exit code 0, result -1" in errors
    assert "archive data corrupted" in errors
    assert not (sandbox / "game" / unfit.EXTRACTOR_WORK_DIR).exists()


def test_parse_thread_fills_reads_fnr_calls_in_the_temp_folder() -> None:
    literals = [
        *FILL_LITERALS,
        "{app}\\",
        "/C ",
        "{tmp}\\fnr.exe",
        " arc.ini other 2",
        "{cmd}",
        "{tmp}\\",
        "/C ",
        "{tmp}\\fnr.exe",
        " ..\\arc.ini fgrplc 1",
        "{cmd}",
    ]

    fills = unfit.parse_thread_fills(literals)

    assert fills == [unfit.ThreadFill("arc.ini", "fgrplc", -1)]


def test_thread_fills_write_the_cpu_count_plus_the_offset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(os, "cpu_count", lambda: 8)
    (tmp_path / "ARC.INI").write_bytes(b"a -j fgrplc\r\nb fgrplc\r\n")
    fills = [unfit.ThreadFill("arc.ini", "fgrplc", -1)]
    too_low = unfit.ThreadFill("arc.ini", "fgrplc", -20)

    pending = unfit.pending_fills(tmp_path, fills)
    unfit.apply_thread_fills(tmp_path, pending)

    assert pending == fills
    assert (tmp_path / "ARC.INI").read_bytes() == b"a -j 7\r\nb 7\r\n"
    assert unfit.pending_fills(tmp_path, fills) == []
    assert too_low.value == "1"


@pytest.mark.parametrize(
    ("line", "starts"),
    [
        ("==> Unpacking fg-01.bin", True),
        ("==> Unpacking fg-optional-german-vo.bin\n", True),
        ("==> Unpacking installer files from setup.exe", False),
        ("==> fg-01.bin: 5 files in 1156 s", False),
    ],
)
def test_only_volume_lines_count_as_a_volume_starting(line: str, starts: bool) -> None:
    assert unfit.starts_volume(line) is starts
