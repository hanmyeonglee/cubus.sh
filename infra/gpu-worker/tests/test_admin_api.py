"""Tests for the isolated internal Admin API (:9090): CIDR binding, peer allowlist, Bearer auth, settings."""

from __future__ import annotations

import ipaddress
import json
from pathlib import Path

import httpx
import pytest

from app.admin_api import AdminConfig, create_admin_app, load_admin_config, resolve_bind_addr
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
            stats = stats_resp.json()
            assert stats["device"] == "cpu"
            assert "queue_depth" in stats
            assert "total_swaps" in stats
            assert "avg_latency_ms" in stats
    finally:
        await scheduler.stop()
