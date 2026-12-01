"""Pinned-key Ed25519 verification and strict v1 manifests. No Qt, network or IO.

The public verification helpers authenticate the exact UTF-8 payload before
parsing any JSON. No runtime key override exists.
"""

from dataclasses import dataclass
import json
import re

from cryptography.exceptions import InvalidSignature, UnsupportedAlgorithm
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from .update_releases import (
    MANIFEST_NAME, MAX_MANIFEST_BYTES, SIGNATURE_BYTES, SIGNATURE_NAME,
    BinaryArchive, ReleaseFile, ReleaseInfo, UpdateDiagnostic, Version, archive_name, parse_version,
)


# Trust is pinned in source, never supplied by settings or release assets.
TRUSTED_PUBLIC_KEY: bytes | None = bytes.fromhex(
    "e31b18fa001d81834855f56a2c2b67bcc6bde102f23ba35110750abda1f44c83"
)

MANIFEST_VERSION = 1
PRODUCT = "StellarisLocalizer"
PLATFORM = "windows"
ARCHITECTURE = "x64"
UPDATER_PROTOCOL = 1


class ManifestError(ValueError):
    def __init__(self, code: str, detail: str):
        super().__init__(detail)
        self.diagnostic = UpdateDiagnostic(code, detail)


@dataclass(frozen=True)
class ManifestArchive:
    name: str
    size_bytes: int
    sha256: str


@dataclass(frozen=True)
class UpdateManifest:
    version: Version
    archive: ManifestArchive
    manifest_version: int = MANIFEST_VERSION
    product: str = PRODUCT
    platform: str = PLATFORM
    architecture: str = ARCHITECTURE
    updater_protocol: int = UPDATER_PROTOCOL


def trusted_public_key_bytes() -> bytes:
    """Return only the source-pinned raw key, or fail closed before doing work."""
    if TRUSTED_PUBLIC_KEY is None:
        raise ManifestError("trusted_key_missing", "No release verification key is pinned")
    if type(TRUSTED_PUBLIC_KEY) is not bytes or len(TRUSTED_PUBLIC_KEY) != 32:
        raise ManifestError("invalid_trusted_key", "The pinned Ed25519 key must contain 32 bytes")
    return TRUSTED_PUBLIC_KEY


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ManifestError("invalid_manifest", "Duplicate JSON key")
        result[key] = value
    return result


def _invalid_constant(value):
    raise ManifestError("invalid_manifest", "Non-finite JSON numbers are not allowed")


def _parse_authenticated(payload: bytes) -> UpdateManifest:
    try:
        document = json.loads(payload.decode("utf-8"), object_pairs_hook=_unique_object,
                              parse_constant=_invalid_constant)
    except (ValueError, UnicodeError, RecursionError) as error:
        if isinstance(error, ManifestError):
            raise
        raise ManifestError("invalid_manifest", "Expected a UTF-8 JSON manifest") from error
    fields = {"manifest_version", "product", "version", "platform", "architecture", "updater_protocol", "archive"}
    if type(document) is not dict or set(document) != fields:
        raise ManifestError("invalid_manifest", "Unexpected or missing manifest fields")
    for name, expected in (("manifest_version", MANIFEST_VERSION), ("product", PRODUCT),
                           ("platform", PLATFORM), ("architecture", ARCHITECTURE),
                           ("updater_protocol", UPDATER_PROTOCOL)):
        if type(document[name]) is not type(expected):
            raise ManifestError("invalid_manifest", "Invalid manifest field type")
        if document[name] != expected:
            raise ManifestError("incompatible_manifest", "Unsupported manifest contract")
    value = document["version"]
    try:
        version = parse_version(value)
    except ValueError as error:
        raise ManifestError("invalid_manifest", "Invalid manifest version") from error
    if str(version) != value:
        raise ManifestError("invalid_manifest", "Manifest version must be canonical MAJOR.MINOR.PATCH")
    archive = document["archive"]
    if type(archive) is not dict or set(archive) != {"name", "size", "sha256"}:
        raise ManifestError("invalid_manifest", "Unexpected or missing archive fields")
    if type(archive["name"]) is not str or archive["name"] != archive_name(version):
        raise ManifestError("invalid_manifest", "Archive name does not match the manifest version")
    if type(archive["size"]) is not int or archive["size"] <= 0:
        raise ManifestError("invalid_manifest", "Archive size must be a positive integer")
    digest = archive["sha256"]
    if type(digest) is not str or re.fullmatch(r"[0-9a-fA-F]{64}", digest, re.ASCII) is None:
        raise ManifestError("invalid_manifest", "Invalid archive SHA-256")
    return UpdateManifest(version, ManifestArchive(archive["name"], archive["size"], digest.lower()))


def verify_signed_manifest(payload: bytes, signature: bytes) -> UpdateManifest:
    """Authenticate the exact bytes with the source-pinned key; no release API needed."""
    key = trusted_public_key_bytes()
    if type(payload) is not bytes or not 0 < len(payload) <= MAX_MANIFEST_BYTES:
        raise ManifestError("manifest_size", "Manifest exceeds input limits or is not bytes")
    if type(signature) is not bytes or len(signature) != SIGNATURE_BYTES:
        raise ManifestError("invalid_signature", "An Ed25519 signature must contain 64 bytes")
    try:
        Ed25519PublicKey.from_public_bytes(key).verify(signature, payload)
    except InvalidSignature as error:
        raise ManifestError("invalid_signature", "Manifest signature verification failed") from error
    except (ValueError, UnsupportedAlgorithm) as error:
        raise ManifestError("verification_unavailable", "Ed25519 verification is unavailable") from error
    return _parse_authenticated(payload)


def verify_manifest(payload: bytes, signature: bytes, release: ReleaseInfo) -> UpdateManifest:
    """Authenticate first, then require agreement with the selected GitHub release."""
    manifest = verify_signed_manifest(payload, signature)
    if not isinstance(release, ReleaseInfo) or not release.has_update_bundle:
        raise ManifestError("release_mismatch", "The selected release has no complete update bundle")
    if (not isinstance(release.archive, BinaryArchive) or not isinstance(release.manifest, ReleaseFile)
            or not isinstance(release.signature, ReleaseFile)):
        raise ManifestError("release_mismatch", "Invalid release file metadata")
    try:
        tag_version = parse_version(release.tag)
    except ValueError as error:
        raise ManifestError("release_mismatch", "Invalid selected release tag") from error
    archive = release.archive
    if archive.sha256 is not None and (type(archive.sha256) is not str
            or re.fullmatch(r"[0-9a-fA-F]{64}", archive.sha256, re.ASCII) is None):
        raise ManifestError("release_mismatch", "Invalid release archive digest metadata")
    if (manifest.version != release.version or tag_version != release.version
            or manifest.archive.name != archive.name or manifest.archive.size_bytes != archive.size_bytes
            or (archive.sha256 is not None and manifest.archive.sha256 != archive.sha256.lower())
            or release.manifest.name != MANIFEST_NAME or release.manifest.size_bytes != len(payload)
            or release.signature.name != SIGNATURE_NAME or release.signature.size_bytes != SIGNATURE_BYTES):
        raise ManifestError("release_mismatch", "Manifest and GitHub release metadata do not agree")
    return manifest
