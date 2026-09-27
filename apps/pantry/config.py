"""
Configuration settings for the Pantry API
"""
import os
from dotenv import load_dotenv

load_dotenv()

# Basic environment mode: development | production
APP_ENV = os.getenv("APP_ENV", os.getenv("ENV", "development")).lower()

# Database
MONGODB_URI = os.getenv("MONGODB_URI", "mongodb://localhost:27017")
DATABASE_NAME = os.getenv("DATABASE_NAME", "sm_visitor")

# JWT - centralized and validated
# Do NOT set insecure defaults for production. In production the environment
# must provide a JWT_SECRET; in development we allow a clear local default.
_jwt_secret = os.getenv("JWT_SECRET")
if not _jwt_secret:
    if APP_ENV in ("production", "prod"):
        raise RuntimeError("JWT_SECRET environment variable must be set in production")
    # Development fallback (explicit): keep obvious value to encourage change
    _jwt_secret = "dev-local-secret-change-me"

JWT_SECRET = _jwt_secret
JWT_ALGORITHM = os.getenv("JWT_ALGORITHM", "HS256")
JWT_EXPIRY_DAYS = int(os.getenv("JWT_EXPIRY_DAYS", "7"))

# OTP
OTP_LENGTH = int(os.getenv("OTP_LENGTH", "6"))
OTP_EXPIRY_MINUTES = int(os.getenv("OTP_EXPIRY_MINUTES", "5"))

# Storage
STORAGE_TYPE = os.getenv("STORAGE_TYPE", "local")  # local or s3
LOCAL_STORAGE_PATH = os.getenv("LOCAL_STORAGE_PATH", "./storage")

# S3 Configuration (if using S3)
S3_BUCKET = os.getenv("S3_BUCKET", "")
S3_REGION = os.getenv("S3_REGION", "us-east-1")
S3_ACCESS_KEY = os.getenv("S3_ACCESS_KEY", "")
S3_SECRET_KEY = os.getenv("S3_SECRET_KEY", "")

# Which image host delivers visitor photos. Records store a provider-independent
# storage key, so moving to another host is this variable plus a copy of the
# files - not a rewrite of every row, which is what an account switch cost us
# the first time.
PHOTO_PROVIDER = os.getenv("PHOTO_PROVIDER", "cloudinary").strip().lower()

SUPPORTED_PHOTO_PROVIDERS = ("cloudinary", "r2")

if PHOTO_PROVIDER not in SUPPORTED_PHOTO_PROVIDERS:
    # Fail at boot rather than on the first photo somebody tries to load.
    raise RuntimeError(
        f"PHOTO_PROVIDER={PHOTO_PROVIDER!r} is not supported. "
        f"Expected one of: {', '.join(SUPPORTED_PHOTO_PROVIDERS)}"
    )

# Cloudflare R2. The bucket stays private: photos are only ever reached through
# a signed link the API hands out, which expires. See utils/r2_signing.py.
R2_ACCOUNT_ID = os.getenv("R2_ACCOUNT_ID", "").strip()
R2_ACCESS_KEY_ID = os.getenv("R2_ACCESS_KEY_ID", "").strip()
R2_SECRET_ACCESS_KEY = os.getenv("R2_SECRET_ACCESS_KEY", "").strip()
R2_BUCKET = os.getenv("R2_BUCKET", "").strip()
# Signed links are pinned to windows of this length so a photo keeps the same
# URL - and stays in the browser cache - for the whole window. Each link is
# valid for between one and two windows.
R2_SIGNED_URL_WINDOW_SECONDS = int(os.getenv("R2_SIGNED_URL_WINDOW_SECONDS", "3600"))

if PHOTO_PROVIDER == "r2":
    _missing_r2 = [
        name
        for name, value in (
            ("R2_ACCOUNT_ID", R2_ACCOUNT_ID),
            ("R2_ACCESS_KEY_ID", R2_ACCESS_KEY_ID),
            ("R2_SECRET_ACCESS_KEY", R2_SECRET_ACCESS_KEY),
            ("R2_BUCKET", R2_BUCKET),
        )
        if not value
    ]
    if _missing_r2:
        # Without these every photo would render as a broken image, so refuse
        # to start instead.
        raise RuntimeError(f"PHOTO_PROVIDER=r2 requires {', '.join(_missing_r2)}")
    # R2 refuses a signed link that claims to live longer than a week.
    if not 0 < R2_SIGNED_URL_WINDOW_SECONDS <= 7 * 24 * 60 * 60 // 2:
        raise RuntimeError("R2_SIGNED_URL_WINDOW_SECONDS must be between 1 and 302400")

# Cloudinary Configuration
CLOUDINARY_CLOUD_NAME = os.getenv("CLOUDINARY_CLOUD_NAME", "")
CLOUDINARY_API_KEY = os.getenv("CLOUDINARY_API_KEY", "")
CLOUDINARY_API_SECRET = os.getenv("CLOUDINARY_API_SECRET", "")
CLOUDINARY_FOLDER = os.getenv("CLOUDINARY_FOLDER", "sm-visitor/photos")

# Cloud names we no longer deliver from (e.g. an account replaced after it hit
# its plan quota). Comma separated. URLs pointing at these are reported to the
# apps as needing a fresh photo. Any cloud name that simply differs from
# CLOUDINARY_CLOUD_NAME is treated the same way, so this list is only needed
# for clouds that are still technically reachable but should not be used.
CLOUDINARY_RETIRED_CLOUD_NAMES = {
    name.strip().lower()
    for name in os.getenv("CLOUDINARY_RETIRED_CLOUD_NAMES", "").split(",")
    if name.strip()
}

# Photos are downscaled and re-encoded on the way in. Visitor snapshots are
# only ever shown as small avatars, so storing 4000px camera originals burns
# storage and delivery credits for pixels nobody sees.
CLOUDINARY_UPLOAD_MAX_DIMENSION = int(os.getenv("CLOUDINARY_UPLOAD_MAX_DIMENSION", "1280"))
CLOUDINARY_UPLOAD_QUALITY = os.getenv("CLOUDINARY_UPLOAD_QUALITY", "auto:good")

# R2 stores exactly the bytes it is given, so the API does the downscaling
# Cloudinary did on the way in. Same cap, so photos look the same either way.
PHOTO_UPLOAD_MAX_DIMENSION = int(
    os.getenv("PHOTO_UPLOAD_MAX_DIMENSION", str(CLOUDINARY_UPLOAD_MAX_DIMENSION))
)
PHOTO_UPLOAD_JPEG_QUALITY = int(os.getenv("PHOTO_UPLOAD_JPEG_QUALITY", "82"))
# Folder new storage keys are created under. Defaults to the Cloudinary folder
# so keys keep the one shape whichever host wrote them.
PHOTO_KEY_PREFIX = os.getenv("PHOTO_KEY_PREFIX", CLOUDINARY_FOLDER).strip("/")

# CORS
DEFAULT_ALLOWED_ORIGINS = [
    "http://localhost:3000",
    "http://localhost:3001",
    "http://127.0.0.1:3000",
    "http://127.0.0.1:3001",
]

_env_allowed_origins = [
    origin.strip()
    for origin in os.getenv("ALLOWED_ORIGINS", "").split(",")
    if origin.strip()
]

# Keep the local dev origins available even if the runtime environment
# provides a narrower allow-list. This prevents browser CORS failures when
# Orbit runs on :3000 and Pantry is served from :8000.
ALLOWED_ORIGINS = list(dict.fromkeys([*_env_allowed_origins, *DEFAULT_ALLOWED_ORIGINS]))

# App URLs
ORBIT_URL = os.getenv("ORBIT_URL", "http://localhost:3000")
HORIZON_URL = os.getenv("HORIZON_URL", "http://localhost:3001")
PANTRY_URL = os.getenv("PANTRY_URL", "http://localhost:8000")

# Photo signing secret used to generate short-lived signed URLs for browser
# image loading when Authorization headers are not available.
# Prefer explicit PHOTO_SIGNING_SECRET in production. Fall back to
# `JWT_SECRET` only in non-production to preserve backward compatibility.
_photo_signing_secret = os.getenv("PHOTO_SIGNING_SECRET")
if not _photo_signing_secret:
    if APP_ENV in ("production", "prod"):
        raise RuntimeError("PHOTO_SIGNING_SECRET environment variable must be set in production")
    _photo_signing_secret = JWT_SECRET

PHOTO_SIGNING_SECRET = _photo_signing_secret

# Create storage directory if it doesn't exist
os.makedirs(LOCAL_STORAGE_PATH, exist_ok=True)
os.makedirs(os.path.join(LOCAL_STORAGE_PATH, "buffer"), exist_ok=True)
