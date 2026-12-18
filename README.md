# unfit

Verify and unpack FitGirl and DODI repacks on Linux and macOS, without
remembering the Wine incantation.

> [!CAUTION]
> unfit does not work with every repack. It has been tested on a handful of
> packs only, and is unofficial: not affiliated with FitGirl, DODI or
> fitgirl-extractor.
>
> - Only packs whose `setup.exe` is Inno Setup and ships `unarc.dll` (FreeArc)
>   can be unpacked. Each compression method also needs a 64-bit helper that
>   works under Wine; methods the tested packs did not use may fail.
> - Post-install steps are replayed only when they use the commands listed
>   under [Post-install scripts](#post-install-scripts) and
>   [Install-script commands](#install-script-commands); anything else is
>   reported and skipped, and the affected files will fail verification.
> - It is not an installer: redistributables, registry entries and shortcuts
>   are not applied.
>
> Keep the `.bin` files until the final check reports `0 bad, 0 missing`.
> DODI packs have no checksums to check against: keep the `.doi` files until
> the game runs.

```sh
unfit /path/to/repack/
```

## Why this exists

FitGirl `.bin` volumes are FreeArc archives produced by **FitGirl's own modified
FreeArc** (`unarc.dll`, shipped inside `setup.exe`). Stock `unarc` builds fine
on Linux but rejects them with
`ERROR: archive structure corrupted (descriptor failed CRC check)`, because the
block checksums do not follow stock FreeArc conventions. The archive payloads
are still ordinary data, so the only supported way to unpack them is FitGirl's
own DLL — driven by
[`pisek/fitgirl-extractor`](https://github.com/pisek/fitgirl-extractor), which
unpacks `setup.exe` with innoextract, patches the CLS shared-memory namespace
mismatch, and calls `FreeArcExtract` in a worker process under Wine.

`unfit` wraps that tool and adds the parts that are easy to get wrong:

- hashes the `.bin` volumes against `MD5/fitgirl-bins.md5` **once** (a 20 GB
  volume takes under a minute), and passes `--skip-bin-check` to the extractor
  so the data is not hashed twice;
- rejects paths `unarc.dll` cannot represent (it takes ANSI paths);
- checks free space against the real unpacked size before writing 20+ GB;
- keeps a persistent Wine prefix and silences Wine's diagnostics;
- shows progress from destination growth against the known total;
- repairs the layout afterwards (see below), replays the pack's post-install
  scripts and the rebuild commands in its install script, and verifies every
  file.

## Requirements

- Linux or macOS, Python 3.10+
- Wine with WoW64 support.
  - **Linux**: Any prefix works; a Proton build is detected automatically
    (`~/.steam/steam/steamapps/common/Proton*`). On Fedora, Proton Experimental
    from Steam is enough — no system Wine needed.
  - **macOS**: Homebrew `wine-stable` or Heroic's `Wine-11.18`
    (`~/Library/Application Support/heroic/tools/wine/...`) is detected
    automatically. On Apple Silicon, Rosetta 2 is required as well. When Heroic
    has several builds, plain Wine is preferred over `-DXMT` variants (a
    rendering layer for games); `--wine` overrides the choice.
  - A Wine named with `--wine` or `$UNFIT_WINE` must be an executable file;
    unfit does not fall back to another one.
- `fitgirl-extractor.exe` v0.2.1 is downloaded on first use into
  `~/.local/share/unfit/` on Linux or
  `~/Library/Application Support/unfit/` on macOS, and checked against a
  pinned SHA-256.
- `bubblewrap` (`bwrap`) on Linux, to run the pack's programs in a sandbox
  (see [Sandbox](#sandbox)). Without it, unfit warns and runs them
  unsandboxed.
- `xdelta3`, only for packs whose post-install scripts apply xdelta patches.
- `innoextract`, only for packs whose install script rebuilds or unpacks
  files after the volumes (see
  [Install-script commands](#install-script-commands)).

All are packaged: `sudo dnf install bubblewrap xdelta innoextract` on
Fedora, `sudo apt install bubblewrap xdelta3 innoextract` on Debian/Ubuntu,
`brew install xdelta innoextract` on macOS.

unfit removes `NoDefaultCurrentDirectoryInExePath` from the environment it
gives Wine. Some tools, such as AI coding agents, set it in the shells they
start, and Wine passes it on: Windows programs then no longer find executables
in the current folder. `unarc.dll` starts its decompressors
(`cls-srep_x64.exe`, ...) that way, so with the variable set every compressed
volume fails with `archive data corrupted (decompression fails)`. Unset it too
when running `fitgirl-extractor.exe` or other FreeArc tools under Wine by hand.

When a required tool is missing, unfit names it and exits (code 2). A
missing `xdelta3` or `innoextract` is noticed after unpacking, when the
post-install steps are read: install it, then run
`unfit --finish PACK_DIR -d DEST` to replay them.

## Install

```sh
ln -sf "$PWD/unfit.py" ~/.local/bin/unfit
```

## Usage

```
unfit PACK_DIR [-d DEST]        verify .bin volumes (FitGirl), then unpack
unfit --check PACK_DIR          verify .bin volumes only (FitGirl)
unfit --list PACK_DIR           list archive contents
unfit --finish PACK_DIR -d DIR  replay post-install steps on an unpacked DIR
unfit --finish DIR              same, without the commands in setup.exe
```

| Option | Meaning |
| --- | --- |
| `-d, --dest DIR` | destination (default `~/Games/<pack name without the [tag]>`) |
| `--check` | hash the `.bin` volumes against the manifest, extract nothing |
| `--list` | ask the extractor for the archive listing |
| `--skip-md5` | skip volume verification (trusts the files) |
| `--skip-verify` | skip the post-extraction verification |
| `--no-post-install` | do not replay `work\build*.bat` or the install-script commands (see below); with `--finish`, only verify |
| `--finish` | work on an already unpacked folder: repair, replay post-install steps, verify. With `-d DIR`, the argument is the pack folder (its `setup.exe` is read for install-script commands) and `DIR` the unpacked folder |
| `--overwrite` | allow a non-empty destination; what was already there is never cleaned up as installer leftovers |
| `--allow-partial` | skip damaged or missing required volumes instead of aborting (missing optional volumes are already ignored) |
| `--extractor PATH` | use another `fitgirl-extractor.exe` |
| `--wine PATH` | use another Wine binary |
| `--no-sandbox` | run without the bubblewrap sandbox, and without the warning where there is none |
| `--no-progress` | no progress line (useful in logs) |
| `-q, --quiet` | hide extractor output; unfit's own lines still print |
| `-v, --verbose` | ask the extractor for per-file detail |
| `--dry-run` | print the commands that would run (cannot be combined with `--check`, `--list` or `--finish`) |

Environment: `UNFIT_WINE`, `UNFIT_EXTRACTOR`, `UNFIT_DATA_DIR`,
`UNFIT_STATE_DIR`.

Exit codes: `0` success (including repaired layouts), `1` verification or
extraction failure, `2` environment or usage error, `130` interrupted.

## What it does

1. Finds `setup.exe`, the `fg-*.bin` volumes and `MD5/*.md5`, or, for a DODI
   pack, the `*.doi` volumes (see [DODI packs](#dodi-packs)).
2. Hashes each present volume. Missing `fg-selective-*` and `fg-optional-*`
   volumes are ignored (optional downloads). Damaged or missing required
   volumes abort unless `--allow-partial` is set, in which case they are passed
   to the extractor as `--exclude` and the final check reports the files that
   came from them. DODI packs skip this step.
3. Runs `fitgirl-extractor --list` to learn the exact unpacked size, creates the
   destination, then checks free space.
4. Unpacks with `--skip-bin-check --skip-verify`, streaming and logging the
   extractor output to `~/.local/state/unfit/logs/` on Linux or
   `~/Library/Logs/unfit/logs/` on macOS (one log per run).
5. Retries volumes that failed because they need a tool from another volume
   (below).
6. Repairs the layout, replays post-install scripts and install-script
   commands (all below).
7. Verifies the result against `_Redist/fitgirl.md5`, hashing up to eight
   files at a time.

### DODI packs

DODI repacks ship `setup.exe` (Inno Setup, with `unarc.dll` and the `cls-*`
decompressors) and `data1.doi`, `data2.doi`, ... These are FreeArc archives
like FitGirl's volumes, and the install script unpacks each one straight into
the game folder. fitgirl-extractor only picks up `*.bin` archives, so unfit
links `setup.exe` and each volume as `<name>.bin` into a per-run folder under
its state folder (`~/.local/state/unfit/staging/` on Linux), hands that folder
to the extractor, and removes it afterwards. The `.doi` files are only read.

DODI packs carry no MD5 lists: `--check` exits with code `2`, volume hashing
and the final check are skipped, and FreeArc's own CRC checks while unpacking
are the only integrity check. Extractor messages name the volumes by their
linked `.bin` names (`data1.bin`).

### Layout repair

FitGirl's `setup.exe` normally moves the unpacked payload into place as part of
its install script (`games\<name>.nup`). Skip the installer and the file lands
in the destination root, so a naive check reports
`40 ok, 0 bad, 1 missing`. `unfit` detects that case, confirms the file's MD5
matches the manifest entry, moves it to the recorded path, and re-verifies — so
that repack ends with `41 ok, 0 bad, 0 missing` and exit `0`.

### Installer tools in a volume

Some packs ship an external decompressor in a volume of its own and run it by
a relative path from `arc.ini`, for example a small volume holding
`tools\xtool.exe` while the main volume is unpacked with:

```ini
[External compressor:example]
unpackcmd = tools\xtool.exe decode -t100p - - <stdin> <stdout>
```

The installer unpacks that volume into its temp folder first. The extractor
unpacks every volume into the game folder and runs `unarc.dll` from a temp
folder it recreates on every run, so the main volume fails right away with
`archive data corrupted (decompression fails)`.

A pack can also name the program with no folder at all, for example
`unpackcmd = rpf.exe -t100p -m4g <stdin> <stdout>`, with `rpf.exe` shipped in
one of the volumes and unpacked into the root of the game folder.

`unfit` copies `arc.ini` out of the extractor's work folder while the
extractor runs. If a volume fails and a folder that `arc.ini` runs tools from,
or a program it runs by bare name (and that `_Redist/fitgirl.md5` does not
list as game files), was unpacked, it:

1. puts a copy of `fitgirl-extractor.exe` and those folders and programs into
   `DEST/.unfit-tools/` (Wine looks for a relative program name like
   `tools\xtool.exe` or `rpf.exe` in the running exe's folder first),
2. unpacks each failed volume again with that copy (`--only`),
3. removes `.unfit-tools/` and, once everything unpacked, the tool folders
   and programs from the game folder, where the installer never puts them.

### Thread counts in arc.ini

Before unpacking, some install scripts run `{tmp}\fnr.exe arc.ini fgrplc -1`,
which writes the number of CPU threads minus one over every `fgrplc` in
`arc.ini`, for example in `unpackcmd = bzip3.exe -dc -j fgrplc - -`. The
extractor fills in only `{app}`, `{tmp}` and `{src}`, so a volume that needs
such a decompressor fails with `archive data corrupted (decompression fails)`
(the next stage, e.g. srep, then reports `Not an SREP compressed file`).

When the install script runs `fnr.exe` like that, `unfit` copies the
extractor's prepared tools folder (`DEST/.fgtmp/setup/tmp`) as soon as the
first volume starts. If volumes fail and a token is still in its file, it
puts the copy back where the extractor had it, fills in the count as
`fnr.exe` does, and unpacks each failed volume again with the extractor's
`--worker` mode, which runs `unarc.dll` on one archive with a given tools
folder and `arc.ini`. That mode is internal to fitgirl-extractor; `unfit`
uses the pinned version only.

### Post-install scripts

Some repacks store data in a smaller form and rebuild it after unpacking, with
batch scripts in `work\work\build*.bat`. A typical set ships video files
packed plus an xdelta patch each, and leaves the regions those files occupy
inside a game archive zeroed:

| Step | What it does |
| --- | --- |
| first script | `run.exe` runs every line of a command list: `fgpack.exe` unpacks a file, `x.exe` (xdelta3) patches it back to the original |
| second script | `raw.exe` copies each file into the archive at a fixed offset |
| last script | deletes a placeholder file |

Without these steps the rebuilt files and the archive fail verification.
`unfit` replays them after unpacking, and it does **not** hand the scripts to
`cmd.exe`. It parses them and accepts only commands it knows:

- `fgpack.exe IN OUT`: run under Wine, from the pack's `work` folder
- `x.exe -d -s SRC PATCH OUT`: run as the native `xdelta3`
- `raw.exe IN OUT [-ioff=N] [-ilen=N] [-ooff=N]`: done in Python, writes into
  OUT without truncating it
- `run.exe ... LIST ...`: the list's command chains run in parallel (half the
  CPU threads)
- `del`: files are moved aside and removed only after their chain succeeds
- labels, `goto`, lines that are only `if [not] exist FILE goto LABEL`,
  `countdown.exe` and `echo` markers only sync scripts that the installer starts together, so they are skipped
  (unfit runs the scripts one after another)

Anything else (other programs, wildcards, absolute paths, `..`, `%`
variables, and `&`, `|`, `<`, `>` or `^` outside quotes) stops the
replay **before** anything runs, and the files stay as unpacked. The scripts
never name their working folder, so `unfit` uses the one folder that holds
every input a chain reads (names match case-insensitively, as on Windows).
Two candidate folders count as an error. Chains whose inputs are already gone
count as skipped. The scripts and tools in `work\` stay until the game
verifies clean (`0 bad, 0 missing`), so `unfit --finish DIR` can replay them
after a failure; then the folder is removed, as the installer removes its
temp folder (it stays if `fitgirl.md5` lists a file in it).

If a chain fails, the run stops and later scripts do not run. The failed
chain is undone: every file it deleted, moved or overwrote is put back, so
`unfit --finish` runs it again. Each chain keeps a journal of those changes in
`DIR/.unfit-trash/`; if `unfit` is killed in the middle of a chain, the next
run undoes it from the journal before it plans anything.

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
extra data into the archive in place. The extractor puts the inputs in the game
root and never runs these commands, so the archive is simply missing.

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

`builder.exe` joins `NAME.sml` with the pieces `NAME.map` lists (in `inner\`)
into `NAME`. The `copy` adds the checksums of the optional volumes' files to
`fitgirl.md5`, so they are verified too.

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

`unfit` reads the compiled script from `setup.exe` without running it: it
decodes the setup header (LZMA, with Inno Setup's chunk checksums) and walks
the script's string literals, which are stored in program order. It
recognises these shapes:

| Shape | Literals | Accepted |
| --- | --- | --- |
| helper | `{app}\FOLDER\`, `/C `, `{tmp}\[SUB\]TOOL`, `ARGS`, `{cmd}` | `x5.exe` (options `-m`, `-s[-SIZE]`), `x5n.exe` (also `-f`), `x2n.exe` (three files), `x2.exe` (two files), `builder.exe` (one file), `fgpack.exe -w -r SCRIPT ARCHIVE DIR`, each optionally followed by `del`, `rd` and `move` |
| command | `{app}\FOLDER\`, `/C `, `COMMANDS`, `{cmd}` | `del` (`/q`, `/f`), `rd` (`/s`, `/q`), `copy` (`/b`, `/y`), `move` (`/y`), joined by `&&` |
| build script | `{app}\FOLDER\`, `{tmp}\work\buildNN.bat` | the pack's script, run in `FOLDER` at this point |
| batch call | `{app}\FOLDER\`, `/C call `, `{tmp}\NAME.bat`, `{cmd}` | a batch file from a `{tmp}` volume; each line a command as above (`@`, `pause` and comments are dropped, `exit` ends it, labels and `goto` are not supported) |
| archive | `{tmp}\arc.ini`, `{tmp}\unarc.dll`, `{app}\FOLDER\`, `{app}\ARCHIVE` | archives in the game folder |
| volume | `{tmp}\arc.ini`, `{tmp}\unarc.dll`, `{app}\FOLDER\` or `[BASE,] {tmp}\`, `{src}\VOLUME.bin` | the extractor already unpacked it; see below |

Wildcards are accepted only in the last part of the files `del` removes,
`copy` reads and `move` moves into a folder, so they stay inside `FOLDER`.
They follow `cmd.exe` rules: only `*` and `?` are special, and `*.*` also
matches names without an extension.
Inno constants, `..`, absolute paths or other programs in `ARGS` stop the
replay before anything runs. Tools that only work on the installer's temp
files are not replayed (`fnr.exe`, see
[Thread counts in arc.ini](#thread-counts-in-arcini)); other tools and
commands run in the game folder are reported.

A helper comes from `setup.exe` when the installer carries it, otherwise from
the pack's `work` folder (`{tmp}\work\fgpack.exe`, unpacked from a volume).
A volume the script unpacks into `{tmp}` with a BASE folder maps `{tmp}\NAME`
to `BASE\NAME` in the game folder, where the extractor put it; that is where
batch files are looked for.

For each command, in order:

1. inputs are looked for in `FOLDER`, then in the root; inputs in the root are
   moved into `FOLDER`, where the installer would have unpacked them
   (wildcard inputs only in `FOLDER`),
2. if an input is missing (the command already ran, or an optional volume was
   not unpacked), the command is skipped; so is a `del`/`rd` that finds
   nothing to remove,
3. otherwise the helper, unpacked from `setup.exe` with `innoextract` into
   `DEST/.unfit-tools/`, runs under Wine in `FOLDER`. An output left by an
   interrupted run is moved aside first, because `hpatchz` refuses to
   overwrite it and a half-built bank is useless. Tools that change a file in
   place (`x2.exe`, `x2n.exe`, `fgpack.exe -w -r`) work on a copy (a reflink
   on btrfs and XFS) that replaces the file only when the tool succeeds, so
   an interrupted run can repeat. `x5n.exe -f` patches a whole folder in
   place, which cannot be undone: if it fails, unpack the game again. `del` and `rd` work as in the scripts above;
   `copy` and `move` are done in Python, and `move` replaces its target.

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
left. When the commands after two or more volumes read the same file and it
is still there, `unfit` unpacks each of those volumes again, the same way as
an archive, right before its commands. The commands of such a volume that is
not in the pack are skipped.

Once the game verifies clean, the folders of the `{tmp}` volumes are removed
from the game folder, like the `work` folder above.

`unfit --finish DIR` alone cannot read the installer; use
`unfit --finish PACK_DIR -d DIR` on a folder unpacked by an older unfit.

### Sandbox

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
`--no-sandbox` does that without the warning. A Wine wrapper script outside
the system folders may not find its real Wine in the sandbox; point
`--wine` at the Wine binary itself.

## Limitations

`unfit` does not run the repack's other install steps: redistributables in
`_Redist\` (e.g. `vc_redist.x64.exe`), registry entries or shortcuts. Install
the redistributables into the game's Wine prefix if the launcher needs them.
Post-install steps that use commands other than the ones listed above are
reported and not replayed.

When an optional volume is left out, its files' checksums may still be added
to `fitgirl.md5` (`copy /b fitgirl.md5+*.addon`): the extractor copies every
`.addon` list the installer carries, whichever parts are present. Those files
are then reported missing.
Install-script commands are only found in Inno Setup 5.1.5+ installers whose
loader table and setup header have the layout described above.

Paths must be representable in Windows-1252 (basically ASCII), and only repacks
whose `setup.exe` ships `unarc.dll` are supported.

## Development

```sh
uv run pytest      # unit and end-to-end tests (the latter use a fake wine)
uv run ruff format . && uv run ruff check .
uv run mypy --strict     # unfit.py and tests/
```
