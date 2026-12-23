"""Classify local selections without opening media or flattening directory trees."""
from dataclasses import dataclass, field
from pathlib import Path


MEDIA_EXTENSIONS = {
    "image": (".png", ".jpg", ".jpeg", ".webp"),
    "audio": (
        ".mp3", ".wav", ".flac", ".m4a", ".ogg", ".aac", ".opus", ".wave",
        ".mp2", ".m4b", ".m4r", ".oga", ".wma", ".aif", ".aiff", ".aifc",
        ".ape", ".amr", ".ac3", ".alac", ".mka", ".weba",
    ),
    "video": (".mp4", ".mkv", ".mov", ".avi", ".webm", ".m4v", ".wmv", ".flv"),
}
_KIND_BY_EXTENSION = {suffix: kind for kind, suffixes in MEDIA_EXTENSIONS.items() for suffix in suffixes}


@dataclass
class MediaGroup:
    paths: list[str] = field(default_factory=list)
    count: int = 0
    examples: list[str] = field(default_factory=list)


def group_media_inputs(paths):
    """Keep each selected root once per kind. The backend filters its own files.

    Passing the folder itself preserves relative paths and lets a folder with
    hundreds of files count as one of the API's 100 input paths.
    """
    groups = {kind: MediaGroup() for kind in MEDIA_EXTENSIONS}
    # A selection can include both a directory and some of its children.
    # Deduplicate roots first so scan memory is independent of folder size.
    roots = dict.fromkeys(Path(value).absolute() for value in paths if value)
    skipped = 0
    for root in roots:
        if any(parent in roots for parent in root.parents):
            continue
        included = set()
        try:
            directory = root.is_dir()
            files = root.rglob("*") if directory else (root,)
            for path in files:
                if not path.is_file():
                    if not directory:
                        skipped += 1
                    continue
                kind = _KIND_BY_EXTENSION.get(path.suffix.lower())
                if not kind:
                    skipped += 1
                    continue
                group = groups[kind]
                if kind not in included:
                    group.paths.append(str(root))
                    included.add(kind)
                group.count += 1
                if len(group.examples) < 3:
                    group.examples.append(path.name)
        except OSError:
            skipped += 1
    return {kind: group for kind, group in groups.items() if group.count}, skipped
