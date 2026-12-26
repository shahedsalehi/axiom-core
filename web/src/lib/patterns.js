// Overlay builder for pattern detections (feature #12).
// Turns the /api/patterns/{symbol} payload into ECharts series layered on top
// of a candlestick option. Matches detections to x-axis positions by DATE so
// the overlay stays correct even when the backend window is shorter than the
// chart's full history.
//
// The four colours were pasted hex values, which made this the one chart in the app
// that ignored the theme switcher: after a switch to light, support/resistance/flag
// kept the dark palette. They are read from the design tokens when the option is
// BUILT (never at module load) — the same rule chart-theme.js follows.
import { cssVar } from './chart-theme.js';

/** `#rrggbb` / `rgb(r, g, b)` -> `rgba(r, g, b, alpha)`, else the colour unchanged.
 *
 *  cssVar() normalises through a canvas, so an `oklch()` token arrives here as
 *  `#rrggbb` or `rgb(...)`; ECharts cannot parse `color-mix()` or a raw `oklch()`.
 */
function withAlpha(color, alpha) {
	const hex = /^#([0-9a-f]{6})$/i.exec(color);
	if (hex) {
		const n = parseInt(hex[1], 16);
		return `rgba(${(n >> 16) & 255}, ${(n >> 8) & 255}, ${n & 255}, ${alpha})`;
	}
	const rgb = /^rgb\(\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)\s*\)$/i.exec(color);
	if (rgb) return `rgba(${rgb[1]}, ${rgb[2]}, ${rgb[3]}, ${alpha})`;
	return color;
}

export function patternColors() {
	const primary = cssVar('--primary', '#3b82f6');
	return {
		support: cssVar('--gain', '#22c55e'),
		resistance: cssVar('--loss', '#ef4444'),
		hs: cssVar('--warn', '#f59e0b'),
		flagLine: primary,
		flag: withAlpha(primary, 0.14)
	};
}

function idxOf(dates, d) {
	if (d == null) return -1;
	const i = dates.indexOf(d);
	if (i >= 0) return i;
	// Fall back to a prefix match (backend may emit %Y-%m-%d, chart may hold
	// full ISO timestamps).
	return dates.findIndex((x) => String(x).startsWith(String(d)));
}

function trendlineSeries(tl, dates) {
	const s = idxOf(dates, tl.start_date);
	const e = idxOf(dates, tl.end_date);
	if (s < 0 || e < 0) return null;
	const colors = patternColors();
	const color = tl.kind === 'support' ? colors.support : colors.resistance;
	const last = dates.length - 1;
	const slope = tl.slope || 0;
	const endPrice = tl.start_price + slope * (last - s);
	return {
		name: `${tl.kind} trendline`,
		type: 'line',
		data: [
			[dates[s], tl.start_price],
			[dates[last], endPrice]
		],
		showSymbol: false,
		silent: true,
		z: 3,
		lineStyle: { color, width: 1.2, type: 'dashed', opacity: 0.9 }
	};
}

function hsSeries(hs, dates) {
	const ls = idxOf(dates, hs.left_shoulder?.date);
	const hd = idxOf(dates, hs.head?.date);
	const rs = idxOf(dates, hs.right_shoulder?.date);
	if (ls < 0 || hd < 0 || rs < 0) return [];
	const series = [];
	const label = hs.inverse ? 'Inverse H&S' : 'H&S';
	const colors = patternColors();
	const color = colors.hs;
	// Shoulder -> head -> shoulder path.
	series.push({
		name: `${label} ${hs.status}`,
		type: 'line',
		data: [
			[dates[ls], hs.left_shoulder.price],
			[dates[hd], hs.head.price],
			[dates[rs], hs.right_shoulder.price]
		],
		showSymbol: true,
		symbolSize: 6,
		silent: true,
		z: 4,
		itemStyle: { color },
		lineStyle: { color, width: 1.6 }
	});
	// Neckline + shaded pattern region.
	series.push({
		name: `${label} neckline`,
		type: 'line',
		data: [
			[dates[ls], hs.neckline_price],
			[dates[rs], hs.neckline_price]
		],
		showSymbol: false,
		silent: true,
		z: 2,
		lineStyle: { color, width: 1, type: 'dashed', opacity: 0.7 },
		markArea: {
			silent: true,
			itemStyle: { color: colors.flag },
			data: [[{ xAxis: dates[ls], yAxis: 'min' }, { xAxis: dates[rs], yAxis: 'max' }]]
		}
	});
	return series;
}

function flagSeries(flag, dates) {
	const s = idxOf(dates, flag.start_date);
	const e = idxOf(dates, flag.end_date);
	if (s < 0 || e < 0) return null;
	const dir = flag.direction === 'bull' ? 'Bull' : 'Bear';
	const colors = patternColors();
	return {
		name: `${dir} flag`,
		type: 'line',
		data: [],
		silent: true,
		z: 1,
		markArea: {
			silent: true,
			itemStyle: { color: colors.flag },
			data: [[{ xAxis: dates[s], yAxis: 'min' }, { xAxis: dates[e], yAxis: 'max' }]]
		}
	};
}

export function buildPatternSeries(option, patterns, dates) {
	if (!patterns || !patterns.by_tf || !Array.isArray(dates) || !dates.length) return option;
	const tf = patterns.by_tf['1d'] || Object.values(patterns.by_tf)[0];
	if (!tf) return option;

	const overlay = [];
	for (const tl of tf.trendlines || []) {
		const s = trendlineSeries(tl, dates);
		if (s) overlay.push(s);
	}
	for (const hs of tf.patterns?.head_shoulders || []) {
		overlay.push(...hsSeries(hs, dates));
	}
	for (const f of tf.patterns?.flags || []) {
		const s = flagSeries(f, dates);
		if (s) overlay.push(s);
	}
	if (!overlay.length) return option;

	return {
		...option,
		series: [...(option.series || []), ...overlay]
	};
}