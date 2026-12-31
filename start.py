#!/usr/bin/env python3
"""Odin online starter with immediate health checks.

The public HTTP server binds $PORT first, so Railway/Render/Fly health
checks pass in seconds. Importing the AI, installing llama.cpp and
downloading the model then happen in a background thread with progress
logs. GET /health is liveness (always 200 once bound, with ready/state);
GET /ready is 200 only when the real Odin API is answering internally.
API requests before ready get a clean 503, then are proxied to Odin.
"""
import http.client
import json
import os
import threading
import time
import traceback
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

os.environ.setdefault("ODIN_ENV", "production")
os.environ.setdefault("ODIN_NO_AUTO_SETUP", "1")
os.environ.setdefault("PYTHONUNBUFFERED", "1")

TOPIC = os.environ.get("ODIN_TOPIC", "offline-exam-doubt-solver")
PUBLIC_PORT = int(os.environ.get("PORT", "8765"))
INTERNAL_PORT = int(os.environ.get("ODIN_INTERNAL_PORT", "18765"))
if INTERNAL_PORT == PUBLIC_PORT:
    INTERNAL_PORT += 1
STARTED = time.time()
LOCK = threading.Lock()
STATE = {"state": "starting", "ready": False,
         "detail": "HTTP server starting; AI bootstrap queued",
         "model": "", "downloaded_bytes": 0, "total_bytes": 0,
         "error": ""}


def log(message):
    print(f"[odin-deploy +{int(time.time() - STARTED)}s] {message}", flush=True)


def set_state(state, detail, **extra):
    with LOCK:
        STATE.update({"state": state, "detail": detail,
                      "ready": state == "ready"}, **extra)
    log(f"{state}: {detail}")


def snapshot():
    with LOCK:
        data = dict(STATE)
    total = int(data.get("total_bytes") or 0)
    done = int(data.get("downloaded_bytes") or 0)
    return {"ok": True, "ready": bool(data.get("ready")),
            "state": data.get("state", "starting"),
            "detail": data.get("detail", ""), "topic": TOPIC,
            "model": data.get("model", ""),
            "downloaded_bytes": done, "total_bytes": total,
            "download_percent": round(done * 100 / total, 1) if total else None,
            "elapsed_seconds": int(time.time() - STARTED),
            "error": data.get("error", "")}


def _watch_download(part, expected, stop):
    last_log = 0.0
    while not stop.wait(2):
        try:
            done = part.stat().st_size if part.exists() else 0
        except OSError:
            done = 0
        with LOCK:
            STATE["downloaded_bytes"] = done
            STATE["total_bytes"] = int(expected or 0)
        now = time.time()
        if expected and done and now - last_log >= 15:
            last_log = now
            log(f"downloading model: {done / 1e9:.2f}/{expected / 1e9:.2f} GB "
                f"({done * 100 / expected:.1f}%)")


def _internal_health():
    try:
        with urllib.request.urlopen(
                f"http://127.0.0.1:{INTERNAL_PORT}/health", timeout=3) as resp:
            return resp.status == 200
    except Exception:
        return False


def bootstrap():
    """Import + setup + model download + internal API, with retries.

    Runs in the background: the public /health endpoint is already live,
    so a multi-GB first-boot model download can no longer fail the
    host health check (Railway allows at most 300 seconds)."""
    attempt = 0
    while True:
        attempt += 1
        try:
            set_state("starting", f"bootstrap attempt {attempt}: loading Odin")
            import argparse
            from odin import cli

            project = cli.HOME / "topics" / TOPIC / "project.json"
            if not project.is_file():
                set_state("importing", "importing ai.odin (knowledge + adapter)")
                cli.import_ai("ai.odin", force=True)
            else:
                log("AI already imported; skipping ai.odin import")

            set_state("setup", "installing llama.cpp runtime and essentials")
            try:
                cli.cmd_setup(argparse.Namespace(
                    check=False, all=False, essential=True,
                    yes=True, dry_run=False))
            except Exception as exc:  # setup is best-effort; model may still run
                log(f"setup note: {exc}")

            cfg = cli.load_config()
            proj = cli.load_json(project, {})
            model_name = proj.get("model") or cfg.get("model", "")
            model = cli.model_by_name(model_name) or cli.MODELS[0]
            cfg["topic"] = TOPIC
            cfg["model"] = model["name"]
            path = Path(cfg.get("model_path") or
                        (cli.HOME / "models" / model["file"]))
            if not path.is_file():
                path = cli.HOME / "models" / model["file"]
            if not path.is_file():
                expected = int(model.get("bytes") or 0)
                part = path.with_name(path.name + ".part")
                set_state("downloading",
                          f"downloading {model['name']} in the background; "
                          "/health is live, /ready turns 200 when done",
                          model=model["name"], total_bytes=expected,
                          downloaded_bytes=part.stat().st_size if part.exists() else 0)
                stop = threading.Event()
                watcher = threading.Thread(
                    target=_watch_download, args=(part, expected, stop),
                    daemon=True)
                watcher.start()
                try:
                    model, path = cli.download_or_fallback(model)
                finally:
                    stop.set()
                cfg["model"] = model["name"]
            else:
                log(f"model already present: {path.name}")
            cfg["model_path"] = str(path)
            cli.save_config(cfg)

            if not _internal_health():
                set_state("starting-api",
                          f"starting Odin API internally on port {INTERNAL_PORT}",
                          model=model["name"],
                          downloaded_bytes=path.stat().st_size if path.exists() else 0,
                          total_bytes=path.stat().st_size if path.exists() else 0)

                def run_api():
                    try:
                        cli.cmd_serve(argparse.Namespace(
                            port=INTERNAL_PORT, host="127.0.0.1", topic=TOPIC,
                            api_key="", require_key=True))
                    except BaseException as exc:  # MenuExit on stop, etc.
                        log(f"internal API stopped: {exc!r}")

                threading.Thread(target=run_api, daemon=True).start()
            for _ in range(60):
                if _internal_health():
                    set_state("ready",
                              f"{TOPIC} is ready on port {PUBLIC_PORT} "
                              f"(model {model['name']})",
                              model=model["name"], error="")
                    return
                time.sleep(2)
            raise RuntimeError("internal Odin API did not answer /health in 120s")
        except Exception as exc:
            traceback.print_exc()
            set_state("retrying",
                      f"bootstrap failed ({exc}); retrying in 20s. "
                      "/health stays live so the host does not kill the deploy",
                      error=str(exc)[:300])
            time.sleep(20)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def _json(self, code, payload, extra=None):
        body = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(body)))
        self.send_header("cache-control", "no-store")
        self.send_header("access-control-allow-origin", "*")
        for key, value in (extra or {}).items():
            self.send_header(key, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _handle(self):
        path = self.path.split("?", 1)[0]
        if path in ("/", "/health"):
            self._json(200, snapshot())
            return
        if path == "/ready":
            data = snapshot()
            self._json(200 if data["ready"] else 503, data,
                       None if data["ready"] else {"retry-after": "15"})
            return
        data = snapshot()
        if not data["ready"]:
            self._json(503, {"error": "Odin is still starting on the server. "
                                      "The model downloads in the background; "
                                      "retry shortly or watch GET /ready.",
                             **data}, {"retry-after": "15"})
            return
        self._proxy()

    def _proxy(self):
        length = int(self.headers.get("content-length") or 0)
        body = self.rfile.read(length) if length else None
        headers = {k: v for k, v in self.headers.items()
                   if k.lower() not in ("host", "content-length", "connection")}
        conn = http.client.HTTPConnection("127.0.0.1", INTERNAL_PORT, timeout=900)
        try:
            conn.request(self.command, self.path, body=body, headers=headers)
            resp = conn.getresponse()
            self.send_response(resp.status, resp.reason)
            for key, value in resp.getheaders():
                if key.lower() not in ("content-length", "transfer-encoding",
                                       "connection"):
                    self.send_header(key, value)
            self.send_header("connection", "close")
            self.end_headers()
            while True:
                chunk = resp.read1(8192)
                if not chunk:
                    break
                self.wfile.write(chunk)
                self.wfile.flush()
        except Exception as exc:
            log(f"proxy error: {exc!r}")
            try:
                self._json(502, {"error": "Odin API is restarting; retry shortly."})
            except Exception:
                pass
        finally:
            conn.close()
            self.close_connection = True

    do_GET = _handle
    do_HEAD = _handle
    do_POST = _handle
    do_OPTIONS = _handle
    do_PUT = _handle
    do_DELETE = _handle


if __name__ == "__main__":
    server = ThreadingHTTPServer(("0.0.0.0", PUBLIC_PORT), Handler)
    log(f"health server live on 0.0.0.0:{PUBLIC_PORT} "
        f"(/health now, /ready when the model is downloaded)")
    threading.Thread(target=bootstrap, daemon=True).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        log("stopping")
