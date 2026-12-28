"""The rectangles a camera keeps: privacy zones and detection zones.

Both travel as a list of ``position`` entries, each the four corners of one
rectangle in fractions of the picture, clockwise from the top left::

    {"id": 1, "point1": ["0.10", "0.20"], "point2": ["0.40", "0.20"],
     "point3": ["0.40", "0.60"], "point4": ["0.10", "0.60"]}

That is how the vendor app writes them (its settings page rounds to two
decimals and sends strings), and every model draws a rectangle whatever the
corners say. The form is not a matter of taste: the firmware reads a corner that
is missing or not a string as an address, the A001064 drops a zone whose corners
come in another order, and more than four privacy zones overrun a buffer on the
A000088 and A001513, which read them again at every start.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
import math
from typing import Any, Optional

#: The most zones of one kind: the app's own limit, and see above.
MAX_ZONES = 4


@dataclass(frozen=True)
class Zone:
    """One rectangle of the picture. 0 is the left or top edge, 1 the other."""

    left: float
    top: float
    right: float
    bottom: float

    def __post_init__(self) -> None:
        for name in ("left", "top", "right", "bottom"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ValueError(f"zone {name} is not a number: {value!r}")
            if not math.isfinite(value) or not 0 <= value <= 1:
                raise ValueError(f"zone {name} is outside 0 to 1: {value!r}")
            # What the camera is sent, so that a zone read back equals it.
            object.__setattr__(self, name, round(float(value), 2))
        if self.right <= self.left or self.bottom <= self.top:
            raise ValueError("a zone needs a width and a height of at least 0.01")

    def as_dict(self) -> dict[str, float]:
        return {
            "left": self.left,
            "top": self.top,
            "right": self.right,
            "bottom": self.bottom,
        }


def checked_zones(zones: Iterable[Zone]) -> list[Zone]:
    """The zones as a list, or a ValueError for more than a camera keeps."""
    found = list(zones)
    if len(found) > MAX_ZONES:
        raise ValueError(f"at most {MAX_ZONES} zones, not {len(found)}")
    return found


def positions_from_zones(zones: Iterable[Zone]) -> list[dict[str, Any]]:
    """The ``position`` list of these zones, as the app sends it."""

    def _point(x: float, y: float) -> list[str]:
        return [f"{x:.2f}", f"{y:.2f}"]

    return [
        {
            "id": number,
            "point1": _point(z.left, z.top),
            "point2": _point(z.right, z.top),
            "point3": _point(z.right, z.bottom),
            "point4": _point(z.left, z.bottom),
        }
        for number, z in enumerate(zones, 1)
    ]


def _zone_from_position(position: Any) -> Optional[Zone]:
    """One zone, or None for an entry that is not a rectangle with an area
    (a camera may answer unused places as all zeros)."""
    if not isinstance(position, dict):
        return None
    xs, ys = [], []
    for number in range(1, 5):
        point = position.get(f"point{number}")
        if not isinstance(point, (list, tuple)) or len(point) < 2:
            continue
        try:
            x, y = float(point[0]), float(point[1])
        except (TypeError, ValueError):
            return None
        if not (math.isfinite(x) and math.isfinite(y)):
            return None
        xs.append(min(max(x, 0.0), 1.0))
        ys.append(min(max(y, 0.0), 1.0))
    if len(xs) < 2:
        return None
    try:
        return Zone(min(xs), min(ys), max(xs), max(ys))
    except ValueError:
        return None


def zones_from_positions(positions: Any) -> list[Zone]:
    """The zones in a ``position`` list; empty for a camera without any."""
    if not isinstance(positions, list):
        return []
    return [z for p in positions if (z := _zone_from_position(p)) is not None]


def unread_zones(positions: Any) -> int:
    """How many entries of a ``position`` list are lost when it is read and
    written back: those that are no rectangle, and those over the limit. A
    place that is unused (nothing in it, or all zeros) is none."""

    def _used(position: Any) -> bool:
        if not isinstance(position, dict):
            return bool(position)
        corners = [position.get(f"point{n}") for n in range(1, 5)]
        values = [v for c in corners if isinstance(c, (list, tuple)) for v in c]
        try:
            return any(float(v) for v in values)
        except (TypeError, ValueError):
            return True

    if not isinstance(positions, list):
        return 0
    kept = min(len(zones_from_positions(positions)), MAX_ZONES)
    return max(sum(map(_used, positions)) - kept, 0)


def first_roi(out: Any) -> Optional[dict]:
    """``roi[0]`` of a camera's answer, None when it gave none."""
    roi = out.get("roi") if isinstance(out, dict) else None
    if not isinstance(roi, list) or not roi or not isinstance(roi[0], dict):
        return None
    return roi[0]
