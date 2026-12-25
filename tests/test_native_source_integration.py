"""Real host playback, persisted source event and catalog; only Trakt is mocked."""

import json
import logging
import os
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import httpx
import pytest

from trakt_sync.actions import Actions
from trakt_sync.client import TraktClient
from trakt_sync.engine import Engine
from trakt_sync.policy import iso_time
from trakt_sync.preferences import Preferences
from trakt_sync.transfers import Transfers

from .conftest import Health, Store
from .test_actions import drive as drive_actions
from .test_host_contract import host as host
from .test_host_contract import seed
from .test_trakt_minutes import MinuteService
from .test_transfers import drive

pytestmark = pytest.mark.skipif(os.getenv("MOVIECLAW_HOST_QA") != "1", reason="isolated host QA")


@pytest.mark.parametrize("order", ["native_first", "export_first", "export_only", "export_merged"])
def test_real_native_source_receipt_survives_later_stop_and_export(host, monkeypatch, order):
    from movieclaw_api.services import durable_events
    from movieclaw_api.services.host_ops import HostOps
    from movieclaw_db.engine import get_database
    from movieclaw_db.models import DomainEvent, EventConsumer, WatchRecord
    from movieclaw_sdk.events import PLAYBACK_COMPLETED
    from sqlalchemy import select

    if "watch_source_ids" not in PLAYBACK_COMPLETED.payload.model_fields:
        pytest.skip("requires proposed native watch-source contract")
    app, c, login, root = host
    login(0)
    item_id = c.portal.call(seed, root / "source-media")
    clock = [datetime(2020, 1, 1, 12, 20)]
    for module in (
        "movieclaw_api.services.playback.watch",
        "movieclaw_playback.state",
        "movieclaw_api.services.playback_sync",
        "movieclaw_db.models",
    ):
        monkeypatch.setattr(module + ".utcnow", lambda: clock[0])

    async def scenario():
        async with get_database().session() as s:
            s.add_all(
                EventConsumer(
                    consumer_id=f"fixture-source:{name}", event_name=name, event_names=[name]
                )
                for name in ("playback.completed", "playback.marked_unplayed")
            )
            await s.commit()
        durable_events.reset_subscribed()
        service, native, removals = MinuteService(), [], []
        merged = order == "export_merged"
        export_first = order != "native_first"
        lose_export = order == "export_first"

        def dispatch(request):
            nonlocal lose_export
            if request.url.path == "/scrobble/stop":
                native.append(json.loads(request.content))
                service.seed({"movie": {"ids": {"tmdb": 11}}}, iso_time(now()))
                return httpx.Response(201, json={"action": "scrobble"})
            if request.url.path == "/sync/history/remove":
                removals.append(1)
                service.rows["movies"].clear()
                return httpx.Response(200, json={"deleted": {"movies": 1}})
            response = service(request)
            if request.url.path == "/sync/history" and request.method == "POST" and lose_export:
                lose_export = False
                raise httpx.ReadError("fixture export response lost", request=request)
            return response

        def now():
            return clock[0].replace(tzinfo=timezone.utc).timestamp()

        async with (
            httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://fixture") as web,
            httpx.AsyncClient(transport=httpx.MockTransport(dispatch)) as remote,
        ):

            async def report(event, position=0):
                r = await web.post(
                    "/api/v1/playback/progress",
                    json={
                        "media_item_id": item_id,
                        "event": event,
                        "position_ms": position,
                        "device_id": "fixture-source",
                    },
                )
                assert r.status_code == 200, r.text

            # Keep an actual older unwatch event undispatched until after a newer export.
            for minute, played in ((10, True), (45 if merged else 19, False)):
                clock[0] = datetime(2020, 1, 1, 12, minute, 30 if merged and not played else 0)
                marked = await web.post(
                    "/api/v1/playback/marks", json={"media_item_id": item_id, "played": played}
                )
                assert marked.status_code == 200, marked.text
            clock[0] = datetime(2020, 1, 1, 12, 20)
            await report("start")
            clock[0] = datetime(2020, 1, 1, 12, 34, 59)
            await report("progress", 570_000)
            async with get_database().session() as s:
                event = (
                    await s.execute(
                        select(DomainEvent).where(DomainEvent.name == "playback.completed")
                    )
                ).scalar_one()
                payload, event_id = event.payload, event.id
                occurred_at = event.occurred_at.isoformat() + "Z"
            source_id = payload["watch_source_ids"][0]
            assert source_id.startswith("playback:")
            store = Store()
            engine = Engine(
                store,
                TraktClient("fixture-client", "", remote),
                Health(),
                logging.getLogger("source"),
                clock=now,
            )
            await engine.set(
                0,
                "account",
                {
                    "access_token": "fixture",
                    "refresh_token": "fixture-r",
                    "expires_at": now() + 3600,
                    "generation": "source-binding",
                    "client_id": "fixture-client",
                },
                secret=True,
            )
            await engine.set(0, "report_watching", True)
            if not export_first:
                await engine.accept("completed", payload, event_id, occurred_at)
                clock[0] = datetime(2020, 1, 1, 12, 35, 1)
                await engine.drain(0)
            clock[0] = datetime(2020, 1, 1, 12, 45)
            await report("stop", 600_000)
            if merged:
                async with get_database().session() as s:
                    when = datetime(2020, 1, 1, 12, 45, 59)
                    s.add(
                        WatchRecord(
                            member_id=0,
                            media_item_id=item_id,
                            source="fixture",
                            source_id="second-same-minute-watch",
                            watched_at=when,
                            state_version=when,
                        )
                    )
                    await s.commit()
                clock[0] = datetime(2020, 1, 1, 12, 46)
            # Use the actual granted HostOps gateway, without the HTTP fixture login override.
            app.dependency_overrides.clear()
            ops = HostOps(app)
            ops.configure("fixture-source", grants=["playback.sync.catalog"])
            cleanup = []
            ctx = SimpleNamespace(
                entry_id="fixture-source",
                third_party=True,
                permissions=("playback.sync.catalog",),
                effect=lambda fn, **kw: cleanup.append(fn),
            )
            gateway = await ops.client(ctx)
            try:
                catalog = await gateway.call("playback.sync.catalog", {"member_id": 0})
                unit = catalog["items"][0]
                assert unit["watches"][0]["id"] == source_id
                assert unit["watches"][0]["watched_at"].startswith("2020-01-01T12:45:00")
                restored = Engine(store, engine.client, engine.health, engine.log, clock=now)
                transfers = Transfers(restored, gateway)
                task = await drive(transfers, await transfers.create(0, "export"), "ready")
                assert task["total"] == int(export_first) + int(merged)
                await transfers.confirm(0, task["id"], task["preview_token"])
                if order == "export_first":
                    await transfers.step(task["id"], 0)
                    restored = Engine(store, engine.client, engine.health, engine.log, clock=now)
                    await restored.accept("completed", payload, event_id, occurred_at)
                    await restored.drain(0)
                    transfers = Transfers(restored, gateway)
                    clock[0] = datetime(2020, 1, 1, 12, 50)
                done = await drive(
                    transfers, task, "complete_with_errors" if merged else "complete"
                )
                if merged:
                    assert done["done"] == 1 and done["skipped"] == 1
                assert len(native) == int(not export_first)
                assert len(service.posts) == int(export_first)
                assert service.rows["movies"][0]["watched_at"] == (
                    "2020-01-01T12:45:00Z" if export_first else "2020-01-01T12:35:00Z"
                )
                assert not await restored.source_delivery(
                    2, "source-binding", {"movie": {"ids": {"tmdb": 11}}}, source_id
                )
                assert not await restored.source_delivery(
                    0, "another-binding", {"movie": {"ids": {"tmdb": 11}}}, source_id
                )
                async with get_database().session() as s:
                    unwatch = (
                        await s.execute(
                            select(DomainEvent).where(
                                DomainEvent.name == "playback.marked_unplayed"
                            )
                        )
                    ).scalar_one()
                    unwatch_payload, unwatch_id = unwatch.payload, unwatch.id
                    unwatch_at = unwatch.occurred_at.isoformat() + "Z"
                assert unwatch_at.startswith(
                    "2020-01-01T12:45:30" if merged else "2020-01-01T12:19:00"
                )
                await restored.set(0, "profile", Preferences(manual_unwatched=True).model_dump())
                actions = Actions(restored)
                await actions.automatic("marked_unplayed", unwatch_payload, unwatch_id, unwatch_at)
                removal = list((await store.scopes("task", entity="transfer")).values())[-1]
                result = await drive_actions(actions, 0, removal["id"], "complete")
                assert result["skipped"] == 1 and not removals
                assert len(service.rows["movies"]) == 1
            finally:
                for fn in cleanup:
                    fn()
        durable_events.reset_subscribed()

    c.portal.call(scenario)


def test_real_rewatch_of_an_imported_title_is_sent_once(host, monkeypatch):
    # 2026-12-25: old Trakt viewings were imported first, so MovieClaw already had the title as
    # watched and its next complete viewing carried no completion.
    from movieclaw_api.services import durable_events
    from movieclaw_api.services.host_ops import HostOps
    from movieclaw_api.settings import PlaybackPolicySetting, get_setting_store
    from movieclaw_db.engine import get_database
    from movieclaw_db.models import DomainEvent, EventConsumer
    from sqlalchemy import select

    app, c, login, root = host
    login(0)
    item_id = c.portal.call(seed, root / "source-media")
    clock = [datetime(2020, 1, 1, 12, 0)]
    for module in (
        "movieclaw_api.services.playback.watch",
        "movieclaw_playback.state",
        "movieclaw_api.services.playback_sync",
        "movieclaw_db.models",
    ):
        monkeypatch.setattr(module + ".utcnow", lambda: clock[0])
    custom_rule = "played_threshold_percent" in PlaybackPolicySetting.model_fields

    def now():
        return clock[0].replace(tzinfo=timezone.utc).timestamp()

    async def scenario():
        names = [f"playback.{kind}" for kind in ("started", "stopped", "completed")]
        async with get_database().session() as s:
            s.add_all(
                EventConsumer(consumer_id=f"fixture:{name}", event_name=name, event_names=[name])
                for name in names
            )
            await s.commit()
        durable_events.reset_subscribed()
        if custom_rule:
            await get_setting_store().set(PlaybackPolicySetting(played_threshold_percent=95))
        service, cleanup, seen = MinuteService(), [], set()
        grants = ("playback.sync.catalog", "playback.sync.import")
        async with (
            httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://fixture") as web,
            httpx.AsyncClient(transport=httpx.MockTransport(service)) as remote,
        ):
            ops = HostOps(app)
            ops.configure("fixture-source", grants=list(grants))
            gateway = await ops.client(
                SimpleNamespace(
                    entry_id="fixture-source",
                    third_party=True,
                    permissions=grants,
                    effect=lambda fn, **kw: cleanup.append(fn),
                )
            )

            async def catalog(query):
                # The gateway uses its own grant, not the HTTP fixture's login override.
                override = dict(app.dependency_overrides)
                app.dependency_overrides.clear()
                try:
                    return await gateway.call("playback.sync.catalog", query)
                finally:
                    app.dependency_overrides.update(override)

            engine = Engine(
                Store(),
                TraktClient("fixture-client", "", remote),
                Health(),
                logging.getLogger("rewatch"),
                clock=now,
                catalog=catalog,
            )
            account = {
                "access_token": "fixture",
                "refresh_token": "fixture-r",
                "expires_at": now() + 10**7,
                "generation": "rewatch-binding",
                "client_id": "fixture-client",
            }
            await engine.set(0, "account", account, secret=True)

            async def watch(until, *, via=None):
                """Play to a position in seconds, then stop and deliver every new event."""
                via = until // 2 if via is None else via
                clock[0] += timedelta(hours=4)
                for event, position in (("start", 0), ("progress", via), ("stop", until)):
                    clock[0] += timedelta(seconds=max(via, until - via) if event != "start" else 1)
                    r = await web.post(
                        "/api/v1/playback/progress",
                        json={
                            "media_item_id": item_id,
                            "event": event,
                            "position_ms": position * 1000,
                            "device_id": "fixture-source",
                        },
                    )
                    assert r.status_code == 200, r.text
                async with get_database().session() as s:
                    rows = (
                        await s.execute(select(DomainEvent).order_by(DomainEvent.seq))
                    ).scalars()
                    events = [r for r in rows if r.name in names and r.id not in seen]
                for row in events * 2:  # At-least-once delivery.
                    seen.add(row.id)
                    kind = row.name.split(".")[1]
                    await engine.accept(
                        kind, row.payload, row.id, row.occurred_at.isoformat() + "Z"
                    )
                    await engine.drain(0)
                clock[0] += timedelta(seconds=5)
                await engine.drain(0)
                return [row.name for row in events], len(service.posts)

            try:
                app_overrides = dict(app.dependency_overrides)
                app.dependency_overrides.clear()
                imported = await gateway.call(
                    "playback.sync.import",
                    {
                        "member_id": 0,
                        "records": [
                            {
                                "media_item_id": item_id,
                                "kind": "movie",
                                "tmdb_id": 11,
                                "season": 0,
                                "episode": 0,
                                "source_id": "fixture-2018",
                                "watched_at": "2018-12-23T06:46:00Z",
                                "expected_updated_at": None,
                            }
                        ],
                    },
                )
                app.dependency_overrides.update(app_overrides)
                assert imported["outcomes"][0]["status"] == "applied"
                only_stop = ["playback.started", "playback.stopped"]
                assert await watch(600) == (only_stop, 1)
                assert await watch(300) == (only_stop, 1)
                assert await watch(20) == (only_stop, 1)
                if custom_rule:
                    assert await watch(558) == (only_stop, 1)  # 93% under a 95% rule
                    # 93%, then back to the start before stopping: the host logs where it ended.
                    assert await watch(5, via=558) == (only_stop, 1)
                assert await watch(590) == (only_stop, 2)
            finally:
                for fn in cleanup:
                    fn()
        durable_events.reset_subscribed()

    c.portal.call(scenario)
