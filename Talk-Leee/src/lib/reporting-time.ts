/** Calendar labels from the server's effective IANA zone, never the browser default. */
export function reportingDate(timeZone: string, now = new Date()): string {
    if (!timeZone) throw new Error("Reporting timezone unavailable");
    const parts = new Intl.DateTimeFormat("en-CA", {
        timeZone, year: "numeric", month: "2-digit", day: "2-digit",
    }).formatToParts(now);
    const part = (name: string) => parts.find((value) => value.type === name)!.value;
    return `${part("year")}-${part("month")}-${part("day")}`;
}

export function reportingDateRange(timeZone: string, days: number | "month", now = new Date()) {
    const to = reportingDate(timeZone, now);
    if (days === "month") return { from: `${to.slice(0, 7)}-01`, to };
    // Arithmetic is on a date label, not elapsed 24-hour periods in a DST zone.
    const from = new Date(`${to}T00:00:00Z`);
    from.setUTCDate(from.getUTCDate() - days);
    return { from: from.toISOString().slice(0, 10), to };
}

export function formatCalendarDate(value: string): string {
    return new Date(`${value.slice(0, 10)}T00:00:00Z`).toLocaleDateString("en-US", {
        timeZone: "UTC", month: "short", day: "numeric",
    });
}

function calendarMidnightMs(day: string, timeZone: string): number {
    return calendarWallTimeMs(`${day}T00:00`, timeZone);
}

/** The instant a wall-clock time ("YYYY-MM-DDTHH:MM") happens in a zone. */
function calendarWallTimeMs(wallTime: string, timeZone: string): number {
    const target = Date.parse(`${wallTime}:00Z`);
    if (!Number.isFinite(target)) throw new Error("Invalid reporting calendar date");
    const formatter = new Intl.DateTimeFormat("en-GB", {
        timeZone, year: "numeric", month: "2-digit", day: "2-digit",
        hour: "2-digit", minute: "2-digit", second: "2-digit", hourCycle: "h23",
    });
    let guess = target;
    let previous: number | undefined;
    for (let attempt = 0; attempt < 4; attempt++) {
        const parts = formatter.formatToParts(guess);
        const value = (name: string) => Number(parts.find((part) => part.type === name)!.value);
        const wallTime = Date.UTC(value("year"), value("month") - 1, value("day"), value("hour"), value("minute"), value("second"));
        const next = guess + target - wallTime;
        if (next === guess) return guess;
        // A midnight skipped by a forward transition starts at the first
        // valid instant after the gap, rather than the prior calendar day.
        if (next === previous) return Math.max(next, guess);
        previous = guess;
        guess = next;
    }
    throw new Error("Unable to resolve reporting calendar boundary");
}

/** QA F1-30: bounds of an hourly bucket, "YYYY-MM-DDTHH:00" in the account zone. */
export function calendarHourBounds(hour: string, timeZone: string) {
    const label = hour.slice(0, 13);
    const next = new Date(`${label}:00:00Z`);
    if (!Number.isFinite(next.getTime())) throw new Error("Invalid reporting calendar hour");
    next.setUTCHours(next.getUTCHours() + 1);
    return {
        startMs: calendarWallTimeMs(`${label}:00`, timeZone),
        endMs: calendarWallTimeMs(next.toISOString().slice(0, 16), timeZone),
    };
}

export function calendarBucketBounds(day: string, timeZone: string) {
    const next = new Date(`${day}T00:00:00Z`);
    next.setUTCDate(next.getUTCDate() + 1);
    return {
        startMs: calendarMidnightMs(day, timeZone),
        endMs: calendarMidnightMs(next.toISOString().slice(0, 10), timeZone),
    };
}

/** The instant a "YYYY-MM-DDTHH:MM" wall time happens in a zone; null when it cannot be read. */
export function zoneWallTimeMs(wallTime: string, timeZone: string): number | null {
    if (!/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}$/.test(wallTime)) return null;
    try {
        return calendarWallTimeMs(wallTime, timeZone);
    } catch {
        return null;
    }
}

/**
 * The instant as a "YYYY-MM-DDTHH:MM" wall time in a zone (a datetime-local
 * value). "" when the instant or the zone cannot be used: it is called while
 * the page renders, so it must not throw.
 */
export function zoneWallTimeValue(ms: number, timeZone: string): string {
    try {
        const parts = new Intl.DateTimeFormat("en-GB", {
            timeZone, year: "numeric", month: "2-digit", day: "2-digit",
            hour: "2-digit", minute: "2-digit", hourCycle: "h23",
        }).formatToParts(ms);
        const part = (name: string) => parts.find((value) => value.type === name)!.value;
        return `${part("year")}-${part("month")}-${part("day")}T${part("hour")}:${part("minute")}`;
    } catch {
        return "";
    }
}
