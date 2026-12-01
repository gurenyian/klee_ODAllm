"""A small, function-independent relation IR and its deterministic C compiler.

The model describes a bounded domain and expressions, never arbitrary C. All
reads and results are staged before writes. A failed guard executes the exact
original body. This is a bounded synthesis language, not a C equivalence oracle.
"""
import json
import re


class SpecError(ValueError):
    pass


TYPES = {'char', 'signed char', 'unsigned char', 'short', 'unsigned short',
         'int', 'unsigned int', 'long', 'unsigned long', 'long long',
         'unsigned long long', 'int8_t', 'uint8_t', 'int16_t', 'uint16_t',
         'int32_t', 'uint32_t', 'int64_t', 'uint64_t', 'size_t', 'ssize_t',
         'ptrdiff_t', 'intptr_t', 'uintptr_t', '_Bool'}
OPS = {'+', '-', '*', '/', '%', '&', '|', '^', '<<', '>>',
       '==', '!=', '<', '<=', '>', '>='}


def identifier(value):
    if not isinstance(value, str) or not re.fullmatch(r'[A-Za-z_]\w*', value) or value.startswith('oda_rel_'):
        raise SpecError('Invalid or reserved identifier: ' + str(value))
    return value


def type_info(text):
    text = re.sub(r'\s+', ' ', text).strip()
    depth = text.count('*')
    base = re.sub(r'\b(?:const|restrict|volatile)\b|\*', '', text)
    base = re.sub(r'\s+', ' ', base).strip()
    if base not in TYPES or depth > 2 or 'volatile' in text:
        raise SpecError('Unsupported type: ' + text)
    return dict(base=base, depth=depth, const='const' in text.split('*')[0], original=text)


def return_type(candidate):
    value = candidate.get('return_type') or candidate.get('signature', '').split('(', 1)[0].strip()
    if value != 'void':
        type_info(value)
    return value


def parse_spec(response):
    text = response.strip()
    if text.startswith('```'):
        text = text.split('\n', 1)[1].rsplit('```', 1)[0]
    spec = json.loads(text)
    if not isinstance(spec, dict) or spec.get('version') != 1:
        raise SpecError('Expected relation specification version 1')
    if spec.get('unsupported'):
        raise SpecError('Model cannot derive relation: ' + str(spec['unsupported']))
    return spec


def repair_json_punctuation(response):
    """Accept a unique single delimiter insertion/deletion; never guess values.

    This produces another untrusted candidate, not a semantic repair/certificate.
    More complex or ambiguous damage remains a model format-repair task.
    """
    text=response.strip()
    if text.startswith('```'):
        text=text.split('\n',1)[1].rsplit('```',1)[0]
    try:
        json.loads(text)
        return None
    except json.JSONDecodeError as error:
        if not error.msg.startswith(('Expecting',)):
            return None
        pos=error.pos
    possibilities={}
    edits=[(text[:pos]+p+text[pos:], '', p) for p in ',:]}']
    if pos<len(text) and text[pos] in ',:]}':
        edits.append((text[:pos]+text[pos+1:], text[pos], ''))
    for changed,deleted,inserted in edits:
        try:
            parsed=json.loads(changed)
        except json.JSONDecodeError:
            continue
        if isinstance(parsed,dict) and parsed.get('version')==1:
            possibilities[json.dumps(parsed,sort_keys=True)]=(changed,deleted,inserted)
    if len(possibilities)!=1:return None
    changed,deleted,inserted=next(iter(possibilities.values()))
    return dict(response=changed,offset=pos,deleted=deleted,inserted=inserted,
                scope='Unique parse after one delimiter edit; still requires schema and behavior validation')


def apply_json_delimiter_edits(text, proposal):
    """Apply explicit, non-overlapping punctuation edits outside JSON strings."""
    edits=proposal.get('edits') if isinstance(proposal,dict) else None
    if not isinstance(edits,list) or not 1<=len(edits)<=8:
        raise SpecError('Expected 1..8 delimiter edits')
    outside=[]; quoted=False; escaped=False
    for char in text:
        outside.append(not quoted)
        if quoted:
            if escaped: escaped=False
            elif char=='\\': escaped=True
            elif char=='"': quoted=False
        elif char=='"': quoted=True
    outside.append(not quoted)
    normalized=[]
    for edit in edits:
        pos,deleted,inserted=edit.get('offset'),edit.get('delete'),edit.get('insert')
        if (type(pos) is not int or not 0<=pos<=len(text) or not outside[pos]
                or not isinstance(deleted,str) or not isinstance(inserted,str)
                or not deleted+inserted or len(deleted+inserted)>8
                or any(c not in '[]{}:,' for c in deleted+inserted)
                or text[pos:pos+len(deleted)]!=deleted):
            raise SpecError('Invalid delimiter edit or attempt to change a value/string')
        normalized.append((pos,deleted,inserted))
    normalized.sort()
    for left,right in zip(normalized,normalized[1:]):
        if right[0]<=left[0] or right[0]<left[0]+len(left[1]):
            raise SpecError('Overlapping delimiter edits')
    for pos,deleted,inserted in reversed(normalized):
        text=text[:pos]+inserted+text[pos+len(deleted):]
    return text


class Compiler:
    def __init__(self, candidate, spec):
        self.candidate, self.spec = candidate, spec
        if spec.get('version') != 1:
            raise SpecError('Expected version 1')
        self.types = {identifier(p['name']): type_info(p.get('resolved_type', p['c_type']))
                      for p in candidate['parameter_declarations']}
        self.names = {n: n for n in self.types}
        self.memory = spec.get('memory', {})
        self.scalars = spec.get('scalars', {})
        if not isinstance(self.memory, dict) or not isinstance(self.scalars, dict):
            raise SpecError('memory/scalars must be objects')
        self.memory = {name: dict(value) if isinstance(value, dict) else value
                       for name, value in self.memory.items()}
        expected_memory = {n for n,t in self.types.items() if t['depth']}
        if set(self.memory) != expected_memory:
            raise SpecError('Declare every pointer in memory, exactly: ' + str(sorted(expected_memory)))
        if set(self.scalars) - (set(self.types)-expected_memory):
            raise SpecError('Unknown scalar bound')
        for name, bound in self.scalars.items():
            if not isinstance(bound, dict) or set(bound) != {'min','max'} or any(
                    type(bound[k]) is not int for k in ('min','max')) or bound['min'] > bound['max']:
                raise SpecError('Invalid scalar interval: ' + name)
        for name, memory in self.memory.items():
            if not isinstance(memory, dict) or type(memory.get('max')) is not int or not 1 <= memory['max'] <= 256:
                raise SpecError('Memory max must be 1..256 elements: ' + name)
            if 'extent' not in memory:
                raise SpecError('Missing readable/writable extent: ' + name)
            if self.types[name]['depth'] == 2:
                if memory['max'] != 1 or memory['extent'] != 1:
                    raise SpecError('Pointer outputs currently require one pointer slot')
                target = memory.get('points_to')
                if target is None:
                    compatible = [n for n,t in self.types.items()
                                  if t['depth']==1 and t['base']==self.types[name]['base']]
                    if len(compatible)==1:
                        target=memory['points_to']=compatible[0]
                if target not in self.types or self.types[target]['depth'] != 1 or self.types[target]['base'] != self.types[name]['base']:
                    raise SpecError('Pointer slot needs compatible points_to input: ' + name)
        self.counter = 0
        self.lines = []
        self.reads = []
        self.extents = {}
        self.nodes = 0
        self.result_type = return_type(candidate)
        self.allow_pointer = False

    def fresh(self, label):
        self.counter += 1
        return 'oda_rel_' + label + str(self.counter)

    def add(self, line):
        self.lines.append(line)

    def scalar_expr(self, value):
        """Extent expressions cannot dereference memory or create loops."""
        if isinstance(value, list) and (not value or value[0] not in OPS | {'cast'}):
            raise SpecError('Extent must be scalar arithmetic')
        if isinstance(value, list):
            children = value[2:] if value[0] == 'cast' else value[1:]
            for child in children:
                self.scalar_expr(child)
        if isinstance(value, str) and (value not in self.types or self.types[value]['depth']):
            raise SpecError('Extent requires scalar parameter')
        return self.expr(value)

    def expr(self, node, depth=0):
        self.nodes += 1
        if depth > 32 or self.nodes > 4096:
            raise SpecError('Relation expression complexity limit')
        if type(node) is bool:
            return '1' if node else '0'
        if type(node) is int:
            if not -(2**63) <= node <= 2**64-1:
                raise SpecError('Integer literal exceeds 64 bits')
            if node == -(2**63): return '(-9223372036854775807LL - 1)'
            return str(node) + ('ULL' if node > 2**63-1 else 'LL' if abs(node) > 2147483647 else '')
        if isinstance(node, str):
            if node not in self.names:
                raise SpecError('Unknown relation variable: ' + node)
            if node in self.types and self.types[node]['depth']:
                raise SpecError('Use load/ptr, not raw pointer arithmetic: '+node)
            return self.names[node]
        if not isinstance(node, list) or not node or not isinstance(node[0], str):
            raise SpecError('Expected literal, variable or expression list')
        op, args = node[0], node[1:]
        expr = lambda x: self.expr(x, depth+1)
        if op in {'and','or','&&','||'} and len(args)>=2:
            conjunction=op in {'and','&&'}
            value=self.fresh('boolean')
            self.add('int '+value+' = '+('1' if conjunction else '0')+';')
            for child in args:
                self.add('if ('+('' if conjunction else '!')+value+') {')
                evaluated=expr(child)
                self.add(value+' = !!('+evaluated+');');self.add('}')
            return value
        if op in OPS and len(args) == 2:
            return '(' + expr(args[0]) + ' ' + op + ' ' + expr(args[1]) + ')'
        if op in {'not','neg','bitnot'} and len(args) == 1:
            return '(' + {'not':'!','neg':'-','bitnot':'~'}[op] + expr(args[0]) + ')'
        if op == 'cast' and len(args) == 2 and args[0] in TYPES:
            return '((' + args[0] + ')(' + expr(args[1]) + '))'
        if op == 'select' and len(args) in (3,4):
            if len(args)==4 and args[3] not in TYPES:
                raise SpecError('Invalid select result type')
            # Emit actual control flow: unsafe expressions in the other arm
            # must not be eagerly evaluated. C determines the common type.
            condition = expr(args[0])
            start = len(self.lines); yes = expr(args[1]); yes_lines = self.lines[start:]; del self.lines[start:]
            no = expr(args[2]); no_lines = self.lines[start:]; del self.lines[start:]
            if yes_lines or no_lines:
                if len(args)==3:
                    # GNU statement expressions retain lazy evaluation and let
                    # the actual C compiler determine conditional promotions.
                    # No guessed integer type and no eager guarded read.
                    yes='({ '+ ' '.join(yes_lines)+' '+yes+'; })'
                    no='({ '+ ' '.join(no_lines)+' '+no+'; })'
                    return '('+condition+' ? '+yes+' : '+no+')'
                value=self.fresh('select')
                self.add(args[3]+' '+value+';'); self.add('if ('+condition+') {')
                self.lines.extend(yes_lines); self.add(value+' = '+yes+';');self.add('} else {')
                self.lines.extend(no_lines); self.add(value+' = '+no+';');self.add('}')
                return value
            selected='(' + condition + ' ? ' + yes + ' : ' + no + ')'
            return '(('+args[3]+')'+selected+')' if len(args)==4 else selected
        if op in {'load','ptr'} and len(args) == 2:
            name, index_node = args
            if name not in self.memory:
                raise SpecError('Unknown memory object: ' + str(name))
            if (op == 'ptr' or self.types[name]['depth'] == 2) and not self.allow_pointer:
                raise SpecError('Pointer expressions only supported as direct pointer outputs')
            index = self.fresh('index')
            self.add('ptrdiff_t '+index+' = (ptrdiff_t)('+expr(index_node)+');')
            self.add('if ('+index+' < 0 || (size_t)'+index+(' > ' if op == 'ptr' else ' >= ')+self.extents[name]+') goto oda_rel_fallback;')
            self.reads.append(name)
            return '(' + name + ' + ' + index + ')' if op == 'ptr' else name + '[' + index + ']'
        if op == 'fold' and len(args) == 1 and isinstance(args[0], dict):
            fold = args[0]
            t = fold.get('type')
            if t not in TYPES: raise SpecError('fold accumulator requires an integer type')
            index_name, acc_name = identifier(fold['index']), identifier(fold['acc'])
            if index_name in self.names or acc_name in self.names or index_name == acc_name:
                raise SpecError('fold bindings must be fresh')
            limit = fold.get('limit')
            if type(limit) is not int or not 0 <= limit <= 256:
                raise SpecError('fold limit must be 0..256')
            start, end, initial = expr(fold.get('start',0)), expr(fold['end']), expr(fold['initial'])
            begin, stop, index, acc = [self.fresh(n) for n in ('begin','end','i','acc')]
            self.add('ptrdiff_t '+begin+' = '+start+', '+stop+' = '+end+';')
            self.add('if ('+begin+' < 0 || '+stop+' < '+begin+' || '+stop+' > '+str(limit)+') goto oda_rel_fallback;')
            self.add(t+' '+acc+' = '+initial+';')
            self.add('ptrdiff_t '+index+';')
            self.add('for ('+index+' = '+begin+'; '+index+' < '+stop+'; ++'+index+') {')
            self.names[index_name], self.names[acc_name] = index, acc
            step = expr(fold['step'])
            self.add(acc+' = '+step+';'); self.add('}')
            del self.names[index_name], self.names[acc_name]
            return acc
        raise SpecError('Unsupported relation operator/arity: ' + op)

    def compile(self, trace=False, proof=False, guard_trace=False):
        # Model extents are obligations, never evidence of an allocation.
        # Check the current object before evaluating even the first guard load.
        if self.memory:
            self.add('#if defined(ODA_POLICY) || defined(ODA_RELATION_VERIFY)')
            self.add('extern uintptr_t klee_oda_memory_domain(const void *, size_t, int);')
            self.add('#else\ngoto oda_rel_fallback;\n#endif')
        for name,bound in self.scalars.items():
            self.add('if ('+name+' < '+self.expr(bound['min'])+' || '+name+' > '+self.expr(bound['max'])+') goto oda_rel_fallback;')
        for name in self.memory:
            self.add('if (!'+name+') goto oda_rel_fallback;')
        for name,memory in self.memory.items():
            extent = self.scalar_expr(memory['extent'])
            local = self.fresh('extent')
            self.add('ptrdiff_t '+local+' = (ptrdiff_t)('+extent+');')
            self.add('if ('+local+' < 0 || '+local+' > '+str(memory['max'])+') goto oda_rel_fallback;')
            self.extents[name] = local
        if self.memory:
            self.add('#if defined(ODA_POLICY) || defined(ODA_RELATION_VERIFY)')
            objects = {}
            writable = {w.get('pointer') for w in self.spec.get('writes', [])}
            for name in self.memory:
                obj = self.fresh('object'); objects[name] = obj
                self.add('if ((size_t)'+self.extents[name]+' > SIZE_MAX / sizeof(*'+name+')) goto oda_rel_fallback;')
                self.add('if ((uintptr_t)'+name+' % __alignof__(*'+name+')) goto oda_rel_fallback;')
                self.add('uintptr_t '+obj+' = klee_oda_memory_domain('+name+', (size_t)'+
                         self.extents[name]+' * sizeof(*'+name+'), '+str(int(name in writable))+');')
                self.add('if (!'+obj+') goto oda_rel_fallback;')
            # The proof uses independent allocations, not aliased slices.
            for i,left in enumerate(objects):
                for right in list(objects)[i+1:]:
                    self.add('if ('+objects[left]+' == '+objects[right]+') goto oda_rel_fallback;')
            if trace:
                self.add('klee_print_expr('+json.dumps('ODA_RELATION_DOMAIN '+self.candidate['key'])+', 1);')
            self.add('#endif')
        # Proved domain uses disjoint objects; all alias cases retain original.
        pointers = list(self.memory)
        for i,left in enumerate(pointers):
            for right in pointers[i+1:]:
                size_l, size_r = self.extents[left]+' * sizeof(*'+left+')', self.extents[right]+' * sizeof(*'+right+')'
                self.add('if ((uintptr_t)'+left+' >= (uintptr_t)'+right+' ? (uintptr_t)'+left+' - (uintptr_t)'+right+' < '+size_r+' : (uintptr_t)'+right+' - (uintptr_t)'+left+' < '+size_l+') goto oda_rel_fallback;')
        guard = self.expr(self.spec.get('guard', True))
        self.add('if (!('+guard+')) goto oda_rel_fallback;')
        for binding in self.spec.get('lets', []):
            name = identifier(binding['name'])
            if name in self.names or binding.get('type') not in TYPES:
                raise SpecError('Invalid let binding: '+name)
            value = self.expr(binding['value'])
            local = self.fresh('let')
            self.add(binding['type']+' '+local+' = '+value+';'); self.names[name] = local
        requirement=self.expr(self.spec.get('requires',True))
        self.add('if (!('+requirement+')) goto oda_rel_fallback;')
        if proof:
            # Exactly bound observations expose real intermediate values in
            # counterexample KTests without constraining the input domain.
            for binding in self.spec.get('lets', []):
                observed=self.fresh('observed')
                self.add(binding['type']+' '+observed+';')
                self.add('klee_make_symbolic(&'+observed+', sizeof('+observed+'), '+
                         json.dumps('summary_let_'+binding['name'])+');')
                self.add('klee_assume('+observed+' == '+self.names[binding['name']]+');')
        writes = []
        for write in self.spec.get('writes', []):
            name = write.get('pointer')
            if name not in self.memory or (self.types[name]['depth'] == 1 and self.types[name]['const']):
                raise SpecError('Write to unknown or const memory: '+str(name))
            index, value = self.fresh('wi'), self.fresh('wv')
            self.add('ptrdiff_t '+index+' = '+self.expr(write.get('index',0))+';')
            self.add('if ('+index+' < 0 || (size_t)'+index+' >= '+self.extents[name]+') goto oda_rel_fallback;')
            self.allow_pointer = self.types[name]['depth'] == 2
            if self.allow_pointer and write['value'] != 0 and not (
                    isinstance(write['value'],list) and write['value'][0] in {'ptr','load'}):
                raise SpecError('Pointer writes require null, ptr, or prior pointer load')
            rhs = self.expr(write['value']); self.allow_pointer = False
            t = self.types[name]['base']
            if self.types[name]['depth'] == 2:
                t = ('const ' if self.types[name]['const'] else '')+t+' *'
            self.add(t+' '+value+' = '+rhs+';')
            writes.append(name+'['+index+'] = '+value+';')
        result = None
        if self.result_type != 'void':
            result = self.fresh('result')
            self.allow_pointer = '*' in self.result_type
            if self.allow_pointer and self.spec['result'] != 0 and not (
                    isinstance(self.spec['result'],list) and self.spec['result'][0] in {'ptr','load'}):
                raise SpecError('Pointer return requires null, ptr, or prior pointer load')
            self.add(self.result_type+' '+result+' = '+self.expr(self.spec['result'])+';')
            self.allow_pointer = False
        if proof:
            self.add('oda_rel_hit = 1;')
            self.add('klee_print_expr("ODA_RELATION_PROOF_HIT", 1);')
        if trace:
            self.add('#ifdef ODA_POLICY\nklee_print_expr('+json.dumps('ODA_RELATION_FAST '+self.candidate['key'])+', 1);\n#endif')
        self.lines.extend(writes)
        self.add('return'+(' '+result if result else '')+';')
        self.add('oda_rel_fallback: ;')
        if proof:
            self.add('return'+(' 0' if self.result_type != 'void' else '')+';')
        else:
            self.add(self.candidate['original_body'])
        self.guard_checks = []
        if guard_trace:
            for i, line in enumerate(self.lines):
                if 'goto oda_rel_fallback;' in line:
                    marker='ODA_GUARD_REJECT_'+str(len(self.guard_checks))
                    self.guard_checks.append(dict(marker=marker, code=line))
                    self.lines[i]=line.replace('goto oda_rel_fallback;',
                        '{ oda_rel_guard_reject_'+str(len(self.guard_checks)-1)+'(); goto oda_rel_fallback; }')
        return '{\n'+'\n'.join(self.lines)+'\n}'


SCHEMA_HELP = r'''Return JSON only, version=1. No C code or free-form C expressions.
{
 "version":1,
 "scalars":{"scalar_parameter":{"min":0,"max":32}},
 "memory":{"pointer_parameter":{"max":32,"extent":"length_parameter"}},
 "guard":true,
 "lets":[{"name":"local","type":"uint64_t","value":EXPR}],
 "requires":true,
 "writes":[{"pointer":"output_parameter","index":0,"value":EXPR}],
 "result":EXPR,
 "reason":"source-derived input/output relation and applicability",
 "reduction":"which branching/iteration/checks disappear, why useful to caller"
}
Use actual parameter names. Declare EVERY pointer in memory. max is 1..256
If there are no pointer parameters, memory:{} and writes:[] are VALID; scalar
return formulas are fully supported. Empty lets/writes are valid for any ABI.
elements, extent is a REQUIRED readable/writable element count (scalar arithmetic), NOT a
new assumed allocation. Every call checks actual remaining allocation, permission,
alignment and independent objects before any guard load; failure runs original code.
Never use max as an allocation fact. A captured remaining size describes only that
state. A zero-terminated string may occupy just one byte: do not scan beyond its
terminator to recognize an empty string. Propose the smallest source-justified
extent needed by the relation, useful for observed calls. Derive extent from source/caller bounds. For a scalar
output pointer use max=1,extent=1. For T** output use max=1,extent=1,points_to="p"
where p is a T* parameter (inferred if exactly one compatible input exists).
This only supplies pointer comparison metadata, never missing output writes.
All pointers are guarded nonnull/disjoint; other
cases execute original. Bounds in scalars become runtime guards, not Harness
assumptions. They may be omitted for unrestricted integer parameters.
EXPR is a JSON integer, Boolean, variable name, or one of:
 ["+"|"-"|"*"|"/"|"%"|"&"|"|"|"^"|"<<"|">>"|"=="|"!="|"<"|"<="|">"|">=", a,b]
 ["not"|"neg"|"bitnot", a], ["cast","uint64_t",a]
 ["and"|"or",a,b,...] (short-circuit, including guarded reads)
 ["select",condition,a,b], or ["select",condition,a,b,"int"]
 (both allow conditional loads/folds; only chosen arm runs; omitted type uses
 the C conditional operator's common type, explicit type casts the result)
 ["load","pointer",index], ["ptr","pointer",offset]
 ["fold",{"index":"i","acc":"v","type":"uint64_t","start":0,
   "end":"n","limit":32,"initial":0,"step":["+","v",["load","p","i"]]}]
Fold bindings must be fresh. Fixed bounded folds may avoid original per-element
branches. All reads and RHS are pre-state; writes commit in listed order only
after ALL guards/calculations succeed. No let references a future let. guard
can use fold; requires is a SECOND guard after lets and CAN reference them.
Use requires for derived digit counts, ranges, validity flags and offsets.
Failed guard/requires use exact original fallback, with no output writes. Select
does not evaluate the other arm. Types are standard C integer types. C integer
promotion/wrap rules apply; avoid signed UB and division by zero. result is
omitted only for void. No allocations, opaque calls, globals or C statements.
Only propose a source-backed nonempty simplification. If unsupported return
{"version":1,"unsupported":"missing relation/effect and reason"}.
'''
