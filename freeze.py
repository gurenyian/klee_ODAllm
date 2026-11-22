#!/usr/bin/env python3
import argparse
import json
import re
from pathlib import Path

from baseline import git, module_file


UPSTREAM = {'zlib': 'madler/zlib', 'lz4': 'lz4/lz4', 'libgit2': 'libgit2/libgit2'}
API = {
    'zlib': {
        1: ['crc32'],
        2: ['deflate', 'deflatePrime', 'deflateSetDictionary', 'deflateReset',
            'deflateResetKeep', 'deflateCopy'],
        3: ['inflate', 'inflatePrime', 'inflateSetDictionary', 'inflateSync', 'inflateReset'],
    },
    'lz4': {
        1: ['LZ4_compress_fast_continue', 'LZ4_resetStream_fast', 'LZ4_decompress_safe'],
        2: ['LZ4F_compressFrame', 'LZ4F_decompress'],
        3: ['LZ4_resetStreamHC', 'LZ4_compress_HC_continue'],
    },
    'libgit2': {
        1: ['git_config_parse_int64', 'git_config_parse_bool'],
        2: ['git_patch_from_buffers', 'git_patch_to_buf', 'git_diff_from_buffer', 'git_diff_foreach'],
        3: ['git_odb_hash', 'git_oid_is_zero'],
        4: ['git_object_id_from_buffer'],
        5: ['git_libgit2_opts', 'GIT_OPT_GET_CACHED_MEMORY'],
        6: ['git_libgit2_opts', 'GIT_OPT_SET_PACK_MAX_OBJECT_SIZE'],
        7: ['git_commit_create_options_init'],
        8: ['git_libgit2_init', 'git_libgit2_shutdown'],
        9: ['git_merge_file'],
        10: ['git_oid_fromstr', 'git_oid_is_zero'],
    },
}
HUNK = re.compile(r'^@@ .*? \+(\d+)(?:,(\d+))? @@')


def changes(repository, parent, sha, project):
    raw = git(repository, '-c', 'core.quotePath=false', 'diff', '--no-ext-diff',
              '--no-color', '--no-renames', '--unified=0', parent, sha)
    modified = {}
    filename = None
    for line in raw.decode('utf-8', 'replace').splitlines():
        if line.startswith('diff --git '):
            filename = None
        elif line.startswith('+++ b/'):
            filename = line[6:].split('\t', 1)[0]
        elif filename and module_file(project, filename):
            match = HUNK.match(line)
            if match:
                first, count = int(match[1]), int(match[2] or 1)
                modified.setdefault(filename, set()).update(range(first, first + count))
    return {path: sorted(lines) for path, lines in modified.items() if lines}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--sources', type=Path, required=True)
    parser.add_argument('--review', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--project', choices=UPSTREAM, action='append')
    parser.add_argument('--count', type=int, default=15)
    args = parser.parse_args()
    review = json.loads(args.review.read_text(encoding='utf-8-sig'))
    projects = {}
    for project in args.project or list(UPSTREAM):
        repository = args.sources / project
        head = git(repository, 'rev-parse', 'HEAD').decode().strip()
        approved = {git(repository, 'rev-parse', short).decode().strip(): (workload, reason)
                    for short, workload, reason in review[project]}
        history = git(repository, 'log', '--since=2025-11-12T00:00:00+08:00',
                      '--no-merges', '--format=%H%x09%P%x09%cI%x09%s', head)
        cases, rejected = [], []
        for line in history.decode('utf-8', 'replace').splitlines():
            sha, parent, date, title = line.split('\t', 3)
            if len(cases) >= args.count:
                break
            if sha not in approved:
                rejected.append({'sha': sha, 'title': title,
                                 'reason': 'No eligible workload mapping in the reviewed set'})
                continue
            modified = changes(repository, parent, sha, project)
            if not modified:
                rejected.append({'sha': sha, 'title': title, 'reason': 'No new-side module C lines'})
                continue
            workload, reason = approved[sha]
            cases.append({'sha': sha, 'parent': parent, 'date': date, 'title': title,
                          'workload': workload, 'apis': API[project][workload], 'reason': reason,
                          'changes': modified, 'role': 'primary' if len(cases) < 10 else 'reserve'})
        if len(cases) != args.count:
            raise RuntimeError(f'{project}: selected {len(cases)} of {args.count} at {head}')
        projects[project] = {'repository': 'https://github.com/' + UPSTREAM[project], 'head': head,
                             'cases': cases, 'excluded': rejected}
    with args.output.open('x', encoding='utf-8') as stream:
        json.dump({'window_start': '2025-11-12T00:00:00+08:00', 'projects': projects},
                  stream, ensure_ascii=False, indent=2)
        stream.write('\n')


if __name__ == '__main__':
    main()
