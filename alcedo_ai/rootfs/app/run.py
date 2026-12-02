"""Alcedo AI: downloads a small vision model once, then runs llama.cpp's server.

Port 8080 (only inside Home Assistant's network):

* while the model is downloaded: ``GET /health`` answers 503 with the progress
  (Alcedo NVR shows it in its AI guide)
* afterwards ``llama-server`` takes over the port: OpenAI-compatible
  ``/v1/chat/completions`` with pictures, ``/health`` = 200 when ready

Only Python's standard library is used. Models come from Hugging Face
(ggml-org, GGUF + multimodal projector) and are kept in /data/models.
"""

from __future__ import annotations

import http.server
import json
import os
from pathlib import Path
import shutil
import threading
import time
import urllib.error
import urllib.request

DATA = Path("/data")
MODELS_DIR = DATA / "models"
PORT = 8080
ALIAS = "alcedo-ai"
MODELS = {
    "standard": {
        "label": "Qwen2.5-VL 3B",
        "repo": "ggml-org/Qwen2.5-VL-3B-Instruct-GGUF",
        "files": ["Qwen2.5-VL-3B-Instruct-Q4_K_M.gguf", "mmproj-Qwen2.5-VL-3B-Instruct-Q8_0.gguf"],
        "size": 2_770_000_000,  # bytes, for the progress bar (real sizes replace it)
    },
    "small": {
        "label": "SmolVLM2 500M",
        "repo": "ggml-org/SmolVLM2-500M-Video-Instruct-GGUF",
        "files": [
            "SmolVLM2-500M-Video-Instruct-Q8_0.gguf",
            "mmproj-SmolVLM2-500M-Video-Instruct-Q8_0.gguf",
        ],
        "size": 550_000_000,
    },
}
CHUNK = 1024 * 1024

STATE: dict = {
    "status": "starting",
    "model": "",
    "completed": 0,
    "total": 0,
    "known": 0,
    "error": None,
}


def log(message: str) -> None:
    print(time.strftime("%Y-%m-%d %H:%M:%S"), message, flush=True)


class StatusHandler(http.server.BaseHTTPRequestHandler):
    """Answers every request with 503 + progress until the model is ready."""

    def do_GET(self) -> None:
        body = json.dumps(
            {
                **STATE,
                "error": {"code": 503, "message": STATE["error"] or STATE["status"]},
                "detail": STATE["error"],
            }
        ).encode()
        self.send_response(503)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_POST = do_GET

    def log_message(self, *args: object) -> None:
        pass


def download(url: str, target: Path) -> None:
    """Download with resume (``.part`` file) and progress in STATE."""
    part = target.with_name(target.name + ".part")
    have = part.stat().st_size if part.exists() else 0
    request = urllib.request.Request(url, headers={"User-Agent": "alcedo-ai"})
    if have:
        request.add_header("Range", f"bytes={have}-")
    with urllib.request.urlopen(request, timeout=60) as resp:
        if have and resp.status != 206:
            have = 0  # server ignored the range: start again
        size = int(resp.headers.get("Content-Length") or 0)
        STATE["known"] += have + size
        STATE["total"] = max(STATE["total"], STATE["known"])
        STATE["completed"] += have
        with part.open("ab" if have else "wb") as fh:
            while chunk := resp.read(CHUNK):
                fh.write(chunk)
                STATE["completed"] += len(chunk)
    part.replace(target)


def prepare(model_key: str) -> list[Path]:
    """Make sure the model files exist (download what is missing)."""
    spec = MODELS[model_key]
    MODELS_DIR.mkdir(parents=True, exist_ok=True)
    wanted = set(spec["files"])
    for old in MODELS_DIR.iterdir():  # free disk space when the model was switched
        if old.name.removesuffix(".part") not in wanted:
            old.unlink(missing_ok=True)
    paths = [MODELS_DIR / name for name in spec["files"]]
    missing = [p for p in paths if not p.exists()]
    if not missing:
        return paths
    done = sum(p.stat().st_size for p in paths if p.exists())
    STATE.update(
        status="downloading",
        model=spec["label"],
        completed=done,
        known=done,
        total=spec["size"],
        error=None,
    )
    free = shutil.disk_usage(MODELS_DIR).free
    log(f"Downloading {spec['label']} ({len(missing)} file(s), {free / 1e9:.1f} GB free)")
    for path in missing:
        url = f"https://huggingface.co/{spec['repo']}/resolve/main/{path.name}?download=true"
        download(url, path)
        log(f"Downloaded {path.name}")
    return paths


def main() -> None:
    try:
        options = json.loads((DATA / "options.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        options = {}
    model_key = options.get("model") if options.get("model") in MODELS else "standard"
    threads = int(options.get("threads") or 0) or (os.cpu_count() or 4)

    server = http.server.ThreadingHTTPServer(("0.0.0.0", PORT), StatusHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    log(f"Alcedo AI starting with {MODELS[model_key]['label']}, {threads} thread(s)")

    delay = 30
    while True:
        try:
            model, mmproj = prepare(model_key)
            break
        except (OSError, urllib.error.URLError) as err:
            STATE.update(status="error", error=f"download failed: {err}")
            log(f"Download failed ({err}), retrying in {delay} s")
            time.sleep(delay)
            delay = min(delay * 2, 600)

    STATE.update(status="loading", error=None)
    server.shutdown()
    server.server_close()
    args = [
        "llama-server",
        "-m", str(model),
        "--mmproj", str(mmproj),
        "--alias", ALIAS,
        "--host", "0.0.0.0",
        "--port", str(PORT),
        "-c", "4096",
        "-np", "1",
        "-t", str(threads),
        "--no-webui",
    ]  # fmt: skip
    log("Starting the AI engine: " + " ".join(args))
    os.execvp("llama-server", args)


if __name__ == "__main__":
    main()
