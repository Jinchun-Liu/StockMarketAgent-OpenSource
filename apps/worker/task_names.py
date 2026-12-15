"""Single registry of stable, versioned Celery task names."""

from types import MappingProxyType
from typing import Final

TASK_NAMES: Final = MappingProxyType(
    {
        "policy_refresh": "stock_assistant.policies.refresh.v1",
        "premarket_ingest": "stock_assistant.ingestion.premarket_ingest.v1",
        "premarket_brief": "stock_assistant.briefings.premarket_generate.v1",
        "behavior_compute": "stock_assistant.behavior.compute.v1",
        "research_generate": "stock_assistant.research.generate_report.v1",
        "quote_snapshot": "stock_assistant.sectors.quote_snapshot.v1",
        "sector_rotation": "stock_assistant.sectors.rotation_tick.v1",
        "postmarket_outcome": "stock_assistant.forecasting.observe_outcome.v1",
        "research_v3_execute_run": "stock_assistant.research_v3.execute_run.v3",
        "research_v3_verify_due_hypotheses": "stock_assistant.research_v3.verify_due_hypotheses.v3",
        "research_v3_purge_expired_assets": "stock_assistant.research_v3.purge_expired_assets.v3",
    }
)

__all__ = ["TASK_NAMES"]
