#!/bin/bash
# Set ONE GPU's power cap.  Called by control_server.py through sudo (see
# scripts/install.sh --gpu-limits) when thermal.power.enabled = true.
#
#   gpu-cap.sh <PCI address> <watts>
#
# Safety: only PCI addresses listed in GPU_CAPS of /etc/llm-switcher/gpu-limits.conf
# are accepted, and the value is clamped to what the driver reports
# (power1_cap_min / power1_cap_max).  It writes nothing else.
set -u
CONF=/etc/llm-switcher/gpu-limits.conf
PCI="${1:-}"; W="${2:-}"
[ -f "$CONF" ] && . "$CONF"

allowed=0
for pair in ${GPU_CAPS:-}; do [ "${pair%%=*}" = "$PCI" ] && allowed=1; done
[ "$allowed" = 1 ] || { echo "pci not allowed (not in GPU_CAPS): $PCI" >&2; exit 2; }
[[ "$W" =~ ^[0-9]+$ ]] || { echo "bad watts: $W" >&2; exit 2; }
[ "$W" -ge 10 ] && [ "$W" -le 400 ] || { echo "watts out of range (10-400): $W" >&2; exit 2; }

for h in /sys/class/hwmon/hwmon*; do
  [ "$(cat "$h/name" 2>/dev/null)" = amdgpu ] || continue
  [ "$(basename "$(readlink -f "$h/device")")" = "$PCI" ] || continue
  uw=$((W * 1000000))
  min=$(cat "$h/power1_cap_min" 2>/dev/null || echo 0)
  max=$(cat "$h/power1_cap_max" 2>/dev/null || echo 999000000)
  [ "$uw" -lt "$min" ] && uw=$min
  [ "$uw" -gt "$max" ] && uw=$max
  echo "$uw" > "$h/power1_cap" && echo "$PCI cap=$((uw / 1000000))W"
  exit 0
done
echo "gpu not found: $PCI" >&2
exit 1
