<script>
	import { onMount } from 'svelte';
	import { api } from '$lib/api';
	import Chart from '$lib/components/Chart.svelte';
	import MonthlyHeatmap from '$lib/components/MonthlyHeatmap.svelte';
	import { fmtMoney, fmtPct, fmtNum, fmtSigned } from '$lib/format';
	import { downloadCsv } from '$lib/csv';
	import { baseOption, chartTokens, cssVar } from '$lib/chart-theme.js';
	import { toast } from 'svelte-sonner';
	import PageHeader from '$lib/components/app/page-header.svelte';
	import SectionCard from '$lib/components/app/section-card.svelte';
	import StatCard from '$lib/components/app/stat-card.svelte';
	import StatusBadge from '$lib/components/app/status-badge.svelte';
	import AsyncState from '$lib/components/app/async-state.svelte';
	import EmptyState from '$lib/components/app/empty-state.svelte';
	import { Button } from '$lib/components/ui/button/index.js';
	import { Input } from '$lib/components/ui/input/index.js';
	import { Label } from '$lib/components/ui/label/index.js';
	import { Checkbox } from '$lib/components/ui/checkbox/index.js';
	import { ScrollArea } from '$lib/components/ui/scroll-area/index.js';
	import {
		Select,
		SelectContent,
		SelectItem,
		SelectTrigger,
		SelectValue
	} from '$lib/components/ui/select/index.js';
	import {
		Collapsible,
		CollapsibleContent,
		CollapsibleTrigger
	} from '$lib/components/ui/collapsible/index.js';
	import {
		Dialog,
		DialogContent,
		DialogDescription,
		DialogFooter,
		DialogHeader,
		DialogTitle
	} from '$lib/components/ui/dialog/index.js';
	import {
		Table,
		TableBody,
		TableCell,
		TableHead,
		TableHeader,
		TableRow
	} from '$lib/components/ui/table/index.js';

	let strategies = $state([]);
	let universe = $state({});
	let cached = $state([]);
	let cachedList = $state([]);
	let loadingMeta = $state(true);
	let running = $state(false);
	let saving = $state(false);
	let error = $state('');
	let result = $state(null);
	let savedMsg = $state('');
	let restoredAt = $state('');
	let refreshing = $state(false);

	const STORAGE_KEY = 'axiom-backtest';

	function formatUpdated(iso) {
		if (!iso) return '';
		try {
			const d = new Date(iso);
			if (!Number.isNaN(d.getTime())) return d.toLocaleTimeString();
		} catch {}
		return iso;
	}

	function persistHistory() {
		try {
			if (typeof localStorage === 'undefined') return;
			const payload = {
				strategies,
				universe,
				cached,
				result,
				priceDates,
				priceCloses,
				multiResult,
				intradayResult,
				symbol,
				symbolInput,
				benchmark,
				strategyName,
				params,
				start,
				end,
				initialCapital,
				commission,
				commissionPct,
				slippageBps,
				sizingMode,
				sizingParams,
				riskEnabled,
				riskParams,
				execution,
				updated_at: new Date().toISOString()
			};
			localStorage.setItem(STORAGE_KEY, JSON.stringify(payload));
		} catch {
			/* quota or unavailable — ignore */
		}
	}

	function restoreHistory() {
		try {
			if (typeof localStorage === 'undefined') return null;
			const raw = localStorage.getItem(STORAGE_KEY);
			if (!raw) return null;
			const saved = JSON.parse(raw);
			if (!saved || typeof saved !== 'object') return null;
			if (
				!Array.isArray(saved.strategies) &&
				!saved.universe &&
				!Array.isArray(saved.cached) &&
				!saved.result
			)
				return null;
			return saved;
		} catch {
			return null;
		}
	}

	// form state
	let symbol = $state('SPY');
	let symbolInput = $state('SPY');
	let symbolCached = $state(true);
	let benchmark = $state('');
	let strategyName = $state('sma_cross');
	let params = $state({});
	let schema = $state([]);
	let start = $state('2010-01-01');
	let end = $state('2026-12-31');
	let initialCapital = $state(100000);
	let commission = $state(0);
	let commissionPct = $state(0.001);
	let slippageBps = $state(1);
	let sizingMode = $state('fixed_fraction');
	let sizingParams = $state({ fraction: 0.95 });
	let riskEnabled = $state(false);
	let riskOpen = $state(true);
	let riskParams = $state({
		stop_loss_pct: 0,
		take_profit_pct: 0,
		trailing_stop_pct: 0,
		max_drawdown_pct: 0,
		atr_stop_mult: 0,
		time_exit_days: 0,
		breakeven_r: 0,
		cooldown_bars: 0
	});
	let execution = $state('close');
	let exportKind = $state('equity');
	let multiResult = $state(null);
	let equityChartRef = $state();
	let intradayInterval = $state('15m');
	let intradayPeriod = $state('5d');
	let intradayResult = $state(null);
	let priceDates = $state([]);
	let priceCloses = $state([]);

	// Save-as-strategy dialog replaces the old window.prompt().
	let saveOpen = $state(false);
	let saveName = $state('');

	// restore snapshot synchronously before mount so first paint is instant
	if (typeof localStorage !== 'undefined') {
		const saved = restoreHistory();
		if (saved) {
			if (Array.isArray(saved.strategies) && saved.strategies.length) strategies = saved.strategies;
			if (saved.universe && typeof saved.universe === 'object') universe = saved.universe;
			if (Array.isArray(saved.cached) && saved.cached.length) {
				cached = saved.cached;
				cachedList = saved.cached.slice();
			}
			if (saved.result) result = saved.result;
			if (Array.isArray(saved.priceDates)) priceDates = saved.priceDates;
			if (Array.isArray(saved.priceCloses)) priceCloses = saved.priceCloses;
			if (saved.multiResult) multiResult = saved.multiResult;
			if (saved.intradayResult) intradayResult = saved.intradayResult;
			if (saved.symbol) {
				symbol = saved.symbol;
				symbolInput = saved.symbolInput || saved.symbol;
			}
			if (saved.strategyName) strategyName = saved.strategyName;
			if (typeof saved.benchmark === 'string') benchmark = saved.benchmark;
			if (saved.params && typeof saved.params === 'object') params = saved.params;
			if (saved.start) start = saved.start;
			if (saved.end) end = saved.end;
			if (saved.initialCapital != null) initialCapital = saved.initialCapital;
			if (saved.commission != null) commission = saved.commission;
			if (saved.commissionPct != null) commissionPct = saved.commissionPct;
			if (saved.slippageBps != null) slippageBps = saved.slippageBps;
			if (saved.sizingMode) sizingMode = saved.sizingMode;
			if (saved.sizingParams) sizingParams = saved.sizingParams;
			if (typeof saved.riskEnabled === 'boolean') riskEnabled = saved.riskEnabled;
			if (saved.riskParams) riskParams = saved.riskParams;
			if (saved.execution) execution = saved.execution;
			// Read the snapshot (a plain local) rather than the `$state` values it was
			// just copied into: reading state in this one-shot init block is what
			// svelte-check flags as `state_referenced_locally`.
			const savedStrategies = Array.isArray(saved.strategies) ? saved.strategies : [];
			const savedCached = Array.isArray(saved.cached) ? saved.cached : [];
			if (savedStrategies.length && saved.strategyName) {
				const s = savedStrategies.find((x) => x.name === saved.strategyName);
				if (s?.params_schema) schema = s.params_schema;
			}
			if (savedStrategies.length || savedCached.length || saved.result) {
				loadingMeta = false;
				restoredAt = formatUpdated(saved.updated_at);
			}
		}
	}

	// Success messages go to sonner; failures stay inline above the form so they
	// remain visible while the previously-loaded results are still on screen.
	$effect(() => {
		if (savedMsg) toast(savedMsg);
	});

	// applyTheme() toggles the `dark` class on <html>; bump a tick so the chart
	// options are rebuilt and re-read the chart tokens.
	let themeTick = $state(0);
	onMount(() => {
		const mo = new MutationObserver(() => themeTick++);
		mo.observe(document.documentElement, { attributes: true, attributeFilter: ['class', 'data-base'] });
		return () => mo.disconnect();
	});

	onMount(async () => {
		const hasSnapshot = strategies.length > 0 || cached.length > 0;
		if (hasSnapshot) refreshing = true;
		else loadingMeta = true;
		error = '';
		try {
			const [s, u, c] = await Promise.all([api.strategies(), api.universe(), api.symbols()]);
			strategies = s.strategies || [];
			universe = u;
			cached = (c.symbols || []).map((x) => x.symbol);
			cachedList = cached.slice();
			if (strategies.length) onStrategyChange();
			restoredAt = new Date().toLocaleTimeString();
			persistHistory();
		} catch (e) {
			const msg = e.message || String(e);
			if (strategies.length > 0 || cached.length > 0) {
				error = `Refresh failed — showing saved data from ${restoredAt || 'earlier'}`;
			} else {
				error = msg;
			}
		} finally {
			loadingMeta = false;
			refreshing = false;
		}
	});

	function onStrategyChange() {
		const s = strategies.find((x) => x.name === strategyName);
		schema = s?.params_schema || [];
		const defaults = {};
		for (const p of schema) defaults[p.key] = p.default;
		params = defaults;
	}

	function onSymbolSelect() {
		symbolInput = symbol;
		symbolCached = cached.includes(symbol);
	}

	let matches = $state([]);
	let showMatches = $state(false);
	let searchTimer = null;

	async function searchSymbols() {
		const q = symbolInput.trim().toUpperCase();
		if (!q) {
			matches = [];
			return;
		}
		try {
			const r = await api.resolve(q);
			matches = (r.matches || []).slice(0, 8);
		} catch {
			matches = [];
		}
	}

	function onSymbolInput() {
		showMatches = true;
		clearTimeout(searchTimer);
		searchTimer = setTimeout(searchSymbols, 250);
	}

	function pickMatch(sym) {
		symbolInput = sym;
		showMatches = false;
		useCustomSymbol();
	}

	async function useCustomSymbol() {
		const sym = symbolInput.trim().toUpperCase();
		if (!sym) return;
		symbol = sym;
		symbolCached = cached.includes(sym);
		if (!symbolCached) {
			savedMsg = `'${sym}' is not in the local cache yet — it will be downloaded from Yahoo automatically when you run the backtest.`;
		} else {
			savedMsg = '';
		}
	}

	async function run() {
		error = '';
		savedMsg = '';
		running = true;
		result = null;
		const payload = {
			symbol,
			benchmark: benchmark.trim(),
			strategy: strategyName,
			strategy_params: params,
			start,
			end,
			initial_capital: initialCapital,
			commission,
			commission_pct: commissionPct,
			slippage_bps: slippageBps,
			sizing_mode: sizingMode,
			sizing_params: sizingParams,
			risk_params: riskEnabled ? riskParams : {},
			execution
		};
		try {
			result = await api.backtest(payload);
			try {
				const d = await api.data(symbol, { start, end });
				priceDates = (d.data || []).map((x) => x.t);
				priceCloses = (d.data || []).map((x) => x.c);
			} catch {
				priceDates = [];
				priceCloses = [];
			}
			if (cached && !cached.includes(symbol)) {
				cached.push(symbol);
				cached.sort();
			}
			restoredAt = new Date().toLocaleTimeString();
			persistHistory();
		} catch (e) {
			error = e.message;
		} finally {
			running = false;
		}
	}

	async function saveRun() {
		saving = true;
		savedMsg = '';
		try {
			const id = await api.runs.save({
				symbol: result.symbol,
				benchmark_symbol: result.benchmark_symbol ?? result.symbol,
				data_coverage: result.data_coverage ?? {},
				strategy: result.strategy,
				strategy_params: params,
				start,
				end,
				name: `${result.symbol} · ${result.strategy} · vs ${result.benchmark_symbol ?? result.symbol}`,
				metrics: result.metrics,
				equity: result.equity_curve
			});
			savedMsg = `Run saved to library (${id}). Explore it in Market Data → Saved Runs.`;
		} catch (e) {
			error = e.message;
		} finally {
			saving = false;
		}
	}

	async function runIntraday() {
		error = '';
		savedMsg = '';
		running = true;
		intradayResult = null;
		try {
			intradayResult = await api.intradayBacktest({
				symbol,
				interval: intradayInterval,
				period: intradayPeriod,
				strategy: strategyName,
				strategy_params: params,
				initial_capital: initialCapital,
				commission_pct: commissionPct,
				slippage_bps: slippageBps
			});
			restoredAt = new Date().toLocaleTimeString();
			persistHistory();
		} catch (e) {
			error = e.message;
		} finally {
			running = false;
		}
	}

	async function runMultiframe() {
		error = '';
		savedMsg = '';
		running = true;
		multiResult = null;
		try {
			multiResult = await api.backtestMultiframe({
				symbol,
				strategy: strategyName,
				strategy_params: params,
				start,
				end,
				initial_capital: initialCapital,
				commission_pct: commissionPct,
				slippage_bps: slippageBps
			});
			restoredAt = new Date().toLocaleTimeString();
			persistHistory();
		} catch (e) {
			error = e.message;
		} finally {
			running = false;
		}
	}

	function askSaveStrategy() {
		saveName = `${symbol} · ${strategyName}`;
		saveOpen = true;
	}

	async function confirmSaveStrategy() {
		const n = saveName.trim();
		if (!n) return;
		saving = true;
		savedMsg = '';
		try {
			const r = await api.library.create({
				name: n,
				kind: 'single',
				symbol: result.symbol,
				strategy: result.strategy,
				strategy_params: params,
				start,
				end,
				initial_capital: initialCapital,
				commission_pct: commissionPct,
				slippage_bps: slippageBps,
				metrics: result.metrics,
				equity: result.equity_curve.map((p) => ({ date: p.date, equity: p.equity }))
			});
			savedMsg = `Strategy "${n}" saved (${r.id}). Track it under Strategies → track record.`;
			saveOpen = false;
		} catch (e) {
			error = e.message;
		} finally {
			saving = false;
		}
	}

	// ---------------------------------------------------------------- charts --
	// Every option is built from chart-theme.js at option-build time; `themeTick`
	// is read first so a theme toggle rebuilds the colours.

	const equityOption = $derived.by(() => {
		if (!result) return null;
		themeTick;
		const t = chartTokens();
		const base = baseOption();
		const fg = cssVar('--foreground', '#dbe4ee');
		const benchmarkLabel = `${result.benchmark_symbol ?? result.symbol} buy and hold`;
		return {
			...base,
			title: {
				text: 'Strategy vs Benchmark',
				subtext: `${result.symbol} · daily equity`,
				left: 0,
				top: 0,
				textStyle: { color: fg, fontSize: 12, fontWeight: 600 },
				subtextStyle: { color: t.axis, fontSize: 10 }
			},
			legend: {
				data: ['Strategy', benchmarkLabel],
				textStyle: { color: fg },
				top: 34,
				itemWidth: 18,
				itemHeight: 10
			},
			grid: { left: 8, right: 8, top: 66, bottom: 8, containLabel: true },
			xAxis: { ...base.xAxis, data: result.equity_curve.map((p) => p.date) },
			yAxis: { ...base.yAxis, scale: true },
			series: [
				{
					name: 'Strategy',
					type: 'line',
					data: result.equity_curve.map((p) => p.equity),
					showSymbol: false,
					lineStyle: { width: 1.8, color: t.primary },
					itemStyle: { color: t.primary }
				},
				{
					name: benchmarkLabel,
					type: 'line',
					data: result.equity_curve.map((p) => p.benchmark),
					showSymbol: false,
					lineStyle: { width: 1.2, color: t.axis },
					itemStyle: { color: t.axis }
				}
			]
		};
	});

	const drawdownOption = $derived.by(() => {
		if (!result) return null;
		themeTick;
		const t = chartTokens();
		const base = baseOption();
		return {
			...base,
			tooltip: { ...base.tooltip, valueFormatter: (v) => fmtPct(v) },
			grid: { left: 8, right: 8, top: 16, bottom: 8, containLabel: true },
			xAxis: { ...base.xAxis, data: result.equity_curve.map((p) => p.date) },
			yAxis: {
				...base.yAxis,
				scale: true,
				axisLabel: { color: t.axis, fontSize: 11, formatter: (v) => `${(v * 100).toFixed(0)}%` }
			},
			series: [
				{
					// a drawdown is a loss, so it is the loss token
					name: 'Drawdown',
					type: 'line',
					data: result.equity_curve.map((p) => p.drawdown),
					showSymbol: false,
					lineStyle: { width: 1, color: t.loss },
					itemStyle: { color: t.loss },
					areaStyle: { color: t.loss, opacity: 0.25 }
				}
			]
		};
	});

	const exposureOption = $derived.by(() => {
		if (!result) return null;
		themeTick;
		const t = chartTokens();
		const base = baseOption();
		return {
			...base,
			grid: { left: 8, right: 8, top: 16, bottom: 8, containLabel: true },
			xAxis: { ...base.xAxis, data: result.equity_curve.map((p) => p.date) },
			yAxis: { ...base.yAxis, min: -1, max: 1 },
			series: [
				{
					name: 'Exposure',
					type: 'bar',
					data: result.equity_curve.map((p) => p.exposure),
					itemStyle: { color: t.series[1] }
				}
			]
		};
	});

	const multiEquityOption = $derived.by(() => {
		if (!multiResult) return null;
		themeTick;
		const t = chartTokens();
		const base = baseOption();
		return {
			...base,
			legend: { data: ['Ensemble', 'SPY'], textStyle: { color: t.axis }, top: 0 },
			grid: { left: 8, right: 8, top: 32, bottom: 8, containLabel: true },
			xAxis: { ...base.xAxis, data: multiResult.equity_curve.map((p) => p.date) },
			yAxis: { ...base.yAxis, scale: true },
			series: [
				{
					name: 'Ensemble',
					type: 'line',
					data: multiResult.equity_curve.map((p) => p.equity),
					showSymbol: false,
					lineStyle: { width: 2, color: t.primary },
					itemStyle: { color: t.primary }
				},
				{
					name: 'Benchmark',
					type: 'line',
					data: multiResult.equity_curve.map((p) => p.benchmark),
					showSymbol: false,
					lineStyle: { width: 1.2, color: t.axis },
					itemStyle: { color: t.axis }
				}
			]
		};
	});

	const multiVoteOption = $derived.by(() => {
		if (!multiResult) return null;
		themeTick;
		const t = chartTokens();
		const base = baseOption();
		return {
			...base,
			grid: { left: 8, right: 8, top: 16, bottom: 8, containLabel: true },
			xAxis: { ...base.xAxis, data: multiResult.vote.daily },
			yAxis: [
				{ ...base.yAxis, min: -1.5, max: 1.5 },
				{ ...base.yAxis, min: 0, splitLine: { show: false } }
			],
			series: [
				{
					// a long vote is a gain, a short vote is a loss
					name: 'Vote',
					type: 'line',
					data: multiResult.vote.signals,
					showSymbol: false,
					step: 'end',
					lineStyle: { width: 1.6, color: t.gain },
					areaStyle: { color: t.gain, opacity: 0.15 }
				},
				{
					name: 'Frames agree',
					type: 'bar',
					data: multiResult.vote.frames_active,
					yAxisIndex: 1,
					barMaxWidth: 3,
					itemStyle: { color: t.axis }
				}
			]
		};
	});

	const intradayOption = $derived.by(() => {
		if (!intradayResult) return null;
		themeTick;
		const t = chartTokens();
		const base = baseOption();
		return {
			...base,
			legend: { data: ['Equity', 'Benchmark'], textStyle: { color: t.axis }, top: 0 },
			grid: { left: 8, right: 8, top: 32, bottom: 8, containLabel: true },
			xAxis: {
				...base.xAxis,
				data: intradayResult.equity_curve.map((p) => p.date),
				axisLabel: { color: t.axis, fontSize: 10 }
			},
			yAxis: { ...base.yAxis, scale: true },
			series: [
				{
					name: 'Equity',
					type: 'line',
					data: intradayResult.equity_curve.map((p) => p.equity),
					showSymbol: false,
					lineStyle: { width: 1.8, color: t.primary },
					itemStyle: { color: t.primary }
				},
				{
					name: 'Benchmark',
					type: 'line',
					data: intradayResult.equity_curve.map((p) => p.benchmark),
					showSymbol: false,
					lineStyle: { width: 1.2, color: t.axis },
					itemStyle: { color: t.axis }
				}
			]
		};
	});

	const priceOption = $derived.by(() => {
		if (!result || !priceDates.length) return null;
		themeTick;
		const t = chartTokens();
		const base = baseOption();
		const bg = cssVar('--background', '#0a0e14');
		return {
			...base,
			legend: { data: [result.symbol, 'Entry', 'Exit'], textStyle: { color: t.axis }, top: 0 },
			grid: { left: 8, right: 8, top: 32, bottom: 8, containLabel: true },
			xAxis: { ...base.xAxis, data: priceDates },
			yAxis: { ...base.yAxis, scale: true },
			dataZoom: [
				{ type: 'inside' },
				{
					type: 'slider',
					height: 18,
					bottom: 2,
					borderColor: t.grid,
					backgroundColor: t.tooltipBg,
					textStyle: { color: t.axis }
				}
			],
			series: [
				{
					name: result.symbol,
					type: 'line',
					data: priceCloses,
					showSymbol: false,
					lineStyle: { width: 1.2, color: t.primary },
					itemStyle: { color: t.primary }
				},
				{
					// an entry is committed capital working in your favour
					name: 'Entry',
					type: 'scatter',
					symbolSize: 9,
					itemStyle: { color: t.gain, borderColor: bg, borderWidth: 1 },
					data: result.trades
						.map((tr) => {
							const i = priceDates.indexOf(tr.entry_date);
							return i >= 0
								? {
										value: [i, tr.entry_price],
										label: `${tr.side} @ ${fmtNum(tr.entry_price, 2)}`
									}
								: null;
						})
						.filter(Boolean)
				},
				{
					name: 'Exit',
					type: 'scatter',
					symbolSize: 9,
					itemStyle: { color: t.loss, borderColor: bg, borderWidth: 1 },
					data: result.trades
						.map((tr) => {
							const i = priceDates.indexOf(tr.exit_date);
							return i >= 0
								? { value: [i, tr.exit_price], label: `Exit ${fmtNum(tr.exit_price, 2)}` }
								: null;
						})
						.filter(Boolean)
				}
			]
		};
	});

	const pnlHist = $derived.by(() => {
		if (!result || !result.trades.length) return [];
		const pnls = result.trades.map((t) => t.pnl);
		const min = Math.min(...pnls);
		const max = Math.max(...pnls);
		const bins = 12;
		if (max === min) {
			return Array.from({ length: bins }, (_, i) => ({
				lo: min,
				hi: max,
				count: i === 0 ? pnls.length : 0
			}));
		}
		const width = (max - min) / bins;
		return Array.from({ length: bins }, (_, i) => {
			const lo = min + i * width;
			const hi = i === bins - 1 ? max : min + (i + 1) * width;
			const count = pnls.filter((p) => (i === bins - 1 ? p <= hi : p >= lo && p < hi)).length;
			return { lo, hi, count };
		});
	});

	const pnlOption = $derived.by(() => {
		if (!pnlHist.length) return null;
		themeTick;
		const t = chartTokens();
		const base = baseOption();
		return {
			...base,
			tooltip: {
				...base.tooltip,
				formatter: (ps) => `${ps[0].axisValue}<br/>Trades: ${ps[0].value}`
			},
			grid: { left: 8, right: 8, top: 16, bottom: 56, containLabel: true },
			xAxis: {
				...base.xAxis,
				data: pnlHist.map((b) => fmtMoney(b.lo)),
				axisLabel: { color: t.axis, fontSize: 9, interval: 0, rotate: 30 }
			},
			yAxis: { ...base.yAxis },
			series: [
				{
					// each bin is coloured by whether it is a winning or losing bucket
					name: 'Trades',
					type: 'bar',
					barWidth: '70%',
					data: pnlHist.map((b) => ({
						value: b.count,
						itemStyle: { color: b.lo >= 0 ? t.gain : t.loss }
					}))
				}
			]
		};
	});

	const beatStats = $derived.by(() => {
		if (!result) return null;
		const eq = result.equity_curve || [];
		let beat = 0;
		let n = 0;
		for (let i = 1; i < eq.length; i++) {
			const sRet = eq[i].equity / eq[i - 1].equity - 1;
			const bRet = eq[i].benchmark / eq[i - 1].benchmark - 1;
			if (Number.isFinite(sRet) && Number.isFinite(bRet)) {
				n++;
				if (sRet > bRet) beat++;
			}
		}
		return { beat, n, rate: n ? beat / n : null };
	});

	function exportCsv(kind) {
		if (!result) return;
		if (kind === 'equity') {
			downloadCsv(
				`axiom-${result.symbol}-equity.csv`,
				['date', 'equity', 'benchmark', 'drawdown', 'exposure'],
				result.equity_curve.map((p) => [p.date, p.equity, p.benchmark, p.drawdown, p.exposure])
			);
		} else if (kind === 'trades') {
			downloadCsv(
				`axiom-${result.symbol}-trades.csv`,
				[
					'entry_date',
					'exit_date',
					'side',
					'size',
					'entry_price',
					'exit_price',
					'pnl',
					'pnl_pct',
					'duration_days'
				],
				result.trades.map((t) => [
					t.entry_date,
					t.exit_date,
					t.side,
					t.size,
					t.entry_price,
					t.exit_price,
					t.pnl,
					t.pnl_pct,
					t.duration_days
				])
			);
		} else if (kind === 'monthly') {
			downloadCsv(
				`axiom-${result.symbol}-monthly.csv`,
				['date', 'year', 'month', 'r'],
				result.monthly.map((m) => [m.date, m.year, m.month, m.r])
			);
		}
	}

	function exportChartPng(chartRef, name) {
		const c = chartRef?.getChart?.();
		if (!c) return;
		// export on the chart-tooltip surface so the PNG matches the theme
		const url = c.getDataURL({ pixelRatio: 2, backgroundColor: chartTokens().tooltipBg });
		const a = document.createElement('a');
		a.href = url;
		a.download = `${name || 'axiom-chart'}.png`;
		document.body.appendChild(a);
		a.click();
		a.remove();
	}

	const metrics = [
		{ key: 'final_equity', label: 'Final Equity', fmt: (v) => fmtMoney(v) },
		{ key: 'total_return', label: 'Total Return', fmt: (v) => fmtPct(v) },
		{ key: 'cagr', label: 'CAGR', fmt: (v) => fmtPct(v) },
		{ key: 'sharpe', label: 'Sharpe', fmt: (v) => fmtNum(v, 2) },
		{ key: 'sortino', label: 'Sortino', fmt: (v) => fmtNum(v, 2) },
		{ key: 'calmar', label: 'Calmar', fmt: (v) => fmtNum(v, 2) },
		{ key: 'annual_vol', label: 'Ann. Vol', fmt: (v) => fmtPct(v) },
		{ key: 'max_drawdown', label: 'Max Drawdown', fmt: (v) => fmtPct(v) },
		{ key: 'win_rate', label: 'Win Rate', fmt: (v) => fmtPct(v) },
		{ key: 'profit_factor', label: 'Profit Factor', fmt: (v) => fmtNum(v, 2) },
		{ key: 'expectancy', label: 'Expectancy', fmt: (v) => (v == null ? '—' : fmtMoney(v)) },
		{ key: 'payoff_ratio', label: 'Payoff Ratio', fmt: (v) => fmtNum(v, 2) },
		{ key: 'var_95', label: '95% VaR', fmt: (v) => fmtPct(v) },
		{ key: 'cvar_95', label: '95% CVaR', fmt: (v) => fmtPct(v) },
		{ key: 'beta', label: 'Beta', fmt: (v) => fmtNum(v, 2) },
		{ key: 'alpha', label: 'Alpha', fmt: (v) => fmtPct(v) },
		{ key: 'information_ratio', label: 'Info Ratio', fmt: (v) => fmtNum(v, 2) },
		{ key: 'tracking_error', label: 'Tracking Error', fmt: (v) => fmtPct(v) },
		{ key: 'up_capture', label: 'Up Capture', fmt: (v) => (v == null ? '—' : `${fmtNum(v, 2)}×`) },
		{ key: 'down_capture', label: 'Down Capture', fmt: (v) => (v == null ? '—' : `${fmtNum(v, 2)}×`) },
		{ key: 'num_trades', label: 'Trades', fmt: (v) => fmtNum(v, 0) },
		{ key: 'avg_hold_days', label: 'Avg Hold', fmt: (v) => `${fmtNum(v, 0)}d` }
	];

	// A metric's colour states whether the number is good or bad, not decoration:
	// drawdown/VaR are losses, return-like ratios follow their sign, and a profit
	// factor above 1 is the profitable side.
	const GAIN_IF_POSITIVE = new Set([
		'total_return',
		'cagr',
		'sharpe',
		'sortino',
		'calmar',
		'expectancy',
		'alpha',
		'information_ratio'
	]);
	const ALWAYS_LOSS = new Set(['max_drawdown', 'var_95', 'cvar_95']);

	function metricTone(key, v) {
		if (v == null || isNaN(v)) return 'neutral';
		if (ALWAYS_LOSS.has(key)) return 'loss';
		if (GAIN_IF_POSITIVE.has(key)) return v >= 0 ? 'gain' : 'loss';
		if (key === 'profit_factor') return v >= 1 ? 'gain' : 'loss';
		return 'neutral';
	}

	// ------------------------------------------------------------- select items
	const SYMBOL_ITEMS = $derived(
		cached.map((sym) => ({ value: sym, label: universe[sym]?.name || sym }))
	);
	const STRATEGY_ITEMS = $derived(strategies.map((s) => ({ value: s.name, label: s.label })));
	const SIZING_ITEMS = [
		{ value: 'fixed_fraction', label: 'Fixed Fraction' },
		{ value: 'fixed_capital', label: 'Fixed Capital' },
		{ value: 'volatility_target', label: 'Volatility Target' }
	];
	const EXECUTION_ITEMS = [
		{ value: 'close', label: 'Close (signal day)' },
		{ value: 'next_open', label: 'Next Open (no look-ahead)' }
	];
	const INTERVAL_ITEMS = [
		{ value: '1m', label: '1m' },
		{ value: '5m', label: '5m' },
		{ value: '15m', label: '15m' },
		{ value: '30m', label: '30m' },
		{ value: '1h', label: '1h' }
	];
	const PERIOD_ITEMS = [
		{ value: '1d', label: '1 day' },
		{ value: '5d', label: '5 days' },
		{ value: '1mo', label: '1 month' },
		{ value: '3mo', label: '3 months' }
	];
	const EXPORT_ITEMS = [
		{ value: 'equity', label: 'Equity curve' },
		{ value: 'trades', label: 'Trades' },
		{ value: 'monthly', label: 'Monthly returns' }
	];
</script>

<PageHeader
	title="Backtest Studio"
	description="Configure a strategy, risk profile, and execution model, then run a full historical simulation."
>
	{#if restoredAt}
		<span class="text-xs text-muted-foreground">
			showing saved data from {restoredAt}{#if refreshing} · refreshing…{/if}
		</span>
	{/if}
</PageHeader>

<div class="space-y-6">
	{#if error}
		<p class="rounded-lg border border-destructive/30 bg-destructive/10 p-3 text-sm text-destructive">
			{error}
		</p>
	{/if}

	<div class="grid gap-6 xl:grid-cols-[340px_minmax(0,1fr)]">
		<!-- ------------------------------------------------------ configuration -->
		<div class="space-y-4">
			<SectionCard title="Instrument">
				<div class="grid gap-4">
					<div class="grid gap-2">
						<Label for="bt-cached">Cached</Label>
						<Select
							type="single"
							items={SYMBOL_ITEMS}
							value={symbol}
							onValueChange={(v) => {
								symbol = v;
								onSymbolSelect();
							}}
						>
							<SelectTrigger id="bt-cached" class="w-full">
								<SelectValue placeholder="Select a symbol" />
							</SelectTrigger>
							<SelectContent>
								{#each SYMBOL_ITEMS as it (it.value)}
									<SelectItem value={it.value}>{it.label}</SelectItem>
								{/each}
							</SelectContent>
						</Select>
					</div>

					<div class="grid gap-2">
						<Label for="bt-symbol">Or any Yahoo symbol (auto-download)</Label>
						<div class="relative flex gap-2">
							<Input
								id="bt-symbol"
								type="text"
								placeholder="e.g. BTC-USD, RY.TO, AAPL"
								bind:value={symbolInput}
								oninput={onSymbolInput}
								onkeydown={(e) => e.key === 'Enter' && useCustomSymbol()}
								onblur={() => setTimeout(() => (showMatches = false), 150)}
							/>
							<Button size="sm" variant="secondary" class="whitespace-nowrap" onclick={useCustomSymbol}>
								Use
							</Button>
							{#if showMatches && matches.length}
								<div
									class="absolute top-full left-0 right-[68px] z-20 mt-1 overflow-hidden rounded-lg border bg-popover shadow-md"
								>
									{#each matches as m (m.symbol)}
										<button
											type="button"
											class="flex w-full flex-col items-start gap-0.5 px-2.5 py-1.5 text-left hover:bg-accent"
											onmousedown={(e) => e.preventDefault()}
											onclick={() => pickMatch(m.symbol)}
										>
											<span class="text-sm font-semibold">{m.symbol}</span>
											<span class="text-[11px] text-muted-foreground">
												{m.name}{m.group ? ` · ${m.group}` : ''}
											</span>
										</button>
									{/each}
								</div>
							{/if}
						</div>
					</div>

					{#if !symbolCached && symbol}
						<p class="rounded-md border border-warn/30 bg-warn/12 px-2.5 py-2 text-xs text-warn">
							'{symbol}' is new — it will be downloaded from Yahoo automatically on run.
						</p>
					{/if}

					<div class="grid gap-2">
						<Label for="bt-strategy">Strategy</Label>
						<Select
							type="single"
							items={STRATEGY_ITEMS}
							value={strategyName}
							onValueChange={(v) => {
								strategyName = v;
								onStrategyChange();
							}}
						>
							<SelectTrigger id="bt-strategy" class="w-full">
								<SelectValue placeholder="Select a strategy" />
							</SelectTrigger>
							<SelectContent>
								{#each STRATEGY_ITEMS as it (it.value)}
									<SelectItem value={it.value}>{it.label}</SelectItem>
								{/each}
							</SelectContent>
						</Select>
					</div>
				</div>
			</SectionCard>

			{#if schema.length}
				<SectionCard title="Parameters">
					<div class="grid gap-4">
						{#each schema as p (p.key)}
							<div class="grid gap-2">
								<Label for={`bt-param-${p.key}`}>{p.label || p.key}</Label>
								{#if p.type === 'select'}
									<Select
										type="single"
										items={p.options.map((o) => ({ value: o, label: o }))}
										bind:value={params[p.key]}
									>
										<SelectTrigger id={`bt-param-${p.key}`} class="w-full">
											<SelectValue />
										</SelectTrigger>
										<SelectContent>
											{#each p.options as opt (opt)}
												<SelectItem value={opt}>{opt}</SelectItem>
											{/each}
										</SelectContent>
									</Select>
								{:else}
									<Input
										id={`bt-param-${p.key}`}
										type="number"
										step="any"
										bind:value={params[p.key]}
									/>
								{/if}
							</div>
						{/each}
					</div>
				</SectionCard>
			{/if}

			<SectionCard title="Window &amp; capital">
				<div class="grid gap-4">
					<div class="grid grid-cols-2 gap-4">
						<div class="grid gap-2">
							<Label for="bt-start">Start</Label>
							<Input id="bt-start" type="date" bind:value={start} />
						</div>
						<div class="grid gap-2">
							<Label for="bt-end">End</Label>
							<Input id="bt-end" type="date" bind:value={end} />
						</div>
					</div>
					<div class="grid gap-2">
						<Label for="bt-capital">Capital</Label>
						<Input id="bt-capital" type="number" bind:value={initialCapital} />
					</div>
					<div class="grid gap-2">
						<Label for="bt-benchmark">Benchmark ticker</Label>
						<Input id="bt-benchmark" bind:value={benchmark}
							placeholder="Traded symbol" aria-describedby="bt-benchmark-help" />
						<p id="bt-benchmark-help" class="text-xs text-muted-foreground">
							Leave blank to compare with buying and holding the traded symbol.
						</p>
					</div>
				</div>
			</SectionCard>

			<SectionCard title="Costs &amp; execution">
				<div class="grid gap-4">
					<div class="grid grid-cols-2 gap-4">
						<div class="grid gap-2">
							<Label for="bt-commission-pct">Commission %</Label>
							<Input id="bt-commission-pct" type="number" step="0.0001" bind:value={commissionPct} />
						</div>
						<div class="grid gap-2">
							<Label for="bt-slippage">Slippage bps</Label>
							<Input id="bt-slippage" type="number" bind:value={slippageBps} />
						</div>
						<div class="grid gap-2">
							<Label for="bt-commission">Comm / share</Label>
							<Input id="bt-commission" type="number" bind:value={commission} />
						</div>
						<div class="grid gap-2">
							<Label for="bt-sizing">Sizing</Label>
							<Select type="single" items={SIZING_ITEMS} bind:value={sizingMode}>
								<SelectTrigger id="bt-sizing" class="w-full">
									<SelectValue />
								</SelectTrigger>
								<SelectContent>
									{#each SIZING_ITEMS as it (it.value)}
										<SelectItem value={it.value}>{it.label}</SelectItem>
									{/each}
								</SelectContent>
							</Select>
						</div>
					</div>
					<div class="grid gap-2">
						<Label for="bt-execution">Execution</Label>
						<Select type="single" items={EXECUTION_ITEMS} bind:value={execution}>
							<SelectTrigger id="bt-execution" class="w-full">
								<SelectValue />
							</SelectTrigger>
							<SelectContent>
								{#each EXECUTION_ITEMS as it (it.value)}
									<SelectItem value={it.value}>{it.label}</SelectItem>
								{/each}
							</SelectContent>
						</Select>
					</div>

					{#if sizingMode === 'fixed_fraction'}
						<div class="grid gap-2">
							<Label for="bt-fraction">Capital Fraction</Label>
							<Input id="bt-fraction" type="number" step="0.05" bind:value={sizingParams.fraction} />
						</div>
					{:else if sizingMode === 'fixed_capital'}
						<div class="grid gap-2">
							<Label for="bt-shares">Shares</Label>
							<Input id="bt-shares" type="number" bind:value={sizingParams.shares} />
						</div>
					{:else}
						<div class="grid gap-2">
							<Label for="bt-risk-pct">Risk % equity / trade</Label>
							<Input
								id="bt-risk-pct"
								type="number"
								bind:value={sizingParams.risk_pct_of_equity}
							/>
						</div>
					{/if}
				</div>
			</SectionCard>

			<SectionCard title="Risk management">
				<Collapsible bind:open={riskOpen}>
					<CollapsibleTrigger
						class="flex w-full items-center justify-between rounded-lg border bg-muted px-3 py-2 text-xs font-semibold uppercase tracking-wider text-muted-foreground hover:text-foreground"
					>
						<span>Risk controls</span>
						<span class="text-[11px]">{riskOpen ? '▾' : '▸'}</span>
					</CollapsibleTrigger>
					<CollapsibleContent>
						<div class="pt-3">
							<div class="flex items-center gap-2">
								<Checkbox id="bt-risk-enabled" bind:checked={riskEnabled} />
								<Label for="bt-risk-enabled" class="text-[13px] font-normal">
									Enable stops &amp; kill-switch
								</Label>
							</div>
							{#if riskEnabled}
								<div class="mt-3 grid grid-cols-2 gap-4">
									<div class="grid gap-2">
										<Label for="bt-stop-loss">Stop Loss %</Label>
										<Input id="bt-stop-loss" type="number" bind:value={riskParams.stop_loss_pct} />
									</div>
									<div class="grid gap-2">
										<Label for="bt-take-profit">Take Profit %</Label>
										<Input
											id="bt-take-profit"
											type="number"
											bind:value={riskParams.take_profit_pct}
										/>
									</div>
									<div class="grid gap-2">
										<Label for="bt-trailing">Trailing %</Label>
										<Input
											id="bt-trailing"
											type="number"
											bind:value={riskParams.trailing_stop_pct}
										/>
									</div>
									<div class="grid gap-2">
										<Label for="bt-max-dd">Max DD halt %</Label>
										<Input
											id="bt-max-dd"
											type="number"
											bind:value={riskParams.max_drawdown_pct}
										/>
									</div>
									<div
										class="grid gap-2"
										title="Exit at entry ∓ N×ATR (volatility-aware stop; overrides fixed % stop when set)"
									>
										<Label for="bt-atr">ATR stop (×ATR)</Label>
										<Input
											id="bt-atr"
											type="number"
											step="0.5"
											min="0"
											bind:value={riskParams.atr_stop_mult}
										/>
									</div>
									<div class="grid gap-2" title="Force-close the trade after N calendar days in it">
										<Label for="bt-time-exit">Time exit (days)</Label>
										<Input
											id="bt-time-exit"
											type="number"
											min="0"
											bind:value={riskParams.time_exit_days}
										/>
									</div>
									<div
										class="grid gap-2"
										title="Move stop to breakeven after the trade reaches N×R (R = initial stop distance)"
									>
										<Label for="bt-breakeven">Breakeven after ×R</Label>
										<Input
											id="bt-breakeven"
											type="number"
											step="0.5"
											min="0"
											bind:value={riskParams.breakeven_r}
										/>
									</div>
									<div class="grid gap-2" title="Bars to stay flat after the kill-switch triggers">
										<Label for="bt-cooldown">Cooldown (bars)</Label>
										<Input
											id="bt-cooldown"
											type="number"
											min="0"
											bind:value={riskParams.cooldown_bars}
										/>
									</div>
								</div>
							{/if}
						</div>
					</CollapsibleContent>
				</Collapsible>
			</SectionCard>

			<div class="space-y-2">
				<Button class="w-full" onclick={run} disabled={running || loadingMeta}>
					{running ? 'Running backtest…' : 'Run Backtest'}
				</Button>
				<Button
					class="w-full"
					variant="secondary"
					onclick={runMultiframe}
					disabled={running || loadingMeta}
					title="Run this strategy on 1D/5D/1W/1M bars and majority-vote a daily ensemble"
				>
					{running ? 'Running…' : 'Run multi-timeframe ensemble'}
				</Button>
			</div>

			<SectionCard title="Intraday" description="Uses the strategy selected above.">
				<div class="grid grid-cols-2 gap-4">
					<div class="grid gap-2">
						<Label for="bt-intraday-interval">Interval</Label>
						<Select type="single" items={INTERVAL_ITEMS} bind:value={intradayInterval}>
							<SelectTrigger id="bt-intraday-interval" class="w-full">
								<SelectValue />
							</SelectTrigger>
							<SelectContent>
								{#each INTERVAL_ITEMS as it (it.value)}
									<SelectItem value={it.value}>{it.label}</SelectItem>
								{/each}
							</SelectContent>
						</Select>
					</div>
					<div class="grid gap-2">
						<Label for="bt-intraday-period">Lookback</Label>
						<Select type="single" items={PERIOD_ITEMS} bind:value={intradayPeriod}>
							<SelectTrigger id="bt-intraday-period" class="w-full">
								<SelectValue />
							</SelectTrigger>
							<SelectContent>
								{#each PERIOD_ITEMS as it (it.value)}
									<SelectItem value={it.value}>{it.label}</SelectItem>
								{/each}
							</SelectContent>
						</Select>
					</div>
				</div>
				<Button
					class="mt-3 w-full"
					size="sm"
					onclick={runIntraday}
					disabled={running || loadingMeta}
				>
					{running ? 'Running…' : `Run on ${intradayInterval} bars (${intradayPeriod})`}
				</Button>
				<p class="mt-2 text-[11px] text-muted-foreground">
					Yahoo caps intraday history (1m ≈ 7 days, 1h ≈ 730 days). Uses the strategy selected above.
				</p>
			</SectionCard>
		</div>

		<!-- ------------------------------------------------------------ results -->
		<div class="min-w-0">
			<AsyncState loading={running && !result} error="" retry={run}>
				{#if result}
					<div class="mb-4 flex flex-wrap items-center justify-end gap-2">
						<Select type="single" items={EXPORT_ITEMS} bind:value={exportKind}>
							<SelectTrigger id="bt-export-kind" size="sm" class="w-[170px]">
								<SelectValue />
							</SelectTrigger>
							<SelectContent>
								{#each EXPORT_ITEMS as it (it.value)}
									<SelectItem value={it.value}>{it.label}</SelectItem>
								{/each}
							</SelectContent>
						</Select>
						<Button
							size="sm"
							variant="secondary"
							onclick={() => exportCsv(exportKind)}
							title="Download as CSV"
						>
							Export CSV
						</Button>
						<Button size="sm" variant="secondary" onclick={saveRun} disabled={saving}>
							{saving ? 'Saving…' : 'Save run to library'}
						</Button>
						<Button size="sm" onclick={askSaveStrategy} disabled={saving}>
							Save as strategy
						</Button>
					</div>

					<div class="grid gap-3 sm:grid-cols-2 lg:grid-cols-3 xl:grid-cols-4">
						{#each metrics as m (m.key)}
							<StatCard
								label={m.label}
								value={m.fmt(result.metrics[m.key])}
								tone={metricTone(m.key, result.metrics[m.key])}
							/>
						{/each}
					</div>

					<SectionCard
						title="Equity curve vs {result.benchmark_symbol ?? result.symbol} buy and hold"
						class="mt-6"
					>
						{#if result.data_coverage}
							<div class="mb-3 space-y-1 text-sm text-muted-foreground">
								{#each Object.entries(result.data_coverage) as [kind, coverage] (kind)}
									<p>{coverage.symbol} data from {coverage.first_session} to {coverage.last_session}
										· {coverage.bars} bars</p>
									{#each coverage.warnings as warning (warning)}
										<p class="text-warn">{warning}</p>
									{/each}
								{/each}
							</div>
						{/if}
						{#snippet actions()}
							<Button
								size="sm"
								variant="secondary"
								onclick={() =>
									exportChartPng(equityChartRef, `axiom-${result.symbol}-equity`)}
								title="Export chart as PNG"
							>
								Export PNG
							</Button>
						{/snippet}
						<Chart bind:this={equityChartRef} option={equityOption} key={themeTick} height="360px" />
					</SectionCard>

					{#if multiResult}
						<SectionCard
							title="Multi-timeframe ensemble — {multiResult.freqs.join(' + ')}"
							class="mt-6"
						>
							<div class="grid gap-3 sm:grid-cols-2 xl:grid-cols-4">
								<StatCard
									label="Ensemble return"
									value={fmtPct(multiResult.metrics.total_return)}
									tone={multiResult.metrics.total_return >= 0 ? 'gain' : 'loss'}
									sub="voted daily signals"
								/>
								<StatCard
									label="Ensemble Sharpe"
									value={fmtNum(multiResult.metrics.sharpe, 2)}
									sub="vol {fmtPct(multiResult.metrics.annual_vol)}"
								/>
								<StatCard
									label="Max drawdown"
									value={fmtPct(multiResult.metrics.max_drawdown)}
									tone="loss"
									sub="ensemble curve"
								/>
								<StatCard
									label="Frames"
									value={fmtNum(multiResult.frames.length, 0)}
									sub={multiResult.freqs.join(', ')}
								/>
							</div>
							<Chart option={multiEquityOption} key={themeTick} height="300px" />
							<div class="mt-4 mb-2 flex flex-wrap items-center justify-between gap-2">
								<h4 class="text-sm font-semibold">Per-frame results</h4>
								<span class="text-xs text-muted-foreground">
									bars: 1D=daily · 5D=weekly · 1W=weekly end · ME=month end
								</span>
							</div>
							<Table>
								<TableHeader>
									<TableRow>
										<TableHead>Freq</TableHead>
										<TableHead class="text-right">Bars</TableHead>
										<TableHead class="text-right">Trades</TableHead>
										<TableHead class="text-right">Return</TableHead>
										<TableHead class="text-right">CAGR</TableHead>
										<TableHead class="text-right">Sharpe</TableHead>
										<TableHead class="text-right">Sortino</TableHead>
										<TableHead class="text-right">Max DD</TableHead>
										<TableHead class="text-right">Win %</TableHead>
									</TableRow>
								</TableHeader>
								<TableBody>
									{#each multiResult.frames as f (f.freq)}
										<TableRow>
											<TableCell class="whitespace-nowrap">{f.freq}</TableCell>
											<TableCell class="tnum text-right">{fmtNum(f.bars, 0)}</TableCell>
											<TableCell class="tnum text-right">{fmtNum(f.trades, 0)}</TableCell>
											<TableCell
												class="tnum text-right {f.metrics.total_return >= 0
													? 'text-gain'
													: 'text-loss'}"
											>
												{fmtPct(f.metrics.total_return)}
											</TableCell>
											<TableCell class="tnum text-right">{fmtPct(f.metrics.cagr)}</TableCell>
											<TableCell class="tnum text-right">{fmtNum(f.metrics.sharpe, 2)}</TableCell>
											<TableCell class="tnum text-right">{fmtNum(f.metrics.sortino, 2)}</TableCell>
											<TableCell class="tnum text-right text-loss">
												{fmtPct(f.metrics.max_drawdown)}
											</TableCell>
											<TableCell class="tnum text-right">{fmtPct(f.metrics.win_rate)}</TableCell>
										</TableRow>
									{/each}
								</TableBody>
							</Table>
							<div class="mt-4">
								<h4 class="mb-1.5 text-sm font-semibold">Daily vote (agreeing frames)</h4>
								<Chart option={multiVoteOption} key={themeTick} height="200px" />
							</div>
						</SectionCard>
					{/if}

					{#if intradayResult}
						<SectionCard
							title="Intraday backtest — {intradayResult.interval} bars, {intradayResult.period} lookback ({fmtNum(
								intradayResult.rows,
								0
							)} bars)"
							class="mt-6"
						>
							<div class="grid gap-3 sm:grid-cols-2 xl:grid-cols-4">
								<StatCard
									label="Return"
									value={fmtPct(intradayResult.metrics.total_return)}
									tone={intradayResult.metrics.total_return >= 0 ? 'gain' : 'loss'}
									sub={intradayResult.symbol}
								/>
								<StatCard
									label="Sharpe"
									value={fmtNum(intradayResult.metrics.sharpe, 2)}
									sub="sortino {fmtNum(intradayResult.metrics.sortino, 2)}"
								/>
								<StatCard
									label="Max DD"
									value={fmtPct(intradayResult.metrics.max_drawdown)}
									tone="loss"
									sub="win rate {fmtPct(intradayResult.metrics.win_rate)}"
								/>
								<StatCard
									label="Trades"
									value={fmtNum(intradayResult.trades.length, 0)}
									sub={intradayResult.strategy}
								/>
							</div>
							<Chart option={intradayOption} key={themeTick} height="300px" />
							{#if intradayResult.trades.length}
								<div class="mt-3">
									<Table>
										<TableHeader>
											<TableRow>
												<TableHead>Entry</TableHead>
												<TableHead>Exit</TableHead>
												<TableHead>Side</TableHead>
												<TableHead class="text-right">Size</TableHead>
												<TableHead class="text-right">Entry px</TableHead>
												<TableHead class="text-right">Exit px</TableHead>
												<TableHead class="text-right">P/L</TableHead>
												<TableHead class="text-right">P/L %</TableHead>
											</TableRow>
										</TableHeader>
										<TableBody>
											{#each intradayResult.trades.slice(0, 50) as t (t.entry_date + t.exit_date)}
												<TableRow>
													<TableCell class="text-xs">{t.entry_date}</TableCell>
													<TableCell class="text-xs">{t.exit_date}</TableCell>
													<TableCell>{t.side}</TableCell>
													<TableCell class="tnum text-right">{fmtNum(t.size, 0)}</TableCell>
													<TableCell class="tnum text-right">
														{fmtNum(t.entry_price, 2)}
													</TableCell>
													<TableCell class="tnum text-right">
														{fmtNum(t.exit_price, 2)}
													</TableCell>
													<TableCell
														class="tnum text-right {t.pnl >= 0 ? 'text-gain' : 'text-loss'}"
													>
														{fmtMoney(t.pnl)}
													</TableCell>
													<TableCell class="tnum text-right">{fmtPct(t.pnl_pct)}</TableCell>
												</TableRow>
											{/each}
										</TableBody>
									</Table>
								</div>
							{/if}
						</SectionCard>
					{/if}

					{#if priceDates.length && result.trades.length}
						<SectionCard title="Price &amp; trades ({result.symbol})" class="mt-6">
							<Chart option={priceOption} key={themeTick} height="380px" />
						</SectionCard>
					{/if}

					{#if beatStats}
						<div class="mt-6 grid gap-4 sm:grid-cols-2 lg:grid-cols-4">
							<StatCard
								label="Days beating benchmark"
								value="{fmtNum(beatStats.beat, 0)}/{fmtNum(beatStats.n, 0)}"
								sub="{fmtPct(beatStats.n ? 1 - beatStats.rate : null)} of days behind"
							/>
							<StatCard
								label="Beat rate"
								value={beatStats.rate == null ? '—' : fmtPct(beatStats.rate)}
								tone={beatStats.rate == null ? 'neutral' : beatStats.rate >= 0.5 ? 'gain' : 'loss'}
								sub="daily returns vs SPY"
							/>
							<StatCard
								label="Best month"
								value={fmtPct(result.metrics.best_month)}
								tone="gain"
								sub="worst {fmtPct(result.metrics.worst_month)}"
							/>
							<StatCard
								label="Final equity"
								value={fmtMoney(result.metrics.final_equity)}
								sub="{fmtPct(result.metrics.total_return)} total"
							/>
						</div>
					{/if}

					{#if result.monthly && result.monthly.length}
						<SectionCard title="Monthly returns ({result.monthly.length} months)" class="mt-6">
							<MonthlyHeatmap data={result.monthly} />
						</SectionCard>
					{/if}

					{#if result.yearly && result.yearly.length}
						<div class="mt-6 grid gap-4 lg:grid-cols-2">
							<SectionCard title="Yearly returns" flush>
								<ScrollArea class="h-[340px]">
									<Table>
										<TableHeader>
											<TableRow>
												<TableHead>Year</TableHead>
												<TableHead class="text-right">Strategy</TableHead>
												<TableHead class="text-right">Benchmark</TableHead>
												<TableHead class="text-right">Alpha</TableHead>
											</TableRow>
										</TableHeader>
										<TableBody>
											{#each result.yearly as y (y.year)}
												<TableRow>
													<TableCell class="tnum">{y.year}</TableCell>
													<TableCell
														class="tnum text-right {y.return >= 0 ? 'text-gain' : 'text-loss'}"
													>
														{fmtPct(y.return)}
													</TableCell>
													<TableCell class="tnum text-right">{fmtPct(y.benchmark)}</TableCell>
													<TableCell
														class="tnum text-right {y.return - y.benchmark >= 0
															? 'text-gain'
															: 'text-loss'}"
													>
														{fmtSigned(y.return - y.benchmark, 1)}%
													</TableCell>
												</TableRow>
											{/each}
										</TableBody>
									</Table>
								</ScrollArea>
							</SectionCard>

							<SectionCard title="Underwater episodes ({result.underwater?.length ?? 0})" flush>
								{#if result.underwater?.length}
									<ScrollArea class="h-[340px]">
										<Table>
											<TableHeader>
												<TableRow>
													<TableHead>Start</TableHead>
													<TableHead>End</TableHead>
													<TableHead class="text-right">Max DD</TableHead>
													<TableHead class="text-right">Days</TableHead>
												</TableRow>
											</TableHeader>
											<TableBody>
												{#each result.underwater as u (u.start + u.max_dd)}
													<TableRow>
														<TableCell class="text-xs">{u.start}</TableCell>
														<TableCell class="text-xs">{u.end || '—'}</TableCell>
														<TableCell class="tnum text-right text-loss">
															{fmtPct(u.max_dd)}
														</TableCell>
														<TableCell class="tnum text-right">{fmtNum(u.days, 0)}</TableCell>
													</TableRow>
												{/each}
											</TableBody>
										</Table>
									</ScrollArea>
								{:else}
									<EmptyState
										title="No drawdown episodes"
										description="The equity curve never went underwater over this window."
									/>
								{/if}
							</SectionCard>
						</div>
					{/if}

					{#if result.regimes?.length}
						<SectionCard title="Regime breakdown" class="mt-6" flush>
							<Table>
								<TableHeader>
									<TableRow>
										<TableHead>Regime</TableHead>
										<TableHead class="text-right">Days</TableHead>
										<TableHead class="text-right">Share</TableHead>
										<TableHead class="text-right">Avg daily ret</TableHead>
										<TableHead class="text-right">Ann. vol</TableHead>
									</TableRow>
								</TableHeader>
								<TableBody>
									{#each result.regimes as r (r.regime)}
										<TableRow>
											<TableCell>{r.regime}</TableCell>
											<TableCell class="tnum text-right">{fmtNum(r.n_days, 0)}</TableCell>
											<TableCell class="tnum text-right">{fmtPct(r.share)}</TableCell>
											<TableCell
												class="tnum text-right {r.avg_daily >= 0 ? 'text-gain' : 'text-loss'}"
											>
												{fmtPct(r.avg_daily)}
											</TableCell>
											<TableCell class="tnum text-right">{fmtPct(r.vol_ann)}</TableCell>
										</TableRow>
									{/each}
								</TableBody>
							</Table>
						</SectionCard>
					{/if}

					<div class="mt-6 grid gap-4 lg:grid-cols-3">
						<SectionCard title="Drawdown">
							<Chart option={drawdownOption} key={themeTick} height="240px" />
						</SectionCard>
						<SectionCard title="Position exposure">
							<Chart option={exposureOption} key={themeTick} height="240px" />
						</SectionCard>
						<SectionCard title="Trade P&amp;L distribution">
							{#if pnlHist.length}
								<Chart option={pnlOption} key={themeTick} height="240px" />
							{:else}
								<EmptyState title="No trades to chart" />
							{/if}
						</SectionCard>
					</div>

					{#if result.trades.length}
						<SectionCard title="Trades ({result.trades.length})" class="mt-6" flush>
							<ScrollArea class="h-[340px]">
								<Table>
									<TableHeader>
										<TableRow>
											<TableHead>Entry</TableHead>
											<TableHead>Exit</TableHead>
											<TableHead>Side</TableHead>
											<TableHead class="text-right">Size</TableHead>
											<TableHead class="text-right">Entry</TableHead>
											<TableHead class="text-right">Exit</TableHead>
											<TableHead class="text-right">P&amp;L</TableHead>
											<TableHead class="text-right">P&amp;L %</TableHead>
											<TableHead class="text-right">Days</TableHead>
											<TableHead>Exit reason</TableHead>
										</TableRow>
									</TableHeader>
									<TableBody>
										{#each result.trades as t (t.entry_date + t.exit_date + t.size)}
											<TableRow>
												<TableCell class="text-xs">{t.entry_date}</TableCell>
												<TableCell class="text-xs">{t.exit_date}</TableCell>
												<TableCell>
													<StatusBadge tone={t.side === 'LONG' ? 'gain' : 'loss'}>
														{t.side}
													</StatusBadge>
												</TableCell>
												<TableCell class="tnum text-right">{fmtNum(t.size, 2)}</TableCell>
												<TableCell class="tnum text-right">{fmtNum(t.entry_price, 2)}</TableCell>
												<TableCell class="tnum text-right">{fmtNum(t.exit_price, 2)}</TableCell>
												<TableCell
													class="tnum text-right {t.pnl >= 0 ? 'text-gain' : 'text-loss'}"
												>
													{fmtMoney(t.pnl)}
												</TableCell>
												<TableCell
													class="tnum text-right {t.pnl >= 0 ? 'text-gain' : 'text-loss'}"
												>
													{fmtPct(t.pnl_pct)}
												</TableCell>
												<TableCell class="tnum text-right">
													{fmtNum(t.duration_days, 0)}
												</TableCell>
												<TableCell>
													{#if t.exit_reason && t.exit_reason !== 'signal'}
														<StatusBadge tone="warn">{t.exit_reason}</StatusBadge>
													{:else}
														<span class="text-[11px] text-muted-foreground">signal</span>
													{/if}
												</TableCell>
											</TableRow>
										{/each}
									</TableBody>
								</Table>
							</ScrollArea>
						</SectionCard>
					{/if}
				{:else}
					<EmptyState
						title="No backtest run yet"
						description="Configure parameters on the left and click Run Backtest to see results."
					/>
				{/if}
			</AsyncState>
		</div>
	</div>
</div>

<Dialog bind:open={saveOpen}>
	<DialogContent>
		<DialogHeader>
			<DialogTitle>Save as strategy</DialogTitle>
			<DialogDescription>
				Name this configuration — it joins the Strategy Library with its performance history.
			</DialogDescription>
		</DialogHeader>
		<div class="grid gap-2 py-2">
			<Label for="bt-save-name">Name</Label>
			<Input id="bt-save-name" bind:value={saveName} placeholder="SPY · sma_cross" />
		</div>
		<DialogFooter>
			<Button variant="outline" onclick={() => (saveOpen = false)}>Cancel</Button>
			<Button onclick={confirmSaveStrategy} disabled={saving || !saveName.trim()}>
				{saving ? 'Saving…' : 'Save strategy'}
			</Button>
		</DialogFooter>
	</DialogContent>
</Dialog>

