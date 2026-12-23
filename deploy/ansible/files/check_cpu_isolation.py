#!/usr/bin/python3
"""Read live isolation state without writing kernel settings or NIC registers."""
import argparse
from collections import Counter
from pathlib import Path
import re
import subprocess
import sys


def cpus(value):
    result = set()
    for item in value.split(","):
        if item:
            first, _, last = item.partition("-")
            result.update(range(int(first), int(last or first) + 1))
    return result


def mask(value):
    return int(value.replace(",", ""), 16)


def read(path):
    try:
        return Path(path).read_text().strip()
    except OSError:
        return None


def report(label, value, ok):
    global failed
    failed |= ok is False
    state = "SKIP" if ok is None else "OK" if ok else "WARN"
    print(f"{state:4} {label:20} {value}")


parser = argparse.ArgumentParser()
parser.add_argument("--config", default="/opt/tianlai-store/config/server.yaml")
args = parser.parse_args()
config = read(args.config)
if not config:
    sys.exit(f"Cannot read {args.config}")
rx = {int(n) for n in re.findall(r"(?m)^cpuId[0-9]+:[ \t]*([0-9]+)", config)}
if len(rx) not in (4, 8):
    sys.exit("Expected four or eight distinct receive CPUs")
bits = sum(1 << n for n in rx)
failed = False
print("RX CPUs:", sorted(rx))
root = Path("/sys/devices/system/cpu")
for name in ("isolated", "nohz_full"):
    value = read(root / name)
    report(name, value or "-", bool(value and value != "(null)" and rx <= cpus(value)))

params = dict(arg.split("=", 1) for arg in (read("/proc/cmdline") or "").split() if "=" in arg)
flags = params.get("isolcpus", "").split(",")
report("managed_irq", params.get("isolcpus", "-"), "managed_irq" in flags)
rcu = params.get("rcu_nocbs", "")
report("rcu_nocbs", rcu or "-", rcu == "all" or rx <= cpus(rcu))
for name, path in (("default IRQ mask", "/proc/irq/default_smp_affinity"),
                   ("workqueue mask", "/sys/devices/virtual/workqueue/cpumask")):
    value = read(path)
    report(name, value or "-", bool(value and not mask(value) & bits))

hits = []
checked = 0
for path in Path("/proc/irq").glob("[0-9]*/effective_affinity_list"):
    value = read(path)
    if value:
        checked += 1
        if cpus(value) & rx:
            hits.append(path.parent.name)
report("IRQ targets on RX", f"{len(hits)}/{checked} IRQs {hits[:16]}", bool(checked and not hits))

pid = subprocess.run(["systemctl", "show", "-p", "MainPID", "--value",
                               "irqbalance.service"], text=True, stdout=subprocess.PIPE).stdout.strip()
if pid and pid != "0":
    env = read(f"/proc/{pid}/environ")
    data = dict(entry.split("=", 1) for entry in (env or "").split("\0") if "=" in entry)
    banned = data.get("IRQBALANCE_BANNED_CPULIST", "")
    old = data.get("IRQBALANCE_BANNED_CPUS", "0")
    report("irqbalance", f"list={banned or '-'} mask={old}",
           bool(env and (rx <= cpus(banned) if banned else mask(old) & bits == bits)))
else:
    report("irqbalance", "not running", None)

gov = Counter(read(p) for p in root.glob("cpufreq/policy*/scaling_governor"))
report("governors", dict(gov) or "unavailable", set(gov) == {"performance"} if gov else None)
numa = read("/proc/sys/kernel/numa_balancing")
report("NUMA balancing", numa or "-", numa == "0" if numa is not None else None)
sys.exit(int(failed))
