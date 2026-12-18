# SPDX-License-Identifier: GPL-2.0-or-later
"""Obtain the pinned Core apps' verify artifacts from the release's own ART."""

from __future__ import annotations

import subprocess
from pathlib import Path

from android_image import Error

# This rule lives only on the disposable compilation disk. ART has finished
# first-boot dexopt when init receives boot_completed. Shut down normally to
# flush ext4 before extracting the six allowlisted files.
SHUTDOWN = b"on property:sys.boot_completed=1\n    setprop sys.powerctl shutdown\n"


def precompile(
    release: Path,
    scratch: Path,
    emulator: Path,
    seven_zip: Path,
    cache: dict[str, str],
    error: Error,
) -> dict[str, bytes]:
    """Boot offline with a fresh data disk and the exact final class loader context."""
    data = scratch / "data.img"
    log = scratch / "boot.log"
    with log.open("wb") as output:
        boot = subprocess.run(
            [
                str(emulator),
                f"--android-release={release}",
                f"--android-data-disk={data}",
                "--android-data-gib=4",
                "--no-network",
                "--gpu",
                "--gpu-display=offscreen",
                "--gpu-width=720",
                "--gpu-height=1280",
                "--gpu-dpi=320",
                "--audio-output=null",
                "--execution-engine=gadgets",
                "ncpus=4",
                "mem=3072M",
            ],
            stdin=subprocess.DEVNULL,
            stdout=output,
            stderr=subprocess.STDOUT,
            timeout=240,
            check=False,
        )
    console = log.read_bytes()
    if (
        boot.returncode
        or b"processing action (sys.boot_completed=1)" not in console
        or b"SIGILL" in console
        or b"illegal instruction" in console.lower()
    ):
        raise error(f"GApps ART boot failed (exit {boot.returncode}): {console[-1200:].decode(errors='replace')}")
    return extract_cache(data, seven_zip, cache, error)


def extract_cache(data: Path, seven_zip: Path, cache: dict[str, str], error: Error) -> dict[str, bytes]:
    """Read only the requested dex pairs from the userdata partition of our private GPT."""
    directory = data.parent / "art"
    directory.mkdir()

    def extract(image: Path, kind: str, members: list[str]) -> None:
        result = subprocess.run(
            [str(seven_zip), "e", f"-t{kind}", "-spd", "-y", f"-o{directory}", str(image), *members],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=120,
            check=False,
        )
        if result.returncode:
            raise error(f"GApps ART {kind} extraction failed: {result.stderr.decode(errors='replace')[-1000:]}")

    userdata = directory / "2.userdata.img"
    extract(data, "GPT", [userdata.name])
    if userdata.is_symlink() or not userdata.is_file():
        raise error("missing GApps ART userdata partition")
    extract(userdata, "Ext", [f"dalvik-cache/arm64/{name}" for name in cache.values()])
    result = {}
    for target, name in cache.items():
        path = directory / name
        if path.is_symlink() or not path.is_file() or not 0 < path.stat().st_size <= 64 << 20:
            raise error(f"missing or invalid GApps ART output: {name}")
        result[target] = path.read_bytes()
    return result
