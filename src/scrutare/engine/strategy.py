"""Dispatch supported review strategies before touching capture or runtime state."""

from pathlib import Path

from scrutare.config import ReviewConfig
from scrutare.engine.artifact_check import apply_artifact_check
from scrutare.engine.debate import run_debate
from scrutare.engine.iterative import run_iterative
from scrutare.engine.panel import PanelResult, run_panel
from scrutare.engine.session_models import NareRuntime


class StrategyNotImplementedError(NotImplementedError):
    """The selected strategy has no execution implementation in this release."""


async def _run_strategy(run_dir: Path, config: ReviewConfig, *,
                        runtime: NareRuntime) -> PanelResult:
    if config.strategy == "debate":
        return await run_debate(run_dir, config, runtime=runtime)
    if config.strategy == "iterative":
        return await run_iterative(run_dir, config, runtime=runtime)
    if config.strategy != "panel":
        raise StrategyNotImplementedError(f"Strategy {config.strategy!r} is not yet implemented.")
    # A persona that did not finish leaves a marked, never-approving review of the rest.
    return await run_panel(run_dir, config, runtime=runtime, partial_coverage=True)


async def run_review(run_dir: Path, config: ReviewConfig, *, runtime: NareRuntime) -> PanelResult:
    """Dispatch the selected executable review strategy.

    The deterministic artifact check's findings join whatever verdict the strategy derived.
    """
    return apply_artifact_check(await _run_strategy(run_dir, config, runtime=runtime), config)
