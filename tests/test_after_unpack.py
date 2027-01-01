"""Tests for the user's own commands that run after a successful unpack."""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Sequence
from pathlib import Path

import pytest

import unfit

pytestmark = pytest.mark.skipif(os.name != "posix", reason="needs /bin/sh")

# Stand-in for wine that unpacks one file; BROKEN makes its checksum wrong.
FAKE_WINE = r"""#!/usr/bin/env python3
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
dest = Path(args[args.index("-d") + 1])
(dest / "_Redist").mkdir(parents=True, exist_ok=True)
(dest / "payload.bin").write_bytes(b"BROKEN")
digest = hashlib.md5(b"game data").hexdigest()
(dest / "_Redist/fitgirl.md5").write_text(f"{digest} *..\\payload.bin\n")
"""


@pytest.fixture
def run(
    sandbox: Path,
    make_pack: Callable[[str, Sequence[str]], Path],
    make_wine: Callable[[str], Path],
    extractor_stub: Path,
) -> Callable[..., int]:
    """Return a runner that unpacks a pack into ``sandbox/game``."""
    pack = make_pack("Example Game", ["fg-01.bin"])

    def start(*options: str, broken: bool = False) -> int:
        payload = "BROKEN" if broken else "game data"
        wine = make_wine(FAKE_WINE.replace("BROKEN", payload))
        return unfit.main(
            [str(pack), "-d", str(sandbox / "game"), "--wine", str(wine)]
            + ["--extractor", str(extractor_stub), "--no-progress", *options]
        )

    return start


@pytest.fixture
def write_hook(config_dir: Path) -> Callable[[str], None]:
    """Return a writer for the after-unpack setting."""

    def write(value: str) -> None:
        text = f"[hooks]\nafter-unpack = {value}\n"
        (config_dir / unfit.SETTINGS_NAME).write_text(text)

    return write


def test_commands_of_the_settings_file_run_in_order_in_the_game_folder(
    sandbox: Path,
    run: Callable[..., int],
    write_hook: Callable[[str], None],
    capfd: pytest.CaptureFixture[str],
) -> None:
    write_hook(
        "\n    ls payload.bin > seen\n    # a comment\n    echo 100% && cat seen"
    )

    code = run()
    output = capfd.readouterr().out

    assert code == 0
    assert (sandbox / "game/seen").read_text() == "payload.bin\n"
    assert "100%\npayload.bin\n" in output
    (log,) = (sandbox / "state/logs").glob("*-Example Game-after-unpack.log")
    assert output.endswith(f"done: 2 after-unpack command(s) succeeded (log: {log})\n")
    assert log.read_text() == (
        "$ ls payload.bin > seen\n$ echo 100% && cat seen\n100%\npayload.bin\n"
    )


def test_commands_get_the_folders_as_variables(
    sandbox: Path, run: Callable[..., int]
) -> None:
    code = run("--after-unpack", 'echo "$UNFIT_PACK|$UNFIT_DEST" > folders')

    assert code == 0
    folders = (sandbox / "game/folders").read_text()
    assert folders == f"{sandbox / 'Example Game'}|{sandbox / 'game'}\n"


def test_a_failing_command_stops_the_rest_and_has_its_own_exit_code(
    sandbox: Path, run: Callable[..., int], capfd: pytest.CaptureFixture[str]
) -> None:
    code = run("--after-unpack", "exit 7", "--after-unpack", "touch second")

    assert code == unfit.AFTER_UNPACK_FAILED
    assert "command exited with 7: exit 7" in capfd.readouterr().err
    assert (sandbox / "game/payload.bin").exists()
    assert not (sandbox / "game/second").exists()


def test_errors_of_a_failed_command_are_in_its_log(
    sandbox: Path, run: Callable[..., int], capfd: pytest.CaptureFixture[str]
) -> None:
    code = run("--after-unpack", "echo found a virus >&2; exit 1")
    captured = capfd.readouterr()

    (log,) = (sandbox / "state/logs").glob("*-after-unpack.log")
    assert code == unfit.AFTER_UNPACK_FAILED
    assert log.read_text().endswith("found a virus\n")
    assert captured.out.endswith("found a virus\n")
    assert f"(log: {log})" in captured.err


def test_a_program_left_running_is_not_waited_for(
    sandbox: Path, run: Callable[..., int]
) -> None:
    release = sandbox / "release"
    wait = f"while [ ! -e '{release}' ]; do sleep 0.05; done; echo late; touch ended"

    code = run("--after-unpack", f"({wait}) &")
    (log,) = (sandbox / "state/logs").glob("*-after-unpack.log")
    before = log.read_text()
    release.touch()
    deadline = time.monotonic() + 30
    while not (sandbox / "game/ended").exists():
        assert time.monotonic() < deadline, "the program was ended with unfit"
        time.sleep(0.05)

    assert code == 0
    assert "late\n" not in before.splitlines(keepends=True)
    assert log.read_text().endswith("late\n")


@pytest.mark.parametrize("planted", ["folder", "file"])
def test_a_link_planted_for_the_log_is_not_followed(
    sandbox: Path, monkeypatch: pytest.MonkeyPatch, planted: str
) -> None:
    victim = sandbox / "victim"
    monkeypatch.setattr(time, "strftime", lambda _format: "stamp")
    logs = sandbox / "state/logs"
    if planted == "folder":
        victim.mkdir()
        logs.parent.mkdir()
        logs.symlink_to(victim)
    else:
        logs.mkdir(parents=True)
        (logs / "stamp-Example Game-after-unpack.log").symlink_to(victim)

    with pytest.raises((unfit.UnfitError, FileExistsError)):
        unfit.create_after_unpack_log(Path("/packs/Example Game"))

    assert not victim.exists() or not list(victim.iterdir())


def test_a_game_folder_that_a_command_moved_away_is_reported(
    sandbox: Path, run: Callable[..., int], capfd: pytest.CaptureFixture[str]
) -> None:
    move = 'mv "$UNFIT_DEST" "$UNFIT_DEST-moved"'

    code = run("--after-unpack", move, "--after-unpack", "true")

    assert code == unfit.AFTER_UNPACK_FAILED
    assert "cannot run after-unpack command" in capfd.readouterr().err


def test_nothing_runs_when_the_game_does_not_verify(
    sandbox: Path, run: Callable[..., int]
) -> None:
    code = run("--after-unpack", "touch ran", broken=True)

    assert code == 1
    assert not (sandbox / "game/ran").exists()


def test_options_replace_or_skip_the_commands_of_the_settings_file(
    sandbox: Path, run: Callable[..., int], write_hook: Callable[[str], None]
) -> None:
    write_hook("touch from-settings")

    replaced = run("--after-unpack", "touch from-option")
    skipped = run("--no-after-unpack", "--overwrite")

    assert (replaced, skipped) == (0, 0)
    assert (sandbox / "game/from-option").exists()
    assert not (sandbox / "game/from-settings").exists()


@pytest.mark.parametrize("mode", ["--check", "--list", "--dry-run"])
def test_modes_that_do_not_unpack_run_nothing(
    sandbox: Path,
    run: Callable[..., int],
    capfd: pytest.CaptureFixture[str],
    mode: str,
) -> None:
    code = run(mode, "--after-unpack", f"touch '{sandbox / 'ran'}'")
    output = capfd.readouterr().out

    assert code == 0
    assert not (sandbox / "ran").exists()
    assert ("would run after unpacking: touch" in output) == (mode == "--dry-run")


def test_finish_runs_the_commands_in_the_given_folder(
    sandbox: Path, make_wine: Callable[[str], Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("UNFIT_PACK", "/left/over")
    game = sandbox / "game"
    game.mkdir()
    command = 'echo "${UNFIT_PACK-none}|$UNFIT_DEST" > folders'

    code = unfit.main(
        [str(game), "--finish", "--skip-verify", "--wine", str(make_wine(FAKE_WINE))]
        + ["--after-unpack", command]
    )

    assert code == 0
    assert (game / "folders").read_text() == f"none|{game}\n"


def test_a_repeated_setting_says_how_to_give_several_commands(
    config_dir: Path, run: Callable[..., int], capfd: pytest.CaptureFixture[str]
) -> None:
    (config_dir / unfit.SETTINGS_NAME).write_text(
        "[hooks]\nafter-unpack = true\nafter-unpack = false\n"
    )

    code = run()
    errors = capfd.readouterr().err

    assert code == 2
    assert "line 3: after-unpack is set twice" in errors
    assert "each on an indented line" in errors


def test_a_command_continued_on_the_next_line_is_refused(
    sandbox: Path,
    run: Callable[..., int],
    write_hook: Callable[[str], None],
    capfd: pytest.CaptureFixture[str],
) -> None:
    write_hook("\n    touch one \\\n    two")

    code = run()

    assert code == 2
    assert "ends in a backslash" in capfd.readouterr().err
    assert not (sandbox / "game").exists()


# Runs a child that says it started, and cleans up when it is told to stop. The
# shell waits for it, and would go on to the next command after it.
CLEANING_CHILD = """
import signal
import sys
import time
from pathlib import Path


def clean_up(number, frame):
    time.sleep(0.5)
    Path("cleaned").write_text(signal.Signals(number).name)
    sys.exit(1)


signal.signal(signal.SIGINT, clean_up)
signal.signal(signal.SIGTERM, clean_up)
Path("started").touch()
time.sleep(60)
"""


@pytest.mark.parametrize("number", [signal.SIGINT, signal.SIGTERM])
def test_an_interrupt_stops_the_whole_command_and_lets_it_clean_up(
    sandbox: Path,
    make_wine: Callable[[str], Path],
    extractor_stub: Path,
    number: signal.Signals,
) -> None:
    game = sandbox / "game"
    game.mkdir()
    child = sandbox / "child.py"
    child.write_text(CLEANING_CHILD)
    command = f"'{sys.executable}' '{child}' && touch next; true"
    environment = {
        "PATH": "/usr/bin:/bin",
        "HOME": str(sandbox / "home"),
        "UNFIT_DATA_DIR": str(sandbox / "data"),
        "UNFIT_STATE_DIR": str(sandbox / "state"),
    }
    process = subprocess.Popen(
        [sys.executable, "-I", str(Path(unfit.__file__).resolve()), str(game)]
        + ["--finish", "--skip-verify", "--no-sandbox", "--no-progress"]
        + ["--wine", str(make_wine(FAKE_WINE)), "--extractor", str(extractor_stub)]
        + ["--after-unpack", command, "--after-unpack", "touch second"],
        env=environment,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    deadline = time.monotonic() + 30
    while not (game / "started").exists() and process.poll() is None:
        assert time.monotonic() < deadline, "the command never started"
        time.sleep(0.05)

    if number == signal.SIGINT:
        os.killpg(process.pid, number)
    else:
        process.send_signal(number)
    _, errors = process.communicate(timeout=30)

    assert process.returncode == 130, errors
    assert "interrupted: the game is unpacked" in errors
    cleaned = game / "cleaned"
    while not (cleaned.exists() and cleaned.read_text()):
        assert time.monotonic() < deadline, "the command could not clean up"
        time.sleep(0.05)
    assert cleaned.read_text() == number.name
    assert not (game / "next").exists()
    assert not (game / "second").exists()
