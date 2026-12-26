"""No setter sends text for a number.

The cameras' firmware reads an attribute as cJSON's ``valueint`` whatever its
type, and that is 0 for a string: ``"1"`` for MotionDetection_Enable switched the
detection off, and in 2026-08 string writes set micEnable, MotionDetection_Sen
and SoundLevel to 0 on an A001064 and an A001513.
"""

from __future__ import annotations

import ast
import asyncio
import inspect

import pytest

from aidot_cameras.camera import controls


@pytest.mark.parametrize("enabled, sent", [(True, 1), (False, 0)])
def test_motion_detection_is_sent_as_a_number(make_camera_device_client, enabled, sent):
    cam = make_camera_device_client("A001064")
    writes = []

    async def _set(name, value, **kw):
        writes.append((name, value))
        return True

    cam.async_set_device_attribute = _set
    assert asyncio.run(cam.async_set_motion_detection(enabled)) is True
    assert writes == [("MotionDetection_Enable", sent)]
    assert type(writes[0][1]) is int


def test_no_setter_writes_a_string():
    """Every ``async_set_device_attribute(name, value)`` in the controls."""
    calls = [
        node
        for node in ast.walk(ast.parse(inspect.getsource(controls)))
        if isinstance(node, ast.Call)
        and getattr(node.func, "attr", "") == "async_set_device_attribute"
    ]
    assert len(calls) > 10
    for call in calls:
        texts = [
            n.value
            for n in ast.walk(call.args[1])
            if isinstance(n, ast.Constant) and isinstance(n.value, str)
        ]
        assert not texts, ast.unparse(call)
