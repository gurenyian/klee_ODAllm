"""State association and honest scope of automatically collected entry contracts."""
import json
import os
from pathlib import Path
import tempfile
import unittest

from examples.online_summary.entry_contract import collect, parse_capture, prompt_context

KLEE = os.environ.get('ODA_CHECKPOINT_KLEE_BIN')
RUNTIME = os.environ.get('ODA_KLEE_ROOT')


class ContractParsingTest(unittest.TestCase):
    def test_state_binding_and_whole_record_prompt_limit(self):
        with tempfile.TemporaryDirectory() as temporary:
            path=Path(temporary)/'entry.txt'
            candidate=dict(id=3,key='file.c::dep',parameter_declarations=[dict(name='n',c_type='unsigned')])
            path.write_text('capture_hook: oda_online_generic_context_entry_3\n'
                'export_sequence: 1\nstate_id: 9\ncall_site: file.c:12\n'
                'argument[0].expr: (ReadLSB w32 0 input)\nargument[0].width: 32\n'
                'argument[0].solver_unique: 16\nbinding_complete: true\n'
                'nested_pointer_capture_complete: true\nconstraints (KQuery):\n'
                'array input[4] : w32 -> w8 = symbolic\n(query [] false)\n')
            record=parse_capture(path,candidate)
            self.assertEqual(record['bindings'][0]['captured']['solver_unique'],'16')
            self.assertEqual(record['state_id'],9)
            self.assertTrue(record['constraints']['complete'])
            bounded=prompt_context(dict(records=[record],all_calls_covered=False),limit=100)
            self.assertFalse(bounded['records'])
            self.assertEqual(bounded['omitted_records'][0]['state_id'],9)
            with self.assertRaisesRegex(ValueError,'different candidate'):
                parse_capture(path,dict(candidate,id=4))


@unittest.skipUnless(KLEE and RUNTIME, 'actual entry-export KLEE runtime required')
class RealEntryContractTest(unittest.TestCase):
    def test_same_state_arguments_memory_alias_and_separate_branch_constraints(self):
        with tempfile.TemporaryDirectory() as temporary:
            root=Path(temporary);source=root/'repo';source.mkdir();build=root/'build';build.mkdir()
            body='{ *out += n; return text[0]; }'
            code='''#include <klee/klee.h>
int dep(int *out, int *alias, const char *text, unsigned n) BODY
int main(void) {
  unsigned char choice, character; char text[3]={'x','Q',0}; int out=9;
  klee_make_symbolic(&choice,1,"choice");
  klee_make_symbolic(&character,1,"character"); klee_assume(character < 4);
  text[0]=(char)character;
  if (choice) return dep(&out,&out,text,4);
  return dep(&out,&out,text,2);
}
'''.replace('BODY',body)
            (source/'unit.c').write_text(code)
            candidate=dict(id=0,key='unit.c::dep',file='unit.c',name='dep',signature='int (int *, int *, const char *, unsigned)',
                original_body=body,body_begin=code.index(body),body_end=code.index(body)+len(body),
                parameter_declarations=[dict(name=n,c_type=t) for n,t in [('out','int *'),('alias','int *'),('text','const char *'),('n','unsigned')]])
            report=collect(source,build,[candidate],['unit.c'],root/'entry',KLEE,'clang-13',Path(RUNTIME),[],None,dict(os.environ),budget=5)
            self.assertEqual(report['status'],'captured',json.dumps(report))
            self.assertFalse(report['errors'])
            records=report['entries'][candidate['key']]
            self.assertEqual(len(records),2)
            self.assertEqual(len({r['state_id'] for r in records}),2)
            self.assertEqual({r['bindings'][3]['captured']['solver_unique'] for r in records},{'2','4'})
            self.assertNotEqual(records[0]['constraints']['text'],records[1]['constraints']['text'])
            for record in records:
                self.assertTrue(record['direct_memory_complete'])
                self.assertEqual(record['aliases'][0]['left'],'out')
                self.assertEqual(record['aliases'][0]['right'],'alias')
                self.assertEqual(record['bindings'][2]['captured']['byte[1]'],'81')
                self.assertEqual(record['bindings'][2]['byte_domains']['0']['values'],[0,1,2,3])
                self.assertTrue(record['bindings'][2]['byte_domains']['0']['complete'])
                self.assertIn('character',record['constraints']['text'])
            self.assertFalse(candidate['entry_contract']['all_calls_covered'])
            self.assertEqual((source/'unit.c').read_text(),code)
            # A 256-value byte must not be advertised as the sampled 32-value set.
            unrestricted=code.replace(' klee_assume(character < 4);','')
            (source/'unit.c').write_text(unrestricted)
            sampled=collect(source,build,[candidate],['unit.c'],root/'sampled-entry',KLEE,
                'clang-13',Path(RUNTIME),[],None,dict(os.environ),budget=5)
            self.assertEqual(sampled['status'],'captured',json.dumps(sampled))
            for record in sampled['entries'][candidate['key']]:
                domain=record['bindings'][2]['byte_domains']['0']
                self.assertFalse(domain['complete'])
                self.assertLessEqual(len(domain['values']),32)
            # Exceed the exporter byte cap: unknown bytes must stay unknown.
            large=code.replace('text[3]', 'text[200]')
            (source/'unit.c').write_text(large)
            partial=collect(source,build,[candidate],['unit.c'],root/'large-entry',KLEE,
                'clang-13',Path(RUNTIME),[],None,dict(os.environ),budget=5)
            self.assertEqual(partial['status'],'captured',json.dumps(partial))
            for record in partial['entries'][candidate['key']]:
                self.assertFalse(record['direct_memory_complete'])
                self.assertNotIn('byte[0]',record['bindings'][2]['captured'])


if __name__=='__main__': unittest.main()
