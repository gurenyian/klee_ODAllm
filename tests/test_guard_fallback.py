"""Domain misses must preserve real behavior and must not count as summary hits."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

from examples.online_summary.direct_link import parse_generated_body, summary_lifecycle
from examples.online_summary.direction_models import summary_execution_counts
from examples.online_summary.guard_diagnostics import diagnose
from examples.online_summary.run import execute_klee

RUNTIME = Path('/snap/klee/current/usr/local')
KLEE = '/home/codexklee/klee-checkpoint-build-make/bin/klee'


def candidate(original='{ return x + 7; }'):
    return dict(id=0, key='unit.c::dep', name='dep', target_goals=[], effect_inventory={},
                original_body=original, source='int dep(int x) '+original)


def response(guard, body):
    return json.dumps(dict(body=body, relation=dict(cases=[dict(
        when=guard, **{'return':'source-defined'}, writes={}, source_evidence=['fixture source'])])))


class FallbackEvidenceTests(unittest.TestCase):
    def test_guard_false_not_executed_even_with_domain_event(self):
        c = candidate()
        body = parse_generated_body(response('x == 3', '{ return 10; }'), c, True)
        c['c_stub_report'] = dict(status='provisional', lifecycle=dict(generated=True))
        c['ktest_validation'] = dict(checked_summary_keys=[])
        log = 'ODA_MODELED_DOMAIN unit.c::dep:0\nODA_SUMMARY_FALLBACK unit.c::dep:1\n'
        counts = summary_execution_counts(log, c)
        self.assertEqual((counts['modeled'], counts['fallback'], counts['domain_evaluations']), (0,1,1))
        life = summary_lifecycle([c], log, {c['key']:body})[c['key']]
        self.assertTrue(life['loaded'])
        self.assertFalse(life['summary_body_executed'])
        self.assertFalse(life['effective_summary_used'])

    def test_actual_hit_and_legacy_positive_marker_remain_distinct(self):
        c = candidate()
        parse_generated_body(response('x == 3', '{ return 10; }'), c, True)
        log = 'ODA_MODELED_DOMAIN unit.c::dep:(Eq 3 x)\nODA_SUMMARY_EXECUTED unit.c::dep:1\n'
        self.assertEqual(summary_execution_counts(log,c)['modeled'],1)
        self.assertEqual(summary_execution_counts('ODA_MODELED_DOMAIN unit.c::dep:1\n',candidate())['modeled'],1)
        self.assertEqual(summary_execution_counts('ODA_MODELED_DOMAIN unit.c::dep:0\n',candidate())['modeled'],0)

    def test_false_domain_is_not_reported_as_blocking_with_fallback(self):
        c = candidate()
        parse_generated_body(response('x == 3', '{ return 10; }'), c, True)
        log = ('ODA_TRACE_STATE 1 enter unit.c::dep:1\n'
               'ODA_TRACE_STATE 1 guard unit.c::dep:0\n'
               'ODA_TRACE_STATE 1 fallback unit.c::dep:1\n'
               'ODA_SUMMARY_FALLBACK unit.c::dep:1\n'
               'ODA_TRACE_STATE 1 exit unit.c::dep:1\n')
        for candidates in ([c], []):
            with self.subTest(metadata=bool(candidates)):
                result = diagnose(log,candidates)
                self.assertEqual(result['blocked_calls'],[])
                self.assertEqual(result['repair_keys'],[])
                self.assertEqual(len(result['domain_misses']),1)
                self.assertTrue(result['domain_misses'][0]['fallback_executed'])

    def test_ordered_guards_are_not_reevaluated_for_dispatch(self):
        c = candidate()
        cases = [dict(when=g, body='{ return x + 7; }', **{'return':'x + 7'},
                      writes={}, source_evidence=['fixture']) for g in ('x == 0','x == 1','x == 2')]
        body = parse_generated_body(json.dumps(dict(relation=dict(cases=cases))),c,True)
        for guard in ('x == 0','x == 1','x == 2'):
            self.assertEqual(body.count(guard),1)
        self.assertNotIn('klee_assume',body)
        self.assertIn(c['original_body'],body)


@unittest.skipUnless(shutil.which('clang-13') and Path(KLEE).is_file(), 'KLEE and Clang13 required')
class FallbackKleeTests(unittest.TestCase):
    def test_variadic_fallback_preserves_arguments_and_returns(self):
        original = '{ va_list ap; va_start(ap, kind); int value=va_arg(ap,int); va_end(ap); return value+kind; }'
        c = candidate(original)
        c['source'] = 'int dep(int kind, ...) '+original
        body = parse_generated_body(response('kind == 0',
            '{ va_list ap; va_start(ap, kind); int value=va_arg(ap,int); va_end(ap); return value; }'),c,True)
        program = ('#include <klee/klee.h>\n#include <stdarg.h>\n'
            'int original(int kind, ...) '+original+'\nint dep(int kind, ...) '+body+
            '\nint main(void) { unsigned char kind; klee_make_symbolic(&kind,1,"kind"); '
            'klee_assume(kind<3); int got=dep(kind,17); '
            'klee_assert(got==original(kind,17)); return got; }')
        with tempfile.TemporaryDirectory() as temp:
            root=Path(temp)
            (root/'unit.c').write_text(program)
            subprocess.run(['clang-13','-O0','-g','-emit-llvm','-c',
                '-I'+str(RUNTIME/'include'),str(root/'unit.c'),'-o',str(root/'policy.bc')],
                check=True,capture_output=True)
            execution=execute_klee(root,root,'run',10,KLEE,
                dict(os.environ,KLEE_RUNTIME_LIBRARY_PATH=str(RUNTIME/'lib/klee/runtime')),
                bitcode_group='policy',extra_args=['--max-tests=0'])
            log=(root/'klee/run.stderr').read_text()
            self.assertEqual(execution['exit_code'],0,log)
            self.assertEqual(execution['errors'],[],log)
            self.assertFalse(execution['budget_exhausted'],log)
            counts=summary_execution_counts(log,c)
            self.assertGreater(counts['modeled'],0,log)
            self.assertGreater(counts['fallback'],0,log)
            self.assertGreaterEqual(execution['tests'],2,log)


if __name__ == '__main__':
    unittest.main()
