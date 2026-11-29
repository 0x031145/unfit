"""Tests for DODI packs: ``*.doi`` volumes without checksums."""

from __future__ import annotations

import os
from collections.abc import Callable
from pathlib import Path

import pytest

import unfit

pytestmark = pytest.mark.skipif(
    os.name != "posix", reason="the fake wine binary is a POSIX script"
)

# Stand-in for wine + fitgirl-extractor that, like the real extractor, only
# sees ``*.bin`` archives in the folder it is given.
FAKE_WINE = r"""#!/usr/bin/env python3
import sys
from pathlib import Path

args = sys.argv[1:]
if args == ["--version"]:
    print("wine-11.0 (fake)")
    raise SystemExit(0)
source = Path(args[1])
volumes = sorted(path.name for path in source.glob("*.bin"))
if not volumes or not (source / "setup.exe").is_file():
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
def dodi_pack(sandbox: Path) -> Path:
    """A two-volume DODI pack."""
    pack = sandbox / "Example Game"
    pack.mkdir()
    (pack / "Setup.exe").write_bytes(b"stub")
    (pack / "data1.doi").write_bytes(b"first")
    (pack / "data2.doi").write_bytes(b"second")
    return pack


@pytest.fixture
def tool_args(make_wine: Callable[[str], Path], extractor_stub: Path) -> list[str]:
    """CLI flags that point unfit at the fake wine and extractor."""
    return ["--wine", str(make_wine(FAKE_WINE)), "--extractor", str(extractor_stub)]


def test_find_pack_files_accepts_doi_volumes(dodi_pack: Path) -> None:
    pack = unfit.find_pack_files(dodi_pack)

    assert pack.setup == dodi_pack / "Setup.exe"
    assert pack.volumes == (dodi_pack / "data1.doi", dodi_pack / "data2.doi")
    assert pack.volumes_manifest is None


def test_find_pack_files_prefers_fitgirl_volumes(dodi_pack: Path) -> None:
    (dodi_pack / "fg-01.bin").write_bytes(b"stub")

    with pytest.raises(unfit.UnfitError, match="MD5"):
        unfit.find_pack_files(dodi_pack)


def test_extractor_source_links_volumes_as_bin(dodi_pack: Path) -> None:
    pack = unfit.find_pack_files(dodi_pack)

    with unfit.extractor_source(pack) as source:
        assert source != dodi_pack
        assert sorted(entry.name for entry in source.iterdir()) == [
            "data1.bin",
            "data2.bin",
            "setup.exe",
        ]
        assert (source / "data2.bin").read_bytes() == b"second"
        assert (source / "setup.exe").resolve() == dodi_pack / "Setup.exe"

    assert not source.exists()
    assert (dodi_pack / "data1.doi").read_bytes() == b"first"


def test_extractor_source_cleans_up_after_an_error(dodi_pack: Path) -> None:
    pack = unfit.find_pack_files(dodi_pack)

    with pytest.raises(RuntimeError), unfit.extractor_source(pack) as source:
        raise RuntimeError("extractor failed")

    assert not source.exists()


def test_extractor_source_uses_a_fitgirl_pack_in_place(
    make_pack: Callable[[str, list[str]], Path],
) -> None:
    pack = unfit.find_pack_files(make_pack("Game [FitGirl Repack]", ["fg-01.bin"]))

    with unfit.extractor_source(pack) as source:
        assert source == pack.pack_dir


def test_check_reports_that_there_are_no_checksums(dodi_pack: Path) -> None:
    assert unfit.main([str(dodi_pack), "--check", "--no-progress"]) == 2


def test_list_reads_the_staged_volumes(
    dodi_pack: Path, tool_args: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    code = unfit.main([str(dodi_pack), "--list", *tool_args, "--no-progress"])

    assert code == 0
    assert "==> Listing data2.bin" in capsys.readouterr().out


def test_extracts_without_volume_checksums(
    sandbox: Path,
    dodi_pack: Path,
    tool_args: list[str],
    capsys: pytest.CaptureFixture[str],
) -> None:
    dest = sandbox / "fresh" / "Example Game"

    code = unfit.main([str(dodi_pack), "-d", str(dest), *tool_args, "--no-progress"])
    output = capsys.readouterr().out

    assert code == 0
    assert (dest / "data1.bin.out").read_bytes() == b"first"
    assert (dest / "data2.bin.out").read_bytes() == b"second"
    assert "volumes: no checksums in this pack" in output
    assert not any((sandbox / "state/staging").iterdir())


def test_dry_run_names_the_staging_folder(
    sandbox: Path,
    dodi_pack: Path,
    tool_args: list[str],
    capsys: pytest.CaptureFixture[str],
) -> None:
    code = unfit.main(
        [str(dodi_pack), "-d", str(sandbox / "out"), *tool_args, "--dry-run"]
    )
    output = capsys.readouterr().out

    assert code == 0
    assert "would not verify 2 volume(s): no checksums" in output
    assert f"would link the volumes as *.bin in {sandbox / 'state/staging'}" in output
    assert not (sandbox / "state/staging").exists()
