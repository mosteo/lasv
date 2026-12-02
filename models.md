# Candidate models for the study

OpenRouter prices, fetched 2 Dec 2026, USD per million tokens (in / out).
`:batch` variants cost 50%. The pilot (paper/plan/roadmap-jsa.md, Step 4)
picks one model per role.

## Frontier
anthropic/claude-opus-5.5        4.00 / 20.00  (no temperature/seed)
openai/gpt-6.2-sol               2.00 / 10.00
google/gemini-4-argon            4.00 / 20.00

## Low cost
anthropic/claude-haiku-5.5       0.10 /  0.50
openai/gpt-6-luna                0.10 /  0.50

## Open weights
z-ai/glm-5.3                     0.07 /  1.40
deepseek/deepseek-v4.1-flash     0.05 /  0.57
qwen/qwen3.8-27b                 0.06 /  1.96

## Used in the Dec 2025 – Jan 2026 pilots (still listed, now paid)
anthropic/claude-opus-4.5        5.00 / 25.00
anthropic/claude-sonnet-4.5      3.00 / 15.00
openai/gpt-5.1-codex-max         1.25 / 10.00
mistralai/devstral-2512          0.40 /  2.00

Gone from OpenRouter: google/gemini-3-pro-preview and every `:free`
model listed here before (devstral-2512, mimo-v2-flash, qwen3-coder).

## Testing (local and dirt-cheap ZDR), measured 2 Dec 2026

The OpenRouter account allows ZDR endpoints only. Free ZDR models are
unusable: ScaleDown Toolcall emits tool calls only (31 s latency,
5 tok/s); Perplexity Decider (Flash) V1.3 is a routing product, not
listed in /models, no structured outputs, quota shared by all users.

Local, LM Studio headless (llmster 0.1.2, llama.cpp CUDA 12 runtime
2.84.0), RTX 3090 24 GB, context 32k, all layers on GPU. Probe: real
pair adabots 1.9.0 -> 2.0.0 `adabots.ads` (~5.3k prompt tokens, three
functions added), JSON schema via `response_format`, two runs each:

  model                         load  per request  gen tok/s  result
  inkling-2-mini Q4_K_M (17.5G)  13 s  18-34 s      ~65-70     3/3 minor,
                                                               valid JSON
  qwen/qwen3.8-27b Q4_K_M        19 s  66-80 s      ~30        3/3 minor,
                                                               valid JSON

Both found exactly the three additions with correct lines. Reasoning
took 900-2,400 tokens per request. Category/entity fields were sloppy
(type_definition, subtype_range for added functions) in one run each:
validate them, and keep the detector as the source of categories where it
rules. Inkling 2 Mini is the iteration model; it is also on OpenRouter
ZDR at 0.04/0.15 (PrimeIntellect), so local and remote tests match.

Cheap paid ZDR for OpenRouter-specific checks (6k in + 1k out):
  openai/gpt-oss-120b (Near AI)             0.03 / 0.15   $0.0003/req
  deepseek/deepseek-v4.1-flash (DeepInfra)  0.11 / 0.34   $0.0010/req
All eight study candidates have ZDR endpoints with structured outputs
(Opus 5.5 via Google only; its Bedrock endpoint lacks them).

Start/stop: `~/.cache/lm-studio/bin/lms server start`, `lms load
inkling-2-mini --gpu max --context-length 32768 -y`, `lms unload --all`,
`lms server stop`.

LASV end to end on adabots (13 pairs, prompt "structured", 2 Dec 2026):
gpt-oss-120b (OpenRouter ZDR) and inkling-2-mini (local) agree on every
verdict both produced (4 non-compliant minor releases). Inkling took 47 s
per query on average (max 124 s, long reasoning); gpt-oss cost $0.0075
for the crate, $0.0047 with --hybrid (5 of 10 changed specs settled by
the rule-based detector, same verdicts).
