#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""Verify a MindTheGapps companion artifact or staged system's gapps/ directory."""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

sys.dont_write_bytecode = True

import gapps_image  # noqa: E402


def error(message: str) -> SystemExit:
    return SystemExit(f"GApps system image verifier: {message}")


def verify_first_boot(manifest: dict, log: str) -> None:
    """A skipped package alone could be using a previous boot's data cache."""
    if manifest["schema_version"] != gapps_image.ARTIFACT_SCHEMA:
        raise error("the image does not carry the GApps ART artifacts")
    boots = re.split(
        r"ArtService: Dexopting \d+ packages with reason=first-boot\b", log, maxsplit=2
    )
    if len(boots) != 2:
        raise error("expected exactly one first-boot dexopt log")
    window, end, _ = boots[1].partition(
        "Watchdog: Resuming HandlerChecker: main thread for reason: dexopt."
    )
    if not end:
        raise error("missing or incomplete first-boot dexopt log")
    skipped = set()
    for line in window.splitlines():
        if "ArtService: Dexopt result:" not in line:
            continue
        result = re.search(r"\[packageName = ([\w.]+)\].*?, status=(\w+)", line)
        if not result or result[2] != "SKIPPED":
            raise error(f"unexpected first-boot dexopt result: {line.strip()}")
        skipped.add(result[1])
    for app in ("com.android.vending", "com.google.android.partnersetup", "com.google.android.gms"):
        if app not in skipped:
            raise error(f"missing first-boot SKIPPED result for {app}")
    for stem in gapps_image.ART_CACHE.values():
        location = "/product/" + stem
        if stem.startswith("etc/gapps-oat/"):
            location = "/system/framework/oat/arm64/" + Path(stem).name
        if f"({location}.odex) is kOatUpToDate with filter 'verify'" not in window:
            raise error(f"ART did not confirm the image artifact {location}.odex")
    exceptions = window.count("ArtService: Unexpected package-level exception during dexopt")
    if exceptions:
        print(
            f"warning: {exceptions} package-level ART exception(s) during first boot "
            f"({len(skipped)} packages skipped). All three GApps used their image artifacts.",
            file=sys.stderr,
        )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--system",
        type=Path,
        help="a staged or packaged system directory containing gapps/manifest.json, guest/system.img and release-manifest.json",
    )
    parser.add_argument("--artifact", type=Path, help="a standalone gapps/ artifact directory")
    parser.add_argument(
        "--first-boot-log", type=Path, help="check fresh-data logcat main and system buffers"
    )
    parser.add_argument(
        "--release",
        type=Path,
        help="the stock release directory --artifact or --system was built from",
    )
    parser.add_argument(
        "--pin",
        nargs="?",
        type=Path,
        const=gapps_image.PIN_PATH,
        help="require the pinned inputs from metadata/gapps.env",
    )
    parser.add_argument(
        "--accepted",
        nargs="?",
        type=Path,
        const=gapps_image.REPO_ROOT / gapps_image.ACCEPTED_DESCRIPTOR,
        default=None,
    )
    args = parser.parse_args()

    pin = gapps_image.read_pin(args.pin, error) if args.pin is not None else None
    accepted = (
        gapps_image.read_accepted(args.accepted, error) if args.accepted is not None else None
    )

    if args.system is not None:
        if args.artifact is not None:
            raise error("--system and --artifact are mutually exclusive")
        system = args.system.resolve()
        stock = args.release.resolve() if args.release is not None else None
        manifest = gapps_image.verify_staged_system(
            system, error, pin=pin, accepted=accepted, stock_release=stock
        )
        subject = f"staged GApps system of {system.name}"
    elif args.artifact is not None:
        artifact = args.artifact.resolve()
        if args.release is not None:
            manifest = gapps_image.verify_against_release(
                artifact, args.release.resolve(), error, pin=pin, accepted=accepted
            )
        else:
            _, manifest = gapps_image.check_gapps_directory(
                artifact, error, pin=pin, accepted=accepted
            )
        subject = f"GApps artifact for {manifest['release_id']}"
    else:
        raise error("supply either --system or --artifact")

    if args.first_boot_log is not None:
        verify_first_boot(
            manifest, args.first_boot_log.read_text(encoding="utf-8", errors="replace")
        )
    gapps = manifest["gapps"]
    print(f"verified {subject}: {gapps['name']} {gapps['version']} ({gapps['profile']})")


if __name__ == "__main__":
    main()
