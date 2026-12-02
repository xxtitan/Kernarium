#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""Build, verify, describe and install the KernelSU artifact of an Android release.

    ksu-boot.py build --release DIR --ksu-inputs DIR --output DIR
    ksu-boot.py verify --artifact DIR [--release DIR] [--pin] [--accepted]
    ksu-boot.py describe --artifact DIR [--archives yes|no]
    ksu-boot.py install --artifact DIR --release DIR [--destination-root DIR]
"""

from __future__ import annotations

__import__("sys").dont_write_bytecode = True

import argparse
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path, PurePosixPath

sys.path.insert(0, str(Path(__file__).resolve().parent))

import ksu_image  # noqa: E402
import magisk_image  # noqa: E402

_ARTIFACTS = str(Path(__file__).resolve().parents[3] / "kernel/common/artifacts")
if _ARTIFACTS not in sys.path:
    sys.path.insert(0, _ARTIFACTS)
import contract_checks  # noqa: E402

RUNS = 2


def error(message: str) -> SystemExit:
    return SystemExit(f"KernelSU boot builder: {message}")


def _write_new(path: Path, data: bytes, mode: int = 0o644) -> None:
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
    descriptor = os.open(path, flags, mode)
    with os.fdopen(descriptor, "wb") as handle:
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())


def build_artifact(
    *,
    release: Path,
    ksu_inputs: Path,
    output: Path,
    pin_path: Path = ksu_image.PIN_PATH,
    repo: Path = ksu_image.REPO_ROOT,
) -> Path:
    if not release.is_absolute() or not ksu_inputs.is_absolute() or not output.is_absolute():
        raise error("--release, --ksu-inputs and --output must be absolute local paths")
    magisk_image.real_directory(release, "the release directory", error)
    pin = ksu_image.read_pin(pin_path, error)
    payloads = ksu_image.read_pinned_inputs(ksu_inputs, pin, error)

    manifest_path = magisk_image.real_path_below(release, ksu_image.RELEASE_MANIFEST, error)
    release_manifest_bytes = magisk_image.read_file(
        manifest_path, magisk_image.MAX_MANIFEST, "the release manifest", error
    )
    release_manifest = contract_checks.parse_json_object(
        release_manifest_bytes, str(manifest_path), error
    )
    release_id = release_manifest.get("release_id")
    if not isinstance(release_id, str) or ksu_image.RELEASE_ID_RE.fullmatch(release_id) is None:
        raise error("the release manifest has no valid release_id")

    disk = magisk_image.real_path_below(release, ksu_image.SYSTEM_DISK, error)
    layout = magisk_image.read_layout(
        magisk_image.real_path_below(release, ksu_image.PARTITION_LAYOUT, error), error
    )
    stock = magisk_image.read_partition(disk, layout, "init_boot", error)

    results = [ksu_image.build_patched_boot_image(stock, payloads, error) for _ in range(RUNS)]
    if any(candidate != results[0] for candidate in results[1:]):
        raise error("synthesizing init_boot-ksu.img twice produced differing outputs")
    patched = results[0]
    ksu_image.verify_patched(patched, stock, payloads, error)

    manifest = ksu_image.build_manifest_record(
        release_id=release_id,
        release_manifest_sha256=magisk_image.sha256_bytes(release_manifest_bytes),
        stock_init_boot_sha256=magisk_image.sha256_bytes(stock),
        patched_bytes=patched,
        pin=pin,
        payloads=payloads,
        repo=repo,
        error=error,
    )
    manifest_bytes = (json.dumps(manifest, indent=2, sort_keys=True) + "\n").encode("utf-8")

    if output.exists() or output.is_symlink():
        if output.is_symlink() or not output.is_dir() or any(output.iterdir()):
            raise error(f"--output already exists and is not an empty real directory: {output}")
        output.rmdir()
    output.parent.mkdir(parents=True, exist_ok=True)
    scratch = Path(tempfile.mkdtemp(prefix=f".{output.name}.", dir=output.parent))
    try:
        staged = scratch / output.name
        staged.mkdir(mode=0o755)
        _write_new(staged / ksu_image.MANIFEST_NAME, manifest_bytes, 0o644)
        _write_new(staged / ksu_image.PATCHED_NAME, patched, 0o644)
        _write_new(staged / PurePosixPath(manifest["apk"]["path"]).name, payloads.apk, 0o644)
        _write_new(
            staged / PurePosixPath(manifest["meta_overlayfs"]["path"]).name, payloads.meta_overlayfs, 0o644
        )
        _write_new(staged / PurePosixPath(manifest["resusfs"]["path"]).name, payloads.resusfs, 0o644)
        _write_new(staged / PurePosixPath(manifest["ksu_susfs"]["path"]).name, payloads.ksu_susfs, 0o755)
        ksu_image.verify_against_release(staged, release, error, pin=pin)
        os.replace(staged, output)
        scratch.rmdir()
    except BaseException:
        shutil.rmtree(scratch, ignore_errors=True)
        raise
    return output


def cmd_build(args: argparse.Namespace) -> None:
    out = build_artifact(
        release=args.release,
        ksu_inputs=args.ksu_inputs,
        output=args.output,
        pin_path=args.pin,
        repo=args.repo.resolve(),
    )
    print(f"built KernelSU artifact: {out}")


def cmd_verify(args: argparse.Namespace) -> None:
    artifact = args.artifact.resolve()
    pin = ksu_image.read_pin(args.pin, error) if args.pin is not None else None
    accepted = ksu_image.read_accepted(args.accepted, error) if args.accepted is not None else None
    if args.release is not None:
        manifest = ksu_image.verify_against_release(
            artifact, args.release.resolve(), error, pin=pin, accepted=accepted
        )
    else:
        _, manifest, _ = ksu_image.check_ksu_directory(artifact, error, pin=pin, accepted=accepted)
    print(
        f"verified KernelSU artifact for {manifest['release_id']}: "
        f"{manifest['kernelsu']['name']} {manifest['kernelsu']['version_name']}"
    )


def cmd_describe(args: argparse.Namespace) -> None:
    artifact = args.artifact.resolve()
    manifest_bytes, manifest, _ = ksu_image.check_ksu_directory(artifact, error)
    sys.stdout.write(ksu_image.render_accepted(manifest_bytes, manifest, archives=args.archives))


def cmd_install(args: argparse.Namespace) -> None:
    artifact = args.artifact.resolve()
    release = args.release.resolve()
    repo = args.repo.resolve()
    accepted = None
    if args.accepted is not None and args.accepted.is_file():
        candidate = ksu_image.read_accepted(args.accepted, error)
        rel_manifest = contract_checks.load_json_object(release / ksu_image.RELEASE_MANIFEST, error)
        if candidate["LINEAGE24_ACCEPTED_KSU_RELEASE_ID"] == rel_manifest.get("release_id"):
            accepted = candidate
    ksu_image.verify_against_release(artifact, release, error, accepted=accepted)
    rel_manifest = contract_checks.load_json_object(release / ksu_image.RELEASE_MANIFEST, error)
    dir_name = rel_manifest.get("directory_name") or release.name
    dest_root = (args.destination_root or (repo / ksu_image.INSTALLED_KSU)).resolve()
    dest_root.mkdir(parents=True, exist_ok=True)
    if dest_root.is_symlink():
        raise error("destination root must not be a symlink")
    destination = dest_root / dir_name
    if destination.exists() or destination.is_symlink():
        raise error(f"KernelSU artifact is already installed: {destination}")
    scratch = Path(tempfile.mkdtemp(prefix=f".{dir_name}.", dir=dest_root))
    try:
        staged = scratch / dir_name
        staged.mkdir(mode=0o755)
        for item in sorted(artifact.iterdir()):
            shutil.copyfile(item, staged / item.name, follow_symlinks=False)
            shutil.copymode(item, staged / item.name, follow_symlinks=False)
        ksu_image.verify_against_release(staged, release, error, accepted=accepted)
        os.replace(staged, destination)
        scratch.rmdir()
    except BaseException:
        shutil.rmtree(scratch, ignore_errors=True)
        raise
    print(f"installed KernelSU artifact: {destination}")


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)

    build_p = sub.add_parser("build")
    build_p.add_argument("--release", type=Path, required=True)
    build_p.add_argument("--ksu-inputs", type=Path, required=True)
    build_p.add_argument("--output", type=Path, required=True)
    build_p.add_argument("--pin", type=Path, default=ksu_image.PIN_PATH)
    build_p.add_argument("--repo", type=Path, default=ksu_image.REPO_ROOT)

    verify_p = sub.add_parser("verify")
    verify_p.add_argument("--artifact", type=Path, required=True)
    verify_p.add_argument("--release", type=Path)
    verify_p.add_argument("--pin", nargs="?", type=Path, const=ksu_image.PIN_PATH)
    verify_p.add_argument(
        "--accepted", nargs="?", type=Path, const=ksu_image.REPO_ROOT / ksu_image.ACCEPTED_DESCRIPTOR
    )

    desc_p = sub.add_parser("describe")
    desc_p.add_argument("--artifact", type=Path, required=True)
    desc_p.add_argument("--archives", choices=ksu_image.ARCHIVE_STATES, default="yes")

    inst_p = sub.add_parser("install")
    inst_p.add_argument("--artifact", type=Path, required=True)
    inst_p.add_argument("--release", type=Path, required=True)
    inst_p.add_argument("--destination-root", type=Path)
    inst_p.add_argument("--accepted", type=Path, default=ksu_image.REPO_ROOT / ksu_image.ACCEPTED_DESCRIPTOR)
    inst_p.add_argument("--repo", type=Path, default=ksu_image.REPO_ROOT)

    args = parser.parse_args(argv)
    if args.command == "build":
        cmd_build(args)
    elif args.command == "verify":
        cmd_verify(args)
    elif args.command == "describe":
        cmd_describe(args)
    elif args.command == "install":
        cmd_install(args)


if __name__ == "__main__":
    main()
