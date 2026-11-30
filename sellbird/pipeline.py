"""The prospecting pipeline: DISCOVER → PROFILE → (people, verification).

Each stage is independently runnable and independently re-runnable. That is
the point of the design, not an accident of it: profiling can re-run without
re-buying discovery, and discovery can widen without re-profiling everyone.

What chains them is a *query*, not a hand-off. PROFILE asks the database
"which companies have I not looked at, or not looked at lately?" rather than
being handed a list by DISCOVER. So a profile run started for any reason
picks up whatever discovery left behind, a crashed run resumes by itself, and
re-observing on a schedule turns the same signal into a time series.

Segment before you enrich: enrichment cost scales with list size and
conversion does not, so profile the businesses you would actually contact,
not every row you hold.
"""

import asyncio
import logging
from datetime import datetime, timedelta, timezone
from dataclasses import dataclass, field

logger = logging.getLogger("sellbird.pipeline")

# How long a profile observation stays fresh. Re-reading a site every quarter
# is what makes "they dropped their agency" a visible event.
PROFILE_STALE_DAYS = 90


@dataclass
class PipelineReport:
    """What a full pass did, stage by stage."""

    discover: dict | None = None
    profiled_companies: int = 0
    profile_observations: int = 0
    profile_run_id: str = ""
    skipped: str = ""
    errors: list[str] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {
            "discover": self.discover,
            "profiled_companies": self.profiled_companies,
            "profile_observations": self.profile_observations,
            "profile_run_id": self.profile_run_id,
            "skipped": self.skipped,
            "errors": self.errors,
        }

    def summary_line(self) -> str:
        parts = []
        if self.discover:
            parts.append(f"{self.discover.get('new_companies', 0)} new companies")
        if self.profiled_companies:
            parts.append(f"{self.profiled_companies} profiled "
                         f"({self.profile_observations} observations)")
        return ", ".join(parts) or "nothing to do"


async def run_profile_stage(
    state,
    limit: int = 100,
    stale_days: int = PROFILE_STALE_DAYS,
    config=None,
) -> tuple[int, int, str]:
    """Profile whatever currently needs it.

    Returns (companies, observations, run_id). Free — three HTTP requests per
    business, no browser, no model call — so it is safe to run on every
    heartbeat without touching the Claude budget. ``config`` says which open
    roles count as hiring intent (``icp.hiring_signals``, else ``icp.titles``).
    """
    from sellbird.collectors.profile import profile_companies

    pending = await state.companies_needing_profile(limit=limit,
                                                    stale_days=stale_days)
    if not pending:
        return 0, 0, ""

    logger.info("profile: %d companies need a look", len(pending))
    observations, run_id = await profile_companies(state, pending, config=config)
    return len(pending), observations, run_id


async def run_prospecting(
    state,
    config,
    provider: str | None = None,
    queries=None,
    max_spend: float = 1.0,
    profile: bool = True,
    profile_limit: int = 200,
    dry_run: bool = False,
) -> PipelineReport:
    """Discover businesses, then read what their websites say about them.

    The two stages are deliberately not coupled through a list: profiling
    queries the database for what needs attention, so it also sweeps up
    anything an earlier run left unfinished.
    """
    from sellbird.collectors.discover import DEFAULT_PROVIDER, run_discovery

    report = PipelineReport()

    discovery = await run_discovery(
        state, config, provider or DEFAULT_PROVIDER, queries,
        max_spend=max_spend, dry_run=dry_run,
    )
    report.discover = discovery.as_dict()
    report.errors.extend(discovery.errors)

    if dry_run:
        report.skipped = "dry run"
        return report
    if not profile:
        report.skipped = "profiling skipped"
        return report

    # Profile runs even when discovery found nothing new: a previous run may
    # have been interrupted, and observations go stale on a schedule.
    try:
        companies, observations, run_id = await run_profile_stage(
            state, limit=profile_limit, config=config)
        report.profiled_companies = companies
        report.profile_observations = observations
        report.profile_run_id = run_id
    except Exception as e:
        logger.exception("profile stage failed")
        report.errors.append(f"profile: {e}")

    return report


AUTO_DISCOVERY_ENABLED = "youcraft_auto_discovery_enabled"
AUTO_DISCOVERY_LAST_RUN = "youcraft_auto_discovery_last_run"
AUTO_DISCOVERY_STATUS = "youcraft_auto_discovery_status"


async def run_scheduled_youcraft_discovery(state, config) -> None:
    """Use the configured target market and the free discovery provider."""
    if await state.get_setting(AUTO_DISCOVERY_ENABLED) != "on":
        return
    if await state.get_setting("discovery_paused"):
        await state.set_setting(AUTO_DISCOVERY_STATUS, "Collecte Internet en pause.")
        return
    if config.product.name.strip().casefold() != "youcraft" or not (
        config.icp.geography and config.icp.industries
    ):
        await state.set_setting(
            AUTO_DISCOVERY_STATUS,
            "Appliquez l’offre YouCraft et configurez les secteurs et les zones de recherche.",
        )
        return

    now = datetime.now(timezone.utc)
    last_run = await state.get_setting(AUTO_DISCOVERY_LAST_RUN)
    if last_run and now - datetime.fromisoformat(last_run) < timedelta(days=1):
        return

    from sellbird.collectors.discover import build_queries

    queries = build_queries(config, depth=15, limit=25)[:12]
    await state.set_setting(AUTO_DISCOVERY_LAST_RUN, now.isoformat())
    await state.set_setting(AUTO_DISCOVERY_STATUS, "Collecte Internet en cours…")
    try:
        report = await asyncio.wait_for(
            run_prospecting(state, config, "osm", queries, max_spend=0, profile_limit=25),
            timeout=300,
        )
    except Exception:
        logger.exception("YouCraft automatic discovery failed")
        await state.set_setting(AUTO_DISCOVERY_STATUS, "Collecte interrompue. Consultez le journal du moteur.")
        return
    results = report.discover or {}
    message = (
        f"{results.get('new_companies', 0)} nouvelle(s) entreprise(s), "
        f"{report.profiled_companies} site(s) analysé(s)."
    )
    if report.errors or results.get("stopped"):
        message += " Collecte partielle ou interrompue. Consultez le journal du moteur."
    await state.set_setting(AUTO_DISCOVERY_STATUS, message)
