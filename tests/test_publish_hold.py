"""A DTLS camera's publish carries on into the camera's next session.

An A000088 ends its own session now and then and the serve loop reopens it at
once. Each session used to publish anew, and go2rtc (1.9.14 and 1.9.15) neither
moves a stream's readers to the new publisher nor closes them: Home Assistant's
go2rtc, pulling the stream from another one, sat out its 5 s read timeout for a
reopen that took 2.5 s, and a reader on the publishing go2rtc never saw another
picture. ``tests/test_rtsp_publish_go2rtc.py`` measures that against the real
thing; these hold the parts: one connection and one RTP timeline across the
sessions, and no publish left behind by a camera that is not coming back.
"""

import asyncio
import queue
import threading
import time

import pytest

from aidot_cameras.camera import client as cc
from aidot_cameras.camera import rtsp_publish as rp
from aidot_cameras.exceptions import AidotCameraBusy

from tests.keepalive_driver import DtlsServeRun, FakeDtlsSession
from tests.test_dtls_serve_backoff import _close_pc_after
from tests.test_rtsp_publish import _wait, go2rtc  # noqa: F401 (a fixture)

URL = "rtsp://127.0.0.1:18555/aidot_cam"

# --------------------------------------------------------------------------- #
# The timeline                                                                 #
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("policy", ["hybrid", "steered"])
@pytest.mark.parametrize(
    "first",
    [5_000_000, 1_000_000 + 9000, 1_000_000 + 6000, 40],
    ids=["far ahead", "one frame ahead", "same", "behind"],
)
def test_a_new_source_moves_the_output_by_the_wall_time(policy, first):
    """Whatever the next camera session's clock starts from - a value one frame
    on from the last would otherwise be taken for the next frame."""
    tl = rp.RtpTimeline(90000, policy=policy)
    tl.stamp(1_000_000, 10.0)
    seq, out = tl.stamp(1_006_000, 10.0 + 1 / 15)
    ssrc = tl.ssrc
    tl.new_source()
    seq2, out2 = tl.stamp(first, 12.5 + 1 / 15)
    assert (out2 - out) & 0xFFFFFFFF == pytest.approx(2.5 * 90000, abs=2)
    assert (seq2 - seq) & 0xFFFF == 1 and tl.ssrc == ssrc
    # And from there the camera's own spacing again.
    assert (tl.stamp(first, 12.6)[1] - out2) & 0xFFFFFFFF == 0
    _seq, out3 = tl.stamp(first + 6000, 12.5 + 2 / 15)
    assert (out3 - out2) & 0xFFFFFFFF == pytest.approx(6000, abs=60)


# --------------------------------------------------------------------------- #
# What keeps it                                                                #
# --------------------------------------------------------------------------- #


class _Pub:
    def __init__(self):
        self.alive, self.closed = True, 0

    def close(self, teardown=True):
        self.alive = False
        self.closed += 1


class _Line:
    def __init__(self, url=URL):
        self.url, self.pub = url, _Pub()


def test_a_parked_publish_is_taken_once():
    hold, line = rp.PublishHold(), _Line()
    assert hold.park(line)
    assert hold.take(URL) is line
    assert hold.take(URL) is None
    assert line.pub.closed == 0


def test_a_publish_nobody_takes_is_ended():
    hold, line = rp.PublishHold(seconds=0.05), _Line()
    assert hold.park(line)
    assert _wait(lambda: line.pub.closed == 1)
    assert hold.take(URL) is None


def test_a_publish_taken_in_time_outlives_the_timer():
    hold, line = rp.PublishHold(seconds=0.1), _Line()
    hold.park(line)
    assert hold.take(URL) is line
    time.sleep(0.25)
    assert line.pub.closed == 0


def test_a_dead_publish_or_one_to_another_address_is_not_handed_on():
    hold = rp.PublishHold()
    elsewhere, dead = _Line("rtsp://127.0.0.1:1/other"), _Line()
    hold.park(elsewhere)
    assert hold.take(URL) is None
    assert _wait(lambda: elsewhere.pub.closed == 1)
    hold.park(dead)
    dead.pub.alive = False  # go2rtc restarted while it was kept
    assert hold.take(URL) is None
    assert not hold.park(dead)


def test_after_a_drop_nothing_is_kept_until_the_next_publish():
    """The serve loop drops it while the publish thread may still be finishing:
    what that thread then parks must not outlive the decision."""
    hold, line, late = rp.PublishHold(), _Line(), _Line()
    hold.park(line)
    hold.drop()
    assert _wait(lambda: line.pub.closed == 1)
    assert not hold.park(late)
    assert hold.take(URL) is None
    assert hold.park(late)


# --------------------------------------------------------------------------- #
# Two sessions in one publish                                                  #
# --------------------------------------------------------------------------- #

_KEY = b"\0\0\0\1\x67" + b"s" * 8 + b"\0\0\0\1\x68ppp" + b"\0\0\0\1\x65" + b"k" * 90
_DELTA = b"\0\0\0\1\x41" + b"d" * 40


class _Ts:
    """A camera session's input to the in-sync TS."""

    def __init__(self):
        self.v, self.a = [], []

    def video(self, au, media, kf):
        self.v.append(media)

    def aac(self, au, media):
        self.a.append(media)


def _session(srv, hold, base, *, secs=0.6, key=True, ts=None):
    """One camera session of ``secs`` whose clocks start at ``base``."""
    vq, aq, stop, res = queue.Queue(), queue.Queue(), threading.Event(), {}
    t = threading.Thread(
        target=rp.dtls_rtp_publish_run,
        args=(vq, aq, srv.url(), [0.0], stop),
        kwargs={"result": res, "hold": hold, "ts_session": ts},
        daemon=True,
    )
    t.start()
    began = time.monotonic()
    for i in range(int(secs * 25)):
        vq.put(
            (
                _KEY if key and i % 10 == 0 else _DELTA,
                base + 3600 * i,
                key and i % 10 == 0,
            )
        )
        aq.put((b"\xd5" * 320, base + 320 * i))
        time.sleep(max(0.0, began + (i + 1) / 25 - time.monotonic()))
    stop.set()
    t.join(5)
    assert not t.is_alive()
    return res


def _rtp(srv, channel):
    return [(rp.parse_rtp(p), p[8:12]) for ch, p in srv.frames if ch == channel]


def test_the_next_session_goes_on_in_the_same_publish(go2rtc, monkeypatch):  # noqa: F811
    monkeypatch.setenv("AIDOT_PUBLISH_AAC", "1")
    hold, ts = rp.PublishHold(), _Ts()
    first = _session(go2rtc, hold, 1_000_000)
    n = {ch: len(_rtp(go2rtc, ch)) for ch in (0, 2, 4)}
    time.sleep(1.0)
    second = _session(go2rtc, hold, 77, ts=ts)
    hold.drop()
    assert _wait(lambda: "TEARDOWN" in go2rtc.requests)

    assert go2rtc.requests.count("ANNOUNCE") == 1
    assert "error" not in first and "error" not in second
    for ch, rate in ((0, 90000), (2, 8000), (4, 48000)):
        packets = _rtp(go2rtc, ch)
        assert len(packets) > n[ch] > 0
        assert len({ssrc for _, ssrc in packets}) == 1
        seqs = [p[2] for p, _ in packets]
        assert all((b - a) & 0xFFFF == 1 for a, b in zip(seqs, seqs[1:])), ch
        # Its timestamps have moved by the time that passed: about 1 s of gap
        # and 0.6 s on either side, on every track, whatever the camera's said.
        moved = ((packets[-1][0][3] - packets[0][0][3]) & 0xFFFFFFFF) / rate
        assert moved == pytest.approx(2.2, abs=0.35), ch
    # Each session's counts are its own.
    assert first["packets"] + second["packets"] == len(go2rtc.frames)
    assert 0 < second["aac_frames"] < len(_rtp(go2rtc, 4))
    # The TS is a new session: from 0, and without the silence of the gap.
    assert ts.v[0] == 0
    assert ts.v[-1] == pytest.approx(0.56 * 90000, rel=0.2)
    assert 0 <= ts.a[0] < 0.2 * 48000
    assert ts.a[-1] < 0.8 * 48000


def test_a_session_without_a_picture_is_not_waited_for(go2rtc):  # noqa: F811
    hold = rp.PublishHold()
    _session(go2rtc, hold, 0, secs=0.3)
    _session(go2rtc, hold, 0, secs=0.3, key=False)
    assert _wait(lambda: "TEARDOWN" in go2rtc.requests)
    assert hold.take(go2rtc.url()) is None


def test_a_publish_go2rtc_dropped_is_not_carried_on(go2rtc):  # noqa: F811
    hold = rp.PublishHold()
    _session(go2rtc, hold, 0, secs=0.3)
    go2rtc.drop_publisher()  # go2rtc restarted in the gap
    assert _wait(lambda: hold._kept is None or not hold._kept.pub.alive)
    res = _session(go2rtc, hold, 0, secs=0.3)
    hold.drop()
    assert "error" not in res
    assert go2rtc.requests.count("ANNOUNCE") == 2


def test_a_publish_that_lost_its_aac_is_not_carried_on(
    go2rtc,  # noqa: F811
    monkeypatch,
):
    """Its encoder stays off for good; the next publish makes a new one."""
    monkeypatch.setenv("AIDOT_PUBLISH_AAC", "1")
    real = rp.make_aac_track

    def _failing(*a, **k):
        aac = real(*a, **k)
        aac.failed = True
        return aac

    monkeypatch.setattr(rp, "make_aac_track", _failing)
    hold = rp.PublishHold()
    _session(go2rtc, hold, 0, secs=0.3)
    assert hold.take(go2rtc.url()) is None
    assert _wait(lambda: "TEARDOWN" in go2rtc.requests)


def test_without_a_hold_the_publish_ends_with_its_session(go2rtc):  # noqa: F811
    _session(go2rtc, None, 0, secs=0.3)
    assert _wait(lambda: "TEARDOWN" in go2rtc.requests)


# --------------------------------------------------------------------------- #
# What the serve loop does with it                                             #
# --------------------------------------------------------------------------- #


def _serve(monkeypatch, make_camera_device_client, sessions, *, viewer=None, **kw):
    """The real serve loop, its publish threads each taking and parking a line
    as the real one does. Returns the run and what each publish began with."""
    cam = make_camera_device_client("A000088")
    cam._stream_idle_opt = 0.3 if viewer is not None else 0.0
    run = DtlsServeRun(monkeypatch, cam, sessions, url=URL, viewer=viewer, **kw)
    lines, began = [], []

    def _publish(vq, aq, url, progress, stop, *, hold=None, **_kw):
        line = hold.take(url)
        began.append(line)
        if line is None:
            line = _Line(url)
            lines.append(line)
        while not stop.is_set():
            progress[0] = time.monotonic()
            stop.wait(0.002)
        if not hold.park(line):
            line.pub.close()

    monkeypatch.setattr(cc, "dtls_rtp_publish_run", _publish)
    open_ = cam.async_open_webrtc_stream

    async def _open(**kwargs):
        # What was still published while the camera was being asked.
        asked.append([ln for ln in lines if ln.pub.alive])
        out = await open_(**kwargs)
        if isinstance(out, Exception):
            raise out
        return out

    asked: list = []
    cam.async_open_webrtc_stream = _open
    return run, lines, began, asked


def _published_in_waits(run, lines):
    """Cut the loop's waits between opens short; whether the first publish was
    still up in each, given a moment to be closed on its own thread."""
    seen: list = []
    real = run.client._chunked_wait

    async def _chunked_wait(delay, **kw):
        await asyncio.to_thread(_wait, lambda: not lines[0].pub.alive, 1.0)
        seen.append(lines[0].pub.alive)
        await real(0)

    run.client._chunked_wait = _chunked_wait
    return seen


def test_a_lasting_session_that_ends_hands_its_publish_on(
    monkeypatch, make_camera_device_client
):
    monkeypatch.setenv("AIDOT_DTLS_SHORT_SESSION_S", "0.1")
    run, lines, began, _asked = _serve(
        monkeypatch,
        make_camera_device_client,
        [FakeDtlsSession(), FakeDtlsSession()],
        timeout=2.5,
    )
    _close_pc_after(run.client, 0.4)
    run.run("_dtls_serve_loop")
    assert run.opens >= 2 and len(lines) == 1
    assert began == [None, lines[0]]
    # The loop has ended, so nothing is left published.
    assert _wait(lambda: not lines[0].pub.alive)
    assert run.client._publish_hold is None


def test_a_camera_that_is_paced_is_not_left_published(
    monkeypatch, make_camera_device_client
):
    monkeypatch.setenv("AIDOT_DTLS_SHORT_SESSION_S", "30")
    run, lines, began, _asked = _serve(
        monkeypatch,
        make_camera_device_client,
        [FakeDtlsSession(), FakeDtlsSession()],
        timeout=3.0,
    )
    _close_pc_after(run.client, 0.3)
    published = _published_in_waits(run, lines)
    run.run("_dtls_serve_loop")
    assert published[0] is False
    assert began[:2] == [None, None]


def test_a_camera_that_refuses_the_reopen_is_not_left_published(
    monkeypatch, make_camera_device_client
):
    """Busy, or not answering: it must not go on looking live."""
    monkeypatch.setenv("AIDOT_DTLS_SHORT_SESSION_S", "0.1")
    run, lines, began, asked = _serve(
        monkeypatch,
        make_camera_device_client,
        [FakeDtlsSession(), AidotCameraBusy(-50002), FakeDtlsSession()],
        timeout=3.0,
    )
    _open = run.client.async_open_webrtc_stream

    async def _open_then_close(**kwargs):
        out = await _open(**kwargs)
        asyncio.get_running_loop().call_later(
            0.4, setattr, out._pc, "connectionState", "closed"
        )
        return out

    run.client.async_open_webrtc_stream = _open_then_close
    published = _published_in_waits(run, lines)
    run.run("_dtls_serve_loop")
    assert asked[1] == [lines[0]]  # kept while the camera is asked,
    assert published[0] is False  # gone once it has refused.
    assert began[:2] == [None, None]


def test_an_idle_release_leaves_nothing_published(
    monkeypatch, make_camera_device_client
):
    monkeypatch.setenv("AIDOT_STREAM_STARTUP_GRACE_S", "0.3")
    run, lines, _began, _asked = _serve(
        monkeypatch,
        make_camera_device_client,
        [FakeDtlsSession()],
        viewer=lambda elapsed: False,
        timeout=3.0,
    )
    dropped_first = []
    deregister = run.client._deregister_go2rtc

    async def _deregister():
        dropped_first.append(run.client._publish_hold._kept is None)
        await deregister()

    run.client._deregister_go2rtc = _deregister
    run.run("_dtls_serve_loop")
    assert run.dormant[0]["release_url"] is True
    assert dropped_first == [True]
    assert _wait(lambda: not lines[0].pub.alive)
