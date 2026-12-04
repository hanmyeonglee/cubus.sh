"""Tests for the isolated internal Admin API (:9090): CIDR binding, peer allowlist, Bearer auth, settings."""

from __future__ import annotations

import ipaddress
import json
from pathlib import Path

import httpx
import pytest

from app.admin_api import AdminConfig, _build_admin_stats, create_admin_app, load_admin_config, resolve_bind_addr
from app.config import RuntimeSettings, RuntimeSettingsStore, Settings
from app.main import build_runtime, build_servers
from app.queue import GpuScheduler
from tests.fakes import build_fake_registry


def test_load_admin_config_validation() -> None:
    # Disabled when ADMIN_BIND_CIDR is unset
    cfg = load_admin_config({})
    assert not cfg.enabled

    # Single-host /32 allowed without token
    cfg = load_admin_config({"ADMIN_BIND_CIDR": "172.31.0.0/24", "ADMIN_ALLOW_CIDR": "172.31.0.2/32"})
    assert cfg.enabled
    assert cfg.port == 9090

    # Subnet allow CIDR requires token
    with pytest.raises(ValueError, match="ADMIN_API_TOKEN is required"):
        load_admin_config({"ADMIN_BIND_CIDR": "172.31.0.0/24", "ADMIN_ALLOW_CIDR": "172.31.0.0/24"})

    # Rejects /0 catch-all
    with pytest.raises(ValueError, match="/0"):
        load_admin_config({"ADMIN_BIND_CIDR": "0.0.0.0/0", "ADMIN_ALLOW_CIDR": "172.31.0.2/32"})

    # Rejects same port as inference API
    with pytest.raises(ValueError, match="must differ"):
        load_admin_config(
            {"PORT": "8080", "ADMIN_PORT": "8080", "ADMIN_BIND_CIDR": "172.31.0.0/24", "ADMIN_ALLOW_CIDR": "172.31.0.2/32"}
        )

    # Rejects short/placeholder token
    with pytest.raises(ValueError, match="placeholder"):
        load_admin_config(
            {
                "ADMIN_BIND_CIDR": "172.31.0.0/24",
                "ADMIN_ALLOW_CIDR": "172.31.0.0/24",
                "ADMIN_API_TOKEN": "replace-with-real-secret",
            }
        )


def test_resolve_bind_addr_and_build_servers_proxy_headers_disabled() -> None:
    bind_cidr = ipaddress.ip_network("172.31.0.0/24")
    host, port = resolve_bind_addr(
        bind_cidr,
        9090,
        interface_ips=[ipaddress.ip_address("127.0.0.1"), ipaddress.ip_address("172.31.0.15")],
    )
    assert (host, port) == ("172.31.0.15", 9090)

    with pytest.raises(RuntimeError, match="No local interface IP"):
        resolve_bind_addr(bind_cidr, 9090, interface_ips=[ipaddress.ip_address("10.0.0.5")])

    registry, _ = build_fake_registry()
    settings = Settings(
        bind_cidr="172.30.10.0/24",
        admin_bind_cidr="172.31.0.0/24",
        admin_allow_cidr="172.31.0.2/32",
        admin_api_token="top-secret-token-value-1234",
        runtime_settings_path=None,
    )
    # Settings.__repr__ must never expose admin_api_token.
    assert "top-secret-token-value-1234" not in repr(settings)

    runtime = build_runtime(settings=settings, registry=registry)
    servers = build_servers(
        runtime,
        interface_ips=[ipaddress.ip_address("172.30.10.5"), ipaddress.ip_address("172.31.0.20")],
    )
    assert len(servers) == 2
    assert servers[0].config.host == "172.30.10.5"
    assert servers[0].config.port == 8080
    assert servers[1].config.host == "172.31.0.20"
    assert servers[1].config.port == 9090
    assert servers[1].config.proxy_headers is False
    assert servers[1].config.forwarded_allow_ips == []


async def test_admin_api_cidr_guard_token_settings_persistence_and_stats(tmp_path: Path) -> None:
    persist_file = tmp_path / "runtime_settings.json"
    registry, _ = build_fake_registry()
    store = RuntimeSettingsStore(RuntimeSettings(), persist_path=persist_file)
    scheduler = GpuScheduler(registry=registry, settings_store=store)
    await scheduler.start()

    config = AdminConfig(
        bind_cidr=ipaddress.ip_network("172.31.0.0/24"),
        allow_cidr=ipaddress.ip_network("172.31.0.2/32"),
        token="super-secret-admin-token-1234",
        port=9090,
        inference_port=8080,
    )
    admin_app = create_admin_app(scheduler=scheduler, settings_store=store, config=config)

    try:
        # Peer outside ADMIN_ALLOW_CIDR -> 403 even with valid token & spoofed X-Forwarded-For!
        denied_transport = httpx.ASGITransport(app=admin_app, client=("172.31.0.99", 54321))
        async with httpx.AsyncClient(transport=denied_transport, base_url="http://admin:9090") as client:
            r = await client.get(
                "/admin/v1/manifest",
                headers={
                    "Authorization": "Bearer super-secret-admin-token-1234",
                    "X-Forwarded-For": "172.31.0.2",
                },
            )
            assert r.status_code == 403

        # Peer inside ADMIN_ALLOW_CIDR without token -> 401
        allowed_transport = httpx.ASGITransport(app=admin_app, client=("172.31.0.2", 54321))
        async with httpx.AsyncClient(transport=allowed_transport, base_url="http://admin:9090") as client:
            r = await client.get("/admin/v1/settings")
            assert r.status_code == 401

            auth = {"Authorization": "Bearer super-secret-admin-token-1234"}

            # Manifest schema check
            r = await client.get("/admin/v1/manifest", headers=auth)
            assert r.status_code == 200
            assert r.headers.get("cache-control") == "no-store"
            assert r.headers.get("x-content-type-options") == "nosniff"
            manifest = r.json()
            assert manifest["service"] == "gpu-worker"
            assert manifest["capabilities"] == ["settings", "stats"]
            assert manifest["endpoints"]["stats"] == "GET /admin/v1/stats"
            schema_keys = [item["key"] for item in manifest["settings_schema"]]
            assert schema_keys == ["high_cooldown_seconds", "idle_timeout_seconds", "device", "max_queue_size"]

            # Flat GET /admin/v1/settings
            r = await client.get("/admin/v1/settings", headers=auth)
            assert r.status_code == 200
            assert r.json() == {
                "high_cooldown_seconds": 8,
                "idle_timeout_seconds": 180,
                "device": "cuda",
                "max_queue_size": 64,
            }

            # Valid PATCH + atomic persistence
            r = await client.patch(
                "/admin/v1/settings",
                headers=auth,
                json={"high_cooldown_seconds": 15, "idle_timeout_seconds": 600, "device": "cpu", "max_queue_size": 32},
            )
            assert r.status_code == 200
            assert r.json() == {
                "high_cooldown_seconds": 15,
                "idle_timeout_seconds": 600,
                "device": "cpu",
                "max_queue_size": 32,
            }
            assert json.loads(persist_file.read_text(encoding="utf-8"))["device"] == "cpu"

            # Reloading RuntimeSettingsStore picks up persisted file!
            reloaded = RuntimeSettingsStore(RuntimeSettings(), persist_path=persist_file)
            assert reloaded.snapshot().to_flat_dict() == r.json()

            # Strict validation rejections
            assert (await client.patch("/admin/v1/settings", headers=auth, json={})).status_code == 422
            assert (await client.patch("/admin/v1/settings", headers=auth, json={"unknown": 1})).status_code == 422
            assert (await client.patch("/admin/v1/settings", headers=auth, json={"high_cooldown_seconds": True})).status_code == 422
            assert (await client.patch("/admin/v1/settings", headers=auth, json={"high_cooldown_seconds": 61})).status_code == 422
            assert (await client.patch("/admin/v1/settings", headers=auth, json={"idle_timeout_seconds": 3601})).status_code == 422
            assert (await client.patch("/admin/v1/settings", headers=auth, json={"device": "rocm"})).status_code == 422
            assert (await client.patch("/admin/v1/settings", headers=auth, json={"max_queue_size": 4})).status_code == 422

            # Duplicate JSON key rejected with 400
            dup_resp = await client.patch(
                "/admin/v1/settings",
                headers={**auth, "Content-Type": "application/json"},
                content=b'{"device":"cpu","device":"cuda"}',
            )
            assert dup_resp.status_code == 400

            # Body > 16 KiB rejected with 413
            big_resp = await client.patch(
                "/admin/v1/settings",
                headers={**auth, "Content-Type": "application/json"},
                content=b'{"device":"' + (b"x" * 17_000) + b'"}',
            )
            assert big_resp.status_code == 413

            # GET /admin/v1/stats
            stats_resp = await client.get("/admin/v1/stats", headers=auth)
            assert stats_resp.status_code == 200
            assert "super-secret-admin-token-1234" not in stats_resp.text
            stats = stats_resp.json()
            assert stats["device"] == "cpu"
            assert "queue_depth" in stats
            assert "total_swaps" in stats
            assert "avg_latency_ms" in stats
            assert stats["summary"] == "device: cpu · loaded: none · queue: 0/32"
            assert stats["progress"] == [
                {
                    "label": "Queue Capacity",
                    "current": 0,
                    "total": 32,
                    "detail": "high=0, normal=0, low=0",
                }
            ]
            metrics_by_label = {item["label"]: item["value"] for item in stats["metrics"]}
            assert metrics_by_label["Device"] == "cpu"
            assert metrics_by_label["Loaded Model"] == "none"
            assert metrics_by_label["Active Job"] == "idle"
            assert metrics_by_label["Total Requests"] == "0"
            assert metrics_by_label["Total Swaps"] == "0"
            assert metrics_by_label["Cooldown Remaining"] == "0.0s"
            for model_id in (
                "bge-m3",
                "siglip2",
                "clap",
                "amber-150m",
                "bge-m3-zeroshot-v2.0",
                "qwen2.5-1.5b",
            ):
                assert metrics_by_label[model_id] == "0 req · —"
    finally:
        await scheduler.stop()


async def test_admin_stats_live_telemetry_and_edge_cases() -> None:
    registry, _ = build_fake_registry()
    store = RuntimeSettingsStore(RuntimeSettings(device="cuda", max_queue_size=16, high_cooldown_seconds=10))
    scheduler = GpuScheduler(registry=registry, settings_store=store)
    await scheduler.start()

    config = AdminConfig(
        bind_cidr=ipaddress.ip_network("172.31.0.0/24"),
        allow_cidr=ipaddress.ip_network("172.31.0.2/32"),
        token="another-secret-admin-token-9999",
        port=9090,
        inference_port=8080,
    )
    admin_app = create_admin_app(scheduler=scheduler, settings_store=store, config=config)

    try:
        # Execute jobs across two models to populate requests, swaps, cooldown, and per-model latency.
        await scheduler.submit(
            model_id="bge-m3",
            operation="embed_text",
            payload={"texts": ["hello"]},
            priority="normal",
        )
        await scheduler.submit(
            model_id="siglip2",
            operation="embed_image_text",
            payload={"texts": ["pixel art"]},
            priority="high",
        )

        transport = httpx.ASGITransport(app=admin_app, client=("172.31.0.2", 54321))
        async with httpx.AsyncClient(transport=transport, base_url="http://admin:9090") as client:
            resp = await client.get(
                "/admin/v1/stats",
                headers={"Authorization": "Bearer another-secret-admin-token-9999"},
            )
            assert resp.status_code == 200
            assert "another-secret-admin-token-9999" not in resp.text
            stats = resp.json()

            # Backward compatibility check for all legacy top-level keys.
            for legacy_key in (
                "device",
                "loaded_model",
                "loaded_device",
                "active_job",
                "queue_depth",
                "max_queue_size",
                "high_cooldown_seconds",
                "cooldown_remaining_seconds",
                "idle_timeout_seconds",
                "total_requests",
                "total_swaps",
                "avg_latency_ms",
                "models",
                "last_error",
            ):
                assert legacy_key in stats

            assert stats["loaded_model"] == "siglip2"
            assert stats["total_requests"] == 2
            assert stats["total_swaps"] == 1
            assert stats["summary"] == "device: cuda · loaded: siglip2 · queue: 0/16"
            assert stats["progress"] == [
                {
                    "label": "Queue Capacity",
                    "current": 0,
                    "total": 16,
                    "detail": "high=0, normal=0, low=0",
                }
            ]

            metrics_by_label = {item["label"]: item["value"] for item in stats["metrics"]}
            assert metrics_by_label["Device"] == "cuda"
            assert metrics_by_label["Loaded Model"] == "siglip2 (cuda)"
            assert metrics_by_label["Active Job"] == "idle"
            assert metrics_by_label["Total Requests"] == "2"
            assert metrics_by_label["Total Swaps"] == "1"
            assert metrics_by_label["Cooldown Remaining"].endswith("s")
            assert metrics_by_label["bge-m3"].startswith("1 req · ")
            assert metrics_by_label["siglip2"].startswith("1 req · ")
            assert metrics_by_label["clap"] == "0 req · —"
    finally:
        await scheduler.stop()

    # Defensive edge cases: empty snapshot, zero max_queue_size, NaN/Inf/bool/negative values, active job, error counts.
    empty = _build_admin_stats({})
    assert empty["summary"] == "device: unknown · loaded: none · queue: 0/0"
    assert empty["progress"] == [
        {"label": "Queue Capacity", "current": 0, "total": 0, "detail": "high=0, normal=0, low=0"}
    ]
    json.dumps(empty, allow_nan=False)

    edge = _build_admin_stats(
        {
            "device": "cuda",
            "loaded_model": "bge-m3",
            "loaded_device": None,
            "active_job": {
                "id": "abc123",
                "model": "bge-m3",
                "operation": "embed_text",
                "priority": "high",
                "elapsed_ms": 42.6,
            },
            "queue_depth": {"high": 2, "normal": 1, "low": -3, "total": 3},
            "max_queue_size": 0,
            "total_requests": True,
            "total_swaps": -4,
            "cooldown_remaining_seconds": float("nan"),
            "models": {
                "bge-m3": {"requests": 3, "errors": 1, "avg_latency_ms": 12.34},
                "clap": {"requests": 0, "errors": 2, "avg_latency_ms": float("inf")},
                "siglip2": None,
            },
        }
    )
    json.dumps(edge, allow_nan=False)
    assert edge["cooldown_remaining_seconds"] is None
    assert edge["models"]["clap"]["avg_latency_ms"] is None
    assert edge["models"]["bge-m3"]["avg_latency_ms"] == 12.34
    assert edge["summary"] == "device: cuda · active: bge-m3/embed_text · queue: 3/0"
    assert edge["progress"] == [
        {"label": "Queue Capacity", "current": 3, "total": 0, "detail": "high=2, normal=1, low=0"}
    ]
    edge_metrics = {item["label"]: item["value"] for item in edge["metrics"]}
    assert edge_metrics["Loaded Model"] == "bge-m3"
    assert edge_metrics["Active Job"] == "bge-m3/embed_text (high, 43ms)"
    assert edge_metrics["Total Requests"] == "0"
    assert edge_metrics["Total Swaps"] == "0"
    assert edge_metrics["Cooldown Remaining"] == "0.0s"
    assert edge_metrics["bge-m3"] == "3 req (1 err) · 12.3 ms avg"
    assert edge_metrics["clap"] == "0 req (2 err)"
    assert edge_metrics["siglip2"] == "0 req · —"
