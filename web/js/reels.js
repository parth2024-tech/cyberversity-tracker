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
  };

  const scroller = document.getElementById('reels-scroller');
  const currentIdxEl = document.getElementById('deck-current-idx');
  const totalIdxEl = document.getElementById('deck-total-idx');
  const toastEl = document.getElementById('toast-banner');
  const toastTextEl = document.getElementById('toast-text');
  const toastUndoBtn = document.getElementById('toast-undo-btn');
  const dialogEl = document.getElementById('deep-dive-dialog');
  const dialogTitleEl = document.getElementById('dialog-title');
  const dialogContentEl = document.getElementById('dialog-content');
  const offlinePillEl = document.getElementById('offline-pill');

  let toastTimer = null;
  let pendingDismiss = null;
  let snapListenerAttached = false;
  let activeFetchController = null;
  let loadGeneration = 0;
  let hasLoadError = false;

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
    const s = String(url).trim();
    try {
      const parsed = new URL(s, window.location.origin);
      return (parsed.protocol === 'http:' || parsed.protocol === 'https:') ? parsed.href : '';
    } catch (_) {
      return '';
    }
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
      const ids = [...state.dismissedIds];
      if (ids.length > 500) {
        const trimmed = ids.slice(ids.length - 500);
        state.dismissedIds = new Set(trimmed);
        localStorage.setItem('reels_dismissed_ids', JSON.stringify(trimmed));
      } else {
        localStorage.setItem('reels_dismissed_ids', JSON.stringify(ids));
      }
    } catch (e) {
      console.warn('Could not save dismissed IDs:', e);
    }
  }

  function updateOfflineIndicator() {
    const isOffline = typeof navigator !== 'undefined' && navigator.onLine === false;
    if (offlinePillEl) {
      offlinePillEl.hidden = !isOffline;
    }
  }

  function renderErrorCard(message) {
    const isOffline = typeof navigator !== 'undefined' && navigator.onLine === false;
    const title = isOffline ? 'Offline Mode' : 'Connection Interrupted';
    const detail = isOffline
      ? 'You are currently offline and no cached cards are available for this filter.'
      : (message || 'Could not reach the intelligence feed.');
    return `
      <section class="reel-card" id="error-deck-card" aria-label="Feed Error">
        <div class="end-card-box">
          <div style="width: 48px; height: 48px; border-radius: 50%; background: rgba(245, 158, 11, 0.15); border: 1px solid var(--amber); display: flex; align-items: center; justify-content: center;">
            <i data-lucide="wifi-off" class="w-6 h-6" style="color: var(--amber);"></i>
          </div>
          <h2 style="font-size: 20px; font-weight: 800; margin: 0; color: #fff;">${escapeHtml(title)}</h2>
          <p style="font-size: 13px; color: #94a3b8; margin: 0; line-height: 1.5;">
            ${escapeHtml(detail)}
          </p>
          <button type="button" class="load-more-btn" data-action="retry-load">
            <i data-lucide="refresh-cw" class="w-4 h-4"></i>
            <span>Retry Feed</span>
          </button>
        </div>
      </section>
    `;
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
    if (!currentIdxEl || !totalIdxEl) return;
    const activeNum = state.items.length === 0 ? 0 : Math.min(state.currentIndex + 1, state.items.length);
    currentIdxEl.textContent = activeNum;
    totalIdxEl.textContent = state.items.length;
  }

  function badgeClassForCategory(cat) {
    if (cat === 'ai_models') return 'badge-violet';
    if (cat === 'cyber_tools') return 'badge-amber';
    if (cat === 'ai_research') return 'badge-green';
    return 'badge-cyan';
  }

  function corroborationMeta(status) {
    if (status === 'primary_tier1') return { label: 'Primary', cls: 'badge-cyan' };
    if (status === 'corroborated') return { label: 'Corroborated', cls: 'badge-green' };
    if (status === 'single_source_unverified') return { label: 'Single-Source', cls: 'badge-muted' };
    return null;
  }

  function hydrateCorroborationPills(rootEl) {
    if (!rootEl) return;
    rootEl.querySelectorAll('.js-corrob-pill[data-corrob-status]').forEach((el) => {
      const meta = corroborationMeta(el.dataset.corrobStatus);
      if (meta) {
        el.textContent = meta.label;
      }
    });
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

    const corrobMeta = corroborationMeta(card.corroboration_status);
    const corrobBadgeHtml = corrobMeta
      ? `<span class="badge-chip ${corrobMeta.cls} js-corrob-pill" data-corrob-status="${escapeHtml(card.corroboration_status)}"></span>`
      : '';

    const showSummary = card.summary && !(card.bullets || []).some((b) => card.summary.startsWith(b.slice(0, 35)));
    const summaryHtml = showSummary
      ? `<p class="card-summary">${escapeHtml(card.summary)}</p>`
      : '';

    const safeCardUrl = safeUrl(card.url);
    const sourceLinkHtml = safeCardUrl
      ? `<a href="${escapeHtml(safeCardUrl)}"
            target="_blank"
            rel="noopener noreferrer"
            class="action-btn"
            title="Open source repository or article"
            aria-label="Open source link">
           <i data-lucide="external-link" class="w-5 h-5"></i>
         </a>`
      : `<button type="button" class="action-btn" disabled title="No valid source link" aria-label="No valid source link">
           <i data-lucide="external-link" class="w-5 h-5" style="opacity:0.4;"></i>
         </button>`;

    return `
      <section class="reel-card ${escapeHtml(card.accent_class)}" id="card-${escapeHtml(card.id)}" data-id="${escapeHtml(card.id)}" data-index="${index}" aria-label="${escapeHtml(card.title)}">
        <div class="reel-stage">
          <article class="intel-card">
            <header class="card-header">
              <div class="meta-badges-row">
                <span class="badge-chip ${badgeColor}">${escapeHtml(card.verification_badge)}</span>
                ${starsHtml}
                ${langBadgeHtml}
                ${corrobBadgeHtml}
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
            </footer>
          </article>

          <!-- Adjacent One-Thumb Action Rail (vertical right on desktop, horizontal bottom on <= 640px) -->
          <aside class="action-rail" aria-label="Card actions">
            <div class="action-item">
              <button type="button"
                      class="action-btn ${isSaved ? 'saved' : ''}"
                      id="vault-btn-${escapeHtml(card.id)}"
                      data-action="vault"
                      data-entry-id="${escapeHtml(card.id)}"
                      title="${isSaved ? 'Remove from Vault' : 'Save to Vault'}"
                      aria-label="Toggle Vault bookmark">
                <i data-lucide="${isSaved ? 'bookmark-check' : 'bookmark'}" class="w-5 h-5"></i>
              </button>
              <span class="action-label">${isSaved ? 'Vaulted' : 'Save'}</span>
            </div>

            <div class="action-item">
              <button type="button"
                      class="action-btn"
                      data-action="deep-dive"
                      data-entry-id="${escapeHtml(card.id)}"
                      title="Deep Technical Dossier"
                      aria-label="Inspect deep technical details">
                <i data-lucide="microscope" class="w-5 h-5" style="color: var(--cyan);"></i>
              </button>
              <span class="action-label">Dossier</span>
            </div>

            <div class="action-item">
              <button type="button"
                      class="action-btn"
                      data-action="skip"
                      data-entry-id="${escapeHtml(card.id)}"
                      title="Dismiss and hide permanently"
                      aria-label="Dismiss card">
                <i data-lucide="chevron-down" class="w-5 h-5"></i>
              </button>
              <span class="action-label">Skip</span>
            </div>

            <div class="action-item">
              ${sourceLinkHtml}
              <span class="action-label">Source</span>
            </div>

            <div class="action-item">
              <button type="button"
                      class="action-btn"
                      data-action="share"
                      data-share-title="${escapeHtml(card.title)}"
                      data-share-url="${escapeHtml(safeCardUrl)}"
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
            <button type="button" class="filter-pill" style="flex:1;" data-action="set-mode" data-mode="top">⚡ Top</button>
            <button type="button" class="filter-pill" style="flex:1;" data-action="set-mode" data-mode="repos">📦 Repos</button>
            <button type="button" class="filter-pill" style="flex:1;" data-action="set-mode" data-mode="research">🧪 Research</button>
          </div>
        </div>
      </section>
    `;
  }

  async function loadBatch(reset = false, emptyPagesCount = 0) {
    if (reset) {
      if (activeFetchController) {
        activeFetchController.abort();
        activeFetchController = null;
      }
      loadGeneration += 1;
    } else if (state.isLoading) {
      return;
    }

    const myGen = loadGeneration;
    state.isLoading = true;
    hasLoadError = false;

    if (reset) {
      flushPendingDismiss({ keepalive: false });
      state.cursor = 0;
      state.items = [];
      state.currentIndex = 0;
      updateProgressCounter();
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

    const controller = new AbortController();
    activeFetchController = controller;
    const timeoutId = setTimeout(() => controller.abort(), 10000);

    try {
      const resp = await fetch(
        `/api/reels?mode=${encodeURIComponent(state.mode)}&cursor=${state.cursor}&limit=15`,
        { cache: 'no-cache', signal: controller.signal }
      );
      if (!resp.ok) throw new Error(`HTTP error ${resp.status}`);
      const data = await resp.json();

      if (myGen !== loadGeneration) return;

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
        const endHtml = !state.hasMore || (newCards.length === 0 && !state.hasMore) ? renderEndCard() : '';
        scroller.innerHTML = cardsHtml + endHtml;
        hydrateCorroborationPills(scroller);
        scroller.scrollTo({ top: 0, behavior: 'instant' });
      } else {
        const startIndex = state.items.length;
        state.items = state.items.concat(newCards);

        const oldEnd = document.getElementById('end-deck-card');
        if (oldEnd) oldEnd.remove();

        const cardsHtml = newCards.map((c, i) => renderCard(c, startIndex + i)).join('');
        const endHtml = !state.hasMore ? renderEndCard() : '';
        scroller.insertAdjacentHTML('beforeend', cardsHtml + endHtml);
        hydrateCorroborationPills(scroller);
      }

      updateProgressCounter();
      setupObserver();
      if (window.lucide) lucide.createIcons();

      const nextEmptyCount = newCards.length === 0 ? emptyPagesCount + 1 : 0;
      if (state.items.length < 5 && state.hasMore && nextEmptyCount < 3) {
        state.isLoading = false;
        await loadBatch(false, nextEmptyCount);
        return;
      }
      if (state.items.length === 0 && !document.getElementById('end-deck-card')) {
        scroller.innerHTML = renderEndCard();
        if (window.lucide) lucide.createIcons();
      }
    } catch (err) {
      if (myGen !== loadGeneration) return;
      hasLoadError = true;
      const errMsg = err && err.name === 'AbortError' ? 'Request timed out' : (err && err.message ? err.message : 'Network error');
      console.error('Failed to load reels batch:', err);
      if (reset) {
        scroller.innerHTML = renderErrorCard(errMsg);
        updateProgressCounter();
        if (window.lucide) lucide.createIcons();
      }
      showToast('Error loading reels: ' + errMsg);
    } finally {
      clearTimeout(timeoutId);
      if (activeFetchController === controller) {
        activeFetchController = null;
      }
      if (myGen === loadGeneration) {
        state.isLoading = false;
      }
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
      const revertedState = !nextSavedState;
      if (card) card.is_saved = revertedState;
      if (btn) {
        btn.classList.toggle('saved', revertedState);
        btn.title = revertedState ? 'Remove from Vault' : 'Save to Vault';
        const label = btn.nextElementSibling;
        if (label) label.textContent = revertedState ? 'Vaulted' : 'Save';
        btn.innerHTML = `<i data-lucide="${revertedState ? 'bookmark-check' : 'bookmark'}" class="w-5 h-5"></i>`;
        if (window.lucide) lucide.createIcons();
      }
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
    })
      .then((resp) => {
        if (!resp.ok) {
          console.warn(`Backend dismissal returned HTTP ${resp.status}; kept locally dismissed.`);
        }
      })
      .catch((err) => {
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
      updateProgressCounter();
      element.scrollIntoView({ behavior: 'smooth' });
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
    updateProgressCounter();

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
    const cleanUrl = safeUrl(url);
    if (!cleanUrl) {
      showToast('No valid http(s) link to share');
      return;
    }
    if (navigator.clipboard) {
      navigator.clipboard.writeText(cleanUrl).then(() => {
        showToast('🔗 Link copied to clipboard');
      }).catch(() => {
        showToast('Share link: ' + cleanUrl);
      });
    } else {
      showToast('Share link: ' + cleanUrl);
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

    const diveController = new AbortController();
    const diveTimeout = setTimeout(() => diveController.abort(), 10000);
    try {
      const resp = await fetch(`/api/entries/${encodeURIComponent(entryId)}`, {
        signal: diveController.signal,
      });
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
            ${
              safeUrl(entry.url)
                ? `<a href="${escapeHtml(safeUrl(entry.url))}" target="_blank" rel="noopener noreferrer" class="load-more-btn">
                     <i data-lucide="external-link" class="w-4 h-4"></i>
                     <span>Open Canonical Source</span>
                   </a>`
                : ''
            }
            <button type="button" data-action="vault" data-entry-id="${escapeHtml(entryId)}" class="filter-pill" style="padding:9px 16px;">
              Toggle Vault
            </button>
          </div>
        </div>
      `;
      if (window.lucide) lucide.createIcons();
    } catch (err) {
      const msg = err && err.name === 'AbortError' ? 'Request timed out' : (err && err.message ? err.message : 'Network error');
      dialogContentEl.innerHTML = `
        <div style="color:var(--rose); font-size:13px; font-family:var(--font-mono);">
          Failed to load deep technical dossier: ${escapeHtml(msg)}
        </div>
      `;
    } finally {
      clearTimeout(diveTimeout);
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

      if (e.key === 'ArrowDown' || e.key === 'j') {
        e.preventDefault();
        scrollToCard(state.currentIndex + 1);
      } else if (e.key === 'ArrowUp' || e.key === 'k') {
        e.preventDefault();
        scrollToCard(state.currentIndex - 1);
      } else if (e.key === 's' || e.key === 'S') {
        e.preventDefault();
        const activeCard = state.items[state.currentIndex];
        if (activeCard) toggleVault(activeCard.id);
      } else if (e.key === 'Enter') {
        e.preventDefault();
        const activeCard = state.items[state.currentIndex];
        if (activeCard) openDeepDive(activeCard.id);
      }
    });

    window.addEventListener('pagehide', () => {
      flushPendingDismiss({ keepalive: true });
    });
  }

  function setupDelegatedActions() {
    const handleActionClick = (e) => {
      const btn = e.target.closest('[data-action]');
      if (!btn) return;
      const action = btn.getAttribute('data-action');
      const entryId = btn.getAttribute('data-entry-id');
      if (action === 'vault' && entryId) {
        toggleVault(entryId);
      } else if (action === 'deep-dive' && entryId) {
        openDeepDive(entryId);
      } else if (action === 'skip' && entryId) {
        skipCard(entryId);
      } else if (action === 'share') {
        shareCard(btn.getAttribute('data-share-title') || '', btn.getAttribute('data-share-url') || '');
      } else if (action === 'set-mode') {
        const mode = btn.getAttribute('data-mode');
        if (mode) setMode(mode);
      } else if (action === 'retry-load') {
        loadBatch(true);
      }
    };
    if (scroller) scroller.addEventListener('click', handleActionClick);
    if (dialogContentEl) dialogContentEl.addEventListener('click', handleActionClick);
  }

  function registerServiceWorker() {
    if ('serviceWorker' in navigator) {
      navigator.serviceWorker.register('/sw.js', { scope: '/' })
        .catch((err) => console.warn('[PWA] Service Worker registration failed:', err));
    }
  }

  function init() {
    loadDismissedIds();
    updateOfflineIndicator();
    window.addEventListener('offline', () => {
      updateOfflineIndicator();
      showToast('Offline mode — showing cached intelligence');
    });
    window.addEventListener('online', () => {
      updateOfflineIndicator();
      if (hasLoadError || state.items.length === 0) {
        loadBatch(true);
      }
    });
    registerServiceWorker();
    setupDelegatedActions();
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
    openDeepDive,
    closeDeepDive,
    loadBatch,
  };
})();

document.addEventListener('DOMContentLoaded', () => {
  ReelsDeck.init();
});
