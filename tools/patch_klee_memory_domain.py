"""Install the non-pruning memory-domain intrinsic into the checkpoint KLEE source.

Usage: python3 tools/patch_klee_memory_domain.py /path/to/klee-src evidence-dir
The patch and original touched files are retained for review/reversal.
"""
import difflib
from pathlib import Path
import sys


HANDLER = '''
void SpecialFunctionHandler::handleOdaMemoryDomain(ExecutionState &state,
    KInstruction *target, std::vector<ref<Expr>> &arguments) {
  assert(arguments.size() == 3 && "invalid oda memory-domain ABI");
  const auto width = arguments[0]->getWidth();
  ref<Expr> result = ConstantExpr::create(0, width);
  ObjectPair op;
  bool found = false;
  // Resolve a possible object without constraining/concretizing the pointer.
  // The returned predicate only accepts addresses in that object; other
  // resolutions safely use the original function. No state is discarded.
  if (auto *address = dyn_cast<ConstantExpr>(arguments[0])) {
    found = state.addressSpace.resolveOne(address, op);
  } else {
    bool success = false;
    if (!state.addressSpace.resolveOne(state, executor.solver.get(),
                                      arguments[0], op, success))
      success = false;
    found = success;
  }
  if (found) {
    const MemoryObject *mo = op.first;
    ref<Expr> offset = mo->getOffsetExpr(arguments[0]);
    ref<Expr> size = mo->getSizeExpr();
    ref<Expr> bytes = ZExtExpr::create(arguments[1], width);
    ref<Expr> valid = AndExpr::create(UleExpr::create(offset, size),
        UleExpr::create(bytes, SubExpr::create(size, offset)));
    if (op.second->readOnly)
      valid = AndExpr::create(valid, EqExpr::create(arguments[2],
          ConstantExpr::create(0, arguments[2]->getWidth())));
    result = SelectExpr::create(valid, mo->getBaseExpr(), result);
  }
  executor.bindLocal(target, state, result);
}

'''


def main():
    source, evidence = map(Path, sys.argv[1:])
    evidence.mkdir(parents=True, exist_ok=True)
    changes = [
        ('lib/Core/SpecialFunctionHandler.cpp',
         '  add("klee_get_obj_size", handleGetObjSize, true),',
         '  add("klee_get_obj_size", handleGetObjSize, true),\n'
         '  add("klee_oda_memory_domain", handleOdaMemoryDomain, true),'),
        ('lib/Core/SpecialFunctionHandler.h',
         'HANDLER(handleGetObjSize);',
         'HANDLER(handleGetObjSize);\n    HANDLER(handleOdaMemoryDomain);'),
        ('lib/Core/Executor.cpp',
         'other.getName() == "klee_get_obj_size")) {',
         'other.getName() == "klee_get_obj_size" ||\n'
         '         other.getName() == "klee_oda_memory_domain")) {'),
        ('lib/Core/Executor.cpp', '#include "SpecialFunctionHandler.h"',
         '#include "SpecialFunctionHandler.h"\n#include "llvm/IR/DebugInfo.h"'),
        ('lib/Core/Executor.cpp',
         'std::unique_ptr<Module> candidate = std::move(*parsed);\n'
         '  IntrinsicCleanerPass cleaner(candidate->getDataLayout());\n'
         '  cleaner.runOnModule(*candidate);\n  CheckpointTypeMap typeMap;',
         'std::unique_ptr<Module> candidate = std::move(*parsed);\n'
         '  // Debug-only label intrinsics are not runtime dependencies.\n'
         '  StripDebugInfo(*candidate);\n'
         '  IntrinsicCleanerPass cleaner(candidate->getDataLayout());\n'
         '  cleaner.runOnModule(*candidate);\n  CheckpointTypeMap typeMap;')]
    patches = []
    for name, before, after in changes:
        path = source/name
        old = path.read_text()
        if after in old:
            continue
        if old.count(before) != 1:
            raise RuntimeError('Unexpected source layout: '+name)
        new = old.replace(before, after)
        if name.endswith('SpecialFunctionHandler.cpp'):
            marker = 'void SpecialFunctionHandler::handleGetObjSize('
            assert new.count(marker) == 1
            new = new.replace(marker, HANDLER+marker)
        backup=evidence/(path.name+'.before')
        if not backup.exists():backup.write_text(old)
        patches.extend(difflib.unified_diff(old.splitlines(True), new.splitlines(True),
                                          fromfile='a/'+name, tofile='b/'+name))
        path.write_text(new)
    if patches:
        with (evidence/'klee-memory-domain.patch').open('a') as output:
            output.write(''.join(patches))


if __name__ == '__main__':
    main()
