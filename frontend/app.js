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
let pollController;
let timerInterval;
let startTimeMs = 0;
const sessionHistory = [];
const scenarioLabels = new Map();
let pageController = new AbortController();
let activeEntry;
let researchController;
let researchTimer;

const SPECIALISTS = {
  maintenance_lifecycle: 'Maintenance outlook',
  functional_trend_demand: 'Functionality & demand',
  alternatives_migration: 'Alternatives & migration',
};
const JOB_PENDING = ['queued', 'running'];
const RESEARCH_TIMEOUTS = ['provider_timeout', 'llm_timeout', 'research_deadline_exceeded'];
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

function startTimer() {
  startTimeMs = performance.now();
  const el = $('elapsed-timer');
  el.hidden = false;
  el.textContent = 'Total waiting time 0.0s';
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

function analysisOutcome(job) {
  const { report, package: pkg, features } = job;
  if (job.source === 'mock') return { label: 'Demo', message: 'Synthetic example loaded.', tone: 'neutral' };
  if (report.result_status === 'predicted') {
    return { label: 'Prediction available', message: 'A model estimate is available for this cutoff.', tone: 'success' };
  }
  if (['already_abandoned', 'scheduled_cessation'].includes(report.result_status)) {
    return { label: 'Verified status', message: maintenanceHeadline() + '.', tone: 'success' };
  }
  const observed = Boolean(pkg || report.sources?.length || Object.keys(features || {}).length);
  if (report.result_status === 'failed') {
    return observed
      ? { label: 'Partial data', message: 'Analysis encountered an error. Partial data available.', tone: 'error' }
      : { label: 'Failed', message: 'Analysis failed.', tone: 'error' };
  }
  if (observed && report.reason_code?.startsWith('model_')) {
    return { label: 'Observed data', message: 'Package observations are available. Prediction unavailable.', tone: 'neutral' };
  }
  return { label: 'Partial report', message: 'Some observations or measurements could not be verified at the cutoff.', tone: 'warning' };
}

function showQuickOutcome(entry) {
  showAnalysisProgress('', 'idle');
  showWaitingTime(entry.waitingTime);
}

async function api(path, { signal, ...options } = {}) {
  const controller = new AbortController();
  const cancel = () => controller.abort();
  if (signal?.aborted) cancel();
  else signal?.addEventListener('abort', cancel, { once: true });
  const timeout = setTimeout(cancel, 15000);
  try {
    const response = await fetch(API_BASE_URL + path, { ...options, signal: controller.signal });
    const payload = await response.json();
    if (!response.ok) throw new Error(payload.error || 'http_' + response.status);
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
  $('analyze').disabled = value || !apiConnected;
  const btnText = $('analyze').querySelector('.btn-text');
  if (btnText) btnText.textContent = value ? 'Analyzing…' : 'Analyze';
  document.querySelectorAll('.preset-chip, .launch-card').forEach((el) => { el.disabled = value; });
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
  && job.visualization.release_activity.cutoff_at === report.cutoff_at ? job.visualization.release_activity : null;

function metricCard(label, value, note) {
  const card = node('article', null, 'panel metric-card');
  card.append(node('h3', label), node('strong', value ?? '—', 'metric-value'), node('p', note, 'muted'));
  return card;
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
  const listedCount = !aggregateCount && measured(pkg?.release_count);
  const latest = pkg?.source?.retrieved_at <= report.cutoff_at && pkg?.latest_upload_at <= pkg.source.retrieved_at
    ? pkg.latest_upload_at : null;
  const age = measured(features.days_since_latest_release) ? count(features.days_since_latest_release) + ' days' : null;
  const metrics = node('div', null, 'metric-grid');
  metrics.append(
    metricCard('Observed version', pkg?.version, pkg?.source ? 'PyPI · ' + shortDate(pkg.source.retrieved_at) : 'Metadata unavailable'),
    metricCard(age ? 'Last release' : 'Latest retained upload', age ?? (latest && shortDate(latest)), age ? 'Since latest observed release at cutoff'
      : latest ? 'Latest retained PyPI upload' : 'Eligible release date unavailable'),
    metricCard(listedCount ? 'Versions listed by PyPI' : 'Total observed releases',
      aggregateCount ? count(features.releases_total) : listedCount ? count(pkg.release_count) : null,
      aggregateCount ? 'Validated release inventory' : listedCount ? 'Observed project metadata' : 'Release inventory unavailable'),
    measured(features.release_count_12m)
      ? metricCard('Releases in last 12 months', count(features.release_count_12m), 'Window ending at the analysis cutoff')
      : metricCard('Dated releases observed', measured(observed?.dated_versions_observed) ? count(observed.dated_versions_observed) : null,
        observed ? 'Retained PyPI versions with usable dates' : 'Eligible release coverage unavailable')
  );
  const grid = node('div', null, 'dashboard-grid dashboard-overview');
  const activity = dashboardCard(observed?.coverage_status === 'partial' ? 'Observed release activity' : 'Release activity');
  activity.append(releaseChart(job, 'overview'), openSection('activity'));
  const maintenance = dashboardCard('Maintenance outlook');
  const risk = report.prediction?.risk_level;
  if (report.result_status === 'predicted' && report.prediction) {
    const value = node('div', null, 'prediction-value');
    value.append(node('strong', formatPercent(report.prediction.probability)),
      pill(human(risk) + ' risk', risk === 'high' ? 'danger' : risk === 'moderate' ? 'warning' : 'neutral'));
    maintenance.append(value, node('p', 'Estimated maintenance cessation by ' + shortDate(report.horizon_end_at) + '.', 'muted'));
  } else {
    const official = report.official_status;
    maintenance.append(node('strong', maintenanceHeadline(), 'result-label'),
      node('p', official ? 'Effective ' + shortDate(official.effective_at)
        : PREDICTION_REASONS[report.reason_code] || 'The available evidence does not support an estimate.', 'muted'));
  }
  if (!report.official_status) maintenance.append(pill('Official status unverified', 'neutral'));
  maintenance.append(openSection('maintenance'));

  const availability = dashboardCard('Data availability');
  availability.append(...sourceStatusRows(job), openSection('sources'));
  const insights = dashboardCard('AI Insights');
  const summary = node('p', null, 'muted');
  summary.id = 'overview-research-status';
  insights.append(summary, openSection('insights'));
  grid.append(activity, maintenance, availability, insights);
  overview.replaceChildren(metrics, grid);
}

function sourceStatusRows(job) {
  const metadata = Boolean(job.package || report.sources.some((source) => source.source === 'pypi_json'));
  const github = report.sources.some((source) => source.source === 'github_rest');
  const availability = report.coverage.find((item) => item.coverage_id === 'core-releases');
  const observed = releaseSeries(job);
  return [
    row('PyPI metadata', metadata ? 'Observed' : 'Unavailable'),
    row('Linked repository', report.mapping ? 'Verified mapping' : github ? 'GitHub observed · mapping unverified' : 'Unverified'),
    row('Release observations', observed ? 'Available' : 'Unavailable'),
    row('Release inventory', observed?.coverage_status === 'partial' ? 'Incomplete' : coverageLabel(availability?.status)),
    row('Validated release features', RELEASE_METRICS.some(([key]) => measured(job.features?.[key])) ? 'Available' : 'Unavailable'),
  ];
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
    ], 'Release counts in unequal periods ending at the cutoff.');
  }
  if (windows.some(({ value }) => measured(value))) {
    return renderBars(windows, 'Release counts in overlapping windows ending at the cutoff.');
  }
  return node('p', 'No eligible release activity is available for this cutoff.', 'empty-message');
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
    item.append(node('span', label), track, node('strong', measured(value) ? count(value) : '—'));
    chart.append(item);
  }
  chart.append(node('figcaption', description));
  return chart;
}

function chartAxes(title, description, maximum) {
  const svg = svgEl('svg', { viewBox: '0 0 480 168', role: 'img', class: 'data-chart' });
  svg.append(svgEl('title', {}, title), svgEl('desc', {}, description));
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

function renderMonthlyChart(series, location) {
  const entries = series.monthly_counts;
  const chart = node('figure', null, 'chart-figure monthly-chart');
  const partial = series.coverage_status === 'partial';
  const summary = 'Versions by first retained upload, grouped by UTC calendar month.';
  const { svg, y } = chartAxes(partial ? 'Observed monthly releases' : 'Monthly releases', summary, Math.max(...entries.map((point) => point.count ?? 0)));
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
    const label = calendarMonth(entry.month) + ' · ' + (known ? count(entry.count) + ' releases' : 'Unknown')
      + (entry.partial_month ? ' · Partial month' : '');
    const shape = known && entry.count > 0
      ? svgEl('rect', { x: x - span * 0.29, y: y(entry.count), width: span * 0.58,
        height: y(0) - y(entry.count), rx: 2, class: entry.partial_month ? '' : 'chart-bar',
        fill: entry.partial_month ? 'url(#' + patternId + ')' : 'currentColor' })
      : svgEl('line', { x1: x - 7, x2: x + 7, y1: 131, y2: 131,
        class: known ? 'chart-zero' + (entry.partial_month ? ' chart-partial-zero' : '') : 'chart-unknown' });
    shape.append(svgEl('title', {}, label));
    svg.append(shape);
    const [month, year] = calendarMonth(entry.month).split(' ');
    svg.append(svgEl('text', { x, y: 149, 'text-anchor': 'middle' }, month));
    if (index === 0 || entry.month.endsWith('-01')) {
      svg.append(svgEl('text', { x, y: 163, 'text-anchor': 'middle' }, year));
    }
  });
  const caption = node('figcaption', 'Monthly version counts · PyPI observed ' + shortDate(series.observed_at));
  const legend = node('div', null, 'chart-legend');
  legend.append(node('span', 'Observed', 'legend-observed'));
  if (entries.some((entry) => entry.partial_month)) legend.append(node('span', 'Partial month', 'legend-partial'));
  if (entries.some((entry) => !measured(entry.count))) legend.append(node('span', 'Unknown', 'legend-unknown'));
  chart.append(svg, legend, caption);
  if (partial) chart.append(node('p', 'Based on retained, dated releases. The inventory is incomplete, so actual release activity may be higher.', 'muted'));
  chart.append(chartValues(['Month (UTC)', partial ? 'Observed releases' : 'Releases', 'Coverage'], entries.map((entry) => [
    calendarMonth(entry.month, 'long'), measured(entry.count) ? count(entry.count) : '—',
    !measured(entry.count) ? 'Unknown' : entry.partial_month ? 'Partial month' : partial ? 'Observed records' : 'Observed month',
  ])));
  return chart;
}

function renderCumulativeChart(series) {
  const values = series.cumulative_counts || [];
  if (!values.length) return node('p', 'No dated versions appear in the retained inventory.', 'empty-message');
  const chart = node('figure', null, 'chart-figure');
  const last = values.at(-1);
  const { svg, y } = chartAxes('Observed release history', 'Cumulative observed version counts by year.', last.count);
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
    + (series.coverage_status === 'partial' ? ' Points show cumulative observations. Years without a point are unknown.' : '')),
    chartValues(['Period', 'Cumulative releases'], values.map((entry) => [entry.period, count(entry.count)])));
  return chart;
}

function renderActivity(job) {
  const target = $('package-activity');
  const features = job.features || {};
  const series = releaseSeries(job);
  const activity = dashboardCard(series?.coverage_status === 'partial' ? 'Observed release activity' : 'Release activity');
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
    timeline.append(node('p', 'First retained file upload per version.', 'muted'));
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
    activity.append(node('p', 'A dated release inventory eligible at this cutoff is unavailable.', 'muted'));
  }

  const validated = dashboardCard('Validated package measurements');
  const facts = featureFacts(features, RELEASE_METRICS);
  validated.append(facts.childElementCount ? facts
    : node('p', 'Prediction measurements are unavailable at this cutoff.', 'muted'));
  target.append(validated);

  const repository = dashboardCard('Repository activity');
  if (!REPOSITORY_METRICS.some(([key]) => measured(features[key]))) {
    repository.append(node('strong', 'Repository activity measurements unavailable'),
      node('p', 'GitHub observations may exist without enough coverage or historical verification for these measurements.', 'muted'));
  } else {
    repository.append(node('p', 'These measurements describe the linked repository.', 'muted'));
    if (measured(features.contributor_count_12m)) {
      repository.append(row('Contributors in the last 12 months', count(features.contributor_count_12m)));
    }
    for (const [fields, summary] of [
      [REPOSITORY_METRICS.slice(0, 3), 'Commit counts in overlapping windows.'],
      [REPOSITORY_METRICS.slice(4, 6), 'Issue events in the last 12 months.'],
      [REPOSITORY_METRICS.slice(6, 8), 'Pull request events in the last 12 months.'],
    ]) {
      const values = fields.map(([key, label]) => ({ label, value: features[key] }));
      if (values.some(({ value }) => measured(value))) repository.append(renderBars(values, summary));
    }
  }
  target.append(repository);
}

const coverageLabel = (status) => ({
  complete: 'Available', partial: 'Partial', unavailable: 'Unavailable', not_requested: 'Not requested',
})[status] || 'Unknown';

function renderDataQuality(job) {
  const section = $('data-quality');
  section.replaceChildren(node('h3', 'Data sources and availability'), ...sourceStatusRows(job));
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
  const columns = ['Measurement', 'Availability', 'History', 'Observed records', 'Limitation'];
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
    const reason = ({
      historical_unavailable: 'The required observations were not available at the analysis cutoff.', not_collected: 'Source not collected',
      parse_error: 'Some source records could not be read',
    })[item?.missing_reason] || (item?.missing_reason ? human(item.missing_reason) : '—');
    const history = item?.historical_validity === 'verified' ? 'Verified'
      : item?.historical_validity === 'unverified' ? 'Unverified' : '—';
    const rowEl = node('tr');
    const title = node('th', label);
    title.scope = 'row';
    rowEl.append(title);
    [coverageLabel(item?.status), history, measured(item?.records_observed) ? count(item.records_observed) : '—', reason]
      .forEach((value, index) => {
        const cell = node('td', value);
        cell.dataset.label = columns[index + 1];
        rowEl.append(cell);
      });
    body.append(rowEl);
  }
  table.append(head, body);
  section.append(node('h4', 'Measurement coverage'), table);
}

function readiness(decision) {
  if (decision?.should_run) return 'Ready to explore';
  if (decision?.reason_code === 'no_relevant_evidence') return 'Not enough relevant evidence';
  if (decision?.reason_code === 'no_usable_text') return 'No usable source text';
  return 'Readiness unavailable';
}

function renderResearchPreview(preview, running) {
  const container = $('research-preview');
  container.replaceChildren();
  if (!Array.isArray(preview?.routing)) {
    container.append(node('p', 'Specialist readiness is unavailable for this report.', 'muted'));
    return;
  }
  const panels = node('div', null, 'research-panels');
  for (const [kind, name] of Object.entries(SPECIALISTS)) {
    const decision = preview.routing.find((item) => item.agent_kind === kind);
    const panel = node('article', null, 'research-specialist');
    const status = preview.provider_configured === false ? 'AI analysis unavailable'
      : running && decision?.should_run ? 'Selected for analysis' : readiness(decision);
    panel.append(node('h4', name), pill(status, decision?.should_run ? 'accent' : 'neutral'));
    panels.append(panel);
  }
  container.append(panels);
}

function specialistStatus(specialist, routing, execution) {
  const error = execution?.error_code || specialist.error_code;
  const status = execution?.status || specialist.status;
  if (routing?.should_run === false || (!routing && ['no_usable_text', 'insufficient_evidence'].includes(error))) {
    return 'Skipped — insufficient evidence';
  }
  if (['missing_llm_provider', 'agent_provider_unavailable', 'provider_auth_failed',
    'provider_permission_denied', 'provider_model_or_endpoint_not_found'].includes(error)) return 'Unavailable';
  if (error === 'llm_incomplete_output') return 'Incomplete response';
  if (RESEARCH_TIMEOUTS.includes(error)) return 'Timed out';
  if (status === 'failed') return 'Failed';
  if (status === 'partial') return 'Completed with limitations';
  return status === 'complete' ? 'Completed' : 'Unavailable';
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

function evidenceWarnings(evidence) {
  const tests = [
    [({ source }) => source?.context_scope === 'repository', 'Repository-level evidence.', 'Includes repository-level evidence.'],
    [({ receipt }) => receipt.temporal_state === 'after_cutoff',
      'Observed after the cutoff. Current context only.', 'Includes observations after the cutoff for current context only.'],
    [({ receipt }) => ['unknown_availability', 'as_of_not_independently_verified'].includes(receipt.temporal_state),
      'Historical availability has not been verified.', 'Historical availability has not been verified for some sources.'],
  ];
  return tests.flatMap(([test, common, mixed]) => evidence.every(test) ? [common] : evidence.some(test) ? [mixed] : []);
}

function renderCitation(finding, receipt, source) {
  const scopes = { package: 'Package-level source', repository: 'Repository-level source', external: 'External context' };
  const temporalStates = {
    after_cutoff: 'Observed after the cutoff · current context only',
    unknown_availability: 'Historical availability unknown',
    as_of_not_independently_verified: 'Historical availability not independently verified',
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

function renderResearch(research, timings, grounded) {
  const container = $('research-result');
  container.replaceChildren();
  const routes = research.routing || [];
  const execution = research.execution || [];
  const specialists = research.specialists || [];
  const distinct = new Set([...grounded.values()].flat().map(({ insight }) => insight.statement.trim().replace(/\s+/g, ' ')));
  const completedTopics = (execution.length ? execution : specialists).filter((item) => item.status === 'complete').length;
  const skippedTopics = routes.length ? routes.filter((item) => !item.should_run).length
    : specialists.filter((item) => item.error_code === 'no_usable_text').length;
  const findingTopics = [...grounded.values()].filter((items) => items.length).length;
  const status = node('div', null, 'research-summary');
  status.append(node('strong', distinct.size + (distinct.size === 1 ? ' grounded finding' : ' grounded findings')
    + ' across ' + findingTopics + (findingTopics === 1 ? ' topic' : ' topics')),
    node('p', completedTopics + ' completed · ' + skippedTopics + ' skipped', 'muted'));
  container.append(status);
  const usefulGaps = new Set();
  const suggestedChecks = new Map();
  const summary = node('div', null, 'overview-facts');
  summary.append(
    row('Topics selected', count(routes.length ? routes.filter((item) => item.should_run).length : null)),
    row('Topics completed', count(completedTopics)),
    row('Topics skipped', count(skippedTopics)),
    row('AI requests', count(research.provider_calls)),
    row('Research execution time', duration(timings?.research_total_duration_ms)),
  );
  if (timings?.research_queue_duration_ms != null) {
    summary.append(row('Queue time', duration(timings.research_queue_duration_ms)));
  }
  const diagnostics = disclosure('Execution details');
  diagnostics.append(summary);
  for (const call of research.provider_diagnostics || []) {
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
  for (const specialist of specialists) {
    const kind = specialist.agent_kind;
    const panel = node('article', null, 'research-specialist');
    const route = routes.find((item) => item.agent_kind === kind);
    const run = execution.find((item) => item.agent_kind === kind);
    const name = SPECIALISTS[kind] || human(kind);
    const status = specialistStatus(specialist, route, run);
    const diagnostic = disclosure(name);
    diagnostic.append(row('Status', status));
    if (specialist.request_id) diagnostic.append(row('Request ID', specialist.request_id));
    if (run?.error_code || specialist.error_code) diagnostic.append(row('Error code', run?.error_code || specialist.error_code));
    diagnostics.append(diagnostic);
    const completed = route?.should_run !== false && ['complete', 'partial'].includes(run?.status || specialist.status);
    panel.append(node('h4', name), pill(status, completed || route?.should_run === false ? 'neutral' : 'warning'));
    if (!completed) {
      if (kind === 'alternatives_migration' && route?.should_run === false) {
        panel.append(node('p', 'No verified alternatives available. The collected evidence does not establish a suitable alternative or migration path.', 'muted'));
      }
      panels.append(panel);
      continue;
    }
    for (const gap of specialist.information_gaps || []) {
      if (gap.missing_information) usefulGaps.add(gap.missing_information);
    }
    for (const suggestion of specialist.enrichment_suggestions || []) {
      if (suggestion.objective) suggestedChecks.set(suggestion.objective, suggestion.rationale);
    }
    const items = grounded.get(specialist) || [];
    const warnings = items.map(({ evidence }) => evidenceWarnings(evidence));
    const shared = warnings.length > 1
      ? warnings[0].filter((warning) => !/^(?:Includes )|for some sources/.test(warning)
        && warnings.every((entry) => entry.includes(warning))) : [];
    if (shared.length) panel.append(node('p', shared.join(' '), 'finding-qualifier'));
    for (const [index, { insight, evidence }] of items.entries()) {
      const finding = node('div', null, 'research-finding');
      finding.append(node('p', evidenceText(insight.statement, evidence)),
        node('p', evidenceText(insight.limitation, evidence), 'muted'));
      const individual = warnings[index].filter((warning) => !shared.includes(warning));
      if (individual.length) finding.append(node('p', individual.join(' '), 'finding-qualifier'));
      const labels = [...new Set(evidence.map(({ source }) => EVIDENCE_LABELS[source?.native_record_type]).filter(Boolean))];
      const details = disclosure((labels.length ? labels.join(' · ') + ' · ' : '') + 'View evidence');
      for (const { receipt, source } of evidence) {
        const block = node('div', null, 'research-receipt');
        renderCitation(block, receipt, source);
        details.append(block);
      }
      finding.append(details);
      panel.append(finding);
    }
    if (!items.length) panel.append(node('p', kind === 'alternatives_migration'
      ? 'No verified alternatives available. The collected evidence does not establish a suitable alternative or migration path.'
      : 'This topic finished without a verified finding.', 'muted'));
    panels.append(panel);
  }
  if (panels.childElementCount && (distinct.size || !['failed', 'unavailable'].includes(research.overall_status))) container.append(panels);
  for (const [title, entries] of [
    ['What remains uncertain', [...usefulGaps].map((value) => [value, null])],
    ['Further investigation', [...suggestedChecks]],
  ]) {
    if (!entries.length) continue;
    const detail = disclosure(title);
    const list = node('ul');
    for (const [label, reason] of entries) {
      const item = node('li', label);
      if (reason) item.append(node('p', reason, 'muted'));
      list.append(item);
    }
    detail.append(list);
    container.append(detail);
  }
  container.append(diagnostics);
  if (research.limitations?.length) {
    const limitations = disclosure('Research limitations');
    const list = node('ul', null, 'limitations');
    for (const message of new Set(research.limitations)) list.append(node('li', message));
    limitations.append(list);
    container.append(limitations);
  }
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
  const state = entry.research;
  const preview = entry.job.research_preview;
  if (state.phase === 'complete' && state.result) {
    const result = state.result;
    if (result.overall_status === 'unavailable') return 'The AI provider is unavailable.';
    if (result.routing?.length && result.routing.every((item) => !item.should_run)) {
      return 'Not enough relevant evidence to generate insights.';
    }
    if (findingCount) {
      return result.overall_status === 'complete' ? 'Grounded findings available.'
        : 'Some topics could not be completed. Available findings are shown below.';
    }
    if (result.overall_status === 'failed') return 'AI Insights could not be generated. Your package report remains available.';
    return 'The analysis finished, but no supported findings were established.';
  }
  if (state.message) return state.message;
  return {
    submitting: 'Submitting analysis…',
    queued: 'Queued',
    running: 'Analyzing available evidence…',
    reconnecting: 'Reconnecting to analysis…',
    interrupted: 'Connection interrupted. The analysis may still be running on the server.',
    submit_interrupted: 'The submission could not be confirmed. You can submit again to check for a job.',
    failed: 'AI-assisted analysis could not finish. Your Quick Analysis remains available.',
    expired: 'This analysis session is no longer available on the server. Run a new analysis to request AI-assisted results.',
  }[state.phase] || (preview?.eligible_specialist_count === 0
    ? 'Not enough relevant evidence to generate insights.'
    : preview?.provider_configured === false ? 'AI-assisted analysis is unavailable on this server.' : '');
}

function renderResearchWorkspace(entry) {
  const supported = entry.job.source === 'orchestrator' && Array.isArray(entry.job.research_preview?.routing);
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
  $('research-new').hidden = !['failed', 'expired'].includes(state.phase);
  const findingCount = [...grounded.values()].reduce((sum, items) => sum + items.length, 0);
  const message = supported ? researchMessage(entry, findingCount) : 'AI analysis is unavailable for this report.';
  const overviewStatus = $('overview-research-status');
  if (overviewStatus) overviewStatus.textContent = message || 'Explore maintenance, functionality and alternatives using the collected evidence.';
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
  if (displayedResult) renderResearch(state.result, state.timings, grounded);
  else $('research-result').replaceChildren();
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
    state.phase = error.message === 'job_not_found' ? 'expired' : 'interrupted';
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
    if (['job_not_found', 'quick_analysis_required'].includes(error.message)) {
      entry.research.phase = 'expired';
    } else if (error.message === 'analysis_queue_full') {
      entry.research.phase = 'idle';
      entry.research.message = 'The analysis queue is full. Try again when a worker is available.';
    } else {
      entry.research.phase = 'submit_interrupted';
    }
    refreshResearch(entry);
    return;
  }
  if (JOB_PENDING.includes(entry.research.phase)) await pollResearch(entry);
});

$('research-new').addEventListener('click', () => {
  if (!activeEntry) return;
  $('identifier').value = activeEntry.job.report.package_id.replace(/^pypi:/, '');
  showMappingHint();
  $('identifier').focus();
});

async function submit(body) {
  if (busy || !apiConnected) return;
  lock(true);
  stopResearchPolling();
  activeEntry = null;
  renderHistory();
  closeJsonDrawer();
  setWorkspace(false);
  startTimer();
  const target = body.request?.identifier || 'synthetic example';
  showAnalysisProgress('Submitting analysis for ' + target + '…', 'busy');
  const controller = new AbortController();
  pollController = controller;
  try {
    let job = await api('/api/analyses', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body), signal: controller.signal,
    });
    const id = job.id;
    while (JOB_PENDING.includes(job.status)) {
      showAnalysisProgress(job.status === 'queued' ? 'Queued · ' + target
        : 'Analyzing ' + target + ' · Collecting and processing available evidence.', 'busy');
      await waitForPoll(controller.signal);
      if (controller.signal.aborted) return;
      job = await api(jobPath(id), { signal: controller.signal });
    }
    if (controller.signal.aborted) return;
    if (job.id !== id || job.status !== 'complete' || !job.report) throw new Error(job.error || 'invalid_api_response');
    const waitingTime = stopTimer();
    const tag = job.source === 'mock' ? scenarioLabels.get(body.scenario) || human(body.scenario) : '';
    const entry = {
      job, tag, waitingTime, requestedCutoff: body.request?.cutoff_at ?? null, research: { phase: 'idle' },
      time: new Date().toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', second: '2-digit' }),
    };
    sessionHistory.unshift(entry);
    const evicted = sessionHistory.length > 8 ? sessionHistory.pop() : null;
    if (!activeEntry || activeEntry === evicted) activateEntry(entry);
    else renderHistory();
    showQuickOutcome(activeEntry || entry);
  } catch (error) {
    if (controller.signal.aborted) return;
    stopTimer();
    const messages = {
      invalid_submission: 'Check the package, cutoff, and analysis options.',
      analysis_failed: 'Quick Analysis could not finish. Check the server configuration and try again.',
      analysis_queue_full: 'The analysis queue is full. Try again when a worker is available.',
      github_mapping_unresolved: 'No verified GitHub-to-PyPI mapping was found. Check the repository and package name.',
      github_package_selection_required: 'Enter the PyPI package for this GitHub repository.',
      cutoff_cannot_be_in_the_future: 'The cutoff must be at or before the current UTC time.',
    };
    showAnalysisProgress(messages[error.message] || 'Could not follow the analysis. Check that the local API is reachable.', 'error');
    if (error.message === 'github_package_selection_required' || error.message === 'github_mapping_unresolved') {
      showMappingHint();
      if (!$('mapping-field').hidden) $('package').focus();
    }
  } finally {
    stopTimer();
    lock(false);
    if (pollController === controller) pollController = null;
  }
}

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
    const outcome = analysisOutcome(item.job);
    btn.append(
      node('strong', item.job.source === 'mock' ? item.tag : pkg),
      node('span', version ? 'Version ' + version : null, 'history-version'),
      node('span', outcome.label + ' · ' + item.time, 'history-item-sub')
    );
    btn.addEventListener('click', () => {
      activateEntry(item);
      if (!busy && item.job.source === 'orchestrator') {
        $('identifier').value = pkg;
        showMappingHint();
      }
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
  if ($('cutoff').value) request.cutoff_at = new Date(`${$('cutoff').value}Z`).toISOString();
  submit({ source: 'orchestrator', request });
});

function isRepositoryIdentifier(value) {
  const match = /^(https:\/\/github\.com\/)?([a-z0-9][a-z0-9-]{0,38}\/[a-z0-9_.-]+)(\/)?$/i.exec(value);
  if (!match || (match[3] && !match[1])) return false;
  const repository = match[2].split('/')[1].toLowerCase();
  return repository !== '.' && repository !== '..' && !repository.endsWith('.git');
}

function showMappingHint() {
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

function setWorkspace(showReport) {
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
      showAnalysisProgress('', 'idle');
      $('analysis-form').reset();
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
  version.textContent = 'Observed version ' + (pkg?.version || '');
  const demo = $('report-scenario-badge');
  demo.hidden = !reportScenarioLabel;
  demo.textContent = reportScenarioLabel;
  $('synthetic-notice').hidden = !(reportSource === 'mock' || report.package_id === 'pypi:synthetic-demo');
  const { requestedCutoff } = activeEntry;
  const historical = report.purpose === 'retrospective_analysis' || requestedCutoff != null;
  $('report-context').textContent = historical
    ? 'Historical cutoff ' + date(requestedCutoff ?? report.cutoff_at) + (pkg?.version ? ' · Version shown as observed ' + shortDate(pkg.source?.retrieved_at) : '')
    : 'Analysis cutoff ' + date(report.cutoff_at);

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
  $('report-subtitle').replaceChildren(pill(status.label, status.tone), node('span', status.message));
  renderOverview(job);
  renderActivity(job);
  renderOutcome();
  renderMaintenance();
  renderObservedIndicators(job.features || {});
  $('impact-card').hidden = !report.dependency_impact;
  if (report.dependency_impact) renderImpact();
  renderDataQuality(job);
  renderResearchWorkspace(activeEntry);
  renderDetails();
}

const PREDICTION_REASONS = {
  model_not_configured: 'An approved prediction model has not been configured.',
  model_load_failed: 'The registered model could not be loaded for this analysis.',
  model_release_gates_not_met: 'The registered model has not been approved for scoring.',
  model_policy_unavailable: 'The registered model lacks an approved analysis policy.',
  model_unavailable_at_decision: 'An eligible model was not available at the analysis decision time.',
  feature_schema_mismatch: 'The available measurements are incompatible with the registered model.',
  unsupported_feature_set: 'The registered model uses an unsupported set of measurements.',
  outside_calibrated_feature_profile: 'This package is outside the model’s calibrated input range.',
  unsupported_repository: 'This repository is outside the supported analysis scope.',
  mapping_unavailable_at_cutoff: 'The PyPI-to-repository mapping could not be verified at the analysis cutoff.',
  core_history_unverified: 'The model requires source observations that can be verified at the analysis cutoff.',
  no_verified_package_repository_mapping: 'A verified PyPI-to-repository mapping is required for this prediction.',
  package_repository_mapping_unresolved: 'A verified PyPI-to-repository mapping is required for this prediction.',
  requested_repository_does_not_match_package: 'The selected PyPI package maps to a different repository.',
  package_scope_unverified: 'The available repository activity could not be attributed to this package.',
  no_usable_core_features: 'The available observations do not provide the measurements needed at the cutoff.',
  reviewed_core_input_unavailable: 'The server has no reviewed analysis input for this package and cutoff.',
  core_features_unavailable: 'The required package measurements could not be built.',
  snapshot_raw_lineage_unavailable: 'The measurements could not be linked to their original observations.',
  pypi_evidence_unavailable: 'PyPI metadata could not be retrieved. Check the package name or try again when PyPI is reachable.',
  collection_stage_failed: 'Package data collection could not finish.',
  collection_failed: 'Package data collection could not finish.',
  collection_or_core_analysis_failed: 'Package observations could not be prepared for prediction.',
};

function maintenanceHeadline() {
  if (report.result_status === 'already_abandoned') return 'Official cessation confirmed';
  if (report.result_status === 'scheduled_cessation') return 'Official cessation scheduled';
  if (report.result_status === 'predicted') return 'Prediction available';
  return 'Prediction unavailable';
}

function renderOutcome() {
  const card = $('outcome');
  card.replaceChildren(node('h3', '12-month maintenance outlook'));
  if (report.result_status !== 'predicted') {
    const official = Boolean(report.official_status);
    const reason = official ? 'An official status record takes precedence over a model estimate.'
      : PREDICTION_REASONS[report.reason_code] || 'The available analysis did not support a model estimate.';
    card.append(node('strong', 'Prediction unavailable', 'result-label'), node('p', reason, 'muted'));
    return;
  }
  const { probability, risk_level: risk } = report.prediction;
  const pct = probability * 100;
  const value = node('div', null, 'prediction-value');
  value.append(node('strong', formatPercent(probability)), pill(human(risk) + ' risk',
    risk === 'high' ? 'danger' : risk === 'moderate' ? 'warning' : 'neutral'));
  const gauge = node('div', null, 'probability-scale');
  const scale = node('meter');
  scale.max = 100;
  scale.value = pct;
  scale.setAttribute('aria-label', 'Estimated probability of maintenance cessation');
  const units = node('div', null, 'axis-labels');
  units.append(node('span', '0%'), node('span', '100%'));
  gauge.append(scale, units);
  card.append(value, node('p', 'Estimated probability of maintenance cessation by ' + shortDate(report.horizon_end_at) + '.'),
    gauge, node('p', 'This estimate depends on the model population and evidence available at the cutoff.', 'muted'));
  if (report.enhanced_status === 'fallback') card.append(node('p', 'This estimate uses standard analysis.', 'muted'));
}

function renderMaintenance() {
  const card = $('maintenance-status');
  card.replaceChildren(node('h3', 'Verified official status'));
  const official = report.official_status;
  if (!official) {
    card.append(pill('Unverified', 'neutral'),
      node('p', 'No independently verified official maintenance status is available at the cutoff.', 'muted'));
    return;
  }
  card.append(pill(maintenanceHeadline(), report.result_status === 'scheduled_cessation' ? 'warning' : 'danger'),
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
    row('Ledger revision', official.ledger_revision));
  card.append(evidence);
}

function renderObservedIndicators(features) {
  const card = $('observed-indicators');
  const measurements = [...RELEASE_METRICS.slice(0, 3), RELEASE_METRICS[5], ...REPOSITORY_METRICS];
  card.replaceChildren(node('h3', 'Observed indicators'));
  const facts = featureFacts(features, measurements);
  card.append(facts.childElementCount ? facts
    : node('p', 'No eligible measurements are available for this cutoff.', 'muted'));
}

function renderMetadata(parent) {
  const card = node('div', null, 'model-subcard');
  card.append(node('h3', 'Analysis context'));

  const flow = node('div', null, 'mode-flow');
  flow.append(
    node('span', report.mode_requested, 'mode-chip'),
    node('span', '→', 'mode-arrow'),
    node('span', report.mode_used || 'NO MODEL', 'mode-chip'),
    pill(human(report.enhanced_status), report.enhanced_status === 'used' ? 'good' : report.enhanced_status === 'fallback' ? 'warning' : 'neutral')
  );
  card.append(flow);

  if (report.fallback_reason) {
    card.append(node('p', `Fallback: ${human(report.fallback_reason)}`, 'detail-note'));
  }

  card.append(
    row('Purpose', human(report.purpose)),
    row('Report schema version', report.schema_version),
    row('Applicability', human(report.applicability.status)),
    row('External insights', human(report.external_insights_status)),
    row('Mapping scope', human(report.mapping?.scope_quality))
  );
  if (report.mapping?.repo_id) {
    card.append(row('Repository', report.mapping.repo_id));
  }
  if (report.external_insights_reason) {
    card.append(row('External insights reason', report.external_insights_reason));
  }
  if (report.reason_code) card.append(row('Prediction reason code', report.reason_code));
  parent.append(card);
}

function renderImpact() {
  const card = $('impact-card');
  const impact = report.dependency_impact;
  card.replaceChildren(node('h3', 'Dependency impact'));
  if (impact.impact_status === 'unavailable') {
    card.append(node('p', impact.missing_reason ? human(impact.missing_reason) : 'Dependency measurements are unavailable.', 'muted'));
    return;
  }
  const prefix = impact.counts_are_lower_bounds ? '≥ ' : '';
  const grid = node('div', null, 'overview-facts');
  for (const [label, value] of [['Direct dependents', impact.direct_dependents], ['Transitive dependents', impact.transitive_dependents]]) {
    grid.append(row(label, value == null ? 'Unavailable' : prefix + count(value)));
  }
  card.append(grid, node('p', 'Observed in the ' + impact.corpus_id + ' corpus as of ' + shortDate(impact.graph_as_of) + '.', 'muted'));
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
    let index = tabs.indexOf(tab);
    if (event.key === 'ArrowRight') index = (index + 1) % tabs.length;
    else if (event.key === 'ArrowLeft') index = (index + tabs.length - 1) % tabs.length;
    else if (event.key === 'Home') index = 0;
    else if (event.key === 'End') index = tabs.length - 1;
    else return;
    event.preventDefault();
    selectTab(tabs[index], true);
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
  if (report.reason_code) context.append(row('Reason code', report.reason_code));
  detail.append(context);
  for (const [label, renderSection] of [
    ['Evidence', renderEvidence], ['Data coverage', renderCoverage],
    ['Sources and cutoff', renderSources], ['Model and limitations', renderModel],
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
      row('Ledger revision', official.ledger_revision),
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
        node('span', ` · Offsets ${citation.start_offset}–${citation.end_offset} · Event ${date(evidence.event_at)}`)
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

function renderCoverage(parent) {
  heading(parent, 'Coverage & missingness', 'Unknown counts remain unknown. Completeness and historical validity are separate checks.');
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
  for (const text of ['Stage / source', 'Status', 'Source census', 'History', 'Observed', 'Processed / eligible']) {
    tr.append(node('th', text));
  }
  head.append(tr);
  table.append(head);

  const body = node('tbody');
  for (const cov of report.coverage) {
    const rowEl = node('tr');
    const first = node('td', cov.coverage_id);
    first.append(node('small', `${cov.stage} · ${cov.source_ids.join(', ') || 'No sources'}`));
    if (cov.window) first.append(node('small', `${date(cov.window.start_at)} – ${date(cov.window.end_at)}`));
    if (cov.missing_reason) first.append(node('small', human(cov.missing_reason)));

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
  heading(parent, 'Source provenance & cutoff', 'Retrieval time alone does not establish historical availability.');

  const banner = node('div', null, 'cutoff-banner');
  const left = node('div');
  left.append(node('span', 'Strict analysis cutoff: '), node('strong', date(report.cutoff_at)));
  const right = node('div');
  right.append(node('span', 'Forecast horizon end: '), node('strong', date(report.horizon_end_at)));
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
  heading(parent, 'Model context & limitations', 'Use the report within its declared population, time boundary and evidence coverage.');
  renderMetadata(parent);

  if (report.result_status === 'predicted') {
    if (report.prediction && report.core_prediction) {
      const deltaCard = node('div', null, 'model-delta-card');
      const p1 = report.prediction.probability * 100;
      const p0 = report.core_prediction.probability * 100;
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
      parent.append(deltaCard);
    }

    const grid = node('div', null, 'model-cards-grid');
    for (const [label, prediction] of [['Selected prediction', report.prediction], ['CORE baseline', report.core_prediction]]) {
      if (!prediction) continue;
      const m = prediction.model;
      const card = node('div', null, 'model-subcard');
      card.append(
        node('h3', label),
        row('Model', `${m.model_id} / ${m.model_version}`),
        row('Feature set', m.feature_set),
        row('Calibration', m.calibration_version),
        row('Risk thresholds', m.risk_threshold_version),
        row('Training pop.', m.training_population),
        row('Calibration pop.', m.calibration_population),
        row('Frozen at', date(m.frozen_at)),
        row('Probability', `${(prediction.probability * 100).toFixed(1)}%`)
      );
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
  try {
    const health = await api('/api/health');
    $('connection').textContent = 'API connected';
    $('connection').className = 'connection online';
    apiConnected = true;
    lock(busy);
    if (activeEntry) renderResearchWorkspace(activeEntry);
    $('reconnect-api').hidden = true;
    if ($('pipeline-bar').dataset.state === 'offline') showAnalysisProgress('', 'idle');
    const { scenarios } = await api('/api/scenarios');
    const pills = $('scenario-pills');
    pills.replaceChildren();
    scenarioLabels.clear();
    if (health.prepared_demo_available === true) {
      const button = node('button', 'Use synthetic-demo package', 'preset-chip');
      button.type = 'button';
      button.dataset.fill = 'synthetic-demo';
      button.disabled = busy;
      pills.append(button);
    }
    for (const { id, label } of scenarios) {
      scenarioLabels.set(id, label);
      const button = node('button', label, 'preset-chip');
      button.type = 'button';
      button.dataset.scenario = id;
      button.disabled = busy;
      pills.append(button);
    }
    $('demo-bar').hidden = !pills.childElementCount;
  } catch {
    $('connection').textContent = 'API offline';
    $('connection').className = 'connection offline';
    apiConnected = false;
    lock(busy);
    $('reconnect-api').hidden = false;
    $('demo-bar').hidden = true;
    if (!busy && !activeEntry) showAnalysisProgress('Cannot connect to the RepoSeer API. Check that the local backend is running.', 'offline');
  }
}
$('reconnect-api').addEventListener('click', connect);
connect();
