<script>
	/**
	 * Scenario Lab — the interactive front end of the economy sandbox.
	 *
	 * The simulator's value is not a single forecast; it is the shape of the distribution after a
	 * named shock. This page makes that shape visible: a library of stylised episodes, a shock
	 * editor, a fan chart over the whole horizon, a day scrubber, and a sector heatmap. Every
	 * number is model output and the page says so.
	 */
	import { onMount } from 'svelte';
	import { goto } from '$app/navigation';
	import { api } from '$lib/api';
	import PageHeader from '$lib/components/app/page-header.svelte';
	import SectionCard from '$lib/components/app/section-card.svelte';
	import StatCard from '$lib/components/app/stat-card.svelte';
	import StatusBadge from '$lib/components/app/status-badge.svelte';
	import EmptyState from '$lib/components/app/empty-state.svelte';
	import Chart from '$lib/components/Chart.svelte';
	import { Button } from '$lib/components/ui/button/index.js';
	import { Label } from '$lib/components/ui/label/index.js';
	import { Input } from '$lib/components/ui/input/index.js';
	import { Select } from '$lib/components/ui/select/index.js';
	import { Slider } from '$lib/components/ui/slider/index.js';
	import { baseOption, cssVar } from '$lib/chart-theme.js';
	import { fmtNum } from '$lib/format';

	const SHOCK_TYPES = [
		{ value: 'absolute_delta_bps', label: 'bps delta — rates & spreads (200 = +200bp)' },
		{ value: 'percentage_change', label: '% change — prices & levels' },
		{ value: 'override_value', label: 'override — set the level' }
	];

	const VARIABLES = [
		{ value: 'policy_rate_us', label: 'US policy rate', unit: '%' },
		{ value: 'cpi_core_us', label: 'US core CPI', unit: '%' },
		{ value: 'cpi_headline_us', label: 'US headline CPI', unit: '%' },
		{ value: 'output_gap_us', label: 'US output gap', unit: 'pp' },
		{ value: 'output_gap_ca', label: 'Canada output gap', unit: 'pp' },
		{ value: 'unemployment_us', label: 'US unemployment', unit: '%' },
		{ value: 'hy_spread_us', label: 'US HY spread', unit: 'bp' },
		{ value: 'spread_10y2y_us', label: '10y–2y spread', unit: 'pp' },
		{ value: 'wti', label: 'WTI crude', unit: '$' },
		{ value: 'usd_cad', label: 'USD/CAD', unit: '' },
		{ value: 'vix', label: 'VIX', unit: '' },
		{ value: 'blocks.banking.US.credit_growth_yoy', label: 'Bank credit growth', unit: '%' },
		{ value: 'blocks.expectations.US.inflation_expectations', label: 'Inflation expectations', unit: '%' },
		{ value: 'blocks.fiscal.US.debt_pct_gdp', label: 'Federal debt / GDP', unit: '%' },
		{ value: 'blocks.climate.GLOBAL.carbon_price', label: 'Carbon price', unit: '$' }
	];

	const DAY_STATS = [
		{ key: 'policy_rate_us', label: 'Policy rate', unit: '%' },
		{ key: 'cpi_core_us', label: 'Core CPI', unit: '%' },
		{ key: 'output_gap_us', label: 'Output gap', unit: 'pp' },
		{ key: 'hy_spread_us', label: 'HY spread', unit: 'bp' }
	];

	const SENS_METRICS = [
		{ value: 'output_gap_us', label: 'US output gap' },
		{ value: 'cpi_core_us', label: 'US core CPI' },
		{ value: 'hy_spread_us', label: 'US HY spread' },
		{ value: 'policy_rate_us', label: 'US policy rate' },
		{ value: 'unemployment_us', label: 'US unemployment' }
	];

	const SENS_MODES = [
		{ value: 'shocks', label: 'Shock magnitudes' },
		{ value: 'structural', label: 'Structural coefficients' }
	];

	let library = $state([]);
	let targets = $state(null);
	let network = $state(null);
	let loading = $state(true);
	let busy = $state(false);
	let error = $state('');
	let category = $state('All');
	let selectedId = $state('');
	let selectedName = $state('');
	let shocks = $state([]);
	let horizon = $state(30);
	let paths = $state(200);
	let seed = $state(0);
	let result = $state(null);
	let variable = $state('policy_rate_us');
	let day = $state(1);
	let validation = $state(null);
	let estimation = $state(null);
	let sensitivity = $state(null);
	let sensMetric = $state('output_gap_us');
	let sensMode = $state('shocks');
	let outlook = $state(null);
	let extraBusy = $state('');
	let econState = $state(null);

	const targetOptions = $derived(
		['bloc', 'market', 'sector', 'block'].flatMap((scope) =>
			((targets?.targets || {})[scope] || []).map((t) => ({
				value: t.target,
				label: `${t.target} — ${t.label}`
			}))
		)
	);

	const categories = $derived([
		'All',
		...Array.from(new Set((library || []).map((s) => s.category))).sort()
	]);
	const shown = $derived(
		category === 'All' ? library : library.filter((s) => s.category === category)
	);

	onMount(async () => {
		try {
			const [lib, t, net] = await Promise.all([
				api.econ.library(),
				api.econ.targets(),
				api.econ.network()
			]);
			library = lib.scenarios || [];
			targets = t;
			network = net;
			if (library.length) {
				loadScenario(library[0]);
				// Show the shape immediately instead of an empty page. This preview is not
				// persisted; an explicit Run is what records a fork.
				void runScenario(library[0].name, library[0].shocks, library[0].horizon_days, false);
			} else {
				shocks = [
					{
						target_variable: 'US.policy_rate',
						shock_type: 'absolute_delta_bps',
						magnitude: 200,
						onset_day: 0,
						decay_half_life_days: 0,
						label: ''
					}
				];
			}
			// The validation scorecard is a few hundred milliseconds of simulation; load it in the
			// background so the page never blocks on it.
			void api.econ
				.validation()
				.then((v) => (validation = v))
				.catch(() => (validation = null));
			void api.econ
				.estimation()
				.then((v) => (estimation = v))
				.catch(() => (estimation = null));
			void api.econ
				.state('summary')
				.then((s) => (econState = s))
				.catch(() => (econState = null));
		} catch (e) {
			error = e.message;
		} finally {
			loading = false;
		}
	});

	function loadScenario(spec) {
		selectedId = spec.id;
		selectedName = spec.name;
		horizon = spec.horizon_days || 30;
		shocks = (spec.shocks || []).map((s) => ({
			target_variable: s.target_variable,
			shock_type: s.shock_type,
			magnitude: s.magnitude,
			onset_day: s.onset_day ?? 0,
			decay_half_life_days: s.decay_half_life_days ?? 0,
			label: s.label || ''
		}));
		result = null;
		day = 1;
	}

	function addShock() {
		shocks = [
			...shocks,
			{
				target_variable: 'markets.wti_crude_usd',
				shock_type: 'percentage_change',
				magnitude: 10,
				onset_day: 0,
				decay_half_life_days: 0,
				label: ''
			}
		];
	}

	function removeShock(index) {
		shocks = shocks.filter((_, i) => i !== index);
	}

	async function runScenario(
		name = selectedName || selectedId || 'interactive',
		shockList = shocks,
		h = horizon,
		persist = true
	) {
		busy = true;
		error = '';
		try {
			const payload = {
				scenario_name: name,
				horizon_days: Math.max(1, Math.min(252, Math.round(h))),
				monte_carlo_paths: Math.max(1, Math.min(1000, Math.round(paths))),
				seed: Math.round(seed),
				shocks: shockList.map((s) => ({
					target_variable: s.target_variable,
					shock_type: s.shock_type,
					magnitude: Number(s.magnitude),
					onset_day: Math.max(0, Math.round(Number(s.onset_day) || 0)),
					decay_half_life_days: Math.max(0, Math.round(Number(s.decay_half_life_days) || 0)),
					label: s.label || ''
				})),
				include_paths: false,
				persist
			};
			result = await api.econ.scenario(payload);
			day = result.horizon_days;
			if (!result.series?.[variable]) variable = 'policy_rate_us';
		} catch (e) {
			error = e.message;
		} finally {
			busy = false;
		}
	}

	async function runLibrary(spec) {
		loadScenario(spec);
		await runScenario(spec.name, spec.shocks, spec.horizon_days);
	}

	async function runSensitivity() {
		extraBusy = 'sensitivity';
		error = '';
		try {
			sensitivity = await api.econ.sensitivity({
				shocks: shocks.map((s) => ({
					target_variable: s.target_variable,
					shock_type: s.shock_type,
					magnitude: Number(s.magnitude),
					onset_day: Math.max(0, Math.round(Number(s.onset_day) || 0)),
					decay_half_life_days: Math.max(0, Math.round(Number(s.decay_half_life_days) || 0)),
					label: s.label || ''
				})),
				horizon_days: Math.max(1, Math.min(60, Math.round(horizon))),
				monte_carlo_paths: 30,
				seed: Math.round(seed),
				metric: sensMetric,
				mode: sensMode
			});
		} catch (e) {
			error = e.message;
		} finally {
			extraBusy = '';
		}
	}

	async function runOutlook() {
		extraBusy = 'outlook';
		error = '';
		try {
			outlook = await api.econ.outlook({
				ids: library.map((s) => s.id),
				horizon_days: 20,
				monte_carlo_paths: 8,
				seed: Math.round(seed)
			});
		} catch (e) {
			error = e.message;
		} finally {
			extraBusy = '';
		}
	}

	async function refreshEstimation() {
		extraBusy = 'estimation';
		error = '';
		try {
			estimation = await api.econ.estimation(true);
		} catch (e) {
			error = e.message;
		} finally {
			extraBusy = '';
		}
	}

	function series(name, baseline = false) {
		const map = baseline ? result?.baseline_series : result?.series;
		return map?.[name] || {};
	}

	function valueAt(name, index, baseline = false) {
		const q = series(name, baseline).p50;
		return q && q.length ? q[Math.max(0, Math.min(index, q.length - 1))] : null;
	}

	function dayValue(name, baseline = false) {
		return valueAt(name, day - 1, baseline);
	}

	function deltaAt(name, baseline = false) {
		const a = dayValue(name);
		const b = dayValue(name, true);
		if (a == null || b == null) return null;
		return a - b;
	}

	function fmtValue(value, unit = '') {
		if (value == null || Number.isNaN(value)) return '—';
		if (unit === 'bp') return `${fmtNum(value, 0)} bp`;
		if (unit === '$') return `$${fmtNum(value, 2)}`;
		if (unit === '%') return `${fmtNum(value, 2)}%`;
		return `${fmtNum(value, 2)}`;
	}

	function signed(value, unit = '') {
		if (value == null) return '—';
		const sign = value > 0 ? '+' : '';
		if (unit === 'bp') return `${sign}${fmtNum(value, 0)} bp`;
		if (unit === '%' || unit === 'pp') return `${sign}${fmtNum(value, 2)} pp`;
		return `${sign}${fmtNum(value, 2)}`;
	}

	const fanOption = $derived.by(() => {
		if (!result?.series?.[variable]) return {};
		const s = series(variable);
		const b = series(variable, true);
		const labels = (s.p50 || []).map((_, i) => `D${i + 1}`);
		const p05 = s.p05 || [];
		const p25 = s.p25 || [];
		const p50 = s.p50 || [];
		const p75 = s.p75 || [];
		const p95 = s.p95 || [];
		const b50 = b.p50 || [];
		const medianColor = cssVar('--chart-1', '#3b82f6');
		const bandColor = cssVar('--chart-2', '#93c5fd');
		const baselineColor = cssVar('--muted-foreground', '#94a3b8');
		const axis = baseOption();
		return {
			...axis,
			grid: { left: 8, right: 14, top: 34, bottom: 8, containLabel: true },
			legend: {
				top: 0,
				right: 0,
				data: ['Median', 'No-shock baseline'],
				textStyle: { color: cssVar('--muted-foreground', '#94a3b8') }
			},
			xAxis: { ...axis.xAxis, data: labels },
			yAxis: { ...axis.yAxis, scale: true },
			tooltip: {
				trigger: 'axis',
				formatter: (params) => {
					const i = params?.[0]?.dataIndex;
					if (i == null) return '';
					return [
						`<b>Day ${i + 1}</b>`,
						`Median: ${fmtNum(p50[i], 2)}`,
						`5–95%: ${fmtNum(p05[i], 2)} – ${fmtNum(p95[i], 2)}`,
						`25–75%: ${fmtNum(p25[i], 2)} – ${fmtNum(p75[i], 2)}`,
						b50.length ? `No-shock median: ${fmtNum(b50[i], 2)}` : ''
					]
						.filter(Boolean)
						.join('<br/>');
				}
			},
			series: [
				{
					name: 'p05',
					type: 'line',
					stack: 'fan',
					data: p05,
					symbol: 'none',
					silent: true,
					lineStyle: { opacity: 0 },
					areaStyle: { opacity: 0 }
				},
				{
					name: '5–25%',
					type: 'line',
					stack: 'fan',
					data: p25.map((v, i) => v - p05[i]),
					symbol: 'none',
					silent: true,
					lineStyle: { opacity: 0 },
					areaStyle: { color: bandColor, opacity: 0.12 }
				},
				{
					name: '25–75%',
					type: 'line',
					stack: 'fan',
					data: p75.map((v, i) => v - p25[i]),
					symbol: 'none',
					silent: true,
					lineStyle: { opacity: 0 },
					areaStyle: { color: bandColor, opacity: 0.22 }
				},
				{
					name: '75–95%',
					type: 'line',
					stack: 'fan',
					data: p95.map((v, i) => v - p75[i]),
					symbol: 'none',
					silent: true,
					lineStyle: { opacity: 0 },
					areaStyle: { color: bandColor, opacity: 0.12 }
				},
				{
					name: 'Median',
					type: 'line',
					data: p50,
					symbol: 'none',
					smooth: false,
					lineStyle: { color: medianColor, width: 2.4 }
				},
				...(b50.length
					? [
							{
								name: 'No-shock baseline',
								type: 'line',
								data: b50,
								symbol: 'none',
								lineStyle: { color: baselineColor, width: 1.4, type: 'dashed' }
							}
						]
					: [])
			]
		};
	});

	const heatOption = $derived.by(() => {
		const sectors = Object.keys(result?.series?.sector_price_index_p50 || {});
		if (!sectors.length) return {};
		const seriesData = result.series.sector_price_index_p50;
		const labels = (seriesData[sectors[0]] || []).map((_, i) => `D${i + 1}`);
		const base = result.baseline_sector_prices || {};
		const cells = [];
		let maxAbs = 2;
		for (let d = 0; d < labels.length; d += 1) {
			for (let s = 0; s < sectors.length; s += 1) {
				const start = Number(base[sectors[s]] || 100);
				const v = Number(seriesData[sectors[s]]?.[d] ?? start);
				const pct = (v / start - 1) * 100;
				maxAbs = Math.max(maxAbs, Math.abs(pct));
				cells.push([d, s, Number(pct.toFixed(2))]);
			}
		}
		maxAbs = Math.ceil(maxAbs / 5) * 5;
		const axis = baseOption();
		return {
			...axis,
			grid: { left: 8, right: 44, top: 10, bottom: 8, containLabel: true },
			tooltip: {
				formatter: (p) =>
					`${sectors[p.value[1]]} · day ${p.value[0] + 1}: <b>${p.value[2] > 0 ? '+' : ''}${p.value[2]}%</b>`
			},
			xAxis: {
				...axis.xAxis,
				data: labels,
				axisLabel: { ...(axis.xAxis?.axisLabel || {}), interval: Math.max(0, Math.ceil(labels.length / 8)) }
			},
			yAxis: { ...axis.yAxis, type: 'category', data: sectors },
			visualMap: {
				min: -maxAbs,
				max: maxAbs,
				calculable: true,
				orient: 'vertical',
				right: 0,
				top: 'middle',
				itemWidth: 10,
				itemHeight: 110,
				textStyle: { color: cssVar('--muted-foreground', '#94a3b8') },
				inRange: {
					color: [
						cssVar('--loss', '#ef4444'),
						cssVar('--muted', '#334155'),
						cssVar('--gain', '#22c55e')
					]
				}
			},
			series: [
				{
					type: 'heatmap',
					data: cells,
					progressive: 2000,
					itemStyle: { borderColor: cssVar('--background', '#0a0e14'), borderWidth: 0.4 }
				}
			]
		};
	});

	const sectorRows = $derived(
		Object.entries(result?.divergence?.sector_price_index_change_pct || {})
			.map(([name, value]) => ({ name, value: Number(value) }))
			.sort((a, b) => b.value - a.value)
	);

	const blockCards = $derived([
		{
			label: 'Bank credit',
			value: fmtValue(dayValue('blocks.banking.US.credit_growth_yoy'), '%'),
			detail: `standards ${fmtValue(dayValue('blocks.banking.US.lending_standards'), '')} · capital ${fmtValue(dayValue('blocks.banking.US.capital_ratio'), '%')}`
		},
		{
			label: 'Housing',
			value: fmtValue(dayValue('blocks.housing.US.price_index'), ''),
			detail: `mortgage ${fmtValue(dayValue('blocks.housing.US.mortgage_rate'), '%')} · growth ${fmtValue(dayValue('blocks.housing.US.price_growth_yoy'), '%')}`
		},
		{
			label: 'Federal debt',
			value: fmtValue(dayValue('blocks.fiscal.US.debt_pct_gdp'), '%'),
			detail: `deficit ${fmtValue(dayValue('blocks.fiscal.US.primary_deficit'), '%')} · impulse ${signed(dayValue('blocks.fiscal.US.fiscal_impulse'), 'pp')}`
		},
		{
			label: 'Inflation expectations',
			value: fmtValue(dayValue('blocks.expectations.US.inflation_expectations'), '%'),
			detail: `credibility ${fmtNum(dayValue('blocks.expectations.US.credibility'), 2)}`
		},
		{
			label: 'External',
			value: fmtValue(dayValue('blocks.external.US.net_exports_pct_gdp'), '%'),
			detail: `terms ${fmtValue(dayValue('blocks.external.US.terms_of_trade'), '')} · partners ${fmtValue(dayValue('blocks.external.US.partner_growth'), '%')}`
		},
		{
			label: 'Climate',
			value: `$${fmtNum(dayValue('blocks.climate.GLOBAL.carbon_price'), 0)}`,
			detail: `renewables ${fmtNum((dayValue('blocks.climate.GLOBAL.renewable_share') || 0) * 100, 1)}% · cost ${fmtValue(dayValue('blocks.climate.GLOBAL.carbon_cost_pct'), '%')}`
		},
		{
			label: 'Small firms',
			value: fmtValue(dayValue('blocks.firms.GLOBAL.small_credit_access'), ''),
			detail: `margin ${fmtValue(dayValue('blocks.firms.GLOBAL.small_margin'), '%')} · large ${fmtValue(dayValue('blocks.firms.GLOBAL.large_margin'), '%')}`
		}
	]);

	const tornadoOption = $derived.by(() => {
		const rows = sensitivity?.rows || [];
		if (!rows.length) return {};
		const base = Number(sensitivity.base || 0);
		const names = rows.map((r) => (r.label.length > 30 ? `${r.label.slice(0, 29)}…` : r.label));
		const axis = baseOption();
		return {
			...axis,
			grid: { left: 190, right: 24, top: 30, bottom: 8, containLabel: true },
			legend: { top: 0, right: 0, data: ['0.5× shock', '1.5× shock'], textStyle: { color: cssVar('--muted-foreground', '#94a3b8') } },
			xAxis: { ...axis.xAxis, type: 'value', name: sensitivity.metric, nameLocation: 'middle', nameGap: 24 },
			yAxis: { ...axis.yAxis, type: 'category', data: names },
			tooltip: {
				trigger: 'axis',
				formatter: (params) => {
					const i = params?.[0]?.dataIndex;
					if (i == null || !rows[i]) return '';
					const r = rows[i];
					return `<b>${r.label}</b><br/>base ${fmtNum(base, 2)}<br/>0.5× ${fmtNum(r.low, 2)}<br/>1.5× ${fmtNum(r.high, 2)}<br/>swing ${fmtNum(r.swing, 2)}`;
				}
			},
			series: [
				{
					name: '0.5× shock',
					type: 'bar',
					data: rows.map((r) => Number((r.low - base).toFixed(4))),
					itemStyle: { color: cssVar('--loss', '#ef4444') },
					markLine: {
						silent: true,
						symbol: 'none',
						data: [{ xAxis: 0 }],
						lineStyle: { color: cssVar('--border', '#334155'), type: 'dashed' }
					}
				},
				{
					name: '1.5× shock',
					type: 'bar',
					data: rows.map((r) => Number((r.high - base).toFixed(4))),
					itemStyle: { color: cssVar('--gain', '#22c55e') }
				}
			]
		};
	});

	const networkOption = $derived.by(() => {
		if (!network?.nodes?.length) return {};
		const changes = result?.divergence?.sector_price_index_change_pct || {};
		const gain = cssVar('--gain', '#22c55e');
		const loss = cssVar('--loss', '#ef4444');
		const neutral = cssVar('--chart-1', '#3b82f6');
		const border = cssVar('--border', '#334155');
		const text = cssVar('--foreground', '#e2e8f0');
		const muted = cssVar('--muted-foreground', '#94a3b8');
		const maxWeight = Math.max(...network.links.map((l) => Number(l.value || 0)), 0.001);
		const nodes = network.nodes.map((n) => {
			const change = Number(changes[n.name] ?? 0);
			return {
				name: n.name,
				value: n.total_requirements,
				symbolSize: 16 + 30 * Math.min(1, Number(n.total_requirements || 0) / 3),
				itemStyle: {
					color: change > 0.05 ? gain : change < -0.05 ? loss : neutral,
					borderColor: border,
					borderWidth: 1,
					opacity: 0.92
				}
			};
		});
		const links = network.links.map((l) => {
			const w = Number(l.value || 0) / maxWeight;
			return {
				source: l.source,
				target: l.target,
				value: l.value,
				lineStyle: { width: 0.5 + 3 * w, opacity: 0.18 + 0.5 * w, curveness: 0.08 }
			};
		});
		return {
			backgroundColor: 'transparent',
			textStyle: { fontFamily: cssVar('--font-sans', 'sans-serif'), color: text },
			tooltip: {
				formatter: (p) => {
					if (p.dataType === 'edge') {
						return `${p.data.source} → ${p.data.target}<br/>direct requirement ${fmtNum(p.data.value * 100, 2)}%`;
					}
					const change = Number(changes[p.data.name] ?? 0);
					return `<b>${p.data.name}</b><br/>total requirement weight ${fmtNum(p.data.value, 3)}<br/>scenario median ${change > 0 ? '+' : ''}${fmtNum(change, 2)}%`;
				}
			},
			series: [
				{
					type: 'graph',
					layout: 'force',
					roam: true,
					draggable: true,
					symbol: 'circle',
					data: nodes,
					links,
					label: {
						show: true,
						position: 'right',
						color: text,
						fontSize: 10
					},
					labelLayout: { hideOverlap: true },
					emphasis: { focus: 'adjacency', lineStyle: { width: 3, opacity: 0.9 } },
					force: { repulsion: 210, edgeLength: [40, 130], gravity: 0.08 },
					lineStyle: { color: 'source', opacity: 0.3 }
				}
			],
			graphic: [
				{
					type: 'text',
					left: 8,
					bottom: 4,
					style: {
						text: 'node colour = median sector move in this scenario · drag to explore',
						fill: muted,
						fontSize: 10
					}
				}
			]
		};
	});

	const selectedVar = $derived(VARIABLES.find((v) => v.value === variable) || VARIABLES[0]);
</script>

<PageHeader
	title="Scenario Lab"
	description="A library of historical and hypothetical episodes, an editable shock path, and the distribution of outcomes. Everything here is model output — a thinking tool, not a forecast of released data."
>
	{#snippet actions()}
		<Button variant="outline" size="sm" onclick={() => goto('/economy')}>Back to simulator</Button>
	{/snippet}
</PageHeader>

<div class="space-y-6">
	{#if error}
		<div class="rounded-lg border border-destructive/40 bg-destructive/10 px-3 py-2 text-xs text-destructive">
			{error}
		</div>
	{/if}

	<SectionCard
		title="1 · Pick an episode"
		description="Stylised scenarios, not replays: the shocks are model inputs and the narrative says what to watch."
	>
		{#snippet actions()}
			<div class="flex flex-wrap gap-1.5">
				{#each categories as c (c)}
					<Button
						variant={category === c ? 'default' : 'outline'}
						size="sm"
						onclick={() => (category = c)}
					>
						{c}
					</Button>
				{/each}
			</div>
		{/snippet}
		{#if loading}
			<p class="py-4 text-sm text-muted-foreground">Loading the scenario library…</p>
		{:else if !shown.length}
			<EmptyState title="No scenarios" description="The library returned nothing for that category." />
		{:else}
			<div class="grid gap-3 md:grid-cols-2 xl:grid-cols-3">
				{#each shown as spec (spec.id)}
					<div
						class={`rounded-lg border p-3 transition-colors ${selectedId === spec.id ? 'border-primary bg-primary/5' : 'border-border bg-card hover:border-primary/50'}`}
					>
						<div class="flex items-start justify-between gap-2">
							<div>
								<div class="flex flex-wrap items-center gap-1.5">
									<b class="text-sm">{spec.name}</b>
									<StatusBadge tone="muted">{spec.category}</StatusBadge>
									<StatusBadge tone="info">{fmtNum((spec.probability || 0) * 100, 0)}% prior</StatusBadge>
								</div>
								<p class="mt-1 text-xs text-muted-foreground">{spec.description}</p>
							</div>
							<span class="shrink-0 text-[11px] tabular-nums text-muted-foreground">{spec.date}</span>
						</div>
						<div class="mt-2 flex flex-wrap gap-1">
							{#each spec.tags || [] as tag (tag)}
								<span class="rounded-full border border-border px-1.5 py-0.5 text-[10px] text-muted-foreground">{tag}</span>
							{/each}
						</div>
						<p class="mt-2 line-clamp-3 text-[11px] text-muted-foreground">{spec.narrative}</p>
						<div class="mt-2 flex items-center justify-between gap-2">
							<span class="text-[11px] text-muted-foreground">{spec.shock_count} shocks · watch: {spec.watch.join(', ')}</span>
							<Button size="sm" variant="outline" onclick={() => loadScenario(spec)}>Load</Button>
							<Button size="sm" onclick={() => runLibrary(spec)} disabled={busy}>
								{busy && selectedId === spec.id ? 'Running…' : 'Run'}
							</Button>
						</div>
					</div>
				{/each}
			</div>
		{/if}
	</SectionCard>

	{#if econState?.households}
		<SectionCard
			title="2 · Households & firms"
			description="The model is not a representative agent: cohorts differ by population, income, MPC and balance-sheet stress, and small firms face a separate credit channel."
		>
			<div class="grid gap-3 sm:grid-cols-2 xl:grid-cols-4">
				{#each Object.entries(econState.households) as [name, h] (name)}
					<StatCard
						label={name}
						value={`${fmtNum((h.population_share || 0) * 100, 0)}% of people`}
						detail={`income ${fmtNum((h.income_share || 0) * 100, 0)}% · MPC ${fmtNum(h.mpc, 2)} · savings ${fmtNum(h.excess_savings_months, 1)} mo · delinquency ${fmtNum((h.delinquency_rate || 0) * 100, 1)}%`}
					/>
				{/each}
				{#if econState.blocks?.firms?.GLOBAL}
					<StatCard
						label="Small firms"
						value={`${fmtNum(econState.blocks.firms.GLOBAL.small_credit_access, 0)} credit access`}
						detail={`margin ${fmtNum(econState.blocks.firms.GLOBAL.small_margin, 1)}% vs large ${fmtNum(econState.blocks.firms.GLOBAL.large_margin, 1)}%`}
					/>
				{/if}
			</div>
		</SectionCard>
	{/if}

	{#if validation}
		<SectionCard
			title="3 · Validation & model card"
			description="A sign test over every library episode, plus the coefficients that change the answer. This is directional consistency, not a forecast-error backtest."
		>
			{#snippet actions()}
				<div class="flex flex-wrap items-center gap-2">
					<StatusBadge tone={validation.score >= 0.9 ? 'gain' : validation.score >= 0.75 ? 'warn' : 'loss'}>
						{fmtNum((validation.score || 0) * 100, 0)}% · {validation.passed}/{validation.total}
					</StatusBadge>
					<Button size="sm" variant="outline" onclick={refreshEstimation} disabled={extraBusy === 'estimation'}>
						{extraBusy === 'estimation' ? 'Fetching…' : 'Refresh FRED fit'}
					</Button>
				</div>
			{/snippet}
			{#if validation.failures?.length}
				<div class="divide-y">
					{#each validation.failures as f (f.scenario + f.check)}
						<div class="flex flex-wrap items-baseline gap-2 py-2 text-sm">
							<StatusBadge tone="loss">fail</StatusBadge>
							<span class="w-40 font-medium">{f.scenario}</span>
							<span class="text-xs text-muted-foreground">{f.label} · expected {f.expected}, got {f.actual} ({fmtNum(f.delta, 2)})</span>
						</div>
					{/each}
				</div>
			{:else}
				<EmptyState title="Every check passed" description="No dead channel or wrong sign in the current library." />
			{/if}
			<details class="mt-3">
				<summary class="cursor-pointer text-xs text-muted-foreground">Coefficient card ({validation.parameters?.length || 0} entries)</summary>
				<div class="mt-2 overflow-x-auto">
					<table class="w-full text-xs">
						<thead>
							<tr class="border-b border-border text-left text-muted-foreground">
								<th class="py-1.5 pr-3 font-medium">Coefficient</th>
								<th class="py-1.5 pr-3 text-right font-medium">Value</th>
								<th class="py-1.5 pr-3 font-medium">Unit</th>
								<th class="py-1.5 font-medium">Source</th>
							</tr>
						</thead>
						<tbody>
							{#each validation.parameters || [] as p (p.name)}
								<tr class="border-b border-border/60">
									<td class="py-1 pr-3">{p.name}</td>
									<td class="py-1 pr-3 text-right tabular-nums">{fmtNum(p.value, 3)}</td>
									<td class="py-1 pr-3 text-muted-foreground">{p.unit}</td>
									<td class="py-1 text-muted-foreground">{p.source}</td>
								</tr>
							{/each}
						</tbody>
					</table>
				</div>
			</details>
			{#if estimation?.available}
				<div class="mt-4 rounded-md border border-border bg-muted/20 p-3">
					<div class="flex flex-wrap items-center gap-2">
						<b class="text-sm">FRED fit</b>
						<StatusBadge tone="info">{estimation.observations} months · {estimation.first} → {estimation.last}</StatusBadge>
					</div>
					<div class="mt-2 grid gap-4 lg:grid-cols-2">
						<div>
							<p class="text-[11px] font-medium uppercase tracking-wider text-muted-foreground">Taylor rule</p>
							<table class="mt-1 w-full text-xs">
								<thead><tr class="border-b border-border text-left text-muted-foreground"><th class="py-1 pr-2 font-medium">Term</th><th class="py-1 pr-2 text-right font-medium">Estimated</th><th class="py-1 text-right font-medium">Model</th></tr></thead>
								<tbody>
									<tr><td class="py-0.5 pr-2">rho</td><td class="py-0.5 pr-2 text-right tabular-nums">{fmtNum(estimation.taylor.rho, 2)}</td><td class="py-0.5 text-right tabular-nums">{fmtNum(estimation.taylor.model.rho, 2)}</td></tr>
									<tr><td class="py-0.5 pr-2">phi_pi</td><td class="py-0.5 pr-2 text-right tabular-nums">{fmtNum(estimation.taylor.phi_pi, 2)}</td><td class="py-0.5 text-right tabular-nums">{fmtNum(estimation.taylor.model.phi_pi, 2)}</td></tr>
									<tr><td class="py-0.5 pr-2">phi_y</td><td class="py-0.5 pr-2 text-right tabular-nums">{fmtNum(estimation.taylor.phi_y, 2)}</td><td class="py-0.5 text-right tabular-nums">{fmtNum(estimation.taylor.model.phi_y, 2)}</td></tr>
									<tr><td class="py-0.5 pr-2">R²</td><td class="py-0.5 pr-2 text-right tabular-nums">{fmtNum(estimation.taylor.r2, 2)}</td><td class="py-0.5 text-right text-muted-foreground">—</td></tr>
								</tbody>
							</table>
						</div>
						<div>
							<p class="text-[11px] font-medium uppercase tracking-wider text-muted-foreground">Phillips curve</p>
							<table class="mt-1 w-full text-xs">
								<thead><tr class="border-b border-border text-left text-muted-foreground"><th class="py-1 pr-2 font-medium">Term</th><th class="py-1 pr-2 text-right font-medium">Estimated</th><th class="py-1 text-right font-medium">Model</th></tr></thead>
								<tbody>
									<tr><td class="py-0.5 pr-2">beta</td><td class="py-0.5 pr-2 text-right tabular-nums">{fmtNum(estimation.phillips.beta, 2)}</td><td class="py-0.5 text-right tabular-nums">{fmtNum(estimation.phillips.model.beta, 2)}</td></tr>
									<tr><td class="py-0.5 pr-2">kappa</td><td class="py-0.5 pr-2 text-right tabular-nums">{fmtNum(estimation.phillips.kappa, 2)}</td><td class="py-0.5 text-right tabular-nums">{fmtNum(estimation.phillips.model.kappa, 2)}</td></tr>
									<tr><td class="py-0.5 pr-2">R²</td><td class="py-0.5 pr-2 text-right tabular-nums">{fmtNum(estimation.phillips.r2, 2)}</td><td class="py-0.5 text-right text-muted-foreground">—</td></tr>
								</tbody>
							</table>
						</div>
					</div>
					<p class="mt-2 text-[11px] text-muted-foreground">{estimation.note}</p>
				</div>
			{:else if estimation}
				<p class="mt-3 text-[11px] text-muted-foreground">{estimation.note}</p>
			{/if}
			<p class="mt-2 text-[11px] text-muted-foreground">{validation.note}</p>
		</SectionCard>
	{/if}

	<SectionCard
		title="4 · Tune the experiment"
		description="The same engine the Desk Run and the economy research tool use. Shocks are applied from the onset day and can decay."
	>
		<div class="grid gap-4 lg:grid-cols-[1.2fr_0.8fr]">
			<div class="space-y-3">
				<div class="flex flex-wrap items-center justify-between gap-2">
					<div>
						<Label>Shock path</Label>
						<p class="text-xs text-muted-foreground">
							{shocks.length} shock{shocks.length === 1 ? '' : 's'} · onset and half-life are in days
						</p>
					</div>
					<div class="flex gap-2">
						<Button variant="outline" size="sm" onclick={addShock}>Add shock</Button>
						<Button size="sm" onclick={() => runScenario()} disabled={busy}>
							{busy ? 'Running…' : 'Run scenario'}
						</Button>
					</div>
				</div>
				{#each shocks as s, i (i)}
					<div class="rounded-md border border-border p-3">
						<div class="grid gap-2 md:grid-cols-[2fr_1.3fr]">
							<div class="grid gap-1">
								<Label for={`lab-target-${i}`}>Target</Label>
								<Select type="single" items={targetOptions} bind:value={s.target_variable} />
							</div>
							<div class="grid gap-1">
								<Label for={`lab-type-${i}`}>Type</Label>
								<Select type="single" items={SHOCK_TYPES} bind:value={s.shock_type} />
							</div>
						</div>
						<div class="mt-2 grid gap-2 sm:grid-cols-[1.4fr_0.8fr_0.8fr_auto] sm:items-end">
							<div class="grid gap-1">
								<Label for={`lab-mag-${i}`}>Magnitude <span class="tnum">{s.magnitude}</span></Label>
								<div class="flex items-center gap-2">
									<Slider
										type="single"
										min={s.shock_type === 'percentage_change' ? -100 : -1500}
										max={s.shock_type === 'percentage_change' ? 100 : 1500}
										step={s.shock_type === 'percentage_change' ? 1 : 25}
										bind:value={s.magnitude}
									/>
									<Input id={`lab-mag-${i}`} type="number" bind:value={s.magnitude} class="tnum w-24" />
								</div>
							</div>
							<div class="grid gap-1">
								<Label for={`lab-onset-${i}`}>Onset day</Label>
								<Input id={`lab-onset-${i}`} type="number" min="0" max="251" bind:value={s.onset_day} class="tnum" />
							</div>
							<div class="grid gap-1">
								<Label for={`lab-decay-${i}`}>Half-life</Label>
								<Input id={`lab-decay-${i}`} type="number" min="0" max="504" bind:value={s.decay_half_life_days} class="tnum" />
							</div>
							<Button variant="ghost" size="sm" onclick={() => removeShock(i)}>Remove</Button>
						</div>
						{#if s.label}
							<p class="mt-1 text-[11px] text-muted-foreground">{s.label}</p>
						{/if}
					</div>
				{/each}
			</div>

			<div class="space-y-3 rounded-md border border-border bg-muted/20 p-3">
				<div class="grid gap-1">
					<Label for="lab-horizon">Horizon — <span class="tnum">{horizon}</span> days</Label>
					<Slider type="single" min={1} max={252} step={1} bind:value={horizon} />
				</div>
				<div class="grid gap-1">
					<Label for="lab-paths">Monte Carlo paths — <span class="tnum">{paths}</span></Label>
					<Slider type="single" min={10} max={1000} step={10} bind:value={paths} />
				</div>
				<div class="grid gap-1">
					<Label for="lab-seed">Seed</Label>
					<Input id="lab-seed" type="number" bind:value={seed} class="tnum" />
					<p class="text-xs text-muted-foreground">Same seed, same paths. Change it to see another draw.</p>
				</div>
				<div class="rounded-md border border-border bg-background p-2">
					<p class="text-[11px] font-medium uppercase tracking-wider text-muted-foreground">Under the hood</p>
					<p class="mt-1 text-xs text-muted-foreground">
						3 blocs · 11 sectors · an input-output network · a regime-switching layer · {paths} paths.
						The no-shock baseline is simulated alongside, so the delta is causal, not drift.
					</p>
				</div>
			</div>
		</div>
	</SectionCard>

	{#if result}
		<SectionCard
			title="5 · The distribution"
			description={`fork ${result.fork_id} · ${result.n_paths} paths · seed ${result.seed} · ${fmtNum(result.elapsed_ms, 0)} ms`}
		>
			{#snippet actions()}
				<div class="flex flex-wrap gap-1.5">
					{#each Object.entries(result.regime_probabilities || {}) as [r, p] (r)}
						<StatusBadge tone="muted">{r} {fmtNum(p * 100, 0)}%</StatusBadge>
					{/each}
				</div>
			{/snippet}

			<div class="mb-3 flex flex-wrap items-end gap-3">
				<div class="grid gap-1">
					<Label for="lab-variable">Variable</Label>
					<Select
						id="lab-variable"
						type="single"
						items={VARIABLES.map((v) => ({ value: v.value, label: v.label }))}
						bind:value={variable}
					/>
				</div>
				<div class="min-w-[16rem] flex-1">
					<Label for="lab-day">Day — <span class="tnum">{day}</span> of {result.horizon_days}</Label>
					<Slider id="lab-day" type="single" min={1} max={result.horizon_days} step={1} bind:value={day} />
				</div>
				<StatusBadge tone={result.regime_shift?.largest_increase_pp > 10 ? 'warn' : 'info'}>
					regime move {result.regime_shift?.largest_increase || '—'} {result.regime_shift?.largest_increase_pp > 0 ? '+' : ''}{fmtNum(result.regime_shift?.largest_increase_pp || 0, 1)}pp
				</StatusBadge>
			</div>

			<Chart option={fanOption} key={`${result.fork_id}-${variable}`} height="380px" />
			<p class="mt-1 text-[11px] text-muted-foreground">
				Bands are 5–25%, 25–75% and 75–95% across {result.n_paths} paths. The dashed line is the same model with no shocks.
			</p>

			<div class="mt-4 grid gap-3 sm:grid-cols-2 xl:grid-cols-4">
				{#each DAY_STATS as stat (stat.key)}
					{@const value = dayValue(stat.key)}
					{@const delta = deltaAt(stat.key)}
					<StatCard
						label={`${stat.label} · day ${day}`}
						value={fmtValue(value, stat.unit)}
						detail={`${signed(delta, stat.unit === 'bp' ? 'bp' : 'pp')} vs no-shock`}
					/>
				{/each}
			</div>
			<p class="mt-1 text-[11px] text-muted-foreground">
				Selected variable: <b>{selectedVar.label}</b>. The day card values are medians; the delta is versus the unshocked baseline median.
			</p>
		</SectionCard>

		<SectionCard
			title="6 · Sector map over time"
			description="Median sector index change versus today. A single shock can travel a long way through the input-output network."
		>
			<Chart option={heatOption} key={`${result.fork_id}-heat`} height="420px" />
			<p class="mt-1 text-[11px] text-muted-foreground">
				Model output. The heatmap is the median path; the macro fan chart carries the uncertainty.
			</p>
		</SectionCard>

		<SectionCard
			title="7 · Supply-chain network"
			description="Who buys from whom. Node size is the total requirement weight; colour is the sector's median move in the scenario. Drag the graph to explore."
		>
			{#if network?.nodes?.length}
				<Chart option={networkOption} key={`${result.fork_id}-network`} height="440px" />
				<p class="mt-1 text-[11px] text-muted-foreground">
					{network.counts?.nodes || 0} sectors · {network.counts?.links || 0} direct links. The simulator
					propagates costs through the full Leontief inverse, not just these direct edges.
				</p>
			{:else}
				<EmptyState title="Network unavailable" description="The sector matrix did not load." />
			{/if}
		</SectionCard>

		<SectionCard
			title="8 · Model blocks at the selected day"
			description="The v3 blocks are live state, not a footnote: banking, housing, fiscal, expectations, external, climate and firm heterogeneity all feed the macro path."
		>
			<div class="grid gap-3 sm:grid-cols-2 xl:grid-cols-4">
				{#each blockCards as card (card.label)}
					<StatCard label={card.label} value={card.value} detail={card.detail} />
				{/each}
			</div>
			<p class="mt-1 text-[11px] text-muted-foreground">
				Values are medians at day {day}. A dash means the block path is unavailable in this result.
			</p>
		</SectionCard>

		<SectionCard
			title="9 · What the shock changed"
			description="The expected difference versus an unshocked simulation over the same horizon — not versus today's starting value."
		>
			{#if result.divergence?.baseline_means}
				<div class="mb-4 grid gap-3 sm:grid-cols-2 xl:grid-cols-4">
					<StatCard label="Policy rate" value={signed(result.divergence.policy_rate_us_bps, 'bp')} detail={`no-shock mean ${fmtNum(result.divergence.baseline_means.policy_rate_us, 2)}%`} />
					<StatCard label="Core CPI" value={signed(result.divergence.cpi_core_us_pp, 'pp')} detail={`no-shock mean ${fmtNum(result.divergence.baseline_means.cpi_core_us, 2)}%`} />
					<StatCard label="Output gap" value={signed(result.divergence.output_gap_us_pp, 'pp')} detail={`no-shock mean ${fmtNum(result.divergence.baseline_means.output_gap_us, 2)}pp`} />
					<StatCard label="HY spread" value={signed(result.divergence.hy_spread_us_bps, 'bp')} detail={`no-shock mean ${fmtNum(result.divergence.baseline_means.hy_spread_us, 0)}bp`} />
				</div>
			{/if}
			{#if sectorRows.length}
				<div class="overflow-x-auto">
					<table class="w-full text-sm">
						<thead>
							<tr class="border-b border-border text-left text-xs text-muted-foreground">
								<th class="py-2 pr-3 font-medium">Sector</th>
								<th class="py-2 text-right font-medium">Median price index vs no-shock</th>
							</tr>
						</thead>
						<tbody>
							{#each sectorRows as row (row.name)}
								<tr class="border-b border-border/60">
									<td class="py-1.5 pr-3">{row.name}</td>
									<td class={`py-1.5 text-right tabular-nums ${row.value < 0 ? 'text-loss' : row.value > 0 ? 'text-gain' : ''}`}>
										{row.value > 0 ? '+' : ''}{fmtNum(row.value, 2)}%
									</td>
								</tr>
							{/each}
						</tbody>
					</table>
				</div>
			{/if}
			<p class="mt-3 text-[11px] text-muted-foreground">
				{result.divergence?.note || 'The baseline is the same model with no shocks.'}
			</p>
		</SectionCard>

		<SectionCard
			title="10 · Which lever matters?"
			description="A tornado: each lever is moved to 0.5× and 1.5× while the others stay fixed. Choose whether the lever is a shock magnitude or a structural coefficient."
		>
			{#snippet actions()}
				<div class="flex flex-wrap items-center gap-2">
					<Select type="single" items={SENS_MODES} bind:value={sensMode} />
					<Select type="single" items={SENS_METRICS} bind:value={sensMetric} />
					<Button size="sm" variant="outline" onclick={runSensitivity} disabled={extraBusy === 'sensitivity'}>
						{extraBusy === 'sensitivity' ? 'Running…' : 'Run sensitivity'}
					</Button>
				</div>
			{/snippet}
			{#if sensitivity?.rows?.length}
				<Chart option={tornadoOption} key={`sens-${sensitivity.mode || 'shocks'}-${sensitivity.metric}-${sensitivity.seed}`} height={`${Math.max(220, sensitivity.rows.length * 46 + 80)}px`} />
				<div class="mt-3 overflow-x-auto">
					<table class="w-full text-xs">
						<thead>
							<tr class="border-b border-border text-left text-muted-foreground">
								<th class="py-1.5 pr-3 font-medium">Lever</th>
								<th class="py-1.5 pr-3 text-right font-medium">Base</th>
								<th class="py-1.5 pr-3 text-right font-medium">0.5×</th>
								<th class="py-1.5 pr-3 text-right font-medium">1.5×</th>
								<th class="py-1.5 text-right font-medium">Swing</th>
							</tr>
						</thead>
						<tbody>
							{#each sensitivity.rows as row (row.shock + row.base_magnitude)}
								<tr class="border-b border-border/60">
									<td class="py-1 pr-3">{row.label}</td>
									<td class="py-1 pr-3 text-right tabular-nums">{fmtNum(sensitivity.base, 2)}</td>
									<td class="py-1 pr-3 text-right tabular-nums">{fmtNum(row.low, 2)}</td>
									<td class="py-1 pr-3 text-right tabular-nums">{fmtNum(row.high, 2)}</td>
									<td class="py-1 text-right tabular-nums font-medium">{fmtNum(row.swing, 2)}</td>
								</tr>
							{/each}
						</tbody>
					</table>
				</div>
				<p class="mt-2 text-[11px] text-muted-foreground">{sensitivity.note}</p>
			{:else}
				<EmptyState title="No sensitivity run yet" description="Run it after loading a scenario to see which shock is doing the work." />
			{/if}
		</SectionCard>
	{:else}
		<EmptyState
			title="No scenario run yet"
			description="Load an episode or build a shock path, then run it. The result includes a fan chart, a day scrubber and a sector heatmap."
		/>
	{/if}

	<SectionCard
		title="11 · Probability-weighted outlook"
		description="The library weights are explicit subjective priors, not market-implied probabilities. The weighted number is the average of each episode's final path; the rows show what is pulling it."
	>
		{#snippet actions()}
			<Button size="sm" onclick={runOutlook} disabled={extraBusy === 'outlook'}>
				{extraBusy === 'outlook' ? 'Computing…' : 'Compute outlook'}
			</Button>
		{/snippet}
		{#if outlook?.weighted}
			<div class="mb-4 grid gap-3 sm:grid-cols-2 xl:grid-cols-5">
				<StatCard label="Policy rate" value={fmtNum(outlook.weighted.policy_rate_us, 2) + '%'} detail="weighted final median" />
				<StatCard label="Core CPI" value={fmtNum(outlook.weighted.cpi_core_us, 2) + '%'} detail="weighted final median" />
				<StatCard label="Output gap" value={fmtNum(outlook.weighted.output_gap_us, 2) + 'pp'} detail="weighted final median" />
				<StatCard label="Unemployment" value={fmtNum(outlook.weighted.unemployment_us, 2) + '%'} detail="weighted final median" />
				<StatCard label="HY spread" value={fmtNum(outlook.weighted.hy_spread_us, 0) + 'bp'} detail="weighted final median" />
			</div>
			<div class="overflow-x-auto">
				<table class="w-full text-xs">
					<thead>
						<tr class="border-b border-border text-left text-muted-foreground">
							<th class="py-1.5 pr-3 font-medium">Episode</th>
							<th class="py-1.5 pr-3 text-right font-medium">Weight</th>
							<th class="py-1.5 pr-3 text-right font-medium">Policy</th>
							<th class="py-1.5 pr-3 text-right font-medium">CPI</th>
							<th class="py-1.5 pr-3 text-right font-medium">Gap</th>
							<th class="py-1.5 text-right font-medium">HY</th>
						</tr>
					</thead>
					<tbody>
						{#each outlook.rows as row (row.id)}
							<tr class="border-b border-border/60">
								<td class="py-1 pr-3">{row.name}</td>
								<td class="py-1 pr-3 text-right tabular-nums">{fmtNum(row.weight * 100, 1)}%</td>
								<td class="py-1 pr-3 text-right tabular-nums">{fmtNum(row.final.policy_rate_us, 2)}</td>
								<td class="py-1 pr-3 text-right tabular-nums">{fmtNum(row.final.cpi_core_us, 2)}</td>
								<td class="py-1 pr-3 text-right tabular-nums">{fmtNum(row.final.output_gap_us, 2)}</td>
								<td class="py-1 text-right tabular-nums">{fmtNum(row.final.hy_spread_us, 0)}</td>
							</tr>
						{/each}
					</tbody>
				</table>
			</div>
			<p class="mt-2 text-[11px] text-muted-foreground">{outlook.note}</p>
		{:else}
			<EmptyState title="No weighted outlook yet" description="Compute it to combine the episodes by their stated priors." />
		{/if}
	</SectionCard>
</div>
