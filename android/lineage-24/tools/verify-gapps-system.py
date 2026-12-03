#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""Verify a MindTheGapps companion artifact or staged system's gapps/ directory."""

from __future__ import annotations

__import__("sys").dont_write_bytecode = True

import argparse
from pathlib import Path

import gapps_image


def error(message: str) -> SystemExit:
    return SystemExit(f"GApps system image verifier: {message}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--system",
        type=Path,
        help="a staged or packaged system directory containing gapps/manifest.json, guest/system.img and release-manifest.json",
    )
    parser.add_argument("--artifact", type=Path, help="a standalone gapps/ artifact directory")
    parser.add_argument("--release", type=Path, help="the stock release directory --artifact or --system was built from")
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
    accepted = gapps_image.read_accepted(args.accepted, error) if args.accepted is not None else None

    if args.system is not None:
        if args.artifact is not None:
            raise error("--system and --artifact are mutually exclusive")
        system = args.system.resolve()
        stock = args.release.resolve() if args.release is not None else None
        manifest = gapps_image.verify_staged_system(
            system, error, pin=pin, accepted=accepted, stock_release=stock
        )
        print(
            f"verified staged GApps system of {system.name}: "
            f"{manifest['gapps']['name']} {manifest['gapps']['version']} ({manifest['gapps']['profile']})"
        )
        return

    if args.artifact is not None:
        artifact = args.artifact.resolve()
        if args.release is not None:
            manifest = gapps_image.verify_against_release(
                artifact, args.release.resolve(), error, pin=pin, accepted=accepted
            )
        else:
            _, manifest = gapps_image.check_gapps_directory(
                artifact, error, pin=pin, accepted=accepted
            )
        print(
            f"verified GApps artifact for {manifest['release_id']}: "
            f"{manifest['gapps']['name']} {manifest['gapps']['version']} ({manifest['gapps']['profile']})"
        )
        return

    raise error("supply either --system or --artifact")


if __name__ == "__main__":
    main()
