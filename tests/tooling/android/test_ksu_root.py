#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""The KernelSU companion artifact of an Android release.

Tests the pinned metadata, deterministic init_boot synthesis, verification,
installation, staging and embedded-artifact archive checks using synthetic
inputs: no third-party binary is tracked in the repository.
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import io
import json
import os
import re
import runpy
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parents[3]


def configure(source_root: Path) -> None:
    global \
        ROOT, \
        contract_checks, \
        kernel_series, \
        ksu_image, \
        magisk_fixture, \
        magisk_image, \
        release_inputs
    ROOT = source_root.resolve()
    for path in (
        ROOT / "tests/tooling/android",
        ROOT / "kernel/common/artifacts",
        ROOT / "kernel/common/tooling",
        ROOT / "android/lineage-24/tools",
    ):
        if str(path) not in sys.path:
            sys.path.insert(0, str(path))
    import contract_checks as cc  # noqa: PLC0415
    import kernel_series as ks  # noqa: PLC0415
    import ksu_image as ki  # noqa: PLC0415
    import magisk_fixture as mf  # noqa: PLC0415
    import magisk_image as mi  # noqa: PLC0415
    import release_inputs as ri  # noqa: PLC0415

    mf.configure(ROOT)
    contract_checks = cc
    kernel_series = ks
    ksu_image = ki
    magisk_fixture = mf
    magisk_image = mi
    release_inputs = ri


configure(ROOT)

RELEASE_ID = "20261201-los24-r99"
FAMILY = "lineage-24-mainline-6.18-4k"
DIRECTORY = f"lineage24-mainline6.18-4k-{RELEASE_ID}"
MANAGER_PACKAGE = "org.example.ksu_manager"
MANAGER_CERTIFICATE = b"synthetic manager certificate"
MANAGER_CERTIFICATE_SHA256 = hashlib.sha256(MANAGER_CERTIFICATE).hexdigest()


def run_py(
    script: Path, *arguments: object, env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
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
        raw_cpio = magisk_fixture.newc_dump(
            self.stock_entries, order=list(self.stock_entries), tail=128
        )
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
        (self.release / "boot/kernel-command-line.txt").write_text(
            "init=/init console=ttyS0\n", encoding="utf-8"
        )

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
            "data_disk": {
                "partitions": [{"name": "misc"}, {"name": "metadata"}, {"name": "userdata"}]
            },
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
            "LINEAGE24_KERNELSU_SCHEMA=2\n"
            "LINEAGE24_KERNELSU_NAME='KernelSU'\n"
            "LINEAGE24_KERNELSU_VERSION='v3.3.1'\n"
            "LINEAGE24_KERNELSU_VERSION_CODE=32680\n"
            f"LINEAGE24_KERNELSU_PACKAGE_NAME='{MANAGER_PACKAGE}'\n"
            f"LINEAGE24_KERNELSU_CERTIFICATE_SHA256='{MANAGER_CERTIFICATE_SHA256}'\n"
            f"LINEAGE24_KERNELSU_CERTIFICATE_SIZE={len(MANAGER_CERTIFICATE)}\n"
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
        self.assertEqual(pin.kernelsu_version, "v3.3.2")
        self.assertEqual(pin.kernelsu_version_code, 32767)

    def test_tracked_manager_identity_matches_the_android_driver(self) -> None:
        pin = ksu_image.read_pin(self.path, ValueError)
        line = kernel_series.load_line(ROOT / "kernel/mainline-6.18/patches/metadata.env")
        makefile = "drivers/kernelsu/Makefile"
        with tempfile.TemporaryDirectory() as work:
            for series in kernel_series.check(line):
                for patch in series.patches:
                    if makefile.encode() in patch.read_bytes():
                        subprocess.run(
                            ["git", "apply", f"--include={makefile}", str(patch)],
                            cwd=work,
                            check=True,
                            timeout=30,
                        )
            # Ask make for the compiler flags of the replayed driver, including any later changes.
            flags = subprocess.run(
                ["make", "-s", "-f", "-", "identity"],
                input=f"include {makefile}\nidentity:\n\t@printf '%s\\n' $(filter -D%,$(ccflags-y))\n",
                cwd=work,
                text=True,
                stdout=subprocess.PIPE,
                check=True,
                timeout=30,
            ).stdout.splitlines()
        defines = dict(
            flag.removeprefix("-D").split("=", 1)
            for flag in flags
            if flag.startswith("-D") and "=" in flag
        )
        self.assertEqual(int(defines["KSU_VERSION"], 0), pin.kernelsu_version_code)
        self.assertEqual(defines["KSU_PACKAGE_NAME"], f'"{pin.kernelsu_package_name}"')
        self.assertEqual(defines["EXPECTED_HASH"], f'"{pin.kernelsu_certificate_sha256}"')
        self.assertEqual(int(defines["EXPECTED_SIZE"], 0), pin.kernelsu_certificate_size)

    def test_ksu_files_are_excluded_from_android_release_input_trees(self) -> None:
        rows = release_inputs.read_rows(ROOT / release_inputs.LIST_RELATIVE)
        kinds = {path: kind for kind, path, _ in rows}
        for relative in (
            "android/lineage-24/metadata/kernelsu.env",
            "android/lineage-24/tools/ksu-boot.py",
            "android/lineage-24/tools/ksu-manager.py",
            "android/lineage-24/tools/ksu_image.py",
            "android/lineage-24/tools/verify-ksu-boot.py",
        ):
            self.assertEqual(kinds.get(relative), "excluded", relative)

    def test_malformed_pin_is_refused(self) -> None:
        base = self.path.read_text(encoding="utf-8")
        for label, edit in (
            ("schema", lambda t: t.replace("SCHEMA=2", "SCHEMA=1")),
            ("name", lambda t: t.replace("'KernelSU'", "'Other'")),
            (
                "version",
                lambda t: t.replace(
                    "LINEAGE24_KERNELSU_VERSION='v", "LINEAGE24_KERNELSU_VERSION='"
                ),
            ),
            (
                "package",
                lambda t: t.replace("KERNELSU_PACKAGE_NAME='", "KERNELSU_PACKAGE_NAME='x.."),
            ),
            (
                "certificate",
                lambda t: t.replace(
                    "KERNELSU_CERTIFICATE_SHA256='", "KERNELSU_CERTIFICATE_SHA256='z"
                ),
            ),
            (
                "certificate size",
                lambda t: re.sub(r"CERTIFICATE_SIZE=[0-9]+", "CERTIFICATE_SIZE=1025", t),
            ),
            ("digest", lambda t: t.replace("KERNELSU_APK_SHA256='", "KERNELSU_APK_SHA256='z")),
            ("zero size", lambda t: re.sub(r"APK_SIZE=[0-9]+", "APK_SIZE=0", t)),
        ):
            with self.subTest(label), tempfile.TemporaryDirectory() as scratch:
                broken = Path(scratch) / "kernelsu.env"
                broken.write_text(edit(base), encoding="utf-8")
                with self.assertRaises(ValueError):
                    ksu_image.read_pin(broken, ValueError)


class ManagerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.manager = runpy.run_path(str(ROOT / "android/lineage-24/tools/ksu-manager.py"))

    def test_initialization_is_single_use_and_the_key_is_bound_to_the_distribution(self) -> None:
        initialize = self.manager["initialize"]
        check = self.manager["check_identity"]
        pin = ksu_image.read_pin(ksu_image.PIN_PATH, ValueError)
        with (
            tempfile.TemporaryDirectory() as work,
            mock.patch.dict(
                initialize.__globals__, keytool=mock.Mock(return_value=MANAGER_CERTIFICATE)
            ),
            mock.patch("sys.stdout", new_callable=io.StringIO),
        ):
            directory = Path(work) / "identity"
            initialize(directory)
            package = (directory / "package-name").read_text().strip()
            self.assertRegex(package, r"^app\.hlm\.[a-z]{10}$")
            self.assertEqual(directory.stat().st_mode & 0o077, 0)
            with self.assertRaises(FileExistsError):
                initialize(directory)
            self.assertEqual((directory / "package-name").read_text().strip(), package)
            (directory / "package-name").write_text(pin.kernelsu_package_name)
            with self.assertRaisesRegex(SystemExit, "certificate"):
                check(directory, pin)

    def test_manager_defaults_preserve_module_checks_and_user_preferences(self) -> None:
        old = self.manager["UPSTREAM_PACKAGE"]
        new = "app.hlm.abcdefghij"
        read = (
            'const-string v2, "check_update"\n'
            "    invoke-interface {v0, v2, v3}, Landroid/content/SharedPreferences;"
            "->getBoolean(Ljava/lang/String;Z)Z\n"
            "    move-result v2\n"
        )
        module = read.replace('"check_update"', '"check_module_update"')
        write = 'const-string v2, "check_update"\n    invoke-interface {v0, v2, v3}, Landroid/content/SharedPreferences$Editor;'
        with tempfile.TemporaryDirectory() as work:
            source = Path(work) / "smali/Settings.smali"
            source.parent.mkdir()
            source.write_text(
                f'"{old}.fileprovider"\n" uninstall --package-name {old}"\n'
                + read * 2
                + module
                + write,
                encoding="utf-8",
            )
            self.manager["configure_manager"](Path(work), new)
            result = source.read_text(encoding="utf-8")
            self.assertIn(f'"{new}.fileprovider"', result)
            self.assertIn(f'" uninstall --package-name {new}"', result)
            self.assertEqual(result.count("const/4 v3, 0x0"), 2)
            self.assertEqual(result.count("move-result v2\n    const/4 v3, 0x1"), 2)
            self.assertIn(module + write, result)

    def test_repack_preserves_class_names_and_case_distinct_resources(self) -> None:
        old = self.manager["UPSTREAM_PACKAGE"]
        new = "app.hlm.abcdefghij"
        suffixes = ("", ".fileprovider", ".androidx-startup", ".webui")

        def manifest(package: str) -> bytes:
            values = [package + suffix for suffix in suffixes] + [old + ".ui.MainActivity", ""]
            return "\0".join(values).encode("utf-16le")

        with tempfile.TemporaryDirectory() as work:
            source, output = Path(work) / "input.apk", Path(work) / "out.apk"
            with zipfile.ZipFile(source, "x") as archive:
                archive.writestr("AndroidManifest.xml", manifest(old))
                archive.writestr("classes.dex", b"original")
                archive.writestr("assets/dexopt/baseline.prof", b"old profile")
                archive.writestr("resources.arsc", (old + "\0").encode("utf-16le"))
                archive.writestr("res/Xy.xml", b"first")
                archive.writestr("res/xY.xml", b"second")
                archive.writestr(ksu_image.KSUD_MEMBER, f"{old}/{old}.ui.MainActivity".encode())
            self.manager["assemble"](source, b"rebuilt", new, output)
            with zipfile.ZipFile(output) as archive:
                self.assertEqual(archive.read("AndroidManifest.xml"), manifest(new))
                self.assertEqual(archive.read("classes.dex"), b"rebuilt")
                self.assertNotIn("assets/dexopt/baseline.prof", archive.namelist())
                self.assertEqual(archive.read("resources.arsc"), (new + "\0").encode("utf-16le"))
                self.assertEqual(archive.read("res/Xy.xml"), b"first")
                self.assertEqual(archive.read("res/xY.xml"), b"second")
                self.assertEqual(
                    archive.read(ksu_image.KSUD_MEMBER), f"{new}/{old}.ui.MainActivity".encode()
                )


class HostBootstrapStubs:
    """Host-side stubs for privileged/Android-only filesystem tools used by bootstrap.sh."""

    HELPER = """import json, os, shutil, sys, uuid
from pathlib import Path

state = Path(os.environ["KSU_TEST_STATE"])
mounts_file = state / "mounts.json"
events_file = state / "events.jsonl"
fs_root = state / "fs"
fs_root.mkdir(parents=True, exist_ok=True)
data_root = str((state.parent / "data").resolve())

def load_mounts():
    return json.loads(mounts_file.read_text()) if mounts_file.is_file() else {}

def save_mounts(mounts):
    mounts_file.write_text(json.dumps(mounts, indent=2, sort_keys=True))

def record(event):
    with events_file.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(event, sort_keys=True) + "\\n")

tool = sys.argv[1]
args = sys.argv[2:]

if tool == "truncate":
    size = None
    target = None
    i = 0
    while i < len(args):
        if args[i] == "-s":
            size = args[i + 1]
            i += 2
        else:
            target = Path(args[i])
            i += 1
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps({"truncated": size}), encoding="utf-8")
    record({"tool": "truncate", "size": size, "path": str(target)})
    raise SystemExit(0)

if tool == "mke2fs":
    if os.environ.get("KSU_TEST_FAIL_MKE2FS") == "1":
        raise SystemExit(1)
    img = Path(args[-1])
    if not img.is_file():
        raise SystemExit(1)
    meta = json.loads(img.read_text(encoding="utf-8"))
    fs_id = uuid.uuid4().hex[:12]
    (fs_root / fs_id / "lost+found").mkdir(parents=True)
    meta.update({"fs_id": fs_id, "mke2fs_args": args[:-1]})
    img.write_text(json.dumps(meta), encoding="utf-8")
    record({"tool": "mke2fs", "args": args[:-1], "path": str(img), "fs_id": fs_id})
    raise SystemExit(0)

if tool == "e2fsck":
    if os.environ.get("KSU_TEST_FAIL_E2FSCK") == "1":
        raise SystemExit(4)
    record({"tool": tool, "args": args})
    raise SystemExit(0)

if tool in ("chcon", "sync"):
    record({"tool": tool, "args": args})
    raise SystemExit(0)

if tool == "losetup":
    if "-j" in args:
        target = str(Path(args[args.index("-j") + 1]).resolve())
        for info in load_mounts().values():
            if info.get("kind") == "loop" and info.get("img") == target:
                print(f'{info["source"]}: [0]:0 ({target})')
        raise SystemExit(0)
    if "-d" in args:
        dev = args[args.index("-d") + 1]
        mounts = load_mounts()
        if any(info.get("source") == dev for info in mounts.values()):
            raise SystemExit(1)
        record({"tool": "losetup", "op": "detach", "dev": dev})
        raise SystemExit(0)
    raise SystemExit(2)

if tool == "mountpoint":
    quiet = "-q" in args
    target = str(Path(args[-1]).absolute())
    mounts = load_mounts()
    raise SystemExit(0 if target in mounts else 1)

if tool == "mount":
    if "--make-private" in args:
        target = str(Path(args[-1]).absolute())
        mounts = load_mounts()
        if target in mounts:
            mounts[target]["private"] = True
            save_mounts(mounts)
        record({"tool": "mount", "op": "make-private", "target": target})
        raise SystemExit(0)
    fail_target = os.environ.get("KSU_TEST_FAIL_MOUNT_TARGET")
    if fail_target and str(Path(args[-1]).absolute()).endswith("/" + fail_target):
        raise SystemExit(1)
    if os.environ.get("KSU_TEST_FAIL_MOUNT") == "1":
        raise SystemExit(1)
    mounts = load_mounts()
    if "-o" in args and "bind" in args[args.index("-o") + 1].split(","):
        src = Path(args[-2]).absolute()
        dst = Path(args[-1]).absolute()
        src_str = str(src)
        source_dev = "/dev/block/ubdb3"
        for mp, info in sorted(mounts.items(), key=lambda kv: len(kv[0]), reverse=True):
            if src_str == mp or src_str.startswith(mp + "/"):
                source_dev = info["source"]
                break
        real_src = src.resolve()
        if not real_src.is_dir():
            raise SystemExit(1)
        if dst.is_symlink() or dst.is_file():
            dst.unlink()
        elif dst.is_dir():
            shutil.rmtree(dst)
        dst.symlink_to(real_src)
        mounts[str(dst)] = {"source": source_dev, "kind": "bind", "backing": str(real_src)}
        save_mounts(mounts)
        record({"tool": "mount", "op": "bind", "src": src_str, "dst": str(dst), "source": source_dev})
        raise SystemExit(0)
    img = Path(args[-2]).resolve()
    dst = Path(args[-1]).absolute()
    try:
        meta = json.loads(img.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise SystemExit(1)
    fs_id = meta.get("fs_id")
    if not fs_id:
        raise SystemExit(1)
    # Refuse mounting the same image on two active loop devices simultaneously.
    active_loops = {info["fs_id"] for info in mounts.values() if info.get("kind") == "loop"}
    if fs_id in active_loops:
        raise SystemExit(1)
    loop_idx = sum(1 for info in mounts.values() if info.get("kind") == "loop")
    loop_dev = f"/dev/block/loop{50 + loop_idx}"
    backing = fs_root / fs_id
    if dst.is_symlink() or dst.is_file():
        dst.unlink()
    elif dst.is_dir():
        shutil.rmtree(dst)
    dst.symlink_to(backing)
    opts = args[args.index("-o") + 1] if "-o" in args else ""
    mounts[str(dst)] = {"source": loop_dev, "kind": "loop", "fs_id": fs_id, "img": str(img), "opts": opts}
    save_mounts(mounts)
    record({"tool": "mount", "op": "loop", "img": str(img), "dst": str(dst), "source": loop_dev, "opts": opts})
    raise SystemExit(0)

if tool == "umount":
    target = Path(args[-1]).absolute()
    mounts = load_mounts()
    if str(target) not in mounts:
        raise SystemExit(1)
    mounts.pop(str(target))
    save_mounts(mounts)
    if target.is_symlink():
        target.unlink()
        target.mkdir(parents=True, exist_ok=True)
    record({"tool": "umount", "target": str(target)})
    raise SystemExit(0)

raise SystemExit(2)
"""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.state = root / ".host_mounts"
        self.state.mkdir(parents=True, exist_ok=True)
        helper = self.state / "helper.py"
        helper.write_text(self.HELPER, encoding="utf-8")
        self.bin_dir = root / "system/bin"
        self.bin_dir.mkdir(parents=True, exist_ok=True)
        for tool in (
            "truncate",
            "mke2fs",
            "e2fsck",
            "mount",
            "umount",
            "mountpoint",
            "chcon",
            "sync",
            "losetup",
        ):
            wrapper = self.bin_dir / tool
            wrapper.write_text(
                f'#!/bin/sh\nexec "{sys.executable}" -B "{helper}" {tool} "$@"\n',
                encoding="utf-8",
            )
            wrapper.chmod(0o755)
        for host_tool in (
            "tar",
            "unzip",
            "cp",
            "mkdir",
            "rm",
            "mv",
            "ln",
            "chmod",
            "stat",
            "cut",
            "grep",
            "basename",
        ):
            found = shutil.which(host_tool)
            if found:
                (self.bin_dir / host_tool).symlink_to(found)

    def mounts(self) -> dict[str, dict]:
        path = self.state / "mounts.json"
        return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}

    def events(self) -> list[dict]:
        path = self.state / "events.jsonl"
        if not path.is_file():
            return []
        return [
            json.loads(line)
            for line in path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]

    def image_fs_root(self, img_path: Path) -> Path:
        meta = json.loads(img_path.read_text(encoding="utf-8"))
        return self.state / "fs" / meta["fs_id"]


def zygisk_next_unmount_targets(
    mounts: dict[str, dict], module_dir: str
) -> tuple[str | None, list[str]]:
    """Reproduce Zygisk Next's revert_unmount_ksu() over a mount table.

    The injector records the source of the module directory's mount, then unmounts
    every mount that shares that source in the app namespace.
    """
    ksu_loop = None
    targets = [module_dir]
    for target, info in mounts.items():
        if target == module_dir:
            ksu_loop = info["source"]
            continue
        if target.startswith("/data/adb"):
            targets.append(target)
    if ksu_loop is not None:
        for target, info in mounts.items():
            if info["source"] == ksu_loop and target != module_dir:
                targets.append(target)
    return ksu_loop, targets


class BootstrapTests(unittest.TestCase):
    """Runs the bootstrap against a scratch root in place of /data, /dev and /system/bin."""

    def run_bootstrap(
        self,
        root: Path,
        stubs: HostBootstrapStubs | None = None,
        *,
        extra_env: dict[str, str] | None = None,
        drop_env: tuple[str, ...] = (),
    ) -> subprocess.CompletedProcess[str]:
        if stubs is None:
            stubs = HostBootstrapStubs(root)
        script = ksu_image.BOOTSTRAP_SCRIPT.decode("utf-8")
        script = (
            script.replace("/system/bin", f"{root}/system/bin")
            .replace("/data/adb", f"{root}/data/adb")
            .replace("/dev/.ksu", f"{root}/dev/.ksu")
        )
        (root / "dev").mkdir(parents=True, exist_ok=True)
        env = {**os.environ, "KSU_TEST_STATE": str(stubs.state)}
        for key in drop_env:
            env.pop(key, None)
        if extra_env:
            env.update(extra_env)
        return subprocess.run(
            ["/bin/sh", "-c", script], capture_output=True, text=True, check=False, env=env
        )

    def test_binds_loop_backed_env_image_without_sharing_userdata_source(self) -> None:
        with tempfile.TemporaryDirectory() as scratch:
            root = Path(scratch)
            stubs = HostBootstrapStubs(root)
            ksud_log = root / "ksud_calls.log"
            ksud_bin = root / "data/adb/ksud"
            ksud_bin.parent.mkdir(parents=True, exist_ok=True)
            ksud_bin.write_text(f'#!/bin/sh\necho "$@" >> "{ksud_log}"\n', encoding="utf-8")
            ksud_bin.chmod(0o755)

            res = self.run_bootstrap(root, stubs)
            self.assertEqual(res.returncode, 0, res.stderr)

            env_img = root / "data/adb/env.ksu.img"
            self.assertTrue(env_img.is_file())
            self.assertFalse((root / "dev/.ksu_env").exists())

            mounts = stubs.mounts()
            expected_targets = {
                str((root / f"data/adb/{sub}").absolute())
                for sub in ("modules", "modules_update", "post-fs-data.d", "service.d")
            }
            self.assertEqual(set(mounts), expected_targets)
            for target, info in mounts.items():
                self.assertTrue(info["source"].startswith("/dev/block/loop"), (target, info))
                self.assertNotEqual(info["source"], "/dev/block/ubdb3")

            self.assertIn(
                f"kernel nuke-ext4-sysfs {root}/data/adb/modules",
                ksud_log.read_text(encoding="utf-8"),
            )

            # A second invocation while /data/adb/modules is already mounted is a clean no-op.
            second = self.run_bootstrap(root, stubs)
            self.assertEqual(second.returncode, 0, second.stderr)

    def test_new_manager_seed_refreshes_an_already_mounted_environment(self) -> None:
        with tempfile.TemporaryDirectory() as scratch:
            root = Path(scratch)
            fx = SyntheticKsuFixture(root)
            stubs = HostBootstrapStubs(root)
            self.assertEqual(self.run_bootstrap(root, stubs).returncode, 0)
            adb = root / "data/adb"
            (adb / "ksud").write_bytes(b"old manager daemon")
            (adb / "ksu/lib/libadbroot.so").write_bytes(b"old manager library")
            (adb / "modules/local").mkdir()

            pin = ksu_image.read_pin(fx.pin_path, ValueError)
            payloads = ksu_image.read_pinned_inputs(fx.inputs, pin, ValueError)
            (root / "dev/.ksu_seed.tar").write_bytes(ksu_image.build_seed_tar(payloads, ValueError))
            result = self.run_bootstrap(root, stubs)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual((adb / "ksud").read_bytes(), fx.ksud_bytes)
            self.assertTrue((adb / "ksu/bin/ksud").samefile(adb / "ksud"))
            self.assertEqual((adb / "ksu/lib/libadbroot.so").read_bytes(), fx.adbroot_bytes)
            self.assertTrue((adb / "modules/local").is_dir())

    def test_pending_module_updates_are_applied_before_the_bind_mounts(self) -> None:
        with tempfile.TemporaryDirectory() as scratch:
            root = Path(scratch)
            stubs = HostBootstrapStubs(root)
            # First boot initializes env.ksu.img.
            self.assertEqual(self.run_bootstrap(root, stubs).returncode, 0)
            # Simulate cold reboot by clearing active mounts while keeping env.ksu.img on disk.
            for sub in ("modules", "modules_update", "post-fs-data.d", "service.d"):
                mp = root / "data/adb" / sub
                if mp.is_symlink():
                    mp.unlink()
                    mp.mkdir()
            (stubs.state / "mounts.json").unlink()

            env = stubs.image_fs_root(root / "data/adb/env.ksu.img")
            for module, mark in (("fresh", None), ("kept_off", "disable"), ("going", "remove")):
                installed = env / "modules" / module
                installed.mkdir(parents=True)
                (installed / "module.prop").write_text("id=old\n", encoding="utf-8")
                (installed / "update").write_text("", encoding="utf-8")
                if mark:
                    (installed / mark).write_text("", encoding="utf-8")
                pending = env / "modules_update" / module
                (pending / "webroot").mkdir(parents=True)
                (pending / "module.prop").write_text("id=new\n", encoding="utf-8")
                (pending / "action.sh").write_text("true\n", encoding="utf-8")

            res = self.run_bootstrap(root, stubs)
            self.assertEqual(res.returncode, 0, res.stderr)

            self.assertEqual(list((env / "modules_update").iterdir()), [])
            for module, mark in (("fresh", None), ("kept_off", "disable"), ("going", "remove")):
                installed = root / "data/adb/modules" / module
                self.assertEqual(
                    (installed / "module.prop").read_text(encoding="utf-8"), "id=new\n"
                )
                self.assertTrue((installed / "action.sh").is_file())
                self.assertTrue((installed / "webroot").is_dir())
                self.assertFalse((installed / "update").exists())
                for flag in ("disable", "remove"):
                    self.assertEqual((installed / flag).exists(), flag == mark, (module, flag))

    def test_migrates_legacy_env_ksu_directory_and_preserves_sparse_modules_image(self) -> None:
        with tempfile.TemporaryDirectory() as scratch:
            root = Path(scratch)
            stubs = HostBootstrapStubs(root)
            legacy = root / "data/adb/env.ksu"
            (legacy / "modules/meta-overlayfs").mkdir(parents=True)
            (legacy / "modules/playintegrityfix").mkdir(parents=True)
            (legacy / "modules_update/playintegrityfix").mkdir(parents=True)
            (legacy / "post-fs-data.d").mkdir(parents=True)
            (legacy / "service.d").mkdir(parents=True)
            (legacy / ".seeded_builtins").write_text("meta-overlayfs\nReSuSFS\n", encoding="utf-8")
            (legacy / "modules/playintegrityfix/module.prop").write_text(
                "version=v18\n", encoding="utf-8"
            )
            (legacy / "modules/playintegrityfix/disable").write_text("", encoding="utf-8")
            (legacy / "modules_update/playintegrityfix/module.prop").write_text(
                "version=v19\n", encoding="utf-8"
            )
            (legacy / "service.d/.zn_cleanup.sh").write_text("#!/bin/sh\n", encoding="utf-8")

            xcp_log = root / "xcp.log"
            meta_bin = legacy / "modules/meta-overlayfs/meta-overlayfs"
            meta_bin.write_text(
                f'#!/bin/sh\nif [ "$1" = "xcp" ]; then cp "$2" "$3" && echo "$2 -> $3" > "{xcp_log}"; exit 0; fi\nexit 1\n',
                encoding="utf-8",
            )
            meta_bin.chmod(0o755)
            (legacy / "modules/meta-overlayfs/modules.img").write_bytes(b"sparse-ext4-payload")

            res = self.run_bootstrap(root, stubs)
            self.assertEqual(res.returncode, 0, res.stderr)

            self.assertFalse(legacy.exists())
            self.assertTrue(xcp_log.is_file())
            self.assertEqual(
                (root / "data/adb/modules/meta-overlayfs/modules.img").read_bytes(),
                b"sparse-ext4-payload",
            )
            self.assertEqual(
                (root / "data/adb/modules/playintegrityfix/module.prop").read_text(
                    encoding="utf-8"
                ),
                "version=v19\n",
            )
            self.assertTrue((root / "data/adb/modules/playintegrityfix/disable").is_file())
            self.assertTrue((root / "data/adb/service.d/.zn_cleanup.sh").is_file())
            env_fs = stubs.image_fs_root(root / "data/adb/env.ksu.img")
            self.assertEqual(
                (env_fs / ".seeded_builtins").read_text(encoding="utf-8"),
                "meta-overlayfs\nReSuSFS\n",
            )

    def test_mount_failure_never_falls_back_to_userdata_bind_mounts(self) -> None:
        with tempfile.TemporaryDirectory() as scratch:
            root = Path(scratch)
            stubs = HostBootstrapStubs(root)
            legacy = root / "data/adb/env.ksu/modules/keep_me"
            legacy.mkdir(parents=True)
            (legacy / "module.prop").write_text("id=keep_me\n", encoding="utf-8")

            failed = self.run_bootstrap(root, stubs, extra_env={"KSU_TEST_FAIL_MOUNT": "1"})
            self.assertNotEqual(failed.returncode, 0)
            self.assertEqual(stubs.mounts(), {})
            self.assertFalse((root / "data/adb/env.ksu.img").exists())
            self.assertFalse((root / "data/adb/env.ksu.img.tmp").exists())
            self.assertTrue((legacy / "module.prop").is_file())

    def test_zygisk_next_module_source_unmount_leaves_userdata_mounted(self) -> None:
        with tempfile.TemporaryDirectory() as scratch:
            root = Path(scratch)
            stubs = HostBootstrapStubs(root)
            seeded = {
                "/data": ("/dev/block/ubdb3", "fs"),
                "/data/user/0": ("/dev/block/ubdb3", "bind"),
                "/data_mirror/data_ce/null": ("/dev/block/ubdb3", "bind"),
            }
            (stubs.state / "mounts.json").write_text(
                json.dumps(
                    {
                        str(root / name.lstrip("/")): {"source": source, "kind": kind}
                        for name, (source, kind) in seeded.items()
                    }
                ),
                encoding="utf-8",
            )

            res = self.run_bootstrap(root, stubs)
            self.assertEqual(res.returncode, 0, res.stderr)

            mounts = {path.removeprefix(str(root)): info for path, info in stubs.mounts().items()}
            ksu_loop, targets = zygisk_next_unmount_targets(mounts, "/data/adb/modules")
            self.assertRegex(ksu_loop or "", r"^/dev/block/loop[0-9]+$")
            self.assertEqual(
                set(targets),
                {
                    "/data/adb/modules",
                    "/data/adb/modules_update",
                    "/data/adb/post-fs-data.d",
                    "/data/adb/service.d",
                },
            )
            self.assertNotIn("/data", targets)
            self.assertNotIn("/data/user/0", targets)

    def test_stale_staging_mount_is_unmounted_before_the_image_is_reused(self) -> None:
        with tempfile.TemporaryDirectory() as scratch:
            root = Path(scratch)
            stubs = HostBootstrapStubs(root)
            self.assertEqual(self.run_bootstrap(root, stubs).returncode, 0)

            image = root / "data/adb/env.ksu.img"
            env_fs = stubs.image_fs_root(image)
            sentinel = env_fs / "sentinel"
            sentinel.write_text("keep\n", encoding="utf-8")

            mounts = stubs.mounts()
            for sub in ("modules", "modules_update", "post-fs-data.d", "service.d"):
                mounts.pop(str((root / "data/adb" / sub).absolute()), None)
                path = root / "data/adb" / sub
                if path.is_symlink():
                    path.unlink()
                path.mkdir(parents=True, exist_ok=True)

            staging = str((root / "dev/.ksu_env").absolute())
            meta = json.loads(image.read_text(encoding="utf-8"))
            mounts[staging] = {
                "source": "/dev/block/loop77",
                "kind": "loop",
                "fs_id": meta["fs_id"],
                "img": str(image.resolve()),
            }
            (stubs.state / "mounts.json").write_text(json.dumps(mounts), encoding="utf-8")
            (stubs.state / "events.jsonl").unlink()

            res = self.run_bootstrap(root, stubs)
            self.assertEqual(res.returncode, 0, res.stderr)
            events = stubs.events()
            umount_at = next(
                index
                for index, event in enumerate(events)
                if event.get("tool") == "umount" and event.get("target") == staging
            )
            mount_at = next(
                index
                for index, event in enumerate(events)
                if event.get("tool") == "mount"
                and event.get("op") == "loop"
                and event.get("dst") == staging
            )
            self.assertLess(umount_at, mount_at)
            self.assertTrue(sentinel.is_file())

    def test_bad_env_image_is_set_aside_and_rebuilt_from_the_legacy_directory(self) -> None:
        with tempfile.TemporaryDirectory() as scratch:
            root = Path(scratch)
            stubs = HostBootstrapStubs(root)
            legacy = root / "data/adb/env.ksu/modules/keep_me"
            legacy.mkdir(parents=True)
            (legacy / "module.prop").write_text("id=keep_me\n", encoding="utf-8")
            (root / "data/adb/env.ksu.img").write_text("not an ext4 image", encoding="utf-8")

            res = self.run_bootstrap(root, stubs)
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertIn("rebuilding the module store", res.stdout)
            self.assertFalse((root / "data/adb/env.ksu.img.bad").exists())
            self.assertTrue((root / "data/adb/modules/keep_me/module.prop").is_file())
            self.assertFalse((root / "data/adb/env.ksu").exists())

    def test_legacy_directory_survives_a_failed_bind(self) -> None:
        with tempfile.TemporaryDirectory() as scratch:
            root = Path(scratch)
            stubs = HostBootstrapStubs(root)
            legacy = root / "data/adb/env.ksu/modules/keep_me"
            legacy.mkdir(parents=True)
            (legacy / "module.prop").write_text("id=keep_me\n", encoding="utf-8")

            res = self.run_bootstrap(
                root, stubs, extra_env={"KSU_TEST_FAIL_MOUNT_TARGET": "service.d"}
            )
            self.assertNotEqual(res.returncode, 0)
            self.assertIn(f"cannot bind {root}/data/adb/service.d", res.stdout)
            self.assertTrue((legacy / "module.prop").is_file())
            self.assertTrue((root / "data/adb/env.ksu.img").is_file())
            self.assertFalse((root / "data/adb/env.ksu.img.tmp").exists())

    def test_image_carries_a_bounded_inode_budget(self) -> None:
        with tempfile.TemporaryDirectory() as scratch:
            root = Path(scratch)
            stubs = HostBootstrapStubs(root)
            self.assertEqual(self.run_bootstrap(root, stubs).returncode, 0)

            events = stubs.events()
            truncate = next(event for event in events if event.get("tool") == "truncate")
            mke2fs = next(event for event in events if event.get("tool") == "mke2fs")
            self.assertEqual(truncate["size"], "8192M")
            args = mke2fs["args"]
            self.assertEqual(args[args.index("-i") + 1], "65536")
            self.assertIn("^has_journal", args)

    def test_bootstrap_survives_an_unset_path(self) -> None:
        with tempfile.TemporaryDirectory() as scratch:
            root = Path(scratch)
            stubs = HostBootstrapStubs(root)
            res = self.run_bootstrap(root, stubs, drop_env=("PATH",))
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertNotEqual(stubs.mounts(), {})


class BuildAndVerifyTests(unittest.TestCase):
    def build_artifact(self, fx: SyntheticKsuFixture) -> Path:
        out = fx.root / "ksu-artifact"
        built = run_py(
            ROOT / "android/lineage-24/tools/ksu-boot.py",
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
        return out

    def test_manager_identity_is_required_and_bound_to_the_pin(self) -> None:
        with tempfile.TemporaryDirectory() as scratch:
            fx = SyntheticKsuFixture(Path(scratch))
            out = self.build_artifact(fx)
            pin = ksu_image.read_pin(fx.pin_path, ValueError)
            _, manifest, _ = ksu_image.check_ksu_directory(out, ValueError, pin=pin)
            self.assertEqual(manifest["schema_version"], 2)
            manager = manifest["kernelsu"]
            self.assertEqual(manager["package_name"], MANAGER_PACKAGE)
            self.assertEqual(manager["certificate_sha256"], MANAGER_CERTIFICATE_SHA256)

            for field, invalid in (
                (
                    "package_name",
                    (
                        "single",
                        "x..y",
                        "x.1y",
                        "x.y;true",
                        "x." + "z" * 253,
                        "com.topjohnwu.magisk",
                        1,
                    ),
                ),
                ("certificate_sha256", ("A" * 64, "1" * 63, None)),
            ):
                for value in invalid:
                    with self.subTest(field=field, value=value), self.assertRaises(ValueError):
                        ksu_image.validate_manifest(
                            {**manifest, "kernelsu": {**manager, field: value}}, ValueError
                        )
            for field, other in (
                ("package_name", "org.example.other"),
                ("certificate_sha256", "1" * 64),
            ):
                with self.subTest(field=field):
                    missing = manager.copy()
                    del missing[field]
                    with self.assertRaises(ValueError):
                        ksu_image.validate_manifest({**manifest, "kernelsu": missing}, ValueError)
                    changed = {**manifest, "kernelsu": {**manager, field: other}}
                    (out / "manifest.json").write_text(json.dumps(changed), encoding="utf-8")
                    with self.assertRaisesRegex(ValueError, "manager identity"):
                        ksu_image.check_ksu_directory(out, ValueError, pin=pin)

    def test_legacy_manager_is_bound_to_its_original_schema(self) -> None:
        with tempfile.TemporaryDirectory() as scratch:
            fx = SyntheticKsuFixture(Path(scratch))
            out = self.build_artifact(fx)
            manifest_path = out / "manifest.json"
            manifest = json.loads(manifest_path.read_bytes())
            manifest["schema_version"] = 1
            with self.assertRaises(ValueError):
                ksu_image.validate_manifest(manifest, ValueError)
            del manifest["kernelsu"]["package_name"], manifest["kernelsu"]["certificate_sha256"]
            manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
            descriptor = fx.root / "accepted-ksu.env"
            descriptor.write_text(
                ksu_image.render_accepted(manifest_path.read_bytes(), manifest), encoding="utf-8"
            )
            accepted = ksu_image.read_accepted(descriptor, ValueError)
            ksu_image.check_ksu_directory(out, ValueError, accepted=accepted)
            with self.assertRaisesRegex(ValueError, "manager identity"):
                ksu_image.check_ksu_directory(
                    out, ValueError, pin=ksu_image.read_pin(fx.pin_path, ValueError)
                )
            accepted["LINEAGE24_ACCEPTED_KSU_SCHEMA"] = "2"
            with self.assertRaisesRegex(ValueError, "schema"):
                ksu_image.check_ksu_directory(out, ValueError, accepted=accepted)

    def test_build_preserves_stock_init_and_verifies_across_stock_compressions(self) -> None:
        builder = ROOT / "android/lineage-24/tools/ksu-boot.py"
        verifier = ROOT / "android/lineage-24/tools/verify-ksu-boot.py"
        for compression in ("raw", "lz4", "gzip"):
            with self.subTest(compression=compression), tempfile.TemporaryDirectory() as scratch:
                fx = SyntheticKsuFixture(Path(scratch), compression=compression)
                out = self.build_artifact(fx)

                patched = (out / "init_boot-ksu.img").read_bytes()
                _, ramdisk = magisk_image.boot_ramdisk(patched, "patched", ValueError)
                entries = magisk_image.parse_newc(gzip.decompress(ramdisk), ValueError, guest=True)
                self.assertEqual(entries["init"], fx.stock_entries["init"])
                self.assertEqual(
                    entries["ksu_seed/bootstrap.sh"].payload, ksu_image.BOOTSTRAP_SCRIPT
                )
                with tarfile.open(
                    fileobj=io.BytesIO(entries["ksu_seed/seed.tar"].payload), mode="r:"
                ) as tar:
                    self.assertEqual(
                        sorted(tar.getnames()),
                        ["ReSuSFS.zip", "ksu_susfs", "ksud", "libadbroot.so", "meta-overlayfs.zip"],
                    )
                    self.assertEqual(tar.extractfile("ksud").read(), fx.ksud_bytes)

                self.assertEqual(
                    run_py(
                        builder,
                        "verify",
                        "--artifact",
                        out,
                        "--release",
                        fx.release,
                        "--pin",
                        fx.pin_path,
                    ).returncode,
                    0,
                )
                self.assertEqual(
                    run_py(
                        verifier, "--artifact", out, "--release", fx.release, "--pin", fx.pin_path
                    ).returncode,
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
        stager = ROOT / "Andarium/scripts/stage-system-image.py"
        verifier = ROOT / "android/lineage-24/tools/verify-ksu-boot.py"
        with tempfile.TemporaryDirectory() as scratch:
            fx = SyntheticKsuFixture(Path(scratch))
            artifact = self.build_artifact(fx)

            staged = fx.root / "staged"
            res = run_py(
                stager, "--release", fx.release, "--ksu-artifact", artifact, "--output", staged
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertIn("with KernelSU root files", res.stdout)
            self.assertEqual(run_py(verifier, "--system", staged).returncode, 0)

            archive = runpy.run_path(str(ROOT / "scripts/check-embedded-artifacts.py"))
            report = archive["Report"]({})
            descriptor = fx.root / "accepted-ksu.env"
            manifest_bytes = (artifact / "manifest.json").read_bytes()
            manifest = json.loads(manifest_bytes)
            descriptor.write_text(
                ksu_image.render_accepted(manifest_bytes, manifest), encoding="utf-8"
            )
            accepted = ksu_image.read_accepted(descriptor, ValueError)
            check_tree = archive["_check_ksu_tree"]
            self.assertEqual(check_tree(report, staged, accepted, "staged"), manifest)
            self.assertEqual(report.errors, [])
            staging = runpy.run_path(str(stager))
            source = staging["Companion"](artifact, accepted)
            (artifact / "manifest.json").write_bytes(manifest_bytes + b"\n")
            with self.assertRaisesRegex(staging["StageError"], "manifest digest differs"):
                staging["stage"](fx.release, staged, ksu_source=source)
            self.assertEqual((staged / "ksu/manifest.json").read_bytes(), manifest_bytes)

            accepted["LINEAGE24_ACCEPTED_KSU_SCHEMA"] = "1"
            self.assertIsNone(check_tree(report, staged, accepted, "staged"))
            self.assertIn("schema", report.errors[0][1][0])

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
