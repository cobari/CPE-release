"""Entry point of the packaged window (EXE) and of `python -m cpe.gui`."""

from __future__ import annotations

import argparse
import multiprocessing
import sys
from collections.abc import Sequence
from pathlib import Path

from cpe._stream import emit_line


def add_gui_arguments(parser: argparse.ArgumentParser) -> None:
    """Register CLI arguments for opening the desktop search window."""
    parser.add_argument(
        "inputs",
        type=Path,
        nargs="*",
        help="UTF-8 text files (.txt, .md), text bundles (.texts.jsonl), or folders",
    )
    for flag, what in (
        ("--note-markers", "interlinear notes"),
        ("--annotation-markers", "attached annotations"),
    ):
        parser.add_argument(
            flag, nargs=2, metavar=("OPEN", "CLOSE"), help=f"markers of {what}"
        )


def _emit_stderr(text: str) -> None:
    """Write stderr lines as UTF-8 when redirected under legacy code pages."""
    emit_line(text, sys.stderr)


def run_gui(args: argparse.Namespace) -> int:
    """Load initial texts or remembered folders and open the desktop GUI."""
    from cpe.diagnostics import log_to_file
    from cpe.gui.app import open_window, start_library
    from cpe.gui.preferences import Preferences, config_dir
    from cpe.local.txt import InputError
    from cpe.match.engine import Settings
    from cpe.normalize.options import NormalizationError, Options

    notes = args.note_markers or (None, None)
    annotations = args.annotation_markers or (None, None)
    try:
        options = Options(
            note_open=notes[0],
            note_close=notes[1],
            annotation_open=annotations[0],
            annotation_close=annotations[1],
        )
        library, folder = start_library(
            args.inputs, Settings(normalization=options), Preferences()
        )
    except (InputError, NormalizationError, OSError) as error:
        _emit_stderr(f"error: {error}")
        return 1
    _emit_stderr(f"{len(library.texts)} texts loaded; opening the window")
    try:
        config_dir().mkdir(parents=True, exist_ok=True)
        log_to_file(config_dir() / "errors.log")
    except OSError:
        pass  # The window must open even when nothing can be recorded.
    open_window(library, folder)
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    """Parse GUI window arguments cleanly without importing CLI/MCP extras."""
    parser = argparse.ArgumentParser(
        prog="cpe-gui",
        description=(
            "Open the search window. The given texts (files, or folders whose .txt, "
            ".md, and .texts.jsonl files are read with their subfolders) are read once "
            "at start; without them the window opens the folder "
            "used last time, and another folder can be opened from the window."
        ),
    )
    add_gui_arguments(parser)
    args = parser.parse_args(argv)
    return run_gui(args)


if __name__ == "__main__":
    multiprocessing.freeze_support()
    raise SystemExit(main())
