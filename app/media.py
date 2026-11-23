"""Profile photos: normalise on upload, derive thumbnails, build the URLs.

A profile photo is shown at 40-64dp almost everywhere and full-width on a
profile page, so two files are kept per photo:

* ``photo-<id>.jpg`` -- at most ``MAIN_MAX`` px on its longest side, for the
  detail view;
* ``thumb-<id>.jpg`` -- a ``THUMB_SIZE`` px square, for lists and cards.

Both are re-encoded here rather than stored as uploaded. The upload endpoint
used to keep whatever bytes arrived, up to 10 MB, so a list of twenty therapists
could cost a phone two hundred megabytes of avatars; and a re-encode also strips
EXIF (a phone photo carries its GPS position) and turns every accepted format
into a JPEG that every client can decode.
"""

import io
import re
import warnings
from urllib.parse import urlsplit

from PIL import Image, ImageOps, UnidentifiedImageError

MAIN_MAX = 1024
THUMB_SIZE = 256
MAIN_QUALITY = 85
THUMB_QUALITY = 80

# Refuse a decompression bomb: a tiny file that inflates to gigabytes of pixels.
# 50 MP is larger than any phone camera and far below what would hurt.
Image.MAX_IMAGE_PIXELS = 50_000_000


class InvalidImage(ValueError):
    """The bytes are not an image we can decode."""


def _flatten(image: Image.Image) -> Image.Image:
    """RGB, with transparency composited onto white.

    JPEG has no alpha channel, and converting an RGBA PNG straight to RGB turns
    the transparent pixels black.
    """
    if image.mode in ("RGBA", "LA") or (
        image.mode == "P" and "transparency" in image.info
    ):
        rgba = image.convert("RGBA")
        background = Image.new("RGB", rgba.size, (255, 255, 255))
        background.paste(rgba, mask=rgba.getchannel("A"))
        return background
    return image.convert("RGB")


def _jpeg(image: Image.Image, quality: int) -> bytes:
    out = io.BytesIO()
    image.save(out, format="JPEG", quality=quality, optimize=True, progressive=True)
    return out.getvalue()


def process_profile_photo(content: bytes) -> tuple[bytes, bytes]:
    """Decode ``content`` and return ``(main_jpeg, thumb_jpeg)``.

    Raises :class:`InvalidImage` for anything that is not a decodable image --
    a truncated file, a PDF renamed to ``.png``, a decompression bomb. That is a
    stronger check than the magic-byte sniff the upload endpoint runs first: a
    file can start with the right eight bytes and still not be an image.
    """
    try:
        # Pillow only *warns* between 1x and 2x the pixel limit and raises above
        # that. A 90-megapixel image is not a profile photo, so the warning is
        # promoted to a refusal as well.
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            image = Image.open(io.BytesIO(content))
            image.load()
    except (
        Image.DecompressionBombWarning,
        UnidentifiedImageError,
        Image.DecompressionBombError,
        OSError,
        SyntaxError,
        ValueError,
    ) as exc:
        raise InvalidImage(str(exc)) from exc

    # Honour the camera's rotation flag before it is discarded with the rest of
    # the EXIF, or every portrait photo comes out on its side.
    image = _flatten(ImageOps.exif_transpose(image))

    main = image.copy()
    main.thumbnail((MAIN_MAX, MAIN_MAX), Image.Resampling.LANCZOS)

    # A centre-cropped square: an avatar is a circle, and a letterboxed thumb
    # would show bars inside it.
    thumb = ImageOps.fit(
        image, (THUMB_SIZE, THUMB_SIZE), Image.Resampling.LANCZOS, centering=(0.5, 0.4)
    )
    return _jpeg(main, MAIN_QUALITY), _jpeg(thumb, THUMB_QUALITY)


# ---------------------------------------------------------------------------
# URLs
# ---------------------------------------------------------------------------

_PHOTO_NAME = re.compile(r"^photo-(?P<token>[0-9a-f]+)\.(?P<ext>[A-Za-z0-9]+)$")
_THUMB_NAME = re.compile(r"^thumb-(?P<token>[0-9a-f]+)\.jpg$")
# A therapist's work photos live in the same folder under their own prefix, so
# they are never mistaken for (or deleted with) the profile photo.
_WORK_NAME = re.compile(r"^work-(?P<token>[0-9a-f]+)\.jpg$")
_WORK_THUMB_NAME = re.compile(r"^work-thumb-(?P<token>[0-9a-f]+)\.jpg$")


def _split(url: str) -> tuple[str, str]:
    """``(directory, filename)`` of a stored URL, ignoring its query string."""
    path = urlsplit(url.strip()).path
    directory, _, filename = path.rpartition("/")
    return directory, filename


def is_photo_url(url: str) -> bool:
    return bool(_PHOTO_NAME.match(_split(url)[1]))


def photo_token(url: str) -> str | None:
    """The id shared by a photo and its thumbnail, or None for any other file."""
    match = _PHOTO_NAME.match(_split(url)[1])
    return match.group("token") if match else None


def thumb_url(url: str | None) -> str | None:
    """The thumbnail that goes with a stored photo URL.

    Derived rather than stored, so photos uploaded before thumbnails existed get
    one too: the serving endpoint builds a missing thumbnail the first time it
    is asked for.
    """
    if not url:
        return None
    token = photo_token(url)
    if token is None:
        return None
    directory, _ = _split(url)
    return f"{directory}/thumb-{token}.jpg"


def first_photo_url(media_urls: str | None) -> str | None:
    """The profile photo among a therapist's comma-separated media URLs.

    The first entry whose file is a ``photo-*``, not simply the first entry:
    ``mediaUrls`` is a general list, and an uploaded document at the front must
    not be served as an avatar.
    """
    for entry in (media_urls or "").split(","):
        entry = entry.strip()
        if entry and is_photo_url(entry):
            return entry
    return None


def thumb_token(filename: str) -> str | None:
    """The token of a ``thumb-<token>.jpg`` filename, else None."""
    match = _THUMB_NAME.match(filename)
    return match.group("token") if match else None


def work_photo_token(url: str) -> str | None:
    """The id shared by a work photo and its thumbnail, or None."""
    match = _WORK_NAME.match(_split(url)[1])
    return match.group("token") if match else None


def work_thumb_url(url: str) -> str | None:
    token = work_photo_token(url)
    if token is None:
        return None
    directory, _ = _split(url)
    return f"{directory}/work-thumb-{token}.jpg"


def is_immutable_photo_file(filename: str) -> bool:
    """Photo and thumbnail files never change once written.

    Every upload gets a fresh random name and the old file is deleted, so a
    given URL always means the same bytes. That is what makes it safe to tell
    clients to cache them for a year.
    """
    return bool(
        _PHOTO_NAME.match(filename)
        or _THUMB_NAME.match(filename)
        or _WORK_NAME.match(filename)
        or _WORK_THUMB_NAME.match(filename)
    )


def is_public_therapist_file(filename: str) -> bool:
    """Files in a therapist's folder that any signed-in user may read.

    The profile photo, the work photos and their thumbnails. Everything else in
    the folder is a verification document (licence, citizenship ID,
    certificates).
    """
    return is_immutable_photo_file(filename)
