"""Small Google Drive upload implementation for conduit."""

from pathlib import Path
from typing import Callable


SCOPES = ["https://www.googleapis.com/auth/drive"]


_REAUTHORIZE = "Google Drive credentials unavailable or rejected. Run auth.py, then retry."
_RETRY = "Google Drive authorization or service unavailable. Please retry later."


def _refresh_message(exc):
    # Google supplies the OAuth response alongside the human-readable error.
    response = next((arg for arg in exc.args if isinstance(arg, dict)), {})
    if not exc.retryable and response.get("error") in (
        "invalid_grant", "invalid_client", "unauthorized_client", "access_denied"
    ):
        return _REAUTHORIZE
    return _RETRY


def _media_file_upload(path: Path):
    from googleapiclient.http import MediaFileUpload

    return MediaFileUpload(str(path))


def build_drive_service(config: dict[str, str]):
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials
    from google.auth.exceptions import RefreshError
    from googleapiclient.discovery import build

    try:
        token_path = Path(config["token_file"])
        credentials = Credentials.from_authorized_user_file(str(token_path), SCOPES)
    except (KeyError, ValueError, TypeError, AttributeError, OSError):
        raise RuntimeError(_REAUTHORIZE) from None

    valid = credentials.valid
    if valid:
        if not isinstance(credentials.token, str) or not credentials.token.strip():
            raise RuntimeError(_REAUTHORIZE)
    elif not credentials.expired or not all(
        isinstance(value, str) and value.strip()
        for value in (credentials.refresh_token, credentials.client_id, credentials.client_secret)
    ):
        raise RuntimeError(_REAUTHORIZE)

    try:
        if not valid:
            credentials.refresh(Request())
            if not credentials.valid:
                raise RuntimeError(_RETRY)
            token_path.write_text(credentials.to_json(), encoding="utf-8")
        return build("drive", "v3", credentials=credentials)
    except RefreshError as exc:
        raise RuntimeError(_refresh_message(exc)) from None
    except Exception:
        raise RuntimeError(_RETRY) from None


def _query_name(value: str) -> str:
    return value.replace("\\", "\\\\").replace("'", "\\'")


def upload_files(
    config: dict[str, str],
    job_id: str,
    files: list[tuple[Path, str]],
    service=None,
    on_file: Callable[[str], None] | None = None,
) -> str | None:
    service = service or build_drive_service(config)
    parent_id = config["jobs_folder_id"]
    query = (
        f"'{parent_id}' in parents and name = '{_query_name(job_id)}' "
        "and mimeType = 'application/vnd.google-apps.folder' and trashed = false"
    )
    existing = service.files().list(q=query, pageSize=1, fields="files(id)").execute()
    if existing.get("files"):
        raise ValueError("job folder already exists")

    folder = service.files().create(
        body={
            "name": job_id,
            "mimeType": "application/vnd.google-apps.folder",
            "parents": [parent_id],
        },
        fields="id,webViewLink",
    ).execute()
    folder_id = folder["id"]
    for local_path, relative_path in files:
        try:
            if on_file:
                on_file(relative_path)
            service.files().create(
                body={"name": relative_path, "parents": [folder_id]},
                media_body=_media_file_upload(local_path),
                fields="id",
            ).execute()
        except Exception as exc:
            raise RuntimeError(f"{relative_path}: {exc}") from exc
    if folder.get("webViewLink"):
        return folder["webViewLink"]
    metadata = service.files().get(fileId=folder_id, fields="webViewLink").execute()
    return metadata.get("webViewLink")


def download_inputs(config, inputs, destination, service=None):
    """Check every Drive file before writing any media, then download in order."""
    from googleapiclient.http import MediaIoBaseDownload

    service = service or build_drive_service(config)
    checked = []
    total = 0
    for item in inputs:
        name = item["name"]
        try:
            meta = service.files().get(
                fileId=item["file_id"], fields="id,mimeType,size,trashed"
            ).execute()
            mime = meta.get("mimeType", "")
            if (meta.get("trashed") or not mime or
                    mime.startswith("application/vnd.google-apps.")):
                raise ValueError("not an accessible binary file")
            size = int(meta["size"])
            if size < 0 or size > 10 * 1024 * 1024:
                raise ValueError("file exceeds 10 MiB")
            total += size
            if total > 25 * 1024 * 1024:
                raise ValueError("inputs exceed 25 MiB")
            checked.append(item)
        except Exception as exc:
            raise ValueError(f"{name}: {exc}") from exc

    root = destination.resolve()
    root.mkdir(parents=True, exist_ok=False)
    actual_total = 0
    for item in checked:
        name = item["name"]
        try:
            path = root.joinpath(*name.split("/"))
            if path.exists() or path.is_symlink():
                raise ValueError("destination exists")
            path.parent.mkdir(parents=True, exist_ok=True)
            if not path.parent.resolve().is_relative_to(root):
                raise ValueError("destination escapes workspace")
            request = service.files().get_media(fileId=item["file_id"])
            with path.open("xb") as output:
                downloader = MediaIoBaseDownload(output, request, chunksize=1024 * 1024)
                done = False
                while not done:
                    _, done = downloader.next_chunk(num_retries=0)
                    size = output.tell()
                    if size > 10 * 1024 * 1024 or actual_total + size > 25 * 1024 * 1024:
                        raise ValueError("download exceeds size limit")
                actual_total += output.tell()
        except Exception as exc:
            raise ValueError(f"{name}: {exc}") from exc
    return [root.joinpath(*item["name"].split("/")) for item in checked]
