#!/usr/bin/env python3
"""Verify that a time-limited KLEE run still supplies usable coverage data."""
import argparse
import shutil
import tempfile
from pathlib import Path

from baseline import KLEE, KLEE_ROOT, command, execute_once, save_json


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    directory = args.output.resolve()
    directory.mkdir(parents=True)
    work_root = '/var/snap/klee/common' if KLEE == '/snap/bin/klee' else None
    with tempfile.TemporaryDirectory(prefix='baseline-budget-', dir=work_root) as temp:
        work = Path(temp)
        source, bitcode, native = (work / name for name in ('compress.c', 'program.bc', 'replay'))
        source.write_text('#include <klee/klee.h>\n'
                          'int main(void) {\n'
                          '    unsigned char choice;\n'
                          '    klee_make_symbolic(&choice, sizeof(choice), "choice");\n'
                          '    if (choice != 0) {\n'
                          '        volatile unsigned sum = 0;\n'
                          '        for (unsigned i = 0; i < 1000000; ++i) sum += i;\n'
                          '    }\n'
                          '    return 0;\n'
                          '}\n')
        shutil.copyfile(source, directory / 'probe.c')
        common = ['clang-13', '-O0', '-g', f'-I{KLEE_ROOT / "include"}', source]
        command([*common, '-emit-llvm', '-c', '-o', bitcode], directory / 'bitcode')
        library = KLEE_ROOT / 'lib'
        command([*common, '-fprofile-instr-generate', '-fcoverage-mapping',
                 f'-L{library}', f'-Wl,-rpath,{library}', '-lkleeRuntest',
                 '-o', native], directory / 'native')
        case = {'project': 'zlib', 'changes': {'compress.c': [5]}}
        row = execute_once(case, work, bitcode, native, directory / 'run', seconds=1)
        save_json(directory / 'result.json', row)
        assert row['status'] == 'budget_exhausted' and row['replayed'] > 0, row
        assert row['changed_branches_total'] == 2, row
        print(f'Budget exhausted; {row["replayed"]} inputs replayed', flush=True)


if __name__ == '__main__':
    main()
