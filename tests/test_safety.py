"""Tests for the guards against unsafe scripts, installers and runs."""

from __future__ import annotations

import lzma
import os
import struct
import sys
import zlib
from pathlib import Path

import pytest

import unfit

LOADER_MAGIC = b"rDlPtS\xcd\xe6\xd7\x7b\x0b\x2a"


def loader(
    setup_data: bytes, *, offset0: int | None = None, decoy: bytes = b""
) -> bytes:
    """Wrap setup data in a stub and a loader table that points at it."""
    stub = b"MZ" + bytes(254) + decoy
    start = len(stub) + len(LOADER_MAGIC) + 32
    fields = struct.pack("<7I", 1, 0, 0, 0, 0, start if offset0 is None else offset0, 0)
    table = LOADER_MAGIC + fields
    table += struct.pack("<I", zlib.crc32(table))
    return stub + table + setup_data


def setup_data(block: bytes, *, compressed: bool = False) -> bytes:
    """The setup data header for an already chunked block."""
    sizes = struct.pack("<IB", len(block), int(compressed))
    return (
        b"Inno Setup Setup Data (5.5.0) (u)".ljust(64, b"\0")
        + struct.pack("<I", zlib.crc32(sizes))
        + sizes
        + block
    )


@pytest.mark.parametrize(
    "text",
    [
        "del a.tmp & ren x y",
        "del a || del b",
        "del x 2>nul",
        "del %~dp0x",
        "del a^&b",
        "del a | more",
    ],
)
def test_cmd_operators_are_rejected_instead_of_read_as_files(text: str) -> None:
    with pytest.raises(unfit.UnfitError, match="test:1"):
        unfit.parse_step(text, "test:1")


def test_quoted_operators_are_file_names() -> None:
    step = unfit.parse_step('del "a & b.tmp"', "test:1")

    assert step.args == ("a & b.tmp",)


def test_installer_shell_commands_with_operators_are_not_replayed() -> None:
    literals = ["{app}\\Game\\", "/C ", "del a.tmp & ren x y", "{cmd}"]

    actions, others = unfit.parse_installer_commands(literals)

    assert actions == []
    assert others == ["del a.tmp & ren x y"]


def test_a_tool_followed_by_operators_is_rejected() -> None:
    literals = [
        "{app}\\Game\\",
        "/C ",
        "{tmp}\\x5.exe",
        "old diff new && del old & del other",
        "{cmd}",
    ]

    with pytest.raises(unfit.UnfitError, match="operator &"):
        unfit.parse_installer_commands(literals)


@pytest.mark.parametrize(
    "line",
    [
        "echo x > marker.txt & del foo",
        "echo x | del foo",
        "echo x > %TEMP%\\marker.txt",
    ],
)
def test_echo_may_only_write_a_marker(line: str) -> None:
    with pytest.raises(unfit.UnfitError):
        unfit.check_echo(line, "test:1", frozenset({"marker.txt"}))


def test_echo_writing_a_marker_is_accepted() -> None:
    unfit.check_echo("echo done >>marker.txt", "test:1", frozenset({"marker.txt"}))


@pytest.mark.parametrize(
    ("line", "control"),
    [
        ("if not exist archive.pak goto start", True),
        ('if exist "a b.pak" goto :done', True),
        ("if exist a del b & goto x", False),
        ("if exist a.pak goto x && del b", False),
        ("if errorlevel 1 goto fail", False),
    ],
)
def test_only_plain_if_exist_goto_lines_are_skipped(line: str, control: bool) -> None:
    assert unfit.is_control_line(line) is control


def test_a_setup_header_past_the_end_of_the_file_is_rejected(tmp_path: Path) -> None:
    setup = tmp_path / "setup.exe"
    data = loader(b"")
    setup.write_bytes(loader(b"", offset0=len(data)) + b"Inno Setup Setup Data (")

    with pytest.raises(unfit.UnfitError, match="truncated"):
        unfit.read_setup_header(setup)


def test_a_setup_header_ending_inside_a_chunk_crc_is_rejected(tmp_path: Path) -> None:
    payload = b"x" * unfit.SETUP_CHUNK_SIZE
    block = struct.pack("<I", zlib.crc32(payload)) + payload + b"\x01\x02"
    setup = tmp_path / "setup.exe"
    setup.write_bytes(loader(setup_data(block)))

    with pytest.raises(unfit.UnfitError, match="ends inside a chunk"):
        unfit.read_setup_header(setup)


def test_the_loader_table_is_found_after_a_false_match(tmp_path: Path) -> None:
    payload = b"plain header"
    block = struct.pack("<I", zlib.crc32(payload)) + payload
    setup = tmp_path / "setup.exe"
    setup.write_bytes(loader(setup_data(block), decoy=LOADER_MAGIC + bytes(32)))

    assert unfit.read_setup_header(setup) == payload


def test_lzma_options_liblzma_rejects_are_reported() -> None:
    payload = bytes([8]) + struct.pack("<I", 1 << 16) + b"\x00" * 16

    with pytest.raises(unfit.UnfitError, match="does not decompress"):
        unfit.decode_lzma1(payload)


def test_a_setup_header_that_decompresses_too_far_is_rejected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(unfit, "SETUP_HEADER_LIMIT", 1000)
    lzma_filter = {"id": lzma.FILTER_LZMA1, "lc": 3, "lp": 0, "pb": 2}
    compressed = lzma.compress(bytes(5000), lzma.FORMAT_RAW, filters=[lzma_filter])
    payload = bytes([93]) + struct.pack("<I", 1 << 16) + compressed

    with pytest.raises(unfit.UnfitError, match="more than 1000 bytes"):
        unfit.decode_lzma1(payload)


@pytest.mark.skipif(os.name != "posix", reason="process groups are POSIX")
def test_a_failing_output_handler_stops_the_child(tmp_path: Path) -> None:
    pid_file = tmp_path / "child.pid"
    child = (
        "import os, time, pathlib; "
        f"pathlib.Path({str(pid_file)!r}).write_text(str(os.getpid())); "
        "print('started', flush=True); time.sleep(60)"
    )

    def fail(_line: str) -> None:
        raise RuntimeError("handler broke")

    with pytest.raises(RuntimeError, match="handler broke"):
        unfit.run_streaming(
            [sys.executable, "-c", child],
            tmp_path / "run.log",
            echo=False,
            on_line=fail,
        )

    with pytest.raises(ProcessLookupError):
        os.kill(int(pid_file.read_text()), 0)


def test_a_destination_that_holds_the_pack_is_rejected(tmp_path: Path) -> None:
    pack = tmp_path / "downloads/pack"
    pack.mkdir(parents=True)

    with pytest.raises(unfit.UnfitError, match="pack is inside the destination"):
        unfit.check_destination(pack, tmp_path / "downloads", overwrite=True)


def test_tool_cleanup_keeps_entries_that_were_there_before(tmp_path: Path) -> None:
    (tmp_path / "tools").mkdir()
    (tmp_path / "helpers").mkdir()
    (tmp_path / "rpf.exe").write_bytes(b"tool")
    (tmp_path / "x.exe").write_bytes(b"tool")
    (tmp_path / "_Redist").mkdir()
    (tmp_path / "_Redist/fitgirl.md5").write_text("")
    folders = unfit.find_tool_dirs(tmp_path, {"tools", "helpers"})
    files = unfit.find_tool_files(tmp_path, {"rpf.exe", "x.exe"})

    unfit.remove_tool_dirs(tmp_path, folders, files, frozenset({"tools", "rpf.exe"}))

    assert (tmp_path / "tools").is_dir()
    assert (tmp_path / "rpf.exe").is_file()
    assert not (tmp_path / "helpers").exists()
    assert not (tmp_path / "x.exe").exists()


def test_temp_folder_cleanup_keeps_folders_that_were_there_before(
    tmp_path: Path,
) -> None:
    (tmp_path / "work/work").mkdir(parents=True)
    (tmp_path / "work/work/build01.bat").write_text("rem nothing\r\n")
    (tmp_path / "_Redist").mkdir()
    (tmp_path / "_Redist/fitgirl.md5").write_text("")

    unfit.remove_temp_folders(tmp_path, None, frozenset({"work"}))

    assert (tmp_path / "work/work/build01.bat").is_file()


def test_finish_and_dry_run_cannot_be_combined(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as raised:
        unfit.main(["--finish", str(tmp_path), "--dry-run"])

    assert raised.value.code == 2
    assert "not allowed with argument" in capsys.readouterr().err


def test_quiet_and_verbose_cannot_be_combined(tmp_path: Path) -> None:
    with pytest.raises(SystemExit):
        unfit.parse_args([str(tmp_path), "-q", "-v"])
