"""Download SHA-pinned upstream archives into the ignored local source cache."""
from pathlib import Path
import argparse
import hashlib
import json
import urllib.request

ROOT = Path(__file__).resolve().parent
FIXTURES = ROOT / 'fixtures/multicommit-policy-20261019'
LABELS = ('int64', 'boolean', 'unescape')


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def ensure_source(label):
    if label == 'parent':
        record = dict(commit='95ff8c2baceb270469657663ded9934d5faf5627',
                      archive_sha256='c35e4244b50a398dbdc1fb6e550b99de17fada4dc46b829d322827279874096a')
    elif label in LABELS:
        record = json.loads((FIXTURES/label/'source-lock.json').read_text(encoding='utf-8'))
    else:
        raise ValueError('Unknown pinned source label: '+label)
    path = ROOT/'upstream'/('fix.tar.gz' if label == 'int64' else label+'.tar.gz')
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        if digest(path) != record['archive_sha256']:
            raise ValueError('Cached archive hash mismatch; preserve and inspect: '+str(path))
        print('Verified source cache:', label, flush=True)
        return path
    url = 'https://codeload.github.com/libgit2/libgit2/tar.gz/'+record['commit']
    partial = path.with_suffix(path.suffix+'.partial')
    request = urllib.request.Request(url, headers={'User-Agent':'klee-odallm-reproduction'})
    with urllib.request.urlopen(request, timeout=180) as response:
        partial.write_bytes(response.read())
    if digest(partial) != record['archive_sha256']:
        raise ValueError('Downloaded archive hash mismatch; kept for inspection: '+str(partial))
    partial.replace(path)
    print('Downloaded and verified:', label, record['commit'], flush=True)
    return path


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--case', choices=(*LABELS,'parent','all'), default='int64')
    args = parser.parse_args()
    for label in LABELS if args.case == 'all' else (args.case,):
        ensure_source(label)
