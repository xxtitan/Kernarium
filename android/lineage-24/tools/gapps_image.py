# SPDX-License-Identifier: GPL-2.0-or-later
"""The MindTheGapps companion system image of an Android release.

An Android release can have a companion `gapps/` artifact built from its
read-only `system.img` and the pinned archive declared in `metadata/gapps.env`.
Only `product` and `system_ext` are repacked with the Core Google services
subset; `init_boot`, `recovery`, `system`, `vendor` and `odm` stay byte-for-byte
identical to the stock release so Magisk/KernelSU boot images and the AOT blob
remain bound to the same stock partitions. The repacked `product` also carries
the device identity of `support/identity/kodiak.prop` in its `etc/build.prop`,
which init reads last, so its values override the other partitions'.

Synthesis uses Zstandard-capable EROFS tools, the Android launcher and 7-Zip.
Staging and archive checks read GPT and EROFS metadata in pure Python.
"""

from __future__ import annotations

__import__("sys").dont_write_bytecode = True

import hashlib
import io
import json
import os
import re
import shutil
import stat
import struct
import subprocess
import sys
import tarfile
import tempfile
import uuid
import zipfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

import android_image
import magisk_image

_ARTIFACTS = str(Path(__file__).resolve().parents[3] / "kernel/common/artifacts")
if _ARTIFACTS not in sys.path:
    sys.path.insert(0, _ARTIFACTS)
import contract_checks  # noqa: E402

Error = android_image.Error

ANDROID_ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = ANDROID_ROOT.parents[1]
PIN_PATH = ANDROID_ROOT / "metadata/gapps.env"
ACCEPTED_DESCRIPTOR = "android/lineage-24/metadata/accepted-gapps.env"
INSTALLED_GAPPS = ".build/android/gapps"
COMPRESS_HINTS_PATH = ANDROID_ROOT / "overlay/config/erofs_compress_hints.txt"
DISK_POLICY_PATH = ANDROID_ROOT / "support/image/disk-policy.json"
DISK_TOOL_PATH = ANDROID_ROOT / "tools/ubd-disk.py"
DEFAULT_EROFS_BIN = REPO_ROOT / ".build/erofs-zstd/bin"
IDENTITY_SOURCE = "android/lineage-24/support/identity/kodiak.prop"

ARTIFACT_SCHEMA = 2
GAPPS_DIRECTORY = "gapps"
MANIFEST_NAME = "manifest.json"
MANIFEST_PATH = f"{GAPPS_DIRECTORY}/{MANIFEST_NAME}"
ARTIFACT_DISK_NAME = "system.img"
ARTIFACT_LAYOUT_NAME = "partition-layout.json"
RELEASE_MANIFEST = "release-manifest.json"
SYSTEM_DISK = "guest/system.img"
PARTITION_LAYOUT = "guest/partition-layout.json"

GAPPS_NAME = "MindTheGapps"
GAPPS_PROFILE = "core"
SELINUX_SYSTEM_FILE = b"u:object_r:system_file:s0"
EROFS_BLOCK_SIZE = 4096
EROFS_BLOCK_BITS = 12
MAX_GAPPS_ZIP_SIZE = 2 * 1024 * 1024 * 1024
MAX_INJECTED_FILE_SIZE = 512 * 1024 * 1024
MAX_IDENTITY_SIZE = 64 * 1024

IDENTITY_PARTITION = "product"
IDENTITY_FILE = "etc/build.prop"
# Device identity keys the product build.prop may override. ro.system.build.*
# stays the release's own: Android detects a system update from it.
IDENTITY_KEY_RE = re.compile(
    r"""ro\.(?:
        product(?:\.(?:product|system|system_ext|vendor|odm|bootimage))?
            \.(?:brand|device|manufacturer|model|name)
      | product\.(?:brand|device|manufacturer|model|name)_for_attestation
      | (?:(?:product|system_ext|vendor|odm|bootimage)\.)?build
            \.(?:date|date\.utc|fingerprint|id|uuid|version\.incremental)
      | build\.(?:description|device_family|display\.id|flavor|host|product|user
            |version\.security_patch)
      | vendor\.build\.security_patch
      | product\.board
      | soc\.(?:manufacturer|model)
    )""",
    re.VERBOSE,
)
IDENTITY_REQUIRED_KEYS = ("ro.build.fingerprint", "ro.build.version.security_patch", "ro.product.device")
SECURITY_PATCH_KEY = "ro.build.version.security_patch"
SECURITY_PATCH_RE = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")

REPACKED_PARTITIONS = ("product", "system_ext")
UNCHANGED_PARTITIONS = ("init_boot", "recovery", "system", "vendor", "odm")
ALL_PARTITIONS = ("init_boot", "recovery", "system", "product", "system_ext", "vendor", "odm")

# The minimal Core subset injected from MindTheGapps into product/ and system_ext/.
CORE_PRODUCT_FILES = (
    "apex/com.google.android.gmssystem.prodvic.apex",
    "etc/default-permissions/default-permissions-google.xml",
    "etc/init/gapps.rc",
    "etc/permissions/com.google.android.dialer.support.xml",
    "etc/permissions/privapp-permissions-google-product.xml",
    "etc/security/fsverity/gms_fsverity_cert.der",
    "etc/sysconfig/allowed_apex_com.google.android.gmssystem.xml",
    "etc/sysconfig/google-hiddenapi-package-allowlist.xml",
    "etc/sysconfig/google.xml",
    "etc/sysconfig/sysconfig-mtg.xml",
    "framework/com.google.android.dialer.support.jar",
    "overlay/GmsOverlay.apk",
    "overlay/GmsSettingsOverlay.apk",
    "overlay/GmsSettingsProviderOverlay.apk",
    "priv-app/GooglePartnerSetup/GooglePartnerSetup.apk",
    "priv-app/Phonesky/Phonesky.apk",
)

CORE_SYSTEM_EXT_FILES = (
    "etc/permissions/privapp-permissions-google-system_ext.xml",
    "priv-app/GoogleServicesFramework/GoogleServicesFramework.apk",
)

CORE_PARTITION_FILES: dict[str, tuple[str, ...]] = {
    "product": CORE_PRODUCT_FILES,
    "system_ext": CORE_SYSTEM_EXT_FILES,
}

# The three primary dex locations that ART verifies on a clean data disk.
# The GMS APEX mount point uses its manifest name, not the .prodvic filename.
GMS_OAT = (
    "apex@com.google.android.gmssystem@priv-app@PrebuiltGmsCoreVic@361800000"
    "@PrebuiltGmsCoreVic.apk@classes"
)
ART_CACHE = {
    f"product@priv-app@{app}@{app}.apk@classes": f"priv-app/{app}/oat/arm64/{app}"
    for app in ("GooglePartnerSetup", "Phonesky")
}
ART_CACHE[GMS_OAT] = f"etc/gapps-oat/arm64/{GMS_OAT}"
ART_CACHE_NAMES = {
    f"{dest}.{target}": f"{source}.{ext}"
    for source, dest in ART_CACHE.items()
    for ext, target in (("dex", "odex"), ("vdex", "vdex"))
}
ART_FILES = tuple(ART_CACHE_NAMES)
ART_COMPILE_PATH = "etc/init/kernarium_gapps_compile.rc"
ART_INIT_PATH = "etc/init/kernarium_gapps_oat.rc"
# ART resolves APEX app odex files under /system. Keep stock files first and
# expose only the GMS pair as a second, read-only lower layer before odsign.
ART_INIT = (
    b"on post-fs\n"
    b"    mount overlay overlay /system/framework/oat/arm64 ro nodev nosuid "
    b"lowerdir=/system/framework/oat/arm64:/product/etc/gapps-oat/arm64\n"
)

GENERATOR_INPUTS_V1 = (
    "android/lineage-24/metadata/gapps.env",
    "android/lineage-24/overlay/config/erofs_compress_hints.txt",
    "android/lineage-24/support/identity/kodiak.prop",
    "android/lineage-24/support/image/disk-policy.json",
    "android/lineage-24/tools/gapps-system.py",
    "android/lineage-24/tools/gapps_image.py",
    "android/lineage-24/tools/ubd-disk.py",
)
GENERATOR_INPUTS = (*GENERATOR_INPUTS_V1, "android/lineage-24/tools/gapps_art.py")

ACCEPTED_FIELDS = (
    ("LINEAGE24_ACCEPTED_GAPPS_SCHEMA", True),
    ("LINEAGE24_ACCEPTED_GAPPS_RELEASE_ID", False),
    ("LINEAGE24_ACCEPTED_GAPPS_MANIFEST_SHA256", False),
    ("LINEAGE24_ACCEPTED_GAPPS_LAYOUT_SHA256", False),
    ("LINEAGE24_ACCEPTED_GAPPS_SYSTEM_DISK_SHA256", False),
    ("LINEAGE24_ACCEPTED_GAPPS_ARCHIVES", False),
)
ARCHIVES_KEY = "LINEAGE24_ACCEPTED_GAPPS_ARCHIVES"
ARCHIVE_STATES = ("no", "yes")

VERSION_RE = re.compile(r"^[0-9]+\.[0-9]+\.[0-9]+-[A-Za-z0-9._-]+$")
HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
RELEASE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")

XATTR_PREFIXES = {
    1: "user.",
    2: "system.posix_acl_access",
    3: "system.posix_acl_default",
    4: "trusted.",
    6: "security.",
}

PIN_KEYS = {
    "LINEAGE24_GAPPS_SCHEMA",
    "LINEAGE24_GAPPS_NAME",
    "LINEAGE24_GAPPS_VERSION",
    "LINEAGE24_GAPPS_ANDROID_SDK",
    "LINEAGE24_GAPPS_ARCH",
    "LINEAGE24_GAPPS_ZIP_SHA256",
    "LINEAGE24_GAPPS_ZIP_SIZE",
}


@dataclass(frozen=True)
class Pin:
    version: str
    android_sdk: int
    arch: str
    zip_sha256: str
    zip_size: int


@dataclass(frozen=True)
class InodeMeta:
    mode: int
    uid: int
    gid: int
    size: int
    layout: int
    first_block: int
    tail_offset: int
    xattrs: dict[str, bytes]


def zip_filename(version: str) -> str:
    return f"MindTheGapps-{version}.zip"


def _positive_int(raw: str, label: str, error: Error) -> int:
    try:
        value = int(raw)
    except ValueError as failure:
        raise error(f"{label} is not an integer: {raw}") from failure
    if value < 1:
        raise error(f"{label} must be positive")
    return value


def sha256_file(path: Path, error: Error) -> tuple[str, int]:
    if path.is_symlink() or not path.is_file():
        raise error(f"expected a regular non-symlink file: {path}")
    digest = hashlib.sha256()
    total = 0
    try:
        with path.open("rb") as handle:
            while chunk := handle.read(4 << 20):
                digest.update(chunk)
                total += len(chunk)
    except OSError as failure:
        raise error(f"cannot read {path}: {failure}") from failure
    return digest.hexdigest(), total


def read_pin(path: Path, error: Error) -> Pin:
    values = contract_checks.parse_assignments(path, error)
    if set(values) != PIN_KEYS:
        raise error("the GApps pin does not have exactly its expected fields")
    if values["LINEAGE24_GAPPS_SCHEMA"] != "1":
        raise error("the GApps pin is not schema 1")
    if values["LINEAGE24_GAPPS_NAME"] != GAPPS_NAME:
        raise error(f"LINEAGE24_GAPPS_NAME is not {GAPPS_NAME}")
    if VERSION_RE.fullmatch(values["LINEAGE24_GAPPS_VERSION"]) is None:
        raise error(f"LINEAGE24_GAPPS_VERSION is malformed: {values['LINEAGE24_GAPPS_VERSION']}")
    if values["LINEAGE24_GAPPS_ARCH"] != "arm64":
        raise error(f"LINEAGE24_GAPPS_ARCH must be arm64, got {values['LINEAGE24_GAPPS_ARCH']}")
    if HEX64_RE.fullmatch(values["LINEAGE24_GAPPS_ZIP_SHA256"]) is None:
        raise error("LINEAGE24_GAPPS_ZIP_SHA256 is not a SHA-256 digest")
    return Pin(
        version=values["LINEAGE24_GAPPS_VERSION"],
        android_sdk=_positive_int(values["LINEAGE24_GAPPS_ANDROID_SDK"], "GApps Android SDK", error),
        arch=values["LINEAGE24_GAPPS_ARCH"],
        zip_sha256=values["LINEAGE24_GAPPS_ZIP_SHA256"],
        zip_size=_positive_int(values["LINEAGE24_GAPPS_ZIP_SIZE"], "GApps archive size", error),
    )


def resolve_pinned_zip(gapps_inputs: Path, pin: Pin, error: Error) -> Path:
    """Resolve and verify the pinned MindTheGapps archive from a directory or file path."""
    if gapps_inputs.is_symlink():
        raise error(f"GApps input path must not be a symlink: {gapps_inputs}")
    candidate = gapps_inputs / zip_filename(pin.version) if gapps_inputs.is_dir() else gapps_inputs
    if candidate.is_symlink() or not candidate.is_file():
        raise error(f"missing pinned GApps archive: {candidate}")
    size = candidate.stat().st_size
    if size > MAX_GAPPS_ZIP_SIZE or size != pin.zip_size:
        raise error(f"GApps archive size is {size}, expected {pin.zip_size}: {candidate}")
    digest, _ = sha256_file(candidate, error)
    if digest != pin.zip_sha256:
        raise error(f"GApps archive SHA-256 differs from metadata/gapps.env: {candidate}")
    return candidate


def extract_core_payloads(
    zip_path: Path, pin: Pin, error: Error
) -> dict[str, dict[str, bytes]]:
    """Extract and validate the Core GApps file payloads from the verified zip archive."""
    try:
        with zipfile.ZipFile(zip_path, "r") as archive:
            names = set(archive.namelist())
            if "build.prop" not in names:
                raise error("MindTheGapps archive lacks build.prop")
            props: dict[str, str] = {}
            for raw in archive.read("build.prop").decode("utf-8", errors="strict").splitlines():
                key, sep, val = raw.partition("=")
                if sep:
                    props[key.strip()] = val.strip()
            if props.get("arch") != pin.arch:
                raise error(f"MindTheGapps archive arch is {props.get('arch')!r}, expected {pin.arch!r}")
            if props.get("version") != str(pin.android_sdk):
                raise error(
                    f"MindTheGapps archive SDK is {props.get('version')!r}, expected {pin.android_sdk}"
                )
            extracted: dict[str, dict[str, bytes]] = {}
            for partition, rel_paths in CORE_PARTITION_FILES.items():
                part_files: dict[str, bytes] = {}
                for rel in rel_paths:
                    member = f"system/{partition}/{rel}"
                    if member not in names:
                        raise error(f"MindTheGapps archive omits required Core entry: {member}")
                    info = archive.getinfo(member)
                    if info.is_dir() or info.file_size <= 0 or info.file_size > MAX_INJECTED_FILE_SIZE:
                        raise error(f"MindTheGapps entry has an invalid size: {member}")
                    data = archive.read(info)
                    if len(data) != info.file_size:
                        raise error(f"MindTheGapps entry read short: {member}")
                    part_files[rel] = data
                extracted[partition] = part_files
            return extracted
    except (OSError, zipfile.BadZipFile, UnicodeError) as failure:
        raise error(f"cannot read MindTheGapps archive {zip_path}: {failure}") from failure


def _prop_assignment(line: str) -> tuple[str, str] | None:
    """Return the key and value of a build.prop assignment line, or None for blanks and comments."""
    stripped = line.strip()
    if not stripped or stripped.startswith("#"):
        return None
    key, sep, value = line.partition("=")
    if not sep:
        return None
    return key.strip(), value


def read_identity(path: Path, error: Error) -> dict[str, str]:
    """Read the device identity properties, in file order, and check each key is allowed."""
    raw = magisk_image.read_file(path, MAX_IDENTITY_SIZE, "the device identity", error)
    try:
        text = raw.decode("utf-8", errors="strict")
    except UnicodeError as failure:
        raise error(f"{path} is not UTF-8") from failure
    identity: dict[str, str] = {}
    for number, line in enumerate(text.splitlines(), start=1):
        assignment = _prop_assignment(line)
        if assignment is None:
            if line.strip() and not line.strip().startswith("#"):
                raise error(f"{path}:{number} is not a key=value line")
            continue
        key, value = assignment
        if IDENTITY_KEY_RE.fullmatch(key) is None:
            raise error(f"{path}:{number} sets {key}, which is not a device identity property")
        if key in identity:
            raise error(f"{path}:{number} sets {key} twice")
        if not value or value != value.strip() or any(ord(ch) < 0x20 for ch in value):
            raise error(f"{path}:{number} has an empty or malformed value for {key}")
        identity[key] = value
    missing = [key for key in IDENTITY_REQUIRED_KEYS if key not in identity]
    if missing:
        raise error(f"{path} omits required identity properties: {missing}")
    if SECURITY_PATCH_RE.fullmatch(identity[SECURITY_PATCH_KEY]) is None:
        raise error(f"{path} sets a malformed {SECURITY_PATCH_KEY}")
    return identity


def apply_identity(stock_build_prop: bytes, identity: dict[str, str], error: Error) -> bytes:
    """Override the identity keys of a product build.prop in place and append the absent ones."""
    try:
        lines = stock_build_prop.decode("utf-8", errors="strict").splitlines()
    except UnicodeError as failure:
        raise error(f"stock {IDENTITY_PARTITION}/{IDENTITY_FILE} is not UTF-8") from failure
    output: list[str] = []
    overridden: set[str] = set()
    stock_patch: str | None = None
    for line in lines:
        assignment = _prop_assignment(line)
        if assignment is not None:
            key, value = assignment
            if key == SECURITY_PATCH_KEY:
                stock_patch = value
            if key in identity:
                output.append(f"{key}={identity[key]}")
                overridden.add(key)
                continue
        output.append(line)
    # Keystore rejects keys bound to a newer patch level, so the identity never
    # reports an older patch than the release it is applied to.
    if stock_patch is not None and identity[SECURITY_PATCH_KEY] < stock_patch:
        raise error(
            f"identity {SECURITY_PATCH_KEY} {identity[SECURITY_PATCH_KEY]} is older than"
            f" the release's {stock_patch}"
        )
    appended = [key for key in identity if key not in overridden]
    if appended:
        output.extend(
            [
                "####################################",
                f"# from {IDENTITY_SOURCE}",
                "####################################",
            ]
        )
        output.extend(f"{key}={identity[key]}" for key in appended)
    return ("\n".join(output) + "\n").encode("utf-8")


def _read_xattr_entry(image: bytes, pos: int, label: str, error: Error) -> tuple[str, bytes, int]:
    if pos + 4 > len(image):
        raise error(f"{label} has a truncated xattr header")
    name_len, name_idx, val_size = struct.unpack_from("<BBH", image, pos)
    end = pos + 4 + name_len + val_size
    if end > len(image):
        raise error(f"{label} has a truncated xattr body")
    prefix = XATTR_PREFIXES.get(name_idx)
    if prefix is None:
        raise error(f"{label} uses unsupported EROFS xattr prefix index {name_idx}")
    name = prefix + image[pos + 4 : pos + 4 + name_len].decode("utf-8", errors="strict")
    val = image[pos + 4 + name_len : end]
    return name, val, pos + ((4 + name_len + val_size + 3) & ~3)


def parse_erofs_inode(image: bytes, nid: int, label: str, error: Error) -> InodeMeta:
    sb = android_image.EROFS_SUPERBLOCK_OFFSET
    block_size = 1 << image[sb + 12]
    meta_blk, xattr_blk = struct.unpack_from("<II", image, sb + 40)
    pos = meta_blk * block_size + nid * android_image.EROFS_ISLOT_SIZE
    if pos + android_image.EROFS_COMPACT_INODE_SIZE > len(image):
        raise error(f"{label} inode {nid} lies beyond the image")
    fmt, xattr_icount, mode = struct.unpack_from("<HHH", image, pos)
    layout = (fmt >> 1) & 7
    if fmt & 1:
        if pos + android_image.EROFS_EXTENDED_INODE_SIZE > len(image):
            raise error(f"{label} extended inode {nid} lies beyond the image")
        size = struct.unpack_from("<Q", image, pos + 8)[0]
        first_block = struct.unpack_from("<I", image, pos + 16)[0]
        uid, gid = struct.unpack_from("<II", image, pos + 32)
        inode_size = android_image.EROFS_EXTENDED_INODE_SIZE
    else:
        size = struct.unpack_from("<I", image, pos + 8)[0]
        first_block = struct.unpack_from("<I", image, pos + 16)[0]
        uid, gid = struct.unpack_from("<HH", image, pos + 24)
        inode_size = android_image.EROFS_COMPACT_INODE_SIZE
    xattrs: dict[str, bytes] = {}
    xtotal = 12 + (xattr_icount - 1) * 4 if xattr_icount else 0
    if xattr_icount:
        xpos = pos + inode_size
        xend = xpos + xtotal
        if xend > len(image):
            raise error(f"{label} inode {nid} xattrs extend beyond the image")
        shared_count = image[xpos + 4]
        cur = xpos + 12
        if cur + shared_count * 4 > xend:
            raise error(f"{label} inode {nid} shared xattrs overflow ibody")
        for _ in range(shared_count):
            sid = struct.unpack_from("<I", image, cur)[0]
            cur += 4
            key, val, _ = _read_xattr_entry(image, xattr_blk * block_size + sid * 4, label, error)
            xattrs[key] = val
        while cur < xend:
            key, val, cur = _read_xattr_entry(image, cur, label, error)
            xattrs[key] = val
    return InodeMeta(
        mode=mode,
        uid=uid,
        gid=gid,
        size=size,
        layout=layout,
        first_block=first_block,
        tail_offset=pos + inode_size + xtotal,
        xattrs=xattrs,
    )


def walk_erofs_tree(image: bytes, label: str, error: Error) -> dict[str, InodeMeta]:
    """Walk all entries of an uncompressed-metadata EROFS image, keyed by relative path (`.` for root)."""
    sb = android_image.erofs_superblock(image[:2048], label, error)
    if sb.block_size_bits != EROFS_BLOCK_BITS:
        raise error(f"{label} has block_size_bits={sb.block_size_bits}, expected {EROFS_BLOCK_BITS}")
    root_nid = struct.unpack_from("<H", image, android_image.EROFS_SUPERBLOCK_OFFSET + 14)[0]
    nodes: dict[str, InodeMeta] = {}

    def visit(nid: int, rel: str) -> None:
        meta = parse_erofs_inode(image, nid, label, error)
        nodes[rel] = meta
        if stat.S_ISDIR(meta.mode):
            entries = android_image.erofs_directory(image, nid, label, error)
            for name in sorted(entries):
                if name in (".", ".."):
                    continue
                child_nid, _ = entries[name]
                child_rel = name if rel == "." else f"{rel}/{name}"
                visit(child_nid, child_rel)

    visit(root_nid, ".")
    return nodes


def read_uncompressed_erofs_file(image: bytes, meta: InodeMeta, label: str, error: Error) -> bytes:
    """Read an uncompressed regular file directly from EROFS bytes: plain blocks,
    and for FLAT_INLINE a last partial block stored right behind the inode."""
    if meta.layout not in (android_image.EROFS_LAYOUT_FLAT_PLAIN, android_image.EROFS_LAYOUT_FLAT_INLINE):
        raise error(f"{label} is not stored uncompressed (layout={meta.layout})")
    inline_tail = meta.size % EROFS_BLOCK_SIZE if meta.layout == android_image.EROFS_LAYOUT_FLAT_INLINE else 0
    block_bytes = meta.size - inline_tail
    start = meta.first_block * EROFS_BLOCK_SIZE
    payload = image[start : start + block_bytes] if block_bytes else b""
    payload += image[meta.tail_offset : meta.tail_offset + inline_tail]
    if len(payload) != meta.size:
        raise error(f"{label} extends beyond the EROFS image")
    return payload


def resolve_erofs_tool(explicit: Path | None, name: str, error: Error) -> Path:
    candidate = explicit if explicit is not None else (DEFAULT_EROFS_BIN / name)
    if not candidate.is_file() or not os.access(candidate, os.X_OK):
        raise error(
            f"missing executable {name} at {candidate} (pass --{name.replace('.', '-')} explicitly)"
        )
    help_out = subprocess.run(
        [str(candidate), "--help"],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        check=False,
    )
    combined = (help_out.stdout or "") + (help_out.stderr or "")
    if "zstd" not in combined:
        raise error(f"{candidate} was built without Zstandard support")
    return candidate.resolve()


def _pax_xattrs(xattrs: dict[str, bytes], label: str, error: Error) -> dict[str, str]:
    headers: dict[str, str] = {}
    for key, raw in sorted(xattrs.items()):
        try:
            headers[f"SCHILY.xattr.{key}"] = raw.decode("utf-8", errors="strict")
        except UnicodeError as failure:
            raise error(f"{label} has non-UTF-8 xattr {key}") from failure
    return headers


def repack_partition(
    *,
    partition_name: str,
    stock_bytes: bytes,
    injected_files: dict[str, bytes],
    rewritten_files: dict[str, Callable[[bytes], bytes]],
    zip_sha256: str,
    fsck_erofs: Path,
    mkfs_erofs: Path,
    compress_hints: Path,
    compressor: str,
    pcluster_size: str,
    error: Error,
) -> tuple[bytes, dict[str, bytes]]:
    """Unpack a stock EROFS partition, overlay Core GApps files and repack deterministically.

    Each `rewritten_files` entry maps an existing regular file to a function of
    its stock content; the result keeps the stock mode, owner and xattrs and is
    stored uncompressed so verification can read it. Returns the image and the
    rewritten payloads."""
    label = f"stock {partition_name} partition"
    stock_nodes = walk_erofs_tree(stock_bytes, label, error)
    sb_off = android_image.EROFS_SUPERBLOCK_OFFSET
    build_time = struct.unpack_from("<Q", stock_bytes, sb_off + 24)[0]
    stock_uuid = uuid.UUID(bytes=stock_bytes[sb_off + 48 : sb_off + 64])
    derived_uuid = uuid.uuid5(stock_uuid, f"kernarium-gapps:{partition_name}:{zip_sha256}")

    for rel in injected_files:
        if rel in stock_nodes:
            raise error(f"GApps file collides with existing {partition_name} entry: {rel}")
    for rel in rewritten_files:
        meta = stock_nodes.get(rel)
        if meta is None or not stat.S_ISREG(meta.mode):
            raise error(f"stock {partition_name} lacks regular file {rel} to rewrite")

    with tempfile.TemporaryDirectory(prefix=f".gapps-{partition_name}.") as scratch_raw:
        scratch = Path(scratch_raw)
        stock_img = scratch / f"{partition_name}-stock.erofs"
        stock_img.write_bytes(stock_bytes)
        extracted_root = scratch / "extracted"
        extracted_root.mkdir()
        unpack = subprocess.run(
            [str(fsck_erofs), f"--extract={extracted_root}", "--overwrite", str(stock_img)],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=180,
            check=False,
        )
        if unpack.returncode != 0:
            detail = (unpack.stderr.strip() or unpack.stdout.strip())
            raise error(f"fsck.erofs failed on {partition_name}: {detail}")

        # Build merged entry table: stock entries preserve exact mode/uid/gid/xattrs;
        # new parent directories and injected files carry root:root and system_file SELinux label.
        dir_entries: dict[str, tuple[int, int, int, dict[str, bytes]]] = {}
        reg_entries: dict[str, tuple[int, int, int, dict[str, bytes], Path | bytes]] = {}
        sym_entries: dict[str, tuple[int, int, int, dict[str, bytes], str]] = {}

        for rel, meta in stock_nodes.items():
            perms = stat.S_IMODE(meta.mode)
            if stat.S_ISDIR(meta.mode):
                dir_entries[rel] = (perms, meta.uid, meta.gid, meta.xattrs)
            elif stat.S_ISREG(meta.mode):
                host_file = extracted_root / rel
                if host_file.is_symlink() or not host_file.is_file():
                    raise error(f"extracted {partition_name} lacks regular file {rel}")
                if host_file.stat().st_size != meta.size:
                    raise error(f"extracted {partition_name}/{rel} size differs from inode")
                reg_entries[rel] = (perms, meta.uid, meta.gid, meta.xattrs, host_file)
            elif stat.S_ISLNK(meta.mode):
                host_link = extracted_root / rel
                if not host_link.is_symlink():
                    raise error(f"extracted {partition_name} lacks symlink {rel}")
                sym_entries[rel] = (perms, meta.uid, meta.gid, meta.xattrs, os.readlink(host_link))
            else:
                raise error(f"unsupported inode mode {oct(meta.mode)} at {partition_name}/{rel}")

        default_xattrs = {"security.selinux": SELINUX_SYSTEM_FILE}
        for rel, payload in sorted(injected_files.items()):
            parts = PurePosixPath(rel).parts
            for depth in range(1, len(parts)):
                parent = "/".join(parts[:depth])
                if parent in reg_entries or parent in sym_entries:
                    raise error(f"injected path parent {parent} is not a directory in {partition_name}")
                if parent not in dir_entries:
                    dir_entries[parent] = (0o755, 0, 0, default_xattrs)
            reg_entries[rel] = (0o644, 0, 0, default_xattrs, payload)

        rewritten: dict[str, bytes] = {}
        for rel, rewrite in sorted(rewritten_files.items()):
            perms, uid, gid, xattrs, source = reg_entries[rel]
            rewritten[rel] = rewrite(source.read_bytes())
            reg_entries[rel] = (perms, uid, gid, xattrs, rewritten[rel])

        hints = scratch / "compress-hints.txt"
        hint_lines = [compress_hints.read_text(encoding="utf-8").rstrip("\n")]
        plain = set(rewritten) | (set(injected_files) & {*ART_FILES, ART_INIT_PATH})
        hint_lines.extend(f"0 ^{re.escape(rel)}$" for rel in sorted(plain))
        hints.write_text("\n".join(hint_lines) + "\n", encoding="utf-8")

        all_paths = ["."] + sorted(
            (set(dir_entries) - {"."}) | set(reg_entries) | set(sym_entries)
        )
        tar_path = scratch / f"{partition_name}.tar"
        with tarfile.open(tar_path, "w", format=tarfile.PAX_FORMAT) as archive:
            for rel in all_paths:
                info = tarfile.TarInfo(rel)
                info.mtime = build_time
                info.uname = ""
                info.gname = ""
                if rel in dir_entries:
                    perms, uid, gid, xattrs = dir_entries[rel]
                    info.type = tarfile.DIRTYPE
                    info.mode = perms
                    info.uid = uid
                    info.gid = gid
                    info.pax_headers = _pax_xattrs(xattrs, f"{partition_name}/{rel}", error)
                    archive.addfile(info)
                elif rel in sym_entries:
                    perms, uid, gid, xattrs, target = sym_entries[rel]
                    info.type = tarfile.SYMTYPE
                    info.mode = perms
                    info.uid = uid
                    info.gid = gid
                    info.linkname = target
                    info.pax_headers = _pax_xattrs(xattrs, f"{partition_name}/{rel}", error)
                    archive.addfile(info)
                else:
                    perms, uid, gid, xattrs, source = reg_entries[rel]
                    info.type = tarfile.REGTYPE
                    info.mode = perms
                    info.uid = uid
                    info.gid = gid
                    info.pax_headers = _pax_xattrs(xattrs, f"{partition_name}/{rel}", error)
                    if isinstance(source, bytes):
                        info.size = len(source)
                        archive.addfile(info, io.BytesIO(source))
                    else:
                        info.size = source.stat().st_size
                        with source.open("rb") as handle:
                            archive.addfile(info, handle)

        out_img = scratch / f"{partition_name}-gapps.erofs"
        with tar_path.open("rb") as tar_in:
            pack = subprocess.run(
                [
                    str(mkfs_erofs),
                    "--quiet",
                    "-b",
                    str(EROFS_BLOCK_SIZE),
                    "-z",
                    compressor,
                    "-C",
                    pcluster_size,
                    "-T",
                    str(build_time),
                    "-U",
                    str(derived_uuid),
                    f"--compress-hints={hints}",
                    "--tar=f",
                    str(out_img),
                ],
                stdin=tar_in,
                capture_output=True,
                text=True,
                timeout=900,
                check=False,
            )
        if pack.returncode != 0:
            detail = pack.stderr.strip() or pack.stdout.strip()
            raise error(f"mkfs.erofs failed on {partition_name}: {detail}")
        return out_img.read_bytes(), rewritten


def copy_partition_slice(disk_path: Path, layout: dict, name: str, dest: Path, error: Error) -> tuple[str, int]:
    """Copy a single partition slice from `disk_path` and verify against `layout`."""
    entries = {
        item["name"]: item
        for item in layout["system_disk"]["partitions"]
        if isinstance(item, dict) and "name" in item
    }
    entry = entries.get(name)
    if entry is None:
        raise error(f"partition layout omits {name}")
    offset = entry["start_bytes"]
    image_bytes = entry["image_bytes"]
    expected_sha = entry["sha256"]
    digest = hashlib.sha256()
    with disk_path.open("rb") as src, dest.open("wb") as dst:
        src.seek(offset)
        remaining = image_bytes
        while remaining > 0:
            chunk = src.read(min(remaining, 4 << 20))
            if not chunk:
                raise error(f"short read copying {name} from {disk_path}")
            dst.write(chunk)
            digest.update(chunk)
            remaining -= len(chunk)
    actual_sha = digest.hexdigest()
    if actual_sha != expected_sha:
        raise error(f"stock {name} partition SHA-256 differs from partition layout")
    return actual_sha, image_bytes


def assemble_gapps_system_disk(
    *,
    release_dir: Path,
    pin: Pin,
    zip_path: Path,
    fsck_erofs: Path,
    mkfs_erofs: Path,
    out_disk: Path,
    out_layout: Path,
    emulator: Path,
    seven_zip: Path,
    repo: Path = REPO_ROOT,
    error: Error,
) -> dict:
    """Build the GApps `system.img`, `partition-layout.json` and manifest dictionary."""
    import gapps_art  # noqa: PLC0415

    android_root = repo / "android/lineage-24"
    compressor, pcluster_size = android_image.tracked_erofs_parameters(error)
    compress_hints = android_root / "overlay/config/erofs_compress_hints.txt"
    disk_policy = android_root / "support/image/disk-policy.json"
    disk_tool = android_root / "tools/ubd-disk.py"
    for req in (compress_hints, disk_policy, disk_tool):
        if req.is_symlink() or not req.is_file():
            raise error(f"missing tracked input file: {req}")

    manifest_path = magisk_image.real_path_below(release_dir, RELEASE_MANIFEST, error)
    release_manifest_bytes = magisk_image.read_file(
        manifest_path, magisk_image.MAX_MANIFEST, "the release manifest", error
    )
    release_manifest = contract_checks.parse_json_object(
        release_manifest_bytes, str(manifest_path), error
    )
    release_id = release_manifest.get("release_id")
    if not isinstance(release_id, str) or RELEASE_ID_RE.fullmatch(release_id) is None:
        raise error("the release manifest has no valid release_id")

    stock_disk = magisk_image.real_path_below(release_dir, SYSTEM_DISK, error)
    stock_layout_path = magisk_image.real_path_below(release_dir, PARTITION_LAYOUT, error)
    stock_layout = contract_checks.load_json_object(stock_layout_path, error)
    stock_disk_sha, stock_disk_size = sha256_file(stock_disk, error)
    if (
        stock_disk_size != stock_layout["system_disk"]["size_bytes"]
        or stock_disk_sha != stock_layout["system_disk"]["sha256"]
    ):
        raise error("stock system.img does not match stock partition-layout.json")

    core_payloads = extract_core_payloads(zip_path, pin, error)
    identity = read_identity(repo / IDENTITY_SOURCE, error)
    rewrites: dict[str, dict[str, Callable[[bytes], bytes]]] = {
        IDENTITY_PARTITION: {IDENTITY_FILE: lambda stock: apply_identity(stock, identity, error)},
    }

    with tempfile.TemporaryDirectory(prefix=".gapps-assemble.") as scratch_raw:
        scratch = Path(scratch_raw)
        images_dir = scratch / "images"
        images_dir.mkdir()

        unchanged_digests: dict[str, str] = {}
        for part_name in UNCHANGED_PARTITIONS:
            sha, _ = copy_partition_slice(
                stock_disk, stock_layout, part_name, images_dir / f"{part_name}.img", error
            )
            unchanged_digests[part_name] = sha

        repacked_records: dict[str, dict[str, object]] = {}
        for name in REPACKED_PARTITIONS:
            sha, _ = copy_partition_slice(stock_disk, stock_layout, name, scratch / f"{name}-stock.img", error)
            repacked_records[name] = {"stock_sha256": sha}

        def pack(name: str, files: dict[str, bytes], compression: str = compressor) -> dict[str, bytes]:
            image, rewritten = repack_partition(
                partition_name=name,
                stock_bytes=(scratch / f"{name}-stock.img").read_bytes(),
                injected_files=files,
                rewritten_files=rewrites.get(name, {}),
                zip_sha256=pin.zip_sha256,
                fsck_erofs=fsck_erofs,
                mkfs_erofs=mkfs_erofs,
                compress_hints=compress_hints,
                compressor=compression,
                pcluster_size=pcluster_size,
                error=error,
            )
            (images_dir / f"{name}.img").write_bytes(image)
            return rewritten

        def assemble(assembled_dir: Path) -> None:
            assembled_dir.mkdir()
            assembled = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    str(disk_tool),
                    "assemble",
                    "--policy",
                    str(disk_policy),
                    "--images-dir",
                    str(images_dir),
                    "--output-dir",
                    str(assembled_dir),
                ],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=120,
                check=False,
            )
            if assembled.returncode != 0:
                detail = assembled.stderr.strip() or assembled.stdout.strip()
                raise error(f"ubd-disk.py assemble failed: {detail}")

        # Run the release's own ART Service on a disposable image, then rebuild
        # product from stock so the shutdown trigger cannot reach the final disk.
        pack("system_ext", core_payloads["system_ext"])
        product = core_payloads["product"]
        pack("product", {**product, ART_COMPILE_PATH: gapps_art.SHUTDOWN}, "zstd,1")
        compiler = scratch / "compiler"
        compiler.mkdir()
        shutil.copyfile(manifest_path, compiler / RELEASE_MANIFEST)
        (compiler / "boot").mkdir()
        command_line = "boot/kernel-command-line.txt"
        shutil.copyfile(magisk_image.real_path_below(release_dir, command_line, error), compiler / command_line)
        assemble(compiler / "guest")
        product.update(gapps_art.precompile(compiler, scratch, emulator, seven_zip, ART_CACHE_NAMES, error))
        product[ART_INIT_PATH] = ART_INIT
        identity_build_prop = pack("product", product)[IDENTITY_FILE]
        assembled_dir = scratch / "assembled"
        assemble(assembled_dir)
        os.replace(assembled_dir / ARTIFACT_DISK_NAME, out_disk)
        os.replace(assembled_dir / ARTIFACT_LAYOUT_NAME, out_layout)

    new_layout_bytes = out_layout.read_bytes()
    new_layout = contract_checks.parse_json_object(new_layout_bytes, str(out_layout), error)
    new_parts = {p["name"]: p for p in new_layout["system_disk"]["partitions"]}
    for part_name in REPACKED_PARTITIONS:
        repacked_records[part_name]["sha256"] = new_parts[part_name]["sha256"]
        repacked_records[part_name]["size_bytes"] = new_parts[part_name]["size_bytes"]

    disk_sha, disk_size = sha256_file(out_disk, error)
    if (
        disk_sha != new_layout["system_disk"]["sha256"]
        or disk_size != new_layout["system_disk"]["size_bytes"]
    ):
        raise error("assembled GApps system.img disagrees with its partition-layout.json")

    generator: dict[str, str] = {}
    for rel in GENERATOR_INPUTS:
        gen_path = repo / rel
        if gen_path.is_symlink() or not gen_path.is_file():
            raise error(f"missing generator input: {gen_path}")
        generator[rel] = magisk_image.sha256_bytes(gen_path.read_bytes())

    injected_record: dict[str, dict[str, dict[str, object]]] = {}
    for part_name, files in sorted(core_payloads.items()):
        injected_record[part_name] = {
            rel: {
                "sha256": magisk_image.sha256_bytes(data),
                "size": len(data),
            }
            for rel, data in sorted(files.items())
        }

    return {
        "schema_version": ARTIFACT_SCHEMA,
        "release_id": release_id,
        "release_manifest_sha256": magisk_image.sha256_bytes(release_manifest_bytes),
        "stock_system_disk_sha256": stock_disk_sha,
        "gapps": {
            "name": GAPPS_NAME,
            "profile": GAPPS_PROFILE,
            "version": pin.version,
            "android_sdk": pin.android_sdk,
            "arch": pin.arch,
            "zip_sha256": pin.zip_sha256,
            "zip_size": pin.zip_size,
        },
        "system_disk": {
            "path": SYSTEM_DISK,
            "sha256": disk_sha,
            "size": disk_size,
        },
        "layout": {
            "path": PARTITION_LAYOUT,
            "sha256": magisk_image.sha256_bytes(new_layout_bytes),
            "size": len(new_layout_bytes),
        },
        "partitions": {
            "product": repacked_records["product"],
            "system_ext": repacked_records["system_ext"],
            "unchanged": unchanged_digests,
        },
        "injected_files": injected_record,
        "identity": {
            "device": identity["ro.product.device"],
            "fingerprint": identity["ro.build.fingerprint"],
            "build_prop": {
                "sha256": magisk_image.sha256_bytes(identity_build_prop),
                "size": len(identity_build_prop),
            },
        },
        "generator": generator,
    }


def _expect_keys(obj: object, keys: set[str], label: str, error: Error) -> dict:
    if not isinstance(obj, dict) or set(obj) != keys:
        raise error(f"{label} does not have exactly keys {sorted(keys)}")
    return obj


def _expect_hex64(value: object, label: str, error: Error) -> str:
    if not isinstance(value, str) or HEX64_RE.fullmatch(value) is None:
        raise error(f"{label} is not a 64-char lowercase hex SHA-256")
    return value


def _expect_size(value: object, label: str, error: Error) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise error(f"{label} is not a positive integer")
    return value


def validate_manifest(manifest: object, error: Error) -> dict:
    doc = _expect_keys(
        manifest,
        {
            "schema_version",
            "release_id",
            "release_manifest_sha256",
            "stock_system_disk_sha256",
            "gapps",
            "system_disk",
            "layout",
            "partitions",
            "injected_files",
            "identity",
            "generator",
        },
        "GApps manifest",
        error,
    )
    version = doc["schema_version"]
    if type(version) is not int or version not in (1, ARTIFACT_SCHEMA):
        raise error("unknown GApps manifest schema")
    if not isinstance(doc["release_id"], str) or RELEASE_ID_RE.fullmatch(doc["release_id"]) is None:
        raise error("GApps manifest release_id is malformed")
    _expect_hex64(doc["release_manifest_sha256"], "release_manifest_sha256", error)
    _expect_hex64(doc["stock_system_disk_sha256"], "stock_system_disk_sha256", error)

    gapps = _expect_keys(
        doc["gapps"],
        {"name", "profile", "version", "android_sdk", "arch", "zip_sha256", "zip_size"},
        "gapps",
        error,
    )
    if gapps["name"] != GAPPS_NAME or gapps["profile"] != GAPPS_PROFILE or gapps["arch"] != "arm64":
        raise error("gapps identity fields are invalid")
    if not isinstance(gapps["version"], str) or VERSION_RE.fullmatch(gapps["version"]) is None:
        raise error("gapps.version is malformed")
    _expect_size(gapps["android_sdk"], "gapps.android_sdk", error)
    _expect_hex64(gapps["zip_sha256"], "gapps.zip_sha256", error)
    _expect_size(gapps["zip_size"], "gapps.zip_size", error)

    sys_disk = _expect_keys(doc["system_disk"], {"path", "sha256", "size"}, "system_disk", error)
    if sys_disk["path"] != SYSTEM_DISK:
        raise error(f"system_disk.path is not {SYSTEM_DISK}")
    _expect_hex64(sys_disk["sha256"], "system_disk.sha256", error)
    _expect_size(sys_disk["size"], "system_disk.size", error)

    lay = _expect_keys(doc["layout"], {"path", "sha256", "size"}, "layout", error)
    if lay["path"] != PARTITION_LAYOUT:
        raise error(f"layout.path is not {PARTITION_LAYOUT}")
    _expect_hex64(lay["sha256"], "layout.sha256", error)
    _expect_size(lay["size"], "layout.size", error)

    parts = _expect_keys(
        doc["partitions"], {"product", "system_ext", "unchanged"}, "partitions", error
    )
    for part_name in REPACKED_PARTITIONS:
        rec = _expect_keys(
            parts[part_name],
            {"sha256", "size_bytes", "stock_sha256"},
            f"partitions.{part_name}",
            error,
        )
        _expect_hex64(rec["sha256"], f"partitions.{part_name}.sha256", error)
        _expect_hex64(rec["stock_sha256"], f"partitions.{part_name}.stock_sha256", error)
        _expect_size(rec["size_bytes"], f"partitions.{part_name}.size_bytes", error)
    unchanged = _expect_keys(
        parts["unchanged"], set(UNCHANGED_PARTITIONS), "partitions.unchanged", error
    )
    for part_name, digest in unchanged.items():
        _expect_hex64(digest, f"partitions.unchanged.{part_name}", error)

    injected = _expect_keys(
        doc["injected_files"], set(REPACKED_PARTITIONS), "injected_files", error
    )
    for part_name in REPACKED_PARTITIONS:
        expected_files = set(CORE_PARTITION_FILES[part_name])
        if version == ARTIFACT_SCHEMA and part_name == "product":
            expected_files.update((*ART_FILES, ART_INIT_PATH))
        part_files = _expect_keys(
            injected[part_name],
            expected_files,
            f"injected_files.{part_name}",
            error,
        )
        for rel, entry in part_files.items():
            f_rec = _expect_keys(entry, {"sha256", "size"}, f"injected_files.{part_name}.{rel}", error)
            _expect_hex64(f_rec["sha256"], f"injected_files.{part_name}.{rel}.sha256", error)
            _expect_size(f_rec["size"], f"injected_files.{part_name}.{rel}.size", error)

    ident = _expect_keys(doc["identity"], {"device", "fingerprint", "build_prop"}, "identity", error)
    for field in ("device", "fingerprint"):
        if not isinstance(ident[field], str) or not ident[field]:
            raise error(f"identity.{field} is not a non-empty string")
    build_prop = _expect_keys(ident["build_prop"], {"sha256", "size"}, "identity.build_prop", error)
    _expect_hex64(build_prop["sha256"], "identity.build_prop.sha256", error)
    _expect_size(build_prop["size"], "identity.build_prop.size", error)

    inputs = GENERATOR_INPUTS if version == ARTIFACT_SCHEMA else GENERATOR_INPUTS_V1
    gen = _expect_keys(doc["generator"], set(inputs), "generator", error)
    for key, digest in gen.items():
        _expect_hex64(digest, f"generator[{key}]", error)

    return doc


def generator_changes(manifest: dict, repo: Path) -> list[str]:
    recorded = manifest.get("generator", {})
    changed: list[str] = []
    for relative in GENERATOR_INPUTS:
        path = repo / relative
        try:
            current = (
                magisk_image.sha256_bytes(path.read_bytes())
                if path.is_file() and not path.is_symlink()
                else None
            )
        except OSError:
            current = None
        if recorded.get(relative) != current:
            changed.append(relative)
    return changed


def read_accepted(path: Path, error: Error) -> dict[str, str]:
    values = contract_checks.parse_assignments(path, error)
    expected = {name for name, _ in ACCEPTED_FIELDS}
    if set(values) != expected:
        raise error(f"{path} does not have exactly {sorted(expected)}")
    if values["LINEAGE24_ACCEPTED_GAPPS_SCHEMA"] not in ("1", str(ARTIFACT_SCHEMA)):
        raise error(f"{path} has an unknown GApps schema")
    if RELEASE_ID_RE.fullmatch(values["LINEAGE24_ACCEPTED_GAPPS_RELEASE_ID"]) is None:
        raise error(f"{path} has a malformed release ID")
    for key in (
        "LINEAGE24_ACCEPTED_GAPPS_MANIFEST_SHA256",
        "LINEAGE24_ACCEPTED_GAPPS_LAYOUT_SHA256",
        "LINEAGE24_ACCEPTED_GAPPS_SYSTEM_DISK_SHA256",
    ):
        if HEX64_RE.fullmatch(values[key]) is None:
            raise error(f"{path} has a malformed {key}")
    if values[ARCHIVES_KEY] not in ARCHIVE_STATES:
        raise error(f"{path} sets {ARCHIVES_KEY} outside {ARCHIVE_STATES}")
    return values


def render_accepted(manifest_bytes: bytes, manifest: dict, *, archives: str = "yes") -> str:
    if archives not in ARCHIVE_STATES:
        raise ValueError(f"archives must be in {ARCHIVE_STATES}")
    values = {
        "LINEAGE24_ACCEPTED_GAPPS_SCHEMA": str(manifest["schema_version"]),
        "LINEAGE24_ACCEPTED_GAPPS_RELEASE_ID": manifest["release_id"],
        "LINEAGE24_ACCEPTED_GAPPS_MANIFEST_SHA256": magisk_image.sha256_bytes(manifest_bytes),
        "LINEAGE24_ACCEPTED_GAPPS_LAYOUT_SHA256": manifest["layout"]["sha256"],
        "LINEAGE24_ACCEPTED_GAPPS_SYSTEM_DISK_SHA256": manifest["system_disk"]["sha256"],
        ARCHIVES_KEY: archives,
    }
    lines = [
        "# SPDX-License-Identifier: GPL-2.0-or-later",
        "# Accepted MindTheGapps companion system image of an Android release (android/lineage-24/tools/gapps-system.py).",
    ]
    for name, bare in ACCEPTED_FIELDS:
        val = values[name]
        lines.append(f"{name}={val}" if bare else f"{name}='{val}'")
    return "\n".join(lines) + "\n"


def _verify_art_file(rel: str, payload: bytes, error: Error) -> None:
    if rel == ART_INIT_PATH:
        if payload != ART_INIT:
            raise error("unexpected GApps ART init rule")
        return
    if rel.endswith(".vdex"):
        valid = payload.startswith(b"vdex")
    else:
        valid = (
            payload.startswith(b"\x7fELF\x02\x01")
            and payload[18:20] == b"\xb7\x00"  # EM_AARCH64
            and b"compiler-filter\x00verify\x00" in payload
            and b"compilation-reason\x00first-boot\x00" in payload
            and ART_CACHE_NAMES[rel].encode() in payload
        )
    if not valid:
        raise error(f"invalid GApps ART file: {rel}")


def _verify_disk_and_erofs(
    manifest: dict,
    disk_path: Path,
    layout_path: Path,
    error: Error,
) -> dict:
    """Verify the GPT disk, partition hashes and injected EROFS nodes in pure Python."""
    layout_bytes = magisk_image.read_file(
        layout_path, android_image.MAX_LAYOUT, "the GApps partition layout", error
    )
    if (
        len(layout_bytes) != manifest["layout"]["size"]
        or magisk_image.sha256_bytes(layout_bytes) != manifest["layout"]["sha256"]
    ):
        raise error("GApps partition-layout.json differs from manifest.layout")
    layout = contract_checks.parse_json_object(layout_bytes, str(layout_path), error)

    disk_sha, disk_size = sha256_file(disk_path, error)
    if (
        disk_size != manifest["system_disk"]["size"]
        or disk_sha != manifest["system_disk"]["sha256"]
    ):
        raise error("GApps system.img differs from manifest.system_disk")

    verified = subprocess.run(
        [
            sys.executable,
            "-B",
            str(DISK_TOOL_PATH),
            "verify",
            "--layout",
            str(layout_path),
            "--disk",
            str(disk_path),
            "--hash",
        ],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        check=False,
    )
    if verified.returncode != 0:
        detail = (verified.stderr.strip() or verified.stdout.strip()).splitlines()
        raise error(
            f"GApps system.img failed ubd-disk.py verify: {detail[-1] if detail else 'unknown error'}"
        )

    by_name = {p["name"]: p for p in layout["system_disk"]["partitions"]}
    for part_name, expected_sha in manifest["partitions"]["unchanged"].items():
        if by_name.get(part_name, {}).get("sha256") != expected_sha:
            raise error(f"unchanged partition {part_name} digest differs between layout and GApps manifest")

    with disk_path.open("rb") as disk_handle:
        for part_name in REPACKED_PARTITIONS:
            part_entry = by_name.get(part_name)
            rec = manifest["partitions"][part_name]
            if (
                part_entry is None
                or part_entry["sha256"] != rec["sha256"]
                or part_entry["size_bytes"] != rec["size_bytes"]
            ):
                raise error(f"repacked {part_name} entry in layout differs from GApps manifest")
            disk_handle.seek(part_entry["start_bytes"])
            part_bytes = disk_handle.read(part_entry["image_bytes"])
            if len(part_bytes) != part_entry["image_bytes"]:
                raise error(f"short read of {part_name} partition in {disk_path}")
            sb = android_image.erofs_superblock(part_bytes[:2048], f"GApps {part_name}", error)
            if not (sb.compression_algorithms & (1 << android_image.EROFS_ALGORITHM_ZSTD)):
                raise error(f"GApps {part_name} EROFS image does not enable Zstandard")
            nodes = walk_erofs_tree(part_bytes, f"GApps {part_name}", error)
            root_meta = nodes.get(".")
            if root_meta is None or root_meta.xattrs.get("security.selinux") != SELINUX_SYSTEM_FILE:
                raise error(f"GApps {part_name} root directory lacks system_file SELinux context")
            for rel, expected_file in manifest["injected_files"][part_name].items():
                meta = nodes.get(rel)
                if meta is None or not stat.S_ISREG(meta.mode):
                    raise error(f"GApps {part_name} image omits injected file: {rel}")
                if (
                    stat.S_IMODE(meta.mode) != 0o644
                    or meta.uid != 0
                    or meta.gid != 0
                    or meta.size != expected_file["size"]
                ):
                    raise error(f"GApps {part_name}/{rel} has unexpected mode/uid/gid/size")
                if meta.xattrs.get("security.selinux") != SELINUX_SYSTEM_FILE:
                    raise error(f"GApps {part_name}/{rel} lacks system_file SELinux context")
                if rel.endswith(".apex") or rel in ART_FILES or rel == ART_INIT_PATH:
                    payload = read_uncompressed_erofs_file(
                        part_bytes, meta, f"GApps {part_name}/{rel}", error
                    )
                    if magisk_image.sha256_bytes(payload) != expected_file["sha256"]:
                        raise error(f"GApps {part_name}/{rel} payload SHA-256 differs from manifest")
                    if rel in ART_FILES or rel == ART_INIT_PATH:
                        _verify_art_file(rel, payload, error)
            if part_name == "product" and ART_COMPILE_PATH in nodes:
                raise error("GApps product contains the temporary compilation rule")
            if part_name == "product" and manifest["schema_version"] == ARTIFACT_SCHEMA:
                expected = {"etc/gapps-oat", "etc/gapps-oat/arm64"}
                expected.update(path for path in ART_FILES if path.startswith("etc/gapps-oat/"))
                overlay = {path for path in nodes if path == "etc/gapps-oat" or path.startswith("etc/gapps-oat/")}
                if overlay != expected:
                    raise error("unexpected GApps ART overlay contents")
            if part_name == IDENTITY_PARTITION:
                _verify_identity(part_bytes, nodes, manifest["identity"], error)
    return layout


def _verify_identity(part_bytes: bytes, nodes: dict[str, InodeMeta], identity: dict, error: Error) -> None:
    label = f"GApps {IDENTITY_PARTITION}/{IDENTITY_FILE}"
    meta = nodes.get(IDENTITY_FILE)
    if meta is None or not stat.S_ISREG(meta.mode):
        raise error(f"{label} is missing")
    if meta.uid != 0 or meta.gid != 0 or meta.xattrs.get("security.selinux") != SELINUX_SYSTEM_FILE:
        raise error(f"{label} lacks root ownership or the system_file SELinux context")
    payload = read_uncompressed_erofs_file(part_bytes, meta, label, error)
    if (
        len(payload) != identity["build_prop"]["size"]
        or magisk_image.sha256_bytes(payload) != identity["build_prop"]["sha256"]
    ):
        raise error(f"{label} differs from manifest.identity.build_prop")
    expected = {
        "ro.product.device": identity["device"],
        "ro.build.fingerprint": identity["fingerprint"],
    }
    found: dict[str, str] = {}
    for line in payload.decode("utf-8", errors="replace").splitlines():
        assignment = _prop_assignment(line)
        if assignment is not None and assignment[0] in expected:
            found[assignment[0]] = assignment[1]
    if found != expected:
        raise error(f"{label} does not carry the manifest's device identity")


def _check_pin_and_accepted(
    manifest_bytes: bytes,
    manifest: dict,
    *,
    pin: Pin | None,
    accepted: dict[str, str] | None,
    error: Error,
) -> None:
    if pin is not None:
        gapps = manifest["gapps"]
        if (
            gapps["version"],
            gapps["android_sdk"],
            gapps["arch"],
            gapps["zip_sha256"],
            gapps["zip_size"],
        ) != (pin.version, pin.android_sdk, pin.arch, pin.zip_sha256, pin.zip_size):
            raise error("GApps manifest does not match metadata/gapps.env")
    if accepted is not None:
        if str(manifest["schema_version"]) != accepted["LINEAGE24_ACCEPTED_GAPPS_SCHEMA"]:
            raise error("GApps artifact schema differs from accepted-gapps.env")
        if manifest["release_id"] != accepted["LINEAGE24_ACCEPTED_GAPPS_RELEASE_ID"]:
            raise error("GApps artifact is for another release than accepted-gapps.env")
        if (
            magisk_image.sha256_bytes(manifest_bytes)
            != accepted["LINEAGE24_ACCEPTED_GAPPS_MANIFEST_SHA256"]
        ):
            raise error("GApps manifest digest differs from accepted-gapps.env")
        if manifest["layout"]["sha256"] != accepted["LINEAGE24_ACCEPTED_GAPPS_LAYOUT_SHA256"]:
            raise error("GApps partition layout digest differs from accepted-gapps.env")
        if (
            manifest["system_disk"]["sha256"]
            != accepted["LINEAGE24_ACCEPTED_GAPPS_SYSTEM_DISK_SHA256"]
        ):
            raise error("GApps system disk digest differs from accepted-gapps.env")


def check_gapps_directory(
    gapps_dir: Path,
    error: Error,
    *,
    pin: Pin | None = None,
    accepted: dict[str, str] | None = None,
) -> tuple[bytes, dict]:
    """Verify a standalone `gapps` artifact directory (`manifest.json`, `partition-layout.json`, `system.img`)."""
    magisk_image.real_directory(gapps_dir, "the GApps artifact directory", error)
    expected_names = {MANIFEST_NAME, ARTIFACT_LAYOUT_NAME, ARTIFACT_DISK_NAME}
    try:
        held = set(os.listdir(gapps_dir))
    except OSError as failure:
        raise error(f"cannot read GApps directory {gapps_dir}: {failure}") from failure
    if held - expected_names:
        raise error(f"GApps directory holds undeclared files: {sorted(held - expected_names)}")
    missing = sorted(expected_names - held)
    if missing:
        raise error(f"GApps directory is partial; missing: {missing}")

    manifest_file = gapps_dir / MANIFEST_NAME
    manifest_bytes = magisk_image.read_file(
        manifest_file, magisk_image.MAX_MANIFEST, "the GApps manifest", error
    )
    manifest = validate_manifest(
        contract_checks.parse_json_object(manifest_bytes, str(manifest_file), error),
        error,
    )
    _check_pin_and_accepted(manifest_bytes, manifest, pin=pin, accepted=accepted, error=error)
    _verify_disk_and_erofs(
        manifest,
        gapps_dir / ARTIFACT_DISK_NAME,
        gapps_dir / ARTIFACT_LAYOUT_NAME,
        error,
    )
    return manifest_bytes, manifest


def verify_against_release(
    gapps_dir: Path,
    release_root: Path,
    error: Error,
    *,
    pin: Pin | None = None,
    accepted: dict[str, str] | None = None,
) -> dict:
    """Verify standalone `gapps_dir` against the stock release at `release_root`."""
    release_manifest_path = magisk_image.real_path_below(release_root, RELEASE_MANIFEST, error)
    release_manifest_bytes = magisk_image.read_file(
        release_manifest_path, magisk_image.MAX_MANIFEST, "the release manifest", error
    )
    release_manifest = contract_checks.parse_json_object(
        release_manifest_bytes, str(release_manifest_path), error
    )
    stock_layout = contract_checks.load_json_object(
        magisk_image.real_path_below(release_root, PARTITION_LAYOUT, error), error
    )
    stock_disk_sha, stock_disk_size = sha256_file(
        magisk_image.real_path_below(release_root, SYSTEM_DISK, error), error
    )
    if (
        stock_disk_sha != stock_layout["system_disk"]["sha256"]
        or stock_disk_size != stock_layout["system_disk"]["size_bytes"]
    ):
        raise error("stock release system.img disagrees with its partition-layout.json")

    _, manifest = check_gapps_directory(gapps_dir, error, pin=pin, accepted=accepted)
    if manifest["release_id"] != release_manifest.get("release_id"):
        raise error("the GApps manifest names another release_id than the stock release")
    if manifest["release_manifest_sha256"] != magisk_image.sha256_bytes(release_manifest_bytes):
        raise error("the GApps manifest was not built from this stock release manifest")
    if manifest["stock_system_disk_sha256"] != stock_disk_sha:
        raise error("the GApps manifest stock_system_disk_sha256 differs from the stock release")

    stock_parts = {p["name"]: p["sha256"] for p in stock_layout["system_disk"]["partitions"]}
    for part_name, digest in manifest["partitions"]["unchanged"].items():
        if stock_parts.get(part_name) != digest:
            raise error(f"GApps unchanged partition {part_name} differs from stock release")
    for part_name in REPACKED_PARTITIONS:
        if stock_parts.get(part_name) != manifest["partitions"][part_name]["stock_sha256"]:
            raise error(f"GApps {part_name}.stock_sha256 differs from stock release")
    return manifest


def verify_staged_system(
    staged_root: Path,
    error: Error,
    *,
    pin: Pin | None = None,
    accepted: dict[str, str] | None = None,
    stock_release: Path | None = None,
) -> dict:
    """Verify a staged or packaged system directory carrying `gapps/manifest.json`."""
    gapps_dir = staged_root / GAPPS_DIRECTORY
    magisk_image.real_directory(gapps_dir, "the staged GApps directory", error)
    try:
        held = set(os.listdir(gapps_dir))
    except OSError as failure:
        raise error(f"cannot read staged GApps directory {gapps_dir}: {failure}") from failure
    if held != {MANIFEST_NAME}:
        raise error(
            f"staged gapps/ directory must hold only {MANIFEST_NAME}, found {sorted(held)}"
        )
    manifest_file = gapps_dir / MANIFEST_NAME
    manifest_bytes = magisk_image.read_file(
        manifest_file, magisk_image.MAX_MANIFEST, "the staged GApps manifest", error
    )
    manifest = validate_manifest(
        contract_checks.parse_json_object(manifest_bytes, str(manifest_file), error),
        error,
    )
    _check_pin_and_accepted(manifest_bytes, manifest, pin=pin, accepted=accepted, error=error)

    release_manifest_path = magisk_image.real_path_below(staged_root, RELEASE_MANIFEST, error)
    release_manifest_bytes = magisk_image.read_file(
        release_manifest_path, magisk_image.MAX_MANIFEST, "the staged release manifest", error
    )
    release_manifest = contract_checks.parse_json_object(
        release_manifest_bytes, str(release_manifest_path), error
    )
    if manifest["release_id"] != release_manifest.get("release_id"):
        raise error("staged GApps manifest names another release_id than release-manifest.json")
    allowed = {magisk_image.sha256_bytes(release_manifest_bytes)}
    proof_staging = release_manifest.get("proof_staging")
    if isinstance(proof_staging, dict) and isinstance(proof_staging.get("original_manifest_sha256"), str):
        allowed.add(proof_staging["original_manifest_sha256"])
    if manifest["release_manifest_sha256"] not in allowed:
        raise error("staged GApps manifest does not match staged release-manifest.json")

    _verify_disk_and_erofs(
        manifest,
        magisk_image.real_path_below(staged_root, SYSTEM_DISK, error),
        magisk_image.real_path_below(staged_root, PARTITION_LAYOUT, error),
        error,
    )

    if stock_release is not None:
        stock_layout = contract_checks.load_json_object(
            magisk_image.real_path_below(stock_release, PARTITION_LAYOUT, error), error
        )
        if manifest["stock_system_disk_sha256"] != stock_layout["system_disk"]["sha256"]:
            raise error("staged GApps stock_system_disk_sha256 differs from installed stock release")
        stock_parts = {p["name"]: p["sha256"] for p in stock_layout["system_disk"]["partitions"]}
        for part_name, digest in manifest["partitions"]["unchanged"].items():
            if stock_parts.get(part_name) != digest:
                raise error(f"staged GApps unchanged partition {part_name} differs from stock release")
    return manifest
