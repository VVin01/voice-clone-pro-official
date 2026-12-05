# Third-Party Notices

This repository contains internal service integrations that interface with the
following Apache License 2.0 third-party works (server-side only; model weights
are deployed separately on the host/volume and are not committed to this git
repository):

## 1. Nara Mini v1
- Source: `https://huggingface.co/YeeNyunn/nara-mini-v1`
- License: Apache License, Version 2.0 (verbatim copy in [licenses/nara-mini-v1/LICENSE](licenses/nara-mini-v1/LICENSE))
- Notice: Verbatim upstream attribution notice in [licenses/nara-mini-v1/NOTICE](licenses/nara-mini-v1/NOTICE):

```text
Nara Mini v1
Copyright 2026 Nara contributors
https://naraaudio.app

Nara Mini v1 is adapted from Kokoro for Burmese and English speech synthesis.
Kokoro is published by hexgrad under the Apache License, Version 2.0.
https://huggingface.co/hexgrad/Kokoro-82M

The four preset voices were developed using synthetic speech generated with
VoxCPM2, published by OpenBMB under the Apache License, Version 2.0.
https://huggingface.co/openbmb/VoxCPM2

Nara adaptations include Burmese pronunciation processing, number verbalization,
voice adaptation, and mobile ONNX export with selective decoder quantization.
```

## 2. Included Upstream Frontend Modules (`services/nara_tts_sidecar/frontend/`)
- Copied under Apache License 2.0 from `YeeNyunn/nara-mini-v1/frontend/` with
  server-side HTTP sidecar integration in `services/nara_tts_sidecar/app.py`.
- Runtime dependencies (`misaki==0.9.4`, `phonemizer-fork==3.3.2`,
  `espeakng-loader==0.2.4`, `onnxruntime`, `numpy`) retain their respective
  licenses inside the isolated sidecar environment (`services/nara_tts_sidecar/requirements.txt`).
