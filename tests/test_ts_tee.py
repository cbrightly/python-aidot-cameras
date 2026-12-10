"""TsTee: the publishers' video and AAC, muxed to MPEG-TS on one clock.

The point of the tee is that a consumer joining at ANY moment gets sound and
picture in step - which go2rtc's outputs do not give (0.1-0.75 s audio lag per
join, measured 2026-10-03). These feed real H.264 (libx264) and real AAC with a
flash and a click at the same instants, in real time, and join over HTTP with
libav (Home Assistant's demuxer).
"""

import fractions
import threading
import time

import pytest

av = pytest.importorskip("av")
np = pytest.importorskip("numpy")

from aidot_cameras.camera.ts_fanout import TsRouter  # noqa: E402
from aidot_cameras.camera.ts_tee import TsTee  # noqa: E402

FPS, GOP = 15, 30


def _media(seconds, flash_every=2, sps_rate=FPS):
    """(video [(au, keyframe)], aac [au]) with a flash and a click every flash_every s.

    ``sps_rate`` is the frame rate the SPS declares (a camera that changes it,
    as the A001064 does in night mode, changes its SPS)."""
    enc = av.CodecContext.create("libx264", "w")
    enc.width, enc.height, enc.pix_fmt = 320, 240, "yuv420p"
    enc.time_base = fractions.Fraction(1, sps_rate)
    enc.options = {
        "preset": "ultrafast",
        "tune": "zerolatency",
        "g": str(GOP),
        "keyint_min": str(GOP),
        "sc_threshold": "0",
    }
    video = []
    for i in range(FPS * seconds):
        lum = 235 if i % (flash_every * FPS) == 0 else 40 + (i % 50)
        img = np.vstack(
            [np.full((240, 320), lum, np.uint8), np.full((120, 320), 128, np.uint8)]
        )
        f = av.VideoFrame.from_ndarray(img, format="yuv420p")
        f.pts = i
        for p in enc.encode(f):
            video.append((bytes(p), bool(p.is_keyframe)))
    for p in enc.encode(None):
        video.append((bytes(p), bool(p.is_keyframe)))
    aenc = av.CodecContext.create("aac", "w")
    aenc.sample_rate, aenc.layout, aenc.format = 48000, "mono", "fltp"
    pcm = np.zeros(48000 * seconds, np.float32)
    for s in range(0, seconds, flash_every):
        pcm[s * 48000 : s * 48000 + 960] = 0.8
    aac = []
    for k in range(0, len(pcm), 1024):
        fr = av.AudioFrame.from_ndarray(
            pcm[None, k : k + 1024], format="fltp", layout="mono"
        )
        fr.sample_rate, fr.pts = 48000, k
        aac += [bytes(p) for p in aenc.encode(fr)]
    aac += [bytes(p) for p in aenc.encode(None)]
    return video, aac


def _feed(sess, video, aac, realtime=True):
    """Feed one session in real time: media times from 0, as the publisher does."""
    t0, ai = time.monotonic(), 0
    for i, (au, kf) in enumerate(video):
        while ai < len(aac) and ai * 1024 <= i * 48000 // FPS:
            sess.aac(aac[ai], ai * 1024)
            ai += 1
        sess.video(au, i * (90000 // FPS), kf)
        if realtime:
            time.sleep(max(0.0, t0 + (i + 1) / FPS - time.monotonic()))


def _join(router, seconds, path):
    # rw_timeout: once the feed ends the server sends nothing more; without it
    # the read would wait forever and the recording would never be closed.
    src = av.open(router.url("/cam.ts"), options={"rw_timeout": "5000000"})
    dst = av.open(path, "w")
    vin, ain = src.streams.video[0], src.streams.audio[0]
    vo, ao = dst.add_stream_from_template(vin), dst.add_stream_from_template(ain)
    t0 = time.monotonic()
    try:
        for pkt in src.demux(vin, ain):
            if pkt.dts is None:
                continue
            pkt.stream = vo if pkt.stream is vin else ao
            dst.mux(pkt)
            if time.monotonic() - t0 > seconds:
                break
    except (av.error.ExitError, av.error.EOFError, OSError):
        pass  # the stream went quiet: keep what was recorded
    src.close()
    dst.close()


def _offsets(path):
    c = av.open(path)
    flashes = []
    for f in c.decode(video=0):
        if f.to_ndarray(format="gray").mean() > 200:
            t = float(f.pts * f.time_base)
            if not flashes or t - flashes[-1] > 1.0:
                flashes.append(t)
    c.close()
    c = av.open(path)
    clicks = []
    for f in c.decode(audio=0):
        x = np.abs(f.to_ndarray()).max(axis=0)
        t0 = float(f.pts * f.time_base)
        for k in np.nonzero(x > 0.3)[0]:
            t = t0 + k / f.sample_rate
            if not clicks or t - clicks[-1] > 1.0:
                clicks.append(t)
    c.close()
    return [
        b - min(flashes, key=lambda x: abs(x - b))
        for b in clicks
        if flashes and min(abs(x - b) for x in flashes) < 1.0
    ]


def _tee():
    srv = TsRouter(0)
    srv.start()
    tee = TsTee(srv.channel("/cam.ts"))
    tee.start()
    return srv, tee


def test_any_join_gets_sound_and_picture_in_step(tmp_path):
    srv, tee = _tee()
    try:
        video, aac = _media(24, flash_every=3)  # not 2 s: the reorder slack is 2 s
        feeder = threading.Thread(
            target=_feed, args=(tee.session(), video, aac), daemon=True
        )
        feeder.start()
        found = []
        # At the start, then twice mid-GOP; every join ends well before the feed.
        for k, wait in enumerate((0.2, 1.1, 1.7)):
            time.sleep(wait)
            out = str(tmp_path / ("j%d.mp4" % k))
            _join(srv, 4.5, out)
            offs = _offsets(out)
            assert offs, "join %d saw no flash/click pair" % k
            found += offs
        feeder.join()
        assert all(abs(o) <= 0.07 for o in found), found  # within one video frame
    finally:
        tee.close()
        srv.close()


def test_a_consumer_stays_through_a_camera_reconnect_without_time_going_back(tmp_path):
    # Each session's media times restart at 0; the tee continues its timeline.
    srv, tee = _tee()
    try:
        video, aac = _media(7, flash_every=3)
        out = str(tmp_path / "r.mp4")
        joiner = threading.Thread(target=_join, args=(srv, 13.0, out), daemon=True)
        joiner.start()
        time.sleep(0.3)
        _feed(tee.session(), video, aac)
        _feed(tee.session(), video, aac)  # the camera reconnected
        joiner.join(20)
        c = av.open(out)
        vts = [
            float(p.pts * p.time_base) for p in c.demux(video=0) if p.pts is not None
        ]
        c.close()
        assert all(b > a for a, b in zip(vts, vts[1:])), "video time went backwards"
        assert 12.0 < max(vts) - min(vts) < 15.0, (min(vts), max(vts))
        offs = _offsets(out)
        assert len(offs) >= 3 and all(abs(o) <= 0.07 for o in offs), offs
    finally:
        tee.close()
        srv.close()


def test_a_full_queue_drops_to_the_next_keyframe_never_single_audio_frames():
    srv = TsRouter(0)
    srv.start()
    tee = TsTee(srv.channel("/cam.ts"), queue_max=4)  # not started: nothing drains
    try:
        sess = tee.session()
        t0 = time.monotonic()
        sess.video(b"K", 0, True)
        for i in range(3):
            sess.aac(b"a", i * 1024)  # queue now full (4)
        sess.aac(b"a", 3 * 1024)  # overflow: resync
        sess.video(b"P", 6000, False)  # dropped: not a keyframe
        sess.aac(b"a", 4 * 1024)  # dropped
        assert time.monotonic() - t0 < 1.0
        st = tee.stats()
        assert st["overflows"] == 1 and st["dropped"] == 3
        # Space again, but only a keyframe may restart the flow.
        while not tee._q.empty():
            tee._q.get_nowait()
        sess.aac(b"a", 5 * 1024)
        assert tee._q.empty()
        sess.video(b"K", 12000, True)
        assert tee._q.qsize() == 1
        sess.aac(b"a", 6 * 1024)
        assert tee._q.qsize() == 2
    finally:
        tee.close()
        srv.close()


def test_close_stops_the_mux_thread():
    srv, tee = _tee()
    tee.close()
    tee.close()
    assert not tee.is_running()
    srv.close()


def test_an_old_session_still_writing_cannot_drag_the_timeline(tmp_path):
    # During a reconnect the old publisher can still be writing when the new one
    # starts. Each switch between them used to re-base the timeline, and 1.3 s
    # of interleaved media came out spanning 27.5 s.
    srv, tee = _tee()
    try:
        video, aac = _media(6, flash_every=3)
        out = str(tmp_path / "o.mp4")
        joiner = threading.Thread(target=_join, args=(srv, 8.0, out), daemon=True)
        joiner.start()
        time.sleep(0.3)
        old, new = tee.session(), tee.session()
        half = 2 * GOP  # the new session starts on a real keyframe, as publishers do
        t0, ai = time.monotonic(), 0
        for i, (au, kf) in enumerate(video):
            while ai < len(aac) and ai * 1024 <= i * 48000 // FPS:
                old.aac(aac[ai], ai * 1024)
                if i >= half:
                    new.aac(aac[ai], ai * 1024 - half * 3200)
                ai += 1
            old.video(au, i * 6000, kf)  # the old session never stops
            if i >= half:
                new.video(au, (i - half) * 6000, kf)
            time.sleep(max(0.0, t0 + (i + 1) / FPS - time.monotonic()))
        joiner.join(15)
        c = av.open(out)
        vts = [
            float(p.pts * p.time_base) for p in c.demux(video=0) if p.pts is not None
        ]
        c.close()
        assert all(b > a for a, b in zip(vts, vts[1:]))
        assert max(vts) - min(vts) < 8.0, (min(vts), max(vts))
        # The newer session owns the timeline: nothing it sends is lost to the
        # old one (measured: 89 of 90 frames; switching back and forth kept 61).
        assert len(vts) >= len(video) - 5, len(vts)
    finally:
        tee.close()
        srv.close()


class _Capture:
    """A channel that keeps the TS bytes and reports a chosen consumer count."""

    def __init__(self, consumers, started=None):
        self.buf, self.consumers = bytearray(), consumers
        self.started = consumers if started is None else started

    def write(self, b):
        self.buf += bytes(b)
        return len(b)

    def mark_keyframe(self):
        pass

    def consumer_count(self):
        return self.consumers

    def started_count(self):
        return self.started


def _session_starts(consumers, started=None):
    import io

    def drained():
        end = time.monotonic() + 10
        while not tee._q.empty():
            assert tee.is_running() and time.monotonic() < end, tee.stats()
            time.sleep(0.02)
        time.sleep(0.2)  # the last item is muxed

    ch = _Capture(consumers, started)
    tee = TsTee(ch)
    tee.start()
    video, aac = _media(2)
    _feed(tee.session(), video, aac, realtime=False)
    drained()
    _feed(tee.session(), video, aac, realtime=False)
    drained()
    tee.close()
    c = av.open(io.BytesIO(bytes(ch.buf)), format="mpegts")
    vts = [p.pts for p in c.demux(video=0) if p.pts is not None]
    c.close()
    assert len(vts) == 2 * len(video)
    return vts[0], vts[len(video)]  # each session's first frame


@pytest.mark.parametrize(
    ("consumers", "started", "restarts"),
    [(0, 0, True), (1, 1, False), (1, 0, True)],
)
def test_with_nobody_reading_a_new_session_restarts_the_timeline(
    consumers, started, restarts
):
    # The timeline only ever grew: across a day of sessions it would reach
    # MPEG-TS's 33-bit PTS wrap (26.5 h). With nobody reading no one can see
    # time go back, so a new session starts it over. A consumer still waiting
    # for its first keyframe has seen nothing: Home Assistant connects before
    # the camera session it asked for exists (measured live 2026-10-03, the
    # timeline kept growing through every cold start).
    first, second = _session_starts(consumers, started)
    assert first == 90000
    assert (second == 90000) is restarts, (first, second)


def test_video_decode_times_are_stated_not_left_to_the_reader():
    # The cameras' High-profile SPS carries no reorder limit, so a demuxer given
    # only PTS assumes one frame of reordering and derives DTS from the jittery
    # frame times. Home Assistant's segments then shifted picture against sound
    # by up to 170 ms per segment, and a recording failed outright on a DTS that
    # went backwards (live, 2026-10-03). With DTS stated, nothing is guessed.
    import io

    ch = _Capture(0)
    tee = TsTee(ch)
    tee.start()
    video, aac = _media(2)
    _feed(tee.session(), video, aac, realtime=False)
    end = time.monotonic() + 10
    while not tee._q.empty() and time.monotonic() < end:
        time.sleep(0.02)
    time.sleep(0.2)
    tee.close()
    c = av.open(io.BytesIO(bytes(ch.buf)), format="mpegts")
    pd = [(p.pts, p.dts) for p in c.demux(video=0) if p.pts is not None]
    c.close()
    assert len(pd) == len(video)
    assert all(pts - dts == 1 for pts, dts in pd), pd[:5]


def _sps(video):
    au = video[0][0]
    for part in au.replace(b"\0\0\0\1", b"\0\0\1").split(b"\0\0\1"):
        if part and (part[0] & 0x1F) == 7:
            return part
    return None


def _reader(router):
    s = __import__("socket").create_connection(("127.0.0.1", router.port), timeout=5)
    s.sendall(b"GET /cam.ts?auth=%s HTTP/1.1\r\n\r\n" % router.token.encode())
    s.settimeout(0.5)
    return s


def _open_after(s, seconds):
    """Whether the consumer's connection is still open after reading for a while."""
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        try:
            if s.recv(65536) == b"":
                return False
        except TimeoutError:
            pass
    return True


def _wait(cond, timeout=3.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.01)
    return False


def _read_body(s, want, timeout=3.0):
    """Read until `want` media bytes (after the HTTP header) or timeout."""
    s.settimeout(0.2)
    buf = b""
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        try:
            chunk = s.recv(65536)
        except TimeoutError:
            chunk = b""
        if chunk:
            buf += chunk
        body = buf.split(b"\r\n\r\n", 1)[1] if b"\r\n\r\n" in buf else b""
        if len(body) >= want:
            return body
    return buf.split(b"\r\n\r\n", 1)[1] if b"\r\n\r\n" in buf else b""


def _pid(pkt):
    return ((pkt[1] & 0x1F) << 8) | pkt[2]


def _payload(pkt):
    """A TS packet's payload, after the header and any adaptation field."""
    afc = (pkt[3] >> 4) & 0x3
    if afc == 2:
        return b""
    return pkt[5 + pkt[4] :] if afc == 3 else pkt[4:]


def _first_video_pes_start(body, offset):
    """The first packet from ``offset`` that starts a video PES, or None."""
    for i in range(offset, len(body) - 187, 188):
        pkt = body[i : i + 188]
        payload = _payload(pkt)
        if (
            pkt[1] & 0x40  # payload_unit_start_indicator
            and payload[:3] == b"\0\0\1"
            and 0xE0 <= payload[3] <= 0xEF  # a video stream_id
        ):
            return pkt
    return None


def _tables_settled(ch, timeout=5.0, step=0.02):
    """Whether the channel's cached PAT/PMT are set and stop changing across
    two consecutive reads (``step`` apart) within ``timeout``."""
    end, last = time.monotonic() + timeout, None
    while time.monotonic() < end:
        now = (ch._pat, ch._pmt)
        if now == last and None not in now:
            return True
        last = now
        time.sleep(step)
    return False


@pytest.mark.parametrize("changes", [True, False])
def test_a_new_sps_disconnects_the_readers_so_they_rebuild_their_decoder(changes):
    # A reader keeps the decoder setup it built from the first SPS it saw (Home
    # Assistant's HLS init segment; an MSE player's avcC). A camera that sends a
    # different SPS - the A001064 changes it between sessions - would leave
    # every later inter frame undecodable for that reader, so the readers are
    # dropped and reconnect.
    srv, tee = _tee()
    try:
        ch = srv.channel("/cam.ts")
        video, aac = _media(2)
        later, _ = _media(2, sps_rate=FPS * 2) if changes else (video, aac)
        assert (_sps(later) != _sps(video)) is changes
        s = _reader(srv)
        assert _wait(lambda: ch.consumer_count() == 1)
        _feed(tee.session(), video, aac, realtime=False)
        assert _wait(lambda: ch.started_count() == 1)
        _feed(tee.session(), later, aac, realtime=False)
        assert _open_after(s, 1.0) is not changes
        s.close()
    finally:
        tee.close()
        srv.close()


def test_a_new_sps_keeps_a_reader_that_has_not_started_and_starts_it_there():
    # A reader that joined after session 1's only keyframe has received
    # nothing yet: a camera whose SPS differs between sessions (the A001064
    # does) used to drop it anyway, before its first byte, which Home
    # Assistant logged as an I/O error and retried 10 s later. It is now kept
    # and starts on session 2's keyframe, with the new mux's tables.
    srv, tee = _tee()
    try:
        ch = srv.channel("/cam.ts")
        video, aac = _media(2)
        short_video = video[:20]  # short enough that its last PAT/PMT retransmit
        # lands on a nonzero continuity counter (ffmpeg's mpegts muxer increments
        # it per table retransmission); the full 2 s clip happens to wrap back
        # to 0, which would hide a stale-table bug behind a matching byte.
        later, _ = _media(2, sps_rate=FPS * 2)
        new_sps = _sps(later)
        assert new_sps != _sps(video)
        started = _reader(srv)
        assert _wait(lambda: ch.consumer_count() == 1)
        _feed(tee.session(), short_video, aac, realtime=False)
        assert _wait(lambda: ch.started_count() == 1)
        assert _wait(lambda: tee._q.empty())  # session 1 fully dequeued
        # The last item may still be muxing after the queue drains: wait until
        # the channel's cached tables stop changing across two reads, so the
        # "stale" pair really is session 1's last. Telling them apart from the
        # new mux's tables relies on the TS continuity counter (see short_video).
        assert _tables_settled(ch)
        stale_pat, stale_pmt = ch._pat, ch._pmt  # session 1's last cached tables
        waiting = _reader(srv)  # joins after session 1's only keyframe
        assert _wait(lambda: ch.consumer_count() == 2)
        assert ch.started_count() == 1
        _feed(tee.session(), later, aac, realtime=False)
        assert _open_after(started, 1.0) is False  # dropped: rebuilds its decoder
        body = _read_body(waiting, 32 * 188, timeout=3.0)
        head_pat, head_pmt = body[:188], body[188:376]
        assert _pid(head_pat) == 0  # PAT first
        pmt_pid = _pid(head_pmt)
        assert pmt_pid != 0  # ... then the PMT
        # ... and the first video PES after them is session 2's keyframe: its
        # first packet carries the new SPS.
        first_video = _first_video_pes_start(body, 376)
        assert first_video is not None
        assert new_sps in _payload(first_video)
        # A PAT/PMT the new mux retransmits later in this same delivery, found
        # the same way a demuxer would: by PID, among the rest of the bytes.
        later_pat = next(
            body[i : i + 188]
            for i in range(376, len(body) - 187, 188)
            if _pid(body[i : i + 188]) == 0
        )
        later_pmt = next(
            body[i : i + 188]
            for i in range(376, len(body) - 187, 188)
            if _pid(body[i : i + 188]) == pmt_pid
        )
        # The short session 1 proves this check can actually tell old tables
        # from new ones (otherwise the equalities below would be vacuous).
        assert stale_pat != later_pat and stale_pmt != later_pmt
        assert head_pat == later_pat and head_pat != stale_pat
        assert head_pmt == later_pmt and head_pmt != stale_pmt
        assert ch.consumer_count() == 1
        assert ch.started_count() == 1
        waiting.close()
    finally:
        tee.close()
        srv.close()


# --- a reader starts only where it can decode ------------------------------ #

from aidot_cameras.camera.ts_tee import _nals, _start_point  # noqa: E402

_SPS = b"\x67\x64\x00\x1f\xac"
_PPS = b"\x68\xee\x3c\x80"
_IDR = b"\x65\x88\x84\x00"
_P = b"\x41\x9a\x02"
_AUD = b"\x09\xf0"


def _au(*nals):
    return b"".join(b"\0\0\0\1" + n for n in nals)


def test_a_full_keyframe_is_a_start_and_is_left_alone():
    au = _au(_SPS, _PPS, _IDR)
    assert _start_point(au, {}) == (au, True)


@pytest.mark.parametrize(
    "au", [_au(_SPS), _au(_SPS, _PPS), _au(_P), _au(_PPS, _P)], ids=str
)
def test_no_picture_or_no_idr_is_not_a_start(au):
    # _h264_has_keyframe flags an SPS on its own; the tee does not.
    assert _start_point(au, {}) == (au, False)


def test_an_idr_with_no_parameter_sets_seen_is_not_a_start():
    # A reader started here fails in Home Assistant's stream worker with
    # "Error muxing first keyframe (Invalid argument)".
    au = _au(_IDR)
    assert _start_point(au, {}) == (au, False)
    assert _start_point(_au(_PPS, _IDR), {}) == (_au(_PPS, _IDR), False)


def test_an_idr_is_given_the_parameter_sets_it_lacks():
    params = {}
    assert _start_point(_au(_SPS, _PPS), params)[1] is False  # learned
    out, start = _start_point(_au(_IDR), params)
    assert start and out == _au(_SPS, _PPS, _IDR)
    out, start = _start_point(_au(_PPS, _IDR), params)
    assert start and out == _au(_SPS, _PPS, _IDR)


def test_the_latest_parameter_sets_are_the_ones_given():
    params = {}
    new_sps = _SPS + b"\x01"
    _start_point(_au(_SPS, _PPS, _IDR), params)
    _start_point(_au(new_sps), params)
    out, start = _start_point(_au(_IDR), params)
    assert start and out == _au(new_sps, _PPS, _IDR)


def test_parameter_sets_go_after_an_access_unit_delimiter():
    params = {}
    _start_point(_au(_SPS, _PPS), params)
    out, start = _start_point(_au(_AUD, _IDR), params)
    assert start and [n[0] & 0x1F for n in _nals(out)] == [9, 7, 8, 5]


def test_three_and_four_byte_start_codes_both_split():
    au = b"\0\0\1" + _SPS + b"\0\0\0\1" + _PPS + b"\0\0\1" + _IDR
    assert [n[0] & 0x1F for n in _nals(au)] == [7, 8, 5]
    assert _start_point(au, {}) == (au, True)


class _Marks(_Capture):
    """Records the byte offset each keyframe mark points at."""

    def __init__(self):
        super().__init__(1)
        self.marks = []

    def mark_keyframe(self):
        self.marks.append(len(self.buf))


def _strip_params(au):
    return b"".join(b"\0\0\0\1" + n for n in _nals(au) if (n[0] & 0x1F) not in (7, 8))


def _drain(tee):
    end = time.monotonic() + 10
    while not tee._q.empty() and time.monotonic() < end:
        time.sleep(0.02)
    time.sleep(0.2)


def test_the_mux_marks_only_decodable_starts_and_every_frame_decodes():
    import io

    video, aac = _media(4)  # keyframes at 0, 30, 60
    kfs = [i for i, (_au_, kf) in enumerate(video) if kf]
    assert len(kfs) >= 2
    first_full = video[kfs[0]][0]
    params = [n for n in _nals(first_full) if (n[0] & 0x1F) in (7, 8)]
    feed = []
    # What the publishers can hand over flagged as a keyframe: parameter sets
    # with no picture, then an IDR without them.
    feed.append((_au(*params), True))
    feed.append((_strip_params(first_full), True))
    feed += video[kfs[0] + 1 :]
    ch = _Marks()
    tee = TsTee(ch)
    tee.start()
    try:
        sess = tee.session()
        for i, (au, kf) in enumerate(feed):
            sess.video(au, i * (90000 // FPS), kf)
        _drain(tee)
    finally:
        tee.close()
    assert tee.stats()["keyframes"] == len(kfs)
    assert len(ch.marks) == len(kfs)  # not the SPS on its own
    c = av.open(io.BytesIO(bytes(ch.buf)), format="mpegts")
    pkts = [p for p in c.demux(video=0) if p.size]
    first = bytes(pkts[0])
    assert {n[0] & 0x1F for n in _nals(first)} >= {5, 7, 8}
    c.close()
    c = av.open(io.BytesIO(bytes(ch.buf)), format="mpegts")
    frames = sum(1 for _ in c.decode(video=0))
    c.close()
    assert frames == len(feed) - 1  # all but the parameter sets, which are no frame


def test_a_session_whose_first_idr_lacks_its_parameter_sets_starts_at_the_next():
    import io

    video, aac = _media(4)
    kfs = [i for i, (_au_, kf) in enumerate(video) if kf]
    feed = [(_strip_params(video[0][0]), True)] + video[1:]
    ch = _Marks()
    tee = TsTee(ch)
    tee.start()
    try:
        sess = tee.session()
        for i, (au, kf) in enumerate(feed):
            sess.video(au, i * (90000 // FPS), kf)
        _drain(tee)
    finally:
        tee.close()
    assert len(ch.marks) == len(kfs) - 1
    c = av.open(io.BytesIO(bytes(ch.buf)), format="mpegts")
    pkts = [p for p in c.demux(video=0) if p.size]
    assert len(pkts) == len(video) - kfs[1]  # nothing before the second keyframe
    assert {n[0] & 0x1F for n in _nals(bytes(pkts[0]))} >= {5, 7, 8}
    c.close()
