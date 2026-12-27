#!/bin/bash
# Set power caps (and disable runtime power management) for AMD GPUs.
# Installed to /usr/local/sbin/gpu-limits.sh and run at boot by gpu-limits.service.
#
# Configure in /etc/llm-switcher/gpu-limits.conf (shell syntax):
#   GPU_CAPS="0000:17:00.0=55 0000:65:00.0=85"     # <PCI address>=<watts>
#
# Why: on Polaris cards (RX 470/480/570/580) a GPU that sits idle can enter
# runtime-PM "BACO" and then hide its sensors (N/A) or refuse writes to
# power1_cap ("Device or resource busy").  Forcing power/control=on avoids that.
# Capping the hottest card keeps long generations from overheating it.
CONF=/etc/llm-switcher/gpu-limits.conf
[ -f "$CONF" ] && . "$CONF"

set_cap() {   # $1 = PCI address, $2 = microwatts
  for h in /sys/class/hwmon/hwmon*; do
    [ "$(cat "$h/name" 2>/dev/null)" = amdgpu ] || continue
    [ "$(basename "$(readlink -f "$h/device")")" = "$1" ] && echo "$2" > "$h/power1_cap"
  done
}

for pair in $GPU_CAPS; do
  pci="${pair%%=*}"; watts="${pair##*=}"
  echo on > "/sys/bus/pci/devices/$pci/power/control" 2>/dev/null
  set_cap "$pci" "$((watts * 1000000))"
done
