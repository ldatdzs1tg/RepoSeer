"""Audit the frozen independent Model A holdout, without inspecting model scores."""

import argparse
import json
from collections import Counter, defaultdict
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path

from scripts.audit_d09_readiness import checked_mapping
from scripts.collect_d09_batch import (
    WINDOW_END,
    archive_timestamp,
    distribution_query,
    explicit_sources,
    sql_time,
)
from scripts.collect_d09_pilot import stored_source_matches
from scripts.prepare_d09_model_a import build_target, checked_release_census, load_outcomes
from scripts.run_d09_drive import file_digest, jsonl
from tools.coordination._common import atomic_bytes

from reposeer.analysis.core import CoreFeaturePackage
from reposeer.collection.persistence import write_json_atomic
from reposeer.collectors.package.repository_mapping import _root_url
from reposeer.contracts.identity import format_utc_timestamp, package_id
from reposeer.maintenance.outcomes import verify_outcome_material
from reposeer.modeling.identity_groups import IdentityGroups
from reposeer.pipelines.maintenance import MaintenancePipeline


def read_json(path):
    return json.loads(path.read_bytes())


def keyed(rows, queue):
    result = {row['package_id']: row for row in rows}
    if len(rows) != len(result) or result.keys() != queue.keys():
        raise ValueError('evidence index membership differs from the frozen queue')
    for key, row in result.items():
        if any(row[k] != queue[key][k] for k in ('cutoff_at', 'horizon_end_at', 'sample_order')):
            raise ValueError('evidence index dates or sample order differ from the frozen queue')
    return result


def load_histories(root, ordered, registry, horizon, sources):
    archive = root / 'archive-release-census'
    histories, receipts = defaultdict(dict), {}
    watermarks = sorted((archive / 'sources').glob('archive-window-*.json'))
    if not watermarks:
        raise ValueError('archive horizon observation is missing')
    watermark = watermarks[-1]
    receipt = read_json(watermark)
    if (receipt['query'] != "SELECT toString(max(upload_time), 'UTC') AS last_upload FROM pypi.projects FORMAT JSONEachRow"
            or not stored_source_matches(archive, receipt)):
        raise ValueError('archive horizon observation is invalid')
    latest_path = archive / receipt['path']
    latest = list(map(json.loads, latest_path.read_bytes().splitlines()))
    if len(latest) != 1 or archive_timestamp(latest[0]['last_upload']) < horizon:
        raise ValueError('archive does not cover the complete holdout horizon')
    sources[str(watermark.resolve())] = file_digest(watermark)
    sources[str(latest_path.resolve())] = receipt['content_sha256']
    # Match the original capture's fixed 15-package queries, not merely the file names.
    for offset in range(0, len(ordered), 15):
        names = {name for row in ordered[offset:offset + 15]
                 for name in registry[row['package_id']]['source_names']}
        receipt_path = archive / 'sources' / f'distribution-history-{offset // 15:03d}.json'
        receipt = read_json(receipt_path)
        query = distribution_query(names).replace(f'upload_time < {sql_time(WINDOW_END)}',
                                                  f'upload_time <= {sql_time(horizon)}')
        if receipt['query'] != query or receipt['query_sha256'] != sha256(query.encode()).hexdigest():
            raise ValueError('historical census query scope differs')
        if not stored_source_matches(archive, receipt):
            raise ValueError('historical census response checksum differs')
        path = archive / receipt['path']
        sources[str(receipt_path.resolve())] = file_digest(receipt_path)
        sources[str(path.resolve())] = receipt['content_sha256']
        for item in ordered[offset:offset + 15]:
            receipts[item['package_id']] = receipt
        for row in map(json.loads, path.read_bytes().splitlines()):
            row['uploaded_at'] = archive_timestamp(row['uploaded_at'])
            if row['name'] not in names or row['uploaded_at'] > horizon or not row['version']:
                raise ValueError('historical census row outside frozen scope')
            versions = histories[package_id(row['name'])]
            prior = versions.get(row['version'])
            if prior is None or row['uploaded_at'] < prior['uploaded_at']:
                versions[row['version']] = row
            elif prior['uploaded_at'] == row['uploaded_at'] and prior['sha256'] != row['sha256']:
                raise ValueError('conflicting earliest upload records')
    return ({subject: sorted(rows.values(), key=lambda row: (row['uploaded_at'], row['version']))
             for subject, rows in histories.items()}, receipts)


def run(args):
    root, output = args.holdout_dir.resolve(), args.output_dir.resolve()
    if output.exists():
        raise ValueError('choose a new audit directory')
    manifest_path = root / 'manifest.json'
    manifest = read_json(manifest_path)
    queue_path = root / 'review-queue.jsonl'
    queue_sha = file_digest(queue_path)
    if queue_sha != manifest['queue_sha256']:
        raise ValueError('frozen holdout queue changed')
    ordered = list(map(json.loads, queue_path.read_bytes().splitlines()))
    queue = {row['package_id']: row for row in ordered}
    if (len(queue) != len(ordered) or len(ordered) != manifest['sample_size']
            or [row['sample_order'] for row in ordered] != list(range(1, len(ordered) + 1))
            or any(row[k] != manifest[k] for row in ordered for k in ('cutoff_at', 'horizon_end_at'))):
        raise ValueError('invalid frozen holdout membership or dates')
    sources = {str(p): file_digest(p) for p in (manifest_path, queue_path)}
    for raw, expected in manifest['source_sha256'].items():
        path = Path(raw).resolve()
        if file_digest(path) != expected:
            raise ValueError('frozen sampling input changed')
        sources[str(path)] = expected
    registry = read_json(args.registry)['packages']
    if sources.get(str(args.registry.resolve())) != file_digest(args.registry):
        raise ValueError('use the frozen sampling registry')
    sample = args.development_dir.resolve()
    sample_summary = read_json(sample / 'summary.json')
    graph_path = sample / 'identity-groups.json'
    if sample_summary['artifact_hashes'].get(str(graph_path)) != file_digest(graph_path):
        raise ValueError('development identity graph changed')
    graph = IdentityGroups.from_manifest(read_json(graph_path))
    reviews_path = sample / 'reviews.jsonl'
    if file_digest(reviews_path) != sample_summary['reviews_sha256']:
        raise ValueError('development reviews changed')
    development = [json.loads(line) for line in reviews_path.read_bytes().splitlines()]
    protected = {graph.group_for(r['snapshot']['package_id'], r['mapping']['repo_group_id']) for r in development}
    protected_nodes = {node for subject, repository in graph.edges
                       if graph.group_for(subject, repository) in protected for node in (subject, repository)}
    # Freeze the already fitted candidate before using any additional holdout outcomes.
    model_sha = file_digest(args.model)
    for path in (sample / 'summary.json', graph_path, reviews_path, args.model.resolve()):
        sources[str(path)] = file_digest(path)
    census_path = root / 'archive-release-census' / 'census-results.json'
    repository_path = root / 'repository-review-index.json'
    census, repository = read_json(census_path), read_json(repository_path)
    if census['summary']['queue_sha256'] != queue_sha or repository['queue_sha256'] != queue_sha:
        raise ValueError('source indexes refer to a different holdout')
    censuses, repositories = keyed(census['cases'], queue), keyed(repository['cases'], queue)
    for path in (census_path, repository_path):
        sources[str(path)] = file_digest(path)
    histories, history_receipts = load_histories(root, ordered, registry, manifest['horizon_end_at'], sources)
    inventory_path = args.inventory_dir / 'inventory.json'
    inventory = read_json(inventory_path)
    sources[str(inventory_path.resolve())] = file_digest(inventory_path)
    listings, verified = {}, {}
    for path in args.mapping_results:
        result = read_json(path)
        if result.get('queue_sha256') != queue_sha:
            raise ValueError('mapping result belongs to a different holdout')
        sources[str(path.resolve())] = file_digest(path)
        for row in result['mappings']:
            subject = row['package_id']
            if subject not in queue or row['cutoff_at'] != queue[subject]['cutoff_at']:
                raise ValueError('mapping row outside frozen holdout')
            if row['status'] != 'mapping_sources_matched':
                continue
            checked_mapping(path.parent, row, args.inventory_dir, inventory, listings, sources)
            if subject in verified and verified[subject]['repo_id'] != row['repo_id']:
                raise ValueError('conflicting verified repository mappings')
            verified[subject] = row
    graph = graph.union(IdentityGroups((r['package_id'], r['repo_id']) for r in verified.values()))
    protected_after_union = {graph.group_for_package(node) for node in protected_nodes if node.startswith('pypi:')}
    outcomes = {}
    for path in args.outcome_reviews:
        sources[str(path.resolve())] = file_digest(path)
        for key, outcome in load_outcomes(path.read_bytes()).items():
            if key[0] not in queue or key[1] not in {None, queue[key[0]]['cutoff_at']} or key in outcomes:
                raise ValueError('duplicate or out-of-scope holdout outcome approval')
            verify_outcome_material(outcome)
            for source in outcome.sources:
                sources[str(Path(outcome.source_paths[source.source_id]).resolve())] = source.content_sha256
            outcomes[key] = outcome
    checked_at = format_utc_timestamp(datetime.now(UTC))
    candidates, decisions, notice_targets, feature_inputs, reviewed_targets = [], [], [], [], []
    maintenance = MaintenancePipeline()
    for item in ordered:
        subject, cutoff = item['package_id'], item['cutoff_at']
        repo, census_row = repositories[subject], censuses[subject]
        history = histories.get(subject, [])
        record = {**item, 'label': None, 'mapping_verified': False, 'cutoff_census_verified': False,
                  'horizon_census_verified': False, 'blockers': []}
        before = []
        if census_row.get('publisher_source'):
            receipt = census_row['publisher_source']
            path = Path(receipt['path'])
            if file_digest(path) != receipt['sha256']:
                raise ValueError('publisher response changed')
            sources[str(path.resolve())] = receipt['sha256']
            payload = read_json(path)
            before, complete = checked_release_census(subject, history, payload, cutoff)
            _, horizon_complete = checked_release_census(subject, history, payload, item['horizon_end_at'])
            first_matches = bool(before) and before[0]['uploaded_at'] == registry[subject]['first_upload_at']
            record['cutoff_census_verified'] = complete and first_matches
            record['horizon_census_verified'] = horizon_complete and first_matches
        if not record['cutoff_census_verified']:
            record['blockers'].append('cutoff_census_unverified')
        observations = []
        for obs in repo['repository_observations']:
            if obs.get('status') != 200 or not obs.get('repository_id'):
                continue
            folder = root / 'repository-source-capture' / sha256(obs['repository'].encode()).hexdigest()
            page = folder / 'page.html'
            if file_digest(page) != obs['sha256']:
                raise ValueError('repository observation checksum differs')
            sources[str(page.resolve())] = obs['sha256']
            observations.append(obs)
        identities = {obs['repository_id'] for obs in observations}
        urls = {_root_url(obs['final_url']) for obs in observations}
        mapped = verified.get(subject)
        if mapped:
            record['repo_id'] = mapped['repo_id']
            record['mapping_verified'] = True
        elif len(identities) == 1 and len(urls) == 1 and record['cutoff_census_verified']:
            latest = max((r for r in history if r['uploaded_at'] < cutoff), key=lambda r: r['uploaded_at'], default=None)
            if latest and (not explicit_sources(latest) or set(explicit_sources(latest)) == urls):
                candidates.append({'package_id': subject, 'cutoff_at': cutoff,
                    'source_version': latest['version'], 'distribution_uploaded_at': latest['uploaded_at'],
                    'distribution_sha256': latest['sha256'], 'repo_id': next(iter(identities)),
                    'repo_url': next(iter(urls)), 'source_link_policy': 'github-homepage-candidate-v1',
                    'archive_window_start_at': '2018-01-01T00:00:00.000Z', 'identity_event_policy': 'all-public-v1'})
            record['blockers'].append('historical_mapping_unverified')
        else:
            record['blockers'].append('historical_mapping_unverified')
        group = graph.group_for_package(subject)
        record['identity_group_id'] = group
        if group in protected_after_union or any(repo_id in protected_nodes for repo_id in identities):
            record['blockers'].append('possible_development_identity_overlap')
        if not record['horizon_census_verified']:
            record['blockers'].append('outcome_census_unverified')
        if mapped and record['cutoff_census_verified'] and 'possible_development_identity_overlap' not in record['blockers']:
            notice_targets.append({**mapped, 'horizon_end_at': item['horizon_end_at']})
            publisher_path = Path(census_row['publisher_source']['path'])
            receipt_path = publisher_path.parent / 'receipt.json'
            publisher_receipt = read_json(receipt_path)
            if (publisher_receipt['path'] != publisher_path.name
                    or publisher_receipt['content_sha256'] != census_row['publisher_source']['sha256']
                    or not stored_source_matches(publisher_path.parent, publisher_receipt)):
                raise ValueError('publisher receipt differs from captured project')
            sources[str(receipt_path.resolve())] = file_digest(receipt_path)
            approval = outcomes.get((subject, cutoff), outcomes.get((subject, None)))
            review, findings = build_target(mapped, registry[subject], history, history_receipts[subject],
                read_json(publisher_path), publisher_receipt, checked_at, approval)
            if not findings['cutoff_release_census']:
                raise ValueError('holdout feature preparation lost its verified release census')
            core = CoreFeaturePackage.from_review(review)
            label = maintenance.evaluate_horizon_label(package_id=subject, repo_id=mapped['repo_id'],
                cutoff_at=cutoff, observation_end_at=checked_at, official_events=review.official_events,
                horizon_releases=review.horizon_releases, horizon_activities=review.horizon_activities,
                horizon_coverage_complete=review.followup is not None,
                horizon_coverage_available_at=review.followup.verified_at if review.followup else None)
            record['label'] = label.label if approval is not None and label.in_risk_set else None
            record['label_status'] = label.label_status
            record['in_risk_set'] = label.in_risk_set
            reviewed_targets.append(review.model_dump(mode='json'))
            feature_inputs.append(core.model_dump(mode='json'))
        if record.get('in_risk_set') is False:
            record['blockers'].append('excluded_known_status')
        elif record['label'] is None:
            record['blockers'].append('independent_outcome_review_required')
        decisions.append(record)
    output.mkdir(parents=True)
    atomic_bytes(output / 'review-queue.jsonl', jsonl(decisions))
    atomic_bytes(output / 'mapping-candidates.jsonl', jsonl(candidates))
    atomic_bytes(output / 'notice-targets.jsonl', jsonl(notice_targets))
    atomic_bytes(output / 'reviewed-targets.jsonl', jsonl(reviewed_targets))
    atomic_bytes(output / 'core-feature-inputs.jsonl', jsonl(feature_inputs))
    write_json_atomic(output / 'source-manifest.json', sources)
    write_json_atomic(output / 'identity-groups.json', graph.manifest())
    result = {'status': 'outcome_review_pending', 'checked_at': format_utc_timestamp(datetime.now(UTC)),
        'queue_sha256': queue_sha, 'model_sha256': model_sha, 'sample_size': len(queue),
        'cutoff_at': manifest['cutoff_at'], 'horizon_end_at': manifest['horizon_end_at'],
        'cutoff_censuses_verified': sum(r['cutoff_census_verified'] for r in decisions),
        'horizon_censuses_verified': sum(r['horizon_census_verified'] for r in decisions),
        'mappings_verified': len(verified), 'mapping_candidates': len(candidates),
        'ready_for_outcome_source_review': len(notice_targets), 'prepared_feature_snapshots': len(feature_inputs),
        'verified_labels': sum(r['label'] is not None for r in decisions),
        'verified_label_counts': dict(Counter(str(r['label']) for r in decisions if r['label'] is not None)),
        'blockers': dict(Counter(b for r in decisions for b in r['blockers'])),
        'model_scores_opened': False, 'release_eligible': False}
    result['artifact_sha256'] = {path.name: file_digest(path) for path in output.iterdir() if path.is_file()}
    write_json_atomic(output / 'summary.json', result)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for option in ('holdout-dir', 'development-dir', 'registry', 'inventory-dir', 'model', 'output-dir'):
        parser.add_argument('--' + option, required=True, type=Path)
    parser.add_argument('--mapping-results', type=Path, action='append', default=[])
    parser.add_argument('--outcome-reviews', type=Path, action='append', default=[])
    print(json.dumps(run(parser.parse_args()), indent=2))


if __name__ == '__main__':
    main()
