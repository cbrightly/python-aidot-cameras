# Protocol inventory: what the app and the cameras say to each other

An inventory of every message between the official app and the cameras that
the decompiled app (the one `APP-PARITY-STATUS.md` cites) can send or handle,
against what this library and the Home Assistant integration implement. Its
purpose is to make "did we miss anything" a list to read rather than a
feeling. Each row says: implemented, not implemented (with why, or "not yet"),
or deliberately skipped.

Status words: **yes** (implemented and live-tested), **partial**, **no**
(not implemented, worth considering), **skip** (not worth implementing, reason
given), **n/a** (not camera-related).

The app has two transports to a camera: the WebRTC data channel (what this
library speaks) and TUTK P2P (`LdsTutkChannel`), which carries the same
control commands with a different framing. Everything below is the WebRTC
side unless marked.

## 1. Cloud signalling over MQTT (`iot/v1/...` topics)

Messages the app's IPC service sends or handles, by method name.

| Method | Direction | Purpose | Status |
|---|---|---|---|
| `livePlayReq` / `livePlayResp` | app -> camera | sent ahead of the offer; `-50019` = no session under that peer id yet, the usual answer of an awake SDES camera | yes |
| `webrtcReq` / `webrtcResp` | app <-> camera | SDP offer and answer | yes |
| `iceCandidateReq` | both | trickled ICE candidates | yes |
| `getIceConfigReq` / `Resp` | app -> cloud | STUN/TURN servers | yes |
| `lowPowerActiveStateReq` / `Resp` | app -> camera | wake a battery camera (`DeviceWakeUpRepos`) | yes |
| `setDevAttrReq` / `Resp` | app -> camera | write a property (see section 3) | yes |
| `setDevAttrNotif` | camera -> app | property changed (the app's `onPartialUpdateEvent`) | yes, since library 1.9.0 (`async_watch_attributes`). Sent on `iot/v1/cb/<devId>/` after every accepted write, with the whole property set after each connect, and unasked when the siren starts or stops, the floodlight or SD card changes or the charger is unplugged (A001064, A001513 firmware) |
| `getDevAttrReq` / `Resp` | app -> camera | read properties | yes |
| `devActionReq` / `Resp` | app -> camera | actions: `wakeup`, `reboot`, `alarm` (siren), `ota` | partial: reboot and alarm yes; `wakeup` is done through `lowPowerActiveStateReq` instead; `ota` no (see 5) |
| `deviceControlByDevActionReq` | app -> camera | SD card status / format from the card page (`SDEventsPresenter`) | no: card status is read through the AVIO listing; format is not offered |
| `devEventNotif` | cloud -> app | device event push over the app's Netty socket (`NettyManager`), which reads it only for a lights feature (`event == "rhythmsClose"`). Measured 2026-11-11 on the MQTT topics: during a battery camera's live view the cloud sends one for the camera every 5 s (keys `arguments`, `devId`, `event`) - not a detection. The A001513's firmware (V3.01.03) sends it itself, `event` `sleep_status_changed`, every 5 s for as long as it is awake, viewed or not | watched since library 1.3.0 (`async_watch_events`); from 1.3.1 a notice pokes the motion poll only when its event name says detection, and each new name is logged once |
| `eventNotify` | camera -> app (TUTK) | event list changed, on the device channel (`IpcServiceImpl$5`, `$7`: `eventlist`, `timestamplist`, `messageCode`), not on MQTT | no: the integration polls the cloud event list; the MQTT watch also accepts the name in case the cloud relays it |
| `thumbnailPhotoNotify` | in-app only | the app's own event bus notice that a thumbnail it received over the stream (`0x4ba`, section 2) was saved; not a cloud or camera message | n/a |
| `updateOtaStatusNotify` / `updateOtaStautsNotif` | camera -> app | firmware update progress | no (see 5) |
| `devUnbindNotif` | cloud -> app | device removed from the account | yes since library 1.1.1 (`async_watch_unbind`) and integration 2.40.0 (re-syncs the device list on the notice) |
| `devDiscoveryReq` | app -> LAN | LAN discovery broadcast (lights and cameras) | yes |
| `loginReq` / `loginResp` | app -> device (LAN) | LAN login (lights) | yes (upstream python-aidot) |
| `getVerListReq` / `getVerListResp` | app -> cloud `ota` service | firmware version list: is a newer firmware offered (see 5) | yes, read-only (`async_get_firmware_info`) |
| `getDevInfoReq` | app -> cloud/camera | device info; the app reads `payload.version` and posts it to its `/api/abnormalVersion/check` HTTP check | no |
| `getPlaybackServerInfoReq`, `getVideoListResp`, `playVideoResp`, `hasVideoResp` | app <-> cloud | cloud (paid plan) recordings over the Netty stream service | partial: cloud recordings are read over HTTP by the integration (`recordings.py`); the app's streaming server path is not used |
| `commonNotify`, `bleNotify` | BLE | Bluetooth provisioning of lights | n/a |

## 2. Control commands on the stream (AVIO / TUTK IOCTRL over the data channel)

Every command the app's WebRTC channel can send, from its one sender.
Hex is the TUTK IOTYPE; the struct is TUTK's unless noted.

| Command | Hex | Purpose | Status |
|---|---|---|---|
| `SESSION_MODE` (LIVING / SD / IDLE) | `0x1500` | select live vs card playback vs idle on the session | yes (live and SD playback) |
| `START` / `AUDIOSTART` / `AUDIOSTOP` | `0x1ff`, `0x300`, `0x301` | start video / audio on TUTK; the WebRTC path negotiates these in SDP; an A000088 ignores all three on its data channel | `AUDIOSTART` only, on DTLS, without effect |
| `SETSTREAMCTRL` | `0x320` | quality: 1 = HD, 5 = SD, 16 = Auto | yes (`hd`, `sd`, `auto`); the camera records it as `StreamType`, the encode does not change (APP-PARITY-STATUS.md) |
| `GETSTREAMCTRL` | `0x322` | read the quality back | yes (instrument only) |
| `SPEAKERSTART` / `SPEAKERSTOP` | `0x350`, `0x351` | two-way audio | yes |
| `PTZ_COMMAND` | `0x1001` | pan / tilt / zoom / presets | yes (pan, tilt, zoom); presets not exposed: measured 2026-12-12 on an A001064 (scripts/ptz_preset_probe.py), a stored point was accepted but going to it did not move the camera |
| `LISTEVENT` / `HASLISTEVENT` | `0x318`, `0x4b5` | SD card recording list and day map; selector 0x12 lists continuous recordings, any other the rest | yes; continuous ones since library 1.9.0 (`continuous=True`) |
| `RECORD_PLAYCONTROL` | `0x31a` | play / pause / seek a card recording | yes |
| `DELLISTEVENT` | `0x4b7` | delete card recordings: u32 channel, u32 count, u8 0, u8 1, u8 count, u8 delete type (0), i16 the list page's event type, then per recording its STimeDay (Java weekday, Sunday 1) and index; `0x4b8` answers 16 bytes that are zero whether or not anything was deleted, so the library lists again (since 1.9.0) | yes since library 1.3.0 (`async_delete_sd_recordings`) and integration 2.41.0 (`aidot.delete_sd_recording`) |
| `CUSTOM_COMMAND` (thumbnails) | `0x4b9` | card-recording thumbnails, over the live session's data channel (the app's KVSWebRTCChannel.getThumbnais, not TUTK): a request channel id (int32 LE) then each recording's start time as epoch SECONDS (int64 LE each - the app divides its millisecond time by 1000); each `0x4ba` reply carries the channel (4B), the start time back (8B) and that recording's JPEG | yes - library 1.3.3 (`async_get_sd_thumbnails`) and integration 2.43.0. Works on SDES and DTLS (measured live 2026-11-13: an SDES camera returned real 640x352 JPEGs). 1.3.0/2.41.0 sent epoch MILLISECONDS, matched no recording and got blank replies, so it was removed in 1.3.2/2.42.0 and re-added here with the seconds fix. A camera takes at most 20 recordings in a request and does not answer one with more; the library splits (`async_get_sd_thumbnails`) |
| `RT_RADAR_START` / `STOP` / `SDCARD_START` / `REPORT` | `0x528`-`0x52f` | the radar / tracking overlay the app draws for models with a radar | skip: no supported model reports one |

Commands the library sends that the app does not: none on the live path. The
library's AVIO header is byte-identical to the app's (measured, 1.0.0b27).

## 3. Device properties (`props`)

The app's property bean lists these. "App writes" is from the app's
`setDevAttrReq` builders; "we" is the library or the integration.

| Property | App reads | App writes | Status |
|---|---|---|---|
| `TurnOnOff` | yes | yes (the most-written property; `NewLivePresenter.DeviceTurnOn`, the live screen's power switch) | yes since library 1.1.1 (`status.powered`, `async_set_power`) and integration 2.40.0 (the camera entity's own on/off). Not on the A001513: its setter is empty and its getter always says 1 (V3.01.03), so `has_power_switch` is False there |
| `Dimming`, `LightOnOff` | yes | yes | yes (floodlight) |
| `MotionDetection_Enable` | yes | yes | yes |
| `PirDetection_Enable`, `PirDetection_Sen` | yes | yes (`setPIRConfig`) | yes (motion detection and sensitivity on battery models) |
| `micEnable` | yes | yes | yes |
| `sirenRing` | yes | yes | yes (siren) |
| `alarmType` | yes | yes | yes (alarm / event kind) |
| `trackingMode` | yes | yes | yes (PTZ tracking) |
| `SdcardRecord_Type`, `SdcardRecord_Enable` | yes | yes (settings page, both together) | `SdcardRecord_Type` yes: 1 events, 0 all day (`async_set_card_recording`); `SdcardRecord_Enable` is stored nowhere and read by nothing (A001064, A001513) |
| `StreamType` | yes | no (camera-written) | yes: reported back from the quality command; not yet shown by the integration |
| `talkMode` | yes | yes (once) | no: half- vs full-duplex talk; our talk path is push-to-talk. Low value |
| `spkNSLevel` | yes | no | no: speaker noise suppression level; read-only in the app |
| `digitZoom` | yes | no | no: digital zoom state; the PTZ zoom command covers the action |
| `PrivacyNo` | yes | no | no: unknown meaning (a privacy-zone count?), never written by the app |
| `Battery_remaining`, `charging`, `lowPowerStatus`, `networkRssi`, `WifiStrength` | yes | no | `Battery_remaining` and `networkRssi` yes (sensors); `charging` yes (`CameraStatusData.charging`: true exactly when it is "1", as the app tests it); `lowPowerStatus` no - read for battery detection only, its meaning is not in the app (it is passed through, never interpreted); `WifiStrength` no (RSSI is used) |
| `enableSdes`, `isDTLS`, `liveType`, `p2pCache`, `sptPreconn`, `audioCodec`, `videoCodec` | yes | no | yes: transport selection reads these |
| `dynamicStream`, `isAuto`, `isSupportAuto` | yes | no | read-only capability flags behind the three-arm quality picker; not needed |
| `splicingDistance`, `supportIpv6` | yes | no | skip: panoramic stitching and IPv6 flags, no supported model uses them |

The model profile (`product.serviceModules` declarations such as
`LedOnOffConfig`, `VoiceEnableConfig`, `WDREnableConfig`, `OSDEnable`,
`HDRStatus`, `autoLightEnable`, `lightBehavior`, `LingerDuration`) gates the
integration's switches and selects the way the app gates its settings pages;
see `model_profile.py` in the integration.

## 4. Cloud HTTP

The app's REST calls go through the upstream `python-aidot` client where the
library shares them (login, houses, devices, products, token refresh) plus the
camera endpoints the library adds: `/v21/devices/batchGetDeviceUserInfo`,
`/v25/commons/mqttConfig2` (opt-in), `/v29/api/webrtc/iceConfig`, `/v32/api/ipc`
(recordings, playback URLs). The app also calls `/v15/newSecurity/operateSecurityAlarm`
(the account-level security alarm, not a camera control) and `/v16/devices/`.
No camera control reaches a camera over HTTP; everything else is MQTT or the
stream.

## 5. Not implemented, by choice or not yet

- **Firmware update (OTA):** `devActionReq ota` and `updateOtaStatusNotify`
  are not implemented, on purpose: a failed update bricks a camera the user
  cannot reach, so installing is left to the app. The version query alone is
  implemented, read-only (`async_get_firmware_info`), from the app's
  `NewLivePresenter` and `NewLiveFragment`:
  - Request, published to `iot/v1/s/{userId}/ota/getVerListReq`:
    `{"method": "getVerListReq", "devId": <id>, "service": "ota", "payload":
    {"devId": <id>, "productId": <product id>, "homeId": <house id>,
    "devType": "IPC"}}`, plus the `srcAddr` (`0.<userId>`), `seq` and `tst`
    the app's MQTT layer stamps on every request (it also adds a `tid`, which
    the library sends on no request).
  - Reply (measured 2026-11-14), on `iot/v1/c/{userId}/ota/getVerListResp`:
    `method` `getVerListResp`, the request's `seq`, `ack.code` `"200"`, and
    `payload.verList`, one entry per camera asked: `devId`, `newVersion`,
    `oldVersion`, `newVersionShow`, `oldVersionShow`, `forceOta`, `fwType`,
    `msg`, `percent`, `stage`. The app reads `newVersion` and `oldVersion`
    and offers an update when the two strings differ; so does the library.
    `oldVersion` has the format of the device list's firmware version.
  - A camera that is up to date gets one entry with equal versions, not an
    empty list.
  - The cloud answers by itself: a battery camera that was offline with no
    session open was answered like a mains camera. The request is sent
    whatever the camera's state and wakes nothing.
  - Not yet seen: a reply while an update is on offer (whether `msg` then
    carries notes), and a shared camera.
- **Event push (`devEventNotif` / `eventNotify`):** the integration polls the
  cloud event list; the app gets a push over its own socket service. On the
  MQTT topics the cloud sends a `devEventNotif` for a camera every 5 s while
  its live view runs (measured 2026-11-11; a heartbeat, which the app does not
  read for cameras), and nothing in a 12-minute idle capture or on a provoked
  PTZ pan. Whether a detection is announced there too is still unmeasured;
  the watch (library 1.3.1) pokes the poll only on a detection-named notice
  and logs each new name once, so a motion test will show it.
- **Cloud recordings via the app's streaming server**: the HTTP path works;
  no reason to change.
- **Radar overlay, BLE, panorama stitching, IPv6:** out of scope for the
  supported models.

## How this was made

The method names, command constants and property names were listed from the
decompiled app with text search over its classes (the KVS WebRTC channel, the
IPC service, the live presenter and the property bean) and matched by name
against `aidot_cameras/camera/constants.py`, the MQTT method strings in the
library and the integration, and the integration's entity descriptions. Dated 2026-11-09; a full completeness sweep re-ran it on 2026-11-13 and found
no in-scope app capability unimplemented. Re-run the search when the app is
updated.

**Session provisioning the app uses and we do not, by design:** the app opens
its live stream over AWS Kinesis Video (`/api/ipc/liveStream/liveStreamParam`
returns KVS credentials, `liveType` 1) or, on TUTK-type cameras, a native
ThroughTek IOTC P2P session (`/v5/deviceController/getP2pId` + the device's
`p2pId`/`account`/`password`, read with `libIOTCAPIs`/`libAVAPIs`). This
library deliberately bridges the same cameras over WebRTC/SDES in pure Python,
so it needs neither path; every control and the card thumbnails ride the one
WebRTC/SDES data channel instead (2026-11-13).
