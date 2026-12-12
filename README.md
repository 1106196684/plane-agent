# plane-agent

> **English** | [中文](README.zh-CN.md)

![CI](https://github.com/1106196684/plane-agent/actions/workflows/ci.yml/badge.svg)

**A self-hosted AI agent for Plane Community Edition — claims tickets, works with local LLMs, reports back as comments, and never marks work Done. Tickets and model stay on your machine.**

---

## Is this for you?

**Yes**, if all three are true:

- You run Plane CE (v1.5+) and can create a bot account with an API token
- You have a GPU with ~8GB VRAM running LM Studio or Ollama
- You want tickets processed by a local model — no data leaves your network

**Not for you**, if you want:

- A full code-to-PR agent (that's OpenHands)
- A hosted, zero-setup experience (Plane's official Agents — cloud, per seat, ~20–40 credits/run)
- PR review, sprint planning, or anything beyond text-based ticket work

---

## What it does

Give a ticket to the bot by dragging it to `Ready for AI` (a manual gate — prevents accidental pickup). The worker:

1. **Claims it** — sets status to `AI Developing`, posts "task received" comment
2. **Routes by label** — "research" labeled tickets use a research model + web search; "code" labels use a code model; unlabeled tickets with time-sensitive keywords auto-route to research
3. **Works the ticket** — runs the prompt against a local model; long tasks post progress updates every 60s
4. **Reports back** — a conclusion comment (findings + body + next steps), all in one thread
5. **Stops at Human Review** — never auto-closes Done. You inspect, ask follow-ups, and mark Done yourself.

Crashes mid-task? **Lease self-healing** — tickets stuck in `AI Developing` past timeout auto-return to `Ready for AI` and get retried. No manual dragging.

---

## Quick start (3 minutes)

```bash
# 1. Install
pip install -e .

# 2. Copy config template
cp config.example.yaml config.yaml

# 3. Edit config.yaml with three things:
#    - plane.api_token       bot API token (env var PLANE_AGENT_TOKEN recommended)
#    - plane.agent_user_id   bot member UUID
#    - plane.workspace_slug   workspace slug

# 4. Self-check (tells you what's missing)
plane-agent doctor

# 5. Run once to test
plane-agent once

# 6. Start polling (runs in background)
plane-agent watch
```

> Windows: if `python` shows "not found", use the full path to your Python interpreter. For persistent runs, register `watch_run.py` as a scheduled task (it also starts the optional webhook receiver).

---

## Feature highlights

**Manual gate** — only tickets you explicitly move to `Ready for AI` get picked up. No accidental execution.

**Local-first** — LM Studio or Ollama. All inference, all data stays on your machine.

**Online research (optional)** — Tavily or DeepSeek Search via tool-calling. Configured per route; falls back gracefully without a key.

**Instant wake (optional)** — embedded webhook receiver (<5s response) + SSE push for dashboard auto-refresh.

**Lease self-healing** — crashed mid-task? Tickets auto-return to claimable state and retry.

**No CI/CD** — this is a ticket worker, not a code agent. It writes text, not PRs.

---

## Experimental: DoD generator + evidence verifier (L2, off by default)

A step from "executor" toward "commitment manager." When `agent.dod_enabled: true`:

1. On `Ready for AI`, generates a Definition of Done as an editable comment: observable criteria with evidence requirements, at least 3 items, at least 1 boundary/non-goal.
2. On `Human Review`, verifies each DoD item against evidence in comments. Fails closed — no evidence = not passed. Never marks Done.

Rule-first: the model only generates candidates; deterministic code decides what's observable and what counts as evidence.

Designed as the standard interface between a PM agent and an execution agent: **DoD / evidence / verdict** — three fields any execution agent can produce and consume. See `L2-DOD-VERIFY.md`.

---

## Architecture

```
plane_agent/
  adapter/plane.py     # Plane API client (version isolation here)
  core/worker.py       # Poll loop: claim → route → execute → report
  core/router.py       # Label → model / prompt routing
  core/dod.py          # DoD generator + evidence verifier (L2)
  core/state.py        # SQLite state store (runs + leases)
  core/config.py       # config.yaml/env var injection
  executors/llm.py     # OpenAI-compatible /chat/completions
  executors/command.py # Local command execution (argv, no shell, env whitelist)
  models/gateway_*.py  # LM Studio / Ollama model lifecycle
  tools/web_search.py  # Search backends (Tavily / DeepSeek)
  adapter/webhook.py   # Optional webhook receiver + SSE
```

---

## Requirements

- Plane CE v1.5+ (REST API `/api/v1`)
- Python 3.11+
- GPU with ~8GB VRAM for local model (LM Studio or Ollama)
- OS: Linux recommended; Windows works with path adjustments

## License

MIT