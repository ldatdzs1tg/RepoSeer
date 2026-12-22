import { API_BASE_URL } from './config.js';

const $ = (id) => document.getElementById(id);
const SVG_NS = 'http://www.w3.org/2000/svg';

const node = (tag, text, className) => {
  const element = document.createElement(tag);
  if (text !== undefined && text !== null) element.textContent = String(text);
  if (className) element.className = className;
  return element;
};

const svgEl = (tag, attrs = {}, text) => {
  const el = document.createElementNS(SVG_NS, tag);
  for (const [k, v] of Object.entries(attrs)) el.setAttribute(k, String(v));
  if (text !== undefined && text !== null) el.textContent = String(text);
  return el;
};

const human = (value) => (value ? String(value).replaceAll('_', ' ') : 'Not provided');
const date = (value) => (value ? new Date(value).toISOString().replace('T', ' ').replace('.000Z', 'Z').replace('Z', ' UTC') : 'Unknown');
const shortDate = (value) => (value ? new Date(value).toISOString().slice(0, 10) : 'Unknown');
const count = (value) => (value == null ? 'Unknown' : new Intl.NumberFormat('en').format(value));
const longDate = (value) => (value ? new Intl.DateTimeFormat('en-GB', {
  timeZone: 'UTC', day: 'numeric', month: 'long', year: 'numeric',
}).format(new Date(value)) : 'an unknown date');
const pill = (text, kind = '') => node('span', text, `pill ${kind}`.trim());
const row = (label, value) => {
  const element = node('div', null, 'kv');
  element.append(node('span', label), node('strong', value));
  return element;
};

const link = (url, text) => {
  try {
    const parsed = new URL(url);
    if (!['http:', 'https:'].includes(parsed.protocol) || parsed.username || parsed.password) throw new Error();
    const anchor = node('a', text);
    anchor.href = parsed.href;
    anchor.target = '_blank';
    anchor.rel = 'noopener noreferrer';
    return anchor;
  } catch {
    return node('span', text);
  }
};

let report;
let reportSource;
let reportScenarioLabel = '';
let evidenceFilter = 'all';
let evidenceQuery = '';
let busy = false;
let apiConnected = false;
let serverCapabilities = {};
let pollController;
let pendingQuick = null;
let timerInterval;
let startTimeMs = 0;
const sessionHistory = [];
const scenarioLabels = new Map();
let pageController = new AbortController();
let activeEntry;
let researchController;
let researchTimer;

const SPECIALISTS = {
  maintenance_lifecycle: 'Maintenance & version support',
  functional_trend_demand: 'Features, use cases & adoption',
  alternatives_migration: 'Alternatives & switching options',
};
const JOB_PENDING = ['queued', 'running'];
const AI_ERRORS = {
  provider_auth_failed: 'The AI service rejected the configured credentials.',
  provider_permission_denied: 'The configured account cannot access this AI model.',
  provider_rate_limited: 'The AI service has reached its request limit.',
  provider_model_or_endpoint_not_found: 'The configured AI model is currently unavailable.',
  provider_connection_error: 'Could not connect to the AI service.',
  provider_timeout: 'The AI service took too long to respond.',
  llm_timeout: 'The AI service took too long to respond.',
  research_deadline_exceeded: 'This topic could not finish within the analysis time limit.',
  llm_call_budget_exhausted: 'The analysis reached its request limit before completing this topic.',
  llm_incomplete_output: 'The AI response ended before all findings were returned.',
  invalid_structured_output: 'The AI response could not be interpreted reliably.',
  llm_request_or_output_failed: 'An unexpected error prevented the AI response from being processed.',
  llm_refusal: 'The AI service declined to generate a response for this topic.',
  provider_bad_request: 'The AI service could not accept the analysis request.',
  provider_api_error: 'The AI service returned an error.',
  missing_llm_provider: 'AI analysis has not been configured on this server.',
  agent_provider_unavailable: 'The AI service is not available for this analysis.',
  no_grounded_findings: 'No finding with sufficient supporting evidence was produced.',
  no_relevant_evidence: 'No relevant sources were available for this topic.',
  no_usable_text: 'The collected sources did not contain enough usable information.',
  research_validation_or_budget_gap: 'Some requested results were unavailable or lacked sufficient supporting evidence.',
};

const aiExplanation = (code) => Object.hasOwn(AI_ERRORS, code) ? AI_ERRORS[code] : null;
const isHistorical = (entry) => entry.job.report.purpose === 'retrospective_analysis' || entry.request?.cutoff_at != null;
const duration = (ms) => (typeof ms === 'number' ? (ms / 1000).toFixed(1) + 's' : 'Unknown');
const scrollBehavior = () => window.matchMedia('(prefers-reduced-motion: reduce)').matches ? 'auto' : 'smooth';


function getEffectiveDark() {
  const attr = document.documentElement.getAttribute('data-theme');
  if (attr === 'dark') return true;
  if (attr === 'light') return false;
  return window.matchMedia('(prefers-color-scheme: dark)').matches;
}

function applyTheme(mode) {
  if (mode === 'dark' || mode === 'light') {
    localStorage.setItem('reposeer_theme', mode);
    document.documentElement.setAttribute('data-theme', mode);
  } else {
    localStorage.removeItem('reposeer_theme');
    document.documentElement.removeAttribute('data-theme');
  }
  const toggle = $('theme-toggle');
  if (toggle) toggle.checked = getEffectiveDark();
}

function initTheme() {
  const stored = localStorage.getItem('reposeer_theme');
  applyTheme(stored === 'dark' || stored === 'light' ? stored : 'auto');

  window.matchMedia('(prefers-color-scheme: dark)').addEventListener('change', () => {
    if (!localStorage.getItem('reposeer_theme')) {
      const toggle = $('theme-toggle');
      if (toggle) toggle.checked = getEffectiveDark();
    }
  });

  $('theme-toggle')?.addEventListener('change', (event) => {
    const next = event.target.checked ? 'dark' : 'light';
    applyTheme(next);
  });
}
initTheme();

// ============================================================================
// Clipboard & Count-up Animation
// ============================================================================
async function copyText(text, triggerEl = null) {
  try {
    await navigator.clipboard.writeText(text);
    if (triggerEl) {
      const labelEl = triggerEl.querySelector('span') || triggerEl;
      const original = labelEl.textContent;
      labelEl.textContent = 'Copied';
      setTimeout(() => { labelEl.textContent = original; }, 1200);
    }
  } catch {
    // Ignore clipboard rejection silently
  }
}

function showAnalysisProgress(message, state) {
  const bar = $('pipeline-bar');
  bar.hidden = !message;
  bar.dataset.state = state;
  if ($('progress').textContent !== message) $('progress').textContent = message;
}

function startTimer(startedAt) {
  startTimeMs = startedAt;
  showWaitingTime(performance.now() - startedAt);
  clearInterval(timerInterval);
  timerInterval = setInterval(() => showWaitingTime(performance.now() - startTimeMs), 100);
}

function stopTimer() {
  clearInterval(timerInterval);
  if (!startTimeMs) return null;
  const elapsed = performance.now() - startTimeMs;
  startTimeMs = 0;
  showWaitingTime(elapsed);
  return elapsed;
}

function showWaitingTime(elapsed) {
  const timer = $('elapsed-timer');
  timer.hidden = elapsed == null;
  if (!timer.hidden) timer.textContent = 'Total waiting time ' + duration(elapsed);
}

function usefulPackageData(job) {
  const pkg = job.package;
  return Boolean(pkg && (pkg.version || pkg.summary || pkg.description || pkg.latest_upload_at || measured(pkg.release_count))
    || releaseSeries(job) || Object.values(job.features || {}).some(measured));
}

function analysisOutcome(job) {
  const { report } = job;
  const observed = usefulPackageData(job);
  const next = releaseSeries(job) || RELEASE_METRICS.some(([key]) => measured(job.features?.[key])) ? 'activity'
    : observed ? 'sources' : null;
  const aiAvailable = job.research_preview?.provider_configured === true && job.research_preview.eligible_specialist_count > 0;
  const impact = [next === 'activity' ? 'Explore the available release data.' : next ? 'See which package data is available.' : '',
    aiAvailable ? 'You can request AI Insights.' : ''].filter(Boolean).join(' ');
  // Process status only: the answer itself is carried by verdict() and the verdict card.
  if (report.result_status === 'predicted') return { label: 'Analysis complete', tone: 'neutral' };
  if (report.official_status) return { label: 'Official notice verified', tone: 'neutral' };
  if (report.result_status === 'mapping_unresolved') return { label: 'Repository not verified', impact, next, tone: 'neutral' };
  if (report.result_status === 'unsupported') return { label: 'Unsupported repository', impact, next, tone: 'neutral' };
  if (report.result_status === 'failed' || MODEL_ERRORS.has(report.reason_code)) {
    return { label: observed ? 'Analysis error — data retained' : 'Analysis failed', impact, next, tone: 'error' };
  }
  if (observed && MODEL_CONFIGURATION.has(report.reason_code)) return { label: 'Package data available', impact, next, tone: 'neutral' };
  return { label: 'Limited analysis', impact, next, tone: 'neutral' };
}

const isDemo = (job) => job.source === 'mock' || job.report.package_id === 'pypi:synthetic-demo';
const RISK_TONES = { high: 'danger', moderate: 'warning', low: 'success' };
const COLLECTION_REASONS = new Set(['collection_stage_failed', 'collection_failed', 'collection_or_core_analysis_failed',
  'pypi_evidence_unavailable', 'no_usable_core_features', 'core_features_unavailable', 'core_history_unverified',
  'reviewed_core_input_unavailable', 'snapshot_raw_lineage_unavailable']);
const windowText = (report) => 'the 12-month window ending ' + longDate(report.horizon_end_at);

// The report's answer in the project vocabulary: Prediction, Known status or No score.
function verdict(job) {
  const { report } = job;
  const name = report.package_id.replace(/^pypi:/, '');
  if (report.result_status === 'predicted' && report.prediction) {
    const risk = report.prediction.risk_level;
    return {
      kind: 'Prediction', tone: RISK_TONES[risk] || 'neutral',
      headline: formatPercent(report.prediction.probability) + ' · ' + human(risk) + ' risk',
      message: 'Chance that maintenance of ' + name + ' is officially confirmed as ended by ' + longDate(report.horizon_end_at) + '.',
    };
  }
  const official = report.official_status;
  if (official && report.result_status === 'scheduled_cessation') {
    return {
      kind: 'Known status', tone: 'warning', headline: 'Maintenance ends ' + longDate(official.effective_at),
      message: 'Officially announced — no prediction needed. Plan a migration before then.',
    };
  }
  if (official) {
    return {
      kind: 'Known status', tone: 'danger', headline: 'Maintenance has officially ended',
      message: 'Confirmed by the maintainers — RepoSeer shows the official notice instead of a prediction.',
    };
  }
  let message;
  if (MODEL_CONFIGURATION.has(report.reason_code)) {
    message = 'No trained model is loaded on this server.'
      + (usefulPackageData(job) ? ' The package data below is real.' : '');
  } else if (report.result_status === 'failed' || COLLECTION_REASONS.has(report.reason_code)) {
    message = 'Not enough reliable release data for this analysis date. Not a judgement of the package.';
  } else {
    message = predictionReason(report) + ' Not a judgement of the package.';
  }
  return { kind: 'No score', tone: 'neutral', headline: 'No risk score', message };
}

// ---------------------------------------------------------------- visual building blocks
// Half-ring gauge: the arc length is the probability; colour follows the verdict tone.
function gauge(fraction, tone, centre, label) {
  const svg = svgEl('svg', { viewBox: '0 0 200 118', role: 'img', class: 'gauge', 'data-tone': tone });
  svg.append(svgEl('title', {}, label), svgEl('path', { d: 'M 20 100 A 80 80 0 0 1 180 100', class: 'gauge-track' }));
  if (Number.isFinite(fraction) && fraction > 0) {
    const angle = Math.PI * (1 - Math.min(1, fraction));
    const x = (100 + 80 * Math.cos(angle)).toFixed(2);
    const y = (100 - 80 * Math.sin(angle)).toFixed(2);
    svg.append(svgEl('path', { d: `M 20 100 A 80 80 0 0 1 ${x} ${y}`, class: 'gauge-value' }));
  }
  svg.append(svgEl('text', { x: 100, y: 94, 'text-anchor': 'middle', class: 'gauge-centre' }, centre),
    svgEl('text', { x: 20, y: 116, 'text-anchor': 'middle', class: 'gauge-tick' }, '0%'),
    svgEl('text', { x: 180, y: 116, 'text-anchor': 'middle', class: 'gauge-tick' }, '100%'));
  return svg;
}

// Known status: announcement, effective date and cutoff on one time axis, with the 12-month window shaded.
function statusTimeline(report, tone) {
  const official = report.official_status;
  const day = 86400000;
  const marks = [
    { label: 'Announced', at: official.announced_at, kind: 'event' },
    { label: 'Maintenance ends', at: official.effective_at, kind: 'end' },
    { label: 'Cutoff', at: report.cutoff_at, kind: 'cutoff' },
  ].filter((mark) => mark.at).map((mark) => ({ ...mark, t: Date.parse(mark.at) }));
  const cutoff = Date.parse(report.cutoff_at);
  const windowEnd = Date.parse(report.horizon_end_at);
  const times = [...marks.map((mark) => mark.t), cutoff, windowEnd];
  const pad = Math.max(30 * day, (Math.max(...times) - Math.min(...times)) * 0.05);
  const lo = Math.min(...times) - pad;
  const hi = Math.max(...times) + pad;
  const x = (t) => 12 + 316 * (t - lo) / (hi - lo);
  // Marks on (nearly) the same day share one dot and one label; labels then take the first free row.
  const merged = [];
  for (const mark of [...marks].sort((first, second) => first.t - second.t)) {
    const previous = merged.at(-1);
    if (previous && x(mark.t) - x(previous.t) < 4) {
      previous.label += ' · ' + mark.label;
      if (mark.kind !== 'cutoff') previous.kind = mark.kind;
      previous.hasCutoff ||= mark.kind === 'cutoff';
    } else merged.push({ ...mark, hasCutoff: mark.kind === 'cutoff' });
  }
  const rowEnds = [];
  const placed = merged.map((mark) => {
    const cx = x(mark.t);
    const width = mark.label.length * 6.2;
    const anchor = cx - width / 2 < 6 ? 'start' : cx + width / 2 > 334 ? 'end' : 'middle';
    const left = anchor === 'start' ? cx : anchor === 'end' ? cx - width : cx - width / 2;
    let level = rowEnds.findIndex((end) => left > end + 10);
    if (level < 0) level = rowEnds.length;
    rowEnds[level] = left + width;
    return { ...mark, cx, anchor, level };
  });
  const height = 100 + rowEnds.length * 28;
  const svg = svgEl('svg', { viewBox: '0 0 340 ' + height, role: 'img', class: 'status-timeline', 'data-tone': tone });
  svg.append(svgEl('title', {}, marks.map((mark) => mark.label + ' ' + longDate(mark.at)).join(' · ')
    + ' · 12-month window ends ' + longDate(report.horizon_end_at)));
  svg.append(svgEl('rect', { x: x(cutoff), y: 40, width: Math.max(2, x(windowEnd) - x(cutoff)), height: 24, rx: 4, class: 'timeline-window' }),
    svgEl('text', { x: (x(cutoff) + x(windowEnd)) / 2, y: 33, 'text-anchor': 'middle', class: 'timeline-window-label' }, '12-month window'),
    svgEl('line', { x1: 6, x2: 334, y1: 52, y2: 52, class: 'timeline-axis' }));
  for (const mark of placed) {
    const y = 90 + mark.level * 28;
    svg.append(svgEl('line', { x1: mark.cx, x2: mark.cx, y1: 60, y2: y - 10, class: 'timeline-leader' }));
    if (mark.hasCutoff) svg.append(svgEl('line', { x1: mark.cx, x2: mark.cx, y1: 36, y2: 68, class: 'timeline-cutoff' }));
    if (mark.kind !== 'cutoff') svg.append(svgEl('circle', { cx: mark.cx, cy: 52, r: 6, class: 'timeline-mark ' + mark.kind }));
    svg.append(svgEl('text', { x: mark.cx, y, 'text-anchor': mark.anchor, class: 'timeline-label' }, mark.label),
      svgEl('text', { x: mark.cx, y: y + 12, 'text-anchor': mark.anchor, class: 'timeline-date' }, shortDate(mark.at)));
  }
  return svg;
}

const STATE_ICON = { ok: '✓', partial: '!', missing: '–' };

function stateIcon(state) {
  const icon = node('span', STATE_ICON[state], 'state-icon');
  icon.setAttribute('aria-hidden', 'true');
  return icon;
}

function kpi(label, value) {
  const tile = node('div', null, 'kpi');
  tile.append(node('strong', value ?? '—'), node('span', label));
  return tile;
}

// Proportions of a small whole as one bar with 2px gaps; legend rows carry icon + label + count.
function segmentChart(parts, description) {
  const figure = node('figure', null, 'segment-chart');
  const shown = parts.filter(({ value }) => value > 0);
  if (!shown.length) {
    figure.append(node('p', 'Nothing to show yet.', 'empty-message'));
    return figure;
  }
  const bar = node('div', null, 'segment-bar');
  bar.setAttribute('role', 'img');
  bar.setAttribute('aria-label', description + ': ' + shown.map(({ label, value }) => label + ' ' + value).join(', '));
  const legend = node('ul', null, 'state-list');
  for (const { label, value, state } of shown) {
    const segment = node('span', null, 'segment ' + state);
    segment.style.flexGrow = String(value);
    segment.title = label + ': ' + count(value);
    bar.append(segment);
    const item = node('li', null, 'state-item ' + state);
    item.append(stateIcon(state), node('span', label), node('strong', count(value)));
    legend.append(item);
  }
  figure.append(bar, legend);
  return figure;
}

function verdictVisual(job, result) {
  const { report } = job;
  if (report.result_status === 'predicted' && report.prediction) {
    const probability = report.prediction.probability;
    return gauge(probability, result.tone, formatPercent(probability),
      'Estimated probability of confirmed maintenance cessation: ' + formatPercent(probability));
  }
  if (report.official_status) return statusTimeline(report, result.tone);
  return gauge(null, 'neutral', '—', 'No risk score');
}

function verdictCard(job) {
  const result = verdict(job);
  const { report } = job;
  const card = node('section', null, 'panel verdict-card');
  card.dataset.tone = result.tone;
  card.setAttribute('aria-label', 'Result: ' + result.kind);
  const visual = node('div', null, 'verdict-visual');
  visual.append(verdictVisual(job, result));
  const title = node('div', null, 'verdict-title');
  title.append(pill(result.kind, result.tone));
  if (isDemo(job)) title.append(pill('Demo', 'accent'));
  const dates = node('div', null, 'verdict-dates');
  dates.append(node('span', 'Cutoff ' + longDate(report.cutoff_at)), node('span', 'Window ends ' + longDate(report.horizon_end_at)));
  const body = node('div', null, 'verdict-body');
  body.append(title, node('strong', result.headline, 'verdict-headline'), node('p', result.message, 'muted'), dates);
  card.append(visual, body);
  return card;
}

function showQuickOutcome(entry) {
  if (pendingQuick) {
    showWaitingTime(performance.now() - pendingQuick.startedAt);
    return;
  }
  showAnalysisProgress('', 'idle');
  showWaitingTime(entry.waitingTime);
}

const API_MESSAGES = {
  invalid_submission: 'Check the package name and analysis settings.',
  invalid_identifier: 'Enter a valid PyPI package name or GitHub repository URL.',
  github_package_selection_required: 'Enter the PyPI package associated with this repository.',
  github_mapping_unresolved: 'The repository-to-package relationship could not be verified.',
  requested_repository_does_not_match_package: 'This package is linked to a different repository.',
  package_selection_mismatch: 'The package selection does not match the requested package.',
  resolved_package_mismatch: 'The resolved package does not match the request.',
  cutoff_cannot_be_in_the_future: 'Choose an analysis date that is not in the future.',
  analysis_queue_full: 'The server is busy. Try again when a worker is available.',
  job_not_found: 'This analysis session is no longer available on the server.',
  quick_analysis_required: 'Complete a package analysis before requesting AI Insights.',
  origin_not_allowed: 'This frontend address is not permitted by the local server.',
  body_limit_16KiB: 'The submitted request exceeds the server’s size limit.',
  application_json_required: 'The request could not be sent in the expected format.',
  invalid_api_response: 'The server returned an unexpected response.',
  invalid_research_response: 'The returned AI analysis does not match the requested session.',
  invalid_mock_scenario: 'The selected demo example is unavailable.',
  invalid_replay_scenario: 'The cached example is unavailable on this server.',
  analysis_failed: 'The server could not complete the analysis.',
  research_failed: 'The server could not complete the AI analysis.',
  network_error: 'The browser could not reach the RepoSeer server. Check the connection.',
  request_timeout: 'The server did not respond in time. The analysis may still be running.',
  http_error: 'The server could not accept or complete this request.',
};

const apiMessage = (code) => Object.hasOwn(API_MESSAGES, code) ? API_MESSAGES[code] : API_MESSAGES.http_error;
const transportError = (code) => ['network_error', 'request_timeout'].includes(code);

function showConnectionIssue(error) {
  if (!transportError(error.message)) return;
  $('connection').textContent = 'Server request interrupted';
  $('connection').className = 'connection';
  $('reconnect-api').hidden = false;
}

async function api(path, { signal, ...options } = {}) {
  const controller = new AbortController();
  const cancel = () => controller.abort();
  if (signal?.aborted) cancel();
  else signal?.addEventListener('abort', cancel, { once: true });
  let timedOut = false;
  const timeout = setTimeout(() => { timedOut = true; cancel(); }, 15000);
  try {
    let response;
    try {
      response = await fetch(API_BASE_URL + path, { ...options, signal: controller.signal });
    } catch (error) {
      if (signal?.aborted) throw error;
      throw new Error(timedOut ? 'request_timeout' : 'network_error');
    }
    let payload;
    try {
      payload = await response.json();
    } catch (error) {
      if (signal?.aborted) throw error;
      throw new Error(timedOut ? 'request_timeout' : response.ok ? 'invalid_api_response' : 'http_error');
    }
    if (!response.ok) throw new Error(Object.hasOwn(API_MESSAGES, payload?.error) ? payload.error : 'http_error');
    if (!payload || typeof payload !== 'object' || Array.isArray(payload)) throw new Error('invalid_api_response');
    if (apiConnected && $('connection').textContent === 'Server request interrupted') {
      $('connection').textContent = 'Server connected';
      $('connection').className = 'connection online';
      $('reconnect-api').hidden = true;
    }
    return payload;
  } finally {
    clearTimeout(timeout);
    signal?.removeEventListener('abort', cancel);
  }
}

function waitForPoll(signal) {
  return new Promise((resolve) => {
    const done = () => {
      clearTimeout(timer);
      signal.removeEventListener('abort', done);
      resolve();
    };
    const timer = setTimeout(done, 850);
    if (signal.aborted) done();
    else signal.addEventListener('abort', done, { once: true });
  });
}

const jobPath = (id) => '/api/analyses/' + encodeURIComponent(id);

function lock(value) {
  busy = value;
  $('analyze').disabled = value || !apiConnected || Boolean(pendingQuick);
  $('quick-reconnect').hidden = !pendingQuick || value;
  $('quick-reconnect').disabled = !apiConnected;
  const btnText = $('analyze').querySelector('.btn-text');
  if (btnText) btnText.textContent = value ? 'Analyzing…' : 'Analyze';
  document.querySelectorAll('.preset-chip, .launch-card, #open-replay').forEach((el) => { el.disabled = value || Boolean(pendingQuick); });
}

function disclosure(title, className = '') {
  const details = node('details', null, 'workspace-disclosure ' + className);
  details.append(node('summary', title));
  return details;
}

const RELEASE_METRICS = [
  ['package_age_days', 'Package age', ' days'],
  ['releases_total', 'Total observed releases', ''],
  ['days_since_latest_release', 'Days since last release', ''],
  ['release_count_3m', 'Releases in the last 3 months', ''],
  ['release_count_6m', 'Releases in the last 6 months', ''],
  ['release_count_12m', 'Releases in the last 12 months', ''],
];

function displayDescription(value) {
  return (value || '')
    .replace(/<!--[\s\S]*?-->/g, ' ')
    .replace(/<(script|style)\b[^>]*>[\s\S]*?<\/\1\s*>/gi, ' ')
    .replace(/^\s*\.\. (image|figure|badge|raw)::.*(?:\r?\n[ \t]+:[^\n]*)*/gim, ' ')
    .replace(/!?\[!\[[^\]]*\]\([^)\n]*\)\]\([^)\n]*\)|!\[[^\]]*\]\([^)\n]*\)/g, ' ')
    .replace(/\[([^\]\n]+)\]\([^)\n]*\)/g, '$1')
    .replace(/\[([^\]\n]+)\]\[[^\]\n]*\]|\[([^\]\n]+)\]/g, (_, label, reference) => label || reference)
    .replace(/<[^>\n]+>/g, ' ')
    .replace(/^\s{0,3}#{1,6}\s+[^\n]*(?:\r?\n|$)|^\s*[-=~_]{3,}\s*$/gm, '')
    .replace(/(\*\*|__|\x60{1,3})(.*?)\1/g, '$2')
    .replace(/\s+/g, ' ').trim();
}

const REPOSITORY_METRICS = [
  ['commit_count_3m', 'Commits in the last 3 months'],
  ['commit_count_6m', 'Commits in the last 6 months'],
  ['commit_count_12m', 'Commits in the last 12 months'],
  ['contributor_count_12m', 'Contributors in the last 12 months'],
  ['issue_opened_count_12m', 'Issues opened'],
  ['issue_closed_count_12m', 'Issues closed'],
  ['pr_opened_count_12m', 'Pull requests opened'],
  ['pr_merged_count_12m', 'Pull requests merged'],
];

const formatPercent = (value) => new Intl.NumberFormat('en', { style: 'percent', maximumFractionDigits: 1 }).format(value);
const calendarMonth = (value, style = 'short') => new Intl.DateTimeFormat('en', {
  timeZone: 'UTC', month: style, year: 'numeric',
}).format(new Date(value + '-01T00:00:00Z'));
const measured = (value) => Number.isInteger(value) && value >= 0;
const releaseSeries = (job) => job.visualization?.release_activity?.status === 'available'
  && job.visualization.release_activity.cutoff_at === job.report.cutoff_at ? job.visualization.release_activity : null;

function metricCard(label, value, note) {
  const card = node('article', null, 'panel metric-card');
  card.append(node('h3', label), node('strong', value ?? '—', 'metric-value'), node('p', note, 'muted'));
  return card;
}

function featureTiles(features, fields) {
  const grid = node('div', null, 'kpi-grid');
  for (const [key, label, unit = ''] of fields) {
    if (measured(features[key])) grid.append(kpi(label, count(features[key]) + unit));
  }
  return grid;
}

function featureFacts(features, fields) {
  const facts = node('div', null, 'overview-facts');
  for (const [key, label, unit = ''] of fields) {
    if (measured(features[key])) facts.append(row(label, count(features[key]) + unit));
  }
  return facts;
}

function openSection(id) {
  const action = node('button', {
    activity: 'View activity', maintenance: 'View maintenance', sources: 'View sources', insights: 'Open AI Insights',
  }[id], 'text-button');
  action.type = 'button';
  action.addEventListener('click', () => selectTab($('tab-' + id), true));
  return action;
}

function dashboardCard(title) {
  const card = node('section', null, 'panel');
  card.append(node('h3', title));
  return card;
}

function renderOverview(job) {
  const overview = $('package-overview');
  const pkg = job.package;
  const features = job.features || {};
  const observed = releaseSeries(job);
  const aggregateCount = measured(features.releases_total);
  const listedCount = !aggregateCount && packageObservationEligible(job) && measured(pkg?.release_count);
  const latest = retainedUpload(job);
  const lag = observedAfterCutoff(job) && currentAnalysis(job) ? ' · observed just after the analysis date' : '';
  const age = measured(features.days_since_latest_release) ? count(features.days_since_latest_release) + ' days' : null;
  const metrics = node('div', null, 'metric-grid');
  metrics.append(
    metricCard('PyPI version', pkg?.version, pkg?.source ? 'Seen ' + shortDate(pkg.source.retrieved_at) : 'Unavailable'),
    metricCard(age ? 'Since last release' : 'Latest upload', age ?? (latest && shortDate(latest)), age ? 'At cutoff'
      : latest ? (lag ? 'Seen just after cutoff' : 'PyPI') : 'Unavailable'),
    metricCard(listedCount ? 'Versions on PyPI' : 'Total releases',
      aggregateCount ? count(features.releases_total) : listedCount ? count(pkg.release_count) : null,
      aggregateCount ? 'Validated' : listedCount ? (lag ? 'Seen just after cutoff' : 'PyPI listing') : 'Unavailable'),
    measured(features.release_count_12m)
      ? metricCard('Releases · 12 months', count(features.release_count_12m), 'Before cutoff')
      : metricCard('Dated versions', measured(observed?.dated_versions_observed) ? count(observed.dated_versions_observed) : null,
        observed ? 'PyPI upload dates' : 'Unavailable')
  );
  const anyMetric = [...metrics.querySelectorAll('.metric-value')].some((value) => value.textContent !== '—');
  const grid = node('div', null, 'dashboard-grid dashboard-overview');
  const activity = dashboardCard(observed?.coverage_status === 'partial' ? 'Observed release activity' : 'Release activity');
  activity.append(releaseChart(job, 'overview'), openSection('activity'));
  const maintenance = dashboardCard('Maintenance details');
  maintenance.append(row('Result type', verdict(job).kind), row('Official notices', officialNotice(job)), openSection('maintenance'));

  const availability = dashboardCard('Data availability');
  availability.append(coverageChart(job), openSection('sources'));
  const repository = repositorySeries(job);
  if (repository) {
    const commits = repository.groups.commits?.count;
    availability.append(node('p', (measured(commits) ? count(commits) + ' GitHub commits' : 'GitHub activity')
      + ' · context only, not used by the model', 'muted'));
  }
  const insights = dashboardCard('AI Insights');
  const summary = node('p', null, 'muted');
  summary.id = 'overview-research-status';
  const insightChart = node('div');
  insightChart.id = 'overview-research-chart';
  insights.append(insightChart, summary);
  if (researchSupported(job)) insights.append(openSection('insights'));
  grid.append(activity, maintenance, availability, insights);
  overview.replaceChildren(verdictCard(job), ...(anyMetric ? [metrics] : []), grid);
}

function sourceStatus(job) {
  const { report } = job;
  const metadata = Boolean(job.package || report.sources.some((source) => source.source === 'pypi_json'));
  const github = report.sources.some((source) => source.source === 'github_rest');
  const availability = report.coverage.find((item) => item.coverage_id === 'core-releases');
  const observed = releaseSeries(job);
  const inventory = observed?.coverage_status === 'partial' ? 'partial'
    : availability?.status === 'complete' ? 'ok' : availability?.status === 'partial' ? 'partial' : 'missing';
  const measurements = RELEASE_METRICS.some(([key]) => measured(job.features?.[key]));
  return [
    ['PyPI metadata', metadata ? 'Observed' : 'Unavailable', metadata ? 'ok' : 'missing'],
    ['Linked repository', report.mapping ? 'Verified mapping' : github ? 'GitHub observed · mapping unverified' : 'Unverified',
      report.mapping ? 'ok' : github ? 'partial' : 'missing'],
    ['Release observations', observed ? 'Available' : 'Unavailable', observed ? 'ok' : 'missing'],
    ['Release inventory', observed?.coverage_status === 'partial' ? 'Incomplete' : coverageLabel(availability?.status), inventory],
    ['Verified release measurements', measurements ? 'Available' : 'Unavailable', measurements ? 'ok' : 'missing'],
  ];
}

const sourceStatusRows = (job) => sourceStatus(job).map(([label, value]) => row(label, value));

// Ring of equal segments, one per data check, coloured by state; the list repeats each state as icon + text.
function coverageChart(job) {
  const items = sourceStatus(job);
  const ok = items.filter(([, , state]) => state === 'ok').length;
  const wrap = node('div', null, 'coverage-chart');
  const ring = svgEl('svg', { viewBox: '0 0 80 80', role: 'img', class: 'coverage-ring' });
  ring.append(svgEl('title', {}, ok + ' of ' + items.length + ' data checks available'));
  const radius = 32;
  const circumference = 2 * Math.PI * radius;
  const segment = circumference / items.length;
  items.forEach(([label, value, state], index) => {
    const arc = svgEl('circle', { cx: 40, cy: 40, r: radius, class: 'coverage-seg ' + state, transform: 'rotate(-90 40 40)',
      'stroke-dasharray': (segment - 3).toFixed(2) + ' ' + (circumference - segment + 3).toFixed(2),
      'stroke-dashoffset': (-index * segment).toFixed(2) });
    arc.append(svgEl('title', {}, label + ': ' + value));
    ring.append(arc);
  });
  ring.append(svgEl('text', { x: 40, y: 45, 'text-anchor': 'middle', class: 'coverage-count' }, ok + '/' + items.length));
  const list = node('ul', null, 'state-list');
  for (const [label, value, state] of items) {
    const item = node('li', null, 'state-item ' + state);
    item.append(stateIcon(state), node('span', label), node('strong', value));
    list.append(item);
  }
  wrap.append(ring, list);
  return wrap;
}

const REPOSITORY_GROUPS = {
  commits: ['Commits collected', 'Commit'], contributors: ['Contributors observed', 'Contributor'],
  issues: ['Issues collected', 'Issue'], pull_requests: ['Pull requests collected', 'Pull request'],
  releases: ['GitHub releases collected', 'GitHub release'],
};

function repositorySeries(job) {
  const series = job.visualization?.repository_activity;
  return series?.status === 'available' && series.scope === 'repository'
    && series.repository_id === job.report.mapping?.repo_id && series.cutoff_at === job.report.cutoff_at ? series : null;
}

function renderRepositoryObservations(card, series) {
  card.append(node('p', 'Records collected in this analysis · may include other components of the repository.', 'muted'));
  const values = Object.entries(REPOSITORY_GROUPS).map(([group, [label]]) => {
    const item = series.groups[group];
    const partial = item?.collection_status === 'failed' || item?.collection_status === 'partial' || item?.records_incomplete;
    return { label: label + (partial ? ' (partial)' : ''), value: item?.count };
  });
  card.append(renderBars(values, '— = not collected or unavailable.'));
  if (series.monthly_commits?.some((point) => measured(point.count))) {
    card.append(node('h4', 'Commit activity in collected records'),
      renderMonthlyChart({ ...series, monthly_counts: series.monthly_commits }, 'repository', true));
  }
  const states = node('div', null, 'dashboard-grid');
  const stateLabels = { open: 'Open', closed: 'Closed', merged: 'Merged', unknown: 'Merge status unknown' };
  for (const [group, title] of [['issues', 'Collected issues by state'], ['pull_requests', 'Collected pull requests by state']]) {
    const values = Object.entries(series.groups[group]?.states || {})
      .filter(([, value]) => measured(value)).map(([key, value]) => ({ label: stateLabels[key] || human(key), value }));
    if (!values.length) continue;
    const section = node('section');
    section.append(node('h4', title), renderBars(values, 'States at observation time.'));
    states.append(section);
  }
  if (states.childElementCount) card.append(states);
  if (series.recent_activity?.length) {
    const list = node('ul', null, 'release-timeline');
    for (const item of series.recent_activity) {
      const label = REPOSITORY_GROUPS[item.group]?.[1] || 'Repository observation';
      const entry = node('li');
      const time = node('time', shortDate(item.at));
      time.dateTime = item.at;
      entry.append(link(item.url, item.title ? label + ' · ' + item.title : label), time);
      list.append(entry);
    }
    card.append(node('h4', 'Recent repository observations'), list);
  }
}

function releaseChart(job, location) {
  const series = releaseSeries(job);
  if (series?.monthly_counts?.length && (series.coverage_status === 'partial'
      || series.monthly_counts.some((point) => measured(point.count)))) return renderMonthlyChart(series, location);
  const features = job.features || {};
  const windows = RELEASE_METRICS.slice(3).map(([key, label]) => ({ label, value: features[key] }));
  const [recent, six, year] = windows.map(({ value }) => value);
  if ([recent, six, year].every(measured) && recent <= six && six <= year) {
    return renderBars([
      { label: 'Previous 6–12 months', value: year - six },
      { label: 'Previous 3–6 months', value: six - recent },
      { label: 'Last 0–3 months', value: recent },
    ], 'Release counts in unequal periods ending at the analysis date (cutoff).');
  }
  if (windows.some(({ value }) => measured(value))) {
    return renderBars(windows, 'Release counts in overlapping windows ending at the analysis date (cutoff).');
  }
  return node('p', 'No release activity is available for this analysis date.', 'empty-message');
}

function renderBars(values, description) {
  const chart = node('figure', null, 'bar-chart');
  const peak = Math.max(1, ...values.map(({ value }) => measured(value) ? value : 0));
  for (const { label, value } of values) {
    const item = node('div', null, 'bar-row');
    const track = node('div', null, measured(value) ? 'bar-track' : 'bar-track unknown');
    if (measured(value)) {
      const bar = node('div', null, 'bar-fill');
      bar.style.width = (value / peak) * 100 + '%';
      track.append(bar);
    }
    track.setAttribute('aria-hidden', 'true');
    item.title = label + ': ' + (measured(value) ? count(value) : 'unknown');
    item.append(node('span', label), track, node('strong', measured(value) ? count(value) : '—'));
    chart.append(item);
  }
  chart.append(node('figcaption', description));
  return chart;
}

// SVG text scales with the chart width. Keep labels near 12 CSS px whatever the container size:
// wide charts no longer get oversized text; narrow charts keep a minimum width and scroll (styles.css).
const chartText = typeof ResizeObserver === 'function' ? new ResizeObserver((items) => {
  for (const { target } of items) {
    const width = target.getBoundingClientRect().width;
    // 13 user units is the most the fixed label rows (14 units apart) can hold without overlap.
    if (width > 0) target.style.fontSize = Math.min(13, Math.max(6, 12 * 480 / width)).toFixed(1) + 'px';
  }
}) : null;

function chartAxes(title, description, maximum, axisTitle) {
  const svg = svgEl('svg', { viewBox: '0 0 480 168', role: 'img', class: 'data-chart' });
  chartText?.observe(svg);
  svg.append(svgEl('title', {}, title), svgEl('desc', {}, description));
  if (axisTitle) {
    // Horizontal y-axis title above the top gridline: readable and never collides with tick labels.
    svg.append(svgEl('text', { x: 0, y: 9, 'text-anchor': 'start', class: 'chart-axis-title' }, axisTitle));
  }
  const peak = Math.max(1, maximum);
  const step = Math.max(1, Math.ceil(peak / 4));
  const limit = step * Math.ceil(peak / step);
  const y = (value) => 132 - 112 * value / limit;
  for (let tick = 0; tick <= limit; tick += step) {
    svg.append(svgEl('line', { x1: 38, x2: 469, y1: y(tick), y2: y(tick), class: 'chart-grid' }),
      svgEl('text', { x: 33, y: y(tick) + 4, 'text-anchor': 'end' }, count(tick)));
  }
  return { svg, y };
}

function chartValues(labels, points) {
  const details = disclosure('View chart values', 'chart-values');
  const table = node('table');
  const headings = node('tr');
  for (const label of labels) {
    const cell = node('th', label);
    cell.scope = 'col';
    headings.append(cell);
  }
  const head = node('thead');
  head.append(headings);
  const body = node('tbody');
  for (const point of points) {
    const entry = node('tr');
    for (const value of point) entry.append(node('td', value));
    body.append(entry);
  }
  table.append(head, body);
  details.append(table);
  return details;
}

function renderMonthlyChart(series, location, repository = false) {
  const entries = series.monthly_counts;
  const chart = node('figure', null, 'chart-figure monthly-chart');
  const partial = series.coverage_status === 'partial';
  const summary = repository ? 'Collected commits grouped by UTC calendar month.'
    : 'Versions by first available upload, grouped by UTC calendar month.';
  const title = repository ? 'Commit activity in collected records' : partial ? 'Observed monthly releases' : 'Monthly releases';
  const { svg, y } = chartAxes(title, summary, Math.max(...entries.map((point) => point.count ?? 0)),
    repository ? 'Commits per month' : 'Releases per month');
  // Thin month labels on long series so they never overlap: every 1, 2, 3 or 6 months.
  const labelEvery = entries.length > 36 ? 6 : entries.length > 18 ? 3 : entries.length > 12 ? 2 : 1;
  const patternId = 'partial-month-' + location;
  const defs = svgEl('defs');
  const pattern = svgEl('pattern', { id: patternId, width: 6, height: 6, patternUnits: 'userSpaceOnUse' });
  pattern.append(svgEl('rect', { width: 6, height: 6, class: 'partial-background' }),
    svgEl('path', { d: 'M0 6 6 0M-1 1 1-1M5 7 7 5', class: 'partial-stripe' }));
  defs.append(pattern);
  svg.append(defs);
  const span = 428 / entries.length;
  entries.forEach((entry, index) => {
    const x = 39 + (index + 0.5) * span;
    const known = measured(entry.count);
    const label = calendarMonth(entry.month) + ' · ' + (known ? count(entry.count) + (repository ? ' commits' : ' releases') : 'Not enough data')
      + (entry.partial_month ? ' · Incomplete month' : '');
    // Zero = a solid baseline dash (a measured "no releases"); unknown = a "?" marker with no bar.
    const half = Math.min(7, span * 0.4);
    let shape;
    if (known && entry.count > 0) {
      shape = svgEl('rect', { x: x - span * 0.29, y: y(entry.count), width: span * 0.58,
        height: y(0) - y(entry.count), rx: 2, class: entry.partial_month ? '' : 'chart-bar',
        fill: entry.partial_month ? 'url(#' + patternId + ')' : 'currentColor' });
    } else if (known) {
      shape = svgEl('line', { x1: x - half, x2: x + half, y1: 131, y2: 131,
        class: 'chart-zero' + (entry.partial_month ? ' chart-partial-zero' : '') });
    } else {
      shape = svgEl('g', { class: 'chart-unknown' });
      shape.append(svgEl('line', { x1: x - half, x2: x + half, y1: 131, y2: 131 }),
        svgEl('text', { x, y: 125, 'text-anchor': 'middle', class: 'chart-unknown-mark' }, '?'));
    }
    shape.append(svgEl('title', {}, label));
    svg.append(shape);
    const [month, year] = calendarMonth(entry.month).split(' ');
    const monthIndex = Number(entry.month.slice(5, 7)) - 1;
    if (monthIndex % labelEvery === 0) svg.append(svgEl('text', { x, y: 149, 'text-anchor': 'middle' }, month));
    if (index === 0 || entry.month.endsWith('-01')) {
      svg.append(svgEl('text', { x, y: 163, 'text-anchor': 'middle' }, year));
    }
  });
  const caption = node('figcaption', (repository ? 'GitHub observed ' : 'Monthly version counts · PyPI observed ')
    + shortDate(series.observed_at));
  const legend = node('div', null, 'chart-legend');
  legend.append(node('span', 'Observed', 'legend-observed'));
  if (entries.some((entry) => entry.count === 0)) legend.append(node('span', repository ? 'No commits (0)' : 'No releases (0)', 'legend-zero'));
  if (entries.some((entry) => entry.partial_month)) legend.append(node('span', 'Incomplete month', 'legend-partial'));
  if (entries.some((entry) => !measured(entry.count))) legend.append(node('span', 'Not enough data (unknown, not zero)', 'legend-unknown'));
  chart.append(svg, legend, caption);
  if (partial) chart.append(node('p', 'Some release information is missing. Counts describe the available observations and may underestimate actual release activity. Months marked as not enough data have no confirmed count.', 'muted'));
  if (repository) chart.append(node('p', 'Months with no retained commit records have an unknown count.', 'muted'));
  chart.append(chartValues(['Month (UTC)', repository ? 'Collected commits' : partial ? 'Observed releases' : 'Releases', 'Coverage'], entries.map((entry) => [
    calendarMonth(entry.month, 'long'), measured(entry.count) ? count(entry.count) : '—',
    !measured(entry.count) ? 'Not enough data' : entry.partial_month ? 'Incomplete month' : partial ? 'Observed records' : repository ? 'Collected records' : 'Observed month',
  ])));
  return chart;
}

function renderCumulativeChart(series) {
  const values = series.cumulative_counts || [];
  if (!values.length) return node('p', 'No dated versions appear in the retained inventory.', 'empty-message');
  const chart = node('figure', null, 'chart-figure');
  const last = values.at(-1);
  const { svg, y } = chartAxes('Observed release history', 'Cumulative observed version counts by year.', last.count, 'Total releases');
  const firstYear = Number(values[0].period.slice(-4));
  const lastYear = Number(last.period.slice(-4));
  const x = (value) => firstYear === lastYear ? 253 : 48 + 410 * (Number(value.period.slice(-4)) - firstYear) / (lastYear - firstYear);
  const path = values.map((entry, index) => index === 0 ? 'M ' + x(entry) + ' ' + y(entry.count)
    : 'H ' + x(entry) + ' V ' + y(entry.count)).join(' ');
  if (series.coverage_status !== 'partial') svg.append(svgEl('path', { d: path, class: 'chart-line' }));
  const labelEvery = Math.max(1, Math.ceil((lastYear - firstYear) / 5));
  const labels = new Set([firstYear, lastYear]);
  for (let year = firstYear + labelEvery; year < lastYear - labelEvery / 2; year += labelEvery) labels.add(year);
  for (const year of labels) {
    const label = year === firstYear ? values[0].period : String(year);
    svg.append(svgEl('text', { x: x({ period: String(year) }), y: 151, 'text-anchor': 'middle' }, label));
  }
  for (const entry of values) {
    const dot = svgEl('circle', { cx: x(entry), cy: y(entry.count), r: 3.5, class: 'chart-point' });
    dot.append(svgEl('title', {}, entry.period + ' · ' + count(entry.count) + ' releases'));
    svg.append(dot);
  }
  chart.append(svg, node('figcaption', 'Retained PyPI inventory observed ' + shortDate(series.observed_at) + '.'
    + (series.coverage_status === 'partial' ? ' Points show cumulative observations. Years without a point have too little data to show a count.' : '')),
    chartValues(['Period', 'Cumulative releases'], values.map((entry) => [entry.period, count(entry.count)])));
  return chart;
}

function renderActivity(job) {
  const target = $('package-activity');
  const features = job.features || {};
  const series = releaseSeries(job);
  const activity = dashboardCard('PyPI release activity');
  activity.append(releaseChart(job, 'activity'));
  target.replaceChildren(activity);
  if (series) {
    const history = dashboardCard('Cumulative observed releases');
    history.append(renderCumulativeChart(series), ...(series.limitations || []).map((value) => node('p', value, 'muted')));
    const timeline = dashboardCard('Recent observed versions');
    const entries = series.recent_releases || [];
    function releaseList(rows) {
      const list = node('ol', null, 'release-timeline');
      for (const entry of rows) {
        const item = node('li');
        const time = node('time', shortDate(entry.uploaded_at));
        time.dateTime = entry.uploaded_at;
        item.append(node('strong', entry.version), time);
        list.append(item);
      }
      return list;
    }
    timeline.append(node('p', 'Earliest available upload date for each version.', 'muted'));
    timeline.append(entries.length ? releaseList(entries.slice(0, 7)) : node('p', 'No dated versions retained.', 'empty-message'));
    if (entries.length > 7) {
      const more = disclosure('Show more versions');
      more.append(releaseList(entries.slice(7)));
      timeline.append(more);
    }
    const grid = node('div', null, 'dashboard-grid');
    grid.append(history, timeline);
    target.append(grid);
  } else {
    activity.append(node('p', 'A dated release inventory is unavailable for this analysis date.', 'muted'));
  }

  const validated = dashboardCard('Model inputs: release measurements');
  const facts = featureTiles(features, RELEASE_METRICS);
  validated.append(node('p', 'The only 6 inputs the model uses, measured at the cutoff.', 'muted'),
    facts.childElementCount ? facts : node('p', 'Unavailable for this analysis date.', 'empty-message'));
  target.append(validated);

  const repository = dashboardCard('GitHub repository activity');
  repository.append(node('p', 'Repository context — not used by the model.', 'pill'));
  const repositoryData = repositorySeries(job);
  if (repositoryData) renderRepositoryObservations(repository, repositoryData);
  else repository.append(node('p', 'No GitHub activity observations for this analysis date.', 'muted'));
  const verified = node('section');
  if (!REPOSITORY_METRICS.some(([key]) => measured(features[key]))) {
    verified.append(node('p', 'Verified repository measurements: unavailable for this analysis date.', 'muted'));
  } else {
    verified.append(node('h4', 'Verified repository measurements'), node('p', 'These measurements describe the linked repository.', 'muted'));
    if (measured(features.contributor_count_12m)) {
      verified.append(row('Contributors in the last 12 months', count(features.contributor_count_12m)));
    }
    for (const [fields, summary] of [
      [REPOSITORY_METRICS.slice(0, 3), 'Commit counts in overlapping windows.'],
      [REPOSITORY_METRICS.slice(4, 6), 'Issue events in the last 12 months.'],
      [REPOSITORY_METRICS.slice(6, 8), 'Pull request events in the last 12 months.'],
    ]) {
      const values = fields.map(([key, label]) => ({ label, value: features[key] }));
      if (values.some(({ value }) => measured(value))) verified.append(renderBars(values, summary));
    }
  }
  repository.append(verified);
  target.append(repository);
}

const MISSING_REASONS = {
  not_in_source: 'The source does not provide this information.',
  not_collected: 'This information was not collected.',
  unavailable: 'This information is currently unavailable.',
  parse_error: 'Some source data could not be read or validated.',
  not_applicable: 'This measurement does not apply to the package.',
  ambiguous: 'The available information is conflicting or unclear.',
  historical_unavailable: 'This measurement cannot be verified for the analysis date.',
};

const missingReason = (code) => Object.hasOwn(MISSING_REASONS, code) ? MISSING_REASONS[code]
  : code ? 'See technical details for the recorded reason.' : '—';

const coverageLabel = (status) => ({
  complete: 'Available', partial: 'Partial', unavailable: 'Unavailable', not_requested: 'Not requested',
})[status] || 'Unknown';

function renderDataQuality(job) {
  const section = $('data-quality');
  section.replaceChildren(node('h3', 'Data collected'), ...sourceStatusRows(job));
  const series = releaseSeries(job);
  if (series) {
    for (const [label, value] of [
      ['PyPI versions listed', series.versions_listed], ['Dated versions observed', series.dated_versions_observed],
      ['Versions without usable dates', series.versions_without_usable_dates],
    ]) {
      if (measured(value)) section.append(row(label, count(value)));
    }
    if (series.issues?.length || series.limitations?.length) {
      const inventory = disclosure('Inventory limitations');
      const issueLabels = {
        version_without_dated_files: 'Some listed versions have no usable dated distribution files.',
        invalid_file_upload_timestamp: 'Some distribution upload timestamps could not be validated.',
      };
      for (const issue of series.issues || []) {
        if (issueLabels[issue]) inventory.append(node('p', issueLabels[issue]));
      }
      for (const message of series.limitations || []) inventory.append(node('p', message, 'muted'));
      if (series.issues?.length) {
        const technical = disclosure('Issue codes');
        technical.append(node('code', series.issues.join(', ')));
        inventory.append(technical);
      }
      section.append(inventory);
    }
  }
  const columns = ['Measurement', 'Availability', 'History', 'Measurement records', 'Limitation'];
  const table = node('table', null, 'coverage-matrix');
  const head = node('thead');
  const header = node('tr');
  for (const label of columns) {
    const cell = node('th', label);
    cell.scope = 'col';
    header.append(cell);
  }
  head.append(header);
  const body = node('tbody');
  for (const [key, label] of [['releases', 'Release history'], ['commits', 'Commits'], ['contributors', 'Contributors'],
    ['issues', 'Issues'], ['pull_requests', 'Pull requests']]) {
    const item = report.coverage.find((coverage) => coverage.coverage_id === 'core-' + key);
    const reason = missingReason(item?.missing_reason);
    const history = item?.historical_validity === 'verified' ? 'Verified'
      : item?.historical_validity === 'unverified' ? 'Unverified' : '—';
    const rowEl = node('tr');
    const title = node('th', label);
    title.scope = 'row';
    rowEl.append(title);
    [coverageLabel(item?.status), history, ['complete', 'partial'].includes(item?.status) && measured(item.records_observed)
      ? count(item.records_observed) : '—', reason]
      .forEach((value, index) => {
        const cell = node('td', value);
        cell.dataset.label = columns[index + 1];
        rowEl.append(cell);
      });
    body.append(rowEl);
  }
  table.append(head, body);
  section.append(node('h4', 'Measurements available'),
    node('p', 'Data can be collected without enough coverage to calculate a measurement. Record counts here refer to measurement records.', 'muted'), table);
}

const TOPIC_SHORT = {
  maintenance_lifecycle: 'Maintenance', functional_trend_demand: 'Features & adoption', alternatives_migration: 'Alternatives',
};

const topicSourceBars = (routing) => renderBars(Object.keys(SPECIALISTS).map((kind) => {
  const decision = routing?.find((item) => item.agent_kind === kind);
  return { label: TOPIC_SHORT[kind], value: decision ? (decision.should_run ? decision.selected_source_count ?? null : 0) : null };
}), 'Sources ready for AI analysis, by topic.');

function topicFindingBars(result, grounded) {
  return renderBars(Object.keys(SPECIALISTS).map((kind) => {
    const specialist = result.specialists?.find((item) => item.agent_kind === kind);
    return { label: TOPIC_SHORT[kind], value: specialist ? (grounded.get(specialist) || []).length : null };
  }), 'Findings with supporting sources, by topic.');
}

// Evidence timing relative to the cutoff: ok = available by then, partial = after it, missing = not verifiable.
const timingState = (receipt, historical) => receipt.temporal_state === 'after_cutoff' ? 'partial'
  : historical && receipt.temporal_state ? 'missing' : 'ok';

function readiness(decision) {
  if (decision?.should_run) return 'Ready for AI analysis';
  if (decision?.reason_code === 'no_relevant_evidence') return 'No relevant sources collected for this topic';
  if (decision?.reason_code === 'no_usable_text') return 'Not enough source information';
  return 'Available analysis topics could not be determined';
}

function renderResearchPreview(preview, running) {
  const container = $('research-preview');
  container.replaceChildren();
  if (!Array.isArray(preview?.routing)) {
    container.append(node('p', 'Available analysis topics could not be determined.', 'muted'));
    return;
  }
  const chips = node('div', null, 'topic-chips');
  for (const [kind, name] of Object.entries(SPECIALISTS)) {
    const decision = preview.routing.find((item) => item.agent_kind === kind);
    const status = preview.provider_configured === false ? 'AI analysis unavailable'
      : running && decision?.should_run ? 'Selected for analysis' : readiness(decision);
    const state = preview.provider_configured === false ? 'missing' : decision?.should_run ? 'ok' : 'missing';
    const chip = node('span', null, 'topic-chip state-item ' + state);
    chip.title = name + ': ' + status;
    chip.append(stateIcon(state), node('span', TOPIC_SHORT[kind]));
    chips.append(chip);
  }
  container.append(chips, topicSourceBars(preview.routing));
}

function specialistStatus(specialist, routing, execution, findings, calls) {
  const call = calls.find((item) => item.request_ref === specialist.request_id && !item.success);
  const code = call?.error_code || execution?.error_code || specialist.error_code;
  const status = execution?.status || specialist.status;
  if (!findings.length && ['missing_llm_provider', 'agent_provider_unavailable'].includes(code)) {
    return { kind: 'skipped', label: 'AI analysis unavailable', message: aiExplanation(code) };
  }
  if (routing?.should_run === false || status === 'skipped' || (!findings.length
      && ['no_usable_text', 'no_relevant_evidence', 'insufficient_evidence'].includes(code))) {
    return { kind: 'skipped', label: 'Not analyzed', message: aiExplanation(routing?.reason_code) || aiExplanation(code) };
  }
  if (findings.length) {
    const limited = status !== 'complete';
    return { kind: 'findings', label: limited ? 'Findings with limitations' : 'Findings available',
      message: limited ? aiExplanation(code) || 'Some results were unavailable for this topic.' : null };
  }
  if (status === 'failed' || (call && !call.success)) {
    return { kind: 'errors', label: 'Analysis error', message: aiExplanation(code) || 'This topic could not be analyzed.' };
  }
  return { kind: 'empty', label: 'Finished without supported findings',
    message: AI_ERRORS.no_grounded_findings };
}

const EVIDENCE_LABELS = {
  release: 'Release notes', issue: 'GitHub issue', pull_request: 'Pull request', commit: 'Commit',
  pypi: 'PyPI description', repository: 'Repository description', external: 'External source',
};

function groundedFindings(research) {
  const findings = new Map();
  for (const specialist of research.specialists || []) {
    const items = [];
    const seen = new Set();
    for (const insight of specialist.insights || []) {
      const citations = (research.grounding || []).filter((receipt) => receipt.insight_id === insight.insight_id
        && receipt.agent_kind === specialist.agent_kind && receipt.request_id === specialist.request_id
        && insight.source_refs.includes(receipt.source_ref) && receipt.supporting_quote);
      if (!citations.length || seen.has(insight.insight_id)) continue;
      seen.add(insight.insight_id);
      const sources = research.sources || [];
      const evidence = citations.map((receipt) => ({
        receipt,
        source: sources.find((item) => item.source_id === receipt.source_ref && item.agent_kind === specialist.agent_kind)
          || sources.find((item) => item.source_id === receipt.source_ref && !item.agent_kind),
      }));
      items.push({ insight, evidence });
    }
    findings.set(specialist, items);
  }
  return findings;
}

function evidenceText(text, evidence) {
  for (const { receipt, source } of evidence) {
    const label = EVIDENCE_LABELS[source?.native_record_type];
    if (label && receipt.source_ref) {
      text = text.replaceAll(receipt.source_ref, (match, index, value) => {
        const identifier = /[\w:#-]/;
        const embedded = identifier.test(value[index - 1] || '') || identifier.test(value[index + match.length] || '');
        return embedded ? match : 'the ' + (label.startsWith('GitHub') || label.startsWith('PyPI') ? label : label.toLowerCase());
      });
    }
  }
  return text;
}

function evidenceWarnings(evidence, historical) {
  const tests = [
    [({ source }) => source?.context_scope === 'repository',
      'These sources may cover other packages in the repository.', 'Some sources may cover other packages in the repository.'],
    [({ receipt }) => receipt.temporal_state === 'after_cutoff',
      'Collected after the analysis date and shown for context only.', 'Some observations were collected after the analysis date and are shown for context only.'],
  ];
  if (historical) tests.push(
    [({ receipt }) => receipt.temporal_state === 'as_of_not_independently_verified',
      'We cannot confirm that this information was available on the selected analysis date.',
      'We cannot confirm that all sources were available on the selected analysis date.'],
    [({ receipt }) => receipt.temporal_state === 'unknown_availability',
      'The original availability date could not be established.', 'Some sources have no established availability date.'],
  );
  return tests.flatMap(([test, common, mixed]) => evidence.every(test) ? [common] : evidence.some(test) ? [mixed] : []);
}

function appendFindings(panel, items, historical) {
  for (const { insight, evidence } of items) {
    const finding = node('div', null, 'research-finding');
    finding.append(node('p', evidenceText(insight.statement, evidence), 'finding-statement'));
    const tags = node('div', null, 'finding-tags');
    for (const label of new Set(evidence.map(({ source }) => EVIDENCE_LABELS[source?.native_record_type]).filter(Boolean))) {
      tags.append(pill(label, 'neutral'));
    }
    const states = new Set(evidence.map(({ receipt }) => timingState(receipt, historical)));
    if (states.has('partial')) tags.append(pill('After cutoff', 'warning'));
    if (states.has('missing')) tags.append(pill('Date unverified', 'neutral'));
    if (evidence.some(({ source }) => source?.context_scope === 'repository')) tags.append(pill('Repository-wide', 'neutral'));
    if (tags.childElementCount) finding.append(tags);
    const details = disclosure('Evidence (' + evidence.length + ')');
    if (insight.limitation) details.append(node('p', evidenceText(insight.limitation, evidence), 'muted'));
    const warnings = evidenceWarnings(evidence, historical);
    if (warnings.length) details.append(node('p', warnings.join(' '), 'finding-qualifier'));
    for (const { receipt, source } of evidence) {
      const item = node('div', null, 'research-receipt');
      renderCitation(item, receipt, source);
      details.append(item);
    }
    finding.append(details);
    panel.append(finding);
  }
}

function renderMaintenanceInsights(entry, grounded) {
  const panel = $('maintenance-insights');
  panel.replaceChildren(node('h3', 'AI maintenance insights'));
  const kind = 'maintenance_lifecycle';
  const state = entry.research;
  const preview = entry.job.research_preview;
  const result = state.phase === 'complete' ? state.result : null;
  const specialist = result?.specialists?.find((item) => item.agent_kind === kind);
  const decision = (result?.routing || preview?.routing)?.find((item) => item.agent_kind === kind);
  if (specialist) {
    const { items, status } = researchTopic(result, specialist, grounded);
    panel.append(pill(status.label, items.length ? 'accent' : 'neutral'));
    if (status.message) panel.append(node('p', status.message, 'muted'));
    if (items.length) {
      appendFindings(panel, items.slice(0, 3), isHistorical(entry));
    }
  } else {
    let message = 'Maintenance research has not been requested. Open AI Insights to get started.';
    if (!researchSupported(entry.job)) {
      message = AI_UNSUPPORTED;
    } else if (!preview || preview.provider_configured === false || result?.overall_status === 'unavailable') {
      message = preview ? researchMessage(entry, 0) || AI_ERRORS.missing_llm_provider
        : 'AI analysis is unavailable for this report.';
    } else if (decision?.should_run === false) {
      message = aiExplanation(decision.reason_code) || 'There is too little relevant evidence to analyze maintenance.';
    } else if (result || state.phase !== 'idle') {
      message = researchMessage(entry, 0) || 'No maintenance finding with supporting evidence was produced.';
    }
    panel.append(node('p', message, 'muted'));
  }
  if (researchSupported(entry.job)) panel.append(openSection('insights'));
}

function renderCitation(finding, receipt, source) {
  const scopes = { package: 'Package-level source', repository: 'Repository-level source', external: 'External context' };
  const temporalStates = {
    after_cutoff: 'Collected after the analysis date. Shown for context only.',
    unknown_availability: 'The original availability date could not be established.',
    as_of_not_independently_verified: 'We cannot confirm that this information was available on the selected analysis date.',
  };
  finding.append(node('blockquote', receipt.supporting_quote, 'research-quote'));
  for (const url of [source?.source_url, receipt.source_url, source?.provenance_url]) {
    const citation = link(url, EVIDENCE_LABELS[source?.native_record_type] || 'Supporting source');
    if (citation.tagName === 'A') {
      finding.append(citation);
      break;
    }
  }
  const context = [
    source?.published_at && 'Published ' + date(source.published_at),
    scopes[source?.context_scope],
    source?.retrieved_at && 'Observed ' + date(source.retrieved_at),
    receipt.available_at && 'Available ' + date(receipt.available_at),
    temporalStates[receipt.temporal_state] || (receipt.temporal_state && 'Historical verification status unavailable'),
  ].filter(Boolean);
  if (context.length) finding.append(node('p', context.join(' · '), 'muted'));
  if (source?.context_scope === 'repository') {
    finding.append(node('p', 'This source may describe other components in the repository.', 'muted'));
  }
  if (receipt.temporal_state === 'after_cutoff') {
    finding.append(node('p', 'Current research context only — not used for the historical prediction.', 'muted'));
  }
  if (source?.text_truncated) finding.append(node('p', 'Only part of the source was included in the AI analysis.', 'muted'));
  const details = disclosure('Source details', 'research-source-details');
  for (const [label, value] of [
    ['Source reference', receipt.source_ref], ['Raw record IDs', source?.raw_record_ids?.join(', ')],
    ['Native record ID', source?.source_record_id], ['Source revision', source?.revision],
    ['Text field', source?.text_field], ['Field start offset', source?.text_start_offset],
    ['Excerpt truncated', source?.text_truncated == null ? null : source.text_truncated ? 'Yes' : 'No'],
    ['Available at', (source?.available_at || receipt.available_at) && date(source?.available_at || receipt.available_at)],
    ['Temporal state', receipt.temporal_state],
  ]) {
    if (value !== undefined && value !== null && value !== '') details.append(row(label, value));
  }
  const provenance = link(source?.provenance_url, 'Canonical observation URL');
  if (provenance.tagName === 'A') details.append(provenance);
  finding.append(details);
}

function researchTopic(research, specialist, grounded) {
  const kind = specialist.agent_kind;
  const route = research.routing?.find((item) => item.agent_kind === kind);
  const run = research.execution?.find((item) => item.agent_kind === kind);
  const items = grounded.get(specialist) || [];
  return { specialist, kind, run, items,
    status: specialistStatus(specialist, route, run, items, research.provider_diagnostics || []) };
}

function renderResearch(research, timings, grounded, historical) {
  const container = $('research-result');
  container.replaceChildren();
  const routes = research.routing || [];
  const specialists = research.specialists || [];
  const distinct = new Set([...grounded.values()].flat().map(({ insight }) => insight.statement.trim().replace(/\s+/g, ' ')));
  const calls = research.provider_diagnostics || [];
  const topics = specialists.map((specialist) => researchTopic(research, specialist, grounded));
  const totals = { findings: 0, empty: 0, errors: 0, skipped: 0 };
  for (const topic of topics) totals[topic.status.kind] += 1;
  const cited = new Set();
  const timing = { ok: 0, partial: 0, missing: 0 };
  for (const items of grounded.values()) {
    for (const { evidence } of items) {
      for (const { receipt } of evidence) {
        cited.add(receipt.source_ref);
        timing[timingState(receipt, historical)] += 1;
      }
    }
  }
  const kpis = node('div', null, 'kpi-grid');
  kpis.append(kpi('Findings', count(distinct.size)), kpi('Topics with findings', totals.findings + ' / ' + topics.length),
    kpi('Sources cited', count(cited.size)), kpi('Analysis time', duration(timings?.research_total_duration_ms)));
  const charts = node('div', null, 'ai-charts');
  const byTopic = node('section');
  byTopic.append(node('h4', 'Findings by topic'), topicFindingBars(research, grounded));
  const byTime = node('section');
  byTime.append(node('h4', 'Evidence vs. cutoff'), segmentChart([
    { label: 'Available by cutoff', value: timing.ok, state: 'ok' },
    { label: 'After cutoff · context only', value: timing.partial, state: 'partial' },
    { label: 'Date not verifiable', value: timing.missing, state: 'missing' },
  ], 'Cited evidence by availability'));
  charts.append(byTopic, byTime);
  container.append(kpis, charts);
  const more = disclosure('More details');
  const usefulGaps = new Set();
  const suggestedChecks = new Map();
  const summary = node('div', null, 'overview-facts');
  summary.append(
    row('Topics selected', count(routes.length ? routes.filter((item) => item.should_run).length : null)),
    row('Topics with findings', count(totals.findings)),
    row('Topics not analyzed', count(totals.skipped)),
    row('AI requests', count(research.provider_calls)),
    row('Research execution time', duration(timings?.research_total_duration_ms)),
  );
  if (timings?.research_queue_duration_ms != null) {
    summary.append(row('Queue time', duration(timings.research_queue_duration_ms)));
  }
  const diagnostics = disclosure('Execution details');
  diagnostics.append(summary);
  for (const call of calls) {
    const detail = disclosure(human(call.operation) + ' · ' + (call.success ? 'Completed' : 'Failed'));
    for (const [label, value] of [
      ['Duration', duration(call.duration_ms)], ['Response status', call.response_status],
      ['Incomplete reason', call.incomplete_reason], ['Reasoning tokens', call.reasoning_tokens],
      ['Output tokens', call.output_tokens], ['Error code', call.error_code], ['Parse status', call.parse_failure],
    ]) {
      if (value != null) detail.append(row(label, value));
    }
    diagnostics.append(detail);
  }

  const panels = node('div', null, 'research-panels research-topics');
  for (const { specialist, kind, run, items, status } of topics) {
    const name = SPECIALISTS[kind] || human(kind);
    const panel = node('article', null, 'research-specialist');
    const diagnostic = disclosure(name);
    diagnostic.append(row('Status', status.label));
    if (specialist.request_id) diagnostic.append(row('Request ID', specialist.request_id));
    if (run?.error_code || specialist.error_code) diagnostic.append(row('Error code', run?.error_code || specialist.error_code));
    diagnostics.append(diagnostic);
    const header = node('div', null, 'topic-header');
    const state = status.kind === 'findings' ? 'ok' : status.kind === 'errors' ? 'partial' : 'missing';
    header.append(stateIcon(state), node('h4', name), node('strong', count(items.length), 'topic-count'));
    header.className += ' state-item ' + state;
    panel.append(header);
    if (status.kind !== 'findings' || status.message) panel.append(pill(status.label, status.kind === 'errors' ? 'error' : 'neutral'));
    if (status.message && status.kind !== 'findings') panel.append(node('p', status.message, 'muted'));
    if (status.kind === 'findings' || status.kind === 'empty') {
      for (const gap of specialist.information_gaps || []) {
        if (gap.missing_information) usefulGaps.add(gap.missing_information);
      }
      for (const suggestion of specialist.enrichment_suggestions || []) {
        if (suggestion.objective) suggestedChecks.set(suggestion.objective, suggestion.rationale);
      }
    }
    appendFindings(panel, items, historical);
    panels.append(panel);
  }
  if (panels.childElementCount) container.append(panels);
  for (const [title, entries] of [
    ['What remains uncertain', [...usefulGaps].map((value) => [value, null])],
    ['Further investigation', [...suggestedChecks]],
  ]) {
    if (!entries.length) continue;
    const detail = disclosure(title);
    more.append(detail);
    const list = node('ul');
    for (const [label, reason] of entries) {
      const item = node('li', label);
      if (reason) item.append(node('p', reason, 'muted'));
      list.append(item);
    }
    detail.append(list);
  }
  more.append(diagnostics);
  if (research.limitations?.length) {
    const limitations = disclosure('Research limitations');
    const list = node('ul', null, 'limitations');
    for (const message of new Set(research.limitations)) list.append(node('li', message));
    limitations.append(list);
    more.append(limitations);
  }
  container.append(more);
  const download = node('button', 'Download research JSON', 'secondary');
  download.type = 'button';
  download.addEventListener('click', () => downloadJson(research, 'reposeer-' + research.analysis_run_id + '-research.json'));
  container.append(download);
}

function stopResearchPolling() {
  researchController?.abort();
  researchController = null;
  clearInterval(researchTimer);
  $('research-elapsed').hidden = true;
}

function researchMessage(entry, findingCount) {
  const { research: state } = entry;
  const preview = entry.job.research_preview;
  if (state.phase === 'complete' && state.result) {
    const result = state.result;
    if (['failed', 'unavailable'].includes(result.overall_status) && !findingCount) {
      const failures = [...new Set((result.provider_diagnostics || []).filter((call) => !call.success)
        .map((call) => aiExplanation(call.error_code)).filter(Boolean))];
      const reason = (failures.length === 1 && failures[0]) || aiExplanation(result.reason)
        || (result.overall_status === 'unavailable' ? AI_ERRORS.agent_provider_unavailable : 'AI analysis could not finish.');
      const configured = preview?.provider_configured !== false && result.reason !== 'missing_llm_provider';
      return reason + ' Your package report is still available.'
        + (configured ? ' Prepare a new package analysis for another attempt.' : '');
    }
    if (result.routing?.length && result.routing.every((item) => !item.should_run)) {
      return 'AI analysis was skipped because the report has too little relevant source information.';
    }
    if (findingCount) {
      return result.overall_status === 'complete' ? 'Findings with supporting sources are available.'
        : 'Some topics had limited results. Available findings are shown below.';
    }
    return AI_ERRORS.no_grounded_findings;
  }
  if (state.message) return state.message;
  return {
    submitting: 'Submitting AI analysis…',
    queued: 'AI analysis is waiting for a worker.',
    running: 'Analyzing available evidence…',
    reconnecting: 'Reconnecting to the existing AI analysis…',
    interrupted: apiMessage(state.error) + ' Reconnect to the existing analysis.',
    submit_interrupted: apiMessage(state.error) + ' Submit again to check or start the same analysis.',
    failed: apiMessage(state.error || 'research_failed') + ' Your package report is still available.',
    expired: 'This analysis session has expired. Prepare a new package analysis to request AI Insights.',
  }[state.phase] || (preview?.eligible_specialist_count === 0
    ? 'There is not enough relevant source information to request AI Insights.'
    : preview?.provider_configured === false ? AI_ERRORS.missing_llm_provider : '');
}

const researchSupported = (job) => ['orchestrator', 'replay'].includes(job.source) && Array.isArray(job.research_preview?.routing);
const AI_UNSUPPORTED = 'AI Insights are available for live analyses and the cached example, not for synthetic demo reports.';

function syncInsightsTab(job) {
  const tab = $('tab-insights');
  const supported = researchSupported(job);
  tab.hidden = !supported;
  if (!supported && tab.getAttribute('aria-selected') === 'true') selectTab($('tab-overview'));
}

function renderResearchWorkspace(entry) {
  const supported = researchSupported(entry.job);
  syncInsightsTab(entry.job);
  const state = entry.research;
  const preview = entry.job.research_preview;
  const active = ['submitting', 'queued', 'running', 'reconnecting'].includes(state.phase);
  const displayedResult = state.phase === 'complete' && state.result;
  const grounded = displayedResult ? groundedFindings(displayedResult) : new Map();
  $('research-preview').hidden = Boolean(displayedResult);
  if (!displayedResult && supported) renderResearchPreview(preview, active);
  else if (!supported) $('research-preview').replaceChildren();

  const button = $('research-start');
  button.hidden = !supported || ['complete', 'failed', 'expired'].includes(state.phase);
  button.disabled = !apiConnected || active || !preview?.eligible_specialist_count || preview?.provider_configured === false;
  button.textContent = state.phase === 'interrupted' ? 'Reconnect to analysis'
    : state.phase === 'submit_interrupted' ? 'Submit analysis again' : 'Generate insights';
  const terminalFailure = ['failed', 'unavailable'].includes(state.result?.overall_status);
  const providerMissing = preview?.provider_configured === false || state.result?.reason === 'missing_llm_provider';
  $('research-new').hidden = providerMissing || (!terminalFailure && !['failed', 'expired'].includes(state.phase));
  $('research-new').title = entry.request ? 'Restore the original package and analysis settings.'
    : 'Prepare this package using the currently selected settings.';
  const findingCount = [...grounded.values()].reduce((sum, items) => sum + items.length, 0);
  const message = supported ? researchMessage(entry, findingCount) : AI_UNSUPPORTED;
  const overviewStatus = $('overview-research-status');
  if (overviewStatus) overviewStatus.textContent = displayedResult && findingCount ? ''
    : message || 'Maintenance, features and alternatives from collected evidence.';
  const overviewChart = $('overview-research-chart');
  if (overviewChart) {
    overviewChart.replaceChildren(...(!supported ? [] : displayedResult ? [topicFindingBars(state.result, grounded)]
      : [topicSourceBars(preview?.routing)]));
  }
  const progress = $('research-progress');
  if (progress.textContent !== message) progress.textContent = message;

  clearInterval(researchTimer);
  const elapsed = $('research-elapsed');
  elapsed.hidden = !active || !state.startedAt;
  if (!elapsed.hidden) {
    const tick = () => { elapsed.textContent = 'Elapsed ' + duration(Date.now() - state.startedAt); };
    tick();
    researchTimer = setInterval(tick, 250);
  }
  if (displayedResult) renderResearch(state.result, state.timings, grounded, isHistorical(entry));
  else $('research-result').replaceChildren();
  renderMaintenanceInsights(entry, grounded);
}

function refreshResearch(entry) {
  if (activeEntry === entry) renderResearchWorkspace(entry);
}

function updateResearchJob(entry, job) {
  const state = entry.research;
  if (!job.id || job.parent_id !== entry.job.id || (state.id && state.id !== job.id)) {
    throw new Error('invalid_research_response');
  }
  state.id = job.id;
  if (state.phase !== job.status || !JOB_PENDING.includes(job.status)) {
    state.phase = JOB_PENDING.includes(job.status) || (job.status === 'complete' && job.research) ? job.status : 'failed';
    state.result = job.research;
    state.error = state.phase === 'failed' ? job.error || 'invalid_research_response' : null;
    state.message = null;
    state.timings = job.timings;
    refreshResearch(entry);
  }
}

async function pollResearch(entry) {
  const state = entry.research;
  if (activeEntry !== entry || !state.id) return;
  stopResearchPolling();
  const controller = new AbortController();
  researchController = controller;
  if (state.phase === 'interrupted') state.phase = 'reconnecting';
  refreshResearch(entry);
  try {
    while (activeEntry === entry && !controller.signal.aborted) {
      const job = await api(jobPath(state.id), { signal: controller.signal });
      if (activeEntry !== entry || controller.signal.aborted) return;
      updateResearchJob(entry, job);
      if (!JOB_PENDING.includes(state.phase)) return;
      await waitForPoll(controller.signal);
    }
  } catch (error) {
    if (controller.signal.aborted) return;
    showConnectionIssue(error);
    state.phase = error.message === 'job_not_found' ? 'expired'
      : transportError(error.message) || error.message === 'http_error' ? 'interrupted' : 'failed';
    state.error = error.message;
    refreshResearch(entry);
  } finally {
    if (researchController === controller) stopResearchPolling();
  }
}

$('research-start').addEventListener('click', async () => {
  const entry = activeEntry;
  if (!entry || $('research-start').disabled || $('research-start').hidden) return;
  if (entry.research.phase === 'interrupted') {
    await pollResearch(entry);
    return;
  }
  if (entry.research.id || !['idle', 'submit_interrupted'].includes(entry.research.phase)) return;
  entry.research = { phase: 'submitting', startedAt: Date.now() };
  refreshResearch(entry);
  try {
    // A confirmed child ID can be retained with its report even after a view switch.
    const job = await api(jobPath(entry.job.id) + '/research', {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}', signal: pageController.signal,
    });
    if (!sessionHistory.includes(entry)) return;
    updateResearchJob(entry, job);
  } catch (error) {
    if (pageController.signal.aborted) return;
    showConnectionIssue(error);
    const state = entry.research;
    state.error = error.message;
    if (['job_not_found', 'quick_analysis_required'].includes(error.message)) state.phase = 'expired';
    else if (error.message === 'analysis_queue_full') {
      state.phase = 'idle';
      state.message = apiMessage(error.message);
    } else if (transportError(error.message) || error.message === 'http_error') state.phase = 'submit_interrupted';
    else state.phase = 'failed';
    refreshResearch(entry);
    return;
  }
  if (JOB_PENDING.includes(entry.research.phase)) await pollResearch(entry);
});

$('research-new').addEventListener('click', () => {
  if (!activeEntry) return;
  restoreRequest(activeEntry);
  $('advanced-options').open = true;
  $('identifier').focus();
});

function offerQuickReconnect(message) {
  showAnalysisProgress(message, 'error');
  showWaitingTime(performance.now() - pendingQuick.startedAt);
}

async function submit(body, resume = null) {
  if (busy || !apiConnected || (pendingQuick && !resume)) return;
  const state = resume || { body, id: null, startedAt: performance.now() };
  const previous = activeEntry;
  lock(true);
  if (!resume) {
    stopResearchPolling();
    activeEntry = null;
    renderHistory();
    closeJsonDrawer();
    // Keep the previous report on screen, dimmed and inert, instead of returning to the landing page.
    if (previous && !$('report').hidden) markReportStale(true);
    else setWorkspace(false);
  }
  startTimer(state.startedAt);
  const target = body.request?.identifier || (body.source === 'replay' ? 'the cached example' : 'synthetic example');
  const expected = body.source === 'orchestrator' ? ' This usually takes 30–90 s.' : '';
  showAnalysisProgress(resume ? 'Reconnecting to the existing package analysis…'
    : 'Submitting analysis for ' + target + '…', 'busy');
  const controller = new AbortController();
  pollController = controller;
  try {
    let job;
    if (state.id) {
      job = await api(jobPath(state.id), { signal: controller.signal });
    } else {
      job = await api('/api/analyses', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body), signal: controller.signal,
      });
      if (typeof job.id !== 'string' || !job.id) throw new Error('invalid_api_response');
      state.id = job.id;
      pendingQuick = state;
    }
    while (true) {
      if (controller.signal.aborted) return;
      if (job.id !== state.id) throw new Error('invalid_api_response');
      if (!JOB_PENDING.includes(job.status)) break;
      showAnalysisProgress(job.status === 'queued' ? 'Queued · ' + target + '.' + expected
        : 'Analyzing ' + target + ' · Collecting PyPI and GitHub data.' + expected, 'busy');
      await waitForPoll(controller.signal);
      if (controller.signal.aborted) return;
      job = await api(jobPath(state.id), { signal: controller.signal });
    }
    if (job.status === 'failed') {
      pendingQuick = null;
      throw new Error(Object.hasOwn(API_MESSAGES, job.error) ? job.error : 'analysis_failed');
    }
    if (job.status !== 'complete' || !job.report?.package_id) throw new Error('invalid_api_response');
    pendingQuick = null;
    const waitingTime = stopTimer();
    const tag = job.source === 'mock' ? scenarioLabels.get(body.scenario) || human(body.scenario) : '';
    const entry = {
      job, tag, waitingTime, request: body.request, research: { phase: 'idle' },
      time: new Date().toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', second: '2-digit' }),
    };
    sessionHistory.unshift(entry);
    const evicted = sessionHistory.length > 8 ? sessionHistory.pop() : null;
    const name = job.source === 'mock' ? 'demo example' : job.report.package_id.replace(/^pypi:/, '');
    if (!activeEntry || activeEntry === evicted) {
      activateEntry(entry);
      const answer = verdict(job);
      announce('Report ready: ' + name + '. ' + answer.kind + ': ' + answer.headline);
      $('report-package').focus({ preventScroll: true });
      $('report').scrollIntoView({ behavior: scrollBehavior(), block: 'start' });
    } else {
      renderHistory();
      announce('Report ready: ' + name + '. Open it from Recent analyses.');
    }
    showQuickOutcome(activeEntry || entry);
  } catch (error) {
    if (controller.signal.aborted) return;
    stopTimer();
    showConnectionIssue(error);
    // Bring the previous report back if the new analysis did not produce one.
    if (!activeEntry && previous && sessionHistory.includes(previous)) activateEntry(previous);
    const code = error.message;
    if (pendingQuick && (transportError(code) || ['http_error', 'invalid_api_response'].includes(code))) {
      offerQuickReconnect(apiMessage(code) + ' Reconnect to the existing package analysis.');
    } else {
      pendingQuick = null;
      const message = state.id && code === 'job_not_found' ? 'This package analysis has expired. Start a new analysis.'
        : !state.id && (transportError(code) || ['http_error', 'invalid_api_response'].includes(code))
          ? 'The submission could not be confirmed. The server may still be processing it.'
          : apiMessage(code);
      showAnalysisProgress(message, 'error');
      if (['github_package_selection_required', 'github_mapping_unresolved'].includes(code)) {
        showMappingHint();
        if (!$('mapping-field').hidden) $('package').focus();
      }
    }
  } finally {
    stopTimer();
    lock(false);
    if (pollController === controller) pollController = null;
  }
}

$('quick-reconnect').addEventListener('click', () => {
  if (pendingQuick) submit(pendingQuick.body, pendingQuick);
});

function activateEntry(entry) {
  stopResearchPolling();
  closeJsonDrawer();
  activeEntry = entry;
  report = entry.job.report;
  reportSource = entry.job.source;
  reportScenarioLabel = reportSource === 'mock' ? entry.tag : '';
  evidenceFilter = 'all';
  evidenceQuery = '';
  setWorkspace(true);
  selectTab(entry.tabId ? $(entry.tabId) : tabs[0]);
  render();
  if (!busy) showQuickOutcome(entry);
  renderHistory();
  if (entry.research.id && JOB_PENDING.includes(entry.research.phase)) pollResearch(entry);
}

function renderHistory() {
  const list = $('history-list');
  $('history-count').textContent = sessionHistory.length;
  $('history-empty').hidden = Boolean(sessionHistory.length);
  $('history-count').hidden = !sessionHistory.length;
  list.replaceChildren();

  for (const item of sessionHistory) {
    const btn = node('button', null, item === activeEntry ? 'history-item active' : 'history-item');
    btn.type = 'button';
    if (item === activeEntry) btn.setAttribute('aria-current', 'true');
    const pkg = item.job.report.package_id.replace(/^pypi:/, '');
    const version = item.job.package?.version;
    const answer = verdict(item.job);
    const prefix = isDemo(item.job) ? 'Demo · ' : item.job.source === 'replay' ? 'Cached example · ' : '';
    btn.append(
      node('strong', item.job.source === 'mock' ? item.tag : pkg),
      node('span', version ? 'Version ' + version : null, 'history-version'),
      node('span', prefix + answer.kind + (answer.kind === 'Prediction' ? ' ' + answer.headline.split(' · ')[0] : '')
        + ' · ' + item.time, 'history-item-sub')
    );
    btn.addEventListener('click', () => {
      activateEntry(item);
      if (!busy && item.job.source === 'orchestrator') restoreRequest(item);
      if (window.matchMedia('(max-width: 900px)').matches) toggleNavigation(false);
      $('report').scrollIntoView({ behavior: scrollBehavior(), block: 'start' });
      if ($('navigation-toggle').offsetParent) $('navigation-toggle').focus({ preventScroll: true });
      else $('history-list').querySelector('[aria-current="true"]')?.focus({ preventScroll: true });
    });
    list.append(btn);
  }
}

// ============================================================================
// Form, Shortcuts, Presets & Navigation
// ============================================================================
$('analysis-form').addEventListener('submit', (event) => {
  event.preventDefault();
  const entered = $('identifier').value.trim();
  const project = /^https?:\/\/pypi\.org\/project\/([\w.-]+)\/?$/i.exec(entered);
  const identifier = project ? project[1] : entered;
  if (!identifier || (identifier.includes('/') && !isRepositoryIdentifier(identifier))) {
    $('identifier').setCustomValidity('Enter a PyPI package name, PyPI project URL, or GitHub repository.');
    $('identifier').reportValidity();
    return;
  }
  document.querySelectorAll('#scenario-pills .preset-chip.active').forEach((b) => b.classList.remove('active'));
  const request = {
    identifier,
    mode_requested: $('mode').value,
    purpose: $('purpose').value,
    include_external_insights: false,
    include_agents: false,
    include_dependency_impact: $('impact').checked,
    package_name: null,
    cutoff_at: null,
  };
  if (isRepositoryIdentifier(identifier)) request.package_name = $('package').value.trim();
  const cutoff = $('cutoff');
  const stamp = cutoff.value ? Date.parse(cutoff.value + 'Z') : null;
  if (stamp != null && (!Number.isFinite(stamp) || stamp > Date.now())) {
    $('advanced-options').open = true;
    cutoff.setCustomValidity(API_MESSAGES.cutoff_cannot_be_in_the_future);
    cutoff.reportValidity();
    return;
  }
  if (stamp != null) request.cutoff_at = new Date(stamp).toISOString();
  submit({ source: 'orchestrator', request });
});

function isRepositoryIdentifier(value) {
  const match = /^(https:\/\/github\.com\/)?([a-z0-9][a-z0-9-]{0,38}\/[a-z0-9_.-]+)(\/)?$/i.exec(value);
  if (!match || (match[3] && !match[1])) return false;
  const repository = match[2].split('/')[1].toLowerCase();
  return repository !== '.' && repository !== '..' && !repository.endsWith('.git');
}

function restoreRequest(entry) {
  const request = entry.request;
  $('identifier').value = request?.identifier || entry.job.report.package_id.replace(/^pypi:/, '');
  if (request) {
    $('package').value = request.package_name || '';
    $('cutoff').value = (request.cutoff_at || '').replace(/Z$/, '');
    $('mode').value = request.mode_requested;
    $('purpose').value = request.purpose;
    $('impact').checked = Boolean(request.include_dependency_impact);
  }
  showMappingHint();
  const note = $('restored-settings');
  const changes = [];
  if (request?.mode_requested === 'ENHANCED' && $('mode').value !== 'ENHANCED') {
    changes.push('The original analysis requested Enhanced analysis. A new analysis will use Standard analysis.');
  }
  if (request?.include_dependency_impact && !$('impact').checked) {
    changes.push('The original analysis requested dependent packages. The current server has no configured dependency dataset.');
  }
  note.textContent = changes.join(' ');
  note.hidden = !changes.length;
  if (changes.length) $('advanced-options').open = true;
}

function updateAnalysisSettings() {
  const historical = $('purpose').value === 'retrospective_analysis';
  $('cutoff').required = historical;
  $('cutoff').setCustomValidity('');
  $('purpose-help').textContent = historical
    ? 'Explore evidence that can be verified for a selected past date. Some historical information may be unavailable.'
    : 'Analyze using the latest available observations.';
  const live = serverCapabilities.live_collection === true;
  const enhancedUnavailable = live && serverCapabilities.enhanced_model_configured === false;
  const impactUnavailable = live && serverCapabilities.dependency_dataset_configured === false;
  $('mode').querySelector('[value="ENHANCED"]').disabled = enhancedUnavailable;
  $('impact').disabled = impactUnavailable;
  if (enhancedUnavailable && $('mode').value === 'ENHANCED') $('mode').value = 'CORE';
  if (impactUnavailable) $('impact').checked = false;
  $('mode-help').textContent = enhancedUnavailable ? 'Enhanced analysis is not configured on this live server.'
    : 'Standard analysis uses PyPI and GitHub data. Enhanced analysis requires an additional compatible prediction model.';
  $('impact-help').textContent = impactUnavailable ? 'A dependency dataset is not configured on this live server.'
    : 'Shows packages that depend on this library in an available dependency dataset.';
}

$('purpose').addEventListener('change', updateAnalysisSettings);
$('cutoff').addEventListener('input', () => $('cutoff').setCustomValidity(''));
$('cutoff').addEventListener('invalid', () => { $('advanced-options').open = true; });

function showMappingHint() {
  updateAnalysisSettings();
  $('identifier').setCustomValidity('');
  const github = isRepositoryIdentifier($('identifier').value.trim());
  $('mapping-field').hidden = !github;
  $('package').required = github;
}

$('identifier').addEventListener('input', showMappingHint);
$('clear-identifier')?.addEventListener('click', () => {
  $('identifier').value = '';
  showMappingHint();
  $('identifier').focus();
});

document.addEventListener('keydown', (event) => {
  if (event.key === '/' && !['INPUT', 'TEXTAREA', 'SELECT'].includes(document.activeElement?.tagName)) {
    event.preventDefault();
    $('identifier').focus();
    $('identifier').select();
  }
});

document.addEventListener('click', (event) => {
  const trigger = event.target.closest('[data-fill], [data-scenario]');
  if (!trigger || busy) return;
  if (trigger.dataset.fill) {
    $('analysis-form').reset();
    $('identifier').value = trigger.dataset.fill;
    showMappingHint();
    $('identifier').focus();
  } else if (scenarioLabels.has(trigger.dataset.scenario)) {
    const sc = trigger.dataset.scenario;
    document.querySelectorAll('#scenario-pills .preset-chip').forEach((b) => {
      b.classList.toggle('active', b.dataset.scenario === sc);
    });
    submit({ source: 'mock', scenario: sc });
  }
});

function toggleNavigation(open) {
  $('sidebar').classList.toggle('is-open', open);
  $('navigation-toggle').setAttribute('aria-expanded', open);
  $('navigation-toggle').setAttribute('aria-label', open ? 'Close analysis history' : 'Open analysis history');
}

$('navigation-toggle').addEventListener('click', () => {
  toggleNavigation($('navigation-toggle').getAttribute('aria-expanded') !== 'true');
});

function markReportStale(stale) {
  const element = $('report');
  element.classList.toggle('is-stale', stale);
  element.inert = stale;
  if (stale) element.setAttribute('aria-busy', 'true');
  else element.removeAttribute('aria-busy');
}

function announce(message) {
  // Clear first so repeating the same message is announced again.
  $('announcer').textContent = '';
  setTimeout(() => { $('announcer').textContent = message; }, 50);
}

function setWorkspace(showReport) {
  markReportStale(false);
  $('report').hidden = !showReport;
  $('discover').hidden = showReport;
  $('capabilities').hidden = showReport;
  $('example-packages').hidden = showReport;
  document.body.classList.toggle('has-report', showReport);
}

document.querySelectorAll('[data-explore]').forEach((trigger) => {
  trigger.addEventListener('click', (event) => {
    event.preventDefault();
    toggleNavigation(false);
    if (!busy) {
      stopResearchPolling();
      closeJsonDrawer();
      activeEntry = null;
      report = null;
      renderHistory();
      setWorkspace(false);
      if (!pendingQuick) showAnalysisProgress('', 'idle');
      $('analysis-form').reset();
      $('restored-settings').hidden = true;
      showMappingHint();
    }
    $('identifier').focus();
  });
});

window.addEventListener('pagehide', () => {
  pollController?.abort();
  pageController.abort();
  stopTimer();
  stopResearchPolling();
});
window.addEventListener('pageshow', (event) => {
  if (!event.persisted) return;
  pageController = new AbortController();
  if (pendingQuick && !busy) offerQuickReconnect('Reconnect to the existing package analysis.');
  if (activeEntry) {
    refreshResearch(activeEntry);
    if (activeEntry.research.id && JOB_PENDING.includes(activeEntry.research.phase)) pollResearch(activeEntry);
  }
});

// ============================================================================
// Report Rendering
// ============================================================================
function render() {
  const job = activeEntry.job;
  const pkg = job.package;
  const name = report.package_id.replace(/^pypi:/, '');
  $('report-package').textContent = name;
  const version = $('report-version');
  version.hidden = !pkg?.version;
  version.textContent = 'Version found on PyPI ' + (pkg?.version || '');
  const demo = $('report-scenario-badge');
  const badge = isDemo(job) ? 'Demo' + (reportScenarioLabel ? ' · ' + reportScenarioLabel : '')
    : reportSource === 'replay' ? 'Cached example' : '';
  demo.hidden = !badge;
  demo.textContent = badge;
  $('synthetic-notice').hidden = !isDemo(job);
  const requestedCutoff = activeEntry.request?.cutoff_at;
  const historical = isHistorical(activeEntry);
  const analysisDate = requestedCutoff ?? report.cutoff_at;
  const currentMetadata = pkg?.source?.retrieved_at > analysisDate;
  const horizon = ' · 12-month window ending ' + longDate(report.horizon_end_at);
  $('report-context').textContent = historical
    ? 'Historical analysis date (cutoff) ' + date(analysisDate) + horizon + (currentMetadata
      ? ' · Current package information collected on ' + shortDate(pkg.source.retrieved_at) : '')
    : 'Analysis date (cutoff) ' + date(report.cutoff_at) + horizon;

  const description = $('report-description');
  description.replaceChildren();
  const body = displayDescription(pkg?.description);
  const preview = displayDescription(pkg?.summary) || (body.length > 230 ? body.slice(0, 226).replace(/\s+\S*$/, '').trim() + '…' : body);
  if (preview) description.append(node('p', preview));
  if (body && body !== preview) {
    const more = disclosure('Full package description', 'description-more');
    more.append(node('p', body));
    description.append(more);
  }

  const links = $('report-links');
  links.replaceChildren();
  for (const [url, label] of [[pkg?.source?.source_url, 'PyPI'], [report.mapping && job.repository_url, 'Verified GitHub repository']]) {
    const anchor = link(url, label);
    if (anchor.tagName === 'A') {
      anchor.className = 'secondary';
      links.append(anchor);
    }
  }
  const status = analysisOutcome(job);
  const answer = verdict(job);
  $('report-subtitle').replaceChildren(pill(answer.kind, answer.tone), node('strong', answer.headline),
    pill(status.label, status.tone === 'error' ? 'error' : 'neutral'));
  if (status.impact) $('report-subtitle').append(node('span', status.impact, 'muted'));
  if (status.next) $('report-subtitle').append(openSection(status.next));
  renderOverview(job);
  renderActivity(job);
  renderOutcome(job);
  renderMaintenance(job);
  renderExperimentalModelA(job.experimental_model_a);
  renderResearchModels(job.research_models, job.research_models_error);
  renderObservedIndicators(job);
  $('impact-card').hidden = !report.dependency_impact;
  if (report.dependency_impact) renderImpact();
  renderDataQuality(job);
  renderResearchWorkspace(activeEntry);
  renderDetails();
}

const PREDICTION_TARGET = 'Estimated chance that maintenance of the package is officially confirmed as ended within the 12-month window after the analysis date (cutoff).';
const PREDICTION_REASONS = {
  model_not_configured: 'No trained model is loaded on this server.',
  model_release_gates_not_met: 'The registered model is not approved for live predictions.',
  model_policy_unavailable: 'The model’s required usage policy is missing.',
  model_load_failed: 'The prediction model could not be loaded.',
  model_inference_failed: 'The model encountered an error while calculating the prediction.',
  model_unavailable_at_decision: 'An eligible model is not available for the selected analysis date.',
  feature_schema_mismatch: 'The available measurements do not match the model’s requirements.',
  unsupported_feature_set: 'This model requires measurements that the current analysis does not support.',
  outside_calibrated_feature_profile: 'The package’s measurements fall outside the model’s evaluated input range.',
  no_usable_core_features: 'Some measurements needed for a prediction could not be verified.',
  core_features_unavailable: 'The required package measurements could not be prepared.',
  core_history_unverified: 'The required measurements cannot be verified for the analysis date.',
  package_scope_unverified: 'Repository activity cannot be reliably attributed to this package.',
  mapping_unavailable_at_cutoff: 'The link between the package and its repository cannot be verified for the analysis date.',
  no_verified_package_repository_mapping: 'A verified link between the package and its repository is required.',
  package_repository_mapping_unresolved: 'A matching repository could not be verified.',
  requested_repository_does_not_match_package: 'The selected package is linked to a different repository.',
  reviewed_core_input_unavailable: 'No prepared analysis data is available for this package and date.',
  unsupported_repository: 'This repository is outside the supported analysis scope.',
  snapshot_raw_lineage_unavailable: 'The measurements could not be reliably linked to their original sources.',
  pypi_evidence_unavailable: 'Package information could not be retrieved from PyPI.',
  github_rate_limited: 'GitHub is temporarily rate limited. Retry later or open the cached example.',
  collection_stage_failed: 'Some package or repository data could not be collected.',
  collection_failed: 'Data collection could not be completed.',
  collection_or_core_analysis_failed: 'An internal error prevented part of the package analysis from completing.',
  official_status_check_failed: 'The verified maintenance records could not be checked.',
  official_status_recheck_failed: 'The final maintenance record check could not be completed.',
};
const MODEL_ERRORS = new Set(['model_load_failed', 'model_inference_failed']);
const MODEL_CONFIGURATION = new Set(['model_not_configured', 'model_release_gates_not_met', 'model_policy_unavailable']);

function predictionReason(report) {
  if (Object.hasOwn(PREDICTION_REASONS, report.reason_code)) return PREDICTION_REASONS[report.reason_code];
  return report.result_status === 'failed' ? 'The server could not complete the analysis.'
    : 'The available information did not support a prediction.';
}

function maintenanceHeadline(report) {
  if (report.result_status === 'already_abandoned') return 'Maintenance officially ended';
  if (report.result_status === 'scheduled_cessation') return 'Maintenance scheduled to end';
  if (report.result_status === 'predicted') return 'Prediction';
  return 'No score';
}

function officialNotice(job) {
  if (job.report.official_status) return maintenanceHeadline(job.report);
  const status = job.official_check?.status;
  if (status === 'failed' || ['official_status_check_failed', 'official_status_recheck_failed'].includes(job.report.reason_code)) {
    return 'Could not check official notices';
  }
  if (status === 'not_configured') return 'Official notice check not configured';
  if (status === 'no_matching_notice') return 'No matching verified notice';
  return 'No verified cessation notice available';
}

const currentAnalysis = (job) => job.report.purpose === 'current_inference';
const observedAfterCutoff = (job) => Boolean(job.package?.source?.retrieved_at > job.report.cutoff_at);
// A current analysis fixes its cutoff when the job starts and fetches PyPI moments later.
// That observation belongs to the same analysis; only historical analyses must exclude it.
const packageObservationEligible = (job) => Boolean(job.package?.source?.retrieved_at)
  && (!observedAfterCutoff(job) || currentAnalysis(job));

function retainedUpload(job) {
  const pkg = job.package;
  return pkg?.latest_upload_at && packageObservationEligible(job) && pkg.latest_upload_at <= pkg.source.retrieved_at
    && pkg.latest_upload_at <= job.report.cutoff_at ? pkg.latest_upload_at : null;
}

function renderOutcome(job) {
  const { report } = job;
  const card = $('outcome');
  card.replaceChildren(node('h3', 'Result for the 12-month window'));
  if (report.result_status !== 'predicted') {
    const answer = verdict(job);
    card.append(pill(answer.kind, answer.tone), node('strong', answer.headline, 'result-label'), node('p', answer.message, 'muted'));
    if (usefulPackageData(job)) card.append(openSection(releaseSeries(job) ? 'activity' : 'sources'));
    return;
  }
  const { probability, risk_level: risk } = report.prediction;
  const pct = probability * 100;
  const value = node('div', null, 'prediction-value');
  value.append(node('strong', formatPercent(probability)), pill(human(risk) + ' risk', RISK_TONES[risk] || 'neutral'));
  const gauge = node('div', null, 'probability-scale');
  const scale = node('meter');
  scale.max = 100;
  scale.value = pct;
  scale.setAttribute('aria-label', 'Estimated probability of confirmed maintenance cessation');
  const units = node('div', null, 'axis-labels');
  units.append(node('span', '0%'), node('span', '100%'));
  gauge.append(scale, units);
  card.append(pill('Prediction', RISK_TONES[risk] || 'neutral'), value, node('p', PREDICTION_TARGET),
    node('p', '12-month window ending ' + longDate(report.horizon_end_at) + '.', 'muted'),
    gauge, node('p', 'This estimate depends on the packages the model was trained on and the evidence available at the analysis date (cutoff).', 'muted'));
  if (report.enhanced_status === 'fallback') card.append(node('p', 'This estimate uses standard analysis.', 'muted'));
}

function renderExperimentalModelA(experiment) {
  const card = $('experimental-model-a');
  card.replaceChildren();
  card.hidden = !experiment || report.result_status !== 'insufficient_evidence'
    || experiment.analysis_run_id !== report.analysis_run_id || experiment.release_eligible !== false
    || !Number.isFinite(experiment.score) || experiment.score < 0 || experiment.score > 1;
  if (card.hidden) return;
  card.append(node('h3', 'Model A research score'), pill('Experimental · not approved', 'warning'));
  const score = node('p', experiment.score.toFixed(3), 'experimental-score-value');
  card.append(score, node('p', `Model ${experiment.model_version} · score on a 0–1 scale · ${experiment.coverage.usable_features} of ${experiment.coverage.total_features} CORE features observed`, 'muted'));
  for (const limitation of experiment.limitations) card.append(node('p', limitation, 'muted'));
  const details = node('details', null, 'workspace-disclosure');
  details.append(node('summary', 'Model provenance'),
    node('p', `Frozen ${date(experiment.model_frozen_at)} · cutoff ${date(experiment.cutoff_at)}`),
    node('p', `SHA-256 ${experiment.model_sha256}`));
  const download = node('button', 'Download research score JSON', 'secondary');
  download.type = 'button';
  download.addEventListener('click', () => downloadJson(experiment, `model-a-research-${experiment.analysis_run_id}.json`));
  details.append(download);
  card.append(details);
}

const modelReasons = {
  release_history_unavailable: 'Complete release history is unavailable at this cutoff.',
  weak_training_cohort_ineligible: 'The cutoff falls outside the weak-label training cohort.',
  github_archive_coverage_unavailable: 'Checked GitHub Archive observations are unavailable at this cutoff.',
  auxiliary_cutoff_unavailable: 'The auxiliary model has no checked score for this package and cutoff.',
  runtime_dependency_unavailable: 'The optional XGBoost runtime is unavailable.',
  model_score_unavailable: 'The frozen model could not score these inputs.',
};

function renderResearchModels(experiment, error) {
  const panel = $('research-models');
  panel.replaceChildren();
  const valid = experiment?.release_eligible === false && experiment.analysis_run_id === report.analysis_run_id
    && experiment.package_id === report.package_id && experiment.cutoff_at === report.cutoff_at
    && Array.isArray(experiment.models) && experiment.models.length > 0;
  panel.hidden = !valid && !error;
  if (panel.hidden) return;
  panel.append(node('h3', 'Research model comparison'));
  if (!valid) {
    panel.append(node('p', 'Research scores are unavailable for this analysis.', 'muted'));
    return;
  }

  const releaseInput = {
    archived_release_features: 'Checked historical release features',
    current_pypi_inventory: 'Current PyPI release inventory',
  }[experiment.release_input];
  const archiveHours = experiment.archive_observed_hours_12m;
  if (releaseInput) panel.append(node('p', Number.isInteger(archiveHours)
    ? `${releaseInput} · ${archiveHours} observed GitHub Archive hours`
    : releaseInput, 'muted'));

  const groups = new Map();
  for (const model of experiment.models) {
    if (!groups.has(model.group)) groups.set(model.group, []);
    groups.get(model.group).push(model);
  }
  const grid = node('div', null, 'research-model-grid');
  for (const [name, models] of groups) {
    const group = node('section', null, 'research-model-group');
    group.append(node('h4', name), node('p', models[0].target === 'no_new_pypi_version_12m'
      ? 'Target: no new PyPI version in 12 months.'
      : 'Target: weak cessation labels derived from publishing history.', 'muted'));
    const rows = node('ul', null, 'research-model-list');
    for (const model of models) {
      const item = node('li', null, 'research-model-row');
      const text = node('div');
      const available = model.status === 'scored' && Number.isFinite(model.score)
        && model.score >= 0 && model.score <= 1;
      text.append(node('strong', model.name), node('span', model.algorithm, 'muted'));
      if (!available) text.append(node('span', modelReasons[model.reason] || modelReasons.model_score_unavailable, 'muted'));
      item.append(text, node('span', available ? model.score.toFixed(3) : 'Unavailable',
        available ? 'research-model-score' : 'research-model-unavailable'));
      rows.append(item);
    }
    group.append(rows);
    grid.append(group);
  }
  panel.append(grid);
  const download = node('button', 'Download model comparison JSON', 'secondary');
  download.type = 'button';
  download.addEventListener('click', () => downloadJson(experiment, `research-models-${experiment.analysis_run_id}.json`));
  panel.append(download);
}

function renderMaintenance(job) {
  const { report } = job;
  const card = $('maintenance-status');
  card.replaceChildren(node('h3', 'Official maintenance notices'));
  const official = report.official_status;
  if (!official) {
    card.append(node('strong', officialNotice(job), 'result-label'),
      node('p', 'This does not establish whether the package is actively maintained.', 'muted'));
    return;
  }
  card.append(pill(maintenanceHeadline(report), report.result_status === 'scheduled_cessation' ? 'warning' : 'danger'),
    row('Effective date', date(official.effective_at)), row('Announcement date', date(official.announced_at)));
  const evidenceIds = new Set(official.evidence_ids);
  const evidence = disclosure('View official evidence');
  for (const item of report.evidence.filter((item) => evidenceIds.has(item.evidence_id))) {
    evidence.append(node('p', item.claim));
    for (const citation of item.citations) {
      const source = report.sources.find((candidate) => candidate.source_id === citation.source_id);
      evidence.append(node('blockquote', citation.quote));
      if (source) evidence.append(link(source.source_url, 'Official source'));
    }
  }
  evidence.append(row('Verified', date(official.verified_at)), row('Verifier', official.verifier),
    row('Verification record version', official.ledger_revision));
  card.append(evidence);
}

function renderObservedIndicators(job) {
  const observed = $('observed-maintenance');
  const pkg = job.package;
  const series = releaseSeries(job);
  const latest = retainedUpload(job);
  const measures = node('div', null, 'overview-facts');
  if (latest) {
    measures.append(row('Latest available PyPI upload', shortDate(latest)));
    const days = Math.floor((Date.parse(job.report.cutoff_at) - Date.parse(latest)) / 86400000);
    measures.append(row('Time since latest available upload', count(days) + ' days'));
  }
  if (packageObservationEligible(job) && measured(pkg.release_count)) {
    measures.append(row('Versions listed on PyPI', count(pkg.release_count)));
  }
  if (measured(series?.dated_versions_observed)) {
    measures.append(row('Versions with usable upload dates', count(series.dated_versions_observed)));
  }
  observed.replaceChildren(node('h3', 'Observed maintenance activity'), measures);
  if (!measures.childElementCount) {
    observed.append(node('p', observedAfterCutoff(job) && !currentAnalysis(job)
      ? 'Current PyPI observations postdate this historical analysis date, so they are not shown here. See the release measurements below.'
      : 'Release observations are unavailable for the analysis date.', 'muted'));
  }
  else if (observedAfterCutoff(job) && currentAnalysis(job) && (latest || measured(pkg?.release_count))) {
    observed.append(node('p', 'PyPI was observed just after the analysis date, during this analysis.', 'muted'));
  }
  if (job.report.mapping && job.repository_url) observed.append(link(job.repository_url, 'Verified GitHub repository'));
  const repository = repositorySeries(job);
  if (repository) {
    observed.append(node('h4', 'Repository context — not used by the model'));
    for (const group of ['commits', 'issues', 'releases']) {
      const value = repository.groups[group]?.count;
      if (measured(value)) observed.append(row(REPOSITORY_GROUPS[group][0], count(value)));
    }
    observed.append(node('p', 'These descriptive counts refer to collected repository records.', 'muted'));
  }
  if (series || repository) observed.append(openSection('activity'));
  observed.append(node('p', 'Release activity is useful context, but does not establish maintenance status on its own.', 'muted'));

  const card = $('observed-indicators');
  card.replaceChildren(node('h3', 'Model inputs: release measurements'));
  const facts = featureFacts(job.features || {}, RELEASE_METRICS);
  card.append(facts.childElementCount ? facts
    : node('p', 'The available observations do not meet the requirements for statistical prediction.', 'muted'));
  const context = featureFacts(job.features || {}, REPOSITORY_METRICS);
  if (context.childElementCount) card.append(node('h4', 'Repository context — not used by the model'), context);
}

function renderMetadata(parent) {
  const card = node('div', null, 'model-subcard');
  card.append(node('h3', 'Analysis context'),
    row('Analysis mode requested', MODE_LABELS[report.mode_requested] || human(report.mode_requested)),
    row('Model used', report.mode_used ? MODE_LABELS[report.mode_used] || human(report.mode_used) : 'None (no score)'),
    row('Analysis type', report.purpose === 'retrospective_analysis' ? 'Historical analysis' : 'Current analysis'));
  if (report.fallback_reason) card.append(node('p', 'The enhanced model was not used, so the standard model provided this estimate.', 'detail-note'));

  const technical = disclosure('Technical details');
  const flow = node('div', null, 'mode-flow');
  flow.append(
    node('span', report.mode_requested, 'mode-chip'),
    node('span', '→', 'mode-arrow'),
    node('span', report.mode_used || 'NO MODEL', 'mode-chip'),
    pill(human(report.enhanced_status), report.enhanced_status === 'used' ? 'good' : report.enhanced_status === 'fallback' ? 'warning' : 'neutral')
  );
  technical.append(flow);
  if (report.fallback_reason) technical.append(row('Fallback reason code', report.fallback_reason));
  card.append(technical);

  technical.append(
    row('Purpose', human(report.purpose)),
    row('Report schema version', report.schema_version),
    row('Applicability', human(report.applicability.status)),
    row('External insights', human(report.external_insights_status)),
    row('Mapping scope', human(report.mapping?.scope_quality))
  );
  if (report.mapping?.repo_id) {
    technical.append(row('Repository', report.mapping.repo_id));
  }
  if (report.external_insights_reason) {
    technical.append(row('External insights reason', report.external_insights_reason));
  }
  if (report.reason_code) technical.append(row('Result reason code', report.reason_code));
  parent.append(card);
}

const MODE_LABELS = { CORE: 'Standard', ENHANCED: 'Enhanced' };

function renderImpact() {
  const card = $('impact-card');
  const impact = report.dependency_impact;
  card.replaceChildren(node('h3', 'Dependent packages'));
  const details = disclosure('Dependency data details');
  if (impact.impact_status === 'unavailable') {
    const messages = {
      dependency_corpus_unavailable: 'Dependency data is not available for this analysis. RepoSeer cannot estimate how many packages depend on this library.',
      dependency_impact_failed_or_invalid: 'Dependency measurements could not be prepared.',
    };
    card.append(node('p', Object.hasOwn(messages, impact.missing_reason) ? messages[impact.missing_reason]
      : 'Dependency measurements are unavailable for this analysis.', 'muted'));
    if (impact.missing_reason) {
      details.append(row('Reason code', impact.missing_reason));
      card.append(details);
    }
    return;
  }
  const grid = node('div', null, 'overview-facts');
  for (const [label, value] of [['Direct dependents', impact.direct_dependents], ['Transitive dependents', impact.transitive_dependents]]) {
    grid.append(row(label, value == null ? 'Unavailable' : (impact.counts_are_lower_bounds ? 'At least ' : '') + count(value) + ' observed packages'));
  }
  details.append(row('Dependency dataset', impact.corpus_id), row('Relationship type', impact.graph_kind),
    row('Dataset date', date(impact.graph_as_of)));
  card.append(grid, node('p', 'Direct dependents use this package directly. Transitive dependents use it indirectly. Counts cover the available dataset.', 'muted'), details);
}

const tabs = [...document.querySelectorAll('[role=tab]')];
function selectTab(tab, focus = false) {
  if (activeEntry) activeEntry.tabId = tab.id;
  for (const item of tabs) {
    const selected = item === tab;
    item.setAttribute('aria-selected', selected);
    item.tabIndex = selected ? 0 : -1;
    $(item.getAttribute('aria-controls')).hidden = !selected;
  }
  if (focus) tab.focus();
}

for (const tab of tabs) {
  tab.addEventListener('click', () => selectTab(tab));
  tab.addEventListener('keydown', (event) => {
    const visible = tabs.filter((item) => !item.hidden);
    let index = visible.indexOf(tab);
    if (event.key === 'ArrowRight') index = (index + 1) % visible.length;
    else if (event.key === 'ArrowLeft') index = (index + visible.length - 1) % visible.length;
    else if (event.key === 'Home') index = 0;
    else if (event.key === 'End') index = visible.length - 1;
    else return;
    event.preventDefault();
    selectTab(visible[index], true);
  });
}

function renderDetails() {
  const detail = $('details');
  detail.replaceChildren();
  const timings = activeEntry.job.timings;
  const context = disclosure('Analysis timing and status');
  if (activeEntry.waitingTime != null) context.append(row('Total waiting time', duration(activeEntry.waitingTime)));
  if (timings?.quick_total_duration_ms != null) context.append(row('Backend processing time', duration(timings.quick_total_duration_ms)));
  if (timings?.quick_collection_duration_ms != null) context.append(row('Data collection time', duration(timings.quick_collection_duration_ms)));
  context.append(row('Result type', verdict(activeEntry.job).kind));
  const official = activeEntry.job.official_check;
  if (official) context.append(row('Official notices', officialNotice(activeEntry.job)));
  if (report.reason_code || official) {
    const technical = disclosure('Technical details');
    if (report.reason_code) technical.append(row('Result reason code', report.reason_code));
    if (official) {
      technical.append(row('Official notice check', official.status),
        row('Official notice provider configured', official.provider_configured ? 'Yes' : 'No'));
    }
    context.append(technical);
  }
  detail.append(context);
  for (const [label, renderSection] of [
    ['Evidence', renderEvidence], ['Data coverage', renderCoverage],
    ['Analysis date (cutoff) and sources', renderSources], ['Model and limitations', renderModel],
  ]) {
    const group = disclosure(label);
    const content = node('div', null, 'panel details');
    group.addEventListener('toggle', () => {
      if (group.open && !content.childElementCount) renderSection(content);
    });
    group.append(content);
    detail.append(group);
  }
}

function heading(parent, title, subtitle) {
  const head = node('div', null, 'detail-heading');
  const text = node('div');
  text.append(node('h2', title), node('p', subtitle));
  head.append(text);
  parent.append(head);
}

function renderEvidence(parent) {
  parent.replaceChildren();
  heading(parent, 'The evidence behind the report', 'Citations retain their source, quote offsets and role in the analysis.');
  if (!report.evidence.length) {
    parent.append(node('p', 'No admissible evidence was returned for this report.', 'empty-message'));
  } else {
    const toolbar = node('div', null, 'evidence-toolbar');
    const filterRow = node('div', null, 'evidence-filters');
    const filters = [
      { id: 'all', label: `All (${report.evidence.length})` },
      { id: 'feature', label: `Feature (${report.evidence.filter((e) => e.use === 'feature').length})` },
      { id: 'report_only', label: `Report only (${report.evidence.filter((e) => e.use === 'report_only').length})` },
      { id: 'agent', label: `Agent (${report.evidence.filter((e) => Boolean(e.agent)).length})` },
      { id: 'external', label: `External (${report.evidence.filter((e) => e.origin === 'external').length})` },
    ];

    for (const f of filters) {
      const chip = node('button', f.label, `filter-chip ${evidenceFilter === f.id ? 'active' : ''}`.trim());
      chip.type = 'button';
      chip.addEventListener('click', () => {
        evidenceFilter = f.id;
        renderEvidence(parent);
      });
      filterRow.append(chip);
    }

    const searchInput = node('input', null, 'evidence-search');
    searchInput.type = 'search';
    searchInput.placeholder = 'Filter claims or quotes…';
    searchInput.setAttribute('aria-label', 'Filter evidence claims or quotes');
    searchInput.value = evidenceQuery;
    searchInput.addEventListener('input', (e) => {
      evidenceQuery = e.target.value;
      renderEvidenceList(listContainer);
    });

    toolbar.append(filterRow, searchInput);
    parent.append(toolbar);

    const listContainer = node('div');
    parent.append(listContainer);
    renderEvidenceList(listContainer);
  }

  if (report.official_status) {
    const official = report.official_status;
    parent.append(
      node('div', null, 'card-divider'),
      node('h3', 'Official status verification'),
      row('Announced', date(official.announced_at)),
      row('Verified', date(official.verified_at)),
      row('Verifier', official.verifier),
      row('Verification record version', official.ledger_revision),
      row('Evidence IDs', official.evidence_ids.join(', '))
    );
  }
}

function renderEvidenceList(container) {
  container.replaceChildren();
  const q = evidenceQuery.trim().toLowerCase();
  const filtered = report.evidence.filter((item) => {
    if (evidenceFilter === 'feature' && item.use !== 'feature') return false;
    if (evidenceFilter === 'report_only' && item.use !== 'report_only') return false;
    if (evidenceFilter === 'agent' && !item.agent) return false;
    if (evidenceFilter === 'external' && item.origin !== 'external') return false;
    if (q) {
      const hay = `${item.claim} ${item.signal_type} ${item.citations.map((c) => c.quote).join(' ')}`.toLowerCase();
      if (!hay.includes(q)) return false;
    }
    return true;
  });

  if (!filtered.length) {
    container.append(node('p', 'No evidence items match the active filter.', 'empty-message'));
    return;
  }

  for (const evidence of filtered) {
    const item = node('article', null, `evidence-item origin-${evidence.origin || 'core'}`);
    const tags = node('div', null, 'evidence-tags');
    tags.append(
      pill(human(evidence.origin), evidence.origin === 'agent' ? 'accent' : ''),
      pill(human(evidence.signal_type), 'neutral'),
      pill(human(evidence.use), evidence.use === 'report_only' ? 'warning' : 'good'),
      pill(human(evidence.context), 'neutral')
    );
    item.append(tags, node('div', evidence.claim, 'claim'));

    for (const citation of evidence.citations) {
      const source = report.sources.find((s) => s.source_id === citation.source_id);
      const block = node('div', null, 'citation');
      block.append(node('blockquote', citation.quote));

      const meta = node('div', null, 'citation-meta');
      const sourceInfo = node('div');
      sourceInfo.append(
        source ? link(source.source_url, human(source.source)) : node('span', citation.source_id),
        node('span', ` · Position in the original source ${citation.start_offset}–${citation.end_offset} · Event ${date(evidence.event_at)}`)
      );
      const copyBtn = node('button', 'Copy quote', 'copy-quote-btn');
      copyBtn.type = 'button';
      copyBtn.addEventListener('click', () => copyText(citation.quote, copyBtn));
      meta.append(sourceInfo, copyBtn);
      block.append(meta);
      item.append(block);
    }

    if (evidence.exclusion_reason) item.append(node('p', `Report only: ${human(evidence.exclusion_reason)}`, 'detail-note'));
    if (evidence.uncertainty) item.append(node('p', `Uncertainty: ${evidence.uncertainty}`, 'detail-note'));
    if (evidence.agent) {
      item.append(node('p', `Agent: ${evidence.agent.agent_id} · ${evidence.agent.model_version} · prompt ${evidence.agent.prompt_version}`, 'long-value'));
    }
    container.append(item);
  }
}

const COVERAGE_LABELS = {
  'core-metadata': 'PyPI metadata', 'core-releases': 'Release history', 'core-commits': 'Commits',
  'core-contributors': 'Contributors', 'core-issues': 'Issues', 'core-pull_requests': 'Pull requests',
};

function renderCoverage(parent) {
  heading(parent, 'Why some information is missing', 'Unknown counts remain unknown. Completeness and historical validity are separate checks.');
  if (!report.coverage.length) {
    parent.append(node('p', 'No coverage records returned.', 'empty-message'));
    return;
  }

  const total = report.coverage.length;
  const complete = report.coverage.filter((c) => c.status === 'complete').length;
  const partial = report.coverage.filter((c) => c.status === 'partial').length;

  const summary = node('div', null, 'coverage-summary');
  const kpis = node('div', null, 'coverage-kpis');
  kpis.append(
    pill(`${complete} Complete`, 'good'),
    pill(`${partial} Partial`, partial ? 'warning' : 'neutral'),
    pill(`${total} Stages checked`, 'neutral')
  );
  summary.append(kpis);
  parent.append(summary);

  const wrap = node('div', null, 'table-scroll');
  const table = node('table');
  const head = node('thead');
  const tr = node('tr');
  for (const text of ['Stage / source', 'Status', 'Source coverage', 'History', 'Measurement records', 'Processed / eligible']) {
    tr.append(node('th', text));
  }
  head.append(tr);
  table.append(head);

  const body = node('tbody');
  for (const cov of report.coverage) {
    const rowEl = node('tr');
    const friendly = COVERAGE_LABELS[cov.coverage_id];
    const first = node('td', friendly || cov.coverage_id);
    if (friendly) first.append(node('code', cov.coverage_id));
    first.append(node('small', `${cov.stage} · ${cov.source_ids.join(', ') || 'No sources'}`));
    if (cov.window) first.append(node('small', `${date(cov.window.start_at)} – ${date(cov.window.end_at)}`));
    if (cov.missing_reason) first.append(node('small', missingReason(cov.missing_reason)), node('code', cov.missing_reason));

    const tdStatus = node('td'); tdStatus.append(pill(human(cov.status), cov.status === 'complete' ? 'good' : cov.status === 'partial' ? 'warning' : 'neutral'));
    const tdCensus = node('td'); tdCensus.append(pill(human(cov.source_coverage), cov.source_coverage === 'complete' ? 'good' : cov.source_coverage === 'partial' ? 'warning' : 'neutral'));
    const tdHist = node('td'); tdHist.append(pill(human(cov.historical_validity), cov.historical_validity === 'verified' ? 'good' : 'neutral'));

    rowEl.append(
      first,
      tdStatus,
      tdCensus,
      tdHist,
      node('td', count(cov.records_observed)),
      node('td', `${count(cov.processed_documents)} / ${count(cov.eligible_documents)}`)
    );
    body.append(rowEl);
  }
  table.append(body);
  wrap.append(table);
  parent.append(wrap);
}

function renderSources(parent) {
  heading(parent, 'Analysis date (cutoff) and sources', 'Retrieval time alone does not establish historical availability.');

  const banner = node('div', null, 'cutoff-banner');
  const left = node('div');
  left.append(node('span', 'Analysis date (cutoff)'), node('strong', date(report.cutoff_at)));
  const right = node('div');
  right.append(node('span', '12-month window ends'), node('strong', date(report.horizon_end_at)));
  banner.append(left, right);
  parent.append(banner);

  if (!report.sources.length) {
    parent.append(node('p', 'No source records returned.', 'empty-message'));
    return;
  }

  const grid = node('div', null, 'sources-grid');
  for (const source of report.sources) {
    const item = node('article', null, 'source-item');
    const title = link(source.source_url, `${source.source_id} · ${source.source}`);
    title.className = 'source-title';
    item.append(
      title,
      row('Available at', date(source.available_at)),
      row('Retrieved at', date(source.retrieved_at)),
      row('Valid at', date(source.valid_at)),
      row('Temporal basis', human(source.temporal_basis)),
      row('Revision', source.revision || 'Unknown'),
      row('Raw records', source.raw_record_ids.join(', ') || 'None recorded'),
      row('Missing fields', source.missing_fields.join(', ') || 'None recorded')
    );
    if (source.content_sha256) {
      const shaRow = node('div', null, 'long-value');
      shaRow.append(node('span', `SHA-256: ${source.content_sha256.slice(0, 18)}…`));
      const copySha = node('button', 'Copy SHA', 'copy-mini-btn');
      copySha.type = 'button';
      copySha.addEventListener('click', () => copyText(source.content_sha256, copySha));
      shaRow.append(copySha);
      item.append(shaRow);
    } else {
      item.append(node('p', 'SHA-256: Unknown', 'long-value'));
    }
    grid.append(item);
  }
  parent.append(grid);
}

function renderModel(parent) {
  heading(parent, 'Model suitability', 'Use the report within its declared population, time boundary and evidence coverage.');
  renderMetadata(parent);

  if (report.result_status === 'predicted') {
    if (report.prediction && report.core_prediction) {
      const p1 = report.prediction.probability * 100;
      const p0 = report.core_prediction.probability * 100;
      const comparison = disclosure('Technical details: enhanced vs standard model ('
        + (p1 - p0 >= 0 ? '+' : '−') + Math.abs(p1 - p0).toFixed(1) + ' percentage points)');
      const deltaCard = node('div', null, 'model-delta-card');
      const diff = p1 - p0;
      const sign = diff >= 0 ? '+' : '';

      const head = node('div', null, 'model-delta-header');
      head.append(
        node('strong', 'ENHANCED vs CORE Baseline Comparison'),
        pill(`${sign}${diff.toFixed(1)} pp delta`, diff > 0 ? 'warning' : 'good')
      );
      deltaCard.append(head);

      const addBar = (label, pct, cls) => {
        const r = node('div', null, 'delta-bar-row');
        const track = node('div', null, 'delta-track');
        const fill = node('div', null, `delta-fill ${cls}`);
        fill.style.width = `${Math.min(Math.max(pct, 0), 100).toFixed(1)}%`;
        track.append(fill);
        r.append(node('span', label), track, node('span', `${pct.toFixed(1)}%`));
        deltaCard.append(r);
      };
      addBar('Selected (ENHANCED)', p1, 'primary');
      addBar('CORE Baseline', p0, 'baseline');
      comparison.append(deltaCard);
      parent.append(comparison);
    }

    const grid = node('div', null, 'model-cards-grid');
    for (const [label, prediction] of [['Selected prediction', report.prediction], ['Standard model (baseline)', report.core_prediction]]) {
      if (!prediction) continue;
      const m = prediction.model;
      const card = node('div', null, 'model-subcard');
      card.append(
        node('h3', label),
        row('Packages used to train the model', m.training_population),
        row('Packages used to calibrate the estimates', m.calibration_population),
        row('Model finalized on', date(m.frozen_at)),
        row('Probability', `${(prediction.probability * 100).toFixed(1)}%`)
      );
      const technical = disclosure('Technical details');
      technical.append(row('Model', `${m.model_id} / ${m.model_version}`), row('Feature set', m.feature_set),
        row('Calibration', m.calibration_version), row('Risk thresholds', m.risk_threshold_version));
      card.append(technical);
      grid.append(card);
    }
    parent.append(grid);
  } else {
    parent.append(node('p', 'This report does not contain a model prediction.'));
  }

  parent.append(
    row('Applicability policy', report.applicability.policy_version),
    row('Analysis run', report.analysis_run_id)
  );
  if (report.backtest) parent.append(node('p', JSON.stringify(report.backtest), 'long-value'));

  const limitations = [...report.applicability.reasons, ...report.applicability.limitations, ...report.limitations];
  if (limitations.length) {
    parent.append(node('div', null, 'card-divider'), node('h3', 'Declared limitations'));
    const list = node('ul', null, 'limitations');
    for (const limitation of new Set(limitations)) list.append(node('li', limitation));
    parent.append(list);
  }
}

// ============================================================================
// Safe Syntax-Highlighted JSON Inspector Drawer (Zero innerHTML!)
// ============================================================================
function renderHighlightedJson(container, value, indent = 0) {
  const pad = '  '.repeat(indent);
  const nextPad = '  '.repeat(indent + 1);
  if (value === null) {
    container.append(node('span', 'null', 'jl'));
  } else if (typeof value === 'boolean') {
    container.append(node('span', String(value), 'jb'));
  } else if (typeof value === 'number') {
    container.append(node('span', String(value), 'jn'));
  } else if (typeof value === 'string') {
    container.append(node('span', JSON.stringify(value), 'js'));
  } else if (Array.isArray(value)) {
    if (!value.length) { container.append('[]'); return; }
    container.append('[\n');
    value.forEach((item, i) => {
      container.append(nextPad);
      renderHighlightedJson(container, item, indent + 1);
      container.append(i < value.length - 1 ? ',\n' : '\n');
    });
    container.append(`${pad}]`);
  } else if (typeof value === 'object') {
    const entries = Object.entries(value);
    if (!entries.length) { container.append('{}'); return; }
    container.append('{\n');
    entries.forEach(([k, v], i) => {
      container.append(nextPad, node('span', JSON.stringify(k), 'jk'), ': ');
      renderHighlightedJson(container, v, indent + 1);
      container.append(i < entries.length - 1 ? ',\n' : '\n');
    });
    container.append(`${pad}}`);
  }
}

function openJsonDrawer() {
  if (!report) return;
  const viewer = $('json-viewer');
  viewer.replaceChildren();
  renderHighlightedJson(viewer, report);
  $('drawer-subtitle').textContent = report.package_id + ' · ' + report.analysis_run_id;
  $('json-drawer').showModal();
}

function closeJsonDrawer() {
  if ($('json-drawer').open) $('json-drawer').close();
}

$('inspect-json').addEventListener('click', openJsonDrawer);
$('drawer-close').addEventListener('click', closeJsonDrawer);
$('drawer-copy')?.addEventListener('click', (e) => {
  if (report) copyText(JSON.stringify(report, null, 2), e.currentTarget);
});

function downloadJson(value, filename) {
  const url = URL.createObjectURL(new Blob([JSON.stringify(value, null, 2) + '\n'], { type: 'application/json' }));
  const anchor = document.createElement('a');
  anchor.href = url;
  anchor.download = filename;
  anchor.click();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

$('download').addEventListener('click', () => {
  if (report) downloadJson(report, 'reposeer-' + report.analysis_run_id + '.json');
});

$('copy-json')?.addEventListener('click', (e) => {
  if (report) copyText(JSON.stringify(report, null, 2), e.currentTarget);
});

// ============================================================================
// Initial API Connection
// ============================================================================
async function connect() {
  const reconnect = $('reconnect-api');
  if (reconnect.disabled) return;
  reconnect.disabled = true;
  let health;
  try {
    health = await api('/api/health');
    if (health.status !== 'ok') throw new Error('invalid_api_response');
  } catch (error) {
    $('connection').textContent = 'Server offline';
    $('connection').className = 'connection offline';
    apiConnected = false;
    lock(busy);
    reconnect.hidden = false;
    reconnect.disabled = false;
    $('demo-bar').hidden = true;
    $('server-notice').hidden = true;
    if (activeEntry) refreshResearch(activeEntry);
    if (!busy && !activeEntry) showAnalysisProgress(apiMessage(error.message), 'offline');
    return;
  }

  $('connection').textContent = 'Server connected';
  $('connection').className = 'connection online';
  apiConnected = true;
  serverCapabilities = health.capabilities || {};
  updateAnalysisSettings();
  lock(busy);
  if (activeEntry) refreshResearch(activeEntry);
  reconnect.hidden = true;
  reconnect.disabled = false;
  if (pendingQuick && !busy) offerQuickReconnect('Reconnect to the existing package analysis.');
  else if ($('pipeline-bar').dataset.state === 'offline') showAnalysisProgress('', 'idle');
  renderServerNotice(health);
  const pills = $('scenario-pills');
  pills.replaceChildren();
  scenarioLabels.clear();
  if (health.prepared_demo_available === true) {
    const button = node('button', 'Use synthetic-demo package', 'preset-chip');
    button.type = 'button';
    button.dataset.fill = 'synthetic-demo';
    button.disabled = busy || Boolean(pendingQuick);
    pills.append(button);
  }
  try {
    const { scenarios } = await api('/api/scenarios');
    for (const { id, label: serverLabel } of Array.isArray(scenarios) ? scenarios : []) {
      const label = Object.hasOwn(SCENARIO_LABELS, id) ? SCENARIO_LABELS[id] : serverLabel;
      scenarioLabels.set(id, label);
      const button = node('button', label, 'preset-chip');
      button.type = 'button';
      button.dataset.scenario = id;
      button.disabled = busy || Boolean(pendingQuick);
      pills.append(button);
    }
  } catch {
    // Examples are optional. The health response already established connectivity.
  }
  $('demo-bar').hidden = !pills.childElementCount;
}

// Plain-language names for the server's synthetic report states (server labels are a fallback).
const SCENARIO_LABELS = {
  core: 'Prediction · standard model',
  enhanced: 'Prediction · enhanced model',
  fallback: 'Prediction · enhanced fell back to standard',
  abandoned: 'Known status · maintenance ended',
  scheduled: 'Known status · end scheduled',
  'no-score': 'No score · repository not verified',
};

let cachedReplay = null;

function renderServerNotice(health) {
  const scoresOff = health.capabilities?.prediction_model_configured === false;
  const replay = health.cached_replay && typeof health.cached_replay.id === 'string' ? health.cached_replay : null;
  cachedReplay = replay;
  $('server-notice').hidden = !scoresOff && !replay;
  $('server-notice-title').textContent = scoresOff ? 'Risk scores are off on this server' : 'Try a cached example';
  $('server-notice-text').textContent = (scoresOff
    ? 'No trained model is loaded, so live analyses show real package activity and a “No score” result instead of a probability. Live analyses usually take 30–90 s.'
    : 'Open a prepared historical analysis without waiting for live data collection.')
    + (replay ? ' The cached example opens instantly and includes replayed AI Insights.' : '')
    + ' Demo examples below show every result type.';
  const button = $('open-replay');
  button.hidden = !replay;
  if (replay) {
    button.textContent = 'Open cached example: ' + (replay.package_name || replay.id)
      + (replay.cutoff_at ? ' (' + longDate(replay.cutoff_at) + ')' : '');
    button.disabled = busy || Boolean(pendingQuick);
  }
}

$('open-replay').addEventListener('click', () => {
  if (!cachedReplay || busy) return;
  document.querySelectorAll('#scenario-pills .preset-chip.active').forEach((b) => b.classList.remove('active'));
  submit({ source: 'replay', scenario: cachedReplay.id });
});

$('reconnect-api').addEventListener('click', connect);
connect();
