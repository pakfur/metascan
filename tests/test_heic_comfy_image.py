"""``heic.comfy_image``: what a HEIC/HEIF becomes before it is sent to
ComfyUI. Pillow can't encode HEIF safely in tests, so the orientation,
alpha and colour rules run on files Pillow writes (the function decodes
whatever Pillow opens); the HEIF path itself uses the embedded fixture."""

from __future__ import annotations

import base64
import io
from pathlib import Path

import pytest
from PIL import Image, ImageCms

from metascan.utils.heic import _HEIF_1X1_B64, _heif_decode_probe, comfy_image


def _open(data: bytes) -> Image.Image:
    img = Image.open(io.BytesIO(data))
    img.load()
    return img


@pytest.mark.skipif(
    not _heif_decode_probe(), reason="pillow-heif cannot decode on this platform"
)
def test_a_heic_becomes_a_png(tmp_path: Path) -> None:
    src = tmp_path / "a.heic"
    src.write_bytes(base64.b64decode(_HEIF_1X1_B64))

    img = _open(comfy_image(src))

    assert img.format == "PNG"
    assert img.size == (1, 1)
    assert img.mode == "RGB"


def test_the_exif_orientation_is_applied(tmp_path: Path) -> None:
    src = tmp_path / "rotated.jpg"
    exif = Image.Exif()
    exif[0x0112] = 6  # rotate 90 degrees clockwise to view
    Image.new("RGB", (40, 20), (200, 10, 10)).save(src, exif=exif.tobytes())

    img = _open(comfy_image(src))

    assert img.size == (20, 40)


def test_alpha_is_kept(tmp_path: Path) -> None:
    src = tmp_path / "alpha.png"
    Image.new("RGBA", (8, 8), (10, 20, 30, 128)).save(src)

    img = _open(comfy_image(src))

    assert img.mode == "RGBA"
    assert img.getpixel((0, 0))[3] == 128


def test_an_srgb_profile_keeps_the_pixels_and_is_dropped(tmp_path: Path) -> None:
    src = tmp_path / "srgb.png"
    srgb = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB"))
    Image.new("RGB", (4, 4), (0, 200, 0)).save(src, icc_profile=srgb.tobytes())

    img = _open(comfy_image(src))

    assert img.getpixel((0, 0)) == pytest.approx((0, 200, 0), abs=1)
    assert "icc_profile" not in img.info


def test_an_unreadable_profile_keeps_the_pixels(tmp_path: Path) -> None:
    src = tmp_path / "bad_icc.png"
    Image.new("RGB", (4, 4), (1, 2, 3)).save(src, icc_profile=b"garbage")

    img = _open(comfy_image(src))

    assert img.getpixel((0, 0)) == (1, 2, 3)
