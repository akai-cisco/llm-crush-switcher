#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
llm-crush-switcher: control server

A small HTTP control server that switches the model served by llama.cpp
(llama-server) and keeps a Crush terminal, optional DuckDuckGo MCP server and
optional embedding server alive next to it.  Everything runs in tmux sessions.

  GET  /                  web panel (panel/index.html)
  GET  /status            current mode / model / last tokens-per-second
  GET  /models            selectable models (from models.toml)
  GET  /sysinfo           CPU / memory usage
  GET  /ui-config         ports used by the panel (terminal, log viewers)
  POST /switch-llm-model  {"model": "<key>"}  start that model

WARNING: this server starts OS processes.  Keep it on a trusted LAN, set
`server.auth_token` in config.toml, and never expose it to the internet.

Requires Python 3.11+ (tomllib), tmux, and a llama.cpp `llama-server` build.
"""
import argparse
import glob
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import time
import tomllib
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

HERE = os.path.dirname(os.path.abspath(__file__))


# ---------------------------------------------------------------- config ---
DEFAULTS = {
    "server": {"bind": "127.0.0.1", "port": 9000, "auth_token": "", "cors_allow_origin": ""},
    "paths": {
        "llama_server": "~/llama.cpp/build/bin/llama-server",
        "state_dir": "~/.local/state/llm-crush-switcher",
        "crush_workspace": "~/crush-workspace",
        "models_file": "models.toml",
        "panel_dir": "panel",
    },
    "llama": {
        "host": "127.0.0.1",
        "port": 8080,
        "common_args": ["--parallel", "1", "--ubatch-size", "256", "--jinja"],
        "default_device_args": ["--device", "Vulkan0,Vulkan1", "--split-mode", "layer"],
        "default_model_on_boot": "",
        "orphan_cleanup_devices": [],
    },
    "watchdog": {"interval": 15, "cooldown": 60},
    "crush": {
        "enabled": True,
        "command": "crush",
        "restart_on_boot": True,
        "ttyd_bin": "",
        "ttyd_port": 7681,
        "ttyd_credential": "",
        "log_viewers": True,
        "llm_log_port": 7682,
        "ddg_log_port": 7683,
        "embed_log_port": 7684,
    },
    "ddg": {"enabled": False, "port": 7070, "lan_ip": "", "uvx_bin": ""},
    "embed": {
        "enabled": False,
        "port": 8090,
        "hf_repo": "dinab/multilingual-e5-base-Q8_0-GGUF",
        "hf_file": "multilingual-e5-base-q8_0.gguf",
        "default_device": "Vulkan0",
    },
    "thermal": {
        "enabled": False,
        "fallback_c": 90,
        "stop_c": 92,
        "resume_c": 75,
        "fallback_model": "",
        "gpu_pci": {},
        "power": {
            "enabled": False,
            "soft_c": 85,
            "relax_c": 78,
            "step_w": 5,
            "helper": "/usr/local/sbin/gpu-cap.sh",
            "base_w": {},
            "min_w": {},
        },
    },
}


def _merge(base, over):
    out = dict(base)
    for k, v in over.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge(out[k], v)
        else:
            out[k] = v
    return out


def _find_config_path():
    ap = argparse.ArgumentParser(add_help=False)
    ap.add_argument("--config")
    ns, _ = ap.parse_known_args()
    for cand in (ns.config, os.environ.get("LLM_SWITCHER_CONFIG"),
                 os.path.join(HERE, "config.toml")):
        if cand and os.path.exists(os.path.expanduser(cand)):
            return os.path.abspath(os.path.expanduser(cand))
    sys.exit("config.toml not found. Copy config.example.toml to config.toml "
             "(or pass --config / set LLM_SWITCHER_CONFIG).")


CONFIG_PATH = _find_config_path()
with open(CONFIG_PATH, "rb") as _f:
    CFG = _merge(DEFAULTS, tomllib.load(_f))
CONFIG_DIR = os.path.dirname(CONFIG_PATH)


def _path(p, base=CONFIG_DIR):
    p = os.path.expandvars(os.path.expanduser(p))
    return p if os.path.isabs(p) else os.path.join(base, p)


LLAMA_SERVER = _path(CFG["paths"]["llama_server"])
STATE_DIR = _path(CFG["paths"]["state_dir"])
os.makedirs(STATE_DIR, exist_ok=True)
STATE_FILE = os.path.join(STATE_DIR, "current_model")
EMBED_DEVICE_FILE = os.path.join(STATE_DIR, "embed_device")
CRUSH_DIR = _path(CFG["paths"]["crush_workspace"])
PANEL_DIR = _path(CFG["paths"]["panel_dir"], HERE)

with open(_path(CFG["paths"]["models_file"]), "rb") as _f:
    MODELS = tomllib.load(_f).get("models", {})
if not MODELS:
    sys.exit("models.toml has no [models.\"<key>\"] entries.")
for _k, _v in MODELS.items():
    if not isinstance(_v.get("args"), list):
        sys.exit(f"model '{_k}': 'args' (list of strings) is required")

LLAMA_HOST = CFG["llama"]["host"]
LLAMA_PORT = int(CFG["llama"]["port"])
DEFAULT_DEVICE_ARGS = list(CFG["llama"]["default_device_args"])
COMMON_ARGS = list(CFG["llama"]["common_args"]) + ["--host", LLAMA_HOST, "--port", str(LLAMA_PORT)]
DEFAULT_MODEL_ON_BOOT = CFG["llama"]["default_model_on_boot"] or None

CR = CFG["crush"]
DDG = CFG["ddg"]
EMB = CFG["embed"]
TH = CFG["thermal"]
TTYD_BIN = CR["ttyd_bin"] or shutil.which("ttyd") or "/snap/bin/ttyd"
UVX_BIN = DDG["uvx_bin"] or shutil.which("uvx") or "uvx"
AUTH_TOKEN = CFG["server"]["auth_token"]


# ------------------------------------------------------------------ tmux ---
def tmux_has(session):
    return subprocess.run(["tmux", "has-session", "-t", session],
                          capture_output=True).returncode == 0


def tmux_kill(session):
    """Kill the process group of every pane, then the session itself.
    (`tmux kill-session` alone can leave the llama-server child holding the GPU.)"""
    if not tmux_has(session):
        return
    try:
        out = subprocess.run(["tmux", "list-panes", "-t", session, "-F", "#{pane_pid}"],
                             capture_output=True, text=True)
        for pid_str in out.stdout.split():
            try:
                os.killpg(os.getpgid(int(pid_str)), signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
    except Exception:
        pass
    subprocess.run(["tmux", "kill-session", "-t", session], capture_output=True)


def current_model():
    if os.path.exists(STATE_FILE) and tmux_has("llm"):
        with open(STATE_FILE) as f:
            return f.read().strip()
    return None


def saved_model_key():
    """Last selected model, whether or not the llm session is alive."""
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE) as f:
            key = f.read().strip()
        return key if key in MODELS else None
    return None


def current_mode():
    return "llm" if tmux_has("llm") else "none"


def kill_orphaned_gpu_processes():
    """Optional: SIGKILL whatever still holds the configured render nodes
    (e.g. ["/dev/dri/renderD128", "/dev/dri/renderD129"]).  Disabled by default
    because it would also kill a desktop compositor using the same node."""
    for dev in CFG["llama"]["orphan_cleanup_devices"]:
        r = subprocess.run(["fuser", dev], capture_output=True, text=True)
        for pid_str in (r.stdout or "").split():
            try:
                os.kill(int(pid_str), signal.SIGKILL)
            except (ValueError, ProcessLookupError, PermissionError):
                pass


def _wait_http(url, tries=90, interval=0.5):
    for _ in range(tries):
        try:
            urllib.request.urlopen(url, timeout=1)
            return True
        except Exception:
            time.sleep(interval)
    return False


# ------------------------------------------------- companion sessions ---
def ensure_ddg_mcp():
    """DuckDuckGo MCP server (tmux session 'ddg'), started BEFORE the model so
    that Crush's first MCP connection succeeds and model loading does not
    compete with uvx start-up."""
    if not DDG["enabled"]:
        return
    port = int(DDG["port"])
    new = not tmux_has("ddg")
    if new:
        hosts = [f"127.0.0.1:{port}", f"localhost:{port}"]
        origins = []
        if DDG["lan_ip"]:
            hosts.insert(0, f"{DDG['lan_ip']}:{port}")
            origins = ["--allowed-origins", f"http://{DDG['lan_ip']}:{LLAMA_PORT}"]
        cmd = ([UVX_BIN, "--with", "duckduckgo-mcp-server[browser]", "duckduckgo-mcp-server",
                "--transport", "streamable-http", "--host", "0.0.0.0", "--port", str(port),
                "--allowed-hosts"] + hosts + origins)
        subprocess.run(["tmux", "new-session", "-d", "-s", "ddg", "bash", "-c",
                        " ".join(shlex.quote(c) for c in cmd)], check=True)
        _wait_http(f"http://127.0.0.1:{port}/")


def _embed_cmd(device):
    return " ".join(shlex.quote(c) for c in [
        LLAMA_SERVER, "-hf", EMB["hf_repo"], "-hff", EMB["hf_file"],
        "--embedding", "--device", device, "--host", "0.0.0.0", "--port", str(EMB["port"])])


def ensure_embed(model_key=None):
    """Optional embedding server (tmux session 'rag-embed').  A model may set
    embed_device (e.g. "none" = CPU) when the GPUs are full."""
    if not EMB["enabled"]:
        return
    device = MODELS.get(model_key or saved_model_key(), {}).get("embed_device", EMB["default_device"])
    try:
        cur = open(EMBED_DEVICE_FILE).read().strip()
    except OSError:
        cur = EMB["default_device"]
    if tmux_has("rag-embed") and cur != device:
        tmux_kill("rag-embed")
    new = not tmux_has("rag-embed")
    if new:
        subprocess.run(["tmux", "new-session", "-d", "-s", "rag-embed", "bash", "-c",
                        _embed_cmd(device)], check=True)
        with open(EMBED_DEVICE_FILE, "w") as f:
            f.write(device)
        _wait_http(f"http://127.0.0.1:{EMB['port']}/health")


def _ttyd_running(port):
    return subprocess.run(["pgrep", "-f", f"{TTYD_BIN}.*{port}"],
                          capture_output=True).returncode == 0


def _ttyd_start(port, session, writable):
    cmd = [TTYD_BIN, "-p", str(port), "-W" if writable else "-R"]
    if CR["ttyd_credential"]:
        cmd += ["-c", CR["ttyd_credential"]]
    subprocess.Popen(cmd + ["tmux", "attach", "-t", session])


def ensure_crush_terminal():
    """Crush in tmux session 'crush', exposed in the browser through ttyd."""
    if not CR["enabled"]:
        return
    os.makedirs(CRUSH_DIR, exist_ok=True)
    if not tmux_has("crush"):
        subprocess.run(["tmux", "new-session", "-d", "-s", "crush", "-c", CRUSH_DIR,
                        "bash", "-c", CR["command"]], check=True)
    if not _ttyd_running(CR["ttyd_port"]):
        _ttyd_start(CR["ttyd_port"], "crush", writable=True)


def ensure_log_viewer(session, port):
    """Read-only ttyd view of a tmux session (llama-server / ddg / embed logs)."""
    if CR["enabled"] and CR["log_viewers"] and tmux_has(session) and not _ttyd_running(port):
        _ttyd_start(port, session, writable=False)


def ensure_log_viewers():
    ensure_log_viewer("llm", CR["llm_log_port"])
    ensure_log_viewer("ddg", CR["ddg_log_port"])
    ensure_log_viewer("rag-embed", CR["embed_log_port"])


# ---------------------------------------------------------------- stats ---
_cpu_prev = {"total": None, "idle": None}


def get_cpu_percent():
    with open("/proc/stat") as f:
        v = list(map(int, f.readline().split()[1:]))
    idle, total = v[3] + v[4], sum(v)
    pt, pi = _cpu_prev["total"], _cpu_prev["idle"]
    _cpu_prev.update(total=total, idle=idle)
    if pt is None or total - pt <= 0:
        return None
    return round(100.0 * ((total - pt) - (idle - pi)) / (total - pt), 1)


def get_mem_info():
    info = {}
    with open("/proc/meminfo") as f:
        for line in f:
            k, _, rest = line.partition(":")
            info[k.strip()] = int(rest.strip().split()[0])
    total, avail = info.get("MemTotal", 0), info.get("MemAvailable", 0)
    return {"total_mb": round(total / 1024), "used_mb": round((total - avail) / 1024),
            "available_mb": round(avail / 1024),
            "swap_used_mb": round((info.get("SwapTotal", 0) - info.get("SwapFree", 0)) / 1024),
            "swap_total_mb": round(info.get("SwapTotal", 0) / 1024)}


# llama-server log lines, e.g.
#   eval time =  670.23 ms /  3 tokens ( 223.41 ms per token, 4.48 tokens per second)
TIMING_RE = re.compile(r"(prompt eval time|eval time)\s*=\s*[\d.]+\s*ms\s*/\s*\d+\s*tokens\s*"
                       r"\(\s*[\d.]+\s*ms per token,\s*([\d.]+)\s*tokens per second\)")


def get_llm_stats():
    """Latest prompt / generation speed parsed from the llm tmux pane (or None)."""
    if not tmux_has("llm"):
        return None
    try:
        # -J joins lines that tmux wrapped at the pane width, so long log lines still match
        out = subprocess.run(["tmux", "capture-pane", "-t", "llm", "-p", "-J", "-S", "-3000"],
                             capture_output=True, text=True, timeout=5)
    except Exception:
        return None
    p = g = None
    for line in reversed(out.stdout.splitlines()):
        m = TIMING_RE.search(line)
        if not m:
            continue
        if m.group(1) == "prompt eval time" and p is None:
            p = float(m.group(2))
        elif m.group(1) == "eval time" and g is None:
            g = float(m.group(2))
        if p is not None and g is not None:
            break
    return None if p is None and g is None else {"prompt_tokens_per_sec": p, "gen_tokens_per_sec": g}


# -------------------------------------------------------------- locking ---
_switch_lock = threading.Lock()
_switch_busy = False


def _try_acquire_switch():
    global _switch_busy
    with _switch_lock:
        if _switch_busy:
            return False
        _switch_busy = True
        return True


def _release_switch():
    global _switch_busy
    with _switch_lock:
        _switch_busy = False


# ------------------------------------------------------------ switching ---
def build_args(model_key):
    m = MODELS[model_key]
    # later flags win in llama-server, so model-specific args come last
    return COMMON_ARGS + m.get("device_args", DEFAULT_DEVICE_ARGS) + m["args"]


def start_llm_model(model_key):
    """Start llama-server for `model_key` in tmux session 'llm'.
    Returns True if (re)started, False if that model was already running."""
    if model_key not in MODELS:
        raise ValueError(f"unknown model: {model_key}")

    if tmux_has("llm") and current_model() == model_key:
        ensure_ddg_mcp()
        ensure_embed(model_key)
        ensure_crush_terminal()
        ensure_log_viewers()
        return False

    kill_orphaned_gpu_processes()
    ensure_ddg_mcp()          # before the model load, see ensure_ddg_mcp()
    ensure_embed(model_key)

    cmd_str = " ".join([shlex.quote(LLAMA_SERVER)] + [shlex.quote(a) for a in build_args(model_key)])
    if tmux_has("llm"):
        # keep the pane (and any attached viewer), only swap the process
        subprocess.run(["tmux", "respawn-pane", "-k", "-t", "llm", "bash", "-c", cmd_str], check=True)
    else:
        subprocess.run(["tmux", "new-session", "-d", "-s", "llm", "bash", "-c", cmd_str], check=True)
    with open(STATE_FILE, "w") as f:
        f.write(model_key)

    ensure_crush_terminal()
    ensure_log_viewers()
    return True


# -------------------------------------------------------- thermal guard ---
_thermal_hold = False


def gpu_edge_temps():
    """PCI address -> edge temperature (C).  hwmon numbers change across
    reboots, so look them up through the PCI address."""
    temps = {}
    for h in glob.glob("/sys/class/hwmon/hwmon*"):
        try:
            if open(h + "/name").read().strip() != "amdgpu":
                continue
            pci = os.path.basename(os.path.realpath(h + "/device"))
            temps[pci] = int(open(h + "/temp1_input").read().strip()) / 1000.0
        except (OSError, ValueError):
            continue
    return temps


def model_devices(model_key):
    dev = ""
    args = build_args(model_key)
    for i, a in enumerate(args[:-1]):
        if a in ("--device", "-dev"):
            dev = args[i + 1]
    return [d for d in dev.split(",") if d]


PW = TH["power"]
_power_now = {}   # PCI address -> watts we last set


def _read_cap_w(pci):
    """Current power cap in watts from sysfs (None if unreadable)."""
    for h in glob.glob("/sys/class/hwmon/hwmon*"):
        try:
            if open(h + "/name").read().strip() != "amdgpu":
                continue
            if os.path.basename(os.path.realpath(h + "/device")) != pci:
                continue
            return int(open(h + "/power1_cap").read().strip()) // 1000000
        except (OSError, ValueError):
            continue
    return None


def _set_power_cap(pci, watts):
    """Writing power1_cap needs root, so go through the sudoers-allowed helper."""
    r = subprocess.run(["sudo", "-n", PW["helper"], pci, str(watts)],
                       capture_output=True, text=True, timeout=10)
    ok = r.returncode == 0
    print(f"[power] {pci} -> {watts}W " + ("OK" if ok else "FAILED: " + (r.stderr or r.stdout).strip()),
          flush=True)
    return ok


def power_throttle(temps):
    """First line of defence: lower a hot GPU's power cap one step per watchdog
    cycle (>= soft_c) and raise it back (< relax_c) up to its base value, so the
    work continues on the same model instead of being swapped or stopped."""
    for pci, base in PW["base_w"].items():
        t = temps.get(pci)
        if t is None:
            continue
        cur = _power_now.get(pci) or _read_cap_w(pci) or base
        lo = PW["min_w"].get(pci, base)           # no min_w -> never throttled
        if t >= PW["soft_c"] and cur > lo:
            new = max(lo, cur - PW["step_w"])
        elif t < PW["relax_c"] and cur < base:
            new = min(base, cur + PW["step_w"])
        else:
            _power_now[pci] = cur
            continue
        if _set_power_cap(pci, new):
            _power_now[pci] = new


def thermal_guard():
    """Called by the watchdog.  Returns True while llm auto-recovery must stay paused.
      1. power_throttle: lower the hot GPU's power cap step by step (optional)
      2. hot GPU used by the model >= fallback_c -> switch to `fallback_model` (optional)
      3. any GPU >= stop_c -> stop llm (last resort), resume below resume_c"""
    global _thermal_hold
    temps = gpu_edge_temps()
    if not temps:
        return _thermal_hold
    hottest = max(temps.values())
    if PW["enabled"]:
        try:
            power_throttle(temps)
        except Exception as e:
            print(f"[power] throttle error: {e}", flush=True)
    if _thermal_hold:
        if hottest < TH["resume_c"]:
            print(f"[thermal] down to {hottest:.0f}C, resuming recovery", flush=True)
            _thermal_hold = False
        return _thermal_hold

    key = saved_model_key()
    fb = TH["fallback_model"]
    if hottest >= TH["stop_c"]:
        print(f"[thermal] {hottest:.0f}C >= {TH['stop_c']}C: stopping llm", flush=True)
        tmux_kill("llm")
        if fb and fb in MODELS:
            with open(STATE_FILE, "w") as f:
                f.write(fb)       # recover with the safe model
        _thermal_hold = True
        return True

    if fb and fb in MODELS and key and key != fb:
        used = set(model_devices(key))
        for dev, pci in TH["gpu_pci"].items():
            t = temps.get(pci)
            if t is not None and t >= TH["fallback_c"] and dev in used:
                print(f"[thermal] {dev} ({pci}) at {t:.0f}C: {key} -> {fb}", flush=True)
                try:
                    start_llm_model(fb)
                except Exception as e:
                    print(f"[thermal] fallback failed: {e}", flush=True)
                break
    return False


# ------------------------------------------------------------- watchdog ---
_last_attempt = {}


def _should_attempt(name):
    now = time.time()
    if now - _last_attempt.get(name, 0) < CFG["watchdog"]["cooldown"]:
        return False
    _last_attempt[name] = now
    return True


def _recover(name, fn):
    if _should_attempt(name):
        print(f"[watchdog] session '{name}' missing, restarting...", flush=True)
        try:
            fn()
        except Exception as e:
            print(f"[watchdog] {name} recovery failed: {e}", flush=True)


def watchdog_loop():
    while True:
        time.sleep(CFG["watchdog"]["interval"])
        if not _try_acquire_switch():
            continue  # a user-triggered switch is in progress
        try:
            hold = thermal_guard() if TH["enabled"] else False
            key = saved_model_key()
            if key and not tmux_has("llm") and not hold:
                _recover("llm", lambda: start_llm_model(key))
            if DDG["enabled"] and not tmux_has("ddg"):
                _recover("ddg", ensure_ddg_mcp)
            if EMB["enabled"] and not tmux_has("rag-embed"):
                _recover("rag-embed", ensure_embed)
            if CR["enabled"] and not tmux_has("crush"):
                _recover("crush", ensure_crush_terminal)
            if CR["enabled"] and tmux_has("crush"):
                ensure_crush_terminal()   # idempotent: re-spawns a dead ttyd
            ensure_log_viewers()
        except Exception as e:
            print(f"[watchdog] loop error: {e}", flush=True)
        finally:
            _release_switch()


# ----------------------------------------------------------------- HTTP ---
class Handler(BaseHTTPRequestHandler):
    def _cors(self):
        origin = CFG["server"]["cors_allow_origin"]
        if origin:
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization")

    def do_OPTIONS(self):
        self.send_response(200)
        self._cors()
        self.end_headers()

    def _json(self, obj, code=200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self._cors()
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _authorized(self):
        if not AUTH_TOKEN:
            return True
        return self.headers.get("Authorization", "") == f"Bearer {AUTH_TOKEN}"

    def _read_body(self):
        n = int(self.headers.get("Content-Length", 0))
        if n <= 0:
            return {}
        try:
            return json.loads(self.rfile.read(n))
        except json.JSONDecodeError:
            return {}

    def _panel(self):
        try:
            with open(os.path.join(PANEL_DIR, "index.html"), "rb") as f:
                body = f.read()
        except OSError:
            return self._json({"error": "panel/index.html not found"}, 404)
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = urlparse(self.path).path
        if path in ("/", "/index.html"):
            return self._panel()
        if path == "/status":
            mode = current_mode()
            return self._json({"mode": mode, "model": current_model(),
                               "stats": get_llm_stats() if mode == "llm" else None,
                               "auth_required": bool(AUTH_TOKEN)})
        if path == "/models":
            return self._json({"models": [
                {"key": k, "label": v.get("label", k), "note": v.get("note", "")}
                for k, v in MODELS.items()]})
        if path == "/sysinfo":
            return self._json({"cpu_percent": get_cpu_percent(), "mem": get_mem_info()})
        if path == "/ui-config":
            return self._json({"crush": CR["enabled"], "ttyd_port": CR["ttyd_port"],
                               "log_viewers": CR["log_viewers"],
                               "llm_log_port": CR["llm_log_port"],
                               "ddg_log_port": CR["ddg_log_port"] if DDG["enabled"] else None,
                               "embed_log_port": CR["embed_log_port"] if EMB["enabled"] else None,
                               "llama_port": LLAMA_PORT})
        self._json({"error": "not found"}, 404)

    def do_POST(self):
        if not self._authorized():
            return self._json({"ok": False, "message": "unauthorized"}, 401)
        try:
            if self.path == "/switch-llm-model":
                key = self._read_body().get("model")
                if not key:
                    return self._json({"ok": False, "message": "'model' is required"}, 400)
                if key not in MODELS:
                    return self._json({"ok": False, "message": f"unknown model: {key}"}, 400)
                if not _try_acquire_switch():
                    return self._json({"ok": False, "message":
                                       "another switch/recovery is in progress; retry in a few seconds"}, 429)
                try:
                    started = start_llm_model(key)
                finally:
                    _release_switch()
                label = MODELS[key].get("label", key)
                return self._json({"ok": True, "mode": "llm", "model": key, "restarted": started,
                                   "message": f"{label} started" if started
                                   else f"{label} is already running (not restarted)"})
            self._json({"error": "not found"}, 404)
        except ValueError as e:
            self._json({"ok": False, "message": str(e)}, 400)
        except Exception as e:
            self._json({"ok": False, "message": str(e)}, 500)

    def log_message(self, *args):
        pass


def force_fresh_crush_on_boot():
    """Re-create the Crush session whenever this service (re)starts.  An old
    session can keep a broken MCP connection (e.g. to DDG); a fresh one always
    reconnects.  Side effect: Crush's conversation history is reset."""
    if tmux_has("crush"):
        tmux_kill("crush")
    ensure_ddg_mcp()
    ensure_embed()
    ensure_crush_terminal()


def main():
    if CR["enabled"] and CR["restart_on_boot"]:
        try:
            print("boot: refreshing Crush/DDG...", flush=True)
            force_fresh_crush_on_boot()
        except Exception as e:
            print(f"boot: Crush/DDG refresh failed: {e}", flush=True)

    if DEFAULT_MODEL_ON_BOOT and current_mode() == "none":
        try:
            print(f"boot: starting default model {DEFAULT_MODEL_ON_BOOT}", flush=True)
            start_llm_model(DEFAULT_MODEL_ON_BOOT)
        except Exception as e:
            print(f"boot: default model failed: {e}", flush=True)

    host, port = CFG["server"]["bind"], int(CFG["server"]["port"])
    print(f"control server listening on http://{host}:{port}  (config: {CONFIG_PATH})", flush=True)
    if host != "127.0.0.1" and not AUTH_TOKEN:
        print("WARNING: listening beyond localhost without server.auth_token", flush=True)
    threading.Thread(target=watchdog_loop, daemon=True).start()
    ThreadingHTTPServer((host, port), Handler).serve_forever()


if __name__ == "__main__":
    main()
