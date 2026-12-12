import base64
import io
import mimetypes
import os
import uuid

import boto3
from botocore.exceptions import BotoCoreError, ClientError
from odoo.exceptions import ValidationError
from PIL import Image

# LINE Flex Message hero images must be public HTTPS JPEG or PNG.
LINE_FLEX_SAFE_FORMATS = frozenset({"JPEG", "PNG"})
BROADCAST_HERO_MAX_BYTES = 5 * 1024 * 1024
BROADCAST_HERO_ALLOWED_INPUT_FORMATS = frozenset({"JPEG", "PNG", "WEBP"})


def get_s3_settings():
    return {
        "access_key": os.getenv("AWS_ACCESS_KEY_ID"),
        "secret_key": os.getenv("AWS_SECRET_ACCESS_KEY"),
        "bucket": os.getenv("AWS_S3_BUCKET_NAME"),
        "region": os.getenv("AWS_S3_REGION", "ap-southeast-1"),
        "public_url": (os.getenv("AWS_S3_PUBLIC_URL") or "").rstrip("/"),
        "prefix": (os.getenv("AWS_S3_PREFIX") or "crm").strip("/"),
    }


def is_s3_configured(settings=None):
    """Return True when the minimum AWS S3 env vars are present (not validated live)."""
    settings = settings or get_s3_settings()
    return bool(
        settings.get("access_key")
        and settings.get("secret_key")
        and settings.get("bucket")
    )


def get_public_backend_base_url(env=None, httprequest=None):
    """Public HTTPS base URL for serving locally stored broadcast hero images.

    Prefer ``BACKEND_PATH`` (deployment public API origin). Fall back to the
    current HTTP request (``X-Forwarded-Proto`` / ``X-Forwarded-Host`` /
    ``url_root``), then ``web.base.url``. LINE Flex hero URLs must be ``https://``.
    """
    backend = (os.getenv("BACKEND_PATH") or "").rstrip("/")
    if backend:
        return backend

    if httprequest is not None:
        forwarded_proto = (httprequest.headers.get("X-Forwarded-Proto") or "").split(",")[0].strip()
        forwarded_host = (httprequest.headers.get("X-Forwarded-Host") or "").split(",")[0].strip()
        host = forwarded_host or (httprequest.headers.get("Host") or "").strip()
        scheme = forwarded_proto or (getattr(httprequest, "scheme", None) or "https")
        # TLS is usually terminated at the ingress; prefer https for public hosts.
        if scheme == "http" and host and not host.startswith(("localhost", "127.0.0.1")):
            scheme = "https"
        if host:
            return f"{scheme}://{host}".rstrip("/")
        url_root = (getattr(httprequest, "url_root", None) or "").rstrip("/")
        if url_root:
            if url_root.startswith("http://") and "localhost" not in url_root and "127.0.0.1" not in url_root:
                url_root = "https://" + url_root[len("http://"):]
            return url_root

    if env is not None:
        base = (
            env["ir.config_parameter"].sudo().get_param("web.base.url") or ""
        ).rstrip("/")
        if base:
            return base
    return ""


def _validate_s3_settings(settings):
    missing = [
        name
        for name, value in (
            ("AWS_ACCESS_KEY_ID", settings["access_key"]),
            ("AWS_SECRET_ACCESS_KEY", settings["secret_key"]),
            ("AWS_S3_BUCKET_NAME", settings["bucket"]),
        )
        if not value
    ]
    if missing:
        raise ValidationError(
            "S3 is not configured. Missing environment variables: "
            + ", ".join(missing)
        )


def _build_object_key(folder, extension):
    settings = get_s3_settings()
    prefix = settings["prefix"]
    safe_folder = folder.strip("/")
    filename = f"{uuid.uuid4().hex}{extension}"
    if prefix and safe_folder:
        return f"{prefix}/{safe_folder}/{filename}"
    if prefix:
        return f"{prefix}/{filename}"
    if safe_folder:
        return f"{safe_folder}/{filename}"
    return filename


def _build_public_url(bucket, region, object_key):
    settings = get_s3_settings()
    if settings["public_url"]:
        return f"{settings['public_url']}/{object_key}"

    return f"https://{bucket}.s3.{region}.amazonaws.com/{object_key}"


def _normalize_base64_string(image_data):
    if not isinstance(image_data, str):
        return image_data

    normalized = image_data.strip()
    if normalized.startswith("data:"):
        _, _, normalized = normalized.partition(",")
    return normalized.strip()


def _decode_image_data(image_data):
    if not image_data:
        return b"", "image/jpeg", ".jpg"

    if isinstance(image_data, memoryview):
        image_data = image_data.tobytes()

    if isinstance(image_data, str):
        if image_data.startswith("http://") or image_data.startswith("https://"):
            return None, None, None
        try:
            image_bytes = base64.b64decode(_normalize_base64_string(image_data))
        except Exception as error:
            raise ValidationError("รูปภาพ base64 ไม่ถูกต้อง") from error
    else:
        image_bytes = base64.b64decode(image_data)

    image = Image.open(io.BytesIO(image_bytes))
    image_format = (image.format or "JPEG").upper()
    extension = mimetypes.guess_extension(f"image/{image_format.lower()}") or ".jpg"
    if extension == ".jpe":
        extension = ".jpg"

    mime_type = Image.MIME.get(image_format, "image/jpeg")
    return image_bytes, mime_type, extension


def _resize_image(image_bytes, max_width, max_height):
    image = Image.open(io.BytesIO(image_bytes))
    if image.mode not in ("RGB", "RGBA"):
        image = image.convert("RGB")

    image.thumbnail((max_width, max_height), Image.Resampling.LANCZOS)

    output = io.BytesIO()
    save_format = image.format or "JPEG"
    if save_format.upper() not in Image.MIME:
        save_format = "JPEG"

    if save_format.upper() == "JPEG" and image.mode == "RGBA":
        image = image.convert("RGB")

    image.save(output, format=save_format, quality=85, optimize=True)
    mime_type = Image.MIME.get(save_format.upper(), "image/jpeg")
    extension = mimetypes.guess_extension(mime_type) or ".jpg"
    if extension == ".jpe":
        extension = ".jpg"

    return output.getvalue(), mime_type, extension


def prepare_broadcast_hero_image(
    image_data,
    max_bytes=BROADCAST_HERO_MAX_BYTES,
):
    """Validate broadcast hero input and return LINE Flex-safe JPEG/PNG as base64 bytes.

    Accepts raw bytes, base64 (str/bytes), or data-URI base64. Allows JPEG/PNG/WEBP
    input; WEBP is converted to JPEG so LINE Flex always renders the hero reliably.
    """
    if not image_data:
        raise ValidationError("กรุณาส่งไฟล์รูปภาพ")

    if isinstance(image_data, memoryview):
        image_data = image_data.tobytes()

    if isinstance(image_data, str):
        try:
            image_bytes = base64.b64decode(_normalize_base64_string(image_data))
        except Exception as error:
            raise ValidationError("รูปภาพ base64 ไม่ถูกต้อง") from error
    elif isinstance(image_data, (bytes, bytearray)):
        # Already binary: try as raw image first; fall back to base64 payload.
        raw = bytes(image_data)
        try:
            Image.open(io.BytesIO(raw)).verify()
            image_bytes = raw
        except Exception:
            try:
                image_bytes = base64.b64decode(raw)
            except Exception as error:
                raise ValidationError("รูปภาพไม่ถูกต้อง") from error
    else:
        try:
            image_bytes = base64.b64decode(image_data)
        except Exception as error:
            raise ValidationError("รูปภาพ base64 ไม่ถูกต้อง") from error

    if len(image_bytes) > max_bytes:
        raise ValidationError(_broadcast_hero_size_error(max_bytes))

    try:
        image = Image.open(io.BytesIO(image_bytes))
        image.load()
    except Exception as error:
        raise ValidationError("ไฟล์นี้ไม่ใช่รูปภาพที่รองรับ") from error

    image_format = (image.format or "").upper()
    if image_format not in BROADCAST_HERO_ALLOWED_INPUT_FORMATS:
        raise ValidationError("รองรับเฉพาะไฟล์ JPEG, PNG หรือ WEBP")

    # LINE Flex only reliably renders JPEG/PNG over HTTPS.
    if image_format == "WEBP" or image_format not in LINE_FLEX_SAFE_FORMATS:
        if image.mode in ("RGBA", "LA", "P"):
            # Preserve transparency by converting WEBP→PNG; opaque → JPEG.
            has_alpha = image.mode in ("RGBA", "LA") or (
                image.mode == "P" and "transparency" in image.info
            )
            if has_alpha:
                image = image.convert("RGBA")
                save_format = "PNG"
            else:
                image = image.convert("RGB")
                save_format = "JPEG"
        else:
            if image.mode != "RGB":
                image = image.convert("RGB")
            save_format = "JPEG"
        output = io.BytesIO()
        save_kwargs = {"optimize": True}
        if save_format == "JPEG":
            save_kwargs["quality"] = 85
        image.save(output, format=save_format, **save_kwargs)
        image_bytes = output.getvalue()
    else:
        # Re-encode through PIL so corrupt/partial payloads are rejected early.
        if image.mode not in ("RGB", "RGBA"):
            image = image.convert("RGB" if image_format == "JPEG" else "RGBA")
        if image_format == "JPEG" and image.mode == "RGBA":
            image = image.convert("RGB")
        output = io.BytesIO()
        save_kwargs = {"optimize": True}
        if image_format == "JPEG":
            save_kwargs["quality"] = 85
        image.save(output, format=image_format, **save_kwargs)
        image_bytes = output.getvalue()

    if len(image_bytes) > max_bytes:
        raise ValidationError(_broadcast_hero_size_error(max_bytes, after_convert=True))

    return base64.b64encode(image_bytes)


def _broadcast_hero_size_error(max_bytes, after_convert=False):
    prefix = "ขนาดรูปภาพหลังแปลงต้องไม่เกิน" if after_convert else "ขนาดรูปภาพต้องไม่เกิน"
    if max_bytes >= 1024 * 1024:
        return f"{prefix} {max_bytes // (1024 * 1024)} MB"
    return f"{prefix} {max_bytes} bytes"


def upload_image_base64(
    image_data,
    folder,
    max_width=1920,
    max_height=1920,
):
    decoded = _decode_image_data(image_data)
    if decoded[0] is None:
        return image_data

    image_bytes, mime_type, extension = decoded
    if not image_bytes:
        return False

    image_bytes, mime_type, extension = _resize_image(
        image_bytes,
        max_width,
        max_height,
    )

    settings = get_s3_settings()
    _validate_s3_settings(settings)

    object_key = _build_object_key(folder, extension)
    client = boto3.client(
        "s3",
        aws_access_key_id=settings["access_key"],
        aws_secret_access_key=settings["secret_key"],
        region_name=settings["region"],
    )

    try:
        client.put_object(
            Bucket=settings["bucket"],
            Key=object_key,
            Body=image_bytes,
            ContentType=mime_type,
        )
    except (BotoCoreError, ClientError) as error:
        raise ValidationError(f"Failed to upload image to S3: {error}") from error

    return _build_public_url(settings["bucket"], settings["region"], object_key)
