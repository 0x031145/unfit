# unfit

[![CI](https://github.com/0x031145/unfit/actions/workflows/ci.yml/badge.svg)](https://github.com/0x031145/unfit/actions/workflows/ci.yml)
![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-blue)
[![License: MIT](https://img.shields.io/badge/license-MIT-green)](LICENSE)

Unpack FitGirl and DODI repacks on Linux and macOS with one command: no
installer, no Wine commands to remember, and a check of every file at the end.

```sh
unfit "/path/to/Some Game [FitGirl Repack]/"
```

unfit checks your download, unpacks it with FitGirl's own decompressor under
Wine, rebuilds the files the installer would rebuild, and verifies the game
against the pack's checksum list. Your PC stays usable while it works, and on
Linux the pack's Windows programs run in a sandbox.

**Tested on a variety of packs, from 3 GB to 149 GB: all of them unpacked,
with every file intact.**

> [!NOTE]
> Good to know before you start:
>
> - unfit works with packs whose `setup.exe` is Inno Setup and ships
>   `unarc.dll` (FreeArc). Packs differ, so a new one can use a compression
>   method or a post-install step that unfit does not know yet. It then tells
>   you what is missing, and a
>   [bug report](https://github.com/0x031145/unfit/issues) helps to add it.
> - unfit gives you the game's files. Redistributables, registry entries and
>   shortcuts are up to you.
> - Keep the `.bin` files until the final check reports `0 bad, 0 missing`.
>   DODI packs come without checksums, so keep their `.doi` files until the
>   game runs.
>
> unfit is an unofficial project, not affiliated with FitGirl, DODI or
> fitgirl-extractor.

## Contents

- [Why unfit exists](#why-unfit-exists)
- [Features](#features)
- [Requirements](#requirements)
- [Installation](#installation)
- [Usage](#usage)
- [Optional volumes](#optional-volumes)
- [Settings file](#settings-file)
- [After-unpack commands](#after-unpack-commands)
- [Memory and priority](#memory-and-priority)
- [Sandbox](#sandbox)
- [How it works](#how-it-works)
- [Troubleshooting](#troubleshooting)
- [Limitations](#limitations)
- [Development and tests](#development-and-tests)
- [Contributing](#contributing)
- [Credits](#credits)
- [License](#license)

## Why unfit exists

FitGirl `.bin` volumes are FreeArc archives produced by **FitGirl's own
modified FreeArc** (`unarc.dll`, shipped inside `setup.exe`). Stock `unarc`
builds fine on Linux but rejects them with
`ERROR: archive structure corrupted (descriptor failed CRC check)`, because
the block checksums do not follow stock FreeArc conventions. The payloads are
still ordinary data, so the only way to unpack them is FitGirl's own DLL,
driven by [`pisek/fitgirl-extractor`](https://github.com/pisek/fitgirl-extractor):
it unpacks `setup.exe` with innoextract, patches the CLS shared-memory
namespace mismatch, and calls `FreeArcExtract` in a worker process under
Wine.

unfit builds on that extractor and takes care of everything around it:
checksums, free space, paths `unarc.dll` cannot represent, decompressors that
one volume ships for another, and the files the installer rebuilds after
unpacking, which a game often needs to start. It is one command, and at the
end you know whether every file is right.

## Features

- Hashes the `.bin` volumes against `MD5/fitgirl-bins.md5` **once** (a 20 GB
  volume takes under a minute) and tells the extractor to skip its own check.
- Skips missing optional volumes (`fg-optional-*`, `fg-selective-*`); with
  `--allow-partial`, also damaged or missing required ones.
- Unpacks only the languages and extras you want, when a pack has
  [optional volumes](#optional-volumes) for them.
- Checks free space against the real unpacked size before writing 20+ GB,
  and paths against what `unarc.dll` can represent.
- Keeps its own Wine prefix, silences Wine's diagnostics, and shows progress
  from the destination's growth.
- Unpacks DODI packs (`*.doi`) the same way.
- Unpacks volumes that hold a decompressor for the others first, as the
  installer does, and fills in the thread counts the installer would.
- Repairs files that unpacked into the wrong folder.
- Replays the pack's post-install scripts and the rebuild commands in its
  install script, without handing anything to `cmd.exe`, and undoes a failed
  step.
- Verifies every file of the game against `_Redist/fitgirl.md5`, up to eight
  files at a time.
- Keeps the whole run within 75% of the RAM, or [a limit you
  choose](#memory-and-priority), at the lowest CPU and disk priority.
- Runs the pack's Windows programs in a [bubblewrap sandbox](#sandbox) on
  Linux.
- Runs [your own commands](#after-unpack-commands) on the finished game, such
  as a virus scan.

## Requirements

- Linux or macOS, Python 3.10+ (standard library only).
- Wine with WoW64 support:
  - **Linux**: any Wine works; a Proton build is detected automatically
    (`~/.steam/steam/steamapps/common/Proton*`). On Fedora, Proton
    Experimental from Steam is enough, with no system Wine.
  - **macOS**: Homebrew `wine-stable` or Heroic's `Wine-11.18`
    (`~/Library/Application Support/heroic/tools/wine/...`) is detected
    automatically. On Apple Silicon, Rosetta 2 is required as well. When
    Heroic has several builds, plain Wine is preferred over `-DXMT` variants
    (a rendering layer for games).
  - `--wine` or `$UNFIT_WINE` picks another one. It must be an executable
    file; unfit does not fall back to another Wine.
- `fitgirl-extractor.exe` v0.2.1, which unfit downloads on first use and
  checks against a pinned SHA-256.
- `bubblewrap` (`bwrap`) on Linux, for the [sandbox](#sandbox). Without it,
  unfit warns and runs the pack's programs unsandboxed.
- A systemd user session on Linux, to hold the whole run to its
  [memory limit](#memory-and-priority). Without it, only the decompressors
  are limited.
- `xdelta3`, only for packs whose post-install scripts apply xdelta patches.
- `innoextract`, only for packs whose install script rebuilds or unpacks
  files after the volumes (see
  [Install-script commands](#install-script-commands)).

## Installation

1. Install the tools:

   ```sh
   sudo dnf install bubblewrap xdelta innoextract       # Fedora
   sudo apt install bubblewrap xdelta3 innoextract      # Debian, Ubuntu
   brew install xdelta innoextract                      # macOS
   ```

   and Wine, if you do not use Proton (see [Requirements](#requirements)).

2. Get unfit and put it on your `PATH`; it is a single Python file:

   ```sh
   git clone https://github.com/0x031145/unfit.git
   ln -sf "$PWD/unfit/unfit.py" ~/.local/bin/unfit
   ```

3. Check that it starts:

   ```sh
   unfit --version
   ```

## Usage

```
unfit PACK_DIR [-d DEST]        verify .bin volumes (FitGirl), then unpack
unfit --check PACK_DIR          verify .bin volumes only (FitGirl)
unfit --list PACK_DIR           list archive contents
unfit --finish PACK_DIR -d DIR  replay post-install steps on an unpacked DIR
unfit --finish DIR              same, without the commands in setup.exe
```

### Examples

Unpack into `~/Games/Some Game` (the pack's name without its `[tag]`):

```sh
unfit "Some Game [FitGirl Repack]"
```

Check a download before unpacking it, then unpack somewhere else:

```sh
unfit --check "Some Game [FitGirl Repack]"
unfit "Some Game [FitGirl Repack]" -d "/mnt/games/Some Game"
```

Unpack although a required volume is damaged; the final check lists the
files that came from it:

```sh
unfit "Some Game [FitGirl Repack]" --allow-partial
```

Leave out the languages you do not play in, and the bonus soundtrack:

```sh
unfit "Some Game [FitGirl Repack]" --languages english --skip-optional bonus
```

Use less memory, as a share of the RAM or as an amount:

```sh
unfit "Some Game [FitGirl Repack]" --max-memory 50%
unfit "Some Game [FitGirl Repack]" --max-memory 8G
```

Finish a game after installing a tool unfit asked for (`innoextract`,
`xdelta3`):

```sh
unfit --finish "Some Game [FitGirl Repack]" -d ~/"Games/Some Game"
```

A run looks like this:

```
unfit: using /usr/bin/wine (wine-11.0)
  fg-01.bin: ok
  fg-02.bin: ok
bins: 2 ok, 0 bad, 0 missing
unpacking 2 volume(s), 23.41 GiB into /home/user/Games/Some Game
==> Unpacking fg-01.bin
...
verified 1843 files: 1843 ok, 0 bad, 0 missing
note: _Redist installers, registry entries and shortcuts are not applied - run the redistributables if the game needs them
done: 2 of 2 volume(s) unpacked, 1843 files verified
```

The last line tells how the run went: `done:` when everything worked, or
`failed:` with what went wrong and where the log is. If the extractor reports
a volume as failed or corrupted along the way, let unfit finish: it can often
unpack that volume on a second attempt (see [How it works](#how-it-works)),
and the last line then says `needed a retry`.

### Options

| Option | Meaning |
| --- | --- |
| `-d, --dest DIR` | destination (default `~/Games/<pack name without the [tag]>`; the [settings file](#settings-file) can name another folder than `~/Games`) |
| `--check` | hash the `.bin` volumes against the manifest, extract nothing |
| `--list` | ask the extractor for the archive listing |
| `--skip-md5` | skip volume verification (trusts the files) |
| `--skip-verify` | skip the post-extraction verification |
| `--no-post-install` | do not replay `work\build*.bat` or the install-script commands; with `--finish`, only verify |
| `--finish` | work on an already unpacked folder: repair, replay post-install steps, verify. With `-d DIR`, the argument is the pack folder (its `setup.exe` is read for install-script commands) and `DIR` the unpacked folder |
| `--overwrite` | allow a non-empty destination; what was already there is never cleaned up as installer leftovers |
| `--allow-partial` | skip damaged or missing required volumes instead of aborting (missing optional volumes are always skipped) |
| `--languages NAMES` | skip optional volumes that are only for other languages, e.g. `english,japanese`; default `all`, see [Optional volumes](#optional-volumes) |
| `--skip-optional NAMES` | skip optional volumes by a part of their name, e.g. `bonus,german-vo`, or `all` of them; default `none` |
| `--max-memory LIMIT` | most memory the whole run may use: a share of the RAM (`60%`) or an amount (`8G`); default `75%`, see [Memory and priority](#memory-and-priority) |
| `--after-unpack COMMAND` | run a shell command in the game folder after a successful run, instead of those in the settings file; can be repeated, see [After-unpack commands](#after-unpack-commands) |
| `--no-after-unpack` | do not run the after-unpack commands of the settings file |
| `--extractor PATH` | use another `fitgirl-extractor.exe` |
| `--wine PATH` | use another Wine binary |
| `--no-sandbox` | run without the bubblewrap sandbox, and without the warning where there is none |
| `--no-progress` | no progress line (useful in logs) |
| `-q, --quiet` | hide extractor output; unfit's own lines still print |
| `-v, --verbose` | ask the extractor for per-file detail |
| `--dry-run` | print the commands that would run |
| `--version` | print unfit's and the extractor's versions |

`--check`, `--list`, `--finish` and `--dry-run` exclude each other, as do
`-q` and `-v`.

### Environment variables

| Variable | Meaning |
| --- | --- |
| `UNFIT_WINE` | Wine binary, like `--wine` |
| `UNFIT_EXTRACTOR` | `fitgirl-extractor.exe`, like `--extractor` |
| `UNFIT_DATA_DIR` | folder for the extractor and the Wine prefix |
| `UNFIT_STATE_DIR` | folder for logs and staging folders |
| `UNFIT_CONFIG_DIR` | folder of the [settings file](#settings-file) |

### Files

| What | Linux | macOS |
| --- | --- | --- |
| extractor and Wine prefix (`wineprefix/`) | `~/.local/share/unfit/` | `~/Library/Application Support/unfit/` |
| [settings file](#settings-file) (`settings.ini`), if you make one | `~/.config/unfit/` | `~/Library/Application Support/unfit/` |
| one log per run, and one for its [after-unpack commands](#after-unpack-commands) (`logs/`), and staging folders (`staging/`) | `~/.local/state/unfit/` | `~/Library/Logs/unfit/` |

### Exit codes

| Code | Meaning |
| --- | --- |
| `0` | success, including repaired layouts |
| `1` | a volume or file failed verification, or unpacking failed |
| `2` | environment or usage error, e.g. a missing tool or a mistake in the settings file |
| `3` | the game unpacked fine, but an [after-unpack command](#after-unpack-commands) failed |
| `130` | interrupted |

## Optional volumes

Many FitGirl packs have volumes you can do without, such as
`fg-optional-german-vo.bin` (voice-overs), `fg-selective-french.bin`
(languages) and `fg-optional-bonus-soundtrack.bin`. You can leave them out of
the download. Of those in the pack folder, unfit unpacks all, unless you
choose:

- `--languages english,japanese` skips the volumes that are only for other
  languages. Volumes without a language in their name are not affected.
  `mexican` and `brazilian` are languages of their own, as in the file names.
- `--skip-optional bonus,german-vo` skips the volumes with these words in
  their name, whatever `--languages` says.

Both can go into the [settings file](#settings-file), so you set them once.
An optional volume can also switch a game to its language, so skipping the
others helps when a game starts in the wrong one.

Good to know:

- A game needs at least one of its `fg-selective-*` languages. When none of
  those in the pack folder is in `--languages`, unfit keeps them all and says
  so.
- Skipped volumes are not hashed either, so a damaged one does not matter.
- When you run `--finish` with the pack folder, give the same options again.
- To add a skipped volume later, unpack the pack again.

## Settings file

Options you would otherwise type every time can go into
`~/.config/unfit/settings.ini` (on macOS
`~/Library/Application Support/unfit/settings.ini`). The file is optional, and
unfit never creates or changes it. Every setting is optional too:

```ini
[defaults]
games-dir = /mnt/games
max-memory = 60%
wine = ~/wine/bin/wine
languages = english, japanese
skip-optional = bonus, credits
```

| Setting | Meaning |
| --- | --- |
| `games-dir` | folder that games are unpacked into, each in a folder with the pack's name; default `~/Games` |
| `max-memory` | like `--max-memory` |
| `wine` | like `--wine` |
| `languages` | like `--languages` |
| `skip-optional` | like `--skip-optional` |

A `[hooks]` section holds the
[after-unpack commands](#after-unpack-commands).

Paths are full paths or start with `~`. The command line goes first, then
the [environment variables](#environment-variables), then the settings file.
Comments go on a line of their own, starting with `#` or `;`.

An unknown section or setting, or a value unfit cannot use, stops the run
before anything is unpacked. The pack's programs cannot see the file in the
[sandbox](#sandbox).

## After-unpack commands

unfit can run your own commands when a game is ready, for example a virus
scan. Put them in the [settings file](#settings-file):

```ini
[hooks]
after-unpack = clamscan -r -i --max-filesize=2000M --max-scansize=2000M .
```

Several commands go below the name, each on an indented line:

```ini
[hooks]
after-unpack =
    clamscan -r -i --max-filesize=2000M --max-scansize=2000M .
    notify-send "unfit" "Game unpacked and scanned"
```

`--after-unpack COMMAND` replaces the whole list for one run, and
`--no-after-unpack` skips it.

- The commands run after a successful unpack or `--finish`, so not when
  something failed, and not with `--check` or `--list`. `--dry-run` prints
  them.
- Each line runs in its own `sh`, in the game folder, which also holds the
  pack's files: call your own scripts by their full path.
- `$UNFIT_DEST` is the game folder and `$UNFIT_PACK` the pack folder (not set
  with `--finish DIR` alone). Put them in double quotes.
- What they print is shown, and kept in a log of its own, named in unfit's last
  line (see [Files](#files)). Since it goes through that file, some programs
  leave out colours and progress bars.
- The first command that fails stops the ones after it, and unfit exits with
  code `3`. Add `|| true` to a command that may fail.
- A command cannot continue on the next line with `\`; put a long one in a
  script.
- Ctrl+C and `kill` stop the running command with everything it started, and
  skip the rest. The game stays as it is.
- They run outside the [sandbox](#sandbox) and the memory limit, with your
  own rights, at the same low priority as the rest of the run.

ClamAV skips files over 100 MB by default and counts them as clean, hence the
two limits above. It cannot scan files over 2 GB, so large game archives are
always skipped.

## Memory and priority

Repacks are made to use the whole PC: their `CLS.ini` typically lets one
decompressor take 75% of the RAM, and the other programs in the chain, such
as xtool, come on top of that. unfit keeps the whole run within 75% of the
RAM instead, or within what `--max-memory` says (`60%`, `8G`):

- with a limit of 16 GiB or more, it lowers `MaxMemoryUsage` in `CLS.ini` to
  at most a third of the limit, which leaves the rest to programs without such a
  setting;
- with a lower limit, it writes the values that the installer's own option
  for PCs with little memory ("Limit installer to 4 GB of RAM usage") would
  write into `CLS.ini` and `arc.ini`, read from `setup.exe`, and gives xtool
  four threads. It keeps the program a pack names, where the installer's
  option can name another xtool. That takes longer, but fits PCs with little
  memory. A pack without that option gets the one-third rule;
- it runs the sandbox in a systemd scope with that limit (`MemoryMax`).
  When the programs need more anyway, the kernel ends one of them instead of
  freezing the PC or closing other programs, and unfit says so.

The run also gets the lowest CPU and disk priority, so other programs go
first and you can keep using the PC. Files that are only cached do not count
as used, although some monitors show them. Without a systemd user session,
with `--no-sandbox` and on macOS, only those settings are limited, and the
total can go over the limit.

## Sandbox

A repack is a set of Windows programs from the internet: `unarc.dll` and its
decompressors, and the helpers its scripts call. On Linux, unfit runs
everything that touches the pack inside a
[bubblewrap](https://github.com/containers/bubblewrap) sandbox: unfit starts
itself again in it, and Wine, `innoextract` and `xdelta3` run there too. In
the sandbox:

- only the destination, unfit's Wine prefix and its state folder (logs and
  staging) can be written; the pack is read-only;
- of the home folder, only those folders and, read-only, Wine, Python and
  the extractor are visible; `/tmp` is private;
- there is no network, and other processes are not visible;
- only a few variables (locale, `PATH`, `WINE*`, `UNFIT_*`) are passed on,
  so tokens in the environment stay outside;
- the sandbox has its own session, so it cannot type into the terminal.

The extractor is downloaded before the sandbox starts, including for
`--finish`. `--check` and `--dry-run` start no Wine and run unsandboxed.
Ctrl+C and `kill` reach the sandboxed run, which stops Wine and cleans up
as usual.

When `bwrap` is missing or the system does not allow it (no unprivileged
user namespaces), and on macOS, unfit warns and runs unsandboxed;
`--no-sandbox` does that without the warning.

## How it works

1. Finds `setup.exe`, the `fg-*.bin` volumes and `MD5/*.md5`, or, for a DODI
   pack, the `*.doi` volumes (see [DODI packs](#dodi-packs)).
2. Stops when `setup.exe`, the checksum list or a required volume is
   missing, naming every missing file, and then hashes each present volume.
   Missing `fg-selective-*` and `fg-optional-*` volumes are ignored (optional
   downloads), and so are those you [skip](#optional-volumes). Missing or damaged required volumes abort unless
   `--allow-partial` is set, in which case they are passed to the extractor
   as `--exclude` and the final check reports the files that came from them.
   DODI packs skip this step.
3. Runs `fitgirl-extractor --list` to learn the exact unpacked size, creates
   the destination, then checks free space.
4. Unpacks with `--skip-bin-check --skip-verify`, streaming the extractor's
   output and logging it (see [Files](#files)). Thread counts that `arc.ini`
   needs are filled in before the first volume starts (below).
5. Retries every volume that failed once, with the tools and thread counts it
   may have missed (below). That also helps when a decompressor crashed at
   random, which happens under Wine.
6. Repairs the layout, replays post-install scripts and install-script
   commands (all below).
7. Verifies the result against `_Redist/fitgirl.md5`, hashing up to eight
   files at a time.

### DODI packs

DODI repacks ship `setup.exe` (Inno Setup, with `unarc.dll` and the `cls-*`
decompressors) and `data1.doi`, `data2.doi`, ... These are FreeArc archives
like FitGirl's volumes, and the install script unpacks each one straight into
the game folder. fitgirl-extractor only picks up `*.bin` archives, so unfit
links `setup.exe` and each volume as `<name>.bin` into a per-run staging
folder, hands that folder to the extractor, and removes it afterwards. The
`.doi` files are only read.

DODI packs carry no MD5 lists: `--check` exits with code `2`, volume hashing
and the final check are skipped, and FreeArc's own CRC checks while unpacking
are the only integrity check. Extractor messages name the volumes by their
linked `.bin` names (`data1.bin`).

### Layout repair

FitGirl's `setup.exe` normally moves the unpacked payload into place as part
of its install script (`games\<name>.nup`). Skip the installer and the file
lands in the destination root, so a naive check reports
`40 ok, 0 bad, 1 missing`. unfit finds such files, confirms their MD5
matches the manifest entry, moves them to the recorded path (or copies one
that two entries need), and verifies again, so that repack ends with
`41 ok, 0 bad, 0 missing` and exit code `0`. A file the manifest lists where
it is stays there.

### Installer tools in a volume

Some packs ship an external decompressor in a volume of its own and run it
by a relative path from `arc.ini`, for example a small volume holding
`tools\xtool.exe` while the main volume is unpacked with:

```ini
[External compressor:example]
unpackcmd = tools\xtool.exe decode -t100p - - <stdin> <stdout>
```

The installer unpacks that volume into its temp folder first. The extractor
unpacks every volume into the game folder in name order, and runs `unarc.dll`
from a temp folder it recreates on every run, so on its own it fails on the
main volume with `archive data corrupted (decompression fails)`.

A pack can also name the program with no folder at all, for example
`unpackcmd = rpf.exe -t100p -m4g <stdin> <stdout>`, with `rpf.exe` shipped in
one of the volumes and unpacked into the root of the game folder.

unfit reads in `setup.exe` which volumes the installer unpacks into its temp
folder before the first one that goes into the game folder. It:

1. unpacks those volumes first (`--only`), and copies `arc.ini` out of the
   extractor's work folder when the first one starts,
2. looks for unpacked folders that `arc.ini` runs tools from, and programs it
   runs by bare name, that `_Redist/fitgirl.md5` does not list as game files,
3. puts them and a copy of `fitgirl-extractor.exe` into `DEST/.unfit-tools/`
   (Wine looks for a relative program name like `tools\xtool.exe` or `rpf.exe`
   in the running exe's folder first),
4. unpacks the other volumes with that copy (`--exclude`),
5. removes `.unfit-tools/` and, once everything unpacked, the tool folders
   and programs from the game folder, where the installer never puts them.

When `setup.exe` does not tell the order, all volumes are unpacked in name
order. If one fails and another one held such tools, unfit does steps 2 and 3
then and unpacks each failed volume again.

### Thread counts in arc.ini

Before unpacking, some install scripts run `{tmp}\fnr.exe arc.ini fgrplc -1`,
which writes the number of CPU threads minus one over every `fgrplc` in
`arc.ini`, for example in `unpackcmd = bzip3.exe -dc -j fgrplc - -`. The
extractor fills in only `{app}`, `{tmp}` and `{src}`, so a volume that needs
such a decompressor fails with `archive data corrupted (decompression fails)`
(the next stage, e.g. srep, then reports `Not an SREP compressed file`).

When the install script runs `fnr.exe` like that, unfit fills in the count
itself, in the extractor's prepared tools folder (`DEST/.fgtmp/setup/tmp`).
The extractor is done with `arc.ini` when it logs the first line after
`Unpacking installer files`, and each volume is unpacked by a new process
that reads the file again, so the count is there before the first volume
starts.

The extractor does not wait for this, so there is a second line of defence:
unfit copies the tools folder as soon as the first volume starts. If volumes
fail in a pack with such a count, it puts the copy back where the extractor
had it, with the count filled in, and unpacks each failed volume again with
the extractor's `--worker` mode, which runs `unarc.dll` on one archive with a
given tools folder and `arc.ini`. That mode is internal to
fitgirl-extractor; unfit uses the pinned version only.

### Post-install scripts

Some repacks store data in a smaller form and rebuild it after unpacking,
with batch scripts in `work\work\build*.bat`. A typical set ships video files
packed plus an xdelta patch each, and leaves the regions those files occupy
inside a game archive zeroed:

| Step | What it does |
| --- | --- |
| first script | `run.exe` runs every line of a command list: `fgpack.exe` unpacks a file, `x.exe` (xdelta3) patches it back to the original |
| second script | `raw.exe` copies each file into the archive at a fixed offset |
| last script | deletes a placeholder file |

Without these steps the rebuilt files and the archive fail verification.
unfit replays them after unpacking, and it does **not** hand the scripts to
`cmd.exe`. It parses them and accepts only commands it knows:

- `fgpack.exe IN OUT`, `fgpack4.exe IN OUT`, `fgpack.exe c IN OUT [N...]`
  and `fgpack3.exe d IN HEADER OUT`: run under Wine, from the pack's `work`
  folder; an OUT left by an interrupted run is moved aside first
- `fgpack2.exe x ARCHIVE` (7-Zip with the pack's codecs): runs under Wine in
  an empty scratch folder; each file it unpacks then replaces its namesake
  in the working folder (links are refused)
- `x5.exe`, `x2.exe` and the other helpers of
  [Install-script commands](#install-script-commands)
- `x.exe -d -s SRC PATCH OUT`: run as the native `xdelta3`
- `raw.exe IN OUT [-ioff=N] [-ilen=N] [-ooff=N]`: done in Python, writes
  into OUT without truncating it
- `run.exe ... LIST ...`: the list's command chains run in parallel (half the
  CPU threads)
- `del`, `move` and `copy /b A+B+... [OUT]`: done in Python; deleted and
  replaced files are moved aside and removed only after their chain succeeds
- labels, `goto`, lines that are only `if [not] exist FILE goto LABEL`,
  `countdown.exe` and `echo` markers only sync scripts that the installer
  starts together, so they are skipped (unfit runs the scripts one after
  another)

Anything else (other programs, absolute paths, `..`, `%` variables, and `&`,
`|`, `<`, `>` or `^` outside quotes) stops the replay **before** anything
runs, and the files stay as unpacked. Most scripts never name their working
folder, so unfit uses the one folder that holds every input a chain reads
(names match case-insensitively, as on Windows). Two candidate folders count
as an error. Wildcards (in the files `del` removes and `copy` reads) are
only accepted in scripts that the install script starts in a folder it
names, see below: in a folder guessed from the inputs, a pattern could match
the wrong files. Chains whose inputs are already gone count as skipped. The scripts and tools in `work\` stay until the game
verifies clean (`0 bad, 0 missing`), so `unfit --finish DIR` can replay them
after a failure; then the folder is removed, as the installer removes its
temp folder (it stays if `fitgirl.md5` lists a file in it).

If a chain fails, the run stops and later scripts do not run. The failed
chain is undone: every file it deleted, moved or overwrote is put back, so
`unfit --finish` runs it again. Each chain keeps a journal of those changes
in `DIR/.unfit-trash/`; if unfit is killed in the middle of a chain, the
next run undoes it from the journal before it plans anything.

### Install-script commands

Other repacks rebuild files from the install script itself. After unpacking
some volumes into a game subfolder, its `[Code]` section runs helpers it
carries in `{tmp}`, for example:

```
cd {app}\Game\Content\Paks
{tmp}\x5.exe -s-2g 1.fgpack archive.pak.x5 archive.pak && del 1.fgpack archive.pak.x5
{tmp}\x5.exe -s-2g 2.fgpack archive.pak.x2d_a.x5 archive.pak.x2d_a && del ...
{tmp}\x2n.exe archive.pak archive.pak.x2d_a archive.pak.x2m_a && del ...
```

`x5.exe` is HDiffPatch's `hpatchz` (OLD + DIFF gives NEW); `x2n.exe` patches
extra data into the archive in place. The extractor puts the inputs in the
game root and never runs these commands, so the archive is simply missing.

Some scripts go further: they rebuild sound banks, unpack a rebuilt archive
into a folder of its own, then tidy up:

```
cd {app}\Game\Audio
{tmp}\_Redist\builder.exe Music.bnk && del Music.bnk.map && del Music.bnk.sml && rd /q /s inner
{tmp}\x5.exe -s-1g 000.fgpack Speech.fgpack.x5 Speech.fgpack && del Speech.fgpack.x5
unarc.dll: unpack {app}\Game\Audio\Speech.fgpack into {app}\Game\Audio\Speech\
del *.fgpack
cd {app}\_Redist
copy /b fitgirl.md5+*.addon && del *.addon
```

`builder.exe` joins `NAME.sml` with the pieces `NAME.map` lists (in
`inner\`) into `NAME`. The `copy` adds the checksums of the optional volumes'
files to `fitgirl.md5`, so they are verified too.

Others patch archives in place, write a folder back into an archive, patch
whole folders, and start the pack's `build*.bat` scripts in a folder they
name, between the other steps:

```
cd {app}\Game\Paks
{tmp}\work\build01.bat
{tmp}\work\fgpack.exe -w -r Patch.pak DLC.pak DLC && rd /q /s DLC && del Patch.pak
{tmp}\x2.exe DLC.pak DLC.pak.x2 && del DLC.pak.x2
{tmp}\x5.exe 001.pak 001.pak.x5 001.pak_ && del 001.pak.x5 && move 001.pak_ 001.pak
{tmp}\x5n.exe -s-2g -f . data.x5n . && del data.x5n
```

`x2.exe` patches its target in place; `fgpack.exe -w -r` (QuickBMS) writes
the files of a folder back into an archive as a script describes it;
`x5n.exe` is `hpatchz` with folder support, patching a folder in place
(`-f . DIFF .`) or into a new folder (`. DIFF new`).

Some also move rebuilt archives into folders with a batch file from a
volume, then copy the archives' last parts in at fixed offsets:

```
cd {app}
{tmp}\work\build01.bat
call {tmp}\mover.bat              (md "dlc\one\", move "one.pak" "dlc\one\data.pak", ...)
{tmp}\work\raw.exe "dlc\one\tail.pak" "dlc\one\data.pak" -ioff=0 -ooff=N && del "dlc\one\tail.pak"
```

unfit reads the compiled script from `setup.exe` without running it: it
decodes the setup header (LZMA, with Inno Setup's chunk checksums) and walks
the script's string literals, which are stored in program order. It
recognises these shapes:

| Shape | Literals | Accepted |
| --- | --- | --- |
| helper | `{app}\FOLDER\`, `/C `, `{tmp}\[SUB\]TOOL`, `ARGS`, `{cmd}` | `x5.exe` (options `-m`, `-s[-SIZE]`), `x5n.exe` (also `-f`), `x2n.exe` (three files), `x2.exe` (two files), `builder.exe` (one file), `fgpack.exe -w -r SCRIPT ARCHIVE DIR`, `raw.exe`, and the `fgpack*.exe` forms of [Post-install scripts](#post-install-scripts), each optionally followed by `del`, `rd` and `move` |
| command | `{app}\FOLDER\`, `/C `, `COMMANDS`, `{cmd}` | `del` (`/q`, `/f`), `rd` (`/s`, `/q`), `md`, `copy` (`/b`, `/y`), `move` (`/y`), joined by `&&` |
| build script | `{app}\FOLDER\`, `{tmp}\work\buildNN.bat` | the pack's script, run in `FOLDER` at this point |
| batch call | `{app}\FOLDER\`, `/C call `, `{tmp}\NAME.bat`, `{cmd}` | a batch file from a `{tmp}` volume; each line a command as above (`@`, `pause` and comments are dropped, `exit` ends it, labels and `goto` are not supported) |
| archive | `{tmp}\arc.ini`, `{tmp}\unarc.dll`, `{app}\FOLDER\`, `{app}\ARCHIVE` | archives in the game folder |
| volume | `{tmp}\arc.ini`, `{tmp}\unarc.dll`, `{app}\FOLDER\` or `[BASE,] {tmp}\`, `{src}\VOLUME.bin` | the extractor already unpacked it; see below |

Wildcards are accepted only in the last part of the files `del` removes,
`copy` reads and `move` moves into a folder, so they stay inside `FOLDER`.
They follow `cmd.exe` rules: only `*` and `?` are special, and `*.*` also
matches names without an extension. Inno constants, `..`, absolute paths or
other programs in `ARGS` stop the replay before anything runs. Tools that
only work on the installer's temp files are not replayed (`fnr.exe`, see
[Thread counts in arc.ini](#thread-counts-in-arcini)); other tools and
commands run in the game folder are reported.

A helper comes from `setup.exe` when the installer carries it, otherwise from
the pack's `work` folder (`{tmp}\work\fgpack.exe`, unpacked from a volume).
A volume the script unpacks into `{tmp}` with a BASE folder maps `{tmp}\NAME`
to `BASE\NAME` in the game folder, where the extractor put it; that is where
batch files are looked for.

For each command, in order:

1. inputs are looked for in `FOLDER`, then in the root; inputs in the root
   are moved into `FOLDER`, where the installer would have unpacked them
   (wildcard inputs only in `FOLDER`),
2. if an input is missing (the command already ran, or an optional volume
   was not unpacked), the command is skipped; so is a `del`/`rd` that finds
   nothing to remove and an `md` whose folder exists,
3. otherwise the helper, unpacked from `setup.exe` with `innoextract` into
   `DEST/.unfit-tools/`, runs under Wine in `FOLDER`. An output left by an
   interrupted run is moved aside first, because `hpatchz` refuses to
   overwrite it and a half-built bank is useless. Tools that change a file
   in place (`x2.exe`, `x2n.exe`, `fgpack.exe -w -r`) work on a copy (a
   reflink on btrfs and XFS) that replaces the file only when the tool
   succeeds, so an interrupted run can repeat. `x5n.exe -f` patches a whole
   folder in place, which cannot be undone: if it fails, unpack the game
   again. `del` and `rd` work as in the scripts above; `md`, `copy` and
   `move` are done in Python, and `move` replaces its target. A folder `md`
   creates is removed again when its chain fails.

An archive is unpacked with the extractor: it is linked as a volume next to
`setup.exe` in a staging folder, unpacked into `DEST/.unfit-unpack/`, and its
files are moved into `FOLDER`. The extractor also copies the installer's own
files (`_Redist\...`) into every destination; those are left out, using the
list `innoextract --list` gives. The archive is then deleted, as the
installer's unpacker does. A missing archive is skipped.

A batch call runs only the lines that still have something to do, so it can
be replayed again after a failure. A failing command or line is undone as
described under [Post-install scripts](#post-install-scripts).

Volumes are the extractor's job, with one exception. Some packs ship one file
under the same name in several volumes, e.g. an `inner.x5n` patch per
optional voice-over language, and apply each right after unpacking its
volume. The extractor unpacks all volumes up front, so only the last copy is
left. When the commands after two or more volumes read and then delete the
same file and it is still there, unfit unpacks each of those volumes again, the same way as an
archive, right before its commands. The commands of such a volume that is
not in the pack are skipped.

Once the game verifies clean, the folders of the `{tmp}` volumes are removed
from the game folder, like the `work` folder above.

## Troubleshooting

**A tool is missing.** unfit names it and exits with code `2`. A missing
`xdelta3` or `innoextract` is noticed after unpacking, when the post-install
steps are read: install it, then run `unfit --finish PACK_DIR -d DEST` to
replay them. `unfit --finish DIR` alone cannot read the installer, so use
the form with the pack folder on a game unpacked by an older unfit.

**Every compressed volume fails with
`archive data corrupted (decompression fails)`.** Check whether
`NoDefaultCurrentDirectoryInExePath` is set. Some tools, such as AI coding
agents, set it in the shells they start, and Wine passes it on: Windows
programs then no longer find executables in the current folder, and
`unarc.dll` starts its decompressors (`cls-srep_x64.exe`, ...) that way.
unfit removes it from the environment it gives Wine; unset it yourself when
running `fitgirl-extractor.exe` or other FreeArc tools under Wine by hand.

**`a program was stopped because the run reached its memory limit`.** The
pack needs more memory than the run may use, so one of its programs was
ended and its volume failed. Allow more with `--max-memory`, for example
`--max-memory 90%`, and close other programs first. On a PC with 16 GB of
RAM or less, also make sure there is swap space: FitGirl advises 8 GB of it
with 4 GB of RAM, and 16 GB with 8 or 16 GB of RAM. See
[Memory and priority](#memory-and-priority).

**The final check reports bad or missing files.** The log of the run (see
[Files](#files)) has the extractor's full output. Files from optional
volumes you left out can be listed as missing; see
[Limitations](#limitations).

**unfit warns that Wine runs without a sandbox.** Install bubblewrap, or
allow unprivileged user namespaces, or pass `--no-sandbox` to accept running
unsandboxed. A Wine wrapper script outside the system folders may not find
its real Wine in the sandbox; point `--wine` at the Wine binary itself.

## Limitations

- unfit does not run the repack's other install steps: redistributables in
  `_Redist\` (e.g. `vc_redist.x64.exe`), registry entries or shortcuts.
  Install the redistributables into the game's Wine prefix if the launcher
  needs them.
- Post-install steps that use commands other than the ones listed above are
  reported and not replayed.
- `build*.bat` scripts are replayed line by line, as `cmd.exe` runs them,
  and each line is undone on its own. If unfit is killed right after a line
  that changes a file in place (`copy /b A+B`, `x2.exe`, a `move` over the
  original) and before the next line deletes that line's input, the next
  `--finish` applies the change again and the file fails verification;
  unpack the game again then.
- When an optional volume is left out, its files' checksums may still be
  added to `fitgirl.md5` (`copy /b fitgirl.md5+*.addon`): the extractor
  copies every `.addon` list the installer carries, whichever parts are
  present. unfit takes a list out again when none of its files is there,
  unless it is named after a volume that was unpacked. Files of a left-out
  volume that the pack lists in any other way are still reported missing.
- Install-script commands are only found in Inno Setup 5.1.5+ installers
  whose loader table and setup header have the layout described above.
- Paths must be representable in Windows-1252 (basically ASCII), and only
  repacks whose `setup.exe` ships `unarc.dll` are supported.

## Development and tests

The project uses [uv](https://docs.astral.sh/uv/) for its development tools;
unfit itself needs nothing beyond Python.

```sh
uv run pytest                 # unit and end-to-end tests
uv run ruff format . && uv run ruff check .
uv run mypy --strict          # unfit.py and tests/
```

The end-to-end tests run unfit's whole flow against fake Wine binaries
(small Python scripts), so they need neither Wine nor a real pack. The
sandbox tests run through bubblewrap when it is installed and are skipped
otherwise. CI runs the linters, and the tests on Linux and macOS with
Python 3.10 and 3.14, and reports coverage.

## Contributing

Bug reports are most useful with the log of the failing run (see
[Files](#files)) and the name of the pack. A pull request should keep
`pytest`, `ruff` and `mypy --strict` passing and add a test for the change;
the existing tests show how to fake a pack and Wine.

## Credits

- [fitgirl-extractor](https://github.com/pisek/fitgirl-extractor) by pisek,
  which does the actual unpacking.
- FreeArc by Bulat Ziganshin, whose `unarc.dll` the packs ship.
- [innoextract](https://constexpr.org/innoextract/),
  [xdelta](https://github.com/jmacd/xdelta),
  [HDiffPatch](https://github.com/sisong/HDiffPatch),
  [QuickBMS](https://aluigi.altervista.org/quickbms.htm) and
  [bubblewrap](https://github.com/containers/bubblewrap), which unfit runs or
  whose formats it replays.

## License

[MIT](LICENSE)
