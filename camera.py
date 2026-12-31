"""Photo capture using Picamera2 with an explicit development mock mode."""

import glob
import math
import os
import time
import uuid

from PIL import Image, ImageDraw

from collage import load_scaled

try:
    from picamera2 import Picamera2

    HAVE_PICAMERA2 = True
    PICAMERA2_IMPORT_ERROR = None
except (ImportError, RuntimeError) as exc:
    HAVE_PICAMERA2 = False
    PICAMERA2_IMPORT_ERROR = exc

COUNTDOWN_FROM = 3
# The first photo gets a longer count: guests are still walking from the
# button into the frame.
FIRST_COUNTDOWN_FROM = 5
HOLD_SECONDS = 1.0


class CaptureSequenceError(RuntimeError):
    """Capture failed after one or more JPEGs reached local storage."""

    def __init__(self, files, cause):
        self.files = list(files)
        self.cause = cause
        super().__init__(f"capture stopped after {len(self.files)} photo(s): {cause}")


def _fit(size, box):
    scale = min(box[0] / size[0], box[1] / size[1])
    return (max(1, int(size[0] * scale)), max(1, int(size[1] * scale)))


def _focus_controls(camera_controls, focus):
    """Controls for [camera] focus: "auto", or a fixed lens position in
    dioptres (1 / metres). Empty for fixed-focus sensors such as the imx219."""
    if "AfMode" not in camera_controls:
        return {}
    from libcamera import controls

    if str(focus).strip().lower() != "auto":
        try:
            position = float(focus)
        except ValueError:
            print(f"unknown focus setting {focus!r}, using autofocus")
        else:
            return {"AfMode": controls.AfModeEnum.Manual, "LensPosition": position}
    return {"AfMode": controls.AfModeEnum.Continuous}


def _captured_session_files(session_id):
    """Find shots already committed to disk, including a shutter that saved
    its JPEG before a later preview decode or callback failed."""

    def shot_number(path):
        stem = os.path.splitext(os.path.basename(path))[0]
        try:
            return int(stem.rsplit("-", 1)[1])
        except (IndexError, ValueError):
            return 10**9

    return sorted(glob.glob(f"pics/{session_id}-[0-9]*.jpg"), key=shot_number)


def _raise_with_captured_files(session_id, cause):
    files = _captured_session_files(session_id)
    if files:
        raise CaptureSequenceError(files, cause) from cause
    raise cause


def _run_sequence(
    num_images, grab_frame, take_photo, on_countdown, on_preview, on_shot, warmup, hold,
    countdowns=None,
    mirror_preview=False,
    wait=time.sleep,
    mirror_review=False,
):
    """Run the countdown/shutter choreography shared by real and mock cameras.

    With grab_frame=None the camera draws its own live view, so this only
    waits (through `wait`, which can keep the UI serviced)."""

    def stream_for(seconds):
        deadline = time.monotonic() + seconds
        if on_preview and grab_frame is not None:
            while time.monotonic() < deadline:
                frame = grab_frame()
                if mirror_preview:
                    # Live view only, so moving right moves right on screen.
                    # The saved photos are never flipped.
                    frame = frame.transpose(Image.FLIP_LEFT_RIGHT)
                on_preview(frame)
        else:
            wait(seconds)

    if countdowns is None:
        countdowns = (FIRST_COUNTDOWN_FROM, COUNTDOWN_FROM)
    image_files = []
    stream_for(warmup)
    for i in range(num_images):
        if on_shot:
            on_shot(i + 1, num_images)
        for count in range(countdowns[0] if i == 0 else countdowns[1], 0, -1):
            if on_countdown:
                on_countdown(count)
            stream_for(1.0)
        if on_countdown:
            on_countdown(None)
        path, shot = take_photo(i)
        image_files.append(path)
        if on_preview:
            # Shown like the mirror the guest just posed in. Only this
            # on-screen copy is flipped, never the saved file.
            on_preview(shot.transpose(Image.FLIP_LEFT_RIGHT) if mirror_review else shot)
            wait(hold)
    return image_files


def _photo_taker(picam2, resolution, session_id, focus, focus_controls, review_box):
    """Return take_photo(i) -> (path, review image no larger than review_box)."""

    def take_photo(i):
        path = f"pics/{session_id}-{i}.jpg"
        still_controls = focus_controls
        if focus_controls and str(focus).strip().lower() == "auto":
            # The mode switch restarts the camera, so hold the lens where
            # the live view last focused instead of starting a new scan.
            position = picam2.capture_metadata().get("LensPosition")
            if position is not None:
                still_controls = _focus_controls(picam2.camera_controls, position)
        still_config = picam2.create_still_configuration(
            main={"size": resolution}, buffer_count=1, controls=still_controls
        )
        picam2.switch_mode_and_capture_file(still_config, path)
        shot = load_scaled(path, review_box)
        shot.thumbnail(review_box)
        return path, shot

    return take_photo


class _DirectPreviewUnavailable(RuntimeError):
    """The camera-drawn live view could not start; nothing was captured."""


# None = untried, True = warmed up, False = failed (use the Tk live view).
DIRECT_PREVIEW_OK = None
PREVIEW_FRAME_US = 33333  # 30 fps live view


def _direct_preview_parts():
    # Picamera2's GL preview must be the first importer of PyOpenGL: it selects
    # the EGL platform on import, and any earlier import aborts the process.
    from libcamera import Transform
    from picamera2 import Preview

    return Preview, Transform


def warm_up_direct_preview():
    """Pay the one-off Qt/GL start-up cost (several seconds on a Pi 3) at boot
    instead of in front of the first guest. Returns whether it is usable."""
    global DIRECT_PREVIEW_OK
    if not HAVE_PICAMERA2:
        DIRECT_PREVIEW_OK = False
        return False
    try:
        Preview, _ = _direct_preview_parts()
        picam2 = Picamera2()
        try:
            picam2.configure(
                picam2.create_preview_configuration(main={"size": (640, 360)}, buffer_count=2)
            )
            picam2.start_preview(Preview.QTGL, x=0, y=0, width=32, height=18)
            picam2.start()
            time.sleep(0.5)
            picam2.stop_preview()
            picam2.stop()
        finally:
            picam2.close()
        DIRECT_PREVIEW_OK = True
        print("direct preview ready", flush=True)
    except Exception as exc:
        print(f"direct preview unavailable, using the Tk live view: {exc}", flush=True)
        DIRECT_PREVIEW_OK = False
    return DIRECT_PREVIEW_OK


def _capture_with_direct_preview(
    num_images, resolution, screen_size, overlay, on_shot, on_tick, session_id,
    focus="auto",
    countdowns=None,
    mirror_preview=False,
):
    """Capture with the camera drawing its live view straight to the screen
    through the GPU (30 fps on a Pi 3, against ~12 through Tk).

    `overlay(count, shot)` returns the RGBA image to lay over the live view --
    the countdown number, or the photo just taken -- or None for nothing. The
    mirror flip is applied to the live view only, never to overlays or files."""
    try:
        import numpy as np

        Preview, Transform = _direct_preview_parts()
        picam2 = Picamera2()
    except Exception as exc:
        raise _DirectPreviewUnavailable(str(exc)) from exc

    result = None
    failure = None
    unavailable = None
    preview_started = False

    try:
        full_fov_raw = (resolution[0] // 2, resolution[1] // 2)
        fitted = _fit(resolution, screen_size)
        preview_main = (max(2, fitted[0] & ~1), max(2, fitted[1] & ~1))
        focus_controls = _focus_controls(picam2.camera_controls, focus)
        preview_controls = dict(
            focus_controls, FrameDurationLimits=(PREVIEW_FRAME_US, PREVIEW_FRAME_US)
        )
        try:
            preview_config = picam2.create_preview_configuration(
                main={"size": preview_main},
                raw={"size": full_fov_raw},
                buffer_count=3,
                controls=preview_controls,
            )
        except Exception:
            preview_config = picam2.create_preview_configuration(
                main={"size": preview_main}, buffer_count=3, controls=preview_controls
            )
        picam2.configure(preview_config)
        try:
            picam2.start_preview(
                Preview.QTGL,
                x=0,
                y=0,
                width=screen_size[0],
                height=screen_size[1],
                transform=Transform(hflip=1 if mirror_preview else 0),
            )
        except Exception as exc:
            unavailable = exc
            raise
        preview_started = True
        os.makedirs("pics", exist_ok=True)

        def show(count=None, shot=None):
            # Never lose a photo over the countdown number.
            try:
                image = overlay(count, shot)
                picam2.set_overlay(
                    None if image is None else np.ascontiguousarray(image.convert("RGBA"))
                )
            except Exception as exc:
                print(f"preview overlay failed: {exc}", flush=True)

        def wait(seconds):
            deadline = time.monotonic() + seconds
            while True:
                if on_tick:
                    on_tick()
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return
                time.sleep(min(0.05, remaining))

        take_photo = _photo_taker(
            picam2, resolution, session_id, focus, focus_controls, screen_size
        )
        picam2.start()
        result = _run_sequence(
            num_images,
            None,
            take_photo,
            show,
            lambda shot: show(None, shot),
            on_shot,
            warmup=1.5,
            hold=HOLD_SECONDS,
            countdowns=countdowns,
            wait=wait,
            mirror_review=mirror_preview,
        )
    except Exception as exc:
        failure = exc

    if preview_started:
        try:
            picam2.stop_preview()
        except Exception as exc:
            if failure is None:
                failure = exc
    try:
        picam2.stop()
    except Exception as exc:
        if failure is None:
            failure = exc
    try:
        picam2.close()
    except Exception as exc:
        if failure is None:
            failure = exc

    if unavailable is not None:
        raise _DirectPreviewUnavailable(str(unavailable)) from unavailable
    if failure is not None:
        _raise_with_captured_files(session_id, failure)
    return result


def _capture_with_picamera2(
    num_images, resolution, preview_size, on_countdown, on_preview, on_shot, session_id,
    focus="auto",
    countdowns=None,
    mirror_preview=False,
):
    picam2 = Picamera2()
    result = None
    failure = None

    try:
        # Asking for a raw stream at half the still resolution selects a
        # binned full-width mode (imx219, and imx708 at 3840x2160), keeping
        # preview and still fields of view aligned. Unknown sensors fall back to Picamera2's
        # automatic mode selection.
        full_fov_raw = (resolution[0] // 2, resolution[1] // 2)
        # Even dimensions only: the camera rounds an odd size down, and a
        # frame that then mismatches would be resized on every preview frame.
        fitted = _fit(resolution, preview_size)
        preview_main = (max(2, fitted[0] & ~1), max(2, fitted[1] & ~1))
        focus_controls = _focus_controls(getattr(picam2, "camera_controls", {}), focus)
        try:
            preview_config = picam2.create_video_configuration(
                main={"size": preview_main, "format": "RGB888"},
                raw={"size": full_fov_raw},
                display=None,
                buffer_count=3,
                controls=focus_controls,
            )
        except Exception:
            preview_config = picam2.create_video_configuration(
                main={"size": preview_main, "format": "RGB888"},
                display=None,
                buffer_count=3,
                controls=focus_controls,
            )

        os.makedirs("pics", exist_ok=True)

        def grab_frame():
            frame = picam2.capture_image("main")
            # Resizing costs more than the capture itself on a Pi 3, so only
            # do it when the frame would not fit the preview area.
            if frame.width > preview_size[0] or frame.height > preview_size[1]:
                frame = frame.resize(preview_size, Image.BILINEAR)
            return frame

        take_photo = _photo_taker(
            picam2, resolution, session_id, focus, focus_controls, preview_size
        )

        picam2.configure(preview_config)
        picam2.start()
        result = _run_sequence(
            num_images,
            grab_frame,
            take_photo,
            on_countdown,
            on_preview,
            on_shot,
            warmup=1.5,
            hold=HOLD_SECONDS,
            countdowns=countdowns,
            mirror_preview=mirror_preview,
            mirror_review=mirror_preview,
        )
    except Exception as exc:
        failure = exc

    try:
        picam2.stop()
    except Exception as exc:
        if failure is None:
            failure = exc
    try:
        picam2.close()
    except Exception as exc:
        if failure is None:
            failure = exc

    if failure is not None:
        _raise_with_captured_files(session_id, failure)
    return result


def _capture_with_mock(
    num_images, resolution, preview_size, on_countdown, on_preview, on_shot, session_id,
    countdowns=None,
    mirror_preview=False,
):
    os.makedirs("pics", exist_ok=True)
    t0 = time.monotonic()

    def synth(size, label):
        w, h = size
        elapsed = time.monotonic() - t0
        img = Image.new("RGB", size, (30, 60, 110))
        draw = ImageDraw.Draw(img)
        x = int((w - w // 8) * (0.5 + 0.5 * math.sin(elapsed * 2)))
        draw.rectangle(
            [x, h // 2 - h // 10, x + w // 8, h // 2 + h // 10], fill=(240, 200, 60)
        )
        draw.text((20, 20), label, fill="white")
        return img

    def grab_frame():
        time.sleep(0.03)
        return synth(preview_size, "MOCK PREVIEW")

    def take_photo(i):
        path = f"pics/{session_id}-{i}.jpg"
        synth(resolution, f"MOCK PHOTO {i + 1}").save(path)
        shot = Image.open(path).resize(preview_size, Image.BILINEAR)
        return path, shot

    try:
        return _run_sequence(
            num_images,
            grab_frame,
            take_photo,
            on_countdown,
            on_preview,
            on_shot,
            warmup=0.3,
            hold=0.5,
            countdowns=countdowns,
            mirror_preview=mirror_preview,
            mirror_review=mirror_preview,
        )
    except Exception as exc:
        _raise_with_captured_files(session_id, exc)


def capture_images(
    num_images,
    resolution=(1920, 1080),
    on_countdown=None,
    on_preview=None,
    on_shot=None,
    session_id=None,
    preview_size=None,
    mock_camera=False,
    focus="auto",
    countdown=None,
    first_countdown=None,
    mirror_preview=False,
    overlay=None,
    screen_size=None,
    on_tick=None,
):
    """Capture photos and return their local paths.

    Mock capture must be explicitly enabled. A production Pi with a broken
    Picamera2/libcamera installation therefore fails visibly instead of
    uploading generated placeholder images to the event gallery.
    """
    session_id = session_id or uuid.uuid4().hex[:8]
    preview_size = preview_size or _fit(resolution, (960, 540))

    if mock_camera:
        implementation = _capture_with_mock
    elif HAVE_PICAMERA2:
        implementation = _capture_with_picamera2
    else:
        detail = f": {PICAMERA2_IMPORT_ERROR}" if PICAMERA2_IMPORT_ERROR else ""
        raise RuntimeError(
            "Picamera2 is unavailable"
            f"{detail}. Set [camera] mock_camera = true only for development."
        )

    countdowns = (
        FIRST_COUNTDOWN_FROM if first_countdown is None else first_countdown,
        COUNTDOWN_FROM if countdown is None else countdown,
    )
    global DIRECT_PREVIEW_OK
    if (
        implementation is _capture_with_picamera2
        and overlay is not None
        and screen_size
        and DIRECT_PREVIEW_OK is not False
    ):
        try:
            print(f"session {session_id}: direct preview", flush=True)
            return _capture_with_direct_preview(
                num_images, resolution, screen_size, overlay, on_shot, on_tick, session_id,
                focus=focus,
                countdowns=countdowns,
                mirror_preview=mirror_preview,
            )
        except _DirectPreviewUnavailable as exc:
            # Nothing was captured, so the Tk live view can take this session.
            print(f"direct preview failed, using the Tk live view: {exc}", flush=True)
            DIRECT_PREVIEW_OK = False

    extra = {"countdowns": countdowns, "mirror_preview": mirror_preview}
    if implementation is _capture_with_picamera2:
        extra["focus"] = focus
    return implementation(
        num_images, resolution, preview_size, on_countdown, on_preview, on_shot, session_id,
        **extra,
    )
