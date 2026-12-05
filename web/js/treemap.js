/**
 * Zero-dependency Bruls-Huizing-van Wijk Squarified Treemap Layout Engine.
 * Supports 2-level sector grouping (sector header + inner tile squarification),
 * flat mode, and ResizeObserver-driven responsive relayout.
 */

const SquarifiedTreemap = (() => {
  'use strict';

  /**
   * Compute worst aspect ratio of a candidate row along a given side length.
   */
  function worstRatio(rowAreas, sideLength) {
    if (!rowAreas.length || sideLength <= 0) return Infinity;
    let sum = 0;
    let maxA = -Infinity;
    let minA = Infinity;
    for (let i = 0; i < rowAreas.length; i += 1) {
      const a = rowAreas[i];
      sum += a;
      if (a > maxA) maxA = a;
      if (a < minA) minA = a;
    }
    if (minA <= 0 || sum <= 0) return Infinity;
    const s2 = sideLength * sideLength;
    const sum2 = sum * sum;
    return Math.max((s2 * maxA) / sum2, sum2 / (s2 * minA));
  }

  /**
   * Lay out a finalized row along the shorter edge of `rect` and return remaining rect.
   */
  function commitRow(row, rowAreas, rect, out) {
    const totalArea = rowAreas.reduce((acc, a) => acc + a, 0);
    if (totalArea <= 0 || rect.w <= 0 || rect.h <= 0) return rect;

    const horizontal = rect.w <= rect.h;
    if (horizontal) {
      const rowHeight = totalArea / rect.w;
      let cursorX = rect.x;
      for (let i = 0; i < row.length; i += 1) {
        const tileW = rowAreas[i] / rowHeight;
        out.push({
          data: row[i],
          x: cursorX,
          y: rect.y,
          w: tileW,
          h: rowHeight,
        });
        cursorX += tileW;
      }
      return {
        x: rect.x,
        y: rect.y + rowHeight,
        w: rect.w,
        h: Math.max(0, rect.h - rowHeight),
      };
    }

    const colWidth = totalArea / rect.h;
    let cursorY = rect.y;
    for (let i = 0; i < row.length; i += 1) {
      const tileH = rowAreas[i] / colWidth;
      out.push({
        data: row[i],
        x: rect.x,
        y: cursorY,
        w: colWidth,
        h: tileH,
      });
      cursorY += tileH;
    }
    return {
      x: rect.x + colWidth,
      y: rect.y,
      w: Math.max(0, rect.w - colWidth),
      h: rect.h,
    };
  }

  /**
   * Core Bruls-Huizing-van Wijk squarification over weighted items inside `rect`.
   */
  function squarify(items, getWeight, rect) {
    if (!items.length || rect.w <= 1 || rect.h <= 1) return [];

    const sorted = items
      .slice()
      .sort((a, b) => getWeight(b) - getWeight(a));

    const totalWeight = sorted.reduce((acc, item) => acc + Math.max(0.001, getWeight(item)), 0);
    const totalRectArea = rect.w * rect.h;
    const areas = sorted.map((item) => (Math.max(0.001, getWeight(item)) / totalWeight) * totalRectArea);

    const out = [];
    let currentRect = { x: rect.x, y: rect.y, w: rect.w, h: rect.h };
    let row = [];
    let rowAreas = [];

    for (let i = 0; i < sorted.length; i += 1) {
      const item = sorted[i];
      const area = areas[i];
      const shortSide = Math.min(currentRect.w, currentRect.h);

      if (row.length === 0) {
        row.push(item);
        rowAreas.push(area);
        continue;
      }

      const currentWorst = worstRatio(rowAreas, shortSide);
      const nextWorst = worstRatio(rowAreas.concat(area), shortSide);

      if (nextWorst <= currentWorst) {
        row.push(item);
        rowAreas.push(area);
      } else {
        currentRect = commitRow(row, rowAreas, currentRect, out);
        row = [item];
        rowAreas = [area];
      }
    }

    if (row.length > 0) {
      commitRow(row, rowAreas, currentRect, out);
    }

    return out;
  }

  /**
   * Compute 2-level sector layout or flat treemap layout.
   * Returns { sectors: [...], tiles: [...] }.
   */
  function layout(items, width, height, options = {}) {
    const {
      groupBy = 'sector',
      sectorHeaderHeight = 22,
      sectorGap = 6,
      tileGap = 2,
    } = options;

    if (!items || !items.length || width <= 4 || height <= 4) {
      return { sectors: [], tiles: [] };
    }

    const rootRect = { x: 0, y: 0, w: width, h: height };

    if (groupBy === 'flat') {
      const rawTiles = squarify(items, (d) => Number(d.area_weight || 1), rootRect);
      const tiles = rawTiles.map((t) => ({
        item: t.data,
        x: t.x + tileGap / 2,
        y: t.y + tileGap / 2,
        w: Math.max(0, t.w - tileGap),
        h: Math.max(0, t.h - tileGap),
      }));
      return { sectors: [], tiles };
    }

    // Group items into sectors
    const sectorMap = new Map();
    items.forEach((item) => {
      const key = item.sector || 'MODELS & RESEARCH';
      if (!sectorMap.has(key)) {
        sectorMap.set(key, { name: key, items: [], totalWeight: 0 });
      }
      const bucket = sectorMap.get(key);
      bucket.items.push(item);
      bucket.totalWeight += Math.max(0.001, Number(item.area_weight || 1));
    });

    const sectorBuckets = Array.from(sectorMap.values()).sort((a, b) => {
      if (b.totalWeight !== a.totalWeight) return b.totalWeight - a.totalWeight;
      return a.name.localeCompare(b.name);
    });

    const rawSectors = squarify(sectorBuckets, (s) => s.totalWeight, rootRect);
    const sectors = [];
    const tiles = [];

    rawSectors.forEach((sr) => {
      const sx = sr.x + sectorGap / 2;
      const sy = sr.y + sectorGap / 2;
      const sw = Math.max(0, sr.w - sectorGap);
      const sh = Math.max(0, sr.h - sectorGap);

      const headerH = sh > 54 ? Math.min(sectorHeaderHeight, sh * 0.25) : 0;

      sectors.push({
        name: sr.data.name,
        count: sr.data.items.length,
        x: sx,
        y: sy,
        w: sw,
        h: sh,
        headerH,
      });

      const innerRect = {
        x: sx + 2,
        y: sy + headerH + 2,
        w: Math.max(0, sw - 4),
        h: Math.max(0, sh - headerH - 4),
      };

      const innerTiles = squarify(
        sr.data.items,
        (d) => Number(d.area_weight || 1),
        innerRect
      );

      innerTiles.forEach((t) => {
        tiles.push({
          item: t.data,
          x: t.x + tileGap / 2,
          y: t.y + tileGap / 2,
          w: Math.max(0, t.w - tileGap),
          h: Math.max(0, t.h - tileGap),
        });
      });
    });

    return { sectors, tiles };
  }

  /**
   * Attach a rAF-debounced ResizeObserver to a container element.
   */
  function observe(container, onResize) {
    if (!container || typeof ResizeObserver === 'undefined') {
      return () => {};
    }
    let rafId = null;
    const ro = new ResizeObserver(() => {
      if (rafId !== null) cancelAnimationFrame(rafId);
      rafId = requestAnimationFrame(() => {
        rafId = null;
        const rect = container.getBoundingClientRect();
        if (rect.width > 0 && rect.height > 0) {
          onResize(rect.width, rect.height);
        }
      });
    });
    ro.observe(container);
    return () => {
      if (rafId !== null) cancelAnimationFrame(rafId);
      ro.disconnect();
    };
  }

  return {
    layout,
    squarify,
    observe,
  };
})();
