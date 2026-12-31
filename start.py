#!/usr/bin/env python3
"""Odin online starter with immediate health checks.

The public HTTP server binds $PORT first, so Railway/Render/Fly health
checks pass in seconds. Importing the AI, installing llama.cpp and
downloading the model then happen in a background thread with progress
logs. GET /health is liveness (always 200 once bound, with ready/state);
GET /ready is 200 only when the real Odin API is answering internally.
API requests before ready get a clean 503, then are proxied to Odin.
"""
import hashlib
import http.client
import json
import os
import shutil
import threading
import time
import traceback
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

os.environ.setdefault("ODIN_ENV", "production")
os.environ.setdefault("ODIN_NO_AUTO_SETUP", "1")
os.environ.setdefault("ODIN_NO_MODEL_FALLBACK", "1")
# Persistent volume: model + AI must survive redeploys and have room.
# Railway/Render/Fly volume mounts at /data (see DEPLOY.md); without a
# volume /data is still writable container disk, just not persistent.
os.environ.setdefault("ODIN_HOME", "/data/.odin")
try:
    Path(os.environ["ODIN_HOME"]).mkdir(parents=True, exist_ok=True)
    _probe = Path(os.environ["ODIN_HOME"]) / ".write-test"
    _probe.write_text("ok"); _probe.unlink()
except OSError:
    os.environ["ODIN_HOME"] = str(Path.home() / ".odin")
os.environ.setdefault("PYTHONUNBUFFERED", "1")

TOPIC = os.environ.get("ODIN_TOPIC", "offline-exam-doubt-solver")
EXPECTED_MODEL = os.environ.get("ODIN_MODEL", "Qwen3 4B")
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
            "expected_model": EXPECTED_MODEL,
            "odin_home": os.environ.get("ODIN_HOME", ""),
            "disk_free_bytes": _disk_free(),
            "error": data.get("error", "")}


def _disk_free():
    try:
        return shutil.disk_usage(os.environ.get("ODIN_HOME", "/data")).free
    except OSError:
        return None


def _is_lfs_pointer(path):
    try:
        return b"git-lfs.github.com" in Path(path).read_bytes()[:200]
    except OSError:
        return False


def prepare_ai_file():
    """Return a real ai.odin path, reassembling chunked parts.

    Railway/Docker builds do not fetch Git LFS, so a large export ships
    as ai.odin.part001... + ai.odin.parts.json (plain git blobs) and is
    joined here with size + sha256 verification. An LFS pointer with no
    parts is a hard, clearly-logged error - never a silent fallback."""
    import zipfile
    here = Path(__file__).resolve().parent
    single = here / "ai.odin"
    manifest_file = here / "ai.odin.parts.json"
    if single.is_file() and not _is_lfs_pointer(single):
        try:
            with zipfile.ZipFile(single) as z:
                if "manifest.json" in z.namelist():
                    return single
        except Exception:
            pass
    if manifest_file.is_file():
        manifest = json.loads(manifest_file.read_text(encoding="utf-8"))
        dest_dir = Path(os.environ["ODIN_HOME"]); dest_dir.mkdir(parents=True, exist_ok=True)
        dest = dest_dir / "ai.odin"
        if dest.is_file() and dest.stat().st_size == manifest.get("size"):
            digest = hashlib.sha256(dest.read_bytes()).hexdigest()
            if digest == manifest.get("sha256"):
                log(f"ai.odin already reassembled ({dest.stat().st_size // 1048576} MB, sha256 ok)")
                return dest
        log(f"reassembling ai.odin from {len(manifest.get('parts', []))} chunked parts...")
        digest = hashlib.sha256(); written = 0
        tmp = dest.with_name("ai.odin.rebuilding")
        with tmp.open("wb") as out:
            for part in manifest.get("parts", []):
                data = (here / part["name"]).read_bytes()
                if len(data) != part.get("size"):
                    raise RuntimeError(f"part {part['name']} is {len(data)} bytes, expected {part.get('size')}")
                out.write(data); digest.update(data); written += len(data)
        if written != manifest.get("size") or digest.hexdigest() != manifest.get("sha256"):
            tmp.unlink(missing_ok=True)
            raise RuntimeError("reassembled ai.odin failed size/sha256 verification")
        tmp.replace(dest)
        with zipfile.ZipFile(dest) as z:
            if "manifest.json" not in z.namelist():
                raise RuntimeError("reassembled ai.odin has no manifest.json")
        log(f"ai.odin reassembled and verified ({written // 1048576} MB)")
        return dest
    if single.is_file() and _is_lfs_pointer(single):
        raise RuntimeError(
            "ai.odin in this image is only a Git LFS pointer (Railway/Docker "
            "builds do not fetch LFS). Rerun `odin deploy online` with the "
            "current Odin - it ships chunked parts - and redeploy.")
    raise RuntimeError("ai.odin (or its chunked parts) is missing from the deploy image")


def _cleanup_disk(cli, keep_model_file):
    """Free server disk before the model download: pip cache, the share
    tunnel (useless online), partials and models that are not this AI's
    (e.g. a stray Qwen3 0.6B partial from an earlier broken deploy)."""
    freed = 0
    targets = [Path.home() / ".cache" / "pip",
               cli.HOME / "bin" / "cloudflared",
               cli.HOME / "bin" / "cloudflared.exe"]
    models_dir = cli.HOME / "models"
    if models_dir.is_dir():
        for f in models_dir.iterdir():
            if f.is_file() and f.name != keep_model_file and f.name != keep_model_file + ".part":
                targets.append(f)
    for target in targets:
        try:
            if target.is_dir():
                freed += sum(f.stat().st_size for f in target.rglob("*") if f.is_file())
                shutil.rmtree(target, ignore_errors=True)
            elif target.exists():
                freed += target.stat().st_size; target.unlink()
        except OSError:
            pass
    if freed:
        log(f"disk cleanup freed {freed / 1048576:.0f} MB")
    return freed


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
                ai_file = prepare_ai_file()
                if not cli.import_ai(str(ai_file), force=True):
                    raise RuntimeError(
                        f"ai.odin import failed for topic {TOPIC} - refusing to "
                        "serve a fallback model; check the deploy logs above")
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
            # The AI's real model wins (THOR = Qwen3 4B, baked in at
            # deploy time / ODIN_MODEL). Never silently fall back to
            # MODELS[0] (0.6B) when import/config state is broken.
            model_name = EXPECTED_MODEL or proj.get("model") or cfg.get("model", "")
            model = cli.model_by_name(model_name)
            if model is None:
                raise RuntimeError(
                    f"unknown model {model_name!r} for {TOPIC}; set ODIN_MODEL "
                    "to a catalogue model (e.g. 'Qwen3 4B') and redeploy")
            if proj.get("model") and proj["model"] != model["name"]:
                log(f"model pinned to {model['name']} (project said {proj['model']})")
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
                _cleanup_disk(cli, model["file"])
                free = _disk_free() or 0
                have = part.stat().st_size if part.exists() else 0
                need = max(0, expected - have) + 200 * 1024 * 1024
                log(f"disk: {free / 1e9:.2f} GB free at {cli.HOME}, "
                    f"need {need / 1e9:.2f} GB for {model['name']}")
                if free < need:
                    raise RuntimeError(
                        f"Disk full: {model['name']} needs {need / 1e9:.2f} GB more "
                        f"but only {free / 1e9:.2f} GB is free at {cli.HOME}. "
                        "Attach/resize the persistent volume (mount path /data, "
                        "10 GB+ recommended) in the host settings, then redeploy - "
                        "bootstrap retries automatically and the download resumes.")
                stop = threading.Event()
                watcher = threading.Thread(
                    target=_watch_download, args=(part, expected, stop),
                    daemon=True)
                watcher.start()
                try:
                    path = cli.download(model)  # exact model, no 0.6B fallback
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
            disk_full = "Disk full" in str(exc) or "No space left" in str(exc)
            wait = 300 if disk_full else 20
            set_state("disk-full" if disk_full else "retrying",
                      f"bootstrap failed ({exc}); retrying in {wait}s. "
                      "/health stays live so the host does not kill the deploy",
                      error=str(exc)[:300])
            time.sleep(wait)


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
