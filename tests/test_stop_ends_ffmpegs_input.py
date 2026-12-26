"""stop() does not wait out an ffmpeg whose camera has gone quiet.

The camera stops sending at once on our BYE, and an ffmpeg that is told to stop
while it waits for a packet does not notice: every close took 5 s and ended in a
kill (measured on an A001064 and an A001513). It is told that its input is over
as well, and finishes its file."""

import shutil
import subprocess
import time
from unittest.mock import MagicMock

import pytest

from aidot_cameras.camera.sdes import SdesSession


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="no ffmpeg")
async def test_a_real_ffmpeg_in_a_silent_read_ends_and_finishes_its_file(tmp_path):
    sdp, out = tmp_path / "in.sdp", tmp_path / "out.mp4"
    source = ["ffmpeg", "-v", "error", "-re", "-f", "lavfi", "-i"]
    source += ["testsrc2=size=192x108:rate=20:duration=4", "-c:v", "libx264"]
    source += ["-preset", "ultrafast", "-g", "10", "-bsf:v", "dump_extra"]
    source += ["-f", "rtp", "-sdp_file", str(sdp), "rtp://127.0.0.1:41900"]
    feeding = subprocess.Popen(source)
    proc = None
    try:
        deadline = time.monotonic() + 5
        while not (sdp.exists() and sdp.stat().st_size):
            assert time.monotonic() < deadline
            time.sleep(0.05)
        reading = ["ffmpeg", "-v", "error", "-protocol_whitelist", "file,udp,rtp"]
        reading += ["-analyzeduration", "500000", "-probesize", "100000"]
        reading += ["-i", str(sdp), "-c", "copy", str(out)]
        proc = subprocess.Popen(
            reading, stdin=subprocess.DEVNULL, stderr=subprocess.PIPE
        )
        feeding.wait(10)
        time.sleep(0.5)
        done = MagicMock()
        done.done.return_value = True
        session = SdesSession(
            proc=proc, sdp_path=str(sdp), outgoing_q=MagicMock(), mqtt_fut=done
        )
        begin = time.monotonic()
        await session.stop()
        assert time.monotonic() - begin < 3
        assert proc.returncode not in (None, -9)
    finally:
        feeding.kill()
        if proc is not None:
            proc.kill()
    probe = ["ffprobe", "-v", "error", "-show_entries", "stream=codec_name"]
    found = subprocess.run([*probe, str(out)], capture_output=True, text=True)
    assert "h264" in found.stdout, found.stderr
