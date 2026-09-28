"""
Photos in a private Cloudflare R2 bucket, reached through signed links.

These pin the signature against boto3's own signer, the window that keeps a
photo's URL stable enough for the browser to cache it, and the round trip
that stops an expiring link from being saved as a record's photo.
"""

import datetime as dt
import importlib
import io
from unittest import mock
from urllib.parse import parse_qsl, urlsplit

import pytest

from utils.r2_signing import key_from_r2_url, signed_get_url

ACCOUNT = "0123456789abcdef0123456789abcdef"
BUCKET = "sm-visitor-photos"
ACCESS_KEY = "AKIDEXAMPLE"
SECRET_KEY = "wJalrXUtnFEMI/K7MDENG+bPxRfiCYEXAMPLEKEY"
WINDOW = 3600

KEY = "sm-visitor/photos/3f2a9b_visitor"
# Imported under the original filename, so spaces and dots survive into keys.
DOTTED_KEY = "sm-visitor/photos/WhatsApp Image 2026-01-27 at 22.43.04"


def _sign(key, now, **overrides):
    kwargs = dict(
        account_id=ACCOUNT,
        bucket=BUCKET,
        access_key_id=ACCESS_KEY,
        secret_access_key=SECRET_KEY,
        window_seconds=WINDOW,
        now=now,
    )
    kwargs.update(overrides)
    return signed_get_url(key, **kwargs)


# ── Signing ──────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("key", [KEY, DOTTED_KEY, "sm-visitor/photos/a+b(1)&c=d~é"])
def test_signature_matches_boto3(key):
    # The signature is computed by hand so the signing time can be pinned. If
    # it drifts from what R2 expects, every photo in the system 403s - so it is
    # checked against boto3 signing the same request at the same moment.
    boto3 = pytest.importorskip("boto3")
    from botocore.config import Config

    now = 1_790_000_123.0
    window_start = dt.datetime.fromtimestamp(
        int(now // WINDOW) * WINDOW, tz=dt.timezone.utc
    ).replace(tzinfo=None)

    class FrozenDatetime(dt.datetime):
        @classmethod
        def utcnow(cls):
            return window_start

    client = boto3.client(
        "s3",
        endpoint_url=f"https://{ACCOUNT}.r2.cloudflarestorage.com",
        aws_access_key_id=ACCESS_KEY,
        aws_secret_access_key=SECRET_KEY,
        region_name="auto",
        config=Config(signature_version="s3v4", s3={"addressing_style": "path"}),
    )
    with mock.patch("botocore.auth.datetime.datetime", FrozenDatetime):
        expected = client.generate_presigned_url(
            "get_object", Params={"Bucket": BUCKET, "Key": key}, ExpiresIn=2 * WINDOW
        )

    ours = _sign(key, now)
    assert urlsplit(ours).path == urlsplit(expected).path
    assert dict(parse_qsl(urlsplit(ours).query)) == dict(parse_qsl(urlsplit(expected).query))


def test_url_is_stable_within_a_window_so_the_browser_can_cache_it():
    start = 1_790_000_000 // WINDOW * WINDOW
    assert _sign(KEY, start) == _sign(KEY, start + WINDOW - 1)


def test_url_changes_in_the_next_window():
    start = 1_790_000_000 // WINDOW * WINDOW
    assert _sign(KEY, start) != _sign(KEY, start + WINDOW)


def test_every_url_stays_valid_for_at_least_one_full_window():
    query = dict(parse_qsl(urlsplit(_sign(KEY, 1_790_000_000)).query))
    assert query["X-Amz-Expires"] == str(2 * WINDOW)


def test_a_window_r2_would_refuse_is_rejected():
    with pytest.raises(ValueError):
        _sign(KEY, 0, window_seconds=4 * 24 * 60 * 60)


# ── Reading a key back out of a signed link ──────────────────────────────────

@pytest.mark.parametrize("key", [KEY, DOTTED_KEY])
def test_a_signed_url_reduces_to_its_key(key):
    url = _sign(key, 1_790_000_000)
    assert key_from_r2_url(url, account_id=ACCOUNT, bucket=BUCKET) == key


@pytest.mark.parametrize(
    "url",
    [
        f"https://{ACCOUNT}.r2.cloudflarestorage.com/another-bucket/{KEY}",
        f"https://ffffffffffffffffffffffffffffffff.r2.cloudflarestorage.com/{BUCKET}/{KEY}",
        f"https://res.cloudinary.com/demo/image/upload/{KEY}.jpg",
        KEY,
        None,
    ],
)
def test_anything_but_this_bucket_is_not_read_as_one_of_its_keys(url):
    assert key_from_r2_url(url, account_id=ACCOUNT, bucket=BUCKET) is None


# ── The app with PHOTO_PROVIDER=r2 ───────────────────────────────────────────

@pytest.fixture
def r2_refs(monkeypatch):
    """photo_urls reads its provider settings at import, so reload it here."""
    monkeypatch.setenv("PHOTO_PROVIDER", "r2")
    monkeypatch.setenv("R2_ACCOUNT_ID", ACCOUNT)
    monkeypatch.setenv("R2_ACCESS_KEY_ID", ACCESS_KEY)
    monkeypatch.setenv("R2_SECRET_ACCESS_KEY", SECRET_KEY)
    monkeypatch.setenv("R2_BUCKET", BUCKET)
    monkeypatch.setenv("CLOUDINARY_CLOUD_NAME", "sgtiseox")

    import config
    import utils.photo_urls as photo_urls

    importlib.reload(config)
    yield importlib.reload(photo_urls)

    monkeypatch.undo()
    importlib.reload(config)
    importlib.reload(photo_urls)


@pytest.mark.parametrize("key", [KEY, DOTTED_KEY])
def test_a_key_is_delivered_as_a_signed_link_and_saved_back_as_the_key(r2_refs, key):
    # The apps post the URL an upload returned back when creating a visit.
    # Saving it as-is would leave the record pointing at a link that dies in
    # an hour or two.
    url = r2_refs.to_delivery_url(key)
    assert url.startswith(f"https://{ACCOUNT}.r2.cloudflarestorage.com/{BUCKET}/")
    assert "X-Amz-Signature=" in url
    assert r2_refs.normalize_photo_ref(url) == key


def test_delivering_a_signed_link_again_leaves_it_alone(r2_refs):
    url = r2_refs.to_delivery_url(KEY)
    assert r2_refs.to_delivery_url(url) == url


@pytest.mark.parametrize(
    "legacy",
    [
        "68b0f1c2d3e4f5a6b7c8d9e0",
        "/uploads/buffer/abc123_visitor.jpg",
        "https://res.cloudinary.com/oldcloud/image/upload/v1712345678/sm-visitor/photos/x.jpg",
    ],
)
def test_legacy_references_are_not_signed(r2_refs, legacy):
    assert r2_refs.to_delivery_url(legacy) == legacy


def test_r2_without_credentials_refuses_to_start(monkeypatch):
    monkeypatch.setenv("PHOTO_PROVIDER", "r2")
    for name in ("R2_ACCOUNT_ID", "R2_ACCESS_KEY_ID", "R2_SECRET_ACCESS_KEY", "R2_BUCKET"):
        monkeypatch.delenv(name, raising=False)
    # load_dotenv() in config would otherwise refill them from a local .env.
    monkeypatch.setattr("dotenv.load_dotenv", lambda *a, **k: False)

    import config

    try:
        with pytest.raises(RuntimeError, match="R2_ACCOUNT_ID"):
            importlib.reload(config)
    finally:
        monkeypatch.undo()
        importlib.reload(config)


# ── Uploading ────────────────────────────────────────────────────────────────

def _jpeg(width, height, mode="RGB", orientation=None):
    from PIL import Image

    img = Image.new(mode, (width, height), "red" if mode == "RGB" else (255, 0, 0, 128))
    out = io.BytesIO()
    if mode == "RGBA":
        img.save(out, format="PNG")
        return out.getvalue()
    exif = Image.Exif()
    if orientation:
        exif[0x0112] = orientation
    img.save(out, format="JPEG", exif=exif)
    return out.getvalue()


def test_a_camera_original_is_shrunk_to_the_cap():
    from PIL import Image

    from config import PHOTO_UPLOAD_MAX_DIMENSION
    from utils.r2_storage import prepare_photo

    with Image.open(io.BytesIO(prepare_photo(_jpeg(4000, 3000)))) as out:
        assert out.format == "JPEG"
        assert max(out.size) == PHOTO_UPLOAD_MAX_DIMENSION


def test_a_small_photo_is_not_enlarged():
    from PIL import Image

    from utils.r2_storage import prepare_photo

    with Image.open(io.BytesIO(prepare_photo(_jpeg(300, 200)))) as out:
        assert out.size == (300, 200)


def test_a_transparent_png_is_stored_as_jpeg():
    from PIL import Image

    from utils.r2_storage import prepare_photo

    with Image.open(io.BytesIO(prepare_photo(_jpeg(200, 100, mode="RGBA")))) as out:
        assert out.format == "JPEG"


def test_phone_rotation_is_applied_before_the_exif_tag_is_dropped():
    from PIL import Image

    from utils.r2_storage import prepare_photo

    # Orientation 6: stored landscape, meant to be shown portrait.
    with Image.open(io.BytesIO(prepare_photo(_jpeg(400, 200, orientation=6)))) as out:
        assert out.size == (200, 400)


def test_upload_stores_under_a_key_shaped_like_every_other(monkeypatch):
    import utils.r2_storage as r2_storage_module

    monkeypatch.setattr(r2_storage_module, "R2_ACCOUNT_ID", ACCOUNT)
    monkeypatch.setattr(r2_storage_module, "R2_ACCESS_KEY_ID", ACCESS_KEY)
    monkeypatch.setattr(r2_storage_module, "R2_SECRET_ACCESS_KEY", SECRET_KEY)
    monkeypatch.setattr(r2_storage_module, "R2_BUCKET", BUCKET)
    monkeypatch.setattr(r2_storage_module, "PHOTO_KEY_PREFIX", "sm-visitor/photos")

    storage = r2_storage_module.R2Storage()
    storage._client = mock.Mock()

    ok, key = storage.upload_photo(_jpeg(100, 100), "abc_visitor.jpg", "abc_visitor")

    assert ok is True
    assert key == "sm-visitor/photos/abc_visitor"
    kwargs = storage._client.put_object.call_args.kwargs
    assert kwargs["Bucket"] == BUCKET
    assert kwargs["Key"] == key
    assert kwargs["ContentType"] == "image/jpeg"


def test_a_failed_upload_is_reported_not_swallowed(monkeypatch):
    import utils.r2_storage as r2_storage_module

    for name, value in (
        ("R2_ACCOUNT_ID", ACCOUNT),
        ("R2_ACCESS_KEY_ID", ACCESS_KEY),
        ("R2_SECRET_ACCESS_KEY", SECRET_KEY),
        ("R2_BUCKET", BUCKET),
    ):
        monkeypatch.setattr(r2_storage_module, name, value)

    storage = r2_storage_module.R2Storage()
    storage._client = mock.Mock()
    storage._client.put_object.side_effect = RuntimeError("connection reset")

    ok, error = storage.upload_photo(_jpeg(100, 100), "abc.jpg")

    assert ok is False
    assert "connection reset" in error


def test_a_saved_notification_gets_a_fresh_link_rather_than_the_expired_one(
    r2_refs, monkeypatch
):
    import services.serializers.notification as serializer

    monkeypatch.setattr(serializer, "to_delivery_url", r2_refs.to_delivery_url)
    monkeypatch.setattr(serializer, "normalize_photo_ref", r2_refs.normalize_photo_ref)
    # What an event saved hours ago holds: a link signed back then.
    stale = _sign(KEY, 1_000_000_000)
    served = serializer.serialize_notification(
        {"_id": "n1", "title": "Entry Request", "data": {"photo_url": stale, "visitor_name": "A"}}
    )

    assert served["data"]["photo_url"] == r2_refs.to_delivery_url(KEY)
    assert served["data"]["photo_url"] != stale
    assert served["data"]["visitor_name"] == "A"
