import asyncio
import json

import httpx
import pytest

from trakt_sync.engine import Engine
from trakt_sync.policy import identity, iso_time, progress, timestamp


@pytest.mark.parametrize(
    "media",
    [
        {"kind": "movie", "title": "Guess me"},
        {"kind": "photo", "tmdb_id": 11},
        {"kind": "movie", "tmdb_id": -1},
        {"kind": "movie", "imdb_id": "javascript:bad"},
    ],
)
def test_never_guess_identity(media):
    assert identity({"media": media}) is None


def test_episode_identity_uses_show_and_season_episode():
    assert identity(
        {"media": {"kind": "tv", "tmdb_id": 9}, "unit": {"season": 0, "episode": 2}}
    ) == {"show": {"ids": {"tmdb": 9}}, "episode": {"season": 0, "number": 2}}
    assert identity({"media": {"kind": "tv", "tmdb_id": 9}, "unit": None}) is None


@pytest.mark.parametrize(
    "position,duration,expected",
    [(0, 0, None), (9, None, None), (-1, 100, None), (50, 100, 50), (200, 100, 100)],
)
def test_progress(position, duration, expected):
    assert progress({"position_ms": position, "duration_ms": duration}) == expected


async def test_start_stop_completed_duplicate_is_one_scrobble(harness, event):
    e, store, clock, requests = await harness()
    await e.accept("started", {**event, "position_ms": 0}, "start", iso_time(clock[0]))
    await e.drain(0)
    clock[0] += 100
    finished = {**event, "completed": True}
    for kind, key in [("stopped", "stop"), ("completed", "done"), ("stopped", "stop")]:
        await e.accept(kind, finished, key, iso_time(clock[0]))
    await e.drain(0)
    await e.drain(0)
    assert [r.url.path for r in requests] == ["/scrobble/start", "/scrobble/stop"]
    assert (await e.status(0))["pending"] == 0


async def test_pause_stop_below_threshold_does_not_create_history(harness, event):
    e, _, clock, requests = await harness()
    await e.accept("stopped", {**event, "position_ms": 50000}, "pause", iso_time(clock[0]))
    await e.drain(0)
    assert json.loads(requests[0].content)["progress"] == 50
    assert requests[0].url.path == "/scrobble/stop"


async def test_restart_keeps_queue_and_duplicate_ledger(harness, event):
    e, store, clock, requests = await harness()
    await e.accept("completed", event, "done", iso_time(clock[0]))
    restarted = Engine(store, e.client, e.health, e.log, clock=e.clock)
    await restarted.accept("completed", event, "done", iso_time(clock[0]))
    await restarted.drain(0)
    assert len(requests) == 1
    assert requests[0].url.path == "/scrobble/stop"


async def test_member_isolation_no_admin_fallback(harness, event):
    e, _, clock, requests = await harness()
    await e.accept("completed", {**event, "member_id": 1}, "other", iso_time(clock[0]))
    await e.drain(1)
    assert not requests
    await e.set(
        1,
        "account",
        {
            "access_token": "member-one",
            "refresh_token": "member-one-r",
            "expires_at": clock[0] + 6000,
            "generation": "one",
            "client_id": "fixture-client",
        },
        secret=True,
    )
    await e.accept("completed", {**event, "member_id": 1}, "other", iso_time(clock[0]))
    await e.drain(1)
    assert requests[0].headers["authorization"] == "Bearer member-one"
    assert (await e.status(0))["pending"] == 0


async def test_old_event_preserves_actual_watched_at(harness, event):
    e, _, clock, requests = await harness()
    when = iso_time(clock[0] - 86400)
    await e.accept("started", event, "old-start", when)
    await e.accept("completed", event, "old-done", when)
    await e.accept("stopped", event, "old-stop", when)
    await e.drain(0)
    assert [r.url.path for r in requests] == ["/sync/history/movies", "/sync/history"]
    assert json.loads(requests[-1].content)["movies"][0]["watched_at"] == when


async def test_rate_limit_obeys_retry_after(harness, event):
    calls = 0

    def handler(request):
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx.Response(429, headers={"Retry-After": "120"})

    e, _, clock, requests = await harness(handler)
    await e.accept("completed", event, "done", iso_time(clock[0]))
    await e.drain(0)
    clock[0] += 119
    await e.drain(0)
    assert len(requests) == 1
    clock[0] += 1
    await e.drain(0)
    assert [r.url.path for r in requests] == [
        "/scrobble/stop",
        "/sync/history/movies",
        "/sync/history",
    ]
    assert not (await e.status(0))["pending"]


async def test_lost_stop_response_checks_history_before_retry(harness, event):
    def handler(request):
        if request.url.path == "/scrobble/stop":
            raise httpx.ReadError("response lost", request=request)
        if request.url.path.startswith("/sync/history/"):
            return httpx.Response(
                200,
                headers={"X-Pagination-Page-Count": "1"},
                json=[{"watched_at": iso_time(clock[0] - 60), "movie": {"ids": {"tmdb": 11}}}],
            )

    e, _, clock, requests = await harness(handler)
    await e.accept("completed", event, "done", iso_time(clock[0]))
    await e.drain(0)
    clock[0] += 60
    await e.drain(0)
    assert [r.url.path for r in requests] == ["/scrobble/stop", "/sync/history/movies"]
    assert not (await e.status(0))["pending"]


async def test_trakt_duplicate_conflict_is_success(harness, event):
    e, _, clock, _ = await harness(lambda r: httpx.Response(409))
    await e.accept("completed", event, "done", iso_time(clock[0]))
    await e.drain(0)
    assert not (await e.status(0))["pending"]


async def test_bad_item_does_not_block_following_items(harness, event):
    e, _, clock, _ = await harness(lambda r: httpx.Response(404))
    await e.accept("completed", event, "done", iso_time(clock[0]))
    await e.drain(0)
    assert (await e.status(0))["failed"] == 1
    assert not (await e.status(0))["pending"]
    assert (await e.retry_failed(0))["retried"] == 1
    assert (await e.status(0))["pending"] == 1


async def test_refresh_rotation_is_single_use_and_saved_first(harness, event):
    refreshes = 0

    def handler(request):
        nonlocal refreshes
        if request.url.path == "/oauth/token":
            refreshes += 1
            assert json.loads(request.content)["refresh_token"] == "fixture-refresh"
            return httpx.Response(
                200,
                json={
                    "access_token": "rotated-access",
                    "refresh_token": "rotated-refresh",
                    "created_at": clock[0],
                    "expires_in": 604800,
                },
            )
        assert store.data["member:0", "account"]["refresh_token"] == "rotated-refresh"
        assert request.headers["authorization"] == "Bearer rotated-access"

    e, store, clock, _ = await harness(handler)
    account = await e.get(0, "account")
    account["expires_at"] = clock[0]
    await e.set(0, "account", account, secret=True)
    await e.accept("completed", event, "done", iso_time(clock[0]))
    await asyncio.gather(e.drain(0), e.drain(0))
    assert refreshes == 1
    assert ("member:0", "account") in store.secrets


async def test_failed_rotation_write_never_reuses_old_refresh(harness, event):
    refreshes = 0

    def handler(request):
        nonlocal refreshes
        if request.url.path == "/oauth/token":
            refreshes += 1
            return httpx.Response(
                200,
                json={
                    "access_token": "new-a",
                    "refresh_token": "new-r",
                    "created_at": clock[0],
                    "expires_in": 604800,
                },
            )

    e, store, clock, requests = await harness(handler)
    account = await e.get(0, "account")
    account["expires_at"] = clock[0]
    await e.set(0, "account", account, secret=True)
    await e.accept("completed", event, "done", iso_time(clock[0]))
    store.fail_account_write = True
    with pytest.raises(OSError):
        await e.drain(0)
    await e.drain(0)
    assert refreshes == 1
    assert (await e.get(0, "account"))["refresh_token"] == "new-r"
    assert requests[-1].headers["authorization"] == "Bearer new-a"


async def test_disconnect_clears_local_queue_and_stops_future_events(harness, event):
    e, store, clock, requests = await harness()
    await e.accept("completed", event, "done", iso_time(clock[0]))
    await e.disconnect(0)
    await e.accept("completed", event, "done-again", iso_time(clock[0]))
    await e.drain(0)
    assert not (await e.status(0))["connected"]
    assert [r.url.path for r in requests] == ["/oauth/revoke"]
    assert not await store.get("ledger", scope="member:0")


async def test_new_client_id_cannot_reuse_old_app_credentials(harness, event):
    e, _, clock, requests = await harness()
    e.client.client_id = "different-client"
    await e.accept("completed", event, "done", iso_time(clock[0]))
    await e.drain(0)
    assert not requests
    assert not (await e.status(0))["connected"]


async def test_late_write_reuses_rotated_token_across_history_check_and_write(harness, event):
    refreshes = 0

    def handler(request):
        nonlocal refreshes
        if request.url.path == "/oauth/token":
            refreshes += 1
            assert json.loads(request.content)["refresh_token"] == "fixture-refresh"
            return httpx.Response(
                200,
                json={
                    "access_token": "rotated-a",
                    "refresh_token": "rotated-r",
                    "created_at": clock[0],
                    "expires_in": 604800,
                },
            )
        assert request.headers["authorization"] == "Bearer rotated-a"

    e, store, clock, requests = await harness(handler)
    account = await e.get(0, "account")
    account["expires_at"] = clock[0]
    await e.set(0, "account", account, secret=True)
    await e.accept("completed", event, "old", iso_time(clock[0] - 1000))
    await e.drain(0)
    assert refreshes == 1
    assert [r.url.path for r in requests] == [
        "/oauth/token",
        "/sync/history/movies",
        "/sync/history",
    ]
    assert not (await e.status(0))["pending"]


async def test_process_exit_after_remote_success_never_blindly_resends(harness, event):
    def handler(request):
        if request.url.path == "/scrobble/stop":
            assert store.data["member:0", "ledger"]["queue"][0]["uncertain"]
            raise RuntimeError("fixture process exit after remote commit")
        if request.url.path == "/sync/history/movies":
            return httpx.Response(
                200,
                headers={"X-Pagination-Page-Count": "1"},
                json=[{"movie": {"ids": {"tmdb": 11}}, "watched_at": iso_time(clock[0])}],
            )

    e, store, clock, requests = await harness(handler)
    await e.accept("completed", event, "done", iso_time(clock[0]))
    with pytest.raises(RuntimeError):
        await e.drain(0)
    restarted = Engine(store, e.client, e.health, e.log, clock=e.clock)
    await restarted.drain(0)
    assert [r.url.path for r in requests] == ["/scrobble/stop", "/sync/history/movies"]
    assert not (await restarted.status(0))["pending"]


async def test_late_unmatched_result_is_visible_failure(harness, event):
    def handler(request):
        if request.url.path == "/sync/history":
            return httpx.Response(201, json={"not_found": {"movies": [{"ids": {"tmdb": 11}}]}})

    e, _, clock, _ = await harness(handler)
    await e.accept("completed", event, "late", iso_time(clock[0]))
    clock[0] += 600
    await e.drain(0)
    assert (await e.status(0))["failed"] == 1
    assert (await e.status(0))["last_error"]


async def test_seek_near_end_start_is_never_converted_to_watched_history(harness, event):
    e, _, clock, requests = await harness()
    await e.accept("started", event, "seek", iso_time(clock[0]))
    clock[0] += 600
    await e.drain(0)
    assert requests == []
    assert not (await e.status(0))["pending"]
    assert not (await e.status(0))["last_success"]
    assert (await e.activity(0))["records"] == []


async def test_short_stop_422_is_expected_noop_not_matching_failure(harness, event):
    e, _, clock, requests = await harness(lambda r: httpx.Response(422))
    await e.accept("stopped", {**event, "position_ms": 0}, "short", iso_time(clock[0]))
    await e.drain(0)
    status = await e.status(0)
    assert requests[0].url.path == "/scrobble/stop"
    assert status["pending"] == status["failed"] == 0
    assert not status["last_error"]


async def test_ordinary_422_keeps_failure_visible(harness, event):
    e, _, clock, _ = await harness(lambda r: httpx.Response(422))
    await e.accept("stopped", event, "invalid", iso_time(clock[0]))
    await e.drain(0)
    assert (await e.status(0))["failed"] == 1


async def test_legacy_short_pause_queue_can_be_retried_without_false_alarm(harness, event):
    e, _, clock, _ = await harness(lambda r: httpx.Response(422))
    await e.accept("stopped", {**event, "position_ms": 0}, "legacy", iso_time(clock[0]))
    ledger = await e.ledger(0)
    ledger["queue"][0]["path"] = "/scrobble/pause"
    await e.save_ledger(0, ledger)
    await e.drain(0)
    assert (await e.status(0))["failed"] == 0
    assert (await e.status(0))["last_success"]


@pytest.mark.parametrize("duration", [100000, None])
async def test_explicit_completion_survives_cleared_resume_position(harness, event, duration):
    e, _, clock, requests = await harness()
    payload = {**event, "position_ms": 0, "duration_ms": duration, "played": True}
    await e.accept("completed", payload, "cleared-completion", iso_time(clock[0]))
    await e.drain(0)
    assert json.loads(requests[-1].content)["progress"] == 100
    assert requests[-1].url.path == "/scrobble/stop"


async def test_cleared_stop_then_completion_is_upgraded_to_finished(harness, event):
    e, _, clock, requests = await harness()
    payload = {**event, "position_ms": 0, "played": True}
    await e.accept("stopped", {**payload, "completed": False}, "stop", iso_time(clock[0]))
    await e.accept("completed", payload, "done", iso_time(clock[0]))
    await e.drain(0)
    clock[0] += 1
    await e.drain(0)
    assert json.loads(requests[-1].content)["progress"] == 100


async def test_old_cleared_completion_keeps_original_episode_watch_time(harness, event):
    e, _, clock, requests = await harness()
    payload = {
        **event,
        "media": {"id": 9, "kind": "tv", "tmdb_id": 1435},
        "unit": {"season": 1, "episode": 2},
        "position_ms": 0,
        "played": True,
    }
    when = iso_time(clock[0] - 86400)
    await e.accept("completed", payload, "offline-done", when)
    await e.drain(0)
    assert [r.url.path for r in requests] == ["/sync/history/episodes", "/sync/history"]
    body = json.loads(requests[-1].content)
    assert body["shows"][0]["seasons"][0]["episodes"][0]["watched_at"] == when


async def test_completed_stop_and_completion_pair_is_one_finish(harness, event):
    e, _, clock, requests = await harness()
    payload = {**event, "position_ms": 0, "played": True, "completed": True}
    await e.accept("stopped", payload, "stop-complete", iso_time(clock[0]))
    await e.accept("completed", payload, "complete", iso_time(clock[0]))
    await e.drain(0)
    await e.drain(0)
    assert len(requests) == 1
    assert json.loads(requests[0].content)["progress"] == 100


async def test_previously_played_flag_does_not_finish_early_rewatch(harness, event):
    e, _, clock, requests = await harness()
    await e.accept(
        "stopped",
        {**event, "position_ms": 0, "played": True, "completed": False},
        "early-rewatch",
        iso_time(clock[0]),
    )
    await e.drain(0)
    assert json.loads(requests[0].content)["progress"] == 0


async def test_recent_local_completion_keeps_source_time_and_sends_trakt_minute(harness, event):
    e, _, clock, requests = await harness()
    when = iso_time(clock[0] - 30)
    await e.accept(
        "completed",
        {**event, "viewing_id": "local-offline-1", "position_ms": 0, "played": True},
        "local-complete",
        when,
    )
    await e.drain(0)
    assert [r.url.path for r in requests] == ["/sync/history/movies", "/sync/history"]
    assert json.loads(requests[-1].content)["movies"][0]["watched_at"] == iso_time(
        timestamp(when) // 60 * 60
    )
    assert (await e.activity(0))["records"][0]["occurred_at"] == when


async def test_local_completion_clears_matching_watching_then_adds_history_once(harness, event):
    def handler(request):
        if request.url.path == "/users/me/watching":
            return httpx.Response(
                200,
                json={"started_at": started, "action": "scrobble", "movie": {"ids": {"tmdb": 11}}},
            )

    e, _, clock, requests = await harness(handler)
    started = iso_time(clock[0])
    payload = {**event, "viewing_id": "live-local-copy"}
    await e.accept("started", {**payload, "position_ms": 0}, "local-start", iso_time(clock[0]))
    await e.drain(0)
    clock[0] += 60
    when = iso_time(clock[0])
    await e.accept("completed", {**payload, "position_ms": 0, "played": True}, "local-done", when)
    await e.drain(0)
    assert [r.url.path for r in requests] == [
        "/scrobble/start",
        "/sync/history/movies",
        "/users/me/watching",
        "/scrobble/pause",
        "/sync/history",
    ]
    assert json.loads(requests[-1].content)["movies"][0]["watched_at"] == when
    await e.accept(
        "stopped",
        {**payload, "position_ms": 0, "played": True, "completed": False},
        "local-stop",
        when,
    )
    await e.drain(0)
    assert len(requests) == 5


async def test_local_history_never_pauses_someone_elses_watching(harness, event):
    e, _, clock, requests = await harness()
    await e.accept(
        "started",
        {**event, "media": {"id": 99, "kind": "movie", "tmdb_id": 99}},
        "other-start",
        iso_time(clock[0]),
    )
    await e.drain(0)
    when = iso_time(clock[0] - 20)
    await e.accept(
        "completed",
        {**event, "viewing_id": "old-local-watch", "position_ms": 0},
        "local-history",
        when,
    )
    await e.drain(0)
    assert [r.url.path for r in requests] == [
        "/scrobble/start",
        "/sync/history/movies",
        "/sync/history",
    ]


async def test_local_rewatches_are_distinct_and_each_replay_is_idempotent(harness, event):
    e, _, clock, requests = await harness()
    for n in range(2):
        payload = {**event, "viewing_id": f"viewing-{n}", "position_ms": 0, "played": True}
        when = iso_time(clock[0] - 86400 + n * 3600)
        for replay in range(2):
            await e.accept("completed", payload, f"event-{n}", when)
    await e.drain(0)
    clock[0] += 1
    await e.drain(0)
    assert [r.url.path for r in requests].count("/sync/history") == 2


async def test_silent_or_stationary_playback_is_not_reported_as_stopped(harness, event):
    engine, store, clock, requests = await harness()
    started = iso_time(clock[0])
    await engine.accept("started", {**event, "position_ms": 0}, "start", started)
    await engine.drain(0)
    clock[0] += 240
    await engine.accept("progress", {**event, "position_ms": 0}, "stationary", iso_time(clock[0]))
    restarted = Engine(store, engine.client, engine.health, engine.log, clock=engine.clock)
    await restarted.drain(0)
    assert [r.url.path for r in requests] == ["/scrobble/start"]
    assert await store.get("delivery", scope="member:0") is None


async def test_stop_without_duration_runs_watching_cleanup_immediately(harness, event):
    def handler(request):
        if request.url.path == "/users/me/watching":
            return httpx.Response(
                200,
                json={"started_at": started, "action": "scrobble", "movie": {"ids": {"tmdb": 11}}},
            )
        return httpx.Response(201, json={})

    engine, _, clock, requests = await harness(handler)
    started = iso_time(clock[0])
    await engine.accept("started", event, "start", started)
    await engine.drain(0)
    ledger = await engine.ledger(0)
    live = ledger["live_watching"]
    live["ack_at"] = live.pop("window_end") - 1
    await engine.save_ledger(0, ledger)
    clock[0] += 10
    await engine.accept("stopped", {**event, "duration_ms": None}, "stop", iso_time(clock[0]))
    await engine.drain(0)
    assert [r.url.path for r in requests] == [
        "/scrobble/start",
        "/users/me/watching",
        "/scrobble/pause",
    ]


async def test_stop_without_duration_cancels_start_that_is_still_queued(harness, event):
    engine, store, clock, requests = await harness()
    await engine.accept("started", event, "start", iso_time(clock[0]))
    clock[0] += 5
    await engine.accept("stopped", {**event, "duration_ms": None}, "stop", iso_time(clock[0]))
    await engine.drain(0)
    assert not requests
    assert not await store.get("delivery", scope="member:0")


@pytest.mark.parametrize("action, offset", [("checkin", 0), ("scrobble", 30)])
async def test_stop_without_duration_does_not_pause_a_different_trakt_session(
    harness, event, action, offset
):
    def handler(request):
        if request.url.path == "/users/me/watching":
            return httpx.Response(
                200,
                json={
                    "action": action,
                    "started_at": iso_time(started + offset),
                    "movie": {"ids": {"tmdb": 11}},
                },
            )
        return httpx.Response(201, json={"action": "start"})

    engine, _, clock, requests = await harness(handler)
    started = clock[0]
    await engine.accept("started", event, "start", iso_time(started))
    await engine.drain(0)
    clock[0] += 60
    await engine.accept("stopped", {**event, "duration_ms": None}, "stop", iso_time(clock[0]))
    await engine.drain(0)
    assert [r.url.path for r in requests] == ["/scrobble/start", "/users/me/watching"]


async def test_movement_without_an_initial_start_opens_a_single_scrobble(harness, event):
    engine, _, clock, requests = await harness(
        lambda r: httpx.Response(204) if r.url.path == "/users/me/watching" else None
    )
    for offset, position in enumerate((10_000, 10_000, 20_000, 30_000)):
        clock[0] += 30
        await engine.accept(
            "progress", {**event, "position_ms": position}, f"tick-{offset}", iso_time(clock[0])
        )
        await engine.drain(0)
        if offset < 3:
            assert not requests
    assert [r.url.path for r in requests if r.method == "POST"] == ["/scrobble/start"]
    assert json.loads(requests[-1].content)["progress"] == 30


async def test_seek_only_does_not_infer_a_playback_start(harness, event):
    engine, _, clock, requests = await harness()
    for offset, position in enumerate((0, 80_000, 95_000)):
        clock[0] += 1
        await engine.accept(
            "progress", {**event, "position_ms": position}, f"seek-{offset}", iso_time(clock[0])
        )
        await engine.drain(0)
    assert not requests


@pytest.mark.parametrize("prior_stop", [False, True])
async def test_missing_start_recovers_after_an_abandoned_title_or_same_title_stop(
    harness, event, prior_stop
):
    engine, _, clock, requests = await harness(
        lambda r: httpx.Response(204) if r.url.path == "/users/me/watching" else None
    )
    await engine.accept("started", event, "old-start", iso_time(clock[0]))
    await engine.drain(0)
    if prior_stop:
        clock[0] += 2
        await engine.accept(
            "stopped", {**event, "position_ms": 20000}, "old-stop", iso_time(clock[0])
        )
        await engine.drain(0)
    else:
        event = {**event, "media": {**event["media"], "id": 8, "tmdb_id": 22}}
    for offset, position in enumerate((10_000, 30_000, 50_000)):
        clock[0] += 20
        await engine.accept(
            "progress", {**event, "position_ms": position}, f"tick-{offset}", iso_time(clock[0])
        )
        await engine.drain(0)
    assert [r.url.path for r in requests if r.method == "POST"] == (
        ["/scrobble/start", "/scrobble/stop", "/scrobble/start"]
        if prior_stop
        else ["/scrobble/start", "/scrobble/start"]
    )


async def test_durable_start_can_arrive_after_progress_following_a_stop(harness, event):
    engine, _, clock, requests = await harness()
    await engine.accept("stopped", {**event, "position_ms": 20000}, "old-stop", iso_time(clock[0]))
    await engine.drain(0)
    clock[0] += 60
    await engine.accept("progress", {**event, "position_ms": 30000}, "progress", iso_time(clock[0]))
    await engine.accept("started", event, "delayed-start", iso_time(clock[0] - 20))
    await engine.drain(0)
    assert [r.url.path for r in requests] == ["/scrobble/stop", "/scrobble/start"]


async def test_inferred_start_does_not_replace_currently_watching_on_another_device(harness, event):
    def handler(request):
        if request.url.path == "/users/me/watching":
            return httpx.Response(200, json={"action": "scrobble", "movie": {"ids": {"tmdb": 22}}})
        return None

    engine, _, clock, requests = await harness(handler)
    for offset, position in enumerate((10_000, 30_000, 50_000)):
        clock[0] += 20
        await engine.accept(
            "progress", {**event, "position_ms": position}, f"tick-{offset}", iso_time(clock[0])
        )
        await engine.drain(0)
    assert [r.url.path for r in requests] == ["/users/me/watching"]


async def test_guarded_inference_still_records_a_rewatch_when_another_title_is_active(
    harness, event
):
    def handler(request):
        if request.url.path == "/users/me/watching":
            return httpx.Response(200, json={"action": "scrobble", "movie": {"ids": {"tmdb": 22}}})
        if request.method == "GET" and request.url.path == "/sync/history/movies":
            return httpx.Response(200, json=[])
        return None

    engine, _, clock, requests = await harness(handler)
    await engine.accept("completed", event, "previous-completion", iso_time(clock[0]))
    await engine.drain(0)
    for offset, position in enumerate((10_000, 30_000, 50_000)):
        clock[0] += 20
        await engine.accept(
            "progress", {**event, "position_ms": position}, f"tick-{offset}", iso_time(clock[0])
        )
        await engine.drain(0)
    clock[0] += 20
    await engine.accept("completed", event, "rewatch-completion", iso_time(clock[0]))
    await engine.drain(0)
    assert [r.url.path for r in requests] == [
        "/scrobble/stop",
        "/users/me/watching",
        "/sync/history/movies",
        "/sync/history",
    ]


async def test_watching_lookup_outage_does_not_delay_another_completion(harness, event):
    def handler(request):
        if request.url.path == "/users/me/watching":
            return httpx.Response(503)
        return None

    engine, _, clock, requests = await harness(handler)
    for offset, position in enumerate((10_000, 30_000, 50_000)):
        clock[0] += 20
        await engine.accept(
            "progress", {**event, "position_ms": position}, f"tick-{offset}", iso_time(clock[0])
        )
    other = {**event, "media": {**event["media"], "id": 8, "tmdb_id": 22}}
    await engine.accept("completed", other, "other-completion", iso_time(clock[0]))
    await engine.drain(0)
    clock[0] += 1
    await engine.drain(0)
    assert [r.url.path for r in requests] == ["/users/me/watching", "/scrobble/stop"]


async def test_watching_rate_limit_also_delays_other_queued_writes(harness, event):
    def handler(request):
        if request.url.path == "/users/me/watching":
            return httpx.Response(429, headers={"Retry-After": "300"})
        return None

    engine, _, clock, requests = await harness(handler)
    for offset, position in enumerate((10_000, 30_000, 50_000)):
        clock[0] += 20
        await engine.accept(
            "progress", {**event, "position_ms": position}, f"tick-{offset}", iso_time(clock[0])
        )
    other = {**event, "media": {**event["media"], "id": 8, "tmdb_id": 22}}
    await engine.accept("completed", other, "other-completion", iso_time(clock[0]))
    await engine.drain(0)
    clock[0] += 299
    await engine.drain(0)
    assert [r.url.path for r in requests] == ["/users/me/watching"]
    clock[0] += 2
    await engine.drain(0)
    assert [r.url.path for r in requests][1:] == ["/sync/history/movies", "/sync/history"]


async def test_lost_start_response_can_still_clear_watching_on_a_real_stop(harness, event):
    def handler(request):
        if request.url.path == "/scrobble/start":
            raise httpx.ReadError("lost start response", request=request)
        if request.url.path == "/users/me/watching":
            return httpx.Response(
                200,
                json={
                    "action": "scrobble",
                    "started_at": started,
                    "movie": {"ids": {"tmdb": 11}},
                },
            )
        return None

    engine, _, clock, requests = await harness(handler)
    started = iso_time(clock[0])
    await engine.accept("started", event, "start", started)
    await engine.drain(0)
    clock[0] += 5
    await engine.accept("stopped", {**event, "duration_ms": None}, "stop", iso_time(clock[0]))
    await engine.drain(0)
    assert [r.url.path for r in requests] == [
        "/scrobble/start",
        "/users/me/watching",
        "/scrobble/pause",
    ]


async def test_slow_watching_lookup_never_sends_an_expired_start(harness, event):
    def handler(request):
        if request.url.path == "/users/me/watching":
            clock[0] += 301
            return httpx.Response(204)
        return None

    engine, _, clock, requests = await harness(handler)
    for offset, position in enumerate((10_000, 30_000, 50_000)):
        clock[0] += 20
        await engine.accept(
            "progress", {**event, "position_ms": position}, f"tick-{offset}", iso_time(clock[0])
        )
    await engine.drain(0)
    assert [r.url.path for r in requests] == ["/users/me/watching"]


@pytest.mark.parametrize("new_start", [False, True])
async def test_watching_cleanup_failure_does_not_block_a_completed_viewing(
    harness, event, new_start
):
    lookups = 0

    def handler(request):
        nonlocal lookups
        if request.url.path == "/scrobble/start":
            raise httpx.ReadError("lost start response", request=request)
        if request.url.path == "/users/me/watching":
            lookups += 1
            if lookups == 1:
                return httpx.Response(503)
            return httpx.Response(
                200,
                json={
                    "action": "scrobble",
                    "started_at": iso_time(started + (10 if new_start else 0)),
                    "movie": {"ids": {"tmdb": 11}},
                },
            )
        if request.method == "GET" and request.url.path == "/sync/history/movies":
            return httpx.Response(200, json=[])
        return None

    engine, store, clock, requests = await harness(handler)
    payload = {**event, "viewing_id": "same-session"}
    started = clock[0]
    await engine.accept("started", payload, "start", iso_time(started))
    await engine.drain(0)
    clock[0] += 5
    await engine.accept("completed", payload, "stop", iso_time(clock[0]))
    await engine.drain(0)
    assert [r.url.path for r in requests] == [
        "/scrobble/start",
        "/sync/history/movies",
        "/users/me/watching",
        "/sync/history",
    ]
    assert (await store.get("delivery", scope="member:0"))["next_at"] == clock[0] + 60
    clock[0] += 60
    await engine.drain(0)
    if new_start:
        assert requests[-1].url.path == "/users/me/watching"
        assert not any(r.url.path == "/scrobble/pause" for r in requests)
    else:
        assert [r.url.path for r in requests[-2:]] == ["/users/me/watching", "/scrobble/pause"]
    assert await store.get("delivery", scope="member:0") is None


async def test_legacy_watching_without_recorded_bounds_is_not_cleared(harness, event):
    engine, _, clock, requests = await harness()
    await engine.accept("started", event, "start", iso_time(clock[0]))
    await engine.drain(0)
    ledger = await engine.ledger(0)
    ledger["live_watching"].pop("window_end")
    ledger["live_watching"].pop("ack_at")
    await engine.save_ledger(0, ledger)
    clock[0] += 5
    await engine.accept("stopped", {**event, "duration_ms": None}, "stop", iso_time(clock[0]))
    await engine.drain(0)
    assert [r.url.path for r in requests] == ["/scrobble/start"]


async def test_stop_clears_a_start_committed_in_flight_after_the_player_stopped(harness, event):
    def handler(request):
        if request.url.path == "/scrobble/start":
            clock[0] += 10
        if request.url.path == "/users/me/watching":
            return httpx.Response(
                200,
                json={
                    "action": "scrobble",
                    "started_at": iso_time(started + 8),
                    "movie": {"ids": {"tmdb": 11}},
                },
            )
        return None

    engine, _, clock, requests = await harness(handler)
    started = clock[0]
    await engine.accept("started", event, "start", iso_time(started))
    await engine.drain(0)
    await engine.accept("stopped", {**event, "duration_ms": None}, "stop", iso_time(started + 5))
    await engine.drain(0)
    assert [r.url.path for r in requests] == [
        "/scrobble/start",
        "/users/me/watching",
        "/scrobble/pause",
    ]


async def test_watching_is_off_by_default_but_completed_watches_still_sync(harness, event):
    engine, _, clock, requests = await harness(report_watching=False)
    for index, position in enumerate((0, 20_000, 40_000, 60_000)):
        await engine.accept(
            "started" if index == 0 else "progress",
            {**event, "position_ms": position},
            f"play-{index}",
            iso_time(clock[0]),
        )
        await engine.drain(0)
        clock[0] += 20
    assert not requests
    await engine.accept("completed", event, "complete", iso_time(clock[0]))
    await engine.drain(0)
    assert [(r.method, r.url.path) for r in requests] == [
        ("GET", "/sync/history/movies"),
        ("POST", "/sync/history"),
    ]
    assert json.loads(requests[-1].content)["movies"][0]["watched_at"] == iso_time(
        clock[0] // 60 * 60
    )


async def test_turning_watching_off_cancels_queued_start_and_clears_owned_status(harness, event):
    def handler(request):
        if request.url.path == "/users/me/watching":
            return httpx.Response(
                200,
                json={"started_at": started, "action": "scrobble", "movie": {"ids": {"tmdb": 11}}},
            )
        return None

    engine, _, clock, requests = await harness(handler)
    started = iso_time(clock[0])
    await engine.accept("started", event, "started", started)
    await engine.drain(0)
    clock[0] += 20
    other = {**event, "media": {**event["media"], "id": 8, "tmdb_id": 22}}
    await engine.accept("started", other, "queued", iso_time(clock[0]))
    async with engine.locks[0]:
        await engine.set(0, "report_watching", False)
        await engine.disable_watching(0)
    await engine.drain(0)
    assert [r.url.path for r in requests] == [
        "/scrobble/start",
        "/users/me/watching",
        "/scrobble/pause",
    ]
    assert json.loads(requests[-1].content)["progress"] == 79.9
    clock[0] += 20
    await engine.accept("completed", other, "complete", iso_time(clock[0]))
    await engine.drain(0)
    assert requests[-1].url.path == "/sync/history"


async def test_default_off_upgrade_clears_the_acknowledged_start_after_an_uncertain_retry(
    harness, event
):
    def handler(request):
        if request.url.path == "/users/me/watching":
            return httpx.Response(
                200,
                json={"started_at": started, "action": "scrobble", "movie": {"ids": {"tmdb": 11}}},
            )
        if request.url.path == "/scrobble/start" and clock[0] > start_time:
            raise httpx.ReadError("fixture lost start", request=request)
        return None

    engine, store, clock, requests = await harness(handler)
    start_time = clock[0]
    started = iso_time(start_time)
    await engine.accept("started", event, "first", started)
    await engine.drain(0)
    clock[0] += 20
    await engine.accept("started", event, "second", iso_time(clock[0]))
    await engine.drain(0)
    await store.delete("report_watching", scope="member:0")
    await store.set("delivery-index-v3", True)

    restarted = Engine(store, engine.client, engine.health, engine.log, clock=engine.clock)
    await restarted.initialize()
    await restarted.drain(0)
    await restarted.drain(0)
    assert [r.url.path for r in requests] == [
        "/scrobble/start",
        "/scrobble/start",
        "/users/me/watching",
        "/users/me/watching",
        "/scrobble/pause",
    ]


@pytest.mark.parametrize("expired", [False, True])
async def test_opt_out_preserves_only_unexpired_cleanup_for_the_same_start(harness, event, expired):
    engine, _, clock, _ = await harness()
    await engine.accept("started", {**event, "position_ms": 20_000}, "start", iso_time(clock[0]))
    await engine.drain(0)
    ledger = await engine.ledger(0)
    live = ledger["live_watching"]
    completion_cleanup = {
        "live": live,
        "stopped_at": clock[0],
        "next_at": clock[0] + 60,
        "expires_at": clock[0] + 300,
    }
    ledger["watching_cleanups"] = {live["key"]: completion_cleanup}
    await engine.save_ledger(0, ledger)
    if expired:
        clock[0] += 301
    async with engine.locks[0]:
        await engine.set(0, "report_watching", False)
        await engine.disable_watching(0)
    pending = (await engine.ledger(0))["watching_cleanups"]
    if expired:
        cleanup = next(iter(pending.values()))
        assert len(pending) == 1
        assert cleanup["live"] == live and cleanup["next_at"] == clock[0]
    else:
        assert pending == {live["key"]: completion_cleanup}


async def test_watching_upgrade_recovers_other_members_if_one_ledger_write_fails(
    harness, event, monkeypatch
):
    engine, store, clock, _ = await harness()
    await engine.accept("started", event, "start", iso_time(clock[0]))
    await engine.drain(0)
    await store.delete("report_watching", scope="member:0")
    await store.set("delivery-index-v3", True)
    await engine.set(2, "ledger", await engine.ledger(0))
    set_value = store.set

    async def fail_one_ledger(key, value, *, scope="global", secret=False):
        if (scope, key) == ("member:0", "ledger"):
            raise OSError("fixture storage failure")
        await set_value(key, value, scope=scope, secret=secret)

    monkeypatch.setattr(store, "set", fail_one_ledger)
    await engine.initialize()
    assert not (await engine.ledger(0)).get("watching_cleanups")
    assert (await engine.ledger(2))["watching_cleanups"]
    assert (await store.get("watching-opt-in-v1"))["members"] == [0]
    monkeypatch.setattr(store, "set", set_value)
    clock[0] += 60
    await engine.initialize()
    assert (await engine.ledger(0))["watching_cleanups"]
    assert await store.get("watching-opt-in-v1") is True


@pytest.mark.parametrize("report_watching", [True, False])
@pytest.mark.parametrize("path", ["live", "late_retry", "inferred"])
@pytest.mark.parametrize("kind", ["movie", "episode"])
async def test_only_movieclaw_completion_marks_watched(harness, event, kind, path, report_watching):
    # 2026-12-15: MovieClaw stopped at 83.9% without completing it, and Trakt still got a watch.
    engine, _, clock, requests = await harness(
        lambda r: httpx.Response(204) if r.url.path == "/users/me/watching" else None,
        report_watching=report_watching,
    )
    if kind == "episode":
        event = {**event, "media": {"id": 9, "kind": "tv", "tmdb_id": 33}}
        event["unit"] = {"season": 2, "episode": 1}
    event = {**event, "duration_ms": 7_547_000}
    stopped_at = 6_332_200
    if path == "live":
        await engine.accept(
            "started", {**event, "position_ms": 5_988_657}, "start", iso_time(clock[0])
        )
        await engine.drain(0)
    elif path == "inferred":
        for index, position in enumerate((6_272_200, 6_302_200, stopped_at)):
            clock[0] += 30
            await engine.accept(
                "progress", {**event, "position_ms": position}, f"tick-{index}", iso_time(clock[0])
            )
            await engine.drain(0)
    stop_time = iso_time(clock[0])
    if path == "late_retry":
        clock[0] += 600  # durable redelivery after the five-minute live window
    await engine.accept(
        "stopped", {**event, "position_ms": stopped_at, "completed": False}, "stop", stop_time
    )
    for _ in range(3):
        await engine.drain(0)

    posts = [r for r in requests if r.method == "POST"]
    assert "/sync/history" not in [r.url.path for r in posts]
    assert all(json.loads(r.content).get("progress", 0) < 80 for r in posts)
    assert [r["category"] for r in (await engine.activity(0))["records"]] in ([], ["playback"])

    # The member resumes and MovieClaw's own rule (percentage or credits) completes it.
    requests.clear()
    clock[0] += 60
    await engine.accept(
        "started", {**event, "position_ms": stopped_at}, "resume", iso_time(clock[0])
    )
    await engine.drain(0)
    clock[0] += 1200
    finished = {**event, "position_ms": 0, "completed": True}
    await engine.accept("stopped", finished, "finish-stop", iso_time(clock[0]))
    await engine.accept("completed", finished, "finish", iso_time(clock[0]))
    for _ in range(3):
        await engine.drain(0)
    writes = [
        (r.url.path, json.loads(r.content).get("progress"))
        for r in requests
        if r.method == "POST" and r.url.path != "/scrobble/start"
    ]
    assert writes == ([("/scrobble/stop", 100)] if report_watching else [("/sync/history", None)])
    assert (await engine.activity(0))["records"][0]["category"] == "watched"
