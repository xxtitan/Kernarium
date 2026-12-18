#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""Verify a KernelSU init_boot image or staged system's ksu/ directory."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.dont_write_bytecode = True

import ksu_image  # noqa: E402
import magisk_image  # noqa: E402


def error(message: str) -> SystemExit:
    return SystemExit(f"KernelSU boot image verifier: {message}")


def regular_file(path: Path, label: str) -> Path:
    if path.is_symlink() or not path.is_file():
        raise error(f"{label} must be a regular non-symlink file: {path}")
    return path


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--system",
        type=Path,
        help="a staged or packaged system directory containing ksu/, guest/system.img and release-manifest.json",
    )
    parser.add_argument("--artifact", type=Path, help="a standalone ksu/ artifact directory")
    parser.add_argument(
        "--release", type=Path, help="the release directory --artifact was built from"
    )
    parser.add_argument("--image", type=Path, help="the synthesized init_boot-ksu.img")
    parser.add_argument(
        "--ksu-inputs", type=Path, help="directory containing the four pinned inputs"
    )
    parser.add_argument("--stock-image", type=Path, help="the stock init_boot image")
    parser.add_argument("--disk", type=Path, help="the system disk holding the stock init_boot")
    parser.add_argument("--layout", type=Path, help="the release's partition layout")
    parser.add_argument(
        "--pin",
        nargs="?",
        type=Path,
        const=ksu_image.PIN_PATH,
        help="require the pinned inputs from metadata/kernelsu.env",
    )
    args = parser.parse_args()

    pin = ksu_image.read_pin(args.pin, error) if args.pin is not None else None
    if args.system is not None:
        if any(
            value is not None
            for value in (
                args.artifact,
                args.release,
                args.image,
                args.ksu_inputs,
                args.stock_image,
                args.disk,
                args.layout,
            )
        ):
            raise error("--system cannot be combined with other file or directory arguments")
        system = args.system.resolve()
        manifest = ksu_image.verify_against_release(
            system / ksu_image.KSU_DIRECTORY, system, error, pin=pin
        )
        print(
            f"verified KernelSU files of {system.name}: "
            f"{manifest['kernelsu']['name']} {manifest['kernelsu']['version_name']}"
        )
        return

    if args.artifact is not None:
        if args.release is None:
            raise error("--artifact requires --release")
        manifest = ksu_image.verify_against_release(
            args.artifact.resolve(), args.release.resolve(), error, pin=pin
        )
        print(
            f"verified KernelSU artifact for {manifest['release_id']}: "
            f"{manifest['kernelsu']['name']} {manifest['kernelsu']['version_name']}"
        )
        return

    if args.image is None or args.ksu_inputs is None:
        raise error("supply --system, --artifact/--release, or --image with --ksu-inputs")
    if (args.stock_image is None) == (args.disk is None):
        raise error("supply either --stock-image or --disk with --layout")
    effective_pin = pin or ksu_image.read_pin(ksu_image.PIN_PATH, error)
    payloads = ksu_image.read_pinned_inputs(args.ksu_inputs, effective_pin, error)
    if args.stock_image is not None:
        stock = magisk_image.read_file(
            args.stock_image, magisk_image.MAX_BOOT_IMAGE, "the stock image", error
        )
    else:
        if args.layout is None:
            raise error("--disk requires --layout")
        layout = magisk_image.read_layout(args.layout, error)
        stock = magisk_image.read_partition(
            regular_file(args.disk, "system disk"), layout, "init_boot", error
        )
    patched = magisk_image.read_file(args.image, len(stock), "the KernelSU image", error)
    ksu_image.verify_patched(patched, stock, payloads, error)
    print(f"verified KernelSU init_boot: {args.image}")


if __name__ == "__main__":
    main()
