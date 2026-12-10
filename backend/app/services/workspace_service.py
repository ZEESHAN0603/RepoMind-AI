import json
import os
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.exceptions import BadRequestException
from app.core.logging import logger
from app.models.repository import Repository
from app.models.repository_snapshot import RepositorySnapshot
from app.services.storage_service import ObjectStorageService


class WorkspaceService:
    """Manages secure on-disk workspaces for ingested repositories."""

    def __init__(
        self,
        base_storage_dir: Optional[str] = None,
        object_storage: Optional[ObjectStorageService] = None,
    ) -> None:
        self.base_dir = Path(base_storage_dir or settings.STORAGE_DIR).resolve()
        self.workspaces_root = self.base_dir / "workspaces"
        self.temp_root = self.base_dir / "tmp"
        self.object_storage = object_storage or ObjectStorageService()
        self._ensure_directories()

    def _ensure_directories(self) -> None:
        self.workspaces_root.mkdir(parents=True, exist_ok=True)
        self.temp_root.mkdir(parents=True, exist_ok=True)

    def get_repository_workspace_path(self, user_id: str, repository_id: str) -> Path:
        """Computes and validates the isolated filesystem path for a user repository."""
        # Prevent any directory traversal in user_id or repository_id
        safe_user = Path(user_id).name
        safe_repo = Path(repository_id).name
        ws_path = (self.workspaces_root / safe_user / safe_repo).resolve()

        # Enforce that ws_path must be strictly inside workspaces_root
        try:
            ws_path.relative_to(self.workspaces_root)
        except ValueError:
            raise BadRequestException("Invalid repository workspace path")

        if not ws_path.exists():
            # Check sibling storage root (e.g. repo root ./storage vs backend/storage)
            alt_roots = [
                (Path.cwd() / "backend" / "storage" / "workspaces").resolve(),
                (Path.cwd().parent / "storage" / "workspaces").resolve(),
            ]
            for alt_root in alt_roots:
                if alt_root == self.workspaces_root:
                    continue
                alt_path = (alt_root / safe_user / safe_repo).resolve()
                try:
                    alt_path.relative_to(alt_root)
                except ValueError:
                    continue
                if alt_path.exists():
                    return alt_path

        return ws_path

    def prepare_repository_workspace(self, user_id: str, repository_id: str, clean: bool = True) -> Path:
        """Prepares an empty or existing main ingestion workspace without disturbing snapshot previews."""
        ws_path = self.get_repository_workspace_path(user_id, repository_id)
        if clean and ws_path.exists():
            for child in ws_path.iterdir():
                if child.name == "snapshots" and child.is_dir():
                    continue
                if child.is_dir():
                    shutil.rmtree(child, ignore_errors=True)
                else:
                    child.unlink(missing_ok=True)
        ws_path.mkdir(parents=True, exist_ok=True)
        return ws_path

    def delete_repository_workspace(self, user_id: str, repository_id: str) -> None:
        """Safely cleans up the repository workspace on disk."""
        try:
            ws_path = self.get_repository_workspace_path(user_id, repository_id)
            if ws_path.exists():
                shutil.rmtree(ws_path, ignore_errors=True)
                logger.info("Deleted workspace for repository: %s", repository_id)
        except Exception as e:
            logger.warning("Failed to delete workspace for repo %s: %s", repository_id, e)

    def create_temp_dir(self, prefix: str = "ingest_") -> Path:
        """Creates a secure temporary directory inside the storage temp area."""
        import uuid
        temp_dir = self.temp_root / f"{prefix}{uuid.uuid4().hex}"
        temp_dir.mkdir(parents=True, exist_ok=True)
        return temp_dir

    def cleanup_temp_dir(self, temp_dir: Path) -> None:
        """Cleans up a temporary directory."""
        if temp_dir.exists() and temp_dir != self.temp_root:
            shutil.rmtree(temp_dir, ignore_errors=True)

    def get_snapshot_path(self, user_id: str, repository_id: str, snapshot_id: str = "baseline") -> Path:
        """Returns isolated on-disk path for a repository version snapshot."""
        safe_user = Path(user_id).name
        safe_repo = Path(repository_id).name
        safe_snap = Path(snapshot_id.replace(":", "_").replace("/", "_")).name
        snapshots_root = (self.base_dir / "snapshots").resolve()
        snap_path = (snapshots_root / safe_user / safe_repo / safe_snap).resolve()

        if not snap_path.exists():
            alt_roots = [
                (Path.cwd() / "backend" / "storage" / "snapshots").resolve(),
                (Path.cwd().parent / "storage" / "snapshots").resolve(),
            ]
            for alt_root in alt_roots:
                if alt_root == snapshots_root:
                    continue
                alt_path = (alt_root / safe_user / safe_repo / safe_snap).resolve()
                try:
                    alt_path.relative_to(alt_root)
                except ValueError:
                    continue
                if alt_path.exists():
                    return alt_path

        return snap_path

    def get_snapshot_preview_workspace_path(
        self,
        user_id: str,
        repository_id: str,
        snapshot_id: str,
    ) -> Path:
        """
        Returns a strictly isolated on-disk preview workspace:
        workspaces/<user_id>/<repository_id>/snapshots/<snapshot_id>/
        """
        for label, val in (("user_id", user_id), ("repository_id", repository_id), ("snapshot_id", snapshot_id)):
            cleaned = (val or "").strip()
            if not cleaned or ".." in cleaned or "/" in cleaned or "\\" in cleaned or "\x00" in cleaned:
                raise BadRequestException(f"Invalid {label} for snapshot preview workspace")

        safe_user = Path(user_id.strip()).name
        safe_repo = Path(repository_id.strip()).name
        safe_snap = Path(snapshot_id.strip()).name
        preview_root = (self.workspaces_root / safe_user / safe_repo / "snapshots").resolve()
        preview_path = (preview_root / safe_snap).resolve()
        try:
            preview_path.relative_to(preview_root)
        except ValueError:
            raise BadRequestException("Invalid snapshot preview workspace path")
        return preview_path

    def delete_snapshot_preview_workspace(
        self,
        user_id: str,
        repository_id: str,
        snapshot_id: str,
    ) -> None:
        """Safely removes a snapshot-isolated preview workspace."""
        try:
            preview_path = self.get_snapshot_preview_workspace_path(user_id, repository_id, snapshot_id)
            if preview_path.exists():
                shutil.rmtree(preview_path, ignore_errors=True)
        except Exception as exc:
            logger.warning("Failed to delete preview workspace for snapshot %s: %s", snapshot_id, exc)

    async def ensure_snapshot_preview_hydrated(
        self,
        user_id: str,
        repository_id: str,
        snapshot: RepositorySnapshot,
    ) -> Path:
        """
        Hydrates a historical snapshot into its own isolated preview directory:
        workspaces/<user_id>/<repository_id>/snapshots/<snapshot.id>/
        Never touches or falls back to the main latest-ingestion workspace.
        """
        from app.services.zip_service import ZipService

        preview_dir = self.get_snapshot_preview_workspace_path(user_id, repository_id, snapshot.id)
        if preview_dir.exists() and any(preview_dir.iterdir()):
            return preview_dir

        staging_dir = self.create_temp_dir(f"preview_{snapshot.id[:8]}_")
        try:
            local_snap_candidates = [
                snapshot.commit_sha,
                snapshot.snapshot_tag,
                "baseline",
            ]
            local_source: Optional[Path] = None
            for cand in local_snap_candidates:
                if not cand:
                    continue
                try:
                    cand_path = self.get_snapshot_path(user_id, repository_id, cand)
                    if cand_path.exists() and any(cand_path.iterdir()):
                        local_source = cand_path
                        break
                except BadRequestException:
                    continue

            if local_source is not None:
                shutil.copytree(local_source, staging_dir, dirs_exist_ok=True)
            elif self.object_storage.is_configured and snapshot.object_key:
                self.object_storage.validate_object_key(
                    snapshot.object_key,
                    expected_user_id=user_id,
                    expected_repository_id=repository_id,
                )
                temp_zip = staging_dir.parent / f".preview_{snapshot.id}.zip"
                try:
                    ok, err = await self.object_storage.download_to_file(
                        snapshot.object_key,
                        temp_zip,
                        expected_sha256=snapshot.checksum_sha256,
                    )
                    if not ok:
                        raise BadRequestException(err or "Failed to download historical snapshot archive")
                    ZipService.validate_and_extract(temp_zip, staging_dir, strip_root_folder=False)
                finally:
                    temp_zip.unlink(missing_ok=True)
            else:
                raise BadRequestException("Historical snapshot archive is unavailable for preview")

            if not any(staging_dir.iterdir()):
                raise BadRequestException("Historical snapshot archive contained no files")

            if preview_dir.exists():
                shutil.rmtree(preview_dir, ignore_errors=True)
            preview_dir.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(staging_dir), str(preview_dir))
            return preview_dir
        except Exception:
            if preview_dir.exists() and not any(preview_dir.iterdir()):
                shutil.rmtree(preview_dir, ignore_errors=True)
            self.cleanup_temp_dir(staging_dir)
            raise

    def create_snapshot(self, user_id: str, repository_id: str, snapshot_id: str = "baseline") -> Path:
        """Creates an on-disk snapshot of the current repository workspace state."""
        ws_path = self.get_repository_workspace_path(user_id, repository_id)
        snap_path = self.get_snapshot_path(user_id, repository_id, snapshot_id)
        if snap_path.exists():
            shutil.rmtree(snap_path, ignore_errors=True)
        snap_path.parent.mkdir(parents=True, exist_ok=True)
        if ws_path.exists():
            shutil.copytree(
                ws_path,
                snap_path,
                ignore=shutil.ignore_patterns(".git*", "__pycache__", "node_modules", ".venv", "dist", "coverage"),
            )
        return snap_path

    def get_snapshot_preview_workspace_path(
        self,
        user_id: str,
        repository_id: str,
        snapshot_id: str,
    ) -> Path:
        """
        Returns a strictly isolated on-disk preview workspace:
        workspaces/<user_id>/<repository_id>/snapshots/<snapshot_id>/
        """
        for label, val in (("user_id", user_id), ("repository_id", repository_id), ("snapshot_id", snapshot_id)):
            cleaned = (val or "").strip()
            if not cleaned or ".." in cleaned or "/" in cleaned or "\\" in cleaned or "\x00" in cleaned:
                raise BadRequestException(f"Invalid {label} for snapshot preview workspace")

        safe_user = Path(user_id.strip()).name
        safe_repo = Path(repository_id.strip()).name
        safe_snap = Path(snapshot_id.strip()).name
        preview_root = (self.workspaces_root / safe_user / safe_repo / "snapshots").resolve()
        preview_path = (preview_root / safe_snap).resolve()
        try:
            preview_path.relative_to(preview_root)
        except ValueError:
            raise BadRequestException("Invalid snapshot preview workspace path")
        return preview_path

    def delete_snapshot_preview_workspace(
        self,
        user_id: str,
        repository_id: str,
        snapshot_id: str,
    ) -> None:
        """Safely removes a snapshot-isolated preview workspace."""
        try:
            preview_path = self.get_snapshot_preview_workspace_path(user_id, repository_id, snapshot_id)
            if preview_path.exists():
                shutil.rmtree(preview_path, ignore_errors=True)
        except Exception as exc:
            logger.warning("Failed to delete preview workspace for snapshot %s: %s", snapshot_id, exc)

    async def ensure_snapshot_preview_hydrated(
        self,
        user_id: str,
        repository_id: str,
        snapshot: RepositorySnapshot,
    ) -> Path:
        """
        Hydrates a historical snapshot into its own isolated preview directory:
        workspaces/<user_id>/<repository_id>/snapshots/<snapshot.id>/
        Never touches or falls back to the main latest-ingestion workspace.
        """
        from app.services.zip_service import ZipService

        preview_dir = self.get_snapshot_preview_workspace_path(user_id, repository_id, snapshot.id)
        if preview_dir.exists() and any(preview_dir.iterdir()):
            return preview_dir

        staging_dir = self.create_temp_dir(f"preview_{snapshot.id[:8]}_")
        try:
            local_snap_candidates = [
                snapshot.commit_sha,
                snapshot.snapshot_tag,
                "baseline",
            ]
            local_source: Optional[Path] = None
            for cand in local_snap_candidates:
                if not cand:
                    continue
                try:
                    cand_path = self.get_snapshot_path(user_id, repository_id, cand)
                    if cand_path.exists() and any(cand_path.iterdir()):
                        local_source = cand_path
                        break
                except BadRequestException:
                    continue

            if local_source is not None:
                shutil.copytree(local_source, staging_dir, dirs_exist_ok=True)
            elif self.object_storage.is_configured and snapshot.object_key:
                self.object_storage.validate_object_key(
                    snapshot.object_key,
                    expected_user_id=user_id,
                    expected_repository_id=repository_id,
                )
                temp_zip = staging_dir.parent / f".preview_{snapshot.id}.zip"
                try:
                    ok, err = await self.object_storage.download_to_file(
                        snapshot.object_key,
                        temp_zip,
                        expected_sha256=snapshot.checksum_sha256,
                    )
                    if not ok:
                        raise BadRequestException(err or "Failed to download historical snapshot archive")
                    ZipService.validate_and_extract(temp_zip, staging_dir, strip_root_folder=False)
                finally:
                    temp_zip.unlink(missing_ok=True)
            else:
                raise BadRequestException("Historical snapshot archive is unavailable for preview")

            if not any(staging_dir.iterdir()):
                raise BadRequestException("Historical snapshot archive contained no files")

            if preview_dir.exists():
                shutil.rmtree(preview_dir, ignore_errors=True)
            preview_dir.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(staging_dir), str(preview_dir))
            return preview_dir
        except Exception:
            if preview_dir.exists() and not any(preview_dir.iterdir()):
                shutil.rmtree(preview_dir, ignore_errors=True)
            self.cleanup_temp_dir(staging_dir)
            raise

    async def persist_snapshot(self, user_id: str, repository_id: str, snapshot_id: str = "baseline") -> bool:
        """Uploads an on-disk snapshot to durable object storage when configured."""
        if not self.object_storage.is_configured:
            return False
        snap_path = self.get_snapshot_path(user_id, repository_id, snapshot_id)
        if not snap_path.exists():
            return False
        return await self.object_storage.upload_directory_snapshot(
            user_id=user_id,
            repository_id=repository_id,
            source_dir=snap_path,
            snapshot_id=snapshot_id,
        )

    async def persist_verified_snapshot(
        self,
        session: AsyncSession,
        user_id: str,
        repository_id: str,
        *,
        commit_sha: Optional[str] = None,
        snapshot_id: Optional[str] = None,
        commit_message: Optional[str] = None,
        commit_author: Optional[str] = None,
        commit_timestamp: Optional[datetime] = None,
    ) -> Optional[RepositorySnapshot]:
        """
        Packages, uploads, and verifies a snapshot in Backblaze B2, recording
        its status and SHA-256 checksum in Supabase `repository_snapshots`.
        Marks status='completed' ONLY after verification succeeds.
        """
        effective_snap_id = snapshot_id or commit_sha or "baseline"
        snap_tag = f"commit:{commit_sha[:12]}" if commit_sha else effective_snap_id
        snap_path = self.get_snapshot_path(user_id, repository_id, effective_snap_id)
        if not snap_path.exists():
            snap_path = self.get_repository_workspace_path(user_id, repository_id)
        if not snap_path.exists():
            return None

        object_key = self.object_storage.build_snapshot_key(user_id, repository_id, effective_snap_id)
        tmp_zip, manifest = self.object_storage.package_filtered_snapshot_to_file(snap_path)
        tmp_zip.unlink(missing_ok=True)
        expected_sha = manifest["archive_sha256"]

        # Idempotent reuse if already completed in Supabase + present in B2
        existing_q = await session.execute(
            select(RepositorySnapshot)
            .where(
                RepositorySnapshot.repository_id == repository_id,
                RepositorySnapshot.owner_id == user_id,
                RepositorySnapshot.object_key == object_key,
                RepositorySnapshot.status == "completed",
            )
            .order_by(RepositorySnapshot.created_at.desc())
            .limit(1)
        )
        existing = existing_q.scalar_one_or_none()
        if existing and existing.checksum_sha256 == expected_sha:
            if not self.object_storage.is_configured or await self.object_storage.exists(object_key):
                if commit_message and not existing.commit_message:
                    existing.commit_message = commit_message[:500]
                if commit_author and not existing.commit_author:
                    existing.commit_author = commit_author[:150]
                if commit_timestamp and not existing.commit_timestamp:
                    existing.commit_timestamp = commit_timestamp
                if not existing.file_hashes_json:
                    existing.file_hashes_json = json.dumps(
                        {p: info["sha256"] for p, info in manifest["files"].items()}
                    )
                await session.flush()
                return existing

        reservation = None
        if self.object_storage.is_configured:
            from app.services.usage_service import QuotaUsageService
            reservation = await QuotaUsageService.reserve_storage_bytes(
                session,
                user_id=user_id,
                repository_id=repository_id,
                object_key=object_key,
                requested_bytes=int(manifest["archive_size_bytes"] or 0),
            )

        snap_record = RepositorySnapshot(
            repository_id=repository_id,
            owner_id=user_id,
            commit_sha=commit_sha,
            commit_message=commit_message[:500] if commit_message else None,
            commit_author=commit_author[:150] if commit_author else None,
            commit_timestamp=commit_timestamp,
            snapshot_tag=snap_tag,
            storage_provider="backblaze_b2" if self.object_storage.is_configured else "local",
            bucket_name=self.object_storage.bucket_name if self.object_storage.is_configured else None,
            object_key=object_key,
            checksum_sha256=expected_sha,
            archive_size_bytes=manifest["archive_size_bytes"],
            source_size_bytes=manifest["source_size_bytes"],
            file_count=manifest["included_file_count"],
            excluded_file_count=manifest["excluded_file_count"],
            status="uploading" if self.object_storage.is_configured else "completed",
            manifest_json=json.dumps({
                "excluded_reasons": manifest["excluded_reasons"],
                "archive_sha256": expected_sha,
            }),
            file_hashes_json=json.dumps(
                {p: info["sha256"] for p, info in manifest["files"].items()}
            ),
            completed_at=None if self.object_storage.is_configured else datetime.now(timezone.utc),
        )
        session.add(snap_record)
        await session.flush()

        if not self.object_storage.is_configured:
            return snap_record

        try:
            result = await self.object_storage.upload_verified_snapshot(
                user_id=user_id,
                repository_id=repository_id,
                source_dir=snap_path,
                snapshot_id=effective_snap_id,
            )
        except Exception as upload_exc:
            if reservation is not None:
                from app.services.usage_service import QuotaUsageService
                await QuotaUsageService.release_storage_reservation(session, reservation.id)
            snap_record.status = "failed"
            snap_record.error_message = str(upload_exc)[:500]
            await session.flush()
            raise

        from app.services.usage_service import QuotaUsageService
        if result.get("verified"):
            snap_record.status = "completed"
            snap_record.error_message = None
            snap_record.completed_at = datetime.now(timezone.utc)
            if reservation is not None:
                await QuotaUsageService.commit_storage_reservation(
                    session,
                    reservation.id,
                    int(snap_record.archive_size_bytes or 0),
                )
        else:
            if reservation is not None:
                await QuotaUsageService.release_storage_reservation(session, reservation.id)
            snap_record.status = "failed"
            snap_record.error_message = str(result.get("error") or "Snapshot upload verification failed")[:500]
        await session.flush()
        return snap_record

    async def ensure_workspace_hydrated(
        self,
        user_id: str,
        repository_id: str,
        snapshot_id: str = "baseline",
        expected_sha256: Optional[str] = None,
    ) -> Path:
        """
        Ensures the local workspace directory has files available, hydrating from
        local snapshot or durable object storage (with optional SHA-256 verification)
        if the ephemeral workspace was cleared.
        """
        ws_path = self.get_repository_workspace_path(user_id, repository_id)
        if ws_path.exists() and any(ws_path.iterdir()):
            return ws_path

        snap_path = self.get_snapshot_path(user_id, repository_id, snapshot_id)
        if not (snap_path.exists() and any(snap_path.iterdir())):
            if self.object_storage.is_configured:
                await self.object_storage.download_directory_snapshot(
                    user_id=user_id,
                    repository_id=repository_id,
                    target_dir=snap_path,
                    snapshot_id=snapshot_id,
                    expected_sha256=expected_sha256,
                )

        if snap_path.exists() and any(snap_path.iterdir()):
            ws_path.mkdir(parents=True, exist_ok=True)
            shutil.copytree(snap_path, ws_path, dirs_exist_ok=True)
            logger.info("Hydrated workspace for repository %s from snapshot %s", repository_id, snapshot_id)

        return ws_path

    async def migrate_local_snapshots_to_b2(
        self,
        session: AsyncSession,
        *,
        dry_run: bool = False,
    ) -> Dict[str, Any]:
        """
        Safely copies existing local repository snapshots/workspaces to Backblaze B2
        without deleting any local data, verifying uploaded size and SHA-256 checksums.
        """
        if not self.object_storage.is_configured:
            return {"configured": False, "migrated": 0, "skipped": 0, "failed": 0, "details": []}

        repos = list((await session.execute(select(Repository))).scalars().all())
        migrated = 0
        skipped = 0
        failed = 0
        details: List[Dict[str, Any]] = []

        for repo in repos:
            snap_id = repo.current_commit_sha or "baseline"
            ws_path = self.get_repository_workspace_path(repo.owner_id, repo.id)
            snap_path = self.get_snapshot_path(repo.owner_id, repo.id, snap_id)
            if not snap_path.exists():
                snap_path = self.get_snapshot_path(repo.owner_id, repo.id, "baseline")
            source_dir = snap_path if snap_path.exists() else ws_path
            if not source_dir.exists():
                skipped += 1
                details.append({"repository_id": repo.id, "status": "skipped", "reason": "no_local_files"})
                continue

            if dry_run:
                _, manifest = self.object_storage.package_filtered_snapshot(source_dir)
                details.append({
                    "repository_id": repo.id,
                    "status": "dry_run",
                    "file_count": manifest["included_file_count"],
                    "archive_size_bytes": manifest["archive_size_bytes"],
                    "checksum_sha256": manifest["archive_sha256"],
                })
                continue

            rec = await self.persist_verified_snapshot(
                session,
                repo.owner_id,
                repo.id,
                commit_sha=repo.current_commit_sha,
                snapshot_id=snap_id,
            )
            if rec and rec.status == "completed":
                migrated += 1
                details.append({
                    "repository_id": repo.id,
                    "status": "completed",
                    "object_key": rec.object_key,
                    "checksum_sha256": rec.checksum_sha256,
                    "archive_size_bytes": rec.archive_size_bytes,
                })
            else:
                failed += 1
                details.append({
                    "repository_id": repo.id,
                    "status": "failed",
                    "error": rec.error_message if rec else "unknown_error",
                })

        await session.commit()
        return {
            "configured": True,
            "migrated": migrated,
            "skipped": skipped,
            "failed": failed,
            "details": details,
        }

