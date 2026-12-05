# Nara Mini v1 Sidecar (`nara-tts`)

Persistent warm HTTP/1.1 service hosting `YeeNyunn/nara-mini-v1` (Apache 2.0; see
`licenses/nara-mini-v1/{LICENSE,NOTICE}` and `THIRD_PARTY_NOTICES.md`) on CPU.

## Why Isolated Host / Sibling Supervision
- Survives `vcp-web` container restarts with zero ~7 s cold reload.
- Serves both `vcp-web` and `vcp-worker` from a single bounded worker pool
  (`NARA_MAX_WORKERS=1`..`2`, `Nice=5`, `MemoryMax=2.2G`) so co-located `ffmpeg`
  renders on a 4 vCPU / 8 GB VPS stay responsive.
- Disables internal `split_speech(limit=200)` — callers own pre-chunking and
  raised-cosine crossfade stitching (`app/services/audio.py:concat_wav_files`).

## Host Model Setup
Download weights + verbatim `LICENSE` + `NOTICE` into `/opt/nara-mini-v1`
(not committed to git):
```sh
pip install huggingface_hub
hf download YeeNyunn/nara-mini-v1 --local-dir /opt/nara-mini-v1 \
  --include "LICENSE" "NOTICE" "config.json" "inference_config.json" "onnx/*"
```

## Run via systemd (recommended on 4 vCPU / 8 GB VPS)
```sh
python3.11 -m venv /opt/nara-venv
/opt/nara-venv/bin/pip install -r /opt/vcp/services/nara_tts_sidecar/requirements.txt
cp /opt/vcp/services/nara_tts_sidecar/nara-tts.service /etc/systemd/system/nara-tts.service
systemctl daemon-reload && systemctl enable --now nara-tts
```
Reachable from Docker `vcp-web` / `vcp-worker` (with `--add-host=host.docker.internal:host-gateway`
or `127.0.0.1` if host-networked) at `NARA_TTS_URL=http://host.docker.internal:18090` (or bind host bridge IP).

## Or Sibling Container (`vcp-nara`)
```sh
docker build -t vcp-nara services/nara_tts_sidecar
docker run -d --name vcp-nara --restart unless-stopped \
  --memory=2200m --cpus=2 \
  -p 127.0.0.1:18090:18090 \
  -v /opt/nara-mini-v1:/opt/nara-mini-v1:ro \
  vcp-nara
```
