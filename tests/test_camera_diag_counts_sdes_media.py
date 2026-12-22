"""scripts/camera_diag.py: a camera that streams is not reported as "NO MEDIA".

The probe counted media through ``on_frame``. An SDES session (the battery and
PTZ models) decodes nothing in-process and never calls it, so every SDES
camera was reported "frames=0 (NO MEDIA)" and failed the run while streaming.
The probe now reads the session's own count (``SdesSession.media_stats``)
where there are no frames to count.
"""

import asyncio
import os
import sys

import pytest

sys.path.insert(
    0,
    os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts"
    ),
)

import camera_diag  # noqa: E402

from aidot_cameras.const import CONF_NAME  # noqa: E402


class _Session:
    stopped = False

    async def stop(self):
        self.stopped = True


class _CountingSession(_Session):
    """Counts its own media, as an SDES session does; ``rate`` packets a read."""

    def __init__(self, rate, **extra):
        self._rate = rate
        self._packets = 0
        self._extra = extra

    def media_stats(self):
        self._packets += self._rate
        return {
            "packets": self._packets,
            "bytes": self._packets * 1000,
            "last_media_monotonic": 0.0,
            "video_pt": 96 if self._packets else None,
            "audio_pt": 8 if self._packets else None,
            "media_path": "direct" if self._packets else None,
            **self._extra,
        }


class _FrameSession(_Session):
    """Decodes in-process, as a DTLS session does: frames, and no count."""

    async def get_stats(self):
        return {"ice": [], "inbound": []}


class _Camera:
    def __init__(self, session, frames=0, model="LK.IPC.A001513"):
        self.info = type("Info", (), {"model_id": model})()
        self._session = session
        self._frames = frames

    def update_status_from_device(self, _device):
        return type("Status", (), {"wifi_rssi": -55})()

    async def async_open_webrtc_stream(self, *, on_frame, **_kw):
        for _ in range(self._frames):
            on_frame(object())
        return self._session


class _Client:
    def __init__(self, camera):
        self._camera = camera

    def get_device_client(self, _device):
        return self._camera


def _diag(session, frames=0, hold=0.25):
    client = _Client(_Camera(session, frames=frames))
    return asyncio.run(camera_diag._diag_one(client, {CONF_NAME: "cam"}, hold))


@pytest.fixture(autouse=True)
def _fast_samples(monkeypatch):
    monkeypatch.setattr(camera_diag, "_SAMPLE_S", 0.05)


def test_a_session_that_counted_packets_passes_without_a_frame(capsys):
    session = _CountingSession(rate=40, lost=2, late=1, duplicate=7)
    assert _diag(session) is True
    out = capsys.readouterr().out
    assert "NO MEDIA" not in out
    assert "=> PASS" in out
    assert "packets=" in out and "counted by the bridge" in out
    assert "first media: within +" in out
    assert "pkts/sample:" in out
    assert "media path: direct  video_pt=96 audio_pt=8" in out
    assert "lost=2 late=1 duplicate=7" in out
    assert session.stopped


def test_a_session_that_counted_nothing_is_still_no_media(capsys):
    session = _CountingSession(rate=0)
    assert _diag(session) is False
    out = capsys.readouterr().out
    assert "frames=0 (NO MEDIA)" in out
    assert "=> NO MEDIA" in out
    assert session.stopped


def test_frames_are_reported_as_before_where_the_transport_decodes(capsys):
    session = _FrameSession()
    assert _diag(session, frames=5) is True
    out = capsys.readouterr().out
    assert "frames=5" in out
    assert "counted by the bridge" not in out
    assert "=> PASS" in out


def test_no_frames_and_no_count_is_no_media(capsys):
    assert _diag(_FrameSession()) is False
    assert "=> NO MEDIA" in capsys.readouterr().out


def test_a_count_that_cannot_be_read_is_not_media():
    class _Broken(_Session):
        def media_stats(self):
            raise RuntimeError("torn down")

    assert camera_diag._media_stats(_Broken()) is None
    assert _diag(_Broken()) is False


def test_the_hold_samples_only_a_session_that_counts():
    counted = asyncio.run(camera_diag._hold(_CountingSession(rate=10), 0.2))
    assert len(counted) >= 2
    assert [n for _, n in counted] == sorted(n for _, n in counted)
    assert asyncio.run(camera_diag._hold(_FrameSession(), 0.05)) == []


def test_seconds_with_no_media_after_the_first_are_named(capsys):
    samples = [(1.0, 0), (2.0, 50), (3.0, 50), (4.0, 90)]
    camera_diag._report_counted(samples, {"packets": 90, "bytes": 9000}, 2.0)
    out = capsys.readouterr().out
    assert "first media: within +4.0s of the open" in out
    assert "pkts/sample:   0  50   0  40" in out
    assert "samples with no media after the first: t=3s" in out
    assert "media path: unknown" in out
    assert "lost=" not in out
