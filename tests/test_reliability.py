import glob
import json
import os
import pathlib
import tempfile
import threading
import unittest
from unittest import mock

from PIL import Image

import camera
import pending
from collage import (
    STAMP_MARKER,
    individual_photo_paths,
    stamp_logo,
    stamp_logos_best_effort,
)
from gallery import GalleryUploader
from runtime_state import StickyAlert, UploadClaims, claimed_current_record


class PendingQueueTests(unittest.TestCase):
    def test_round_trip_preserves_capture_time(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "pending.json")
            pending.add("session", "event", ["pics/one.jpg"], captured_at=123.5, path=path)
            self.assertEqual(
                pending.load(path),
                [{
                    "session_id": "session",
                    "event_slug": "event",
                    "files": ["pics/one.jpg"],
                    "captured_at": 123.5,
                }],
            )

    def test_corrupt_primary_recovers_latest_committed_backup(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "pending.json")
            pending.add("first", "event", ["one.jpg"], captured_at=1, path=path)
            pending.add("second", "event", ["two.jpg"], captured_at=2, path=path)
            pathlib.Path(path).write_text("{broken")

            records = pending.load(path)

            self.assertEqual(
                [record["session_id"] for record in records], ["first", "second"]
            )
            self.assertEqual(json.loads(pathlib.Path(path).read_text()), records)
            self.assertEqual(len(glob.glob(path + ".corrupt-*")), 1)

    def test_unrecoverable_corruption_remains_sticky(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "pending.json")
            pathlib.Path(path).write_text("{broken")
            for _ in range(2):
                with self.assertRaises(pending.PendingQueueCorruptError):
                    pending.load(path)
            self.assertTrue(os.path.exists(path))
            self.assertFalse(glob.glob(path + ".corrupt-*"))

    def test_failed_backup_restore_keeps_corruption_sticky(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "pending.json")
            pending.add("session", "event", ["one.jpg"], path=path)
            pathlib.Path(path).write_text("{broken")
            real_atomic_write = pending._atomic_write

            def fail_primary_restore(records, destination):
                if destination == path:
                    raise OSError("simulated restore failure")
                return real_atomic_write(records, destination)

            with mock.patch.object(pending, "_atomic_write", side_effect=fail_primary_restore):
                with self.assertRaises(pending.PendingQueueError):
                    pending.load(path)

            self.assertEqual(pathlib.Path(path).read_text(), "{broken")
            with mock.patch.object(pending, "_atomic_write", side_effect=fail_primary_restore):
                with self.assertRaises(pending.PendingQueueError):
                    pending.load(path)

            self.assertEqual(len(glob.glob(path + ".corrupt-*")), 1)

    def test_persisted_empty_record_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "pending.json")
            malformed = [{"session_id": "empty", "event_slug": "event", "files": []}]
            pathlib.Path(path).write_text(json.dumps(malformed))
            pathlib.Path(path + ".bak").write_text(json.dumps(malformed))
            with self.assertRaises(pending.PendingQueueCorruptError):
                pending.load(path)

    def test_empty_session_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "pending.json")
            with self.assertRaisesRegex(ValueError, "without photo files"):
                pending.add("empty", "event", [], path=path)


class CameraTests(unittest.TestCase):
    def test_mock_camera_requires_explicit_opt_in(self):
        with mock.patch.object(camera, "HAVE_PICAMERA2", False), mock.patch.object(
            camera, "PICAMERA2_IMPORT_ERROR", RuntimeError("broken libcamera")
        ):
            with self.assertRaisesRegex(RuntimeError, "mock_camera = true"):
                camera.capture_images(1)

    def test_partial_mock_capture_reports_files_already_on_disk(self):
        with tempfile.TemporaryDirectory() as directory, mock.patch.object(
            camera, "COUNTDOWN_FROM", 0
        ), mock.patch.object(camera, "FIRST_COUNTDOWN_FROM", 0), mock.patch.object(camera, "HOLD_SECONDS", 0):
            old_cwd = os.getcwd()
            os.chdir(directory)
            try:
                def fail_after_first_shot(_frame):
                    if os.path.exists("pics/partial-0.jpg"):
                        raise RuntimeError("preview failed")

                with self.assertRaises(camera.CaptureSequenceError) as caught:
                    camera.capture_images(
                        2,
                        resolution=(64, 48),
                        preview_size=(32, 24),
                        on_preview=fail_after_first_shot,
                        session_id="partial",
                        mock_camera=True,
                    )
                self.assertEqual(caught.exception.files, ["pics/partial-0.jpg"])
            finally:
                os.chdir(old_cwd)

    def test_direct_preview_failure_falls_back_to_classic_live_view(self):
        classic = mock.Mock(return_value=["pics/x-0.jpg"])
        with mock.patch.object(camera, "HAVE_PICAMERA2", True), mock.patch.object(
            camera, "_capture_with_picamera2", classic
        ), mock.patch.object(camera, "DIRECT_PREVIEW_OK", None), mock.patch.object(
            camera,
            "_capture_with_direct_preview",
            side_effect=camera._DirectPreviewUnavailable("no display"),
        ) as direct:
            files = camera.capture_images(
                1, overlay=lambda count, shot: None, screen_size=(160, 90), session_id="x"
            )
            self.assertEqual(files, ["pics/x-0.jpg"])
            direct.assert_called_once()
            classic.assert_called_once()
            self.assertIs(camera.DIRECT_PREVIEW_OK, False)

    def test_live_overlay_is_transparent_except_for_a_reviewed_photo(self):
        import screens

        self.assertIsNone(screens.render_live_overlay((160, 90)))
        layer = screens.render_live_overlay((160, 90), 3, "Photo 1 of 4")
        self.assertEqual(layer.mode, "RGBA")
        self.assertEqual(layer.getpixel((2, 88))[3], 0)
        shot = Image.new("RGB", (80, 45), "navy")
        review = screens.render_live_overlay((160, 90), None, "", shot)
        self.assertEqual(review.getpixel((2, 88))[3], 255)

    def test_picamera_cleanup_runs_when_configure_fails(self):
        class FailingCamera:
            def __init__(self):
                self.stopped = False
                self.closed = False

            def create_video_configuration(self, **_kwargs):
                return {}

            def create_still_configuration(self, **_kwargs):
                return {}

            def configure(self, _config):
                raise RuntimeError("configure failed")

            def stop(self):
                self.stopped = True

            def close(self):
                self.closed = True

        fake = FailingCamera()
        with mock.patch.object(camera, "Picamera2", return_value=fake, create=True):
            with self.assertRaisesRegex(RuntimeError, "configure failed"):
                camera._capture_with_picamera2(
                    1, (64, 48), (32, 24), None, None, None, "cleanup"
                )
        self.assertTrue(fake.stopped)
        self.assertTrue(fake.closed)


class CollageTests(unittest.TestCase):
    def test_reveal_filter_keeps_last_real_photo_without_collage(self):
        shots = ["pics/s-0.jpg", "pics/s-1.jpg", "pics/s-2.jpg"]
        self.assertEqual(individual_photo_paths(shots), shots)
        self.assertEqual(
            individual_photo_paths(shots + ["pics/s-collage.jpg"]), shots
        )

    def test_logo_stamping_is_idempotent(self):
        with tempfile.TemporaryDirectory() as directory:
            photo_path = os.path.join(directory, "photo.jpg")
            logo_path = os.path.join(directory, "logo.png")
            Image.new("RGB", (160, 120), "navy").save(photo_path)
            Image.new("RGBA", (20, 10), (255, 255, 255, 180)).save(logo_path)

            stamp_logo(photo_path, logo_path, 0.2)
            first = pathlib.Path(photo_path).read_bytes()
            stamp_logo(photo_path, logo_path, 0.2)
            second = pathlib.Path(photo_path).read_bytes()

            self.assertEqual(first, second)
            with Image.open(photo_path) as image:
                self.assertEqual(image.getexif().get(270), STAMP_MARKER)
    def test_logo_batch_reports_failure_without_blocking_delivery(self):
        with tempfile.TemporaryDirectory() as directory:
            photo_path = os.path.join(directory, "photo.jpg")
            logo_path = os.path.join(directory, "broken-logo.png")
            Image.new("RGB", (160, 120), "navy").save(photo_path)
            pathlib.Path(logo_path).write_text("not an image")

            failures = stamp_logos_best_effort([photo_path], logo_path, 0.2)

            self.assertEqual(len(failures), 1)
            self.assertEqual(failures[0][0], photo_path)
            self.assertTrue(os.path.exists(photo_path))


class RuntimeStateTests(unittest.TestCase):
    def test_foreground_claim_blocks_retry_until_released(self):
        claims = UploadClaims()
        self.assertTrue(claims.claim("session"))
        with claimed_current_record(
            "session", claims, lambda: [{"session_id": "session"}]
        ) as record:
            self.assertIsNone(record)
        self.assertTrue(claims.contains("session"))
        claims.release("session")
        self.assertFalse(claims.contains("session"))

    def test_retry_revalidates_stale_snapshot_after_claiming(self):
        claims = UploadClaims()
        with claimed_current_record("finished", claims, lambda: []) as record:
            self.assertIsNone(record)
            self.assertTrue(claims.contains("finished"))
        self.assertFalse(claims.contains("finished"))

    def test_operator_alert_survives_and_accumulates_unrelated_activity(self):
        alert = StickyAlert()
        alert.set("queue-less upload failed")
        alert.set("queue backup needs attention")
        self.assertEqual(
            alert.get(),
            "queue-less upload failed | queue backup needs attention",
        )
        # Repeating the same polling error does not grow the message forever.
        alert.set("queue backup needs attention")
        self.assertEqual(
            alert.get(),
            "queue-less upload failed | queue backup needs attention",
        )


class GalleryOrderingTests(unittest.TestCase):
    def make_uploader(self):
        uploader = GalleryUploader.__new__(GalleryUploader)
        uploader.bucket = "bucket"
        uploader.event_slug = "event"
        uploader.event_title = "Event"
        uploader.website_base_url = "https://example.invalid"
        uploader._lock = threading.Lock()
        uploader.client = mock.Mock()
        uploader._upload_thumbnail = mock.Mock()
        manifest = {"title": "Event", "photos": []}
        uploader._load_manifest = lambda _slug: manifest
        uploader._save_manifest = mock.Mock()
        return uploader, manifest

    def test_empty_session_is_not_marked_uploaded(self):
        uploader, _manifest = self.make_uploader()
        with self.assertRaisesRegex(ValueError, "without photo files"):
            uploader.upload_session([], "empty", "event", captured_at=1)

    def test_delayed_session_is_sorted_by_capture_time(self):
        uploader, manifest = self.make_uploader()
        uploader.upload_session(["new-0.jpg"], "new", "event", captured_at=200)
        uploader.upload_session(["old-0.jpg"], "old", "event", captured_at=100)

        self.assertEqual(
            manifest["photos"],
            ["event/photos/old-0.jpg", "event/photos/new-0.jpg"],
        )
        self.assertEqual(
            manifest["photo_captured_at"],
            {"event/photos/new-0.jpg": 200.0, "event/photos/old-0.jpg": 100.0},
        )


if __name__ == "__main__":
    unittest.main()
