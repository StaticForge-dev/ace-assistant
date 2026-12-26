# Ace

A personal AI assistant that acts on a real computer, with hard limits enforced by code, not by prompts.

Ace listens and talks, controls a Windows PC, runs a small always-on server core, keeps a knowledge base of
Markdown notes and produces short videos. Its voice and interface are German; code and docs are English.
This is a personal project that is used by one person. Expect rough edges.

## The safety design

The model proposes, a deterministic policy kernel decides (`packages/kernel`).

| Limit | Where it lives | Tests |
|---|---|---|
| Never types passwords, 2FA codes or card data | `ace_kernel/pc_guard.py`, `ace_kernel/policy.py` | `tests/kernel/test_pc_guard.py` |
| Cannot rewrite its own policy, budget or connector files | `ace_kernel/policy.py` (`protected_paths`), `config/policy.yaml` | `tests/kernel/test_policy.py` |
| Monthly spending cap; above it, paid operations are refused | `ace_kernel/spend.py`, `config/budget.yaml` | `tests/kernel/`, `tests/core/` |
| Every action is `auto`, `ask` or `blocked`; unknown tools are blocked | `config/policy.yaml` | `tests/kernel/test_policy.py` |
| Real-money trading is off; only paper trading | `config/trading.yaml`, `ace_kernel/policy.py` | `tests/core/test_trading.py` |

No guarantee comes with these limits. Read the code before you let any agent control your machine.

## Layout

| Folder | Content |
|---|---|
| `apps/desktop` | voice, tools, PC control, agents |
| `apps/core` | the server core (schedules, mail, social posts, paper trading) |
| `apps/hud` | the Electron interface |
| `packages/kernel` | the policy kernel |
| `packages/protocol` | messages between the parts |
| `config` | policy, budget, providers, models |

## Setup (Windows 11)

Needs [uv](https://docs.astral.sh/uv/), Node 24 with pnpm, `ffmpeg`, and the `claude` CLI logged in.

```powershell
uv sync --all-packages
```

```powershell
uv run pytest
```

```powershell
uv run ace doctor
```

`ace doctor` lists the API keys that are missing. Keys go into `.env` (see `env.example.txt`), never into git.
Set your own paths in `config/paths.yaml` and your own channels in `config/social.yaml`.
The code still assumes some things about its author's machine; `ace doctor` and the tests show which.
The video builder that the video commands call (`tools/roblox_video`) is not included.

The assistant in the code calls its owner "Noah". That is a placeholder name.
