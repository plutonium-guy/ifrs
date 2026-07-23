"""App configuration for the CNC 15 ServiceNow app."""

from core.apps import AppConfig


class Cnc15Config(AppConfig):
    name = "apps.cnc15"
    label = "cnc15"
    verbose_name = "CNC 15 ServiceNow"

    def ready(self) -> None:
        # Import signals / side effects here if needed.
        pass
