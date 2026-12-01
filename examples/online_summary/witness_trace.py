"""Source call-site evidence for original-only witness replay, never main KLEE."""
import copy
import re


def sites_for(candidate):
    sites = []
    for site in candidate.get('caller_context', {}).get('call_sites', []):
        if (isinstance(site.get('start'), int) and isinstance(site.get('stop'), int)
                and site.get('file') and site.get('result_type')):
            sites.append(dict(site, id=len(sites)))
    return sites


def instrument(raw, selected, sites, target_start=None, conditions=()):
    insertions = {}
    def add(offset, order, value):
        insertions.setdefault(offset, []).append((order, value))
    for site in sites:
        a, b, number = site['start'], site['stop'], site['id']
        if raw[a:b].decode() != site['expression']:
            raise ValueError('Witness call-site source changed: '+str(site))
        name = 'oda_witness_call_'+str(number)
        prefix = '({ klee_print_expr("ODA_WITNESS_SITE_BEGIN", '+str(number)+'); '
        prefix += '' if site['result_type']=='void' else '__auto_type '+name+' = '
        prefix += '('
        suffix = '); klee_print_expr("ODA_WITNESS_SITE_END", '+str(number)+'); '
        suffix += '})' if site['result_type']=='void' else name+'; })'
        add(a, b-a, prefix)
        add(b, -(b-a), suffix)
    if target_start is not None:
        add(target_start+1, 0, ' klee_print_expr("ODA_WITNESS_TARGET_ENTER", 1); ')
    for condition in conditions:
        a,b=condition['start'],condition['stop']
        name='oda_path_pred_'+str(a)
        add(a,b-a+1,'({ __auto_type '+name+' = (')
        value=name if condition['switch'] else '!!'+name
        suffix='); klee_print_expr("ODA_TARGET_BRANCH '+str(a)+'", (long long)('+value+')); '
        for case in condition.get('cases',[]):
            suffix+='klee_print_expr("ODA_WITNESS_CASE '+str(case['offset'])+'", '+name+' == ('+case['expression']+')); '
        add(b,-(b-a+1),suffix+name+'; })')
    edits = {offset: ''.join(value for _, value in sorted(parts, reverse=True)).encode()
             for offset, parts in insertions.items()}
    adjusted = copy.deepcopy(selected)
    original = raw
    for offset, value in sorted(edits.items(), reverse=True):
        raw = raw[:offset]+value+raw[offset:]
    for candidate in adjusted:
        a, b = candidate['body_begin'], candidate['body_end']
        if original[a:b].decode()!=candidate['original_body']:
            raise ValueError('Candidate source changed before witness instrumentation')
        candidate['body_begin'] = a+sum(len(v) for p,v in edits.items() if p<=a)
        candidate['body_end'] = b+sum(len(v) for p,v in edits.items() if p<b)
        candidate['original_body'] = raw[candidate['body_begin']:candidate['body_end']].decode()
    return raw, adjusted


def bind(log, trace, candidate, sites, conditions, proposal):
    """Require a target-origin call chain and its later selected predicate outcome.

    This proves occurrence and temporal binding on one concrete execution, not a
    causal intervention or equivalence over the symbolic domain.
    """
    by_id = {s['id']: s for s in sites}
    chains = candidate.get('caller_context', {}).get('call_chains', [])
    targets = {('ODA_TARGET_BRANCH',c['start']) for c in conditions
               if c.get('line')==proposal['target_line'] and not c['switch']}
    targets.update(('ODA_WITNESS_CASE',case['offset']) for c in conditions
                   for case in c.get('cases',[]) if case['line']==proposal['target_line'])
    if len(targets)!=1:
        raise ValueError('Witness goal has no unique recorded boolean or switch-case condition')
    target_marker,target_offset = next(iter(targets))
    goals=[g for g in candidate.get('target_goals',[]) if g['line']==proposal['target_line']]
    compact=lambda value:re.sub(r'\s+','',value or '')
    observed=' '.join(g.get('condition','') for g in goals)
    allowed=set()
    roots={chain[0] for chain in chains if chain}
    for site in sites:
        if site['caller'] not in roots:
            continue
        # Exact inline call, assigned scalar, or address-passed output observed
        # by the predicate. Unresolved source bindings stay unverified.
        names=list(site.get('assigned_to',[]))
        names += [a['actual'].strip()[1:].strip('() ') for a in site.get('arguments',[])
                  if (a.get('actual') or '').strip().startswith('&')]
        if ((site.get('expression') and compact(site['expression']) in compact(observed)) or
                any(re.search(r'(?<!\w)'+re.escape(name)+r'(?!\w)',observed) for name in names)):
            allowed.add(site['id'])
    if not allowed:
        raise ValueError('Target predicate could not be bound to a source call site')
    invocation = 0
    active = []
    boundaries = []
    reached = []
    depth = 0
    for ordinal, line in enumerate(log.splitlines()):
        match = re.match(r'ODA_WITNESS_(SITE_BEGIN|SITE_END|TARGET_ENTER|BOUNDARY):\s*(-?\d+)', line)
        if match:
            kind, value = match[1], int(match[2])
            if kind=='TARGET_ENTER':
                invocation += 1
            elif kind=='SITE_BEGIN':
                active.append(value)
            elif kind=='SITE_END':
                if not active or active.pop()!=value:
                    raise ValueError('Unbalanced witness call-site trace')
            elif kind=='BOUNDARY':
                phase = 'exit' if value%2 else 'entry'
                if phase=='entry':
                    outer = depth==0
                    depth += 1
                else:
                    depth -= 1
                    outer = depth==0
                if outer:
                    boundaries.append(dict(phase=phase, sites=list(active), invocation=invocation, ordinal=ordinal))
        branch = re.match(target_marker+r' (\d+):\s*(-?\d+)', line)
        if branch and int(branch[1])==target_offset and bool(int(branch[2]))==(proposal['outcome']=='true'):
            reached.append((invocation, ordinal))
    if active or depth or len(boundaries)!=len(trace):
        raise ValueError('Incomplete witness boundary/call-site correlation')
    pairs=[]
    for i in range(0,len(trace),2):
        entry, exit = boundaries[i:i+2]
        if entry['phase']!='entry' or exit['phase']!='exit' or entry['invocation']!=exit['invocation']:
            continue
        edges = [by_id[n] for n in entry['sites']]
        path = [edges[0]['caller'], *[s['callee'] for s in edges]] if edges else []
        continuous = all(edges[j]['callee']==edges[j+1]['caller'] for j in range(len(edges)-1))
        if (not edges or edges[0]['id'] not in allowed or not continuous or path not in chains or not any(
                inv==exit['invocation'] and pos>exit['ordinal'] for inv,pos in reached)):
            continue
        pairs.append(dict(entry=trace[i],exit=trace[i+1],call_sites=edges,
                          target_invocation=entry['invocation'],target_line=proposal['target_line'],
                          target_outcome=proposal['outcome']))
    return pairs
