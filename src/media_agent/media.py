"""Which files of videos the server may touch."""

from pathlib import Path

from .errors import ServiceError

SETTINGS = "The person sets TV_FOLDER and DOWNLOADS_FOLDER in the settings of the server, see README.md"


class Media:
    """Folders of videos the server may open, under the same paths as in Sonarr and qBittorrent."""

    def __init__(self, folders: tuple[str, ...]):
        self._folders = tuple(Path(folder) for folder in folders)

    def _root(self, path: Path) -> Path:
        real = path.resolve()
        for folder in self._folders:
            if real.is_relative_to(folder.resolve()):
                return folder
        raise ServiceError(
            "Server", f"has no access to the folder of {path}", f"Only files of the library and of the downloads can be opened. {SETTINGS}"
        )

    def check(self, path: str) -> None:
        self._root(Path(path))
        if not Path(path).is_file():
            raise ServiceError("Server", f"does not see the file {path}", f"Check the path. If it is right: {SETTINGS}")

    def folder(self, path: Path) -> None:
        """A place for new files. An empty root means that no real folder is connected, and files there would be lost."""
        root = self._root(path)
        if not path.is_dir() or not any(root.iterdir()):
            raise ServiceError("Server", f"does not see the folder {path}", SETTINGS)
