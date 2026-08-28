"""Arrange a session's captured photos into a single grid image, shown
on-screen right after capture, before the QR code."""

import math
import os

from PIL import Image


def load_scaled(path, box):
    """Open a JPEG decoded no larger than needed to fill `box`.

    draft() lets libjpeg downscale in the DCT domain during decode, so a
    full-resolution photo never has to exist in memory -- at 8MP that's
    the difference between ~24MB and ~1MB per image, which matters on a
    512MB Pi rendering several photos at once."""
    img = Image.open(path)
    img.draft("RGB", box)  # no-op for non-JPEG; picks a 1/2, 1/4, 1/8... scale
    return img


def save_collage(image_paths, out_path, size=(2048, 1536), gap=24, bg=(20, 20, 20), quality=90):
    """Write the grid out as a real photo, so guests get the 4-up strip as a
    single shareable image alongside the individual shots. Returns out_path."""
    collage = make_collage(image_paths, max_size=size, gap=gap, bg=bg)
    collage.save(out_path, "JPEG", quality=quality, optimize=True)
    return out_path


def make_collage(image_paths, max_size, gap=12, bg=(20, 20, 20)):
    """Return a single PIL Image of exactly max_size with image_paths
    arranged in a roughly square grid (2x2 for 4 photos). Photos are
    scaled to a common size and the grid is packed tightly and centered,
    rather than floating each photo in an oversized cell."""
    images = [Image.open(p) for p in image_paths]
    count = len(images)
    cols = math.ceil(math.sqrt(count))
    rows = math.ceil(count / cols)

    max_w, max_h = max_size
    cell_w = (max_w - gap * (cols + 1)) // cols
    cell_h = (max_h - gap * (rows + 1)) // rows

    # Common thumbnail size: the largest that fits every photo's aspect in a cell.
    scale = min(min(cell_w / im.width, cell_h / im.height) for im in images)
    thumb_w = max(1, int(images[0].width * scale))
    thumb_h = max(1, int(images[0].height * scale))
    for im in images[1:]:
        thumb_w = min(thumb_w, max(1, int(im.width * scale)))
        thumb_h = min(thumb_h, max(1, int(im.height * scale)))

    grid_w = cols * thumb_w + (cols - 1) * gap
    grid_h = rows * thumb_h + (rows - 1) * gap
    x0 = (max_w - grid_w) // 2
    y0 = (max_h - grid_h) // 2

    collage = Image.new("RGB", (max_w, max_h), bg)
    for i, thumb in enumerate(images):
        # Decode straight down to roughly thumbnail size (see load_scaled);
        # the layout above was computed from the header sizes, before any
        # pixels were read, so drafting now doesn't disturb it.
        thumb.draft("RGB", (thumb_w, thumb_h))
        thumb.thumbnail((thumb_w, thumb_h))
        col, row = i % cols, i // cols
        x = x0 + col * (thumb_w + gap) + (thumb_w - thumb.width) // 2
        y = y0 + row * (thumb_h + gap) + (thumb_h - thumb.height) // 2
        collage.paste(thumb, (x, y))

    return collage


def stamp_logo(image_path, logo_path, width_frac, anchor="bottom-right"):
    """Paste a PNG logo onto the photo at image_path, in place.

    The logo is scaled to width_frac of the photo's width, keeping its own
    aspect ratio (scaling width and height separately squashed any logo
    that wasn't the photo's shape). anchor is "bottom-right" (inset 2%) or
    "center". The file is rewritten atomically so a reader that opens it
    mid-stamp -- the reveal redraws from disk -- never sees a half-written
    JPEG. A blank or missing logo_path is a no-op, so an event without a
    logo just works."""
    if not logo_path or not os.path.exists(logo_path):
        return
    # paste-with-mask works on an RGB canvas; converting an 8MP photo to
    # RGBA first would cost an extra 8MB on the 512MB Pi for nothing.
    photo = Image.open(image_path).convert("RGB")
    logo = Image.open(logo_path).convert("RGBA")
    target_w = max(1, int(photo.width * width_frac))
    target_h = max(1, int(logo.height * target_w / logo.width))
    logo = logo.resize((target_w, target_h), Image.LANCZOS)
    if anchor == "center":
        position = ((photo.width - target_w) // 2, (photo.height - target_h) // 2)
    else:
        margin = int(photo.width * 0.02)  # same visual inset at any resolution
        position = (photo.width - target_w - margin, photo.height - target_h - margin)
    photo.paste(logo, position, logo)
    tmp = image_path + ".tmp"
    photo.save(tmp, "JPEG", quality=92)
    os.replace(tmp, image_path)
