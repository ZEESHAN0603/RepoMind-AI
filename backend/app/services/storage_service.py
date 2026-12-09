import asyncio
import email.utils
import hashlib
import hmac
import os
import random
import re
import tempfile
import xml.etree.ElementTree as ET
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, AsyncIterator, Awaitable, Callable, Dict, List, Optional, Set, Tuple
from urllib.parse import quote, urlparse

import httpx

from app.core.config import settings
from app.core.exceptions import BadRequestException, ForbiddenException
from app.core.logging import logger
from app.services.discovery_service import BINARY_EXTENSIONS
from app.services.zip_service import ZipService

SAFE_SEGMENT_RE = re.compile(r"^[a-zA-Z0-9._-]+$")
STREAM_CHUNK_SIZE = 65536  # 64 KB bounded-memory streaming chunk
SHA256_HEX_RE = re.compile(r"^[a-fA-F0-9]{64}$")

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
        max_retries: Optional[int] = None,
        retry_base_delay: Optional[float] = None,
        retry_max_delay: Optional[float] = None,
        request_timeout: Optional[float] = None,
        connect_timeout: Optional[float] = None,
    ) -> None:
        self.endpoint_url = (endpoint_url if endpoint_url is not None else settings.B2_ENDPOINT_URL).strip().rstrip("/")
        self.region = (region if region is not None else settings.B2_REGION).strip() or "us-west-004"
        self.bucket_name = (bucket_name if bucket_name is not None else settings.B2_BUCKET_NAME).strip()
        self.key_id = (key_id if key_id is not None else settings.B2_KEY_ID).strip()
        self.application_key = (application_key if application_key is not None else settings.B2_APPLICATION_KEY).strip()
        self.key_prefix = (key_prefix if key_prefix is not None else settings.B2_KEY_PREFIX).strip().strip("/")
        self.max_retries = max(0, max_retries if max_retries is not None else settings.B2_MAX_RETRIES)
        self.retry_base_delay = max(
            0.0,
            retry_base_delay if retry_base_delay is not None else settings.B2_RETRY_BASE_DELAY_SECONDS,
        )
        self.retry_max_delay = max(
            self.retry_base_delay,
            retry_max_delay if retry_max_delay is not None else settings.B2_RETRY_MAX_DELAY_SECONDS,
        )
        self.request_timeout = max(
            1.0,
            request_timeout if request_timeout is not None else settings.B2_REQUEST_TIMEOUT_SECONDS,
        )
        self.connect_timeout = max(
            1.0,
            connect_timeout if connect_timeout is not None else settings.B2_CONNECT_TIMEOUT_SECONDS,
        )
        self._timeout = httpx.Timeout(self.request_timeout, connect=self.connect_timeout)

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
    def _hash_file_streaming(cls, file_path: Path, chunk_size: int = STREAM_CHUNK_SIZE) -> Tuple[str, int]:
        """Computes SHA-256 hex digest and byte length of a file using bounded-memory streaming."""
        digest = hashlib.sha256()
        total_bytes = 0
        with open(file_path, "rb") as f:
            while True:
                chunk = f.read(chunk_size)
                if not chunk:
                    break
                digest.update(chunk)
                total_bytes += len(chunk)
        return digest.hexdigest(), total_bytes

    @classmethod
    def package_filtered_snapshot_to_file(
        cls,
        source_dir: Path,
        dest_zip_path: Optional[Path] = None,
        *,
        max_file_size_bytes: Optional[int] = None,
        max_snapshot_bytes: Optional[int] = None,
    ) -> Tuple[Path, Dict[str, Any]]:
        """
        Packages source files from source_dir into a deterministic ZIP archive on disk
        using bounded-memory streaming, applying directory, secret, binary, and size-limit
        exclusions and computing SHA-256 checksums for the archive and every included file.
        """
        if not source_dir.exists():
            raise BadRequestException("Snapshot source directory does not exist.")

        max_snap = max_snapshot_bytes if max_snapshot_bytes is not None else settings.B2_MAX_SNAPSHOT_SIZE_BYTES
        max_file = max_file_size_bytes if max_file_size_bytes is not None else settings.B2_MAX_FILE_SIZE_BYTES

        if dest_zip_path is None:
            tmp_file = tempfile.NamedTemporaryFile(prefix="repomind_snap_", suffix=".zip", delete=False)
            zip_path = Path(tmp_file.name)
            tmp_file.close()
        else:
            zip_path = dest_zip_path
            zip_path.parent.mkdir(parents=True, exist_ok=True)

        included_files: Dict[str, Dict[str, Any]] = {}
        excluded_summary: Dict[str, int] = {}
        total_source_bytes = 0
        excluded_count = 0

        candidates: List[Path] = []
        for root, dirs, files in os.walk(source_dir):
            dirs[:] = sorted(d for d in dirs if d not in SNAPSHOT_IGNORE_DIRS and not d.startswith(".git"))
            for fname in sorted(files):
                candidates.append(Path(root) / fname)

        try:
            with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                for file_path in candidates:
                    rel = file_path.relative_to(source_dir).as_posix()
                    try:
                        size_bytes = file_path.stat().st_size
                    except OSError:
                        excluded_count += 1
                        excluded_summary["unreadable"] = excluded_summary.get("unreadable", 0) + 1
                        continue

                    try:
                        with open(file_path, "rb") as src_f:
                            head_bytes = src_f.read(8192)
                    except OSError:
                        excluded_count += 1
                        excluded_summary["unreadable"] = excluded_summary.get("unreadable", 0) + 1
                        continue

                    reason = cls.should_exclude_from_snapshot(
                        rel,
                        size_bytes,
                        file_head=head_bytes,
                        max_file_size_bytes=max_file,
                    )
                    if reason:
                        excluded_count += 1
                        excluded_summary[reason] = excluded_summary.get(reason, 0) + 1
                        continue

                    if max_snap > 0 and (total_source_bytes + size_bytes) > max_snap:
                        excluded_count += 1
                        excluded_summary["snapshot_size_limit_exceeded"] = (
                            excluded_summary.get("snapshot_size_limit_exceeded", 0) + 1
                        )
                        continue

                    file_digest = hashlib.sha256()
                    actual_file_bytes = 0
                    try:
                        with open(file_path, "rb") as src_f, zf.open(rel, "w") as dst_f:
                            while True:
                                chunk = src_f.read(STREAM_CHUNK_SIZE)
                                if not chunk:
                                    break
                                file_digest.update(chunk)
                                dst_f.write(chunk)
                                actual_file_bytes += len(chunk)
                    except OSError:
                        excluded_count += 1
                        excluded_summary["unreadable"] = excluded_summary.get("unreadable", 0) + 1
                        continue

                    total_source_bytes += actual_file_bytes
                    included_files[rel] = {
                        "size_bytes": actual_file_bytes,
                        "sha256": file_digest.hexdigest(),
                    }

            archive_sha256, archive_size_bytes = cls._hash_file_streaming(zip_path)
            manifest = {
                "archive_sha256": archive_sha256,
                "archive_size_bytes": archive_size_bytes,
                "source_size_bytes": total_source_bytes,
                "included_file_count": len(included_files),
                "excluded_file_count": excluded_count,
                "excluded_reasons": excluded_summary,
                "files": included_files,
            }
            return zip_path, manifest
        except Exception:
            zip_path.unlink(missing_ok=True)
            raise

    @classmethod
    def package_filtered_snapshot(
        cls,
        source_dir: Path,
        *,
        max_file_size_bytes: Optional[int] = None,
        max_snapshot_bytes: Optional[int] = None,
    ) -> Tuple[bytes, Dict[str, Any]]:
        """
        Packages source files from source_dir into a deterministic ZIP archive in memory.
        Prefer `package_filtered_snapshot_to_file` for large repositories.
        """
        zip_path, manifest = cls.package_filtered_snapshot_to_file(
            source_dir,
            max_file_size_bytes=max_file_size_bytes,
            max_snapshot_bytes=max_snapshot_bytes,
        )
        try:
            return zip_path.read_bytes(), manifest
        finally:
            zip_path.unlink(missing_ok=True)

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

    def _sanitize_error(self, message: str) -> str:
        """Removes any credential values or signature tokens from error strings."""
        sanitized = message
        for secret in (self.key_id, self.application_key):
            if secret:
                sanitized = sanitized.replace(secret, "***")
        sanitized = re.sub(r"Signature=[a-fA-F0-9]+", "Signature=***", sanitized)
        sanitized = re.sub(r"Credential=[^,\s]+", "Credential=***", sanitized)
        return sanitized

    @staticmethod
    def _is_retryable_status(status_code: int) -> bool:
        """Returns True only for transient HTTP 429 and 5xx responses."""
        return status_code == 429 or 500 <= status_code < 600

    def _parse_retry_after(self, header_value: Optional[str]) -> Optional[float]:
        """Parses Retry-After header (seconds or HTTP-date), clamped to retry_max_delay."""
        if not header_value:
            return None
        raw = header_value.strip()
        if not raw:
            return None
        try:
            seconds = float(raw)
            if seconds >= 0:
                return min(seconds, self.retry_max_delay)
        except ValueError:
            pass
        try:
            dt = email.utils.parsedate_to_datetime(raw)
            if dt is not None:
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                delta = (dt - datetime.now(timezone.utc)).total_seconds()
                return max(0.0, min(delta, self.retry_max_delay))
        except Exception:
            pass
        return None

    def _compute_backoff_delay(self, attempt: int, retry_after: Optional[float] = None) -> float:
        """Computes exponential backoff with jitter, respecting Retry-After when present."""
        exp_delay = min(self.retry_max_delay, self.retry_base_delay * (2 ** attempt))
        jitter = random.uniform(0.0, exp_delay * 0.25) if exp_delay > 0 else 0.0
        if retry_after is not None:
            return min(self.retry_max_delay, max(retry_after, exp_delay))
        return min(self.retry_max_delay, exp_delay + jitter)

    @staticmethod
    def _extract_sha256_metadata(headers: Any) -> Optional[str]:
        """Extracts trustworthy SHA-256 metadata header (never treats ETag as SHA-256)."""
        for header_name in ("x-amz-meta-sha256", "x-bz-info-sha256"):
            val = headers.get(header_name)
            if isinstance(val, str):
                cleaned = val.strip().lower()
                if SHA256_HEX_RE.match(cleaned):
                    return cleaned
        return None

    @staticmethod
    async def _iter_file_chunks(
        file_path: Path, chunk_size: int = STREAM_CHUNK_SIZE
    ) -> AsyncIterator[bytes]:
        """Yields file bytes in bounded-size chunks for streaming uploads."""
        with open(file_path, "rb") as f:
            while True:
                chunk = f.read(chunk_size)
                if not chunk:
                    break
                yield chunk

    async def _execute_with_retry(
        self,
        operation_name: str,
        object_key: str,
        request_fn: Callable[[httpx.AsyncClient], Awaitable[httpx.Response]],
    ) -> Tuple[Optional[httpx.Response], Optional[str]]:
        """
        Executes an S3/B2 HTTP operation with retry on HTTP 429, 5xx, timeouts,
        and transient connection errors. Never retries permanent 4xx errors.
        """
        last_error: Optional[str] = None
        total_attempts = 1 + self.max_retries

        for attempt in range(total_attempts):
            try:
                async with httpx.AsyncClient(timeout=self._timeout) as client:
                    res = await request_fn(client)

                if self._is_retryable_status(res.status_code):
                    retry_after = self._parse_retry_after(res.headers.get("retry-after"))
                    last_error = self._sanitize_error(
                        f"Object storage {operation_name} {object_key} returned transient HTTP {res.status_code}"
                    )
                    if attempt < self.max_retries:
                        delay = self._compute_backoff_delay(attempt, retry_after=retry_after)
                        logger.warning(
                            "%s (attempt %d/%d, retrying in %.2fs)",
                            last_error,
                            attempt + 1,
                            total_attempts,
                            delay,
                        )
                        await asyncio.sleep(delay)
                        continue
                    logger.warning("%s (exhausted %d attempts)", last_error, total_attempts)
                    return res, last_error

                if res.status_code in (401, 403):
                    err = self._sanitize_error(
                        f"Object storage {operation_name} {object_key} authentication/permission failed (HTTP {res.status_code})"
                    )
                    logger.error(err)
                    return res, err

                if 400 <= res.status_code < 500 and res.status_code != 404:
                    err = self._sanitize_error(
                        f"Object storage {operation_name} {object_key} rejected with HTTP {res.status_code}"
                    )
                    logger.warning(err)
                    return res, err

                return res, None

            except (httpx.TimeoutException, httpx.ConnectError, httpx.TransportError, OSError) as exc:
                last_error = self._sanitize_error(
                    f"Object storage {operation_name} {object_key} failed ({type(exc).__name__}: {exc})"
                )
                if attempt < self.max_retries:
                    delay = self._compute_backoff_delay(attempt)
                    logger.warning(
                        "%s (attempt %d/%d, retrying in %.2fs)",
                        last_error,
                        attempt + 1,
                        total_attempts,
                        delay,
                    )
                    await asyncio.sleep(delay)
                    continue
                logger.warning("%s (exhausted %d attempts)", last_error, total_attempts)
                return None, last_error
            except Exception as exc:
                last_error = self._sanitize_error(
                    f"Object storage {operation_name} {object_key} failed ({type(exc).__name__}: {exc})"
                )
                logger.warning(last_error)
                return None, last_error

        return None, last_error

    async def upload_bytes(
        self,
        object_key: str,
        data: bytes,
        content_type: str = "application/octet-stream",
    ) -> bool:
        """Uploads raw bytes to the configured S3/B2 bucket with retry and SHA-256 metadata."""
        if not self.is_configured:
            return False
        safe_key = self.validate_object_key(object_key)
        payload_hash = hashlib.sha256(data).hexdigest()

        async def _send(client: httpx.AsyncClient) -> httpx.Response:
            url, headers = self._sign_headers(
                method="PUT",
                object_key=safe_key,
                payload_hash=payload_hash,
                extra_headers={
                    "content-type": content_type,
                    "x-amz-meta-sha256": payload_hash,
                },
            )
            return await client.put(url, content=data, headers=headers)

        res, _ = await self._execute_with_retry("PUT", safe_key, _send)
        return res is not None and res.status_code in (200, 201)

    async def upload_file(
        self,
        object_key: str,
        file_path: Path,
        content_type: str = "application/octet-stream",
        *,
        sha256_hex: Optional[str] = None,
        file_size: Optional[int] = None,
    ) -> Tuple[bool, Optional[str]]:
        """
        Uploads a local file to S3/B2 using bounded-memory streaming where supported,
        attaching x-amz-meta-sha256 metadata and retrying transient failures.
        """
        if not self.is_configured:
            return False, "Object storage is not configured"
        if not file_path.is_file():
            return False, "Source file for upload does not exist"
        if "upload_bytes" in self.__dict__ or type(self).upload_bytes is not ObjectStorageService.upload_bytes:
            ok = await self.upload_bytes(object_key, file_path.read_bytes(), content_type=content_type)
            return (True, None) if ok else (False, "Object upload failed")

        safe_key = self.validate_object_key(object_key)
        if sha256_hex is None or file_size is None:
            computed_sha, computed_size = self._hash_file_streaming(file_path)
            sha256_hex = sha256_hex or computed_sha
            file_size = file_size if file_size is not None else computed_size

        async def _send(client: httpx.AsyncClient) -> httpx.Response:
            url, headers = self._sign_headers(
                method="PUT",
                object_key=safe_key,
                payload_hash=sha256_hex,
                extra_headers={
                    "content-type": content_type,
                    "content-length": str(file_size),
                    "x-amz-meta-sha256": sha256_hex,
                },
            )
            if hasattr(client, "stream"):
                return await client.put(url, content=self._iter_file_chunks(file_path), headers=headers)
            return await client.put(url, content=file_path.read_bytes(), headers=headers)

        res, err = await self._execute_with_retry("PUT", safe_key, _send)
        if res is not None and res.status_code in (200, 201):
            return True, None
        return False, err or (f"Object storage PUT {safe_key} returned HTTP {res.status_code}" if res else "Object upload failed")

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

        async def _send(client: httpx.AsyncClient) -> httpx.Response:
            url, headers = self._sign_headers(
                method="GET",
                object_key=safe_key,
                payload_hash=payload_hash,
            )
            return await client.get(url, headers=headers)

        res, _ = await self._execute_with_retry("GET", safe_key, _send)
        if res is not None and res.status_code == 200:
            content = res.content
            if expected_sha256:
                actual = hashlib.sha256(content).hexdigest()
                if actual != expected_sha256.lower():
                    logger.error(
                        "Checksum mismatch downloading %s: expected %s, got %s",
                        safe_key,
                        expected_sha256,
                        actual,
                    )
                    return None
            return content
        return None

    async def download_to_file(
        self,
        object_key: str,
        dest_path: Path,
        expected_sha256: Optional[str] = None,
    ) -> Tuple[bool, Optional[str]]:
        """
        Streams an object from S3/B2 to dest_path in bounded memory, verifying SHA-256
        if provided and cleaning up partial files on any failure.
        """
        if not self.is_configured:
            return False, "Object storage is not configured"
        if "download_bytes" in self.__dict__ or type(self).download_bytes is not ObjectStorageService.download_bytes:
            data = (
                await self.download_bytes(object_key, expected_sha256=expected_sha256)
                if expected_sha256
                else await self.download_bytes(object_key)
            )
            if data is None:
                return False, "Object download or checksum verification failed"
            dest_path.parent.mkdir(parents=True, exist_ok=True)
            dest_path.write_bytes(data)
            return True, None

        safe_key = self.validate_object_key(object_key)
        payload_hash = hashlib.sha256(b"").hexdigest()
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        part_path = dest_path.with_name(f".{dest_path.name}.part")
        last_error: Optional[str] = None
        total_attempts = 1 + self.max_retries

        for attempt in range(total_attempts):
            part_path.unlink(missing_ok=True)
            try:
                async with httpx.AsyncClient(timeout=self._timeout) as client:
                    url, headers = self._sign_headers(
                        method="GET",
                        object_key=safe_key,
                        payload_hash=payload_hash,
                    )
                    if hasattr(client, "stream"):
                        async with client.stream("GET", url, headers=headers) as res:
                            if self._is_retryable_status(res.status_code):
                                retry_after = self._parse_retry_after(res.headers.get("retry-after"))
                                last_error = self._sanitize_error(
                                    f"Object storage GET {safe_key} returned transient HTTP {res.status_code}"
                                )
                                if attempt < self.max_retries:
                                    delay = self._compute_backoff_delay(attempt, retry_after=retry_after)
                                    await asyncio.sleep(delay)
                                    continue
                                return False, last_error
                            if res.status_code == 404:
                                return False, f"Object not found: {safe_key}"
                            if res.status_code in (401, 403):
                                return False, self._sanitize_error(
                                    f"Object storage authentication/permission failed (HTTP {res.status_code})"
                                )
                            if res.status_code != 200:
                                return False, self._sanitize_error(
                                    f"Object storage GET {safe_key} returned HTTP {res.status_code}"
                                )

                            digest = hashlib.sha256()
                            with open(part_path, "wb") as out_f:
                                async for chunk in res.aiter_bytes(STREAM_CHUNK_SIZE):
                                    if chunk:
                                        digest.update(chunk)
                                        out_f.write(chunk)
                            actual_sha = digest.hexdigest()
                    else:
                        res = await client.get(url, headers=headers)
                        if self._is_retryable_status(res.status_code):
                            retry_after = self._parse_retry_after(res.headers.get("retry-after"))
                            last_error = self._sanitize_error(
                                f"Object storage GET {safe_key} returned transient HTTP {res.status_code}"
                            )
                            if attempt < self.max_retries:
                                delay = self._compute_backoff_delay(attempt, retry_after=retry_after)
                                await asyncio.sleep(delay)
                                continue
                            return False, last_error
                        if res.status_code == 404:
                            return False, f"Object not found: {safe_key}"
                        if res.status_code in (401, 403):
                            return False, self._sanitize_error(
                                f"Object storage authentication/permission failed (HTTP {res.status_code})"
                            )
                        if res.status_code != 200:
                            return False, self._sanitize_error(
                                f"Object storage GET {safe_key} returned HTTP {res.status_code}"
                            )
                        content = res.content
                        actual_sha = hashlib.sha256(content).hexdigest()
                        part_path.write_bytes(content)

                if expected_sha256 and actual_sha != expected_sha256.lower():
                    part_path.unlink(missing_ok=True)
                    logger.error(
                        "Checksum mismatch downloading %s: expected %s, got %s",
                        safe_key,
                        expected_sha256,
                        actual_sha,
                    )
                    return False, f"Checksum mismatch for {safe_key}"

                os.replace(part_path, dest_path)
                return True, None

            except (httpx.TimeoutException, httpx.ConnectError, httpx.TransportError, OSError) as exc:
                part_path.unlink(missing_ok=True)
                last_error = self._sanitize_error(
                    f"Object storage GET {safe_key} failed ({type(exc).__name__}: {exc})"
                )
                if attempt < self.max_retries:
                    delay = self._compute_backoff_delay(attempt)
                    await asyncio.sleep(delay)
                    continue
                return False, last_error
            except Exception as exc:
                part_path.unlink(missing_ok=True)
                return False, self._sanitize_error(
                    f"Object storage GET {safe_key} failed ({type(exc).__name__}: {exc})"
                )

        part_path.unlink(missing_ok=True)
        return False, last_error

    async def head_object(self, object_key: str) -> Optional[Dict[str, Any]]:
        """Retrieves metadata for an object in B2/S3 via HEAD, or None if missing."""
        if not self.is_configured:
            return None
        safe_key = self.validate_object_key(object_key)
        payload_hash = hashlib.sha256(b"").hexdigest()

        async def _send(client: httpx.AsyncClient) -> httpx.Response:
            url, headers = self._sign_headers(
                method="HEAD",
                object_key=safe_key,
                payload_hash=payload_hash,
            )
            return await client.head(url, headers=headers)

        res, _ = await self._execute_with_retry("HEAD", safe_key, _send)
        if res is not None and res.status_code == 200:
            cl_raw = res.headers.get("content-length")
            return {
                "key": safe_key,
                "content_length": int(cl_raw) if cl_raw and cl_raw.isdigit() else 0,
                "etag": (res.headers.get("etag") or "").strip('"'),
                "sha256": self._extract_sha256_metadata(res.headers),
                "content_type": res.headers.get("content-type"),
                "last_modified": res.headers.get("last-modified"),
            }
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

        async def _send(client: httpx.AsyncClient) -> httpx.Response:
            url, headers = self._sign_headers(
                method="DELETE",
                object_key=safe_key,
                payload_hash=payload_hash,
            )
            return await client.delete(url, headers=headers)

        res, _ = await self._execute_with_retry("DELETE", safe_key, _send)
        return res is not None and res.status_code in (200, 204, 404)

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

        async def _send(client: httpx.AsyncClient) -> httpx.Response:
            url, headers = self._sign_headers(
                method="GET",
                object_key="",
                payload_hash=payload_hash,
                query_params=query_params,
            )
            return await client.get(url, headers=headers)

        res, _ = await self._execute_with_retry("LIST", safe_prefix, _send)
        if res is None or res.status_code != 200:
            return []
        try:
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
            logger.warning("Object storage LIST %s XML parse failed: %s", safe_prefix, exc)
            return []

    async def check_health(self) -> Dict[str, Any]:
        """
        Performs a safe, non-destructive B2/S3 connectivity check (ListObjectsV2 max-keys=1).
        Never creates or deletes objects and never exposes credentials.
        """
        if not self.is_configured:
            return {
                "configured": False,
                "reachable": False,
                "status": "unconfigured",
                "error": None,
            }

        payload_hash = hashlib.sha256(b"").hexdigest()
        query_params = {
            "list-type": "2",
            "max-keys": "1",
            "prefix": self.key_prefix or "",
        }

        async def _send(client: httpx.AsyncClient) -> httpx.Response:
            url, headers = self._sign_headers(
                method="GET",
                object_key="",
                payload_hash=payload_hash,
                query_params=query_params,
            )
            return await client.get(url, headers=headers)

        try:
            res, err = await self._execute_with_retry("HEALTH_CHECK", self.key_prefix or "bucket", _send)
            if res is not None and res.status_code == 200:
                return {
                    "configured": True,
                    "reachable": True,
                    "status": "healthy",
                    "error": None,
                }
            status_code = res.status_code if res is not None else "unreachable"
            from app.core.logging import redact_sensitive_text

            sanitized = redact_sensitive_text(err) if err else f"HTTP {status_code}"
            return {
                "configured": True,
                "reachable": False,
                "status": "degraded",
                "error": sanitized[:200],
            }
        except Exception as exc:
            from app.core.logging import redact_sensitive_text

            return {
                "configured": True,
                "reachable": False,
                "status": "degraded",
                "error": redact_sensitive_text(str(exc))[:200] or "Storage connectivity check failed",
            }

    async def upload_verified_snapshot(
        self,
        user_id: str,
        repository_id: str,
        source_dir: Path,
        snapshot_id: str = "baseline",
    ) -> Dict[str, Any]:
        """
        Packages filtered snapshot to disk, uploads via streaming to B2/S3, and verifies
        uploaded size/SHA-256 metadata via HEAD. Cleans up temporary archive files safely.
        """
        object_key = self.build_snapshot_key(user_id, repository_id, snapshot_id)
        if not self.is_configured or not source_dir.exists():
            return {"verified": False, "object_key": object_key, "error": "Storage not configured or source missing"}

        zip_path, manifest = self.package_filtered_snapshot_to_file(source_dir)
        expected_size = manifest["archive_size_bytes"]
        expected_sha = manifest["archive_sha256"]

        try:
            # Idempotent check: prefer HEAD metadata (size + SHA-256) to avoid full-archive download
            existing_meta = await self.head_object(object_key)
            if existing_meta and existing_meta.get("content_length") == expected_size:
                remote_sha = existing_meta.get("sha256")
                if remote_sha:
                    if remote_sha.lower() == expected_sha.lower():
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
                else:
                    # Legacy objects without x-amz-meta-sha256: stream-verify to a temp file
                    tmp_verify = zip_path.with_name(f".verify_{zip_path.name}")
                    try:
                        verified_ok, _ = await self.download_to_file(
                            object_key, tmp_verify, expected_sha256=expected_sha
                        )
                        if verified_ok:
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
                    finally:
                        tmp_verify.unlink(missing_ok=True)

            ok, upload_err = await self.upload_file(
                object_key,
                zip_path,
                content_type="application/zip",
                sha256_hex=expected_sha,
                file_size=expected_size,
            )
            if not ok:
                return {
                    "verified": False,
                    "object_key": object_key,
                    "error": upload_err or "Object upload failed",
                    "manifest": manifest,
                }

            # Verify uploaded object exists and matches expected size/checksum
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
            if head_meta.get("sha256") and head_meta["sha256"].lower() != expected_sha.lower():
                await self.delete_object(object_key)
                return {
                    "verified": False,
                    "object_key": object_key,
                    "error": "Uploaded SHA-256 verification mismatch",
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
        finally:
            zip_path.unlink(missing_ok=True)

    async def upload_directory_snapshot(
        self,
        user_id: str,
        repository_id: str,
        source_dir: Path,
        snapshot_id: str = "baseline",
    ) -> bool:
        """Packages a local snapshot directory as a filtered ZIP archive and streams it to object storage."""
        if not self.is_configured or not source_dir.exists():
            return False

        zip_path, manifest = self.package_filtered_snapshot_to_file(source_dir)
        object_key = self.build_snapshot_key(user_id, repository_id, snapshot_id)
        try:
            ok, _ = await self.upload_file(
                object_key,
                zip_path,
                content_type="application/zip",
                sha256_hex=manifest["archive_sha256"],
                file_size=manifest["archive_size_bytes"],
            )
            if ok:
                logger.info("Uploaded snapshot %s for repo %s to object storage", snapshot_id, repository_id)
            return ok
        finally:
            zip_path.unlink(missing_ok=True)

    async def download_directory_snapshot(
        self,
        user_id: str,
        repository_id: str,
        target_dir: Path,
        snapshot_id: str = "baseline",
        expected_sha256: Optional[str] = None,
    ) -> bool:
        """Streams, optionally checksum-verifies, and safely extracts a snapshot archive into target_dir."""
        if not self.is_configured:
            return False

        object_key = self.build_snapshot_key(user_id, repository_id, snapshot_id)
        target_dir.mkdir(parents=True, exist_ok=True)
        temp_zip = target_dir.parent / f".tmp_{repository_id}_{snapshot_id}.zip"
        try:
            ok, err = await self.download_to_file(
                object_key,
                temp_zip,
                expected_sha256=expected_sha256,
            )
            if not ok:
                if err:
                    logger.warning("Failed to download snapshot %s for repo %s: %s", snapshot_id, repository_id, err)
                return False

            ZipService.validate_and_extract(temp_zip, target_dir, strip_root_folder=False)
            logger.info("Hydrated snapshot %s for repo %s from object storage", snapshot_id, repository_id)
            return True
        except Exception as exc:
            logger.warning("Failed to extract hydrated snapshot %s for repo %s: %s", snapshot_id, repository_id, exc)
            return False
        finally:
            temp_zip.unlink(missing_ok=True)
