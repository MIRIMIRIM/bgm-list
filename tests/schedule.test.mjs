import test from 'node:test';
import assert from 'node:assert/strict';
import {
  expandSearchIndex,
  formatInstantInTimeZone,
  formatTimeOnlyInTimeZone,
  getTimeZoneDisplayMeta,
  matchesCategory,
  matchesSearch,
  matchesWeekday,
  normalizeQuery,
  resolveNavPath,
  searchIndexItems,
} from '../site/assets/schedule.js';

test('late-night 25:00 JST converts accurately across Tokyo, Shanghai, UTC, and Los Angeles', () => {
  // 2027-01-01 25:00 JST == 2027-01-02 01:00 JST == 2027-01-01T16:00:00Z
  const utcMs = Date.parse('2027-01-01T16:00:00Z');
  const origDate = '2027-01-01';

  assert.deepEqual(formatInstantInTimeZone(utcMs, 'Asia/Tokyo', origDate), {
    display: '2027/01/02 01:00（周六）',
    weekday: '6',
    dayShift: 1,
    isoDate: '2027-01-02',
  });

  assert.deepEqual(formatInstantInTimeZone(utcMs, 'Asia/Shanghai', origDate), {
    display: '2027/01/02 00:00（周六）',
    weekday: '6',
    dayShift: 1,
    isoDate: '2027-01-02',
  });

  assert.deepEqual(formatInstantInTimeZone(utcMs, 'UTC', origDate), {
    display: '2027/01/01 16:00（周五）',
    weekday: '5',
    dayShift: 0,
    isoDate: '2027-01-01',
  });

  assert.deepEqual(formatInstantInTimeZone(utcMs, 'America/Los_Angeles', origDate), {
    display: '2027/01/01 08:00（周五）',
    weekday: '5',
    dayShift: 0,
    isoDate: '2027-01-01',
  });
});

test('24:00 JST crosses day in Tokyo (+1) but stays same day in Beijing (0)', () => {
  // 2027-01-07 24:00 JST == 2027-01-08 00:00 JST == 2027-01-07T15:00:00Z
  const utcMs = Date.parse('2027-01-07T15:00:00Z');
  const origDate = '2027-01-07';

  const tokyo = formatInstantInTimeZone(utcMs, 'Asia/Tokyo', origDate);
  assert.equal(tokyo.display, '2027/01/08 00:00（周五）');
  assert.equal(tokyo.dayShift, 1);
  assert.equal(tokyo.weekday, '5');

  const shanghai = formatInstantInTimeZone(utcMs, 'Asia/Shanghai', origDate);
  assert.equal(shanghai.display, '2027/01/07 23:00（周四）');
  assert.equal(shanghai.dayShift, 0);
  assert.equal(shanghai.weekday, '4');
});

test('cross-year forward and backward shifts show YYYY/MM/DD HH:MM（周X） and signed dayShift', () => {
  // Forward cross-year: 2026-12-31 25:30 JST == 2026-12-31T16:30:00Z
  const forwardMs = Date.parse('2026-12-31T16:30:00Z');
  const fwdCst = formatInstantInTimeZone(forwardMs, 'Asia/Shanghai', '2026-12-31');
  assert.equal(fwdCst.display, '2027/01/01 00:30（周五）');
  assert.equal(fwdCst.dayShift, 1);

  const fwdUtc = formatInstantInTimeZone(forwardMs, 'UTC', '2026-12-31');
  assert.equal(fwdUtc.display, '2026/12/31 16:30（周四）');
  assert.equal(fwdUtc.dayShift, 0);

  // Backward cross-year: 2027-01-01 01:00 JST == 2026-12-31T16:00:00Z
  const backwardMs = Date.parse('2026-12-31T16:00:00Z');
  const backLa = formatInstantInTimeZone(backwardMs, 'America/Los_Angeles', '2027-01-01');
  assert.equal(backLa.display, '2026/12/31 08:00（周四）');
  assert.equal(backLa.dayShift, -1);
  assert.equal(backLa.weekday, '4');
});

test('DST is respected automatically for summer vs winter IANA zones', () => {
  // 2026-07-10 25:00 JST == 2026-07-10T16:00:00Z (LA is PDT = UTC-7 -> 09:00)
  const summerMs = Date.parse('2026-07-10T16:00:00Z');
  const laSummer = formatInstantInTimeZone(summerMs, 'America/Los_Angeles', '2026-07-10');
  assert.equal(laSummer.display, '2026/07/10 09:00（周五）');
});

test('time-only entries shift cleanly across timezones without a date', () => {
  // 25:30 JST == 1530 min
  assert.deepEqual(formatTimeOnlyInTimeZone(25 * 60 + 30, 'Asia/Tokyo', '2027-01-15'), {
    display: '日期待定 01:30',
    weekday: 'tbd',
    dayShift: 1,
  });

  assert.deepEqual(formatTimeOnlyInTimeZone(25 * 60 + 30, 'Asia/Shanghai', '2027-01-15'), {
    display: '日期待定 00:30',
    weekday: 'tbd',
    dayShift: 1,
  });

  // 24:30 JST == 1470 min -> 23:30 in Beijing (no day cross)
  assert.deepEqual(formatTimeOnlyInTimeZone(24 * 60 + 30, 'Asia/Shanghai', '2027-01-15'), {
    display: '日期待定 23:30',
    weekday: 'tbd',
    dayShift: 0,
  });
});

test('timezone display labels and search/filter helpers work', () => {
  assert.equal(getTimeZoneDisplayMeta('Asia/Tokyo').shortLabel, 'JST');
  assert.equal(getTimeZoneDisplayMeta('Asia/Shanghai').shortLabel, '北京时间');
  assert.equal(getTimeZoneDisplayMeta('America/Los_Angeles', '2027-01-15').shortLabel, 'UTC-8');

  assert.equal(matchesSearch('SAKAMOTO DAYS 第2期', '坂本日常 2期', 'sakamoto'), true);
  assert.equal(matchesSearch('SAKAMOTO DAYS 第2期', '坂本日常 2期', 'ＳＡＫＡＭＯＴＯ'), true);
  assert.equal(matchesSearch('SAKAMOTO DAYS 第2期', '坂本日常 2期', '坂本'), true);
  assert.equal(matchesSearch('SAKAMOTO DAYS 第2期', '坂本日常 2期', '无'), false);
  assert.equal(matchesWeekday('5', '5'), true);
  assert.equal(matchesWeekday('tbd', '5'), false);
  assert.equal(matchesCategory('WEB', 'WEB'), true);
  assert.equal(matchesCategory('WEB', 'TVA'), false);
});

test('global search ranks exact/prefix matches first across zh and ja', () => {
  const items = [
    { id: '1', title_ja: 'あいう 薬屋', title_zh: '某部关于药屋的番' },
    { id: '2', title_ja: '薬屋のひとりごと 劇場版', title_zh: '药屋少女的呢喃 剧场版' },
    { id: '3', title_ja: 'サイバーパンク: エッジランナーズ シーズン2', title_zh: '赛博朋克：边缘行者 2期' },
  ];

  const byZh = searchIndexItems(items, '药屋', 10);
  assert.equal(byZh.total, 2);
  assert.equal(byZh.matches[0].id, '2'); // prefix hit ranks before middle substring hit

  const byJa = searchIndexItems(items, 'エッジランナーズ', 10);
  assert.equal(byJa.total, 1);
  assert.equal(byJa.matches[0].id, '3');

  const empty = searchIndexItems(items, '   ', 10);
  assert.equal(empty.total, 0);
  assert.deepEqual(empty.matches, []);
});

test('expandSearchIndex unpacks compact format and builds searchable URLs', () => {
  const expanded = expandSearchIndex({
    p: [
      ['2027 冬季', '/2027-01/'],
      ['未定档', '/tba/'],
    ],
    i: [
      ['abc123', '薬屋のひとりごと', '药屋少女的呢喃', 'TV', 0, '01/10（周日）23:00'],
      ['def456', 'テスト未定', '', '剧场版', 1, '待定'],
    ],
  });
  assert.equal(expanded.length, 2);
  assert.equal(expanded[0].url, '/2027-01/#item-abc123');
  assert.equal(expanded[0].page_label, '2027 冬季');
  assert.equal(expanded[1].url, '/tba/#item-def456');
  const hit = searchIndexItems(expanded, 'ひとりごと', 10);
  assert.equal(hit.total, 1);
  assert.equal(hit.matches[0].id, 'item-abc123');
});

test('resolveNavPath restores last visited season when returning from movies or tba', () => {
  assert.equal(
    resolveNavPath('movies', 'schedule', { savedSeason: '2026-04', savedMovieYear: '2026' }),
    '/2026-04/'
  );
  assert.equal(
    resolveNavPath('tba', 'schedule', { savedSeason: '2027-01', savedMovieYear: '2027' }),
    '/2027-01/'
  );
  assert.equal(
    resolveNavPath('tba', 'movies', { savedSeason: '2027-01', savedMovieYear: '2025' }),
    '/movies/2025/'
  );
  // Leaving schedule for movies keeps static same-year link
  assert.equal(
    resolveNavPath('schedule', 'movies', { savedSeason: '2026-04', savedMovieYear: '2025' }),
    null
  );
  // Rejects empty or malformed stored values
  assert.equal(resolveNavPath('movies', 'schedule', { savedSeason: '' }), null);
  assert.equal(resolveNavPath('movies', 'schedule', { savedSeason: '../evil' }), null);
});
