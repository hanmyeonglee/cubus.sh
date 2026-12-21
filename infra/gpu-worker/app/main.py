"""Unified entrypoint wiring ModelRegistry, GpuScheduler, inference API (:8080), and Admin API (:9090)."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
import logging
import signal
import sys

import uvicorn

from app.admin_api import (
    AdminConfig,
    _parse_cidr,
    create_admin_app,
    load_admin_config,
    resolve_bind_addr,
)
from app.api import create_inference_app
from app.config import RuntimeSettingsStore, Settings
from app.models import ModelRegistry, build_default_registry
from app.queue import GpuScheduler

_logger = logging.getLogger(__name__)


class _ManagedServer(uvicorn.Server):
    """Uvicorn server that delegates OS signal handling to the coordinated runner."""

    @contextmanager
    def capture_signals(self) -> Iterator[None]:
        yield


@dataclass
class WorkerRuntime:
    """Wired application dependency graph managed across startup and graceful shutdown."""

    settings: Settings
    admin_config: AdminConfig
    settings_store: RuntimeSettingsStore
    registry: ModelRegistry
    scheduler: GpuScheduler


def build_runtime(
    *,
    settings: Settings | None = None,
    admin_config: AdminConfig | None = None,
    registry: ModelRegistry | None = None,
) -> WorkerRuntime:
    resolved_settings = settings or Settings.from_env()
    resolved_admin = admin_config if admin_config is not None else load_admin_config(settings=resolved_settings)
    settings_store = RuntimeSettingsStore(
        initial=resolved_settings.initial_runtime_settings(),
        persist_path=resolved_settings.runtime_settings_path,
    )
    resolved_registry = registry if registry is not None else build_default_registry(resolved_settings)
    scheduler = GpuScheduler(
        registry=resolved_registry,
        settings_store=settings_store,
        default_timeout_seconds=resolved_settings.default_request_timeout_seconds,
    )
    return WorkerRuntime(
        settings=resolved_settings,
        admin_config=resolved_admin,
        settings_store=settings_store,
        registry=resolved_registry,
        scheduler=scheduler,
    )


def build_servers(
    runtime: WorkerRuntime,
    *,
    inference_host: str | None = None,
    admin_host: str | None = None,
    interface_ips: Sequence[object] | None = None,
) -> list[_ManagedServer]:
    """Construct the internal inference server (:8080) and optional internal Admin API server (:9090)."""
    if inference_host is not None:
        resolved_inf_host = inference_host
    elif runtime.settings.bind_cidr:
        inf_cidr = _parse_cidr(runtime.settings.bind_cidr, "BIND_CIDR")
        resolved_inf_host, _ = resolve_bind_addr(
            inf_cidr,
            runtime.settings.port,
            interface_ips=interface_ips,  # type: ignore[arg-type]
            inference_port=-1,
        )
    else:
        resolved_inf_host = runtime.settings.host

    inference_app = create_inference_app(runtime.scheduler)
    inference_cfg = uvicorn.Config(
        inference_app,
        host=resolved_inf_host,
        port=runtime.settings.port,
        proxy_headers=False,
        forwarded_allow_ips=[],
        server_header=False,
        ws="none",
        limit_concurrency=128,
        timeout_keep_alive=120,
        timeout_graceful_shutdown=10,
    )
    servers: list[_ManagedServer] = [_ManagedServer(inference_cfg)]

    if runtime.admin_config.enabled:
        if admin_host is not None:
            resolved_host, resolved_port = admin_host, runtime.admin_config.port
        else:
            resolved_host, resolved_port = resolve_bind_addr(
                runtime.admin_config.bind_cidr,
                runtime.admin_config.port,
                interface_ips=interface_ips,  # type: ignore[arg-type]
                inference_port=runtime.settings.port,
            )
        admin_app = create_admin_app(
            scheduler=runtime.scheduler,
            settings_store=runtime.settings_store,
            config=runtime.admin_config,
        )
        admin_cfg = uvicorn.Config(
            admin_app,
            host=resolved_host,
            port=resolved_port,
            # Never trust X-Forwarded-For / X-Real-IP on the internal Admin API.
            proxy_headers=False,
            forwarded_allow_ips=[],
            server_header=False,
            ws="none",
            http="h11",
            h11_max_incomplete_event_size=16 << 10,
            limit_concurrency=32,
            timeout_keep_alive=60,
            timeout_graceful_shutdown=10,
        )
        servers.append(_ManagedServer(admin_cfg))

    return servers


async def serve_servers(
    servers: Sequence[_ManagedServer],
    *,
    on_shutdown_signal: Callable[[], None] | None = None,
) -> None:
    """Run one or more Uvicorn servers concurrently with coordinated signal shutdown."""
    if not servers:
        return

    loop = asyncio.get_running_loop()
    signal_seen = False

    def handle_signal(sig: int) -> None:
        nonlocal signal_seen
        if not signal_seen and on_shutdown_signal is not None:
            try:
                on_shutdown_signal()
            except Exception:
                _logger.exception("Error inside shutdown signal hook")
        for srv in servers:
            if signal_seen and sig == signal.SIGINT:
                srv.force_exit = True
            else:
                srv.should_exit = True
        signal_seen = True

    installed_loop_signals: list[int] = []
    previous_handlers: dict[int, object] = {}
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, handle_signal, sig)
            installed_loop_signals.append(sig)
        except NotImplementedError:
            previous_handlers[sig] = signal.signal(sig, lambda s, _f: handle_signal(s))

    tasks: list[asyncio.Task[BaseException | None]] = []

    async def _run_one(srv: _ManagedServer) -> BaseException | None:
        try:
            await srv.serve()
            return None
        except SystemExit as exc:
            return exc

    try:
        tasks = [asyncio.create_task(_run_one(srv), name=f"uvicorn-{srv.config.port}") for srv in servers]
        _done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for srv in servers:
            srv.should_exit = True
        if pending:
            _, timed_out = await asyncio.wait(pending, timeout=12.0)
            for task in timed_out:
                task.cancel()
            if timed_out:
                await asyncio.gather(*timed_out, return_exceptions=True)

        for task in tasks:
            if task.cancelled():
                continue
            exc = task.exception()
            if exc is not None:
                raise exc
            returned_exc = task.result()
            if returned_exc is not None:
                raise returned_exc
    except BaseException:
        for srv in servers:
            srv.should_exit = True
        still_running = [task for task in tasks if not task.done()]
        if still_running:
            _, timed_out = await asyncio.wait(still_running, timeout=5.0)
            for task in timed_out:
                task.cancel()
            if timed_out:
                await asyncio.gather(*timed_out, return_exceptions=True)
        raise
    finally:
        for sig in installed_loop_signals:
            loop.remove_signal_handler(sig)
        for sig, prev in previous_handlers.items():
            signal.signal(sig, prev)  # type: ignore[arg-type]


async def run_runtime(runtime: WorkerRuntime, servers: Sequence[_ManagedServer]) -> None:
    """Start the GPU scheduler, serve inference + optional Admin API, and unload cleanly on exit."""
    await runtime.scheduler.start()
    try:
        await serve_servers(servers, on_shutdown_signal=runtime.scheduler.begin_drain)
    finally:
        await runtime.scheduler.stop()


def main() -> None:
    """CLI entrypoint invoked by ``python -m app``."""
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    try:
        runtime = build_runtime()
        servers = build_servers(runtime)
    except Exception as exc:
        _logger.error("Configuration error: %s", exc)
        sys.exit(1)

    rt_cfg = runtime.settings_store.snapshot()
    _logger.info(
        "GPU Worker inference API configured: bind=%s:%d device=%s cooldown=%ds idle=%ds max_queue=%d",
        servers[0].config.host,
        servers[0].config.port,
        rt_cfg.device,
        rt_cfg.high_cooldown_seconds,
        rt_cfg.idle_timeout_seconds,
        rt_cfg.max_queue_size,
    )
    if runtime.admin_config.enabled and len(servers) > 1:
        _logger.info(
            "Internal Admin API configured: bind=%s:%d allow_cidr=%s token=%s",
            servers[1].config.host,
            servers[1].config.port,
            runtime.admin_config.allow_cidr,
            "required" if bool(runtime.admin_config.token) else "none",
        )
    else:
        _logger.info("Internal Admin API disabled (ADMIN_BIND_CIDR not set)")

    asyncio.run(run_runtime(runtime, servers))


if __name__ == "__main__":
    main()
