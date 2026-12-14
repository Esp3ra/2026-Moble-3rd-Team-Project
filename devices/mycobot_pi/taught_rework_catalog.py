"""Enumerate missing-part route candidates without motion or new approval."""
import argparse
from copy import deepcopy
import json
from pathlib import Path

from factory_v1 import contracts
from factory_v1.common import Fault, digest, require
from .taught_catalog import ROLE_METADATA
from .taught_profile import TaughtProfile


def compile_rework_catalog(profile_data, roles=None):
    """Map each existing order/slot to one exact part route by metadata.

    Existing registrations retain their evidence only for the identical
    order/slot/sequence. All other entries have null evidence and cannot be
    passed to the production exporter as tested routes. No poses are changed.
    """
    profile = TaughtProfile(profile_data).validate(require_approved=False)
    data = profile.data
    program = data['program']
    explicit = {} if roles is None else roles
    allowed = set(ROLE_METADATA) - {'B'}
    require(isinstance(explicit, dict) and set(explicit) <= allowed,
            'roles에는 H1~H2, L1~L3, R1~R3의 시퀀스 ID만 지정하세요.')
    needed = {code for row in data['orders'] for code in row['spec'].values()}
    require(set(explicit) <= needed, '운영 주문에 없는 부품 역할을 지정했습니다.')
    selected = {}
    for role in sorted(needed):
        candidates = [key for key, route in program['sequences'].items()
                      if (route['part'], route['side']) == ROLE_METADATA[role]]
        if role in explicit:
            key = explicit[role]
            require(type(key) is str and key in candidates,
                    role+': 지정한 시퀀스의 부품 또는 방향이 다릅니다.')
        else:
            require(len(candidates) == 1,
                    role+': 부품 경로가 없거나 중복됩니다. --roles로 ID를 명시하세요.')
            key = candidates[0]
        profile._checked_steps(program, program['sequences'][key], key)
        selected[role] = key
    registered = {(digest(row['spec']), row['slot'], row['sequence_id']): row
                  for row in data.get('rework_routes', [])}
    candidates, retained, report = [], [], []
    for order in data['orders']:
        specification = order['spec']
        for slot, (_, field) in contracts.REWORK_SLOTS.items():
            key = selected[specification[field]]
            prior = registered.get((digest(specification), slot, key))
            row = dict(spec=deepcopy(specification), slot=slot, sequence_id=key,
                       evidence=prior['evidence'] if prior else None)
            candidates.append(row)
            if prior:
                retained.append(deepcopy(row))
            steps = profile._checked_steps(program, program['sequences'][key], key)
            report.append(dict(spec=deepcopy(specification), slot=slot, sequence_id=key,
                               registered=prior is not None, step_count=len(steps),
                               resolved_steps_sha256=digest(steps)))
    return dict(version=1, approved=False, robot_connected=False,
                source_route_id=data['route_id'], source_route_sha256=profile.route_sha256,
                source_approved=data['approved'], source_valid_until=data['approval']['valid_until'],
                roles=selected, candidates=candidates, registered=retained, routes=report)


def write_rework_catalog(catalog, output_dir):
    """Export into a new directory, never overwrite an existing deployment."""
    require(catalog.get('approved') is False and catalog.get('robot_connected') is False,
            '오프라인 후보만 내보낼 수 있습니다.')
    report = {key: value for key, value in catalog.items() if key not in ('candidates', 'registered')}
    report.update(candidate_count=len(catalog['candidates']), registered_count=len(catalog['registered']))
    files = {'candidate-rework-routes.json': catalog['candidates'],
             'registered-rework-routes.json': catalog['registered'],
             'report.json': report}
    payloads = {name: (json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False)+'\n').encode('utf-8')
                for name, value in files.items()}
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=False)
    created = []
    try:
        for name, content in payloads.items():
            path = output_dir/name
            with path.open('xb') as stream:
                created.append(path)
                stream.write(content)
    except Exception:
        for path in created:
            path.unlink()
        try:
            output_dir.rmdir()
        except OSError:
            pass
        raise


def main(argv=None):
    parser = argparse.ArgumentParser(description='List all single-missing part candidates; no robot connection or approval')
    parser.add_argument('--profile', type=Path, required=True)
    parser.add_argument('--roles', type=Path, help='Optional exact H1/H2/L1..L3/R1..R3 sequence ID mapping')
    parser.add_argument('--output-dir', type=Path, required=True, help='Must be a new directory')
    args = parser.parse_args(argv)
    try:
        source = json.loads(args.profile.read_text(encoding='utf-8-sig'))
        roles = json.loads(args.roles.read_text(encoding='utf-8-sig')) if args.roles else None
        result = compile_rework_catalog(source, roles)
        write_rework_catalog(result, args.output_dir)
    except (Fault, ValueError, OSError) as exc:
        parser.error(str(exc))
    print(json.dumps(dict(approved=False, robot_connected=False,
                         candidate_count=len(result['candidates']), registered_count=len(result['registered']),
                         output_dir=str(args.output_dir)), ensure_ascii=False))


if __name__ == '__main__':
    main()
