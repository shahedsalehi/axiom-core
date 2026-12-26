/**
 * Markdown rendering for the report surfaces — one pipeline, so a report body and
 * the table of contents built from it can never disagree.
 *
 * `marked` → `DOMPurify` → six post-processing steps that the raw HTML cannot
 * express but a reading surface needs:
 *
 *   1. **heading anchors** — every h1…h6 gets a stable `id` derived from its own
 *      text, deduplicated (`universe`, `universe-2`, …). This is what makes a
 *      table of contents possible, so the outline is collected in the same pass
 *      that writes the ids: the ids in the HTML are, by construction, the ids the
 *      TOC links to.
 *   2. **numeric table cells** — a `<td>` whose entire content is a number gets
 *      `.tnum`, so a column of figures stops jittering (the class itself is
 *      defined in app.css).
 *   3. **table scroll containers** — every `<table>` is wrapped in
 *      `.md-table-wrap` (overflow-x), so a wide table scrolls inside the report
 *      instead of widening the page.
 *   4. **section callouts** — a heading whose text names a well-known section
 *      (`TRADE PLAN`, `DEBATE`, `RISK TRIAD`, `Sources`, a data-integrity note, or
 *      an idea heading that states its side) is tagged with one tone class
 *      (`.md-callout` + `.md-tone-*`), and a blockquote that *is* the
 *      data-integrity note is tagged the same way. Tones are the app's semantic
 *      tokens, never decoration — see `SECTION_TONES`.
 *   5. **inline semantics** — outside code, link URLs and headings: an explicitly
 *      signed value (`+4.18%`, `-1.11%`, `-1.5x`, `+$1,204`) is tinted gain/loss
 *      and set in tabular figures; a ticker (`CNQ.TO`, `BTC-USD`) becomes a muted
 *      monospace chip; a `snake_case` tool name is set in muted monospace. A
 *      pattern that is ambiguous is left byte-identical, and the visible text is
 *      never altered — only wrapped.
 *   6. **JSON code fences** — a fenced block that carries a `json` language class
 *      (or whose whole body is one JSON object/array) is pretty-printed and its
 *      `<pre>` is tagged `.md-json`, which switches it from sideways scrolling to
 *      wrapping (see `Markdown.svelte`). A report's `## TRADE PLAN` section is one
 *      unindented JSON line; this is what makes it readable. Nothing else about
 *      the block changes, and a block that does not parse is left byte-identical.
 *
 *      The class goes on the `<pre>`, and that placement is load-bearing: the
 *      overflow lives on `<pre>` (`pre { overflow-x: auto }` in `Markdown.svelte`)
 *      and the whitespace that has to become `pre-wrap` is set by
 *      `pre code { white-space: pre }`. Tagging the `<code>` — which this pass did
 *      originally — matched neither rule, so the block kept its 2,371-character
 *      lines and its scrollbar.
 *
 * Rendering is memoised on the source string: the plan page asks for the outline
 * and Markdown.svelte asks for the HTML from the same 19,000-character report,
 * and both would otherwise pay for a full parse.
 */

import { marked } from 'marked';
import DOMPurify from 'dompurify';

marked.setOptions({ gfm: true, breaks: false });

/** Headings at this level or shallower are listed in the outline. */
const MAX_OUTLINE_LEVEL = 4;

/** A heading, with whatever attributes `marked`/hand-written HTML gave it. */
const HEADING_RE = /<h([1-6])((?:\s[^>]*)?)>([\s\S]*?)<\/h\1>/gi;

/** A table cell, kept only to add `.tnum` to the ones that hold a number. */
const CELL_RE = /<td((?:\s[^>]*)?)>([\s\S]*?)<\/td>/gi;

/**
 * A fenced code block — `<pre><code …>` … `</code></pre>`.
 *
 * `marked` emits nothing between `</code>` and `</pre>`, and sanitising does not
 * change that, so the two tags are matched as one. A fence with no info string
 * has no `<code …>` attributes at all, hence the optional group.
 */
const CODE_BLOCK_RE = /<pre((?:\s[^>]*)?)><code((?:\s[^>]*)?)>([\s\S]*?)<\/code><\/pre>/gi;

/**
 * The class that marks a fence as JSON. `language-json`, `lang-json` and `json`
 * are the three shapes seen in the wild (`marked` keeps whatever info string the
 * report author wrote after the fence).
 */
const JSON_LANG_RE = /\b(?:language|lang)-json\b|\bjson\b/i;

/** The class this pass adds to the `<pre>` of a JSON fence. */
const JSON_CLASS = 'md-json';

/**
 * "Entirely a number" — the shapes a report's metrics actually take: `-1.2%`,
 * `$1,234.50`, `(3.4)`, `1.8x`, `12 bps`. Anything with prose in it is left
 * alone, because tabular figures earn nothing there.
 */
const NUMERIC_RE = /^[([]?\s*[-+]?[$€£¥]?\s*\d[\d,._\s-]*\s*(?:%|x|bps|bp)?\s*[)\]]?$/i;

/** Named entities worth decoding before a heading becomes a slug. */
const ENTITIES = {
	nbsp: ' ',
	amp: '&',
	lt: '<',
	gt: '>',
	quot: '"',
	apos: "'",
	'#39': "'",
	'#x27': "'"
};

/** The result for empty input — shared, since it is immutable in practice. */
const EMPTY = Object.freeze({ html: '', headings: Object.freeze([]) });

/** One-entry memo: `content` → render result. */
let memoSource = null;
let memoValue = null;

/**
 * The visible text of a fragment: tags dropped, entities decoded, whitespace
 * collapsed. Used for both the heading text and the numeric-cell test.
 *
 * @param {string} html
 * @returns {string}
 */
function visibleText(html) {
	return String(html)
		.replace(/<[^>]*>/g, '')
		.replace(/&([a-zA-Z#0-9]+);/g, (match, name) =>
			Object.prototype.hasOwnProperty.call(ENTITIES, name) ? ENTITIES[name] : match
		)
		.replace(/\s+/g, ' ')
		.trim();
}

/**
 * A URL-safe slug for a heading: lowercase, letters and digits kept (any script —
 * these reports quote tickers, currencies and symbols), everything else folded to
 * a single `-`. Capped so a pathological heading cannot produce a silly id.
 *
 * @param {string} text
 * @returns {string}
 */
function slugify(text) {
	return text
		.toLowerCase()
		.replace(/[^\p{L}\p{N}]+/gu, '-')
		.replace(/^-+|-+$/g, '')
		.slice(0, 64)
		.replace(/-+$/g, '');
}

/**
 * `base`, or `base-2`, `base-3`… when that id is taken. Reserves the id it
 * returns, including for headings that already carried their own.
 *
 * @param {string} base
 * @param {Set<string>} used
 * @returns {string}
 */
function uniqueId(base, used) {
	let id = base;
	let n = 2;
	while (used.has(id)) id = `${base}-${n++}`;
	used.add(id);
	return id;
}

/** Add a class to a tag's attributes, merging with one that is already there. */
function withClass(attrs, cls) {
	const found = /\sclass\s*=\s*(?:"([^"]*)"|'([^']*)')/i.exec(attrs);
	if (!found) return `${attrs} class="${cls}"`;
	const existing = (found[1] ?? found[2] ?? '').trim();
	return attrs.replace(found[0], ` class="${existing ? `${existing} ${cls}` : cls}"`);
}

/* ===================================================================== tones ==
   The semantic mapping, in one place. A tone is only ever one of the app's own
   tokens (see `src/themes.css`), and each one has to *mean* what it says:

     warn     attention — a caveat/limitation, or a section that can lose money
     primary  the actionable output (the trade plan is why the report exists)
     info     notable but neutral (the debate record)
     muted    provenance — sources, method, portfolio bookkeeping
     gain     a long idea
     loss     a short idea

   Nothing here is decorative, and no rule fires on a guess: a heading that does
   not clearly match keeps the plain heading treatment. One heading gets at most
   one tone. */

/** The full set of tone classes a callout may carry. */
const TONES = Object.freeze({
	warn: 'md-tone-warn',
	primary: 'md-tone-primary',
	info: 'md-tone-info',
	muted: 'md-tone-muted',
	gain: 'md-tone-gain',
	loss: 'md-tone-loss'
});

/** The class on every toned heading. */
const CALLOUT_CLASS = 'md-callout';

/** A blockquote that *is* the data-integrity note, not a quotation. */
const QUOTE_NOTE_RE =
	/<blockquote([^>]*)>(?=[\s\S]{0,160}?data[-\s]?integrity)/i;

/** A caveat / data-integrity note named in a heading. */
const CAVEAT_HEADING_RE = /data[-\s]?integrity|caveat|disclosure|limitation|honest gaps/i;

/**
 * A side, unambiguously stated next to a symbol: `LONG AMZN`, `SHORT BTC-USD`,
 * `Long CNQ.TO`, `Short BNS.TO`. The side word must be followed by something
 * shaped like a symbol, so prose ("a short into the SpaceX disruption") cannot
 * match — that is what "only when the side is unambiguous" costs.
 *
 * The symbol alternation is deliberately a little wider here than the inline
 * ticker pattern (a name in parentheses is allowed), because a heading is one
 * short line that has already declared itself an idea.
 */
const SIDE_SYMBOL = '(?:\\(?\\s*)?[A-Z][A-Z0-9]{1,9}(?:[-.][A-Z]{1,3}\\b)?';

/** `LONG <symbol>` / `SHORT <symbol>`. */
const SIDE_PREFIX_RE = new RegExp(`\\b(long|short)\\s+${SIDE_SYMBOL}`, 'i');

/** A side word that closes a clause: `— long, MACD`, `(long)`, `— short at 315`. */
const SIDE_TRAIL_RE = /\b(long|short)\b\s*(?=[,;:)\]—–-]|$)/i;

/**
 * The tone for a heading, or `null` for "style it as a normal heading".
 *
 * Ordered, because the vocabulary overlaps: an idea heading is matched by its
 * side first (an idea is the actionable thing, and `Trade ideas` is a *section
 * about* ideas, not a side), then the named sections.
 *
 * @param {string} text heading text, already stripped of tags and entities
 * @returns {string | null} a key of `TONES`
 */
function headingTone(text) {
	const side = SIDE_PREFIX_RE.exec(text);
	if (side) return side[1].toLowerCase() === 'short' ? 'loss' : 'gain';
	if (SIDE_TRAIL_RE.test(text)) {
		return SIDE_TRAIL_RE.exec(text)?.[1]?.toLowerCase() === 'short' ? 'loss' : 'gain';
	}
	if (CAVEAT_HEADING_RE.test(text)) return 'warn';
	if (/\btrade plan\b/i.test(text)) return 'primary';
	if (/\bdebate\b/i.test(text)) return 'info';
	if (/\brisk triad\b/i.test(text)) return 'warn';
	if (/\b(?:sources|provenance)\b/i.test(text)) return 'muted';
	return null;
}

/** The `class` value a tone adds to a heading, or `null` for none. */
function classesForTone(tone) {
	return tone ? `${CALLOUT_CLASS} ${TONES[tone]}` : null;
}

/**
 * Add a callout tone to a heading — `<h2 id="trade-plan" class="…">`.
 *
 * A heading that carried an `id` of its own is not given a second one: the class
 * is inserted *after* that id, so which attribute came first never matters.
 */
function withTone(attrs, cls) {
	const id = /\sid\s*=\s*(?:"[^"]*"|'[^']*')/i.exec(attrs);
	if (!id) return withClass(attrs, cls);
	const insert = id.index + id[0].length;
	return `${attrs.slice(0, insert)}${withClass(attrs.slice(insert), cls)}`;
}

/**
 * Mark the blockquote that *is* a data-integrity note.
 *
 * `marked` parses `> **Data-integrity note (read first).** …` as a `<blockquote>`
 * holding a whole subsection, so the class goes on the blockquote and
 * `Markdown.svelte` renders it as an amber-ruled callout. Only a blockquote that
 * names the note is touched; an ordinary quotation keeps the plain treatment.
 *
 * @param {string} html sanitised HTML
 * @returns {string}
 */
function highlightNotes(html) {
	if (!html.includes('<blockquote')) return html;
	return html.replace(QUOTE_NOTE_RE, (match, attrs = '') => {
		if (/\bmd-callout\b/i.test(attrs)) return match;
		return `<blockquote${withClass(attrs, `${CALLOUT_CLASS} ${TONES.warn}`)}>`;
	});
}

/* ============================================================ inline pass ==
   Everything below works on *text runs*: the stretches of HTML between tags. A
   run inside code or a heading is skipped whole, and a link's `href` is an
   attribute — unreachable from a text run by construction — so a transform can
   never reach inside either. Because a replacement only ever **wraps** a match in
   a `<span>`, the visible text of the report survives byte for byte. */

/** A tag; runs are what sits between these. */
const TAG_RE = /<[^>]*>/g;

/**
 * An opening tag, for the element walker. Every element counts here — a `<p>`
 * has to be *entered* even though its text is not protected, or the walker would
 * never hand the paragraph over.
 */
const ELEMENT_OPEN_RE = /^<([a-z][a-z0-9]*)(?=[\s>/])/i;

/**
 * The elements whose text is protected: fenced and inline code (`pre` covers the
 * fence) and headings (which are styled as a unit by the callout rule).
 *
 * A link is deliberately *not* here. Its `href` is unreachable from a text run —
 * a run is by construction everything except tags — so no rule can reach a URL
 * either way, and the visible text of a link is ordinary prose ("the note on
 * AAPL") that has no reason to be excluded.
 */
const SKIP_ELEMENTS = new Set(['pre', 'code', 'h1', 'h2', 'h3', 'h4', 'h5', 'h6']);

/**
 * An explicitly signed value: `+4.18%`, `-1.11%`, `+$1,204`, `-1.5x`, `−3.78%`.
 *
 * Three conditions, and each one removes a real false positive:
 *
 *   - **the sign is required**, and it has to be attached to the number (`+ 3.29%`
 *     with a space is a list separator, not a value);
 *   - a **unit** is required — a percent, a multiple, basis points, or a currency
 *     symbol. A bare signed number carries no direction: `-50` is how many
 *     numbers went unsourced in the provenance line and `-0.9` is a debate
 *     tilt, and calling either a "loss" would be a claim the number does not
 *     make. Two-valued quantities are the ones a trading report colours;
 *   - the lookbehind refuses a run glued to a word, a currency, or a dot/comma,
 *     which is what keeps `2026-10-09`, `20/50`, `SMA20/50/200`, `0-10`,
 *     `change_5d` and `above_200ma` out.
 *
 * A bare number, an unsigned percentage, an ID and a version number are left
 * exactly as written.
 */
const PLUS_VALUE_RE = /(?<![\p{L}\p{N}_$€£¥.,])[+＋](?:\$?\d[\d,]*(?:\.\d+)?(?:\s?(?:%|x|bps|bp))|\$\d[\d,]*(?:\.\d+)?)/gu;
const MINUS_VALUE_RE = /(?<![\p{L}\p{N}_$€£¥.,])[-−–](?:\$?\d[\d,]*(?:\.\d+)?(?:\s?(?:%|x|bps|bp))|\$\d[\d,]*(?:\.\d+)?)/gu;

/**
 * A ticker as these reports actually write them: `AAPL`, `BTC-USD`, `CNQ.TO`,
 * `SHIB-USD`, `DAI-USD`. Uppercase letters/digits only, at least two of them,
 * and never glued to a word (`RSI`, `+AAPL`). It is a *shape*, not a symbol
 * list — which is why `JARGON` exists below.
 */
const TICKER_RE =
	/(?<![\p{L}\p{N}_.-])[\p{Lu}][\p{Lu}\p{N}]{1,9}(?:[-.][\p{Lu}]{1,3})?(?![\p{L}\p{N}.\p{Lu}])/gu;

/**
 * Uppercase tokens that are *not* symbols but would otherwise read as one. Every
 * entry here was measured in a real report in `data_cache/axiom.db`; the list is
 * a stop-list, not an allow-list, so a symbol this misses still gets its chip —
 * it can only ever be one of these exact words.
 *
 * The stakes are low on purpose: a chip is muted monospace with no colour, so a
 * missed word is a slightly noisy cell, while a colour would be a lie.
 */
const JARGON = new Set([
	// indicators, statistics, methods
	'RSI', 'MACD', 'SMA', 'EMA', 'SMA20', 'SMA50', 'SMA200', 'HMM', 'OOS', 'PBO',
	'ATR', 'CAGR', 'DD', 'DTE', 'IV', 'OTM', 'ITM', 'VADER', 'CSP', 'LOW',
	'MED', 'HIGH', 'MEDIUM', 'LOWMED',
	// macro, market and instrument vocabulary
	'FOMC', 'GDP', 'NFP', 'EIA', 'IMF', 'JOLTS', 'VIX', 'CPI', 'PPI', 'PCE',
	'FED', 'ETF', 'IPO', 'YOY', 'MOM', 'QOQ', 'TWD', 'CAD', 'USD', 'EUR',
	'GBP', 'JPY', 'US', 'UK', 'EU', 'AI', 'CEO', 'CFO', 'SEC', 'OPEC', 'NATO',
	// publishers, sources
	'CNBC', 'BBC', 'AP', 'DJ', 'WSJ', 'FT',
	// report vocabulary that appears in caps
	'LONG', 'SHORT', 'TRADE', 'PLAN', 'DEBATE', 'RISK', 'TRIAD', 'IDEAS', 'IDEA',
	'JSON', 'HTTP', 'HTTPS', 'TV', 'MA'
]);

/**
 * A `snake_case` tool name — `market_screen`, `live_quotes`, `strategy_compare`,
 * `change_5d`. Sets in muted monospace, no colour: a tool name is a reference,
 * not a signal.
 */
const TOOL_RE = /(?<![\p{L}\p{N}_])[a-z][a-z0-9]*(?:_[a-z0-9]+)+/gu;

/** A label: short, colon-terminated, and not a whole sentence. */
const LABEL_RE = /^[^:]{2,40}:$/;

/**
 * A paragraph, matched as a whole so its content can be judged on its own.
 *
 * Paragraphs only, on purpose: the label block is the report's universe line,
 * which `marked` always emits as a `<p>`. Matching `li` as well reached *across*
 * a `<ul>`, because a tag walker is not in play here — and the one thing that
 * cannot be allowed is a match that swallows its neighbours.
 */
const BLOCK_ELEMENT_RE = /<(p)((?:\s[^>]*)?)>([\s\S]*?)<\/\1>/gi;

/**
 * Every bolded label in a block-shaped header, in order.
 *
 * The text must be *only* the label: a colon, optional space, then the closing
 * tag. `**Wed: FOMC decision**` is a list item that merely contains a colon, and
 * a header of names is not what it is. The quantifier is lazy so the colon it
 * stops at is the *first* one, not the last.
 */
const LABEL_PARTS_RE = /<(strong|b)(?:\s[^>]*)?>([^<]{2,40}?:\s*)<\/\1>/gi;

/**
 * What may follow the label in a header of names: ticker-shaped words, digits,
 * strategy names and the punctuation between them.
 *
 * The test is "no lowercase glue word", and it is **case-sensitive** for a
 * reason that is easy to get wrong: `.TO` is the Toronto suffix on `CNQ.TO`, and
 * a case-insensitive `to` turns the universe line into prose.
 *
 * A header of names carries none of these words — `AAPL, BTC-USD, CNQ.TO` /
 * `Strategy candidates: sma_cross, macd` — while a sentence needs them (`the
 * trade is justified by price action`). Listing the glue words is what keeps the
 * rule readable; and because the label's own words are excluded before the test,
 * a label that contains one of them still works.
 */
const HEADER_PROSE_RE =
	/(?:^|[^a-z])(?:the|and|is|are|was|were|be|been|by|for|from|with|that|this|these|those|it|its|as|at|in|on|of|to|not|but|or|has|have|had|will|would|can|could|should|may|might|must|than|then|when|where|which|while|because|into|over|under|after|before|against|about|also|only|just|very|more|most|much|less|least|we|our|you|your|they|their|he|she|his|her)(?![a-z])/;

/** A `**Bold**` run — matched as a whole so its closing tag comes with it. */
const BOLD_RE = /<(strong|b)((?:\s[^>]*)?)>([\s\S]*?)<\/\1>/gi;

/**
 * The first words of the labels the reports actually use: `Universe:`,
 * `Strategy candidates:`, `Verdict:`, `Execution:`, `Sentiment source:`,
 * `Prior-run figure:` …
 *
 * A *length* cap alone does not separate a field label from a short bolded
 * sentence — `**Data caveat first:**` is 18 characters — so the vocabulary is
 * checked as well. Only **bold** text goes through this test, and a miss is
 * cosmetic; the cost of being wrong the other way is a sentence rendered as if
 * it were a field name.
 */
const LABEL_START_RE =
	/^(?:universe\b|strategy\b|verdict\b|execution\b|evidence\b|sentiment\b|news\b|price\b|options?\b|backtests?\b|regime\b|risks?\b|catalysts?\b|confidence\b|priors?\b|stance\b|tilt\b|rounds?\b|bull\b|bear\b|synthesis\b|net\b|screen\b|trend\b|volatility\b|correlation\b|cross\b|failed\b|work\b|rejected\b|explicitly\b|mathematical\b|multi\b|robustness\b|honest\b|important\b|provenance\b|sources?\b|levels?\b|targets?\b|entry\b|stops?\b|sizes?\b|sizing\b|rationale\b|invalid\b|score\b|scenario\b|notes?\b|summary\b|key\b|models?\b|timing\b|signals?\b|portfolio\b|turnover\b|drawdown\b|sharpe\b|expectancy\b|macro\b|tape\b|breadth\b|liquidity\b|why\b|what\b|how\b|caveats?\b)/i;

/**
 * A bold run that is a *sentence* rather than a field name, even though it ends
 * in a colon: `**Data caveat first:**`, `**Important data caveat up front:**`,
 * `**Crypto / CAD-energy / CAD-banks in this universe:**`. A field name does not
 * contain a lowercase stop word.
 */
const LABEL_NOT_RE = /\b(?:a|an|the|of|in|on|at|is|are|was|were|this|that|these|those|was|first|up|for|to|by|with|and|or|but|not|no|my|our|its?)\b/i;

/**
 * Whether a `<strong>`/`<b>` element reads as a field label (`**Universe:**`,
 * `**Verdict:**`, `**Execution:**`).
 *
 * Three tests, each of which the reports' own labels pass and a bolded sentence
 * does not: it is a bare colon-terminated run, it starts with a word a field name
 * starts with, and it holds no lowercase stop words. A sentence that fails any
 * of them stays ordinary bold text, which is the safe direction to fail in.
 *
 * @param {string} inner text content of the element
 * @returns {boolean}
 */
function isLabel(inner) {
	if (/<\w/.test(inner)) return false; // holds markup — not a bare label
	const text = visibleText(inner);
	return (
		LABEL_RE.test(text) &&
		LABEL_START_RE.test(text) &&
		!/:\s*\d/.test(text) &&
		!LABEL_NOT_RE.test(text.slice(0, -1))
	);
}

/**
 * Whether a paragraph's *content* is a label block: it holds at least one bolded
 * label, and no prose around it.
 *
 * This is the universe/strategy header and nothing else. `**Verdict:** the trade
 * is justified by …` holds a label too, but a paragraph with a lowercase glue
 * word after its labels is a sentence, and a sentence keeps the ordinary bold
 * lead-in.
 *
 * Each label is replaced by its own length before the test, so a label's own
 * text — `Sentiment source:`, say — can never be the thing that looks like prose.
 *
 * @param {string} inner the paragraph's content, as emitted by `marked`
 * @returns {boolean}
 */
function isLabelBlock(inner) {
	const parts = new RegExp(LABEL_PARTS_RE.source, 'i');
	if (!parts.test(inner)) return false;
	const rest = inner
		.replace(LABEL_PARTS_RE, (_label, _tag, text) => `\u0000${text.length}\u0000`)
		.replace(/<[^>]*>/g, ' ');
	return !HEADER_PROSE_RE.test(rest);
}

/**
 * Add `.md-label` to a label element.
 *
 * @param {string} tag opening tag, e.g. `<strong>`
 * @param {string} inner element content, re-emitted verbatim
 * @returns {string}
 */
function labelElement(tag, inner) {
	const m = /^<(\w+)([\s\S]*?)>$/.exec(tag);
	if (!m) return tag + inner;
	return `<${m[1]}${withClass(m[2], 'md-label')}>${inner}</${m[1]}>`;
}

/**
 * Tag short `<strong>…:</strong>` field labels, and the paragraph that is made
 * of nothing but labels. No text changes; only classes are added.
 *
 * The two rules are independent on purpose. Every short colon-terminated bold
 * run gets `.md-label` — `**Verdict:**`, `**Execution:**`, `**Universe:**`.
 * `.md-label-block` is only for a `<p>` whose labels have no prose between them,
 * which is the universe/strategy header: it lets the stylesheet put the list on
 * its own line without the markdown's own structure being touched (the paragraph
 * is never split, and its text is never rewritten).
 *
 * @param {string} html sanitised HTML
 * @returns {string}
 */
function highlightLabels(html) {
	if (!html.includes('</strong>') && !html.includes('</b>')) return html;
	return html
		// Block labels first, so the paragraph is measured exactly as `marked` wrote
		// it; the inline rule below then sees the class already on and skips it.
		.replace(BLOCK_ELEMENT_RE, (whole, el, attrs = '', inner) => {
			if (!isLabelBlock(inner)) return whole;
			const body = inner.replace(
				LABEL_PARTS_RE,
				(_part, tag, text) => `<${tag} class="md-label md-label-block">${text}</${tag}>`
			);
			return `<${el}${withClass(attrs, 'md-label-block')}>${body}</${el}>`;
		})
		.replace(BOLD_RE, (part, tag, attrs = '', inner) => {
			if (/\bmd-label\b/.test(attrs)) return part; // already labelled as a block
			return isLabel(inner) ? labelElement(`<${tag}${attrs}>`, inner) : part;
		});
}

/**
 * Wrap the semantic spans in one text run, in one left-to-right pass so that a
 * later pattern can never rewrite text an earlier one produced.
 *
 * @param {string} run a text run (no tags)
 * @returns {string}
 */
function highlightedRun(run) {
	let out = '';
	let last = 0;
	let m;
	const claim = (start, end, html) => {
		if (start < last) return;
		out += run.slice(last, start) + html;
		last = end;
	};

	PLUS_VALUE_RE.lastIndex = 0;
	while ((m = PLUS_VALUE_RE.exec(run))) {
		const cls = `${CALLOUT_CLASS} ${TONES.gain} md-num tnum`;
		claim(m.index, m.index + m[0].length, `<span class="${cls}">${m[0]}</span>`);
	}
	MINUS_VALUE_RE.lastIndex = 0;
	while ((m = MINUS_VALUE_RE.exec(run))) {
		const cls = `${CALLOUT_CLASS} ${TONES.loss} md-num tnum`;
		claim(m.index, m.index + m[0].length, `<span class="${cls}">${m[0]}</span>`);
	}
	TICKER_RE.lastIndex = 0;
	while ((m = TICKER_RE.exec(run))) {
		if (JARGON.has(m[0].toUpperCase())) continue;
		claim(m.index, m.index + m[0].length, `<span class="md-ticker">${m[0]}</span>`);
	}
	TOOL_RE.lastIndex = 0;
	while ((m = TOOL_RE.exec(run))) {
		claim(m.index, m.index + m[0].length, `<span class="md-tool">${m[0]}</span>`);
	}

	return run.slice(last) === '' ? out : out + run.slice(last);
}

/**
 * The protection mechanism: walk sanitised HTML tag by tag and never let a pass
 * reach text that sits inside an element the rules forbid.
 *
 * `TAG_RE` cannot match inside an attribute value, so walking tags is enough to
 * find the text runs — a run is exactly what is left between two tags. A run is
 * handed to `transform` only while the skip stack is empty, which is what keeps
 * the inline pass out of code fences, inline code, headings and link URLs; the
 * stack is unwound only by its own closing tag, so `pre > code > text` is skipped
 * once rather than twice, and unclosed tags fail closed.
 *
 * The labels pass needs whole elements instead of runs and has its own walker
 * below, because `<strong>Universe:</strong>` is precisely the thing a text run
 * excludes.
 *
 * @param {string} html
 * @param {(run: string) => string} transform
 * @returns {string}
 */
function mapTextRuns(html, transform) {
	const re = new RegExp(TAG_RE.source, 'g');
	let out = '';
	let cursor = 0;
	/** @type {string[]} open elements whose text is off-limits */
	const skip = [];
	/** @type {RegExpExecArray | null} */
	let m;

	while ((m = re.exec(html))) {
		const run = html.slice(cursor, m.index);
		if (run) out += skip.length ? run : transform(run);

		const close = /^<\/(pre|code|h[1-6])\s*>/i.exec(m[0]);
		if (close) {
			const at = skip.lastIndexOf(close[1].toLowerCase());
			if (at !== -1) skip.length = at;
		} else {
			const open = ELEMENT_OPEN_RE.exec(m[0]);
			if (open && SKIP_ELEMENTS.has(open[1].toLowerCase())) skip.push(open[1].toLowerCase());
		}

		out += m[0];
		cursor = re.lastIndex;
	}

	return out + html.slice(cursor);
}

/**
 * Tag the inline semantics across a block of sanitised HTML, skipping code,
 * link URLs and headings.
 *
 * @param {string} html
 * @returns {string}
 */
function highlightInline(html) {
	return html ? mapTextRuns(html, highlightedRun) : html;
}

/**
 * HTML-escape text for insertion into already-sanitised markup.
 *
 * This pass runs *after* `DOMPurify`, so its output is not sanitised — escaping
 * is what keeps the pretty-printed JSON text and nothing else. Both quote styles
 * are escaped too, so the result is also safe inside an attribute if it is ever
 * reused that way.
 *
 * Exported for the JSON pass's own tests: it is the security boundary of the
 * post-sanitise stage, so it is worth being able to call directly.
 *
 * @param {string} text
 * @returns {string}
 */
export function escapeHtml(text) {
	return text
		.replace(/&/g, '&amp;')
		.replace(/</g, '&lt;')
		.replace(/>/g, '&gt;')
		.replace(/"/g, '&quot;')
		.replace(/'/g, '&#39;');
}

/**
 * The entities `marked` escapes with, and the two apostrophe spellings it can
 * also emit. Decoding is limited to these: anything else is treated as an
 * unknown entity and the whole block is refused (see `decodeEntities`).
 */
const ESCAPED_ENTITIES = {
	amp: '&',
	lt: '<',
	gt: '>',
	quot: '"',
	apos: "'",
	'#39': "'",
	'#x27': "'"
};

/**
 * Turn the text content of a code block back into the text it stands for.
 *
 * `marked` escapes `& < > " '` into entities, sanitising leaves them alone, so
 * the string in the HTML for a JSON fence reads `{&quot;ideas&quot;: …` — which
 * is not JSON. `JSON.parse` therefore has to see the decoded characters, which
 * is exactly what a browser gives the DOM for the same markup. A bare `&` cannot
 * survive in that string either (`marked` writes `&amp;`), so a leftover `&` is
 * always the start of an entity.
 *
 * Returns `null` for anything ambiguous. That matters more than it looks: an
 * unrecognised named entity (`&nbsp;`, a typo) cannot be decoded with certainty,
 * and decoding it wrongly would turn a JSON string value into a different
 * string. Refusing is the safe answer — the block is simply left as it was.
 *
 * @param {string} text
 * @returns {string | null}
 */
function decodeEntities(text) {
	if (!text.includes('&')) return text;
	const decoded = text.replace(/&([a-zA-Z#][a-zA-Z0-9]*);/g, (match, name) =>
		Object.prototype.hasOwnProperty.call(ESCAPED_ENTITIES, name) ? ESCAPED_ENTITIES[name] : match
	);
	// Any `&(name);` still standing was not one of the known escapes.
	if (/&[a-zA-Z#][a-zA-Z0-9]*;/.test(decoded)) return null;
	return decoded;
}

/**
 * Pretty-print a fenced block as JSON, or answer `null` to leave it alone.
 *
 * Detection is deliberately conservative, because mangling a report is worse
 * than leaving one block hard to read:
 *
 *   - a `json` language class is trusted to mean the author wanted JSON, but a
 *     body that then fails to parse is still left exactly as written;
 *   - without the class the text itself has to be an object or an array. A bare
 *     number, string, `true` or `null` parses as JSON but means nothing
 *     structured, and prose in a plain fence can easily be one of those.
 *
 * The text arrives still entity-escaped (that is how it sits in the HTML), so it
 * is decoded first; if that is ambiguous the block is refused. The result is
 * re-escaped on the way out, because this runs after the sanitiser.
 *
 * @param {string} text text content of the block, as it appears in the HTML
 * @param {boolean} declared the block carried a JSON language class
 * @returns {string | null} escaped, indented JSON — or `null` for "unchanged"
 */
function renderJsonBlock(text, declared) {
	if (!declared && !/^\s*[{[]/.test(text)) return null;

	const decoded = decodeEntities(text);
	if (decoded === null) return null;

	let value;
	try {
		value = JSON.parse(decoded);
	} catch {
		return null; // not JSON — leave the block byte-identical
	}
	if (value === null || typeof value !== 'object') {
		return null; // a bare scalar is not a structured block
	}

	const pretty = JSON.stringify(value, null, 2);
	const escaped = escapeHtml(pretty);
	// Prove the injected text still means what was parsed: unpacking exactly one
	// level of escaping must parse back to the same value. If it does not — a
	// report that hand-wrote `&amp;quot;`, say — the escaping is not the single
	// layer this assumes, so refuse rather than risk a value that reads as
	// something else.
	const unpacked = decodeEntities(escaped);
	if (unpacked === null) return null;
	try {
		if (JSON.stringify(JSON.parse(unpacked)) !== JSON.stringify(value)) return null;
	} catch {
		return null; // cannot happen for our own output; refuse regardless
	}
	return escaped;
}

/**
 * Assign heading ids and tones, mark numeric cells, tag labels, and pretty-print
 * JSON fences.
 *
 * Separate from `renderMarkdown` because it takes HTML that has already been
 * sanitised — that split is what makes the post-processing steps testable
 * without a DOM.
 *
 * The order matters in one place: the inline pass runs *after* the JSON fences
 * have been rewritten, and it skips `pre`/`code` whole, so a pretty-printed
 * trade plan keeps the JSON treatment and nothing else.
 *
 * @param {string} html sanitised HTML
 * @returns {{ html: string, headings: { id: string, text: string, level: number }[] }}
 */
export function decorate(html) {
	const used = new Set();
	/** @type {{ id: string, text: string, level: number }[]} */
	const headings = [];

	let out = html.replace(HEADING_RE, (match, level, attrs = '', inner) => {
		const text = visibleText(inner);
		if (!text) return match;

		// One tone per heading, decided by its own text — or none at all.
		const cls = classesForTone(headingTone(text));

		// An id the report wrote itself wins — but it still owns that name, so a
		// later generated slug cannot collide with it. A heading is never given a
		// second id attribute.
		const own = /\sid\s*=\s*(?:"([^"]*)"|'([^']*)')/i.exec(attrs);
		const lvl = Number(level);

		if (own) {
			const ownId = (own[1] ?? own[2] ?? '').trim();
			if (!ownId || used.has(ownId)) return match;
			used.add(ownId);
			if (lvl <= MAX_OUTLINE_LEVEL) headings.push({ id: ownId, text, level: lvl });
			// Keep the report's own id where it is; append the tone after it.
			return cls
				? `<h${level}${withTone(attrs, cls)}>${inner}</h${level}>`
				: match;
		}

		const id = uniqueId(slugify(text) || `section-${headings.length + 1}`, used);
		if (lvl <= MAX_OUTLINE_LEVEL) headings.push({ id, text, level: lvl });
		return `<h${level}${attrs} id="${id}"${cls ? ` class="${cls}"` : ''}>${inner}</h${level}>`;
	});

	out = out.replace(CELL_RE, (match, attrs = '', inner) => {
		if (!NUMERIC_RE.test(visibleText(inner))) return match;
		return `<td${withClass(attrs, 'tnum')}>${inner}</td>`;
	});

	out = prettyJsonBlocks(out);
	out = highlightNotes(out);
	out = highlightLabels(out);
	out = highlightInline(out);

	return { html: out, headings };
}

/**
 * Replace every JSON fenced block with an indented, escaped one and tag its
 * `<pre>` `.md-json`, so `Markdown.svelte` can wrap it instead of scrolling it.
 *
 * A block is only rewritten when `renderJsonBlock` can round-trip the value
 * losslessly; anything else — a shell transcript, an ASCII table, a `json` fence
 * holding something that is not JSON — comes back exactly as it went in.
 *
 * The class belongs on the `<pre>`: that is the element carrying
 * `overflow-x: auto`, and its `pre code` descendant rule is what sets
 * `white-space: pre`. A class on the `<code>` can only reach a rule written for
 * `<pre class="md-json">`, which is the bug this pass originally shipped.
 *
 * @param {string} html sanitised HTML, tables already wrapped
 * @returns {string}
 */
function prettyJsonBlocks(html) {
	if (!html.includes('</code></pre>')) return html;

	return html.replace(CODE_BLOCK_RE, (match, preAttrs = '', codeAttrs = '', inner) => {
		if (/\bmd-json\b/i.test(preAttrs)) return match; // already done
		const declared = JSON_LANG_RE.test(codeAttrs);
		const pretty = renderJsonBlock(inner, declared);
		if (pretty === null) return match;
		return `<pre${withClass(preAttrs, JSON_CLASS)}><code${codeAttrs}>${pretty}</code></pre>`;
	});
}

/**
 * Render a markdown report.
 *
 * @param {unknown} content
 * @returns {{ html: string, headings: { id: string, text: string, level: number }[] }}
 *   `html` is sanitised, has heading ids, and is ready for `{@html}`; `headings`
 *   is the outline, in document order.
 */
export function renderMarkdown(content) {
	const source = typeof content === 'string' ? content : content == null ? '' : String(content);
	if (!source.trim()) return EMPTY;
	if (memoSource === source && memoValue) return memoValue;

	const clean = DOMPurify.sanitize(marked.parse(source, { async: false }));
	// Both tables and their wrapper are plain HTML, so they are inserted after
	// sanitising rather than trusted out of the parser.
	const wrapped = clean
		.replace(/<table/g, '<div class="md-table-wrap"><table')
		.replace(/<\/table>/g, '</table></div>');

	memoValue = decorate(wrapped);
	memoSource = source;
	return memoValue;
}

/**
 * Word count and estimated reading time (~220 wpm) for a report header.
 *
 * Fenced and inline code, link targets and markdown punctuation are dropped
 * first: a report that is half JSON blobs would otherwise claim to be a
 * 40-minute read when the prose is five.
 *
 * @param {unknown} content
 * @returns {{ words: number, minutes: number }}
 */
export function readingStats(content) {
	const source = typeof content === 'string' ? content : '';
	const prose = source
		.replace(/```[\s\S]*?```/g, ' ')
		.replace(/~~~[\s\S]*?~~~/g, ' ')
		.replace(/`[^`\n]*`/g, ' ')
		.replace(/!?\[([^\]]*)\]\([^)]*\)/g, '$1')
		.replace(/^\s{0,3}[#>|-]+/gm, ' ')
		.replace(/[*_~]/g, ' ');
	const words = (prose.match(/[\p{L}\p{N}][\p{L}\p{N}'’.-]*/gu) || []).length;
	return { words, minutes: words ? Math.max(1, Math.round(words / 220)) : 0 };
}
