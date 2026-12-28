"""Alcedo AI: downloads a small vision model once, then runs llama.cpp's server.

Port 8080 (only inside Home Assistant's network):

* while the model is downloaded: ``GET /health`` answers 503 with the progress
  (Alcedo NVR shows it in its AI guide)
* afterwards ``llama-server`` takes over the port: OpenAI-compatible
  ``/v1/chat/completions`` with pictures, ``/health`` = 200 when ready
* if the engine stops (e.g. not enough memory), ``/health`` answers 503 with
  the reason and the engine is started again a little later

Port 8081: model management for Alcedo NVR's AI guide

* ``GET /models``: the catalog, what is installed (with sizes), the active
  model, this computer's cores and RAM and the model recommended for it
* ``DELETE /models/<key>``: uninstall a model (not the active one)

Only Python's standard library is used. Models come from Hugging Face
(GGUF + multimodal projector) and are kept in /data/models/<key>. Switching
the model keeps the others (switching back needs no download) - they are
removed with ``DELETE /models/<key>``.
"""

from __future__ import annotations

import http.server
import json
import os
from pathlib import Path
import shutil
import subprocess
import threading
import time
import urllib.error
import urllib.request

DATA = Path("/data")
MODELS_DIR = DATA / "models"
PORT = 8080
ALIAS = "alcedo-ai"
MANAGE_PORT = 8081
# The selection (keep in sync with alcedo_nvr/.../builtin_ai.py MODELS - checked by
# the tests). ram: GB the engine needs with the model loaded; cores: below this
# many cores a review takes minutes.
MODELS = {
    "qwen35_08b": {
        "label": "Qwen3.5 0.8B",
        "repo": "ggml-org/Qwen3.5-0.8B-GGUF",
        "files": ["Qwen3.5-0.8B-Q8_0.gguf", "mmproj-Qwen3.5-0.8B-Q8_0.gguf"],
        "size": 950_000_000,
        "ram": 2,
        "args": ["--reasoning-budget", "0"],  # answer at once, no "thinking" first
    },
    "qwen35_2b": {
        "label": "Qwen3.5 2B",
        "repo": "unsloth/Qwen3.5-2B-GGUF",
        "files": ["Qwen3.5-2B-Q4_K_M.gguf", "mmproj-F16.gguf"],
        "size": 1_950_000_000,
        "ram": 3,
        "args": ["--reasoning-budget", "0"],
    },
    "qwen35_4b": {
        "label": "Qwen3.5 4B",
        "repo": "ggml-org/Qwen3.5-4B-GGUF",
        "files": ["Qwen3.5-4B-Q4_K_M.gguf", "mmproj-Qwen3.5-4B-Q8_0.gguf"],
        "size": 3_400_000_000,
        "ram": 5,
        "args": ["--reasoning-budget", "0"],
    },
    "qwen35_9b": {
        "label": "Qwen3.5 9B",
        "repo": "unsloth/Qwen3.5-9B-GGUF",
        "files": ["Qwen3.5-9B-Q4_K_M.gguf", "mmproj-F16.gguf"],
        "size": 6_600_000_000,
        "ram": 8,
        "args": ["--reasoning-budget", "0"],
    },
    # outdated - kept for installations that use them
    "moondream2": {
        "deprecated": True,
        "label": "Moondream 2 (2B)",
        "repo": "ggml-org/moondream2-20250414-GGUF",
        # only unquantised (f16) from its makers - bigger and slower than its size says
        "files": [
            "moondream2-text-model-f16_ct-vicuna.gguf",
            "moondream2-mmproj-f16-20250414.gguf",
        ],
        "size": 3_750_000_000,
        "ram": 5,
        "ctx": 2048,  # the model's own limit
        # its built-in (Jinja) chat template drops the picture: use llama.cpp's own
        # Vicuna template, which keeps the picture marker in the prompt
        "args": ["--no-jinja", "--chat-template", "vicuna"],
    },
    "qwen25vl_3b": {
        "deprecated": True,
        "label": "Qwen2.5-VL 3B",
        "repo": "ggml-org/Qwen2.5-VL-3B-Instruct-GGUF",
        "files": ["Qwen2.5-VL-3B-Instruct-Q4_K_M.gguf", "mmproj-Qwen2.5-VL-3B-Instruct-Q8_0.gguf"],
        "size": 2_770_000_000,
        "ram": 4,
    },
}
LEGACY = {"standard": "qwen25vl_3b"}  # option values of Alcedo AI 0.3


def total_memory_gb() -> float | None:
    """MemTotal from /proc/meminfo (None when unknown)."""
    try:
        for line in Path("/proc/meminfo").read_text(encoding="utf-8").splitlines():
            if line.startswith("MemTotal:"):
                return int(line.split()[1]) / 1e6
    except (OSError, ValueError, IndexError):
        pass
    return None


def recommend(cores: int, ram_gb: float | None) -> str:
    """The model that suits this computer best (same rule as Alcedo NVR's guide).

    Up to 2 cores or under 6 GB RAM: the smallest - a bigger model takes many
    minutes per alarm there. From 8 cores and 14 GB: the 9B model, from 8 cores
    and 12 GB the 4B one. Otherwise the balanced 2B model.
    """
    ram = ram_gb if ram_gb is not None else 8.0
    if cores <= 2 or ram < 6:
        return "qwen35_08b"
    if cores >= 8 and ram >= 14:
        return "qwen35_9b"
    if cores >= 8 and ram >= 12:
        return "qwen35_4b"
    return "qwen35_2b"


def resolve(option: str | None) -> str:
    """Option value -> model key ("auto" = the recommended one)."""
    value = LEGACY.get(option or "", option or "auto")
    if value in MODELS:
        return value
    return recommend(os.cpu_count() or 4, total_memory_gb())


CHUNK = 1024 * 1024
NICE = 10  # engine priority below Alcedo NVR's recorders


def auto_threads() -> int:
    """All cores but one - that one stays free for recordings and the live view."""
    return max(1, (os.cpu_count() or 4) - 1)


def cpu_name() -> str:
    try:
        for line in Path("/proc/cpuinfo").read_text(encoding="utf-8").splitlines():
            if line.lower().startswith(("model name", "hardware", "cpu model")):
                return line.split(":", 1)[1].strip()
    except (OSError, IndexError):
        pass
    return "unknown CPU"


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


def model_dir(key: str) -> Path:
    return MODELS_DIR / key


def migrate() -> None:
    """Alcedo AI 0.3 kept its one model directly in /data/models: move it into its folder."""
    if not MODELS_DIR.is_dir():
        return
    owner = {name: key for key, spec in MODELS.items() for name in spec["files"]}
    for path in MODELS_DIR.iterdir():
        if path.is_file():
            key = owner.get(path.name.removesuffix(".part"))
            if key is None:
                path.unlink(missing_ok=True)  # a file of no model offered any more
                continue
            model_dir(key).mkdir(parents=True, exist_ok=True)
            path.replace(model_dir(key) / path.name)


def installed() -> dict[str, int]:
    """Model key -> bytes on disk, for every model whose files are complete."""
    out = {}
    for key, spec in MODELS.items():
        paths = [model_dir(key) / name for name in spec["files"]]
        if all(p.is_file() for p in paths):
            out[key] = sum(p.stat().st_size for p in paths)
    return out


def folder_bytes(path: Path) -> int:
    return sum(p.stat().st_size for p in path.rglob("*") if p.is_file()) if path.is_dir() else 0


def uninstall(key: str) -> int:
    """Delete a model's files (also a half finished download). Returns the bytes freed."""
    folder = model_dir(key)
    freed = folder_bytes(folder)
    shutil.rmtree(folder, ignore_errors=True)
    return freed


def prepare(model_key: str) -> list[Path]:
    """Make sure the model files exist (download what is missing)."""
    spec = MODELS[model_key]
    folder = model_dir(model_key)
    folder.mkdir(parents=True, exist_ok=True)
    paths = [folder / name for name in spec["files"]]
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


def free_memory_gb() -> float | None:
    """MemAvailable from /proc/meminfo (None when unknown)."""
    try:
        for line in Path("/proc/meminfo").read_text(encoding="utf-8").splitlines():
            if line.startswith("MemAvailable:"):
                return int(line.split()[1]) / 1e6
    except (OSError, ValueError, IndexError):
        pass
    return None


def engine_error(code: int, lines: list[str]) -> str:
    """Readable reason why llama-server stopped."""
    text = " ".join(lines[-40:]).lower()
    free = free_memory_gb()
    ram = f" ({free:.1f} GB RAM free)" if free is not None else ""
    if code in (-9, 137) or "out of memory" in text or "failed to allocate" in text:
        return f"the AI engine ran out of memory{ram} - choose a smaller model"
    if code in (-4, 132) or "illegal instruction" in text:
        return "the AI engine does not run on this processor (illegal instruction)"
    useful = [ln for ln in lines if ln.strip()]
    last = useful[-1].strip() if useful else "no output"
    return f"the AI engine stopped (exit code {code}): {last[:300]}"


def catalog() -> dict:
    """What GET /models answers."""
    cores = os.cpu_count() or 1
    ram = total_memory_gb()
    have = installed()
    try:
        free = shutil.disk_usage(MODELS_DIR if MODELS_DIR.exists() else DATA).free
    except OSError:
        free = None
    return {
        "active": STATE.get("key"),
        "status": STATE.get("status"),
        "cores": cores,
        "ram_gb": round(ram, 1) if ram is not None else None,
        "disk_free": free,
        "recommended": recommend(cores, ram),
        "installed": have,
        "models": [
            {"key": key, "label": spec["label"], "size": spec["size"], "ram": spec["ram"]}
            for key, spec in MODELS.items()
        ],
    }


class ManageHandler(http.server.BaseHTTPRequestHandler):
    """GET /models, DELETE /models/<key> (port 8081, Home Assistant's network only)."""

    def _answer(self, code: int, data: dict) -> None:
        body = json.dumps(data).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        if self.path.rstrip("/") == "/models":
            self._answer(200, catalog())
        else:
            self._answer(404, {"error": "not found"})

    def do_DELETE(self) -> None:
        parts = self.path.strip("/").split("/")
        if len(parts) != 2 or parts[0] != "models" or parts[1] not in MODELS:
            self._answer(404, {"error": "unknown model"})
            return
        key = parts[1]
        if key == STATE.get("key"):
            self._answer(409, {"error": "this model is in use - choose another one first"})
            return
        freed = uninstall(key)
        log(f"Model {MODELS[key]['label']} uninstalled ({freed / 1e9:.1f} GB freed)")
        self._answer(200, {"removed": key, "freed": freed, **catalog()})

    def log_message(self, *args: object) -> None:
        pass


def manage_server() -> None:
    server = http.server.ThreadingHTTPServer(("0.0.0.0", MANAGE_PORT), ManageHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()


def status_server() -> http.server.ThreadingHTTPServer:
    """Answers /health with the progress or the error (port 8080)."""
    for _ in range(30):
        try:
            server = http.server.ThreadingHTTPServer(("0.0.0.0", PORT), StatusHandler)
            break
        except OSError:  # port still held by the engine that just stopped
            time.sleep(1)
    else:
        raise SystemExit("port 8080 is in use")
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def run_engine(args: list[str]) -> tuple[int, list[str]]:
    """Run llama-server, mirror its output to the log, keep the last lines."""
    lines: list[str] = []
    proc = subprocess.Popen(  # noqa: S603 - fixed arguments
        args,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        errors="replace",
        # lower priority: recordings and the live view of Alcedo NVR come first - the
        # AI takes what is left (it is not in a hurry, a recording is)
        preexec_fn=lambda: os.nice(NICE),
    )
    assert proc.stdout is not None
    for line in proc.stdout:
        print(line, end="", flush=True)
        lines.append(line.rstrip())
        del lines[:-60]
    return proc.wait(), lines


def main() -> None:
    try:
        options = json.loads((DATA / "options.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        options = {}
    model_key = resolve(options.get("model"))
    threads = int(options.get("threads") or 0) or auto_threads()
    STATE["key"] = model_key
    migrate()
    manage_server()

    server = status_server()
    free = free_memory_gb()
    chosen = "recommended for this computer" if options.get("model") in (None, "auto") else "chosen"
    log(
        f"Alcedo AI starting with {MODELS[model_key]['label']} ({chosen}), {threads} thread(s) "
        f"of {os.cpu_count()} ({cpu_name()})"
        + (f", {free:.1f} GB RAM free" if free is not None else "")
    )
    if (os.cpu_count() or 4) <= 2:
        log(
            "WARNING: 2 CPU cores or fewer - one review can take several minutes and "
            "Alcedo NVR pauses reviews that run out of time. Better: run the AI on a faster "
            "computer (Ollama, LM Studio) or switch AI review off."
        )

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

    args = [
        shutil.which("llama-server") or "llama-server",
        "-m", str(model),
        "--mmproj", str(mmproj),
        "--alias", ALIAS,
        "--host", "0.0.0.0",
        "--port", str(PORT),
        "-c", str(MODELS[model_key].get("ctx", 4096)),
        "-np", "1",
        "-t", str(threads),
        "--no-webui",
        *MODELS[model_key].get("args", []),
    ]  # fmt: skip
    delay = 30
    while True:
        STATE.update(status="loading", error=None)
        server.shutdown()
        server.server_close()
        log("Starting the AI engine: " + " ".join(args))
        started = time.time()
        code, lines = run_engine(args)
        # the engine stopped: tell Alcedo why (instead of silently disappearing)
        reason = engine_error(code, lines)
        log(f"AI engine stopped: {reason} - trying again in {delay} s")
        STATE.update(status="error", error=reason)
        server = status_server()
        time.sleep(delay)
        delay = 30 if time.time() - started > 3600 else min(delay * 2, 900)


if __name__ == "__main__":
    main()
