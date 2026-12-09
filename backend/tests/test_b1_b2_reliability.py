import hashlib
from pathlib import Path
from typing import Any, Dict, List

import httpx
import pytest

import app.services.storage_service as storage_module
from app.services.storage_service import ObjectStorageService


def _make_b2(**kwargs) -> ObjectStorageService:
    defaults: Dict[str, Any] = dict(
        endpoint_url="https://s3.us-west-004.backblazeb2.com",
        region="us-west-004",
        bucket_name="repomind-test",
        key_id="TEST_KEY_ID_SECRET",
        application_key="TEST_APP_KEY_SECRET",
        key_prefix="repomind",
        max_retries=3,
        retry_base_delay=1.0,
        retry_max_delay=10.0,
        request_timeout=15.0,
        connect_timeout=5.0,
    )
    defaults.update(kwargs)
    return ObjectStorageService(**defaults)


@pytest.mark.asyncio
async def test_b2_retry_429_respects_retry_after_and_succeeds(monkeypatch):
    """Retries HTTP 429, respects Retry-After header, and succeeds on subsequent attempt."""
    b2 = _make_b2(max_retries=2, retry_base_delay=0.5, retry_max_delay=8.0)
    sleeps: List[float] = []
    attempts = {"count": 0}

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    monkeypatch.setattr(storage_module.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(storage_module.random, "uniform", lambda a, b: 0.0)

    class MockClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def put(self, url, content=b"", headers=None):
            attempts["count"] += 1
            if attempts["count"] == 1:
                return httpx.Response(
                    429,
                    headers={"retry-after": "3"},
                    request=httpx.Request("PUT", url),
                )
            return httpx.Response(200, request=httpx.Request("PUT", url))

    monkeypatch.setattr(httpx, "AsyncClient", MockClient)

    ok = await b2.upload_bytes("repomind/snapshots/u1/r1/snap.zip", b"hello")
    assert ok is True
    assert attempts["count"] == 2
    assert sleeps == [3.0]


@pytest.mark.asyncio
async def test_b2_retry_5xx_exponential_backoff_and_max_attempts(monkeypatch):
    """Retries HTTP 5xx with exponential backoff up to max_retries, then stops cleanly."""
    b2 = _make_b2(max_retries=3, retry_base_delay=0.5, retry_max_delay=3.0)
    sleeps: List[float] = []
    attempts = {"count": 0}

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    monkeypatch.setattr(storage_module.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(storage_module.random, "uniform", lambda a, b: 0.0)

    class MockClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def head(self, url, headers=None):
            attempts["count"] += 1
            return httpx.Response(503, request=httpx.Request("HEAD", url))

    monkeypatch.setattr(httpx, "AsyncClient", MockClient)

    meta = await b2.head_object("repomind/snapshots/u1/r1/snap.zip")
    assert meta is None
    assert attempts["count"] == 4  # 1 initial + 3 retries
    assert sleeps == [0.5, 1.0, 2.0]


@pytest.mark.asyncio
@pytest.mark.parametrize("status_code", [400, 401, 403, 404])
async def test_b2_permanent_4xx_never_retried(monkeypatch, status_code: int):
    """Permanent 4xx responses (400, 401, 403, 404) are never retried."""
    b2 = _make_b2(max_retries=3)
    sleeps: List[float] = []
    attempts = {"count": 0}

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    monkeypatch.setattr(storage_module.asyncio, "sleep", fake_sleep)

    class MockClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def put(self, url, content=b"", headers=None):
            attempts["count"] += 1
            return httpx.Response(status_code, request=httpx.Request("PUT", url))

    monkeypatch.setattr(httpx, "AsyncClient", MockClient)

    ok = await b2.upload_bytes("repomind/snapshots/u1/r1/snap.zip", b"data")
    assert ok is False
    assert attempts["count"] == 1
    assert sleeps == []


@pytest.mark.asyncio
async def test_b2_retries_timeout_and_connect_errors_and_sanitizes_secrets(monkeypatch, tmp_path):
    """Retries TimeoutException and ConnectError, and sanitizes credentials from error messages."""
    b2 = _make_b2(max_retries=2, retry_base_delay=0.25, retry_max_delay=2.0)
    sleeps: List[float] = []
    attempts = {"count": 0}

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    monkeypatch.setattr(storage_module.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(storage_module.random, "uniform", lambda a, b: 0.0)

    class MockClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def put(self, url, content=b"", headers=None):
            attempts["count"] += 1
            if attempts["count"] == 1:
                raise httpx.ConnectTimeout("timed out with TEST_KEY_ID_SECRET and TEST_APP_KEY_SECRET")
            raise httpx.ConnectError("connection reset")

    monkeypatch.setattr(httpx, "AsyncClient", MockClient)

    f = tmp_path / "payload.zip"
    f.write_bytes(b"zipdata")
    ok, err = await b2.upload_file("repomind/snapshots/u1/r1/snap.zip", f)
    assert ok is False
    assert attempts["count"] == 3
    assert sleeps == [0.25, 0.5]
    assert err is not None
    assert "TEST_KEY_ID_SECRET" not in err
    assert "TEST_APP_KEY_SECRET" not in err


@pytest.mark.asyncio
async def test_large_zip_streaming_packaging_and_upload_without_bytesio(monkeypatch, tmp_path):
    """Packages multi-file snapshot directly to disk and streams upload chunks without full-file buffering."""
    b2 = _make_b2(max_retries=0)
    src = tmp_path / "large_repo"
    src.mkdir()
    for i in range(5):
        (src / f"module_{i}.py").write_text(f"def fn_{i}():\n    return {i} * 1000\n" * 200, encoding="utf-8")

    # Package to disk file and verify manifest + cleanup
    zip_path, manifest = b2.package_filtered_snapshot_to_file(src)
    try:
        assert zip_path.is_file()
        assert manifest["included_file_count"] == 5
        expected_sha = hashlib.sha256(zip_path.read_bytes()).hexdigest()
        assert manifest["archive_sha256"] == expected_sha
        assert manifest["archive_size_bytes"] == zip_path.stat().st_size
    finally:
        zip_path.unlink(missing_ok=True)

    # Verify streaming path when client supports `stream`
    streamed_chunks: List[bytes] = []

    class StreamingClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def stream(self, *args, **kwargs):
            pass

        async def put(self, url, content=None, headers=None):
            # Must receive an async iterator, not raw bytes
            assert not isinstance(content, (bytes, bytearray))
            async for chunk in content:
                streamed_chunks.append(chunk)
            assert headers.get("x-amz-meta-sha256") is not None
            return httpx.Response(200, request=httpx.Request("PUT", url))

    monkeypatch.setattr(httpx, "AsyncClient", StreamingClient)

    zip_path2, manifest2 = b2.package_filtered_snapshot_to_file(src)
    try:
        ok, err = await b2.upload_file(
            "repomind/snapshots/u1/r1/large.zip",
            zip_path2,
            sha256_hex=manifest2["archive_sha256"],
            file_size=manifest2["archive_size_bytes"],
        )
        assert ok is True
        assert err is None
        assert b"".join(streamed_chunks) == zip_path2.read_bytes()
    finally:
        zip_path2.unlink(missing_ok=True)


@pytest.mark.asyncio
async def test_idempotency_uses_head_metadata_without_downloading_archive(monkeypatch, tmp_path):
    """When HEAD returns matching size and x-amz-meta-sha256, reuse skips GET download completely."""
    b2 = _make_b2(max_retries=0)
    src = tmp_path / "repo"
    src.mkdir()
    (src / "app.py").write_text("print('idempotent')\n", encoding="utf-8")

    # Precompute expected size & sha256
    zip_path, manifest = b2.package_filtered_snapshot_to_file(src)
    expected_size = manifest["archive_size_bytes"]
    expected_sha = manifest["archive_sha256"]
    zip_path.unlink(missing_ok=True)

    calls = {"head": 0, "get": 0, "put": 0}

    class MockClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def head(self, url, headers=None):
            calls["head"] += 1
            return httpx.Response(
                200,
                headers={
                    "content-length": str(expected_size),
                    "etag": '"not-a-sha256-etag"',
                    "x-amz-meta-sha256": expected_sha,
                },
                request=httpx.Request("HEAD", url),
            )

        async def get(self, url, headers=None):
            calls["get"] += 1
            raise AssertionError("GET should not be called when HEAD sha256 metadata matches")

        async def put(self, url, content=b"", headers=None):
            calls["put"] += 1
            raise AssertionError("PUT should not be called when reusing existing object")

    monkeypatch.setattr(httpx, "AsyncClient", MockClient)

    res = await b2.upload_verified_snapshot("u1", "r1", src, "baseline")
    assert res["verified"] is True
    assert res["reused_existing"] is True
    assert calls == {"head": 1, "get": 0, "put": 0}


@pytest.mark.asyncio
async def test_sha256_mismatch_etag_ignored_and_missing_post_upload_head_fails(monkeypatch, tmp_path):
    """
    Verifies:
    1) Post-upload HEAD SHA-256 mismatch deletes object and fails verification.
    2) Missing post-upload HEAD returns verified=False.
    3) ETag is never treated as SHA-256.
    4) Temp ZIPs are cleaned up on failure.
    """
    b2 = _make_b2(max_retries=0)
    src = tmp_path / "repo"
    src.mkdir()
    (src / "app.py").write_text("x = 1\n", encoding="utf-8")

    # Track created temp files by wrapping package_filtered_snapshot_to_file
    created_tmps: List[Path] = []
    orig_pkg = b2.package_filtered_snapshot_to_file

    def tracked_pkg(*args, **kwargs):
        zp, mf = orig_pkg(*args, **kwargs)
        created_tmps.append(zp)
        return zp, mf

    monkeypatch.setattr(b2, "package_filtered_snapshot_to_file", tracked_pkg)

    store: Dict[str, bytes] = {}
    mode = {"head": "wrong_sha"}

    class MockClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def put(self, url, content=b"", headers=None):
            key = url.split(f"/{b2.bucket_name}/", 1)[1]
            store[key] = content
            return httpx.Response(200, request=httpx.Request("PUT", url))

        async def head(self, url, headers=None):
            key = url.split(f"/{b2.bucket_name}/", 1)[1]
            if key not in store or mode["head"] == "missing":
                return httpx.Response(404, request=httpx.Request("HEAD", url))
            return httpx.Response(
                200,
                headers={
                    "content-length": str(len(store[key])),
                    "etag": '"abc"',
                    "x-amz-meta-sha256": "0" * 64,
                },
                request=httpx.Request("HEAD", url),
            )

        async def delete(self, url, headers=None):
            key = url.split(f"/{b2.bucket_name}/", 1)[1]
            store.pop(key, None)
            return httpx.Response(204, request=httpx.Request("DELETE", url))

    monkeypatch.setattr(httpx, "AsyncClient", MockClient)

    # Case 1: Post-upload HEAD SHA-256 mismatch -> fails and cleans up bucket object + temp file
    res_mismatch = await b2.upload_verified_snapshot("u1", "r1", src, "s1")
    assert res_mismatch["verified"] is False
    assert "sha-256" in res_mismatch["error"].lower()
    assert store == {}
    assert all(not p.exists() for p in created_tmps)

    # Case 2: Post-upload HEAD missing (404) -> fails verification
    mode["head"] = "missing"
    res_missing = await b2.upload_verified_snapshot("u1", "r1", src, "s2")
    assert res_missing["verified"] is False
    assert "post-upload head verification failed" in res_missing["error"].lower()
    assert all(not p.exists() for p in created_tmps)


@pytest.mark.asyncio
async def test_download_to_file_interruption_cleans_part_file_and_detects_checksum_mismatch(monkeypatch, tmp_path):
    """Streaming download cleans up partial .part files on interruption and checksum mismatch."""
    b2 = _make_b2(max_retries=0)
    dest = tmp_path / "out" / "snap.zip"

    class MockClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def get(self, url, headers=None):
            return httpx.Response(200, content=b"corrupted-bytes", request=httpx.Request("GET", url))

    monkeypatch.setattr(httpx, "AsyncClient", MockClient)

    ok, err = await b2.download_to_file(
        "repomind/snapshots/u1/r1/snap.zip",
        dest,
        expected_sha256="f" * 64,
    )
    assert ok is False
    assert "checksum mismatch" in (err or "").lower()
    assert not dest.exists()
    assert not dest.with_name(f".{dest.name}.part").exists()
