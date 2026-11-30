import httpx
import pytest

from tests.test_background_import import Host, opt_in
from tests.test_transfers import Ops, drive, remote, unit
from trakt_sync.actions import Actions
from trakt_sync.background import BackgroundImport
from trakt_sync.client import TraktError
from trakt_sync.policy import identity, iso_time
from trakt_sync.preferences import Preferences
from trakt_sync.transfers import Transfers


@pytest.mark.parametrize("native", [False, True], ids=["explicit", "native"])
async def test_manual_import_should_exclude_an_exact_owned_history_id(harness, event, native):
    rows = []

    def trakt(req):
        if req.method == "POST" and req.url.path in {"/sync/history", "/scrobble/stop"}:
            rows.append(
                {
                    **remote(11, when=when, history_id=38),
                    "action": "scrobble" if native else "watch",
                }
            )
            if native:
                return httpx.Response(201, json={"action": "scrobble", "id": 38})
            return httpx.Response(201, json={"added": {"movies": 1}})
        if req.url.path == "/sync/history/movies":
            return httpx.Response(200, json=rows, headers={"X-Pagination-Page-Count": "1"})
        if req.url.path == "/sync/last_activities":
            return httpx.Response(200, json={"movies": {"watched_at": when}})
        return None

    engine, _, clock, _ = await harness(trakt, report_watching=native)
    when = iso_time(int(clock[0] // 60) * 60)
    await engine.accept("completed", event, "native", iso_time(clock[0]))
    await engine.drain(0)
    account = await engine.get(0, "account")
    assert await engine.outbound_scrobble(0, account, 38, identity(event))
    local = unit(11)
    local["watches"][0]["watched_at"] = iso_time(clock[0] + 120)
    ops = Ops([local])
    flow = Transfers(engine, ops)
    task = await drive(flow, await flow.create(0, "import", mode="full"), "ready", clock)
    await flow.confirm(0, task["id"], task["preview_token"])
    await drive(flow, task, "complete", clock)
    assert len(ops.writes) == 0, f"manual import added {len(ops.writes)} owned record"


async def test_long_delayed_background_import_should_not_add_a_known_successful_send(
    harness, event
):
    rows = []
    visible = False

    def trakt(req):
        if req.method == "POST" and req.url.path == "/sync/history":
            rows.append({**remote(11, when=when, history_id=38), "action": "watch"})
            return httpx.Response(201, json={"added": {"movies": 1}})
        if req.url.path == "/sync/history/movies":
            return httpx.Response(
                200, json=rows if visible else [], headers={"X-Pagination-Page-Count": "1"}
            )
        if req.url.path == "/sync/last_activities":
            return httpx.Response(200, json={"movies": {"watched_at": when}})
        return None

    engine, _, clock, _ = await harness(trakt, report_watching=False)
    when = iso_time(int(clock[0] // 60) * 60)
    await engine.accept("completed", event, "native", iso_time(clock[0]))
    await engine.drain(0)
    local = unit(11)
    local["watches"][0]["watched_at"] = iso_time(clock[0] + 120)
    host = Host([local])
    worker = BackgroundImport(engine, host)
    await opt_in(engine, worker)
    visible = True
    clock[0] += 3601
    await worker.process(0)
    assert len(host.records) == 0, f"background import added {len(host.records)} owned record"


async def test_history_receipt_read_rate_limit_should_delay_the_next_delivery(harness, event):
    posts = 0
    rate_limited = False

    def trakt(req):
        nonlocal posts, rate_limited
        if req.method == "POST" and req.url.path == "/sync/history":
            posts += 1
            return httpx.Response(201, json={"added": {"movies": 1}})
        if req.url.path == "/sync/history/movies" and posts and not rate_limited:
            rate_limited = True
            return httpx.Response(429, headers={"Retry-After": "120"})
        if req.url.path == "/sync/history/movies":
            return httpx.Response(200, json=[])
        return None

    engine, _, clock, requests = await harness(trakt, report_watching=False)
    await engine.accept("completed", event, "one", iso_time(clock[0]))
    await engine.accept(
        "completed",
        {**event, "media": {**event["media"], "id": 8, "tmdb_id": 12}},
        "two",
        iso_time(clock[0]),
    )
    await engine.drain(0)
    assert rate_limited and posts == 1
    clock[0] += 2
    await engine.drain(0)
    assert posts == 1, f"second write started {clock[0]} before the Retry-After deadline"
    requests_before = len(requests)
    account = await engine.get(0, "account")
    with pytest.raises(TraktError) as blocked:
        await engine.authorized(0, account, "GET", "/sync/last_activities")
    assert blocked.value.status == 429 and blocked.value.retry_after == 118
    assert len(requests) == requests_before
    clock[0] += 118
    await engine.drain(0)
    assert posts == 2
    assert not (await engine.ledger(0))["queue"]


@pytest.mark.parametrize("native", [False, True], ids=["explicit", "native"])
async def test_unconfirmed_post_should_not_claim_an_independent_remote_viewing(
    harness, event, native
):
    rows = []
    request_failed = False

    def trakt(req):
        nonlocal request_failed
        if req.method == "POST" and req.url.path in {"/sync/history", "/scrobble/stop"}:
            # No insert happened on this call. The transport outcome does not reveal that.
            request_failed = True
            raise httpx.ReadError("response lost", request=req)
        if req.url.path == "/sync/history/movies":
            return httpx.Response(200, json=rows, headers={"X-Pagination-Page-Count": "1"})
        if req.url.path == "/sync/last_activities":
            return httpx.Response(200, json={"movies": {"watched_at": when}})
        return None

    engine, _, clock, requests = await harness(trakt, report_watching=native)
    when = iso_time(int(clock[0] // 60) * 60)
    await engine.accept("completed", event, "native", iso_time(clock[0]))
    await engine.drain(0)
    assert request_failed and not rows
    rows.append(
        {**remote(11, when=when, history_id=99), "action": "scrobble" if native else "watch"}
    )
    clock[0] += 70
    await engine.drain(0)
    assert sum(req.method == "POST" for req in requests) == 1
    account = await engine.get(0, "account")
    local = unit(11)
    local["watches"][0]["watched_at"] = when
    host = Host([local])
    worker = BackgroundImport(engine, host)
    await opt_in(engine, worker)
    await worker.process(0)
    assert len(host.records) == 1, (
        f"independent viewing was skipped; receipt: "
        f"{await engine.outbound_scrobble(0, account, 99, identity(event))}"
    )


async def test_manual_confirm_rechecks_ownership_after_preview(harness):
    when = "2020-01-01T00:00:00Z"
    row = {**remote(11, when=when, history_id=38), "action": "scrobble"}

    def trakt(req):
        if req.url.path == "/sync/history/movies":
            return httpx.Response(200, json=[row], headers={"X-Pagination-Page-Count": "1"})
        if req.url.path == "/sync/last_activities":
            return httpx.Response(200, json={"movies": {"watched_at": when}})
        return None

    engine, _, clock, _ = await harness(trakt)
    local = unit(11)
    ops = Ops([local])
    flow = Transfers(engine, ops)
    task = await drive(flow, await flow.create(0, "import", mode="full"), "ready", clock)
    assert task["total"] == 1
    await engine.remember_outbound_history(
        0, await engine.get(0, "account"), 38, identity({"media": local["media"]})
    )
    await flow.confirm(0, task["id"], task["preview_token"])
    for _ in range(10):
        task = await flow.step(task["id"], 0)
        if task["state"] not in {"running", "scanning"}:
            break
    assert task["state"] == "complete" and task["done"] == 1 and not ops.writes
    assert await engine.get(0, "import_stamp")


@pytest.mark.parametrize("source", ["mark_watched", "history_export"])
@pytest.mark.parametrize("replace_remote", [False, True], ids=["unchanged", "replaced"])
async def test_confirmed_manual_writes_share_the_background_echo_receipt(
    harness, event, source, replace_remote
):
    rows = []
    when = "2020-01-01T00:00:00Z"

    def trakt(req):
        if req.method == "POST" and req.url.path == "/sync/history":
            rows.append({**remote(11, when=when, history_id=38), "action": "watch"})
            return httpx.Response(201, json={"added": {"movies": 1}})
        if req.url.path == "/sync/history/movies":
            return httpx.Response(200, json=rows, headers={"X-Pagination-Page-Count": "1"})
        if req.url.path == "/sync/last_activities":
            return httpx.Response(200, json={"movies": {"watched_at": when}})
        return None

    engine, _, clock, _ = await harness(trakt)
    local = unit(11)
    if source == "mark_watched":
        await engine.set(0, "profile", Preferences(manual_watched=True).model_dump())
        actions = Actions(engine)
        await actions.automatic("marked_played", event, "marked-played", when)
        await actions.drain_once()
    else:
        flow = Transfers(engine, Ops([local]))
        task = await drive(flow, await flow.create(0, "export"), "ready", clock)
        await flow.confirm(0, task["id"], task["preview_token"])
        await drive(flow, task, "complete", clock)
    assert len(rows) == 1
    account = await engine.get(0, "account")
    target = identity({"media": local["media"]})
    assert await engine.outbound_scrobble(0, account, 38, target)
    if replace_remote:
        rows[:] = [{**rows[0], "id": 39}]
    local["watches"][0]["watched_at"] = when
    host = Host([local])
    worker = BackgroundImport(engine, host)
    await opt_in(engine, worker)
    await worker.process(0)
    assert len(host.records) == int(replace_remote)
    assert not await engine.outbound_scrobble(0, await engine.get(0, "account"), 39, target)
