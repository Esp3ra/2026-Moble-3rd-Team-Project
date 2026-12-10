"""Build a standalone ARM source archive without secrets, profiles or journals."""
import argparse
from pathlib import Path
import zipfile

SERVER = Path(__file__).resolve().parents[1]
REPO = SERVER.parents[1]


def build(target):
    common = ['auth.py', 'orders.py'] + ['factory_v1/'+name for name in (
        '__init__.py', 'common.py', 'contracts.py', 'devices.py', 'api.py', 'account_policy.py', 'pose_math.py', 'assembly_parts.py')]
    device = ['devices/mycobot_pi/'+name for name in (
        '__init__.py', '__main__.py', 'adapter.py', 'assembly.py', 'driver.py', 'geometry.py', 'simple_move.py',
        'teach_model.py', 'teach_worker.py', 'teach_app.py', 'taught_profile.py', 'taught_driver.py', 'taught_catalog.py',
        'taught_rework_catalog.py', 'query_transport.py',
        'requirements.txt', 'config.example.json', 'profile.example.json', 'README.md')]
    target = Path(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(target, 'w', zipfile.ZIP_DEFLATED) as archive:
        archive.writestr('devices/', b'')
        for name in ('ARM_TEACH_INTEGRATION.md', 'TEAM.md', 'HARDWARE_WORKFLOW.md'):
            archive.write(REPO/'docs'/name, 'docs/'+name)
        for filename in common: archive.write(SERVER/filename, filename)
        for filename in device: archive.write(REPO/filename, filename)
    return target


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--output', type=Path, required=True)
    print(build(parser.parse_args().output))
