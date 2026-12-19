"""Offline release signing. Passwords are terminal-only; keys stay outside checkouts.

Usage from the repository root:
  python tools/release_signing.py generate-key --private-key <external-path.pem>
  python tools/release_signing.py sign --archive <ZIP> --private-key <external-path.pem>

The default output directory is the ZIP's parent. Existing outputs are never
overwritten. This tool does not build, extract, upload or validate ZIP paths.
"""

import argparse
from contextlib import ExitStack
from datetime import datetime, timezone
import getpass
import hashlib
import hmac
import json
import os
from pathlib import Path
import sys
import warnings
import zipfile

# The tool is usable from any working directory, without importing Qt/the GUI.
REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
if str(REPOSITORY_ROOT) not in sys.path:
    sys.path.insert(0, str(REPOSITORY_ROOT))

from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from src import app_info, update_manifest
from src.update_releases import (
    MANIFEST_NAME, SIGNATURE_BYTES, SIGNATURE_NAME, BinaryArchive, ReleaseFile,
    ReleaseInfo, archive_name, parse_version,
)


MAX_PRIVATE_KEY_BYTES = 16 * 1024


class SigningError(ValueError):
    pass


def _private_key_path(value: Path) -> Path:
    lexical = Path(os.path.abspath(value))
    if lexical.is_symlink():
        raise SigningError("Private-key paths must not be symbolic links")
    resolved = lexical.resolve()
    if lexical.is_relative_to(REPOSITORY_ROOT) or resolved.is_relative_to(REPOSITORY_ROOT):
        raise SigningError("Private keys must be outside the Stellaris Localizer repository")
    for parent in resolved.parents:
        if (parent / ".git").exists():
            raise SigningError("Private keys must be outside all Git checkouts")
        if parent.name.casefold() == "_internal" or (parent / "Stellaris Localizer.exe").exists():
            raise SigningError("Private keys must be outside application bundles")
    if not resolved.parent.is_dir():
        raise SigningError("Create a separate private-key directory first")
    return resolved


def _password(*, confirm: bool) -> bytes:
    # getpass must not silently fall back to echoed stdin in build pipelines.
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            password = getpass.getpass("Private key password: ")
            if confirm and password != getpass.getpass("Confirm password: "):
                raise SigningError("Passwords do not match")
    except getpass.GetPassWarning as error:
        raise SigningError("Secure password input requires an interactive terminal") from error
    encoded = password.encode("utf-8")
    if not 0 < len(encoded) <= 1023:
        raise SigningError("Use a non-empty password of at most 1023 UTF-8 bytes")
    return encoded


def generate_key(private_key_path: Path) -> bytes:
    """Interactively create an encrypted PKCS8 key; return its raw public key."""
    path = _private_key_path(private_key_path)
    if path.exists() or path.is_symlink():
        raise SigningError("Private key already exists; refusing to overwrite it")
    password = _password(confirm=True)
    key = Ed25519PrivateKey.generate()
    encrypted = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                  serialization.BestAvailableEncryption(password))
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600)
    try:
        with os.fdopen(descriptor, "wb") as output:
            output.write(encrypted)
            output.flush()
            os.fsync(output.fileno())
    except BaseException:
        path.unlink(missing_ok=True)
        raise
    return key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)


def _load_private_key(path: Path) -> Ed25519PrivateKey:
    with path.open("rb") as stream:
        data = stream.read(MAX_PRIVATE_KEY_BYTES + 1)
    if len(data) > MAX_PRIVATE_KEY_BYTES or not data.startswith(b"-----BEGIN ENCRYPTED PRIVATE KEY-----\n"):
        # Accept CRLF PEM headers; reject unencrypted or non-Ed25519 keys.
        if len(data) > MAX_PRIVATE_KEY_BYTES or not data.startswith(b"-----BEGIN ENCRYPTED PRIVATE KEY-----\r\n"):
            raise SigningError("Expected a size-limited encrypted PEM/PKCS8 private key")
    try:
        key = serialization.load_pem_private_key(data, password=_password(confirm=False))
    except (ValueError, TypeError, UnsupportedAlgorithm) as error:
        raise SigningError("Cannot decrypt an Ed25519 private key with the supplied password") from error
    if not isinstance(key, Ed25519PrivateKey):
        raise SigningError("The private key must use Ed25519")
    return key


def _fingerprint(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def _hash_zip(path: Path) -> tuple[int, str, tuple]:
    with path.open("rb") as stream:
        before = os.fstat(stream.fileno())
        if stream.read(4) not in (b"PK\x03\x04", b"PK\x05\x06"):
            raise SigningError("The archive must be a real ZIP, not a renamed RAR/EXE")
        try:
            # Validate the container, without extracting/decompressing anything.
            with zipfile.ZipFile(stream):
                pass
        except (zipfile.BadZipFile, ValueError) as error:
            raise SigningError("Invalid ZIP container") from error
        stream.seek(0)
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
        after = os.fstat(stream.fileno())
    if _fingerprint(before) != _fingerprint(after) or _fingerprint(after) != _fingerprint(path.stat()):
        raise SigningError("The archive changed while it was being hashed")
    return after.st_size, digest, _fingerprint(after)


def _expected_release(version, size, digest, manifest_size):
    # Local metadata for the same strict verifier the application will use.
    # These fixed placeholders are never serialized into update.json.
    return ReleaseInfo(
        version, f"v{version}", "", "", datetime.now(timezone.utc), app_info.GITHUB_URL, True,
        BinaryArchive(archive_name(version), app_info.GITHUB_URL, size, digest),
        ReleaseFile(MANIFEST_NAME, app_info.GITHUB_URL, manifest_size),
        ReleaseFile(SIGNATURE_NAME, app_info.GITHUB_URL, SIGNATURE_BYTES))


def sign_release(archive_path: Path, private_key_path: Path, output_directory: Path | None = None) -> tuple[Path, Path]:
    """Sign the current app_info version after checking the source-pinned key."""
    pinned = update_manifest.trusted_public_key_bytes()
    version = parse_version(app_info.APP_VERSION)
    archive_path = Path(archive_path).resolve(strict=True)
    if archive_path.name != archive_name(version) or not archive_path.is_file():
        raise SigningError("ZIP filename must match the current app_info.APP_VERSION and Windows x64 contract")
    output_directory = Path(output_directory).resolve(strict=True) if output_directory is not None else archive_path.parent
    if not output_directory.is_dir():
        raise SigningError("The output directory must already exist")
    paths = output_directory / MANIFEST_NAME, output_directory / SIGNATURE_NAME
    if any(path.exists() or path.is_symlink() for path in paths):
        raise SigningError("Manifest/signature already exist; refusing to overwrite release files")
    private_key_path = _private_key_path(private_key_path)
    if any(private_key_path.is_relative_to(directory) for directory in (archive_path.parent, output_directory)):
        raise SigningError("Keep private keys separate from release artifact directories")
    key = _load_private_key(private_key_path)
    public = key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    if not hmac.compare_digest(public, pinned):
        raise SigningError("Private key does not match the application's pinned public key")
    size, digest, fingerprint = _hash_zip(archive_path)
    document = {
        "manifest_version": update_manifest.MANIFEST_VERSION,
        "product": update_manifest.PRODUCT,
        "version": str(version),
        "platform": update_manifest.PLATFORM,
        "architecture": update_manifest.ARCHITECTURE,
        "updater_protocol": update_manifest.UPDATER_PROTOCOL,
        "archive": {"name": archive_path.name, "size": size, "sha256": digest},
    }
    payload = (json.dumps(document, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode("utf-8")
    signature = key.sign(payload)
    release = _expected_release(version, size, digest, len(payload))
    update_manifest.verify_manifest(payload, signature, release)
    if _fingerprint(archive_path.stat()) != fingerprint:
        raise SigningError("The archive changed before publication")
    created = []
    try:
        with ExitStack() as stack:
            outputs = []
            for path in paths:
                output = stack.enter_context(path.open("xb"))
                created.append((path, os.fstat(output.fileno())))
                outputs.append(output)
            for output, data in zip(outputs, (payload, signature)):
                output.write(data)
                output.flush()
                os.fsync(output.fileno())
        # Verify the exact bytes read back, not a reserialized JSON document.
        with paths[0].open("rb") as manifest_input, paths[1].open("rb") as signature_input:
            update_manifest.verify_manifest(manifest_input.read(update_manifest.MAX_MANIFEST_BYTES + 1),
                                             signature_input.read(SIGNATURE_BYTES + 1), release)
    except BaseException:
        for path, owned in reversed(created):
            if path.exists() and (path.stat().st_dev, path.stat().st_ino) == (owned.st_dev, owned.st_ino):
                path.unlink()
        raise
    return paths


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Offline Ed25519 release signing (interactive passwords only)")
    commands = parser.add_subparsers(dest="operation", required=True)
    generate = commands.add_parser("generate-key", help="Generate an encrypted key outside Git checkouts")
    generate.add_argument("--private-key", type=Path, required=True)
    sign = commands.add_parser("sign", help="Sign a ready ZIP for the current application version")
    sign.add_argument("--archive", type=Path, required=True)
    sign.add_argument("--private-key", type=Path, required=True)
    sign.add_argument("--output-dir", type=Path)
    args = parser.parse_args(argv)
    try:
        if args.operation == "generate-key":
            public = generate_key(args.private_key)
            print("Encrypted key created. Pin this public key in src/update_manifest.py:")
            print(f'TRUSTED_PUBLIC_KEY = bytes.fromhex("{public.hex()}")')
        else:
            manifest, signature = sign_release(args.archive, args.private_key, args.output_dir)
            print(f"Verified release metadata written: {manifest.name}, {signature.name}")
        return 0
    except (SigningError, update_manifest.ManifestError) as error:
        print(f"Error: {error}", file=sys.stderr)
    except OSError:
        print("Error: file operation failed; check paths, permissions and existing files", file=sys.stderr)
    except (EOFError, KeyboardInterrupt):
        print("Signing cancelled", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
