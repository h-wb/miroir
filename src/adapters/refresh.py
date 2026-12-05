"""The flow that runs `refresh` every hour
(docs/decisions/2026-12-05-scheduled-refresh.md).

It lives with the adapter, not in `src/flows/`: it only reconciles the metadata
with Prefect, through `PrefectOrchestrator.observe`. A flow run needs the
miroir configuration at `config_path` and the metadata database.
"""

from pathlib import Path

from prefect import flow, get_run_logger

from src.adapters.prefect import PrefectOrchestrator
from src.control.config import load_miroir, metadata_url
from src.control.operations import MetadataStore
from src.control.service import refresh


@flow
def refresh_miroir(config_path: str = "miroir.json") -> list[dict]:
    """Close the miroir's requests and runs that will never report back, as
    `miroir refresh` does.

    Args:
        config_path: Miroir configuration file on the worker.
    """
    url = metadata_url()
    if url is None:
        raise RuntimeError(
            "Set MIROIR_METADATA_URL or MIROIR_METADATA__HOST/USERNAME/PASSWORD"
        )
    store = MetadataStore(url)
    store.migrate()
    closed = refresh(
        store, PrefectOrchestrator(store, config_path), load_miroir(Path(config_path))
    )
    logger = get_run_logger()
    for item in closed:
        logger.info(
            "Closed %s as %s (%s)", item["operation_id"], item["outcome"], item["state"]
        )
    return closed
