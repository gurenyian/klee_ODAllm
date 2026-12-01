"""Build an isolated KLEE with observational guard/state lineage logging only."""
import argparse
import difflib
import json
from pathlib import Path
import shutil
import subprocess


def main(source, destination):
    source, destination = Path(source), Path(destination)
    destination.mkdir(parents=True, exist_ok=True)
    copy = destination/'source'
    if copy.exists():
        raise ValueError('Use a fresh trace-engine directory')
    shutil.copytree(source, copy, ignore=shutil.ignore_patterns('.git'))
    edits = []
    for file in ('lib/Core/SpecialFunctionHandler.cpp', 'lib/Core/ExecutionState.cpp'):
        p = copy/file; before = p.read_text(); after = before
        if file.endswith('SpecialFunctionHandler.cpp'):
            after = after.replace('namespace {\n', '''namespace klee {
cl::opt<bool> OdaTraceEvents("oda-trace-events", cl::init(false),
    cl::desc("Emit observational ODA event state IDs and fork lineage"));
}
namespace {
''', 1)
            old = '  llvm::errs() << msg_str << ":" << arguments[1] << "\\n";'
            new = '''  if (OdaTraceEvents && msg_str.compare(0, 10, "ODA_TRACE ") == 0) {
    llvm::errs() << "ODA_TRACE_STATE " << state.getID() << " "
                 << msg_str.substr(10) << ":" << arguments[1] << "\\n";
    if (msg_str.compare(0, 16, "ODA_TRACE guard ") == 0 &&
        isa<ConstantExpr>(arguments[1]) &&
        cast<ConstantExpr>(arguments[1])->isZero()) {
      llvm::errs() << "ODA_TRACE_BLOCK_STACK " << state.getID() << "\\n";
      state.dumpStack(llvm::errs());
      llvm::errs() << "ODA_TRACE_BLOCK_STACK_END\\n";
    }
  }
  llvm::errs() << msg_str << ":" << arguments[1] << "\\n";'''
            if old not in after: raise ValueError('Unexpected KLEE print handler')
            after = after.replace(old, new, 1)
        else:
            after = after.replace('namespace klee {\n', 'namespace klee {\n  extern cl::opt<bool> OdaTraceEvents;\n', 1)
            old = '  falseState->setID();'
            new = old + '''
  if (OdaTraceEvents)
    llvm::errs() << "ODA_TRACE_FORK " << getID() << " "
                 << falseState->getID() << "\\n";'''
            if old not in after: raise ValueError('Unexpected KLEE fork implementation')
            after = after.replace(old, new, 1)
        p.write_text(after)
        edits.extend(difflib.unified_diff(before.splitlines(True), after.splitlines(True), fromfile='a/'+file, tofile='b/'+file))
    (destination/'guard-trace.patch').write_text(''.join(edits))
    configure = ['cmake', '-S', str(copy), '-B', str(destination/'build'),
        '-DCMAKE_BUILD_TYPE=Release', '-DLLVM_CONFIG_BINARY=/usr/bin/llvm-config-13',
        '-DENABLE_SOLVER_Z3=ON', '-DENABLE_SOLVER_STP=OFF', '-DENABLE_SOLVER_METASMT=OFF',
        '-DENABLE_TCMALLOC=OFF', '-DENABLE_JEMALLOC=OFF', '-DENABLE_KLEE_UCLIBC=OFF',
        '-DENABLE_POSIX_RUNTIME=OFF', '-DENABLE_UNIT_TESTS=OFF', '-DENABLE_SYSTEM_TESTS=OFF',
        '-DENABLE_DOCS=OFF']
    (destination/'commands.json').write_text(json.dumps(configure, indent=2))
    with (destination/'build.log').open('w') as log:
        subprocess.run(configure, stdout=log, stderr=subprocess.STDOUT, check=True)
        subprocess.run(['cmake', '--build', str(destination/'build'), '--target', 'klee', '-j', '4'],
                       stdout=log, stderr=subprocess.STDOUT, check=True)
    print(destination/'build/bin/klee', flush=True)


if __name__ == '__main__':
    parser=argparse.ArgumentParser();parser.add_argument('source');parser.add_argument('destination')
    args=parser.parse_args();main(args.source,args.destination)
