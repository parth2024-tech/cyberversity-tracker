/**
 * Shadow Trust Calibration Console Controller
 * Zero-CDN, strict XSS/CSP safe operator interface for Phase 3 calibration.
 */

const TrustConsole = (() => {
  const SESSION_TOKEN_KEY = 'aetherguard_admin_token';
  const PAGE_LIMIT = 25;

  const LABEL_CHOICES = [
    { value: 'legit', label: '1 · Legit', key: '1' },
    { value: 'true_spam', label: '2 · True Spam', key: '2' },
    { value: 'false_claim', label: '3 · False Claim', key: '3' },
    { value: 'false_positive', label: '4 · False Positive', key: '4' },
  ];

  const state = {
    items: [],
    summary: null,
    sources: [],
    total: 0,
    offset: 0,
    activeIndex: 0,
    filters: {
      shadow_action: '',
      source_id: '',
      unlabeled_only: true,
    },
    inFlightLabels: new Set(),
  };

  const tokenForm = document.getElementById('token-form');
  const tokenInput = document.getElementById('admin-token-input');
  const clearTokenBtn = document.getElementById('btn-clear-token');
  const statusBanner = document.getElementById('status-banner');
  const enforcementPill = document.getElementById('enforcement-pill');

  const metricTotalEl = document.getElementById('metric-total');
  const metricActionsSubEl = document.getElementById('metric-actions-sub');
  const metricLabeledEl = document.getElementById('metric-labeled');
  const metricLabeledSubEl = document.getElementById('metric-labeled-sub');
  const metricCorrobMainEl = document.getElementById('metric-corrob-main');
  const metricCorrobSubEl = document.getElementById('metric-corrob-sub');
  const topFlaggedListEl = document.getElementById('top-flagged-list');

  const filterActionEl = document.getElementById('filter-action');
  const filterSourceEl = document.getElementById('filter-source');
  const filterUnlabeledEl = document.getElementById('filter-unlabeled');
  const refreshBtn = document.getElementById('btn-refresh');
  const queueListEl = document.getElementById('audit-queue');
  const queueRangeTextEl = document.getElementById('queue-range-text');
  const prevPageBtn = document.getElementById('btn-prev-page');
  const nextPageBtn = document.getElementById('btn-next-page');

  const sourceAlertCountEl = document.getElementById('source-alert-count');
  const overrideSourceSelectEl = document.getElementById('override-source-select');
  const allowlistSelectedBtn = document.getElementById('btn-allowlist-selected');
  const sourceOverridesListEl = document.getElementById('source-overrides-list');

  function escapeHtml(str) {
    if (str === null || str === undefined) return '';
    return String(str)
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;')
      .replace(/'/g, '&#39;');
  }

  function safeUrl(url) {
    if (!url) return '';
    const trimmed = String(url).trim();
    try {
      const parsed = new URL(trimmed, window.location.origin);
      return (parsed.protocol === 'http:' || parsed.protocol === 'https:') ? parsed.href : '';
    } catch (_) {
      return '';
    }
  }

  function getStoredToken() {
    try {
      return sessionStorage.getItem(SESSION_TOKEN_KEY) || '';
    } catch (_) {
      return '';
    }
  }

  function setStoredToken(token) {
    try {
      if (token) {
        sessionStorage.setItem(SESSION_TOKEN_KEY, token);
      } else {
        sessionStorage.removeItem(SESSION_TOKEN_KEY);
      }
    } catch (_) {}
  }

  function authHeaders(extra = {}) {
    const headers = { ...extra };
    const token = getStoredToken();
    if (token) {
      headers.Authorization = `Bearer ${token}`;
    }
    return headers;
  }

  function showStatus(message, kind = 'ok') {
    if (!statusBanner) return;
    if (!message) {
      statusBanner.textContent = '';
      statusBanner.className = 'status-banner';
      return;
    }
    statusBanner.textContent = message;
    statusBanner.className = `status-banner visible ${kind === 'error' ? 'error' : 'ok'}`;
  }

  function actionBadgeClass(action) {
    if (action === 'would_drop') return 'badge-rose';
    if (action === 'would_review') return 'badge-amber';
    return 'badge-green';
  }

  function formatCorroboration(status, pubCount) {
    if (status === 'primary_tier1') return 'Primary Tier-1';
    if (status === 'corroborated') return `Corroborated (${Number(pubCount || 1)})`;
    return 'Single-Source';
  }

  function corroborationBadgeClass(status) {
    if (status === 'primary_tier1') return 'badge-cyan';
    if (status === 'corroborated') return 'badge-green';
    return '';
  }

  function renderSummary() {
    const sum = state.summary || {};
    const byAction = sum.by_action || {};
    const byCorrob = sum.by_corroboration || {};
    const totalEval = Number(sum.total_evaluated ?? 0);
    const labeled = Number(sum.labeled_count ?? 0);
    const unlabeled = Number(sum.unlabeled_count ?? Math.max(0, totalEval - labeled));

    if (metricTotalEl) metricTotalEl.textContent = totalEval.toLocaleString();
    if (metricActionsSubEl) {
      metricActionsSubEl.textContent =
        `pass: ${byAction.pass || 0} | review: ${byAction.would_review || 0} | drop: ${byAction.would_drop || 0}`;
    }

    const pct = totalEval > 0 ? Math.round((labeled / totalEval) * 100) : 0;
    if (metricLabeledEl) metricLabeledEl.textContent = `${labeled} / ${totalEval} (${pct}%)`;
    if (metricLabeledSubEl) metricLabeledSubEl.textContent = `unlabeled remaining: ${unlabeled}`;

    const tier1 = Number(byCorrob.primary_tier1 || 0);
    const corrob = Number(byCorrob.corroborated || 0);
    const single = Number(byCorrob.single_source_unverified || 0);
    if (metricCorrobMainEl) metricCorrobMainEl.textContent = `${tier1 + corrob} verified`;
    if (metricCorrobSubEl) {
      metricCorrobSubEl.textContent = `tier1: ${tier1} | corrob: ${corrob} | single: ${single}`;
    }

    if (topFlaggedListEl) {
      const flagged = sum.top_flagged_sources || [];
      if (flagged.length === 0) {
        topFlaggedListEl.innerHTML = '<span class="badge badge-green">Zero flagged sources</span>';
      } else {
        topFlaggedListEl.innerHTML = flagged
          .map((src) => {
            const name = src.source_name || src.source_id || 'Unknown';
            const cnt = Number(src.flagged_count || 0);
            return `
              <button type="button"
                      class="btn"
                      style="min-height:28px; padding:3px 8px; font-size:11px;"
                      data-action="filter-source"
                      data-source-id="${escapeHtml(src.source_id)}">
                <span>${escapeHtml(name)}</span>
                <span class="badge badge-amber">${cnt}</span>
              </button>
            `;
          })
          .join('');
      }
    }
  }

  function renderFeatureChips(features) {
    if (!features || typeof features !== 'object') return '';
    return Object.entries(features)
      .filter(([, v]) => v !== null && v !== undefined && v !== false && v !== 0 && v !== '')
      .slice(0, 8)
      .map(([k, v]) => `<span class="feature-chip">${escapeHtml(k)}: ${escapeHtml(String(v))}</span>`)
      .join('');
  }

  function renderQueue() {
    if (!queueListEl) return;
    if (state.items.length === 0) {
      queueListEl.innerHTML = `
        <li class="empty-state">
          No shadow audit entries match the current filters.
        </li>
      `;
    } else {
      queueListEl.innerHTML = state.items
        .map((item, idx) => {
          const isActive = idx === state.activeIndex;
          const linkHref = safeUrl(item.entry_url);
          const titleText = item.entry_title || `Entry ${item.entry_id}`;
          const headlineHtml = linkHref
            ? `<a href="${escapeHtml(linkHref)}" target="_blank" rel="noopener noreferrer">${escapeHtml(titleText)}</a>`
            : `<span>${escapeHtml(titleText)}</span>`;

          const sourceLabel = `${item.source_name || item.source_id || 'Unknown Source'} · Tier ${item.source_trust_tier || 2}`;
          const scoreNum = Number(item.shadow_spam_score || 0).toFixed(2);
          const corrobText = formatCorroboration(
            item.corroboration_status,
            item.independent_publisher_count
          );
          const corrobClass = corroborationBadgeClass(item.corroboration_status);
          const currentLabel = item.operator_label || '';

          const labelButtons = LABEL_CHOICES.map((choice) => {
            const selectedCls = currentLabel === choice.value ? `selected-${choice.value}` : '';
            return `
              <button type="button"
                      class="btn label-btn ${selectedCls}"
                      data-action="label-entry"
                      data-entry-id="${escapeHtml(item.entry_id)}"
                      data-label="${escapeHtml(choice.value)}">
                ${escapeHtml(choice.label)}
              </button>
            `;
          }).join('');

          return `
            <li class="audit-card ${isActive ? 'active' : ''}"
                data-index="${idx}"
                data-entry-id="${escapeHtml(item.entry_id)}">
              <div class="badge-row">
                <span class="badge ${actionBadgeClass(item.shadow_action)}">${escapeHtml(item.shadow_action)}</span>
                <span class="badge">score ${escapeHtml(scoreNum)}</span>
                <span class="badge ${corrobClass}">${escapeHtml(corrobText)}</span>
                <span class="badge">${escapeHtml(sourceLabel)}</span>
                ${
                  currentLabel
                    ? `<span class="badge badge-cyan">labeled: ${escapeHtml(currentLabel)}</span>`
                    : '<span class="badge">unlabeled</span>'
                }
              </div>

              <h3 class="item-headline">${headlineHtml}</h3>

              <div class="feature-row">
                ${renderFeatureChips(item.feature_vector_json)}
              </div>

              <div class="label-actions">
                ${labelButtons}
              </div>
            </li>
          `;
        })
        .join('');
    }

    const startNum = state.total === 0 ? 0 : state.offset + 1;
    const endNum = Math.min(state.offset + state.items.length, state.total);
    if (queueRangeTextEl) {
      queueRangeTextEl.textContent = `Showing ${startNum}-${endNum} of ${state.total}`;
    }
    if (prevPageBtn) prevPageBtn.disabled = state.offset <= 0;
    if (nextPageBtn) nextPageBtn.disabled = state.offset + state.items.length >= state.total;
  }

  function renderSourcesControls() {
    const sorted = [...state.sources].sort((a, b) =>
      String(a.name || '').localeCompare(String(b.name || ''))
    );

    if (filterSourceEl) {
      const currentVal = state.filters.source_id || '';
      filterSourceEl.innerHTML = '<option value="">All Sources</option>' + sorted
        .map((s) => `<option value="${escapeHtml(s.id)}">${escapeHtml(s.name)} (T${Number(s.trust_tier || 2)})</option>`)
        .join('');
      filterSourceEl.value = currentVal;
    }

    if (overrideSourceSelectEl) {
      const prev = overrideSourceSelectEl.value;
      overrideSourceSelectEl.innerHTML = '<option value="">Select source...</option>' + sorted
        .map((s) => `<option value="${escapeHtml(s.id)}">${escapeHtml(s.name)}</option>`)
        .join('');
      if (prev) overrideSourceSelectEl.value = prev;
    }

    if (!sourceOverridesListEl) return;
    const flaggedSources = sorted.filter(
      (s) => Boolean(s.is_quarantined) || Boolean(s.trust_override) || Number(s.consecutive_failures || 0) > 0
    );
    if (sourceAlertCountEl) {
      sourceAlertCountEl.textContent = `${flaggedSources.length} active`;
    }

    if (flaggedSources.length === 0) {
      sourceOverridesListEl.innerHTML = '<div class="empty-state">No quarantined or overridden sources.</div>';
      return;
    }

    sourceOverridesListEl.innerHTML = flaggedSources
      .map((s) => {
        const quarantineBadge = s.is_quarantined
          ? '<span class="badge badge-rose">Quarantined</span>'
          : (Number(s.consecutive_failures || 0) > 0
            ? `<span class="badge badge-amber">${Number(s.consecutive_failures)} failures</span>`
            : '');
        const overrideBadge = s.trust_override
          ? `<span class="badge badge-cyan">Override: ${escapeHtml(s.trust_override)}</span>`
          : '';
        const reason = s.quarantine_reason
          ? `<p class="source-reason">${escapeHtml(s.quarantine_reason)}</p>`
          : '';

        return `
          <div class="source-card" data-source-id="${escapeHtml(s.id)}">
            <div class="badge-row">
              <span class="badge">Tier ${Number(s.trust_tier || 2)}</span>
              ${quarantineBadge}
              ${overrideBadge}
            </div>
            <h3 class="source-title">${escapeHtml(s.name)}</h3>
            ${reason}
            <div class="source-actions">
              ${
                (s.is_quarantined || Number(s.consecutive_failures || 0) > 0)
                  ? `<button type="button" class="btn btn-primary" data-action="release-quarantine" data-source-id="${escapeHtml(s.id)}">Release Quarantine</button>`
                  : ''
              }
              ${
                s.trust_override !== 'allowlist'
                  ? `<button type="button" class="btn" data-action="allowlist-source" data-source-id="${escapeHtml(s.id)}">Allowlist</button>`
                  : ''
              }
              ${
                s.trust_override
                  ? `<button type="button" class="btn" data-action="clear-override" data-source-id="${escapeHtml(s.id)}">Clear Override</button>`
                  : ''
              }
            </div>
          </div>
        `;
      })
      .join('');
  }

  async function loadSources() {
    try {
      const resp = await fetch('/api/sources?all_sources=true', {
        headers: authHeaders(),
        cache: 'no-cache',
      });
      if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
      const data = await resp.json();
      state.sources = Array.isArray(data.sources) ? data.sources : [];
      renderSourcesControls();
    } catch (err) {
      showStatus(`Failed to load sources: ${err.message}`, 'error');
    }
  }

  async function loadAuditQueue() {
    const params = new URLSearchParams();
    params.set('limit', String(PAGE_LIMIT));
    params.set('offset', String(state.offset));
    if (state.filters.shadow_action) params.set('shadow_action', state.filters.shadow_action);
    if (state.filters.source_id) params.set('source_id', state.filters.source_id);
    if (state.filters.unlabeled_only) params.set('unlabeled_only', 'true');

    try {
      const resp = await fetch(`/api/trust/shadow-audit?${params.toString()}`, {
        headers: authHeaders(),
        cache: 'no-cache',
      });
      if (resp.status === 401 || resp.status === 403) {
        showStatus('Admin Bearer token required to read shadow audit telemetry.', 'error');
        if (tokenInput) tokenInput.focus();
        return;
      }
      if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
      const data = await resp.json();

      state.items = Array.isArray(data.items) ? data.items : [];
      state.total = Number(data.total ?? state.items.length);
      state.summary = data.summary || null;
      state.activeIndex = state.items.length > 0 ? Math.min(state.activeIndex, state.items.length - 1) : 0;

      if (enforcementPill) {
        const enforced = Boolean(data.enforcement_enabled);
        enforcementPill.textContent = enforced ? 'Enforcement: Active' : 'Shadow Mode: 0 Drops';
        enforcementPill.className = enforced ? 'mode-pill enforced' : 'mode-pill';
      }

      renderSummary();
      renderQueue();
      showStatus('');
    } catch (err) {
      showStatus(`Failed to load shadow audit queue: ${err.message}`, 'error');
    }
  }

  function applyOptimisticLabelStats(summary, prevLabel, nextLabel) {
    if (!summary) return;
    if (!summary.by_label) summary.by_label = {};
    if (!prevLabel && nextLabel) {
      summary.labeled_count = Number(summary.labeled_count || 0) + 1;
      summary.unlabeled_count = Math.max(0, Number(summary.unlabeled_count || 0) - 1);
    } else if (prevLabel && !nextLabel) {
      summary.labeled_count = Math.max(0, Number(summary.labeled_count || 0) - 1);
      summary.unlabeled_count = Number(summary.unlabeled_count || 0) + 1;
    }
    if (prevLabel && summary.by_label[prevLabel]) {
      summary.by_label[prevLabel] = Math.max(0, summary.by_label[prevLabel] - 1);
    }
    if (nextLabel) {
      summary.by_label[nextLabel] = Number(summary.by_label[nextLabel] || 0) + 1;
    }
  }

  async function labelEntry(entryId, nextLabel) {
    if (state.inFlightLabels.has(entryId)) return;
    const itemIdx = state.items.findIndex((i) => i.entry_id === entryId);
    if (itemIdx === -1) return;

    const item = state.items[itemIdx];
    const prevLabel = item.operator_label || null;
    const prevReeval = item.reevaluated_at || null;
    const prevActiveIdx = state.activeIndex;
    const summarySnapshot = state.summary ? JSON.parse(JSON.stringify(state.summary)) : null;

    state.inFlightLabels.add(entryId);
    item.operator_label = nextLabel;
    item.reevaluated_at = new Date().toISOString();
    applyOptimisticLabelStats(state.summary, prevLabel, nextLabel);
    if (itemIdx + 1 < state.items.length) {
      state.activeIndex = itemIdx + 1;
    }
    renderSummary();
    renderQueue();

    try {
      const resp = await fetch(`/api/trust/shadow-audit/${encodeURIComponent(entryId)}/label`, {
        method: 'POST',
        headers: authHeaders({ 'Content-Type': 'application/json' }),
        body: JSON.stringify({ operator_label: nextLabel }),
      });
      if (resp.status === 401 || resp.status === 403) {
        throw new Error('Unauthorized: check Admin Bearer Token');
      }
      if (!resp.ok) {
        throw new Error(`HTTP ${resp.status}`);
      }
      showStatus(`Labeled entry as "${nextLabel}".`, 'ok');
    } catch (err) {
      // Roll back optimistic state on error
      item.operator_label = prevLabel;
      item.reevaluated_at = prevReeval;
      state.summary = summarySnapshot;
      state.activeIndex = prevActiveIdx;
      renderSummary();
      renderQueue();
      showStatus(`Label update failed and rolled back: ${err.message}`, 'error');
    } finally {
      state.inFlightLabels.delete(entryId);
    }
  }

  async function releaseQuarantine(sourceId) {
    try {
      const resp = await fetch(`/api/sources/${encodeURIComponent(sourceId)}/quarantine/release`, {
        method: 'POST',
        headers: authHeaders(),
      });
      if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
      showStatus('Released source quarantine.', 'ok');
      await loadSources();
    } catch (err) {
      showStatus(`Failed to release quarantine: ${err.message}`, 'error');
    }
  }

  async function setTrustOverride(sourceId, overrideVal) {
    try {
      const resp = await fetch(`/api/sources/${encodeURIComponent(sourceId)}/trust-override`, {
        method: 'POST',
        headers: authHeaders({ 'Content-Type': 'application/json' }),
        body: JSON.stringify({ trust_override: overrideVal }),
      });
      if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
      showStatus(
        overrideVal ? `Updated source override to "${overrideVal}".` : 'Cleared source override.',
        'ok'
      );
      await loadSources();
    } catch (err) {
      showStatus(`Failed to update trust override: ${err.message}`, 'error');
    }
  }

  function moveSelection(delta) {
    if (state.items.length === 0) return;
    const next = Math.max(0, Math.min(state.items.length - 1, state.activeIndex + delta));
    if (next !== state.activeIndex) {
      state.activeIndex = next;
      renderQueue();
      const activeEl = queueListEl?.querySelector(`.audit-card[data-index="${next}"]`);
      if (activeEl) activeEl.scrollIntoView({ block: 'nearest', behavior: 'smooth' });
    }
  }

  function bindEvents() {
    if (tokenForm) {
      tokenForm.addEventListener('submit', async (e) => {
        e.preventDefault();
        const val = (tokenInput?.value || '').trim();
        setStoredToken(val);
        if (tokenInput) tokenInput.value = '';
        await Promise.all([loadSources(), loadAuditQueue()]);
      });
    }

    if (clearTokenBtn) {
      clearTokenBtn.addEventListener('click', () => {
        setStoredToken('');
        if (tokenInput) tokenInput.value = '';
        showStatus('Cleared session Bearer token.', 'ok');
      });
    }

    if (filterActionEl) {
      filterActionEl.addEventListener('change', () => {
        state.filters.shadow_action = filterActionEl.value;
        state.offset = 0;
        loadAuditQueue();
      });
    }

    if (filterSourceEl) {
      filterSourceEl.addEventListener('change', () => {
        state.filters.source_id = filterSourceEl.value;
        state.offset = 0;
        loadAuditQueue();
      });
    }

    if (filterUnlabeledEl) {
      filterUnlabeledEl.addEventListener('change', () => {
        state.filters.unlabeled_only = Boolean(filterUnlabeledEl.checked);
        state.offset = 0;
        loadAuditQueue();
      });
    }

    if (refreshBtn) {
      refreshBtn.addEventListener('click', () => {
        Promise.all([loadSources(), loadAuditQueue()]);
      });
    }

    if (prevPageBtn) {
      prevPageBtn.addEventListener('click', () => {
        state.offset = Math.max(0, state.offset - PAGE_LIMIT);
        state.activeIndex = 0;
        loadAuditQueue();
      });
    }

    if (nextPageBtn) {
      nextPageBtn.addEventListener('click', () => {
        if (state.offset + state.items.length < state.total) {
          state.offset += PAGE_LIMIT;
          state.activeIndex = 0;
          loadAuditQueue();
        }
      });
    }

    if (allowlistSelectedBtn) {
      allowlistSelectedBtn.addEventListener('click', () => {
        const sid = overrideSourceSelectEl?.value || '';
        if (sid) setTrustOverride(sid, 'allowlist');
      });
    }

    document.addEventListener('click', (e) => {
      const btn = e.target.closest('[data-action]');
      if (!btn) {
        const card = e.target.closest('.audit-card[data-index]');
        if (card) {
          const idx = Number(card.dataset.index);
          if (!Number.isNaN(idx)) {
            state.activeIndex = idx;
            renderQueue();
          }
        }
        return;
      }

      const action = btn.getAttribute('data-action');
      if (action === 'label-entry') {
        const eid = btn.getAttribute('data-entry-id');
        const lbl = btn.getAttribute('data-label');
        if (eid && lbl) labelEntry(eid, lbl);
      } else if (action === 'filter-source') {
        const sid = btn.getAttribute('data-source-id') || '';
        state.filters.source_id = sid;
        state.offset = 0;
        if (filterSourceEl) filterSourceEl.value = sid;
        loadAuditQueue();
      } else if (action === 'release-quarantine') {
        const sid = btn.getAttribute('data-source-id');
        if (sid) releaseQuarantine(sid);
      } else if (action === 'allowlist-source') {
        const sid = btn.getAttribute('data-source-id');
        if (sid) setTrustOverride(sid, 'allowlist');
      } else if (action === 'clear-override') {
        const sid = btn.getAttribute('data-source-id');
        if (sid) setTrustOverride(sid, null);
      }
    });

    document.addEventListener('keydown', (e) => {
      const tag = document.activeElement ? document.activeElement.tagName : '';
      if (['INPUT', 'TEXTAREA', 'SELECT'].includes(tag)) return;

      if (e.key === 'j' || e.key === 'J' || e.key === 'ArrowDown') {
        e.preventDefault();
        moveSelection(1);
      } else if (e.key === 'k' || e.key === 'K' || e.key === 'ArrowUp') {
        e.preventDefault();
        moveSelection(-1);
      } else if (['1', '2', '3', '4'].includes(e.key)) {
        const choice = LABEL_CHOICES.find((c) => c.key === e.key);
        const activeItem = state.items[state.activeIndex];
        if (choice && activeItem) {
          e.preventDefault();
          labelEntry(activeItem.entry_id, choice.value);
        }
      }
    });
  }

  async function init() {
    if (window.lucide) window.lucide.createIcons();
    if (getStoredToken() && tokenInput) {
      tokenInput.placeholder = 'Session token active';
    }
    bindEvents();
    await Promise.all([loadSources(), loadAuditQueue()]);
  }

  return {
    init,
    escapeHtml,
    safeUrl,
    labelEntry,
  };
})();

document.addEventListener('DOMContentLoaded', () => {
  TrustConsole.init();
});
