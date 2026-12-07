#!/usr/bin/env python3
"""Host-side acceptance of one fixed QGIS image; synthetic software smoke only."""
import argparse
import json
import os
from pathlib import Path
import subprocess
import tempfile
import time

HERE = Path(__file__).resolve().parent
IMAGE = 'ale-examinee:exp1201-qgis-v1'


def desktop_inside():
    """Direct Xvfb bootstrap avoids xvfb-run's non-root signal-handshake hang."""
    Path('/tmp/qgis-home').mkdir(exist_ok=True)
    env = dict(os.environ, DISPLAY=':99', QT_QPA_PLATFORM='xcb', HOME='/tmp/qgis-home')
    with Path('/results/xvfb.log').open('w') as log:
        server = subprocess.Popen(['Xvfb', ':99', '-screen', '0', '1024x768x24',
                                   '-nolisten', 'tcp', '-ac'], stdout=log, stderr=log, env=env)
        try:
            deadline = time.monotonic() + 15
            while not Path('/tmp/.X11-unix/X99').exists():
                if server.poll() is not None or time.monotonic() >= deadline:
                    raise RuntimeError('Xvfb startup failed')
                time.sleep(0.1)
            result = subprocess.run(['timeout', '120s', 'qgis', '--nologo', '--noversioncheck',
                                     '--profiles-path', '/tmp/qgis-profiles', '--profile', 'runtime-smoke',
                                     '--code', '/runtime-smoke/qgis_desktop_smoke.py'], env=env)
            print('Actual QGIS exit code: ' + str(result.returncode), flush=True)
            return result.returncode
        finally:
            if server.poll() is None:
                server.terminate()  # Display infrastructure only, after QGIS has returned.
                server.wait(timeout=10)  # Failure remains failure; never force-kill or mask it.


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--out', type=Path, help='New persistent host directory (must not exist)')
    parser.add_argument('--desktop-inside', action='store_true', help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.desktop_inside:
        return desktop_inside()
    if os.getuid() == 0:
        raise RuntimeError('Run as a non-root host user so the desktop uses the sandbox UID')
    record = json.loads((HERE / 'verified-images.json').read_text())
    image = json.loads(subprocess.check_output(
        ['docker', 'image', 'inspect', IMAGE], text=True))[0]
    if image['Id'] != record['imageId'] or image['Os'] != 'linux' or image['Architecture'] != 'arm64':
        raise RuntimeError('Fixed image identity/platform changed; use a new tag and revalidate')
    if args.out:
        out = args.out.expanduser().resolve()
        out.mkdir(parents=True, exist_ok=False)
    else:
        out = Path(tempfile.mkdtemp(prefix='qgis-runtime-smoke-')).resolve()
    print('Persistent toy evidence directory: ' + str(out), flush=True)
    common = ['docker', 'run', '--rm', '--pull', 'never', '--platform', 'linux/arm64',
              '--network', 'none', '--read-only', '--cap-drop', 'ALL',
              '--security-opt', 'no-new-privileges', '--user', f'{os.getuid()}:{os.getgid()}',
              '--memory', '1g', '--memory-swap', '1g', '--cpus', '2', '--pids-limit', '256',
              '--tmpfs', '/tmp:rw,nosuid,size=512m', '--workdir', '/results',
              '--mount', f'type=bind,src={out},dst=/results',
              '--mount', f'type=bind,src={HERE},dst=/runtime-smoke,readonly',
              '--env', 'HOME=/tmp/qgis-home', '--env', 'LANG=C.UTF-8',
              '--env', 'ALE_QGIS_SMOKE_OUT=/results', '--entrypoint', '/bin/sh', IMAGE, '-c']
    launches = [
        ('cli', 'mkdir -p "$HOME"; exec timeout 150s python3 -I '
         '/runtime-smoke/verify_qgis_dependencies.py --out /results/dependencies.json'),
        ('desktop', 'exec python3 -I /runtime-smoke/smoke.py --desktop-inside'),
    ]
    exits = {}
    for name, launch in launches:
        with (out / (name + '-stdout.log')).open('w') as stdout, \
                (out / (name + '-stderr.log')).open('w') as stderr:
            result = subprocess.run(common + [launch], stdout=stdout, stderr=stderr)
        exits[name] = result.returncode
        (out / 'exit-codes.json').write_text(json.dumps(exits, indent=2) + '\n')
        if result.returncode != 0:
            raise RuntimeError(f'{name} exited {result.returncode}; never PASS, see {out}')
    dependencies = json.loads((out / 'dependencies.json').read_text())
    desktop = json.loads((out / 'result.json').read_text())
    save = json.loads((out / 'save-confirm.json').read_text())
    if dependencies.get('status') != 'PASS' or not dependencies.get('qgisProcessSpatialJoinAndSave'):
        raise RuntimeError('CLI/GeoPackage/processing acceptance failed')
    if desktop.get('status') != 'PASS' or not desktop.get('actualDesktopWindowVisible'):
        raise RuntimeError('Real desktop acceptance failed')
    if save.get('clickedSave') is not True:
        raise RuntimeError('Normal Save confirmation was not exercised')
    for name in ('desktop_join.gpkg', 'desktop_zones.gpkg', 'smoke.qgz', 'desktop.png'):
        if not (out / name).is_file() or not (out / name).stat().st_size:
            raise RuntimeError('Missing persistent desktop artifact: ' + name)
    acceptance = {'status': 'PASS', 'image': IMAGE, 'imageId': image['Id'],
                  'platform': 'linux/arm64', 'exitCodes': exits,
                  'normalSaveConfirmation': True, 'persistentDesktopArtifacts': True,
                  'syntheticDataOnly': True}
    (out / 'acceptance.json').write_text(json.dumps(acceptance, indent=2) + '\n')
    print(json.dumps(acceptance, indent=2))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
