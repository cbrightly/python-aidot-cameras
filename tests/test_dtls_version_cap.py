"""An aidot camera session speaks DTLS 1.0 to 1.2, never 1.3.

cryptography 51 ships wheels built on OpenSSL 4.1, which adds DTLS 1.3 and
offers it by default. The vendored aiortc builds its contexts with
DTLS_METHOD and no upper bound, so two peers that both had it negotiated 1.3
and the session never connected: the five certificate-pinning E2E tests
failed with "ICE connection not established" once CI picked it up. The cameras
speak 1.0 and 1.2 only, so a context built for an aidot certificate is now
capped at 1.2; a certificate nobody tagged keeps aiortc's own settings.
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


def _pump(src, dst) -> None:
    while True:
        try:
            data = src.bio_read(65536)
        except SSL.WantReadError:
            return
        if not data:
            return
        dst.bio_write(data)


def test_two_aidot_peers_negotiate_dtls_1_2():
    """Both ends built the way an aidot session builds them - the shape of the
    E2E fake camera and client - settle on 1.2 whatever the OpenSSL offers."""
    _install_dtls_version_patch()
    ours = SSL.Connection(
        _cert(tagged=True)._create_ssl_context(srtp_profiles=_PROFILES), None
    )
    cam = SSL.Connection(
        _cert(tagged=True)._create_ssl_context(srtp_profiles=_PROFILES), None
    )
    ours.set_accept_state()
    cam.set_connect_state()
    for _ in range(20):
        for conn in (ours, cam):
            try:
                conn.do_handshake()
            except SSL.WantReadError:
                pass
        _pump(cam, ours)
        _pump(ours, cam)
    assert ours.get_protocol_version_name() == "DTLSv1.2"
    assert cam.get_protocol_version_name() == "DTLSv1.2"
