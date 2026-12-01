"""Check the offline toolchain without calling a model or printing credentials."""

import argparse
import importlib.util
import json
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def inspect_environment(klee=None, klee_root=None, checkpoint=True, require_model=False):
    checks = []

    def record(name, ok, detail):
        checks.append(dict(name=name, ok=bool(ok), detail=detail))

    record('platform', sys.platform.startswith('linux') and platform.machine() == 'x86_64',
           'Supported runtime: x86_64 Linux; Windows uses WSL2, other hosts use a Linux VM.')
    record('python', sys.version_info >= (3, 10), sys.version.split()[0])
    record('python-openai', importlib.util.find_spec('openai') is not None,
           'Install requirements.txt in the active Python environment.')
    for name in ('git', 'clang-13', 'llvm-link-13', 'llvm-nm-13', 'opt-13',
                 'llvm-dis-13', 'llvm-profdata-13', 'llvm-cov-13'):
        binary = shutil.which(name)
        record(name, binary is not None, binary or 'missing; see docs/environment/README.md')
    klee = str(klee or os.environ.get('ODA_KLEE_BIN', 'klee'))
    resolved = shutil.which(klee)
    try:
        probe = subprocess.run([klee, *(['--oda-checkpoint-function=__probe__']
                                     if checkpoint else []), '--version'],
                               capture_output=True, text=True, timeout=15)
        ok = (probe.returncode == 0 and 'KLEE 3.2' in probe.stdout and
              re.search(r'LLVM version 13\.', probe.stdout) is not None)
        record('klee-checkpoint' if checkpoint else 'klee', ok,
               (probe.stdout + probe.stderr).strip()[:1200])
    except (OSError, subprocess.TimeoutExpired) as error:
        record('klee', False, str(error))
    prefix = klee_root or os.environ.get('ODA_KLEE_ROOT')
    if not prefix and resolved:
        prefix = str(Path(resolved).resolve().parent.parent)
    prefix = Path(prefix or '/nonexistent-klee-install')
    record('klee-header', (prefix / 'include/klee/klee.h').is_file(), str(prefix))
    record('native-replay-library', any((prefix / 'lib').glob('libkleeRuntest.*')),
           str(prefix / 'lib'))
    if require_model:
        try:
            from llm_integration.llm_client import load_llm_config_from_env
            load_llm_config_from_env()
        except (ValueError, ImportError):
            record('model-configuration', False,
                   'Set ODA_LLM_API_KEY and ODA_LLM_MODEL; verify numeric settings.')
        else:
            record('model-configuration', True, 'configured; no request sent, credentials hidden')
    return dict(ok=all(row['ok'] for row in checks), checks=checks)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--klee')
    parser.add_argument('--klee-root', type=Path)
    parser.add_argument('--restart-from-entry', action='store_true')
    parser.add_argument('--require-model', action='store_true')
    parser.add_argument('--json', action='store_true')
    args = parser.parse_args()
    result = inspect_environment(args.klee, args.klee_root, not args.restart_from_entry,
                                 args.require_model)
    if args.json:
        print(json.dumps(result, indent=2))
    else:
        for row in result['checks']:
            print(('OK   ' if row['ok'] else 'FAIL ') + row['name'] + ': ' + row['detail'])
    return 0 if result['ok'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
