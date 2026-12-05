# Round 3 Design Handoff — Item 4: Streaming Narration (DEFERRED)

> **Status:** Decided design handoff only. **NOT implemented in Round 2** (which implements Items 1–3 cleanly behind DARK gates and pre-warms GPU workers via non-blocking `op="warm"` during Whisper/planning).

## 1. Why Deferred from Round 2
With Round 2 Items 1–3 (`synth_batch` client, global fair-FIFO `_RECAP_FFMPEG_POOL` + parallel part renders, and parallel Phase-2 planning + `os.environ` race removal), planning drops to ~1.5–2.2 min and 6.2-min recaps drop below the 12-min target (~8.2–10.0 min). Streaming narration overlaps planning with GPU batch #1 (~1.0–1.5 min max net savings) while introducing cross-stage coupling risks:
1. Breaks clean `plan -> narrate -> render` checkpoint boundaries and linear stage ETA progress (`app/services/recap_eta.py`).
2. Complicates script-wide `audit_script_ending_credit` and cross-batch duplicate verification before audio synthesis begins.
3. Risks burning paid RunPod GPU compute on prefix segments `0..m` if a later Gemini planning batch fails validation or exhausts keys.
4. Cannot stream during interactive `SCRIPT_REVIEW` jobs (`phase="script"`, `app/webapp/api.py`), which pause after planning for user edits.

## 2. Decided Architecture for Round 3
1. **Producer (`recap_planner.py`):**
   - `translate_batches_in_parallel` keeps Phase 1 and Phase 2 parallel, and commits strictly contiguous prefixes `0..k` into a bounded `queue.Queue` (or incremental `plan_stream.json`) via an `on_segments_ready(contiguous_rows, is_final=False)` callback.
2. **Consumer (`core.py` -> `synth_batch`):**
   - When non-`SCRIPT_REVIEW` full-GPU batch mode is eligible, a consumer pulls contiguous translated segments once `>= recap_gpu_batch_size` segments accumulate (or immediately on `is_final=True` for the tail) and dispatches `op="synth_batch"` calls as batches become ready.
   - `render_video_part` remains strictly downstream of each narrated segment so `target_duration` still comes deterministically from the synthesized segment WAV duration.
3. **Completion & Integrity Gate:**
   - `make_translation_plan` performs the full-script `audit_script_ending_credit` check and atomically writes `smart_sync_plan.json`, then pushes a sentinel `(EOF, total_expected_segments, ending_credit_dropped_ids)` to the narration queue.
   - `EdgeSmartSync` asserts `len(narrated_basenames) == len(final_plan["segments"])` (and drops/excludes any trailing credit IDs if flagged before finalization) prior to `concat_audio`, `apply_production_overlays`, or `mux_audio`.
4. **Failure & Park Semantics:**
   - Completed segments `0..m` stay persisted in `checkpoint["audio"]` so park/resume never re-narrates or double-charges user credits/voice minutes.
   - User credit/voice reservations continue holding full upfront reserves, settling once on job completion or refunding 100% on failure/cancel.
