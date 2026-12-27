# llm-crush-switcher

A small control server that **switches the model served by llama.cpp from a web panel or a one-line `curl`**, and keeps a [Crush](https://github.com/charmbracelet/crush) terminal, an optional web-search MCP server and an optional embedding server running next to it. Everything runs in tmux; a watchdog restarts whatever dies.

It was built for a home server with two old 8 GB GPUs (2 × Radeon RX 470, Vulkan) where I swap between many models, but nothing in it is specific to that hardware except the optional AMD thermal guard.

日本語版: [README.ja.md](README.ja.md)

```
 browser ──► control_server.py (port 9000) ──┬─► tmux "llm"       llama-server  (port 8080, OpenAI API)
   panel     /status /models /switch-llm-model├─► tmux "crush"     Crush ──► ttyd (port 7681, in the browser)
                                              ├─► tmux "ddg"       DuckDuckGo MCP  (optional)
              watchdog (15 s) ◄───────────────├─► tmux "rag-embed" embedding server (optional)
              thermal guard   ◄───────────────┘
 Crush ──► http://localhost:8080/v1   (provider type "openai-compat", see below)
```

## Features

- **Model switching** with one request. Models are plain TOML: `-hf` repo, context size, sampling, device placement.
- **Web panel** (served by the control server itself): model list, status, tokens/s, and Crush / log terminals in the browser.
- **Watchdog**: restarts `llama-server`, Crush, ttyd and the helper servers if they die.
- **Thermal management** (AMD GPUs): when a GPU gets hot it first **lowers that GPU's power cap step by step and keeps working on the same model**; swapping to a light fallback model and stopping generation before the card crashes are optional/last-resort steps. See [Thermal management](#thermal-management).
- **Per-model embedding device**, so a big model can take the whole VRAM and the embedding server moves to the CPU.
- Optional bearer-token auth for the API, optional basic auth for the browser terminals.

## Requirements

- Linux with **Python 3.11+** (uses `tomllib`; no pip packages), **tmux**
- A built **llama.cpp** (`llama-server`). Vulkan example: `cmake -B build -DGGML_VULKAN=ON && cmake --build build -j`
- Optional: [Crush](https://github.com/charmbracelet/crush), [ttyd](https://github.com/tsl0922/ttyd) (browser terminals), [uv](https://github.com/astral-sh/uv) (`uvx`, for the DuckDuckGo MCP)

## Quick start

```bash
git clone https://github.com/akai-cisco/llm-crush-switcher && cd llm-crush-switcher
cp config.example.toml config.toml      # set paths; keep bind = "127.0.0.1" at first
cp models.example.toml  models.toml     # keep the models you want
python3 control_server.py               # then open http://127.0.0.1:9000/
```

Pick a model in the panel and press **Switch**. The first start downloads the model (`-hf`) and loading can take 1–2 minutes.

Without the panel:

```bash
curl -s localhost:9000/models
curl -s -X POST localhost:9000/switch-llm-model -d '{"model":"edama-petit-0.1-31b-a3b"}'
curl -s localhost:9000/status          # {"mode":"llm","model":"...","stats":{"gen_tokens_per_sec":...}}
```

With `server.auth_token` set, add `-H "Authorization: Bearer <token>"` to POST requests.

### Run as a service

```bash
./scripts/install.sh                  # systemd unit for the control server
./scripts/install.sh --gpu-limits     # + AMD GPU power caps (edit /etc/llm-switcher/gpu-limits.conf)
journalctl -u llm-crush-switcher -f
```

`KillMode=control-group` is intentional: `systemctl restart` stops every tmux child cleanly, so no orphaned `llama-server` keeps the GPU. The side effect is that **restarting the service resets Crush's conversation history**.

## Using it with Crush

Copy the provider from [`examples/crush.json`](examples/crush.json) into `~/.config/crush/crush.json`. Add one entry per model key from `models.toml` (the `id` must be the same string).

> **Use `"type": "openai-compat"`, not `"openai"`.**
> With `"openai"`, Crush talks to llama.cpp through the *Responses API* (`/v1/responses`). When it re-sends the conversation after a tool call, it drops fields that llama.cpp requires, and every follow-up request fails with
> `Bad Request: Cannot determine type of 'item'`. The failing shapes are an assistant item without `"type":"message"` and a `reasoning` item without `summary` (reproduced against llama.cpp build 13716).
> `openai-compat` uses `/v1/chat/completions`, which works.

Notes:

- Selecting a model **inside Crush does not switch llama-server**. Switch with the panel / API first, then pick the same id in Crush.
- The first request of a new Crush session is slow: Crush sends a ~12k-token system prompt (tools, skills, MCP definitions) and old GPUs process input at only ~50 tok/s, so expect ~4 minutes once; later turns hit llama-server's prompt cache. Disabling MCP servers / skills you do not use shortens it.
- Set `context_window` in `crush.json` to the `-c` you gave llama-server so Crush compacts the history before the limit. Search results from MCP tools can be large; if you see `request (N tokens) exceeds the available context size`, raise `-c` (cheap for models with few attention layers) or compact.
- Crush's "Thinking" toggle did not turn off the server-side reasoning in my setup; use `--reasoning off` / `--reasoning-effort low` in `args` to control it.

## Configuration

All keys are documented in [`config.example.toml`](config.example.toml) and [`models.example.toml`](models.example.toml). The ones you will touch most:

| Where | Key | Meaning |
|---|---|---|
| config `[server]` | `bind`, `auth_token` | `0.0.0.0` to use the panel from another PC; **set a token if you do** |
| config `[llama]` | `common_args`, `default_device_args` | flags for every model / default GPU placement |
| config `[llama]` | `default_model_on_boot` | model started when the service starts |
| config `[crush]` | `ttyd_credential` | `"user:password"` for the browser terminals |
| config `[thermal]` | `gpu_pci`, `stop_c` | map `Vulkan0` → PCI address (`lspci`); hard stop temperature |
| config `[thermal.power]` | `soft_c`, `base_w`, `min_w` | power-cap throttling: start temperature and the cap range per GPU |
| config `[thermal]` | `fallback_model` | optional light model to swap to; leave empty to never swap |
| models | `args`, `device_args`, `embed_device` | per-model llama-server flags |

The command line that is run is: `llama-server` + `common_args` + `--host/--port` + `device_args` + the model's `args`. For a repeated flag the **last one wins** in llama-server, so a model can override `--ubatch-size` etc.

## Lessons from running dual 8 GB GPUs (llama.cpp, Vulkan/RADV)

Measured on the author's machine; treat as starting points.

- **Do not pass `-ngl` / `--n-gpu-layers`** unless you must. Setting it disables llama.cpp's automatic fitting, and a model that does not fit aborts (or hangs the machine) instead of being fitted to the free VRAM. For MoE models the auto-fit decides which experts go to the CPU.
- If the last few layers fall off the GPU, `--fit-target 256` (MiB of free memory to keep, default 1024) often brings all layers back (49/53 → 53/53 layers, 5.8 → 9.3 tok/s for a 28B dense model).
- **MoE models need all parameters in GPU + RAM.** A 31B-A3B Q4_0 (17.8 GB) ran at ~33 tok/s with ~3.8 GB of experts on the CPU; a 28B dense 3-bit model ran at ~10 tok/s.
- Hybrid/Mamba and sliding-window models have tiny KV caches, so **128k context costs only a few hundred MB**. Check `n_ctx_train` with `curl localhost:8080/v1/models` before going long, and remember prompt processing is slow on old GPUs (~50 tok/s), so a cold 100k-token prompt takes a long time.
- **Heat**: the GPU sitting next to the CPU/PSU reached 94 °C and hung (sensors showed 511 °C, `amdgpu` errors, only a power cycle helped). New thermal paste, a power cap (`scripts/gpu-limits.sh`, e.g. 55–65 W for the hot card) and the thermal management below fixed it. Even with a 55 W cap that card later hit 91 °C during long sessions (128k context, long generations), which is why the cap is now lowered dynamically instead of swapping models.
- **Polaris runtime PM ("BACO")** can make `sensors` show N/A and `power1_cap` return "Device or resource busy". `gpu-limits.sh` writes `on` to `power/control` for that reason.
- hwmon numbers change across reboots, so temperatures are looked up by PCI address.

## Thermal management

Old GPUs in a cramped case overheat. The watchdog (every 15 s) reads each GPU's edge temperature (`/sys/class/hwmon`, found by PCI address because hwmon numbers change on reboot) and reacts in three steps, in this order:

| Step | When | What happens |
|---|---|---|
| 1. Power throttle | hot GPU ≥ `soft_c` (85 °C) | lower that GPU's power cap by `step_w` (5 W) per cycle, down to `min_w`. Below `relax_c` (78 °C) raise it again, up to `base_w`. **Same model keeps running**, just slower |
| 2. Fallback model (optional) | still ≥ `fallback_c` (90 °C) and `fallback_model` is set | switch to a light model that avoids the hot GPU. Leave `fallback_model` empty to never swap |
| 3. Stop (last resort) | any GPU ≥ `stop_c` (92 °C) | stop llama-server; auto-recovery is paused until every GPU is below `resume_c` (75 °C) |

### Setup

1. List the GPUs and their normal caps in `/etc/llm-switcher/gpu-limits.conf`, e.g. `GPU_CAPS="0000:17:00.0=55 0000:65:00.0=85"` (`<PCI address>=<watts>`; find addresses with `lspci | grep VGA`).
2. Run `./scripts/install.sh --gpu-limits`. It installs the boot-time cap service **and** a small root helper (`/usr/local/sbin/gpu-cap.sh`) plus a sudoers rule that lets your user run only that helper. The helper accepts only PCI addresses listed in `GPU_CAPS` and clamps the value to the driver's min/max. Writing `power1_cap` needs root, which is why the control server cannot do it directly.
3. In `config.toml`:

```toml
[thermal]
enabled = true
fallback_model = ""          # never swap models

[thermal.gpu_pci]
Vulkan0 = "0000:17:00.0"     # llama.cpp device name -> PCI address
Vulkan1 = "0000:65:00.0"

[thermal.power]
enabled = true
[thermal.power.base_w]
"0000:17:00.0" = 55
"0000:65:00.0" = 85
[thermal.power.min_w]        # a GPU without an entry is never throttled
"0000:17:00.0" = 35
```

4. Watch it work: `journalctl -u llm-crush-switcher -f | grep -E 'power|thermal'` shows lines like `[power] 0000:17:00.0 -> 50W OK`.

### Notes

- **Be careful when changing caps under load.** The author's hot GPU once hung while its cap was being changed during a heavy run. The cause was never confirmed (sustained heat is the more likely culprit), so steps are small (5 W). Try the helper by hand first: `sudo -n /usr/local/sbin/gpu-cap.sh 0000:17:00.0 50`.
- On the author's dual RX 470 setup, capping the hot card to 45–50 W did not noticeably slow generation (decoding is mostly memory-bound), so a lower `base_w` is worth trying before anything else. Watch the log: if the cap keeps bouncing between two values (e.g. 50 ⇄ 55 W every minute or two), lower `base_w` or `relax_c` so it settles instead of changing under load all the time.
- Throttling trades speed for continuity. If the cap sits at `min_w` for long periods, fix the cooling instead (fan speed, dust, airflow, thermal paste): watch `temp1_input`, `fan1_input`, `pwm1`, `power1_cap` under load.
- `soft_c`, `relax_c` and `min_w` are starting points. Tune them to your cards.
- Only AMD GPUs exposed through `amdgpu` hwmon are supported.

## HTTPS (reverse proxy)

`control_server.py` speaks plain HTTP. To get HTTPS and a password, put a reverse proxy in front of port 9000 (it serves both the panel and the API). A [Caddy](https://caddyserver.com) example is in [`caddy/Caddyfile.example`](caddy/Caddyfile.example):

- **LAN only**: `tls internal` makes Caddy issue certificates from its own CA. Your browser will warn until you trust Caddy's root certificate. On the server it is usually at `/var/lib/caddy/.local/share/caddy/pki/authorities/local/root.crt`; copy it to your PC and trust it (macOS: Keychain Access → add to *System* → set to *Always Trust*).
- **From the internet**: use a real domain, which gives you automatic Let's Encrypt certificates. Keep `basic_auth` **and** `server.auth_token` on, and think about whether you really need it: this service can start processes.

Limitations when the panel is opened over HTTPS:

- The Crush / log terminals (ttyd) and llama-server are still plain HTTP. Browsers block that inside an HTTPS page ("mixed content"), so the panel **opens those tabs in a new browser tab** instead of embedding them, and the loading overlay uses a fixed 15 s wait instead of polling `/health`.
- Proxying the ttyd ports through HTTPS (path-based, e.g. `/term/crush`) would fix that, but is not implemented. Do not publish the ttyd ports without authentication; the Crush terminal is writable.

## Security

This server **starts processes on your machine**. The browser terminal (ttyd) gives a **writable shell-like Crush session** to anyone who can reach its port.

- Default bind is `127.0.0.1`. If you bind to a LAN address, set `server.auth_token` **and** `crush.ttyd_credential`, and firewall ports 9000 and 7681–7684.
- Prefer not to put it on the public internet. The server has no TLS of its own; if you must, terminate TLS and require a password in a reverse proxy (see above).
- `config.toml` and `models.toml` are git-ignored; keep tokens out of the repo.

## Status and limits

- Derived from the author's private control server that has been used daily (Ubuntu 26.04, Dell Precision 5820, Xeon W-2123, 32 GB RAM, 2 × RX 470 8 GB, llama.cpp b13716, Crush v0.99.0; `openai-compat` with tool calls also checked on Crush v1.2.1).
- This public version is a refactor (config in TOML, features made optional, SD / VLM / RAG-search endpoints of the private version removed). It was smoke-tested with a fake `llama-server` (switching, auth, watchdog recovery, tokens/s parsing). The power-throttle / fallback / stop logic was additionally checked with simulated temperatures (stepping down, hysteresis, floor, stop). In the author's private version it has been observed on real hardware during long sessions: the hot card's cap stepped down from 55 W to 45 W and back without any model swap or stop, and generation did not feel slower (not benchmarked). The ttyd, DuckDuckGo and embedding paths were ported unchanged but **not re-run in the sandbox test**; please report issues.
- Single user, single model at a time (`--parallel 1`), one machine.

## License

MIT for this repository (see [LICENSE](LICENSE)).

This repository does **not** contain or redistribute Crush. Crush is licensed under [FSL-1.1-MIT](https://github.com/charmbracelet/crush/blob/main/LICENSE.md) (source-available; each release becomes MIT after two years; commercial products that compete with Crush are excluded). Models downloaded through `-hf` have their own licenses.
