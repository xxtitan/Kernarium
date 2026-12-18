#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""The MindTheGapps companion system image of an Android release.

Tests the pinned metadata, the device identity written into product,
pure-Python EROFS metadata/xattr verification, manifest/descriptor contracts,
staging and embedded-artifact archive checks using synthetic fixtures so no
third-party payload is committed.
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import runpy
import shutil
import stat
import struct
import subprocess
import sys
import tempfile
import unittest
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from unittest import mock

sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parents[3]


def configure(source_root: Path) -> None:
    global \
        ROOT, \
        android_image, \
        contract_checks, \
        gapps_art, \
        gapps_image, \
        magisk_fixture, \
        magisk_image
    ROOT = source_root.resolve()
    for path in (
        ROOT / "tests/tooling/android",
        ROOT / "kernel/common/artifacts",
        ROOT / "android/lineage-24/tools",
    ):
        if str(path) not in sys.path:
            sys.path.insert(0, str(path))
    import android_image as ai  # noqa: PLC0415
    import contract_checks as cc  # noqa: PLC0415
    import gapps_art as ga  # noqa: PLC0415
    import gapps_image as gi  # noqa: PLC0415
    import magisk_fixture as mf  # noqa: PLC0415
    import magisk_image as mi  # noqa: PLC0415

    mf.configure(ROOT)
    android_image = ai
    contract_checks = cc
    gapps_art = ga
    gapps_image = gi
    magisk_fixture = mf
    magisk_image = mi


configure(ROOT)

RELEASE_ID = "20261201-los24-r99"
STOCK_PRODUCT_BUILD_PROP = b"""# from generate-common-build-props
ro.product.product.brand=Andarium
ro.product.product.model=Andarium Virtual Device
ro.build.fingerprint=Andarium/lineage_andarium/andarium:17/CP2A/99:user/release-keys
ro.build.version.security_patch=2026-10-01
ro.config.ringtone=Ring_Synth_04.ogg
# end of file
"""
FAMILY = "lineage-24-mainline-6.18-4k"
DIRECTORY = f"lineage24-mainline6.18-4k-{RELEASE_ID}"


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


def build_synthetic_erofs(files: dict[str, bytes]) -> bytes:
    """Build a minimal uncompressed-metadata EROFS image in pure Python for verifier unit tests.

    Layout:
      block 0: 1024-byte pad + 128-byte superblock + shared xattr at block 1 + metadata from block 2
      Each regular file is stored FLAT_PLAIN on 4 KiB block boundaries with `system_file` shared xattr.
    """
    block_size = 4096
    # Shared xattr block at block 1: single entry `security.selinux` = `u:object_r:system_file:s0`
    sel_name = b"selinux"
    sel_val = gapps_image.SELINUX_SYSTEM_FILE
    xattr_entry = struct.pack("<BBH", len(sel_name), 6, len(sel_val)) + sel_name + sel_val
    xattr_entry += b"\0" * ((-len(xattr_entry)) % 4)
    xattr_block = xattr_entry.ljust(block_size, b"\0")
    shared_id = 0  # offset 0 / 4

    # Build directory tree structure
    dirs: dict[str, list[tuple[str, bool]]] = {".": []}
    for rel in sorted(files):
        parts = rel.split("/")
        for depth in range(1, len(parts)):
            cur = "/".join(parts[:depth])
            parent = "." if depth == 1 else "/".join(parts[: depth - 1])
            if cur not in dirs:
                dirs[cur] = []
                dirs[parent].append((parts[depth - 1], True))
        parent = "." if len(parts) == 1 else "/".join(parts[:-1])
        dirs[parent].append((parts[-1], False))

    all_nodes = sorted(dirs) + sorted(files)
    # Assign 32-byte compact inode + 16-byte xattr ibody = 48 bytes -> 2 islots (64 bytes, nid = idx * 2)
    nid_of = {path: idx * 2 for idx, path in enumerate(all_nodes)}
    meta_slots_bytes = len(all_nodes) * 64
    meta_blocks = (meta_slots_bytes + block_size - 1) // block_size
    meta_start_blk = 2
    data_next_blk = meta_start_blk + meta_blocks

    data_chunks: list[bytes] = []
    node_data_blk: dict[str, tuple[int, int]] = {}

    # Lay out directory blocks first, then file blocks
    for dpath in sorted(dirs):
        children = [(".", nid_of[dpath], 2), ("..", nid_of["."], 2)]
        for cname, is_dir in sorted(dirs[dpath]):
            full = cname if dpath == "." else f"{dpath}/{cname}"
            children.append((cname, nid_of[full], 2 if is_dir else 1))
        # Pack dirents into 4 KiB block(s)
        dirent_area = bytearray()
        names_area = bytearray()
        base_name_off = 12 * len(children)
        for cname, cnid, ctype in children:
            raw_name = cname.encode("utf-8")
            dirent_area += struct.pack("<QHBB", cnid, base_name_off + len(names_area), ctype, 0)
            names_area += raw_name
        raw_dir = bytes(dirent_area + names_area)
        assert len(raw_dir) <= block_size
        padded = raw_dir.ljust(block_size, b"\0")
        node_data_blk[dpath] = (data_next_blk, len(raw_dir))
        data_chunks.append(padded)
        data_next_blk += 1

    for fpath in sorted(files):
        payload = files[fpath]
        blks = max(1, (len(payload) + block_size - 1) // block_size)
        padded = payload.ljust(blks * block_size, b"\0")
        node_data_blk[fpath] = (data_next_blk, len(payload))
        data_chunks.append(padded)
        data_next_blk += blks

    # Build metadata area
    meta_buf = bytearray(meta_blocks * block_size)
    ibody = struct.pack("<IB7sI", 0, 1, b"\0" * 7, shared_id)  # 16 bytes -> xattr_icount = 2
    for path in all_nodes:
        nid = nid_of[path]
        pos = nid * 32
        first_blk, size = node_data_blk[path]
        is_dir = path in dirs
        mode = (stat.S_IFDIR | 0o755) if is_dir else (stat.S_IFREG | 0o644)
        # Compact inode (32 bytes): fmt=0 (FLAT_PLAIN, compact), xattr_icount=2
        inode = struct.pack(
            "<HHHHIIIIHHI",
            0,
            2,
            mode,
            1,
            size,
            0,
            first_blk,
            nid + 1,
            0,
            0,
            0,
        )
        meta_buf[pos : pos + 32] = inode
        meta_buf[pos + 32 : pos + 48] = ibody

    total_blocks = data_next_blk
    sb = bytearray(128)
    sb[0:4] = android_image.EROFS_MAGIC
    sb[12] = 12  # block_size_bits = 12 (4096)
    struct.pack_into("<H", sb, 14, nid_of["."])
    struct.pack_into("<Q", sb, 24, 1230768000)
    struct.pack_into(
        "<III", sb, 36, total_blocks, meta_start_blk, 1
    )  # blocks, meta_blkaddr, xattr_blkaddr
    struct.pack_into("<IH", sb, 80, 0x3, 1 << android_image.EROFS_ALGORITHM_ZSTD)
    block0 = bytes(1024) + bytes(sb) + bytes(block_size - 1152)

    return block0 + xattr_block + bytes(meta_buf) + b"".join(data_chunks)


def write_identity(tmp: Path, text: str) -> Path:
    path = tmp / "identity.prop"
    path.write_text(text, encoding="utf-8")
    return path


MINIMAL_IDENTITY = (
    "# comment\n"
    "ro.product.device=kodiak\n"
    "ro.product.product.model=Pixel 11 Pro XL\n"
    "ro.build.fingerprint=google/kodiak/kodiak:17/CP4A.261105.040.D1/16731845:user/release-keys\n"
    "ro.build.version.security_patch=2026-11-05\n"
)


class GappsPreparationTests(unittest.TestCase):
    """Use the real archive preparer with a local transfer fixture."""

    def setUp(self) -> None:
        self.work = Path(
            self.enterContext(tempfile.TemporaryDirectory(prefix="test-gapps-prepare."))
        )
        self.tool = ROOT / "android/lineage-24/tools/gapps-system.py"
        self.cache = self.work / "cache"
        self.calls = self.work / "requests"
        self.source = self.work / "payload"
        self.source.write_bytes(b"archive fixture")
        self.pin = self.work / "gapps.env"
        tracked = gapps_image.read_pin(gapps_image.PIN_PATH, ValueError)
        self.version = "17.0.0-arm64-20000101_010203"
        self.pin.write_text(
            gapps_image.PIN_PATH.read_text(encoding="utf-8")
            .replace(tracked.version, self.version)
            .replace(tracked.zip_sha256, hashlib.sha256(self.source.read_bytes()).hexdigest())
            .replace(str(tracked.zip_size), str(self.source.stat().st_size)),
            encoding="utf-8",
        )
        transfer = self.work / "curl"
        transfer.write_text(
            """#!/bin/sh
set -eu
while [ "$#" -gt 0 ]; do
    case "$1" in
        --output) dest=$2; shift 2 ;;
        https://*) echo "$1" >> "$REQUESTS"; shift ;;
        *) shift ;;
    esac
done
cp "$PAYLOAD" "$dest"
""",
            encoding="utf-8",
        )
        transfer.chmod(0o755)
        self.env = {
            "PATH": f"{self.work}{os.pathsep}{os.environ['PATH']}",
            "PAYLOAD": str(self.source),
            "REQUESTS": str(self.calls),
            "UML_DEPENDENCY_CACHE": str(self.cache),
        }

    def prepare(self, *arguments: str) -> subprocess.CompletedProcess[str]:
        return run_py(self.tool, "prepare", "--pin", self.pin, *arguments, env=self.env)

    def test_prepare_fetches_the_pinned_version_once_and_reuses_verified_bytes(self) -> None:
        result = self.prepare()
        self.assertEqual(result.returncode, 0, result.stderr)
        archive = Path(result.stdout.strip())
        self.assertEqual(archive.parent, self.cache / "archives")
        self.assertEqual(archive.read_bytes(), self.source.read_bytes())
        self.source.unlink()
        for flags in ((), ("--no-fetch",)):
            cached = self.prepare(*flags)
            self.assertEqual(cached.returncode, 0, cached.stderr)
            self.assertEqual(cached.stdout, result.stdout)
        tag = f"MindTheGapps-{self.version}"
        self.assertEqual(
            self.calls.read_text().splitlines(),
            [f"https://github.com/MindTheGapps/17.0.0-arm64/releases/download/{tag}/{tag}.zip"],
        )

    def test_offline_miss_does_not_create_a_cache_or_contact_upstream(self) -> None:
        result = self.prepare("--no-fetch")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("--no-fetch", result.stderr)
        self.assertFalse(self.cache.exists())
        self.assertFalse(self.calls.exists())

    def test_wrong_download_is_never_published(self) -> None:
        self.source.write_bytes(b"invalid fixture")
        result = self.prepare()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("hash differs", result.stderr)
        self.assertFalse(list((self.cache / "archives").iterdir()))

    def test_corrupt_or_linked_cache_is_rejected_without_another_transfer(self) -> None:
        result = self.prepare()
        self.assertEqual(result.returncode, 0, result.stderr)
        archive = Path(result.stdout.strip())
        for payload, reason in ((b"x", "size"), (b"x" * self.source.stat().st_size, "SHA-256")):
            archive.write_bytes(payload)
            self.assertIn(reason, self.prepare().stderr)
        archive.unlink()
        archive.symlink_to(self.source)
        self.assertIn("symlink", self.prepare().stderr)
        self.assertEqual(len(self.calls.read_text().splitlines()), 1)

    def test_explicit_input_and_offline_build_never_fall_back_to_fetching(self) -> None:
        tool = self.work / "tool"
        tool.write_text("#!/bin/sh\necho zstd\n", encoding="utf-8")
        tool.chmod(0o755)
        for args, reason in (
            (("--gapps-inputs", self.work / "missing.zip"), "missing pinned GApps archive"),
            (("--no-fetch",), "--no-fetch"),
        ):
            result = run_py(
                self.tool,
                "build",
                "--pin",
                self.pin,
                "--release",
                self.work,
                "--output",
                self.work / "out",
                "--fsck-erofs",
                tool,
                "--mkfs-erofs",
                tool,
                "--emulator",
                tool,
                "--seven-zip",
                tool,
                *args,
                env=self.env,
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertIn(reason, result.stderr)
        self.assertFalse(self.calls.exists())
        self.assertFalse(self.cache.exists())


class GappsSystemTests(unittest.TestCase):
    def test_art_pass_uses_a_private_offline_boot_and_exact_cache_members(self) -> None:
        cache = gapps_image.ART_CACHE_NAMES
        with tempfile.TemporaryDirectory() as raw:
            scratch = Path(raw)
            release = scratch / "compiler"

            def command(args, **kwargs):
                self.assertGreater(kwargs["timeout"], 0)
                if args[0] == "launcher":
                    self.assertIn("--no-network", args)
                    self.assertIn(f"--android-data-disk={scratch}/data.img", args)
                    kwargs["stdout"].write(b"init: processing action (sys.boot_completed=1)\n")
                elif "-tGPT" in args:
                    (scratch / "art/2.userdata.img").touch()
                else:
                    self.assertEqual(args[0], "7zz")
                    image = args.index(str(scratch / "art/2.userdata.img"))
                    self.assertEqual(
                        set(args[image + 1 :]),
                        {f"dalvik-cache/arm64/{name}" for name in cache.values()},
                    )
                    for name in cache.values():
                        (scratch / "art" / name).write_bytes(name.encode())
                return subprocess.CompletedProcess(args, 0)

            with mock.patch.object(gapps_art.subprocess, "run", side_effect=command):
                files = gapps_art.precompile(
                    release, scratch, Path("launcher"), Path("7zz"), cache, ValueError
                )
            self.assertEqual(files, {key: name.encode() for key, name in cache.items()})

    def test_art_pass_never_extracts_from_an_incomplete_or_failed_boot(self) -> None:
        completed = b"init: processing action (sys.boot_completed=1)\n"
        for status, console in ((0, b""), (1, completed), (0, b"SIGILL\n" + completed)):
            with self.subTest(status=status, console=console), tempfile.TemporaryDirectory() as raw:
                scratch = Path(raw)

                def launch(args, status=status, console=console, **kwargs):
                    kwargs["stdout"].write(console)
                    return subprocess.CompletedProcess(args, status)

                with (
                    mock.patch.object(gapps_art.subprocess, "run", side_effect=launch) as run,
                    self.assertRaisesRegex(ValueError, "ART boot failed"),
                ):
                    gapps_art.precompile(
                        scratch / "compiler",
                        scratch,
                        Path("launcher"),
                        Path("7zz"),
                        gapps_image.ART_CACHE_NAMES,
                        ValueError,
                    )
                run.assert_called_once()

    def test_runtime_check_requires_image_hits_on_a_fresh_boot(self) -> None:
        verify = runpy.run_path(str(ROOT / "android/lineage-24/tools/verify-gapps-system.py"))[
            "verify_first_boot"
        ]
        rows = ["ArtService: Dexopting 3 packages with reason=first-boot"]
        for name, stem in (
            ("com.android.vending", "/product/priv-app/Phonesky/oat/arm64/Phonesky"),
            (
                "com.google.android.partnersetup",
                "/product/priv-app/GooglePartnerSetup/oat/arm64/GooglePartnerSetup",
            ),
            ("com.google.android.gms", "/system/framework/oat/arm64/" + gapps_image.GMS_OAT),
        ):
            rows.append(
                f"artd: GetBestInfo: odex next to the dex file ({stem}.odex) is kOatUpToDate with filter 'verify'"
            )
            rows.append(
                f"ArtService: Dexopt result: [packageName = {name}] result, status=SKIPPED, sizeBytes=0"
            )
        rows.append("Watchdog: Resuming HandlerChecker: main thread for reason: dexopt.")
        log = "\n".join(rows)
        manifest = {"schema_version": gapps_image.ARTIFACT_SCHEMA}
        exception = "ArtService: Unexpected package-level exception during dexopt"
        with mock.patch("sys.stderr", new_callable=io.StringIO) as stderr:
            verify(manifest, log + "\n" + exception)
            self.assertEqual(stderr.getvalue(), "")
            verify(manifest, log.replace(rows[-1], exception + "\n" + rows[-1]))
            self.assertIn("warning: 1 package-level ART exception", stderr.getvalue())
        with self.assertRaisesRegex(SystemExit, "does not carry"):
            verify({"schema_version": 1}, log)
        for bad in (
            log.replace("first-boot", "boot-after-ota"),
            "\n".join(rows[:-1]),
            # A later boot cannot supply the missing results or end of this one.
            "\n".join(rows[:3] + rows[0:1] + rows[3:]),
            log + "\n" + log.replace("SKIPPED", "PERFORMED", 1),
            log.replace("SKIPPED", "PERFORMED", 1),
            log.replace("com.android.vending", "other.app"),
            log.replace(rows[2], exception),
            log.replace("/system/framework/oat", "/data/dalvik-cache"),
        ):
            with self.assertRaises(SystemExit):
                verify(manifest, bad)

    def test_tracked_pin_is_well_formed(self) -> None:
        pin = gapps_image.read_pin(ROOT / "android/lineage-24/metadata/gapps.env", ValueError)
        self.assertEqual(pin.arch, "arm64")
        self.assertEqual(pin.android_sdk, 37)
        self.assertTrue(pin.version.startswith("17.0.0-arm64-"))

    def test_tracked_identity_is_kodiak_and_leaves_system_build_alone(self) -> None:
        identity = gapps_image.read_identity(ROOT / gapps_image.IDENTITY_SOURCE, ValueError)
        self.assertEqual(identity["ro.product.device"], "kodiak")
        self.assertEqual(identity["ro.product.model"], "Pixel 11 Pro XL")
        self.assertTrue(identity["ro.build.fingerprint"].startswith("google/kodiak/kodiak:17/"))
        self.assertFalse(
            [key for key in identity if key.startswith(("ro.system.build.", "ro.boot."))]
        )

    def test_identity_refuses_keys_outside_the_device_identity(self) -> None:
        with tempfile.TemporaryDirectory(prefix="test-gapps-identity.") as raw:
            tmp = Path(raw)
            for line in (
                "ro.boot.hardware=kodiak",
                "ro.hardware=kodiak",
                "ro.board.platform=malibu",
                "ro.system.build.fingerprint=google/kodiak/kodiak:17/X/1:user/release-keys",
                "ro.debuggable=0",
                "ro.product.device=again",
            ):
                with self.subTest(line=line), self.assertRaises(ValueError):
                    gapps_image.read_identity(
                        write_identity(tmp, MINIMAL_IDENTITY + line + "\n"), ValueError
                    )
            with self.assertRaises(ValueError):
                gapps_image.read_identity(
                    write_identity(tmp, "ro.product.device=kodiak\n"), ValueError
                )

    def test_apply_identity_overrides_in_place_and_appends_the_rest(self) -> None:
        with tempfile.TemporaryDirectory(prefix="test-gapps-identity.") as raw:
            identity = gapps_image.read_identity(
                write_identity(Path(raw), MINIMAL_IDENTITY), ValueError
            )
        lines = (
            gapps_image.apply_identity(STOCK_PRODUCT_BUILD_PROP, identity, ValueError)
            .decode()
            .splitlines()
        )
        self.assertEqual(lines[0], "# from generate-common-build-props")
        self.assertEqual(lines[1], "ro.product.product.brand=Andarium")
        self.assertEqual(lines[2], "ro.product.product.model=Pixel 11 Pro XL")
        self.assertEqual(lines[3], f"ro.build.fingerprint={identity['ro.build.fingerprint']}")
        self.assertEqual(lines[4], "ro.build.version.security_patch=2026-11-05")
        self.assertEqual(lines[5:7], ["ro.config.ringtone=Ring_Synth_04.ogg", "# end of file"])
        self.assertEqual(lines[8], f"# from {gapps_image.IDENTITY_SOURCE}")
        self.assertEqual(lines[10:], ["ro.product.device=kodiak"])

    def test_apply_identity_refuses_an_older_security_patch(self) -> None:
        with tempfile.TemporaryDirectory(prefix="test-gapps-identity.") as raw:
            identity = gapps_image.read_identity(
                write_identity(Path(raw), MINIMAL_IDENTITY.replace("2026-11-05", "2026-09-05")),
                ValueError,
            )
        with self.assertRaises(ValueError):
            gapps_image.apply_identity(STOCK_PRODUCT_BUILD_PROP, identity, ValueError)

    def test_uncompressed_reader_joins_blocks_and_the_inline_tail(self) -> None:
        payload = b"a" * 4096 + b"tail-bytes"
        image = payload[:4096] + b"\0" * 100 + payload[4096:]
        meta = gapps_image.InodeMeta(
            mode=stat.S_IFREG | 0o600,
            uid=0,
            gid=0,
            size=len(payload),
            layout=android_image.EROFS_LAYOUT_FLAT_INLINE,
            first_block=0,
            tail_offset=4196,
            xattrs={},
        )
        self.assertEqual(
            gapps_image.read_uncompressed_erofs_file(image, meta, "inline", ValueError), payload
        )

    @contextmanager
    def synthetic_artifact(
        self,
        *,
        schema: int = gapps_image.ARTIFACT_SCHEMA,
        product_changes: dict[str, bytes] | None = None,
    ) -> Iterator[tuple[Path, Path, Path]]:
        with tempfile.TemporaryDirectory(prefix="test-gapps.") as raw:
            tmp = Path(raw)
            repo = tmp / "repo"
            repo.mkdir()

            inputs = (
                gapps_image.GENERATOR_INPUTS_V1 if schema == 1 else gapps_image.GENERATOR_INPUTS
            )
            for rel in (
                *inputs,
                "android/lineage-24/support/release/input-paths.tsv",
                "android/lineage-24/metadata/base-manifest.xml",
                "android/lineage-24/metadata/lineage.env",
                "android/lineage-24/metadata/magisk.env",
                "kernel/mainline-6.18/artifacts/accepted-android-4k.env",
            ):
                src = ROOT / rel
                dst = repo / rel
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(src, dst)

            # Build synthetic stock release and GApps companion artifact
            stock_images_dir = tmp / "stock-images"
            stock_images_dir.mkdir()
            stock_boot = magisk_fixture.boot_image(b"ramdisk", size=65536)
            (stock_images_dir / "init_boot.img").write_bytes(stock_boot)
            (stock_images_dir / "recovery.img").write_bytes(stock_boot)
            for pname in ("system", "product", "system_ext", "vendor", "odm"):
                (stock_images_dir / f"{pname}.img").write_bytes(
                    build_synthetic_erofs({"etc/placeholder": f"stock-{pname}".encode()})
                )

            release_dir = repo / ".build/android/releases" / DIRECTORY
            (release_dir / "guest").mkdir(parents=True)
            (release_dir / "boot").mkdir(parents=True)
            (release_dir / "boot/kernel-command-line.txt").write_text(
                "androidboot.boot_devices=uml-blkdev.0,uml-blkdev.1 console=ttyS0\n",
                encoding="utf-8",
            )
            disk_tool = ROOT / "android/lineage-24/tools/ubd-disk.py"
            disk_policy = ROOT / "android/lineage-24/support/image/disk-policy.json"
            res = run_py(
                disk_tool,
                "assemble",
                "--policy",
                disk_policy,
                "--images-dir",
                stock_images_dir,
                "--output-dir",
                release_dir / "guest",
            )
            self.assertEqual(res.returncode, 0, res.stderr)

            stock_disk_bytes = (release_dir / "guest/system.img").read_bytes()
            stock_layout_bytes = (release_dir / "guest/partition-layout.json").read_bytes()
            stock_layout = json.loads(stock_layout_bytes.decode("utf-8"))
            cmd_size = (release_dir / "boot/kernel-command-line.txt").stat().st_size

            rel_manifest = {
                "acceptance": "accepted",
                "release_id": RELEASE_ID,
                "directory_name": DIRECTORY,
                "product_family": FAMILY,
                "android": {
                    "major": 17,
                    "build_number": 99,
                    "fingerprint": "Andarium/lineage_andarium/andarium:17/CP2A/99:user/release-keys",
                    "security_patch": "2026-10-01",
                },
                "kernel": {"page_size": 4096},
                "outer": {"input_trees": {}},
                "inventory": [
                    {
                        "path": "boot/kernel-command-line.txt",
                        "role": "kernel-command-line",
                        "size": cmd_size,
                    },
                    {
                        "path": "guest/partition-layout.json",
                        "role": "partition-layout",
                        "size": len(stock_layout_bytes),
                    },
                    {
                        "path": "guest/system.img",
                        "role": "system-disk",
                        "size": len(stock_disk_bytes),
                    },
                ],
            }
            rel_manifest_bytes = (json.dumps(rel_manifest, indent=2, sort_keys=True) + "\n").encode(
                "utf-8"
            )
            (release_dir / "release-manifest.json").write_bytes(rel_manifest_bytes)

            # Build the companion disk, binding even deliberately malformed files to their digests.
            gapps_images_dir = tmp / "gapps-images"
            shutil.copytree(stock_images_dir, gapps_images_dir)
            injected_record: dict[str, dict[str, dict[str, object]]] = {}
            identity = gapps_image.read_identity(repo / gapps_image.IDENTITY_SOURCE, ValueError)
            identity_build_prop = gapps_image.apply_identity(
                STOCK_PRODUCT_BUILD_PROP, identity, ValueError
            )
            for pname, req_files in gapps_image.CORE_PARTITION_FILES.items():
                files_map = {"etc/placeholder": f"stock-{pname}".encode()}
                if pname == gapps_image.IDENTITY_PARTITION:
                    files_map[gapps_image.IDENTITY_FILE] = identity_build_prop
                injected = {rel: f"gapps-{pname}-{rel}".encode() * 8 for rel in req_files}
                if pname == "product" and schema == gapps_image.ARTIFACT_SCHEMA:
                    injected[gapps_image.ART_INIT_PATH] = gapps_image.ART_INIT
                    for rel, name in gapps_image.ART_CACHE_NAMES.items():
                        if rel.endswith(".odex"):
                            injected[rel] = (
                                b"\x7fELF\x02\x01".ljust(18, b"\0") + b"\xb7\0"
                                b"compiler-filter\0verify\0compilation-reason\0first-boot\0"
                                + name.encode()
                            )
                        else:
                            injected[rel] = b"vdex" + rel.encode()
                files_map.update(injected)
                if pname == "product" and product_changes:
                    files_map.update(product_changes)
                injected_record[pname] = {
                    rel: {
                        "sha256": hashlib.sha256(files_map[rel]).hexdigest(),
                        "size": len(files_map[rel]),
                    }
                    for rel in injected
                }
                (gapps_images_dir / f"{pname}.img").write_bytes(build_synthetic_erofs(files_map))

            artifact_dir = repo / ".build/android/gapps" / DIRECTORY
            artifact_dir.mkdir(parents=True)
            res2 = run_py(
                disk_tool,
                "assemble",
                "--policy",
                disk_policy,
                "--images-dir",
                gapps_images_dir,
                "--output-dir",
                artifact_dir,
            )
            self.assertEqual(res2.returncode, 0, res2.stderr)

            gapps_layout_bytes = (artifact_dir / "partition-layout.json").read_bytes()
            gapps_layout = json.loads(gapps_layout_bytes.decode("utf-8"))
            stock_parts = {
                p["name"]: p["sha256"] for p in stock_layout["system_disk"]["partitions"]
            }
            gapps_parts = {p["name"]: p for p in gapps_layout["system_disk"]["partitions"]}
            pin = gapps_image.read_pin(repo / "android/lineage-24/metadata/gapps.env", ValueError)

            gapps_manifest = {
                "schema_version": schema,
                "release_id": RELEASE_ID,
                "release_manifest_sha256": hashlib.sha256(rel_manifest_bytes).hexdigest(),
                "stock_system_disk_sha256": stock_layout["system_disk"]["sha256"],
                "gapps": {
                    "name": "MindTheGapps",
                    "profile": "core",
                    "version": pin.version,
                    "android_sdk": pin.android_sdk,
                    "arch": pin.arch,
                    "zip_sha256": pin.zip_sha256,
                    "zip_size": pin.zip_size,
                },
                "system_disk": {
                    "path": "guest/system.img",
                    "sha256": gapps_layout["system_disk"]["sha256"],
                    "size": gapps_layout["system_disk"]["size_bytes"],
                },
                "layout": {
                    "path": "guest/partition-layout.json",
                    "sha256": hashlib.sha256(gapps_layout_bytes).hexdigest(),
                    "size": len(gapps_layout_bytes),
                },
                "partitions": {
                    "product": {
                        "sha256": gapps_parts["product"]["sha256"],
                        "size_bytes": gapps_parts["product"]["size_bytes"],
                        "stock_sha256": stock_parts["product"],
                    },
                    "system_ext": {
                        "sha256": gapps_parts["system_ext"]["sha256"],
                        "size_bytes": gapps_parts["system_ext"]["size_bytes"],
                        "stock_sha256": stock_parts["system_ext"],
                    },
                    "unchanged": {k: stock_parts[k] for k in gapps_image.UNCHANGED_PARTITIONS},
                },
                "injected_files": injected_record,
                "identity": {
                    "device": "kodiak",
                    "fingerprint": identity["ro.build.fingerprint"],
                    "build_prop": {
                        "sha256": hashlib.sha256(identity_build_prop).hexdigest(),
                        "size": len(identity_build_prop),
                    },
                },
                "generator": {
                    rel: hashlib.sha256((repo / rel).read_bytes()).hexdigest() for rel in inputs
                },
            }
            gapps_manifest_bytes = (
                json.dumps(gapps_manifest, indent=2, sort_keys=True) + "\n"
            ).encode("utf-8")
            (artifact_dir / "manifest.json").write_bytes(gapps_manifest_bytes)

            accepted_gapps_text = gapps_image.render_accepted(
                gapps_manifest_bytes, gapps_manifest, archives="yes"
            )
            accepted_gapps_path = repo / gapps_image.ACCEPTED_DESCRIPTOR
            accepted_gapps_path.write_text(accepted_gapps_text, encoding="utf-8")
            yield repo, release_dir, artifact_dir

    def test_schema_one_accepts_only_core_files_and_original_generator_inputs(self) -> None:
        with self.synthetic_artifact(schema=1) as (repo, release_dir, artifact_dir):
            accepted = gapps_image.read_accepted(repo / gapps_image.ACCEPTED_DESCRIPTOR, ValueError)
            manifest = gapps_image.verify_against_release(
                artifact_dir, release_dir, ValueError, accepted=accepted
            )
            self.assertEqual(accepted["LINEAGE24_ACCEPTED_GAPPS_SCHEMA"], "1")
            self.assertEqual(set(manifest["generator"]), set(gapps_image.GENERATOR_INPUTS_V1))
            current_inputs = {key: "a" * 64 for key in gapps_image.GENERATOR_INPUTS}
            with self.assertRaisesRegex(ValueError, "generator"):
                gapps_image.validate_manifest({**manifest, "generator": current_inputs}, ValueError)
            manifest["injected_files"]["product"][gapps_image.ART_INIT_PATH] = {
                "sha256": "a" * 64,
                "size": 1,
            }
            with self.assertRaisesRegex(ValueError, r"injected_files\.product"):
                gapps_image.validate_manifest(manifest, ValueError)

    def test_art_manifest_requires_every_pair_and_matching_payload_digests(self) -> None:
        with self.synthetic_artifact() as (_, _, artifact_dir):
            raw = (artifact_dir / "manifest.json").read_bytes()
            for stem in gapps_image.ART_CACHE.values():
                with (
                    self.subTest(missing=stem),
                    self.assertRaisesRegex(ValueError, r"injected_files\.product"),
                ):
                    manifest = json.loads(raw)
                    for suffix in (".odex", ".vdex"):
                        del manifest["injected_files"]["product"][stem + suffix]
                    gapps_image.validate_manifest(manifest, ValueError)

            manifest = json.loads(raw)
            old_inputs = {
                key: manifest["generator"][key] for key in gapps_image.GENERATOR_INPUTS_V1
            }
            with self.assertRaisesRegex(ValueError, "generator"):
                gapps_image.validate_manifest({**manifest, "generator": old_inputs}, ValueError)
            manifest["injected_files"]["product"][gapps_image.ART_FILES[0]]["sha256"] = "0" * 64
            (artifact_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "payload SHA-256 differs"):
                gapps_image.check_gapps_directory(artifact_dir, ValueError)

    def test_art_image_rejects_invalid_payloads_and_undeclared_overlay_files(self) -> None:
        for path, payload, error in (
            (
                gapps_image.ART_INIT_PATH,
                gapps_image.ART_INIT.replace(b" ro ", b" rw "),
                "ART init rule",
            ),
            (gapps_image.ART_FILES[0], b"invalid", "invalid GApps ART file"),
            (gapps_image.ART_COMPILE_PATH, b"on boot", "temporary compilation rule"),
            ("etc/gapps-oat/arm64/services.odex", b"\x7fELFextra", "ART overlay contents"),
        ):
            with (
                self.subTest(path=path),
                self.synthetic_artifact(product_changes={path: payload}) as (_, _, artifact),
                self.assertRaisesRegex(ValueError, error),
            ):
                gapps_image.check_gapps_directory(artifact, ValueError)

    def test_a_proof_with_gapps_keeps_the_stock_binding_and_uses_its_own_aot_identity(self) -> None:
        identity = runpy.run_path(str(ROOT / "Andarium/scripts/runtime_release_identity.py"))
        with self.synthetic_artifact() as (repo, release, artifact):
            source = release / "release-manifest.json"
            record = artifact / "manifest.json"
            staged = repo / "out"
            proof = json.loads(source.read_bytes())
            gapps = json.loads(record.read_bytes())
            proof["acceptance"] = "unsigned-proof"
            proof["android"]["signed"] = False
            proof["release_id"] = gapps["release_id"] = f"unsigned-proof-{RELEASE_ID}"

            def stage(stock):
                proof["producer"] = {"system_disk_sha256": stock}
                source.write_text(json.dumps(proof))
                gapps["release_manifest_sha256"] = hashlib.sha256(source.read_bytes()).hexdigest()
                record.write_text(json.dumps(gapps))
                return run_py(
                    ROOT / "Andarium/scripts/stage-system-image.py",
                    "--release",
                    release,
                    "--unsigned-proof",
                    "--gapps-artifact",
                    artifact,
                    "--output",
                    staged,
                )

            good = stage(gapps["stock_system_disk_sha256"])
            self.assertEqual(good.returncode, 0, good.stderr)
            self.assertIsNone(identity["read_identity"](staged)[identity["AS_BUILT_KEY"]])
            self.assertIn("by its staged manifest only", good.stdout)
            gapps_image.verify_staged_system(staged, ValueError, stock_release=release)
            before = (staged / "release-manifest.json").read_bytes()
            bad = stage("1" * 64)
            self.assertNotEqual(bad.returncode, 0)
            self.assertIn("producer recorded", bad.stderr)
            self.assertEqual((staged / "release-manifest.json").read_bytes(), before)

    def test_synthetic_artifact_verifies_stages_and_passes_archive_checks(self) -> None:
        with self.synthetic_artifact() as (repo, release_dir, artifact_dir):
            subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
            rel_manifest = json.loads((release_dir / "release-manifest.json").read_bytes())
            gapps_manifest = json.loads((artifact_dir / "manifest.json").read_bytes())
            accepted_gapps_path = repo / gapps_image.ACCEPTED_DESCRIPTOR
            accepted_rel_path = repo / "android/lineage-24/metadata/accepted-release.env"
            accepted_rel_path.write_text(
                "\n".join(
                    [
                        "# SPDX-License-Identifier: GPL-2.0-or-later",
                        "LINEAGE24_ACCEPTED_SCHEMA=8",
                        f"LINEAGE24_ACCEPTED_RELEASE_ID='{RELEASE_ID}'",
                        f"LINEAGE24_ACCEPTED_DIRECTORY_NAME='{DIRECTORY}'",
                        f"LINEAGE24_ACCEPTED_PRODUCT_FAMILY='{FAMILY}'",
                        "LINEAGE24_ACCEPTED_ANDROID_MAJOR=17",
                        "LINEAGE24_ACCEPTED_ROOT_RECORD_SHA256='none'",
                        "",
                    ]
                ),
                encoding="utf-8",
            )
            # Minimal input-paths.tsv so check-embedded-artifacts --android-release runs cleanly in synthetic repo
            (repo / "android/lineage-24/support/release/input-paths.tsv").write_text(
                "input\tandroid/lineage-24/metadata/lineage.env\ttest\n",
                encoding="utf-8",
            )
            subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "init"], check=True)
            lineage_blob = subprocess.run(
                [
                    "git",
                    "-C",
                    str(repo),
                    "rev-parse",
                    "HEAD:android/lineage-24/metadata/lineage.env",
                ],
                check=True,
                capture_output=True,
                text=True,
            ).stdout.strip()
            rel_manifest["outer"]["input_trees"] = {
                "android/lineage-24/metadata/lineage.env": lineage_blob
            }
            rel_manifest_bytes = (json.dumps(rel_manifest, indent=2, sort_keys=True) + "\n").encode(
                "utf-8"
            )
            (release_dir / "release-manifest.json").write_bytes(rel_manifest_bytes)
            gapps_manifest["release_manifest_sha256"] = hashlib.sha256(
                rel_manifest_bytes
            ).hexdigest()
            gapps_manifest_bytes = (
                json.dumps(gapps_manifest, indent=2, sort_keys=True) + "\n"
            ).encode("utf-8")
            (artifact_dir / "manifest.json").write_bytes(gapps_manifest_bytes)
            accepted_gapps_path.write_text(
                gapps_image.render_accepted(gapps_manifest_bytes, gapps_manifest, archives="yes"),
                encoding="utf-8",
            )
            accepted_rel_path.write_text(
                accepted_rel_path.read_text(encoding="utf-8")
                + f"LINEAGE24_ACCEPTED_INPUT_TREES='android/lineage-24/metadata/lineage.env={lineage_blob}'\n",
                encoding="utf-8",
            )
            subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "bind"], check=True)

            # 1. Verify standalone artifact
            ver = run_py(
                ROOT / "android/lineage-24/tools/verify-gapps-system.py",
                "--artifact",
                artifact_dir,
                "--release",
                release_dir,
                "--pin",
                repo / "android/lineage-24/metadata/gapps.env",
                "--accepted",
                accepted_gapps_path,
            )
            self.assertEqual(ver.returncode, 0, ver.stderr)
            for field, value in (
                ("fingerprint", "google/other/other:17/X/1:user/release-keys"),
                ("device", "other"),
            ):
                tampered = json.loads(gapps_manifest_bytes)
                tampered["identity"][field] = value
                with self.subTest(field=field), self.assertRaises(ValueError):
                    gapps_image._verify_disk_and_erofs(
                        tampered,
                        artifact_dir / "system.img",
                        artifact_dir / "partition-layout.json",
                        ValueError,
                    )

            # 2. Stage via stage-system-image.py
            staged_dir = repo / ".build/andarium-system"
            stg = run_py(
                ROOT / "Andarium/scripts/stage-system-image.py",
                "--acceptance",
                accepted_rel_path,
                "--releases",
                repo / ".build/android/releases",
                "--gapps-acceptance",
                accepted_gapps_path,
                "--gapps-root",
                repo / ".build/android/gapps",
                "--ksu-acceptance",
                repo / "android/lineage-24/metadata/nonexistent-ksu.env",
                "--output",
                staged_dir,
            )
            self.assertEqual(stg.returncode, 0, stg.stderr)
            self.assertTrue((staged_dir / "gapps/manifest.json").is_file())
            self.assertFalse((staged_dir / "gapps/system.img").exists())

            # An equivalent manifest substituted after selection is not the accepted file.
            staging = runpy.run_path(str(ROOT / "Andarium/scripts/stage-system-image.py"))
            accepted = gapps_image.read_accepted(accepted_gapps_path, ValueError)
            source = staging["Companion"](artifact_dir, accepted)
            (artifact_dir / "manifest.json").write_bytes(gapps_manifest_bytes + b"\n")
            with self.assertRaisesRegex(staging["StageError"], "manifest digest differs"):
                staging["stage"](release_dir, staged_dir, gapps_source=source)
            self.assertEqual(
                (staged_dir / "gapps/manifest.json").read_bytes(), gapps_manifest_bytes
            )
            (artifact_dir / "manifest.json").write_bytes(gapps_manifest_bytes)

            # 3. Check embedded artifacts (--android-release --gapps) with simulated .app
            fake_app = repo.parent / "Andarium.app"
            shutil.copytree(staged_dir, fake_app / "andarium-system")
            chk = run_py(
                ROOT / "scripts/check-embedded-artifacts.py",
                "--repository",
                repo,
                "--staged",
                staged_dir,
                "--app",
                fake_app,
                "--android-release",
                "--gapps",
            )
            self.assertEqual(chk.returncode, 0, chk.stderr)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--source-root", type=Path, default=ROOT)
    arguments, rest = parser.parse_known_args()
    configure(arguments.source_root)
    unittest.main(argv=[sys.argv[0], *rest], verbosity=2)


if __name__ == "__main__":
    main()
