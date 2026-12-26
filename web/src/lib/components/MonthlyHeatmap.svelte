<script>
	import Chart from './Chart.svelte';
	import { fmtPct } from '$lib/format';
	import { chartTokens, tooltipDefaults, cssVar } from '$lib/chart-theme.js';

	export let data = []; // [{date:'2021-01', year, month, r}]

	/** Append an alpha channel to a 6-digit hex token. */
	function alpha(hex, a) {
		return /^#[0-9a-f]{6}$/i.test(hex) ? `${hex}${a}` : hex;
	}

	// Tokens are read when the option is built, so this re-derives on every
	// reactive update and picks up a theme change (Chart.svelte re-applies the
	// option when the dark class flips).
	$: option = buildOption(data);

	function buildOption(rows) {
		const t = chartTokens();
		const years = [...new Set(rows.map((x) => x.year))].sort();
		// ECharts heatmap: data = [[xIndex, yIndex, value]]
		const byYear = {};
		for (const item of rows) {
			if (!byYear[item.year]) byYear[item.year] = {};
			byYear[item.year][item.month] = item.r;
		}
		const xLabels = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];
		const data3 = [];
		// y = year index (0 = oldest at bottom), so we display newest on top
		const yearIdx = {};
		years.forEach((y, i) => (yearIdx[y] = i));
		for (const y of years) {
			for (let m = 1; m <= 12; m++) {
				const v = byYear[y]?.[m];
				if (v === undefined) continue;
				data3.push([m - 1, yearIdx[y], Number((v * 100).toFixed(2))]);
			}
		}
		// Diverging ramp for returns: deep loss → loss → neutral → gain → deep gain,
		// built from the semantic tokens so it follows the theme (and stays
		// colour-blind-considerate by leaning on lightness as well as hue).
		const ramp = [alpha(t.loss, '80'), t.loss, t.grid, t.gain, alpha(t.gain, '80')];
		const laneFill = ['transparent', alpha(t.grid, '55')];

		return {
			backgroundColor: 'transparent',
			tooltip: {
				position: 'top',
				...tooltipDefaults(t),
				formatter: (p) => `${years[p.value[1]]}-${xLabels[p.value[0]]}: ${(p.value[2] / 100).toFixed(1)}%`
			},
			grid: { left: 40, right: 16, top: 16, bottom: 70 },
			xAxis: {
				type: 'category',
				data: xLabels,
				splitArea: { show: true, areaStyle: { color: laneFill } },
				axisLabel: { color: t.axis, fontSize: 10 },
				axisLine: { show: false },
				axisTick: { show: false }
			},
			yAxis: {
				type: 'category',
				data: years.map(String),
				splitArea: { show: true, areaStyle: { color: laneFill } },
				axisLabel: { color: t.axis, fontSize: 10 },
				axisLine: { show: false },
				axisTick: { show: false }
			},
			visualMap: {
				min: -8,
				max: 8,
				calculable: true,
				orient: 'horizontal',
				left: 'center',
				bottom: 4,
				textStyle: { color: t.axis },
				inRange: { color: ramp }
			},
			series: [
				{
					type: 'heatmap',
					data: data3,
					label: {
						show: true,
						color: t.tooltipText,
						fontSize: 9,
						formatter: (p) => (p.value[2] == null ? '' : p.value[2].toFixed(0))
					},
					// Gaps between cells take the card colour so the grid reads as
					// separate tiles on any surface.
					itemStyle: { borderColor: cssVar('--card', '#121923'), borderWidth: 1 }
				}
			],
			media: [
				{
					query: { maxWidth: 420 },
					option: {
						grid: { left: 32, right: 8, top: 8, bottom: 56 },
						xAxis: { axisLabel: { fontSize: 9 } },
						yAxis: { axisLabel: { fontSize: 9 } },
						visualMap: { itemWidth: 12, itemHeight: 64, textStyle: { fontSize: 9 } },
						series: [{ label: { fontSize: 8 } }]
					}
				}
			]
		};
	}
</script>

<div class="heatmap-wrap">
	<Chart option={option} height="260px" />
</div>

<style>
	.heatmap-wrap {
		width: 100%;
		min-width: 0;
	}
</style>
