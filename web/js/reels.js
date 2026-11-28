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
  const dialogEl = document.getElementById('deep-dive-dialog');
  const dialogTitleEl = document.getElementById('dialog-title');
  const dialogContentEl = document.getElementById('dialog-content');

  let toastTimer = null;

  function showToast(msg) {
    if (!toastEl || !toastTextEl) return;
    toastTextEl.textContent = msg;
    toastEl.classList.add('show');
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => {
      toastEl.classList.remove('show');
    }, 2200);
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

  function updateProgressCounter() {
    if (!currentIdxEl || !totalIdxEl) return;
    const activeNum = Math.min(state.currentIndex + 1, Math.max(state.items.length, 1));
    currentIdxEl.textContent = activeNum;
    totalIdxEl.textContent = Math.max(state.items.length, 1);
  }

  function renderCard(card, index) {
    const isSaved = Boolean(card.is_saved);
    const bulletsHtml = (card.bullets || [])
      .map(
        (b) => `
        <div class="bullet-item">
          <i data-lucide="check" class="w-3.5 h-3.5"></i>
          <span>${b}</span>
        </div>`
      )
      .join('');

    const entitiesHtml = (card.entities || [])
      .map((e) => `<span class="entity-tag">${e}</span>`)
      .join('');

    const langBadgeHtml = card.lang_tag
      ? `<span class="badge-chip badge-amber">${card.lang_tag}</span>`
      : '';

    const starsHtml = card.stars
      ? `<span class="badge-chip badge-cyan">★ ${card.stars.toLocaleString()}</span>`
      : '';

    return `
      <section class="reel-card ${card.accent_class}" id="card-${card.id}" data-id="${card.id}" data-index="${index}" aria-label="${card.title}">
        <div class="card-content-wrap">
          <div class="meta-badges-row">
            <span class="badge-chip badge-cyan">${card.verification_badge}</span>
            ${starsHtml}
            ${langBadgeHtml}
            <span class="source-meta-text">${card.source_name} · ${card.time_ago}</span>
          </div>

          <h2 class="card-headline">${card.title}</h2>

          <div class="bullets-container">
            ${bulletsHtml}
          </div>

          <div class="entity-tags-row">
            ${entitiesHtml}
          </div>
        </div>

        <!-- Right Hand One-Thumb Action Rail -->
        <aside class="action-rail" aria-label="Card actions">
          <button class="action-btn ${isSaved ? 'saved' : ''}" 
                  id="vault-btn-${card.id}" 
                  onclick="ReelsDeck.toggleVault('${card.id}')"
                  title="${isSaved ? 'Remove from Vault' : 'Save to Vault'}"
                  aria-label="Toggle Vault bookmark">
            <i data-lucide="${isSaved ? 'bookmark-check' : 'bookmark'}" class="w-5 h-5"></i>
          </button>
          <span class="action-label">${isSaved ? 'Vaulted' : 'Save'}</span>

          <button class="action-btn" 
                  onclick="ReelsDeck.openDeepDive('${card.id}')"
                  title="Deep Technical Dossier"
                  aria-label="Inspect deep technical details">
            <i data-lucide="microscope" class="w-5 h-5 text-cyan-400"></i>
          </button>
          <span class="action-label">Deep Dive</span>

          <button class="action-btn" 
                  onclick="ReelsDeck.skipCard('${card.id}')"
                  title="Dismiss and hide permanently"
                  aria-label="Dismiss card">
            <i data-lucide="chevron-down" class="w-5 h-5 text-slate-300"></i>
          </button>
          <span class="action-label">Skip</span>

          <a href="${card.url}" 
             target="_blank" 
             rel="noopener noreferrer" 
             class="action-btn"
             title="Open source repository or paper"
             aria-label="Open source link">
            <i data-lucide="external-link" class="w-5 h-5 text-slate-400"></i>
          </a>
          <span class="action-label">Source</span>

          <button class="action-btn" 
                  onclick="ReelsDeck.shareCard('${encodeURIComponent(card.title)}', '${card.url}')"
                  title="Share link"
                  aria-label="Share card link">
            <i data-lucide="share-2" class="w-5 h-5 text-slate-400"></i>
          </button>
          <span class="action-label">Share</span>
        </aside>
      </section>
    `;
  }

  function renderEndCard() {
    return `
      <section class="reel-card end-card" id="end-deck-card" aria-label="End of Stream">
        <div class="end-card-box">
          <div style="width: 48px; height: 48px; border-radius: 50%; background: rgba(34, 211, 238, 0.15); border: 1px solid var(--cyan); display: flex; align-items: center; justify-content: center;">
            <i data-lucide="check-check" class="w-6 h-6 text-cyan-400"></i>
          </div>
          <h2 style="font-size: 20px; font-weight: 800; margin: 0; color: #fff;">Caught Up on Feed</h2>
          <p style="font-size: 13px; color: #94a3b8; margin: 0; line-height: 1.5;">
            You have triaged all active intelligence in the 14-day freshness window (<strong style="color:#f1f5f9;">${state.items.length} items</strong>).
          </p>

          <div style="display: flex; gap: 8px; margin-top: 6px; width: 100%;">
            <button class="filter-pill" style="flex:1;" onclick="ReelsDeck.setMode('watchlist')">🎯 Watchlist</button>
            <button class="filter-pill" style="flex:1;" onclick="ReelsDeck.setMode('china')">🇨🇳 China Radar</button>
          </div>
        </div>
      </section>
    `;
  }

  async function loadBatch(reset = false) {
    if (state.isLoading) return;
    state.isLoading = true;

    if (reset) {
      state.cursor = 0;
      state.items = [];
      state.currentIndex = 0;
      scroller.innerHTML = `
        <div class="reel-card" style="align-items:center; justify-content:center; text-align:center;">
          <div style="font-family: var(--font-mono); font-size: 14px; color: var(--cyan); display: flex; align-items: center; gap: 8px;">
            <i data-lucide="loader-2" class="w-5 h-5 animate-spin"></i>
            <span>Fetching fresh intelligence...</span>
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

      // Guard against offset-shift duplicates during live ingestion
      const existingIds = new Set(state.items.map((c) => c.id));
      const newCards = (data.items || []).filter(
        (c) => !state.dismissedIds.has(c.id) && !existingIds.has(c.id)
      );

      state.hasMore = Boolean(data.has_more);
      state.cursor = data.next_cursor || (state.cursor + (data.items || []).length);

      if (reset) {
        state.items = newCards;
        const cardsHtml = newCards.map((c, i) => renderCard(c, i)).join('');
        const endHtml = !state.hasMore ? renderEndCard() : '';
        scroller.innerHTML = cardsHtml + endHtml;
        scroller.scrollTo({ top: 0, behavior: 'instant' });
      } else {
        const startIndex = state.items.length;
        state.items = state.items.concat(newCards);

        // Remove old end-card if present
        const oldEnd = document.getElementById('end-deck-card');
        if (oldEnd) oldEnd.remove();

        const cardsHtml = newCards.map((c, i) => renderCard(c, startIndex + i)).join('');
        const endHtml = !state.hasMore ? renderEndCard() : '';
        scroller.insertAdjacentHTML('beforeend', cardsHtml + endHtml);
      }

      updateProgressCounter();
      setupObserver();
      if (window.lucide) lucide.createIcons();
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

    // Optimistic UI update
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
      // Revert optimistic state
      if (card) card.is_saved = !nextSavedState;
      if (btn) btn.classList.toggle('saved', !nextSavedState);
    }
  }

  async function skipCard(entryId) {
    state.dismissedIds.add(entryId);
    saveDismissedIds();

    // Scroll to next card immediately
    scrollToCard(state.currentIndex + 1);

    // Persist soft-purge and update Rocchio negative vector centroid
    fetch(`/api/reels/${encodeURIComponent(entryId)}/dismiss`, { method: 'POST' }).catch((err) => {
      console.warn('Backend dismissal record deferred:', err);
    });
  }

  function shareCard(titleEncoded, url) {
    const title = decodeURIComponent(titleEncoded);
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
            <span>Source: <strong style="color:#f1f5f9;">${entry.source_name || card.source_name}</strong></span>
            <span>·</span>
            <span>Category: <strong style="color:var(--cyan);">${entry.category}</strong></span>
            ${meta.stars ? `<span>·</span><span>Stars: <strong>${meta.stars.toLocaleString()}</strong></span>` : ''}
          </div>

          <div style="background:rgba(255,255,255,0.03); border:1px solid var(--border); border-radius:8px; padding:12px;">
            <div style="font-size:11px; font-family:var(--font-mono); text-transform:uppercase; color:var(--cyan); margin-bottom:4px; font-weight:700;">
              Executive Summary
            </div>
            <p style="font-size:13px; line-height:1.5; color:#cbd5e1; margin:0;">
              ${entry.summary || 'Summary unavailable.'}
            </p>
          </div>

          ${
            analysis.capability_summary
              ? `<div style="background:rgba(34,211,238,0.05); border:1px solid rgba(34,211,238,0.2); border-radius:8px; padding:12px;">
                  <div style="font-size:11px; font-family:var(--font-mono); text-transform:uppercase; color:var(--cyan); margin-bottom:4px; font-weight:700;">
                    Technical Capability & Innovation
                  </div>
                  <p style="font-size:13px; line-height:1.5; color:#e2e8f0; margin:0;">
                    ${analysis.capability_summary}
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
                  <p style="font-size:13px; line-height:1.5; color:#e2e8f0; margin:0;">
                    ${analysis.actionable_insight}
                  </p>
                </div>`
              : ''
          }

          <div style="display:flex; justify-content:space-between; align-items:center; margin-top:8px;">
            <a href="${entry.url}" target="_blank" rel="noopener noreferrer" class="load-more-btn" style="text-decoration:none; padding:8px 16px; font-size:12px; width:auto;">
              <i data-lucide="external-link" class="w-4 h-4"></i>
              <span>Open Canonical Source</span>
            </a>
            <button onclick="ReelsDeck.toggleVault('${entryId}')" class="filter-pill" style="padding:8px 16px;">
              Toggle Vault
            </button>
          </div>
        </div>
      `;
      if (window.lucide) lucide.createIcons();
    } catch (err) {
      dialogContentEl.innerHTML = `
        <div style="color:var(--rose); font-size:13px; font-family:var(--font-mono);">
          Failed to load deep technical dossier: ${err.message}
        </div>
      `;
    }
  }

  function closeDeepDive() {
    if (dialogEl && dialogEl.open) {
      dialogEl.close();
    }
  }

  function scrollToCard(index) {
    const cards = scroller.querySelectorAll('.reel-card');
    if (index >= 0 && index < cards.length) {
      cards[index].scrollIntoView({ behavior: 'smooth' });
    }
  }

  // Scroll Snap State Sync using scrollsnapchange with IntersectionObserver fallback
  let activeObserver = null;
  function setupObserver() {
    if (activeObserver) activeObserver.disconnect();

    const cards = scroller.querySelectorAll('.reel-card');

    if ('onscrollsnapchange' in HTMLElement.prototype) {
      // Native scrollsnapchange support
      scroller.addEventListener('scrollsnapchange', (e) => {
        const target = e.snapTargetBlock;
        if (target && target.dataset.index !== undefined) {
          state.currentIndex = parseInt(target.dataset.index, 10);
          updateProgressCounter();
          // Seamless continuous streaming: prefetch when within 3 cards of the bottom
          if (state.currentIndex >= state.items.length - 3 && state.hasMore && !state.isLoading) {
            loadBatch(false);
          }
        }
      }, { passive: true });
    } else {
      // Fallback via IntersectionObserver
      activeObserver = new IntersectionObserver(
        (entries) => {
          entries.forEach((entry) => {
            if (entry.isIntersecting && entry.intersectionRatio >= 0.6) {
              const idx = parseInt(entry.target.dataset.index, 10);
              if (!isNaN(idx)) {
                state.currentIndex = idx;
                updateProgressCounter();
                // Seamless continuous streaming: prefetch when within 3 cards of the bottom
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
      // If modal dialog is open, let Escape handle native dialog closing
      if (dialogEl && dialogEl.open) {
        if (e.key === 'Escape') closeDeepDive();
        return;
      }

      // Ignore inputs inside form fields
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
    shareCard,
    openDeepDive,
    closeDeepDive,
    loadBatch,
  };
})();

document.addEventListener('DOMContentLoaded', () => {
  ReelsDeck.init();
});
