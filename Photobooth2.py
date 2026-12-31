#!/usr/bin/env python3
"""Event photo booth kiosk: live preview + countdown, a set of photos
shown as a collage, upload to S3, and a QR code so guests can grab them
from a web gallery. No email, no Twitter/X.

Screen flow:
  idle (QR for the whole event's gallery)
    -> press button: live preview with 3-2-1 countdown, x NUM_PHOTOS
    -> collage of the photos (upload happens in the background meanwhile)
    -> QR for this guest's photos
    -> back to idle
"""

import configparser
import os
import queue
import socket
import threading
import time
import tkinter as tk
import uuid

from PIL import Image, ImageTk

import pending
import screens
import camera
from camera import CaptureSequenceError, capture_images
from collage import (
    individual_photo_paths,
    collage_size,
    save_collage,
    stamp_logo,
    stamp_logos_best_effort,
)
from gallery import GalleryUploader
from runtime_state import StickyAlert, UploadClaims, claimed_current_record

RETRY_INTERVAL_MS = 2 * 60 * 1000  # re-attempt any queued uploads every 2 minutes
COLLAGE_DISPLAY_MS = 15 * 1000  # show the just-taken photos before the QR code
SESSION_QR_DISPLAY_MS = 15 * 1000  # then show that guest's QR before returning to idle
FAILURE_NOTICE_MS = 4 * 1000  # how long "saved, will upload later" stays up
UPLOAD_GRACE_MS = 20 * 1000  # extra wait for a slow upload after the collage, before freeing the booth
EVENT_POLL_MS = 100  # how often the Tk thread drains events from other threads
NET_CHECK_MS = 20 * 1000  # how often to re-test that S3 is reachable
OK = "#4ade80"  # online
COLLAGE_SAVE_WIDTH = 2048  # the 4-up grid, saved and uploaded as its own photo
PHOTO_LOGO_WIDTH = 0.15  # logo width as a fraction of the photo's, lower-right of each shot
COLLAGE_LOGO_WIDTH = 0.22  # one logo over the middle of the 4-up, not four small corner ones
# Set from several state transitions, so keep it in one place.
BUTTON_IDLE_TEXT = "Hold Button to Take Photos"

# Near-black ground: the photos stay the brightest thing on screen and the
# white QR card reads at a distance. BG/FG/MUTED must match screens.py's RGB
# tuples exactly, or the rendered stage seams against the Tk header/footer.
BG = "#111111"
FG = "#f5f5f5"
MUTED = "#9a9a9a"
# For the instruction line: subordinate to the headline by size, not by being
# dim -- MUTED is for incidental text like URLs, and was too faint to read
# across a room.
HINT = "#e2e2e2"
WARN = "#ffb347"
ERR = "#ff6b6b"
ACCENT = "#1e6fff"
ACCENT_ACTIVE = "#4b8bff"

# Everything (config.ini, pics/, mtm.png) is addressed relative to this
# file's directory, so the app works no matter where it's launched from
# (systemd, .xinitrc, a shell in another cwd, ...).
os.chdir(os.path.dirname(os.path.abspath(__file__)))

config = configparser.ConfigParser()
config.read("config.ini")

# [event] title is what the web gallery headlines itself with -- gallery.py
# reads it from config directly. The booth screen shows the instruction and
# the logo badge instead, so it doesn't repeat the event name here.
EVENT_HASHTAG = config.get("event", "hashtag", fallback="")

NUM_PHOTOS = max(1, config.getint("camera", "num_photos", fallback=4))
RESOLUTION = (
    config.getint("camera", "resolution_width", fallback=1920),
    config.getint("camera", "resolution_height", fallback=1080),
)
COUNTDOWN = config.getint("camera", "countdown", fallback=3)
FIRST_COUNTDOWN = config.getint("camera", "first_countdown", fallback=5)
# "direct": the camera draws the live view itself through the GPU (smooth).
# "classic": the older, slower live view drawn by this app.
DIRECT_PREVIEW = config.get("camera", "preview", fallback="direct").strip().lower() != "classic"
MIRROR_PREVIEW = config.getboolean("camera", "mirror_preview", fallback=True)
FOCUS = config.get("camera", "focus", fallback="auto")
LOGO_PATH = config.get("camera", "logo_path", fallback="") or None
MOCK_CAMERA = config.getboolean("camera", "mock_camera", fallback=False)
BUTTON_PIN = config.getint("camera", "button_pin", fallback=17)

uploader = GalleryUploader(config)
PARTY_GALLERY_URL = f"{uploader.website_base_url}/?event={uploader.event_slug}"

# Tk isn't thread-safe: background threads (uploads, the GPIO button)
# only ever talk to the UI by posting events here, drained on the Tk
# thread by poll_events().
events = queue.Queue()

# Sessions whose upload thread is running right now. Sessions are queued in
# pending.py *before* uploading (so a crash can't orphan them), which means
# the periodic retry would otherwise re-upload a session still in flight --
# doubling traffic on the very wifi that's already struggling.
_upload_claims = UploadClaims()

# A queue-less failure needs operator action. Keep it visible when a later
# session is active, then restore it the next time the booth returns idle.
_operator_alert = StickyAlert()

try:
    from gpiozero import Button as GPIOButton

    # Physical trigger button: signal on BCM pin BUTTON_PIN (default
    # GPIO17 / physical pin 11), other leg to any GND (e.g. physical
    # pin 9). Internal pull-up means a plain push-to-make button needs
    # no external resistor. Falls back to on-screen-only if no button
    # is wired (e.g. developing off-Pi).
    capture_button = GPIOButton(BUTTON_PIN, bounce_time=0.2)
    capture_button.when_pressed = lambda: events.put(("button",))
except Exception:
    capture_button = None


# ---- window & layout ----

window = tk.Tk()
window.title("Photo Booth")
window.configure(bg=BG)
# Kiosk mode: no window manager is running, so "-fullscreen" (a WM hint)
# has nothing to act on it. Size and place the window to the screen directly.
screen_w = window.winfo_screenwidth()
screen_h = window.winfo_screenheight()
window.geometry(f"{screen_w}x{screen_h}+0+0")
window.bind("<Escape>", lambda e: window.destroy())

# Three fixed bands placed at absolute coordinates -- header (event title),
# stage (everything visual, rendered as one image by screens.py), footer
# (status, button, logo) -- so no screen state can push another off the display.
# The header carries the instruction, in the largest type on the screen --
# the branding is already on the logo badge in the footer, so repeating the
# event title up here just spent the most legible row on saying it twice.
HEADER_H = max(110, screen_h // 7)
# Tall enough for the button, the big arrow pointing down at the real one,
# and a logo badge with some presence.
FOOTER_H = max(160, screen_h // 5)
STAGE = (screen_w, screen_h - HEADER_H - FOOTER_H)
# While posing, the live view takes the whole screen rather than the middle
# band -- the frame inside this shorter stage is height-limited, so giving it the
# header and footer rows back makes it noticeably bigger to frame yourself in.
OVERLAY_STAGE = (screen_w, screen_h)
PREVIEW_SIZE = screens.fit(RESOLUTION, (OVERLAY_STAGE[0] - 16, OVERLAY_STAGE[1] - 16))

# Raise the QR code off centre so it sits at a comfortable height to scan.
# Derived from the display's reported physical size rather than hardcoded, so
# it stays 0.6" on whatever screen the booth is plugged into.
_screen_mm_h = window.winfo_screenmmheight() or 249
QR_LIFT_PX = int(0.60 * (screen_h / (_screen_mm_h / 25.4)))

# The header speaks for the current state: telling someone to press the
# button while they're looking at photos they just took reads as an error.
HEADLINE_IDLE = (f"Hold the button for {NUM_PHOTOS} photos",
                 f"Look at the camera — {NUM_PHOTOS} shots, 3-2-1 each")
HEADLINE_READY = ("Your photos are ready!", "Scan the code to take them home")
HEADLINE_SAVED = ("Photos saved!", "They'll upload as soon as the wifi is back")

header = tk.Frame(window, bg=BG)
header.place(x=0, y=0, width=screen_w, height=HEADER_H)
headline_label = tk.Label(
    header, text=HEADLINE_IDLE[0], font=("Helvetica", 44, "bold"), bg=BG, fg=FG,
)
headline_label.pack(pady=(14, 0))
subhead_label = tk.Label(
    header, text=HEADLINE_IDLE[1], font=("Helvetica", 20, "bold"), bg=BG, fg=HINT,
)
subhead_label.pack(pady=(2, 0))


def set_headline(pair):
    headline_label.config(text=pair[0])
    subhead_label.config(text=pair[1])

stage_photo = ImageTk.PhotoImage("RGB", STAGE)
stage_label = tk.Label(window, image=stage_photo, bg=BG, bd=0, highlightthickness=0)
stage_label.place(x=0, y=HEADER_H, width=STAGE[0], height=STAGE[1])

# One full-screen layer, used for both the live view while posing and the
# reveal afterwards. Taking the whole screen rather than just the middle band
# is what makes each of them big: the frame inside a shorter stage is
# height-limited, so the header and footer rows were pure cost.
overlay_photo = ImageTk.PhotoImage("RGB", OVERLAY_STAGE)
overlay_label = tk.Label(window, image=overlay_photo, bg=BG, bd=0, highlightthickness=0)

footer = tk.Frame(window, bg=BG)
footer.place(x=0, y=HEADER_H + STAGE[1], width=screen_w, height=FOOTER_H)
footer.columnconfigure(0, weight=1, uniform="side")
footer.columnconfigure(1, weight=0)
footer.columnconfigure(2, weight=1, uniform="side")
footer.rowconfigure(0, weight=1)

# Bottom left, mirroring the logo badge: whether the booth can actually reach
# S3 right now. Photos are never lost when it can't -- they queue and retry --
# but it is the one thing worth knowing at a glance while running an event.
status_column = tk.Frame(footer, bg=BG)
status_column.grid(row=0, column=0, sticky="w", padx=24)

net_label = tk.Label(
    status_column, text="● Checking…", font=("Helvetica", 16, "bold"),
    bg=BG, fg=MUTED, anchor="w",
)
net_label.pack(anchor="w")

status_label = tk.Label(
    status_column, text="", font=("Helvetica", 15), bg=BG, fg=WARN,
    anchor="w", justify="left", wraplength=screen_w // 3 - 60,
)
status_label.pack(anchor="w", pady=(2, 0))

# Button sits high in the footer with an arrow beneath it, pointing down at
# the physical button on the booth so guests know what to actually press.
button_column = tk.Frame(footer, bg=BG)
button_column.grid(row=0, column=1, sticky="n", pady=(4, 0))

button_take_photos = tk.Button(
    button_column,
    text=BUTTON_IDLE_TEXT,
    font=("Helvetica", 18, "bold"),
    command=lambda: start_session(),
    bg=ACCENT, fg="white", activebackground=ACCENT_ACTIVE, activeforeground="white",
    disabledforeground="#cfd8ff", bd=0, highlightthickness=0, padx=36, pady=10,
)
button_take_photos.pack()

arrow_label = tk.Label(
    button_column, text="▼", font=("Helvetica", 60, "bold"), bg=BG, fg=ACCENT
)
arrow_label.pack(pady=(14, 0))  # sits clear of the button, closer to the real one

ARROW_BLINK_MS = 600
_arrow_on = [True]


def blink_arrow():
    """Pulse the arrow so it draws the eye to the physical button. Kept off
    state['timers'] so cancel_timers() during a session can't stop it."""
    _arrow_on[0] = not _arrow_on[0]
    arrow_label.config(fg=ACCENT if _arrow_on[0] else BG)
    window.after(ARROW_BLINK_MS, blink_arrow)

if os.path.exists("mtm.png"):
    # On a white disc so the black mark stays legible against the dark ground.
    logo_photo = ImageTk.PhotoImage(screens.logo_badge("mtm.png", FOOTER_H - 16))
    tk.Label(footer, image=logo_photo, bg=BG, bd=0).grid(row=0, column=2, sticky="e", padx=28)


def show(img):
    stage_photo.paste(img)


def show_overlay(img):
    overlay_photo.paste(img)
    if not overlay_label.winfo_ismapped():
        overlay_label.place(x=0, y=0, width=OVERLAY_STAGE[0], height=OVERLAY_STAGE[1])
        overlay_label.lift()


def hide_overlay():
    overlay_label.place_forget()


def set_status(text, color=WARN):
    status_label.config(text=text, fg=color)


# ---- session state machine ----

state = {
    "phase": "idle",  # idle | capturing | collage | qr | notice
    "timers": [],
    "session_id": None,
    "files": [],
    "upload": None,  # None while in flight, else ("ok", url) or ("fail", error)
    "collage_done": False,
    "captured_at": None,
    "capture_warning": None,
    "queue_persisted": False,
}


def schedule(ms, fn):
    state["timers"].append(window.after(ms, fn))


def cancel_timers():
    for t in state["timers"]:
        window.after_cancel(t)
    state["timers"].clear()


def refresh_pending_status():
    try:
        count = len(pending.load())
    except pending.PendingQueueError as exc:
        _operator_alert.set(f"Upload queue problem: {exc}")
        set_status(_operator_alert.get(), ERR)
        return
    if _operator_alert.get():
        set_status(_operator_alert.get(), ERR)
    else:
        set_status(f"{count} session(s) waiting to upload…" if count else "")


def go_idle():
    cancel_timers()
    hide_overlay()  # belt and braces if a session ended unusually
    set_headline(HEADLINE_IDLE)
    state.update(
        phase="idle",
        session_id=None,
        files=[],
        upload=None,
        collage_done=False,
        captured_at=None,
        capture_warning=None,
        queue_persisted=False,
    )
    show(screens.render_qr_screen(
        STAGE, PARTY_GALLERY_URL,
        "Scan to see everyone's photos from the party",
        EVENT_HASHTAG,  # instruction moved to the header, so this slot is free
        lift=QR_LIFT_PX,
    ))
    button_take_photos.config(state=tk.NORMAL, text=BUTTON_IDLE_TEXT)
    refresh_pending_status()


# Live-view callbacks. capture_images() blocks the Tk thread for the whole
# countdown/shutter sequence, so each callback repaints via window.update(),
# which also lets Tk service events (button, Escape, timers) meanwhile.
live = {"frame": None, "count": None, "label": ""}


def _redraw_live():
    show_overlay(
        screens.render_preview(OVERLAY_STAGE, live["frame"], live["count"], live["label"])
    )
    window.update()


def on_shot(i, n):
    live["label"] = f"Photo {i} of {n}"


def on_countdown(count):
    live["count"] = count
    _redraw_live()


def on_preview(frame):
    live["frame"] = frame
    _redraw_live()


def live_overlay(count, shot):
    """Layer drawn over the camera's own live view (direct preview)."""
    if shot is not None:
        return screens.render_live_overlay(OVERLAY_STAGE, None, live["label"], shot)
    # Half size: the GPU stretches it, and a smaller upload keeps the live
    # view from hitching each time the number changes.
    half = (OVERLAY_STAGE[0] // 2, OVERLAY_STAGE[1] // 2)
    return screens.render_live_overlay(half, count, live["label"])


def start_session():
    if state["phase"] not in ("idle", "qr", "notice"):
        return  # ignore presses while capturing/uploading
    cancel_timers()
    state.update(
        phase="capturing",
        session_id=uuid.uuid4().hex[:8],
        files=[],
        upload=None,
        collage_done=False,
        captured_at=time.time(),
        capture_warning=None,
        queue_persisted=False,
    )
    button_take_photos.config(state=tk.DISABLED, text="Taking photos…")
    set_status("")
    live.update(frame=None, count=None, label="Get ready!")
    _redraw_live()

    capture_warning = None
    try:
        files = capture_images(
            NUM_PHOTOS,
            resolution=RESOLUTION,
            on_countdown=on_countdown,
            on_preview=on_preview,
            on_shot=on_shot,
            session_id=state["session_id"],
            preview_size=PREVIEW_SIZE,
            focus=FOCUS,
            countdown=COUNTDOWN,
            first_countdown=FIRST_COUNTDOWN,
            mirror_preview=MIRROR_PREVIEW,
            overlay=live_overlay if DIRECT_PREVIEW else None,
            screen_size=OVERLAY_STAGE,
            on_tick=window.update,
            mock_camera=MOCK_CAMERA,
        )
    except CaptureSequenceError as exc:
        # Preserve and upload every JPEG that reached disk before the camera,
        # preview callback, or cleanup failed.
        files = exc.files
        capture_warning = str(exc.cause)
    except Exception as exc:
        hide_overlay()
        set_status(f"Camera problem: {exc}", ERR)
        state["phase"] = "notice"
        schedule(FAILURE_NOTICE_MS, go_idle)
        return

    hide_overlay()

    # Build a shareable grid, but never sacrifice the individual shots if
    # collage generation or logo stamping fails.
    try:
        collage_path = save_collage(
            files, f"pics/{state['session_id']}-collage.jpg", size=collage_size(RESOLUTION, COLLAGE_SAVE_WIDTH)
        )
        try:
            stamp_logo(collage_path, LOGO_PATH, COLLAGE_LOGO_WIDTH, anchor="center")
        except Exception as exc:
            print(f"collage logo failed, keeping the plain collage: {exc}")
        files = files + [collage_path]
    except Exception as exc:
        print(f"collage save failed, continuing with individual photos: {exc}")

    session_id = state["session_id"]
    captured_at = state["captured_at"]

    # Claim the session before journaling or rendering. The retry thread can
    # never race ahead and upload unbranded files during this interval.
    if not _upload_claims.claim(session_id):
        raise RuntimeError(f"session {session_id} is already uploading")

    queue_error = None
    try:
        pending.add(session_id, uploader.event_slug, files, captured_at=captured_at)
        queue_persisted = True
    except pending.PendingQueueError as exc:
        # The JPEGs are already on disk. Continue the direct upload and keep
        # the booth usable, but make the loss of automatic retry explicit.
        queue_persisted = False
        queue_error = str(exc)
        _operator_alert.set(f"Upload queue problem: {exc}")
        print(f"could not journal session {session_id}: {exc}")

    state.update(
        phase="collage",
        files=files,
        capture_warning=capture_warning,
        queue_persisted=queue_persisted,
    )
    if queue_error:
        reveal_status = "Storage warning — attempting direct upload"
    elif capture_warning:
        reveal_status = f"Camera stopped early — saving {len(individual_photo_paths(files))} photo(s)"
    else:
        reveal_status = "Uploading your photos…"
    show_reveal(reveal_status)
    button_take_photos.config(text="Uploading…")
    set_status(f"Upload queue problem: {queue_error}" if queue_error else "Uploading your photos…",
               ERR if queue_error else WARN)

    worker = threading.Thread(
        target=_upload_worker,
        args=(session_id, files, captured_at, queue_persisted),
        daemon=True,
    )
    try:
        worker.start()
    except Exception as exc:
        _upload_claims.release(session_id)
        state["upload"] = ("fail", exc)
    schedule(COLLAGE_DISPLAY_MS, _collage_done)


def show_reveal(status):
    """Redraw the reveal with a new status line."""
    photos = individual_photo_paths(state["files"])
    if not photos:
        return
    # Show the saved 4-up itself: one logo over the centre. Rebuilding the grid
    # from the individual shots would show their corner logos four times (or
    # none, before they are stamped) and never the centred one.
    collages = [path for path in state["files"] if path.endswith("-collage.jpg")]
    if collages and os.path.exists(collages[0]):
        photos = collages[:1]
    show_overlay(
        screens.render_collage(
            OVERLAY_STAGE, photos, caption="Here are your photos!", status=status
        )
    )


def _upload_worker(session_id, files, captured_at, queue_persisted):
    # Branding is idempotent (the JPEG carries a marker), so a retry after a
    # crash safely resumes the remaining files without stacking logos.
    branding_failures = stamp_logos_best_effort(
        individual_photo_paths(files), LOGO_PATH, PHOTO_LOGO_WIDTH
    )
    if branding_failures:
        events.put((
            "operator_warning",
            f"Logo branding failed for {len(branding_failures)} photo(s); "
            "the session was still uploaded.",
        ))

    try:
        url = uploader.upload_session(
            files, session_id=session_id, captured_at=captured_at
        )
        events.put(("upload", session_id, files, queue_persisted, "ok", url))
    except Exception as exc:
        events.put(("upload", session_id, files, queue_persisted, "fail", exc))


def _collage_done():
    state["collage_done"] = True
    if state["phase"] == "collage" and state["upload"] is None:
        # Upload still in flight: give it a bounded grace period rather than
        # holding the booth hostage to dead venue wifi. The session is
        # already queued, so the background retry finishes the job if the
        # upload can't.
        schedule(UPLOAD_GRACE_MS, _upload_grace_expired)
    _advance_after_collage()


def _upload_grace_expired():
    if state["phase"] != "collage" or state["upload"] is not None:
        return  # the upload resolved in time; this timer is stale
    state["phase"] = "notice"
    hide_overlay()
    set_headline(HEADLINE_SAVED)
    button_take_photos.config(state=tk.NORMAL, text=BUTTON_IDLE_TEXT)
    if state["queue_persisted"]:
        set_status(
            "Photos saved! They'll finish uploading in the background — "
            "scan the party code later to find them."
        )
    else:
        set_status(
            "Storage warning: direct upload is still running, but automatic retry is unavailable.",
            ERR,
        )
    schedule(FAILURE_NOTICE_MS, go_idle)


def _advance_after_collage():
    """Move on from the collage once BOTH its display time is up and the
    upload has finished, one way or the other."""
    if state["phase"] != "collage" or not state["collage_done"] or state["upload"] is None:
        return
    outcome, payload = state["upload"]
    if outcome == "ok":
        state["phase"] = "qr"
        hide_overlay()
        set_headline(HEADLINE_READY)
        show(screens.render_qr_screen(
            STAGE, payload, "Scan to view & download your photos",
            EVENT_HASHTAG, lift=QR_LIFT_PX,
        ))
        set_status("")
        # The next guest can start while this QR is up.
        button_take_photos.config(state=tk.NORMAL, text=BUTTON_IDLE_TEXT)
        schedule(SESSION_QR_DISPLAY_MS, go_idle)
    else:
        state["phase"] = "notice"
        hide_overlay()
        set_headline(HEADLINE_SAVED)
        button_take_photos.config(state=tk.NORMAL, text=BUTTON_IDLE_TEXT)
        if state["queue_persisted"]:
            set_status(
                "Saved! Your photos will upload automatically once the wifi is back. "
                f"({str(payload)[:80]})"
            )
        else:
            set_status(
                "Upload failed and the retry queue is unavailable. "
                f"Photos remain in pics/. ({str(payload)[:80]})",
                ERR,
            )
        schedule(FAILURE_NOTICE_MS, go_idle)


def poll_events():
    """Drain background events without letting one storage error kill polling."""
    try:
        while True:
            try:
                ev = events.get_nowait()
            except queue.Empty:
                break
            kind = ev[0]
            if kind == "button":
                start_session()
            elif kind == "upload":
                _, session_id, files, queue_persisted, outcome, payload = ev
                cleanup_error = None
                try:
                    if outcome == "ok" and queue_persisted:
                        pending.remove(session_id)
                except Exception as exc:
                    cleanup_error = exc
                    _operator_alert.set(f"Upload queue problem: {exc}")
                    print(f"could not clear uploaded session {session_id}: {exc}")
                finally:
                    # Keep ownership through queue cleanup. Retry workers also
                    # revalidate after claiming, so stale snapshots cannot
                    # resend a session completed by this foreground upload.
                    _upload_claims.release(session_id)

                if outcome == "ok":
                    set_online(True)
                elif not queue_persisted:
                    _operator_alert.set(
                        "A background upload failed without a durable retry record; "
                        "photos remain in pics/."
                    )

                if session_id == state["session_id"]:
                    state["upload"] = (outcome, payload)
                    if state["phase"] == "collage":
                        if outcome == "ok":
                            reveal_status = "Uploaded!"
                        elif queue_persisted:
                            reveal_status = "Saved — they'll upload when the wifi is back"
                        else:
                            reveal_status = "Upload failed — automatic retry unavailable"
                        show_reveal(reveal_status)
                    _advance_after_collage()
                    if cleanup_error:
                        set_status(_operator_alert.get(), ERR)
                elif state["phase"] == "idle":
                    refresh_pending_status()
            elif kind == "net":
                set_online(ev[1])
            elif kind == "operator_warning":
                _operator_alert.set(ev[1])
                if state["phase"] == "idle":
                    set_status(_operator_alert.get(), ERR)
            elif kind == "queue_error":
                _operator_alert.set(f"Upload queue problem: {ev[1]}")
                set_status(_operator_alert.get(), ERR)
            elif kind == "retry_done":
                if len(ev) > 1 and ev[1]:
                    _operator_alert.set(ev[1])
                if state["phase"] == "idle":
                    refresh_pending_status()
    except Exception as exc:
        # Tk reports callback exceptions and then stops that callback. Catching
        # here guarantees GPIO, network, and upload events continue next tick.
        print(f"event processing error: {exc}")
        try:
            set_status(f"Booth event error: {exc}", ERR)
        except Exception:
            pass
    finally:
        window.after(EVENT_POLL_MS, poll_events)


# ---- upload retry queue (background thread) ----

def retry_pending_uploads():
    """Retry complete sessions; never call a partial set successful."""
    try:
        records = pending.load()
    except pending.PendingQueueError as exc:
        events.put(("queue_error", exc))
        events.put(("retry_done", "Upload queue could not be read; retries are paused."))
        return

    issues = []
    for snapshot in records:
        session_id = snapshot["session_id"]
        try:
            with claimed_current_record(session_id, _upload_claims, pending.load) as current:
                if current is None:
                    continue

                missing = [path for path in current["files"] if not os.path.exists(path)]
                if missing:
                    issues.append(
                        f"Session {session_id} is still queued but missing {len(missing)} file(s)."
                    )
                    continue

                try:
                    branding_failures = stamp_logos_best_effort(
                        individual_photo_paths(current["files"]), LOGO_PATH, PHOTO_LOGO_WIDTH
                    )
                    if branding_failures:
                        issues.append(
                            f"Logo branding failed for {len(branding_failures)} photo(s); "
                            "the session uploaded without complete branding."
                        )
                    uploader.upload_session(
                        current["files"],
                        session_id=session_id,
                        event_slug=current["event_slug"],
                        captured_at=current.get("captured_at"),
                    )
                    pending.remove(session_id)
                except pending.PendingQueueError as exc:
                    issues.append(f"Could not update upload queue: {exc}")
                except Exception:
                    pass  # network still unavailable; retain the complete record
        except pending.PendingQueueError as exc:
            issues.append(f"Could not re-read upload queue: {exc}")

    message = issues[0] if issues else ""
    if len(issues) > 1:
        message += f" (+{len(issues) - 1} more)"
    events.put(("retry_done", message))


# ---- connectivity indicator ----

# Probe S3 itself, not just the wifi association: venue networks routinely
# associate fine and then hold everything behind a captive portal, which would
# read as "online" while every upload fails.
S3_PROBE_HOST = f"s3.{config.get('aws', 'region', fallback='us-east-1')}.amazonaws.com"


def _net_probe():
    try:
        socket.create_connection((S3_PROBE_HOST, 443), timeout=5).close()
        events.put(("net", True))
    except OSError:
        events.put(("net", False))


_net_thread = [None]


def periodic_net_check():
    t = _net_thread[0]
    if not (t and t.is_alive()):
        t = threading.Thread(target=_net_probe, daemon=True)
        _net_thread[0] = t
        t.start()
    window.after(NET_CHECK_MS, periodic_net_check)


def set_online(ok):
    net_label.config(text="● Online" if ok else "● Offline — photos will queue",
                     fg=OK if ok else ERR)


_retry_thread = [None]


def periodic_retry():
    t = _retry_thread[0]
    if not (t and t.is_alive()):
        t = threading.Thread(target=retry_pending_uploads, daemon=True)
        _retry_thread[0] = t
        t.start()
    window.after(RETRY_INTERVAL_MS, periodic_retry)


if DIRECT_PREVIEW and not MOCK_CAMERA:
    # Several seconds on a Pi 3, paid once here rather than in front of the
    # first guest. On failure the classic live view is used instead.
    camera.warm_up_direct_preview()

go_idle()
blink_arrow()
window.after(EVENT_POLL_MS, poll_events)
window.after(300, periodic_net_check)  # show real connectivity promptly at boot
window.after(2000, periodic_retry)  # give the app a moment to draw first

window.mainloop()
