import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

from examples.online_summary.dynamic import discover
from examples.online_summary.predicate_relations import compiler_layout, extract_relations


@unittest.skipUnless(shutil.which('clang-13'), 'Clang 13 required')
class FieldBindingTests(unittest.TestCase):
    def candidates(self, source):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root/'unit.c').write_text(source)
            changed = [i+1 for i, line in enumerate(source.splitlines()) if 'changed' in line]
            return discover(root, ['unit.c'], 'unit.c::target', {'unit.c': changed},
                            typed=True, compiled_c=True, direct_link=True)[1]

    def test_unchanged_target_branch_is_still_a_goal(self):
        cs = self.candidates('''int dep(int x) { return x; }
int target(int x) {
 if (dep(x) < 0) return 2;
 return 0; /* changed */
}
''')
        self.assertTrue(any(g['condition'] == 'dep(x) < 0' for g in cs[0]['target_goals']))
        self.assertEqual(cs[0]['target_goal_scope'], 'whole_target_function')

    def test_transitive_field_write_and_alias_are_supplied(self):
        cs = self.candidates('''typedef struct { unsigned flags; } Item;
typedef struct { Item **items; unsigned size; } Bag;
void update(Bag *b, unsigned i, unsigned options) {
 Item *p = i < b->size ? b->items[i] : (void*)0;
 if (!p) return;
 if (options & 4) p->flags |= 8;
}
void wrapper(Bag *b, unsigned i, unsigned o) { update(b, i, o); }
int target(Bag *box, unsigned index, unsigned opts) {
 Item *q = box->items[index];
 wrapper(box, index, opts);
 if (q->flags & 8) return 1;
 return 0; /* changed */
}
''')
        c = next(c for c in cs if c['name'] == 'update')
        r = c['memory_relations'][0]
        self.assertEqual(r['object_path'], 'box.items[index].flags')
        self.assertEqual(r['formal'], 'b')
        self.assertEqual(r['chain'], ['unit.c::target', 'unit.c::wrapper', 'unit.c::update'])
        self.assertTrue(any(g.get('memory_relation') for g in c['target_goals']))
        wrapper=next(c for c in cs if c['name']=='wrapper')
        self.assertEqual(wrapper['memory_relations'][0]['formal_path'],'b.items[i].flags')

    def test_switch_field_effect_has_case_and_default_goals(self):
        cs=self.candidates("""typedef struct { int kind; } Item;
void update(Item *p, int x) { p->kind=x; }
int target(Item *a, int x) {
 update(a,x);
 switch(a->kind) { case 2: switch(x) { case 9: return 6; } return 4; case 3: return 5; default: return 0; }
 return 8; /* changed */
}
""")
        r=cs[0]['memory_relations'][0]
        self.assertEqual(r['outcomes'],['case:2','case:3','default'])

    def test_distinct_objects_and_overwritten_alias_are_not_bound(self):
        for replacement in ('', 'q = other;'):
            cs = self.candidates('''typedef struct { unsigned flags; } Item;
void update(Item *p) { p->flags = 8; }
int target(Item *a, Item *other) {
 Item *q = other;
 update(a);
 ''' + replacement + '''
 if (q->flags & 8) return 1;
 return 0; /* changed */
}
''')
            self.assertEqual(cs[0]['memory_relations'], [])

    def test_null_initialization_does_not_kill_later_output_analysis(self):
        source = '''int dep(int x);
int target(int x) {
 _Bool flag = x;
 void *p = (void*)0;
 if (p != (void*)0) return 0;
 if (dep(x) < 0) return 7;
 return 0;
}
'''
        with tempfile.TemporaryDirectory() as directory:
            p = Path(directory)/'unit.c';p.write_text(source)
            tree = json.loads(subprocess.check_output(['clang-13', '-Xclang', '-ast-dump=json', '-fsyntax-only', str(p)]))
            node = next(n for n in tree['inner'] if n.get('name') == 'target')
        result = extract_relations(node, source.encode(), dict(name='dep', key='unit.c::dep', parameters=['x']), compiler_layout('clang-13', []))
        self.assertEqual(result['unsupported'], [])
        self.assertTrue(result['goals'])


if __name__ == '__main__':
    unittest.main()
