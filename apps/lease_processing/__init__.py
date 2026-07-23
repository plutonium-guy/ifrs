"""IFRS16 lease document processing app.

Orchestrates the agent workflow (OCR -> translate -> extract -> validate ->
ETL map -> Excel population) that turns a lease agreement into ETL-ready data
and a populated IFRS16 workbook. Routes are auto-mounted at ``/api/lease``.
"""

default_app_config = "apps.lease_processing.apps.LeaseProcessingConfig"
