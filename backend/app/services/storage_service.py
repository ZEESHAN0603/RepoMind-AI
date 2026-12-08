import hashlib
import hmac
import io
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Optional
from urllib.parse import quote, urlparse

import httpx

from app.core.config import settings
from app.core.logging import logger
from app.services.zip_service import ZipService


class ObjectStorageService:
    """
    S3-compatible durable object storage client (supports Backblaze B2, AWS S3, R2, MinIO)
    using AWS Signature Version 4 over async httpx. Falls back gracefully when unconfigured.
    """

    def __init__(
        self,
        endpoint_url: Optional[str] = None,
        region: Optional[str] = None,
        bucket_name: Optional[str] = None,
        key_id: Optional[str] = None,
        application_key: Optional[str] = None,
        key_prefix: Optional[str] = None,
    ) -> None:
        self.endpoint_url = (endpoint_url if endpoint_url is not None else settings.B2_ENDPOINT_URL).strip().rstrip("/")
        self.region = (region if region is not None else settings.B2_REGION).strip() or "us-west-004"
        self.bucket_name = (bucket_name if bucket_name is not None else settings.B2_BUCKET_NAME).strip()
        self.key_id = (key_id if key_id is not None else settings.B2_KEY_ID).strip()
        self.application_key = (application_key if application_key is not None else settings.B2_APPLICATION_KEY).strip()
        self.key_prefix = (key_prefix if key_prefix is not None else settings.B2_KEY_PREFIX).strip().strip("/")

    @property
    def is_configured(self) -> bool:
        """Returns True when all required S3/B2 object storage settings are present."""
        return bool(self.endpoint_url and self.bucket_name and self.key_id and self.application_key)

    def build_snapshot_key(self, user_id: str, repository_id: str, snapshot_id: str = "baseline") -> str:
        """Builds a normalized object key for a repository snapshot archive."""
        safe_user = Path(user_id).name
        safe_repo = Path(repository_id).name
        safe_snap = Path(snapshot_id.replace(":", "_").replace("/", "_")).name
        parts = [p for p in (self.key_prefix, "snapshots", safe_user, safe_repo, f"{safe_snap}.zip") if p]
        return "/".join(parts)

    def _sign_headers(
        self,
        method: str,
        object_key: str,
        payload_hash: str,
        extra_headers: Optional[Dict[str, str]] = None,
    ) -> tuple[str, Dict[str, str]]:
        """Generates AWS SigV4 authorization headers for path-style S3/B2 requests."""
        parsed = urlparse(self.endpoint_url)
        host = parsed.netloc
        base_path = parsed.path.rstrip("/")
        encoded_key = quote(object_key.lstrip("/"), safe="/-_.~")
        canonical_uri = f"{base_path}/{self.bucket_name}/{encoded_key}"
        url = f"{parsed.scheme}://{host}{canonical_uri}"

        now = datetime.now(timezone.utc)
        amz_date = now.strftime("%Y%m%dT%H%M%SZ")
        date_stamp = now.strftime("%Y%m%d")

        headers: Dict[str, str] = {
            "host": host,
            "x-amz-date": amz_date,
            "x-amz-content-sha256": payload_hash,
        }
        if extra_headers:
            for k, v in extra_headers.items():
                headers[k.lower()] = v

        sorted_keys = sorted(headers.keys())
        canonical_headers = "".join(f"{k}:{headers[k].strip()}\n" for k in sorted_keys)
        signed_headers = ";".join(sorted_keys)

        canonical_request = "\n".join([
            method.upper(),
            canonical_uri,
            "",
            canonical_headers,
            signed_headers,
            payload_hash,
        ])

        algorithm = "AWS4-HMAC-SHA256"
        credential_scope = f"{date_stamp}/{self.region}/s3/aws4_request"
        string_to_sign = "\n".join([
            algorithm,
            amz_date,
            credential_scope,
            hashlib.sha256(canonical_request.encode("utf-8")).hexdigest(),
        ])

        def _hmac(key: bytes, msg: str) -> bytes:
            return hmac.new(key, msg.encode("utf-8"), hashlib.sha256).digest()

        k_date = _hmac(f"AWS4{self.application_key}".encode("utf-8"), date_stamp)
        k_region = _hmac(k_date, self.region)
        k_service = _hmac(k_region, "s3")
        k_signing = _hmac(k_service, "aws4_request")
        signature = hmac.new(k_signing, string_to_sign.encode("utf-8"), hashlib.sha256).hexdigest()

        headers["authorization"] = (
            f"{algorithm} Credential={self.key_id}/{credential_scope}, "
            f"SignedHeaders={signed_headers}, Signature={signature}"
        )
        return url, headers

    async def upload_bytes(
        self,
        object_key: str,
        data: bytes,
        content_type: str = "application/octet-stream",
    ) -> bool:
        """Uploads raw bytes to the configured S3/B2 bucket."""
        if not self.is_configured:
            return False

        payload_hash = hashlib.sha256(data).hexdigest()
        url, headers = self._sign_headers(
            method="PUT",
            object_key=object_key,
            payload_hash=payload_hash,
            extra_headers={"content-type": content_type},
        )
        try:
            async with httpx.AsyncClient(timeout=60.0) as client:
                res = await client.put(url, content=data, headers=headers)
                if res.status_code in (200, 201):
                    return True
                logger.warning("Object storage PUT %s returned HTTP %s", object_key, res.status_code)
        except Exception as exc:
            logger.warning("Object storage PUT %s failed: %s", object_key, exc)
        return False

    async def download_bytes(self, object_key: str) -> Optional[bytes]:
        """Downloads raw bytes from the configured S3/B2 bucket."""
        if not self.is_configured:
            return None

        payload_hash = hashlib.sha256(b"").hexdigest()
        url, headers = self._sign_headers(
            method="GET",
            object_key=object_key,
            payload_hash=payload_hash,
        )
        try:
            async with httpx.AsyncClient(timeout=60.0) as client:
                res = await client.get(url, headers=headers)
                if res.status_code == 200:
                    return res.content
                if res.status_code != 404:
                    logger.warning("Object storage GET %s returned HTTP %s", object_key, res.status_code)
        except Exception as exc:
            logger.warning("Object storage GET %s failed: %s", object_key, exc)
        return None

    async def upload_directory_snapshot(
        self,
        user_id: str,
        repository_id: str,
        source_dir: Path,
        snapshot_id: str = "baseline",
    ) -> bool:
        """Packages a local snapshot directory as a ZIP archive and uploads it to object storage."""
        if not self.is_configured or not source_dir.exists():
            return False

        buf = io.BytesIO()
        ignore_dirs = {".git", "__pycache__", "node_modules", ".venv", "dist", "coverage"}
        with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for file_path in source_dir.rglob("*"):
                if not file_path.is_file():
                    continue
                rel = file_path.relative_to(source_dir)
                if any(part in ignore_dirs for part in rel.parts):
                    continue
                zf.write(file_path, arcname=rel.as_posix())

        object_key = self.build_snapshot_key(user_id, repository_id, snapshot_id)
        ok = await self.upload_bytes(object_key, buf.getvalue(), content_type="application/zip")
        if ok:
            logger.info("Uploaded snapshot %s for repo %s to object storage", snapshot_id, repository_id)
        return ok

    async def download_directory_snapshot(
        self,
        user_id: str,
        repository_id: str,
        target_dir: Path,
        snapshot_id: str = "baseline",
    ) -> bool:
        """Downloads and safely extracts a snapshot archive from object storage into target_dir."""
        if not self.is_configured:
            return False

        object_key = self.build_snapshot_key(user_id, repository_id, snapshot_id)
        archive_bytes = await self.download_bytes(object_key)
        if not archive_bytes:
            return False

        target_dir.mkdir(parents=True, exist_ok=True)
        temp_zip = target_dir.parent / f".tmp_{repository_id}_{snapshot_id}.zip"
        try:
            temp_zip.write_bytes(archive_bytes)
            ZipService.validate_and_extract(temp_zip, target_dir, strip_root_folder=False)
            logger.info("Hydrated snapshot %s for repo %s from object storage", snapshot_id, repository_id)
            return True
        except Exception as exc:
            logger.warning("Failed to extract hydrated snapshot %s for repo %s: %s", snapshot_id, repository_id, exc)
            return False
        finally:
            temp_zip.unlink(missing_ok=True)
