"""ETL Mapping Agent — converts extracted fields into ETL structure."""
from __future__ import annotations

from loguru import logger

from apps.lease_processing.schemas.etl_models import EtlOutput, build_etl_output
from apps.lease_processing.schemas.lease_models import ExtractedLease


class EtlMapperAgent:
    async def run(self, extracted: ExtractedLease) -> EtlOutput:
        output = build_etl_output(extracted)
        logger.info(
            "[EtlMapperAgent] Mapped header + {} element(s) to ETL structure",
            len(output.elements),
        )
        return output
