# SPDX-License-Identifier: GPL-2.0-or-later
"""The KernelSU init_boot and module bundle of an Android release.

An Android release can have a companion `ksu/` artifact directory built from
its stock `init_boot` partition and the four pinned inputs declared in
`metadata/kernelsu.env`: the signed KernelSU manager APK, the `meta-overlayfs`
metamodule archive, the `ReSuSFS` module archive and the `ksu_susfs` arm64
utility. Everything here uses the Python standard library so both synthesis and
verification run identically on macOS and Linux.
"""

from __future__ import annotations

__import__("sys").dont_write_bytecode = True

import gzip
import hashlib
import io
import json
import os
import re
import stat
import struct
import sys
import tarfile
import zipfile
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
PIN_PATH = ANDROID_ROOT / "metadata/kernelsu.env"
ACCEPTED_DESCRIPTOR = "android/lineage-24/metadata/accepted-ksu.env"
INSTALLED_KSU = ".build/android/ksu"

ARTIFACT_SCHEMA = 2
KSU_DIRECTORY = "ksu"
MANIFEST_NAME = "manifest.json"
MANIFEST_PATH = f"{KSU_DIRECTORY}/{MANIFEST_NAME}"
PATCHED_NAME = "init_boot-ksu.img"
PATCHED_PATH = f"{KSU_DIRECTORY}/{PATCHED_NAME}"
RELEASE_MANIFEST = "release-manifest.json"
SYSTEM_DISK = "guest/system.img"
PARTITION_LAYOUT = "guest/partition-layout.json"

KERNELSU_NAME = "KernelSU"
META_OVERLAYFS_NAME = "meta-overlayfs"
RESUSFS_NAME = "ReSuSFS"
KSU_SUSFS_NAME = "ksu_susfs"

KSUD_MEMBER = "lib/arm64-v8a/libksud.so"
LIBADBROOT_MEMBER = "lib/arm64-v8a/libadbroot.so"

GENERATOR_INPUTS = (
    "android/lineage-24/metadata/kernelsu.env",
    "android/lineage-24/tools/ksu_image.py",
    "android/lineage-24/tools/ksu-boot.py",
)

ACCEPTED_FIELDS = (
    ("LINEAGE24_ACCEPTED_KSU_SCHEMA", True),
    ("LINEAGE24_ACCEPTED_KSU_RELEASE_ID", False),
    ("LINEAGE24_ACCEPTED_KSU_MANIFEST_SHA256", False),
    ("LINEAGE24_ACCEPTED_KSU_BOOT_IMAGE_SHA256", False),
    ("LINEAGE24_ACCEPTED_KSU_ARCHIVES", False),
)
ARCHIVES_KEY = "LINEAGE24_ACCEPTED_KSU_ARCHIVES"
ARCHIVE_STATES = ("no", "yes")

VERSION_RE = re.compile(r"^v[0-9]+\.[0-9]+(\.[0-9]+)?$")
PACKAGE_NAME_RE = re.compile(r"[A-Za-z][A-Za-z0-9_]*(?:\.[A-Za-z][A-Za-z0-9_]*)+")
HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
RELEASE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")

GZIP_MAGIC = b"\x1f\x8b"
SEED_DIR = "ksu_seed"
BOOTSTRAP_ENTRY = f"{SEED_DIR}/bootstrap.sh"
SEED_TAR_ENTRY = f"{SEED_DIR}/seed.tar"

ADDED_DIRECTORIES = {
    SEED_DIR: stat.S_IFDIR | 0o700,
}
ADDED_FILES = {
    BOOTSTRAP_ENTRY: stat.S_IFREG | 0o700,
    SEED_TAR_ENTRY: stat.S_IFREG | 0o600,
}

MAX_ARCHIVE_FILE = 128 * 1024 * 1024


def apk_filename(version: str) -> str:
    return f"KernelSU-{version}.apk"


def meta_overlayfs_filename(version: str) -> str:
    return f"meta-overlayfs-{version}.zip"


def resusfs_filename(version: str) -> str:
    return f"ReSuSFS-{version}.zip"


def ksu_susfs_filename(version: str) -> str:
    return f"ksu_susfs-{version}-arm64"


@dataclass(frozen=True)
class Pin:
    kernelsu_version: str
    kernelsu_version_code: int
    kernelsu_package_name: str
    kernelsu_certificate_sha256: str
    kernelsu_certificate_size: int
    kernelsu_apk_sha256: str
    kernelsu_apk_size: int
    meta_overlayfs_version: str
    meta_overlayfs_version_code: int
    meta_overlayfs_zip_sha256: str
    meta_overlayfs_zip_size: int
    resusfs_version: str
    resusfs_version_code: int
    resusfs_zip_sha256: str
    resusfs_zip_size: int
    ksu_susfs_version: str
    ksu_susfs_bin_sha256: str
    ksu_susfs_bin_size: int


PIN_KEYS = {
    "LINEAGE24_KERNELSU_SCHEMA",
    "LINEAGE24_KERNELSU_NAME",
    "LINEAGE24_KERNELSU_VERSION",
    "LINEAGE24_KERNELSU_VERSION_CODE",
    "LINEAGE24_KERNELSU_PACKAGE_NAME",
    "LINEAGE24_KERNELSU_CERTIFICATE_SHA256",
    "LINEAGE24_KERNELSU_CERTIFICATE_SIZE",
    "LINEAGE24_KERNELSU_APK_SHA256",
    "LINEAGE24_KERNELSU_APK_SIZE",
    "LINEAGE24_META_OVERLAYFS_NAME",
    "LINEAGE24_META_OVERLAYFS_VERSION",
    "LINEAGE24_META_OVERLAYFS_VERSION_CODE",
    "LINEAGE24_META_OVERLAYFS_ZIP_SHA256",
    "LINEAGE24_META_OVERLAYFS_ZIP_SIZE",
    "LINEAGE24_RESUSFS_NAME",
    "LINEAGE24_RESUSFS_VERSION",
    "LINEAGE24_RESUSFS_VERSION_CODE",
    "LINEAGE24_RESUSFS_ZIP_SHA256",
    "LINEAGE24_RESUSFS_ZIP_SIZE",
    "LINEAGE24_KSU_SUSFS_NAME",
    "LINEAGE24_KSU_SUSFS_VERSION",
    "LINEAGE24_KSU_SUSFS_BIN_SHA256",
    "LINEAGE24_KSU_SUSFS_BIN_SIZE",
}


def _positive_int(raw: str, label: str, error: Error) -> int:
    try:
        value = int(raw)
    except ValueError as failure:
        raise error(f"{label} is not an integer: {raw}") from failure
    if value < 1:
        raise error(f"{label} must be positive")
    return value


def _check_package_name(value: object, error: Error) -> None:
    # The driver's sizeof(KSU_PACKAGE_NAME), including the NUL, must be below 256.
    if not isinstance(value, str) or len(value) > 254 or PACKAGE_NAME_RE.fullmatch(value) is None:
        raise error("the KernelSU manager package name is malformed")
    if value == "com.topjohnwu.magisk":
        raise error("the KernelSU manager package name conflicts with Magisk")


def read_pin(path: Path, error: Error) -> Pin:
    values = contract_checks.parse_assignments(path, error)
    if set(values) != PIN_KEYS:
        raise error("the KernelSU pin does not have exactly its expected fields")
    if values["LINEAGE24_KERNELSU_SCHEMA"] != "2":
        raise error("the KernelSU pin is not schema 2")
    _check_package_name(values["LINEAGE24_KERNELSU_PACKAGE_NAME"], error)
    certificate_size = _positive_int(values["LINEAGE24_KERNELSU_CERTIFICATE_SIZE"], "KernelSU certificate size", error)
    if certificate_size > 1024:
        raise error("the KernelSU manager certificate exceeds the driver's 1024-byte limit")
    for key, expected in (
        ("LINEAGE24_KERNELSU_NAME", KERNELSU_NAME),
        ("LINEAGE24_META_OVERLAYFS_NAME", META_OVERLAYFS_NAME),
        ("LINEAGE24_RESUSFS_NAME", RESUSFS_NAME),
        ("LINEAGE24_KSU_SUSFS_NAME", KSU_SUSFS_NAME),
    ):
        if values[key] != expected:
            raise error(f"{key} is not {expected}")
    for key in (
        "LINEAGE24_KERNELSU_VERSION",
        "LINEAGE24_META_OVERLAYFS_VERSION",
        "LINEAGE24_RESUSFS_VERSION",
        "LINEAGE24_KSU_SUSFS_VERSION",
    ):
        if VERSION_RE.fullmatch(values[key]) is None:
            raise error(f"{key} has a malformed version: {values[key]}")
    for key in (
        "LINEAGE24_KERNELSU_CERTIFICATE_SHA256",
        "LINEAGE24_KERNELSU_APK_SHA256",
        "LINEAGE24_META_OVERLAYFS_ZIP_SHA256",
        "LINEAGE24_RESUSFS_ZIP_SHA256",
        "LINEAGE24_KSU_SUSFS_BIN_SHA256",
    ):
        if HEX64_RE.fullmatch(values[key]) is None:
            raise error(f"{key} is not a SHA-256 digest")
    return Pin(
        kernelsu_version=values["LINEAGE24_KERNELSU_VERSION"],
        kernelsu_version_code=_positive_int(values["LINEAGE24_KERNELSU_VERSION_CODE"], "KernelSU version code", error),
        kernelsu_package_name=values["LINEAGE24_KERNELSU_PACKAGE_NAME"],
        kernelsu_certificate_sha256=values["LINEAGE24_KERNELSU_CERTIFICATE_SHA256"],
        kernelsu_certificate_size=certificate_size,
        kernelsu_apk_sha256=values["LINEAGE24_KERNELSU_APK_SHA256"],
        kernelsu_apk_size=_positive_int(values["LINEAGE24_KERNELSU_APK_SIZE"], "KernelSU APK size", error),
        meta_overlayfs_version=values["LINEAGE24_META_OVERLAYFS_VERSION"],
        meta_overlayfs_version_code=_positive_int(
            values["LINEAGE24_META_OVERLAYFS_VERSION_CODE"], "meta-overlayfs version code", error
        ),
        meta_overlayfs_zip_sha256=values["LINEAGE24_META_OVERLAYFS_ZIP_SHA256"],
        meta_overlayfs_zip_size=_positive_int(
            values["LINEAGE24_META_OVERLAYFS_ZIP_SIZE"], "meta-overlayfs zip size", error
        ),
        resusfs_version=values["LINEAGE24_RESUSFS_VERSION"],
        resusfs_version_code=_positive_int(values["LINEAGE24_RESUSFS_VERSION_CODE"], "ReSuSFS version code", error),
        resusfs_zip_sha256=values["LINEAGE24_RESUSFS_ZIP_SHA256"],
        resusfs_zip_size=_positive_int(values["LINEAGE24_RESUSFS_ZIP_SIZE"], "ReSuSFS zip size", error),
        ksu_susfs_version=values["LINEAGE24_KSU_SUSFS_VERSION"],
        ksu_susfs_bin_sha256=values["LINEAGE24_KSU_SUSFS_BIN_SHA256"],
        ksu_susfs_bin_size=_positive_int(values["LINEAGE24_KSU_SUSFS_BIN_SIZE"], "ksu_susfs binary size", error),
    )


@dataclass(frozen=True)
class PinnedPayloads:
    apk: bytes
    meta_overlayfs: bytes
    resusfs: bytes
    ksu_susfs: bytes


def _read_pinned_blob(path: Path, expected_size: int, expected_sha256: str, label: str, error: Error) -> bytes:
    data = magisk_image.read_file(path, expected_size, label, error)
    if len(data) != expected_size or magisk_image.sha256_bytes(data) != expected_sha256:
        raise error(f"{label} does not match metadata/kernelsu.env by size or SHA-256: {path}")
    return data


def find_input_file(directory: Path, expected_size: int, expected_sha256: str, label: str, error: Error) -> bytes:
    """Locate one pinned input in `directory` by matching its pinned size and SHA-256."""
    magisk_image.real_directory(directory, "the KernelSU input directory", error)
    for name in sorted(os.listdir(directory)):
        candidate = directory / name
        mode = magisk_image._mode(candidate, label, error)
        if mode is None or stat.S_ISLNK(mode) or not stat.S_ISREG(mode):
            continue
        try:
            if os.lstat(candidate).st_size != expected_size:
                continue
        except OSError:
            continue
        data = magisk_image.read_file(candidate, expected_size, label, error)
        if len(data) == expected_size and magisk_image.sha256_bytes(data) == expected_sha256:
            return data
    raise error(
        f"cannot find pinned {label} (size {expected_size}, sha256 {expected_sha256[:12]}...) in {directory}"
    )


def read_pinned_inputs(directory: Path, pin: Pin, error: Error) -> PinnedPayloads:
    return PinnedPayloads(
        apk=find_input_file(directory, pin.kernelsu_apk_size, pin.kernelsu_apk_sha256, "KernelSU APK", error),
        meta_overlayfs=find_input_file(
            directory, pin.meta_overlayfs_zip_size, pin.meta_overlayfs_zip_sha256, "meta-overlayfs archive", error
        ),
        resusfs=find_input_file(directory, pin.resusfs_zip_size, pin.resusfs_zip_sha256, "ReSuSFS archive", error),
        ksu_susfs=find_input_file(
            directory, pin.ksu_susfs_bin_size, pin.ksu_susfs_bin_sha256, "ksu_susfs arm64 binary", error
        ),
    )


BOOTSTRAP_SCRIPT = """#!/system/bin/sh
# Early post-fs-data preparation for KernelSU environment isolation and initial seeding.
set -u

PATH="/system/bin:${PATH:-}"
LEGACY_ENV_ROOT="/data/adb/env.ksu"
ENV_IMG="/data/adb/env.ksu.img"
ENV_IMG_SIZE="8192M"
ENV_IMG_INODE_BYTES="65536"
ENV_MOUNT="/dev/.ksu_env"
SEED_TAR="/dev/.ksu_seed.tar"
UNPACK_DIR="/dev/.ksu_unpack"
LEDGER="$ENV_MOUNT/.seeded_builtins"
SUBDIRS="modules modules_update post-fs-data.d service.d"

log() { echo "ksu-bootstrap: $*"; }

# Back KernelSU's isolated /data/adb subdirectories with a dedicated loop-mounted ext4
# image: Zygisk unmounters take the mount source of /data/adb/modules as the module
# backing device and unmount every mount that shares it, so binding them from /data
# would also unmount /data and leave denylisted app namespaces without /data/user.

detach_loops() {
    img="$1"
    for dev in $(losetup -j "$img" 2>/dev/null | cut -d: -f1); do
        losetup -d "$dev" 2>/dev/null || true
    done
}

cleanup() {
    if mountpoint -q "$ENV_MOUNT" 2>/dev/null; then
        umount "$ENV_MOUNT" 2>/dev/null || umount -l "$ENV_MOUNT" 2>/dev/null || true
    fi
    mountpoint -q "$ENV_MOUNT" 2>/dev/null || rm -rf "$ENV_MOUNT"
    rm -rf "$UNPACK_DIR" "$SEED_TAR" "/dev/.ksu_bootstrap.sh"
}
trap cleanup EXIT

mount_env_image() {
    img="$1"
    target="$2"
    if mountpoint -q "$target" 2>/dev/null; then
        umount "$target" 2>/dev/null || umount -l "$target" 2>/dev/null || return 1
    fi
    rm -rf "$target" && mkdir -p "$target" && chmod 0700 "$target" || return 1
    chcon u:object_r:ksu_file:s0 "$img" 2>/dev/null || true
    mount -t ext4 -o loop,rw,noatime,discard "$img" "$target" 2>/dev/null ||
    mount -t ext4 -o loop,rw,noatime "$img" "$target" || return 1
    mount --make-private "$target" 2>/dev/null || true
    chmod 0755 "$target"
    chcon u:object_r:adb_data_file:s0 "$target" 2>/dev/null || true
    rm -rf "$target/lost+found"
    return 0
}

meta_overlayfs_binary() {
    for candidate in "$LEGACY_ENV_ROOT/modules/meta-overlayfs/meta-overlayfs" "$UNPACK_DIR/.meta/meta-overlayfs"; do
        if [ -x "$candidate" ]; then
            echo "$candidate"
            return 0
        fi
    done
    [ -f "$UNPACK_DIR/meta-overlayfs.zip" ] || return 1
    rm -rf "$UNPACK_DIR/.meta"
    mkdir -p "$UNPACK_DIR/.meta" || return 1
    unzip -oq "$UNPACK_DIR/meta-overlayfs.zip" -d "$UNPACK_DIR/.meta" || return 1
    if [ -f "$UNPACK_DIR/.meta/meta-overlayfs-aarch64" ]; then
        mv -f "$UNPACK_DIR/.meta/meta-overlayfs-aarch64" "$UNPACK_DIR/.meta/meta-overlayfs"
    fi
    chmod 0755 "$UNPACK_DIR/.meta/meta-overlayfs" 2>/dev/null || true
    [ -x "$UNPACK_DIR/.meta/meta-overlayfs" ] || return 1
    echo "$UNPACK_DIR/.meta/meta-overlayfs"
}

copy_sparse_image() {
    src="$1"
    dst="$2"
    bin=$(meta_overlayfs_binary) || return 1
    "$bin" xcp "$src" "$dst" >/dev/null 2>&1 || return 1
    chmod 0600 "$dst" 2>/dev/null || true
    chcon u:object_r:ksu_file:s0 "$dst" 2>/dev/null || true
    return 0
}

create_env_image() {
    tmp_img="$ENV_IMG.tmp"
    rm -f "$tmp_img"
    truncate -s "$ENV_IMG_SIZE" "$tmp_img" &&
    mke2fs -t ext4 -b 4096 -m 0 -i "$ENV_IMG_INODE_BYTES" -O ^has_journal -F "$tmp_img" >/dev/null 2>&1 || {
        log "cannot format $tmp_img"
        rm -f "$tmp_img"
        return 1
    }
    chmod 0600 "$tmp_img"
    chcon u:object_r:ksu_file:s0 "$tmp_img" 2>/dev/null || true

    if [ -d "$LEGACY_ENV_ROOT" ] && ! mountpoint -q "$LEGACY_ENV_ROOT" 2>/dev/null; then
        if ! mount_env_image "$tmp_img" "$ENV_MOUNT"; then
            log "cannot mount $tmp_img to migrate $LEGACY_ENV_ROOT"
            rm -f "$tmp_img"
            return 1
        fi
        legacy_meta_dir="$LEGACY_ENV_ROOT/modules/meta-overlayfs"
        held_meta_img="$LEGACY_ENV_ROOT/.migrating_modules.img"
        if [ -f "$held_meta_img" ] && [ ! -f "$legacy_meta_dir/modules.img" ]; then
            mkdir -p "$legacy_meta_dir"
            mv -f "$held_meta_img" "$legacy_meta_dir/modules.img"
        fi
        if [ -f "$legacy_meta_dir/modules.img" ]; then
            if ! mv -f "$legacy_meta_dir/modules.img" "$held_meta_img"; then
                log "cannot hold $legacy_meta_dir/modules.img"
                umount "$ENV_MOUNT" 2>/dev/null || umount -l "$ENV_MOUNT" 2>/dev/null || true
                rm -f "$tmp_img"
                return 1
            fi
        fi
        copy_ok=1
        for item in "$LEGACY_ENV_ROOT"/* "$LEGACY_ENV_ROOT"/.*; do
            base="${item##*/}"
            case "$base" in
                .|..|.migrating_modules.img) continue ;;
            esac
            [ -e "$item" ] || [ -L "$item" ] || continue
            cp -a "$item" "$ENV_MOUNT/" || {
                copy_ok=0
                break
            }
        done
        if [ "$copy_ok" -eq 1 ] && [ -f "$held_meta_img" ]; then
            dst_meta_img="$ENV_MOUNT/modules/meta-overlayfs/modules.img"
            mkdir -p "$ENV_MOUNT/modules/meta-overlayfs"
            if ! copy_sparse_image "$held_meta_img" "$dst_meta_img"; then
                if [ "$(stat -c %s "$held_meta_img" 2>/dev/null || echo 0)" -gt 67108864 ]; then
                    log "no sparse copy helper for $held_meta_img"
                    copy_ok=0
                else
                    cp -a "$held_meta_img" "$dst_meta_img" || copy_ok=0
                fi
            fi
        fi
        if [ -f "$held_meta_img" ]; then
            mv -f "$held_meta_img" "$legacy_meta_dir/modules.img" 2>/dev/null || copy_ok=0
        fi
        sync 2>/dev/null || true
        if ! umount "$ENV_MOUNT" 2>/dev/null; then
            umount -l "$ENV_MOUNT" 2>/dev/null || copy_ok=0
        fi
        detach_loops "$tmp_img"
        if [ "$copy_ok" -ne 1 ]; then
            log "migration from $LEGACY_ENV_ROOT failed"
            rm -f "$tmp_img"
            return 1
        fi
    fi

    mv -f "$tmp_img" "$ENV_IMG" || {
        rm -f "$tmp_img"
        return 1
    }
    return 0
}

check_env_image() {
    img="$1"
    command -v e2fsck >/dev/null 2>&1 || return 0
    e2fsck -p "$img" >/dev/null 2>&1
    case "$?" in
        0|1|2) return 0 ;;
    esac
    e2fsck -fy "$img" >/dev/null 2>&1
    case "$?" in
        0|1|2) return 0 ;;
    esac
    return 1
}

recover_env_image() {
    log "rebuilding the module store: $1"
    if [ -f "$ENV_IMG" ] && ! mv -f "$ENV_IMG" "$ENV_IMG.bad"; then
        log "cannot set aside $ENV_IMG"
        return 1
    fi
    detach_loops "$ENV_IMG.bad"
    create_env_image || return 1
    check_env_image "$ENV_IMG" || return 1
    return 0
}

mkdir -p /data/adb /data/adb/ksu /data/adb/ksu/bin /data/adb/ksu/lib
chmod 0700 /data/adb /data/adb/ksu
chcon u:object_r:adb_data_file:s0 /data/adb /data/adb/ksu 2>/dev/null || true

for sub in $SUBDIRS; do
    mkdir -p "/data/adb/$sub"
    chmod 0755 "/data/adb/$sub"
    chcon u:object_r:adb_data_file:s0 "/data/adb/$sub" 2>/dev/null || true
done

if [ -f "$SEED_TAR" ]; then
    rm -rf "$UNPACK_DIR"
    mkdir -p "$UNPACK_DIR"
    chmod 0700 "$UNPACK_DIR"
    if tar -xf "$SEED_TAR" -C "$UNPACK_DIR"; then
        if [ -f "$UNPACK_DIR/ksud" ]; then
            cp -f "$UNPACK_DIR/ksud" /data/adb/ksud.tmp &&
            chmod 0755 /data/adb/ksud.tmp &&
            (chcon u:object_r:adb_data_file:s0 /data/adb/ksud.tmp 2>/dev/null || true) &&
            mv -f /data/adb/ksud.tmp /data/adb/ksud
            ln -sf /data/adb/ksud /data/adb/ksu/bin/ksud
        fi

        if [ -f "$UNPACK_DIR/libadbroot.so" ]; then
            cp -f "$UNPACK_DIR/libadbroot.so" /data/adb/ksu/lib/libadbroot.so.tmp &&
            chmod 0644 /data/adb/ksu/lib/libadbroot.so.tmp &&
            mv -f /data/adb/ksu/lib/libadbroot.so.tmp /data/adb/ksu/lib/libadbroot.so
        fi

        if [ -f "$UNPACK_DIR/ksu_susfs" ]; then
            cp -f "$UNPACK_DIR/ksu_susfs" /data/adb/ksu/bin/ksu_susfs.tmp &&
            chmod 0755 /data/adb/ksu/bin/ksu_susfs.tmp &&
            mv -f /data/adb/ksu/bin/ksu_susfs.tmp /data/adb/ksu/bin/ksu_susfs
        fi
    else
        rm -rf "$UNPACK_DIR"
    fi
fi

all_mounted=1
for sub in $SUBDIRS; do
    mountpoint -q "/data/adb/$sub" 2>/dev/null || all_mounted=0
done
if [ "$all_mounted" -eq 1 ]; then
    [ -d "$LEGACY_ENV_ROOT" ] && rm -rf "$LEGACY_ENV_ROOT"
    rm -f "$ENV_IMG.bad"
    exit 0
fi

for sub in $SUBDIRS; do
    if mountpoint -q "/data/adb/$sub" 2>/dev/null; then
        umount "/data/adb/$sub" 2>/dev/null || umount -l "/data/adb/$sub" 2>/dev/null || {
            log "cannot release /data/adb/$sub"
            exit 1
        }
    fi
done
detach_loops "$ENV_IMG"

if [ ! -f "$ENV_IMG" ]; then
    create_env_image || exit 1
fi
if ! check_env_image "$ENV_IMG"; then
    recover_env_image "e2fsck failed" || exit 1
fi
if ! mount_env_image "$ENV_IMG" "$ENV_MOUNT"; then
    if mountpoint -q "$ENV_MOUNT" 2>/dev/null; then
        log "cannot release the staging mount"
        exit 1
    fi
    recover_env_image "mount failed" || exit 1
    mount_env_image "$ENV_IMG" "$ENV_MOUNT" || exit 1
fi

for sub in $SUBDIRS; do
    mkdir -p "$ENV_MOUNT/$sub"
    chmod 0755 "$ENV_MOUNT/$sub"
    chcon u:object_r:adb_data_file:s0 "$ENV_MOUNT/$sub" 2>/dev/null || true
done

# ksud renames modules_update/<id> to modules/<id>, which needs both directories in the
# same filesystem. Apply pending updates here, keeping the disable and remove marks as
# ksud does; ksud then finds modules_update empty.
for update in "$ENV_MOUNT"/modules_update/*; do
    [ -d "$update" ] || continue
    module="$ENV_MOUNT/modules/${update##*/}"
    mark=""
    if [ -e "$module/remove" ]; then
        mark=remove
    elif [ -e "$module/disable" ]; then
        mark=disable
    fi
    rm -rf "$module" && mv "$update" "$module" || continue
    [ -z "$mark" ] || : > "$module/$mark"
done

for sub in $SUBDIRS; do
    if ! mountpoint -q "/data/adb/$sub" 2>/dev/null; then
        mount -o bind "$ENV_MOUNT/$sub" "/data/adb/$sub" || {
            log "cannot bind /data/adb/$sub"
            exit 1
        }
    fi
done

if [ -x /data/adb/ksud ]; then
    /data/adb/ksud kernel nuke-ext4-sysfs /data/adb/modules >/dev/null 2>&1 || true
fi

rm -f "$ENV_IMG.bad"
if [ -d "$LEGACY_ENV_ROOT" ]; then
    rm -rf "$LEGACY_ENV_ROOT"
fi

if [ ! -d "$UNPACK_DIR" ]; then
    exit 0
fi

[ -f "$LEDGER" ] || : > "$LEDGER"

if ! grep -qx "meta-overlayfs" "$LEDGER" 2>/dev/null && [ -f "$UNPACK_DIR/meta-overlayfs.zip" ]; then
    MOD_META="/data/adb/modules/meta-overlayfs"
    rm -rf "$MOD_META"
    mkdir -p "$MOD_META"
    if unzip -oq "$UNPACK_DIR/meta-overlayfs.zip" -d "$MOD_META"; then
        if [ -f "$MOD_META/meta-overlayfs-aarch64" ]; then
            mv -f "$MOD_META/meta-overlayfs-aarch64" "$MOD_META/meta-overlayfs"
            rm -f "$MOD_META/meta-overlayfs-x86_64"
            chmod 0755 "$MOD_META/meta-overlayfs"
        fi
        chmod 0755 "$MOD_META/metamount.sh" "$MOD_META/metainstall.sh" "$MOD_META/metauninstall.sh" "$MOD_META/post-mount.sh" "$MOD_META/uninstall.sh" 2>/dev/null || true
        IMG_FILE="$MOD_META/modules.img"
        if [ ! -f "$IMG_FILE" ]; then
            truncate -s 2048M "$IMG_FILE" &&
            mke2fs -t ext4 -O ^has_journal -F "$IMG_FILE" >/dev/null 2>&1
        fi
        chcon u:object_r:ksu_file:s0 "$IMG_FILE" 2>/dev/null || true
        rm -rf /data/adb/metamodule
        ln -s /data/adb/modules/meta-overlayfs /data/adb/metamodule
        echo "meta-overlayfs" >> "$LEDGER"
    fi
elif [ -d /data/adb/modules/meta-overlayfs ]; then
    if [ ! -L /data/adb/metamodule ]; then
        rm -rf /data/adb/metamodule
        ln -s /data/adb/modules/meta-overlayfs /data/adb/metamodule
    fi
elif [ -L /data/adb/metamodule ]; then
    rm -f /data/adb/metamodule
fi

if ! grep -qx "ReSuSFS" "$LEDGER" 2>/dev/null && [ -f "$UNPACK_DIR/ReSuSFS.zip" ]; then
    MOD_RESUS="/data/adb/modules/ReSuSFS"
    PERSIST_RESUS="/data/adb/ReSuSFS"
    rm -rf "$MOD_RESUS"
    mkdir -p "$MOD_RESUS" "$PERSIST_RESUS" "$PERSIST_RESUS/scripts"
    if unzip -oq "$UNPACK_DIR/ReSuSFS.zip" -d "$MOD_RESUS"; then
        rm -rf "$MOD_RESUS/META-INF"
        if [ -d "$MOD_RESUS/configs" ]; then
            for item in "$MOD_RESUS"/configs/*; do
                [ -e "$item" ] || continue
                base=$(basename "$item")
                if [ -d "$item" ]; then
                    mkdir -p "$PERSIST_RESUS/$base"
                    for subitem in "$item"/*; do
                        [ -f "$subitem" ] || continue
                        subbase=$(basename "$subitem")
                        [ -f "$PERSIST_RESUS/$base/$subbase" ] || cp -f "$subitem" "$PERSIST_RESUS/$base/$subbase"
                    done
                elif [ ! -f "$PERSIST_RESUS/$base" ]; then
                    cp -f "$item" "$PERSIST_RESUS/$base"
                fi
            done
            rm -rf "$MOD_RESUS/configs"
        fi
        if [ -f "$MOD_RESUS/custom.css" ]; then
            mkdir -p "$PERSIST_RESUS/.webui_config"
            [ -f "$PERSIST_RESUS/.webui_config/custom.css" ] || cp -f "$MOD_RESUS/custom.css" "$PERSIST_RESUS/.webui_config/custom.css"
            rm -f "$MOD_RESUS/custom.css"
        fi
        chmod 0755 "$MOD_RESUS/ReSuSFS.sh" 2>/dev/null || true
        chmod 0644 "$MOD_RESUS/post-fs-data.sh" "$MOD_RESUS/service.sh" "$MOD_RESUS/boot-completed.sh" "$MOD_RESUS/uninstall.sh" 2>/dev/null || true
        ln -sf /data/adb/modules/ReSuSFS/ReSuSFS.sh /data/adb/ksu/bin/ReSuSFS

        if ! grep -qx "/proc/config.gz" "$PERSIST_RESUS/sus_paths.txt" 2>/dev/null; then
            printf '\\n/proc/config.gz\\n' >> "$PERSIST_RESUS/sus_paths.txt"
        fi

        if [ -r /proc/cmdline ] && ! grep -q '^[^#[:space:]]' "$PERSIST_RESUS/cmdline_or_bootconfig.txt" 2>/dev/null; then
            CLEAN_CMDLINE=""
            for tok in $(cat /proc/cmdline); do
                case "$tok" in
                    ubd*|initrd*|root=*|rootfstype=*|--aot-release=*|con=*|con[0-9]*|ssl=*|ssl[0-9]*|ncpus=*|mem=*|eth[0-9]*|androidboot.kernarium.*)
                        continue
                        ;;
                    androidboot.boot_devices=*)
                        CLEAN_CMDLINE="$CLEAN_CMDLINE androidboot.boot_devices=soc/1d84000.ufshc"
                        ;;
                    *)
                        CLEAN_CMDLINE="$CLEAN_CMDLINE $tok"
                        ;;
                esac
            done
            CLEAN_CMDLINE="${CLEAN_CMDLINE# }"
            printf '%s androidboot.verifiedbootstate=green androidboot.vbmeta.device_state=locked\\n' "$CLEAN_CMDLINE" > "$PERSIST_RESUS/cmdline_or_bootconfig.txt"
        fi

        if grep -qx "release=default" "$PERSIST_RESUS/uname.txt" 2>/dev/null; then
            BASE_VER=$(awk '{print $3}' /proc/version 2>/dev/null | cut -d- -f1)
            [ -n "$BASE_VER" ] || BASE_VER="6.18.60"
            BUILD_DATE=$(getprop ro.build.date 2>/dev/null)
            [ -n "$BUILD_DATE" ] || BUILD_DATE="Thu Jan 1 00:00:00 UTC 2026"
            printf 'release=%s-android17-0-g5c106a82569c\\nversion=#1 SMP PREEMPT %s\\n' "$BASE_VER" "$BUILD_DATE" > "$PERSIST_RESUS/uname.txt"
        fi

        echo "ReSuSFS" >> "$LEDGER"
    fi
fi

exit 0
""".encode("utf-8")


def build_seed_tar(payloads: PinnedPayloads, error: Error) -> bytes:
    """Build a deterministic uncompressed POSIX ustar archive of the boot-time payloads."""
    with magisk_image.open_apk(payloads.apk, error) as apk:
        ksud = magisk_image.apk_member(apk, KSUD_MEMBER, error)
        libadbroot = magisk_image.apk_member(apk, LIBADBROOT_MEMBER, error)
    members = (
        ("ReSuSFS.zip", 0o644, payloads.resusfs),
        ("ksu_susfs", 0o755, payloads.ksu_susfs),
        ("ksud", 0o755, ksud),
        ("libadbroot.so", 0o644, libadbroot),
        ("meta-overlayfs.zip", 0o644, payloads.meta_overlayfs),
    )
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w", format=tarfile.USTAR_FORMAT) as archive:
        for name, mode, data in members:
            info = tarfile.TarInfo(name=name)
            info.size = len(data)
            info.mode = mode
            info.uid = 0
            info.gid = 0
            info.mtime = 0
            info.uname = ""
            info.gname = ""
            info.type = tarfile.REGTYPE
            archive.addfile(info, io.BytesIO(data))
    return out.getvalue()


def decode_ramdisk(ramdisk: bytes, label: str, error: Error) -> bytes:
    """Decode a raw, lz4-legacy or gzip-compressed newc archive."""
    if ramdisk[:6] == magisk_image.NEWC_MAGIC:
        return ramdisk
    if ramdisk[:4] == magisk_image.LZ4_LEGACY_MAGIC:
        return magisk_image.lz4_legacy_decode(ramdisk, error)
    if ramdisk[:2] == GZIP_MAGIC:
        try:
            out = gzip.decompress(ramdisk)
        except (OSError, EOFError) as failure:
            raise error(f"{label} gzip ramdisk does not decode: {failure}") from failure
        if len(out) > magisk_image.MAX_RAMDISK:
            raise error(f"{label} ramdisk decodes to more than its limit")
        return out
    raise error(f"{label} ramdisk is neither raw newc, lz4 legacy nor gzip")


def _newc_record(
    name: str, mode: int, uid: int, gid: int, nlink: int, rdev: tuple[int, int], inode: int, payload: bytes
) -> bytes:
    encoded_name = name.encode("utf-8") + b"\0"
    header = (
        "070701"
        f"{inode:08x}{mode:08x}{uid:08x}{gid:08x}{nlink:08x}"
        f"{0:08x}{len(payload):08x}{0:08x}{1:08x}{rdev[0]:08x}{rdev[1]:08x}"
        f"{len(encoded_name):08x}{0:08x}"
    ).encode("ascii")
    out = bytearray(header)
    out += encoded_name
    out += b"\0" * ((-len(out)) % 4)
    out += payload
    out += b"\0" * ((-len(out)) % 4)
    return bytes(out)


def build_newc(entries: dict[str, magisk_image.Entry]) -> bytes:
    """Serialize `entries` into a deterministic 070701 newc archive."""
    ordered = sorted(entries, key=lambda item: (item.count("/"), item))
    out = bytearray()
    next_inode = 300001
    for name in ordered:
        entry = entries[name]
        nlink = 2 if stat.S_ISDIR(entry.mode) else 1
        payload = b"" if stat.S_ISDIR(entry.mode) else entry.payload
        out += _newc_record(name, entry.mode, entry.uid, entry.gid, nlink, entry.rdev, next_inode, payload)
        next_inode += 1
    out += _newc_record("TRAILER!!!", 0, 0, 0, 1, (0, 0), 0, b"")
    if len(out) % 512:
        out += b"\0" * (512 - (len(out) % 512))
    return bytes(out)


def build_patched_boot_image(stock: bytes, payloads: PinnedPayloads, error: Error) -> bytes:
    """Synthesize a deterministic KernelSU kernelless boot image v4 from `stock`."""
    _, stock_ramdisk = magisk_image.boot_ramdisk(stock, "stock init_boot", error)
    entries = dict(
        magisk_image.parse_newc(
            decode_ramdisk(stock_ramdisk, "stock", error),
            lambda message: error(f"the stock ramdisk: {message}"),
            guest=True,
        )
    )
    added = set(ADDED_DIRECTORIES) | set(ADDED_FILES)
    if set(entries) & added:
        raise error("the stock ramdisk already holds entries reserved for KernelSU")
    stock_init = entries.get("init")
    if stock_init is None or not stat.S_ISREG(stock_init.mode):
        raise error("the stock ramdisk has no regular /init")

    seed_tar = build_seed_tar(payloads, error)
    entries[SEED_DIR] = magisk_image.Entry(ADDED_DIRECTORIES[SEED_DIR], 0, 0, (0, 0), b"")
    entries[BOOTSTRAP_ENTRY] = magisk_image.Entry(ADDED_FILES[BOOTSTRAP_ENTRY], 0, 0, (0, 0), BOOTSTRAP_SCRIPT)
    entries[SEED_TAR_ENTRY] = magisk_image.Entry(ADDED_FILES[SEED_TAR_ENTRY], 0, 0, (0, 0), seed_tar)

    cpio_bytes = build_newc(entries)
    compressed = gzip.compress(cpio_bytes, compresslevel=9, mtime=0)
    header = bytearray(stock[: android_image.BOOT_PAGE_SIZE])
    struct.pack_into("<I", header, 12, len(compressed))
    out = bytearray(header)
    out += compressed
    if len(out) % android_image.BOOT_PAGE_SIZE:
        out += b"\0" * (android_image.BOOT_PAGE_SIZE - (len(out) % android_image.BOOT_PAGE_SIZE))
    if len(out) > MAX_ARCHIVE_FILE:
        raise error(
            f"the KernelSU init_boot image ({len(out)} bytes) exceeds the maximum companion boot image size ({MAX_ARCHIVE_FILE} bytes)"
        )
    return bytes(out)


def verify_patched(patched: bytes, stock: bytes, payloads: PinnedPayloads, error: Error) -> None:
    """Verify that `patched` equals `stock` plus the exact deterministic KernelSU seed."""
    _, stock_ramdisk = magisk_image.boot_ramdisk(stock, "stock init_boot", error)
    _, patched_ramdisk = magisk_image.boot_ramdisk(patched, "KernelSU init_boot", error)
    stock_header = bytearray(stock[: android_image.BOOT_PAGE_SIZE])
    patched_header = bytearray(patched[: android_image.BOOT_PAGE_SIZE])
    stock_header[12:16] = patched_header[12:16] = b"\0\0\0\0"
    if stock_header != patched_header:
        raise error("the KernelSU boot image header differs from the stock one beyond its ramdisk size")
    if patched_ramdisk[:2] != GZIP_MAGIC:
        raise error("the KernelSU ramdisk is not gzip compressed")

    before = magisk_image.parse_newc(
        decode_ramdisk(stock_ramdisk, "stock", error),
        lambda message: error(f"the stock ramdisk: {message}"),
        guest=True,
    )
    after = magisk_image.parse_newc(
        decode_ramdisk(patched_ramdisk, "KernelSU", error),
        lambda message: error(f"the KernelSU ramdisk: {message}"),
        guest=True,
    )
    added = set(ADDED_DIRECTORIES) | set(ADDED_FILES)
    if set(before) & added:
        raise error("the stock ramdisk already holds KernelSU seed entries")
    missing = sorted(set(before) - set(after))
    if missing:
        raise error(f"the KernelSU image removed stock entries: {missing[:4]}")
    unexpected = sorted(set(after) - set(before) - added)
    if unexpected:
        raise error(f"the KernelSU image added unexpected entries: {unexpected[:4]}")
    absent = sorted(added - set(after))
    if absent:
        raise error(f"the KernelSU image lacks required entries: {absent[:4]}")
    for name, entry in before.items():
        if after[name] != entry:
            raise error(f"the KernelSU image modified stock entry {name}")
    for name, expected_mode in {**ADDED_DIRECTORIES, **ADDED_FILES}.items():
        entry = after[name]
        if entry.mode != expected_mode or entry.uid != 0 or entry.gid != 0 or entry.rdev != (0, 0):
            raise error(f"the KernelSU ramdisk entry {name} has unexpected mode or ownership")
    if after[BOOTSTRAP_ENTRY].payload != BOOTSTRAP_SCRIPT:
        raise error(f"the KernelSU ramdisk entry {BOOTSTRAP_ENTRY} differs from the expected script")
    expected_tar = build_seed_tar(payloads, error)
    if after[SEED_TAR_ENTRY].payload != expected_tar:
        raise error(f"the KernelSU ramdisk entry {SEED_TAR_ENTRY} differs from the pinned payloads")


def generator_digests(repo: Path, error: Error) -> dict[str, str]:
    digests: dict[str, str] = {}
    for relative in GENERATOR_INPUTS:
        path = repo / relative
        data = magisk_image.read_file(path, MAX_ARCHIVE_FILE, f"generator input {relative}", error)
        digests[relative] = magisk_image.sha256_bytes(data)
    return digests


def generator_changes(manifest: dict, repo: Path) -> list[str]:
    recorded = manifest.get("generator")
    if not isinstance(recorded, dict):
        return list(GENERATOR_INPUTS)
    changed: list[str] = []
    for relative in GENERATOR_INPUTS:
        path = repo / relative
        try:
            current = magisk_image.sha256_file(path) if path.is_file() and not path.is_symlink() else None
        except OSError:
            current = None
        if recorded.get(relative) != current:
            changed.append(relative)
    return changed


def build_manifest_record(
    *,
    release_id: str,
    release_manifest_sha256: str,
    stock_init_boot_sha256: str,
    patched_bytes: bytes,
    pin: Pin,
    payloads: PinnedPayloads,
    repo: Path,
    error: Error,
) -> dict:
    return {
        "schema_version": ARTIFACT_SCHEMA,
        "release_id": release_id,
        "release_manifest_sha256": release_manifest_sha256,
        "kernelsu": {
            "name": KERNELSU_NAME,
            "version_name": pin.kernelsu_version,
            "version_code": pin.kernelsu_version_code,
            "package_name": pin.kernelsu_package_name,
            "certificate_sha256": pin.kernelsu_certificate_sha256,
        },
        "apk": {
            "path": f"{KSU_DIRECTORY}/{apk_filename(pin.kernelsu_version)}",
            "sha256": magisk_image.sha256_bytes(payloads.apk),
            "size": len(payloads.apk),
        },
        "meta_overlayfs": {
            "name": META_OVERLAYFS_NAME,
            "version_name": pin.meta_overlayfs_version,
            "version_code": pin.meta_overlayfs_version_code,
            "path": f"{KSU_DIRECTORY}/{meta_overlayfs_filename(pin.meta_overlayfs_version)}",
            "sha256": magisk_image.sha256_bytes(payloads.meta_overlayfs),
            "size": len(payloads.meta_overlayfs),
        },
        "resusfs": {
            "name": RESUSFS_NAME,
            "version_name": pin.resusfs_version,
            "version_code": pin.resusfs_version_code,
            "path": f"{KSU_DIRECTORY}/{resusfs_filename(pin.resusfs_version)}",
            "sha256": magisk_image.sha256_bytes(payloads.resusfs),
            "size": len(payloads.resusfs),
        },
        "ksu_susfs": {
            "name": KSU_SUSFS_NAME,
            "version_name": pin.ksu_susfs_version,
            "path": f"{KSU_DIRECTORY}/{ksu_susfs_filename(pin.ksu_susfs_version)}",
            "sha256": magisk_image.sha256_bytes(payloads.ksu_susfs),
            "size": len(payloads.ksu_susfs),
        },
        "boot_image": {
            "path": PATCHED_PATH,
            "sha256": magisk_image.sha256_bytes(patched_bytes),
            "size": len(patched_bytes),
            "stock_init_boot_sha256": stock_init_boot_sha256,
        },
        "generator": generator_digests(repo, error),
    }


def _expect_keys(value: object, keys: set[str], label: str, error: Error) -> dict:
    if not isinstance(value, dict) or set(value) != keys:
        raise error(f"{label} must be an object with exactly {sorted(keys)}")
    return value


def _expect_hex64(value: object, label: str, error: Error) -> str:
    if not isinstance(value, str) or HEX64_RE.fullmatch(value) is None:
        raise error(f"{label} is not a SHA-256 digest")
    return value


def _expect_size(value: object, label: str, error: Error) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise error(f"{label} is not a positive integer")
    return value


def validate_manifest(value: object, error: Error) -> dict:
    manifest = _expect_keys(
        value,
        {
            "schema_version",
            "release_id",
            "release_manifest_sha256",
            "kernelsu",
            "apk",
            "meta_overlayfs",
            "resusfs",
            "ksu_susfs",
            "boot_image",
            "generator",
        },
        "the KernelSU manifest",
        error,
    )
    version = manifest["schema_version"]
    if type(version) is not int or version not in (1, ARTIFACT_SCHEMA):
        raise error("the KernelSU manifest has an unsupported schema version")
    release_id = manifest["release_id"]
    if not isinstance(release_id, str) or RELEASE_ID_RE.fullmatch(release_id) is None:
        raise error("the KernelSU manifest's release_id is malformed")
    _expect_hex64(manifest["release_manifest_sha256"], "release_manifest_sha256", error)

    manager_keys = {"name", "version_name", "version_code"}
    if version == ARTIFACT_SCHEMA:
        manager_keys.update(("package_name", "certificate_sha256"))
    ksu = _expect_keys(manifest["kernelsu"], manager_keys, "kernelsu", error)
    if version == ARTIFACT_SCHEMA:
        _check_package_name(ksu["package_name"], error)
        _expect_hex64(ksu["certificate_sha256"], "kernelsu.certificate_sha256", error)
    if ksu["name"] != KERNELSU_NAME:
        raise error(f"kernelsu.name is not {KERNELSU_NAME}")
    ksu_ver = ksu["version_name"]
    if not isinstance(ksu_ver, str) or VERSION_RE.fullmatch(ksu_ver) is None:
        raise error("kernelsu.version_name is malformed")
    _expect_size(ksu["version_code"], "kernelsu.version_code", error)

    apk = _expect_keys(manifest["apk"], {"path", "sha256", "size"}, "apk", error)
    expected_apk = f"{KSU_DIRECTORY}/{apk_filename(ksu_ver)}"
    if apk["path"] != expected_apk:
        raise error(f"apk.path is not {expected_apk}")
    _expect_hex64(apk["sha256"], "apk.sha256", error)
    _expect_size(apk["size"], "apk.size", error)

    meta = _expect_keys(
        manifest["meta_overlayfs"],
        {"name", "version_name", "version_code", "path", "sha256", "size"},
        "meta_overlayfs",
        error,
    )
    if meta["name"] != META_OVERLAYFS_NAME:
        raise error(f"meta_overlayfs.name is not {META_OVERLAYFS_NAME}")
    meta_ver = meta["version_name"]
    if not isinstance(meta_ver, str) or VERSION_RE.fullmatch(meta_ver) is None:
        raise error("meta_overlayfs.version_name is malformed")
    _expect_size(meta["version_code"], "meta_overlayfs.version_code", error)
    if meta["path"] != f"{KSU_DIRECTORY}/{meta_overlayfs_filename(meta_ver)}":
        raise error("meta_overlayfs.path does not match its version")
    _expect_hex64(meta["sha256"], "meta_overlayfs.sha256", error)
    _expect_size(meta["size"], "meta_overlayfs.size", error)

    resus = _expect_keys(
        manifest["resusfs"],
        {"name", "version_name", "version_code", "path", "sha256", "size"},
        "resusfs",
        error,
    )
    if resus["name"] != RESUSFS_NAME:
        raise error(f"resusfs.name is not {RESUSFS_NAME}")
    resus_ver = resus["version_name"]
    if not isinstance(resus_ver, str) or VERSION_RE.fullmatch(resus_ver) is None:
        raise error("resusfs.version_name is malformed")
    _expect_size(resus["version_code"], "resusfs.version_code", error)
    if resus["path"] != f"{KSU_DIRECTORY}/{resusfs_filename(resus_ver)}":
        raise error("resusfs.path does not match its version")
    _expect_hex64(resus["sha256"], "resusfs.sha256", error)
    _expect_size(resus["size"], "resusfs.size", error)

    susfs_bin = _expect_keys(
        manifest["ksu_susfs"],
        {"name", "version_name", "path", "sha256", "size"},
        "ksu_susfs",
        error,
    )
    if susfs_bin["name"] != KSU_SUSFS_NAME:
        raise error(f"ksu_susfs.name is not {KSU_SUSFS_NAME}")
    susfs_ver = susfs_bin["version_name"]
    if not isinstance(susfs_ver, str) or VERSION_RE.fullmatch(susfs_ver) is None:
        raise error("ksu_susfs.version_name is malformed")
    if susfs_bin["path"] != f"{KSU_DIRECTORY}/{ksu_susfs_filename(susfs_ver)}":
        raise error("ksu_susfs.path does not match its version")
    _expect_hex64(susfs_bin["sha256"], "ksu_susfs.sha256", error)
    _expect_size(susfs_bin["size"], "ksu_susfs.size", error)

    boot = _expect_keys(
        manifest["boot_image"],
        {"path", "sha256", "size", "stock_init_boot_sha256"},
        "boot_image",
        error,
    )
    if boot["path"] != PATCHED_PATH:
        raise error(f"boot_image.path is not {PATCHED_PATH}")
    _expect_hex64(boot["sha256"], "boot_image.sha256", error)
    _expect_size(boot["size"], "boot_image.size", error)
    _expect_hex64(boot["stock_init_boot_sha256"], "boot_image.stock_init_boot_sha256", error)

    gen = _expect_keys(manifest["generator"], set(GENERATOR_INPUTS), "generator", error)
    for key, digest in gen.items():
        _expect_hex64(digest, f"generator[{key}]", error)

    return manifest


def ksu_files(manifest: dict) -> dict[str, dict]:
    """Map relative `ksu/...` payload paths to their `{path, sha256, size}` records."""
    return {
        manifest["boot_image"]["path"]: manifest["boot_image"],
        manifest["apk"]["path"]: manifest["apk"],
        manifest["meta_overlayfs"]["path"]: manifest["meta_overlayfs"],
        manifest["resusfs"]["path"]: manifest["resusfs"],
        manifest["ksu_susfs"]["path"]: manifest["ksu_susfs"],
    }


def read_accepted(path: Path, error: Error) -> dict[str, str]:
    values = contract_checks.parse_assignments(path, error)
    expected = {name for name, _ in ACCEPTED_FIELDS}
    if set(values) != expected:
        raise error(f"{path} does not have exactly {sorted(expected)}")
    if values["LINEAGE24_ACCEPTED_KSU_SCHEMA"] not in ("1", str(ARTIFACT_SCHEMA)):
        raise error(f"{path} has an unsupported KernelSU schema version")
    if RELEASE_ID_RE.fullmatch(values["LINEAGE24_ACCEPTED_KSU_RELEASE_ID"]) is None:
        raise error(f"{path} has a malformed release ID")
    for key in ("LINEAGE24_ACCEPTED_KSU_MANIFEST_SHA256", "LINEAGE24_ACCEPTED_KSU_BOOT_IMAGE_SHA256"):
        if HEX64_RE.fullmatch(values[key]) is None:
            raise error(f"{path} has a malformed {key}")
    if values[ARCHIVES_KEY] not in ARCHIVE_STATES:
        raise error(f"{path} sets {ARCHIVES_KEY} outside {ARCHIVE_STATES}")
    return values


def render_accepted(manifest_bytes: bytes, manifest: dict, *, archives: str = "yes") -> str:
    if archives not in ARCHIVE_STATES:
        raise ValueError(f"archives must be in {ARCHIVE_STATES}")
    values = {
        "LINEAGE24_ACCEPTED_KSU_SCHEMA": str(manifest["schema_version"]),
        "LINEAGE24_ACCEPTED_KSU_RELEASE_ID": manifest["release_id"],
        "LINEAGE24_ACCEPTED_KSU_MANIFEST_SHA256": magisk_image.sha256_bytes(manifest_bytes),
        "LINEAGE24_ACCEPTED_KSU_BOOT_IMAGE_SHA256": manifest["boot_image"]["sha256"],
        ARCHIVES_KEY: archives,
    }
    lines = [
        "# SPDX-License-Identifier: GPL-2.0-or-later",
        "# Accepted KernelSU artifact of an Android release (android/lineage-24/tools/ksu-boot.py).",
    ]
    for name, bare in ACCEPTED_FIELDS:
        val = values[name]
        lines.append(f"{name}={val}" if bare else f"{name}='{val}'")
    return "\n".join(lines) + "\n"


def check_ksu_directory(
    ksu_dir: Path,
    error: Error,
    *,
    pin: Pin | None = None,
    accepted: dict[str, str] | None = None,
    image_limit: int | None = None,
) -> tuple[bytes, dict, dict[str, bytes]]:
    """Verify a standalone `ksu` artifact directory (containing `manifest.json` and the 5 payloads)."""
    magisk_image.real_directory(ksu_dir, "the KernelSU artifact directory", error)
    manifest_file = ksu_dir / MANIFEST_NAME
    manifest_bytes = magisk_image.read_file(
        manifest_file, magisk_image.MAX_MANIFEST, "the KernelSU manifest", error
    )
    manifest = validate_manifest(
        contract_checks.parse_json_object(manifest_bytes, str(manifest_file), error),
        error,
    )
    files = ksu_files(manifest)
    declared_names = {MANIFEST_NAME} | {PurePosixPath(rel).name for rel in files}
    try:
        held = set(os.listdir(ksu_dir))
    except OSError as failure:
        raise error(f"cannot read KernelSU directory {ksu_dir}: {failure}") from failure
    if held - declared_names:
        raise error(f"KernelSU directory holds undeclared files: {sorted(held - declared_names)}")
    missing = sorted(declared_names - held)
    if missing:
        raise error(f"KernelSU directory is partial; missing: {missing}")

    contents: dict[str, bytes] = {}
    for relative, entry in files.items():
        name = PurePosixPath(relative).name
        is_image = relative == PATCHED_PATH
        limit = (
            (image_limit if image_limit is not None else magisk_image.MAX_BOOT_IMAGE)
            if is_image
            else MAX_ARCHIVE_FILE
        )
        if entry["size"] > limit:
            raise error(f"KernelSU payload {relative} exceeds {limit} bytes")
        data = magisk_image.read_file(ksu_dir / name, limit, f"KernelSU payload {relative}", error)
        if len(data) != entry["size"] or magisk_image.sha256_bytes(data) != entry["sha256"]:
            raise error(f"KernelSU payload differs from its recorded size or SHA-256: {relative}")
        contents[relative] = data

    if pin is not None:
        ksu = manifest["kernelsu"]
        if (ksu.get("package_name"), ksu.get("certificate_sha256")) != (
            pin.kernelsu_package_name,
            pin.kernelsu_certificate_sha256,
        ):
            raise error("KernelSU manager identity does not match metadata/kernelsu.env")
        if (ksu["version_name"], ksu["version_code"]) != (pin.kernelsu_version, pin.kernelsu_version_code):
            raise error("KernelSU manifest does not match pinned KernelSU version")
        if (manifest["apk"]["sha256"], manifest["apk"]["size"]) != (
            pin.kernelsu_apk_sha256,
            pin.kernelsu_apk_size,
        ):
            raise error("KernelSU APK digest does not match metadata/kernelsu.env")
        meta = manifest["meta_overlayfs"]
        if (
            meta["version_name"],
            meta["version_code"],
            meta["sha256"],
            meta["size"],
        ) != (
            pin.meta_overlayfs_version,
            pin.meta_overlayfs_version_code,
            pin.meta_overlayfs_zip_sha256,
            pin.meta_overlayfs_zip_size,
        ):
            raise error("meta-overlayfs entry does not match metadata/kernelsu.env")
        resus = manifest["resusfs"]
        if (
            resus["version_name"],
            resus["version_code"],
            resus["sha256"],
            resus["size"],
        ) != (
            pin.resusfs_version,
            pin.resusfs_version_code,
            pin.resusfs_zip_sha256,
            pin.resusfs_zip_size,
        ):
            raise error("ReSuSFS entry does not match metadata/kernelsu.env")
        susfs_bin = manifest["ksu_susfs"]
        if (
            susfs_bin["version_name"],
            susfs_bin["sha256"],
            susfs_bin["size"],
        ) != (
            pin.ksu_susfs_version,
            pin.ksu_susfs_bin_sha256,
            pin.ksu_susfs_bin_size,
        ):
            raise error("ksu_susfs entry does not match metadata/kernelsu.env")

    if accepted is not None:
        if str(manifest["schema_version"]) != accepted["LINEAGE24_ACCEPTED_KSU_SCHEMA"]:
            raise error("KernelSU manifest schema differs from accepted-ksu.env")
        if manifest["release_id"] != accepted["LINEAGE24_ACCEPTED_KSU_RELEASE_ID"]:
            raise error("KernelSU artifact is for another release than accepted-ksu.env")
        if magisk_image.sha256_bytes(manifest_bytes) != accepted["LINEAGE24_ACCEPTED_KSU_MANIFEST_SHA256"]:
            raise error("KernelSU manifest digest differs from accepted-ksu.env")
        if manifest["boot_image"]["sha256"] != accepted["LINEAGE24_ACCEPTED_KSU_BOOT_IMAGE_SHA256"]:
            raise error("KernelSU boot image digest differs from accepted-ksu.env")

    return manifest_bytes, manifest, contents


def verify_against_release(
    ksu_dir: Path,
    release_root: Path,
    error: Error,
    *,
    pin: Pin | None = None,
    accepted: dict[str, str] | None = None,
    check_manifest_digest: bool = True,
) -> dict:
    """Verify `ksu_dir` against the release at `release_root` (its manifest and stock `init_boot`)."""
    release_manifest_path = magisk_image.real_path_below(release_root, RELEASE_MANIFEST, error)
    release_manifest_bytes = magisk_image.read_file(
        release_manifest_path, magisk_image.MAX_MANIFEST, "the release manifest", error
    )
    release_manifest = contract_checks.parse_json_object(
        release_manifest_bytes, str(release_manifest_path), error
    )
    disk = magisk_image.real_path_below(release_root, SYSTEM_DISK, error)
    layout = magisk_image.read_layout(
        magisk_image.real_path_below(release_root, PARTITION_LAYOUT, error), error
    )
    stock = magisk_image.read_partition(disk, layout, "init_boot", error)

    _, manifest, contents = check_ksu_directory(
        ksu_dir, error, pin=pin, accepted=accepted, image_limit=MAX_ARCHIVE_FILE
    )
    if manifest["release_id"] != release_manifest.get("release_id"):
        raise error("the KernelSU manifest names another release_id than the release")
    if check_manifest_digest:
        allowed = {magisk_image.sha256_bytes(release_manifest_bytes)}
        proof_staging = release_manifest.get("proof_staging")
        if isinstance(proof_staging, dict) and isinstance(proof_staging.get("original_manifest_sha256"), str):
            allowed.add(proof_staging["original_manifest_sha256"])
        if manifest["release_manifest_sha256"] not in allowed:
            raise error("the KernelSU manifest was not built from this release manifest")
    if magisk_image.sha256_bytes(stock) != manifest["boot_image"]["stock_init_boot_sha256"]:
        raise error("the KernelSU manifest's stock_init_boot_sha256 differs from the release's init_boot")

    payloads = PinnedPayloads(
        apk=contents[manifest["apk"]["path"]],
        meta_overlayfs=contents[manifest["meta_overlayfs"]["path"]],
        resusfs=contents[manifest["resusfs"]["path"]],
        ksu_susfs=contents[manifest["ksu_susfs"]["path"]],
    )
    verify_patched(contents[PATCHED_PATH], stock, payloads, error)
    return manifest
