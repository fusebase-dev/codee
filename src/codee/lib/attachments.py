"""Files that a user attaches to a message, in the chat or the Chrome panel."""
import re
import shutil
from pathlib import Path

from starlette.datastructures import FormData, UploadFile
from starlette.exceptions import HTTPException
from starlette.requests import Request

MAX_FILES = 5
MAX_FILE = 20 * 1024 * 1024
TOO_LARGE = (f"Attach up to {MAX_FILES} files of up to "
             f"{MAX_FILE // 1024 // 1024} MB each.")
# A file system permits 255 bytes in a name, and a character has up to 4.
MAX_NAME = 60


class AttachmentError(Exception):
    """Refused files; the message is for the user."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status  # of the HTTP answer


async def read_form(request: Request, max_text: int,
                    max_fields: int) -> tuple[FormData, list[UploadFile]]:
    """The form of a message, and the files in its field ``files``.

    ``max_text`` is the number of characters in the text of the message.
    A form that is wrong for another reason raises the HTTPException of
    Starlette.
    """
    # No Content-Length = no size limit before the body is on disk.
    if "content-length" not in request.headers:
        raise AttachmentError(411, "Send the files with a Content-Length.")
    if int(request.headers["content-length"]) > (
            MAX_FILES * MAX_FILE + max_text * 4 + 64 * 1024):
        raise AttachmentError(413, TOO_LARGE)
    try:
        form = await request.form(max_files=MAX_FILES, max_fields=max_fields)
    except HTTPException as exc:
        if exc.detail.startswith("Too many files"):
            raise AttachmentError(400, TOO_LARGE) from None
        raise
    files = form.getlist("files")
    if (not all(isinstance(file, UploadFile) for file in files)
            or any(file.size > MAX_FILE for file in files)):
        raise AttachmentError(413, TOO_LARGE)
    return form, files


def save(files: list[UploadFile], folder: Path) -> list[dict]:
    """Save the files in ``folder``: name, path, type and size of each."""
    folder.mkdir(parents=True, exist_ok=True)
    saved = []
    for number, file in enumerate(files, 1):
        # Only the last part of the name: it cannot leave the folder.
        name = Path(file.filename or "").name
        # The end of a long name, because the type of the file is there.
        safe_name = re.sub(r"[^\w. -]", "_", name)[-MAX_NAME:].strip(". ")
        path = folder / f"{number}-{safe_name or 'file'}"
        with path.open("wb") as out:
            file.file.seek(0)
            shutil.copyfileobj(file.file, out, 1024 * 1024)
        saved.append({"name": name or "file", "path": str(path),
                      "type": file.content_type or "", "size": file.size})
    return saved


def prompt(files: list[dict]) -> str:
    """How the agent is told about the files that ``save`` returned."""
    return "\n".join([
        "The user attached files to this message. Read them:",
        *(f"- {file['path']} ({file['type'] or 'unknown type'}, "
          f"{file['size'] / 1024:.0f} KB)" for file in files)])
