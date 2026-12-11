"""Regression & invariant tests for 2026-12-11 greenlet claim hotfix (Item A)
and HF probe-sweep classifier arity fix (Item B).
"""

from __future__ import annotations

import ast
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from sqlalchemy import event, inspect as sa_inspect
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.config import settings
from app.models.enums import AccountCategory, JobStatus, JobType
from app.models.schema import Base, Job, User
from app.services import hf_calibration as hf_cal
from app.services import hf_pool_ledger as hf_ledger
from app.services import key_rotation as kr_mod
from app.services import queue as queue_mod
from app.services import voice_choice as vc_mod
from app.services import voice_chunking as chunk_mod


@pytest.fixture(autouse=True)
def _isolated_sync_settings(monkeypatch):
    hf_ledger.reset_ledger_for_tests()
    hf_cal.reset_calibration_for_tests()
    store: dict[str, str] = {}
    lock = threading.Lock()

    def _fake_read(key: str):
        with lock:
            return store.get(key)

    def _fake_write(key: str, raw: str) -> bool:
        with lock:
            store[key] = raw
        return True

    def _fake_mutate(key: str, fn, **_kw):
        with lock:
            cur = store.get(key)
            nxt = fn(cur)
            if nxt is not None:
                store[key] = nxt
            return nxt

    for mod in (kr_mod, hf_ledger, hf_cal):
        if hasattr(mod, "botsetting_sync_read"):
            monkeypatch.setattr(mod, "botsetting_sync_read", _fake_read)
        if hasattr(mod, "botsetting_sync_write"):
            monkeypatch.setattr(mod, "botsetting_sync_write", _fake_write)
        if hasattr(mod, "botsetting_sync_mutate"):
            monkeypatch.setattr(mod, "botsetting_sync_mutate", _fake_mutate)

    yield store
    hf_ledger.reset_ledger_for_tests()
    hf_cal.reset_calibration_for_tests()


async def _open_file_db(tmp_path: Path, name: str):
    db_file = tmp_path / name
    eng = create_async_engine(f"sqlite+aiosqlite:///{db_file.as_posix()}", future=True)
    async with eng.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(eng, class_=AsyncSession, expire_on_commit=False)
    return eng, maker


def _seed_hf_tokens(tokens: list[str], *, rem_s: float, now_ts: float) -> None:
    rows = [{"status": "ok", "remaining_s": float(rem_s), "base_s": 300.0} for _ in tokens]
    hf_ledger.reconcile_from_probe_rows(tokens, rows, now_ts=now_ts)


def _make_dp_resumed_free_state(
    *,
    completed_units: int,
    total_units: int,
    needed_gpu_s: float,
    now_ts: float,
) -> str:
    st = vc_mod.new_choice_state(
        vc_mod.KIND_CLONE,
        completed_units=completed_units,
        total_units=total_units,
        needed_gpu_s=needed_gpu_s,
        tier=vc_mod.TIER_FREE,
        park_reason=vc_mod.PARK_REASON_CONGESTION,
        worker_host=vc_mod.current_worker_host(),
    )
    st["choice"] = vc_mod.CHOICE_WAIT
    st["resumed_at"] = now_ts - 5.0
    st["resume_count"] = 1
    return vc_mod.dump_choice_state(st)


# ---------------------------------------------------------------------------
# Item A — MissingGreenlet in claim admission for DP-resumed free clone jobs
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_free_dp_resumed_vox_clone_claims_and_holds_without_missing_greenlet(
    tmp_path, monkeypatch
):
    """Reproduce live incident (job c774c25b / user 5089498274):
    A DP-resumed FREE QUEUED vox clone candidate with deferred input_text reaches
    slice-aware admission via claim_next_queued_job(..., hydrate_winner=False)
    and must hold-or-claim cleanly without MissingGreenlet.
    """
    now_ts = time.time()
    monkeypatch.setattr(settings, "gpu_tier_mode", "paid")
    monkeypatch.setattr(settings, "clone_session_slices_enabled", True)

    # Multi-slice Burmese input text (>1050 chars so slice 0 and slice 1 differ clearly)
    long_text = ("မင်္ဂလာပါ ခင်ဗျာ။ ယနေ့ အသံပွား စမ်းသပ်မှု အတွက် စာကြောင်းရှည်ကြီး ထည့်ထားပါသည်။ " * 14) + (
        "ဒုတိယအပိုင်း စာသား တိုတို။ " * 12
    )
    expected_slices = chunk_mod.plan_session_slices(long_text)
    assert len(expected_slices) >= 2
    completed_u = 1
    rem_slices = expected_slices[completed_u:]
    expected_gate_s = float(max(hf_ledger.session_admission_gate_s(len(s)) for s in rem_slices))
    expected_needed_s = round(
        sum(hf_ledger.session_call_gate_s(len(s)) for s in rem_slices)
        * hf_ledger.PRE_JOB_SAFETY_MULTIPLIER,
        2,
    )

    adm_calls: list[dict] = []
    orig_eval = hf_ledger.evaluate_voxcpm_admission

    def _spy_eval(**kw):
        dec = orig_eval(**kw)
        adm_calls.append({"kw": kw, "admitted": dec.admitted, "reason": dec.reason})
        return dec

    monkeypatch.setattr(hf_ledger, "evaluate_voxcpm_admission", _spy_eval)

    eng, maker = await _open_file_db(tmp_path, "item_a_free_resume.db")
    try:
        async with maker() as seed_s:
            u = User(
                id=5089498274,
                first_name="FreeResume",
                account_category=AccountCategory.FREE.value,
            )
            j = Job(
                id="c774c25b",
                user_id=u.id,
                chat_id=u.id,
                job_type=JobType.VOICE_CLONE.value,
                engine="voxcpm",
                status=JobStatus.QUEUED.value,
                input_text=long_text,
                voice_choice_state=_make_dp_resumed_free_state(
                    completed_units=completed_u,
                    total_units=len(expected_slices),
                    needed_gpu_s=expected_needed_s,
                    now_ts=now_ts,
                ),
                seconds_estimated=45,
                created_at=datetime.now(timezone.utc) - timedelta(minutes=3),
            )
            seed_s.add_all([u, j])
            await seed_s.commit()

        # 1. Pool dry/insufficient -> HOLD in QUEUED (no MissingGreenlet)
        _seed_hf_tokens(["hf_dry_a", "hf_dry_b"], rem_s=5.0, now_ts=now_ts)
        async with maker() as hold_s:
            held = await queue_mod.claim_next_queued_job(
                hold_s,
                engine_filter="voxcpm",
                skip_local_source=False,
                allow_recap=False,
                hydrate_winner=False,
                now_ts=now_ts,
            )
        assert held is None
        assert len(adm_calls) == 1
        assert adm_calls[0]["admitted"] is False
        assert adm_calls[0]["kw"]["gate_s"] == expected_gate_s
        assert adm_calls[0]["kw"]["needed_gpu_s"] == expected_needed_s

        # 2. Pool healthy -> CLAIM to RUNNING with hydrate_winner=False (no MissingGreenlet)
        _seed_hf_tokens(
            [f"hf_ok_{i}" for i in range(6)], rem_s=300.0, now_ts=now_ts
        )
        async with maker() as claim_s:
            claimed = await queue_mod.claim_next_queued_job(
                claim_s,
                engine_filter="voxcpm",
                skip_local_source=False,
                allow_recap=False,
                hydrate_winner=False,
                now_ts=now_ts,
            )
            assert claimed is not None
            assert claimed.id == "c774c25b"
            assert claimed.status == JobStatus.RUNNING.value
            # Verify deferred columns remained unloaded on the hydrate_winner=False candidate
            unloaded = sa_inspect(claimed).unloaded
            assert "input_text" in unloaded
            assert "final_script" in unloaded
            assert "recap_config" in unloaded

        assert len(adm_calls) == 2
        assert adm_calls[1]["admitted"] is True
        assert adm_calls[1]["kw"]["gate_s"] == expected_gate_s
        assert adm_calls[1]["kw"]["needed_gpu_s"] == expected_needed_s
    finally:
        await eng.dispose()


@pytest.mark.asyncio
async def test_paid_dp_resumed_vox_clone_gpu_off_and_cap_guard_sql_diet(
    tmp_path, monkeypatch
):
    """Paid DP-resumed clone with gpu_tier_mode='off' also reaches admission cleanly,
    and active_voxcpm >= MAX_CONCURRENT_VOXCPM_JOBS still skips input_text prefetch SQL.
    """
    now_ts = time.time()
    monkeypatch.setattr(settings, "gpu_tier_mode", "off")
    monkeypatch.setattr(settings, "clone_session_slices_enabled", True)
    _seed_hf_tokens([f"hf_paid_{i}" for i in range(6)], rem_s=300.0, now_ts=now_ts)

    eng, maker = await _open_file_db(tmp_path, "item_a_paid_off_and_cap.db")
    try:
        paid_state = vc_mod.new_choice_state(
            vc_mod.KIND_CLONE,
            completed_units=0,
            total_units=2,
            needed_gpu_s=180.0,
            worker_host=vc_mod.current_worker_host(),
        )
        paid_state["choice"] = vc_mod.CHOICE_WAIT
        paid_state["resumed_at"] = now_ts - 5.0

        now_dt = datetime.now(timezone.utc)
        async with maker() as seed_s:
            seed_s.add_all(
                [
                    User(id=9101, first_name="PaidU", account_category=AccountCategory.PURCHASED.value),
                    User(id=9102, first_name="FreeU", account_category=AccountCategory.FREE.value),
                    User(id=9103, first_name="RunA", account_category=AccountCategory.FREE.value),
                    User(id=9104, first_name="RunB", account_category=AccountCategory.FREE.value),
                    Job(
                        id="run_a",
                        user_id=9103,
                        job_type=JobType.VOICE_CLONE.value,
                        engine="voxcpm",
                        status=JobStatus.RUNNING.value,
                        input_text="running A",
                        created_at=now_dt - timedelta(minutes=10),
                    ),
                    Job(
                        id="run_b",
                        user_id=9104,
                        job_type=JobType.VOICE_CLONE.value,
                        engine="voxcpm",
                        status=JobStatus.RUNNING.value,
                        input_text="running B",
                        created_at=now_dt - timedelta(minutes=9),
                    ),
                    Job(
                        id="free_resumed_cap",
                        user_id=9102,
                        job_type=JobType.VOICE_CLONE.value,
                        engine="voxcpm",
                        status=JobStatus.QUEUED.value,
                        input_text="မင်္ဂလာပါ " * 100,
                        voice_choice_state=_make_dp_resumed_free_state(
                            completed_units=0,
                            total_units=1,
                            needed_gpu_s=90.0,
                            now_ts=now_ts,
                        ),
                        created_at=now_dt - timedelta(minutes=5),
                    ),
                ]
            )
            await seed_s.commit()

        executed_sql: list[str] = []

        @event.listens_for(eng.sync_engine, "before_cursor_execute")
        def _capture(conn, cursor, statement, parameters, context, executemany):
            executed_sql.append(statement)

        # At VoxCPM cap (2 RUNNING): zero input_text SQL should run
        async with maker() as cap_s:
            res_cap = await queue_mod.claim_next_queued_job(
                cap_s, engine_filter="voxcpm", hydrate_winner=False, now_ts=now_ts
            )
        assert res_cap is None
        assert all("jobs.input_text" not in sql.lower() for sql in executed_sql)

        # Free capacity -> add a paid DP-resumed job and claim both cleanly
        async with maker() as mod_s:
            for jid in ("run_a", "run_b"):
                row = await mod_s.get(Job, jid)
                row.status = JobStatus.SUCCESS.value
            mod_s.add(
                Job(
                    id="paid_resumed_gpu_off",
                    user_id=9101,
                    job_type=JobType.VOICE_CLONE.value,
                    engine="voxcpm",
                    status=JobStatus.QUEUED.value,
                    input_text="မင်္ဂလာပါ ခင်ဗျာ။ " * 30,
                    voice_choice_state=vc_mod.dump_choice_state(paid_state),
                    created_at=now_dt - timedelta(minutes=4),
                )
            )
            await mod_s.commit()

        async with maker() as claim_paid_s:
            claimed_paid = await queue_mod.claim_next_queued_job(
                claim_paid_s, engine_filter="voxcpm", hydrate_winner=False, now_ts=now_ts
            )
        assert claimed_paid is not None
        assert claimed_paid.id == "paid_resumed_gpu_off"
    finally:
        await eng.dispose()


# ---------------------------------------------------------------------------
# Item B — HF probe-sweep classifier arity fix & AST arity invariant
# ---------------------------------------------------------------------------


def test_rolling_probe_sweep_timeout_and_transport_paths_no_typeerror(monkeypatch):
    """Rolling probe sweep catches Space timeout & transport exceptions via single-arg
    classifiers without raising TypeError, continues across tokens, and aborts cleanly
    only when consecutive_transport_errors reaches its cap.
    """
    now = 1_700_000_000.0
    t_timeout = "hf_roll_timeout_01"
    t_transport = "hf_roll_transport_02"
    t_ok = "hf_roll_ok_03"
    all_toks = [t_timeout, t_transport, t_ok]

    _seed_hf_tokens(all_toks, rem_s=150.0, now_ts=now - 100_000.0)
    for tok in all_toks:
        hf_ledger.record_token_synthesis_attempt(tok, now_ts=now - 90_000.0)
        hf_ledger.record_success_debit("yunaisbusy/voxcpm2-9", tok, debit_s=30.0, now_ts=now - 90_000.0)

    monkeypatch.setattr(hf_cal, "select_calibration_space", lambda *a, **k: "yunaisbusy/voxcpm2-9")

    attempted: list[str] = []

    class _MixedClient:
        def __init__(self, _space: str, tok: str) -> None:
            self.tok = tok

        def predict(self, api_name: str = "/probe_quota", **_kw):
            attempted.append(self.tok)
            if self.tok == t_timeout:
                # Hits _is_pair_space_timeout(exc) == True (not TimeoutError subclass)
                raise RuntimeError("ZeroGPU queue timeout: no GPU was available")
            if self.tok == t_transport:
                # Hits _is_pair_space_timeout(exc) == False, then _is_pair_transport_error(exc) == True
                raise RuntimeError("502 Bad Gateway from Space proxy")
            return '{"ok": true, "gpu_s": 1.5}'

    res = hf_cal.run_rolling_probe_sweep(
        tokens=all_toks,
        client_factory=lambda sp, tok: _MixedClient(sp, tok),
        max_consecutive_transport_errors=3,
        now_fn=lambda: now,
    )
    assert res["skipped"] is False
    assert res["due_count"] == 3
    assert res["probed_count"] == 1
    assert res["aborted_reason"] is None
    assert attempted == all_toks

    # Second pass: 2 consecutive timeouts hit max_consecutive_transport_errors=2 -> clean abort
    class _AlwaysTimeoutClient:
        def __init__(self, _space: str, tok: str) -> None:
            self.tok = tok

        def predict(self, api_name: str = "/probe_quota", **_kw):
            raise RuntimeError("The upstream Gradio request timed out")

    res_abort = hf_cal.run_rolling_probe_sweep(
        tokens=[t_timeout, t_transport],
        client_factory=lambda sp, tok: _AlwaysTimeoutClient(sp, tok),
        max_consecutive_transport_errors=2,
        now_fn=lambda: now + 10.0,
    )
    assert res_abort["skipped"] is False
    assert res_abort["probed_count"] == 0
    assert res_abort["aborted_reason"] == "transport_errors"


def test_pair_error_classifiers_ast_arity_invariant():
    """No call site of _is_pair_space_timeout or _is_pair_transport_error anywhere in
    app/ or tests/ may pass more positional args than its signature accepts (or unknown kwargs).
    """
    repo_root = Path(__file__).resolve().parents[2]
    vox_path = repo_root / "app" / "services" / "voxcpm_engine.py"
    vox_tree = ast.parse(vox_path.read_text(encoding="utf-8"), filename=str(vox_path))

    targets = {"_is_pair_space_timeout", "_is_pair_transport_error"}
    sigs: dict[str, tuple[int, set[str], bool, bool]] = {}
    for node in ast.walk(vox_tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in targets:
            pos_args = list(node.args.posonlyargs) + list(node.args.args)
            kw_names = {a.arg for a in list(node.args.args) + list(node.args.kwonlyargs)}
            sigs[node.name] = (
                len(pos_args),
                kw_names,
                node.args.vararg is not None,
                node.args.kwarg is not None,
            )

    assert set(sigs.keys()) == targets
    assert sigs["_is_pair_space_timeout"][0] == 1
    assert sigs["_is_pair_transport_error"][0] == 1

    violations: list[str] = []
    call_count_by_name: dict[str, int] = {name: 0 for name in targets}

    for root_dir in (repo_root / "app", repo_root / "tests"):
        for py_file in sorted(root_dir.rglob("*.py")):
            tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call):
                    continue
                fn_name: str | None = None
                if isinstance(node.func, ast.Name) and node.func.id in targets:
                    fn_name = node.func.id
                elif isinstance(node.func, ast.Attribute) and node.func.attr in targets:
                    fn_name = node.func.attr
                if fn_name is None:
                    continue

                call_count_by_name[fn_name] += 1
                max_pos, allowed_kw, has_vararg, has_varkw = sigs[fn_name]
                has_starred = any(isinstance(a, ast.Starred) for a in node.args)
                if has_starred and not has_vararg:
                    violations.append(f"{py_file}:{node.lineno}: starred positional arg in {fn_name}()")
                if not has_vararg and len(node.args) > max_pos:
                    violations.append(
                        f"{py_file}:{node.lineno}: {fn_name}() passed {len(node.args)} positional args, max is {max_pos}"
                    )
                for kw in node.keywords:
                    if kw.arg is None:
                        continue
                    if not has_varkw and kw.arg not in allowed_kw:
                        violations.append(
                            f"{py_file}:{node.lineno}: {fn_name}() passed unknown kwarg {kw.arg!r}"
                        )

    assert violations == [], "Classifier arity/kwarg violations:\n" + "\n".join(violations)
    assert call_count_by_name["_is_pair_space_timeout"] >= 5
    assert call_count_by_name["_is_pair_transport_error"] >= 5
