/**
 * Report text — unwrap the JSON envelope that some stored reports are wrapped in
 * before the markdown renderer ever sees them.
 *
 * MEASURED SHAPE (data_cache/axiom.db, `plans.doc.report` and
 * `agent_sessions.report`; measured 2026-10-11 against plan c5b1f285…):
 *
 *   The value is a *string* whose content is a JSON envelope:
 *     '{"report": "# Weekly Research Brief — 2026-10-11\n\n**Universe:** …"}'
 *   …with two defects that make it unparseable:
 *     1. line breaks are inconsistent — 111 are escaped `\n`, but 9 were written
 *        raw (0x0A), so `JSON.parse` throws "Bad control character in string
 *        literal" (at char 18331 for that plan);
 *     2. it is **truncated** — there is no closing quote and no closing brace
 *        (3 unescaped quotes instead of 4), and the text stops mid-word
 *        ("…not tied to an executable edg").
 *
 *   So neither `JSON.parse` nor a strict unescape can succeed. The old code
 *   caught the throw and returned the raw string, which is why the Report card
 *   rendered the braces and the literal `\n` sequences.
 *
 * Which rows: 3 of 123 stored reports measure this way — research sessions
 * ba88936a… and 6ca8888d…, and the plan c5b1f285… derived from the latter (the
 * plan's report is byte-identical to its session's). Every other plan/session is
 * plain markdown starting with `#`, so this must stay an identity function for
 * those. `shares.doc.report` is also plain markdown (verified: 0 literal `\n`).
 *
 * Strategy: try `JSON.parse` first (exact and cheap), then fall back to a
 * lenient extraction of the `report`/`markdown`/`content` string value that
 * tolerates raw control characters and a missing closing quote — recovering the
 * truncated body is better than showing the user the envelope. Repeat while the
 * result still looks like an envelope, capped at three passes so a pathological
 * value cannot spin.
 */

/** Keys an envelope may carry the markdown under, in priority order. */
const KEYS = ['report', 'markdown', 'content'];

/** Unwraps are capped so a pathological value cannot loop. */
const MAX_PASSES = 3;

/** A string is envelope-shaped when it is a brace object holding a text key. */
function looksLikeEnvelope(s) {
	if (typeof s !== 'string' || !s.trimStart().startsWith('{')) return false;
	return KEYS.some((k) => new RegExp('"' + k + '"\\s*:').test(s));
}

/**
 * Unescape one JSON string body.
 *
 * Deliberately hand-rolled rather than `JSON.parse('"' + body + '"')`: the
 * bodies we measured contain raw newlines, which strict JSON rejects — the very
 * reason this fallback exists. Raw control characters pass through as
 * themselves, so a raw newline is a real newline.
 */
function unescapeBody(body) {
	let out = '';
	let i = 0;
	while (i < body.length) {
		const ch = body[i];
		if (ch !== '\\') {
			out += ch;
			i += 1;
			continue;
		}
		const next = body[i + 1];
		if (next === undefined) {
			out += ch; // trailing lone backslash: nothing to escape
			i += 1;
			continue;
		}
		switch (next) {
			case 'n': out += '\n'; break;
			case 't': out += '\t'; break;
			case 'r': out += '\r'; break;
			case 'b': out += '\b'; break;
			case 'f': out += '\f'; break;
			case '"': out += '"'; break;
			case '\\': out += '\\'; break;
			case '/': out += '/'; break;
			case 'u': {
				const hex = body.slice(i + 2, i + 6);
				if (/^[0-9a-fA-F]{4}$/.test(hex)) {
					out += String.fromCharCode(parseInt(hex, 16));
					i += 6;
					continue;
				}
				out += 'u';
				break;
			}
			default:
				out += next; // unknown escape — keep the character
		}
		i += 2;
	}
	return out;
}

/**
 * Read a JSON string body starting just after its opening quote.
 *
 * Stops at the first unescaped `"`; if there is none (the truncated envelopes we
 * measured) it reads to the end of the input rather than giving up.
 */
function readJsonStringBody(s, start) {
	let out = '';
	let esc = false;
	for (let i = start; i < s.length; i += 1) {
		const ch = s[i];
		if (esc) {
			out += ch;
			esc = false;
			continue;
		}
		if (ch === '\\') {
			out += ch;
			esc = true;
			continue;
		}
		if (ch === '"') break;
		out += ch;
	}
	return out;
}

/**
 * Pull the text value out of an envelope that does not parse as JSON: find the
 * first available key, read its string value, then unescape it. Returns null
 * when no text key is present at all.
 */
function lenientValue(s) {
	for (const key of KEYS) {
		const m = new RegExp('"' + key + '"\\s*:\\s*"').exec(s);
		if (!m) continue;
		return unescapeBody(readJsonStringBody(s, m.index + m[0].length));
	}
	return null;
}

/**
 * Return the plain markdown behind a stored report value.
 *
 * Handles a plain markdown string (returned trimmed, unchanged), an object with
 * a text key, and a JSON / JSON-ish envelope nested up to three levels deep —
 * including the truncated, raw-newline envelopes measured above.
 *
 * @param {unknown} raw
 * @returns {string}
 */
export function reportText(raw) {
	let value = raw;
	for (let pass = 0; pass < MAX_PASSES; pass += 1) {
		if (value && typeof value === 'object') {
			const pick = KEYS.map((k) => value[k]).find((v) => typeof v === 'string');
			if (typeof pick !== 'string') return JSON.stringify(value);
			value = pick;
			continue;
		}
		if (typeof value !== 'string') return value == null ? '' : String(value);
		const text = value.trim();
		if (!looksLikeEnvelope(text)) return text;

		let inner = null;
		try {
			const parsed = JSON.parse(text);
			if (parsed && typeof parsed === 'object') {
				inner = KEYS.map((k) => parsed[k]).find((v) => typeof v === 'string') ?? null;
			}
		} catch {
			// Not valid JSON — a raw control character or a truncated envelope.
			// The lenient path below reads the value without a full parse.
		}
		if (typeof inner !== 'string') inner = lenientValue(text);
		if (typeof inner !== 'string' || inner === value) return text;
		value = inner;
	}
	return typeof value === 'string' ? value.trim() : String(value);
}
