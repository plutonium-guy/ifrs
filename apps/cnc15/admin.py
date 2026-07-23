"""Admin registration for the CNC 15 app."""

from core.admin import register_model

from apps.cnc15.models import Cnc15Attachment, Cnc15Case, Cnc15ProcessingEvent

register_model(
    Cnc15Case,
    list_display=(
        "ticket_number",
        "sys_id",
        "state",
        "lease_type",
        "entity",
        "updated_at",
    ),
    search_fields=("ticket_number", "sys_id", "requester", "short_description"),
    list_filter=("state", "lease_type", "entity"),
)

register_model(
    Cnc15Attachment,
    list_display=(
        "ticket_number",
        "file_name",
        "processing_status",
        "file_size",
        "blob_url",
        "downloaded_at",
    ),
    search_fields=("ticket_number", "file_name", "attachment_sys_id", "error_message"),
    list_filter=("processing_status", "content_type"),
)

register_model(
    Cnc15ProcessingEvent,
    list_display=(
        "correlation_id",
        "status",
        "ticket_number",
        "case_sys_id",
        "created_at",
    ),
    search_fields=("correlation_id", "ticket_number", "status", "message"),
    list_filter=("status",),
)
