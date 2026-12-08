"""Run or check the same-PC adapter; never replay a movement on startup."""
import argparse
from contextlib import closing
import json
from pathlib import Path
import re
import signal
import sqlite3
import sys
import threading
import time
from datetime import datetime, timezone
from urllib.request import Request, urlopen

from configure_live_agv import local_address, positive, settings_path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from process_owner import OwnerWatch, clear_owner_record, write_owner_record

# With --owner-pid the adapter closes normally once its server has been gone for
# this many consecutive checks. It never sends a movement to do so.
OWNER_CHECK_SECONDS = 1.0
OWNER_MISSING_CHECKS = 3


class AdapterReference:
    """Bind the listener before constructing the journal or claiming control."""
    target = None

    def __getattr__(self, name):
        return getattr(self.target, name)


class StartupBlocked(Exception):
    pass


# Standby baseline: the ESP32 boot in which an operator confirmed the physical
# point-2 / 85-degree standby. Firmware boots at "point 2" by software alone, so
# only an operator registration creates a baseline; a reboot invalidates it.
STANDBY_POSITION = 2
STANDBY_FORK_DEG = 85
REGISTRATION_WAIT_SECONDS = 3.0


def standby_record_path(journal):
    return Path(str(journal) + '-standby.json')


def _journal_snapshot(journal):
    """Read-only: lane plus (rowid, state) of every journal command."""
    if not journal.exists():
        return {}, []
    with closing(sqlite3.connect(journal.as_uri() + '?mode=ro', uri=True)) as db:
        row = db.execute("SELECT value FROM agv_meta WHERE key='lane'").fetchone()
        commands = db.execute('SELECT rowid, result FROM agv_commands ORDER BY rowid').fetchall()
    return (json.loads(row[0]) if row else {}), [(r, json.loads(v).get('state')) for r, v in commands]


def write_standby_record(journal, boot_id, source):
    _, commands = _journal_snapshot(journal)
    record = {'boot_id': boot_id, 'position': STANDBY_POSITION, 'fork_deg': STANDBY_FORK_DEG,
              'last_command_rowid': commands[-1][0] if commands else 0, 'source': source,
              'recorded_at': datetime.now(timezone.utc).isoformat(timespec='seconds')}
    standby_record_path(journal).write_text(json.dumps(record), encoding='utf-8')


def read_standby_record(journal):
    try:
        record = json.loads(standby_record_path(journal).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None
    if (not isinstance(record, dict) or type(record.get('boot_id')) is not str
            or type(record.get('last_command_rowid')) is not int):
        return None
    return record


def standby_blockers(journal, raw):
    """Reasons a stopped AGV may NOT be re-registered at standby. Empty means safe."""
    reasons = []
    lane, commands = _journal_snapshot(journal)
    record = read_standby_record(journal)
    if raw.get('state') != 'stopped':
        return ['device is not in the idle stopped state']  # ready/active devices need nothing
    if record is None:
        reasons.append('no operator-confirmed standby baseline (register position 2 once)')
    elif record['boot_id'] != raw.get('boot_id'):
        reasons.append('AGV rebooted since the operator-confirmed standby')
    if raw.get('position') != STANDBY_POSITION:
        reasons.append(f"device position is {raw.get('position')}, not {STANDBY_POSITION}")
    if raw.get('servo_angle') != STANDBY_FORK_DEG or raw.get('fork_moving') is not False:
        reasons.append(f'fork output is not a settled {STANDBY_FORK_DEG} degrees')
    if raw.get('mode') != 'auto':
        reasons.append('device is not in auto mode')
    if raw.get('control_connected') is not False:
        reasons.append('another controller holds the device')
    if (lane.get('recovery') or lane.get('cycle_id') or lane.get('pause_id')
            or lane.get('phase', 'READY') not in ('READY', 'CLOSED')):
        reasons.append('journal has recovery, an open cycle or a pause')
    if any(state in ('ACCEPTED', 'RUNNING') for _, state in commands):
        reasons.append('journal has unfinished commands')
    after = record['last_command_rowid'] if record else 0
    if any(state == 'UNKNOWN' and rowid > after for rowid, state in commands):
        reasons.append('journal has an unconfirmed (UNKNOWN) command')
    return reasons


def register_position(client, point, expected_boot=None):
    """Send set-position exactly once and wait for it to be observed; never resend."""
    client.connect()
    client.set_position(point)
    deadline = time.monotonic() + REGISTRATION_WAIT_SECONDS
    while True:
        raw = client.status()
        if expected_boot is not None and raw['boot_id'] != expected_boot:
            raise StartupBlocked('AGV rebooted during position registration; reconcile before retrying.')
        if raw['position'] == point and raw['state'] == 'ready':
            return raw
        if time.monotonic() >= deadline:
            raise StartupBlocked('Position registration was not observed; reconcile before retrying.')
        time.sleep(.1)


def check_journal_before_control(journal):
    """A recovery journal must not silently become a second live controller."""
    if not journal.exists():
        return
    with closing(sqlite3.connect(journal.as_uri() + '?mode=ro', uri=True)) as db:
        row = db.execute("SELECT value FROM agv_meta WHERE key='lane'").fetchone()
        lane = json.loads(row[0]) if row else {}
        pending = db.execute("SELECT result FROM agv_commands").fetchall()
    if (lane.get('recovery') or lane.get('phase', 'READY') not in ('READY', 'CLOSED')
            or lane.get('pause_id') or any(json.loads(r[0])['state'] in ('ACCEPTED', 'RUNNING') for r in pending)):
        raise StartupBlocked('Existing AGV journal requires operator reconciliation. '
                             'Control was not claimed; no position or movement was sent.')


def load_configuration(path):
    settings = json.loads(path.read_text(encoding='utf-8-sig'))
    profile = json.loads(path.with_name('agv-adapter.json').read_text(encoding='utf-8-sig'))
    agv = settings['devices']['AGV']
    url = local_address(agv['base_url'])
    if profile['listen_host'] != '127.0.0.1' or profile['listen_port'] != url.port:
        raise ValueError('Adapter URL and local listener do not match.')
    events = profile['events_url']
    local_address(events.removesuffix('/api/v1/device-events'))
    if not events.endswith('/api/v1/device-events'):
        raise ValueError('Use the device-events POST endpoint on the local business server.')
    for name in ('command_timeout_seconds', 'device_request_timeout_seconds', 'heartbeat_seconds', 'poll_seconds'):
        positive(profile[name])
    controller, event = agv['controller_token'], settings['device_tokens']['AGV']
    if len(controller) < 32 or len(event) < 32 or controller == event:
        raise ValueError('Distinct controller and event credentials are required.')
    return agv, event, profile


def read_device_key(path):
    source = Path(path).read_text(encoding='utf-8-sig')
    match = re.search(r'^\s*#define\s+AGV_DEVICE_KEY\s+"([A-Za-z0-9_-]{32,96})"', source, re.MULTILINE)
    if not match:
        raise ValueError('Private AGV_DEVICE_KEY definition not found.')
    return match[1]


def main():
    def interrupted(*_):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, interrupted)
    if hasattr(signal, 'SIGBREAK'):
        signal.signal(signal.SIGBREAK, interrupted)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--settings', type=Path, default=settings_path())
    parser.add_argument('--check-only', action='store_true', help='Adapter GET only; does not claim control')
    parser.add_argument('--confirmed-position', type=int, choices=range(1, 8),
                        help='Operator-confirmed physical point; registers position without movement')
    parser.add_argument('--owner-pid', type=int,
                        help='Set by the business server: close this adapter when that server stops')
    args = parser.parse_args()
    if args.check_only and args.confirmed_position is not None:
        parser.error('A read-only check cannot register a position.')
    adapter = server = watch = serving = journal = None
    try:
        if args.owner_pid is not None and not args.check_only:
            try:
                watch = OwnerWatch(args.owner_pid)
            except (ProcessLookupError, ValueError):
                raise StartupBlocked('The owner server is not running. Control was not claimed.') from None
        agv, event, profile = load_configuration(args.settings.resolve())
        if args.check_only:
            request = Request(agv['base_url'] + '/device/v1/status',
                              headers={'Authorization': 'Bearer ' + agv['controller_token']})
            with urlopen(request, timeout=positive(agv['request_timeout_seconds'])) as response:
                status = json.load(response)
            if status['device_id'] != 'AGV':
                raise ValueError('Unexpected adapter identity.')
            print(json.dumps({k: status[k] for k in ('device_id', 'online', 'state', 'mode')}, ensure_ascii=False))
            return
        sys.path.insert(0, str(Path(__file__).resolve().parents[3] / 'AGV'))
        from agv_client import AGVClient
        from device_adapter import Adapter, serve
        key = read_device_key(profile['device_key_file'])
        if key in (agv['controller_token'], event):
            raise ValueError('ESP32 key must be distinct from controller and event credentials.')
        journal = Path(profile['journal_path']).resolve()
        journal.parent.mkdir(parents=True, exist_ok=True)
        check_journal_before_control(journal)
        client = AGVClient(profile['device_url'], key, heartbeat_seconds=profile['heartbeat_seconds'],
                           request_timeout=profile['device_request_timeout_seconds'])
        reference = AdapterReference()
        server = serve(reference, agv['controller_token'], (profile['listen_host'], profile['listen_port']))
        adapter = Adapter(client, str(journal), profile['command_timeout_seconds'])
        reference.target = adapter
        if args.confirmed_position is not None:
            raw = client.status()
            if raw['state'] in ('moving', 'reverse_testing', 'paused') or raw['fork_moving'] or raw['control_connected']:
                raise ValueError('Position registration requires an idle, unclaimed device.')
            raw = register_position(client, args.confirmed_position)
            print(f'Operator-confirmed position registered: {args.confirmed_position}', flush=True)
            if args.confirmed_position == STANDBY_POSITION and raw['servo_angle'] == STANDBY_FORK_DEG:
                write_standby_record(journal, raw['boot_id'], 'operator')
        else:
            try:
                raw = client.status()  # GET only; an offline AGV must not stop the adapter from starting.
            except Exception:
                raw = {}
                print('AGV status unavailable at start; standby was not re-registered.', flush=True)
            if isinstance(raw, dict) and raw.get('state') == 'stopped':
                reasons = standby_blockers(journal, raw)
                if reasons:
                    print('AGV standby not re-registered automatically: ' + '; '.join(reasons)
                          + '. AGV stays FAULT until an operator confirms the standby.', flush=True)
                else:
                    register_position(client, STANDBY_POSITION, expected_boot=raw['boot_id'])
                    print('AGV standby re-registered at point 2 (same boot as the operator-confirmed '
                          'standby, journal clean). No movement issued.', flush=True)
        adapter.start(profile['events_url'], event, profile['poll_seconds'])
        print('AGV adapter listening on the configured loopback port; no movement issued.', flush=True)
        if watch is None:
            server.serve_forever()
        else:
            write_owner_record(journal, watch.pid)
            serving = threading.Thread(target=server.serve_forever, name='agv-adapter-http', daemon=True)
            serving.start()
            missing = 0
            while serving.is_alive():
                time.sleep(OWNER_CHECK_SECONDS)
                missing = 0 if watch.alive() else missing + 1
                if missing >= OWNER_MISSING_CHECKS:
                    print('Owner server stopped; closing the AGV adapter normally. No movement issued.', flush=True)
                    break
    except KeyboardInterrupt:
        pass
    except StartupBlocked as error:
        parser.exit(1, str(error) + '\n')
    except Exception as error:
        # HTTP/OS errors can contain URLs or authentication material. Keep the
        # console safe; report the exception type rather than its raw contents.
        print(f'AGV adapter failed ({type(error).__name__}); check configuration and device state.', file=sys.stderr)
        raise SystemExit(1) from None
    finally:
        # Stop accepting, release the device and journal, then free the port last:
        # a restarted server treats the closed port as "previous adapter is done".
        if serving is not None and serving.is_alive():
            server.shutdown()
        try:
            if adapter is not None:
                adapter.close()
        finally:
            if server is not None:
                server.server_close()
            if watch is not None:
                if journal is not None:
                    clear_owner_record(journal)
                watch.close()


if __name__ == '__main__':
    main()
