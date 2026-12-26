/**
 * sort-rows.js — comparing table cells that are already formatted for display.
 *
 * The tables in this app are rendered from primitives: metrics arrive as numbers,
 * symbols as strings and timestamps as epoch seconds or ISO strings, and anything
 * missing is formatted as the em-dash placeholder `—` (see `$lib/format.js`).
 * Sorting therefore cannot assume a single type per column.
 *
 * ## The rules
 *
 * 1. **Never mutates.** `sortRows` returns a new array; the caller's `$state`
 *    array is left exactly as the API returned it.
 * 2. **Numbers sort numerically.** `2` before `10`, not `"10"` before `"2"`.
 * 3. **Numeric strings sort as their numeric value when that is unambiguous.**
 *    A string is treated as a number only when the whole string is one number
 *    with only decoration around it:
 *
 *    | cell         | sorts as | why                                    |
 *    |--------------|----------|----------------------------------------|
 *    | `"+4.18%"`   | `4.18`   | sign + percent sign are decoration      |
 *    | `"$773.26"`  | `773.26` | currency symbol is decoration           |
 *    | `"-1,204.50"`| `-1204.5`| thousands separators are decoration     |
 *    | `"1.2e-4"`   | `0.00012`| exponent form                           |
 *    | `"12 sh"`    | `12`     | unit suffix (up to three letters)       |
 *    | `"B+4.18%"`  | string   | leading letter => not a number          |
 *    | `"1.2.3"`    | string   | two numbers => not one number           |
 *    | `"2024-01-05"`| date    | date-shaped, matched before numbers     |
 *    | `"+$1,204"`  | `1204`   | sign and symbol in either order         |
 *
 *    Anything ambiguous — a symbol with a rating, a string containing prose —
 *    stays a string and sorts lexicographically (numeric-aware, so `"item2"`
 *    still precedes `"item10"`).
 * 4. **Dates sort chronologically.** An ISO-ish date/time string (`2024-01-05`,
 *    `2024-01-05 14:13:00`, `2024-01-05T14:13:00Z` — a timestamp, not a bare
 *    `2024`), a `Date`, and an epoch number in the plausibly-epoch range
 *    (|n| >= 1e8, i.e. seconds/ms/us — `59` stays the number 59, not 1970) all
 *    become one comparable instant.
 * 5. **`null`, `undefined` and `—` are always last**, in both directions, and
 *    `=""` (an empty cell) is treated the same way. An empty cell has nothing to
 *    say about where it belongs, so it never leads a descending sort. This rule is
 *    applied *before* the direction is applied, so descending reverses only the
 *    values — never the markers.
 * 6. **Mixed kinds order numerically first, then dates, then strings.** A hidden
 *    type is never compared as if it were the other; the fallback order only
 *    decides which of two unlike cells is listed first.
 * 7. **Ties keep API order.** Sorting is stable, so rows the API sent in a
 *    meaningful order (already ranked "best by metric", say) stay that way
 *    inside equal values.
 * 8. **Case-insensitive strings**, with the locale's numeric collation so
 *    `"item2"` precedes `"item10"`.
 *
 * The exports stack: `toComparable` (one cell → `{ kind, value, missing }`),
 * `compareComparable` (two reduced cells), `compareValues` (two raw cells),
 * `compareRows` (a raw-cell comparator for whole rows, via an accessor) and
 * `sortRows` (the rows, sorted, as a new array).
 */

/** Rendered placeholder for "no value" — `$lib/format.js` writes it everywhere. */
export const NULLISH_MARKER = '—';

/**
 * A whole number, optionally signed, with thousands separators and/or a decimal
 * part. `-?` and `\d` are non-capturing checks: only the second group is read.
 */
const NUMBER_RE = /^[+-]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?$/;

/** `2024-01-05`, `2024/01/05`, an optional time and timezone — i.e. not `2024`. */
const DATE_RE =
	/^\d{4}[-/]\d{1,2}[-/]\d{1,2}(?:[ T]\d{1,2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2})?)?$/;

/** Digits with separators — used to test whether a remainder is numberish. */
const NUMERIC_CORE = /^[+-]?\d[\d,]*(?:\.\d+)?$/;

/** Currency/percent decoration and a short unit suffix around a number. */
const CURRENCY = '$€£¥₹₽₩฿';
const NUMERIC_EDGE = new RegExp(`^[${CURRENCY}+\\-\\s]*(\\d[\\d,]*(?:\\.\\d+)?(?:e[+-]?\\d+)?)[${CURRENCY}%+\\-\\s]*$`, 'i');
const NUMERIC_UNIT = /^([+-]?)(\d[\d,]*(?:\.\d+)?)\s*([A-Za-z]{1,3})$/;

/** `59` is a number; `1_700_000_000` and `1_700_000_000_000` are instants. */
const EPOCH_MIN_ABS = 1e8;

/** Fallback ordering for cells whose kinds differ (rule 6). */
const KIND_NUMBER = 0;
const KIND_DATE = 1;
const KIND_STRING = 2;

/**
 * A plain number when the string is unambiguously one, else `null`.
 * `null` means "keep this as a string" — see rule 3.
 * @param {string} s
 * @returns {number | null}
 */
function numberFromDisplay(s) {
	const t = s.trim();
	if (t === '') return null;
	const body = t[0] === '+' || t[0] === '-' ? t.slice(1) : t;
	if (NUMERIC_CORE.test(body)) return Number(t.replace(/,/g, ''));

	const edge = t.match(NUMERIC_EDGE);
	if (edge) return Number(edge[1].replace(/,/g, ''));

	const unit = t.match(NUMERIC_UNIT);
	if (unit) {
		const suffix = unit[3].toLowerCase();
		if (suffix === 'e' || suffix === 'z') return null; // exponent / ISO noise
		const n = Number(unit[2].replace(/,/g, ''));
		return unit[1] === '-' ? -Math.abs(n) : n;
	}
	return null;
}

/**
 * A comparable instant (ms) when the string is a date/time, else `null`.
 * @param {string} s
 * @returns {number | null}
 */
function dateFromDisplay(s) {
	const t = s.trim();
	if (t === '' || !DATE_RE.test(t)) return null;
	const ms = Date.parse(t.replace(/\//g, '-').replace(' ', 'T'));
	return Number.isNaN(ms) ? null : ms;
}

/**
 * Reduce any cell to one comparable `{ kind, value }`.
 * @param {unknown} value
 * @param {{ nullish?: string[] }} [options]
 * @returns {{ kind: number, value: unknown, missing: boolean }}
 */
export function toComparable(value, options = {}) {
	const markers = new Set(options.nullish ?? [NULLISH_MARKER]);
	if (value === null || value === undefined) return { kind: KIND_STRING, value: '', missing: true };
	if (typeof value === 'number') {
		if (Number.isNaN(value)) return { kind: KIND_STRING, value: '', missing: true };
		if (!Number.isFinite(value)) {
			return { kind: KIND_NUMBER, value: value > 0 ? Infinity : -Infinity, missing: false };
		}
		if (Math.abs(value) >= EPOCH_MIN_ABS) {
			const ms = Math.abs(value) >= 1e12 ? value : value * 1000;
			return { kind: KIND_DATE, value: ms, missing: false };
		}
		return { kind: KIND_NUMBER, value, missing: false };
	}
	if (typeof value === 'bigint') return { kind: KIND_NUMBER, value: Number(value), missing: false };
	if (typeof value === 'boolean') return { kind: KIND_NUMBER, value: value ? 1 : 0, missing: false };
	if (value instanceof Date) {
		const ms = value.getTime();
		return Number.isNaN(ms)
			? { kind: KIND_STRING, value: '', missing: true }
			: { kind: KIND_DATE, value: ms, missing: false };
	}

	let text = String(value).trim();
	if (markers.has(text)) return { kind: KIND_STRING, value: '', missing: true };
	if (text === '') return { kind: KIND_STRING, value: '', missing: true };

	const date = dateFromDisplay(text);
	if (date !== null) return { kind: KIND_DATE, value: date, missing: false };
	const num = numberFromDisplay(text);
	if (num !== null) return { kind: KIND_NUMBER, value: num, missing: false };

	// A long digit run that is not a date is still an instant (epoch as a string).
	if (/^[+-]?\d{9,}$/.test(text.replace(/,/g, ''))) {
		const n = Number(text.replace(/,/g, ''));
		if (Number.isFinite(n)) {
			return { kind: KIND_DATE, value: Math.abs(n) >= 1e12 ? n : n * 1000, missing: false };
		}
	}

	// Numeric-aware collation: "item2" before "item10" (rule 8).
	return { kind: KIND_STRING, value: text.toLowerCase(), missing: false };
}

/** Marker cells always sort last (rule 5), whatever the direction. */
function comparePresence(a, b) {
	if (a.missing && b.missing) return 0;
	if (a.missing) return 1;
	if (b.missing) return -1;
	return null;
}

/**
 * Compare two cells of the SAME kind (already reduced by `toComparable`).
 * @param {{ kind: number, value: unknown, missing: boolean }} a
 * @param {{ kind: number, value: unknown, missing: boolean }} b
 * @returns {number}
 */
export function compareComparable(a, b) {
	const presence = comparePresence(a, b);
	if (presence !== null) return presence;

	if (a.kind !== b.kind) return a.kind - b.kind; // rule 6

	if (a.kind === KIND_STRING) {
		return String(a.value).localeCompare(String(b.value), undefined, { numeric: true, sensitivity: 'base' });
	}
	const x = /** @type {number} */ (a.value);
	const y = /** @type {number} */ (b.value);
	if (x < y) return -1;
	if (x > y) return 1;
	return 0;
}

/**
 * Compare two raw cell values, ascending, with markers last.
 * @param {unknown} a
 * @param {unknown} b
 * @param {{ nullish?: string[] }} [options]
 * @returns {number}
 */
export function compareValues(a, b, options = {}) {
	return compareComparable(toComparable(a, options), toComparable(b, options));
}

/**
 * A comparator for whole rows: read the field with an accessor (string key or
 * function) and compare.
 *
 * Descending reverses the ORDER OF VALUES, but the marker rule (rule 5) is applied
 * separately and is not reversed: `null`, `undefined` and `—` end up last either
 * way. Negating the whole ascending comparison would move them to the front of a
 * descending sort, which reads as a broken table.
 *
 * @param {string | ((row: any) => unknown)} accessor
 * @param {{ direction?: 'asc' | 'desc', nullish?: string[] }} [options]
 * @returns {(a: any, b: any) => number}
 */
export function compareRows(accessor, options = {}) {
	const direction = options.direction === 'desc' ? 'desc' : 'asc';
	const read = typeof accessor === 'function' ? accessor : (row) => row?.[accessor];
	return (a, b) => {
		const left = toComparable(read(a), options);
		const right = toComparable(read(b), options);
		const presence = comparePresence(left, right);
		if (presence !== null) return presence;
		const result = compareComparable(left, right);
		return direction === 'desc' ? -result : result;
	};
}

/**
 * The rows, sorted. Always a NEW array (rule 1); the input keeps its order.
 * A falsey `accessor` or an empty `rows` returns a copy untouched.
 *
 * @param {any[]} rows
 * @param {string | ((row: any) => unknown) | null | undefined} accessor
 * @param {{ direction?: 'asc' | 'desc', nullish?: string[] }} [options]
 * @returns {any[]}
 */
export function sortRows(rows, accessor, options = {}) {
	const list = Array.isArray(rows) ? [...rows] : [];
	if (!accessor) return list;
	return list.sort(compareRows(accessor, options));
}

/**
 * The next sort state for a header click: a new column starts ascending; the
 * active column cycles asc → desc → asc (never back to "unsorted", because the
 * indicator always names a real order). The caller owns the state.
 *
 * @param {string} column
 * @param {string | null | undefined} currentKey
 * @param {'asc' | 'desc' | null | undefined} currentDirection
 * @returns {{ key: string, direction: 'asc' | 'desc' }}
 */
export function nextSort(column, currentKey, currentDirection) {
	if (column !== currentKey) return { key: column, direction: 'asc' };
	return { key: column, direction: currentDirection === 'asc' ? 'desc' : 'asc' };
}

/**
 * Read a field that may be nested, e.g. `readPath(exp, 'metrics.sharpe')`.
 * Missing parts come back as `undefined`, which sorts last like any marker.
 *
 * @param {any} row
 * @param {string} path
 * @returns {unknown}
 */
export function readPath(row, path) {
	if (row === null || row === undefined) return undefined;
	if (!path.includes('.')) return row[path];
	let current = row;
	for (const part of path.split('.')) {
		if (current === null || current === undefined) return undefined;
		current = current[part];
	}
	return current;
}

/**
 * `readPath` as an accessor function, for `sortRows(rows, byPath('metrics.sharpe'))`.
 * @param {string} path
 * @returns {(row: any) => unknown}
 */
export function byPath(path) {
	return (row) => readPath(row, path);
}
