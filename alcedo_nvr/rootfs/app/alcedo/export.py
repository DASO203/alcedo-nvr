"""Export of finished events: local folder and/or SFTP / FTPS / FTP / WebDAV push.

All pictures and videos of all cameras go into one folder (no sub folders);
their names carry the local date, time and camera
("2026-12-02_08-27-38_Einfahrt.mp4"). The local export folder is the
hand-over point for the pCloud Sync integration: add it as watch folder there
(or let the Alcedo NVR integration call pCloud Sync directly).
"""

from __future__ import annotations

import asyncio
import base64
from collections.abc import AsyncIterator
import contextlib
import ftplib
import logging
from pathlib import Path, PurePosixPath
import posixpath
import shutil
import ssl
from typing import Any
from urllib.parse import quote

from .config import ExportConfig

_LOGGER = logging.getLogger(__name__)
KNOWN_HOSTS = Path("/data/sftp_known_hosts")
LOGIN_HINT = "check user name and password"


def ftp_login(cfg: ExportConfig) -> ftplib.FTP:
    """Connected and logged in FTP / FTPS session (blocking; caller closes it)."""
    if cfg.protocol == "ftps":
        context = ssl.create_default_context()
        if not cfg.tls_verify:  # NAS with a self-signed certificate (user choice)
            context.check_hostname = False
            context.verify_mode = ssl.CERT_NONE
        ftp: ftplib.FTP = ftplib.FTP_TLS(  # noqa: S321 - user choice, encrypted
            context=context, timeout=30
        )
    else:
        ftp = ftplib.FTP(timeout=30)  # noqa: S321 - plain FTP only if the user selects it
    ftp.connect(cfg.host, cfg.port or 21)
    ftp.login(cfg.username, cfg.password)
    if isinstance(ftp, ftplib.FTP_TLS):
        ftp.prot_p()  # encrypt the data channel too
    return ftp


@contextlib.asynccontextmanager
async def sftp_client(cfg: ExportConfig) -> AsyncIterator[Any]:
    """SFTP session with the pinned / remembered host key (trust on first use)."""
    import asyncssh

    host_id = cfg.host if (cfg.port or 22) == 22 else f"[{cfg.host}]:{cfg.port}"
    if cfg.host_key:
        known: object = asyncssh.import_known_hosts(f"{host_id} {cfg.host_key.strip()}\n")
    elif KNOWN_HOSTS.exists():
        known = str(KNOWN_HOSTS)
    else:
        known = None  # trust on first use, see below
    async with asyncssh.connect(
        cfg.host,
        port=cfg.port or 22,
        username=cfg.username,
        password=cfg.password,
        known_hosts=known,
        connect_timeout=20,
    ) as conn:
        if known is None:
            key = conn.get_server_host_key()
            line = f"{host_id} {key.export_public_key().decode().strip()}\n"
            await asyncio.to_thread(KNOWN_HOSTS.write_text, line, "utf-8")
            _LOGGER.warning(
                "SFTP: first connection to %s - host key %s stored (trust on first use). "
                "Set remote_host_key to pin it explicitly.",
                cfg.host,
                key.get_fingerprint(),
            )
        async with conn.start_sftp_client() as sftp:
            yield sftp


def webdav_headers(cfg: ExportConfig) -> dict[str, str]:
    if not cfg.username:
        return {}
    # Basic auth (over HTTPS), built here: works with every aiohttp
    token = base64.b64encode(f"{cfg.username}:{cfg.password}".encode()).decode()
    return {"Authorization": f"Basic {token}"}


def webdav_base(cfg: ExportConfig) -> str:
    """Server address: a full URL (Nextcloud: .../remote.php/dav/files/<user>) or a host."""
    host = cfg.host.strip().rstrip("/")
    if host.startswith(("http://", "https://")):
        return host
    port = cfg.port if cfg.port not in (0, 21, 22) else 443
    scheme = "http" if port in (80, 5005, 8080) else "https"
    default = 443 if scheme == "https" else 80
    return f"{scheme}://{host}" + (f":{port}" if port != default else "")


def webdav_folder_url(cfg: ExportConfig) -> str:
    folder = remote_dir(cfg.path)
    return webdav_base(cfg) + "".join("/" + quote(p) for p in folder.split("/") if p)


def remote_dir(base: str) -> str:
    """Remote target folder (all files of all cameras together)."""
    parts = [p for p in PurePosixPath(base).parts if p not in ("/", "..", ".")]
    return "/" + "/".join(parts)


class Exporter:
    """Copies event files to the configured targets."""

    def __init__(self, cfg: ExportConfig) -> None:
        self._cfg = cfg
        self.last_error: str | None = None

    async def export(self, camera_id: str, day: str, files: list[Path]) -> dict[str, str]:
        """Export files; returns target -> "ok" | error text. Never raises."""
        results: dict[str, str] = {}
        files = [f for f in files if f.is_file()]
        if not files:
            return results
        if self._cfg.local:
            try:
                target = Path(self._cfg.local_path)  # one folder for everything
                await asyncio.to_thread(self._copy_local, files, target)
                results["local"] = "ok"
            except OSError as err:
                results["local"] = str(err)
        if self._cfg.remote and self._cfg.host:
            folder = remote_dir(self._cfg.path)
            try:
                await self._remote(files, folder)
                results[self._cfg.protocol] = "ok"
            except Exception as err:
                results[self._cfg.protocol] = f"{type(err).__name__}: {err}"[:200]
        errors = {k: v for k, v in results.items() if v != "ok"}
        self.last_error = "; ".join(f"{k}: {v}" for k, v in errors.items()) or None
        if errors:
            _LOGGER.warning("Export of %s failed: %s", files[0].stem, self.last_error)
        elif results:  # nothing set up here (e.g. pCloud only, uploaded by the integration)
            _LOGGER.info("Exported %s to %s", files[0].stem, ", ".join(results))
        return results

    async def test(self) -> dict[str, str]:
        """Check the configured targets without exporting anything (web UI button)."""
        results: dict[str, str] = {}
        if self._cfg.local:
            try:
                await asyncio.to_thread(self._test_local, Path(self._cfg.local_path))
                results["local"] = "ok"
            except OSError as err:
                results["local"] = str(err)
        if self._cfg.remote:
            if not self._cfg.host:
                results[self._cfg.protocol] = "no server address"
            else:
                folder = remote_dir(self._cfg.path)
                try:
                    await asyncio.wait_for(self._remote([], folder), 30)
                    results[self._cfg.protocol] = "ok"
                except Exception as err:
                    results[self._cfg.protocol] = f"{type(err).__name__}: {err}"[:200]
        return results

    async def _remote(self, files: list[Path], folder: str) -> None:
        protocol = self._cfg.protocol
        if protocol == "sftp":
            await self._sftp(files, folder)
        elif protocol == "webdav":
            await self._webdav(files, folder)
        else:
            await asyncio.to_thread(self._ftp, files, folder)

    def webdav_base(self) -> str:
        return webdav_base(self._cfg)

    async def _webdav(self, files: list[Path], folder: str) -> None:
        """WebDAV: create the folder (MKCOL, step by step) and upload (PUT)."""
        import aiohttp

        cfg = self._cfg
        base = self.webdav_base()
        headers = webdav_headers(cfg)
        ssl_opt: Any = None if cfg.tls_verify else False
        timeout = aiohttp.ClientTimeout(total=600, connect=15)
        async with aiohttp.ClientSession(headers=headers, timeout=timeout) as session:
            current = ""
            for part in [p for p in folder.split("/") if p]:
                current += "/" + quote(part)
                async with session.request("MKCOL", base + current, ssl=ssl_opt) as resp:
                    # 201 created, 405 / 301 exists already
                    if resp.status in (401, 403):
                        raise PermissionError(
                            f"WebDAV: {resp.status} - check user name and password"
                        )
                    if resp.status >= 400 and resp.status not in (405, 409):
                        raise OSError(f"WebDAV: folder {current}: HTTP {resp.status}")
            async with session.request(
                "PROPFIND", base + current + "/", headers={"Depth": "0"}, ssl=ssl_opt
            ) as resp:
                if resp.status in (401, 403):
                    raise PermissionError(f"WebDAV: {resp.status} - {LOGIN_HINT}")
                if resp.status not in (200, 207):
                    raise OSError(
                        f"WebDAV: folder {current or '/'} not usable (HTTP {resp.status})"
                    )
            for file in files:
                url = f"{base}{current}/{quote(file.name)}"
                with file.open("rb") as handle:
                    async with session.put(url, data=handle, ssl=ssl_opt) as resp:
                        if resp.status not in (200, 201, 204):
                            raise OSError(f"WebDAV: upload of {file.name}: HTTP {resp.status}")

    @staticmethod
    def _test_local(target: Path) -> None:
        target.mkdir(parents=True, exist_ok=True)
        probe = target / ".alcedo-write-test"
        probe.write_bytes(b"ok")
        probe.unlink()

    @staticmethod
    def _copy_local(files: list[Path], target: Path) -> None:
        target.mkdir(parents=True, exist_ok=True)
        for file in files:
            part = target / (file.name + ".part")
            shutil.copy2(file, part)
            part.replace(target / file.name)  # atomic: watchers never see half files

    def _ftp(self, files: list[Path], folder: str) -> None:
        with ftp_login(self._cfg) as ftp:
            current = ""
            for part in folder.strip("/").split("/"):
                current = f"{current}/{part}"
                with contextlib.suppress(ftplib.error_perm):  # exists
                    ftp.mkd(current)
            for file in files:
                with file.open("rb") as handle:
                    ftp.storbinary(f"STOR {current}/{file.name}", handle)

    async def _sftp(self, files: list[Path], folder: str) -> None:
        async with sftp_client(self._cfg) as sftp:
            await sftp.makedirs(folder, exist_ok=True)
            for file in files:
                await sftp.put(str(file), posixpath.join(folder, file.name))
