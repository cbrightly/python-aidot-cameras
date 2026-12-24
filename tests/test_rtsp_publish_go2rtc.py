"""Direct publish against a REAL go2rtc binary (CI pins the version HA ships: 1.9.15 since HA 2026.11).

Skipped unless a go2rtc binary is available: ``AIDOT_GO2RTC_BIN`` or
``go2rtc`` on PATH. The stream is defined the way the HA integration defines
it - with a source that fails fast - because go2rtc refuses a publish into a
stream that does not exist and cannot create an empty one.

Each test publishes real H.264 (encoded here with PyAV) plus PCMA, then reads
it back from go2rtc over RTSP and decodes it - so codecs, channel mapping,
packetization and timestamps are all checked by go2rtc and FFmpeg, not by our
own parser.
"""

from __future__ import annotations

import asyncio
import os
import queue
import shutil
import socket
import subprocess
import threading
import time
import urllib.request

import pytest

av = pytest.importorskip("av")

from aidot_cameras.camera import rtsp_publish as rp  # noqa: E402

GO2RTC = os.environ.get("AIDOT_GO2RTC_BIN") or shutil.which("go2rtc")
pytestmark = pytest.mark.skipif(not GO2RTC, reason="no go2rtc binary")


def _free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def _cfg(api, rtsp, extra_src=None):
    src = f"  aidot_cam:\n    - rtsp://127.0.0.1:{_free_port()}/placeholder\n"
    if extra_src:
        src += f'    - "{extra_src}"\n'
    return (
        f'api:\n  listen: "127.0.0.1:{api}"\n'
        f'rtsp:\n  listen: "127.0.0.1:{rtsp}"\n'
        'webrtc:\n  listen: ""\n'
        "exec:\n  allow_paths:\n    - ffmpeg\n"
        "log:\n  level: debug\n"
        "streams:\n" + src
    )


@pytest.fixture
def go2rtc(tmp_path):
    api, rtsp = _free_port(), _free_port()
    cfg = tmp_path / "go2rtc.yaml"
    cfg.write_text(
        f'api:\n  listen: "127.0.0.1:{api}"\n'
        f'rtsp:\n  listen: "127.0.0.1:{rtsp}"\n'
        'webrtc:\n  listen: ""\n'
        "log:\n  level: debug\n"
        "streams:\n"
        f"  aidot_cam: rtsp://127.0.0.1:{_free_port()}/placeholder\n"
    )
    log = open(tmp_path / "go2rtc.log", "wb")
    proc = subprocess.Popen([GO2RTC, "-config", str(cfg)], stdout=log, stderr=log)
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{api}/api", timeout=1)
            break
        except Exception:
            time.sleep(0.1)
    else:
        proc.kill()
        pytest.fail("go2rtc did not start")
    yield {"api": api, "rtsp": rtsp, "log": tmp_path / "go2rtc.log"}
    proc.terminate()
    proc.wait(5)
    log.close()


def _encode_h264_aus(n=60, fps=15):
    """``n`` Annex-B access units of a moving test pattern, GOP 15."""
    ctx = av.CodecContext.create("libx264", "w")
    ctx.width, ctx.height = 320, 240
    ctx.pix_fmt = "yuv420p"
    from fractions import Fraction

    ctx.time_base = Fraction(1, fps)
    ctx.framerate = Fraction(fps, 1)
    ctx.options = {"tune": "zerolatency", "profile": "baseline", "g": "15", "bf": "0"}
    import numpy as np

    aus = []
    for i in range(n):
        img = np.zeros((240, 320, 3), dtype=np.uint8)
        img[:, (i * 5) % 320 :] = (i * 4) % 255
        frame = av.VideoFrame.from_ndarray(img, format="rgb24").reformat(
            format="yuv420p"
        )
        frame.pts = i
        for pkt in ctx.encode(frame):
            aus.append((bytes(pkt), pkt.is_keyframe))
    for pkt in ctx.encode(None):
        aus.append((bytes(pkt), pkt.is_keyframe))
    return aus


def _wait_for_publisher(api_port, name="aidot_cam", timeout=10.0):
    """Wait until go2rtc lists a pushed producer (one with no dial ``url``) -
    the same check the HA integration's ``_await_publisher_attached`` makes
    before handing a viewer the stream."""
    import json

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(
                f"http://127.0.0.1:{api_port}/api/streams?src={name}", timeout=1
            ) as r:
                info = json.load(r)
            if any(not p.get("url") for p in info.get("producers") or []):
                return True
        except Exception:
            pass
        time.sleep(0.1)
    return False


def _read_back(url, want_frames=20, timeout=20.0):
    """Decode video from go2rtc; return (codec names, decoded frame count)."""
    result = {}

    def run():
        try:
            c = av.open(url, options={"rtsp_transport": "tcp", "timeout": "10000000"})
            result["codecs"] = sorted(s.codec_context.name for s in c.streams)
            n = 0
            for f in c.decode(video=0):
                n += 1
                if n >= want_frames:
                    break
            result["frames"] = n
            c.close()
        except Exception as exc:  # surfaced below
            result["error"] = repr(exc)

    t = threading.Thread(target=run, daemon=True)
    t.start()
    t.join(timeout)
    return result


def test_dtls_runner_through_real_go2rtc(go2rtc):
    aus = _encode_h264_aus()
    vq, aq = queue.Queue(), queue.Queue()
    progress, stop, res = [0.0], threading.Event(), {}
    url = f"rtsp://127.0.0.1:{go2rtc['rtsp']}/aidot_cam"
    t = threading.Thread(
        target=rp.dtls_rtp_publish_run,
        args=(vq, aq, url, progress, stop),
        kwargs={"result": res, "device_id": "it"},
        daemon=True,
    )
    t.start()

    def feed():
        k = 0
        while not stop.is_set():
            data, kf = aus[k % len(aus)]
            ts = k * 6000
            vq.put((data, ts, kf))
            aq.put((b"\xd5" * 160, k * 533))
            k += 1
            time.sleep(1 / 15)

    threading.Thread(target=feed, daemon=True).start()
    try:
        assert _wait_for_publisher(go2rtc["api"])
        out = _read_back(url)
    finally:
        stop.set()
        t.join(5)
    assert "error" not in out, (out, go2rtc["log"].read_text()[-3000:])
    assert out["codecs"] == ["h264", "pcm_alaw"]
    assert out["frames"] >= 20
    assert "error" not in res


@pytest.fixture
def second_go2rtc(go2rtc, tmp_path):
    """Another go2rtc reading ``aidot_cam`` from the first, as Home Assistant's
    own one reads the stream this library publishes to another."""
    api, rtsp = _free_port(), _free_port()
    cfg = tmp_path / "second.yaml"
    cfg.write_text(
        f'api:\n  listen: "127.0.0.1:{api}"\n'
        f'rtsp:\n  listen: "127.0.0.1:{rtsp}"\n'
        'webrtc:\n  listen: ""\n'
        "log:\n  level: debug\n"
        "streams:\n"
        f"  aidot_cam: rtsp://127.0.0.1:{go2rtc['rtsp']}/aidot_cam\n"
    )
    log = open(tmp_path / "second.log", "wb")
    proc = subprocess.Popen([GO2RTC, "-config", str(cfg)], stdout=log, stderr=log)
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{api}/api", timeout=1)
            break
        except Exception:
            time.sleep(0.1)
    else:
        proc.kill()
        pytest.fail("the second go2rtc did not start")
    yield {"api": api, "rtsp": rtsp, "log": tmp_path / "second.log"}
    proc.terminate()
    proc.wait(5)
    log.close()


class _Watcher:
    """Reads a stream until closed, noting when each video packet came and the
    stream time it carried."""

    def __init__(self, url):
        self.seen: list = []
        self._closing = False
        self._t = threading.Thread(target=self._run, args=(url,), daemon=True)
        self._t.start()

    def _run(self, url):
        c = av.open(url, options={"rtsp_transport": "tcp", "timeout": "20000000"})
        try:
            for p in c.demux(video=0):
                if self._closing:
                    return
                if p.pts is not None:
                    self.seen.append((time.monotonic(), float(p.pts * p.time_base)))
        finally:
            c.close()

    def close(self):
        self._closing = True
        self._t.join(5)

    def hole(self, since):
        """The longest it went without a packet from ``since`` until now."""
        at = [t for t, _ in self.seen if t >= since - 0.5] + [time.monotonic()]
        return max(b - a for a, b in zip(at, at[1:]))


class _CameraSession:
    """One camera session published as the DTLS serve does, clocks from ``base``."""

    def __init__(self, url, aus, base, hold):
        self._vq, self._aq = queue.Queue(), queue.Queue()
        self._feeding, self._stop = True, threading.Event()
        self._pub = threading.Thread(
            target=rp.dtls_rtp_publish_run,
            args=(self._vq, self._aq, url, [0.0], self._stop),
            kwargs={"device_id": "it", "hold": hold},
            daemon=True,
        )
        self._pub.start()
        threading.Thread(target=self._feed, args=(aus, base), daemon=True).start()

    def _feed(self, aus, base):
        k = 0
        while self._feeding:
            data, kf = aus[k % len(aus)]
            self._vq.put((data, base + k * 6000, kf))
            self._aq.put((b"\xd5" * 160, base + k * 533))
            k += 1
            time.sleep(1 / 15)

    def ends(self):
        """The camera closes it; returns when its last media was."""
        self._feeding = False
        at = time.monotonic()
        time.sleep(0.4)  # the serve loop polls twice a second
        self._stop.set()
        self._pub.join(5)
        return at


def _publishers(api_port):
    import json

    with urllib.request.urlopen(
        f"http://127.0.0.1:{api_port}/api/streams?src=aidot_cam", timeout=2
    ) as r:
        info = json.load(r)
    return [p for p in info.get("producers") or [] if not p.get("url")]


def test_readers_ride_over_a_camera_that_reopens(go2rtc, second_go2rtc):
    """The camera closes its session and is back 2.5 s later.

    Published anew, the reader on a second go2rtc waits 5 s for it (that go2rtc
    sits out its read timeout on the stream it has) and the reader on the first
    never gets another picture: go2rtc leaves both on the publisher that went.
    Carried on, both miss only the time the camera was away.
    """
    url = f"rtsp://127.0.0.1:{go2rtc['rtsp']}/aidot_cam"
    aus, hold = _encode_h264_aus(), rp.PublishHold("it")
    session = _CameraSession(url, aus, 1_000_000, hold)
    watchers = []
    try:
        assert _wait_for_publisher(go2rtc["api"])
        time.sleep(1.0)
        watchers = [
            _Watcher(url),
            _Watcher(f"rtsp://127.0.0.1:{second_go2rtc['rtsp']}/aidot_cam"),
        ]
        time.sleep(4.0)
        assert all(w.seen for w in watchers)
        closed = session.ends()
        time.sleep(2.1)
        session = _CameraSession(url, aus, 3_000_000_000, hold)
        time.sleep(4.0)
        logs = second_go2rtc["log"].read_text()[-3000:]
        for w in watchers:
            assert w.hole(closed) < 3.5, logs
            # And in stream time too: no jump for a player or a recording.
            wall = w.seen[-1][0] - closed
            before = [ts for t, ts in w.seen if t <= closed][-1]
            assert w.seen[-1][1] - before == pytest.approx(wall, abs=0.7)
        assert "i/o timeout" not in logs
        assert len(_publishers(go2rtc["api"])) == 1
    finally:
        session.ends()
        hold.drop()
        for w in watchers:
            w.close()


def test_a_camera_that_does_not_come_back_ends_its_publish(go2rtc, second_go2rtc):
    """Kept for a moment, then gone: go2rtc lists no publisher, and the second
    go2rtc gives its connection up as it does today."""
    url = f"rtsp://127.0.0.1:{go2rtc['rtsp']}/aidot_cam"
    hold = rp.PublishHold("it", seconds=1.0)
    session = _CameraSession(url, _encode_h264_aus(), 0, hold)
    watcher = None
    try:
        assert _wait_for_publisher(go2rtc["api"])
        time.sleep(1.0)
        watcher = _Watcher(f"rtsp://127.0.0.1:{second_go2rtc['rtsp']}/aidot_cam")
        time.sleep(3.0)
        assert watcher.seen
        session.ends()
        assert len(_publishers(go2rtc["api"])) == 1
        time.sleep(1.5)
        assert _publishers(go2rtc["api"]) == []
        assert _wait_in_log(second_go2rtc["log"], "i/o timeout", 6.0)
    finally:
        session.ends()
        hold.drop()
        if watcher is not None:
            watcher._closing = True


def test_loopback_publisher_through_real_go2rtc(go2rtc):
    """The SDES shape: RTP over loopback UDP -> Popen-compatible publisher."""
    aus = _encode_h264_aus()
    a_port, v_port = _free_port(), _free_port()
    serve_sdp = (
        "v=0\r\no=- 1 1 IN IP4 0.0.0.0\r\ns=aidot-tutk-rx\r\nt=0 0\r\n"
        f"m=audio {a_port} RTP/AVP 8\r\nc=IN IP4 127.0.0.1\r\n"
        "a=rtpmap:8 PCMA/8000\r\na=rtcp-mux\r\n"
        f"m=video {v_port} RTP/AVP 96\r\nc=IN IP4 127.0.0.1\r\n"
        "a=rtpmap:96 H264/90000\r\n"
        "a=fmtp:96 level-asymmetry-allowed=1;packetization-mode=1;"
        "profile-level-id=42e01f\r\na=rtcp-mux\r\n"
    )
    url = f"rtsp://127.0.0.1:{go2rtc['rtsp']}/aidot_cam"
    proc = rp.LoopbackRtpPublisher(serve_sdp, url, device_id="it", input_timeout_s=10)
    stop = threading.Event()

    def feed():
        tx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        seq = 0
        k = 0
        # A camera-style clock, including an A001513-style ~1.7 s backward
        # step every 8 frames (the camera does it every ~30 s; compressed
        # here), which the timeline must absorb.
        cam_ts = 1_000_000
        while not stop.is_set():
            data, _kf = aus[k % len(aus)]
            cam_ts += 6000
            if k and k % 8 == 0:
                cam_ts -= 153_000
            for payload, marker in rp.packetize_h264(data):
                seq += 1
                tx.sendto(
                    rp.build_rtp(96, marker, seq, cam_ts, 0x1111, payload),
                    ("127.0.0.1", v_port),
                )
            tx.sendto(
                rp.build_rtp(8, False, k, k * 533, 0x2222, b"\xd5" * 160),
                ("127.0.0.1", a_port),
            )
            k += 1
            time.sleep(1 / 15)
        tx.close()

    threading.Thread(target=feed, daemon=True).start()
    try:
        assert _wait_for_publisher(go2rtc["api"])
        out = _read_back(url)
    finally:
        stop.set()
        proc.terminate()
        rc = proc.wait(5)
    assert "error" not in out, (out, go2rtc["log"].read_text()[-3000:])
    assert out["codecs"] == ["h264", "pcm_alaw"]
    assert out["frames"] >= 20
    assert rc == rp.EXIT_TERMINATED
    assert proc.publish_stats()["timestamp_repairs"] >= 1


def test_publish_into_a_missing_stream_fails_fast(go2rtc):
    a_port, v_port = _free_port(), _free_port()
    serve_sdp = (
        f"v=0\r\nm=video {v_port} RTP/AVP 96\r\na=rtpmap:96 H264/90000\r\n"
        f"m=audio {a_port} RTP/AVP 8\r\n"
    )
    url = f"rtsp://127.0.0.1:{go2rtc['rtsp']}/no_such_stream"
    proc = rp.LoopbackRtpPublisher(serve_sdp, url, device_id="it")
    assert proc.wait(8) == rp.EXIT_FAILED


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="no ffmpeg binary")
def test_an_aac_only_consumer_is_served_from_a_pcma_publish(tmp_path):
    """Home Assistant's HLS player takes AAC only, and a direct publish sends
    PCMA. A transcoding source listed after the live one covers exactly that
    consumer: go2rtc starts it on demand and the publisher stays untouched."""
    api, rtsp = _free_port(), _free_port()
    cfg = tmp_path / "go2rtc.yaml"
    cfg.write_text(_cfg(api, rtsp, "ffmpeg:aidot_cam#audio=aac"))
    log = open(tmp_path / "go2rtc.log", "wb")
    proc = subprocess.Popen([GO2RTC, "-config", str(cfg)], stdout=log, stderr=log)
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{api}/api", timeout=1)
            break
        except Exception:
            time.sleep(0.1)
    aus = _encode_h264_aus()
    vq, aq = queue.Queue(), queue.Queue()
    stop = threading.Event()
    url = f"rtsp://127.0.0.1:{rtsp}/aidot_cam"
    t = threading.Thread(
        target=rp.dtls_rtp_publish_run,
        args=(vq, aq, url, [0.0], stop),
        kwargs={"device_id": "it"},
        daemon=True,
    )
    t.start()

    def feed():
        k = 0
        while not stop.is_set():
            data, kf = aus[k % len(aus)]
            vq.put((data, k * 6000, kf))
            aq.put((b"\xd5" * 160, k * 533))
            k += 1
            time.sleep(1 / 15)

    threading.Thread(target=feed, daemon=True).start()
    try:
        assert _wait_for_publisher(api)
        aac = _read_back(url + "?video&audio=aac", want_frames=5)
        pcma = _read_back(url + "?video&audio=pcma", want_frames=5)
    finally:
        stop.set()
        t.join(5)
        proc.terminate()
        proc.wait(5)
        log.close()
    tail = (tmp_path / "go2rtc.log").read_text()[-3000:]
    assert aac.get("codecs") == ["aac", "h264"], (aac, tail)
    assert aac["frames"] >= 5, (aac, tail)
    # The publisher's own audio still reaches a consumer that takes it.
    assert pcma.get("codecs") == ["h264", "pcm_alaw"], (pcma, tail)


def _encode_h265_aus(n=40, fps=15):
    """``n`` Annex-B H.265 access units (VPS/SPS/PPS in-band on keyframes)."""
    from fractions import Fraction

    import numpy as np

    ctx = av.CodecContext.create("libx265", "w")
    ctx.width, ctx.height = 320, 240
    ctx.pix_fmt = "yuv420p"
    ctx.time_base = Fraction(1, fps)
    ctx.framerate = Fraction(fps, 1)
    ctx.options = {"x265-params": "keyint=15:min-keyint=15:bframes=0:repeat-headers=1"}
    aus = []
    for i in range(n):
        img = np.zeros((240, 320, 3), dtype=np.uint8)
        img[:, (i * 5) % 320 :] = (i * 4) % 255
        frame = av.VideoFrame.from_ndarray(img, format="rgb24").reformat(
            format="yuv420p"
        )
        frame.pts = i
        for pkt in ctx.encode(frame):
            aus.append(bytes(pkt))
    for pkt in ctx.encode(None):
        aus.append(bytes(pkt))
    return aus


def _packetize_h265(au, mtu=1200):
    """RFC 7798 payloads for one access unit: single NAL, or FU when too big."""
    out = []
    for nal in rp.split_annexb(au):
        if len(nal) <= mtu:
            out.append((nal, False))
            continue
        typ = (nal[0] >> 1) & 0x3F
        layer_tid = ((nal[0] & 0x01) << 8) | nal[1]
        payload_hdr = bytes(((49 << 1) | (layer_tid >> 8), layer_tid & 0xFF))
        body = nal[2:]
        step = mtu - 3
        for off in range(0, len(body), step):
            chunk = body[off : off + step]
            start, end = off == 0, off + step >= len(body)
            fu = (0x80 if start else 0) | (0x40 if end else 0) | typ
            out.append((payload_hdr + bytes((fu,)) + chunk, False))
    if out:
        out[-1] = (out[-1][0], True)
    return out


def test_h265_publish_through_real_go2rtc(go2rtc):
    """The A001064 answers H.265 in some sessions and this package's SDP names
    no sprop-vps/sps/pps for it, so go2rtc drops that fmtp - the parameter sets
    have to arrive in-band. Publish real H.265 the way the SDES path would and
    read it back decoded."""
    aus = _encode_h265_aus()
    a_port, v_port = _free_port(), _free_port()
    # What the SDES open narrows to when the camera answers H.265 (pt 97).
    serve_sdp = (
        "v=0\r\no=- 1 1 IN IP4 0.0.0.0\r\ns=aidot-tutk-rx\r\nt=0 0\r\n"
        f"m=audio {a_port} RTP/AVP 8\r\nc=IN IP4 127.0.0.1\r\n"
        "a=rtpmap:8 PCMA/8000\r\na=rtcp-mux\r\n"
        f"m=video {v_port} RTP/AVP 97\r\nc=IN IP4 127.0.0.1\r\n"
        "a=rtpmap:97 H265/90000\r\na=fmtp:97 level-id=93\r\na=rtcp-mux\r\n"
    )
    url = f"rtsp://127.0.0.1:{go2rtc['rtsp']}/aidot_cam"
    proc = rp.LoopbackRtpPublisher(serve_sdp, url, device_id="it", input_timeout_s=20)
    stop = threading.Event()

    def feed():
        tx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        seq = ts = k = 0
        while not stop.is_set():
            for payload, marker in _packetize_h265(aus[k % len(aus)]):
                seq += 1
                tx.sendto(
                    rp.build_rtp(97, marker, seq, ts, 0x3333, payload),
                    ("127.0.0.1", v_port),
                )
            ts += 6000
            k += 1
            time.sleep(1 / 15)
        tx.close()

    threading.Thread(target=feed, daemon=True).start()
    try:
        assert _wait_for_publisher(go2rtc["api"])
        out = _read_back(url, want_frames=15)
    finally:
        stop.set()
        proc.terminate()
        proc.wait(5)
    assert "error" not in out, (out, go2rtc["log"].read_text()[-2500:])
    # The audio track is announced from the same serve SDP, so it is listed
    # even though this test publishes no audio.
    assert out["codecs"] == ["hevc", "pcm_alaw"], (
        out,
        go2rtc["log"].read_text()[-2500:],
    )
    assert out["frames"] >= 15, out


# --------------------------------------------------------------------------- #
# Home Assistant's BUNDLED go2rtc                                              #
# --------------------------------------------------------------------------- #


def _bundled_cfg(tmp_path, rtsp_port):
    """go2rtc configured the way Home Assistant configures its bundled copy.

    Taken from homeassistant/components/go2rtc/server.py: no TCP API at all
    (a unix socket instead), RTSP on 127.0.0.1:18554 rather than 8554, and
    only a subset of modules. A camera integration running beside it cannot
    reach its API, while Home Assistant itself can - which is the difference
    that decides whether a camera must be pulled rather than published.
    """
    sock = tmp_path / "go2rtc.sock"
    return (
        "api:\n"
        '  listen: ""\n'
        f'  unix_listen: "{sock}"\n'
        "  local_auth: true\n"
        "exec:\n  allow_paths:\n    - ffmpeg\n"
        f'rtsp:\n  listen: "127.0.0.1:{rtsp_port}"\n'
        'webrtc:\n  listen: ":18555/tcp"\n'
        "log:\n  level: debug\n"
        "streams:\n  aidot_cam:\n"
        f"    - rtsp://127.0.0.1:{_free_port()}/placeholder\n"
    )


@pytest.fixture
def bundled_go2rtc(tmp_path):
    """A go2rtc shaped like Home Assistant's bundled one."""
    rtsp = _free_port()  # stands in for HA's 18554
    cfg = tmp_path / "go2rtc.yaml"
    cfg.write_text(_bundled_cfg(tmp_path, rtsp))
    log = open(tmp_path / "go2rtc.log", "wb")
    proc = subprocess.Popen([GO2RTC, "-config", str(cfg)], stdout=log, stderr=log)
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        s = socket.socket()
        try:
            s.connect(("127.0.0.1", rtsp))
            s.close()
            break
        except OSError:
            time.sleep(0.1)
    else:
        proc.kill()
        pytest.fail("bundled-shaped go2rtc did not start")
    yield {"rtsp": rtsp, "log": tmp_path / "go2rtc.log"}
    proc.terminate()
    proc.wait(5)
    log.close()


def _wait_in_log(path, text, timeout):
    """True once ``text`` appears in the log file at ``path``."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if text in path.read_text(errors="replace"):
            return True
        time.sleep(0.05)
    return False


def test_bundled_go2rtc_exposes_no_tcp_api(bundled_go2rtc):
    """The integration's reachability probe must come back False here: there
    is no TCP API to answer it, which is why a camera that CAN be pulled has
    to be, letting Home Assistant register it with its own go2rtc."""
    import aiohttp

    from aidot_cameras.camera.go2rtc import Go2rtcClient

    async def probe():
        async with aiohttp.ClientSession() as s:
            return await Go2rtcClient(
                s, "http://127.0.0.1:1984", timeout=2.0
            ).available()

    assert asyncio.run(probe()) is False


def test_publishing_to_the_default_rtsp_port_fails_against_the_bundled_shape():
    """8554 is where this package publishes by default; the bundled server
    listens on 18554, so a publish aimed at the default has nowhere to land -
    the failure that blanked DTLS cameras when they were switched to push."""
    a_port, v_port = _free_port(), _free_port()
    dead = _free_port()  # nothing listening, as 8554 is in that deployment
    serve_sdp = (
        f"v=0\r\nm=video {v_port} RTP/AVP 96\r\na=rtpmap:96 H264/90000\r\n"
        f"m=audio {a_port} RTP/AVP 8\r\n"
    )
    proc = rp.LoopbackRtpPublisher(serve_sdp, f"rtsp://127.0.0.1:{dead}/aidot_cam")
    assert proc.wait(8) == rp.EXIT_FAILED


def test_publishing_works_when_aimed_at_the_bundled_rtsp_port(bundled_go2rtc):
    """Pointed at the port that server actually listens on, the publish lands -
    so the constraint is the address, not the publisher."""
    aus = _encode_h264_aus()
    a_port, v_port = _free_port(), _free_port()
    serve_sdp = (
        "v=0\r\no=- 1 1 IN IP4 0.0.0.0\r\ns=aidot\r\nt=0 0\r\n"
        f"m=audio {a_port} RTP/AVP 8\r\nc=IN IP4 127.0.0.1\r\n"
        "a=rtpmap:8 PCMA/8000\r\n"
        f"m=video {v_port} RTP/AVP 96\r\nc=IN IP4 127.0.0.1\r\n"
        "a=rtpmap:96 H264/90000\r\n"
    )
    url = f"rtsp://127.0.0.1:{bundled_go2rtc['rtsp']}/aidot_cam"
    proc = rp.LoopbackRtpPublisher(serve_sdp, url, input_timeout_s=15)
    stop = threading.Event()

    def feed():
        tx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        seq = ts = k = 0
        while not stop.is_set():
            for payload, marker in rp.packetize_h264(aus[k % len(aus)][0]):
                seq += 1
                tx.sendto(
                    rp.build_rtp(96, marker, seq, ts, 0x4444, payload),
                    ("127.0.0.1", v_port),
                )
            ts += 6000
            k += 1
            time.sleep(1 / 15)
        tx.close()

    threading.Thread(target=feed, daemon=True).start()
    try:
        # Read back only once the publish has landed. A reader that arrives
        # first makes go2rtc dial the placeholder source and answer 404 (or
        # hand out a stream with no codec parameters yet): reproduced in CI and
        # in a Linux container 2026-10-08, where the reader beat the publisher's
        # ANNOUNCE by 3 ms. The log line is the only sign this go2rtc gives,
        # having no TCP API to ask.
        assert _wait_in_log(
            bundled_go2rtc["log"], "new producer stream=aidot_cam", 10.0
        ), "the publish never landed:\n" + bundled_go2rtc["log"].read_text()[-3000:]
        out = _read_back(url, want_frames=10)
    finally:
        stop.set()
        proc.terminate()
        proc.wait(5)
    if "error" in out:
        # The whole tail, printed: an assertion message is elided in the
        # middle by pytest's repr, and the go2rtc panic sits exactly there.
        print("go2rtc log tail:\n" + bundled_go2rtc["log"].read_text()[-6000:])
    assert "error" not in out, out
    assert "h264" in out["codecs"] and out["frames"] >= 10


def test_an_unbindable_placeholder_still_accepts_a_publish(go2rtc):
    """The source a PUSH camera's stream definition is created with.

    go2rtc will not hold a source-less stream and refuses a publish into a name
    it does not know, so the definition needs a source before the ANNOUNCE. The
    integration used to give it the camera's own local serve URL - the port that
    push mode never binds - which leaves a definition pointing at an address
    nothing of ours listens on, for go2rtc to dial whenever the publisher is
    absent and for any other process to occupy.

    A placeholder on port 1 cannot be bound without root and refuses instantly.
    This asserts the two properties that makes it safe to use: go2rtc ACCEPTS
    the definition, and a publish into it still works.
    """
    import json
    import urllib.parse
    import urllib.request

    name = "aidot_placeholder_cam"
    placeholder = "rtsp://127.0.0.1:1/aidot-placeholder"
    q = urllib.parse.urlencode({"name": name, "src": placeholder})
    with urllib.request.urlopen(
        urllib.request.Request(
            f"http://127.0.0.1:{go2rtc['api']}/api/streams?{q}", method="PUT"
        ),
        timeout=5,
    ) as resp:
        assert resp.status == 200, "go2rtc refused the placeholder definition"

    a_port, v_port = _free_port(), _free_port()
    serve_sdp = (
        f"v=0\r\nm=video {v_port} RTP/AVP 96\r\na=rtpmap:96 H264/90000\r\n"
        f"m=audio {a_port} RTP/AVP 8\r\n"
    )
    url = f"rtsp://127.0.0.1:{go2rtc['rtsp']}/{name}"
    proc = rp.LoopbackRtpPublisher(serve_sdp, url, device_id="it")
    try:
        assert _wait_for_publisher(go2rtc["api"], name=name, timeout=10), (
            "publish into a stream defined with the placeholder did not attach"
        )
        raw = urllib.request.urlopen(
            f"http://127.0.0.1:{go2rtc['api']}/api/streams", timeout=5
        ).read()
        prods = json.loads(raw)[name].get("producers") or []
        # The placeholder must sit there undialled while the publisher holds the
        # stream - no id/protocol/remote_addr - which is how the live box shows
        # it too.
        dialled = [p for p in prods if p.get("url") == placeholder and p.get("id")]
        assert not dialled, f"go2rtc dialled the placeholder: {dialled}"
    finally:
        proc.terminate()
        proc.wait(5)
