"""The full-size stream serves HEIC/HEIF as an image a browser can show.

Chrome, Edge and Firefox cannot decode ``image/heic`` in an ``<img>``, so a
HEIC used to open broken in the viewer while its JPEG thumbnail looked fine.

Synthetic data only: the embedded 1x1 HEIF fixture (never encode HEIF with
Pillow: it segfaults on some ARM macOS builds) and images Pillow writes.
"""

import base64
import io
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from PIL import Image

from backend.api import media as media_api
from metascan.utils import heic
from metascan.utils.heic import _HEIF_1X1_B64, _heif_decode_probe

needs_heif = pytest.mark.skipif(
    not _heif_decode_probe(), reason="pillow-heif cannot decode on this platform"
)


@pytest.fixture(autouse=True)
def _empty_cache():
    with media_api._converted_lock:
        media_api._converted.clear()
        media_api._converted_bytes = 0
    yield
    with media_api._converted_lock:
        media_api._converted.clear()
        media_api._converted_bytes = 0


@pytest.fixture
def env(tmp_path) -> Any:
    app = FastAPI()
    app.include_router(media_api.router)
    heic_path = tmp_path / "IMG_0001.HEIC"
    heic_path.write_bytes(base64.b64decode(_HEIF_1X1_B64))
    return SimpleNamespace(client=TestClient(app), heic=heic_path, tmp=tmp_path)


def url(path: Path) -> str:
    return f"/api/stream/{path}"


def _decoded(content: bytes) -> Image.Image:
    img = Image.open(io.BytesIO(content))
    img.load()
    return img


@needs_heif
def test_a_heic_is_served_as_a_jpeg(env):
    r = env.client.get(url(env.heic))
    assert r.status_code == 200
    assert r.headers["content-type"] == "image/jpeg"
    img = _decoded(r.content)
    assert img.format == "JPEG" and img.size == (1, 1)


@needs_heif
def test_a_lowercase_heif_extension_is_converted_too(env):
    path = env.tmp / "b.heif"
    path.write_bytes(env.heic.read_bytes())
    r = env.client.get(url(path))
    assert r.headers["content-type"] == "image/jpeg"


@needs_heif
def test_the_converted_image_has_an_etag_of_its_own(env):
    """A browser that cached the raw HEIC under the file's ETag must not get
    a 304 that keeps the broken image."""
    raw_etag = media_api._revalidated(env.heic)["ETag"]
    r = env.client.get(url(env.heic), headers={"If-None-Match": raw_etag})
    assert r.status_code == 200 and r.headers["content-type"] == "image/jpeg"
    assert r.headers["etag"] != raw_etag
    assert r.headers["cache-control"] == "no-cache"


@needs_heif
def test_an_unchanged_heic_is_a_304(env):
    etag = env.client.get(url(env.heic)).headers["etag"]
    r = env.client.get(url(env.heic), headers={"If-None-Match": etag})
    assert r.status_code == 304 and r.content == b""


@needs_heif
def test_a_range_request_gets_the_whole_converted_image(env):
    r = env.client.get(url(env.heic), headers={"Range": "bytes=0-0"})
    assert r.status_code == 200 and r.headers["content-type"] == "image/jpeg"
    assert _decoded(r.content).size == (1, 1)


@needs_heif
def test_a_second_request_reuses_the_conversion(env, monkeypatch):
    calls = []
    real = media_api.browser_image

    def counting(path):
        calls.append(path)
        return real(path)

    monkeypatch.setattr(media_api, "browser_image", counting)
    first = env.client.get(url(env.heic)).content
    second = env.client.get(url(env.heic)).content
    assert first == second and len(calls) == 1


def test_a_changed_file_is_converted_again(env, monkeypatch):
    monkeypatch.setattr(media_api, "browser_image", lambda p: (b"x", "image/jpeg"))
    st = env.heic.stat()
    media_api._browser_image_cached(env.heic, st.st_mtime_ns, st.st_size)
    monkeypatch.setattr(media_api, "browser_image", lambda p: (b"y", "image/jpeg"))
    again = media_api._browser_image_cached(env.heic, st.st_mtime_ns + 1, st.st_size)
    assert again == (b"y", "image/jpeg")


def test_the_cache_stays_within_its_byte_budget(env, monkeypatch):
    monkeypatch.setattr(media_api, "CONVERTED_CACHE_BYTES", 10)
    monkeypatch.setattr(media_api, "browser_image", lambda p: (b"12345", "image/jpeg"))
    for n in range(5):
        media_api._browser_image_cached(env.heic, n, 1)
    assert media_api._converted_bytes <= 10 and len(media_api._converted) == 2


def test_a_heic_that_cannot_be_decoded_is_served_as_is(env):
    bad = env.tmp / "broken.heic"
    bad.write_bytes(b"not an image at all")
    r = env.client.get(url(bad))
    assert r.status_code == 200 and r.content == b"not an image at all"
    assert r.headers["etag"] == media_api._revalidated(bad)["ETag"]


def test_other_images_are_served_untouched(env):
    path = env.tmp / "a.png"
    Image.new("RGB", (2, 2), (10, 20, 30)).save(path, "PNG")
    r = env.client.get(url(path))
    assert r.headers["content-type"] == "image/png"
    assert r.content == path.read_bytes()


def test_browser_image_keeps_transparency_as_png(tmp_path):
    path = tmp_path / "alpha.png"
    Image.new("RGBA", (3, 2), (1, 2, 3, 0)).save(path, "PNG")
    data, media_type = heic.browser_image(path)
    assert media_type == "image/png" and _decoded(data).mode == "RGBA"


def test_browser_image_applies_the_exif_orientation(tmp_path):
    path = tmp_path / "rotated.jpg"
    img = Image.new("RGB", (4, 2), (200, 100, 50))
    exif = img.getexif()
    exif[0x0112] = 6  # 90 degrees clockwise: displays portrait
    img.save(path, "JPEG", exif=exif.tobytes())
    data, media_type = heic.browser_image(path)
    assert media_type == "image/jpeg" and _decoded(data).size == (2, 4)


def test_is_heif_path():
    assert heic.is_heif_path("x/IMG.HEIC") and heic.is_heif_path("a.heif")
    assert not heic.is_heif_path("a.jpg") and not heic.is_heif_path("heic")
