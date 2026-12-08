import hashlib
import hmac
import io
import os
import re
import xml.etree.ElementTree as ET
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple
from urllib.parse import quote, urlparse

import httpx

from app.core.config import settings
from app.core.exceptions import BadRequestException, ForbiddenException
from app.core.logging import logger
from app.services.discovery_service import BINARY_EXTENSIONS
from app.services.zip_service import ZipService

SAFE_SEGMENT_RE = re.compile(r"^[a-zA-Z0-9._-]+$")

SECRET_FILENAMES: Set[str] = {
    ".env",
    ".env.local",
    ".env.development",
    ".env.production",
    ".env.staging",
    ".env.test",
    ".npmrc",
    ".pypirc",
    ".netrc",
    "id_rsa",
    "id_dsa",
    "id_ed25519",
    "id_ecdsa",
    "credentials.json",
    "secrets.json",
    "secrets.yaml",
    "secrets.yml",
}

ALLOWED_ENV_TEMPLATES: Set[str] = {
    ".env.example",
    ".env.template",
    ".env.sample",
}

SECRET_EXTENSIONS: Set[str] = {
    ".pem",
    ".key",
    ".p12",
    ".pfx",
    ".jks",
    ".keystore",
    ".kdbx",
}

SNAPSHOT_IGNORE_DIRS: Set[str] = {
    ".git",
    "node_modules",
    ".venv",
    "venv",
    "__pycache__",
    "dist",
    "build",
    "out",
    ".next",
    ".nuxt",
    ".svelte-kit",
    ".turbo",
    ".cache",
    "coverage",
    "vendor",
    "target",
    "bin",
    "obj",
    "site-packages",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
}


class ObjectStorageService:
    """
    S3-compatible durable object storage client (supports Backblaze B2, AWS S3, R2, MinIO)
    using AWS Signature Version 4 over async httpx. Enforces tenant-aware object keys,
    secret/binary exclusions, size limits, and SHA-256 verification.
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

    @classmethod
    def _validate_id_segment(cls, value: str, field_name: str) -> str:
        clean = (value or "").strip()
        if not clean or ".." in clean or "/" in clean or "\\" in clean or "\x00" in clean:
            raise BadRequestException(f"Invalid {field_name} for object storage key.")
        if not SAFE_SEGMENT_RE.match(clean):
            raise BadRequestException(f"Unsafe characters in {field_name} for object storage key.")
        return clean

    def validate_object_key(
        self,
        object_key: str,
        *,
        expected_user_id: Optional[str] = None,
        expected_repository_id: Optional[str] = None,
    ) -> str:
        """
        Validates an object storage key against path traversal, null bytes, and
        optional multi-tenant user/repository ownership.
        """
        if not object_key or "\x00" in object_key or "\\" in object_key:
            raise BadRequestException("Invalid object storage key.")
        raw = object_key.strip()
        if raw.startswith("/"):
            raise BadRequestException("Object storage key must be relative.")
        parts = [p for p in raw.split("/") if p != ""]
        if not parts or any(p in (".", "..") for p in parts):
            raise BadRequestException("Path traversal detected in object storage key.")
        normalized = "/".join(parts)

        if self.key_prefix:
            expected_prefix = f"{self.key_prefix}/"
            if not normalized.startswith(expected_prefix):
                raise ForbiddenException("Object key does not belong to configured storage prefix.")
            rest_parts = normalized[len(expected_prefix):].split("/")
        else:
            rest_parts = parts

        if expected_user_id is not None:
            safe_user = self._validate_id_segment(expected_user_id, "user_id")
            if len(rest_parts) < 3 or rest_parts[1] != safe_user:
                raise ForbiddenException("Cross-tenant object storage access denied.")
            if expected_repository_id is not None:
                safe_repo = self._validate_id_segment(expected_repository_id, "repository_id")
                if rest_parts[2] != safe_repo:
                    raise ForbiddenException("Repository object storage access denied.")

        return normalized

    def build_snapshot_key(self, user_id: str, repository_id: str, snapshot_id: str = "baseline") -> str:
        """Builds a tenant-isolated, traversal-safe object key for a repository snapshot archive."""
        safe_user = self._validate_id_segment(user_id, "user_id")
        safe_repo = self._validate_id_segment(repository_id, "repository_id")
        raw_snap = (snapshot_id or "baseline").strip().replace(":", "_")
        safe_snap = self._validate_id_segment(raw_snap, "snapshot_id")
        parts = [p for p in (self.key_prefix, "snapshots", safe_user, safe_repo, f"{safe_snap}.zip") if p]
        return "/".join(parts)

    def build_file_object_key(
        self, user_id: str, repository_id: str, commit_sha: str, file_path: str
    ) -> str:
        """Builds a tenant-isolated object key for an individual repository source file."""
        safe_user = self._validate_id_segment(user_id, "user_id")
        safe_repo = self._validate_id_segment(repository_id, "repository_id")
        safe_sha = self._validate_id_segment(commit_sha or "baseline", "commit_sha")
        clean_path = (file_path or "").replace("\\", "/").strip().lstrip("/")
        if not clean_path or "\x00" in clean_path:
            raise BadRequestException("Invalid file path for object storage.")
        path_parts = [p for p in clean_path.split("/") if p != ""]
        if not path_parts or any(p in (".", "..") for p in path_parts):
            raise BadRequestException("Path traversal detected in file path.")
        parts = [
            p
            for p in (self.key_prefix, "repos", safe_user, safe_repo, safe_sha, "files", *path_parts)
            if p
        ]
        return "/".join(parts)

    @classmethod
    def should_exclude_from_snapshot(
        cls,
        rel_path: str,
        size_bytes: int,
        *,
        file_head: bytes = b"",
        max_file_size_bytes: Optional[int] = None,
    ) -> Optional[str]:
        """
        Determines whether a file should be excluded from persistent snapshot storage.
        Returns a human-readable exclusion reason, or None if the file is eligible.
        """
        norm = rel_path.replace("\\", "/").strip("/")
        if not norm:
            return "empty_path"
        parts = norm.split("/")
        if any(p in SNAPSHOT_IGNORE_DIRS or p.startswith(".git") for p in parts[:-1]):
            return "ignored_directory"

        filename = parts[-1]
        filename_lower = filename.lower()
        ext = Path(filename_lower).suffix

        if filename_lower not in ALLOWED_ENV_TEMPLATES:
            if filename_lower in SECRET_FILENAMES or filename_lower.startswith(".env."):
                return "secret_or_credential_file"
            if ext in SECRET_EXTENSIONS or filename_lower.startswith("service-account"):
                return "secret_or_credential_file"

        if ext in BINARY_EXTENSIONS:
            return "binary_extension"

        limit = max_file_size_bytes if max_file_size_bytes is not None else settings.B2_MAX_FILE_SIZE_BYTES
        if limit > 0 and size_bytes > limit:
            return f"exceeds_max_file_size_{limit}"

        if file_head and b"\x00" in file_head[:8192]:
            return "binary_content"

        return None

    @classmethod
    def package_filtered_snapshot(
        cls,
        source_dir: Path,
        *,
        max_file_size_bytes: Optional[int] = None,
        max_snapshot_bytes: Optional[int] = None,
    ) -> Tuple[bytes, Dict[str, Any]]:
        """
        Packages source files from source_dir into a deterministic ZIP archive,
        applying directory, secret, binary, and size-limit exclusions and computing
        SHA-256 checksums for the archive and every included file.
        """
        if not source_dir.exists():
            raise BadRequestException("Snapshot source directory does not exist.")

        max_snap = max_snapshot_bytes if max_snapshot_bytes is not None else settings.B2_MAX_SNAPSHOT_SIZE_BYTES
        max_file = max_file_size_bytes if max_file_size_bytes is not None else settings.B2_MAX_FILE_SIZE_BYTES

        buf = io.BytesIO()
        included_files: Dict[str, Dict[str, Any]] = {}
        excluded_summary: Dict[str, int] = {}
        total_source_bytes = 0
        excluded_count = 0

        candidates: List[Path] = []
        for root, dirs, files in os.walk(source_dir):
            dirs[:] = sorted(d for d in dirs if d not in SNAPSHOT_IGNORE_DIRS and not d.startswith(".git"))
            for fname in sorted(files):
                candidates.append(Path(root) / fname)

        with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for file_path in candidates:
                rel = file_path.relative_to(source_dir).as_posix()
                try:
                    size_bytes = file_path.stat().st_size
                except OSError:
                    excluded_count += 1
                    excluded_summary["unreadable"] = excluded_summary.get("unreadable", 0) + 1
                    continue

                try:
                    raw_bytes = file_path.read_bytes()
                except OSError:
                    excluded_count += 1
                    excluded_summary["unreadable"] = excluded_summary.get("unreadable", 0) + 1
                    continue

                reason = cls.should_exclude_from_snapshot(
                    rel,
                    size_bytes,
                    file_head=raw_bytes[:8192],
                    max_file_size_bytes=max_file,
                )
                if reason:
                    excluded_count += 1
                    excluded_summary[reason] = excluded_summary.get(reason, 0) + 1
                    continue

                if max_snap > 0 and (total_source_bytes + len(raw_bytes)) > max_snap:
                    excluded_count += 1
                    excluded_summary["snapshot_size_limit_exceeded"] = (
                        excluded_summary.get("snapshot_size_limit_exceeded", 0) + 1
                    )
                    continue

                file_sha = hashlib.sha256(raw_bytes).hexdigest()
                zf.writestr(rel, raw_bytes)
                total_source_bytes += len(raw_bytes)
                included_files[rel] = {
                    "size_bytes": len(raw_bytes),
                    "sha256": file_sha,
                }

        archive_bytes = buf.getvalue()
        archive_sha256 = hashlib.sha256(archive_bytes).hexdigest()
        manifest = {
            "archive_sha256": archive_sha256,
            "archive_size_bytes": len(archive_bytes),
            "source_size_bytes": total_source_bytes,
            "included_file_count": len(included_files),
            "excluded_file_count": excluded_count,
            "excluded_reasons": excluded_summary,
            "files": included_files,
        }
        return archive_bytes, manifest

    def _sign_headers(
        self,
        method: str,
        object_key: str,
        payload_hash: str,
        extra_headers: Optional[Dict[str, str]] = None,
        query_params: Optional[Dict[str, str]] = None,
    ) -> tuple[str, Dict[str, str]]:
        """Generates AWS SigV4 authorization headers for path-style S3/B2 requests."""
        parsed = urlparse(self.endpoint_url)
        host = parsed.netloc
        base_path = parsed.path.rstrip("/")

        if object_key:
            encoded_key = quote(object_key.lstrip("/"), safe="/-_.~")
            canonical_uri = f"{base_path}/{self.bucket_name}/{encoded_key}"
        else:
            canonical_uri = f"{base_path}/{self.bucket_name}"

        canonical_query = ""
        if query_params:
            encoded_pairs = sorted(
                (quote(str(k), safe="-_.~"), quote(str(v), safe="-_.~"))
                for k, v in query_params.items()
            )
            canonical_query = "&".join(f"{k}={v}" for k, v in encoded_pairs)

        url = f"{parsed.scheme}://{host}{canonical_uri}"
        if canonical_query:
            url = f"{url}?{canonical_query}"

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
            canonical_query,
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
        safe_key = self.validate_object_key(object_key)
        payload_hash = hashlib.sha256(data).hexdigest()
        url, headers = self._sign_headers(
            method="PUT",
            object_key=safe_key,
            payload_hash=payload_hash,
            extra_headers={"content-type": content_type},
        )
        try:
            async with httpx.AsyncClient(timeout=60.0) as client:
                res = await client.put(url, content=data, headers=headers)
                if res.status_code in (200, 201):
                    return True
                logger.warning("Object storage PUT %s returned HTTP %s", safe_key, res.status_code)
        except Exception as exc:
            logger.warning("Object storage PUT %s failed: %s", safe_key, exc)
        return False

    async def download_bytes(
        self,
        object_key: str,
        expected_sha256: Optional[str] = None,
    ) -> Optional[bytes]:
        """Downloads raw bytes from the configured S3/B2 bucket, optionally verifying SHA-256."""
        if not self.is_configured:
            return None
        safe_key = self.validate_object_key(object_key)
        payload_hash = hashlib.sha256(b"").hexdigest()
        url, headers = self._sign_headers(
            method="GET",
            object_key=safe_key,
            payload_hash=payload_hash,
        )
        try:
            async with httpx.AsyncClient(timeout=60.0) as client:
                res = await client.get(url, headers=headers)
                if res.status_code == 200:
                    content = res.content
                    if expected_sha256:
                        actual = hashlib.sha256(content).hexdigest()
                        if actual != expected_sha256:
                            logger.error(
                                "Checksum mismatch downloading %s: expected %s, got %s",
                                safe_key,
                                expected_sha256,
                                actual,
                            )
                            return None
                    return content
                if res.status_code != 404:
                    logger.warning("Object storage GET %s returned HTTP %s", safe_key, res.status_code)
        except Exception as exc:
            logger.warning("Object storage GET %s failed: %s", safe_key, exc)
        return None

    async def head_object(self, object_key: str) -> Optional[Dict[str, Any]]:
        """Retrieves metadata for an object in B2/S3 via HEAD, or None if missing."""
        if not self.is_configured:
            return None
        safe_key = self.validate_object_key(object_key)
        payload_hash = hashlib.sha256(b"").hexdigest()
        url, headers = self._sign_headers(
            method="HEAD",
            object_key=safe_key,
            payload_hash=payload_hash,
        )
        try:
            async with httpx.AsyncClient(timeout=20.0) as client:
                res = await client.head(url, headers=headers)
                if res.status_code == 200:
                    cl_raw = res.headers.get("content-length")
                    return {
                        "key": safe_key,
                        "content_length": int(cl_raw) if cl_raw and cl_raw.isdigit() else 0,
                        "etag": (res.headers.get("etag") or "").strip('"'),
                        "content_type": res.headers.get("content-type"),
                        "last_modified": res.headers.get("last-modified"),
                    }
                if res.status_code != 404:
                    logger.warning("Object storage HEAD %s returned HTTP %s", safe_key, res.status_code)
        except Exception as exc:
            logger.warning("Object storage HEAD %s failed: %s", safe_key, exc)
        return None

    async def exists(self, object_key: str) -> bool:
        """Checks whether an object exists in B2/S3."""
        return (await self.head_object(object_key)) is not None

    async def delete_object(self, object_key: str) -> bool:
        """Deletes an object from B2/S3."""
        if not self.is_configured:
            return False
        safe_key = self.validate_object_key(object_key)
        payload_hash = hashlib.sha256(b"").hexdigest()
        url, headers = self._sign_headers(
            method="DELETE",
            object_key=safe_key,
            payload_hash=payload_hash,
        )
        try:
            async with httpx.AsyncClient(timeout=20.0) as client:
                res = await client.delete(url, headers=headers)
                if res.status_code in (200, 204, 404):
                    return True
                logger.warning("Object storage DELETE %s returned HTTP %s", safe_key, res.status_code)
        except Exception as exc:
            logger.warning("Object storage DELETE %s failed: %s", safe_key, exc)
        return False

    async def list_objects(self, prefix: str, max_keys: int = 1000) -> List[Dict[str, Any]]:
        """Lists objects under a prefix using S3 ListObjectsV2."""
        if not self.is_configured:
            return []
        safe_prefix = self.validate_object_key(prefix)
        payload_hash = hashlib.sha256(b"").hexdigest()
        query_params = {
            "list-type": "2",
            "max-keys": str(max(1, min(max_keys, 1000))),
            "prefix": safe_prefix,
        }
        url, headers = self._sign_headers(
            method="GET",
            object_key="",
            payload_hash=payload_hash,
            query_params=query_params,
        )
        try:
            async with httpx.AsyncClient(timeout=30.0) as client:
                res = await client.get(url, headers=headers)
                if res.status_code != 200:
                    logger.warning("Object storage LIST %s returned HTTP %s", safe_prefix, res.status_code)
                    return []
                root = ET.fromstring(res.text)
                items: List[Dict[str, Any]] = []
                for elem in root.iter():
                    if elem.tag.endswith("Contents"):
                        obj: Dict[str, Any] = {}
                        for child in elem:
                            tag = child.tag.split("}")[-1]
                            if tag == "Key":
                                obj["key"] = child.text or ""
                            elif tag == "Size":
                                obj["size"] = int(child.text) if child.text and child.text.isdigit() else 0
                            elif tag == "ETag":
                                obj["etag"] = (child.text or "").strip('"')
                            elif tag == "LastModified":
                                obj["last_modified"] = child.text or ""
                        if obj.get("key"):
                            items.append(obj)
                return items
        except Exception as exc:
            logger.warning("Object storage LIST %s failed: %s", safe_prefix, exc)
            return []

    async def upload_verified_snapshot(
        self,
        user_id: str,
        repository_id: str,
        source_dir: Path,
        snapshot_id: str = "baseline",
    ) -> Dict[str, Any]:
        """
        Packages filtered snapshot, uploads to B2/S3, and verifies uploaded size via HEAD.
        Returns verification metadata dict with 'verified' boolean.
        """
        object_key = self.build_snapshot_key(user_id, repository_id, snapshot_id)
        if not self.is_configured or not source_dir.exists():
            return {"verified": False, "object_key": object_key, "error": "Storage not configured or source missing"}

        archive_bytes, manifest = self.package_filtered_snapshot(source_dir)
        expected_size = len(archive_bytes)
        expected_sha = manifest["archive_sha256"]

        # Idempotent check: reuse existing object only if size AND actual SHA-256 checksum match
        existing_meta = await self.head_object(object_key)
        if existing_meta and existing_meta.get("content_length") == expected_size:
            verified_existing = await self.download_bytes(object_key, expected_sha256=expected_sha)
            if verified_existing is not None:
                return {
                    "verified": True,
                    "object_key": object_key,
                    "bucket_name": self.bucket_name,
                    "checksum_sha256": expected_sha,
                    "archive_size_bytes": expected_size,
                    "source_size_bytes": manifest["source_size_bytes"],
                    "file_count": manifest["included_file_count"],
                    "excluded_file_count": manifest["excluded_file_count"],
                    "manifest": manifest,
                    "reused_existing": True,
                }

        ok = await self.upload_bytes(object_key, archive_bytes, content_type="application/zip")
        if not ok:
            return {
                "verified": False,
                "object_key": object_key,
                "error": "Object upload failed",
                "manifest": manifest,
            }

        # Verify uploaded object exists and matches expected size
        head_meta = await self.head_object(object_key)
        if head_meta is None:
            return {
                "verified": False,
                "object_key": object_key,
                "error": "Post-upload HEAD verification failed: object metadata unavailable",
                "manifest": manifest,
            }
        if head_meta.get("content_length") != expected_size:
            await self.delete_object(object_key)
            return {
                "verified": False,
                "object_key": object_key,
                "error": f"Uploaded size verification mismatch (expected {expected_size}, got {head_meta.get('content_length')})",
                "manifest": manifest,
            }

        return {
            "verified": True,
            "object_key": object_key,
            "bucket_name": self.bucket_name,
            "checksum_sha256": expected_sha,
            "archive_size_bytes": expected_size,
            "source_size_bytes": manifest["source_size_bytes"],
            "file_count": manifest["included_file_count"],
            "excluded_file_count": manifest["excluded_file_count"],
            "manifest": manifest,
            "reused_existing": False,
        }

    async def upload_directory_snapshot(
        self,
        user_id: str,
        repository_id: str,
        source_dir: Path,
        snapshot_id: str = "baseline",
    ) -> bool:
        """Packages a local snapshot directory as a filtered ZIP archive and uploads it to object storage."""
        if not self.is_configured or not source_dir.exists():
            return False

        archive_bytes, _ = self.package_filtered_snapshot(source_dir)
        object_key = self.build_snapshot_key(user_id, repository_id, snapshot_id)
        ok = await self.upload_bytes(object_key, archive_bytes, content_type="application/zip")
        if ok:
            logger.info("Uploaded snapshot %s for repo %s to object storage", snapshot_id, repository_id)
        return ok

    async def download_directory_snapshot(
        self,
        user_id: str,
        repository_id: str,
        target_dir: Path,
        snapshot_id: str = "baseline",
        expected_sha256: Optional[str] = None,
    ) -> bool:
        """Downloads, optionally checksum-verifies, and safely extracts a snapshot archive into target_dir."""
        if not self.is_configured:
            return False

        object_key = self.build_snapshot_key(user_id, repository_id, snapshot_id)
        archive_bytes = (
            await self.download_bytes(object_key, expected_sha256=expected_sha256)
            if expected_sha256
            else await self.download_bytes(object_key)
        )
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
