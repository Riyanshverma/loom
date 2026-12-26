import { afterEach, describe, expect, it, vi } from "vitest";
import {
  _formatterCacheSize,
  absoluteTime,
  clockTime,
  dayLabel,
  daysLeftToRestore,
  fmtCount,
  hoursSince,
  formatBytesShort,
  momentAhead,
  monthYear,
  relativeTime,
  restoreText,
  timeOfDay,
  truncate,
  sentenceCase,
  andList,
  commaEntries,
  utcDate,
  utcDay,
  utcTime,
} from "./format";

describe("fmtCount", () => {
  it("picks the noun by count, and takes an irregular plural", () => {
    expect(fmtCount(1, "row")).toBe("1 row");
    expect(fmtCount(0, "row")).toBe("0 rows");
    expect(fmtCount(1200, "code chunk")).toMatch(/^1.200 code chunks$/);
    expect(fmtCount(2, "batch", "batches")).toBe("2 batches");
  });
});

describe("truncate", () => {
  it("returns short and exact-length strings unchanged", () => {
    expect(truncate("abc", 5)).toBe("abc");
    expect(truncate("abcde", 5)).toBe("abcde");
    expect(truncate("", 3)).toBe("");
  });

  it("cuts at a boundary between the characters a reader sees, within max units", () => {
    // max counts UTF-16 units, as the callers' length checks do; the cut steps back to
    // the last whole character that fits.
    expect(truncate("abc😀d", 5)).toBe("abc…");
    expect(truncate("ab😀cd", 5)).toBe("ab😀…");
    expect(truncate("😀😀😀", 6)).toBe("😀😀😀");
    expect(truncate("ab🇺🇸cd", 7)).toBe("ab🇺🇸…");
    expect(truncate("ab🇺🇸cd", 6)).toBe("ab…");
    expect(truncate("ab👍🏽cd", 7)).toBe("ab👍🏽…");
    expect(truncate("ab👩‍💻cd", 8)).toBe("ab👩‍💻…");
    expect(truncate("abe\u0301cd", 5)).toBe("abe\u0301…");
    expect(truncate("abe\u0301cd", 4)).toBe("ab…");
  });

  it("marks a value one unit over its limit as cut, emoji or not", () => {
    const value = `😀${"word ".repeat(100)}`;
    const cut = truncate(value.slice(0, 321), 320);
    expect(cut.endsWith("…")).toBe(true);
    expect(cut.length).toBeLessThanOrEqual(320);
  });

  it("cuts between code points where the browser has no Intl.Segmenter", async () => {
    vi.resetModules();
    const segmenter = Object.getOwnPropertyDescriptor(Intl, "Segmenter");
    Object.defineProperty(Intl, "Segmenter", { value: undefined, configurable: true, writable: true });
    try {
      const fresh = await import("./format");
      expect(fresh.truncate("ab😀cd", 5)).toBe("ab😀…");
      expect(fresh.truncate("ab🇺🇸cd", 7)).toBe("ab🇺🇸…");
      expect(fresh.truncate("ab🇺🇸cd", 6)).toBe("ab🇺…");
    } finally {
      if (segmenter) Object.defineProperty(Intl, "Segmenter", segmenter);
    }
  });

  it("cuts to max characters including the ellipsis", () => {
    expect(truncate("abcdefgh", 5)).toBe("abcd…");
    expect(truncate("abcdefgh", 5)).toHaveLength(5);
  });

  it("does not leave a space before the ellipsis", () => {
    expect(truncate("abc defgh", 5)).toBe("abc…");
  });
});

// One Intl.DateTimeFormat per shape, built once — a page of a hundred cards built a
// hundred.
describe("date formatters are built once", () => {
  it("timeOfDay, dayLabel and relativeTime reuse their formatter instances", () => {
    const before = _formatterCacheSize();
    const iso = "2026-09-19T11:05:00Z";
    expect(timeOfDay(iso)).toMatch(/\d/);
    expect(timeOfDay("2026-09-18T09:30:00Z")).toMatch(/\d/);
    const afterTime = _formatterCacheSize();
    expect(afterTime - before).toBeLessThanOrEqual(1);
    dayLabel("2025-01-03T10:00:00Z");
    dayLabel("2025-02-03T10:00:00Z");
    relativeTime("2020-01-01T00:00:00Z");
    relativeTime("2019-06-01T00:00:00Z");
    // two shapes at most were added by dayLabel (month-day / month-day-year) and one by relativeTime
    expect(_formatterCacheSize() - afterTime).toBeLessThanOrEqual(4);
    const n = _formatterCacheSize();
    for (let i = 0; i < 50; i++) {
      timeOfDay(iso);
      dayLabel("2025-01-03T10:00:00Z");
      relativeTime("2019-06-01T00:00:00Z");
    }
    expect(_formatterCacheSize()).toBe(n);
  });

  // Fails when a time given in seconds is read as milliseconds, or when each render of a
  // held preview builds a formatter.
  it("clockTime reads Unix seconds and reuses its formatter", () => {
    const at = 1_790_000_000;
    const clock = new Intl.DateTimeFormat(undefined, { hour: "numeric", minute: "2-digit" });
    const before = _formatterCacheSize();
    expect(clockTime(at)).toBe(clock.format(at * 1000));
    // The first call puts its one formatter in the cache; one built per call would add none.
    expect(_formatterCacheSize()).toBe(before + 1);
    for (let i = 1; i < 50; i++) expect(clockTime(at + i * 60)).toBe(clock.format((at + i * 60) * 1000));
    expect(_formatterCacheSize()).toBe(before + 1);
  });
});

describe("formatBytesShort", () => {
  it("shows bytes below a kilobyte", () => {
    expect(formatBytesShort(0)).toBe("0 B");
    expect(formatBytesShort(1023)).toBe("1023 B");
  });
  it("shows kilobytes from 1024 up to a megabyte", () => {
    expect(formatBytesShort(1024)).toBe("1.0 KB");
    expect(formatBytesShort(1536)).toBe("1.5 KB");
    expect(formatBytesShort(1024 * 1024 - 1)).toBe("1024.0 KB");
  });
  it("shows megabytes from 1024 KB up", () => {
    expect(formatBytesShort(1024 * 1024)).toBe("1.0 MB");
    expect(formatBytesShort(5 * 1024 * 1024 * 1024)).toBe("5120.0 MB");
  });
});

// A day heading over the memories is a date, so it can be told apart from last week's:
// "Today" and "Yesterday" carry theirs, and an earlier day is its date, never a weekday.
describe("dayLabel", () => {
  afterEach(() => vi.useRealTimers());
  it("names the date of every day", () => {
    vi.useFakeTimers({ toFake: ["Date"] });
    vi.setSystemTime(new Date(2026, 9, 17, 12));
    expect(dayLabel(new Date(2026, 9, 17, 9).toISOString())).toBe("Today · Oct 17");
    expect(dayLabel(new Date(2026, 9, 16, 9).toISOString())).toBe("Yesterday · Oct 16");
    expect(dayLabel(new Date(2026, 9, 15, 9).toISOString())).toBe("Oct 15");
    expect(dayLabel(new Date(2025, 11, 31, 9).toISOString())).toBe("Dec 31, 2025");
    // A ClickHouse time: no zone (UTC), a space, nine fraction digits.
    expect(dayLabel("2026-10-16 12:00:00.123456789")).toBe(dayLabel("2026-10-16T12:00:00.123Z"));
  });
});

// Some ops answer a ClickHouse time as it prints ("2026-10-16 12:00:00.123456789": UTC, no
// zone). In Los Angeles (UTC-7 in October), a time read as local would be seven hours later
// than its ISO spelling.
describe("ClickHouse times", () => {
  const ch = "2026-10-16 12:00:00.123456789";
  const iso = "2026-10-16T12:00:00.123Z";
  afterEach(() => {
    vi.useRealTimers();
    vi.unstubAllEnvs();
  });
  it("reads a ClickHouse time as the UTC instant it names, in Los Angeles too", () => {
    vi.stubEnv("TZ", "America/Los_Angeles");
    vi.useFakeTimers({ toFake: ["Date"] });
    vi.setSystemTime(new Date("2026-10-16T14:00:00Z"));
    expect(relativeTime(ch)).toBe("1h ago");
    expect(timeOfDay(ch)).toBe(timeOfDay(iso));
    expect(timeOfDay(ch)).not.toBe("");
    expect(absoluteTime(ch)).toBe(absoluteTime(iso));
    expect(absoluteTime(ch)).not.toBe(ch);
  });
});

describe("sentenceCase", () => {
  it("capitalises the first letter of a wire value and keeps the rest", () => {
    expect(sentenceCase("assistant")).toBe("Assistant");
    expect(sentenceCase("public")).toBe("Public");
    expect(sentenceCase("")).toBe("");
  });
});

// The server's tombstoned_at is a ClickHouse time with no zone, in UTC. Read as local time
// west of UTC, a row deleted 30 hours ago would be 23 hours old and keep all 14 days.
describe("daysLeftToRestore", () => {
  const now = Date.parse("2026-10-18T12:00:00Z");
  afterEach(() => vi.unstubAllEnvs());

  it("reads a zoneless ClickHouse time as UTC, in Los Angeles too", () => {
    expect(daysLeftToRestore("2026-10-17 06:00:00", now)).toBe(13);
    vi.stubEnv("TZ", "America/Los_Angeles");
    expect(daysLeftToRestore("2026-10-17 06:00:00", now)).toBe(13);
  });

  it("counts whole days down from 14 and stops at 0; no time is null", () => {
    expect(daysLeftToRestore("2026-10-18 11:00:00", now)).toBe(14);
    expect(daysLeftToRestore("2026-10-04 12:00:00", now)).toBe(0);
    expect(daysLeftToRestore("2026-09-01 00:00:00", now)).toBe(0);
    expect(daysLeftToRestore(null, now)).toBeNull();
    expect(daysLeftToRestore("not a time", now)).toBeNull();
    // A deletion stamped a second ahead of this clock is still day one, never 15.
    expect(daysLeftToRestore("2026-10-18 12:00:01", Date.parse("2026-10-18T12:00:00Z"))).toBe(14);
  });
});

describe("restoreText", () => {
  afterEach(() => vi.useRealTimers());

  it("says the days left, one day in the singular, and the grace window for no time", () => {
    vi.useFakeTimers({ toFake: ["Date"] });
    vi.setSystemTime(Date.parse("2026-10-18T12:00:00Z"));
    expect(restoreText("2026-10-05 11:00:00")).toBe("1 day left to restore");
    expect(restoreText("2026-10-17 06:00:00")).toBe("13 days left to restore");
    expect(restoreText(null)).toBe("in grace window");
  });
});

describe("andList", () => {
  it("joins one, two or more parts as a sentence does", () => {
    expect(andList([])).toBe("");
    expect(andList(["a"])).toBe("a");
    expect(andList(["a", "b"])).toBe("a and b");
    expect(andList(["a", "b", "c"])).toBe("a, b and c");
  });
});

describe("commaEntries", () => {
  // Fails when a typed list keeps a blank entry, a space around a name or a repeat.
  it("reads a comma-separated field as trimmed entries, once each", () => {
    expect(commaEntries("")).toEqual([]);
    expect(commaEntries(" team:docs ,, kind:faq, team:docs ,")).toEqual(["team:docs", "kind:faq"]);
  });
});

describe("utcDay", () => {
  afterEach(() => vi.useRealTimers());

  it("writes the server's day as it is, with the year only in another year", () => {
    vi.useFakeTimers({ toFake: ["Date"] });
    vi.setSystemTime(Date.parse("2026-10-18T12:00:00Z"));
    expect(utcDay("2026-09-20")).toBe("Sep 20");
    expect(utcDay("2025-09-20")).toBe("Sep 20, 2025");
    // The first and the last day of a year: a reader's zone east or west of UTC moves neither.
    expect(utcDay("2026-01-01")).toBe("Jan 1");
    expect(utcDay("2026-12-31")).toBe("Dec 31");
    expect(utcDay("not a day")).toBe("not a day");
  });
});

describe("monthYear", () => {
  it("writes a time's month and year in UTC, a ClickHouse time as UTC", () => {
    // Half an hour into March two hours east of UTC is still February in UTC.
    expect(monthYear("2026-03-01T00:30:00+02:00")).toBe("Feb 2026");
    expect(monthYear("2026-03-14 10:00:00")).toBe("Mar 2026");
    expect(monthYear("2026-03-14T10:00:00Z")).toBe("Mar 2026");
  });

  it("writes nothing for no time or one that does not parse", () => {
    expect(monthYear("nope")).toBe("");
    expect(monthYear("")).toBe("");
    expect(monthYear(undefined)).toBe("");
  });
});

describe("utcTime", () => {
  it("writes a time's UTC time of day, to the second and after its day when asked", () => {
    // Half an hour into the day two hours east of UTC is still the evening before in UTC.
    expect(utcTime("2026-12-04T00:30:00+02:00")).toBe("22:30");
    expect(utcTime("2026-12-03 14:05:09")).toBe("14:05");
    expect(utcTime("2026-12-03 14:05:09", { seconds: true })).toBe("14:05:09");
    expect(utcTime("2026-12-03 14:05:09", { day: true })).toBe("Dec 3, 14:05");
    expect(utcTime("2026-12-03 04:05:09", { day: true, seconds: true })).toBe("Dec 3, 04:05:09");
  });

  it("writes nothing for no time or one that does not parse", () => {
    expect(utcTime("nope")).toBe("");
    expect(utcTime(undefined)).toBe("");
  });
});

describe("a time held as a Date", () => {
  it("is written in UTC as its text would be", () => {
    const at = new Date(Date.UTC(2026, 11, 3, 14, 5, 9));
    expect(monthYear(at)).toBe("Dec 2026");
    expect(utcDate(at)).toBe("Dec 3, 2026");
    expect(utcTime(at, { day: true, seconds: true })).toBe(
      utcTime("2026-12-03 14:05:09", { day: true, seconds: true }),
    );
  });

  it("writes nothing when it is invalid", () => {
    const invalid = new Date(Number.NaN);
    expect(monthYear(invalid)).toBe("");
    expect(utcDate(invalid)).toBe("");
    expect(utcTime(invalid)).toBe("");
  });
});

describe("hoursSince", () => {
  const now = Date.parse("2026-12-10T12:00:00Z");
  it("spans the whole hours since a time and the hour under way", () => {
    expect(hoursSince("2026-12-10T11:30:00Z", now)).toBe(2);
    expect(hoursSince("2026-12-10 09:00:00", now)).toBe(4);
    expect(hoursSince(new Date(now - 200 * 86_400_000).toISOString(), now)).toBe(4801);
  });

  it("is 1 for a time to come or none", () => {
    expect(hoursSince("2026-12-10T15:00:00Z", now)).toBe(1);
    expect(hoursSince("", now)).toBe(1);
    expect(hoursSince("soon", now)).toBe(1);
  });
});

describe("momentAhead", () => {
  const now = Date.parse("2026-12-13T13:02:00Z");

  it("says the UTC clock time and the wait within a day", () => {
    expect(momentAhead("2026-12-13T14:00:00Z", now)).toBe("at 14:00 UTC (in 58 min)");
    expect(momentAhead("2026-12-13T14:02:00Z", now)).toBe("at 14:02 UTC (in 1 hour)");
    expect(momentAhead("2026-12-13T16:02:00Z", now)).toBe("at 16:02 UTC (in 3 hours)");
    expect(momentAhead("2026-12-13T15:07:00Z", now)).toBe("at 15:07 UTC (in 2 h 5 min)");
  });

  it("says the day a day ahead or more", () => {
    expect(momentAhead("2026-12-14T14:00:00Z", now)).toBe("on Dec 14, 2026, 14:00 UTC");
  });

  it("reads a moment already past as due now, and nothing for no time", () => {
    expect(momentAhead("2026-12-13T13:00:00Z", now)).toBe("at 13:00 UTC (in 0 min)");
    expect(momentAhead("", now)).toBe("");
    expect(momentAhead("not a time", now)).toBe("");
  });
});
