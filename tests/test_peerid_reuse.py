"""Every attempt of the SDES keepalive loop offers under a peer id of its own.

The A001064 and A001513 firmware drops an offer under a peer id it still has a
session for, without an answer, so a retry on the same id could not work while
the session before it lived. Under a new id the camera closes that session
itself, as the terminal field in it is ours (_stable_terminal_id). This locks:
  - the impl accepts reuse_peer_id and uses it verbatim when given;
  - it mints a fresh one when not given;
  - the loop never offers twice under one id.
"""

import inspect
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import aidot_cameras.camera.client as cc


def _impl_signature():
    for cls in vars(cc).values():
        if isinstance(cls, type) and "_async_open_webrtc_stream_impl" in cls.__dict__:
            return inspect.signature(cls.__dict__["_async_open_webrtc_stream_impl"])
    raise AssertionError("impl not found")


def test_impl_accepts_reuse_peer_id_defaulting_to_none():
    p = _impl_signature().parameters.get("reuse_peer_id")
    assert p is not None, "impl must accept reuse_peer_id"
    assert p.default is None, "default None preserves mint-per-call for other callers"


def test_impl_uses_reuse_peer_id_verbatim_when_given():
    """A supplied peerid is used as-is, not regenerated: the open's peer id is
    ``reuse_peer_id or <fresh one>``."""
    import ast

    from tests.ast_guards import dtls_open_family, name_of

    picks = [
        n.value
        for fn in dtls_open_family()
        for n in ast.walk(fn)
        if isinstance(n, ast.Assign)
        and isinstance(n.value, ast.BoolOp)
        and isinstance(n.value.op, ast.Or)
        and name_of(n.value.values[0]) == "reuse_peer_id"
    ]
    assert picks, "when a peerid is supplied it must be used as-is"
    assert any(name_of(p.values[-1]) == "generate_webrtc_peer_id" for p in picks)


def test_sdes_keepalive_loop_never_offers_twice_on_one_peerid(
    monkeypatch, make_camera_device_client
):
    from tests.keepalive_driver import FakeSession, SdesKeepaliveRun, no_media

    monkeypatch.setenv("AIDOT_FUTILE_KEEPALIVE_LIMIT", "0")
    cam = make_camera_device_client("A001064")
    script = no_media(4) + [FakeSession(media=True, life=20)] + no_media(1)
    ids = SdesKeepaliveRun(monkeypatch, cam, script).run().peer_ids
    assert len(ids) > 5 and all(ids)
    assert len(set(ids)) == len(ids)
    # What lets the camera know them for one client, and drop the one before.
    assert len({i.split("_")[1] for i in ids}) == 1


def test_generate_peer_id_is_unique_per_call():
    gen = None
    for cls in vars(cc).values():
        if isinstance(cls, type) and "generate_webrtc_peer_id" in cls.__dict__:
            gen = cls.generate_webrtc_peer_id
            break
    assert gen is not None
    a = gen(live_type=2, stream_id=0, sdes=True)
    b = gen(live_type=2, stream_id=0, sdes=True)
    assert a != b and a.endswith("_2_0_1") and b.endswith("_2_0_1")
