# AGENTS.md

Guidance for AI coding agents (and people) working on unfit. The user-facing
documentation is [README.md](README.md); read its "How it works" section
before changing replay logic.

## Layout

- `unfit.py`: the whole program, one standard-library-only Python file that
  users link onto their `PATH`. Keep it a single file without third-party
  imports.
- `tests/`: pytest suite. `conftest.py` has the shared fixtures: `sandbox`
  (isolated data and state folders), `config_dir` (an empty folder for the
  settings file, in every test), `make_pack`, `make_wine` (a fake Wine made
  from a Python script) and `extractor_stub`.
- `pyproject.toml`: dev tools and their settings (ruff, mypy, pytest).
- `.github/workflows/ci.yml`: lint and type check, tests on Linux and macOS.

## Commands

```sh
uv run pytest                                  # all tests, a few seconds
uv run ruff format . && uv run ruff check .
uv run mypy --strict                           # unfit.py and tests/
```

All three must pass before a commit.

## Code style

- Type hints on every signature; mypy strict, no `Any` unless unavoidable.
- Docstrings on every function, class and method, with `Args`, `Returns`
  and `Raises` sections.
- No one- or two-letter names; write names out.
- At most five parameters per function; group related values in a frozen
  dataclass instead.
- Catch specific exceptions, never swallow one silently; report through
  `LOGGER`, and raise `UnfitError` for problems the user has to act on.
- Constants go at module level in upper case, next to related ones.
- A new setting for `settings.ini` is a field in `Settings`, a parser in
  `SETTING_PARSERS`, a use in `apply_settings` and a row in the README.

## Safety rules

unfit handles untrusted input: the pack's scripts, its installer and the
programs it ships. Keep these properties:

- Never hand a pack's commands to `cmd.exe` or a shell. Scripts are parsed,
  each command is checked against a fixed list, and anything unknown stops
  the replay before anything runs.
- The after-unpack commands are the exception: they come from the user's
  settings file or command line, and run in a shell outside the sandbox.
  Nothing from a pack, such as its name, may be put into them; pass it as an
  environment variable.
- Every path a script names must stay inside the game folder, links
  included (`contained`, `check_script_path`); reject absolute paths, `..`,
  and Inno constants where a file is expected.
- Changes to the game folder must be undoable: chains move files aside and
  write a journal in `.unfit-trash/` before they change anything, and
  in-place tools work on a copy.
- Wine and the helpers run inside the bubblewrap sandbox on Linux (see
  `run_sandboxed`). A new path the run must write has to be mounted there
  deliberately; do not widen the mounts to whole folders like the home
  folder.

## Tests

- Add a test with every behaviour change; follow the Arrange, Act, Assert
  layout of the existing tests.
- End-to-end tests call `unfit.main` with a fake Wine script; see
  `tests/test_cli.py`. Fakes must not depend on timing: when a fake has to
  wait for unfit, use a handshake as in `tests/test_tool_volumes.py`.
- Tests run unfit in-process. Tests of the sandbox itself use the
  `real_sandbox` marker and skip when bubblewrap cannot run.

## Commits and versions

- Commit messages: a short summary line, then what changed and why.
- Commits must not contain local data: no paths from a developer's machine
  and no names of their own games, packs, downloads or machines, in
  messages, code, comments, tests or docs. Use generic examples such as
  `archive.pak` or `Some Game [FitGirl Repack]`.
- The version is in two places that a test keeps equal: `version` in
  `pyproject.toml` and `UNFIT_VERSION` in `unfit.py`.
