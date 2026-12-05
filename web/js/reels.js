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
    // Desktop Signal Heatmap state
    heatmapItems: [],
    heatmapWindowHours: 24,
    heatmapGroupBy: 'sector',
    heatmapThreatsOnly: false,
    heatmapCompacted: false,
    heatmapFocusedId: null,
    heatmapOpenId: null,
    heatmapVaultedIds: new Set(),
    heatmapSkippedIds: new Set(),
    heatmapLayoutTiles: [],
  };

  const scroller = document.getElementById('reels-scroller');
  const currentIdxEl = document.getElementById('deck-current-idx');
  const totalIdxEl = document.getElementById('deck-total-idx');
  const progressSuffixEl = document.getElementById('deck-progress-suffix');
  const heatmapShellEl = document.getElementById('heatmap-shell');
  const heatmapCanvasEl = document.getElementById('heatmap-canvas');
  const heatmapPopoverEl = document.getElementById('heatmap-popover');
  const threatsBtnEl = document.getElementById('hm-threats-btn');
  const toastEl = document.getElementById('toast-banner');
  const toastTextEl = document.getElementById('toast-text');
  const toastUndoBtn = document.getElementById('toast-undo-btn');
  const dialogEl = document.getElementById('deep-dive-dialog');
  const dialogTitleEl = document.getElementById('dialog-title');
  const dialogContentEl = document.getElementById('dialog-content');

  let toastTimer = null;
  let pendingDismiss = null;
  let snapListenerAttached = false;
  let hoverTimer = null;
  let resizeUnobserve = null;
  let lastFlipTileRect = null;
  let clusterGraphCachePromise = null;
  const desktopModeQuery = window.matchMedia('(min-width: 900px)');

  function isDesktopHeatmap() {
    return desktopModeQuery.matches && Boolean(heatmapCanvasEl);
  }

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
    if (!currentIdxEl || !totalIdxEl) return;
    if (isDesktopHeatmap()) {
      const visible = getVisibleHeatmapItems();
      const cleared = visible.filter(
        (t) => state.heatmapVaultedIds.has(t.id) || state.heatmapSkippedIds.has(t.id) || t.is_saved
      ).length;
      currentIdxEl.textContent = cleared;
      totalIdxEl.textContent = visible.length;
      if (progressSuffixEl) progressSuffixEl.style.display = 'inline';
      return;
    }
    if (progressSuffixEl) progressSuffixEl.style.display = 'none';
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

            <div class="action-item">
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
      setupObserver();
      if (window.lucide) lucide.createIcons();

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

  function closeDeepDive() {
    if (dialogEl && dialogEl.open) {
      if (lastFlipTileRect && isDesktopHeatmap()) {
        const dlgRect = dialogEl.getBoundingClientRect();
        const dx = lastFlipTileRect.left + lastFlipTileRect.width / 2 - (dlgRect.left + dlgRect.width / 2);
        const dy = lastFlipTileRect.top + lastFlipTileRect.height / 2 - (dlgRect.top + dlgRect.height / 2);
        const sx = Math.max(0.18, lastFlipTileRect.width / Math.max(1, dlgRect.width));
        const sy = Math.max(0.18, lastFlipTileRect.height / Math.max(1, dlgRect.height));
        dialogEl.style.transform = `translate(${dx}px, ${dy}px) scale(${sx}, ${sy})`;
        dialogEl.style.opacity = '0';
        setTimeout(() => {
          dialogEl.style.transform = '';
          dialogEl.style.opacity = '';
          dialogEl.close();
          const focusEl = state.heatmapFocusedId
            ? document.getElementById(`hm-tile-${state.heatmapFocusedId}`)
            : null;
          if (focusEl) focusEl.focus();
        }, 160);
      } else {
        dialogEl.close();
      }
    }
    state.heatmapOpenId = null;
  }

  // =========================================================================
  // Desktop Signal Heatmap Engine (>= 900px)
  // =========================================================================

  function getVisibleHeatmapItems() {
    let list = state.heatmapItems.filter((t) => !state.dismissedIds.has(t.id));
    if (state.heatmapThreatsOnly) {
      list = list.filter((t) => t.verdict_state === 'threat');
    }
    if (state.heatmapCompacted) {
      list = list.filter(
        (t) => !state.heatmapVaultedIds.has(t.id) && !state.heatmapSkippedIds.has(t.id) && !t.is_saved
      );
    }
    return list;
  }

  function tileDensityClass(w, h) {
    const area = w * h;
    const minDim = Math.min(w, h);
    if (minDim < 86 || area < 13000) return 'tile-sm';
    if (minDim < 138 || area < 36000) return 'tile-md';
    return 'tile-lg';
  }

  function iconNameForTile(tile) {
    if (tile.verdict_state === 'threat') return 'shield-alert';
    if (tile.sector === 'REPOS & TOOLS') return 'git-branch';
    if (tile.sector === 'CHINA & POLICY') return 'globe';
    if (tile.verdict_state === 'signal') return 'zap';
    return 'layers';
  }

  function hideHeatmapPopover() {
    clearTimeout(hoverTimer);
    hoverTimer = null;
    if (!heatmapPopoverEl) return;
    heatmapPopoverEl.classList.remove('visible');
    heatmapPopoverEl.setAttribute('aria-hidden', 'true');
  }

  function showHeatmapPopover(tile, anchorRect) {
    if (!heatmapPopoverEl || !tile) return;
    const voicesHtml = (tile.council_voices || [])
      .map(
        (v) => `
        <div class="popover-voice">
          <strong>${escapeHtml(v.persona)}:</strong>${escapeHtml(v.take)}
        </div>`
      )
      .join('');

    heatmapPopoverEl.innerHTML = `
      <div style="display:flex; align-items:center; justify-content:space-between; gap:8px;">
        <span style="font-family:var(--font-mono); font-size:10px; font-weight:700; color:var(--cyan); text-transform:uppercase;">
          ${escapeHtml(tile.sector)} · ${escapeHtml(tile.verdict_state.toUpperCase())}
        </span>
        <span style="font-family:var(--font-mono); font-size:10px; color:#94a3b8;">
          ${escapeHtml(tile.source_name)} · ${escapeHtml(tile.time_ago)}
        </span>
      </div>
      <div style="font-size:13px; font-weight:700; color:#f8fafc; line-height:1.35;">
        ${escapeHtml(tile.title)}
      </div>
      ${voicesHtml}
    `;

    heatmapPopoverEl.classList.add('visible');
    heatmapPopoverEl.setAttribute('aria-hidden', 'false');

    const popRect = heatmapPopoverEl.getBoundingClientRect();
    const vw = window.innerWidth;
    const vh = window.innerHeight;
    let left = anchorRect.right + 10;
    if (left + popRect.width > vw - 12) {
      left = anchorRect.left - popRect.width - 10;
    }
    left = Math.min(Math.max(12, left), vw - popRect.width - 12);

    let top = anchorRect.top;
    if (top + popRect.height > vh - 12) {
      top = vh - popRect.height - 12;
    }
    top = Math.max(66, top);

    heatmapPopoverEl.style.left = `${Math.round(left)}px`;
    heatmapPopoverEl.style.top = `${Math.round(top)}px`;
  }

  function updateTileStampInPlace(entryId) {
    const el = document.getElementById(`hm-tile-${entryId}`);
    if (!el) return;
    const tile = state.heatmapItems.find((t) => t.id === entryId);
    const isVaulted = state.heatmapVaultedIds.has(entryId) || Boolean(tile && tile.is_saved);
    const isSkipped = state.heatmapSkippedIds.has(entryId);

    el.classList.toggle('is-vaulted', isVaulted);
    el.classList.toggle('is-skipped', isSkipped);

    const oldStamp = el.querySelector('.tile-stamp');
    if (oldStamp) oldStamp.remove();

    const topRow = el.querySelector('.tile-top');
    if (topRow && (isVaulted || isSkipped)) {
      const stamp = document.createElement('span');
      stamp.className = `tile-stamp ${isVaulted ? 'vaulted' : 'skipped'}`;
      stamp.textContent = isVaulted ? 'VAULTED' : 'SKIPPED';
      topRow.appendChild(stamp);
    }
    updateProgressCounter();
  }

  function renderHeatmap() {
    if (!heatmapCanvasEl || typeof SquarifiedTreemap === 'undefined') return;
    hideHeatmapPopover();

    const rect = heatmapCanvasEl.getBoundingClientRect();
    if (rect.width <= 10 || rect.height <= 10) return;

    const visibleItems = getVisibleHeatmapItems();
    if (visibleItems.length === 0) {
      state.heatmapLayoutTiles = [];
      heatmapCanvasEl.innerHTML = `
        <div style="height:100%; display:flex; align-items:center; justify-content:center;">
          <div class="end-card-box">
            <h2 style="font-size:18px; font-weight:800; margin:0; color:#fff;">All Signals Cleared</h2>
            <p style="font-size:13px; color:#94a3b8; margin:0;">
              No uncleared tiles match the current filter. Toggle 72h window or reset filters.
            </p>
          </div>
        </div>
      `;
      updateProgressCounter();
      return;
    }

    const { sectors, tiles } = SquarifiedTreemap.layout(
      visibleItems,
      rect.width,
      rect.height,
      { groupBy: state.heatmapGroupBy, sectorHeaderHeight: 22, sectorGap: 6, tileGap: 3 }
    );

    state.heatmapLayoutTiles = tiles;

    const sectorsHtml = sectors
      .map(
        (s) => `
        <div class="sector-box" style="left:${s.x.toFixed(1)}px; top:${s.y.toFixed(1)}px; width:${s.w.toFixed(1)}px; height:${s.h.toFixed(1)}px;">
          ${
            s.headerH > 0
              ? `<div class="sector-header" style="height:${s.headerH.toFixed(1)}px;">
                   <span>${escapeHtml(s.name)}</span>
                   <span style="color:var(--cyan);">${s.count}</span>
                 </div>`
              : ''
          }
        </div>`
      )
      .join('');

    const tilesHtml = tiles
      .map((t) => {
        const item = t.item;
        const densityCls = tileDensityClass(t.w, t.h);
        const verdictCls = `verdict-${item.verdict_state}`;
        const isVaulted = state.heatmapVaultedIds.has(item.id) || Boolean(item.is_saved);
        const isSkipped = state.heatmapSkippedIds.has(item.id);
        const stateCls = isVaulted ? 'is-vaulted' : isSkipped ? 'is-skipped' : '';
        const iconName = iconNameForTile(item);
        const verifiedDot =
          item.verdict_source === 'council'
            ? `<span class="council-verified-dot" title="Verified by Multi-Agent Council"></span>`
            : '';
        const stampHtml = isVaulted
          ? `<span class="tile-stamp vaulted">VAULTED</span>`
          : isSkipped
            ? `<span class="tile-stamp skipped">SKIPPED</span>`
            : '';
        const takeaway = (item.bullets && item.bullets[0]) || item.summary || '';

        return `
          <button type="button"
                  id="hm-tile-${escapeHtml(item.id)}"
                  class="heatmap-tile ${verdictCls} ${densityCls} ${stateCls}"
                  data-id="${escapeHtml(item.id)}"
                  style="left:${t.x.toFixed(1)}px; top:${t.y.toFixed(1)}px; width:${t.w.toFixed(1)}px; height:${t.h.toFixed(1)}px;"
                  aria-label="${escapeHtml(item.title)}">
            <div class="tile-top">
              <div class="tile-ticker-row">
                <i data-lucide="${iconName}" class="w-3.5 h-3.5" style="flex-shrink:0; opacity:0.9;"></i>
                <span class="tile-ticker">${escapeHtml(item.ticker)}</span>
                ${verifiedDot}
              </div>
              ${stampHtml}
            </div>
            <div class="tile-headline">${escapeHtml(item.title)}</div>
            <div class="tile-takeaway">${escapeHtml(takeaway)}</div>
            <div class="tile-meta">
              <span>VEL ${item.velocity} · CLU ${item.cluster_count}</span>
              <span>${escapeHtml(item.time_ago)}</span>
            </div>
          </button>
        `;
      })
      .join('');

    heatmapCanvasEl.innerHTML = sectorsHtml + tilesHtml;
    if (window.lucide) lucide.createIcons();

    heatmapCanvasEl.querySelectorAll('.heatmap-tile').forEach((el) => {
      const id = el.dataset.id;
      const tile = state.heatmapItems.find((x) => x.id === id);

      el.addEventListener('click', () => {
        state.heatmapFocusedId = id;
        openHeatmapTileDialog(id, el);
      });

      el.addEventListener('pointerenter', () => {
        clearTimeout(hoverTimer);
        hoverTimer = setTimeout(() => {
          showHeatmapPopover(tile, el.getBoundingClientRect());
        }, 120);
      });

      el.addEventListener('pointerleave', () => {
        hideHeatmapPopover();
      });

      el.addEventListener('focus', () => {
        state.heatmapFocusedId = id;
      });
    });

    updateProgressCounter();
  }

  async function loadHeatmap() {
    if (!heatmapCanvasEl) return;
    heatmapCanvasEl.innerHTML = `
      <div style="height:100%; display:flex; align-items:center; justify-content:center;">
        <div class="end-card-box">
          <i data-lucide="loader-2" class="w-6 h-6 animate-spin" style="color:var(--cyan);"></i>
          <div style="font-family:var(--font-mono); font-size:13px; color:#94a3b8;">Building Signal Heatmap...</div>
        </div>
      </div>
    `;
    if (window.lucide) lucide.createIcons();

    try {
      const url = `/api/reels/heatmap?window_hours=${state.heatmapWindowHours}&limit=28&group_by=${encodeURIComponent(state.heatmapGroupBy)}`;
      const resp = await fetch(url, { cache: 'no-cache' });
      if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
      const data = await resp.json();

      state.heatmapItems = (data.items || []).filter((t) => !state.dismissedIds.has(t.id));
      state.heatmapItems.forEach((t) => {
        if (t.is_saved) state.heatmapVaultedIds.add(t.id);
      });

      if (data.effective_window_hours && data.effective_window_hours !== state.heatmapWindowHours) {
        state.heatmapWindowHours = data.effective_window_hours;
        syncHeatmapControlButtons();
      }

      renderHeatmap();
      if (!resizeUnobserve && typeof SquarifiedTreemap !== 'undefined') {
        resizeUnobserve = SquarifiedTreemap.observe(heatmapCanvasEl, () => {
          if (isDesktopHeatmap()) renderHeatmap();
        });
      }
    } catch (err) {
      heatmapCanvasEl.innerHTML = `
        <div style="height:100%; display:flex; align-items:center; justify-content:center;">
          <div class="end-card-box">
            <div style="color:var(--rose); font-family:var(--font-mono); font-size:13px;">
              Heatmap load failed: ${escapeHtml(err.message)}
            </div>
          </div>
        </div>
      `;
    }
  }

  function syncHeatmapControlButtons() {
    document.querySelectorAll('[data-hm-window]').forEach((b) => {
      b.classList.toggle('active', Number(b.getAttribute('data-hm-window')) === state.heatmapWindowHours);
    });
    document.querySelectorAll('[data-hm-group]').forEach((b) => {
      b.classList.toggle('active', b.getAttribute('data-hm-group') === state.heatmapGroupBy);
    });
    if (threatsBtnEl) {
      threatsBtnEl.classList.toggle('active-threat', state.heatmapThreatsOnly);
    }
  }

  function setHeatmapWindow(hours) {
    if (state.heatmapWindowHours === hours) return;
    state.heatmapWindowHours = hours;
    state.heatmapCompacted = false;
    syncHeatmapControlButtons();
    loadHeatmap();
  }

  function setHeatmapGroupBy(groupBy) {
    if (state.heatmapGroupBy === groupBy) return;
    state.heatmapGroupBy = groupBy;
    syncHeatmapControlButtons();
    renderHeatmap();
  }

  function toggleThreatsOnly() {
    state.heatmapThreatsOnly = !state.heatmapThreatsOnly;
    syncHeatmapControlButtons();
    renderHeatmap();
  }

  function compactRemaining() {
    state.heatmapCompacted = !state.heatmapCompacted;
    renderHeatmap();
    showToast(state.heatmapCompacted ? 'Compacted to uncleared signals' : 'Showing all signals');
  }

  async function vaultHeatmapTile(entryId) {
    const tile = state.heatmapItems.find((t) => t.id === entryId);
    const currentlySaved = state.heatmapVaultedIds.has(entryId) || Boolean(tile && tile.is_saved);
    const nextSaved = !currentlySaved;

    if (nextSaved) {
      state.heatmapVaultedIds.add(entryId);
      state.heatmapSkippedIds.delete(entryId);
    } else {
      state.heatmapVaultedIds.delete(entryId);
    }
    if (tile) tile.is_saved = nextSaved;

    updateTileStampInPlace(entryId);
    showToast(nextSaved ? '⭐ Saved to Permanent Vault' : 'Removed from Vault');

    try {
      const resp = await fetch(`/api/entries/${encodeURIComponent(entryId)}/toggle-vault`, {
        method: 'POST',
      });
      if (!resp.ok) throw new Error(`Vault API ${resp.status}`);
    } catch (err) {
      showToast('Vault sync error: ' + err.message);
    }
  }

  function undoHeatmapDismiss() {
    if (!pendingDismiss || !pendingDismiss.isHeatmap) return;
    const { entryId, timer } = pendingDismiss;
    clearTimeout(timer);
    pendingDismiss = null;
    state.heatmapSkippedIds.delete(entryId);
    updateTileStampInPlace(entryId);
    showToast('Restored signal tile', { durationMs: 1600 });
  }

  function skipHeatmapTile(entryId) {
    flushPendingDismiss({ keepalive: false });
    state.heatmapSkippedIds.add(entryId);
    state.heatmapVaultedIds.delete(entryId);
    updateTileStampInPlace(entryId);

    if (state.heatmapOpenId === entryId && dialogEl && dialogEl.open) {
      closeDeepDive();
    }

    const timer = setTimeout(() => {
      flushPendingDismiss({ keepalive: false });
    }, 3000);

    pendingDismiss = { entryId, timer, isHeatmap: true };
    showToast('Skipped signal', { durationMs: 3000, onUndo: undoHeatmapDismiss });
  }

  function getClusterGraphCached() {
    if (!clusterGraphCachePromise) {
      clusterGraphCachePromise = fetch('/api/clusters/graph?days=14&max_nodes=120')
        .then((r) => (r.ok ? r.json() : null))
        .catch(() => null);
    }
    return clusterGraphCachePromise;
  }

  async function openHeatmapTileDialog(entryId, sourceEl) {
    const tile = state.heatmapItems.find((t) => t.id === entryId);
    if (!tile || !dialogEl || !dialogContentEl) return;

    hideHeatmapPopover();
    state.heatmapOpenId = entryId;
    dialogTitleEl.textContent = tile.title;

    const tileRect = sourceEl ? sourceEl.getBoundingClientRect() : null;
    lastFlipTileRect = tileRect;

    dialogContentEl.innerHTML = `
      <div style="font-family:var(--font-mono); font-size:13px; color:var(--cyan); display:flex; align-items:center; gap:8px;">
        <i data-lucide="loader-2" class="w-4 h-4 animate-spin"></i>
        <span>Loading Council & Dossier briefing...</span>
      </div>
    `;
    if (window.lucide) lucide.createIcons();

    // CSS FLIP Open Animation
    dialogEl.showModal();
    if (tileRect) {
      const dlgRect = dialogEl.getBoundingClientRect();
      const dx = tileRect.left + tileRect.width / 2 - (dlgRect.left + dlgRect.width / 2);
      const dy = tileRect.top + tileRect.height / 2 - (dlgRect.top + dlgRect.height / 2);
      const sx = Math.max(0.18, tileRect.width / Math.max(1, dlgRect.width));
      const sy = Math.max(0.18, tileRect.height / Math.max(1, dlgRect.height));
      dialogEl.style.transition = 'none';
      dialogEl.style.transform = `translate(${dx}px, ${dy}px) scale(${sx}, ${sy})`;
      dialogEl.style.opacity = '0.5';
      requestAnimationFrame(() => {
        dialogEl.style.transition = '';
        dialogEl.style.transform = 'translate(0, 0) scale(1, 1)';
        dialogEl.style.opacity = '1';
      });
    }

    const [entryRes, deepRes, clusterRes] = await Promise.allSettled([
      fetch(`/api/entries/${encodeURIComponent(entryId)}`).then((r) => (r.ok ? r.json() : null)),
      fetch(`/api/entries/${encodeURIComponent(entryId)}/deep-analysis`).then((r) => (r.ok ? r.json() : null)),
      getClusterGraphCached(),
    ]);

    if (state.heatmapOpenId !== entryId) return;

    const entry = entryRes.status === 'fulfilled' ? entryRes.value : null;
    const deep = deepRes.status === 'fulfilled' ? deepRes.value : null;
    const graph = clusterRes.status === 'fulfilled' ? clusterRes.value : null;

    let relatedHtml = '<span style="font-size:12px; color:#64748b;">Single-source report (no sibling cluster nodes).</span>';
    if (graph && Array.isArray(graph.nodes)) {
      const node = graph.nodes.find((n) => n.id === entryId);
      let siblings = [];
      if (node && node.cluster_id) {
        siblings = graph.nodes.filter((n) => n.id !== entryId && n.cluster_id === node.cluster_id);
      }
      if (siblings.length > 0) {
        relatedHtml = siblings
          .slice(0, 4)
          .map(
            (s) => `
            <a href="${escapeHtml(s.url || '#')}" target="_blank" rel="noopener noreferrer"
               style="display:flex; justify-content:space-between; gap:8px; padding:6px 10px; border-radius:6px; background:rgba(255,255,255,0.03); border:1px solid var(--border); color:#cbd5e1; text-decoration:none; font-size:12px;">
              <span style="overflow:hidden; text-overflow:ellipsis; white-space:nowrap;">${escapeHtml(s.title)}</span>
              <span style="color:var(--cyan); font-family:var(--font-mono); font-size:11px;">↗</span>
            </a>`
          )
          .join('');
      }
    }

    const voicesHtml = (tile.council_voices || [])
      .map(
        (v) => `
        <div class="popover-voice" style="padding:6px 10px; background:rgba(255,255,255,0.02); border-radius:4px;">
          <strong>${escapeHtml(v.persona)}:</strong>${escapeHtml(v.take)}
        </div>`
      )
      .join('');

    const bulletsHtml = (tile.bullets || [])
      .map(
        (b) => `<li style="font-size:13px; color:#e2e8f0; line-height:1.45;">${escapeHtml(b)}</li>`
      )
      .join('');

    const execSummary =
      (deep && deep.executive_summary) ||
      (entry && entry.summary) ||
      tile.summary ||
      'Summary unavailable.';

    dialogContentEl.innerHTML = `
      <div style="display:flex; flex-direction:column; gap:12px;">
        <div style="display:flex; flex-wrap:wrap; gap:8px; align-items:center; font-family:var(--font-mono); font-size:11px; color:#94a3b8;">
          <span class="badge-chip badge-cyan">${escapeHtml(tile.sector)}</span>
          <span class="badge-chip badge-amber">${escapeHtml(tile.verdict_state.toUpperCase())} (${escapeHtml(tile.verdict_source)})</span>
          <span>VEL ${tile.velocity}</span>
          <span>·</span>
          <span>CLU ${tile.cluster_count}</span>
          <span>·</span>
          <span>${escapeHtml(tile.source_name)} · ${escapeHtml(tile.time_ago)}</span>
        </div>

        <div style="background:rgba(255,255,255,0.03); border:1px solid var(--border); border-radius:8px; padding:12px;">
          <div style="font-size:10px; font-family:var(--font-mono); text-transform:uppercase; color:var(--cyan); margin-bottom:4px; font-weight:700;">
            Executive & Technical Briefing
          </div>
          <p style="font-size:13px; line-height:1.55; color:#cbd5e1; margin:0;">
            ${escapeHtml(execSummary)}
          </p>
        </div>

        ${
          bulletsHtml
            ? `<ul style="margin:0; padding-left:18px; display:flex; flex-direction:column; gap:6px;">${bulletsHtml}</ul>`
            : ''
        }

        ${
          voicesHtml
            ? `<div style="display:flex; flex-direction:column; gap:6px;">
                 <div style="font-size:10px; font-family:var(--font-mono); text-transform:uppercase; color:#c4b5fd; font-weight:700;">
                   Council Voices
                 </div>
                 ${voicesHtml}
               </div>`
            : ''
        }

        <div style="display:flex; flex-direction:column; gap:6px;">
          <div style="font-size:10px; font-family:var(--font-mono); text-transform:uppercase; color:var(--cyan); font-weight:700;">
            Cluster Corroboration
          </div>
          ${relatedHtml}
        </div>

        <div style="display:flex; justify-content:space-between; align-items:center; margin-top:6px; gap:10px; flex-wrap:wrap;">
          <a href="${escapeHtml(tile.url)}" target="_blank" rel="noopener noreferrer" class="load-more-btn">
            <i data-lucide="external-link" class="w-4 h-4"></i>
            <span>Open Canonical Source</span>
          </a>
          <div style="display:flex; gap:8px;">
            <button type="button" onclick="ReelsDeck.vaultHeatmapTile('${escapeHtml(entryId)}')" class="filter-pill" style="padding:8px 14px; color:var(--amber); border-color:rgba(245,158,11,0.45);">
              VAULT (S)
            </button>
            <button type="button" onclick="ReelsDeck.skipHeatmapTile('${escapeHtml(entryId)}')" class="filter-pill" style="padding:8px 14px; color:#fca5a5; border-color:rgba(248,113,113,0.45);">
              SKIP (X)
            </button>
          </div>
        </div>
      </div>
    `;
    if (window.lucide) lucide.createIcons();
  }

  function moveHeatmapFocus(direction) {
    const tiles = state.heatmapLayoutTiles;
    if (!tiles.length) return;

    let current = tiles.find((t) => t.item.id === state.heatmapFocusedId);
    if (!current) {
      const firstId = tiles[0].item.id;
      state.heatmapFocusedId = firstId;
      const firstEl = document.getElementById(`hm-tile-${firstId}`);
      if (firstEl) firstEl.focus();
      return;
    }

    const cx = current.x + current.w / 2;
    const cy = current.y + current.h / 2;

    let best = null;
    let bestScore = Infinity;

    tiles.forEach((cand) => {
      if (cand.item.id === current.item.id) return;
      const nx = cand.x + cand.w / 2;
      const ny = cand.y + cand.h / 2;
      const dx = nx - cx;
      const dy = ny - cy;

      if (direction === 'right' && dx <= 4) return;
      if (direction === 'left' && dx >= -4) return;
      if (direction === 'down' && dy <= 4) return;
      if (direction === 'up' && dy >= -4) return;

      const primary = direction === 'left' || direction === 'right' ? Math.abs(dx) : Math.abs(dy);
      const secondary = direction === 'left' || direction === 'right' ? Math.abs(dy) : Math.abs(dx);
      const score = primary + secondary * 2.2;
      if (score < bestScore) {
        bestScore = score;
        best = cand;
      }
    });

    if (best) {
      state.heatmapFocusedId = best.item.id;
      const el = document.getElementById(`hm-tile-${best.item.id}`);
      if (el) el.focus();
    }
  }

  function openLargestUnclearedTile() {
    const visible = getVisibleHeatmapItems().filter(
      (t) => !state.heatmapVaultedIds.has(t.id) && !state.heatmapSkippedIds.has(t.id) && !t.is_saved
    );
    if (!visible.length) {
      showToast('All visible tiles are already cleared');
      return;
    }
    const largest = visible.slice().sort((a, b) => b.area_weight - a.area_weight)[0];
    state.heatmapFocusedId = largest.id;
    const el = document.getElementById(`hm-tile-${largest.id}`);
    if (el) el.focus();
    openHeatmapTileDialog(largest.id, el);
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
      if (['INPUT', 'TEXTAREA', 'SELECT'].includes(document.activeElement.tagName)) return;

      if (isDesktopHeatmap()) {
        if (dialogEl && dialogEl.open) {
          if (e.key === 'Escape') {
            e.preventDefault();
            closeDeepDive();
          } else if (e.key === 's' || e.key === 'S') {
            e.preventDefault();
            if (state.heatmapOpenId) vaultHeatmapTile(state.heatmapOpenId);
          } else if (e.key === 'x' || e.key === 'X') {
            e.preventDefault();
            if (state.heatmapOpenId) skipHeatmapTile(state.heatmapOpenId);
          }
          return;
        }

        if (e.key === 'ArrowRight') {
          e.preventDefault();
          moveHeatmapFocus('right');
        } else if (e.key === 'ArrowLeft') {
          e.preventDefault();
          moveHeatmapFocus('left');
        } else if (e.key === 'ArrowDown') {
          e.preventDefault();
          moveHeatmapFocus('down');
        } else if (e.key === 'ArrowUp') {
          e.preventDefault();
          moveHeatmapFocus('up');
        } else if (e.key === 'n' || e.key === 'N') {
          e.preventDefault();
          openLargestUnclearedTile();
        } else if (e.key === 's' || e.key === 'S') {
          e.preventDefault();
          if (state.heatmapFocusedId) vaultHeatmapTile(state.heatmapFocusedId);
        } else if (e.key === 'x' || e.key === 'X') {
          e.preventDefault();
          if (state.heatmapFocusedId) skipHeatmapTile(state.heatmapFocusedId);
        } else if (e.key === 'Enter' && state.heatmapFocusedId) {
          const activeTileEl = document.getElementById(`hm-tile-${state.heatmapFocusedId}`);
          if (document.activeElement !== activeTileEl) {
            e.preventDefault();
            openHeatmapTileDialog(state.heatmapFocusedId, activeTileEl);
          }
        }
        return;
      }

      if (dialogEl && dialogEl.open) {
        if (e.key === 'Escape') closeDeepDive();
        return;
      }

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

  function init() {
    loadDismissedIds();
    setupKeyboardNavigation();
    if (isDesktopHeatmap()) {
      loadHeatmap();
    } else {
      loadBatch(true);
    }

    desktopModeQuery.addEventListener('change', (ev) => {
      if (ev.matches) {
        if (state.heatmapItems.length === 0) loadHeatmap();
        else renderHeatmap();
      } else if (state.items.length === 0) {
        loadBatch(true);
      }
    });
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
    setHeatmapWindow,
    setHeatmapGroupBy,
    toggleThreatsOnly,
    compactRemaining,
    vaultHeatmapTile,
    skipHeatmapTile,
  };
})();

document.addEventListener('DOMContentLoaded', () => {
  ReelsDeck.init();
});
