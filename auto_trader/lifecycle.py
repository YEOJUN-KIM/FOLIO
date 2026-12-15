"""Application startup and shutdown orchestration."""

import asyncio
from contextlib import asynccontextmanager
from datetime import datetime
from fastapi import FastAPI
from .paper_feed import PaperPriceFeed
from .settings import settings
from .quote_stream import QuoteStream
from .toss import TossApiError
from .user_connections import initialize_ownership
from .database import connect, initialize
import logging
from . import runtime, single_instance
from .services.readiness import _startup_readiness
from .services.live_order_service import reconcile_saved_real_orders
from .services.research import long_term_candidate_worker
from .services.paper_workspace_service import select_paper_account
logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(application: FastAPI):
    from . import paper_mvp_isolated
    paper_mvp_isolated.assert_safe()        # a requested isolated run that is not provably isolated never starts
    single_instance.acquire()               # PostgreSQL advisory lock BEFORE any mutating startup/worker; refusal raises
    single_instance.start_watchdog(_fence_workers)   # watches from the moment of acquisition, also during slow startup
    try:
        async with _owned_lifespan(application):
            yield
    finally:
        await single_instance.stop_watchdog()
        single_instance.release()


_background_tasks: list = []     # research/warm-up tasks created during startup; cancelled when ownership is lost


async def _fence_workers() -> None:
    """Ownership lost: stop everything that could trade or write in the background (the process stays up read-only until restarted).
    Every step is independent: one failing step never skips the others."""
    for task in list(_background_tasks):
        if not task.done():
            task.cancel()
    steps = [runtime._stop_all_paper_engines, runtime.ml_collection_worker.stop, runtime.ml_quality_worker.stop,
             runtime.ml_macro_worker.stop, runtime.ml_daily_collection_worker.stop, runtime.ml_candidate_recorder.stop, runtime.ml_decision_recorder.stop]
    for step in steps:
        try:
            await step()
        except Exception:
            logger.exception("fence step failed")


@asynccontextmanager
async def _owned_lifespan(application: FastAPI):
    stock_directory_warm_task: asyncio.Task | None = None
    virtual_time_task: asyncio.Task | None = None
    from . import paper_mvp_isolated
    long_term_candidate_task: asyncio.Task | None = None
    try:
        initialize()
        owner = initialize_ownership()
        runtime.legacy_workspace.user_id = owner
        runtime.legacy_workspace.broker.user_id = owner
        if owner is not None:
            runtime.legacy_workspace.client = runtime.connections.client(owner)
            runtime.legacy_workspace.quote_stream = QuoteStream(runtime.legacy_workspace.client, settings.toss_ws_url)
            runtime.legacy_workspace.engine.price_feed = PaperPriceFeed(runtime.legacy_workspace.client)
            runtime.workspaces.items[owner] = runtime.legacy_workspace
        single_instance.ensure_owned()
        await runtime.ml_decision_recorder.start()
        await runtime.ml_candidate_recorder.start()
        if runtime.toss_client.configured:
            readiness = await asyncio.to_thread(_startup_readiness, force=True)
            try:
                if readiness["ready"]:
                    popular_stocks, popular_prices = await asyncio.to_thread(runtime.toss_client.domestic_trading_amount_top, 10)
                    runtime.market.replace_stocks(popular_stocks, popular_prices)
                    runtime.engine.configure(interval_seconds=runtime.engine.interval_seconds, short_period=runtime.engine.short_period,
                                     long_period=runtime.engine.long_period, order_quantity=runtime.engine.order_quantity)
                    runtime.watchlist_source = "toss_daily_trading_amount"
            except (TossApiError, KeyError, ValueError, ArithmeticError) as exc:
                logger.warning("Startup Toss market warm-up failed: %s", exc)
                runtime.watchlist_source = "fallback"
            try:
                await asyncio.to_thread(reconcile_saved_real_orders)
            except (TossApiError, LookupError, ValueError, ArithmeticError) as exc:
                logger.warning("Startup real-order reconciliation failed: %s", exc)
        single_instance.ensure_owned()
        runtime.broker.initialize()
        if runtime.broker.snapshot_metadata:
            runtime.paper_state().snapshot_at = datetime.fromisoformat(runtime.broker.snapshot_metadata['snapshot_at'])
            runtime.paper_state().source_label = runtime.broker.snapshot_metadata.get('source_label')
        runtime.broker.set_risk_manager(runtime.legacy_workspace.broker.risk_manager)
        runtime.paper_state().selected_strategy = runtime._restore_paper_strategy(runtime.broker, runtime.engine)
        if owner is not None:
            with connect() as conn:
                preference = conn.execute('SELECT selected_mode FROM user_paper_preferences WHERE user_id=%s', (owner,)).fetchone()
            if preference and preference['selected_mode'] == 'EXPERIMENT':
                await select_paper_account('EXPERIMENT', None)
            for worker in (runtime.ml_collection_worker, runtime.ml_quality_worker, runtime.ml_macro_worker,
                           runtime.ml_daily_collection_worker):
                worker.client = runtime.legacy_workspace.client
        if runtime.toss_client.configured:
            async def warm_stock_directory() -> None:
                try:
                    stock_count, ranking_count = await asyncio.to_thread(
                        runtime.toss_client.warm_domestic_stock_directory
                    )
                    logger.info(
                        "Domestic stock directory cache ready: %s stocks, %s rankings",
                        stock_count, ranking_count,
                    )
                except (TossApiError, ValueError, TypeError) as exc:
                    logger.warning("Domestic stock directory warm-up failed: %s", exc)

            single_instance.ensure_owned()
            stock_directory_warm_task = asyncio.create_task(warm_stock_directory())
            _background_tasks.append(stock_directory_warm_task)
            long_term_candidate_task = asyncio.create_task(
                long_term_candidate_worker(stock_directory_warm_task)
            )
            _background_tasks.append(long_term_candidate_task)
            await runtime.ml_collection_worker.start()
            await runtime.ml_quality_worker.start()
            await runtime.ml_macro_worker.start()
        daily_worker = runtime.ml_daily_collection_worker
        if runtime.toss_client.configured or getattr(getattr(daily_worker, "client", None), "configured", False):
            # DATA-11: OFF by default. Started whenever ITS client (environment credentials OR the owner's stored connection)
            # is configured; a failure here never blocks app startup or the other workers.
            try:
                single_instance.ensure_owned()
                await daily_worker.start()
            except Exception:
                logger.exception("daily collection worker did not start")
        if paper_mvp_isolated.active():
            virtual_time_task = paper_mvp_isolated.start_virtual_time(
                lambda: _all_engines(runtime))
        yield
    finally:
        _background_tasks.clear()
        if virtual_time_task is not None:
            virtual_time_task.cancel()
        if stock_directory_warm_task is not None and not stock_directory_warm_task.done():
            stock_directory_warm_task.cancel()
        if long_term_candidate_task is not None and not long_term_candidate_task.done():
            long_term_candidate_task.cancel()
        manual_refresh_task = getattr(application.state, "long_term_manual_refresh_task", None)
        if manual_refresh_task is not None and not manual_refresh_task.done():
            manual_refresh_task.cancel()
        # Every step runs even if an earlier one fails; engines first. A failed cleanup keeps the process fenced (never trades unowned).
        async def step(awaitable):
            try:
                await awaitable
            except Exception:
                logger.exception("shutdown step failed; ownership stays fenced")
                single_instance.fence("shutdown cleanup failed")
        await step(runtime._stop_all_paper_engines())
        await step(runtime.ml_collection_worker.stop())
        await step(runtime.ml_quality_worker.stop())
        await step(runtime.ml_macro_worker.stop())
        await step(runtime.ml_daily_collection_worker.stop())
        await step(runtime.ml_candidate_recorder.stop())
        await step(runtime.ml_decision_recorder.stop())
        await step(asyncio.gather(*(state.quote_stream.close() for state in list(runtime.workspaces.items.values()) or [runtime.legacy_workspace])))


def _all_engines(runtime) -> list:
    """Every engine of every user workspace and paper session (isolated verification clock): one virtual clock is shared,
    so it must advance while ANY of them runs, not only the engine of the user who happens to be current."""
    states = [runtime.legacy_workspace, *list(runtime.workspaces.items.values())]
    engines = []
    for state in states:
        engines.append(state.engine)
        engines.extend(session[1] for session in state.sessions.values())
    return engines
