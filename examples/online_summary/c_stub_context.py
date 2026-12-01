"""Compiler-active C context for direct body generation (not a relation language)."""
import re
import subprocess
from pathlib import Path


def declarations(text):
    """Split preprocessed C at top-level declarations, respecting literals."""
    begin = 0
    braces = parens = 0
    for match in re.finditer(r'"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'|[{}();]', text):
        token = match[0]
        if token == '(': parens += 1
        elif token == ')': parens -= 1
        elif token == '{': braces += 1
        elif token == '}':
            braces -= 1
            # A function definition ends at }, a record initializer at ;.
            if not braces and not parens and re.search(r'\)\s*\{', text[begin:match.end()]):
                yield text[begin:match.end()].strip()
                begin = match.end()
        elif token == ';' and not braces and not parens:
            yield text[begin:match.end()].strip()
            begin = match.end()


def prepare_context(candidate, directory, config):
    flags = (config.get('source_cflags') or {}).get(candidate['file'], config.get('cflags', []))
    original = Path(config['source']) / candidate['file']
    report = dict(text='', limitations=[], build_flags=list(flags))
    try:
        result = subprocess.run([config['clang'], *flags, '-E', '-P', str(original)],
            capture_output=True, text=True, timeout=max(.1, min(10, config['budget'])))
        if result.returncode: raise ValueError(result.stderr[-1500:])
        (directory / 'compiler-context.c').write_text(result.stdout, encoding='utf-8')
        chunks = list(declarations(result.stdout))
        names = {candidate['name']}
        names.update(key.rsplit('::', 1)[-1] for key in candidate.get('support_sources', {}))
        selected = [c for c in chunks if any(re.search(r'\b'+re.escape(n)+r'\s*\(', c.split('{',1)[0])
                    for n in names)]
        referenced = set(re.findall(r'\b[A-Za-z_]\w*\b', '\n'.join(selected)+candidate.get('source','')+
                                    candidate.get('target_source','')))
        # Include actual typedef/record/enum declarations and their type dependencies.
        types = []
        for chunk in chunks:
            if not (chunk.startswith('typedef ') or re.match(r'^(struct|union|enum)\b', chunk)):
                continue
            declared = set(re.findall(r'\b(?:struct|union|enum)\s+(\w+)', chunk.split('{',1)[0]))
            if chunk.startswith('typedef '):
                alias = re.search(r'\b(\w+)\s*(?:\[[^]]*\])?\s*;$', chunk)
                callback = re.search(r'\(\s*\*\s*(\w+)\s*\)', chunk)
                if alias: declared.add(alias[1])
                if callback: declared.add(callback[1])
            if declared: types.append((declared, chunk))
        changed = True
        while changed:
            changed = False
            for declared, chunk in types:
                if declared & referenced and chunk not in selected:
                    selected.append(chunk)
                    referenced.update(re.findall(r'\b[A-Za-z_]\w*\b', chunk))
                    changed = True
        report['text'] = '\n\n'.join(selected)
        if not selected:
            report['limitations'].append('No active definition extracted; use the original source context.')
        if len(report['text']) > 120000:
            report['text'] = report['text'][:120000]
            report['limitations'].append('Prompt compiler context truncated at 120000 characters; full compiler-context.c retained.')
    except (ValueError, OSError, subprocess.TimeoutExpired) as exc:
        report['limitations'].append('Compiler context unavailable: '+str(exc)[-1500:])
    return report
