# Changelog

All notable changes to `python-aidot-cameras` are documented here. The format is
based on [Keep a Changelog](https://keepachangelog.com/), and this project uses
date-less, incrementing versions published to PyPI via GitHub Releases.

## [Unreleased]

## [1.14.0]

**What you will notice:** lights behind a BLE-mesh hub can be controlled.

### Added
- **Lights behind a BLE-mesh hub** (`aidot_cameras.ble_gateway`). A light that is reached through
  a `BleMesh_Hub` has no address and no key of its own, so the account list left it out and
  nothing could switch it. `async_get_all_device()` now returns the records it left out beside
  the list, as `skipped_devices`; `mesh_light_records(data["device_list"], data["skipped_devices"])`
  pairs each such light with its hub, and `BleMeshGatewayClient` switches it, dims it and sets its
  colour through the hub on the local network, the way the vendor's app does. One connection per
  hub is held
  open with a heartbeat: the hub acks a command at once and the light's own confirmation follows
  as a frame of its own, up to a minute later for a sleeping solar light, and a light that
  changes by itself is reported the same way. The hub allows one connection, so after it ends
  ours (the phone app logged in) it is taken back only after 30 s, longer each time, while a
  command always connects at once. After each connect, and when no confirmation came 45 s after
  an ack, the light itself is asked for its state; the cloud's record of it is often old and
  does not override what the light said. A late answer from before a command does not undo it.
  A command the hub did not take raises `BleMeshError`.
  Tried on an LK.Mini_hub.A000026 with an LK.A001831.
  `device_list` itself is what it was before: a consumer has to ask for these lights.
  This is carried for upstream (see `docs/UPSTREAM.md`) and not on the API-stability table.

## [1.13.1]

**What you will notice:** a talk to an A001064 or A001513 on a weak link has fewer holes.

### Changed
- A talk to an A001064 or A001513 sends each packet twice, the copy 40 ms after the first.
  With every tenth packet lost, an A001513 played 1.6 to 2.1 s of a 2.5 s tone before, and
  2.4 to 2.5 s now. About 11 kB/s more while talking; `AIDOT_SDES_TALK_TWICE=0` switches it
  off.

### Fixed
- A recording of an A001064 or A001513 into a file (`output_path`) had minutes of silence after
  its end, 166 s of sound for 25 s of picture: ffmpeg went on writing the silence under the
  camera's sound once the camera had ended the stream.

## [1.13.0]

**What you will notice:** the picture of an A000088 comes 0.6 s sooner.

### Changed
- The DTLS handshake exchanges its keys on P-256. An A000088 lists P-521 first and OpenSSL
  followed that: 0.77 s for the handshake, now 0.48 s. The camera's certificate is checked as
  before.
- An A000088 is asked for its picture as soon as the data channel is open, not 0.3 s later.
- Requests that only read recordings from the cloud share the open connections of the session
  given to `AidotClient`: 0.14 s in place of 0.18 s each. One that the cloud had closed in
  the meantime is made again, once.
- A camera that go2rtc 1.11.0 pulls from the library's own `http://` serve has about 9 s to
  start, not 5. Cameras published over RTSP, the usual way, are not concerned.

### Removed
- **The reopen of a camera that sent H.265 against an H.264 pin**, with its setting
  `AIDOT_PINNED_CODEC_RETRIES`. Its cause was a peer id of ours, right since September 2026,
  and none of 106 opens needed it. Such a session is now served as it came, with a warning.
  `AidotCameraWrongCodec` stays importable but is no longer raised.

## [1.12.0]

**What you will notice:** nothing by itself; the Home Assistant integration searches
recordings faster with it.

### Added
- `async_get_cloud_recordings` lists several cameras of an account together (`device_ids`), and
  only events of the kinds in `event_codes`, as the app does. The server does both.

## [1.11.1]

**What you will notice:** a setting is done as soon as the camera answers, and a light that
is off no longer shines for 8 s when its brightness is changed.

### Fixed
- **Every SD card recording played as a growing file left a warning in the log**, ffmpeg's
  "Timestamps are unset in a packet". The first picture is now written with its time; the
  file's timing is as before.
- **A closed view of an A000088 could go on in the camera for up to 20 s**, with its
  viewer place taken, when one packet was lost: of the two that end a session only one
  was sent once the view had run for 1.5 s. Both are sent now. With that one alone a camera
  stopped within 0.5 s, ten times of ten; told nothing it went on for 17 s.
- **A setting or a question took 8 s to return** also when the camera had answered at once,
  and the light that a new brightness lights stayed on as long. The camera's answer ends the
  wait now: questions to an A000088 and an A001064 took 0.1 to 1.1 s.

### Added
- **`AIDOT_SDES_TALK_TWICE`**, off by default and not tried on a camera yet: every packet
  of a talk to an SDES camera (A001064, A001513) is sent twice, 40 ms apart. A single
  lost one can silence the camera for up to a second.

## [1.11.0]

**What you will notice:** nothing by itself. A program can now draw privacy and detection
zones, and change how a battery camera saves its battery.

Changes on a default path: a battery camera that reports a flat battery is no longer woken
again and again by a stream that is kept open, and a change of a detection type, the
automatic siren or sound detection wakes a battery camera first. Setting the light's
brightness no longer leaves the light on.

### Added
- **Privacy zones**, the parts of the picture a camera blacks out: `async_get_privacy_zones`,
  `async_set_privacy_zones`, with `aidot_cameras.camera.zones.Zone`. Reading them uncovers
  the picture on every model, so the library sets them again at once; do not poll it.
  It does so also when the caller is cancelled, sends them twice to a camera that does
  not confirm them, and warns in the log when the cover may be off.
- **`async_confirm_device_action`**: True, False or None for what the camera itself answered.
- **Detection zones**, where a camera looks for people, pets and vehicles:
  `async_get_detection_zones`, `async_set_detection_zones`.
- **Battery settings of an A001513**: `async_set_battery_mode` ("custom", "saver" or
  "standard"), `async_set_clip_length`, `async_set_clip_pause`, and `battery_mode`,
  `clip_length`, `clip_pause` and `battery_flat` on its status. "saver" switches motion
  detection off below 20 % and on again from 51 %.
- **What goes on the SD card**: `card_recording` and `async_set_card_recording`, "events" or
  "continuous".

### Fixed
- **Setting the light's brightness turned the light on**, and it read "off". The camera
  lights it to show the level; `async_set_light_brightness` puts it out again unless it
  was on or is switched on meanwhile.
- **Changing a detection type, the automatic siren or sound detection of a battery camera
  that is asleep** did nothing: the change starts with a question that did not wake it.
- **Changing a detection type with detection zones set in the app** sends the zones back
  as the app writes them. The firmware reads a corner that is not text as an address.
- **A battery camera whose battery is flat** is opened once for a view and then left for
  the offline pause, not woken after every failure: only charging wakes it.

## [1.10.0]

**What you will notice:** card recordings of a PTZ (A001064) or battery camera (A001513)
can be played one after another without connecting to the camera again for each.

Nothing changes on a default path: a program that opens a session for each recording
gets what it got.

### Added
- **The next SD card recording without a new connection**, on an A001064 or A001513:
  `async_sd_play_next(record, output_path=...)` on the session that is playing one into a
  file. The first packet of the next recording came 0.35 to 0.38 s after the command, where
  a new session took 3.3 to 5.6 s. The file of the recording before is finished as `stop()`
  would, whether it had ended or not. `can_play_next` says whether the session can take
  one: always False on an A000088, and once nothing has come for 30 s (10 s from a battery
  camera), when the session ends as before. See docs/CAMERAS.md.
- **A played recording's file complete at once, with the session kept for another**:
  `async_sd_finish(hold_s=10)` finishes the file as `stop()` would and leaves the session
  up with nothing playing. It stops itself after `hold_s` seconds without an
  `async_sd_play_next`, or when the camera goes away.

## [1.9.2]

**What you will notice:** a light turned on by hand no longer ends its automation, a talk
the camera does not play is reported as failed, and the PTZ (A001064) should play one
without breaks. What a camera reports keeps coming after a login elsewhere.

Changes on a default path: talk on all three models starts only on the camera's own word
that its speaker is open (read in the firmware of the A000088, A001064 and A001513).

### Fixed
- **A light turned on by hand switched "light up when someone appears" off for good.**
  `async_set_floodlight` set that automation to off first and nothing set it back. The
  cameras do not need it (their firmware, and lamps of an A000088 and an A001513).
  If it is off on your camera and you want it, switch it on once more.
- **A camera could still be "busy" after a restart or crash.** The id it knows us by was
  kept for the installation (1.9.0) only with `AIDOT_MQTT_CONFIG2`, which is off by
  default. It is kept for every installation now.
- **What a camera reports by itself stopped coming after another login on the account**,
  such as the phone app's: the watches (`async_watch_attributes`, `async_watch_events`,
  `async_watch_unbind`) were on the connection that login ended. They move to the next
  one, which is now also asked for without waiting for a command, and one started before
  there is a connection begins with it.
- **A camera switched in the app within a minute of being switched here** was taken for
  what it was before, for the rest of that minute.
- **A refused or unanswered talk came back as a talk that ran.** The camera's answer to
  `SPEAKERSTART` says whether its speaker opened, and until it did the camera drops the
  sound. Every answer, and none, counted as success. Now `async_start_talk` and
  `async_speak` return False when another viewer is talking (after asking once more), when
  the camera could not start its speaker, when the command could not be sent, and when no
  answer came within 5 s. What the camera answered is one INFO line a talk.
- **A speaker command lost on the way to an A001064 or A001513 is sent again**, after each
  second without an answer. It also held back every later command of that session.
- **The first words of a talk with an A001064 or A001513 could go to a speaker that was
  not open yet**: the sound now starts with the camera's answer, 0.01 to 0.9 s after the
  command.
- A talk stopped or cancelled while the camera's answer is awaited ends at once. A clip
  that ends just as the next talk begins no longer ends that one as well.
- **Breaks of about 0.1 s in a talk through an A001064**: its player sleeps that long
  whenever its buffer runs empty, and it was given nothing in reserve. It now gets 250 ms of
  silence at once before the first word, and as much after the last one before the speaker
  is closed. The other models are talked to as before.
- **The first view after another login of the account could fail**: the wake of a battery
  camera, the ICE servers and the device user info are now asked for once more with a
  renewed sign-in, like every other cloud request. A view that opens waits at most 8 s
  for the renewal, and several requests refused together renew it once.
- **A setting changed as a battery camera's view closes could be lost**: the camera goes
  to sleep within seconds of the close, before the setting reaches it. A setting it does
  not answer is now sent once more after another wake, unless it has been changed again
  meanwhile; the light is not. Such a call can take about 30 s; still without an answer
  it is reported as sent, as before.
- The first seconds of an H.264 card recording could be missing on an M3 Pro (A000088):
  a playback no longer asks the camera for a keyframe.
- `async_get_sd_thumbnails` with more than 20 recordings got no picture at all: a camera
  does not answer a request for more. The library now asks for 20 at a time.

### Changed
- An A001064 or A001513 is sent no silence between talks any more: the camera drops it, and
  the vendor's app sends none. Inside a talk it is sent as before, and for half a second
  after it.
- `AidotNoWebrtcAnswer` on an M3 Pro (A000088) names the reasons for which that camera
  does not answer at all: switched off, set to H.265 only, or this host's clock went back.
- `livePlayResp -50019` is no longer called "not ready" or "waking" in logs and docs: it
  says that the camera is awake and has no offer yet. Nothing else changes.
- The docs say that a paused card recording makes up for the pause in a rush.

### Deprecated
- `AIDOT_SDES_TALK_FILL` is accepted and ignored, with one warning.

## [1.9.1]

**What you will notice:** a stop ends a held pan at once, and an M3 Pro (A000088) no longer
offers a package detection it does not keep.

### Added
- `async_get_sd_recordings(continuous_days=...)`: the recordings made round the clock
  over a shorter span than the events, in one listing. `continuous_answered` in the
  result says whether the camera answered for them.

### Fixed
- **A stop during `async_ptz_hold` did not stop the camera**: the hold's next repeat, a
  fifth of a second later, turned it on again for the rest of its time. Any PTZ command
  now ends a hold that is running.
- **Package detection is no longer reported or set on an A000088**: it answers with the
  setting and accepts a change, and keeps neither. `has_package_detection` says whether a
  camera does.
- The goodbye that ends a session could be garbled when it was encrypted in the same
  moment as a request for a lost packet.

### Changed
- When an SDES camera's media stops during a live view, the start message is no longer
  sent again: the camera ignored it. The log says once that media stopped and once that
  it resumed.
- No RTCP receiver report is sent to SDES cameras: it was under the wrong key and dropped.

### Deprecated
- `AIDOT_SDES_STALL_NUDGE_AFTER_S` is accepted and ignored, with one warning.

## [1.9.0]

**What you will notice:** a view that is closed ends in the camera at once and not 18 s
later, night vision "on" means night, and alarms, settings and the siren follow what the
camera itself says. The PTZ and the battery camera can show their full resolution.

Changes on a default path: every session with an A001064 or A001513 ends with an RTCP
BYE, each attempt to open one has its own peer id, and the first part of that id is kept
for the installation. Tried on an A001064 and an A001513 (2026-12-26): 18 s of video sent
after a close before, less than half a second now.

### Added
- **Full-resolution live view of the PTZ and the battery camera (A001064, A001513),
  off by default**: `sdes_main_stream = True` on the camera, or
  `AIDOT_SDES_MAIN_STREAM=1`. The picture is then the H.265 the card records
  (2560x1440 and 2560x1920) instead of 1280x720 and 1280x960. It needs ffmpeg and a
  player that can show H.265; there is no in-sync HLS for it. Tried on an
  A001064 and an A001513 (2026-12-26): five of five views at those sizes, without a
  decoding error. Ignored with a warning on an A000088.
- **`live_play_at_connect` / `AIDOT_LIVE_PLAY_AT_CONNECT`**, off by default: the camera
  starts the picture as it connects instead of waiting to be told. On an A001064 the
  first data came 1.1 s sooner (5.1 s against 6.2 s, three views each, 2026-12-26).
- **`async_watch_attributes(callback)`**: what a camera reports by itself
  (`setDevAttrNotif` on its own topic) goes into `status` as it arrives: a setting
  changed in the app, the siren starting and stopping, all of a battery camera's
  properties at each wake. Until now all of it waited for the next cloud poll, and
  the end of the siren was never seen. `async_stop_watching_attributes()` ends it.
- **`async_ptz_hold(direction, seconds)`**: the PTZ pans on for as long as asked, the way
  the app's button does. One `async_ptz_move` is one small step.
- **`async_set_picture_flipped`** for a camera mounted upside down,
  **`async_set_auto_light_duration`** (30, 60 or 90 s; A001064), a `duration` for
  `async_set_siren`, and night vision `"color"` on the A001064
  (`has_color_night_vision`).
- **Recordings a camera makes round the clock can be listed**:
  `async_get_sd_recordings(continuous=True)`. Until now the card of a camera set to
  record continuously looked almost empty, as its list of events leaves them out.
  They are about 1440 a day, so nothing changes for a caller that does not ask; each
  has the new field `continuous` set. Read in the firmware of all three models, not
  yet tried on a camera that records continuously.
- **`status.sd_card_state`**, and `state` from `async_get_sd_card_info()`: `ok`,
  `none`, `needs_format` or `incompatible`. From the vendor's app and the A001513
  firmware; the last two have not been seen from a camera yet.
- **`has_power_switch`** on a camera client, and `power_switch` in the model table.

### Changed
- **A battery camera's motion event comes sooner.** The camera says that it is awake;
  `async_watch_events` now calls back when that begins, and once more 12 s later,
  rather than leaving the event to the next poll (30 s). Read in the A001513 firmware.
- **`async_set_power` returns False on an A001513**, with a warning and nothing sent,
  and `status.powered` stays None. The firmware accepts `TurnOnOff`, answers that all
  is well and does nothing (V3.01.03), so a camera that had been "switched off" went
  on recording, while the library stopped serving its streams.
- `status.siren` follows a command only when the command went out.
- **A setting or command the camera refuses returns False.** It was logged and reported
  as done.
- **The speaker volume has the five steps the cameras have.** 0-100 is still what
  `async_set_speaker_volume` takes and `status.speaker_volume` shows, to the nearest 25.
  Numbers went out as they were, and a camera plays anything above 4 at its middle
  step (an A001513 at its loudest), so 5 and 100 sounded the same.
- **`async_delete_sd_recordings` returns True only when the recordings are gone.** It
  lists the card again after the delete: False when one is still there, None when that
  cannot be told. Until now True was the camera's answer, which is the same whether or
  not it deleted anything. It takes the time of a short listing longer.
- **`sd_card_present`, and `present` from `async_get_sd_card_info()`, are True for a
  card that is in the slot but cannot be used.** A card that needs formatting was
  reported as no card. Look at the state to know whether it can be used.
- **`async_set_resolution` returns False on a normal live view of an A001513**, with a
  warning and nothing sent. By its firmware the camera would move the viewer to an
  H.265 stream that view cannot be sent, and the picture would stop.
- The docs said an A001064 picks H.264 or H.265 by itself. It does not: our own peer id
  decided it, by a digit that was random until September.

### Fixed
- **Night vision "on" and "off" were swapped**, on every model. The cameras take 1 for
  the day picture and 2 for the night picture. "On" now forces night vision (black and
  white, infrared light) and "off" the day picture, and a reported value is read the
  same way.
- **"All sound" was read as on whatever it was, and writing it either way switched it
  off and its level to 0.** It is an object with a switch and a level, not a flag. The
  level is now kept.
- **A closed view of a PTZ or battery camera went on for up to 20 s in the camera**,
  with its viewer place taken and a battery camera awake. The session is now ended
  with an RTCP BYE, which is what these cameras end one on.
- **A retry after an open that connected but brought no video could not work** while the
  camera still had the first session: it drops an offer under a peer id it knows,
  without a word. Each attempt now has an id of its own.
- **A camera could be "busy" right after a restart or crash** of Home Assistant, held by
  the session from before it. The id a camera knows us by is now kept for the
  installation, so it ends that session itself at the next open.
- **A delete of more than 255 recordings at once left some or all of them on the
  card**: the camera counts them in one byte (read in firmware). It is now sent in
  parts.

## [1.8.1]

**Check your cameras:** if motion detection was ever switched on through this library
(or Home Assistant), the camera may have it off. Switch it on once more with this
version, and look at the setting in the AiDot app.

### Fixed
- **Switching motion detection on switched it off**, on every model.
  `async_set_motion_detection(True)` sent the text `"1"`. The cameras read a number
  and take any text for 0. For up to 5 minutes the state read "on", until the cloud's
  copy arrived. Switching it off always worked. It is the only setting that was sent
  as text; found by reading the firmware of all three models.

## [1.8.0]

**What you will notice:** recordings off the card of a PTZ or battery camera have
all of their picture: until now it stood still for up to 4 s, several times in
the first half minute. A recording can also be watched while it is being fetched,
which Home Assistant uses to start it within seconds instead of after a minute.

Changes on a default path: a card recording of an SDES camera (A001513, A001064)
is played without asking the camera for keyframes. `growing` has to be asked
for. One setting is retired.

### Fixed
- **A card recording lost pictures to our own keyframe requests.** A playback
  asked the camera for a keyframe at 0, 1.5, 3.5 and 6.5 s, and then every 30 s.
  A camera playing a recording answers by leaving out everything up to its next
  keyframe. Without one packet lost, an A001064's 60 s night clip came with 255 of
  its 301 pictures and stood still for 1.6 to 4 s after each request, a day clip
  lacked its first second, and an A001513's 15 s clip came with 115 of 222
  pictures and as much less of its sound. No session asks any more (live ones
  stopped in 1.5.9), and every picture comes: 4 of 4 night clips, and 14 of 14
  fetches of a battery camera's clips. A recording starts on a keyframe without
  being asked, and seeks land as before.

### Added
- **A card recording can be watched while it is fetched.**
  `async_open_sd_playback(..., growing=True)` with a `.ts` target writes a file
  that can be read from the start at any time: picture and AAC sound side by side
  on the recording's own clock, where an SDES camera's file was put on it only
  at the end and its sound was a data stream no player reads. On an A001064 a
  60 s clip could be read from 6 s after the open on, and from then grew about as
  fast as it plays, by day and by night. Its sound lasts as long as its picture,
  with silence where the camera sent none. Without `growing` the file is as
  before. A DTLS camera's (A000088) always was like that.

### Changed
- **`AIDOT_SDES_NACK` is retired.** It is still accepted, does nothing, and logs
  one warning. Lost video packets of a battery or PTZ camera are always asked
  for again, as they have been by default since 1.0. It was kept while an
  A001513's loss was unexplained; that was found and mended in 1.7.0, and in one
  session on a weak link 217 of 225 lost packets came back.
- `AIDOT_SDES_TALK_FILL` stays, to be looked at again for 1.9: comparing its two
  ways on an A001064 takes a test with sound, which has not been made.

## [1.7.0]

**What you will notice:** a battery camera on weak Wi-Fi shows its first picture
whole and a little sooner. Night recordings off a PTZ camera's card can be played
with most of their sound, and an M3 Pro that connects without a picture is asked
again after 8 s, not a minute.

Changes on a default path: on SDES cameras (A001513, A001064) how lost packets
are asked for and waited for in the first seconds, and that media is held until
the publisher listens; on DTLS cameras (A000088) how soon a lost handshake
packet and a session without media are tried again; on every model that an answer
meant for another client is ignored. `whole_sound` has to be asked for.

### Fixed
- **An A000088 session that never sends anything no longer costs a viewer
  about 55 s.** Now and then the camera connects and sends neither picture nor
  sound (2 of 111 sessions in two days of one Home Assistant's log). The library
  waited for the camera to close it, 21 s after connect, and then 30 s more as
  after any failed session. It now ends a session that has brought no packet in
  8 s and opens the next one 15 s after the first began, so the picture should
  be there about 18 s after the view was opened. Healthy sessions in that log
  had their first picture within 3.8 s. This applies to the first such session
  in a row; a camera that does it again is paced as before. The stream is also
  no longer reported ready while nothing has arrived. The log line says what
  became of the data channel. On an A000088 made to reopen 117 times it came 13
  times, and the next open followed at once; the camera had stopped answering in
  the middle of the data channel handshake, and why is not known.
- **An A000088's picture is not held up for 3 s by one lost packet.** The camera
  sends nothing before the data channel handshake is done, and a lost packet of
  it was repeated after 3 s; 13 of 111 sessions in that log started 3 s late. It
  is repeated after 1 s now, as RFC 9260 has it. On the camera made to reopen,
  six of 50 starts were 3 to 6 s late before, and three of 67 about 1 s now.
- **A night recording off an A001064's card comes with its sound.** The camera
  sends such a recording four times faster than it was made and its sound in
  real time, and stops when the picture has run out: a quarter of the sound came
  through. `async_open_sd_playback(..., whole_sound=True)` with a `.ts` target
  goes back for the rest, and passes on only what is new. Two 60 s
  recordings on an A001064 (2026-12-24) came with 44.5 and 48.7 s of sound,
  where a single pass brought 12 to 14. It takes 60 to 70 s, about as long as a
  daytime recording, where it took 15 s; a recording sent in real time is fetched
  as before. The first 2 to 8 s stay
  without sound, as the camera sends none there, and there are short gaps in the
  last 10 s. `session.gathering_sound` is True meanwhile.
- **A played SD recording's file is finished when the session is stopped.**
  ffmpeg takes a stop only at the next packet, and after a recording's end there
  is none: it was killed 5 s later and lost what it still held. It is told that
  its input is over now (an RTCP BYE), for every playback off an SDES camera's
  card, and stopping takes about 1 s in place of 6.
- **A battery camera's first picture survives a hole in its opening burst.** An
  A001513 normally shows a picture 6 to 8 s after it is opened, and now and then
  took about 14 s: part of the first keyframe was missing, so the viewer waited
  for another. In the log each of those opens asked the camera for exactly 17
  lost packets. That was a limit of ours, not the loss, and four things kept a
  wide gap from being repaired. All SDES cameras (battery, PTZ) are affected:
  - One request named 17 packets at most, so of a gap of 200 many answers came
    after the publisher had stopped waiting (205 and 213 `late` in two such
    sessions). A gap of more than 250 was not asked for at all. Now all of it
    is asked for at once, and not again while its answers can still be on
    their way.
  - A resent packet more than 127 behind the newest was refused by our own
    SRTP session, whose window was the default 128, and went into the picture
    still encrypted. The window is 4096 now.
  - The publisher waited 0.5 s for a gap, and not even that once 500 packets
    were queued behind it, which the burst alone can be. In the first 3 s of
    video it now waits up to 1.5 s.
  - The publisher binds its ports on the first video packet, 9 to 105 ms after
    it in all 47 opens of the log, and what came in between was lost without a
    trace on every open. The bridge now holds it.

  On an A001513 with a weak link, opened cold in turn with 1.6.0 and with this
  (2026-12-24): the first keyframe reached the viewer damaged in 6 of 6 opens
  before and in none of 12 now, all 48 lost packets came back, and the picture was
  there after 5.8 s in place of 6.5 s (medians). Gaps of 200 and 400 packets were
  tried on loopback only, where they are published whole. Where the packets are
  lost is not changed: another A001513, on the same code and the same evening,
  lost next to none, so it is that camera's link.

### Added
- **A session that lost video packets says how many**, how many came after
  asking and how many were given up, in one line as it ends.
- **A camera's answer to another client is no longer taken for ours.** Two
  clients on one AiDot account get a camera's answers on the same topic, and an
  open took any that named its camera. It now refuses a `webrtcResp`, an ICE
  candidate or a `livePlayResp` that names another open's peer id, on SDES and
  DTLS cameras alike, and says so once per open at INFO. That covers a late
  answer to an earlier open of our own, and another client's "camera is full",
  which used to end our open. An answer with no peer id, or one that cannot be
  read, is taken as before. Tested against the fake camera; two clients on one
  real account have not been tried.

### Changed
- **`AIDOT_SDES_DEDUP` is retired.** It is still accepted, does nothing, and
  logs one warning. The SDES bridge always drops a packet that arrives twice,
  as it has by default since 1.5.8. The second copy cannot be decrypted, so all
  `0` could do was put bytes nothing can play into the stream. Nothing sent to
  the camera changes.
- **The other three settings due for review at 1.7 stay.** `AIDOT_DTLS_PIN_LEARN`
  is not an escape hatch any more but a deployment setting, with no review date:
  whether a camera's certificate is learned and pinned is a security choice, and
  `0` still streams a camera whose certificate changed, for a host that cannot
  call `forget_dtls_pin()`. `AIDOT_SDES_NACK` and
  `AIDOT_SDES_TALK_FILL` change what the camera is sent and are each the
  comparison for something not yet explained: the packets a battery A001513
  loses at the start of a cold open, and the 0.1 s breaks in a tone played by an
  A001064. Both come up again at 1.8.

## [1.6.0]

**What you will notice:** an A000088 that dropped out about 20 s into a view,
again and again, no longer does. When one does reopen its session, the picture
is away for about 3 s in place of 5, and a view that used to freeze goes on.

Changes on a default path, all on DTLS cameras (A000088): which network path is
confirmed to the camera, and the publish that stays connected between two of
its sessions. Battery and PTZ cameras stream as before when published over
`rtsp://`, as Home Assistant does; their `http://` serve changes (below).
Fourteen settings are retired: if you set `AIDOT_*` variables, read that entry.

### Fixed
- **An A000088 no longer hangs up 20 s into a view because it was not told which
  network path was in use.** When the camera also offers an address that never
  answers and that address has the highest port, the library streamed on the one
  that works without ever confirming it, and the camera closed the session 19.5
  s after connect. The library now confirms the path in use every 4 to 6 s.
  Measured on 2026-12-24 on three A000088, one of which offers such addresses,
  with the old and the new behaviour in turn: of 48 sessions with the old one 13
  were on an unconfirmed path, and all 13 were closed; of 45 with the new one
  none was, 12 of them on a path the old one would have left unconfirmed. How
  often the heartbeat is sent made no difference.
- **A DTLS camera that reopens its session no longer costs a viewer 5 s, or
  the stream.** Each camera session published to go2rtc anew, and go2rtc
  (1.9.14 and 1.9.15) neither moves a stream's readers to the new publisher nor
  closes them. Home Assistant's own go2rtc, reading the stream from another
  one, sat out its 5 s read timeout before it dialled again: on 2026-12-24 a
  camera that was back after about 2.5 s left a hole of 5.1 s in picture and
  sound. A viewer connected to the publishing go2rtc itself stayed on a still
  picture until it was reopened. The publish now stays connected for the
  camera's next session, whose pictures and sound go on in the same RTP
  streams. Measured with two go2rtc on loopback, for a reopen after 2.5 s: 5.05
  s without a picture before, 2.5 s now (2.6 s in a WebRTC viewer), and the
  same for a viewer on the first go2rtc, which before got no more pictures. It
  is kept for 10 s at most, and ended at once when the camera is not
  straight back: a reopen that is refused or fails, a paced wait, a serve that
  goes dormant or is stopped. Sound and picture start together again in each
  session, as in a new publish. On an A000088 made to close its sessions
  the picture was away for 3.2 to 3.5 s in three reopens, against 5.1 s in three
  that published anew, and sound stayed within about 0.1 s of it. SDES cameras
  (battery, PTZ) publish as before.

### Added
- **A lost connection to the vendor's message broker is logged.** Every
  command and every stream open goes over that one connection, and losing it
  left no trace. Each loss is now one INFO line with paho's reason code. Three
  within 30 s also log one WARNING that another client is probably signed in
  with the same credentials: the broker drops the older of two connections on
  one client id, so a second Home Assistant, the command line tool or a script
  on the same login and this one keep dropping each other about once a second.
  The warning is not repeated until 10 minutes have passed without a loss. The
  reason code cannot tell this case from a network fault, so it goes by the
  pattern. Tested against a loopback broker, not seen on the vendor's.

### Changed
- **An SDES camera's `http://` serve no longer holds an early pull.** This is
  for `aidot-go2rtc <id> http://...` and for library callers that give
  `start_keepalive` an `http://` URL, with a battery or PTZ camera (A001513,
  A001064). A relay used to keep that port open while the camera was being
  reached, so a reader that came early connected and waited. The relay is
  gone, and ffmpeg serves the port itself, from the camera's first media on.
  Until then, often 16 to 25 s and up to 70 s, and again whenever the session
  reopens, a pull is refused, so the reader has to retry. While one reader is
  connected a second is refused at once too, where it used to wait. The better
  route is to publish: pass `{output}` in a go2rtc `exec:` source, or an
  `rtsp://` URL.
  - The port now listens on the address the URL names. The relay listened on
    127.0.0.1 whatever the URL said, so `http://0.0.0.0:8555/cam.ts` could not
    be read from another machine; now it can, without authentication, and the
    warning about that is logged as before.
  - Not affected: Home Assistant (the integration had the relay off), a DTLS
    camera (A000088), whose serve holds its own port and still makes an early
    pull wait, and anything published over `rtsp://`.
  - Why: the thread that accepted connections had been seen dead under Home
    Assistant with the port still open, so readers hung. One failed accept,
    such as a host out of file descriptors, was enough to end it for good.
- **Fourteen `AIDOT_*` settings are retired.** Each is still accepted, does
  nothing, and logs one warning that says what replaced it. None but
  `AIDOT_SERVE_RELAY` changes what happens where it was not set, and that is
  the only one a Home Assistant integration sets, up to 2.51.1, which does not
  install with this release. Four were decided in 1.5.14; the rest are switches
  whose question has since been answered:
  - *Keyframe requests*: `AIDOT_GOP_PLI_S`, `AIDOT_STALL_PLI_S`,
    `AIDOT_DTLS_LOSS_PLI`, `AIDOT_SDES_PLI_GAPS`, `AIDOT_SDES_PLI_S`,
    `AIDOT_SDES_STALL_PLI`, `AIDOT_SDES_LOSS_PLI`. All off by default since
    1.5.6 to 1.5.9: no model makes a keyframe sooner when asked, it sends
    everything since its last one again. SD playback keeps its own fixed
    schedule, which two of them could change.
  - `AIDOT_PUBLISH_DROP_DAMAGED`, an experiment that held damaged video back
    until the next keyframe. Compared on 2026-12-05 on an A001513 with a bad
    link, it left almost nothing to see: 9 to 37 frames in four of the runs,
    where the same camera otherwise showed 390 to 490.
  - `AIDOT_REMB_TARGET_BPS`, an experiment that asked for a bitrate the camera
    was measured to ignore.
  - `AIDOT_SDES_FAST_LIVEPLAY` and `AIDOT_DTLS_FAST_LIVEPLAY`: no open waits
    for `livePlayResp`, except on the A001064, which needs it.
    `start_keepalive(sdes_fast_liveplay=False)` still asks for the wait on one
    SDES camera.
  - `AIDOT_SDES_STALL_NUDGE` (`AIDOT_SDES_STALL_NUDGE_AFTER_S` stays) and
    `AIDOT_SERVE_ARRIVAL_TS`: the default is the only behaviour.
  - `AIDOT_SERVE_RELAY`, with the relay (above). The `serve_relay` argument of
    `start_keepalive` is accepted and ignored too.

  Four escape hatches are left, all reviewed at 1.7: `AIDOT_DTLS_PIN_LEARN`,
  `AIDOT_SDES_NACK`, `AIDOT_SDES_DEDUP` and `AIDOT_SDES_TALK_FILL`. The code
  only the retired settings could reach is gone with them, about 800 lines, and
  so are the statistics it fed:
  `pli_loss_sent` in the retransmission counts, and `damaged_episodes`,
  `damaged_dropped` and `damaged_hold_expired` in the publisher's.

### Removed
- `scripts/sdes_soak_monitor.py`, which judged `AIDOT_SDES_FAST_LIVEPLAY` from
  a log line the library no longer writes.

## [1.5.15]

**What you will notice:** nothing on a camera that streams and talks today.
Two of 1.5.14's talk fixes for battery and PTZ cameras were incomplete and
are finished here, and a talk cancelled while it starts no longer plays on.

Fixes found by reviewing 1.5.14, none of them for something seen on a camera
here. A camera reached directly is sent the same bytes as before. No setting
or default changed. Tested on loopback and in the suite; the live gate streams
every model and does not talk.

### Fixed
- **A talk, a PTZ move and the keep-alive reach a battery or PTZ camera whose
  media comes through our relay.** 1.5.14 wrapped the talk's audio for such a
  camera and not the command that opens its speaker: that command, and every
  other one, was still written to the TURN server, which drops it while the
  send reports success. So the talk was still not heard, whatever 1.5.14's
  entry says. Every command now takes the route the camera's handshake came
  in on. Found by review and tested on loopback; the session shape has not
  been seen on a camera here.
- **A command that could not be sent no longer blocks the ones after it.**
  Each command carries a number, spent when it was built. One that failed to
  leave this host was never sent under that number, so a camera following
  SCTP's rules would hold back every later command of the session, the talk
  command 1.5.14 sends again among them. The number is now given back. Found
  by review and tested on loopback; not seen on a camera.
- **A talk cancelled while it is starting is stopped.** On a session already
  open for a view, the audio could go on playing after the caller had gone,
  with nothing left to apply its time limit.

### Changed
- **1.5.13's note that a talk's echo "is cancelled every time" was wrong.**
  In a second run (2026-12-23, one battery A001513, three 2 s tones, a second
  camera as the listener) every tone played in one piece, and all three came
  back through the camera's own microphone, one of them only as an overtone.
  The first run had looked at each tone's own pitch alone. The PTZ A001064,
  measured for the first time, played all three with one or two breaks of
  about 0.1 s and sent none back. A spoken sentence the same day, twice
  through each camera, was heard whole and came back from neither, so what
  returns seems to be steady tones and not speech.

### Internal
- The sender bound to one packet's route, and the end of a talk, were each
  written out three or four times in the SDES bridge and session; each is one
  function.

## [1.5.14]

**What you will notice:** nothing on a camera that streams and talks today.
A talk on a battery or PTZ camera whose speaker command did not go out now
has it sent again, and a talk reaches a camera whose media comes through the
library's own relay; `scripts/camera_diag.py` no longer calls a streaming
battery or PTZ camera "NO MEDIA".

Fixes found by reading the SDES bridge and by sending it malformed packets,
none of them seen on a camera here, and two internal reorganisations with no
behaviour change. No setting reads differently and no default moved. Tested
on loopback and in the suite; the live gate streams every model and does not
talk.

### Fixed
- **A talk on a battery or PTZ camera was reported as started when the
  command that opens the speaker had not gone out.** The bridge's command
  sender catches its own socket errors and answers False, and the bridge did
  not read the answer: the speaker was marked open, the talk's audio was
  streamed at a speaker that never opened, and the talk came back as
  started. A command that did not go is now sent again on the next pass,
  and a talk whose command never goes is reported as failed. Two smaller
  things in the same place: the start delay was read twice, and a talk
  ending on another thread between the two reads raised outside any guard
  and ended the bridge thread; and a start that failed left the delay
  armed, so the next talk's command was sent at once, which the camera
  ignores. Found by reading and tested on loopback; not seen on a camera.
- **Talk audio and the keyframe request reach a camera that came to us
  through our relay.** When a camera's media arrives through the library's
  own TURN allocation, the address it arrives from is the TURN server, and
  what is sent back has to be wrapped in a Send Indication for the camera's
  real address; a raw write is dropped by the server while the send reports
  success. The retransmission request, the receiver report and the bitrate
  report already went out that way. The talk pump and the PLI did not: on
  such a session a talk was sent and never heard, and a PLI never arrived.
  Both now go out through the bridge's relay-aware sender, and a camera that
  is direct is written to byte for byte as before.
  `scripts/sdes_keyframe_probe.py`, which stands in for the socket the PLI
  goes out on, follows: it sees the PLI inside the wrapper and sends its own
  requests the same way. That session shape has not been observed on a
  camera here and no talk was played to check it; the evidence is the real
  bridge thread driven over loopback with a stand-in TURN server.
- **A datagram the SDES bridge could not parse ended the camera's stream.**
  The bridge thread reads whatever arrives on the camera-facing media port,
  from any sender that can reach it, and two of its reads went past the end
  of a short packet: a TURN Data Indication whose peer-address attribute
  claimed 8 bytes and carried fewer, and a 12-byte datagram with bytes 4-7
  zero, which was taken for a possible SCTP INIT and asked for a thirteenth
  byte. Either raised outside any guard, the thread logged "SDES bridge ended
  by an unexpected error" and the stream died until it was reopened. Both
  lengths are now tested against what the packet carries, and such a packet
  is dropped. Found by sending malformed packets at the real bridge thread
  over loopback, and a seeded batch of them (2,400 packets across the six
  connection states, half of them Data Indications) is now part of the
  suite. Never seen from a camera; it needs a sender on the network that
  can reach the port.
- **A revision of the PTZ (an `LK.IPC.A001064` id with a suffix) gets every
  A001064 rule.** Two of the three were written against the whole id, so
  such a camera kept the TUTK framing but would have been offered a data
  channel and allowed SDES fast-liveplay, the two things the A001064 is known
  to break on. Every per-model rule now matches the family, the way a
  revision of each other family already got its family's handling. No such
  camera has been seen, so this changes nothing for a camera known today.
- **`scripts/camera_diag.py` reported every battery and PTZ camera as "NO
  MEDIA".** It counted media through `on_frame`, and an SDES session decodes
  nothing in-process and never calls it, so a camera that was streaming
  failed the run. Where there are no frames to count the probe now reads the
  session's own count (`SdesSession.media_stats`) once a second: packets and
  bytes forwarded, a packets-per-sample timeline with the samples that had
  none, the media path (direct or relay), the payload types, and what was
  lost, late or dropped as a duplicate. A DTLS camera is reported as before.
  Not run against a camera.

### Changed
- **Every `AIDOT_*` setting has a tier, and an escape hatch has a review
  date.** No setting reads differently: none was deprecated, removed or given
  a new default. The registry (`aidot_cameras/settings.py`) had an inventory
  of the 96 variables and one parser for them, and no rule for taking one
  away, so the count only grew. Each now records why it exists: 31 are
  deployment settings, 45 tuning values, 4 experiments and 16 escape hatches,
  a variable that only turns a fix or a default-on behaviour off, or restores
  one the library has moved on from. An escape hatch also records the release
  it first shipped in, taken from the tags, and is reviewed two minor
  versions later: the suite fails, naming it, on the commit that moves
  `pyproject.toml` to that version, until it is deprecated or kept with a
  written reason and a version to look again at. A patch release never trips
  it. One of the 16 is already deprecated. Of the other 15, nine were past
  their review when the rule arrived and each has such an entry. Four are
  decided and go in 1.6.0, where the suite will ask for it:
  `AIDOT_SDES_FAST_LIVEPLAY` (the choice stays per camera),
  `AIDOT_DTLS_FAST_LIVEPLAY`, `AIDOT_SDES_STALL_NUDGE` and
  `AIDOT_SERVE_ARRIVAL_TS`; nothing recorded shows any of them was ever
  needed. They work as before until then, since taking a setting away belongs
  in a minor release. `AIDOT_SDES_NACK` is kept to 1.7 as the way to tell
  whether the retransmission requests have a part in a camera's packet loss.
  One is in use (the Home Assistant integration sets `AIDOT_SERVE_RELAY=0`)
  and three became escape hatches only when their defaults went to off in
  1.5.6 to 1.5.9; those five come up at 1.7 with the six that shipped during
  1.5.
  `docs/ENVIRONMENT.md` shows each variable's tier and each escape hatch's
  review; the rule is in `docs/RELEASING.md` under "Retiring settings".

### Internal
- **What the library does differently per model is one table.** Four lists on
  the camera client decided it - which models are battery, which send
  TUTK-framed media, which get no data channel, which are kept off SDES
  fast-liveplay - and each place that needed an answer matched the model id
  for itself, two by substring and two by the whole id. They are now the rows
  of `MODEL_PROFILES` in `aidot_cameras/camera/model_profiles.py`, one frozen
  `ModelProfile` per family and a generic fallback, and one resolver matches
  an id to its row. No model is handled differently: every answer was pinned
  from the old code first, for each known model, a revision suffix and an
  unknown `LK.IPC.*` id, and a test now fails if a model id is spelled
  anywhere else in the package. The one thing the table made visible, a
  revision suffix of the A001064 getting one of its three rules, is the fix
  above. The SDES open's refusal of a model it cannot decrypt names the table
  in place of the old list; the models it lists are the same.
- **The SDES bridge decides and sends its two speaker commands in functions
  of their own, with no behaviour change.** The block of the bridge loop
  that opens and closes the camera's speaker around a talk - `SPEAKERSTART`
  0.6 s after the first pass that finds one wanted with the command channel
  up, `SPEAKERSTOP` as soon as one is not - read nothing of the loop but the
  talk state, the command channel and the clock. It is two module functions
  now, `_talk_speaker_command_due` and `_send_talk_speaker_command`, called
  from where the block stood, on the bridge thread, and the loop keeps the
  `try` around the send: a command the channel refuses is logged by the same
  line and sent again on the next pass. This is the first piece of the
  2,400-line bridge loop to be testable without a camera: the decision is
  tested with a clock handed in, the send with a channel that records what
  it is given, and both through the real bridge thread over loopback. The
  old block and the new were also run side by side over 20,000 random
  sequences of talk-state changes, clock steps and failing sends, and made
  the same reads, writes, sends, status lines and log calls in the same
  order every time. Not run against a camera.

## [1.5.13]

**What you will notice:** talk through an SDES camera (battery, PTZ) plays in
one piece instead of with a hole in it, and is no longer sent back as an echo.
A session nobody talks through is unchanged.

One fix to talk on the SDES cameras, found by listening with a second
camera while a first one was talked through.

### Fixed
- **Talk through an SDES camera plays in one piece, and its echo is
  cancelled every time.** The talk pump sent packets only while a talk had
  audio: nothing for a provider's empty frames and nothing between talks.
  The vendor's app never does that - it keeps one audio track for the whole
  view, switches it on and off around `SPEAKERSTART` and `SPEAKERSTOP`, and a
  track that is off still sends silence - so the camera had only ever met
  talk audio as a stream without holes. From a session's first talk packet
  on, the pump now sends a packet every 20 ms until the session ends: the
  talk's audio while there is some, A-law silence otherwise. A session nobody
  talks through sends nothing, as before. `AIDOT_SDES_TALK_FILL=0` restores
  the old stream.
  Measured 2026-12-20 on one battery A001513, with a second camera's
  microphone in earshot as the listener and three 2 s tones 3 s apart in one
  view. Before: every tone was played, each as about 1.2 s of tone, a hole of
  0.2 to 0.5 s, and then its last half second; and the camera's own
  microphone sent two of the three back to the viewer. With the unbroken
  stream: each tone in one piece of 1.7 to 1.9 s, and none sent back. Either
  way a tone was first heard about 2.5 s after it began. Not measured on an
  A001064, which is fed by the same pump.

## [1.5.12]

**What you will notice:** a view opened as the idle window runs out no longer
stops a few seconds in, a talk ends when its session closes, and the CLI on
python-aidot 0.3.56 no longer prints a device's cloud record.

Three fixes found by running against real cameras and a real account, and
two additions the Home Assistant integration's private go2rtc needs.

### Added
- **A go2rtc whose API asks for a user name and password.** `Go2rtcClient`,
  and so `go2rtc_url` on a stream, takes the address as
  `http://user:password@host:port`. The credentials are sent with every
  request as HTTP Basic and taken off the address first, so `base_url`, the
  log, the RTSP host and the server's write lock all see the address alone.
  Home Assistant's integration uses this for the private go2rtc it runs,
  whose API it now locks.
- **`async_ensure_stream` takes `extra_sources`**, as
  `Go2rtcClient.ensure_stream` does: sources that follow the first in the
  stream's definition, written in the same locked call. The integration had
  its own copy of the function for a stream with a source that takes audio.

### Fixed
- **A view that starts as the idle window runs out is no longer released
  under the viewer.** Both serve loops ask go2rtc who is watching at most
  every 10 s and act on the remembered answer in between, so a view opened in
  the last seconds of `AIDOT_STREAM_IDLE_S` was ended on a "nobody" from
  before it began: the picture stopped a few seconds in and the stream had to
  be opened again. Measured 2026-12-14 on an A000088, twice out of twice: a
  view opened 8 s before the 120 s ran out lost its publisher 8 s later. The
  loops now ask once more, at that moment, before releasing; a viewer found
  keeps the session, and a go2rtc that cannot answer releases nothing (a
  battery camera's own cap still applies).
- **A talk ends when the session carrying it closes.** `async_speak` waited
  for its audio provider to finish, and a closed session polls the provider
  no more, so the call sat out `max_seconds` holding the caller's talk state
  (in the same measurement: a talk on the released session ran its full
  300 s). It now looks at the session twice a second and returns False when
  that session has closed or can no longer carry talk.
- **A command-line run on python-aidot 0.3.56 no longer prints a device's
  cloud record.** That upstream version, the oldest this package supports,
  logs the whole record at WARNING each time it builds a device client, so
  `aidot-go2rtc --diag`, `--list` and a stream's log carried the device's
  name, id and address - and `--diag` is the output a bug report asks for and
  says lists cameras by model and index, never by name. The two secret values
  in the record were already masked; the line is now replaced by one naming
  only the model. Found 2026-12-14 running `--diag` against a real account on
  0.3.56 (six cameras listed, login and signalling broker reachable, exit 0).
  python-aidot 0.3.58 and later do not log the record, and Home Assistant
  installs were already covered by the integration's own log filter.

## [1.5.11]

No change in behaviour is intended. The serve loops' record of who is
watching is kept in one place, and because that record decides when a camera
is let go, the release was timed on real cameras before and after: the same to
a tenth of a second.

### Changed
- **What a keepalive knows about its viewers is kept in one place.** Both
  serve loops carried the same six values under different names (where the
  no-viewer window counts from, the last known viewer, whether one was ever
  seen, and so on) and updated them in step by hand. One internal class holds
  them now. When a camera is released is unchanged. Timed 2026-12-14 with a
  reader that watched for 30 s through go2rtc 1.9.15 and left, default 120 s
  window, 1.5.10 and this release alternated twice from a host on another
  subnet than the cameras: an A001064 was let go 120.2 s after the reader
  left on all four runs, and an A000088 122.2 s after on all four, with no
  session reopened in the wait. One pair of runs earlier that night, before
  the harness recorded the stream's states, read 118.2 s then 158.3 s for the
  A001064 and 124.2 s then 136.2 s for the A000088 (1.5.10 first); what made
  the second of each later was not recorded and it did not recur.
- **`scripts/live_publish_ab.py --idle-check` judges the idle release.** It
  timed how long the library took to let a camera go once its reader had left,
  and passed if that happened at all before the budget ran out. It now fails a
  release more than 10 s before the camera's idle window or more than 60 s
  after it, counts the window from the last moment go2rtc counted a reader
  (that is the library's viewer, whenever the reader itself closed), and
  records each state the stream went through in the wait and how many times
  it was reopened. See "The idle release is timed there too" in `docs/CI-RUNNER.md`.

## [1.5.10]

Fixes from a review of everything since 1.1.0, and one addition. A live
recording from an SDES camera now has sound whatever container it is written
to. An SDES open no longer gives ffmpeg a port it may not be able to bind. A
stream stopped while a failed open was cleaning up stops at once, and a serve
cycle cancelled twice still lets the camera go. Raising
`AIDOT_SDES_NO_MEDIA_GRACE_S` alone no longer switches the opt-in no-probe
abandon on (`AIDOT_SDES_NO_PROBE_GRACE_S` now defaults to unset, was `20`).
New: `CameraDeviceClient.open_queue_wait_s`, for a consumer that times a view
and needs to leave out the time the camera spent queued behind others.

### Added
- **`CameraDeviceClient.open_queue_wait_s`: how long a camera's opens have
  waited for their turn.** Opens are let through a few at a time across all
  cameras (`AIDOT_MAX_CONCURRENT_OPENS`, default 2), so when several are asked
  for at once the later ones wait on the earlier. A consumer timing a view
  from outside could not tell that wait from a camera slow to start. The
  property is the running total of it per camera, in seconds, a wait in
  progress included; read it twice and subtract. Reading it sends nothing.

### Fixed
- **An SDES open no longer hands ffmpeg a port it cannot bind.** ffmpeg binds
  every address on the port it is given for audio and for video, and on the
  next port up for each (RTCP), whatever the SDP says. The ports were chosen
  as merely free on loopback, so a socket bound to a LAN address on the same
  number - another camera's session - or anything on the neighbouring port
  made ffmpeg exit with `bind failed: Address already in use`, and the open
  carried on feeding a serve that was not there until it was abandoned for
  the retry. Each port and its neighbour are now proved free the way ffmpeg
  will bind them.
- **`AIDOT_SDES_NO_MEDIA_GRACE_S` alone no longer turns the faster no-probe
  abandon on (`AIDOT_SDES_NO_PROBE_GRACE_S` now defaults to unset, was `20`).**
  The no-probe grace is opt-in: it gives up early on an SDES open the camera
  answered and then neither probed nor sent media on. Its default was a copy
  of the no-media grace's number rather than "the no-media grace", so raising
  only the no-media grace (to 30, say, for a slow battery camera) left the
  copy below it and switched the early abandon on at 20 s. Unset, the
  no-probe grace now follows the no-media grace whatever that is set to.
- **A live recording to MP4, MOV or `.ts` from an SDES camera has its
  sound.** The camera's G.711 audio was copied into MPEG-TS, where it is kept
  only as a private data stream no player reads: a `.ts` recording played
  silent, and an MP4 or MOV one, which is remuxed from an MPEG-TS capture,
  had no audio track at all. The audio is now encoded to AAC, the way the
  live serve's is. A recording to any other container, and one of SD-card
  playback, are unchanged (still a plain copy).
- **Playing an SD recording no longer becomes the session controls ride.**
  A session from the public open was noted for controls and snapshots whatever
  it carried. While a recording played, a snapshot was a frame of the
  recording, and the remembered live resolution was sent into the playback.
  Only a live view is noted now.
- **A serve cycle cancelled twice still releases the camera.** A DTLS serve
  cycle waits for its muxer thread as it ends. A second cancellation during
  that wait skipped the rest of the teardown: the session was never stopped
  and the camera kept its viewer slot until it timed the session out.
- **A cancelled discovery sweep no longer leaks its fallback socket.** A sweep
  sets the all-interfaces socket aside while it binds per-interface ones;
  cancelled in between, the socket was in neither list, so `close()` could not
  reach it. It is closed if the discoverer was closed, and put back otherwise.
- **Stopping a stream during a failed open's cleanup ends the serve loop at
  once.** The cleanup absorbed the cancellation and re-raised the open's own
  error, so the loop took it for an ordinary failure and the stop waited out a
  backoff sleep.
- **An attribute write the camera took over the LAN is not sent again over the
  cloud.** A failure to note the new value locally was handled as a LAN
  failure. For a toggle that applied it twice.
- **A cloud error reply for an event clip is logged as what it is.** An error
  reply whose `data` is not an object raised while being summarised for the
  debug log, so the warning carrying the cloud's answer was replaced by an
  unrelated `AttributeError` at ERROR.
- **`stream_health.last_end_reason` reads `busy`, not `idle_release`, when a
  stream is let go because another viewer holds the camera** and nobody here
  is watching.

## [1.5.9]

An SDES camera's live session no longer asks for keyframes it cannot get.
Measured on an A001064 and two A001513s, the cameras keep their own keyframe
interval (1.0 s and 3.0-3.3 s) whatever is sent, open on a keyframe within
0.15 s of the first video packet with or without a request, and answer an
SRTCP-protected PLI by replaying everything since their last keyframe, which
the library drops as re-sent video. The start-up burst, the 30 s periodic
request and the request after a stall are off on live sessions
(`AIDOT_SDES_PLI_GAPS=0,1.5,2,3`, `AIDOT_SDES_PLI_S=30` and
`AIDOT_SDES_STALL_PLI=1` restore them). Retransmission requests (NACK) are
unchanged, and SD playback keeps its requests.

### Changed
- **No keyframe requests on an SDES camera's live session
  (`AIDOT_SDES_PLI_GAPS` now defaults to empty, was `0,1.5,2,3`;
  `AIDOT_SDES_PLI_S`, new, `0`; `AIDOT_SDES_STALL_PLI`, new, off).** The
  bridge asked the camera for a keyframe (RTCP PLI) in a burst at 0, 1.5, 2
  and 3 s after the first video packet, then every 30 s, and again as media
  resumed after a stall. Measured on both SDES models (2026-12-12, an
  A001064 and two A001513s): the A001064 keeps a fixed 1.0 s keyframe
  interval and the A001513 a fixed 3.0-3.3 s one, whatever is sent. An
  SRTCP-protected PLI never brought a keyframe sooner; the camera replayed
  everything since its last keyframe instead (6 of 6 requests on the A001064,
  3-4 of 6 on each A001513), which the bridge drops as re-sent frames - 83-179
  of them per session. An RFC 5104 FIR or a PLI in the clear is ignored. With
  the start-up burst held, every camera still opened on a keyframe 0.0-0.15 s
  after its first video packet, the same as with it, and the periodic request
  only ever produced replays. So a live session now sends none of the three;
  each is restorable: `AIDOT_SDES_PLI_GAPS=0,1.5,2,3` (the burst),
  `AIDOT_SDES_PLI_S=30` (the periodic one), `AIDOT_SDES_STALL_PLI=1` (the one
  after a stall). Retransmission requests (NACK) are unaffected: the SRTCP
  session they go out under, until now built by the first PLI, is built as
  video arrives, so they stay protected. SD playback keeps its requests (the
  burst, then every 30 s): the measurement covered live sessions only, and
  nothing yet shows a recording starts or seeks on a keyframe without one.
  `AIDOT_SDES_LOSS_PLI` stays experimental and off.

## [1.5.8]

A camera whose media reaches the library by two routes (the relay and a NAT
path, as when it sits behind a second router) no longer streams garbage: the
SDES bridge drops the second copy of each packet instead of passing it on
still encrypted, which ffmpeg turned into decode errors and doubled,
full-scale audio. A battery camera's keep-alive renewal counts as accepted
only on a 2xx reply with a success code, and the public address the broker
reports is fetched again when the cloud credentials are rebuilt.

### Fixed
- **A battery keep-alive renewal counts as accepted only when the cloud says
  so.** Since 1.5.2 a setKeepAliveTime renewal has been judged by the reply's
  `code`, but a reply with no `code`, or a body that was not a JSON object,
  still counted as accepted, whatever its HTTP status: `_cloud_request` never
  looked at the status, so a 5xx carrying `{}` (or any body without a code)
  passed for a renewal and the camera could sleep mid-view with nothing in the
  log. A renewal is now accepted only on a 2xx reply whose `code` is a success
  code (0 or 200); an error status, an error page that is not JSON, a body that
  is not an object and a missing `code` are failures, under the same
  once-per-run WARNING as a refusal, which now names the status too.
  `_cloud_request` takes an optional `with_status` to return the status beside
  the body; its other callers are unchanged.
- **Rebuilt MQTT credentials no longer lose the srflx IP until a token
  refresh.** The broker-observed public `ip` that SDES offers carry as a srflx
  candidate reaches the credential record only on a getServerUrlConfig lookup
  of the broker URL, and the URL is cached. When the record was rebuilt while
  the URL stayed cached - the account's shared MQTT password changed, or a
  broker refusal dropped it - the new record had no `ip` and nothing asked for
  it again until a token refresh, so a camera on another subnet or across the
  WAN got offers without the srflx candidate. That held on the normal path,
  not only after the 1.5.4 mqttConfig2 fallback. A rebuilt record without an
  `ip` now leaves it owed, and the next call starts the same background
  lookup the fallback uses: never on an open's time, one at a time, at most
  every 60 s, and cancelled when the client closes. Not with `AIDOT_MQTT_URL`,
  whose broker never came from that lookup.
- **An SDES camera whose media arrives by two routes no longer garbles the
  stream.** When the library reaches a camera both through the TURN relay and
  over a NAT path - measured on an A001513 moved behind a second NAT on
  another subnet - every packet arrives twice. The bridge decrypted the first
  copy; libsrtp's replay check rejected the second, which the bridge then
  forwarded as it came, ciphertext under a sequence number already sent.
  ffmpeg logged repeated `RTP: missed 65534 packets`, decode errors rose from
  <=60 to 310-1154 a pass, and the sound played about twice its real length,
  clipped at full scale (peak -0.1 dBFS). The bridge now drops a packet whose
  SSRC, sequence number and RTP timestamp match one it already decrypted among
  the last 2048 of that stream, before decryption and per media kind, so
  ffmpeg, the direct publisher and playback serves get each packet once. A
  late packet seen for the first time, a retransmission the bridge asked for,
  and a stream that jumps or restarts its sequence numbers still pass. The
  drops are counted: `duplicate`, `duplicate_video` and `duplicate_audio` in
  `SdesSession.media_stats()`, `dup=N (video=N audio=N)` on the health line
  for a period that had any, and the ffmpeg-exit reason line.
  `AIDOT_SDES_DEDUP=0` turns it off.

## [1.5.7]

A DTLS camera's session no longer asks for keyframes it cannot get. The
start-of-session request ran its full 12 tries on every serve, because it
waited for a decoded frame and a serve never decodes; it now stops at the
first keyframe. aiortc's own request after packet loss is held
(`AIDOT_DTLS_LOSS_PLI=1` restores it) and the stall request is off
(`AIDOT_STALL_PLI_S=1.0` restores it). Measured on three A000088 cameras
over 60 s each: re-sent frames went from 6.8-11.7% to 0, with no replays,
keyframes still every 3.0 s, and NACK recovery unchanged.

### Fixed
- **Re-exported names are public to type checkers.** `aidot_cameras.const`,
  `aidot_cameras.exceptions`, `aidot_cameras.device_client` and
  `aidot_cameras.camera.lan_control` re-export names from python-aidot and from
  each other with a plain import. Because the package ships `py.typed`, pyright
  in strict mode treated those as private, so a consumer importing, say,
  `CONF_ID` from `aidot_cameras.const` got `reportPrivateImportUsage` (16 errors
  in the Home Assistant integration). They now use the explicit `X as X` form.
  Nothing changes at runtime.
- **The start-of-session keyframe request stops at the first keyframe.** A
  DTLS session asks the camera for a keyframe (RTCP PLI) as video starts,
  every 0.5 s until the first frame - but "first frame" meant the first
  DECODED frame, and a serve or a copy recording never decodes, so all 12
  tries went out every session, about 6 s of them, two PLIs each (one per
  video and RTX SSRC). The A000088 answers each with a replay of everything
  since its last keyframe, which the library drops as re-sent video.
  Measured on three A000088 cameras under the 1.5.6 defaults (2026-12-11,
  60 s each from the first media): 9-22 of these requests after media was
  already flowing, 3 replays in the first 3.5 s on each camera, and
  6.8-11.7% of the frames received re-sent and dropped (with the stall
  requests below). The prompter now stops on the first keyframe the
  receiver assembles, decoded or not, so a session whose first keyframe
  arrives intact sends none, and one that missed it sends one or two.

### Changed
- **No keyframe request from aiortc after packet loss on a DTLS camera
  (`AIDOT_DTLS_LOSS_PLI`, new, off).** aiortc sends its own PLI whenever its
  jitter buffer has to drop packets (a gap wider than its 128-packet window).
  The A000088 never sends a keyframe sooner for one - its interval stays a
  fixed 3.0 s - and the replay it sends instead is dropped, so the library
  now holds that request on every DTLS session's video receiver (serve,
  recording and snapshot) and keeps sending retransmission requests (NACK),
  which the camera does answer. Rare on a clean LAN (none fired in the
  measurement above); it matters on a lossy link. The vendored aiortc is not
  changed: the hook wraps the receiver's jitter buffer on the library's own
  sessions. `AIDOT_DTLS_LOSS_PLI=1` restores aiortc's request.
- **No keyframe request after a stall on a DTLS camera's serve
  (`AIDOT_STALL_PLI_S` now defaults to 0, was 1.0).** For the same reason: in
  the measurement above the one camera that stalled sent two, and five
  replays followed within 5 s while its keyframes kept their 3.0 s schedule.
  `AIDOT_STALL_PLI_S=1.0` restores it. The request at the start of each serve
  cycle is unchanged, and the SDES path is not affected (its
  `AIDOT_SDES_LOSS_PLI` stays experimental and off).
- `scripts/keyframe_probe.py` reports whether aiortc's loss PLI is held on
  the session (`loss_pli_hook`, and `held_pli` per phase), how many
  start-of-session requests went out (`start_pli_before`,
  `start_pli_total`), and no longer counts the library's own requests as
  aiortc's (`auto_pli`).

## [1.5.6]

A DTLS camera's serve no longer asks for a keyframe every 2 s: the A000088
keeps its own 3.0 s keyframe interval regardless, and each request only made
it replay what it had already sent, at 2.1-2.6x the video bitrate
(`AIDOT_GOP_PLI_S=2` brings it back). The SDES health line reports the direct
publisher's loss, split into video and audio, and `SdesSession.nack_stats()`
says what the bridge's retransmission requests achieved. Two experimental
loss-recovery options for SDES, a keyframe request after a lost video packet
and a hold on damaged frames, are off unless set. A keyframe probe joins the
live check as a measurement pass.

### Added
- **The SDES health line reports loss.** It carried no loss figure, so a
  lossy SDES link (the A001064 PTZ after dark: 1.41% over four sessions,
  4.22% worst, measured only from end-of-session reports) looked the same as
  a clean one minute by minute. With direct publish (the default) the line
  now has `lost=N (x%)`, the sequence numbers the publisher gave up waiting
  for - what viewers were not sent, after NACK recovery had its chance - and
  `late=N`, packets that arrived after their gap was given up on
  (duplicates are counted apart since 1.5.4 and are not in it). The loss is
  split by track, `lost=N (x%; video=V audio=A)`: video gaps are
  re-requested from the camera and audio gaps never are, so only the split
  says whether viewers lost picture or sound (one camera lost 2172 video and
  103 audio packets in a 30 s live check). Many late with little lost points
  at the reorder window; both high is loss on the path.
  `SdesSession.media_stats()` carries the same counts. Through ffmpeg there
  is no such count and the line still says nothing rather than a misleading
  zero.
- **What the SDES retransmission requests achieved.**
  `SdesSession.nack_stats()` reports what became of every video loss the
  bridge noticed: recovered after a request (bucketed by how long it took),
  recovered before any request, abandoned, or fallen too far behind, with
  the requests sent. The direct publisher's `publish_stats()` also carries
  `reorder_by_kind`, its skipped / late / duplicate counts per track kind,
  since audio is never re-requested and the totals mix the two. Diagnostics
  only: nothing sent or forwarded changes.
- **Measurement scripts.** `scripts/keyframe_probe.py`, run as a pass of the
  live check (`AIDOT_LIVE_VALIDATE_KEYFRAME_PROBE=1`, schedule in
  `AIDOT_KFP_PHASES`, cadence in `AIDOT_KFP_EVERY_S`, `AIDOT_KFP_LIBRARY=1`
  to keep the library's own requests), records what a DTLS camera does with
  each kind of keyframe request; it is what showed the periodic PLI below to
  be useless. `scripts/live_publish_ab.py` records the publisher's loss, the
  NACK outcomes and each view's media path beside its decode errors.

### Changed
- **No periodic keyframe requests on a DTLS camera's serve
  (`AIDOT_GOP_PLI_S` now defaults to 0, was 2).** The serve asked the camera
  for a keyframe (RTCP PLI) every 2 s, meant to shorten its GOP so Home
  Assistant's HLS segments came out short. It never did. Measured on three
  A000088 cameras through the real serve path (2026-12-11): the camera keeps a
  fixed 3.0 s keyframe interval whatever it is sent - nothing, PLI, an RFC 5104
  FIR, or a FIR as packet type 192. What a PLI (or a type-192 FIR) does is make
  the camera replay everything since its last keyframe, 15-140 KB within
  10-40 ms of the request; the library drops those frames as re-sent video,
  so every request only cost bandwidth, 2.1-2.6x the video bitrate. With no
  requests there were no re-sent frames at all and keyframes still came every
  3.0 s. Under the new defaults the same cameras re-sent 7-12% of frames
  instead of 38-50%, the rest coming after the keyframe requests that are
  left: aiortc's own after packet loss, and the one after a stall. The camera's answer offers only `nack` and `goog-remb` feedback, and
  the official app sends no keyframe requests either: it relies on the
  camera's own GOP and NACK. The request at the start of each serve cycle and
  the one after a stall (`AIDOT_STALL_PLI_S`) are unchanged.
  `AIDOT_GOP_PLI_S=2` restores the old behaviour.

### Experimental (off by default)
- **`AIDOT_SDES_LOSS_PLI`**: when the SDES bridge gives up on a lost video
  packet (its retransmission requests went unanswered, or it fell too far
  behind), it asks the camera for a keyframe at once, at most once a second,
  instead of waiting for the 30 s safety request or the camera's own
  keyframe. Only the timer's requests advance its schedule, so the
  cold-start burst is unchanged.
- **`AIDOT_PUBLISH_DROP_DAMAGED`**: after the SDES direct publisher gives up
  on a video gap, it holds the H.264 video back until the next keyframe (at
  most 3 s) instead of forwarding frames the gap damaged: a short freeze
  instead of a smeared picture. Counted in `publish_stats()`
  (`damaged_episodes`, `damaged_dropped`, `damaged_hold_expired`).

Both are being compared against the default on a camera that loses heavy
bursts of video (one A001513 lost about a third of its video in a 30 s live
check, most of it never answered). Neither changes anything unless set.

## [1.5.5]

Battery cameras report whether they are charging (`CameraStatusData.charging`),
and `aidot-go2rtc --diag` checks what the host can reach before a camera is
involved. LAN discovery follows an interface whose address changes, the
off-subnet check judges a camera's candidates against every interface the host
has, and a short frame gap the camera caused is logged at INFO. CI now runs the
same unit tier as the release gate, adds Python 3.13 and 3.14, and tests
against go2rtc 1.9.15.

### Added
- **`CameraStatusData.charging`.** Battery cameras report `charging` in
  their cloud properties, which the library read only as evidence that a
  camera is battery-powered. It is now a status field: True exactly when the
  value is "1", which is how the app decides to show its charging icon
  (NewLiveFragment); False for any other value; None where the camera does
  not report it (mains models). It comes from the device list the account
  refresh already reads, so reading it never wakes a camera.
- **`aidot-go2rtc --diag`.** Checks what this host can reach before a camera
  is involved, one line each: its IPv4 networks and discovery broadcast
  targets, a STUN binding through its NAT (the public address the cameras
  would be offered), and - with credentials - the cloud login, the camera
  signalling broker (a TCP connect), and every camera by model and index
  with what the cloud reports (online, Wi-Fi signal, battery). Streams
  nothing, wakes no camera, never prints camera names. Exit status 1 when a
  check failed outright.

### Changed
- **A short frame gap the camera caused is INFO, not a WARNING.** The direct
  publisher's "N s without a frame to publish" line was a WARNING for each
  session's first gap of a second or more. Measured through Home Assistant,
  every such gap on the A000088 has been the camera - it sent nothing, or only
  frames already served - with the publish itself 0.00-0.01 s of it (2026-09-20
  and again 2026-12-04: 1.23 s with 1.20 s silent, 1.09 s of 45 re-sent
  frames). Nothing here can shorten those, and a WARNING nobody can act on
  trains people to skip the log. Such a gap is now INFO below 3 s (longer than
  any measured); a gap the publish itself caused, or any of 3 s or more, is
  still a WARNING. Each level is said once per session, so a camera gap that
  comes first no longer silences a later one of our own. The line's content
  is unchanged.

### Fixed
- **LAN discovery follows an interface that changes address.** Discovery
  bound one socket per interface address when it started and never looked
  again. When an interface's DHCP lease moved it to another address, its
  socket stayed bound to an address the host no longer had: every broadcast
  from it failed with `[Errno 101] Network unreachable`, logged at ERROR by
  upstream once per round (every 120 s; measured on a Home Assistant box,
  over twelve hours after its Wi-Fi interface changed address), and the new
  address was never broadcast from. The interfaces are now listed again
  before every round: a socket whose address is gone, or whose send failed
  in a way that means its address or interface is gone, is closed and the
  current addresses bound, with one INFO line saying so. The first failed
  send on a socket is a WARNING and the rest DEBUG. A routine socket close
  no longer logs upstream's INFO line.
- **The "every candidate is on a subnet this host cannot reach" warning no
  longer misfires on a host with more than one network.** The check assumed
  the host was on a single /24 around its default-route address. On a Home
  Assistant box with wired Ethernet on one subnet and Wi-Fi on another it
  called a camera on the Wi-Fi subnet unreachable and blamed its network
  segment (2026-12-03, an A001513). It now uses the network of every
  interface, with its real prefix, read from the kernel (Linux; no
  subprocess, since it runs during a stream open); the old guess remains the
  fallback elsewhere and is kept for a default-route address no interface
  listing covers. The check only ever decided a warning; streaming is
  unchanged.

## [1.5.4]

A snapshot taken during a live view now comes from that view instead of
opening a second session, which froze battery and PTZ views and used an M3 Pro
viewer slot. A cancelled or failed open tells the camera to close the session.
An SDES session that a newer open has taken over stays quiet for the rest of
its life, the no-viewer release window runs on across reopened sessions, and
an SDES recording to `.mp4` is captured as MPEG-TS and copied into MP4 when
it stops. The in-sync TS starts readers only on a keyframe they can decode,
the direct publish counts duplicate packets apart from late ones, a cancelled
broker lookup counts as a failed one, and the public IP the mqttConfig2
fallback leaves out is fetched in the background.

### Changed
- **The direct publish counts duplicate packets apart from late ones.** The
  reorder buffer counted every packet behind its release point as late, so a
  session whose network delivered about 94% of its packets twice reported
  `12969 late`, which reads as loss but was harmless. A copy of a packet
  already published (or still held) is now `duplicate`; `late` is only a
  packet that arrived after the buffer had given up on its gap, which the
  viewer did miss. The `publish ended` line reads `..., N duplicate, N late,
  N lost, ...`, and `publish_stats()` gains `reorder_duplicate` beside
  `reorder_late`, which keeps its name with the narrower meaning. A run of
  packets behind the release point still resyncs the buffer as before, whichever
  kind they are.

### Fixed
- **A cancelled broker lookup no longer escapes `_async_get_mqtt_url` as a
  bare cancellation.** The mqttConfig2 and `getServerUrlConfig` lookups run
  under `asyncio.gather(..., return_exceptions=True)`, which hands a cancelled
  lookup back as a `CancelledError` result. That is a `BaseException`, and it
  was re-raised inside a handler that catches `Exception` only, so it reached
  callers that expect None (and raise `AidotMqttUnavailable` in their own
  words) as an uncaught cancellation. A lookup cancelled on its own is now an
  ordinary failure of that lookup: logged at ERROR (it is not a transient
  network error) and answered with None, or with the mqttConfig2 broker when
  only `getServerUrlConfig` was cancelled. When the calling task is itself
  being cancelled, the cancellation still propagates.
- **A camera whose sessions end on their own is released on time when nobody
  watches.** The no-viewer window was counted from the start of each session:
  each DTLS serve cycle restarted it, and the SDES keepalive kept a known
  absence per session on purpose (since 1.0.0rc46, for a viewer re-attaching
  after a camera-side drop). So every reopen started it again. On 2026-12-02
  an A000088 warmed with no viewer closed its session about every 20 s and
  was reopened each time; it was released 120 s after its last reopen, about
  5 minutes after the warm-up, where the two A000088s that held their
  sessions were released about 2 minutes after theirs. A mains SDES camera
  whose sessions ended inside the window was held for as long as they did.
  Both loops now carry the window, and the start-up grace with it, across
  reopens once go2rtc has said "no viewer" while the stream was flowing, and
  restart it only when a viewer is seen, so such a camera is released the
  configured time after it was last watched (or after its first session, if
  it never was). A viewer that was still watching when the stream dropped,
  whose absence is first seen after the media stopped, may be re-attaching:
  the reopened session still gives it the full window, as every reopen did
  before. The battery unknown-viewer cap already counted across reopens and
  is unchanged.
- **The mqttConfig2 fallback no longer loses the srflx IP until a token
  refresh.** `_async_get_mqtt_url` asks `getServerUrlConfig` alongside
  mqttConfig2 for its `ip`, the broker-observed public IP that SDES offers
  carry as a srflx candidate for a camera on another subnet or across the WAN.
  When that lookup failed and the mqttConfig2 broker stood in, the URL was
  cached and every later call returned it at once, so the `ip` was never asked
  for again until a token refresh dropped the cache, and SDES offers went out
  without the srflx candidate. A later call now starts a background lookup of
  `getServerUrlConfig`, at most once every 60 s and one at a time, until it
  names an `ip`, and copies it where the SDES open reads it. The call returns
  the cached URL at once, so no open waits on that lookup; one that fails logs
  at DEBUG, and closing the client cancels one in flight. When
  `getServerUrlConfig` answers, nothing changes: the URL is cached and no
  later call asks again.
- **A session superseded by a newer open stays superseded.** Since 1.5.1 a
  session is not nudged while a newer open on the same camera has had media
  more recently than it. That check only sees opens that are still open, so
  once the newer one (a snapshot beside a running stream) ended, the older
  session took the silence for a stall again and sent about three LIVING
  nudges; seen in live runs. A session that has once been superseded now stays
  so for the rest of its life: it is not nudged again, and says so once. The
  serve's input timeout and the keep-alive reopen handle it as before.
- **A failed or cancelled open tells the camera the session is over.** A
  normal stop sends the camera an SCTP ABORT, so it frees its viewer slot at
  once instead of timing the session out (a reopen in that window is refused
  with -50002). An SDES open that failed or was cancelled after its data
  channel came up - a snapshot at its budget, a Home Assistant stop, a serve
  that would not start - only closed its sockets; it now sends the same ABORT
  first. The DTLS open already closed its peer connection, which sends it, but
  the wait for that close was unbounded: it is now capped at 3 s, after which
  the close finishes in the background and the open's exception goes on. Both
  log `camera <id>: open cancelled - told the camera to close the session`
  (or `open failed`) at INFO when there was a session on the camera to close.
- **An in-sync TS reader starts only on a keyframe it can decode.** A reader
  of the in-sync HLS TS is sent nothing before the first access unit the mux
  marks a keyframe, and no parameter sets are kept for it. The mark followed
  the publishers' flag, which is set for an IDR or an SPS, so a reader could
  start on parameter sets with no picture, or on an IDR with no SPS/PPS, which
  Home Assistant's stream worker fails with `Error muxing first keyframe
  (Invalid argument)`. The tee now decides for itself: only an access unit
  with an SPS, a PPS and an IDR is a start, for a reader and for a session's
  first written frame. An IDR that comes without them is given the latest
  ones seen in the same session, put in front of it, so it is still a start;
  one with none seen yet is not. `TsTee.stats()` counts the starts as
  `keyframes`.
- **An SDES recording to `.mp4` is captured as MPEG-TS and copied at stop, as
  a DTLS one is.** An SDES camera's `output_path` is written by ffmpeg with
  `-c copy`, and an `.mp4`, `.m4v` or `.mov` was written as that container
  directly, with its index (`moov`) at the end: the file could not start
  playing until it had fully downloaded, and one whose ffmpeg was killed at
  `stop()` (SIGTERM, then SIGKILL 5 s later) had no index at all. Moving the
  index to the front with `+faststart` was tried and set aside: ffmpeg does
  that rewrite after SIGTERM, and for a recording longer than about 8 minutes
  it does not finish inside those 5 s. ffmpeg now records an MP4 or QuickTime
  target into an MPEG-TS beside it, named as on DTLS (`<path>.ts`, or
  `<path>.1.ts` and so on if that name is taken - an existing file is never
  written over), and after the session's teardown the packets are copied into
  the requested container in process with the same PyAV step the DTLS path
  uses (`+faststart`, HEVC tagged `hvc1`). The camera is released before the
  copy starts and `stop()` returns once the file is there - unless ffmpeg has
  not exited even after its SIGKILL, which is logged, and then the file
  follows when it does. If the copy fails the `.ts` is kept and a WARNING
  names it and says why; an open that fails after recording began keeps its
  `.ts` the same way, and removes it if nothing was written. A recording
  bounded by `max_seconds` becomes the `.mp4` when `stop()` is called, as on
  DTLS, not when ffmpeg exits. An SD playback recorded to `.mp4` is now put on
  the recording's own clock, as one recorded to `.ts` already was, since
  ffmpeg writes it as MPEG-TS. If the `.ts` cannot be created, ffmpeg writes
  the target as before. `.ts` recordings and other containers are unchanged.
- **A snapshot taken during a live view no longer opens a second session.**
  `async_snapshot` always opened a session of its own, even with the camera
  already streaming. An SDES camera (A001064, A001513) moves its media to the
  newer session, so the live view froze, and a DTLS camera (A000088) spent one
  of its few viewer slots on the still. Each live session's video path now
  keeps its last complete H.264 keyframe (SPS, PPS and IDR in one access unit):
  the DTLS serve's video tap, and the SDES direct publisher, which now rebuilds
  access units for this even when there is no in-sync HLS TS to feed. With a
  live session running, the snapshot decodes that keyframe with PyAV, or uses
  `latest_jpeg` when `async_start_streaming` keeps one, and opens nothing. A
  keyframe more than 10 s old does not count; with none that recent the
  snapshot waits up to 3.5 s (about one M3 Pro keyframe interval), never past
  its own timeout, for the next one, and only then opens a session as before.
  A camera with no live session takes the old path at once, and so does a live
  session whose video path has kept no keyframe in the last 30 s - one served
  by ffmpeg (H.265, `AIDOT_DIRECT_PUBLISH=0`), or one whose keyframes never
  carry their parameter sets - so a snapshot is never delayed for a still that
  will not come.

## [1.5.3]

Two stalled battery cameras no longer hold up every other camera's stream open
for over a minute: a battery camera's open now gives its place on the shared
open gate back after 20 s.

### Fixed
- **Stalled battery cameras no longer hold up every other camera's open.** A
  stream open holds a place on the global open gate
  (`AIDOT_MAX_CONCURRENT_OPENS`, default 2), which spaces out the signalling
  burst on the shared MQTT connection when every camera is opened at once. A
  battery camera's open also held its place while it waited on the camera, up
  to 17 s to wake and then up to 75 s for first media, so two stalled battery
  cameras filled the gate and every other camera's open waited behind them for
  over a minute. A battery open now gives its place back after 20 s,
  which covers the wake wait and the offer sent after it, and carries on
  without it; a healthy battery open has its first media well inside that. A
  mains camera's open keeps its place for the whole open, as before.

## [1.5.2]

A shared token refresh now survives one of its callers being cancelled, so a
stream that gave up mid-refresh no longer breaks or hangs the other cameras
waiting on the same refresh. A battery camera's keep-alive renewal is judged
by the cloud's reply code rather than the HTTP status, refreshes a stale token
and retries once, and logs a refusal. A stream open that fails early no longer
leaves its signalling handler on the shared MQTT connection.

### Fixed
- **A cancelled caller no longer breaks a shared token refresh.** Concurrent
  `async_ensure_token` callers share one in-flight refresh. A joiner awaited
  the shared future unshielded, so cancelling one joiner cancelled the future:
  the leader's result then raised `InvalidStateError` and every other joiner
  was cancelled with it. A cancelled leader never resolved the future at all,
  because only `Exception` was caught, so its joiners waited forever. Joiners
  now wait on the future through a shield, and a cancelled leader cancels it,
  which tells the joiners - who were not cancelled - to start the refresh
  themselves. `async_ensure_mqtt_credential` already shielded its joiners, but
  a cancelled leader handed each of them a `CancelledError` that ended its task
  as if it had been cancelled itself; it now hands the fetch over the same way.
- **A refused battery keep-alive renewal is no longer taken for success.**
  `_async_set_keep_alive` read only the HTTP status of setKeepAliveTime, and
  only to log it at DEBUG, but the cloud reports a refusal - a stale token
  included - in the reply's `code`, so a renewal it turned down passed
  silently and the camera could go back to sleep mid-view. The reply's `code`
  now decides: a stale-token code refreshes the token and retries once, and a
  refusal logs a WARNING naming the camera - once per run of refusals, since
  the renewal repeats every few seconds while the camera is viewed, with an
  INFO line when renewals are accepted again. The call now returns whether
  the renewal was accepted.
- **A failed stream open no longer leaves its signalling handler behind.** An
  open registers a message handler on the account's one MQTT connection and
  starts a drain that removes it when the drain ends. An open that failed
  before a session took the drain over - a camera refusing the stream, a
  timeout, a cancellation - left the drain running and the handler
  registered until the next open on that camera or an explicit stop;
  `_go_dormant` did neither, so a camera that went dormant after a failed open
  kept a dead handler on the connection. The open's entry point now reaps the
  drain whenever the open ends by an exception, and the handler is removed
  when the drain ends however it ends, including a drain cancelled before its
  first step, which never ran the `finally` that used to remove it.

## [1.5.1]

A camera nobody here is watching is no longer held when it is busy, so the
AiDot app or an Alexa screen that has it keeps it. DTLS sessions are held to
DTLS 1.2, which keeps them connecting under cryptography 51 (OpenSSL 4.1).
DTLS recordings to `.mp4` are copied rather than re-encoded. A brief DNS or
connect failure at stream open logs a WARNING rather than an ERROR. An SDES
session whose camera has moved its media to a newer open on it is no longer
nudged, and an SDES open no longer waits a blind 1.5 s when ffmpeg is slow to
bind its ports. `scripts/live_validate.py` shows a real media count for SDES
cameras and no longer logs into the account's lights.

### Fixed
- **DTLS sessions are held to DTLS 1.2 at most.** cryptography 51 ships
  wheels built on OpenSSL 4.1, which offers DTLS 1.3 by default with a
  post-quantum key share, making the library's ClientHello about 1650 bytes.
  The vendored aiortc sends each datagram with a 1500-byte read, so the hello
  went out cut short and was never answered: where the library is the DTLS
  client (role reversal) the session never connected. The cameras speak DTLS
  1.0 and 1.2 only; a context built for an aidot camera session is now capped
  at 1.2, whose hello has no key share and is under 200 bytes, the same hello
  the cameras saw before. Other aiortc peer connections in the process keep
  their own settings. The E2E fake DTLS camera is capped at 1.2 the same way,
  as a real camera is; uncapped under OpenSSL 4.1 it sent the same oversized
  hello, which failed the five certificate-pinning E2E tests.
- **A brief DNS or connect failure at stream open no longer logs an ERROR.**
  `_async_get_mqtt_url` logged every failure at ERROR, including the transient
  network errors the motion poll already treats as routine. On 2026-11-26 the
  box briefly could not resolve the vendor cloud host while four cameras were
  opening, and four ERROR lines paged the soak watcher; the serve loop retries
  a failed open anyway. A transient failure is now a WARNING and escalates to
  ERROR once a run of them - at least three in a row - has gone on for 60 s
  (failures further apart than half again the slowest open retry are separate
  runs); any other failure is still an ERROR at once. When the mqttConfig2
  broker stands in for a failed getServerUrlConfig, the call succeeds and says
  so on its own line (`getServerUrlConfig failed: ...; using the mqttConfig2
  broker`), a WARNING for a transient failure. The line keeps its prefix and
  still names the exception type.
- **A session whose camera has moved to a newer open is not nudged.** When a
  second SDES session opened on a camera whose first was still open (the
  validation run's snapshot beside a running stream), the camera sent its
  media to the new one, and the first session's bridge took the silence for a
  stall and sent three LIVING nudges, pulling against the newer session; seen
  on all three SDES cameras in one run. A session is no longer nudged once a
  newer open on the same camera has had media more recently than it, and says
  so once. A newer open with no media yet does not count, so a real stall is
  still nudged. The stall and nudge lines now name the camera.
- **No blind 1.5 s wait when ffmpeg is slow to bind its ports.** The SDES
  open waited up to 3 s for ffmpeg's loopback ports and then slept a fixed
  1.5 s; that happened on 4 of 6 opens in one run. The port probe was not
  missing a bind: ffmpeg binds 0.0.0.0, the probe's 127.0.0.1 collides with
  it, and on the same host the probe saw the bind the moment ffmpeg made it.
  ffmpeg itself started late on a loaded host. The open now keeps polling and
  goes on as soon as the ports are bound, up to the same 1.5 s for a live
  session; behind the SD playback media hold it waits for the bind (up to
  10 s), since releasing held packets into unbound ports would drop them.
- **`scripts/live_validate.py` shows a real media count for SDES cameras.**
  The per-camera line printed `frames=` from the on_frame count, which only
  the DTLS path calls, so every SDES camera showed `frames=0` beside
  `decoded=180-390`. An SDES camera now shows the bridge's forwarded
  `packets=`; the JSON report keeps both fields.
- **`scripts/live_validate.py` no longer logs into the account's lights.** It
  built a device client for every device to find the cameras, and a light's
  client starts LAN discovery and logs into the light: 36 login errors,
  lan_retry give-ups and dead addresses in one run. Cameras are now picked
  from the cloud records, and no client is built for anything else.

### Changed
- **A busy camera nobody is watching is let go.** When a camera's viewers
  are all taken (the AiDot app, an Alexa screen) it refuses an open with
  `-50002` / `-50015`, and both keepalive loops retried that forever on a flat
  wait with no look for a viewer in between. A keepalive nobody was watching
  (a start-up warm-up, a view long closed) took the camera back the moment the
  other viewer let go, and that viewer was refused when it next asked. A busy
  refusal now goes by the idle release's rule: with a release window set and
  no viewer known for it (at least `AIDOT_STREAM_STARTUP_GRACE_S` until one has
  been seen), the keepalive goes dormant and says so at INFO, and the next view
  starts it again. A window of 0 retries as before, as does a camera someone is
  watching or one whose viewers cannot be counted (mains).
- **A DTLS recording to `.mp4` is copied, not re-encoded.** Only MPEG-TS
  outputs used the copy recorder; any other suffix, `.mp4` included, went
  through aiortc's MediaRecorder, which decodes and re-encodes with libx264 and
  was measured keeping about half the frames. An `.mp4`, `.m4v` or `.mov`
  `output_path` now records through the same copy mux into an MPEG-TS beside
  it (`<path>.ts`, or `<path>.1.ts` and so on if that name is taken - an
  existing file is never written over), and its packets are copied into the
  requested container in process with PyAV (`+faststart`, HEVC tagged `hvc1`),
  so the file opens in any common player and no ffmpeg binary is needed. A
  capture whose audio never arrived converts as video only. The session
  releases the camera before the copy starts and `stop()` returns once the
  file is there - unless the capture's last writes were still going after
  `stop()`'s 10 s wait, which is logged, and then the file follows when they
  finish. If the conversion fails, or the capture failed to write, the `.ts`
  is kept and a WARNING names it and says why. `.ts` recordings and other
  containers are unchanged.

### Documentation
- **`async_sleep_camera()` does not make a battery camera sleep sooner.** Its
  docstring said it sent the camera "back to sleep now". Measured on three
  A001513 cameras against the camera's own `sleepStatus` report, the camera
  sleeps about 28 s after its last keep-alive renewal whether the sleep is sent
  or not, and no variant of the request (other body, other API host, MQTT,
  `setKeepAliveTime` 0) changes that. The method is unchanged; its docstring and
  docs/CAMERAS.md now say what it does.

## [1.5.0]

DTLS cameras (the A000088 / M3 Pro) now have their certificate checked: each
camera's certificate is learned on first use and pinned once it repeats, so a
device that stands in for the camera on the network is refused. A camera whose
certificate changes every session keeps streaming as before. The pins live in
memory unless the host passes a store; Home Assistant integration 2.45.0 and
later keeps them across restarts. On the real fleet the certificate was the
same on every session on firmware V1.05.09 and V2.00.01, and across a reboot
on V1.05.09.

### Security
- **DTLS cameras' certificates are now pinned per camera.** The A000088's
  signaling carries nothing to check its DTLS certificate against, so unless
  `AIDOT_DTLS_PINNED_FP` was set, any certificate was accepted and someone on
  the network path could stand in for the camera. Each camera's first
  certificate is now recorded, and pinned once the same certificate has been
  presented on 3 handshakes in a row; after that any other certificate fails
  the handshake. A certificate that changes before it is pinned starts the
  learning again, so a camera that makes a new certificate every session keeps
  streaming, unverified as before, with one warning. Turn learning off with
  `AIDOT_DTLS_PIN_LEARN=0`. `AIDOT_DTLS_PINNED_FP` still works and wins.
  A refused handshake fails the open at once with `AidotDtlsPinMismatch`,
  rather than after the whole ICE wait. An answer that echoes the client's
  own fingerprint, instead of leaving the line empty, is handled like the
  empty shape: the pin decides.

### Added
- `CameraClient(..., dtls_pin_store=...)`: where the learned pins are kept.
  Any object with synchronous `get`, `set` and `delete`, holding JSON-safe
  records, so a host can persist them in its own storage. The default,
  `MemoryDtlsPinStore`, keeps them for the life of the client. Both
  `DtlsPinStore` and `MemoryDtlsPinStore` are exported from the package root.
- `CameraDeviceClient.dtls_pin` (the camera's pin record) and
  `CameraDeviceClient.forget_dtls_pin()` (drop it after a camera reset, so the
  next open learns the new certificate).
- `AidotDtlsPinMismatch` (an `AidotNegotiationFailed`), raised by an open whose
  handshake a pin refused, and the stream-health end reason
  `dtls_pin_mismatch`.

## [1.4.1]

No change in behaviour on any path: the same bytes go out, with less work per
frame, and the internals are tidier.

### Changed
- **Faster per-frame work on the stream path, with the same bytes out.** The
  H.264 keyframe check, the Annex-B split, the A-law level measurement and
  the RTP packet build do less interpreter work per frame and per packet.
  Each is tested against the previous implementation on about 20,000 inputs.
- Internal cleanup with no change to the public API: one cloud-request helper
  in place of seven copies of the fetch-and-retry code, and shared helpers for
  the event-recording request, the device-action envelope, sequence ids,
  background tasks, account-notice parsing, recording timestamps, serve-URL
  parsing and session stop.

### Removed
- Private names only: `_async_http_wake` (nothing called it; the wake goes
  through `_async_http_low_power`), the unread `fast_liveplay` parameter of
  `_sdes_liveplay_echo_timeout` and the unread `abandoned` parameter of
  `_should_skip_doomed_serve`.

## [1.4.0]

### Added
- **`CameraDeviceClient.stream_health`** and
  **`add_stream_health_listener(callback)`**: a read-only account of what a
  camera's background stream is doing, so a consumer can tell a camera that is
  connecting from one that is retrying, dormant or switched off without
  reading private attributes. `stream_health` returns a `StreamHealth`
  (exported from the package root) with `state` (`idle`, `connecting`,
  `waking`, `streaming`, `retrying`, `dormant` or `off`), `last_connect_s`
  (seconds from the start of the open that succeeded to first media),
  `last_end_reason` (why the last session or open attempt ended, one of
  `aidot_cameras.camera.stream_health.STREAM_END_REASONS`), `retry_delay_s`
  and `failures`. The listener is called on the event loop on every change,
  and only on a change. `waking` is `connecting` on a battery camera; `off`
  is the camera's own power switch. On a DTLS camera `streaming` means video
  a viewer can use has arrived: a session with audio alone stays `connecting`
  and ends as `no_video`. `retry_delay_s` is the longest the loop will wait
  before it reopens, so for a camera the cloud reports offline it is the
  offline hold (`AIDOT_OFFLINE_PROBE_S`) where the loop takes one, not the
  backoff. Quick retries that belong to one connect (a camera not ready yet,
  a wrong-codec reopen) read as `connecting` on every camera, and a
  wrong-codec reopen is not counted in `failures`. After
  `async_stop_streaming` the state stays `idle` until the stream is started
  again. The serve loops' pacing is unchanged. Documented in
  `docs/API-STABILITY.md`.
- **`async_get_firmware_info()`**: the app's read-only firmware version query
  (`getVerListReq` on the `ota` service). Returns a `FirmwareInfo` with the
  installed and the offered version, or `None` when the cloud gave no usable
  answer. Nothing is installed: the update itself stays in the AiDot app. The
  cloud answers by itself, so the query works for a sleeping or offline
  camera too and wakes nothing. It returns as soon as the reply arrives;
  `timeout` (8 s) only bounds the wait for one. The request is the app's; the
  reply was measured live on mains and battery cameras.

### Fixed
- **Card thumbnails end at the JPEG end marker.** Each 0x4ba reply is a valid
  JPEG followed by 4 more bytes (measured on a camera). Decoders stop at the
  end marker, so pictures rendered, but a strict consumer could object.
  `parse_sd_thumbnail`, and so `async_get_sd_thumbnails`, now drop what
  follows the end marker when it sits within 16 bytes of the end. Only that
  tail is searched, because an embedded preview carries an end marker of its
  own earlier in the data; within the tail the first marker is the cut, so
  appended bytes that themselves read ff d9 go too. A payload that is not a
  JPEG, or has no end marker that close to the end, is returned as it was.
- **A serve that cannot start releases the camera.** When the DTLS serve's
  listener or the SDES serve relay failed to start with anything but a bind
  error (a host out of threads), the loop's task died with the stream still
  marked active: the stream URL kept answering, `start_keepalive` did
  nothing, and a battery camera's keep-alive kept renewing. It now ends like
  any other error inside the loop: logged, the camera released until the next
  view, `stream_health` `idle` with `last_end_reason` `error`.

## [1.3.4]

### Added
- **`AIDOT_SDES_NO_PROBE_GRACE_S`**: an opt-in, off-by-default faster abandon
  for the `no-probe` first-media stall (the camera answered but its ICE agent
  sent no STUN probe, so nothing nominates and the trigger never arms). That
  shape never recovers, so a weak-link battery camera that stalls this way
  often can cycle to the retry's fresh offer sooner, inside its wake window.
  It acts only when set strictly below `AIDOT_SDES_NO_MEDIA_GRACE_S`; at the
  default (equal to it) the check never fires and behaviour is unchanged. A
  slow-but-progressing open sends probes, so it is never this shape and is
  never clipped.

## [1.3.3]

### Fixed
- **Card thumbnails now work.** The 0x4b9 request names each recording by its
  start as epoch **seconds**; 1.3.0 sent epoch milliseconds, so the camera
  matched no recording and returned no picture - the reason the feature was
  blank in integration 2.41.0 and removed in 1.3.2. The binary format, the
  data channel and the 0x4ba reply parse were already correct. Re-added with
  the one-value fix and measured live (an SDES camera returned real JPEGs for
  seconds, empty replies for milliseconds). The picture arrives over the same
  WebRTC/SDES data channel the session already uses - no TUTK or native code.

## [1.3.2]

### Removed
- Card-recording thumbnails were removed here after they shipped blank in
  1.3.0/2.41.0. 1.3.3 re-adds them with the epoch-seconds fix; this version
  stands as the point where they were briefly absent.


## [1.3.1]

Measured on the first 1.3.0 deploy: during a battery camera's live view the
cloud sends a `devEventNotif` for the camera every 5 s - a session heartbeat,
not a detection - and the app itself reads `devEventNotif` only for a lights
feature (`rhythmsClose`). 1.3.0 poked the motion poll on every notice, so the
cloud event list was polled every 5 s for as long as the view ran, with an
INFO line each time.

### Fixed
- An event notice pokes the motion poll only when its event name says
  detection (motion, human, person, pet, sound, alarm, detect, vehicle, ring,
  doorbell, pir, cry), at most once per 10 s. Each new event name is logged
  once per camera at INFO, so the names the cloud uses can be read off a log.

## [1.3.0]

The last of the app's camera traffic the library did not speak
(docs/PROTOCOL-INVENTORY.md): thumbnails and deletion of card recordings, and
the cloud's event notices. Stream paths are unchanged.

### Added
- **`async_get_sd_thumbnails(records)`**: the pictures the camera holds for
  card recordings, over a live session, as the app asks from its live screen
  (control command 0x4b9: a request channel then each recording's start as
  epoch milliseconds; one 0x4ba reply per picture carrying the channel, the
  start and the JPEG). Keyed by record; a recording without a picture is
  simply absent.
- **`async_delete_sd_recordings(records)`**: delete card recordings, as the
  app's delete does (0x4b7: a 14-byte head then each recording's STimeDay and
  index; 0x4b8 answers one byte, 0 for done). True, False for refused, None
  for no session or no answer. Destructive; a consumer should confirm first.
- **`async_watch_events(callback)` / `async_stop_watching_events()`**: call
  back on the loop when the cloud announces an event for this camera on the
  account's topics (`devEventNotif`, `eventNotify`), and
  **`poke_motion_poll()`**, which makes the motion poll run now. Whether
  these cameras announce events there is not yet measured; the watch costs
  nothing when they do not.

### Changed
- The cloud event-clip lookup logs the reply's code and URL count at DEBUG,
  not the reply itself (which carries the clip's signed CDN URL).

## [1.2.0]

One addition to the public surface, for scheduled views of battery cameras.

### Added
- **`async_sleep_camera()`**: send a battery camera back to sleep now, the
  app's ``wakeUpOrSleep(..., sleep)``, through the same cloud low-power
  endpoint `async_wake_camera` uses with ``status: "sleep"``. The camera
  otherwise sleeps about 25 s after its last keep-alive. A no-op on mains
  cameras. Pairs with `async_wake_camera` for a scheduled recording: wake
  ahead of it (a battery camera's wake can take 40 s or more, which a 60 s
  recording window otherwise spends waiting), record, sleep.
- **`async_keep_awake(seconds)`**: renew a battery camera's keep-alive every
  10 s for a while after a wake, as the app does between its wake and its
  live view, ending early once a stream of ours takes over. A wake alone lets
  the camera sleep again about 25 s later.

### Changed
- **A battery camera's keep-alive is renewed every 10 s during a stream**, the
  app's cadence (measured in its live screen), where it was every 20 s against
  the camera's 25 s window: a renewal lost to a slow request no longer risks
  the camera sleeping mid-view.
- **A refused wake or sleep is said at WARNING** with the status, where it
  was a bare False with the detail at DEBUG; and the retry no longer waits a
  second after its last attempt.

## [1.1.1]

Two things the official app does that the library did not (the camera's own
power switch, and acting on the cloud's device-removed notice), a fix to the
controls for callers of the public open, and the app's third quality value.
The stream paths are unchanged apart from the serve loops pausing while a
camera is switched off.

### Added
- **The camera's power switch: `status.powered` and `async_set_power(on)`.**
  The `TurnOnOff` property, the one the official app writes most (its live
  screen's switch), read into `CameraStatusData.powered` and written by
  `async_set_power`. Off, a camera stays on MQTT and keeps taking property
  writes but will not stream (no webrtcResp; measured on an A000088), so the
  serve and keepalive loops now treat "switched off" as they treat
  cloud-offline: open failures at DEBUG and a pause until it is switched
  back on, instead of retries.
- **`async_watch_unbind(callback)` and `async_stop_watching_unbind()`.** The
  cloud announces a device removed from the account (`devUnbindNotif`) on
  the account's topics, and the app acts on it at once; the listener rides
  the persistent MQTT connection and calls back for this device's notice, so
  a consumer need not wait for its next device-list poll.
- **`async_set_resolution("auto")`**, the third arm of the app's picker
  (quality 16). The camera records whichever of hd, sd or auto it was last
  sent as its `StreamType` property ("0", "1", "2"), keeps it across sessions,
  and the app reads it back for its label; so the setting is shared with the
  app even though the encode does not change for it on the cameras measured.

### Changed
- **`docs/RELEASING.md`** is the release routine from here, with a docs and
  wiki review before every release; **`docs/PROTOCOL-INVENTORY.md`** lists
  every message between the app and the cameras against what is implemented.
- **`_upstream.DEVICE_STATE_IS_UPSTREAMS` is back**, as `False`: the public
  integration's tests (2.37.x, 2.38.x) read it to shape their stub, and the
  library's own CI runs that suite. The downstream job now runs the 2.38.0
  suite rather than 2.37.15's.

### Fixed
- **Controls ride the session `async_open_webrtc_stream` returned.** The
  resolution, PTZ and speaker controls looked for the session on an attribute
  only the serve loop sets, so a caller of the public open had each answer
  "not streaming" with frames flowing. The open records its session and the
  controls use it while it is up.

## [1.1.0]

The consolidation of the camera code against the official app's protocol,
carried out as the 1.0.0 soak ran, now that 1.0.0 is cut. A minor version
because it adds to the public surface (firmware version, the offline question,
the encoder probe and the go2rtc API below) and reworks the insides of both
transports, and a minor rather than a patch because an integration written
for 1.0 is not promised to run on it: the go2rtc registration API moved into
this library and the integration built against it (2.39.0) requires `>=1.1.0,
<1.2`. Every MQTT operation now rides the one persistent connection with no
per-operation fallback, the SD listing collects its pages through one
registration, and both transports send AVIO commands through one function
each, all on default paths. It runs on the reference installation before the
integration that carries it is published.

### Added
- **`CameraDeviceInformation.firmware_version`**: the firmware version the
  cloud reports (`firmwareVersion`, or `deviceInfo.firmwareVersion`), or None.
- **`CameraDeviceClient.cloud_reports_offline`**: True only when the cloud has
  explicitly reported the camera offline, the question the serve loops ask.
- **`hwaccel.probe_encoder()` and `hwaccel.cached_encoder()`**: a hardware
  H.264/H.265 encoder proven by a test encode on this host, as an
  `EncoderPlan(input_args, output_args)`: the arguments for before `-i` and
  after it, which for VAAPI are the render node, the `format=nv12,hwupload`
  filter and the codec. VAAPI is tried ahead of QSV. `SOFTWARE_ENCODER` (both
  empty) means software; `AIDOT_DISABLE_HWACCEL` answers it. Cached on disk
  with the decoder verdicts.
- **`go2rtc.async_ensure_stream` and `go2rtc.async_remove_stream`: one locked
  write path to go2rtc.** `async_ensure_stream(client, name, source=None, *,
  recreate=False)` sends the optional DELETE (`recreate`, for a camera whose
  H.264 parameter sets change between sessions) and the PUT under the
  server's write lock, so no other write lands between them, then, only if
  the PUT is rejected, the stream-list check. It returns an `EnsureResult`
  (`outcome`: `REGISTERED`, `UNCHANGED` for a rejected PUT on a stream go2rtc
  already holds, or `FAILED`; `ok`). `source=None` defines the stream
  with `PLACEHOLDER_SOURCE`, for a stream whose media is published into it.
  The Home Assistant integration now registers through it instead of its own
  copy, and `prefer_go2rtc` (the standalone `_register_with_go2rtc` path) and
  stream removal on stop go through the same calls. The request sequence
  go2rtc sees is unchanged.
- **Experimental, off by default: MQTT credentials the way the app fetches
  them** (`AIDOT_MQTT_CONFIG2=1`). `GET /v25/commons/mqttConfig2` with
  `sessionType=App` and a per-install 21-character `sessionId`, generated once
  and kept in `<AIDOT_TOKEN_FILE>.mqtt-session-id`, or without a token file
  in login_info as `mqttSessionId`, so it survives a Home Assistant restart. The reply's clientId, password and broker host are
  used; on any failure the `/commons/userConfig` chain runs as before, and
  `getServerUrlConfig` is still called for the SDES srflx address. One INFO
  line names the source, with the clientId and sessionId masked. The hope is
  a separate clientId per install, so Home Assistant, the CLI and the phone
  stop evicting each other from the broker; that is unverified. Unset, nothing
  changes.

### Changed
- **A DTLS session's end says why.** The "ended after Ns - waiting" line (and
  the give-up warning) now name what stopped it - the connection's state,
  the publish ending, no video, or an idle release - and how long before the
  end media last arrived, so a camera that stopped sending reads differently
  from a link that dropped under a flowing stream.
- **A missing broker URL reads as a missing connection.** A device command,
  device-action query or attribute read no longer checks for the URL first;
  all three go through one persistent-connection request, so with no URL an
  attribute read logs the transport failure and returns the device list's
  properties (it returned None), as it already did with no connection.
- **`AIDOT_MQTT_CONFIG2`: the fallback broker URL takes the plaintext gate.**
  When getServerUrlConfig fails and the mqttConfig2 host is used instead, a
  non-TLS URL is now refused unless `AIDOT_ALLOW_PLAINTEXT_MQTT` is set, and
  logged, as the main path always did. getServerUrlConfig and the credential
  fetch now run concurrently. The clientId, host and password that endpoint
  issues are kept together in one runtime-only record, so its clientId is no
  longer persisted; `mqttClientId` in stored login_info is userConfig's.
- **Deprecated knobs warn from one place, one line per knob.** Each of the
  eight accepted-and-ignored variables now logs its own WARNING, once per
  process, naming what replaced it. `AIDOT_PERSISTENT_MQTT` warns when it is
  set to any value, not only when it is set off.
- **One MQTT connection, and no fallback that evicts it.** Commands, attribute
  reads, device-action queries and stream-open signaling use only the
  account's persistent connection. The per-operation session they fell back to
  when it failed (and that `AIDOT_PERSISTENT_MQTT=0` made the default)
  connected with the same `mqttClientId`, and the broker allows one session
  per id, so every fallback evicted the persistent connection it was standing
  in for. Now an operation that finds no connection reports failure: a command
  returns False, an attribute read logs the transport failure and returns the
  device list's properties, a stream open raises `AidotMqttUnavailable`.
- **One named table of AVIO command ids** in `camera/constants.py`, named after
  the app's `AVIOCTRLDEFs` (`IOTYPE_USER_IPCAM_SPEAKERSTART`,
  `E_CMD_AVIO_CTRL_SESSION_MODE_REQ`, `CMD_AVIO_CTRL_HEARTHEAT_REQ`, ...), in
  place of the numbers spread across eight modules. The existing names
  (`SETSTREAMCTRL_CMD`, `LISTEVENT_REQ_CMD`, `RECORD_PLAYCONTROL_REQ_CMD`, ...)
  stay as aliases. No value changes.
- **One AVIO send per transport.** On DTLS every control frame (session
  commands, LIVING's PLAY_START, AUDIOSTART, the speaker, the heartbeat) goes
  through `webrtc.dtls_send_avio`; on SDES the heartbeat, the speaker and the
  session commands go through the bridge's one encrypted-SCTP sender. The
  heartbeat keeps its random seq, as the app's does; everything else keeps the
  dSeq counter. Same bytes on the wire.
- **The SD listing collects its pages with one registration** instead of 64
  waiters registered up front, until the listing reports its end, as the app
  reads `listEventEndFlag`. Same pages, same limits.
- **The SDES first-media wait has two early-abandon timers, not four.** The
  battery stale-offer timer (`AIDOT_BATTERY_STALE_OFFER_GRACE_S`, from the
  camera's first sighting) is unchanged. The unreachable-nominee, no-probe and
  trigger-unacked rules all waited 20 s, each from its own event (nomination,
  the answer, the LIVING send), and each fired only on its own shape; they are
  one timer now, `AIDOT_SDES_NO_MEDIA_GRACE_S` (default 20, `0` disables): no
  media 20 s after the camera's answer ends the attempt, whatever the shape.
  The stall WARNING still says which shape it was (`abandoned:
  unreachable-nominee`, `no-probe` or `trigger-unacked`, the same words as
  before), and `abandoned: no-media` for an attempt where the camera acted on
  everything and still sent nothing, which used to run the full 75 s. The
  INFO status lines for the three old shapes are unchanged. Measured
  2026-09-22 to 10-09, every one of 165 first medias arrived within 9.5 s of
  `webrtcReq`.
- **The DTLS serve loop paces failed opens on one backoff.** Two mechanisms
  did this before: a slow probe that widened the interval to 600 s after
  five failures, and the offline pause the SDES and JPEG keepalives use. Now
  one jittered backoff runs from 15 s up to a 600 s cap, and at the cap
  every wait is between 540 and 600 s, so a camera that never opens is
  probed no more often than before. An ICE failure keeps its
  `AIDOT_BUSY_RETRY_S` (45 s) floor. A camera the cloud reports offline
  waits the cap at once, ending early (not before the floor) when the cloud
  reports it back. At the cap the WARNING drops to an INFO line every sixth
  failure. Unchanged: a busy refusal still waits a flat
  `AIDOT_BUSY_RETRY_S` without moving the backoff, and a cold encoder still
  gets four quick 3 s retries first.
- **One count decides when a DTLS camera's sessions are not worth
  reopening.** A session fails when it ends within
  `AIDOT_DTLS_SHORT_SESSION_S` (30 s) or is known to have delivered no
  video; the rc71 wait after one (30 s, then 30-45 s) is unchanged, and a
  session with no video canary and no watchdog verdict is still not counted.
  After `AIDOT_DTLS_FUTILE_VIDEO_LIMIT` (5) failures in a row the serve goes
  dormant, as five video-less sessions already did. That is new for
  sessions that keep dying short with video: they were reopened every
  30-45 s for as long as the keepalive ran. A fresh live view reopens a
  dormant camera; the count is kept on the camera, so one still failing goes
  dormant again after one more failed session, and a session that lasts with
  video starts the count again.
- **The DTLS mux encodes its AAC with the publishers' encoder**
  (`aac_track.AacEncoder`) instead of its own decode, resample and FIFO
  chain. Same timestamps packet for packet, the same silence for lost audio,
  and the same level normalizer before it; the AAC is now 64 kbit/s, as the
  direct publish's is. A recording's last partial AAC frame is flushed as it
  was.
- **One publish sink for both direct publishers.** The DTLS and SDES
  publishers each carried their own AAC feed and idle tick, video media clock,
  HLS TS tee clock and AAC stats; both now hand what they publish to one
  `PublishSink`. The SDES publisher still forwards the camera's packets as
  they come rather than rebuilding frames, so a lost packet stays a glitch
  and not a frozen frame. Two visible differences: the DTLS publish's AAC
  line at the end of a session now reads like the SDES one (`AAC N frames /
  N s / N silence-filled / N trimmed / N re-anchors, AAC start aligned +N
  ms`), and a failure inside the in-sync HLS TS no longer ends a DTLS
  publish (it never ended an SDES one).

- **The SDES direct publish serves from the camera's answer.** With the
  answer in hand it launches at the first video packet: it no longer waits
  the 8 s grace after an abandoned first-media wait (an attempt with no video
  goes straight to the retry), and the audio wait is decided after the
  serve is (an H.265 session, which keeps ffmpeg, now gets ffmpeg's 1 s
  audio wait). Audio still prefers the type seen on the wire: a packet of
  the other G.711 law than the one announced from the answer (the bridge
  stamps TUTK-framed audio as PCMA whatever the answer said) is converted
  instead of dropped, counted as `law_converted` in the publish stats. The
  ffmpeg serve (H.265, recordings, snapshots) keeps both waits.

- **The SDES bridge starts without waiting for the camera's answer.** The
  open waited up to 8 s for the `webrtcResp` before starting the bridge, and
  nothing answered the camera's binding requests while it did. The bridge now
  starts right after the STUN responder window (kept: it answers the
  camera's first probes), and an answer that lands later is applied when it
  does - in the first-media wait, or once the serve is up for a camera that
  streams before it answers: the camera's SRTP keys and data-channel flag, a
  nomination from it, its credentials for the bridge's 2.5 s nomination
  tick, and the off-subnet warning. A camera that refuses (-50002/-50015) is
  still stopped by the first-media wait's check.

- **Not shipping: one SDES TURN allocation, trickled after the offer.** An
  earlier entry here announced that the auto connection mode would make one
  TURN Allocate on the audio socket after `webrtcReq` and trickle the relay,
  in place of the two Allocates (audio and video) made before the offer.
  Measured live it was slower: on the A001064 PTZ first media came at +5.3
  to +6.3 s instead of rc71's +2.9 s, with video arriving 4.2 s after the
  bridge started instead of 1.7 s, about 2.3 s lost on every cold open (the
  A001513 L2s, the relay-only one included, showed no difference). Auto mode
  is back to rc71's behaviour: both sockets are allocated before the offer
  and the offer carries both relays (`TURN relay pre-allocated (offer)` and
  `signaling-wait[...] sdes-turn-prealloc ... allocated=2` in the log).
  Kept from that work: the post-offer allocate retry (when the pre-offer
  one got nothing) keeps the camera's STUN probes it reads, at most 32 and
  only packets with the STUN magic cookie, for the STUN window to answer
  first; and the window reads its sockets lazily, so a socket it has not
  read when SRTP ends it keeps its packet for the bridge.

### Deprecated
- **`AIDOT_PERSISTENT_MQTT`** is accepted and ignored; set to
  `0`/`false`/`no`/`off` it logs one warning. See above.
- `AIDOT_SDES_ECHO_WAIT_S`, `AIDOT_SDES_UNREACHABLE_NOMINEE_GRACE_S`,
  `AIDOT_SDES_ANSWER_PROBE_GRACE_S` and `AIDOT_SDES_TRIGGER_GRACE_S` are still
  accepted and are ignored; one warning per process names any that are set.
  The echo wait is gone, and the three graces are replaced by
  `AIDOT_SDES_NO_MEDIA_GRACE_S`.
- `AIDOT_DTLS_SLOW_PROBE_THRESHOLD`, `AIDOT_DTLS_SLOW_PROBE_INTERVAL_S` and
  `AIDOT_DTLS_SLOW_PROBE_LOG_EVERY` are still accepted and are ignored; one
  warning per process names any that are set. `AIDOT_DTLS_SLOW_PROBE_CHUNK_S`
  stays, now for every long wait of the serve loop.

### Removed
- Code nothing called: `protocol._mqtt_session`,
  `_mqtt_session_with_status`, `_mqtt_session_sync` (the per-operation
  session) and `_mqtt_get_playback_server_info`; `build_tmmbr` and
  `decode_tmmbr_bitrate`, whose knob was already gone, with their tests;
  `decode_remb_bitrate` and `decode_nack_seqs`, which only tests used and which
  now live in `tests/rtcp_decode.py`.
- The `_upstream` names left over from upstream 0.3.54-0.3.55
  (`HAS_TYPED_ACCOUNT`, `UserInformation`, `DEVICE_STATE_IS_UPSTREAMS`,
  `HAS_READ_DATA_SEAM`, `HAS_SHARED_DISCOVERY_MAP`,
  `broadcast_protocol_args`). `UPSTREAM_SHAPE` stays, because the integration's
  diagnostics report it.
Soak: resets the clock. The SDES open loses paths that never ran in the field,
and its first-media wait is abandoned on one rule after the answer instead of
three; both supported SDES models (A001513, A001064) need a live check.
- **The SDES `webrtcReq`-echo wait, the `webrtcResp` built from it, and the
  quickConn retry that re-sent it.** The official app never publishes a
  `webrtcResp` on SDES; it hands the session to its WebRTC stack. Across 18 h of
  one deployment the 17 opens that took the wait timed out 17 of 17 and all
  streamed. With it go the 20 s and 5 s branches of the ICE responder window
  (it is always the 2.5 s one now), the second-answer wait and ffmpeg restart
  that only an echo armed, and `AIDOT_SDES_ECHO_WAIT_S`. A001064 opens no
  longer wait 0.25 s for it. A later camera `webrtcResp` that carries a new
  SRTP key is still adopted; the bridge decrypts with it, and the serve, which
  reads plain RTP, is no longer restarted for it.
- **The SDES-to-DTLS fallback.** An SDES open that got no answer, or saw an
  echo and then no ICE, raised an internal error and the open was retried over
  DTLS for any camera not flagged `isDTLS=0`. The official app has no such
  fallback, and the echo-gated half could not fire. An SDES open with no answer
  now carries on with ffmpeg, as `isDTLS=0` cameras always did. A refusal
  (`-50002`/`-50015`) is still raised as `AidotCameraBusy`.
- **The RTP/SAVP serve, where ffmpeg decrypted SDES media from our offer's
  keys.** Every supported SDES model is in `_PLAIN_RTP_MODELS`, where the bridge
  decrypts and ffmpeg reads plain RTP. An SDES camera of any other model now
  fails at the start of the open with `AidotStreamOpenError` naming the model,
  before an offer is sent, instead of opening a session nothing could decrypt.
  **This includes the A001108 and A001360 battery cameras:** they are
  recognised and flagged SDES but have never been seen live, and they now
  refuse every stream open with that named error until their framing is
  confirmed and they are added to `_PLAIN_RTP_MODELS`.
Soak: resets the clock. The changes are to how every DTLS camera's media is
served (pull, stdout and RTSP push), once the reference installation runs it.
- **The DTLS serve runs no ffmpeg.** With the direct publish off, a DTLS
  `rtsp://` push went through `ffmpeg -c:v copy -c:a pcm_alaw`: the camera's
  A-law was encoded to AAC by the mux and transcoded back to A-law by ffmpeg.
  The `-` (stdout) serve, and an `http://` serve whose port could not be
  bound, also went through an ffmpeg `-c copy` hop. Now:
  - `-` writes the mux's MPEG-TS to stdout as it is muxed, so
    `aidot-go2rtc <dtls-id> -` behind a go2rtc `exec:` source needs no
    ffmpeg. A failed write to stdout (its reader has gone) releases the
    camera until the next view instead of starting another mux into it.
  - a DTLS `rtsp://` push is always the direct publish: H.264 and the
    camera's A-law, plus the AAC track unless `AIDOT_PUBLISH_AAC=0`.
    `AIDOT_DIRECT_PUBLISH=0` (or `StreamSettings(direct_publish=False)`) no
    longer changes it; it still applies to SDES pushes, and still turns off
    the in-sync HLS TS, which the publish feeds.
  - an `http://` serve whose port cannot be bound, or a serve URL that is
    none of the three (`https://`, `rtsps://`), releases the camera with the
    reason at ERROR instead of starting ffmpeg.
- **`_DirectTsServer`**, and the serve relay in front of the DTLS pull serve.
  A DTLS camera's `http://` serve (the default with only Home Assistant's
  bundled go2rtc) is now its `TsChannel` on the advertised port
  (`ts_fanout.TsServer`), bound from the start of the stream to its end, as
  the relay held the port before. Unchanged: a pull that dials during the
  camera's handshake connects and waits for its response until the first
  mux is writing; a consumer starts at the next keyframe after the stream's
  tables; and a consumer that read one serve cycle's stream is disconnected
  when the next cycle's mux starts, so it reconnects to a stream it can
  decode. Changed: a slow consumer no longer holds up the mux (each has its
  own buffer, resynced at a keyframe past 4 MB), a consumer that joins while
  another is reading no longer cuts the first one off, and a consumer still
  waiting for its keyframe when a cycle ends keeps waiting rather than being
  closed. The fallback that started a consumer on the container's
  random-access flag when no keyframe signal came within 5 s is gone: the
  mux always signals. `AIDOT_SERVE_RELAY` now applies to SDES serves only.

### Fixed
- **A good session the viewer leaves starts the DTLS failure count again.**
  The count of short sessions in a row that sends a serve dormant
  (`AIDOT_DTLS_FUTILE_VIDEO_LIMIT`) was reset only by a session that ended on
  its own after lasting with video; one released because its viewer left was
  never paced, rightly, but left the count standing, so four short sessions
  could stay counted against a camera across a day of good ones. Review
  finding on this release.
- **A mqttConfig2 lookup that fails is handled like any other failure of the
  broker lookup**: logged, and the open raises its usual "MQTT unavailable"
  rather than the bare exception. Opt-in path (`AIDOT_MQTT_CONFIG2`); review
  finding on this release.
- **A stdout DTLS serve (`aidot-go2rtc <id> -`) no longer stops at the first
  session end.** The cycle closed its stdout duplicate before the mux's final
  flush, and that failed write was read as the reader having gone, so the
  serve released itself whenever a session ended.
- **A001064 cold open back to about +2.9 s to first media (was +5.4 s).**
  Removing the webrtcReq echo wait changed when the camera's first STUN
  probes reach the bridge, which made the PTZ about 2.5 s slower. The camera
  advertises only a host address this side cannot reach, and media flows on
  the address it probes from. The 250 ms echo wait used to leave those probes
  queued when the bridge started, so its first pass learned that address and
  nominated it at once. Without the wait, the first nomination tick ran on
  the TURN CreatePermission reply about 30 ms before the first probe. It
  nominated only the unreachable host, and the working address waited for
  the next 2.5 s tick, with LIVING and media waiting behind it. A newly
  learned peer-reflexive address now re-arms the tick, so it is nominated on
  the pass that learned it. Measured on four cold PTZ opens: +2.83 to +3.29 s,
  with webrtcReq to first media at 1.9 to 2.1 s, the same as before the
  removal. The L2 is unchanged at +5.2 s.

## [1.0.0]

The code released as `1.0.0rc72`, unchanged but for the version: it passed
the live gate on 2026-11-08 and has run on the reference installation since
2026-11-09. From here releases carry plain versions and no pre-release
suffix: a fix is a patch, a feature or refactor a minor, and only a break of
the public surface a major. The reasoning, and what replaces the two-week
soak bar, is in [docs/ROAD-TO-1.0.md](docs/ROAD-TO-1.0.md).

### Changed
- **Installing no longer needs `--pre`.** A bare `pip install
  python-aidot-cameras` now resolves this release rather than `0.17.2`.

## [1.0.0rc72]

Soak: resets the clock. One change, to the DTLS serve loop's pacing after a
session the camera ends itself.

### Fixed
- **A DTLS session the camera closes itself is reopened at once.** Viewed
  from outside its network, an A000088 ends about one session in three
  19.5-20.4 s after the handshake with a DTLS close_notify, while the path is
  still healthy (consent checks answered to the end, the same signalling and
  data-channel traffic as a session that runs on). The serve loop counted
  that as a short session: 30-45 s with no picture per close. A session the
  camera closed (RECEIVED_SHUTDOWN on its DTLS transport) after delivering
  video and living at least 10 s now reopens on the open gate, about 8 s back
  to picture as measured, and logs "camera ... closed its session". A camera
  that closes without video, within 10 s, or a fourth time in a row keeps
  the backoff.

## [1.0.0rc71]

Soak: resets the clock. The changes are to the DTLS serve loop's retry pacing on
every A000088, to when an SDES serve launches, to SD playback's end and to
talk pacing, once the reference installation runs it.

### Added
- **`StreamSettings`: stream settings per account client, not per process.**
  `CameraClient(..., stream_settings=StreamSettings(...))` takes
  `direct_publish`, `publish_aac`, `hls_direct_ts` and `sdes_video_pt`, the
  per-client form of `AIDOT_DIRECT_PUBLISH`, `AIDOT_PUBLISH_AAC`,
  `AIDOT_HLS_DIRECT_TS` and `AIDOT_SDES_VIDEO_PT`, and hands them to every
  camera the client creates (`CameraDeviceClient.stream_settings`). Exported
  from the package root. Values are checked when it is built.
- `AidotIceNotEstablished`, a subclass of `AidotNegotiationFailed`, raised
  when ICE does not connect in time; code that catches
  `AidotNegotiationFailed` still catches it.
- `AIDOT_DTLS_SHORT_SESSION_S` (default 30): how long a served DTLS session
  must last, with video, not to count as short.

### Changed
- **One precedence rule for those four knobs, on every path a camera reads
  them:** the client's setting, then the environment variable if it is set,
  then the default. The read sites that had no camera in hand (the direct
  publish, AAC and in-sync HLS switches, the SDES codec pin, the AAC track
  the publishers build) now take the camera's settings as an argument, so the
  publisher threads see the same value the open decided on. A client given
  nothing reads exactly as before, and the variables stay supported (see
  docs/ENVIRONMENT.md).
- **Docs: citations into the official app now point at the current APK.** The
  old `f0.java` references came from an older build; comments now cite
  `KVSWebRTCChannel.smali` and its inner classes by line. Several claims were
  wrong for the current app and are corrected: it does not resend `webrtcReq`
  (the resend timer is dead code - so the 0.12.16 entry saying the SDES peerid
  reuse was "mirroring the official app, which resends within one session" is
  wrong; our resend is our own choice); it does not reconnect on ICE
  failure/close/disconnect but shows a manual retry, with one automatic rebuild
  gated at 15 s; it numbers PTZ from the control counter, and the camera does
  check seq for SESSION_MODE; the app's 0x12 SD-list selector is only its
  event-mode branch (it sends 1 otherwise). No behaviour change.
- **A DTLS camera whose sessions keep failing fast is backed off, not
  hammered.** On 2026-11-04 an A000088's sessions died within seconds of
  opening for half an hour. A connected open reset the serve loop's backoff,
  so it was reopened on the bare 15 s gate every time; then opens stopped
  connecting ("ICE connection not established"), and every retry 15 s after
  one was refused as busy (-50002), because the camera still held the session
  it had accepted for the offer that never connected. Then it went offline.
  Pounding an A000088 like that is what can wedge its DTLS stack. Now a
  session that ends on its own within 30 s of its open succeeding, or without
  ever delivering video, is a short session, paced on its own backoff apart
  from failed opens: the loop waits 30 s after the first, then jittered
  between 30 and 45 s, so the 2026-11-04 cadence goes from a reopen every 15 s
  to one every 30-45 s plus the session's own life; capped at 45 s so that,
  typically, a viewer's pull held by the serve relay is still waiting when the
  reopen lands (the arithmetic, and when it does not hold, is by
  `_SHORT_SESSION_CAP_S` in camera/client.py). A session's life runs from its
  open succeeding to when it stopped serving (when its connection went bad,
  not when the disconnect debounce gave up), so a teardown cannot carry it
  past 30 s. A session that lasts 30 s and delivered video resets that
  backoff, whatever its last serve cycle did; one with no video canary to read
  counts as having delivered unless the presence watchdog declared it
  video-less. A session that never delivers video is paced only this way; it
  no longer also escalates the failed-open backoff. While it waits the loop
  keeps the camera's concurrent-stream slot (`AIDOT_MAX_CONCURRENT_STREAMS`),
  as a failed-open wait always has, and does not report the serve ready. Idle
  release is unchanged, the serve cycle's alone: a camera nobody watches whose
  sessions keep dying fast is reopened, each time after a 30-45 s wait plus
  its session time, for as long as its keepalive runs: the library does not
  bound it, the caller stops it (its viewer policy, or the entity being
  unloaded). Failed opens are paced, and reach the slow probe, exactly as
  before: an open that succeeds still resets that count. The threshold is
  `AIDOT_DTLS_SHORT_SESSION_S`.
- **After an open whose ICE never connected, the next open waits as long as
  after a busy refusal** (`AIDOT_BUSY_RETRY_S`, 45 s by default), and is
  otherwise paced like any failed open (backoff, slow probe, offline pause).
  The wait is a floor: neither the slow probe nor the offline pause, whether
  it ends early because the camera came back online or falls through to a
  probe open, cuts it short. Measured only after plain ICE failures: a
  shifted answer that did not connect keeps its 3 s not-ready burst, since it
  still connects about 1 in 7 on a quick retry. Only the serve loop's own
  retries get the floor; the other open paths (a live view, SD playback)
  retry as before. Nor does a setRemoteDescription failure after the camera
  answered, which also leaves a session held on the camera; releasing it on
  the camera side in `_abort_open` would be the general fix (a follow-up).

### Fixed
- **DTLS talk audio holds 20 ms per frame instead of drifting.** The DTLS talk
  track slept a relative 20 ms between frames, so the time spent building each
  frame and waking up was added to every one and the stream ran slow. It now
  paces against an absolute schedule on the monotonic clock, as the SDES pump
  does: each frame is due 20 ms after the last one was due, and a frame that is
  already late goes out at once and resets the schedule, so a stall is never
  followed by a burst.
- **A SPEAKERSTART ack the official app reads as "mic occupied" is logged as a
  warning.** The app treats an 851 with payload[1] == 0x64 as "talk failed, the
  camera's mic is occupied", toasts an error and stops talk. Every 0x0064 we
  have recorded came from a speaker that opened (M3 Pro, PTZ and an L2), and
  it is the only ack seen from the first two, so enforcing the app's reading
  would disable talk on them outright. `async_start_talk` still reports
  success; the warning names "mic occupied (another talk session still holds
  it)" so a live session can settle whether 0x64 lines up with talk that
  plays nothing.
- **`AIDOT_INCLUDE_SHARED_HOUSES=false` means off.** The knob was read as
  "anything but `0` enables", so `false`, `no` and `off` all turned it on and
  listed the devices of every house shared to the account. It now parses like
  the other default-off switches: `1`, `true`, `yes` or `on` enables it, and
  anything else, blank included, leaves it off.
- **A 630009 refreshes the token and a 21025 logs in again.** The app's HTTP
  retry refreshes the access token on 21026 and 630009 and sends the user back
  to login on 21025. The camera HTTP calls knew 21026, 21027 and 21041 only,
  so a 630009 or a 21025 was not seen as an auth error unless its desc said
  "login again". 630009 now takes the refresh path and 21025 the full
  re-login, as 21027 does. 21041 stays on the re-login path; it is upstream's
  code, not the app's, and the comments now say so. The scheduled refresh at
  90% of the token's lifetime is unchanged.
- **A lower-case model id is a camera everywhere.** The account listing and
  the CLI upper-cased the model id before looking for `IPC`; the TCP:10000
  login gate did not, so a camera listed as `lk.ipc...` would have been
  sent the light protocol's login. All three now ask one helper,
  `const.is_camera_model`.
- **`setDevAttrReq` carries `parentId` as the app's does.** The app's MQTT
  attribute write sends `parentId` (the record's `directId`, else its
  `parentId`) and publishes on the `directId` topic when there is one. The
  payload now carries `parentId` when the device record has either field, and
  the topic moves to `iot/v1/c/{directId}/...` only for a non-empty `directId`.
  A record with neither sends exactly what it did before.
- **An SD playback ends on the camera's PLAY_END, on DTLS as well as SDES.**
  The app ends a play when the camera sends a RECORD_PLAYCONTROL reply
  (0x31b) carrying command 7 (PLAY_END), unasked. The library ignored it and
  marked the end only from the all-ones frame time on SDES media, so a DTLS
  session never reported an end: a night clip the camera sends about four
  times faster than real time could only be ended by a caller's own timers.
  Both opens now listen for PLAY_END from before PLAY_START goes out, and
  `playback_ended` is True once it arrives, on both session types. On SDES
  the frame-time end still counts; either signal ends the play.
- **An SDES camera whose audio trails its video keeps its sound.** The ffmpeg
  serve (recordings, snapshots, H.265 sessions, and any serve with direct
  publish off) mapped audio only once an audio packet had arrived, waiting 1 s
  after the first video packet for one and launching video-only otherwise. An
  A001513 reachable only through the relay sent its first audio 1.14 s after
  its video, so it served the whole session silent. It still waits the 1 s for
  the type it sees on the wire, but now falls back to the type the camera's
  answer named, as the direct publish already did.

## [1.0.0rc70]

Soak: resets the clock. The change is to every SDES session's control channel
(PTZ, talkback, SD listing and playback commands, keepalive acknowledgements),
once the reference installation runs it.

### Fixed
- **An SDES camera's replies survive a doubled or lost packet.** The control
  channel handed the camera's SCTP DATA to reassembly in arrival order. A Home
  Assistant install that reaches a PTZ by two routes received every control
  packet twice (2026-11-02, its own log): a duplicated fragment was appended
  into an SD listing page, which then decoded with a record outside its
  window, and a duplicated page landed in the next window's listing and made
  it reject its own - so the card list came back cut off part way. A lost and
  resent fragment did the same kind of damage. DATA is now delivered in TSN
  order: a chunk already delivered is dropped, a chunk past a gap is held,
  unacknowledged, until the camera resends what is missing (given up after
  4 s, with any half-built message dropped), and every DATA chunk in a packet
  is read, not just the first.

## [1.0.0rc69]

Soak: does not reset the clock. The change is to the on-device recording
listing only.

### Fixed
- **An A000088's card listing is no longer a page of nothing.** Asked for a
  window of five days or more, the M3 Pro answers with thousands of records it
  never filled in - all-zero dates and stray heap bytes, 7,800 slots for a card
  holding one recording - while four days or less comes back right (measured
  2026-11-02, windows of 1 to 6 days). A listing is now asked in windows of at
  most three days, newest first, and stops at the first window that does not
  come back whole. A record whose date cannot exist, or falls outside the
  window it was asked for, is dropped and makes the listing incomplete. Live:
  the M3 now lists its one recording, complete, where before it listed nothing
  usable.
- **A listing waits long enough for a slow page.** A PTZ took 6.3 s to start
  answering for a window three to six days back, and a 3 s wait between pages
  cut a 7-day reply off after two of its pages. Without a caller's own
  timeout, the first page now gets 15 s and each next one 10 s, with 60 s for
  all the windows of a listing. Live, twice: the chunked listing and a single
  7-day request on the same session returned the same records, all of them.

## [1.0.0rc68]

Soak: does not reset the clock. The change is to the on-device recording
listing only.

### Fixed
- **The on-device listing reads every page, so today's recordings show.** The
  camera answers a listing in pages of 255 records, oldest first, and sends
  them all from one request; only the first was read. A PTZ's 7-day window is
  four pages (824 records, 2026-11-01), so a caller saw six days ending on
  2026-10-26 and nothing newer. All pages are now collected, put in order and
  de-duplicated, and `complete` is False when the end flag never arrived or a
  page before it is missing. Live: the same window now returns 824 records in
  8 s, the newest of them made 18 minutes before the listing.

### Added
- `async_avio_request_all()` on both session types: send one AVIO command and
  collect every reply it draws, with all waiters registered before the send.

## [1.0.0rc67]

Soak: does not reset the clock. Both fixes are on the DTLS SD playback path.

### Fixed
- **A DTLS card recording asks for what it lost.** aiortc only sends NACKs
  for streams it routes, and a recording's H265 is taken raw before routing,
  so a lost packet was never resent and its frame, with every frame after it
  up to the next keyframe, came out damaged: one lost packet cost an A000088
  playback 147 error lines (2026-10-30). The tap now NACKs gaps through the
  session's video receiver and holds packets up to 300 ms so a resend goes
  back in place before the frame is assembled; what it still holds is written
  when the recording stops. Three plays of the same recording: every frame
  whole, 0 decode errors.
- **A DTLS card recording no longer ends on a repeated frame.** The A000088
  sends a recording's last frame twice, under a new timestamp, and a decoder
  reported the picture order count twice ("Duplicate POC"). The H265
  assembler now skips a unit identical to the one before it.

## [1.0.0rc66]

Soak: does not reset the clock. Both fixes are on the DTLS SD playback path.

### Known limitations
- The night-recording sound limit (rc65) was narrowed down on an A001064:
  sending transport-cc feedback as the app's WebRTC stack does (123 SRTCP
  reports in a playback), a REMB cap and identifying as the iOS client all
  left it unchanged; pausing whenever the video ran 3 s ahead of the clock
  stretched the delivery to real time but raised the sound only from 15 s to
  35 s of a 60 s clip, since a pause stops the sound too. None of these
  ships; what paces the app's sessions is still unknown.

### Fixed
- **A DTLS card recording that loses a packet no longer loses seconds of
  picture.** A frame with a sequence gap in it was dropped, and every frame
  after it up to the next keyframe then referred to a frame that was not
  there: one lost packet cost an A000088 playback 122 undecodable frames
  (2026-10-29). The damaged frame is now handed to the decoder with what
  arrived, which conceals it, as a WebRTC player does;
  `H265AccessUnits(keep_damaged=False)` keeps the old behaviour.
- **A DTLS recording's output file is opened off the event loop.** The
  MPEG-TS recorder opened it in its constructor, on the caller's loop; Home
  Assistant reported "Detected blocking call to open" on every card-recording
  fetch from an A000088. The open phase now opens it in an executor and hands
  it to the recorder, so an unwritable path still fails before the session
  connects.

## [1.0.0rc65]

Soak: does not reset the clock. The changes are on the SD playback path; the
offer filter now keeps two extmap lines a live offer never carries, and a live
serve's ffmpeg command is unchanged.

### Added
- **`playback_ended`** on an SDES playback session: True once the camera has
  marked the end of the recording, so a caller can finish at once instead of
  waiting for the media to go quiet.

### Fixed
- **SD playback of a recording made at a lower frame rate plays at the right
  speed.** The camera stamps and sends a recording at its live frame rate: an
  A001064 night recording made at 5 fps went out at 20 fps, its 60 s in 15 s,
  and the file played four times too fast. A playback offer now names the two
  RTP header extensions the vendor app's does (transport-cc and
  rtp-stream-id), the camera then marks every packet with the frame's time in
  the recording, and the `.ts` a playback writes is moved onto that clock when
  the session stops. Measured on an A001064 night clip: 60.0 s of video at
  200 ms a frame, its burned-in clock advancing 40 s over 40 s of file. The
  offer filter keeps those two extmap lines, as the app's does; live offers
  carry none, so live sessions are unchanged.

### Known limitations
- Such a recording's **sound** stops when the camera has sent the last frame,
  about a quarter of the way through a 5 fps clip: the camera sends audio in
  real time and the video four times faster, and ends both together. The
  vendor app plays these with continuous sound, so the camera paces its
  sessions somehow; transport-cc feedback, which this library does not send,
  is the remaining candidate.

## [1.0.0rc64]

Soak: does not reset the clock. Every change is on the SD playback path, which
rc63 added; live sessions are unchanged.

### Fixed
- **SD playback no longer writes a packet twice.** On a host that reaches the
  camera by two routes every RTP packet can arrive more than once (the
  reference box, 2026-10-28: each audio packet twice, video packets up to six
  times). ffmpeg discards a repeated video packet, but an SDES recording's
  G.711 is copied as data, so every repeat was written and the sound ran twice
  as long as the picture. A playback session now forwards each packet of a
  stream once; live sessions are unchanged.
- **SD playback that falls back from SDES to DTLS** (a camera flagged SDES that
  answers only DTLS) now opens with the playback peer id rebuilt for DTLS and
  keeps `rtsp_push_url`, so the DTLS open refuses what it cannot serve. It used
  to open with a live peer id, which gets audio alone from an H265-recording
  camera, and return that without an error.
- **The DTLS recorder's H265 assembly** no longer blames a lost packet on the
  access unit already emitted at its marker: the next unit, whose head was
  lost, is the one dropped. A truncated aggregation packet now drops its unit
  rather than passing on a cut-off NAL.
- **A playback whose opening overflows the media hold** now logs a warning
  that the clip has a gap, not only a debug status line.

## [1.0.0rc63]

Soak: resets the clock once deployed. SESSION_MODE sequence numbers change on every SDES
open, live included.

### Added
- **`async_open_sd_playback(record)`** plays a recording off the camera's own
  card on an SDES camera: the session it returns carries the recording
  instead of the live view and is served the same way (`output_path`,
  `rtsp_push_url`, `on_frame`). It opens as the vendor app's SD screen does:
  client class 0 in the peer id, playCmd 1, StreamID 0, both video codecs
  offered, SESSION_MODE 2 at the data channel's open, then PLAY_START. Played
  live on an A001064 and an A001513. On a DTLS camera (A000088) it records to
  a `.ts` file, taking the recording's H265 raw from aiortc's RTP router;
  played live on an A000088 too.
  See CAMERAS.md. The whole clip is served from its
  first frame: until the serve is listening the bridge holds what it forwards,
  and the serve keeps what ffmpeg reads while probing the input (both for
  playback only; live is unchanged).
- `async_sd_pause()`, `async_sd_resume()` and `async_sd_seek(seconds)` on a
  playback session, sent as the app sends them; tried live on an A001064 and
  an A000088.
- `SdesSession.playback_reply()`: the camera's answer to that PLAY_START,
  which an A001064 sends about 6 s after the recording has started.
- `scripts/sd_playback_validate.py`, the live check for playback.
- **`AidotSdPlaybackUnavailable`**, raised instead of returning the live view
  when a recording is asked for where it cannot play: a DTLS camera without a
  `.ts` output_path, an answer with no data channel, or a camera this client
  is already streaming live.

### Fixed
- **SESSION_MODE requests are no longer silently dropped about half the
  time.** Every owned model's firmware ignores one whose sequence number is
  not above the last it accepted, and still answers it; the library sent a
  random one each time. They now count up from 100, as the app's do, on both
  transports.

## [1.0.0rc62]

Soak: resets the clock. Battery cameras now give Home Assistant go2rtc's
stream instead of the in-sync TS, a change on a default streaming path. The
other two fixes do not reset it on their own: the ICE clean-up only runs when
an open fails, and the LAN backoff is the light control path.

### Added
- **`AIDOT_LAN_STABLE_SESSION_S`** (default 60): how long a light's LAN session
  must stay up after its login before the login counts as working. See Fixed.
- `lan_session_unstable` on every device client: True while the device keeps
  closing its LAN session soon after login.

### Fixed
- **Battery cameras open reliably in Home Assistant's player and recordings.**
  `hls_ts_url()` now returns None for a battery camera, so Home Assistant's
  HLS view and `camera.record` read go2rtc's RTSP instead of the in-sync
  MPEG-TS. A battery link loses 15-25% of packets, and the in-sync TS starts
  a reader only on a complete keyframe (SPS and IDR in one loss-free access
  unit), so under that loss it could send nothing for longer than Home
  Assistant waits to open a stream: the stream failed with "Error opening
  stream" while go2rtc was receiving the camera's video. The trade-off: a
  battery camera's recordings now use go2rtc's stream, so their sound is not
  frame-aligned the way the in-sync stream aligns it (it can start 0.1-0.75 s
  late). Mains cameras keep the in-sync stream. A battery camera's sessions no
  longer feed the TS, and a pinned battery camera that answers H.265 is now
  served as it came rather than re-opened (`AIDOT_PINNED_CODEC_RETRIES` applies
  only to cameras that get the TS).
- **A failed or aborted WebRTC open no longer leaves ICE work running.**
  Closing the peer connection while ICE was still checking left the
  connectivity checks retrying on closed sockets, which logged
  `Exception in callback Transaction.__retry()` (`'NoneType' object has no
  attribute 'sendto'`) a dozen times per failure, plus `Task exception was
  never retrieved ... RTCIceTransport is closed` from the connect task. Each
  such failure also leaked a check loop that polled every 20 ms until Home
  Assistant restarted. The vendored aiortc now cancels and awaits the connect
  task and the checks on close (see `_vendor/aiortc/VENDOR.md`).
- **A light that accepts the LAN login and then closes the session is no
  longer logged back in every two seconds.** Every login that got through
  reset the retry backoff, so a light that answered the login with a 200 ack
  and closed the socket a second later was retried at the first backoff step
  forever, and never reached `AIDOT_LOGIN_RETRY_LIMIT`. Four lights did this
  on the reference installation: 54,000 upstream `read status error` ERROR
  lines in a day. The backoff now resets only once a session has lasted
  `AIDOT_LAN_STABLE_SESSION_S`; a session that ends sooner counts toward the
  same backoff and ceiling as a refused login, and discovery stops kicking
  the light at the ceiling until its address changes, as it does for refused
  logins. A light that drops after a stable session still gets the prompt
  one-second retry.
- **One dead LAN socket no longer costs two or three backoff steps.**
  Upstream calls `reset()` from the receive loop and again from the ping or
  send that hit the same socket; only the first now re-arms the retry.
- **Upstream's per-close ERROR lines are kept to one per outage, as a
  WARNING.** The first session-end line upstream logs for a light
  (`read status error`, `ping error`, `writer/reader close error`, ...) is let
  through at WARNING; while the light keeps closing its session early, the
  rest are dropped and the library logs one WARNING saying what is happening
  (most often another controller holding the light's only LAN session), then
  one at the ceiling.

## [1.0.0rc61]

Soak: resets the clock. Both stream opens and both serve loops are rewritten
(see Changed), and the cloud MQTT and region checks are new on the open path.
The reference installation is still off the network, so this costs no soak
time.

Held for after 1.0.0. Touches the cloud connection (MQTT broker URL, region
hosts) and the open path's error types, so it wants a live-validation run on
its own head before it ships.

### Added
- **`AIDOT_ALLOW_PLAINTEXT_MQTT`** (default off). See Changed.
- **`AIDOT_EXTRA_REGIONS`**: comma-separated account regions to accept beyond
  `us`, `eu` and `jp`, for a region the AiDot cloud adds after this release.
- **Exception types for the open path**, all exported from the package root:
  `AidotStreamOpenError` (the base), `AidotMqttUnavailable`,
  `AidotPlaintextMqttRefused`, `AidotLivePlayRefused`, `AidotNoWebrtcAnswer`,
  `AidotNegotiationFailed` and `AidotFfmpegMissing`. Each is an `AidotError`
  and also a `RuntimeError`. Also `AidotUnknownRegion` (`AidotError` and
  `ValueError`).
- `settings.snapshot()` dumps the effective settings with credentials
  redacted, and `Knob.secret` marks `AIDOT_USERNAME`, `AIDOT_PASSWORD`,
  `AIDOT_TOKEN_FILE` and `AIDOT_CRED_KEY_FILE`; the registry never logs a
  secret knob's value.

### Changed
- **The stream opens and serve loops pass state between their phases
  through explicit state objects** instead of `locals()` dictionaries, with no
  intended behaviour change (every await runs in the same order; validated on
  real cameras). A test holds every field to being written before it is read.
  The internal session-cap plumbing left over from a removed measurement knob
  is gone.
- **A non-TLS MQTT broker URL from the cloud is refused.** The connection
  carries the account's MQTT password; a `ws://`, `tcp://`, `mqtt://` or
  `http://` URL from `getServerUrlConfig` used to be accepted as-is (`ws://`)
  or mangled into `wss://tcp://...`. Now control calls log an error and a
  stream open raises `AidotPlaintextMqttRefused`, unless
  `AIDOT_ALLOW_PLAINTEXT_MQTT=1`. `wss://` URLs, bare hosts (still given
  `wss://`) and the regional fallback are unchanged, and `AIDOT_MQTT_URL`,
  which the operator sets, is not checked.
- **The account region is validated before it goes into a hostname.** It must
  be a hostname label (lowercase letters, digits, inner hyphens; an uppercase
  stored value is lowercased) and one of `us`, `eu`, `jp` or an
  `AIDOT_EXTRA_REGIONS` entry; anything else raises `AidotUnknownRegion` when
  a cloud URL is built.
- **The open path raises AidotError subclasses instead of bare
  `RuntimeError`.** `except RuntimeError` still catches every one of them.
- **`CameraLanError`, `CameraLanLoginRejected` and `RtspPublishError` are
  `AidotError` subclasses**, defined in `aidot_cameras.exceptions` and exported
  from the package root. They are still importable from
  `camera.lan_control` / `camera.rtsp_publish`, and `RtspPublishError` is still
  a `RuntimeError`.
- Every `AIDOT_*` read now goes through `aidot_cameras.settings`, including the
  credentials, `AIDOT_COUNTRY` (default `US`, as before), the CLI's tri-state
  flags and the audio level normalizer. Defaults and parsing are unchanged.

### Removed
- The measurement knobs **`AIDOT_EXPT_CAP_FILE`**, **`AIDOT_EXPT_PEERID_FILE`**
  and **`AIDOT_EXPT_PEERID_CLASS`** and the code behind them. They were off by
  default and documented only in docs/ENVIRONMENT.md, which promises no
  stability for them; nothing in the library's scripts used them.

## [1.0.0rc60]

Soak: resets the clock. The SDES open now stops a failed ffmpeg off the event
loop and the serve loops check a break before a continue, both on default
paths. The reference installation is still off the network, so this costs no
soak time.

### Added
- A `test` extra: `pip install -e ".[test]"` installs what both test tiers
  need (the `webrtc` extra, pytest, pytest-asyncio, pytest-timeout,
  pytest-xdist, amqtt and pyflakes).

### Removed
- **`async_open_kvs_stream`**, the pre-rename alias of
  `async_open_webrtc_stream`. It has warned with a `DeprecationWarning` since
  1.0.0b9 and said it would be removed in 1.0.0; it was never listed in
  docs/API-STABILITY.md. Call `async_open_webrtc_stream` instead.
- Code that nothing in the library or the reference integration calls:
  `camera/sd_playback.py` (the SD-card playcontrol request builder and reply
  decoder, which no session ever used) and its tests; `protocol._mqtt_listen`;
  `protocol._BATTERY_UNKNOWN_RELEASE_S` and `protocol._STREAM_STARTUP_GRACE_S`,
  copies of defaults the settings registry owns; and in `camera/constants.py`
  `_LEEDARSON_APP_KEY`, the playback TCP framing constants (`_HDR_*`,
  `_CMD_*`, `_SF_HDR_SIZE`) and `_AUDIO_CODEC_G711A`.

### Fixed
- **A region that breaks out of a serve loop ends it.** `_LoopBreak`
  subclassed `_LoopContinue` and the SDES keepalive and DTLS serve loops
  tested for a continue first, so a break would have gone round the loop
  again. No region breaks today, so nothing changed in behaviour; the two
  signals are separate classes now and both loops test for a break first.
- **Stopping ffmpeg in an SDES open no longer stalls the event loop.** When
  the camera's answer carried different SRTP keys (ffmpeg restarts with
  them) and when no answer came at all (the open falls back to DTLS), the
  open waited up to 2 s for ffmpeg to exit with a blocking `wait` on the
  event loop, holding up every other camera and Home Assistant itself. The
  wait runs in an executor now, as the TURN allocates have since 1.0.0rc56,
  and a cancelled open still kills the process.
- **`AIDOT_DTLS_SLOW_PROBE_CHUNK_S` has a floor of 0.1 s.** The DTLS serve
  loop's slow-probe wait sleeps in steps of this size; set to 0 or below it
  slept 0 s per step and spun for the whole interval. A value under 0.1 now
  reads as 0.1.
- **`AidotCameraWrongCodec` is importable from the package root**, like every
  other exception type docs/API-STABILITY.md promises. It was only reachable
  as `aidot_cameras.exceptions.AidotCameraWrongCodec`.

## [1.0.0rc59]

### Fixed
- **A DTLS camera's open hands back its session again.** In 1.0.0rc58 every
  successful DTLS open returned `None` instead of its `WebRTCSession`: the
  open's closing `return` was left bare when the open was split into phases,
  so the open read the session as a phase's outputs and dropped it. On a DTLS
  camera (the M3 Pro family) the serve loop failed on the missing session and
  retried, leaving each attempt's peer connection behind, so the camera never
  streamed through Home Assistant; a snapshot failed; talk reported that the
  camera has no talk support; and a live view could not be stopped. SDES
  cameras were not affected. A test now holds every phase and region of both
  opens and both serve loops to the rule that each `return` reaches the
  caller.

## [1.0.0rc58]

### Changed
- **The two stream opens are smaller, with no behaviour change.** Thirteen
  helpers that were nested inside `_open_sdes_stream_impl` and
  `_async_open_webrtc_stream_impl` - the TURN allocate, permission, refresh
  and send-indication builders, the SDP compressor, the nomination, trickle
  and stall-report paths, and the DTLS answer builder and track handler -
  are module functions now, taking what they read from the open as
  arguments; the opens bind them under their old names where the nested
  definitions stood, so the open's own flow is unchanged line for line.
  Bodies moved verbatim. The SDES open is 5784 lines from 6353 and the DTLS
  open 3451 from 3773, and each helper can be tested on its own, which the
  TURN tests now do instead of exec-ing it out of the open's source. The
  seven copies of the STUN attribute builder, the three TURN allocations,
  the four ffmpeg receive SDP templates, the ten IPC request envelopes, the
  five go-dormant exits, the two DTLS peer-certificate acceptors, the two
  AAC silence mixes and the five MQTT credential derivations each share one
  implementation, every one pinned by a test that keeps the previous
  literal and compares.
- **The opens and the serve loops are orchestrators over phase coroutines,
  with no behaviour change.** The SDES open's bridge thread, a 2458-line
  closure over the open's locals, is built by a module factory,
  `make_sdes_bridge`, which takes everything it read as keyword arguments:
  fifty-three names by value, the seven it rebound as its initial state, and
  the three the open reassigns while the thread runs (the two audio SRTP
  keys and the data-channel answer flag) as getters; the DTLS open's MQTT
  message handler and data-channel open handler are factories the same way.
  What remains of each open runs as a sequence of phase coroutines
  (`_sdes_open_*`, fourteen;
  `_dtls_open_*`, ten) and each serve loop as region coroutines
  (`_sdes_keepalive_*`, four; `_dtls_serve_loop_*`, three). A phase receives
  the open's locals, runs its statements unchanged and returns the names it
  bound, which the open reads back: a name a phase never bound stays unbound
  in the open, an early `return` comes back as a sentinel the open returns,
  and a `continue` of a loop as one the loop continues on. The cuts were
  placed by analysis of what every nested function reads against what later
  phases rebind, so no closure sees a different value than it did; where one
  would have, the statements stayed in the open. Bodies moved verbatim; the
  phase prologues and the read-backs are the only new code.
  `_open_sdes_stream_impl` is 1730 lines from 5784, `_async_open_webrtc_stream_impl`
  219 from 3451, `_sdes_keepalive_loop_inner` 158 from 459 and
  `_dtls_serve_loop_inner` 192 from 625. The fake lab's library log, compared
  as a multiset of message templates before and after the split, is
  identical. Tests that read an open or a loop as source go through
  `tests/source_parts.full_source`, which joins the method and its phases in
  the order they run.
- **The health line carries frame figures again, counting pictures.**
  1.0.0rc49's line showed the serve canary's raw frame count, which ran at
  about twice the picture rate, and rc51 took the figures off until the
  counting was understood. It is now understood: the camera re-sends runs of
  frames it has already sent (489 of the 1200 frames in the A000088 tap
  fixture, 40.75%), and every consumer drops the repeats, so the raw count
  ran at about 1.7x what a viewer saw. The canary now applies the consumers'
  own rules at the tap (nothing before the first keyframe, the re-sent-frame
  filter, the publisher's new-timestamp-base reset), and a DTLS camera's
  line reports `frames` (pictures served, with the rate), `resent`,
  `keyframes` and `max_keyframe_gap` from that count; `tests/test_health_line_counts_pictures.py`
  replays the fixture and gets 1200 frames, 711 pictures. SDES cameras have
  no tap and carry no frame figures. The raw count still drives the
  no-video watchdog and the DEBUG canary line, which now also prints
  pictures and resent.
- **One registry and one parser for every `AIDOT_*` variable.**
  `aidot_cameras/settings.py` lists every variable the library reads with its
  default, kind and floor, and a test fails on a name read in the source but
  missing from the table, or in the table but missing from the README or
  `docs/ENVIRONMENT.md`. Every read goes through one parser, still at the
  moment it was read before (import time stays import time, per-open stays
  per-open). Compared against the previous code for every variable and 32
  values each, the results are identical except in two places, both of which
  used to break things: ten variables (`AIDOT_SERVE_REORDER_QUEUE`,
  `AIDOT_SERVE_MAX_DELAY_US`, `AIDOT_FUTILE_KEEPALIVE_LIMIT`,
  `AIDOT_REMB_TARGET_BPS`, the three `AIDOT_DTLS_SLOW_PROBE_*` and the three
  `AIDOT_LOGIN_*`) stopped the library importing on an empty or malformed
  value and now read as their default; and `nan` / `inf` given to a numeric
  variable now reads as its default instead of reaching a timer or a gain.
  The credential and measurement-seam variables keep their own raw reads and
  are registered, not migrated. The README no longer lists
  `AIDOT_PLAYBACK_TLS_VERIFY`, which nothing has read since the playback path
  was removed in 1.0.0rc53.

### Removed
- **Support for upstream `python-aidot` 0.3.54-0.3.55 (the typed "shape B").**
  The declared range has started at 0.3.56 since 2026-09-23, so none of it
  could run: the `_cloud_api` / `user_info` account branches, the
  `aidot.const` and `aidot.utils.crypto` import fallbacks, upstream's
  `DeviceState` enum, the `read_data` hook and the attribute recovery behind
  it, the shared `Discover.DISCOVERED_DEVICE` map, the one-argument
  `BroadcastProtocol` form, the `_reconnect_timer` spelling and the
  conditional `_on_token_refreshed` override, plus the tests that only ran on
  that shape (they skipped on every supported install). Checked against
  0.3.56 through 0.3.59: none of those names exist there. The flags that
  reported the shape (`HAS_TYPED_ACCOUNT`, `UPSTREAM_SHAPE`, `UserInformation`,
  `HAS_READ_DATA_SEAM`, `HAS_SHARED_DISCOVERY_MAP`, `DEVICE_STATE_IS_UPSTREAMS`)
  stay importable from `aidot_cameras._upstream` with their fixed values, and
  `DeviceState` stays the local enum, so consumers are unaffected.

## [1.0.0rc57]

### Fixed
- **A DTLS camera that refuses after the broker's echo is told no at once.**
  The first signalling wait already read the camera's -50002 / -50015 refusal,
  but the broker's echo of our own webrtcReq usually lands first, and the two
  echo-reversal waits after it watched only for an answer or a camera offer.
  A refusal that arrived during them was not seen: the open waited out 20 s,
  re-sent, waited another 20 s, fell to role reversal (which reads no refusal)
  and failed later as an ICE timeout, which the serve loop retries. Both waits
  now keep the refusal in their wait set and end the open with
  `AidotCameraBusy` when it lands.
- **A failed or cancelled DTLS open releases everything it holds.** The
  "camera declined media" exit tore down the peer connection itself and never
  stopped the recorder, so the file `TsCopyRecorder` opens up front stayed
  open on every DC-only answer; and nothing guarded the signalling and ICE
  waits, so an open cancelled there (a stop or reload) left the peer
  connection, its track tasks and the recorder's file behind. The open now
  hands its abort to the gated entry point, which runs it once on any
  exception, and the declined-media exit goes through it too.
- **Connection mode `lan` allocates no TURN relay on the echo path.** rc53
  gated the pre-offer and post-offer allocates on `lan`, but not the one in
  the webrtcReq-echo branch, so an echoing camera (the A001064) in `lan` mode
  still allocated a relay after the offer, trickled it, and put it in the
  answer's `c=` line. Every allocate in the SDES open is now gated, and a test
  walks the module to keep it so.
- **A token file holding JSON that is not an object falls back to password
  login** (`aidot-go2rtc` / `AIDOT_TOKEN_FILE` only; Home Assistant does not
  use it). The check added in rc53 warned and then returned a client it had
  not created, raising `UnboundLocalError` where it used to raise
  `AttributeError`.
## [1.0.0rc56]

### Fixed
- **An SDES open no longer stalls the event loop.** The STUN-responder window
  and its retry waited on the media sockets with a blocking `select` inside the
  open coroutine, for up to 20 s and 8 s, and the TURN pre-allocation and the
  two later allocates ran their blocking request/response exchanges (up to 4 s
  per socket) the same way. For that long every other camera's signalling, and
  Home Assistant's own loop, stood still. The windows now poll without
  blocking (a packet waits at most 10 ms) and the allocates run in an
  executor. `tests/test_sdes_open_yields_the_loop.py` pins both. One visible
  consequence: a stop, unload or reload that lands during an SDES open now
  takes effect at once instead of after the window; a cancelled allocate is
  still waited out (about 4 s at most) before the open's sockets close.

## [1.0.0rc55]

### Changed
- **One level normalizer.** The PyAV mux behind the ffmpeg serve carried its
  own numpy copy of the audio conditioning the direct publishers run as
  `AlawAgc`: the same algorithm and the same four `AIDOT_AUDIO_*` variables,
  but with the noise gate and the gain clamp in the opposite order and
  without the non-finite guard, so the two paths disagreed by up to 12 dB
  on a silent room and a malformed `AIDOT_AUDIO_*` value reached the copy
  unchecked. The mux now runs `AlawAgc` on the A-law bytes before it decodes
  them, and the class and its A-law helpers live in `camera/agc.py`
  (`rtsp_publish` still exports the same names). The direct publishers,
  which every H.264 session has used since 1.0.0rc44, are unchanged.

## [1.0.0rc54]

### Fixed
- **SDP key material still reached the log; now a filter catches it.**
  1.0.0rc53 masked secrets at each call site, and a real Home Assistant
  instance running that build at DEBUG still printed 18 ICE passwords. Three
  sites log a whole SDP and were missed: our own `webrtc: SDP offer` line, and
  `setLocalDescription` and `setRemoteDescription` inside the vendored aiortc,
  which dumps the full offer and answer at DEBUG. Call-site masking was the
  wrong shape for this. `_log_redaction` now carries `redact_sdp_secrets` and a
  `RedactSdpFilter` installed on every logger that can emit an SDP, including
  the vendored aiortc's, so `a=crypto ... inline:`, `a=ice-pwd` and `a=psk`
  values are masked wherever they are logged and whatever is added later. The
  attribute names and the rest of the document are kept, so a logged SDP is
  still readable. Found by live validation on a temporary instance, 2026-10-18.

## [1.0.0rc53]

### Removed
- Code that could not run or that nothing called, found by the 2026-10-15
  review: the DTLS open's `icecandidate` handler (aiortc never emits that
  event, so the candidate list it fed was always empty and every "resend
  with ICE candidates" only ever resent the request), the camera-IP pipeline
  that was only ever drained (and warned with key dumps on every attribute
  notification), two write-only variables, the H.265 answer-stub branch
  whose trigger set was empty, the EC certificate generated on every SDES
  open to decide a boolean, the SCTP client INIT that was never sent, the
  MQTT form of `async_get_ice_config` (the HTTP form is the one used), the
  `AIDOT_SDES_IDLE_RELEASE` switch (`stream_idle_s` / `AIDOT_STREAM_IDLE_S`
  at 0 already means never release), and `TIMESTAMP_POLICIES`, `_TRUTHY`,
  `hwaccel._compiled_in` and `hwaccel.decoder_args`.
- **The TUTK and cloud-playback surface.** `async_open_live_stream`,
  `async_get_p2p_uid` and `async_open_cloud_playback` with the
  `TutkStreamSession`, `LiveStreamSession` and `CloudPlaybackSession` classes
  behind them (`camera/tutk.py` and `camera/playback.py`). None could work on
  any camera this library has seen: the cloud never returns the TUTK UID the
  P2P path needs, the TUTK native libraries cannot ship, and the cloud does
  not serve the playback request - each method said as much in its own log
  line. Recordings are reached through the cloud and on-device APIs that do
  work (`async_get_cloud_recordings`, `async_list_sd_recordings`).
  `async_open_kvs_stream` stays as the deprecated alias of
  `async_open_webrtc_stream`.
- Inside the SDES open: the `_fast_connect` constant that was always False
  and the two conditions on it, a second echo-wait constant equal to the
  first, an SDP rewrite that a later unconditional rewrite always replaced,
  and five hand-rolled socket/SDP cleanup blocks on error exits that
  duplicated what the open's exit stack already does.

### Fixed
- **A serve loop that dies releases the camera.** The DTLS serve loop and the
  SDES keepalive loop had no guard around their bodies, so an exception
  outside the pockets they handle (a malformed `AIDOT_*` value read with a
  bare `float()`, an exhausted port range) ended the task while
  `_streaming_active` stayed True: the stream URL kept answering,
  `start_keepalive` saw a live task and did nothing, and a battery camera's
  keepalive renew kept posting every 20 s. Both loops now release the camera
  on an unexpected error (logged at ERROR with the traceback) exactly as the
  idle release does, every environment value the loops read goes through
  `_parse_env_float`, and a host without ffmpeg is such an error rather than a
  reopen every 15 s. In the same pass: the JPEG watchdog no longer judges a
  new session by the previous session's last frame; `start_keepalive` waits
  for a dormant loop that is still deregistering instead of dropping the view;
  `async_speak` closes the session it opened on every exit; the DTLS direct
  publish thread reports any exception instead of only its own; the SDES
  module's four import-time `float()` reads go through `_grace_env_s` so an
  empty value cannot stop the library importing; the SDES bridge thread logs
  an unexpected error at camera level and a malformed peer address cannot
  kill it; connection mode `lan` now skips the TURN pre-allocation it said it
  skipped; the DTLS signaling wait acts on a camera's -50002/-50015 refusal
  when it arrives instead of running into the ICE timeout; the MQTT session
  loop no longer keeps every inbound message of an hour-long stream for a
  result nobody read, and drains outgoing publishes on every pass; the token
  cache write-back runs off the event loop and a token file that is not a
  JSON object is ignored like an unreadable one; floodlight brightness clamps
  to the documented 10-100 range. The DTLS open now has one abort path for
  its failure exits, which also stops the file recorder (its file used to
  stay open) and runs when creating or applying the local offer raises.
- **Key material no longer reaches the log.** Four sites printed secrets on
  paths that Home Assistant users paste into public issues: the SDES media
  PSK in full at DEBUG (the comment above it already said DEBUG was not low
  enough); the camera's echoed `m=application` answer section at INFO, which
  carries the data channel's `a=crypto` inline SRTP key; the first 400
  characters of every inbound signaling payload at DEBUG, which includes the
  broker's echo of our own request (with its PSK) and the TURN credentials;
  and the whole camera answer SDP, ICE password included, at WARNING when it
  failed to apply. The PSK is now fingerprinted like the SRTP keys, SDP goes
  through a new `mask_sdp_secrets` (crypto inline keys, `a=ice-pwd`, `a=psk`
  replaced, everything else kept), payloads are logged by topic and size, the
  SDES ffmpeg command line has its push URL redacted, the live-stream login
  reply is no longer logged decrypted, and device-detail bodies are logged as
  their key names. `tests/test_no_key_material_in_logs.py` pins each site.

## [1.0.0rc52]

### Fixed
- **SDES cameras' served audio is no longer digital zero.** The direct
  publisher (the default serve for A001064 and A001513) applied only the
  fixed `-8` dB trim to the camera's A-law, and these cameras send their rooms
  at about -68 to -70 dBFS RMS - measured 2026-10-14 on an A001064 and an
  A001513 - so after the trim every sample sat under the first A-law step and
  listeners heard nothing, while an A000088 in the same conditions was served
  through the DTLS publisher's level normalizer at a listening level. The SDES
  publisher now runs the same normalizer (`AlawAgc`, the `AIDOT_AUDIO_*`
  knobs) before the trim, the trim is an offset after it, and the trim's
  default on the direct publish is `0`; the ffmpeg serve keeps `-8` on raw
  A-law. A caller that sets `sdes_audio_gain_db` (Home Assistant does, from
  its option) gets its value as the offset, so the integration's default moves
  to 0 in the release that floors on this one. Replayed over the raw captures:
  the A001064 comes out at -47 dBFS RMS with -7 dBFS peaks; the A001513's
  quiet room stays quiet (-64 dBFS RMS) because the gate fades the gain below
  -45 dBFS RMS instead of lifting the quantization floor into clicks -
  `AIDOT_AUDIO_GATE_DBFS` is the knob for that.

### Changed
- **The live-validation harness measures audio and the picture on every
  recording, and says what the gate is.** `scripts/live_validate.py` now
  decodes each attempt's audio - the AAC track of a DTLS recording, or the
  G.711 that an SDES recording carries as an unlabelled MPEG-TS data stream,
  decoded by the law the session negotiated - and reports its duration and
  level with a per-attempt verdict (`PASS`, `SILENT`, `NONE`,
  `NOT_NEGOTIATED`, `NOT_RUN`). The video decode pass also reports the
  decoded frame rate, the picture size and how many seconds were a black
  picture. Audio is advisory (`AUDIO_GATES = False`): it is recorded in the
  report (`audio_failed`, per-camera `audio` and `audio_detail`) and printed
  in the summary, and is promoted to gating against recorded fleet runs the
  way the video decode check was. The script's docstring and `docs/CI-RUNNER.md`
  now state the gate as it has always worked: one passing camera per
  required model, not every camera. Found by a hand check of 2026-10-14's
  recordings: the two SDES cameras' audio was digital zero for whole holds and
  nothing in the gate could see it.

## [1.0.0rc51]

### Changed

- **The health line no longer carries the serve canary's frame figures.**
  Measured against a captured stream from an A000088 on 2026-10-14, the
  canary's `frames` ran at twice the picture rate - it counts what the
  receiver hands over, not pictures - and over one 20 s period reported four
  times that, with `keyframes` up by the same factor, while the capture stayed
  a regular 15 fps with one keyframe every three seconds. Until that counting
  is understood the figures would mislead, so `frames`, `keyframes` and
  `max_keyframe_gap` are off the line; `packets`, `lost`, `stall`, `path` and
  `viewers` carry the diagnosis. The canary still logs at DEBUG as before.

## [1.0.0rc50]

### Fixed

- **The health line's `max_gap` was a frame count printed as seconds.** The
  serve canary tracks the largest run of frames between two keyframes, and
  1.0.0rc49 formatted that count as `max_gap=44.00s` - a three-second GOP on
  a 15 fps camera reading as a 44 s freeze. The field is now
  `max_keyframe_gap=44`, a count, which is what the canary measures. Seen on
  the first live session that logged the line.

## [1.0.0rc49]

### Added

- **A health line per live session, once a minute.** Each streaming camera
  logs one INFO line every `AIDOT_HEALTH_LINE_S` seconds (default 60) with
  that period's packets and rate, bytes where the transport counts them,
  packets lost where it counts those (DTLS), seconds since the last media
  packet, the path the media took (`direct` / `relay`) and whether a viewer is
  present, plus the serve canary's frames and keyframes on DTLS. Deltas per
  period, so a steady trickle of loss reads as a rate instead of vanishing
  into a session total; a counter that goes backwards without the session
  restarting reads as 0, so aiortc's loss count dropping when late packets
  arrive is never reported as loss. `0` disables it. A report that fails for
  any reason is dropped and never ends the session. The figures were all
  available before, as end-of-session totals or at DEBUG; a pasted log now
  says which of "the link is lossy", "the picture froze" and "nobody was
  watching" it was.

### Documentation

- A "How it fits together" diagram at the top of the README: the cloud brokers
  the handshake, the media crosses the LAN, the library decrypts once and fans
  the camera's own packets out. The RTSP section says the CLI's push works
  into mediamtx or any RTSP server, not only go2rtc. `AIDOT_TOKEN_FILE` is in
  the README's credentials table; it was described in prose only.

## [1.0.0rc48]

### Fixed

- **A light no longer logs back in after the account that owns it is closed,
  or twice for one discovery broadcast.** `LanRetryMixin._schedule_reconnect`'s
  delayed retry task slept out its backoff (1-60 s) and called
  `async_login()` with no re-check of `_is_close`. `CameraClient.async_close`
  cancelled a pending reconnect only through `cancel_pending_reconnect`, which
  knew upstream's `_reconnect_handle` / `_reconnect_timer` but not this
  mixin's delayed retry at all. So an integration unload/reload left a retry
  armed before close to open a new TCP connection and log in afterward; on
  success that leaked upstream's receive task and 30 s ping timer for the
  life of the process. The delayed task now re-checks `_is_close` itself
  after the sleep, and the shared cancel helper now also cancels it.
  The retry is tracked under its own `_lan_retry_task` attribute rather than
  upstream's `_login_task`: upstream's `update_ip_address()` overwrites
  `_login_task` unconditionally (when not mid-connect and not logged in) with
  a fresh in-flight login task, with no cancel of whatever was already
  parked there, so a delayed retry sharing that name was silently orphaned -
  unreachable to the cancel helper, but still live - rather than replaced.
  Discovery calls `update_ip_address` on every broadcast, same address or
  not, so this fired a second, redundant login for ordinary same-address
  rediscovery. Scheduling a new retry, or a discovery rebroadcast, now
  cancels an earlier one still asleep instead of leaving both able to log
  in - except when that earlier retry has already woken and is itself
  mid-connect: cancelling a login in flight would abandon it with its
  socket open and nothing left to replace it until the next discovery
  cycle, so the discovery-path cancel only fires under the exact condition
  upstream itself uses to decide whether to start a new login.

## [1.0.0rc47]

### Fixed

- **A light over the LAN-login ceiling is quiet whichever way its login
  fails.** 1.0.0rc45 silenced upstream's `connect device` lines only. A login
  that was refused, or accepted and then closed, still logged upstream's
  `login result` / `login error` / `login read status error` lines. An attempt
  that timed out logged this library's own "did not answer" and "giving up"
  warnings. At a five-minute poll that is up to 576 WARNING and 288 ERROR lines
  a day. Past the ceiling all of them are dropped or logged at DEBUG, and
  "giving up" is logged once until a login gets through or the address
  changes.
- **A light whose address changes gets a fresh retry budget.** The failure
  count was reset on a new address but the backoff count was not, so the new
  address got no retries and the "giving up" line reported the old count.
- **`AIDOT_LOGIN_RETRY_LIMIT` set to `0` or below no longer marks working
  lights as over the ceiling** (`lan_login_over_ceiling` was `0 >= limit`).
  A device that is logged in, or has no failures, is never over it.
- **A malformed `AIDOT_SDES_ANSWER_PROBE_GRACE_S` or
  `AIDOT_SDES_TRIGGER_GRACE_S` no longer stops the library importing.** An
  empty or non-numeric value raised at import, which took the Home Assistant
  integration down, lights included; `nan` made both rules fire at once. Such
  a value now falls back to the 20 s default, like the other knobs.

## [1.0.0rc46]

### Fixed

- **A battery camera whose sessions keep ending on their own is no longer
  re-woken forever.** The unknown-viewer cap (`AIDOT_BATTERY_UNKNOWN_VIEWER_RELEASE_S`,
  300 s), the idle window and the start-up grace were all counted from each
  SDES session's open. When a session ended before its first viewer check, as
  it does when the publish target refuses the stream (a go2rtc that is down, or
  a push address nothing listens on), a new session opened 10 s later with
  fresh anchors. The camera was re-woken every 35-60 s for as long as the cause
  lasted. The cap now counts from the last viewer known present in any session
  of the stream, and it is also checked when a session ends, so such a loop
  stops after 300 s. A camera being watched refreshes it from every session and
  is not stopped. A known absence keeps its per-session window, so a viewer
  re-attaching after a camera-side drop is not cut off. Mains cameras are
  unchanged. Found by a code review and reproduced in a time-dilated run of the
  real keepalive loop: 40+ opens in 30 minutes before, one release at the cap
  after.

## [1.0.0rc45]

### Added

- **`lan_address`, `lan_login_failures` and `lan_login_over_ceiling` on every
  device client**, so a consumer can say which device the LAN login keeps
  failing for and where, without reading private names. The Home Assistant
  integration uses them for a repair issue naming a light on another subnet.

### Changed

- A session waits up to `AIDOT_STREAM_STARTUP_GRACE_S` (60 s) for its first
  viewer before the idle window applies, so a short idle window cannot end a
  view that is still connecting.

### Fixed

- **A light that cannot be reached no longer logs a warning every five
  minutes after the LAN-login ceiling has fired.** 1.0.0rc43 said such a
  device is "left alone, with one warning", and it was - by discovery and by
  the library's own retry loop. The Home Assistant integration asks for a
  login on its own five-minute poll, which the ceiling never looked at, so
  upstream's `connect device error` WARNING still arrived twelve times an
  hour (159 a day, measured 2026-10-09 on one light whose discovered address
  was on another subnet). The poll's attempt is kept - it is how a light that
  comes back is noticed without a restart - and upstream's line for it is
  dropped while the device is over the ceiling at an unchanged address; a
  new address or a login that gets through lifts that. The one warning now
  says so.

- **A Home Assistant HLS view or recording that starts a camera whose video
  setup changed no longer fails its first attempt.** The in-sync stream drops
  its readers when a session's first keyframe carries a new SPS, so they
  rebuild their decoder; it dropped a reader that had not received a byte yet
  too, before its first byte, which Home Assistant logged as an I/O error and
  retried ten seconds later (every cold open of the PTZ model whose SPS
  differs between sessions). A reader still waiting for its first keyframe is
  now kept and starts on that keyframe.

- **An SDES camera's first view (the battery and PTZ models) no longer
  waits 75 s on an attempt the camera cannot finish.** Two shapes used to run the whole first-media budget:
  a camera that answered and then never sent a STUN probe (nothing to
  nominate, so no trigger could arm), and a camera that answered our
  connectivity checks and never acted on LIVING. Measured 2026-10-08 on one
  battery camera: two such attempts back to back, 2.5 minutes to a picture,
  then the third served in 5 s. Each now abandons to the retry after 20 s
  timed from the camera's own answer or trigger (`AIDOT_SDES_ANSWER_PROBE_GRACE_S`,
  `AIDOT_SDES_TRIGGER_GRACE_S`). A camera that is still waking is never
  clipped: nothing starts before it has answered. The stall warning names
  which rule ended the attempt.

- **A battery camera whose viewers cannot be counted is released anyway.** A
  session is released after `stream_idle_s` with no viewer, but an unknown
  viewer state (the count could not be read) never released, so a battery
  camera viewed through a go2rtc the library cannot query streamed until
  restart; after `AIDOT_BATTERY_UNKNOWN_VIEWER_RELEASE_S` (300 s) without a
  known viewer it now goes back to sleep. Mains cameras are unchanged.

### Removed

- The `--pt-order-arms` campaign in `scripts/live_validate.py`: it set
  `AIDOT_SDES_VIDEO_PT_ORDER`, which nothing has read since 1.0.0rc44, so
  every arm was the control.

### Documentation

- **The docs say what 1.0.0rc44 made true.** Direct publish, the AAC track,
  the in-sync TS and the H.264 pin are described as the default everywhere,
  not as opt-in; the two removed knobs the README still named are gone from
  it; `docs/ENVIRONMENT.md` now lists every `AIDOT_*` variable outside the
  README's table (the table that lived in `docs/CAMERAS.md` moved there, and
  28 variables the code reads had no entry anywhere); `docs/ROAD-TO-1.0.md`
  classifies 1.0.0rc29 to 1.0.0rc44 and records the four clock resets since
  2026-09-29; `docs/API-STABILITY.md` names which session class has
  `get_stats()` and which `media_stats()`, and limits the environment-variable
  promise to the README's table; stale paths, a nonexistent `--webrtc-retries`
  option and two references to documents that never existed are corrected.

## [1.0.0rc44]

### Changed

- **Three fixes that were opt-in are the default.** Direct publish into go2rtc
  (`AIDOT_DIRECT_PUBLISH`), the AAC track (`AIDOT_PUBLISH_AAC`) and the
  in-sync HLS stream (`AIDOT_HLS_DIRECT_TS`) are on unless set to `0`; the
  SDES offer is pinned to H.264 unless `AIDOT_SDES_VIDEO_PT=none`. Each was
  validated on every model and has run on the reference installation since
  2026-10-04; direct publish is what the other two are built on, and the pin
  is what keeps a camera from flipping to H.265 mid-session.
- **Fourteen experiment knobs are gone, with the code behind them** - the
  closed bitrate and quality levers (`AIDOT_SDES_VIDEO_PT_ORDER`,
  `AIDOT_SDES_OFFER_BANDWIDTH_KBPS`, `AIDOT_SDES_TMMBR_BPS`,
  `AIDOT_SDES_TMMBR_AFTER_S`, `AIDOT_SDES_ADAPTIVE`), the switches that only
  turned a fix off (`AIDOT_SKIP_DOOMED_SERVE`, `AIDOT_PUBLISH_SPS_FIX`,
  `AIDOT_AUDIO_AGC`, `AIDOT_DTLS_DIRECT_SERVE`, `AIDOT_PUBLISH_TIMESTAMPS`, the
  no-op `AIDOT_LIVESTREAM_PARAM`) and the unfinished experiments
  (`AIDOT_SDES_SKIP_TURN_PREALLOC`, `AIDOT_BATTERY_WAKE_GATE_S`,
  `AIDOT_DIRECT_PUBLISH_H265`). Setting any of them now does nothing, and the
  `start_keepalive` arguments `sdes_skip_turn` and `sdes_adaptive` are
  accepted and ignored, so a caller built against an older release still
  works.
  The TURN pre-allocation skip lives on as connection mode `lan`. The RTP
  timestamp policies `arrival` and `camera` are gone with their switch; SDES
  video is `steered` and every other track `hybrid`, as before by default.

## [1.0.0rc43]

### Changed

- **Four log lines that said nothing was wrong no longer say it at WARNING or
  ERROR** (counted over one day on one installation):
  - The direct publisher's end-of-session report was logged as a WARNING
    headed "ffmpeg SDES stderr" on every SDES session (20 a day). It is now
    "direct publish report" at INFO after a requested stop; a failed exit
    still warns.
  - A light whose discovered LAN address cannot be reached was retried by
    every poll, at WARNING each time (230 a day). After
    `AIDOT_LOGIN_RETRY_LIMIT` failures in a row it is left alone, with one
    warning, until its address changes or a login gets through.
  - "DTLS direct publish: N s without a frame to publish" is a WARNING for a
    session's first gap and DEBUG after that (about 100 a day from a camera
    whose video is gappy by nature).
  - A cloud call that failed while the network was coming up after a restart
    logged an ERROR per camera. It is now one WARNING ("retried on the next
    use") and then DEBUG until a fetch gets through; an unexpected failure is
    still an ERROR.

## [1.0.0rc42]

### Fixed

- **A pinned SDES camera that sends H.265 is re-opened instead of leaving the
  in-sync HLS stream empty.** The in-sync TS is promised to Home Assistant on
  the strength of the H.264 pin, and only an H.264 session feeds it; the
  A001064 answers from its own template and sent H.265 in 15 of 107 pinned
  opens (2026-08-26). Such a session kept the ffmpeg serve, so Home
  Assistant's HLS view and recordings read a stream nothing wrote, for the
  whole session. The attempt is now abandoned to a fresh open, up to
  `AIDOT_PINNED_CODEC_RETRIES` (default 2) times in a row, without the
  no-media accounting that stops a battery camera's keepalive; after that it
  is served as it came, with a warning. Only when the in-sync option is on
  and the camera is eligible for it; otherwise nothing changes.
- **The LAN discovery sweep runs only for an account that has a light.** It
  started on the first device of any kind and then broadcast on every IPv4
  interface every two minutes for the life of the process; cameras ignore
  the broadcast (their LAN address comes from WebRTC signalling), and the
  sweep's only consumers are light clients. An account of cameras alone -
  this integration's usual one - no longer broadcasts at all.

## [1.0.0rc41]

### Fixed

- **`Go2rtcClient` queues its writes to one server.** go2rtc 1.9.9 saves each
  `PUT` and `DELETE /api/streams` by reading its config file, patching it and
  writing it back, with nothing guarding that cycle; two overlapping writes
  for any two streams can tear the file (keys lost, or one duplicated, after
  which go2rtc rejects every later write with 400 until the file is fixed by
  hand). Reproduced 2026-10-08: 18 of 40 bursts of 15 PUTs corrupted the
  file. Writes to one server now wait their turn, across client objects.
- **A rejected registration logs what go2rtc said.** The warning for a
  `PUT /api/streams` that failed carries the response body on one line, so
  a duplicate key in go2rtc's own config - which names itself there - is
  read from the log instead of guessed.

## [1.0.0rc40]

### Fixed

- **The in-sync TS's secret no longer reaches Home Assistant's log.** rc39 put
  it in the URL's path, and Home Assistant logs a stream's URL - at ERROR when
  it cannot open it - masking only its credentials and the `auth`, `user` and
  `password` query parameters. The secret is now the `auth` query parameter
  (`/aidot_<id>.ts?auth=<secret>`); a request without it, or with a wrong one,
  still gets 404. A recording or view of the old URL ends at the upgrade's
  restart, as any does.

### Added

- **The in-sync TS's URL is left for the owner's tools** in `hls-ts-url` in
  the library's state directory (`AIDOT_SPROP_DIR`), owner-readable only, as a
  template (`http://127.0.0.1:<port>/{name}.ts?auth=<secret>`). A raw capture
  of a camera's TS is the reference clock for checking that recordings keep
  sound and picture in step; the secret from 1.0.0rc39 had hidden it from
  everything but Home Assistant. It is written off the caller's thread (Home
  Assistant asks on its event loop), not at all if the listener stops first,
  and removed when the listener stops - unless a newer listener's file has
  replaced it.

## [1.0.0rc39]

### Changed

- **The in-sync HLS TS is served under a secret path.** Each listener makes a
  random token and every camera's path starts with it
  (`/<token>/aidot_<id>.ts`); any other path gets 404. The listener was
  already loopback-only, but another process on the host - a Home Assistant
  add-on sharing the host network, say - could read a camera's video knowing
  only the port and the camera's well-known stream name. The token is never
  logged, and a new listener (after the integration unloads) makes a new one.

## [1.0.0rc38]

### Added

- **SDES cameras on the in-sync HLS TS (`AIDOT_HLS_DIRECT_TS`).** The SDES
  direct publisher now rebuilds the camera's RTP (single NAL units, STAP-A,
  FU-A) into whole access units for the camera's TS, alongside its AAC track.
  Loss is judged by sequence number before the re-sent-frame filter (whose
  dropped frames are not loss), and after any loss nothing reaches the TS
  until a whole keyframe, so a damaged frame is never recorded. An SDES camera
  gets a TS URL only when every session is sure to feed it: a model whose
  media the bridge decrypts (A001064, A001513) with its offer pinned to H.264
  (`AIDOT_SDES_VIDEO_PT=96`). Measured on the A001064: two Home Assistant
  recordings, one that started the camera and one that joined it running,
  kept the TS's sound-to-picture timing on every packet, and 16 pan steps put
  the motor's sound -0.03 to +0.08 s from the picture's movement.

### Changed

- **PyAV up to 19 is accepted** (`av>=14,<20`, was `<18`). Home Assistant's
  development branch now pins `av==19.0.0`, which made `[webrtc]`
  uninstallable there: Home Assistant 2026.11 would not have been able to
  install this library at all. The full test suite including end to end
  passes on PyAV 19.0.0, and the unit suite on 18.1.0.
- **A new SPS disconnects the TS's readers.** A reader keeps the decoder setup
  it built from the first SPS it saw (Home Assistant's HLS init segment), and
  the A001064 changes its SPS between sessions, so a reader carried across
  would get undecodable inter frames. The readers are dropped and reconnect,
  and the timeline starts over.

## [1.0.0rc37]

### Fixed

- **Home Assistant recordings and HLS of DTLS cameras keep picture and sound
  in step at every segment, and no longer fail on a backwards decode time.**
  The A000088's H.264 states one frame of reordering though it never
  reorders, so libav - Home Assistant's stream worker, through go2rtc or the
  in-sync TS alike - derived each frame's decode time from the jittery frame
  times. Each HLS segment then started with its picture shifted by a varying
  amount, and a recording could fail with `non monotonically increasing dts`.
  The copies this library serves, publishes and records now state no
  reordering. Measured through Home Assistant's own stream worker on the
  default path: 12 segments from 1.0.0rc36 began with picture offsets of up to
  3 ms and frames carried offsets up to one frame; with the fix, every frame's
  offset is 0, with and without direct publish. SDES cameras state nothing and
  were not affected. `AIDOT_PUBLISH_SPS_FIX=0` turns it off.

## [1.0.0rc36]

### Added

- **In-sync sound for Home Assistant's HLS view and recordings (opt-in,
  `AIDOT_HLS_DIRECT_TS`).** Through go2rtc, a recording or HLS view that
  joined a running stream had its sound late by 0.1-0.75 s, differently on
  each join, because go2rtc re-bases each track for each consumer. With this
  option a DTLS camera that direct-publishes also gets its own MPEG-TS on one
  loopback listener (`CameraMixin.hls_ts_url()`): the published H.264 and AAC,
  muxed on one clock with stated decode times, so every reader gets sound and
  picture in the same step whenever it joins. A reader that stays connected
  through a camera reconnect never sees time go backwards. Measured on real
  cameras: six recordings (two cold, four joining a running stream) matched
  the stream's own sound-to-picture timing on every packet, and with claps the
  sound landed 0.02-0.08 s after the picture. Needs `AIDOT_DIRECT_PUBLISH` and
  `AIDOT_PUBLISH_AAC`; SDES cameras are not covered yet. Off by default.

## [1.0.0rc35]

### Fixed

- **Recording a DTLS camera to an MPEG-TS file (`output_path`) keeps every
  frame and the camera's own picture.** The recording decoded the camera's
  video and re-encoded it, reading the same frame queues as the live-view
  consumer and the audio drain, so it kept only about half the video frames
  when `on_frame` was also set, and about half the audio. It could also write a
  640x480 crop of the picture when audio reached it first, turn one late frame
  into a 13-hour jump in the file's timeline, and hold video back for 10 s
  while the camera sent no audio. A `.ts` recording (also `.m2ts`, `.mts`) now
  copies the camera's H.264 as-is, with its audio as 48 kHz AAC in step with
  the picture, through the mux Home Assistant's DTLS path already uses: nothing
  is re-encoded and nothing competes for the frames. An unwritable path is
  reported before the session connects, and the session still opens. Other
  containers still go through aiortc's MediaRecorder, which re-encodes and
  keeps those defects - record to `.ts`. Home Assistant never records this way.
- **Stopping a session twice is harmless.** `WebRTCSession.stop()` and
  `SdesSession.stop()` run their teardown once, and any further or concurrent
  call waits for that run. A second stop could raise `CancelledError` after a
  slow MQTT teardown, hang after a peer-connection close that failed, or log
  ffmpeg's stderr a second time. A failing peer-connection close no longer
  escapes `WebRTCSession.stop()`.

## [1.0.0rc34]

### Fixed

- **The AAC track no longer drops real sound when a camera's audio arrives
  late.** A battery camera with motion in view often holds its audio for
  0.5-0.9 s and then sends all of it at once. The AAC track treated 0.5 s
  without audio as a quiet camera and filled silence, so the late audio that
  followed looked old and was cut - up to about 10 s of sound per 2-minute
  recording. It now waits 2 s before treating a camera as quiet, so a late
  burst is played in full.

## [1.0.0rc33]

### Fixed

- **The opt-in AAC track starts in step with the picture on a cold start.**
  When a view started an idle camera, the camera's first video was a
  buffered backlog (about 0.8-2.5 s, by model) and the AAC track started
  from "now", so its sound led the picture by that much for the whole
  recording. Until the camera's audio arrives, the AAC track now follows
  the video's media time, and for its first seconds it lines its start up
  with the video's (normally one correction). `publish_stats()` and the DTLS
  direct-publish result report the correction as `aac_align_ms`.

## [1.0.0rc32]

### Added

- **The direct publish can carry an AAC track, so Home Assistant's HLS player and
  recordings can have sound (opt-in).** Home Assistant's stream component keeps AAC and MP3
  audio and drops G.711, and the direct publish sent the camera's A-law only,
  so the HLS dialog and `camera.record` were silent. It can now also publish an
  AAC-LC 48 kHz mono track, after the A-law one, encoded in-process. Its
  timestamps follow the camera's own audio clock and do not drift against the
  picture; when an HLS view starts a cold camera session, audio can lead the
  picture by up to about 2 s for that recording, because the camera's
  buffered first keyframe is older than the first audio. Gaps are filled with
  silence, and a camera that sends no audio still gets a continuous silent
  track. Everything that reads the first audio track - WebRTC included -
  still gets A-law, unchanged. A consumer selects the track with go2rtc's
  `audio=aac` (the Home Assistant integration does this on its HLS path
  only). **Off by default**: set `AIDOT_PUBLISH_AAC=1` to publish it; unset,
  the publish is exactly as before. When on, it costs one AAC encode per
  streaming camera for as long as its direct publish runs, watched or not.
  A camera whose audio is mu-law (PCMU) gets no AAC track. It absorbs small
  camera audio timestamp jitter (up to 40 ms ahead, or up to one packet
  behind) instead of filling or trimming it.

### Changed

- **`AIDOT_PUBLISH_TIMESTAMPS` accepts `steered`, and SDES video defaults to
  it.** Other tracks stay `hybrid`. Setting the variable applies to every
  track, as before.
- **`publish_stats()` and the direct-publish `result` dict report the AAC
  track and the SDES re-send filter.** New keys: `dropped_resent` (SDES),
  `resent_filter_resets`, `aac_frames`, `aac_seconds`, `aac_silence_samples`,
  `aac_trimmed_samples`, `aac_reanchors`. `packets` and `tracks` now include
  the AAC track where one is publishing.

### Fixed

- **SDES video now runs at real time in HLS and recordings.** The direct
  publish of an SDES camera republished video frames the camera re-sends (it
  now drops them, as the DTLS path already did) and trusted a video clock
  that runs ~7% fast; it now steers that clock to real time, with a rate
  learned from the least-late frames so a cold-start backlog (up to ~1.9 s of
  camera time delivered in the first second) keeps its camera spacing.
  Two-minute recordings measured video 121.8 s after (was 130.9 s) on the
  kitchen L2 and 120.7 s after (was 129.7 s) on the PTZ.

## [1.0.0rc31]

### Security

- **Credentials that upstream `python-aidot` logs are now masked.** Two of its
  log lines carry secrets. `DeviceClient.login` logs the device's login reply
  at WARNING - Home Assistant's default level - and the device echoes its LAN
  password back in it, so any install doing LAN login wrote that password into
  its log, where it lets anyone on the LAN control the device.
  `AidotClient.async_refresh_token` logs the refresh response at DEBUG, which
  carries the account's access and refresh tokens. This package now attaches a
  filter to those two upstream loggers that replaces the value of `password`,
  `accessToken`, `refreshToken`, `token` and `aesKey` with `<redacted>` and
  leaves every other field, so the lines stay useful for debugging. Upstream
  has logged the password since 0.3.56. Logs written before this release still
  contain it.

### Changed

- **Requires `python-aidot` 0.3.56 or later.** The typed upstream shape
  (0.3.54-0.3.55) is no longer supported. On it, the LAN retry policy could not
  apply to lights at all - that client has neither of the methods the policy
  wraps - so declaring it in range promised support that did not exist. It was
  on PyPI for five days in July 2026 before 0.3.56 reverted it, and Home
  Assistant core pins 0.3.56, so no known install is affected. Installing next
  to 0.3.54 or 0.3.55 now fails to resolve instead of running without LAN retry.

### Tests

- **Live validation now exercises a real token refresh, and the release gate
  fails if it breaks.** After every camera has streamed, the harness refreshes
  the account token through `users/refreshToken`, checks that an access token
  came back and was stored where the camera layer reads it, and lists houses
  with it. Rotation is recorded but not required: on the v35 cloud a refresh
  re-issues the still-valid token unchanged. It calls the refresh directly
  rather than through `CameraClient.async_ensure_token`, which falls back to a
  full password login and would have hidden a broken refresh. Until now the
  gate proved only a login on the v35 cloud API that `python-aidot` 0.3.57 moved
  to, never a refresh. Only the validating account's token is rotated.

## [1.0.0rc30]

### Fixed

- **Works with `python-aidot` 0.3.57 and later.** Those releases added a third
  required argument to upstream's `DeviceClient` - the owning `AidotClient`,
  kept as `self.client` - so every device client this package built failed
  with `TypeError: DeviceClient.__init__() missing 1 required positional
  argument: 'client'`. The declared range admits them, so any install that
  resolved dependencies fresh broke, including a fresh Home Assistant install;
  an existing install keeps its older upstream and was unaffected. Both
  dispatch paths now pass the real account client. Upstream uses it only for
  lighting effects (`async_set_effect`), and **effects are not wired up by
  this change** - it makes 0.3.57+ work, it does not add effects support.

- **Lights on the typed upstream shape.** The non-camera dispatch path handed
  upstream the raw cloud dict directly instead of going through the
  compatibility layer. On the typed shape (0.3.54-0.3.55, which includes this
  package's declared floor) upstream reads `device.id` from it, so every light
  would have raised `AttributeError`. No CI job installed that shape, which is
  why it went unnoticed. Lights now construct there, but the LAN retry policy
  still does not apply on that shape: its upstream client has no `connect` for
  the policy to wrap. That is older than this release, and only affects
  `python-aidot` 0.3.54-0.3.55.

### Changed

- **Cloud account calls use API v35 on `python-aidot` 0.3.57+.** Upstream moved
  its API version from v17 to v35. It applies to upstream's own account calls
  (login, token refresh, houses, devices, products); the camera layer builds its
  own URLs and is unaffected. v35 was compared with v17 on the live cloud before
  being accepted: houses and devices identical, product profiles byte-identical,
  and the same authentication error codes. Live validation on 0.3.58 has since
  done a real password login on v35 and streamed every camera model; a token
  refresh on v35 has not yet been exercised.

### Documentation

- **`Go2rtcClient.ensure_stream` no longer recommends an AAC transcoding
  source.** Its docstring suggested adding `ffmpeg:<name>#audio=aac` to serve
  an AAC-only consumer such as Home Assistant's HLS player. On affected go2rtc
  builds that transcode is stamped on a 90 kHz clock while advertising
  `MPEG4-GENERIC/8000`, so playback crawls at about a tenth of real speed -
  measured as a 163 s container for 15 s of wall-clock. The docstring now warns
  against it, and `docs/CAMERAS.md` explains how to tell this apart from an
  unintended HLS downgrade, which reads the same.

### Tests

- A contract test now fails **by name** when upstream adds a required
  constructor argument, and the API-version check fails by name on any version
  not yet verified. Previously the first surfaced only as a `TypeError` from
  inside upstream.
- Stub-based tests cover both constructor arities whichever upstream is
  installed, and dispatch tests check that the account client handed over is
  the real one rather than a placeholder.

## [1.0.0rc29]

### Fixed

- **A rejected go2rtc register call no longer drops a camera to HLS when the
  stream is actually registered.** `prefer_go2rtc()` treated any non-200 from
  `ensure_stream()` as "go2rtc cannot serve this" and returned `None`, so the
  caller served through Home Assistant's HLS pipeline instead of go2rtc's
  low-latency path. go2rtc can reject the PUT and still be holding the stream:
  a duplicate stream key in its own `go2rtc.yaml` makes it answer *every*
  `PUT /api/streams` with `400 yaml: unmarshal errors: mapping key "<name>"
  already defined`, which takes every camera off the low-latency path at once,
  not just the one that owns the key. Nothing errors, so the only symptom
  reaching a user is a camera that appears to play slower than real time.
  `GET /api/streams` now settles it - the fallback happens only when the stream
  is genuinely absent.

## [1.0.0rc28]

### Changed

- **A transient cloud blip no longer logs an error.** The motion poll calls the
  cloud event list every 30 s per camera and any failure was logged at ERROR,
  so a slow afternoon on the vendor cloud produced a run of error lines that
  read as a fault. Measured on a live box 2026-09-21: 30 failures in 134
  minutes, about 2% of polls, against a 30 s request timeout, with streaming
  unaffected throughout. A failed poll is not a lost event - the next one
  re-reads the same lookback window and dedupes by event id - so a known
  transient network failure is now logged at debug, and a run of them escalates
  to ERROR once it has outlasted that window, which is the point at which an
  event can actually be missed. An unexpected exception still errors on its
  first occurrence.

## [1.0.0rc27]

### Fixed

- **The direct publish no longer reads a file on the event loop.** The serve
  spawn read the narrowed SDP with a blocking `open()`, which Home Assistant
  flags ("Detected blocking call to open ... inside the event loop") and which
  sits on the open's hot path. It goes through the executor like every other
  read there.

### Changed

- **The audio conditioning is now a table lookup.** The gain, limiter and
  A-law round trip are deterministic for a given gain, so they are baked into
  a 256-entry translate table and applied by `bytes.translate`. Measured on
  ARM: 0.858 ms per 20 ms frame (4.3% of a core per stream, inside the publish
  loop) down to 0.028 ms (0.14%). The audio is unchanged; the gain is
  quantized to 0.5 dB steps to keep one table in use as the level moves.
- **A publish's frame-gap warning says why.** A gap has three quite different
  causes - nothing arrived from the camera, what arrived was dropped (the wait
  for a decodable keyframe, or a presentation time already served), or the
  publish itself blocked - and the line could not tell them apart. It now
  measures all three *for that gap*: seconds idle waiting for a frame to
  arrive, seconds spent inside the publish, and the two drop counts as deltas
  rather than session totals.

  The idle figure is timed to the FIRST frame to arrive after the last
  publish, which is the only one of the obvious choices that works. Timing to
  the arrival that ends the gap just restates the gap. Timing to the previous
  arrival looks right and is worse: this camera family re-sends runs of
  already-served timestamps (40.75% of frames, bursts of up to 41, about twice
  a second), so a silence normally *ends* in a resend burst - measured, a
  1.33 s silence reported `0.00 s` and blamed the drop path. The drop counters
  are deltas for the same reason: the keyframe wait can only happen before the
  first publish, so as a total it would print a constant from startup forever.

## [1.0.0rc26]

### Fixed

- **A DTLS camera's audio is conditioned again under direct publish.** The
  PyAV mux this path replaces did not send the camera's audio as it arrived:
  it ran a level tracker with a gain clamp, a noise gate and a soft limiter
  toward a target level. Publishing raw A-law dropped all of that, so a quiet
  camera stayed quiet and a loud one was never limited. The same conditioning
  now runs on the published audio, reading the same knobs
  (`AIDOT_AUDIO_TARGET_DBFS`, `AIDOT_AUDIO_MAXGAIN_DB`,
  `AIDOT_AUDIO_MINGAIN_DB`, `AIDOT_AUDIO_GATE_DBFS`), with
  `AIDOT_AUDIO_AGC=0` to send the camera's bytes untouched.

### Added

- **A direct publish reports its worst frame gap.** A viewer sees a stall as a
  gap between frames; one 1.63 s gap in a 30 min soak was never explained.
  Each DTLS publish now records the largest gap between published frames and
  logs a line naming a notable one, with the video queue depth at the time
  (`AIDOT_PUBLISH_GAP_WARN_S`, default 1.0 s; 0 disables).

## [1.0.0rc25]

### Changed

- **Direct publish now only takes H.264 sessions.** The publisher is measured
  on seven cameras with H.264; a camera's H.265 has never been published,
  because the A001064 chooses its own codec and answered H.264 in 9 of 9
  sessions (4 of them offered H.265 first) and the HD/SD control that might
  have moved it is inert on that model. A session that negotiates H.265 keeps
  the ffmpeg serve, which has carried H.265 in the field all along, and says
  so in the log. `AIDOT_DIRECT_PUBLISH_H265=1` lifts the gate for anyone
  validating it on hardware. Synthetic H.265 through the publisher is covered
  by a test, which proves the publisher and go2rtc but not the camera.

## [1.0.0rc24]

### Added

- **`Go2rtcClient.ensure_stream(..., extra_sources=...)`.** A stream can be
  registered with more than one source. go2rtc serves each consumer from the
  first source whose codecs match, so a transcoding source listed after the
  live one is used only by a consumer the live one cannot satisfy - which is
  how a direct publish (PCMA audio) can still feed an AAC-only consumer such
  as Home Assistant's HLS player, with go2rtc starting that transcode on
  demand and stopping it with its last consumer. A WebRTC viewer keeps the
  untranscoded passthrough.

## [1.0.0rc23]

### Added

- **Direct publish into go2rtc, no ffmpeg (opt-in, `AIDOT_DIRECT_PUBLISH=1`).**
  A live push into go2rtc no longer needs an ffmpeg process: the library
  publishes the decrypted RTP itself over RTSP (TCP-interleaved, the form
  go2rtc 1.9.x accepts), for both transports.
  - SDES cameras swap the push ffmpeg for a `Popen`-compatible in-process
    publisher reading the same loopback ports, so the open's lifecycle is
    unchanged. SDES models the bridge does not decrypt itself keep ffmpeg.
  - DTLS cameras packetize the tapped H.264 and A-law directly instead of
    muxing MPEG-TS, and can now use `{output}` like SDES ones.
  - Packets are put back in sequence order before publishing (go2rtc does not
    reorder), with the ffmpeg serve's window: 500 packets / 0.5 s.
  - Audio goes out as PCMA (no AAC transcode; the SDES audio gain still
    applies) and is attached from the camera's negotiated answer, so a camera
    whose first audio packet trails its video no longer serves video-only, and
    the 1 s audio grace is skipped.
  - Timestamps keep the camera's frame spacing and repair its backward and
    forward jumps from the arrival clock (`AIDOT_PUBLISH_TIMESTAMPS` =
    `hybrid` default, `arrival`, `camera`).
  - Recordings, snapshots and `-` / `http://` serves keep ffmpeg.

  Measured live on seven cameras (A000088 x3, A001064, A001513 x3) against
  go2rtc 1.9.14, each opened with the switch off and on: every open passed,
  no ffmpeg ran on the direct opens, the publisher reached go2rtc sooner on
  every camera (DTLS 6.6-7.0 s -> 1.5-1.8 s; SDES 4.7-9.2 s -> 2.5-6.7 s),
  first frame on DTLS came 3.4-3.9 s -> 0.5-0.8 s, and no packet was late or
  lost. 30 min soaks on one SDES and one DTLS camera: no publisher drops, flat
  thread and fd counts. Battery cameras are released on the same ~120 s idle
  window as with ffmpeg (measured 120.2-120.4 s), so direct publish does not
  keep them awake. H.265 publishing is not yet exercised. Off by default; see
  `docs/DESIGN-direct-publish.md`.
- **`scripts/live_publish_ab.py`** - the live check for the above, which
  `live_validate.py` cannot give (a recording keeps ffmpeg). Opens each camera
  with the switch off and on against a go2rtc, reads the stream back, counts
  ffmpeg processes, threads and fds, and optionally soaks (`--soak-s`,
  `--parallel`, battery cameras capped by `--battery-soak-s`).

### Fixed

- **`aidot-go2rtc <dtls-camera> -` produces media again.** The DTLS direct TS
  server (an HTTP listener) was chosen for every destination: for `-` it bound
  a random port and wrote nothing to stdout, and for an `rtsp://` push it bound
  the target's port locally instead of publishing. It now only stands in for
  an `http://` serve.

## [1.0.0rc22]

### Changed

- **Cloud-call failures now name their exception type in the log.** A transient
  cloud timeout raises `asyncio.TimeoutError`, whose `str()` is empty, so the
  handlers - which formatted the exception with `%s` - logged
  `... failed for <id>: ` with nothing after the colon. That is unclassifiable:
  it makes every benign network blip look like the same mystery error. The
  cloud-HTTP error/warning handlers now format the exception with `%r`, so a
  timeout reads `... failed for <id>: TimeoutError()`. Behaviour is unchanged -
  the calls were already caught and returned empty.

## [1.0.0rc21]

### Changed

- **A DTLS session is not counted as delivering video until a keyframe has
  arrived.** The serve mux begins on a keyframe and discards everything before
  it, so a session carrying only P-frames yields an empty stream however many
  frames come in. Measured 2026-08-17 on an A000088: 600 frames, zero
  keyframes, ~15 PLIs, three empty segments - and the presence watchdog quiet
  throughout, because it read the frame count. The canary has counted
  keyframes separately since then; the serve loop now consults that count when
  deciding whether video has started, so a P-frame-only session reaches the
  same "give-up" verdict as a video-less one and the abandon counter can act.

- **The BLE-mesh hub relay (`aidot_cameras.ble_gateway`) is removed.** It
  shipped in 0.14.0 as control for mesh bulbs behind a `BleMesh_Hub`, relaying
  over the hub's TCP:10000 channel. It never gained a consumer: no module in
  this package imported it, the Home Assistant integration never wired it, and
  the branch that would have was closed unlanded because there is no mesh hub
  on the reference fleet to validate against - the 0.14.0 note that the account
  "has a mesh hub but no mesh children" no longer holds either. 564 lines with
  green tests and zero callers is dead weight in every wheel. It was never on
  the API-stability table, so this is a removal rather than a deprecation; a
  consumer that needs it can take the module from the 0.14.0-1.0.0rc20 history.

- **A first-media stall now records whether the camera's answer carried ICE
  credentials**, beside the candidate count it already reported. A
  `nominated=none` stall with a zero-candidate answer had two causes the count
  alone could not separate - a malformed or empty answer, versus a camera that
  ran ICE and gathered no candidate of its own - and the two want different
  investigations. The stall WARNING now reads `answer=0-candidates (no creds)`
  or `answer=0-candidates (creds present)`, and flags candidates that arrived
  without credentials too. Diagnostics only: no streaming behaviour changes, the
  default path is byte-identical, and the credential itself never reaches the
  log.

### Fixed

- **A nominated candidate that never answers no longer burns the whole
  first-media wait.** The trigger that starts media arms within about a second
  of the camera's answer or never (ROAD-TO-1.0 item 3), yet an attempt whose
  nominated candidate answered nothing still waited the full 75 s before
  retrying. Seen 2026-09-15 on an A001513 answering with only its own
  on-subnet host address (`<camera-ip>`, to a host at `<ha-ip>`),
  which `_candidate_is_off_subnet` cannot flag: four stalls in three minutes.
  The address was the camera's real one - ARP resolves it to the camera's own
  MAC and ICMP to it comes and goes - so the likely shape is a battery camera
  dozing after it answered, not a dead address. Now, once a
  candidate has been nominated and a grace
  (`AIDOT_SDES_UNREACHABLE_NOMINEE_GRACE_S`, default 20 s) passes with zero
  inbound STUN Binding Success and no peer-reflexive candidate learned from a
  relay-carried probe, the attempt is abandoned to the retry. Measured from
  nomination, not the open, so a battery camera still waking is never clipped;
  any Binding Success or a learned relay peer keeps the wait alive, so the
  relay-observed-peer recovery is preserved. A reachable camera is unchanged -
  its Binding Success lands well inside the grace.

## [1.0.0rc20]

### Fixed

- **A `max_seconds` bound is honoured again.** `1.0.0rc19` introduced arrival
  stamping (`-use_wallclock_as_timestamps 1`), and that input option does not
  compose with `-t`: the stamps become wall-clock epoch values and the bound is
  then measured against a timeline that no longer starts near zero. Measured on
  ffmpeg 8.1.2 a 3 s bound produced an unusable 262-byte file; on 9.0.1 it
  overran to end-of-input instead. Which way it breaks depends on the ffmpeg
  build. Moving `-t` to the input side does not help - both placements fail.

  The bound is only ever asked for by a snapshot or the `-f null` drain, never
  the live stream, so a bounded run now simply gives the flag up. The live serve
  keeps stamping by arrival; snapshots are bounded again.

- **A sub-second bound no longer becomes `-t 0`.** The bound was built with
  `int()`, so `max_seconds=0.5` asked ffmpeg for no output at all.

- **A void session goes straight to a full login.** Error codes 21027 and 21041
  mean the session itself is finished, and the refresh token with it - but they
  were routed exactly like 21026 (expired access token): refresh first, and a
  full re-login only if that refresh *failed*. If the refresh endpoint instead
  handed back a token the server then refused, every call site retried once
  with it and stopped, and nothing re-logged in. 21026 still refreshes;
  21027/21041 now re-login directly. `async_ensure_token(force_login=True)` is
  the new entry point, and a caller's own refresh callback that takes no
  argument keeps working.

## [1.0.0rc19]

### Changed

- **The serve now stamps its input by ARRIVAL rather than trusting the camera's
  RTP clock** (`-use_wallclock_as_timestamps 1`; `AIDOT_SERVE_ARRIVAL_TS=0`
  restores the old behaviour).

  Instrumented at the bridge on an A001513: the camera emits a packet that is
  the **next in sequence**, that nobody asked to be resent, and whose RTP
  timestamp is **~1.7 s in the past** - on a 30-second period. Nothing is late,
  reordered or lost, so no packet is worth dropping and no gate or flush
  applies. The timestamps themselves arrive broken.

  ffmpeg absorbs it by clamping, which is why live view is unaffected, but it is
  what makes Home Assistant's recorder refuse a cold mux. For a live source,
  arrival is the honest clock. Both media share one input, so this applies to
  audio and video alike and their relative timing is preserved.

  **MEASURED ON THE BOX, and it works.** The warning is a muxer complaint and
  only the box runs `-c copy -f rtsp` into a live go2rtc consumer, so four local
  harnesses failed to reproduce it and a local A/B proved nothing either way.
  Controlled five-minute views on an A001513, warnings attributed per device:

  | | before (rc18) | after (rc19) |
  |---|---|---|
  | backward-DTS warnings | 6.1 and 6.8 per streaming-minute | **0 and 0** |
  | video vs audio start | 2.7-3.9 s apart | **both 0.000 - 0 ms skew** |
  | decode errors | 3.8-4.9 /s | 4.7 /s (unchanged) |

  Roughly 67-75 warnings were expected across the ~11 streaming-minutes after
  the upgrade and none occurred; the last one anywhere is timestamped 21 minutes
  BEFORE rc19 started running, while 3026 remain in the buffer - so the counter
  demonstrably still counts. A/V alignment improved as a side effect: on the
  camera's clock video started seconds after audio, and on arrival stamping they
  start together.

## [1.0.0rc18]

### Fixed

- **A battery camera never got time to wake before the command arrived, so
  control commands were silently dropped.** `_mqtt_device_cmd` published the
  low-power wake and the command in a single batch, back to back. A deeply
  asleep camera is still coming up when the `setDevAttrReq` lands behind the
  wake, so it drops the command -- while the broker's own response still scans
  as an ack. Every attempt returned success and changed nothing.

  The wake now goes out as its own publish and the command follows after a
  settle.

  | | |
  |---|---|
  | settle | **5 s**, the shortest gap measured to work |
  | warm window | **30 s**, so a burst of writes wakes once, not once per attribute |
  | mains cameras | never woken, never delayed |

  Proven on an A001513 on 2026-09-08. Writes to `lightBehavior` had failed for
  hours; opening a keepalive session woke the camera in 13 s and the identical
  write landed first try; a bare wake plus a 5 s gap landed it with no session.
  The fixed library then landed two writes on a genuinely sleeping camera, the
  second after the warm window had lapsed so it rode its own wake.

  The warm window is deliberately well under the ~80 s after which a write was
  observed to stop landing, so a burst's tail cannot arrive at a camera we only
  think is still awake. A clock that goes backwards wakes rather than disabling
  the wake for good, and a failed wake never blocks the command.

  **`async_wake_camera()` is not a substitute**: its HTTP 200 means the cloud
  accepted the wake, not that the camera came up, and a write 20 s later still
  did not land.

  Why this hid: `Dimming` and `LingerDuration` are cloud-shadowed and land on a
  sleeping camera anyway, so one sleeping camera would accept two settings and
  drop a third -- which reads as an attribute problem rather than a timing one.

## [1.0.0rc17]

### Added

- **`CameraDeviceInformation.declared_properties`** -- every property identity
  the MODEL declares in its cloud profile, which is the list the vendor app
  gates its settings pages on.

  This is not the same thing as the device's `properties` dict, and the
  difference is what makes a control lie. Measured on an A000088 on
  2026-09-08: the cloud reports `LingerDuration = "30"`, the camera asked
  directly over LAN has no such attribute at all, and writing it is
  acknowledged while nothing changes on the camera or in the cloud. `rc16`
  shipped a control gated on the reported value, and on that model it could
  never have worked.

  Keyed on `identity`/`code`, never on `name`: the profile's display name is
  often a placeholder like `propertyName_lightBehavior_<productId>`, and a
  name-keyed search reports that no model declares a property every model
  declares. An unreadable profile yields an empty set, which callers must read
  as **unknown** rather than "declares nothing".

### Fixed

- Nothing in this library behaved wrongly; the gate that needed this data lives
  in the integration. Recorded here because the distinction above is the part
  worth not re-learning.

## [1.0.0rc16]

### Added

- **The settings that sit under "light up when someone appears" are now
  readable and settable.** The master toggle -- what the vendor app labels
  "When Someone Appears" -- has always been `autoLightEnable`, and this library
  already exposed it. What was missing were the settings beneath it, read from
  the cloud device profile for `LK.IPC.A001513` (the L2):

  | attribute | offered by the camera |
  |---|---|
  | `LingerDuration` | 20 / 30 / 40 / 50 seconds, default 30 |
  | `Dimming` | 10-100, default 100 |
  | `lightBehavior` | Constant=0, Flash=1, default 0 |

  `async_set_light_linger_duration(seconds)` and
  `async_set_light_brightness(level)` cover the first two, and the values land
  on real hardware -- written, read back changed, and restored, on an A001513
  and an A000088. Both refuse a value the camera does not offer instead of
  sending it: the duration is an enum of exactly four, and an out-of-range
  write is accepted on the wire and ignored, which is how a control comes to
  report a setting the camera never applied. The brightness floor is **10, not
  0** -- 0 is out of range rather than "off".

  Status gains `light_linger_duration`, `light_brightness` and
  `light_behavior`, each `None` until the camera reports it. An A001064 reports
  neither duration nor behaviour at all, so those stay unknown there rather
  than reading as a default.

  `light_brightness` is read from `Dimming` **without** letting `Dimming` reach
  the light-platform brightness field, which is why that key is filtered in the
  first place. Both facts now have a test.

### Known not to work

- **`async_set_light_behavior` acks and does not land**, and nothing should
  build a control on it yet. Six attempts across an A001513 and an A000088, as
  int and as string, every one returning True and every read-back over the next
  20 s still reporting the old value -- while `LingerDuration` and `Dimming`
  landed within 4 s on the same camera in the same session. So it is the
  attribute, not a sleeping camera or a lagging cloud. The untested hypothesis
  is that the camera takes it only while the automation is armed, which is
  untested because arming it makes a real floodlight come on in someone's
  house. The method is kept, documented, and deliberately not wired to
  anything -- the same call made for `async_set_resolution`.

## [1.0.0rc15]

### Added

- **The camera's automatic siren can now be read and set.**
  `async_get_auto_alarm()` returns `{autoAlarm, motionDetection, humanDetect}` --
  a master switch and the two events that fire it -- and
  `async_set_auto_alarm(key, enabled)` changes one of them.

  This is not a duplicate of anything already exposed, which was checked rather
  than assumed. On an A000088 its `motionDetection` read `0` while the camera's
  own motion-detection setting read `True`; on an A001064 its `humanDetect` read
  `0` while `getRoiHuman`'s read `1`. Two independent settings that share field
  names.

  The setter is read-modify-write against the camera's own object, which matters
  more here than anywhere else in this library: rebuilding the payload from our
  own key list could arm `autoAlarm` as a side effect of changing a trigger, and
  make a camera sound a siren nobody asked it to. Verified on both mains models
  with the master left at `0` throughout and asserted still `0` after each
  write -- the triggers are inert while it is disarmed, so nothing sounded.

  A camera that does not answer reads as **unknown**, never all-off. That is the
  worst of the three states to guess at here: a confident "off" would read as
  "the siren will not sound" without the camera having said so.

## [1.0.0rc14]

### Changed

- **Every session now tells the camera what kind of client it is.** The peer id
  carries a client class in one character, and this library was filling it with
  a random hex digit -- announcing a class the vendor does not define eleven
  times in sixteen. It now announces `2`, `EN_WEBRTC_CLIENT_TYPE_WEB`, which is
  what the vendor's own web app sends.

  This was tried once before, with `0` (`APP_ANDROID`), and reverted the same
  day because it stops the A000088 streaming: the camera accepts the session and
  then sends nothing. That finding stands, and it was recorded as "pinning the
  class breaks the A000088" -- one arm generalised into a rule. `2` is not `0`.

  Screened before shipping, on the same commit with only the environment
  differing:

  | arm | A000088 |
  |---|---|
  | `0` APP_ANDROID | 0 of 3 cameras, 0 of 9 attempts |
  | `2` WEB | **9 of 9 cameras across three runs**, nearly all first attempt |
  | random (previous default) | 29 of 30 across ten runs |

  The last of those three runs was made under the exact condition the class-0
  failure was found in -- nothing else holding a session, fleet drained, opens
  driven from the LAN -- where class 2 took 3 of 3 on the first attempt.

  Class 2 is not one of the smart-home classes (3 and 4) that skip the camera's
  keepalive watchdog, so this changes what a session claims to be and nothing
  about how the camera polices it. The other five characters stay random:
  pinning all six would make every peer id identical across opens, which is
  cross-session reuse.

### Added

- `AIDOT_EXPT_PEERID_CLASS` screens that character without a file, for harnesses
  that can only pass environment variables. It pins the class and nothing else --
  the trailing integers encode transport, and an SDES tail sent to a DTLS camera
  is silently discarded.

## [1.0.0rc13]

### Added

- **The cameras type their detections, and now you can read and set that.**
  These models separate a person from a vehicle from a package from a pet, and
  the library only ever exposed motion on or off plus a sensitivity number.
  `async_get_detection_types()` returns `{key: bool}` and
  `async_set_detection_type(key, enabled)` arms one of them.

  Probed read-only on real hardware before anything was written: an A000088 and
  an A001064 both answer `getRoiHuman` with five flags -- `humanDetect`,
  `vehicleDetect`, `packageDetect`, `petDetect` and `publicZone` -- and
  `humanDetect` already reads 1 on both, so the hardware has been doing this
  all along.

  The setter is read-modify-write against the camera's own object rather than a
  payload built from our own key list. `publicZone` rides in the same object
  and is a real per-camera setting -- 0 on the A000088 and 1 on the A001064 in
  the same probe -- so rebuilding the payload would silently reset something the
  library does not model. Verified against both models: toggling `petDetect`
  took, read back, and left `publicZone` and `humanDetect` untouched, and both
  cameras were restored to their original state.

  A camera that does not answer reads as **unknown**, never as all-off. A
  battery A001513 answers nothing at all here because it is asleep, and
  reporting that as four disabled detectors would invent a state it never
  claimed.

## [1.0.0rc12]

### Fixed

- **The library was the loudest thing in a Home Assistant log.** HA's own rate
  limiter fired against `aidot_cameras.camera.webrtc_open` twice in ten minutes
  on an idle box with three cameras connected.

  The open reports its progress through a helper designed as a status *channel*
  for the command-line tool: when something is routing those messages to a
  screen it logs at DEBUG, and when nothing is, the log itself becomes the
  channel and it logs at INFO. Under Home Assistant nothing ever routes them,
  so every message landed at INFO -- per-packet bridge diagnostics and
  per-tick upkeep sharing a severity with the handful of lines that describe a
  session's life.

  There is now a second channel for the steady-state messages. It still feeds
  the command-line tool's stream, so nothing is lost there, but it logs at
  DEBUG whether or not anything is listening. Measured against an 11.7-hour
  window from a live box containing 14 real camera opens, INFO lines from the
  library fall from 39584 to 437 -- from roughly 3400 an hour to 37. The
  lines that describe a session are deliberately untouched.

- **A camera's decrypted payload was being written to the log in the clear.**
  One bridge diagnostic dumped the full decrypted contents of a packet as hex,
  at INFO, which put a camera's audio into a user's log file. That dump and two
  others are now bounded to a length and a 32-byte prefix. A header is what
  identifies a packet; the rest was never a useful diagnostic.

- **A connection failure could take the diagnostic that explains it with it.**
  When a WebRTC connection fails, the library prints each transport's DTLS and
  ICE state so the failure can be attributed. A single `try` wrapped both the
  reading and the reporting for every transport, with two consequences: one
  unreadable transport ended the loop and hid every transport after it, in a
  diagnostic whose whole purpose is finding the broken one; and if the
  reporting channel itself raised, the handler called that same broken channel
  a second time on its way out, and that exception escaped into the WebRTC
  stack's event dispatch. Each transport is now read and reported
  independently, and reporting cannot raise.

- **A device-list summary repeated forever.** The line naming accessories this
  library cannot drive -- Zigbee sensors, remotes -- was rebuilt and logged on
  every device-list refresh, 143 identical copies in 11.7 hours. It now reports
  when the set changes, which includes the first time and includes it going
  away, and keeps the identical repeat at DEBUG.

## [1.0.0rc11]

### Fixed

- **A camera's video connectivity checks were being answered with credentials
  it had never been given.** The offer carried a separate ICE username and
  password for each media section, but the compression step that builds the
  message the camera actually receives keeps only the *first* pair in the whole
  document and drops the rest. So the camera only ever held the audio pair,
  while the video socket signed its STUN exchanges with the video one.

  The offer now carries a single pair for the whole session, which is what the
  camera holds and what the vendor's own app sends. Confirmed on the wire: the
  camera sends connectivity checks to the video socket and completes them
  there, so it does inherit the session pair rather than needing one per
  section.

  Nothing was visibly broken by this - the cameras tolerated it - but every
  session was authenticating one of its two sockets against credentials the far
  end did not have.

- **ICE credentials now use the character set the standard defines.** RFC 5245
  allows letters, digits, `+` and `/`; we were generating URL-safe base64, which
  substitutes `-` and `_`. Measured over 4000 generations, that put an
  out-of-spec character into 12.5% of usernames and 49.9% of passwords. The
  password is also 24 characters now rather than 22 - the standard's floor, and
  what the vendor app sends.

## [1.0.0rc10]

### Fixed

- **A camera that cannot stream no longer costs 86 seconds and a dead ffmpeg on
  every attempt.** When an open observed no video at all, the serve was launched
  anyway; ffmpeg then failed immediately -- `Could not find codec parameters ...
  unspecified size`, `dimensions not set`, `Could not write header` -- and the
  attempt retried into the same thing. Measured on a camera that dropped off the
  WiFi: 11 attempts and 6 stalls in 25 minutes, each spawning an ffmpeg that
  could not start. Such an attempt now abandons to the retry instead.

  This had been limited to one narrow path on the reasoning that the ordinary
  timeout was a transient Home Assistant's stream worker tolerated and retried
  into. That is retracted: it was a permanent failure being looped on.

  Press-to-talk, the siren and snapshots share the same open path, need no
  inbound video, and are explicitly never abandoned by this.
  `AIDOT_SKIP_DOOMED_SERVE=0` restores the old behaviour.

- **A battery camera's session no longer loses its audio to a few hundred
  milliseconds.** When the stale-offer backstop ends the wait just before the
  first packets arrive, the serve was built with nothing observed and stayed
  video-only for the whole session. It now waits a short grace first -- measured
  with media arriving 4.2 s after the wait ended. `AIDOT_ABANDONED_MEDIA_GRACE_S`
  (8 s, `0` disables).

- **A malformed `AIDOT_ABANDONED_MEDIA_GRACE_S` no longer stops the library
  importing.** It was parsed at import, so one bad value took the integration
  down at setup rather than degrading. It is now read per open and ignored if
  unparseable, which also makes the documented `0` escape hatch work without a
  restart.

- **`AidotCameraNoMedia` is importable from the package root**, like the other
  camera exceptions. Its own docstring tells callers to pace it differently from
  an open failure, which they could not do while the name resolved only inside
  `aidot_cameras.exceptions`.

## [1.0.0rc9]

### Fixed

- **The shortened echo wait no longer risks silently disabling a branch.** The
  wait cut in `1.0.0rc8` rested on one deployment's 17-out-of-17. A camera whose
  echo lands between the new value and the old 2 s would miss it -- and whether
  that echo arrives also decides whether the reply is built, whether the ICE
  window runs 20 s or 2.5 s, and whether the reconnect retry is armed, so the
  branch would go quiet and stay quiet.

  The short wait is now the wait for a camera never seen to echo. An echo seen
  at any point -- including after the wait has already expired -- is remembered
  for that camera, and every later open on it waits the full 2 s again. The late
  echo is not acted on in the open that saw it: the reply has to be sent before
  the relay allocation and the connectivity checks, so building it afterwards
  would reorder the handshake with no camera available to measure the result. It
  is logged, and the line names the setting that makes the longer wait
  permanent.

- **The broker's echo of our own answer could be mistaken for the camera's.**
  It carries our own peer id, so it passed the accept filter, and it resolved
  the future the nomination reads its addresses from -- which meant a session
  could nominate its own host and relay-reflexive candidates, with its own
  credentials, and never connect. Our own answer is now recognised by its sender
  and dropped rather than delivered. Nothing downstream wants it: the SDES path
  built that answer and already holds every value in it.

- **Two views of one camera opening at once could disturb each other's
  handshake.** The marker saying the camera's answer had arrived was stored per
  camera but read per open, so one open could leave its connectivity window on
  the other's answer, or lose its own marker to the other's reset. Both windows
  now ignore a marker older than the open reading it.

## [1.0.0rc8]

### Changed

- **A cold SDES connect is 2.5 s instead of 6.7 s.** Two waits on that path were
  spending time on things that had already happened.

  The ICE responder window was written when the camera's answer arrived after it
  closed, and shortening an earlier wait inverted that: the window then sat for
  seconds holding the credentials the nomination needed. It blocks the event
  loop while it runs, so the answer could not be seen from inside it. The answer
  is now marked ready off that thread, and the window leaves as soon as the
  credentials are in hand and the camera has started its connectivity checks --
  which is also all the window was still waiting for, because an incoming media
  packet already broke out of it, a camera that never probes already left early,
  and the media bridge takes over answering probes about 30 ms later. A camera
  that has sent no probe is untouched, which is every relay-path battery camera
  measured.

  The webrtcReq-echo wait was a flat 2.0 s for the models that were thought to
  need the reply it builds. Over 18 hours of logs, 61 opens: the 17 that took
  the wait timed out 17 times out of 17, the reply was never built once, and all
  17 streamed anyway. It is now 0.25 s, and the timeout is logged rather than
  swallowed. `AIDOT_SDES_ECHO_WAIT_S` restores the old value.

  Measured over five consecutive cold opens on the reference camera: first media
  6702 ms -> 4195 ms -> 2489 ms, nomination 4.60 s -> 2.09 s -> 0.34 s. Battery
  and DTLS cameras are unchanged; neither takes either wait.

  One caveat, stated because the evidence is one fleet: whether that echo
  arrives also selects whether the reply is built, how long the ICE window runs,
  and whether the reconnect retry is armed. An echo landing between the new
  value and the old 2.0 s would now miss it. Such an echo is logged when it
  turns up, and `AIDOT_SDES_ECHO_WAIT_S=2.0` restores the old wait without a
  build.

### Documentation

- **Retracted: the reference PTZ does not answer one codec and send another.**
  Read off the wire across 44 cold opens -- 40 negotiated H.264 and 4 negotiated
  H.265, and in every one the answer matched the bitstream. The old claim reads
  as a demux bug and very nearly bought a fix for one that does not exist.

## [1.0.0rc7]

### Fixed

- **A battery camera went back to sleep in the middle of its own handshake.**
  `setKeepAliveTime` was sent once at open time -- which on a cold camera is
  before it is awake, so it went nowhere -- and then renewed on a cadence
  measured from the open rather than from the camera's wake. Measured on an
  A001513: the camera woke at +10.9 s, stayed awake long enough to emit motion
  events, and was asleep again at +39.8 s with the handshake still running,
  after which no media ever arrived and the open finished at +103.6 s. The
  keep-alive is now re-asserted the instant the camera announces itself, which
  is what the official client's live view does on mount.

- **A stalled first attempt held the full 75 s first-media window.** When a
  battery camera was silent as the wait began, has since been heard from, and
  has still sent nothing, the attempt is now abandoned to the retry -- whose
  fresh offer is served in about 5 s. Measured from the camera's first sighting
  rather than its latest message, because a camera emitting an event every 5 s
  while its handshake goes nowhere would otherwise push the decision out until
  it had gone back to sleep. `AIDOT_BATTERY_STALE_OFFER_GRACE_S` (15 s, `0`
  disables).

- **Signalling log lines could not be attributed to a camera.** The MQTT
  connection carries the whole account and every concurrent open's dispatcher
  logs every message, so one message appeared five or six times and belonged to
  none of them in particular. Lines now carry the sender, read from `srcAddr`'s
  prefix convention, and a message that is not from a camera says so rather
  than being mislabelled as one.

### Performance

- **1.25 s of dead time removed from every SDES open.** The `livePlayReq`-echo
  wait dropped from 5.0 s to 0.25 s once it was measured, but the fast-liveplay
  path kept 1.5 s because that evidence covered the other wait only. Measured on
  its own: 22 runs, 22 timeouts at 1500-1501 ms, no echo ever received. Both
  paths now use 0.25 s. On an A001064 the cold open went from 7044 ms to
  6707-6744 ms to first media; on a battery camera the signalling ahead of
  `webrtcReq` went from ~2.15 s to ~0.82 s.

### Added

- `AIDOT_BATTERY_WAKE_GATE_S` -- hold a battery camera's offer until the camera
  itself answers, which is the official client's own shape. **Measured on
  hardware and shipped off (`0`)**: on this camera family the live-play
  signalling is itself what wakes the camera, so withholding the offer withholds
  the wake. At a 20 s budget, on a camera settled for ten minutes, the gate ran
  its whole budget with the camera silent, the offer went out at +20.9 s, the
  camera's own wake announcement arrived at +23.6 s (after the offer) and first
  media at +27.0 s -- against 5.4-10.0 s on the same camera with no gate. Kept
  as a lever for anyone re-testing on other firmware.

## [1.0.0rc6]

### Fixed

- **A camera that does not echo our `seq` had every reply discarded.** The
  reply matcher required the request's `seq`, which turns a camera that answers
  into one that appears silent -- seen live as `no reply from <device> (4
  messages seen)`. The device id remains a hard filter, because the persistent
  connection carries the whole account and without it one camera reads
  another's answer. `seq` is now only a preference. On the fleet measured every
  reply did carry a matching seq, so this removes a latent failure mode rather
  than a demonstrated one.

- **`aidot-go2rtc` turned a truthy env var into an explicit "off".** The CLI's
  env reader tested the literal `"1"`, so every other value became a `False`
  passed down to `start_keepalive` as a deliberate override. `AIDOT_FAST_CONNECT=true`
  -- the spelling the README documents and `webrtc_open` accepts -- therefore
  *disabled* fast connect rather than enabling it.

  Accepting `1/true/yes/on` is only half of it, because the library's resolvers
  do not share one convention: `AIDOT_FAST_CONNECT` is a truthy allowlist over a
  default of off, while `AIDOT_SDES_SERVE_AUDIO` is a falsy denylist over a
  default of **on**. A single reader cannot mirror both, and folding an
  unrecognised value to `False` is silently destructive on the second:
  `AIDOT_SDES_SERVE_AUDIO=` with no value -- what an empty systemd `Environment=`
  or compose entry produces -- would have dropped audio the library was going to
  serve, with nothing in the log to say why. Anything not plainly true or false
  now returns "no opinion", leaving the knob unset so the library's own resolver
  reads the environment. Verified on an A001064: opened with
  `AIDOT_SDES_SERVE_AUDIO=true` the serve delivers h264 1280x720 + aac 48000,
  where the old reader produced video only.

  Only the standalone CLI was affected. Home Assistant sets these per camera and
  never went through this reader.

- **Two CLI log lines described the wrong path.** The DTLS RTSP push advertised
  AAC while that path transcodes to G.711 (the RTSP muxer refuses the mux's ADTS
  AAC), and the warning for an SDES camera given a non-`rtsp://` output promised
  an HTTP serve for outputs that are not `http` and are in fact taken as a
  publish target.

### Changed

- **A camera on an unreachable subnet now says so.** When every ICE candidate a
  camera offers is a private address on a network this host is not on, the log
  states that directly instead of reporting `first media never arrived` 75 s
  later. Measured on an A001513 advertising `<camera-ip on another subnet>` to a host on
  `<ha-subnet>/24`: STUN binding successes still accumulate, so connectivity
  looks fine, but the data channel never establishes and no media ever arrives
  (`inbound-media=0` with `decrypt-failed=0` -- nothing reached us at all). The
  old wording sent people looking at the camera; the cause is that it sits on a
  different network segment, typically a mesh node, extender or guest SSID.

  Detection only. The relay is already advertised and TURN permissions are
  already installed for every camera candidate; these cameras simply do not use
  it, and forcing `AIDOT_SDES_CONNECTION_MODE=relay` is documented as not
  steering them. Public relay and reflexive candidates are never flagged, and
  when the host's own networks cannot be determined nothing is flagged at all.

## [1.0.0rc5]

### Fixed

- **Camera property reads returned nothing inside Home Assistant.**
  `async_query_device_action` opened its own MQTT session, which connects with
  the same `mqttClientId` the integration's long-lived connection already uses
  -- and a broker evicts the older session on a duplicate client id. The query
  and the integration knocked each other off, so the reply never arrived and
  the call returned `None`, indistinguishable from "this camera does not
  support the action". It only appeared to work when tested with the
  integration stopped, the one condition that hides the conflict. It now uses
  the persistent connection, exactly as `_mqtt_device_cmd` already did, and
  falls back to a per-op session only when there is none. A missing reply is
  also logged rather than returned silently.

- **One camera could read another camera's answer.** The persistent MQTT
  connection is subscribed to the whole account, so replies for every device
  arrive on it, and the matcher keyed on the action alone. Observed live: four
  cameras all reported identical SD-card figures, which belonged to whichever
  camera answered first. Replies are now matched on the device id and on the
  request's own `seq`.

## [1.0.0rc4]

### Fixed

- **A camera could fail to publish for a moment after Home Assistant restarts.**
  The serve ffmpeg is launched as soon as media arrives, and go2rtc's RTSP
  listener may not be back yet. ffmpeg's first connect was then refused, it
  reported `Could not write header (incorrect codec parameters ?)` and exited
  145 -- which reads as "stream ended" and took that camera's view down until
  something retried. Measured on a live deployment, every occurrence sat inside
  a one-minute window around a restart and none in steady state. The publisher
  now waits (bounded) for the target to accept a connection before launching,
  and still launches afterwards if it never does, so a genuinely dead target
  surfaces as ffmpeg's own error rather than a silent refusal to start.

### Added

- **Sound detection, WiFi and SD-card details.** The cameras answer several
  `devActionReq` reads with real data that nothing could reach while the only
  helper returned a bool. `async_query_device_action` returns the camera's
  reply, and on top of it: sound detection (`sound_enable`, `glass_Break`,
  `smoke_T3`, `smoke_T4`, `baby_cry`, `all_sound` on the cameras measured, read
  and write), WiFi SSID and signal, and SD-card present/total/used. A camera
  that does not answer reads as unknown, never as all-off -- battery cameras
  reply to none of these while asleep.

### Fixed

- **`devActionReq` was going out in a shape the camera ignores.** We sent only
  `devId`, `action` and `in`; the vendor app's builder also sends `seq` and
  `tst` at the top level and a `parentId` beside `devId`. Measured against a
  real camera, the short form drew no reply at all on any response topic. The
  siren (`playSound`) rides this request, so that control could not have been
  working.

### Added

- **`async_reboot()`** -- asks a camera to reboot, the same
  `devActionReq({action: "RebootFunc", in: []})` the app's camera settings page
  sends. It reports that the request was sent, not that the camera rebooted: a
  reboot succeeds by leaving the network, so waiting for an acknowledgement
  would report success as failure. It refuses when the cloud explicitly reports
  the camera offline, mirroring the app, which only offers the button on a
  reachable device. The camera is away for a few seconds afterwards.

## [1.0.0rc3]

### Fixed

- Direct-TS serve: a new consumer is spliced on a real video keyframe instead
  of a container flag. The mux knows when it is about to write one and was
  discarding that knowledge; everything downstream then tried to rediscover it
  from the container, which does not carry it -- PyAV's mpegts muxer does not
  set `random_access_indicator` on the video PID for this stream, so a sync
  gated on that flag never fires. The fallback accepted a random-access point
  on ANY pid, and AAC audio sets that flag about 50 times a second, so a late
  joiner was spliced onto audio and handed video mid-GOP referencing an SPS/PPS
  it never received -- "non-existing PPS 0 referenced", a video track that
  never produces a frame. The mux now announces the keyframe to the sink before
  muxing it. The old test survives only as a grace-period fallback for a source
  that never signals, and is disabled outright once a source has signalled.

## [1.0.0rc2]

### Changed

- SDES open: the `livePlayReq` echo wait on the models excluded from
  fast-liveplay (the A001064 and the other role-reversal cameras) drops from
  5.0 s to 0.25 s. Across 22 h of logs it ran 169 times and timed out 169
  times, and none of the 5000+ inbound messages in that window was a
  `livePlayReq`; the code proceeds on timeout anyway, so the wait has never
  changed behaviour, only delayed it. Measured live on an A001064: time to
  first media falls from 11534 ms (n=4, sd 100) to 6819 ms (n=5, sd 114) --
  4715 ms, 41% of time-to-first-frame -- with no open failures in either arm.
  Fast-liveplay models keep their 1.5 s, which came out of its own soak.
  The wait is still honoured, so a broker that does echo still short-circuits
  it. Override with `AIDOT_SDES_LIVEPLAY_ECHO_S`.

## [1.0.0rc1]

Same code as 1.0.0b34, which is published and validated; this is the version
string moving from beta to release candidate.

`docs/ROAD-TO-1.0.md` names one open item for 1.0.0 - "two weeks with no
streaming-breaking release", with the cadence as the evidence - and that clock
has not run yet. An rc says the shape is right without claiming the cadence.
Still a PEP 440 pre-release, so plain `pip install` and HACS do not pick it up.

## [1.0.0b34]

### Fixed

- **The SDES data channel is now acknowledged, which ends the A001064's 80.2 s
  streaming cliff and restores PTZ, two-way audio and SD listing for the whole
  session.** SCTP puts acknowledgement on the receiver (RFC 4960 s6.2) and this
  library never sent a SACK. The camera pushed a DATA chunk on the control
  channel, we acknowledged none of them, its retransmission timer ran to
  exhaustion, and it ABORTed the association. Measured over 47 stalled sessions,
  timed from first media:

      last camera DATA on the control channel   58.35 s   sd 0.10
      last SACK the camera sent us              60.08 s   sd 0.05
      first SCTP ABORT from the camera          61.42 s   sd 0.10
      session torn down                         80.2  s

  After the abort the AVIO heartbeat (5156) could no longer reach the camera, so
  its keepalive clock stopped being refreshed and its own 20 s watchdog closed
  the session with -50020: 80.2 - 60.08 = 20.1 s against a 20.000 s constant in
  the camera. On hardware the camera answered every heartbeat with an ABORT from
  61.4 s; with the fix it answers with a SACK and the session runs unbounded.

  The same dead channel is why PTZ, two-way audio and SD listing stopped
  answering about a minute into every session - they all ride it. A PTZ command
  issued at 470 s reached our socket and the camera never saw it.

  The camera's own send pattern is the independent confirmation: DATA used to
  arrive every ~3 s (retransmissions of unacknowledged chunks) and now arrives
  once per heartbeat.

- **A fragmented reply is reassembled before it is parsed, which makes SD card
  listing work on SDES cameras for the first time.** A DATA chunk carries B and E
  flags (RFC 4960 s3.3.1) and a ~2.8 KB listing page arrives as several ~1.2 KB
  fragments. Every fragment was handed to `parse_avio_response` as though it were
  a whole frame: the first was correctly refused (its declared payload length
  overruns the fragment) and the rest decoded as junk command ids. The reply sat
  on the wire while the caller timed out and the card read as unreadable. The
  DTLS path reassembles in its SCTP stack, which is why this only ever affected
  SDES. An A001064 now returns eight days of recordings.

- The peer id's client-class character is deliberately still random. The
  A001064 does read its client class from the first character of the peer id's
  second field - its firmware, the vendor Android app and the vendor web app all
  agree - and setting it correctly was tried in this release and reverted before
  publication. Pinning it fleet-wide stops the A000088 streaming: three of them
  went 0 for 3 over nine attempts, each completing its DTLS handshake in under
  two seconds and then receiving no media, while the same build streamed the
  A001064 on the first attempt. Reverting that one line restored 3 of 3. The
  A000088 is a different SoC whose firmware has never been read, and it does not
  ignore the byte. Nothing needs the pin - the 80.2 s cliff is fixed in the SCTP
  receiver above.

- **The peer id's install-identity field is stable for the life of the process.**
  It was six fresh random digits on every open (329 distinct ids across 836 opens
  in 19 hours), so a client reconnecting every couple of minutes looked like
  hundreds of different clients and the camera's returning-client path could
  never match.

- **A session whose ICE transport disappears is reopened immediately** rather
  than after the media watchdog expires. Measured outage 61.2 s -> 31.5 s. With
  the acknowledgement fix above this path should now be rare.

### Changed

- The measurement knobs (`EXPT_CAP_FILE`, `EXPT_PEERID_FILE`) are off unless
  `AIDOT_EXPT_CAP_FILE` / `AIDOT_EXPT_PEERID_FILE` names a file. They previously
  read a hardcoded Home Assistant config path on the event loop for every
  session, which Home Assistant's blocking-call detector reports. With no env var
  set the library performs no file I/O for either.

## [1.0.0b33]

### Fixed

- **Media is demuxed by the ANSWER's payload numbering instead of a fixed
  table, which recovers every H265 session on an A001064** - the bridge split
  a BUNDLEd stream into ffmpeg's audio and video loopbacks from a fixed table
  (96/97/98 video, 0/8 audio), and that table is wrong for this fleet.
  Measured across 107 opens: 15 of them (14%) negotiated H265 on payload
  type 0, said so in the answer (`m=video ... 0` with
  `a=rtpmap:0 H265/90000`), and then sent full-size video packets on pt=0
  while audio ran normally on pt=8. The fixed table posted every one of those
  video packets to the AUDIO loopback, so no video was ever observed, the 75 s
  first-media wait ran out, and the serve launched into an empty stream and
  exited - 82 s, then a full reopen. The other 92 opens answered
  `m=video ... 96` and worked; the separation is perfect in both directions.

  Payload numbering is per-m-section by definition, so the answer already
  named the kind of every payload type. `answer_pt_kinds()` reads it (a type
  claimed by both an audio and a video section is dropped rather than guessed
  at), the bridge consults that map before falling back to the tuples and then
  to source-socket routing, and `rewrite_rtp_payload_type()` translates a
  camera-numbered video type into the serve SDP's numbering (0 -> 97) with the
  marker bit preserved. The translation is gated on plain-RTP models and on
  the bridge having decrypted the packet, since editing a byte of a packet
  ffmpeg will itself authenticate would break the SRTP auth tag.

  On hardware a pt=0 session now binds its serve at 11.6 s instead of 82 s and
  reports `video profile pt=97 codec=H265`; sessions answering pt=96 are
  unchanged.

- **A video packet arriving before the answer no longer latches as the
  session's first audio.** The bridge starts before the answer lands, so a
  video packet on an unexpected payload type could beat the map in. Left alone
  that narrowed the serve's audio line to a type no audio uses, and the mpegts
  mux then withholds PAT/PMT waiting for a stream that never produces - which
  costs the picture, not just the sound.

## [1.0.0b32]

### Fixed

- **SDES serve input-stall tolerance**: mains serves pass `-listen_timeout 30`
  on the SDP input, whose 10 s default turned a transient media stall into a
  full serve teardown and cold reopen. Battery cameras keep 10 s - their stops
  are real sleeps. `AIDOT_SERVE_INPUT_TIMEOUT_S` overrides both.

- **Mid-session LIVING nudge**: on more than 2.5 s of media silence the bridge
  re-sends the AVIO LIVING trigger (at most 3, 2 s apart) and re-arms the PLI
  timer on resume so an IDR follows immediately. Heartbeats alone provably do
  not revive a stalled session. `AIDOT_SDES_STALL_NUDGE=0` disables it.

## [1.0.0b31]

### Added

- **`media_path` in `SdesSession.media_stats()`: the receipt for which path a
  session's media actually took** - `direct` or `relay`, classified from the
  first packet's source address against the session's TURN servers. The
  connection preference is only a preference (the camera decides where to
  send from), and until now telling the two apart needed a wire capture.
  Flows into `scripts/live_validate.py` reports automatically.

- **`AIDOT_SDES_CONNECTION_MODE` / per-open `sdes_connection_mode`: one knob
  for the media path** - `auto` (default; every reachable candidate, LAN
  preferred by ICE priority, relay as last resort - the shipped behaviour,
  now stated and instrumented), `lan` (no relay; same lever as
  `AIDOT_SDES_SKIP_TURN_PREALLOC`, composed through the same resolver so the
  battery force-keep applies - a cloud-woken camera has no other path back),
  and `relay` (experimental).

  `relay` is documented as not steering this fleet, because that was
  measured rather than assumed: with only the relay candidate on offer, and
  then again with `c=`/`m=` moved to the relay allocation and a
  CreatePermission for our own WAN address pre-installed (gated to relay
  mode - indiscriminate installs caused TURN self-loop storms), an A001064
  and an A001513 both still dialed our host address directly. The firmware
  learns it from our own ICE probes and replies to wherever packets came
  from. Forcing the relay for real means suppressing every direct-path
  outbound, which is unbuilt. The candidate blocks and c=/m= endpoints now
  come from tested helpers either way, and every non-default mode leaves a
  status receipt.


## [1.0.0b30]

### Fixed

- **A credentials-file country other than US now reaches the password login.**
  The validator's token-sharing branch published credentials into the process
  environment for the shared login helper to re-read, and the country leg of
  that shim was dead: the helper's default was bound at module import, so the
  assignment made after import could never reach it. Credentials now travel
  as explicit parameters (`_make_client(session, username=..., password=...,
  country=...)`), which also stops the decrypted password from being exported
  to every spawned child process.

### Changed

- **Quality pass over the b28/b29 code, from a four-angle review.** REMB goes
  through a `_send_video_remb` helper like its NACK and TMMBR siblings - the
  inline copy was where the raw-socket relay bug hid - and all three share
  one protect-and-send tail. The RTCP cadence guards are cost-ordered so the
  default configuration pays at most one attribute read per packet on the
  bridge's packet loop, and the readiness math and sender lookups run at most
  once a second. One `_env_positive` parser replaces three copied env
  readers; the `b=AS` knob is read once per offer so its status receipt can
  never disagree with the SDP actually sent; `build_nack` uses the RTPFB
  constants defined beside it; a dead module constant and a vacuous rebuild
  guard are gone. Missing credentials raise `CloudAuthUnavailable` instead of
  exiting from library code (the go2rtc CLI still exits). No behaviour change
  on any streaming path is intended; this release exists so the refactor
  soaks ahead of rc1 rather than having its first field exposure there.

## [1.0.0b29]

### Fixed

- **Test fixtures and docs use documentation-range and placeholder addresses
  throughout.** The role-label scrub in 1.0.0b28 renumbered the private
  addresses and stopped one token short: log excerpts in one doc and one test
  fixture still carried the real WAN address those sessions egressed from, so
  the b28 sdist ships it in a single test file (the wheel never carried it,
  and the same fixture has been in every sdist for weeks). No code change;
  the self-peer-detection semantics the fixture exercises are unchanged under
  an RFC 5737 address. This release exists so the current artifact is clean.


## [1.0.0b28]

### Fixed

- **REMB was written straight to the socket, so it never arrived on a relayed
  session.**

  This is the NACK bug, still present in the REMB path. When a camera reaches
  us through our TURN relay, the address a packet arrived FROM is the relay,
  and raw SRTCP bytes written there are parsed as a malformed STUN message and
  dropped -- while `sendto` reports success, so the send looks fine and the log
  says it went out. `_send_video_nack` takes a relay-aware `send` callable for
  exactly this reason, as do the RR and the AVIO trigger; REMB was left behind.

  It also used a literal `0xAB12CD34` where `_CAM_RTCP_SENDER_SSRC` exists. The
  SRTP TX policy is keyed on that constant, so a drifting literal is a packet
  the camera drops.

  Worth recording beyond the code: "REMB was measured to do nothing" is one of
  the reasons REMB ships off, and on a relayed session that measurement could
  not have been valid. The conclusion is not being revisited -- the measurement
  that produced it was on a direct session -- but the caveat belongs on it.

  Exercised on the relayed A001513 with `AIDOT_REMB_TARGET_BPS=500000`: the
  session passes, the receipt fires, and on the wire 41 RTCP PT=206 go to the
  camera's TURN allocation alongside 158 PT=205 NACKs. What that does not prove
  is the wrapping branch -- in that topology the camera's relay candidate is a
  real forwardable address, so `_br_cam_peer` is correctly None and the old
  code would have reached it too. The shape the fix exists for, where the
  camera arrives through OUR allocation, has not been observed here.

### Added

- **`AIDOT_SDES_TMMBR_BPS` / `AIDOT_SDES_TMMBR_AFTER_S`** -- ask the camera not
  to exceed a bitrate, via RTCP TMMBR (RFC 5104 s4.2.1). Off by default.

  Distinct from REMB, which this camera ignores: REMB reports an *estimate* of
  available bandwidth, TMMBR states a *bound*, and firmware can honour one
  without the other. The camera acts on RTCP feedback it never negotiated --
  our SDES offer advertises no `a=rtcp-fb` line at all, yet the NACKs we send
  recover 98.4% of losses -- so `ccm tmmbr` being absent from its answer is not
  a reason to assume it is ignored.

  `AIDOT_SDES_TMMBR_AFTER_S` holds the first TMMBR back by that many seconds of
  media, measured from the first video packet, so the bound can be measured
  *within* one session (window A before, window B after) rather than between
  sessions. That matters: between-session comparison produced two wrong answers
  on this camera in one day.

  **Measured 2026-08-23, and it does nothing.** Within-session on the A001064,
  the bound starting at +15 s of media so window A is uncapped and window B is
  not, both arms otherwise identical control arms that send no quality command:

      tmmbr    ratios 0.745, 0.752   mean 0.748
      control  ratios 0.737, 0.673   mean 0.705

  The TMMBR arm is marginally *higher* than the control, against a
  pre-registered acceptance of 0.65. Receipts confirm two TMMBRs went out and
  both arms negotiated the same codec where it mattered. Shipped off, like
  REMB, and for the same reason.

- **`AIDOT_SDES_OFFER_BANDWIDTH_KBPS`** -- add a `b=AS:<kbps>` receive-bandwidth
  ceiling (RFC 4566 s5.8) to the offer's video section. Off by default, and
  **measured to do nothing** over ten sessions on an A001064. Kept, off,
  following `AIDOT_REMB_TARGET_BPS`, which ships off for the same reason.

  Kept mostly for the trap it exposed. Run as a strict ABAB campaign it looked
  like a decisive 2.1x reduction (1631 vs 768 kbps). Re-run AABB it collapsed,
  and sorting all ten sessions by the payload type they negotiated explained
  every number without reference to the knob: H264 1597-1685 kbps, H265
  766-774, no overlap. The camera answered H.265 on three of ten opens on its
  own, and both landed in the control arm. **Never alternate arms strictly, and
  record the negotiated payload type before comparing rates.**

### Changed

- **`AIDOT_SDES_VIDEO_PT_ORDER` is now tested on hardware, and it does not
  select the codec.** It had shipped documented as "experimental and untested".

  The motive was real and is worth knowing: on an A001064 an H265 session costs
  about half an H264 one (766-774 against 1597-1685 kbps, ten sessions, no
  overlap), which is the same 2:1 the vendor app gets from its SD control and
  which no bitrate control we have found can produce. But eight sessions in
  blocks of two, half with `97,96` and half without and with receipts
  confirming the reordered list reached the SDP, returned H265 in 2 of 4 either
  way. Narrowing the offer to 97 was already known to return no video at all.
  The camera picks, at roughly a coin flip, and RFC 3264 preference order does
  not move it.

- **`scripts/live_validate.py` can share one login via `AIDOT_TOKEN_FILE`.**

  The AiDot cloud keeps a single live token per account, and a second login
  invalidates the first. A campaign that held a client open to read a cloud
  property between sessions lost its own session the moment the first child
  logged in -- `401 /v17/houses`, then `400 /v17/users/refreshToken`, the
  refresh token rotated out with it and no recovery. Three of its four arms
  were lost.

  The write-back token cache already existed for the go2rtc CLI; it moves to
  `aidot_cameras/cloud_auth.py` and the validator goes through the same door,
  rather than a second copy of an atomic 0600 token write. With
  `AIDOT_TOKEN_FILE` unset the validator logs in exactly as before, which is
  what the release gate does.

## [1.0.0b27]

### Changed

- **AVIO control commands now carry the session dSeq, matching the app.**

  The app's control header (`KVSWebRTCChannel`, decompiled) is 28 bytes
  little-endian and ours agreed on every field but one: at offset 0 the app
  writes a per-client counter that starts at 100 and increments on every
  control command, and we wrote `random.randint(0, 0x7FFFFFFF)`. We already
  kept that counter -- `_next_dseq`, commented "app parity" -- and used it for
  `livePlayReq` only. The app routes 16 of its 17 control commands through the
  dSeq-attaching sender and only the heartbeat (0x1424) without one.

  **This is parity, not a fix, and it is explicitly not the reason
  SETSTREAMCTRL is ignored.** `button.*_ptz_*` is AVIO 0x1001 sent through the
  identical frame builder with the same random dSeq, and it is class A on
  physical evidence -- the camera pans. A camera that pans on a random dSeq is
  not validating it. Shipping this as a cure for the quality control would have
  been hypothesis fourteen dressed as a conclusion.

  Verified on hardware after the change: the pan still works. Mean frame
  difference across a 5 s pan **35.2 and 36.0**, against no-command controls of
  11.6 and 4.0 on the same session.


## [1.0.0b26]

### Fixed

- **Retransmission requests can no longer pile load onto a link that is losing
  packets because of load.**

  Measured on the reference A001064, same camera and position, wire captures
  across one day:

  | offered | loss |
  |---|---|
  | 2.21 Mbps | 0.37% |
  | 2.59 Mbps | 0.70% |
  | 3.07 Mbps | 0.94% |
  | 3.90 Mbps | 7.25% |

  Loss rises monotonically with offered load, which rules out fixed signal
  strength -- nothing moved -- and makes the link bandwidth-limited somewhere
  above ~2 Mbps. A NACK therefore spends the exact resource it is trying to
  repair, which is why the 100 ms x 4 retry experiment collapsed recovery from
  99.2% to 73.6% rather than improving it.

  The remaining hole was burst behaviour: every number in a wide gap is
  eligible at once, so the tracker fired a full report on each of the next
  several packets -- measured, 12 sends across 31 consecutive packets, aimed at
  the moment the link was least able to carry them. Reports are now at least
  20 ms apart, which coalesces a burst into fewer, fuller requests without
  dropping a single sequence number. At the measured steady-state loss (about
  two per second) it never triggers, and 20 ms is invisible against a 45 ms
  median recovery and a 500 ms budget.

## [1.0.0b25]

### Fixed

- **A retransmission that arrives too late is now dropped instead of
  forwarded.** Asking for a lost packet only helps if the repeat beats
  ffmpeg's reorder window (`-max_delay 500000`): it is then put back in place
  and the frame is repaired. A repeat that arrives after it cannot be -- the
  damaged frame has already been emitted -- so forwarding it just inserts an
  out-of-order packet and the muxer clamps its output DTS.

  Observed in production once NACK was live: `RTP: dropping old packet
  received too late`, and on the wire repeats landing with their sequence
  number 4 to 115 behind the newest, each followed by a run of
  `Non-monotonic DTS`. Self-inflicted, and now suppressed at the source. The
  serve-exit log reports how many were dropped.

## [1.0.0b24]

### Fixed

- **The NACK now reaches a camera on a relayed session.** It was written
  straight to the address the media arrived from; when the camera reaches us
  through our TURN relay that address is the relay, and a raw write there is
  parsed as a malformed STUN message and dropped. Worse, the send "succeeded",
  so the log claimed a NACK had gone out on a path where nothing reached the
  camera. It now goes through the same relay-aware sender as the RR and the
  AVIO trigger.

- **A serve we stopped on purpose is no longer reported as a crash.** This is
  the "publisher dies every ~3 minutes" that three separate investigations
  chased on an A001513.

  The exit classifier quieted a locally-initiated teardown only when the exit
  code was NEGATIVE, on the premise that a stop "routinely ends in a signal
  death". That is not true for SIGTERM: ffmpeg installs its own handler, does
  not die by the signal, and calls `exit_program()`, which returns **255** when
  a signal was received. Python reports a negative code only when the child is
  killed BY a signal it did not handle -- so our SIGTERM-first teardown
  produced a positive 255 and fell through to WARNING every time.

  Everything that made it look like a crash follows from that: exit code
  exactly 255; no stderr at all, because ffmpeg's "Exiting normally, received
  signal 15." is INFO and the serve runs at `-loglevel warning`; and a ~3
  minute cadence, which is the idle-release window. An offline reproduction of
  the camera's real timestamp misbehaviour ran past four minutes without dying,
  because nothing was signalling it.

  255 with a teardown in flight is now the expected end of a stop. 255 with no
  teardown in flight still warns -- something outside us signalled the process,
  which is the distinction the function exists to make.

- **A camera that answers one codec and sends another no longer kills the
  serve at startup.** When video had not been observed before the serve
  launched, the SDP was narrowed to the payload type from the camera's
  *answer*. The reference A001064 answers 97 (H.265) and sends 96 (H.264) in
  every observed session, so this built an hevc-only SDP that no hevc ever
  filled: ffmpeg could not determine dimensions, could not write the RTSP
  header, and exited immediately. The pin (`AIDOT_SDES_VIDEO_PT`) was ON and
  was being ignored by that fallback. Precedence is now what was **observed**,
  then what was **pinned**, then what the camera **claimed** -- the answer is
  the weakest of the three because this model demonstrably does not honour its
  own. The failure was invisible until the exit reason stopped being flushed
  out of the stderr tail.

- **A serve that dies no longer hides why.** The exit logger kept the last 40
  stderr lines, and on a lossy camera all 40 are `Non-monotonic DTS`. Both
  camera families step their RTP timestamp backward every exactly 30.0 s
  (measured: A001064 by 0.05-0.35 s, A001513 by ~2.195 s) and `-c copy` emits
  one such line per frame until the input catches up, so the sentence that
  explains the exit was always flushed out. Three investigations of a camera
  that dies every ~3 minutes never saw it. A second, separate tail now keeps
  the last non-repetitive lines and is logged first.

### Changed

- The NACK switch is resolved once per session instead of per packet
  (`os.environ.get` was ~25% of the added per-packet cost at ~300 packets/s
  per camera), and the tracker skips its prune/report scan entirely when
  nothing is outstanding -- that scan is O(outstanding) and peaked exactly
  when the receive loop was already behind. A flip of `AIDOT_SDES_NACK` now
  takes effect on the next stream open rather than mid-stream.
- The RTCP sender SSRC is one named constant rather than four literals. It is
  load-bearing: the SRTP TX policy is keyed on it, so PLI, REMB, RR and NACK
  must agree or the camera drops the packet.
- The serve-exit log reports how many NACKs the session sent, and for how many
  packets -- counters that were previously accumulated and never read.
- The media-watchdog restart says when idle-release is off for that camera, and
  therefore that it will repeat indefinitely. Measured on the reference A001064
  with a zero idle window: a fresh session every ~2 minutes, round the clock,
  with no viewer. That is the configured behaviour, not a fault, but eleven
  restarts an hour reads as one.


## [1.0.0b23]

### Added

- **RTCP Generic NACK on the SDES bridge** -- the camera is now asked to resend
  video RTP packets that never arrived. On by default; set `AIDOT_SDES_NACK=0`
  to turn it off.

  Measured on an A001064: ~0.7% of its video packets are lost on the air, 37 of
  56 losses landing INSIDE a frame (identical RTP timestamp either side of the
  sequence gap). Nothing recovered them -- the bridge sent PLI, REMB and RR but
  never a NACK -- so ffmpeg reassembled a truncated H.264 slice and forwarded
  it. Its keyframes are ~155 packets each, which makes roughly two thirds of
  them arrive damaged. A browser's WebRTC decoder conceals that; Media Source
  Extensions treats a damaged keyframe as fatal and stops the pipeline with
  `PIPELINE_ERROR_DECODE`, which is the whole reason that camera played over
  WebRTC and not over MSE.

  The camera negotiates `nack` for both media in its own answer, so nothing new
  has to be offered. Unlike the REMB bitrate cap this defaults ON, because a
  NACK cannot degrade a camera that ignores it -- unsupported feedback is
  dropped, and a camera on a clean link generates no requests at all (a second
  camera on the same bridge measured 0.05% loss with zero mid-frame losses and
  sends none).

  Requests are capped: at most 17 sequence numbers per report, at most 3
  attempts each 150 ms apart, and abandoned once a packet is 200 behind the
  newest -- a retransmission that arrives after the decoder has moved on spends
  bandwidth on a link that is already congested and fixes nothing. A sequence
  jump larger than 250 is treated as a republished stream, not a loss, so a
  restart does not trigger a NACK storm.

  Measured on the reference install, same camera, before and after:

  | | NACK off | NACK on |
  |---|---|---|
  | losses recovered by a retransmission | 0 of 357 (and 0 of 204 in a later paired control) | 1077 of 1094 (98.4%) |

  Packet recovery is the measurement to trust here: it is direct, it was taken
  in both arms of a paired control on the same camera, and it does not depend
  on judging a player. Browser playback also improved -- runs that failed every
  attempt before the change played through afterwards -- but that camera's link
  and its publisher are unstable enough hour to hour that no honest pass-rate
  figure can be quoted for it.

  The camera retransmits on the original SSRC and payload type -- no RTX
  stream is negotiated on this path -- so ffmpeg's reorder queue absorbs the
  repeat with no change to the SDP. Recovery took 45 ms at the median and
  162 ms at p90.

  The 150 ms retry interval is measured, not chosen. Retrying every 100 ms
  with four attempts was tried on the same camera at comparable loss and made
  things markedly WORSE -- 73.6% of losses recovered against 99.2% -- because
  an interval under the p90 re-asks for packets whose repeat is still in
  flight, and the duplicate costs an uplink that is already saturated.

  It is not a complete cure on a link this poor: the recovery delay has a tail
  past ffmpeg's 500 ms `-max_delay`, and a retransmission that arrives after
  that is discarded with the frame already emitted.

## [1.0.0b22]

### Added

- **`sprop_is_unstable(device_id)`** -- public, for consumers that register a
  camera with a stream server.

  A server such as go2rtc builds its decoder configuration (the fMP4 `avcC`
  box) when a track is first published and reuses it for the life of the stream
  definition. A camera that changes its H.264 SPS between sessions is therefore
  published against parameter sets captured in an EARLIER session, and a player
  using Media Source Extensions -- which configures its decoder from that box
  once -- then fails to decode every inter-frame and updates the picture only on
  keyframes. Measured on an A001064, which changes its SPS because the declared
  frame rate is part of it and the camera lowers frame rate in night mode:

      avcC   SPS: 674d001fe900a00b742000007d20000daf8080   (earlier session)
      stream SPS: 674d001fe900a00b742000007d200004e34080   (this session)

  On a freshly created stream definition for the same camera the two match, and
  playback is correct.

  The library already tracked which cameras do this, to decide whether
  injecting cached `sprop-parameter-sets` is safe; this exposes that same
  knowledge so a consumer can drop and recreate the stream definition before
  publishing. It must be done before the publisher connects: removing a
  definition a publisher is attached to leaves it with nowhere to publish.

## [1.0.0b21]

### Fixed

- **Audio now reaches browsers on SDES cameras.** A camera published over the
  RTSP push carries G.711 (`PCMA/8000`), and the push passed it through
  untouched. G.711 is fine for WebRTC, which carries it natively -- but fMP4 /
  Media Source Extensions has no mapping for it, so any browser on the MSE path
  negotiated video only and played a silent stream. Measured on a live fleet:
  the producer advertised `audio, recvonly, PCMA/8000`, go2rtc created a
  `pcm_alaw` sender, and the MSE handshake came back `avc1.*` with no audio
  codec at all.

  The push now encodes AAC, so one publish serves both consumers. Video is
  untouched (`-c:v copy`) and is never gated on audio.

  Two behaviours are deliberately preserved:

  - A camera whose audio payload type was never observed still publishes video
    only. Announcing an audio line the RTSP server cannot accept fails the whole
    publish with `400 Bad Request`, and a silent picture beats no picture.
  - With serve audio disabled, the publish is byte-for-byte the previous
    `-c copy` passthrough.

  Battery cameras send audio sparsely, and an AAC encoder with no input samples
  emits no frames. The push therefore reuses the silence base the HTTP-listen
  serve already used for this: a continuous `anullsrc` under
  `amix(normalize=0)`, which feeds the encoder from the first moment and is a
  no-op wherever real audio is present.

## [1.0.0b20]

### Fixed

- **Home Assistant no longer restarts a stream every minute or so.** HA logged
  "Timestamp discontinuity detected: last dts = N, dts = -M" and tore the stream
  down, roughly 0.91 times a minute per camera. Root-caused by capturing both
  sides of the serve boundary:

  | | video PES | with no PTS/DTS |
  |---|---:|---:|
  | this library's mux | 64,981 | **0** |
  | the `-c copy` serve ffmpeg | 12,729 | **8** |

  The timestamps are correct when the mux hands the MPEG-TS to ffmpeg and
  missing when ffmpeg emits it. go2rtc renders a timestampless PES as RTP
  timestamp 0, and HA's rtpdec then computes `pts = 0 - base_timestamp` - the
  constant negative DTS. Verified to the tick: the base timestamp read
  independently off the capture was 756,180, and the logged backward steps were
  exactly `dts = -756180`.

  The hop earned nothing - it re-packetized MPEG-TS this library already writes
  in the form go2rtc wants - so it is gone. The mux now serves the consumer
  directly.

  Measured on four cameras for about 20 minutes each, roughly 64,500 packets:
  **0 negative timestamps and 0 discontinuity errors**, with audio unchanged at
  AAC/48 kHz and frame rate nominal. Set `AIDOT_DTLS_DIRECT_SERVE=0` to restore
  the ffmpeg hop; the library also falls back to it automatically if the serve
  port cannot be bound.

  Not fixed by rewriting timestamps, and deliberately so: `-fflags +genpts` made
  it about ten times worse and `-avoid_negative_ts make_zero` about nine times
  worse plus an unstable stream. The bytes were always right; the hop dropped
  them.


## [1.0.0b18]

### Fixed

- **Re-sent frames are no longer served a second time.** The camera re-sends
  runs of frames it has already sent - 489 of a captured 1200, 40.75%, matching
  the 41.1% and 45.7% measured live on two cameras. Those repeats reached the
  muxer, where the monotonic-DTS clamp gave each one `prev + 1`, so up to 41
  already-served frames landed in the container a single tick apart. A viewer
  got that as a burst, about twice a second.

  The camera is not at fault and neither is the unwrap correction: measured at
  the raw tap across three cameras, its timestamps are strictly increasing,
  spaced for 15 fps, with no duplicates and no backward steps, and each mux
  queue has exactly one source. The repeats only become visible after
  `_correct_ts` undoes aiortc's bogus 2**32 unwraps and recovers the camera's
  real timeline - which genuinely returns to an earlier point.

  Frames whose presentation time has already been served are now dropped rather
  than muxed a tick apart. This does not change the media rate (1.104x over the
  fixture either way, since a repeat carries no new presentation time); it
  removes the burst, and about 41% of the frames muxed and served.

- **A served DTLS camera no longer abandons an open at the instant it last asks
  again.** The per-attempt open timeout was 30 s, and the offer-resend that
  exists for exactly this case (`webrtcReq` re-published when the camera has
  not answered) fires at 15 s and again at 30 s - so the second resend went out
  as the attempt died, and any answer to it landed with nobody waiting.

  Measured on a live seven-camera fleet over 0.93 h, 122 serve-loop opens: 40
  answered inside 30 s, 65 never answered at all, and **14 answered LATE, from
  30.7 s to 99.5 s, every one of them `code=200`** - the camera had accepted the
  offer and stood a session up; only the timeout had expired. The default is now
  75 s (`AIDOT_DTLS_SERVE_OPEN_TIMEOUT_S`), which covers 11 of those 14.

  Scope worth knowing: on a healthy fleet this changes nothing. 56 opens against
  idle cameras answered with a median of 0.42 s and a maximum of 1.48 s - not
  one came within 20 s of even the old timeout. The late answers appear only
  when the fleet is already degraded, where the median is 11.73 s. So this is a
  mitigation for the bad state, not a general speed-up, and it does not by
  itself explain or fix that state.

- **The ICE wait no longer inherits the open timeout.** An open is two
  SEQUENTIAL waits - signalling, then ICE - and both read the same value, so
  raising the open timeout also doubled the worst case, all of it holding the
  global open gate (`AIDOT_MAX_CONCURRENT_OPENS`, default 2). Nothing measured
  asked for a longer ICE wait, and a long one is actively wrong: it runs past
  the roughly 30 s deadline Home Assistant's stream worker allows. ICE now takes
  its own budget (`AIDOT_DTLS_SERVE_ICE_WAIT_S`, default 30), clamped to the
  open timeout so lowering that still fails faster. Callers that pass nothing
  are unchanged.

## [1.0.0b17]

### Fixed

- **A served stream no longer runs ahead of wall clock.** A viewer received
  about 1.8 seconds of media per second, so their buffer grew for as long as
  they watched and the picture slid steadily into the past - the live view
  showing footage from minutes earlier, stalling and jumping to catch up.
  Measured end to end on two A000088 units: **1.821x before, 1.008x and 0.998x
  after**.

  Two defects, and neither is the camera. Its clock is honest - 1.004x and
  1.000x of the declared 90000 measured on the wire, 15.1 fps stamped 6030
  ticks apart.

  First, aiortc reads ANY backward timestamp step as the 32-bit RTP counter
  wrapping, and unwraps it by adding 2**32. A camera whose pictures arrive out
  of presentation order therefore produces a phantom jump of about 47,721
  seconds, and the error accumulates for the life of the session: 1200 frames
  measured on the live tap carried 22 such artifacts and spanned 22 x 2**32
  more ticks than the content they described. A running offset undoes them.

  Second, those artifacts had been masking real backward steps. The camera's
  RTP timestamp carries PRESENTATION time and its pictures do not arrive in
  presentation order - excursions reach 138060 ticks. The serve mux wrote
  `pkt.pts = pkt.dts`, so a backward step became a backward DTS, which an
  mpegts muxer rejects outright. DTS is now emitted in decode order, strictly
  increasing, with presentation trailing it by `AIDOT_REORDER_SLACK_TICKS`
  (180000, two seconds).

  The two halves must ship together: correcting the unwrap alone exposes the
  backward steps and the mux stops producing anything at all.

- **The video-presence watchdog no longer tears down a session that is
  streaming.** It read a canary reference captured when the tap was installed;
  when the session delivered on a different receiver that dict stayed at zero
  frames while another filled, and a healthy camera was re-opened every 35
  seconds. The check now resolves whichever video canary is actually being fed.

## [1.0.0b16]

### Fixed

- **A DTLS session that receives no video is no longer treated as healthy.**
  The serve loop's only liveness test was the peer-connection state, which a
  session carrying audio and no video passes indefinitely. Measured 2026-08-17
  on an A000088: 62823 audio packets, zero video, held for hours while Home
  Assistant logged "Stream has no video" on a 10/20/30/40 s retry ladder that
  never ended and nothing re-opened the camera. A connected session that has
  not produced a single video frame within `AIDOT_DTLS_VIDEO_GRACE_S` (30 s,
  `0` disables) is now torn down and re-opened.

  Noticing is only half of it. A video-less session is otherwise a *clean*
  open, so a loop that simply re-opened would clear its own backoff each time
  and wake the camera every 15 s for as long as the camera kept answering that
  way - which the camera measured here does on every open. Consecutive
  video-less sessions are counted, the backoff escalates as it would for a
  failed open, and after `AIDOT_DTLS_FUTILE_VIDEO_LIMIT` (5, `0` to keep
  retrying) the loop stops re-opening and says so. This mirrors the futile
  keepalive abandon the SDES path has carried since 0.17.1.

  **Scope, stated because the name invites the wider reading:** this catches a
  session that never delivered video, not one that delivered video and then
  went dark. The check is one-shot - once any frame has arrived the session is
  healthy as far as it is concerned - because mid-session loss is a different
  failure with a different remedy, and a check that claimed both would have to
  guess which it was looking at.

- The `serve h264 canary` log line names its camera. It counts frames at the
  tap, upstream of every queue, pipe and muxer, which makes it the measurement
  an investigation reaches for - and on a multi-camera host it could not say
  which camera it described.

## [1.0.0b15]

### Changed

- Documentation only. The README drops `AIDOT_PLAYBACK_TLS_VERIFY`, which is
  read solely by the deprecated cloud-playback path the cloud does not serve -
  documenting a security knob for code that cannot run invites someone to set
  it and believe they hardened something. It remains described in
  `DEFERRED_FEATURES.md`. `AIDOT_LIVESTREAM_PARAM` stays documented as an
  explicit no-op, because that tombstone is what stops the same mistake.

- Control coverage is now recorded per property per model in
  `docs/1.0.0-READINESS.md`: 11 of 11 confirmed by read-back on the A001064 and
  A001513, alongside the A000088 that was already complete.


## [1.0.0b14]

### Fixed

- Documentation only: **PTZ works.** Two earlier entries described it as inert
  on the reference A001064. Both were instrument failures - the camera-proxy
  still is cached (byte-identical across presses) and short repeated go2rtc
  pulls return near-identical keyframes. Measured properly, from within one
  session recording and against a no-command control: mean frame difference
  25.2 at speed 4 and 38.6 at speed 200 across a 5 s pan, versus 2.62 for the
  control. The camera advertises `ptzDirection [6,3]`, pan only, and the
  integration's button gate already honours that.


### Fixed

- `async_get_camera_attributes` returns attributes on **every** model. A
  battery camera answers the presence announce and its push is returned as-is;
  mains cameras answer with nothing at all, and rather than report failure for
  a reason that has nothing to do with the caller, it now falls back to the
  device's own `properties` - the same source that populates every entity in
  the reference integration. Measured: an A000088 goes from 0 attributes to 99
  and an A001064 from 0 to 87, while the A001513 keeps returning its live push.
  The two sources differ in shape - a push carries only what changed - so the
  docstring says to treat the result as what the camera reports rather than a
  fixed schema.

- The same method now uses the status-bearing MQTT call rather than the wrapper
  that drops it, and warns when there is no session. "The broker refused our
  connect" and "the camera stayed quiet" previously arrived as the same empty
  list, which is the ambiguity that let a rejected client id survive three
  investigations.


## [1.0.0b13]

### Fixed

- **`async_get_camera_attributes` works now.** It appended `-cmd` to the
  registered `mqttClientId`, and the broker binds the credential to that exact
  string: the connect was refused outright with CONNACK rc=4, so there was no
  session, no subscription and nothing to receive. It never worked, on any
  camera, since it was written.

  It now uses the exact id and prefers the shared persistent connection
  unconditionally - the same identity, with no second connect, which avoids
  both the refusal and evicting whoever holds the id. The one-off fallback
  declines outright while a stream is active rather than displacing it.

  Verified on hardware: an A001513 battery camera returns its pushed
  attributes where it previously returned `None`. Mains cameras answer the
  presence announce with nothing at all - which matches what the call is for,
  since the wake-then-read sequence exists to make a sleeping battery camera
  report battery, SD-card and occupancy. The deprecation added earlier today is
  withdrawn; a method that works should not carry a warning saying it cannot.

  Three earlier investigations blamed the camera for this, because the helper
  in use returns messages and drops the transport status behind a warning that
  every probe had suppressed.

- `async_open_cloud_playback` is resolved and is not fixable here: the cloud
  does not serve `getPlaybackServerInfoReq` on this account. Proven by pairing
  it in one session with a request that *is* answered - the battery wake
  handshake - on the same connection, subscription and client id: the wake
  replied with seven messages, the playback request with none in 40 s. Eleven
  messages arrived on that subscription in total, so the transport was never
  the problem. Also ruled out by measurement: contention for the client id, and
  all four `srcAddr` forms including the terminalIndex session form.

  The positive control is the lesson: "nothing came back" is not a result until
  something else on the same channel comes back.


### Fixed

- **A cancelled open orphaned its MQTT session thread for an hour.** The
  non-persistent signalling transport runs a 3600 s session in an executor and
  is stopped only by the `outgoing_q` sentinel. Nothing pushes that sentinel on
  cancellation, and nothing held a reference to the worker either - so it could
  not be reaped later. The persistent branch has registered with
  `_reap_stream_drain` for exactly this reason since it was written; the other
  branch never did.

  Executor workers are finite. Enough orphans and every `run_in_executor` in
  the process blocks, which a caller experiences as an open that never returns -
  the same symptom as the uncancellable drain fixed in 1.0.0b12, and plausibly
  the mechanism behind it. Found by asking whether that fix had siblings.


## [1.0.0b12]

### Fixed

- **An open could hang with no success, no error, and no response to
  cancellation.** The stream-signalling drain waited on `queue.get()` with no
  timeout inside `run_in_executor`. Cancelling the await cancels only the wait,
  never the worker thread, so the thread stayed blocked for the life of the
  process - and an `asyncio.wait_for` around the enclosing open then blocked
  forever, waiting on a cancellation that could never complete.

  Measured on an A001064: a second consecutive open returned nothing and did not
  respond to a 130 s hard cap wrapped around it. To a user that is a camera that
  never loads and never says why; to a caller it is worse than a failure,
  because the usual defence - wrap it in a timeout - does not work either.

  The wait is now bounded, so the task is cancellable. The stop sentinel still
  returns immediately, so the normal teardown path is unchanged. The regression
  test does not merely fail without the fix - it hangs, which is the point.


### Fixed

- The `async_get_camera_attributes` deprecation said the camera never pushes the
  notification it waits for. That was wrong, and the experiment that settles it
  has now been run: subscribing to those exact topics while a WebRTC open
  proceeded in the same window received **zero** messages, while the stream
  itself opened - so signalling demonstrably traversed the same topic prefix.
  The fault is in this subscribe path, not the camera. `_mqtt_session` is the
  suspect, `async_open_cloud_playback` fails at its own `_mqtt_session` step,
  and one client-side bug may explain both. The leading untested hypothesis is
  the `-cmd` suffix this path appends to the registered `mqttClientId` where
  the working streaming path uses it unmodified. The probe it rested on logged zero inbound messages, but its own
  control - a self-publish meant to prove the session receives anything - also
  came back empty, on a topic the broker would likely refuse, so it measured
  nothing in either direction. The symptom is unchanged and reproducible: the
  call returns None on two model families from two hosts. The streaming path
  uses the same smarthome MQTT credentials and works, so credentials are not
  the difference.


## [1.0.0b11]

### Deprecated

- `async_get_camera_attributes` is deprecated and **does not work**. It waits
  for a `setDevAttrNotif` the camera never pushes: measured 2026-08-14 as None
  for an online A000088 and an online A001064, from two different hosts. The
  obvious confound - a broker evicting us for reusing the account's
  `mqttClientId` while Home Assistant holds it - was excluded by repeating the
  call with a unique client id, which changed nothing. Nothing calls it; camera
  state comes from `async_get_all_device()`'s per-device `properties`, which is
  what populates every entity in the reference integration. Removal in 1.0.0.

### Changed

- `async_set_ir_light` documents that it **does not take on the A000088**.
  Confirmed by read-back over the local control channel on both A000088 units:
  the write is acked and the attribute keeps its previous value. The call is
  kept because the attribute is real and another model may honour it, but a
  `True` return is not evidence the camera changed anything. The reference
  integration no longer offers an IR-light switch for the same reason.


## [1.0.0b10]

### Added

- DTLS cameras can RTSP-push. `rtsp://` is now a destination for the A000088
  serve loop, the same shape SDES has always had. It was never a protocol
  limitation - by the time media reaches that point the mux has already
  produced h264 + AAC whichever transport decrypted it, and the only thing
  missing was the destination. TCP interleave, because a UDP publish fragments
  a 720p keyframe and the first loss takes the GOP with it.
  Audio is transcoded to G.711 A-law rather than copied, and that is not a
  preference: the mux writes AAC into MPEG-TS as ADTS, and ffmpeg's RTSP muxer
  refuses AAC with no global headers at header-write - the publish never
  starts and video dies with it. Reproduced deterministically off a synthetic
  stream with the exact argv, which is also how the first cut of this feature
  was caught before it shipped. `-bsf:a aac_adtstoasc` does not help; the
  header is written before the filter produces extradata. G.711 is RTP-native,
  costs almost nothing at 8 kHz mono, and is what the SDES push has always
  carried, so both push paths now put the same thing on the wire.
  Confirmed end to end on an A000088: published into a live go2rtc, pulled back
  out as `h264 1280x720` plus `pcm_alaw` audio.

  Prefer `-` (stdout) for a go2rtc `exec:` source on a DTLS camera even so. The
  push has to transcode audio down to 8 kHz G.711, where the stdout producer
  carries the mux's 48 kHz AAC untouched. Use the push when something other
  than go2rtc owns the RTSP server.

### Deprecated

- `async_open_cloud_playback` is deprecated and **does not work**. Measured
  2026-08-14 against an A001064 with ten cloud clips available: step 1, the
  MQTT `getPlaybackServerInfoReq`, returns an empty response, so the call
  returns None before a session exists. Nothing in this library, its tests, its
  CI or the reference integration calls it, which is how it stayed broken while
  the README named it as *the* retrieval path for cloud recordings. Use
  `async_get_cloud_recordings` to list and `async_get_event_video_media` for a
  playable HLS URL - which is what the integration has been doing all along.
  Removal in 1.0.0.

### Fixed

- The README and `ROAD-TO-1.0.md` named `async_open_cloud_playback` as the way
  to retrieve cloud recordings. Both now name the pair that works.
- `async_open_live_stream` says what it is: the TUTK P2P path, unusable on
  every camera seen so far because no device returns a `p2pId` and the TUTK
  native libraries are not redistributable here. Live video goes through
  `async_open_webrtc_stream` on every supported model.


## [1.0.0b9]

### Fixed

- The DTLS stdout producer - `aidot-go2rtc <id> -`, the documented way to run
  an A000088 as a go2rtc `exec:` source - never actually ran. The keepalive
  router only sent `http` URLs to the serve loop, so `-` fell through to the
  JPEG keepalive loop: a healthy WebRTC session, a live data channel, and zero
  bytes on stdout, with no error anywhere. Measured on hardware: 0 bytes before,
  1.4 MB of MPEG-TS after. The unit tests passed throughout because they called
  the spawn helper directly and never asked who calls it; there is now a test
  for the routing itself. Stdout mode also no longer idle-releases - go2rtc owns
  the process lifetime there, and with no serve port to ask about viewers the
  fallback could put a live producer to sleep underneath it.

- `on_frame` is annotated `av.VideoFrame` instead of the library's own
  `VideoFrame` dataclass. The callback always received PyAV's frame; the wrong
  annotation made a type checker bless `frame.data` / `frame.timestamp`, which
  read empty at runtime and look exactly like a dead stream, and reject
  `frame.to_ndarray()`, which is what works.

### Added

- Local-only control for four camera settings that were readable over LAN but
  had no control: the timestamp overlay (`OSDEnable`), HDR (`HDRStatus`),
  floodlight automation (`autoLightEnable`) and voice prompts (`voiceEnable`).
  Every one was toggled on live hardware and read back, because on this firmware
  an ack does not mean the write took: of fourteen attributes probed, eight
  acked and kept their own value. `SdcardRecord_Enable` was in an earlier draft
  and was removed for exactly that reason.
- `aidot-go2rtc --list` now prints a paste-ready go2rtc `streams:` block under
  the device table, each camera already paired with the output argument its
  transport needs (`{output}` for SDES, `-` for DTLS) and named from the
  camera's own name. That pairing was the one thing users had to get right by
  reading prose, and getting it wrong produces a stream that never starts. The
  existing device table is byte-for-byte unchanged, but the block is appended
  unconditionally - a script parsing `--list` output to its end will now see it.
- A README section on getting an RTSP URL. The library does not run an RTSP
  server and the cameras have no RTSP or ONVIF endpoint, so the route users
  actually want - go2rtc as the parent process, publishing
  `rtsp://host:8554/<name>` - was documented only inside a CLI docstring.

### Deprecated

- `async_open_kvs_stream`, the pre-rename alias, now emits a
  `DeprecationWarning` and is scheduled for removal in 1.0.0. It was never in
  docs/API-STABILITY.md and nothing in this project, its tests or the reference
  integration calls it - but it has been importable, so it gets a release of
  warning rather than vanishing.

### Changed

- `async_open_webrtc_stream` has a real signature instead of `*args, **kwargs`.
  On a py.typed package the untyped wrapper made `help()`, IDE completion and
  downstream type checkers see a function accepting anything. The return type is
  now `WebRTCSession | SdesSession`, which is what it always returned; a
  downstream mypy run that assumed `WebRTCSession` may newly need a narrowing
  check. Underscore-prefixed internals stay reachable but unadvertised.
- The package root now exports `CameraStatusData`, `CameraDeviceInformation`,
  `WebRTCSession` and `SdesSession`, which docs/API-STABILITY.md already
  promised. `aidot_cameras.client.__all__` no longer exports three private
  underscore names that the same document declares are not public; they remain
  importable by name.
- docs/API-STABILITY.md now declares `camera.lan_control`, `camera.go2rtc` and
  `device_session_authenticated`, which the reference integration imports and
  which were therefore already commitments in practice.
- The vendored aiortc now ships upstream's BSD licence beside it, and
  `_vendor/aiortc/VENDOR.md` records the exact delta from 1.14.0 (three import
  rewrites, nothing behavioural) and how to re-vendor. `pyproject.toml`
  previously described it as byte-identical, which it was not.
- `aidot-go2rtc --help` now prints the full environment-variable reference the
  README says it does.
- README: a runnable quickstart, the `aidot` vs `aidot_cameras` import trap
  named, ffmpeg's PATH requirement stated, and links made absolute so they work
  as the PyPI long description.

## [1.0.0b8]

Pre-release.

### Fixed

- Answer sections are matched to the offer by content when the camera shifts its
  mids. This firmware sometimes answers with an extra `m=video` carrying
  `a=rtpmap:0 H265/90000`, pushing every later mid along by one; matching purely
  by `a=mid` then handed the video slot the H265 section, which aiortc cannot
  use. On a two-section offer that was a hard `setRemoteDescription` failure; on
  a three-section one every mid mismatched on kind and the open read as a camera
  declining media. Both intermittent, both previously hidden behind the retry.
- A shifted answer now gets a 15s ICE deadline instead of 45s, and raises
  `AidotCameraNotReady` so the caller's fast retry runs. Measured over 63 opens:
  every successful open completed ICE in 8.7-10.6s and every failure ran the
  full 45s. 45s is past the ~30s Home Assistant's stream worker allows.

### Added

- The wire format for playing a recording off a camera's SD card
  (`RECORD_PLAYCONTROL`). The request and reply decode are implemented; playback
  itself is not offered, because the camera acknowledges the command and then
  sends no media. See `docs/CAMERAS.md`.

## [1.0.0b7]

Pre-release.

### Added

- **`CameraStatusData.sd_card_present`** - whether there is an SD card in the
  slot, as a tri-state: `True`, `False`, or `None` for "nobody reported".

  A camera with an empty slot and a camera that could not be asked look
  identical to every listing call: both return nothing. The cloud has been
  carrying the answer all along in `SDcardExistFlag` / `SDcardBaseInfo` and
  nothing read it, so a caller could only report "the camera did not answer"
  for a camera whose only problem was an empty slot.

  **The third state is the point.** Across seven cameras measured 2026-08-12,
  one reported `SDcardExistFlag: true`, two reported `false`, and four carried
  neither key - including a model whose siblings report normally. A missing key
  therefore cannot mean "this model cannot say"; it means unknown. Collapsing
  that into `False` would tell someone with a working camera that their slot is
  empty, which is the same invented answer that `answered` exists to prevent one
  level down.

  Parsing is defensive because the wire is not consistent: `SDcardExistFlag`
  wins where present, `SDcardBaseInfo` is the fallback and arrives as a string
  holding a JSON array (a real list is accepted too), and a value that cannot be
  decoded yields `None`, never `False`. A partial attribute update leaves a
  known reading alone.

  `SDcardBaseInfo[1..4]` are deliberately not decoded, and `sd_card_status` is
  unchanged and kept separate - it reads inverted against this on one model with
  no corroboration on any other, so the two are not reconciled on a guess.

## [1.0.0b6]

Pre-release.

### Added

- **`has_live_session`** - is a stream session up right now, answered without
  sending anything.

  `start_keepalive` returns before the handshake it schedules has produced
  anything, so a caller that wants to ride the session it just asked for had no
  way to know when that session arrived. Probing with a real request is not a
  substitute: once the session is up, the probe IS the request, and a caller
  that meant to send one request has sent two.

  Best-effort in one direction: a torn-down session reads as live on a transport
  that does not publish `is_alive`, so a listing taken on the strength of it can
  still fail and callers must handle that. It is a cheap early-out, never the
  thing that keeps a dead channel from being reported as an empty card -
  `answered` does that, on every transport.

  The underlying check is not new; `async_get_sd_recordings` already made it.
  The two now share it, so a caller waiting for a session and the listing
  deciding it has one cannot come to different answers.

## [1.0.0b5]

Pre-release.

### Added

- **`async_get_sd_recordings(*, session=None, days=7, channel=0)`** - what a
  camera holds on its own SD card, read over an existing session. Stateless:
  it asks the session it is handed and never opens one, because listing costs
  a WebRTC handshake (15-21 s DTLS, 25-70 s SDES cold) and wakes the camera,
  where the cloud equivalent is one ~200 ms request. Deciding when that is
  worth spending belongs to the caller.

  It reports three distinct outcomes rather than two, and the distinction is
  the point: `None` means there was no session to ask through, `answered=False`
  means the requests went out and the camera said nothing, and `answered=True`
  with an empty `records` means the camera replied and the card holds nothing
  in that window. A caller that collapses any two of these shows the same empty
  list for opposite reasons. `complete` is False when the reply's end flag
  never arrived or a reply could not be decoded - in both cases there may be
  more than is shown.

- **The recording-list request builders now ship in the package** -
  `stimeday`, `haslistevent_payload` and `listevent_payload` in
  `aidot_cameras.camera.sd_events`, alongside the decoder that was already
  there. They previously existed only in `scripts/`, which the package cannot
  import, so nothing in the library could ask a camera this question at all.

  The default event selector is `0` (`SD_EVENT_ANY`), not the vendor app's
  `0x12` (`SD_EVENT_APP`). Measured 2026-08-11 on an A000088 with a card: the
  same session and window answered an empty page for `0x12` and four real
  records for `0`.

### Fixed

- **An occupancy map asked for as records no longer returns invented
  recordings.** `HASLISTEVENT` answers with a per-hour occupancy map, one byte
  per hour, while `LISTEVENT` answers with 12-byte records - and a real
  168-byte map is exactly fourteen 12-byte records, so the record decode
  succeeded on it and produced fourteen recordings dated `0000-00-00`.
  `decode_list_event_response(payload, command=HASLISTEVENT_RESP_CMD)` now
  returns `None`, and the new `decode_hour_map` reads the map as what it is.
  Callers that pass no `command` are unaffected.

## [1.0.0b4]

Pre-release.

### Added

- **`async_count_cloud_recordings(start_ts, end_ts)`** - a window's event count
  in one request. The listing endpoint reports the window's true `total`
  alongside whatever page it serves, and that total is correct even on a
  one-item page. Counting by paging instead costs one request per ten events:
  a day holding 1517 events is 152 requests, and a seven-day view that counts
  by paging fires hundreds every time it is opened. Returns `None` when the
  call fails, which a caller must not read as zero.

- **`async_get_cloud_plan()`** - the camera's cloud recording subscription
  (`packageName`, `subscribeStatus`, `startTime`/`endTime` in epoch
  milliseconds, `videoLength`). It answers the question an empty event list
  cannot: whether there are no events, or no longer a plan under which events
  would be kept. Returns `None` on any failure rather than an empty dict,
  because callers test it for truthiness.

- **`scripts/browse_check.py`** - checks all of the above against real cameras
  and states a per-camera verdict, so a failed call cannot be read as a passing
  one.

### Documented

- **The cloud caps a listing page at 10 items whatever `page_size` asks for.**
  Measured across seven cameras: three holding 53, 48 and 36 events in a day
  each returned exactly 10 for a 30-item request, and paging in tens recovered
  every one. The vendor's own client hard-overwrites the field to 10 (5 for a
  multi-device request), so it is the server's rule rather than a quirk of one
  account. A caller that asks for 30 gets 10 with no indication it was
  truncated. Page; do not raise `page_size`.

- **An empty cloud event listing is a question about the account before it is
  anything else.** Both listing methods had reported zero events for every
  camera on every fleet run. On the owner account, on the same fleet, ninety
  minutes after a run that reported zero: the count method returns the full
  count it asks for on six of seven cameras, and the range query returns a full
  first page against server totals of 121-1517 over thirty days. The runs use a
  shared-home member, and report no cloud thumbnail either.

- **Cloud playback is HLS in practice.** `async_get_event_video_media`
  documents a preference for MP4 over M3U8; three cameras across three model
  families each returned exactly one entry, type 2. Anything built on it should
  be designed for HLS.

## [1.0.0b3]

Pre-release.

### Fixed

- **A camera behind the same NAT as the host could never start streaming.** ICE
  identifies a candidate by its transport address; this package's self-check
  compared the address alone. A camera in the same house reaches the cloud TURN
  server from the same public IP the host does, on a different port, so that
  check answered "that is us" about the camera.

  The consequence was worse than a missing candidate. The branch that answers a
  relay-carried STUN Binding Request - by wrapping the response in a TURN Send
  Indication back to the camera - is guarded by the same check, so the camera's
  connectivity check was never answered at all. With no response the check never
  completes, the AVIO LIVING trigger that gates media is never armed, and the
  camera sends nothing. Sessions sat for 75 seconds and delivered no video.

  The check now compares `ip:port` against the ports our own server-reflexive
  candidates advertise, which are the only ports on that address belonging to
  this host. It is exactly as strong for what it was written for - nominating our
  own address would have the host answer its own connectivity check - and it no
  longer catches the camera. A caller that cannot supply a port keeps the old,
  conservative answer.

  Confirmed on hardware rather than by absence of failure: the fleet runs after
  this change learn peer-reflexive candidates on the host's own public IP at
  ports that are not the host's - the exact address class the old check refused -
  where every earlier run learned none of them. The failure mode this addresses
  accounted for five of the seven recorded stalls and has not recurred since.

  One rarer stall shape remains and is untouched by this: a session where no
  connectivity check arrives at all, so there is nothing to learn or nominate.
  That is a signaling question rather than an ICE one and is tracked in
  `docs/ROAD-TO-1.0.md`.

### Changed

- The SDES live-view session is opened talk-capable, so two-way audio reuses it
  instead of opening a second camera session alongside it. A camera holds a
  viewer slot for about 120 seconds after a session ends, so the second session
  was not free. The offer change - audio `sendrecv` plus an `a=ssrc` - has run on
  every camera of the reference fleet across several validation runs with no
  streaming regression.

## [1.0.0b2]

Pre-release. `1.0.0b1` was tagged but never published to PyPI; this supersedes
it and is the first 1.0.0 pre-release to ship.

### Fixed

- **Two-way audio reported success for a speaker that never opened.** On the
  SDES path `async_start_talk` returned True whenever the acknowledgement wait
  expired, because the shared ack reader treats an absent or unfamiliar ack as
  acceptance. That generosity exists to interpret the camera's ANSWER - no
  genuine refusal has ever been identified, and guessing at one would break
  working cameras - and it has nothing to say about the command never being sent
  at all. The speaker flag is set on exactly one line, immediately after the
  bridge thread dispatches SPEAKERSTART, so its absence after the wait means our
  own bridge never sent it, which is what happens once ffmpeg has exited: a
  stall, a camera drop, the abandon ceiling. Both the ack and the flag are now
  required.

  `talk_supported` had the same shape of error and is fixed with it: it answered
  from the talk-state dictionary, which outlives ffmpeg, while the bridge thread
  and the pump's socket do not. It now requires the session to still be running.

  Stated precisely, because the first draft of this entry claimed more than was
  checked: that second fix closes a path nothing currently reaches. `async_speak`
  reuses `_stream_session` only when it is talk-capable, and none of the three
  loops that set it - keepalive, streaming, DTLS serve - open with `talk=True`,
  so on SDES it is never talk-capable and the reuse branch is never taken. The
  fix is correct and the class of error is real; what has actually been observed
  is the acknowledgement fail-open above.

  That leaves a measured consequence worth naming: because the live-view session
  is not talk-capable, every press-to-talk on an SDES camera opens a SECOND
  camera session while the first is still running. Nothing has measured what
  that costs in viewer slots.

  Measured on the fleet: three SDES cameras returned True and never pulled a
  single audio frame, and the run log contains no SPEAKERSTART line at all. The
  DTLS path shares the ack reader and its behaviour does not change.

### Added

- **`AIDOT_SDES_VIDEO_PT_ORDER` sets the video codec preference order in the
  SDES offer.** Opt-in, inert unless set, and it can reorder but never narrow.

  A correction first, because this file has said otherwise. The offer does not
  "express no preference": RFC 3264 section 5.1 makes the `m=video` payload-type
  list a preference list, most-preferred first, and ours has always read `96 97`
  - H264 first. What is true is that nothing ever chose that order. The line
  arrived verbatim when the SDES open path was split out of `client.py` and has
  never been varied.

  That reframes what is known rather than adding to it. On an A001064 the camera
  answers H264 most sessions and H265 occasionally for an identical request,
  which read against the offer is a camera that honours our stated first choice
  most of the time and disregards it some of the time. So expressing a
  preference is a weaker lever than pinning, not a stronger one, and this ships
  as an experiment rather than as a fix.

  It is worth having because the efficient profile - hevc 2560x1440 at about
  1.1 Mbps against h264 1280x720 at 2.5-4.0 Mbps - has only ever appeared when
  both codecs are on the wire. `AIDOT_SDES_VIDEO_PT=97` narrows the offer to
  H265 and returns no video at all, 3 of 3 rounds: narrowing removes the option
  rather than selecting it. Reordering is the only untried lever that leaves
  both codecs offered, so the camera can still fall back to H264.

  Set it to `97,96` and the offer prefers H265 while still advertising H264.
  Whatever is named leads and every advertised codec not named is appended, so
  no value can produce a narrowed or empty video m-line - a video m-line with no
  payload type is the one outcome worse than an unpinned choice. Unset, the
  offer is byte-identical to 1.0.0b1, which matters because this path is shared
  by every SDES camera and changes to shared paths have caused fleet-wide
  blackouts before.

  A status line reports the order whenever it differs from the shipped one, so a
  run can tell an effect from a coincidence. The first attempt at the pin looked
  like a confirmed result for two sessions before a missing receipt showed it had
  never reached the SDP at all.

  Untested on hardware. Whether the camera acts on m-line order is exactly the
  open question, and the default is deliberately left alone until a run answers
  it.

### Internal

- The release harness exercises snapshot, PTZ, two-way audio, thumbnails and
  cloud recordings against real hardware. Nothing had ever verified any of them;
  the gate only ever answered whether video arrives and decodes. Four outcomes
  are kept apart on purpose - unsupported, not run, passed, failed - because
  collapsing any two of them is the defect this project has now corrected
  repeatedly. `IsSupportPlayback` is the live example: it says where a camera's
  recordings live rather than whether it can record, so cloud playback is
  UNSUPPORTED on the models that store to SD, not broken.

- The probes that ride an open session now run while one is open. The recording
  window ended before the probes began, so all of them ran against a closed
  session - which is how a working two-way audio path came to be reported as
  three cameras failing. A closed session now reports NOT_RUN and names itself,
  rather than being scored against the camera.

- PTZ is scored on what the call returns. `async_ptz_move` does not raise when
  it cannot send - it logs, returns False and nothing leaves the host - and the
  probe caught only exceptions, so a run reported PTZ passing while its own log
  carried a refusal for every command. The harness also now registers the open
  session where the library's control paths look for it, which the loops Home
  Assistant goes through do and a bare stream open does not. Between them these
  mean the first real PTZ measurement on hardware is the one after this.

## [1.0.0b1]

The first pre-release of 1.0.0. **It does not assert that the 1.0.0 bar is met** -
see `docs/ROAD-TO-1.0.md`, which names what is still open. It asserts that this
is the shape 1.0.0 is intended to have.

### Fixed

- **A cloud response that can carry per-device credentials was logged whole.**
  `batchGetDeviceUserInfo` was printed in full, at WARNING on one of its two
  sites, so it reached every install's log rather than only debug ones. That
  response can carry `tutkAccount` and `tutkPassword`. It now logs the response's
  KEYS and a count, matching the adjacent branch, which had been doing it
  correctly all along.

- **A camera the cloud reports offline is no longer opened.** The integration
  guarded three doors against this and not the fourth - `stream_source`, which is
  the go2rtc lazy-pull path. A camera that has been off for weeks was still
  taking 45 seconds of the library's global open gate on every attempt, delaying
  every other camera's cold start. The check fails open, and sits where a wrongly
  stale flag can cost a cold open but can never take away a working live view.

- **The parameter-set cache no longer reports writes it did not make.** Two of
  the three outcomes in that path write nothing, and the announcement did not
  distinguish them - so a camera whose injection is permanently disabled logged a
  successful cache write on every session. It is the only observable that path
  has, and it sent an investigation looking for a cache that could not exist.

### Changed

- The secrets-in-logs guard now covers the whole package rather than one module,
  with device passwords, aesKeys, tokens and MQTT credentials added to what it
  refuses to see printed. It reports honestly on what it still cannot catch: a
  secret inside a container that is not itself named like a secret, subprocess
  output, and a rename into a local.

### Internal

- The `liveType=0` / TUTK path is **declared out of scope for 1.0.0**, with
  reasons, rather than left silent: no device can enter it, and everything past
  its guard is ctypes into libraries this package does not ship. The one
  reachable behaviour - the refusal - is now tested.
- The resolution acknowledgement read is covered end to end on DTLS over a real
  session and router. The bar had described this hole as "unit tests only on
  DTLS"; that was wrong, and the repo's own changelog and parity notes said so.
  The real gap was that nothing joined the setter to a session.

## [0.17.3b2]

Pre-release. Closes the audit backlog opened on 2026-08-07, and corrects two
things that were wrong about how this project measures itself.

### Fixed

- **A stream that could not be decrypted still reported itself healthy.** The
  SDES bridge stamped its media counters after forwarding every packet,
  including ones that failed SRTP decryption and that ffmpeg then discarded.
  Those counters are the only in-process evidence media flowed, so
  `is_stalled` never tripped, the keepalive stayed `_healthy`, and the abandon
  ceiling could never fire: a session showed black and claimed to be fine,
  indefinitely. Counting is now gated on the packet being plaintext by the time
  the consumer reads it - which depends on the camera, because on models where
  ffmpeg owns the decryption, forwarding ciphertext IS correct delivery.

- **A camera that changed its SRTP key mid-open was decrypted with the old key
  for the rest of the session, so it delivered nothing.** On the SDES path the
  bridge is the only decryptor - the ffmpeg SDP is plain RTP with no key in it -
  so the receive session's key decides whether there is any picture at all.

  That session was built once and never revisited. The guard around it was "have
  we been here before", and the first thing inside the guard answered yes, so
  every later packet skipped the block whether or not a session had actually
  been built. A build that failed - no SRTP support installed, or an unusable
  key - was therefore disabled for the life of the stream rather than retried.

  It also preferred the key parsed from the camera's *first* answer. Cameras
  that answer twice (the second answer being the real one) already trigger an
  ffmpeg restart with the new key, but the bridge kept the first key, so the
  restart could not help: the camera encrypted with one key and the only
  component able to decrypt held another.

  The session now records the key it was built from and is rebuilt when that key
  changes, nothing is stored unless construction succeeds, and the key it
  follows is the one the rest of the open negotiates. A key learned only from a
  late answer is now adopted the same way a prompt answer's key already was.

- **Two answers to one signaling request could both be lost.** The MQTT handler
  runs on an executor thread and tested a future's `done()` there while
  deferring the mutation to the loop, so the test and the set were not atomic -
  and the loop is documented as blocking for seconds inside a synchronous STUN
  select. Both now happen inside one callback. The harm was a missing log line
  and unprocessed second-answer ICE candidates, not lost video.

- **Cancelling a snapshot did not cancel it.** `async_snapshot` caught
  `CancelledError` in the same handler as `TimeoutError` and then spawned
  another ffmpeg for up to 15 s, returning normally. Cancellation now
  propagates.

- **SRTP key material was printed into logs users share.** Four sites on the
  SDES path logged real key bytes - one of them the decoded master key and salt
  in full hex, another 16 characters of two keys plus the whole packet, on the
  first ten packets of every session. These reach `home-assistant.log`, which
  people paste into public issue reports. All four now print a truncated
  SHA-256 fingerprint, which tells two keys apart without disclosing either, and
  a test walks the module to keep it that way.

- **A latent SCTP parse wrote the peer's initial TSN into our own counter.** The
  path is not currently reachable; the mapping is correct now regardless.

- **A device that offered local control and then refused it looked like a device
  that never offered it.** `CameraLanLoginRejected` now carries the ack the
  device sent, so the two can be told apart.

### Changed

- Local control is accepted only by the account that OWNS the devices. A member
  of a shared home receives a full device list from the cloud - including every
  per-device password and aesKey - and is then refused by the device itself,
  with a code that varies by model and a message that blames the password. Both
  READMEs now say so, and say to check the account first. No code changed: this
  was a documentation defect, not a protocol one.

- The RTCP transmit path records which SRTP key each sender used. Instrumentation
  only - the PLI and RR select differently and at most one can be right, but
  nothing has ever been observed to go wrong, so nothing branches on it yet.

### Internal

- The release harness now configures logging. It never did, so the root logger
  fell back to WARNING-and-above and every INFO and DEBUG line the library
  emitted was discarded in every fleet run - including the per-session video
  profile lines shipped in 0.17.1 for no other purpose than to accumulate a
  record. Four runs produced zero of them.

- The harness also decodes each recording and reports the frame count. Its other
  media signals - a packet counter and a byte count from a `-c copy` pipeline -
  are both satisfied by bytes of the right shape, which is precisely the failure
  the first entry above describes.

- Three tests that passed on prose were replaced with tests that fail when the
  code they guard is deleted. Each replacement was demonstrated failing against
  the injected fault; one of the originals passed while two independent
  stream-killing regressions were present.

## [0.17.3b1]

Same code as 0.17.2. Re-cut as a pre-release, because 0.17.2 should not have
been a final version.

Nothing in 0.17.2 is known to be broken, and it measurably improves on 0.17.1 -
the LAN login storm went from 26,229 failed logins in a 25-minute fleet run to
157. But "this specific fix is validated" is not "this release is good", and
several known problems are still open at the time of writing: the six devices
that reject LAN login still reject it (the ceiling stops the hammering, it does
not make them log in), and the audit backlog is unfinished.

Releases stay on this beta line until that is no longer true. `pip` and Home
Assistant skip pre-release versions unless asked for them, which is the point:
the version number itself now says what state the code is in, rather than a flag
on a release page that no installer reads.

0.17.2 is left on PyPI rather than yanked - yanking it would move installs back
to 0.17.1, which has the storm.

## [0.17.2]

### Fixed
- **A device that could not log in over the LAN was retried several times a
  second, forever.** Upstream's client retries a failed login with no delay and
  no ceiling: `login()` logs the error, calls `reset()`, and `reset()` ends in
  `_schedule_reconnect()`, whose last line spawns the next login immediately.
  The `call_later(60, ...)` on the line above never fires, because the next
  `reset()` cancels it first. So the period is the device's login round-trip,
  not a minute.

  Measured on one 25-minute run: 8,434 of 8,434 failures were followed by that
  device's next connection attempt within a median of 0.295 ms - about 7.6
  attempts per second for a single light, 15,376 across six devices, and it
  stopped only because the process ended.

  This was reachable from Home Assistant, not just from test harnesses. Any
  device that cannot LAN-login - wrong credentials, or another client already
  holding the session - was hammered for as long as the integration stayed
  loaded, and the only visible symptom was a very large log.

  Retries are now exponential from 1 s, capped at 60 s, and stop after six
  consecutive failures; a successful login resets the count, so an ordinary
  momentary drop still recovers on the first prompt retry.
  `AIDOT_LOGIN_RETRY_LIMIT` and `AIDOT_LOGIN_RETRY_CAP_S` override both.

  The policy applies to every device client this package hands out, camera or
  not. That is the whole point: the LAN login is the light protocol, and the six
  devices in the run above were lights. Non-camera devices now get
  `LightDeviceClient` - upstream's client plus the retry policy and nothing
  else. The policy itself lives in `aidot_cameras/lan_retry.py`, which imports
  nothing from the camera package and is tested for it, so bounding a light's
  retries does not put camera code in a light's path.

  Cameras never reached this path anyway: `async_login` returns early for IPC
  models.

- **A camera the keepalive gave up on left a dead stream registered in
  go2rtc.** The keepalive has several exits; the idle-release one tears down its
  go2rtc registration, but the exit taken when a camera delivers no media for
  long enough returned without doing so. The stream stayed registered against a
  serve port with nothing listening, so a viewer attaching to a camera that had
  gone dormant that way got "connection refused" instead of the clean miss the
  release path exists to produce.

  That exit now performs the same teardown as the idle-release one. The test is
  an AST guard that enumerates every keepalive exit rather than checking the one
  that was wrong, so an exit added later without teardown fails too.

- **A device that went silent mid-login was abandoned with its socket still
  open.** Upstream has no read timeout anywhere in its device client, so a
  device that completes the TCP handshake and then stops answering leaves the
  login parked in `readexactly` forever - inside `connect()`, which means
  `connect()`'s own cleanup never runs and the client goes on believing an
  attempt is still in flight. That wedges the retry path too: nothing new can be
  scheduled while an attempt is notionally live, so the device silently stops
  being managed.

  Observed on the same run: four of six devices ended that way rather than
  stopping cleanly, and all six emitted their single teardown error within 3 ms
  of each other - six sockets held open, one of them for 21 minutes.

  A connect/login attempt is now bounded at 20 s, after which the socket is
  closed and the device returns to the (now bounded) retry path.
  `AIDOT_LOGIN_CONNECT_TIMEOUT_S` overrides it.

## [0.17.1]

### Added
- **RTCP feedback survives SDP compression, so the camera can be told to slow
  down.** The compressor that produces the compact offer these cameras parse was
  dropping every `a=rtcp-fb` line. Payload types that survive narrowing now keep
  their feedback lines, and the camera's own answer comes back advertising
  `nack` and `goog-remb` on audio PT 8 and video PT 96 - so its compact parser
  does read them. Measured cost on a real browser offer: 263 bytes, taking the
  compressed offer to about 1300, well inside the 2048 the smallest model
  reports.

- **REMB can be sent, but is off by default.** `build_remb` /
  `decode_remb_bitrate` and the sender are included and tested;
  `AIDOT_REMB_TARGET_BPS` set to a bitrate turns it on.

  It ships disabled because it was measured and did not work. An A001064 was
  A/B'd with REMB transmitting at 500 Kbps and correctly naming the video SSRC -
  per-session receipts, interleaved arms, a control - and its bitrate did not
  fall. The one clean like-for-like pair had the REMB arm higher than its
  control, 3859 against 3355 Kbps.

  Enabling it by default would also have capped, at 500 Kbps, any model that
  *does* honour REMB - on the strength of a measurement taken on a model that
  ignores it. The other models on this fleet have not been tested. A bitrate cap
  is not something to switch on fleet-wide without evidence it helps the cameras
  it would affect.

- **The negotiated video profile is now recorded on every session.** An A001064
  was measured serving two different profiles for identical requests - H264
  1280x720 at 2.5-4.0 Mbps, and H265 2560x1440 at roughly 1.1 Mbps - varying
  per session, with nothing in the request asking for either. Codec and
  resolution moved together in all eleven sessions measured.

  Nothing recorded which one a session got, so no two bitrate figures from this
  camera were ever comparable: the codec that produced each one was never
  written down. One INFO line now names the payload type and codec when the
  first video packet lands.

- **`AIDOT_SDES_VIDEO_PT` pins the SDES offer to a single video codec.** The
  offer advertises both 96 (H264) and 97 (H265) and expresses no preference, so
  the camera decides in its answer. A consumer that cannot decode a sudden
  2560x1440 H265 stream, or cannot absorb a threefold bitrate change, has had no
  way to prevent the flip.

  Set it to `96` and the offer carries H264 only: measured h264 1280x720 in 4 of
  4 sessions, against an unpinned baseline that varies. Unset - the default -
  the offer is byte-identical to 0.17.0, which matters because this path is
  shared by every SDES camera.

  **Do not set it to `97`.** An H265-only offer returned no video at all - audio
  only, with no video stream in the recording - in 3 of 3 interleaved rounds,
  against 3 of 3 successes for `96` in the same run. The H265 profile is real
  and reproducible, but only when both codecs are offered; narrowing to it
  removes the option rather than selecting it. What does select it is not yet
  known, which is what the logging above exists to answer.

### Fixed
- **A camera's cached decoder parameters could be filled with random bytes, and
  the damage outlived the session.** The bridge mined SPS/PPS out of whatever
  packet it was holding without checking that anything had decrypted it. Two
  ordinary situations leave it holding ciphertext: no SRTP receive session at
  all - `pylibsrtp` ships in the optional `webrtc` extra, so a base install has
  none - or a decrypt that failed.

  SRTP leaves the RTP header in clear, so the payload offset is computed
  correctly and random ciphertext reaches the parameter-set parser, where the
  two values it looks for turn up by chance within seconds of a 30 fps stream.
  The result was written to `~/.config/aidot/sprop/<devid>.sprop` and injected
  into every later session as `sprop-parameter-sets=`, so a decoder was
  initialised from noise. Installing `pylibsrtp` afterwards did not clear the
  file, and the first genuine capture then disagreed with it and tripped the
  instability marker, which disables injection for that camera permanently.

  The capture is now gated on the packet having actually been decrypted. On a
  healthy session nothing changes.

- **Two kinds of "the camera is awake" evidence could never release the wake
  gate.** The gate that ends the pre-offer wait checked for MQTT topics under
  `iot/v1/c/{device_id}/` - but the client subscribes to
  `iot/v1/cb/{device_id}/#`, with a "b", so no device-channel topic ever
  matched. Separately, `wakeupStatus` - the camera announcing it is awake -
  carries no `devId` at top level or in its payload, identifying itself only
  through `srcAddr`, which nothing read. Both now count. The change is strictly
  additive: everything that released the gate before still does.

- **The SDES offer was missing `powerType` and `p2pCache`.** The DTLS
  `webrtcReq` has carried both for a long time; the SDES offer never did, so
  half the fleet sent an offer the reference client would not recognise as
  complete. Sent as strings on the SDES path, matching the reference client,
  which stringifies the values it reads. The DTLS path sends ints, is
  fleet-proven, and is left alone.

- **A battery camera was being woken for sessions that could never stream.** The
  keepalive loop had no give-up condition: when a camera opened a session but no
  media ever arrived, it reconnected indefinitely, waking the camera each time
  and spending its battery on sessions that produced nothing. Observed running
  for eight hours.

  After five consecutive no-media background sessions a battery camera's
  keepalive now stops and says so; `AIDOT_FUTILE_KEEPALIVE_LIMIT=0` disables the
  ceiling. Mains cameras are unchanged - they have no charge to protect, and
  that persistence is what recovers a stream after a router reboot or a
  power-cycle.

  Scoped to the background loop on purpose. A live view still opens a session on
  demand: a user asking to see the camera is new information, and a retry
  ceiling should not decide on their behalf that it cannot work.

  This does not address why such a camera delivers no media through a given
  host - the same unit streams fine from other machines on the same LAN. What is
  fixed is a background task repeating a failed operation forever at the
  camera's expense.

## [0.17.0]

### Fixed
- **A camera that clears in eight seconds was being rested for five minutes.**
  When a camera answers `-50002` / `-50015` ("no free session") both keepalive
  loops slept 300 s, on the reasoning that the camera "releases slowly". It does
  not. Measured on an A001064, reopening after a close:

  | gap | result |
  |-----|--------|
  | 2 s | refused `-50002` |
  | 8 s | reopened cleanly |
  | 20 s | reopened cleanly |

  That was minting a fresh peerid on every attempt - the case the old comment
  warned about - and it still recovered inside eight seconds. A camera that
  clears in seconds paired with a five-minute refusal to retry is
  indistinguishable from one that needs a long rest, and it made a brief,
  ordinary refusal look like a camera that had to be left alone.

  The wait is now 20 s, overridable with `AIDOT_BUSY_BACKOFF_S`. It is still a
  real wait: retrying instantly would hammer a camera that genuinely has none
  free, and on a battery model risks the wake-then-sleep loop the original
  backoff was guarding against.

- **Two-way audio reports whether the camera opened its speaker.**
  `async_start_talk` returned `True` unconditionally - it sent SPEAKERSTART and
  declared success whether or not the speaker ever opened. It now waits for the
  camera's 851, measured at 0.01-0.86 s across both transports, and the
  microphone is enabled only once the camera has answered. Previously
  `replaceTrack` came first, so viewer audio was already going out during the
  round trip.

  Silence still counts as success: an A001064 answers SPEAKERSTART but does not
  implement GETSTREAMCTRL at all, so a firmware with no response for a command
  is an ordinary state, and failing on it would remove two-way audio from every
  quieter camera. So does any ack - the payloads observed (`0x0064`, `0x00c8`,
  including both from one camera on consecutive sessions) all came back from
  speakers that opened, so the payload carries no verdict to read.

- **A device-attribute ack is matched to the command that sent it.**
  `async_set_device_attribute` generates a `seq` and the camera echoes it in
  `setDevAttrResp`, but nothing checked it coming back: the first message on a
  topic containing `setDevAttr` carrying code 200 was accepted, whichever
  command it belonged to. Battery cameras get a wake published in the same
  breath and Home Assistant writes attributes in bursts, so that could report
  one control landing on the evidence of another. A reply carrying our own seq
  is now proof; everything else is considered exactly as before.

  A command that draws no matching ack still succeeds - the official app is
  fire-and-forget and no-ack is normal - and a non-200 ack for our own seq is
  logged rather than acted on, because no camera has been seen sending one.

- **The SCTP association is closed at teardown.** The library built only INIT,
  INIT-ACK and DATA and never sent SHUTDOWN or ABORT, so a camera was never told
  the association was over, while the official app disposes its data channel and
  the DTLS path already sent ABORT. Measured before and after: this does **not**
  change the refusal window above - the camera releases the session on an
  application-level timeout, not on association state - so it is here as
  correctness rather than as a fix.

### Added
- `async_set_resolution` reads the camera's 801 ack and logs it, so a refusal is
  visible instead of indistinguishable from success. The return value still
  means "the command went out": how much a firmware answers is model-dependent,
  and failing on silence would break the call on the quieter cameras.

## [0.16.0]

### Added
- **The library reads the camera's replies.** Every AVIO control command was
  fire-and-forget: the camera answered and the reply was discarded, so three
  outcomes were indistinguishable from outside - the camera applied the command,
  accepted and ignored it, or refused it. That ambiguity has cost whole evenings
  of investigation more than once.

  `session.async_avio_request(cmd, payload, response_cmd=..., timeout=...)`
  sends a command and returns what the camera said, or `None` if it said nothing
  within the budget. Registration happens before the send, because a camera on
  the LAN can answer before the sending call returns. The wait is short by
  design: these sit behind Home Assistant service calls and a firmware that
  implements a request without a response must not be able to hold up a view.

  `_avio_cmd` is deliberately untouched - still synchronous, still
  fire-and-forget, still returning a bool. Every camera on both transports goes
  through it, so wanting an answer is a separate, opt-in call and no existing
  caller changes behaviour.

  Confirmed live on both transports. An A000088 over DTLS answers SPEAKERSTART
  (848) with 851 in 0.38 s, SETSTREAMCTRL (800) with 801 in 0.01 s, and
  GETSTREAMCTRL (802) with 803. An A001064 over SDES answers 848 with 851 in
  0.17 s and does not implement 802 at all - a per-model firmware difference
  that was simply invisible before, because "no reply" and "no listener" looked
  the same.

### Fixed
- **Inbound AVIO on SDES was read from the wrong channel.** Replies were being
  looked for in the TUTK-audio forward path, which handles control frames framed
  as 0xC8 audio. The camera answers on the encrypted SCTP DATA channel (PPID 53)
  instead - the same one that carries LIVING, the heartbeat and SPEAKERSTART.
  That branch had been decoding each frame and logging its command id for some
  time, then dropping it, so the acks were sitting in the log unread.

  A chunk there can also carry more than one frame - the session-mode notify
  declares a 12-byte payload and has been seen arriving in a 140-byte chunk - so
  every frame in a chunk is now read rather than just the leading one. A reply
  batched behind a notify would otherwise be dropped, and that presents as a
  camera intermittently failing to answer, which is the hardest symptom on this
  path to attribute correctly.

### Notes
- **`async_set_resolution` is confirmed to have no observable effect, and it is
  not because the camera ignores the command.** The camera accepts it, acks it,
  and reports the new value back through `GETSTREAMCTRL`: read 5 (MIDDLE) at
  session start, 5 after setting `sd`, and 1 after setting `hd`. What does not
  change is the video. Measured per frame on an A000088 with the quality
  verified by read-back first: 728 frames at quality 1, all 1280x720, 2592 bytes
  per frame; 651 frames at quality 5, all 1280x720, 2682 bytes per frame.

  Earlier checks had all been made in the `sd` direction, which sends the value
  the camera is already on - they only ever showed that setting a camera to its
  current value changes nothing. The setting also does not survive a session:
  every session opens at the camera's own default of 5.

  The command stays in the library. It is correct, the camera acknowledges it,
  and a future firmware may act on it.

## [0.15.8]

### Fixed
- **A lossy link no longer kills the stream.** Both ends of this path are
  usually wireless - the camera, and the Home Assistant host - so RTP genuinely
  arrives with gaps. Measured on the reference install: ffmpeg logged
  `RTP: missed N packets` while every socket in the path showed **zero** kernel
  drops, so those packets were lost before they ever reached the box and no
  amount of buffering here can recover them. What the serve controls is what
  happens next, and it was handling loss badly: with no reordering headroom a
  burst that arrived out of order read as loss, and with no bounded `max_delay`
  the demuxer stalled waiting for it ("max delay reached. need to consume
  packet") until its input queue backed up and the serve died - dropping every
  attached viewer over packets that were never coming.

  The serve now runs with `+discardcorrupt`, a 500-packet reorder queue (a
  keyframe here is 146-190 KB, about 130 packets, so the queue has to clear more
  than one) and a 500 ms `max_delay` so a gap is given up on rather than stalling
  the pipeline. Both are env-overridable - `AIDOT_SERVE_REORDER_QUEUE`,
  `AIDOT_SERVE_MAX_DELAY_US` - because the right values depend on the link. The
  low-latency flags are unchanged, and the e2e tier exercises the real serve
  command against a feed with every second packet dropped.

  This does not stop the loss. It stops the loss from ending the session.

## [0.15.7]

### Fixed
- **Every synthesized RTP packet carried sequence number 1.** The TUTK-to-RTP
  bridge (the `_PLAIN_RTP_MODELS` path - A001064 PTZ, A001513) keeps its
  sequence counters on the bridge function and initialised them behind
  `if not hasattr(_bridge_fn, '_tutk_seq')`. Nothing ever assigned `_tutk_seq`;
  the counters are `_tutk_seq_a` and `_tutk_seq_v`. So the guard was true on
  every packet, both counters reset to 0 each time, and every packet went out
  with sequence 1. ffmpeg reads a constant sequence as a stream of
  discontinuities and logs `RTP: missed N packets` for loss that never happened,
  then backs its input queue up behind the reordering it thinks it sees.

  Found by elimination: kernel counters showed **zero drops on every socket in
  the path** - our media sockets, and ffmpeg's own loopback receive sockets at
  5% queue depth - during a window where ffmpeg reported 21 new missed-packet
  lines. Nothing was being lost, so the gaps had to be in the numbering we
  write.

  Tests pin the guard against the counters it initialises, that both counters
  advance from their own previous value, and - generally - that no
  `hasattr(_bridge_fn, ...)` guard names an attribute nothing assigns, since
  that idiom fails silently for the whole class of state kept this way.

## [0.15.6]

### Fixed
- **Camera media sockets ran on the OS default receive buffer.** Nothing in the
  package ever set `SO_RCVBUF`, so the sockets that receive a camera's RTP used
  the kernel default - 208 KB on Home Assistant OS. An A001064 keyframe is
  146-190 KB and arrives as one burst of about 130 packets, so a single keyframe
  nearly fills that buffer; any delay in the reader (the GIL while another
  camera's bridge runs, an ffmpeg write blocking) lets the kernel drop the tail
  of the burst. ffmpeg reports that as `RTP: missed N packets` and backs its
  input queue up behind it. Both media sockets now ask for 4 MB before they
  bind, and log what the kernel granted.

  Evidence: the reference Home Assistant box carried **44.3 million
  `RcvbufErrors` against 161 million datagrams received** over four days, and
  `InErrors` equalled `RcvbufErrors` exactly - every UDP receive error on it was
  a buffer overflow, not a checksum or port error. Measured against load: a
  settled single camera dropped **0 packets in 90 s**, while the 120 s after an
  integration reload - every camera opening at once - dropped **176**. That is
  the same window in which sessions were dying after ~75 s, and it is why the
  same camera can run for over an hour untouched and then recycle every minute
  after a restart. Host-wide counters cannot attribute those drops to one
  socket, so this is not proof for any single stall; the mechanism, the timing
  and the `RTP: missed N packets` in the serve's own stderr all agree.

## [0.15.5]

### Added
- **`aidot-go2rtc <id> -` streams a DTLS camera to stdout**, so go2rtc's
  `exec:` source can own the process the way it already does for SDES cameras
  (`{output}`): spawn on the first viewer, kill when idle. Previously a DTLS
  camera could only be served on an `-listen` socket, which has to be bound
  before anyone asks for it and stays bound afterwards. The HTTP-listen serve
  is unchanged and still available. This removes the need for the private
  go2rtc add-on to carry a source patch against the library, which had drifted
  against a package path that no longer exists.

## [0.15.4]

### Fixed
- **SDES serve and bridge log lines now name the camera.** They carried no
  device id, so on an account running several SDES cameras at once a burst of
  `ffmpeg exited with code 255` lines could not be attributed to any one of
  them - during a live investigation that ambiguity produced a wrong reading of
  which camera was failing. `SdesSession` now takes the id (optional, so an
  existing caller keeps working) and both the bridge exit line and the serve
  stderr tail carry it.

### Changed
- Docs and the publish workflow's error text named `python-aidot-cameras-dev`
  as the home of the live-validation runner. It lives in
  `python-aidot-cameras-ci`; a release blocked by the gate pointed at a repo
  with no such workflow.

## [0.15.3]

### Fixed
- **SDES push live view recovered (e.g. the A001064 PTZ): every viewer got a
  `DESCRIBE ... 404`.** The SDES serve ffmpeg was spawned with `stderr=PIPE` that
  nothing ever read; ffmpeg logs H.264 warnings continuously on some streams, so it
  filled the ~64KB pipe buffer and then blocked on its next stderr write, which
  killed the RTSP-push publisher (exit 255). go2rtc was left holding only the inert
  placeholder source, so every consumer got `DESCRIBE ... 404` and the go2rtc
  provider surfaced a hard stream error. The serve's stderr is now drained
  continuously into a bounded tail on a daemon thread (ending at EOF when ffmpeg
  exits) and logged on a non-teardown exit. With the pipe drained the publisher stays
  alive and go2rtc keeps a live producer; if ffmpeg ever does exit non-zero the
  reason is now logged instead of discarded. Confirmed live: the publisher stays
  connected and streams H.264 + PCMA into go2rtc.
- **Teardown no longer loses ffmpeg's stderr.** Draining the pipe leaves it at
  EOF, so the read in `SdesSession.stop()` returns nothing and the teardown
  diagnostic - which is where a genuine mid-stream ffmpeg error surfaces - would
  have gone silent. It now falls back to the drained tail, and still demotes the
  expected "camera sent no media" shape to debug rather than warning on every
  retry.

## [0.15.2]

### Fixed
- **Changing a camera's resolution usually did nothing.** The setting is
  delivered over the live streaming session, so it could only ever arrive while
  the camera happened to be streaming. At any other time it was discarded, and
  nothing re-sent it. Since a camera is idle far more often than it is being
  watched, the ordinary result of changing this setting was no change at all -
  while the caller was told it had been applied.

  The choice is now remembered and applied when a session next starts. Changing
  it while the camera is streaming behaves as before, taking effect at once.
  Re-applying is best-effort and cannot disturb a stream that is already
  running: a picture matters more than a quality preference.

## [0.15.1]

### Fixed
- **Reading the remembered decoder could block the event loop.** Home Assistant
  detected it and reported it as a stability problem, which it was: the reader
  is consulted while a camera stream is being set up, and it fell back to
  reading a file from disk whenever the answer was not already in memory.

  The reader now only ever consults memory. The file is read once, in the
  background, by the same startup work that measures the decoder in the first
  place. If an answer is not yet in memory the caller is simply told so and lets
  ffmpeg choose, which is what happened before any of this existed.

  Affects 0.15.0 only. The effect was a few milliseconds of delay per stream
  setup rather than anything visible, but it is not something to leave in a
  release.

## [0.15.0]

Verified on real cameras before release: every reachable camera on the test
fleet streamed through Home Assistant's own live view, including the one that
had been showing a black picture.

### Fixed
- **A camera could show a permanent black picture while its stream was
  perfectly healthy.** The decoder is set up from parameter sets remembered
  from an earlier session, which is only safe while the camera keeps sending
  the same ones. One model does not, so the decoder was described a stream that
  no longer matched and decoded nothing for the whole session, while the
  picture stayed blank and everything else looked fine - the camera connected,
  the stream flowing at around 2 Mbps, eleven megabytes arriving during a
  viewing that showed nothing. A camera whose parameter sets are seen to change
  is now remembered, and the remembered copy is neither kept nor used for it
  again.

### Added
- **The fastest working video decoder is now found per machine, rather than
  assumed**, and used where it genuinely helps.

  It cannot be read off the list of decoders ffmpeg reports: that list says what
  the program was built with, not what the machine can do. A Raspberry Pi 4
  lists decoders for graphics hardware it does not have, and one for its own
  video hardware that fails to start. On Apple machines, and on Linux machines
  using VAAPI, there is no decoder to name at all - those are listed as encoders
  and the decoding side is offered only as an acceleration method. Both forms
  are tried, each looked up in the list that describes it, and every candidate
  has to decode a sample before it is used.

  Hardware is not assumed to be faster, because it is not always: on an Apple
  M1, VideoToolbox decodes H.264 about three times slower than software, so
  software is chosen there. Candidates are ranked by measured time on the
  machine itself.

  The work runs in the background and never delays startup. It costs a
  Raspberry Pi 4 about six seconds once, and a machine with no video hardware
  is answered in about three milliseconds without starting anything.

  `AIDOT_VIDEO_DECODER` forces a choice - a decoder name, or `hwaccel:` and a
  method. `AIDOT_DISABLE_HWACCEL` keeps to software decoding.

### Notes
- H.265 ingest is not part of this release. It needs the H.265 parameter sets
  handled first, and shipping it before that would invite the same blank-picture
  fault on a less-tested path.

## [0.15.0b5] - pre-release

### Changed
- **Working out which decoder to use no longer costs a small machine much of a
  minute.** On a Raspberry Pi 4 it took 54 seconds of wall clock and 26 seconds
  of processor time; it now takes about 6 and 5. Measured back to back on the
  same loaded machine.

  Three things were being paid for and not used. Hardware was being tried that
  the machine plainly does not have - a check for the device first costs a
  filesystem lookup, where trying it costs a process and a couple of seconds.
  H.265 was being worked out although only H.264 is ingested, which was nearly
  half the total. And software decoding was being measured even when nothing
  had beaten it, though in that case it wins whatever the measurement says.

  On a machine with no video hardware at all - most cloud and container
  installations - the question is now answered in about three milliseconds
  without starting anything, where before it encoded and decoded a video clip
  to reach the same conclusion.

  This is one-time work per machine that already ran in the background, so
  nothing was ever delayed by it. The point is that it no longer takes
  processor time away from streaming on machines that have little to spare.

## [0.15.0b4] - pre-release

### Fixed
- **Hardware decoding was unreachable on Apple machines and on Linux machines
  using VAAPI**, which between them are most of the desktop installations. The
  detection added in 0.15.0b3 looked for decoders by name, and on those two
  platforms there is no decoder to name: ffmpeg lists `h264_videotoolbox` and
  `h264_vaapi` as *encoders*, and offers the decoding side only as an
  acceleration method. So those machines quietly fell back to software while
  having working hardware decoding available. Both forms are now tried, each
  looked up in the list that actually describes it.

  Found by running the detection on an Apple M1, where the whole candidate list
  came back empty. It could not have been found on the Raspberry Pi this was
  first written against, which uses the naming form.

### Changed
- **The sample used for detection is now the size the cameras actually send.**
  It was much smaller, which measured the wrong thing: hardware decoding pays a
  fixed setup cost that dominates a very short job, so a decoder that wins
  comfortably on real frames could look like a loser. Correcting this changed a
  real verdict on the M1 tested, where H.265 moved from software to hardware.
- A candidate must now produce frames to qualify, not merely exit cleanly. A
  decoder that opens, consumes the stream and emits nothing would otherwise pass
  the check, and that failure shows up as a permanently black picture rather
  than as an error, which is the hardest kind to attribute.

### Notes
- Hardware decoding is not always faster, and is no longer assumed to be. On the
  Apple M1 tested, VideoToolbox decodes H.264 about three times slower than
  software, measured in the same pipeline this uses in practice; software is
  therefore selected there. Candidates are ranked by measured time on the
  machine itself, so the faster path wins whichever it turns out to be.
- `AIDOT_VIDEO_DECODER` accepts either form: a bare name for a decoder, or a
  `hwaccel:` prefix for an acceleration method (`hwaccel:videotoolbox`).

## [0.15.0b3] - pre-release

### Added
- **The fastest working video decoder is now detected per machine, rather than
  assumed.** Where a machine has video decoding hardware that genuinely works,
  it is used; where it does not, nothing changes.

  Detection cannot simply read the list of decoders ffmpeg reports, because that
  list describes what the program was built with rather than what the machine
  can do. A Raspberry Pi 4 lists decoders for Nvidia graphics hardware it does
  not have, and lists one for its own video hardware that fails to start even
  with the hardware present. Choosing from that list would not speed decoding
  up, it would stop decoding working.

  So each candidate is required to prove itself: a short clip is produced and
  decoded with it, and only a clean run qualifies it. The fastest that qualifies
  is used. On the Raspberry Pi 4 this was tested on, the two decoders that
  cannot work were correctly rejected.

  Proving a decoder takes around ten seconds per video format the first time, so
  the result is remembered and reused, and is tied to the ffmpeg program it was
  measured against - installing a different ffmpeg re-measures rather than
  trusting an answer about a different program. Reading a remembered result
  costs about two milliseconds. The measurement runs in the background so it
  never delays startup, and anything that needs an answer before it finishes
  simply proceeds as before.

  This affects the checking path, which decodes deliberately in order to prove
  that frames are not merely arriving but usable. Live viewing and recording
  pass video through without decoding it and are unchanged by design.

  `AIDOT_VIDEO_DECODER` forces a specific decoder and `AIDOT_DISABLE_HWACCEL`
  keeps to software decoding, for anyone who needs to override the choice.

## [0.15.0b2] - pre-release

### Fixed
- **A camera could show a permanent black picture while its stream was
  perfectly healthy.** The decoder is initialised from parameter sets cached
  from an earlier session, which is only safe while the camera keeps sending the
  same ones. One model does not: the cache described one set while the live
  stream had moved to another, so the decoder was initialised from a description
  that no longer matched and could not decode a single frame for the entire
  session.

  This was hard to recognise because nothing else looked wrong. The camera was
  connected, the stream was flowing at around 2 Mbps, and eleven megabytes
  arrived during a viewing that produced no picture at all.

  A camera whose parameter sets are seen to change is now remembered, and the
  cached copy is neither kept nor used for it again. Cameras that keep their
  parameter sets steady are unaffected. Nothing is lost by the change: the cache
  is only ever filled in from what the camera itself sends, so a camera it stops
  applying to is one that demonstrably sends what the decoder needs anyway.

## [0.15.0b1] - pre-release

This is a PRE-RELEASE. Live validation on real cameras passed for all three
gated models, but the terminal-ack fast-fail below only triggers when a camera
is at its viewer cap, and no camera refused during that run - so the headline
change is unproven against real firmware. `pip install` does not select
pre-releases, so this cannot reach an installation that did not ask for it.

### Added
- **The e2e "fake lab" test tier.** `tests/e2e/` drives the real client stack -
  real paho over websockets, real aiohttp, real ffmpeg - against a fake cloud, a
  fake MQTT broker, fake cameras and a go2rtc stub on 127.0.0.1. It covers what
  unit tests structurally cannot: signaling *order*, cross-component behaviour,
  terminal acks and multi-camera fleets. Run with `pytest tests/e2e -m e2e`;
  needs `amqtt`, `pytest-asyncio` and `pytest-timeout`.
- **Env seams for every cloud endpoint the camera layer contacts**
  (`AIDOT_API_BASE_TEMPLATE`, `AIDOT_SMARTHOME_URL_TEMPLATE`, `AIDOT_MQTT_URL`,
  `AIDOT_STUN_SERVERS`, `AIDOT_TURN_SERVERS`). Read at call time and defaulting
  to today's production URLs, so unset means byte-identical behaviour. These are
  what let the e2e tier run with no egress at all. Setting one to the empty
  string disables that category outright: with `AIDOT_STUN_SERVERS=""` no ICE
  server entry is advertised at all, rather than an entry naming no server, so
  only host candidates are gathered and a camera off the local network segment
  will not connect.
- **`SdesSession.media_stats()`** - `{packets, bytes, last_media_monotonic,
  video_pt, audio_pt}` counted by the bridge thread. The SDES path decodes
  nothing in-process, so `on_frame` never fires and there was previously no
  in-process proof media flowed. `scripts/live_validate.py` already looked for
  this method and silently never found it, leaving the release gate's SDES check
  resting on recorded bytes alone. Counted at every point the bridge forwards to
  ffmpeg, including the decrypted-PCMA audio path, so a camera whose audio
  arrives that way is not reported as carrying no media.

### Fixed
- **A camera at its viewer cap took ~26s to report it, instead of ~2s.** A
  terminal `webrtcResp` ack (-50002 max-streams / -50015 SD-cap) was recorded for
  both transports but only ever read by the DTLS path and by a single check
  *before* the SDES open began. The refusal lands about a second after
  `webrtcReq`, so the SDES path then waited out its pre-launch answer harvest and
  its answer budget, launched a bridge for a stream the camera had already
  declined, and only afterwards surfaced `AidotCameraBusy` - having also sent a
  pointless DTLS-fallback offer. The answer harvest, the answer wait and the
  first-media wait now all abandon the moment the refusal lands. Two of the three
  validated models take this path.
- **`tests/conftest.py` could not build a camera device client on the upstream
  shape Home Assistant pins.** The `make_camera_device_client` fixture imported
  `aidot.models.auth_model` directly - a module that exists only on the typed
  0.3.54-0.3.55 shape - so it raised `ModuleNotFoundError` on 0.3.56. It now
  resolves the account through `aidot_cameras._upstream` like the rest of the
  package.

## [0.14.0]

### Fixed
- **SDES cameras could serve nothing at all, indefinitely.** The ffmpeg SDP
  advertises both video codecs (`m=video ... 96 97`) because which one a camera
  sends varies per session, and it is narrowed to the observed payload type just
  before the serve launches. When no video packet arrived inside that window
  there was nothing to narrow on, so the dual-codec SDP went to ffmpeg unchanged
  - and that costs the picture twice over: ffmpeg binds its depacketizer to the
  first payload type and silently discards packets carrying the other, while the
  RTSP-push ANNOUNCE carries a parameterless H.265 stream that go2rtc rejects
  outright. No publisher attaches, so every viewer gets a 404, and the
  serve-restart path rebuilt the same unnarrowed SDP on each watchdog cycle - so
  a session that started badly stayed broken until the process restarted.

  The camera's answer SDP already names the codec it agreed to send, so that is
  now used when no packet has been observed - a negotiated fact rather than a
  guess. The payload type is translated to the one this package's own template
  writes for that codec (96 H.264 / 97 H.265), since the camera's numbering need
  not agree. An answer naming no codec we write leaves the SDP exactly as before.

  Measured against the reference fleet: the "narrowed ffmpeg SDP" status line was
  absent from every logged session, i.e. narrowing was never running.

### Added
- **BLE-mesh devices behind an AiDot mesh hub can now be controlled.** A mesh
  bulb has no address of its own; it is reached by talking to its hub
  (`type == "BleMesh_Hub"`) on the hub's local TCP:10000 channel and naming the
  child in the payload. That is the wire format `camera/lan_control.py` already
  speaks, so `ble_gateway.py` reuses its framing and changes only what the relay
  requires: the hub's socket/`aesKey`/`password`, `payload.parentId` set to the
  hub, and `payload.channel` `"ble"` instead of `"tcp"`.

  Session handling differs from the direct-to-device channel deliberately. That
  channel evicts an existing login whenever a second one arrives, so it is used
  one short session at a time; a hub instead multiplexes every bulb behind it,
  where connect-and-login per command is visible as slider lag. Hub sessions are
  therefore per-hub, lock-serialised, and closed after 5s idle - a brightness
  drag reuses one login, and an idle hub is released rather than held against
  the phone app.

  Mesh children never report state back, so an accepted command advances the
  status optimistically - but only after a `setDevAttrResp`, so a command the
  hub dropped cannot leave a state the device never reached.

  `is_ble_mesh_child()` requires mesh addressing (`bleMeshDeviceKey` /
  `bleMeshAddr`) in addition to a known hub id: a hub id alone also appears on
  Zigbee children and on records that merely share a house, and a mesh client
  built for one of those accepts commands and controls nothing.

  Not yet exercised against hardware - the reference account has a mesh hub but
  no mesh children paired to it.

## [0.13.2]

### Fixed
- **Mains cameras were classified as battery cameras.** Measured against the
  live cloud device list, every A000088 on the reference fleet reports
  `batteryMode: '2'` and no other battery field, while genuine battery models
  report it alongside real telemetry (`Battery_remaining`, `lowPowerStatus`,
  `charging`). `_battery_evidence` trusted the flag on its own, so four mains
  cameras were treated as battery: `powerType=2` went out on their wire payload,
  and a consumer keying its idle window on `is_battery_camera` handed them the
  battery window instead of the mains warm-hold.

  This is the same trap the code already guarded for `powerType` - whose
  neighbour `p2pCache` "reads 2 on every camera including mains ones" - so
  `batteryMode` now gets the same treatment: it counts as evidence only when at
  least one genuine battery field corroborates it. The flag is kept rather than
  dropped so a future battery model whose level field we have not seen is still
  caught, provided it reports any battery-only field.

  Detection remains one-directional: evidence can only ever ADD a camera to the
  battery set, never remove a known model from it, so no battery camera can lose
  its TURN pre-allocation, keep-alive renew or HTTP wake through this change.

## [0.13.1]

### Fixed
- **A battery camera in SDES push mode could never idle-release**, so its
  keepalive renewed forever against a camera nobody was watching. Observed live:
  a sleeping L2 still being renewed every ~100 s, each stream attempt dying at
  ~10 s, indefinitely.

  Neither half of the mechanism was wrong on its own. In push mode the "serve
  port" is go2rtc's *shared* RTSP port, where every camera's own publisher is
  connected, so a socket check there would report a viewer for every camera
  forever - `_viewer_present` rightly refuses it and answers "unknown", and
  `_idle_release_due` rightly never releases on unknown. The defect was what
  they composed into: a consumer that withholds `go2rtc_url` (to avoid a
  duplicate registration that re-points the stream mid-flight) removes the only
  viewer signal push mode has, making "unknown" the *only reachable* answer -
  at which point "never release on unknown" becomes unconditional.

  `start_keepalive(..., go2rtc_register=False)` is the way out: it keeps the
  go2rtc viewer query and skips the registration, so such a consumer can pass
  `go2rtc_url` without the duplicate-registration breakage. Default is `True`,
  so existing callers are unaffected.

  Also hardened the fallback while restructuring: the shared-port guard used to
  sit behind `if not go2rtc_url`, so configuring go2rtc and having the *query*
  fail fell straight through to the socket check that push mode cannot use. It
  is now gated on push mode itself and answers "unknown" in that case too.

  And `_deregister_go2rtc` now only removes a registration this client created.
  It gated on `go2rtc_url` alone, which was unreachable for a consumer that
  withheld the URL - so simply passing the URL for queries would have made it
  reachable and started deleting the consumer's own stream on every stop and
  idle-release, tearing down the thing it serves from.

## [0.13.0]

### Changed
- **Both live shapes of upstream `python-aidot` are now supported, and the pin
  became a range (`>=0.3.55,<0.4`).** Upstream refactored its account/device API
  to typed dataclasses in 0.3.54/0.3.55 and then **reverted** that refactor in
  0.3.56, five days later - so "newer" does not mean "further along", and the
  shape this package was written against is the one upstream abandoned. Home
  Assistant core pins `python-aidot==0.3.56` in its own `aidot` integration, so
  an exact pin here on any other version is unsatisfiable alongside it.

  Every difference is resolved in a single new module, `aidot_cameras/_upstream.py`,
  which detects the shape **by capability** (does the name import?) rather than
  by version string - upstream shipped the dict shape under both 0.3.53 and
  0.3.56, so a version comparison would encode the five-day excursion instead of
  the shape. No other module branches on the upstream version.

  What moved, renamed or vanished between the two: `DeviceModel` ->
  `DeviceInformation`; `aidot.utils.crypto` -> `aidot.aes_utils`;
  `API_URL_TEMPLATE`/`APP_ID`/`DEFAULT_REGION`/`PUBLIC_KEY_PEM` -> `aidot.login_const`;
  `CloudApi` folded into `AidotClient` as `async_get_*`; `UserInformation`,
  `DeviceState`, `AsyncTimer`, `_on_token_refreshed` and `DeviceClient.read_data`
  deleted outright; `DeviceClient.__init__` switched from typed models to raw
  dicts; `Discover` from a static class to an instance one.

### Fixed
- **The account-shared `login_info` dict could be swapped out mid-session.**
  Upstream's dict shape assigns `self.login_info = response_data` inside
  `async_post_login`, which lands while cameras already hold a reference to the
  shared dict. Rebinding there would have left the persistent-MQTT connection,
  its `asyncio.Lock` and `mqttClientId` attached to a dict nothing reads any
  more, and the next camera command would have opened a SECOND broker connection
  - which the broker answers by dropping the first, since it allows one per
  account. The `login_info` setter now updates in place, so the object identity
  is stable for the life of the client on either shape. The MQTT password is
  deliberately *not* carried across such an assignment: it rotates on every
  login, and preferring a stale copy is the confirmed-live rc=134 failure.
- **The close-time reconnect-leak fix would have gone silent on 0.3.56.** It
  cancelled `device_client._reconnect_timer` via an unguarded `getattr`, and
  upstream renamed that handle to `_reconnect_handle`; the `getattr` would have
  found nothing, cancelled nothing, and reported success. It now goes through
  `_upstream.cancel_pending_reconnect`, which returns False when it finds no
  handle, and the regression test arms the handle under whichever name the
  installed shape uses instead of hardcoding one.
- **A stored config entry could fail to load outright after an upstream bump.**
  The dict shape indexes four keys off a stored token directly
  (`token[CONF_USERNAME]` and friends) where the typed shape tolerated a partial
  dict via `update_from_json`, so an entry written under one and read back under
  the other raised `KeyError` inside upstream's constructor and the account never
  loaded. Missing keys are now filled with survivable defaults and corrected on
  the next successful login.

## [0.12.17]

### Fixed
- **SDES cameras negotiated a session and then delivered nothing.** Every
  A001513 and A001064 was affected, on released 0.12.16 and across two accounts;
  DTLS (A000088) was untouched, which is why half the fleet looked healthy and
  this stayed hidden. The harvest that reads the camera's `webrtcResp` gave the
  answer a single event-loop cycle and took it only if it had already resolved -
  but the STUN window ahead of it closes on a fixed schedule about 2.4 s BEFORE
  the answer lands (`webrtcReq` -> answer = 2.9 s measured on an A001513). The
  answer SDP was therefore always empty, and everything downstream behaved as
  though the camera had never replied: no ICE credentials, so no
  `USE-CANDIDATE`, so a **controlled** ICE agent that sits in "Checking" forever
  and never sends SRTP, and no camera SRTP keys for the bridge either. The 75 s
  first-media wait had nothing to wait for. The path now waits for the answer -
  bounded by `_PRE_LAUNCH_ANSWER_WAIT_S`, and `asyncio.shield`ed so a timeout
  cannot cancel the future the real answer await and the DTLS-fallback path
  still consume - and nominates from the answer during the first-media wait as a
  bounded fallback. Raising `_FIRST_MEDIA_WAIT_S` never helped and never could:
  that wait was tracking itself, not the camera.

  Measured on an A001513 battery camera: NO_MEDIA / 80 s / 0 bytes before, **PASS
  on the first attempt, 7.9 s, 2646 packets / 2.9 MB** after, decoding as h264
  1280x960 with `video_pt=96 audio_pt=8`. A001064 PTZ NO_MEDIA before, **PASS
  16.7 s / 2.5 MB** after.

- **The TURN relay was allocated and advertised as a candidate, but never
  used.** Three separate gaps, each of which alone makes the relay unusable as a
  fallback for a camera that cannot be reached directly. A permission was
  installed only for the candidate in the answer SDP, which is the camera's
  private host address; a TURN permission is matched against the peer's source
  address *as the relay sees it* (RFC 5766 s9), so that authorises an address
  that can never arrive. Permissions now cover every candidate, including the
  srflx and relay addresses that only appear via `iceCandidateReq` trickle, and
  are refreshed inside the permission lifetime - and two of the three allocation
  paths stored a 7-field tuple where the helper requires 8, so on those paths
  the permission was silently never sent at all. Nothing was ever *sent* through
  the allocation either: the Send indication was emitted only while handling
  data that had already arrived through the relay, which cannot bootstrap, and
  since ICE validates a candidate *pair*, a camera that only ever saw checks
  leaving from our host socket never nominated the relay candidate we
  advertised. Connectivity checks now also go out through the allocation, and
  the bridge wraps its replies when the peer reached us relayed. Finally the
  allocation itself was never refreshed, and this TURN server grants 600 s and
  drops it silently on expiry, so a held session lost its relay mid-stream.

  Measured on an A001513 before the send-side change: CreatePermission confirmed
  by the server for the camera's host, srflx and relay addresses, and still zero
  relay-carried inbound packets, because nothing we sent ever left from the
  relay.

- **L2 / battery cameras that stream from a standalone run but never under Home
  Assistant.** The same library code took two different paths because the
  battery-hostile knobs were reachable from a consumer's settings, and a
  standalone run never sets them. Three of those knobs are now decided by the
  library instead of by the caller:
  - **The `liveStreamParam` KVS pre-connect can no longer be turned back on.** It
    provisions the camera's session toward AWS KVS, so the camera sends its media
    there instead of to the SDES bridge: the session negotiates, the bridge binds,
    and no video RTP ever arrives. It is made for **battery cameras only** - i.e.
    exactly the cameras it breaks - and the `-50019` ("not ready") livePlayResp it
    was added to cure is benign (mains cameras emit it too and recover via ICE).
    0.12.15 turned it off by default but left the option/env able to re-enable it,
    which is a foot-gun aimed at one foot: a consumer that surfaces it as a
    setting (Home Assistant surfaces these because HA OS cannot set env vars)
    re-breaks every battery camera on the account, and "negotiates, then shows
    nothing, forever" looks nothing like a settings problem. The decision now
    lives in one place and is "no". `AIDOT_LIVESTREAM_PARAM` and
    `start_keepalive(live_stream_param=...)` are accepted and ignored, logging one
    warning per camera so a stuck install says why in the log.
  - **Adaptive fast-connect is refused for battery cameras.** The saving it chases
    is the TURN relay pre-allocation, which is force-kept for a battery camera
    (its only return path), and fast-liveplay is already on by default - so a
    battery "fast" attempt runs the identical handshake and differs only in being
    given 45 s to open and a 40 s media grace, *inside* the documented 25-70 s
    battery cold-start window. A slow-but-healthy wake was scored as a fast-path
    failure: it latched `_fast_path_unavailable`, escalated the backoff, and burnt
    a camera-side session on a device that frees them slowly.
  - **Battery cameras are detected from their own cloud data, not just a model
    list.** `is_battery_camera` now also resolves from a numeric
    `Battery_remaining` (the signal `lan_control.is_mains_powered` inverts) or
    `batteryMode == 2`, falling back to the model list when the cloud says
    nothing. Every battery protection hangs off this one property - the TURN relay
    pre-allocation, the cloud keep-alive renew, the HTTP wake, the adaptive
    refusal above, `powerType=2` - so an unlisted battery revision lost all of
    them at once, and lost them *only* under a consumer that sets the LAN-direct
    options. Evidence can only add a camera to the battery set, never remove a
    listed one, so mains cameras keep their optimizations. `powerType` is
    deliberately not read as evidence (it is a field we send, and its neighbour
    `p2pCache` reads 2 on every camera).
- **Model ids are matched consistently by substring.** The plain-RTP (TUTK-framed)
  set was compared for exact equality, so a revision suffix - `LK.IPC.A001513-1`,
  the way `A000088-1` already exists on the DTLS side - read as a standard-SRTP
  camera: ffmpeg then tried to decrypt TUTK frames with the announced fake key and
  the bridge never stripped the TUTK header, giving a session that negotiates and
  delivers nothing decodable. The battery-model list and the `powerType` wire value
  were also re-typed inline in three files; both now derive from one definition, so
  a guard cannot drift out of step with the payload the camera is sent.

- **A waking battery camera gets a fast retry instead of an escalating backoff**
  (the follow-up left open in 0.12.16: "a rapid third consecutive session can
  still hit `-50019` (battery wake-readiness)"). The camera answers `livePlayResp`
  with `-50019` and then sends no media - it was not refusing, it had not finished
  waking - and the SDES keepalive loop could not tell that apart from a degraded
  camera, so the pacer escalated (10 s -> 300 s) on a camera that would have been
  ready seconds later. Under a consumer that re-opens per view (HA idle-releases
  after 120 s), that is the difference between a slow first frame and a live view
  that never fills in.

  The wake signal was also being **discarded**: `sdes_fast_liveplay` is on by
  default and skips the `livePlayResp` wait, so on the SDES path - the only path
  battery cameras use - nothing ever read the code. It is now recorded whenever it
  arrives, whether or not anything is waiting for it.

  The retry reuses the DTLS serve loop's `_retry_policy`, bounded to the peerid
  reuse window so the whole burst re-offers on **one** peerid (a fresh peerid
  registers another camera-side session - the 0.12.16 wedge), then hands back to
  the normal pacer. Scoped to battery cameras: on a mains camera `-50019` is
  transient noise and a no-media session really is degraded. `-50019` still never
  aborts an open - it is benign on its own, per 0.12.15; only the retry *delay*
  keys on it, and only after a session has already failed to deliver media.

  **Validated on hardware** (A001513 under Home Assistant): the camera answers
  `-50019` and the loop now logs `camera not ready (waking, livePlayResp -50019)
  and sent no media - fast retry in 3s [1/3]` and re-offers on the same peerid,
  where before the signal was discarded entirely and the pacer escalated. The
  retry behaves as designed and is bounded.

  It does **not** by itself make that camera's live view fill in: on the fleet it
  was measured against, the camera answers `-50019` and sends no media on every
  attempt of the burst. The remaining cause is upstream of this retry and of
  every knob in this release - the open profile resolves correctly for that
  camera (`battery=True (cloud-reported=True) powerType=2 turn-prealloc=kept
  adaptive=False`), and the identical library and configuration streams the same
  camera from a different host on the same subnet. See
  `tests/test_wake_readiness_retry.py`.

### Notes
- The L2 / battery hardening in this release was measured against a live A001513
  under Home Assistant. The open profile confirms every decision now resolves
  correctly for it (`battery=True (cloud-reported=True) powerType=2
  turn-prealloc=kept adaptive=False`), and a mains SDES camera on the same fleet
  still reports `battery=False powerType=1 turn-prealloc=skipped` - so the
  battery detection change does not misclassify mains cameras or alter the
  `powerType` they are sent. The battery live view that still did not fill in
  when that work was written was **not** a host or network difference, as was
  assumed at the time - it was the SDES answer harvest above, which stopped
  every SDES camera on every host from ever being nominated. With that fixed the
  same A001513 streams in 7.9 s.
- **Battery streaming is not universally fixed.** On the reference fleet one
  A001513 passes in 7.9 s while a second unit of the same model still returns no
  media, handshaking for ~110 s and absent from `arp-scan` throughout: it is
  genuinely asleep rather than mis-negotiating, and nothing in this release
  wakes a camera that will not wake. That is the remaining battery problem, now
  cleanly isolated from the SDES bug that was masking it.

### Added
- **A one-line open profile per camera, at INFO.** Names the decisions that
  determine whether media can arrive at all - model, transport, battery (and
  whether the cloud reported it), `powerType`, whether the TURN pre-allocation was
  kept or skipped, adaptive on/off. This whole failure class (a session that
  negotiates and then delivers nothing) is usually one of these resolving the
  wrong way, and it was otherwise invisible: the handshake logs look identical
  either way. At INFO so a bug report carries it without having to re-enable DEBUG
  and reproduce.

### Changed
- `tests/test_live_stream_param.py`'s regression lock now calls the **real**
  resolver. It previously re-implemented the gate as a local helper and asserted
  against that copy, so the shipped gate was uncovered and the copy was free to
  drift from it - a flag that must stay off was "locked" by a test that could not
  see it.

## [0.12.16]

### Fixed
- **SDES cameras: honour the camera's own "no free session" refusal.** A terminal
  webrtcResp ack (`-50002` max concurrent streams / `-50015`) was recorded for
  both transports but only ever acted on by the DTLS path. On the SDES path the
  camera saying "full" looked like a generic failure, so the keepalive loop
  retried on the short backoff - and every retry minted a new peerid, i.e. yet
  another camera-side session - which is self-sustaining and can wedge a battery
  camera. The SDES branch now raises `AidotCameraBusy` on a terminal ack and the
  SDES keepalive loop backs off for the full release window, matching the DTLS
  loops.
- **SDES keepalive reuses one peerid across its retries** instead of minting a
  fresh one per attempt. A fresh peerid registers a new camera-side session and
  the camera frees old ones only slowly, so mint-per-retry stacks up sessions on
  a failing loop faster than they drain. The loop now holds one peerid across
  retries (mirroring the official app, which resends within one session) and
  rotates to a fresh one only after a session that delivered media or after a
  small reuse cap. The DTLS/mains path is unchanged (different loop; the new
  `reuse_peer_id` kwarg defaults to None).

Measured on an A001513 (L2): two back-to-back live sessions now both stream
h264 1280x960 + PCMA where previously the second in a row failed.

## [0.12.15]

### Fixed
- **A001513 "L2" battery cameras serve live video again.** The `liveStreamParam`
  pre-connect - an AWS-KVS provisioning call made only for battery cameras -
  provisions the camera's session toward KVS, and its media then goes there
  instead of to the SDES bridge: the session negotiates, the bridge binds, and
  no video RTP ever arrives. It was added to cure a `-50019` ("not ready")
  livePlayResp, but `-50019` is benign - mains cameras emit it too and recover
  via ICE - so it addressed a non-bug at the cost of the battery live view. The
  pre-connect is now **off by default**; re-enable it per camera with
  `start_keepalive(live_stream_param=True)` or `AIDOT_LIVESTREAM_PARAM=1`.
  Measured on an A001513: h264 1280x960 + PCMA, stable across a 180 s probe
  series, where before there was no media at all.
- **Battery cameras no longer skip the TURN relay pre-allocation.** A battery
  camera sleeps, is woken through the cloud, and has no LAN IP, so its media
  returns over the relay. The LAN-direct optimization (`sdes_skip_turn` /
  `AIDOT_SDES_SKIP_TURN_PREALLOC`, which Home Assistant's "LAN-direct"
  connection mode enables) would leave it with no return path. Mains SDES
  cameras still honour the option.
- **SDP payload narrowing works for every payload list.** It replaced the
  literal `" 96 97"`, so it silently stopped narrowing once the plain-RTP video
  line grew a third payload (98, the second H.265 variant). It now rewrites
  whatever list the m-line carries and drops the other codecs' `rtpmap`/`fmtp`.
- **An RTSP push no longer dies when audio is unusable.** Push copies every
  input stream, so an audio line that could not be narrowed (its payload type
  was never observed) made the ANNOUNCE fail with `400 Bad Request` and took the
  whole publish down. Push now maps video only in that case, and the serve
  command is built once - after the first-media wait resolves the real payload
  types - so both the narrowing and the push decision see the observed codecs.

## [0.12.14]

### Fixed
- **DTLS cameras serve live video again.** The serve-wait loop's viewer-check
  block ended in an unconditional `break`, so any positive idle window
  (`stream_idle_s` / `AIDOT_STREAM_IDLE_S` > 0) tore down a HEALTHY ffmpeg after
  a single 0.5 s tick and respawned it forever - ffmpeg died at output-open with
  "Immediate exit requested", go2rtc saw 404s or no data, and every DTLS camera
  went dark. `stream_idle_s=0` skips the block entirely, which is why
  never-release configurations kept working and hid the bug. The break now fires
  only on an actual idle release.
- **The A/V mux no longer lets missing audio hold video hostage.** The mux
  declares an AAC stream up front; when no audio packets arrive, libavformat's
  interleave queue (10 s of stream time by default) buffered EVERY video packet,
  so the serve ffmpeg starved at its input probe and never bound its `-listen`
  port. The muxer now runs with `max_interleave_delta=100ms`, so video flows
  whether or not audio ever shows up.
- **A dead serve pipe now ends its mux thread instead of starving the next one.**
  FFmpeg's mpegts muxer surfaces custom-IO write errors lazily (at trailer
  time), so muxing into a dead pipe appeared to succeed forever. A mux thread
  abandoned by the teardown's 2 s join then drained the SHARED packet queues
  into EPIPE, starving the replacement serve (observed live: 17 leaked threads
  per camera). A write failure recorded at the file-object layer now ends the
  thread within one iteration, and the raw pipe is closed before the container
  so the trailer flush fails fast instead of hanging.

## [0.12.13]

### Fixed
- **A dormant camera no longer leaves a dead stream in go2rtc.** Idle-release
  stopped the serve but left the stream registered, pointing at a source that no
  longer existed - so a viewer attaching while the camera slept got a hard
  `connection refused` on the serve port instead of a clean miss. In PUSH mode
  that source was never dialable at all, because the keepalive publishes INTO
  go2rtc rather than serving over HTTP. Both release paths now deregister, and a
  failure to do so cannot break going dormant.
- **A consumer disconnecting is no longer reported as a failure.** ffmpeg returns
  `AVERROR(EPIPE)` = -32 when its output consumer goes away, and a process exit
  status is an unsigned byte, so it surfaces as **224**. That is the normal end of
  a `-listen 1` serve - go2rtc disconnects and ffmpeg exits - but it was logged at
  WARNING every time, which trains the reader to ignore the log. Real failures
  still warn.

## [0.12.12]

### Fixed
- **No video at all, caused by 0.12.10's own viewer check.** The DTLS watchdog
  loops twice a second, and the viewer check added in 0.12.10 sat inside it -
  opening a fresh HTTP session to go2rtc on every tick. That is two requests per
  second per camera, aimed at the very service that also has to serve the video;
  on a small fleet it was enough to stop go2rtc answering at all, so every camera
  went black while the integration still reported them as streaming.

  The answer is now cached for 10s, so the watchdogs can ask on every tick and
  go2rtc is asked at most once per camera per interval. Idle release is measured
  in minutes, so seconds of staleness cost nothing.

## [0.12.11]

### Fixed
- **A go2rtc stream could be registered as its own source.** In push mode the
  keepalive publishes INTO go2rtc, so `_keepalive_rtsp_url` is go2rtc's own
  address for that stream - and registering it as the stream's source made go2rtc
  its own producer. The stream then lists a producer, nothing feeds it, and every
  consumer gets a connection with no media. Observed live: a camera with two
  producers, one of them its own `rtsp://127.0.0.1:8554/aidot_<id>`, answering
  HTTP 200 with a zero-byte frame. Registration is now skipped when it would
  loop - in push mode the publisher already feeds the stream, so there is nothing
  to register.

  Only reachable by a consumer that passes `go2rtc_url` to `start_keepalive`,
  which the Home Assistant integration began doing in 2.9.8 so the viewer-aware
  idle check could work. Anyone on that combination should take this.

## [0.12.10]

### Fixed
- **The DTLS cameras never released either - 0.12.9 only fixed half of it.** The
  DTLS serve loop decided idleness from pipe-progress staleness, which is the same
  unanswerable question in disguise: the pipe only backs up when nothing drains
  the serve socket, and go2rtc drains it forever as the producer. On a fleet that
  is mostly DTLS cameras the 0.12.9 fix therefore changed nothing. Both loops now
  ask who is watching, and both keep the old heuristic as a fallback when nobody
  can answer.
- **The idle check lied in push mode.** With an RTSP push URL the "serve port" is
  go2rtc's *shared* 8554, where every camera's own publisher is connected - so the
  socket check reported a viewer for every camera, forever. It now answers
  "unknown" there instead of a confident wrong "yes".
- **The SRTP key-restart undid two shipped fixes.** It rebuilds the ffmpeg SDP from
  scratch and (a) wrote `RTP/SAVP` with `a=crypto` for models where the bridge
  forwards PLAIN RTP - making ffmpeg fail authentication on every already-decrypted
  packet, so a working stream dropped to zero bytes mid-session - and (b) discarded
  the payload-type narrowing, so an H.265 camera lost all video and with it the
  PAT/PMT and the entire output. The restart now matches the primary SDP on both.
- **A failed stream slot could be lost permanently.** The serve relay was started
  outside the `try` that releases the slot; `Thread.start()` raises `RuntimeError`
  under thread exhaustion, which escaped before the `try` and burned a permit for
  the life of the process, silently shrinking the cap until nothing could stream.
- **Teardown could skip itself.** `join()` on a thread that never started raises,
  replacing the real exception and skipping the ffmpeg terminate and session stop
  that follow - orphaning ffmpeg on its serve port.
- **Background tasks leaked on every failed handshake.** Only a successful session
  cancelled them, so each failed open left an immortal 10s-tick AVIO heartbeat task
  pinning a closed peer-connection graph. A camera that fails repeatedly grew them
  without bound.
- **The cold-start wait was inside the window it waits for.** 45s sat within the
  documented 25-70s battery cold start, so a camera at the slow end still launched
  with no payload types known. Now 75s.

## [0.12.9]

### Fixed
- **Every camera streamed forever after a single view.** The idle-release check
  asked "is a TCP client connected to the serve port?" - but go2rtc attaches to
  that port as the stream's PRODUCER and stays attached for as long as the stream
  is registered, viewer or no viewer. So a peer was always present, the idle
  window never elapsed, and nothing ever went dormant: open one camera and all of
  them keep decrypting indefinitely, holding a concurrency slot each and draining
  battery models. Measured live: five cameras, nobody watching, still producing
  after 7 minutes against a 5 minute idle window.

  Presence is now asked of go2rtc, which is the only component that knows whether
  anyone is actually watching (`consumers`), falling back to the socket check when
  go2rtc is not in use. Unknown still means "do not release", so a host that can
  answer neither keeps today's behaviour.

## [0.12.8]

### Fixed
- **A camera beyond the concurrency cap never streamed at all.** The cap on
  concurrently-active serves (`AIDOT_MAX_CONCURRENT_STREAMS`, default 3) is a
  host-protection guard, but a camera holds its slot for the life of its serve -
  so on an account with more cameras than the cap, the extras did not queue
  politely, they simply never played, and nothing surfaced an error. Confirmed
  live on a fleet with 4 DTLS cameras: the library logged
  `waiting for a stream slot (cap reached)` for the fourth on every attempt, and
  that was exactly the camera that would not play in Home Assistant.

### Added
- `configure_stream_limits(max_streams)`, exported from the package, so a consumer
  that knows its camera count can raise the cap to fit. The cap only ever grows -
  shrinking would strand a camera already holding a slot - and an explicit
  `AIDOT_MAX_CONCURRENT_STREAMS` still wins, since an operator who capped a small
  host would rather cameras took turns than have the host fall over.

## [0.12.7]

### Fixed
- **Camera audio is now reliably present, not a coin flip.** 0.12.6 narrowed the
  audio payload type but could only do so if the payload type was known before the
  serve launched, which made audio intermittent. Measuring when media actually
  arrives showed the assumption behind that was wrong: audio is not late. Video and
  audio payload types arrive **40-70 ms apart** (the camera answers BUNDLE, so both
  share one 5-tuple) - what failed was that a cold session's media does not start
  for ~21 s, and the launch was gated on a 15 s deadline. It expired first, so the
  serve launched with *both* payload types unknown and the audio line kept
  advertising PCMU on a PCMA camera.

  The launch now waits for the session's first media (sized to the documented
  25-70 s cold-start window) rather than to a deadline shorter than the camera's own
  startup, and the audio grace on top is **tightened from 4 s to 1 s**, since it
  only has to absorb 40-70 ms of jitter. Waiting for first media costs no picture
  latency - ffmpeg cannot produce before media exists, and launching earlier only
  binds the wrong depacketizers.

  Verified live: launch decision at +1.72 s with both payload types known, and a
  capture of 1032192 bytes carrying an `h264 1280x960` track and an `aac` track.

## [0.12.6]

### Fixed
- **Camera audio works again, and can no longer cost the video.** Root cause: the
  SDP handed to ffmpeg advertises two payload types per media line
  (`m=video ... 96 97` for H.264/H.265, `m=audio ... 0 8` for PCMU/PCMA) because
  the camera picks one per session. ffmpeg binds each depacketizer to the FIRST
  payload type listed and silently discards the rest. The bridge synthesises PCMA
  (pt 8) while the audio line offers PCMU (pt 0) first, so every audio packet was
  discarded - and because the mpegts mux withholds its PAT/PMT until every mapped
  stream has produced a packet, the consumer received ZERO bytes, losing the video
  along with the audio. That is why enabling audio looked like it broke streaming.

  The existing H.265 fix already narrows the video line this way and was never
  applied to audio; on the TUTK-framed path the video payload type was not
  recorded either, so neither line was being narrowed there. Both payload types
  are now recorded and both lines narrowed, and the narrowing is a tested pure
  function rather than a nested closure.
- **Audio can never take the picture down again.** If the audio payload type
  cannot be characterised before the serve launches, the serve starts video-only
  with a warning instead of mapping a stream that would stall the mux. Verified
  live: with audio enabled the served mpegts now carries an H.264 1280x960 track
  AND an AAC track where it previously delivered nothing - 1.2 MB in a single
  capture, more than the 843 KB the video-only path managed - and on a session
  where no audio arrived in time it served 557 KB of video-only rather than zero.
- **Audio is on by default again**, since it can no longer cost the picture. The
  0.12.5 warning that enabling it would serve no video is removed, being no longer
  true.

### Known limitation
- **Audio is present only when the camera sends some before the serve launches.**
  It gets a short grace on top of the video payload-type wait, deliberately short
  so a camera that never sends audio does not delay the picture. A session that
  misses that window serves video-only until the next ffmpeg restart re-runs the
  wait. Measured across runs on one battery camera: some sessions carried both
  tracks (1.2 MB in a capture), others video-only (282 KB). Making this
  deterministic needs the serve to be upgraded in place once the payload type
  becomes known, which is not in this release.

## [0.12.5]

### Changed
- **Enabling serve audio now says what it costs.** 0.12.4 made audio opt-in
  because mapping it serves no video on these cameras; opting in was still a
  silent trap. The serve now logs a warning naming the symptom and how to turn it
  back off. No behaviour change - and deliberately not a fix: skipping the audio
  mapping when no audio is observed does not help, because sessions that DO
  observe audio fail the same way. The cause is not yet isolated, so the honest
  move is to warn rather than to ship a fix that does not.

## [0.12.4]

### Fixed
- **Camera audio no longer costs the video.** The mpegts mux writes its PAT/PMT
  only once every mapped stream has produced a packet, and `amix` does not emit
  until every one of its inputs has delivered a frame. On a camera that sends no
  PCMA, the AAC encoder therefore never produced, the PMT was never written, and a
  consumer got an accepted connection followed by zero bytes - no video at all,
  even though signaling was healthy and the library had logged first media. The
  continuous silence base was meant to prevent exactly this and does not. Measured
  live on a battery camera: with audio on, 0 bytes across 45 consecutive attach
  attempts; with audio off, 303 KB of 1280x960 H.264 from the same session.
  Serve audio is now opt-in (`sdes_audio` per camera, or
  `AIDOT_SDES_SERVE_AUDIO=1`), because missing audio is a worse experience while
  no video is a broken integration.

## [0.12.3]

### Fixed
- **Live video survives a restart again.** The MQTT password is a rotating cache,
  not account state: the broker issues a new one on every account login and
  allows a single connection, so a stored copy is stale the moment anything else
  logs in (the phone app is enough). It was nonetheless persisted with the rest
  of `login_info`, so a dead credential was reloaded from disk on every start and
  the broker refused it forever (`rc=134`) - which killed WebRTC signaling, and
  therefore live video, while snapshots kept working. It is now runtime-only.
- **A missing MQTT password is fetched on demand, not only at login.** Making the
  password runtime-only exposed the other half of the bug: the fetch had a single
  caller, the full login, and a restart from a stored token never reaches it (the
  proactive refresh takes the refresh-token path). Cameras now request one
  whenever it is absent, coalescing concurrent callers into a single request, with
  a floor between attempts after a refusal. Without it the credential resolver
  fell through to its last resort - the access token as an MQTT password - which
  the broker rejects, so the failure looked like working code.
- **A credential refusal now heals the whole account, not one camera.** The cached
  credential is per device client while the credential itself is per account, so
  a refusal on one camera left every sibling holding the dead password and each
  one burned its own refusal in turn. The account-shared value is now the single
  source of truth, and a cache derived from it is treated as stale once it is
  gone.
- **A refused MQTT client is shut down instead of retrying forever.** It was only
  dropped from the account cache; paho's own retry loop kept re-offering the
  rejected password to the broker for the life of the process, silently, because
  the refusal is reported once. Retiring it also releases callers that would
  otherwise wait out a full timeout on a connection that could never open.
- **The MQTT password no longer reaches storage inside the raw userConfig blob.**
  That response is kept in `login_info` for its client id and is persisted; the
  credential is now stripped out of it.
- **A broker refusal also clears the cached server URL**, so the one response that
  can carry a server-issued password is re-read on the recovery path instead of
  being skipped.

### Added
- `DeviceState` is re-exported from `aidot_cameras.device_client`, so a consumer
  can tell whether a device client's LAN session is authenticated without
  importing `aidot` directly - which for consumers is an undeclared dependency.

## [0.12.2]

### Fixed
- **A rotated MQTT password no longer breaks camera signaling permanently.** The
  broker issues a new MQTT password on every account login and allows one
  connection at a time, so anything else logging in (the phone app is enough)
  invalidates the cached one. The cached copy lives in `login_info`, where it
  short-circuits the credential fetch, so every reconnect reused the dead
  password and the broker refused it forever (`rc=134`) - which silently killed
  WebRTC signaling and therefore live video, while snapshots kept working. A
  credential refusal now clears the cached password and drops the persistent
  client so the next use fetches a fresh one.
- **go2rtc stream registrations no longer leak.** go2rtc answers the register
  call with 400 when it cannot immediately validate the source (a camera that
  has not started producing yet) but still keeps the stream registered. That was
  treated as failure, leaving the pull URL unset - and deregistration was gated
  on that URL, so every such attempt left a dead stream behind with a producer
  nothing was feeding.

## [0.12.1]

### Changed
- **Devices this library cannot build a client for are summarized, not warned
  about individually.** An account with Zigbee sub-devices, remotes or other
  accessories that carry no usable `aesKey` logged one WARNING per device on
  every device-list refresh (21 of them on a real account) for devices that were
  never supported here. Each is now DEBUG, with a single INFO line naming the
  models and counts.

### Documented
- **`docs/UPSTREAM.md` now records that upstream is LAN-only by design**: its
  cloud API is inventory plus auth with no control endpoint, and every setter
  refuses unless the LAN session is authenticated. Includes the read-only broker
  probe evidence showing the cloud carries no bulb state, so consumers do not
  mistake cloud reachability for controllability.

## [0.12.0]

### Changed

- **BREAKING: this package now extends upstream `python-aidot` instead of forking
  it, and its import name is `aidot_cameras`.** Upstream ships as a pinned
  dependency (`python-aidot==0.3.55`) and owns the `aidot` import name again; no
  upstream file is vendored or edited here. Code that imported `aidot` /
  `aidot.camera` from this distribution must import `aidot_cameras` /
  `aidot_cameras.camera` instead. The camera API itself is unchanged.
- **Non-camera devices are handled entirely by upstream.**
  `AidotClient.get_device_client()` is the single dispatch seam: cameras get this
  package's client, and lights, plugs and switches fall through to upstream's own
  `DeviceClient` with none of this package's code in their call graph.
- **Taking a new upstream release is now a dependency bump plus a test run**,
  not a merge. `tests/test_upstream_compat.py` is a seam contract that fails fast
  and names the exact upstream symbol if a release moves something this package
  builds on. See `docs/UPSTREAM.md`.
- The RGBW+CCT `active_color_mode` fix is carried as a narrow, marked override
  applied only to those bulbs while
  `AiDot-Development-Team/python-AiDot#6` is open; it is removed once that merges,
  after which those bulbs also run pure upstream code.

## [0.11.14]

### Fixed
- **RGBW+CCT bulbs no longer report a stale color while resting in white/CCT
  mode.** These bulbs report state as deltas - a color-temperature change carries
  only CCT, a color change carries only RGBW - but the login-sync (getDevAttr)
  returns both the retained RGBW register and CCT together, which is ambiguous.
  The device status now records the active color mode from unambiguous
  single-field deltas and leaves it unchanged on the ambiguous both-present sync,
  so a bulb set to a color temperature is no longer surfaced as its last RGB
  color. Exposed as `DeviceStatusData.active_color_mode` for the Home Assistant
  integration to map to color_temp vs rgbw.

## [0.11.13]

### Fixed
- **The SDES bridge no longer breaks its own stream during a key-restart.** When
  a camera's answer SRTP key differs from the offered key, the SDES ffmpeg bridge
  restarts ffmpeg. The bridge's process-observe loop could see the OLD
  (terminated) process exit during the restart window and break - tearing down
  the bridge, closing the loopback sockets, and starving the freshly restarted
  ffmpeg, which turned a fast key-restart into a 40-60s reconnect and a visible
  stream break. The observe loop now consults the teardown flag (added in
  0.11.12) and does not break on an expected local teardown; it resumes once the
  new process is live, and still breaks promptly on a genuine ffmpeg crash.

### Changed
- **The DTLS serve-open timeout is now tunable.** The per-attempt WebRTC open
  timeout for a served DTLS camera was hard-pinned at 30 s. It is now
  configurable via `AIDOT_DTLS_SERVE_OPEN_TIMEOUT_S` (default 30 at the time;
  raised to 75 in a later release, see below), so
  operators can fail faster on a known-dead camera. A malformed value falls back
  to the default.

## [0.11.12]

### Fixed
- **An idle DTLS camera no longer floods the log or burns CPU.** A DTLS camera
  (model IPC.A000088) that the cloud still reports online but that never answers
  WebRTC was retried indefinitely; each attempt drove the vendored H.264 decoder
  over corrupt frames, emitting one "H264Decoder() failed to decode" WARNING per
  frame (172 in one 11-minute capture) plus a steady stream of `aioice.ice` INFO.
  The serve path no longer feeds that decoder at all - the served H.264 already
  comes from a pre-decode tap and is muxed as a copy, so the decode was pure
  discarded work - and a lightweight keyframe/gap canary at DEBUG replaces it for
  link-health visibility.
- **`aioice.ice` / `aioice.turn` are capped at WARNING instead of INFO.** The
  prior INFO cap could not suppress the flood, which is itself INFO-level ICE
  connectivity-check state transitions; aioice emits nothing at WARNING or above,
  so the flood is silenced with no loss of a real warning. Set the logger level
  explicitly to restore ICE INFO for debugging (the NOTSET-guarded cap respects
  it).
- **The vendored H.264 decode-failure WARNING is rate-limited.** On the live-view
  path, where decode still runs, a corrupt stream no longer emits one WARNING per
  frame; the first passes through and subsequent failures collapse into a
  periodic summary carrying the suppressed count.
- **Expected ffmpeg teardown no longer logs a spurious WARNING.** A
  locally-initiated SDES bridge teardown SIGKILLs an ffmpeg that will not exit on
  a dead UDP input; that signal death (-9) is now logged at DEBUG when it follows
  a local teardown, while genuinely unexpected exits stay at WARNING.

### Changed
- **Retries for a persistently-unreachable idle DTLS camera now back off
  further.** After a threshold of consecutive failed opens (default 5,
  `AIDOT_DTLS_SLOW_PROBE_THRESHOLD`) the retry cadence widens to a slow probe and
  the per-attempt WARNING becomes a periodic summary; a successful open resets it
  immediately. This covers the idle-but-cloud-online case the existing offline
  pause did not.

## [0.11.11]

### Fixed
- **MQTT signaling session now ends promptly on a terminal disconnect.** The
  per-stream MQTT session (`_mqtt_session_sync`) only terminated its receive loop
  on a disconnect that happened *before* the first connect; a drop *after*
  connecting was always treated as transient. So a permanent post-connect
  disconnect - the account's persistent client reclaiming the same clientId
  (rc=142 "session taken over"), revoked credentials, or the broker going away -
  left the loop polling a dead socket until the full duration deadline, silently
  starving the camera of signaling (answer SDP, ICE, renewals). The loop now
  records when a post-connect drop begins, clears it on a successful reconnect,
  and ends the session with a WARNING once the disconnect has persisted past a
  short reconnect grace (`_MQTT_RECONNECT_GRACE`, 20 s) - transient blips still
  ride through paho's auto-reconnect unharmed.

### Changed
- **Removed the self-defeating `aioice` force-DEBUG on the DTLS path.** Every DTLS
  open set the `aioice` logger to DEBUG, which both flooded the log and was
  already neutralized by the package-init cap that holds `aioice.ice` /
  `aioice.turn` at INFO. Dropped it at the source; to debug ICE, set the `aioice`
  logger level explicitly (that overrides the NOTSET-guarded cap).

## [0.11.10]

### Changed
- **Capped the external `aioice` per-packet loggers too.** 0.11.7 capped the
  vendored aiortc RTP loggers, but `aioice` (the ICE/STUN library, a real
  dependency - not vendored) logs every STUN/TURN packet at DEBUG, so an active
  WebRTC connection still flooded the log when `aidot` DEBUG was enabled. On a
  microSD Home Assistant host that log I/O can starve the recorder. `aioice.ice`
  and `aioice.turn` are now capped at INFO by default (explicit user level
  respected); useful ICE connection-state DEBUG still flows.

## [0.11.9]

### Changed
- **A camera that never delivers media no longer spams the log.** When an SDES
  serve completes signaling but no SRTP media ever arrives (NO_MEDIA - e.g. a
  camera whose media never traverses the TURN relay), ffmpeg emits its expected
  "could not find codec parameters / output file is empty" stderr on every serve
  retry. That stderr now logs at debug while no media was received; it stays at
  WARNING when media WAS flowing (a genuine mid-stream ffmpeg error worth
  surfacing).

## [0.11.8]

### Changed
- **A camera that the cloud reports offline no longer drips WARNINGs.** The serve
  and keepalive loops already throttle open retries for a cloud-offline device
  (the offline pause), but still logged each failed probe at WARNING - so a
  dead/unpowered camera produced a steady trickle of "open failed ... (retry ...)"
  warnings. Those open failures now log at DEBUG while the device is explicitly
  cloud-offline; a genuine failure on an online camera still warns.

## [0.11.7]

### Fixed
- **No more blocking file read on the event loop.** The SDES SDP builder read the
  sprop cache from disk (`_inject_sprop` -> `_load_sprop` -> `open()`) as an
  eagerly-evaluated argument to `run_in_executor`, so the blocking `open()` ran on
  the event loop - which Home Assistant flags as "a blocking call ... causing
  stability issues". The read now runs inside the executor at all three SDP-write
  sites.

### Changed
- **Capped the vendored aiortc per-packet loggers.** `aiortc`'s RTP receiver and
  sender log every media packet at DEBUG; enabling DEBUG on the parent `aidot`
  logger to diagnose the integration turned that into thousands of lines per
  second (in one capture, ~99% of all log lines). `aidot._vendor.aiortc.rtcrtp`
  `receiver`/`sender` are now capped at INFO by default (an explicit user level is
  respected), so `aidot` DEBUG stays useful and the diagnostically valuable aiortc
  DEBUG (DTLS, ICE, SCTP/DCEP) still flows.
- **Demoted a benign warning to debug.** "ignoring ASCII-encoded IP ... from
  device dict" is a handled cloud quirk (the camera's LAN IP comes from WebRTC
  signaling, not that field) and is not actionable, so it no longer logs at
  WARNING.

## [0.11.6]

### Fixed
- **A cancelled SDES cold open no longer leaks sockets, a thread and a temp
  file.** Opening an SDES (battery) camera reserves two UDP sockets, starts a
  bridge thread, launches ffmpeg and writes a temp SDP, then hands them to the
  `SdesSession` that owns their teardown. If the 25-70 s handshake was cancelled
  (e.g. Home Assistant abandons a slow cold open) before that hand-off, none of
  it had an owner, so every abandoned attempt leaked two file descriptors, a
  thread and a `/tmp` SDP - eventually `OSError: Too many open files`. The open
  is now split into a wrapper that releases each resource (via an `ExitStack`)
  unless the session was actually returned.
- **Expired-token recovery on event-video and thumbnail fetches.** The cloud
  recording-list and MQTT-URL calls already refreshed the auth token and retried
  once on a `21026` ("please login again") error, but `getEventVideoUrl` and the
  latest-thumbnail fetch did not - so a snapshot or media request that happened
  to land on an expired token failed silently. They now use the same
  refresh-and-retry path.
- **Truncated H.264 parameter sets are dropped instead of cached corrupt.** When
  a STAP-A aggregation packet advertises a NAL longer than the packet itself
  (frame loss or relay truncation), the SPS/PPS parser bounded the slice to the
  packet so a short, corrupt parameter set is no longer cached (which could keep
  a camera showing no video until the cache was cleared).
- **Fire-and-forget client tasks are held by a strong reference.** The ICE-config
  prefetch and the sync `cleanup()` path scheduled work with a bare
  `create_task`; asyncio keeps only a weak reference, so either could be
  garbage-collected mid-flight. They now go through the same `_spawn_bg` helper
  the rest of the library uses.
- **A snapshot taken during a live view no longer interrupts that view.** On the
  default persistent-MQTT transport a second concurrent open on the same camera
  (a snapshot while streaming) reaped the single signaling-drain slot the live
  stream was using, freezing it until the ~30 s watchdog restarted it. Each
  session already reaps its own drain on stop, so ownership is now handed to the
  session on a successful open and the backstop slot is cleared; a concurrent
  open can no longer reap a live session's drain, while a genuinely orphaned
  (cancelled mid-handshake) drain is still released.
- **A transient MQTT broker drop no longer ends a stream's signaling early.** On
  the non-default per-stream transport (`AIDOT_PERSISTENT_MQTT` off) the signaling
  session runs for the whole lifetime of a stream, so a brief broker blip - which
  paho reconnects from automatically - used to tear the stream down. The receive
  loop now ends only on a disconnect that happens before the first successful
  connect; a later drop is left to paho's auto-reconnect, and subscriptions are
  re-established on every connect so the reconnected client is not deaf.

### Changed
- Replaced a non-ASCII token in an internal docstring with its ASCII gloss.

## [0.11.5]

### Added
- **Battery cameras stay awake for the whole live view (app parity).** A battery
  camera's low-power timer returns it to sleep ~25 s after the last cloud
  keep-alive, even mid-view, so a one-shot keep-alive at open let the stream drop
  partway through. A battery-only renew loop now re-issues `setKeepAliveTime`
  every 20 s (inside the 25 s window, so no sleep gap) for the duration of a
  battery stream, matching the official app; mains cameras never sleep and are
  skipped. Validated live on an A001513/L2 (renewals on the 20 s cadence). See
  the battery section of [`docs/CAMERAS.md`](docs/CAMERAS.md).

### Fixed
- **Keep-alive renew loop is single-instance and cleaned up on every exit path.**
  The renew task is battery-gated (mains cameras no longer schedule a throwaway
  no-op task); a re-view within the renew window cancels any still-running loop
  before starting a new one (no orphaned loops left POSTing `setKeepAliveTime`);
  the SDES/DTLS idle-release paths cancel it; and the `async_start_streaming`
  entry point starts it too, so a battery camera streamed via that path is
  renewed as well.

## [0.11.4]

### Changed
- **Lowered the `paho-mqtt` floor from `>=2.0` to `>=1.6.1`.** The MQTT client
  already ran on both paho generations - each `Client()` site falls back when
  `CallbackAPIVersion` is absent, and the callbacks accept a v1 `int` or a v2
  `ReasonCode` - so this only widens what can satisfy the dependency, useful
  where another package pins `paho-mqtt==1.6.1` (e.g. Home Assistant's
  custom-component test tooling). Validated live on 1.6.1: a real camera streams
  end-to-end. 2.x environments are unaffected (pip still resolves the highest).

### Fixed
- **Disconnect reason code is now truthful under paho 1.x.** The signaling MQTT
  client's `on_disconnect` used a fixed 5-arg (v2) signature, so paho 1.x's
  3-arg call landed the reason code in the wrong slot and logged it as `None`.
  It now reads the reason code from whichever position the installed paho passes.

## [0.11.3]

Hardening pass from a broad correctness + security review of the core modules.

### Security
- **MQTT broker password no longer logged.** `getServerUrlConfig`'s
  no-`mqttServerUrl` fallback logged the entire response body (which contains
  `mqttPassword`) at WARNING; it now logs only the non-sensitive key names,
  matching the redaction the adjacent debug log already used.
- **Token cache is written atomically at 0600.** The standalone CLI wrote the
  token file with umask-default perms before `chmod 0600` (a brief
  world-readable window) and truncated the existing file before serializing (a
  serialization failure destroyed the valid token). It now writes to a `0600`
  temp file and `os.replace`s it into place, so perms are never widened and the
  previous token survives any write failure.

### Fixed
- **Corrupt token cache no longer crashes the CLI.** `_make_client` now catches
  a bad/partial token file and falls back to username/password login instead of
  raising an uncaught `json.JSONDecodeError` at startup.
- **DTLS `async_snapshot` honors its bool contract.** Its open call was outside
  the try/except, so a busy-camera open raised out of a method documented to
  return `True`/`False`; it now returns `False` like the SDES branch.
- **SDES restart after an SRTP key change no longer produces a dead stream.**
  The ffmpeg-restart path now updates the shared process holder, so the bridge
  thread does not mistake the restarted ffmpeg for an exited one and starve it.
- **LAN attribute reads fail cleanly.** `async_get_attributes` raises
  `CameraLanError` (not an unguarded `IndexError`) when a camera logs in but
  never answers the attribute query, preserving the cloud-fallback contract.
- **Motion dedup evicts oldest, not arbitrary.** The `_motion_seen` memory
  bound is now insertion-ordered, so trimming keeps the most-recent uids and
  in-window events stay deduplicated.
- **Resource leaks on error paths closed.** Several terminal raises / loop exits
  now release what they held: the connect-per-stream MQTT session thread + its
  broker connection (DTLS media-declined and livePlay=0 refusals in both the
  DTLS and SDES open paths), and the cloud-playback TCP socket (login-failure
  returns and receive-loop exit now tear down via a shared cleanup).

### Changed
- Harmonized the persistent-MQTT `NO_MEDIA` soak figure between README and
  `docs/CAMERAS.md` (`~57% -> ~11-19%` across soaks).

## [0.11.2]

### Fixed
- **A token refresh could crash instead of persisting.** `login_info` is also
  used as the account-shared cache for the persistent-MQTT connection and
  its guarding `asyncio.Lock` (`_get_persistent_mqtt` - one connection per
  account, the default since 2026-06-17). Anything that serialized
  `login_info` directly - this library's own standalone CLI, or a consuming
  integration's config-entry storage - hit `TypeError: Object of type Lock
  is not JSON serializable` once that connection existed, silently failing
  to persist a freshly rotated token. Confirmed live: a standalone
  `aidot-go2rtc` run's token-refresh callback threw exactly this.
  `AidotClient.serializable_login_info()` is a new JSON-safe view (excludes
  the two runtime-only keys) that the CLI's own token cache now uses; any
  other caller persisting `login_info` should switch to it too.

## [0.11.1]

### Fixed
- **Keepalive retries no longer chase cloud-offline cameras.** When an open
  fails and the cloud has explicitly reported the device offline, the
  reconnect loops now hold - re-checking the online flag every 30 s
  (`AIDOT_OFFLINE_RECHECK_S`) and probing one real open only every 600 s
  (`AIDOT_OFFLINE_PROBE_S`) - instead of retrying on the normal backoff
  cadence. Each retry against a dead camera consumed an open-gate slot for
  the full 30 s signaling timeout; observed live (HA 2026.7.1), two unpowered
  A000088s cycling that way pushed a healthy camera's cold open past two
  minutes. Retries resume within one recheck of the device coming back
  online. First attempts are never delayed, and devices whose online state
  was never reported by the cloud are unaffected.

## [0.11.0]

### Fixed
- **Relay-only SDES (battery) cameras stream again.** These cameras (e.g.
  A001513, whose real LAN IP the cloud does not expose) answer with their ICE
  credentials after the initial STUN nomination window and send no connectivity
  probes of their own, so neither the in-window nor the probe-gated deferred
  `USE-CANDIDATE` send ever nominated their relay candidates - no SRTP media
  flowed and the serve failed with *"Could not find codec parameters (h264,
  none)"*. The ungated periodic `USE-CANDIDATE` re-sender now falls back to the
  late-parsed credentials, so relay-only cameras are nominated without needing a
  probe. Verified live on an A001513: 0/2 streaming before, 3/3 after. (#112)
- **`_mqtt_device_cmd` no longer reports success on a refused broker
  connection.** A failed MQTT connection now surfaces as a failure instead of a
  phantom success. Validated live: `setDevAttrReq` toggles return `True` only on
  a real seq-matched camera ACK. (#107)
- **Background stream tasks retrieve and log their exceptions** instead of
  producing *"exception was never retrieved"* warnings. (#107)

### Changed
- **The DTLS 1.0 downgrade is self-scoped to this library's sessions.** The
  OpenSSL minimum-version override for DTLS-1.0 camera firmware now applies only
  to peer connections whose certificate carries the library's tag, so other
  aiortc peer connections in the same process keep the DTLS 1.2 floor. Validated
  live on A000088 (DTLS 1.2) and A001513 (SDES + SCTP datachannel): both connect
  and stream, 0 DTLS errors. (#107)
- **A LAN login that cannot complete with the device's AES key marks the host
  ineligible** and falls back to cloud control (spoofed/broken hosts no longer
  wedge local control). (#107)

### Added
- **Opt-in TLS for `CloudPlaybackSession`** via `use_tls=` (default `False`,
  current plaintext behavior unchanged), with a warn-once when disabled. (#107)

## [0.10.3]

### Fixed
- **Installable under Home Assistant 2026.7 (PyAV 17).** HA 2026.7 pins `av==17`,
  but stock `aiortc` caps `av<17`, so `python-aidot-cameras[webrtc]` was
  unsatisfiable there - Home Assistant reported *"Requirements for aidot not
  found"* and the integration failed to load (confirmed on a live HA 2026.7.1
  box). `aiortc` is now **vendored** at `aidot/_vendor/aiortc` (byte-identical to
  aiortc 1.14.0) so its `av<17` packaging cap no longer gates installation, and
  the `[webrtc]` extra depends on aiortc's own runtime deps with the PyAV ceiling
  widened to `<18`. aiortc runs unchanged on av 17 (verified: import + H.264
  encode round-trip), so streaming behavior is unaffected. Validated under HA
  2026.7.1's exact `package_constraints.txt` (`av==17.0.1`): the previous release
  is *"unsatisfiable"*, this one installs and imports cleanly. Revert to the stock
  `aiortc` dependency once upstream widens the pin.

## [0.10.2]

### Changed
- **Repository re-aligned to a flat `aidot/` layout** (from `src/aidot/`) to match
  the upstream project's paths, and **downstream git ancestry with upstream
  (`AiDot-Development-Team/python-AiDot`) was established**, so future upstream
  changes can be merged directly (`git fetch upstream && git merge upstream/main`).

  Marker release only: **no functional or API change.** The published wheel ships
  the identical `aidot/` package (imports and behaviour are the same as 0.10.1);
  this release exists to record the maintenance/layout milestone in the changelog.

## [0.10.1]

### Fixed
- **Deadlock opening a stream on the SDES->DTLS fallback.** When a camera declared
  SDES but actually required DTLS, the fallback re-entered the *public*
  `async_open_webrtc_stream` while already holding the non-reentrant open-gate
  permit - hanging forever whenever the gate was saturated (two such cameras
  opening at once, or `AIDOT_MAX_CONCURRENT_OPENS=1`). It now calls the ungated
  impl under the permit it already holds.
- **DTLS fingerprint pinning failed open.** With `AIDOT_DTLS_PINNED_FP` set, the
  pin was silently skipped when the camera presented a real (non-empty)
  fingerprint - the check was gated on the empty-fingerprint workaround - and it
  accepted any certificate when the peer cert was missing or the digest raised.
  The pin is now enforced whenever it is set (independent of the workaround) and
  **fails closed**: a missing cert or a fingerprint error fails the handshake.
  Comparison is now colon/whitespace/case-insensitive. Unit tests added.
- **Secrets no longer written to logs.** The login response (access/refresh
  tokens), the userConfig body (MQTT password), and device-list bodies /
  per-device records (device `aesKey`/`password`) were logged on error or at
  DEBUG; they now emit only status codes / redacted identifiers.
- **`async_snapshot` no longer blocks the event loop.** It ran ffmpeg
  synchronously (and a no-timeout ffmpeg on the Pillow-missing path), freezing
  every camera/keepalive/MQTT drain for up to the timeout. It now uses an async
  subprocess with a timeout and offloads the blocking JPEG encode to an executor.

### Security / hardening
- Cap the LAN-control frame body size (an unbounded 32-bit length was a
  memory-exhaustion vector from a hostile/malfunctioning LAN peer).
- Sanitize the cloud-supplied `devid` before using it as the sprop cache
  filename (path-traversal hardening).
- Coerce cloud attribute values defensively so a malformed value can no longer
  crash the status-refresh path.
- Write credential/key files atomically at mode `0600` (no chmod-after-create
  window) and restrict the config directory to `0700`.

### CI
- Gate PyPI publishing on a green test run and run `twine check` before upload,
  so a red build can no longer publish.

## [0.10.0]

### Security
- **CSPRNG for media-keying material.** The SDES/DTLS pre-shared key carried over
  signaling is now generated using the `secrets` module instead of the
  predictable Mersenne-Twister `random`, removing a key-predictability weakness.
- **SDP-rewrite DoS guard.** The serve-port SDP rewrite now validates `m=audio`/
  `m=video` section shape before indexing, so a malformed/truncated SDP can no
  longer crash the rewrite.
- **Credential key separation.** `AIDOT_CRED_KEY_FILE` lets you store the Fernet
  key for encrypted credentials outside the config directory, so the key is no
  longer necessarily co-located with the ciphertext (a warning is emitted when it
  is). Honors `XDG_CONFIG_HOME`; applies to the default credentials path.

### Added
- **Opt-in transport hardening** (all default to prior behavior and emit a
  one-time warning when left permissive):
  - `AIDOT_DTLS_PINNED_FP` - pin the camera's DTLS `sha-256` fingerprint; a
    mismatching certificate fails the handshake instead of being accepted.
  - `AIDOT_PLAYBACK_TLS_VERIFY=1` - require full certificate + hostname
    verification on the TCP playback/live-stream TLS connection.
  - `AIDOT_ALLOW_LAN_SERVE` - acknowledge/silence the warning emitted when
    decrypted media is served on a non-loopback bind.
  - `AIDOT_SDES_HOLEPUNCH_HOST` - override the NAT hole-punch host used when the
    cloud supplies no TURN entry (set empty to disable the hardcoded fallback).
- **Supported-cameras documentation** - a model/transport/power table in
  `docs/CAMERAS.md` (and a short list in the README), covering A000088 (DTLS),
  A001513 (SDES, battery / "L2"), and A001064 (SDES, PTZ).

### Removed
- Dropped the write-only `_last_batch_response` attribute (a dead store with no
  readers).

## [0.9.3]

### Changed
- **The high-port ICE nomination fix is now unconditional.** The A000088/DTLS
  connect path forces USE-CANDIDATE onto the highest remote port (measured
  ~87% connect success versus ~10% without). This was previously gated behind a
  `AIDOT_DISABLE_HIGHPORT_FIX` debug escape hatch; the gate and its environment
  variable have been removed, since disabling the fix only ever degraded connect
  reliability. The override still self-scopes to tagged DTLS connections, so SDES
  cameras and non-camera devices are untouched.

### Documentation
- Decluttered the README environment-variable table down to the knobs most
  worth tuning. The finer-grained internal knobs (audio normalization,
  keyframe/PLI cadence, retry timing, SDES audio, idle release, the sprop cache
  path) now live under a dedicated "Advanced tuning environment variables"
  section in [`docs/CAMERAS.md`](docs/CAMERAS.md).

## [0.9.2]

### Fixed
- **Choppy DTLS camera audio under packet loss.** The DTLS A/V mux timestamped
  audio purely by accumulated decoded-sample count (`a_pts += fr.samples`) and
  discarded the PCMA RTP timestamp it had already captured. The video path locks
  to its 90 kHz RTP timestamps, but audio did not - so any lost audio packet made
  the lost time *vanish* and the remaining samples concatenate, compressing the
  audio timeline. Over a live stream this runs audio progressively ahead of the
  video and forces the player's jitter buffer to resync, heard as choppy audio.
  (A zero-loss lab capture sounded fine, which is why this hid behind earlier
  fixes.) The mux now anchors audio to its RTP clock and conceals a detected gap
  (>= 20 ms) with silence through the resampler - mirroring the video path - so
  audio stays time-locked and lost time becomes a brief honest silence instead of
  permanent A/V drift. Lossless streams are unaffected (the gap is zero, a no-op).
  An offline regression probe that drives the real mux with synthetic loss is at
  `scripts/audio_mux_probe.py`.

## [0.9.1]

Logging and packaging hygiene; no behavioural change to streaming.

### Fixed
- **Swallowed-exception debug logs now identify the camera.** Every
  `_LOGGER.debug("camera %s: swallowed exception", ...)` site across the camera
  modules was filling `%s` with the *function-name literal* instead of a device
  id, so logs read `camera stop: swallowed exception` and never said which
  camera. The 70 sites where a device id is in scope now log
  `camera <id>: swallowed exception in <func>` (via `getattr(self, "device_id",
  "?")` - these are except blocks, so they must never raise); the 35 sites with
  no device id in scope (the `SdesSession`/`WebRTCSession` classes carry none,
  plus module-level functions and non-`self` closures) drop the misleading
  `camera %s` framing and log `swallowed exception in <func>`.

### Changed
- **Core runtime dependencies now have conservative lower bounds**
  (`aiohttp>=3.9`, `cryptography>=42.0`, `pycryptodome>=3.20`, `dacite>=1.8`),
  so a fresh install can't resolve an ancient release. No upper caps - under
  Home Assistant, HA core pins `aiohttp`/`cryptography` itself and a cap would
  fight its resolver.

## [0.9.0]

Observability, connection-speed, and a large internal decomposition. Motivated
by diagnosing a buffering camera down to a marginal Wi-Fi link, then trimming
cold-start latency toward app-parity. All streaming changes were live-validated
on real DTLS and SDES cameras.

### Added
- **`WebRTCSession.get_stats()`** - a best-effort connection-health snapshot: the
  nominated ICE candidate pair (host/srflx/relay/prflx - the relay-vs-direct
  signal) plus inbound RTP packet loss / jitter. Fully guarded against
  aiortc/aioice internal drift.
- **`CameraStatus.wifi_rssi`** - parses the cloud `networkRssi` (dBm) into camera
  status, so a marginal camera link is visible without a packet capture.
- **`scripts/camera_diag.py`** - a maintained on-hardware probe: handshake time,
  time-to-first-frame, per-second decoded-fps timeline + gaps, nominated ICE
  path, RTP health, and Wi-Fi RSSI.

### Changed
- **DTLS fast-liveplay (default on).** Skips the up-to-2s `livePlayResp` wait on
  the DTLS open path (the official app never waits for it; it usually times out),
  while keeping the full ICE/TURN/DTLS handshake - so remote/relay viewing is
  unaffected, unlike the broader `fast_connect`. ~2s off a cold LAN open
  (12.8s->10.7s measured). Disable via `AIDOT_DTLS_FAST_LIVEPLAY=0` or per-camera
  `_dtls_fast_liveplay_opt`.
- **HTTP ICE config is cached** until just before its server-provided `ttl`
  (capped at 1h), saving the ~2s `iceConfig` fetch on a re-open after the warm
  session lapses. Honoring the explicit ttl guarantees no expired TURN
  credentials are reused.
- **Stall-triggered keyframe (PLI)** on the DTLS serve loop: a one-shot PLI when
  muxed frames stall (a dropped GOP on a jittery link), re-armed only when frames
  resume so a no-consumer freeze can't spam the camera. `AIDOT_STALL_PLI_S`.
- **Offline-device LAN errors downgraded to debug.** Connect-failed / read-status
  / unresponsive-keepalive messages on the light control channel are expected for
  an offline/powered-off/stale-IP device (the reconnect chain retries and
  availability is reflected in entity state), so they no longer log at
  ERROR/WARNING.

### Internal
- **`camera/client.py` decomposed 10,575 -> 3,646 lines (-65%).** The two
  ~3.5k-line stream-open state machines moved to mixin modules
  (`webrtc_open.py`, `sdes_open.py`) that `CameraMixin` inherits - behaviour-
  preserving (each method body byte-identical to the original), validated by
  ruff, the full suite, and live DTLS + SDES streams.
- **aioice compatibility guard** (`test_aioice_compat.py`) + an `aioice>=0.9,<0.12`
  pin: the high-port nomination patch and stream diagnostics read private aioice
  internals, so a breaking bump now fails loudly instead of silently degrading.

## [0.8.0]

Milestone release. The cloud TURN relay path is now empirically validated for a
genuinely-remote client, and the default-on persistent-MQTT and SDES-teardown
paths are hardened against the executor-thread leaks and silent command drops
found in a pre-release review.

### Fixed
- **Persistent-MQTT stream drain no longer leaks an executor thread.** The drain
  blocks an executor thread on `outgoing_q.get` until a `None` sentinel arrives.
  Cancelling the drain future (the previous teardown behaviour, 0.7.36) cannot
  interrupt that blocked thread, so a stream open cancelled mid-handshake - or a
  second open that replaced a prior one without an intervening
  `async_stop_streaming` - left the thread (and its handler on the shared
  connection) pinned forever, eventually exhausting the shared default
  `ThreadPoolExecutor`. Teardown and every new open now reap via
  `_reap_stream_drain`, which pushes the `outgoing_q` sentinel to release the
  thread before cancelling, and tracks the queue so a replacing open reaps the
  prior drain too.
- **Persistent-MQTT command/attribute requests fall back to a per-op connect.**
  When the persistent connection is momentarily down, `request()` returns an empty
  result with an error status; the command path previously treated that as a
  successful fire-and-forget send, silently dropping e.g. a PTZ or `setDevAttr`
  command. It now falls back to a fresh `_mqtt_session` connect (matching the
  `pm is None` path), so a transient outage degrades gracefully instead of losing
  the command or returning stale "no attributes".
- **`_request_sync` no longer raises on a concurrent `close()`.** It snapshots
  `self._client` under the lock and guards the publish, so a shutdown/reload
  nulling the client (or a paho publish error) returns an error tuple rather than
  letting an `AttributeError` escape `request()`.
- **Exactly one persistent connection per account under concurrency.**
  `_get_persistent_mqtt` now serializes get-or-create behind a per-account
  `asyncio.Lock`; the prior double-checked re-check could still let two concurrent
  first-callers each build a `_PersistentMqtt`, colliding on the single authorized
  client_id.
- **SDES ffmpeg teardown reaps the killed child and frees the stderr reader.** On
  the `kill()` path `SdesSession.stop()` now `wait()`s to reap the SIGKILL'd child
  (a raw `Popen` has no asyncio child-watcher, so it otherwise lingered as a zombie
  under reconnect churn), and on a stderr-read timeout it closes the pipe so the
  executor thread blocked in `stderr.read()` on a wedged ffmpeg is released instead
  of leaked.
- **Removed a duplicate `CONF_LOGIN_INFO` definition** in `const.py` (a dead
  `"login_info"` shadowed by `"loginInfo"`); no behaviour change - the effective
  value was always `"loginInfo"`, which the v1.1.3 login_info migration expects.

### Validated
- **Cloud TURN relay delivers media to a genuinely-remote client.** Verified from
  an off-site host on a different public IP: with only the relay candidate offered
  (host/srflx stripped), the camera delivered media through the cloud TURN relay
  (`nominated local=relay`), confirming the relay-default connection mode
  empirically rather than by app-parity inference alone.

## [0.7.36]

### Fixed
- **Orphaned persistent-MQTT stream drain is reaped on teardown.** When a stream
  open is cancelled before a `WebRTCSession` takes ownership of the persistent-MQTT
  drain (the session normally stops it via the `outgoing_q` sentinel), the drain
  would block on `outgoing_q.get` indefinitely with its handler still registered
  on the shared connection. It's now tracked and cancelled in
  `async_stop_streaming` (its `finally` removes the handler), so repeated
  cancel-during-open no longer accumulates drains/handlers. (#74)

## [0.7.35]

### Added
- **Per-camera served-audio gain (`start_keepalive(sdes_audio_gain_db=...)`).**
  The SDES served-audio gain (default `-8` dB) can now be set per camera by the
  caller, in addition to the `AIDOT_SDES_AUDIO_GAIN_DB` env - so a Home Assistant
  install (which can't set env vars) can expose it as an option. New
  `_resolve_sdes_audio_gain_db` resolver (opt wins over env; bad value falls back
  to the default). (#73)

## [0.7.34]

### Changed
- **SDES (battery) camera audio is now ON by default (`AIDOT_SDES_SERVE_AUDIO`).**
  Matching the official app, the SDES serve includes audio. A continuous
  `anullsrc` silence base is `amix`'d under the camera PCMA so the AAC encoder is
  fed from t=0 and the mpegts PMT writes promptly; any gaps are filled with
  silence, so audio from battery cameras streams smoothly. New
  `_resolve_sdes_serve_audio` resolver (per-camera `sdes_audio` opt wins over the
  `AIDOT_SDES_SERVE_AUDIO` env; falsy `{0,false,no,off}` disables). File recording
  (snapshots, diagnostics) is unaffected - always a plain `-c copy`. Soak-validated
  across the battery fleet (video + audio on every open). `AIDOT_SDES_AUDIO_GAIN_DB`
  (default `-8`) trims the hot mic. (#72)

## [0.7.33]

### Fixed
- **SDES teardown no longer hangs on a wedged ffmpeg.** `SdesSession.stop()` read
  ffmpeg's drained stderr with a blocking `proc.stderr.read()` on the event loop;
  if the killed ffmpeg hadn't fully exited (zombie / stuck in uninterruptible I/O
  - the no-media degradation case), the read never reached EOF and hung the whole
  teardown, wedging `async_cleanup` / `async_stop_streaming` / `close()`. It now
  runs in the executor under a 2 s timeout, so a wedged ffmpeg can't stall the
  close. (#71)
- **Cameras no longer hammer the light-protocol TCP:10000 login.** That control
  channel is lights-only - cameras use the separate `CameraLanClient` for local
  control and get their LAN IP from WebRTC signaling. When a discovered IP slipped
  the `_is_camera` gate, `async_login` would log in to a port the camera doesn't
  serve, fail with `login read status error 0 bytes read`, and re-fire every
  broadcast tick. Cameras are now excluded at `async_login` (the single chokepoint
  for the discovery and reconnect-chain paths), and `update_ip_address` is
  throttled to the same 30 s window the reconnect chain uses. Lights are
  unaffected. (#71)

## [0.7.32]

### Changed
- **SDES fast-liveplay is now ON by default (`AIDOT_SDES_FAST_LIVEPLAY`).** The
  official app never waits for/parses `livePlayResp` - it fires `livePlayReq` and
  goes straight to the WebRTC offer/ICE. We now match that by default (~4.5 s
  faster SDES cold start) instead of blocking on the echo/ack. Role-reversal
  models (`_NO_FAST_LIVEPLAY_MODELS`, e.g. A001064) remain hard-excluded for
  correctness. Disable via `AIDOT_SDES_FAST_LIVEPLAY` in `{0,false,no,off}` or
  `_sdes_fast_liveplay_opt=False`. With persistent-MQTT-by-default this brings the
  SDES signaling path to app-parity. (#70)

## [0.7.31]

### Fixed
- **Two-way talk now releases the camera speaker on teardown, so the next talk
  session isn't blocked.** Previously the DTLS `stop()` closed the PeerConnection
  without sending SPEAKERSTOP when talk was active (stall/error/`async_speak`
  paths), and even the clean path closed the transport immediately after
  SPEAKERSTOP without letting it flush - leaving the camera's speaker/talk channel
  bound to the dead session, so the app's (or HA's) next push-to-talk got `851`
  "mic occupied". Now: DTLS `stop()` sends SPEAKERSTOP(849), idles the track, and
  waits a short flush window before closing the PC whenever talk was active
  (idempotent); SDES `stop()` additionally settles after the bridge sends
  SPEAKERSTOP so the camera processes the release over the still-live SCTP before
  teardown. (#69)

## [0.7.30]

### Changed
- **Persistent MQTT connection reuse is now ON by default
  (`AIDOT_PERSISTENT_MQTT`).** This is exactly how the official app behaves - one
  persistent connection per login session for commands, attributes, and stream
  signaling - and the live soak validated it cuts SDES `NO_MEDIA` from ~57% to
  ~19% with no regression (battery cameras roughly doubled their media-delivery
  rate). It is also safer than connect-per-op, which can collide on the single
  authorized client_id. Disable with `AIDOT_PERSISTENT_MQTT` in `{0,false,no,off}`
  or per-camera `_persistent_mqtt_opt=False` (the explicit opt always wins). No
  behaviour change for callers that already set the flag. (#68)

## [0.7.29]

### Changed
- **Persistent MQTT now also carries the stream-open signaling
  (`AIDOT_PERSISTENT_MQTT`) - Phase 2.** When enabled, the WebRTC stream open no
  longer spins up its own connect-per-stream MQTT session; it subscribes and
  registers its handler on the SAME account-level persistent connection that
  commands/attributes use (the stream's `mqtt_cid` IS the authorized
  `mqttClientId`, so it is literally the same connection), drains its outgoing
  queue through it, and does NOT tear the connection down on stop - matching the
  app, which keeps one connection for everything. This removes the per-open
  connect churn that was rate-limiting the cloud account.
  **Soak-validated (live, 7-camera round-robin):** SDES `NO_MEDIA` dropped from
  **57% -> 11%** (n=63 -> n=28) and the connect RuntimeErrors went 6 -> ~0, with no
  per-camera regression - including the previously-worst battery camera going
  from ~15% to ~71% media delivery. The flag is still opt-in (default off);
  `_PersistentMqtt` gained `add_handler`/`remove_handler`/`publish`/`subscribe`
  for the long-lived stream consumer. (#67)

## [0.7.28]

### Added
- **Persistent MQTT connection reuse for commands + attributes
  (`AIDOT_PERSISTENT_MQTT`, opt-in, default off) - Phase 1.** Historically every
  device command (PTZ/settings) and every attribute fetch opened and tore down its
  own cloud MQTT WebSocket; the official app instead keeps ONE persistent
  connection per login session (LDSBaseMqttServiceImpl) and reuses it for
  everything. When enabled, the new `_PersistentMqtt` holds one account-level
  connection (the broker binds auth to the single authorized client_id, so there
  can only be one), subscribes once, replays subscriptions on reconnect, and routes
  `_mqtt_device_cmd` + `async_get_camera_attributes` through it - cutting the
  per-command and per-5-min-attribute-poll connect churn that can trip cloud
  rate-limiting across multiple cameras. The stream-open signaling path is
  unchanged (it uses per-session client_ids) and is a later phase. Connection is
  closed on `AidotClient.async_close`. Validated live: a real device reply
  (`lowPowerActiveStateResp`) collected through a single shared connection
  (`connects=1`); per-op fallback retained when off. (#66)

## [0.7.27]

### Added
- **Adaptive fast-with-fallback for SDES (`AIDOT_SDES_ADAPTIVE`, opt-in, default
  off).** When enabled, the SDES keepalive loop tries the fast path first (skip the
  livePlay waits + TURN relay pre-allocation, with a short 45 s open timeout / 40 s
  media grace) and, if that attempt delivers no media, falls back to the full,
  patient relay path for the rest of the loop. This makes a fast connect safe
  regardless of camera reachability: a LAN-direct camera gets the fast connect; a
  strict-NAT / non-LAN camera loses one fast attempt then connects via the relay. A
  **per-device cache** (`_fast_path_unavailable`) latches a camera that failed the
  fast path so later views skip straight to the full path - bounding the
  fast-timeout penalty to once per camera per session. Role-reversal models keep
  their `sdes_fast_liveplay` exclusion. Enable with `AIDOT_SDES_ADAPTIVE=1` or
  `start_keepalive(sdes_adaptive=True)`. **Default off pending real-world
  fast-failure-rate data** - a fast *failure* costs ~40 s (the grace) before
  fallback while success saves ~7 s, so the failure rate must be characterised on
  real fleets before this becomes a default. Live-validated on the dev-box LAN:
  fast success on mains A001064 (first-media 16.1 s) and battery A001513 (9.96 s)
  with 0 false fallbacks / 0 churn, and the fallback confirmed delivering media
  (11 s) when a fast attempt failed. (#65)

## [0.7.26]

### Added
- **`AIDOT_SDES_SKIP_TURN_PREALLOC` (experimental, opt-in, default off):** skips
  the blocking TURN relay pre-allocation on the SDES path for LAN-direct cameras.
  Before building the offer the SDES path does two synchronous RFC-5766 Allocate
  round-trips (audio + video) to the cloud TURN server so the offer can carry a
  relay address - but on a LAN the camera's host candidate wins and that relay is
  never used. Measured live, the pre-allocation costs ~2-3 s normally and **~4 s
  when the Allocate times out** (which it does from networks that can't reach the
  TURN server), all for `allocated=0`. Skipping it removes that dead wait. The
  cost is now always instrumented (`signaling-wait[...] sdes-turn-prealloc
  elapsed=...`), and `_fast_connect` is unchanged (still force-off for SDES) - this
  flag skips *only* the relay pre-allocation, leaving the SCTP-arming handshake
  intact. Validated live on A001513 (skip on: 9.8 MB over a 130 s hold, 0 SCTP
  churn, healthy heartbeats throughout). Per-camera `sdes_skip_turn` (via
  `start_keepalive`) or the env var; off by default pending a broader soak. (#64)

## [0.7.25]

### Fixed
- **livePlayResp was never matched, so its wait always timed out.** The handler
  matched the response on `devId`, but the camera's livePlayResp payload carries
  no `devId` - it echoes back our exact `peerid`. The wait therefore always ran
  to its full timeout (and the camera's reject `code` was never read). The match
  now keys on the echoed `peerid` (falling back to `devId`), so the wait returns
  the instant the response arrives (live: `elapsed=0ms arrived=True`).
- **Spurious aborts on transient/unknown livePlay codes.** With the response now
  actually parsed, the previously-dead reject path could fire on any non-OK code
  - including `-50019` ("not ready"), which battery cameras emit routinely and
  recover from via ICE. All three reject sites (one SDES, two DTLS) now fast-fail
  *only* on an unambiguous refusal (`livePlay=0`); other non-OK codes (incl.
  `-50019`) are logged as transient and the handshake proceeds. Validated live:
  A001513 SDES (1.67 MB) and A000088 DTLS (frames received) both stream. (#61)

## [0.7.24]

### Fixed
- **SDES fast-liveplay degraded the A001064 (role-reversal PTZ) camera and is now
  excluded from it.** That model's handshake has the camera echo our offer back
  as its own webrtcReq before doing ICE, so it must be armed *before* our
  webrtcReq - and the flag sends webrtcReq ~4.5 s earlier, which dropped its media
  reliability (a live A/B showed 2/2 media with the flag off vs 1/2 with it on;
  the flag's soak validation covered only the A001513 battery cameras). The flag
  now never applies to role-reversal models (`_NO_FAST_LIVEPLAY_MODELS`,
  currently `LK.IPC.A001064`) regardless of the option/env - they keep the full
  livePlay waits. A001513 cameras still get the ~4.5 s saving. (#60)

## [0.7.23]

### Changed
- **SDES fast-liveplay (`AIDOT_SDES_FAST_LIVEPLAY` / `sdes_fast_liveplay`) is now
  validated in soak** and relabelled from "experimental/unvalidated, may
  destabilise" to **validated (opt-in, default off)**. A 3-hour live soak - 15
  SDES opens across battery cameras, the flag engaging on every one, **0 churn /
  0 fail**, with the ~4.5 s signaling saving holding throughout - confirmed it
  doesn't break the handshake or cause near-term churn (it keeps the full
  ICE/TURN/SCTP handshake; only the always-timing-out echo/livePlayResp acks are
  shortened). **Kept off by default** pending broader multi-day use: per-open and
  near-term stability are proven, long-haul sustained stability is not yet.
  Docs/labels only - no behaviour change. (#59)

## [0.7.22]

### Fixed
- **The experimental SDES fast-liveplay flag (0.7.21) was dead code for SDES
  cameras** - its gate lived inside the DTLS-only `if not use_sdes:` block, so it
  never ran for the SDES cameras it targets (explaining the earlier "no effect").
  Moved the gate into the SDES open path where the SDES livePlay waits actually
  live, so it now engages.

### Changed (experimental)
- **`AIDOT_SDES_FAST_LIVEPLAY` now shortens the always-timing-out SDES signaling,
  not just the livePlayResp wait.** Instrumentation (see below) showed that for
  the SDES cameras measured, both the livePlayReq-echo wait (5 s) and the
  livePlayResp wait (1 s) **always time out** (echo/resp never arrive) yet
  streaming succeeds - ~6 s of dead padding. With the flag on, the echo wait is
  capped at 1.5 s and the livePlayResp wait is skipped: **~6 s -> ~1.5 s of
  signaling (a deterministic ~4.5 s saving)**, with the full ICE/TURN/SCTP
  handshake untouched. Still EXPERIMENTAL/off by default - stability over a real
  soak is unverified; enable to test and watch for SDES session churn.

### Added
- **`signaling-wait[<device>] <name> elapsed=<ms>` instrumentation** for the SDES
  (and DTLS) livePlay/iceConfig waits, so the actual cost of each wait is
  measurable from the logs (the `sdes_soak_monitor.py` validation tool reads
  these alongside the `cold-start[...]` markers). (#57)

## [0.7.21]

### Added (experimental)
- **`AIDOT_SDES_FAST_LIVEPLAY` / `start_keepalive(sdes_fast_liveplay=...)`** - an
  **experimental, unvalidated** opt-in that skips *only* the ~2 s `livePlayResp`
  blocking wait for SDES cameras, keeping the full ICE/TURN/SCTP handshake (the
  part whose skipping destabilises SDES - which is why full `fast_connect` stays
  forced off for SDES). Theory: shaves ~2 s off the SDES cold start without the
  SCTP churn that full fast-connect causes. **Off by default.** A clean synthetic
  A/B was not achievable (SDES cameras degrade on rapid reconnects and the
  available test cameras are battery / role-reversal), so this needs a real-world
  soak before any default change - **may destabilise SDES; enable at your own
  risk and watch for session churn.** (#55)

## [0.7.20]

### Fixed
- **Cold-start instrumentation now covers the SDES `webrtcReq`.** The SDES open
  has its own `webrtcReq` publish point that the 0.7.19 markers missed, so SDES
  cameras logged `first-media`/`serving` but not `webrtcReq`. Added
  `cold-start[<device>] webrtcReq (sdes) +<ms>` so the SDES cold-start timeline
  is complete.

## [0.7.19]

### Added
- **Cold-start instrumentation.** `_cold_phase()` logs greppable
  `cold-start[<device>] <phase> +<ms>` markers (webrtcReq -> first-media ->
  serving) on both serve paths, so a cold connect's timeline is measurable
  without a debugger. Best-effort: never raises, no-op when no open is in flight.
- **Warm-hold option.** `start_keepalive(stream_idle_s=...)` overrides
  `AIDOT_STREAM_IDLE_S` (default 120 s); `<= 0` keeps the warm WebRTC session
  forever so re-views are instant - intended for mains cameras (it holds a
  concurrent-stream slot + continuous decrypt for the camera's lifetime, so stay
  within `AIDOT_MAX_CONCURRENT_STREAMS`, default 3). Default behaviour unchanged.

### Changed
- **Denser SDES startup PLI burst** so the first decodable keyframe arrives
  sooner on a cold open: keyframe requests now ramp 0 / 1.5 / 3.5 / 6.5 s then
  the same 30 s safety PLI (was 3 PLIs at a flat 5 s -> first IDR up to ~10 s).
  Tunable/revertable via `AIDOT_SDES_PLI_GAPS`. (#52)

## [0.7.18]

### Fixed
- **Cold-start blank video: the first view of an idle camera (or the first view
  after an HA restart) could fail to load.** go2rtc pulls the library's local
  `ffmpeg -f mpegts -listen 1` socket before ffmpeg has bound it - ffmpeg only
  opens its `-listen` output after probing input, which needs the ~16-25 s WebRTC
  handshake to deliver the first frames. go2rtc hit `ECONNREFUSED`, retried for
  ~200 ms, then gave up, so the card stayed blank until a second attempt. The
  library now holds the public serve port for the whole session via a small relay
  (`_ServeRelay`) and proxies to ffmpeg on an internal port: an early pull
  connects and waits instead of being refused, and the public listener survives
  ffmpeg restarts (go2rtc reconnects). Wired into both serve paths (DTLS + SDES).
  Default on; disable with `AIDOT_SERVE_RELAY=0` or `start_keepalive(
  serve_relay=False)`. Falls back to serving ffmpeg directly on the public port
  if the relay bind fails, so a port clash never breaks streaming.
  Live-validated on an A001513 (SDES) camera. (#50, fixes #49)

## [0.7.17]

### Internal
- Consolidated reconnect pacing behind a single `ReconnectPacer` (in
  `camera/protocol.py`) wired into all three reconnect loops (SDES keepalive,
  JPEG streaming, DTLS serve), replacing per-loop attempt-counter bookkeeping
  with one escalate/reset policy. The open-fail and end-of-session delays are
  unchanged; this is a behavior-preserving refactor with unit coverage for the
  pacer's escalate/reset transitions.
- Deduplicated the cloud IPC POST path into `_async_post_ok()` and the owner-id
  fallback into `_owner_id()`, shared by the wake and `liveStreamParam` calls.
- Promoted the `liveStreamParam` gate to a `live_stream_param` keyword on
  `start_keepalive` (still falling back to `AIDOT_LIVESTREAM_PARAM`). (#47)

## [0.7.16]

### Documentation
- Documented the `AIDOT_LIVESTREAM_PARAM` environment variable in the README's
  environment-variable reference - the knob added in 0.7.15 to gate the
  `liveStreamParam` cloud pre-connect that provisions battery cameras (set `0` to
  disable). No code changes. (#45)

## [0.7.15]

### Fixed
- **Battery cameras (A001513/A001108/A001360, e.g. the L2 models) produced no live
  media.** They rejected every MQTT `livePlayReq` with code `-50019` ("not ready")
  and never ran ICE - even fresh-rebooted, app-closed, and uncontended - while
  mains cameras of the same model streamed fine. Root cause: the official app
  performs a cloud pre-connect the library skipped (`KVSPreConnectStrategy.
  fetchKvsParams` -> `POST /api/ipc/liveStream/liveStreamParam`) that provisions the
  live-stream session and brings the camera online before signaling. The library
  now makes that call for battery cameras at the start of the open path; the
  existing MQTT/SDES signaling then succeeds and decrypted RTP flows. Best-effort,
  gated on `is_battery_camera` (mains/DTLS unaffected), disable via
  `AIDOT_LIVESTREAM_PARAM=0`. (#43)

> Validated live on an A001513 battery camera: stream opens in ~16s and media flows
> for the full session; previously persistent `-50019` / zero media. 5 unit tests
> lock the request shape.

## [0.7.14]

### Changed
- **Jittered reconnect backoff** (`next_backoff` in `camera/protocol.py`): the SDES
  keepalive, JPEG streaming, and DTLS serve loops now use equal-jitter exponential
  backoff (with a hard floor at each loop's existing minimum) instead of a lockstep
  `delay *= 2`. Randomized spread stops a degraded camera - or a fleet reconnecting
  at once - from synchronizing into reconnect storms / cloud rate-limiting. The
  loops also escalate backoff only when a session opens but never delivers media
  (the camera-degradation case) and reset after a session that streamed; the
  decrypted-RTP liveness watchdog still drives *when* to restart. (#41)

> 7 new unit tests (`tests/test_backoff.py`). Validated live: all three DTLS
> cameras and a mains SDES camera re-establish through the rewired loops.

## [0.7.13]

### Fixed
- **SDES H.265 streaming recorded 0-byte video** (#39): SDES cameras stream H.264
  (pt=96) *or* H.265 (pt=97), varying per session, but the generated SDP listed
  both (`m=video ... 96 97`) - so ffmpeg bound its depacketizer to the first
  payload type (H.264) and silently dropped the camera's H.265 packets. The
  bridge now records the camera's actual video payload type on the first video
  RTP packet and narrows the ffmpeg SDP to that single codec before launch
  (falling back to the dual-codec SDP if no video is observed). This fixes the
  ffmpeg-fallback path for installs without go2rtc; go2rtc handles H.265 natively
  on the preferred path (0.7.12, #37).

> Validated live against a real SDES (A001513) camera: ~490 KB recorded on the
> first attempt with the camera answering H.265.

## [0.7.12]

### Added
- **Prefer-go2rtc serve with ffmpeg fallback** (`aidot/camera/go2rtc.py`): when a
  go2rtc server is reachable, the camera's local serve URL is registered as a
  go2rtc stream so go2rtc handles low-latency WebRTC delivery and native
  H.264/H.265 depacketization; when go2rtc is absent the existing ffmpeg serve
  (e.g. Home Assistant HLS) is used unchanged. `start_keepalive(go2rtc_url=...)`
  registers the stream, `stream_rtsp_url` prefers the go2rtc pull URL, and the
  stream is deregistered on stop. Best-effort throughout - go2rtc errors never
  break the fallback path. (#37)
- `scripts/go2rtc_serve.py`: dev harness that drives the go2rtc serve path
  without Home Assistant.

### Fixed
- **SDES streaming no-media on late ICE nomination**: a late USE-CANDIDATE now
  nominates both the audio *and* video sockets (previously only one), so video
  RTP reaches the bridge. Validated live (5.5 MB recording). (#36)

### Changed
- Finished decomposing the monolithic `camera/client.py` into focused modules
  (data models + TUTK session, playback/WebRTC sessions, SDES session,
  device-control setter mixin, stateless protocol helpers, SDP transforms).
  Behavior-preserving: all existing imports keep working via re-exports. (#29-#35)

> Validated live end-to-end through a real go2rtc server (camera -> library serve
> -> go2rtc -> ffprobe: H.264 1280x720 + AAC) in addition to the mocked unit suite
> (`tests/test_go2rtc.py`, 8 cases).

## [0.7.11]

### Changed
- Began splitting the monolithic `camera/client.py`: wire/protocol constants now
  live in `aidot/camera/constants.py` and are re-imported into `client.py`
  (behavior-preserving; all existing imports keep working).
- Renamed the worst cryptic private STUN/TURN helper closures for readability
  (`_mi_ta` -> `_stun_message_integrity`, `_br_a`/`_si_a` -> `_build_stun_attr`,
  `_rr_accept_cam_cert` -> `_accept_camera_cert`). No behavior change.

### Fixed
- `GETSTREAMCTRL_CMD` is re-exported from `aidot.camera.client` again (it is the
  public pair of `SETSTREAMCTRL_CMD`); the constants extraction had dropped it.
- Corrected a debug-log function-name label that the rename pass had rewritten.

### Added
- `scripts/smoke_stream.py`: manual on-hardware smoke test that logs in,
  enumerates cameras, and briefly streams them (DTLS + SDES paths), reporting
  frames/recorded bytes per camera.

### Internal
- Moved `cleanup-branches.sh` into `scripts/`.

> Validated live against real cameras (DTLS A000088 and SDES A001064) in addition
> to the mocked unit suite.

## [0.7.10]

### Added
- PEP 561 `py.typed` marker so consumers' type checkers use the library's hints.
- README "Environment variables" reference documenting every `AIDOT_*` knob.
- Non-blocking `mypy` and coverage reporting in CI.

### Changed
- `camera/client.py`: added diagnosable `debug(..., exc_info=True)` logging to 93
  previously-silent exception handlers; proactive ffmpeg-presence guards with
  actionable errors; `XDG_CONFIG_HOME` support for the sprop cache.
- `credentials.py` honors `XDG_CONFIG_HOME`; `discover.py` resolves network tools
  via `PATH` and degrades gracefully instead of raising.
- Translated remaining non-English source comments to English; added docstrings
  to the public `DeviceClient` / `AidotClient` / `Discover` APIs.
- Modernized tooling: ruff-based pre-commit (replacing a stale 2019 config) and
  `ruff check` in CI.

### Fixed
- Corrected the distribution name / repository URLs in the README install
  commands and project metadata.
