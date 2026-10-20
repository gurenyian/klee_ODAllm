"""Create an independent two-commit C repository; no external repository needed."""
import argparse
import json
from pathlib import Path
import subprocess


def create(directory, budget=180):
    directory = Path(directory).resolve()
    if directory.exists():
        raise ValueError('Choose a new demo directory')
    directory.mkdir(parents=True)

    def git(*args):
        return subprocess.check_output(['git', '-C', str(directory), *args], text=True).strip()

    git('init', '-q')
    git('config', 'user.name', 'ODA demo')
    git('config', 'user.email', 'oda-demo@example.invalid')
    (directory / 'project.h').write_text('int process(unsigned input);\nint classify(unsigned input);\nvoid save_flag(unsigned *out, unsigned input);\nint ignored(unsigned input);\n')
    (directory / 'dependency.c').write_text('''#include "project.h"
static unsigned count_bits(unsigned input)
{
    unsigned count = 0;
    for (unsigned i = 0; i < 12; ++i) {
        if ((input >> i) & 1u) ++count;
    }
    return count;
}

int classify(unsigned input)
{
    return (int)count_bits(input);
}

void save_flag(unsigned *out, unsigned input)
{
    *out = input & 1u;
}

int ignored(unsigned input)
{
    return (int)(input & 7u);
}
''')
    before = '''#include "project.h"
int process(unsigned input)
{
    int discarded = ignored(input);
    (void)discarded;
    unsigned flag = 0;
    save_flag(&flag, input);
    int score = classify(input);
    if (score == 10) {
        return 10;
    }
    if (flag) return 2;
    return 0;
}
'''
    (directory / 'target.c').write_text(before)
    git('add', '.')
    git('commit', '-qm', 'Initial bounded bit classification')
    (directory / 'target.c').write_text(before.replace('score == 10', 'score == 12').replace('return 10;', 'return 100;'))
    git('add', '.')
    git('commit', '-qm', 'Handle the all-bits-set boundary')
    config = dict(repo=str(directory), commit=git('rev-parse', 'HEAD'), target='process',
        target_file='target.c', sources=['target.c', 'dependency.c'], cflags=['-std=c11', '-I.'],
        harness=str(Path(__file__).with_name('harness.c').resolve()),
        input_contract='One symbolic unsigned input in [0,4095]; observe the int return value of process; no other inputs or persistent state.',
        budget_seconds=budget, max_tests=128, max_candidates=1)
    manifest = directory.parent / (directory.name + '.json')
    manifest.write_text(json.dumps(config, indent=2) + '\n')
    print('Manifest:', manifest)
    return manifest


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--directory', type=Path, required=True)
    parser.add_argument('--budget', type=int, default=180)
    args = parser.parse_args()
    create(args.directory, args.budget)
