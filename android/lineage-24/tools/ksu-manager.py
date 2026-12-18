#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""Prepare the Helium KernelSU manager from the reviewed upstream release."""

from __future__ import annotations

import argparse
import hashlib
import os
import re
import runpy
import secrets
import shutil
import string
import struct
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

sys.dont_write_bytecode = True

import ksu_image  # noqa: E402

UPSTREAM_SHA256 = "6ec8cf9be90b88328e9298702b43be42c1d12f8843c34dddf8de6bee38115790"
UPSTREAM_PACKAGE = "me.weishu.kernelsu"
UPSTREAM_CERTIFICATE = "c371061b19d8c7d7d6133c6a9bafe198fa944e50c1b31c9d8daa8d7f1fc2d2d6"
DEX_PROFILES = {"assets/dexopt/baseline.prof", "assets/dexopt/baseline.profm"}


def require(condition: bool, message: str) -> None:
    if not condition:
        raise SystemExit(f"KernelSU manager: {message}")


def keytool(identity: Path, operation: str, *options: str) -> bytes:
    command = [
        "keytool",
        operation,
        "-alias",
        "helium",
        "-storetype",
        "PKCS12",
        "-keystore",
        str(identity / "manager.p12"),
        "-storepass:file",
        str(identity / "password"),
        *options,
    ]
    return subprocess.run(command, stdout=subprocess.PIPE, check=True, timeout=60).stdout


def initialize(identity: Path) -> None:
    # One identity per distribution. Refuse to rotate or repair a partial key store.
    identity.mkdir(mode=0o700, parents=True, exist_ok=False)
    package = "app.hlm." + "".join(secrets.choice(string.ascii_lowercase) for _ in range(10))
    (identity / "password").write_text(secrets.token_hex(32) + "\n", encoding="ascii")
    keytool(
        identity,
        "-genkeypair",
        "-dname",
        "CN=Helium KernelSU",
        "-keyalg",
        "RSA",
        "-keysize",
        "2048",
        "-validity",
        "10950",
    )
    (identity / "package-name").write_text(package + "\n", encoding="ascii")
    cert = keytool(identity, "-exportcert")
    print(f"LINEAGE24_KERNELSU_PACKAGE_NAME='{package}'")
    print(f"LINEAGE24_KERNELSU_CERTIFICATE_SIZE={len(cert)}")
    print(f"LINEAGE24_KERNELSU_CERTIFICATE_SHA256='{hashlib.sha256(cert).hexdigest()}'")


def check_identity(identity: Path, pin: ksu_image.Pin) -> None:
    require(identity.stat().st_mode & 0o077 == 0, "the identity directory must be private")
    package = (identity / "package-name").read_text(encoding="ascii").strip()
    require(package == pin.kernelsu_package_name, "unexpected signing identity package")
    require(
        len(package) == len(UPSTREAM_PACKAGE), "the application ID must fit the compiled resources"
    )
    cert = keytool(identity, "-exportcert")
    require(
        len(cert) == pin.kernelsu_certificate_size
        and hashlib.sha256(cert).hexdigest() == pin.kernelsu_certificate_sha256,
        "unexpected signing certificate",
    )


def verify_apk(signer: Path, apk: Path, package: str, digest: str, pin: ksu_image.Pin) -> None:
    result = subprocess.run(
        ["java", "-jar", signer, "verify", "--print-certs", "--verbose", apk],
        stdout=subprocess.PIPE,
        check=True,
        text=True,
        timeout=90,
    ).stdout.splitlines()
    require(
        "Number of signers: 1" in result
        and "Verified using v2 scheme (APK Signature Scheme v2): true" in result
        and f"Signer #1 certificate SHA-256 digest: {digest}" in result,
        "unexpected APK signer or signature scheme",
    )
    attributes = runpy.run_path(str(Path(__file__).with_name("verify-target-files.py")))[
        "manifest_element_attributes"
    ]
    with zipfile.ZipFile(apk) as archive:
        manifest = attributes(archive.read("AndroidManifest.xml"), "manifest")
    require(
        manifest is not None
        and manifest.get("package") == package
        and manifest.get("versionCode") == pin.kernelsu_version_code
        and manifest.get("versionName") == pin.kernelsu_version,
        "unexpected APK package or version",
    )


def manifest_with_package(data: bytes, package: str) -> bytes:
    # Keep the Java namespace, component classes and IPC actions. Only applicationId
    # and its derived strings in the compiled manifest change, at their original width.
    for suffix in ("", ".androidx-startup", ".fileprovider", ".webui"):
        old = (UPSTREAM_PACKAGE + suffix + "\0").encode("utf-16le")
        require(data.count(old) == 1, f"unexpected manifest string for {UPSTREAM_PACKAGE + suffix}")
        data = data.replace(old, (package + suffix + "\0").encode("utf-16le"))
    return data


def daemon_with_package(data: bytes, package: str) -> bytes:
    # ksud's DEFAULT_PACKAGE_NAME is a Rust string slice. The other occurrence is
    # the fully qualified MainActivity class and must retain its original namespace.
    name = UPSTREAM_PACKAGE.encode("ascii")
    require(
        data.count(name) == 2 and data.count(name + b".ui.MainActivity") == 1,
        "unexpected ksud package references",
    )
    return re.sub(re.escape(name) + rb"(?!\.ui\.MainActivity)", package.encode("ascii"), data)


def configure_manager(tree: Path, package: str) -> None:
    # R8 inlines BuildConfig.APPLICATION_ID. Reassemble so the DEX string table
    # and all references are regenerated together.
    replacements = {
        f'"{UPSTREAM_PACKAGE}.fileprovider"': f'"{package}.fileprovider"',
        f'" uninstall --package-name {UPSTREAM_PACKAGE}"': f'" uninstall --package-name {package}"',
    }
    counts = dict.fromkeys(replacements, 0)
    # The official APK cannot upgrade the Helium package. Default the manager
    # check to off in Home and Settings, leaving the user's choice and module
    # checks intact. Both call sites in the pinned DEX share a true constant.
    preference = re.compile(
        r'(const-string (v\d+), "check_update"\s+(?:(?:\.line \d+|const/4 v\d+, 0x1)\s+)*)'
        r"(invoke-interface \{v\d+, \2, (v\d+)\}, Landroid/content/SharedPreferences;"
        r"->getBoolean\(Ljava/lang/String;Z\)Z\s+(?:\.line \d+\s+)*move-result v\d+\b)"
    )
    defaults = 0
    for source in (tree / "smali").rglob("*.smali"):
        text = source.read_text(encoding="utf-8")
        updated = text
        for old, new in replacements.items():
            counts[old] += text.count(old)
            updated = updated.replace(old, new)
        if '"check_update"' in updated:
            updated, changes = preference.subn(
                r"\1const/4 \4, 0x0\n    \3\n    const/4 \4, 0x1", updated
            )
            defaults += changes
        if updated != text:
            source.write_text(updated, encoding="utf-8")
    require(all(n == 1 for n in counts.values()), "unexpected manager application ID references")
    require(defaults == 2, "unexpected manager update preferences")


def assemble(upstream: Path, dex: bytes, package: str, output: Path) -> None:
    # Keep case-distinct resource names in the ZIP, even on a case-insensitive host.
    # Upstream ART profiles are keyed to the old DEX checksum.
    with zipfile.ZipFile(upstream) as source, zipfile.ZipFile(output, "x") as result:
        for entry in source.infolist():
            name = entry.filename
            if name in DEX_PROFILES:
                continue
            data = source.read(entry)
            if name == "classes.dex":
                data = dex
            elif name == "AndroidManifest.xml":
                data = manifest_with_package(data, package)
            elif name == "resources.arsc":
                old = (UPSTREAM_PACKAGE + "\0").encode("utf-16le")
                require(data.count(old) == 1, "unexpected resource package")
                data = data.replace(old, (package + "\0").encode("utf-16le"))
                # Android requires the uncompressed resource table to be word aligned.
                start = result.fp.tell() + 30 + len(name)
                padding = -(start + 6) % 4
                entry.extra = struct.pack("<HHH", 0xD935, padding + 2, 4) + bytes(padding)
            elif name.startswith("lib/") and name.endswith("/libksud.so"):
                data = daemon_with_package(data, package)
            result.writestr(entry, data)
        require(set(result.namelist()) == set(source.namelist()) - DEX_PROFILES, "incomplete APK")


def build(args: argparse.Namespace) -> None:
    pin = ksu_image.read_pin(ksu_image.PIN_PATH, ValueError)
    check_identity(args.identity, pin)
    require(not args.output.exists(), "output already exists")
    with tempfile.TemporaryDirectory(prefix="ksu-manager-") as work:
        root = Path(work)
        upstream = root / "upstream.apk"
        shutil.copyfile(args.upstream, upstream)
        require(
            hashlib.sha256(upstream.read_bytes()).hexdigest() == UPSTREAM_SHA256,
            "unreviewed upstream APK",
        )
        verify_apk(args.apksigner, upstream, UPSTREAM_PACKAGE, UPSTREAM_CERTIFICATE, pin)
        tree = root / "manager"
        tool = ["java", "-jar", args.apktool]
        subprocess.run([*tool, "d", "-r", "-o", tree, upstream], check=True, timeout=240)
        configure_manager(tree, pin.kernelsu_package_name)
        compiled = root / "compiled.apk"
        subprocess.run([*tool, "b", "-o", compiled, tree], check=True, timeout=240)
        unsigned = root / "unsigned.apk"
        with zipfile.ZipFile(compiled) as archive:
            assemble(upstream, archive.read("classes.dex"), pin.kernelsu_package_name, unsigned)
        signed = root / "manager.apk"
        # The built-in driver requires a single APK v2 signing block.
        subprocess.run(
            [
                "java",
                "-jar",
                args.apksigner,
                "sign",
                "--ks",
                args.identity / "manager.p12",
                "--ks-key-alias",
                "helium",
                "--ks-pass",
                f"file:{args.identity / 'password'}",
                "--v1-signing-enabled",
                "false",
                "--v2-signing-enabled",
                "true",
                "--v3-signing-enabled",
                "false",
                "--v4-signing-enabled",
                "false",
                "--out",
                signed,
                unsigned,
            ],
            check=True,
            timeout=90,
        )
        verify_apk(
            args.apksigner, signed, pin.kernelsu_package_name, pin.kernelsu_certificate_sha256, pin
        )
        data = signed.read_bytes()
        with args.output.open("xb") as output:
            output.write(data)
        print(f"LINEAGE24_KERNELSU_APK_SHA256='{hashlib.sha256(data).hexdigest()}'")
        print(f"LINEAGE24_KERNELSU_APK_SIZE={len(data)}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    init = commands.add_parser("init", help="create a new distribution identity once")
    production = commands.add_parser(
        "build", help="sign the pinned upstream manager for this distribution"
    )
    for command in (init, production):
        command.add_argument(
            "--identity", type=Path, required=True, help="private directory outside the checkout"
        )
    production.add_argument(
        "--upstream", type=Path, required=True, help="original KernelSU release APK"
    )
    production.add_argument("--apktool", type=Path, required=True, help="Apktool 3.0.3 JAR")
    production.add_argument("--apksigner", type=Path, required=True, help="Android apksigner JAR")
    production.add_argument(
        "--output", type=Path, required=True, help="new path for the signed APK"
    )
    args = parser.parse_args()
    identity = args.identity.resolve()
    require(
        not identity.is_relative_to(ksu_image.REPO_ROOT),
        "keep the signing identity outside the repository",
    )
    if args.command == "init":
        os.umask(0o077)
        initialize(identity)
    else:
        build(args)


if __name__ == "__main__":
    main()
