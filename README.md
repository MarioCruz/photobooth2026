# photobooth2026

Event photo booth for a Raspberry Pi + Pi Camera. Guests step up, hit
**Take Photos**, and get a QR code on screen that opens a web gallery
where they (and everyone else at the event) can view and download their
photos. No email, no Twitter/X — photos go straight to S3.

Successor to [Photobooth2023](https://github.com/MarioCruz/Photobooth2023)
(archived), which emailed photos instead.

**Release 1.0** (2026-08-28) ran the first real events: a birthday
party and Moonlighter FabLab's tenth anniversary. The current reliability
update was deployed and tested on the Pi for New Year's Eve 2027; it adds
durable capture recovery, explicit production camera mode, retry ownership,
and hardware-free regression tests.

## How it works

1. `Photobooth2.py` runs the Tkinter UI on the Pi and drives the camera
   (`camera.py`, using `picamera2`).
2. Captured photos are saved locally to `pics/<session-id>-<n>.jpg` first.
   A 4-up collage of the session (`collage.py`) is saved beside them as
   `<session-id>-collage.jpg`, and the event logo, if one is configured,
   is stamped onto everything (see below). All five files are then uploaded
   to S3 under `s3://<bucket>/<event-slug>/photos/` (`gallery.py`) and
   added to a shared `manifest.json` for that event.
3. A QR code (`qr.py`) encodes a link to the static gallery page
   (`website/`), e.g.
   `https://booth.mariothemaker.com/?event=<slug>&session=<id>`.
4. The gallery page fetches that event's `manifest.json` and renders every
   photo taken so far, newest first — the guest's own photos (matched by
   `session`) are tagged **Yours**. Tapping a photo opens it full screen,
   where it can be saved.

The booth screen shows the whole-event QR while it waits for the next
guest, then that guest's own QR after their photos upload.

Each event is a folder (S3 key prefix) inside one bucket. Starting a new
event means updating `[event] name`, `title`, and `hashtag`, then leaving
`slug` blank before restarting the booth. The app generates and persists a
random, unguessable slug; that slug, rather than the human-readable name,
becomes the S3 prefix and gallery access link. One event therefore cannot be
browsed from another event's link.

## Photos, thumbnails and the gallery

Photos are captured at about 8MP, 16:9 (3840x2160). Uploading those
as gallery tiles would mean tens of megabytes before anything appeared on
a phone, so a ~35KB thumbnail is uploaded beside each photo
(`<slug>/thumbs/…`) and used for the grid; the full photo is fetched only
when someone opens it. Tiles fall back to the full photo if a thumbnail is
missing, and `deploy/backfill_thumbs.py` fills in events shot before
thumbnails existed.

Saving to a phone is deliberately explicit: on iOS a `download` link puts
the file in Files, not Photos, which is not what anyone wants from a photo
booth. Over HTTPS the viewer shows a one-tap **Save photo** button
(`navigator.share`, which opens the native share sheet). That API requires
a secure context, so over plain HTTP the button hides itself and the
viewer explains the press-and-hold gesture instead.

## Live view, focus and countdown

These `[camera]` settings in `config.ini` are all optional:

- `preview = direct` (default): the camera draws the live view straight to the
  screen through the GPU, about 30 fps on a Pi 3. It needs `python3-pyqt5` and
  `python3-opengl`. `preview = classic` uses the older live view drawn by the
  app (about 12 fps); the app also falls back to it by itself if the direct
  view cannot start.
- `mirror_preview = true` (default): the live view, and the quick look at each
  photo just taken, are flipped like a mirror.
  Saved photos, the collage and the gallery are never flipped.
- `focus = auto` (default) for continuous autofocus on a Camera Module 3, or a
  fixed lens position in dioptres (`1.0` = 1 m, `0.5` = 2 m).
- `first_countdown = 5` and `countdown = 3`: seconds counted before the first
  photo and before each later one.

## Event logo on the photos

Set `[camera] logo_path` in `config.ini` to a PNG (transparency respected)
and every photo gets it stamped on, scaled to the photo's own width so it
looks the same at any resolution:

- each individual shot: small, in the lower-right corner
  (`PHOTO_LOGO_WIDTH`, 15% of the photo's width);
- the 4-up collage: one larger logo over the centre, where the four tiles
  meet (`COLLAGE_LOGO_WIDTH`, 22%) — not four little corner copies.

Both fractions are constants at the top of `Photobooth2.py`. Leave
`logo_path` blank for an unbranded event.

The collage is built from the clean shots and stamped straight away; the
shots themselves are stamped in the background upload thread rather than
during capture, so the reveal appears immediately. Each stamped JPEG carries
an EXIF marker, making branding idempotent after a crash or retry. Files are
rewritten atomically, so nothing reads a half-written JPEG. If a configured
logo is invalid, the booth shows a persistent operator warning but still
uploads the photos.

## If the upload fails

Photos always land on local disk before upload. Completed and partially
completed sessions are preserved, including shots captured before a later
camera or preview failure. Every session is journaled to
`pics/pending_uploads.json` before upload and cleared only after S3 confirms
it.

Queue writes use atomic replacement plus file and directory `fsync`, and a
latest-generation backup is retained. A malformed primary recovers from that
backup; unrecoverable corruption remains visible instead of silently becoming
an empty queue. Retries require every expected file, claim exclusive ownership
of the session, and re-read the queue after claiming so a stale snapshot cannot
resend a foreground upload.

If venue wifi drops, the guest sees "saved, upload pending" and the booth
retries every 2 minutes and at startup. A slow upload releases the booth after
a grace period. Queue, storage, missing-file, and best-effort branding problems
remain visible as operator warnings. The local files are retained as backup.

## One-time AWS setup

Requires the AWS CLI configured with a profile that can create S3/IAM
resources. The `deploy/` scripts default to a profile named `PITA`; point
them at yours with `PROFILE=<name>`:

```
PROFILE=myadmin ./deploy/setup_aws.sh
```

This creates the S3 bucket (static website hosting + public-read objects
only, nothing listable/writable by the public), an IAM user scoped to just
that bucket, and an access key. It's idempotent — safe to re-run.

Copy the printed access key + website endpoint into `config.ini` (copy
`config.example.ini` to `config.ini` first — it's gitignored since it holds
live credentials).

Whenever `website/` changes, republish it with:

```
./deploy/deploy_site.sh
```

### HTTPS on a custom domain

```
./deploy/setup_https.sh
```

Requests an ACM certificate (DNS-validated in Route53) and puts a
CloudFront distribution in front of the bucket, so the gallery is served
from `https://booth.mariothemaker.com` instead of the plain-HTTP S3
website endpoint. Also idempotent. Beyond the nicer URL, HTTPS is what
enables the one-tap **Save photo** button on phones. Set
`[website] base_url` in `config.ini` to the HTTPS URL afterwards.

`deploy_site.sh` invalidates the CloudFront cache automatically, so site
changes show up immediately rather than hours later.

## Raspberry Pi setup

```
sudo apt-get install python3-tk python3-pil python3-pil.imagetk
pip install -r requirements.txt
```

`requirements.txt` includes `picamera2` (the modern libcamera-based camera
library — replaces the deprecated `picamera` this project used to use).

Fill in `config.ini` (event name/title, AWS bucket + region + credentials,
website base URL, optional logo PNG), then run:

```
python3 Photobooth2.py
```

For development without camera hardware, explicitly set
`[camera] mock_camera = true`. Production defaults to `false`: if Picamera2 or
libcamera is unavailable, the booth reports a camera error instead of uploading
placeholder images to the live gallery.

Run the hardware-free reliability tests with:

```
python3 -m unittest discover -s tests -v
```

The tests cover partial captures, camera cleanup, explicit mock mode, queue
backup/recovery and power-loss semantics, complete-file retries, idempotent
branding, upload ownership, operator warnings, and capture-time gallery order.

## Updating the deployed Pi

Keep `config.ini`, `pics/`, and event-specific assets out of Git. For a clean
Pi checkout, deploy a tested commit with:

```
ssh admin@photobooth.local
cd ~/photobooth2026
git fetch origin
git pull --ff-only
python3 -m unittest discover -s tests -v
pkill -f 'Photobooth2[.]py'
```

The kiosk launcher starts a new process automatically. Confirm the new PID and,
for a release that changes camera or upload behavior, run a real capture plus a
read-only or disposable-prefix S3 check before the event. Back up the deployed
files first if the Pi working tree is dirty; never overwrite `config.ini`.

## Changing/adding an event

Edit `[event]` in `config.ini` on the Pi and restart the app
(`pkill -f 'Photobooth2[.]py'` — the kiosk relaunches itself; the brackets
stop `pkill` matching its own command line, so keep it as its own command
and don't mention `Photobooth2.py` literally elsewhere in the same one-liner
or it kills your shell instead):

- `slug` — **leave blank to start a new event**; the app generates an
  unguessable code and saves it back to `config.ini` on next start. Set it
  to a previous code to return to that gallery.
- `title` — headlines the web gallery. `hashtag` — shown under the QR.
- `name` — your own label; guests never see it.

New events get their own manifest automatically on first upload.

A slug **is** that gallery's access control — anyone holding it can view
the photos, and nothing else guards them. So codes are not committed:
they live in `config.ini` (gitignored) and, for convenience, a gitignored
`EVENTS.local.md`. Write a new slug down when you create one, because it
exists nowhere else — there is no way to list events from the bucket, by
design.

### Archiving local photos between events

A new slug starts a new S3 gallery; the previous S3 event does not need to be
deleted. Before switching, require an empty pending queue, then move the local
photo directory into a dated archive instead of deleting it:

```
ssh admin@photobooth.local
cd ~/photobooth2026
python3 - <<'PY'
import json
from pathlib import Path
p = Path("pics/pending_uploads.json")
records = json.loads(p.read_text()) if p.exists() else []
assert records == [], f"{len(records)} upload(s) still pending"
PY
archive=~/photobooth-event-archives/<old-event>-$(date +%Y%m%d-%H%M%S)
mkdir -p "$archive"
cp -a config.ini "$archive/config.ini.before"
logo=$(python3 - <<'PY'
import configparser
p = configparser.ConfigParser(); p.read("config.ini")
print(p.get("camera", "logo_path", fallback=""))
PY
)
[ -z "$logo" ] || cp -a "$logo" "$archive/"
mv pics "$archive/pics"
mkdir pics
```

Then update the `[event]` values, blank `slug`, select the event logo, and
restart. Record the generated slug and archive path in the gitignored
`EVENTS.local.md`. Permanent S3 deletion, if ever required, is a separate admin
action and should happen only after verifying the archive.

![pi-camera-attached](https://user-images.githubusercontent.com/1426877/227970625-08ccf26c-f8ca-4326-8524-e4d1b1b046fe.jpg)
Photo from Raspberry Pi Foundation
