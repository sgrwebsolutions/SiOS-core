# Local models

SiOS talks to a local Ollama server at `http://127.0.0.1:11434` using
Ollama's native tool calling (`/api/chat` with a `tools` list).

| Hardware tier | Model size | Preferred models (first installed wins) |
| --- | --- | --- |
| nano | none | local model off; API or built-in helper |
| lite | tiny | qwen2.5:1.5b, qwen2.5:0.5b, llama3.2:1b |
| standard | small | qwen2.5:3b, qwen2.5:1.5b, llama3.2 |
| performance | medium | qwen2.5:7b, qwen2.5:3b, llama3.1 |

`sios model` shows what is installed and what SiOS would use.

## If the Ollama registry cannot be reached

On some networks `ollama pull` fails because the registry redirects model
downloads to a storage host that the network blocks. Import the model from
Hugging Face instead:

```bash
mkdir -p ~/sios-models && cd ~/sios-models
curl -L -o qwen2.5-3b-instruct-q4_k_m.gguf \
  https://huggingface.co/Qwen/Qwen2.5-3B-Instruct-GGUF/resolve/main/qwen2.5-3b-instruct-q4_k_m.gguf
# The official chat template (supports tools) is in the registry manifest:
curl -L -o template.txt https://registry.ollama.ai/v2/library/qwen2.5/blobs/sha256:eb4402837c7829a690fa845de4d7f3fd842c2adee476d5341da8a46ea9255175
{
  echo `FROM ./qwen2.5-3b-instruct-q4_k_m.gguf`
  printf `TEMPLATE """`; cat template.txt; printf `"""\n`
  echo `PARAMETER stop "<|im_start|>"`
  echo `PARAMETER stop "<|im_end|>"`
} > Modelfile
ollama create qwen2.5:3b -f Modelfile
```

Use the 1.5B file (`Qwen/Qwen2.5-1.5B-Instruct-GGUF`) for modest machines.

## Measured on the development machine

8 CPU cores, 15.6 GB RAM, no GPU (standard tier):

| Model | Generation speed | Scoreboard (23 tasks) |
| --- | --- | --- |
| qwen2.5:3b | about 10 tokens/s | see README / commit notes |
| qwen2.5:1.5b | about 19 tokens/s | see README / commit notes |
| built-in helper (mock) | instant | 23/23 |


## Unified Model Scout & Upgrades (ADR 0064)

SiOS maps detected CPU, RAM, GPU/VRAM, free disk, and battery state to a complete local stack (**Chat/LLM + Whisper STT + TTS**) via `sios.brain.recommend_model_stack()`:

| Tier | Hardware | Chat / LLM | STT (Whisper) | TTS |
| --- | --- | --- | --- | --- |
| `nano` | <4 GB RAM or tight disk | `qwen2.5:0.5b` | `tiny` | `espeak-ng` |
| `lite` | 4–7 GB RAM | `qwen2.5:1.5b` | `tiny` | `piper-low` |
| `standard` | 8–15 GB RAM, 4+ cores | `qwen2.5:3b` | `base` | `piper-medium` |
| `performance` | 16+ GB RAM & 8+ cores, or 4–7 GB VRAM | `qwen2.5:3b` (CPU) / `7b` (GPU) | `small` | `piper-medium` |
| `workstation` | 8+ GB VRAM or 32+ GB RAM & 12+ cores | `qwen2.5:7b` / `14b` | `medium` / `large-v3-turbo` | `piper-high` |

When unplugged below 25% battery, SiOS steps down heavy STT/LLM recommendations automatically.

### Safe Downloads, Tryouts, Switching & Knowledge Transfer
- **Signed Catalogs:** Offline catalog (`src/sios/brain/fallback_catalog.json`) is SHA-256 verified. In **Connected mode**, `refresh_online_catalog()` optionally fetches an online catalog and verifies its **Ed25519 signature** before caching; **Local mode** refuses remote refreshes.
- **Sandboxed Resumable Downloads (`sios.brain.downloader`):** Enforces metered-network and low-battery (<30% unplugged) pacing for background jobs, checks disk budget + 1.5 GB rollback headroom, resumes partial files via HTTP `Range` inside `0700` `.staging/`, and verifies SHA-256 before atomic promotion.
- **Non-Held-Out Tryout & Canary Rollback:** Candidates are benchmarked on the public tuning subset (never the sealed held-out bench) for quality, latency, tok/s, and RAM. Both `switch_model()` and `switch_stt_model()` keep the previous model, run live **chat + voice canaries**, and automatically roll back on failure.
- **Zero-Loss Knowledge Transfer:** All 8 local stores (`facts`, `preferences`, `history`, `learned_recipes`, `improvement_journal`, `skills`, `week_one_learning`, `rewind_links`) are SHA-256 verified across swaps, learned recipes are re-validated in sandbox, and a **Rewind** checkpoint is recorded.
- **Chat & Privacy Receipt:** Ask `"which brain am I using?"` or `"upgrade my AI"` in chat; upgrades and rollbacks are summarized in the signed Weekly Privacy Receipt (`payload.model_upgrades`).
