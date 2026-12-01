# AI providers (Gemini, OpenRouter, Groq)

The app can use several AI providers. A request goes to **one provider at a time**, in the order chosen on the **AI providers** page. If a provider can't answer, the next one is used automatically.

## What each provider is good for
| Provider | Video | Images | Text | Notes |
|---|---|---|---|---|
| Google Gemini | ✓ (with sound) | ✓ | ✓ | Best for video analysis. Primary by default. |
| OpenRouter | ✓ (free models only, e.g. Gemma 4) | ✓ | ✓ | Only models priced at 0 are used, picked from OpenRouter's live model list. |
| Groq | ✗ | ✓ (up to 5 per request) | ✓ | Very fast. For video it gets still frames (less precise, no stat counting). |

## When does it switch to the next provider?
- **429 rate limit:** that provider (or model) rests for the time it asks for (or 60 s), and the next provider answers right away.
- **Daily quota used up:** the provider is blocked until its daily reset (Gemini at midnight Pacific time; the others at midnight UTC). This is remembered even after a restart.
- **503 / overload / network / timeout:** up to 2 more tries on the same provider, with exponential backoff and jitter (about 1–2 s, then 2–4 s), then the next provider.
- **Model unavailable or retired:** the next model of the same provider, then the next provider.
- **Invalid key (401/403):** the next key of the **same** provider, if you saved more than one.
- **Invalid request / safety block:** it stops and does **not** send the content to other providers.

## Loop protection
Each combination of provider, key and model is tried at most once per request. There's a cap of 8 attempts and an overall time limit. Streaming answers that were cut off midway are never sent again elsewhere.

## Respecting limits
Rate limits and quotas are counted per provider (or per model, where the provider counts that way). The app **does not** switch to another key of the same provider to get around a limit. An extra key is a backup only for a key that stopped working.

## Keys and privacy
- Keys are stored only in **Windows Credential Manager**, or read from environment variables (`GEMINI_API_KEY`, `OPENROUTER_API_KEY`, `GROQ_API_KEY`; several keys separated by commas). The settings hold only a non-secret label (`groq-1a2b`).
- Keys never appear on screen after saving, and never in logs (they're redacted automatically) or in files.
- Content (video, frames, questions) goes only to the provider currently answering, never to several at once.

## Logs and usage
Every attempt is logged (`logs\app.log`) with provider, key label, model, result and response time, and is counted in the usage table. The AI providers page shows, per provider: status, requests today, errors, average response time, and the last 15 requests.

## Adding a provider in the future
1. Write a class that implements `ai/providers/base.py:Provider` (`capabilities`, `models_for`, `generate`, and optionally `stream` and `list_models`). An OpenAI-compatible provider can inherit from `OpenAICompatProvider` and set only `base_url` and its models.
2. Map errors to `Kind` (auth / rate_limit / quota / unavailable / model / bad_request…).
3. Register it in `MainWindow` in the `providers` dictionary, and add an environment variable in `provider_keys.ENV`. It then appears on the screen automatically and joins the order.
