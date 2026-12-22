#!/usr/bin/env python3
"""Show cache/storage status and manage cache services."""

import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import socket
import struct
import sys
import time
import uuid

DEFAULT_CONTROL_PORT = 19000
DEFAULT_STORAGE_HOST = '172.0.0.142'
DEFAULT_STORAGE_CONTROL_PORT = 18999
STATUS_ATTEMPTS = 2
STATUS_ATTEMPT_TIMEOUT = .5
MAX_JSON_BYTES = 1200
LENGTH = struct.Struct('!I')
DEFAULT_CACHE_NODES = [
    dict(server_id=server_id, host=f'172.0.0.{128 + server_id}',
         port=DEFAULT_CONTROL_PORT)
    for server_id in range(14)
]
def parse_targets(value):
    """Convert labels such as all, 1,2,5-7, or tianlaistore1 into server IDs."""
    if value is None or value.strip().lower() == 'all':
        return None
    selected = set()
    for item in value.split(','):
        item = item.strip().lower()
        if item.startswith('tianlaistore'):
            item = item[len('tianlaistore'):]
        if '-' in item:
            first, last = item.split('-', 1)
            if not first.isdigit() or not last.isdigit() or int(first) > int(last):
                raise ValueError('targets must use labels such as all, 1,2,5-7')
            labels = range(int(first), int(last) + 1)
        elif item.isdigit():
            labels = (int(item),)
        else:
            raise ValueError('targets must use labels such as all, 1,2,5-7')
        for label in labels:
            if not 1 <= label <= 14:
                raise ValueError('server labels must be between 1 and 14')
            selected.add(label - 1)
    if not selected:
        raise ValueError('at least one cache server is required')
    return selected


def select_nodes(nodes, targets):
    if targets is None:
        return list(nodes)
    selected = [node for node in nodes if node['server_id'] in targets]
    found = {node['server_id'] for node in selected}
    if found != targets:
        missing = ','.join(str(server_id + 1) for server_id in sorted(targets - found))
        raise ValueError(f'cache servers are absent from the node list: {missing}')
    return selected


def receive_exact(connection, size):
    data = bytearray()
    while len(data) < size:
        chunk = connection.recv(size - len(data))
        if not chunk:
            raise ConnectionError('TCP connection closed before the frame completed')
        data.extend(chunk)
    return bytes(data)


def receive_frame(connection):
    size = LENGTH.unpack(receive_exact(connection, LENGTH.size))[0]
    if not 1 <= size <= MAX_JSON_BYTES:
        raise ValueError('invalid TCP JSON frame length')
    return receive_exact(connection, size)


def send_frame(connection, body):
    if not 1 <= len(body) <= MAX_JSON_BYTES:
        raise ValueError('invalid TCP JSON frame length')
    connection.sendall(LENGTH.pack(len(body)) + body)

def query(node, acquisition, timeout):
    request = dict(version=1, request_id=uuid.uuid4().hex,
                   acquisition_id=acquisition, command='QUERY_STATUS')
    body = json.dumps(request, separators=(',', ':')).encode()
    error = None
    for attempt in range(STATUS_ATTEMPTS):
        attempt_timeout = min(timeout, STATUS_ATTEMPT_TIMEOUT)
        try:
            with socket.create_connection((node['host'], node.get('port', 19000)),
                                          timeout=attempt_timeout) as connection:
                connection.settimeout(attempt_timeout)
                send_frame(connection, body)
                reply = json.loads(receive_frame(connection))
            if not isinstance(reply, dict) or reply.get('request_id') != request['request_id']:
                raise ValueError('request ID mismatch')
            if reply.get('server_id') != node['server_id']:
                raise ValueError('server ID mismatch')
            if reply.get('status') == 'ERROR':
                return dict(reply, host=node['host'], runtime_state='ERROR')
            if not isinstance(reply.get('runtime_state'), str):
                raise ValueError('missing runtime state')
            return dict(reply, host=node['host'])
        except (ConnectionError, OSError, ValueError, json.JSONDecodeError) as caught:
            error = caught
            if attempt + 1 < STATUS_ATTEMPTS:
                time.sleep(.05)
    if isinstance(error, TimeoutError):
        state = 'NO_REPLY'
    elif isinstance(error, ValueError):
        state = 'ERROR'
    else:
        state = 'OFFLINE'
    return dict(server_id=node['server_id'], host=node['host'], status=state,
                runtime_state=state, error=str(error))


def snapshot(nodes, acquisition, timeout):
    with ThreadPoolExecutor(max_workers=len(nodes)) as workers:
        results = list(workers.map(lambda node: query(node, acquisition, timeout), nodes))
    return sorted(results, key=lambda item: item['server_id'])


def cache_service_snapshot(nodes, host, port, acquisition, timeout):
    """Ask the controller for systemd states while direct status queries run."""
    request = dict(version=1, request_id=uuid.uuid4().hex,
                   acquisition_id=acquisition, command='CACHE_SERVICE', action='STATUS',
                   server_ids=[node['server_id'] for node in nodes], force=False)
    body = json.dumps(request, separators=(',', ':')).encode()
    try:
        with socket.create_connection((host, port), timeout=max(timeout, 1)) as connection:
            connection.settimeout(max(timeout, 3))
            send_frame(connection, body)
            reply = json.loads(receive_frame(connection))
        if (reply.get('request_id') != request['request_id'] or
                reply.get('status') != 'OK' or not isinstance(reply.get('nodes'), dict)):
            raise ValueError('invalid cache service status reply')
        return reply['nodes']
    except (ConnectionError, OSError, ValueError, json.JSONDecodeError):
        return {}


def merge_service_states(results, service_states):
    """Replace ambiguous direct-query failures with authoritative service states."""
    for item in results:
        service = service_states.get(str(item['server_id']))
        if not isinstance(service, dict) or service.get('status') != 'OK':
            continue
        state = service.get('state', 'unknown')
        item['service_state'] = state
        # A direct reply may come from a manually started process. Do not
        # replace its actual state with the unrelated systemd service state.
        if item.get('runtime_state') not in ('OFFLINE', 'NO_REPLY'):
            continue
        if state in ('activating', 'reloading'):
            item['status'] = item['runtime_state'] = 'STARTING'
            item.pop('error', None)
        elif state in ('inactive', 'failed'):
            item['status'] = item['runtime_state'] = 'STOPPED'
            item.pop('error', None)
    return results


def remote_storage_snapshot(host, port, acquisition, timeout):
    request = dict(version=1, request_id=uuid.uuid4().hex,
                   acquisition_id=acquisition, command='QUERY_STORAGE')
    body = json.dumps(request, separators=(',', ':')).encode()
    try:
        with socket.create_connection((host, port), timeout=timeout) as connection:
            connection.settimeout(timeout)
            send_frame(connection, body)
            reply = json.loads(receive_frame(connection))
        if reply.get('request_id') != request['request_id']:
            raise ValueError('request ID mismatch')
        status = reply.get('storage')
        if not isinstance(status, dict) or status.get('service') != 'tianlai-storage':
            raise ValueError('invalid storage status reply')
        return status
    except (ConnectionError, OSError, ValueError, json.JSONDecodeError) as error:
        return dict(service='tianlai-storage', state='OFFLINE', error=str(error),
                    listeners_ready=0, listener_count=0, active_transfers=0,
                    event_id='', event_expected_lanes=0, event_completed_lanes=0,
                    event_expected_bytes=0,
                    event_aborted_lanes=0, event_written_bytes=0,
                    completed_lanes_total=0, aborted_lanes_total=0,
                    written_bytes_total=0, write_rate_bytes_per_second=0)


def load_nodes(path, include_disabled=False):
    try:
        nodes = json.loads(Path(path).read_text(encoding='utf-8'))
    except FileNotFoundError:
        if include_disabled:
            raise ValueError(f'node list not found: {path}; refusing service operation')
        print(f'WARNING: node list not found: {path}; using default addresses', file=sys.stderr)
        nodes = DEFAULT_CACHE_NODES
    if not isinstance(nodes, list) or not nodes:
        raise ValueError('node list is empty or invalid')
    enabled = [node for node in nodes if include_disabled or node.get('enabled', True)]
    if not enabled:
        raise ValueError('enabled node list is empty')
    return enabled


def format_uptime(milliseconds):
    if not isinstance(milliseconds, (int, float)) or milliseconds < 0:
        return '-'
    seconds = int(milliseconds // 1000)
    days, seconds = divmod(seconds, 86400)
    hours, seconds = divmod(seconds, 3600)
    minutes, seconds = divmod(seconds, 60)
    if days:
        return f'{days}d{hours:02d}h'
    if hours:
        return f'{hours}h{minutes:02d}m'
    if minutes:
        return f'{minutes}m{seconds:02d}s'
    return f'{seconds}s'


def format_bytes(value):
    if not isinstance(value, (int, float)) or value < 0:
        return '-'
    units = ('B', 'KiB', 'MiB', 'GiB', 'TiB')
    amount = float(value)
    for unit in units[:-1]:
        if amount < 1024:
            return f'{amount:.1f}{unit}'
        amount /= 1024
    return f'{amount:.1f}{units[-1]}'


def format_loss_rate(received, lost):
    if type(received) is not int or type(lost) is not int or received < 0 or lost < 0:
        return '-'
    total = received + lost
    if not total:
        return '-'
    # Keep small nonzero rates visible even after days of continuous capture.
    return f'{lost / total:.2e}'


def print_table(results):
    print(f"{'NODE':<16} {'IP':<15} {'STATE':<22} {'UPTIME':>8} {'RX_PORTS':<9} "
          f"{'EVENT':<13} {'LOST':>10} {'LOSS_RATE':>12} {'NO_DATA_PORTS':<14} {'LOSS_PORTS'}")
    for item in results:
        state = item.get('runtime_state', 'UNKNOWN')
        unavailable = state in ('OFFLINE', 'NO_REPLY', 'STOPPED', 'STARTING', 'ERROR')
        active, total = item.get('receiving_ports'), item.get('receive_ports')
        ports = (f'{active}/{total}' if not unavailable and type(active) is int and
                 type(total) is int and 0 <= active <= total else '-')
        inactive = ','.join(str(port) for port in item.get('inactive_ports', [])) or '-'
        uptime = format_uptime(item.get('uptime_ms')) if not unavailable else '-'
        losses = item.get('lost_by_port', {})
        loss_ports = ','.join(f'{port}:{count}' for port, count in
                              sorted(losses.items(), key=lambda entry: int(entry[0]))) or '-'
        lost = item.get('lost_packets', '-') if not unavailable else '-'
        rate = format_loss_rate(item.get('received_packets'), lost)
        print(f"{'tianlaistore' + str(item['server_id'] + 1):<16} {item.get('host', '-'):<15} {state:<22} "
              f"{uptime:>8} {ports:<9} "
              f"{item.get('event_state', '-'):<13} {str(lost):>10} "
              f"{rate:>12} {inactive:<14} {loss_ports}")


def common_period_range(results):
    if not results:
        return None
    for item in results:
        if (item.get('runtime_state') in ('OFFLINE', 'NO_REPLY', 'STOPPED', 'STARTING', 'ERROR') or
                type(item.get('oldest_period')) is not int or
                type(item.get('settled_end')) is not int or
                item['oldest_period'] >= item['settled_end']):
            return None
    oldest = max(item['oldest_period'] for item in results)
    end = min(item['settled_end'] for item in results)
    return (oldest, end) if oldest < end else None


def print_periods(results, integration_per_trace):
    print(f"{'NODE':<16} {'STATE':<22} {'OLDEST':>12} "
          f"{'SETTLED_END':>12} {'LATEST':>12} {'TRACE':>8} {'INTEGRATION':>12}")
    online = []
    for item in results:
        state = item.get('runtime_state', 'UNKNOWN')
        oldest = item.get('oldest_period')
        end = item.get('settled_end')
        usable = (state not in ('OFFLINE', 'NO_REPLY', 'STOPPED', 'STARTING', 'ERROR') and
                  type(oldest) is int and type(end) is int and
                  oldest < end)
        if usable:
            latest = end - 1
            trace, integration = divmod(latest, integration_per_trace)
            online.append(item)
            values = (str(oldest), str(end), str(latest), str(trace), str(integration))
        else:
            values = ('-', '-', '-', '-', '-')
        print(f"{'tianlaistore' + str(item['server_id'] + 1):<16} {state:<22} "
              f"{values[0]:>12} {values[1]:>12} {values[2]:>12} "
              f"{values[3]:>8} {values[4]:>12}")

    if len(online) != len(results) or not online:
        print('COMMON unavailable: one or more nodes are unavailable or have no settled data')
        return False
    common = common_period_range(results)
    if common is None:
        print('COMMON unavailable: nodes have no overlapping settled period range')
        return False
    oldest, end = common
    latest = end - 1
    trace, integration = divmod(latest, integration_per_trace)
    print(f'COMMON range=[{oldest},{end}) latest={latest} '
          f'trace={trace} integration={integration}')
    if not all(item.get('accept_trigger') is True for item in online):
        print('Trigger not ready; check tltrigger status')
    return True


def storage_snapshot(path):
    try:
        status = json.loads(Path(path).read_text(encoding='utf-8'))
        if status.get('service') != 'tianlai-storage':
            raise ValueError('invalid storage status')
        pid = status.get('pid')
        if type(pid) is not int or pid <= 0:
            raise ValueError('invalid storage PID')
        updated = status.get('updated_unix')
        if type(updated) is not int or abs(time.time() - updated) > 10:
            raise ValueError('stale storage status')
        try:
            os.kill(pid, 0)
        except PermissionError:
            pass  # An unprivileged monitor cannot signal the root-owned service.
        return status
    except (OSError, ValueError, json.JSONDecodeError) as error:
        return dict(service='tianlai-storage', state='OFFLINE', error=str(error),
                    listeners_ready=0, listener_count=0, active_transfers=0,
                    event_id='', event_expected_lanes=0, event_completed_lanes=0,
                    event_expected_bytes=0,
                    event_aborted_lanes=0, event_written_bytes=0,
                    completed_lanes_total=0, aborted_lanes_total=0,
                    written_bytes_total=0, write_rate_bytes_per_second=0)


def print_storage(status):
    state = status.get('state', 'OFFLINE')
    listeners = f"{status.get('listeners_ready', 0)}/{status.get('listener_count', 0)}"
    state_age = format_uptime(status.get('state_age_ms'))
    rate = format_bytes(status.get('write_rate_bytes_per_second', 0)) + '/s'
    event = status.get('event_id') or '-'
    event_lanes = f"{status.get('event_completed_lanes', 0)}/{status.get('event_expected_lanes', 0)}"
    written = status.get('event_written_bytes', 0)
    expected = status.get('event_expected_bytes', 0)
    print('STORAGE')
    print(f"  state={state} age={state_age} listeners={listeners} "
          f"active_lanes={status.get('active_transfers', 0)} rate={rate}")
    if event != '-':
        label = ('last_event' if not status.get('active_transfers', 0) and
                 status.get('event_expected_lanes', 0) and
                 status.get('event_completed_lanes', 0) ==
                 status.get('event_expected_lanes', 0) else 'event')
        progress = (f" progress~={min(100.0, written * 100.0 / expected):.1f}%"
                    if expected else '')
        total = f"/{format_bytes(expected)}" if expected else ''
        print(f"  {label}={event}{progress} written={format_bytes(written)}{total} "
              f"lanes={event_lanes} aborted={status.get('event_aborted_lanes', 0)}")
    notification = status.get('notification_state')
    notification_error = status.get('notification_error')
    if (notification and notification != 'IDLE') or notification_error:
        print(f"  notification={notification}" +
              (f" error={notification_error}" if notification_error else ''))
    error = status.get('last_error') or status.get('error')
    if error:
        print(f"  last_error={error}")


def local_storage_snapshot(path):
    if path == '-':
        return None
    status_path = Path(path)
    service = Path('/etc/systemd/system/tianlai-storage.service')
    if not status_path.exists() and not service.exists():
        return None
    return storage_snapshot(status_path)


def read_storage(arguments):
    status = remote_storage_snapshot(arguments.storage_host, arguments.storage_port,
                                     arguments.acquisition, arguments.timeout)
    if status.get('state') == 'OFFLINE':
        local = local_storage_snapshot(arguments.storage_status)
        if local is not None:
            return local
    return status


def confirm_destructive(action, nodes, assume_yes):
    if assume_yes:
        return
    labels = ','.join(str(node['server_id'] + 1) for node in nodes)
    if not sys.stdin.isatty():
        raise RuntimeError('use --yes for non-interactive stop or restart')
    print(f'{action} cache servers {labels}; in-memory data will be lost. Continue? [y/N] ',
          end='', file=sys.stderr, flush=True)
    answer = input()
    if answer.strip().lower() not in ('y', 'yes'):
        raise RuntimeError('cancelled')


def manage_services(action, nodes, host, port, acquisition, timeout, assume_yes, force,
                    as_json=False):
    """Ask the central controller to manage selected node services in parallel."""
    if action in ('stop', 'restart'):
        confirm_destructive(action, nodes, assume_yes)
    request = dict(version=1, request_id=uuid.uuid4().hex,
                   acquisition_id=acquisition, command='CACHE_SERVICE',
                   action=action.upper(),
                   server_ids=[node['server_id'] for node in nodes], force=force)
    body = json.dumps(request, separators=(',', ':')).encode()
    reply = None
    last_error = None
    for _ in range(3):
        try:
            with socket.create_connection((host, port), timeout=max(timeout, 5)) as connection:
                connection.settimeout(90)
                send_frame(connection, body)
                candidate = json.loads(receive_frame(connection))
            if isinstance(candidate, dict) and candidate.get('request_id') == request['request_id']:
                reply = candidate
                break
        except (ConnectionError, OSError, ValueError, json.JSONDecodeError) as error:
            last_error = error
    if reply is None:
        raise RuntimeError(f'cache service controller unavailable: {last_error}')
    if reply.get('request_id') != request['request_id']:
        raise RuntimeError('cache service reply ID mismatch')
    if reply.get('status') == 'ERROR':
        raise RuntimeError(reply.get('error', 'cache service operation failed'))
    failed = False
    node_results = reply.get('nodes', {})
    if not isinstance(node_results, dict):
        raise RuntimeError('invalid cache service result')
    expected_ids = {str(node['server_id']) for node in nodes}
    if set(node_results) != expected_ids:
        raise RuntimeError('incomplete cache service result')
    if reply.get('errors_omitted'):
        print('WARNING: some error details were omitted; inspect affected nodes locally',
              file=sys.stderr)
    if as_json:
        print(json.dumps(reply, indent=2, ensure_ascii=False))
    for server_id, result in sorted(node_results.items(), key=lambda item: int(item[0])):
        label = int(server_id) + 1
        status = result.get('status', 'ERROR')
        state = result.get('state', 'unknown')
        error = result.get('error', '')
        if not as_json:
            print(f'tianlaistore{label}: {status} state={state}' +
                  (f' error={error}' if error else ''))
        failed = failed or status not in ('OK', 'ACCEPTED')
    return 1 if failed else 0


def main():
    parser = argparse.ArgumentParser(
        description=__doc__,
        epilog='Examples: tlcache | tlcache storage | tlcache --watch 2 | '
               'tlcache start 1-3 | tlcache stop 1-3 --yes')
    parser.add_argument('command', nargs='?',
                        choices=('status', 'storage', 'period', 'start', 'stop', 'restart'),
                        default='status')
    parser.add_argument('targets', nargs='?', help='all or labels such as 1,2,5-7')
    parser.add_argument('--nodes', default='/opt/tianlai-store/config/nodes.json',
                        help=argparse.SUPPRESS)
    parser.add_argument('--storage-status', default='/run/tianlai-storage-status.json',
                        help=argparse.SUPPRESS)
    parser.add_argument('--storage-host', default=DEFAULT_STORAGE_HOST,
                        help=argparse.SUPPRESS)
    parser.add_argument('--storage-port', type=int, default=DEFAULT_STORAGE_CONTROL_PORT,
                        help=argparse.SUPPRESS)
    parser.add_argument('--acquisition', default='tianlai', help=argparse.SUPPRESS)
    parser.add_argument('--integration-per-trace', type=int, default=50000,
                        help=argparse.SUPPRESS)
    parser.add_argument('--timeout', type=float, default=1.0, help=argparse.SUPPRESS)
    parser.add_argument('--yes', action='store_true', help='skip the stop/restart confirmation')
    parser.add_argument('--force', action='store_true',
                        help='allow stop/restart while a selected node reports an active event')
    parser.add_argument('--watch', type=float, default=0,
                        help='refresh interval in seconds; zero prints once')
    parser.add_argument('--json', action='store_true', help='print JSON for display software')
    arguments = parser.parse_args()
    if not 1 <= arguments.integration_per_trace <= (1 << 23):
        raise ValueError('invalid integration periods per trace')
    if arguments.timeout <= 0 or arguments.watch < 0:
        raise ValueError('timeout must be positive and watch must be non-negative')
    targets = parse_targets(arguments.targets)
    if arguments.command in ('start', 'stop', 'restart'):
        nodes = select_nodes(load_nodes(arguments.nodes, include_disabled=True), targets)
        return manage_services(arguments.command, nodes, arguments.storage_host,
                               arguments.storage_port, arguments.acquisition,
                               arguments.timeout, arguments.yes, arguments.force,
                               arguments.json)
    if arguments.command == 'storage':
        if targets is not None:
            raise ValueError('storage does not accept cache-node targets')
        try:
            while True:
                storage = read_storage(arguments)
                if arguments.watch and sys.stdout.isatty():
                    print('\033[2J\033[H', end='')
                if arguments.json:
                    print(json.dumps(storage, indent=2, ensure_ascii=False))
                else:
                    print_storage(storage)
                if not arguments.watch:
                    return 1 if storage.get('state') in (
                        'OFFLINE', 'ERROR', 'NOTIFICATION_RETRY') else 0
                time.sleep(max(arguments.watch, 0.2))
        except KeyboardInterrupt:
            return 0
    nodes = select_nodes(load_nodes(arguments.nodes), targets)
    try:
        while True:
            with ThreadPoolExecutor(max_workers=3) as workers:
                storage_future = workers.submit(
                    remote_storage_snapshot, arguments.storage_host, arguments.storage_port,
                    arguments.acquisition, arguments.timeout)
                cache_future = workers.submit(
                    snapshot, nodes, arguments.acquisition, arguments.timeout)
                services_future = workers.submit(
                    cache_service_snapshot, nodes, arguments.storage_host,
                    arguments.storage_port, arguments.acquisition, arguments.timeout)
                storage = storage_future.result()
                results = merge_service_states(cache_future.result(), services_future.result())
            local_storage = local_storage_snapshot(arguments.storage_status)
            if storage.get('state') == 'OFFLINE' and local_storage is not None:
                storage = local_storage
            if arguments.watch and sys.stdout.isatty():
                print('\033[2J\033[H', end='')
            if arguments.json:
                print(json.dumps({'storage': storage, 'cache_nodes': results},
                                 indent=2, ensure_ascii=False))
                period_ready = (arguments.command != 'period' or
                                common_period_range(results) is not None)
            elif arguments.command == 'period':
                print_storage(storage)
                period_ready = print_periods(results, arguments.integration_per_trace)
            else:
                print_storage(storage)
                print('CACHE NODES')
                print_table(results)
                period_ready = True
            if not arguments.watch:
                unhealthy = storage.get('state') in ('OFFLINE', 'ERROR', 'NOTIFICATION_RETRY') or any(
                    item.get('runtime_state') in ('OFFLINE', 'NO_REPLY', 'STOPPED', 'STARTING', 'ERROR')
                    for item in results)
                return 1 if unhealthy or not period_ready else 0
            time.sleep(max(arguments.watch, 0.2))
    except KeyboardInterrupt:
        return 0


if __name__ == '__main__':
    try:
        raise SystemExit(main())
    except (ValueError, RuntimeError) as error:
        print(f'ERROR: {error}', file=sys.stderr)
        raise SystemExit(2)
