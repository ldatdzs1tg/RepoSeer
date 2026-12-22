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
let selectedTab = 'evidence';
let evidenceFilter = 'all';
let evidenceQuery = '';
let busy = false;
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
  maintenance_lifecycle: ['Maintenance & Lifecycle', 'Reviews maintenance policy, support, and lifecycle statements.'],
  functional_trend_demand: ['Functional Trend & Demand', 'Reviews capabilities, use cases, and evidence of demand.'],
  alternatives_migration: ['Alternatives & Migration', 'Reviews comparisons, compatibility, and migration evidence.'],
};
const JOB_PENDING = ['queued', 'running'];
const RESEARCH_TIMEOUTS = ['provider_timeout', 'llm_timeout', 'research_deadline_exceeded'];
const duration = (ms) => (typeof ms === 'number' ? (ms / 1000).toFixed(1) + 's' : 'Unknown');
const scrollBehavior = () => window.matchMedia('(prefers-reduced-motion: reduce)').matches ? 'auto' : 'smooth';


// ============================================================================
// Ambient Floating Particles (Luminous sparks in dark, soft blue bokeh in light)
// ============================================================================
function initParticles() {
  const container = $('ambient-particles');
  if (!container) return;
  const countDots = 28;
  for (let i = 0; i < countDots; i++) {
    const dot = node('span', null, i % 3 === 0 ? 'ambient-dot alt' : 'ambient-dot');
    const x = ((i * 37.3 + 11) % 96) + 2;
    const y = ((i * 53.7 + 7) % 92) + 4;
    const size = 2.5 + (i % 5) * 1.1;
    const dur = 7 + (i % 7) * 1.8;
    const delay = -((i * 1.9) % dur);
    const dx = ((i % 2 === 0 ? 1 : -1) * (14 + (i % 4) * 9));
    const dy = -(18 + (i % 5) * 10);
    dot.style.setProperty('--x', `${x.toFixed(1)}%`);
    dot.style.setProperty('--y', `${y.toFixed(1)}%`);
    dot.style.setProperty('--size', `${size.toFixed(1)}px`);
    dot.style.setProperty('--dur', `${dur.toFixed(1)}s`);
    dot.style.setProperty('--delay', `${delay.toFixed(1)}s`);
    dot.style.setProperty('--dx', `${dx}px`);
    dot.style.setProperty('--dy', `${dy}px`);
    container.append(dot);
  }
}
initParticles();

// ============================================================================
// Spotlight Mouse Glow (Global Cursor Aura + Card Spotlight)
// ============================================================================
const cursorGlow = $('cursor-glow');
const hideCursorGlow = () => cursorGlow?.classList.remove('visible');

document.addEventListener('pointermove', (event) => {
  if (cursorGlow && event.pointerType !== 'touch') {
    cursorGlow.style.transform = `translate3d(${event.clientX}px, ${event.clientY}px, 0)`;
    if (!cursorGlow.classList.contains('visible')) cursorGlow.classList.add('visible');
  }
  const card = event.target.closest('.spotlight-card');
  if (!card) return;
  const rect = card.getBoundingClientRect();
  card.style.setProperty('--mx', `${event.clientX - rect.left}px`);
  card.style.setProperty('--my', `${event.clientY - rect.top}px`);
});

// Native <select> / date pickers capture pointer events outside the DOM; fade aura cleanly while open.
document.addEventListener('pointerdown', (event) => {
  if (event.target.closest('select, input[type="datetime-local"]')) {
    hideCursorGlow();
  }
});

document.addEventListener('mouseout', (event) => {
  if (!event.relatedTarget) hideCursorGlow();
});
window.addEventListener('blur', hideCursorGlow);

// ============================================================================
// Theme Management (OS Auto on first load, Sun <-> Moon slide switch)
// ============================================================================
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

function animateNumber(element, target, decimals = 0, prefix = '') {
  const reduced = window.matchMedia('(prefers-reduced-motion: reduce)').matches;
  if (reduced || typeof target !== 'number' || Number.isNaN(target)) {
    element.textContent = `${prefix}${decimals ? target.toFixed(decimals) : count(target)}`;
    return;
  }
  const duration = 680;
  const start = performance.now();
  const tick = (now) => {
    const t = Math.min((now - start) / duration, 1);
    const eased = 1 - Math.pow(1 - t, 3);
    const val = target * eased;
    element.textContent = `${prefix}${decimals ? val.toFixed(decimals) : count(Math.round(val))}`;
    if (t < 1) requestAnimationFrame(tick);
  };
  requestAnimationFrame(tick);
}

// ============================================================================
// Pipeline Stepper & API
// ============================================================================
const PIPE_ORDER = ['submit', 'queued', 'running', 'complete'];

function setPipeline(step, message, state = '') {
  const bar = $('pipeline-bar');
  bar.dataset.state = state || (step === 'complete' ? 'complete' : 'idle');
  $('progress').className = `progress ${state}`.trim();
  $('progress').textContent = message;

  const nodes = bar.querySelectorAll('.pipe-node');
  const idx = PIPE_ORDER.indexOf(step);
  nodes.forEach((el, i) => {
    el.classList.remove('done', 'active', 'error');
    if (state === 'error') {
      if (i < idx) el.classList.add('done');
      else if (i === Math.max(idx, 0)) el.classList.add('error');
    } else if (step === 'complete') {
      el.classList.add('done');
    } else if (idx >= 0) {
      if (i < idx) el.classList.add('done');
      else if (i === idx) el.classList.add('active');
    }
  });
}

function startTimer() {
  startTimeMs = performance.now();
  const el = $('elapsed-timer');
  el.hidden = false;
  el.textContent = '0.0s';
  clearInterval(timerInterval);
  timerInterval = setInterval(() => {
    el.textContent = `${((performance.now() - startTimeMs) / 1000).toFixed(1)}s`;
  }, 100);
}

function stopTimer() {
  clearInterval(timerInterval);
  if (startTimeMs) {
    $('elapsed-timer').textContent = `${((performance.now() - startTimeMs) / 1000).toFixed(2)}s`;
  }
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
  $('analyze').disabled = value;
  const btnText = $('analyze').querySelector('.btn-text');
  if (btnText) btnText.textContent = value ? 'Analyzing…' : 'Analyze';
  document.querySelectorAll('.preset-chip, .launch-card').forEach((el) => { el.disabled = value; });
}

function disclosure(title, className = '') {
  const details = node('details', null, 'workspace-disclosure ' + className);
  details.append(node('summary', title));
  return details;
}

function renderOverview(job) {
  const overview = $('package-overview');
  overview.hidden = !job;
  overview.replaceChildren();
  if (!job) return;
  const pkg = job.package;
  const facts = node('div', null, 'overview-facts');
  facts.append(row('Package', report.package_id.replace(/^pypi:/, '')));
  if (pkg) {
    facts.append(row('Observed version', pkg.version ?? 'Unknown'),
      row('Versions listed in PyPI history', count(pkg.release_count)),
      row('Latest observed PyPI upload', date(pkg.latest_upload_at)),
      row('PyPI observations retrieved', date(pkg.source?.retrieved_at)));
  }
  if (job.timings?.quick_total_duration_ms != null) {
    facts.append(row('Quick Analysis time', duration(job.timings.quick_total_duration_ms)));
  }
  overview.append(node('h3', 'Package overview'), facts);
  const links = node('div', null, 'research-actions');
  if (job.repository_url) links.append(link(job.repository_url, 'Verified repository'));
  if (pkg?.source?.source_url) links.append(link(pkg.source.source_url, 'PyPI metadata'));
  if (links.childElementCount) overview.append(links);
  if (pkg?.description) {
    const text = node('p', pkg.description, 'research-quote');
    if (pkg.description.length > 280) {
      const more = disclosure('Show more');
      const excerpt = node('p', pkg.description.slice(0, 280) + '…', 'research-quote');
      more.append(text);
      more.addEventListener('toggle', () => {
        more.firstElementChild.textContent = more.open ? 'Show less' : 'Show more';
        excerpt.hidden = more.open;
      });
      overview.append(excerpt, more);
    } else {
      overview.append(text);
    }
  }
  const features = Object.entries(job.features || {});
  if (features.length) {
    const more = disclosure('Available quantitative features');
    const grid = node('div', null, 'overview-facts');
    for (const [name, value] of features) grid.append(row(human(name), count(value)));
    more.append(grid);
    overview.append(more);
  }
}

function renderDataQuality(preview) {
  const section = $('data-quality');
  const core = report.coverage.filter((item) => item.stage === 'core');
  const complete = core.filter((item) => item.status === 'complete').length;
  const coverage = core.length && complete === core.length ? 'Available'
    : complete || core.some((item) => item.status === 'partial') ? 'Partial coverage' : 'Insufficient evidence';
  const historyUnverified = report.result_status === 'mapping_history_unverified'
    || report.coverage.some((item) => item.historical_validity === 'unverified');
  const summary = node('div', null, 'quality-summary');
  summary.append(pill('Quantitative data · ' + coverage),
    pill(report.mapping ? 'Repository mapping available' : 'Repository mapping unavailable'));
  if (historyUnverified) summary.append(pill('Historical validity unverified', 'warning'));
  if (report.reason_code?.startsWith('model_')) summary.append(pill('Model unavailable', 'warning'));
  section.replaceChildren(node('h3', 'Data quality'), summary);

  const gaps = preview?.data_gaps || [];
  const details = disclosure('Coverage and remaining gaps', 'quality-groups');
  const groups = {
    quantitative_coverage: 'Quantitative coverage',
    historical: 'Historical evidence',
    model_availability: 'Prediction availability',
    maintenance_evidence: 'Maintenance evidence',
    functional_context: 'Functional context',
    migration_evidence: 'Migration evidence',
  };
  if (gaps.length) {
    for (const [key, title] of Object.entries(groups)) {
      const matches = gaps.filter((gap) => (
        gap.gap_code === 'historical_proof_missing' ? key === 'historical' : gap.category === key
      ));
      if (!matches.length) continue;
      const list = node('ul');
      for (const gap of matches) {
        const description = key === 'model_availability' && gap.gap_code === report.reason_code
          ? 'See Prediction above for the reason.' : gap.description;
        const item = node('li', description);
        if (key !== 'model_availability' && key !== 'quantitative_coverage' && key !== 'historical') {
          item.append(node('p', gap.actionable_with_available_evidence
            ? 'Can be investigated using available evidence.'
            : 'Requires additional evidence or independent verification.', 'muted'));
        }
        list.append(item);
      }
      details.append(node('h4', title), list);
    }
  } else {
    const list = node('ul');
    for (const item of report.coverage) {
      list.append(node('li', human(item.coverage_id) + ' · ' + human(item.status)));
    }
    for (const message of report.limitations) list.append(node('li', message));
    if (list.childElementCount) details.append(list);
  }
  if (details.childElementCount > 1) section.append(details);
}

function readiness(decision) {
  if (decision?.should_run) return 'Ready to analyze';
  if (decision?.reason_code === 'no_relevant_evidence') return 'Insufficient relevant evidence';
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
  for (const [kind, [name, responsibility]] of Object.entries(SPECIALISTS)) {
    const decision = preview.routing.find((item) => item.agent_kind === kind);
    const panel = node('article', null, 'research-specialist');
    const status = running && decision?.should_run ? 'Selected for analysis' : readiness(decision);
    panel.append(node('h4', name), pill(status, decision?.should_run ? 'accent' : 'neutral'),
      node('p', responsibility, 'muted'));
    if (decision) panel.append(node('p', count(decision.selected_source_count) + ' source texts selected', 'muted'));
    panels.append(panel);
  }
  container.append(node('p', preview.eligible_specialist_count + ' of ' + Object.keys(SPECIALISTS).length + ' specialists ready'), panels);
}

function specialistStatus(specialist, routing, execution) {
  const error = execution?.error_code || specialist.error_code;
  const status = execution?.status || specialist.status;
  if (routing?.should_run === false || ['no_usable_text', 'insufficient_evidence'].includes(error)) {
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

function renderCitation(finding, receipt, source) {
  const scopes = { package: 'Package-level source', repository: 'Repository-level source', external: 'External context' };
  const temporalStates = {
    after_cutoff: 'Observed after analysis cutoff',
    unknown_availability: 'Historical availability unknown',
    as_of_not_independently_verified: 'Historical availability not independently verified',
  };
  finding.append(node('blockquote', receipt.supporting_quote, 'research-quote'));
  for (const url of [source?.source_url, receipt.source_url, source?.provenance_url]) {
    const citation = link(url, 'Supporting source');
    if (citation.tagName === 'A') {
      finding.append(citation);
      break;
    }
  }
  const context = [
    source?.native_record_type && human(source.native_record_type),
    scopes[source?.context_scope],
    source?.retrieved_at && 'Observed ' + date(source.retrieved_at),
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

function renderResearch(research, timings) {
  const container = $('research-result');
  container.replaceChildren();
  const routes = research.routing || [];
  const execution = research.execution || [];
  const specialists = research.specialists || [];
  const summary = node('div', null, 'overview-facts');
  summary.append(
    row('Specialists selected', count(routes.length ? routes.filter((item) => item.should_run).length : null)),
    row('Specialists completed', count((execution.length ? execution : specialists).filter((item) => item.status === 'complete').length)),
    row('Specialists skipped', count(routes.length ? routes.filter((item) => !item.should_run).length
      : specialists.filter((item) => item.error_code === 'no_usable_text').length)),
    research.replay ? row('Live provider calls', count(research.live_provider_calls)) : row('Provider calls', count(research.provider_calls)),
    row('Analysis time', duration(timings?.research_total_duration_ms)),
  );
  if (timings?.research_queue_duration_ms != null) {
    summary.append(row('Queue time', duration(timings.research_queue_duration_ms)));
  }
  container.append(node('h3', research.replay ? 'Cached specialist assessment' : 'AI-assisted assessment'), summary);

  const panels = node('div', null, 'research-panels');
  const projected = new Set((research.report_evidence || []).map((item) => item.evidence_id));
  for (const specialist of specialists) {
    const kind = specialist.agent_kind;
    const panel = node('article', null, 'research-specialist');
    const route = routes.find((item) => item.agent_kind === kind);
    const run = execution.find((item) => item.agent_kind === kind);
    panel.append(node('h4', SPECIALISTS[kind]?.[0] || human(kind)), pill(specialistStatus(specialist, route, run)));
    for (const insight of specialist.insights || []) {
      const receipt = (research.grounding || []).find((item) => item.insight_id === insight.insight_id
        && item.agent_kind === kind && item.request_id === specialist.request_id
        && insight.source_refs.includes(item.source_ref) && item.supporting_quote);
      if (!receipt) continue;
      const sources = research.sources || [];
      const source = sources.find((item) => item.source_id === receipt.source_ref && item.agent_kind === kind)
        || sources.find((item) => item.source_id === receipt.source_ref && !item.agent_kind);
      const finding = node('div', null, 'research-finding');
      finding.append(node('p', research.replay ? 'Prepared finding from cached evidence' : 'Evidence-based AI interpretation', 'muted'), node('p', insight.statement),
        node('p', insight.limitation, 'muted'));
      renderCitation(finding, receipt, source);
      if (Array.isArray(research.report_evidence)) {
        finding.append(node('p', projected.has('agent:' + insight.insight_id)
          ? 'Has report-compatible evidence lineage.' : 'Supplemental research finding.', 'muted'));
      }
      panel.append(finding);
    }
    if (specialist.information_gaps?.length) {
      panel.append(node('h5', 'Information gaps'));
      for (const gap of specialist.information_gaps) {
        panel.append(node('p', gap.missing_information), node('p', gap.suggested_question, 'muted'));
      }
    }
    if (specialist.enrichment_suggestions?.length) {
      const further = disclosure('Suggested further investigation');
      further.append(node('p', 'These are suggested checks. No additional sources were collected.', 'muted'));
      for (const suggestion of specialist.enrichment_suggestions) {
        further.append(node('p', suggestion.objective), node('p', suggestion.rationale, 'muted'));
      }
      panel.append(further);
    }
    panels.append(panel);
  }
  container.append(panels);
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

function researchMessage(entry) {
  const state = entry.research;
  const preview = entry.job.research_preview;
  if (state.phase === 'complete' && state.result) {
    const result = state.result;
    if (result.routing?.length && result.routing.every((item) => !item.should_run)) {
      return 'No specialist had enough relevant evidence to run.';
    }
    return {
      complete: 'Analysis complete',
      partial: 'Analysis completed with limitations',
      unavailable: 'Analysis unavailable',
      failed: 'Analysis failed. Your Quick Analysis remains available.',
    }[result.overall_status] || 'Analysis returned a result.';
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
    ? 'No specialist had enough relevant evidence to run.'
    : preview?.provider_configured === false ? 'AI-assisted analysis is unavailable on this server.' : '');
}

function renderResearchWorkspace(entry) {
  const section = $('research-section');
  section.hidden = entry.job.source === 'mock';
  if (section.hidden) return;
  const state = entry.research;
  const preview = entry.job.research_preview;
  const active = ['submitting', 'queued', 'running', 'reconnecting'].includes(state.phase);
  const replay = entry.job.source === 'replay';
  $('research-heading').textContent = replay ? 'Specialist replay' : 'AI-assisted Analysis';
  const displayedResult = state.phase === 'complete' && state.result;
  $('research-preview').hidden = Boolean(displayedResult);
  if (!displayedResult) renderResearchPreview(preview, active);

  const button = $('research-start');
  button.hidden = ['complete', 'failed', 'expired'].includes(state.phase);
  button.disabled = active || preview?.eligible_specialist_count === 0 || preview?.provider_configured === false;
  button.textContent = state.phase === 'interrupted' ? 'Reconnect to analysis'
    : state.phase === 'submit_interrupted' ? 'Submit analysis again'
      : replay ? 'Replay specialist review' : 'Run AI-assisted Analysis';
  $('research-new').hidden = !['failed', 'expired'].includes(state.phase) && state.result?.overall_status !== 'failed';
  const message = researchMessage(entry);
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
  if (displayedResult) renderResearch(state.result, state.timings);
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
    if (job.research && entry.job.source === 'orchestrator') refreshDependencies();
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

async function submit(body, labelHint = '') {
  if (busy) return;
  lock(true);
  stopResearchPolling();
  activeEntry = null;
  renderHistory();
  closeJsonDrawer();
  $('report').hidden = true;
  startTimer();
  setPipeline('submit', 'Submitting Quick Analysis…', 'busy');
  const controller = new AbortController();
  pollController = controller;
  let lastStep = 'submit';
  try {
    let job = await api('/api/analyses', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body), signal: controller.signal,
    });
    const id = job.id;
    while (JOB_PENDING.includes(job.status)) {
      lastStep = job.status;
      setPipeline(job.status, job.status === 'queued' ? 'Queued · Waiting for Quick Analysis.'
        : 'Analyzing available package data…', 'busy');
      await waitForPoll(controller.signal);
      if (controller.signal.aborted) return;
      job = await api(jobPath(id), { signal: controller.signal });
    }
    if (controller.signal.aborted) return;
    if (job.id !== id || job.status !== 'complete' || !job.report) throw new Error(job.error || 'invalid_api_response');
    const tag = job.source === 'mock' ? scenarioLabels.get(body.scenario) || human(body.scenario)
      : labelHint || job.report.mode_used || job.report.result_status;
    const entry = {
      job, tag, research: { phase: 'idle' },
      time: new Date().toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', second: '2-digit' }),
    };
    sessionHistory.unshift(entry);
    const evicted = sessionHistory.length > 8 ? sessionHistory.pop() : null;
    if (!activeEntry || activeEntry === evicted) activateEntry(entry);
    else renderHistory();
    const message = { mock: 'Synthetic example loaded.', replay: 'Cached package replay loaded.' }[job.source]
      || 'Quick Analysis complete.';
    setPipeline('complete', message, '');
  } catch (error) {
    if (controller.signal.aborted) return;
    const messages = {
      invalid_submission: 'Check the package, cutoff, and analysis options.',
      analysis_failed: 'Quick Analysis could not finish. Check the server configuration and try again.',
      analysis_queue_full: 'The analysis queue is full. Try again when a worker is available.',
      github_mapping_unresolved: 'No verified GitHub-to-PyPI mapping was found. Check the repository and package name.',
      github_package_selection_required: 'Enter the PyPI package for this GitHub repository.',
      cutoff_cannot_be_in_the_future: 'The cutoff must be at or before the current UTC time.',
    };
    setPipeline(lastStep, messages[error.message] || 'Could not follow Quick Analysis. Check that the local API is reachable.', 'error');
    if (error.message === 'github_package_selection_required' || error.message === 'github_mapping_unresolved') {
      $('advanced-options').open = true;
      $('package').focus();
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
  render();
  renderHistory();
  if (entry.research.id && JOB_PENDING.includes(entry.research.phase)) pollResearch(entry);
}

function renderHistory() {
  const section = $('history-section');
  const list = $('history-list');
  $('history-count').textContent = sessionHistory.length;
  section.hidden = !sessionHistory.length;
  list.replaceChildren();

  for (const item of sessionHistory) {
    const btn = node('button', null, item === activeEntry ? 'history-item active' : 'history-item');
    btn.type = 'button';
    if (item === activeEntry) btn.setAttribute('aria-current', 'true');
    const meta = node('div', null, 'history-item-meta');
    const pkgName = item.job.report.package_id.replace(/^pypi:/, '');
    const primaryTitle = item.job.source === 'mock' ? item.tag : pkgName;
    const subTitle = item.job.source === 'mock' ? `${pkgName} · ${item.time}` : `${human(item.tag)} · ${item.time}`;
    meta.append(
      node('span', primaryTitle, 'history-item-pkg'),
      node('span', subTitle, 'history-item-sub')
    );

    let badgeText = human(item.job.report.result_status);
    let badgeKind = '';
    if (item.job.report.result_status === 'predicted') {
      badgeText = `${(item.job.report.prediction.probability * 100).toFixed(0)}%`;
      badgeKind = item.job.report.prediction.risk_level || '';
    } else if (item.job.report.result_status === 'already_abandoned') {
      badgeText = 'Ceased';
      badgeKind = 'high';
    } else if (item.job.report.result_status === 'scheduled_cessation') {
      badgeText = 'Sched.';
      badgeKind = 'moderate';
    } else {
      badgeText = 'N/A';
    }
    btn.append(meta, node('span', badgeText, `history-badge ${badgeKind}`.trim()));
    btn.addEventListener('click', () => {
      activateEntry(item);
      $('report').scrollIntoView({ behavior: scrollBehavior(), block: 'start' });
      $('history-list').querySelector('[aria-current="true"]')?.focus({ preventScroll: true });
    });
    list.append(btn);
  }
}

// ============================================================================
// Form, Shortcuts, Presets & Navigation
// ============================================================================
$('analysis-form').addEventListener('submit', (event) => {
  event.preventDefault();
  const identifier = $('identifier').value.trim();
  if (!identifier) {
    $('identifier').setCustomValidity('Enter a PyPI package or GitHub repository URL.');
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
  if ($('package').value.trim()) request.package_name = $('package').value.trim();
  if ($('cutoff').value) request.cutoff_at = new Date(`${$('cutoff').value}Z`).toISOString();
  submit({ source: 'orchestrator', request }, request.mode_requested);
});

function showMappingHint() {
  $('identifier').setCustomValidity('');
  $('mapping-hint').hidden = !/^https?:\/\/github\.com\//i.test($('identifier').value.trim());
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
  } else if (event.key === 'Escape' && !$('json-drawer').hidden) {
    closeJsonDrawer();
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
    submit({ source: 'mock', scenario: sc }, sc);
  }
});

$('cached-replay-start').addEventListener('click', (event) => {
  submit({ source: 'replay', scenario: event.currentTarget.dataset.replay }, 'Cached replay');
});

$('sidebar-report-link')?.addEventListener('click', (e) => {
  e.preventDefault();
  if (report && !$('report').hidden) {
    $('report').scrollIntoView({ behavior: scrollBehavior() });
  }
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
  $('report').hidden = false;
  $('nav-report-status').hidden = false;
  $('sidebar-json-btn').disabled = false;
  $('breadcrumb-current').textContent = report.package_id;

  $('report-package').textContent = report.package_id.replace(/^pypi:/, '');
  const scenarioBadge = $('report-scenario-badge');
  if (reportScenarioLabel) {
    scenarioBadge.textContent = reportScenarioLabel;
    scenarioBadge.hidden = false;
  } else {
    scenarioBadge.hidden = true;
  }
  $('report-context').textContent = { mock: 'Demo report', replay: 'Cached package replay' }[reportSource]
    || 'Quick Analysis';
  $('report-subtitle').textContent = `Cutoff ${date(report.cutoff_at)} · Generated ${date(report.generated_at)}`;
  $('synthetic-notice').hidden = !(reportSource === 'mock' || report.package_id === 'pypi:synthetic-demo');
  const replay = activeEntry.job.replay;
  $('replay-notice').hidden = !replay;
  $('replay-notice').textContent = replay
    ? `Historical snapshot with cached publisher evidence observed ${shortDate(replay.evidence_observed_at)} UTC. Later evidence is supplemental. Specialist findings are prepared for offline playback.`
    : '';

  $('evidence-count').textContent = report.evidence.length;
  $('coverage-count').textContent = report.coverage.length;
  $('sources-count').textContent = report.sources.length;

  renderOverview(reportSource === 'mock' ? null : activeEntry.job);
  renderOutcome();
  renderMaintenance();
  renderExperimentalModelA(activeEntry.job.experimental_model_a);
  renderResearchModels(activeEntry.job.research_models, activeEntry.job.research_models_error);
  $('impact-card').hidden = !report.dependency_impact;
  if (report.dependency_impact) renderImpact();
  renderDataQuality(activeEntry.job.research_preview);
  renderResearchWorkspace(activeEntry);
  renderDetails();
}

function buildRadialGauge(probability, riskLevel) {
  const clamped = Math.min(Math.max(probability, 0), 1);
  const pct = clamped * 100;
  const wrap = node('div', null, 'gauge-wrap');
  const svg = svgEl('svg', { class: 'risk-gauge-svg', viewBox: '0 0 220 132', role: 'img', 'aria-label': `${pct.toFixed(1)}% estimated 12-month cessation probability` });

  const defs = svgEl('defs');
  const addGrad = (id, c1, c2) => {
    const g = svgEl('linearGradient', { id, x1: '0%', y1: '0%', x2: '100%', y2: '0%' });
    g.append(svgEl('stop', { offset: '0%', 'stop-color': c1 }), svgEl('stop', { offset: '100%', 'stop-color': c2 }));
    defs.append(g);
  };
  addGrad('gauge-low', '#34d399', '#059669');
  addGrad('gauge-mod', '#fbbf24', '#ea580c');
  addGrad('gauge-high', '#fb7185', '#dc2626');
  svg.append(defs);

  // Semi-circle arc from (24, 112) to (196, 112), radius 86
  const r = 86;
  const arcLen = Math.PI * r;
  const d = 'M 24 112 A 86 86 0 0 1 196 112';

  svg.append(svgEl('path', { d, class: 'gauge-track' }));

  const levelClass = ['low', 'moderate', 'high'].includes(riskLevel) ? riskLevel : (pct < 35 ? 'low' : pct < 70 ? 'moderate' : 'high');
  const arc = svgEl('path', {
    d,
    class: `gauge-arc ${levelClass}`,
    'stroke-dasharray': arcLen.toFixed(2),
    'stroke-dashoffset': arcLen.toFixed(2),
  });
  svg.append(arc);

  // Tick labels 0% and 100%
  svg.append(
    svgEl('text', { x: 18, y: 129, class: 'gauge-sub-text', 'text-anchor': 'start' }, '0%'),
    svgEl('text', { x: 110, y: 15, class: 'gauge-sub-text', 'text-anchor': 'middle' }, '50%'),
    svgEl('text', { x: 202, y: 129, class: 'gauge-sub-text', 'text-anchor': 'end' }, '100%')
  );

  const valText = svgEl('text', { x: 105, y: 94, class: 'gauge-value-text', 'text-anchor': 'middle' }, '0.0');
  const unitText = svgEl('text', { x: 154, y: 88, class: 'gauge-unit-text', 'text-anchor': 'start' }, '%');
  const subText = svgEl('text', { x: 110, y: 114, class: 'gauge-sub-text', 'text-anchor': 'middle' }, 'CESSATION PROB.');
  svg.append(valText, unitText, subText);

  wrap.append(svg);

  // Animate arc & counter on next frame
  requestAnimationFrame(() => {
    const offset = arcLen * (1 - clamped);
    arc.style.strokeDashoffset = offset.toFixed(2);
    animateNumber(valText, pct, 1);
  });

  return wrap;
}

const PREDICTION_REASONS = {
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
  github_rate_limited: 'GitHub is temporarily rate limited. Retry later or use the cached replay.',
  collection_stage_failed: 'Package data collection could not finish.',
  collection_failed: 'Package data collection could not finish.',
  collection_or_core_analysis_failed: 'Package observations could not be prepared for prediction.',
};

function renderOutcome() {
  const card = $('outcome');
  card.replaceChildren(node('span', '12-MONTH MAINTENANCE PREDICTION', 'card-label'));
  if (report.result_status !== 'predicted') {
    const official = ['already_abandoned', 'scheduled_cessation'].includes(report.result_status);
    const reason = official ? 'An official cessation record takes precedence over a model estimate.'
      : PREDICTION_REASONS[report.reason_code] || 'The available analysis did not support a model estimate.';
    card.append(node('h3', 'Prediction unavailable'), node('p', reason, 'muted'));
    return;
  }

  const { probability, risk_level: risk } = report.prediction;
  const tone = risk === 'low' ? 'good' : risk === 'high' ? 'danger' : 'warning';
  const center = node('div', null, 'outcome-center');
  center.append(pill(human(risk) + ' risk', tone),
    node('p', 'Estimated maintenance cessation probability by ' + shortDate(report.horizon_end_at) + '.'));
  if (report.enhanced_status === 'fallback' && report.mode_used === 'CORE') {
    center.append(node('p', 'The experimental mode was unavailable. This estimate uses standard analysis.', 'muted'));
  }
  card.append(buildRadialGauge(probability, risk), center);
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

function renderMaintenance() {
  const card = $('maintenance-status');
  card.replaceChildren(node('span', 'MAINTENANCE STATUS', 'card-label'));
  if (!['already_abandoned', 'scheduled_cessation'].includes(report.result_status)) {
    card.append(node('h3', 'Official status unverified'));
    return;
  }
  const isAbandoned = report.result_status === 'already_abandoned';
  const emblem = node('div', null, `status-emblem ${isAbandoned ? 'danger' : 'warning'}`);
  const icon = svgEl('svg', { width: 22, height: 22, viewBox: '0 0 24 24', fill: 'none', stroke: 'currentColor', 'stroke-width': 2, 'stroke-linecap': 'round', 'stroke-linejoin': 'round' });
  if (isAbandoned) {
    icon.append(svgEl('circle', { cx: 12, cy: 12, r: 10 }), svgEl('line', { x1: 15, y1: 9, x2: 9, y2: 15 }), svgEl('line', { x1: 9, y1: 9, x2: 15, y2: 15 }));
  } else {
    icon.append(svgEl('circle', { cx: 12, cy: 12, r: 10 }), svgEl('polyline', { points: '12 6 12 12 16 14' }));
  }
  emblem.append(icon);

  card.append(
    emblem,
    node('h3', isAbandoned ? 'Known cessation' : 'Scheduled cessation'),
    pill(human(report.official_status.event_type), isAbandoned ? 'danger' : 'warning')
  );

  if (report.result_status === 'scheduled_cessation') {
    const box = node('div', null, 'horizon-timeline');
    const cutoffMs = new Date(report.cutoff_at).getTime();
    const effMs = new Date(report.official_status.effective_at).getTime();
    const endMs = new Date(report.horizon_end_at).getTime();
    const ratio = endMs > cutoffMs ? Math.min(Math.max((effMs - cutoffMs) / (endMs - cutoffMs), 0.08), 1) : 0.5;
    box.append(node('strong', report.within_horizon ? 'Within the 12-month horizon' : 'Outside the 12-month horizon'));
    const bar = node('div', null, 'horizon-bar');
    const fill = node('div', null, 'horizon-bar-fill');
    fill.style.width = `${(ratio * 100).toFixed(0)}%`;
    bar.append(fill);
    const labels = node('div', null, 'horizon-labels');
    labels.append(node('span', `Cutoff ${shortDate(report.cutoff_at)}`), node('span', `Effective ${shortDate(report.official_status.effective_at)}`));
    box.append(bar, labels);
    card.append(box);
  } else {
    card.append(node('p', `Effective ${date(report.official_status.effective_at)}`));
  }
  const evidenceIds = new Set(report.official_status.evidence_ids);
  const sourceIds = new Set(report.evidence.filter((item) => evidenceIds.has(item.evidence_id))
    .flatMap((item) => item.citations.map((citation) => citation.source_id)));
  const citations = node('div', null, 'research-actions');
  for (const source of report.sources) {
    if (sourceIds.has(source.source_id)) citations.append(link(source.source_url, 'Official evidence'));
  }
  if (citations.childElementCount) card.append(citations);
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

function buildOrbitSvg(direct, transitive) {
  const svg = svgEl('svg', { class: 'orbit-svg', viewBox: '0 0 96 96', 'aria-hidden': 'true' });
  svg.append(
    svgEl('circle', { cx: 48, cy: 48, r: 40, class: 'orbit-ring outer' }),
    svgEl('circle', { cx: 48, cy: 48, r: 24, class: 'orbit-ring inner' }),
    svgEl('circle', { cx: 48, cy: 48, r: 10, fill: 'var(--primary)', opacity: 0.2 }),
    svgEl('circle', { cx: 48, cy: 48, r: 5.5, fill: 'var(--primary)' })
  );
  const directNodes = Math.min(Math.max(direct || 0, 0), 6);
  for (let i = 0; i < directNodes; i++) {
    const a = (i / directNodes) * Math.PI * 2 - Math.PI / 4;
    svg.append(svgEl('circle', { cx: (48 + 24 * Math.cos(a)).toFixed(1), cy: (48 + 24 * Math.sin(a)).toFixed(1), r: 3.5, fill: 'var(--primary)' }));
  }
  const extraTrans = Math.min(Math.max((transitive || 0) - (direct || 0), 0), 8);
  for (let i = 0; i < extraTrans; i++) {
    const a = (i / extraTrans) * Math.PI * 2 + 0.3;
    svg.append(svgEl('circle', { cx: (48 + 40 * Math.cos(a)).toFixed(1), cy: (48 + 40 * Math.sin(a)).toFixed(1), r: 3, fill: 'var(--accent)' }));
  }
  return svg;
}

function renderImpact() {
  const card = $('impact-card');
  const impact = report.dependency_impact;
  card.replaceChildren(node('span', 'DEPENDENCY IMPACT', 'card-label'));

  if (!impact || impact.impact_status === 'unavailable') {
    const emblem = node('div', null, 'status-emblem neutral');
    const icon = svgEl('svg', { width: 20, height: 20, viewBox: '0 0 24 24', fill: 'none', stroke: 'currentColor', 'stroke-width': 2 });
    icon.append(svgEl('circle', { cx: 18, cy: 5, r: 3 }), svgEl('circle', { cx: 6, cy: 12, r: 3 }), svgEl('circle', { cx: 18, cy: 19, r: 3 }), svgEl('line', { x1: 8.59, y1: 13.51, x2: 15.42, y2: 17.49 }), svgEl('line', { x1: 15.41, y1: 6.51, x2: 8.59, y2: 10.49 }));
    emblem.append(icon);
    card.append(
      emblem,
      pill(impact ? 'Unavailable' : 'Not requested', 'neutral'),
      node('p', impact?.missing_reason ? human(impact.missing_reason) : 'Enable dependency impact to request a separate ecosystem assessment.')
    );
  } else {
    const visualRow = node('div', null, 'impact-visual-row');
    visualRow.append(buildOrbitSvg(impact.direct_dependents, impact.transitive_dependents));

    const numbers = node('div', null, 'impact-numbers');
    const prefix = impact.counts_are_lower_bounds ? '≥ ' : '';
    for (const [label, value] of [['Direct', impact.direct_dependents], ['Transitive', impact.transitive_dependents]]) {
      const tile = node('div', null, 'impact-tile');
      const valEl = node('strong', `${prefix}${count(value)}`);
      tile.append(node('span', label), valEl);
      numbers.append(tile);
      if (typeof value === 'number') animateNumber(valEl, value, 0, prefix);
    }
    visualRow.append(numbers);
    card.append(visualRow);

    if (impact.corpus_package_count && typeof impact.transitive_dependents === 'number') {
      const wrap = node('div', null, 'corpus-bar-wrap');
      const share = ((impact.transitive_dependents / impact.corpus_package_count) * 100).toFixed(1);
      const head = node('div', null, 'corpus-bar-head');
      head.append(node('span', `${count(impact.corpus_package_count)} pkgs in ${impact.corpus_id}`), node('strong', `${share}% corpus`));
      const track = node('div', null, 'corpus-bar-track');
      const dW = Math.min(((impact.direct_dependents || 0) / impact.corpus_package_count) * 100, 100);
      const tW = Math.min((Math.max((impact.transitive_dependents || 0) - (impact.direct_dependents || 0), 0) / impact.corpus_package_count) * 100, 100 - dW);
      const dBar = node('div', null, 'corpus-bar-direct'); dBar.style.width = `${dW}%`;
      const tBar = node('div', null, 'corpus-bar-trans'); tBar.style.width = `${tW}%`;
      track.append(dBar, tBar);
      wrap.append(head, track);
      card.append(wrap);
    }

    card.append(
      node('p', `${human(impact.graph_kind)} · As of ${shortDate(impact.graph_as_of)}`),
      node('p', `Sources: ${impact.source_ids.join(', ')}`)
    );
    if (impact.missing_reason) card.append(node('p', human(impact.missing_reason), 'detail-note'));
  }

  card.append(node('div', null, 'card-divider'), node('p', 'Impact is independent of cessation probability. Counts describe this corpus, not the entire ecosystem.'));
}

// ============================================================================
// Tabs & Details
// ============================================================================
const tabs = [...document.querySelectorAll('[role=tab]')];
function selectTab(tab, focus = false) {
  selectedTab = tab.dataset.tab;
  for (const item of tabs) {
    const selected = item === tab;
    item.setAttribute('aria-selected', selected);
    item.tabIndex = selected ? 0 : -1;
  }
  $('details').setAttribute('aria-labelledby', tab.id);
  if (focus) tab.focus();
  if (report) renderDetails();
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
  ({ evidence: renderEvidence, coverage: renderCoverage, sources: renderSources, model: renderModel })[selectedTab](detail);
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
  const other = total - complete - partial;

  const summary = node('div', null, 'coverage-summary');
  const kpis = node('div', null, 'coverage-kpis');
  kpis.append(
    pill(`${complete} Complete`, 'good'),
    pill(`${partial} Partial`, partial ? 'warning' : 'neutral'),
    pill(`${total} Stages checked`, 'neutral')
  );
  const segBar = node('div', null, 'coverage-seg-bar');
  if (complete) { const s = node('div', null, 'seg-complete'); s.style.width = `${(complete / total) * 100}%`; segBar.append(s); }
  if (partial) { const s = node('div', null, 'seg-partial'); s.style.width = `${(partial / total) * 100}%`; segBar.append(s); }
  if (other) { const s = node('div', null, 'seg-other'); s.style.width = `${(other / total) * 100}%`; segBar.append(s); }
  summary.append(kpis, segBar);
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
  $('drawer-subtitle').textContent = `${report.package_id} · ${report.analysis_run_id}`;
  $('json-drawer-backdrop').hidden = false;
  $('json-drawer').hidden = false;
}

function closeJsonDrawer() {
  $('json-drawer-backdrop').hidden = true;
  $('json-drawer').hidden = true;
}

$('inspect-json')?.addEventListener('click', openJsonDrawer);
$('sidebar-json-btn')?.addEventListener('click', openJsonDrawer);
$('drawer-close')?.addEventListener('click', closeJsonDrawer);
$('json-drawer-backdrop')?.addEventListener('click', closeJsonDrawer);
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
const DEPENDENCIES = { pypi: 'PyPI', github: 'GitHub', specialist_provider: 'Specialist provider' };
const DEPENDENCY_LABELS = {
  reachable: 'Reachable',
  unreachable: 'Unreachable',
  unavailable: 'Unavailable',
  rate_limited: 'Rate limited',
  not_enabled: 'Live access disabled',
  not_configured: 'Live configuration incomplete',
  replay_only: 'Replay only',
  configured_unverified: 'Configured · awaiting live run',
  available: 'Last live run succeeded',
  partial: 'Last live run partially succeeded',
  unknown: 'Status unavailable',
};
let dependencyRefresh = 0;

function renderDependencies(payload) {
  const entries = Object.entries(DEPENDENCIES).map(([key, label]) => {
    const detail = payload?.[key];
    const item = node('span');
    item.append(node('strong', label), ' · ', DEPENDENCY_LABELS[detail?.status] || DEPENDENCY_LABELS.unknown);
    if (detail?.checked_at) item.title = `Last checked ${date(detail.checked_at)}`;
    return item;
  });
  $('dependency-status').replaceChildren(...entries);
}

async function refreshDependencies() {
  const revision = ++dependencyRefresh;
  try {
    const payload = await api('/api/dependencies', { signal: pageController.signal });
    if (revision === dependencyRefresh) renderDependencies(payload);
  } catch {
    if (revision === dependencyRefresh) renderDependencies(null);
  }
}

async function connect() {
  const button = $('refresh-dependencies');
  button.disabled = true;
  try {
    const health = await api('/api/health', { signal: pageController.signal });
    if (health.status !== 'ok') throw new Error();
    $('connection').textContent = 'API connected';
    $('connection').className = 'connection online';
    const replay = health.cached_replay;
    $('cached-demo').hidden = !replay;
    if (replay) {
      $('cached-demo-context').textContent = `Historical cutoff ${shortDate(replay.cutoff_at)} UTC. No upstream calls.`;
      $('cached-replay-start').textContent = `Replay ${replay.package_name}`;
      $('cached-replay-start').dataset.replay = replay.id;
      $('cached-replay-start').disabled = busy;
    }
    const dependencies = refreshDependencies();
    const { scenarios } = await api('/api/scenarios', { signal: pageController.signal }).catch(() => ({ scenarios: [] }));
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
    await dependencies;
  } catch {
    dependencyRefresh++;
    renderDependencies(null);
    $('connection').textContent = 'API offline';
    $('connection').className = 'connection offline';
    $('cached-demo').hidden = true;
    $('demo-bar').hidden = true;
    if (!busy && !activeEntry) setPipeline('submit', 'Start the local API to analyze a package or load demo examples.', 'error');
  } finally {
    button.disabled = false;
  }
}
$('refresh-dependencies').addEventListener('click', connect);
connect();
