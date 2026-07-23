"""CNC 15 ServiceNow lease-intake app.

Persists the CNC 15 pipeline's audit trail — cases seen, attachments
downloaded/uploaded, and per-run processing events — in Databricks, replacing
the original standalone SQLite store (``cnc15_poc/audit_db.py``). Cases and
attachments are still fetched through :mod:`apps.snow_api_utils`; this app owns
only the durable audit trail and duplicate-detection state.

Routes are auto-mounted at ``/api/cnc15``.
"""

default_app_config = "apps.cnc15.apps.Cnc15Config"
