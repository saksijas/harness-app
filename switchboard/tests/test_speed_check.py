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


def _serve(seen, status=200):
    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append((self.path, self.headers.get("Tailscale-User-Login")))
            body = b"{}"
            self.send_response(status)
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
        assert len(seen) == 7 and all(login == "me@example" for _, login in seen)
        monkeypatch.setattr(sc, "BUDGET_MS", 0.0)
        assert sc.main(argv) == 1
    finally:
        srv.shutdown()


def _argv(tmp_path, base):
    web, cfg = _setup(tmp_path)
    out = tmp_path / "out"
    return [
        "--base",
        base,
        "--config",
        str(cfg),
        "--out",
        str(out),
        "--web-dir",
        str(web),
    ]


def test_dead_daemon_exits_2(tmp_path):
    srv = _serve([])
    port = srv.server_port
    srv.shutdown()
    srv.server_close()
    assert sc.main(_argv(tmp_path, f"http://127.0.0.1:{port}")) == 2


def test_server_errors_exit_2(tmp_path):
    srv = _serve([], status=500)
    try:
        base = f"http://127.0.0.1:{srv.server_port}"
        assert sc.main(_argv(tmp_path, base)) == 2
    finally:
        srv.shutdown()


def test_recursive_and_other_router_names(tmp_path):
    web = tmp_path / "web"
    (web / "sub").mkdir(parents=True)
    (web / "sub" / "c.py").write_text(
        'r = APIRouter(prefix="/x")\n@r.get("/y")\n@r.get("/z/{id}")\n'
    )
    assert sc.collect_paths(web) == ["/api/x/y"]


def test_openapi_preferred(tmp_path):
    doc = {
        "paths": {
            "/api/a": {"get": {}},
            "/api/b/{i}": {"get": {}},
            "/api/c": {"post": {}},
        }
    }
    f = tmp_path / "o.json"
    f.write_text(json.dumps(doc))
    assert sc.load_openapi("http://127.0.0.1:1", "x", f) == ["/api/a"]
