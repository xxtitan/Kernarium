#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later

from __future__ import annotations

__import__("sys").dont_write_bytecode = True

import argparse
import os
import shutil
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "tools/aot"))

import gapps_image  # noqa: E402
import ksu_image  # noqa: E402
import release_artifact  # noqa: E402
from release_common import (  # noqa: E402
    fail,
    load_manifest,
    payload_specs,
    render_acceptance,
    verify_release,
)


def reject_nonlocal_syntax(raw: str) -> None:
    if "://" in raw or (":" in raw and not raw.startswith("/")) or "@" in raw:
        fail("release source must use local filesystem path syntax")


def copy_declared(source: Path, staging: Path, manifest: dict) -> None:
    """Copy the manifest and every file it declares, the root files among them."""
    paths = ["release-manifest.json", *sorted(payload_specs(manifest))]
    for relative in paths:
        source_path = source / relative
        destination = staging / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source_path, destination, follow_symlinks=False)
        shutil.copymode(source_path, destination, follow_symlinks=False)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--source", required=True)
    parser.add_argument("--destination-root", type=Path)
    parser.add_argument("--acceptance", type=Path)
    parser.add_argument(
        "--print-acceptance",
        action="store_true",
        help=(
            "print the accepted-release.env text that selects the candidate, "
            "after checking the candidate against it, and install nothing"
        ),
    )
    parser.add_argument(
        "--aot-artifact",
        type=Path,
        help=(
            "an AOT artifact built from this release (tools/aot/release_artifact.py); "
            "checked against the release before it is installed, then installed "
            "beside the releases, in the aot directory of the destination root's parent"
        ),
    )
    parser.add_argument(
        "--ksu-artifact",
        type=Path,
        help=(
            "a KernelSU artifact built from this release (android/lineage-24/tools/ksu-boot.py); "
            "checked against the release before it is installed, then installed "
            "beside the releases, in the ksu directory of the destination root's parent"
        ),
    )
    parser.add_argument(
        "--gapps-artifact",
        type=Path,
        help=(
            "a MindTheGapps companion artifact built from this release "
            "(android/lineage-24/tools/gapps-system.py); checked against the release "
            "before it is installed, then installed beside the releases, in the gapps "
            "directory of the destination root's parent"
        ),
    )
    args = parser.parse_args()

    reject_nonlocal_syntax(args.source)
    source = Path(args.source)
    if not source.is_absolute():
        fail("release source must be an absolute local path")

    android_root = Path(__file__).resolve().parents[1]
    if args.print_acceptance:
        if (
            args.destination_root
            or args.acceptance
            or args.aot_artifact
            or args.ksu_artifact
            or args.gapps_artifact
        ):
            fail("--print-acceptance takes only --source")
        text = render_acceptance(load_manifest(source))
        with tempfile.TemporaryDirectory(prefix="print-acceptance.") as scratch:
            descriptor = Path(scratch) / "accepted-release.env"
            descriptor.write_text(text, encoding="utf-8")
            # The verifiers report what they checked on standard output, in
            # this process and in the tools it runs. Standard error carries
            # that report so standard output is the descriptor alone.
            sys.stdout.flush()
            saved_stdout = os.dup(1)
            os.dup2(2, 1)
            try:
                # A candidate is accepted for the tree it was built from: its Magisk
                # release is the one the tracked pin names. An accepted release that
                # is installed later is history, bound by its descriptor instead.
                verify_release(
                    source,
                    android_root,
                    acceptance_path=descriptor,
                    pin=android_root / "metadata/magisk.env",
                )
            finally:
                sys.stdout.flush()
                os.dup2(saved_stdout, 1)
                os.close(saved_stdout)
        sys.stdout.write(text)
        return

    outer_root = android_root.parents[1]
    destination_root = args.destination_root or outer_root / ".build/android/releases"
    acceptance = args.acceptance or android_root / "metadata/accepted-release.env"
    if not destination_root.is_absolute():
        fail("destination root must be an absolute local path")
    if not acceptance.is_absolute():
        acceptance = (Path.cwd() / acceptance).resolve()

    manifest = verify_release(source, android_root, acceptance_path=acceptance)
    aot_artifact = None
    aot_accepted = None
    if args.aot_artifact is not None:
        aot_artifact = args.aot_artifact
        if not aot_artifact.is_absolute():
            aot_artifact = (Path.cwd() / aot_artifact).resolve()
        # An accepted descriptor that names this release selects its artifact.
        accepted = android_root / "metadata/accepted-aot.env"
        try:
            if (
                accepted.is_file()
                and release_artifact.read_accepted(accepted)["LINEAGE24_ACCEPTED_AOT_RELEASE_ID"]
                == manifest["release_id"]
            ):
                aot_accepted = accepted
            release_artifact.verify(
                aot_artifact, repo=outer_root, release=source, accepted=aot_accepted
            )
        except release_artifact.ArtifactError as error:
            fail(f"AOT artifact: {error}")
    ksu_artifact = None
    ksu_accepted = None
    if args.ksu_artifact is not None:
        ksu_artifact = args.ksu_artifact
        if not ksu_artifact.is_absolute():
            ksu_artifact = (Path.cwd() / ksu_artifact).resolve()
        accepted_ksu_path = android_root / "metadata/accepted-ksu.env"
        if accepted_ksu_path.is_file():
            candidate_ksu = ksu_image.read_accepted(accepted_ksu_path, lambda msg: fail(f"KernelSU artifact: {msg}"))
            if candidate_ksu["LINEAGE24_ACCEPTED_KSU_RELEASE_ID"] == manifest["release_id"]:
                ksu_accepted = candidate_ksu
        ksu_image.verify_against_release(
            ksu_artifact, source, lambda msg: fail(f"KernelSU artifact: {msg}"), accepted=ksu_accepted
        )
    gapps_artifact = None
    gapps_accepted = None
    if args.gapps_artifact is not None:
        gapps_artifact = args.gapps_artifact
        if not gapps_artifact.is_absolute():
            gapps_artifact = (Path.cwd() / gapps_artifact).resolve()
        accepted_gapps_path = android_root / "metadata/accepted-gapps.env"
        if accepted_gapps_path.is_file():
            candidate_gapps = gapps_image.read_accepted(
                accepted_gapps_path, lambda msg: fail(f"GApps artifact: {msg}")
            )
            if candidate_gapps["LINEAGE24_ACCEPTED_GAPPS_RELEASE_ID"] == manifest["release_id"]:
                gapps_accepted = candidate_gapps
        gapps_image.verify_against_release(
            gapps_artifact, source, lambda msg: fail(f"GApps artifact: {msg}"), accepted=gapps_accepted
        )
    destination_root.mkdir(parents=True, exist_ok=True)
    if destination_root.is_symlink():
        fail("destination root must not be a symlink")
    destination = destination_root / manifest["directory_name"]
    if destination.exists() or destination.is_symlink():
        fail("accepted release is already installed")

    staging_parent = Path(
        tempfile.mkdtemp(prefix=f".{manifest['directory_name']}.", dir=destination_root)
    )
    staging_path = staging_parent / manifest["directory_name"]
    staging_path.mkdir()
    try:
        copy_declared(source, staging_path, manifest)
        verify_release(staging_path, android_root, acceptance_path=acceptance)
        os.replace(staging_path, destination)
        staging_parent.rmdir()
    except BaseException:
        shutil.rmtree(staging_parent, ignore_errors=True)
        raise

    print(f"installed Android release: {destination}")
    if aot_artifact is not None:
        try:
            installed = release_artifact.install(
                aot_artifact,
                destination,
                destination_root.parent / "aot",
                repo=outer_root,
                accepted=aot_accepted,
            )
        except release_artifact.ArtifactError as error:
            fail(f"AOT artifact: {error}")
        print(f"installed AOT artifact: {installed}")
    if ksu_artifact is not None:
        ksu_root = destination_root.parent / "ksu"
        ksu_root.mkdir(parents=True, exist_ok=True)
        if ksu_root.is_symlink():
            fail("KernelSU destination root must not be a symlink")
        ksu_dest = ksu_root / manifest["directory_name"]
        if ksu_dest.exists() or ksu_dest.is_symlink():
            fail("KernelSU artifact is already installed")
        ksu_parent = Path(tempfile.mkdtemp(prefix=f".{manifest['directory_name']}.", dir=ksu_root))
        ksu_stage = ksu_parent / manifest["directory_name"]
        ksu_stage.mkdir()
        try:
            for item in sorted(ksu_artifact.iterdir()):
                shutil.copyfile(item, ksu_stage / item.name, follow_symlinks=False)
                shutil.copymode(item, ksu_stage / item.name, follow_symlinks=False)
            ksu_image.verify_against_release(
                ksu_stage, destination, lambda msg: fail(f"KernelSU artifact: {msg}"), accepted=ksu_accepted
            )
            os.replace(ksu_stage, ksu_dest)
            ksu_parent.rmdir()
        except BaseException:
            shutil.rmtree(ksu_parent, ignore_errors=True)
            raise
        print(f"installed KernelSU artifact: {ksu_dest}")
    if gapps_artifact is not None:
        gapps_root = destination_root.parent / "gapps"
        gapps_root.mkdir(parents=True, exist_ok=True)
        if gapps_root.is_symlink():
            fail("GApps destination root must not be a symlink")
        gapps_dest = gapps_root / manifest["directory_name"]
        if gapps_dest.exists() or gapps_dest.is_symlink():
            fail("GApps artifact is already installed")
        gapps_parent = Path(tempfile.mkdtemp(prefix=f".{manifest['directory_name']}.", dir=gapps_root))
        gapps_stage = gapps_parent / manifest["directory_name"]
        gapps_stage.mkdir()
        try:
            for item in sorted(gapps_artifact.iterdir()):
                shutil.copyfile(item, gapps_stage / item.name, follow_symlinks=False)
                shutil.copymode(item, gapps_stage / item.name, follow_symlinks=False)
            gapps_image.verify_against_release(
                gapps_stage, destination, lambda msg: fail(f"GApps artifact: {msg}"), accepted=gapps_accepted
            )
            os.replace(gapps_stage, gapps_dest)
            gapps_parent.rmdir()
        except BaseException:
            shutil.rmtree(gapps_parent, ignore_errors=True)
            raise
        print(f"installed GApps artifact: {gapps_dest}")


if __name__ == "__main__":
    main()
