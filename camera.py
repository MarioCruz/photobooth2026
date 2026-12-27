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
    num_images, grab_frame, take_photo, on_countdown, on_preview, on_shot, warmup, hold
):
    """Run the countdown/shutter choreography shared by real and mock cameras."""

    def stream_for(seconds):
        deadline = time.monotonic() + seconds
        if on_preview:
            while time.monotonic() < deadline:
                on_preview(grab_frame())
        else:
            time.sleep(seconds)

    image_files = []
    stream_for(warmup)
    for i in range(num_images):
        if on_shot:
            on_shot(i + 1, num_images)
        for count in range(COUNTDOWN_FROM, 0, -1):
            if on_countdown:
                on_countdown(count)
            stream_for(1.0)
        if on_countdown:
            on_countdown(None)
        path, shot = take_photo(i)
        image_files.append(path)
        if on_preview:
            on_preview(shot)
            time.sleep(hold)
    return image_files


def _capture_with_picamera2(
    num_images, resolution, preview_size, on_countdown, on_preview, on_shot, session_id
):
    picam2 = Picamera2()
    result = None
    failure = None

    try:
        # Pinning the raw stream to half the still resolution selects the
        # binned full-sensor mode on the imx219, keeping preview and still
        # fields of view aligned. Unknown sensors fall back to Picamera2's
        # automatic mode selection.
        full_fov_raw = (resolution[0] // 2, resolution[1] // 2)
        preview_main = _fit(resolution, preview_size)
        try:
            preview_config = picam2.create_video_configuration(
                main={"size": preview_main, "format": "RGB888"},
                raw={"size": full_fov_raw},
                display=None,
                buffer_count=3,
            )
        except Exception:
            preview_config = picam2.create_video_configuration(
                main={"size": preview_main, "format": "RGB888"},
                display=None,
                buffer_count=3,
            )
        still_config = picam2.create_still_configuration(main={"size": resolution}, buffer_count=1)

        os.makedirs("pics", exist_ok=True)

        def grab_frame():
            frame = picam2.capture_image("main")
            return frame if frame.size == preview_size else frame.resize(preview_size, Image.BILINEAR)

        def take_photo(i):
            path = f"pics/{session_id}-{i}.jpg"
            picam2.switch_mode_and_capture_file(still_config, path)
            shot = load_scaled(path, preview_size)
            shot.thumbnail(preview_size)
            return path, shot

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
    num_images, resolution, preview_size, on_countdown, on_preview, on_shot, session_id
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

    return implementation(
        num_images, resolution, preview_size, on_countdown, on_preview, on_shot, session_id
    )
