# Classic Pattern Explorer

Classic Pattern Explorer (CPE) searches Literary Sinitic source texts and shows
each candidate in context. Use word search, search for two elements in order,
or define a pattern with character ranges and boundaries. Check the passage
and its source before drawing a grammatical conclusion.

## Open the search window

For Windows, the [release downloads](https://github.com/cobari/CPE-release/releases)
include a standalone executable. To install from the extracted source archive,
use Python 3.11 or newer in a virtual environment. Run these commands from the
folder containing `pyproject.toml`.

```sh
python -m pip install .
cpe gui
```

Choose a folder under **Sources**, or pass a folder to `cpe gui` on the command
line. A folder can contain UTF-8 `.txt`, `.md` and `.texts.jsonl` files.
Use **Reload folder** after editing them. Supply your own source files for
local searches. The source archive includes sample patterns in `patterns/`.

The source archive also includes launchers for Linux (`./cpe-gui.sh`) and
macOS (`./cpe-gui.command`). They use [uv](https://docs.astral.sh/uv/) and may
download dependencies on the first run. Linux requires a graphical environment
with the system libraries for Qt.

## Optional Rust accelerator

The default source installation needs no Rust toolchain. To compile a native
wheel, use GIL-enabled CPython 3.11 or newer and stable Rust 1.85 or newer.
Set `CPE_BUILD_NATIVE=1` in the build environment and run
`python -m pip install --no-cache-dir .` from the extracted archive. Cargo may
download the locked dependencies on its first build. Unset the variable after
installation.

The default `CPE_ENGINE=auto` uses a compatible extension when present.
Set `CPE_ENGINE=rust` before starting CPE to require the accelerator or
`CPE_ENGINE=python` to select Python. Use
`python -c "from cpe.backend import engine_name; print(engine_name())"`
to check the active engine in this environment.

## Connect an AI client

To install the optional local MCP server and check its configuration from the
same folder, run

```sh
python -m pip install ".[mcp]"
cpe-mcp --doctor
```

For a native installation with MCP support, set `CPE_BUILD_NATIVE=1` while
installing `".[mcp]"` with `--no-cache-dir`. Reinstalling from source without
that setting builds the portable Python wheel.

The server uses standard input and output. By default it returns references
and metadata. Source text, online providers, imports and file writes require
separate permissions. Check the host and model's data handling before granting
access. The source archive includes `docs/mcp.md` for setup and
`docs/mcp-data-policy.md` for permission details.

## Guides and licensing

The [project website](https://cobari.github.io/CPE-release/) offers guides to
[databases](https://cobari.github.io/CPE-release/databases/),
[pattern search](https://cobari.github.io/CPE-release/patterns/) and
[MCP](https://cobari.github.io/CPE-release/mcp/) in six languages.
CPE is independent of the institutions that provide source texts. The software
uses the MIT license. Texts, images and third-party assets retain their own
terms.
