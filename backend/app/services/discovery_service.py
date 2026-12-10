import os
import uuid
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple

from app.core.config import settings
from app.models.repository_file import RepositoryFile
from app.schemas.repository import RepositoryFileNode

# Common extension to language mapping
EXTENSION_LANGUAGE_MAP: Dict[str, str] = {
    ".py": "Python",
    ".pyw": "Python",
    ".js": "JavaScript",
    ".mjs": "JavaScript",
    ".cjs": "JavaScript",
    ".jsx": "JavaScript",
    ".ts": "TypeScript",
    ".tsx": "TypeScript",
    ".mts": "TypeScript",
    ".cts": "TypeScript",
    ".vue": "Vue",
    ".svelte": "Svelte",
    ".java": "Java",
    ".go": "Go",
    ".rs": "Rust",
    ".c": "C",
    ".h": "C",
    ".cpp": "C++",
    ".hpp": "C++",
    ".cc": "C++",
    ".cs": "C#",
    ".rb": "Ruby",
    ".php": "PHP",
    ".swift": "Swift",
    ".kt": "Kotlin",
    ".kts": "Kotlin",
    ".scala": "Scala",
    ".dart": "Dart",
    ".lua": "Lua",
    ".r": "R",
    ".ex": "Elixir",
    ".exs": "Elixir",
    ".tf": "HCL",
    ".graphql": "GraphQL",
    ".gql": "GraphQL",
    ".proto": "Protocol Buffers",
    ".sh": "Shell",
    ".bash": "Shell",
    ".zsh": "Shell",
    ".ps1": "PowerShell",
    ".html": "HTML",
    ".htm": "HTML",
    ".css": "CSS",
    ".scss": "SCSS",
    ".sass": "SASS",
    ".less": "Less",
    ".json": "JSON",
    ".yaml": "YAML",
    ".yml": "YAML",
    ".toml": "TOML",
    ".xml": "XML",
    ".sql": "SQL",
    ".md": "Markdown",
    ".markdown": "Markdown",
    ".rst": "reStructuredText",
    ".dockerfile": "Dockerfile",
}

BINARY_EXTENSIONS: Set[str] = {
    ".png", ".jpg", ".jpeg", ".gif", ".ico", ".webp", ".bmp", ".tiff",
    ".pdf", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx",
    ".zip", ".tar", ".gz", ".7z", ".rar", ".bz2",
    ".exe", ".dll", ".so", ".dylib", ".bin", ".o", ".a",
    ".pyc", ".pyo", ".pyd", ".class",
    ".mp3", ".mp4", ".wav", ".avi", ".mov", ".mkv",
    ".woff", ".woff2", ".ttf", ".eot",
}


LOCKFILE_NAMES: Set[str] = {
    "package-lock.json",
    "npm-shrinkwrap.json",
    "yarn.lock",
    "pnpm-lock.yaml",
    "bun.lock",
    "bun.lockb",
    "poetry.lock",
    "pipfile.lock",
    "cargo.lock",
    "composer.lock",
    "gemfile.lock",
    "uv.lock",
    "go.sum",
}

GENERATED_FILE_SUFFIXES: Tuple[str, ...] = (
    ".min.js",
    ".min.css",
    ".bundle.js",
    ".chunk.js",
    ".js.map",
    ".css.map",
    ".d.ts",
)


class DiscoveryService:
    """Recursively discovers repository files and builds metadata indexes."""

    @classmethod
    def is_ignored_for_language_stats(cls, rel_path: str) -> bool:
        """Returns True for lockfiles, minified/generated assets, and vendored/build paths."""
        norm = rel_path.replace("\\", "/").strip("/")
        if not norm:
            return True
        parts = norm.split("/")
        ignored_dirs = set(settings.DEFAULT_IGNORE_DIRS)
        if any(p in ignored_dirs or p.startswith(".git") for p in parts[:-1]):
            return True
        filename_lower = parts[-1].lower()
        if filename_lower in LOCKFILE_NAMES:
            return True
        if filename_lower.endswith(GENERATED_FILE_SUFFIXES):
            return True
        return False

    @classmethod
    def is_binary_file(cls, file_path: Path) -> bool:
        """Determines if a file is binary using extension and initial byte inspection."""
        ext = file_path.suffix.lower()
        if ext in BINARY_EXTENSIONS:
            return True

        try:
            with open(file_path, "rb") as f:
                chunk = f.read(8192)
                # If null byte is present, file is considered binary
                if b"\x00" in chunk:
                    return True
        except Exception:
            return True
        return False

    @classmethod
    def detect_language_for_file(cls, file_path: Path) -> Optional[str]:
        """Detects language by filename and extension."""
        name_lower = file_path.name.lower()
        if name_lower == "dockerfile":
            return "Dockerfile"
        if name_lower == "makefile":
            return "Makefile"
        if name_lower == "gemfile":
            return "Ruby"

        ext = file_path.suffix.lower()
        return EXTENSION_LANGUAGE_MAP.get(ext)

    @classmethod
    def discover_repository(
        cls,
        workspace_dir: Path,
        repository_id: str,
        ignore_dirs: Optional[List[str]] = None,
    ) -> Tuple[List[RepositoryFile], int, int, int]:
        """
        Discovers all files and folders recursively in the repository workspace.
        Returns:
            - files: List[RepositoryFile] entities
            - total_file_count: int
            - total_folder_count: int
            - total_bytes: int
        """
        workspace_dir = workspace_dir.resolve()
        ignored = set(ignore_dirs or settings.DEFAULT_IGNORE_DIRS)

        discovered_entities: List[RepositoryFile] = []
        folder_count = 0
        file_count = 0
        total_bytes = 0

        for root, dirs, files in os.walk(workspace_dir):
            # In-place filtering of ignored directories so os.walk does not descend into them
            dirs[:] = [d for d in dirs if d not in ignored and not d.startswith(".git")]

            current_root = Path(root)
            rel_dir = current_root.relative_to(workspace_dir).as_posix()

            # Record directory entities if not the root
            if rel_dir != ".":
                folder_count += 1
                discovered_entities.append(
                    RepositoryFile(
                        repository_id=repository_id,
                        path=rel_dir,
                        name=current_root.name,
                        extension="",
                        file_type="folder",
                        size_bytes=0,
                        is_binary=False,
                        language=None,
                    )
                )

            for filename in sorted(files):
                full_path = current_root / filename
                rel_path = full_path.relative_to(workspace_dir).as_posix()
                try:
                    file_size = full_path.stat().st_size
                except OSError:
                    file_size = 0

                is_bin = cls.is_binary_file(full_path)
                lang = None if is_bin else cls.detect_language_for_file(full_path)

                total_bytes += file_size
                file_count += 1

                discovered_entities.append(
                    RepositoryFile(
                        repository_id=repository_id,
                        path=rel_path,
                        name=filename,
                        extension=full_path.suffix.lower(),
                        file_type="file",
                        size_bytes=file_size,
                        is_binary=is_bin,
                        language=lang,
                    )
                )

        return discovered_entities, file_count, folder_count, total_bytes

    @classmethod
    def _sort_tree_nodes(cls, nodes: List[RepositoryFileNode]) -> None:
        nodes.sort(key=lambda n: (0 if n.type == "folder" else 1, n.name.lower(), n.path))
        for node in nodes:
            if node.type == "folder" and node.children:
                cls._sort_tree_nodes(node.children)

    @classmethod
    def build_tree_from_files(
        cls,
        files: List[RepositoryFile],
        folder_paths_with_children: Optional[Set[str]] = None,
    ) -> List[RepositoryFileNode]:
        """Converts flat list of RepositoryFile records into hierarchical RepositoryFileNode tree."""
        node_map: Dict[str, RepositoryFileNode] = {}
        root_nodes: List[RepositoryFileNode] = []

        def _ensure_folder(folder_path: str) -> RepositoryFileNode:
            existing = node_map.get(folder_path)
            if existing is not None:
                if existing.children is None:
                    existing.children = []
                return existing

            parts = folder_path.split("/")
            folder_name = parts[-1]
            synthetic = RepositoryFileNode(
                id=f"dir:{folder_path}",
                name=folder_name,
                path=folder_path,
                type="folder",
                language=None,
                size_bytes=0,
                is_binary=False,
                has_children=False,
                children=[],
            )
            node_map[folder_path] = synthetic
            if len(parts) > 1:
                parent = _ensure_folder("/".join(parts[:-1]))
                assert parent.children is not None
                parent.children.append(synthetic)
                parent.has_children = True
            else:
                root_nodes.append(synthetic)
            return synthetic

        # Sort folders before files and by path so explicit folder records are registered first
        sorted_files = sorted(
            files,
            key=lambda f: (0 if f.file_type == "folder" else 1, f.path),
        )

        for f in sorted_files:
            norm_path = (f.path or "").replace("\\", "/").strip("/")
            if not norm_path:
                continue

            existing = node_map.get(norm_path)
            if existing is not None:
                # Replace synthetic folder metadata if explicit folder record arrives
                if f.file_type == "folder":
                    existing.id = f.id
                    existing.name = f.name
                    if folder_paths_with_children and norm_path in folder_paths_with_children:
                        existing.has_children = True
                continue

            is_folder = f.file_type == "folder"
            node = RepositoryFileNode(
                id=f.id,
                name=f.name,
                path=norm_path,
                type=f.file_type,
                language=f.language,
                size_bytes=f.size_bytes,
                is_binary=f.is_binary,
                has_children=(
                    bool(folder_paths_with_children and norm_path in folder_paths_with_children)
                    if is_folder
                    else False
                ),
                children=[] if is_folder else None,
            )
            node_map[norm_path] = node

            parts = norm_path.split("/")
            if len(parts) > 1:
                parent_path = "/".join(parts[:-1])
                parent_node = _ensure_folder(parent_path)
                assert parent_node.children is not None
                parent_node.children.append(node)
                parent_node.has_children = True
            else:
                root_nodes.append(node)

        cls._sort_tree_nodes(root_nodes)
        return root_nodes

    @classmethod
    def build_children_from_files(
        cls,
        files: List[RepositoryFile],
        parent_path: str = "",
    ) -> List[RepositoryFileNode]:
        """Returns direct child nodes of parent_path with accurate has_children flags."""
        norm_parent = (parent_path or "").replace("\\", "/").strip("/")
        prefix = f"{norm_parent}/" if norm_parent else ""

        children_map: Dict[str, RepositoryFileNode] = {}
        folders_with_descendants: Set[str] = set()

        for f in files:
            norm_path = (f.path or "").replace("\\", "/").strip("/")
            if not norm_path:
                continue
            if prefix:
                if not norm_path.startswith(prefix):
                    continue
                rel = norm_path[len(prefix) :]
            else:
                rel = norm_path

            if not rel:
                continue

            parts = rel.split("/")
            direct_name = parts[0]
            direct_path = f"{prefix}{direct_name}"

            if len(parts) > 1:
                folders_with_descendants.add(direct_path)
                if direct_path not in children_map:
                    children_map[direct_path] = RepositoryFileNode(
                        id=f"dir:{direct_path}",
                        name=direct_name,
                        path=direct_path,
                        type="folder",
                        language=None,
                        size_bytes=0,
                        is_binary=False,
                        has_children=True,
                        children=None,
                    )
                else:
                    children_map[direct_path].has_children = True
            else:
                is_folder = f.file_type == "folder"
                existing = children_map.get(direct_path)
                if existing is not None and is_folder:
                    existing.id = f.id
                    existing.name = f.name
                elif existing is None:
                    children_map[direct_path] = RepositoryFileNode(
                        id=f.id,
                        name=f.name,
                        path=direct_path,
                        type=f.file_type,
                        language=f.language,
                        size_bytes=f.size_bytes,
                        is_binary=f.is_binary,
                        has_children=is_folder and (direct_path in folders_with_descendants),
                        children=None,
                    )

        for folder_path in folders_with_descendants:
            if folder_path in children_map:
                children_map[folder_path].has_children = True

        result = list(children_map.values())
        cls._sort_tree_nodes(result)
        return result

