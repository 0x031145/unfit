"""Tests for the user's settings file and how it combines with the options."""

from __future__ import annotations

import dataclasses
from collections.abc import Callable, Sequence
from pathlib import Path

import pytest

import unfit


@pytest.fixture
def write_settings(config_dir: Path) -> Callable[[str], Path]:
    """Return a writer for the settings file unfit reads in this test."""

    def write(text: str) -> Path:
        path = config_dir / unfit.SETTINGS_NAME
        path.write_text(text, encoding="utf-8")
        return path

    return write


@pytest.fixture
def program(tmp_path: Path) -> Path:
    """An executable file that can pass for Wine."""
    path = tmp_path / "wine"
    path.write_text("#!/bin/sh\n")
    path.chmod(0o755)
    return path


def test_without_a_file_there_are_no_settings(tmp_path: Path) -> None:
    assert unfit.read_settings(tmp_path / "missing.ini") == unfit.Settings()


def test_every_default_is_read(
    write_settings: Callable[[str], Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(unfit, "total_memory", lambda: 32 << 30)
    monkeypatch.setenv("HOME", "/home/user")
    path = write_settings(
        "# my defaults\n[defaults]\n"
        "games-dir = ~/My Games\nmax-memory = 50%\nwine = /opt/wine\n"
    )

    settings = unfit.read_settings(path)

    assert settings == unfit.Settings(
        games_dir=Path("/home/user/My Games"),
        max_memory=16 << 30,
        wine=Path("/opt/wine"),
    )


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("[default]\nwine = /opt/wine\n", "unknown section [default]"),
        ("[DEFAULT]\nwine = /opt/wine\n", "unknown section [DEFAULT]"),
        ("[defaults]\ngamesdir = /games\n", "unknown setting gamesdir"),
        ("[defaults]\ngames-dir = games\n", "games-dir: 'games' is not a full path"),
        ("[defaults]\ngames-dir =\n", "games-dir: '' is not a full path"),
        ("[defaults]\nmax-memory = lots\n", "max-memory: 'lots' is neither"),
        ("[defaults]\nwine = /a\nwine = /b\n", "line 3: wine is set twice"),
        ("wine = /opt/wine\n", "no section headers"),
        ("[defaults]\nwine\n", "cannot read the settings"),
        ("[defaults]\nwine = /opt/\0wine\n", "contains a NUL character"),
    ],
)
def test_a_mistake_in_the_file_stops_the_run(
    write_settings: Callable[[str], Path],
    make_pack: Callable[[str, Sequence[str]], Path],
    capsys: pytest.CaptureFixture[str],
    text: str,
    expected: str,
) -> None:
    path = write_settings(text)
    pack = make_pack("Example Game", ["fg-01.bin"])

    code = unfit.main([str(pack), "--check"])
    captured = capsys.readouterr()

    assert code == 2
    assert str(path) in captured.err
    assert expected in captured.err
    assert "fg-01.bin: ok" not in captured.out


def test_every_known_setting_has_a_field() -> None:
    names = [name for known in unfit.SETTING_PARSERS.values() for name in known]

    fields = {field.name for field in dataclasses.fields(unfit.Settings)}

    assert {name.replace("-", "_") for name in names} == fields


def test_settings_fill_in_what_the_command_line_leaves_open(
    program: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("UNFIT_WINE", raising=False)
    args = unfit.parse_args(["/packs/Example Game [FitGirl Repack]"])
    settings = unfit.Settings(Path("/mnt/games"), 8 << 30, program)

    unfit.apply_settings(args, settings)

    assert args.dest == Path("/mnt/games/Example Game")
    assert args.max_memory == 8 << 30
    assert args.wine == program


def test_the_command_line_goes_before_the_settings(tmp_path: Path) -> None:
    args = unfit.parse_args(
        ["pack", "-d", "/elsewhere", "--max-memory", "4G", "--wine", "/usr/bin/wine"]
    )
    settings = unfit.Settings(Path("/mnt/games"), 8 << 30, tmp_path / "removed")

    unfit.apply_settings(args, settings)

    assert args.dest == Path("/elsewhere")
    assert args.max_memory == 4 << 30
    assert args.wine == Path("/usr/bin/wine")


def test_the_environment_goes_before_the_settings(
    program: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("UNFIT_WINE", "/usr/bin/wine")
    args = unfit.parse_args(["pack"])

    unfit.apply_settings(args, unfit.Settings(wine=program))

    assert args.wine is None


@pytest.mark.parametrize("mode", ["--finish", "--list", "--check"])
def test_modes_that_do_not_unpack_get_no_destination(mode: str) -> None:
    args = unfit.parse_args(["pack", mode])

    unfit.apply_settings(args, unfit.Settings(games_dir=Path("/mnt/games")))

    assert args.dest is None


def test_without_settings_games_go_into_the_home_folder(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HOME", "/home/user")
    args = unfit.parse_args(["/packs/Example Game [FitGirl Repack]"])

    unfit.apply_settings(args, unfit.Settings())

    assert args.dest == Path("/home/user/Games/Example Game")


def test_an_unusable_wine_is_reported_with_the_file_it_comes_from(
    config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("UNFIT_WINE", raising=False)
    args = unfit.parse_args(["pack"])

    with pytest.raises(unfit.UnfitError, match="wine is not an executable") as raised:
        unfit.apply_settings(args, unfit.Settings(wine=tmp_path / "removed"))

    assert str(config_dir / unfit.SETTINGS_NAME) in str(raised.value)
