"""Build the OmniPhase L2 split deliverables for CivSim:
1. Relocatable platform backend archive (runtime/ + engine/ only) for publisher HTTPS hosting.
2. Updated omniphase-app/wanxiang-app.json pinning the backend archive sha256/treeSha256/bytes.
3. Lightweight frontend store archive (wanxiang-app.json + icon.svg + dist/) for Phases upload.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
import posixpath
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

ROOT = Path(__file__).resolve().parents[1]
APP_DIR = ROOT / "omniphase-app"
MANIFEST_PATH = APP_DIR / "wanxiang-app.json"
DEFAULT_VERSION = "1.4.0"
DEFAULT_PLATFORM = "darwin-arm64"
MAX_BACKEND_FILES = 10_000
MAX_BACKEND_BYTES = 192 << 20
MAX_BACKEND_UNPACKED = 384 << 20

_SEGMENT_RE = re.compile(r"^[a-zA-Z0-9_.+~ -]{1,200}$")
_RESERVED_DEVICE_RE = re.compile(r"^(?:CON|PRN|AUX|NUL|COM[0-9]|LPT[0-9])$", re.I)


def _load_legacy_packager():
    spec = importlib.util.spec_from_file_location(
        "_build_phases_package", Path(__file__).with_name("build-phases-package.py")
    )
    if spec is None or spec.loader is None:
        raise RuntimeError("Unable to load build-phases-package.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def is_valid_local_backend_path(name: str) -> bool:
    """Validate archive member path against OmniPhase phasespackage.ValidLocalBackendFile."""
    if not isinstance(name, str) or len(name) > 512 or not name.startswith(("engine/", "runtime/")):
        return False
    for part in name.split("/"):
        base = part.split(".", 1)[0].strip()
        if (
            not _SEGMENT_RE.fullmatch(part)
            or part.endswith((".", " "))
            or _RESERVED_DEVICE_RE.fullmatch(base)
        ):
            return False
    return True


def _write_deterministic_zip(
    destination: Path,
    entries: list[tuple[str, Path]],
    *,
    executable_paths: set[str] | None = None,
) -> tuple[str, str, int, int]:
    """Write a deterministic zip (no Zip64) and return (zip_sha256, tree_sha256, zip_bytes, unpacked_bytes)."""
    executable_paths = executable_paths or set()
    entries_sorted = sorted(entries, key=lambda item: item[0])
    seen_casefolded: dict[str, str] = {}
    tree = hashlib.sha256()
    unpacked_bytes = 0
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=destination.parent) as stage:
        staged = Path(stage) / destination.name
        with ZipFile(staged, "w", compression=ZIP_DEFLATED, allowZip64=False) as archive:
            for name, source in entries_sorted:
                if source.is_symlink() or not source.is_file():
                    raise ValueError(f"Invalid archive source file: {name} -> {source}")
                # Check case-insensitive collisions across every file and directory prefix.
                cur = name
                while cur and cur != ".":
                    folded = cur.lower()
                    prior = seen_casefolded.get(folded)
                    if prior is not None and prior != cur:
                        raise ValueError(f"Case-insensitive archive path collision: {prior} vs {cur}")
                    seen_casefolded[folded] = cur
                    cur = posixpath.dirname(cur)
                data = source.read_bytes()
                unpacked_bytes += len(data)
                info = ZipInfo(name, (2026, 1, 1, 0, 0, 0))
                info.create_system = 3
                mode = 0o100755 if name in executable_paths else 0o100644
                info.external_attr = mode << 16
                archive.writestr(info, data, compress_type=ZIP_DEFLATED, compresslevel=9)
                tree.update(f"{hashlib.sha256(data).hexdigest()}  {name}\n".encode())
        raw = staged.read_bytes()
        staged.replace(destination)
        return hashlib.sha256(raw).hexdigest(), tree.hexdigest(), len(raw), unpacked_bytes


def build_backend_archive(
    output: Path, version: str, platform_id: str
) -> dict[str, object]:
    """Package runtime/ + engine/ into civsim-backend-<version>-<platform>.zip."""
    packager = _load_legacy_packager()
    files = sorted([*packager.runtime_files(), *packager.engine_files()], key=lambda item: item[0])
    if not 1 <= len(files) <= MAX_BACKEND_FILES:
        raise ValueError(f"Backend archive file count out of range: {len(files)}")
    for name, _ in files:
        if not is_valid_local_backend_path(name):
            raise ValueError(f"Invalid L2 localBackend member path: {name}")

    destination = output / f"civsim-backend-{version}-{platform_id}.zip"
    zip_sha, tree_sha, zip_bytes, unpacked_bytes = _write_deterministic_zip(
        destination,
        files,
        executable_paths={"runtime/bin/python3.12"},
    )
    if not 1 <= zip_bytes <= MAX_BACKEND_BYTES:
        raise ValueError(f"Backend ZIP exceeds 192 MiB limit: {zip_bytes}")
    step = 16 << 20
    max_unpacked = max(64 << 20, ((unpacked_bytes + step - 1) // step) * step)
    if max_unpacked > MAX_BACKEND_UNPACKED:
        raise ValueError(f"Unpacked size exceeds 384 MiB limit: {max_unpacked}")
    return {
        "file": destination.name,
        "path": str(destination),
        "platform": platform_id,
        "version": version,
        "sha256": zip_sha,
        "treeSha256": tree_sha,
        "bytes": zip_bytes,
        "unpackedBytes": unpacked_bytes,
        "maxUnpackedBytes": max_unpacked,
        "files": len(files),
    }


def update_manifest(
    *,
    version: str,
    platform_id: str,
    receipt: dict[str, object],
    urls: list[str],
    write: bool,
) -> dict[str, object]:
    """Build (and optionally write) the v2 L2 wanxiang-app.json manifest."""
    existing = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    manifest = {
        "schemaVersion": 2,
        "id": existing.get("id", "civsim"),
        "name": existing.get("name", "文明灵"),
        "version": version,
        "entry": "index.html",
        "pageContext": True,
        "armoryId": existing.get("armoryId", "research"),
        "heading": existing.get("heading", "文明灵"),
        "description": existing.get(
            "description",
            "选择古代文明，发布政令，读国史与民生变化，随时继续本机的对局。",
        ),
        "actionLabel": existing.get("actionLabel", "进入文明灵"),
        "icon": existing.get("icon", "icon.svg"),
        "slots": ["simulation.interpret@1", "simulation.narrate@1"],
        "bridge": {
            "input": True,
            "slots": True,
        },
        "composer": {
            "voiceInput": True,
        },
        "routing": {
            "aliases": ["CivSim", "历史推演", "治国推演", "王朝推演"],
            "keywords": ["文明演化", "历史模拟", "古代政令", "史官记事", "国势推演", "天工图谱"],
            "examples": [
                "打开文明灵继续本机存档",
                "在文明灵从西周开局推演",
                "问史官当前国势有何隐忧与建议",
            ],
        },
        "localBackend": {
            "protocol": 1,
            "mutatingActions": ["new", "turn", "delete"],
            "platforms": {
                platform_id: {
                    "urls": urls,
                    "sha256": receipt["sha256"],
                    "treeSha256": receipt["treeSha256"],
                    "bytes": receipt["bytes"],
                    "maxUnpackedBytes": receipt["maxUnpackedBytes"],
                    "executable": "runtime/bin/python3.12",
                    "workingDir": "engine",
                    "args": [
                        "-E",
                        "-s",
                        "-B",
                        "-m",
                        "backend.singleplayer",
                        "--database",
                        "${DATA_DIR}/campaigns/${PROJECT_HASH}.sqlite3",
                        "--watch-stdin",
                    ],
                }
            },
        },
    }
    if write:
        MANIFEST_PATH.write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
    return manifest


def _build_frontend_dist():
    pnpm_bin = shutil.which("pnpm")
    if pnpm_bin:
        subprocess.run([pnpm_bin, "--dir", str(APP_DIR), "build"], check=True)
        return
    node_bin = shutil.which("node")
    vite_js = APP_DIR / "node_modules/vite/bin/vite.js"
    if node_bin and vite_js.is_file():
        subprocess.run([node_bin, str(vite_js), "build"], cwd=APP_DIR, check=True)
        return
    raise RuntimeError(
        "Neither pnpm nor node+vite found on PATH; build omniphase-app first or pass --skip-app-build."
    )


def build_app_archive(output: Path, version: str, *, skip_build: bool) -> dict[str, object]:
    """Package lightweight frontend ZIP (wanxiang-app.json + icon.svg + dist/)."""
    if not skip_build:
        _build_frontend_dist()
    dist_dir = APP_DIR / "dist"
    if not (dist_dir / "index.html").is_file():
        raise ValueError("omniphase-app/dist/index.html is missing; run vite build first.")
    entries: list[tuple[str, Path]] = [
        ("wanxiang-app.json", MANIFEST_PATH),
        ("icon.svg", APP_DIR / "icon.svg"),
    ]
    for file in dist_dir.rglob("*"):
        if file.is_file():
            entries.append((file.relative_to(APP_DIR).as_posix(), file))
    destination = output / f"civsim-app-{version}.zip"
    zip_sha, tree_sha, zip_bytes, unpacked_bytes = _write_deterministic_zip(
        destination, entries
    )
    return {
        "file": destination.name,
        "path": str(destination),
        "version": version,
        "sha256": zip_sha,
        "treeSha256": tree_sha,
        "bytes": zip_bytes,
        "unpackedBytes": unpacked_bytes,
        "files": len(entries),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "output",
        nargs="?",
        type=Path,
        default=ROOT / "dist",
        help="Output directory for backend & app zips (default: CivSim/dist)",
    )
    parser.add_argument("--version", default=DEFAULT_VERSION)
    parser.add_argument("--platform", default=DEFAULT_PLATFORM)
    parser.add_argument(
        "--backend-url",
        action="append",
        default=[],
        help="Repeatable public HTTPS mirror URL for the L2 backend zip.",
    )
    parser.add_argument(
        "--skip-app-build",
        action="store_true",
        help="Skip running vite build on omniphase-app.",
    )
    parser.add_argument(
        "--no-write-manifest",
        action="store_true",
        help="Do not update omniphase-app/wanxiang-app.json on disk.",
    )
    opts = parser.parse_args()
    output = opts.output.resolve()
    backend_receipt = build_backend_archive(output, opts.version, opts.platform)
    urls = opts.backend_url or [
        f"https://43.142.4.194/omniagent/beta/darwin/arm64/phases/civsim/{opts.version}/{backend_receipt['file']}"
    ]
    manifest = update_manifest(
        version=opts.version,
        platform_id=opts.platform,
        receipt=backend_receipt,
        urls=urls,
        write=not opts.no_write_manifest,
    )
    (output / f"civsim-backend-{opts.version}-{opts.platform}.manifest.json").write_text(
        json.dumps(manifest["localBackend"], ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    app_receipt = build_app_archive(
        output, opts.version, skip_build=opts.skip_app_build
    )
    print(
        json.dumps(
            {
                "backendArchive": backend_receipt,
                "appArchive": app_receipt,
                "localBackend": manifest["localBackend"],
            },
            ensure_ascii=False,
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
