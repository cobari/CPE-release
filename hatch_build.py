"""Prepare source archives and optionally compile a platform wheel."""

import copy
import gzip
import os
import runpy
import stat
import tarfile
import tempfile
from pathlib import Path, PurePosixPath
from typing import Any

from hatchling.builders.hooks.plugin.interface import BuildHookInterface
from packaging.tags import sys_tags

LAUNCHERS = frozenset({"cpe-gui.command", "cpe-gui.sh"})


def _copy_members(source: tarfile.TarFile, output: tarfile.TarFile) -> None:
    launchers: set[str] = set()
    readme_added = False
    for original in source:
        member = copy.copy(original)
        parts = PurePosixPath(member.name).parts
        if len(parts) == 2 and parts[-1] == ".gitignore":
            continue
        if len(parts) == 2 and parts[-1] == "README.md":
            raise ValueError("unexpected development README in source archive")
        if (
            len(parts) == 2
            and parts[0] not in ("", ".", "..")
            and parts[-1] in LAUNCHERS
        ):
            if not member.isfile() or parts[-1] in launchers:
                raise ValueError("invalid source-archive launcher")
            # Windows stat modes omit the executable bit needed for direct launch.
            member.mode = 0o755
            launchers.add(parts[-1])
        is_readme = parts[1:] == ("docs", "package-readme.md")
        if is_readme and (readme_added or not member.isfile()):
            raise ValueError("invalid source-archive package guide")
        if not member.isfile():
            output.addfile(member)
            continue
        stream = source.extractfile(original)
        assert stream is not None
        with stream:
            output.addfile(member, stream)
            if is_readme:
                # Keep the guide at its metadata path for rebuilding a wheel.
                # The archive root needs the same instructions on extraction.
                readme = copy.copy(member)
                readme.name = str(PurePosixPath(parts[0]) / "README.md")
                stream.seek(0)
                output.addfile(readme, stream)
                readme_added = True
    if launchers != LAUNCHERS:
        raise ValueError("source archive is missing a launcher")
    if not readme_added:
        raise ValueError("source archive is missing the package guide")


def prepare_source_archive(artifact: Path) -> None:
    temporary: Path | None = None
    mode = stat.S_IMODE(artifact.stat().st_mode)
    try:
        with tempfile.NamedTemporaryFile(
            dir=artifact.parent, suffix=".tar.gz", delete=False
        ) as raw:
            temporary = Path(raw.name)
            with gzip.GzipFile(filename="", fileobj=raw, mode="wb", mtime=0) as zipped:
                with tarfile.open(fileobj=zipped, mode="w") as output:
                    with tarfile.open(artifact, "r:gz") as source:
                        _copy_members(source, output)
        temporary.chmod(mode)
        os.replace(temporary, artifact)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _native_tag() -> str:
    # PyO3 targets abi3-py311. A local build has no audited libc baseline, so
    # use the host Linux tag even when a manylinux tag has higher priority.
    for tag in sys_tags():
        if (
            tag.interpreter == "cp311"
            and tag.abi == "abi3"
            and not tag.platform.startswith(("manylinux", "musllinux"))
        ):
            return str(tag)
    raise RuntimeError("The build interpreter does not support CPython 3.11 abi3")


class CustomBuildHook(BuildHookInterface):
    _stage: tempfile.TemporaryDirectory[str] | None = None

    def initialize(self, version: str, build_data: dict[str, Any]) -> None:
        if (
            self.target_name != "wheel"
            or version != "standard"
            or os.environ.get("CPE_BUILD_NATIVE") != "1"
        ):
            return

        # A checkout can contain an older in-place extension for another host.
        # Keep the new file separate until Hatchling has written the wheel.
        script = Path(self.root) / "scripts" / "build_native.py"
        build = runpy.run_path(str(script))["build"]
        stage = tempfile.TemporaryDirectory(prefix="cpe-native-")
        try:
            library = build(Path(stage.name))
            build_data["tag"] = _native_tag()
            build_data["pure_python"] = False
            build_data["force_include"][str(library)] = (
                Path("cpe") / library.name
            ).as_posix()
        except BaseException:
            stage.cleanup()
            raise
        self._stage = stage

    def finalize(
        self, version: str, build_data: dict[str, Any], artifact_path: str
    ) -> None:
        if self.target_name == "sdist":
            prepare_source_archive(Path(artifact_path))
        elif self._stage is not None:
            self._stage.cleanup()
            self._stage = None
