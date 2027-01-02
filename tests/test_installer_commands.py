"""Tests for replaying helper commands that the install script runs itself."""

from __future__ import annotations

import hashlib
import io
import lzma
import os
import shutil
import struct
import zipfile
import zlib
from collections.abc import Callable, Sequence
from pathlib import Path

import pytest

import unfit

pytestmark = pytest.mark.skipif(
    os.name != "posix", reason="the fake wine binary is a POSIX script"
)

# Stand-in for wine: x5.exe behaves like hpatchz (NEW = OLD + DIFF, refusing
# to overwrite NEW), x5n.exe writes the NAME=TEXT lines of DIFF as files into
# folder NEW (a copy of OLD), x2n.exe appends DATA and MAP to TARGET in place,
# x2.exe appends PATCH to TARGET in place, fgpack.exe -w -r appends the files
# of a folder to an archive in place,
# builder.exe joins TARGET.sml, TARGET.map and inner\*, the extractor unpacks
# each *.bin (a zip here) and copies an installer file, as the real one does,
# and winepath maps Linux paths to drive Z:.
FAKE_WINE = r"""#!/usr/bin/env python3
import shutil
import sys
import zipfile
from pathlib import Path

def unix(path):
    return Path(path[2:].replace("\\", "/"))

args = sys.argv[1:]
if args == ["--version"]:
    print("wine-11.0 (fake)")
    raise SystemExit(0)
tool = args[0].replace("\\", "/").rsplit("/", 1)[-1].lower()
operands = [unix(arg) for arg in args[1:] if not arg.startswith("-")]
if tool == "winepath.exe":
    print("Z:" + args[2].replace("/", "\\"))
elif tool == "x5.exe":
    old, diff, new = operands
    if diff.read_bytes() == b"BAD":
        print("WARNING: radv is not a conformant Vulkan implementation, testing")
        print("0024:fixme:winediag:loader_init wine-staging is a testing version")
        print("is hdiff file? getCompressedDiffInfo() ERROR!")
        print("")
        print("hpatchz time: 0.000 s")
        raise SystemExit(9)
    if new.exists():
        print("out file already exists")
        raise SystemExit(1)
    new.write_bytes(old.read_bytes() + diff.read_bytes())
elif tool == "x5n.exe":
    old, diff, new = operands
    if new.exists() and new != old and "-f" not in args:
        print("out dir already exists")
        raise SystemExit(1)
    if new != old:
        shutil.copytree(old, new, ignore=shutil.ignore_patterns(diff.name, new.name))
    for line in diff.read_text().splitlines():
        name, _, content = line.partition("=")
        (new / name).write_text(content)
elif tool == "x2n.exe":
    target, data, index = operands
    with target.open("ab") as handle:
        handle.write(data.read_bytes() + index.read_bytes())
elif tool == "x2.exe":
    target, patch = operands
    if patch.read_bytes() == b"BAD":
        print("x2: bad patch")
        raise SystemExit(2)
    target.write_bytes(target.read_bytes() + patch.read_bytes())
elif tool == "fgpack.exe":
    script, archive, folder = operands
    files = sorted(path for path in folder.rglob("*") if path.is_file())
    archive.write_bytes(archive.read_bytes() + b"".join(p.read_bytes() for p in files))
elif tool == "builder.exe":
    (target,) = operands
    pieces = sorted((Path.cwd() / "inner").iterdir())
    parts = [Path(f"{target}.sml"), Path(f"{target}.map"), *pieces]
    target.write_bytes(b"".join(part.read_bytes() for part in parts))
elif tool == "fitgirl-extractor.exe":
    staging, dest = Path(args[1]), Path(args[args.index("-d") + 1])
    for volume in sorted(staging.glob("*.bin")):
        with zipfile.ZipFile(volume.resolve()) as archive:
            archive.extractall(dest)
    (dest / "_Redist").mkdir(parents=True, exist_ok=True)
    (dest / "_Redist/Speech.addon").write_bytes(b"installer copy")
    (dest / ".fgtmp").mkdir(exist_ok=True)
    (dest / ".fgtmp/arc.ini").write_text("work file")
else:
    raise SystemExit(f"unexpected tool {tool}")
"""

# Stand-in for innoextract: writes a stub for every --include into --output-dir,
# and lists a few entries for --list.
FAKE_INNOEXTRACT = r"""#!/usr/bin/env python3
import sys
from pathlib import Path

args = sys.argv[1:]
if "--list" in args:
    for name in ("x5.exe", "x5n.exe", "x2n.exe", "x2.exe"):
        print(f' - "tmp/{name}" [temp]')
    print(' - "tmp/_Redist/builder.exe"')
    print(' - "app/_Redist/Speech.addon"')
    raise SystemExit(0)
output = Path(args[args.index("--output-dir") + 1])
for position, argument in enumerate(args):
    if argument == "--include":
        target = output / args[position + 1]
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"stub")
"""

PAKS = "{app}\\Game\\Paks\\"
SCRIPT = [
    "Preparing installation...",
    "{tmp}\\",
    "/C ",
    "{tmp}\\fnr.exe",
    " arc.ini fgrplc -1",
    "{cmd}",
    PAKS,
    "{src}\\fg-02.bin",
    PAKS,
    "/C ",
    "{tmp}\\x5.exe",
    " -s-2g 1.fgpack Game.pak.x5 Game.pak&&del 1.fgpack Game.pak.x5",
    "{cmd}",
    PAKS,
    "/C ",
    "{tmp}\\x5.exe",
    " -s-2g 2.fgpack Game.pak.x2d_a.x5 Game.pak.x2d_a&&del 2.fgpack Game.pak.x2d_a.x5",
    "{cmd}",
    PAKS,
    "/C ",
    "{tmp}\\x2n.exe",
    " Game.pak Game.pak.x2d_a Game.pak.x2m_a&&del Game.pak.x2d_a&&del Game.pak.x2m_a",
    "{cmd}",
]
PIECES = {
    "1.fgpack": b"OLD1",
    "Game.pak.x5": b"DIFF1",
    "2.fgpack": b"OLD2",
    "Game.pak.x2d_a.x5": b"DIFF2",
    "Game.pak.x2m_a": b"MAP",
}
FULL_PAK = b"OLD1DIFF1OLD2DIFF2MAP"
LOADER_MAGIC = b"rDlPtS\xcd\xe6\xd7\x7b\x0b\x2a"
STRING_TYPE = 0x11
FILLER = b"\x03\x00\x16\x00\x00\x60\x05\x28\x00\x00\x00\x04\x04"


def compiled_script(literals: Sequence[str]) -> bytes:
    """Encode literals the way PascalScript stores constants, between opcodes."""
    parts = [b"IFPS\x17\x00\x00\x00"]
    for literal in literals:
        body = literal.encode("cp1252")
        parts.append(FILLER + struct.pack("<BII", 1, STRING_TYPE, len(body)) + body)
    return b"".join(parts) + FILLER


def setup_exe(literals: Sequence[str]) -> bytes:
    """Build a minimal Inno Setup 5.5 installer whose header holds ``literals``."""
    header = b"setup header fields" + compiled_script(literals)
    lzma_filter = {"id": lzma.FILTER_LZMA1, "lc": 3, "lp": 0, "pb": 2}
    lzma_filter["dict_size"] = 1 << 16
    compressed = lzma.compress(header, lzma.FORMAT_RAW, filters=[lzma_filter])
    payload = bytes([93]) + struct.pack("<I", 1 << 16) + compressed
    block = b"".join(
        struct.pack("<I", zlib.crc32(payload[offset : offset + 4096]))
        + payload[offset : offset + 4096]
        for offset in range(0, len(payload), 4096)
    )
    sizes = struct.pack("<IB", len(block), 1)
    setup_data = (
        b"Inno Setup Setup Data (5.5.0) (u)".ljust(64, b"\0")
        + struct.pack("<I", zlib.crc32(sizes))
        + sizes
        + block
    )
    stub = b"MZ" + bytes(254)
    offset0 = len(stub) + len(LOADER_MAGIC) + 32
    fields = struct.pack("<7I", 1, 0, 0, 0, 0, offset0, 0)
    table = LOADER_MAGIC + fields
    table += struct.pack("<I", zlib.crc32(table))
    return stub + table + setup_data


def md5(data: bytes) -> str:
    """Return the MD5 hex digest of ``data``."""
    return hashlib.md5(data).hexdigest()


def write(path: Path, data: bytes) -> Path:
    """Write bytes, creating parent folders."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def make_pack(root: Path, literals: Sequence[str] = SCRIPT) -> Path:
    """A pack folder that only holds the installer."""
    pack = root / "pack"
    write(pack / "setup.exe", setup_exe(literals))
    return pack


def make_unpacked(root: Path) -> Path:
    """An unpacked folder as fitgirl-extractor leaves it: pieces in the root."""
    dest = root / "game"
    for name, content in PIECES.items():
        write(dest / name, content)
    write(dest / "Game/Paks/other.ucas", b"other")
    manifest = (
        f"{md5(FULL_PAK)} *..\\Game\\Paks\\Game.pak\r\n"
        f"{md5(b'other')} *..\\Game\\Paks\\other.ucas\r\n"
    )
    write(dest / "_Redist/fitgirl.md5", manifest.encode())
    return dest


@pytest.fixture
def fake_innoextract(sandbox: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A fake innoextract that ``shutil.which`` finds; no other tool is on PATH."""
    tool = write(sandbox / "bin/innoextract", FAKE_INNOEXTRACT.encode())
    tool.chmod(0o755)
    monkeypatch.setattr(
        shutil, "which", lambda name: str(tool) if name == "innoextract" else None
    )
    return tool


@pytest.fixture
def fake_wine(make_wine: Callable[[str], Path], fake_innoextract: Path) -> Path:
    """A fake wine binary, with the fake innoextract installed."""
    return make_wine(FAKE_WINE)


def finish(pack: Path | None, dest: Path, wine: Path, *extra: str) -> int:
    """Run ``unfit --finish [PACK -d] DEST``."""
    target = [str(pack), "-d", str(dest)] if pack else [str(dest)]
    return unfit.main(
        ["--finish", *target, "--wine", str(wine), "--no-progress", *extra]
    )


def test_header_literals_round_trip(tmp_path: Path) -> None:
    setup = write(tmp_path / "setup.exe", setup_exe(SCRIPT))

    literals = unfit.installer_literals(unfit.read_setup_header(setup))

    assert literals == SCRIPT


def tool_commands(literals: Sequence[str]) -> list[unfit.InstallerCommand]:
    """Parse ``literals`` and return the actions, which must all be commands."""
    actions, _ = unfit.parse_installer_commands(literals)
    commands = [item for item in actions if isinstance(item, unfit.InstallerCommand)]
    assert len(commands) == len(actions), "no archive actions expected"
    return commands


def test_parse_finds_the_commands_in_order() -> None:
    commands = tool_commands(SCRIPT)
    _, others = unfit.parse_installer_commands(SCRIPT)

    assert [command.workdir for command in commands] == ["Game\\Paks"] * 3
    assert [command.chain.steps[0].tool for command in commands] == [
        "x5.exe",
        "x5.exe",
        "x2n.exe",
    ]
    assert commands[2].chain.steps[1:] == (
        unfit.Step("del", ("Game.pak.x2d_a",)),
        unfit.Step("del", ("Game.pak.x2m_a",)),
    )
    assert others == [], "tools that only touch {tmp} files are not reported"


def test_parse_reports_unknown_tools_in_the_game_folder() -> None:
    literals = [PAKS, "/C ", "{tmp}\\mystery.exe", " a.bin b.bin", "{cmd}"]

    commands, others = unfit.parse_installer_commands(literals)

    assert commands == []
    assert others == ["mystery.exe"]


def test_finish_with_the_pack_rebuilds_the_archive(
    tmp_path: Path, fake_wine: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    pack, dest = make_pack(tmp_path), make_unpacked(tmp_path)

    code = finish(pack, dest, fake_wine)
    output = capsys.readouterr().out

    assert code == 0, output
    paks = dest / "Game/Paks"
    assert (paks / "Game.pak").read_bytes() == FULL_PAK
    assert sorted(path.name for path in paks.iterdir()) == ["Game.pak", "other.ucas"]
    assert not any((dest / name).exists() for name in PIECES)
    assert not (dest / unfit.TOOL_STAGING_DIR).exists()
    assert not (dest / unfit.TRASH_DIR).exists()
    assert "replaying 3 command(s) from setup.exe" in output
    assert "3 command chain(s) ran" in output
    assert "2 ok, 0 bad, 0 missing" in output


def test_finish_twice_needs_no_tools(
    tmp_path: Path,
    fake_wine: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    pack, dest = make_pack(tmp_path), make_unpacked(tmp_path)
    assert finish(pack, dest, fake_wine) == 0
    capsys.readouterr()
    monkeypatch.setattr(shutil, "which", lambda _name: None)

    code = finish(pack, dest, fake_wine)
    output = capsys.readouterr().out

    assert code == 0, output
    assert "0 command chain(s) ran, 3 skipped" in output
    assert "2 ok, 0 bad, 0 missing" in output


def test_a_missing_optional_volume_skips_its_commands(
    tmp_path: Path, fake_wine: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    pack, dest = make_pack(tmp_path), make_unpacked(tmp_path)
    (dest / "Game.pak.x2d_a.x5").unlink()
    (dest / "Game.pak.x2m_a").unlink()

    code = finish(pack, dest, fake_wine, "--skip-verify")
    captured = capsys.readouterr()

    assert code == 0, captured.err
    assert (dest / "Game/Paks/Game.pak").read_bytes() == b"OLD1DIFF1"
    assert "1 command chain(s) ran, 2 skipped" in captured.out
    assert "setup.exe command 2: skipped" in captured.err
    assert "left 2.fgpack in place" in captured.err
    assert (dest / "2.fgpack").is_file()


def test_an_interrupted_output_is_replaced(
    tmp_path: Path, fake_wine: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    pack, dest = make_pack(tmp_path), make_unpacked(tmp_path)
    write(dest / "Game/Paks/Game.pak", b"partial")

    code = finish(pack, dest, fake_wine)

    assert code == 0, capsys.readouterr().err
    assert (dest / "Game/Paks/Game.pak").read_bytes() == FULL_PAK


def test_a_failing_helper_reports_its_own_error(
    tmp_path: Path, fake_wine: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    pack, dest = make_pack(tmp_path), make_unpacked(tmp_path)
    write(dest / "Game.pak.x5", b"BAD")

    code = finish(pack, dest, fake_wine)
    errors = capsys.readouterr().err

    assert code == 1
    assert (
        "setup.exe command 1: x5.exe exited with 9: "
        "is hdiff file? getCompressedDiffInfo() ERROR! | hpatchz time: 0.000 s"
    ) in errors
    assert "radv" not in errors
    assert (dest / "Game/Paks/1.fgpack").is_file()
    assert not (dest / "Game/Paks/Game.pak").exists()
    assert not (dest / unfit.TOOL_STAGING_DIR).exists()


def test_missing_innoextract_is_reported_before_anything_moves(
    tmp_path: Path,
    make_wine: Callable[[str], Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    pack, dest = make_pack(tmp_path), make_unpacked(tmp_path)
    wine = make_wine(FAKE_WINE)
    monkeypatch.setattr(shutil, "which", lambda _name: None)

    code = finish(pack, dest, wine)
    errors = capsys.readouterr().err

    assert code == 2
    assert "innoextract is missing" in errors
    assert f"unfit --finish {pack} -d {dest}" in errors
    assert all((dest / name).is_file() for name in PIECES)


@pytest.mark.parametrize(
    "arguments",
    [
        " -s-2g 1.fgpack Game.pak.x5 ..\\..\\Game.pak",
        " -s-2g 1.fgpack Game.pak.x5 {app}\\Game.pak",
        " -s-2g 1.fgpack Game.pak.x5 Game.pak&&copy Game.pak elsewhere.pak",
        " -s-2g -z 1.fgpack Game.pak.x5 Game.pak",
        " 1.fgpack Game.pak",
    ],
)
def test_unsupported_commands_leave_the_folder_untouched(
    tmp_path: Path,
    fake_wine: Path,
    capsys: pytest.CaptureFixture[str],
    arguments: str,
) -> None:
    script = [PAKS, "/C ", "{tmp}\\x5.exe", arguments, "{cmd}"]
    pack, dest = make_pack(tmp_path, script), make_unpacked(tmp_path)

    code = finish(pack, dest, fake_wine)
    errors = capsys.readouterr().err

    assert code == 1
    assert "post-install: not replayed" in errors
    assert all((dest / name).is_file() for name in PIECES)


def test_a_command_outside_the_game_folder_is_rejected(
    tmp_path: Path, fake_wine: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    script = ["{tmp}\\", "/C ", "{tmp}\\x5.exe", " a b c", "{cmd}"]
    pack, dest = make_pack(tmp_path, script), make_unpacked(tmp_path)

    code = finish(pack, dest, fake_wine)

    assert code == 1
    assert "runs outside the game folder" in capsys.readouterr().err


def test_finish_without_the_pack_points_at_it(
    tmp_path: Path, fake_wine: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    dest = make_unpacked(tmp_path)

    code = finish(None, dest, fake_wine)
    output = capsys.readouterr().out

    assert code == 1
    assert "1 missing" in output
    assert "unfit --finish PACK_DIR -d DIR" in output


def test_an_unreadable_installer_only_warns(
    tmp_path: Path, fake_wine: Path, caplog: pytest.LogCaptureFixture
) -> None:
    setup = write(tmp_path / "pack/setup.exe", b"stub")
    dest = make_unpacked(tmp_path)

    code = unfit.run_post_install(dest, fake_wine, setup=setup)

    assert code == 0
    assert "install script commands not checked" in caplog.text


def test_a_damaged_header_chunk_is_detected(tmp_path: Path) -> None:
    data = bytearray(setup_exe(SCRIPT))
    data[-3] ^= 0xFF
    setup = write(tmp_path / "setup.exe", bytes(data))

    with pytest.raises(unfit.UnfitError, match="fails its checksum"):
        unfit.read_setup_header(setup)


def test_hpatch_operands_skip_memory_options() -> None:
    assert unfit.hpatch_operands(["-s-2g", "-m", "old", "diff", "new"]) == (
        "old",
        "diff",
        "new",
    )


# An install script that rebuilds sound banks, unpacks a speech archive into
# its own folder, then tidies up: the shapes beyond x5.exe/x2n.exe.
AUDIO = "{app}\\Game\\Audio\\"
UNARC = ["{app}\\temp-fitgirl\\", "{tmp}\\arc.ini", "{tmp}\\unarc.dll"]
AUDIO_SCRIPT = [
    AUDIO,
    "/C ",
    "{tmp}\\_Redist\\builder.exe",
    " Music.bnk&&del Music.bnk.map&&del Music.bnk.sml&&rd /q /s inner",
    "{cmd}",
    *UNARC,
    AUDIO,
    "{src}\\fg-selective-speech.bin",
    "{app}\\temp-fitgirl",
    *UNARC,
    "{app}\\Game\\Audio\\Speech\\",
    "{app}\\Game\\Audio\\Speech.fgpack",
    "{app}\\temp-fitgirl",
    AUDIO,
    "/C ",
    "del *.fgpack",
    "{cmd}",
    "{app}\\_Redist\\",
    "/C ",
    "copy /b fitgirl.md5+*.addon&&del *.addon",
    "{cmd}",
    "{app}\\Config\\",
    "/C ",
    "move Extra.new Extra.txt",
    "{cmd}",
]
BANK = b"SML" + b"MAP" + b"PIECE1" + b"PIECE2"
SPEECH = {"line1.wem": b"hello", "sub/line2.wem": b"bye"}
EXTRA = b"1=Extra content"


def zip_bytes(files: dict[str, bytes]) -> bytes:
    """Return a zip archive holding ``files``, the fake extractor's volume format."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, data in files.items():
            archive.writestr(name, data)
    return buffer.getvalue()


def make_audio_unpacked(root: Path) -> Path:
    """An unpacked folder before the audio script's post-install steps."""
    dest = root / "game"
    audio = dest / "Game/Audio"
    write(audio / "Music.bnk.sml", b"SML")
    write(audio / "Music.bnk.map", b"MAP")
    write(audio / "inner/0001.fga", b"PIECE1")
    write(audio / "inner/0002.fga", b"PIECE2")
    write(audio / "Speech.fgpack", zip_bytes(SPEECH))
    write(audio / "000.fgpack", b"patch base")
    write(dest / "Config/Extra.new", EXTRA)
    write(dest / "Config/Extra.txt", b"")
    manifest = (
        f"{md5(BANK)} *..\\Game\\Audio\\Music.bnk\r\n"
        f"{md5(EXTRA)} *..\\Config\\Extra.txt\r\n"
    )
    write(dest / "_Redist/fitgirl.md5", manifest.encode())
    addon = "".join(
        f"{md5(data)} *..\\Game\\Audio\\Speech\\{name.replace('/', chr(92))}\r\n"
        for name, data in SPEECH.items()
    )
    write(dest / "_Redist/Speech.addon", addon.encode())
    return dest


def finish_audio(
    pack: Path, dest: Path, wine: Path, extractor: Path, *extra: str
) -> int:
    """Run ``unfit --finish PACK -d DEST`` with a given extractor."""
    return finish(pack, dest, wine, "--extractor", str(extractor), *extra)


def test_parse_reads_builder_archives_and_shell_commands() -> None:
    actions, others = unfit.parse_installer_commands(AUDIO_SCRIPT)

    builder, volume, speech, delete, merge, rename = actions
    assert volume == unfit.VolumeUnpack(
        "setup.exe fg-selective-speech.bin", "fg-selective-speech.bin", "Game\\Audio"
    )
    assert isinstance(builder, unfit.InstallerCommand)
    assert builder.workdir == "Game\\Audio"
    assert builder.chain.steps == (
        unfit.Step("builder.exe", ("Music.bnk",), "_Redist\\builder.exe"),
        unfit.Step("del", ("Music.bnk.map",)),
        unfit.Step("del", ("Music.bnk.sml",)),
        unfit.Step("rd", ("inner",)),
    )
    assert speech == unfit.ArchiveUnpack(
        "setup.exe command 2", "Game\\Audio\\Speech.fgpack", "Game\\Audio\\Speech"
    ), "the volume unpacked from {src} is the extractor's job"
    assert isinstance(delete, unfit.InstallerCommand)
    assert delete.chain.steps == (unfit.Step("del", ("*.fgpack",)),)
    assert isinstance(merge, unfit.InstallerCommand)
    assert merge.workdir == "_Redist"
    assert merge.chain.steps == (
        unfit.Step("copy", ("fitgirl.md5", "*.addon", "fitgirl.md5")),
        unfit.Step("del", ("*.addon",)),
    )
    assert isinstance(rename, unfit.InstallerCommand)
    assert rename.chain.steps == (unfit.Step("move", ("Extra.new", "Extra.txt")),)
    assert others == []


def test_parse_reports_shell_commands_it_does_not_replay() -> None:
    literals = [
        AUDIO,
        "/C ",
        "ren a.txt b.txt",
        "{cmd}",
        "{tmp}\\",
        "/C ",
        "x",
        "{cmd}",
    ]

    actions, others = unfit.parse_installer_commands(literals)

    assert actions == []
    assert others == ["ren a.txt b.txt"], "commands in {tmp} are not reported"


@pytest.mark.parametrize(
    "command",
    [
        "del ..\\outside.txt",
        "del sub*\\file.txt",
        "move a.txt *.txt",
        "copy /a a.txt+b.txt c.txt",
        "copy a.txt",
        "rd /q /s *",
    ],
)
def test_unsafe_shell_commands_are_rejected(command: str) -> None:
    literals = [AUDIO, "/C ", command, "{cmd}"]

    with pytest.raises(unfit.UnfitError, match="setup.exe command 1"):
        unfit.parse_installer_commands(literals)


def test_finish_rebuilds_banks_unpacks_archives_and_tidies_up(
    tmp_path: Path,
    fake_wine: Path,
    extractor_stub: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    pack, dest = make_pack(tmp_path, AUDIO_SCRIPT), make_audio_unpacked(tmp_path)

    code = finish_audio(pack, dest, fake_wine, extractor_stub)
    output = capsys.readouterr().out

    assert code == 0, output
    audio = dest / "Game/Audio"
    assert (audio / "Music.bnk").read_bytes() == BANK
    assert sorted(path.name for path in audio.iterdir()) == ["Music.bnk", "Speech"]
    for name, data in SPEECH.items():
        assert (audio / "Speech" / name).read_bytes() == data
    assert not (audio / "Speech/_Redist").exists(), "installer files are left out"
    assert sorted(path.name for path in (dest / "_Redist").iterdir()) == ["fitgirl.md5"]
    assert (dest / "Config/Extra.txt").read_bytes() == EXTRA
    assert not (dest / "Config/Extra.new").exists()
    for scratch in (unfit.ARCHIVE_SCRATCH_DIR, unfit.TOOL_STAGING_DIR, unfit.TRASH_DIR):
        assert not (dest / scratch).exists()
    assert "replaying 5 command(s) from setup.exe" in output
    assert "unpacked Speech.fgpack, 2 file(s) into Game\\Audio\\Speech" in output
    assert "5 command chain(s) ran" in output
    assert "4 ok, 0 bad, 0 missing" in output


def test_finish_twice_skips_the_audio_steps(
    tmp_path: Path,
    fake_wine: Path,
    extractor_stub: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    pack, dest = make_pack(tmp_path, AUDIO_SCRIPT), make_audio_unpacked(tmp_path)
    assert finish_audio(pack, dest, fake_wine, extractor_stub) == 0
    capsys.readouterr()
    monkeypatch.setattr(shutil, "which", lambda _name: None)

    code = finish_audio(pack, dest, fake_wine, extractor_stub)
    output = capsys.readouterr().out

    assert code == 0, output
    assert "0 command chain(s) ran, 5 skipped" in output
    assert "4 ok, 0 bad, 0 missing" in output


def test_a_missing_archive_is_skipped(
    tmp_path: Path,
    fake_wine: Path,
    extractor_stub: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    pack, dest = make_pack(tmp_path, AUDIO_SCRIPT), make_audio_unpacked(tmp_path)
    (dest / "Game/Audio/Speech.fgpack").unlink()

    code = finish_audio(pack, dest, fake_wine, extractor_stub, "--skip-verify")
    output = capsys.readouterr().out

    assert code == 0, output
    assert "4 command chain(s) ran, 1 skipped" in output
    assert not (dest / "Game/Audio/Speech").exists()


def leave_out_speech(pack: Path, dest: Path) -> None:
    """Make the speech volume one that is listed but was not downloaded."""
    (dest / "Game/Audio/Speech.fgpack.x5").unlink(missing_ok=True)
    for path in dest.rglob("*.fgpack"):
        path.unlink()
    listing = f"{md5(b'volume')} *..\\fg-selective-speech.bin\r\n"
    write(pack / "MD5/fitgirl-bins.md5", listing.encode())


def test_files_of_a_volume_left_out_are_not_missing(
    tmp_path: Path,
    fake_wine: Path,
    extractor_stub: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    pack, dest = make_pack(tmp_path, AUDIO_SCRIPT), make_audio_unpacked(tmp_path)
    leave_out_speech(pack, dest)

    first = finish_audio(pack, dest, fake_wine, extractor_stub)
    output = capsys.readouterr().out
    second = unfit.main([str(dest), "--finish", "--wine", str(fake_wine)])

    assert first == 0, output
    assert "not installed: 2 file(s) of optional volumes (Speech.addon)" in output
    assert "verified 2 files: 2 ok, 0 bad, 0 missing" in output
    assert second == 0, "the checksum list no longer names them"


def test_a_volume_that_is_partly_there_still_misses_files(
    tmp_path: Path,
    fake_wine: Path,
    extractor_stub: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    pack, dest = make_pack(tmp_path, AUDIO_SCRIPT), make_audio_unpacked(tmp_path)
    leave_out_speech(pack, dest)
    name, data = next(iter(SPEECH.items()))
    write(dest / "Game/Audio/Speech" / name, data)

    code = finish_audio(pack, dest, fake_wine, extractor_stub)
    output = capsys.readouterr().out

    assert code == 1
    assert "not installed" not in output
    assert "3 ok, 0 bad, 1 missing" in output


def test_a_list_named_after_an_unpacked_volume_does_not_count(tmp_path: Path) -> None:
    for name in ("German.addon", "ger.addon", "fra.addon", "extras.addon"):
        write(tmp_path / "_Redist" / name, f"{md5(b'x')} *..\\{name}.pak".encode())
    optional = unfit.OptionalVolumes(
        unpacked=("fg-optional-german-vo.bin",), skipped=("fg-optional-french-vo.bin",)
    )

    addons = unfit.left_out_addons(tmp_path, optional)

    assert addons == {
        "fra.addon": frozenset({"fra.addon.pak"}),
        "extras.addon": frozenset({"extras.addon.pak"}),
    }


def test_an_archive_without_an_extractor_fails_before_unpacking(
    tmp_path: Path, fake_wine: Path, caplog: pytest.LogCaptureFixture
) -> None:
    pack, dest = make_pack(tmp_path, AUDIO_SCRIPT), make_audio_unpacked(tmp_path)

    code = unfit.run_post_install(dest, fake_wine, setup=pack / "setup.exe")

    assert code == 1
    assert "unpacking Game\\Audio\\Speech.fgpack needs fitgirl-extractor" in caplog.text
    assert (dest / "Game/Audio/Speech.fgpack").is_file()
    assert (dest / "Game/Audio/Music.bnk").is_file(), "earlier commands still ran"


def copy_script(command: str) -> list[str]:
    """A script with one ``copy`` (the ``{tmp}`` literal marks the string type)."""
    return ["{tmp}\\", AUDIO, "/C ", command, "{cmd}"]


def test_copy_joins_its_sources_into_the_target(
    tmp_path: Path, fake_wine: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    pack = make_pack(tmp_path, copy_script("copy /b a.txt+b*.txt c.txt"))
    dest = tmp_path / "game"
    write(dest / "Game/Audio/a.txt", b"A")
    write(dest / "Game/Audio/b2.txt", b"B2")
    write(dest / "Game/Audio/B1.txt", b"B1")

    code = finish(pack, dest, fake_wine, "--skip-verify")

    assert code == 0, capsys.readouterr().err
    assert (dest / "Game/Audio/c.txt").read_bytes() == b"AB1B2"


def test_copy_with_a_source_matching_nothing_fails(tmp_path: Path) -> None:
    dest = tmp_path / "game"
    write(dest / "Game/Audio/a.txt", b"A")
    context = unfit.PostInstallContext(dest, dest, Path("wine"), Path("xdelta3"), "Z:")
    runner = unfit.ChainRunner(context, dest / "Game/Audio", dest / unfit.TRASH_DIR)
    (command,) = tool_commands(copy_script("copy /b a.txt+*.addon a.txt"))

    with pytest.raises(unfit.UnfitError, match=r"copy: no file matches \*\.addon"):
        runner.run(command.chain)
    assert (dest / "Game/Audio/a.txt").read_bytes() == b"A"


# An install script that starts a build script in a folder it names, then
# re-imports a folder into an archive and patches that archive in place.
PAKS_DIR = "{app}\\Game\\Paks\\"
PAKS_SCRIPT = [
    "{tmp}\\",
    PAKS_DIR,
    "{tmp}\\work\\build01.bat",
    PAKS_DIR,
    "/C ",
    "{tmp}\\work\\fgpack.exe",
    " -w -r Patch.pak DLC.pak DLC&&rd /q /s DLC&&del Patch.pak",
    "{cmd}",
    PAKS_DIR,
    "/C ",
    "{tmp}\\x2.exe",
    " DLC.pak DLC.pak.x2&&del DLC.pak.x2",
    "{cmd}",
]
PAKS_BUILD01 = (
    ":s1\n"
    '"fitgirl2-path\\work\\countdown.exe" 1\n'
    "if not exist 001.pak goto s1\n"
    '"fitgirl2-path\\work\\x5.exe" -s-1g 001.pak 001.pak.x5 001.pak_'
    "&&del 001.pak.x5&&move 001.pak_ 001.pak\n"
    'move "001.pak" "Final_0001.pak"\n'
)
FINAL_PAK = b"OLD" + b"DIFF"
DLC_PAK = b"HEAD" + b"A" + b"B" + b"X2"


def make_paks_unpacked(root: Path, x2_patch: bytes = b"X2") -> Path:
    """An unpacked folder before the build script, re-import and x2 patch."""
    dest = root / "game"
    for folder in ("Game/Paks", "Game/Other"):
        write(dest / folder / "001.pak", b"OLD")
        write(dest / folder / "001.pak.x5", b"DIFF")
    paks = dest / "Game/Paks"
    write(paks / "Patch.pak", b"bms script")
    write(paks / "DLC.pak", b"HEAD")
    write(paks / "DLC/a.uasset", b"A")
    write(paks / "DLC/sub/b.uexp", b"B")
    write(paks / "DLC.pak.x2", x2_patch)
    work = dest / "work/work"
    for tool in ("x5.exe", "countdown.exe", "fgpack.exe"):
        write(work / tool, b"stub")
    write(work / "build01.bat", PAKS_BUILD01.replace("\n", "\r\n").encode())
    manifest = (
        f"{md5(FINAL_PAK)} *..\\Game\\Paks\\Final_0001.pak\r\n"
        f"{md5(DLC_PAK)} *..\\Game\\Paks\\DLC.pak\r\n"
    )
    write(dest / "_Redist/fitgirl.md5", manifest.encode())
    return dest


def test_parse_reads_a_build_script_and_its_folder() -> None:
    actions, others = unfit.parse_installer_commands(PAKS_SCRIPT)

    script, reimport, patch = actions
    assert script == unfit.BuildScriptRun(
        "setup.exe command 1", "Game\\Paks", "build01.bat"
    )
    assert isinstance(reimport, unfit.InstallerCommand)
    assert reimport.chain.steps[0] == unfit.Step(
        "fgpack.exe", ("-w", "-r", "Patch.pak", "DLC.pak", "DLC"), "work\\fgpack.exe"
    )
    assert isinstance(patch, unfit.InstallerCommand)
    assert patch.chain.steps[0].tool == "x2.exe"
    assert others == []


def test_finish_runs_the_script_in_its_folder_and_patches_in_place(
    tmp_path: Path, fake_wine: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    pack, dest = make_pack(tmp_path, PAKS_SCRIPT), make_paks_unpacked(tmp_path)

    code = finish(pack, dest, fake_wine)
    output = capsys.readouterr().out

    assert code == 0, output
    paks = dest / "Game/Paks"
    assert (paks / "Final_0001.pak").read_bytes() == FINAL_PAK
    assert (paks / "DLC.pak").read_bytes() == DLC_PAK
    assert sorted(path.name for path in paks.iterdir()) == ["DLC.pak", "Final_0001.pak"]
    other = dest / "Game/Other"
    assert sorted(path.name for path in other.iterdir()) == ["001.pak", "001.pak.x5"]
    assert "post-install: replaying build01.bat" not in output, "named scripts wait"
    assert "setup.exe command 1: build01.bat in Game\\Paks" in output
    assert "2 ok, 0 bad, 0 missing" in output


def test_finish_twice_skips_the_script_and_the_in_place_tools(
    tmp_path: Path,
    fake_wine: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    pack, dest = make_pack(tmp_path, PAKS_SCRIPT), make_paks_unpacked(tmp_path)
    assert finish(pack, dest, fake_wine) == 0
    capsys.readouterr()
    monkeypatch.setattr(shutil, "which", lambda _name: None)

    code = finish(pack, dest, fake_wine)
    output = capsys.readouterr().out

    assert code == 0, output
    assert "0 command chain(s) ran, 3 skipped" in output
    assert (dest / "Game/Paks/DLC.pak").read_bytes() == DLC_PAK


def test_a_failing_in_place_tool_leaves_its_target_as_it_was(
    tmp_path: Path, fake_wine: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    pack = make_pack(tmp_path, PAKS_SCRIPT)
    dest = make_paks_unpacked(tmp_path, x2_patch=b"BAD")

    code = finish(pack, dest, fake_wine)
    errors = capsys.readouterr().err

    assert code == 1
    assert "setup.exe command 3: x2.exe exited with 2: x2: bad patch" in errors
    paks = dest / "Game/Paks"
    assert (paks / "DLC.pak").read_bytes() == b"HEAD" + b"A" + b"B"
    assert (paks / "DLC.pak.x2").is_file()
    assert not list(paks.glob("*.unfit-work"))


def test_reimport_needs_both_switches() -> None:
    with pytest.raises(unfit.UnfitError, match="-w -r SCRIPT ARCHIVE DIR"):
        unfit.reimport_operands(["-w", "Patch.pak", "DLC.pak", "DLC"])


def test_clone_file_copies_the_content(tmp_path: Path) -> None:
    source = write(tmp_path / "source.bin", bytes(range(256)) * 300)

    unfit.clone_file(source, tmp_path / "copy.bin")

    assert (tmp_path / "copy.bin").read_bytes() == source.read_bytes()


# Folder patches: one in place, one into a new folder.
FOLDER_SCRIPT = [
    "{tmp}\\",
    "{app}\\Game\\Data\\",
    "/C ",
    "{tmp}\\x5n.exe",
    " -s-2g -f . data.x5n .&&del data.x5n",
    "{cmd}",
    "{app}\\",
    "/C ",
    "{tmp}\\x5n.exe",
    " -s-2g . inner.x5n new&&del inner.x5n",
    "{cmd}",
]


def make_folder_unpacked(root: Path) -> Path:
    """An unpacked folder before both folder patches."""
    dest = root / "game"
    write(dest / "Game/Data/keep.dat", b"same")
    write(dest / "Game/Data/data.x5n", b"changed.dat=new text")
    write(dest / "inner.x5n", b"extra.dat=added")
    manifest = (
        f"{md5(b'same')} *..\\Game\\Data\\keep.dat\r\n"
        f"{md5(b'new text')} *..\\Game\\Data\\changed.dat\r\n"
        f"{md5(b'added')} *..\\new\\extra.dat\r\n"
    )
    write(dest / "_Redist/fitgirl.md5", manifest.encode())
    return dest


def test_finish_applies_folder_patches(
    tmp_path: Path, fake_wine: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    pack, dest = make_pack(tmp_path, FOLDER_SCRIPT), make_folder_unpacked(tmp_path)

    code = finish(pack, dest, fake_wine)
    output = capsys.readouterr().out

    assert code == 0, output
    data = dest / "Game/Data"
    assert sorted(path.name for path in data.iterdir()) == ["changed.dat", "keep.dat"]
    assert (dest / "new/extra.dat").read_bytes() == b"added"
    assert not (dest / "inner.x5n").exists()
    assert "3 ok, 0 bad, 0 missing" in output


def test_a_new_folder_left_by_an_interrupted_patch_is_replaced(
    tmp_path: Path, fake_wine: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    pack, dest = make_pack(tmp_path, FOLDER_SCRIPT), make_folder_unpacked(tmp_path)
    write(dest / "new/partial.dat", b"half")

    code = finish(pack, dest, fake_wine)

    assert code == 0, capsys.readouterr().out
    assert not (dest / "new/partial.dat").exists()


@pytest.mark.parametrize(
    "arguments",
    [
        " -s-2g . data.x5n .",
        " -s-2g -f . data.x5n ..\\elsewhere",
        " -s-2g -z . data.x5n new",
        " -f . data.x5n",
    ],
)
def test_unsupported_folder_patches_are_rejected(arguments: str) -> None:
    literals = [*FOLDER_SCRIPT[:4], arguments, "{cmd}"]

    with pytest.raises(unfit.UnfitError, match="x5n.exe"):
        unfit.parse_installer_commands(literals)


# Optional voice volumes that each hold "inner.x5n": the script unpacks one,
# patches the game folder into "new" with it, and a batch file from a {tmp}
# volume moves the result into place. The extractor unpacked every volume up
# front, so only the last inner.x5n is left. Volume c is not in the pack.
VOICES = ("c", "a", "b")
VOICE_SCRIPT = [
    "{tmp}\\",
    *UNARC[1:],
    "mover",
    "{tmp}\\",
    "{src}\\fg-06.bin",
]
for _voice in VOICES:
    VOICE_SCRIPT += [
        *UNARC,
        "{app}\\",
        f"{{src}}\\fg-optional-{_voice}-vo.bin",
        "{app}\\temp-fitgirl",
        "{app}\\",
        "/C ",
        "{tmp}\\x5n.exe",
        " -s-2g . inner.x5n new&&del inner.x5n",
        "{cmd}",
        "{app}\\",
        "/C call ",
        "{tmp}\\mover.bat",
        "{cmd}",
    ]
MOVER = "@echo off\r\nmove new\\Data\\*.stream Data\r\nrd /q /s new\r\n"


def make_voice_pack(root: Path) -> tuple[Path, Path]:
    """The pack with voice volumes a and b, and the folder the extractor left."""
    pack = make_pack(root, VOICE_SCRIPT)
    for voice in ("a", "b"):
        inner = zip_bytes({"inner.x5n": f"Data/{voice}.stream={voice}".encode()})
        write(pack / f"fg-optional-{voice}-vo.bin", inner)
    dest = root / "game"
    write(dest / "Data/keep.txt", b"keep")
    write(dest / "inner.x5n", b"Data/b.stream=b")
    write(dest / "mover/mover.bat", MOVER.encode())
    manifest = "".join(
        f"{md5(data)} *..\\Data\\{name}\r\n"
        for name, data in (
            ("keep.txt", b"keep"),
            ("a.stream", b"a"),
            ("b.stream", b"b"),
        )
    )
    write(dest / "_Redist/fitgirl.md5", manifest.encode())
    return pack, dest


def test_parse_reads_volume_unpacks_and_batch_calls() -> None:
    actions, others = unfit.parse_installer_commands(VOICE_SCRIPT)

    assert actions[0] == unfit.TempVolumeUnpack(
        "setup.exe fg-06.bin", "fg-06.bin", "mover"
    )
    assert actions[1] == unfit.VolumeUnpack(
        "setup.exe fg-optional-c-vo.bin", "fg-optional-c-vo.bin", ""
    )
    assert actions[3] == unfit.BatchCall("setup.exe command 2", "", "mover.bat")
    assert unfit.count_commands(actions) == 6
    assert others == []


def test_finish_unpacks_each_voice_volume_before_its_patch(
    tmp_path: Path,
    fake_wine: Path,
    extractor_stub: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    pack, dest = make_voice_pack(tmp_path)

    code = finish_audio(pack, dest, fake_wine, extractor_stub)
    output = capsys.readouterr().out

    assert code == 0, output
    assert (dest / "Data/a.stream").read_bytes() == b"a"
    assert (dest / "Data/b.stream").read_bytes() == b"b"
    assert "fg-optional-c-vo.bin is not in the pack, skipped" in output
    assert "unpacked fg-optional-a-vo.bin again into ., 1 file(s)" in output
    assert sorted(path.name for path in dest.iterdir()) == ["Data", "_Redist"]
    assert "removed the installer's temp folder(s) mover" in output
    assert "3 ok, 0 bad, 0 missing" in output


def test_a_file_every_language_patches_is_not_shared_by_their_volumes(
    tmp_path: Path, fake_wine: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    script: list[str] = []
    for language in ("eng", "ger"):
        patch = f" base.pak {language}.x5 {language}.pak&&del {language}.x5"
        script += [*UNARC, AUDIO, f"{{src}}\\fg-selective-{language}.bin"]
        script += ["{app}\\temp-fitgirl", AUDIO, "/C ", "{tmp}\\x5.exe", patch, "{cmd}"]
    pack, dest = make_pack(tmp_path, script), tmp_path / "game"
    write(dest / "Game/Audio/base.pak", b"base")
    for language in ("eng", "ger"):
        write(pack / f"fg-selective-{language}.bin", b"not unpacked again")
        write(dest / f"{language}.x5", language.encode())

    code = finish(pack, dest, fake_wine)
    output = capsys.readouterr().out

    assert code == 0, output
    assert "again into" not in output
    assert (dest / "Game/Audio/ger.pak").read_bytes() == b"baseger"
    assert not list(dest.rglob("*.x5")), "no copy of a patch stays behind"


def test_a_skipped_voice_volume_is_not_unpacked_again(
    tmp_path: Path,
    fake_wine: Path,
    extractor_stub: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    pack, dest = make_voice_pack(tmp_path)
    manifest = dest / "_Redist/fitgirl.md5"
    lines = manifest.read_text().splitlines(keepends=True)
    manifest.write_text("".join(line for line in lines if "a.stream" not in line))

    code = finish_audio(pack, dest, fake_wine, extractor_stub, "--skip-optional", "a")
    output = capsys.readouterr().out

    assert code == 0, output
    assert (dest / "Data/b.stream").read_bytes() == b"b"
    assert not (dest / "Data/a.stream").exists()
    assert "unpacked fg-optional-a-vo.bin again" not in output


def test_finish_twice_does_not_unpack_the_voices_again(
    tmp_path: Path,
    fake_wine: Path,
    extractor_stub: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    pack, dest = make_voice_pack(tmp_path)
    assert finish_audio(pack, dest, fake_wine, extractor_stub) == 0
    capsys.readouterr()

    code = finish_audio(pack, dest, fake_wine, extractor_stub)
    output = capsys.readouterr().out

    assert code == 0, output
    assert "again into" not in output
    assert "3 ok, 0 bad, 0 missing" in output


def test_a_wildcard_move_needs_a_folder(tmp_path: Path, fake_wine: Path) -> None:
    write(tmp_path / "game/new/a.stream", b"a")
    write(tmp_path / "game/Data", b"not a folder")
    context = unfit.PostInstallContext(
        root=tmp_path / "game",
        scripts_root=tmp_path / "game",
        wine=fake_wine,
        xdelta=Path("xdelta3"),
        windows_root="Z:\\game",
    )
    runner = unfit.ChainRunner(context, tmp_path / "game", tmp_path / "game/.trash")

    with pytest.raises(unfit.UnfitError, match="Data is not a folder"):
        runner.move("new\\*.stream", "Data")
    runner.move("new\\*.wem", "Data")


# A pack whose install script unpacks its tools into {tmp}, starts build01.bat
# in the game folder, calls a batch file that creates folders and moves files
# into them, then copies tails into the moved archives with raw.exe. The
# build script unpacks an archive with 7-Zip, rebuilds files with several
# helpers and joins pieces with copy /b, wildcards included.
# Stand-in for wine: fgpack.exe c prefixes "c", fgpack2.exe x unpacks a zip
# into the folder it runs in ("link" becomes a link to /), fgpack3.exe d joins
# its input and header, fgpack4.exe strips "BNK:", x5.exe is OLD + DIFF and
# x2.exe appends its patch in place.
REBUILD_WINE = r"""#!/usr/bin/env python3
import os
import sys
import zipfile
from pathlib import Path

def unix(path):
    return Path(path[2:].replace("\\", "/"))

args = sys.argv[1:]
if args == ["--version"]:
    print("wine-11.0 (fake)")
    raise SystemExit(0)
tool = args[0].replace("\\", "/").rsplit("/", 1)[-1].lower()
if tool == "winepath.exe":
    print("Z:" + args[2].replace("/", "\\"))
elif tool == "fgpack.exe":
    mode, source, target, *numbers = args[1:]
    if mode != "c" or numbers != ["256", "8", "7"]:
        raise SystemExit(f"unexpected arguments {args[1:]}")
    unix(target).write_bytes(b"c" + unix(source).read_bytes())
elif tool == "fgpack2.exe":
    mode, archive = args[1:]
    if mode != "x" or any(Path.cwd().iterdir()):
        raise SystemExit("unexpected call")
    with zipfile.ZipFile(unix(archive)) as handle:
        for name in handle.namelist():
            if name == "link":
                os.symlink("/", name)
            else:
                handle.extract(name, ".")
elif tool == "fgpack3.exe":
    mode, source, header, target = args[1:]
    unix(target).write_bytes(unix(source).read_bytes() + unix(header).read_bytes())
elif tool == "fgpack4.exe":
    source, target = args[1:]
    unix(target).write_bytes(unix(source).read_bytes().removeprefix(b"BNK:"))
elif tool == "x5.exe":
    old, diff, new = (unix(arg) for arg in args[1:] if not arg.startswith("-"))
    if new.exists():
        raise SystemExit("out file already exists")
    new.write_bytes(old.read_bytes() + diff.read_bytes())
elif tool == "x2.exe":
    target, patch = (unix(arg) for arg in args[1:])
    target.write_bytes(target.read_bytes() + patch.read_bytes())
else:
    raise SystemExit(f"unexpected tool {tool}")
"""
UNARC_TMP = ["{tmp}\\arc.ini", "{tmp}\\unarc.dll"]
REBUILD_SCRIPT = [
    *UNARC_TMP,
    "work",
    "{tmp}\\",
    "{src}\\fg-03.bin",
    "{app}\\",
    "{tmp}\\work\\build01.bat",
    *UNARC_TMP,
    "mover",
    "{tmp}\\",
    "{src}\\fg-03.bin",
    "{app}\\",
    "/C call ",
    "{tmp}\\mover.bat",
    "{cmd}",
    "{app}\\",
    "/C ",
    "{tmp}\\work\\raw.exe",
    ' "packs\\one\\tail.bin" "packs\\one\\data.pak" -ioff=0 -ooff=8'
    '&&del "packs\\one\\tail.bin"',
    "{cmd}",
]
REBUILD_BUILD01 = (
    '"fitgirl2-path\\work\\fgpack2.exe" x inner.fgpack\n'
    "del inner.fgpack\n"
    ":one\n"
    '"fitgirl2-path\\work\\countdown.exe" 1\n'
    "if not exist big.fgpack goto one\n"
    '"fitgirl2-path\\work\\x5.exe" base.img one.c.x5 one.c\n'
    "del one.c.x5\n"
    "copy /b one.pak+one.c\n"
    "del one.c\n"
    '"fitgirl2-path\\work\\fgpack3.exe" d big.fgpack big.fgh big.fgr\n'
    "del big.fgh big.fgpack\n"
    '"fitgirl2-path\\work\\fgpack.exe" c big.a big.a_ 256 8 7\n'
    "del big.a\n"
    '"fitgirl2-path\\work\\x5.exe" -s-512m big.a_ big.pak.x2.x5 big.pak.x2\n'
    "del big.pak.x2.x5 big.a_\n"
    '"fitgirl2-path\\work\\x2.exe" big.pak big.pak.x2\n'
    "del big.pak.x2\n"
    '"fitgirl2-path\\work\\raw.exe" big.fgr big.pak -ioff=0 -ooff=1\n'
    "del big.fgr\n"
    '"fitgirl2-path\\work\\run.exe" " " http://example.invalid '
    '"fitgirl2-path\\work\\fitgirl01.txt" 0\n'
    "copy /b update.pak+update_*.b\n"
    "del update_*.b\n"
    "del base.img\n"
    'del "fitgirl2-path\\work\\build01.bat"\n'
)
REBUILD_LIST = "".join(
    f'cmd /c ""fitgirl2-path\\work\\fgpack4.exe" update_{number}.b '
    f'update_{number}.b_&&move update_{number}.b_ update_{number}.b"\n'
    for number in (1, 2)
)
REBUILD_MOVER = (
    'md "packs\\one\\"\n'
    'md "packs\\two\\"\n'
    'move "one.pak" "packs\\one\\data.pak"\n'
    'move "big.pak" "packs\\two\\data.pak"\n'
)
REBUILT = {
    "packs\\one\\data.pak": b"ONE" + b"IMG" + b"+C" + b"T",
    "packs\\two\\data.pak": b"B" + b"FH" + b"c" + b"A" + b"X",
    "update.pak": b"U" + b"one" + b"two",
}


def crlf(text: str) -> bytes:
    """Encode a batch file the way Windows writes it."""
    return text.replace("\n", "\r\n").encode()


def make_rebuild_unpacked(root: Path) -> Path:
    """An unpacked folder before the build script, the batch call and raw.exe."""
    dest = root / "game"
    pieces = {
        "inner.fgpack": zip_bytes({"base.img": b"IMG", "one.c.x5": b"+C"}),
        "base.img": b"STALE",
        "one.pak": b"ONE",
        "big.fgpack": b"F",
        "big.fgh": b"H",
        "big.a": b"A",
        "big.pak.x2.x5": b"X",
        "big.pak": b"BIG",
        "update.pak": b"U",
        "update_1.b": b"BNK:one",
        "update_2.b": b"BNK:two",
        "packs/one/tail.bin": b"T",
    }
    for name, data in pieces.items():
        write(dest / name, data)
    work = dest / "work/work"
    for tool in ("fgpack", "fgpack2", "fgpack3", "fgpack4", "x5", "x2", "raw", "run"):
        write(work / f"{tool}.exe", b"stub")
    write(work / "countdown.exe", b"stub")
    write(work / "build01.bat", crlf(REBUILD_BUILD01))
    write(work / "fitgirl01.txt", crlf(REBUILD_LIST))
    write(dest / "mover/mover.bat", crlf(REBUILD_MOVER))
    manifest = "".join(f"{md5(data)} *..\\{name}\r\n" for name, data in REBUILT.items())
    write(dest / "_Redist/fitgirl.md5", manifest.encode())
    return dest


@pytest.fixture
def rebuild_wine(make_wine: Callable[[str], Path], fake_innoextract: Path) -> Path:
    """A fake wine binary for the rebuild tools, with the fake innoextract."""
    return make_wine(REBUILD_WINE)


def rebuild_runner(dest: Path, wine: Path) -> unfit.ChainRunner:
    """A chain runner in ``dest`` whose Windows paths the fake wine understands."""
    write(dest / "work/work/fgpack2.exe", b"stub")
    context = unfit.PostInstallContext(
        root=dest,
        scripts_root=dest / "work",
        wine=wine,
        xdelta=Path("xdelta3"),
        windows_root="Z:" + str(dest).replace("/", "\\"),
    )
    return unfit.ChainRunner(context, dest, dest / unfit.TRASH_DIR / "chain")


def left_in(dest: Path) -> list[str]:
    """Names in ``dest`` besides the tools and an empty trash folder."""
    trash = dest / unfit.TRASH_DIR
    assert not trash.exists() or not any(trash.iterdir())
    skipped = {"work", unfit.TRASH_DIR}
    return sorted(path.name for path in dest.iterdir() if path.name not in skipped)


def test_parse_reads_raw_copies_and_batch_calls() -> None:
    actions, others = unfit.parse_installer_commands(REBUILD_SCRIPT)

    assert [type(action).__name__ for action in actions] == [
        "TempVolumeUnpack",
        "BuildScriptRun",
        "TempVolumeUnpack",
        "BatchCall",
        "InstallerCommand",
    ]
    raw = actions[-1]
    assert isinstance(raw, unfit.InstallerCommand)
    assert raw.chain.steps == (
        unfit.Step(
            "raw.exe",
            ("packs\\one\\tail.bin", "packs\\one\\data.pak", "-ioff=0", "-ooff=8"),
            "work\\raw.exe",
        ),
        unfit.Step("del", ("packs\\one\\tail.bin",)),
    )
    assert others == []


def test_finish_rebuilds_moves_and_completes_the_archives(
    tmp_path: Path, rebuild_wine: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    pack, dest = make_pack(tmp_path, REBUILD_SCRIPT), make_rebuild_unpacked(tmp_path)

    code = finish(pack, dest, rebuild_wine)
    output = capsys.readouterr().out

    assert code == 0, output
    for name, data in REBUILT.items():
        assert (dest / name.replace("\\", "/")).read_bytes() == data
    assert sorted(path.name for path in dest.iterdir()) == [
        "_Redist",
        "packs",
        "update.pak",
    ]
    assert sorted(path.name for path in (dest / "packs").iterdir()) == ["one", "two"]
    assert "setup.exe command 1: build01.bat in ." in output
    assert "setup.exe command 2: mover.bat, 3 command(s)" in output
    assert "setup.exe command 3: raw.exe" in output
    assert "removed the installer's temp folder(s) work, mover" in output
    assert "3 ok, 0 bad, 0 missing" in output


def test_finish_twice_leaves_the_rebuilt_archives_alone(
    tmp_path: Path, rebuild_wine: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    pack, dest = make_pack(tmp_path, REBUILD_SCRIPT), make_rebuild_unpacked(tmp_path)
    assert finish(pack, dest, rebuild_wine) == 0
    capsys.readouterr()

    code = finish(pack, dest, rebuild_wine)
    output = capsys.readouterr().out

    assert code == 0, output
    assert "post-install: replaying" not in output
    assert "3 ok, 0 bad, 0 missing" in output


def test_a_failed_chain_removes_what_an_archive_unpacked(
    tmp_path: Path, rebuild_wine: Path
) -> None:
    dest = tmp_path / "game"
    unpacked = {"base.img": b"IMG", "new.x5": b"N", "sub/a.x5": b"A"}
    write(dest / "inner.fgpack", zip_bytes(unpacked))
    write(dest / "base.img", b"STALE")
    chain = unfit.Chain(
        "build01.bat:1",
        (
            unfit.Step("fgpack2.exe", ("x", "inner.fgpack"), "work\\fgpack2.exe"),
            unfit.Step("move", ("missing.bin", "out.bin")),
        ),
    )

    with pytest.raises(unfit.UnfitError, match="its changes were undone"):
        rebuild_runner(dest, rebuild_wine).run(chain)

    assert (dest / "base.img").read_bytes() == b"STALE"
    assert left_in(dest) == ["base.img", "inner.fgpack"]


def test_an_archive_holding_a_link_is_refused(
    tmp_path: Path, rebuild_wine: Path
) -> None:
    dest = tmp_path / "game"
    write(dest / "inner.fgpack", zip_bytes({"link": b""}))
    step = unfit.Step("fgpack2.exe", ("x", "inner.fgpack"), "work\\fgpack2.exe")

    with pytest.raises(unfit.UnfitError, match="unpacked a link"):
        rebuild_runner(dest, rebuild_wine).run(unfit.Chain("build01.bat:1", (step,)))

    assert left_in(dest) == ["inner.fgpack"]


def test_a_failed_chain_removes_the_folders_it_made(
    tmp_path: Path, rebuild_wine: Path
) -> None:
    dest = tmp_path / "game"
    write(dest / "keep/old.bin", b"old")
    chain = unfit.Chain(
        "mover.bat:1",
        (
            unfit.Step("md", ("keep\\", "new\\sub\\")),
            unfit.Step("move", ("missing.bin", "new\\sub\\out.bin")),
        ),
    )

    with pytest.raises(unfit.UnfitError, match="its changes were undone"):
        rebuild_runner(dest, rebuild_wine).run(chain)

    assert left_in(dest) == ["keep"]
    assert (dest / "keep/old.bin").read_bytes() == b"old"


def test_md_refuses_a_file_in_the_way(tmp_path: Path, rebuild_wine: Path) -> None:
    dest = tmp_path / "game"
    write(dest / "new", b"file")
    chain = unfit.Chain("mover.bat:1", (unfit.Step("md", ("new\\sub",)),))

    with pytest.raises(unfit.UnfitError, match="a file is in the way of new"):
        rebuild_runner(dest, rebuild_wine).run(chain)

    assert (dest / "new").read_bytes() == b"file"


@pytest.mark.parametrize(
    ("line", "message"),
    [
        ('"fitgirl2-path\\work\\fgpack2.exe" e inner.fgpack', "'x ARCHIVE'"),
        ('"fitgirl2-path\\work\\fgpack2.exe" x inner.fgpack 5', "'x ARCHIVE'"),
        ('"fitgirl2-path\\work\\fgpack2.exe" x ..\\inner.fgpack', "not allowed"),
        ('"fitgirl2-path\\work\\fgpack3.exe" d a.fgpack a.fgr', "'d INPUT HEADER"),
        ('"fitgirl2-path\\work\\fgpack.exe" c a.a a.a_ fast', "'c INPUT OUTPUT"),
        ('"fitgirl2-path\\work\\fgpack4.exe" a.b', "'INPUT OUTPUT'"),
        ('"fitgirl2-path\\work\\fgpack4.exe" -x a.b a.b_', "'INPUT OUTPUT'"),
        ("copy /b a.rpf+b.rpf *.rpf", "wildcards are not supported here"),
    ],
)
def test_unsupported_rebuild_commands_are_rejected(line: str, message: str) -> None:
    with pytest.raises(unfit.UnfitError, match=message):
        unfit.parse_step(line, "build01.bat:1")


def test_md_takes_exact_folders() -> None:
    with pytest.raises(unfit.UnfitError, match="wildcards are not supported here"):
        unfit.parse_shell_step('md "packs\\*\\"', "mover.bat:1")
