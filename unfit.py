#!/usr/bin/env python3
"""unfit - verify and unpack FitGirl and DODI repacks on Linux and macOS.

FitGirl ``.bin`` volumes are produced by FitGirl's own modified FreeArc
(``unarc.dll`` shipped inside ``setup.exe``), so stock ``unarc`` cannot read
them.  This script drives ``fitgirl-extractor.exe`` (which calls that DLL under
Wine), and adds the checks that matter on POSIX systems: hash verification of
the ``.bin`` volumes, path and disk-space validation, a persistent Wine
prefix, and a post-extraction pass that repairs files the installer would have
moved.  DODI ``.doi`` volumes are FreeArc archives as well; they carry no
checksum list and are handed to the extractor through ``.bin`` links.
"""

from __future__ import annotations

import argparse
import configparser
import contextlib
import dataclasses
import functools
import hashlib
import http.client
import json
import logging
import lzma
import os
import platform
import re
import shlex
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
import zlib
from collections import Counter, deque
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import BinaryIO, NamedTuple, TextIO

UNFIT_VERSION = "0.3.0"
EXTRACTOR_VERSION = "0.2.1"
EXTRACTOR_SHA256 = "d4dbe676ee1b9eb23b9dc416ec69654da717c59aa89cb125557b11af59d98054"
EXTRACTOR_URL = (
    "https://github.com/pisek/fitgirl-extractor/releases/download/"
    f"v{EXTRACTOR_VERSION}/fitgirl-extractor.exe"
)

LOGGER = logging.getLogger("unfit")


def user_dir(variable: str, linux_default: str, macos_default: str) -> Path:
    """Return a per-user unfit folder: the variable if set, else the platform default.

    Args:
        variable: Environment variable that overrides the default.
        linux_default: Default below the home folder elsewhere than macOS.
        macos_default: Default below the home folder on macOS.

    Returns:
        The folder, with ``~`` expanded.
    """
    override = os.environ.get(variable)
    if override:
        return Path(override).expanduser()
    default = macos_default if sys.platform == "darwin" else linux_default
    return Path.home() / default


def default_data_dir() -> Path:
    """Return the default folder for cached tools and the Wine prefix.

    Returns:
        ``$UNFIT_DATA_DIR``, or the platform default.
    """
    return user_dir(
        "UNFIT_DATA_DIR", ".local/share/unfit", "Library/Application Support/unfit"
    )


def default_state_dir() -> Path:
    """Return the default folder for extraction logs.

    Returns:
        ``$UNFIT_STATE_DIR``, or the platform default.
    """
    return user_dir("UNFIT_STATE_DIR", ".local/state/unfit", "Library/Logs/unfit")


def default_config_dir() -> Path:
    """Return the default folder for the settings file.

    Returns:
        ``$UNFIT_CONFIG_DIR``, or the platform default.
    """
    return user_dir(
        "UNFIT_CONFIG_DIR", ".config/unfit", "Library/Application Support/unfit"
    )


DATA_DIR = default_data_dir()
STATE_DIR = default_state_dir()
CONFIG_DIR = default_config_dir()
SETTINGS_NAME = "settings.ini"
PREFIX_DIR = DATA_DIR / "wineprefix"
EXTRACTOR_PATH = DATA_DIR / "fitgirl-extractor.exe"

CHUNK_SIZE = 8 << 20
SPACE_MARGIN = 1 << 30
PROGRESS_INTERVAL = 1.5
REDRAW_INTERVAL = 0.2
HASH_WORKERS = min(8, os.cpu_count() or 1)
# Folders the extractor and unfit create inside the destination for their
# own work; walks of the game folder never look into them.
EXTRACTOR_WORK_DIR = ".fgtmp"
TRASH_DIR = ".unfit-trash"
TOOL_STAGING_DIR = ".unfit-tools"
ARCHIVE_SCRATCH_DIR = ".unfit-unpack"
SKIP_DIRS = frozenset(
    {EXTRACTOR_WORK_DIR, TRASH_DIR, TOOL_STAGING_DIR, ARCHIVE_SCRATCH_DIR}
)

OPTIONAL_VOLUME_PREFIXES = ("fg-selective-", "fg-optional-")
FITGIRL_VOLUME_GLOB = "fg-*.bin"
FITGIRL_VOLUME_PREFIX = "fg-"
VOLUMES_MANIFEST = "fitgirl-bins.md5"
VOLUMES_MANIFEST_GLOB = "MD5/*.md5"
SETUP_NAME = "setup.exe"
DODI_VOLUME_SUFFIX = ".doi"
EXTRACTOR_VOLUME_SUFFIX = ".bin"
MANIFEST_TAG = re.compile(r"\s*\[[^\]]*\]\s*$")
LIST_TOTAL = re.compile(r"(\d+) files?, (\d+) MB unpacked", re.IGNORECASE)
MANIFEST_DIGEST = re.compile(r"[0-9a-fA-F]{32}")
# Set by some tools (e.g. AI coding agents) for the shells they start. It stops
# Windows programs from finding executables in the current folder, and
# unarc.dll starts its decompressors (cls-srep_x64.exe, ...) by bare name from
# there; every compressed volume then fails with "archive data corrupted".
WINE_HOSTILE_VARIABLES = ("NoDefaultCurrentDirectoryInExePath",)


class UnfitError(Exception):
    """Raised for problems unfit can explain better than a traceback."""


@dataclasses.dataclass(frozen=True)
class OptionalVolumes:
    """What happens to the optional volumes of a pack, by file name."""

    unpacked: tuple[str, ...] = ()
    skipped: tuple[str, ...] = ()
    absent: tuple[str, ...] = ()


@dataclasses.dataclass(frozen=True)
class PackFiles:
    """Files that make up one repack.

    ``volumes_manifest`` is None for packs that ship no volume checksums
    (DODI). ``volumes`` leaves out the optional volumes the user skips.
    """

    pack_dir: Path
    setup: Path
    volumes: tuple[Path, ...]
    volumes_manifest: Path | None
    optional: OptionalVolumes = OptionalVolumes()


@dataclasses.dataclass(frozen=True)
class Toolchain:
    """External programs unfit drives."""

    wine: Path
    extractor: Path


@dataclasses.dataclass(frozen=True)
class RunOptions:
    """Settings for one extraction run."""

    dest: Path
    log_path: Path
    skip_md5: bool = False
    skip_verify: bool = False
    skip_post_install: bool = False
    allow_partial: bool = False
    verbose: bool = False
    echo: bool = True
    overwrite: bool = False
    max_memory: int | None = None


class BadFile(NamedTuple):
    """A manifest entry whose digest did not match."""

    path: str
    expected: str
    actual: str


@dataclasses.dataclass(frozen=True)
class Move:
    """A file that belongs at ``target`` but sits at ``source``.

    ``copy`` is set when another entry already claimed ``source``: the
    manifest lists the same file twice, so it is copied instead of moved.
    """

    source: Path
    target: Path
    copy: bool = False


@dataclasses.dataclass
class VerifyReport:
    """Outcome of hashing a set of files against a manifest."""

    total: int = 0
    ok: list[str] = dataclasses.field(default_factory=list)
    bad: list[BadFile] = dataclasses.field(default_factory=list)
    missing: list[str] = dataclasses.field(default_factory=list)

    @property
    def clean(self) -> bool:
        """Return True when every manifest entry matched.

        Returns:
            True when nothing is bad or missing.
        """
        return not self.bad and not self.missing


class ProgressBar:
    """Single-line progress renderer that can be cleared for log lines."""

    def __init__(self, *, enabled: bool, stream: TextIO | None = None) -> None:
        """Create a bar; ``enabled=False`` makes every call a no-op."""
        self._enabled = enabled
        self._stream = stream if stream is not None else sys.stderr
        self._lock = threading.Lock()

    @property
    def enabled(self) -> bool:
        """Return True when this bar renders anything.

        Returns:
            The ``enabled`` flag given at construction.
        """
        return self._enabled

    def render(self, done: int, total: int, label: str, start: float) -> None:
        """Draw one progress line for a transfer in progress.

        Args:
            done: Bytes processed so far.
            total: Bytes expected in total.
            label: Text in front of the numbers.
            start: ``time.monotonic()`` when the transfer started.
        """
        if not self._enabled:
            return
        percent = 100.0 if total <= 0 else min(100.0, done * 100.0 / total)
        elapsed = max(time.monotonic() - start, 0.001)
        speed = done / elapsed / (1024 * 1024)
        text = (
            f"{label} {percent:5.1f}% "
            f"{done / 1024**3:6.2f}/{total / 1024**3:6.2f} GiB "
            f"{speed:6.1f} MiB/s"
        )
        with self._lock:
            self._stream.write("\r\033[K" + text)
            self._stream.flush()

    def clear(self) -> None:
        """Erase the current progress line."""
        if not self._enabled:
            return
        with self._lock:
            self._stream.write("\r\033[K")
            self._stream.flush()


def is_safe_relative(relative_path: str) -> bool:
    """Return True when a manifest path stays inside the extraction root.

    Args:
        relative_path: POSIX-style path from a manifest.

    Returns:
        False for absolute paths and paths with ``..``.
    """
    path = PurePosixPath(relative_path)
    return not path.is_absolute() and not any(part == ".." for part in path.parts)


def parse_md5_manifest(text: str) -> dict[str, str]:
    r"""Parse a FitGirl ``*.md5`` manifest into ``relative path -> digest``.

    Entries that would escape the extraction root are dropped: the manifest
    comes from the downloaded pack and is not trusted with paths outside it.

    Args:
        text: Manifest content, with lines like ``<md5> *..\fg-01.bin``.

    Returns:
        Mapping of POSIX-style relative paths to lowercase MD5 digests.
    """
    entries: dict[str, str] = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith(";"):
            continue
        digest, separator, path = line.partition(" ")
        if not separator or not MANIFEST_DIGEST.fullmatch(digest):
            continue
        relative = path.strip().lstrip("*").strip().replace("\\", "/")
        while relative.startswith(("../", "./")):
            relative = relative[3:] if relative.startswith("../") else relative[2:]
        if relative and is_safe_relative(relative):
            entries[relative] = digest.lower()
    return entries


def decode_pack_text(data: bytes) -> str:
    """Decode text from a pack the way its author most likely wrote it.

    Args:
        data: The bytes.

    Returns:
        The text, read as UTF-8 (with or without a byte order mark) when the
        bytes are valid UTF-8 and as Windows-1252 otherwise. Bytes that
        Windows-1252 does not define become U+FFFD.
    """
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return data.decode("cp1252", errors="replace")


def read_md5_manifest(path: Path) -> dict[str, str]:
    """Read and parse a manifest file.

    Each line is decoded on its own, see :func:`decode_pack_text`: installers
    append lists of optional parts, which can be written differently.

    Args:
        path: The ``*.md5`` file.

    Returns:
        Mapping of relative paths to MD5 digests, see :func:`parse_md5_manifest`.
    """
    lines = path.read_bytes().splitlines()
    return parse_md5_manifest("\n".join(map(decode_pack_text, lines)))


def derive_dest_name(pack_dir: Path) -> str:
    """Derive a destination folder name from the repack folder name.

    Trailing bracketed tags such as ``[FitGirl Repack]`` are dropped.

    Args:
        pack_dir: The repack folder.

    Returns:
        The folder name without its tag, or the plain name if nothing is left.
    """
    name = MANIFEST_TAG.sub("", pack_dir.name).strip(" -_")
    return name or pack_dir.name


def parse_unpacked_bytes(listing: str) -> int:
    """Sum the unpacked sizes reported by ``fitgirl-extractor --list``.

    The tool prints one ``N files, X MB unpacked, Y MB packed`` line per
    volume, and reports MiB under an ``MB`` label.

    Args:
        listing: The extractor's listing output.

    Returns:
        The unpacked size in bytes; 0 when no size line was found.
    """
    return sum(
        int(match.group(2)) * 1024 * 1024 for match in LIST_TOTAL.finditer(listing)
    )


def is_fitgirl_volume(path: Path) -> bool:
    """Tell whether a file is named like a FitGirl volume (``fg-*.bin``).

    Args:
        path: The file.

    Returns:
        True for a FitGirl volume name, whatever its case.
    """
    name = path.name.lower()
    return name.startswith(FITGIRL_VOLUME_PREFIX) and name.endswith(
        EXTRACTOR_VOLUME_SUFFIX
    )


def missing_volumes(pack_dir: Path, manifest: Path) -> list[str]:
    """List the required volumes that are not in the pack folder.

    Args:
        pack_dir: The repack folder.
        manifest: The pack's checksum list, which names every volume.

    Returns:
        Missing volumes, without the optional ones, in name order.
    """
    listings = FolderListings()
    missing: list[str] = []
    for relative in sorted(read_md5_manifest(manifest)):
        found = find_ignoring_case(pack_dir, relative, listings)
        if (found is None or not found.is_file()) and not is_optional_volume(relative):
            missing.append(relative)
    return missing


def incomplete_pack(pack_dir: Path, missing: Sequence[str]) -> UnfitError:
    """Build the error for a pack that lacks some of its own files.

    Args:
        pack_dir: The repack folder.
        missing: What is not there, at least one entry.

    Returns:
        The error to raise.
    """
    names = " and ".join(filter(None, [", ".join(missing[:-1]), missing[-1]]))
    return UnfitError(
        f"the pack is incomplete, {names} missing in {pack_dir} - "
        "download the missing files again"
    )


def check_essential_files(pack_dir: Path) -> None:
    """Check that a FitGirl pack has its installer, checksum list and volumes.

    Every missing file is named at once. When only some volumes are missing,
    that is left to :func:`check_volumes_present`, since a run can skip them.

    Args:
        pack_dir: The repack folder.

    Raises:
        UnfitError: When the installer, the checksum list or every volume is
            missing. Folders that hold no trace of a FitGirl pack pass.
    """
    files = [path for path in pack_dir.iterdir() if path.is_file()]
    has_volumes = any(is_fitgirl_volume(path) for path in files)
    manifest = find_volumes_manifest(pack_dir)
    volumes = missing_volumes(pack_dir, manifest) if manifest is not None else []
    if not has_volumes and not any(is_fitgirl_volume(Path(name)) for name in volumes):
        return
    missing: list[str] = []
    if not any(path.name.lower() == SETUP_NAME for path in files):
        missing.append(SETUP_NAME)
    if manifest is None:
        missing.append(VOLUMES_MANIFEST_GLOB)
    if missing or not has_volumes:
        raise incomplete_pack(pack_dir, [*missing, *volumes])


def find_setup(pack_dir: Path) -> Path:
    """Locate the repack's ``setup.exe``, whatever its case.

    Args:
        pack_dir: The repack folder.

    Returns:
        The installer.

    Raises:
        UnfitError: If the folder is missing or holds no ``setup.exe``.
    """
    if not pack_dir.is_dir():
        raise UnfitError(f"not a directory: {pack_dir}")
    files = sorted(path for path in pack_dir.iterdir() if path.is_file())
    for path in files:
        if path.name.lower() == SETUP_NAME:
            return path
    if any(
        is_fitgirl_volume(path) or path.suffix.lower() == DODI_VOLUME_SUFFIX
        for path in files
    ):
        raise incomplete_pack(pack_dir, [SETUP_NAME])
    raise UnfitError(f"no setup.exe in {pack_dir} - is this a supported repack?")


def find_pack_files(pack_dir: Path) -> PackFiles:
    """Locate ``setup.exe``, the volumes and, for FitGirl, the MD5 manifest.

    FitGirl volumes are ``fg-*.bin`` and come with ``MD5/*.md5``. DODI
    volumes are ``*.doi`` and ship no checksums. Some other InnoSetup/FreeArc
    repacks ship plain ``*.bin`` volumes with no checksum list; they are
    accepted after the FitGirl and DODI checks.

    Args:
        pack_dir: The repack folder.

    Returns:
        The files that make up the repack.

    Raises:
        UnfitError: If the folder is not a recognised repack, or lacks files
            that no run can do without.
    """
    if pack_dir.is_dir():
        check_essential_files(pack_dir)
    setup = find_setup(pack_dir)
    files = sorted(path for path in pack_dir.iterdir() if path.is_file())
    bins = tuple(path for path in files if is_fitgirl_volume(path))
    if bins:
        return PackFiles(pack_dir, setup, bins, find_volumes_manifest(pack_dir))
    dodi = tuple(path for path in files if path.suffix.lower() == DODI_VOLUME_SUFFIX)
    if dodi:
        return PackFiles(pack_dir, setup, dodi, None)
    generic_bins = tuple(
        path for path in files if path.suffix.lower() == EXTRACTOR_VOLUME_SUFFIX
    )
    if generic_bins:
        return PackFiles(pack_dir, setup, generic_bins, None)
    raise UnfitError(
        f"no {FITGIRL_VOLUME_GLOB}, *{DODI_VOLUME_SUFFIX}, "
        f"or *{EXTRACTOR_VOLUME_SUFFIX} volumes in {pack_dir}"
    )


def find_volumes_manifest(pack_dir: Path) -> Path | None:
    """Find FitGirl's checksum list of the volumes, ``MD5/fitgirl-bins.md5``.

    The folder and file names match without regard to case; when the list
    has another name, the first ``*.md5`` file is used.

    Args:
        pack_dir: The repack folder.

    Returns:
        The checksum list, or None when the pack has none.
    """
    folder = find_ignoring_case(pack_dir, "MD5")
    manifests = (
        sorted(
            path
            for path in folder.iterdir()
            if path.is_file() and path.suffix.lower() == ".md5"
        )
        if folder is not None and folder.is_dir()
        else []
    )
    if not manifests:
        return None
    preferred = [path for path in manifests if path.name.lower() == VOLUMES_MANIFEST]
    return (preferred or manifests)[0]


def extractor_dir(pack: PackFiles) -> Path:
    """Folder the extractor will read: the pack, or a staging folder.

    ``fitgirl-extractor`` only picks up ``*.bin`` archives, so a pack with
    other volume names is linked into a per-process folder under the state
    folder (see :func:`extractor_source`).

    Args:
        pack: The repack.

    Returns:
        The folder to pass to the extractor.
    """
    if all(volume.suffix.lower() == EXTRACTOR_VOLUME_SUFFIX for volume in pack.volumes):
        return pack.pack_dir
    return STATE_DIR / "staging" / str(os.getpid())


@contextlib.contextmanager
def extractor_source(pack: PackFiles) -> Iterator[Path]:
    """Yield the folder to hand ``fitgirl-extractor``.

    The extractor only picks up ``*.bin`` archives. DODI ``.doi`` volumes are
    the same FreeArc format, so they are linked into a staging folder with a
    ``.bin`` name, next to a ``setup.exe`` link; the folder is removed
    afterwards. Packs whose volumes are already ``.bin`` are used in place.

    Args:
        pack: The repack.

    Yields:
        The pack folder, or the staging folder.

    Raises:
        UnfitError: When the staging folder cannot be prepared.
    """
    staging = extractor_dir(pack)
    if staging == pack.pack_dir:
        yield staging
        return
    if not remove_tree(staging):
        raise UnfitError(f"cannot clear {staging}")
    staging.mkdir(parents=True)
    try:
        (staging / "setup.exe").symlink_to(pack.setup)
        for volume in pack.volumes:
            link = staging / volume.with_suffix(EXTRACTOR_VOLUME_SUFFIX).name
            link.symlink_to(volume)
        yield staging
    finally:
        remove_tree(staging)


def is_optional_volume(relative_path: str) -> bool:
    """Return True for volumes FitGirl ships as optional downloads.

    Both selective-download (``fg-selective-*``) and optional
    (``fg-optional-*``) volumes can be missing: the installer works without
    them, even though ``fitgirl-bins.md5`` lists every volume.

    Args:
        relative_path: Volume path from the bins manifest.

    Returns:
        True for optional volumes.
    """
    name = PurePosixPath(relative_path).name.lower()
    return any(name.startswith(prefix) for prefix in OPTIONAL_VOLUME_PREFIXES)


# --- choosing optional volumes -------------------------------------------------

SELECTIVE_VOLUME_PREFIX = "fg-selective-"
# The languages volumes are named after. "mexican" and "brazilian" stand for
# Latin American Spanish and Brazilian Portuguese.
VOLUME_LANGUAGES = frozenset(
    {
        "arabic",
        "brazilian",
        "bulgarian",
        "chinese",
        "croatian",
        "czech",
        "danish",
        "dutch",
        "english",
        "finnish",
        "french",
        "german",
        "greek",
        "hebrew",
        "hindi",
        "hungarian",
        "indonesian",
        "italian",
        "japanese",
        "korean",
        "malay",
        "mexican",
        "norwegian",
        "persian",
        "polish",
        "portuguese",
        "romanian",
        "russian",
        "serbian",
        "slovak",
        "spanish",
        "swedish",
        "thai",
        "turkish",
        "ukrainian",
        "vietnamese",
    }
)


@dataclasses.dataclass(frozen=True)
class VolumeChoice:
    """Which optional volumes the user wants.

    ``skip`` has names as :func:`volume_label` gives them, or ``all``;
    ``languages`` is empty when every language is wanted.
    """

    skip: tuple[str, ...] = ()
    languages: tuple[str, ...] = ()


def volume_label(name: str) -> str:
    """Return the part of an optional volume's name that says what is in it.

    Args:
        name: A file name such as ``fg-optional-german-vo.bin``, or a part.

    Returns:
        Lowercase words joined by hyphens, such as ``german-vo``.
    """
    label = name.strip().lower().removesuffix(EXTRACTOR_VOLUME_SUFFIX)
    for prefix in OPTIONAL_VOLUME_PREFIXES:
        label = label.removeprefix(prefix)
    return "-".join(re.findall(r"[^\W_]+", label))


def has_label(volume: str, name: str) -> bool:
    """Tell whether a volume's label contains a name, as whole words.

    Args:
        volume: The volume's file name.
        name: The name, e.g. ``german`` or ``german-vo``.

    Returns:
        True when it does.
    """
    return f"-{volume_label(name)}-" in f"-{volume_label(volume)}-"


def parse_skip_optional(value: str) -> tuple[str, ...]:
    """Read a ``--skip-optional`` value.

    Args:
        value: Names separated by commas, or ``none``.

    Returns:
        The labels to skip.
    """
    labels = tuple(filter(None, map(volume_label, value.split(","))))
    return () if labels == ("none",) else labels


def parse_languages(value: str) -> tuple[str, ...]:
    """Read a ``--languages`` value.

    Args:
        value: Languages separated by commas, or ``all``.

    Returns:
        The languages; empty for all of them.

    Raises:
        argparse.ArgumentTypeError: For a language no volume is named after,
            since a typing mistake would skip the volumes that are wanted.
    """
    languages = tuple(filter(None, map(volume_label, value.split(","))))
    if languages == ("all",):
        return ()
    unknown = [name for name in languages if name not in VOLUME_LANGUAGES]
    if unknown:
        raise argparse.ArgumentTypeError(
            f"unknown language {', '.join(unknown)}; "
            f"known: all, {', '.join(sorted(VOLUME_LANGUAGES))}"
        )
    return languages


def other_languages(volumes: Sequence[str], languages: Sequence[str]) -> list[str]:
    """List the volumes that are only for languages the user does not want.

    A game needs at least one of its ``fg-selective-*`` languages. When none
    of those present is wanted, they are all kept.

    Args:
        volumes: File names of the optional volumes in the pack folder.
        languages: The wanted languages; empty for all.

    Returns:
        The volumes to skip.
    """
    if not languages:
        return []
    spoken = {name: set(volume_label(name).split("-")) for name in volumes}
    unwanted = [
        name
        for name, words in spoken.items()
        if words & VOLUME_LANGUAGES and not words & set(languages)
    ]
    selective = [
        name
        for name, words in spoken.items()
        if name.lower().startswith(SELECTIVE_VOLUME_PREFIX) and words & VOLUME_LANGUAGES
    ]
    if selective and set(selective) <= set(unwanted):
        print(
            f"note: no {' or '.join(languages)} among {', '.join(selective)}; the "
            "game needs one of them, so all are kept"
        )
        return [name for name in unwanted if name not in selective]
    return unwanted


def choose_optional(pack_dir: Path, choice: VolumeChoice) -> OptionalVolumes:
    """Decide which optional volumes of a pack to unpack, and say so.

    Args:
        pack_dir: The repack folder.
        choice: What the user wants.

    Returns:
        The optional volumes that are unpacked, skipped, and not downloaded.

    Raises:
        UnfitError: When the pack's checksum list cannot be read.
    """
    present = sorted(
        path.name
        for path in pack_dir.iterdir()
        if path.is_file() and is_fitgirl_volume(path) and is_optional_volume(path.name)
    )
    manifest = find_volumes_manifest(pack_dir)
    listed = read_md5_manifest(manifest) if manifest is not None else {}
    lowered = {name.lower() for name in present}
    absent = tuple(
        name
        for name in sorted(PurePosixPath(relative).name for relative in listed)
        if is_optional_volume(name) and name.lower() not in lowered
    )
    others = other_languages(present, choice.languages)
    skipped = tuple(
        name
        for name in present
        if name in others
        or any(label == "all" or has_label(name, label) for label in choice.skip)
    )
    known = (*present, *absent)
    for label in choice.skip:
        if (
            known
            and label != "all"
            and not any(has_label(name, label) for name in known)
        ):
            print(f"note: no optional volume matches {label}: {', '.join(known)}")
    if skipped:
        print(f"skipping optional volume(s): {', '.join(skipped)}")
    unpacked = tuple(name for name in present if name not in skipped)
    return OptionalVolumes(unpacked, skipped, absent)


def without_skipped(pack: PackFiles, choice: VolumeChoice) -> PackFiles:
    """Leave the optional volumes the user does not want out of a pack.

    Args:
        pack: The repack.
        choice: What the user wants.

    Returns:
        The pack without them.

    Raises:
        UnfitError: When the pack's checksum list cannot be read.
    """
    optional = choose_optional(pack.pack_dir, choice)
    volumes = tuple(path for path in pack.volumes if path.name not in optional.skipped)
    return dataclasses.replace(pack, volumes=volumes, optional=optional)


def hash_file(
    path: Path,
    on_chunk: Callable[[int], None] | None = None,
    stop: threading.Event | None = None,
) -> str:
    """Return the MD5 hex digest of ``path``.

    Args:
        path: File to hash.
        on_chunk: Called with the size of every chunk read, for progress.
        stop: When set, hashing gives up at the next chunk.

    Returns:
        The lowercase hex digest.

    Raises:
        UnfitError: When ``stop`` was set.
    """
    digest = hashlib.md5(usedforsecurity=False)
    with path.open("rb") as handle:
        while chunk := handle.read(CHUNK_SIZE):
            if stop is not None and stop.is_set():
                raise UnfitError(f"hashing {path.name} was stopped")
            digest.update(chunk)
            if on_chunk is not None:
                on_chunk(len(chunk))
    return digest.hexdigest()


class ByteProgress:
    """Thread-safe byte counter that redraws a progress line a few times a second."""

    def __init__(self, bar: ProgressBar, total: int, label: str) -> None:
        """Start counting towards ``total`` bytes.

        Args:
            bar: Progress renderer.
            total: Bytes expected in total.
            label: Text in front of the numbers.
        """
        self._bar = bar
        self._total = total
        self._label = label
        self._done = 0
        self._start = time.monotonic()
        self._drawn = 0.0
        self._lock = threading.Lock()

    def add(self, count: int) -> None:
        """Count processed bytes and redraw at most every ``REDRAW_INTERVAL``.

        Args:
            count: Bytes processed since the last call.
        """
        with self._lock:
            self._done += count
            now = time.monotonic()
            if now - self._drawn < REDRAW_INTERVAL:
                return
            self._drawn = now
            done = self._done
        self._bar.render(done, self._total, self._label, self._start)


class FolderListings:
    """Folder contents by lowercase name, each folder read once.

    Only valid while nothing is created or renamed in those folders, e.g. for
    one verification pass.
    """

    def __init__(self) -> None:
        """Start with nothing read."""
        self._names: dict[Path, dict[str, str]] = {}

    def match(self, folder: Path, name: str) -> Path | None:
        """Find the entry of ``folder`` whose name matches ``name`` ignoring case.

        When several entries differ only in case, the first in sorted order
        wins, so the choice does not depend on directory order.

        Args:
            folder: The folder to look in.
            name: One path component.

        Returns:
            The entry, or None when there is none or the folder is unreadable.
        """
        names = self._names.get(folder)
        if names is None:
            names = {}
            with contextlib.suppress(OSError):
                for entry in sorted(os.listdir(folder)):
                    names.setdefault(entry.lower(), entry)
            self._names[folder] = names
        actual = names.get(name.lower())
        return folder / actual if actual is not None else None


def find_ignoring_case(
    root: Path, relative: str, listings: FolderListings | None = None
) -> Path | None:
    """Locate ``relative`` under ``root`` the way Windows would, ignoring case.

    The extractor runs under Wine, which matches names without regard to case,
    so one folder can be created as ``data`` while the checksum list spells it
    ``Data``.

    Args:
        root: Folder the path is relative to.
        relative: Path with ``/`` separators, as in the checksum list.
        listings: Folder listings to reuse within one pass.

    Returns:
        The existing path, or None when some component has no match.
    """
    try:
        path = resolve_case_insensitive(root, relative, listings)
    except UnfitError:
        return None
    return path if path.exists() else None


def verify_against_manifest(
    root: Path,
    manifest: Mapping[str, str],
    bar: ProgressBar | None = None,
) -> VerifyReport:
    """Hash every manifest entry under ``root`` and classify the results.

    Files are hashed ``HASH_WORKERS`` at a time; MD5 releases the GIL, so
    packs made of several large files verify several times faster. A file
    that cannot be read counts as bad, and an interrupt stops every worker
    at its next chunk instead of hashing the rest first.

    Args:
        root: Folder the manifest paths are relative to.
        manifest: Mapping of relative paths to expected MD5 digests.
        bar: Progress renderer, or None for no progress.

    Returns:
        Which entries matched, differed or were missing.
    """
    present: dict[str, Path] = {}
    listings = FolderListings()
    for relative in manifest:
        found = find_ignoring_case(root, relative, listings)
        if found is not None and found.is_file():
            present[relative] = found
    total = sum(path.stat().st_size for path in present.values())
    progress = (
        ByteProgress(bar, total, "verifying")
        if bar is not None and bar.enabled
        else None
    )
    on_chunk = progress.add if progress is not None else None
    stop = threading.Event()

    def digest_of(path: Path) -> str:
        """Hash one file, describing a read error instead of raising it."""
        try:
            return hash_file(path, on_chunk, stop)
        except OSError as error:
            return f"<unreadable: {error.strerror or error}>"

    pool = ThreadPoolExecutor(max_workers=HASH_WORKERS)
    try:
        digests = dict(zip(present, pool.map(digest_of, present.values()), strict=True))
    except BaseException:
        stop.set()
        raise
    finally:
        pool.shutdown(wait=True, cancel_futures=True)
    if bar is not None:
        bar.clear()
    report = VerifyReport(total=len(manifest))
    for relative, expected in sorted(manifest.items()):
        actual = digests.get(relative)
        if actual is None:
            report.missing.append(relative)
        elif actual == expected:
            report.ok.append(relative)
        else:
            report.bad.append(BadFile(relative, expected, actual))
    return report


def describe_report(report: VerifyReport, *, optional_missing: bool = False) -> str:
    """Render a one-line verification summary.

    Args:
        report: Verification outcome.
        optional_missing: Mention missing optional volumes as ignored.

    Returns:
        A summary such as ``3 ok, 0 bad, 1 missing``.
    """
    summary = (
        f"{len(report.ok)} ok, {len(report.bad)} bad, {len(report.missing)} missing"
    )
    optional = sum(1 for relative in report.missing if is_optional_volume(relative))
    if optional_missing and optional:
        summary += f" ({optional} optional volume(s) ignored)"
    return summary


def plan_root_fixups(root: Path, manifest: Mapping[str, str]) -> list[Move]:
    """Find manifest files that unpacked above their subfolder.

    The extractor can drop a pack's folders in the root while the checksum list
    puts them under a subfolder, so ``game/data/a.pak`` may sit at ``data/a.pak``
    or at ``a.pak``. Each shorter tail of the path is tried.

    Only files whose digest matches the manifest are proposed, so a move can
    never place wrong data. A file the manifest lists where it is stays put,
    and a file two entries need is moved once and then copied. Folders that
    already exist are reused whatever their case, so no second ``Data``
    appears next to ``data``.

    Args:
        root: Extraction destination.
        manifest: Mapping from manifest to the expected layout.

    Returns:
        Moves to apply, source and target paths absolute under ``root``.
    """
    listed = {relative.lower() for relative in manifest}
    listings = FolderListings()
    claimed: dict[Path, Path] = {}
    digests: dict[Path, str] = {}
    moves: list[Move] = []
    for relative, expected in sorted(manifest.items()):
        if find_ignoring_case(root, relative, listings) is not None:
            continue
        target = resolve_case_insensitive(root, relative, listings)
        parts = PurePosixPath(relative).parts
        for start in range(1, len(parts)):
            tail = "/".join(parts[start:])
            source = find_ignoring_case(root, tail, listings)
            if source is None or not source.is_file() or tail.lower() in listed:
                continue
            if source not in digests:
                digests[source] = hash_file(source)
            if digests[source] != expected:
                continue
            if source in claimed:
                moves.append(Move(claimed[source], target, copy=True))
            else:
                claimed[source] = target
                moves.append(Move(source, target))
            break
    return moves


def apply_moves(moves: Sequence[Move]) -> None:
    """Create parent folders and move or copy each file into place.

    Args:
        moves: Files to move, see :func:`plan_root_fixups`; copies come after
            the move that put their source in place.
    """
    for move in moves:
        move.target.parent.mkdir(parents=True, exist_ok=True)
        if move.copy:
            shutil.copy2(move.source, move.target)
        else:
            shutil.move(str(move.source), str(move.target))


def directory_size(root: Path) -> int:
    """Total bytes of regular files under ``root``, skipping work folders.

    Files that disappear while the folder is walked (the extractor writes and
    deletes temporary files) are not counted, nor are :data:`SKIP_DIRS`.

    Args:
        root: Folder to measure.

    Returns:
        The size in bytes.
    """
    total = 0
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [name for name in dirnames if name not in SKIP_DIRS]
        for filename in filenames:
            with contextlib.suppress(OSError):
                total += os.stat(os.path.join(dirpath, filename)).st_size
    return total


def check_windows_ansi(path: Path) -> None:
    """Reject paths that ``unarc.dll`` cannot represent in the ANSI code page.

    Args:
        path: Path that will be passed to the extractor.

    Raises:
        UnfitError: When the path is not representable in Windows-1252.
    """
    try:
        str(path).encode("cp1252")
    except UnicodeEncodeError as error:
        raise UnfitError(
            "path is not representable in Windows-1252, unarc.dll cannot use it: "
            f"{path}"
        ) from error


def pick_wine(candidates: Sequence[Path]) -> Path | None:
    """Return the first candidate that exists and is executable.

    Args:
        candidates: Wine binaries in order of preference.

    Returns:
        The first usable binary, or None.
    """
    for candidate in candidates:
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return candidate
    return None


def proton_candidates() -> list[Path]:
    """List ``wine`` binaries from installed Proton runtimes, newest first.

    Returns:
        Proton Experimental first, then other runtimes by modification time.
    """
    roots = [
        Path.home() / ".steam/steam/steamapps/common",
        Path.home() / ".local/share/Steam/steamapps/common",
        Path.home() / ".steam/root/steamapps/common",
    ]
    found: list[tuple[bool, float, Path]] = []
    seen: set[Path] = set()
    for root in roots:
        if not root.is_dir():
            continue
        for runtime in root.glob("Proton*"):
            wine = runtime / "files/bin/wine"
            try:
                real = wine.resolve(strict=True)
                modified = runtime.stat().st_mtime
            except OSError:
                continue
            if real in seen or not wine.is_file():
                continue
            seen.add(real)
            found.append(("Experimental" in runtime.name, modified, wine))
    found.sort(key=lambda item: (item[0], item[1]), reverse=True)
    return [wine for _, _, wine in found]


def macos_wine_candidates() -> list[Path]:
    """List common ``wine`` binary locations on macOS.

    Heroic's plain builds come before rendering-layer variants (``*-DXMT``):
    DXMT is a DirectX-to-Metal layer for games, while unfit only runs a console
    extractor, whose FreeArc decompression has been seen to fail under it.
    Within each group the most recently installed build comes first.

    Returns:
        Homebrew, Heroic and ``Wine *.app`` paths, which may not exist.
    """
    candidates = [
        Path("/opt/homebrew/bin/wine"),
        Path("/usr/local/bin/wine"),
    ]
    heroic_root = Path.home() / "Library/Application Support/heroic/tools/wine"
    if heroic_root.is_dir():
        heroic_bins: list[tuple[bool, float, Path]] = []
        for runtime in heroic_root.iterdir():
            wine = runtime / "Contents/Resources/wine/bin/wine"
            if wine.is_file():
                heroic_bins.append(
                    ("dxmt" in runtime.name.lower(), runtime.stat().st_mtime, wine)
                )
        heroic_bins.sort(key=lambda item: (item[0], -item[1]))
        candidates.extend(wine for _, _, wine in heroic_bins)
    for app_dir in (Path("/Applications"), Path.home() / "Applications"):
        for name in ("Wine Stable.app", "Wine Staging.app", "Wine Devel.app"):
            candidates.append(app_dir / name / "Contents/Resources/wine/bin/wine")
    return candidates


def detect_wine(explicit: Path | None) -> Path:
    """Locate a Wine binary and confirm it runs.

    Args:
        explicit: The ``--wine`` argument, if given.

    Returns:
        A Wine binary that answers ``--version``.

    Raises:
        UnfitError: If nothing usable is found, a named Wine is not an
            executable file, or Wine refuses to start.
    """
    wine = locate_wine(explicit)
    check_wine(wine)
    return wine


def locate_wine(explicit: Path | None) -> Path:
    """Find the Wine binary to use, without starting it.

    Order: ``--wine``, ``$UNFIT_WINE``, ``wine`` on PATH, then platform
    locations (macOS Wine/Heroic bundles or Linux Proton runtimes). A Wine
    the user names must be usable; unfit does not fall back to another one.

    Args:
        explicit: The ``--wine`` argument, if given.

    Returns:
        An executable Wine binary.

    Raises:
        UnfitError: If nothing usable is found or a named Wine is not an
            executable file.
    """
    env_wine = os.environ.get("UNFIT_WINE")
    chosen = explicit or (Path(env_wine) if env_wine else None)
    if chosen is not None:
        wine = pick_wine([chosen.expanduser()])
        if wine is None:
            source = "--wine" if explicit is not None else "$UNFIT_WINE"
            raise UnfitError(f"{source} is not an executable file: {chosen}")
    else:
        on_path = shutil.which("wine")
        platform_candidates = (
            macos_wine_candidates() if sys.platform == "darwin" else proton_candidates()
        )
        wine = pick_wine([Path(on_path)] if on_path else []) or pick_wine(
            platform_candidates
        )
    if wine is None:
        if sys.platform == "darwin":
            raise UnfitError(
                "no wine found. Install Wine with WoW64 support (e.g. "
                "wine-stable via Homebrew or Heroic's Wine-11.18), or point "
                "unfit at one with --wine / $UNFIT_WINE."
            )
        raise UnfitError(
            "no wine found. Install Wine with WoW64 support, or point unfit at one "
            "with --wine / $UNFIT_WINE (a Proton build works too)."
        )
    return wine


def check_wine(wine: Path) -> None:
    """Confirm that Wine starts, and log its version.

    Args:
        wine: The Wine binary.

    Raises:
        UnfitError: When ``wine --version`` fails or hangs.
    """
    try:
        result = subprocess.run(
            [str(wine), "--version"],
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
    except subprocess.TimeoutExpired as error:
        raise UnfitError(f"{wine} --version did not answer within 120 s") from error
    if result.returncode != 0:
        detail = result.stderr.strip() or result.stdout.strip()
        if (
            sys.platform == "darwin"
            and platform.machine() == "arm64"
            and not Path("/Library/Apple/usr/share/rosetta/rosetta").exists()
        ):
            detail = (
                f"{detail} (Rosetta 2 appears missing; run "
                "`softwareupdate --install-rosetta`)"
            )
        raise UnfitError(f"{wine} does not run: {detail}")
    LOGGER.info("using %s (%s)", wine, result.stdout.strip())


def sha256_file(path: Path) -> str:
    """Return the SHA-256 hex digest of ``path``.

    Args:
        path: File to hash.

    Returns:
        The lowercase hex digest.
    """
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(CHUNK_SIZE):
            digest.update(chunk)
    return digest.hexdigest()


def download_extractor(target: Path) -> None:
    """Download the pinned extractor release and verify its digest.

    Args:
        target: Where to store the extractor.

    Raises:
        UnfitError: When the download fails or the digest does not match.
    """
    target.parent.mkdir(parents=True, exist_ok=True)
    LOGGER.info("downloading fitgirl-extractor %s", EXTRACTOR_VERSION)
    with tempfile.NamedTemporaryFile(
        dir=target.parent, prefix=f"{target.name}.", suffix=".part", delete=False
    ) as handle:
        temporary = Path(handle.name)
        try:
            with urllib.request.urlopen(EXTRACTOR_URL, timeout=120) as response:  # noqa: S310
                shutil.copyfileobj(response, handle, CHUNK_SIZE)
        except (OSError, http.client.HTTPException) as error:
            handle.close()
            temporary.unlink(missing_ok=True)
            raise UnfitError(f"cannot download {EXTRACTOR_URL}: {error}") from error

    actual = sha256_file(temporary)
    if actual != EXTRACTOR_SHA256:
        temporary.unlink(missing_ok=True)
        raise UnfitError(
            f"downloaded extractor has SHA-256 {actual}, expected {EXTRACTOR_SHA256}"
        )
    temporary.chmod(0o755)
    temporary.replace(target)


def ensure_extractor(explicit: Path | None) -> Path:
    """Return a usable extractor path, fetching the pinned build if needed.

    Order: ``--extractor``, ``$UNFIT_EXTRACTOR``, then the cached download, which
    is fetched again when missing or when its checksum fails.

    Args:
        explicit: The ``--extractor`` argument, if given.

    Returns:
        Path to ``fitgirl-extractor.exe``.

    Raises:
        UnfitError: When an explicit path is missing or the download fails.
    """
    env_path = os.environ.get("UNFIT_EXTRACTOR")
    if explicit is not None:
        candidate = explicit.expanduser()
    elif env_path:
        candidate = Path(env_path).expanduser()
    else:
        candidate = EXTRACTOR_PATH
    if candidate.is_file():
        if (
            explicit is None
            and not env_path
            and sha256_file(candidate) != EXTRACTOR_SHA256
        ):
            LOGGER.warning("cached extractor failed its checksum, fetching it again")
            download_extractor(candidate)
        return candidate
    if explicit is not None or env_path:
        raise UnfitError(f"extractor not found: {candidate}")
    download_extractor(candidate)
    return candidate


@dataclasses.dataclass(frozen=True)
class ExtractFlags:
    """Switches for one ``fitgirl-extractor`` run."""

    list_only: bool = False
    skip_bin_check: bool = False
    skip_verify: bool = False
    verbose: bool = False
    only: tuple[str, ...] = ()
    exclude: tuple[str, ...] = ()


def build_extract_command(
    tools: Toolchain, pack_dir: Path, dest: Path | None, flags: ExtractFlags
) -> list[str]:
    """Assemble the extractor command line for Wine.

    Args:
        tools: Wine and the extractor to run.
        pack_dir: Folder with ``setup.exe`` and the volumes.
        dest: Destination; ignored for listings.
        flags: Extractor switches.

    Returns:
        The command as a list of arguments.
    """
    command = [str(tools.wine), str(tools.extractor), str(pack_dir)]
    if dest is not None and not flags.list_only:
        command.extend(["-d", str(dest)])
    if flags.list_only:
        command.append("--list")
    for volume in flags.only:
        command.extend(["--only", volume])
    for volume in flags.exclude:
        command.extend(["--exclude", volume])
    if flags.skip_bin_check:
        command.append("--skip-bin-check")
    if flags.skip_verify:
        command.append("--skip-verify")
    if flags.verbose:
        command.append("--verbose")
    return command


def wine_environment() -> dict[str, str]:
    """Environment for the extractor: persistent prefix, quiet Wine.

    Wine passes Unix variables on to Windows programs, so
    :data:`WINE_HOSTILE_VARIABLES` are removed. On macOS, MoltenVK's logging
    is turned off unless ``MVK_CONFIG_LOG_LEVEL`` is already set.

    Returns:
        A copy of the current environment with ``WINEPREFIX`` and ``WINEDEBUG``.
    """
    environment = dict(os.environ)
    environment["WINEPREFIX"] = str(PREFIX_DIR)
    environment["WINEDEBUG"] = "-all"
    for name in WINE_HOSTILE_VARIABLES:
        environment.pop(name, None)
    if sys.platform == "darwin":
        # MoltenVK otherwise logs its full extension list once per Wine process,
        # drowning out the extractor's output and the run log.
        environment.setdefault("MVK_CONFIG_LOG_LEVEL", "0")
    return environment


def stop_process_group(process: subprocess.Popen[str]) -> None:
    """Stop a child started with ``start_new_session`` and everything it spawned.

    Sends SIGTERM to the group, waits up to 30 seconds, then sends SIGKILL to
    whatever is left, even when a second Ctrl-C cuts the wait short. A group
    that already exited is not an error.

    Args:
        process: The child process.
    """
    try:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(process.pid, signal.SIGTERM)
        with contextlib.suppress(subprocess.TimeoutExpired):
            process.wait(timeout=30)
    finally:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(process.pid, signal.SIGKILL)
        with contextlib.suppress(subprocess.TimeoutExpired):
            process.wait(timeout=5)


@dataclasses.dataclass(frozen=True)
class ProgressTarget:
    """What to measure for the progress line: a folder growing towards a size."""

    bar: ProgressBar
    dest: Path
    total: int


def watch_progress(progress: ProgressTarget, stop: threading.Event) -> None:
    """Redraw the progress line from the folder size until ``stop`` is set.

    Files that were there before the run do not count, and a folder that
    takes long to measure is measured less often, so the walk never takes
    more than a fifth of the time.

    Args:
        progress: Folder to measure and the size it grows towards.
        stop: Set when the command has ended.
    """
    start = time.monotonic()
    baseline = directory_size(progress.dest)
    interval = PROGRESS_INTERVAL
    while not stop.wait(interval):
        measured = time.monotonic()
        size = max(directory_size(progress.dest) - baseline, 0)
        progress.bar.render(size, progress.total, "unpacking", start)
        interval = max(PROGRESS_INTERVAL, (time.monotonic() - measured) * 4)


def relay_output(
    lines: Iterable[str],
    log: TextIO,
    *,
    bar: ProgressBar | None,
    echo: bool,
    on_line: Callable[[str], None] | None,
) -> None:
    """Copy command output to the log, the terminal and a callback.

    Args:
        lines: Output lines of the command.
        log: Open run log.
        bar: Progress line to clear before each echoed line, if any.
        echo: Copy the output to stdout.
        on_line: Called with every output line.
    """
    for line in lines:
        log.write(line)
        if echo:
            if bar is not None:
                bar.clear()
            sys.stdout.write(line)
            sys.stdout.flush()
        if on_line is not None:
            on_line(line)


def run_streaming(
    command: Sequence[str],
    log_path: Path,
    *,
    progress: ProgressTarget | None = None,
    echo: bool = True,
    on_line: Callable[[str], None] | None = None,
) -> int:
    """Run the extractor, log its output, echo and show progress as asked.

    The child gets its own process group. Any exception while it runs (Ctrl-C,
    a full disk while logging, a closed stdout pipe) stops that whole group
    before it propagates, so no Wine process keeps writing after unfit exits.

    Args:
        command: Command line to run under the unfit Wine prefix.
        log_path: Log file the command and its output are appended to.
        progress: Folder to measure for the progress line, if any.
        echo: Copy the output to stdout.
        on_line: Called with every output line.

    Returns:
        The command's exit code.
    """
    bar = progress.bar if progress is not None and progress.bar.enabled else None
    stop = threading.Event()
    watcher = (
        threading.Thread(target=watch_progress, args=(progress, stop), daemon=True)
        if bar is not None
        else None
    )
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with (
        log_path.open("a", encoding="utf-8", errors="replace") as log,
        subprocess.Popen(
            list(command),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            text=True,
            errors="replace",
            bufsize=1,
            env=wine_environment(),
            start_new_session=True,
        ) as process,
    ):
        assert process.stdout is not None
        if watcher is not None:
            watcher.start()
        try:
            log.write(f"$ WINEPREFIX={PREFIX_DIR} {shlex.join(list(command))}\n")
            relay_output(process.stdout, log, bar=bar, echo=echo, on_line=on_line)
            returncode = process.wait()
        except BaseException:
            stop_process_group(process)
            raise
        finally:
            stop.set()
            if watcher is not None:
                watcher.join(timeout=PROGRESS_INTERVAL + 1)
            if bar is not None:
                bar.clear()
    return returncode


def verify_bins(pack: PackFiles, bar: ProgressBar) -> VerifyReport:
    """Verify the ``.bin`` volumes against the repack's bins manifest.

    Args:
        pack: The repack.
        bar: Progress renderer for hashing.

    Returns:
        Which volumes matched, differed or were missing.

    Raises:
        UnfitError: When the pack ships no volume checksums.
    """
    if pack.volumes_manifest is None:
        raise UnfitError(
            f"{pack.pack_dir.name} ships no volume checksums; nothing to check"
        )
    skipped = {name.lower() for name in pack.optional.skipped}
    manifest = {
        relative: digest
        for relative, digest in read_md5_manifest(pack.volumes_manifest).items()
        if PurePosixPath(relative).name.lower() not in skipped
    }
    report = verify_against_manifest(pack.pack_dir, manifest, bar)
    for relative in report.ok:
        print(f"  {relative}: ok")
    for entry in report.bad:
        print(
            f"  {entry.path}: MISMATCH (expected {entry.expected}, got {entry.actual})"
        )
    for relative in report.missing:
        label = (
            "missing (optional, ignored)" if is_optional_volume(relative) else "MISSING"
        )
        print(f"  {relative}: {label}")
    return report


def required_missing(report: VerifyReport) -> list[str]:
    """Missing volumes that are not optional downloads.

    Args:
        report: Volume verification outcome.

    Returns:
        Missing required volumes.
    """
    return [relative for relative in report.missing if not is_optional_volume(relative)]


def unusable_volumes(report: VerifyReport) -> list[str]:
    """Volumes that cannot be unpacked: damaged, or missing required ones.

    Missing optional volumes are not returned; they are simply absent.

    Args:
        report: Volume verification outcome.

    Returns:
        Volume names to exclude from extraction.
    """
    bad = [entry.path for entry in report.bad]
    missing_required = required_missing(report)
    return sorted(set(bad) | set(missing_required))


def destination_manifest(dest: Path) -> dict[str, str] | None:
    """Read ``_Redist/fitgirl.md5`` from an unpacked folder, if it has one.

    Args:
        dest: Unpacked folder.

    Returns:
        The parsed manifest, or None when the folder has no manifest.
    """
    manifest_path = dest / "_Redist/fitgirl.md5"
    if not manifest_path.is_file():
        return None
    return read_md5_manifest(manifest_path)


def repair_layout(dest: Path, manifest: Mapping[str, str] | None = None) -> None:
    """Move manifest files that unpacked to the root into their subfolder.

    Args:
        dest: Unpacked folder.
        manifest: Its parsed ``_Redist/fitgirl.md5``; read when not given.
    """
    if manifest is None:
        manifest = destination_manifest(dest)
    if manifest is None:
        return
    moves = plan_root_fixups(dest, manifest)
    for move in moves:
        print(
            f"repairing layout: {move.source.name} -> {move.target.relative_to(dest)}"
        )
    apply_moves(moves)


def names_volume(stem: str, volume: str) -> bool:
    """Tell whether a checksum list is named after an optional volume.

    Args:
        stem: The list's name without ``.addon``; languages are often cut to
            their first three letters, such as ``ger``.
        volume: The volume's file name.

    Returns:
        True when it is.
    """
    short = len(stem) == 3 and any(
        word.startswith(stem.lower()) for word in volume_label(volume).split("-")
    )
    return short or has_label(volume, stem)


def left_out_addons(dest: Path, optional: OptionalVolumes) -> dict[str, frozenset[str]]:
    """Read the checksum lists that may belong to volumes left out of this run.

    The extractor copies every ``_Redist/NAME.addon`` the installer carries,
    and some packs add them all to ``fitgirl.md5``. Read before that, they
    tell which files belong together. A list named after a volume that was
    unpacked, such as ``german.addon``, does not count.

    Args:
        dest: Unpacked folder, before the post-install steps.
        optional: What happened to the optional volumes.

    Returns:
        The files of each list that ``fitgirl.md5`` does not have yet.
    """
    left_out = (*optional.skipped, *optional.absent)
    folder = dest / "_Redist"
    if not left_out or not folder.is_dir():
        return {}
    addons: dict[str, frozenset[str]] = {}
    try:
        base = (destination_manifest(dest) or {}).keys()
        for path in sorted(folder.iterdir()):
            if path.suffix.lower() != ".addon" or not path.is_file():
                continue
            named = functools.partial(names_volume, path.stem)
            if any(map(named, optional.unpacked)) and not any(map(named, left_out)):
                continue
            addons[path.name] = frozenset(read_md5_manifest(path).keys() - base)
    except (UnfitError, OSError) as error:
        LOGGER.warning("checksum lists of optional volumes not read: %s", error)
    return addons


def drop_left_out_files(
    dest: Path, report: VerifyReport, addons: Mapping[str, frozenset[str]]
) -> None:
    """Forget the missing files of optional volumes that were left out.

    Only a list without a single file in the game folder counts: when some of
    its files are there, the volume was unpacked and the rest is missing. The
    entries also leave ``fitgirl.md5``, as if the installer had not added
    them, so a later ``--finish`` does not miss them either.

    Args:
        dest: Unpacked folder.
        report: The verification outcome, changed in place.
        addons: See :func:`left_out_addons`.

    Raises:
        OSError: When ``fitgirl.md5`` cannot be rewritten.
    """
    missing = set(report.missing)
    dropped: set[str] = set()
    for name, files in addons.items():
        if files and files <= missing:
            dropped |= files
            print(f"not installed: {len(files)} file(s) of optional volumes ({name})")
    if not dropped:
        return
    report.missing = [name for name in report.missing if name not in dropped]
    report.total -= len(dropped)
    manifest = dest / "_Redist/fitgirl.md5"
    lines = manifest.read_bytes().splitlines(keepends=True)
    replace_file(
        manifest,
        b"".join(
            line
            for line in lines
            if not parse_md5_manifest(decode_pack_text(line)).keys() & dropped
        ),
    )


def post_extract_verify(
    dest: Path, bar: ProgressBar, addons: Mapping[str, frozenset[str]] | None = None
) -> VerifyReport | None:
    """Repair misplaced files, then verify the destination against FitGirl's list.

    Args:
        dest: Unpacked folder.
        bar: Progress renderer for hashing.
        addons: Files that may be missing, see :func:`left_out_addons`.

    Returns:
        Which files matched, differed or were missing; None without a manifest.
    """
    manifest = destination_manifest(dest)
    if manifest is None:
        print(
            "no _Redist/fitgirl.md5 to verify against; skipping post-extraction check"
        )
        return None

    repair_layout(dest, manifest)
    report = verify_against_manifest(dest, manifest, bar)
    drop_left_out_files(dest, report, addons or {})
    print(f"verified {report.total} files: {describe_report(report)}")
    for entry in report.bad:
        print(f"  BAD     {entry.path}: expected {entry.expected}, got {entry.actual}")
    for relative in report.missing:
        print(f"  MISSING {relative}")
    return report


# --- FitGirl post-install scripts -------------------------------------------
#
# Some repacks store data in a smaller form and rebuild it after unpacking with
# batch scripts in ``work\work\`` (``build01.bat`` ...). A typical chain turns
# every packed video file back into the original with ``fgpack.exe`` and an
# xdelta patch (``x.exe``), then ``raw.exe`` copies the files into an archive at
# fixed offsets. The scripts come from the pack, so they are not executed: unfit
# parses them, accepts only the commands below, and replays them itself.

SCRIPT_PLACEHOLDER = re.compile(r"^fitgirl\d*-path\\", re.IGNORECASE)
SCRIPT_GLOB = re.compile(r"^build\d*\.bat$", re.IGNORECASE)
# Programs that run under Wine; :func:`step_files` knows their arguments.
WINE_TOOLS = frozenset(
    {
        "x5.exe",
        "x5n.exe",
        "x2n.exe",
        "x2.exe",
        "builder.exe",
        "fgpack.exe",
        "fgpack2.exe",
        "fgpack3.exe",
        "fgpack4.exe",
    }
)
POST_INSTALL_TOOLS = WINE_TOOLS | {"x.exe", "raw.exe", "run.exe"}
INSTALLER_TOOLS = WINE_TOOLS | {"raw.exe"}
# Tools that write a new output and refuse (or should not) reuse an old one.
FRESH_OUTPUT_TOOLS = frozenset(
    {"x5.exe", "builder.exe", "fgpack.exe", "fgpack3.exe", "fgpack4.exe"}
)
# Tools that change their target in place: they run on a copy, which replaces
# the target only when the tool succeeds, so an interrupted run can repeat.
IN_PLACE_TOOLS = frozenset({"x2.exe", "x2n.exe"})
# Archivers that unpack into the folder they run in (7-Zip's ``x``).
EXTRACT_TOOLS = frozenset({"fgpack2.exe"})


class ModeCall(NamedTuple):
    """A program called as ``TOOL MODE FILE... [NUMBER...]``."""

    mode: str
    files: int
    numbers: bool
    usage: str


MODE_CALLS = {
    "fgpack.exe": ModeCall("c", 2, numbers=True, usage="c INPUT OUTPUT [NUMBER...]"),
    "fgpack2.exe": ModeCall("x", 1, numbers=False, usage="x ARCHIVE"),
    "fgpack3.exe": ModeCall("d", 3, numbers=False, usage="d INPUT HEADER OUTPUT"),
}
# Programs called as ``TOOL INPUT OUTPUT``.
CONVERT_TOOLS = frozenset({"fgpack.exe", "fgpack4.exe"})
SHELL_COMMANDS = frozenset({"del", "rd", "md", "copy", "move"})
SCRIPT_SHELL_COMMANDS = frozenset({"del", "copy", "move"})
SHELL_FLAGS = {
    "del": frozenset({"/q", "/f"}),
    "rd": frozenset({"/q", "/s"}),
    "md": frozenset(),
    "copy": frozenset({"/b", "/y"}),
    "move": frozenset({"/y"}),
}
WILDCARD_CHARS = frozenset("*?")
TOOL_NOISE = re.compile(
    r"^(?:[0-9a-f]{4}:(?:fixme|err|warn|trace):|WARNING: radv is not a conformant)",
    re.IGNORECASE,
)
HPATCH_OPTION = re.compile(r"^-(?:m|s(?:-\d+[kmg]?)?)$", re.IGNORECASE)
SYNC_TOOLS = frozenset({"countdown.exe"})
WAIT_MARKER = re.compile(r'^if\s+not\s+exist\s+"?([^"\s]+)"?\s+goto\s', re.IGNORECASE)
ECHO_REDIRECT = re.compile(r'>>?\s*"?([^"\s>]+)"?\s*$')
CMD_OPERATORS = frozenset("&|<>^")
CMD_C_PREFIX = re.compile(r"^cmd(?:\.exe)?\s+/c\s", re.IGNORECASE)
IF_EXIST_GOTO = re.compile(
    r'^if\s+(?:not\s+)?exist\s+(?:"[^"]*"|[^"\s]+)\s+goto\s+:?[^\s&|<>^]+$',
    re.IGNORECASE,
)
UNDO_JOURNAL = ".unfit-journal"
UNDO_COMMITTED = "committed"
PARTIAL_SUFFIX = ".unfit-partial"
WORK_SUFFIX = ".unfit-work"
SCRATCH_SUFFIXES = (PARTIAL_SUFFIX, WORK_SUFFIX)
SCRIPT_SEARCH_DEPTH = 3
TOOL_OUTPUT_LINES = 3
CHAIN_CACHE_SIZE = 65536


class Step(NamedTuple):
    """One command of a post-install chain: a tool name and its raw arguments."""

    tool: str
    args: tuple[str, ...]
    exe: str = ""


@dataclasses.dataclass(frozen=True)
class Chain:
    """Commands joined by ``&&``: run in order, stop at the first failure."""

    origin: str
    steps: tuple[Step, ...]


@dataclasses.dataclass(frozen=True)
class Batch:
    """Chains from one script line; ``run.exe`` lists run in parallel."""

    origin: str
    chains: tuple[Chain, ...]
    parallel: bool


@dataclasses.dataclass(frozen=True)
class StepFiles:
    """Files a step reads and writes, as written in the script."""

    inputs: tuple[str, ...]
    outputs: tuple[str, ...]
    folders: tuple[str, ...] = ()
    new_folders: tuple[str, ...] = ()


@dataclasses.dataclass(frozen=True)
class PostInstallContext:
    """Where the scripts live and which programs replay them."""

    root: Path
    scripts_root: Path
    wine: Path
    xdelta: Path
    windows_root: str
    installer_tools: Path | None = None


def split_cmd_words(text: str) -> list[str]:
    """Split a ``cmd.exe`` command line into words, honouring double quotes.

    Args:
        text: One command.

    Returns:
        The words with quotes removed; ``""`` gives an empty word.

    Raises:
        UnfitError: For cmd syntax the split does not model, see
            :func:`reject_cmd_operators`.
    """
    reject_cmd_operators(text)
    words: list[str] = []
    current: list[str] = []
    quoted = False
    started = False
    for char in text:
        if char == '"':
            quoted = not quoted
            started = True
        elif char.isspace() and not quoted:
            if started or current:
                words.append("".join(current))
            current, started = [], False
        else:
            current.append(char)
    if started or current:
        words.append("".join(current))
    return words


def unquoted_operator(text: str) -> str | None:
    """Return the first ``& | < > ^`` outside double quotes, if any.

    Args:
        text: One command, or a chain after splitting on ``&&``.

    Returns:
        The operator character, or None when there is none.
    """
    quoted = False
    for char in text:
        if char == '"':
            quoted = not quoted
        elif not quoted and char in CMD_OPERATORS:
            return char
    return None


def reject_cmd_operators(text: str) -> None:
    """Refuse cmd syntax that would change what a command does.

    ``&``, ``||``, pipes, redirects and ``^`` escapes outside quotes, and
    ``%`` variables anywhere, would otherwise end up as file names: ``del a &
    ren x y`` would delete ``x`` and ``y``.

    Args:
        text: One command without ``&&``.

    Raises:
        UnfitError: When the command uses any of them.
    """
    if "%" in text:
        raise UnfitError("cmd variables (%) are not supported")
    operator = unquoted_operator(text)
    if operator is not None:
        raise UnfitError(f"the cmd operator {operator} is not supported")


def split_and_chain(text: str) -> list[str]:
    """Split ``a && b && c`` on ``&&`` outside double quotes.

    Args:
        text: A command chain.

    Returns:
        The non-empty commands, stripped.
    """
    parts: list[str] = []
    start = 0
    quoted = False
    index = 0
    while index < len(text):
        char = text[index]
        if char == '"':
            quoted = not quoted
        elif not quoted and text.startswith("&&", index):
            parts.append(text[start:index].strip())
            start = index + 2
            index += 1
        index += 1
    parts.append(text[start:].strip())
    return [part for part in parts if part]


def is_placeholder_path(argument: str) -> bool:
    r"""Return True for ``fitgirl2-path\...`` arguments (the scripts folder).

    Args:
        argument: One script argument.

    Returns:
        True when the argument starts with the scripts-folder placeholder.
    """
    return bool(SCRIPT_PLACEHOLDER.match(argument))


def strip_placeholder(argument: str) -> str:
    r"""Drop a leading ``fitgirl2-path\`` so the rest is relative to the scripts root.

    Args:
        argument: One script argument.

    Returns:
        The argument without the placeholder; unchanged when it has none.
    """
    return SCRIPT_PLACEHOLDER.sub("", argument)


def raw_options(args: Sequence[str]) -> tuple[list[str], dict[str, int]]:
    """Split ``raw.exe`` arguments into positionals and ``-ioff/-ilen/-ooff``.

    Args:
        args: Arguments after ``raw.exe``.

    Returns:
        The positional arguments and the numeric options by name.

    Raises:
        UnfitError: For unknown options or options without a number.
    """
    positional: list[str] = []
    options: dict[str, int] = {}
    for argument in args:
        if argument.startswith("-"):
            name, separator, value = argument[1:].partition("=")
            name = name.lower()
            if name not in {"ioff", "ilen", "ooff"} or not separator:
                raise UnfitError(f"unsupported raw.exe option {argument}")
            if not (value.isascii() and value.isdecimal()):
                raise UnfitError(f"raw.exe option {argument} is not a number")
            if name in options:
                raise UnfitError(f"raw.exe option -{name} is given twice")
            options[name] = int(value)
        else:
            positional.append(argument)
    return positional, options


def xdelta_operands(args: Sequence[str]) -> tuple[str, str, str]:
    """Return ``(source, patch, output)`` for an ``x.exe -d -s`` decode.

    Args:
        args: Arguments after ``x.exe``.

    Returns:
        The source file, the patch and the output file.

    Raises:
        UnfitError: When the arguments are not a ``-d -s`` decode.
    """
    positional: list[str] = []
    source: str | None = None
    decode = False
    iterator = iter(args)
    for argument in iterator:
        switch = argument.lower()
        if switch == "-s":
            source = next(iterator, None)
        elif switch == "-d":
            decode = True
        elif switch != "-f":
            if argument.startswith("-"):
                raise UnfitError(f"unsupported x.exe option {argument}")
            positional.append(argument)
    if not decode or source is None or len(positional) != 2:
        raise UnfitError("x.exe is only supported as 'x.exe -d -s SOURCE PATCH OUT'")
    return source, positional[0], positional[1]


def hpatch_operands(
    args: Sequence[str], *, folder: bool = False
) -> tuple[str, str, str]:
    """Return ``(old, diff, new)`` for an HDiffPatch ``hpatchz`` call.

    ``x5.exe`` patches files. ``x5n.exe`` (``folder``) is ``hpatchz`` built
    with folder support; FitGirl patches a folder in place (``-f . DIFF .``)
    or into a new folder (``. DIFF new``).

    Args:
        args: Arguments after the program.
        folder: Parse an ``x5n.exe`` folder patch, which also takes ``-f``.

    Returns:
        The old file or folder, the diff and the one to write.

    Raises:
        UnfitError: For options other than ``-m``/``-s[-SIZE]`` (and ``-f``
            for folders), a wrong count, or an in-place patch without ``-f``.
    """
    tool = "x5n.exe" if folder else "x5.exe"
    positional: list[str] = []
    force = False
    for argument in args:
        if folder and argument.lower() == "-f":
            force = True
        elif argument.startswith("-"):
            if not HPATCH_OPTION.match(argument):
                raise UnfitError(f"unsupported {tool} option {argument}")
        else:
            positional.append(argument)
    if len(positional) != 3:
        raise UnfitError(f"{tool} takes exactly 'OLD DIFF NEW' after its options")
    old, diff, new = positional
    if folder and PureWindowsPath(old) == PureWindowsPath(new) and not force:
        raise UnfitError("x5n.exe patches a folder in place only with -f")
    return old, diff, new


def is_reimport(step: Step) -> bool:
    """Return True for ``fgpack.exe -w -r SCRIPT ARCHIVE FOLDER``.

    That ``fgpack.exe`` is QuickBMS: it writes the files of FOLDER back into
    ARCHIVE, in place, as SCRIPT describes the archive.

    Args:
        step: One parsed command.

    Returns:
        True when the step is an ``fgpack.exe`` call with switches.
    """
    return step.tool == "fgpack.exe" and any(arg.startswith("-") for arg in step.args)


def reimport_operands(args: Sequence[str]) -> tuple[str, str, str]:
    """Return ``(script, archive, folder)`` for ``fgpack.exe -w -r``.

    Args:
        args: Arguments after ``fgpack.exe``.

    Returns:
        The BMS script, the archive written in place and the folder read.

    Raises:
        UnfitError: For other switches or a wrong operand count.
    """
    switches = sorted(arg.lower() for arg in args if arg.startswith("-"))
    operands = [arg for arg in args if not arg.startswith("-")]
    if switches != ["-r", "-w"] or len(operands) != 3:
        raise UnfitError("fgpack.exe is only supported as '-w -r SCRIPT ARCHIVE DIR'")
    return operands[0], operands[1], operands[2]


def mode_operands(step: Step) -> tuple[str, ...] | None:
    """Return the files of a ``TOOL MODE FILE... [NUMBER...]`` call.

    Args:
        step: One parsed command.

    Returns:
        The file operands, or None when the tool has no such form or its first
        argument is not the mode word.

    Raises:
        UnfitError: When the mode word fits but the rest does not.
    """
    form = MODE_CALLS.get(step.tool)
    if form is None or not step.args or step.args[0].lower() != form.mode:
        return None
    files = step.args[1 : 1 + form.files]
    extra = step.args[1 + form.files :]
    if (
        len(files) != form.files
        or any(arg.startswith("-") for arg in files)
        or (extra and not form.numbers)
        or not all(arg.isascii() and arg.isdecimal() for arg in extra)
    ):
        raise UnfitError(f"{step.tool} is only supported as '{form.usage}'")
    return files


def literal_positions(step: Step) -> frozenset[int]:
    """Return where a program's arguments are passed as written, not as paths.

    Args:
        step: A step that runs a program under Wine.

    Returns:
        Positions in ``step.args`` of switches, a mode word and the numbers
        after a mode call's files.
    """
    positions = {index for index, arg in enumerate(step.args) if arg.startswith("-")}
    form = MODE_CALLS.get(step.tool)
    if form is not None and mode_operands(step) is not None:
        positions.add(0)
        positions.update(range(1 + form.files, len(step.args)))
    return frozenset(positions)


def writes_fresh_output(step: Step) -> bool:
    """Return True when a program writes a new output that must not exist yet.

    Args:
        step: A step that runs a program under Wine.

    Returns:
        True for tools in :data:`FRESH_OUTPUT_TOOLS`, except a re-import,
        whose output is its input archive.
    """
    return step.tool in FRESH_OUTPUT_TOOLS and not is_reimport(step)


def step_files(step: Step) -> StepFiles:
    """Validate a step and report the files it reads and writes.

    Args:
        step: One parsed command.

    Returns:
        The files as written in the script.

    Raises:
        UnfitError: When the tool is unknown or its arguments do not fit.
    """
    if step.tool in {"del", "rd", "md"}:
        return StepFiles((), ())
    if step.tool == "copy":
        return StepFiles(step.args[:-1], step.args[-1:])
    if step.tool == "move":
        return StepFiles(step.args[:1], step.args[1:])
    if step.tool == "builder.exe":
        if len(step.args) != 1 or step.args[0].startswith("-"):
            raise UnfitError("builder.exe takes exactly 'TARGET'")
        target = step.args[0]
        return StepFiles((f"{target}.map", f"{target}.sml"), (target,))
    files = mode_operands(step)
    if files is not None:
        if step.tool in EXTRACT_TOOLS:
            return StepFiles(files, ())
        return StepFiles(files[:-1], files[-1:])
    if is_reimport(step):
        script, archive, folder = reimport_operands(step.args)
        return StepFiles((script, archive), (archive,), (folder,))
    if step.tool in CONVERT_TOOLS:
        if len(step.args) != 2 or any(arg.startswith("-") for arg in step.args):
            raise UnfitError(f"{step.tool} takes exactly 'INPUT OUTPUT'")
        return StepFiles((step.args[0],), (step.args[1],))
    if step.tool in MODE_CALLS:
        raise UnfitError(
            f"{step.tool} is only supported as '{MODE_CALLS[step.tool].usage}'"
        )
    if step.tool == "x2.exe":
        if len(step.args) != 2 or any(arg.startswith("-") for arg in step.args):
            raise UnfitError("x2.exe takes exactly 'TARGET PATCH'")
        return StepFiles(tuple(step.args), (step.args[0],))
    if step.tool == "x.exe":
        source, patch, output = xdelta_operands(step.args)
        return StepFiles((source, patch), (output,))
    if step.tool == "raw.exe":
        positional, _ = raw_options(step.args)
        if len(positional) != 2:
            raise UnfitError("raw.exe takes exactly 'INPUT OUTPUT [options]'")
        return StepFiles((positional[0],), (positional[1],))
    if step.tool == "x5.exe":
        old, diff, new = hpatch_operands(step.args)
        return StepFiles((old, diff), (new,))
    if step.tool == "x5n.exe":
        old, diff, new = hpatch_operands(step.args, folder=True)
        in_place = PureWindowsPath(old) == PureWindowsPath(new)
        return StepFiles((diff,), (), (old,), () if in_place else (new,))
    if step.tool == "x2n.exe":
        if len(step.args) != 3 or any(arg.startswith("-") for arg in step.args):
            raise UnfitError("x2n.exe takes exactly 'TARGET DATA MAP'")
        return StepFiles(tuple(step.args), (step.args[0],))
    raise UnfitError(f"unsupported post-install tool {step.tool}")


def check_script_path(argument: str) -> None:
    """Reject absolute paths and ``..`` so a script cannot leave the game folder.

    Args:
        argument: A file argument from a script.

    Raises:
        UnfitError: For paths that could point outside the destination, and
            names with characters the script's encoding could not express.
    """
    pure = PureWindowsPath(strip_placeholder(argument))
    if pure.drive or pure.root or ".." in pure.parts or not pure.parts:
        raise UnfitError(f"path not allowed in a post-install script: {argument}")
    if "\ufffd" in argument:
        raise UnfitError(f"name with undecodable characters: {argument}")


def read_script_lines(path: Path) -> list[str]:
    """Read a batch file or command list, see :func:`decode_pack_text`.

    U+FFFD, which stands for undecodable bytes, is refused in a file name by
    :func:`check_script_path`.

    Args:
        path: The script.

    Returns:
        Its lines without line endings.
    """
    return decode_pack_text(path.read_bytes()).splitlines()


def parse_step(text: str, origin: str) -> Step:
    """Turn one command into a :class:`Step`, rejecting anything unknown.

    Args:
        text: One command without ``&&``.
        origin: ``script:line`` for error messages.

    Returns:
        The parsed step.

    Raises:
        UnfitError: For unknown programs, unsafe paths, or wildcards where
            one exact file is needed.
    """
    try:
        words = split_cmd_words(text)
    except UnfitError as error:
        raise UnfitError(f"{origin}: {error}: {text}") from error
    if not words:
        raise UnfitError(f"{origin}: empty command")
    head, args = words[0], tuple(words[1:])
    if head.lower() in SCRIPT_SHELL_COMMANDS:
        command = head.lower()
        # Scripts delete themselves and their helpers when done; unfit keeps
        # them so ``--finish`` can replay, so those targets are dropped here.
        kept = [arg for arg in args if command != "del" or not is_placeholder_path(arg)]
        if command == "del" and not any(not arg.startswith("/") for arg in kept):
            return Step("del", ())
        try:
            operands = shell_operands(command, kept)
            for operand in operands:
                check_script_path(operand)
        except UnfitError as error:
            raise UnfitError(f"{origin}: {error}: {text}") from error
        return Step(command, operands)
    name = PureWindowsPath(head).name.lower()
    if name in POST_INSTALL_TOOLS | SYNC_TOOLS and is_placeholder_path(head):
        step = Step(name, args, head)
        if name in POST_INSTALL_TOOLS - {"run.exe"}:
            try:
                files = step_files(step)
                for operand in (head, *files.inputs, *files.outputs):
                    check_script_path(operand)
                for folder in (*files.folders, *files.new_folders):
                    if PureWindowsPath(folder).parts:
                        check_script_path(folder)
            except UnfitError as error:
                raise UnfitError(f"{origin}: {error}: {text}") from error
        return step
    raise UnfitError(f"{origin}: unsupported post-install command: {text}")


def has_wildcard(argument: str) -> bool:
    """Return True when a script argument uses ``*`` or ``?``.

    Args:
        argument: A file argument from a script.

    Returns:
        True for wildcard patterns.
    """
    return any(char in WILDCARD_CHARS for char in argument)


def shell_command_name(text: str) -> str:
    """Return the lowercase command word of one ``cmd.exe`` command.

    Args:
        text: One command without ``&&``.

    Returns:
        The first word in lowercase; empty for an empty command.
    """
    words = split_cmd_words(text)
    return words[0].lower() if words else ""


def shell_operands(command: str, words: Sequence[str]) -> tuple[str, ...]:
    """Normalise a shell command's arguments to the form :func:`step_files` reads.

    ``copy /b A+B+*.x [OUT]`` becomes ``(A, B, *.x, OUT)``; without ``OUT``
    the first source is the output, as ``copy`` appends the rest to it.

    Args:
        command: ``del``, ``rd``, ``md``, ``copy`` or ``move``.
        words: The arguments after the command word.

    Returns:
        The operands; for ``copy`` and ``move`` the last one is the output.

    Raises:
        UnfitError: For unknown switches, wrong operand counts or wildcards
            where the command needs one exact file.
    """
    operands = [word for word in words if not word.startswith("/")]
    switches = {word.lower() for word in words if word.startswith("/")}
    unknown = switches - SHELL_FLAGS[command]
    if unknown:
        raise UnfitError(f"unsupported {command} option {sorted(unknown)[0]}")
    if not operands:
        raise UnfitError(f"{command} needs a file")
    if command == "copy":
        if len(operands) > 2:
            raise UnfitError("copy takes 'SOURCE[+SOURCE...] [TARGET]'")
        sources = [part for part in operands[0].split("+") if part]
        target = operands[1] if len(operands) == 2 else sources[0]
        if len(sources) + len(operands) < 3:
            raise UnfitError("copy needs two sources or a target")
        operands = [*sources, target]
    elif command == "move" and len(operands) != 2:
        raise UnfitError("move takes exactly 'SOURCE TARGET'")
    exact = operands if command in {"rd", "md"} else operands[-1:]
    if command != "del" and any(has_wildcard(operand) for operand in exact):
        raise UnfitError(f"wildcards are not supported here: {' '.join(words)}")
    for operand in operands:
        if any(has_wildcard(part) for part in PureWindowsPath(operand).parts[:-1]):
            raise UnfitError(f"wildcards in folder names are not supported: {operand}")
    return tuple(operands)


def parse_shell_step(text: str, origin: str) -> Step:
    """Parse ``del``, ``rd``, ``md``, ``copy /b`` or ``move`` from an install script.

    Unlike :func:`parse_step`, wildcards are allowed in the files ``del``
    removes and ``copy`` reads: the install script runs these in a working
    folder it names, so a pattern cannot reach anything else.

    Args:
        text: One command without ``&&``.
        origin: Label for messages.

    Returns:
        The parsed step with normalised operands.

    Raises:
        UnfitError: For other commands, unknown switches or unsafe paths.
    """
    try:
        words = split_cmd_words(text)
    except UnfitError as error:
        raise UnfitError(f"{origin}: {error}: {text}") from error
    command = words[0].lower() if words else ""
    if command not in SHELL_COMMANDS:
        raise UnfitError(f"{origin}: unsupported command: {text}")
    try:
        operands = shell_operands(command, words[1:])
        for operand in operands:
            check_script_path(operand)
    except UnfitError as error:
        raise UnfitError(f"{origin}: {error}: {text}") from error
    return Step(command, operands)


def is_control_line(line: str) -> bool:
    """Return True for lines that need no replay: labels, gotos and waits.

    FitGirl's scripts poll for each other's marker files because the installer
    starts them together; unfit runs them one after another instead.

    Args:
        line: One stripped script line.

    Returns:
        True for empty lines, comments, labels, ``goto`` and lines that are
        nothing but ``if [not] exist FILE goto LABEL``. Any other ``if`` is
        not a control line, so it fails as an unsupported command instead of
        silently dropping the commands it holds.
    """
    lowered = line.lower()
    return (
        not line
        or line.startswith(":")
        or lowered in {"rem", "@echo off", "echo off"}
        or lowered.startswith(("rem ", "goto ", "@rem "))
        or IF_EXIST_GOTO.match(line) is not None
    )


def wait_markers(scripts: Sequence[Path]) -> frozenset[str]:
    """Collect the files scripts wait for with ``if not exist FILE goto``.

    Args:
        scripts: The ``build*.bat`` files of one pack.

    Returns:
        Lowercase file names that act as synchronisation markers.
    """
    markers: set[str] = set()
    for script in scripts:
        for line in read_script_lines(script):
            match = WAIT_MARKER.match(line.strip())
            if match:
                markers.add(PureWindowsPath(match.group(1)).name.lower())
    return frozenset(markers)


def check_echo(line: str, origin: str, markers: frozenset[str]) -> None:
    """Accept an ``echo`` that only prints or writes a marker another script waits for.

    Args:
        line: One stripped script line starting with ``echo``.
        origin: ``script:line`` for error messages.
        markers: File names from :func:`wait_markers`.

    Raises:
        UnfitError: When the echo writes any other file, which unfit cannot
            replay, or chains, pipes or redirects anything else.
    """
    match = ECHO_REDIRECT.search(line)
    body = line[: match.start()] if match else line
    if unquoted_operator(body) is not None:
        raise UnfitError(f"{origin}: echo runs more than an echo: {line}")
    if match and (
        "%" in match.group(1)
        or PureWindowsPath(match.group(1)).name.lower() not in markers
    ):
        raise UnfitError(f"{origin}: echo writes a file unfit does not replay: {line}")


def parse_chain_text(line: str, origin: str) -> list[Step]:
    """Parse ``cmd /c "a && b"`` or a plain command into steps.

    Deletes that only target the scripts folder are dropped.

    Args:
        line: One script line.
        origin: ``script:line`` for error messages.

    Returns:
        The steps in order; empty when nothing is left to run.

    Raises:
        UnfitError: From :func:`parse_step`.
    """
    text = line.strip()
    wrapped = CMD_C_PREFIX.match(text)
    if wrapped:
        text = text[wrapped.end() :].strip()
        if len(text) >= 2 and text[0] == '"' and text[-1] == '"':
            text = text[1:-1]
    steps = [parse_step(part, origin) for part in split_and_chain(text)]
    return [step for step in steps if step.tool != "del" or step.args]


def parse_post_install_script(
    script: Path, scripts_root: Path, markers: frozenset[str]
) -> list[Batch]:
    """Parse one ``build*.bat`` into batches, expanding ``run.exe`` lists.

    Args:
        script: The batch file to parse.
        scripts_root: Folder the ``fitgirl2-path`` placeholder stands for.
        markers: Wait-marker file names from :func:`wait_markers`.

    Returns:
        The script's batches in order.

    Raises:
        UnfitError: On any command unfit does not know how to replay.
    """
    batches: list[Batch] = []
    for number, raw_line in enumerate(read_script_lines(script), 1):
        line = raw_line.strip()
        origin = f"{script.name}:{number}"
        if is_control_line(line):
            continue
        if line.lower().startswith(("echo ", "@echo ")):
            check_echo(line, origin, markers)
            continue
        steps = parse_chain_text(line, origin)
        if not steps or (len(steps) == 1 and steps[0].tool in SYNC_TOOLS):
            continue
        if any(step.tool in SYNC_TOOLS for step in steps):
            raise UnfitError(f"{origin}: unexpected wait inside a chain: {line}")
        run_steps = [step for step in steps if step.tool == "run.exe"]
        if run_steps:
            if len(steps) != 1:
                raise UnfitError(f"{origin}: run.exe inside a chain: {line}")
            batches.append(parse_run_list(steps[0], origin, scripts_root))
            continue
        batches.append(Batch(origin, (Chain(origin, tuple(steps)),), parallel=False))
    return batches


def parse_run_list(step: Step, origin: str, scripts_root: Path) -> Batch:
    """Expand ``run.exe " " URL LISTFILE N``: one chain per list line.

    Args:
        step: The parsed ``run.exe`` step.
        origin: ``script:line`` for error messages.
        scripts_root: Folder the ``fitgirl2-path`` placeholder stands for.

    Returns:
        A parallel batch with one chain per non-empty list line.

    Raises:
        UnfitError: When the list is missing or holds unsupported commands.
    """
    lists = [arg for arg in step.args if is_placeholder_path(arg)]
    if len(lists) != 1:
        raise UnfitError(f"{origin}: cannot find the command list for run.exe")
    list_path = resolve_case_insensitive(scripts_root, strip_placeholder(lists[0]))
    if not list_path.is_file():
        raise UnfitError(f"{origin}: run.exe list {lists[0]} is missing")
    chains: list[Chain] = []
    for number, raw_line in enumerate(read_script_lines(list_path), 1):
        line = raw_line.strip()
        if not line:
            continue
        line_origin = f"{list_path.name}:{number}"
        steps = parse_chain_text(line, line_origin)
        if not steps:
            continue
        if any(item.tool in SYNC_TOOLS | {"run.exe"} for item in steps):
            raise UnfitError(f"{line_origin}: unsupported command in run list")
        chains.append(Chain(line_origin, tuple(steps)))
    return Batch(origin, tuple(chains), parallel=True)


def resolve_case_insensitive(
    base: Path, relative: str, listings: FolderListings | None = None
) -> Path:
    """Resolve a Windows-style relative path below ``base`` like Windows would.

    Existing components are matched without regard to case, the exact
    spelling first; missing ones are kept as written so outputs can be
    created. ``/`` separates components as well as ``\\``.

    Args:
        base: Folder the path is relative to.
        relative: Windows-style relative path.
        listings: Folder listings to reuse while nothing changes on disk.

    Returns:
        The resolved path, which may not exist yet.

    Raises:
        UnfitError: For absolute paths or ``..`` components.
    """
    pure = PureWindowsPath(relative)
    if pure.drive or pure.root:
        raise UnfitError(f"absolute path in post-install script: {relative}")
    names = listings or FolderListings()
    current = base
    for part in pure.parts:
        if part == ".":
            continue
        if part == "..":
            raise UnfitError(f"'..' in post-install script path: {relative}")
        candidate = current / part
        if not candidate.exists() and current.is_dir():
            candidate = names.match(current, part) or candidate
        current = candidate
    return current


def matching_files(base: Path, pattern: str) -> list[Path]:
    """List the files a script argument names, expanding ``*`` and ``?``.

    Names match without regard to case, as on Windows; wildcards are only
    expanded in the last component.

    Args:
        base: Folder the argument is relative to.
        pattern: Windows-style relative path, possibly with wildcards.

    Returns:
        Existing files, sorted by name; empty when nothing matches.

    Raises:
        UnfitError: For absolute paths, ``..`` or wildcards in folder names.
    """
    pure = PureWindowsPath(pattern)
    if not has_wildcard(pure.name):
        path = resolve_case_insensitive(base, pattern)
        return [path] if path.is_file() else []
    if any(has_wildcard(part) for part in pure.parts[:-1]):
        raise UnfitError(f"wildcards in folder names are not supported: {pattern}")
    parent = str(pure.parent)
    folder = base if parent == "." else resolve_case_insensitive(base, parent)
    if not folder.is_dir():
        return []
    wildcard = wildcard_pattern(pure.name)
    return sorted(
        (
            entry
            for entry in folder.iterdir()
            if entry.is_file()
            and wildcard.fullmatch(entry.name)
            and not entry.name.lower().endswith(SCRATCH_SUFFIXES)
        ),
        key=lambda entry: entry.name.lower(),
    )


def wildcard_pattern(name: str) -> re.Pattern[str]:
    """Translate a ``cmd.exe`` file name pattern into a regular expression.

    Only ``*`` and ``?`` are special (``[`` is a plain character on Windows),
    names match without regard to case, and a trailing ``.*`` also matches
    names without an extension, as ``del *.*`` does.

    Args:
        name: The last component of a script argument.

    Returns:
        A pattern to use with ``fullmatch``.
    """
    parts = [
        ".*" if char == "*" else "." if char == "?" else re.escape(char)
        for char in name
    ]
    if name.endswith(".*"):
        parts[-2:] = [r"(?:\..*)?"]
    return re.compile("".join(parts), re.IGNORECASE | re.DOTALL)


def find_post_install_scripts(root: Path) -> tuple[Path, list[Path]] | None:
    """Locate the ``work`` folder holding ``build*.bat`` scripts.

    Args:
        root: Unpacked folder.

    Returns:
        ``(scripts_root, scripts)`` where ``scripts_root`` is what the
        ``fitgirl2-path`` placeholder stands for, or None when there are none.

    Raises:
        UnfitError: When more than one candidate folder exists.
    """
    found: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(root):
        depth = len(Path(dirpath).relative_to(root).parts)
        if depth >= SCRIPT_SEARCH_DEPTH:
            dirnames[:] = []
        dirnames[:] = [name for name in dirnames if name not in SKIP_DIRS]
        if Path(dirpath).name.lower() != "work" or depth < 1:
            continue
        scripts = sorted(
            (Path(dirpath) / name for name in filenames if SCRIPT_GLOB.match(name)),
            key=lambda path: path.name.lower(),
        )
        if scripts:
            found.extend(scripts)
    if not found:
        return None
    folders = {script.parent for script in found}
    if len(folders) > 1:
        listing = ", ".join(str(item.relative_to(root)) for item in sorted(folders))
        raise UnfitError(f"several post-install script folders: {listing}")
    folder = folders.pop()
    return folder.parent, found


class FileIndex:
    """Case-insensitive index of files under the destination, by file name."""

    def __init__(self, root: Path) -> None:
        """Index every file under ``root``, skipping unfit's scratch folders."""
        self._root = root
        self._by_name: dict[str, list[str]] = {}
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [name for name in dirnames if name not in SKIP_DIRS]
            relative_dir = Path(dirpath).relative_to(root).as_posix()
            for filename in filenames:
                relative = (
                    filename if relative_dir == "." else f"{relative_dir}/{filename}"
                )
                self._by_name.setdefault(filename.lower(), []).append(relative)

    def folders_holding(self, relative: str) -> set[str]:
        """Folders ``d`` (relative to root) where ``d/relative`` is a file.

        Args:
            relative: Windows-style relative path from a script.

        Returns:
            Matching folders relative to the root; ``""`` stands for the root.
        """
        parts = [part.lower() for part in PureWindowsPath(relative).parts]
        if not parts:
            return set()
        suffix = "/".join(parts)
        folders: set[str] = set()
        for candidate in self._by_name.get(parts[-1], []):
            lowered = candidate.lower()
            if lowered == suffix:
                folders.add("")
            elif lowered.endswith("/" + suffix):
                folders.add(candidate[: len(candidate) - len(suffix) - 1])
        return folders


@functools.lru_cache(maxsize=CHAIN_CACHE_SIZE)
def chain_probes(chain: Chain) -> tuple[str, ...]:
    """Return the inputs a chain needs that no earlier step creates.

    Planning asks this several times per chain, so results are cached.

    Args:
        chain: The chain to inspect.

    Returns:
        The input paths as written in the script.
    """
    produced: set[str] = set()
    probes: list[str] = []
    for step in chain.steps:
        files = step_files(step)
        for name in files.inputs:
            key = PureWindowsPath(name).as_posix().lower()
            if key not in produced and not is_placeholder_path(name):
                probes.append(name)
        produced.update(
            PureWindowsPath(name).as_posix().lower() for name in files.outputs
        )
    return tuple(probes)


@functools.lru_cache(maxsize=CHAIN_CACHE_SIZE)
def chain_folder_probes(chain: Chain) -> tuple[str, ...]:
    """Return the folders a chain reads (``fgpack.exe -w -r`` reads one).

    Args:
        chain: The chain to inspect.

    Returns:
        The folder paths as written in the script.
    """
    return tuple(folder for step in chain.steps for folder in step_files(step).folders)


def chain_folders(index: FileIndex, chain: Chain) -> set[str]:
    """Find every folder a chain could have been written for.

    The installer starts each script in a folder the script never names, so
    a candidate is a folder that holds every input the chain reads.
    Delete-only chains use whichever of their targets still exist.

    Args:
        index: Files under the destination.
        chain: The chain to place.

    Returns:
        Candidate folders relative to the destination; empty when the inputs
        are gone (typically because the chain already ran).
    """
    probes = chain_probes(chain)
    if probes:
        sets = [index.folders_holding(probe) for probe in probes]
    else:
        targets = [target for step in chain.steps for target in step.args]
        sets = [found for found in map(index.folders_holding, targets) if found]
    return set.intersection(*sets) if sets else set()


def single_folder(chain: Chain, folders: set[str]) -> str | None:
    """Pick the one candidate folder of a chain.

    Args:
        chain: The chain, for the message.
        folders: Candidates from :func:`chain_folders`.

    Returns:
        The folder, or None when there is none.

    Raises:
        UnfitError: When several folders fit.
    """
    if len(folders) > 1:
        listing = ", ".join(sorted(folder or "." for folder in folders))
        raise UnfitError(f"{chain.origin}: inputs found in several folders: {listing}")
    return next(iter(folders), None)


def probes_exist(folder: Path, chain: Chain) -> bool:
    """Check a located folder against the disk, in case the index is stale.

    Args:
        folder: Candidate working folder.
        chain: The chain to place.

    Returns:
        True when every input of the chain exists in ``folder``.
    """
    return all(matching_files(folder, probe) for probe in chain_probes(chain))


def windows_path(wine: Path, path: Path) -> str:
    r"""Ask Wine how a Linux path looks to Windows programs.

    Args:
        wine: The Wine binary.
        path: An absolute Linux path.

    Returns:
        The Windows spelling, e.g. ``Z:\games\pack``.

    Raises:
        UnfitError: When ``winepath`` fails or prints nothing.
    """
    result = subprocess.run(
        [str(wine), "winepath.exe", "-w", str(path)],
        env=wine_environment(),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        errors="replace",
        check=False,
    )
    lines = result.stdout.strip().splitlines()
    if result.returncode != 0 or not lines:
        raise UnfitError(f"winepath cannot map {path}: {result.stderr.strip()}")
    return lines[-1].strip()


def remove_tree(path: Path) -> bool:
    """Delete a folder, logging instead of hiding a failure.

    Args:
        path: Folder to delete; a missing folder counts as removed.

    Returns:
        True when the folder is gone.
    """
    try:
        shutil.rmtree(path)
    except FileNotFoundError:
        return True
    except OSError as error:
        LOGGER.warning("could not remove %s: %s", path, error)
        return False
    return True


def remove_empty_folder(path: Path) -> None:
    """Remove a folder only when it is empty; anything else is left alone.

    Args:
        path: Folder to remove.
    """
    with contextlib.suppress(OSError):
        path.rmdir()


def raw_copy(source: Path, target: Path, options: Mapping[str, int]) -> None:
    """Do what ``raw.exe IN OUT -ioff -ilen -ooff`` does, without truncating OUT.

    Args:
        source: File to read.
        target: File to write into; created when missing.
        options: ``ioff``, ``ilen`` and ``ooff`` in bytes.

    Raises:
        UnfitError: When the source is shorter than the requested range.
    """
    input_offset = options.get("ioff", 0)
    output_offset = options.get("ooff", 0)
    if "ilen" in options:
        remaining = options["ilen"]
    else:
        size = source.stat().st_size
        if input_offset > size:
            raise UnfitError(f"{source.name} is shorter than raw.exe expects")
        remaining = size - input_offset
    target.touch(exist_ok=True)
    with source.open("rb") as reader, target.open("r+b") as writer:
        reader.seek(input_offset)
        writer.seek(output_offset)
        while remaining > 0:
            chunk = reader.read(min(CHUNK_SIZE, remaining))
            if not chunk:
                raise UnfitError(f"{source.name} is shorter than raw.exe expects")
            writer.write(chunk)
            remaining -= len(chunk)


def clone_file(source: Path, target: Path) -> None:
    """Copy a file, sharing its blocks where the filesystem can (btrfs, XFS).

    ``copy_file_range`` clones on such filesystems, so a multi-gigabyte copy
    is instant; elsewhere it copies in the kernel, or Python copies.

    Args:
        source: File to copy.
        target: New file; replaced if it exists.
    """
    remaining = source.stat().st_size
    with source.open("rb") as reader, target.open("wb") as writer:
        copy_range = getattr(os, "copy_file_range", None)
        if copy_range is not None:
            try:
                while remaining > 0:
                    copied = copy_range(reader.fileno(), writer.fileno(), remaining)
                    if copied == 0:
                        break
                    remaining -= copied
            except OSError as error:
                LOGGER.debug("cannot clone %s (%s); copying it", source, error)
        if remaining > 0:
            writer.seek(0)
            writer.truncate()
            reader.seek(0)
            shutil.copyfileobj(reader, writer, CHUNK_SIZE)


def run_tool(command: Sequence[str], cwd: Path, *, wine: bool) -> None:
    """Run one helper program and raise with its output when it fails.

    Args:
        command: Command line; under Wine the second item is the program.
        cwd: Working folder.
        wine: Run with the unfit Wine environment.

    The program runs in its own process group, which is stopped when unfit
    is interrupted, and only its last lines of output are kept.

    Raises:
        UnfitError: When the program exits with a non-zero code.
    """
    tail: deque[str] = deque(maxlen=TOOL_OUTPUT_LINES)
    with subprocess.Popen(
        list(command),
        cwd=cwd,
        env=wine_environment() if wine else None,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        errors="replace",
        start_new_session=True,
    ) as process:
        assert process.stdout is not None
        try:
            for line in process.stdout:
                text = line.strip()
                if text and not TOOL_NOISE.match(text):
                    tail.append(text)
            returncode = process.wait()
        except BaseException:
            stop_process_group(process)
            raise
    if returncode != 0:
        tool = PureWindowsPath(command[1]).name if wine else Path(command[0]).name
        raise UnfitError(f"{tool} exited with {returncode}: {' | '.join(tail)}")


def contained(root: Path, path: Path, label: str) -> Path:
    """Make sure a path stays inside the game folder, links included.

    :func:`resolve_case_insensitive` already refuses ``..`` and absolute
    paths; this also catches a folder or file inside the game that is a link
    to somewhere else, which a pack's volumes could create.

    Args:
        root: Unpacked folder.
        path: A path below ``root``; it does not have to exist.
        label: What the path came from, for the message.

    Returns:
        ``path`` unchanged.

    Raises:
        UnfitError: When the path, once links are followed, leaves ``root``.
    """
    resolved_root = root.resolve()
    absolute = path.resolve()
    if absolute != resolved_root and resolved_root not in absolute.parents:
        raise UnfitError(f"post-install path leaves the destination: {label}")
    return path


def journal_path(root: Path, relative: str) -> Path | None:
    """Turn a path from an undo journal back into a path inside ``root``.

    The journal lives in the game folder, which a pack's volumes fill, so its
    paths are checked like a script's before anything is moved.

    Args:
        root: Unpacked folder.
        relative: A POSIX path relative to ``root``, as the journal stores it.

    Returns:
        The path, or None when it is absolute, uses ``..`` or leaves ``root``
        through a link.
    """
    pure = PurePosixPath(relative)
    if pure.is_absolute() or ".." in pure.parts or not pure.parts:
        return None
    path = root / pure
    resolved_root = root.resolve()
    resolved = path.parent.resolve()
    if resolved != resolved_root and resolved_root not in resolved.parents:
        return None
    return path


def record_undo(trash: Path, root: Path, moved: Path, original: Path) -> None:
    """Note in a chain's journal where a file is about to go and where it was.

    The entry is written before the rename, so a run killed in between
    leaves an entry whose file never moved; undoing skips it.

    Args:
        trash: The chain's trash folder, which holds the journal.
        root: Unpacked folder; paths are stored relative to it.
        moved: Where the file or folder is about to be.
        original: Where it is now.
    """
    trash.mkdir(parents=True, exist_ok=True)
    entry = {
        "moved": moved.relative_to(root).as_posix(),
        "original": original.relative_to(root).as_posix(),
    }
    with (trash / UNDO_JOURNAL).open("a", encoding="utf-8") as journal:
        journal.write(json.dumps(entry) + "\n")
        journal.flush()
        os.fsync(journal.fileno())


def undo_journal(trash: Path, root: Path) -> bool:
    """Put back everything a chain moved or deleted, newest first.

    Args:
        trash: The chain's trash folder.
        root: Unpacked folder.

    Returns:
        True when every entry was undone (or the chain had committed, so
        there is nothing to undo); False when something stayed in ``trash``.
    """
    journal = trash / UNDO_JOURNAL
    try:
        lines = journal.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return not any(trash.iterdir()) if trash.is_dir() else True
    entries: list[tuple[Path, Path]] = []
    for line in lines:
        try:
            entry = json.loads(line)
        except json.JSONDecodeError:
            LOGGER.warning("%s: unreadable undo entry %r", journal, line)
            return False
        if entry == UNDO_COMMITTED:
            return True
        if not isinstance(entry, dict):
            LOGGER.warning("%s: unexpected undo entry %r", journal, line)
            return False
        moved = journal_path(root, str(entry.get("moved", "")))
        original = journal_path(root, str(entry.get("original", "")))
        if moved is None or original is None:
            LOGGER.warning("%s: undo entry leaves the destination: %r", journal, line)
            return False
        entries.append((moved, original))
    complete = True
    for moved, original in reversed(entries):
        if not moved.exists() and not moved.is_symlink():
            continue
        try:
            if moved.is_dir() and original.is_dir() and not original.is_symlink():
                shutil.rmtree(original)
            original.parent.mkdir(parents=True, exist_ok=True)
            moved.replace(original)
        except OSError as error:
            LOGGER.warning("cannot put back %s: %s", original, error)
            complete = False
    return complete


def commit_journal(trash: Path) -> None:
    """Mark a chain as done, then drop the files it deleted.

    Args:
        trash: The chain's trash folder; nothing happens when it is missing.
    """
    if not trash.is_dir():
        return
    with (trash / UNDO_JOURNAL).open("a", encoding="utf-8") as journal:
        journal.write(json.dumps(UNDO_COMMITTED) + "\n")
        journal.flush()
        os.fsync(journal.fileno())
    remove_tree(trash)


def restore_interrupted_chains(root: Path) -> bool:
    """Undo chains a killed run left half done, before anything is planned.

    Without this, a chain that had already deleted its inputs would look
    finished on the next run and be skipped.

    Args:
        root: Unpacked folder.

    Returns:
        True when no unfinished chain is left in the trash folder.
    """
    trash_root = root / TRASH_DIR
    if not trash_root.is_dir():
        return True
    clean = True
    for trash in sorted(trash_root.iterdir()):
        if not trash.is_dir():
            continue
        if undo_journal(trash, root):
            remove_tree(trash)
            print(f"post-install: cleaned up {trash.name}, left by an earlier run")
            continue
        LOGGER.error(
            "post-install: %s holds files of an interrupted chain that unfit "
            "cannot put back; move them back by hand, then delete it",
            trash,
        )
        clean = False
    remove_empty_folder(trash_root)
    return clean


class ChainRunner:
    """Replays one chain inside its working folder.

    Every file a chain deletes or overwrites goes to the chain's trash folder,
    and every move is journalled, so a chain that fails is undone and leaves
    the folder as it found it.
    """

    def __init__(self, context: PostInstallContext, cwd: Path, trash: Path) -> None:
        """Bind the chain to its folder and a private folder for deleted files."""
        self._context = context
        self._cwd = cwd
        self._trash = trash
        self._deleted = 0

    def path(self, argument: str) -> Path:
        """Resolve a script argument and make sure it stays inside the game.

        Args:
            argument: A file argument from the script.

        Returns:
            The resolved path below the destination.

        Raises:
            UnfitError: When the path would leave the destination.
        """
        if is_placeholder_path(argument):
            base = self._context.scripts_root
            relative = strip_placeholder(argument)
        else:
            base, relative = self._cwd, argument
        return self.contained(resolve_case_insensitive(base, relative), argument)

    def contained(self, path: Path, argument: str) -> Path:
        """Make sure a resolved path stays inside the game, links included.

        Args:
            path: A resolved script path.
            argument: The argument it came from, for the message.

        Returns:
            ``path`` unchanged.

        Raises:
            UnfitError: When the path would leave the destination.
        """
        return contained(self._context.root, path, argument)

    def windows(self, path: Path) -> str:
        """Spell a path inside the destination for a program running under Wine.

        Args:
            path: A path below the destination.

        Returns:
            The Windows spelling, based on what ``winepath`` reported for the root.
        """
        relative = path.relative_to(self._context.root)
        return "\\".join([self._context.windows_root, *relative.parts])

    def run(self, chain: Chain) -> None:
        """Run every step; on success, drop the files the chain deleted.

        Args:
            chain: The chain to run.

        Raises:
            UnfitError: When a step fails; the chain's changes are undone first.
        """
        for step in chain.steps:
            try:
                self.run_step(step)
            except (UnfitError, OSError) as error:
                raise UnfitError(f"{chain.origin}: {error}{self.undo()}") from error
        commit_journal(self._trash)

    def undo(self) -> str:
        """Put back what the failed chain moved or deleted.

        Returns:
            A note for the error message.
        """
        if not self._trash.is_dir():
            return ""
        if undo_journal(self._trash, self._context.root):
            remove_tree(self._trash)
            return "; its changes were undone"
        return f"; some changes could not be undone, see {self._trash}"

    def record(self, moved: Path, original: Path) -> None:
        """Journal a rename before it happens, so a failure can reverse it.

        Args:
            moved: Where the file or folder is about to be.
            original: Where undo puts it: where it is now, or a trash slot
                for a file or folder the chain creates.
        """
        record_undo(self._trash, self._context.root, moved, original)

    def run_step(self, step: Step) -> None:
        """Replay one command.

        Args:
            step: The command to replay.

        Raises:
            UnfitError: When the command fails or is not supported.
        """
        handlers: dict[str, Callable[[Step], None]] = {
            "del": lambda command: self.delete(command.args),
            "rd": lambda command: self.remove_folders(command.args),
            "md": lambda command: self.make_folders(command.args),
            "copy": lambda command: self.concatenate(command.args),
            "move": lambda command: self.move(*command.args),
            "raw.exe": self.raw,
            "x.exe": self.xdelta,
        }
        if step.tool in handlers:
            handlers[step.tool](step)
        elif step.tool in EXTRACT_TOOLS:
            self.extract(step)
        elif step.tool in WINE_TOOLS:
            self.wine_tool(step)
        else:
            raise UnfitError(f"unsupported post-install tool {step.tool}")

    def raw(self, step: Step) -> None:
        """Do what ``raw.exe IN OUT [-ioff=N] [-ilen=N] [-ooff=N]`` does.

        Args:
            step: The ``raw.exe`` step.

        Raises:
            UnfitError: When the source is shorter than the range.
        """
        positional, options = raw_options(step.args)
        raw_copy(self.path(positional[0]), self.path(positional[1]), options)

    def extract(self, step: Step) -> None:
        """Run an archiver's ``x ARCHIVE`` and move what it unpacks into place.

        The archiver runs in an empty scratch folder, so it never meets an
        existing file; each file it writes then replaces its namesake in the
        working folder, journalled so that a failed chain removes it again.

        Args:
            step: The ``fgpack2.exe x ARCHIVE`` step (7-Zip).

        Raises:
            UnfitError: When the archiver fails, unpacks nothing or unpacks
                a link.
        """
        (argument,) = step_files(step).inputs
        archive = self.path(argument)
        scratch = self.contained(
            self._cwd / f"{archive.name}{WORK_SUFFIX}", f"{argument}{WORK_SUFFIX}"
        )
        if not remove_tree(scratch):
            raise UnfitError(f"cannot clear {scratch}")
        scratch.mkdir()
        try:
            run_tool(
                [
                    str(self._context.wine),
                    self.windows(self.program(step)),
                    step.args[0],
                    self.windows(archive),
                ],
                scratch,
                wine=True,
            )
            unpacked = self.adopt(scratch)
        finally:
            remove_tree(scratch)
        if not unpacked:
            raise UnfitError(f"{step.tool} unpacked nothing from {argument}")

    def adopt(self, scratch: Path) -> int:
        """Move every file below ``scratch`` to the same place in the working folder.

        Args:
            scratch: Folder a program unpacked into.

        Returns:
            How many files were moved.

        Raises:
            UnfitError: When the folder holds a link, or a file would replace
                a folder.
        """
        moved = 0
        for dirpath, dirnames, filenames in os.walk(scratch):
            folder = Path(dirpath)
            for name in (*dirnames, *filenames):
                if (folder / name).is_symlink():
                    link = (folder / name).relative_to(scratch).as_posix()
                    raise UnfitError(f"unpacked a link, which is not supported: {link}")
            for filename in filenames:
                relative = (folder / filename).relative_to(scratch)
                target = self.contained(
                    resolve_case_insensitive(self._cwd, str(relative)),
                    relative.as_posix(),
                )
                self.ensure_folder(target.parent, relative.parent.as_posix())
                self.place(folder / filename, target)
                moved += 1
        return moved

    def place(self, produced: Path, target: Path) -> None:
        """Move a new file into place, keeping the file it replaces for undo.

        The journal sends the new file to the trash on undo, which deletes it.

        Args:
            produced: The new file.
            target: Where it goes.

        Raises:
            UnfitError: When ``target`` is a folder.
        """
        if target.is_dir():
            raise UnfitError(f"{target.name} is a folder, not a file")
        if target.is_file():
            self.park(target)
        self.record(target, self.trash_slot(target.name))
        produced.replace(target)

    def make_folders(self, targets: Sequence[str]) -> None:
        """Do what ``md FOLDER...`` does; an existing folder is left alone.

        The first folder created is journalled, so undoing the chain removes
        it with everything below it.

        Args:
            targets: Folders to create, as written in the script.

        Raises:
            UnfitError: When a file is in the way.
        """
        for target in targets:
            self.ensure_folder(self.path(target), target)

    def ensure_folder(self, path: Path, label: str) -> None:
        """Create a folder and its parents, journalling the first one created.

        Undoing the chain then removes that folder with everything below it.

        Args:
            path: The folder; nothing happens when it exists.
            label: What the folder came from, for the message.

        Raises:
            UnfitError: When a file is in the way.
        """
        if path.is_dir():
            return
        top = path
        while not top.parent.exists():
            top = top.parent
        if top.exists() or top.is_symlink() or not top.parent.is_dir():
            raise UnfitError(f"a file is in the way of {label}")
        self.record(top, self.trash_slot(top.name))
        path.mkdir(parents=True)

    def program(self, step: Step) -> Path:
        r"""Find the Windows program a step runs.

        ``fitgirl2-path\work\TOOL`` in a script names the pack's ``work``
        folder. A ``{tmp}\...`` program of the install script comes from
        ``setup.exe`` when the installer carries it, else from that ``work``
        folder, which a volume unpacks into ``{tmp}``.

        Args:
            step: A step that runs a program.

        Returns:
            The program below the destination.

        Raises:
            UnfitError: When the program is in neither place.
        """
        if is_placeholder_path(step.exe):
            return self.path(step.exe)
        name = step.exe or step.tool
        bases = [self._context.installer_tools, self._context.scripts_root]
        for base in (folder for folder in bases if folder is not None):
            candidate = resolve_case_insensitive(base, name)
            if candidate.is_file():
                return candidate
        raise UnfitError(f"{name} is neither in setup.exe nor in the pack's files")

    def wine_tool(self, step: Step) -> None:
        """Run a helper program under Wine.

        ``x5.exe`` (hpatchz) refuses to overwrite its output, and an output
        left by an interrupted run is incomplete, so such a file is moved to
        the trash first. Tools that change a file in place work on a copy
        that replaces the file only on success; the old file goes to the
        trash, so a later failure in the chain restores it. ``x5n.exe -f``
        patches a whole folder in place, which cannot be undone.

        Args:
            step: A step of one of the :data:`WINE_TOOLS` other than an
                archiver.

        Raises:
            UnfitError: When the tool is missing, fails or writes nothing.
        """
        files = step_files(step)
        if writes_fresh_output(step):
            self.delete(files.outputs)
        self.remove_folders(files.new_folders)
        in_place = step.tool in IN_PLACE_TOOLS or is_reimport(step)
        target = self.path(files.outputs[0]) if in_place else None
        work = (
            self.contained(target.with_name(f"{target.name}{WORK_SUFFIX}"), step.tool)
            if target
            else None
        )
        literal = literal_positions(step)
        arguments: list[str] = []
        for index, arg in enumerate(step.args):
            if index in literal:
                arguments.append(arg)
                continue
            path = self.path(arg)
            arguments.append(self.windows(work if work and path == target else path))
        if target is not None and work is not None:
            clone_file(target, work)
        try:
            run_tool(
                [
                    str(self._context.wine),
                    self.windows(self.program(step)),
                    *arguments,
                ],
                self._cwd,
                wine=True,
            )
            if target is not None and work is not None:
                self.park(target)
                work.replace(target)
        except UnfitError as error:
            if step.tool == "x5n.exe" and not files.new_folders:
                raise UnfitError(
                    f"{error}; x5n.exe patches its folder in place, so the folder "
                    "may be half patched: unpack the game again before --finish"
                ) from error
            raise
        finally:
            if work is not None:
                work.unlink(missing_ok=True)
        for output in files.outputs:
            if not self.path(output).is_file():
                raise UnfitError(f"{step.tool} did not write {output}")
        for folder in files.new_folders:
            if not self.path(folder).is_dir():
                raise UnfitError(f"{step.tool} did not write {folder}")

    def xdelta(self, step: Step) -> None:
        """Apply an xdelta3 patch with the native ``xdelta3``.

        Args:
            step: The ``x.exe`` step.

        Raises:
            UnfitError: When the patch does not apply.
        """
        source, patch, output = (self.path(arg) for arg in xdelta_operands(step.args))
        command = [str(self._context.xdelta), "-f", "-d", "-s"]
        command += [str(source), str(patch), str(output)]
        run_tool(command, self._cwd, wine=False)

    def delete(self, targets: Sequence[str]) -> None:
        """Move deleted files aside; they are removed once the chain succeeds.

        Targets in the scripts folder never get here: :func:`parse_step` drops
        them so the scripts stay available for ``--finish``.

        Args:
            targets: Files to delete, as written in the script; install-script
                commands may use wildcards.
        """
        for target in targets:
            for path in self.matches(target):
                self.park(path)

    def remove_folders(self, targets: Sequence[str]) -> None:
        """Move folders aside like :meth:`delete`, for ``rd /s /q``.

        Args:
            targets: Folders to remove, as written in the script.
        """
        for target in targets:
            path = self.path(target)
            if path.is_dir():
                self.park(path)

    def concatenate(self, operands: Sequence[str]) -> None:
        """Do what ``copy /b A+B+... OUT`` does: join the sources into OUT.

        The result is written beside OUT and renamed over it, so a failure
        leaves OUT as it was. A wildcard never picks OUT itself.

        Args:
            operands: Sources (wildcards allowed), then the output.

        Raises:
            UnfitError: When a source matches no file.
        """
        *sources, target = operands
        output = self.path(target)
        files: list[Path] = []
        for source in sources:
            if not has_wildcard(source) and self.path(source) == output:
                found = [output] if output.is_file() else []
            else:
                found = [path for path in self.matches(source) if path != output]
            if not found:
                raise UnfitError(f"copy: no file matches {source}")
            files += found
        partial = self.contained(
            output.with_name(f"{output.name}{PARTIAL_SUFFIX}"), target
        )
        try:
            with partial.open("wb") as writer:
                for path in files:
                    with path.open("rb") as reader:
                        shutil.copyfileobj(reader, writer, CHUNK_SIZE)
            if output.is_file():
                self.park(output)
            partial.replace(output)
        finally:
            partial.unlink(missing_ok=True)

    def move(self, source: str, target: str) -> None:
        """Do what ``move /y SOURCE TARGET`` does: rename, replacing TARGET.

        A wildcard source moves every match into the folder TARGET; when
        nothing matches there is nothing to move.

        Args:
            source: File to move; a wildcard may end it.
            target: New name, or a folder to move it into.

        Raises:
            UnfitError: When the source is missing, or TARGET is not a folder
                for a wildcard source.
        """
        destination = self.path(target)
        if has_wildcard(source):
            found = self.matches(source)
            if found and not destination.is_dir():
                raise UnfitError(f"move: {target} is not a folder for {source}")
            for path in found:
                self.rename(path, destination / path.name)
            return
        origin = self.path(source)
        if not origin.is_file():
            raise UnfitError(f"move: {source} is missing")
        if destination.is_dir():
            destination = destination / origin.name
        self.rename(origin, self.contained(destination, target))

    def rename(self, origin: Path, destination: Path) -> None:
        """Move a file over another one, keeping the replaced file for undo.

        Args:
            origin: File to move.
            destination: Its new path; an existing file there goes to the trash.
        """
        if destination == origin:
            return
        if destination.is_file():
            self.park(destination)
        self.record(destination, origin)
        origin.replace(destination)

    def matches(self, pattern: str) -> list[Path]:
        """Resolve a script argument to the files it names, inside the game.

        Args:
            pattern: A file argument, possibly with wildcards.

        Returns:
            The existing files it names.
        """
        if not has_wildcard(pattern):
            path = self.path(pattern)
            return [path] if path.is_file() else []
        if is_placeholder_path(pattern):
            base, relative = self._context.scripts_root, strip_placeholder(pattern)
        else:
            base, relative = self._cwd, pattern
        return [
            self.contained(path, pattern) for path in matching_files(base, relative)
        ]

    def park(self, path: Path) -> None:
        """Move a file or folder into this chain's trash folder.

        Args:
            path: What to delete once the chain succeeds.
        """
        parked = self.trash_slot(path.name)
        self.record(parked, path)
        path.replace(parked)

    def trash_slot(self, name: str) -> Path:
        """Return an unused path in this chain's trash folder.

        Args:
            name: Name of the file or folder that goes there.

        Returns:
            A path that does not exist yet; the trash folder does.
        """
        self._trash.mkdir(parents=True, exist_ok=True)
        self._deleted += 1
        slot = self._trash / f"{self._deleted}-{name}"
        while slot.exists():
            slot = slot.with_name(f"0{slot.name}")
        return slot


@dataclasses.dataclass
class PostInstallTally:
    """How many chains ran and how many had nothing left to do."""

    ran: int = 0
    skipped: int = 0


class PlannedChain(NamedTuple):
    """A chain with its position in the batch and its working folder."""

    number: int
    chain: Chain
    cwd: Path


def plan_batch(
    context: PostInstallContext,
    batch: Batch,
    index: FileIndex,
    tally: PostInstallTally,
) -> tuple[list[PlannedChain], FileIndex]:
    """Find the working folder of every chain in a batch.

    The index is rebuilt when it cannot place a chain, since earlier chains
    may have created or removed files since it was built.

    Args:
        context: Destination and helper programs.
        batch: The batch to plan.
        index: Files under the destination, possibly stale.
        tally: Counts chains with nothing left to do.

    Returns:
        The runnable chains and the index to reuse for the next batch.

    Raises:
        UnfitError: When a chain fits several folders.
    """
    planned: list[PlannedChain] = []
    fresh = False
    for number, chain in enumerate(batch.chains):
        folders = chain_folders(index, chain)
        usable = len(folders) == 1 and probes_exist(
            context.root / next(iter(folders)), chain
        )
        if not usable and not fresh:
            index = FileIndex(context.root)
            fresh = True
            folders = chain_folders(index, chain)
        if not chain_probes(chain) and len(folders) > 1:
            LOGGER.warning(
                "%s: skipped, the files it deletes are in several folders",
                chain.origin,
            )
            tally.skipped += 1
            continue
        folder = single_folder(chain, folders)
        if folder is None:
            tally.skipped += 1
            continue
        planned.append(PlannedChain(number, chain, context.root / folder))
    return planned, index


def execute_batch(
    context: PostInstallContext,
    batch: Batch,
    planned: Sequence[PlannedChain],
    tally: PostInstallTally,
    workers: int,
) -> None:
    """Run planned chains, in parallel when the batch came from a run list.

    Args:
        context: Destination and helper programs.
        batch: The batch the chains belong to.
        planned: Chains with their working folders.
        tally: Counts the chains that ran.
        workers: Parallel chains for run lists.

    Raises:
        UnfitError: From the first chain that fails; pending chains are cancelled.
    """
    trash_root = context.root / TRASH_DIR

    def execute(item: PlannedChain) -> None:
        """Run one planned chain with its own trash folder.

        Args:
            item: The chain and its working folder.
        """
        trash = trash_root / f"{batch.origin.replace(':', '-')}-{item.number}"
        ChainRunner(context, item.cwd, trash).run(item.chain)

    try:
        if not batch.parallel or len(planned) <= 1:
            for item in planned:
                execute(item)
                tally.ran += 1
        else:
            print(f"  {batch.origin}: {len(planned)} commands in parallel", flush=True)
            with ThreadPoolExecutor(max_workers=workers) as pool:
                futures = [pool.submit(execute, item) for item in planned]
                try:
                    for done, future in enumerate(as_completed(futures), 1):
                        future.result()
                        tally.ran += 1
                        if done % 25 == 0 or done == len(futures):
                            print(f"    {done}/{len(futures)}", flush=True)
                except BaseException:
                    for future in futures:
                        future.cancel()
                    raise
    finally:
        remove_empty_folder(trash_root)


def run_batch(
    context: PostInstallContext,
    batch: Batch,
    index: FileIndex,
    tally: PostInstallTally,
    workers: int,
) -> FileIndex:
    """Plan and run one batch.

    Args:
        context: Destination and helper programs.
        batch: The batch to run.
        index: Files under the destination, possibly stale.
        tally: Counts chains that ran or were skipped.
        workers: Parallel chains for run lists.

    Returns:
        A file index that is fresh enough to reuse for the next batch.

    Raises:
        UnfitError: When a chain cannot be placed or fails.
    """
    planned, index = plan_batch(context, batch, index, tally)
    execute_batch(context, batch, planned, tally, workers)
    if batch.parallel and len(planned) > 1:
        index = FileIndex(context.root)
    return index


def print_tally(tally: PostInstallTally) -> None:
    """Print how many command chains ran and how many were skipped.

    Args:
        tally: Counts from one replay.
    """
    summary = f"post-install: {tally.ran} command chain(s) ran"
    if tally.skipped:
        summary += f", {tally.skipped} skipped (inputs gone, already applied?)"
    print(summary)


def run_post_install(
    dest: Path,
    wine: Path,
    *,
    setup: Path | None = None,
    extractor: Callable[[], Path] | None = None,
    skipped: Sequence[str] = (),
) -> int:
    """Replay the pack's ``build*.bat`` scripts and the commands in ``setup.exe``.

    Scripts the install script starts itself run at that point, in the
    folder it names; the others run first, in the folder their inputs are in.

    Args:
        dest: Unpacked folder.
        wine: Wine binary for helpers that only exist as Windows programs.
        setup: The pack's installer; None skips its commands.
        extractor: Returns ``fitgirl-extractor.exe`` for archives the install
            script unpacks from the game folder.
        skipped: Optional volumes in the pack folder that are not wanted.

    Returns:
        0 when there was nothing to do or everything ran, 1 on failure.

    Raises:
        UnfitError: When a tool the replay needs (``xdelta3``, ``innoextract``)
            is not installed.
    """
    try:
        if not restore_interrupted_chains(dest):
            return 1
        scripts = load_build_scripts(dest)
        actions = read_installer_commands(setup) if setup is not None else None
    except (UnfitError, OSError) as error:
        LOGGER.error("post-install: not replayed, %s", error)
        return 1
    parallel = max(1, (os.cpu_count() or 2) // 2)
    named = {
        action.script.lower()
        for action in actions or ()
        if isinstance(action, BuildScriptRun)
    }
    if scripts is not None:
        scripts.require_xdelta(dest)
        code = replay_build_scripts(dest, wine, scripts, skip=named, workers=parallel)
        if code != 0:
            return code
    if setup is None or not actions:
        return 0
    unwanted = frozenset(name.lower() for name in skipped)
    replay = InstallerReplay(setup, scripts, extractor, parallel, unwanted)
    return replay_installer_commands(dest, wine, replay, actions)


@dataclasses.dataclass(frozen=True)
class BuildScripts:
    """The pack's ``build*.bat`` scripts, parsed, by file name."""

    scripts_root: Path
    batches: dict[str, list[Batch]]
    xdelta: str | None

    def find(self, name: str) -> list[Batch] | None:
        """Return a script's batches, matching its name without regard to case.

        Args:
            name: Script file name, e.g. ``build01.bat``.

        Returns:
            The batches, or None when the pack has no such script.
        """
        lowered = name.lower()
        for script, batches in self.batches.items():
            if script.lower() == lowered:
                return batches
        return None

    def require_xdelta(self, dest: Path) -> None:
        """Fail early when the scripts apply xdelta patches and it is missing.

        Args:
            dest: Unpacked folder, for the command to run afterwards.

        Raises:
            UnfitError: When ``xdelta3`` is needed but not installed.
        """
        needs_xdelta = any(
            step.tool == "x.exe"
            for batches in self.batches.values()
            for batch in batches
            for chain in batch.chains
            for step in chain.steps
        )
        if self.xdelta is None and needs_xdelta:
            rerun = shlex.join(["unfit", "--finish", str(dest)])
            raise UnfitError(
                "xdelta3 is missing; this pack's post-install scripts apply xdelta "
                f"patches. Install xdelta3, then run: {rerun}"
            )


def post_install_context(
    dest: Path,
    wine: Path,
    windows_root: str,
    scripts: BuildScripts | None,
    installer_tools: Path | None = None,
) -> PostInstallContext:
    """Build the context that chains run in.

    Args:
        dest: Unpacked folder.
        wine: Wine binary.
        windows_root: How Windows programs see ``dest``.
        scripts: The pack's ``build*.bat`` scripts, if it has any; without
            them the ``fitgirl2-path`` placeholder stands for ``dest``.
        installer_tools: Folder of helpers unpacked from ``setup.exe``.

    Returns:
        The context.
    """
    return PostInstallContext(
        root=dest,
        scripts_root=scripts.scripts_root if scripts is not None else dest,
        wine=wine,
        xdelta=Path(scripts.xdelta or "xdelta3") if scripts else Path("xdelta3"),
        windows_root=windows_root,
        installer_tools=installer_tools,
    )


def load_build_scripts(dest: Path) -> BuildScripts | None:
    """Find and parse every ``build*.bat`` before anything runs.

    Args:
        dest: Unpacked folder.

    Returns:
        The parsed scripts, or None when the pack has none.

    Raises:
        UnfitError: When a script holds a command unfit does not replay.
    """
    found = find_post_install_scripts(dest)
    if found is None:
        return None
    scripts_root, scripts = found
    markers = wait_markers(scripts)
    batches = {
        script.name: parse_post_install_script(script, scripts_root, markers)
        for script in scripts
    }
    return BuildScripts(scripts_root, batches, shutil.which("xdelta3"))


def uses_wildcards(chain: Chain) -> bool:
    """Return True when a chain names files with ``*`` or ``?``.

    Such a chain can only run in a folder the install script names: in a
    folder guessed from its inputs, a pattern could match the wrong files.

    Args:
        chain: The chain to inspect.

    Returns:
        True when any argument holds a wildcard.
    """
    return any(has_wildcard(arg) for step in chain.steps for arg in step.args)


def replay_build_scripts(
    dest: Path,
    wine: Path,
    scripts: BuildScripts,
    *,
    skip: Iterable[str] = (),
    workers: int = 1,
) -> int:
    """Replay the ``build*.bat`` scripts the install script does not start.

    Each chain runs in the one folder that holds every input it reads.

    Args:
        dest: Unpacked folder.
        wine: Wine binary for helpers that only exist as Windows programs.
        scripts: The parsed scripts.
        skip: Lowercase names of scripts the install script runs itself.
        workers: Parallel chains for run lists.

    Returns:
        0 when there was nothing to do or everything ran, 1 on failure.
    """
    skipped = set(skip)
    pending = {
        name: batches
        for name, batches in scripts.batches.items()
        if name.lower() not in skipped
    }
    if not pending:
        return 0
    guessed = next(
        (
            chain.origin
            for batches in pending.values()
            for batch in batches
            for chain in batch.chains
            if uses_wildcards(chain)
        ),
        None,
    )
    if guessed is not None:
        LOGGER.error(
            "post-install: not replayed, %s: wildcards are only replayed in "
            "scripts that setup.exe starts in a folder it names",
            guessed,
        )
        return 1
    folder = scripts.scripts_root.relative_to(dest)
    print(f"post-install: replaying {', '.join(pending)} from {folder}")
    try:
        context = post_install_context(dest, wine, windows_path(wine, dest), scripts)
    except (UnfitError, OSError) as error:
        LOGGER.error("post-install: not replayed, %s", error)
        return 1
    tally = PostInstallTally()
    try:
        index = FileIndex(dest)
        for batches in pending.values():
            for batch in batches:
                index = run_batch(context, batch, index, tally, workers)
    except (UnfitError, OSError) as error:
        LOGGER.error("post-install: failed at %s", error)
        return 1
    print_tally(tally)
    return 0


def plan_in_folder(
    workdir: Path, batch: Batch, tally: PostInstallTally
) -> list[PlannedChain]:
    """Plan a batch whose working folder the install script names.

    Args:
        workdir: The folder the script runs in.
        batch: The batch to plan.
        tally: Counts chains with nothing left to do.

    Returns:
        The chains whose inputs are in ``workdir``; a delete-only chain runs
        when something it names is there.
    """
    planned: list[PlannedChain] = []
    for number, chain in enumerate(batch.chains):
        probes = chain_probes(chain)
        if probes:
            ready = probes_exist(workdir, chain)
        else:
            ready = has_pending_targets(workdir, chain)
        if ready:
            planned.append(PlannedChain(number, chain, workdir))
        else:
            tally.skipped += 1
    return planned


# --- commands in the install script ------------------------------------------
#
# Some repacks rebuild files from the install script instead of a build*.bat:
# after unpacking volumes into FOLDER, its [Code] section runs
# Exec('{cmd}', '/C "{tmp}\x5.exe" ARGS', '{app}\FOLDER\', ...). The compiled
# script (PascalScript, "IFPS") sits in the setup header, an LZMA block in
# setup.exe, and stores string literals inline in program order, so such a
# command shows up as the literals FOLDER, "/C ", "{tmp}\TOOL", ARGS, "{cmd}".
# fitgirl-extractor unpacks every volume into the game root, so inputs are
# taken from FOLDER first and from the root second.

SETUP_LOADER_MAGIC = b"rDlPtS\xcd\xe6\xd7\x7b\x0b\x2a"
SETUP_LOADER_FIELDS = struct.Struct("<8I")
SETUP_DATA_MAGIC = b"Inno Setup Setup Data ("
SETUP_ID_SIZE = 64
SETUP_BLOCK_HEADER = struct.Struct("<IIB")
SETUP_CHUNK_SIZE = 4096
SETUP_CHUNK_CRC = struct.Struct("<I")
LZMA_PROPS_SIZE = 5
SETUP_HEADER_LIMIT = 64 * 1024 * 1024
IFPS_MAGIC = b"IFPS"
IFPS_CONSTANT = 0x01
IFPS_TMP_LITERAL = re.compile(rb"\{tmp\}\\", re.IGNORECASE)
MAX_LITERAL_SIZE = 1 << 16
CONTROL_BYTES = re.compile(rb"[\x00-\x08\x0b\x0c\x0e-\x1f]")
INSTALLER_EXEC = re.compile(r"^\{tmp\}\\((?:[^\\{}]+\\)*[^\\{}]+\.exe)$", re.IGNORECASE)
INSTALLER_WORKDIR = re.compile(r"^\{app\}(?:\\(.*?))?\\?$", re.IGNORECASE)
INSTALLER_GAME_FILE = re.compile(r"^\{app\}\\(.*[^\\])$", re.IGNORECASE)
UNARC_LITERALS = ("{tmp}\\arc.ini", "{tmp}\\unarc.dll")
FOLLOW_UP_COMMANDS = frozenset({"del", "rd", "move"})
INNOEXTRACT_ENTRY = re.compile(r'^ - "(app|tmp)/(.+?)"', re.MULTILINE)
INSTALLER_BUILD_SCRIPT = re.compile(r"^\{tmp\}\\work\\(build\d*\.bat)$", re.IGNORECASE)
INSTALLER_VOLUME = re.compile(r"^\{src\}\\([^\\/{}]+\.bin)$", re.IGNORECASE)
INSTALLER_BATCH = re.compile(r"^\{tmp\}\\([^\\{}]+\.(?:bat|cmd))$", re.IGNORECASE)
INSTALLER_TMP = "{tmp}\\"
BATCH_CALL = "/c call"
BATCH_NOISE = re.compile(r"^(?:echo\s+off|rem(?:\s.*)?|::.*|pause)$", re.IGNORECASE)
BATCH_EXIT = re.compile(r"^exit(?:\s+/b)?(?:\s+0)?$", re.IGNORECASE)


@dataclasses.dataclass(frozen=True)
class InstallerCommand:
    """One command the install script runs, with its working folder."""

    origin: str
    workdir: str
    chain: Chain


@dataclasses.dataclass(frozen=True)
class ArchiveUnpack:
    """An archive the install script unpacks from the game folder with unarc.dll.

    Some packs unpack a volume, rebuild an archive from it (e.g. with
    ``x5.exe``) and unpack that archive into a subfolder.
    """

    origin: str
    archive: str
    target: str


@dataclasses.dataclass(frozen=True)
class BuildScriptRun:
    r"""A ``{tmp}\work\build*.bat`` the install script starts in a folder it names."""

    origin: str
    workdir: str
    script: str


@dataclasses.dataclass(frozen=True)
class VolumeUnpack:
    """A pack volume the install script unpacks into a folder of the game.

    The extractor already unpacked every volume; this matters when volumes
    hold the same file, see :func:`shared_input_volumes`.
    """

    origin: str
    volume: str
    target: str


@dataclasses.dataclass(frozen=True)
class TempVolumeUnpack:
    r"""A pack volume the install script unpacks into ``{tmp}``.

    ``base`` is the folder inside the volume that becomes ``{tmp}``; the
    extractor unpacked the whole volume into the game folder, so
    ``{tmp}\NAME`` is ``BASE\NAME`` there.
    """

    origin: str
    volume: str
    base: str


@dataclasses.dataclass(frozen=True)
class BatchCall:
    r"""``cmd /C call {tmp}\NAME.bat`` in a folder of the game."""

    origin: str
    workdir: str
    script: str


# Volume unpacks only mark where commands belong; they are not commands.
VOLUME_MARKERS = (VolumeUnpack, TempVolumeUnpack)


def count_commands(actions: Sequence[InstallerAction]) -> int:
    """Count the actions that are commands, not volume markers.

    Args:
        actions: Actions of an install script.

    Returns:
        How many of them do something themselves.
    """
    return sum(not isinstance(action, VOLUME_MARKERS) for action in actions)


InstallerAction = (
    InstallerCommand
    | ArchiveUnpack
    | BuildScriptRun
    | VolumeUnpack
    | TempVolumeUnpack
    | BatchCall
)


def decode_lzma1(payload: bytes) -> bytes:
    """Decompress Inno Setup's LZMA1 stream: 5 property bytes, then raw data.

    Args:
        payload: Properties byte, dictionary size and the compressed data.

    Returns:
        The decompressed bytes.

    Raises:
        UnfitError: When the properties are invalid or the data is corrupt.
    """
    if len(payload) < LZMA_PROPS_SIZE or payload[0] >= 9 * 5 * 5:
        raise UnfitError("setup header has invalid LZMA properties")
    props = payload[0]
    (dict_size,) = struct.unpack_from("<I", payload, 1)
    lzma_filter = {
        "id": lzma.FILTER_LZMA1,
        "lc": props % 9,
        "lp": props // 9 % 5,
        "pb": props // 45,
        "dict_size": min(dict_size, SETUP_HEADER_LIMIT),
    }
    try:
        decompressor = lzma.LZMADecompressor(lzma.FORMAT_RAW, filters=[lzma_filter])
        header = decompressor.decompress(
            payload[LZMA_PROPS_SIZE:], max_length=SETUP_HEADER_LIMIT
        )
    except lzma.LZMAError as error:
        raise UnfitError(f"setup header does not decompress: {error}") from error
    if not decompressor.eof and not decompressor.needs_input:
        raise UnfitError(
            f"setup header decompresses to more than {SETUP_HEADER_LIMIT} bytes"
        )
    return header


def read_setup_header(setup: Path) -> bytes:
    """Read the setup header (settings, entries, compiled script) of ``setup.exe``.

    Args:
        setup: An Inno Setup 5.1.5+ installer.

    Returns:
        The decompressed header block.

    Raises:
        UnfitError: When the file is not such an installer or a checksum fails.
    """
    data = setup.read_bytes()
    offset0 = find_setup_data(data, setup.name)
    if not data.startswith(SETUP_DATA_MAGIC, offset0):
        raise UnfitError(f"{setup.name} has no setup data where its loader points")
    position = offset0 + SETUP_ID_SIZE
    start = position + SETUP_BLOCK_HEADER.size
    if len(data) < start:
        raise UnfitError(f"{setup.name}: setup header is truncated")
    header_crc, stored_size, compressed = SETUP_BLOCK_HEADER.unpack_from(data, position)
    sizes = data[position + SETUP_CHUNK_CRC.size : start]
    block = data[start : start + stored_size]
    if zlib.crc32(sizes) != header_crc or len(block) != stored_size:
        raise UnfitError(f"{setup.name}: setup header is damaged")
    payload = bytearray()
    for offset in range(0, stored_size, SETUP_CHUNK_SIZE + SETUP_CHUNK_CRC.size):
        chunk_start = offset + SETUP_CHUNK_CRC.size
        if chunk_start >= stored_size:
            raise UnfitError(f"{setup.name}: setup header ends inside a chunk")
        (chunk_crc,) = SETUP_CHUNK_CRC.unpack_from(block, offset)
        chunk = block[chunk_start : chunk_start + SETUP_CHUNK_SIZE]
        if zlib.crc32(chunk) != chunk_crc:
            raise UnfitError(f"{setup.name}: setup header chunk fails its checksum")
        payload += chunk
    return decode_lzma1(bytes(payload)) if compressed else bytes(payload)


def find_setup_data(data: bytes, name: str) -> int:
    """Find the offset of the setup data through Inno Setup's loader table.

    The magic bytes can also occur in the loader's code, so every occurrence
    is tried and the first one whose table checksum matches wins.

    Args:
        data: The whole ``setup.exe``.
        name: The file name, for error messages.

    Returns:
        The offset of the setup data (``offset0`` in the loader table).

    Raises:
        UnfitError: When no occurrence holds a valid version 1 loader table.
    """
    checked_size = SETUP_LOADER_FIELDS.size - SETUP_CHUNK_CRC.size
    table = data.find(SETUP_LOADER_MAGIC)
    found_any = False
    while table >= 0:
        fields_at = table + len(SETUP_LOADER_MAGIC)
        if len(data) < fields_at + SETUP_LOADER_FIELDS.size:
            break
        found_any = True
        fields = SETUP_LOADER_FIELDS.unpack_from(data, fields_at)
        version, offset0, table_crc = fields[0], fields[5], fields[7]
        checked = data[table : fields_at + checked_size]
        if version == 1 and zlib.crc32(checked) == table_crc:
            return int(offset0)
        table = data.find(SETUP_LOADER_MAGIC, table + 1)
    if found_any:
        raise UnfitError(f"{name} has an unsupported Inno Setup loader table")
    raise UnfitError(f"{name} has no Inno Setup loader table")


def literal_type(code: bytes) -> bytes | None:
    r"""Find the type id the compiled script uses for string literals.

    Args:
        code: The compiled script, from its ``IFPS`` magic on.

    Returns:
        The 4-byte type id of the ``{tmp}\...`` literals, or None when there
        are none.
    """
    types: Counter[bytes] = Counter()
    for match in IFPS_TMP_LITERAL.finditer(code):
        start = match.start() - 9
        if start >= 0 and code[start] == IFPS_CONSTANT:
            types[code[start + 1 : start + 5]] += 1
    return types.most_common(1)[0][0] if types else None


def installer_literals(header: bytes) -> list[str]:
    """Return the string literals of the compiled install script, in order.

    Args:
        header: The setup header from :func:`read_setup_header`.

    Returns:
        Literals that look like text; empty when the header has no script.
    """
    start = header.find(IFPS_MAGIC)
    if start < 0:
        return []
    code = header[start:]
    string_type = literal_type(code)
    if string_type is None:
        return []
    pattern = re.compile(
        re.escape(bytes([IFPS_CONSTANT]) + string_type) + rb"(.{4})", re.DOTALL
    )
    literals: list[str] = []
    position = 0
    while match := pattern.search(code, position):
        (length,) = struct.unpack("<I", match.group(1))
        body = code[match.end() : match.end() + length]
        is_text = len(body) == length and not CONTROL_BYTES.search(body)
        if 0 < length <= MAX_LITERAL_SIZE and is_text:
            literals.append(body.decode("cp1252", errors="replace"))
            position = match.end() + length
        else:
            position = match.start() + 1
    return literals


def parse_installer_command(
    literals: Sequence[str], index: int, origin: str
) -> InstallerCommand:
    r"""Turn the literals around ``{tmp}\TOOL`` into a command chain.

    Args:
        literals: All literals of the script.
        index: Position of the ``{tmp}\TOOL`` literal.
        origin: Label for messages.

    Returns:
        The command with its working folder relative to the game folder.

    Raises:
        UnfitError: When the literals do not have the expected shape, or the
            arguments use anything but the tool and ``del``.
    """
    match = INSTALLER_EXEC.match(literals[index])
    exe = match.group(1) if match else literals[index]
    tool = PureWindowsPath(exe).name.lower()
    window = literals[index - 2 : index + 3]
    if index < 2 or len(window) != 5 or window[4].lower() != "{cmd}":
        raise UnfitError(f"{origin}: {tool} is not run in the expected way")
    workdir = installer_workdir(window[0], origin)
    if workdir is None:
        raise UnfitError(f"{origin}: {tool} runs outside the game folder: {window[0]}")
    text = f"{tool} {window[3]}"
    try:
        check_script_path(exe)
        if "{" in window[3]:
            raise UnfitError("Inno Setup constants in arguments are not supported")
        parts = split_and_chain(text)
        for part in parts[1:]:
            reject_cmd_operators(part)
        step = Step(tool, tuple(split_cmd_words(parts[0])[1:]), exe)
        files = step_files(step)
        for operand in (*files.inputs, *files.outputs, *files.new_folders):
            check_script_path(operand)
        for read_folder in files.folders:
            if PureWindowsPath(read_folder).parts:
                check_script_path(read_folder)
    except UnfitError as error:
        raise UnfitError(f"{origin}: {error}: {text}") from error
    if any(shell_command_name(part) not in FOLLOW_UP_COMMANDS for part in parts[1:]):
        raise UnfitError(f"{origin}: only del, rd or move may follow {tool}: {text}")
    rest = [parse_shell_step(part, origin) for part in parts[1:]]
    return InstallerCommand(origin, workdir, Chain(origin, (step, *rest)))


def parse_shell_command(
    literals: Sequence[str], index: int, origin: str
) -> InstallerCommand | None:
    r"""Turn ``{app}\FOLDER\``, ``/C ``, ``COMMANDS``, ``{cmd}`` into a chain.

    Args:
        literals: All literals of the script.
        index: Position of the ``/C `` literal.
        origin: Label for messages.

    Returns:
        The command, or None when it uses a command unfit does not replay.

    Raises:
        UnfitError: When a supported command has unsafe paths or switches.
    """
    text = literals[index + 1].strip()
    if INSTALLER_WORKDIR.match(literals[index - 1]) is None:
        return None
    parts = split_and_chain(text)
    if (
        "{" in text
        or "%" in text
        or any(unquoted_operator(part) is not None for part in parts)
        or any(shell_command_name(part) not in SHELL_COMMANDS for part in parts)
    ):
        return None
    workdir = installer_workdir(literals[index - 1], origin) or ""
    steps = tuple(parse_shell_step(part, origin) for part in parts)
    return InstallerCommand(origin, workdir, Chain(origin, steps))


def parse_archive_unpack(
    literals: Sequence[str], index: int, origin: str
) -> ArchiveUnpack | None:
    r"""Read an unarc.dll call that unpacks an archive from the game folder.

    The script passes ``{tmp}\arc.ini``, ``{tmp}\unarc.dll``, the target
    folder and the archive, in that order. Volumes come from ``{src}`` and
    are unpacked by the extractor, so only ``{app}`` archives are returned.

    Args:
        literals: All literals of the script.
        index: Position of the ``{tmp}\arc.ini`` literal.
        origin: Label for messages.

    Returns:
        The archive and its target folder, or None for any other call.

    Raises:
        UnfitError: When either path leaves the game folder.
    """
    window = [literal.lower() for literal in literals[index : index + 2]]
    if tuple(window) != UNARC_LITERALS or index + 3 >= len(literals):
        return None
    archive = INSTALLER_GAME_FILE.match(literals[index + 3])
    if archive is None or INSTALLER_WORKDIR.match(literals[index + 2]) is None:
        return None
    target = installer_workdir(literals[index + 2], origin) or ""
    check_installer_folder(archive.group(1), origin)
    return ArchiveUnpack(origin, archive.group(1), target)


def parse_build_script_run(
    literals: Sequence[str], index: int, origin: str
) -> BuildScriptRun | None:
    r"""Read ``{app}\FOLDER\``, ``{tmp}\work\buildNN.bat``: a script run in FOLDER.

    Args:
        literals: All literals of the script.
        index: Position to test.
        origin: Label for messages.

    Returns:
        The script and its folder, or None for any other literal.

    Raises:
        UnfitError: When the folder leaves the game folder.
    """
    match = INSTALLER_BUILD_SCRIPT.match(literals[index])
    if match is None or index == 0:
        return None
    workdir = installer_workdir(literals[index - 1], origin)
    if workdir is None:
        return None
    return BuildScriptRun(origin, workdir, match.group(1))


def parse_volume_unpack(
    literals: Sequence[str], index: int, origin: str
) -> VolumeUnpack | TempVolumeUnpack | None:
    r"""Read an unarc.dll call that unpacks a pack volume.

    ``{tmp}\arc.ini``, ``{tmp}\unarc.dll``, then either the game folder and
    ``{src}\VOLUME.bin``, or a base folder inside the volume, ``{tmp}\`` and
    ``{src}\VOLUME.bin``.

    Args:
        literals: All literals of the script.
        index: Position of the ``{tmp}\arc.ini`` literal.
        origin: Label for messages.

    Returns:
        The volume and where it goes, or None for any other call.

    Raises:
        UnfitError: When a folder leaves the game folder.
    """
    window = [literal.lower() for literal in literals[index : index + 2]]
    if tuple(window) != UNARC_LITERALS:
        return None
    first, second, third = [*literals[index + 2 : index + 5], "", "", ""][:3]
    volume = INSTALLER_VOLUME.match(second)
    if volume is not None and INSTALLER_WORKDIR.match(first) is not None:
        target = installer_workdir(first, origin) or ""
        return VolumeUnpack(origin, volume.group(1), target)
    if first.lower() == INSTALLER_TMP and volume is not None:
        return TempVolumeUnpack(origin, volume.group(1), "")
    volume = INSTALLER_VOLUME.match(third)
    if second.lower() != INSTALLER_TMP or volume is None or "{" in first:
        return None
    check_installer_folder(first, origin)
    return TempVolumeUnpack(origin, volume.group(1), first)


def parse_lead_volumes(literals: Sequence[str]) -> list[str]:
    r"""Find the volumes the install script unpacks into ``{tmp}`` before the game.

    Args:
        literals: String literals from :func:`installer_literals`.

    Returns:
        Volume names in script order, up to the first volume that goes into
        the game folder; empty when no volume does.

    Raises:
        UnfitError: When a folder leaves the game folder.
    """
    lead: list[str] = []
    for index in range(len(literals)):
        action = parse_volume_unpack(literals, index, "setup.exe")
        if isinstance(action, VolumeUnpack):
            return lead
        if action is not None:
            lead.append(action.volume)
    return []


def read_lead_volumes(setup: Path, usable: Sequence[Path]) -> tuple[str, ...]:
    """Name the volumes to unpack before the others, as the installer does.

    Args:
        setup: The pack's installer.
        usable: The volumes this run unpacks.

    Returns:
        File names out of ``usable``; none when the setup header cannot be
        read (logged).
    """
    try:
        stat = setup.stat()
        literals = setup_literals(setup, stat.st_mtime_ns, stat.st_size)
        lead = {name.lower() for name in parse_lead_volumes(literals)}
    except (UnfitError, OSError) as error:
        LOGGER.debug("install script not read for the volume order: %s", error)
        return ()
    return tuple(path.name for path in usable if path.name.lower() in lead)


def installer_workdir(literal: str, origin: str) -> str | None:
    r"""Read an ``{app}\FOLDER\`` literal: a folder inside the game folder.

    Args:
        literal: One literal of the script.
        origin: Label for messages.

    Returns:
        The folder relative to the game folder (empty for the game folder),
        or None when the literal is not an ``{app}`` folder.

    Raises:
        UnfitError: When the folder leaves the game folder.
    """
    match = INSTALLER_WORKDIR.match(literal)
    if match is None:
        return None
    folder = match.group(1) or ""
    check_installer_folder(folder, origin)
    return folder


def check_installer_folder(folder: str, origin: str) -> None:
    """Reject a folder of the install script that leaves the game folder.

    Args:
        folder: The folder as written in the script; empty for the game folder.
        origin: Label for messages.

    Raises:
        UnfitError: For absolute paths and ``..``.
    """
    if not folder:
        return
    try:
        check_script_path(folder)
    except UnfitError as error:
        raise UnfitError(f"{origin}: {error}: {folder}") from error


def parse_batch_call(
    literals: Sequence[str], index: int, origin: str
) -> BatchCall | None:
    r"""Read ``{app}\FOLDER\``, ``/C call ``, ``{tmp}\NAME.bat``, ``{cmd}``.

    Args:
        literals: All literals of the script.
        index: Position to test.
        origin: Label for messages.

    Returns:
        The call, or None for any other literal.

    Raises:
        UnfitError: When the folder leaves the game folder.
    """
    if (
        literals[index].strip().lower() != BATCH_CALL
        or not 0 < index < len(literals) - 2
    ):
        return None
    script = INSTALLER_BATCH.match(literals[index + 1])
    if script is None or literals[index + 2].lower() != "{cmd}":
        return None
    workdir = installer_workdir(literals[index - 1], origin)
    if workdir is None:
        return None
    return BatchCall(origin, workdir, script.group(1))


def is_shell_command(literals: Sequence[str], index: int) -> bool:
    r"""Return True when ``literals[index]`` starts a plain ``cmd /C`` command.

    Args:
        literals: All literals of the script.
        index: Position to test.

    Returns:
        True for ``/C `` followed by command text (not a ``{tmp}`` program)
        and ``{cmd}``.
    """
    return (
        literals[index].strip().lower() == "/c"
        and 0 < index < len(literals) - 2
        and literals[index + 2].lower() == "{cmd}"
        and not INSTALLER_EXEC.match(literals[index + 1])
    )


def parse_installer_commands(
    literals: Sequence[str],
) -> tuple[list[InstallerAction], list[str]]:
    r"""Find what an install script does in the game folder after unpacking.

    Three shapes are recognised, in program order: ``cmd /C "{tmp}\TOOL" ...``
    with a known helper, plain ``cmd /C`` commands (``del``, ``rd``,
    ``copy /b``, ``move``) and unarc.dll calls that unpack an archive from the
    game folder.

    Args:
        literals: String literals from :func:`installer_literals`.

    Returns:
        The actions unfit can replay, and descriptions of other programs or
        commands the script runs in the game folder (tools that only work on
        the installer's temp files, such as an ``arc.ini`` rewrite, are left
        out).

    Raises:
        UnfitError: When a known tool or command is used in a way unfit
            cannot replay.
    """
    actions: list[InstallerAction] = []
    others: list[str] = []
    markers = 0

    def origin() -> str:
        return f"setup.exe command {len(actions) - markers + 1}"

    for index, literal in enumerate(literals):
        found = (
            parse_archive_unpack(literals, index, origin())
            or parse_volume_unpack(literals, index, origin())
            or parse_build_script_run(literals, index, origin())
            or parse_batch_call(literals, index, origin())
        )
        if isinstance(found, VOLUME_MARKERS):
            markers += 1
            found = dataclasses.replace(found, origin=f"setup.exe {found.volume}")
        if found is not None:
            actions.append(found)
            continue
        if is_shell_command(literals, index):
            command = parse_shell_command(literals, index, origin())
            in_game = bool(INSTALLER_WORKDIR.match(literals[index - 1]))
            if command is not None:
                actions.append(command)
            elif in_game and literals[index + 1].strip() not in others:
                others.append(literals[index + 1].strip())
            continue
        match = INSTALLER_EXEC.match(literal)
        if not match or index == 0 or literals[index - 1].strip().lower() != "/c":
            continue
        tool = PureWindowsPath(match.group(1)).name.lower()
        if tool not in INSTALLER_TOOLS:
            in_game = index >= 2 and bool(INSTALLER_WORKDIR.match(literals[index - 2]))
            if in_game and tool not in others:
                others.append(tool)
            continue
        actions.append(parse_installer_command(literals, index, origin()))
    return actions, others


def input_found(root: Path, workdir: Path, probe: str) -> bool:
    """Return True when a chain input is in its working folder or in the root.

    Args:
        root: Unpacked folder.
        workdir: The chain's working folder.
        probe: Input as written in the script; wildcards match in ``workdir``
            only.

    Returns:
        True when at least one file fits.
    """
    if matching_files(workdir, probe):
        return True
    return not has_wildcard(probe) and resolve_case_insensitive(root, probe).is_file()


def chain_has_work(workdir: Path, chain: Chain) -> bool:
    """Return True when a chain can run in its folder and has something to do.

    Args:
        workdir: The chain's working folder.
        chain: The chain.

    Returns:
        True when every input it reads is there, or, for a chain that reads
        nothing, when something it deletes is still there.
    """
    if not chain_probes(chain):
        return has_pending_targets(workdir, chain)
    return probes_exist(workdir, chain)


def find_batch_script(root: Path, bases: Sequence[str], script: str) -> Path | None:
    r"""Find a ``{tmp}`` batch file in the folders that stand for ``{tmp}``.

    Args:
        root: Unpacked folder.
        bases: Folders of the ``{tmp}`` volume unpacks so far, in order.
        script: The batch file name.

    Returns:
        The file from the latest unpack that has it (what the installer's
        ``{tmp}`` would hold then), or None.
    """
    for base in reversed(bases):
        path = resolve_case_insensitive(root, str(PureWindowsPath(base, script)))
        if path.is_file():
            return contained(root, path, script)
    return None


def has_pending_targets(workdir: Path, chain: Chain) -> bool:
    """Return True when a ``del``/``rd``/``md`` chain still has something to do.

    Args:
        workdir: The chain's working folder.
        chain: A chain whose steps read no files.

    Returns:
        True when a file or folder it removes exists, or a folder it creates
        does not.
    """
    for step in chain.steps:
        for target in step.args:
            if step.tool == "del" and matching_files(workdir, target):
                return True
            if step.tool in {"rd", "md"}:
                is_dir = resolve_case_insensitive(workdir, target).is_dir()
                if is_dir is (step.tool == "rd"):
                    return True
    return False


def place_installer_inputs(root: Path, command: InstallerCommand) -> Path | None:
    """Gather a command's inputs in its working folder.

    Inputs the extractor left in the game root are moved into the working
    folder, where the installer would have unpacked them. Wildcard inputs are
    only looked for in the working folder.

    Args:
        root: Unpacked folder.
        command: The command to place.

    Returns:
        The working folder, or None when an input is missing (the command
        already ran, or its optional volume was not unpacked) or, for a
        command that only deletes, nothing it names is left.
    """
    workdir = contained(
        root, resolve_case_insensitive(root, command.workdir), command.workdir
    )
    probes = chain_probes(command.chain)
    if not probes:
        return workdir if has_pending_targets(workdir, command.chain) else None
    moves: list[Move] = []
    missing: list[str] = []
    for probe in probes:
        if matching_files(workdir, probe):
            continue
        stray = None if has_wildcard(probe) else resolve_case_insensitive(root, probe)
        if stray is not None and stray.is_file():
            target = resolve_case_insensitive(workdir, probe)
            moves.append(
                Move(contained(root, stray, probe), contained(root, target, probe))
            )
        else:
            missing.append(probe)
    missing += [
        folder
        for folder in chain_folder_probes(command.chain)
        if not resolve_case_insensitive(workdir, folder).is_dir()
    ]
    if missing:
        if moves:
            LOGGER.warning(
                "%s: skipped, %s missing; left %s in place",
                command.origin,
                ", ".join(missing),
                ", ".join(move.source.name for move in moves),
            )
        return None
    if moves:
        apply_moves(moves)
        names = ", ".join(move.source.name for move in moves)
        print(f"  moved {names} into {command.workdir or '.'}")
    return workdir


def unpack_installer_tools(
    innoextract: str, setup: Path, staging: Path, names: Sequence[str]
) -> Path:
    r"""Unpack the helper programs the install script runs from ``{tmp}``.

    Args:
        innoextract: The ``innoextract`` binary.
        setup: The pack's installer.
        staging: Empty folder inside the destination to unpack into.
        names: Program paths below ``{tmp}``, e.g. ``x5.exe`` or
            ``_Redist\builder.exe``.

    Returns:
        The folder holding the programs (what ``{tmp}`` stands for).

    Raises:
        UnfitError: When the staging folder cannot be cleared or a program is
            not in the installer.
    """
    if not remove_tree(staging):
        raise UnfitError(f"cannot clear {staging}")
    command = [innoextract, "--extract", "--silent", "--output-dir", str(staging)]
    for name in names:
        command += ["--include", f"tmp/{PureWindowsPath(name).as_posix()}"]
    run_tool([*command, str(setup)], setup.parent, wine=False)
    folder = staging / "tmp"
    for name in names:
        if not resolve_case_insensitive(folder, name).is_file():
            raise UnfitError(f"innoextract did not unpack {name} from {setup.name}")
    return folder


@dataclasses.dataclass(frozen=True)
class InstallerFiles:
    """The files ``setup.exe`` carries, lowercase, relative, with ``/``."""

    tmp: frozenset[str]
    app: frozenset[str]


def installer_files(innoextract: str, setup: Path) -> InstallerFiles:
    """List the files ``setup.exe`` carries for ``{tmp}`` and the game folder.

    fitgirl-extractor copies the game-folder ones into every destination it
    unpacks to; the ``{tmp}`` ones are the helpers innoextract can unpack.

    Args:
        innoextract: The ``innoextract`` binary.
        setup: The pack's installer.

    Returns:
        Both lists.

    Raises:
        UnfitError: When ``innoextract`` cannot list the installer.
    """
    result = subprocess.run(
        [innoextract, "--list", "--quiet", str(setup)],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        errors="replace",
        check=False,
    )
    if result.returncode != 0:
        detail = (result.stderr.strip().splitlines() or ["no output"])[-1]
        raise UnfitError(f"innoextract cannot list {setup.name}: {detail}")
    entries: dict[str, set[str]] = {"app": set(), "tmp": set()}
    for match in INNOEXTRACT_ENTRY.finditer(result.stdout):
        entries[match.group(1)].add(match.group(2).lower())
    return InstallerFiles(frozenset(entries["tmp"]), frozenset(entries["app"]))


@dataclasses.dataclass(frozen=True)
class ArchiveTools:
    """What unpacking an archive from the game folder needs."""

    toolchain: Toolchain
    setup: Path
    installer_files: frozenset[str]


def move_archive_files(scratch: Path, target: Path, skip: frozenset[str]) -> int:
    """Move what the extractor unpacked into the target folder.

    Args:
        scratch: The extractor's destination.
        target: Folder the install script unpacks the archive into.
        skip: Lowercase relative paths to leave out (the installer's own
            files, which the extractor copies into every destination).

    Returns:
        How many files were moved.
    """
    moved = 0
    for dirpath, dirnames, filenames in os.walk(scratch):
        dirnames[:] = [name for name in dirnames if name not in SKIP_DIRS]
        folder = Path(dirpath)
        relative_dir = folder.relative_to(scratch)
        for filename in filenames:
            relative = relative_dir / filename
            if relative.as_posix().lower() in skip:
                continue
            destination = resolve_case_insensitive(target, str(relative))
            contained(target, destination, relative.as_posix())
            destination.parent.mkdir(parents=True, exist_ok=True)
            (folder / filename).replace(destination)
            moved += 1
    return moved


def unpack_game_archive(root: Path, action: ArchiveUnpack, tools: ArchiveTools) -> None:
    """Unpack an archive from the game folder into the folder the script names.

    The archive is then deleted, as the installer's unpacker does.

    Args:
        root: Unpacked folder.
        action: The archive and its target folder.
        tools: Wine, the extractor and the installer's own files.

    Raises:
        UnfitError: When the extractor fails or unpacks nothing.
    """
    archive = contained(
        root, resolve_case_insensitive(root, action.archive), action.archive
    )
    target = contained(
        root, resolve_case_insensitive(root, action.target), action.target
    )
    moved = unpack_one_archive(root, archive, target, tools)
    archive.unlink()
    where = action.target or "."
    print(f"  {action.origin}: unpacked {archive.name}, {moved} file(s) into {where}")


def unpack_one_archive(
    root: Path, archive: Path, target: Path, tools: ArchiveTools
) -> int:
    """Unpack one FreeArc archive into a folder of the game.

    fitgirl-extractor only reads ``*.bin`` volumes beside ``setup.exe`` and
    copies the installer's own files into every destination, so the archive
    is linked into a staging folder as a volume, unpacked into a scratch
    folder in the game, and only its own files are moved into place.

    Args:
        root: Unpacked folder, which holds the scratch folder.
        archive: The archive or pack volume.
        target: Folder to move its files into.
        tools: Wine, the extractor and the installer's own files.

    Returns:
        How many files were moved.

    Raises:
        UnfitError: When the extractor fails or unpacks nothing.
    """
    staging = STATE_DIR / "staging" / f"{os.getpid()}-archive"
    scratch = root / ARCHIVE_SCRATCH_DIR
    for folder in (staging, scratch):
        if not remove_tree(folder):
            raise UnfitError(f"cannot clear {folder}")
    staging.mkdir(parents=True)
    try:
        (staging / "setup.exe").symlink_to(tools.setup)
        volume = staging / f"{archive.stem}{EXTRACTOR_VOLUME_SUFFIX}"
        volume.symlink_to(archive)
        flags = ExtractFlags(skip_bin_check=True, skip_verify=True)
        run_tool(
            build_extract_command(tools.toolchain, staging, scratch, flags),
            staging,
            wine=True,
        )
        moved = move_archive_files(scratch, target, tools.installer_files)
    finally:
        remove_tree(staging)
        remove_tree(scratch)
    if not moved:
        raise UnfitError(f"the extractor unpacked nothing from {archive.name}")
    return moved


def names_path(pattern: PureWindowsPath, path: PureWindowsPath) -> bool:
    """Tell whether a ``del`` argument names a file, without looking on disk.

    Args:
        pattern: The argument, with its folder; wildcards only in the name.
        path: The file.

    Returns:
        True when it does, without regard to case.
    """
    return (
        pattern.parent == path.parent
        and wildcard_pattern(pattern.name).fullmatch(path.name) is not None
    )


def shared_input_volumes(
    root: Path, actions: Sequence[InstallerAction]
) -> frozenset[str]:
    """Return the volumes that must be unpacked again, one at a time.

    Some packs ship one file per optional volume under the same name (e.g. a
    patch per voice-over language) and apply each right after unpacking its
    volume. The extractor unpacks all volumes up front, so only the last
    copy is left. A volume counts when the commands that follow it read and
    then delete a file that the commands after another volume read and delete
    too, and that file is still there (nothing applied yet). A file they only
    read, such as the one every language is a patch for, is there once.

    Args:
        root: Unpacked folder.
        actions: The install script's actions.

    Returns:
        Lowercase volume names; empty when there is nothing to redo.
    """
    reads: dict[str, set[PureWindowsPath]] = {}
    deletes: dict[str, set[PureWindowsPath]] = {}
    probe_of: dict[PureWindowsPath, str] = {}
    current: str | None = None
    for action in actions:
        if isinstance(action, VolumeUnpack):
            current = action.volume.lower()
            reads.setdefault(current, set())
            deletes.setdefault(current, set())
        elif isinstance(action, (ArchiveUnpack, TempVolumeUnpack)):
            current = None
        elif current is not None and isinstance(action, InstallerCommand):
            folder = PureWindowsPath(action.workdir)
            for probe in chain_probes(action.chain):
                reads[current].add(folder / probe)
                probe_of[folder / probe] = probe
            deletes[current].update(
                folder / argument
                for step in action.chain.steps
                if step.tool == "del"
                for argument in step.args
            )
    used_up = {
        volume: {
            path
            for path in paths
            if any(names_path(pattern, path) for pattern in deletes[volume])
        }
        for volume, paths in reads.items()
    }
    counts = Counter(path for paths in used_up.values() for path in paths)
    shared = {path for path, count in counts.items() if count > 1}
    if not any(
        matching_files(root, str(path)) or matching_files(root, probe_of[path])
        for path in shared
    ):
        return frozenset()
    return frozenset(volume for volume, paths in used_up.items() if paths & shared)


def batch_steps(script: Path) -> list[tuple[str, Step]]:
    """Parse a batch file the install script calls: one command per line.

    A leading ``@`` only hides the command's echo, so it is dropped, and so
    are ``pause`` and comments. ``exit`` ends the script. Labels and ``goto``
    change which lines run, so they fail as unsupported commands.

    Args:
        script: The ``.bat`` file.

    Returns:
        ``(script:line, step)`` pairs; each line runs on its own, as ``cmd``
        runs them.

    Raises:
        UnfitError: For commands unfit does not replay.
    """
    steps: list[tuple[str, Step]] = []
    for number, raw_line in enumerate(read_script_lines(script), start=1):
        line = raw_line.strip().removeprefix("@").strip()
        if BATCH_EXIT.match(line):
            break
        if not line or BATCH_NOISE.match(line):
            continue
        origin = f"{script.name}:{number}"
        steps.append((origin, parse_shell_step(line, origin)))
    return steps


def script_has_work(root: Path, action: BuildScriptRun, scripts: BuildScripts) -> bool:
    """Return True when some chain of a named script can run in its folder.

    Args:
        root: Unpacked folder.
        action: The script and its folder.
        scripts: The pack's parsed scripts.

    Returns:
        True when at least one chain has its inputs in the folder.
    """
    workdir = resolve_case_insensitive(root, action.workdir)
    batches = scripts.find(action.script) or []
    tally = PostInstallTally()
    return any(plan_in_folder(workdir, batch, tally) for batch in batches)


def batch_has_work(root: Path, action: BatchCall, temp_bases: Sequence[str]) -> bool:
    """Return True when a line of a called batch file has something to do.

    Args:
        root: Unpacked folder.
        action: The call.
        temp_bases: Folders of the ``{tmp}`` volume unpacks before it.

    Returns:
        True when the batch file is there and one of its lines can run.
    """
    script = find_batch_script(root, temp_bases, action.script)
    if script is None:
        return False
    workdir = resolve_case_insensitive(root, action.workdir)
    return any(
        chain_has_work(workdir, Chain(origin, (step,)))
        for origin, step in batch_steps(script)
    )


def has_pending_input(
    root: Path,
    actions: Sequence[InstallerAction],
    scripts: BuildScripts | None = None,
) -> bool:
    """Return True when some action would run, so replay has work to do.

    An archive counts while it exists, a build script while one of its chains
    has its inputs, a batch call while one of its lines has work. A command
    counts when every input it reads is in its working folder or the root,
    apart from inputs an earlier command creates (e.g. the archive a later
    command patches in place), which stay after a finished replay; a command
    that only deletes counts while something it deletes is there.

    Args:
        root: Unpacked folder.
        actions: Actions from the install script.
        scripts: The pack's parsed ``build*.bat`` scripts, if it has any.

    Returns:
        True when an action still has its inputs.
    """
    produced: set[str] = set()
    temp_bases: list[str] = []
    for action in actions:
        if isinstance(action, ArchiveUnpack):
            if resolve_case_insensitive(root, action.archive).is_file():
                return True
            continue
        if isinstance(action, BuildScriptRun):
            if scripts is not None and script_has_work(root, action, scripts):
                return True
            continue
        if isinstance(action, TempVolumeUnpack):
            temp_bases.append(action.base)
            continue
        if isinstance(action, BatchCall):
            if batch_has_work(root, action, temp_bases):
                return True
            continue
        if not isinstance(action, InstallerCommand):
            continue
        folder = PureWindowsPath(action.workdir)
        workdir = resolve_case_insensitive(root, action.workdir)
        if not chain_probes(action.chain):
            if has_pending_targets(workdir, action.chain):
                return True
            continue
        probes = [
            probe
            for probe in chain_probes(action.chain)
            if (folder / probe).as_posix().lower() not in produced
        ]
        folders_present = all(
            resolve_case_insensitive(workdir, read_folder).is_dir()
            for read_folder in chain_folder_probes(action.chain)
        )
        inputs_present = all(input_found(root, workdir, probe) for probe in probes)
        if probes and inputs_present and folders_present:
            return True
        produced.update(
            (folder / output).as_posix().lower()
            for step in action.chain.steps
            for output in step_files(step).outputs
        )
    return False


def read_installer_commands(setup: Path) -> list[InstallerAction] | None:
    """Read the replayable actions of an install script.

    Args:
        setup: The pack's installer.

    Returns:
        The actions, or None when the header cannot be read (logged).

    Raises:
        UnfitError: When a known tool is called in a way unfit cannot replay.
    """
    try:
        stat = setup.stat()
    except OSError as error:
        LOGGER.warning("install script commands not checked: %s", error)
        return None
    actions = installer_commands(setup, stat.st_mtime_ns, stat.st_size)
    return list(actions) if actions is not None else None


@functools.lru_cache(maxsize=4)
def installer_commands(
    setup: Path, mtime_ns: int, size: int
) -> tuple[InstallerAction, ...] | None:
    """Parse an install script once per run and report what it skips once.

    The modification time and size are part of the cache key, so a changed
    file is read again.

    Args:
        setup: The pack's installer.
        mtime_ns: Its modification time, for the cache key.
        size: Its size, for the cache key.

    Returns:
        The actions, or None when the header cannot be read (logged).

    Raises:
        UnfitError: When a known tool is called in a way unfit cannot replay.
    """
    try:
        literals = setup_literals(setup, mtime_ns, size)
    except (UnfitError, OSError) as error:
        LOGGER.warning("install script commands not checked: %s", error)
        return None
    actions, others = parse_installer_commands(literals)
    for tool in others:
        LOGGER.warning("%s also runs %s, which unfit does not replay", setup.name, tool)
    return tuple(actions)


@functools.lru_cache(maxsize=4)
def setup_literals(setup: Path, mtime_ns: int, size: int) -> tuple[str, ...]:
    """Read the string literals of an install script, once per run.

    Args:
        setup: The pack's installer.
        mtime_ns: Its modification time, for the cache key.
        size: Its size, for the cache key.

    Returns:
        The literals, see :func:`installer_literals`.

    Raises:
        UnfitError: When the setup header cannot be read.
    """
    return tuple(installer_literals(read_setup_header(setup)))


def helper_programs(
    actions: Sequence[InstallerAction], carried: frozenset[str]
) -> list[str]:
    r"""Return the ``{tmp}`` programs the commands run that ``setup.exe`` carries.

    Programs it does not carry come from a volume unpacked into ``{tmp}``,
    such as ``work\fgpack.exe``; they are run from the pack's files.

    Args:
        actions: Actions from the install script.
        carried: The ``{tmp}`` files of :func:`installer_files`.

    Returns:
        Their paths below ``{tmp}``, sorted, each once.
    """
    return sorted(
        {
            step.exe or step.tool
            for action in actions
            if isinstance(action, InstallerCommand)
            for step in action.chain.steps
            if step.tool in WINE_TOOLS
            and PureWindowsPath(step.exe or step.tool).as_posix().lower() in carried
        }
    )


@dataclasses.dataclass(frozen=True)
class InstallerReplay:
    """The installer and what its actions may need."""

    setup: Path
    scripts: BuildScripts | None
    extractor: Callable[[], Path] | None
    workers: int
    skipped: frozenset[str] = frozenset()


class InstallerReplayer:
    """Runs install-script actions in order, preparing tools when first needed."""

    def __init__(
        self,
        context: PostInstallContext,
        replay: InstallerReplay,
        files: InstallerFiles,
        actions: Sequence[InstallerAction],
    ) -> None:
        """Bind the destination, Wine, the installer and its file list.

        Which volumes to unpack again is decided here, once, before any of
        ``actions`` runs.
        """
        self._context = context
        self._replay = replay
        self._files = files
        self._archive_tools: ArchiveTools | None = None
        self._redo = shared_input_volumes(context.root, actions)
        self._temp_bases: list[str] = []
        self._skip_segment = False
        self.tally = PostInstallTally()

    def run(self, action: InstallerAction) -> None:
        """Run one action, or count it as skipped when its inputs are gone.

        Args:
            action: The action to run.

        Raises:
            UnfitError: When the action fails.
        """
        root = self._context.root
        if isinstance(action, (ArchiveUnpack, VolumeUnpack, TempVolumeUnpack)):
            self._skip_segment = False
        if isinstance(action, ArchiveUnpack):
            if not resolve_case_insensitive(root, action.archive).is_file():
                self.tally.skipped += 1
                return
            tools = self.archive_tools(action.origin, action.archive)
            unpack_game_archive(root, action, tools)
            self.tally.ran += 1
            return
        if isinstance(action, VolumeUnpack):
            self.unpack_volume(action)
            return
        if isinstance(action, TempVolumeUnpack):
            self._temp_bases.append(action.base)
            return
        if isinstance(action, BuildScriptRun):
            self.run_script(action)
            return
        if self._skip_segment:
            self.tally.skipped += 1
            return
        if isinstance(action, BatchCall):
            self.call_batch(action)
            return
        workdir = place_installer_inputs(root, action)
        if workdir is None:
            self.tally.skipped += 1
            return
        print(f"  {action.origin}: {action.chain.steps[0].tool}", flush=True)
        trash = root / TRASH_DIR / action.origin.replace(" ", "-")
        ChainRunner(self._context, workdir, trash).run(action.chain)
        self.tally.ran += 1

    def run_script(self, action: BuildScriptRun) -> None:
        """Run a ``build*.bat`` in the folder the install script names.

        Args:
            action: The script and its folder.

        Raises:
            UnfitError: When the pack has no such script or a chain fails.
        """
        scripts = self._replay.scripts
        batches = scripts.find(action.script) if scripts is not None else None
        if batches is None:
            raise UnfitError(f"{action.origin}: {action.script} is not in the pack")
        root = self._context.root
        workdir = contained(
            root, resolve_case_insensitive(root, action.workdir), action.workdir
        )
        print(f"  {action.origin}: {action.script} in {action.workdir or '.'}")
        for batch in batches:
            planned = plan_in_folder(workdir, batch, self.tally)
            execute_batch(
                self._context, batch, planned, self.tally, self._replay.workers
            )

    def unpack_volume(self, action: VolumeUnpack) -> None:
        """Unpack a volume again when its file was overwritten by another one.

        When the volume is not in the pack or the user skips it, the commands
        up to the next unpack are skipped: they would apply another volume's
        file.

        Args:
            action: The volume and its target folder.

        Raises:
            UnfitError: When the extractor fails.
        """
        if action.volume.lower() not in self._redo:
            return
        if action.volume.lower() in self._replay.skipped:
            self._skip_segment = True
            return
        pack_dir = self._replay.setup.parent
        volume = resolve_case_insensitive(pack_dir, action.volume)
        if not volume.is_file():
            print(f"  {action.origin}: {action.volume} is not in the pack, skipped")
            self._skip_segment = True
            return
        root = self._context.root
        target = contained(
            root, resolve_case_insensitive(root, action.target), action.target
        )
        tools = self.archive_tools(action.origin, volume.name)
        moved = unpack_one_archive(root, volume, target, tools)
        where = action.target or "."
        print(
            f"  {action.origin}: unpacked {volume.name} again into {where}, "
            f"{moved} file(s)"
        )
        self.tally.ran += 1

    def call_batch(self, action: BatchCall) -> None:
        r"""Run the lines of a ``{tmp}`` batch file in the folder the script names.

        ``{tmp}`` is a folder of the game, one per ``{tmp}`` volume unpack
        before this call; the batch file is looked for in each.

        Args:
            action: The call.

        Raises:
            UnfitError: When a line is not supported or fails.
        """
        root = self._context.root
        script = find_batch_script(root, self._temp_bases, action.script)
        if script is None:
            print(f"  {action.origin}: {action.script} is not unpacked, skipped")
            self.tally.skipped += 1
            return
        workdir = contained(
            root, resolve_case_insensitive(root, action.workdir), action.workdir
        )
        chains = [
            Chain(origin, (step,))
            for origin, step in batch_steps(script)
            if chain_has_work(workdir, Chain(origin, (step,)))
        ]
        if not chains:
            self.tally.skipped += 1
            return
        print(f"  {action.origin}: {action.script}, {len(chains)} command(s)")
        trash = root / TRASH_DIR / action.origin.replace(" ", "-")
        for chain in chains:
            ChainRunner(self._context, workdir, trash).run(chain)
        self.tally.ran += 1

    def archive_tools(self, origin: str, name: str) -> ArchiveTools:
        """Resolve the extractor once.

        Args:
            origin: The action that needs it, for the message.
            name: What it unpacks, for the message.

        Returns:
            What :func:`unpack_one_archive` needs.

        Raises:
            UnfitError: When no extractor was provided.
        """
        if self._archive_tools is None:
            if self._replay.extractor is None:
                raise UnfitError(f"{origin}: unpacking {name} needs fitgirl-extractor")
            self._archive_tools = ArchiveTools(
                Toolchain(self._context.wine, self._replay.extractor()),
                self._replay.setup,
                self._files.app,
            )
        return self._archive_tools


def replay_installer_commands(
    dest: Path,
    wine: Path,
    replay: InstallerReplay,
    actions: Sequence[InstallerAction],
) -> int:
    """Replay what the install script does in the game folder after unpacking.

    Args:
        dest: Unpacked folder.
        wine: Wine binary for the helpers.
        replay: The installer, the pack's scripts and the extractor.
        actions: The install script's actions, from
            :func:`read_installer_commands`.

    Returns:
        0 when there was nothing to do or everything ran, 1 on failure.

    Raises:
        UnfitError: When actions are pending and ``innoextract`` is missing.
    """
    setup = replay.setup
    if not has_pending_input(dest, actions, replay.scripts):
        print_tally(PostInstallTally(skipped=count_commands(actions)))
        return 0
    innoextract = shutil.which("innoextract")
    if innoextract is None:
        rerun = shlex.join(["unfit", "--finish", str(setup.parent), "-d", str(dest)])
        raise UnfitError(
            f"innoextract is missing; {setup.name} rebuilds files with helpers it "
            f"carries. Install innoextract, then run: {rerun}"
        )
    count = count_commands(actions)
    print(f"post-install: replaying {count} command(s) from {setup.name}")
    staging = dest / TOOL_STAGING_DIR
    trash_root = dest / TRASH_DIR
    try:
        files = installer_files(innoextract, setup)
        names = helper_programs(actions, files.tmp)
        tools = (
            unpack_installer_tools(innoextract, setup, staging, names)
            if names
            else None
        )
        context = post_install_context(
            dest, wine, windows_path(wine, dest), replay.scripts, tools
        )
        replayer = InstallerReplayer(context, replay, files, actions)
        for action in actions:
            replayer.run(action)
    except (UnfitError, OSError) as error:
        LOGGER.error("post-install: failed at %s", error)
        return 1
    finally:
        remove_tree(staging)
        remove_empty_folder(trash_root)
    print_tally(replayer.tally)
    return 0


def check_destination(pack_dir: Path, dest: Path, *, overwrite: bool) -> None:
    """Reject a destination inside the pack and a folder that already has files.

    Args:
        pack_dir: The repack folder.
        dest: Destination folder.
        overwrite: Allow a non-empty destination.

    Raises:
        UnfitError: When the destination is inside the pack, holds the pack,
            or is not empty.
    """
    check_separate(pack_dir, dest)
    confirm_overwrite(dest, overwrite=overwrite)


def check_separate(pack_dir: Path, dest: Path) -> None:
    """Make sure the pack and the game folder do not contain each other.

    A game folder that holds the pack would have the pack's own files
    searched, patched and cleaned up as if they were game files.

    Args:
        pack_dir: The repack folder.
        dest: Destination or unpacked folder.

    Raises:
        UnfitError: When one folder is inside the other.
    """
    if dest == pack_dir or pack_dir in dest.parents:
        raise UnfitError(f"destination is inside the pack: {dest}")
    if dest in pack_dir.parents:
        raise UnfitError(f"the pack is inside the destination: {pack_dir}")


def confirm_overwrite(dest: Path, *, overwrite: bool) -> None:
    """Refuse to unpack into a folder that already holds files.

    Args:
        dest: Destination folder.
        overwrite: Allow a non-empty destination.

    Raises:
        UnfitError: When the destination is not a folder, or has files and
            ``overwrite`` is False.
    """
    if not dest.exists():
        return
    if not dest.is_dir():
        raise UnfitError(f"destination is not a folder: {dest}")
    if not overwrite and any(dest.iterdir()):
        raise UnfitError(f"destination is not empty: {dest} (use --overwrite)")


def log_path_for(pack_dir: Path, suffix: str = "") -> Path:
    """Build a timestamped log file path for this run.

    Args:
        pack_dir: The repack folder.
        suffix: What to add to the name, for a second log of a run.

    Returns:
        A path under the state folder's ``logs``.
    """
    stamp = time.strftime("%Y%m%d-%H%M%S")
    name = derive_dest_name(pack_dir)[:40]
    return STATE_DIR / "logs" / f"{stamp}-{name}{suffix}.log"


def run_check(pack: PackFiles, bar: ProgressBar) -> int:
    """Verify the ``.bin`` volumes and report the result.

    Args:
        pack: The repack.
        bar: Progress renderer for hashing.

    Returns:
        0 when every required volume matched, 1 otherwise.
    """
    report = verify_bins(pack, bar)
    print(f"bins: {describe_report(report, optional_missing=True)}")
    return 1 if report.bad or required_missing(report) else 0


def print_dry_run(
    pack: PackFiles, tools: Toolchain, dest: Path, options: RunOptions
) -> None:
    """Describe what an extraction run would do, without doing it.

    Args:
        pack: The repack.
        tools: Wine and the extractor.
        dest: Destination folder.
        options: The run's settings; ``skip_md5`` and ``allow_partial`` matter.
    """
    source = extractor_dir(pack)
    exclude: tuple[str, ...] = ()
    if options.skip_md5:
        print(f"would not verify {len(pack.volumes)} volume(s): --skip-md5")
    elif pack.volumes_manifest is None:
        print(f"would not verify {len(pack.volumes)} volume(s): no checksums")
    else:
        manifest = read_md5_manifest(pack.volumes_manifest)
        present = {
            relative
            for relative in manifest
            if (found := find_ignoring_case(pack.pack_dir, relative)) is not None
            and found.is_file()
        }
        missing = sorted(set(manifest) - present)
        missing_required = [name for name in missing if not is_optional_volume(name)]
        print(
            f"would verify {len(pack.volumes)} volume(s) "
            f"against {pack.volumes_manifest}"
        )
        if missing:
            optional = [name for name in missing if is_optional_volume(name)]
            if optional:
                print(f"note: optional volume(s) not present: {', '.join(optional)}")
            if missing_required:
                if options.allow_partial:
                    exclude = tuple(missing_required)
                    print(
                        f"note: would skip missing required volume(s): "
                        f"{', '.join(missing_required)}"
                    )
                else:
                    print(
                        "note: required volume(s) missing: "
                        f"{', '.join(missing_required)} "
                        "(a real run would abort; rerun with --allow-partial "
                        "to skip them)"
                    )
    command = build_extract_command(
        tools,
        source,
        dest,
        ExtractFlags(
            skip_bin_check=True,
            skip_verify=True,
            exclude=(*exclude, *pack.optional.skipped),
        ),
    )
    if source != pack.pack_dir:
        print(f"would link the volumes as *{EXTRACTOR_VOLUME_SUFFIX} in {source}")
    print(f"would run: {shlex.join(command)}")
    usable = [volume for volume in pack.volumes if volume.name not in exclude]
    lead = read_lead_volumes(pack.setup, usable)
    if lead:
        print(f"note: a real run unpacks {', '.join(lead)} first, then the others")
    if dest.exists() and not dest.is_dir():
        print("note: destination is not a folder, a real run would fail")
    elif dest.is_dir() and any(dest.iterdir()) and not options.overwrite:
        print("note: destination is not empty, a real run needs --overwrite")


def run_list(
    pack: PackFiles, tools: Toolchain, log_path: Path, *, verbose: bool, echo: bool
) -> int:
    """Ask the extractor for the archive listing.

    Args:
        pack: The repack.
        tools: Wine and the extractor.
        log_path: Run log.
        verbose: Ask the extractor for per-file detail.
        echo: Show the listing.

    Returns:
        The extractor's exit code.
    """
    flags = ExtractFlags(list_only=True, verbose=verbose)
    with extractor_source(pack) as source:
        command = build_extract_command(tools, source, None, flags)
        return run_streaming(command, log_path, echo=echo)


# --- installer tools shipped in a volume --------------------------------------
#
# Some packs ship an external decompressor in a volume of its own, e.g. a
# small volume with tools\xtool.exe, and arc.ini runs it by that relative
# path. The real installer unpacks that volume into its temp folder first.
# fitgirl-extractor unpacks every volume into the game folder instead and runs
# unarc.dll from a temp folder it recreates per run, so the volume that needs
# the tool fails with "archive data corrupted (decompression fails)". Wine
# looks up relative program names in the folder of the running .exe first, so
# a copy of the extractor next to the tool folders can find them.

EXTRACTOR_ARC_INI = PurePosixPath(EXTRACTOR_WORK_DIR, "setup/tmp/arc.ini")
ARC_POLL_INTERVAL = 0.2
FAILED_VOLUME = re.compile(r"^WARNING: (\S.*?\.bin) failed\b", re.IGNORECASE)
UNPACK_COMMAND = re.compile(
    r'^\s*unpackcmd\s*=\s*("[^"]+"|\S+)', re.IGNORECASE | re.MULTILINE
)


class ArcIniCatcher:
    """Copy arc.ini out of the extractor's work folder while it exists.

    fitgirl-extractor deletes its work folder when it exits, and arc.ini is
    the only place that says which external tools the archives need. The
    extractor has written it before it starts the first volume, so that line
    is the surest moment; polling covers output that never says so.
    """

    def __init__(self, dest: Path) -> None:
        """Watch ``dest`` for the extractor's arc.ini."""
        self._path = dest / EXTRACTOR_ARC_INI
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._thread = threading.Thread(target=self._poll, daemon=True)
        self._previous: str | None = None
        self.text: str | None = None

    def on_line(self, line: str) -> None:
        """Keep arc.ini when the extractor starts unpacking a volume.

        Args:
            line: One line of extractor output.
        """
        if self.text is not None or not starts_volume(line):
            return
        with self._lock:
            if self.text is None:
                with contextlib.suppress(OSError):
                    self.text = (
                        self._path.read_text(encoding="utf-8", errors="replace") or None
                    )
        if self.text is not None:
            self._stop.set()

    def __enter__(self) -> ArcIniCatcher:
        """Start watching."""
        self._thread.start()
        return self

    def __exit__(self, *_exc: object) -> None:
        """Stop watching."""
        self._stop.set()
        self._thread.join(timeout=ARC_POLL_INTERVAL * 5)

    def _poll(self) -> None:
        while not self._stop.wait(ARC_POLL_INTERVAL):
            if self._grab():
                return

    def _grab(self) -> bool:
        """Keep the file once two reads in a row agree (it is fully written)."""
        with self._lock:
            if self.text is not None:
                return True
            try:
                text = self._path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                self._previous = None
                return False
            if text and text == self._previous:
                self.text = text
                return True
            self._previous = text
            return False


def collect_failed_volume(line: str, failed: list[str]) -> None:
    """Record volumes the extractor reports as failed.

    Args:
        line: One line of extractor output.
        failed: Receives each failed volume once.
    """
    match = FAILED_VOLUME.match(line.strip())
    if match and match.group(1) not in failed:
        failed.append(match.group(1))


def parse_arc_tool_dirs(text: str) -> set[str]:
    r"""Folders that arc.ini runs external tools from (``tools\xtool.exe``).

    Args:
        text: Content of ``arc.ini``.

    Returns:
        First path components of relative ``unpackcmd`` programs.
    """
    folders: set[str] = set()
    for match in UNPACK_COMMAND.finditer(text):
        program = PureWindowsPath(match.group(1).strip('"'))
        parts = program.parts
        if program.drive or program.root or len(parts) < 2 or ".." in parts:
            continue
        folders.add(parts[0])
    return folders


def parse_arc_tool_files(text: str) -> set[str]:
    r"""Programs that arc.ini runs by bare name (``rpf.exe``, ``xtool.exe``).

    A pack can ship such a program in a volume of its own, the same way it ships
    a tool folder. Whether one is a tool or just a Wine built-in is decided by
    :func:`find_tool_files`, which looks for the file in the unpacked folder.

    Args:
        text: Content of ``arc.ini``.

    Returns:
        Program names without a folder part, as written.
    """
    names: set[str] = set()
    for match in UNPACK_COMMAND.finditer(text):
        program = PureWindowsPath(match.group(1).strip('"'))
        if program.drive or program.root or len(program.parts) != 1:
            continue
        names.add(program.name)
    return names


def top_level_names(folder: Path) -> frozenset[str]:
    """Return the lowercase names of the entries directly in a folder.

    Args:
        folder: The folder; a missing one has no entries.

    Returns:
        The names, so entries that were there before unpacking are kept.
    """
    if not folder.is_dir():
        return frozenset()
    return frozenset(entry.name.lower() for entry in folder.iterdir())


def unowned_top_level(dest: Path, wanted: set[str], *, folders: bool) -> list[Path]:
    """Top-level entries named in ``wanted`` that do not belong to the game.

    An entry that ``_Redist/fitgirl.md5`` lists (or lists files in) belongs to
    the game.

    Args:
        dest: Unpacked folder.
        wanted: Lowercase names to look for.
        folders: Look for folders instead of files.

    Returns:
        Matching entries, sorted.
    """
    if not wanted or not dest.is_dir():
        return []
    manifest = destination_manifest(dest) or {}
    owned = {PurePosixPath(path).parts[0].lower() for path in manifest}
    return sorted(
        entry
        for entry in dest.iterdir()
        if (entry.is_dir() if folders else entry.is_file())
        and entry.name.lower() in wanted
        and entry.name.lower() not in owned
    )


def find_tool_files(dest: Path, names: set[str]) -> list[Path]:
    """Unpacked top-level files that arc.ini runs as tools.

    A name without an extension also matches ``name.exe``, the way Wine
    resolves it.

    Args:
        dest: Unpacked folder.
        names: Program names from :func:`parse_arc_tool_files`.

    Returns:
        Matching files, sorted; see :func:`unowned_top_level`.
    """
    wanted = {name.lower() for name in names}
    wanted |= {f"{name}.exe" for name in wanted if "." not in name}
    return unowned_top_level(dest, wanted, folders=False)


def find_tool_dirs(dest: Path, names: set[str]) -> list[Path]:
    """Unpacked top-level folders that arc.ini uses as tool folders.

    Args:
        dest: Unpacked folder.
        names: Folder names from :func:`parse_arc_tool_dirs`.

    Returns:
        Matching folders, sorted; see :func:`unowned_top_level`.
    """
    wanted = {name.lower() for name in names}
    return unowned_top_level(dest, wanted, folders=True)


def remove_tool_file(path: Path) -> bool:
    """Delete a tool file, logging instead of hiding a failure.

    Args:
        path: File to delete; a missing file counts as removed.

    Returns:
        True when the file is gone.
    """
    try:
        path.unlink(missing_ok=True)
    except OSError as error:
        LOGGER.warning("could not remove %s: %s", path, error)
        return False
    return True


def remove_tool_dirs(
    dest: Path,
    tool_dirs: Sequence[Path],
    tool_files: Sequence[Path] = (),
    keep: frozenset[str] = frozenset(),
) -> None:
    """Delete installer tool folders and files from the game folder.

    Only done when ``_Redist/fitgirl.md5`` exists, since that is what shows
    they are not part of the game, and never for entries that were in the
    folder before this run.

    Args:
        dest: Unpacked folder.
        tool_dirs: Folders from :func:`find_tool_dirs`.
        tool_files: Files from :func:`find_tool_files`.
        keep: Lowercase names of top-level entries that predate this run.
    """
    tool_dirs = [folder for folder in tool_dirs if folder.name.lower() not in keep]
    tool_files = [path for path in tool_files if path.name.lower() not in keep]
    if not (tool_dirs or tool_files) or destination_manifest(dest) is None:
        return
    removed = [f"{folder.name}\\" for folder in tool_dirs if remove_tree(folder)]
    removed += [path.name for path in tool_files if remove_tool_file(path)]
    if removed:
        print(f"removed installer tools {', '.join(removed)} from the game folder")


# --- memory --------------------------------------------------------------------
#
# The decompressors behind CLS.ini take as many threads as fit into
# ``MaxMemoryUsage``, which packs set to 75% of the RAM, for each of them. The
# other programs in the chain (xtool, srep) come on top. The installer has an
# option for PCs with little memory ("Limit installer to 4 GB of RAM usage"),
# which writes lower values into CLS.ini and arc.ini:
#
#     '{tmp}\\CLS.ini' '1024m' 'MaxMemoryUsage' 'magic2'
#     '{tmp}\\arc.ini' 'xtool.exe decode -t4 ...' 'unpackcmd' 'External ...:xt3dd'
#
# Under LOW_MEMORY unfit writes the same values. Above it, only the
# decompressors are limited, to a share that leaves room for the others. Where
# systemd is available a cgroup holds everything together to the whole limit.

DEFAULT_MAX_MEMORY = "75%"
LOWEST_PRIORITY = 19
MINIMUM_MAX_MEMORY = 1024**3
MEMORY_AMOUNT = re.compile(r"(\d+(?:\.\d+)?)\s*(?:(%)|([KMGT])(?:i?B)?)", re.IGNORECASE)
MEMORY_UNITS = {"K": 1024, "M": 1024**2, "G": 1024**3, "T": 1024**4}
LOW_MEMORY = 16 * 1024**3
DECOMPRESSOR_SHARE = 1 / 3
CLS_INI = "CLS.ini"
ARC_INI = "arc.ini"
INSTALLER_INI = re.compile(r"^\{tmp\}\\((?:CLS|arc)\.ini)$", re.IGNORECASE)
LOW_MEMORY_KEYS = frozenset({"memory", "maxmemoryusage", "unpackcmd"})
# The installer's option misses some xtool lines that use every CPU thread.
XTOOL_THREADS = re.compile(
    rb"^(unpackcmd[ \t]*=[ \t]*\S*xtool\.exe[ \t]+decode[ \t]+-t)100p(?=\s)",
    re.MULTILINE | re.IGNORECASE,
)
LOW_MEMORY_THREADS = b"4"
CLS_MEMORY = re.compile(
    rb"^(MaxMemoryUsage[ \t]*=[ \t]*)(\d+)(%|[kmg])(?:-(\d+)m)?",
    re.MULTILINE | re.IGNORECASE,
)


def total_memory() -> int | None:
    """Return the size of the RAM in bytes, or None when the system hides it."""
    try:
        pages, page_size = os.sysconf("SC_PHYS_PAGES"), os.sysconf("SC_PAGE_SIZE")
    except (AttributeError, OSError, ValueError):
        return None
    return pages * page_size if pages > 0 and page_size > 0 else None


def parse_max_memory(value: str) -> int:
    """Read a ``--max-memory`` value.

    Args:
        value: A share of the RAM such as ``75%``, or an amount such as ``8G``.

    Returns:
        The limit in bytes.

    Raises:
        argparse.ArgumentTypeError: When the value is neither, is over 100%, or
            comes to less than 1 GiB.
    """
    match = MEMORY_AMOUNT.fullmatch(value.strip())
    if match is None:
        raise argparse.ArgumentTypeError(
            f"{value!r} is neither a percentage like 75% nor an amount like 8G"
        )
    number = float(match[1])
    if match[2]:
        memory = total_memory()
        if number > 100:
            raise argparse.ArgumentTypeError(f"{value} is more than all memory")
        if memory is None:
            raise argparse.ArgumentTypeError(
                "cannot tell how much memory there is; give an amount like 8G"
            )
        limit = int(memory * number / 100)
    else:
        limit = int(number * MEMORY_UNITS[match[3].upper()])
    if limit < MINIMUM_MAX_MEMORY:
        raise argparse.ArgumentTypeError(f"{value} is less than 1 GiB")
    return limit


def default_max_memory() -> int | None:
    """Return the limit without ``--max-memory``.

    Returns:
        Three quarters of the RAM in bytes, or None when its size is unknown or
        so small that the limit would be under 1 GiB.
    """
    try:
        return parse_max_memory(DEFAULT_MAX_MEMORY)
    except argparse.ArgumentTypeError:
        return None


def cls_memory(match: re.Match[bytes]) -> int | None:
    """Read a ``MaxMemoryUsage`` such as ``75%-10m`` or ``512m``.

    Args:
        match: A match of ``CLS_MEMORY``.

    Returns:
        The bytes it stands for, or None when the size of the RAM is unknown.
    """
    number, unit = int(match[2]), match[3].decode().upper()
    if unit == "%":
        memory = total_memory()
        if memory is None:
            return None
        amount = memory * number // 100
    else:
        amount = number * MEMORY_UNITS[unit]
    return amount - int(match[4] or 0) * MEMORY_UNITS["M"]


def limit_decompressors(data: bytes, share: int) -> bytes:
    """Lower what the decompressors behind CLS.ini may use.

    A pack that already sets less keeps its own setting.

    Args:
        data: Content of ``CLS.ini``.
        share: The most one decompressor may use in bytes.

    Returns:
        The new content.
    """

    def lower(match: re.Match[bytes]) -> bytes:
        current = cls_memory(match)
        if current is not None and current <= share:
            return match[0]
        return match[1] + f"{share // MEMORY_UNITS['M']}m".encode()

    return CLS_MEMORY.sub(lower, data)


@dataclasses.dataclass(frozen=True)
class IniSetting:
    """A value the install script writes into one of the extractor's .ini files."""

    file: str
    section: str
    key: str
    value: str


def parse_low_memory_settings(literals: Sequence[str]) -> list[IniSetting]:
    r"""Find what the installer's option for little memory writes.

    Args:
        literals: String literals from :func:`installer_literals`.

    Returns:
        The settings in program order; empty when the installer has no such
        option.
    """
    settings: list[IniSetting] = []
    for index in range(len(literals) - 3):
        file = INSTALLER_INI.match(literals[index])
        if file is None:
            continue
        value, key, section = literals[index + 1 : index + 4]
        if key.lower() in LOW_MEMORY_KEYS and "{" not in value:
            settings.append(IniSetting(file[1], section, key, value))
    return settings


def read_low_memory_settings(setup: Path) -> tuple[IniSetting, ...]:
    """Read the settings of the installer's option for little memory.

    Args:
        setup: The pack's installer.

    Returns:
        The settings; none when the setup header cannot be read (logged).
    """
    try:
        stat = setup.stat()
        literals = setup_literals(setup, stat.st_mtime_ns, stat.st_size)
    except (UnfitError, OSError) as error:
        LOGGER.debug("install script not read for memory settings: %s", error)
        return ()
    return tuple(parse_low_memory_settings(literals))


def lower_command(command: str, lower: str) -> str:
    r"""Take over the options of a command for little memory, not its program.

    The installer's option writes ``xtool.exe ...`` also where the pack runs
    its own ``tools\\xtool.exe``, which can be another version.

    Args:
        command: The command in ``arc.ini``.
        lower: The one the installer's option writes.

    Returns:
        ``lower`` with the program of ``command``; ``command`` itself when
        the two run different programs.
    """
    program, _, _ = command.partition(" ")
    replacement, _, options = lower.partition(" ")
    if (
        PureWindowsPath(program).name.lower()
        != PureWindowsPath(replacement).name.lower()
    ):
        return command
    return f"{program} {options}"


def set_ini_value(data: bytes, setting: IniSetting) -> bytes:
    """Write one value the way Windows does, keeping everything else.

    Args:
        data: Content of the .ini file.
        setting: What to write. A section that is not there is left out, and
            so is a command that is not there; see :func:`lower_command`.

    Returns:
        The new content.
    """
    lines = data.splitlines(keepends=True)
    header = f"[{setting.section}]".lower().encode()
    key = setting.key.lower().encode()
    is_command = setting.key.lower() == "unpackcmd"
    start = next(
        (index for index, line in enumerate(lines) if line.strip().lower() == header),
        None,
    )
    if start is None:
        return data
    ending = b"\r\n" if lines[start].endswith(b"\r\n") else b"\n"
    for index in range(start + 1, len(lines)):
        name, _, current = lines[index].partition(b"=")
        if name.lstrip().startswith(b"["):
            break
        if name.strip().lower() == key:
            value = setting.value
            if is_command:
                command = current.strip().decode("utf-8", "surrogateescape")
                value = lower_command(command, value)
            written = f"{setting.key}={value}".encode("utf-8", "surrogateescape")
            lines[index] = written + ending
            return b"".join(lines)
    if not is_command:
        lines[start] = lines[start].rstrip(b"\r\n") + ending
        lines.insert(start + 1, f"{setting.key}={setting.value}".encode() + ending)
    return b"".join(lines)


def uses_low_memory(max_memory: int, settings: Sequence[IniSetting]) -> bool:
    """Tell whether a run uses the installer's settings for little memory.

    Args:
        max_memory: The limit for the whole run in bytes.
        settings: From :func:`read_low_memory_settings`.

    Returns:
        True for a low limit in a pack that has such settings.
    """
    return bool(settings) and max_memory < LOW_MEMORY


def limit_tools(
    tools: Path, max_memory: int, settings: Sequence[IniSetting] = ()
) -> None:
    """Make the installer's tools fit into the memory limit.

    Args:
        tools: The extractor's prepared tools folder.
        max_memory: The limit for the whole run in bytes.
        settings: From :func:`read_low_memory_settings`.

    Raises:
        UnfitError: When a setting names a file outside the tools folder.
        OSError: When a file cannot be read or replaced.
    """
    low = uses_low_memory(max_memory, settings)
    for name in (CLS_INI, ARC_INI):
        path = resolve_case_insensitive(tools, name)
        if not path.is_file():
            continue
        data = limited = path.read_bytes()
        if low:
            for setting in settings:
                if setting.file.lower() == name.lower():
                    limited = set_ini_value(limited, setting)
            if name == ARC_INI:
                limited = XTOOL_THREADS.sub(rb"\g<1>" + LOW_MEMORY_THREADS, limited)
        if name == CLS_INI:
            share = int(max_memory * DECOMPRESSOR_SHARE)
            limited = limit_decompressors(limited, share)
        if limited != data:
            replace_file(path, limited)


class MemoryLimiter:
    """Limit the memory of the programs in the running extractor's tools folder."""

    def __init__(
        self,
        dest: Path,
        max_memory: int | None,
        settings: Sequence[IniSetting] = (),
    ) -> None:
        """Prepare to limit a run into ``dest``; None leaves everything alone."""
        self._tools = dest / EXTRACTOR_TOOLS
        self._max_memory = max_memory
        self._settings = settings
        self._moment = SetupMoment()

    def on_line(self, line: str) -> None:
        """Write the limit once the extractor has written its .ini files.

        Args:
            line: One line of extractor output.
        """
        if self._max_memory is None or not self._moment.reached(line):
            return
        try:
            limit_tools(self._tools, self._max_memory, self._settings)
        except (UnfitError, OSError) as error:
            LOGGER.warning(
                "cannot limit the memory of the installer's tools: %s", error
            )


@dataclasses.dataclass(frozen=True)
class ExtractSession:
    """Everything one extraction run needs once the unpacked size is known.

    ``source`` is the folder handed to the extractor (see
    :func:`extractor_source`); ``keep`` names the entries that were in the
    destination before unpacking, which cleanup never removes; ``lead`` names
    the volumes that go first, see :func:`read_lead_volumes`, and ``low_memory``
    holds the installer's settings for little memory.
    """

    source: Path
    tools: Toolchain
    options: RunOptions
    progress: ProgressTarget
    exclude: tuple[str, ...] = ()
    thread_fills: tuple[ThreadFill, ...] = ()
    keep: frozenset[str] = frozenset()
    lead: tuple[str, ...] = ()
    low_memory: tuple[IniSetting, ...] = ()

    def unpack(
        self,
        extractor: Path,
        only: tuple[str, ...],
        failed: list[str],
        observer: Callable[[str], None] | None = None,
    ) -> int:
        """Run the extractor on the selected volumes (all when ``only`` is empty).

        Args:
            extractor: The ``fitgirl-extractor.exe`` to run.
            only: Volumes to unpack.
            failed: Receives the volumes the extractor reports as failed.
            observer: Also called with every output line.

        Returns:
            The extractor's exit code.
        """

        limiter = MemoryLimiter(
            self.options.dest, self.options.max_memory, self.low_memory
        )

        def on_line(line: str) -> None:
            limiter.on_line(line)
            collect_failed_volume(line, failed)
            if observer is not None:
                observer(line)

        flags = ExtractFlags(
            skip_bin_check=True,
            skip_verify=True,
            verbose=self.options.verbose,
            only=only,
            exclude=self.exclude,
        )
        tools = dataclasses.replace(self.tools, extractor=extractor)
        command = build_extract_command(tools, self.source, self.options.dest, flags)
        return run_streaming(
            command,
            self.options.log_path,
            progress=self.progress,
            echo=self.options.echo,
            on_line=on_line,
        )


@dataclasses.dataclass(frozen=True)
class VolumeTools:
    """Tools that a volume put into the game folder and that arc.ini runs."""

    folders: tuple[Path, ...] = ()
    files: tuple[Path, ...] = ()

    def __bool__(self) -> bool:
        """Tell whether there are any."""
        return bool(self.folders or self.files)

    def __str__(self) -> str:
        r"""Name them for a message, for example ``tools\, rpf.exe``."""
        return ", ".join(
            [f"{folder.name}\\" for folder in self.folders]
            + [path.name for path in self.files]
        )


def find_volume_tools(dest: Path, arc_ini: str | None) -> VolumeTools:
    """Find the unpacked tools that arc.ini runs.

    Args:
        dest: Unpacked folder.
        arc_ini: Content of ``arc.ini``, or None when it was not seen.

    Returns:
        The tools; empty when there are none.
    """
    if not arc_ini:
        return VolumeTools()
    return VolumeTools(
        tuple(find_tool_dirs(dest, parse_arc_tool_dirs(arc_ini))),
        tuple(find_tool_files(dest, parse_arc_tool_files(arc_ini))),
    )


@contextlib.contextmanager
def staged_extractor(session: ExtractSession, tools: VolumeTools) -> Iterator[Path]:
    """Provide a copy of the extractor with the tools next to it.

    Wine looks for a relative program name in the running exe's folder first.

    Args:
        session: The extraction run.
        tools: The tools to put there.

    Yields:
        The extractor to run; its folder is removed afterwards.

    Raises:
        UnfitError: When the staging folder cannot be cleared.
    """
    staging = session.options.dest / TOOL_STAGING_DIR
    if not remove_tree(staging):
        raise UnfitError(f"cannot clear {staging}")
    staging.mkdir()
    try:
        extractor = staging / session.tools.extractor.name
        shutil.copy2(session.tools.extractor, extractor)
        for folder in tools.folders:
            shutil.copytree(folder, staging / folder.name)
        for path in tools.files:
            shutil.copy2(path, staging / path.name)
        yield extractor
    finally:
        remove_tree(staging)


def retry_with_tools(
    session: ExtractSession, failed: Sequence[str], tools: VolumeTools
) -> list[str]:
    """Unpack failed volumes again, with the tools next to the extractor.

    Args:
        session: The extraction run.
        failed: Volumes that failed the first time.
        tools: Unpacked tools that arc.ini runs, if any.

    Returns:
        The volumes that failed again.

    Raises:
        UnfitError: When the staging folder cannot be prepared.
    """
    with_tools = f" with the installer tools {tools}" if tools else ""
    still_failed: list[str] = []
    with staged_extractor(session, tools) as extractor:
        for volume in failed:
            print(f"first attempt failed, retrying {volume}{with_tools}")
            again: list[str] = []
            code = session.unpack(extractor, (volume,), again)
            if code != 0 or again:
                LOGGER.error(
                    "retry for %s: extractor exit code %s, reported failures: %s",
                    volume,
                    code,
                    ", ".join(again) or "none",
                )
                still_failed.append(volume)
            else:
                print(f"{volume}: retry succeeded")
    return still_failed


# --- thread counts the installer writes into arc.ini -------------------------
#
# Before unpacking, some install scripts run ``{tmp}\fnr.exe arc.ini fgrplc -1``,
# which replaces every ``fgrplc`` in arc.ini with the number of CPU threads
# plus -1 (``bzip3.exe -dc -j fgrplc``). fitgirl-extractor only fills in
# ``{app}``, ``{tmp}`` and ``{src}``, so a volume whose decompressor reads such
# an option fails with "archive data corrupted".
#
# The extractor writes its .ini files before it logs the first line after
# "Unpacking installer files", never changes them later, and starts a new
# process per volume that reads arc.ini. So unfit fills in the counts at that
# line, before the first volume starts. Nothing makes the extractor wait for
# that, so failed volumes are still retried: the extractor deletes its tools
# folder when it exits, but unfit copies it once the first volume starts, and
# unpacks the failed volumes with the extractor's worker mode, which runs
# unarc.dll on one archive with a given tools folder and arc.ini.

THREAD_FILL_TOOL = "{tmp}\\fnr.exe"
THREAD_FILL_ARGS = re.compile(r"^\s*([^\s\\/:]+)\s+(\w+)\s+([-+]?\d+)\s*$")
EXTRACTOR_TOOLS = PurePosixPath(EXTRACTOR_WORK_DIR, "setup/tmp")
EXTRACTOR_TEMP = PurePosixPath(EXTRACTOR_WORK_DIR, "tmp")
EXTRACTOR_LOG_PREFIX = "==> "
EXTRACTOR_SETUP_START = "==> Unpacking installer files from "
# The extractor announces each volume, but also the installer files it
# unpacks first, before its tools folder exists.
EXTRACTOR_VOLUME_START = re.compile(r"==> Unpacking (\S.*\.bin)\s*$", re.IGNORECASE)
WORKER_RESULT = re.compile(r"^RESULT (-?\d+)$")


@dataclasses.dataclass(frozen=True)
class ThreadFill:
    r"""``{tmp}\fnr.exe FILE TOKEN OFFSET``: TOKEN becomes CPU threads + OFFSET."""

    file: str
    token: str
    offset: int

    @property
    def value(self) -> str:
        """The text the installer writes for the token, at least 1."""
        return str(max(1, (os.cpu_count() or 1) + self.offset))


def parse_thread_fills(literals: Sequence[str]) -> list[ThreadFill]:
    r"""Find ``{tmp}\fnr.exe`` calls that fill thread counts into ``{tmp}`` files.

    Args:
        literals: String literals from :func:`installer_literals`.

    Returns:
        The fills in program order; calls of any other shape are ignored.
    """
    fills: list[ThreadFill] = []
    for index in range(2, len(literals) - 2):
        if literals[index].lower() != THREAD_FILL_TOOL:
            continue
        folder, switch, _tool, arguments, runner = literals[index - 2 : index + 3]
        match = THREAD_FILL_ARGS.match(arguments)
        in_tmp = folder.lower() == "{tmp}\\" and runner.lower() == "{cmd}"
        if match is None or match[1] in {".", ".."}:
            continue
        if in_tmp and switch.strip().lower() == "/c":
            fills.append(ThreadFill(match[1], match[2], int(match[3])))
    return fills


def read_thread_fills(setup: Path) -> tuple[ThreadFill, ...]:
    """Read the thread-count fills of an install script.

    Args:
        setup: The pack's installer.

    Returns:
        The fills; none when the setup header cannot be read (logged).
    """
    try:
        stat = setup.stat()
        literals = setup_literals(setup, stat.st_mtime_ns, stat.st_size)
    except (UnfitError, OSError) as error:
        LOGGER.debug("install script not read for arc.ini fills: %s", error)
        return ()
    return tuple(parse_thread_fills(literals))


def pending_fills(tools: Path, fills: Sequence[ThreadFill]) -> list[ThreadFill]:
    """Return the fills whose token is still in their file.

    Args:
        tools: A copy of the extractor's prepared tools folder.
        fills: Fills from the install script.

    Returns:
        The fills that would change something.
    """
    pending: list[ThreadFill] = []
    for fill in fills:
        path = resolve_case_insensitive(tools, fill.file)
        if path.is_file() and fill.token.encode() in path.read_bytes():
            pending.append(fill)
    return pending


def replace_file(path: Path, data: bytes) -> None:
    """Replace a file in one step.

    A program that opens it meanwhile reads either the old or the new content,
    never a part.

    Args:
        path: The file.
        data: Its new content.
    """
    partial = path.with_name(f"{path.name}.unfit")
    partial.write_bytes(data)
    partial.replace(path)


def apply_thread_fills(tools: Path, fills: Sequence[ThreadFill]) -> None:
    """Write the thread counts into the files, as ``fnr.exe`` does.

    Args:
        tools: The tools folder to change.
        fills: Fills from :func:`pending_fills`.
    """
    for fill in fills:
        path = resolve_case_insensitive(tools, fill.file)
        data = path.read_bytes().replace(fill.token.encode(), fill.value.encode())
        replace_file(path, data)


def describe_fills(fills: Sequence[ThreadFill]) -> str:
    """Name the tokens and their files for a message.

    Args:
        fills: The fills to name.

    Returns:
        For example ``fgrplc in arc.ini``.
    """
    return ", ".join(f"{fill.token} in {fill.file}" for fill in fills)


def starts_volume(line: str) -> bool:
    """Tell whether an extractor line announces that a volume starts.

    Args:
        line: One line of extractor output.

    Returns:
        True for ``==> Unpacking NAME.bin``, False for every other line,
        including ``==> Unpacking installer files from setup.exe``.
    """
    return EXTRACTOR_VOLUME_START.match(line.strip()) is not None


class SetupMoment:
    """Spot the moment the extractor is done writing its .ini files."""

    def __init__(self) -> None:
        """Wait for the installer files to be unpacked."""
        self._started = False
        self._passed = False

    def reached(self, line: str) -> bool:
        """Tell whether this line is the first one after the files were written.

        Args:
            line: One line of extractor output.

        Returns:
            True once per extractor run.
        """
        if self._passed or not line.startswith(EXTRACTOR_LOG_PREFIX):
            return False
        if line.startswith(EXTRACTOR_SETUP_START):
            self._started = True
            return False
        self._passed = self._started
        return self._passed


class ThreadFiller:
    """Fill thread counts into the running extractor's tools folder.

    ``filled`` holds the fills that were written.
    """

    def __init__(
        self, dest: Path, fills: Sequence[ThreadFill], bar: ProgressBar
    ) -> None:
        """Prepare to write ``fills`` below ``dest``, clearing ``bar`` to report."""
        self._tools = dest / EXTRACTOR_TOOLS
        self._fills = fills
        self._bar = bar
        self._moment = SetupMoment()
        self.filled: tuple[ThreadFill, ...] = ()

    def on_line(self, line: str) -> None:
        """Fill in the counts once the extractor has written its .ini files.

        Args:
            line: One line of extractor output.
        """
        if not self._fills or not self._moment.reached(line):
            return
        try:
            pending = pending_fills(self._tools, self._fills)
            apply_thread_fills(self._tools, pending)
        except (UnfitError, OSError) as error:
            LOGGER.warning("cannot fill in thread counts before unpacking: %s", error)
            return
        self.filled = tuple(pending)
        if pending:
            self._bar.clear()
            print(f"filled in {describe_fills(pending)}, as the installer does")


class PreparedToolsCatcher:
    """Copy the extractor's prepared tools folder when the first volume starts.

    By then the extractor has filled the placeholders it knows and patched
    the CLS helpers; it deletes the folder when it exits.
    """

    def __init__(self, dest: Path, target: Path) -> None:
        """Watch the extractor writing into ``dest``; copy to ``target``."""
        self._source = dest / EXTRACTOR_TOOLS
        self._target = target
        self._tried = False
        self.caught = False

    def on_line(self, line: str) -> None:
        """Copy the folder when the extractor starts its first volume, once.

        Args:
            line: One line of extractor output.
        """
        if self._tried or not starts_volume(line):
            return
        self._tried = True
        try:
            shutil.copytree(self._source, self._target)
        except OSError as error:
            LOGGER.warning("cannot keep the installer tools for a retry: %s", error)
            return
        self.caught = True


@dataclasses.dataclass
class WorkerReport:
    """What the extractor's worker reported for one archive."""

    files: int = 0
    result: int | None = None
    errors: list[str] = dataclasses.field(default_factory=list)

    def read(self, line: str) -> None:
        """Take one line of worker output.

        Args:
            line: ``FILE SIZE NAME``, ``ERROR TEXT``, ``RESULT CODE`` or other.
        """
        text = line.strip()
        result = WORKER_RESULT.match(text)
        if result is not None:
            self.result = int(result.group(1))
        elif text.startswith("FILE "):
            self.files += 1
        elif text.startswith("ERROR "):
            self.errors.append(text.removeprefix("ERROR "))


@dataclasses.dataclass(frozen=True)
class FilledTools:
    """A copy of the extractor's tools and what to fill into it."""

    held: Path
    fills: tuple[ThreadFill, ...]
    unpacked: VolumeTools = VolumeTools()


def retry_with_filled_tools(
    session: ExtractSession, failed: Sequence[str], tools: FilledTools
) -> list[str]:
    """Unpack failed volumes again with the thread counts filled in.

    The tools go back where the extractor had them, so the paths it filled
    into the ``.ini`` files stay valid; tool folders and programs from other
    volumes go next to them, where unarc.dll looks for relative programs.

    Args:
        session: The extraction run.
        failed: Volumes that failed the first time.
        tools: The kept tools folder, the fills, and any unpacked tools.

    Returns:
        The volumes that failed again.

    Raises:
        UnfitError: When the work folder cannot be prepared.
    """
    dest = session.options.dest
    work = dest / EXTRACTOR_WORK_DIR
    folder = dest / EXTRACTOR_TOOLS
    if not remove_tree(work):
        raise UnfitError(f"cannot clear {work} for the retry")
    pending = pending_fills(tools.held, tools.fills)
    filled = f" with {describe_fills(pending)} filled in" if pending else ""
    still_failed: list[str] = []
    try:
        shutil.copytree(tools.held, folder)
        (dest / EXTRACTOR_TEMP).mkdir(parents=True)
        apply_thread_fills(folder, tools.fills)
        for tool_dir in tools.unpacked.folders:
            shutil.copytree(tool_dir, folder / tool_dir.name, dirs_exist_ok=True)
        for tool_file in tools.unpacked.files:
            shutil.copy2(tool_file, folder / tool_file.name)
        for volume in failed:
            print(f"first attempt failed, retrying {volume}{filled}")
            if run_worker(session, volume, folder):
                print(f"{volume}: retry succeeded")
            else:
                still_failed.append(volume)
    finally:
        remove_tree(work)
    return still_failed


def run_worker(session: ExtractSession, volume: str, tools: Path) -> bool:
    """Unpack one volume with the extractor's worker mode.

    Args:
        session: The extraction run.
        volume: The volume's file name.
        tools: The prepared tools folder, holding ``arc.ini``.

    Returns:
        True when the worker reported success.
    """
    dest = session.options.dest
    wine = session.tools.wine

    def windows(path: Path) -> str:
        return windows_path(wine, path)

    arc_ini = resolve_case_insensitive(tools, "arc.ini")
    command = [
        str(wine),
        str(session.tools.extractor),
        "--worker",
        windows(tools),
        "x",
        windows(session.source / volume),
        "-o+",
        f"-dp{windows(dest)}",
        f"-w{windows(dest / EXTRACTOR_TEMP)}",
        f"-cfg{windows(arc_ini)}",
    ]
    report = WorkerReport()
    code = run_streaming(
        command,
        session.options.log_path,
        progress=session.progress,
        echo=False,
        on_line=report.read,
    )
    if code == 0 and report.result == 0:
        print(f"==> {volume}: {report.files} files")
        return True
    LOGGER.error(
        "retry for %s: worker exit code %s, result %s: %s",
        volume,
        code,
        report.result,
        "; ".join(report.errors) or "no error reported",
    )
    return False


def check_volumes_present(pack: PackFiles) -> None:
    """Check that no required volume is missing, before anything is hashed.

    Args:
        pack: The repack; one without a checksum list passes.

    Raises:
        UnfitError: When a required volume is missing.
    """
    if pack.volumes_manifest is None:
        return
    missing = missing_volumes(pack.pack_dir, pack.volumes_manifest)
    if missing:
        error = incomplete_pack(pack.pack_dir, missing)
        raise UnfitError(f"{error} (or rerun with --allow-partial to skip them)")


def check_volumes(
    pack: PackFiles, bar: ProgressBar, *, allow_partial: bool = False
) -> tuple[str, ...]:
    """Verify the volumes and select those safe to unpack.

    Missing optional volumes are ignored. Missing required volumes abort by
    default, before anything is hashed, and damaged ones afterwards. With
    ``allow_partial`` they are excluded from extraction and the final check
    reports the files that came from them.

    Args:
        pack: The repack.
        bar: Progress renderer for hashing.
        allow_partial: Skip damaged or missing required volumes instead of aborting.

    Returns:
        Volume names to pass to the extractor as ``--exclude``.

    Raises:
        UnfitError: When no volume is usable, or a required volume is unusable
            and partial extraction was not requested.
    """
    if pack.volumes_manifest is None:
        print(
            "volumes: no checksums in this pack; only FreeArc's own checks "
            "while unpacking"
        )
        return ()
    if not allow_partial:
        check_volumes_present(pack)
    report = verify_bins(pack, bar)
    print(f"bins: {describe_report(report, optional_missing=True)}")
    if not report.ok:
        raise UnfitError("no usable volumes: all volumes are missing or damaged")
    bad = [entry.path for entry in report.bad]
    missing_optional = [
        relative for relative in report.missing if is_optional_volume(relative)
    ]
    if bad and not allow_partial:
        raise UnfitError(
            "volume checksum mismatch - delete and re-download those files "
            "(or rerun with --allow-partial to skip them)"
        )
    exclude = unusable_volumes(report)
    if missing_optional:
        print(f"optional volume(s) not present: {', '.join(sorted(missing_optional))}")
    if exclude:
        print(f"skipping {len(exclude)} unusable volume(s): {', '.join(exclude)}")
        print("files from skipped volumes will be reported by final verification")
    return tuple(exclude)


def measure_unpacked_size(
    source: Path, tools: Toolchain, log_path: Path, *, exclude: Sequence[str] = ()
) -> int:
    """Ask the extractor how many bytes the volumes unpack to.

    Args:
        source: Folder handed to the extractor.
        tools: Wine and the extractor.
        log_path: Run log.
        exclude: Volumes to ignore, the same ones the real unpack skips.

    Returns:
        The unpacked size in bytes.

    Raises:
        UnfitError: When the listing fails or reports nothing.
    """
    listing: list[str] = []
    command = build_extract_command(
        tools, source, None, ExtractFlags(list_only=True, exclude=tuple(exclude))
    )
    code = run_streaming(command, log_path, echo=False, on_line=listing.append)
    total = parse_unpacked_bytes("".join(listing))
    if code != 0 or total <= 0:
        raise UnfitError(
            "cannot read the archive listing; run `unfit --list` to see why"
        )
    return total


def ensure_free_space(dest: Path, total: int) -> None:
    """Create the destination and check it can hold the unpacked volumes.

    Args:
        dest: Destination folder.
        total: Unpacked size in bytes.

    Raises:
        UnfitError: When the disk is too full.
    """
    dest.mkdir(parents=True, exist_ok=True)
    free = shutil.disk_usage(dest).free
    needed = total + SPACE_MARGIN
    if free < needed:
        raise UnfitError(
            f"not enough space on {dest}: "
            f"need {needed / 1024**3:.1f} GiB, have {free / 1024**3:.1f} GiB"
        )


def retry_failed_volumes(
    session: ExtractSession, failed: Sequence[str], tools: FilledTools
) -> list[str]:
    """Retry failed volumes the way that fits what was left behind.

    Args:
        session: The extraction run.
        failed: Volumes that failed the first time.
        tools: Kept tools, pending thread-count fills and unpacked tools.

    Returns:
        The volumes that failed again; all of them when the retry cannot
        even be prepared.
    """
    try:
        if tools.fills:
            return retry_with_filled_tools(session, failed, tools)
        return retry_with_tools(session, failed, tools.unpacked)
    except (UnfitError, OSError) as error:
        LOGGER.error("retry of %s failed: %s", ", ".join(failed), error)
        return list(failed)


@dataclasses.dataclass(frozen=True)
class UnpackResult:
    """How unpacking the volumes went.

    ``failed`` names the volumes that did not unpack, ``retried`` those that
    unpacked on the second attempt. ``code`` can be non-zero without a failed
    volume, when the extractor itself stopped with an error.
    """

    code: int
    failed: tuple[str, ...] = ()
    retried: tuple[str, ...] = ()


class VolumeRuns:
    """The extractor runs of one unpack, and what was learnt from their output.

    ``failed`` holds the volumes that did not unpack and ``filled`` the thread
    counts that were written into arc.ini.
    """

    def __init__(self, session: ExtractSession, held: Path) -> None:
        """Prepare to unpack; ``held`` receives a copy of the installer's tools."""
        self._session = session
        self._catcher = ArcIniCatcher(session.options.dest)
        self._tools_catcher = PreparedToolsCatcher(session.options.dest, held)
        self.failed: list[str] = []
        self.filled: list[ThreadFill] = []

    @property
    def tools_kept(self) -> bool:
        """Whether the installer's tools were copied for a retry."""
        return self._tools_catcher.caught

    def volume_tools(self) -> VolumeTools:
        """Find the tools that arc.ini runs among the unpacked files."""
        return find_volume_tools(self._session.options.dest, self._catcher.text)

    def unpack_all(self) -> int:
        """Unpack every volume, the installer's own tool volumes first.

        Returns:
            0, or the exit code of an extractor run that failed.
        """
        session, lead = self._session, self._session.lead
        extractor = session.tools.extractor
        with self._catcher:
            if not lead:
                return self._run(session, extractor)
            print(f"unpacking {', '.join(lead)} first, as the installer does")
            code = self._run(session, extractor, lead)
            if code != 0 and not self.failed:
                return code
            rest = dataclasses.replace(session, exclude=(*session.exclude, *lead))
            tools = self.volume_tools()
            if not tools:
                return self._run(rest, extractor) or code
            with staged_extractor(session, tools) as staged:
                return self._run(rest, staged) or code

    def _run(
        self, session: ExtractSession, extractor: Path, only: tuple[str, ...] = ()
    ) -> int:
        """Run the extractor once, filling in thread counts on the way."""
        filler = ThreadFiller(
            session.options.dest, session.thread_fills, session.progress.bar
        )

        def observer(line: str) -> None:
            filler.on_line(line)
            self._catcher.on_line(line)
            if session.thread_fills:
                self._tools_catcher.on_line(line)

        code = session.unpack(extractor, only, self.failed, observer)
        self.filled += [fill for fill in filler.filled if fill not in self.filled]
        return code


def unpack_volumes(session: ExtractSession) -> UnpackResult:
    """Unpack every volume, retrying those that failed once.

    Volumes that the install script unpacks into its temp folder go first, so
    that a tool in them is there for the others. Thread counts that the script
    fills into arc.ini are filled in before the first volume starts. A retry
    has both as well, in case the extractor read arc.ini too early or another
    volume unpacked a tool that arc.ini runs. It also helps when a decompressor
    crashed at random, which happens under Wine.

    Args:
        session: The extraction run.

    Returns:
        The exit code (0 when every volume unpacked) and the volumes that
        failed or needed a retry.

    Raises:
        UnfitError: When a staging folder cannot be cleared.
    """
    dest = session.options.dest
    retried: tuple[str, ...] = ()
    held = STATE_DIR / "staging" / f"{os.getpid()}-installer-tools"
    if not remove_tree(held):
        raise UnfitError(f"cannot clear {held}")
    runs = VolumeRuns(session, held)
    try:
        code = runs.unpack_all()
        failed = runs.failed
        tools = runs.volume_tools()
        fills = (
            [*runs.filled, *pending_fills(held, session.thread_fills)]
            if runs.tools_kept
            else []
        )
        if failed:
            still_failed = retry_failed_volumes(
                session, failed, FilledTools(held, tuple(fills), tools)
            )
            retried = tuple(name for name in failed if name not in still_failed)
            failed = still_failed
            code = 1 if failed else 0
    finally:
        remove_tree(held)
    if code == 0:
        remove_tool_dirs(dest, tools.folders, tools.files, session.keep)
    else:
        LOGGER.error("extraction failed (status %s)", code)
    return UnpackResult(code, tuple(failed), retried)


@dataclasses.dataclass(frozen=True)
class FinishSteps:
    """Which finishing steps to run on an unpacked folder.

    ``keep`` names the top-level entries that were in the folder before this
    run unpacked into it; temp-folder cleanup leaves them alone.
    """

    setup: Path | None
    post_install: bool
    verify: bool
    extractor: Callable[[], Path] | None = None
    keep: frozenset[str] = frozenset()
    optional: OptionalVolumes = OptionalVolumes()


@dataclasses.dataclass(frozen=True)
class FinishResult:
    """How the finishing steps went.

    ``report`` is None when the files were not verified.
    """

    post_code: int
    report: VerifyReport | None

    @property
    def ok(self) -> bool:
        """Tell whether every step that ran succeeded.

        Returns:
            True when post-install worked and no verified file was wrong.
        """
        return self.post_code == 0 and (self.report is None or self.report.clean)


def finish_destination(
    dest: Path, wine: Path, bar: ProgressBar, steps: FinishSteps
) -> FinishResult:
    """Repair the layout, replay post-install steps and verify.

    Args:
        dest: Unpacked folder.
        wine: Wine binary for post-install helpers.
        bar: Progress renderer for hashing.
        steps: The installer whose commands to replay (None: only
            ``build*.bat``), whether to replay at all, whether to check
            against ``_Redist/fitgirl.md5``, and how to get the extractor.

    Returns:
        The post-install exit code and the verification report.
    """
    post_code = 0
    addons = left_out_addons(dest, steps.optional)
    if steps.post_install:
        repair_layout(dest)
        post_code = run_post_install(
            dest,
            wine,
            setup=steps.setup,
            extractor=steps.extractor,
            skipped=steps.optional.skipped,
        )
    report = post_extract_verify(dest, bar, addons) if steps.verify else None
    result = FinishResult(post_code, report)
    if steps.post_install and steps.verify and result.ok:
        remove_temp_folders(dest, steps.setup, steps.keep)
    print(
        "note: _Redist installers, registry entries and shortcuts are not "
        "applied - run the redistributables if the game needs them"
    )
    return result


def remove_temp_folders(
    dest: Path, setup: Path | None, keep: frozenset[str] = frozenset()
) -> None:
    r"""Remove the installer's temp folders once the game verified.

    Those are the folder that stands for ``{tmp}`` in the ``build*.bat``
    scripts (the parent of their ``work`` folder) and the folders of volumes
    the install script unpacks into ``{tmp}``; the extractor put them in the
    game folder, where a real install never leaves them. A folder stays when
    it is the game folder itself, when the manifest lists a file in it, when
    it was in the folder before this run, and when there is no manifest to
    prove the game complete.

    Args:
        dest: Unpacked folder that just verified clean.
        setup: The pack's installer, whose script names the ``{tmp}`` volumes.
        keep: Lowercase names of top-level entries that predate this run.
    """
    manifest = destination_manifest(dest)
    if manifest is None:
        return
    folders: dict[Path, None] = {}
    try:
        found = find_post_install_scripts(dest)
    except UnfitError as error:
        LOGGER.warning("post-install scripts left in place: %s", error)
        found = None
    if found is not None:
        folders[found[0]] = None
    actions = read_installer_commands(setup) if setup is not None else None
    for action in actions or ():
        if isinstance(action, TempVolumeUnpack) and action.base:
            folders[resolve_case_insensitive(dest, action.base)] = None
    removed: list[str] = []
    for folder in folders:
        if folder == dest or not folder.is_dir():
            continue
        name = folder.relative_to(dest).as_posix()
        prefix = f"{name.lower()}/"
        if name.lower().split("/")[0] in keep or any(
            path.lower().startswith(prefix) for path in manifest
        ):
            continue
        if remove_tree(folder):
            removed.append(name)
    if removed:
        print(f"removed the installer's temp folder(s) {', '.join(removed)}")


def describe_success(
    unpacked: UnpackResult, finished: FinishResult, usable: int, total: int
) -> str:
    """Sum up a run in which everything worked.

    Args:
        unpacked: How unpacking went.
        finished: How the finishing steps went.
        usable: Number of volumes that were unpacked.
        total: That number plus the volumes skipped as unusable.

    Returns:
        One line with the volumes, retries and verified files.
    """
    retried = (
        f" ({', '.join(unpacked.retried)} needed a retry)" if unpacked.retried else ""
    )
    files = (
        "files not verified"
        if finished.report is None
        else f"{finished.report.total} files verified"
    )
    return f"{usable} of {total} volume(s) unpacked{retried}, {files}"


def describe_failure(unpacked: UnpackResult, finished: FinishResult) -> str:
    """Sum up what went wrong in a run.

    Args:
        unpacked: How unpacking went.
        finished: How the finishing steps went.

    Returns:
        One line naming every step that failed.
    """
    problems: list[str] = []
    if unpacked.failed:
        problems.append(f"{', '.join(unpacked.failed)} did not unpack")
    elif unpacked.code != 0:
        problems.append(f"the extractor stopped with status {unpacked.code}")
    if finished.post_code != 0:
        problems.append("post-install steps failed")
    if finished.report is not None and not finished.report.clean:
        problems.append(
            f"{len(finished.report.bad)} bad and "
            f"{len(finished.report.missing)} missing file(s)"
        )
    return ", ".join(problems)


def run_extract(
    pack: PackFiles, tools: Toolchain, options: RunOptions, bar: ProgressBar
) -> int:
    """Run the full extract flow: verify bins, check space, unpack, finish.

    Args:
        pack: The repack.
        tools: Wine and the extractor.
        options: Settings for this run.
        bar: Progress renderer.

    Returns:
        0 when everything unpacked and verified, 1 otherwise.

    Raises:
        UnfitError: When the volumes, listing or free space rule out unpacking.
    """
    if options.skip_md5 and not options.allow_partial:
        check_volumes_present(pack)
    exclude = (
        check_volumes(pack, bar, allow_partial=options.allow_partial)
        if not options.skip_md5
        else ()
    )
    left_out = (*exclude, *pack.optional.skipped)
    keep = top_level_names(options.dest)
    with extractor_source(pack) as source:
        total = measure_unpacked_size(source, tools, options.log_path, exclude=left_out)
        ensure_free_space(options.dest, total)
        usable = [volume for volume in pack.volumes if volume.name not in exclude]
        print(
            f"unpacking {len(usable)} volume(s), {total / 1024**3:.2f} GiB "
            f"into {options.dest}"
        )
        low_memory = read_low_memory_settings(pack.setup)
        if options.max_memory is not None:
            low = uses_low_memory(options.max_memory, low_memory)
            print(
                f"memory limit: {options.max_memory / 1024**3:.1f} GiB"
                + (", with the installer's low-memory settings" if low else "")
            )
        session = ExtractSession(
            source,
            tools,
            options,
            ProgressTarget(bar, options.dest, total),
            left_out,
            read_thread_fills(pack.setup),
            keep,
            read_lead_volumes(pack.setup, usable),
            low_memory,
        )
        unpacked = unpack_volumes(session)
    finished = finish_destination(
        options.dest,
        tools.wine,
        bar,
        FinishSteps(
            setup=pack.setup,
            post_install=unpacked.code == 0 and not options.skip_post_install,
            verify=not options.skip_verify,
            extractor=lambda: tools.extractor,
            keep=keep,
            optional=pack.optional,
        ),
    )
    if exclude:
        print(
            "note: partial extraction - skipped unusable volume(s): "
            f"{', '.join(exclude)}; missing or broken files may come from them"
        )
    if unpacked.code != 0 or not finished.ok:
        LOGGER.error(
            "failed: %s (log: %s)",
            describe_failure(unpacked, finished),
            options.log_path,
        )
        return 1
    count = len(usable)
    summary = describe_success(unpacked, finished, count, count + len(exclude))
    print(f"done: {summary}")
    return 0


def run_finish(dest: Path, wine: Path, bar: ProgressBar, steps: FinishSteps) -> int:
    """Replay post-install steps on an already unpacked folder, then verify.

    Args:
        dest: Unpacked folder.
        wine: Wine binary for post-install helpers.
        bar: Progress renderer for hashing.
        steps: The installer whose commands to replay (None skips them),
            whether to replay and verify, and how to get the extractor.

    Returns:
        0 when everything succeeded, 1 otherwise.

    Raises:
        UnfitError: When ``dest`` is not a folder.
    """
    if not dest.is_dir():
        raise UnfitError(f"not a directory: {dest}")
    code = 0 if finish_destination(dest, wine, bar, steps).ok else 1
    if code != 0 and steps.setup is None and steps.post_install:
        print(
            "note: commands in the pack's setup.exe were not checked; to replay "
            "them too, run: unfit --finish PACK_DIR -d DIR"
        )
    return code


# --- settings file -------------------------------------------------------------


@dataclasses.dataclass(slots=True)
class Settings:
    """The user's settings file; a setting it does not have keeps its default."""

    games_dir: Path | None = None
    max_memory: int | None = None
    wine: Path | None = None
    languages: tuple[str, ...] = ()
    skip_optional: tuple[str, ...] = ()
    after_unpack: Sequence[str] = ()


def parse_full_path(value: str) -> Path:
    """Read a path from the settings file.

    Args:
        value: A full path, or one that starts with ``~``.

    Returns:
        The path, with ``~`` expanded.

    Raises:
        argparse.ArgumentTypeError: When the path is relative, since the folder
            unfit is started from differs per run.
    """
    try:
        path = Path(value).expanduser()
    except RuntimeError as error:
        raise argparse.ArgumentTypeError(f"{value!r}: {error}") from error
    if not path.is_absolute():
        raise argparse.ArgumentTypeError(
            f"{value!r} is not a full path like /mnt/games or ~/Games"
        )
    return path


def parse_commands(value: str) -> list[str]:
    """Read a setting that holds shell commands, one per line.

    Args:
        value: The setting, with the lines indented below its name joined.

    Returns:
        The commands, without empty lines.

    Raises:
        argparse.ArgumentTypeError: When a line ends in a backslash. Every line
            runs on its own, so a command continued on the next line would run
            in two halves.
    """
    commands = [line.strip() for line in value.splitlines() if line.strip()]
    for command in commands:
        if command.endswith("\\"):
            raise argparse.ArgumentTypeError(
                f"{command!r} ends in a backslash, but a command cannot continue on "
                "the next line; put it on one line or in a script"
            )
    return commands


# Every known setting by section. Its field in Settings has the same name, with
# underscores; a parser raises ArgumentTypeError for a value it does not accept.
SETTING_PARSERS: Mapping[str, Mapping[str, Callable[[str], object]]] = {
    "defaults": {
        "games-dir": parse_full_path,
        "max-memory": parse_max_memory,
        "wine": parse_full_path,
        "languages": parse_languages,
        "skip-optional": parse_skip_optional,
    },
    "hooks": {"after-unpack": parse_commands},
}


def parse_settings_file(path: Path) -> configparser.ConfigParser:
    """Read the sections of a settings file, without looking at the values.

    Args:
        path: The settings file; it may be missing.

    Returns:
        The sections, none when there is no file.

    Raises:
        UnfitError: When the file is not a valid INI file.
        OSError: When the file exists but cannot be read.
    """
    # "%" is an ordinary character, and [DEFAULT] a section like any other.
    parser = configparser.ConfigParser(interpolation=None, default_section="")
    try:
        text = path.read_text(encoding="utf-8-sig")
        if "\0" in text:
            raise UnfitError(f"{path} contains a NUL character")
        parser.read_string(text, source=str(path))
    except FileNotFoundError:
        return parser
    except configparser.DuplicateOptionError as error:
        hint = (
            "; put the commands below one after-unpack =, each on an indented line"
            if error.option == "after-unpack"
            else ""
        )
        raise UnfitError(
            f"{path}, line {error.lineno}: {error.option} is set twice{hint}"
        ) from error
    except (configparser.Error, UnicodeDecodeError) as error:
        reason = " ".join(str(error).split())
        raise UnfitError(f"cannot read the settings in {path}: {reason}") from error
    return parser


def read_settings(path: Path) -> Settings:
    """Read and check the user's settings file.

    Args:
        path: The settings file; it may be missing.

    Returns:
        The settings.

    Raises:
        UnfitError: When the file is not a valid INI file, or has an unknown
            section or setting, or a value that is not accepted.
        OSError: When the file exists but cannot be read.
    """
    parser = parse_settings_file(path)
    settings = Settings()
    for section in parser.sections():
        known = SETTING_PARSERS.get(section)
        if known is None:
            raise UnfitError(
                f"{path}: unknown section [{section}]; "
                f"known: {', '.join(f'[{name}]' for name in SETTING_PARSERS)}"
            )
        for name, value in parser.items(section):
            if name not in known:
                raise UnfitError(
                    f"{path}: unknown setting {name} in [{section}]; "
                    f"known: {', '.join(known)}"
                )
            try:
                setattr(settings, name.replace("-", "_"), known[name](value))
            except argparse.ArgumentTypeError as error:
                raise UnfitError(f"{path}: {name}: {error}") from error
    return settings


def apply_settings(args: argparse.Namespace, settings: Settings) -> None:
    """Fill in what the command line leaves open.

    The command line goes first, then the environment, then the settings
    file, then the built-in default.

    Args:
        args: The parsed command line, changed in place.
        settings: The user's settings.

    Raises:
        UnfitError: When the Wine of the settings file is needed but is not an
            executable file.
    """
    if args.dest is None and not (args.finish or args.list or args.check):
        games_dir = settings.games_dir or Path.home() / "Games"
        pack_dir = args.pack_dir.expanduser().resolve()
        args.dest = games_dir / derive_dest_name(pack_dir)
    if args.max_memory is None:
        args.max_memory = settings.max_memory
    if args.languages is None:
        args.languages = settings.languages
    if args.skip_optional is None:
        args.skip_optional = settings.skip_optional
    if (
        settings.wine is not None
        and args.wine is None
        and not args.check
        and not os.environ.get("UNFIT_WINE")
    ):
        if pick_wine([settings.wine]) is None:
            raise UnfitError(
                f"{CONFIG_DIR / SETTINGS_NAME}: wine is not an executable file: "
                f"{settings.wine}"
            )
        args.wine = settings.wine
    if args.no_after_unpack or args.list or args.check:
        args.after_unpack = []
    elif args.after_unpack is None:
        args.after_unpack = list(settings.after_unpack)


# --- after-unpack commands -----------------------------------------------------

AFTER_UNPACK_FAILED = 3
OUTPUT_INTERVAL = 0.1


def create_after_unpack_log(pack_dir: Path) -> Path:
    """Create the log of the after-unpack commands.

    The pack's programs can write to the log folder from the sandbox, and this
    log is written outside it. So the folder must not be a link, and the file
    must be new: a link planted there would send the output to another file.

    Args:
        pack_dir: The command line's folder, which names the log.

    Returns:
        The new, empty log.

    Raises:
        UnfitError: When the log folder is a link.
        OSError: When the log cannot be created, or exists.
    """
    path = log_path_for(pack_dir, "-after-unpack")
    if path.parent.is_symlink():
        raise UnfitError(f"the log folder is a link: {path.parent}")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.touch(exist_ok=False)
    return path


def show_new_output(log: BinaryIO) -> None:
    """Copy what was added to a log since the last call to the terminal.

    Args:
        log: The log, opened for reading.
    """
    sys.stdout.flush()
    while chunk := log.read(CHUNK_SIZE):
        sys.stdout.buffer.write(chunk)
    sys.stdout.buffer.flush()


def after_unpack_environment(pack_dir: Path, dest: Path | None) -> dict[str, str]:
    """Return the environment of the after-unpack commands.

    The folders are passed as variables and never put into a command, since
    the shell would run whatever the name of a pack contains.

    Args:
        pack_dir: The command line's folder: the pack, or the unpacked game
            when there is no ``dest``.
        dest: The destination, if given.

    Returns:
        The current environment with ``UNFIT_DEST`` and, if there is a pack,
        ``UNFIT_PACK``.
    """
    environment = dict(os.environ)
    environment.pop("UNFIT_PACK", None)
    environment["UNFIT_DEST"] = str(dest or pack_dir)
    if dest is not None:
        environment["UNFIT_PACK"] = str(pack_dir)
    return environment


def process_tree(pid: int) -> list[int]:
    """List a process and everything it started that still runs.

    Args:
        pid: The process.

    Returns:
        The process IDs, parents first; only ``pid`` when ``ps`` does not work.
    """
    try:
        listing = subprocess.run(
            ["ps", "-A", "-o", "pid=", "-o", "ppid="],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            check=True,
        ).stdout
    except (OSError, subprocess.CalledProcessError) as error:
        LOGGER.warning("cannot list the processes of a command: %s", error)
        return [pid]
    children: dict[int, list[int]] = {}
    for line in listing.splitlines():
        child, parent = line.split()
        children.setdefault(int(parent), []).append(int(child))
    tree = [pid]
    for member in tree:
        tree.extend(children.get(member, ()))
    return tree


def run_user_command(command: str, environment: Mapping[str, str], log: Path) -> int:
    """Run one shell command of the user in the game folder.

    It writes straight into the log, and this shows what arrives there. With
    a pipe, a program it leaves running would be waited for, or be ended by
    its next output.

    It stays in unfit's process group, so it can read from the terminal and
    gets Ctrl+C from it. Other signals reach only unfit, which passes them on
    to all the command started. Either way this waits for the shell, which is
    the command itself when the line holds just one; what else a longer line
    started can still be cleaning up by then.

    Args:
        command: The command.
        environment: See :func:`after_unpack_environment`.
        log: The log to add the command and its output to.

    Returns:
        Its exit code, negative for the signal that ended it.

    Raises:
        KeyboardInterrupt: When unfit was interrupted in the meantime.
        OSError: When the shell cannot start in the game folder, or the log
            cannot be written.
    """
    started: list[int] = []
    received: list[int] = []

    def pass_on(number: int, frame: object) -> None:
        received.append(number)
        if number != signal.SIGINT and started:
            for member in process_tree(started[0]):
                with contextlib.suppress(ProcessLookupError, PermissionError):
                    os.kill(member, number)

    previous = {number: signal.getsignal(number) for number in SANDBOX_SIGNALS}
    try:
        for number in SANDBOX_SIGNALS:
            signal.signal(number, pass_on)
        with log.open("ab", buffering=0) as sink, log.open("rb") as output:
            sink.write(f"$ {command}\n".encode(errors="replace"))
            output.seek(0, os.SEEK_END)
            with subprocess.Popen(
                ["/bin/sh", "-c", command],
                cwd=environment["UNFIT_DEST"],
                env=environment,
                stdout=sink,
                stderr=subprocess.STDOUT,
            ) as process:
                started.append(process.pid)
                for missed in received[-1:]:
                    pass_on(missed, None)
                while process.poll() is None:
                    with contextlib.suppress(subprocess.TimeoutExpired):
                        process.wait(OUTPUT_INTERVAL)
                    show_new_output(output)
                code = process.returncode
                started.clear()
            show_new_output(output)
    finally:
        for number, handler in previous.items():
            signal.signal(number, handler)
    if received:
        raise KeyboardInterrupt
    return code


def run_after_unpack(args: argparse.Namespace) -> int:
    """Run the user's own commands on a game that unpacked well.

    They come from the command line or the settings file, never from the
    pack, so they go to the shell, and run outside the sandbox. The first
    command that fails stops the ones after it.

    Args:
        args: The command line, after :func:`apply_settings`.

    Returns:
        0 when every command succeeded, 130 when interrupted, else
        ``AFTER_UNPACK_FAILED``.
    """
    if args.dry_run:
        for command in args.after_unpack:
            print(f"would run after unpacking: {command}")
        return 0
    pack_dir = args.pack_dir.expanduser().resolve()
    dest = None if args.dest is None else args.dest.expanduser().resolve()
    environment = after_unpack_environment(pack_dir, dest)
    try:
        log = create_after_unpack_log(pack_dir)
    except (UnfitError, OSError) as error:
        LOGGER.error("failed: no after-unpack command ran, no log: %s", error)
        return AFTER_UNPACK_FAILED
    for command in args.after_unpack:
        print(f"running after-unpack command: {command}", flush=True)
        try:
            code = run_user_command(command, environment, log)
        except KeyboardInterrupt:
            LOGGER.error(
                "interrupted: the game is unpacked, but this after-unpack command "
                "was stopped: %s (log: %s)",
                command,
                log,
            )
            return 130
        except OSError as error:
            LOGGER.error("failed: cannot run after-unpack command: %s", error)
            return AFTER_UNPACK_FAILED
        if code != 0:
            how = f"exited with {code}" if code > 0 else f"was ended by signal {-code}"
            LOGGER.error(
                "failed: the game is unpacked, but this after-unpack command %s: %s "
                "(log: %s)",
                how,
                command,
                log,
            )
            return AFTER_UNPACK_FAILED
    count = len(args.after_unpack)
    print(f"done: {count} after-unpack command(s) succeeded (log: {log})")
    return 0


# --- sandbox -------------------------------------------------------------------

SANDBOX_MARKER = "UNFIT_SANDBOXED"
SANDBOX_SYSTEM_DIRS = (Path("/usr"), Path("/etc"))
SANDBOX_SYSTEM_LINKS = ("bin", "sbin", "lib", "lib32", "lib64", "libx32")
# Read when present: CPU topology for thread counts, and the font cache.
SANDBOX_OPTIONAL_DIRS = ("/sys/devices/system/cpu", "/var/cache/fontconfig")
SANDBOX_VARIABLES = frozenset(
    {"PATH", "HOME", "USER", "LOGNAME", "LANG", "LANGUAGE", "TERM", "TZ", "NO_COLOR"}
)
SANDBOX_VARIABLE_PREFIXES = ("LC_", "WINE", "UNFIT_")
SANDBOX_SIGNALS = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)
SANDBOX_PROBE_TIMEOUT = 30
WINESERVER_TIMEOUT = 60
CGROUP_ROOT = Path("/sys/fs/cgroup")
MEMORY_WATCH_INTERVAL = 1.0


@dataclasses.dataclass(frozen=True)
class Mount:
    """A host path shown inside the sandbox."""

    source: Path
    target: Path
    writable: bool = False


@dataclasses.dataclass(frozen=True)
class SandboxPaths:
    """The folders and programs one sandboxed run works with, all resolved."""

    pack_dir: Path
    dest: Path | None
    wine: Path
    extractor: Path


@dataclasses.dataclass(frozen=True)
class SandboxJob:
    """A planned sandboxed run and what to clean up after it."""

    command: tuple[str, ...]
    staging: Path
    created: Path | None


def find_bwrap() -> Path | None:
    """Find a bubblewrap that can create a sandbox here, warning when there is none.

    Returns:
        The ``bwrap`` binary, or None on macOS, when it is not installed, or
        when the system does not allow it to create namespaces.
    """
    hint = "pass --no-sandbox to hide this warning"
    if sys.platform != "linux":
        LOGGER.warning("Wine runs without a sandbox on this system; %s", hint)
        return None
    found = shutil.which("bwrap")
    if found is None:
        LOGGER.warning(
            "bubblewrap (bwrap) is not installed, so Wine runs without a sandbox; "
            "install bubblewrap, or %s",
            hint,
        )
        return None
    try:
        probe = subprocess.run(
            [found, "--unshare-all", "--ro-bind", "/", "/", "true"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=SANDBOX_PROBE_TIMEOUT,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        LOGGER.warning("bwrap does not start (%s); Wine runs without a sandbox", error)
        return None
    if probe.returncode != 0:
        LOGGER.warning(
            "bwrap cannot create a sandbox here (%s); Wine runs without one; %s",
            probe.stderr.strip() or f"exit code {probe.returncode}",
            hint,
        )
        return None
    return Path(found)


def sandbox_paths(args: argparse.Namespace) -> SandboxPaths:
    """Resolve what a run reads and writes, fetching the extractor if needed.

    The sandbox has no network, so the extractor is downloaded first, also
    for ``--finish``, which needs it only when it unpacks volumes again.

    Args:
        args: The parsed command line.

    Returns:
        The resolved paths.

    Raises:
        UnfitError: When Wine or the extractor cannot be found, or the
            destination and the pack contain each other.
    """
    pack_dir = args.pack_dir.expanduser().resolve()
    dest = None if args.dest is None else args.dest.expanduser().resolve()
    if dest is not None:
        check_separate(pack_dir, dest)
    return SandboxPaths(
        pack_dir=pack_dir,
        dest=dest,
        wine=locate_wine(args.wine).resolve(),
        extractor=ensure_extractor(args.extractor).resolve(),
    )


def inner_arguments(args: argparse.Namespace, paths: SandboxPaths) -> list[str]:
    """Rebuild the command line for the run inside the sandbox.

    Paths are passed resolved, since the sandbox has no current folder from
    outside and links into hidden folders would not resolve there.

    Args:
        args: The parsed command line.
        paths: The resolved paths.

    Returns:
        Arguments for :func:`main`.
    """
    arguments = [str(paths.pack_dir)]
    if paths.dest is not None:
        arguments += ["--dest", str(paths.dest)]
    arguments += ["--wine", str(paths.wine), "--extractor", str(paths.extractor)]
    if args.max_memory is not None:
        arguments += ["--max-memory", f"{args.max_memory // MEMORY_UNITS['K']}K"]
    if args.languages is not None:
        arguments += ["--languages", ",".join(args.languages) or "all"]
    if args.skip_optional is not None:
        arguments += ["--skip-optional", ",".join(args.skip_optional) or "none"]
    for name, value in vars(args).items():
        if value is True:
            arguments.append("--" + name.replace("_", "-"))
    return arguments


def wine_build_root(wine: Path) -> Path:
    """Return the folder of a Wine build: the parent of its ``bin`` folder.

    Args:
        wine: The resolved Wine binary.

    Returns:
        The folder holding Wine's ``bin``, ``lib`` and ``share``.
    """
    return wine.parent.parent if wine.parent.name == "bin" else wine.parent


def program_mount(name: str) -> Mount | None:
    """Show a helper program from ``PATH`` where the run inside will look for it.

    Args:
        name: Program name, e.g. ``innoextract``.

    Returns:
        The mount, or None when the program is not installed.
    """
    found = shutil.which(name)
    return Mount(Path(found).resolve(), Path(found)) if found else None


def sandbox_mounts(paths: SandboxPaths, *, pack_writable: bool) -> list[Mount]:
    """List the host paths the run needs besides the system folders.

    Only the destination, the Wine prefix and unfit's state folder can be
    written; the pack, Wine, the extractor and Python are read-only.

    Args:
        paths: The resolved paths.
        pack_writable: The pack argument is the game folder (``--finish``
            without ``--dest``).

    Returns:
        Mounts, parents before the folders inside them.
    """
    data = DATA_DIR.resolve()
    state = STATE_DIR.resolve()
    interpreter = Path(sys.executable).resolve()
    mounts = [
        Mount(paths.pack_dir, paths.pack_dir, writable=pack_writable),
        Mount(data, data),
        Mount(data / "wineprefix", data / "wineprefix", writable=True),
        Mount(state, state, writable=True),
        Mount(wine_build_root(paths.wine), wine_build_root(paths.wine)),
        Mount(paths.extractor, paths.extractor),
        Mount(Path(sys.base_prefix).resolve(), Path(sys.base_prefix).resolve()),
        Mount(interpreter, interpreter),
        Mount(Path(__file__).resolve(), Path(__file__).resolve()),
    ]
    if paths.dest is not None:
        mounts.append(Mount(paths.dest, paths.dest, writable=True))
    mounts += [
        mount
        for mount in (program_mount("innoextract"), program_mount("xdelta3"))
        if mount is not None
    ]
    needed = [
        mount
        for mount in mounts
        if mount.writable
        or mount.source != mount.target
        or not any(
            mount.target.is_relative_to(system) for system in SANDBOX_SYSTEM_DIRS
        )
    ]
    unique = list(dict.fromkeys(needed))
    return sorted(unique, key=lambda mount: len(mount.target.parts))


def sandbox_environment(data: Path, state: Path) -> list[tuple[str, str]]:
    """Choose the variables the run inside sees; tokens and the like stay out.

    Args:
        data: unfit's data folder, resolved.
        state: unfit's state folder, resolved.

    Returns:
        Name and value pairs.
    """
    chosen = {
        name: value
        for name, value in os.environ.items()
        if name in SANDBOX_VARIABLES or name.startswith(SANDBOX_VARIABLE_PREFIXES)
    }
    chosen.update(
        {
            SANDBOX_MARKER: "1",
            "UNFIT_DATA_DIR": str(data),
            "UNFIT_STATE_DIR": str(state),
            "XDG_RUNTIME_DIR": f"/run/user/{os.getuid()}",
        }
    )
    chosen.pop("UNFIT_WINE", None)
    chosen.pop("UNFIT_EXTRACTOR", None)
    return sorted(chosen.items())


def bwrap_command(bwrap: Path, mounts: Sequence[Mount]) -> list[str]:
    """Build the bubblewrap options for a run without network or home folder.

    The run gets new namespaces of every kind, its own session (so it cannot
    type into the terminal), empty ``/tmp`` and home folders, and only the
    system folders and ``mounts``.

    Args:
        bwrap: The ``bwrap`` binary.
        mounts: What the run needs besides the system folders.

    Returns:
        The command up to the program to run.
    """
    command = [str(bwrap), "--unshare-all", "--die-with-parent", "--new-session"]
    command += ["--as-pid-1", "--clearenv"]
    for name, value in sandbox_environment(DATA_DIR.resolve(), STATE_DIR.resolve()):
        command += ["--setenv", name, value]
    for system in SANDBOX_SYSTEM_DIRS:
        command += ["--ro-bind", str(system), str(system)]
    for name in SANDBOX_SYSTEM_LINKS:
        path = Path("/", name)
        if path.is_symlink():
            command += ["--symlink", os.readlink(path), str(path)]
        elif path.is_dir():
            command += ["--ro-bind", str(path), str(path)]
    for optional in SANDBOX_OPTIONAL_DIRS:
        command += ["--ro-bind-try", optional, optional]
    command += ["--dev", "/dev", "--proc", "/proc", "--tmpfs", "/tmp"]
    command += ["--dir", str(Path.home())]
    command += ["--perms", "0700", "--dir", f"/run/user/{os.getuid()}"]
    for mount in mounts:
        option = "--bind" if mount.writable else "--ro-bind"
        command += [option, str(mount.source), str(mount.target)]
    return command


def plan_sandbox(bwrap: Path, args: argparse.Namespace) -> SandboxJob:
    """Prepare the folders a sandboxed run needs and build its command.

    Folders that are mounted must exist, so the destination, the prefix and
    a per-run staging folder are created here. The staging folder is shown
    as unfit's staging folder inside, so runs never share one.

    Args:
        bwrap: The ``bwrap`` binary.
        args: The parsed command line.

    Returns:
        The job.

    Raises:
        UnfitError: When the paths are unusable, see :func:`sandbox_paths`.
        OSError: When a folder cannot be created.
    """
    paths = sandbox_paths(args)
    created = None
    if paths.dest is not None and not paths.dest.exists():
        created = paths.dest
        paths.dest.mkdir(parents=True)
    (DATA_DIR / "wineprefix").mkdir(parents=True, exist_ok=True)
    staging = STATE_DIR / "staging" / f"sandbox-{os.getpid()}"
    if not remove_tree(staging):
        raise UnfitError(f"cannot clear {staging}")
    staging.mkdir(parents=True)
    mounts = sandbox_mounts(paths, pack_writable=args.finish and args.dest is None)
    mounts.append(Mount(staging.resolve(), STATE_DIR.resolve() / "staging", True))
    command = [
        *bwrap_command(bwrap, mounts),
        "--",
        str(Path(sys.executable).resolve()),
        "-I",
        str(Path(__file__).resolve()),
        *inner_arguments(args, paths),
    ]
    return SandboxJob(tuple(command), staging, created)


def scope_command(max_memory: int | None) -> list[str]:
    """Build the systemd-run call that holds a run to its memory limit.

    The run also gets the lowest CPU and disk weight, so other programs go
    first. When it needs more memory than it may use, the kernel ends one of
    its programs and leaves the rest of the system alone.

    Args:
        max_memory: The limit in bytes, or None for no limit.

    Returns:
        The command up to the program to run; empty when systemd cannot do
        this here, for example without a user session.
    """
    found = shutil.which("systemd-run")
    if found is None:
        return []
    command = [found, "--user", "--scope", "--quiet", "--collect"]
    properties = ["CPUWeight=idle", "IOWeight=1", "OOMPolicy=continue"]
    if max_memory is not None:
        properties.append(f"MemoryMax={max_memory}")
    for setting in properties:
        command += ["-p", setting]
    command.append("--")
    try:
        probe = subprocess.run(
            [*command, "true"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=SANDBOX_PROBE_TIMEOUT,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        LOGGER.debug("systemd-run does not start: %s", error)
        return []
    return command if probe.returncode == 0 else []


class MemoryWatch:
    """Notice when the kernel ends a program of the run for its memory limit."""

    def __init__(self, pid: int) -> None:
        """Watch the cgroup that process ``pid`` is in."""
        self._events = cgroup_folder(pid) / "memory.events"
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._poll, daemon=True)
        self.exceeded = False

    def __enter__(self) -> MemoryWatch:
        """Start watching."""
        self._thread.start()
        return self

    def __exit__(self, *_exc: object) -> None:
        """Stop watching."""
        self._stop.set()
        self._thread.join()

    def _poll(self) -> None:
        while not self.exceeded:
            try:
                events = self._events.read_text(encoding="ascii")
            except OSError:
                return
            self.exceeded = (
                re.search(r"^oom_kill [1-9]", events, re.MULTILINE) is not None
            )
            if self._stop.wait(MEMORY_WATCH_INTERVAL):
                return


def cgroup_folder(pid: int) -> Path:
    """Return the cgroup (v2) folder of a process.

    Args:
        pid: The process.

    Returns:
        Its folder; one that does not exist when the process is gone or the
        system has no cgroup v2.
    """
    missing = CGROUP_ROOT / "missing"
    try:
        lines = Path(f"/proc/{pid}/cgroup").read_text(encoding="utf-8").splitlines()
    except OSError:
        return missing
    group = next((line[3:] for line in lines if line.startswith("0::")), None)
    return CGROUP_ROOT / group.lstrip("/") if group is not None else missing


def run_in_sandbox(command: Sequence[str], scope: Sequence[str] = ()) -> int:
    """Run unfit inside bubblewrap and pass interrupts on to it.

    bwrap itself ignores Ctrl+C, closing the terminal and SIGTERM, which
    would otherwise end it and kill the run before it can clean up; this
    process forwards them to the run instead and waits for it.

    Args:
        command: The bwrap command, see :func:`plan_sandbox`.
        scope: What to start it with, see :func:`scope_command`.

    Returns:
        The run's exit code; 128 plus the signal number when it was killed.

    Raises:
        UnfitError: When bwrap cannot set up the sandbox.
    """
    read_end, write_end = os.pipe()
    child: list[int] = []
    pending: list[int] = []

    def forward(number: int, frame: object) -> None:
        if child:
            with contextlib.suppress(ProcessLookupError):
                os.kill(child[0], number)
        else:
            pending.append(number)

    previous = {number: signal.getsignal(number) for number in SANDBOX_SIGNALS}
    try:
        for number in SANDBOX_SIGNALS:
            signal.signal(number, signal.SIG_IGN)
        with subprocess.Popen(
            [*scope, command[0], "--info-fd", str(write_end), *command[1:]],
            pass_fds=(write_end,),
        ) as process:
            os.close(write_end)
            for number in SANDBOX_SIGNALS:
                signal.signal(number, forward)
            with os.fdopen(read_end, encoding="utf-8", errors="replace") as info:
                text = info.read()
            with contextlib.suppress(ValueError, KeyError, TypeError):
                child.append(int(json.loads(text)["child-pid"]))
            if not child:
                process.wait()
                raise UnfitError(
                    "bwrap could not set up the sandbox; pass --no-sandbox to run "
                    "Wine without it"
                )
            for missed in pending[-1:]:
                forward(missed, None)
            if scope:
                with MemoryWatch(child[0]) as watch:
                    code = process.wait()
                if watch.exceeded:
                    LOGGER.error(
                        "a program was stopped because the run reached its memory "
                        "limit; close other programs and allow more with --max-memory"
                    )
            else:
                code = process.wait()
    finally:
        for number, handler in previous.items():
            signal.signal(number, handler)
    return 128 - code if code < 0 else code


def run_sandboxed(args: argparse.Namespace) -> int | None:
    """Run this command again inside a bubblewrap sandbox, if it starts Wine.

    The pack's programs run under Wine; in the sandbox they can write only
    the destination, the Wine prefix and unfit's state folder, read nothing
    of the home folder, and reach no network.

    Args:
        args: The parsed command line.

    Returns:
        The sandboxed run's exit code, or None when this process does the
        work itself: with ``--no-sandbox``, for modes that do not start Wine,
        inside the sandbox, or when no sandbox is available (warned).

    Raises:
        UnfitError: When the run cannot be prepared or bwrap fails.
        OSError: When a folder cannot be created.
    """
    if args.no_sandbox or args.check or args.dry_run or os.environ.get(SANDBOX_MARKER):
        return None
    bwrap = find_bwrap()
    if bwrap is None:
        return None
    job = plan_sandbox(bwrap, args)
    try:
        max_memory = args.max_memory or default_max_memory()
        return run_in_sandbox(job.command, scope_command(max_memory))
    finally:
        remove_tree(job.staging)
        if job.created is not None:
            with contextlib.suppress(OSError):
                job.created.rmdir()


def wait_for_wineserver(wine: Path) -> None:
    """Let Wine's server save the prefix before the sandbox ends.

    When the run inside the sandbox ends, every process left in it is
    killed, and wineserver writes the registry only when it exits.

    Args:
        wine: The Wine binary; its ``wineserver`` sits next to it.
    """
    server = wine.parent / "wineserver"
    if not (server.is_file() and os.access(server, os.X_OK)):
        return
    try:
        subprocess.run(
            [str(server), "-w"],
            env=wine_environment(),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=WINESERVER_TIMEOUT,
            check=False,
        )
    except subprocess.TimeoutExpired:
        LOGGER.warning(
            "wineserver did not stop within %d s; the Wine prefix may miss changes",
            WINESERVER_TIMEOUT,
        )


def parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    """Parse command-line arguments.

    Args:
        argv: Arguments without the program name; None reads ``sys.argv``.

    Returns:
        The parsed arguments.
    """
    parser = argparse.ArgumentParser(
        prog="unfit",
        description=(
            "Verify and unpack FitGirl and DODI repacks on Linux and macOS (via Wine)."
        ),
        epilog=(
            "Defaults for some options can be set in "
            f"{str(CONFIG_DIR / SETTINGS_NAME).replace('%', '%%')}; see the README."
        ),
    )
    parser.add_argument(
        "pack_dir",
        type=Path,
        help=(
            "folder with setup.exe and fg-*.bin (FitGirl), *.doi (DODI), "
            "or *.bin (generic InnoSetup/FreeArc) "
            "(with --finish and no -d: the unpacked folder)"
        ),
    )
    parser.add_argument(
        "-d", "--dest", type=Path, help="where to unpack (default: ~/Games/<name>)"
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--check",
        action="store_true",
        help=(
            "only verify volumes against a checksum manifest "
            "(FitGirl; DODI/generic packs ship no checksums)"
        ),
    )
    mode.add_argument("--list", action="store_true", help="only list archive contents")
    parser.add_argument(
        "--skip-md5", action="store_true", help="do not verify the .bin volumes"
    )
    parser.add_argument(
        "--skip-verify", action="store_true", help="skip the post-extract check"
    )
    parser.add_argument(
        "--no-post-install",
        action="store_true",
        help=(
            "do not replay the pack's work\\build*.bat scripts or the commands "
            "in its setup.exe"
        ),
    )
    mode.add_argument(
        "--finish",
        action="store_true",
        help=(
            "replay post-install steps on an already unpacked folder, then verify; "
            "PACK_DIR -d DIR also replays the commands in setup.exe"
        ),
    )
    parser.add_argument(
        "--overwrite", action="store_true", help="allow a non-empty destination"
    )
    parser.add_argument(
        "--allow-partial",
        action="store_true",
        help=(
            "skip damaged or missing required volumes instead of aborting; "
            "missing optional volumes are already ignored"
        ),
    )
    parser.add_argument(
        "--max-memory",
        type=parse_max_memory,
        metavar="LIMIT",
        help=(
            "most memory the whole run may use, as a share of the RAM (60%%) or "
            f"an amount (8G); default {DEFAULT_MAX_MEMORY}%"
        ),
    )
    parser.add_argument(
        "--languages",
        type=parse_languages,
        metavar="NAMES",
        help=(
            "skip optional volumes that are only for other languages, e.g. "
            "english,japanese; default: all"
        ),
    )
    parser.add_argument(
        "--skip-optional",
        type=parse_skip_optional,
        metavar="NAMES",
        help=(
            "skip optional volumes by a part of their name, e.g. bonus,german-vo, "
            "or all of them with: all; default: none"
        ),
    )
    after_unpack = parser.add_mutually_exclusive_group()
    after_unpack.add_argument(
        "--after-unpack",
        action="append",
        metavar="COMMAND",
        help=(
            "shell command to run in the game folder after a successful run, "
            "instead of those in the settings file; can be repeated"
        ),
    )
    after_unpack.add_argument(
        "--no-after-unpack",
        action="store_true",
        help="do not run the after-unpack commands of the settings file",
    )
    parser.add_argument("--extractor", type=Path, help="path to fitgirl-extractor.exe")
    parser.add_argument("--wine", type=Path, help="path to a wine binary")
    parser.add_argument(
        "--no-sandbox",
        action="store_true",
        help="run Wine without the bubblewrap sandbox (and without warning)",
    )
    parser.add_argument(
        "--no-progress", action="store_true", help="disable progress rendering"
    )
    verbosity = parser.add_mutually_exclusive_group()
    verbosity.add_argument(
        "-v", "--verbose", action="store_true", help="echo extractor detail"
    )
    verbosity.add_argument(
        "-q", "--quiet", action="store_true", help="hide extractor output"
    )
    mode.add_argument(
        "--dry-run", action="store_true", help="print commands, do nothing"
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"unfit {UNFIT_VERSION} (fitgirl-extractor {EXTRACTOR_VERSION})",
    )
    return parser.parse_args(argv)


def configure_logging() -> None:
    """Send diagnostics to stderr; the run log is written by run_streaming."""
    logging.basicConfig(
        level=logging.INFO, format="unfit: %(message)s", stream=sys.stderr, force=True
    )


def run_mode(args: argparse.Namespace, bar: ProgressBar) -> int:
    """Do what the command line asks for, in the sandbox where possible.

    Args:
        args: The command line, after :func:`apply_settings`.
        bar: Progress renderer.

    Returns:
        0 success, 1 verification or extraction failure; from a sandboxed
        run, any exit code of :func:`main`.

    Raises:
        UnfitError: For problems the user has to act on.
        OSError: When a file or folder cannot be read or written.
    """
    sandboxed = run_sandboxed(args)
    if sandboxed is not None:
        return sandboxed
    choice = VolumeChoice(args.skip_optional, args.languages)
    if args.finish:
        source = args.pack_dir.expanduser().resolve()
        if args.dest is None:
            finish_dir, setup, optional = source, None, OptionalVolumes()
        else:
            finish_dir, setup = args.dest.expanduser().resolve(), find_setup(source)
            check_separate(source, finish_dir)
            optional = choose_optional(source, choice)
        return run_finish(
            finish_dir,
            detect_wine(args.wine),
            bar,
            FinishSteps(
                setup=setup,
                post_install=not args.no_post_install,
                verify=not args.skip_verify,
                extractor=functools.partial(ensure_extractor, args.extractor),
                optional=optional,
            ),
        )
    pack = find_pack_files(args.pack_dir.expanduser().resolve())
    if not args.list:
        pack = without_skipped(pack, choice)
    if args.check:
        return run_check(pack, bar)

    tools = Toolchain(detect_wine(args.wine), ensure_extractor(args.extractor))
    log_path = log_path_for(pack.pack_dir)
    check_windows_ansi(extractor_dir(pack))
    if args.list:
        return run_list(
            pack, tools, log_path, verbose=args.verbose, echo=not args.quiet
        )

    dest = args.dest.expanduser().resolve()
    check_windows_ansi(dest)
    options = RunOptions(
        dest=dest,
        log_path=log_path,
        skip_md5=args.skip_md5,
        skip_verify=args.skip_verify,
        skip_post_install=args.no_post_install,
        allow_partial=args.allow_partial,
        verbose=args.verbose,
        echo=not args.quiet,
        overwrite=args.overwrite,
        max_memory=args.max_memory or default_max_memory(),
    )
    if args.dry_run:
        check_separate(pack.pack_dir, dest)
        print_dry_run(pack, tools, dest, options)
        return 0

    check_destination(pack.pack_dir, dest, overwrite=args.overwrite)
    return run_extract(pack, tools, options, bar)


def main(argv: Sequence[str] | None = None) -> int:
    """Entry point.

    Args:
        argv: Arguments without the program name; None reads ``sys.argv``.

    Returns:
        Process exit code: 0 success, 1 verification or extraction failure,
        2 environment or usage error, 3 failed after-unpack command, 130
        interrupted.
    """
    configure_logging()
    args = parse_args(argv)
    bar = ProgressBar(enabled=not args.no_progress and sys.stderr.isatty())

    try:
        # The unfit outside the sandbox passes the settings on as arguments.
        inside = bool(os.environ.get(SANDBOX_MARKER))
        settings = Settings() if inside else read_settings(CONFIG_DIR / SETTINGS_NAME)
        apply_settings(args, settings)
        code = run_mode(args, bar)
        if code == 0 and args.after_unpack:
            return run_after_unpack(args)
        return code
    except (UnfitError, OSError) as error:
        LOGGER.error("%s", error)
        return 2
    except KeyboardInterrupt:
        LOGGER.error("interrupted")
        return 130
    finally:
        if os.environ.get(SANDBOX_MARKER) and args.wine is not None:
            wait_for_wineserver(args.wine)


def interrupt_on_termination() -> None:
    """Turn SIGTERM and SIGHUP into KeyboardInterrupt so cleanup still runs.

    Without this, closing the terminal or ``kill`` ends unfit at once and the
    Wine process group it started keeps running in its own session. Inside
    the sandbox, Ctrl+C arrives from the unfit outside, which starts bwrap
    with it ignored, so it is turned back on.
    """

    def interrupt(signal_number: int, frame: object) -> None:
        raise KeyboardInterrupt

    for signal_number in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(signal_number, interrupt)
    if os.environ.get(SANDBOX_MARKER):
        signal.signal(signal.SIGINT, signal.default_int_handler)


def reap_as_init() -> None:
    """Keep PID 1 of the sandbox for reaping, and run unfit in a child.

    bwrap starts the run as PID 1 of its own PID namespace, so signals from
    the unfit outside reach it. Every orphaned process in the sandbox then
    becomes its child; Wine's server and services become orphans whenever a
    tool is done, and stay zombies until PID 1 waits for them. So this
    forks: the child returns and runs unfit, while PID 1 passes signals on
    to it, waits for every process that ends, and exits with the child's
    status.
    """
    child = os.fork()
    if child == 0:
        return

    def forward(number: int, frame: object) -> None:
        with contextlib.suppress(ProcessLookupError):
            os.kill(child, number)

    for number in SANDBOX_SIGNALS:
        signal.signal(number, forward)
    while True:
        try:
            ended, status = os.wait()
        except ChildProcessError:
            os._exit(1)
        if ended == child:
            code = os.waitstatus_to_exitcode(status)
            os._exit(128 - code if code < 0 else code)


if __name__ == "__main__":
    if os.environ.get(SANDBOX_MARKER) and os.getpid() == 1:
        reap_as_init()
    interrupt_on_termination()
    os.nice(LOWEST_PRIORITY)
    raise SystemExit(main())
