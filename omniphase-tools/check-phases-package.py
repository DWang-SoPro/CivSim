"""Exercise a locally built Phases package (legacy or L2 split) after relocation."""
import argparse
import hashlib
import json
import secrets
import select
import subprocess
import tempfile
import urllib.request
import zipfile
from contextlib import contextmanager
from pathlib import Path


@contextmanager
def start_engine(root, sandbox, *, use_l2_env=True):
    python = root / "runtime/bin/python3.12"
    engine = root / "engine"
    token = secrets.token_hex(32)
    token_env = "WANXIANG_LOCAL_BACKEND_TOKEN" if use_l2_env else "CIVSIM_LOCAL_TOKEN"
    env = {token_env: token, "PYTHON_DOTENV_DISABLED": "1", "HOME": str(sandbox)}
    flags = [str(python), "-E", "-s", "-B"]
    # sys.exec_prefix can silently fall back to the build machine if lib-dynload is missing.
    probe = (
        "import sys, backend.singleplayer, fastapi, sqlite3; "
        "print(sys.prefix,sys.exec_prefix,fastapi.__file__,sqlite3.__file__,backend.singleplayer.__file__,sep='\\n')"
    )
    imports = subprocess.check_output(
        [*flags, "-c", probe], cwd=engine, env=env, text=True, timeout=20
    )
    if not all(Path(path).resolve().is_relative_to(root) for path in imports.splitlines()):
        raise RuntimeError(
            "The interpreter imported a dependency from outside the relocated package."
        )
    database = sandbox / "profile/campaigns/test.sqlite3"
    args = [*flags, "-m", "backend.singleplayer", "--database", str(database), "--watch-stdin"]
    with subprocess.Popen(
        args,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        cwd=engine,
        env=env,
        text=True,
    ) as engine_process:
        try:
            if not select.select([engine_process.stdout], [], [], 20)[0]:
                raise TimeoutError("The bundled game engine did not start.")
            ready = engine_process.stdout.readline()
            if not ready:
                raise RuntimeError(engine_process.stderr.read()[-2000:])
            handshake = json.loads(ready)
            if handshake.get("protocol") != 1 or handshake.get("ready") is not True:
                raise RuntimeError(f"Unexpected L2 ready handshake: {handshake}")
            port = int(handshake["port"])

            def call(action, body):
                request = urllib.request.Request(
                    f"http://127.0.0.1:{port}/local/{action}",
                    data=json.dumps(body).encode(),
                    headers={
                        "Content-Type": "application/json",
                        "Authorization": "Bearer " + token,
                    },
                )
                with urllib.request.urlopen(request, timeout=10) as response:
                    return json.load(response)

            yield call, handshake
        finally:
            engine_process.stdin.close()
            try:
                engine_process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                engine_process.kill()
                raise


def _tree_sha_of_zip(archive: Path) -> tuple[str, int, str]:
    tree = hashlib.sha256()
    unpacked = 0
    with zipfile.ZipFile(archive) as package:
        names = sorted(info.filename for info in package.infolist())
        has_app = any(name.startswith("app/") for name in names)
        has_non_l2 = any(not name.startswith(("engine/", "runtime/")) for name in names)
        for name in names:
            data = package.read(name)
            unpacked += len(data)
            tree.update(f"{hashlib.sha256(data).hexdigest()}  {name}\n".encode())
    mode = "legacy" if has_app else ("l2" if not has_non_l2 else "unknown")
    return mode, unpacked, tree.hexdigest()


def _verify_app_zip(app_zip: Path, backend_sha: str, tree_sha: str, backend_bytes: int, unpacked: int):
    with zipfile.ZipFile(app_zip) as app_pkg:
        names = set(app_pkg.namelist())
        if "wanxiang-app.json" not in names or "dist/index.html" not in names:
            raise AssertionError("App zip must include wanxiang-app.json and dist/index.html")
        manifest = json.loads(app_pkg.read("wanxiang-app.json"))
    if manifest.get("bridge") != {"input": True, "slots": True}:
        raise AssertionError(f"Unexpected manifest.bridge: {manifest.get('bridge')}")
    if manifest.get("slots") != ["simulation.interpret@1", "simulation.narrate@1"]:
        raise AssertionError(f"Unexpected manifest.slots: {manifest.get('slots')}")
    if manifest.get("composer") != {"voiceInput": True}:
        raise AssertionError(f"Unexpected manifest.composer: {manifest.get('composer')}")
    routing = manifest.get("routing")
    if not isinstance(routing, dict) or not all(
        isinstance(routing.get(k), list) and len(routing[k]) > 0
        for k in ("aliases", "keywords", "examples")
    ):
        raise AssertionError(f"Unexpected manifest.routing: {routing}")
    artifact = manifest["localBackend"]["platforms"]["darwin-arm64"]
    assert artifact["sha256"] == backend_sha
    assert artifact["treeSha256"] == tree_sha
    assert artifact["bytes"] == backend_bytes
    assert unpacked <= artifact["maxUnpackedBytes"]
    return manifest["version"]


def check(archive: Path, app_zip: Path | None = None):
    mode, unpacked, tree_sha = _tree_sha_of_zip(archive)
    if mode not in ("legacy", "l2"):
        raise RuntimeError(f"Invalid archive layout: {mode}")
    backend_sha = hashlib.sha256(archive.read_bytes()).hexdigest()
    backend_bytes = archive.stat().st_size
    app_version = None
    if app_zip is not None:
        if mode != "l2":
            raise RuntimeError("--app-zip check is only valid with an L2 backend archive.")
        app_version = _verify_app_zip(app_zip, backend_sha, tree_sha, backend_bytes, unpacked)

    with tempfile.TemporaryDirectory(prefix="Phases 独立安装 ") as temp:
        sandbox = Path(temp).resolve()
        root = sandbox / "app"
        with zipfile.ZipFile(archive) as package:
            package.extractall(root)
        (root / "runtime/bin/python3.12").chmod(0o755)
        with start_engine(root, sandbox, use_l2_env=True) as (call, handshake):
            assert call("list", {})["games"] == []
            game = call("new", {"templateId": "zhou", "requestId": "open"})
            game_id = game["gameId"]
            first = call(
                "turn",
                {"gameId": game_id, "input": "兴修水利", "expectedTurn": 0, "requestId": "first"},
            )
            assert first["turn"] == 1
        with start_engine(root, sandbox, use_l2_env=False) as (call, _legacy_handshake):
            assert call("get", {"gameId": game_id}) == first
            second = call(
                "turn",
                {"gameId": game_id, "input": "修建粮仓", "expectedTurn": 1, "requestId": "second"},
            )
            assert second["turn"] == 2
    return {
        "archive": archive.name,
        "mode": mode,
        "sha256": backend_sha,
        "treeSha256": tree_sha,
        "bytes": backend_bytes,
        "unpackedBytes": unpacked,
        "handshake": handshake,
        **({"appZipVersion": app_version} if app_version else {}),
        "relocatedInterpreterAndModules": True,
        "emptyProfileAtStart": True,
        "firstTurn": first["turn"],
        "exactSnapshotAfterFullEngineRestart": True,
        "resumedTurn": second["turn"],
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "archive",
        type=Path,
        help="Trusted CivSim ZIP built by build-local-backend.py or build-phases-package.py",
    )
    parser.add_argument(
        "--app-zip",
        type=Path,
        default=None,
        help="Optional L2 frontend app ZIP whose wanxiang-app.json pins must match the backend ZIP.",
    )
    opts = parser.parse_args()
    print(
        json.dumps(
            check(
                opts.archive.resolve(),
                opts.app_zip.resolve() if opts.app_zip else None,
            ),
            indent=2,
        )
    )
