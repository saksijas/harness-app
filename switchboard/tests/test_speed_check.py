"""speed_check: path collection and exit code, against a stub HTTP server."""

import importlib.util
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "speed_check.py"
spec = importlib.util.spec_from_file_location("speed_check", SCRIPT)
sc = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sc)


def _serve(seen):
    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append((self.path, self.headers.get("Tailscale-User-Login")))
            body = b"{}"
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    srv = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def _setup(tmp_path):
    web = tmp_path / "web"
    web.mkdir()
    (web / "a_api.py").write_text(
        '@router.get("/agents")\n'
        '@router.get("/agents/{agent_id}")\n'
        '@router.get(\n    "/home",\n    dependencies=[],\n)\n'
        '@router.post("/nope")\n'
    )
    (web / "b_api.py").write_text(
        'router = APIRouter(prefix="/improve")\n@router.get("/runs")\n'
    )
    cfg = tmp_path / "sb.yaml"
    cfg.write_text("tailscale_login: me@example\n")
    return web, cfg


def test_collect_paths(tmp_path):
    web, _ = _setup(tmp_path)
    assert sc.collect_paths(web) == ["/api/agents", "/api/home", "/api/improve/runs"]


def test_exit_code_and_output(tmp_path, monkeypatch):
    web, cfg = _setup(tmp_path)
    seen = []
    srv = _serve(seen)
    base = f"http://127.0.0.1:{srv.server_port}"
    out = tmp_path / "out"
    argv = [
        "--base",
        base,
        "--config",
        str(cfg),
        "--out",
        str(out),
        "--web-dir",
        str(web),
    ]
    try:
        assert sc.main(argv) == 0
        data = json.loads((out / "speed-check.json").read_text())
        assert [r["path"] for r in data["reads"]] == [
            "/api/agents",
            "/api/home",
            "/api/improve/runs",
        ]
        assert len(seen) == 6 and all(login == "me@example" for _, login in seen)
        monkeypatch.setattr(sc, "BUDGET_MS", 0.0)
        assert sc.main(argv) == 1
    finally:
        srv.shutdown()
