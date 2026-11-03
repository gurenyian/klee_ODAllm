"""Meaningful AST/dataflow/protection regression tests; requires clang-13."""
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from oda_commit import analyze_graph, changed_lines, extract_functions


@unittest.skipUnless(shutil.which('clang-13'), 'clang-13 required')
class GenericAnalysisTests(unittest.TestCase):
    def analyze(self, code, changes=None):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'test.c'
            path.write_text(code)
            tree = json.loads(subprocess.check_output(['clang-13', '-Xclang', '-ast-dump=json', '-fsyntax-only', str(path)]))
            functions = extract_functions(tree, path, 'test.c')
        return analyze_graph(functions, 'test.c::target', changes or {})

    def test_saved_return_propagates_to_condition_and_descendants(self):
        result = self.analyze('''int leaf(int x){return x&1;}
int helper(int x){return leaf(x);}
int target(int x){int a=helper(x); int b=a+1; if(b>1)return 2; return 0;}
''')
        self.assertTrue(all(f['relevant_reasons'] for f in result if f['name'] != 'target'))

    def test_memory_write_relevant_but_unused_pure_return_is_not(self):
        result = self.analyze('''void write(int *p){*p=4;}
int ignored(int x){return x+1;}
int target(int x){int a=ignored(x); write(&x); return x+a;}
''')
        by_name = {f['name']: f for f in result}
        self.assertTrue(by_name['write']['relevant_reasons'])
        self.assertFalse(by_name['ignored']['relevant_reasons'])

    def test_protect_modified_dependency_subtree(self):
        result = self.analyze('''int changed(int x){return x+1;}
int wrapper(int x){return changed(x);}
int target(int x){if(wrapper(x))return 1;return 0;}
''', {'test.c': [1, 3]})
        self.assertTrue(all(f['protected'] for f in result))

    def test_reachable_indirect_call_is_recorded_without_rejecting_target(self):
        functions = self.analyze('int target(int (*fn)(int)){return fn(2);}')
        self.assertEqual(functions[0]['external_calls'], ['<indirect>'])
        self.assertTrue(functions[0]['reachable'])

    def test_shared_header_change_protects_replacements(self):
        functions = self.analyze('int dep(int x){return x;} int target(int x){if(dep(x))return 1;return 0;}')
        protected = analyze_graph(functions, 'test.c::target', {}, ['header:contract.h'])
        self.assertTrue(all(f['protected'] for f in protected))

    def test_diff_tracks_new_lines(self):
        self.assertEqual(changed_lines('@@ -2,1 +2,2 @@\n-old\n+new\n+line\n'), [2, 3])


class GenericGraphTests(unittest.TestCase):
    def test_reachable_indirect_call_does_not_abort_analysis(self):
        functions = [dict(key='test.c::target', file='test.c', name='target', static=False,
                          calls=['helper'], condition_dependencies=['helper'], writes=[],
                          call_sites=[], first_line=1, last_line=1),
                     dict(key='test.c::helper', file='test.c', name='helper', static=False,
                          calls=['<indirect>'], condition_dependencies=[], writes=[],
                          call_sites=[], first_line=2, last_line=2)]
        result = analyze_graph(functions, 'test.c::target', {'test.c': [1]})
        self.assertTrue(result[1]['reachable'])
        self.assertEqual(result[1]['external_calls'], ['<indirect>'])
        self.assertIn('return/control dependency (direct, local taint, or transitive callee)',
                      result[1]['relevant_reasons'])


if __name__ == '__main__':
    unittest.main()
