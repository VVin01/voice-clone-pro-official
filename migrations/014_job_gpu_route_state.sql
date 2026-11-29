-- Migration: 014_job_gpu_route_state.sql
-- Description: Adds nullable TEXT column gpu_route_state to jobs for RunPod GPU
-- claim-side routing, safety-valve wait_since tracking, and sticky HF re-routes.
-- Workspace: VoiceCloneProOfficial
-- Date: 2026-11-29
-- Preconditions:
-- 1. Table `jobs` must already exist.
-- 2. Completely additive and backward-compatible; ignored when gpu_tier_mode='off'.

ALTER TABLE jobs ADD COLUMN IF NOT EXISTS gpu_route_state TEXT;
