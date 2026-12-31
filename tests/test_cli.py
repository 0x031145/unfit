"""End-to-end tests: unfit's whole flow against a fake wine binary."""

from __future__ import annotations

import os
from collections.abc import Callable, Sequence
from pathlib import Path

import pytest

import unfit

pytestmark = pytest.mark.skipif(
    os.name != "posix", reason="the fake wine binary is a POSIX script"
)

FAKE_WINE = r'''#!/usr/bin/env python3
"""Stand-in for wine: answers --version, lists, and writes a small payload."""

import hashlib
import sys
from pathlib import Path

args = sys.argv[1:]
if args == ["--version"]:
    print("wine-11.0 (fake)")
    raise SystemExit(0)

if "--list" in args:
    print("    1 files, 1 MB unpacked, 1 MB packed")
    raise SystemExit(0)

destination = Path(args[args.index("-d") + 1])
destination.mkdir(parents=True, exist_ok=True)
payload = destination / "payload.bin"
payload.write_bytes(b"game data")
digest = hashlib.md5(payload.read_bytes()).hexdigest()
redist = destination / "_Redist"
redist.mkdir(exist_ok=True)
(redist / "fitgirl.md5").write_text(f"{digest} *..\\payload.bin\n")
'''

PACK_NAME = "Example Game [FitGirl Repack]"


@pytest.fixture
def pack(make_pack: Callable[[str, Sequence[str]], Path]) -> Path:
    """A one-volume pack."""
    return make_pack(PACK_NAME, ["fg-01.bin"])


@pytest.fixture
def tool_args(make_wine: Callable[[str], Path], extractor_stub: Path) -> list[str]:
    """CLI flags that point unfit at the fake wine and extractor."""
    return ["--wine", str(make_wine(FAKE_WINE)), "--extractor", str(extractor_stub)]


def test_extracts_into_a_destination_that_does_not_exist(
    sandbox: Path, pack: Path, tool_args: list[str]
) -> None:
    dest = sandbox / "fresh" / "Example Game"

    code = unfit.main([str(pack), "-d", str(dest), *tool_args, "--no-progress"])

    assert code == 0
    assert (dest / "payload.bin").read_bytes() == b"game data"
    assert list((sandbox / "state/logs").glob("*-Example Game.log"))


def test_quiet_hides_extractor_output(
    sandbox: Path,
    pack: Path,
    tool_args: list[str],
    capsys: pytest.CaptureFixture[str],
) -> None:
    dest = sandbox / "fresh" / "Example Game"

    code = unfit.main(
        [str(pack), "-d", str(dest), *tool_args, "--no-progress", "--quiet"]
    )
    captured = capsys.readouterr()

    assert code == 0
    assert "1 files, 1 MB unpacked" not in captured.out
    assert "bins: 1 ok" in captured.out


@pytest.mark.parametrize(
    ("flags", "files"),
    [([], "1 files verified"), (["--skip-verify"], "files not verified")],
)
def test_a_successful_run_ends_with_a_summary(
    sandbox: Path,
    pack: Path,
    tool_args: list[str],
    capsys: pytest.CaptureFixture[str],
    flags: list[str],
    files: str,
) -> None:
    dest = sandbox / "game"

    code = unfit.main([str(pack), "-d", str(dest), *tool_args, "--no-progress", *flags])
    output = capsys.readouterr().out

    assert code == 0
    assert output.endswith(f"done: 1 of 1 volume(s) unpacked, {files}\n")


@pytest.mark.parametrize(
    ("unpacked", "finished", "expected"),
    [
        (
            unfit.UnpackResult(3),
            unfit.FinishResult(0, None),
            "the extractor stopped with status 3",
        ),
        (
            unfit.UnpackResult(0),
            unfit.FinishResult(1, unfit.VerifyReport(total=1, missing=["a.pak"])),
            "post-install steps failed, 0 bad and 1 missing file(s)",
        ),
    ],
)
def test_describe_failure_names_every_failed_step(
    unpacked: unfit.UnpackResult, finished: unfit.FinishResult, expected: str
) -> None:
    assert unfit.describe_failure(unpacked, finished) == expected


def test_dry_run_allows_a_non_empty_destination(
    sandbox: Path,
    pack: Path,
    tool_args: list[str],
    capsys: pytest.CaptureFixture[str],
) -> None:
    dest = sandbox / "occupied"
    dest.mkdir()
    (dest / "keep.txt").write_text("keep")

    code = unfit.main([str(pack), "-d", str(dest), *tool_args, "--dry-run"])
    captured = capsys.readouterr()

    assert code == 0
    assert "would run:" in captured.out
    assert "needs --overwrite" in captured.out
    assert (dest / "keep.txt").read_text() == "keep"


def test_rejects_a_destination_inside_the_pack(
    pack: Path, tool_args: list[str]
) -> None:
    code = unfit.main(
        [str(pack), "-d", str(pack / "output"), *tool_args, "--no-progress"]
    )

    assert code == 2
    assert not (pack / "output").exists()


@pytest.mark.parametrize("flags", [[], ["--skip-md5"]])
def test_a_missing_volume_stops_the_run_before_anything_is_hashed(
    sandbox: Path,
    make_pack: Callable[[str, Sequence[str]], Path],
    tool_args: list[str],
    capsys: pytest.CaptureFixture[str],
    flags: list[str],
) -> None:
    pack = make_pack(PACK_NAME, ["fg-01.bin", "fg-02.bin", "fg-03.bin"])
    (pack / "fg-02.bin").unlink()
    (pack / "fg-03.bin").unlink()
    dest = sandbox / "out"

    code = unfit.main([str(pack), "-d", str(dest), *tool_args, *flags])
    captured = capsys.readouterr()

    assert code == 2
    assert "incomplete, fg-02.bin and fg-03.bin missing in" in captured.err
    assert "--allow-partial" in captured.err
    assert "fg-01.bin: ok" not in captured.out
    assert not dest.exists()


def test_allow_partial_skips_bad_required_volume(
    sandbox: Path,
    make_pack: Callable[[str, Sequence[str]], Path],
    make_wine: Callable[[str], Path],
    extractor_stub: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    pack = make_pack(PACK_NAME, ["fg-01.bin", "fg-02.bin"])
    (pack / "fg-02.bin").write_bytes(b"corrupt")
    fake_wine = r"""#!/usr/bin/env python3
import hashlib
import sys
from pathlib import Path

args = sys.argv[1:]
if args == ["--version"]:
    print("wine-11.0 (fake)")
    raise SystemExit(0)
if "--list" in args:
    excluded = set()
    for index, arg in enumerate(args):
        if arg == "--exclude" and index + 1 < len(args):
            excluded.add(args[index + 1])
    volumes = [p for p in Path(args[1]).glob("fg-*.bin") if p.name not in excluded]
    for _ in volumes:
        print("    1 files, 1 MB unpacked, 1 MB packed")
    raise SystemExit(0)

destination = Path(args[args.index("-d") + 1])
destination.mkdir(parents=True, exist_ok=True)
excluded = set()
for index, arg in enumerate(args):
    if arg == "--exclude" and index + 1 < len(args):
        excluded.add(args[index + 1])
for volume in sorted(Path(args[1]).glob("fg-*.bin")):
    if volume.name in excluded:
        continue
    payload = destination / volume.stem
    payload.write_bytes(volume.read_bytes())
redist = destination / "_Redist"
redist.mkdir(exist_ok=True)
lines = []
for path in sorted(destination.iterdir()):
    if path.is_file():
        digest = hashlib.md5(path.read_bytes()).hexdigest()
        lines.append(f"{digest} *..\\{path.name}\n")
(redist / "fitgirl.md5").write_text("".join(lines))
"""

    code = unfit.main(
        [
            str(pack),
            "-d",
            str(sandbox / "out"),
            "--wine",
            str(make_wine(fake_wine)),
            "--extractor",
            str(extractor_stub),
            "--allow-partial",
            "--no-progress",
        ]
    )
    output = capsys.readouterr().out

    assert code == 0
    assert (sandbox / "out" / "fg-01").is_file()
    assert not (sandbox / "out" / "fg-02").exists()
    assert "partial extraction - skipped unusable volume(s): fg-02.bin" in output


def test_a_failed_volume_fails_the_run_even_when_the_extractor_exits_0(
    sandbox: Path,
    pack: Path,
    make_wine: Callable[[str], Path],
    extractor_stub: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    wine = make_wine(
        FAKE_WINE.replace(
            "payload = destination",
            'print("WARNING: fg-01.bin failed")\npayload = destination',
        )
    )

    code = unfit.main(
        [
            str(pack),
            "-d",
            str(sandbox / "out"),
            "--wine",
            str(wine),
            "--extractor",
            str(extractor_stub),
            "--no-progress",
        ]
    )

    output, errors = capsys.readouterr()

    assert code == 1
    assert output.count("first attempt failed, retrying fg-01.bin\n") == 1
    assert "failed: fg-01.bin did not unpack" in errors


def test_a_volume_that_failed_for_no_known_reason_is_retried_once(
    sandbox: Path,
    pack: Path,
    make_wine: Callable[[str], Path],
    extractor_stub: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    crash = (
        'crashed = Path(__file__).with_name("crashed")\n'
        "if not crashed.exists():\n"
        "    crashed.touch()\n"
        '    print("WARNING: fg-01.bin failed (result -1)")\n'
        "    raise SystemExit(1)\n"
    )
    wine = make_wine(
        FAKE_WINE.replace("payload = destination", f"{crash}payload = destination")
    )

    code = unfit.main(
        [
            str(pack),
            "-d",
            str(sandbox / "out"),
            "--wine",
            str(wine),
            "--extractor",
            str(extractor_stub),
            "--no-progress",
        ]
    )
    output = capsys.readouterr().out

    assert code == 0, output
    assert output.count("first attempt failed, retrying fg-01.bin\n") == 1
    assert "fg-01.bin: retry succeeded" in output
    assert "(fg-01.bin needed a retry)" in output
    assert not (sandbox / "out" / unfit.TOOL_STAGING_DIR).exists()


def test_optional_volume_does_not_block_extraction(
    sandbox: Path,
    make_pack: Callable[[str, Sequence[str]], Path],
    make_wine: Callable[[str], Path],
    extractor_stub: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    pack = make_pack(PACK_NAME, ["fg-01.bin", "fg-optional-extra.bin"])
    (pack / "fg-optional-extra.bin").unlink()

    code = unfit.main(
        [
            str(pack),
            "-d",
            str(sandbox / "out"),
            "--wine",
            str(make_wine(FAKE_WINE)),
            "--extractor",
            str(extractor_stub),
            "--no-progress",
        ]
    )
    output = capsys.readouterr().out

    assert code == 0
    assert "optional volume(s) not present: fg-optional-extra.bin" in output


def test_dry_run_allow_partial_shows_exclude(
    sandbox: Path,
    make_pack: Callable[[str, Sequence[str]], Path],
    make_wine: Callable[[str], Path],
    extractor_stub: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    pack = make_pack(PACK_NAME, ["fg-01.bin", "fg-02.bin"])
    (pack / "fg-02.bin").unlink()

    code = unfit.main(
        [
            str(pack),
            "-d",
            str(sandbox / "out"),
            "--wine",
            str(make_wine(FAKE_WINE)),
            "--extractor",
            str(extractor_stub),
            "--dry-run",
            "--allow-partial",
            "--no-progress",
        ]
    )
    output = capsys.readouterr().out

    assert code == 0
    assert "--exclude fg-02.bin" in output
    assert "would skip missing required volume(s): fg-02.bin" in output
