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
