# Camera support

This library adds live streaming, snapshots, cloud recordings, listing and
playing the recordings on a camera's own SD card, real-time-ish motion events,
and two-way (push-to-talk) audio for AiDot/Leedarson cameras, on top of the
upstream lights-only library.

## Supported cameras

The transport is auto-selected per camera from its model id (`LK.IPC.*`).
This is the one table for both projects; the two READMEs link here.

| Model (`LK.IPC.*`) | Type | Transport | Power | Tested | Notes |
| --- | --- | --- | --- | --- | --- |
| A000088 | M3 Pro (incl. A000088-1) | DTLS-SRTP | Wired/mains | **Live, daily** (three units on the reference account; every release is validated against them) | Advertises two consecutive ICE ports; the high-port nomination fix applies. Keeps a fixed 3.0 s keyframe interval and never sends a keyframe on request: each keyframe request (PLI) makes it replay everything since its last keyframe, which the library drops as re-sent video. So by default the library sends none after the session starts and relies on NACK, which it does answer. |
| A001513 | "L2" battery cam | SDES-SRTP | Battery | **Live, daily** (one unit; validated end-to-end, including wake and release) | AVIO keepalive + cloud keep-alive renew; woken on demand. Must **not** get the `liveStreamParam` pre-connect (see below). Keeps a fixed 3.0-3.3 s keyframe interval and opens on a keyframe; a keyframe request (PLI) brings none sooner and often makes it replay everything since its last keyframe, which the library drops as re-sent video. So by default a live session sends none (1.5.9) and relies on NACK. SD playback keeps its requests. Opens with everything since that keyframe in one burst (1 to 4 s of video, sequence number 0 on); see "The opening burst of an SDES camera" below. |
| A001064 | PTZ | SDES-SRTP | Wired/mains | **Live, daily** (one unit) | Role-reversal handshake; excluded from SDES fast-liveplay for correctness. A normal live view is 1280x720 H.264, a recording 2560x1440 H.265; see "Full-resolution live view" below. Keeps a fixed 1.0 s keyframe interval and opens on a keyframe; it answers every keyframe request (PLI) with a replay of everything since its last keyframe, never a sooner one, so a live session sends none by default (1.5.9, as for the A001513). |
| A001108, A001360 | battery cams | SDES-SRTP | Battery | Recognised only (cloud profile; no unit on the reference account) | Same battery handling as A001513. |
| other `LK.IPC.*` | - | SDES-SRTP | - | Untested | Falls through to the generic SDES path. Reports welcome. |

Model ids are matched by **substring**, so a firmware/hardware revision suffix
(`LK.IPC.A001513-1`, the way `A000088-1` exists on the DTLS side) resolves to the
same handling as the base model rather than falling through to the generic path.

In code, what the library does differently per model is one table:
`MODEL_PROFILES` in `aidot_cameras/camera/model_profiles.py`, one `ModelProfile`
per family above plus the generic fallback, matched to an id by
`resolve_model_profile`. A new per-model rule is a field there, not a check at
the place that needs it.

Battery models sleep between events and are woken on demand; mains-powered models
also expose the LAN-direct control path.

### Battery detection (why it matters)

`is_battery_camera` gates *every* battery protection at once: the SDES TURN relay
pre-allocation is force-kept (a camera woken through the cloud has no LAN host
candidate, so the relay is its only return path), the cloud `setKeepAliveTime` is
renewed mid-view, the HTTP wake fires before signaling, and the camera is told
`powerType=2`.

It is therefore resolved from the camera's **own cloud data first** - a numeric
`Battery_remaining` (the same signal `lan_control.is_mains_powered` inverts), or
`batteryMode == 2` - and only then from the model list above. A
battery camera that isn't recognized as one loses all of those protections
simultaneously, and the resulting failure is asymmetric by consumer: a standalone
run leaves the LAN-direct options at their relay-keeping defaults and streams
fine, while Home Assistant - where those options are actually set - gets a session
that negotiates and never delivers a frame. Evidence can only *add* a camera to
the battery set; absence of evidence falls through to the list, so a wired camera
never loses its LAN-direct optimizations.

### The `liveStreamParam` pre-connect is disabled

The official app's `KVSPreConnectStrategy.fetchKvsParams` POSTs to
`/api/ipc/liveStream/liveStreamParam` before signaling. It was added here to cure
a `-50019` `livePlayResp` from battery cameras - but `-50019` is what every awake
SDES camera answers to a request ahead of the offer (see below), and the call's real
effect is to provision the camera's session toward **AWS KVS**, which is not the
transport this library uses. The camera then sends its media to KVS: the session
negotiates, the SDES bridge binds, and no video RTP ever arrives. Validated live
on an A001513 - with the call it serves nothing, without it h264 1280x960 + PCMA.

Because the call was only ever made for battery cameras, the set of cameras it can
affect is exactly the set it breaks. So it is not a tunable: the decision lives in
`_resolve_live_stream_param` and is always "no".
`start_keepalive(live_stream_param=...)` is accepted and ignored (one warning if
set) so an existing caller doesn't break. Re-enabling needs a code change plus
fresh on-hardware evidence that some camera actually requires it.

## Streaming

Cameras use WebRTC over the AiDot/Leedarson MQTT signaling channel (an
AWS-KVS-derived flow), not a local API. Two media-key paths exist and are
auto-selected per camera:

- **DTLS-SRTP** - A000088 models (e.g. M3 Pro, A000088-1).
- **SDES-SRTP** - other models (keys carried in the SDP).

Opening a stream is shown in the README's quick start.
`scripts/smoke_stream.py` exercises the full path against a real camera
(`python scripts/smoke_stream.py --list`, then `--name "<name>" --hold 15`; it
exits non-zero if no media arrives). It is in the git repo, not the wheel, so it
needs a clone rather than a pip install. See its `--help`.

### The broker URL, and what its failures log

Every open first needs the MQTT broker URL: `getServerUrlConfig` on the smart
home API, or with `AIDOT_MQTT_CONFIG2` the broker that `mqttConfig2` named
(both are asked; `getServerUrlConfig` is still wanted for its `ip`, the srflx
candidate of an SDES offer). The URL is cached for the client's life, so a
failure here costs only that one call; its caller retries on its own pacing.
When `getServerUrlConfig` fails and the mqttConfig2 broker stands in, the `ip`
is still owed: a later call starts a background lookup of `getServerUrlConfig`,
at most once a minute and one at a time, until it names one. The call does not
wait for it, so the open that starts it may go without the srflx candidate; a
later open has it. Those lookups log at DEBUG only, and closing the client
cancels one in flight. What the log says (logger `aidot_cameras.camera.client`):

- `_async_get_mqtt_url failed: ClientConnectorDNSError(...) (transient,
  failure N, failing for S s)` - a WARNING for a DNS, connect or timeout
  failure, as on a box whose DNS blips for a few seconds. It becomes an ERROR
  only once the run is an outage: at least 3 failures in a row over at least
  60 s. Failures further apart than half again the slowest open retry (the
  serve pacer's 600 s cap, or `AIDOT_OFFLINE_PROBE_S` if longer) are separate
  runs; a success ends a run.
- `_async_get_mqtt_url failed: <exception>` - an ERROR at once for anything
  else (a reply that is not JSON, an unexpected shape, or a lookup cancelled
  on its own, logged as `_LookupCancelled(...)`). A cancellation of the
  calling task itself still propagates.
- `getServerUrlConfig failed: <exception>; using the mqttConfig2 broker` - the
  call succeeded on the other broker: a WARNING for a transient failure, an
  ERROR for an unexpected one.
- `... (and the mqttConfig2 broker was refused)` - an ERROR: the broker it
  named is not TLS and `AIDOT_ALLOW_PLAINTEXT_MQTT` is not set.

### Signaling handshake (MQTT)

Before any media flows the library exchanges JSON messages with the camera over
MQTT. The non-obvious wire facts (learned the hard way - keep them here so they
don't have to be re-discovered):

- **`peer_id` format:** `{32-hex session}_{6-hex rand}_{liveType}_{streamId}_{version}`,
  where the trailing `version` is `1` for SDES and `2` for DTLS. The camera
  **echoes our exact `peer_id` back** in its responses.
- **`livePlayResp` is matched on `peerid`, not `devId`.** The response payload
  carries **no `devId`** - it echoes back our `peerid`. Matching on `devId` (an
  earlier bug) means the match never fires and the wait runs to its full timeout
  every time. Match on the echoed `peerid` (with a `devId` fallback).
- **An answer that names another peer id is refused.** Another client on the
  same account gets its answers on the same topic, with the same `devId` and
  `dstAddr`, so the peer id is all that tells them apart. A `webrtcResp` (a
  refusal such as `-50002` included), `iceCandidateReq` or `livePlayResp` from
  this camera whose `peerid` differs from the open's in its first two fields is
  dropped, and the open logs `IGNORED - camera ... answered another peer id`
  once at INFO. Upper and lower case and the three trailing digits do not
  count. An answer with no `peerid`, or one not in that form, is matched on
  `devId` and `dstAddr` as before. From 1.7.0; tested against the fake camera
  only. In two days of one installation's log (189 opens on the three models)
  no `webrtcResp` was taken with a peer id other than the open's own.
- **Reject codes:** `livePlay=0` is an unambiguous refusal - fast-fail on it.
  Go on after any other non-OK `code`, most importantly `-50019`. It means "no
  session under that peer id", and not, as this file used to say, that the camera
  is still waking. The library sends `livePlayReq` ahead of the offer, as the app
  does, so an SDES camera answers it with `-50019` on every open. It proves the
  camera awake and listening; no `livePlayResp` at all is the sign of one asleep.
  An A000088 sends nothing in this case. A camera
  already at its viewer limit returns a terminal ack (`-50002` / `-50015`) -
  see the busy handling below.
- **A001064 PTZ keeps the livePlay waits:** it must be armed before our
  `webrtcReq` is sent. The `sdes_fast_liveplay` optimisation sends `webrtcReq`
  ~4.5 s earlier and dropped this model's media in a live A/B, so A001064 is
  excluded from that flag (`ModelProfile.sdes_fast_liveplay`). It was once thought to
  echo our offer back and need a `webrtcResp` from us; that was never seen in
  the field, the official app sends none, and the library no longer does.

The `livePlayResp` wait returns as soon as the response arrives; its timeout is
only paid when the camera never answers. `sdes_fast_liveplay` skips this wait and
goes straight to webrtcReq/ICE - **on by default**, matching the official app
(which never waits for `livePlayResp`). A001064 is always excluded.
`sdes_fast_liveplay=False` to `start_keepalive` turns it off for one camera.

### Battery cameras and the first open

A battery camera (A001513 and friends) is asleep between views, so the first
open has to wake it. Three things follow from that, and all three are app
parity rather than invention - the official client's live view fires its
keep-alive on mount, sends the wake, and shows a sleeping placeholder instead of
opening a session until the device reports itself awake.

- **Offer immediately; do not wait for the camera.** The app's live view waits
  for the device to report itself awake before opening a session. A gate that
  did the same was built and measured, and removed (1.0.0rc44), because the
  measurement showed the live-play signalling is itself what wakes the
  camera. At a 20 s budget, on a camera settled for ten minutes, the gate ran
  its whole budget with the camera silent, the offer went out at +20.9 s, the
  camera's own `wakeupStatus` arrived at +23.6 s (after the offer) and first
  media at +27.0 s - against 5.4-10.0 s on the same camera with no gate.
- **The keep-alive is re-asserted when the camera turns up.** `setKeepAliveTime`
  at open time reaches a sleeping camera not at all, and the renew loop runs on
  a cadence measured from the open rather than from the camera's wake. A camera
  that woke for us and got no session went back to sleep about 29 s later with
  the handshake still running.
- **A stalled attempt is abandoned to the retry.**
  `AIDOT_BATTERY_STALE_OFFER_GRACE_S` (15 s, `0` disables) ends the first-media
  wait early when the camera turned up mid-wait and still sent nothing, rather
  than holding the full 75 s. `AIDOT_SDES_NO_MEDIA_GRACE_S` (20 s) is the
  other timer: no media 20 s after the camera's answer ends the attempt,
  whatever the shape - the camera never sent a STUN probe, nothing answered the
  candidate we nominated, or LIVING went out and neither an ack nor media
  followed. It is timed from the answer, never the open, so a camera still
  waking is not clipped, and the stall WARNING names the shape.
  `AIDOT_SDES_NO_PROBE_GRACE_S` (off by default) is an opt-in faster abandon
  for just the `no-probe` shape, for a weak-link camera that stalls that way
  often; it acts only when set below the no-media grace. See
  [`ENVIRONMENT.md`](ENVIRONMENT.md) for the exact conditions.

None of this wakes a camera that nobody is watching. Snapshots for a dashboard
card come from a cached cloud thumbnail, and the periodic attribute fetch skips
battery cameras outright. The Home Assistant integration never pre-warms a
battery camera, at startup or on motion; its "Pre-connect on motion" option
applies to mains cameras only and is off by default.

The **DTLS** path waits for neither the `livePlayReq` echo nor `livePlayResp`,
about 2.5 s off a cold LAN open, and keeps the full ICE/TURN/DTLS handshake, so
remote/relay viewing is unaffected (unlike `fast_connect`, which also strips
TURN). A refusal that arrives in time still ends the open. Separately, the HTTP ICE
config is cached until just before its server-provided `ttl` (capped 1 h), saving
the ~2 s `iceConfig` fetch on a re-open after the warm session lapses.

### Diagnostics

- `WebRTCSession.get_stats()` (0.9.0) - best-effort connection-health snapshot:
  the nominated ICE candidate pair (host/srflx/relay/prflx - relay-vs-direct) plus
  inbound RTP packets received/lost and jitter. Audio counters are reliable; the
  *video* count is undercounted (this path bridges video outside aiortc's RTP
  receiver - trust decoded-frame rate for video health).
- `CameraStatusData.wifi_rssi` (0.9.0) - the camera's cloud-reported Wi-Fi RSSI (dBm),
  surfaced by HA as a diagnostic sensor; the fastest way to spot a marginal link.
- `scripts/camera_diag.py` - maintained on-hardware probe: handshake time,
  time-to-first-frame, per-second fps timeline + gaps, nominated ICE path, RTP
  health, RSSI. `python scripts/camera_diag.py --name <substr>`. An SDES
  camera (battery, PTZ) hands the script no frames, so from 1.5.14 it is
  judged by the session's own count instead: packets and bytes forwarded, a
  packets-per-second timeline with the seconds that had none, the media path
  and what was lost, late or dropped as a duplicate.

### The TURN relay pre-allocation, and connection mode `lan`

Before building the offer the SDES path does two synchronous TURN Allocate
round-trips (audio + video), ~2-3 s, so the offer can carry a relay address.
On a LAN the camera's host candidate wins and that relay is never used, so
`AIDOT_SDES_CONNECTION_MODE=lan` skips the pre-allocation. **Never for a
battery camera**, whatever the mode says: it is woken through the cloud and
the relay is its only return path (validated live on an A001513: with the
relay it streams h264 1280x960, with the skip it serves nothing).

An adaptive "fast first, then patient" keepalive strategy and a separate
skip-TURN switch were tried here and removed in 1.0.0rc44: the fast failure
cost ~40 s against a ~7 s saving, and the connection mode covers the LAN case.

### Connection reuse (one persistent MQTT connection)

Historically every device command, attribute fetch, and **stream open** opened
and tore down its own cloud MQTT WebSocket. The official app instead keeps ONE
persistent connection per login session and reuses it for everything. By default
(matching the app), `_PersistentMqtt` holds a single account-level
connection (the broker binds auth to the one authorized `client_id`, so there can
only be one), subscribes once, replays subscriptions on reconnect, and carries
commands, attributes, AND the stream-open signaling - without tearing down on
stream stop. This removes the per-open connect churn that otherwise rate-limits
the cloud account; live 7-camera soaks showed SDES `NO_MEDIA` dropping from
~57 % to ~11-19 % with it.

It is the only MQTT transport. The per-operation connection, and the fallback
to it when the shared connection failed, connected with the same `client_id`,
so the broker evicted the shared connection every time it ran; both are gone.
An operation that finds no shared connection reports failure instead.
Losing the shared connection logs `persistent mqtt: connection lost, rc=...` at
INFO; three losses within 30 s log one WARNING that another client is probably
signed in with the same credentials (a second Home Assistant, the CLI, a
script), since two clients on one `client_id` keep dropping each other.
`AIDOT_PERSISTENT_MQTT`, which used to turn the shared connection off, is still
accepted and ignored; set to `0`/`false`/`no`/`off` it logs one deprecation
warning.

**Persisting `login_info` yourself?** This connection (and its guarding lock)
live on the same `login_info` dict `AidotClient` hands you - a live
`asyncio.Lock` isn't JSON-serializable, so once this connection exists,
`json.dump(client.login_info, ...)` raises `TypeError`. Use
`AidotClient.serializable_login_info()` instead of serializing `login_info`
directly; it returns the same dict with the runtime-only keys excluded.

### Connection reliability (DTLS / A000088)

A000088 cameras advertise **two consecutive ICE ports** `[P, P+1]` and only
proceed to DTLS when the client nominates the **higher** one (their live DTLS
socket). The library forces `USE-CANDIDATE` onto the highest remote port, which
lifts the per-attempt connect rate from ~25% to ~75-87%. The fix is **scoped to
DTLS-camera connections only** - SDES cameras and non-camera devices are a strict
no-op. Once a pair carries the session, that pair is the one confirmed, on every
consent check (4-6 s apart): when the camera also offers an address that never
answers and it has the highest port, the pair that works would otherwise never be
nominated, and the camera closes such a session 19.5 s after connect. Combined
with the keepalive loop's retries (a jittered exponential
backoff from 15 s to 600 s, with opens spaced at least `AIDOT_DTLS_RETRY_GATE_S`
apart) the effective connect rate is high. The fix is unconditional (it self-gates to
A000088 DTLS connections, so it is a strict no-op everywhere else).

Since 1.0.0rc71 a served DTLS session that ends on its own within
`AIDOT_DTLS_SHORT_SESSION_S` (30 s) of opening, or never delivers video, is a
failed session and is paced on its own backoff (30 s, then 30-45 s), not
reopened on the bare 15 s gate; after `AIDOT_DTLS_FUTILE_VIDEO_LIMIT` (5) in a
row the serve goes dormant until a fresh live view reopens it (the count is
kept on the camera, so one still failing goes dormant again after one more
failed session). A session the camera closes itself (a DTLS close_notify)
after delivering video and living at least 10 s is not a failure: the serve
reopens it at once (logged as "camera ... closed its session"), up to three in a
row. Up to 1.5.15 an A000088 viewed from outside its network did that to about
one session in three, 19.5-20.4 s after the handshake, for want of the
nomination described above.

Now and then an A000088 connects and then sends nothing at all, neither picture
nor sound; left alone it closes that session 21 s after connect. In two days of
one Home Assistant's log (111 sessions of three cameras) two were like that; the
other 109 had their first picture 0.2-0.8 s (96) or 3.2-3.8 s (13) after connect,
the late ones being those that lost a packet of the data channel handshake: the
camera sends no media before it is done, and aiortc repeats a lost packet after
3 s. Since 1.7.0 it is repeated after 1 s (RFC 9260). The serve ends a session that has brought no packet in 8 s, and the
first one in a row is reopened without the 30 s wait, still
`AIDOT_DTLS_RETRY_GATE_S` after its open began. It counts as a failed session,
so a camera that does it again is paced as above. The log line is "brought
nothing in ..." and says what became of the data channel. Provoked on an A000088
(2026-12-24, 117 reopens right after a close) it came 13 times: the camera had
stopped answering in the middle of the handshake ("cookie echoed", at times
"cookie wait"), however often the packet was repeated. In both logged cases the
channel had opened and the request for live video had been sent. Why is not
known. A session with sound and no picture is not this case;
`AIDOT_DTLS_VIDEO_GRACE_S` covers it.

Failed opens are paced on one backoff from 15 s up to 600 s,
540-600 s at the cap; a camera the cloud reports offline waits the 600 s at
once, ending early once it is back. A not-ready answer (encoder still cold)
first gets four quick 3 s retries. After an open whose ICE never
connected (`AidotIceNotEstablished`) the next serve-loop open waits at least
`AIDOT_BUSY_RETRY_S` (45 s): on 2026-11-04 an A000088 refused every retry 15 s
after such a failure as busy. Why is not known. The session that never connected
should not be the reason, since the camera ends it itself when the next offer
comes from the same installation (read in the firmware). Hammering an A000088
like that is what can wedge its DTLS stack.

If a camera is already serving its maximum number of viewers it returns a
terminal ack (`-50002` / `-50015`); the open raises `AidotCameraBusy` rather
than retrying at once. An A000088 also gives `-50002` when it has no memory left
for a session, which only time or a restart cures; `-50010` means that it was given
no ICE server. The DTLS serve loop then retries after a flat
`AIDOT_BUSY_RETRY_S` (45 s) that leaves its backoff alone, and the SDES keepalive after
`AIDOT_BUSY_BACKOFF_S` (20 s), so the camera can release the sessions it holds.

**No answer at all** is a refusal too, on an A000088 (V1.05.09 and V2.00.01). It drops
an offer without a word when it is switched off (`TurnOnOff`), when it is set to encode
H.265 only, when the offer carries an earlier time than that of a session of ours still
running (this host's clock went back), and when it is a repeat under the peer id of a
running session. `AidotNoWebrtcAnswer` names the first three.

A busy keepalive that nobody here is watching stops instead of retrying. The
camera's viewers are all taken by something else (the AiDot app, an Alexa
screen), and a retry would take the camera back the moment that viewer lets go,
so its next ask is refused. The rule is the idle release's: with a release
window set (`stream_idle_s` / `AIDOT_STREAM_IDLE_S` above 0) and no viewer known
for that window - counted from the keepalive's start, and at least
`AIDOT_STREAM_STARTUP_GRACE_S`, until one has been seen - the keepalive goes
dormant and logs "is busy ... and nobody here is watching - letting it go until
the next view" at INFO. The next view starts it again. A window of 0 (keep warm
for good) retries as before, a viewer that is watching keeps it retrying, and a
viewer state that cannot be read never lets a mains camera go (a battery camera
goes after `AIDOT_BATTERY_UNKNOWN_VIEWER_RELEASE_S`).

### Full-resolution live view (SDES cameras)

A camera has two streams: the main one, which it records on its card, and a
smaller sub stream. A live view gets the sub stream, and which of the two it is
is decided by us, not by the camera or by chance. The peer id we send carries a
client class, and the firmware of all three models (read 2026-12-26) gives
class 2 (web), which live views announce, the sub stream always, and class 0
(the Android app) the main stream, with the H.265 video section it needs.

| Model | normal live view | main stream |
| --- | --- | --- |
| A001064 | 1280x720 H.264 | 2560x1440 H.265 |
| A001513 | 1280x960 H.264 | 2560x1920 H.265 |

`sdes_main_stream = True` on a camera's client (or `AIDOT_SDES_MAIN_STREAM=1`
for all of them) asks for the main stream: class 0, quality HD, both codecs in
the offer. A card playback opens the same way and works on both models; a
**live** view opened so was tried on 2026-12-26: five of five, 2560x1440 from an
A001064 and 2560x1920 from an A001513, without a decoding error. It is off by default
because many browsers cannot play H.265, and:

- **go2rtc and the HTTP serve**: ffmpeg copies the H.265 through, one ffmpeg
  per stream. The library's own publisher takes H.264 only.
- **In-sync HLS** (`AIDOT_HLS_DIRECT_TS`) is H.264 only, so `hls_ts_url()` is
  `None` while the option is on; read go2rtc's RTSP.
- **Recordings** are copied as they come, H.265 tagged for Apple's players in
  an MP4.
- **Snapshots** during the view are taken from its keyframes, in full
  resolution, without a second session.
- **Without ffmpeg** the normal stream is used, with a warning.
- **On a DTLS camera (A000088)** it is ignored with a warning. That camera
  sends the main stream as H.265 on a video section of its own, which the live
  path (aiortc) cannot receive.
- **A camera that sends nothing for it**: after three opens in a row without
  video the view goes back to the normal stream and says so in the log, until
  the option is switched off and on again.
- **A session opened only to talk** keeps the normal stream.

The quality command (800, `async_set_resolution`) does not choose between the
two for a normal view. On an A001064 it sets the level of the main stream, for
every viewer of the camera. On an A001513 "hd" moves the viewer itself to the
main stream, whose H.265 a normal view cannot be sent, so the picture would
stop: there the command is refused on a normal view (read in the firmware).

`live_play_at_connect` (or `AIDOT_LIVE_PLAY_AT_CONNECT=1`) is a separate choice,
for every model: the camera then starts the picture as it connects, rather than
when the data channel has told it to. On an A001064 the first data came 1.1 s sooner
(three views each way, 2026-12-26).

### The SDP handed to ffmpeg carries ONE codec

The ffmpeg-input SDP advertises both video codecs (`m=video ... 96 97`) and both
audio ones (`m=audio ... 0 8`), because which pair arrives depends on the stream
that was asked for and on the camera. It **must** be narrowed to the ones actually in use before ffmpeg
launches, and getting it wrong is expensive in two different ways:

- ffmpeg binds each depacketizer to the **first** payload type on the m-line and
  silently discards packets carrying any other, so the wrong video type means no
  picture and the wrong audio type means the mpegts mux never writes its PAT/PMT
  - which loses the video too;
- an un-narrowed video line makes the RTSP-push ANNOUNCE carry a parameterless
  H.265 stream, which **go2rtc rejects outright**: no publisher attaches and
  every viewer gets a 404.

Narrowing normally uses the payload type observed on the session's first RTP
packet. When no video packet arrives before the serve launches, the codec is
taken from the camera's **answer SDP** instead - a negotiated fact rather than a
guess - via `video_pt_from_answer_sdp()`. That returns the payload type *this
package's* template writes for the codec (96 H.264 / 97 H.265); a camera may
number the same codec differently, and narrowing to a number our SDP does not
contain would drop the video line entirely. An answer naming no codec we write
leaves the SDP unchanged.

The `SDES: narrowed ffmpeg SDP to ...` status line is the signal that narrowing
ran; its absence is the fault.

### Direct publish: no ffmpeg in the live path (on by default since 1.0.0rc44)

Direct publish (on unless `AIDOT_DIRECT_PUBLISH=0`) replaces the serve's ffmpeg
with an RTSP publisher inside the library, for a live `rtsp://` push only (recordings, snapshots, `-`
and `http://` serves are unchanged). A DTLS push is published this way whatever
the switch says: its ffmpeg push transcoded the mux's AAC back to A-law, which
the publish already carries as the camera's own. Design, measurements and rollout:
[`DESIGN-direct-publish.md`](DESIGN-direct-publish.md).

- **SDES.** The bridge still decrypts and forwards plain RTP to the two loopback
  ports; what reads them is now `LoopbackRtpPublisher`, a `Popen`-compatible
  stand-in for the ffmpeg, so the open's lifecycle code (bind wait, key-change
  relaunch, reaping, `SdesSession`) is unchanged. It is used only when the
  bridge itself decrypts (`ModelProfile.plain_rtp`); any other SDES model keeps
  ffmpeg, which decrypts SRTP from the SDP's `a=crypto` keys.
- **DTLS.** The tapped access units are packetized (RFC 6184, FU-A) and the
  tapped A-law published as-is, in place of the MPEG-TS mux; the AAC track
  below is added on this transport too.
- **Ordering.** go2rtc does not reorder a publisher's packets, so the publisher
  does - the same 500-packet / 0.5 s window the ffmpeg serve used - and
  resynchronises on a new SSRC (the bridge switches from TUTK framing to the
  camera's SRTP on one port).
- **Audio** is attached from the payload type the camera's answer negotiated,
  not from an observed packet, because go2rtc accepts an announced track whose
  first packet arrives late. That removes the 1 s audio grace and the
  video-only fallback it caused when a camera's audio trailed its video.
- **AAC (on by default since 1.0.0rc44; `AIDOT_PUBLISH_AAC=0` drops it).** After the A-law track, the publish can also carry an AAC-LC 48 kHz
  mono track encoded in-process from the same audio (`aac_track.py`), on both
  transports, so an AAC-only consumer such as Home Assistant's HLS player and
  `camera.record` has sound; everything reading the first audio track keeps
  A-law. A camera whose audio is mu-law
  (PCMU) gets no AAC track. Its timestamps follow the camera's own audio
  clock and do not drift against the picture; on a cold start, until the
  camera's first audio arrives the track's silence follows the video's
  media time instead of the wall clock, and it then lines its start up
  with the video's (normally one correction), so the live edges agree
  instead of the sound leading the picture.
- **Timestamps.** SDES video is `steered` (the camera's spacing at real-time
  rate) and every other track is `hybrid`, which keeps the camera's frame
  spacing and substitutes the arrival clock for a backward step or a jump. `steered` stamps camera time times a rate learned
  from the least-late frames, so a backlog the camera delivers at cold start
  keeps its camera spacing instead of being squeezed toward its arrival.
  A camera clock whose rate falls outside the steered bounds (0.8 to 1.25
  wall seconds per camera second) is not tracked; the cameras measured so far
  sit within 0.9998-1.0002 once re-sent frames are dropped.
- **H.264 only.** The publisher is measured on H.264; a camera's H.265 has
  never gone through it. An H.265 session (a full-resolution view) keeps the
  ffmpeg serve and says so in the log.

What go2rtc needs, and what goes wrong without it:

| Requirement | If missing |
| --- | --- |
| The stream exists before the publish (`PUT /api/streams`; go2rtc cannot create an empty one, so use a placeholder source that fails fast) | go2rtc answers 200 through RECORD and then closes the connection; the log says `the RTSP server closed the publish (does the stream exist in go2rtc?)` |
| TCP-interleaved transport | UDP is refused with 461 (the publisher always uses TCP) |
| Traffic at least every 15 s | go2rtc drops the publisher; the publisher sends `OPTIONS` every 5 s |

#### The opening burst of an SDES camera

An SDES camera starts a session with its parameter sets and a keyframe. A
battery camera (A001513) sends with them all it has filmed since, faster than
real time. A hole in that keyframe costs the viewer a wait for the next whole
one. Since 1.7.0:

- the bridge holds what arrives before the publisher has bound its ports (9 to
  105 ms in 47 opens) and hands it over then, instead of losing it;
- one round of requests (NACK) asks for every missing packet, up to 1000,
  17 to a packet. Until 1.7.0 the log's `sent RTCP NACK #1 for 17 packet(s)`
  meant 17 **or more**, and a gap over 250 was not asked for at all;
- a resent packet is decrypted however far behind the newest it is;
- a gap in the first 3 s of video is waited for up to 1.5 s, later ones 0.5 s
  as before.

A session that lost video packets says so once as it ends: `SDES: video
packets missing this session: N (N came by themselves, N after asking, N given
up), sequence jumps too wide to ask about: N`. `given up` well above 0 means a
weak link: it is counted where the packets come in, before anything the
publisher does.

Useful log lines (logger `aidot_cameras.camera.rtsp_publish`):
`direct publish: publishing audio PCMA, video H264, audio MPEG4-GENERIC to ...`
when it attaches, and
`publish ended: N packets, N timestamp repair(s), ..., N duplicate, N late,
N lost, N re-sent frames dropped, N filter resets, AAC N frames / N s / N
silence-filled / N trimmed / N re-anchors, AAC start aligned +N ms` when it
stops (the AAC suffix is omitted when the track is off or unavailable). The
aligned figure is `aac_align_ms` in `publish_stats()` (signed ms); the DTLS
path puts the same key in its result and logs the same AAC summary in its
own `DTLS direct publish: AAC N frames / ...` line. On a
healthy LAN
`late` and `lost` are 0 (`lost`: packets the reorder buffer stopped
waiting for; `late`: one of them arriving after all). `duplicate` counts copies of packets
already published - a network that delivers packets twice - and is
harmless however large; on SDES the bridge drops those copies first (since
1.5.8), so expect 0 there. The repair count is normally 0 or near it; a steered
snap or a filter reset adds one. `re-sent frames dropped` counts the
camera's own already-served video frames (SDES mirrors the DTLS path's
`is_resent_video_frame`); expect a few per second on an SDES camera that
re-sends, arriving in runs of tens of frames after each backward jump of its
video timestamps (one 23.5 s capture: 128), not zero. `filter resets` counts
the rarer cases where a backward step is too big to be one of those re-sends
(a new timestamp base) or the video SSRC changed (a TUTK-framed camera
switching to real SRTP mid-session); this is normally 0, and a session that
keeps accumulating them is worth a closer look. The AAC pacer itself (logger
`aidot_cameras.camera.aac_track`) logs one INFO `AAC track: start aligned
with video, +N ms (video lead N ms, audio lead N ms, audio started +N ms after
video, N ms of silence before audio)` per session when it applies the
cold-start correction - the parts in parentheses are the inputs it was
computed from - (further corrections in the same session log at DEBUG), and
one INFO `AAC track: start correction of N ms skipped (over 4 s)` if a wanted
correction is too large to apply - which also ends alignment for that
session.

**A DTLS camera's publish outlives its session.** go2rtc leaves a stream's
readers on a publisher that has gone: another go2rtc reading it notices by its
own 5 s read timeout, anything else never does. So when a session ends and the
serve reopens at once, the publish stays connected (`PublishHold`, 10 s at
most) and the next session carries on its sequence numbers, timestamps and
SSRCs, moved on by the time that passed; the log says `carried on to`. All
tracks go on from one place, and the AAC start correction above is made anew:
each session opens with a video backlog of its own size, and the head start it
gives video would otherwise add up from session to session. A
reopen that fails or is refused, a paced wait, an idle release or a stop ends
it at once, so a camera that is not coming back is not listed as published.

An SDES camera's publish (A001064, A001513) still ends with its session, on
purpose. Such a session rarely ends by itself: in a two-day Home Assistant log
(2026-12-23 and 24) none of 78 did - all ended by an idle release or a reload,
as their timing shows - against 26 on the A000088s. That was 2 h of streaming,
so it says rare, not never. When one does end, the outage is mostly noticing it
(6 to 11 s when ICE goes, 10 s or more on a battery camera that falls silent)
and the 10 s the keepalive waits before it reopens, then about 3 s to connect.
Measured with two go2rtc on loopback (1.9.14 and 1.9.15) for 13 to 24 s without
media: published anew, a reader on the second go2rtc has a picture 1 to 4 s
after the camera is back, since it redials every 5 s or so by then; one on the
first go2rtc never does and has to be reopened. A publish kept throughout
serves both at once, but it has to be kept past go2rtc's limit of 15 s on a
silent publisher, which takes an `OPTIONS` every few seconds (with them it was
still listed after 60 s, without them it was dropped at 15.0 s), and for all
that time a camera that sends nothing would be listed as published. The 10 s
wait costs a viewer more than that. It stays because a refused reopen costs
`AIDOT_BUSY_BACKOFF_S`: an A001064 that had not been told of the close refused
one after 2 s and took one after 8 s, and a session whose path is gone cannot
tell it. How soon either SDES model takes a reopen after a close it was told of
has not been measured on purpose; the log has two on the A001064 that were
taken 2.4 and 2.8 s after.

### A pinned camera that sends H.265 (in-sync HLS)

This should no longer happen; the docstring of `aidot_cameras/camera/live_view.py`
says why it did. The retry below is left in place in case.

With `AIDOT_HLS_DIRECT_TS` on and the offer pinned to H.264
(`AIDOT_SDES_VIDEO_PT=96`), the in-sync TS is promised to the consumer before
a session exists, and only an H.264 session feeds it. The A001064 sent H.265 in 15 of 107 pinned opens (2026-08-26). Since
1.0.0rc42 such a session is abandoned to a fresh open - `sent video payload
type 97 against an offer pinned to 96 ... re-opening [n of 2]` at WARNING -
up to `AIDOT_PINNED_CODEC_RETRIES` times in a row, then served as it came with
a warning that the in-sync stream gets no video that session. Without the pin,
or without the in-sync option, nothing changes. A battery camera never gets
the in-sync TS (its packet loss can keep the TS empty past Home Assistant's
open timeout), so it is never re-opened for this either.

### A failed go2rtc registration silently downgrades to HLS

`prefer_go2rtc()` registers the stream with `ensure_stream()`
(`PUT /api/streams`, carrying `name` and one or more `src`). On any non-200 it
returns `None`, and the caller then serves the source directly through Home
Assistant's HLS pipeline instead of go2rtc's low-latency path. Nothing fails
loudly - the viewer simply gets the slower, lower-framerate pipeline, which
reads as a camera "playing slower than real time" rather than as an error.

The signal is the `go2rtc: add stream <name> failed http=<status>` warning
(logger `aidot_cameras.camera.go2rtc`). When it appears for *every* camera,
suspect go2rtc's own config rather than the cameras:

- A **duplicate stream key** in go2rtc's persisted `go2rtc.yaml` makes go2rtc
  reject every `PUT /api/streams` with a 400 whose body is
  `yaml: unmarshal errors: mapping key "<name>" already defined`, because it
  cannot re-serialize a config it cannot parse. One bad key therefore drops
  *every* camera to HLS, not just the camera that owns the key.
- go2rtc 1.9.9 creates that duplicate itself. It saves every `PUT` and
  `DELETE` by reading `go2rtc.yaml`, patching it and writing it back
  (`os.ReadFile` / `os.WriteFile`, which truncates then writes), with nothing
  guarding the cycle. Two overlapping writes **for any two streams** can read an
  empty or half-written file and write back what they made of it: sections
  gone, a key lost, or a key duplicated. Reproduced 2026-10-08 against a
  private go2rtc 1.9.9: 18 of 40 bursts of 15 concurrent `PUT`s over 5 names
  corrupted the file, 0 of 40 with one write at a time. The mass registration
  after a restart is exactly such a burst.
- Since 1.0.0rc41 `Go2rtcClient` queues its writes to one server (one lock per
  server, across client objects), and the Home Assistant integration (2.34.3)
  holds one lock for every write it makes. A later non-racing `PUT` does
  **not** repair a duplicate - go2rtc cannot parse the file to patch it.

To recover, delete the second copy of the duplicated key from `go2rtc.yaml`
and restart go2rtc (`POST /api/restart`); the next `PUT` answers 200 and the
camera returns to the go2rtc path. The `failed http=400` warning quotes
go2rtc's reason since 1.0.0rc41, so the duplicate names itself in the log. Note that go2rtc can also answer a register call with 400 while
still holding the stream registered, so a caller that treats any non-200 as
"go2rtc is unavailable" falls back further than it needs to; `GET /api/streams`
tells the two apart.

### A pulled camera and go2rtc 1.11.0

This is about a camera that go2rtc pulls from the library's `http://` serve, not one
published to it over RTSP, which is the usual way. The serve accepts a consumer while
the camera is still starting and answers it once there is video. Up to 1.10.0 go2rtc
waits for that. go2rtc 1.11.0 gives an HTTP source 5 s for its answer and 5 s for each
read after it, so a camera that needs longer to start is dropped and dialled again (after
1 s for the first five times, then 5, 10 and 60 s), and one silent for 5 s is cut. The
view comes with a later try. Publish over RTSP, or stay with 1.10.0, if that matters.

Answering at once and sending MPEG-TS null packets until the video comes does not help.
go2rtc looks for tracks for 5 s from the first byte. Null packets do not end that wait,
but they do not stop its clock either: when the program tables come after it, go2rtc has
a source without tracks and refuses the viewer. Tried on loopback with video that
started after 9 s: 1.9.14 and 1.9.15 answered the first viewer with 404 and the log line
`streams: unknown error`, where the held answer worked at once. The code for it is the
same in 1.10.0 and 1.11.0.

### An AAC transcoding source makes every player crawl

A stream registered with an `ffmpeg:<name>#audio=aac` source alongside the live
one - the usual trick for feeding an AAC-only consumer such as Home Assistant's
HLS player from a PCMA publisher - can make playback run at roughly a tenth of
real speed. Some go2rtc builds stamp that transcode's RTP on a **90 kHz clock**
while advertising `MPEG4-GENERIC/8000`. The audio is all there and undamaged;
only its timestamps are stretched, and because players sync video to audio, the
video crawls to match.

Measured on one stream over a single 15 s wall-clock window:

| URL | codec | container duration |
|---|---|---|
| `rtsp://.../<name>?audio=pcma` | pcm_alaw 8000 | **15.000 s** (1.000x) |
| `rtsp://.../<name>?audio=aac` | aac 8000 | **163.143 s** (10.88x) |

It is not camera- or model-specific: five cameras across three models sat
between 10.76x and 11.12x. The RTP timestamp delta is the tell - it should
advance by the frame's sample count (1024 for AAC-LC), and on an affected build
it advances by about 11520, which is 1024 rescaled from 8 kHz to 90 kHz.

**Offering the source is enough**, even if nothing you control consumes it. A
downstream go2rtc pulling the stream also prefers it, because go2rtc serves a
consumer from the first source whose codecs match, and relays the stretched
timestamps unchanged - Home Assistant's own bundled go2rtc pulled the AAC and
reported 166.3 s for that same 15 s window. Moving viewers to a different
player or card does not help for the same reason.

Note the symptom reads as "plays slower than real time", the same words that
fit an unintended HLS downgrade (above). They are different faults: check
whether the stream's source list contains an `#audio=aac` entry, and compare
`?audio=pcma` against `?audio=aac` on the same stream over the same wall-clock
window. The fix is to stop offering the source; the cost is that AAC-only
players get no audio (a direct publish can carry its own AAC track instead -
see "Direct publish: no ffmpeg in the live path" above).

### What a cold SDES open costs

Measured on the reference A001064 (mains, LAN-direct), cold opens forced by a
config-entry reload, `1.0.0rc8`:

| stage | when |
|---|---|
| `webrtcReq` sent | +0.5 s |
| camera's answer accepted | +0.7 s |
| STUN window leaves, USE-CANDIDATE sent | +0.8 s |
| SCTP up, AVIO `LIVING` sent | +2.4 s |
| first SRTP | **+2.5 s** |

That was 6.7 s until two waits on the path were measured and found to be
spending time on things that had already happened.

The **ICE responder window** was written when the camera's answer arrived after
it closed. Shortening an earlier wait inverted that, and the window then sat for
seconds holding the credentials the nomination needed - it blocks the event
loop, so `answer_fut` cannot resolve from inside it. The MQTT thread now marks
the answer ready and the window leaves as soon as the credentials are in hand
*and* the camera has answered a connectivity probe. Leaving early costs nothing:
an incoming media packet already broke out of the window, a camera that never
probes already left on the pre-STUN idle, and the bridge thread - which is what
learns peer-reflexive candidates and re-nominates every 2.5 s - takes the
responder role back about 30 ms later. A camera that has answered no probe keeps
its previous behaviour, which is every relay-path battery camera measured.

The **`webrtcReq`-echo wait** was a flat 2.0 s for role-reversal models. Across
18 h of one deployment, of 61 SDES opens the 17 that took the wait timed out 17
times out of 17, and the `webrtcResp` it exists to build was never sent once.
It was cut to 0.25 s, and is now gone along with the `webrtcResp` itself: the
official app never sends one on SDES.

Battery models take neither wait; their cold open is dominated by the camera
waking, and is unchanged.

Older figures of 25-70 s cold on SDES and 15-21 s on DTLS predate this; over
11 real cold opens on mains cameras (2026-09-07) the serve bound in 2.6-3.6 s,
median 2.9 s, on both transports. An SD listing (which adds an SCTP handshake)
and a battery wake have not been re-measured.

### Connection reliability (SDES / battery)

SDES cameras - including battery models (A001513) - stream end-to-end once the
ICE/SCTP handshake completes. Battery cameras require a periodic AVIO keepalive
(`HEARTBEAT`, every 10 s) sent as an **encrypted SCTP DATA chunk** over the
control channel; without it the firmware tears the session down at ~18-22 s. The
library sends this automatically (matching the official app's `DataChannel`
keepalive timer), so battery streams hold while the camera is awake - validated
at 72 s / 49 s holds on two A001513 cameras.

Separately, a battery camera runs its own low-power timer that returns it to
sleep ~25 s after the last cloud keep-alive, **even mid-view** - so a one-shot
keep-alive at open would let the stream drop partway through. For the duration of
a battery stream the library re-issues the cloud `setKeepAliveTime`
(`keepAliveTime=25`) every 10 s - inside that 25 s window, so there is no sleep
gap - matching the official app, which renews it throughout a live view. Mains
cameras never sleep, so this loop runs only for battery models. A renewal is
judged by the reply's `code`: a stale token is refreshed and the renewal
retried once, and a refusal is logged as a WARNING once per run of refusals
(since 1.5.2).

Battery cameras sleep between events. The library wakes them on demand via the
cloud **HTTP low-power endpoint** (`async_wake_camera()`, also fired automatically
at the start of a stream open) in addition to the MQTT `lowPowerActiveStateReq` -
the HTTP wake is forwarded by the cloud to the camera's always-on channel, so it
reaches a deeply-sleeping camera that has dropped its MQTT session (matching the
app, which sends both). Validated on three A001513 cameras (woken with no motion).

There is no way to send one back to sleep sooner. `async_sleep_camera()` posts
the same endpoint with `status: "sleep"`, as the app does on leaving a live view,
and the cloud accepts it, but the camera ignores it: measured on three A001513
cameras (2026-11-20), each reported its own `sleepStatus` over MQTT about 28 s
after the last `setKeepAliveTime` renewal whether a sleep was sent or not. The
same held for every variant tried - the web app's `{"status"}`-only body, the
v32 API host, the MQTT `lowPowerActiveStateReq` (whose
`lowPowerActiveStateResp` comes from the cloud, not the camera), all of them at
once, and `setKeepAliveTime` with 0.

The A001513's firmware (V3.01.03) says why: it returns from a "sleep" message
without doing anything, and a keep-alive time can only lengthen the time left. It
also says that those measurements, taken with no session open, do not carry over
to a view. A connected stream is granted 300 s, and when the last thing keeping
the camera busy ends, the time left becomes 0.1 s. So a view that is closed
properly should be followed by sleep within seconds, and one that just goes quiet
is held for 20 s first. That part is read from the code and not yet measured.

**Settings.** The same rule can lose a setting. A write to a battery camera leaves
about 7 s after the wake sent ahead of it. That wake grants 30 s, but under the same
mark as a live stream: when a view ends in those 7 s the mark goes and the camera
sleeps with the write still to come. The A001513 answers every write it receives with
the write's `seq`, so `async_set_device_attribute()` takes silence as "did not arrive":
it wakes the camera again, by MQTT and HTTP, and sends the same write once more. Not
if the attribute has been written anew in the meantime, and never for an action
(`devActionReq`) or for the light. A second silence is reported as sent, as a first one was.

**Media that arrives twice.** A camera the library reaches by two routes - the
TURN relay and a NAT path, as for one behind a second NAT on another subnet -
delivers every packet on both. The SDES bridge decrypts the first copy, and
libsrtp's replay check rejects the second, which the bridge used to forward as
it came: ciphertext under a sequence number already sent. ffmpeg logged
`RTP: missed 65534 packets` (a repeated sequence number reads as a wrap),
decode errors went from <=60 to 310-1154 a pass, and the audio played about
twice its real length, clipped at full scale (an A001513 behind a second NAT,
1.5.7). Since 1.5.8 the bridge forwards each RTP packet once: a packet whose
SSRC, sequence number and RTP timestamp match one it decrypted among the last
2048 of that stream is dropped before decryption, so ffmpeg, the direct
publisher and a playback serve never see it. Late packets seen for the first
time, the camera's retransmissions of packets the bridge asked for (they come
back once, on the original sequence number), a stream that jumps or restarts
its sequence numbers, and RTCP, STUN and data-channel traffic are not touched.
The drops are counted per kind (`duplicate`, `duplicate_video`,
`duplicate_audio` in `SdesSession.media_stats()`), shown as `dup=N (video=N
audio=N)` on the health line for a period that had any, and in the
ffmpeg-exit reason line; the bridge also notes the first one in its status
log. Nothing turns the drop off: `AIDOT_SDES_DEDUP`, which did, is ignored from
1.7.0.

## Two-way audio (push-to-talk)

Two-way audio works on **both** camera paths through the same API. Open with
`talk=True`, then push frames:

```python
session = await device_client.async_open_webrtc_stream(..., talk=True)
await session.async_start_talk(
    pcm_provider
)  # provider() -> 320B s16le PCM (20ms @ 8kHz), or None
# ... speak ...
await session.async_stop_talk()
```

...or the higher-level helper, which opens a session, plays the clip, and tears
down (used by the Home Assistant `aidot.talk` service):

```python
await device_client.async_speak(pcm_provider, max_seconds=30)
```

`pcm_provider()` returns 320-byte signed-16-bit-LE PCM frames at 8 kHz (one per
20 ms), or `None` when the clip is finished. On the wire the audio is G.711
A-law (PCMA, PT=8) - the codec the camera negotiates.

- **DTLS cameras (A000088):** talk rides the same PeerConnection via an
  always-present `sendrecv` audio transceiver toggled at runtime (present-but-idle
  sends no RTP, so it never triggers a silence teardown).
- **SDES cameras (A001513 battery, etc.):** a `talk=True` open advertises the
  audio m-section `sendrecv` + `a=ssrc` so the camera builds a receive path; the
  library opens the speaker with AVIO `SPEAKERSTART`/`SPEAKERSTOP` over the SCTP
  control channel and pumps PCMA as SRTP to the camera's media address. Validated
  audibly on an A001513 (the camera ACKs `SPEAKERSTART` with `851`). Pure-streaming
  opens stay `recvonly` and are unaffected. While the speaker is open the pump
  sends a packet every 20 ms, A-law silence when nothing is being said, and
  goes on with silence for half a second after `SPEAKERSTOP`; between talks it
  sends nothing, as the vendor's app does (the cameras drop what arrives then).
  Fed packets only while a talk had audio, an A001513 played each talk with a
  hole before its last half second (measured 2026-12-20 with a second camera
  listening). An A001513 plays a tone in one piece
  but can still send it back through its own microphone, which it did with
  three of three on 2026-12-23, one only as an overtone; a spoken sentence
  the same day came back from neither it nor an A001064. The A001064 played a
  tone with breaks of about 0.1 s: its player sleeps 100 ms whenever its buffer
  runs empty inside a block of 62.5 ms (V3.05.25). So it is sent 250 ms of
  silence at once before the first word, and as much, at the normal pace, after
  the last one before its speaker is closed (`talk_lead_ms` in its model
  profile); that has not been listened to yet. From 1.5.14 a `SPEAKERSTART` that did not
  go out is sent again on the bridge's next pass, from 1.5.15 under the same
  SCTP numbers, so it leaves no gap for the camera to wait on. Commands
  (from 1.5.15) and talk packets (from 1.5.14) go out through the bridge's
  relay-aware sender, so they reach a camera whose media arrives through the
  library's own TURN allocation. Those were found by reading and are tested
  on loopback only: no camera here has had a command fail to leave or
  streamed through that allocation.

**Each packet twice** (`AIDOT_SDES_TALK_TWICE=1`, off by default, SDES only). A
talk packet lost on the way costs more than its 20 ms: the camera holds back what
follows until it is a second behind, then plays on (jitter buffer of the
A001513, V3.01.03; the A001064 has the same one with the same second), and
nothing was found in the firmware that would ask for the packet again. With the setting each packet goes out once more two packets
later, the same protected bytes, so up to two lost in a row are made up for within
40 ms. The camera's SRTP refuses the copy of a packet it has, before its
jitter buffer, and goes on; it formats two log lines for each, about 100 a second
during a talk, and what that costs it is not known. Not tried on a camera: look
there for a picture that stutters while talking.

**What the camera answers:** `851`, and byte 1 of it is the result in the
firmware of all three models: `c8` the speaker is open, `64` another session
has it, `00` it could not be started. Talk audio is dropped until the answer was
`c8`. So the first frame is asked for after it, and `async_start_talk` returns
False on anything else: after `64` it sends `SPEAKERSTOP` and `SPEAKERSTART`
once more first, since the speaker may be this session's own. The answer took
0.01 to 0.9 s and is waited for 5 s, because an A001513 that is playing a sound
file answers when that has ended. On SDES an unanswered command is sent again
each second under the numbers it had; on DTLS the data channel does that by
itself. Each talk logs one line, `talk: SPEAKERSTART answered 00c8`.

In August 2026 all three models answered `64` to talks that were taken to have
opened. The library then gave most sessions a peer id for which an A000088 or
A001513 opens its speaker by itself as the session connects, so its own command
met an open speaker; since 2026-09-07 it does not. For the A001064 that is no
explanation, and none is known. If a model still answers `64` on a first talk
that can be heard, `speaker_verdict` in `camera/protocol.py` is the one place to
change.

**Releasing the speaker on teardown:** when a session that used talk is stopped,
the library sends `SPEAKERSTOP(849)` and gives the transport a brief flush window
before closing it, so the camera actually frees its speaker/talk channel. Without
this the channel stays bound to the dead session and the next push-to-talk (ours
or the official app's) gets `851` "mic occupied". This runs on every teardown
path where talk was active - not just a clean `async_stop_talk`.

### Battery modes, and a flat battery

Read in the firmware of the A001513 (V3.01.03). `status.battery_mode` and
`async_set_battery_mode`:

| Mode | `batteryMode` | Clip length and pause | Motion detection |
|---|---|---|---|
| `custom` | 1 | as set, 60 s and none if never set | on |
| `saver` (as shipped) | 2 | 60 s, none | **off below 20 %, on again from 51 %** |
| `standard` | 3 | 60 s, none | on |

- In `saver` the camera's own motion detection setting goes on reading "on" while it is
  off. Choosing another mode switches detection back on.
- `batteryMode` 0 stops motion detection and is confirmed as a success, so it cannot be
  set here.
- `async_set_clip_length` (10 to 60 s) and `async_set_clip_pause` (0 to 300 s): the camera
  checks no limits, these are the library's. The length is that of a person or other
  detection; plain motion is always 15 s. A later change to `saver` or `standard` sets
  both back.
- `status.battery_flat` (`lowPowerStatus` 1): at 0 % and under 3480 mV the camera sleeps
  and only charging wakes it; it takes the report back from 3 % and 3511 mV. A view still
  tries once, and then the serve loop pauses as for an offline camera.

## Zones

Rectangles in fractions of the picture, at most four of each kind, as
`aidot_cameras.camera.zones.Zone(left, top, right, bottom)`, kept by the camera in steps of
0.01 over a restart. Read in the vendor's app and in the firmware of all three models.

```python
from aidot_cameras.camera.zones import Zone

await device_client.async_set_privacy_zones([Zone(0, 0, 0.3, 0.5)])  # [] for none
await device_client.async_set_detection_zones([Zone(0.2, 0.4, 0.8, 1)])
```

- **Privacy zones** are blacked out by the camera before it encodes the picture. Pictures
  of events from an A000088 may keep showing them until it restarts: its detector reads
  the zones when it starts (firmware, not tried).
- **Reading the privacy zones uncovers the picture**, on every model: the question is what
  the app sends when its editor opens, and only setting zones puts the cover back.
  `async_get_privacy_zones` sets them again as soon as the camera has answered. Do not
  poll it, and do not send `getRoiPrivacy` yourself.
- **Detection zones** limit where the camera looks. `publicZone`, the app's switch for
  them, counts on the A000088 only; the others use a zone whenever there is one.
- On a camera that pans, a zone belongs to the picture and not to the place in it.

## What the card records

Do not send `startEventRecord`. In the vendor app (`assets/build.zip`) it is only a Routine's
action, "Video record", with nothing that stops it. It raises a linkage event (code 10,
"Sensor trigger alarm"): one on an A001064, and on an A000088 one every 60 s from then on
(three of three cameras, 2026-12-28, V1.05.09 and V2.00.01), until it is rebooted.

`async_set_card_recording("continuous")` has a mains camera record all day in files of a
minute. It then records **no events** on the card, and wears it.

## Motion events

Cameras do **not** push motion to a passive MQTT subscriber (alarm attributes are
only sent during an active live view; background motion goes via FCM). The
working path is **cloud-event polling**:

```python
await device_client.async_start_motion_polling(callback, interval=30.0)
# callback(event) fires per new motion/person event (deduped, in time order)
await device_client.async_stop_motion_polling()
```

## Stream health

What the background stream (`start_keepalive`) is doing, for a consumer that
has to explain a blank picture:

```python
health = device_client.stream_health  # sends nothing
health.state            # idle, connecting, waking, streaming, retrying, dormant, off
health.last_connect_s   # seconds from the open that succeeded to first media
health.last_end_reason  # why the last session or open attempt ended
health.retry_delay_s    # the longest wait before the reopen, while retrying
health.failures         # opens and sessions without media since the last with

remove = device_client.add_stream_health_listener(on_change)  # on_change()
```

`waking` is `connecting` on a battery camera: the library cannot see whether
the camera was asleep, only that its open pays for a wake when it was.
`dormant` is the loop having given up after a run of sessions without media;
nothing reopens until the next `start_keepalive`. `off` is the camera's own
power switch (`status.powered`), reported whenever nothing is streaming. A
camera the cloud reports offline is not a state of its own: its opens fail, so
it reads `retrying`, and `cloud_reports_offline` says why. Where the loop
holds its reopen for such a camera (up to `AIDOT_OFFLINE_PROBE_S`, sooner once
the cloud reports it back), `retry_delay_s` is that hold. The states and end
reasons are listed in `aidot_cameras.camera.stream_health`.

`streaming` means media a viewer can use. On a DTLS camera that is video: a
session carrying audio alone stays `connecting` until the loop ends it as
`no_video`. The listener is called only when the snapshot changes, and after
`async_stop_streaming` the state stays `idle` until the next start.

A consumer that times a view itself - from asking for the stream to having
it - can take out the part that was not this camera's doing:

```python
queued = device_client.open_queue_wait_s  # seconds, a running total
...                                       # start the stream, wait for it
queued = device_client.open_queue_wait_s - queued
```

Opens are let through a few at a time across all cameras
(`AIDOT_MAX_CONCURRENT_OPENS`), so a camera asked for along with several
others spends part of its wait queued behind them. `queued` is that part.

`last_connect_s` times the one attempt that succeeded, not the failed ones
before it or the waits between. It is exact on an SDES camera, whose open
returns on first media, and can read up to half a second long on a DTLS
camera, where the serve loop polls for it.

## On-device (SD card) recordings

What the camera holds on its own card, read over a session that already exists,
and - further down, under "Playing a recording" - how to play one.

```python
if device_client.has_live_session:  # sends nothing
    result = await device_client.async_get_sd_recordings(days=7)
```

**Listing needs a WebRTC session**, which takes seconds and wakes the camera
(about 3 s for a mains session, more for a battery wake; the listing's own SCTP
handshake comes on top), where the cloud equivalent is one ~200 ms request. So the
library never opens one for a listing: it asks the session it is handed, or
answers `None`. Deciding when a listing is worth a session is policy, and policy
belongs to the caller that knows what one costs.

`has_live_session` exists because `start_keepalive` returns before the handshake
it schedules has produced anything. A caller that wants to ride the session it
just asked for can wait on this flag without sending anything - and must, because
probing with a real request means that once the session is up, the probe IS the
request.

### Three outcomes, not two

A caller that collapses any two of these shows a user the same empty list for
opposite reasons:

| Answer | Meaning |
| --- | --- |
| `None` | there was no session to ask through. **Nothing was sent.** |
| `answered=False` | the requests went out and the camera said nothing. This is what a model that does not implement the commands looks like, and also what a channel that just died looks like. It is **not** a statement about the card. |
| `answered=True` | the camera replied. Only now does an empty `records` mean the card holds nothing in that window. |

How a listing is taken (1.0.0rc68 to rc70):

- It is asked in windows of at most three days, newest first: an A000088 asked
  for five days or more answers with thousands of records it never filled in.
- Each window's reply is paged (255 records a page, oldest first) and the
  camera sends every page unprompted; all of them are collected, ordered and
  de-duplicated. A PTZ's 7-day window measured four pages, 824 records.
- A record whose date cannot exist, or falls outside the window asked for, is
  dropped. The listing stops at the first window that does not come back whole.
- Without a caller's own `timeout`, the first page gets 15 s and each later one
  10 s, with 60 s for all the windows of a listing.

`complete=False` means a window's end flag never arrived, a page before it is
missing, or a record was dropped: there may be more on the card than came back.

### Recordings made round the clock

```python
result = await device_client.async_get_sd_recordings(days=1, continuous=True)
clips = [r for r in result.records if r.continuous]
```

A camera set to record continuously stores a 60 s clip for every minute, about
1440 a day, under a type of its own. Its list of events leaves them out, and no
one request gives both kinds. So a listing has events only unless asked with
`continuous=True`; then each window is asked for again with the other selector
(`SD_EVENT_CONTINUOUS`, 0x12), on the same session, once the whole list of
events is in. The result is one list by start time, and `record.continuous`
tells the two apart. Playing, thumbnails and deleting take either kind.

- Ask for few days. A day of these clips is 6 pages of reply, a week about 42,
  and the 60 s limit of a listing holds for both kinds together. When it runs
  out the oldest clips are missing and `complete` is `False`.
- Three days is also the most that is safe to ask for at once: the firmware
  fills in nothing for a window with 6120 recordings or more, counting both
  kinds. That is what the unfilled records of an A000088 were.
- `hours` is the map of events, whichever kind is asked for.

Read in the firmware of all three models; not yet tried on a camera that records
continuously.

### Deleting recordings

`async_delete_sd_recordings(records)` sends the delete and then lists the card
again around those recordings, both kinds. The camera's own answer says nothing:
the firmware sends the same zeros whether or not it deleted anything.

| Answer | Meaning |
| --- | --- |
| `True` | none of them is in the camera's list any more |
| `False` | at least one still is, or the camera refused |
| `None` | not known: no live session, no answer to the delete, or no whole listing after it. They may be gone all the same |

It takes the time of a short listing more than the delete alone, a minute at
most. Do not run it beside a listing of the same camera:
replies carry nothing to tell one listing from another.

No model on the reference fleet answers `answered=False` to a healthy session;
it remains the honest answer for a model that does not implement the commands,
or a channel that has just died.

### Is there even a card?

```python
device_client.status.sd_card_present  # True | False | None
device_client.status.sd_card_state  # "ok" | "none" | "needs_format" | "incompatible" | None
```

Read from the cloud attributes (`SDcardExistFlag` and `SDcardBaseInfo`), so it costs nothing and opens no session. **`None` means
nobody reported** - four of seven cameras measured carried neither key, including
a model whose siblings report normally - so it is NOT evidence that a model
cannot report. Only an explicit `False` says the slot is empty.

`sd_card_state` is the last element of `SDcardBaseInfo`: 0 is good, 1 no card, 2
a card that needs formatting, 3 and 4 one the camera cannot use. The camera says
"absent" together with 2, but the card is in the slot, so `sd_card_present` is
True then. `None` means no state was reported, or one that is not known.
`async_get_sd_card_info()` asks the camera itself and has the same `state`. The
codes are from the vendor's app and the A001513 firmware; 2, 3 and 4 have not
been seen from a camera yet.

### Playing a recording

```python
result = await device_client.async_get_sd_recordings(days=7)
await device_client.async_stop_streaming()  # one media slot per camera
session = await device_client.async_open_sd_playback(
    result.records[-1], rtsp_push_url="rtsp://127.0.0.1:8554/playback"
)
reply = await session.playback_reply()  # AvioResponse or None; decode_playcontrol_reply reads it
await session.async_sd_pause()
await session.async_sd_resume()
await session.async_sd_seek(40)  # seconds into the recording
await session.stop()
```

On an SDES camera the returned `SdesSession` is served like a live one
(`output_path`, `rtsp_push_url`, `on_frame`), but it carries the recording; on
a DTLS camera it is a `WebRTCSession` recording to a `.ts` file (below). Both
take the same controls. It is not kept alive or reopened. To play another recording,
call `async_sd_play_next` on an SDES camera's session (below), or
`async_open_sd_playback` again. While
this client is streaming the camera live it raises
`AidotSdPlaybackUnavailable` instead of opening a second session against the
camera's one media slot.

What makes the camera send the recording, read from the firmware of every
owned model and played live on an A001064 (2026-10-27):

- **The peer id announces the Android app (client class 0), playCmd 1 (SD
  card) and StreamID 0 (quality HD).** Only class 0 or 1 gets H265, and only then does the
  camera add the second video transceiver that recorded H265 goes out on.
  With the library's live class (2) an H265-recording camera sends the
  recording's audio and no video.
- **The offer names both video codecs**, as the camera only adds that second
  transceiver when the offer has two.
- **The session opens in SESSION_MODE 2 (SD)**, on every path that sends a
  mode, and PLAY_START goes out once the camera echoes SD. Switching a live
  session to SD stops the live video and never starts the recording.

Played live on the A001064 and the A001513 (2026-10-27: the L2 sent
2560x1920 H265 from 5 s before the record's listed time, 0 decode errors,
~15 fps outside the recording's own holes).

**DTLS cameras (A000088) record playback to a `.ts` file only.** aiortc has no
H265, so the offer names H265 beside H264 for the camera alone, aiortc keeps
its three sections, and the extra video section's packets - which aiortc
would discard unrouted - are taken raw at its RTP router (`RtpRouter.raw_tap`
in the vendored aiortc), assembled into access units and recorded as HEVC.
The recorder's video codec is set by the recording's first keyframe, so an
H264 recording (camera encoder setting 2) is recorded as H264 from aiortc's
own track. There is no `on_frame` decode and no serve on this path. A frame that lost a packet the camera did not resend
is handed on with what arrived, for the decoder to conceal, rather than
dropped (1.0.0rc66; `H265AccessUnits(keep_damaged=False)` drops it). On an
A000088 the answer's extra video section names H265 on PT 0. Played on a
carded A000088 on 2026-10-27, over a direct LAN path: 638 HEVC frames at
2560x1440 with 0 decode errors, 41.9 s of audio with no gap over 21 ms, the
first frame 1 s before the record's listed time; pause answered in 10 ms and
stopped the recording, resume restarted it, a +20 s seek was answered with
the target time.

`AidotSdPlaybackUnavailable` is raised rather than a live session returned
when the answer has no data channel to send PLAY_START on, on a DTLS camera
without a `.ts` `output_path`, or while this client streams the camera live.
Pause, resume and seek send what the app sends (`KVSWebRTCChannel` T2, V2,
W2): PLAY_PAUSE, PLAY_RESUME, and PLAY_SEEKTIME with the time field set to the
record's start plus the offset and a per-seek counter. Each returns the
camera's `PlaycontrolReply`, or None. Measured on an A001064 2026-10-27: each
answered in 20-50 ms, pause stopped the media (0 packets in 5 s), and a seek
to +40 s showed the target's burned-in time. Resume restarted the media in
four of five tries; in the fifth the camera answered it and sent nothing
until the next seek. A reply is not proof the media moved: a caller that can
see the media (``media_stats()`` on SDES) and finds it still idle can seek to
where it paused.

A resumed recording comes in a rush at first. The camera counts the pause as time it
owes, and sends that many seconds of the clip without pacing them: after a pause of
20 s, 20 s of recording within a few. Only a start or a seek clears the debt. For a
live view of a playback, seek to the second it paused at instead of resuming; it goes
on from the keyframe before that. Read in the A001513's firmware and not yet measured.

**The next recording can be played on the session that is open** (SDES, writing to a
file; since 1.10.0). A camera takes PLAY_START for another recording whether the one
before has ended or not, so there is no new connection to wait for: the first packet
came 0.35 s (A001064) and 0.38 s (A001513) after the command, against 3.3 and 5.6 s for
a new session (2026-12-27).

```python
session = await device_client.async_open_sd_playback(first, output_path="/tmp/1.ts")
...  # watch it, or wait for session.playback_ended
if session.can_play_next:
    await session.async_sd_play_next(second, output_path="/tmp/2.ts")
await session.stop()
```

The call ends what is playing where it is and finishes its file as `stop()` would (put
on its own clock, or copied into its MP4), so that file is complete when it returns. It
returns once the camera sends the new recording and its file is being written, and from
then on `playback_ended`, `playback_reply()`, the controls, `gathering_sound` and
`media_stats()` are about that one. `max_seconds`, `whole_sound` and `growing` are given
anew. When the camera does not start the recording within 8 s, or its file cannot be
written, the session is stopped and `AidotSdPlaybackUnavailable` raised: open a new one.
The same error with the session untouched means that it cannot take a recording now,
which `can_play_next` tells beforehand. Packets are told apart by their time in the
recording and by their sequence numbers, which run on over the change
(`sd_next.StrayFilter`): a packet, an end mark or a reply of the recording before that
comes late is dropped.

**The file can be had at once and the session kept** (`async_sd_finish`), when the next
recording is not known yet:

```python
await session.async_sd_finish(hold_s=20)  # /tmp/1.ts is complete
hand_on("/tmp/1.ts")
...
if session.can_play_next:  # up to 20 s later
    await session.async_sd_play_next(second, output_path="/tmp/2.ts")
```

It finishes the file as `stop()` would; a recording that is still playing is stopped at
the camera first (PLAY_STOP). The session then stays up with nothing playing: `is_alive`,
`can_play_next` and `playback_ended` are True, pause, resume and seek give None, and what
the camera still sends is dropped. After `hold_s` (10 s by default), or when the camera
has not answered for 8 s, it stops itself. `async_sd_play_next` goes on from there or, if
it comes too late, raises `AidotSdPlaybackUnavailable`. `stop()` leaves the finished file
alone. Neither a second call nor its `hold_s` changes anything.

How long a session waits for its next recording is up to this side. In the A001513's
firmware (V3.01.03) the play threads of a session look for a new command every 0.5 s
after a recording's end, with no time limit, and only a missing heartbeat ends the
session, after 20 s; the bridge sends one every 10 s (the A001064 has the same check).
PLAY_STOP leaves a session in the state its recording's end does. Without
`async_sd_finish`, ffmpeg ends the file, and the session with it, when nothing has come for 30 s, or
10 s from a battery camera (`AIDOT_SERVE_INPUT_TIMEOUT_S`), as it always has.
A waiting session holds the camera's media slot. Going back to the live view is not part
of this: a playback's session would get it as H.265.

DTLS cameras (A000088) play one recording a session: `can_play_next` is False there.

**The whole clip is served, from its first frame.** Two things had cut the
opening seconds, both now off for playback only: the serve is launched on the
first video packet, and the camera starts the clip the moment PLAY_START lands,
so the bridge holds what it forwards until the serve is listening; and the
serve's `-fflags nobuffer` discards what ffmpeg reads while probing the input,
which at 2560x1440 H265 was the clip's first ~3 s. With both, the first served
frame matches the camera's own first frame in the same session (including the
~2 s the camera sends from before the record's listed time). If the hold
fills before the serve listens (4000 packets, far beyond the few seconds it
normally spans), the overflow is dropped and a warning says the clip has a
gap. The bridge also forwards each RTP packet of a playback once (by SSRC and
sequence number): a host that reaches the camera by two routes received every
audio packet twice and video packets up to six times (reference box,
2026-10-28), and the copied G.711 then ran twice as long as the picture
(rc64). Since 1.5.8 the bridge drops such copies earlier, before decryption,
for live sessions too (see "Media that arrives twice" under Connection
reliability (SDES / battery)). The recordings themselves have short holes in
both tracks near their start (0.4-0.7 s, at the same offsets on every play).

**A playback must not ask for a keyframe** (RTCP PLI). A camera playing a
recording answers by leaving out everything, picture and sound, up to its next
keyframe. In the A001513's firmware a request sets a flag, and
`webrtc_input_frame` sends nothing but a keyframe while it is set; a session is
created with it set, so it starts on a keyframe unasked. Until 1.8.0 a playback
asked at 0, 1.5, 3.5 and 6.5 s and then every 30 s: an A001064's night clip came
with 255 of 301 pictures and an A001513's 15 s clip with 115 of 222, with no
packet lost (2026-12-26). What this guide called a night recording's single first
keyframe, 4 s before the rest, was that.

An A000088 sends a recording's last frame twice under a new
timestamp; the H265 assembler skips the copy. Its recording's H265 is taken raw
before aiortc routes it, so aiortc never asks for a lost packet; the tap sends
the NACK itself and holds packets up to 300 ms so the resend goes back in
place. Three plays with it had every frame whole (both 1.0.0rc67).

**A recording made at a lower frame rate is sent faster than it plays.** The
camera stamps and paces a recording at its live frame rate (20 fps on the
A001064), whatever it was recorded at: a night recording at 5 fps went out
four times too fast, its 60 s in 15 s, and the sound - sent in real time -
stopped with the last frame, about 15 s in (2026-10-29). Once the offer names
transport-cc and rtp-stream-id, as the vendor app's does, every packet carries
an RTP header extension (id 4 here): a 2-byte playback channel, a flag byte
(0xf0), and the frame's time in the recording in Unix milliseconds; all ones
marks the end of the recording. The library reads it off each packet (it is in
the clear under SRTP) and moves the written `.ts` onto that clock when the
session stops; `playback_ended` reports the end mark (1.0.0rc65).

**Such a clip's sound is had by going back for it** (`whole_sound=True` with a
`.ts` `output_path`, since 1.7.0). In one pass only its first quarter is sent.
A seek starts picture and sound again: over 38 of them on an A001064
(2026-12-24, 60 s clips) the picture landed on the last keyframe at or before
the time asked for (one every 4 s) and the sound started 2.05-2.09 s after that
keyframe. Once the camera has reached the end it ignores a seek. So each time
the picture comes within 3.5 s of the length the camera gave, the session seeks
to the last keyframe whose sound joins what it has, and the bridge passes on only
what no earlier pass brought (`PlaybackClock.stitch`). Two such clips came with 44.5
and 48.7 s of sound after eight and nine seeks, 59 and 70 s after the open.
Passes near the end bring less and less and leave short holes there. The first
2 s have no sound either way (4-8 s before 1.8.0, when the requests cut into it).
`gathering_sound` on the session is True meanwhile, and `playback_ended` only
once it is done. Without `whole_sound` a playback is as before. Pacing the
camera instead was tried without effect (transport-cc feedback, a REMB cap, the
iOS client class; CHANGELOG 1.0.0rc65 and rc66).

**The `.ts` of a recording played back over SDES carries the G.711 audio as an
unlabelled data stream**, not an audio track, so a player sees video only. A
caller converting the file must rebuild the A-law from that stream by
timestamp, with silence in its holes: copying the bytes straight through left
the sound 1.2 s ahead of the picture over a 25 s clip (A001064, 2026-10-27).
A live recording to `.ts` carries AAC on either transport - over SDES the
bridge encodes it, as it does for MP4 and MOV - so only playback, whose audio
timing that data stream holds, is left in this shape, unless it is opened with
`growing=True`.

**A recording can be watched while it is written** (`growing=True` with a `.ts`
`output_path`, since 1.8.0). Otherwise an SDES recording's file is put on its
own clock only when the session stops. With `growing` the bridge stamps every
packet with its recording time on the way to ffmpeg (`RecordingFeed`), and
ffmpeg encodes the sound and puts it beside its picture as it comes, silence
where there is none, up to the end of the last picture. The file is only ever
added to, and can be read from the start at any time. A recording's sound is sent in real time, by day and by
night, so the file grows about as fast as it plays. On an A001064 (2026-12-25)
a daytime clip of 60 s was written about 3 s behind real time throughout, and a
night clip, for whose sound the session goes back, never more than 6 s behind;
both could be read from 6 s after the open on. A recording the camera
sends without any sound gets silence once none has come for 4 s. A DTLS camera's
file is like that already.

## Local (LAN-direct) streaming

The camera **media is peer-to-peer**: when the client and the camera are on the
same network, WebRTC ICE nominates the camera's LAN host candidate and the
DTLS-SRTP / SDES-SRTP video flows **directly to the camera's LAN IP** - it does
not traverse the internet or a cloud media relay. This was verified by
packet-capturing the official AiDot app, which streams these cameras the same way
(STUN/ICE + media straight to `192.168.x.y` camera addresses).

The cloud is used **only for signaling**: MQTT to exchange the SDP offer/answer
and ICE candidates, plus STUN/TURN for rendezvous. In normal same-LAN operation
the bandwidth-heavy media therefore stays on the LAN.

> These cameras stream over **WebRTC**, not TUTK IOTC P2P. The TUTK scaffolding in
> the library is unused for streaming - which is also why `getP2pId` returns null
> (there is no TUTK UID to fetch for a WebRTC-streamed camera).

## Known limitations

- **No fully-offline mode.** The cameras expose no local signaling API (and no
  RTSP/ONVIF/HTTP), so establishing a stream still needs the cloud signaling path
  (MQTT + STUN/TURN). Only the *media* is LAN-direct; the *handshake* is not.
- **Connect is per-attempt probabilistic** for DTLS cameras; rely on retries (the
  high-port nomination fix substantially raises the per-attempt rate).
- **The A001064 (PTZ) streams at about 2.2 Mbps, about 24% above the AiDot
  app** (measured from a capture of the app on the same camera: about 1796 Kbps
  on HD, 866 Kbps on SD). The app watches the H.265 main stream, whose rate its
  SD setting halves; a normal view here is the H.264 sub stream, which that
  command does not touch. An H.265 session costs about half an H.264 one
  (766-774 against 1597-1685 Kbps over ten sessions), and `sdes_main_stream`
  asks for it, but browser support for HEVC over Media Source Extensions is far
  narrower than for H.264. Narrowing the offer to H.265 gets no video at all
  (see `AIDOT_SDES_VIDEO_PT`).

## Choosing a video decoder

Only one place in this library decodes video: the drain that keeps ffmpeg
consuming SRTP while proving the stream is usable. Serving, publishing and
recording are all `-c copy` and decode nothing, so a decoder choice cannot help
them and is not applied there.

The drain decodes deliberately, and that must not be "optimised" away. Decoding
is what distinguishes media arriving from media that can be turned into
pictures. A copy-only check demuxes perfectly happily while every frame is
undecodable, which is exactly how one camera looked healthy for two days while
showing a black picture.

`camera/hwaccel.py` picks the decoder by proving candidates rather than reading
a list. `ffmpeg -decoders` reports what the binary was compiled with, not what
the machine can run: a Raspberry Pi 4 advertises `h264_cuvid` with no Nvidia
hardware present, and advertises `h264_v4l2m2m` while failing to open it even
with `/dev/video10` present. Two forms are tried, and they are not
interchangeable:

    ["-c:v", "<name>"]        a named decoder, e.g. h264_v4l2m2m
    ["-hwaccel", "<method>"]  an acceleration method, e.g. videotoolbox

VideoToolbox and VAAPI expose no decoder at all - ffmpeg lists both as
*encoders* - so naming them with `-c:v` can never work. Each form is looked up
in the list that describes it. Both are input options and must precede `-i`;
after `-i`, ffmpeg reads `-c:v` as an encoder.

A candidate must produce frames, not merely exit cleanly, or a decoder that
consumes the stream and emits nothing would qualify - the black-picture failure
again.

Hardware is not assumed faster. On an Apple M1, VideoToolbox decodes H.264 about
three times slower than software, measured through the same `-f null` pipeline
used in production. Candidates are ranked by measured time, so software wins
where it deserves to.

Cost is kept off the hot paths. `warm_decoder_cache()` probes on a daemon thread
and is idempotent; `cached_decoder()` is the event-loop-safe reader and returns
None for "not measured yet", which simply means ffmpeg chooses as it always did.
Candidates the machine plainly cannot host are ruled out by a device check
before anything is spawned, and if none survive, no sample is even encoded -
that case answers in about three milliseconds. Only H.264 is measured, because
only H.264 is ingested.

## Environment variables

The public ones are in the
[README](../README.md#environment-variables); every other `AIDOT_*` variable is
in [`ENVIRONMENT.md`](ENVIRONMENT.md).
