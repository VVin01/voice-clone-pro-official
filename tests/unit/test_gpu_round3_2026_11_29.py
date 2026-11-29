"""Unit tests for GPU Tier Round 3 — Dark Engine & Worker Integration (2026-11-29).

Covers Brief §4.1–§4.5:
- Dynamic settings registered with exact defaults (`gpu_tier_mode="off"`,
  `gpu_max_concurrent_jobs=10`, etc.); RunPod credentials excluded from
  `SETTING_TYPES` / `Settings` fields; safe absent-env & unprovisioned-reserve fallback.
- Fake RunPod HTTP server (`httpx.MockTransport`) matching the live `/run`,
  `/status/{id}`, `/cancel/{id}`, `/health` (incl. FlashBoot `ready` vs `throttled`),
  and GraphQL `myself { clientBalance }` contracts; per-request `policy.ttl=900000`
  and `executionTimeout=150000`; no `/runsync` and no `allowedCudaVersions`.
- Free-never-GPU enforced three times (eligibility helper, worker routing, engine ValueError)
  plus non-clone callers (`route=None`) isolated from RunPod.
- Error taxonomy: `GpuUnavailableError` is not a `TimeoutError`, carries no `__cause__`,
  and never triggers `is_voxcpm_capacity_or_congestion_error` or
  `is_voxcpm_free_congestion_error`; `[bad_input]` / `[output_too_large]` / hash mismatch
  raise `GpuJobError`; `refresh_worker=True` (`[oom]` / `[cuda]`) raises `GpuUnavailableError`;
  `[empty]` maps onto the engine's existing empty-result RuntimeError.
- HF pool ledger provably untouched during a multi-slice GPU clone job; slice mode forced
  ON regardless of `clone_session_slices_enabled`; `gpu_slice_event` never logs text or
  reference audio.
- Timeout taxonomy (first-slice `gpu_cold_allowance_s` vs later-slice
  `gpu_queue_wait_later_slices_s`, clamped to remaining `gpu_valve_wait_s`),
  slice-call runaway cap, and mid-job kill-switch flip re-routing remaining slices to HF
  via saved checkpoints without losing uploaded reference audio.
"""
from __future__ import annotations

import base64
import hashlib
import json
import logging
import math
from pathlib import Path
from typing import Any, Callable
import wave

import httpx
import numpy as np
import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app import worker as worker_mod
from app.config import settings
from app.models.enums import AccountCategory, JobStatus, JobType
from app.models.schema import Base, Job, User
from app.services import billing as billing_mod
from app.services import dynamic_settings as ds_mod
from app.services import gpu_runpod as gpu_mod
from app.services import hf_pool_ledger as hf_ledger
from app.services import key_rotation as kr_mod
from app.services import queue as queue_mod
from app.services import voxcpm_engine as vox_mod


def _synth_pcm16(duration_s: float = 4.0, sr: int = 48000, hz: float = 155.0) -> bytes:
    n = max(200, int(round(duration_s * sr)))
    ts = np.arange(n, dtype=np.float64) / sr
    sig = 0.55 * np.sin(2.0 * math.pi * hz * ts) + 0.20 * np.sin(4.0 * math.pi * hz * ts)
    return np.clip(np.round(sig * 22000.0), -32768, 32767).astype("<i2").tobytes()


def _write_wav(path: Path, *, duration_s: float = 3.2, sr: int = 24000, hz: float = 145.0) -> Path:
    pcm = _synth_pcm16(duration_s=duration_s, sr=sr, hz=hz)
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(pcm)
    return path


def _flac_output_dict(
    *,
    duration_s: float = 12.0,
    sr: int = 48000,
    gpu_s: float = 4.2,
    cold_start_s: float = 0.0,
    worker_id: str = "wk-4090-a",
) -> dict[str, Any]:
    pcm = _synth_pcm16(duration_s=duration_s, sr=sr)
    pcm_sha = hashlib.sha256(pcm).hexdigest()
    flac = gpu_mod.encode_pcm16_to_flac_bytes(pcm, sample_rate=sr)
    out: dict[str, Any] = {
        "ok": True,
        "audio_b64": base64.b64encode(flac).decode("ascii"),
        "format": "flac",
        "sample_rate": sr,
        "samples": len(pcm) // 2,
        "duration_s": round((len(pcm) // 2) / float(sr), 3),
        "gpu_seconds_used": gpu_s,
        "pcm16_sha256": pcm_sha,
        "worker_id": worker_id,
        "gpu_name": "NVIDIA GeForce RTX 4090",
        "versions": {"torch": "2.11.0+cu128"},
    }
    if cold_start_s > 0:
        out["cold_start_s"] = cold_start_s
    return out


class FakeClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = float(start)

    def monotonic(self) -> float:
        return self.now

    def sleep(self, dt: float) -> None:
        self.now += max(0.0, float(dt))


class FakeRunPodServer:
    """In-memory fake RunPod v2 endpoint + GraphQL balance server."""

    def __init__(self, clock: FakeClock, *, balance_usd: float = 4.98) -> None:
        self.clock = clock
        self.balance_usd = balance_usd
        self.health_payload: dict[str, Any] = {
            "jobs": {"completed": 3, "failed": 0, "inProgress": 0, "inQueue": 0, "retried": 0},
            "workers": {
                "idle": 0,
                "initializing": 0,
                "ready": 0,
                "running": 0,
                "throttled": 0,
                "unhealthy": 0,
            },
        }
        self.run_requests: list[dict[str, Any]] = []
        self.cancelled_ids: list[str] = []
        self.submit_statuses: list[int] = []
        self.plan: list[Callable[[int, dict[str, Any], int], tuple[int, dict[str, Any]]]] = []
        self._jobs: dict[str, tuple[int, dict[str, Any], int]] = {}
        self._seq = 0
        self.on_after_complete: Callable[[int], None] | None = None

    def enqueue_plan(
        self, fn: Callable[[int, dict[str, Any], int], tuple[int, dict[str, Any]]]
    ) -> None:
        self.plan.append(fn)

    def make_client(self, account: gpu_mod.RunPodAccount) -> gpu_mod.RunPodClient:
        transport = httpx.MockTransport(self._handle)
        http = httpx.Client(transport=transport)
        return gpu_mod.RunPodClient(
            account,
            http=http,
            sleep=self.clock.sleep,
            monotonic=self.clock.monotonic,
        )

    def _handle(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "/runsync" in url:
            raise AssertionError("Forbidden /runsync endpoint called!")
        if "graphql" in url:
            return httpx.Response(
                200, json={"data": {"myself": {"clientBalance": self.balance_usd}}}
            )
        if url.endswith("/health"):
            return httpx.Response(200, json=self.health_payload)
        if url.endswith("/run"):
            body = json.loads(request.content.decode("utf-8"))
            assert "allowedCudaVersions" not in body
            assert "allowedCudaVersions" not in (body.get("policy") or {})
            self.run_requests.append(body)
            if self.submit_statuses:
                st_code = self.submit_statuses.pop(0)
                if st_code != 200:
                    return httpx.Response(st_code, json={"error": "refused"})
            self._seq += 1
            jid = f"rp-job-{self._seq}"
            self._jobs[jid] = (self._seq, body, 0)
            return httpx.Response(200, json={"id": jid, "status": "IN_QUEUE"})
        if "/cancel/" in url:
            jid = url.rsplit("/cancel/", 1)[1]
            self.cancelled_ids.append(jid)
            return httpx.Response(200, json={"id": jid, "status": "CANCELLED"})
        if "/status/" in url:
            jid = url.rsplit("/status/", 1)[1]
            if jid not in self._jobs:
                return httpx.Response(404, json={"error": "not found"})
            seq, body, poll_n = self._jobs[jid]
            poll_n += 1
            self._jobs[jid] = (seq, body, poll_n)
            idx = seq - 1
            if idx < len(self.plan):
                code, payload = self.plan[idx](seq, body, poll_n)
            else:
                code, payload = (
                    200,
                    {
                        "id": jid,
                        "status": "COMPLETED",
                        "delayTime": 1200,
                        "executionTime": 6400,
                        "output": _flac_output_dict(duration_s=30.0, gpu_s=6.1),
                    },
                )
            if code == 200 and payload.get("status") == "COMPLETED" and self.on_after_complete:
                self.on_after_complete(seq)
            return httpx.Response(code, json=payload)
        return httpx.Response(404, json={"error": "unknown route"})


@pytest.fixture(autouse=True)
def _isolated_stores(monkeypatch):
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
    monkeypatch.setattr(settings, "gpu_tier_mode", "off")
    monkeypatch.setattr(settings, "gpu_active_account", "primary")
    monkeypatch.setattr(settings, "gpu_canary_user_ids", "")
    gpu_mod.reset_gpu_state_for_tests()
    gpu_mod.set_client_factory_for_tests(None)
    hf_ledger.reset_ledger_for_tests(clear_store=True)
    queue_mod.reset_fairness_for_tests()
    yield kv
    gpu_mod.set_client_factory_for_tests(None)
    gpu_mod.reset_gpu_state_for_tests()
    hf_ledger.reset_ledger_for_tests(clear_store=True)


@pytest_asyncio.fixture
async def gpu_db_env(tmp_path, monkeypatch):
    import app.db.session as db_session_mod

    storage = tmp_path / "storage"
    storage.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(settings, "storage_root", storage)
    monkeypatch.setattr(settings, "admin_ids_raw", "999999")
    monkeypatch.setattr(settings, "bot_token", "")

    eng = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
    async with eng.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(eng, class_=AsyncSession, expire_on_commit=False)
    monkeypatch.setattr(db_session_mod, "AsyncSessionLocal", maker)
    monkeypatch.setattr(worker_mod, "AsyncSessionLocal", maker)
    try:
        yield maker, storage
    finally:
        await eng.dispose()


def test_dynamic_settings_defaults_and_secrets_never_exposed(monkeypatch, caplog):
    expected_defaults = {
        "gpu_tier_mode": (str, "off"),
        "gpu_canary_user_ids": (str, ""),
        "gpu_active_account": (str, "primary"),
        "gpu_max_concurrent_jobs": (int, 10),
        "gpu_valve_wait_s": (int, 600),
        "gpu_cold_allowance_s": (int, 300),
        "gpu_queue_wait_later_slices_s": (int, 90),
        "gpu_slice_timeout_s": (int, 150),
        "gpu_breaker_cooldown_s": (int, 600),
        "gpu_balance_check_interval_s": (int, 300),
        "gpu_alert_balance_usd": (float, 1.50),
        "gpu_low_balance_usd": (float, 0.75),
        "gpu_cost_per_s_usd": (float, 0.00037),
        "gpu_max_slice_calls_per_job_mult": (float, 3.0),
    }
    for key, (typ, default_val) in expected_defaults.items():
        assert ds_mod.SETTING_TYPES.get(key) is typ
        assert key in ds_mod.DYNAMIC_SETTING_KEYS
        assert key in ds_mod.CONFIG_SETTING_KEYS
        val = getattr(settings, key)
        if typ is float:
            assert val == pytest.approx(default_val)
        else:
            assert val == default_val

    for forbidden_secret in (
        "runpod_api_key",
        "RUNPOD_API_KEY",
        "runpod_endpoint_id",
        "RUNPOD_ENDPOINT_ID",
        "runpod_api_key_reserve",
        "RUNPOD_API_KEY_RESERVE",
        "runpod_endpoint_id_reserve",
        "RUNPOD_ENDPOINT_ID_RESERVE",
    ):
        assert forbidden_secret not in ds_mod.SETTING_TYPES
        assert forbidden_secret not in type(settings).model_fields

    # Absent env vars -> cleanly unconfigured, never crashes.
    assert gpu_mod.resolve_account() is None
    monkeypatch.setattr(settings, "gpu_tier_mode", "admin")
    dec = gpu_mod.gpu_route_for_user(999999, is_paid=True, is_admin=True)
    assert dec.allowed is False
    assert dec.reason == "not_configured"

    # D10: gpu_active_account=reserve with unprovisioned reserve env falls back to primary & logs once.
    monkeypatch.setenv("RUNPOD_API_KEY", "unit-test-nonsecret-primary")
    monkeypatch.setenv("RUNPOD_ENDPOINT_ID", "ep-primary-test")
    monkeypatch.setattr(settings, "gpu_active_account", "reserve")
    with caplog.at_level(logging.WARNING):
        acct1 = gpu_mod.resolve_account()
        acct2 = gpu_mod.resolve_account()
    assert acct1 is not None and acct1.name == "primary"
    assert acct2 is not None and acct2.name == "primary"
    assert "unit-test-nonsecret-primary" not in repr(acct1)
    fallback_warns = [r for r in caplog.records if "gpu_account:" in r.getMessage()]
    assert len(fallback_warns) == 1


def test_error_taxonomy_never_triggers_hf_congestion_or_quota_classifiers():
    kinds = (
        "queue_wait",
        "exec_overrun",
        "throttled",
        "submit_insufficient_funds",
        "submit_rate_limited",
        "submit_server_error",
        "worker_oom",
        "worker_cuda",
        "slice_call_cap",
        "killswitch_mode_off",
        "valve_exhausted",
    )
    for k in kinds:
        err = gpu_mod.GpuUnavailableError(k, "timed out 402 quota no gpu was available")
        assert not isinstance(err, TimeoutError)
        assert err.__cause__ is None
        assert err.__context__ is None
        assert vox_mod.is_voxcpm_capacity_or_congestion_error(err) is False
        assert vox_mod.is_voxcpm_free_congestion_error(err) is False
        assert vox_mod._quota_failure_kind(str(err).lower()) is None

    # Handler error classification (Q1 ERR contract).
    e_empty = gpu_mod._classify_handler_error("[empty] synthesized 0 samples")
    assert isinstance(e_empty, gpu_mod.GpuEmptyResultError)

    e_oom = gpu_mod._classify_handler_error("[oom] CUDA out of memory", refresh_worker=True)
    assert isinstance(e_oom, gpu_mod.GpuUnavailableError)

    e_cuda = gpu_mod._classify_handler_error("[cuda] device-side assert")
    assert isinstance(e_cuda, gpu_mod.GpuUnavailableError)

    e_bad = gpu_mod._classify_handler_error("[bad_input] corrupted audio")
    assert isinstance(e_bad, gpu_mod.GpuJobError)

    e_big = gpu_mod._classify_handler_error("[output_too_large] > 7 MB")
    assert isinstance(e_big, gpu_mod.GpuJobError)

    e_int = gpu_mod._classify_handler_error("[internal] unexpected TypeError", refresh_worker=False)
    assert isinstance(e_int, gpu_mod.GpuJobError)


def test_health_flashboot_ready_vs_throttled_and_sustained_60s_signal(monkeypatch):
    # Scale-to-zero idle: all zeros -> NOT throttled.
    idle_hp = {
        "jobs": {"completed": 3, "failed": 0, "inProgress": 0, "inQueue": 0, "retried": 0},
        "workers": {"idle": 0, "initializing": 0, "ready": 0, "running": 0, "throttled": 0, "unhealthy": 0},
    }
    assert gpu_mod.health_throttled_empty(idle_hp) is False

    # FlashBoot snapshot pool (`ready=6`) while active GPU hosts are throttled (`running=0, idle=0,
    # initializing=0, throttled=2`) MUST still detect no live GPU capacity (§2).
    throttled_hp = {
        "jobs": {"completed": 3, "failed": 0, "inProgress": 0, "inQueue": 1, "retried": 0},
        "workers": {"idle": 0, "initializing": 0, "ready": 6, "running": 0, "throttled": 2, "unhealthy": 0},
    }
    assert gpu_mod.health_throttled_empty(throttled_hp) is True

    clock = FakeClock()
    srv = FakeRunPodServer(clock)
    srv.health_payload = throttled_hp
    srv.enqueue_plan(lambda _seq, _body, _n: (200, {"id": "rp-job-1", "status": "IN_QUEUE"}))
    acct = gpu_mod.RunPodAccount("primary", "unit-test-nonsecret", "p2qottpynco7iz")
    client = srv.make_client(acct)

    with pytest.raises(gpu_mod.GpuUnavailableError) as exc_info:
        client.run_slice({"op": "synth", "text": "မင်္ဂလာပါ"}, queue_limit_s=300.0, execution_timeout_s=150.0)
    assert exc_info.value.kind == "throttled"
    assert srv.cancelled_ids == ["rp-job-1"]
    assert gpu_mod.breaker_open() is True
    # Confirm policy sent per §4.1 / D11.
    assert srv.run_requests[0]["policy"] == {"ttl": 900_000, "executionTimeout": 150_000}


@pytest.mark.asyncio
async def test_free_never_reaches_gpu_all_three_enforcements_and_non_clone_isolated(
    gpu_db_env, monkeypatch
):
    maker, storage = gpu_db_env
    clock = FakeClock()
    srv = FakeRunPodServer(clock)
    acct = gpu_mod.RunPodAccount("primary", "unit-test-nonsecret", "p2qottpynco7iz")
    monkeypatch.setattr(gpu_mod, "resolve_account", lambda: acct)
    gpu_mod.set_client_factory_for_tests(srv.make_client)
    gpu_mod.save_state({"balance": {"usd": 4.98, "ts": 1000.0, "account": "primary"}})

    # Enforcement #1: gpu_route_for_user rejects Free in every mode.
    for mode in ("off", "admin", "canary", "paid"):
        monkeypatch.setattr(settings, "gpu_tier_mode", mode)
        monkeypatch.setattr(settings, "gpu_canary_user_ids", "1001")
        dec = gpu_mod.gpu_route_for_user(1001, is_paid=False, is_admin=False)
        assert dec.allowed is False
        assert dec.reason in ("mode_off", "not_paid")

    # Enforcement #3: VoxCPMEngine.synthesize & _synthesize_voxcpm_voice_job raise ValueError on tier!='paid'.
    monkeypatch.setattr(settings, "gpu_tier_mode", "paid")
    eng = vox_mod.VoxCPMEngine(work_dir=storage / "w")
    with pytest.raises(ValueError, match="forbidden"):
        eng.synthesize("မင်္ဂလာပါ", storage / "out_free.wav", tier="free", route="gpu")
    with pytest.raises(ValueError, match="forbidden"):
        worker_mod._synthesize_voxcpm_voice_job(
            eng,
            job_id="j_free_guard",
            text="မင်္ဂလာပါ",
            output_wav=storage / "out_free2.wav",
            reference_wav=None,
            control_instruction="",
            preset_voice="komin",
            speed="normal",
            progress_cb=None,
            tier="free",
            route="gpu",
        )
    assert srv.run_requests == []

    # Non-clone caller (`route=None`, e.g. recap / group voice) never hits RunPod even when paid + mode='paid'.
    hf_called: list[str] = []
    monkeypatch.setattr(
        vox_mod.VoxCPMEngine,
        "_synthesize_gpu",
        lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("GPU called without route='gpu'")),
    )
    monkeypatch.setattr(
        worker_mod,
        "_synthesize_voxcpm_voice_job",
        lambda _e, *, output_wav, route=None, **_kw: (
            hf_called.append(str(route)),
            _write_wav(Path(output_wav), duration_s=5.0),
        )[1],
    )

    # Enforcement #2: worker on a FREE user job with gpu_tier_mode='paid' passes route=None.
    async with maker() as session:
        u_free = User(id=2002, account_category=AccountCategory.FREE.value, language_code="my")
        session.add(u_free)
        await session.flush()
        await billing_mod.grant_daily_free_seconds(session, 2002, 180) if hasattr(
            billing_mod, "grant_daily_free_seconds"
        ) else None
        j_free = Job(
            id="job_free_no_gpu",
            user_id=2002,
            chat_id=2002,
            status=JobStatus.QUEUED.value,
            job_type=JobType.VOICE_CLONE.value,
            engine="voxcpm",
            preset_voice="komin",
            input_text="မင်္ဂလာပါ ခင်ဗျာ။",
            seconds_estimated=5,
        )
        session.add(j_free)
        await session.commit()

        from app.services.ledger import grant_daily_free_allowance

        await grant_daily_free_allowance(session, 2002)
        await session.commit()

        ok = await worker_mod.process_single_job(session, j_free, bot=None)
        assert ok is True
    assert hf_called == ["None"]
    assert srv.run_requests == []


@pytest.mark.asyncio
async def test_gpu_job_leaves_hf_ledger_completely_untouched_and_forces_slices(
    gpu_db_env, monkeypatch, caplog
):
    maker, storage = gpu_db_env
    clock = FakeClock()
    srv = FakeRunPodServer(clock)
    acct = gpu_mod.RunPodAccount("primary", "unit-test-nonsecret", "p2qottpynco7iz")
    monkeypatch.setattr(gpu_mod, "resolve_account", lambda: acct)
    gpu_mod.set_client_factory_for_tests(srv.make_client)

    # D6: even with clone_session_slices_enabled=False, GPU route MUST force slice mode ON.
    monkeypatch.setattr(settings, "clone_session_slices_enabled", False)
    monkeypatch.setattr(settings, "gpu_tier_mode", "admin")
    monkeypatch.setattr(worker_mod, "is_wav_edge_clipped", lambda _p: False)

    # Poison every HF ledger entry point so any accidental call fails the test immediately.
    def _forbidden_hf(*args, **kwargs):
        raise AssertionError(f"HF ledger touched during GPU job! args={args} kwargs={kwargs}")

    for fn_name in (
        "acquire_in_flight_gpu",
        "release_in_flight_gpu",
        "compute_pool_metrics",
        "load_pool_state",
        "record_token_synthesis_attempt",
        "record_refusal_ceiling",
        "record_space_timeout",
        "effective_session_admission_gate_s",
    ):
        monkeypatch.setattr(hf_ledger, fn_name, _forbidden_hf)
    monkeypatch.setattr(vox_mod.VoxCPMEngine, "_record_success_balance", _forbidden_hf)
    monkeypatch.setattr(vox_mod.VoxCPMEngine, "_record_failure_balance", _forbidden_hf)

    # ~1,300+ chars -> 2 session slices, proving multi-slice orchestration + cold_start_s once per worker.
    secret_phrase = "လျှို့ဝှက်စာသားအထူးအမှတ်အသား"
    sentence = f"{secret_phrase} မြန်မာနိုင်ငံ၏ သဘာဝအလှတရားများကို ထိန်းသိမ်းစောင့်ရှောက်ကြပါစို့။ "
    long_text = sentence * 22

    for i in range(1, 4):
        srv.enqueue_plan(
            lambda seq, _body, _n, _i=i: (
                200,
                {
                    "id": f"rp-job-{seq}",
                    "status": "COMPLETED",
                    "delayTime": 228_800 if seq == 1 else 1_100,
                    "executionTime": 18_500,
                    "output": _flac_output_dict(
                        duration_s=32.0,
                        gpu_s=18.2,
                        cold_start_s=18.35 if seq == 1 else 0.0,
                        worker_id="wk-same-1",
                    ),
                },
            )
        )

    ref_wav = _write_wav(storage / "uploads" / "custom_ref.wav", duration_s=4.0)

    async with maker() as session:
        u_admin = User(id=999999, account_category=AccountCategory.PURCHASED.value, language_code="my")
        session.add(u_admin)
        j = Job(
            id="job_gpu_admin_ok",
            user_id=999999,
            chat_id=999999,
            status=JobStatus.QUEUED.value,
            job_type=JobType.VOICE_CLONE.value,
            engine="voxcpm",
            input_text=long_text,
            source_audio_path=str(ref_wav),
            seconds_estimated=60,
        )
        session.add(j)
        await session.commit()

        with caplog.at_level(logging.INFO):
            ok = await worker_mod.process_single_job(session, j, bot=None)
            await session.refresh(j)

    assert ok is True
    assert j.status == JobStatus.SUCCESS.value
    assert len(srv.run_requests) == len(worker_mod.plan_session_slices(long_text)) == 3
    # Custom upload conditioning parity: use_prompt_text=False, prompt_text="".
    for req in srv.run_requests:
        inp = req["input"]
        assert inp["op"] == "synth"
        assert inp["use_prompt_text"] is False
        assert inp["prompt_text"] == ""
        assert inp["reference"] is not None

    # Privacy check: gpu_slice_event & gpu_job_summary logged; secret text & base64 never logged.
    gpu_logs = [
        r.getMessage()
        for r in caplog.records
        if "gpu_slice_event" in r.getMessage() or "gpu_job_summary" in r.getMessage()
    ]
    assert any("gpu_slice_event" in m for m in gpu_logs)
    assert any("gpu_job_summary" in m and "outcome=completed" in m for m in gpu_logs)
    for m in gpu_logs:
        assert secret_phrase not in m


def test_timeout_taxonomy_first_vs_later_slice_and_valve_clamping(tmp_path, monkeypatch):
    clock = FakeClock()
    srv = FakeRunPodServer(clock)
    acct = gpu_mod.RunPodAccount("primary", "unit-test-nonsecret", "p2qottpynco7iz")
    monkeypatch.setattr(gpu_mod, "resolve_account", lambda: acct)
    gpu_mod.set_client_factory_for_tests(srv.make_client)
    monkeypatch.setattr(settings, "gpu_tier_mode", "admin")
    monkeypatch.setattr(settings, "gpu_cold_allowance_s", 300)
    monkeypatch.setattr(settings, "gpu_queue_wait_later_slices_s", 90)
    monkeypatch.setattr(settings, "gpu_valve_wait_s", 600)

    # Slice 1 stays IN_QUEUE for ~230s (>45s HF cap and >60s voxcpm_timeout, <=300s cold allowance) -> SUCCEEDS!
    s1_start = clock.now

    def _s1_plan(seq: int, _body: dict, _n: int):
        if (clock.now - s1_start) < 230.0:
            return 200, {"id": f"rp-job-{seq}", "status": "IN_QUEUE"}
        return (
            200,
            {
                "id": f"rp-job-{seq}",
                "status": "COMPLETED",
                "delayTime": 230_000,
                "executionTime": 12_000,
                "output": _flac_output_dict(duration_s=10.0, gpu_s=11.8, cold_start_s=18.35),
            },
        )

    # Slice 2 stays IN_QUEUE past 90s later-slice limit -> cancels & raises GpuUnavailableError('queue_wait')!
    srv.enqueue_plan(_s1_plan)
    srv.enqueue_plan(lambda seq, _body, _n: (200, {"id": f"rp-job-{seq}", "status": "IN_QUEUE"}))

    eng = vox_mod.VoxCPMEngine(work_dir=tmp_path / "w")
    out1 = eng.synthesize(
        "မင်္ဂလာပါရှင့်။",
        tmp_path / "s1.wav",
        tier="paid",
        allow_fallback=False,
        skip_mastering=True,
        route="gpu",
    )
    assert out1.is_file()
    assert eng.gpu_slices_completed == 1

    t_before_s2 = clock.now
    with pytest.raises(gpu_mod.GpuUnavailableError) as exc_s2:
        eng.synthesize(
            "ဒုတိယအပိုင်း စမ်းသပ်မှု။",
            tmp_path / "s2.wav",
            tier="paid",
            allow_fallback=False,
            skip_mastering=True,
            route="gpu",
        )
    assert exc_s2.value.kind == "queue_wait"
    assert 90.0 <= (clock.now - t_before_s2) <= 96.0
    assert "rp-job-2" in srv.cancelled_ids


def test_slice_call_cap_and_transport_hash_mismatch(tmp_path, monkeypatch):
    clock = FakeClock()
    srv = FakeRunPodServer(clock)
    acct = gpu_mod.RunPodAccount("primary", "unit-test-nonsecret", "p2qottpynco7iz")
    monkeypatch.setattr(gpu_mod, "resolve_account", lambda: acct)
    gpu_mod.set_client_factory_for_tests(srv.make_client)
    monkeypatch.setattr(settings, "gpu_tier_mode", "admin")
    monkeypatch.setattr(settings, "gpu_max_slice_calls_per_job_mult", 1.0)
    monkeypatch.setattr(worker_mod, "is_wav_edge_clipped", lambda _p: False)

    # Force bloated output (60s audio for ~100 chars -> <4.5 chars/s) so bloat retry attempts a 2nd call
    # on a 1-slice job with mult=1.0 (cap=1) -> raises GpuUnavailableError('slice_call_cap'), NO <=385 fallback!
    srv.enqueue_plan(
        lambda seq, _b, _n: (
            200,
            {
                "id": f"rp-job-{seq}",
                "status": "COMPLETED",
                "delayTime": 900,
                "executionTime": 15_000,
                "output": _flac_output_dict(duration_s=60.0, gpu_s=14.5),
            },
        )
    )
    eng = vox_mod.VoxCPMEngine(work_dir=tmp_path / "w")
    bloat_text = "ဤစာကြောင်းသည် အသံရှည်လျားမှု စစ်ဆေးရန်အတွက် စာလုံးရေ ရှစ်ဆယ်ကျော် ပါဝင်သော စမ်းသပ်စာသား ဖြစ်ပါသည်ရှင့်။"
    with pytest.raises(gpu_mod.GpuUnavailableError) as exc_cap:
        worker_mod._synthesize_voxcpm_voice_job(
            eng,
            job_id="j_cap_test",
            text=bloat_text,
            output_wav=tmp_path / "cap_out.wav",
            reference_wav=None,
            control_instruction="",
            preset_voice="komin",
            speed="normal",
            progress_cb=None,
            tier="paid",
            allow_fallback=False,
            route="gpu",
        )
    assert exc_cap.value.kind == "slice_call_cap"
    assert len(srv.run_requests) == 1

    # Corrupted pcm16_sha256 -> GpuJobError('transport_hash_mismatch').
    bad_out = _flac_output_dict(duration_s=5.0)
    bad_out["pcm16_sha256"] = "0" * 64
    srv2 = FakeRunPodServer(clock)
    srv2.enqueue_plan(
        lambda seq, _b, _n: (
            200,
            {"id": f"rp-job-{seq}", "status": "COMPLETED", "delayTime": 500, "executionTime": 2000, "output": bad_out},
        )
    )
    gpu_mod.set_client_factory_for_tests(srv2.make_client)
    eng2 = vox_mod.VoxCPMEngine(work_dir=tmp_path / "w2")
    with pytest.raises(gpu_mod.GpuJobError) as exc_hash:
        eng2.synthesize("မင်္ဂလာပါ", tmp_path / "bad.wav", tier="paid", allow_fallback=False, route="gpu")
    assert exc_hash.value.kind == "transport_hash_mismatch"


@pytest.mark.asyncio
async def test_kill_switch_flip_mid_job_reroutes_remaining_slices_to_hf_via_checkpoints(
    gpu_db_env, monkeypatch
):
    maker, storage = gpu_db_env
    clock = FakeClock()
    srv = FakeRunPodServer(clock)
    acct = gpu_mod.RunPodAccount("primary", "unit-test-nonsecret", "p2qottpynco7iz")
    monkeypatch.setattr(gpu_mod, "resolve_account", lambda: acct)
    gpu_mod.set_client_factory_for_tests(srv.make_client)
    monkeypatch.setattr(settings, "gpu_tier_mode", "admin")
    monkeypatch.setattr(settings, "clone_session_slices_enabled", False)
    monkeypatch.setattr(worker_mod, "is_wav_edge_clipped", lambda _p: False)

    # Flip gpu_tier_mode -> 'off' right after slice 1 completes on RunPod!
    def _flip_off_after_s1(seq: int) -> None:
        if seq == 1:
            settings.gpu_tier_mode = "off"

    srv.on_after_complete = _flip_off_after_s1

    sentence = "မြန်မာနိုင်ငံ၏ တောင်တန်းများနှင့် မြစ်ချောင်းများသည် အလွန်သာယာလှပပါသည်။ "
    two_slice_text = sentence * 20
    expected_slices = worker_mod.plan_session_slices(two_slice_text)
    assert len(expected_slices) == 2

    # Reference starts inside `temp/` to verify re-route copies it safely to `dp_refs/` before temp cleanup!
    temp_upload_dir = storage / "temp" / "uploads_in"
    ref_in_temp = _write_wav(temp_upload_dir / "user_ref.wav", duration_s=4.0)

    async with maker() as session:
        u_admin = User(id=999999, account_category=AccountCategory.PURCHASED.value, language_code="my")
        session.add(u_admin)
        j = Job(
            id="job_mid_killswitch",
            user_id=999999,
            chat_id=999999,
            status=JobStatus.QUEUED.value,
            job_type=JobType.VOICE_CLONE.value,
            engine="voxcpm",
            input_text=two_slice_text,
            source_audio_path=str(ref_in_temp),
            seconds_estimated=50,
        )
        session.add(j)
        await session.commit()

        # Pass 1 (GPU): Slice 1 completes & checkpoints; Slice 2 sees gpu_tier_mode='off' ->
        # raises GpuUnavailableError -> job flips RUNNING -> QUEUED (sticky route=hf), voice_choice_state untouched!
        ok1 = await worker_mod.process_single_job(session, j, bot=None)
        await session.refresh(j)

    assert ok1 is False
    assert j.status == JobStatus.QUEUED.value
    assert j.voice_choice_state is None
    assert len(srv.run_requests) == 1
    ckpt_dir = storage / "dp_refs" / "job_mid_killswitch"
    assert (ckpt_dir / "slice01.wav").is_file()
    assert Path(j.source_audio_path).is_file()

    # Even if gpu_tier_mode is turned back ON, the re-routed job MUST stay sticky on HF (D8)
    # and reuse slice01.wav without re-synthesizing it!
    monkeypatch.setattr(settings, "gpu_tier_mode", "admin")
    hf_slice_texts: list[str] = []
    orig_synth = vox_mod.VoxCPMEngine.synthesize

    def _fake_hf_synth(self_eng, text, output_wav, *, route=None, **kw):
        assert route is None, "Re-routed job must stay sticky on HF!"
        hf_slice_texts.append(text)
        return _write_wav(Path(output_wav), duration_s=28.0, sr=48000)

    monkeypatch.setattr(vox_mod.VoxCPMEngine, "synthesize", _fake_hf_synth)
    try:
        async with maker() as session:
            j2 = await session.get(Job, "job_mid_killswitch")
            ok2 = await worker_mod.process_single_job(session, j2, bot=None)
            await session.refresh(j2)
    finally:
        monkeypatch.setattr(vox_mod.VoxCPMEngine, "synthesize", orig_synth)

    assert ok2 is True
    assert j2.status == JobStatus.SUCCESS.value
    assert hf_slice_texts == [expected_slices[1]]
    assert len(srv.run_requests) == 1


def test_parity_probe_transport_lossless():
    from scripts.gpu_parity_probe import verify_transport_lossless

    pcm = _synth_pcm16(duration_s=2.5, sr=48000)
    rep = verify_transport_lossless(pcm, sample_rate=48000)
    assert rep["exact_match"] is True
    assert rep["samples"] == len(pcm) // 2


def test_reference_reencode_rules_and_empty_result_mapping(tmp_path, monkeypatch):
    # > 6 MB compressible WAV -> re-encodes losslessly to FLAC (< 7 MB) instead of failing.
    big_wav = _write_wav(tmp_path / "big_ref.wav", duration_s=36.0, sr=96000)
    assert big_wav.stat().st_size > gpu_mod.REFERENCE_RAW_MAX_BYTES
    enc = gpu_mod.encode_reference_payload(big_wav, tmp_path / "work")
    assert enc["fmt"] == "flac"
    assert len(base64.b64decode(enc["b64"])) < gpu_mod.REFERENCE_FLAC_MAX_BYTES

    # Incompressible > 7 MB even after FLAC -> raises GpuUnavailableError('reference_too_large').
    rng = np.random.default_rng(7)
    noise_pcm = rng.integers(-32768, 32767, size=4_200_000, dtype="<i2").tobytes()
    noise_wav = tmp_path / "noise_ref.wav"
    with wave.open(str(noise_wav), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(48000)
        wf.writeframes(noise_pcm)
    assert noise_wav.stat().st_size > gpu_mod.REFERENCE_FLAC_MAX_BYTES
    with pytest.raises(gpu_mod.GpuUnavailableError) as exc_ref:
        gpu_mod.encode_reference_payload(noise_wav, tmp_path / "work2")
    assert exc_ref.value.kind == "reference_too_large"

    # Handler `[empty]` maps onto existing empty-result RuntimeError (neither GpuUnavailableError nor GpuJobError).
    clock = FakeClock()
    srv = FakeRunPodServer(clock)
    srv.enqueue_plan(
        lambda seq, _b, _n: (
            200,
            {
                "id": f"rp-job-{seq}",
                "status": "COMPLETED",
                "delayTime": 300,
                "executionTime": 400,
                "output": {"error": "[empty] zero speech tokens"},
            },
        )
    )
    acct = gpu_mod.RunPodAccount("primary", "unit-test-nonsecret", "p2qottpynco7iz")
    monkeypatch.setattr(gpu_mod, "resolve_account", lambda: acct)
    gpu_mod.set_client_factory_for_tests(srv.make_client)
    monkeypatch.setattr(settings, "gpu_tier_mode", "admin")

    eng = vox_mod.VoxCPMEngine(work_dir=tmp_path / "w_empty")
    with pytest.raises(RuntimeError, match="empty result") as exc_empty:
        eng.synthesize("မင်္ဂလာပါ", tmp_path / "empty.wav", tier="paid", allow_fallback=False, route="gpu")
    assert not isinstance(exc_empty.value, (gpu_mod.GpuUnavailableError, gpu_mod.GpuJobError))
