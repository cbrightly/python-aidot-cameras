# Testing tiers

> **Status: all three tiers are on `main`.** Measured 2026-09-20 on `rc27`:
> the unit tier is 2063 passed / 17 skipped and the fake lab is 21 passed /
> 1 skipped; the `e2e` and `live` markers, the
> `[tool.pytest.ini_options]` block with `addopts`, `tests/e2e/` and the env
> seams are all in place. The live tier's workflow lives in a private repo and
> gates publishing on a commit status - see [`CI-RUNNER.md`](CI-RUNNER.md).
>
> The fake lab needs `amqtt`, `pytest-asyncio` and `pytest-timeout`, which the
> unit tier does not install; `tests/e2e/conftest.py` skips the whole tier when
> `amqtt` is missing rather than erroring at collection. The `test` extra
> (`pip install -e ".[test]"`) installs them along with everything else both
> tiers need.

Streaming breaks in ways unit tests structurally cannot see: the cloud accepts
the call, signaling looks healthy, and only the media tells the truth. So the
suite is in three tiers, each catching a class the one below it cannot.

| Tier | Marker | Needs | Runs | Catches |
| --- | --- | --- | --- | --- |
| unit | *(none)* | nothing | every push/PR | pure logic, policy, parsing, invariants |
| e2e ("fake lab") | `e2e` | ffmpeg, local ports | every push/PR | signaling order, cross-component behaviour, terminal acks, fleets |
| live | `live` | **real cameras on the LAN** | release only, self-hosted | everything that only real firmware and the real cloud do |

```bash
pytest tests/                      # unit + e2e; NEVER touches hardware
pytest tests/ -m "not e2e and not live"    # unit only (fast)
pytest tests/e2e -m e2e -n 4       # the fake lab, parallel (~2 min)
pytest tests/ -m live              # live tier - requires cameras, opt-in
```

`addopts = -m 'not live'` in `pyproject.toml` means a bare `pytest` can never
reach for hardware by accident. The live tier has to be asked for by name.

Note the `and not live` above: pytest's `-m` takes a single expression and the
command line REPLACES `addopts`, it does not merge with it. So any command that
passes its own `-m` drops the default live guard and has to restate it - plain
`-m "not e2e"` would happily collect the live tier and drive real cameras.

## The fake lab (`tests/e2e/`)

Drives the **real** client stack - real `CameraDeviceClient`, real paho MQTT
over websockets, real `aiohttp`, real ffmpeg - against fakes on 127.0.0.1. No
secrets, no egress, so it is safe on fork PRs.

| Fake | What it is |
| --- | --- |
| `fakes/mqtt_broker.py` | a real amqtt broker with a websocket listener |
| `fakes/cloud_http.py` | the cloud endpoints an open calls, with a request log |
| `fakes/signaling.py` | the camera side of the MQTT contract |
| `fakes/go2rtc_stub.py` | the go2rtc REST API, with a request log |

The library is pointed at them by env seams (`AIDOT_MQTT_URL`,
`AIDOT_API_BASE_TEMPLATE`, `AIDOT_SMARTHOME_URL_TEMPLATE`,
`AIDOT_STUN_SERVERS`, `AIDOT_TURN_SERVERS`). Each defaults to today's
production value, so an unset environment behaves byte-identically -
`tests/test_env_seams.py` locks that in both directions.

### Two traps worth knowing before you edit these

**The fake broker runs on the test's event loop.** paho's blocking
`connect()` therefore deadlocks against the very coroutine that has to answer
its handshake. Use `connect_async()` + `loop_start()`, and never block that
loop waiting for a connection.

**Never raise inside a paho callback.** It kills the network thread, and the
failure then surfaces as an unrelated timeout somewhere else entirely.

### Why some things are patched rather than made configurable

`_FIRST_MEDIA_WAIT_S` (75 s) is shortened for the tier by monkeypatch, not by
an env knob. A too-low value in production is itself one of the regressions
this suite exists to prevent, so the constant stays un-tunable and
`tests/test_media_wait_floor.py` asserts it clears the documented 25-70 s
cold-start window.

Measured on hardware 2026-08-01, after the SDES answer-harvest fix: **DTLS
reaches first media in 1.6-5.0 s, SDES in 7.9-16.7 s** - so 75 s now carries a
large margin over that window. Do not read that as licence to lower it: a
*sleeping* battery L2 still runs past 107 s before failing, and this wait is
what separates "slow to wake" from "broken". What the margin does mean is that a
stuck SDES open can burn 75 s per attempt, which dominates the wall-clock of a
failing fleet run. Two timers end stuck shapes early instead, in
`sdes_open.py`: a stale battery offer, counted from the camera's first sighting
(`_stale_offer_abandon_due`), and no media 20 s after the camera's answer
(`_no_media_abandon_due`), which covers a nominee that never answers, a camera
that never probed, and LIVING never acted on (`_no_media_shape` names which for
the stall report). A camera that never answers at all still runs the full
window.

The open does not wait for the camera's `webrtcResp` before starting the
bridge. An answer already in hand is applied before it starts; one that lands
later is applied in the first-media wait (`_adopt_answer_sdp`), which nominates
from it at once and hands its credentials to the bridge's 2.5 s nomination
tick. Before the nomination ran from the wait, an answer missed at bridge start
was never nominated and no SDES camera streamed; that is what the old 8 s
`_PRE_LAUNCH_ANSWER_WAIT_S` covered, at the cost of unanswered binding requests
while it ran.

## The live tier

See [`CI-RUNNER.md`](CI-RUNNER.md). `scripts/live_validate.py` is the harness;
it gates PyPI publishes through the private repo's `live-validate.yml` + `publish.yml`'s
`live-gate`. The gate is per required model: a release passes when at least one
camera of each of A000088, A001513 and A001064 delivered video that decodes.
Every recording is also measured for audio (duration and level, on both the
AAC track of a DTLS recording and the unlabelled G.711 of an SDES one) and for
black picture; those go in the report and the summary, and audio is advisory
until it is promoted against recorded runs. "What gets validated" in
`CI-RUNNER.md` has the verdicts.

`live_validate.py` records through `output_path` (ffmpeg `-c copy` on SDES, the
PyAV copy mux on DTLS), so it never runs the direct publisher. `scripts/live_publish_ab.py` is the live
check for that: it opens each camera with `AIDOT_DIRECT_PUBLISH` off and on,
pushing into a go2rtc the way the integration does, and reads the result back.
See "Direct publish" in [`CI-RUNNER.md`](CI-RUNNER.md).

`scripts/sd_playback_validate.py` is the live check for SD-card playback: it
lists a camera's card over a short live session, plays one recording through
`async_open_sd_playback` into a file, and reports the decode, the audio
seconds against wall time and the largest frame and audio gaps, on either
transport. `--controls` adds pause, resume and a seek to `--seek` seconds,
reporting the media that arrived in each window, and saves a crop of the
burned-in clock at each step to check the seek landed. `--seek-after-end`
plays the recording out on an SDES camera and then seeks back, to settle
whether a camera that has reached the end still goes back: two tries on an
A001064 say no, the firmware says yes ("Such a clip's sound is had by going back
for it" in [CAMERAS.md](CAMERAS.md)). Not run yet. The script spends the
camera's one media slot and waits `--cooldown` (180 s) between its two
sessions: stop Home Assistant's AiDot entry first. It is not part of the gate;
all three models have been played (2026-10-27).

Note that the two transports report media differently, and anything asserting
"is it streaming?" has to handle both: the DTLS path decodes in-process and
calls `on_frame`, while **the SDES path never calls `on_frame`** (ffmpeg owns
the media). For SDES, use `SdesSession.media_stats()` or recorded bytes.

## Real go2rtc (`tests/test_rtsp_publish_go2rtc.py`)

The direct publisher (`AIDOT_DIRECT_PUBLISH`) is checked against a real go2rtc
binary as well as the go2rtc-shaped fake in `tests/test_rtsp_publish.py`: it
publishes H.264 encoded on the spot plus A-law through both the SDES and DTLS
publishers, reads the stream back from go2rtc over RTSP and decodes it. One
test publishes **synthetic H.265** (libx265, parameter sets repeated per
keyframe): it covers the publisher and go2rtc, not a camera's H.265, which is
why direct publish is gated to H.264. The tests skip unless a binary is
available:

```bash
AIDOT_GO2RTC_BIN=/path/to/go2rtc pytest tests/test_rtsp_publish_go2rtc.py
```

Use the version Home Assistant pins (1.9.15 since HA 2026.11; 1.9.14 before): its RTSP
server's publish rules are what the publisher is written against.

Some of those tests start go2rtc **shaped like Home Assistant's bundled copy**
(no TCP API - a unix socket instead - and RTSP on 18554 rather than 8554,
per `homeassistant/components/go2rtc/server.py`). That is the default
deployment for most users, and it is the one where this package cannot reach
go2rtc while Home Assistant can, so a camera that can be pulled has to be
rather than published. It went untested until a blanked camera in that
deployment made the gap obvious. On a box
whose venv also holds `pytest-homeassistant-custom-component`, that plugin
turns on `pytest-socket` and every socket-using test here fails with
`SocketBlockedError`; run with `-p no:homeassistant -p no:socket`.

## Running the whole suite on a workstation

Install the library with its `test` extra first:

```
pip install -e ".[test]"
```

That brings the `webrtc` extra, pytest, pytest-asyncio, pytest-timeout,
pytest-xdist, amqtt and pyflakes. `ffmpeg` and go2rtc are not Python packages
and come from the system.

CI runs with `AIDOT_FAIL_ON_SKIP=1`, so a test that skips for a missing tool
fails the run. To match it locally you need `ffmpeg`, a go2rtc binary
(`AIDOT_GO2RTC_BIN=/path/to/go2rtc`, 1.9.15 is what CI pins) and `pyflakes`
in the venv; without them the real-go2rtc tests and the undefined-names test
skip, and the guard turns those skips into failures. The only skips the suite
expects are the account back-reference ones (`upstream takes no account
client` / `upstream DeviceClient takes the account client`), which skip only
when `python-aidot` 0.3.56 is installed; on 0.3.57+ nothing should skip.

```
AIDOT_FAIL_ON_SKIP=1 AIDOT_GO2RTC_BIN=~/bin/go2rtc pytest tests/ -q -p no:randomly
```

About eleven minutes on an Apple-silicon laptop, three and a half without
`tests/e2e`. Run it from a clean export (`git archive HEAD | tar -x -C
/tmp/clean`) if the checkout holds git worktrees under an ignored directory:
`test_no_working_note_filenames_anywhere_in_the_repo` scans the working tree,
not the index, and reports the worktree's files as if they were tracked.

## Adding a test: which tier?

- Can you express it as inputs -> outputs on a function? **Unit.** Prefer
  extracting a pure helper over reaching into a 4000-line coroutine - that is
  how `_sdes_await_answer_or_terminal` and `_is_self_referential_source` became
  testable.
  For a piece of the SDES bridge loop, follow `tests/test_sdes_talk_speaker.py`.
- Does it depend on the *order* of network calls, on another component's view
  (go2rtc), on more than two cameras, or on a restart? **e2e.**
- Does it depend on real firmware timing, real ICE, or the real cloud's
  behaviour? **Live** - and expect it to be flaky by nature, which is why the
  live harness retries and the e2e tier does not.

A test that flakes twice gets quarantined immediately rather than being left
to erode trust in the tier.

## Code health: security, simplification and logic checks

Added 2026-12-13, when the hand-run security review and simplification pass
were found to have lapsed (the last simplification landed in 1.1.0).
`.github/workflows/code-health.yml` runs on every pull request, every push to
main and weekly; `codeql.yml` adds GitHub's CodeQL.

- **Security, blocking.** `bandit` at medium severity and confidence over
  `aidot_cameras/`, and `pip-audit` over the dependencies a fresh install
  resolves to. A finding is fixed, or, when it is a false positive, accepted
  with `# nosec <id>  # <reason>` on its line (keep the mode or call on its
  own line, so `ruff format` cannot move the comment away from it). Skips that
  apply everywhere live in `[tool.bandit]` in `pyproject.toml`, each with its
  reason. Baseline on 2026-12-13: 18 findings, all triaged as protocol
  requirements (AES-ECB, the MD5 TURN key, wildcard UDP binds for media and
  discovery) or bandit false positives (pycryptodome read as pyCrypto).
- **Simplify, report only.** `scripts/code_health.py` reports the functions a
  change pushes over cyclomatic complexity 20 or makes more complex, and new
  dead code from `vulture` at 80% confidence, against the pull request's base;
  the weekly run lists everything. Names vulture cannot see used go in
  `scripts/vulture_allowlist.py` with their reason; real dead code is removed.
- **Logic errors, as far as a tool can see them.** No static tool reviews
  whether changed logic is right; these each catch one kind of wrong:
  - `ruff` (the blocking Lint job) also selects pylint's error class, its
    warnings for statements that cannot be meant (an exception built and not
    raised, a self-assignment, a comparison with itself, a logging call whose
    arguments do not match its format) and, in tests, a comparison with no
    `assert` in front of it.
  - CodeQL runs the `security-and-quality` suite: wrong argument counts,
    comparisons that are always the same, unreachable statements, values
    computed and dropped. An expected alert is dismissed on GitHub with its
    reason.
  - `scripts/code_health.py` reports a handler a change adds that catches a
    cancellation in a coroutine and does not raise again. Right when the task
    waits for something it cancelled itself; wrong when the cancel was for
    the waiting task, which then carries on (a stop that waits out a backoff
    sleep was found this way round, twice). Report only.
  - The unit job reports the changed lines no test ran (`diff-cover` over the
    job's coverage), annotated on the pull request's diff. Report only. A
    changed line nothing executes is where a wrong one goes unseen.

```bash
pip install bandit pip-audit radon vulture
bandit -c pyproject.toml -r aidot_cameras --severity-level medium --confidence-level medium
python scripts/code_health.py --base origin/main --paths aidot_cameras \
  --exclude aidot_cameras/_vendor --allowlist scripts/vulture_allowlist.py
```

