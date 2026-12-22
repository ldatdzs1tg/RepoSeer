"""Check readiness and optionally evaluate the frozen Model A on reviewed holdout cases."""

import argparse
import json
from collections import Counter
from pathlib import Path

from scripts.run_d09_drive import file_digest, jsonl
from scripts.train_model_a import metrics
from tools.coordination._common import atomic_bytes

from reposeer.analysis.core import CoreFeaturePackage
from reposeer.collection.persistence import write_json_atomic
from reposeer.modeling.identity_groups import IdentityGroups
from reposeer.modeling.model_a import ModelA
from reposeer.pipelines.d09 import ReviewedD09Target
from reposeer.pipelines.maintenance import MaintenancePipeline


def read_rows(path):
    return [json.loads(line) for line in path.read_bytes().splitlines()]


def run(args):
    root, output = args.audit_dir.resolve(), args.output_dir.resolve()
    if output.exists():
        raise ValueError('choose a fresh evaluation folder')
    summary_path = root / 'summary.json'
    summary = json.loads(summary_path.read_bytes())
    for name, expected in summary['artifact_sha256'].items():
        if Path(name).name != name or file_digest(root / name) != expected:
            raise ValueError('holdout audit artifact changed')
    if file_digest(args.model) != summary['model_sha256']:
        raise ValueError('evaluation requires the previously frozen Model A artifact')
    rows = read_rows(root / 'review-queue.jsonl')
    if len(rows) != summary['sample_size'] or len({r['package_id'] for r in rows}) != len(rows):
        raise ValueError('holdout queue is incomplete or duplicated')
    graph = IdentityGroups.from_manifest(json.loads((root / 'identity-groups.json').read_bytes()))
    # Choose one representative per connected component in the original sample
    # order, before inspecting label availability. Retain other cases in the audit.
    selected = {}
    for row in sorted(rows, key=lambda r: r['sample_order']):
        if not row['mapping_verified'] or 'possible_development_identity_overlap' in row['blockers']:
            continue
        group = graph.group_for(row['package_id'], row['repo_id'])
        if group != row['identity_group_id']:
            raise ValueError('holdout identity grouping differs')
        selected.setdefault(group, row)
    cases = [row for row in selected.values() if row['label'] in (0, 1)]
    counts = Counter(row['label'] for row in cases)
    both_classes = bool(counts[0] and counts[1])
    result = {'status': 'ready_for_explicit_evaluation' if both_classes else 'blocked_missing_reviewed_class',
              'audit_sha256': file_digest(summary_path), 'model_sha256': summary['model_sha256'],
              'sample_size': len(rows), 'selected_identity_groups': len(selected),
              'independent_labeled_rows': len(cases), 'classes': {str(i): counts[i] for i in (0, 1)},
              'sample_outcome_review_pending': summary['blockers'].get('independent_outcome_review_required', 0),
              'model_scores_opened': False, 'release_eligible': False,
              'purpose': 'independent_retrospective_evaluation'}
    if args.evaluate and both_classes:
        # Revalidate all retained evidence before opening the holdout predictions.
        source_manifest = json.loads((root / 'source-manifest.json').read_bytes())
        if any(file_digest(Path(path)) != expected for path, expected in source_manifest.items()):
            raise ValueError('retained holdout source changed')
        model = ModelA.load(args.model)
        reviews = {row['snapshot']['package_id']: ReviewedD09Target.model_validate(row)
                   for row in read_rows(root / 'reviewed-targets.jsonl')}
        maintenance = MaintenancePipeline()
        predictions = []
        for row in cases:
            review = reviews[row['package_id']]
            label = maintenance.evaluate_horizon_label(package_id=row['package_id'], repo_id=row['repo_id'],
                cutoff_at=row['cutoff_at'], observation_end_at=review.reviewed_at,
                official_events=review.official_events, horizon_releases=review.horizon_releases,
                horizon_activities=review.horizon_activities, horizon_coverage_complete=review.followup is not None,
                horizon_coverage_available_at=review.followup.verified_at if review.followup else None)
            if not label.in_risk_set or label.label != row['label']:
                raise ValueError('recomputed outcome differs from the reviewed label')
            core = CoreFeaturePackage.from_review(review)
            prediction = model.predict_snapshot(core.snapshot, experimental=True)
            predictions.append({'package_id': row['package_id'], 'identity_group_id': row['identity_group_id'],
                                'label': label.label, 'score': prediction['probability']})
        result.update(status='evaluated_reviewed_subset', model_scores_opened=True,
                      metrics=metrics([r['label'] for r in predictions], [r['score'] for r in predictions]))
        output.mkdir(parents=True)
        atomic_bytes(output / 'predictions.jsonl', jsonl(predictions))
        result['predictions_sha256'] = file_digest(output / 'predictions.jsonl')
    else:
        output.mkdir(parents=True)
    result['limitations'] = [
        'Metrics, when requested, apply to the outcome-reviewed identity-disjoint subset. Unresolved cases stay in the coverage denominator.',
        'The historical holdout predates model fitting. Independent retrospective evaluation does not establish prospective performance or population calibration.',
    ]
    write_json_atomic(output / 'summary.json', result)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--audit-dir', required=True, type=Path)
    parser.add_argument('--model', required=True, type=Path)
    parser.add_argument('--output-dir', required=True, type=Path)
    parser.add_argument('--evaluate', action='store_true', help='Open predictions after the independent review is frozen')
    print(json.dumps(run(parser.parse_args()), indent=2))


if __name__ == '__main__':
    main()
