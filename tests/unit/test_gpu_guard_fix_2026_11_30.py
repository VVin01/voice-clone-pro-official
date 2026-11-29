"""Unit tests for GPU Guard Busy-Idle Alert Fix (2026-11-30).

Covers Brief §2 & §3:
1. Phantom FlashBoot worker (`running=1, inProgress=0, inQueue=0, spend_per_hr=0`,
   flat balance) across 30 min of ticks -> zero alerts, `busy_idle_since` stays None,
   and `gpu_busy_idle_no_spend` logs at most once per hour.
2. Real stuck worker (`spend_per_hr=0.39, no jobs`) -> no alert before 600 s,
   exactly one Burmese DM (with `10 မိနစ်ကျော်`, `ရှင့်`, and `$0.39/hr` rate)
   at >= 600 s, and no repeat within the 3600 s throttle (or same unbroken episode).
3. Re-arm -> after Case 2's alert, a tick with `inProgress=1` clears the episode;
   a subsequent `no_jobs + spend` episode alerts again after its own 600 s.
4. Balance-drop settlement-lag evidence -> `spend_per_hr=0` with >= $0.005 drop
   between ticks while `no_jobs` holds at both ticks starts an episode and alerts
   after 600 s of continued evidence (without rate suffix when `spend_per_hr=0`).
5. Job-active suppression -> `spend_per_hr > 0` with `inProgress >= 1` (or `inQueue >= 1`)
   starts no episode and emits no alert.
"""
from __future__ import annotations

import json
import logging
from typing import Any

import httpx
import pytest

from app.config import settings
from app.services import gpu_runpod as gpu_mod
from app.services import hf_pool_ledger as hf_ledger
from app.services import key_rotation as kr_mod
from app.services import queue as queue_mod


@pytest.fixture(autouse=True)
def _isolated_kv(monkeypatch):
    kv: dict[str, str] = {}
    for mod in (kr_mod, hf_ledger, gpu_mod):
        if hasattr(mod, "botsetting_sync_read"):
            monkeypatch.setattr(mod, "botsetting_sync_read", lambda k: kv.get(str(k)))
        if hasattr(mod, "botsetting_sync_write"):
            monkeypatch.setattr(
                mod,
                "botsetting_sync_write",
                lambda k, v: (kv.__setitem__(str(k), str(v)) is None) or True,
            )
        if hasattr(mod, "botsetting_sync_delete"):
            monkeypatch.setattr(
                mod,
                "botsetting_sync_delete",
                lambda k: (kv.pop(str(k), None) is not None) or True,
            )
    for env_k in (
        "RUNPOD_API_KEY",
        "RUNPOD_ENDPOINT_ID",
        "RUNPOD_API_KEY_RESERVE",
        "RUNPOD_ENDPOINT_ID_RESERVE",
    ):
        monkeypatch.delenv(env_k, raising=False)
    monkeypatch.setattr(settings, "gpu_tier_mode", "paid")
    monkeypatch.setattr(settings, "gpu_active_account", "primary")
    monkeypatch.setattr(settings, "gpu_alert_balance_usd", 1.50)
    monkeypatch.setattr(settings, "gpu_low_balance_usd", 0.75)
    monkeypatch.setattr(settings, "gpu_balance_check_interval_s", 300)
    monkeypatch.setattr(settings, "admin_ids_raw", "999999")
    monkeypatch.setattr(settings, "bot_token", "")
    gpu_mod.reset_gpu_state_for_tests()
    gpu_mod.set_client_factory_for_tests(None)
    hf_ledger.reset_ledger_for_tests(clear_store=True)
    queue_mod.reset_fairness_for_tests()
    yield kv
    gpu_mod.set_client_factory_for_tests(None)
    gpu_mod.reset_gpu_state_for_tests()
    hf_ledger.reset_ledger_for_tests(clear_store=True)
    queue_mod.reset_fairness_for_tests()


class FakeBot:
    def __init__(self) -> None:
        self.sent_dms: list[tuple[int, str]] = []

    async def send_message(self, chat_id: int, text: str) -> None:
        self.sent_dms.append((chat_id, text))


class FakeGuardBackend:
    """Controllable RunPod GraphQL + `/health` mock counting API calls."""

    def __init__(
        self,
        *,
        balance_usd: float = 4.98,
        spend_per_hr: float | None = 0.0,
        include_spend_field: bool = True,
        running: int = 1,
        idle: int = 8,
        ready: int = 8,
        in_progress: int = 0,
        in_queue: int = 0,
    ) -> None:
        self.balance_usd = balance_usd
        self.spend_per_hr = spend_per_hr
        self.include_spend_field = include_spend_field
        self.running = running
        self.idle = idle
        self.ready = ready
        self.in_progress = in_progress
        self.in_queue = in_queue
        self.graphql_calls = 0
        self.health_calls = 0
        self.last_graphql_query = ""
        self.acct = gpu_mod.RunPodAccount("primary", "unit-test-nonsecret", "p2qottpynco7iz")

    def handler(self, req: httpx.Request) -> httpx.Response:
        url = str(req.url)
        if "graphql" in url:
            self.graphql_calls += 1
            body = json.loads(req.content.decode("utf-8"))
            self.last_graphql_query = str(body.get("query") or "")
            myself: dict[str, Any] = {"clientBalance": self.balance_usd}
            if self.include_spend_field:
                myself["currentSpendPerHr"] = self.spend_per_hr
            return httpx.Response(200, json={"data": {"myself": myself}})
        self.health_calls += 1
        return httpx.Response(
            200,
            json={
                "jobs": {
                    "completed": 12,
                    "failed": 0,
                    "inProgress": self.in_progress,
                    "inQueue": self.in_queue,
                },
                "workers": {
                    "running": self.running,
                    "idle": self.idle,
                    "ready": self.ready,
                    "initializing": 0,
                    "throttled": 0,
                    "unhealthy": 0,
                },
            },
        )

    def make_client(self) -> gpu_mod.RunPodClient:
        return gpu_mod.RunPodClient(
            self.acct,
            http=httpx.Client(transport=httpx.MockTransport(self.handler)),
        )


@pytest.mark.asyncio
async def test_case1_phantom_running_worker_zero_alerts_and_hourly_log_only(caplog):
    """§3.1: running=1, inProgress=0, inQueue=0, spend_per_hr=0, balance flat ->
    30 min of ticks produce zero alerts, busy_idle_since stays None, single GraphQL
    call fetches both clientBalance & currentSpendPerHr, and phantom log is 1/hr."""
    backend = FakeGuardBackend(
        balance_usd=4.98,
        spend_per_hr=0.0,
        running=1,
        idle=8,
        ready=8,
        in_progress=0,
        in_queue=0,
    )
    client = backend.make_client()
    bot = FakeBot()

    # Check direct client result contract as well.
    bal_res = client.balance()
    assert bal_res is not None
    assert isinstance(bal_res, float)
    assert float(bal_res) == pytest.approx(4.98)
    assert bal_res.spend_per_hr_usd == 0.0
    assert "clientBalance" in backend.last_graphql_query
    assert "currentSpendPerHr" in backend.last_graphql_query
    backend.graphql_calls = 0

    # Simulate 30 minutes of 5-minute guard ticks (t=1000..2800 -> 7 ticks).
    with caplog.at_level(logging.INFO):
        for step in range(7):
            now_ts = 1000.0 + step * 300.0
            summary = await gpu_mod.run_gpu_guard_tick(bot=bot, client=client, now=now_ts)
            assert summary["skipped"] is False
            assert summary["alerts"] == 0
            st = gpu_mod.load_state(force=True)
            assert st["health"]["busy_idle_since"] is None
            assert st["balance"]["spend_per_hr_usd"] == 0.0
            assert isinstance(st["balance"]["spend_per_hr_usd"], float)

    # Exactly 1 GraphQL call per tick (no second API call) and zero owner DMs.
    assert backend.graphql_calls == 7
    assert backend.health_calls == 7
    assert bot.sent_dms == []

    phantom_logs = [
        r.getMessage()
        for r in caplog.records
        if "gpu_busy_idle_no_spend running=1 spend_per_hr=0 — treating as phantom" in r.getMessage()
    ]
    assert len(phantom_logs) == 1

    # After 1 full hour since t=1000 (at t=4600), the informational log emits once more, still 0 DMs.
    with caplog.at_level(logging.INFO):
        s_after_hr = await gpu_mod.run_gpu_guard_tick(bot=bot, client=client, now=4600.0)
    assert s_after_hr["alerts"] == 0
    assert bot.sent_dms == []
    phantom_logs_after = [
        r.getMessage()
        for r in caplog.records
        if "gpu_busy_idle_no_spend running=1 spend_per_hr=0 — treating as phantom" in r.getMessage()
    ]
    assert len(phantom_logs_after) == 2

    # Missing `currentSpendPerHr` field defaults cleanly to 0.0 float.
    backend.include_spend_field = False
    await gpu_mod.run_gpu_guard_tick(bot=bot, client=client, now=5000.0)
    st_missing = gpu_mod.load_state(force=True)
    assert st_missing["balance"]["spend_per_hr_usd"] == 0.0
    assert isinstance(st_missing["balance"]["spend_per_hr_usd"], float)


@pytest.mark.asyncio
async def test_case2_real_stuck_worker_alerts_once_at_600s_with_rate_and_throttles():
    """§3.2: spend_per_hr=0.39, no jobs -> no alert before 600 s; exactly one alert
    at >= 600 s with Burmese 10-min + $0.39/hr rate copy; no repeat within 3600 s."""
    assert gpu_mod.STUCK_WORKER_ALERT_S == 600.0
    backend = FakeGuardBackend(
        balance_usd=4.98,
        spend_per_hr=0.39,
        running=1,
        in_progress=0,
        in_queue=0,
    )
    client = backend.make_client()
    bot = FakeBot()

    # t=1000 (0 s): episode begins, no alert.
    s0 = await gpu_mod.run_gpu_guard_tick(bot=bot, client=client, now=1000.0)
    assert s0["alerts"] == 0
    st0 = gpu_mod.load_state(force=True)
    assert st0["health"]["busy_idle_since"] == pytest.approx(1000.0)
    assert st0["balance"]["spend_per_hr_usd"] == pytest.approx(0.39)

    # t=1300 (300 s < 600 s) & t=1599 (599 s < 600 s): still no alert.
    s1 = await gpu_mod.run_gpu_guard_tick(bot=bot, client=client, now=1300.0)
    assert s1["alerts"] == 0
    s_pre = await gpu_mod.run_gpu_guard_tick(
        bot=bot, client=client, now=1599.0, min_interval_s=0.0
    )
    assert s_pre["alerts"] == 0
    assert bot.sent_dms == []

    # t=1600 (600 s == STUCK_WORKER_ALERT_S): fires exactly ONE alert.
    s_fire = await gpu_mod.run_gpu_guard_tick(
        bot=bot, client=client, now=1600.0, min_interval_s=0.0
    )
    assert s_fire["alerts"] == 1
    assert len(bot.sent_dms) == 1
    chat_id, dm_text = bot.sent_dms[0]
    assert chat_id == 999999
    assert "ရှင့်" in dm_text
    assert "10 မိနစ်ကျော်" in dm_text
    assert " (တစ်နာရီ $0.39 နှုန်းဖြင့် ကုန်နေပါသည်)" in dm_text

    # Ticks throughout the 3600 s throttle window (and beyond in the same unbroken episode) -> no repeat.
    for now_ts in (1900.0, 2500.0, 3400.0, 4600.0, 5199.0, 5600.0):
        s_rep = await gpu_mod.run_gpu_guard_tick(bot=bot, client=client, now=now_ts)
        assert s_rep["alerts"] == 0
    assert len(bot.sent_dms) == 1


@pytest.mark.asyncio
async def test_case3_rearm_after_in_progress_clears_episode_and_alerts_again():
    """§3.3: after Case 2's alert, a tick with inProgress=1 clears the episode;
    a later no-jobs + spend episode alerts again after its own 600 s."""
    backend = FakeGuardBackend(
        balance_usd=4.98,
        spend_per_hr=0.39,
        running=1,
        in_progress=0,
        in_queue=0,
    )
    client = backend.make_client()
    bot = FakeBot()

    # Episode 1: starts at t=1000, alerts once at t=1600.
    await gpu_mod.run_gpu_guard_tick(bot=bot, client=client, now=1000.0)
    await gpu_mod.run_gpu_guard_tick(bot=bot, client=client, now=1300.0)
    s1 = await gpu_mod.run_gpu_guard_tick(bot=bot, client=client, now=1600.0)
    assert s1["alerts"] == 1
    assert len(bot.sent_dms) == 1

    # Active job (`inProgress=1`) clears `busy_idle_since` immediately.
    backend.in_progress = 1
    s_clear = await gpu_mod.run_gpu_guard_tick(bot=bot, client=client, now=5300.0)
    assert s_clear["alerts"] == 0
    st_clear = gpu_mod.load_state(force=True)
    assert st_clear["health"]["busy_idle_since"] is None

    # Later `no_jobs + spend` episode begins at t=5600 -> must wait its own 600 s (until t=6200).
    backend.in_progress = 0
    s_ep2_start = await gpu_mod.run_gpu_guard_tick(bot=bot, client=client, now=5600.0)
    assert s_ep2_start["alerts"] == 0
    assert gpu_mod.load_state(force=True)["health"]["busy_idle_since"] == pytest.approx(5600.0)

    s_ep2_mid = await gpu_mod.run_gpu_guard_tick(bot=bot, client=client, now=5900.0)
    assert s_ep2_mid["alerts"] == 0
    assert len(bot.sent_dms) == 1

    s_ep2_alert = await gpu_mod.run_gpu_guard_tick(bot=bot, client=client, now=6200.0)
    assert s_ep2_alert["alerts"] == 1
    assert len(bot.sent_dms) == 2
    assert " (တစ်နာရီ $0.39 နှုန်းဖြင့် ကုန်နေပါသည်)" in bot.sent_dms[1][1]


@pytest.mark.asyncio
async def test_case4_balance_drop_settlement_lag_evidence_starts_episode_and_alerts():
    """§3.4: spend_per_hr=0, but balance falls >= $0.005 between ticks with no jobs
    at both ticks -> episode starts and alerts after 600 s of continued evidence."""
    backend = FakeGuardBackend(
        balance_usd=5.000,
        spend_per_hr=0.0,
        running=1,
        in_progress=0,
        in_queue=0,
    )
    client = backend.make_client()
    bot = FakeBot()

    # Baseline tick (t=1000): establishes previous balance=$5.000 with no_jobs=True.
    await gpu_mod.run_gpu_guard_tick(bot=bot, client=client, now=1000.0)
    assert gpu_mod.load_state(force=True)["health"]["busy_idle_since"] is None

    # Sub-threshold drop ($0.004 < $0.005) at t=1300 -> no episode.
    backend.balance_usd = 4.996
    await gpu_mod.run_gpu_guard_tick(bot=bot, client=client, now=1300.0)
    assert gpu_mod.load_state(force=True)["health"]["busy_idle_since"] is None

    # Re-anchor at $5.000 while a job is running (`inProgress=1`) at t=1600, then drop $0.020
    # with `no_jobs=True` at t=1900 -> must NOT start episode because `no_jobs` did not hold at BOTH ticks!
    backend.balance_usd = 5.000
    backend.in_progress = 1
    await gpu_mod.run_gpu_guard_tick(bot=bot, client=client, now=1600.0)
    backend.balance_usd = 4.980
    backend.in_progress = 0
    await gpu_mod.run_gpu_guard_tick(bot=bot, client=client, now=1900.0)
    assert gpu_mod.load_state(force=True)["health"]["busy_idle_since"] is None

    # Now `no_jobs` held at t=1900 ($4.980) AND holds at t=2200 ($4.975, exact $0.005 drop) -> episode starts!
    backend.balance_usd = 4.975
    s_start = await gpu_mod.run_gpu_guard_tick(bot=bot, client=client, now=2200.0)
    assert s_start["alerts"] == 0
    st_start = gpu_mod.load_state(force=True)
    assert st_start["health"]["busy_idle_since"] == pytest.approx(2200.0)
    assert st_start["balance"]["prev_usd"] == pytest.approx(4.980)

    # Continued >= $0.005 drops at t=2500 (300 s < 600 s) -> no alert yet; t=2800 (600 s) -> 1 alert!
    backend.balance_usd = 4.970
    s_mid = await gpu_mod.run_gpu_guard_tick(bot=bot, client=client, now=2500.0)
    assert s_mid["alerts"] == 0
    assert bot.sent_dms == []

    backend.balance_usd = 4.965
    s_alert = await gpu_mod.run_gpu_guard_tick(bot=bot, client=client, now=2800.0)
    assert s_alert["alerts"] == 1
    assert len(bot.sent_dms) == 1
    dm_text = bot.sent_dms[0][1]
    assert "ရှင့်" in dm_text
    assert "10 မိနစ်ကျော်" in dm_text
    assert "နှုန်းဖြင့် ကုန်နေပါသည်" not in dm_text  # spend_per_hr == 0 -> omit rate suffix

    # Flat balance on next tick clears the episode cleanly.
    await gpu_mod.run_gpu_guard_tick(bot=bot, client=client, now=3100.0)
    assert gpu_mod.load_state(force=True)["health"]["busy_idle_since"] is None


@pytest.mark.asyncio
async def test_case5_job_active_suppression_no_episode_no_alert():
    """§3.5: spend_per_hr > 0 with inProgress >= 1 (and inQueue >= 1) ->
    no busy-idle episode and zero alerts."""
    backend = FakeGuardBackend(
        balance_usd=4.98,
        spend_per_hr=0.78,
        running=2,
        in_progress=1,
        in_queue=0,
    )
    client = backend.make_client()
    bot = FakeBot()

    for step in range(8):
        now_ts = 1000.0 + step * 300.0
        # Exercise both `inProgress >= 1` and `inQueue >= 1`.
        if step == 6:
            backend.in_progress = 0
            backend.in_queue = 1
        else:
            backend.in_progress = 1
            backend.in_queue = 0
        summary = await gpu_mod.run_gpu_guard_tick(bot=bot, client=client, now=now_ts)
        assert summary["alerts"] == 0
        st = gpu_mod.load_state(force=True)
        assert st["health"]["busy_idle_since"] is None
        assert st["balance"]["spend_per_hr_usd"] == pytest.approx(0.78)

    assert bot.sent_dms == []
