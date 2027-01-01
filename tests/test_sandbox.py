"""Tests for running unfit, and so Wine, inside a bubblewrap sandbox."""

from __future__ import annotations

import argparse
import json
import logging
import os
import shutil
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Sequence
from pathlib import Path

import pytest

import unfit


def bwrap_works() -> bool:
    """Return True when bubblewrap is installed and may create namespaces."""
    found = shutil.which("bwrap")
    if found is None or not sys.platform.startswith("linux"):
        return False
    probe = subprocess.run(
        [found, "--unshare-all", "--ro-bind", "/", "/", "true"],
        capture_output=True,
        check=False,
    )
    return probe.returncode == 0


# Stand-in for wine that unpacks one file and reports what it could reach.
FAKE_WINE = r'''#!/usr/bin/env python3
"""Fake wine: unpack a payload, then record what the sandbox allows."""

import hashlib
import json
import os
import socket
import sys
import time
from pathlib import Path

args = sys.argv[1:]
if args == ["--version"]:
    print("wine-11.0 (fake)")
    raise SystemExit(0)
if "--list" in args:
    print("    1 files, 1 MB unpacked, 1 MB packed")
    raise SystemExit(0)

pack = Path(args[1])
dest = Path(args[args.index("-d") + 1])
(dest / "payload.bin").write_bytes(b"game data")
redist = dest / "_Redist"
redist.mkdir(exist_ok=True)
digest = hashlib.md5(b"game data").hexdigest()
(redist / "fitgirl.md5").write_text(f"{digest} *..\\payload.bin\n")

try:
    (pack / "planted.txt").write_text("x")
    pack_writable = True
except OSError:
    pack_writable = False
try:
    socket.create_connection(("192.0.2.1", 9), timeout=1).close()
    network = True
except OSError:
    network = False


def zombies():
    """Count the processes of the sandbox that ended and nobody waited for."""
    count = 0
    for entry in Path("/proc").iterdir():
        try:
            fields = (entry / "stat").read_text().rsplit(")", 1)[1].split()
        except (OSError, IndexError):
            continue
        count += fields[0] == "Z"
    return count


# Leave an orphan that ends at once, as Wine's services do, for PID 1 to reap.
if os.fork() == 0:
    if os.fork() != 0:
        os._exit(0)
    os._exit(0)
os.wait()
deadline = time.monotonic() + 5
while zombies() and time.monotonic() < deadline:
    time.sleep(0.05)
report = {
    "secret_visible": Path(os.environ["UNFIT_TEST_SECRET"]).exists(),
    "token_visible": "TEST_TOKEN" in os.environ,
    "pack_writable": pack_writable,
    "network": network,
    "first_process": Path("/proc/1/cmdline").read_bytes().split(b"\0")[0].decode(),
    "zombies": zombies(),
}
(dest / "report.json").write_text(json.dumps(report))
'''


@pytest.fixture
def pack(make_pack: Callable[[str, Sequence[str]], Path]) -> Path:
    """A one-volume pack."""
    return make_pack("Example Game [FitGirl Repack]", ["fg-01.bin"])


def namespace(*arguments: str) -> argparse.Namespace:
    """Parse a command line the way :func:`unfit.main` does."""
    return unfit.parse_args(list(arguments))


@pytest.mark.real_sandbox
@pytest.mark.skipif(not bwrap_works(), reason="needs a working bubblewrap")
def test_the_pack_runs_without_home_network_or_write_access_to_the_pack(
    sandbox: Path,
    pack: Path,
    make_wine: Callable[[str], Path],
    extractor_stub: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secret = sandbox.parent / f"{sandbox.name}-secret"
    secret.write_text("private")
    monkeypatch.setenv("UNFIT_TEST_SECRET", str(secret))
    monkeypatch.setenv("TEST_TOKEN", "hidden")
    wine = make_wine(FAKE_WINE)
    dest = sandbox / "games/Example Game"

    try:
        code = unfit.main(
            [str(pack), "-d", str(dest), "--wine", str(wine)]
            + ["--extractor", str(extractor_stub), "--no-progress"]
        )
    finally:
        secret.unlink()

    assert code == 0
    assert (dest / "payload.bin").read_bytes() == b"game data"
    report = json.loads((dest / "report.json").read_text())
    assert report == {
        "secret_visible": False,
        "token_visible": False,
        "pack_writable": False,
        "network": False,
        "first_process": str(Path(sys.executable).resolve()),
        "zombies": 0,
    }
    assert not (pack / "planted.txt").exists()
    assert list((sandbox / "state/logs").glob("*.log"))
    assert not list((sandbox / "state/staging").iterdir())


@pytest.mark.real_sandbox
@pytest.mark.skipif(not bwrap_works(), reason="needs a working bubblewrap")
def test_the_settings_file_reaches_the_run_inside(
    sandbox: Path,
    pack: Path,
    make_wine: Callable[[str], Path],
    extractor_stub: Path,
    config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("UNFIT_WINE", raising=False)
    monkeypatch.setenv("UNFIT_TEST_SECRET", str(config_dir / unfit.SETTINGS_NAME))
    (config_dir / unfit.SETTINGS_NAME).write_text(
        f"[defaults]\ngames-dir = {sandbox / 'games'}\nwine = {make_wine(FAKE_WINE)}\n"
        "[hooks]\n"
        'after-unpack = ls "$UNFIT_TEST_SECRET" >> after-unpack.txt\n'
    )

    code = unfit.main([str(pack), "--extractor", str(extractor_stub), "--no-progress"])

    dest = sandbox / "games/Example Game"
    assert code == 0
    assert (dest / "payload.bin").read_bytes() == b"game data"
    assert json.loads((dest / "report.json").read_text())["secret_visible"] is False
    seen = (dest / "after-unpack.txt").read_text()
    assert seen == f"{config_dir / unfit.SETTINGS_NAME}\n", "once, and outside"


@pytest.mark.real_sandbox
def test_no_sandbox_runs_in_process_without_a_warning(
    caplog: pytest.LogCaptureFixture,
) -> None:
    args = namespace("pack", "--no-sandbox")

    with caplog.at_level(logging.WARNING):
        assert unfit.run_sandboxed(args) is None

    assert caplog.records == []


@pytest.mark.real_sandbox
@pytest.mark.parametrize("mode", ["--check", "--dry-run"])
def test_modes_without_wine_are_not_sandboxed(
    mode: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(unfit, "find_bwrap", pytest.fail)

    assert unfit.run_sandboxed(namespace("pack", mode)) is None


def test_other_systems_warn_and_run_unsandboxed(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(sys, "platform", "darwin")

    assert unfit.find_bwrap() is None
    assert "without a sandbox" in caplog.text
    assert "--no-sandbox" in caplog.text


def test_a_missing_bwrap_is_named_in_the_warning(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(shutil, "which", lambda _name: None)

    assert unfit.find_bwrap() is None
    assert "install bubblewrap" in caplog.text


@pytest.mark.parametrize(
    "arguments",
    [
        ("pack", "-d", "game", "--overwrite", "--skip-md5", "-q"),
        ("pack", "--finish", "--no-post-install", "-v"),
        ("pack", "--finish", "-d", "game", "--skip-verify"),
        ("pack", "--list", "--allow-partial", "--no-progress"),
        ("pack", "-d", "game", "--languages", "english,thai", "--skip-optional", "x"),
        ("pack", "-d", "game", "--languages", "all", "--skip-optional", "none"),
    ],
)
def test_the_run_inside_gets_the_same_options_with_resolved_paths(
    tmp_path: Path, arguments: tuple[str, ...]
) -> None:
    args = namespace(*arguments)
    paths = unfit.SandboxPaths(
        pack_dir=tmp_path / "pack",
        dest=tmp_path / "game" if args.dest or not (args.finish or args.list) else None,
        wine=tmp_path / "wine/bin/wine",
        extractor=tmp_path / "fitgirl-extractor.exe",
    )

    inner = namespace(*unfit.inner_arguments(args, paths))

    expected = vars(args) | {
        "pack_dir": paths.pack_dir,
        "dest": paths.dest,
        "wine": paths.wine,
        "extractor": paths.extractor,
    }
    assert vars(inner) == expected


def test_only_the_destination_prefix_and_state_are_writable(
    sandbox: Path,
) -> None:
    paths = unfit.SandboxPaths(
        pack_dir=sandbox / "pack",
        dest=sandbox / "game",
        wine=Path("/usr/bin/wine"),
        extractor=sandbox / "data/fitgirl-extractor.exe",
    )

    mounts = unfit.sandbox_mounts(paths, pack_writable=False)

    writable = {mount.target for mount in mounts if mount.writable}
    assert writable == {
        sandbox / "game",
        sandbox / "data/wineprefix",
        sandbox / "state",
    }
    targets = [mount.target for mount in mounts]
    assert targets.index(sandbox / "data") < targets.index(sandbox / "data/wineprefix")
    assert Path("/usr") not in {mount.target.parent for mount in mounts}
    assert mount_at(mounts, sandbox / "pack").writable is False


def mount_at(mounts: Sequence[unfit.Mount], target: Path) -> unfit.Mount:
    """Return the mount at ``target``."""
    return next(mount for mount in mounts if mount.target == target)


def test_secrets_in_the_environment_stay_outside(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GITHUB_TOKEN", "secret")
    monkeypatch.setenv("UNFIT_WINE", "/elsewhere/wine")
    monkeypatch.setenv("WINEDLLOVERRIDES", "dxgi=n")
    monkeypatch.setenv("LANG", "C.UTF-8")

    chosen = dict(unfit.sandbox_environment(tmp_path / "data", tmp_path / "state"))

    assert "GITHUB_TOKEN" not in chosen
    assert "UNFIT_WINE" not in chosen
    assert chosen["WINEDLLOVERRIDES"] == "dxgi=n"
    assert chosen["LANG"] == "C.UTF-8"
    assert chosen[unfit.SANDBOX_MARKER] == "1"
    assert chosen["UNFIT_DATA_DIR"] == str(tmp_path / "data")


# Stand-in for wine whose extraction hangs until it is stopped.
HANGING_WINE = r"""#!/usr/bin/env python3
import sys
import time
from pathlib import Path

args = sys.argv[1:]
if args == ["--version"]:
    print("wine-11.0 (fake)")
    raise SystemExit(0)
if "--list" in args:
    print("    1 files, 1 MB unpacked, 1 MB packed")
    raise SystemExit(0)
dest = Path(args[args.index("-d") + 1])
print("==> Unpacking fg-01.bin", flush=True)
(dest / "started").write_text("")
time.sleep(60)
"""


def processes_running(program: Path) -> list[int]:
    """Return the PIDs whose command line names ``program``."""
    found = []
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            command = (entry / "cmdline").read_bytes()
        except OSError:
            continue
        if str(program).encode() in command:
            found.append(int(entry.name))
    return found


@pytest.mark.real_sandbox
@pytest.mark.skipif(not bwrap_works(), reason="needs a working bubblewrap")
@pytest.mark.parametrize("terminal", [True, False], ids=["ctrl-c", "sigterm"])
def test_an_interrupt_reaches_the_run_inside_and_stops_wine(
    sandbox: Path,
    pack: Path,
    make_wine: Callable[[str], Path],
    extractor_stub: Path,
    terminal: bool,
) -> None:
    wine = make_wine(HANGING_WINE)
    dest = sandbox / "game"
    environment = {
        "PATH": "/usr/bin:/bin",
        "HOME": str(sandbox / "home"),
        "UNFIT_DATA_DIR": str(sandbox / "data"),
        "UNFIT_STATE_DIR": str(sandbox / "state"),
    }
    command = [sys.executable, "-I", str(Path(unfit.__file__).resolve()), str(pack)]
    command += ["-d", str(dest), "--wine", str(wine)]
    command += ["--extractor", str(extractor_stub), "--no-progress"]
    process = subprocess.Popen(
        command,
        env=environment,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    deadline = time.monotonic() + 30
    while not (dest / "started").exists() and process.poll() is None:
        assert time.monotonic() < deadline, "the fake extraction never started"
        time.sleep(0.05)

    if terminal:
        os.killpg(process.pid, signal.SIGINT)
    else:
        process.send_signal(signal.SIGTERM)
    _, errors = process.communicate(timeout=30)

    assert process.returncode == 130, errors
    assert "interrupted" in errors
    assert "without a sandbox" not in errors
    assert processes_running(wine) == []
