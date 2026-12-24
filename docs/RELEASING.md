# Releasing

The routine for a library release and the integration release that carries it.
The rules behind it (plain versions, the integration proved on the reference
installation before it is published, the library pinned to a minor range) are
in [ROAD-TO-1.0.md](ROAD-TO-1.0.md) under "Release rules from 1.0.0". This
file is the ordered list; every step matters, and the ones that fail silently
are marked.

## 0. Before the release commit

- Review the diff (`/code-review` or a second reader) and act on what it
  finds. No commit goes in unreviewed.
- Live-check smooth video and sound on every camera model the change touches
  (`scripts/live_validate.py`); compare distributions over at least three
  runs, not one.
- Lint the whole tree, tests included: `ruff check .` and `ruff format --check`.
- ASCII only in anything committed or published.
- **Docs review.** A release that changes behaviour and leaves the words
  behind ships two versions of the truth. Check each of these against the
  diff and fix what it changed:
  - the library `README.md` and `docs/` (`CAMERAS.md` for camera behaviour,
    `ENVIRONMENT.md` for every setting touched - a test holds its table to
    `settings.py`, but not the prose -, `API-STABILITY.md` for anything on
    the public surface, `APP-PARITY-STATUS.md` for anything measured against
    the app, `TESTING.md` and `CI-RUNNER.md` for the gate);
  - the "At a glance" section at the top of each project's `README.md`,
    which summarises the supported-camera table in `CAMERAS.md` and the
    known limits: a change to that table changes both;
  - docstrings and comments on the code changed, including the dated
    measurements they cite;
  - the integration's `README.md`, `strings.json` / translations for new
    entities or options, `services.yaml`, and its `CHANGELOG.md`;
  - the public wiki (`https://github.com/cbrightly/hass-aidot-cameras.wiki.git`),
    which users read before the README: `Configuration-options`,
    `Supported-devices`, `Known-limitations`, `Resolution`, `Services`,
    `Troubleshooting` and whichever page covers the feature; it is a separate
    git repository, so it is pushed on its own;
  - the `CHANGELOG.md` entry itself, in both projects: the version heading;
    directly under it, before anything else, a **What you will notice:**
    paragraph of two to three lines; then, in the library, the classification
    line saying what the release changes on a default path, and in the
    integration its `Requires python-aidot-cameras ...` line. The summary is
    for someone deciding whether to update: what changes in use and on which
    cameras, in the words of an option or an entity rather than of the code,
    and "nothing" said plainly when that is the answer. It adds no fact the
    entry below it does not give. It goes first because both release texts
    are cut from the changelog section as it stands (`--notes-file` in step 3
    of section 1; `scripts/publish-public.sh` copies the integration's section
    under one line of its own), so the lines under the heading are the first
    lines of the GitHub release, and of what HACS shows before an update.

## 1. Library

1. Bump `pyproject.toml`; name the `CHANGELOG.md` section; land on `main`.
2. Live gate: `gh workflow run live-validate.yml --repo
   cbrightly/python-aidot-cameras-ci -f lib_ref=<full sha>` (about 30 min).
   It posts the `live-validation` commit status the publish workflow waits on.
   **Diff each camera's `live-report.json` against the previous run**: the gate
   is a coverage check (every model streamed), not a regression detector.
3. `gh release create vX.Y.Z --repo cbrightly/python-aidot-cameras --target
   <sha> --title X.Y.Z --notes-file <changelog section> --latest`. Without
   `--repo`, gh hits the upstream fork.
4. Approve the `pypi` environment on the publish run
   (`gh api -X POST .../actions/runs/<id>/pending_deployments`).
5. Confirm PyPI serves it (`pip download --no-deps --no-cache-dir
   python-aidot-cameras==X.Y.Z`; the simple index can lag the JSON API by
   minutes) and **diff the wheel against the tag**: only
   `_vendor/aiortc/VENDOR.md` may differ (excluded by design). A tagged release
   once shipped an import that was not in the tag.
6. Watch the `CI` run on `main` after the push, and the `Downstream integration
   tests` job in particular: it runs the public integration's suite against
   this library (pinned to a release tag in `ci.yml`; bump the pin when the
   integration ships).

## 2. Integration

1. Bump `manifest.json` (`version`, and the library requirement to
   `>=X.Y.Z,<X.(Y+1)` - a test holds the cap); name the `CHANGELOG.md`
   section; land on the development repository's `main`.
2. **Deploy to the reference installation first**, from that commit, with the
   deploy approval given each time:
   - package `custom_components/aidot` (`COPYFILE_DISABLE=1 tar ...` on macOS,
     or the install carries `._*` resource forks);
   - back up `/config/custom_components/aidot` and
     `/config/.storage/core.config_entries` into `/config/aidot-backups/`;
   - install, `ha core restart`, then read `ha core logs`: the library version
     the container installed, options migrated, entity counts, every camera
     serving, no `aidot` ERROR or Traceback;
   - check the installed files against the commit by hash.
3. A change to a stream path (an open, a serve loop, the publish or the mux)
   stays on the box through two of the scheduled view rounds (09:05, 14:05,
   20:05 local); anything else needs one. Read the log for those windows.
4. `scripts/publish-public.sh` (dry run, then `--yes`) from a checkout whose
   HEAD is the development `main` that is on the box. It force-pushes the
   public snapshot and cuts the GitHub release; a plain `X.Y.Z` publishes as
   Latest, a pre-release suffix as a pre-release.
5. Watch the public repository's `Release check` workflow.
6. Push the wiki changes from step 0.

## 3. Afterwards

- The soak watcher keeps counting; a release does not reset anything but its
  own column. Note the release and the day it reached the box in
  `ROAD-TO-1.0.md` only when it changes what that file says.
- Record the outcome where the next person will look (the CHANGELOG is the
  record; a release that needed a follow-up says so in the follow-up's entry).

## Retiring settings

Every `AIDOT_*` variable has a tier in `aidot_cameras/settings.py`
([ENVIRONMENT.md](ENVIRONMENT.md#tiers) describes them). One tier is on a
clock: the escape hatch, a variable that only turns a fix or a default-on
behaviour off, or restores one the library has moved on from. Without a rule
for taking these away, each fix leaves one behind and none ever goes.

- **The rule.** An escape hatch is reviewed `REVIEW_AFTER_MINORS` (2) minor
  versions after the one it first shipped in: one from any 1.5.x release comes
  up when the version becomes 1.7.0. Anything from before 1.0.0 counts from
  1.0, since every earlier release was a pre-release of it.
- **Where it bites.** `tests/test_settings_retirement.py` fails on the commit
  that moves `pyproject.toml` to that minor version (section 1, step 1) and
  names each variable due. A patch release never trips it.
- **What settles it**, for each variable named, one of:
  - *deprecate it*: give its `Knob` a `deprecated=` that says what replaced
    it, take out its read sites and the behaviour only it could reach, and
    list it under "Deprecated now" in [API-STABILITY.md](API-STABILITY.md).
    It is then accepted and ignored, with one warning, until the next major;
  - *keep it*: give its `Knob` a `keep=Keep(reason=..., review="X.Y")`. The
    reason is one somebody can check later (who sets it, what failed without
    it), and the review is at most two minor versions on, when the suite asks
    again.
  Either way, update its row under "Escape hatches and their reviews" in
  `ENVIRONMENT.md` (a test holds the two together) and say so in the
  CHANGELOG.
- **A new escape hatch** is registered with `tier=ESCAPE_HATCH` and `since=`
  the release it will ship in. A setting that becomes one later, because its
  default moved to "off" and only the old value is left to restore, changes
  tier then; its first review can say when that was.
- **Why two.** 1.0.0 to 1.5.0 were six minor releases in eleven days
  (2026-11-09 to 11-20), and the 1.5 line then had thirteen patch releases in
  the month after; nine of the fifteen escape hatches live then dated from the
  1.5 line, eight of them from its patch releases. A clock in patch releases or
  in days would trip on most releases. One minor version would put a hatch
  from 1.5.13 up for review at 1.6.0 with no release line behind it, and in
  November would have done so the day after it shipped. Three would wait
  through two whole lines, when the 1.5 line alone has run a month so far.
  With two, a hatch has been through the whole of one minor line after its
  own, which is one full range of the integration's `>=X.Y.Z,<X.(Y+1)` pin,
  before anybody has to decide.
