export const WEEKDAYS_ZH = ['周日', '周一', '周二', '周三', '周四', '周五', '周六'];
const SHORT_WEEKDAY_TO_INDEX = {
  Sun: 0,
  Mon: 1,
  Tue: 2,
  Wed: 3,
  Thu: 4,
  Fri: 5,
  Sat: 6,
};

const JST_OFFSET_MINUTES = 9 * 60;
const DAY_MS = 24 * 60 * 60 * 1000;

export const PRESET_TIMEZONES = {
  'Asia/Tokyo': { shortLabel: 'JST', metaLabel: '日本时间（JST）' },
  'Asia/Shanghai': { shortLabel: '北京时间', metaLabel: '北京时间（UTC+8）' },
  UTC: { shortLabel: 'UTC', metaLabel: '协调世界时（UTC）' },
};

const formatterCache = new Map();

function pad2(n) {
  return String(n).padStart(2, '0');
}

function getDateTimeFormatter(timeZone) {
  let fmt = formatterCache.get(timeZone);
  if (!fmt) {
    fmt = new Intl.DateTimeFormat('en-US', {
      timeZone,
      year: 'numeric',
      month: '2-digit',
      day: '2-digit',
      hour: '2-digit',
      minute: '2-digit',
      hourCycle: 'h23',
      weekday: 'short',
    });
    formatterCache.set(timeZone, fmt);
  }
  return fmt;
}

function extractParts(utcMs, timeZone) {
  const parts = getDateTimeFormatter(timeZone).formatToParts(new Date(utcMs));
  const map = {};
  for (const part of parts) {
    if (part.type !== 'literal') map[part.type] = part.value;
  }
  const hourNum = Number(map.hour) % 24;
  return {
    year: Number(map.year),
    month: Number(map.month),
    day: Number(map.day),
    hour: pad2(hourNum),
    minute: map.minute,
    weekdayIndex: SHORT_WEEKDAY_TO_INDEX[map.weekday],
    isoDate: `${map.year}-${map.month}-${map.day}`,
  };
}

function isoDateToEpochDays(isoDate) {
  const [y, m, d] = isoDate.split('-').map(Number);
  return Math.floor(Date.UTC(y, m - 1, d) / DAY_MS);
}

/**
 * Convert an exact UTC timestamp (ms) into the target IANA timezone and compute
 * day-shift relative to the original Japanese broadcast date (YYYY-MM-DD).
 */
export function formatInstantInTimeZone(utcMs, timeZone, origDateIso) {
  const p = extractParts(utcMs, timeZone);
  const origYear = origDateIso ? Number(origDateIso.slice(0, 4)) : p.year;
  const includeYear = p.year !== origYear;
  const dayShift = origDateIso
    ? isoDateToEpochDays(p.isoDate) - isoDateToEpochDays(origDateIso)
    : 0;
  const prefix = includeYear ? `${p.year}/` : '';

  return {
    display: `${prefix}${pad2(p.month)}/${pad2(p.day)}（${WEEKDAYS_ZH[p.weekdayIndex]}）${p.hour}:${p.minute}`,
    weekday: String(p.weekdayIndex),
    dayShift,
    isoDate: p.isoDate,
  };
}

/**
 * Compute target IANA timezone offset in minutes from UTC at a given UTC timestamp.
 */
export function getTimeZoneOffsetMinutes(timeZone, utcMs) {
  const p = extractParts(utcMs, timeZone);
  const asUtcMs = Date.UTC(p.year, p.month - 1, p.day, Number(p.hour), Number(p.minute));
  const roundedUtcMs = Math.floor(utcMs / 60000) * 60000;
  return Math.round((asUtcMs - roundedUtcMs) / 60000);
}

/**
 * Convert a "date TBD, 30h time known" entry (minutes from JST 00:00) into target timezone,
 * using the season's reference date to determine DST offset.
 */
export function formatTimeOnlyInTimeZone(timeOnlyMinutesJst, timeZone, refDateIso = '2027-01-15') {
  const [y, m, d] = refDateIso.split('-').map(Number);
  const refUtcMs = Date.UTC(y, m - 1, d, 12, 0, 0);
  const targetOffsetMin = getTimeZoneOffsetMinutes(timeZone, refUtcMs);
  const shifted = timeOnlyMinutesJst + (targetOffsetMin - JST_OFFSET_MINUTES);
  const dayShift = Math.floor(shifted / 1440);
  const modMin = ((shifted % 1440) + 1440) % 1440;
  const hh = pad2(Math.floor(modMin / 60));
  const mm = pad2(modMin % 60);

  return {
    display: `日期待定 ${hh}:${mm}`,
    weekday: 'tbd',
    dayShift,
  };
}

export function formatOffsetLabel(offsetMinutes) {
  const sign = offsetMinutes >= 0 ? '+' : '-';
  const abs = Math.abs(offsetMinutes);
  const hh = Math.floor(abs / 60);
  const mm = abs % 60;
  return mm === 0 ? `UTC${sign}${hh}` : `UTC${sign}${hh}:${pad2(mm)}`;
}

export function getTimeZoneDisplayMeta(timeZone, refDateIso = '2027-01-15') {
  if (PRESET_TIMEZONES[timeZone]) {
    return PRESET_TIMEZONES[timeZone];
  }
  const [y, m, d] = refDateIso.split('-').map(Number);
  const offset = formatOffsetLabel(getTimeZoneOffsetMinutes(timeZone, Date.UTC(y, m - 1, d, 12, 0)));
  return {
    shortLabel: offset,
    metaLabel: `${timeZone}（${offset}）`,
  };
}

export function isValidTimeZone(timeZone) {
  if (!timeZone || typeof timeZone !== 'string') return false;
  try {
    getDateTimeFormatter(timeZone);
    return true;
  } catch {
    return false;
  }
}

export function normalizeQuery(text) {
  return (text || '').normalize('NFKC').trim().toLowerCase();
}

export function matchesSearch(titleJa, titleZh, titleEng, rawQuery) {
  const nq = normalizeQuery(rawQuery);
  if (!nq) return true;
  const tokens = nq.split(/\s+/).filter(Boolean);
  const haystack = [titleZh, titleJa, titleEng]
    .filter(Boolean)
    .map((s) => normalizeQuery(s))
    .join('\n');
  return tokens.every((tok) => haystack.includes(tok));
}

export function expandSearchIndex(raw) {
  if (!raw || typeof raw !== 'object') return [];
  const rawItems = Array.isArray(raw.i)
    ? raw.i.map((row) => {
        const [idHex, titleJa, titleZh, titleEng, catLabel, pageIdx, dateLabel] = row;
        const page = (raw.p && raw.p[pageIdx]) || ['', '/'];
        const anchor = `item-${idHex}`;
        return {
          id: anchor,
          title_ja: titleJa || '',
          title_zh: titleZh || null,
          title_eng: titleEng || null,
          category_label: catLabel || '',
          page_label: page[0] || '',
          date_label: dateLabel || '',
          url: `${page[1] || '/'}#${anchor}`,
        };
      })
    : Array.isArray(raw.items)
      ? raw.items
      : [];

  return rawItems.map((item) => {
    const fields = [item.title_zh, item.title_ja, item.title_eng]
      .filter(Boolean)
      .map((s) => normalizeQuery(s));
    return {
      ...item,
      _fields: fields,
      _haystack: fields.join('\n'),
    };
  });
}

export function searchIndexItems(items, rawQuery, limit = 15) {
  const nq = normalizeQuery(rawQuery);
  if (!nq) return { matches: [], total: 0 };

  const tokens = nq.split(/\s+/).filter(Boolean);
  const scored = [];

  for (const item of items) {
    const fields =
      item._fields ??
      [item.title_zh, item.title_ja, item.title_eng]
        .filter(Boolean)
        .map((s) => normalizeQuery(s));
    const joined = item._haystack ?? fields.join('\n');
    if (!tokens.every((tok) => joined.includes(tok))) continue;

    let rank = 2;
    if (fields.some((f) => f === nq)) {
      rank = 0;
    } else if (fields.some((f) => f.startsWith(nq))) {
      rank = 1;
    }
    scored.push({ item, rank });
  }

  scored.sort((a, b) => a.rank - b.rank);
  return {
    matches: scored.slice(0, limit).map((s) => s.item),
    total: scored.length,
  };
}

export function matchesWeekday(rowWeekday, filterKey) {
  if (filterKey === 'all') return true;
  return rowWeekday === filterKey;
}

export function matchesCategory(rowCategory, filterKey) {
  if (filterKey === 'all') return true;
  return (rowCategory || 'OTHER') === filterKey;
}

const VALID_SEASON_RE = /^\d{4}-(?:01|04|07|10)$/;
const VALID_YEAR_RE = /^\d{4}$/;

/**
 * Resolve remembered nav destination when returning from Movies or TBA pages.
 * Returns a basepath-relative path (e.g. "/2026-04/") or null to keep the static fallback href.
 */
export function resolveNavPath(pageMode, navTarget, { savedSeason = '', savedMovieYear = '' } = {}) {
  if (navTarget === 'schedule' && (pageMode === 'movies' || pageMode === 'tba')) {
    return VALID_SEASON_RE.test(savedSeason) ? `/${savedSeason}/` : null;
  }
  if (navTarget === 'movies' && pageMode === 'tba') {
    return VALID_YEAR_RE.test(savedMovieYear) ? `/movies/${savedMovieYear}/` : null;
  }
  return null;
}
