"""Tests for the memory limit of a run."""

from __future__ import annotations

import argparse
import logging
import os
import shutil
import sys
from pathlib import Path

import pytest

import unfit

GIB = 1024**3


@pytest.fixture(autouse=True)
def sixteen_gib(monkeypatch: pytest.MonkeyPatch) -> None:
    """Pretend the machine has 16 GiB of RAM."""
    monkeypatch.setattr(unfit, "total_memory", lambda: 16 * GIB)


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("75%", 12 * GIB),
        ("12.5 %", 2 * GIB),
        ("100%", 16 * GIB),
        ("8G", 8 * GIB),
        ("8gb", 8 * GIB),
        ("1.5GiB", 3 * GIB // 2),
        ("2048M", 2 * GIB),
    ],
)
def test_max_memory_takes_a_share_or_an_amount(value: str, expected: int) -> None:
    assert unfit.parse_max_memory(value) == expected


@pytest.mark.parametrize("value", ["", "8", "-5%", "101%", "0%", "512M", "lots", "8X"])
def test_max_memory_refuses_other_values(value: str) -> None:
    with pytest.raises(argparse.ArgumentTypeError):
        unfit.parse_max_memory(value)


def test_the_default_is_three_quarters_of_the_memory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    normal = unfit.default_max_memory()
    monkeypatch.setattr(unfit, "total_memory", lambda: None)

    assert normal == 12 * GIB
    assert unfit.default_max_memory() is None
    assert unfit.parse_max_memory("8G") == 8 * GIB


CLS_CONFIG = (
    b"[Srep]\r\nMemory=60%-2048m\r\n"
    b"[lollypop2]\r\nMaxMemoryUsage=75%-10m\r\n"
    b"[small]\r\nMaxMemoryUsage=512m\r\n"
    b"[magic]\r\nBufsize=512k\r\n"
    b"[magicl]\r\nldmfMaxMemoryUsage=1024m\r\nMaxMemoryUsage=10%\r\n"
)
ARC_CONFIG = (
    b"[External compressor:xt3dd]\r\nheader    = 0\r\n"
    b"unpackcmd = xtool.exe decode -t100p -dm50p - - <stdin> <stdout>\r\n"
    b"[External compressor:own]\r\n"
    b"unpackcmd = tools\\xtool.exe decode -t100p - - <stdin> <stdout>\r\n"
    b"[External compressor:named]\r\n"
    b"unpackcmd = other\\xtool.exe decode -t100p -dm50p - - <stdin> <stdout>\r\n"
    b"[External compressor:changed]\r\n"
    b"unpackcmd = ztool.exe d - - <stdin> <stdout>\r\n"
)
LOW_MEMORY_LITERALS = [
    *("{tmp}\\CLS.ini", "{app}", "TempPath", "Srep"),
    *("{tmp}\\CLS.ini", "512m", "Memory", "Srep"),
    *("{tmp}\\CLS.ini", "1280m", "MaxMemoryUsage", "lollypop2"),
    *("{tmp}\\CLS.ini", "1024m", "MaxMemoryUsage", "magic"),
    *("{tmp}\\CLS.ini", "1024m", "MaxMemoryUsage", "absent"),
    "{tmp}\\arc.ini",
    "xtool.exe decode -t4 -dm10p - - <stdin> <stdout>",
    "unpackcmd",
    "External compressor:xt3dd",
    "{tmp}\\arc.ini",
    "xtool.exe decode -t4 -dm10p - - <stdin> <stdout>",
    "unpackcmd",
    "External compressor:named",
    "{tmp}\\arc.ini",
    "xtool.exe decode -t4 -dm10p - - <stdin> <stdout>",
    "unpackcmd",
    "External compressor:changed",
]


@pytest.fixture
def tools(tmp_path: Path) -> Path:
    """A folder with the two .ini files of the extractor's tools."""
    (tmp_path / "cls.ini").write_bytes(CLS_CONFIG)
    (tmp_path / "arc.ini").write_bytes(ARC_CONFIG)
    return tmp_path


def test_decompressors_get_a_share_unless_they_ask_for_less(tools: Path) -> None:
    settings = unfit.parse_low_memory_settings(LOW_MEMORY_LITERALS)

    unfit.limit_tools(tools, 24 * GIB, settings)

    assert (tools / "cls.ini").read_bytes() == CLS_CONFIG.replace(b"75%-10m", b"8192m")
    assert (tools / "arc.ini").read_bytes() == ARC_CONFIG
    assert sorted(entry.name for entry in tools.iterdir()) == ["arc.ini", "cls.ini"]


def test_a_low_limit_uses_the_settings_of_the_installer(tools: Path) -> None:
    settings = unfit.parse_low_memory_settings(LOW_MEMORY_LITERALS)

    unfit.limit_tools(tools, 6 * GIB, settings)

    assert len(settings) == 7, "the temp folder is not a memory setting"
    assert (tools / "cls.ini").read_bytes() == (
        b"[Srep]\r\nMemory=512m\r\n"
        b"[lollypop2]\r\nMaxMemoryUsage=1280m\r\n"
        b"[small]\r\nMaxMemoryUsage=512m\r\n"
        b"[magic]\r\nMaxMemoryUsage=1024m\r\nBufsize=512k\r\n"
        b"[magicl]\r\nldmfMaxMemoryUsage=1024m\r\nMaxMemoryUsage=10%\r\n"
    )
    assert (tools / "arc.ini").read_bytes() == (
        b"[External compressor:xt3dd]\r\nheader    = 0\r\n"
        b"unpackcmd=xtool.exe decode -t4 -dm10p - - <stdin> <stdout>\r\n"
        b"[External compressor:own]\r\n"
        b"unpackcmd = tools\\xtool.exe decode -t4 - - <stdin> <stdout>\r\n"
        b"[External compressor:named]\r\n"
        b"unpackcmd=other\\xtool.exe decode -t4 -dm10p - - <stdin> <stdout>\r\n"
        b"[External compressor:changed]\r\n"
        b"unpackcmd=ztool.exe d - - <stdin> <stdout>\r\n"
    )


def test_a_low_limit_without_installer_settings_still_limits(tools: Path) -> None:
    unfit.limit_tools(tools, 6 * GIB)

    assert (tools / "cls.ini").read_bytes() == CLS_CONFIG.replace(b"75%-10m", b"2048m")
    assert (tools / "arc.ini").read_bytes() == ARC_CONFIG


def test_the_limit_is_written_once_the_extractor_is_ready(tmp_path: Path) -> None:
    tools = tmp_path / unfit.EXTRACTOR_TOOLS
    tools.mkdir(parents=True)
    config = tools / "CLS.ini"
    config.write_bytes(b"MaxMemoryUsage=75%-10m")
    limiter = unfit.MemoryLimiter(tmp_path, 24 * GIB)

    limiter.on_line("==> Running under Wine 11.0\n")
    limiter.on_line("==> Unpacking installer files from setup.exe\n")
    early = config.read_bytes()
    limiter.on_line("==> Filled installer placeholders in CLS.ini\n")

    assert early == b"MaxMemoryUsage=75%-10m"
    assert config.read_bytes() == b"MaxMemoryUsage=8192m"


def test_no_scope_without_systemd(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(shutil, "which", lambda _name: None)

    assert unfit.scope_command(8 * GIB) == []


def test_no_scope_when_systemd_refuses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    refusing = tmp_path / "systemd-run"
    refusing.write_text("#!/bin/sh\nexit 1\n")
    refusing.chmod(0o755)
    monkeypatch.setattr(shutil, "which", lambda _name: str(refusing))

    assert unfit.scope_command(8 * GIB) == []


def needs_scope() -> list[str]:
    """Return a scope with a 64 MiB limit, or skip the test."""
    bwrap = shutil.which("bwrap")
    scope = unfit.scope_command(64 * 1024**2)
    group = unfit.cgroup_folder(os.getpid())
    if bwrap is None or not scope or not (group / "memory.events").is_file():
        pytest.skip("needs bubblewrap and a systemd user session with memory control")
    return scope


@pytest.mark.real_sandbox
@pytest.mark.parametrize(("size", "exceeds"), [(1, False), (512, True)])
def test_only_the_program_over_the_limit_is_stopped(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    size: int,
    exceeds: bool,
) -> None:
    scope = needs_scope()
    monkeypatch.setattr(unfit, "MEMORY_WATCH_INTERVAL", 0.05)
    limit = scope.index("--")
    scope[limit:limit] = ["-p", "MemorySwapMax=0"]
    greedy = f"bytearray({size} * 1024 ** 2)"
    survivor = (
        "import subprocess, sys, time;"
        f"code = subprocess.call([sys.executable, '-c', {greedy!r}]);"
        "time.sleep(0.5); sys.exit(7 if code else 0)"
    )
    command = [
        str(shutil.which("bwrap")),
        *("--unshare-all", "--die-with-parent", "--ro-bind", "/", "/", "--dev", "/dev"),
        *("--proc", "/proc", sys.executable, "-c", survivor),
    ]

    with caplog.at_level(logging.ERROR):
        code = unfit.run_in_sandbox(command, scope)

    assert code == (7 if exceeds else 0)
    assert ("reached its memory limit" in caplog.text) is exceeds
