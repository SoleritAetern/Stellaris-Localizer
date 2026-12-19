"""GitHub release metadata and selection; standard library only, no Qt or IO.

Archive hashes are unverified GitHub metadata, never proof of authenticity.
The product's beta label does not participate in numeric version ordering.
"""

from dataclasses import dataclass
from datetime import datetime
from enum import Enum
import json
import re
from typing import Iterable
from urllib.parse import parse_qs, urlsplit

from .app_info import APP_VERSION, GITHUB_RELEASES_API_URL


_NUMBER = r"(0|[1-9][0-9]*)"
_VERSION = re.compile(rf"v?{_NUMBER}\.{_NUMBER}\.{_NUMBER}(?:-beta| beta)?", re.ASCII)
_DIGEST = re.compile(r"sha256:([0-9a-fA-F]{64})", re.ASCII)
MANIFEST_NAME = "update.json"
SIGNATURE_NAME = "update.json.sig"
MAX_MANIFEST_BYTES = 16 * 1024
SIGNATURE_BYTES = 64


@dataclass(frozen=True, order=True)
class Version:
    major: int
    minor: int
    patch: int

    def __post_init__(self):
        if any(type(value) is not int or value < 0 for value in (self.major, self.minor, self.patch)):
            raise ValueError("Version components must be non-negative integers")

    def __str__(self):
        return f"{self.major}.{self.minor}.{self.patch}"


def parse_version(value: str) -> Version:
    """Accept numeric versions with optional v prefix and beta suffix."""
    match = _VERSION.fullmatch(value) if isinstance(value, str) and len(value) <= 64 else None
    if match is None:
        raise ValueError("Unsupported application version")
    return Version(*(int(part) for part in match.groups()))


def archive_name(version: Version) -> str:
    return f"Stellaris-Localizer-{version}-win-x64.zip"


@dataclass(frozen=True)
class BinaryArchive:
    name: str
    download_url: str
    size_bytes: int
    sha256: str | None = None  # Metadata only; no archive has been downloaded/verified.


@dataclass(frozen=True)
class ReleaseFile:
    name: str
    download_url: str
    size_bytes: int


@dataclass(frozen=True)
class ReleaseInfo:
    version: Version
    tag: str
    name: str
    body: str
    published_at: datetime
    html_url: str
    prerelease: bool
    archive: BinaryArchive | None = None
    manifest: ReleaseFile | None = None
    signature: ReleaseFile | None = None

    @property
    def has_update_bundle(self) -> bool:
        # Candidate metadata requires verify_manifest() authentication of the downloaded bytes.
        return self.archive is not None and self.manifest is not None and self.signature is not None


class UpdateStatus(str, Enum):
    AVAILABLE = "available"
    UP_TO_DATE = "up_to_date"
    NO_COMPATIBLE_UPDATE = "no_compatible_update"
    ERROR = "error"
    CANCELLED = "cancelled"


@dataclass(frozen=True)
class UpdateDiagnostic:
    code: str  # Stable message key; presentation/localization belongs to the caller.
    detail: str = ""
    http_status: int | None = None
    network_error: int | None = None
    retry_after: str | None = None
    rate_limit_reset: str | None = None


@dataclass(frozen=True)
class UpdateCheckResult:
    status: UpdateStatus
    current_version: Version
    reason: str = ""
    releases: tuple[ReleaseInfo, ...] = ()  # Includes releases without a compatible archive.
    latest_compatible: ReleaseInfo | None = None
    installed_release: ReleaseInfo | None = None
    changelog: tuple[ReleaseInfo, ...] = ()
    diagnostic: UpdateDiagnostic | None = None

    @property
    def update(self) -> ReleaseInfo | None:
        return self.latest_compatible if self.status == UpdateStatus.AVAILABLE else None


class ReleaseDataError(ValueError):
    def __init__(self, code: str, detail: str):
        super().__init__(detail)
        self.diagnostic = UpdateDiagnostic(code, detail)


def _https_url(value):
    if not isinstance(value, str) or not value or any(char.isspace() or ord(char) < 32 for char in value):
        return False
    try:
        url = urlsplit(value)
        return (url.scheme == "https" and bool(url.hostname) and url.port in (None, 443)
                and url.username is None and url.password is None and not url.fragment)
    except ValueError:
        return False


def _archive(assets: list, version: Version) -> BinaryArchive | None:
    candidates = []
    for asset in assets:
        if not isinstance(asset, dict) or not isinstance(asset.get("name"), str):
            raise ReleaseDataError("invalid_response", "Expected an asset object with a name")
        if asset["name"] != archive_name(version):
            continue
        size, url = asset.get("size"), asset.get("browser_download_url")
        if (asset.get("state") != "uploaded" or type(size) is not int or size <= 0
                or not _https_url(url)):
            continue
        digest = asset.get("digest")
        match = _DIGEST.fullmatch(digest) if isinstance(digest, str) else None
        candidates.append(BinaryArchive(asset["name"], url, size, match[1].lower() if match else None))
    # Ambiguous assets must not become an install candidate.
    return candidates[0] if len(candidates) == 1 else None


def _release_file(assets: list, name: str) -> ReleaseFile | None:
    candidates = []
    for asset in assets:
        if asset.get("name") != name:
            continue
        size, url = asset.get("size"), asset.get("browser_download_url")
        if asset.get("state") != "uploaded" or type(size) is not int or not _https_url(url):
            continue
        if ((name == MANIFEST_NAME and 0 < size <= MAX_MANIFEST_BYTES)
                or (name == SIGNATURE_NAME and size == SIGNATURE_BYTES)):
            candidates.append(ReleaseFile(name, url, size))
    return candidates[0] if len(candidates) == 1 else None


def parse_release_page(payload: bytes | str) -> tuple[ReleaseInfo, ...]:
    """Decode one API page. Unsupported tags/drafts are skipped; malformed data fails."""
    try:
        document = json.loads(payload)
    except (ValueError, UnicodeError, RecursionError) as error:
        raise ReleaseDataError("invalid_json", str(error)[:240]) from error
    if not isinstance(document, list):
        raise ReleaseDataError("invalid_response", "Expected a release array")
    releases = []
    for item in document:
        if not isinstance(item, dict) or type(item.get("draft")) is not bool:
            raise ReleaseDataError("invalid_response", "Expected a release object with a draft flag")
        if item["draft"]:
            continue
        tag = item.get("tag_name")
        if not isinstance(tag, str):
            raise ReleaseDataError("invalid_response", "Expected a release tag")
        try:
            version = parse_version(tag)
        except ValueError:
            continue
        if "published_at" not in item:
            raise ReleaseDataError("invalid_response", "Missing publication date")
        if item["published_at"] is None:
            continue  # Not published, even if an inconsistent response says draft=false.
        try:
            published = datetime.fromisoformat(item["published_at"])
            if published.tzinfo is None:
                raise ValueError("Publication date has no timezone")
        except (ValueError, TypeError) as error:
            raise ReleaseDataError("invalid_response", "Invalid publication date") from error
        name, body = item.get("name"), item.get("body")
        if (name is not None and not isinstance(name, str)) or (body is not None and not isinstance(body, str)):
            raise ReleaseDataError("invalid_response", "Invalid release name or notes")
        if (type(item.get("prerelease")) is not bool or not _https_url(item.get("html_url"))
                or not isinstance(item.get("assets"), list)):
            raise ReleaseDataError("invalid_response", "Invalid release flags, URL or assets")
        assets = item["assets"]
        archive = _archive(assets, version)
        releases.append(ReleaseInfo(version, tag, name or tag, body or "", published,
                                    item["html_url"], item["prerelease"], archive,
                                    _release_file(assets, MANIFEST_NAME), _release_file(assets, SIGNATURE_NAME)))
    return tuple(releases)


def select_update(releases: Iterable[ReleaseInfo], current_version: str | Version = APP_VERSION) -> UpdateCheckResult:
    """Select numerically, independently of API ordering and publication dates."""
    current = parse_version(current_version) if isinstance(current_version, str) else current_version
    # Compatible/canonical representations win ties, never a beta/stable channel rule.
    ordered = sorted(releases, key=lambda release: (
        release.version, release.has_update_bundle, release.tag == f"v{release.version}",
        release.published_at, release.tag), reverse=True)
    unique = {}
    for release in ordered:
        unique.setdefault(release.tag, release)
    ordered = tuple(unique.values())
    latest = next((release for release in ordered if release.has_update_bundle), None)
    installed = next((release for release in ordered if release.version == current), None)
    changelog = tuple(release for release in ordered if latest is not None
                      and current < release.version <= latest.version)
    if latest is not None and latest.version > current:
        status, reason = UpdateStatus.AVAILABLE, "newer_compatible_release"
    elif any(release.version > current for release in ordered):
        status, reason = UpdateStatus.NO_COMPATIBLE_UPDATE, "newer_releases_without_bundle"
    else:
        status = UpdateStatus.UP_TO_DATE
        reason = "no_releases" if not ordered else "no_newer_release"
    return UpdateCheckResult(status, current, reason, ordered, latest, installed, changelog)


def next_release_page(link_header: str, current_page: int, per_page: int = 100) -> int | None:
    """Read Link pagination, but never follow a server-supplied arbitrary URL.

GitHub may use either the named repository or its numeric repository ID in
links. Only the next page number is used; the service rebuilds the fixed URL.
"""
    if not link_header:
        return None
    next_pages = []
    for entry in link_header.split(","):
        match = re.fullmatch(r'\s*<([^<>]+)>\s*;\s*rel="?([a-z ]+)"?\s*', entry)
        if match is None:
            raise ReleaseDataError("invalid_pagination", "Malformed Link header")
        if "next" not in match[2].split():
            continue
        url = urlsplit(match[1]) if _https_url(match[1]) else None
        expected_path = urlsplit(GITHUB_RELEASES_API_URL).path
        if (url is None or url.hostname != "api.github.com" or not (
                url.path == expected_path or re.fullmatch(r"/repositories/[0-9]+/releases", url.path))):
            raise ReleaseDataError("invalid_pagination", "Unexpected next-page endpoint")
        query = parse_qs(url.query, keep_blank_values=True)
        if (set(query) - {"page", "per_page"} or query.get("page") != [str(current_page + 1)]
                or query.get("per_page", [str(per_page)]) != [str(per_page)]):
            raise ReleaseDataError("invalid_pagination", "Unexpected next-page parameters")
        next_pages.append(current_page + 1)
    if len(next_pages) > 1:
        raise ReleaseDataError("invalid_pagination", "Multiple next-page links")
    return next_pages[0] if next_pages else None
