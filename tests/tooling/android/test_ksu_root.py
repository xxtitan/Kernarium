#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""The KernelSU companion artifact of an Android release.

Tests the pinned metadata, deterministic init_boot synthesis, verification,
installation, staging and embedded-artifact archive checks using synthetic
inputs: no third-party binary is tracked in the repository.
"""

from __future__ import annotations

__import__("sys").dont_write_bytecode = True

import argparse
import gzip
import hashlib
import io
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]


def configure(source_root: Path) -> None:
    global ROOT, contract_checks, ksu_image, magisk_fixture, magisk_image, release_inputs
    ROOT = source_root.resolve()
    for path in (
        ROOT / "tests/tooling/android",
        ROOT / "kernel/common/artifacts",
        ROOT / "android/lineage-24/tools",
    ):
        if str(path) not in sys.path:
            sys.path.insert(0, str(path))
    import contract_checks as cc  # noqa: PLC0415
    import ksu_image as ki  # noqa: PLC0415
    import magisk_fixture as mf  # noqa: PLC0415
    import magisk_image as mi  # noqa: PLC0415
    import release_inputs as ri  # noqa: PLC0415

    mf.configure(ROOT)
    contract_checks = cc
    ksu_image = ki
    magisk_fixture = mf
    magisk_image = mi
    release_inputs = ri


configure(ROOT)

RELEASE_ID = "20261201-los24-r99"
FAMILY = "lineage-24-mainline-6.18-4k"
DIRECTORY = f"lineage24-mainline6.18-4k-{RELEASE_ID}"


def run_py(script: Path, *arguments: object, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    merged = None if env is None else {**os.environ, **env}
    return subprocess.run(
        [sys.executable, "-B", str(script), *map(str, arguments)],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
        env=merged,
    )


class SyntheticKsuFixture:
    """Synthetic Android release, four pinned KernelSU inputs and matching pin."""

    def __init__(self, root: Path, *, compression: str = "raw") -> None:
        self.root = root
        self.repo = root / "repo"
        self.repo.mkdir(parents=True)
        for relative in ksu_image.GENERATOR_INPUTS:
            target = self.repo / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(ROOT / relative, target)

        self.release = root / DIRECTORY
        (self.release / "guest").mkdir(parents=True)
        (self.release / "boot").mkdir()

        self.stock_entries = magisk_fixture.stock_entries()
        raw_cpio = magisk_fixture.newc_dump(self.stock_entries, order=list(self.stock_entries), tail=128)
        if compression == "lz4":
            encoded = magisk_fixture.lz4_legacy(raw_cpio)
        elif compression == "gzip":
            encoded = gzip.compress(raw_cpio, compresslevel=6, mtime=0)
        else:
            encoded = raw_cpio
        self.stock_boot = magisk_fixture.boot_image(encoded, size=131072)

        start = 20480
        recovery = 4096
        system_part = b"system-partition-bytes" * 200
        system_padded = system_part + b"\0" * ((-len(system_part)) % 4096)
        disk = bytes(start) + self.stock_boot + bytes(recovery) + system_padded + bytes(16384)
        (self.release / "guest/system.img").write_bytes(disk)
        (self.release / "boot/kernel-command-line.txt").write_text("init=/init console=ttyS0\n", encoding="utf-8")

        file_type = "0fc63daf-8483-4772-8e79-3d69d8477de4"
        layout = {
            "schema_version": 2,
            "sector_size": 512,
            "system_disk": {
                "size_bytes": len(disk),
                "sha256": hashlib.sha256(disk).hexdigest(),
                "alignment_bytes": 4096,
                "partition_entry_count": 128,
                "disk_guid": "00000000-0000-4000-8000-0000000000ff",
                "partitions": [
                    {
                        "name": "init_boot",
                        "start_bytes": start,
                        "size_bytes": len(self.stock_boot),
                        "image_bytes": len(self.stock_boot),
                        "sha256": hashlib.sha256(self.stock_boot).hexdigest(),
                        "type_guid": file_type,
                        "unique_guid": "00000000-0000-4000-8000-000000000001",
                    },
                    {
                        "name": "recovery",
                        "start_bytes": start + len(self.stock_boot),
                        "size_bytes": recovery,
                        "image_bytes": recovery,
                        "sha256": hashlib.sha256(bytes(recovery)).hexdigest(),
                        "type_guid": file_type,
                        "unique_guid": "00000000-0000-4000-8000-000000000002",
                    },
                    {
                        "name": "system",
                        "start_bytes": start + len(self.stock_boot) + recovery,
                        "size_bytes": len(system_padded),
                        "image_bytes": len(system_padded),
                        "sha256": hashlib.sha256(system_padded).hexdigest(),
                        "type_guid": file_type,
                        "unique_guid": "00000000-0000-4000-8000-000000000003",
                    },
                ],
            },
            "data_disk": {"partitions": [{"name": "misc"}, {"name": "metadata"}, {"name": "userdata"}]},
        }
        layout_text = json.dumps(layout, indent=2) + "\n"
        (self.release / "guest/partition-layout.json").write_text(layout_text, encoding="utf-8")

        manifest = {
            "acceptance": "accepted",
            "android": {"major": 17},
            "directory_name": DIRECTORY,
            "kernel": {"page_size": 4096, "release": "6.18.60-gabc"},
            "product_family": FAMILY,
            "release_id": RELEASE_ID,
            "schema_version": 6,
            "inventory": [
                {
                    "path": "boot/kernel-command-line.txt",
                    "role": "kernel-command-line",
                    "size": (self.release / "boot/kernel-command-line.txt").stat().st_size,
                },
                {
                    "path": "guest/partition-layout.json",
                    "role": "partition-layout",
                    "size": (self.release / "guest/partition-layout.json").stat().st_size,
                },
                {
                    "path": "guest/system.img",
                    "role": "system-disk",
                    "size": len(disk),
                },
            ],
        }
        (self.release / "release-manifest.json").write_text(
            json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )

        self.inputs = root / "ksu-inputs"
        self.inputs.mkdir()
        self.ksud_bytes = magisk_fixture.pseudo_random("ksud", 2048)
        self.adbroot_bytes = magisk_fixture.pseudo_random("adbroot", 512)
        self.apk_path = self.inputs / "KernelSU_v3.3.1_32680-release.apk"
        magisk_fixture.make_apk_bytes(
            self.apk_path,
            {
                "AndroidManifest.xml": b"synthetic-manifest",
                ksu_image.KSUD_MEMBER: self.ksud_bytes,
                ksu_image.LIBADBROOT_MEMBER: self.adbroot_bytes,
            },
        )
        self.meta_path = self.inputs / "meta-overlayfs-13100-1.3.1.zip"
        magisk_fixture.make_apk_bytes(
            self.meta_path,
            {
                "module.prop": b"id=meta-overlayfs\n",
                "meta-overlayfs-aarch64": b"aarch64-meta-bin",
            },
        )
        self.resusfs_path = self.inputs / "ReSuSFS-v26.10.23.zip"
        magisk_fixture.make_apk_bytes(
            self.resusfs_path,
            {
                "module.prop": b"id=ReSuSFS\n",
                "ReSuSFS.sh": b"#!/system/bin/sh\nexit 0\n",
            },
        )
        self.susfs_bin_path = self.inputs / "ksu_susfs-v2.4.0-arm64"
        self.susfs_bin_path.write_bytes(magisk_fixture.pseudo_random("ksu_susfs", 1024))

        self.pin_path = self.repo / "android/lineage-24/metadata/kernelsu.env"
        self.pin_path.write_text(
            "# SPDX-License-Identifier: GPL-2.0-or-later\n"
            "LINEAGE24_KERNELSU_SCHEMA=1\n"
            "LINEAGE24_KERNELSU_NAME='KernelSU'\n"
            "LINEAGE24_KERNELSU_VERSION='v3.3.1'\n"
            "LINEAGE24_KERNELSU_VERSION_CODE=32680\n"
            f"LINEAGE24_KERNELSU_APK_SHA256='{hashlib.sha256(self.apk_path.read_bytes()).hexdigest()}'\n"
            f"LINEAGE24_KERNELSU_APK_SIZE={self.apk_path.stat().st_size}\n"
            "LINEAGE24_META_OVERLAYFS_NAME='meta-overlayfs'\n"
            "LINEAGE24_META_OVERLAYFS_VERSION='v1.3.1'\n"
            "LINEAGE24_META_OVERLAYFS_VERSION_CODE=13100\n"
            f"LINEAGE24_META_OVERLAYFS_ZIP_SHA256='{hashlib.sha256(self.meta_path.read_bytes()).hexdigest()}'\n"
            f"LINEAGE24_META_OVERLAYFS_ZIP_SIZE={self.meta_path.stat().st_size}\n"
            "LINEAGE24_RESUSFS_NAME='ReSuSFS'\n"
            "LINEAGE24_RESUSFS_VERSION='v26.10.23'\n"
            "LINEAGE24_RESUSFS_VERSION_CODE=301\n"
            f"LINEAGE24_RESUSFS_ZIP_SHA256='{hashlib.sha256(self.resusfs_path.read_bytes()).hexdigest()}'\n"
            f"LINEAGE24_RESUSFS_ZIP_SIZE={self.resusfs_path.stat().st_size}\n"
            "LINEAGE24_KSU_SUSFS_NAME='ksu_susfs'\n"
            "LINEAGE24_KSU_SUSFS_VERSION='v2.4.0'\n"
            f"LINEAGE24_KSU_SUSFS_BIN_SHA256='{hashlib.sha256(self.susfs_bin_path.read_bytes()).hexdigest()}'\n"
            f"LINEAGE24_KSU_SUSFS_BIN_SIZE={self.susfs_bin_path.stat().st_size}\n",
            encoding="utf-8",
        )


class PinTests(unittest.TestCase):
    def setUp(self) -> None:
        self.path = ROOT / "android/lineage-24/metadata/kernelsu.env"
        self.values = contract_checks.parse_assignments(self.path)

    def test_tracked_pin_has_exact_fields_and_no_source_locations(self) -> None:
        self.assertEqual(set(self.values), ksu_image.PIN_KEYS)
        text = self.path.read_text(encoding="utf-8")
        self.assertIsNone(re.search(r"https?:|git@|\.com|\.org|/Users/|/home/|/Volumes/", text))
        pin = ksu_image.read_pin(self.path, ValueError)
        self.assertEqual(pin.kernelsu_version, "v3.3.1")
        self.assertEqual(pin.kernelsu_version_code, 32680)

    def test_ksu_files_are_excluded_from_android_release_input_trees(self) -> None:
        rows = release_inputs.read_rows(ROOT / release_inputs.LIST_RELATIVE)
        kinds = {path: kind for kind, path, _ in rows}
        for relative in (
            "android/lineage-24/metadata/kernelsu.env",
            "android/lineage-24/tools/ksu-boot.py",
            "android/lineage-24/tools/ksu_image.py",
            "android/lineage-24/tools/verify-ksu-boot.py",
        ):
            self.assertEqual(kinds.get(relative), "excluded", relative)

    def test_malformed_pin_is_refused(self) -> None:
        base = self.path.read_text(encoding="utf-8")
        for label, edit in (
            ("schema", lambda t: t.replace("SCHEMA=1", "SCHEMA=2")),
            ("name", lambda t: t.replace("'KernelSU'", "'Other'")),
            ("version", lambda t: t.replace("'v3.3.1'", "'3.3.1'")),
            ("digest", lambda t: re.sub(r"[0-9a-f]{64}", "abc", t, count=1)),
            ("zero size", lambda t: re.sub(r"APK_SIZE=[0-9]+", "APK_SIZE=0", t)),
        ):
            with self.subTest(label), tempfile.TemporaryDirectory() as scratch:
                broken = Path(scratch) / "kernelsu.env"
                broken.write_text(edit(base), encoding="utf-8")
                with self.assertRaises(ValueError):
                    ksu_image.read_pin(broken, ValueError)


class BuildAndVerifyTests(unittest.TestCase):
    def test_build_preserves_stock_init_and_verifies_across_stock_compressions(self) -> None:
        builder = ROOT / "android/lineage-24/tools/ksu-boot.py"
        verifier = ROOT / "android/lineage-24/tools/verify-ksu-boot.py"
        for compression in ("raw", "lz4", "gzip"):
            with self.subTest(compression=compression), tempfile.TemporaryDirectory() as scratch:
                fx = SyntheticKsuFixture(Path(scratch), compression=compression)
                out = fx.root / "ksu-out"
                built = run_py(
                    builder,
                    "build",
                    "--release",
                    fx.release,
                    "--ksu-inputs",
                    fx.inputs,
                    "--output",
                    out,
                    "--pin",
                    fx.pin_path,
                    "--repo",
                    fx.repo,
                )
                self.assertEqual(built.returncode, 0, built.stderr)

                patched = (out / "init_boot-ksu.img").read_bytes()
                _, ramdisk = magisk_image.boot_ramdisk(patched, "patched", ValueError)
                entries = magisk_image.parse_newc(gzip.decompress(ramdisk), ValueError, guest=True)
                self.assertEqual(entries["init"], fx.stock_entries["init"])
                self.assertEqual(entries["ksu_seed/bootstrap.sh"].payload, ksu_image.BOOTSTRAP_SCRIPT)
                with tarfile.open(fileobj=io.BytesIO(entries["ksu_seed/seed.tar"].payload), mode="r:") as tar:
                    self.assertEqual(
                        sorted(tar.getnames()),
                        ["ReSuSFS.zip", "ksu_susfs", "ksud", "libadbroot.so", "meta-overlayfs.zip"],
                    )
                    self.assertEqual(tar.extractfile("ksud").read(), fx.ksud_bytes)

                self.assertEqual(
                    run_py(builder, "verify", "--artifact", out, "--release", fx.release, "--pin", fx.pin_path).returncode,
                    0,
                )
                self.assertEqual(
                    run_py(verifier, "--artifact", out, "--release", fx.release, "--pin", fx.pin_path).returncode,
                    0,
                )

                described = run_py(builder, "describe", "--artifact", out, "--archives", "yes")
                self.assertEqual(described.returncode, 0, described.stderr)
                accepted_file = fx.root / "accepted-ksu.env"
                accepted_file.write_text(described.stdout, encoding="utf-8")
                self.assertEqual(
                    run_py(
                        builder,
                        "verify",
                        "--artifact",
                        out,
                        "--release",
                        fx.release,
                        "--accepted",
                        accepted_file,
                    ).returncode,
                    0,
                )

                installed_root = fx.repo / ".build/android/ksu"
                installed = run_py(
                    builder,
                    "install",
                    "--artifact",
                    out,
                    "--release",
                    fx.release,
                    "--destination-root",
                    installed_root,
                    "--accepted",
                    accepted_file,
                    "--repo",
                    fx.repo,
                )
                self.assertEqual(installed.returncode, 0, installed.stderr)
                self.assertTrue((installed_root / DIRECTORY / "init_boot-ksu.img").is_file())

    def test_staging_and_tampering_refusals(self) -> None:
        builder = ROOT / "android/lineage-24/tools/ksu-boot.py"
        stager = ROOT / "Andarium/scripts/stage-system-image.py"
        verifier = ROOT / "android/lineage-24/tools/verify-ksu-boot.py"
        with tempfile.TemporaryDirectory() as scratch:
            fx = SyntheticKsuFixture(Path(scratch))
            artifact = fx.root / "ksu-artifact"
            self.assertEqual(
                run_py(
                    builder,
                    "build",
                    "--release",
                    fx.release,
                    "--ksu-inputs",
                    fx.inputs,
                    "--output",
                    artifact,
                    "--pin",
                    fx.pin_path,
                    "--repo",
                    fx.repo,
                ).returncode,
                0,
            )

            staged = fx.root / "staged"
            res = run_py(stager, "--release", fx.release, "--ksu-artifact", artifact, "--output", staged)
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertIn("with KernelSU root files", res.stdout)
            self.assertEqual(run_py(verifier, "--system", staged).returncode, 0)

            # Tamper with staged init_boot-ksu.img -> verifier refuses.
            boot_img = staged / "ksu/init_boot-ksu.img"
            original = boot_img.read_bytes()
            boot_img.write_bytes(original[:-1] + bytes([original[-1] ^ 0xFF]))
            bad = run_py(verifier, "--system", staged)
            self.assertNotEqual(bad.returncode, 0)
            boot_img.write_bytes(original)

            # Extra undeclared file in ksu/ -> verifier refuses.
            (staged / "ksu/extra.txt").write_text("extra\n", encoding="utf-8")
            self.assertNotEqual(run_py(verifier, "--system", staged).returncode, 0)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--source-root", type=Path, default=ROOT)
    arguments, rest = parser.parse_known_args()
    configure(arguments.source_root)
    unittest.main(argv=[sys.argv[0], *rest], verbosity=2)


if __name__ == "__main__":
    main()
