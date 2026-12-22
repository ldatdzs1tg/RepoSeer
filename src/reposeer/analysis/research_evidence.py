"""Select bounded, traceable source passages for the application research lane."""

import re
from collections.abc import Iterable
from datetime import datetime
from urllib.parse import urlsplit

from reposeer.analysis.application_inputs import PackageContext, ResearchEvidence
from reposeer.analysis.external import ExternalContextRequest
from reposeer.contracts.analysis import SourceProvenance
from reposeer.contracts.identity import format_utc_timestamp
from reposeer.contracts.models import RawRecord
from reposeer.contracts.specialist_agents import ResearchCandidate

TEXT_LIMIT = 2000
SOURCE_LIMIT = 3
TOPICS = {
    'maintenance': re.compile(
        r'\b(?:maintain(?:er|ers|ed|ing|ance)|unmaintained|deprecat\w*|end[- ]of[- ](?:life|support)'
        r'|eol|archived|no longer (?:supported|maintained)|support policy|security fixes only'
        r'|supported (?:bug )?fix branch)\b', re.I),
    'functional': re.compile(
        r'\b(?:use cases?|functionalit\w*|features?|integrat\w*|workflow|documentation|tutorial|api'
        r'|supports|provides|library|framework|capabilit\w*|guide|reference)\b', re.I),
    'alternatives': re.compile(
        r'\b(?:alternatives?|replacement(?:s)? for|replaced by|migrat\w*|switch(?:ed|ing)? to|mov(?:e|ed|ing) to'
        r'|versus|drop-in|compatib\w* with (?:version|Python) \d|breaking changes?)\b', re.I),
}
SOURCE_PRIORITY = {
    'maintenance': ('release', 'issue', 'pull_request', 'commit', 'pypi', 'repository'),
    'functional': ('pypi', 'repository', 'release', 'issue', 'pull_request', 'commit'),
    'alternatives': ('issue', 'pull_request', 'release', 'pypi', 'repository', 'commit'),
}
GITHUB_FIELDS = {
    'issue': ('issues', ('title', 'body')),
    'pull_request': ('pulls', ('title', 'body')),
    'release': ('releases', ('name', 'body')),
    'commit': ('commits', ('commit.message',)),
}
BOILERPLATE = re.compile(
    r'https?://[^\s)>]+|!?\[[^\]]*\]\([^)]*\)|<[^>]+>|^\s*(?:table of contents|installation|license|readme)\s*$', re.I | re.M)
SENSITIVE_TEXT = re.compile(
    r'[\w.+-]+@[\w.-]+\.[a-z]{2,}|\b(?:bearer\s+\S+|(?:api[_ -]?key|access[_ -]?token|password|secret)\s*[:=]\s*\S+)'
    r'|(?:\b[A-Z]:\\|/(?:(?:home|Users|private|mnt)/))|\b(?:gh[pousr]_|github_pat_|sk-)[\w-]{16,}|-----BEGIN .*PRIVATE KEY', re.I)


def _topic_strength(pattern: re.Pattern, text: str) -> int:
    return min(5, len({match.group().casefold() for match in pattern.finditer(text)}))


def _passages(text: str, source_type: str):
    """Keep the strongest eligible contiguous window for each topic."""
    for topic, pattern in TOPICS.items():
        starts = dict.fromkeys(max(0, min(match.start() - TEXT_LIMIT // 4, len(text) - TEXT_LIMIT))
                               for match in pattern.finditer(text))
        best = None
        strength = 0
        for start in starts:
            excerpt = text[start:start + TEXT_LIMIT]
            candidate_strength = _topic_strength(pattern, excerpt)
            if candidate_strength > strength and meaningful_text(excerpt):
                best, strength = (topic, start, excerpt), candidate_strength
                if strength == 5:
                    break
        if best:
            yield best
        elif topic == 'functional' and source_type in {'pypi', 'repository'}:
            excerpt = text[:TEXT_LIMIT]
            if meaningful_text(excerpt):
                yield topic, 0, excerpt


def meaningful_text(text: str) -> bool:
    visible = BOILERPLATE.sub(' ', text)
    words = re.findall(r'\b[^\W\d_][\w-]*\b', visible)
    return len(words) >= 3 and not SENSITIVE_TEXT.search(text)


def _evidence(text: str, field: str, source_type: str, source: SourceProvenance, package_id: str, *,
              repo_id: str | None = None, display_url: str | None = None, published_at: str | None = None,
              external: bool = False, truncated: bool = False) -> Iterable[ResearchEvidence]:
    for topic, start, excerpt in _passages(text, source_type):
        ref = source.source_id if external else f'{source.source_id}#{field}:{start}'
        yield ResearchEvidence(
            candidate_id=ref, source_ref=ref, source_url=display_url if external else source.source_url,
            source_kind='external' if external else 'unknown',
            relevance_status='relevant' if external else 'not_assessed', topic_hint=topic,
            text_excerpt=excerpt, published_at=published_at, available_at=source.available_at,
            fetched_at=source.retrieved_at, source=source, package_id=package_id, repo_id=repo_id,
            context_scope='external' if external else 'repository' if repo_id else 'package',
            text_field=field, text_start_offset=start, text_truncated=truncated or len(text) > len(excerpt),
            native_record_type=source_type, display_url=display_url,
        )


def _timestamp(value: object) -> str | None:
    if isinstance(value, str):
        try:
            return format_utc_timestamp(datetime.fromisoformat(value))
        except ValueError:
            pass
    return None


def _display_url(value: object, slug: str, item_path: str) -> str | None:
    if isinstance(value, str):
        try:
            url = urlsplit(value)
            prefix = f'/{slug}/{item_path}/'
            if (url.scheme == 'https' and url.netloc.lower() == 'github.com'
                    and url.path.casefold().startswith(prefix)
                    and not {'.', '..'}.intersection(url.path.split('/'))
                    and url.path[len(prefix):] and not re.search(r'[\s\\?#%]', value)):
                return value
        except ValueError:
            pass
    return None


def github_evidence(raw: RawRecord, source: SourceProvenance, package_id: str, repo_id: str,
                    repository_url: str) -> Iterable[ResearchEvidence]:
    """Check the canonical repository ID and repository-bound acquisition endpoint."""
    if raw.source != 'github_rest' or raw.repo_id != repo_id or raw.package_id not in {None, package_id}:
        return
    slug = repository_url.removeprefix('https://github.com/').casefold()
    root = f'https://api.github.com/repos/{slug}'
    if raw.source_record_type == 'github_repository':
        kind, endpoint, fields = 'repository', root, ('description',)
        if str(raw.payload.get('full_name', '')).casefold() != slug:
            return
    elif raw.source_record_type == 'repository_activity':
        kind = (raw.source_record_id or '').partition(':')[0]
        if kind not in GITHUB_FIELDS:
            return
        endpoint_name, fields = GITHUB_FIELDS[kind]
        endpoint = f'{root}/{endpoint_name}'
    else:
        return
    if raw.source_url.casefold() != endpoint:
        return
    html = raw.payload.get('html_url')
    display_path = {'issue': 'issues', 'pull_request': 'pull', 'release': 'releases', 'commit': 'commit'}.get(kind)
    display = _display_url(html, slug, display_path) if display_path else (
        html if isinstance(html, str) and html.casefold() == repository_url.casefold() else None)
    # An explicit item URL from another repository is conflicting identity evidence.
    if display_path and html and display is None:
        return
    published = _timestamp(raw.payload.get('published_at')) if kind == 'release' and raw.payload.get('draft') is False else None
    for field in fields:
        container = raw.payload.get('commit') if field == 'commit.message' else raw.payload
        text = container.get(field.rsplit('.', 1)[-1]) if isinstance(container, dict) else None
        if isinstance(text, str):
            yield from _evidence(text, field, kind, source, package_id, repo_id=repo_id,
                                 display_url=display, published_at=published)


def pypi_evidence(package: PackageContext, text: str | None = None) -> Iterable[ResearchEvidence]:
    if package.description:
        yield from _evidence(text or package.description, package.description_field, 'pypi',
                             package.source, package.package_id, truncated=package.description_truncated)


def external_evidence(external: ExternalContextRequest | None) -> Iterable[ResearchEvidence]:
    for document in external.documents if external else ():
        article = document.article
        if document.relevance.decision == 'relevant' and article.content_text:
            source = document.source().model_copy(update={'available_at': article.content_available_at})
            yield from _evidence(article.content_text, 'content_text', 'external', source,
                                 external.package_id, display_url=article.canonical_url,
                                 published_at=article.published_at, external=True)


def _rank(item: ResearchEvidence) -> tuple:
    priority = SOURCE_PRIORITY[item.topic_hint]
    # Publication helps rank a release, but never changes available_at.
    freshness = tuple(-ord(char) for char in (item.published_at or item.fetched_at or '0000'))
    return (priority.index(item.native_record_type) if item.native_record_type in priority else len(priority),
            item.context_scope != 'package', item.relevance_status != 'relevant',
            -_topic_strength(TOPICS[item.topic_hint], item.text_excerpt), freshness, item.source_ref)


def _comparison_text(item: ResearchEvidence) -> str:
    # Strip formatting only. Preserve version punctuation, operators and word order.
    return ' '.join(re.sub(r'(?m)^[ \t]*(?:#{1,6}|[-*])[ \t]+|\x60{1,3}|\*\*', '',
                           item.text_excerpt).casefold().split())


def select_evidence(items: Iterable[ResearchEvidence]) -> tuple[ResearchEvidence, ...]:
    """Prefer distinct sources within the three-source limit."""
    shortlist = {topic: [] for topic in TOPICS}
    for item in items:
        bucket = shortlist[item.topic_hint]
        rank, text = _rank(item), _comparison_text(item)
        duplicates = [
            entry for entry in bucket
            if entry[2].source_ref == item.source_ref or entry[2].text_excerpt == item.text_excerpt
            or (entry[1] == text and entry[2].context_scope == item.context_scope)
        ]
        if any(entry[0] <= rank for entry in duplicates):
            continue
        for entry in duplicates:
            bucket.remove(entry)
        bucket.append((rank, text, item))
        bucket.sort(key=lambda entry: entry[0])
        del bucket[SOURCE_LIMIT * 4:]

    def document(item):
        return item.source.source, item.source.source_record_id or item.source.source_id

    selected = []
    for bucket in shortlist.values():
        seen_documents, seen_types = set(), set()
        for _ in range(min(len(bucket), SOURCE_LIMIT)):
            first = bucket[0][0]
            comparable = [entry for entry in bucket if entry[0][0] <= first[0] + 1
                          and entry[0][1:3] == first[1:3] and entry[0][3] <= first[3] + 1]
            winner = min(comparable, key=lambda entry: (
                document(entry[2]) in seen_documents, entry[2].native_record_type in seen_types, entry[0],
            ))
            bucket.remove(winner)
            item = winner[2]
            selected.append(item)
            seen_documents.add(document(item))
            seen_types.add(item.native_record_type)
    return tuple(selected)


def usable_candidate(candidate: ResearchCandidate) -> bool:
    return bool(candidate.text_excerpt and candidate.text_excerpt.strip())
