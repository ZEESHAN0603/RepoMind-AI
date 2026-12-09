import argparse
import asyncio
import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from app.core.exceptions import BadRequestException, ForbiddenException
from app.core.logging import logger
from app.services.storage_service import ObjectStorageService


class SnapshotMigrationRunner:
    """
    Safe, resumable, idempotent local-to-B2 snapshot migration runner.
    Defaults to dry-run mode, requires explicit confirmation for execution,
    verifies uploaded objects by size and SHA-256, persists a resumable manifest,
    and never modifies or deletes local source files.
    """

    def __init__(
        self,
        source_roots: Sequence[Path],
        object_storage: Optional[ObjectStorageService] = None,
        manifest_path: Optional[Path] = None,
    ) -> None:
        self.source_roots = [Path(p) for p in source_roots]
        self.object_storage = object_storage or ObjectStorageService()
        self.manifest_path = Path(manifest_path) if manifest_path is not None else None

    def _load_manifest(self) -> Dict[str, Any]:
        if self.manifest_path and self.manifest_path.is_file():
            try:
                data = json.loads(self.manifest_path.read_text(encoding="utf-8"))
                if isinstance(data, dict) and isinstance(data.get("entries"), dict):
                    return data
            except Exception as exc:
                logger.warning("Could not parse existing migration manifest %s: %s", self.manifest_path, exc)
        return {
            "version": 1,
            "updated_at": datetime.now(timezone.utc).isoformat(),
            "entries": {},
        }

    def _save_manifest(self, manifest: Dict[str, Any]) -> None:
        if not self.manifest_path:
            return
        self.manifest_path.parent.mkdir(parents=True, exist_ok=True)
        manifest["updated_at"] = datetime.now(timezone.utc).isoformat()
        tmp_path = self.manifest_path.with_name(f".{self.manifest_path.name}.tmp")
        tmp_path.write_text(json.dumps(manifest, indent=2, sort_keys=True), encoding="utf-8")
        os.replace(tmp_path, self.manifest_path)

    def inventory_snapshots(self) -> List[Dict[str, Any]]:
        """
        Discovers local snapshot directories/archives and workspace fallbacks across
        configured source_roots without modifying any source files.
        """
        inventory: List[Dict[str, Any]] = []
        seen_keys: set[str] = set()

        for root in self.source_roots:
            if not root.exists() or not root.is_dir():
                inventory.append({
                    "source_path": str(root),
                    "status": "skipped",
                    "reason": "missing_source_root",
                })
                continue

            snapshots_dir = root / "snapshots"
            if snapshots_dir.is_dir():
                for user_dir in sorted(snapshots_dir.iterdir()):
                    if not user_dir.is_dir():
                        continue
                    user_id = user_dir.name
                    for repo_dir in sorted(user_dir.iterdir()):
                        if not repo_dir.is_dir():
                            continue
                        repo_id = repo_dir.name
                        for snap_entry in sorted(repo_dir.iterdir()):
                            if snap_entry.name.startswith("."):
                                continue
                            snap_id = snap_entry.stem if snap_entry.is_file() and snap_entry.suffix == ".zip" else snap_entry.name
                            try:
                                object_key = self.object_storage.build_snapshot_key(user_id, repo_id, snap_id)
                            except (BadRequestException, ForbiddenException) as exc:
                                inventory.append({
                                    "source_path": str(snap_entry),
                                    "user_id": user_id,
                                    "repository_id": repo_id,
                                    "snapshot_id": snap_id,
                                    "status": "skipped",
                                    "reason": f"invalid_identifier: {exc.message}",
                                })
                                continue

                            if object_key in seen_keys:
                                continue
                            seen_keys.add(object_key)
                            inventory.append(
                                self._inspect_candidate(snap_entry, user_id, repo_id, snap_id, object_key)
                            )

            workspaces_dir = root / "workspaces"
            if workspaces_dir.is_dir():
                for user_dir in sorted(workspaces_dir.iterdir()):
                    if not user_dir.is_dir():
                        continue
                    user_id = user_dir.name
                    for repo_dir in sorted(user_dir.iterdir()):
                        if not repo_dir.is_dir():
                            continue
                        repo_id = repo_dir.name
                        try:
                            object_key = self.object_storage.build_snapshot_key(user_id, repo_id, "baseline")
                        except (BadRequestException, ForbiddenException) as exc:
                            inventory.append({
                                "source_path": str(repo_dir),
                                "user_id": user_id,
                                "repository_id": repo_id,
                                "snapshot_id": "baseline",
                                "status": "skipped",
                                "reason": f"invalid_identifier: {exc.message}",
                            })
                            continue

                        if object_key in seen_keys:
                            continue
                        seen_keys.add(object_key)
                        inventory.append(
                            self._inspect_candidate(repo_dir, user_id, repo_id, "baseline", object_key)
                        )

        return inventory

    def _inspect_candidate(
        self,
        source_path: Path,
        user_id: str,
        repository_id: str,
        snapshot_id: str,
        object_key: str,
    ) -> Dict[str, Any]:
        if not source_path.exists():
            return {
                "source_path": str(source_path),
                "destination_key": object_key,
                "user_id": user_id,
                "repository_id": repository_id,
                "snapshot_id": snapshot_id,
                "status": "skipped",
                "reason": "missing_source",
            }

        if source_path.is_file():
            if source_path.suffix.lower() != ".zip":
                return {
                    "source_path": str(source_path),
                    "destination_key": object_key,
                    "user_id": user_id,
                    "repository_id": repository_id,
                    "snapshot_id": snapshot_id,
                    "status": "skipped",
                    "reason": "unsupported_file_type",
                }
            sha256, size_bytes = self.object_storage._hash_file_streaming(source_path)
            if size_bytes == 0:
                return {
                    "source_path": str(source_path),
                    "destination_key": object_key,
                    "user_id": user_id,
                    "repository_id": repository_id,
                    "snapshot_id": snapshot_id,
                    "status": "skipped",
                    "reason": "empty_archive",
                }
            return {
                "source_path": str(source_path),
                "destination_key": object_key,
                "user_id": user_id,
                "repository_id": repository_id,
                "snapshot_id": snapshot_id,
                "is_zip_file": True,
                "checksum_sha256": sha256,
                "archive_size_bytes": size_bytes,
                "file_count": None,
                "status": "eligible",
            }

        # Directory snapshot/workspace
        has_files = any(p.is_file() for p in source_path.rglob("*"))
        if not has_files:
            return {
                "source_path": str(source_path),
                "destination_key": object_key,
                "user_id": user_id,
                "repository_id": repository_id,
                "snapshot_id": snapshot_id,
                "status": "skipped",
                "reason": "empty_directory",
            }

        tmp_zip, manifest = self.object_storage.package_filtered_snapshot_to_file(source_path)
        tmp_zip.unlink(missing_ok=True)
        if manifest["included_file_count"] == 0:
            return {
                "source_path": str(source_path),
                "destination_key": object_key,
                "user_id": user_id,
                "repository_id": repository_id,
                "snapshot_id": snapshot_id,
                "status": "skipped",
                "reason": "no_eligible_files",
            }

        return {
            "source_path": str(source_path),
            "destination_key": object_key,
            "user_id": user_id,
            "repository_id": repository_id,
            "snapshot_id": snapshot_id,
            "is_zip_file": False,
            "checksum_sha256": manifest["archive_sha256"],
            "archive_size_bytes": manifest["archive_size_bytes"],
            "file_count": manifest["included_file_count"],
            "status": "eligible",
        }

    async def _verify_existing_remote(
        self,
        object_key: str,
        expected_size: int,
        expected_sha256: str,
    ) -> bool:
        if not self.object_storage.is_configured:
            return False
        meta = await self.object_storage.head_object(object_key)
        if not meta or meta.get("content_length") != expected_size:
            return False
        remote_sha = meta.get("sha256")
        if remote_sha:
            return remote_sha.lower() == expected_sha256.lower()
        return False

    async def run_migration(
        self,
        *,
        dry_run: bool = True,
        confirm_execute: bool = False,
    ) -> Dict[str, Any]:
        """
        Executes or simulates snapshot migration to Backblaze B2.
        Dry-run is the default; actual execution requires dry_run=False and confirm_execute=True.
        """
        if not dry_run and not confirm_execute:
            raise ValueError(
                "Actual snapshot migration requires explicit confirmation (confirm_execute=True)."
            )
        if not dry_run and not self.object_storage.is_configured:
            raise ValueError("Backblaze B2 object storage is not configured.")

        manifest = self._load_manifest()
        entries: Dict[str, Dict[str, Any]] = manifest.setdefault("entries", {})
        inventory = self.inventory_snapshots()

        copied = 0
        verified = 0
        skipped = 0
        failed = 0
        dry_run_count = 0

        for item in inventory:
            if item.get("status") != "eligible":
                skipped += 1
                key = item.get("destination_key") or item["source_path"]
                entries[key] = {
                    "source_path": item["source_path"],
                    "destination_key": item.get("destination_key"),
                    "bucket_name": self.object_storage.bucket_name or None,
                    "checksum_sha256": None,
                    "archive_size_bytes": 0,
                    "status": "skipped",
                    "reason": item.get("reason", "ineligible"),
                    "updated_at": datetime.now(timezone.utc).isoformat(),
                }
                self._save_manifest(manifest)
                continue

            object_key = item["destination_key"]
            expected_sha = item["checksum_sha256"]
            expected_size = item["archive_size_bytes"]
            source_path = Path(item["source_path"])
            prev = entries.get(object_key)

            # Check resumability / idempotency via manifest + remote HEAD
            already_verified_locally = (
                prev is not None
                and prev.get("status") == "verified"
                and prev.get("checksum_sha256") == expected_sha
                and prev.get("archive_size_bytes") == expected_size
            )

            if dry_run:
                remote_ok = await self._verify_existing_remote(object_key, expected_size, expected_sha)
                status = "skipped" if (already_verified_locally or remote_ok) else "dry_run"
                if status == "skipped":
                    skipped += 1
                else:
                    dry_run_count += 1
                entries[object_key] = {
                    "source_path": item["source_path"],
                    "destination_key": object_key,
                    "bucket_name": self.object_storage.bucket_name or None,
                    "user_id": item["user_id"],
                    "repository_id": item["repository_id"],
                    "snapshot_id": item["snapshot_id"],
                    "checksum_sha256": expected_sha,
                    "archive_size_bytes": expected_size,
                    "status": status,
                    "reason": "already_verified" if status == "skipped" else "pending_upload",
                    "updated_at": datetime.now(timezone.utc).isoformat(),
                }
                self._save_manifest(manifest)
                continue

            # Actual execution (dry_run=False, confirm_execute=True)
            if already_verified_locally and await self._verify_existing_remote(
                object_key, expected_size, expected_sha
            ):
                skipped += 1
                self._save_manifest(manifest)
                continue

            if not source_path.exists():
                failed += 1
                entries[object_key] = {
                    "source_path": item["source_path"],
                    "destination_key": object_key,
                    "bucket_name": self.object_storage.bucket_name,
                    "checksum_sha256": expected_sha,
                    "archive_size_bytes": expected_size,
                    "status": "failed",
                    "error": "Source path disappeared before upload",
                    "updated_at": datetime.now(timezone.utc).isoformat(),
                }
                self._save_manifest(manifest)
                continue

            try:
                if item.get("is_zip_file"):
                    ok, upload_err = await self.object_storage.upload_file(
                        object_key,
                        source_path,
                        content_type="application/zip",
                        sha256_hex=expected_sha,
                        file_size=expected_size,
                    )
                    if not ok:
                        res: Dict[str, Any] = {"verified": False, "error": upload_err or "Upload failed"}
                    else:
                        head = await self.object_storage.head_object(object_key)
                        if head is None:
                            res = {"verified": False, "error": "Post-upload HEAD verification failed"}
                        elif head.get("content_length") != expected_size:
                            await self.object_storage.delete_object(object_key)
                            res = {"verified": False, "error": "Uploaded size verification mismatch"}
                        elif head.get("sha256") and head["sha256"].lower() != expected_sha.lower():
                            await self.object_storage.delete_object(object_key)
                            res = {"verified": False, "error": "Uploaded SHA-256 verification mismatch"}
                        else:
                            res = {"verified": True, "reused_existing": False}
                else:
                    res = await self.object_storage.upload_verified_snapshot(
                        item["user_id"],
                        item["repository_id"],
                        source_path,
                        item["snapshot_id"],
                    )
            except Exception as exc:
                res = {
                    "verified": False,
                    "error": self.object_storage._sanitize_error(f"{type(exc).__name__}: {exc}"),
                }

            if res.get("verified"):
                if res.get("reused_existing"):
                    skipped += 1
                    status = "verified"
                    reason = "reused_existing"
                else:
                    copied += 1
                    verified += 1
                    status = "verified"
                    reason = "uploaded_and_verified"
                entries[object_key] = {
                    "source_path": item["source_path"],
                    "destination_key": object_key,
                    "bucket_name": self.object_storage.bucket_name,
                    "user_id": item["user_id"],
                    "repository_id": item["repository_id"],
                    "snapshot_id": item["snapshot_id"],
                    "checksum_sha256": expected_sha,
                    "archive_size_bytes": expected_size,
                    "status": status,
                    "reason": reason,
                    "updated_at": datetime.now(timezone.utc).isoformat(),
                }
            else:
                failed += 1
                entries[object_key] = {
                    "source_path": item["source_path"],
                    "destination_key": object_key,
                    "bucket_name": self.object_storage.bucket_name,
                    "user_id": item["user_id"],
                    "repository_id": item["repository_id"],
                    "snapshot_id": item["snapshot_id"],
                    "checksum_sha256": expected_sha,
                    "archive_size_bytes": expected_size,
                    "status": "failed",
                    "error": self.object_storage._sanitize_error(
                        str(res.get("error") or "Snapshot verification failed")
                    ),
                    "updated_at": datetime.now(timezone.utc).isoformat(),
                }
            self._save_manifest(manifest)

        summary = {
            "dry_run": dry_run,
            "total_discovered": len(inventory),
            "copied": copied,
            "verified": verified,
            "skipped": skipped,
            "failed": failed,
            "dry_run_pending": dry_run_count,
            "manifest_path": str(self.manifest_path) if self.manifest_path else None,
        }
        manifest["last_summary"] = summary
        self._save_manifest(manifest)
        return {
            "summary": summary,
            "entries": entries,
        }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="RepoMind Safe Snapshot Migration Runner (Dry-Run by Default)")
    parser.add_argument(
        "--source",
        action="append",
        required=True,
        help="Source storage root directory (repeatable)",
    )
    parser.add_argument(
        "--manifest",
        default="./snapshot_migration_manifest.json",
        help="Path to resumable JSON migration manifest",
    )
    parser.add_argument(
        "--execute",
        action="store_true",
        help="Perform actual uploads (otherwise runs in dry-run mode)",
    )
    parser.add_argument(
        "--confirm",
        action="store_true",
        help="Explicit confirmation required when --execute is set",
    )
    args = parser.parse_args()

    runner = SnapshotMigrationRunner(
        source_roots=[Path(s) for s in args.source],
        manifest_path=Path(args.manifest),
    )
    result = asyncio.run(
        runner.run_migration(
            dry_run=not args.execute,
            confirm_execute=args.confirm,
        )
    )
    print(json.dumps(result["summary"], indent=2))
