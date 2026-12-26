<script>
	/**
	 * Markdown — the reading surface for reports (plan reports, research reports,
	 * shared reports, DAG run reports).
	 *
	 * Everything visual here comes from tokens: the shadcn palette
	 * (`--foreground`, `--muted`, `--muted-foreground`, `--border`, `--primary`,
	 * `--radius`) and `--font-mono`. There are no literal colours, and no
	 * max-width — the caller owns the measure (`max-w-[78ch]`), so the same
	 * component works in a full-width card and in a narrow comparison pane.
	 *
	 * `compact` is the pane mode (the research page renders two reports side by
	 * side): smaller type and tighter rhythm, same hierarchy.
	 *
	 * The rendering itself — sanitising, heading anchors, `.tnum` on numeric
	 * cells, table scroll wrappers, pretty-printed JSON fences with their
	 * `.md-json` class — lives in `$lib/markdown.js`, because the plan page needs
	 * the same headings (with the same ids) to build its table of contents.
	 */
	import { renderMarkdown } from '$lib/markdown.js';
	import { cn } from '$lib/utils.js';

	/** @type {{ content?: string, className?: string, compact?: boolean }} */
	let { content = '', className = '', compact = false } = $props();

	const rendered = $derived(renderMarkdown(content));
</script>

<div class={cn('markdown-body', compact && 'compact', className)}>
	{@html rendered.html}
</div>

<style>
	/* The body is injected HTML, so its element styling has to live here — `marked`
	   puts no classes on a <td> we could apply a utility to. Scoped rules on the
	   container plus :global() on the descendants, as before. */
	.markdown-body {
		font-size: 0.9375rem; /* 15px — one step up from the old 13.5px */
		line-height: 1.7;
		color: var(--foreground);
		overflow-wrap: break-word;
		tab-size: 2;
	}

	/* Start and end flush inside the card, instead of a margin on top of padding. */
	:global(.markdown-body > :first-child) {
		margin-top: 0;
	}
	:global(.markdown-body > :last-child) {
		margin-bottom: 0;
	}

	/* ---------------------------------------------------------------- headings --
	   A real hierarchy: 1.6 / 1.3 / 1.12 / 1 body-relative sizes, so a heading is
	   never mistaken for body text. `scroll-margin-top` keeps an anchored heading
	   clear of the shell's sticky header when the TOC jumps to it. */
	.markdown-body :global(h1),
	.markdown-body :global(h2),
	.markdown-body :global(h3),
	.markdown-body :global(h4),
	.markdown-body :global(h5),
	.markdown-body :global(h6) {
		color: var(--foreground);
		font-weight: 650;
		line-height: 1.3;
		letter-spacing: -0.01em;
		text-wrap: balance;
		scroll-margin-top: 6rem;
	}
	.markdown-body :global(h1) {
		font-size: 1.6em;
		margin: 2.2em 0 0.6em;
	}
	.markdown-body :global(h2) {
		font-size: 1.3em;
		margin: 2em 0 0.6em;
		padding-bottom: 0.3em;
		border-bottom: 1px solid var(--border);
	}
	.markdown-body :global(h3) {
		font-size: 1.12em;
		margin: 1.6em 0 0.5em;
	}
	.markdown-body :global(h4) {
		font-size: 1em;
		margin: 1.4em 0 0.4em;
	}
	.markdown-body :global(h5),
	.markdown-body :global(h6) {
		font-size: 0.88em;
		margin: 1.2em 0 0.4em;
		color: var(--muted-foreground);
		text-transform: uppercase;
		letter-spacing: 0.05em;
	}

	/* -------------------------------------------------------------------- text -- */
	.markdown-body :global(p) {
		margin: 0.8em 0;
		text-wrap: pretty;
	}
	.markdown-body :global(strong),
	.markdown-body :global(b) {
		font-weight: 650;
		color: var(--foreground);
	}
	.markdown-body :global(em),
	.markdown-body :global(i) {
		font-style: italic;
	}
	.markdown-body :global(small) {
		font-size: 0.85em;
		color: var(--muted-foreground);
	}

	/* ------------------------------------------------------------------- lists -- */
	.markdown-body :global(ul),
	.markdown-body :global(ol) {
		margin: 0.8em 0;
		padding-inline-start: 1.45em;
	}
	.markdown-body :global(ul) {
		list-style: disc;
	}
	.markdown-body :global(ol) {
		list-style: decimal;
	}
	.markdown-body :global(li) {
		margin: 0.3em 0;
	}
	.markdown-body :global(li > p) {
		margin: 0.35em 0;
	}
	.markdown-body :global(li::marker) {
		color: var(--muted-foreground);
	}
	.markdown-body :global(li > ul),
	.markdown-body :global(li > ol) {
		margin: 0.3em 0;
	}
	/* Task lists (GFM checkboxes) lose the bullet, which they never use. */
	.markdown-body :global(li:has(> input[type='checkbox'])) {
		list-style: none;
		margin-inline-start: -1.2em;
	}
	.markdown-body :global(input[type='checkbox']) {
		margin-inline-end: 0.45em;
		vertical-align: middle;
		accent-color: var(--primary);
	}

	/* ------------------------------------------------------------------ rules -- */
	.markdown-body :global(hr) {
		margin: 2em 0;
		border: 0;
		border-top: 1px solid var(--border);
	}

	/* ------------------------------------------------------------------ links -- */
	.markdown-body :global(a) {
		color: var(--primary);
		text-decoration: underline;
		text-decoration-thickness: 1px;
		text-underline-offset: 0.2em;
		text-decoration-color: color-mix(in oklch, var(--primary) 45%, transparent);
	}
	.markdown-body :global(a:hover) {
		text-decoration-thickness: 2px;
		text-decoration-color: var(--primary);
	}

	/* ------------------------------------------------------------- blockquote --
	   Subtle surface + left rule, the shadcn vocabulary for "quoted block". */
	.markdown-body :global(blockquote) {
		margin: 1em 0;
		padding: 0.6em 1em;
		background: var(--muted);
		border-inline-start: 3px solid var(--border);
		border-start-start-radius: calc(var(--radius) * 0.6);
		border-end-start-radius: calc(var(--radius) * 0.6);
		color: var(--muted-foreground);
	}
	.markdown-body :global(blockquote > :first-child) {
		margin-top: 0;
	}
	.markdown-body :global(blockquote > :last-child) {
		margin-bottom: 0;
	}

	/* ------------------------------------------------------------------- code -- */
	.markdown-body :global(code) {
		font-family: var(--font-mono, ui-monospace, 'Cascadia Code', Consolas, monospace);
		font-size: 0.875em;
		color: var(--foreground);
		background: var(--muted);
		border: 1px solid var(--border);
		border-radius: calc(var(--radius) * 0.35);
		padding: 0.1em 0.35em;
	}
	.markdown-body :global(pre) {
		margin: 1em 0;
		padding: 0.85em 1em;
		background: var(--muted);
		border: 1px solid var(--border);
		border-radius: calc(var(--radius) * 0.6);
		font-size: 0.87em;
		line-height: 1.55;
		/* A wide fence scrolls inside the block — it must never widen the page. */
		overflow-x: auto;
		max-width: 100%;
	}
	.markdown-body :global(pre code) {
		background: none;
		border: 0;
		border-radius: 0;
		padding: 0;
		font-size: 1em;
		color: var(--foreground);
		white-space: pre;
		overflow-wrap: normal;
	}

	/* -------------------------------------------------------------- JSON fence --
	   `$lib/markdown.js` pretty-prints a fenced JSON block and tags the **`<pre>`**
	   `.md-json` (not the `<code>` — the class has to land on the element that
	   owns the overflow). It is the one fence that must *wrap*: an indented object
	   has a natural width no terminal window ever gave it, and a long `rationale`
	   string would otherwise push the whole report sideways. So the scroll is
	   turned off, the whitespace is kept as written, and a long token — a URL
	   inside a string value — breaks rather than overflowing. Every other fence
	   keeps `pre` / `overflow-x: auto`; a wide log line or ASCII table should
	   still scroll.

	   `overflow-x: visible` is only legal here because the base `pre` rule sets no
	   `overflow-y`, so it stays `visible`: when one axis is `visible` and the other
	   is not, the browser computes `overflow-x` back to `auto`. Nothing may add an
	   `overflow-y` to `pre` without breaking this.

	   The left hairline in `--primary` is the whole distinction: a structured
	   block reads as structured, a shell transcript does not. No colour is
	   literal, and the tint is the existing `--muted` shifted by 18% toward
	   transparent, so it follows the palette in both themes. */
	.markdown-body :global(pre.md-json) {
		overflow-x: visible;
		background: color-mix(in oklch, var(--primary) 18%, transparent);
		border-inline-start: 3px solid var(--primary);
	}
	.markdown-body :global(pre.md-json code) {
		white-space: pre-wrap;
		overflow-wrap: anywhere;
		word-break: break-word;
	}

	/* -------------------------------------------------------------- callouts --
	   A heading that names a well-known section carries one tone class from
	   `$lib/markdown.js` (`.md-callout` + `.md-tone-*`); a blockquote that *is* the
	   data-integrity note is toned the same way. The tone is the app's semantic
	   vocabulary — warn is attention, primary is the actionable output, info is
	   notable-but-neutral, gain/loss are the two sides of an idea — and it is
	   carried on `--tone` so one rule covers every tone and nothing is restated.

	   Colour is never the only signal, which is why the rule is a 3px solid bar:
	   it survives a colour-blind reader, a monochrome print and a forced-colours
	   mode, and the heading's own words say what the section is. The text stays
	   `--foreground` on purpose — a heading tinted gain-green would be a claim
	   the words do not make. */
	.markdown-body :global(.md-callout) {
		--tone: var(--border);
	}
	.markdown-body :global(.md-tone-warn) {
		--tone: var(--warn);
	}
	.markdown-body :global(.md-tone-primary) {
		--tone: var(--primary);
	}
	.markdown-body :global(.md-tone-info) {
		--tone: var(--info);
	}
	.markdown-body :global(.md-tone-muted) {
		--tone: var(--muted-foreground);
	}
	.markdown-body :global(.md-tone-gain) {
		--tone: var(--gain);
	}
	.markdown-body :global(.md-tone-loss) {
		--tone: var(--loss);
	}

	.markdown-body :global(h1.md-callout),
	.markdown-body :global(h2.md-callout),
	.markdown-body :global(h3.md-callout),
	.markdown-body :global(h4.md-callout),
	.markdown-body :global(h5.md-callout),
	.markdown-body :global(h6.md-callout) {
		padding: 0.35em 0.7em;
		margin-inline: -0.7em;
		border-inline-start: 3px solid var(--tone);
		border-start-start-radius: calc(var(--radius) * 0.4);
		border-start-end-radius: calc(var(--radius) * 0.4);
		background: color-mix(in oklch, var(--tone) 8%, transparent);
	}
	.markdown-body :global(h2.md-callout) {
		padding-bottom: 0.3em;
		border-bottom-color: var(--border);
	}

	.markdown-body :global(blockquote.md-callout) {
		background: color-mix(in oklch, var(--tone) 8%, var(--muted));
		border-inline-start: 3px solid var(--tone);
	}

	/* ------------------------------------------------- inline semantics --
	   Set by `$lib/markdown.js`. No literal colour anywhere: the value colours are
	   the gain/loss tones (and keep their sign, so the meaning survives without
	   colour), and the ticker and tool marks are deliberately *monochrome* — a
	   paragraph can hold thirty tickers, and thirty colours would be noise. */
	.markdown-body :global(.md-num) {
		font-variant-numeric: tabular-nums;
		font-feature-settings: 'tnum';
	}

	.markdown-body :global(.md-ticker) {
		font-family: var(--font-mono, ui-monospace, 'Cascadia Code', Consolas, monospace);
		font-size: 0.875em;
		background: var(--muted);
		border: 1px solid var(--border);
		border-radius: calc(var(--radius) * 0.35);
		padding: 0.05em 0.3em;
		white-space: nowrap;
	}

	.markdown-body :global(.md-tool) {
		font-family: var(--font-mono, ui-monospace, 'Cascadia Code', Consolas, monospace);
		font-size: 0.9em;
		color: var(--muted-foreground);
	}

	/* A field label (`**Verdict:**`, `**Universe:**`). Muted, and *not* shrunk:
	   the report's own bold weight is what makes it read as a label. */
	.markdown-body :global(.md-label) {
		color: var(--muted-foreground);
	}
	/* The universe/strategy header: its list starts on the next line, so the
	   header reads as a header. The paragraph itself is never split — this is a
	   line break inside one `<p>`, which is why the markdown stays intact. */
	.markdown-body :global(.md-label-block)::after {
		content: '\A';
		white-space: pre-line;
	}

	/* ----------------------------------------------------------------- tables --
	   Wrapped in a scroll container by $lib/markdown.js, so a wide table scrolls
	   rather than forcing the whole report sideways. */
	.markdown-body :global(.md-table-wrap) {
		margin: 1em 0;
		max-width: 100%;
		overflow-x: auto;
		border: 1px solid var(--border);
		border-radius: calc(var(--radius) * 0.6);
		-webkit-overflow-scrolling: touch;
	}
	.markdown-body :global(.md-table-wrap > table) {
		margin: 0;
	}
	.markdown-body :global(table) {
		width: 100%;
		min-width: max-content;
		border-collapse: collapse;
		font-size: 0.92em;
	}
	.markdown-body :global(th),
	.markdown-body :global(td) {
		padding: 0.45em 0.7em;
		text-align: start;
		border-top: 1px solid var(--border);
	}
	.markdown-body :global(thead th) {
		border-top: 0;
		background: var(--muted);
		color: var(--foreground);
		font-weight: 600;
		white-space: nowrap;
	}
	.markdown-body :global(tbody tr:first-child > td) {
		border-top: 0;
	}
	/* Numeric cells carry `.tnum` (from $lib/markdown.js) for tabular figures;
	   markdown's own `---:` alignment still decides where they sit. */
	.markdown-body :global(td.tnum) {
		white-space: nowrap;
	}

	/* ----------------------------------------------------------------- images -- */
	.markdown-body :global(img) {
		display: block;
		max-width: 100%;
		height: auto;
		margin: 1em 0;
		border: 1px solid var(--border);
		border-radius: calc(var(--radius) * 0.6);
	}
	.markdown-body :global(a > img) {
		margin: 0;
	}

	/* ----------------------------------------------------------------- compact --
	   The side-by-side comparison panes: same hierarchy, one step down. */
	.markdown-body.compact {
		font-size: 0.8125rem; /* 13px */
		line-height: 1.6;
	}
	.markdown-body.compact :global(h1) {
		font-size: 1.35em;
		margin-top: 1.4em;
	}
	.markdown-body.compact :global(h2) {
		font-size: 1.2em;
		margin-top: 1.4em;
	}
	.markdown-body.compact :global(h3) {
		font-size: 1.08em;
		margin-top: 1.2em;
	}
	.markdown-body.compact :global(h4) {
		margin-top: 1.1em;
	}
	.markdown-body.compact :global(p),
	.markdown-body.compact :global(ul),
	.markdown-body.compact :global(ol) {
		margin: 0.5em 0;
	}
	.markdown-body.compact :global(pre) {
		font-size: 0.95em;
		padding: 0.7em 0.8em;
	}
	.markdown-body.compact :global(table) {
		font-size: 1em;
	}
	.markdown-body.compact :global(th),
	.markdown-body.compact :global(td) {
		padding: 0.35em 0.55em;
	}
</style>
