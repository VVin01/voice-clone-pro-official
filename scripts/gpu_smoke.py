#!/usr/bin/env python3
"""GPU Tier smoke probe against the configured RunPod Serverless endpoint (Round 3 §4.5).

Runs:
1. Initial live balance read (`myself { clientBalance }`) + `/health` snapshot.
2. Optional `op="warm"` call (prints delay, execution, cold_start_s, worker_id).
3. One short Burmese synthesis call (voice design or `--preset` / `--ref`),
   decoding the FLAC response losslessly and verifying `pcm16_sha256`.
4. Final balance read + measured balance delta vs `job_cost_estimate_usd`.

Secrets (`RUNPOD_API_KEY`, `RUNPOD_ENDPOINT_ID`) are read strictly from the
environment via `app.services.gpu_runpod`.
"""
from __future__ import annotations

import argparse
import json
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.services import gpu_runpod as gpu_mod
from app.services.curated_voices import get_curated_voice, get_persona_reference
from app.services.voxcpm_engine import DEFAULT_BURMESE_CONTROL, DEFAULT_CLONE_FIDELITY_CONTROL


DEFAULT_SMOKE_TEXT = (
    "မင်္ဂလာပါရှင့်။ ယနေ့ အသံစမ်းသပ်မှုကို အောင်မြင်စွာ လုပ်ဆောင်နေပါသည်။"
)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="RunPod Serverless VoxCPM2 smoke probe.")
    ap.add_argument("--text", default=DEFAULT_SMOKE_TEXT, help="Short Burmese text to synthesize.")
    ap.add_argument("--preset", default="", help="Optional curated persona slug (e.g. komin, mahnin).")
    ap.add_argument("--ref", default="", help="Optional custom reference WAV/FLAC path.")
    ap.add_argument("--out", default="", help="Optional path to save decoded 48 kHz WAV.")
    ap.add_argument("--skip-warm", action="store_true", help="Skip the initial op=warm call.")
    ap.add_argument("--seed", type=int, default=None, help="Optional RNG seed for reproducibility.")
    args = ap.parse_args(argv)

    client = gpu_mod.make_client()
    if client is None:
        print("ERROR: RUNPOD_API_KEY / RUNPOD_ENDPOINT_ID not configured in environment.", file=sys.stderr)
        return 2

    try:
        bal_before = client.balance()
        hp = client.health()
        print(
            json.dumps(
                {
                    "stage": "preflight",
                    "account": client.account.name,
                    "endpoint_id": client.account.endpoint_id,
                    "balance_before_usd": bal_before,
                    "health": hp,
                },
                ensure_ascii=False,
            )
        )

        total_exec_s = 0.0
        total_cold_s = 0.0
        seen_workers: set[str] = set()

        if not args.skip_warm:
            t0 = time.perf_counter()
            warm_res = client.run_slice(
                {"op": "warm"},
                queue_limit_s=gpu_mod.cold_allowance_s(),
                execution_timeout_s=gpu_mod.slice_timeout_s(),
            )
            wall_s = round(time.perf_counter() - t0, 3)
            w_cold = float(warm_res.output.get("cold_start_s") or 0.0)
            wk = str(warm_res.output.get("worker_id") or "")
            if w_cold > 0 and wk not in seen_workers:
                seen_workers.add(wk or "__warm__")
                total_cold_s += w_cold
            total_exec_s += warm_res.execution_s
            print(
                json.dumps(
                    {
                        "stage": "warm",
                        "job_id": warm_res.job_id,
                        "wall_s": wall_s,
                        "delay_s": warm_res.delay_s,
                        "execution_s": warm_res.execution_s,
                        "cold_start_s": w_cold,
                        "worker_id": wk,
                        "gpu_name": warm_res.output.get("gpu_name"),
                    },
                    ensure_ascii=False,
                )
            )

        with tempfile.TemporaryDirectory(prefix="vcp_gpu_smoke_") as tmp:
            tmp_dir = Path(tmp)
            ref_payload = None
            prompt_text = ""
            use_pt = False
            control = DEFAULT_BURMESE_CONTROL
            cfg_val = 2.0

            if args.ref:
                ref_p = Path(args.ref)
                ref_payload = gpu_mod.encode_reference_payload(ref_p, tmp_dir)
                control = DEFAULT_CLONE_FIDELITY_CONTROL
                use_pt = False
                prompt_text = ""
            elif args.preset:
                p_info = get_curated_voice(args.preset) or {}
                control = str(p_info.get("control_instruction") or control)
                cfg_val = float(p_info.get("cfg_value") or cfg_val)
                p_ref_path, p_ref_text = get_persona_reference(args.preset)
                if p_ref_path and Path(p_ref_path).is_file():
                    ref_payload = gpu_mod.encode_reference_payload(Path(p_ref_path), tmp_dir)
                    prompt_text = str(p_ref_text or "")
                    use_pt = bool(prompt_text.strip())
                    if use_pt:
                        control = ""

            payload: dict = {
                "op": "synth",
                "text": args.text,
                "control_instruction": control,
                "cfg_value": cfg_val,
                "do_normalize": True,
                "use_prompt_text": use_pt,
                "prompt_text": prompt_text,
                "reference": ref_payload,
            }
            if args.seed is not None:
                payload["seed"] = int(args.seed)

            t1 = time.perf_counter()
            res = client.run_slice(
                payload,
                queue_limit_s=gpu_mod.cold_allowance_s() if args.skip_warm else gpu_mod.later_slice_queue_wait_s(),
                execution_timeout_s=gpu_mod.slice_timeout_s(),
            )
            synth_wall_s = round(time.perf_counter() - t1, 3)

            out_wav = Path(args.out).resolve() if args.out else (tmp_dir / "smoke_out.wav")
            sr, samples, digest = gpu_mod.decode_audio_to_wav(
                str(res.output.get("audio_b64") or ""),
                out_wav,
                sample_rate=int(res.output.get("sample_rate") or 48000),
                expected_pcm16_sha256=str(res.output.get("pcm16_sha256") or "") or None,
            )
            s_cold = float(res.output.get("cold_start_s") or 0.0)
            wk2 = str(res.output.get("worker_id") or "")
            if s_cold > 0 and (wk2 or "__synth__") not in seen_workers:
                seen_workers.add(wk2 or "__synth__")
                total_cold_s += s_cold
            total_exec_s += res.execution_s

            bal_after = client.balance()
            bal_delta = (
                round(float(bal_before) - float(bal_after), 6)
                if (bal_before is not None and bal_after is not None)
                else None
            )
            cost_est = gpu_mod.job_cost_estimate_usd(total_exec_s, total_cold_s)
            print(
                json.dumps(
                    {
                        "stage": "synth",
                        "job_id": res.job_id,
                        "wall_s": synth_wall_s,
                        "delay_s": res.delay_s,
                        "execution_s": res.execution_s,
                        "gpu_seconds_used": res.output.get("gpu_seconds_used"),
                        "cold_start_s": s_cold,
                        "sample_rate": sr,
                        "samples": samples,
                        "audio_duration_s": round(samples / float(sr), 3) if sr > 0 else 0.0,
                        "pcm16_sha256": digest,
                        "worker_id": wk2,
                        "gpu_name": res.output.get("gpu_name"),
                        "saved_wav": str(out_wav) if args.out else None,
                        "balance_after_usd": bal_after,
                        "balance_delta_usd": bal_delta,
                        "cost_est_usd": cost_est,
                    },
                    ensure_ascii=False,
                )
            )
        return 0
    finally:
        client.close()


if __name__ == "__main__":
    raise SystemExit(main())
