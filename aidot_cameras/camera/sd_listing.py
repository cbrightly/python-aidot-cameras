"""Ask a camera what its own SD card holds.

Stateless by design: this asks a session it is handed and returns what came
back. It never opens a session, never caches and never decides that listing is
worth waking a camera for - those are policy, and policy belongs to the caller
that knows what a session costs. A cloud listing is one ~200 ms request; this
needs a WebRTC session, which is 15-21 s on DTLS and 25-70 s cold on SDES.

Nothing here raises at the caller. A camera with no card, a firmware that
implements a command without answering it, and a channel that died mid-request
are all ordinary, and each of them has to arrive in a media browser as an empty
list rather than as a traceback.
"""

import calendar
import logging
import struct
import time
from datetime import datetime, UTC
from typing import Any, List, NamedTuple, Optional

from .constants import (
    IOTYPE_USER_IPCAM_DELLISTEVENT_REQ,
    IOTYPE_USER_IPCAM_DELLISTEVENT_RESP,
    IOTYPE_USER_IPCAM_SD_THUMBNAIL_REQ,
    IOTYPE_USER_IPCAM_SD_THUMBNAIL_RESP,
)
from .controls import _session_is_live as _control_session_is_live
from .sd_events import (
    HASLISTEVENT_REQ_CMD,
    HASLISTEVENT_RESP_CMD,
    LISTEVENT_REQ_CMD,
    LISTEVENT_RESP_CMD,
    SD_EVENT_ANY,
    SD_EVENT_CONTINUOUS,
    SdRecordingList,
    decode_hour_map,
    decode_list_event_response,
    haslistevent_payload,
    listevent_payload,
)
from .sd_playback import _pack_stimeday, _record_ymdhms

_LOGGER = logging.getLogger(__name__)

#: Long enough for a camera that answers slowly, short enough that two silent
#: requests cannot hold a session for more than a viewer would tolerate.
_SD_LIST_TIMEOUT_S = 8.0

#: How long a listing waits for its first page, and then for each next one.
#: The pages of one burst arrive together, but a burst can be slow to start:
#: a PTZ took 6.3 s to answer for a window three to six days back, and a wait
#: of 3 s between pages cut a 7-day reply off after two of its pages
#: (measured 2026-11-02). The occupancy map keeps the caller's timeout.
_SD_LIST_FIRST_PAGE_TIMEOUT_S = 15.0
_SD_MORE_PAGES_TIMEOUT_S = 10.0

#: 255 records a page, so 64 pages is over 16,000 recordings - far more than a
#: card holds in the 7 days a caller asks about.
_SD_MAX_PAGES = 64

#: The widest window one listing request asks for. An A000088 answers a
#: window of five days or more with page after page of records it never
#: filled in - all-zero dates and stray heap bytes, 7,800 slots for a card
#: holding one recording - and answers four days or less correctly (measured
#: 2026-11-02, windows of 1 to 6 days). The firmware of all three models counts
#: the recordings of the window first, continuous ones included whichever kind
#: was asked for, and from 6120 on fills none in but sends as many slots.
#: Continuous recording makes one a minute, 1440 a day: three days (4320) fit.
_SD_LIST_CHUNK_S = 3 * 86400.0

#: The window a delete is checked in is at least this wide, a width known to
#: be answered correctly, and ends this long after the newest recording deleted.
_SD_CONFIRM_WINDOW_S = 86400.0
_SD_CONFIRM_MARGIN_S = 60.0

#: The count in a delete request is one byte.
_SD_DELETE_MAX = 255

#: However the pages trickle in, a listing gives up collecting them after this
#: long, across all its windows, and reports what it has as incomplete. The
#: occupancy map is asked after it, with its own timeout.
#: Without it each page would restart the gap timer and a slow camera could
#: hold the session for minutes.
_SD_LIST_BUDGET_S = 60.0


class _ListPages:
    """The pages of one listing reply, each decoded once, as it arrives."""

    def __init__(self) -> None:
        self.pages: dict = {}
        self.undecodable = 0
        self._total: Optional[int] = None
        self._seen = 0

    def take(self, replies: List[Any]) -> None:
        """Decode whatever in ``replies`` has not been decoded yet."""
        for reply in replies[self._seen :]:
            self._add(reply)
        self._seen = len(replies)

    def done(self, replies: List[Any]) -> bool:
        """The ``done`` hook: stop collecting once the reply is whole."""
        self.take(replies)
        return self.covered()

    def _add(self, reply: Any) -> None:
        page = decode_list_event_response(
            bytes(reply.payload or b""), command=LISTEVENT_RESP_CMD
        )
        if page is None:
            # The decode is measured from a handful of live replies and a
            # reply with a different shape is entirely possible. It is an
            # empty list with a logged reason, never an exception - but not
            # a COMPLETE empty list: something came back and could not be
            # read, so there may well be recordings behind it.
            self.undecodable += 1
            _LOGGER.debug(
                "SD list reply did not decode (%d bytes)",
                len(bytes(reply.payload or b"")),
            )
            return
        if self._total is None:
            self._total = page.total
        elif page.total != self._total:
            # Every page of one reply declares the same page count. One that
            # does not is a late page of some earlier listing; mixing it in
            # would file another window's records under this one.
            _LOGGER.debug(
                "SD list page declares %d pages, this reply %d: not ours",
                page.total,
                self._total,
            )
            return
        # A page the camera sent twice is one page.
        self.pages.setdefault(page.page_index, page)

    def covered(self) -> bool:
        """The end flag has arrived and no page before it is missing.

        ``total`` is the page count the camera declared. A camera that declares
        none (0) is held to the pages up to its end-flag page instead.
        """
        ends = [i for i, p in self.pages.items() if p.end_flag == 1]
        if not ends:
            return False
        want = range(self._total) if self._total else range(max(ends) + 1)
        return set(self.pages) >= set(want)

    @property
    def records(self) -> list:
        return [e for i in sorted(self.pages) for e in self.pages[i].events]

    @property
    def complete(self) -> bool:
        if self.undecodable:
            return False
        return not self.pages or self.covered()

    @property
    def cut_short(self) -> bool:
        """A page holds fewer records than it says it does."""
        return any(len(p.events) < p.record_count for p in self.pages.values())


class _Listed(NamedTuple):
    """What a listing of one kind of recording gave, over all its windows."""

    #: Oldest first.
    records: list
    complete: bool
    answered: bool
    #: Every window's reply came back to its end, so none of its pages can
    #: still be on the way. ``complete`` is also False for a dropped record.
    finished: bool


def _plausible(record: Any, lo: float, hi: float) -> bool:
    """Is this a record the camera filled in, for the window it was asked for?

    An A000088 pads a reply with slots it never wrote: all-zero dates, and
    stray heap bytes that decode to month 160. A date that cannot exist, or one
    outside the window (a second's slack either side for the camera's
    rounding), is not a recording.
    """
    try:
        when = datetime(*_record_ymdhms(record), tzinfo=UTC).timestamp()
    except (ValueError, OverflowError):
        return False
    return lo - 1 <= when <= hi + 1


def _session_is_live(session: Any) -> bool:
    """Is this session one that could still carry a request? One rule for
    both transports (controls._session_is_live): not stopped, and its peer
    connection, where it has one, neither closed nor failed. An SDES session
    also publishes ``is_alive``. A cheap early-out, never the thing that
    keeps a dead channel from being reported as an empty card: ``answered``
    does that."""
    if session is None or getattr(session, "is_alive", True) is False:
        return False
    return _control_session_is_live(session)


class _CameraSdMixin:
    """The on-device recording query, mixed into CameraMixin."""

    #: Log-line placeholder until the device client constructor sets the id.
    device_id = "?"

    @property
    def has_live_session(self) -> bool:
        """Is a stream session up right now?

        Public because callers legitimately need to WAIT for a session without
        asking it anything. ``start_keepalive`` returns before the handshake it
        schedules has finished, so a caller that wants to ride the session it
        just asked for has no way to know when that session has arrived.
        Probing with a real request is not a substitute: once the session is up,
        the probe IS the request, and a caller that wanted to send one request
        has then sent two.

        Best-effort, in the direction that keeps callers honest: a torn-down
        session reads as live on a transport that does not say otherwise, so a
        listing taken on the strength of this can still fail and every caller
        must still handle that.
        """
        return _session_is_live(getattr(self, "_stream_session", None))

    async def _sd_ask(
        self, session: Any, cmd: int, payload: bytes, response_cmd: int, timeout: float
    ) -> Optional[Any]:
        """One request, with every failure flattened to None."""
        try:
            return await session.async_avio_request(
                cmd, payload, response_cmd=response_cmd, timeout=timeout
            )
        except Exception as exc:
            _LOGGER.debug(
                "SD request %#x failed for %s: %s",
                cmd,
                self.device_id,
                exc,
            )
            return None

    async def _sd_ask_pages(
        self,
        session: Any,
        cmd: int,
        payload: bytes,
        response_cmd: int,
        timeout: float,
        budget: float = _SD_LIST_BUDGET_S,
    ) -> "tuple[_ListPages, bool]":
        """Every reply page to one request, and whether any reply came back.

        A session without ``async_avio_request_all`` (an older or a stand-in
        session) is asked the single-reply way, which is the first page only.

        Not safe to run two at once on one session: replies carry no id this
        layer can match on SDES, so concurrent listings could take each other's
        pages. Callers serialise listings per camera.
        """
        pages = _ListPages()
        ask_all = getattr(session, "async_avio_request_all", None)
        if ask_all is None:
            reply = await self._sd_ask(session, cmd, payload, response_cmd, timeout)
            replies = [] if reply is None else [reply]
        else:
            try:
                replies = list(
                    await ask_all(
                        cmd,
                        payload,
                        response_cmd=response_cmd,
                        timeout=timeout,
                        more_timeout=_SD_MORE_PAGES_TIMEOUT_S,
                        max_replies=_SD_MAX_PAGES,
                        budget=budget,
                        done=pages.done,
                    )
                )
            except Exception as exc:
                _LOGGER.debug(
                    "SD request %#x failed for %s: %s",
                    cmd,
                    self.device_id,
                    exc,
                )
                replies = []
        pages.take(replies)
        return pages, bool(replies)

    async def _sd_list_chunks(
        self,
        session: Any,
        start_ts: float,
        end_ts: float,
        channel: int,
        first_page_timeout: float,
        *,
        event: int = SD_EVENT_ANY,
        give_up: float,
    ) -> _Listed:
        """List ``start_ts``..``end_ts`` in chunks no wider than the camera handles.

        ``event`` is the kind of recording asked for, ``give_up`` the monotonic
        time after which no further chunk is asked. Chunks are asked newest
        first and the listing stops at the first chunk that did not come back
        whole: a camera that goes quiet part way still gives the recordings a
        user most wants, a dead channel costs one timeout rather than one per
        chunk, and a page still on its way for a chunk given up on cannot be
        read as the next chunk's answer - replies carry nothing this layer can
        match a request on.
        """
        chunks = []
        hi = end_ts
        while hi > start_ts:
            lo = max(start_ts, hi - _SD_LIST_CHUNK_S)
            chunks.append((lo, hi))
            hi = lo
        if not chunks:
            # An empty or inverted window is still asked, once: answering
            # "complete" for a listing never sent would read as an empty card.
            chunks.append((start_ts, end_ts))
        by_chunk = []
        complete = True
        answered = False
        finished = True
        for lo, hi in chunks:
            left = give_up - time.monotonic()
            if left <= 0:
                complete = finished = False
                break
            pages, chunk_answered = await self._sd_ask_pages(
                session,
                LISTEVENT_REQ_CMD,
                listevent_payload(lo, hi, channel=channel, event=event),
                LISTEVENT_RESP_CMD,
                min(first_page_timeout, left),
                budget=left,
            )
            if not chunk_answered:
                complete = finished = False
                break
            answered = True
            records = pages.records
            kept = [r for r in records if _plausible(r, lo, hi)]
            by_chunk.append(kept)
            if len(kept) != len(records):
                complete = False
                _LOGGER.debug(
                    "SD list for %s: %d of %d records unfilled or outside the window",
                    self.device_id,
                    len(records) - len(kept),
                    len(records),
                )
            if not pages.complete:
                complete = finished = False
                break
        out: list = []
        # Newest chunk was asked first; hand them back oldest first. Two
        # neighbouring chunks share an edge second, so a record on it can come
        # back in both - and only there is a repeat not a record of its own.
        previous: set = set()
        for records in reversed(by_chunk):
            out.extend(r for r in records if r not in previous)
            previous = set(records)
        return _Listed(out, complete, answered, finished)

    async def _sd_still_on_card(
        self, session: Any, records: "list"
    ) -> "Optional[bool]":
        """Is any of ``records`` in the camera's own list? None: could not tell.

        Both kinds of recording are asked for, whatever a record says it is: a
        clip looked for in the wrong list is missing from it, and that must not
        read as deleted. For the same reason only a reply that came back whole,
        with every record filled in, counts as a list without them.
        """
        wanted = {_record_epoch_s(r) for r in records}
        left = sorted(wanted)
        give_up = time.monotonic() + _SD_LIST_BUDGET_S
        while left:
            hi = left[-1] + _SD_CONFIRM_MARGIN_S
            floor = hi - _SD_LIST_CHUNK_S + _SD_CONFIRM_MARGIN_S
            here = [t for t in left if t >= floor]
            left = [t for t in left if t < floor]
            lo = min(here[0] - _SD_CONFIRM_MARGIN_S, hi - _SD_CONFIRM_WINDOW_S)
            for event in (SD_EVENT_ANY, SD_EVENT_CONTINUOUS):
                budget = give_up - time.monotonic()
                if budget <= 0:
                    return None
                pages, answered = await self._sd_ask_pages(
                    session,
                    LISTEVENT_REQ_CMD,
                    listevent_payload(lo, hi, event=event),
                    LISTEVENT_RESP_CMD,
                    min(_SD_LIST_FIRST_PAGE_TIMEOUT_S, budget),
                    budget=budget,
                )
                kept = [r for r in pages.records if _plausible(r, lo, hi)]
                if any(_record_epoch_s(r) in wanted for r in kept):
                    return True
                if (
                    not answered
                    or not pages.complete
                    or pages.cut_short
                    or len(kept) != len(pages.records)
                ):
                    return None
        return False

    async def async_get_sd_recordings(
        self,
        *,
        session: Any = None,
        days: int = 7,
        channel: int = 0,
        timeout: Optional[float] = None,
        continuous: bool = False,
        continuous_days: Optional[float] = None,
    ) -> Optional[SdRecordingList]:
        """What the card holds over the last ``days``, or None if we could not ask.

        **Three outcomes, not two, and a caller has to be able to tell them
        apart.** A browser that collapses any two of them shows a user the same
        empty folder for opposite reasons, which is the failure this whole
        subsystem was built to stop:

          * ``None`` - there was no session to ask through. Nothing was sent.
          * ``answered=False`` - the requests went out and the camera said
            nothing at all. This is what a model that does not implement the
            commands looks like, and also what a channel that has just died
            looks like; it is NOT a statement about the card.
          * ``answered=True`` - the camera replied. Only now does an empty
            ``records`` mean the card holds nothing in this window.

        Only recordings of events, unless ``continuous`` is True: then those a
        camera makes round the clock too, each with its ``continuous`` field
        True, in one list by start time. That is about 1440 a day, so ask for
        few days: ``continuous_days`` asks for them over a shorter span than the
        events. The camera has no request for both kinds, so the second list
        is asked after the whole of the first, on the same session and within
        the same time limit. It is not asked when the first did not come back
        whole. If it does not either, the events are returned with
        ``complete=False``. A start time in both lists is one recording, the
        event: the camera finds a recording by its start time alone. The
        occupancy map is of events whichever is asked for. Read in firmware;
        not yet tried on a camera that records round the clock.

        The list is asked in windows of at most three days, newest first: an
        A000088 answers a window of five days or more with records it never
        filled in. One request for the occupancy map. Each list reply is paged,
        255 records a page, oldest first, and the camera sends every page
        unprompted: there is no continuation request and none is needed. All of
        them are collected (measured 2026-11-01: a PTZ's 7-day window was four
        pages, 824 records, and reading only the first stopped six days short
        of today). A record whose date cannot exist or falls outside the window
        it was asked for is one the camera did not fill in, and is dropped. The
        listing stops at the first window that did not come back whole, and
        ``complete=False`` then, and when a record was dropped.
        """
        session = (
            session if session is not None else getattr(self, "_stream_session", None)
        )
        # No session is "could not ask", and so is a session already known to
        # be torn down: there is no point spending two timeouts on one. Shared
        # with `has_live_session` so a caller waiting for a session to exist and
        # this call deciding it has one cannot come to different answers.
        if not _session_is_live(session):
            return None

        end_ts = time.time()
        start_ts = end_ts - days * 86400

        # A caller's own timeout is used as given. Without one, a list page
        # gets the longer wait a slow card scan needs and the map the usual one.
        map_timeout = _SD_LIST_TIMEOUT_S if timeout is None else timeout
        page_timeout = _SD_LIST_FIRST_PAGE_TIMEOUT_S if timeout is None else timeout
        give_up = time.monotonic() + _SD_LIST_BUDGET_S
        listed = await self._sd_list_chunks(
            session, start_ts, end_ts, channel, page_timeout, give_up=give_up
        )
        records, complete = listed.records, listed.complete
        # Replies carry nothing to tell one list from the other, so the second
        # is asked only when no page of the first can still be on its way.
        continuous_answered = False
        if continuous and listed.finished:
            more = await self._sd_list_chunks(
                session,
                end_ts - min(days, continuous_days or days) * 86400,
                end_ts,
                channel,
                page_timeout,
                event=SD_EVENT_CONTINUOUS,
                give_up=give_up,
            )
            starts = {_record_ymdhms(r) for r in records}
            # The byte decoded as the channel holds the selector here.
            records = records + [
                r._replace(channel=channel, continuous=True)
                for r in more.records
                if _record_ymdhms(r) not in starts
            ]
            records.sort(key=_record_ymdhms)
            complete = complete and more.complete
            continuous_answered = more.answered

        hours = None
        map_reply = await self._sd_ask(
            session,
            HASLISTEVENT_REQ_CMD,
            haslistevent_payload(start_ts, end_ts, channel=channel),
            HASLISTEVENT_RESP_CMD,
            map_timeout,
        )
        if map_reply is not None:
            hours = decode_hour_map(
                bytes(map_reply.payload or b""), command=HASLISTEVENT_RESP_CMD
            )

        return SdRecordingList(
            records=records,
            hours=hours,
            # Either reply is enough to prove the camera is listening. Both
            # silent is the case that must never read as an empty card.
            answered=listed.answered or map_reply is not None,
            complete=complete,
            start_ts=start_ts,
            end_ts=end_ts,
            continuous_answered=continuous_answered,
        )


# --------------------------------------------------------------------------- #
# Thumbnails and deletion of card recordings
# --------------------------------------------------------------------------- #

#: The thumbnail request names recordings by their start as epoch
#: seconds (the app's Long per recording); the reply carries the request
#: channel, the time back, and the picture.
_THUMB_HEADER = struct.Struct("<Iq")


def _record_epoch_s(record: Any) -> int:
    """A record's UTC start as epoch SECONDS.

    The camera matches a thumbnail request against a recording by this value,
    and the app sends epoch seconds (it divides the record's millisecond time
    by 1000 - KVSWebRTCChannel.getThumbnais / SDEventsPresenter). Sending
    milliseconds matches nothing and the camera returns no picture; this cost
    the feature its first ship (2.41.0).  Measured live 2026-11-13: seconds
    returns the JPEGs, milliseconds returns empty replies.
    """
    return calendar.timegm((*_record_ymdhms(record), 0, 0, 0))


def _record_stime(record: Any) -> bytes:
    """A record's start as the TUTK STimeDay the delete request carries."""
    return _pack_stimeday(*_record_ymdhms(record))


def sd_thumbnail_request(records: "list", channel: int) -> bytes:
    """The 0x4b9 payload: request channel (u32 LE) then each recording's start
    as epoch SECONDS (i64 LE), as the app's getThumbnais builds it."""
    out = struct.pack("<I", channel)
    for r in records:
        out += struct.pack("<q", _record_epoch_s(r))
    return out


#: The most recordings one 0x4b9 request may name. To more the camera answers
#: nothing at all ("Thumnail req count too many", A001064 V3.05.25; the
#: A000088 has the same text).
_SD_THUMBNAIL_MAX = 20

#: JPEG start and end markers, and how far from the end of a thumbnail the end
#: marker may sit and still be taken as the picture's own. The camera appends
#: 4 bytes after the picture (measured); the window is a little wider than
#: that and far too small to reach an end marker inside the picture.
_JPEG_SOI = b"\xff\xd8"
_JPEG_EOI = b"\xff\xd9"
_JPEG_TAIL_WINDOW = 16


def _trim_jpeg_tail(picture: bytes) -> bytes:
    """``picture`` ending exactly at its JPEG end marker.

    The cut is at the FIRST end marker that lies within ``_JPEG_TAIL_WINDOW``
    bytes of the end. Only the tail is searched: a preview embedded in the
    picture (EXIF/JFIF) carries its own end marker earlier in the data, and
    that one is not the picture's. Within the tail the first one is taken,
    not the last, because the bytes the camera appends are arbitrary and can
    themselves read ff d9; picture data cannot (an ff inside it is stuffed).
    Anything else comes back untouched: bytes that are not a JPEG, a picture
    that already ends at its end marker, or one with no end marker within the
    window.
    """
    if not picture.startswith(_JPEG_SOI):
        return picture
    # The earliest place an end marker can start and still leave no more than
    # the window after it; never inside the start marker.
    start = max(len(_JPEG_SOI), len(picture) - _JPEG_TAIL_WINDOW - len(_JPEG_EOI))
    end = picture.find(_JPEG_EOI, start)
    if end < 0:
        return picture
    return picture[: end + len(_JPEG_EOI)]


def parse_sd_thumbnail(payload: bytes) -> "Optional[tuple[int, int, bytes]]":
    """A 0x4ba reply as (request channel, start epoch seconds, picture bytes), or
    None when it is too short to be one. Read as the app reads it: 4 bytes,
    8 bytes, then everything else is the picture - less the few bytes the
    camera appends after the JPEG end marker (see ``_trim_jpeg_tail``)."""
    if len(payload) < _THUMB_HEADER.size:
        return None
    channel, when = _THUMB_HEADER.unpack_from(payload, 0)
    return channel, when, _trim_jpeg_tail(bytes(payload[_THUMB_HEADER.size :]))


def sd_delete_request(
    records: "list", *, delete_type: int = 0, event_type: int = 0
) -> bytes:
    """The 0x4b7 payload, as the app's deleteRecord builds it: u32 channel 0,
    u32 count, u8 0, u8 1, u8 count, u8 delete type, i16 event type, then per
    recording its STimeDay (8 bytes) and its index (i16). The app sends delete
    type 0 and the list page's event type."""
    n = len(records)
    out = struct.pack("<IIBBBBh", 0, n, 0, 1, n & 0xFF, delete_type & 0xFF, event_type)
    for i, r in enumerate(records):
        out += _record_stime(r) + struct.pack("<h", i)
    return out


class _CameraSdExtrasMixin:
    """Thumbnails and deletion for card recordings; mixed into CameraMixin."""

    #: Log-line placeholder until the device client constructor sets the id.
    device_id = "?"

    #: From _CameraSdMixin, which CameraMixin has beside this one.
    _sd_still_on_card: Any

    async def async_get_sd_thumbnails(
        self,
        records: "list",
        *,
        session: Any = None,
        timeout: float = 8.0,
        more_timeout: float = 3.0,
    ) -> "dict[Any, bytes]":
        """Pictures for ``records`` (SdEvent), keyed by record, from the camera
        over a live session.

        The app asks for these from its live screen, which already holds the
        session; a caller here does the same, passing the session or relying
        on the one the serve loop holds. Each reply carries one picture and
        the recording's start it belongs to; a recording the camera has no
        picture for simply gets no reply. Returns what came back, possibly
        nothing: an empty dict means no pictures, not a failure.

        One request goes out for each 20 records, the most a camera takes, one
        after the other in the order given. A request that draws no reply at
        all is the last, and what came before it is returned. ``timeout`` and
        ``more_timeout`` are for each request.
        """
        if session is None:
            session = getattr(self, "_stream_session", None)
        if not records or not _session_is_live(session):
            return {}
        by_s = {_record_epoch_s(r): r for r in records}
        out: "dict[Any, bytes]" = {}
        for i in range(0, len(records), _SD_THUMBNAIL_MAX):
            batch = records[i : i + _SD_THUMBNAIL_MAX]
            channel = (getattr(self, "_sd_thumb_channel", 0) % 1000) + 1
            self._sd_thumb_channel = channel
            try:
                replies = await session.async_avio_request_all(
                    IOTYPE_USER_IPCAM_SD_THUMBNAIL_REQ,
                    sd_thumbnail_request(batch, channel),
                    response_cmd=IOTYPE_USER_IPCAM_SD_THUMBNAIL_RESP,
                    timeout=timeout,
                    more_timeout=more_timeout,
                    max_replies=len(batch),
                )
            except Exception as exc:
                _LOGGER.debug("SD thumbnails failed for %s: %s", self.device_id, exc)
                break
            if not replies:
                break
            for reply in replies:
                parsed = parse_sd_thumbnail(reply.payload)
                if parsed is None:
                    continue
                _ch, when, picture = parsed
                record = by_s.get(when)
                if record is not None and picture:
                    out[record] = picture
        return out

    async def async_delete_sd_recordings(
        self,
        records: "list",
        *,
        session: Any = None,
        timeout: float = 8.0,
    ) -> "Optional[bool]":
        """Delete ``records`` from the card, then list it again to see.

        True when they are gone from the camera's own list. False when at least
        one is still in it, or the camera refused. None when that is not known:
        no live session, no answer to the delete, or no whole listing after it.
        They may be deleted all the same, so list again before telling anyone.

        The camera's answer is not evidence: the firmware of all three models
        sends the same zeros whether or not it deleted anything. ``timeout`` is
        for that answer (one request for each 255 records); the listing has the
        waits of ``async_get_sd_recordings``, so callers must not run the two at
        once on one camera. Destructive; callers should ask the user first.
        """
        if session is None:
            session = getattr(self, "_stream_session", None)
        if not records or not _session_is_live(session):
            return None
        event_type = int(getattr(records[0], "event", 0)) if len(records) == 1 else 0
        for i in range(0, len(records), _SD_DELETE_MAX):
            try:
                reply = await session.async_avio_request(
                    IOTYPE_USER_IPCAM_DELLISTEVENT_REQ,
                    sd_delete_request(
                        records[i : i + _SD_DELETE_MAX], event_type=event_type
                    ),
                    response_cmd=IOTYPE_USER_IPCAM_DELLISTEVENT_RESP,
                    timeout=timeout,
                )
            except Exception as exc:
                _LOGGER.debug("SD delete failed for %s: %s", self.device_id, exc)
                return None
            if reply is None:
                return None
            if not reply.payload or reply.payload[0] != 0:
                _LOGGER.info(
                    "camera %s: delete of %d card recording(s) refused (%r)",
                    self.device_id,
                    len(records),
                    bytes(reply.payload[:4]),
                )
                return False
        still_there = await self._sd_still_on_card(session, records)
        _LOGGER.info(
            "camera %s: delete of %d card recording(s) %s",
            self.device_id,
            len(records),
            {
                None: "sent; the card could not be listed to confirm it",
                True: "failed: still on the card",
                False: "done",
            }[still_there],
        )
        return None if still_there is None else not still_there
