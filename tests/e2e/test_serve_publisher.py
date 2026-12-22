"""The push-mode serve, judged from the RTSP server it publishes into.

Push mode is the half of the serve that CI could not see. The library builds an
ffmpeg argv that publishes to ``rtsp://127.0.0.1:8554/<stream>``; go2rtc has a
producer for that stream only once the publish lands, and only keeps one while
frames keep arriving. Everything the unit tier can reach - the argv, the SDP
narrowing, the go2rtc registration - can be perfectly correct while no producer
ever exists, and then every viewer gets ``DESCRIBE ... 404``.

That is exactly what shipped: the serve was spawned with ``stderr=PIPE`` and
nothing read it, so once ffmpeg had written ~64KB of warnings it blocked on its
next stderr write and the publisher died mid-stream. The stream still existed in
go2rtc, still had its placeholder source, and answered every viewer with a 404.
Nothing in the suite asserted "a producer landed and is still being fed", so
nothing failed.

These tests assert it against a real RTSP endpoint, driven by the real argv
builder and the real drain helper:

- the publisher reaches ANNOUNCE/RECORD and media flows      (it landed)
- it is still flowing after ffmpeg has logged continuously   (it stays)
- the un-drained variant stalls                              (the control)

The noise is produced the way production produced it: RTP arrives with packets
missing, so ffmpeg logs at its normal ``-loglevel warning``. The relay drops
every second packet to reach that volume in seconds rather than minutes.

Scope: these spawn the serve the way the library does and install the drain
explicitly, so they pin the MECHANISM and the publish contract. That the
library's own spawn sites still install the drain is pinned separately, by
``test_every_piped_spawn_installs_the_drain`` in the unit tier - a source
guard, because a deleted drain call is invisible until ~64KB of ffmpeg output
has accumulated. The two together are what make this outage catchable.
"""

import asyncio
import os
import shutil
import socket
import subprocess
import tempfile
import threading
import time

import pytest

from aidot_cameras.camera.client import _build_sdes_serve_cmd
from aidot_cameras.camera.sdes_open import (
    _alloc_ffmpeg_rx_ports,
    _start_serve_stderr_drain,
)
from tests.e2e.fakes.rtsp_sink import FakeRtspSink

pytestmark = [pytest.mark.e2e, pytest.mark.timeout(120)]

pytest.importorskip("aiohttp")

if shutil.which("ffmpeg") is None:  # pragma: no cover
    pytest.skip("the serve is an ffmpeg subprocess", allow_module_level=True)


class _LossyRtpFeed:
    """A camera stand-in: RTP video that arrives with packets missing.

    ffmpeg (as the feeder) sends RTP to a relay; the relay forwards every other
    packet to the port the serve reads. The gaps make the serve's ffmpeg log
    continuously at its normal level, which is the condition the drain exists
    for. Also writes the SDP the serve is given, pointed at the relay's output.
    """

    def __init__(self) -> None:
        self._stop = threading.Event()
        self._feeder: subprocess.Popen | None = None
        self._thread: threading.Thread | None = None
        self._tmp = tempfile.mkdtemp(prefix="aidot-e2e-serve-")
        self.sdp_path = os.path.join(self._tmp, "camera.sdp")
        self._src_port = 0
        self._feeder_sdp = ""
        #: The port the serve reads, None until one is chosen. The relay
        #: thread reads it for every packet, so a new choice takes at once.
        self.dst_port: "int | None" = None

    async def start(self) -> "_LossyRtpFeed":
        # The relay's socket is bound here and handed to its thread, so the
        # port the feeder is pointed at is never free for something else.
        rx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        rx.bind(("127.0.0.1", 0))
        src_port = self._src_port = rx.getsockname()[1]
        self._thread = threading.Thread(target=self._relay, args=(rx,), daemon=True)
        self._thread.start()
        self._feeder = subprocess.Popen(
            [
                "ffmpeg",
                "-hide_banner",
                "-loglevel",
                "error",
                "-re",
                "-f",
                "lavfi",
                "-i",
                "testsrc=size=640x480:rate=50",
                # mpeg4 is built into every ffmpeg; libx264 is not, and a skipped
                # test here would be a silent hole in exactly this coverage.
                "-c:v",
                "mpeg4",
                "-b:v",
                "6000k",
                "-f",
                "rtp",
                "-sdp_file",
                self.sdp_path,
                f"rtp://127.0.0.1:{src_port}",
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        for _ in range(150):
            if os.path.exists(self.sdp_path) and os.path.getsize(self.sdp_path):
                break
            await asyncio.sleep(0.1)
        else:  # pragma: no cover
            raise AssertionError("the RTP feeder never wrote its SDP")
        # Read before the port is chosen: the SDP ffmpeg wrote points at the
        # feeder's own port, and the serve has to read the relay's output port.
        with open(self.sdp_path) as handle:
            self._feeder_sdp = handle.read()
        self.repoint()
        return self

    def repoint(self) -> int:
        """Choose the port the serve reads, and point the relay and the SDP at it.

        The port is chosen the way the library chooses it, and only with the
        feeder up: ffmpeg binds it and the one above on every address, and a
        port picked as merely free on loopback - or picked seconds before the
        serve starts - can be one it cannot bind. Then the serve exits before
        it publishes anything, which is how these tests used to fail about
        once in a few hundred runs.

        Chosen is not held. ffmpeg binds the port itself, a moment after it is
        spawned, and anything on the machine can take it or its neighbour in
        between: ``_start_serve`` calls this again for a serve that lost it.
        """
        (port,) = _alloc_ffmpeg_rx_ports(1)
        with open(self.sdp_path, "w") as handle:
            handle.write(
                self._feeder_sdp.replace(f"m=video {self._src_port}", f"m=video {port}")
            )
        self.dst_port = port
        return port

    def _relay(self, rx: socket.socket) -> None:
        rx.settimeout(0.5)
        tx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        seen = 0
        while not self._stop.is_set():
            try:
                data, _addr = rx.recvfrom(65535)
            except TimeoutError:
                continue
            except OSError:  # pragma: no cover
                break
            dst_port = self.dst_port
            if dst_port is None:
                continue  # the serve's port is not chosen yet
            seen += 1
            if seen % 2:
                tx.sendto(data, ("127.0.0.1", dst_port))
        rx.close()
        tx.close()

    def stop(self) -> None:
        self._stop.set()
        if self._feeder is not None:
            self._feeder.kill()
            self._feeder.wait(timeout=5)
        shutil.rmtree(self._tmp, ignore_errors=True)


@pytest.fixture
async def rtsp_sink():
    sink = FakeRtspSink()
    await sink.start()
    try:
        yield sink
    finally:
        await sink.stop()


@pytest.fixture
async def lossy_feed():
    feed = _LossyRtpFeed()
    await feed.start()
    try:
        yield feed
    finally:
        feed.stop()


def _spawn_serve(feed: _LossyRtpFeed, sink: FakeRtspSink, *, drain: bool):
    """Spawn the serve exactly as the library does, optionally without the drain.

    The argv comes from the shipped builder, so a change to the push
    destination, the transport, or the codec mapping is exercised here rather
    than re-stated.
    """
    cmd = _build_sdes_serve_cmd(
        sdp_path=feed.sdp_path,
        rtsp_push_url=sink.url_for("cam-1"),
        push_video_only=True,
    )
    proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    if drain:
        _start_serve_stderr_drain(proc)
    return proc


#: How many times a serve that lost its receive port is started again.
_SERVE_TRIES = 4


async def _start_serve(feed: _LossyRtpFeed, sink: FakeRtspSink, *, drain: bool):
    """Spawn the serve, and return it once it has reached the sink or exited.

    ffmpeg binds the port the SDP names by itself, after it is spawned. The
    port was free when the feed chose it and is not held in between, and this
    tier runs four workers on a machine where every socket bound without a
    number gets one of the kernel's choosing. Taken first, the port or its
    neighbour makes ffmpeg exit before it reads a packet: rc=183, no RTSP
    request, and a few lines ending "bind failed: Address already in use".
    That says nothing about the drain these tests are about.

    ``test_an_undrained_serve_stalls_the_publisher`` failed once on CI on
    2026-12-22 with that outline (rc=183, no request, "323 bytes of stderr
    unread") and its words unread, so that it was the port is inferred, not
    read. rc=183 is ffmpeg unable to open its SDP input. The file is written
    before the spawn and is the same every run; with an unreadable file
    ffmpeg writes three lines, about 220 bytes, and with a taken port one or
    two "bind failed" lines more (280 and 339 bytes, ffmpeg 7.1). The same
    commit passed in its other run.

    The library's open cannot hold the port for ffmpeg either; it waits for
    the bind and notices the exit. Here a serve that lost its port is started
    again on a new one, up to ``_SERVE_TRIES`` times. A serve that exited for
    any other reason is returned as it is, for the test to report in the
    serve's own words (``_why_not``).
    """
    proc = None
    for attempt in range(1, _SERVE_TRIES + 1):
        proc = _spawn_serve(feed, sink, drain=drain)
        deadline = time.monotonic() + 20
        while proc.poll() is None and not sink.requests:
            if time.monotonic() > deadline:
                return proc
            await asyncio.sleep(0.05)
        if proc.poll() is None or sink.requests:
            return proc
        if attempt == _SERVE_TRIES or "bind failed" not in await _exit_words(proc):
            return proc
        proc.stderr.close()
        feed.repoint()
    return proc


async def _exit_words(proc) -> str:
    """What a serve that has exited wrote to stderr."""
    if not hasattr(proc, "_aidot_stderr_tail"):
        return (_unread_stderr(proc) or b"").decode("utf-8", "replace")
    # The drain thread reads to end of file, which the exit has just made.
    for _ in range(40):
        if proc._aidot_stderr_tail:
            break
        await asyncio.sleep(0.05)
    return "\n".join(str(line) for line in list(proc._aidot_stderr_tail))


def _unread_stderr(proc) -> "bytes | None":
    """Everything read here from an un-drained serve's stderr, or None if
    unknowable.

    Kept on the proc, so a second call still has what the first one read.
    Reading unblocks ffmpeg, so only call it once a run is over.
    """
    read = getattr(proc, "_e2e_stderr_read", b"")
    try:
        import fcntl

        flags = fcntl.fcntl(proc.stderr, fcntl.F_GETFL)
        fcntl.fcntl(proc.stderr, fcntl.F_SETFL, flags | os.O_NONBLOCK)
        read += proc.stderr.read() or b""
    except Exception:  # pragma: no cover
        return read or None
    proc._e2e_stderr_read = read
    return read


def _buffered_stderr(proc) -> int:
    """Bytes an un-drained serve left in its stderr pipe, or -1 if unknowable.

    A full pipe is the stall condition itself, so this distinguishes "the
    publisher survived a condition it should not have" from "this run never
    produced enough output to reach the condition" - which a loaded runner can
    cause and which says nothing about the code. Reading unblocks ffmpeg, so
    only call it once a run is over.
    """
    unread = _unread_stderr(proc)
    return -1 if unread is None else len(unread)


def _why_not(proc, sink: FakeRtspSink) -> str:
    """What the serve was doing when it should have been publishing.

    Without this a publisher that never landed fails as a bare ``assert
    False``: whether ffmpeg had exited (and with what words), was still
    probing its input, or was blocked on a full stderr pipe is the whole
    diagnosis.

    An un-drained serve has no tail kept for it, so what it wrote is read
    from the pipe here and its end is quoted. It used to be counted only, and
    a serve that exited before publishing left its reason in the pipe.
    """
    rc = proc.poll()
    if hasattr(proc, "_aidot_stderr_tail"):
        unread = 0
        tail = [
            line.decode("utf-8", "replace") if isinstance(line, bytes) else str(line)
            for line in list(proc._aidot_stderr_tail)[-6:]
        ]
    else:
        text = _unread_stderr(proc)
        unread = -1 if text is None else len(text)
        tail = (text or b"")[-1500:].decode("utf-8", "replace").splitlines()[-8:]
    return (
        f"serve rc={rc}, RTSP requests seen {sink.requests}, "
        f"{sink.bytes_recv} media bytes, {unread} bytes of stderr unread, "
        f"last stderr {tail}"
    )


async def _kill(proc) -> None:
    proc.kill()
    await asyncio.get_running_loop().run_in_executor(None, proc.wait)


async def test_the_publisher_lands_in_the_rtsp_server(rtsp_sink, lossy_feed):
    """No producer means every viewer gets a 404, however healthy the camera is."""
    proc = await _start_serve(lossy_feed, rtsp_sink, drain=True)
    try:
        assert await rtsp_sink.wait_for_recording(30), (
            "the serve never got to RECORD - go2rtc would hold only the "
            f"placeholder source and 404 every viewer. Requests seen: "
            f"{rtsp_sink.requests}"
        )
        assert "ANNOUNCE" in rtsp_sink.requests
        assert rtsp_sink.announced_sdp, "the publisher announced no SDP"
        assert await rtsp_sink.wait_for_bytes(20_000, 30), (
            "RECORD landed but no media followed - a producer that feeds "
            f"nothing (got {rtsp_sink.bytes_recv} bytes)"
        )
    finally:
        await _kill(proc)


async def test_the_publisher_keeps_feeding_while_ffmpeg_logs(rtsp_sink, lossy_feed):
    """The regression itself: continuous logging must not stop the publish.

    Without the drain ffmpeg blocks on its stderr write once the pipe fills, and
    the RTSP publish dies with it. With the drain the same stream keeps flowing.
    """
    proc = await _start_serve(lossy_feed, rtsp_sink, drain=True)
    try:
        assert await rtsp_sink.wait_for_recording(30), _why_not(proc, rtsp_sink)
        assert await rtsp_sink.wait_for_bytes(20_000, 30), _why_not(proc, rtsp_sink)
        # Sit past the point where the un-drained control below has already
        # gone silent - ffmpeg writes the ~64KB that fills the pipe within a
        # few seconds at this noise rate - then check twice that media is still
        # moving.
        for checkpoint in (8.0, 4.0):
            await asyncio.sleep(checkpoint)
            assert await rtsp_sink.still_flowing(), (
                "the publisher went silent during a run WITH the stderr drain "
                f"installed - media stopped reaching the RTSP server after "
                f"{rtsp_sink.bytes_recv} bytes"
            )
        tail = list(getattr(proc, "_aidot_stderr_tail", []))
        assert tail, (
            "the serve logged nothing, so this run never exercised the "
            "condition the drain exists for - the test has stopped proving "
            "anything and its noise source needs to be made noisier"
        )
        assert proc.poll() is None, (
            f"the serve exited (rc={proc.poll()}) mid-run; last stderr: {tail[-3:]}"
        )
    finally:
        await _kill(proc)


async def test_an_undrained_serve_stalls_the_publisher(rtsp_sink, lossy_feed):
    """Control: the failure the drain prevents must still be reachable here.

    If this ever stops stalling - a larger pipe, a quieter ffmpeg - then the
    test above is passing for free and no longer covers the outage. Failing
    loudly at that point is the intent, not noise.
    """
    proc = await _start_serve(lossy_feed, rtsp_sink, drain=False)
    try:
        assert await rtsp_sink.wait_for_recording(30), _why_not(proc, rtsp_sink)
        assert await rtsp_sink.wait_for_bytes(20_000, 30), _why_not(proc, rtsp_sink)
        stalled = False
        for _ in range(12):
            # Two silent windows back to back: one alone could be a starved
            # runner rather than a dead publisher.
            if (
                await rtsp_sink.media_flowed_during(1.5) == 0
                and await rtsp_sink.media_flowed_during(1.5) == 0
            ):
                stalled = True
                break
        if not stalled:
            buffered = _buffered_stderr(proc)
            if 0 <= buffered < 60_000:
                pytest.skip(
                    "conditions not reached: the un-drained serve left only "
                    f"{buffered} bytes unread, short of the ~64KB pipe buffer "
                    "this outage depends on. Most likely a starved runner "
                    "slowed the noise source - nothing to conclude either way"
                )
        assert stalled, (
            "an un-drained serve kept publishing for 18s. Either ffmpeg has "
            "stopped logging enough to fill the pipe, or this platform buffers "
            "far more than the 64KB this outage depended on - either way the "
            "drained test above is no longer proving the fix"
        )
    finally:
        await _kill(proc)


async def test_a_serve_that_lost_its_port_is_started_again(rtsp_sink, lossy_feed):
    """The port the feed chose is taken before ffmpeg binds it: not a failure.

    Without the second start this is the CI failure itself - the serve gone
    with rc=183 before it sent a request.
    """
    first = lossy_feed.dst_port
    taken = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    taken.bind(("0.0.0.0", first))  # noqa: S104  # as whatever took it would
    proc = await _start_serve(lossy_feed, rtsp_sink, drain=False)
    try:
        assert lossy_feed.dst_port != first, _why_not(proc, rtsp_sink)
        assert await rtsp_sink.wait_for_recording(30), _why_not(proc, rtsp_sink)
        assert await rtsp_sink.wait_for_bytes(20_000, 30), _why_not(proc, rtsp_sink)
    finally:
        taken.close()
        await _kill(proc)


async def test_a_serve_that_exits_for_another_reason_says_so(rtsp_sink, lossy_feed):
    """Only a lost port is started again; anything else is reported in the
    serve's own words, drained or not."""
    with open(lossy_feed.sdp_path, "w") as handle:
        handle.write("this is not a session description\n")
    for drain in (False, True):
        port = lossy_feed.dst_port
        proc = await _start_serve(lossy_feed, rtsp_sink, drain=drain)
        try:
            assert proc.poll() is not None
            assert lossy_feed.dst_port == port, "started again on a new port"
            assert "bind failed" not in await _exit_words(proc)
            why = _why_not(proc, rtsp_sink)
            assert f"serve rc={proc.returncode}" in why
            assert "Invalid data found when processing input" in why
        finally:
            await _kill(proc)
