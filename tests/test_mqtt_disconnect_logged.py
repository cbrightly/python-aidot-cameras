"""An established MQTT connection that is lost is logged, and a run of losses
is named for what it probably is.

The broker allows one connection per client id. Two clients on one login drop
each other, reconnect a second later and do it again, and until now nothing in
the log said so: streams and commands just failed now and then.
"""

import logging
import os
import sys
import types

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import aidot_cameras.camera.protocol as proto
from aidot_cameras.camera.protocol import _PersistentMqtt, _disconnect_reason

_URL, _USER, _PWD, _CID = "wss://broker.example:8443/mqtt", "user-1", "pw-1", "cid-1"


class _Reason:
    """paho 2.x's ReasonCode, as far as it is read."""

    def __init__(self, value, name):
        self.value, self._name = value, name

    def __str__(self):
        return self._name


_LOST = (object(), _Reason(128, "Unspecified error"), None)  # flags, reason, props


class _Client:
    def loop_stop(self):
        pass

    def disconnect(self):
        pass


@pytest.fixture
def clock(monkeypatch):
    now = types.SimpleNamespace(t=1000.0)
    monkeypatch.setattr(
        proto, "time", types.SimpleNamespace(monotonic=lambda: now.t), raising=True
    )
    return now


@pytest.fixture
def pm(caplog):
    caplog.set_level(logging.DEBUG, logger=proto._LOGGER.name)
    pm = _PersistentMqtt(_URL, _USER, _PWD, _CID)
    pm._client = _Client()
    return pm


def _drop(pm, args=_LOST):
    pm._on_connect(pm._client, None, {}, 0)
    pm._on_disconnect(pm._client, None, *args)


def _at(caplog, level):
    return [r.getMessage() for r in caplog.records if r.levelno == level]


def test_a_lost_connection_is_one_info_line_with_its_reason(pm, clock, caplog):
    _drop(pm)
    (line,) = _at(caplog, logging.INFO)
    assert "connection lost, rc=128 (Unspecified error)" in line
    assert not _at(caplog, logging.WARNING)
    assert not pm._connected.is_set()


@pytest.mark.parametrize(
    "args, text",
    [
        (_LOST, "rc=128 (Unspecified error)"),
        ((7,), "rc=7"),  # paho 1.x passes the code alone
        ((), "rc=unknown"),
        ((object(), None, None), "rc=unknown"),
    ],
)
def test_the_reason_reads_from_either_paho(args, text):
    assert _disconnect_reason(args) == text


def test_the_reason_reads_from_the_installed_paho():
    client = pytest.importorskip("paho.mqtt.client")
    convert = getattr(client, "convert_disconnect_error_code_to_reason_code", None)
    if convert is None:
        pytest.skip("paho 1.x has no reason codes for a disconnect")
    reason = convert(client.MQTT_ERR_CONN_LOST)
    assert _disconnect_reason((object(), reason, None)) == "rc=128 (Unspecified error)"


def test_our_own_close_says_nothing(pm, clock, caplog):
    client = pm._client
    pm._on_connect(client, None, {}, 0)
    # paho runs the callback inside disconnect().
    client.disconnect = lambda: pm._on_disconnect(client, None, *_LOST)
    pm.close()
    assert not _at(caplog, logging.INFO) and not _at(caplog, logging.WARNING)


def test_a_connection_that_never_stood_is_not_a_loss(pm, clock, caplog):
    """The broker closes a connection it refused; the refusal has its own line."""
    pm._on_connect(pm._client, None, {}, 3)
    pm._on_disconnect(pm._client, None, *_LOST)
    assert not _at(caplog, logging.INFO)
    assert len(_at(caplog, logging.WARNING)) == 1  # the refusal's


def test_a_run_of_losses_warns_once(pm, clock, caplog):
    for _ in range(20):
        _drop(pm)
        clock.t += 1.0
    assert len(_at(caplog, logging.INFO)) == 20
    (line,) = _at(caplog, logging.WARNING)
    assert "3 times in 2 s" in line
    assert "Another client is probably signed in with the same credentials" in line


def test_losses_far_apart_do_not_warn(pm, clock, caplog):
    for _ in range(10):
        _drop(pm)
        clock.t += pm._DROP_WINDOW_S / 2 + 1
    assert not _at(caplog, logging.WARNING)


def test_a_server_that_ends_every_connection_after_a_minute_does_not_warn(
    pm, clock, caplog
):
    for _ in range(30):
        _drop(pm)
        clock.t += 60.0
    assert not _at(caplog, logging.WARNING)


@pytest.mark.parametrize("quiet, warnings", [(300.0, 1), (601.0, 2)])
def test_a_new_run_warns_again_only_after_a_long_quiet(
    pm, clock, caplog, quiet, warnings
):
    for _ in range(2):
        for _ in range(5):
            _drop(pm)
            clock.t += 1.0
        clock.t += quiet
    assert len(_at(caplog, logging.WARNING)) == warnings


def test_the_lines_carry_no_account_data(pm, clock, caplog):
    for _ in range(4):
        _drop(pm)
    for secret in (_USER, _PWD, _CID, "broker.example"):
        assert secret not in caplog.text
