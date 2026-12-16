from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from hashlib import sha256
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import BinaryIO, Literal
from uuid import UUID, uuid4

from PIL import Image, ImageOps


MAX_COVER_BYTES = 10_000_000
MAX_COVER_PIXELS = 20_000_000
MAX_COVER_DIMENSION = 8_000
THUMBNAIL_DIMENSION = 320
LARGE_DIMENSION = 1_600
_CHUNK_BYTES = 128 * 1024
_ORIGINAL_MIME_TYPES = {"JPEG": "image/jpeg", "PNG": "image/png"}
_EXTENSIONS = {"image/jpeg": ".jpg", "image/png": ".png"}
CoverVariant = Literal["thumbnail", "large"]


class CoverInputError(Exception):
    def __init__(self, status_code: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code


class CoverStorageError(RuntimeError):
    pass


@dataclass(frozen=True)
class CoverAsset:
    path: str
    mime_type: str
    size_bytes: int
    width: int
    height: int


@dataclass(frozen=True)
class PreparedCover:
    cover_id: UUID
    staging: Path
    original_sha256: str
    original: CoverAsset
    thumbnail: CoverAsset
    large: CoverAsset

    def db_fields(self) -> dict[str, object]:
        fields: dict[str, object] = {"cover_id": self.cover_id, "original_sha256": self.original_sha256}
        for variant in ("original", "thumbnail", "large"):
            asset: CoverAsset = getattr(self, variant)
            for field in ("path", "mime_type", "size_bytes", "width", "height"):
                fields[f"{variant}_{field}"] = getattr(asset, field)
        return fields


def _paths(cover_id: UUID, original_mime_type: str) -> tuple[str, str, str]:
    extension = _EXTENSIONS.get(original_mime_type)
    if extension is None:
        raise CoverStorageError("Unsupported stored original media type")
    key = cover_id.hex
    return (f"original/{key}{extension}", f"thumb/{key}.jpg", f"large/{key}.jpg")


class BookCoverStorage:
    def __init__(self, root: Path) -> None:
        self._configured_root = root

    @property
    def root(self) -> Path:
        return self._configured_root.resolve()

    def _path(self, relative: str) -> Path:
        root = self.root
        name = Path(relative)
        if name.anchor or ".." in name.parts:
            raise CoverStorageError("Cover path is outside the storage root")
        target = root / name
        if target.resolve() != target:
            raise CoverStorageError("Cover path traverses a symlink or invalid component")
        return target

    @contextmanager
    def prepare(self, source: BinaryIO) -> Iterator[PreparedCover]:
        staging_root = self._path(".staging")
        staging_root.mkdir(parents=True, exist_ok=True)
        cover_id = uuid4()
        with TemporaryDirectory(dir=staging_root, prefix=f"{cover_id.hex}-", ignore_cleanup_errors=True) as temp:
            staging = Path(temp)
            original = staging / "original"
            size, digest = _copy_original(source, original)
            image = _decode_original(original)
            with image:
                mime_type = _ORIGINAL_MIME_TYPES[image.format]
                original_path, thumbnail_path, large_path = _paths(cover_id, mime_type)
                try:
                    oriented = ImageOps.exif_transpose(image)
                except (OSError, ValueError, TypeError, SyntaxError):
                    raise CoverInputError(415, "BOOKMANAGER_COVER_INVALID_IMAGE", "Use a valid JPEG or PNG cover") from None
                with oriented:
                    thumbnail = _create_display(oriented, staging / "thumbnail", thumbnail_path, THUMBNAIL_DIMENSION)
                    large = _create_display(oriented, staging / "large", large_path, LARGE_DIMENSION)
                prepared = PreparedCover(
                    cover_id=cover_id, staging=staging, original_sha256=digest,
                    original=CoverAsset(original_path, mime_type, size, image.width, image.height),
                    thumbnail=thumbnail, large=large,
                )
            yield prepared

    def publish(self, prepared: PreparedCover) -> None:
        # Each generation uses new names. Publishing never overwrites the old cover.
        for variant in ("original", "thumbnail", "large"):
            destination = self._path(getattr(prepared, variant).path)
            destination.parent.mkdir(parents=True, exist_ok=True)
            if destination.exists():
                raise CoverStorageError("Cover generation path already exists")
            os.replace(prepared.staging / variant, destination)

    def read_display(
        self, cover_id: UUID, original_mime_type: str, variant: CoverVariant,
        relative: str, expected_size: int,
    ) -> bytes:
        paths = _paths(cover_id, original_mime_type)
        if relative != paths[1 if variant == "thumbnail" else 2] or not 0 < expected_size <= MAX_COVER_BYTES:
            raise CoverStorageError("Invalid display metadata")
        with self._path(relative).open("rb") as source:
            data = source.read(expected_size + 1)
        if len(data) != expected_size:
            raise CoverStorageError("Display file size differs from metadata")
        return data

    def delete_generation(self, cover_id: UUID, original_mime_type: str) -> None:
        # A missing root may mean the volume is offline, not that files are gone.
        if not self.root.is_dir():
            raise CoverStorageError("BookManager cover root is unavailable")
        paths = [self._path(relative) for relative in _paths(cover_id, original_mime_type)]
        for path in paths:
            path.unlink(missing_ok=True)


def _copy_original(source: BinaryIO, destination: Path) -> tuple[int, str]:
    digest = sha256()
    size = 0
    with destination.open("xb") as output:
        while chunk := source.read(_CHUNK_BYTES):
            size += len(chunk)
            if size > MAX_COVER_BYTES:
                raise CoverInputError(413, "BOOKMANAGER_COVER_TOO_LARGE", "Cover exceeds 10 MB")
            digest.update(chunk)
            output.write(chunk)
    if not size:
        raise CoverInputError(422, "BOOKMANAGER_COVER_EMPTY", "Cover file is empty")
    return size, digest.hexdigest()


def _check_dimensions(image: Image.Image) -> None:
    width, height = image.size
    if min(width, height) <= 0 or max(width, height) > MAX_COVER_DIMENSION or width * height > MAX_COVER_PIXELS:
        raise CoverInputError(413, "BOOKMANAGER_COVER_PIXEL_LIMIT", "Cover dimensions exceed allowed limits")


def _decode_original(path: Path) -> Image.Image:
    formats = list(_ORIGINAL_MIME_TYPES)
    try:
        with Image.open(path, formats=formats) as probe:
            _check_dimensions(probe)
            if getattr(probe, "is_animated", False):
                raise CoverInputError(415, "BOOKMANAGER_COVER_INVALID_IMAGE", "Use a static JPEG or PNG cover")
            probe.verify()
        image = Image.open(path, formats=formats)
        try:
            image.load()
        except BaseException:
            image.close()
            raise
        return image
    except Image.DecompressionBombError:
        raise CoverInputError(413, "BOOKMANAGER_COVER_PIXEL_LIMIT", "Cover dimensions exceed allowed limits") from None
    except (OSError, ValueError, SyntaxError, EOFError):
        raise CoverInputError(415, "BOOKMANAGER_COVER_INVALID_IMAGE", "Use a valid JPEG or PNG cover") from None


def _create_display(image: Image.Image, target: Path, relative: str, dimension: int) -> CoverAsset:
    with image.copy() as resized:
        resized.thumbnail((dimension, dimension), Image.Resampling.LANCZOS)
        with resized.convert("RGBA") as rgba, Image.new("RGB", resized.size, "white") as clean:
            # A fresh canvas retains no EXIF, ICC, text chunks, or camera metadata.
            clean.paste(rgba, mask=rgba)
            clean.save(target, format="JPEG", quality=88)
        return CoverAsset(relative, "image/jpeg", target.stat().st_size, resized.width, resized.height)
