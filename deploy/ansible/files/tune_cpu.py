#!/usr/bin/python3
"""Apply the selected host settings once, after boot."""
import argparse
from pathlib import Path
import sys

parser = argparse.ArgumentParser()
parser.add_argument("--rx", required=True)
parser.add_argument("--workqueue")
parser.add_argument("--performance", action="store_true")
parser.add_argument("--disable-numa", action="store_true")
args = parser.parse_args()
cpu = Path("/sys/devices/system/cpu")
if (cpu / "isolated").read_text().strip() != args.rx:
    sys.exit("Unexpected isolated CPUs; check GRUB before tuning")

settings = []
if args.workqueue:
    settings.append((Path("/sys/devices/virtual/workqueue/cpumask"), args.workqueue))
if args.disable_numa:
    settings.append((Path("/proc/sys/kernel/numa_balancing"), "0"))
if args.performance:
    policies = list(cpu.glob("cpufreq/policy*"))
    if not policies:
        print("SKIP: no cpufreq policies")
    for policy in policies:
        choices = policy / "scaling_available_governors"
        if choices.exists() and "performance" in choices.read_text().split():
            settings.append((policy / "scaling_governor", "performance"))
        else:
            print(f"SKIP: performance unavailable on {policy}")

failed = False
for path, value in settings:
    try:
        if not path.exists():
            print(f"SKIP: {path} unavailable")
            continue
        path.write_text(value + "\n")
        print(f"{path} -> {path.read_text().strip()}")
    except OSError as exc:
        print(f"ERROR: {path}: {exc}", file=sys.stderr)
        failed = True
sys.exit(int(failed))
