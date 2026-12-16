"""One entry point for isolated N7 profiles. No implicit model or default task."""
import argparse
import os
from pathlib import Path
import subprocess
import sys

from pipeline import frontier, tasks


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--list', action='store_true')
    p.add_argument('--profile', choices=frontier.ROUTES, default=os.getenv('N7_PROFILE'))
    p.add_argument('--task', default=os.getenv('N7_TASK'))
    p.add_argument('--out', default=os.getenv('N7_OUT'), help='gateway JSON file or Codex campaign directory')
    p.add_argument('--runs', type=int, default=os.getenv('N7_RUNS', '1'))
    p.add_argument('--policy', choices=['fixed', 'reject4'], default='fixed')
    p.add_argument('--resume', action='store_true')
    p.add_argument('--dry-run', action='store_true')
    p.add_argument('--vision-pilot', action='store_true', help='opt in to Codex GPT-6.2 visual pilot only')
    args = p.parse_args()
    if args.list:
        for name, r in frontier.ROUTES.items():
            print(name, r.model, r.cli or 'OneAPI', 'text v3 (signed); vision pilot by opt-in' if name == frontier.LEGACY_CODEX else 'pilot')
        return 0
    if args.profile not in frontier.ROUTES or not args.task or not args.out:
        p.error('specify --profile, --task and --out')
    if args.runs < 1 or (args.policy != 'fixed' and args.runs != 10):
        p.error('positive runs required; reject4 is defined only for --runs 10')
    task_path, out = Path(args.task).resolve(), Path(args.out).resolve()
    if not (task_path / 'task_card.json').is_file() or not (task_path / 'main.py').is_file():
        p.error('task must be an existing task directory')
    if out == task_path or task_path in out.parents or out in task_path.parents:
        p.error('separate the task and output paths')
    if args.resume != out.exists():
        p.error('existing output requires --resume; resume requires existing output')
    task = tasks.load_task(task_path)
    ev = task.card.get('evaluation') or {}
    if not ev.get('scorerVersion'):
        p.error('missing scorerVersion')
    route = frontier.ROUTES[args.profile]
    env = dict(os.environ, N7_PROFILE=args.profile, N7_RUNS=str(args.runs), N7_POLICY=args.policy,
               N7_WRITE_CARD='0', N7_RESUME=str(int(args.resume)))
    if args.vision_pilot and (args.profile != frontier.LEGACY_CODEX or not ev.get('visionRequired')):
        p.error('vision pilot requires codex-gpt62-sol and a vision task')
    if route.cli:
        if ev.get('visionRequired') and not args.vision_pilot:
            p.error('Codex profile is text-only unless --vision-pilot is selected on codex-gpt62-sol')
        cmd = ['n7_codex.py', str(task_path), str(out), '--runs', str(args.runs),
               '--profile', args.profile, '--policy', args.policy]
        if args.vision_pilot:
            cmd.append('--vision-pilot')
        if args.resume:
            cmd.append('--resume')
    else:
        if out.suffix != '.json':
            p.error('gateway output requires .json')
        if not args.resume and out.with_name(out.stem + '_trace').exists():
            p.error('trace directory already exists')
        for key in ('N7_SCORER_VERSION', 'N7_TRACE_DIR', 'N7_NO_TRACE', 'N7_ALLOW_DEFAULTS'):
            env.pop(key, None)
        env.update(N7_MODE='agent', N7_TASK=str(task_path), N7_OUT=str(out), N7_TIER='前沿档',
                   N7_TOOLS='vision' if ev.get('visionRequired') else env.get('N7_TOOLS', 'python'),
                   ALE_LLM_PROVIDER='openai', ALE_LLM_MODEL=route.model, ALE_LLM_TEMPERATURE='1',
                   ALE_LLM_REASONING_EFFORT=route.effort, ALE_LLM_MAX_TOKENS='32000',
                   ALE_RUN_PYTHON_TIMEOUT='600', ALE_LLM_RETRIES='1', N7_FAULT_RETRY='0',
                   N7_MAX_ABANDONED='1', N7_MARKUP_RESAMPLE='3', ALE_LLM_ABORT_MARKUP='60')
        # Only the gateway profiles selected here receive these pilot defaults.
        env.setdefault('ALE_PILOT_REQUIRE_USAGE', '1')
        env.setdefault('ALE_PILOT_STREAM_SECONDS', '900')
        env.setdefault('ALE_PILOT_MAX_FRAMES', '33024')
        env.setdefault('ALE_LLM_TIMEOUT', '120')
        try:
            steps = int(env.get('N7_MAX_STEPS', '0'))
        except ValueError:
            steps = 0
        if env['N7_TOOLS'] not in ('python', 'engine', 'vision') or steps <= 0:
            p.error('set positive N7_MAX_STEPS and select python/engine/vision')
        cmd = ['n7_run.py']
    print(args.profile, route.model, task.task_id, args.runs, args.policy,
          route.cli or env['N7_TOOLS'], 'vision-pilot' if args.vision_pilot else '', '→', out, flush=True)
    if args.dry_run:
        return 0
    cmd[0] = str(Path(__file__).with_name(cmd[0]))
    return subprocess.call([sys.executable, *cmd], env=env)


if __name__ == '__main__':
    sys.exit(main())
