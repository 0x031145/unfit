"""Tests for choosing which optional volumes of a pack to unpack."""

from __future__ import annotations

import argparse
import os
from collections.abc import Callable, Sequence
from pathlib import Path

import pytest

import unfit

GERMAN = "fg-optional-german-vo.bin"
JAPANESE = "fg-optional-japanese-vo.bin"
BONUS = "fg-optional-bonus-soundtrack.bin"
RUSSIAN = "fg-optional-russian.bin"
OPTIONAL = (GERMAN, JAPANESE, BONUS, RUSSIAN)

# Stand-in for wine: copies each volume into the game folder, unless excluded.
FAKE_WINE = r"""#!/usr/bin/env python3
import hashlib
import sys
from pathlib import Path

args = sys.argv[1:]
if args == ["--version"]:
    print("wine-11.0 (fake)")
    raise SystemExit(0)
excluded = {args[at + 1] for at, arg in enumerate(args) if arg == "--exclude"}
volumes = [v for v in sorted(Path(args[1]).glob("fg-*.bin")) if v.name not in excluded]
if "--list" in args:
    for volume in volumes:
        print(f"{volume.name}")
        print("    1 files, 1 MB unpacked, 1 MB packed")
    raise SystemExit(0)
dest = Path(args[args.index("-d") + 1])
(dest / "_Redist").mkdir(parents=True, exist_ok=True)
lines = []
for volume in volumes:
    data = volume.read_bytes()
    (dest / volume.stem).write_bytes(data)
    lines.append(f"{hashlib.md5(data).hexdigest()} *..\\{volume.stem}\n")
(dest / "_Redist/fitgirl.md5").write_text("".join(lines))
"""


@pytest.mark.parametrize(
    ("name", "label"),
    [
        ("fg-optional-german-vo.bin", "german-vo"),
        ("FG-Selective-English.BIN", "english"),
        (" Bonus_Soundtrack ", "bonus-soundtrack"),
        ("german vo", "german-vo"),
    ],
)
def test_a_label_is_the_part_that_names_the_content(name: str, label: str) -> None:
    assert unfit.volume_label(name) == label


def test_names_match_whole_words_only() -> None:
    assert unfit.has_label(GERMAN, "german")
    assert unfit.has_label(GERMAN, "german-vo")
    assert unfit.has_label(GERMAN, GERMAN)
    assert not unfit.has_label(GERMAN, "germ")
    assert not unfit.has_label(GERMAN, "")


def test_values_are_read_as_lists() -> None:
    assert unfit.parse_languages("English, japanese,") == ("english", "japanese")
    assert unfit.parse_languages("all") == ()
    assert unfit.parse_skip_optional("bonus, German-VO") == ("bonus", "german-vo")
    assert unfit.parse_skip_optional("none") == ()


def test_an_unknown_language_is_refused() -> None:
    with pytest.raises(argparse.ArgumentTypeError, match="unknown language engilsh"):
        unfit.parse_languages("engilsh")


@pytest.fixture
def pack(make_pack: Callable[[str, Sequence[str]], Path]) -> Path:
    """A pack with a voice-over per language, a bonus and a text language."""
    return make_pack("Example Game", ["fg-01.bin", *OPTIONAL])


@pytest.mark.parametrize(
    ("choice", "skipped"),
    [
        (unfit.VolumeChoice(), ()),
        (unfit.VolumeChoice(languages=("english",)), (GERMAN, JAPANESE, RUSSIAN)),
        (unfit.VolumeChoice(languages=("japanese",)), (GERMAN, RUSSIAN)),
        (unfit.VolumeChoice(skip=("russian", "bonus")), (BONUS, RUSSIAN)),
        (unfit.VolumeChoice(skip=("all",)), OPTIONAL),
        (unfit.VolumeChoice(("japanese",), ("japanese",)), OPTIONAL[:2] + (RUSSIAN,)),
    ],
)
def test_the_choice_decides_what_is_skipped(
    pack: Path, choice: unfit.VolumeChoice, skipped: tuple[str, ...]
) -> None:
    optional = unfit.choose_optional(pack, choice)

    assert set(optional.skipped) == set(skipped)
    assert set(optional.unpacked) == set(OPTIONAL) - set(skipped)


def test_selective_languages_stay_when_none_of_them_is_wanted(
    make_pack: Callable[[str, Sequence[str]], Path],
    capsys: pytest.CaptureFixture[str],
) -> None:
    selective = ["fg-selective-french.bin", "fg-selective-german.bin"]
    pack = make_pack("Example Game", ["fg-01.bin", *selective, GERMAN])

    none = unfit.choose_optional(pack, unfit.VolumeChoice(languages=("english",)))
    output = capsys.readouterr().out
    one = unfit.choose_optional(pack, unfit.VolumeChoice(languages=("french",)))

    assert none.skipped == (GERMAN,)
    assert "the game needs one of them, so all are kept" in output
    assert set(one.skipped) == {GERMAN, "fg-selective-german.bin"}


def test_a_name_that_matches_nothing_is_mentioned(
    pack: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (pack / RUSSIAN).unlink()

    optional = unfit.choose_optional(pack, unfit.VolumeChoice(("bonsu", "russian")))
    output = capsys.readouterr().out

    assert optional.absent == (RUSSIAN,)
    assert "no optional volume matches bonsu" in output
    assert "matches russian" not in output, "listed, only not downloaded"


@pytest.fixture
def run(
    sandbox: Path, pack: Path, make_wine: Callable[[str], Path], extractor_stub: Path
) -> Callable[..., int]:
    """Return a runner for unfit on the pack, with ``sandbox/game`` as target."""
    tools = ["--wine", str(make_wine(FAKE_WINE)), "--extractor", str(extractor_stub)]

    def start(*options: str) -> int:
        game = str(sandbox / "game")
        return unfit.main([str(pack), "-d", game, *tools, "--no-progress", *options])

    return start


posix = pytest.mark.skipif(os.name != "posix", reason="the fake wine is a script")


@posix
def test_a_skipped_volume_is_neither_checked_nor_unpacked(
    sandbox: Path,
    pack: Path,
    run: Callable[..., int],
    capsys: pytest.CaptureFixture[str],
) -> None:
    (pack / GERMAN).write_bytes(b"damaged")

    code = run("--skip-optional", "german,russian")
    output = capsys.readouterr().out

    assert code == 0, output
    names = {path.name for path in (sandbox / "game").iterdir()}
    assert names == {"_Redist", "fg-01", Path(JAPANESE).stem, Path(BONUS).stem}
    assert f"skipping optional volume(s): {GERMAN}, {RUSSIAN}" in output
    assert f"{GERMAN}: " not in output
    assert "partial extraction" not in output
    assert "done: 3 of 3 volume(s) unpacked" in output


@posix
def test_the_settings_file_chooses_and_options_go_before_it(
    sandbox: Path, config_dir: Path, run: Callable[..., int]
) -> None:
    (config_dir / unfit.SETTINGS_NAME).write_text(
        "[defaults]\nlanguages = english\nskip-optional = bonus\n"
    )

    first = run()
    names = {path.name for path in (sandbox / "game").iterdir()}
    second = run("--languages", "all", "--skip-optional", "none", "--overwrite")

    assert (first, second) == (0, 0)
    assert names == {"_Redist", "fg-01"}
    assert all((sandbox / "game" / Path(name).stem).exists() for name in OPTIONAL)


@posix
def test_check_and_dry_run_use_the_choice_and_list_shows_everything(
    pack: Path, run: Callable[..., int], capsys: pytest.CaptureFixture[str]
) -> None:
    (pack / BONUS).write_bytes(b"damaged")

    checked = run("--check", "--skip-optional", "bonus")
    capsys.readouterr()
    planned = run("--dry-run", "--skip-optional", "bonus")
    plan = capsys.readouterr().out
    listed = run("--list", "--skip-optional", "bonus")
    listing = capsys.readouterr().out

    assert (checked, planned, listed) == (0, 0, 0)
    assert f"--exclude {BONUS}" in plan
    assert BONUS in listing
