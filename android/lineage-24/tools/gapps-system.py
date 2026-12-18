#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""Build, verify, describe and install the MindTheGapps companion system image.

    gapps-system.py prepare [--no-fetch]
    gapps-system.py build --release DIR --output DIR [--gapps-inputs PATH] [--no-fetch]
    gapps-system.py verify --artifact DIR [--release DIR] [--pin] [--accepted]
    gapps-system.py describe --artifact DIR [--archives yes|no]
    gapps-system.py install --artifact DIR --release DIR [--destination-root DIR]
"""

from __future__ import annotations

__import__("sys").dont_write_bytecode = True

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import gapps_image  # noqa: E402
import magisk_image  # noqa: E402

_ARTIFACTS = str(Path(__file__).resolve().parents[3] / "kernel/common/artifacts")
if _ARTIFACTS not in sys.path:
    sys.path.insert(0, _ARTIFACTS)
import contract_checks  # noqa: E402


def error(message: str) -> SystemExit:
    return SystemExit(f"GApps system builder: {message}")


def prepare_archive(repo: Path, pin: gapps_image.Pin, *, no_fetch: bool) -> Path:
    """Resolve the pinned GitHub release through the shared dependency cache."""
    cache = Path(os.environ.get("UML_DEPENDENCY_CACHE") or repo / ".build/dependency-cache").absolute()
    name = gapps_image.zip_filename(pin.version)
    archive = cache / "archives" / f"{pin.zip_sha256}-{name}"
    if pin.zip_size > gapps_image.MAX_GAPPS_ZIP_SIZE:
        raise error(f"pinned GApps archive is too large: {pin.zip_size} bytes")
    if archive.is_dir():
        raise error(f"expected a cached GApps archive file: {archive}")
    if archive.is_symlink() or archive.exists():
        return gapps_image.resolve_pinned_zip(archive, pin, error)
    if no_fetch:
        raise error(f"missing cached GApps archive with --no-fetch: {archive}")

    # Upstream publishes one repository per Android version and architecture.
    android_version = pin.version.split("-", 1)[0]
    project = f"{gapps_image.GAPPS_NAME}/{android_version}-{pin.arch}"
    url = f"https://github.com/{project}/releases/download/{Path(name).stem}/{name}"
    with tempfile.TemporaryDirectory(prefix="gapps-prepare.") as raw:
        manifest = Path(raw) / "archives.tsv"
        manifest.write_text(f"name\turl\tsha256\n{name}\t{url}\t{pin.zip_sha256}\n", encoding="utf-8")
        result = subprocess.run(
            [str(repo / "dependencies/prepare.sh"), "--archive-manifest", str(manifest), "--cache", str(cache)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
            timeout=1350,  # prepare.sh can make four 300-second attempts.
            check=False,
        )
        if result.returncode:
            detail = result.stderr.strip().splitlines()
            raise error(f"cannot prepare {name}: {detail[-1] if detail else result.returncode}")
    return gapps_image.resolve_pinned_zip(archive, pin, error)


def cmd_prepare(args: argparse.Namespace) -> None:
    pin = gapps_image.read_pin(args.pin, error)
    print(prepare_archive(args.repo.resolve(), pin, no_fetch=args.no_fetch))


def _clone_or_copy(source: Path, destination: Path) -> None:
    cloned = subprocess.run(
        ["cp", "-c", str(source), str(destination)],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        check=False,
    )
    if cloned.returncode != 0:
        shutil.copyfile(source, destination, follow_symlinks=False)
    shutil.copymode(source, destination, follow_symlinks=False)


def build_artifact(
    *,
    release: Path,
    output: Path,
    gapps_inputs: Path | None = None,
    no_fetch: bool = False,
    pin_path: Path = gapps_image.PIN_PATH,
    fsck_erofs: Path | None = None,
    mkfs_erofs: Path | None = None,
    emulator: Path | None = None,
    seven_zip: Path | None = None,
    repo: Path = gapps_image.REPO_ROOT,
) -> Path:
    if any(not path.is_absolute() for path in (release, output, gapps_inputs) if path is not None):
        raise error("--release, --gapps-inputs and --output must be absolute local paths")
    magisk_image.real_directory(release, "the release directory", error)
    pin = gapps_image.read_pin(pin_path, error)
    fsck_bin = gapps_image.resolve_erofs_tool(fsck_erofs, "fsck.erofs", error)
    mkfs_bin = gapps_image.resolve_erofs_tool(mkfs_erofs, "mkfs.erofs", error)

    launcher = emulator or repo / ".build/presets/macos-android17/bin/uml-darwin-android17"
    extractor = str(seven_zip) if seven_zip else "7zz"
    if not launcher.is_file() or not os.access(launcher, os.X_OK):
        raise error("the ART pass requires the macos-android17 launcher (or --emulator)")
    resolved = shutil.which(extractor)
    if resolved is None:
        raise error("the ART pass requires 7zz (or --seven-zip) with GPT and Ext support")

    if output.is_symlink() or (output.exists() and (not output.is_dir() or any(output.iterdir()))):
        raise error(f"--output already exists and is not an empty real directory: {output}")
    zip_path = (
        gapps_image.resolve_pinned_zip(gapps_inputs, pin, error)
        if gapps_inputs is not None
        else prepare_archive(repo, pin, no_fetch=no_fetch)
    )
    if output.exists():
        output.rmdir()
    output.parent.mkdir(parents=True, exist_ok=True)
    scratch = Path(tempfile.mkdtemp(prefix=f".{output.name}.", dir=output.parent))
    try:
        staged = scratch / output.name
        staged.mkdir(mode=0o755)
        out_disk = staged / gapps_image.ARTIFACT_DISK_NAME
        out_layout = staged / gapps_image.ARTIFACT_LAYOUT_NAME
        manifest = gapps_image.assemble_gapps_system_disk(
            release_dir=release,
            pin=pin,
            zip_path=zip_path,
            fsck_erofs=fsck_bin,
            mkfs_erofs=mkfs_bin,
            emulator=launcher.resolve(),
            seven_zip=Path(resolved).resolve(),
            out_disk=out_disk,
            out_layout=out_layout,
            repo=repo,
            error=error,
        )
        manifest_bytes = (json.dumps(manifest, indent=2, sort_keys=True) + "\n").encode("utf-8")
        (staged / gapps_image.MANIFEST_NAME).write_bytes(manifest_bytes)
        os.chmod(staged / gapps_image.MANIFEST_NAME, 0o644)
        os.chmod(out_disk, 0o644)
        os.chmod(out_layout, 0o644)
        gapps_image.verify_against_release(staged, release, error, pin=pin)
        os.replace(staged, output)
        scratch.rmdir()
    except BaseException:
        shutil.rmtree(scratch, ignore_errors=True)
        raise
    return output


def cmd_build(args: argparse.Namespace) -> None:
    out = build_artifact(
        release=args.release,
        gapps_inputs=args.gapps_inputs,
        no_fetch=args.no_fetch,
        output=args.output,
        pin_path=args.pin,
        fsck_erofs=args.fsck_erofs,
        mkfs_erofs=args.mkfs_erofs,
        emulator=args.emulator,
        seven_zip=args.seven_zip,
        repo=args.repo.resolve(),
    )
    print(f"built GApps artifact: {out}")


def cmd_verify(args: argparse.Namespace) -> None:
    artifact = args.artifact.resolve()
    pin = gapps_image.read_pin(args.pin, error) if args.pin is not None else None
    accepted = gapps_image.read_accepted(args.accepted, error) if args.accepted is not None else None
    if args.release is not None:
        manifest = gapps_image.verify_against_release(
            artifact, args.release.resolve(), error, pin=pin, accepted=accepted
        )
    else:
        _, manifest = gapps_image.check_gapps_directory(artifact, error, pin=pin, accepted=accepted)
    print(
        f"verified GApps artifact for {manifest['release_id']}: "
        f"{manifest['gapps']['name']} {manifest['gapps']['version']} ({manifest['gapps']['profile']})"
    )


def cmd_describe(args: argparse.Namespace) -> None:
    artifact = args.artifact.resolve()
    manifest_bytes, manifest = gapps_image.check_gapps_directory(artifact, error)
    sys.stdout.write(gapps_image.render_accepted(manifest_bytes, manifest, archives=args.archives))


def cmd_install(args: argparse.Namespace) -> None:
    artifact = args.artifact.resolve()
    release = args.release.resolve()
    repo = args.repo.resolve()
    accepted = None
    if args.accepted is not None and args.accepted.is_file():
        candidate = gapps_image.read_accepted(args.accepted, error)
        rel_manifest = contract_checks.load_json_object(release / gapps_image.RELEASE_MANIFEST, error)
        if candidate["LINEAGE24_ACCEPTED_GAPPS_RELEASE_ID"] == rel_manifest.get("release_id"):
            accepted = candidate
    gapps_image.verify_against_release(artifact, release, error, accepted=accepted)
    rel_manifest = contract_checks.load_json_object(release / gapps_image.RELEASE_MANIFEST, error)
    dir_name = rel_manifest.get("directory_name") or release.name
    dest_root = (args.destination_root or (repo / gapps_image.INSTALLED_GAPPS)).resolve()
    dest_root.mkdir(parents=True, exist_ok=True)
    if dest_root.is_symlink():
        raise error("destination root must not be a symlink")
    destination = dest_root / dir_name
    if destination.exists() or destination.is_symlink():
        raise error(f"GApps artifact is already installed: {destination}")
    scratch = Path(tempfile.mkdtemp(prefix=f".{dir_name}.", dir=dest_root))
    try:
        staged = scratch / dir_name
        staged.mkdir(mode=0o755)
        for item in sorted(artifact.iterdir()):
            _clone_or_copy(item, staged / item.name)
        gapps_image.verify_against_release(staged, release, error, accepted=accepted)
        os.replace(staged, destination)
        scratch.rmdir()
    except BaseException:
        shutil.rmtree(scratch, ignore_errors=True)
        raise
    print(f"installed GApps artifact: {destination}")


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)

    inputs = argparse.ArgumentParser(add_help=False)
    inputs.add_argument("--pin", type=Path, default=gapps_image.PIN_PATH)
    inputs.add_argument("--repo", type=Path, default=gapps_image.REPO_ROOT)
    inputs.add_argument("--no-fetch", action="store_true", help="require the pinned archive to be available locally")

    prepare_p = sub.add_parser("prepare", parents=[inputs], help="cache the pinned archive and print its verified path")
    prepare_p.set_defaults(func=cmd_prepare)

    build_p = sub.add_parser("build", parents=[inputs])
    build_p.add_argument("--release", type=Path, required=True)
    build_p.add_argument(
        "--gapps-inputs", type=Path, help="use only this local ZIP or directory (default: prepare the pinned archive)"
    )
    build_p.add_argument("--output", type=Path, required=True)
    build_p.add_argument("--fsck-erofs", type=Path, default=None)
    build_p.add_argument("--mkfs-erofs", type=Path, default=None)
    build_p.add_argument("--emulator", type=Path, help="Android 17 launcher for offline ART (default: macos-android17)")
    build_p.add_argument("--seven-zip", type=Path, help="7zz executable for GPT and Ext extraction")
    build_p.set_defaults(func=cmd_build)

    verify_p = sub.add_parser("verify")
    verify_p.add_argument("--artifact", type=Path, required=True)
    verify_p.add_argument("--release", type=Path, default=None)
    verify_p.add_argument("--pin", nargs="?", type=Path, const=gapps_image.PIN_PATH, default=None)
    verify_p.add_argument(
        "--accepted",
        nargs="?",
        type=Path,
        const=gapps_image.REPO_ROOT / gapps_image.ACCEPTED_DESCRIPTOR,
        default=None,
    )
    verify_p.set_defaults(func=cmd_verify)

    desc_p = sub.add_parser("describe")
    desc_p.add_argument("--artifact", type=Path, required=True)
    desc_p.add_argument("--archives", choices=gapps_image.ARCHIVE_STATES, default="yes")
    desc_p.set_defaults(func=cmd_describe)

    inst_p = sub.add_parser("install")
    inst_p.add_argument("--artifact", type=Path, required=True)
    inst_p.add_argument("--release", type=Path, required=True)
    inst_p.add_argument("--destination-root", type=Path, default=None)
    inst_p.add_argument("--repo", type=Path, default=gapps_image.REPO_ROOT)
    inst_p.add_argument(
        "--accepted",
        type=Path,
        default=gapps_image.REPO_ROOT / gapps_image.ACCEPTED_DESCRIPTOR,
    )
    inst_p.set_defaults(func=cmd_install)

    args = parser.parse_args(argv)
    args.func(args)


if __name__ == "__main__":
    main()
