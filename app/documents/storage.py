"""Controlled document storage. Keys are generated server-side, never derived from filenames."""

import asyncio
import os
import uuid
from pathlib import Path


class StorageError(Exception):
    pass


class LocalStorage:
    """Files live at <root>/<owner>/<document> with no extension and no user-controlled path part.
    A cloud backend (S3-compatible) can implement the same four methods."""

    def __init__(self, root: str) -> None:
        self.root = Path(root).resolve()
        self.root.mkdir(parents=True, exist_ok=True)

    @staticmethod
    def key_for(owner_id: uuid.UUID, document_id: uuid.UUID) -> str:
        return f"{owner_id}/{document_id}"

    def _path(self, key: str) -> Path:
        path = (self.root / key).resolve()
        if self.root not in path.parents:  # defence in depth against traversal
            raise StorageError("Invalid storage key")
        return path

    async def save(self, key: str, data: bytes) -> None:
        path = self._path(key)

        def write() -> None:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".tmp")
            tmp.write_bytes(data)
            os.replace(tmp, path)  # atomic: readers never see a partial file

        await asyncio.to_thread(write)

    async def read(self, key: str) -> bytes:
        path = self._path(key)
        try:
            return await asyncio.to_thread(path.read_bytes)
        except FileNotFoundError:
            raise StorageError("Stored file is missing") from None

    async def delete(self, key: str) -> None:
        path = self._path(key)

        def remove() -> None:
            path.unlink(missing_ok=True)
            try:
                path.parent.rmdir()  # drop the owner folder when it becomes empty
            except OSError:
                pass

        await asyncio.to_thread(remove)

    async def exists(self, key: str) -> bool:
        return await asyncio.to_thread(self._path(key).exists)
