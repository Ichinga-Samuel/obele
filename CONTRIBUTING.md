# Contributing to obele

Thanks for your interest in contributing. This page covers the development
setup, the checks a change must pass, and how to send it.

## Development setup

obele needs Python 3.13 or newer. Clone the repository, then install it in
editable mode with the development tools, using either pip or uv.

With pip:

```bash
git clone https://github.com/ichinga-samuel/obele.git
cd obele
python -m venv .venv
source .venv/bin/activate  # on Windows: .venv\Scripts\activate
python -m pip install -e ".[dev]"
```

With [uv](https://docs.astral.sh/uv/):

```bash
git clone https://github.com/ichinga-samuel/obele.git
cd obele
uv sync
```

`uv sync` creates `.venv`, installs obele in editable mode, and installs the
`dev` dependency group from `uv.lock`. Either activate `.venv` or prefix the
commands below with `uv run` (for example `uv run pytest`).

## Running the checks

CI runs these four commands, and all of them must pass:

```bash
pytest
ruff check .
ruff format --check .
pyright obele
```

The tests use in-memory and file-backed SQLite databases, threads, asyncio,
and subprocesses. `tests/conftest.py` gives every test a fresh in-memory
database. `asyncio_mode = "auto"` is set in `pyproject.toml`, so an
`async def test_...` function needs no marker.

## Building the documentation

The documentation is built with MkDocs. The API reference pages under
`docs/api/` are generated from the docstrings, so a public API change usually
means a docstring change. Install the `docs` extra and build with warnings
treated as errors, as CI does:

```bash
python -m pip install -e ".[docs]"  # with uv: uv sync --extra docs
mkdocs build --strict
```

`mkdocs serve` starts a local preview that reloads when a page changes.

## Code style

- Formatting is done by `ruff format`, configured in `pyproject.toml`: tab
  indentation and a 140-column line limit. Run `ruff format .` before you
  commit rather than formatting by hand.
- `ruff check .` enforces the pycodestyle error rules, pyflakes, and import
  sorting.
- Use type annotations for all public APIs. `pyright obele` must report no
  errors.
- Write Google-style docstrings (`Args:`, `Returns:`, `Raises:`) for public
  classes and functions; the API reference renders them.
- Keep the core library free of runtime dependencies outside the standard
  library.

## Pull requests

1. Fork the repo and create your branch from `main`
2. Add tests for any new functionality
3. Ensure all the checks above pass
4. Update `CHANGELOG.md` under the `Unreleased` section
5. Open a pull request with a clear description

## Reporting issues

Open a [GitHub issue](https://github.com/ichinga-samuel/obele/issues) with:

- A minimal reproducible example
- Your Python version and OS
- Expected vs actual behavior
