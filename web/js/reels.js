/**
 * Reels Radar — Fast-Swipe Deck Controller
 * Zero-framework, one-thumb silent intelligence triage controller.
 */

const ReelsDeck = (() => {
  let state = {
    items: [],
    mode: 'top',
    cursor: 0,
    hasMore: true,
    isLoading: false,
    currentIndex: 0,
    dismissedIds: new Set(),
    reviewedIds: new Set(),
  };

  const scroller = document.getElementById('reels-scroller');
  const currentIdxEl = document.getElementById('deck-current-idx');
  const totalIdxEl = document.getElementById('deck-total-idx');
  const queueListEl = document.getElementById('deck-queue-list');
  const queueCountBadgeEl = document.getElementById('queue-count-badge');
  const statReviewedEl = document.getElementById('stat-reviewed');
  const statVaultedEl = document.getElementById('stat-vaulted');
  const desktopDossierEl = document.getElementById('desktop-dossier');
  const desktopDossierBodyEl = document.getElementById('desktop-dossier-body');
  const inspectorStatusBadgeEl = document.getElementById('inspector-status-badge');
  const toastEl = document.getElementById('toast-banner');
  const toastTextEl = document.getElementById('toast-text');
  const toastUndoBtn = document.getElementById('toast-undo-btn');
  const dialogEl = document.getElementById('deep-dive-dialog');
  const dialogTitleEl = document.getElementById('dialog-title');
  const dialogContentEl = document.getElementById('dialog-content');

  const dossierCache = new Map();
  let clusterGraphPromise = null;
  let inspectorDebounceTimer = null;
  let toastTimer = null;
  let pendingDismiss = null;
  let snapListenerAttached = false;

  function escapeHtml(str) {
    if (str === null || str === undefined) return '';
    return String(str)
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;')
      .replace(/'/g, '&#39;');
  }

  function hideToast() {
    clearTimeout(toastTimer);
    toastTimer = null;
    if (!toastEl) return;
    toastEl.classList.remove('show');
    if (typeof toastEl.hidePopover === 'function') {
      try {
        if (toastEl.matches(':popover-open')) {
          toastEl.hidePopover();
        }
      } catch (_) {}
    }
    if (toastUndoBtn) {
      toastUndoBtn.hidden = true;
      toastUndoBtn.onclick = null;
    }
  }

  function scheduleToastHide(durationMs) {
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => {
      // Pause dismissal if focus is currently inside toast controls
      if (toastEl && toastEl.contains(document.activeElement)) {
        const onFocusOut = () => {
          if (!toastEl.contains(document.activeElement)) {
            toastEl.removeEventListener('focusout', onFocusOut);
            scheduleToastHide(1200);
          }
        };
        toastEl.addEventListener('focusout', onFocusOut);
        return;
      }
      hideToast();
    }, durationMs);
  }

  function showToast(msg, options = {}) {
    if (!toastEl || !toastTextEl) return;
    const { durationMs = 2200, onUndo = null } = options;

    toastTextEl.textContent = msg;
    if (toastUndoBtn) {
      if (typeof onUndo === 'function') {
        toastUndoBtn.hidden = false;
        toastUndoBtn.onclick = () => {
          onUndo();
        };
      } else {
        toastUndoBtn.hidden = true;
        toastUndoBtn.onclick = null;
      }
    }

    if (typeof toastEl.showPopover === 'function') {
      try {
        if (!toastEl.matches(':popover-open')) {
          toastEl.showPopover();
        }
      } catch (_) {}
    }
    toastEl.classList.add('show');
    scheduleToastHide(durationMs);
  }

  function loadDismissedIds() {
    try {
      const stored = localStorage.getItem('reels_dismissed_ids');
      if (stored) {
        state.dismissedIds = new Set(JSON.parse(stored));
      }
    } catch (e) {
      console.warn('Could not read dismissed IDs:', e);
    }
  }

  function saveDismissedIds() {
    try {
      localStorage.setItem('reels_dismissed_ids', JSON.stringify([...state.dismissedIds]));
    } catch (e) {
      console.warn('Could not save dismissed IDs:', e);
    }
  }

  function reindexRenderedCards() {
    if (!scroller) return;
    const visibleCards = scroller.querySelectorAll('.reel-card[data-id]');
    let idx = 0;
    visibleCards.forEach((el) => {
      if (el.style.display !== 'none') {
        el.dataset.index = String(idx);
        idx += 1;
      }
    });
  }

  function updateProgressCounter() {
    if (currentIdxEl && totalIdxEl) {
      const activeNum = state.items.length === 0 ? 0 : Math.min(state.currentIndex + 1, state.items.length);
      currentIdxEl.textContent = activeNum;
      totalIdxEl.textContent = state.items.length;
    }
    const activeCard = state.items[state.currentIndex];
    if (activeCard) {
      state.reviewedIds.add(activeCard.id);
    }
    updateQueueActiveState();
    updateSessionStats();
  }

  function dotClassForAccent(accentClass) {
    if (accentClass === 'accent-violet') return 'dot-violet';
    if (accentClass === 'accent-amber') return 'dot-amber';
    if (accentClass === 'accent-green') return 'dot-green';
    return 'dot-cyan';
  }

  function updateSessionStats() {
    if (queueCountBadgeEl) {
      queueCountBadgeEl.textContent = String(state.items.length);
    }
    if (statReviewedEl) {
      const reviewedCount = state.items.filter((c) => state.reviewedIds.has(c.id)).length;
      statReviewedEl.textContent = `${reviewedCount} / ${state.items.length}`;
    }
    if (statVaultedEl) {
      const vaultedCount = state.items.filter((c) => Boolean(c.is_saved)).length;
      statVaultedEl.textContent = String(vaultedCount);
    }
  }

  function renderQueue() {
    if (!queueListEl) return;
    if (state.items.length === 0) {
      queueListEl.innerHTML = `
        <div style="font-family: var(--font-mono); font-size: 11px; color: #64748b; padding: 12px;">
          No cards in current view.
        </div>
      `;
      updateSessionStats();
      return;
    }

    queueListEl.innerHTML = state.items
      .map((card, idx) => {
        const isActive = idx === state.currentIndex;
        const num = String(idx + 1).padStart(2, '0');
        const dotCls = dotClassForAccent(card.accent_class);
        return `
          <button type="button"
                  class="queue-item ${isActive ? 'active' : ''}"
                  data-queue-index="${idx}"
                  data-entry-id="${escapeHtml(card.id)}"
                  role="option"
                  aria-selected="${isActive ? 'true' : 'false'}"
                  onclick="ReelsDeck.scrollToCard(${idx})"
                  title="${escapeHtml(card.title)}">
            <span class="queue-idx">${num}</span>
            <span class="queue-dot ${dotCls}"></span>
            <span class="queue-title">${escapeHtml(card.title)}</span>
            <span class="queue-age">${escapeHtml(card.time_ago)}</span>
          </button>
        `;
      })
      .join('');

    updateSessionStats();
  }

  function updateQueueActiveState() {
    if (!queueListEl) return;
    const rows = queueListEl.querySelectorAll('.queue-item');
    rows.forEach((row) => {
      const idx = parseInt(row.dataset.queueIndex || '-1', 10);
      const isActive = idx === state.currentIndex;
      row.classList.toggle('active', isActive);
      row.setAttribute('aria-selected', isActive ? 'true' : 'false');
      if (isActive && window.innerWidth >= 1280) {
        row.scrollIntoView({ block: 'nearest', behavior: 'smooth' });
      }
    });
  }

  function badgeClassForCategory(cat) {
    if (cat === 'ai_models') return 'badge-violet';
    if (cat === 'cyber_tools') return 'badge-amber';
    if (cat === 'ai_research') return 'badge-green';
    return 'badge-cyan';
  }

  function renderCard(card, index) {
    const isSaved = Boolean(card.is_saved);
    const badgeColor = badgeClassForCategory(card.category);

    const bulletsHtml = (card.bullets || [])
      .map(
        (b) => `
        <li class="bullet-item">
          <i data-lucide="chevron-right" class="w-4 h-4"></i>
          <span>${escapeHtml(b)}</span>
        </li>`
      )
      .join('');

    const entitiesHtml = (card.entities || [])
      .map((e) => `<span class="entity-tag">${escapeHtml(e)}</span>`)
      .join('');

    const langBadgeHtml = card.lang_tag
      ? `<span class="badge-chip badge-amber">${escapeHtml(card.lang_tag)}</span>`
      : '';

    const starsHtml = card.stars
      ? `<span class="badge-chip badge-cyan">★ ${Number(card.stars).toLocaleString()}</span>`
      : '';

    const showSummary = card.summary && !(card.bullets || []).some((b) => card.summary.startsWith(b.slice(0, 35)));
    const summaryHtml = showSummary
      ? `<p class="card-summary">${escapeHtml(card.summary)}</p>`
      : '';

    return `
      <section class="reel-card ${escapeHtml(card.accent_class)}" id="card-${escapeHtml(card.id)}" data-id="${escapeHtml(card.id)}" data-index="${index}" aria-label="${escapeHtml(card.title)}">
        <div class="reel-stage">
          <article class="intel-card">
            <header class="card-header">
              <div class="meta-badges-row">
                <span class="badge-chip ${badgeColor}">${escapeHtml(card.verification_badge)}</span>
                ${starsHtml}
                ${langBadgeHtml}
              </div>
              <span class="source-meta-text">${escapeHtml(card.source_name)} · ${escapeHtml(card.time_ago)}</span>
            </header>

            <h2 class="card-headline">${escapeHtml(card.title)}</h2>

            ${summaryHtml}

            <ul class="bullets-container">
              ${bulletsHtml}
            </ul>

            <footer class="card-footer">
              <div class="entity-tags-row">
                ${entitiesHtml}
              </div>
              <button type="button" class="card-cta-btn" onclick="ReelsDeck.openDeepDive('${escapeHtml(card.id)}')">
                <i data-lucide="microscope" class="w-3.5 h-3.5"></i>
                <span>Inspect Dossier</span>
              </button>
            </footer>
          </article>

          <!-- Adjacent One-Thumb Action Rail (vertical right on desktop, horizontal bottom on <= 640px) -->
          <aside class="action-rail" aria-label="Card actions">
            <div class="action-item">
              <button type="button"
                      class="action-btn ${isSaved ? 'saved' : ''}"
                      id="vault-btn-${escapeHtml(card.id)}"
                      onclick="ReelsDeck.toggleVault('${escapeHtml(card.id)}')"
                      title="${isSaved ? 'Remove from Vault' : 'Save to Vault'}"
                      aria-label="Toggle Vault bookmark">
                <i data-lucide="${isSaved ? 'bookmark-check' : 'bookmark'}" class="w-5 h-5"></i>
              </button>
              <span class="action-label">${isSaved ? 'Vaulted' : 'Save'}</span>
            </div>

            <div class="action-item dossier-action-item">
              <button type="button"
                      class="action-btn"
                      onclick="ReelsDeck.openDeepDive('${escapeHtml(card.id)}')"
                      title="Deep Technical Dossier"
                      aria-label="Inspect deep technical details">
                <i data-lucide="microscope" class="w-5 h-5" style="color: var(--cyan);"></i>
              </button>
              <span class="action-label">Dossier</span>
            </div>

            <div class="action-item">
              <button type="button"
                      class="action-btn"
                      onclick="ReelsDeck.skipCard('${escapeHtml(card.id)}')"
                      title="Dismiss and hide permanently"
                      aria-label="Dismiss card">
                <i data-lucide="chevron-down" class="w-5 h-5"></i>
              </button>
              <span class="action-label">Skip</span>
            </div>

            <div class="action-item">
              <a href="${escapeHtml(card.url)}"
                 target="_blank"
                 rel="noopener noreferrer"
                 class="action-btn"
                 title="Open source repository or article"
                 aria-label="Open source link">
                <i data-lucide="external-link" class="w-5 h-5"></i>
              </a>
              <span class="action-label">Source</span>
            </div>

            <div class="action-item">
              <button type="button"
                      class="action-btn"
                      onclick="ReelsDeck.shareCard('${encodeURIComponent(card.title)}', '${escapeHtml(card.url)}')"
                      title="Share link"
                      aria-label="Share card link">
                <i data-lucide="share-2" class="w-5 h-5"></i>
              </button>
              <span class="action-label">Share</span>
            </div>
          </aside>
        </div>
      </section>
    `;
  }

  function renderEndCard() {
    const emptyMsg =
      state.items.length === 0
        ? 'No matching intelligence entries found for this filter in the 14-day freshness window.'
        : `You have triaged all active intelligence in the 14-day freshness window (<strong style="color:#f1f5f9;">${state.items.length} items</strong>).`;

    return `
      <section class="reel-card" id="end-deck-card" aria-label="End of Stream">
        <div class="end-card-box">
          <div style="width: 48px; height: 48px; border-radius: 50%; background: rgba(34, 211, 238, 0.15); border: 1px solid var(--cyan); display: flex; align-items: center; justify-content: center;">
            <i data-lucide="check-check" class="w-6 h-6" style="color: var(--cyan);"></i>
          </div>
          <h2 style="font-size: 20px; font-weight: 800; margin: 0; color: #fff;">
            ${state.items.length === 0 ? 'No Matching Cards' : 'Caught Up on Feed'}
          </h2>
          <p style="font-size: 13px; color: #94a3b8; margin: 0; line-height: 1.5;">
            ${emptyMsg}
          </p>

          <div style="display: flex; gap: 8px; margin-top: 6px; width: 100%; justify-content: center; flex-wrap: wrap;">
            <button type="button" class="filter-pill" style="flex:1;" onclick="ReelsDeck.setMode('top')">⚡ Top</button>
            <button type="button" class="filter-pill" style="flex:1;" onclick="ReelsDeck.setMode('repos')">📦 Repos</button>
            <button type="button" class="filter-pill" style="flex:1;" onclick="ReelsDeck.setMode('research')">🧪 Research</button>
          </div>
        </div>
      </section>
    `;
  }

  async function loadBatch(reset = false) {
    if (state.isLoading) return;
    state.isLoading = true;

    if (reset) {
      flushPendingDismiss({ keepalive: false });
      state.cursor = 0;
      state.items = [];
      state.currentIndex = 0;
      scroller.innerHTML = `
        <div class="reel-card">
          <div class="end-card-box">
            <i data-lucide="loader-2" class="w-6 h-6 animate-spin" style="color: var(--cyan);"></i>
            <div style="font-family: var(--font-mono); font-size: 13px; color: #94a3b8;">Fetching fresh intelligence...</div>
          </div>
        </div>
      `;
      if (window.lucide) lucide.createIcons();
    }

    try {
      const resp = await fetch(
        `/api/reels?mode=${encodeURIComponent(state.mode)}&cursor=${state.cursor}&limit=15`,
        { cache: 'no-cache' }
      );
      if (!resp.ok) throw new Error(`HTTP error ${resp.status}`);
      const data = await resp.json();

      const existingIds = new Set(state.items.map((c) => c.id));
      if (pendingDismiss) existingIds.add(pendingDismiss.entryId);

      const newCards = (data.items || []).filter(
        (c) => !state.dismissedIds.has(c.id) && !existingIds.has(c.id)
      );

      state.hasMore = Boolean(data.has_more);
      state.cursor = data.next_cursor ?? (state.cursor + (data.items || []).length);

      if (reset) {
        state.items = newCards;
        const cardsHtml = newCards.map((c, i) => renderCard(c, i)).join('');
        const endHtml = !state.hasMore || newCards.length === 0 ? renderEndCard() : '';
        scroller.innerHTML = cardsHtml + endHtml;
        scroller.scrollTo({ top: 0, behavior: 'instant' });
      } else {
        const startIndex = state.items.length;
        state.items = state.items.concat(newCards);

        const oldEnd = document.getElementById('end-deck-card');
        if (oldEnd) oldEnd.remove();

        const cardsHtml = newCards.map((c, i) => renderCard(c, startIndex + i)).join('');
        const endHtml = !state.hasMore ? renderEndCard() : '';
        scroller.insertAdjacentHTML('beforeend', cardsHtml + endHtml);
      }

      updateProgressCounter();
      renderQueue();
      setupObserver();
      if (window.lucide) lucide.createIcons();

      const activeCard = state.items[state.currentIndex];
      if (activeCard) {
        syncDesktopDossier(activeCard.id, { immediate: reset });
      } else {
        renderEmptyDesktopDossier();
      }

      if (reset && state.items.length < 5 && state.hasMore) {
        state.isLoading = false;
        await loadBatch(false);
        return;
      }
    } catch (err) {
      console.error('Failed to load reels batch:', err);
      showToast('Error loading reels: ' + err.message);
    } finally {
      state.isLoading = false;
    }
  }

  function setMode(newMode) {
    if (state.mode === newMode && state.items.length > 0) return;
    state.mode = newMode;

    document.querySelectorAll('.filter-pill').forEach((pill) => {
      if (pill.getAttribute('data-mode') === newMode) {
        pill.classList.add('active');
      } else {
        pill.classList.remove('active');
      }
    });

    loadBatch(true);
  }

  async function toggleVault(entryId) {
    const card = state.items.find((c) => c.id === entryId);
    const btn = document.getElementById(`vault-btn-${entryId}`);
    const nextSavedState = card ? !card.is_saved : true;

    if (card) card.is_saved = nextSavedState;
    updateSessionStats();
    if (btn) {
      btn.classList.toggle('saved', nextSavedState);
      const label = btn.nextElementSibling;
      if (label) label.textContent = nextSavedState ? 'Vaulted' : 'Save';
      btn.innerHTML = `<i data-lucide="${nextSavedState ? 'bookmark-check' : 'bookmark'}" class="w-5 h-5"></i>`;
      if (window.lucide) lucide.createIcons();
    }

    showToast(nextSavedState ? '⭐ Saved to Permanent Vault' : 'Removed from Vault');

    try {
      const resp = await fetch(`/api/entries/${encodeURIComponent(entryId)}/toggle-vault`, {
        method: 'POST',
      });
      if (!resp.ok) throw new Error(`Vault API error ${resp.status}`);
    } catch (err) {
      console.error('Vault toggle failed:', err);
      showToast('Failed to save to vault: ' + err.message);
      if (card) card.is_saved = !nextSavedState;
      if (btn) btn.classList.toggle('saved', !nextSavedState);
    }
  }

  function flushPendingDismiss({ keepalive = false } = {}) {
    if (!pendingDismiss) return;
    const { entryId, element, timer } = pendingDismiss;
    clearTimeout(timer);
    pendingDismiss = null;

    state.dismissedIds.add(entryId);
    saveDismissedIds();

    if (element && element.parentNode) {
      element.remove();
    }

    fetch(`/api/reels/${encodeURIComponent(entryId)}/dismiss`, {
      method: 'POST',
      keepalive,
    }).catch((err) => {
      console.warn('Backend dismissal record deferred:', err);
    });
  }

  function undoPendingDismiss() {
    if (!pendingDismiss) return;
    const { card, index, element, timer } = pendingDismiss;
    clearTimeout(timer);
    pendingDismiss = null;

    const insertIdx = Math.min(Math.max(index, 0), state.items.length);
    state.items.splice(insertIdx, 0, card);

    if (element) {
      element.style.display = '';
      reindexRenderedCards();
      state.currentIndex = insertIdx;
      renderQueue();
      updateProgressCounter();
      element.scrollIntoView({ behavior: 'smooth' });
      syncDesktopDossier(card.id, { immediate: true });
    }

    showToast('Restored card', { durationMs: 1600 });
  }

  function skipCard(entryId) {
    // Commit any prior pending dismiss before hiding the next card
    flushPendingDismiss({ keepalive: false });

    const index = state.items.findIndex((c) => c.id === entryId);
    if (index === -1) return;

    const card = state.items[index];
    const element = document.getElementById(`card-${entryId}`);

    // Optimistically remove from visible stream
    state.items.splice(index, 1);
    if (element) {
      element.style.display = 'none';
    }
    reindexRenderedCards();

    state.currentIndex = Math.min(index, Math.max(state.items.length - 1, 0));
    renderQueue();
    updateProgressCounter();
    const nextCard = state.items[state.currentIndex];
    if (nextCard) {
      syncDesktopDossier(nextCard.id, { immediate: false });
    } else {
      renderEmptyDesktopDossier();
    }

    if (state.currentIndex >= state.items.length - 3 && state.hasMore && !state.isLoading) {
      loadBatch(false);
    } else if (state.items.length === 0 && !state.hasMore && !document.getElementById('end-deck-card')) {
      scroller.insertAdjacentHTML('beforeend', renderEndCard());
      if (window.lucide) lucide.createIcons();
    }

    // Wait 3 seconds before persisting dismissal to backend so user can tap Undo
    const timer = setTimeout(() => {
      flushPendingDismiss({ keepalive: false });
    }, 3000);

    pendingDismiss = { entryId, card, index, element, timer };
    showToast('Dismissed', { durationMs: 3000, onUndo: undoPendingDismiss });
  }

  function shareCard(titleEncoded, url) {
    if (navigator.clipboard) {
      navigator.clipboard.writeText(url).then(() => {
        showToast('🔗 Link copied to clipboard');
      }).catch(() => {
        showToast('Share link: ' + url);
      });
    } else {
      showToast('Share link: ' + url);
    }
  }

  async function openDeepDive(entryId) {
    const card = state.items.find((c) => c.id === entryId);
    if (!dialogEl || !dialogContentEl) return;

    dialogTitleEl.textContent = card ? card.title : 'Technical Dossier';
    dialogContentEl.innerHTML = `
      <div style="font-family: var(--font-mono); font-size: 13px; color: var(--cyan); display:flex; align-items:center; gap:8px;">
        <i data-lucide="loader-2" class="w-4 h-4 animate-spin"></i>
        <span>Loading full technical dossier...</span>
      </div>
    `;
    if (window.lucide) lucide.createIcons();
    dialogEl.showModal();

    try {
      const resp = await fetch(`/api/entries/${encodeURIComponent(entryId)}`);
      if (!resp.ok) throw new Error(`HTTP error ${resp.status}`);
      const entry = await resp.json();

      const analysis = entry.analysis || {};
      const meta = entry.metadata || {};

      dialogContentEl.innerHTML = `
        <div style="display:flex; flex-direction:column; gap:12px;">
          <div style="font-size:12px; font-family:var(--font-mono); color:#94a3b8; display:flex; gap:8px; flex-wrap:wrap;">
            <span>Source: <strong style="color:#f1f5f9;">${escapeHtml(entry.source_name || (card && card.source_name) || 'Global Wire')}</strong></span>
            <span>·</span>
            <span>Category: <strong style="color:var(--cyan);">${escapeHtml(entry.category)}</strong></span>
            ${meta.stars ? `<span>·</span><span>Stars: <strong>${Number(meta.stars).toLocaleString()}</strong></span>` : ''}
          </div>

          <div style="background:rgba(255,255,255,0.03); border:1px solid var(--border); border-radius:8px; padding:12px;">
            <div style="font-size:11px; font-family:var(--font-mono); text-transform:uppercase; color:var(--cyan); margin-bottom:4px; font-weight:700;">
              Executive Summary
            </div>
            <p style="font-size:13px; line-height:1.55; color:#cbd5e1; margin:0;">
              ${escapeHtml(entry.summary || 'Summary unavailable.')}
            </p>
          </div>

          ${
            analysis.capability_summary
              ? `<div style="background:rgba(34,211,238,0.05); border:1px solid rgba(34,211,238,0.2); border-radius:8px; padding:12px;">
                  <div style="font-size:11px; font-family:var(--font-mono); text-transform:uppercase; color:var(--cyan); margin-bottom:4px; font-weight:700;">
                    Technical Capability & Innovation
                  </div>
                  <p style="font-size:13px; line-height:1.55; color:#e2e8f0; margin:0;">
                    ${escapeHtml(analysis.capability_summary)}
                  </p>
                </div>`
              : ''
          }

          ${
            analysis.actionable_insight
              ? `<div style="background:rgba(245,158,11,0.05); border:1px solid rgba(245,158,11,0.2); border-radius:8px; padding:12px;">
                  <div style="font-size:11px; font-family:var(--font-mono); text-transform:uppercase; color:var(--amber); margin-bottom:4px; font-weight:700;">
                    Actionable Engineering Insight
                  </div>
                  <p style="font-size:13px; line-height:1.55; color:#e2e8f0; margin:0;">
                    ${escapeHtml(analysis.actionable_insight)}
                  </p>
                </div>`
              : ''
          }

          <div style="display:flex; justify-content:space-between; align-items:center; margin-top:8px; gap:10px; flex-wrap:wrap;">
            <a href="${escapeHtml(entry.url)}" target="_blank" rel="noopener noreferrer" class="load-more-btn">
              <i data-lucide="external-link" class="w-4 h-4"></i>
              <span>Open Canonical Source</span>
            </a>
            <button type="button" onclick="ReelsDeck.toggleVault('${escapeHtml(entryId)}')" class="filter-pill" style="padding:9px 16px;">
              Toggle Vault
            </button>
          </div>
        </div>
      `;
      if (window.lucide) lucide.createIcons();
    } catch (err) {
      dialogContentEl.innerHTML = `
        <div style="color:var(--rose); font-size:13px; font-family:var(--font-mono);">
          Failed to load deep technical dossier: ${escapeHtml(err.message)}
        </div>
      `;
    }
  }

  function renderEmptyDesktopDossier() {
    if (!desktopDossierBodyEl) return;
    if (inspectorStatusBadgeEl) inspectorStatusBadgeEl.textContent = 'IDLE';
    desktopDossierBodyEl.innerHTML = `
      <div style="font-family: var(--font-mono); font-size: 12px; color: #64748b; padding: 8px 0;">
        No active card selected. Switch feed mode or scroll the center stage.
      </div>
    `;
  }

  function getClusterGraph() {
    if (!clusterGraphPromise) {
      clusterGraphPromise = fetch('/api/clusters/graph?days=14&max_nodes=120')
        .then((r) => (r.ok ? r.json() : null))
        .catch(() => null);
    }
    return clusterGraphPromise;
  }

  function findRelatedClusterItems(clusterGraph, entryId) {
    if (!clusterGraph || !Array.isArray(clusterGraph.nodes)) {
      return { clusterLabel: null, items: [] };
    }
    const targetNode = clusterGraph.nodes.find((n) => n.id === entryId);
    if (!targetNode) return { clusterLabel: null, items: [] };

    const clusterLabel = targetNode.cluster_label || null;
    let related = [];

    if (targetNode.cluster_id) {
      related = clusterGraph.nodes.filter(
        (n) => n.id !== entryId && n.cluster_id === targetNode.cluster_id
      );
    }

    if (related.length === 0 && Array.isArray(clusterGraph.edges)) {
      const neighborIds = new Set();
      clusterGraph.edges.forEach((ed) => {
        if (ed.source === entryId) neighborIds.add(ed.target);
        else if (ed.target === entryId) neighborIds.add(ed.source);
      });
      related = clusterGraph.nodes.filter((n) => neighborIds.has(n.id));
    }

    return { clusterLabel, items: related.slice(0, 4) };
  }

  function renderDesktopDossierContent(card, payload) {
    if (!desktopDossierBodyEl) return;
    const { entry, deep, cluster } = payload;
    const analysis = (entry && entry.analysis) || {};
    const council = (deep && deep.council) || null;

    const heatVal =
      card && typeof card.heat_score === 'number' && card.heat_score > 0
        ? card.heat_score.toFixed(1)
        : analysis.threat_velocity !== undefined
          ? `${analysis.threat_velocity}`
          : '—';
    const blastVal =
      analysis.blast_radius_score !== undefined && analysis.blast_radius_score !== null
        ? Number(analysis.blast_radius_score).toFixed(1)
        : '—';
    const verifVal = (card && card.verification_badge) || 'Verified';

    const deepSummary =
      (deep && deep.executive_summary) ||
      analysis.capability_summary ||
      (entry && entry.summary) ||
      'No deep summary available.';

    const councilText =
      (council && (council.consensus_summary || council.final_verdict || council.verdict || council.critique)) ||
      analysis.actionable_insight ||
      null;

    const councilVerdictBadge =
      council && council.decision
        ? `<span class="pane-badge" style="margin-left:auto;">${escapeHtml(council.decision)}</span>`
        : '';

    const tags = Array.from(
      new Set([
        ...((card && card.entities) || []),
        ...((entry && entry.tags) || []),
      ])
    ).slice(0, 10);

    const tagsHtml = tags.length
      ? tags.map((t) => `<span class="entity-tag">${escapeHtml(t)}</span>`).join('')
      : '<span style="font-size:11px; color:#64748b;">No entity tags</span>';

    const relatedHtml =
      cluster && cluster.items && cluster.items.length > 0
        ? cluster.items
            .map(
              (item) => `
              <a href="${escapeHtml(item.url || '#')}" target="_blank" rel="noopener noreferrer" class="cluster-link" title="${escapeHtml(item.title)}">
                <span class="cluster-link-title">${escapeHtml(item.title)}</span>
                <span style="font-family:var(--font-mono); font-size:10px; color:var(--cyan); flex-shrink:0;">↗</span>
              </a>`
            )
            .join('')
        : `<div style="font-size:11px; color:#64748b;">No sibling cluster items in 14d graph.</div>`;

    if (inspectorStatusBadgeEl) inspectorStatusBadgeEl.textContent = 'LIVE';

    desktopDossierBodyEl.innerHTML = `
      <div class="inspector-card">
        <div class="inspector-label">Signal Telemetry</div>
        <div style="font-size:13px; font-weight:700; color:#f8fafc; line-height:1.35;">
          ${escapeHtml((entry && entry.title) || (card && card.title) || 'Intelligence Entry')}
        </div>
        <div class="telemetry-grid">
          <div class="telemetry-cell">
            <span class="telemetry-key">Heat / Vel</span>
            <span class="telemetry-val" style="color:var(--cyan);">${escapeHtml(heatVal)}</span>
          </div>
          <div class="telemetry-cell">
            <span class="telemetry-key">Blast Rad</span>
            <span class="telemetry-val" style="color:var(--amber);">${escapeHtml(blastVal)}</span>
          </div>
          <div class="telemetry-cell">
            <span class="telemetry-key">Signal</span>
            <span class="telemetry-val" style="font-size:11px; color:var(--green);">${escapeHtml(verifVal)}</span>
          </div>
        </div>
      </div>

      <div class="inspector-card">
        <div class="inspector-label">Deep Analysis</div>
        <p style="margin:0; font-size:12.5px; line-height:1.55; color:#cbd5e1;">
          ${escapeHtml(deepSummary)}
        </p>
      </div>

      ${
        councilText
          ? `<div class="inspector-card" style="border-color: rgba(139, 92, 246, 0.28);">
              <div style="display:flex; align-items:center; gap:6px;">
                <span class="inspector-label" style="color:#c4b5fd;">Council & Insight</span>
                ${councilVerdictBadge}
              </div>
              <p style="margin:0; font-size:12.5px; line-height:1.55; color:#e2e8f0;">
                ${escapeHtml(councilText)}
              </p>
            </div>`
          : ''
      }

      <div class="inspector-card">
        <div style="display:flex; align-items:center; justify-content:space-between; gap:6px;">
          <span class="inspector-label">Related Cluster</span>
          ${cluster && cluster.clusterLabel ? `<span style="font-family:var(--font-mono); font-size:10px; color:#94a3b8;">${escapeHtml(cluster.clusterLabel)}</span>` : ''}
        </div>
        <div style="display:flex; flex-direction:column; gap:6px;">
          ${relatedHtml}
        </div>
      </div>

      <div class="inspector-card">
        <div class="inspector-label">Entities & Stack</div>
        <div class="entity-tags-row">
          ${tagsHtml}
        </div>
      </div>
    `;
  }

  function syncDesktopDossier(entryId, { immediate = false } = {}) {
    if (!desktopDossierEl || !desktopDossierBodyEl) return;
    if (window.innerWidth < 900) return;

    clearTimeout(inspectorDebounceTimer);

    const run = async () => {
      const card = state.items.find((c) => c.id === entryId);
      if (!card) return;

      if (dossierCache.has(entryId)) {
        renderDesktopDossierContent(card, dossierCache.get(entryId));
        return;
      }

      if (inspectorStatusBadgeEl) inspectorStatusBadgeEl.textContent = 'SYNCING';
      desktopDossierBodyEl.innerHTML = `
        <div style="font-family: var(--font-mono); font-size: 12px; color: var(--cyan); display:flex; align-items:center; gap:8px; padding:12px 0;">
          <i data-lucide="loader-2" class="w-4 h-4 animate-spin"></i>
          <span>Syncing live dossier...</span>
        </div>
      `;
      if (window.lucide) lucide.createIcons();

      const [entryRes, deepRes, clusterRes] = await Promise.allSettled([
        fetch(`/api/entries/${encodeURIComponent(entryId)}`).then((r) => (r.ok ? r.json() : null)),
        fetch(`/api/entries/${encodeURIComponent(entryId)}/deep-analysis`).then((r) => (r.ok ? r.json() : null)),
        getClusterGraph(),
      ]);

      const entry = entryRes.status === 'fulfilled' ? entryRes.value : null;
      const deep = deepRes.status === 'fulfilled' ? deepRes.value : null;
      const clusterGraph = clusterRes.status === 'fulfilled' ? clusterRes.value : null;
      const cluster = findRelatedClusterItems(clusterGraph, entryId);

      const payload = { entry, deep, cluster };
      dossierCache.set(entryId, payload);

      const currentActive = state.items[state.currentIndex];
      if (currentActive && currentActive.id === entryId) {
        renderDesktopDossierContent(card, payload);
      }
    };

    if (immediate) {
      run();
    } else {
      inspectorDebounceTimer = setTimeout(run, 250);
    }
  }

  function closeDeepDive() {
    if (dialogEl && dialogEl.open) {
      dialogEl.close();
    }
  }

  function scrollToCard(index) {
    const cards = Array.from(scroller.querySelectorAll('.reel-card')).filter(
      (el) => el.style.display !== 'none'
    );
    if (index >= 0 && index < cards.length) {
      cards[index].scrollIntoView({ behavior: 'smooth' });
    }
  }

  let activeObserver = null;
  function setupObserver() {
    if (activeObserver) activeObserver.disconnect();

    const cards = Array.from(scroller.querySelectorAll('.reel-card')).filter(
      (el) => el.style.display !== 'none'
    );

    if ('onscrollsnapchange' in HTMLElement.prototype) {
      if (!snapListenerAttached) {
        snapListenerAttached = true;
        scroller.addEventListener(
          'scrollsnapchange',
          (e) => {
            const target = e.snapTargetBlock;
            if (target && target.dataset.index !== undefined) {
              state.currentIndex = parseInt(target.dataset.index, 10);
              updateProgressCounter();
              const activeCard = state.items[state.currentIndex];
              if (activeCard) {
                syncDesktopDossier(activeCard.id);
              }
              if (state.currentIndex >= state.items.length - 3 && state.hasMore && !state.isLoading) {
                loadBatch(false);
              }
            }
          },
          { passive: true }
        );
      }
    } else {
      activeObserver = new IntersectionObserver(
        (entries) => {
          entries.forEach((entry) => {
            if (entry.isIntersecting && entry.intersectionRatio >= 0.6) {
              const idx = parseInt(entry.target.dataset.index, 10);
              if (!isNaN(idx)) {
                state.currentIndex = idx;
                updateProgressCounter();
                const activeCard = state.items[state.currentIndex];
                if (activeCard) {
                  syncDesktopDossier(activeCard.id);
                }
                if (state.currentIndex >= state.items.length - 3 && state.hasMore && !state.isLoading) {
                  loadBatch(false);
                }
              }
            }
          });
        },
        { root: scroller, threshold: 0.6 }
      );

      cards.forEach((card) => activeObserver.observe(card));
    }
  }

  function setupKeyboardNavigation() {
    window.addEventListener('keydown', (e) => {
      if (dialogEl && dialogEl.open) {
        if (e.key === 'Escape') closeDeepDive();
        return;
      }

      if (['INPUT', 'TEXTAREA', 'SELECT'].includes(document.activeElement.tagName)) return;

      if (e.key === 'ArrowDown' || e.key === 'j' || e.key === 'J') {
        e.preventDefault();
        scrollToCard(state.currentIndex + 1);
      } else if (e.key === 'ArrowUp' || e.key === 'k' || e.key === 'K') {
        e.preventDefault();
        scrollToCard(state.currentIndex - 1);
      } else if (e.key === 's' || e.key === 'S') {
        e.preventDefault();
        const activeCard = state.items[state.currentIndex];
        if (activeCard) toggleVault(activeCard.id);
      } else if (e.key === 'x' || e.key === 'X') {
        e.preventDefault();
        const activeCard = state.items[state.currentIndex];
        if (activeCard) skipCard(activeCard.id);
      } else if (e.key === 'o' || e.key === 'O') {
        e.preventDefault();
        const activeCard = state.items[state.currentIndex];
        if (activeCard && activeCard.url) {
          window.open(activeCard.url, '_blank', 'noopener,noreferrer');
        }
      } else if (e.key === 'Enter') {
        e.preventDefault();
        const activeCard = state.items[state.currentIndex];
        if (activeCard) {
          if (window.innerWidth >= 900) {
            syncDesktopDossier(activeCard.id, { immediate: true });
          } else {
            openDeepDive(activeCard.id);
          }
        }
      }
    });

    window.addEventListener('pagehide', () => {
      flushPendingDismiss({ keepalive: true });
    });
  }

  function init() {
    loadDismissedIds();
    setupKeyboardNavigation();
    loadBatch(true);
  }

  return {
    init,
    setMode,
    toggleVault,
    skipCard,
    undoPendingDismiss,
    hideToast,
    shareCard,
    scrollToCard,
    openDeepDive,
    closeDeepDive,
    loadBatch,
  };
})();

document.addEventListener('DOMContentLoaded', () => {
  ReelsDeck.init();
});
