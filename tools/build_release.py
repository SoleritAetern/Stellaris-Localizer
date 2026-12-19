"""Build and verify an offline Windows x64 release; never publish or overwrite.

Signing uses release_signing's interactive password prompt.
Incomplete work stays in artifacts/.build-*.
"""

import argparse
from importlib import metadata
import json
import os
from pathlib import Path
import platform
import shutil
import struct
import subprocess
import sys
from uuid import uuid4
import zipfile

REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
if str(REPOSITORY_ROOT) not in sys.path:
    sys.path.insert(0, str(REPOSITORY_ROOT))

try:
    from tools import release_signing
    from src import app_info, update_manifest
    from src.update_apply import COMPONENTS, INVENTORY_NAME, MAX_JSON_BYTES, _paths, check_inventory
    from src.update_archive import (BUNDLE_ROOT, EXTRACTION_DIRECTORY, _snapshot, check_owned_tree, extract_update,
                                    remove_owned_tree, validate_archive)
    from src.update_releases import (MANIFEST_NAME, MAX_MANIFEST_BYTES, SIGNATURE_BYTES,
                                     SIGNATURE_NAME, archive_name, parse_version)
    from src.update_storage import plain, plain_chain
except ModuleNotFoundError as error:
    raise SystemExit(f"Missing dependency {error.name}; install requirements-build.txt in the build venv") from None


class BuildError(ValueError):
    pass


def _tree(root):
    """Snapshot program paths with stable filesystem identities."""
    paths = _paths(root)
    return tuple(_snapshot(root, root / name if name else root, directory)
                 for name, directory in [("", True), *sorted(paths.items())])


def _distributable(root):
    """Reject accidental development material in the program payload."""
    blocked = {".git", ".venv", "venv", "tests", "tools", "__pycache__", "src",
               ".dev", "agents.md", "artifacts", "build", "dist"}
    for name in _paths(root):
        parts = Path(name).parts
        if (any(part.casefold() in blocked for part in parts)
                or Path(name).suffix.casefold() in {".py", ".pyw", ".pem", ".key", ".pfx", ".p12",
                                                  ".slproj", ".tmp", ".temp", ".bak", ".log", ".jsonl",
                                                  ".dmp", ".trace", ".orig", ".rej", ".swp", ".swo"}
                or name.endswith("~")):
            raise BuildError(f"Development/private/temporary data in bundle: {name}")


def generate_inventory(bundle, version):
    """Inventory only the freshly collected _internal, including the inventory."""
    internal = Path(bundle) / "_internal"
    paths = _paths(internal)
    if INVENTORY_NAME in paths:
        raise BuildError("Inventory already exists; use a fresh build")
    paths[INVENTORY_NAME] = False
    document = dict(format=1, product=update_manifest.PRODUCT, version=version,
                    paths=[dict(path=name, directory=directory) for name, directory in sorted(paths.items())])
    payload = (json.dumps(document, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    if len(payload) > MAX_JSON_BYTES:
        raise BuildError("Program inventory exceeds the installer limit")
    with (internal / INVENTORY_NAME).open("xb") as stream:
        stream.write(payload)
        stream.flush()
        os.fsync(stream.fileno())
    check_inventory(internal, version)


def create_archive(bundle, destination, inventory):
    """A real ZIP with stable order, timestamps, attributes and one bundle root."""
    check_owned_tree(bundle, inventory)
    with Path(destination).open("xb") as output, zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED,
                                                                compresslevel=9) as archive:
        for item in sorted(inventory, key=lambda row: row.path):
            name = BUNDLE_ROOT + ("/" + item.path if item.path else "") + ("/" if item.directory else "")
            info = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
            info.create_system = 3
            info.external_attr = ((0o40755 << 16) | 0x10) if item.directory else (0o100644 << 16)
            info.compress_type = zipfile.ZIP_DEFLATED
            if item.directory:
                archive.writestr(info, b"")
            else:
                info.file_size = item.size
                with (bundle / item.path).open("rb") as source, archive.open(info, "w") as target:
                    shutil.copyfileobj(source, target, 1024 * 1024)
    check_owned_tree(bundle, inventory)
    # Validate ZIP structure before requesting the signing password.
    with zipfile.ZipFile(destination) as archive:
        validate_archive(archive)


def verify_release(directory, version, workspace):
    """Read the exact signed bytes and extract with the runtime's own checks."""
    directory = Path(directory)
    expected = {BUNDLE_ROOT, archive_name(parse_version(version)), MANIFEST_NAME, SIGNATURE_NAME}
    if {item.name for item in directory.iterdir()} != expected:
        raise BuildError("Unexpected release files")
    plain(directory / MANIFEST_NAME)
    plain(directory / SIGNATURE_NAME)
    with (directory / MANIFEST_NAME).open("rb") as stream:
        payload = stream.read(MAX_MANIFEST_BYTES + 1)
    with (directory / SIGNATURE_NAME).open("rb") as stream:
        signature = stream.read(SIGNATURE_BYTES + 1)
    manifest = update_manifest.verify_signed_manifest(payload, signature)
    if str(manifest.version) != version or manifest.archive.name != archive_name(parse_version(version)):
        raise BuildError("Signed release version/name mismatch")
    extracted = extract_update(directory / manifest.archive.name, manifest, workspace,
                               archive_directory=directory)
    try:
        check_inventory(extracted.directory / "_internal", version)
    finally:
        remove_owned_tree(Path(workspace) / EXTRACTION_DIRECTORY, extracted.inventory)


def prepare_release(bundle, directory, private_key, workspace):
    """Finish a freshly collected portable bundle."""
    version = str(parse_version(app_info.APP_VERSION))
    bundle, directory = Path(bundle), Path(directory)
    plain_chain(bundle)
    if {item.name for item in bundle.iterdir()} != set(COMPONENTS):
        raise BuildError("Portable bundle must contain exactly the three program components")
    for component in COMPONENTS:
        plain(bundle / component, directory=component == "_internal")
    _distributable(bundle)
    generate_inventory(bundle, version)
    inventory = _tree(bundle)
    archive = directory / archive_name(parse_version(version))
    create_archive(bundle, archive, inventory)
    release_signing.sign_release(archive, private_key, directory)
    verify_release(directory, version, workspace)
    check_owned_tree(bundle, inventory)


def _requirements(path):
    """Check the pinned build/runtime dependencies; never install implicitly."""
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("-r "):
            _requirements(path.parent / line[3:].strip())
            continue
        name, version = line.split("==")
        if metadata.version(name) != version:
            raise BuildError(f"Expected {line}; install requirements-build.txt in the build venv")


def preflight(private_key, output_root):
    if sys.platform != "win32" or struct.calcsize("P") != 8 or platform.machine().casefold() not in {"amd64", "x86_64"}:
        raise BuildError("Builds require Windows x64 and 64-bit x64 Python")
    _requirements(REPOSITORY_ROOT / "requirements-build.txt")
    update_manifest.trusted_public_key_bytes()
    key = release_signing._private_key_path(Path(private_key))
    plain(key)
    output = Path(os.path.abspath(output_root))
    plain_chain(output)
    output = output.resolve()
    forbidden = [REPOSITORY_ROOT / name for name in ("dist", "src", "assets", "tools", "tests", ".git", ".venv", "build")]
    if (REPOSITORY_ROOT.is_relative_to(output) or any(output.is_relative_to(path) for path in forbidden)
            or key.is_relative_to(output)):
        raise BuildError("Choose a separate artifact directory outside sources, dist and private keys")
    for resource in ("assets/icons/app.ico", "assets/translations/stellaris_localizer_en.qm",
                     "assets/dictionaries/ru_RU/ru_RU.aff", "assets/dictionaries/ru_RU/ru_RU.dic"):
        plain(REPOSITORY_ROOT / resource)
    _distributable(REPOSITORY_ROOT / "assets")
    return key, output


def build_release(private_key, output_root):
    key, output = preflight(private_key, output_root)
    version = str(parse_version(app_info.APP_VERSION))
    if version != app_info.APP_VERSION:
        raise BuildError("APP_VERSION must be a canonical release version")
    output.mkdir(parents=True, exist_ok=True)
    destination = output / version
    if destination.exists() or destination.is_symlink():
        raise BuildError(f"Release already exists; refusing to overwrite: {destination}")
    staging = output / (".build-" + version + "-" + uuid4().hex)
    staging.mkdir()
    try:
        print(f"Building {version}; incomplete workspace: {staging}", flush=True)
        # PyInstaller uses a fresh workspace; existing dist/build output stays untouched.
        subprocess.run([sys.executable, "-m", "PyInstaller", "--noconfirm", "--clean",
                        "--distpath", str(staging / "dist"), "--workpath", str(staging / "work"),
                        str(REPOSITORY_ROOT / "Stellaris Localizer.spec")],
                       cwd=REPOSITORY_ROOT, check=True)
        release = staging / "release"
        release.mkdir()
        bundle = release / BUNDLE_ROOT
        (staging / "dist" / BUNDLE_ROOT).rename(bundle)
        (staging / "dist" / "Updater.exe").rename(bundle / "Updater.exe")
        workspace = staging / "verify"
        workspace.mkdir()
        prepare_release(bundle, release, key, workspace)
        # Windows rename never replaces an existing directory, including one
        # created by a competing invocation after the initial existence check.
        release.rename(destination)
    except BaseException:
        print(f"Release NOT completed. Incomplete files retained in: {staging}", file=sys.stderr)
        raise
    print(f"Verified portable bundle: {destination / BUNDLE_ROOT}")
    print(f"Publication files: {destination / archive_name(parse_version(version))}, {MANIFEST_NAME}, {SIGNATURE_NAME}")
    print(f"Build intermediates retained separately: {staging}")
    return destination


def main(argv=None):
    parser = argparse.ArgumentParser(description="Build Windows x64 portable release and sign interactively")
    parser.add_argument("--private-key", required=True, type=Path, help="Existing encrypted PEM outside Git checkouts")
    parser.add_argument("--output-dir", type=Path, default=REPOSITORY_ROOT / "artifacts")
    args = parser.parse_args(argv)
    try:
        build_release(args.private_key, args.output_dir)
        return 0
    except (OSError, ValueError, metadata.PackageNotFoundError, subprocess.CalledProcessError) as error:
        print(f"Error: {error}", file=sys.stderr)
    except (EOFError, KeyboardInterrupt):
        print("Release preparation cancelled", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
