"""
Signed, expiring links to photos in a private Cloudflare R2 bucket.

The bucket is never public. A browser can only load a photo through a URL this
module signs, and that URL stops working once it expires - a link that leaks
out of the app in a screenshot or a forwarded message is dead within hours
rather than valid forever.

The signature is AWS SigV4 in query-string form, which R2 accepts because it
speaks the S3 API. It is computed here rather than with boto3 so that the
signing time can be pinned to the start of a fixed window. boto3 signs with
the current second, which makes every API response carry a URL the browser
has never seen and defeats its image cache entirely: a guard's list screen
would re-download every avatar on every refresh. Pinning the time means one
URL per photo per window, so repeat loads come from cache.

Every URL is valid for at least one full window and at most two, whatever
moment within a window it was signed in.
"""

import hashlib
import hmac
import time
from datetime import datetime, timezone
from typing import Optional
from urllib.parse import quote, unquote, urlsplit

_ALGORITHM = "AWS4-HMAC-SHA256"
# R2 ignores the region, but SigV4 needs one in the credential scope.
_REGION = "auto"
_SERVICE = "s3"
# R2 rejects a presigned URL that claims to live longer than a week.
MAX_EXPIRY_SECONDS = 7 * 24 * 60 * 60


def r2_host(account_id: str) -> str:
    return f"{account_id}.r2.cloudflarestorage.com"


def _object_path(bucket: str, key: str) -> str:
    # Path-style addressing. Slashes separate the key's folders and stay as
    # they are; everything else outside the unreserved set is escaped, which
    # covers the spaces in keys imported under their original filename.
    return f"/{quote(bucket, safe='')}/{quote(key, safe='/')}"


def _hmac(key: bytes, message: str) -> bytes:
    return hmac.new(key, message.encode("utf-8"), hashlib.sha256).digest()


def signed_get_url(
    key: str,
    *,
    account_id: str,
    bucket: str,
    access_key_id: str,
    secret_access_key: str,
    window_seconds: int,
    now: Optional[float] = None,
) -> str:
    """Return a URL that lets a browser GET `key` for one to two windows."""
    if window_seconds <= 0 or 2 * window_seconds > MAX_EXPIRY_SECONDS:
        raise ValueError(
            f"window_seconds must be between 1 and {MAX_EXPIRY_SECONDS // 2}, "
            f"got {window_seconds}"
        )

    now = time.time() if now is None else now
    signed_at = datetime.fromtimestamp(
        int(now // window_seconds) * window_seconds, tz=timezone.utc
    )
    amz_date = signed_at.strftime("%Y%m%dT%H%M%SZ")
    scope = f"{signed_at.strftime('%Y%m%d')}/{_REGION}/{_SERVICE}/aws4_request"

    host = r2_host(account_id)
    path = _object_path(bucket, key)
    params = {
        "X-Amz-Algorithm": _ALGORITHM,
        "X-Amz-Credential": f"{access_key_id}/{scope}",
        "X-Amz-Date": amz_date,
        "X-Amz-Expires": str(2 * window_seconds),
        "X-Amz-SignedHeaders": "host",
    }
    query = "&".join(
        f"{quote(name, safe='')}={quote(value, safe='')}"
        for name, value in sorted(params.items())
    )

    canonical_request = "\n".join(
        ["GET", path, query, f"host:{host}", "", "host", "UNSIGNED-PAYLOAD"]
    )
    string_to_sign = "\n".join(
        [
            _ALGORITHM,
            amz_date,
            scope,
            hashlib.sha256(canonical_request.encode("utf-8")).hexdigest(),
        ]
    )

    signing_key = _hmac(("AWS4" + secret_access_key).encode("utf-8"), scope.split("/")[0])
    for part in (_REGION, _SERVICE, "aws4_request"):
        signing_key = _hmac(signing_key, part)
    signature = hmac.new(
        signing_key, string_to_sign.encode("utf-8"), hashlib.sha256
    ).hexdigest()

    return f"https://{host}{path}?{query}&X-Amz-Signature={signature}"


def key_from_r2_url(url: Optional[str], *, account_id: str, bucket: str) -> Optional[str]:
    """
    Recover the storage key from a URL signed for this account and bucket.

    The apps send the URL an upload returned straight back when they create a
    visit, so this is what stops a link that expires in hours from being saved
    as the permanent reference to a photo.
    """
    if not isinstance(url, str) or not account_id or not bucket:
        return None

    parts = urlsplit(url.strip())
    if parts.scheme.lower() not in ("http", "https"):
        return None
    if (parts.hostname or "").lower() != r2_host(account_id).lower():
        return None

    prefix = f"/{quote(bucket, safe='')}/"
    if not parts.path.startswith(prefix):
        return None

    key = unquote(parts.path[len(prefix) :])
    return key or None
