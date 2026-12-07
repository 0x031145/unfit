"""Tests for generic InnoSetup/FreeArc packs: plain ``*.bin`` volumes, no checksums."""

from __future__ import annotations

import os
from collections.abc import Callable
from pathlib import Path

import pytest

import unfit

pytestmark = pytest.mark.skipif(
    os.name != "posix", reason="the fake wine binary is a POSIX script"
)

FAKE_WINE = r"""#!/usr/bin/env python3
import sys
from pathlib import Path

args = sys.argv[1:]
if args == ["--version"]:
    print("wine-11.0 (fake)")
    raise SystemExit(0)
source = Path(args[1])
volumes = sorted(path.name for path in source.glob("*.bin"))
has_setup = any(path.name.lower() == "setup.exe" for path in source.iterdir())
if not volumes or not has_setup:
    print("no .bin archives selected")
    raise SystemExit(2)
if "--list" in args:
    for volume in volumes:
        print(f"==> Listing {volume}")
        print("    1 files, 1 MB unpacked, 1 MB packed")
    raise SystemExit(0)
dest = Path(args[args.index("-d") + 1])
dest.mkdir(parents=True, exist_ok=True)
for volume in volumes:
    (dest / f"{volume}.out").write_bytes((source / volume).read_bytes())
"""


@pytest.fixture
def generic_pack(sandbox: Path) -> Path:
    """A two-volume plain-bin repack with no checksum manifest."""
    pack = sandbox / "Example Game"
    pack.mkdir()
    (pack / "Setup.exe").write_bytes(b"stub")
    (pack / "data-1.bin").write_bytes(b"first")
    (pack / "data-2.bin").write_bytes(b"second")
    return pack


@pytest.fixture
def tool_args(make_wine: Callable[[str], Path], extractor_stub: Path) -> list[str]:
    """CLI flags that point unfit at the fake wine and extractor."""
    return ["--wine", str(make_wine(FAKE_WINE)), "--extractor", str(extractor_stub)]


def test_find_pack_files_accepts_plain_bin_volumes(generic_pack: Path) -> None:
    pack = unfit.find_pack_files(generic_pack)

    assert pack.setup == generic_pack / "Setup.exe"
    assert pack.volumes == (generic_pack / "data-1.bin", generic_pack / "data-2.bin")
    assert pack.volumes_manifest is None


def test_find_pack_files_prefers_fitgirl_over_generic(generic_pack: Path) -> None:
    (generic_pack / "fg-01.bin").write_bytes(b"stub")

    with pytest.raises(unfit.UnfitError, match="MD5"):
        unfit.find_pack_files(generic_pack)


def test_find_pack_files_prefers_dodi_over_generic(generic_pack: Path) -> None:
    (generic_pack / "data1.doi").write_bytes(b"stub")

    pack = unfit.find_pack_files(generic_pack)

    assert pack.volumes == (generic_pack / "data1.doi",)


def test_check_reports_that_there_are_no_checksums(generic_pack: Path) -> None:
    assert unfit.main([str(generic_pack), "--check", "--no-progress"]) == 2


def test_extracts_plain_bin_pack_without_checksums(
    sandbox: Path,
    generic_pack: Path,
    tool_args: list[str],
    capsys: pytest.CaptureFixture[str],
) -> None:
    dest = sandbox / "fresh" / "Example Game"

    code = unfit.main([str(generic_pack), "-d", str(dest), *tool_args, "--no-progress"])
    output = capsys.readouterr().out

    assert code == 0
    assert (dest / "data-1.bin.out").read_bytes() == b"first"
    assert (dest / "data-2.bin.out").read_bytes() == b"second"
    assert "volumes: no checksums in this pack" in output
