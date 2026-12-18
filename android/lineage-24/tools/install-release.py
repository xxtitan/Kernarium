#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later

from __future__ import annotations

import argparse
import os
import shutil
import sys
import tempfile
from contextlib import ExitStack
from pathlib import Path

sys.dont_write_bytecode = True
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


def stage_companion(
    source: Path, staging: Path, release: Path, release_id: str, label: str, module, id_key: str
) -> None:
    def error(message: str):
        fail(f"{label}: {message}")

    descriptor = module.REPO_ROOT / module.ACCEPTED_DESCRIPTOR
    accepted = None
    if descriptor.is_file():
        candidate = module.read_accepted(descriptor, error)
        if candidate[id_key] == release_id:
            accepted = candidate
    module.verify_against_release(source, release, error, accepted=accepted)
    staging.mkdir()
    for item in source.iterdir():
        shutil.copy(item, staging / item.name, follow_symlinks=False)
    module.verify_against_release(staging, release, error, accepted=accepted)


def publish(staged: dict[str, Path], destinations: dict[str, Path]) -> None:
    """Publish the release last and return earlier moves to staging on failure."""
    with ExitStack() as rollback:
        for label, destination in destinations.items():
            os.replace(staged[label], destination)
            rollback.callback(os.replace, destination, staged[label])
        rollback.pop_all()
    for label, destination in destinations.items():
        print(f"installed {label}: {destination}")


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
    name = manifest["directory_name"]
    destinations = {}
    if args.aot_artifact is not None:
        destinations["AOT artifact"] = destination_root.parent / "aot" / name
    if args.ksu_artifact is not None:
        destinations["KernelSU artifact"] = destination_root.parent / "ksu" / name
    if args.gapps_artifact is not None:
        destinations["GApps artifact"] = destination_root.parent / "gapps" / name
    destinations["Android release"] = destination_root / name
    for label, destination in destinations.items():
        if destination.parent.is_symlink():
            fail(f"{label} destination root must not be a symlink")
        if os.path.lexists(destination):
            fail(f"{label} is already installed")

    with ExitStack() as scratch:
        staged = {}
        for label, destination in destinations.items():
            destination.parent.mkdir(parents=True, exist_ok=True)
            parent = scratch.enter_context(
                tempfile.TemporaryDirectory(prefix=f".{name}.", dir=destination.parent)
            )
            staged[label] = Path(parent) / name
        release = staged["Android release"]
        release.mkdir()
        copy_declared(source, release, manifest)
        verify_release(release, android_root, acceptance_path=acceptance)
        if args.aot_artifact is not None:
            accepted = android_root / "metadata/accepted-aot.env"
            try:
                aot_accepted = None
                if (
                    accepted.is_file()
                    and release_artifact.read_accepted(accepted)[
                        "LINEAGE24_ACCEPTED_AOT_RELEASE_ID"
                    ]
                    == manifest["release_id"]
                ):
                    aot_accepted = accepted
                release_artifact.install(
                    args.aot_artifact,
                    release,
                    staged["AOT artifact"].parent,
                    repo=outer_root,
                    accepted=aot_accepted,
                )
            except release_artifact.ArtifactError as error:
                fail(f"AOT artifact: {error}")
        if args.ksu_artifact is not None:
            stage_companion(
                args.ksu_artifact,
                staged["KernelSU artifact"],
                release,
                manifest["release_id"],
                "KernelSU artifact",
                ksu_image,
                "LINEAGE24_ACCEPTED_KSU_RELEASE_ID",
            )
        if args.gapps_artifact is not None:
            stage_companion(
                args.gapps_artifact,
                staged["GApps artifact"],
                release,
                manifest["release_id"],
                "GApps artifact",
                gapps_image,
                "LINEAGE24_ACCEPTED_GAPPS_RELEASE_ID",
            )
        publish(staged, destinations)


if __name__ == "__main__":
    main()
