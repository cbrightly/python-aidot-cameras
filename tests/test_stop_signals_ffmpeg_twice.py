"""stop() does not wait out an ffmpeg whose camera has gone quiet.

The camera stops sending at once on our BYE, and an ffmpeg that is told to stop
while it waits for a packet does not notice: every close took 5 s and ended in a
kill (measured on an A001064 and an A001513)."""

import shutil
import subprocess
import time
from types import SimpleNamespace

import pytest

from aidot_cameras.camera.sdes import SdesSession


def _wait(proc):
    SdesSession._wait_for_ffmpeg(SimpleNamespace(_proc=proc))


def test_an_ffmpeg_that_ends_at_once_gets_one_signal():
    signals = []
    _wait(SimpleNamespace(wait=lambda t: 0, terminate=lambda: signals.append(1)))
    assert signals == []


def test_one_that_never_ends_is_the_callers_to_kill():
    waits, signals = [], []

    def _never(timeout):
        waits.append(timeout)
        raise subprocess.TimeoutExpired("ffmpeg", timeout)

    with pytest.raises(subprocess.TimeoutExpired):
        _wait(SimpleNamespace(wait=_never, terminate=lambda: signals.append(1)))
    assert sum(waits) == 5 and signals == [1]


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="no ffmpeg")
def test_a_real_ffmpeg_in_a_silent_read_ends_and_finishes_its_file(tmp_path):
    """Fed for a while and then not, as after the BYE; its file is whole."""
    sdp, out = tmp_path / "in.sdp", tmp_path / "out.mp4"
    source = ["ffmpeg", "-v", "error", "-re", "-f", "lavfi", "-i"]
    source += ["testsrc2=size=192x108:rate=20:duration=3", "-c:v", "libx264"]
    source += ["-preset", "ultrafast", "-g", "10", "-bsf:v", "dump_extra"]
    source += ["-f", "rtp", "-sdp_file", str(sdp), "rtp://127.0.0.1:41900"]
    feeding = subprocess.Popen(source)
    try:
        deadline = time.monotonic() + 5
        while not (sdp.exists() and sdp.stat().st_size):
            assert time.monotonic() < deadline
            time.sleep(0.05)
        reading = ["ffmpeg", "-v", "error", "-protocol_whitelist", "file,udp,rtp"]
        reading += ["-i", str(sdp), "-c", "copy", str(out)]
        proc = subprocess.Popen(reading, stdin=subprocess.DEVNULL)
        feeding.wait(10)
        time.sleep(0.5)
        begin = time.monotonic()
        proc.terminate()
        _wait(proc)
        assert time.monotonic() - begin < 3
    finally:
        feeding.kill()
        if "proc" in locals():
            proc.kill()
    probe = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "stream=codec_name", str(out)],
        capture_output=True,
        text=True,
    )
    assert "h264" in probe.stdout, probe.stderr
