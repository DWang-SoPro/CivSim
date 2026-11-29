"""Tests for CivSim dual-compatible OmniPhase L2 Local Backend integration."""

from __future__ import annotations

import json
import os
import select
import subprocess
import sys
import threading
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

from backend.singleplayer.model import HostModelBridge
from backend.singleplayer.store import LocalGames

ROOT = Path(__file__).resolve().parents[1]


def test_l2_and_legacy_subprocess_handshake(tmp_path: Path):
    """Ensure __main__.py accepts both WANXIANG_LOCAL_BACKEND_TOKEN and CIVSIM_LOCAL_TOKEN."""
    db_path = tmp_path / "campaigns" / "proj.sqlite3"
    for idx, env_key in enumerate(("WANXIANG_LOCAL_BACKEND_TOKEN", "CIVSIM_LOCAL_TOKEN")):
        token = f"t-{idx}-" + ("x" * 34)
        env = {
            **os.environ,
            env_key: token,
            "CIVSIM_MODEL_MODE": "offline",
            "PYTHON_DOTENV_DISABLED": "1",
        }
        other = (
            "CIVSIM_LOCAL_TOKEN"
            if env_key == "WANXIANG_LOCAL_BACKEND_TOKEN"
            else "WANXIANG_LOCAL_BACKEND_TOKEN"
        )
        env.pop(other, None)

        proc = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "backend.singleplayer",
                "--database",
                str(db_path),
                "--watch-stdin",
            ],
            cwd=ROOT,
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            assert select.select([proc.stdout], [], [], 10)[0], proc.stderr.read()
            first_line = proc.stdout.readline()
            handshake = json.loads(first_line)
            assert handshake["protocol"] == 1
            assert handshake["ready"] is True
            port = handshake["port"]
            assert isinstance(port, int) and 1 <= port <= 65535

            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/local/catalog",
                data=b"{}",
                headers={
                    "Content-Type": "application/json",
                    "Authorization": f"Bearer {token}",
                },
            )
            with urllib.request.urlopen(req, timeout=5) as resp:
                catalog = json.load(resp)
            assert catalog["mode"] == "offline"
        finally:
            assert proc.stdin is not None
            proc.stdin.close()
            assert proc.wait(timeout=5) == 0


def test_l2_host_model_bridge_with_strict_loopback_slots(tmp_path: Path, monkeypatch):
    """HostModelBridge reads WANXIANG_HOST_* and works against local-backend-slots.ts contract."""
    observed_requests: list[tuple[str, str | None, str | None, str | None]] = []
    bridge_token = "l2-slots-token-" + ("a" * 32)
    server_state = {"available": True, "slots": True, "model": "wanxiang-l2-test"}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            return

        def _authorized(self) -> bool:
            host = self.headers.get("Host")
            origin = self.headers.get("Origin")
            auth = self.headers.get("Authorization")
            observed_requests.append((self.path, host, origin, auth))
            expected_host = f"127.0.0.1:{self.server.server_port}"
            return host == expected_host and origin is None and auth == f"Bearer {bridge_token}"

        def do_GET(self):
            if self.path != "/status" or not self._authorized():
                self.send_response(403 if not self._authorized() else 404)
                self.end_headers()
                return
            body = json.dumps(server_state).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            if not self._authorized():
                self.send_response(403)
                self.end_headers()
                return
            length = int(self.headers.get("Content-Length", "0"))
            payload = json.loads(self.rfile.read(length))
            if self.path == "/slots/invoke":
                slot = payload["slot"]
                if slot == "simulation.interpret@1":
                    output = {"actions": [{"domain": "economic", "summary": "兴修水利"}]}
                elif slot == "simulation.narrate@1":
                    output = {"text": "公元前七七〇年秋，周室征发民夫修筑沟渠，渭水沿岸稻麦渐丰，闾里炊烟相望，国中蓄积渐充。"}
                else:
                    output = {}
                body = json.dumps(
                    {
                        "status": "settled",
                        "receiptId": "r1",
                        "result": output,
                    }
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(404)
            self.end_headers()

    httpd = HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{httpd.server_port}"
        monkeypatch.delenv("CIVSIM_MODEL_MODE", raising=False)
        monkeypatch.delenv("CIVSIM_HOST_MODEL_URL", raising=False)
        monkeypatch.delenv("CIVSIM_HOST_MODEL_TOKEN", raising=False)
        monkeypatch.setenv("WANXIANG_HOST_STATUS_URL", f"{base}/status")
        monkeypatch.setenv("WANXIANG_HOST_SLOTS_URL", f"{base}/slots")
        monkeypatch.setenv("WANXIANG_HOST_SLOTS_TOKEN", bridge_token)

        bridge = HostModelBridge.from_environment()
        assert bridge is not None
        assert "WANXIANG_HOST_SLOTS_TOKEN" not in os.environ
        assert bridge.chat_completions is False

        store = LocalGames(tmp_path / "l2.sqlite3", host_bridge=bridge)
        cat = store.catalog_info()
        assert cat["mode"] == "model"
        assert cat["slotsEnabled"] is True
        assert cat["modelName"] == "wanxiang-l2-test"

        game = store.mutate("new", {"templateId": "zhou", "requestId": "new-1"})
        updated = store.mutate(
            "turn",
            {
                "gameId": game["gameId"],
                "expectedTurn": 0,
                "requestId": "turn-1",
                "input": "兴修水利",
            },
        )
        assert updated["turn"] == 1
        assert "渭水沿岸稻麦渐丰" in updated["history"][-1]["narrative"]

        consult = store.consult(game["gameId"], "当前国势如何？")
        assert consult["source"] == "model"
        assert "渭水沿岸稻麦渐丰" in consult["answer"]

        # Verify strict Host + missing Origin + Bearer token headers on every call.
        assert observed_requests
        expected_host = f"127.0.0.1:{httpd.server_port}"
        assert all(
            host == expected_host and origin is None and auth == f"Bearer {bridge_token}"
            for _, host, origin, auth in observed_requests
        )

        # When host slots become unavailable, probe falls back cleanly to offline rules.
        server_state["available"] = False
        server_state["slots"] = False
        assert bridge.probe() is None
    finally:
        httpd.shutdown()
        httpd.server_close()
