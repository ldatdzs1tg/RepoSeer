"""Resume a bounded mapping-verification batch in frozen holdout sample order."""

import argparse
import json
from collections import Counter
from pathlib import Path
from types import SimpleNamespace

from scripts.run_d09_drive import file_digest, run_lock
from scripts.verify_d09_evidence import verify_batch

from reposeer.collection.persistence import write_json_atomic


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--audit-dir', required=True, type=Path)
    parser.add_argument('--output-dir', required=True, type=Path)
    parser.add_argument('--inventory-dir', required=True, type=Path)
    parser.add_argument('--batch', type=int, default=1)
    parser.add_argument('--batch-size', type=int, default=15)
    parser.add_argument('--max-downloads', type=int, default=4)
    parser.add_argument('--workers', type=int, default=4)
    args = parser.parse_args()
    if min(args.batch, args.batch_size, args.workers) < 1 or args.max_downloads < 0:
        parser.error('invalid batch or download budget')
    summary = json.loads((args.audit_dir / 'summary.json').read_bytes())
    candidates_path = args.audit_dir / 'mapping-candidates.jsonl'
    expected = summary.get('artifact_sha256', {}).get(candidates_path.name)
    if expected is not None and file_digest(candidates_path) != expected:
        raise ValueError('frozen mapping plan changed')
    candidates = list(map(json.loads, candidates_path.read_bytes().splitlines()))
    offset = (args.batch - 1) * args.batch_size
    selected = candidates[offset:offset + args.batch_size]
    if not selected:
        parser.error('batch is outside the frozen mapping plan')
    output = args.output_dir / f'batch-{args.batch:03d}'
    output.mkdir(parents=True, exist_ok=True)
    config = {'queue_sha256': summary['queue_sha256'], 'candidates_sha256': file_digest(candidates_path),
              'batch': args.batch, 'batch_size': args.batch_size,
              'inventory_sha256': file_digest(args.inventory_dir / 'inventory.json')}
    inventory = json.loads((args.inventory_dir / 'inventory.json').read_bytes())
    with run_lock(output):
        plan = output / 'config.json'
        if plan.exists() and json.loads(plan.read_bytes()) != config:
            raise ValueError('mapping batch inputs changed; choose a new output folder')
        write_json_atomic(plan, config)
        print(f'Verifying holdout mapping batch {args.batch}, {len(selected)} candidates', flush=True)
        settings = SimpleNamespace(output_dir=output, inventory_dir=args.inventory_dir,
            archive_dir=None, max_downloads=args.max_downloads, archive_workers=args.workers)
        rows, downloads = verify_batch(settings, selected, inventory)
        result = {'queue_sha256': summary['queue_sha256'], 'mappings': rows,
            'summary': {'statuses': dict(Counter(row['status'] for row in rows)),
                        'archive_downloads': downloads, 'labels_assigned': 0}}
        write_json_atomic(output / 'mapping-results.json', result)
        print(json.dumps(result['summary']), flush=True)


if __name__ == '__main__':
    main()
