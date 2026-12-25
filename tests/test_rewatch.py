"""A finished rewatch reaches Trakt once; see docs/sync-rules.zh-CN.md."""

import json

import httpx
import pytest
from movieclaw_sdk.ops import OpsError

from trakt_sync.engine import Engine
from trakt_sync.policy import iso_time


class Catalog:
    """MovieClaw's finished viewings, looked up the way the host pages its catalog."""

    def __init__(self):
        self.watches, self.calls, self.down = {}, 0, False
        self.position = 0

    def finish(self, event, when, *source_ids):
        unit = event["unit"] or {"season": 0, "episode": 0}
        key = (event["media"]["id"], unit["season"], unit["episode"])
        self.watches.setdefault(key, []).append(
            {
                "id": source_ids[0],
                "source_ids": list(source_ids),
                "watched_at": when,
                "basis": "playback",
            }
        )

    async def __call__(self, query):
        self.calls += 1
        if self.down:
            raise OpsError(503, "UNAVAILABLE", "fixture outage")
        after = tuple(map(int, query["cursor"].split(":")))
        found = sorted(key for key in self.watches if key > after)[: query["limit"]]
        return {
            "items": [
                {
                    "media": {"id": key[0]},
                    "season": key[1],
                    "episode": key[2],
                    "played": True,
                    "position_ms": self.position,
                    "watches": self.watches[key],
                }
                for key in found
            ],
            "next_cursor": None,
        }


@pytest.fixture
async def rewatch(harness, event):
    async def make(*, report_watching=False, kind="movie"):
        engine, store, clock, requests = await harness(
            lambda r: httpx.Response(204) if r.url.path == "/users/me/watching" else None,
            report_watching=report_watching,
        )
        account = await engine.get(0, "account")
        await engine.set(0, "account", {**account, "expires_at": clock[0] + 10**7}, secret=True)
        engine.catalog = Catalog()
        item = {**event, "played": True, "completed": False, "duration_ms": 6_173_000}
        if kind == "episode":
            item["media"] = {"id": 9, "kind": "tv", "tmdb_id": 33}
            item["unit"] = {"season": 2, "episode": 1}
        # A different title right after this one in the catalog must never stand in for it.
        engine.catalog.finish(
            {"media": {"id": 10}, "unit": None}, iso_time(clock[0]), "playback:other"
        )
        return engine, store, clock, requests, item

    return make


async def deliver(engine, store, clock):
    for _ in range(4):
        await engine.deliver_ready(await store.scopes("delivery", entity="member"))
        clock[0] += 1


def watched(requests):
    return [
        r
        for r in requests
        if r.method == "POST"
        and (
            r.url.path == "/sync/history"
            or (r.url.path == "/scrobble/stop" and json.loads(r.content)["progress"] > 80)
        )
    ]


def tick(clock, seconds):
    clock[0] += seconds
    return iso_time(clock[0])


@pytest.mark.parametrize("report_watching", [True, False])
@pytest.mark.parametrize("kind", ["movie", "episode"])
async def test_finished_rewatch_is_recorded_once(rewatch, kind, report_watching):
    # 2026-12-25: a title already marked watched played to the end. MovieClaw logged the
    # viewing, sent no completion, and Trakt never got it.
    engine, store, clock, requests, event = await rewatch(
        kind=kind, report_watching=report_watching
    )
    for number in (1, 2):
        source = f"playback:{number}"
        await engine.accept(
            "started", {**event, "position_ms": 0}, f"start-{number}", tick(clock, 60)
        )
        await deliver(engine, store, clock)
        when = tick(clock, 4700)
        engine.catalog.finish(event, when, source)
        stop = {**event, "position_ms": 0, "watch_source_ids": [source]}
        await engine.accept("stopped", stop, f"stop-{number}", when)
        await engine.accept("stopped", stop, f"stop-{number}", when)
        await deliver(engine, store, clock)
        # The host may redeliver the same viewing under another event.
        await engine.accept("stopped", stop, f"again-{number}", tick(clock, 900))
        await deliver(engine, store, clock)
        assert len(watched(requests)) == number
    assert [r["category"] for r in (await engine.activity(0))["records"]].count("watched") == 2


@pytest.mark.parametrize("report_watching", [True, False])
@pytest.mark.parametrize(
    "position,listed",
    [
        (0, False),  # Stopped in the first 5%: the resume position is cleared here too.
        (3_000_000, False),
        (5_680_000, True),  # 92% under a 95% rule: the catalog lists it, the rule does not.
    ],
)
async def test_unfinished_rewatch_is_not_recorded(rewatch, position, listed, report_watching):
    engine, store, clock, requests, event = await rewatch(report_watching=report_watching)
    engine.catalog.finish(event, iso_time(clock[0] - 86400), "playback:1")
    await engine.accept("started", {**event, "position_ms": 0}, "start", tick(clock, 1))
    await deliver(engine, store, clock)
    when = tick(clock, 600)
    if listed:
        engine.catalog.finish(event, when, "playback:2")
    stop = {**event, "position_ms": position, "watch_source_ids": ["playback:2"]}
    await engine.accept("stopped", stop, "stop", when)
    await deliver(engine, store, clock)
    assert not watched(requests)


async def test_first_finish_is_not_repeated_by_its_own_stop_after_the_credits(rewatch):
    engine, store, clock, requests, event = await rewatch()
    await engine.accept(
        "started", {**event, "played": False, "position_ms": 0}, "start", tick(clock, 1)
    )
    done = {**event, "position_ms": 0, "watch_source_ids": ["playback:1"]}
    await engine.accept("completed", done, "done", tick(clock, 5600))
    # Both while the completion is still queued and after it was delivered.
    for n in range(2):
        when = tick(clock, 600)
        engine.catalog.finish(event, when, "playback:1")
        await engine.accept("stopped", done, f"stop-{n}", when)
        await deliver(engine, store, clock)
    assert len(watched(requests)) == 1


async def test_rewatch_resumed_on_another_device_is_one_viewing(rewatch):
    engine, store, clock, requests, event = await rewatch()
    await engine.accept("started", {**event, "position_ms": 0}, "tv-start", tick(clock, 1))
    half = {**event, "position_ms": 3_000_000, "watch_source_ids": ["playback:1"]}
    await engine.accept("stopped", half, "tv-stop", tick(clock, 3000))
    phone = {**event, "client": {"device_id": "phone"}}
    await engine.accept(
        "started", {**phone, "position_ms": 3_000_000}, "phone-start", tick(clock, 600)
    )
    when = tick(clock, 3000)
    engine.catalog.finish(event, when, "playback:1", "playback:2")
    done = {**phone, "position_ms": 0, "watch_source_ids": ["playback:1", "playback:2"]}
    await engine.accept("stopped", done, "phone-stop", when)
    await deliver(engine, store, clock)
    # The first device reconnects and reports its part of the same viewing late.
    late = {**event, "position_ms": 0, "watch_source_ids": ["playback:1"]}
    await engine.accept("stopped", late, "tv-late", tick(clock, 60))
    await deliver(engine, store, clock)
    assert len(watched(requests)) == 1


async def test_late_rewatch_stop_without_a_start_keeps_its_time(rewatch):
    engine, store, clock, requests, event = await rewatch()
    first = {**event, "position_ms": 0, "completed": True, "watch_source_ids": ["playback:1"]}
    await engine.accept("stopped", first, "first", tick(clock, 1))
    await deliver(engine, store, clock)
    for number, delay in ((2, 0), (3, 1800)):
        when = tick(clock, 86400)
        engine.catalog.finish(event, when, f"playback:{number}")
        tick(clock, delay)
        stop = {**event, "position_ms": 0, "watch_source_ids": [f"playback:{number}"]}
        await engine.accept("stopped", stop, f"stop-{number}", when)
        await deliver(engine, store, clock)
        assert len(watched(requests)) == number
        body = json.loads(watched(requests)[-1].content)
        assert body["movies"][0]["watched_at"][:16] == when[:16]


async def test_catalog_outage_does_not_block_events_or_lose_the_rewatch(rewatch):
    engine, store, clock, requests, event = await rewatch()
    when = tick(clock, 60)
    engine.catalog.finish(event, when, "playback:1")
    engine.catalog.down = True
    stop = {**event, "position_ms": 0, "watch_source_ids": ["playback:1"]}
    await engine.accept("stopped", stop, "stop", when)
    other = {**event, "media": {"id": 8, "kind": "movie", "tmdb_id": 12}, "completed": True}
    await engine.accept("stopped", other, "other", when)
    await deliver(engine, store, clock)
    assert len(watched(requests)) == 1

    catalog = engine.catalog
    engine = Engine(store, engine.client, engine.health, engine.log, clock=lambda: clock[0])
    engine.catalog = catalog
    tick(clock, 400)
    await deliver(engine, store, clock)
    catalog.down = False
    tick(clock, 1900)
    await deliver(engine, store, clock)
    tick(clock, 7200)
    await deliver(engine, store, clock)
    assert len(watched(requests)) == 2
    movie = json.loads(watched(requests)[-1].content)["movies"][0]
    assert movie["ids"] == {"tmdb": 11}
    assert movie["watched_at"][:16] == when[:16]


@pytest.mark.parametrize("finished", [True, False])
async def test_rewatch_without_a_stop_follows_the_catalog(rewatch, finished):
    engine, store, clock, requests, event = await rewatch()
    engine.catalog.finish(event, iso_time(clock[0] - 86400), "playback:1")
    await engine.accept("started", {**event, "position_ms": 0}, "start", tick(clock, 1))
    # Finished: past the rule the position is cleared. Unfinished: the viewer went back to 0:00.
    for n, position in enumerate((5_800_000, 5_830_000, 0, 0)):
        when = tick(clock, 30)
        await engine.accept("progress", {**event, "position_ms": position}, f"p{n}", when)
    if finished:
        engine.catalog.finish(event, when, "playback:2")
    await deliver(engine, store, clock)
    assert not watched(requests)
    for _ in range(8):
        tick(clock, 1900)
        await deliver(engine, store, clock)
    assert len(watched(requests)) == int(finished)
    assert not (await engine.ledger(0)).get("rewatches")
    if finished:
        stop = {**event, "position_ms": 0, "watch_source_ids": ["playback:2"]}
        await engine.accept("stopped", stop, "late-stop", tick(clock, 60))
        await deliver(engine, store, clock)
        assert len(watched(requests)) == 1


async def test_marking_watched_during_the_viewing_is_not_counted_again(rewatch):
    engine, store, clock, requests, event = await rewatch()
    await engine.accept("started", {**event, "position_ms": 0}, "start", tick(clock, 1))
    await engine.remember_watch(
        0, "fixture-generation", {"movie": {"ids": {"tmdb": 11}}}, 7, tick(clock, 3000)
    )
    when = tick(clock, 3000)
    engine.catalog.finish(event, when, "playback:1")
    stop = {**event, "position_ms": 0, "watch_source_ids": ["playback:1"]}
    await engine.accept("stopped", stop, "stop", when)
    await deliver(engine, store, clock)
    assert not watched(requests)


async def test_queued_partial_stop_does_not_hide_the_finish_of_the_same_viewing(rewatch):
    engine, store, clock, requests, event = await rewatch(report_watching=True)
    await engine.accept("started", {**event, "position_ms": 0}, "start", tick(clock, 1))
    await deliver(engine, store, clock)
    # Trakt is backing off, so the unfinished part is still queued when the viewer finishes.
    half = {**event, "position_ms": 3_000_000, "watch_source_ids": ["playback:1"]}
    await engine.accept("stopped", half, "half", tick(clock, 3000))
    await engine.accept("started", {**event, "position_ms": 3_000_000}, "resume", tick(clock, 5))
    when = tick(clock, 60)
    engine.catalog.finish(event, when, "playback:1", "playback:2")
    done = {**event, "position_ms": 0, "watch_source_ids": ["playback:1", "playback:2"]}
    await engine.accept("stopped", done, "done", when)
    await deliver(engine, store, clock)
    assert len(watched(requests)) == 1


@pytest.mark.parametrize("device", ["fixture-device", "phone"])
async def test_going_back_to_the_start_then_stopping_early_is_not_recorded(rewatch, device):
    engine, store, clock, requests, event = await rewatch()
    await engine.accept("started", {**event, "position_ms": 0}, "start", tick(clock, 1))
    for n, position in enumerate((3_000_000, 0)):
        await engine.accept(
            "progress", {**event, "position_ms": position}, f"p{n}", tick(clock, 30)
        )
    # Played on to 92% under a 95% rule: the catalog lists it, but the position is kept.
    later = {**event, "client": {"device_id": device}, "position_ms": 5_680_000}
    when = tick(clock, 200)
    engine.catalog.finish(event, when, "playback:1")
    engine.catalog.position = 5_680_000
    await engine.accept("stopped", {**later, "watch_source_ids": ["playback:1"]}, "stop", when)
    for _ in range(8):
        tick(clock, 1900)
        await deliver(engine, store, clock)
    assert not watched(requests)
    assert not (await engine.ledger(0)).get("rewatches")


async def test_outage_recovery_ignores_a_new_viewing_already_in_progress(rewatch):
    engine, store, clock, requests, event = await rewatch()
    when = tick(clock, 60)
    engine.catalog.finish(event, when, "playback:1")
    engine.catalog.down = True
    stop = {**event, "position_ms": 0, "watch_source_ids": ["playback:1"]}
    await engine.accept("stopped", stop, "stop", when)
    await engine.accept("started", {**event, "position_ms": 0}, "again", tick(clock, 5))
    await engine.accept(
        "progress", {**event, "position_ms": 600_000}, "again-tick", tick(clock, 600)
    )
    engine.catalog.down, engine.catalog.position = False, 600_000
    await deliver(engine, store, clock)
    assert len(watched(requests)) == 1
    assert json.loads(watched(requests)[0].content)["movies"][0]["watched_at"][:16] == when[:16]


@pytest.mark.parametrize("second_finished", [True, False])
async def test_outage_keeps_every_viewing_of_the_same_title(rewatch, second_finished):
    engine, store, clock, requests, event = await rewatch()
    engine.catalog.down = True
    for number in (1, 2):
        await engine.accept(
            "started", {**event, "position_ms": 0}, f"start-{number}", tick(clock, 60)
        )
        when = tick(clock, 120)
        if number == 1 or second_finished:
            engine.catalog.finish(event, when, f"playback:{number}")
        stop = {**event, "position_ms": 0, "watch_source_ids": [f"playback:{number}"]}
        await engine.accept("stopped", stop, f"stop-{number}", when)
    engine.catalog.down = False
    for _ in range(8):
        tick(clock, 1900)
        await deliver(engine, store, clock)
    assert len(watched(requests)) == 1 + second_finished
    assert not (await engine.ledger(0)).get("rewatches")


async def test_playback_moving_on_during_the_lookup_cancels_the_check(rewatch):
    engine, store, clock, requests, event = await rewatch()
    await engine.accept("started", {**event, "position_ms": 0}, "start", tick(clock, 1))
    for n, position in enumerate((5_680_000, 0)):
        when = tick(clock, 30)
        await engine.accept("progress", {**event, "position_ms": position}, f"p{n}", when)
    engine.catalog.finish(event, when, "playback:1")
    tick(clock, 400)
    lookup = engine.catalog

    async def slow(query):
        page = await lookup(query)
        moved = {**event, "position_ms": 900_000}
        await engine.accept("progress", moved, "moved", iso_time(clock[0]))
        return page

    engine.catalog = slow
    await deliver(engine, store, clock)
    assert lookup.calls and not watched(requests)
