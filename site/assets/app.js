import {
  PRESET_TIMEZONES,
  expandSearchIndex,
  formatInstantInTimeZone,
  formatOffsetLabel,
  formatTimeOnlyInTimeZone,
  getTimeZoneDisplayMeta,
  getTimeZoneOffsetMinutes,
  isValidTimeZone,
  matchesCategory,
  matchesWeekday,
  normalizeQuery,
  resolveNavPath,
  searchIndexItems,
} from './schedule.js';

const TZ_STORAGE_KEY = 'bgm-list-tz';
const LAST_SEASON_STORAGE_KEY = 'bgm-list-last-season';
const LAST_MOVIE_YEAR_STORAGE_KEY = 'bgm-list-last-movie-year';
const PAGE_MODE = document.body.dataset.page || 'schedule';
const SEASON_ID = document.body.dataset.season || '';
const MOVIE_YEAR = document.body.dataset.movieYear || '';
const REF_DATE_ISO = document.body.dataset.refDate || '2027-01-15';
const BASE_PATH = (document.body.dataset.basepath || '').replace(/\/+$/, '');

function withBasePath(path) {
  if (!path) return BASE_PATH || '/';
  return `${BASE_PATH}${path.startsWith('/') ? path : `/${path}`}`;
}

const els = {
  seasonSelect: document.getElementById('season-select'),
  tzSelect: document.getElementById('tz-select'),
  metaTzLabel: document.getElementById('meta-tz-label'),
  actualTzShort: document.getElementById('actual-tz-short'),
  globalSearch: document.getElementById('global-search'),
  searchInput: document.getElementById('global-search-input'),
  searchClear: document.getElementById('global-search-clear'),
  searchPanel: document.getElementById('global-search-panel'),
  searchResults: document.getElementById('global-search-results'),
  searchFooter: document.getElementById('global-search-footer'),
  weekdayFilters: document.getElementById('weekday-filters'),
  categoryFilters: document.getElementById('category-filters'),
  status: document.getElementById('status-message'),
  table: document.getElementById('schedule-table'),
  tbody: document.getElementById('schedule-body'),
};

const rows = els.tbody ? Array.from(els.tbody.querySelectorAll('tr')) : [];

const state = {
  weekday: 'all',
  category: 'all',
  timeZone: 'Asia/Tokyo',
  searchIndex: null,
  searchLoading: null,
  searchError: null,
  activeResultIdx: -1,
  currentMatches: [],
};

function updateDayShiftBadge(badgeEl, dayShift) {
  if (!badgeEl) return;
  if (!dayShift) {
    badgeEl.hidden = true;
    badgeEl.textContent = '';
    badgeEl.classList.remove('is-prev');
    return;
  }
  badgeEl.hidden = false;
  badgeEl.textContent = dayShift > 0 ? `+${dayShift}日` : `${dayShift}日`;
  badgeEl.classList.toggle('is-prev', dayShift < 0);
}

function updateWeekdayFilterCounts() {
  if (!els.weekdayFilters) return;
  const counts = new Map();
  for (const row of rows) {
    const key = row.dataset.weekday || 'tbd';
    counts.set(key, (counts.get(key) ?? 0) + 1);
  }
  for (const btn of els.weekdayFilters.querySelectorAll('.filter-btn')) {
    const key = btn.dataset.key;
    if (key === 'all') continue;
    const countSpan = btn.querySelector('.filter-count');
    if (countSpan) {
      countSpan.textContent = String(counts.get(key) ?? 0);
    }
  }
}

function resetScheduleFilters() {
  state.weekday = 'all';
  state.category = 'all';
  for (const container of [els.weekdayFilters, els.categoryFilters]) {
    if (!container) continue;
    for (const btn of container.querySelectorAll('.filter-btn')) {
      btn.setAttribute('aria-pressed', String(btn.dataset.key === 'all'));
    }
  }
  applyRowVisibility();
}

function applyRowVisibility() {
  if (PAGE_MODE !== 'schedule' && PAGE_MODE !== 'tba' && PAGE_MODE !== 'movies') return;
  let visible = 0;

  for (const row of rows) {
    const catMatch = matchesCategory(row.dataset.category || 'OTHER', state.category);
    const show =
      PAGE_MODE === 'schedule'
        ? catMatch && matchesWeekday(row.dataset.weekday || 'tbd', state.weekday)
        : catMatch;
    row.hidden = !show;
    if (show) visible += 1;
  }

  if (els.table && els.status) {
    const empty = visible === 0;
    els.table.hidden = empty;
    els.status.hidden = !empty;
  }
}

function applyTimeZone(timeZone) {
  if (!isValidTimeZone(timeZone)) return;
  state.timeZone = timeZone;

  const meta = getTimeZoneDisplayMeta(timeZone, REF_DATE_ISO);
  if (els.metaTzLabel) els.metaTzLabel.textContent = meta.metaLabel;
  if (els.actualTzShort) els.actualTzShort.textContent = meta.shortLabel;

  for (const row of rows) {
    const utcMsRaw = row.dataset.utcMs;
    const timeOnlyRaw = row.dataset.timeOnlyMin;
    const origDate = row.dataset.origDate || '';
    const actualTextEl = row.querySelector('.actual-text');
    const badgeEl = row.querySelector('.cross-badge');

    if (utcMsRaw) {
      const converted = formatInstantInTimeZone(Number(utcMsRaw), timeZone, origDate);
      if (actualTextEl) actualTextEl.textContent = converted.display;
      updateDayShiftBadge(badgeEl, converted.dayShift);
      row.dataset.weekday = converted.weekday;
    } else if (timeOnlyRaw) {
      const converted = formatTimeOnlyInTimeZone(Number(timeOnlyRaw), timeZone, REF_DATE_ISO);
      if (actualTextEl) actualTextEl.textContent = converted.display;
      updateDayShiftBadge(badgeEl, converted.dayShift);
      row.dataset.weekday = 'tbd';
    }
  }

  updateWeekdayFilterCounts();
  applyRowVisibility();
}

function initTimeZonePicker() {
  if (!els.tzSelect) return;

  try {
    const localTz = Intl.DateTimeFormat().resolvedOptions().timeZone;
    if (localTz && isValidTimeZone(localTz) && !PRESET_TIMEZONES[localTz]) {
      const [y, m, d] = REF_DATE_ISO.split('-').map(Number);
      const offsetLabel = formatOffsetLabel(
        getTimeZoneOffsetMinutes(localTz, Date.UTC(y, m - 1, d, 12, 0))
      );
      const opt = document.createElement('option');
      opt.value = localTz;
      opt.textContent = `本地 ${localTz} (${offsetLabel})`;
      els.tzSelect.append(opt);
    }
  } catch {
    // Ignore environments without Intl local timezone resolution
  }

  let savedTz = null;
  try {
    savedTz = window.localStorage.getItem(TZ_STORAGE_KEY);
  } catch {
    savedTz = null;
  }

  if (savedTz && isValidTimeZone(savedTz)) {
    const hasOption = Array.from(els.tzSelect.options).some((o) => o.value === savedTz);
    if (!hasOption) {
      const opt = document.createElement('option');
      opt.value = savedTz;
      opt.textContent = savedTz;
      els.tzSelect.append(opt);
    }
    els.tzSelect.value = savedTz;
    if (savedTz !== 'Asia/Tokyo') {
      applyTimeZone(savedTz);
    }
  }

  els.tzSelect.addEventListener('change', () => {
    const nextTz = els.tzSelect.value;
    try {
      window.localStorage.setItem(TZ_STORAGE_KEY, nextTz);
    } catch {
      // Ignore storage quota / private mode failures
    }
    applyTimeZone(nextTz);
  });
}

function focusRowByAnchor(anchorId, updateHash = false) {
  if (!anchorId) return false;
  const targetRow = document.getElementById(anchorId);
  if (!targetRow || !targetRow.matches('tr')) return false;

  if (targetRow.hidden) {
    resetScheduleFilters();
  }

  if (updateHash) {
    window.history.replaceState({}, '', `#${anchorId}`);
  }

  targetRow.scrollIntoView({ behavior: 'smooth', block: 'center' });
  targetRow.classList.remove('is-highlighted');
  // Trigger reflow to restart animation if highlighted repeatedly
  void targetRow.offsetWidth;
  targetRow.classList.add('is-highlighted');
  return true;
}

function highlightFromHash() {
  const hash = window.location.hash.replace(/^#/, '');
  if (hash) {
    focusRowByAnchor(hash, false);
  }
}

/* Global cross-page search */
async function ensureSearchIndex() {
  if (state.searchIndex) return state.searchIndex;
  if (!state.searchLoading) {
    state.searchLoading = fetch(withBasePath('/search-index.json'), { cache: 'no-cache' })
      .then((res) => {
        if (!res.ok) throw new Error(`HTTP ${res.status}`);
        return res.json();
      })
      .then((data) => {
        state.searchIndex = expandSearchIndex(data);
        state.searchError = null;
        return state.searchIndex;
      })
      .catch((err) => {
        state.searchError = err.message;
        state.searchLoading = null;
        return null;
      });
  }
  return state.searchLoading;
}

function closeSearchPanel() {
  if (!els.searchPanel || !els.searchInput) return;
  els.searchPanel.hidden = true;
  els.searchInput.setAttribute('aria-expanded', 'false');
  state.activeResultIdx = -1;
}

function openSearchPanel() {
  if (!els.searchPanel || !els.searchInput) return;
  els.searchPanel.hidden = false;
  els.searchInput.setAttribute('aria-expanded', 'true');
}

function navigateToSearchItem(item) {
  closeSearchPanel();
  if (document.getElementById(item.id)) {
    focusRowByAnchor(item.id, true);
    return;
  }
  window.location.href = withBasePath(item.url);
}

function setActiveResult(nextIdx) {
  if (!els.searchResults) return;
  const items = els.searchResults.querySelectorAll('.search-result-link');
  if (items.length === 0) {
    state.activeResultIdx = -1;
    return;
  }
  state.activeResultIdx = ((nextIdx % items.length) + items.length) % items.length;
  items.forEach((el, idx) => {
    const active = idx === state.activeResultIdx;
    el.classList.toggle('is-active', active);
    el.setAttribute('aria-selected', String(active));
    if (active) el.scrollIntoView({ block: 'nearest' });
  });
}

function renderSearchDropdown() {
  if (!els.searchInput || !els.searchResults || !els.searchFooter) return;
  const raw = els.searchInput.value;
  if (els.searchClear) els.searchClear.hidden = raw.length === 0;

  if (!normalizeQuery(raw)) {
    closeSearchPanel();
    return;
  }

  openSearchPanel();

  if (state.searchError) {
    els.searchResults.replaceChildren();
    els.searchFooter.textContent = `索引加载失败：${state.searchError}`;
    return;
  }

  if (!state.searchIndex) {
    els.searchResults.replaceChildren();
    els.searchFooter.textContent = '正在加载全站索引…';
    return;
  }

  const { matches, total } = searchIndexItems(state.searchIndex, raw, 15);
  state.currentMatches = matches;
  state.activeResultIdx = -1;

  if (total === 0) {
    els.searchResults.replaceChildren();
    els.searchFooter.textContent = '没有匹配的作品。';
    return;
  }

  const frag = document.createDocumentFragment();
  for (const item of matches) {
    const li = document.createElement('li');
    li.role = 'option';

    const a = document.createElement('a');
    a.className = 'search-result-link';
    a.href = withBasePath(item.url);
    a.addEventListener('click', (event) => {
      if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
      if (document.getElementById(item.id)) {
        event.preventDefault();
        navigateToSearchItem(item);
      } else {
        closeSearchPanel();
      }
    });

    const left = document.createElement('div');
    left.className = 'sr-main';

    const primary = document.createElement('div');
    primary.className = 'sr-title';
    primary.textContent = item.title_zh || item.title_ja;
    left.append(primary);

    const subs = [];
    if (item.title_zh) subs.push(item.title_ja);
    if (item.title_eng) subs.push(item.title_eng);
    if (subs.length > 0) {
      const sub = document.createElement('div');
      sub.className = 'sr-sub';
      sub.textContent = subs.join(' / ');
      left.append(sub);
    }

    const right = document.createElement('div');
    right.className = 'sr-meta';

    const pageTag = document.createElement('span');
    pageTag.className = 'sr-page';
    pageTag.textContent =
      item.category_label === '剧场版'
        ? item.page_label
        : `${item.page_label} · ${item.category_label}`;
    right.append(pageTag);

    const dateSpan = document.createElement('span');
    dateSpan.className = 'sr-date';
    dateSpan.textContent = item.date_label;
    right.append(dateSpan);

    a.append(left, right);
    li.append(a);
    frag.append(li);
  }

  els.searchResults.replaceChildren(frag);
  els.searchFooter.textContent =
    total > matches.length ? `显示前 ${matches.length} / 共 ${total} 条匹配` : `共 ${total} 条匹配`;
}

function initGlobalSearch() {
  if (!els.searchInput) return;

  const triggerLoadAndRender = async () => {
    renderSearchDropdown();
    if (!state.searchIndex) {
      await ensureSearchIndex();
      renderSearchDropdown();
    }
  };

  els.searchInput.addEventListener('focus', () => {
    ensureSearchIndex();
    if (normalizeQuery(els.searchInput.value)) {
      renderSearchDropdown();
    }
  });

  els.searchInput.addEventListener('input', triggerLoadAndRender);

  els.searchInput.addEventListener('keydown', (event) => {
    if (event.key === 'Escape') {
      closeSearchPanel();
      els.searchInput.blur();
      return;
    }
    if (els.searchPanel?.hidden || state.currentMatches.length === 0) return;

    if (event.key === 'ArrowDown') {
      event.preventDefault();
      setActiveResult(state.activeResultIdx + 1);
    } else if (event.key === 'ArrowUp') {
      event.preventDefault();
      setActiveResult(state.activeResultIdx <= 0 ? state.currentMatches.length - 1 : state.activeResultIdx - 1);
    } else if (event.key === 'Enter') {
      event.preventDefault();
      const chosen =
        state.currentMatches[state.activeResultIdx >= 0 ? state.activeResultIdx : 0];
      if (chosen) navigateToSearchItem(chosen);
    }
  });

  if (els.searchClear) {
    els.searchClear.addEventListener('click', () => {
      els.searchInput.value = '';
      els.searchClear.hidden = true;
      closeSearchPanel();
      els.searchInput.focus();
    });
  }

  document.addEventListener('click', (event) => {
    if (els.globalSearch && !els.globalSearch.contains(event.target)) {
      closeSearchPanel();
    }
  });

  document.addEventListener('keydown', (event) => {
    if (
      event.key === '/' &&
      !event.ctrlKey &&
      !event.metaKey &&
      !event.altKey &&
      !['INPUT', 'TEXTAREA', 'SELECT'].includes(document.activeElement?.tagName)
    ) {
      event.preventDefault();
      els.searchInput.focus();
    }
  });
}

function bindFilterStrip(container, onSelect) {
  if (!container) return;
  container.addEventListener('click', (event) => {
    const btn = event.target.closest('.filter-btn');
    if (!btn || !container.contains(btn)) return;
    const key = btn.dataset.key;
    onSelect(key);
    for (const child of container.querySelectorAll('.filter-btn')) {
      child.setAttribute('aria-pressed', String(child.dataset.key === key));
    }
    applyRowVisibility();
  });
}

function initNavMemory() {
  let savedSeason = '';
  let savedMovieYear = '';
  try {
    if (PAGE_MODE === 'schedule' && SEASON_ID) {
      window.sessionStorage.setItem(LAST_SEASON_STORAGE_KEY, SEASON_ID);
    } else if (PAGE_MODE === 'movies' && MOVIE_YEAR) {
      window.sessionStorage.setItem(LAST_MOVIE_YEAR_STORAGE_KEY, MOVIE_YEAR);
    }
    savedSeason = window.sessionStorage.getItem(LAST_SEASON_STORAGE_KEY) || '';
    savedMovieYear = window.sessionStorage.getItem(LAST_MOVIE_YEAR_STORAGE_KEY) || '';
  } catch {
    return;
  }

  for (const link of document.querySelectorAll('.page-nav a[data-nav]')) {
    const target = link.dataset.nav || '';
    const resolved = resolveNavPath(PAGE_MODE, target, { savedSeason, savedMovieYear });
    if (resolved) {
      link.href = withBasePath(resolved);
    }
  }
}

function init() {
  initNavMemory();

  if (els.seasonSelect) {
    els.seasonSelect.addEventListener('change', () => {
      if (els.seasonSelect.value) {
        window.location.href = els.seasonSelect.value;
      }
    });
  }

  bindFilterStrip(els.weekdayFilters, (key) => {
    state.weekday = key;
  });

  bindFilterStrip(els.categoryFilters, (key) => {
    state.category = key;
  });

  if (PAGE_MODE === 'schedule') {
    initTimeZonePicker();
  }

  initGlobalSearch();
  highlightFromHash();
  window.addEventListener('hashchange', highlightFromHash);
}

init();
