"""Tests of the camera recognition (no network, ffprobe faked)."""

from __future__ import annotations

import asyncio
from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).parents[1] / "alcedo_nvr" / "rootfs" / "app"))

from alcedo import probe
from alcedo.probe import (
    ProbeError,
    parse_instar_model,
    parse_reolink_devinfo,
    parse_target,
    with_credentials,
)


def test_parse_target():
    t = parse_target("192.168.1.20", "admin", "p@ss")
    assert (t.host, t.http_port, t.username, t.password, t.rtsp_url) == (
        "192.168.1.20",
        None,
        "admin",
        "p@ss",
        "",
    )
    assert parse_target("http://cam.local:8080/").http_port == 8080
    t = parse_target("rtsp://u:x@10.0.0.5:554/11", "", "")
    assert (t.username, t.password) == ("u", "x")
    assert t.rtsp_url == "rtsp://u:x@10.0.0.5:554/11"
    t = parse_target("rtsp://10.0.0.5/stream1", "admin", "a/b:c")
    assert t.rtsp_url == "rtsp://admin:a%2Fb%3Ac@10.0.0.5/stream1"


@pytest.mark.parametrize("bad", ["", "ftp://x", "http://", "bad host", "a;b"])
def test_parse_target_invalid(bad):
    with pytest.raises(ProbeError):
        parse_target(bad)


def test_with_credentials_replaces_login():
    assert with_credentials("rtsp://old:pw@h:554/x?a=1", "new", "p w") == (
        "rtsp://new:p%20w@h:554/x?a=1"
    )
    assert with_credentials("rtsp://old:pw@h/x", "", "") == "rtsp://h/x"


def test_parse_reolink_devinfo():
    ok = [
        {
            "cmd": "GetDevInfo",
            "code": 0,
            "value": {"DevInfo": {"model": "RLN8-410", "channelNum": 8}},
        }
    ]
    assert parse_reolink_devinfo(ok) == ("ok", {"model": "RLN8-410", "channels": 8})
    denied = [{"cmd": "GetDevInfo", "code": 1, "error": {"detail": "login failed"}}]
    assert parse_reolink_devinfo(denied) == ("auth", {})
    assert parse_reolink_devinfo({"html": 1}) == ("none", {})
    assert parse_reolink_devinfo([]) == ("none", {})


def test_parse_instar_model():
    assert parse_instar_model('var model="IN-9408 2K+";\nvar hwname="x";') == "IN-9408 2K+"
    assert parse_instar_model("<html>login</html>") is None


class FakeProber(probe.Prober):
    """Prober with fixed HTTP answers and a set of working RTSP paths."""

    def __init__(self, reolink=None, instar=None, working=(), auth=False, reachable=True):
        super().__init__(session=None)
        self._r, self._i, self._working, self._auth, self._reach = (
            reolink,
            instar,
            working,
            auth,
            reachable,
        )

    async def _reolink(self, target):
        self.reachable = self.reachable or self._reach
        return self._r

    async def _instar(self, target):
        return self._i

    async def stream(self, url):
        if self._auth:
            self.auth_failed = True
            return "auth"
        return "ok" if any(url.endswith(p) for p in self._working) else "fail"


def run(prober, address="192.168.1.20", user="admin", pwd="pw"):
    return asyncio.run(prober.probe(parse_target(address, user, pwd)))


def test_probe_reolink_default_paths():
    result = run(
        FakeProber(
            reolink={"model": "RLC-810A", "channels": 1, "use_https": True},
            working=("/h264Preview_01_main",),
        )
    )
    assert result["ok"] and result["type"] == "reolink" and result["model"] == "RLC-810A"
    assert result["warning"] == ""
    assert "rtsp_main" not in result["camera"]  # the app's default paths work


def test_probe_reolink_h265_and_rtsp_off():
    result = run(
        FakeProber(
            reolink={"model": "X", "channels": 1, "use_https": False}, working=("/Preview_01_main",)
        )
    )
    assert result["camera"]["rtsp_main"].endswith("/Preview_01_main")
    assert result["camera"]["rtsp_sub"].endswith("/Preview_01_sub")
    result = run(FakeProber(reolink={"model": "X", "channels": 1, "use_https": True}))
    assert result["ok"] and result["warning"] == "rtsp_unavailable"


def test_probe_generic_and_failures():
    result = run(FakeProber(working=("/stream1",)))
    assert result["type"] == "generic"
    assert result["camera"]["rtsp_main"] == "rtsp://admin:pw@192.168.1.20:554/stream1"
    assert result["camera"]["rtsp_sub"].endswith("/stream2")
    assert run(FakeProber(working=("/11",)))["type"] == "instar"
    assert run(FakeProber(auth=True)) == {"ok": False, "reason": "auth_failed"}
    assert run(FakeProber()) == {"ok": False, "reason": "not_detected"}
    assert run(FakeProber(reachable=False)) == {"ok": False, "reason": "unreachable"}


def test_probe_rtsp_url():
    result = run(
        FakeProber(working=("/h264Preview_01_main",)), "rtsp://10.0.0.5:554/h264Preview_01_main"
    )
    assert result["type"] == "generic"
    assert result["camera"]["rtsp_sub"] == "rtsp://admin:pw@10.0.0.5:554/h264Preview_01_sub"
