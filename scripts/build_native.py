"""Build the CPython extension from the locked Rust sources."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import sysconfig
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def source_fingerprint(root: Path) -> str:
    """Hash the checkout's locked crate inputs independent of location and mtime."""
    crate = root / "native"
    source = crate / "src"
    if not (source / "lib.rs").is_file():
        raise ValueError("Missing native/src/lib.rs in the source checkout")
    inputs = [crate / "Cargo.toml", crate / "Cargo.lock"]
    inputs.extend(path for path in source.rglob("*") if path.is_file())
    if (crate / "build.rs").is_file():
        inputs.append(crate / "build.rs")
    digest = hashlib.sha256()
    for path in sorted(inputs, key=lambda p: p.as_posix()):
        digest.update(path.relative_to(crate).as_posix().encode("utf-8") + b"\0")
        digest.update(hashlib.sha256(path.read_bytes()).digest())
    return digest.hexdigest()


def verify_extension(root: Path, library: Path) -> None:
    """Check the exact staged or importable file without locking it on Windows."""
    rebuild = "Run python scripts/build_native.py before packaging."
    try:
        expected = source_fingerprint(root)
        result = subprocess.run(
            [
                sys.executable,
                "-I",
                "-B",
                "-S",
                "-c",
                "import importlib.util as u, sys; "
                "spec = u.spec_from_file_location('_native', sys.argv[1]); "
                "module = u.module_from_spec(spec); "
                "spec.loader.exec_module(module); "
                "print(getattr(module, 'SOURCE_SHA256', ''))",
                str(library),
            ],
            check=True,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
        )
    except (OSError, subprocess.CalledProcessError) as error:
        raise ValueError(
            f"Cannot verify native extension {library}. {rebuild}"
        ) from error
    if result.stdout.strip() != expected:
        raise ValueError(f"Native extension {library} is stale or unmarked. {rebuild}")


def _environment() -> dict[str, str]:
    env = dict(os.environ, PYO3_PYTHON=sys.executable, PYO3_BUILD_EXTENSION_MODULE="1")
    env["CPE_NATIVE_SOURCE_SHA256"] = source_fingerprint(ROOT)
    if (
        sys.platform == "win32"
        and (Path(sys.base_prefix) / "libs" / "python3.lib").is_file()
    ):
        # The bundled Windows GNU linker lacks the assembler that dlltool
        # needs. The interpreter already provides the stable ABI import library.
        env.setdefault("PYO3_USE_RAW_DYLIB", "0")
    return env


def build(folder: Path) -> Path:
    """Publish a complete host build, keeping a previous binary on build failure."""
    if sys.implementation.name != "cpython" or sysconfig.get_config_var(
        "Py_GIL_DISABLED"
    ):
        raise RuntimeError("Native builds require a GIL-enabled CPython interpreter")
    manifest = ROOT / "native" / "Cargo.toml"
    command = [
        "cargo",
        "rustc" if sys.platform == "darwin" else "build",
        "--release",
        "--locked",
        "--lib",
        "--manifest-path",
        str(manifest),
        "--message-format=json-render-diagnostics",
    ]
    if sys.platform == "darwin":
        # Python symbols resolve in the importing process. Restrict PyO3's
        # dynamic lookup flags to the extension, leaving build tools alone.
        command.extend(
            ["--", "-C", "link-arg=-undefined", "-C", "link-arg=dynamic_lookup"]
        )
    result = subprocess.run(
        command,
        cwd=ROOT,
        env=_environment(),
        stdout=subprocess.PIPE,
        encoding="utf-8",
        check=True,
    )
    artifacts = [
        Path(filename)
        for message in map(json.loads, result.stdout.splitlines())
        if message["reason"] == "compiler-artifact"
        and message["target"]["name"] == "_native"
        for filename in message["filenames"]
        if Path(filename).suffix in {".dll", ".so", ".dylib"}
    ]
    if len(artifacts) != 1:
        raise RuntimeError("Expected exactly one CPE host library from Cargo")
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / ("_native.pyd" if sys.platform == "win32" else "_native.abi3.so")
    # A Windows rename preserves the old file's ACL. A private staging
    # directory can leave the installed extension unreadable to the user.
    descriptor, name = tempfile.mkstemp(
        dir=folder, prefix="_native-", suffix=target.suffix
    )
    staged = Path(name)
    try:
        with os.fdopen(descriptor, "wb") as writer, artifacts[0].open("rb") as reader:
            shutil.copyfileobj(reader, writer, length=1024 * 1024)
        if sys.platform != "win32":
            shutil.copymode(artifacts[0], staged)
        # Re-read the inputs after Cargo so a mid-build edit cannot be published.
        verify_extension(ROOT, staged)
        staged.replace(target)
    finally:
        staged.unlink(missing_ok=True)
    return target


if __name__ == "__main__":
    print(build(ROOT / "cpe"))
