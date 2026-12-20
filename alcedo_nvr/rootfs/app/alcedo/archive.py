"""Alarm media at the export target: keep it only there, play it from there.

* **Keep only at the export target** (option ``export_delete_local``): once an
  alarm's files arrived at *every* export target - the export folder, the
  server (SFTP / FTPS / FTP / WebDAV) and pCloud (uploaded by the Alcedo NVR
  integration, which reports each finished upload) - the local copies are
  deleted. A small picture for the event list stays (a few kB).
* **Events stay**: the retention time no longer deletes an alarm whose media
  is at an export target - only its local files. The alarm stays in the event
  list and the timeline, and its video and pictures are played from the
  export target: the export folder, the server (with seeking) or pCloud
  (through the integration, which asks pCloud for a temporary link).
* **Older uploads**: the export targets are listed now and then; files from
  before (alarms Alcedo deleted already) come back into the event list,
  recognised by their names ("2026-12-02_08-27-38_Einfahrt.mp4").
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
import contextlib
from datetime import datetime
import fnmatch
import ftplib
import json
import logging
import os
from pathlib import Path, PurePosixPath
import posixpath
import re
import secrets
import time
from typing import Any
from urllib.parse import quote, unquote, urlparse
from xml.etree import ElementTree

import aiohttp
from aiohttp import web

from .config import AppConfig
from .export import ftp_login, remote_dir, sftp_client, webdav_folder_url, webdav_headers
from .media import scale_jpeg

_LOGGER = logging.getLogger(__name__)

STATE_FILE = Path("/data/archive.json")
THUMB_SUFFIX = ".thumb.jpg"
THUMB_WIDTH = 480
CHUNK = 256 * 1024
ASK_TIMEOUT = 20  # s: the integration answers pCloud questions within this
IMPORT_EVERY = 6 * 3600  # s
RETRY_EXPORT = 3 * 3600  # s: a missing export at the end of the retention is tried again
# "2026-12-02_08-27-38_Einfahrt.mp4", duplicates "..._2.jpg"
_NAME = re.compile(
    r"^(?P<ts>\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2})_(?P<camera>.+?)(?:_(?P<n>\d+))?\.(?P<ext>mp4|jpg)$"
)
_UNSAFE_NAME = re.compile(r"[^\w\-]+")
GROUP_SECONDS = 300  # pictures this soon after a clip belong to it

# answers of the integration (pCloud links / listings), by request id
_WAITING: dict[str, asyncio.Future[dict[str, Any]]] = {}


def answer(reply: dict[str, Any]) -> bool:
    """The integration answered a question (POST /api/archive/reply)."""
    fut = _WAITING.get(str(reply.get("request")))
    if fut is None or fut.done():
        return False
    fut.set_result(reply)
    return True


def parse_name(name: str) -> tuple[float, str, str] | None:
    """(start, camera name, "mp4" | "jpg") from an exported file name (local time)."""
    m = _NAME.match(name)
    if not m:
        return None
    try:
        start = datetime.strptime(m["ts"], "%Y-%m-%d_%H-%M-%S").timestamp()
    except ValueError:
        return None
    return start, m["camera"], m["ext"]


def parse_range(header: str | None, size: int) -> tuple[int, int] | None:
    """Inclusive byte range of a ``Range: bytes=a-b`` header (None: whole file)."""
    if not header or not header.startswith("bytes=") or size <= 0:
        return None
    first = header[6:].split(",")[0].strip()
    start_s, _, end_s = first.partition("-")
    try:
        if start_s == "":
            length = int(end_s)
            start, end = max(0, size - length), size - 1
        else:
            start = int(start_s)
            end = int(end_s) if end_s else size - 1
    except ValueError:
        return None
    if start >= size or end < start:
        return None
    return start, min(end, size - 1)


def _content_type(name: str) -> str:
    return "video/mp4" if name.endswith(".mp4") else "image/jpeg"


def _pattern_hit(relative: str, pattern: str) -> bool:
    """pCloud Sync's exclude rule: the name, the relative path or a folder in it."""
    parts = PurePosixPath(relative).parts
    return (
        fnmatch.fnmatchcase(parts[-1], pattern)
        or fnmatch.fnmatchcase(relative, pattern)
        or any(fnmatch.fnmatchcase(c, pattern) for c in parts[:-1])
    )


def watched_storage(storage: str, sync: dict[str, Any]) -> list[dict[str, Any]]:
    """pCloud Sync watch folders that also upload Alcedo's own folders (as pCloud Sync does).

    *sync*: what the integration reports of pCloud Sync - remote_folder,
    watch [{local, remote}], exclude [patterns]. Returns per watch folder
    the pCloud folder Alcedo's folders go to, and whether a pattern keeps
    them out: [{local, folders: [{name, remote, excluded}]}].
    """
    root = PurePosixPath(storage)
    remote_root = str(sync.get("remote_folder") or "/")
    exclude = [str(p) for p in sync.get("exclude") or []]
    out = []
    for folder in sync.get("watch") or []:
        if not isinstance(folder, dict) or not folder.get("local"):
            continue
        local = PurePosixPath(str(folder["local"]))
        if root != local and local not in root.parents:
            continue  # this watch folder does not contain the recording folder
        rel = root.relative_to(local)
        base = posixpath.join(
            "/", remote_root.strip("/"), str(folder.get("remote") or "").strip("/")
        )
        folders = []
        for name in ("events", "segments", "export", "timelapse"):
            relative = (rel / name / "x.mp4").as_posix().removeprefix("./")
            folders.append(
                {
                    "name": name,
                    "remote": posixpath.normpath(posixpath.join(base, str(rel), name)),
                    "excluded": any(_pattern_hit(relative, p) for p in exclude),
                }
            )
        out.append({"local": str(local), "folders": folders})
    return out


class Archive:
    """Where an alarm's media is, deleting local copies, playing from the target."""

    def __init__(
        self,
        cfg: AppConfig,
        store: Any,
        publish: Callable[[dict[str, Any]], None],
        camera_names: Callable[[], dict[str, str]],
        exporter: Any = None,
    ) -> None:
        self._exporter = exporter  # exports what is missing at the end of the retention
        self._cfg = cfg
        self._export = cfg.export
        self._store = store
        self._publish = publish
        self._camera_names = camera_names  # camera id -> name
        self._state: dict[str, Any] = self._load_state()
        self._task: asyncio.Task | None = None
        self.last_import: float | None = None
        self.last_import_error: str | None = None
        self.imported = 0

    # ------------------------------------------------------------ state

    @staticmethod
    def _load_state() -> dict[str, Any]:
        try:
            return json.loads(STATE_FILE.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    def _save_state(self) -> None:
        with contextlib.suppress(OSError):
            STATE_FILE.write_text(json.dumps(self._state), encoding="utf-8")

    @property
    def pcloud_mode(self) -> str:
        """What the integration uploads to pCloud: off | confirmed | all (remembered)."""
        return str(self._state.get("pcloud", "off"))

    @property
    def pcloud_links(self) -> bool:
        """The integration can fetch pCloud links (pCloud Sync installed) - also when
        pCloud Sync uploads the export folder itself (watch folder)."""
        return bool(self._state.get("pcloud_links", self.pcloud_mode != "off"))

    @property
    def pcloud_status(self) -> dict[str, Any] | None:
        """What the integration last reported about its pCloud uploads (or None)."""
        status = self._state.get("pcloud_status")
        return status if isinstance(status, dict) else None

    def set_pcloud_mode(
        self, mode: str, links: bool | None = None, status: dict[str, Any] | None = None
    ) -> None:
        if links is not None:
            self._state["pcloud_links"] = bool(links)
        if status is not None:
            self._state["pcloud_status"] = {**status, "reported": time.time()}
        mode = mode if mode in ("off", "confirmed", "all") else "off"
        if mode != self.pcloud_mode:
            _LOGGER.info("pCloud uploads by the integration: %s", mode)
        self._state["pcloud"] = mode
        self._save_state()

    @property
    def delete_local(self) -> bool:
        return self._export.delete_local

    # ------------------------------------------------------------ targets

    def app_targets(self) -> list[str]:
        """Targets Alcedo itself exports to."""
        out = []
        if self._export.local:
            out.append("local")
        if self._export.remote and self._export.host:
            out.append(self._export.protocol)
        return out

    def expected(self, event: dict[str, Any]) -> list[str]:
        """Every target the alarm's media goes to."""
        if not event.get("confirmed") and self._export.only_confirmed:
            targets: list[str] = []
        else:
            targets = self.app_targets()
        mode = self.pcloud_mode
        if mode == "all" or (mode == "confirmed" and event.get("confirmed")):
            targets.append("pcloud")
        return targets

    @staticmethod
    def exported_files(event: dict[str, Any]) -> list[str]:
        """Local paths of the files that are handed on (as export_files)."""
        clip, images = event.get("clip_path"), list(event.get("images") or [])
        capture = event.get("capture", "both")
        files: list[str] = []
        if capture != "images" and clip:
            files.append(clip)
        if capture != "video":
            files.extend(images)
        if not files and event.get("snapshot_path"):
            files.append(event["snapshot_path"])
        return files

    # ------------------------------------------------------------ keep only at the target

    async def after_export(self, event: dict[str, Any]) -> dict[str, Any]:
        """Remember where the files went; delete them locally when everything arrived."""
        archive = dict(event.get("archive") or {})
        names = [Path(p).name for p in self.exported_files(event)]
        for target, result in (event.get("exported") or {}).items():
            if result == "ok":
                archive[target] = names
        event["archive"] = archive
        return await self._maybe_prune(event)

    async def uploaded(self, event_id: str, target: str, paths: list[str]) -> dict[str, Any] | None:
        """The integration finished an upload (pCloud)."""
        event = await self._store.get(event_id)
        if event is None:
            return None
        archive = dict(event.get("archive") or {})
        archive[target] = [str(p) for p in paths]
        event["archive"] = archive
        if event.get("retire_pending") and all(t in archive for t in self.expected(event)):
            event = await self._retire_now(event)
        else:
            event = await self._maybe_prune(event)
        await self._store.save_raw(event)
        self._publish({"type": "event_update", "event": event})
        return event

    async def _maybe_prune(self, event: dict[str, Any]) -> dict[str, Any]:
        if not self.delete_local or event.get("pruned"):
            return event
        expected = self.expected(event)
        archive = event.get("archive") or {}
        if not expected or any(t not in archive for t in expected):
            return event
        return await self.prune(event)

    async def prune(self, event: dict[str, Any]) -> dict[str, Any]:
        """Delete the local copies of the exported files (a small picture stays)."""
        files = self.exported_files(event)
        if not files:
            return event
        keep_picture = event.get("snapshot_path") or next(
            (p for p in event.get("images") or [] if p), None
        )
        if keep_picture:
            await self.thumb(keep_picture)
        freed = 0
        for path in files:
            with contextlib.suppress(OSError):
                freed += await asyncio.to_thread(os.path.getsize, path)
                await asyncio.to_thread(Path(path).unlink, True)
        event["pruned"] = True
        _LOGGER.info(
            "Event %s: %.1f MB deleted locally - kept at %s",
            event["id"],
            freed / 1e6,
            ", ".join(sorted(event.get("archive") or {})),
        )
        return event

    async def retire(self, event: dict[str, Any], force: bool = False) -> bool:
        """Retention time over ("Keep recordings"): from now on only at the export target.

        Before the local copy goes, every export target must have the alarm:
        a missing export (export switched on later, a failed upload, the
        integration was away) is done now; pCloud is asked from the integration.
        Until all targets have it, the alarm stays local (tried again every few
        hours). True: handled here - the retention must not delete the alarm.
        ``force`` (the disk is full): what is archived somewhere is pruned at once.
        """
        expected = self.expected(event) if self.exported_files(event) else []
        if not expected and not event.get("archive"):
            return False  # nothing is exported: deleted as before
        archive = dict(event.get("archive") or {})
        missing = [t for t in expected if t not in archive]
        if missing and not force:
            if time.time() - float(event.get("retire_tried") or 0) < RETRY_EXPORT:
                return True  # tried a short while ago
            event["retire_tried"] = time.time()
            event = await self._export_missing(event, [t for t in missing if t != "pcloud"])
            if "pcloud" in missing:
                # the integration uploads it and reports back (uploaded() prunes then)
                event["retire_pending"] = True
                self._publish({"type": "archive_upload", "event": event})
            archive = event.get("archive") or {}
            if any(t not in archive for t in expected):
                await self._store.save_raw(event)
                _LOGGER.info(
                    'Event %s stays local after "Keep recordings": not yet at %s '
                    "(tried again in 3 h)",
                    event["id"],
                    ", ".join(t for t in expected if t not in archive),
                )
                return True  # stays local until every target has it
        if not archive:
            return False
        event = await self._retire_now(event)
        return True

    async def _export_missing(self, event: dict[str, Any], targets: list[str]) -> dict[str, Any]:
        """Export an alarm now (at the end of "Keep recordings") to the targets it lacks."""
        if not targets or self._exporter is None:
            return event
        files = [Path(p) for p in self.exported_files(event)]
        results = await self._exporter.export(event["camera"], "", files)
        names = [f.name for f in files]
        archive = dict(event.get("archive") or {})
        exported = dict(event.get("exported") or {})
        for target, result in results.items():
            exported[target] = result
            if result == "ok":
                archive[target] = names
        event["archive"], event["exported"] = archive, exported
        if results:
            _LOGGER.info("Event %s exported at the end of its retention: %s", event["id"], results)
        return event

    async def _retire_now(self, event: dict[str, Any]) -> dict[str, Any]:
        """Delete the local copies, keep the alarm (played from the export target)."""
        event.pop("retire_pending", None)
        event.pop("retire_tried", None)
        if not event.get("pruned"):
            event = await self.prune(event)
        for key in ("snapshot_path",):
            path = event.get(key)
            if path and path not in self.exported_files(event):
                await self.thumb(path)
                with contextlib.suppress(OSError):
                    await asyncio.to_thread(Path(path).unlink, True)
        event["pruned"] = True
        event["retired"] = True  # nothing local is left but the small picture
        await self._store.save_raw(event)
        return event

    async def remove_list_pictures(self, event: dict[str, Any]) -> int:
        """The last local files of an alarm kept at the export target: its small pictures.

        The alarm stays in the list and is played from the export target, like
        an older alarm found there - only without a picture of its own.
        """
        freed = 0
        pictures = [event.get("snapshot_path"), *(event.get("images") or [])]
        for path in (p for p in pictures if p):
            for file in (Path(f"{path}{THUMB_SUFFIX}"), Path(path)):
                if file == Path(path) and path in self.exported_files(event):
                    continue  # (pruned already) - never touch what the target has
                with contextlib.suppress(OSError):
                    freed += await asyncio.to_thread(os.path.getsize, file)
                    await asyncio.to_thread(file.unlink, True)
        if event.get("snapshot_path") not in self.exported_files(event):
            event["snapshot_path"] = None  # not at the export target: no picture any more
        event["pictures_removed"] = True
        await self._store.save_raw(event)
        return freed

    async def finish_retention(self, event: dict[str, Any]) -> None:
        """End of "Keep recordings" for an alarm that was pruned right away."""
        await self._retire_now(event)

    @staticmethod
    async def thumb(path: str) -> Path | None:
        """Small copy of an event picture (next to it), made once."""
        thumb = Path(f"{path}{THUMB_SUFFIX}")
        if await asyncio.to_thread(thumb.is_file):
            return thumb
        try:
            data = await asyncio.to_thread(Path(path).read_bytes)
        except OSError:
            return None
        small = await scale_jpeg(data, THUMB_WIDTH)
        tmp = Path(f"{thumb}.tmp")
        await asyncio.to_thread(tmp.write_bytes, small)
        await asyncio.to_thread(tmp.replace, thumb)
        return thumb

    # ------------------------------------------------------------ play from the target

    async def respond(
        self, request: web.Request, event: dict[str, Any], path: str
    ) -> web.StreamResponse:
        """Serve an event file that is no longer local, from wherever it is kept."""
        name = PurePosixPath(path).name
        archive = event.get("archive") or {}
        errors = []
        for source in self._sources(archive):
            try:
                resp = await self._from(source, request, name, archive.get(source) or [])
            except Exception as err:
                errors.append(f"{source}: {type(err).__name__}: {err}"[:200])
                continue
            if resp is not None:
                return resp
        if errors:
            _LOGGER.warning("%s not available at the export targets: %s", name, "; ".join(errors))
        tried = ", ".join(self._sources(archive)) or "no export target is set up"
        raise web.HTTPNotFound(text=f"{name} was not found at the export targets ({tried})")

    def _sources(self, archive: dict[str, Any]) -> list[str]:
        """Targets to try, the cheapest first (the folder, the server, pCloud)."""
        order = []
        if self._export.local:
            order.append("local")
        if self._export.remote and self._export.host:
            order.append(self._export.protocol)
        if "pcloud" in archive or self.pcloud_links:
            order.append("pcloud")
        # targets that have it first, the others as a fallback (e.g. moved by pCloud Sync)
        return sorted(order, key=lambda t: t not in archive)

    async def _from(
        self, source: str, request: web.Request, name: str, known: list[str]
    ) -> web.StreamResponse | None:
        if source == "local":
            file = Path(self._export.local_path) / name
            if await asyncio.to_thread(file.is_file):
                return web.FileResponse(file, headers={"Content-Type": _content_type(name)})
            return None
        if source == "pcloud":
            path = next((p for p in known if PurePosixPath(p).name == name), None)
            reply = await self.ask({"type": "archive_link", "name": name, "path": path})
            url = reply.get("url")
            if not isinstance(url, str) or not url.startswith("https://"):
                return None
            return await self._proxy(request, url, {}, None, name)
        if source == "webdav":
            url = f"{webdav_folder_url(self._export)}/{quote(name)}"
            ssl_opt: Any = None if self._export.tls_verify else False
            return await self._proxy(request, url, webdav_headers(self._export), ssl_opt, name)
        if source == "sftp":
            return await self._sftp(request, name)
        return await self._ftp(request, name)

    async def _proxy(
        self, request: web.Request, url: str, headers: dict[str, str], ssl_opt: Any, name: str
    ) -> web.StreamResponse | None:
        """HTTP source (WebDAV, pCloud): Range requests pass through (seeking in videos)."""
        send = dict(headers)
        if request.headers.get("Range"):
            send["Range"] = request.headers["Range"]
        timeout = aiohttp.ClientTimeout(total=None, sock_connect=15, sock_read=120)
        session = aiohttp.ClientSession(timeout=timeout)
        try:
            upstream = await session.get(url, headers=send, ssl=ssl_opt)
            if upstream.status not in (200, 206):
                upstream.release()
                return None
            resp = web.StreamResponse(status=upstream.status)
            resp.headers["Content-Type"] = _content_type(name)
            resp.headers["Accept-Ranges"] = "bytes"
            resp.headers["Cache-Control"] = "private, max-age=3600"
            for key in ("Content-Length", "Content-Range"):
                if upstream.headers.get(key):
                    resp.headers[key] = upstream.headers[key]
            await resp.prepare(request)
            async for chunk in upstream.content.iter_chunked(CHUNK):
                await resp.write(chunk)
            await resp.write_eof()
            return resp
        finally:
            await session.close()

    @staticmethod
    async def _start(
        request: web.Request, size: int, name: str
    ) -> tuple[web.StreamResponse, int, int]:
        rng = parse_range(request.headers.get("Range"), size)
        start, end = rng if rng else (0, size - 1)
        resp = web.StreamResponse(status=206 if rng else 200)
        resp.headers["Content-Type"] = _content_type(name)
        resp.headers["Accept-Ranges"] = "bytes"
        resp.headers["Cache-Control"] = "private, max-age=3600"
        resp.content_length = end - start + 1
        if rng:
            resp.headers["Content-Range"] = f"bytes {start}-{end}/{size}"
        await resp.prepare(request)
        return resp, start, end

    async def _sftp(self, request: web.Request, name: str) -> web.StreamResponse | None:
        path = posixpath.join(remote_dir(self._export.path), name)
        async with sftp_client(self._export) as sftp:
            if not await sftp.exists(path):
                return None
            size = (await sftp.stat(path)).size or 0
            async with sftp.open(path, "rb") as handle:
                resp, start, end = await self._start(request, size, name)
                await handle.seek(start)
                left = end - start + 1
                while left > 0:
                    chunk = await handle.read(min(CHUNK, left))
                    if not chunk:
                        break
                    await resp.write(chunk)
                    left -= len(chunk)
                await resp.write_eof()
                return resp

    async def _ftp(self, request: web.Request, name: str) -> web.StreamResponse | None:
        """FTP / FTPS: a thread reads (REST = start offset), the loop sends."""
        path = posixpath.join(remote_dir(self._export.path), name)
        loop = asyncio.get_running_loop()
        queue: asyncio.Queue[bytes | BaseException | None] = asyncio.Queue(maxsize=8)
        sized: asyncio.Future[int] = loop.create_future()
        offset: asyncio.Future[int] = loop.create_future()
        stop = False

        def put(item: bytes | BaseException | None) -> None:
            if stop and isinstance(item, bytes):
                return  # the browser went away: nobody reads any more
            fut = asyncio.run_coroutine_threadsafe(queue.put(item), loop)
            try:
                fut.result(timeout=60)
            except Exception:
                fut.cancel()

        def work() -> None:
            try:
                with ftp_login(self._export) as ftp:
                    ftp.voidcmd("TYPE I")
                    try:
                        size = ftp.size(path) or 0
                    except ftplib.error_perm:
                        size = -1
                    loop.call_soon_threadsafe(sized.set_result, size)
                    if size < 0:
                        return
                    start = asyncio.run_coroutine_threadsafe(_wait(offset), loop).result()
                    with ftp.transfercmd(f"RETR {path}", rest=start or None) as conn:
                        while not stop:
                            chunk = conn.recv(CHUNK)
                            if not chunk:
                                break
                            put(chunk)
                    with contextlib.suppress(ftplib.all_errors):
                        ftp.voidresp()
                put(None)
            except BaseException as err:
                if not sized.done():
                    loop.call_soon_threadsafe(sized.set_exception, err)
                else:
                    with contextlib.suppress(Exception):
                        put(err)

        worker = asyncio.create_task(asyncio.to_thread(work))
        try:
            size = await sized
            if size < 0:
                return None
            resp, start, end = await self._start(request, size, name)
            offset.set_result(start)
            left = end - start + 1
            while left > 0:
                item = await queue.get()
                if item is None:
                    break
                if isinstance(item, BaseException):
                    raise item
                await resp.write(item[:left])
                left -= len(item)
            await resp.write_eof()
            return resp
        finally:
            stop = True
            if not offset.done():
                offset.set_result(0)
            while not queue.empty():
                queue.get_nowait()
            with contextlib.suppress(Exception):
                await asyncio.wait_for(worker, 10)

    # ------------------------------------------------------------ the integration

    async def ask(self, message: dict[str, Any], timeout: float = ASK_TIMEOUT) -> dict[str, Any]:
        """Ask the Alcedo NVR integration (pCloud) and wait for its answer."""
        request = secrets.token_hex(8)
        fut: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        _WAITING[request] = fut
        try:
            self._publish({**message, "request": request})
            return await asyncio.wait_for(fut, timeout)
        finally:
            _WAITING.pop(request, None)

    # ------------------------------------------------------------ older uploads

    def start(self) -> None:
        self._task = asyncio.create_task(self._loop(), name="archive-import")

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)

    async def _loop(self) -> None:
        await asyncio.sleep(120)  # after the cameras are up
        while True:
            await self.import_older()
            await asyncio.sleep(IMPORT_EVERY)

    async def listing(self) -> dict[str, list[str]]:
        """File names per target (target -> names; pCloud: full paths)."""
        out: dict[str, list[str]] = {}
        exp = self._export
        if exp.local:
            folder = Path(exp.local_path)
            with contextlib.suppress(OSError):
                out["local"] = await asyncio.to_thread(
                    lambda: [p.name for p in folder.iterdir() if p.is_file()]
                )
        if exp.remote and exp.host:
            out[exp.protocol] = await asyncio.wait_for(self._list_remote(), 120)
        if self.pcloud_links:
            with contextlib.suppress(TimeoutError):
                reply = await self.ask({"type": "archive_list"}, timeout=90)
                out["pcloud"] = [str(f) for f in reply.get("files") or []]
        return out

    async def _list_remote(self) -> list[str]:
        exp = self._export
        folder = remote_dir(exp.path)
        if exp.protocol == "sftp":
            async with sftp_client(exp) as sftp:
                return [str(n) for n in await sftp.listdir(folder) if n not in (".", "..")]
        if exp.protocol == "webdav":
            return await self._list_webdav()

        def _ftp() -> list[str]:
            with ftp_login(exp) as ftp:
                return [posixpath.basename(n) for n in ftp.nlst(folder)]

        return await asyncio.to_thread(_ftp)

    async def _list_webdav(self) -> list[str]:
        url = webdav_folder_url(self._export) + "/"
        ssl_opt: Any = None if self._export.tls_verify else False
        timeout = aiohttp.ClientTimeout(total=120)
        async with (
            aiohttp.ClientSession(headers=webdav_headers(self._export), timeout=timeout) as s,
            s.request("PROPFIND", url, headers={"Depth": "1"}, ssl=ssl_opt) as resp,
        ):
            if resp.status not in (200, 207):
                raise OSError(f"WebDAV listing: HTTP {resp.status}")
            body = await resp.text()
        names = []
        for href in ElementTree.fromstring(body).iter("{DAV:}href"):  # noqa: S314 - own server
            path = unquote(urlparse(href.text or "").path).rstrip("/")
            names.append(posixpath.basename(path))
        return names

    async def import_older(self) -> int:
        """Alarms at the export targets that the event list no longer has come back."""
        if not (self.app_targets() or self.pcloud_links):
            return 0
        try:
            listing = await self.listing()
        except Exception as err:
            self.last_import_error = f"{type(err).__name__}: {err}"[:200]
            _LOGGER.warning("Listing the export target failed: %s", self.last_import_error)
            return 0
        self.last_import_error = None
        self.last_import = time.time()
        groups = group_files(listing)
        if not groups:
            return 0
        start, end = min(g["start"] for g in groups), max(g["start"] for g in groups)
        known = await self._store.between(start - 600, end + 600)
        ids = self._camera_ids()
        added = 0
        for group in groups:
            camera = ids.get(group["camera"]) or _slug(group["camera"])
            if any(
                e.get("camera") == camera
                and abs(e.get("start", 0) - group["start"]) < GROUP_SECONDS
                for e in known
            ):
                continue
            event = imported_event(group, camera, Path(self._cfg.storage_path))
            await self._store.save_raw(event)
            known.append(event)
            added += 1
        if added:
            self.imported += added
            _LOGGER.info("%d older alarm(s) found at the export targets", added)
        return added

    def _camera_ids(self) -> dict[str, str]:
        """File-name form of each camera name -> camera id."""
        out = {}
        for cam_id, name in self._camera_names().items():
            out[_UNSAFE_NAME.sub("-", name.strip()).strip("-") or "camera"] = cam_id
        return out


def _slug(name: str) -> str:
    return re.sub(r"[^a-z0-9_]+", "_", name.lower()).strip("_") or "camera"


def group_files(listing: dict[str, list[str]]) -> list[dict[str, Any]]:
    """Files of all targets -> alarms (a clip with its pictures, or a picture series)."""
    files: dict[str, dict[str, Any]] = {}  # name -> {start, camera, ext, targets: {t: entry}}
    for target, entries in listing.items():
        for entry in entries:
            name = PurePosixPath(entry).name
            parsed = parse_name(name)
            if parsed is None:
                continue
            start, camera, ext = parsed
            item = files.setdefault(name, {"start": start, "camera": camera, "ext": ext, "at": {}})
            item["at"][target] = entry
    groups: list[dict[str, Any]] = []
    by_camera: dict[str, list[tuple[str, dict[str, Any]]]] = {}
    for name, item in files.items():
        by_camera.setdefault(item["camera"], []).append((name, item))
    for camera, items in by_camera.items():
        items.sort(key=lambda x: (x[1]["start"], x[1]["ext"] != "mp4", x[0]))
        current: dict[str, Any] | None = None
        for name, item in items:
            start_new = (
                current is None
                or item["start"] - current["last"] > GROUP_SECONDS / 5
                or (item["ext"] == "mp4" and current["clip"])
            )
            if start_new:
                current = {"camera": camera, "start": item["start"], "last": item["start"],
                           "clip": None, "images": [], "at": {}}  # fmt: skip
                groups.append(current)
            assert current is not None
            current["last"] = item["start"]
            if item["ext"] == "mp4":
                current["clip"] = name
            else:
                current["images"].append(name)
            for target, entry in item["at"].items():
                current["at"].setdefault(target, []).append(entry)
    return groups


def imported_event(group: dict[str, Any], camera: str, storage: Path) -> dict[str, Any]:
    """An alarm record for files found at the export target (no local files)."""
    folder = (
        storage / "events" / camera / datetime.fromtimestamp(group["start"]).strftime("%Y-%m-%d")
    )
    clip = str(folder / group["clip"]) if group["clip"] else None
    images = [str(folder / n) for n in group["images"]]
    capture = "both" if clip and images else ("video" if clip else "images")
    return {
        "id": f"{camera}-{int(group['start'])}-a",
        "camera": camera,
        "trigger": "archive",
        "labels": [],
        "start": group["start"],
        "end": group["last"],
        "state": "done",
        "confirmed": True,
        "verdict": None,
        "snapshot_path": None,
        "clip_path": clip,
        "images": images,
        "capture": capture,
        "exported": {},
        "archive": group["at"],
        "pruned": True,
        "imported": True,
    }


async def _wait(fut: asyncio.Future[int]) -> int:
    return await fut
