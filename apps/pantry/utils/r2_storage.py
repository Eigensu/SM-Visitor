"""
Cloudflare R2 storage for visitor photos.

Exposes the same interface as `CloudinaryStorage` so `PhotoStorage` can use
either. R2 speaks the S3 API, so this is boto3 pointed at the account's R2
endpoint. Reads never come through here - browsers load photos from signed
links built in utils/photo_urls.py.
"""

import io
from typing import Optional, Tuple

from config import (
    PHOTO_KEY_PREFIX,
    PHOTO_UPLOAD_JPEG_QUALITY,
    PHOTO_UPLOAD_MAX_DIMENSION,
    R2_ACCESS_KEY_ID,
    R2_ACCOUNT_ID,
    R2_BUCKET,
    R2_SECRET_ACCESS_KEY,
)
from utils.r2_signing import r2_host

# Keys are never reused - every upload gets a fresh uuid - so the bytes behind
# a URL never change and the browser may keep them for as long as it likes.
# `private` keeps shared caches from holding a visitor's face.
PHOTO_CACHE_CONTROL = "private, max-age=31536000, immutable"


def prepare_photo(photo_data: bytes) -> bytes:
    """
    Downscale and re-encode a photo as JPEG, as Cloudinary did on upload.

    Visitor photos are only ever drawn as avatars and small previews, and R2
    bills on what is stored. Phone camera originals are 3-5 MB; this brings
    them to roughly a tenth of that.
    """
    from PIL import Image, ImageOps

    with Image.open(io.BytesIO(photo_data)) as img:
        # Phones record rotation in EXIF rather than in the pixels. Apply it
        # now, since re-encoding drops the tag and the photo would show sideways.
        img = ImageOps.exif_transpose(img)
        if img.mode != "RGB":
            img = img.convert("RGB")
        # thumbnail() only ever shrinks, so a small photo is kept at its size.
        img.thumbnail((PHOTO_UPLOAD_MAX_DIMENSION, PHOTO_UPLOAD_MAX_DIMENSION))
        out = io.BytesIO()
        img.save(out, format="JPEG", quality=PHOTO_UPLOAD_JPEG_QUALITY, optimize=True)
        return out.getvalue()


class R2Storage:
    """Thin wrapper around R2's S3 API. Returns (success, key_or_error_message)."""

    def __init__(self) -> None:
        self._client = None

    def _is_configured(self) -> Tuple[bool, str]:
        for name, value in (
            ("R2_ACCOUNT_ID", R2_ACCOUNT_ID),
            ("R2_ACCESS_KEY_ID", R2_ACCESS_KEY_ID),
            ("R2_SECRET_ACCESS_KEY", R2_SECRET_ACCESS_KEY),
            ("R2_BUCKET", R2_BUCKET),
        ):
            if not value:
                return False, f"{name} is not set"
        return True, ""

    @property
    def client(self):
        # Built on first use so importing this module never needs credentials.
        if self._client is None:
            import boto3
            from botocore.config import Config

            self._client = boto3.client(
                "s3",
                endpoint_url=f"https://{r2_host(R2_ACCOUNT_ID)}",
                aws_access_key_id=R2_ACCESS_KEY_ID,
                aws_secret_access_key=R2_SECRET_ACCESS_KEY,
                region_name="auto",
                config=Config(
                    signature_version="s3v4",
                    s3={"addressing_style": "path"},
                    retries={"max_attempts": 3, "mode": "standard"},
                ),
            )
        return self._client

    def put_object(self, key: str, body: bytes, content_type: str = "image/jpeg") -> None:
        """Store bytes under an exact key. Raises on failure."""
        self.client.put_object(
            Bucket=R2_BUCKET,
            Key=key,
            Body=body,
            ContentType=content_type,
            CacheControl=PHOTO_CACHE_CONTROL,
        )

    def upload_photo(
        self, photo_data: bytes, filename: str, public_id: Optional[str] = None
    ) -> Tuple[bool, str]:
        """
        Downscale a photo and store it in R2.

        Returns:
            (True, storage_key) on success - `<PHOTO_KEY_PREFIX>/<id>`, the
            same shape Cloudinary keys have, which is what records store.
            (False, error_message) on failure
        """
        configured, error = self._is_configured()
        if not configured:
            return False, error

        pid = public_id if public_id else filename.rsplit(".", 1)[0]
        key = f"{PHOTO_KEY_PREFIX}/{pid}" if PHOTO_KEY_PREFIX else pid

        try:
            self.put_object(key, prepare_photo(photo_data))
        except Exception as e:  # noqa: BLE001
            return False, f"R2 upload failed: {e}"
        return True, key

    def delete(self, key: str) -> bool:
        try:
            self.client.delete_object(Bucket=R2_BUCKET, Key=key)
            return True
        except Exception as e:  # noqa: BLE001
            print(f"Error deleting R2 photo {key}: {e}")
            return False


# Global instance used by the rest of the app
r2_storage = R2Storage()
