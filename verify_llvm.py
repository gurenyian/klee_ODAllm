#!/usr/bin/env python3
"""Check LLVM branch counts on concrete programs before measuring the projects."""
import json
import os
import tempfile
from pathlib import Path

from baseline import command
from coverage_counts import count_coverage


def main():
    with tempfile.TemporaryDirectory() as temp:
        work = Path(temp)
        source, binary = work / 'probe.c', work / 'probe'
        source.write_text('int main(int argc, char **argv) {\n'
                          '    int value = 0;\n'
                          '    if (argc > 1)\n'
                          '        value += 1;\n'
                          '    if (0)\n'
                          '        value += 2;\n'
                          '    return value < 0;\n'
                          '}\n')
        command(['clang-13', '-O0', '-fprofile-instr-generate', '-fcoverage-mapping',
                 source, '-o', binary], work / 'build')
        profiles = []
        for index, extra in enumerate(([], ['argument'])):
            profile = work / f'{index}.profraw'
            command([binary, *extra], work / f'run-{index}',
                    env=dict(os.environ, LLVM_PROFILE_FILE=str(profile)))
            profiles.append(profile)
            merged = work / 'probe.profdata'
            command(['llvm-profdata-13', 'merge', *profiles, '-o', merged], work / 'merge')
            base = [binary, f'-instr-profile={merged}']
            command(['llvm-cov-13', 'export', *base], work / 'export')
            command(['llvm-cov-13', 'show', '--show-branches=count', *base, source], work / 'listing')
            record = json.loads((work / 'export.stdout').read_text())['data'][0]['files'][0]
            listing = (work / 'listing.stdout').read_text()
            expected = (index + 1, 2)
            for changed, desired in (({3}, expected), ({4}, (0, 0)), ({5}, (0, 0))):
                actual = count_coverage(listing, record['branches'], changed)['changed_branches']
                assert actual == desired, (changed, actual, desired, record['branches'])
            print(f'Runs merged: {index + 1}; changed branch outcomes: {expected[0]}/{expected[1]}')


if __name__ == '__main__':
    main()
