/**
 * ECharts theming, driven by the design tokens in app.css + themes.css.
 *
 * The app uses shadcn's palettes, which are authored in `oklch()`. ECharts'
 * colour parser predates `oklch`, so every value read here is normalised to a
 * form ECharts understands (hex/rgb/hsl) before it reaches an option. Skipping
 * that step is how charts silently render with wrong or black colours.
 *
 * These are FUNCTIONS, not constants, on purpose: the theme and base colour can
 * change at runtime, so values must be read when an option is built. Re-render
 * the chart after a theme change (Chart.svelte does this automatically via a
 * MutationObserver on <html>).
 */

/**
 * Normalise a CSS colour to `rgb()`/`rgba()`.
 *
 * ECharts 6.1 renders an `oklch()` stroke normally but cannot resolve the same colour
 * for the *emphasis* state: hovering a line set its `stroke` to `undefined`, so the
 * line vanished and only the highlighted symbols remained. `ctx.fillStyle` does not
 * convert `oklch()` either (Chrome echoes the string back), so ask the canvas to
 * *paint* one pixel and read it. One shared canvas, created lazily, because option
 * building reads a dozen tokens at once.
 */
let colourCanvas = null;

function normalise(value) {
	if (!value || typeof document === 'undefined') return value;
	if (/^#([0-9a-f]{3,4}|[0-9a-f]{6}|[0-9a-f]{8})$/i.test(value)) return value;
	if (/^rgba?\(/i.test(value)) return value;
	try {
		if (!colourCanvas) {
			colourCanvas = document.createElement('canvas');
			colourCanvas.width = colourCanvas.height = 1;
		}
		const ctx = colourCanvas.getContext('2d', { willReadFrequently: true });
		ctx.clearRect(0, 0, 1, 1);
		ctx.fillStyle = '#010203'; // sentinel, so we can tell "unparsed" apart
		ctx.fillStyle = value;
		ctx.fillRect(0, 0, 1, 1);
		const [r, g, b, a] = ctx.getImageData(0, 0, 1, 1).data;
		if (r === 1 && g === 2 && b === 3) return value; // the browser rejected it
		return a === 255
			? `rgb(${r}, ${g}, ${b})`
			: `rgba(${r}, ${g}, ${b}, ${(a / 255).toFixed(3)})`;
	} catch {
		return value;
	}
}

/** Read a CSS custom property off <html>, normalised, with an SSR fallback. */
export function cssVar(name, fallback = '') {
	if (typeof document === 'undefined') return fallback;
	const v = getComputedStyle(document.documentElement).getPropertyValue(name);
	return normalise((v || '').trim()) || fallback;
}

/** The categorical series palette, in order. */
export function seriesColors() {
	return [1, 2, 3, 4, 5, 6].map((i) => cssVar(`--chart-${i}`, '#888888'));
}

/**
 * Semantic colours for series that mean up/down rather than "series 3".
 * These are our domain tokens, not shadcn's.
 */
export function semanticColors() {
	return {
		gain: cssVar('--gain', '#22c55e'),
		loss: cssVar('--loss', '#ef4444'),
		warn: cssVar('--warn', '#f59e0b'),
		info: cssVar('--info', '#22d3ee'),
		primary: cssVar('--primary', '#3b82f6'),
		muted: cssVar('--muted-foreground', '#7f8ea3')
	};
}

/** Everything a chart needs from the theme, in one read. */
export function chartTokens() {
	return {
		series: seriesColors(),
		...semanticColors(),
		grid: cssVar('--border', '#22303f'),
		axis: cssVar('--muted-foreground', '#7f8ea3'),
		tooltipBg: cssVar('--popover', '#10161f'),
		tooltipBorder: cssVar('--border', '#2c3d50'),
		tooltipText: cssVar('--popover-foreground', '#dbe4ee'),
		font: cssVar('--font-mono', 'monospace')
	};
}

/** Axis styling shared by every chart: no axis line, subtle dashed grid. */
export function axisDefaults(t) {
	return {
		axisLine: { show: false },
		axisTick: { show: false },
		axisLabel: { color: t.axis, fontSize: 11 },
		splitLine: { lineStyle: { color: t.grid, type: 'dashed' } }
	};
}

/** Tooltip styling shared by every chart. */
export function tooltipDefaults(t) {
	return {
		backgroundColor: t.tooltipBg,
		borderColor: t.tooltipBorder,
		borderWidth: 1,
		textStyle: { color: t.tooltipText, fontSize: 12 },
		extraCssText: 'border-radius:8px;box-shadow:0 8px 24px rgba(0,0,0,.35);'
	};
}

/**
 * A ready-made base option. Spread it and override what you need:
 *   const o = { ...baseOption(), series: [...] };
 */
export function baseOption() {
	const t = chartTokens();
	return {
		color: t.series,
		textStyle: { fontFamily: t.font },
		grid: { left: 8, right: 8, top: 16, bottom: 8, containLabel: true },
		tooltip: { trigger: 'axis', ...tooltipDefaults(t) },
		xAxis: { type: 'category', ...axisDefaults(t) },
		yAxis: { type: 'value', ...axisDefaults(t) }
	};
}
