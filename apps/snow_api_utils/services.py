"""Business logic for the ServiceNow API utils app.

Views stay thin: every ServiceNow interaction is funnelled through here so the
same behaviour can be reused by the CLI, background jobs and tests. Each
operation opens a short-lived :class:`ServiceNowTableApiAsyncClient` and logs
its lifecycle with loguru.
"""

from __future__ import annotations

from loguru import logger
from pathlib import Path
from typing import Optional
import base64
import binascii
import mimetypes

from config.settings import settings

from .call_api import ServiceNowTableApiAsyncClient
from .models import CaseApiResponse, GetAttachmentIn, GetCaseIn, UpdateCaseIn


def get_client() -> ServiceNowTableApiAsyncClient:
    """Build a ServiceNow client configured from project settings."""
    logger.debug(
        "Building ServiceNow client | base_url={} verify_ssl={} timeout={}s",
        settings.SERVICE_NOW_BASE_URL,
        settings.SERVICE_NOW_VERIFY_SSL,
        settings.SERVICE_NOW_TIMEOUT_SECONDS,
    )
    return ServiceNowTableApiAsyncClient(
        settings.SERVICE_NOW_BASE_URL,
        timeout_seconds=settings.SERVICE_NOW_TIMEOUT_SECONDS,
        verify_ssl=settings.SERVICE_NOW_VERIFY_SSL,
    )


async def get_case(request: GetCaseIn | None = None) -> CaseApiResponse:
    """Retrieve finance cases (optionally filtered)."""
    logger.info("Service.get_case: retrieving finance cases")
    async with get_client() as client:
        response = await client.get_case(request)
    logger.success("Service.get_case: completed")
    return response


async def get_attachment(request: GetAttachmentIn) -> CaseApiResponse:
    """Retrieve attachments for a finance case."""
    logger.info("Service.get_attachment: retrieving case attachments")
    async with get_client() as client:
        response = await client.get_attachment(request)
    logger.success("Service.get_attachment: completed")
    return response


async def update_case(request: UpdateCaseIn) -> CaseApiResponse:
    """Update an existing finance case."""
    logger.info("Service.update_case: updating finance case")
    async with get_client() as client:
        response = await client.update_case(request)
    logger.success("Service.update_case: completed")
    return response


async def convert_base64_to_actual_file(
    base64_str: str,
    file_name: str,
    content_type: Optional[str] = None,
) -> str:
    """Decode a raw Base64 string, save it as a file, and return the file path."""

    logger.info(
        "Service.convert_base64_to_actual_file: converting Base64 to file"
    )

    file_path = Path(file_name).expanduser()

    normalized_content_type = (
        content_type.split(";", 1)[0].strip().lower()
        if content_type
        else None
    )

    # Add an extension when the supplied file name has no extension.
    if normalized_content_type and not file_path.suffix:
        extension_overrides = {
            "image/jpeg": ".jpg",
            "image/png": ".png",
            "image/gif": ".gif",
            "image/webp": ".webp",
            "application/pdf": ".pdf",
            "application/json": ".json",
            "text/plain": ".txt",
            "text/csv": ".csv",
        }

        extension = extension_overrides.get(
            normalized_content_type,
            mimetypes.guess_extension(normalized_content_type),
        )

        if extension:
            file_path = file_path.with_suffix(extension)

    file_path = file_path.resolve()
    file_path.parent.mkdir(parents=True, exist_ok=True)

    try:
        decoded_content = base64.b64decode(
            base64_str.strip(),
            validate=True,
        )
        file_path.write_bytes(decoded_content)

    except (ValueError, binascii.Error) as exc:
        logger.exception(
            "Service.convert_base64_to_actual_file: invalid Base64 content"
        )
        raise ValueError("Invalid Base64 content") from exc

    except OSError as exc:
        logger.exception(
            "Service.convert_base64_to_actual_file: failed to write file"
        )
        raise OSError(f"Failed to write file: {file_path}") from exc

    logger.info(
        "Service.convert_base64_to_actual_file: completed, "
        "path=%s, content_type=%s",
        file_path,
        normalized_content_type,
    )

    return str(file_path)

def remove_temporary_file(file_path: Path) -> None:
    """Remove the generated file and its temporary directory."""

    try:
        if file_path.exists():
            file_path.unlink()

        parent_directory = file_path.parent

        if parent_directory.exists():
            parent_directory.rmdir()

    except OSError:
        # Replace with logger.exception(...) in your application.
        pass
