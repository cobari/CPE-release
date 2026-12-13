#!/bin/sh
# Linux and macOS: open the search window (cpe gui) from this repository.
# Run it from a file manager ("Run" / "Run in terminal") or a shell. Arguments are
# passed to cpe gui (text files or folders); without them the window opens the folder
# used last time.
set -eu
root="$(cd "$(dirname "$0")" && pwd)"

if ! command -v uv >/dev/null 2>&1; then
    for candidate in "$HOME/.local/bin/uv" "$HOME/.cargo/bin/uv"; do
        if [ -x "$candidate" ]; then
            PATH="$(dirname "$candidate"):$PATH"
            export PATH
        fi
    done
fi
if ! command -v uv >/dev/null 2>&1; then
    echo "cpe gui needs uv (https://docs.astral.sh/uv/), which is not installed."
    printf "Install uv now with its official installer? [y/N] "
    read -r answer || answer=""
    case "$answer" in
        y|Y|yes|YES)
            if ! command -v curl >/dev/null 2>&1; then
                echo "curl is required to install uv. See https://docs.astral.sh/uv/"
                exit 1
            fi
            installer=$(mktemp "${TMPDIR:-/tmp}/cpe-uv.XXXXXXXX")
            trap 'rm -f "$installer"' 0
            trap 'exit 1' HUP INT TERM
            curl -LsSf https://astral.sh/uv/install.sh -o "$installer"
            sh "$installer"
            rm -f "$installer"
            trap - 0 HUP INT TERM
            PATH="$HOME/.local/bin:$HOME/.cargo/bin:$PATH"
            export PATH
            ;;
        *)
            echo "Not installed. See https://docs.astral.sh/uv/ and run this file again."
            exit 1
            ;;
    esac
fi

exec uv run --project "$root" --frozen cpe gui "$@"
