"""An aidot camera session speaks DTLS 1.0 to 1.2, never 1.3, with keys on P-256.

cryptography 51 ships wheels built on OpenSSL 4.1, which offers DTLS 1.3 by
default with a post-quantum key share: an uncapped ClientHello is about 1650
bytes. The vendored aiortc sends each datagram with ``bio_read(1500)``, so that
hello went out cut short and was never answered. When the library is the DTLS
client (role reversal) the session never connected. The cameras speak 1.0 and
1.2 only, so a context built for an aidot certificate is now capped at 1.2,
whose hello carries no key share; a certificate nobody tagged keeps aiortc's
own settings.
"""

from __future__ import annotations

import pytest
from OpenSSL import SSL

from aidot_cameras._vendor.aiortc import rtcdtlstransport as dtls
from aidot_cameras.camera.webrtc_open import _install_dtls_version_patch

_DTLS1 = 0xFEFF
_DTLS1_2 = 0xFEFD
_PROFILES = [dtls.SRTP_AES128_CM_SHA1_80]


def _cert(tagged: bool):
    cert = dtls.RTCCertificate.generateCertificate()
    if tagged:
        cert._aidot_dtls10 = True
    return cert


@pytest.fixture
def versions_set(monkeypatch):
    """Record the min and max versions each context is given."""
    _install_dtls_version_patch()
    calls: "dict[str, list[int]]" = {"min": [], "max": []}
    orig_min = SSL.Context.set_min_proto_version
    orig_max = SSL.Context.set_max_proto_version

    def _min(self, version):
        calls["min"].append(version)
        return orig_min(self, version)

    def _max(self, version):
        calls["max"].append(version)
        return orig_max(self, version)

    monkeypatch.setattr(SSL.Context, "set_min_proto_version", _min)
    monkeypatch.setattr(SSL.Context, "set_max_proto_version", _max)
    return calls


def test_an_aidot_session_is_held_to_dtls_1_0_through_1_2(versions_set):
    _cert(tagged=True)._create_ssl_context(srtp_profiles=_PROFILES)
    assert versions_set["min"] == [_DTLS1]
    assert versions_set["max"] == [_DTLS1_2]


def test_another_aiortc_session_keeps_its_own_versions(versions_set):
    _cert(tagged=False)._create_ssl_context(srtp_profiles=_PROFILES)
    assert versions_set == {"min": [], "max": []}


def _pump(src, dst, copy=None) -> None:
    while True:
        try:
            data = src.bio_read(65536)
        except SSL.WantReadError:
            return
        if not data:
            return
        dst.bio_write(data)
        if copy is not None:
            copy += data


def _client_hello(tagged: bool) -> "list[int]":
    _install_dtls_version_patch()
    conn = SSL.Connection(
        _cert(tagged=tagged)._create_ssl_context(srtp_profiles=_PROFILES), None
    )
    conn.set_connect_state()
    try:
        conn.do_handshake()
    except SSL.WantReadError:
        pass
    sizes = []
    while True:
        try:
            data = conn.bio_read(65536)
        except SSL.WantReadError:
            break
        if not data:
            break
        sizes.append(len(data))
    return sizes


def test_our_client_hello_fits_the_datagram_aiortc_sends():
    """aiortc reads each outgoing datagram with bio_read(1500); a hello longer
    than that is cut short on the wire."""
    sizes = _client_hello(tagged=True)
    assert sizes and max(sizes) <= 1500


def _handshake(cam_ctx) -> "tuple[SSL.Connection, SSL.Connection, bytes]":
    """Our side as an aidot session builds it, against a camera's context; the
    bytes are what we sent."""
    _install_dtls_version_patch()
    ours = SSL.Connection(
        _cert(tagged=True)._create_ssl_context(srtp_profiles=_PROFILES), None
    )
    cam = SSL.Connection(cam_ctx, None)
    sent = bytearray()
    ours.set_accept_state()
    cam.set_connect_state()
    for _ in range(20):
        for conn in (ours, cam):
            try:
                conn.do_handshake()
            except SSL.WantReadError:
                pass
        _pump(cam, ours)
        _pump(ours, cam, sent)
    return ours, cam, bytes(sent)


def test_two_aidot_peers_negotiate_dtls_1_2():
    """Both ends built the way an aidot session builds them - the shape of the
    E2E fake camera and client - settle on 1.2 whatever the OpenSSL offers."""
    ours, cam, _ = _handshake(
        _cert(tagged=True)._create_ssl_context(srtp_profiles=_PROFILES)
    )
    assert ours.get_protocol_version_name() == "DTLSv1.2"
    assert cam.get_protocol_version_name() == "DTLSv1.2"


def _key_exchange_curve(sent: bytes) -> int:
    """The named curve in the ServerKeyExchange of a DTLS server's bytes."""
    at = 0
    while at + 13 <= len(sent):
        size = int.from_bytes(sent[at + 11 : at + 13], "big")
        body = sent[at + 13 : at + 13 + size]
        if sent[at] == 22 and body[0] == 12:
            assert body[12] == 3  # named_curve
            return int.from_bytes(body[13:15], "big")
        at += 13 + size
    raise AssertionError("no ServerKeyExchange")


def test_keys_are_exchanged_on_p256_whatever_the_camera_lists_first():
    """An A000088 lists P-521 before the others, and takes 0.3 s longer over it."""
    ctx = _cert(tagged=False)._create_ssl_context(srtp_profiles=_PROFILES)
    ctx.set_max_proto_version(_DTLS1_2)
    # As the camera orders them.
    curves = b"P-521:P-384:P-256"
    assert SSL._lib.SSL_CTX_set1_curves_list(ctx._context, curves) == 1
    ours, cam, sent = _handshake(ctx)
    assert ours.get_protocol_version_name() == "DTLSv1.2"
    assert _key_exchange_curve(sent) == 0x0017
    assert cam.get_peer_certificate() is not None
