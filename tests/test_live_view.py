"""Which stream a live view asks for, and when it starts (camera/live_view.py).

A camera takes both from our peer id: client class 2 gets the H.264 sub stream
whatever else is sent, class 0 the main stream (H.265, full resolution), and
playCmd 0 plays as soon as the session is connected. Both choices are off by
default, and the default peer id and offer are pinned here byte for byte.
"""

from __future__ import annotations

import asyncio
import fractions
import logging
import socket
import struct
import threading
import time
import types

import av
import numpy as np
import pytest

from aidot_cameras.camera import client as cc
from aidot_cameras.camera import hls_ts, live_view, sdes_open, webrtc_open
from aidot_cameras.camera.live_still import (
    jpeg_from_keyframe,
    keyframe_codec,
    live_still_of,
)
from aidot_cameras.camera.live_view import MainStreamStills, client_class_of
from aidot_cameras.camera.model_profiles import GENERIC_PROFILE, resolve_model_profile
from tests.keepalive_driver import FakeSession, SdesKeepaliveRun, no_media
from tests.test_sdes_dedup import _bridge_kwargs, _drain, _srtp_pair, _udp

TERMINAL = "0123456789abcdef0123456789abcdef"
URL = "rtsp://127.0.0.1:8554/cam"
SDES_DEFAULT = f"{TERMINAL}_200000_2_0_1"
DTLS_DEFAULT = f"{TERMINAL}_200000_2_0_2"
MAIN = f"{TERMINAL}_000000_2_0_0"


@pytest.fixture(autouse=True)
def _fixed(monkeypatch):
    monkeypatch.setattr(cc, "_stable_terminal_id", lambda *a, **k: TERMINAL)
    monkeypatch.setattr(cc, "_ffmpeg_path", lambda *a: "/usr/bin/ffmpeg")


def _open_peer_id(cam, monkeypatch, *, sdes=True, **open_args):
    """The peer id the open itself makes, from its real credentials phase."""

    async def _answer(*_a, **_k):
        return {"userId": 1, "userUuid": "u"}

    async def _url():
        return "wss://broker.example.invalid/mqtt"

    monkeypatch.setattr(cam, "_mqtt_client_id", lambda: "c1", raising=False)
    monkeypatch.setattr(cam, "_async_get_mqtt_url", _url)
    monkeypatch.setattr(cam, "async_get_device_user_info", _answer, raising=False)
    monkeypatch.setattr(cam, "async_get_ice_config_http", _answer)
    # Zeros where the id is random, so the whole of it can be compared.
    monkeypatch.setattr("os.urandom", lambda n: bytes(n))
    ps = webrtc_open._DtlsOpenState.__new__(webrtc_open._DtlsOpenState)
    fields = {
        "on_frame": None,
        "stream_id": 0,
        "output_path": None,
        "rtsp_push_url": None,
        "reuse_peer_id": None,
        "_skip_ice_config": True,
        "_ice_config": None,
        "use_sdes": sdes,
        "_status": lambda *_a: None,
        "_trace": lambda *_a: None,
        **open_args,
    }
    for name, value in fields.items():
        setattr(ps, name, value)
    asyncio.run(webrtc_open._dtls_open_credentials_and_mqtt_setup(cam, ps))
    return ps.peer_id


def _offer(cam, monkeypatch, peer_id, *, sd_playback=None):
    """The SDP offer the real build phase makes, with nothing random in it."""
    monkeypatch.setattr("os.urandom", lambda n: bytes(n))
    monkeypatch.setattr(sdes_open, "_new_ice_credentials", lambda: ("UFRG", "P" * 24))
    monkeypatch.setattr(sdes_open.time, "time", lambda: 1_800_000_000)
    monkeypatch.setenv("AIDOT_SDES_LIVEPLAY_ECHO_S", "0")
    cam._sdes_fast_liveplay_opt = True

    class _Out(list):
        put_nowait = list.append

    class _Phase(types.SimpleNamespace):
        pass

    async def _run():
        resp = asyncio.get_running_loop().create_future()
        resp.set_result({"code": 200, "livePlay": 1})
        ps = _Phase(
            peer_id=peer_id,
            sd_playback=sd_playback,
            user_id="u1",
            device_id="d1",
            numeric_uid_raw=None,
            outgoing_q=_Out(),
            _status=lambda *_a: None,
            liveplay_echo_ev=asyncio.Event(),
            liveplay_resp_fut=resp,
            talk=False,
            local_ip="192.0.2.10",
            audio_port=40000,
            video_port=40002,
            _public_ip=None,
            _relay_addrs={},
            _audio_sock="A",
            _video_sock="V",
            _conn_mode="auto",
            _dc_probe_fp=None,
            _live_power_type=1,
            _live_p2p_cache=2,
        )
        await sdes_open._sdes_open_build_offer(cam, ps)
        return ps

    return asyncio.run(_run())


# --- off by default, and then nothing has changed --------------------------- #

DEFAULT_OFFER = (
    "v=0\r\n"
    "o=- 1800000000 1800000000 IN IP4 192.0.2.10\r\n"
    "s=-\r\n"
    "t=0 0\r\n"
    "a=group:BUNDLE 0 1\r\n"
    "m=audio 40000 RTP/SAVPF 0 8\r\n"
    "c=IN IP4 192.0.2.10\r\n"
    "a=recvonly\r\n"
    "a=mid:0\r\n"
    f"a=crypto:1 AES_CM_128_HMAC_SHA1_80 inline:{'A' * 40}\r\n"
    "a=rtpmap:0 PCMU/8000\r\n"
    "a=rtpmap:8 PCMA/8000\r\n"
    "a=rtcp-mux\r\n"
    "a=ice-ufrag:UFRG\r\n"
    f"a=ice-pwd:{'P' * 24}\r\n"
    "a=candidate:1 1 udp 2130706431 192.0.2.10 40000 typ host\r\n"
    "m=video 40002 RTP/SAVPF 96\r\n"
    "c=IN IP4 192.0.2.10\r\n"
    "a=recvonly\r\n"
    "a=mid:1\r\n"
    f"a=crypto:1 AES_CM_128_HMAC_SHA1_80 inline:{'A' * 40}\r\n"
    "a=rtpmap:96 H264/90000\r\n"
    "a=fmtp:96 level-asymmetry-allowed=1;packetization-mode=1;"
    "profile-level-id=42e01f\r\n"
    "a=rtcp-mux\r\n"
    "a=ice-ufrag:UFRG\r\n"
    f"a=ice-pwd:{'P' * 24}\r\n"
    "a=candidate:1 1 udp 2130706431 192.0.2.10 40002 typ host\r\n"
)


@pytest.mark.parametrize("model", ["A001064", "A001513"])
def test_the_default_sdes_peer_id_and_offer_are_what_they_were(
    make_camera_device_client, monkeypatch, model
):
    cam = make_camera_device_client(model)
    assert cam.sdes_main_stream is None and cam.live_play_at_connect is None
    assert _open_peer_id(cam, monkeypatch, rtsp_push_url=URL) == SDES_DEFAULT
    ps = _offer(cam, monkeypatch, SDES_DEFAULT)
    assert ps.sdes_offer_sdp == DEFAULT_OFFER
    assert ps.main_stream is False and ps.pinned_video_pt == 96


def test_the_default_dtls_peer_id_is_what_it_was(
    make_camera_device_client, monkeypatch
):
    cam = make_camera_device_client("A000088")
    peer = _open_peer_id(cam, monkeypatch, sdes=False, on_frame=lambda _f: None)
    assert peer == DTLS_DEFAULT


def test_the_keepalive_loop_asks_for_the_same_by_default(
    monkeypatch, make_camera_device_client
):
    monkeypatch.setattr("os.urandom", lambda n: bytes(n))
    cam = make_camera_device_client("A001064")
    assert SdesKeepaliveRun(monkeypatch, cam, [FakeSession()]).run().peer_ids[0] == (
        SDES_DEFAULT
    )


# --- the full resolution ----------------------------------------------------- #


def _by_attribute(cam, monkeypatch):
    cam.sdes_main_stream = True


def _by_environment(cam, monkeypatch):
    monkeypatch.setenv("AIDOT_SDES_MAIN_STREAM", "1")


@pytest.mark.parametrize("switch_on", [_by_attribute, _by_environment])
@pytest.mark.parametrize("model", ["A001064", "A001513"])
def test_the_main_stream_is_asked_for_with_both_codecs(
    make_camera_device_client, monkeypatch, model, switch_on
):
    cam = make_camera_device_client(model)
    switch_on(cam, monkeypatch)
    # An explicit H.264 pin does not take the H.265 out of this offer.
    monkeypatch.setenv("AIDOT_SDES_VIDEO_PT", "96")
    peer = _open_peer_id(cam, monkeypatch, rtsp_push_url=URL)
    assert peer == MAIN
    ps = _offer(cam, monkeypatch, peer)
    assert ps.main_stream is True and ps.pinned_video_pt is None
    assert ps.sdes_offer_sdp == DEFAULT_OFFER.replace(
        "RTP/SAVPF 96\r\n", "RTP/SAVPF 96 97\r\n"
    ).replace(
        "profile-level-id=42e01f\r\n",
        "profile-level-id=42e01f\r\na=rtpmap:97 H265/90000\r\na=fmtp:97 level-id=93\r\n",
    )


def test_the_cameras_own_choice_wins_over_the_environment(
    make_camera_device_client, monkeypatch
):
    monkeypatch.setenv("AIDOT_SDES_MAIN_STREAM", "1")
    cam = make_camera_device_client("A001064")
    cam.sdes_main_stream = False
    assert _open_peer_id(cam, monkeypatch, rtsp_push_url=URL) == SDES_DEFAULT
    with pytest.raises(TypeError):
        cam.sdes_main_stream = "on"


def test_a_recording_gets_it_and_a_session_without_a_viewer_does_not(
    make_camera_device_client, monkeypatch
):
    cam = make_camera_device_client("A001064")
    cam.sdes_main_stream = cam.live_play_at_connect = True
    main_now = f"{TERMINAL}_000000_0_0_0"
    assert _open_peer_id(cam, monkeypatch, output_path="/tmp/x.mp4") == main_now
    # A talk's own session: nothing shows or stores its picture, and on_frame
    # is never called on an SDES camera.
    assert _open_peer_id(cam, monkeypatch) == SDES_DEFAULT
    assert _open_peer_id(cam, monkeypatch, on_frame=print) == SDES_DEFAULT


def test_a_dtls_camera_ignores_it_and_says_so_once(
    make_camera_device_client, monkeypatch, caplog
):
    cam = make_camera_device_client("A000088")
    assert cam.sdes_main_stream_supported is False
    cam.sdes_main_stream = True
    with caplog.at_level(logging.WARNING, logger=live_view.__name__):
        for _ in range(3):
            peer = _open_peer_id(cam, monkeypatch, sdes=False, on_frame=print)
            assert peer == DTLS_DEFAULT
    # An older python-aidot has a line of its own in there (the redacted record).
    said = [r.getMessage() for r in caplog.records if r.name == live_view.__name__]
    assert len(said) == 1 and "ignored" in said[0] and "A000088" in said[0]


def test_an_sdes_camera_opened_over_dtls_stays_on_the_normal_stream(
    make_camera_device_client, monkeypatch
):
    cam = make_camera_device_client("A001064")
    cam.sdes_main_stream = True
    peer = _open_peer_id(cam, monkeypatch, sdes=False, on_frame=print)
    assert peer == DTLS_DEFAULT


def test_without_ffmpeg_the_normal_stream_is_used(
    make_camera_device_client, monkeypatch, caplog
):
    monkeypatch.setattr(cc, "_ffmpeg_path", lambda *a: None)
    cam = make_camera_device_client("A001064")
    assert cam.sdes_main_stream_supported is True
    cam.sdes_main_stream = True
    with caplog.at_level(logging.WARNING, logger=live_view.__name__):
        assert _open_peer_id(cam, monkeypatch, rtsp_push_url=URL) == SDES_DEFAULT
    assert "ffmpeg" in caplog.text


def test_the_in_sync_ts_is_not_promised_for_it(make_camera_device_client, monkeypatch):
    monkeypatch.setattr(hls_ts, "enabled", lambda *_a: True)
    cam = make_camera_device_client("A001064")
    cam._raw_device["properties"].pop("Battery_remaining", None)
    cam._keepalive_rtsp_url = URL
    assert cam._hls_ts_eligible() is True
    cam.sdes_main_stream = True
    assert cam._hls_ts_eligible() is False
    assert cam._hls_ts_expected() is False
    assert cam.hls_ts_url() is None and cam._hls_ts_session() is None


def test_its_h265_is_served_by_ffmpeg_and_never_taken_for_a_wrong_codec():
    pinned = sdes_open._pinned_video_pt(None, main_stream=True)
    assert pinned is None
    assert sdes_open._pinned_video_pt(None) == 96
    # What is served is what arrives, whichever of the two.
    assert sdes_open._serve_video_pt(97, 97, pinned) == 97
    assert sdes_open._serve_video_pt(96, 96, pinned) == 96
    assert not sdes_open._should_direct_publish(URL, None, None, 97)
    assert not sdes_open._should_retry_pinned_codec(
        97, pinned, ts_expected=True, mismatches=0
    )


def test_the_sub_streams_parameter_sets_stay_with_the_sub_stream(monkeypatch):
    monkeypatch.setattr(sdes_open, "_inject_sprop", lambda sdp, dev: sdp + dev)
    main, sub = (types.SimpleNamespace(main_stream=m) for m in (True, False))
    assert sdes_open._with_sprop(sub, "sdp-", "d1") == "sdp-d1"
    assert sdes_open._with_sprop(main, "sdp-", "d1") == "sdp-"
    assert sdes_open._should_capture_sprop("video", True, False, False) is True
    assert sdes_open._should_capture_sprop("video", True, False, True) is False


# --- giving up on it --------------------------------------------------------- #


def _classes(run):
    return [client_class_of(p) for p in run.peer_ids]


def test_three_opens_without_video_go_back_to_the_normal_stream(
    monkeypatch, make_camera_device_client, caplog
):
    monkeypatch.setenv("AIDOT_FUTILE_KEEPALIVE_LIMIT", "0")
    cam = make_camera_device_client("A001064")
    cam.sdes_main_stream = True
    script = no_media(3) + [FakeSession(life=20), FakeSession(life=20)]
    with caplog.at_level(logging.WARNING, logger=live_view.__name__):
        run = SdesKeepaliveRun(monkeypatch, cam, script).run()
    assert _classes(run)[:5] == [0, 0, 0, 2, 2]
    assert sum("goes back to the normal stream" in m for m in caplog.messages) == 1
    # Switched off and on again, it is asked for anew.
    cam.sdes_main_stream = False
    cam.sdes_main_stream = True
    assert cam._main_stream_no_media == 0


def test_video_in_between_starts_the_count_again(
    monkeypatch, make_camera_device_client
):
    monkeypatch.setenv("AIDOT_FUTILE_KEEPALIVE_LIMIT", "0")
    cam = make_camera_device_client("A001064")
    cam.sdes_main_stream = True
    script = no_media(2) + [FakeSession(life=20)] + no_media(2) + [FakeSession(life=20)]
    run = SdesKeepaliveRun(monkeypatch, cam, script).run()
    assert set(_classes(run)) == {0}


def test_a_camera_that_sends_nothing_at_all_gets_the_full_resolution_back(
    monkeypatch, make_camera_device_client
):
    """The normal stream brought nothing either, so the stream was not why."""
    monkeypatch.setenv("AIDOT_FUTILE_KEEPALIVE_LIMIT", "0")
    cam = make_camera_device_client("A001064")
    cam.sdes_main_stream = True
    script = no_media(4) + [FakeSession(life=20)]
    run = SdesKeepaliveRun(monkeypatch, cam, script).run()
    assert _classes(run)[:5] == [0, 0, 0, 2, 0]


# --- play at connect --------------------------------------------------------- #


@pytest.mark.parametrize("by_env", [True, False])
@pytest.mark.parametrize(
    ("model", "sdes", "want"),
    [
        ("A001064", True, f"{TERMINAL}_200000_0_0_1"),
        ("A000088", False, f"{TERMINAL}_200000_0_0_2"),
    ],
)
def test_play_at_connect_changes_field_three_alone(
    make_camera_device_client, monkeypatch, model, sdes, want, by_env
):
    cam = make_camera_device_client(model)
    if by_env:
        monkeypatch.setenv("AIDOT_LIVE_PLAY_AT_CONNECT", "1")
    else:
        cam.live_play_at_connect = True
    where = {"rtsp_push_url": URL} if sdes else {"on_frame": print}
    assert _open_peer_id(cam, monkeypatch, sdes=sdes, **where) == want
    # A session that shows its picture to nobody waits, as before.
    quiet = _open_peer_id(cam, monkeypatch, sdes=sdes)
    assert quiet == (SDES_DEFAULT if sdes else DTLS_DEFAULT)


def test_a_card_playback_is_not_touched_by_either(
    make_camera_device_client, monkeypatch
):
    from aidot_cameras.camera.sd_playback import playback_peer_id

    monkeypatch.setattr("os.urandom", lambda n: bytes(n))
    cam = make_camera_device_client("A001064")
    cam.live_play_at_connect = cam.sdes_main_stream = True
    peer = playback_peer_id(cam, sdes=True)
    assert peer == f"{TERMINAL}_000000_1_0_0"
    # The open takes it as it comes, and does not take it for a live view.
    assert (
        _open_peer_id(cam, monkeypatch, output_path="/x.ts", reuse_peer_id=peer) == peer
    )
    assert _offer(cam, monkeypatch, peer, sd_playback=object()).main_stream is False


@pytest.mark.parametrize(
    ("peer", "want"),
    [(SDES_DEFAULT, 2), (MAIN, 0), ("a_4bcdef_2_0_1", 4), ("", 2), (None, 2)],
)
def test_the_class_is_read_back_from_a_peer_id(peer, want):
    assert client_class_of(peer) == want


# --- the quality command on an A001513 --------------------------------------- #


class _Session:
    def __init__(self, **attrs):
        self.sent = []
        self.__dict__.update(attrs)

    def _avio_cmd(self, cmd, payload):
        self.sent.append(cmd)
        return True

    async def async_avio_request(self, cmd, payload, **_kw):
        self.sent.append(cmd)


@pytest.mark.parametrize("quality", ["hd", "sd", "auto"])
def test_the_quality_command_never_reaches_an_ordinary_a001513_view(
    make_camera_device_client, caplog, quality
):
    cam = make_camera_device_client("A001513")
    cam._stream_session = s = _Session(client_class=2)
    with caplog.at_level(logging.WARNING):
        assert asyncio.run(cam.async_set_resolution(quality)) is False
    assert s.sent == [] and "stop the picture" in caplog.text
    # Not remembered either, so no later session is sent it.
    assert cam._desired_quality is None
    cam._desired_quality = quality
    cam._apply_pending_resolution()
    assert s.sent == []


def test_with_no_session_the_next_one_decides(make_camera_device_client):
    cam = make_camera_device_client("A001513")
    cam._stream_session = None
    assert asyncio.run(cam.async_set_resolution("hd")) is False
    cam.sdes_main_stream = True
    assert asyncio.run(cam.async_set_resolution("hd")) is True
    cam._stream_session = s = _Session(client_class=0)
    cam._apply_pending_resolution()
    assert s.sent == [800]


def test_other_views_are_sent_it_as_before(make_camera_device_client):
    for model, client_class in (("A001513", 0), ("A001064", 2), ("A001064", 0)):
        cam = make_camera_device_client(model)
        cam._stream_session = s = _Session(client_class=client_class)
        assert asyncio.run(cam.async_set_resolution("hd")) is True
        assert s.sent == [800], (model, client_class)


def test_the_model_table_says_which_camera():
    assert resolve_model_profile("LK.IPC.A001513").quality_on_sub_stream is False
    assert resolve_model_profile("LK.IPC.A001064").quality_on_sub_stream is True
    assert GENERIC_PROFILE.quality_on_sub_stream is True


# --- a snapshot during a full-resolution view -------------------------------- #


def _h265_keyframe() -> bytes:
    try:
        enc = av.CodecContext.create("libx265", "w")
    except Exception:
        pytest.skip("no H.265 encoder in this PyAV")
    enc.width, enc.height, enc.pix_fmt = 128, 96, "yuv420p"
    enc.time_base = fractions.Fraction(1, 15)
    enc.options = {"preset": "ultrafast", "x265-params": "log-level=none:info=0"}
    luma = np.random.default_rng(1).integers(0, 255, (144, 128), np.uint8)
    frame = av.VideoFrame.from_ndarray(luma, format="yuv420p")
    frame.pts = 0
    out = [bytes(p) for p in enc.encode(frame)]
    out += [bytes(p) for p in enc.encode(None)]
    return out[0]


def _nals(au: bytes) -> "list[bytes]":
    parts = au.replace(b"\x00\x00\x00\x01", b"\x00\x00\x01").split(b"\x00\x00\x01")
    return [p for p in parts if p]


def _h265_rtp(au: bytes, seq: int, ts: int, ssrc: int = 0x5075) -> "list[bytes]":
    """The access unit as RTP (RFC 7798), the slices in fragments."""
    payloads = []
    for nal in _nals(au):
        kind = (nal[0] >> 1) & 0x3F
        if len(nal) <= 400:
            payloads.append(nal)
            continue
        body = [nal[i : i + 400] for i in range(2, len(nal), 400)]
        for i, part in enumerate(body):
            flags = (0x80 if i == 0 else 0) | (0x40 if i == len(body) - 1 else 0)
            payloads.append(bytes([49 << 1, nal[1], flags | kind]) + part)
    return [
        struct.pack(
            "!BBHII",
            0x80,
            97 | (0x80 if i == len(payloads) - 1 else 0),
            (seq + i) & 0xFFFF,
            ts,
            ssrc,
        )
        + p
        for i, p in enumerate(payloads)
    ]


def test_an_h265_keyframe_makes_a_still():
    au = _h265_keyframe()
    assert keyframe_codec(au) == "hevc"
    jpeg = jpeg_from_keyframe(au)
    assert jpeg and jpeg[:2] == b"\xff\xd8"
    # Without its parameter sets it decodes for nobody.
    slices = [n for n in _nals(au) if (n[0] >> 1) & 0x3F < 32]
    assert keyframe_codec(b"".join(b"\x00\x00\x01" + n for n in slices)) is None


def test_a_keyframe_is_noted_whole_or_not_at_all():
    au = _h265_keyframe()
    pkts = _h265_rtp(au, 65530, 1000)
    assert len(pkts) > 5
    noted = []
    stills = MainStreamStills(noted.append)
    # One packet late, as a resent one is.
    for p in [*pkts[:3], *pkts[4:], pkts[3]]:
        stills.feed(p, 1.0)
    assert [_nals(u) for u in noted] == [_nals(au)]
    # One lost: nothing is noted, however long it is waited for.
    after = _h265_rtp(au, 65530 + len(pkts), 4000)
    for p in [*after[:3], *after[4:]]:
        stills.feed(p, 2.0)
    stills.feed(_h265_rtp(au, 65530 + 2 * len(pkts), 7000)[0], 9.0)
    assert len(noted) == 1


def test_the_bridge_notes_the_keyframes_of_a_full_resolution_view(monkeypatch):
    monkeypatch.setattr(sdes_open, "_video_nack_seqs", lambda *a, **k: [])
    au = _h265_keyframe()
    tx, build_rx, key = _srtp_pair()
    cam_media, cam_other, lo_video, lo_audio, camera = (_udp() for _ in range(5))
    holder = live_still_of(types.SimpleNamespace())
    first_pt = [None]
    fn = sdes_open.make_sdes_bridge(
        **_bridge_kwargs(
            _answer_pt_kinds={97: "video", 8: "audio"},
            _answer_video_pt=[97],
            _audio_sock=cam_media,
            _video_sock=cam_other,
            _avio_responses={},
            _bridge_turn_ips=set(),
            _bridge_uc_info=dict(ufrag=None, pwd=None, cands=[], sent=True, prflx=[]),
            _cam_ice_cands=[],
            _cmd_chan=[None],
            _first_audio_pt=[None],
            _first_video_pt=first_pt,
            _ice_progress=[0.0],
            _lo_audio_port=lo_audio.getsockname()[1],
            _lo_video_port=lo_video.getsockname()[1],
            _media_counts=[0, 0],
            _media_path=[None],
            _media_progress=[0.0],
            _our_tx_srtp_key_audio=key,
            _proc_holder=[None],
            _relay_addrs=[],
            _sctp={"state": "CLOSED"},
            _socket_br=socket,
            _status=lambda *_a: None,
            _teardown_holder=[False],
            _trace=lambda *_a, **_k: None,
            _turn_send_indication=lambda *_a, **_k: False,
            _build_srtp_rx=build_rx,
            _is_self_peer_ip=lambda *_a, **_k: False,
            _on_srtp_rx_built=lambda *_a: None,
            _on_srtp_rx_error=lambda *_a: None,
            get_srtp_key_audio=lambda: key,
            get_cam_key_audio=lambda: key,
            get_dc_answer_has_app=lambda: False,
            _stills=MainStreamStills(holder.note),
        )
    )
    thread = threading.Thread(target=fn, daemon=True)
    thread.start()
    try:
        pkts = _h265_rtp(au, 100, 1000)
        for pkt in pkts:
            camera.sendto(tx.protect(pkt), cam_media.getsockname())
            time.sleep(0.002)
        served = _drain(lo_video)
    finally:
        cam_media.close()
        cam_other.close()
        thread.join(timeout=5)
        for s in (lo_video, lo_audio, camera):
            s.close()
    assert first_pt == [97] and len(served) == len(pkts)
    assert _nals(holder.fresh(60.0) or b"") == _nals(au)


# --- where it is wired in ---------------------------------------------------- #


def test_the_open_hands_the_bridge_and_the_session_what_they_need():
    """The open itself needs a camera, so its two hand-overs are read."""
    import ast

    from tests.ast_guards import calls_to, module_tree

    tree = module_tree("aidot_cameras.camera.sdes_open")
    kw = {
        k.arg: ast.unparse(k.value)
        for name in ("make_sdes_bridge", "SdesSession")
        for c in calls_to(tree, name)
        for k in c.keywords
    }
    assert kw["client_class"] == "client_class_of(ps.peer_id)"
    assert kw["_stills"].endswith("if ps.main_stream else None")
    # Worked out once, for the offer; the rest of the open reads that.
    (pin,) = calls_to(tree, "_pinned_video_pt")
    assert "ps.main_stream" in ast.unparse(pin)
    (serve,) = calls_to(tree, "_serve_video_pt")
    assert ast.unparse(serve.args[2]) == "ps.pinned_video_pt"
