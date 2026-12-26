<script>
	import { onMount } from 'svelte';
	import { api } from '$lib/api';
	import Chart from '$lib/components/Chart.svelte';
	import { fmtMoney, fmtNum, fmtPct, fmtSigned } from '$lib/format';
	import { cn } from '$lib/utils.js';
	import { baseOption, chartTokens, cssVar } from '$lib/chart-theme.js';
	import PageHeader from '$lib/components/app/page-header.svelte';
	import SectionCard from '$lib/components/app/section-card.svelte';
	import StatCard from '$lib/components/app/stat-card.svelte';
	import StatusBadge from '$lib/components/app/status-badge.svelte';
	import EmptyState from '$lib/components/app/empty-state.svelte';
	import { Button } from '$lib/components/ui/button/index.js';
	import { Input } from '$lib/components/ui/input/index.js';
	import { Label } from '$lib/components/ui/label/index.js';
	import { ScrollArea } from '$lib/components/ui/scroll-area/index.js';
	import {
		Select,
		SelectContent,
		SelectItem,
		SelectTrigger,
		SelectValue
	} from '$lib/components/ui/select/index.js';
	import {
		Tabs,
		TabsContent,
		TabsList,
		TabsTrigger
	} from '$lib/components/ui/tabs/index.js';
	import {
		Table,
		TableBody,
		TableCell,
		TableHead,
		TableHeader,
		TableRow
	} from '$lib/components/ui/table/index.js';

	// Every tab this page has ever had, in the order they were presented.
	const TABS = [
		['walk', 'Walk-Forward'],
		['sweep', 'Parameter Sweep'],
		['tt', 'Train/Test'],
		['corr', 'Correlation'],
		['compare', 'Compare'],
		['screen', 'Screener'],
		['mc', 'Monte Carlo'],
		['retire', 'Retirement'],
		['curvefit', 'Curve-Fit'],
		['scen', 'Scenarios'],
		['decide', 'Decision Tools'],
		['refit', 'Refit WF'],
		['sig', 'Significance'],
		['ens', 'Ensemble'],
		['port', 'Portfolio'],
		['stress', 'Stress'],
		['regimes', 'Regimes'],
		['grading', 'Plan Grading'],
		['attribution', 'Attribution']
	];

	let strategies = $state([]);
	let correlations = $state(['SPY', 'QQQ', 'RY.TO', 'TD.TO', 'AAPL', 'NVDA', '^NDX', 'GLD']);
	let loadingMeta = $state(true);
	let error = $state('');

	let symbol = $state('SPY');
	let strategyName = $state('sma_cross');
	let params = $state({});
	let schema = $state([]);
	let nWindows = $state(4);

	// results
	let walk = $state(null);
	let sweep = $state(null);
	let corr = $state(null);
	let corrRoll = $state(null);
	let mc = $state(null);
	let tt = $state(null);
	let compareR = $state(null);
	let screenerR = $state(null);
	let activeTab = $state('walk');
	let running = $state({
		walk: false,
		sweep: false,
		corr: false,
		roll: false,
		mc: false,
		compare: false,
		screener: false,
		tt: false,
		retire: false,
		curvefit: false,
		scen: false,
		decide: false
	});
	let sq = $state(null);
	let kelly = $state(null);
	let recov = $state(null);

	// batch 2 (feature #57/#56/#55/#62/#63/#65) state
	let refit = $state(null);
	let sig = $state(null);
	let pbo = $state(null);
	let ens = $state(null);
	let port = $state(null);
	let stress = $state(null);
	let dividends = $state(null);
	let runningRefit = $state(false);
	let runningSig = $state(false);
	let runningEns = $state(false);
	let runningPort = $state(false);
	let runningStress = $state(false);
	let runningDiv = $state(false);
	let refitParam = $state('fast');
	let refitValues = $state('10,20,30,40,50');
	let refitWindows = $state(4);
	let wfhm = $state(null);
	let runningHm = $state(false);
	let hmParam = $state('fast');
	let hmValues = $state('10,20,30,40,50,60,75,90');
	let regimes = $state(null);
	let runningReg = $state(false);
	let regStates = $state(3);
	let sigTrials = $state(10);
	let pboValues = $state('10,20,30,40,50');
	let ensStrategies = $state('sma_cross,ema_cross,momentum,golden_cross');
	let ensMethod = $state('inverse_vol');
	let portSymbols = $state('SPY,QQQ,AAPL,MSFT,NVDA');
	let stVol = $state(1.5);
	let stFee = $state(5);
	let stSlippage = $state(5);
	let stCrashPct = $state(25);
	let stCrashDays = $state(40);

	// plan grading (closed-loop feedback)
	let grading = $state(null);
	let gradingError = $state('');
	let gradingLoading = $state(false);
	let gradingActive = $state('');

	// P&L attribution (feature #6)
	let attribution = $state(null);
	let attributionError = $state('');
	let attributionLoading = $state(false);
	let attributionDays = $state(30);

	// applyTheme() toggles the `dark` class on <html>; bump a tick so chart options
	// are rebuilt and re-read the chart tokens.
	let themeTick = $state(0);
	onMount(() => {
		const mo = new MutationObserver(() => themeTick++);
		mo.observe(document.documentElement, { attributes: true, attributeFilter: ['class', 'data-base'] });
		return () => mo.disconnect();
	});

	async function fetchJson(path) {
		const res = await fetch(`/api${path}`);
		if (!res.ok) {
			let detail = `HTTP ${res.status}`;
			try {
				const body = await res.json();
				if (body?.detail)
					detail = typeof body.detail === 'string' ? body.detail : JSON.stringify(body.detail);
			} catch {
				/* ignore */
			}
			throw new Error(detail);
		}
		return res.json();
	}

	async function runGrading() {
		gradingError = '';
		gradingLoading = true;
		try {
			grading = await fetchJson('/grading/overview');
			if (grading?.strategies?.length) gradingActive = grading.strategies[0].name;
		} catch (e) {
			gradingError = e.message || 'Failed to load plan grading.';
		} finally {
			gradingLoading = false;
		}
	}

	async function runAttribution() {
		attributionError = '';
		attributionLoading = true;
		try {
			attribution = await fetchJson(`/attribution?days=${attributionDays}`);
		} catch (e) {
			attributionError = e.message || 'Failed to load P&L attribution.';
		} finally {
			attributionLoading = false;
		}
	}

	function gradingDates() {
		if (!grading?.strategies?.length) return [];
		const dates = new Set();
		for (const s of grading.strategies) for (const p of s.curve) dates.add(p.date);
		return [...dates].sort();
	}

	function parseStrategies(str) {
		return str
			.split(',')
			.map((s) => s.trim())
			.filter(Boolean)
			.map((name) => ({ strategy: name, strategy_params: stratDefaults(name) }));
	}

	async function runRefit() {
		error = '';
		runningRefit = true;
		try {
			refit = await api.walkforwardRefit({
				symbol,
				strategy: strategyName,
				strategy_params: params,
				param_key: refitParam,
				values: refitValues.split(',').map(Number).filter((n) => !isNaN(n)),
				start: '2000-01-01',
				end: '2026-12-31',
				n_windows: refitWindows,
				initial_capital: 100000,
				commission_pct: 0.001,
				slippage_bps: 1
			});
		} catch (e) {
			error = e.message;
		} finally {
			runningRefit = false;
		}
	}

	async function runSig() {
		error = '';
		runningSig = true;
		try {
			const payload = {
				symbol: sweepSymbol,
				strategy: strategyName,
				strategy_params: stratDefaults(strategyName),
				start: '2010-01-01',
				end: '2026-12-31',
				n_trials: sigTrials,
				initial_capital: 100000
			};
			const [a, b] = await Promise.all([
				api.significance(payload),
				api.pbo({
					...payload,
					param_key: refitParam,
					values: pboValues.split(',').map(Number).filter((n) => !isNaN(n))
				})
			]);
			sig = a;
			pbo = b;
		} catch (e) {
			error = e.message;
		} finally {
			runningSig = false;
		}
	}

	async function runEns() {
		error = '';
		runningEns = true;
		try {
			ens = await api.ensemble({
				symbol,
				strategies: parseStrategies(ensStrategies),
				start: '2010-01-01',
				end: '2026-12-31',
				initial_capital: 100000,
				method: ensMethod,
				commission_pct: 0.001,
				slippage_bps: 1
			});
		} catch (e) {
			error = e.message;
		} finally {
			runningEns = false;
		}
	}

	async function runPort() {
		error = '';
		runningPort = true;
		try {
			port = await api.portfolioConstruction({
				symbols: portSymbols
					.split(',')
					.map((s) => s.trim().toUpperCase())
					.filter(Boolean),
				start: '2015-01-01',
				end: '2026-12-31',
				l2_gamma: 0.1
			});
		} catch (e) {
			error = e.message;
		} finally {
			runningPort = false;
		}
	}

	async function runStress() {
		error = '';
		runningStress = true;
		try {
			const payload = {
				symbol: sweepSymbol,
				strategy: strategyName,
				strategy_params: stratDefaults(strategyName),
				start: '2010-01-01',
				end: '2026-12-31',
				initial_capital: 100000,
				vol_multiplier: stVol,
				fee_multiplier: stFee,
				slippage_multiplier: stSlippage,
				crash_pct: stCrashPct,
				crash_days: stCrashDays,
				commission_pct: 0.001,
				slippage_bps: 1
			};
			const [a, b] = await Promise.all([
				api.stress(payload),
				api.dividends({ ...payload, strategy_params: stratDefaults(strategyName) })
			]);
			stress = a;
			dividends = b;
		} catch (e) {
			error = e.message;
		} finally {
			runningStress = false;
		}
	}

	async function runHm() {
		error = '';
		runningHm = true;
		try {
			wfhm = await api.walkforwardHeatmap({
				symbol,
				strategy: strategyName,
				strategy_params: params,
				param_key: hmParam,
				values: hmValues.split(',').map(Number).filter((n) => !isNaN(n)),
				start: '2000-01-01',
				end: '2026-12-31',
				n_windows: refitWindows,
				initial_capital: 100000,
				commission_pct: 0.001,
				slippage_bps: 1
			});
		} catch (e) {
			error = e.message;
		} finally {
			runningHm = false;
		}
	}

	async function runRegimes() {
		error = '';
		runningReg = true;
		try {
			regimes = await api.regimes({
				symbol: sweepSymbol,
				strategy: strategyName,
				strategy_params: stratDefaults(strategyName),
				start: '2010-01-01',
				end: '2026-12-31',
				n_states: regStates,
				initial_capital: 100000
			});
		} catch (e) {
			error = e.message;
		} finally {
			runningReg = false;
		}
	}

	async function runDecisionTools() {
		error = '';
		running.decide = true;
		const payload = {
			symbol: sweepSymbol,
			strategy: strategyName,
			strategy_params: stratDefaults(strategyName),
			start: '2010-01-01',
			end: '2026-08-10',
			initial_capital: 100000
		};
		try {
			const [a, b, c] = await Promise.all([
				api.signalQuality(payload),
				api.kelly(payload),
				api.recovery(payload)
			]);
			sq = a;
			kelly = b;
			recov = c;
		} catch (e) {
			error = e.message;
		} finally {
			running.decide = false;
		}
	}

	// A metric's SIGN is its meaning: better-than-zero is a gain, worse is a loss.
	function confTone(v) {
		if (v == null || isNaN(v)) return 'neutral';
		return v > 0 ? 'gain' : 'loss';
	}

	function pboTone(v) {
		if (v == null) return 'neutral';
		if (v < 0.35) return 'gain';
		if (v < 0.6) return 'warn';
		return 'loss';
	}

	function verdictTone(text) {
		if (text?.includes('Flat')) return 'gain';
		if (text?.includes('Peaked')) return 'loss';
		return 'warn';
	}

	function ruinTone(v) {
		if (v == null) return 'neutral';
		if (v > 0.1) return 'loss';
		if (v > 0.02) return 'warn';
		return 'gain';
	}

	// train / test control
	let ttParam = $state('fast');
	let ttValues = $state('10,20,30,40,50,60');
	let ttFrac = $state(0.6);

	// compare control
	let compareSymbols = $state('SPY,QQQ,GLD,RY.TO');
	let compareStrategies = $state('sma_cross,golden_cross,rsi');
	let primary = $state('sharpe');

	// monte carlo
	let mcSims = $state(200);
	let mcHorizon = $state(252);
	let mcCapital = $state(100000);

	// retirement solver
	let retire = $state(null);
	let retireGoal = $state(2000000);
	let retireYears = $state(20);
	let retireCapital = $state(250000);
	let retireMonthly = $state(1500);
	let retireSims = $state(400);
	let retireSymbol = $state('SPY');

	// curve-fit diagnostics
	let curvefit = $state(null);
	let cfParam = $state('fast');
	let cfValues = $state('10,15,20,25,30,40,50,75');

	// scenario replay
	let scen = $state(null);

	// sweep control
	let sweepSymbol = $state('SPY');
	let sweepParam = $state('fast');
	let sweepValues = $state('10,20,30,40,50');

	onMount(async () => {
		try {
			const [s, sym] = await Promise.all([api.strategies(), api.symbols()]);
			strategies = s.strategies || [];
			const cachedList = (sym.symbols || []).map((x) => x.symbol);
			if (cachedList.length) {
				const preferred = [
					'SPY',
					'QQQ',
					'^NDX',
					'RY.TO',
					'TD.TO',
					'BNS.TO',
					'SHOP.TO',
					'ENB.TO',
					'AAPL',
					'MSFT',
					'NVDA',
					'GLD'
				];
				correlations = preferred
					.filter((p) => cachedList.includes(p))
					.concat(cachedList.filter((c) => !preferred.includes(c)))
					.slice(0, 8);
			}
			if (strategies.length) onStrategyChange();
		} catch (e) {
			error = e.message;
		} finally {
			loadingMeta = false;
		}
	});

	function onStrategyChange() {
		const s = strategies.find((x) => x.name === strategyName);
		schema = s?.params_schema || [];
		const d = {};
		for (const p of schema) d[p.key] = p.default;
		params = d;
	}

	function stratDefaults(name) {
		const s = strategies.find((x) => x.name === name);
		const d = {};
		for (const p of s?.params_schema || []) d[p.key] = p.default;
		return d;
	}

	async function runWalk() {
		error = '';
		running.walk = true;
		try {
			walk = await api.walkforward({
				symbol,
				strategy: strategyName,
				strategy_params: params,
				start: '2000-01-01',
				end: '2026-12-31',
				n_windows: nWindows,
				initial_capital: 100000,
				commission_pct: 0.001,
				slippage_bps: 1
			});
		} catch (e) {
			error = e.message;
		} finally {
			running.walk = false;
		}
	}

	async function runSweep() {
		error = '';
		running.sweep = true;
		try {
			sweep = await api.sweep({
				symbol: sweepSymbol,
				strategy: strategyName,
				strategy_params: params,
				param_key: sweepParam,
				values: sweepValues.split(',').map(Number).filter((n) => !isNaN(n)),
				start: '2010-01-01',
				end: '2026-12-31',
				primary,
				initial_capital: 10000
			});
		} catch (e) {
			error = e.message;
		} finally {
			running.sweep = false;
		}
	}

	async function runCorr() {
		error = '';
		running.corr = true;
		try {
			corr = await api.correlation({
				symbols: correlations,
				start: '2015-01-01',
				end: '2026-12-31'
			});
		} catch (e) {
			error = e.message;
		} finally {
			running.corr = false;
		}
	}

	let corrWin = $state(63);
	async function runCorrRoll() {
		error = '';
		running.roll = true;
		try {
			corrRoll = await api.correlationRolling(
				{ symbols: correlations, start: '2015-01-01', end: '2026-12-31' },
				corrWin,
				5
			);
		} catch (e) {
			error = e.message;
		} finally {
			running.roll = false;
		}
	}

	async function runMC() {
		error = '';
		running.mc = true;
		try {
			mc = await api.montecarlo({
				symbol: sweepSymbol,
				strategy: strategyName,
				strategy_params: stratDefaults(strategyName),
				start: '2010-01-01',
				end: '2026-12-31',
				initial_capital: mcCapital,
				n_sims: mcSims,
				horizon_days: mcHorizon
			});
		} catch (e) {
			error = e.message;
		} finally {
			running.mc = false;
		}
	}

	async function runRetire() {
		error = '';
		running.retire = true;
		try {
			retire = await api.retirement({
				symbol: retireSymbol,
				goal_amount: retireGoal,
				years: retireYears,
				initial_capital: retireCapital,
				monthly_contribution: retireMonthly,
				n_sims: retireSims
			});
		} catch (e) {
			error = e.message;
		} finally {
			running.retire = false;
		}
	}

	async function runScen() {
		error = '';
		running.scen = true;
		try {
			scen = await api.scenarios({
				symbol: sweepSymbol,
				strategy: strategyName,
				strategy_params: stratDefaults(strategyName),
				start: '2010-01-01',
				end: '2026-12-31',
				initial_capital: mcCapital
			});
		} catch (e) {
			error = e.message;
		} finally {
			running.scen = false;
		}
	}

	async function runCurveFit() {
		error = '';
		running.curvefit = true;
		try {
			curvefit = await api.curvefit({
				symbol: sweepSymbol,
				strategy: strategyName,
				strategy_params: stratDefaults(strategyName),
				param_key: cfParam,
				values: cfValues
					.split(',')
					.map((v) => parseFloat(v.trim()))
					.filter((v) => !isNaN(v)),
				start: '2010-01-01',
				end: '2026-12-31',
				initial_capital: mcCapital
			});
		} catch (e) {
			error = e.message;
		} finally {
			running.curvefit = false;
		}
	}

	async function runCompare() {
		error = '';
		running.compare = true;
		try {
			compareR = await api.compare({
				symbols: compareSymbols
					.split(',')
					.map((s) => s.trim().toUpperCase())
					.filter(Boolean),
				strategies: compareStrategies
					.split(',')
					.map((s) => s.trim())
					.filter(Boolean),
				start: '2010-01-01',
				end: '2026-12-31',
				initial_capital: 10000,
				commission_pct: 0.001,
				slippage_bps: 1,
				primary
			});
		} catch (e) {
			error = e.message;
		} finally {
			running.compare = false;
		}
	}

	async function runScreener() {
		error = '';
		running.screener = true;
		try {
			screenerR = await api.screener({ symbols: [], lookback: 252 });
		} catch (e) {
			error = e.message;
		} finally {
			running.screener = false;
		}
	}

	async function runTt() {
		error = '';
		running.tt = true;
		try {
			tt = await api.traintest({
				symbol,
				strategy: strategyName,
				strategy_params: params,
				param_key: ttParam,
				values: ttValues.split(',').map(Number).filter((n) => !isNaN(n)),
				start: '2000-01-01',
				end: '2026-12-31',
				initial_capital: 100000,
				primary,
				train_frac: ttFrac
			});
		} catch (e) {
			error = e.message;
		} finally {
			running.tt = false;
		}
	}

	// ---------------------------------------------------------------- charts --
	// Every option is built from chart-theme.js when it is built, and every option
	// reads `themeTick` first so a theme toggle rebuilds the colours. No chart
	// colour, background, grid or tooltip colour is ever written literally.

	const compareOption = $derived.by(() => {
		if (!compareR) return null;
		themeTick;
		const t = chartTokens();
		const base = baseOption();
		return {
			...base,
			tooltip: {
				...base.tooltip,
				position: 'top',
				formatter: (p) => {
					const { matrix } = compareR;
					const val = p.value[2];
					return `${matrix.symbols[p.value[1]] || ''} × ${compareR.strategies[p.value[0]]}: ${val == null ? 'n/a' : Number(val).toFixed(3)}`;
				}
			},
			grid: { left: 8, right: 8, top: 16, bottom: 50, containLabel: true },
			xAxis: {
				...base.xAxis,
				data: compareR.strategies,
				axisLabel: { color: t.axis, fontSize: 10 },
				splitArea: { show: true, areaStyle: { color: [t.tooltipBg, t.grid] } }
			},
			yAxis: {
				...base.yAxis,
				type: 'category',
				data: compareR.matrix.symbols,
				axisLabel: { color: t.axis, fontSize: 10 },
				splitArea: { show: true, areaStyle: { color: [t.tooltipBg, t.grid] } }
			},
			visualMap: {
				min: -1,
				max: 1,
				calculable: true,
				orient: 'horizontal',
				left: 'center',
				bottom: 4,
				textStyle: { color: t.axis },
				// loss → neutral → gain, all from tokens
				inRange: { color: [t.loss, t.grid, t.gain] }
			},
			series: [
				{
					type: 'heatmap',
					data: compareR.matrix.rows.flatMap((row, i) =>
						compareR.strategies.map((s, j) => [j, i, row[s] ?? null])
					),
					label: {
						show: true,
						color: cssVar('--foreground', '#dbe4ee'),
						fontSize: 10,
						formatter: (p) => (p.value[2] == null ? '' : Number(p.value[2]).toFixed(2))
					},
					itemStyle: { borderColor: t.grid, borderWidth: 1 }
				}
			]
		};
	});

	const walkOption = $derived.by(() => {
		if (!walk) return null;
		themeTick;
		const t = chartTokens();
		const base = baseOption();
		return {
			...base,
			legend: { data: ['Sharpe', 'Return'], textStyle: { color: t.axis }, top: 0 },
			grid: { left: 8, right: 8, top: 34, bottom: 60, containLabel: true },
			xAxis: {
				...base.xAxis,
				data: walk.windows.map((w) => `${w.start.slice(0, 4)}→${w.end.slice(0, 4)}`),
				axisLabel: { color: t.axis, interval: 0, fontSize: 10 }
			},
			yAxis: { ...base.yAxis },
			series: [
				{
					name: 'Sharpe',
					type: 'bar',
					data: walk.windows.map((w) => w.metric.sharpe),
					itemStyle: { color: t.primary }
				},
				{
					name: 'Return',
					type: 'bar',
					data: walk.windows.map((w) => w.metric.total_return),
					itemStyle: { color: t.series[1] }
				}
			]
		};
	});

	const sweepOption = $derived.by(() => {
		if (!sweep) return null;
		themeTick;
		const t = chartTokens();
		const base = baseOption();
		return {
			...base,
			legend: { textStyle: { color: t.axis }, top: 0 },
			grid: { left: 8, right: 8, top: 36, bottom: 8, containLabel: true },
			xAxis: { ...base.xAxis, data: sweep.table.map((r) => r[sweep.param]) },
			yAxis: { ...base.yAxis },
			series: [
				{
					name: 'Total Return',
					type: 'line',
					data: sweep.table.map((r) => r.total_return),
					itemStyle: { color: t.gain }
				},
				{
					name: 'Max DD',
					type: 'line',
					data: sweep.table.map((r) => r.max_drawdown),
					itemStyle: { color: t.loss }
				},
				{
					name: 'Sharpe',
					type: 'line',
					data: sweep.table.map((r) => r.sharpe),
					itemStyle: { color: t.warn }
				}
			]
		};
	});

	const cfOption = $derived.by(() => {
		if (!curvefit) return null;
		themeTick;
		const t = chartTokens();
		const base = baseOption();
		return {
			...base,
			title: {
				text: `${curvefit.param_key} surface — Sharpe across trials`,
				textStyle: { color: t.axis, fontSize: 13 },
				left: 10
			},
			grid: { left: 8, right: 8, top: 40, bottom: 8, containLabel: true },
			xAxis: { ...base.xAxis, data: curvefit.surface.map((r) => r[curvefit.param_key]) },
			yAxis: { ...base.yAxis },
			series: [
				{
					name: 'Sharpe',
					type: 'line',
					data: curvefit.surface.map((r) => r.sharpe),
					showSymbol: true,
					symbolSize: 7,
					lineStyle: { width: 2, color: t.warn },
					itemStyle: { color: t.warn },
					markPoint: { data: [{ type: 'max', name: 'Peak', itemStyle: { color: t.loss } }] }
				}
			]
		};
	});

	function scenCurveDates() {
		if (!scen?.scenarios?.length) return [];
		const longest = scen.scenarios.reduce((a, b) => (b.equity.length > a.equity.length ? b : a));
		return longest.equity.map((p) => p.date);
	}

	const scenOption = $derived.by(() => {
		if (!scen) return null;
		themeTick;
		const t = chartTokens();
		const base = baseOption();
		return {
			...base,
			title: {
				text: 'Scenario equity curves (normalized to 100)',
				textStyle: { color: t.axis, fontSize: 13 },
				left: 10
			},
			legend: { type: 'scroll', textStyle: { color: t.axis }, top: 0 },
			grid: { left: 8, right: 8, top: 40, bottom: 8, containLabel: true },
			xAxis: { ...base.xAxis, data: scenCurveDates() },
			yAxis: { ...base.yAxis, scale: true },
			series: [
				...scen.scenarios.map((s, i) => ({
					name: s.name,
					type: 'line',
					data: s.equity.map((p) => ((p.equity / (s.equity[0]?.equity || 1)) * 100).toFixed(2)),
					showSymbol: false,
					lineStyle: { width: i === 0 ? 2.2 : 1.4, opacity: i === 0 ? 1 : 0.75 }
				}))
			]
		};
	});

	const corrOption = $derived.by(() => {
		if (!corr) return null;
		themeTick;
		const t = chartTokens();
		const base = baseOption();
		return {
			...base,
			tooltip: {
				...base.tooltip,
				position: 'top',
				formatter: (p) =>
					`${corr.labels[p.value[0]]} × ${corr.labels[p.value[1]]}: ${p.value[2].toFixed(2)}`
			},
			grid: { left: 8, right: 8, top: 16, bottom: 100, containLabel: true },
			xAxis: {
				...base.xAxis,
				data: corr.labels,
				axisLabel: { color: t.axis, rotate: 40, fontSize: 10 },
				splitArea: { show: false }
			},
			yAxis: {
				...base.yAxis,
				type: 'category',
				data: corr.labels,
				axisLabel: { color: t.axis, fontSize: 10 },
				splitArea: { show: false }
			},
			visualMap: {
				min: -1,
				max: 1,
				calculable: true,
				orient: 'horizontal',
				left: 'center',
				bottom: 6,
				textStyle: { color: t.axis },
				// anti-correlated → uncorrelated → correlated
				inRange: { color: [t.series[0], t.grid, t.loss] }
			},
			series: [
				{
					type: 'heatmap',
					data: corr.matrix.map((row, i) => row.map((v, j) => [i, j, v])).flat(),
					label: {
						show: true,
						color: cssVar('--foreground', '#dbe4ee'),
						fontSize: 10,
						formatter: (p) => p.value[2].toFixed(2)
					},
					itemStyle: { borderWidth: 1, borderColor: t.grid }
				}
			]
		};
	});

	const corrRollOption = $derived.by(() => {
		if (!corrRoll || !corrRoll.pairs?.length) return null;
		themeTick;
		const t = chartTokens();
		const base = baseOption();
		return {
			...base,
			legend: { textStyle: { color: t.axis }, top: 0, type: 'scroll' },
			grid: { left: 8, right: 8, top: 40, bottom: 8, containLabel: true },
			xAxis: {
				...base.xAxis,
				data: corrRoll.pairs[0].dates,
				axisLabel: { color: t.axis, fontSize: 10 }
			},
			yAxis: { ...base.yAxis, min: -1, max: 1 },
			series: corrRoll.pairs.map((p) => ({
				name: `${p.a} × ${p.b}`,
				type: 'line',
				data: p.values,
				showSymbol: false,
				lineStyle: { width: 1.4 }
			}))
		};
	});

	const mcOption = $derived.by(() => {
		if (!mc) return null;
		themeTick;
		const t = chartTokens();
		const base = baseOption();
		return {
			...base,
			title: {
				text: 'Terminal equity distribution',
				textStyle: { color: t.axis, fontSize: 13 },
				left: 10
			},
			grid: { left: 8, right: 8, top: 40, bottom: 8, containLabel: true },
			xAxis: { ...base.xAxis, data: ['P5', 'P25', 'Median', 'P75', 'P95'] },
			yAxis: { ...base.yAxis },
			series: [
				{
					type: 'bar',
					data: [
						{ value: mc.terminal_percentiles['5'], itemStyle: { color: t.loss } },
						{ value: mc.terminal_percentiles['25'], itemStyle: { color: t.warn } },
						{ value: mc.terminal_percentiles['50'], itemStyle: { color: t.gain } },
						{ value: mc.terminal_percentiles['75'], itemStyle: { color: t.gain } },
						{ value: mc.terminal_percentiles['95'], itemStyle: { color: t.primary } }
					],
					label: {
						show: true,
						position: 'top',
						color: cssVar('--foreground', '#dbe4ee'),
						fontSize: 10
					}
				}
			]
		};
	});

	const retireOption = $derived.by(() => {
		if (!retire) return null;
		themeTick;
		const t = chartTokens();
		const base = baseOption();
		return {
			...base,
			title: {
				text: 'Bootstrap paths to retirement (months)',
				textStyle: { color: t.axis, fontSize: 13 },
				left: 10
			},
			grid: { left: 8, right: 8, top: 40, bottom: 8, containLabel: true },
			xAxis: { ...base.xAxis, data: retire.dates },
			yAxis: { ...base.yAxis },
			series: [
				{
					name: 'Goal',
					type: 'line',
					data: retire.dates.map(() => retire.goal_amount),
					showSymbol: false,
					lineStyle: { width: 1.5, color: t.warn, type: 'dashed' }
				},
				...retire.paths.map((p, i) => ({
					name: `Path ${i + 1}`,
					type: 'line',
					data: p,
					showSymbol: false,
					lineStyle: { width: 1, opacity: 0.35 }
				}))
			],
			legend: { show: false }
		};
	});

	const refitOption = $derived.by(() => {
		if (!refit) return null;
		themeTick;
		const t = chartTokens();
		const base = baseOption();
		return {
			...base,
			legend: {
				data: ['Best ' + refit.param_key + ' (train)', 'OOS ' + refit.primary],
				textStyle: { color: t.axis },
				top: 0
			},
			grid: { left: 8, right: 8, top: 36, bottom: 56, containLabel: true },
			xAxis: {
				...base.xAxis,
				data: refit.windows.map((w) => `W${w.window}\n${w.test_start.slice(0, 4)}`),
				axisLabel: { color: t.axis, interval: 0, fontSize: 10 }
			},
			yAxis: { ...base.yAxis },
			series: [
				{
					name: 'Best ' + refit.param_key + ' (train)',
					type: 'bar',
					data: refit.windows.map((w) => w.best_value),
					itemStyle: { color: t.primary }
				},
				{
					name: 'OOS ' + refit.primary,
					type: 'line',
					data: refit.windows.map((w) => w.test_primary),
					itemStyle: { color: t.gain },
					lineStyle: { color: t.gain, width: 2 }
				}
			]
		};
	});

	const ensOption = $derived.by(() => {
		if (!ens) return null;
		themeTick;
		const t = chartTokens();
		const base = baseOption();
		return {
			...base,
			title: {
				text: `${ens.method} ensemble vs individual strategies (normalized)`,
				textStyle: { color: t.axis, fontSize: 13 },
				left: 10
			},
			legend: { type: 'scroll', textStyle: { color: t.axis }, top: 0 },
			grid: { left: 8, right: 8, top: 40, bottom: 8, containLabel: true },
			xAxis: {
				...base.xAxis,
				data: ens.equity_curve.map((p) => p.date),
				axisLabel: { color: t.axis, fontSize: 10 }
			},
			yAxis: { ...base.yAxis, scale: true },
			series: [
				{
					name: 'ENSEMBLE',
					type: 'line',
					data: ens.equity_curve.map((p) => p.equity),
					showSymbol: false,
					lineStyle: { width: 2.4, color: t.warn }
				},
				...ens.members.map((m) => ({
					name: m.label,
					type: 'line',
					data: null,
					showSymbol: false,
					lineStyle: { width: 1.2, opacity: 0.55 }
				}))
			]
		};
	});

	const portOption = $derived.by(() => {
		if (!port) return null;
		themeTick;
		const t = chartTokens();
		const base = baseOption();
		return {
			...base,
			tooltip: { ...base.tooltip, axisPointer: { type: 'shadow' } },
			legend: { type: 'scroll', textStyle: { color: t.axis }, top: 0 },
			grid: { left: 8, right: 8, top: 36, bottom: 40, containLabel: true },
			xAxis: {
				...base.xAxis,
				data: ['equal', 'inverse_vol', 'risk_parity', 'max_sharpe']
			},
			yAxis: { ...base.yAxis },
			series: port.labels.map((lbl) => ({
				name: lbl,
				type: 'bar',
				stack: 'w',
				data: ['equal', 'inverse_vol', 'risk_parity', 'max_sharpe'].map(
					(m) => port.methods[m].weights[lbl] || 0
				),
				emphasis: { focus: 'series' }
			}))
		};
	});

	const hmOption = $derived.by(() => {
		if (!wfhm) return null;
		themeTick;
		const t = chartTokens();
		const base = baseOption();
		const present = wfhm.windows.flatMap((w) => w.values.filter((v) => v != null));
		return {
			...base,
			title: {
				text: `${wfhm.param_key} × window — ${wfhm.primary} surface`,
				textStyle: { color: t.axis, fontSize: 13 },
				left: 10
			},
			tooltip: {
				...base.tooltip,
				position: 'top',
				formatter: (p) =>
					`Window ${wfhm.windows[p.value[1]].start.slice(0, 4)}–${wfhm.windows[p.value[1]].end.slice(0, 4)} · ${wfhm.param_key}=${wfhm.values[p.value[0]]}: ${p.value[2] == null ? 'n/a' : Number(p.value[2]).toFixed(3)}`
			},
			grid: { left: 8, right: 8, top: 30, bottom: 70, containLabel: true },
			xAxis: {
				...base.xAxis,
				data: wfhm.values,
				axisLabel: { color: t.axis, fontSize: 10 },
				splitArea: { show: true, areaStyle: { color: [t.tooltipBg, t.grid] } }
			},
			yAxis: {
				...base.yAxis,
				type: 'category',
				data: wfhm.windows.map((w) => `${w.start.slice(0, 4)}→${w.end.slice(0, 4)}`),
				axisLabel: { color: t.axis, fontSize: 10 },
				splitArea: { show: true, areaStyle: { color: [t.tooltipBg, t.grid] } }
			},
			visualMap: {
				min: present.length ? Math.min(...present) : -1,
				max: present.length ? Math.max(...present) : 1,
				calculable: true,
				orient: 'horizontal',
				left: 'center',
				bottom: 4,
				textStyle: { color: t.axis },
				inRange: { color: [t.loss, t.grid, t.gain] }
			},
			series: [
				{
					type: 'heatmap',
					data: wfhm.windows.flatMap((w, i) => wfhm.values.map((v, j) => [j, i, w.values[j] ?? null])),
					label: {
						show: true,
						color: cssVar('--foreground', '#dbe4ee'),
						fontSize: 10,
						formatter: (p) => (p.value[2] == null ? '' : Number(p.value[2]).toFixed(2))
					},
					itemStyle: { borderColor: t.grid, borderWidth: 1 }
				}
			]
		};
	});

	const divOption = $derived.by(() => {
		if (!dividends || dividends.error) return null;
		themeTick;
		const t = chartTokens();
		const base = baseOption();
		return {
			...base,
			title: {
				text: 'Price equity and dividend cash',
				textStyle: { color: t.axis, fontSize: 13 },
				left: 10
			},
			legend: { data: ['Price', 'With dividend cash'], textStyle: { color: t.axis }, top: 0 },
			grid: { left: 8, right: 8, top: 40, bottom: 8, containLabel: true },
			xAxis: {
				...base.xAxis,
				data: dividends.equity_curve.map((p) => p.date),
				axisLabel: { color: t.axis, fontSize: 10 }
			},
			yAxis: { ...base.yAxis },
			series: [
				{
					name: 'Price',
					type: 'line',
					data: dividends.equity_curve.map((p) => p.price),
					showSymbol: false,
					lineStyle: { color: t.primary, width: 1.6 }
				},
				{
					name: 'With dividend cash',
					type: 'line',
					data: dividends.equity_curve.map((p) => p.total),
					showSymbol: false,
					lineStyle: { color: t.gain, width: 2.2 }
				}
			]
		};
	});

	const gradingOption = $derived.by(() => {
		if (!grading?.strategies?.length) return null;
		themeTick;
		const t = chartTokens();
		const base = baseOption();
		return {
			...base,
			title: {
				text: 'Cumulative R by strategy',
				textStyle: { color: t.axis, fontSize: 13 },
				left: 10
			},
			legend: { type: 'scroll', textStyle: { color: t.axis }, top: 0 },
			grid: { left: 8, right: 8, top: 40, bottom: 8, containLabel: true },
			xAxis: {
				...base.xAxis,
				data: gradingDates(),
				axisLabel: { color: t.axis, fontSize: 10 }
			},
			yAxis: { ...base.yAxis, scale: true },
			series: grading.strategies.map((s) => {
				const map = new Map(s.curve.map((p) => [p.date, p.cumulative_r]));
				return {
					name: s.name,
					type: 'line',
					data: gradingDates().map((d) => map.get(d) ?? null),
					showSymbol: false,
					lineStyle: { width: 1.6 }
				};
			})
		};
	});

	const ttOption = $derived.by(() => {
		if (!tt) return null;
		themeTick;
		const t = chartTokens();
		const base = baseOption();
		return {
			...base,
			legend: { data: ['Train Sharpe', 'Test Sharpe'], textStyle: { color: t.axis }, top: 0 },
			grid: { left: 8, right: 8, top: 36, bottom: 8, containLabel: true },
			xAxis: { ...base.xAxis, data: tt.train_ranking.map((r) => r[tt.param]) },
			yAxis: { ...base.yAxis },
			series: [
				{
					name: 'Train Sharpe',
					type: 'bar',
					data: tt.train_ranking.map((r) => r[primary]),
					itemStyle: { color: t.primary }
				},
				{
					name: 'Test Sharpe',
					type: 'line',
					data: tt.train_ranking.map((r) => (r[tt.param] === tt.best_value ? tt.test_metrics.sharpe : null)),
					lineStyle: { color: t.gain, width: 2 },
					itemStyle: { color: t.gain }
				}
			]
		};
	});

	// ------------------------------------------------------------- select items
	const INSTRUMENT_ITEMS = $derived(correlations.map((s) => ({ value: s, label: s })));
	const STRATEGY_ITEMS = $derived(strategies.map((s) => ({ value: s.name, label: s.label })));
	const PRIMARY_ITEMS = [
		{ value: 'sharpe', label: 'Sharpe' },
		{ value: 'total_return', label: 'Total Return' },
		{ value: 'cagr', label: 'CAGR' },
		{ value: 'sortino', label: 'Sortino' },
		{ value: 'max_drawdown', label: 'Max DD' }
	];
	const ENS_METHOD_ITEMS = [
		{ value: 'inverse_vol', label: 'Inverse-vol (equal risk)' },
		{ value: 'equal', label: 'Equal weight' },
		{ value: 'consensus', label: 'Consensus vote' }
	];
	const REG_STATE_ITEMS = [
		{ value: '2', label: '2' },
		{ value: '3', label: '3' },
		{ value: '4', label: '4' },
		{ value: '5', label: '5' }
	];
</script>

<PageHeader
	title="Analytics"
	description="Robustness testing across walk-forward windows, parameter sweeps, cross-asset correlation, and Monte Carlo risk simulation."
/>

<div class="space-y-6">
	{#if error}
		<p class="rounded-lg border border-destructive/30 bg-destructive/10 p-3 text-sm text-destructive">
			{error}
		</p>
	{/if}

	<div class="grid gap-6 xl:grid-cols-[320px_minmax(0,1fr)]">
		<div class="space-y-4">
			<SectionCard title="Strategy selection">
				<div class="grid gap-4">
					<div class="grid gap-2">
						<Label for="an-instrument">Instrument</Label>
						<Select
							type="single"
							items={INSTRUMENT_ITEMS}
							value={symbol}
							onValueChange={(v) => (symbol = v)}
						>
							<SelectTrigger id="an-instrument" class="w-full">
								<SelectValue />
							</SelectTrigger>
							<SelectContent>
								{#each INSTRUMENT_ITEMS as it (it.value)}
									<SelectItem value={it.value}>{it.label}</SelectItem>
								{/each}
							</SelectContent>
						</Select>
					</div>
					<div class="grid gap-2">
						<Label for="an-strategy">Strategy</Label>
						<Select
							type="single"
							items={STRATEGY_ITEMS}
							value={strategyName}
							onValueChange={(v) => {
								strategyName = v;
								onStrategyChange();
							}}
						>
							<SelectTrigger id="an-strategy" class="w-full">
								<SelectValue />
							</SelectTrigger>
							<SelectContent>
								{#each STRATEGY_ITEMS as it (it.value)}
									<SelectItem value={it.value}>{it.label}</SelectItem>
								{/each}
							</SelectContent>
						</Select>
					</div>
					{#if schema.length}
						{#each schema as p (p.key)}
							<div class="grid gap-2">
								<Label for={`an-param-${p.key}`}>{p.label || p.key}</Label>
								<Input
									id={`an-param-${p.key}`}
									type="number"
									step="any"
									bind:value={params[p.key]}
								/>
							</div>
						{/each}
					{/if}
				</div>
			</SectionCard>

			<SectionCard title="Correlation universe" description="Symbols used in the correlation heatmap.">
				<div class="flex flex-wrap gap-1.5">
					{#each correlations as s (s)}
						<StatusBadge tone="muted">{s}</StatusBadge>
					{/each}
				</div>
			</SectionCard>
		</div>

		<div class="min-w-0">
			<Tabs bind:value={activeTab}>
				<TabsList class="h-auto flex-wrap">
					{#each TABS as [value, label] (value)}
						<TabsTrigger {value} class="flex-none">{label}</TabsTrigger>
					{/each}
				</TabsList>

				<!-- ---------------------------------------------------- walk-forward -->
				<TabsContent value="walk">
					<div class="mb-4 flex flex-wrap items-end gap-3">
						<div class="grid w-[140px] gap-2">
							<Label for="an-windows">Windows</Label>
							<Input id="an-windows" type="number" min="2" max="12" bind:value={nWindows} />
						</div>
						<Button onclick={runWalk} disabled={running.walk || loadingMeta}>
							{running.walk ? 'Running…' : 'Run Walk-Forward'}
						</Button>
					</div>

					{#if walk}
						<div class="mb-4 grid gap-4 sm:grid-cols-2 lg:grid-cols-4">
							<StatCard label="Sharpe mean" value={fmtNum(walk.summary.sharpe_mean, 2)} />
							<StatCard label="Sharpe std" value={fmtNum(walk.summary.sharpe_std, 2)} />
							<StatCard
								label="Positive windows"
								value="{fmtNum(walk.summary.positive_windows, 0)}/{fmtNum(walk.n_windows, 0)}"
								tone={walk.summary.positive_windows > walk.n_windows / 2 ? 'gain' : 'warn'}
							/>
							<StatCard
								label="Mean max DD"
								value={fmtPct(walk.summary.max_dd_mean)}
								tone="loss"
							/>
						</div>
						<SectionCard title="Window performance">
							<Chart option={walkOption} key={themeTick} height="320px" />
						</SectionCard>
						<SectionCard title="Per-window metrics" class="mt-4" flush>
							<Table>
								<TableHeader>
									<TableRow>
										<TableHead>Window</TableHead>
										<TableHead class="text-right">Return</TableHead>
										<TableHead class="text-right">Sharpe</TableHead>
										<TableHead class="text-right">Sortino</TableHead>
										<TableHead class="text-right">Max DD</TableHead>
										<TableHead class="text-right">Trades</TableHead>
										<TableHead class="text-right">Win %</TableHead>
									</TableRow>
								</TableHeader>
								<TableBody>
									{#each walk.windows as w, i (i)}
										<TableRow>
											<TableCell>{w.start} → {w.end}</TableCell>
											<TableCell
												class="tnum text-right {w.metric.total_return >= 0
													? 'text-gain'
													: 'text-loss'}"
											>
												{fmtPct(w.metric.total_return)}
											</TableCell>
											<TableCell class="tnum text-right">{fmtNum(w.metric.sharpe, 2)}</TableCell>
											<TableCell class="tnum text-right">{fmtNum(w.metric.sortino, 2)}</TableCell>
											<TableCell class="tnum text-right text-loss">
												{fmtPct(w.metric.max_drawdown)}
											</TableCell>
											<TableCell class="tnum text-right">
												{fmtNum(w.metric.num_trades, 0)}
											</TableCell>
											<TableCell class="tnum text-right">{fmtPct(w.metric.win_rate)}</TableCell>
										</TableRow>
									{/each}
								</TableBody>
							</Table>
						</SectionCard>
					{:else}
						<EmptyState
							title="No walk-forward run yet"
							description="Run walk-forward to analyze the strategy across market regimes."
						/>
					{/if}
				</TabsContent>

				<!-- -------------------------------------------------- parameter sweep -->
				<TabsContent value="sweep">
					<div class="mb-4 flex flex-wrap items-end gap-3">
						<div class="grid w-[180px] gap-2">
							<Label for="an-sweep-param">Parameter</Label>
							<Input id="an-sweep-param" type="text" bind:value={sweepParam} />
						</div>
						<div class="grid w-[220px] gap-2">
							<Label for="an-sweep-values">Values (csv)</Label>
							<Input id="an-sweep-values" type="text" bind:value={sweepValues} />
						</div>
						<Button onclick={runSweep} disabled={running.sweep || loadingMeta}>Run Sweep</Button>
					</div>

					{#if sweep}
						<div class="mb-3">
							<StatusBadge tone="info">Best {sweep.param} = {sweep.best}</StatusBadge>
						</div>
						<SectionCard title="Parameter sensitivity">
							<Chart option={sweepOption} key={themeTick} height="300px" />
						</SectionCard>
						<SectionCard title="Sweep results" class="mt-4" flush>
							<Table>
								<TableHeader>
									<TableRow>
										<TableHead>{sweep.param}</TableHead>
										<TableHead class="text-right">Return</TableHead>
										<TableHead class="text-right">CAGR</TableHead>
										<TableHead class="text-right">Sharpe</TableHead>
										<TableHead class="text-right">Max DD</TableHead>
										<TableHead class="text-right">Win %</TableHead>
										<TableHead class="text-right">Trades</TableHead>
									</TableRow>
								</TableHeader>
								<TableBody>
									{#each sweep.table as r (r[sweep.param])}
										<TableRow class={cn(r[sweep.param] === sweep.best && 'bg-primary/10')}>
											<TableCell>{r[sweep.param]}</TableCell>
											<TableCell
												class="tnum text-right {r.total_return >= 0 ? 'text-gain' : 'text-loss'}"
											>
												{fmtPct(r.total_return)}
											</TableCell>
											<TableCell class="tnum text-right">{fmtPct(r.cagr)}</TableCell>
											<TableCell class="tnum text-right">{fmtNum(r.sharpe, 2)}</TableCell>
											<TableCell class="tnum text-right text-loss">
												{fmtPct(r.max_drawdown)}
											</TableCell>
											<TableCell class="tnum text-right">{fmtPct(r.win_rate)}</TableCell>
											<TableCell class="tnum text-right">{fmtNum(r.num_trades, 0)}</TableCell>
										</TableRow>
									{/each}
								</TableBody>
							</Table>
						</SectionCard>
					{:else}
						<EmptyState
							title="No sweep yet"
							description="Run a parameter sweep to find stable settings."
						/>
					{/if}
				</TabsContent>

				<!-- ------------------------------------------------------- train/test -->
				<TabsContent value="tt">
					<div class="mb-4 flex flex-wrap items-end gap-3">
						<div class="grid w-[180px] gap-2">
							<Label for="an-tt-param">Parameter</Label>
							<Input id="an-tt-param" type="text" bind:value={ttParam} />
						</div>
						<div class="grid w-[220px] gap-2">
							<Label for="an-tt-values">Values (csv)</Label>
							<Input id="an-tt-values" type="text" bind:value={ttValues} />
						</div>
						<div class="grid w-[120px] gap-2">
							<Label for="an-tt-frac">Train frac</Label>
							<Input
								id="an-tt-frac"
								type="number"
								step="0.05"
								min="0.3"
								max="0.85"
								bind:value={ttFrac}
							/>
						</div>
						<Button onclick={runTt} disabled={running.tt || loadingMeta}>Run Train/Test</Button>
					</div>

					{#if tt}
						<SectionCard title="Out-of-sample verdict">
							<div class="flex flex-wrap items-center justify-between gap-4">
								<div>
									<div class="text-xs text-muted-foreground">
										Best {tt.param_key} (train) · OOS ratio {tt.oos_ratio == null
											? 'n/a'
											: fmtNum(tt.oos_ratio, 2)}
									</div>
									<div class="tnum text-2xl font-semibold text-primary">
										{fmtNum(tt.best_value, 2)}
									</div>
								</div>
								<StatusBadge tone="info">{tt.verdict}</StatusBadge>
								<div class="text-xs text-muted-foreground">
									Train {tt.train_start} → {tt.train_end}<br />Test {tt.test_start} →
									{tt.test_end}
								</div>
							</div>
						</SectionCard>

						<div class="my-4 grid gap-4 sm:grid-cols-2 lg:grid-cols-4">
							<StatCard label="Train Sharpe" value={fmtNum(tt.train_best.sharpe, 2)} />
							<StatCard label="Test Sharpe (OOS)" value={fmtNum(tt.test_metrics.sharpe, 2)} />
							<StatCard
								label="Test Return"
								value={fmtPct(tt.test_metrics.total_return)}
								tone={tt.test_metrics.total_return >= 0 ? 'gain' : 'loss'}
							/>
							<StatCard
								label="Test Max DD"
								value={fmtPct(tt.test_metrics.max_drawdown)}
								tone="loss"
							/>
						</div>

						<SectionCard title="Train ranking vs out-of-sample">
							<Chart option={ttOption} key={themeTick} height="300px" />
						</SectionCard>

						<SectionCard title="Training ranking" class="mt-4" flush>
							<Table>
								<TableHeader>
									<TableRow>
										<TableHead>{tt.param}</TableHead>
										<TableHead class="text-right">Train Return</TableHead>
										<TableHead class="text-right">Train Sharpe</TableHead>
										<TableHead class="text-right">Train Max DD</TableHead>
										<TableHead class="text-right">Trades</TableHead>
									</TableRow>
								</TableHeader>
								<TableBody>
									{#each tt.train_ranking as r (r[tt.param])}
										<TableRow class={cn(r[tt.param] === tt.best_value && 'bg-primary/10')}>
											<TableCell>{r[tt.param]}</TableCell>
											<TableCell
												class="tnum text-right {r.total_return >= 0 ? 'text-gain' : 'text-loss'}"
											>
												{fmtPct(r.total_return)}
											</TableCell>
											<TableCell class="tnum text-right">{fmtNum(r.sharpe, 2)}</TableCell>
											<TableCell class="tnum text-right text-loss">
												{fmtPct(r.max_drawdown)}
											</TableCell>
											<TableCell class="tnum text-right">{fmtNum(r.num_trades, 0)}</TableCell>
										</TableRow>
									{/each}
								</TableBody>
							</Table>
						</SectionCard>
					{:else}
						<EmptyState
							title="No train/test run yet"
							description="Train on older data, pick the best {ttParam}, then validate out-of-sample on the held-out recent slice."
						/>
					{/if}
				</TabsContent>

				<!-- ------------------------------------------------------ correlation -->
				<TabsContent value="corr">
					<div class="mb-4 flex flex-wrap items-end gap-3">
						<Button onclick={runCorr} disabled={running.corr || loadingMeta}>
							Compute Correlation
						</Button>
						<div class="grid w-[120px] gap-2">
							<Label for="an-corr-win">Rolling window (days)</Label>
							<Input id="an-corr-win" type="number" min="5" max="500" bind:value={corrWin} />
						</div>
						<Button variant="secondary" onclick={runCorrRoll} disabled={running.roll || loadingMeta}>
							Rolling pair correlation
						</Button>
					</div>
					{#if corr}
						<SectionCard title="Correlation matrix">
							<Chart option={corrOption} key={themeTick} height="460px" />
						</SectionCard>
					{:else}
						<EmptyState
							title="No correlation matrix yet"
							description="Compute the correlation matrix across the cached universe (2015+)."
						/>
					{/if}
					{#if corrRoll}
						{#if corrRoll.pairs?.length}
							<SectionCard
								title="Rolling correlation — stability viewer (window {corrRoll.window}d)"
								description="Pairwise rolling correlation over time. Lines hovering near +1 mean the basket moves together in crises; wide swings signal instability."
								class="mt-4"
							>
								<Chart option={corrRollOption} key={themeTick} height="380px" />
							</SectionCard>
						{:else}
							<EmptyState
								title="Not enough symbols"
								description="Need at least 2 cached symbols for rolling correlation."
							/>
						{/if}
					{/if}
				</TabsContent>

				<!-- ---------------------------------------------------------- compare -->
				<TabsContent value="compare">
					<div class="mb-4 flex flex-wrap items-end gap-3">
						<div class="grid w-[220px] gap-2">
							<Label for="an-compare-symbols">Symbols (csv)</Label>
							<Input id="an-compare-symbols" type="text" bind:value={compareSymbols} />
						</div>
						<div class="grid w-[240px] gap-2">
							<Label for="an-compare-strategies">Strategies (csv)</Label>
							<Input id="an-compare-strategies" type="text" bind:value={compareStrategies} />
						</div>
						<div class="grid w-[150px] gap-2">
							<Label for="an-compare-primary">Rank by</Label>
							<Select type="single" items={PRIMARY_ITEMS} bind:value={primary}>
								<SelectTrigger id="an-compare-primary" class="w-full">
									<SelectValue />
								</SelectTrigger>
								<SelectContent>
									{#each PRIMARY_ITEMS as it (it.value)}
										<SelectItem value={it.value}>{it.label}</SelectItem>
									{/each}
								</SelectContent>
							</Select>
						</div>
						<Button onclick={runCompare} disabled={running.compare || loadingMeta}>
							Run Compare
						</Button>
					</div>
					{#if compareR}
						<div class="mb-3 flex flex-wrap items-center gap-3">
							{#if compareR.best?.length}
								<StatusBadge tone="gain">
									Best {primary}: {compareR.best[0].symbol} · {compareR.best[0].strategy}
								</StatusBadge>
							{/if}
							<StatusBadge tone="muted">
								{fmtNum(compareR.symbols.length, 0)} symbols × {fmtNum(
									compareR.strategies.length,
									0
								)} strategies
							</StatusBadge>
						</div>
						<SectionCard title="Strategy × symbol heatmap">
							<Chart option={compareOption} key={themeTick} height="300px" />
						</SectionCard>
						<SectionCard title="Ranking by {primary}" class="mt-4" flush>
							<ScrollArea class="h-[360px]">
								<Table>
									<TableHeader>
										<TableRow>
											<TableHead>Symbol</TableHead>
											<TableHead>Strategy</TableHead>
											<TableHead class="text-right">Return</TableHead>
											<TableHead class="text-right">CAGR</TableHead>
											<TableHead class="text-right">Sharpe</TableHead>
											<TableHead class="text-right">Sortino</TableHead>
											<TableHead class="text-right">Max DD</TableHead>
											<TableHead class="text-right">Win %</TableHead>
											<TableHead class="text-right">Trades</TableHead>
										</TableRow>
									</TableHeader>
									<TableBody>
										{#each compareR.rows as r (r.symbol + r.strategy)}
											{#if r.error}
												<TableRow>
													<TableCell>{r.symbol}</TableCell>
													<TableCell>{r.strategy}</TableCell>
													<TableCell colspan="7" class="text-xs text-destructive">
														{r.error}
													</TableCell>
												</TableRow>
											{:else}
												<TableRow>
													<TableCell>{r.symbol}</TableCell>
													<TableCell>{r.strategy}</TableCell>
													<TableCell
														class="tnum text-right {r.total_return >= 0
															? 'text-gain'
															: 'text-loss'}"
													>
														{fmtPct(r.total_return)}
													</TableCell>
													<TableCell class="tnum text-right">{fmtPct(r.cagr)}</TableCell>
													<TableCell class="tnum text-right">{fmtNum(r.sharpe, 2)}</TableCell>
													<TableCell class="tnum text-right">{fmtNum(r.sortino, 2)}</TableCell>
													<TableCell class="tnum text-right text-loss">
														{fmtPct(r.max_drawdown)}
													</TableCell>
													<TableCell class="tnum text-right">{fmtPct(r.win_rate)}</TableCell>
													<TableCell class="tnum text-right">
														{fmtNum(r.num_trades, 0)}
													</TableCell>
												</TableRow>
											{/if}
										{/each}
									</TableBody>
								</Table>
							</ScrollArea>
						</SectionCard>
					{:else}
						<EmptyState
							title="No comparison yet"
							description="Compare strategies across symbols on one heatmap."
						/>
					{/if}
				</TabsContent>

				<!-- --------------------------------------------------------- screener -->
				<TabsContent value="screen">
					<div class="mb-4">
						<Button onclick={runScreener} disabled={running.screener || loadingMeta}>
							{running.screener ? 'Scanning…' : 'Scan cached universe'}
						</Button>
					</div>
					{#if screenerR}
						<div class="mb-3 flex flex-wrap gap-2">
							<StatusBadge tone="muted">{fmtNum(screenerR.count, 0)} symbols scanned</StatusBadge>
							<StatusBadge tone="muted">
								Momentum leaders: {fmtNum(
									screenerR.rows.filter((r) => r.momentum_1y >= 0).length,
									0
								)} positive 1y
							</StatusBadge>
						</div>
						<SectionCard title="Universe scan" flush>
							<ScrollArea class="h-[460px]">
								<Table>
									<TableHeader>
										<TableRow>
											<TableHead>Symbol</TableHead>
											<TableHead class="text-right">Last</TableHead>
											<TableHead class="text-right">Mkt cap</TableHead>
											<TableHead class="text-right">P/E</TableHead>
											<TableHead class="text-right">Div yield</TableHead>
											<TableHead>Sector</TableHead>
											<TableHead class="text-right">1Y Mom</TableHead>
											<TableHead class="text-right">3M Mom</TableHead>
											<TableHead class="text-right">1M Mom</TableHead>
											<TableHead class="text-right">RSI-14</TableHead>
											<TableHead class="text-right">Vol-20</TableHead>
											<TableHead>Trend</TableHead>
											<TableHead class="text-right">Dist High</TableHead>
											<TableHead class="text-right">Dist Low</TableHead>
										</TableRow>
									</TableHeader>
									<TableBody>
										{#each screenerR.rows as r (r.symbol)}
											<TableRow>
												<TableCell class="font-medium">{r.symbol}</TableCell>
												<TableCell class="tnum text-right">{fmtNum(r.last, 2)}</TableCell>
												<TableCell class="tnum text-right">
													{r.market_cap == null ? '—' : fmtNum(r.market_cap / 1e9, 1) + 'B'}
												</TableCell>
												<TableCell class="tnum text-right">
													{r.trailing_pe ?? r.forward_pe ?? '—'}
												</TableCell>
												<TableCell class="tnum text-right">
													{r.dividend_yield == null ? '—' : fmtPct(r.dividend_yield)}
												</TableCell>
												<TableCell class="text-[11px]">{r.sector ?? '—'}</TableCell>
												<TableCell
													class="tnum text-right {r.momentum_1y >= 0
														? 'text-gain'
														: 'text-loss'}"
												>
													{r.momentum_1y == null ? '—' : fmtPct(r.momentum_1y)}
												</TableCell>
												<TableCell
													class="tnum text-right {r.momentum_3m >= 0
														? 'text-gain'
														: 'text-loss'}"
												>
													{r.momentum_3m == null ? '—' : fmtPct(r.momentum_3m)}
												</TableCell>
												<TableCell
													class="tnum text-right {r.momentum_1m >= 0
														? 'text-gain'
														: 'text-loss'}"
												>
													{r.momentum_1m == null ? '—' : fmtPct(r.momentum_1m)}
												</TableCell>
												<TableCell class="tnum text-right">{r.rsi_14 ?? '—'}</TableCell>
												<TableCell class="tnum text-right">
													{r.vol_20 == null ? '—' : fmtPct(r.vol_20)}
												</TableCell>
												<TableCell>
													<StatusBadge
														tone={r.trend === 'bull' ? 'gain' : r.trend === 'bear' ? 'loss' : 'muted'}
													>
														{r.trend}
													</StatusBadge>
												</TableCell>
												<TableCell class="tnum text-right text-loss">
													{fmtPct(r.dist_from_high)}
												</TableCell>
												<TableCell class="tnum text-right text-gain">
													{fmtPct(r.dist_from_low)}
												</TableCell>
											</TableRow>
										{/each}
									</TableBody>
								</Table>
							</ScrollArea>
						</SectionCard>
					{:else}
						<EmptyState
							title="No scan yet"
							description="Scan the entire cached universe for momentum, trend and RSI factors."
						/>
					{/if}
				</TabsContent>

				<!-- ------------------------------------------------------ monte carlo -->
				<TabsContent value="mc">
					<div class="mb-4 flex flex-wrap items-end gap-3">
						<div class="grid w-[150px] gap-2">
							<Label for="an-mc-sims">Simulations</Label>
							<Input id="an-mc-sims" type="number" bind:value={mcSims} min="100" max="1000" />
						</div>
						<div class="grid w-[150px] gap-2">
							<Label for="an-mc-horizon">Horizon (days)</Label>
							<Input id="an-mc-horizon" type="number" bind:value={mcHorizon} />
						</div>
						<Button onclick={runMC} disabled={running.mc || loadingMeta}>Run Monte Carlo</Button>
					</div>
					{#if mc}
						<div class="mb-4 grid gap-4 sm:grid-cols-2 lg:grid-cols-3">
							<StatCard
								label="P5 terminal"
								value={fmtMoney(mc.terminal_percentiles['5'], 0)}
								tone="loss"
							/>
							<StatCard
								label="Median terminal"
								value={fmtMoney(mc.terminal_percentiles['50'], 0)}
							/>
							<StatCard
								label="P95 terminal"
								value={fmtMoney(mc.terminal_percentiles['95'], 0)}
								tone="gain"
							/>
							<StatCard
								label="Prob profit"
								value={fmtPct(mc.prob_profit)}
								tone={mc.prob_profit >= 0.5 ? 'gain' : 'warn'}
							/>
							<StatCard
								label="Prob loss >20%"
								value={fmtPct(mc.prob_loss_gt_20pct)}
								tone="loss"
							/>
							<StatCard
								label="Median downside"
								value={fmtPct(mc.drawdown_percentiles['50'])}
								tone="loss"
							/>
						</div>
						<SectionCard title="Terminal equity distribution">
							<Chart option={mcOption} key={themeTick} height="300px" />
						</SectionCard>
					{:else}
						<EmptyState
							title="No simulation yet"
							description="Run a Monte Carlo simulation to estimate the distribution of terminal equity (P5–P95)."
						/>
					{/if}
				</TabsContent>

				<!-- ------------------------------------------------------- retirement -->
				<TabsContent value="retire">
					<div class="mb-4 flex flex-wrap items-end gap-3">
						<div class="grid w-[130px] gap-2">
							<Label for="an-retire-symbol">Instrument</Label>
							<Input id="an-retire-symbol" type="text" bind:value={retireSymbol} />
						</div>
						<div class="grid w-[140px] gap-2">
							<Label for="an-retire-goal">Goal ($)</Label>
							<Input id="an-retire-goal" type="number" bind:value={retireGoal} />
						</div>
						<div class="grid w-[110px] gap-2">
							<Label for="an-retire-years">Years</Label>
							<Input id="an-retire-years" type="number" bind:value={retireYears} min="1" />
						</div>
						<div class="grid w-[140px] gap-2">
							<Label for="an-retire-capital">Current ($)</Label>
							<Input id="an-retire-capital" type="number" bind:value={retireCapital} />
						</div>
						<div class="grid w-[140px] gap-2">
							<Label for="an-retire-monthly">Monthly ($)</Label>
							<Input id="an-retire-monthly" type="number" bind:value={retireMonthly} />
						</div>
						<Button onclick={runRetire} disabled={running.retire || loadingMeta}>Solve</Button>
					</div>
					<p class="mb-4 text-xs text-muted-foreground">
						Uses {retireSymbol}'s historical return distribution (2000→now) to find the required annual
						return and the probability of hitting the goal under bootstrap Monte Carlo with monthly DCA.
					</p>
					{#if retire && !retire.error}
						<div class="mb-4 grid gap-4 sm:grid-cols-2 lg:grid-cols-3">
							<StatCard
								label="Required annual return"
								value={retire.required_annual_return == null
									? '—'
									: fmtPct(retire.required_annual_return)}
								tone={retire.required_return_achievable ? 'gain' : 'warn'}
								sub="historical drift {fmtPct(retire.historical_annual_growth)}"
							/>
							<StatCard
								label="Required monthly"
								value={fmtMoney(retire.required_monthly_contribution, 0)}
								sub="at assumed return"
							/>
							<StatCard
								label="P(goal reached)"
								value={fmtPct(retire.prob_goal)}
								tone={retire.prob_goal >= 0.5 ? 'gain' : 'warn'}
								sub="{fmtNum(retire.n_sims, 0)} bootstrap sims"
							/>
							<StatCard
								label="P5 terminal"
								value={fmtMoney(retire.percentiles['5'], 0)}
								sub="bad luck case"
							/>
							<StatCard
								label="Median terminal"
								value={fmtMoney(retire.percentiles['50'], 0)}
								sub="goal {fmtMoney(retire.goal_amount, 0)}"
							/>
							<StatCard
								label="P95 terminal"
								value={fmtMoney(retire.percentiles['95'], 0)}
								sub="lucky case"
							/>
						</div>
						<SectionCard title="Bootstrap paths">
							<Chart option={retireOption} key={themeTick} height="300px" />
						</SectionCard>
					{:else if retire && retire.error}
						<p
							class="rounded-lg border border-destructive/30 bg-destructive/10 p-3 text-sm text-destructive"
						>
							{retire.error}
						</p>
					{:else}
						<EmptyState
							title="No retirement projection yet"
							description="Set a goal, horizon and contribution, then press Solve."
						/>
					{/if}
				</TabsContent>

				<!-- -------------------------------------------------------- curve-fit -->
				<TabsContent value="curvefit">
					<div class="mb-4 flex flex-wrap items-end gap-3">
						<div class="grid w-[180px] gap-2">
							<Label for="an-cf-param">Parameter</Label>
							<Input id="an-cf-param" type="text" bind:value={cfParam} />
						</div>
						<div class="grid w-[240px] gap-2">
							<Label for="an-cf-values">Values (csv)</Label>
							<Input id="an-cf-values" type="text" bind:value={cfValues} />
						</div>
						<Button onclick={runCurveFit} disabled={running.curvefit || loadingMeta}>
							Run Curve-Fit Diagnostics
						</Button>
					</div>
					{#if curvefit}
						<div class="mb-3 flex flex-wrap items-center gap-2">
							<StatusBadge tone={verdictTone(curvefit.verdict)}>{curvefit.verdict}</StatusBadge>
							<StatusBadge tone="muted">
								peak {fmtNum(curvefit.peak_sharpe, 2)} @ {curvefit.param_key}={curvefit.best_value}
							</StatusBadge>
							<StatusBadge tone="muted">median {fmtNum(curvefit.median_sharpe, 2)}</StatusBadge>
							{#if curvefit.pbsi_z != null}
								<StatusBadge tone="muted">PBSI-z {curvefit.pbsi_z}</StatusBadge>
							{/if}
							{#if curvefit.spike_ratio != null}
								<StatusBadge tone={curvefit.spiked ? 'loss' : 'gain'}>
									spike ratio {curvefit.spike_ratio}
								</StatusBadge>
							{/if}
						</div>
						<SectionCard title="{curvefit.param_key} sensitivity surface">
							<Chart option={cfOption} key={themeTick} height="300px" />
						</SectionCard>
						<div class="my-4 grid gap-4 sm:grid-cols-2 lg:grid-cols-3 xl:grid-cols-6">
							<StatCard
								label="Sharpe CV"
								value={curvefit.sharpe_cv == null ? '—' : fmtNum(curvefit.sharpe_cv, 2)}
								sub="lower = flatter = better"
							/>
							<StatCard
								label="Pos trials"
								value={fmtPct(curvefit.pos_frac)}
								sub="of {fmtNum(curvefit.trials, 0)} trials"
							/>
							<StatCard
								label="OOS verdict"
								value={curvefit.oos?.verdict ?? '—'}
								tone={curvefit.oos?.stable ? 'gain' : 'warn'}
								sub="train {curvefit.oos?.train_sharpe != null
									? fmtNum(curvefit.oos.train_sharpe, 2)
									: '—'} → test {curvefit.oos?.test_sharpe != null
									? fmtNum(curvefit.oos.test_sharpe, 2)
									: '—'}"
							/>
							<StatCard
								label="Trades / yr"
								value={curvefit.leverage?.trades_per_year != null
									? fmtNum(curvefit.leverage.trades_per_year, 0)
									: '—'}
								sub="{curvefit.leverage?.total_trades != null
									? fmtNum(curvefit.leverage.total_trades, 0)
									: '—'} total trades"
							/>
							<StatCard
								label="Avg hold"
								value={curvefit.leverage?.avg_holding_days != null
									? `${fmtNum(curvefit.leverage.avg_holding_days, 0)}d`
									: '—'}
								sub="max {curvefit.leverage?.max_holding_days != null
									? `${fmtNum(curvefit.leverage.max_holding_days, 0)}d`
									: '—'}"
							/>
							<StatCard
								label="Exposure"
								value={curvefit.leverage?.exposure_bars != null
									? fmtNum(curvefit.leverage.exposure_bars, 0)
									: '—'}
								sub="bars in market"
							/>
						</div>
						<SectionCard title="Trial surface" class="mt-4" flush>
							<Table>
								<TableHeader>
									<TableRow>
										<TableHead>{curvefit.param_key}</TableHead>
										<TableHead class="text-right">Sharpe</TableHead>
										<TableHead class="text-right">Sortino</TableHead>
										<TableHead class="text-right">Return</TableHead>
										<TableHead class="text-right">CAGR</TableHead>
										<TableHead class="text-right">Max DD</TableHead>
										<TableHead class="text-right">Win %</TableHead>
										<TableHead class="text-right">Trades</TableHead>
									</TableRow>
								</TableHeader>
								<TableBody>
									{#each curvefit.surface as r (r[curvefit.param_key])}
										<TableRow
											class={cn(r[curvefit.param_key] === curvefit.best_value && 'bg-primary/10')}
										>
											<TableCell>
												{r[curvefit.param_key]}{r[curvefit.param_key] === curvefit.best_value
													? ' ⭐'
													: ''}
											</TableCell>
											<TableCell class="tnum text-right">{fmtNum(r.sharpe, 2)}</TableCell>
											<TableCell class="tnum text-right">{fmtNum(r.sortino, 2)}</TableCell>
											<TableCell
												class="tnum text-right {r.total_return >= 0 ? 'text-gain' : 'text-loss'}"
											>
												{fmtPct(r.total_return)}
											</TableCell>
											<TableCell class="tnum text-right">{fmtPct(r.cagr)}</TableCell>
											<TableCell class="tnum text-right text-loss">
												{fmtPct(r.max_drawdown)}
											</TableCell>
											<TableCell class="tnum text-right">{fmtPct(r.win_rate)}</TableCell>
											<TableCell class="tnum text-right">
												{fmtNum(r.trades ?? r.num_trades, 0)}
											</TableCell>
										</TableRow>
									{/each}
								</TableBody>
							</Table>
						</SectionCard>
					{:else}
						<EmptyState
							title="No curve-fit diagnostics yet"
							description="Sweep one parameter and check whether the Sharpe surface is flat (robust) or peaked (curve-fitted), plus OOS train/test verdict and trade leverage."
						/>
					{/if}
				</TabsContent>

				<!-- ------------------------------------------------------- scenarios -->
				<TabsContent value="scen">
					<div class="mb-4 flex flex-wrap items-end gap-3">
						<div class="grid w-[160px] gap-2">
							<Label for="an-scen-symbol">Instrument</Label>
							<Input id="an-scen-symbol" type="text" bind:value={sweepSymbol} />
						</div>
						<Button onclick={runScen} disabled={running.scen || loadingMeta}>
							Run Scenario Replay
						</Button>
					</div>
					<p class="mb-4 text-xs text-muted-foreground">
						Replays the strategy on historical windows (COVID, 2022 bear, recent bull) plus hypothetical
						shocks (crash, melt-up, whipsaw) and diffs each against the full-sample baseline.
					</p>
					{#if scen}
						<div class="mb-3 flex flex-wrap gap-2">
							<StatusBadge tone="muted">
								Baseline {fmtPct(scen.baseline.metrics.total_return)} · Sharpe {fmtNum(
									scen.baseline.metrics.sharpe,
									2
								)}
							</StatusBadge>
							<StatusBadge tone="loss">DD {fmtPct(scen.baseline.metrics.max_drawdown)}</StatusBadge>
							<StatusBadge tone="muted">
								trades {fmtNum(scen.baseline.metrics.num_trades, 0)}
							</StatusBadge>
						</div>
						<SectionCard title="Scenario equity curves">
							<Chart option={scenOption} key={themeTick} height="320px" />
						</SectionCard>
						<SectionCard title="Scenario results" class="mt-4" flush>
							<Table>
								<TableHeader>
									<TableRow>
										<TableHead>Scenario</TableHead>
										<TableHead class="text-right">Return</TableHead>
										<TableHead class="text-right">Δ return</TableHead>
										<TableHead class="text-right">Sharpe</TableHead>
										<TableHead class="text-right">Δ Sharpe</TableHead>
										<TableHead class="text-right">Max DD</TableHead>
										<TableHead class="text-right">Trades</TableHead>
										<TableHead class="text-right">Bars</TableHead>
									</TableRow>
								</TableHeader>
								<TableBody>
									{#each scen.scenarios as s (s.id)}
										<TableRow>
											<TableCell class="whitespace-nowrap">
												{s.name} <StatusBadge tone="muted">{s.type}</StatusBadge>
											</TableCell>
											<TableCell
												class="tnum text-right {s.metrics.total_return >= 0
													? 'text-gain'
													: 'text-loss'}"
											>
												{fmtPct(s.metrics.total_return)}
											</TableCell>
											<TableCell
												class="tnum text-right {s.diff.total_return >= 0
													? 'text-gain'
													: 'text-loss'}"
											>
												{fmtSigned(s.diff.total_return * 100, 1)}%
											</TableCell>
											<TableCell class="tnum text-right">{fmtNum(s.metrics.sharpe, 2)}</TableCell>
											<TableCell
												class="tnum text-right {s.diff.sharpe >= 0 ? 'text-gain' : 'text-loss'}"
											>
												{fmtSigned(s.diff.sharpe, 2)}
											</TableCell>
											<TableCell class="tnum text-right text-loss">
												{fmtPct(s.metrics.max_drawdown)}
											</TableCell>
											<TableCell class="tnum text-right">
												{fmtNum(s.metrics.num_trades, 0)}
											</TableCell>
											<TableCell class="tnum text-right">{fmtNum(s.bars, 0)}</TableCell>
										</TableRow>
									{/each}
								</TableBody>
							</Table>
						</SectionCard>
					{:else}
						<EmptyState
							title="No scenario replay yet"
							description="Replay the strategy across crisis windows and hypothetical shocks to see where it breaks."
						/>
					{/if}
				</TabsContent>

				<!-- --------------------------------------------------- decision tools -->
				<TabsContent value="decide">
					<div class="mb-4 flex flex-wrap items-center gap-3">
						<Button onclick={runDecisionTools} disabled={running.decide}>
							{running.decide ? 'Running…' : 'Run Decision Tools'}
						</Button>
						<span class="text-xs text-muted-foreground">
							Signal quality (IC/hit-rate/decay), Kelly sizing + risk of ruin, and drawdown recovery for
							{sweepSymbol} · {strategyName}.
						</span>
					</div>

					{#if sq}
						<SectionCard title="Signal quality — {sq.symbol} · {sq.strategy}">
							<div class="mb-3 grid gap-4 sm:grid-cols-2 lg:grid-cols-4">
								{#each sq.horizons as h (h)}
									<StatCard
										label="IC ({h}d)"
										value={fmtNum(sq.ic[h], 4)}
										tone={confTone(sq.ic[h])}
										sub="hit {sq.hit_rate[h] != null ? fmtPct(sq.hit_rate[h]) : '—'}"
									/>
								{/each}
								<StatCard
									label="Lifetime Sharpe"
									value={fmtNum(sq.lifetime_sharpe, 2)}
									sub="12m {fmtNum(sq.rolling_sharpe?.['12m']?.recent, 2)}"
								/>
								<StatCard
									label="Long leg"
									value={sq.legs.long?.hit_rate != null ? fmtPct(sq.legs.long.hit_rate) : '—'}
									tone={confTone(sq.legs.long?.avg_1d_ret)}
									sub="avg {fmtPct(sq.legs.long?.avg_1d_ret)}"
								/>
								<StatCard
									label="Short leg"
									value={sq.legs.short?.hit_rate != null ? fmtPct(sq.legs.short.hit_rate) : '—'}
									tone={confTone(sq.legs.short?.avg_1d_ret)}
									sub="avg {fmtPct(sq.legs.short?.avg_1d_ret)}"
								/>
							</div>
							{#if sq.decayed_flag}
								<p class="rounded-md border border-warn/30 bg-warn/12 p-2.5 text-sm text-warn">
									⚠ {sq.verdict}
								</p>
							{:else}
								<p class="rounded-md border border-gain/30 bg-gain/12 p-2.5 text-sm text-gain">
									{sq.verdict}
								</p>
							{/if}
						</SectionCard>
					{/if}

					{#if kelly && !kelly.error}
						<SectionCard title="Kelly sizing &amp; risk of ruin" class="mt-4">
							<div class="mb-3 grid gap-4 sm:grid-cols-2 lg:grid-cols-4">
								<StatCard
									label="Win rate"
									value={fmtPct(kelly.win_rate)}
									sub="{fmtNum(kelly.n_trades, 0)} trades"
								/>
								<StatCard
									label="Payoff ratio"
									value={fmtNum(kelly.avg_payoff_ratio_b, 2)}
									sub="avg win {fmtMoney(kelly.avg_win)}"
								/>
								<StatCard
									label="Kelly (half)"
									value={kelly.kelly_pct.half != null ? fmtPct(kelly.kelly_pct.half / 100) : '—'}
									sub="full {kelly.kelly_pct.full != null
										? fmtPct(kelly.kelly_pct.full / 100)
										: '—'}"
								/>
								<StatCard
									label="Max consecutive"
									value={fmtNum(kelly.max_consecutive_losses, 0)}
									sub="losses in a row"
								/>
							</div>
							<Table>
								<TableHeader>
									<TableRow>
										<TableHead>Risk per trade</TableHead>
										{#each Object.keys(kelly.ruin_probability_by_risk_pct) as r (r)}
											<TableHead class="text-right">{r}%</TableHead>
										{/each}
									</TableRow>
								</TableHeader>
								<TableBody>
									<TableRow>
										<TableCell>Ruin probability</TableCell>
										{#each Object.entries(kelly.ruin_probability_by_risk_pct) as [r, v] (r)}
											<TableCell
												class="tnum text-right {ruinTone(v) === 'loss'
													? 'text-loss'
													: ruinTone(v) === 'warn'
														? 'text-warn'
														: 'text-gain'}"
											>
												{fmtPct(v)}
											</TableCell>
										{/each}
									</TableRow>
								</TableBody>
							</Table>
						</SectionCard>
					{:else if kelly && kelly.error}
						<p
							class="rounded-lg border border-destructive/30 bg-destructive/10 p-3 text-sm text-destructive"
						>
							{kelly.error}
						</p>
					{/if}

					{#if recov}
						<SectionCard title="Drawdown recovery" class="mt-4">
							<div class="grid gap-4 sm:grid-cols-2 lg:grid-cols-4">
								<StatCard
									label="Median recover"
									value={recov.stats?.median_days != null
										? `${fmtNum(recov.stats.median_days, 0)}d`
										: '—'}
									sub="{fmtNum(recov.stats?.n_episodes ?? 0, 0)} episodes"
								/>
								<StatCard
									label="75th pct"
									value={recov.stats?.p75_days != null
										? `${fmtNum(recov.stats.p75_days, 0)}d`
										: '—'}
									sub="time to recover"
								/>
								<StatCard
									label="95th pct"
									value={recov.stats?.p95_days != null
										? `${fmtNum(recov.stats.p95_days, 0)}d`
										: '—'}
									sub="worst recover"
								/>
								<StatCard
									label="Current max DD"
									value={recov.current_max_drawdown_pct != null
										? `${fmtNum(recov.current_max_drawdown_pct, 1)}%`
										: '—'}
									tone="loss"
									sub="deepest drawdown"
								/>
							</div>
							{#if recov.episodes?.length}
								<div class="mt-3">
									<Table>
										<TableHeader>
											<TableRow>
												<TableHead>Start</TableHead>
												<TableHead>End</TableHead>
												<TableHead class="text-right">Depth</TableHead>
												<TableHead class="text-right">Recovery</TableHead>
											</TableRow>
										</TableHeader>
										<TableBody>
											{#each recov.episodes.slice(-8) as e (e.start + e.end)}
												<TableRow>
													<TableCell class="text-xs">{e.start}</TableCell>
													<TableCell class="text-xs">{e.end ?? '—'}</TableCell>
													<TableCell class="tnum text-right text-loss">
														{e.depth_pct != null ? `${fmtNum(e.depth_pct, 1)}%` : '—'}
													</TableCell>
													<TableCell class="tnum text-right">
														{e.recovery_days != null ? fmtNum(e.recovery_days, 0) : 'open'}
													</TableCell>
												</TableRow>
											{/each}
										</TableBody>
									</Table>
								</div>
							{/if}
						</SectionCard>
					{/if}
				</TabsContent>

				<!-- ---------------------------------------------------------- refit -->
				<TabsContent value="refit">
					<div class="mb-4 flex flex-wrap items-end gap-3">
						<div class="grid w-[170px] gap-2">
							<Label for="an-refit-param">Refit parameter</Label>
							<Input id="an-refit-param" type="text" bind:value={refitParam} />
						</div>
						<div class="grid w-[220px] gap-2">
							<Label for="an-refit-values">Values (csv)</Label>
							<Input id="an-refit-values" type="text" bind:value={refitValues} />
						</div>
						<div class="grid w-[110px] gap-2">
							<Label for="an-refit-windows">Windows</Label>
							<Input
								id="an-refit-windows"
								type="number"
								min="2"
								max="12"
								bind:value={refitWindows}
							/>
						</div>
						<Button onclick={runRefit} disabled={runningRefit || loadingMeta}>
							{runningRefit ? 'Running…' : 'Run Refit Walk-Forward'}
						</Button>
					</div>
					<p class="mb-4 text-xs text-muted-foreground">
						Per-window train-slice parameter refit (#57): the best {refitParam} is re-chosen on each train
						slice, then evaluated on the untouched test slice out-of-sample. Tracks param drift and OOS
						persistence.
					</p>
					<div class="mb-4 flex flex-wrap items-end gap-3">
						<div class="grid w-[170px] gap-2">
							<Label for="an-hm-param">Heatmap param</Label>
							<Input id="an-hm-param" type="text" bind:value={hmParam} />
						</div>
						<div class="grid w-[240px] gap-2">
							<Label for="an-hm-values">Values (csv)</Label>
							<Input id="an-hm-values" type="text" bind:value={hmValues} />
						</div>
						<Button variant="secondary" onclick={runHm} disabled={runningHm || loadingMeta}>
							{runningHm ? 'Running…' : 'Heatmap (param × window)'}
						</Button>
					</div>
					{#if wfhm}
						<p class="mb-3 text-xs text-muted-foreground">
							Most common best {wfhm.param_key}:
							<span class="font-semibold text-primary">{wfhm.best_value_overall}</span> — watch whether
							the bright column drifts between windows.
						</p>
						<SectionCard title="Parameter × window surface">
							<Chart option={hmOption} key={themeTick} height="320px" />
						</SectionCard>
					{/if}
					{#if refit}
						<div class="my-4 grid gap-4 sm:grid-cols-2 lg:grid-cols-4">
							<StatCard
								label="OOS {refit.primary} mean"
								value={fmtNum(refit.summary.oos_primary_mean, 2)}
								sub="min {fmtNum(refit.summary.oos_primary_min, 2)}"
							/>
							<StatCard
								label="Positive OOS"
								value={fmtPct(refit.summary.positive_oos_share)}
								sub="of {fmtNum(refit.summary.n_windows, 0)} windows"
							/>
							<StatCard
								label="Param CV"
								value={refit.summary.param_cv == null ? '—' : fmtNum(refit.summary.param_cv, 3)}
								sub="range {refit.summary.param_min} → {refit.summary.param_max}"
							/>
							<StatCard
								label="Persistence"
								value={refit.summary.persistence_corr == null
									? '—'
									: fmtNum(refit.summary.persistence_corr, 2)}
								sub="train↔test corr"
							/>
						</div>
						<div class="mb-3">
							<StatusBadge tone="info">{refit.verdict}</StatusBadge>
						</div>
						<SectionCard title="Refit vs out-of-sample">
							<Chart option={refitOption} key={themeTick} height="300px" />
						</SectionCard>
						<SectionCard title="Per-window refit" class="mt-4" flush>
							<Table>
								<TableHeader>
									<TableRow>
										<TableHead>Window</TableHead>
										<TableHead>Train</TableHead>
										<TableHead>Test</TableHead>
										<TableHead class="text-right">Best {refit.param_key}</TableHead>
										<TableHead class="text-right">Train {refit.primary}</TableHead>
										<TableHead class="text-right">OOS {refit.primary}</TableHead>
									</TableRow>
								</TableHeader>
								<TableBody>
									{#each refit.windows as w (w.window)}
										<TableRow>
											<TableCell>W{w.window}</TableCell>
											<TableCell class="text-xs">{w.train_start} → {w.train_end}</TableCell>
											<TableCell class="text-xs">{w.test_start} → {w.test_end}</TableCell>
											<TableCell class="tnum text-right text-primary">{w.best_value}</TableCell>
											<TableCell class="tnum text-right">{fmtNum(w.train_primary, 2)}</TableCell>
											<TableCell
												class="tnum text-right {w.test_primary >= 0 ? 'text-gain' : 'text-loss'}"
											>
												{fmtNum(w.test_primary, 2)}
											</TableCell>
										</TableRow>
									{/each}
								</TableBody>
							</Table>
						</SectionCard>
					{:else}
						<EmptyState
							title="No refit run yet"
							description="Run a refit walk-forward to test whether the best parameter actually persists out-of-sample."
						/>
					{/if}
				</TabsContent>

				<!-- --------------------------------------------------- significance -->
				<TabsContent value="sig">
					<div class="mb-4 flex flex-wrap items-end gap-3">
						<div class="grid w-[160px] gap-2">
							<Label for="an-sig-symbol">Instrument</Label>
							<Input id="an-sig-symbol" type="text" bind:value={sweepSymbol} />
						</div>
						<div class="grid w-[180px] gap-2">
							<Label for="an-sig-trials">Trials searched</Label>
							<Input id="an-sig-trials" type="number" min="1" bind:value={sigTrials} />
						</div>
						<div class="grid w-[220px] gap-2">
							<Label for="an-sig-pbo">PBO values (csv)</Label>
							<Input id="an-sig-pbo" type="text" bind:value={pboValues} />
						</div>
						<Button onclick={runSig} disabled={runningSig || loadingMeta}>
							{runningSig ? 'Running…' : 'Run Significance + PBO'}
						</Button>
					</div>
					<p class="mb-4 text-xs text-muted-foreground">
						#56: Sharpe t-stat, 90% bootstrap CI, deflated Sharpe (penalizes the number of backtests
						tried), multiple-testing corrected p-values, and backtest overfitting probability (PBO).
					</p>
					{#if sig}
						<div class="mb-3 grid gap-4 sm:grid-cols-2 lg:grid-cols-3 xl:grid-cols-6">
							<StatCard
								label="Sharpe"
								value={fmtNum(sig.sharpe, 2)}
								tone={confTone(sig.sharpe)}
								sub="t = {fmtNum(sig.sharpe_t_stat, 2)}"
							/>
							<StatCard label="p-value" value={sig.p_value} sub="n={fmtNum(sig.n_bars, 0)} bars" />
							<StatCard
								label="Sharpe 90% CI"
								value="{fmtNum(sig.sharpe_ci_90.low, 2)} … {fmtNum(sig.sharpe_ci_90.high, 2)}"
								sub="bootstrap"
							/>
							<StatCard
								label="Deflated Sharpe"
								value={fmtNum(sig.deflated_sharpe, 2)}
								tone={sig.dsr_significant ? 'gain' : 'warn'}
								sub="vs E[max] {fmtNum(sig.expected_max_sharpe_at_trials, 2)} @ {fmtNum(
									sig.n_trials,
									0
								)} trials"
							/>
							<StatCard
								label="p (Bonferroni)"
								value={sig.p_bonferroni}
								sub="Sidak {sig.p_sidak}"
							/>
							<StatCard
								label="Skew / kurt"
								value="{fmtNum(sig.skew, 2)} / {fmtNum(sig.excess_kurtosis, 2)}"
								sub="excess kurtosis"
							/>
						</div>
						<div class="mb-3">
							<StatusBadge tone="info">{sig.guidance}</StatusBadge>
						</div>
					{/if}
					{#if pbo}
						<SectionCard title="Backtest overfitting probability (PBO)" class="mt-4">
							<div class="grid gap-4 sm:grid-cols-3">
								<StatCard
									label="PBO"
									value={fmtNum(pbo.pbo, 2)}
									tone={pboTone(pbo.pbo)}
									sub="{fmtNum(pbo.n_configs, 0)} configs × {fmtNum(pbo.n_splits, 0)} splits"
								/>
								<StatCard
									label="Mean OOS rank"
									value={fmtNum(pbo.mean_oos_rank, 2)}
									sub="0 = best stays best"
								/>
								<StatCard label="Verdict" value={pbo.verdict} />
							</div>
						</SectionCard>
					{/if}
					{#if !sig && !pbo}
						<EmptyState
							title="No significance analysis yet"
							description="Run significance analysis to see whether the Sharpe is real after multiple-testing correction."
						/>
					{/if}
				</TabsContent>

				<!-- ------------------------------------------------------- ensemble -->
				<TabsContent value="ens">
					<div class="mb-4 flex flex-wrap items-end gap-3">
						<div class="grid w-[360px] gap-2">
							<Label for="an-ens-strategies">Strategies (csv)</Label>
							<Input id="an-ens-strategies" type="text" bind:value={ensStrategies} />
						</div>
						<div class="grid w-[160px] gap-2">
							<Label for="an-ens-method">Method</Label>
							<Select type="single" items={ENS_METHOD_ITEMS} bind:value={ensMethod}>
								<SelectTrigger id="an-ens-method" class="w-full">
									<SelectValue />
								</SelectTrigger>
								<SelectContent>
									{#each ENS_METHOD_ITEMS as it (it.value)}
										<SelectItem value={it.value}>{it.label}</SelectItem>
									{/each}
								</SelectContent>
							</Select>
						</div>
						<Button onclick={runEns} disabled={runningEns || loadingMeta}>
							{runningEns ? 'Running…' : 'Build Ensemble'}
						</Button>
					</div>
					{#if ens}
						<div class="mb-4 grid gap-4 sm:grid-cols-2 lg:grid-cols-4">
							<StatCard
								label="Combined Sharpe"
								value={fmtNum(ens.metrics.sharpe, 2)}
								tone={confTone(ens.metrics.sharpe)}
								sub={ens.method}
							/>
							<StatCard
								label="Combined Return"
								value={fmtPct(ens.metrics.total_return)}
								tone={ens.metrics.total_return >= 0 ? 'gain' : 'loss'}
								sub="max DD {fmtPct(ens.metrics.max_drawdown)}"
							/>
							<StatCard
								label="Annual vol"
								value={fmtPct(ens.metrics.annual_vol)}
								sub="avg exposure {fmtPct(ens.metrics.avg_exposure)}"
							/>
							<StatCard
								label="Weights"
								value={ens.labels.map((l) => `${l}: ${fmtNum(ens.weights[l], 2)}`).join(' · ')}
							/>
						</div>
						<SectionCard title="Ensemble vs members">
							<Chart option={ensOption} key={themeTick} height="320px" />
						</SectionCard>
						<SectionCard title="Per-strategy metrics &amp; pairwise correlation" class="mt-4" flush>
							<Table>
								<TableHeader>
									<TableRow>
										<TableHead>Strategy</TableHead>
										<TableHead class="text-right">Return</TableHead>
										<TableHead class="text-right">Sharpe</TableHead>
										<TableHead class="text-right">Sortino</TableHead>
										<TableHead class="text-right">Max DD</TableHead>
										<TableHead class="text-right">Trades</TableHead>
										<TableHead class="text-right">Vol ann</TableHead>
									</TableRow>
								</TableHeader>
								<TableBody>
									{#each ens.members as m (m.label)}
										<TableRow>
											<TableCell>{m.label}</TableCell>
											<TableCell
												class="tnum text-right {m.metrics.total_return >= 0
													? 'text-gain'
													: 'text-loss'}"
											>
												{fmtPct(m.metrics.total_return)}
											</TableCell>
											<TableCell class="tnum text-right">{fmtNum(m.metrics.sharpe, 2)}</TableCell>
											<TableCell class="tnum text-right">{fmtNum(m.metrics.sortino, 2)}</TableCell>
											<TableCell class="tnum text-right text-loss">
												{fmtPct(m.metrics.max_drawdown)}
											</TableCell>
											<TableCell class="tnum text-right">
												{fmtNum(m.metrics.num_trades, 0)}
											</TableCell>
											<TableCell class="tnum text-right">{fmtPct(m.metrics.annual_vol)}</TableCell>
										</TableRow>
									{/each}
								</TableBody>
							</Table>
							<p class="px-4 py-3 text-xs text-muted-foreground">
								Highest cross-correlation: {ens.labels[0]} × {ens.labels[1]} = {fmtNum(
									ens.correlation.matrix[0][1],
									2
								)}
							</p>
						</SectionCard>
					{:else}
						<EmptyState
							title="No ensemble yet"
							description="Combine 2+ strategies into an equal-risk or consensus portfolio-of-strategies."
						/>
					{/if}
				</TabsContent>

				<!-- ------------------------------------------------------ portfolio -->
				<TabsContent value="port">
					<div class="mb-4 flex flex-wrap items-end gap-3">
						<div class="grid w-[320px] gap-2">
							<Label for="an-port-symbols">Symbols (csv)</Label>
							<Input id="an-port-symbols" type="text" bind:value={portSymbols} />
						</div>
						<Button onclick={runPort} disabled={runningPort || loadingMeta}>
							{runningPort ? 'Running…' : 'Construct Portfolio'}
						</Button>
					</div>
					<p class="mb-4 text-xs text-muted-foreground">
						#62: from the symbols' return series (2015+), covariance-shrunk Markowitz max-Sharpe,
						risk-parity, inverse-vol and equal-weight portfolios with a comparison table.
					</p>
					{#if port}
						<div class="mb-3">
							<StatusBadge tone="gain">Best method: {port.best_method}</StatusBadge>
						</div>
						<SectionCard title="Method weights">
							<Chart option={portOption} key={themeTick} height="300px" />
						</SectionCard>
						<SectionCard title="Allocation comparison" class="mt-4" flush>
							<Table>
								<TableHeader>
									<TableRow>
										<TableHead>Method</TableHead>
										{#each port.labels as l (l)}
											<TableHead class="text-right">{l}</TableHead>
										{/each}
										<TableHead class="text-right">Ann ret</TableHead>
										<TableHead class="text-right">Ann vol</TableHead>
										<TableHead class="text-right">Sharpe</TableHead>
									</TableRow>
								</TableHeader>
								<TableBody>
									{#each Object.entries(port.methods) as [name, m] (name)}
										<TableRow class={cn(name === port.best_method && 'bg-primary/10')}>
											<TableCell>
												{name}{name === port.best_method ? ' ⭐' : ''}
											</TableCell>
											{#each port.labels as l (l)}
												<TableCell class="tnum text-right">{fmtNum(m.weights[l], 2)}</TableCell>
											{/each}
											<TableCell
												class="tnum text-right {m.return >= 0 ? 'text-gain' : 'text-loss'}"
											>
												{fmtPct(m.return)}
											</TableCell>
											<TableCell class="tnum text-right">{fmtPct(m.vol)}</TableCell>
											<TableCell class="tnum text-right">{fmtNum(m.sharpe, 2)}</TableCell>
										</TableRow>
									{/each}
								</TableBody>
							</Table>
						</SectionCard>
					{:else}
						<EmptyState
							title="No portfolio yet"
							description="Build a long-only portfolio allocation from historical return series."
						/>
					{/if}
				</TabsContent>

				<!-- --------------------------------------------------------- stress -->
				<TabsContent value="stress">
					<div class="mb-4 flex flex-wrap items-end gap-3">
						<div class="grid w-[130px] gap-2">
							<Label for="an-st-vol">Vol ×</Label>
							<Input
								id="an-st-vol"
								type="number"
								step="0.1"
								min="0.1"
								max="5"
								bind:value={stVol}
							/>
						</div>
						<div class="grid w-[120px] gap-2">
							<Label for="an-st-fee">Fees ×</Label>
							<Input
								id="an-st-fee"
								type="number"
								step="0.5"
								min="0"
								max="100"
								bind:value={stFee}
							/>
						</div>
						<div class="grid w-[120px] gap-2">
							<Label for="an-st-slippage">Slippage ×</Label>
							<Input
								id="an-st-slippage"
								type="number"
								step="0.5"
								min="0"
								max="100"
								bind:value={stSlippage}
							/>
						</div>
						<div class="grid w-[110px] gap-2">
							<Label for="an-st-crash">Crash %</Label>
							<Input
								id="an-st-crash"
								type="number"
								min="0"
								max="100"
								bind:value={stCrashPct}
							/>
						</div>
						<div class="grid w-[100px] gap-2">
							<Label for="an-st-crash-days">Crash days</Label>
							<Input id="an-st-crash-days" type="number" min="0" bind:value={stCrashDays} />
						</div>
						<Button onclick={runStress} disabled={runningStress || loadingMeta}>
							{runningStress ? 'Running…' : 'Stress + Dividends'}
						</Button>
					</div>
					{#if stress}
						<SectionCard title="Stress scenarios" flush>
							<Table>
								<TableHeader>
									<TableRow>
										<TableHead>Scenario</TableHead>
										<TableHead class="text-right">Return</TableHead>
										<TableHead class="text-right">Δ Return</TableHead>
										<TableHead class="text-right">Sharpe</TableHead>
										<TableHead class="text-right">Δ Sharpe</TableHead>
										<TableHead class="text-right">Max DD</TableHead>
										<TableHead class="text-right">Ann vol</TableHead>
									</TableRow>
								</TableHeader>
								<TableBody>
									<TableRow>
										<TableCell>Baseline</TableCell>
										<TableCell
											class="tnum text-right {stress.baseline.total_return >= 0
												? 'text-gain'
												: 'text-loss'}"
										>
											{fmtPct(stress.baseline.total_return)}
										</TableCell>
										<TableCell class="tnum text-right">—</TableCell>
										<TableCell class="tnum text-right">
											{fmtNum(stress.baseline.sharpe, 2)}
										</TableCell>
										<TableCell class="tnum text-right">—</TableCell>
										<TableCell class="tnum text-right text-loss">
											{fmtPct(stress.baseline.max_drawdown)}
										</TableCell>
										<TableCell class="tnum text-right">
											{fmtPct(stress.baseline.annual_vol)}
										</TableCell>
									</TableRow>
									{#each stress.scenarios as s (s.id)}
										<TableRow>
											<TableCell>{s.name}</TableCell>
											<TableCell
												class="tnum text-right {s.metrics.total_return >= 0
													? 'text-gain'
													: 'text-loss'}"
											>
												{fmtPct(s.metrics.total_return)}
											</TableCell>
											<TableCell
												class="tnum text-right {s.diff.total_return >= 0
													? 'text-gain'
													: 'text-loss'}"
											>
												{fmtSigned(s.diff.total_return * 100, 1)}%
											</TableCell>
											<TableCell class="tnum text-right">{fmtNum(s.metrics.sharpe, 2)}</TableCell>
											<TableCell
												class="tnum text-right {s.diff.sharpe >= 0 ? 'text-gain' : 'text-loss'}"
											>
												{fmtSigned(s.diff.sharpe, 2)}
											</TableCell>
											<TableCell class="tnum text-right text-loss">
												{fmtPct(s.metrics.max_drawdown)}
											</TableCell>
											<TableCell class="tnum text-right">
												{fmtPct(s.metrics.annual_vol)}
											</TableCell>
										</TableRow>
									{/each}
								</TableBody>
							</Table>
						</SectionCard>
					{/if}
					{#if dividends}
						{#if dividends.error}
							<p
								class="mt-4 rounded-lg border border-destructive/30 bg-destructive/10 p-3 text-sm text-destructive"
							>
								{dividends.error}
							</p>
						{:else}
							<div class="my-4 grid gap-4 sm:grid-cols-2 lg:grid-cols-4">
								<StatCard
									label="Price return"
									value={fmtPct(dividends.price_total_return)}
								/>
								<StatCard
									label="Return with dividend cash"
									value={fmtPct(dividends.total_return_with_dividends)}
									tone="gain"
									sub="div contribution {fmtPct(dividends.dividend_contribution_pp)}"
								/>
								<StatCard
									label="Div yield (ann)"
									value={fmtPct(dividends.annualized_dividend_yield)}
									sub="{fmtNum(dividends.dividend_payouts, 0)} payouts"
								/>
								<StatCard
									label="Div share of return"
									value={dividends.dividend_share_of_return == null
										? '—'
										: fmtPct(dividends.dividend_share_of_return)}
								/>
							</div>
							<SectionCard title="Price return vs return with dividend cash"
								description="Both curves use the same raw-price trades. Implied dividends stay in cash.">
								<Chart option={divOption} key={themeTick} height="300px" />
							</SectionCard>
						{/if}
					{/if}
					{#if !stress && !dividends}
						<EmptyState
							title="No stress test yet"
							description="Stress-test the strategy and compare price return with the return after estimated dividends."
						/>
					{/if}
				</TabsContent>

				<!-- -------------------------------------------------------- regimes -->
				<TabsContent value="regimes">
					<div class="mb-4 flex flex-wrap items-end gap-3">
						<div class="grid w-[130px] gap-2">
							<Label for="an-reg-symbol">Instrument</Label>
							<Input id="an-reg-symbol" type="text" bind:value={sweepSymbol} />
						</div>
						<div class="grid w-[120px] gap-2">
							<Label for="an-reg-states">States</Label>
							<Select
								type="single"
								items={REG_STATE_ITEMS}
								value={String(regStates)}
								onValueChange={(v) => (regStates = Number(v))}
							>
								<SelectTrigger id="an-reg-states" class="w-full">
									<SelectValue />
								</SelectTrigger>
								<SelectContent>
									{#each REG_STATE_ITEMS as it (it.value)}
										<SelectItem value={it.value}>{it.label}</SelectItem>
									{/each}
								</SelectContent>
							</Select>
						</div>
						<Button onclick={runRegimes} disabled={runningReg || loadingMeta}>
							{runningReg ? 'Running…' : 'Detect Regimes (HMM)'}
						</Button>
					</div>
					<p class="mb-4 text-xs text-muted-foreground">
						#53: a Gaussian HMM (returns + rolling vol) finds the market's hidden states. Strategy
						performance is grouped by regime from one backtest.
					</p>
					{#if regimes}
						<div class="mb-4 grid gap-4 sm:grid-cols-2 lg:grid-cols-4">
							{#each regimes.state_stats as st (st.state)}
								<StatCard
									label="Regime {st.state} · {st.label}"
									value={fmtPct(st.share)}
									sub="strat Sharpe {st.strat_sharpe == null
										? '—'
										: fmtNum(st.strat_sharpe, 2)} · mkt vol {fmtPct(st.market_vol_ann)}"
								/>
							{/each}
						</div>
						<SectionCard title="Performance by regime" flush>
							<Table>
								<TableHeader>
									<TableRow>
										<TableHead>Regime</TableHead>
										<TableHead class="text-right">Share</TableHead>
										<TableHead class="text-right">Mkt daily</TableHead>
										<TableHead class="text-right">Mkt vol</TableHead>
										<TableHead class="text-right">Strat daily</TableHead>
										<TableHead class="text-right">Strat vol</TableHead>
										<TableHead class="text-right">Strat Sharpe</TableHead>
									</TableRow>
								</TableHeader>
								<TableBody>
									{#each regimes.state_stats as st (st.state)}
										<TableRow>
											<TableCell>
												{st.label} <StatusBadge tone="muted">S{st.state}</StatusBadge>
											</TableCell>
											<TableCell class="tnum text-right">{fmtPct(st.share)}</TableCell>
											<TableCell
												class="tnum text-right {st.market_avg_daily >= 0
													? 'text-gain'
													: 'text-loss'}"
											>
												{fmtPct(st.market_avg_daily)}
											</TableCell>
											<TableCell class="tnum text-right">{fmtPct(st.market_vol_ann)}</TableCell>
											<TableCell
												class="tnum text-right {st.strat_avg_daily >= 0
													? 'text-gain'
													: 'text-loss'}"
											>
												{fmtPct(st.strat_avg_daily)}
											</TableCell>
											<TableCell class="tnum text-right">{fmtPct(st.strat_vol_ann)}</TableCell>
											<TableCell class="tnum text-right">
												{st.strat_sharpe == null ? '—' : fmtNum(st.strat_sharpe, 2)}
											</TableCell>
										</TableRow>
									{/each}
								</TableBody>
							</Table>
						</SectionCard>
						<SectionCard title="State transition matrix" class="mt-4" flush>
							<Table>
								<TableHeader>
									<TableRow>
										<TableHead>from \ to</TableHead>
										{#each regimes.state_stats as st (st.state)}
											<TableHead class="text-right">{st.label}</TableHead>
										{/each}
									</TableRow>
								</TableHeader>
								<TableBody>
									{#each regimes.state_stats as st (st.state)}
										<TableRow>
											<TableCell>{st.label}</TableCell>
											{#each regimes.state_stats as st2 (st2.state)}
												<TableCell class="tnum text-right">
													{fmtNum(regimes.transition_matrix[st.state]?.[st2.state], 2)}
												</TableCell>
											{/each}
										</TableRow>
									{/each}
								</TableBody>
							</Table>
						</SectionCard>
						<SectionCard title="Contiguous regime episodes" class="mt-4" flush>
							<ScrollArea class="h-[260px]">
								<Table>
									<TableHeader>
										<TableRow>
											<TableHead>Start</TableHead>
											<TableHead>End</TableHead>
											<TableHead>Regime</TableHead>
											<TableHead class="text-right">Days</TableHead>
										</TableRow>
									</TableHeader>
									<TableBody>
										{#each regimes.episodes.slice(-40) as e (e.start)}
											<TableRow>
												<TableCell class="text-xs">{e.start}</TableCell>
												<TableCell class="text-xs">{e.end}</TableCell>
												<TableCell><StatusBadge tone="muted">{e.label}</StatusBadge></TableCell>
												<TableCell class="tnum text-right">{fmtNum(e.days, 0)}</TableCell>
											</TableRow>
										{/each}
									</TableBody>
								</Table>
							</ScrollArea>
						</SectionCard>
					{:else}
						<EmptyState
							title="No regime detection yet"
							description="Run HMM regime detection to see which hidden states the market cycles through and how the strategy performs in each."
						/>
					{/if}
				</TabsContent>

				<!-- --------------------------------------------------- plan grading -->
				<TabsContent value="grading">
					<div class="mb-4 flex flex-wrap items-center gap-3">
						<Button onclick={runGrading} disabled={gradingLoading}>
							{gradingLoading ? 'Loading…' : 'Load Plan Grading'}
						</Button>
						<span class="text-xs text-muted-foreground">
							Closed-loop feedback: per-strategy hit rate, expectancy, avg R and cumulative-R curves from
							graded (closed) plan ideas.
						</span>
					</div>

					{#if gradingError}
						<p
							class="mb-4 rounded-lg border border-destructive/30 bg-destructive/10 p-3 text-sm text-destructive"
						>
							{gradingError}
						</p>
					{/if}

					{#if grading}
						{#if grading.error}
							<p
								class="rounded-lg border border-destructive/30 bg-destructive/10 p-3 text-sm text-destructive"
							>
								{grading.error}
							</p>
						{:else if grading.strategies?.length}
							<div class="mb-4 grid gap-4 sm:grid-cols-2 lg:grid-cols-4">
								<StatCard
									label="Graded ideas"
									value={grading.overall?.n_ideas != null ? fmtNum(grading.overall.n_ideas, 0) : '—'}
									sub="{grading.overall?.n_plans != null
										? fmtNum(grading.overall.n_plans, 0)
										: '—'} plans"
								/>
								<StatCard
									label="Win rate"
									value={grading.overall?.win_rate != null ? fmtPct(grading.overall.win_rate) : '—'}
								/>
								<StatCard
									label="Expectancy R"
									value={grading.overall?.expectancy_r != null
										? fmtNum(grading.overall.expectancy_r, 2)
										: '—'}
									tone={confTone(grading.overall?.expectancy_r)}
									sub="per trade"
								/>
								<StatCard
									label="Total R"
									value={grading.overall?.total_r != null ? fmtNum(grading.overall.total_r, 2) : '—'}
									tone={confTone(grading.overall?.total_r)}
								/>
							</div>

							<SectionCard title="Cumulative R by strategy">
								<Chart option={gradingOption} key={themeTick} height="320px" />
							</SectionCard>

							<SectionCard title="Per-strategy grading" class="mt-4" flush>
								<Table>
									<TableHeader>
										<TableRow>
											<TableHead>Strategy</TableHead>
											<TableHead class="text-right">Trades</TableHead>
											<TableHead class="text-right">Win rate</TableHead>
											<TableHead class="text-right">Expectancy R</TableHead>
											<TableHead class="text-right">Avg R</TableHead>
											<TableHead class="text-right">Total R</TableHead>
										</TableRow>
									</TableHeader>
									<TableBody>
										{#each grading.strategies as s (s.name)}
											<TableRow
												class={cn(
													'cursor-pointer',
													s.name === gradingActive && 'bg-primary/10'
												)}
												onclick={() => (gradingActive = s.name)}
											>
												<TableCell>{s.name}</TableCell>
												<TableCell class="tnum text-right">{fmtNum(s.count, 0)}</TableCell>
												<TableCell class="tnum text-right">{fmtPct(s.win_rate)}</TableCell>
												<TableCell
													class="tnum text-right {confTone(s.expectancy_r) === 'loss'
														? 'text-loss'
														: 'text-gain'}"
												>
													{fmtNum(s.expectancy_r, 2)}
												</TableCell>
												<TableCell
													class="tnum text-right {confTone(s.avg_r) === 'loss'
														? 'text-loss'
														: 'text-gain'}"
												>
													{s.avg_r != null ? fmtNum(s.avg_r, 2) : '—'}
												</TableCell>
												<TableCell
													class="tnum text-right {confTone(s.total_r) === 'loss'
														? 'text-loss'
														: 'text-gain'}"
												>
													{fmtNum(s.total_r, 2)}
												</TableCell>
											</TableRow>
										{/each}
									</TableBody>
								</Table>
							</SectionCard>

							{#if grading.plans?.length}
								<SectionCard title="By plan" class="mt-4" flush>
									<ScrollArea class="h-[300px]">
										<Table>
											<TableHeader>
												<TableRow>
													<TableHead>Date</TableHead>
													<TableHead>Plan</TableHead>
													<TableHead class="text-right">Ideas</TableHead>
													<TableHead class="text-right">Wins</TableHead>
													<TableHead class="text-right">Total R</TableHead>
												</TableRow>
											</TableHeader>
											<TableBody>
												{#each grading.plans as p (p.plan_id)}
													<TableRow>
														<TableCell class="text-xs">{p.date ?? '—'}</TableCell>
														<TableCell class="max-w-[340px] truncate">
															{p.title ?? p.plan_id}
														</TableCell>
														<TableCell class="tnum text-right">{fmtNum(p.n_ideas, 0)}</TableCell>
														<TableCell class="tnum text-right">{fmtNum(p.wins, 0)}</TableCell>
														<TableCell
															class="tnum text-right {confTone(p.total_r) === 'loss'
																? 'text-loss'
																: 'text-gain'}"
														>
															{fmtNum(p.total_r, 2)}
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
								title="No graded plans yet"
								description="Plans appear here once their trade ideas have closed (journaled, or resolvable against market bars)."
							/>
						{/if}
					{:else if !gradingError}
						<EmptyState
							title="No grading loaded"
							description="Load plan grading to see per-strategy hit rate, expectancy and cumulative-R curves."
						/>
					{/if}
				</TabsContent>

				<!-- ---------------------------------------------------- attribution -->
				<TabsContent value="attribution">
					<div class="mb-4 flex flex-wrap items-center gap-3">
						<div class="grid w-[120px] gap-2">
							<Label for="an-attr-days">Lookback (days)</Label>
							<Input
								id="an-attr-days"
								type="number"
								min="1"
								max="365"
								bind:value={attributionDays}
							/>
						</div>
						<Button onclick={runAttribution} disabled={attributionLoading}>
							{attributionLoading ? 'Loading…' : 'Load Attribution'}
						</Button>
						<span class="text-xs text-muted-foreground">
							Realized P&amp;L by symbol, strategy, plan and sector — plan vs ad-hoc split.
						</span>
					</div>

					{#if attributionError}
						<p
							class="mb-4 rounded-lg border border-destructive/30 bg-destructive/10 p-3 text-sm text-destructive"
						>
							{attributionError}
						</p>
					{/if}

					{#if attribution}
						{#if attribution.error}
							<p
								class="rounded-lg border border-destructive/30 bg-destructive/10 p-3 text-sm text-destructive"
							>
								{attribution.error}
							</p>
						{:else if attribution.totals?.n_trades}
							<div class="mb-4 grid gap-4 sm:grid-cols-2 lg:grid-cols-4">
								<StatCard
									label="Total P&L"
									value={fmtMoney(attribution.totals.total_pnl, 2)}
									tone={confTone(attribution.totals.total_pnl)}
									sub="{fmtNum(attribution.totals.n_trades, 0)} trades · {fmtNum(
										attribution.totals.period_days,
										0
									)}d"
								/>
								<StatCard
									label="Win rate"
									value={attribution.totals.win_rate != null
										? fmtPct(attribution.totals.win_rate)
										: '—'}
									sub="{fmtNum(attribution.totals.n_wins, 0)} wins"
								/>
								<StatCard
									label="From plans"
									value={fmtMoney(attribution.plan_vs_adhoc?.plan?.pnl ?? 0, 2)}
									tone={confTone(attribution.plan_vs_adhoc?.plan?.pnl)}
									sub="{fmtNum(attribution.plan_vs_adhoc?.plan?.n ?? 0, 0)} plan trades"
								/>
								<StatCard
									label="Ad-hoc"
									value={fmtMoney(attribution.plan_vs_adhoc?.adhoc?.pnl ?? 0, 2)}
									tone={confTone(attribution.plan_vs_adhoc?.adhoc?.pnl)}
									sub="{fmtNum(attribution.plan_vs_adhoc?.adhoc?.n ?? 0, 0)} trades"
								/>
							</div>

							{#if attribution.by_symbol?.length}
								<SectionCard title="By symbol" flush>
									<ScrollArea class="h-[320px]">
										<Table>
											<TableHeader>
												<TableRow>
													<TableHead>Symbol</TableHead>
													<TableHead class="text-right">Trades</TableHead>
													<TableHead class="text-right">Win rate</TableHead>
													<TableHead class="text-right">P&amp;L</TableHead>
												</TableRow>
											</TableHeader>
											<TableBody>
												{#each attribution.by_symbol as s (s.symbol)}
													<TableRow>
														<TableCell class="font-medium">{s.symbol}</TableCell>
														<TableCell class="tnum text-right">
															{fmtNum(s.n_trades, 0)}
														</TableCell>
														<TableCell class="tnum text-right">
															{s.win_rate != null ? fmtPct(s.win_rate) : '—'}
														</TableCell>
														<TableCell
															class="tnum text-right {confTone(s.pnl) === 'loss'
																? 'text-loss'
																: 'text-gain'}"
														>
															{fmtMoney(s.pnl, 2)}
														</TableCell>
													</TableRow>
												{/each}
											</TableBody>
										</Table>
									</ScrollArea>
								</SectionCard>
							{/if}

							<div class="mt-4 grid gap-4 lg:grid-cols-2">
								{#if attribution.by_strategy?.length}
									<SectionCard title="By strategy" flush>
										<ScrollArea class="h-[320px]">
											<Table>
												<TableHeader>
													<TableRow>
														<TableHead>Strategy</TableHead>
														<TableHead class="text-right">Trades</TableHead>
														<TableHead class="text-right">P&amp;L</TableHead>
													</TableRow>
												</TableHeader>
												<TableBody>
													{#each attribution.by_strategy as s (s.strategy)}
														<TableRow>
															<TableCell>{s.strategy}</TableCell>
															<TableCell class="tnum text-right">
																{fmtNum(s.n_trades, 0)}
															</TableCell>
															<TableCell
																class="tnum text-right {confTone(s.pnl) === 'loss'
																	? 'text-loss'
																	: 'text-gain'}"
															>
																{fmtMoney(s.pnl, 2)}
															</TableCell>
														</TableRow>
													{/each}
												</TableBody>
											</Table>
										</ScrollArea>
									</SectionCard>
								{/if}
								{#if attribution.by_sector?.length}
									<SectionCard title="By sector" flush>
										<ScrollArea class="h-[320px]">
											<Table>
												<TableHeader>
													<TableRow>
														<TableHead>Sector</TableHead>
														<TableHead class="text-right">Trades</TableHead>
														<TableHead class="text-right">P&amp;L</TableHead>
													</TableRow>
												</TableHeader>
												<TableBody>
													{#each attribution.by_sector as s (s.sector)}
														<TableRow>
															<TableCell>{s.sector}</TableCell>
															<TableCell class="tnum text-right">
																{fmtNum(s.n_trades, 0)}
															</TableCell>
															<TableCell
																class="tnum text-right {confTone(s.pnl) === 'loss'
																	? 'text-loss'
																	: 'text-gain'}"
															>
																{fmtMoney(s.pnl, 2)}
															</TableCell>
														</TableRow>
													{/each}
												</TableBody>
											</Table>
										</ScrollArea>
									</SectionCard>
								{/if}
							</div>

							{#if attribution.by_plan?.length}
								<SectionCard title="By plan" class="mt-4" flush>
									<ScrollArea class="h-[300px]">
										<Table>
											<TableHeader>
												<TableRow>
													<TableHead>Date</TableHead>
													<TableHead>Plan</TableHead>
													<TableHead>Kind</TableHead>
													<TableHead class="text-right">Trades</TableHead>
													<TableHead class="text-right">P&amp;L</TableHead>
												</TableRow>
											</TableHeader>
											<TableBody>
												{#each attribution.by_plan as p (p.plan_id)}
													<TableRow>
														<TableCell class="text-xs">{p.date ?? '—'}</TableCell>
														<TableCell class="max-w-[340px] truncate">
															{p.title ?? p.plan_id}
														</TableCell>
														<TableCell>{p.kind ?? '—'}</TableCell>
														<TableCell class="tnum text-right">
															{fmtNum(p.n_trades, 0)}
														</TableCell>
														<TableCell
															class="tnum text-right {confTone(p.pnl) === 'loss'
																? 'text-loss'
																: 'text-gain'}"
														>
															{fmtMoney(p.pnl, 2)}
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
								title="No journaled trades in this window"
								description="P&L attribution needs closed (journaled) trades with a realized pnl."
							/>
						{/if}
					{:else if !attributionError}
						<EmptyState
							title="No attribution loaded"
							description="Load attribution to see which symbols, strategies, plans and sectors drove realized P&L."
						/>
					{/if}
				</TabsContent>
			</Tabs>
		</div>
	</div>
</div>
