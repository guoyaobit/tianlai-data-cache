#!/usr/bin/env python3
"""Inspect Intel 82599 SFP RX settings or sample error counters while ixcap owns BAR0."""

import argparse
import ctypes
import fcntl
import mmap
import os
from pathlib import Path
import platform
import re
import subprocess
import sys
import time
from contextlib import ExitStack


PCI = Path('/sys/bus/pci/devices')
BDF = r'[0-9a-f]{4}:[0-9a-f]{2}:[0-9a-f]{2}\.[0-7]'
# Linux ixgbe_type.h. The cache configures one RX queue per PCI function.
CRCERRS = 0x04000
RLEC = 0x04040
MPC = tuple(0x03FA0 + 4 * i for i in range(8))
QPRDC0 = 0x01430
BAR_BYTES = 0x5000
RXPBSIZE = tuple(0x03C00 + 4 * i for i in range(8))
RDLEN0 = 0x01008
RDH0 = 0x01010
RDT0 = 0x01018
RXDCTL0 = 0x01028
SRRCTL0 = 0x02100
RX_DESCRIPTOR_BYTES = 16


def configured_ports(path, selected):
    ports = {}
    for line in path.read_text().splitlines():
        match = re.fullmatch(r'\s*deviceName(\d+):\s*(.*?)\s*', line.split('#', 1)[0])
        if not match:
            continue
        port = int(match[1])
        if selected and port not in selected:
            continue
        address = match[2].strip('"\'').lower()
        if not re.fullmatch(BDF, address) or port in ports or address in ports.values():
            raise ValueError(f'Invalid or duplicate deviceName{port}: {address}')
        ports[port] = address
    if not ports or set(selected).difference(ports):
        raise ValueError('No matching receive ports in server.yaml')
    return ports


def check_owner(pid, device):
    if (device / 'driver').is_symlink():
        raise RuntimeError(f'{device.name}: kernel driver bound, refusing BAR access')
    maps = Path(f'/proc/{pid}/maps').read_text()
    if not any(line.endswith(f'/{device.name}/resource0') for line in maps.splitlines()):
        raise RuntimeError(f'{device.name}: BAR0 not mapped by PID {pid}')


def map_device(stack, pid, address, *, counters=True):
    device = PCI / address
    ids = tuple(int((device / key).read_text(), 16) for key in ('vendor', 'device'))
    if ids != (0x8086, 0x10fb):
        raise RuntimeError(f'{address}: unsupported PCI ID {ids[0]:04x}:{ids[1]:04x}')
    if counters:
        lock = stack.enter_context(open(f'/run/tianlai-nic-{address}.lock', 'a'))
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError(f'{address}: another nic_stats reader is active') from None
    check_owner(pid, device)
    resource = stack.enter_context(open(device / 'resource0', 'rb', buffering=0))
    if os.fstat(resource.fileno()).st_size < BAR_BYTES:
        raise RuntimeError(f'{address}: BAR0 too small')
    # Python's from_buffer requires writable memory. Map read-only via libc
    # instead so each register can be accessed as a single aligned uint32.
    libc = ctypes.CDLL(None, use_errno=True)
    libc.mmap.argtypes = [ctypes.c_void_p, ctypes.c_size_t, ctypes.c_int,
                          ctypes.c_int, ctypes.c_int, ctypes.c_long]
    libc.mmap.restype = ctypes.c_void_p
    libc.munmap.argtypes = [ctypes.c_void_p, ctypes.c_size_t]
    base = libc.mmap(None, BAR_BYTES, mmap.PROT_READ, mmap.MAP_SHARED, resource.fileno(), 0)
    if base == ctypes.c_void_p(-1).value:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error), resource.name)
    stack.callback(libc.munmap, base, BAR_BYTES)
    return base


def read32(bar, offset):
    # Use aligned native uint32 loads on x86-64. Never copy a whole MMIO page.
    value = ctypes.c_uint32.from_address(bar + offset).value
    if value == 0xffffffff:
        raise RuntimeError(f'Invalid BAR read at 0x{offset:04x}, check device state')
    return value


def sample(bar):
    def read(offset):
        return read32(bar, offset)

    return read(CRCERRS), sum(read(offset) for offset in MPC), read(QPRDC0), read(RLEC)


def show_rx_config(port, bar):
    # Only non-clearing registers. RDH and RDT are independent, live snapshots.
    buffers = [read32(bar, offset) >> 10 for offset in RXPBSIZE]
    length = read32(bar, RDLEN0)
    control = read32(bar, RXDCTL0)
    split = read32(bar, SRRCTL0)
    head = read32(bar, RDH0)
    tail = read32(bar, RDT0)
    enabled = bool(control & 0x02000000)
    drop = bool(split & 0x10000000)
    descriptor_type = (split >> 25) & 7
    mode = {0: 'legacy', 1: 'advanced-one-buffer', 2: 'header-split',
            4: 'header-replication', 5: 'always-split'}.get(descriptor_type, 'unknown')
    print(f'RX{port} RXPBSIZE[0..7] KiB={buffers} total_KiB={sum(buffers)}')
    print(f'  queue=0 enabled={enabled} ring_bytes={length} '
          f'descriptors={length // RX_DESCRIPTOR_BYTES} RDH={head} RDT={tail}')
    print(f'  mode={mode} packet_buffer_KiB={split & 0x7f} drop_en={drop} '
          f'SRRCTL=0x{split:08x} RXDCTL=0x{control:08x}')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', type=Path, default=Path('/opt/tianlai-store/config/server.yaml'))
    parser.add_argument('--port', type=int, action='append', default=[], help='RX index, repeatable')
    parser.add_argument('--pid', type=int, help='PID for a manually started cache process')
    parser.add_argument('--interval', type=int, default=1, help='seconds between samples')
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--check', action='store_true', help='validate mappings without reading counters')
    mode.add_argument('--rx-config', action='store_true',
                      help='show RX packet buffers and queue 0 once without clearing counters')
    args = parser.parse_args()
    if platform.machine() != 'x86_64' or sys.platform != 'linux' or args.interval < 1:
        parser.error('Requires Linux x86-64 and interval >= 1 second')
    pid = args.pid
    if pid is None:
        pid = int(subprocess.check_output(
            ['systemctl', 'show', '-p', 'MainPID', '--value', 'tianlai-cache.service']))
    if pid <= 0 or not Path(f'/proc/{pid}/exe').readlink().name.startswith('tianlai-store-'):
        raise RuntimeError('No running Tianlai cache process')
    ports = configured_ports(args.config, args.port)
    with ExitStack() as stack:
        bars = {}
        for port, address in sorted(ports.items()):
            bars[port] = map_device(stack, pid, address, counters=not args.rx_config)
            print(f'RX{port} {address} 8086:10fb PID={pid} mapped read-only')
        if args.check:
            return
        if args.rx_config:
            for port, bar in bars.items():
                check_owner(pid, PCI / ports[port])
                show_rx_config(port, bar)
            return
        print('Counters clear on read. BASE is historical. DELTA is per interval. Ctrl+C to stop.')
        print('TIME                SAMPLE PORT        CRC     MISSED     QDROP0     LENGTH')
        label = 'BASE'
        while True:
            for port, bar in bars.items():
                check_owner(pid, PCI / ports[port])
                values = sample(bar)
                timestamp = time.strftime('%Y-%m-%d %H:%M:%S')
                print(f'{timestamp} {label:<6} {port:4d}' +
                      ''.join(f' {v:10d}' for v in values), flush=True)
            label = 'DELTA'
            time.sleep(args.interval)


if __name__ == '__main__':
    try:
        main()
    except KeyboardInterrupt:
        pass
    except (OSError, RuntimeError, ValueError, subprocess.CalledProcessError) as error:
        sys.exit(f'ERROR: {error}')
