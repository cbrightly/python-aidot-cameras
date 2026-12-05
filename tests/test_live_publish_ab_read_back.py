"""scripts/live_publish_ab.py's reader counts an undecodable packet and goes on.

A live CI run (2026-12-05) failed two SDES cameras on the first undecodable
H.264 packet after 169 and 279 good frames: PyAV's decode() raised
InvalidDataError(1094995529, ..., 'avcodec_send_packet()') and that ended the
read, where a viewer (ffmpeg, Home Assistant's stream worker) logs it and
carries on, and the live gate counts such packets (decode_err) instead.

FFmpeg's H.264 decoder conceals most damage without an error, so the test
decodes a real stream and makes exactly one packet raise the field's error.
"""

import importlib.util
import pathlib

import av
import numpy as np

_SCRIPT = (
    pathlib.Path(__file__).resolve().parent.parent / "scripts" / "live_publish_ab.py"
)


def _module():
    spec = importlib.util.spec_from_file_location("live_publish_ab", _SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _h264(path, frames=60):
    out = av.open(str(path), "w", format="matroska")
    st = out.add_stream("libx264", rate=15)
    st.width, st.height, st.pix_fmt = 64, 48, "yuv420p"
    st.options = {"g": "15", "bf": "0"}
    for i in range(frames):
        img = np.full((48, 64, 3), (i * 4) % 255, dtype=np.uint8)
        f = av.VideoFrame.from_ndarray(img, format="rgb24").reformat(format="yuv420p")
        f.pts = i
        for pkt in st.encode(f):
            out.mux(pkt)
    for pkt in st.encode(None):
        out.mux(pkt)
    out.close()


class _Packet:
    def __init__(self, real, bad):
        self._real, self._bad = real, bad

    def decode(self):
        if self._bad:
            raise av.error.InvalidDataError(
                1094995529,
                "Invalid data found when processing input",
                "avcodec_send_packet()",
            )
        return self._real.decode()


class _Container:
    """The real container, with its 30th video packet undecodable."""

    def __init__(self, real):
        self._real = real
        self.streams = real.streams

    def demux(self, stream):
        for n, pkt in enumerate(self._real.demux(stream), start=1):
            yield _Packet(pkt, bad=(n == 30))

    def close(self):
        self._real.close()


def test_an_undecodable_packet_is_counted_not_fatal(tmp_path, monkeypatch):
    path = tmp_path / "stream.mkv"
    _h264(path)
    real_open = av.open
    monkeypatch.setattr(av, "open", lambda *a, **k: _Container(real_open(*a, **k)))
    res = _module()._read_back(str(path), view_s=30.0)
    assert "error" not in res, res
    assert res["decode_errors"] == 1, res
    assert res["frames"] >= 50, res
    assert res["codecs"] == ["h264"]


def test_a_stream_with_no_frame_at_all_is_an_error(tmp_path, monkeypatch):
    path = tmp_path / "stream.mkv"
    _h264(path, frames=1)

    class _AllBad(_Container):
        def demux(self, stream):
            for pkt in self._real.demux(stream):
                yield _Packet(pkt, bad=True)

    real_open = av.open
    monkeypatch.setattr(av, "open", lambda *a, **k: _AllBad(real_open(*a, **k)))
    res = _module()._read_back(str(path), view_s=30.0)
    assert res["frames"] == 0 and "error" in res, res
