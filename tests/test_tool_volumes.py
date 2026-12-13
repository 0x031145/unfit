"""Tests for packs that ship an external decompressor in a volume of its own."""

from __future__ import annotations

import os
from collections.abc import Callable, Sequence
from pathlib import Path

import pytest

import unfit

pytestmark = pytest.mark.skipif(
    os.name != "posix", reason="the fake wine binary is a POSIX script"
)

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
volumes = only or ["fg-01.bin", "fg-02.bin"]

work = dest / ".fgtmp/setup/tmp"
work.mkdir(parents=True, exist_ok=True)
(work / "arc.ini").write_text(
    "[External compressor:example]\r\n"
    "header    = 0\r\n"
    "unpackcmd = tools\\xtool.exe decode -t100p - - <stdin> <stdout>\r\n"
)
time.sleep(1.0)

code = 0
for volume in volumes:
    print(f"==> Unpacking {volume}")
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
    assert "still failing with the installer tools" not in output.err
