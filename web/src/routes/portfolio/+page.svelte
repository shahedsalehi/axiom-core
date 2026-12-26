<script>
	/**
	 * Portfolio â€” basket backtest, live position marking, Alpaca portfolios and
	 * paper tracking.
	 *
	 * Restructured onto the design system: the section switcher is now shadcn
	 * Tabs, every panel is a SectionCard, headline numbers are StatCards, tables
	 * are the shadcn Table and the equity curve reads its colours from
	 * chart-theme.js. Behaviour (saved snapshot, API payloads, buttons) is
	 * unchanged; the one ad-hoc `prompt()` for naming a saved strategy became a
	 * proper Dialog, because a native prompt cannot be styled or validated.
	 */
	import { onMount } from 'svelte';
	import { api } from '$lib/api';
	import Chart from '$lib/components/Chart.svelte';
	import AlpacaPortfolio from '$lib/components/AlpacaPortfolio.svelte';
	import PageHeader from '$lib/components/app/page-header.svelte';
	import SectionCard from '$lib/components/app/section-card.svelte';
	import StatCard from '$lib/components/app/stat-card.svelte';
	import EmptyState from '$lib/components/app/empty-state.svelte';
	import { Button } from '$lib/components/ui/button/index.js';
	import { Input } from '$lib/components/ui/input/index.js';
	import { Label } from '$lib/components/ui/label/index.js';
	import { Tabs, TabsContent, TabsList, TabsTrigger } from '$lib/components/ui/tabs/index.js';
	import {
		Dialog,
		DialogContent,
		DialogDescription,
		DialogFooter,
		DialogHeader,
		DialogTitle
	} from '$lib/components/ui/dialog/index.js';
	import { toast } from 'svelte-sonner';
	import {
		Table,
		TableBody,
		TableCell,
		TableHead,
		TableHeader,
		TableRow
	} from '$lib/components/ui/table/index.js';
	import { fmtMoney, fmtPct, fmtNum } from '$lib/format';
	import { baseOption, tooltipDefaults, chartTokens } from '$lib/chart-theme.js';
	import { cn } from '$lib/utils.js';

	let section = $state('backtest'); // backtest | live | paper | signals

	// Restore the snapshot BEFORE the runes that read it. `restoreHistory` is a
	// hoisted function declaration, so calling it here is fine — but `snap` itself
	// must be initialised before lines that read it, or they hit the temporal dead
	// zone and the whole page throws `Cannot access 'snap' before initialization`
	// (rendering a blank screen, with a perfectly healthy API log).
	const snap = (typeof localStorage !== 'undefined' ? restoreHistory() : null) || {};

	let strategies = $state(Array.isArray(snap.strategies) ? snap.strategies : []);
	let cached = $state(Array.isArray(snap.cached) ? snap.cached : []);
	let loadingMeta = $state(true);
	let running = $state(false);
	let error = $state('');
	let info = $state('');
	let result = $state(snap.result || null);
	let restoredAt = $state('');
	let refreshing = $state(false);

	const STORAGE_KEY = 'axiom-portfolio';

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
				cached,
				paper,
				result,
				symbols,
				strategyName,
				params,
				start,
				end,
				initialCapital,
				rebalance,
				commissionPct,
				slippageBps,
				updated_at: new Date().toISOString()
			};
			localStorage.setItem(STORAGE_KEY, JSON.stringify(payload));
		} catch {
			/* quota â€” ignore */
		}
	}

	function restoreHistory() {
		try {
			if (typeof localStorage === 'undefined') return null;
			const raw = localStorage.getItem(STORAGE_KEY);
			if (!raw) return null;
			const saved = JSON.parse(raw);
			if (!saved || typeof saved !== 'object') return null;
			if (!Array.isArray(saved.strategies) && !Array.isArray(saved.cached) && !Array.isArray(saved.paper) && !saved.result) return null;
			return saved;
		} catch {
			return null;
		}
	}

	let symbols = $state(Array.isArray(snap.symbols) && snap.symbols.length ? snap.symbols : ['SPY', 'QQQ', 'GLD', 'RY.TO']);
	let symbolInput = $state('');
	let strategyName = $state(snap.strategyName || 'sma_cross');
	let params = $state(snap.params && typeof snap.params === 'object' ? snap.params : {});
	let start = $state(snap.start || '2010-01-01');
	let end = $state(snap.end || '2026-12-31');
	let initialCapital = $state(snap.initialCapital != null ? snap.initialCapital : 100000);
	let rebalance = $state(snap.rebalance || 'monthly');
	let commissionPct = $state(snap.commissionPct != null ? snap.commissionPct : 0.001);
	let slippageBps = $state(snap.slippageBps != null ? snap.slippageBps : 1);

	// paper trading (#67)
	let paper = $state(Array.isArray(snap.paper) ? snap.paper : []);
	let paperSymbol = $state('SPY');
	let paperStrategy = $state('sma_cross');
	let paperCapital = $state(100000);
	let paperSyncing = $state(false);
	let paperTracking = $state(false);

	// The restored strategy's parameter schema, computed from the *snapshot* rather
	// than from the runes (which are still being initialised here) â€” reading a
	// `$state` at this point is what Svelte warns about.
	const snapHasData = !!(
		(Array.isArray(snap.strategies) && snap.strategies.length) ||
		(Array.isArray(snap.cached) && snap.cached.length) ||
		(Array.isArray(snap.paper) && snap.paper.length) ||
		snap.result
	);
	const snapStrategy =
		snapHasData && snap.strategyName
			? (Array.isArray(snap.strategies) ? snap.strategies : []).find((x) => x.name === snap.strategyName)
			: null;
	let schema = $state(snapStrategy?.params_schema || []);

	if (snapHasData) {
		loadingMeta = false;
		restoredAt = formatUpdated(snap.updated_at);
	}

	async function loadPaper() {
		try {
			const r = await api.paper.list();
			paper = r.entries || [];
			// keep snapshot fresh when paper list updates outside onMount
			try {
				if (typeof localStorage !== 'undefined' && (strategies.length || cached.length)) {
					persistHistory();
				}
			} catch {}
		} catch (e) {
			error = e.message;
		}
	}

	async function trackPaper() {
		error = '';
		paperTracking = true;
		try {
			await api.paper.track({
				symbol: paperSymbol.trim().toUpperCase(),
				strategy: paperStrategy,
				strategy_params: stratDefaults(paperStrategy),
				start: '2015-01-01',
				initial_capital: paperCapital
			});
			await loadPaper();
			toast.success(`Tracking ${paperSymbol.trim().toUpperCase()} · ${paperStrategy}`);
		} catch (e) {
			error = e.message;
		} finally {
			paperTracking = false;
		}
	}

	async function syncPaper() {
		error = '';
		paperSyncing = true;
		try {
			await api.paper.sync();
			await loadPaper();
			toast.success('Paper books synced');
		} catch (e) {
			error = e.message;
		} finally {
			paperSyncing = false;
		}
	}

	async function delPaper(id) {
		try {
			await api.paper.del(id);
			await loadPaper();
		} catch (e) {
			error = e.message;
		}
	}

	function stratDefaults(name) {
		const s = strategies.find((x) => x.name === name);
		const d = {};
		for (const p of s?.params_schema || []) d[p.key] = p.default;
		return d;
	}

	// The theme can change at runtime, so the equity chart must be rebuilt to
	// re-read its token colours rather than keep the ones it loaded with.
	let themeTick = $state(0);

	onMount(() => {
		const hasSnapshot = strategies.length > 0 || cached.length > 0 || paper.length > 0 || result;
		if (hasSnapshot) refreshing = true;
		else loadingMeta = true;
		error = '';
		(async () => {
			try {
				const [s, c] = await Promise.all([api.strategies(), api.symbols()]);
				strategies = s.strategies || [];
				cached = (c.symbols || []).map((x) => x.symbol);
				if (strategies.length) onStrategyChange();
				await loadPaper();
				restoredAt = new Date().toLocaleTimeString();
				persistHistory();
			} catch (e) {
				const msg = e.message || String(e);
				if (strategies.length > 0 || cached.length > 0 || paper.length > 0) {
					error = `Refresh failed â€” showing saved data from ${restoredAt || 'earlier'}`;
				} else {
					error = msg;
				}
			} finally {
				loadingMeta = false;
				refreshing = false;
			}
		})();
		const mo = new MutationObserver(() => (themeTick += 1));
		mo.observe(document.documentElement, {
			attributes: true,
			attributeFilter: ['data-theme', 'class', 'data-base']
		});
		return () => mo.disconnect();
	});

	function onStrategyChange() {
		const s = strategies.find((x) => x.name === strategyName);
		schema = s?.params_schema || [];
		const defaults = {};
		for (const p of schema) defaults[p.key] = p.default;
		params = defaults;
	}

	function addSymbol() {
		const sym = symbolInput.trim().toUpperCase();
		if (sym && !symbols.includes(sym)) symbols = [...symbols, sym];
		symbolInput = '';
	}

	function removeSymbol(sym) {
		symbols = symbols.filter((x) => x !== sym);
	}

	let suggesting = $state(false);
	let suggestN = $state(5);
	async function suggestBasket() {
		error = '';
		suggesting = true;
		try {
			const b = await api.diversify({ count: suggestN });
			if (b.symbols.length) {
				symbols = b.symbols;
				info = `Auto-built diversified basket (avg corr ${b.avg_corr}): ${b.symbols.join(', ')}`;
			}
		} catch (e) {
			error = e.message;
		} finally {
			suggesting = false;
		}
	}

	async function run() {
		error = '';
		running = true;
		result = null;
		try {
			result = await api.portfolio({
				symbols,
				strategy: strategyName,
				strategy_params: params,
				start,
				end,
				initial_capital: initialCapital,
				weights: {},
				rebalance,
				commission_pct: commissionPct,
				slippage_bps: slippageBps,
				sizing_mode: 'fixed_fraction',
				sizing_params: { fraction: 0.97 },
				risk_params: {}
			});
			restoredAt = new Date().toLocaleTimeString();
			persistHistory();
		} catch (e) {
			error = e.message;
		} finally {
			running = false;
		}
	}

	// Saving a strategy used to call the native `prompt()`, which cannot be
	// styled, validated or dismissed consistently. It is now a Dialog that asks
	// exactly the same question and sends exactly the same payload.
	let saveOpen = $state(false);
	let saveName = $state('');

	function openSaveDialog() {
		if (!result) return;
		saveName = `${symbols.join('+')} · ${strategyName}`;
		saveOpen = true;
	}

	async function saveStrategy() {
		const n = saveName.trim();
		if (!n || !result) return;
		error = '';
		info = '';
		saveOpen = false;
		running = true;
		try {
			const r = await api.library.create({
				name: n,
				kind: 'portfolio',
				symbols,
				strategy: strategyName,
				strategy_params: params,
				start,
				end,
				initial_capital: initialCapital,
				rebalance,
				commission_pct: commissionPct,
				slippage_bps: slippageBps,
				metrics: result.metrics,
				equity: result.equity_curve.map((p) => ({ date: p.date, equity: p.equity }))
			});
			info = `Strategy "${n}" saved (${r.id}). Track it under Strategies.`;
			toast.success(`Saved "${n}"`);
		} catch (e) {
			error = e.message;
			toast.error(e.message || 'Save failed');
		} finally {
			running = false;
		}
	}

	// live position mark (#27, #30)
	let book = $state([{ symbol: 'SPY', qty: 100, cost: 450 }, { symbol: 'RY.TO', qty: 200, cost: 95 }]);
	let mark = $state(null);
	let marking = $state(false);
	let baseCurrency = $state('USD');

	function addBookRow() {
		book = [...book, { symbol: '', qty: 0, cost: 0 }];
	}

	function removeBookRow(i) {
		book = book.filter((_, idx) => idx !== i);
		mark = null;
	}

	function updateBookRow(i, key, val) {
		const row = { ...book[i] };
		row[key] = key === 'symbol' ? String(val).toUpperCase() : parseFloat(val) || 0;
		book = book.map((r, idx) => (idx === i ? row : r));
		mark = null;
	}

	async function runMark() {
		error = '';
		marking = true;
		try {
			mark = await api.positionsMark({
				positions: book.filter((r) => r.symbol && r.qty > 0),
				base_currency: baseCurrency
			});
		} catch (e) {
			error = e.message;
		} finally {
			marking = false;
		}
	}

	const equityOption = $derived.by(() => {
		themeTick;
		if (!result?.equity_curve?.length) return {};
		const t = chartTokens();
		return {
			...baseOption(),
			tooltip: { trigger: 'axis', ...tooltipDefaults(t) },
			grid: { left: 64, right: 16, top: 16, bottom: 30, containLabel: true },
			xAxis: {
				type: 'category',
				data: result.equity_curve.map((p) => p.date),
				axisLine: { show: false },
				axisLabel: { color: t.axis, fontSize: 11 }
			},
			yAxis: {
				type: 'value',
				scale: true,
				splitLine: { lineStyle: { color: t.grid, type: 'dashed' } },
				axisLine: { show: false },
				axisLabel: { color: t.axis, fontSize: 11 }
			},
			series: [
				{
					name: 'Portfolio',
					type: 'line',
					data: result.equity_curve.map((p) => p.equity),
					showSymbol: false,
					lineStyle: { width: 1.8, color: t.series[0] },
					itemStyle: { color: t.series[0] },
					areaStyle: { color: t.series[0], opacity: 0.15 }
				}
			]
		};
	});

	const metrics = [
		{ key: 'final_equity', label: 'Final Equity', fmt: (v) => fmtMoney(v) },
		{ key: 'total_return', label: 'Total Return', fmt: (v) => fmtPct(v) },
		{ key: 'cagr', label: 'CAGR', fmt: (v) => fmtPct(v) },
		{ key: 'sharpe', label: 'Sharpe', fmt: (v) => fmtNum(v, 2) },
		{ key: 'sortino', label: 'Sortino', fmt: (v) => fmtNum(v, 2) },
		{ key: 'max_drawdown', label: 'Max Drawdown', fmt: (v) => fmtPct(v) },
		{ key: 'annual_vol', label: 'Ann. Vol', fmt: (v) => fmtPct(v) },
		{ key: 'var_95', label: '95% VaR', fmt: (v) => fmtPct(v) }
	];

	/** P&L / return â†’ StatCard tone. Green only when the number is actually up. */
	function toneFor(v) {
		if (v == null || Number.isNaN(v)) return 'neutral';
		return v >= 0 ? 'gain' : 'loss';
	}
</script>

<PageHeader
	title="Portfolio"
	description="Backtest a strategy across a basket, track real Alpaca positions (paper or live), or follow a strategy's signals."
>
	{#snippet actions()}
		{#if restoredAt}
			<span class="text-xs text-muted-foreground">
				showing saved data from {restoredAt}{#if refreshing} · refreshing…{/if}
			</span>
		{/if}
	{/snippet}
</PageHeader>

<div class="space-y-6">
	{#if error}
		<p class="rounded-lg border border-destructive/40 bg-destructive/10 px-3 py-2 text-xs text-destructive">
			{error}
		</p>
	{/if}
	{#if info}
		<p class="rounded-lg border border-gain/40 bg-gain/10 px-3 py-2 text-xs text-gain">{info}</p>
	{/if}

	<Tabs bind:value={section}>
		<TabsList>
			<TabsTrigger value="backtest">Backtest</TabsTrigger>
			<TabsTrigger value="live">Live Portfolio</TabsTrigger>
			<TabsTrigger value="paper">Paper Portfolio</TabsTrigger>
			<TabsTrigger value="signals">Signal Tracker</TabsTrigger>
		</TabsList>

		<TabsContent value="backtest">
			<div class="grid gap-4 lg:grid-cols-[340px_minmax(0,1fr)]">
				<SectionCard title="Basket">
					<div class="mb-2.5 flex flex-wrap gap-1.5">
						{#each symbols as sym (sym)}
							<Button
								variant="outline"
								size="sm"
								class="font-mono"
								onclick={() => removeSymbol(sym)}
								aria-label="Remove {sym} from basket"
								title="Remove {sym}"
							>
								{sym} âœ•
							</Button>
						{/each}
						{#if !symbols.length}
							<span class="text-xs text-muted-foreground">No symbols â€” add one below.</span>
						{/if}
					</div>
					<div class="flex gap-2">
						<Input
							bind:value={symbolInput}
							placeholder="Add symbol (any Yahoo)"
							aria-label="Add symbol to basket"
							onkeydown={(e) => e.key === 'Enter' && addSymbol()}
						/>
						<Button variant="secondary" size="sm" class="whitespace-nowrap" onclick={addSymbol}>Add</Button>
					</div>
					<div class="mt-2 flex items-center gap-2">
						<Input type="number" min="2" max="15" bind:value={suggestN} aria-label="Basket size" class="w-[70px]" />
						<Button variant="secondary" size="sm" class="flex-1 whitespace-nowrap" onclick={suggestBasket} disabled={suggesting}>
							{suggesting ? 'Computing...' : 'Suggest diversified basket'}
						</Button>
					</div>
					<p class="mt-2 text-xs text-muted-foreground">Any uncached symbol will be auto-downloaded at run time.</p>

					<h3 class="mt-4 mb-1 text-xs font-semibold uppercase tracking-wider text-muted-foreground">Strategy</h3>
					<select
						bind:value={strategyName}
						onchange={onStrategyChange}
						aria-label="Strategy"
						class="h-8 w-full rounded-lg border border-input bg-transparent px-2.5 text-sm"
					>
						{#each strategies as s (s.name)}
							<option value={s.name}>{s.label}</option>
						{/each}
					</select>

					{#if schema.length}
						<h3 class="mt-4 mb-1 text-xs font-semibold uppercase tracking-wider text-muted-foreground">
							Parameters
						</h3>
						{#each schema as p (p.key)}
							<div class="mb-2">
								<Label for="pf-param-{p.key}" class="mb-1">{p.label || p.key}</Label>
								{#if p.type === 'select'}
									<select
										id="pf-param-{p.key}"
										bind:value={params[p.key]}
										class="h-8 w-full rounded-lg border border-input bg-transparent px-2.5 text-sm"
									>
										{#each p.options as opt}<option value={opt}>{opt}</option>{/each}
									</select>
								{:else}
									<Input id="pf-param-{p.key}" type="number" step="any" bind:value={params[p.key]} />
								{/if}
							</div>
						{/each}
					{/if}

					<h3 class="mt-4 mb-1 text-xs font-semibold uppercase tracking-wider text-muted-foreground">Date Range</h3>
					<div class="grid grid-cols-2 gap-2.5">
						<div>
							<Label for="pf-start" class="mb-1">Start</Label>
							<Input id="pf-start" type="date" bind:value={start} />
						</div>
						<div>
							<Label for="pf-end" class="mb-1">End</Label>
							<Input id="pf-end" type="date" bind:value={end} />
						</div>
					</div>

					<div class="mt-2.5 grid grid-cols-2 gap-2.5">
						<div>
							<Label for="pf-capital" class="mb-1">Capital</Label>
							<Input id="pf-capital" type="number" bind:value={initialCapital} />
						</div>
						<div>
							<Label for="pf-rebalance" class="mb-1">Rebalance</Label>
							<select
								id="pf-rebalance"
								bind:value={rebalance}
								class="h-8 w-full rounded-lg border border-input bg-transparent px-2.5 text-sm"
							>
								<option value="none">None</option>
								<option value="monthly">Monthly</option>
								<option value="quarterly">Quarterly</option>
								<option value="yearly">Yearly</option>
							</select>
						</div>
					</div>

					<div class="mt-2.5 grid grid-cols-2 gap-2.5">
						<div>
							<Label for="pf-commission" class="mb-1">Commission %</Label>
							<Input id="pf-commission" type="number" step="0.0001" bind:value={commissionPct} />
						</div>
						<div>
							<Label for="pf-slippage" class="mb-1">Slippage bps</Label>
							<Input id="pf-slippage" type="number" bind:value={slippageBps} />
						</div>
					</div>

					<Button
						class="mt-4 w-full"
						onclick={run}
						disabled={running || loadingMeta || symbols.length === 0}
					>
						{running ? 'Simulating portfolio...' : 'Run Portfolio Backtest'}
					</Button>
				</SectionCard>

				<div class="space-y-4">
					{#if result}
						<div class="flex flex-wrap items-center justify-end gap-3">
							<Button variant="secondary" size="sm" onclick={openSaveDialog} disabled={running}>
								Save as strategy
							</Button>
						</div>

						<div class="grid gap-4 sm:grid-cols-2 xl:grid-cols-4">
							{#each metrics as m (m.key)}
								<StatCard label={m.label} value={m.fmt(result.metrics[m.key])} />
							{/each}
						</div>

						<SectionCard title="Risk summary">
							<div class="grid gap-4 sm:grid-cols-2 xl:grid-cols-3">
								<StatCard
									label="Max Drawdown"
									value={fmtPct(result.metrics.max_drawdown)}
									tone="loss"
									sub="worst {result.metrics.max_drawdown_days ?? 'â€”'} trading days"
								/>
								<StatCard label="95% VaR (daily)" value={fmtPct(result.metrics.var_95)} tone="warn" sub="worst 1-in-20 day" />
								<StatCard label="95% CVaR / ES (daily)" value={fmtPct(result.metrics.cvar_95)} tone="loss" sub="avg loss past VaR" />
								<StatCard label="Ulcer Index" value={fmtNum(result.metrics.ulcer_index, 2)} sub="depth Ã— duration of drawdowns" />
								<StatCard label="RoMaD (CAGR / MaxDD)" value={fmtNum(result.metrics.romad, 2)} sub="return per unit of drawdown" />
								<StatCard label="Calmar" value={fmtNum(result.metrics.calmar, 2)} sub="annualized return / max DD" />
							</div>
						</SectionCard>

						<SectionCard title="Portfolio equity curve">
							<Chart option={equityOption} height="360px" />
						</SectionCard>

						{#if result.per_symbol_metrics}
							<SectionCard title="Per-symbol contribution" flush>
								<Table>
									<TableHeader>
										<TableRow>
											<TableHead>Symbol</TableHead>
											<TableHead class="text-right">Weight</TableHead>
											<TableHead class="text-right">Return</TableHead>
											<TableHead class="text-right">CAGR</TableHead>
											<TableHead class="text-right">Sharpe</TableHead>
											<TableHead class="text-right">Max DD</TableHead>
										</TableRow>
									</TableHeader>
									<TableBody>
										{#each result.symbols as sym (sym)}
											{@const c = result.per_symbol_metrics[sym] || {}}
											<TableRow>
												<TableCell class="font-mono font-semibold">{sym}</TableCell>
												<TableCell class="tnum text-right">{fmtNum(result.weights[sym], 3)}</TableCell>
												<TableCell class={cn('tnum text-right', toneFor(c.total_return) === 'gain' ? 'text-gain' : 'text-loss')}>
													{fmtPct(c.total_return)}
												</TableCell>
												<TableCell class={cn('tnum text-right', toneFor(c.cagr) === 'gain' ? 'text-gain' : 'text-loss')}>
													{fmtPct(c.cagr)}
												</TableCell>
												<TableCell class="tnum text-right">{fmtNum(c.sharpe, 2)}</TableCell>
												<TableCell class="tnum text-right text-loss">{fmtPct(c.max_drawdown)}</TableCell>
											</TableRow>
										{/each}
									</TableBody>
								</Table>
							</SectionCard>
						{/if}
					{:else}
						<SectionCard>
							<EmptyState
								title={running ? 'Simulatingâ€¦' : 'No backtest yet'}
								description={running
									? `Simulating a ${symbols.length}-symbol book rebalanced ${rebalance}...`
									: 'Add symbols, pick a strategy, and press Run Portfolio Backtest.'}
							/>
						</SectionCard>
					{/if}
				</div>
			</div>

			<div class="mt-4">
				<SectionCard
					title="Paper trading (#67)"
					description="Track what a strategy would do in real time: fills every signal change at the last close, marks the book against live quotes, and compares paper P&L with the strategy's own backtest. Hit Sync after the close to step it forward."
				>
					<div class="flex flex-wrap items-end gap-2">
						<div class="w-[100px]">
							<Label for="pf-paper-symbol" class="mb-1">Symbol</Label>
							<Input id="pf-paper-symbol" bind:value={paperSymbol} />
						</div>
						<div class="w-[150px]">
							<Label for="pf-paper-strategy" class="mb-1">Strategy</Label>
							<select
								id="pf-paper-strategy"
								bind:value={paperStrategy}
								class="h-8 w-full rounded-lg border border-input bg-transparent px-2.5 text-sm"
							>
								{#each strategies as s (s.name)}
									<option value={s.name}>{s.label}</option>
								{/each}
							</select>
						</div>
						<div class="w-[130px]">
							<Label for="pf-paper-capital" class="mb-1">Start capital</Label>
							<Input id="pf-paper-capital" type="number" bind:value={paperCapital} />
						</div>
						<Button onclick={trackPaper} disabled={paperTracking || loadingMeta}>
							{paperTracking ? 'Trackingâ€¦' : 'Track strategy'}
						</Button>
						<Button variant="secondary" onclick={syncPaper} disabled={paperSyncing}>
							{paperSyncing ? 'Syncingâ€¦' : 'Sync all'}
						</Button>
					</div>

					{#if paper.length}
						<div class="mt-4">
							<Table>
								<TableHeader>
									<TableRow>
										<TableHead>Strategy</TableHead>
										<TableHead>Symbol</TableHead>
										<TableHead class="text-right">Qty</TableHead>
										<TableHead class="text-right">Last close</TableHead>
										<TableHead class="text-right">Live</TableHead>
										<TableHead class="text-right">Paper equity</TableHead>
										<TableHead class="text-right">Paper ret</TableHead>
										<TableHead class="text-right">Backtest ret</TableHead>
										<TableHead class="text-right">Drift</TableHead>
										<TableHead class="w-10"></TableHead>
									</TableRow>
								</TableHeader>
								<TableBody>
									{#each paper as e (e.id)}
										<TableRow>
											<TableCell>{e.strategy}</TableCell>
											<TableCell class="font-mono font-semibold">{e.symbol}</TableCell>
											<TableCell class="tnum text-right">{fmtNum(e.qty, 1)}</TableCell>
											<TableCell class="tnum text-right">{e.last_close == null ? 'â€”' : fmtNum(e.last_close, 2)}</TableCell>
											<TableCell class="tnum text-right">{e.live_price == null ? 'â€”' : fmtNum(e.live_price, 2)}</TableCell>
											<TableCell class="tnum text-right">{e.paper_equity == null ? 'â€”' : fmtMoney(e.paper_equity)}</TableCell>
											<TableCell class={cn('tnum text-right', (e.paper_return_pct ?? 0) >= 0 ? 'text-gain' : 'text-loss')}>
												{e.paper_return_pct == null ? 'â€”' : fmtPct(e.paper_return_pct)}
											</TableCell>
											<TableCell class={cn('tnum text-right', (e.backtest_return_pct ?? 0) >= 0 ? 'text-gain' : 'text-loss')}>
												{e.backtest_return_pct == null ? 'â€”' : fmtPct(e.backtest_return_pct)}
											</TableCell>
											<TableCell class={cn('tnum text-right', (e.drift_vs_backtest ?? 0) >= 0 ? 'text-gain' : 'text-loss')}>
												{e.drift_vs_backtest == null ? 'â€”' : fmtMoney(e.drift_vs_backtest)}
											</TableCell>
											<TableCell class="text-right">
												<Button
													variant="ghost"
													size="icon-xs"
													onclick={() => delPaper(e.id)}
													aria-label="Stop tracking {e.symbol} {e.strategy}"
													title="Stop tracking"
												>
													âœ•
												</Button>
											</TableCell>
										</TableRow>
									{/each}
								</TableBody>
							</Table>
							<p class="mt-2 text-[11px] text-muted-foreground">
								Drift = paper equity âˆ’ backtest final equity (the live-mark gap between reality and the theoretical
								curve).
							</p>
						</div>
					{:else}
						<p class="mt-3 text-xs text-muted-foreground">
							No paper-traded strategies yet â€” track one to start the live vs backtest comparison.
						</p>
					{/if}
				</SectionCard>
			</div>
		</TabsContent>

		<TabsContent value="live">
			<div class="space-y-4">
				<SectionCard
					title="Live position P/L"
					description="Mark your book against live quotes â€” #27, multi-currency #30"
				>
					{#snippet actions()}
						<div class="flex items-center gap-2">
							<Label for="pf-base-ccy" class="text-xs text-muted-foreground">Base currency</Label>
							<select
								id="pf-base-ccy"
								bind:value={baseCurrency}
								class="h-7 w-[90px] rounded-lg border border-input bg-transparent px-2 text-xs"
							>
								<option value="USD">USD</option>
								<option value="CAD">CAD</option>
								<option value="EUR">EUR</option>
								<option value="GBP">GBP</option>
							</select>
							<Button
								size="sm"
								onclick={runMark}
								disabled={marking || !book.some((r) => r.symbol && r.qty > 0)}
							>
								{marking ? 'Markingâ€¦' : 'Mark to market'}
							</Button>
						</div>
					{/snippet}

					<Table>
						<TableHeader>
							<TableRow>
								<TableHead>Symbol</TableHead>
								<TableHead class="text-right">Qty</TableHead>
								<TableHead class="text-right">Avg cost</TableHead>
								<TableHead class="w-10"></TableHead>
							</TableRow>
						</TableHeader>
						<TableBody>
							{#each book as r, i (i)}
								<TableRow>
									<TableCell>
										<Input
											class="w-[90px] font-mono"
											value={r.symbol}
											aria-label="Position {i + 1} symbol"
											oninput={(e) => updateBookRow(i, 'symbol', e.currentTarget.value)}
										/>
									</TableCell>
									<TableCell class="text-right">
										<Input
											type="number"
											class="w-[90px] text-right"
											value={r.qty}
											aria-label="Position {i + 1} quantity"
											oninput={(e) => updateBookRow(i, 'qty', e.currentTarget.value)}
										/>
									</TableCell>
									<TableCell class="text-right">
										<Input
											type="number"
											step="any"
											class="w-[100px] text-right"
											value={r.cost}
											aria-label="Position {i + 1} average cost"
											oninput={(e) => updateBookRow(i, 'cost', e.currentTarget.value)}
										/>
									</TableCell>
									<TableCell class="text-right">
										<Button
											variant="ghost"
											size="icon-xs"
											onclick={() => removeBookRow(i)}
											aria-label="Remove position {i + 1}"
											title="Remove position"
										>
											âœ•
										</Button>
									</TableCell>
								</TableRow>
							{/each}
						</TableBody>
					</Table>
					<Button variant="secondary" size="sm" class="mt-2" onclick={addBookRow}>+ Add position</Button>

					{#if mark}
						<div class="mt-4 grid gap-4 sm:grid-cols-2 xl:grid-cols-4">
							<StatCard
								label="Market value"
								value={fmtMoney(mark.totals.market_value)}
								sub="cost basis {fmtMoney(mark.totals.cost_basis)}"
							/>
							<StatCard
								label="Unrealized P/L"
								value={fmtMoney(mark.totals.unrealized_pl)}
								tone={toneFor(mark.totals.unrealized_pl)}
								sub={fmtPct(mark.totals.unrealized_pct / 100)}
							/>
							<StatCard
								label="Today's P/L"
								value={fmtMoney(mark.totals.day_pl)}
								tone={toneFor(mark.totals.day_pl)}
								sub="live day change"
							/>
							<StatCard
								label="Quoted"
								value={mark.totals.quoted_at}
								sub="{fmtNum(mark.totals.n_positions, 0)} positions"
							/>
						</div>

						<div class="mt-4">
							<Table>
								<TableHeader>
									<TableRow>
										<TableHead>Symbol</TableHead>
										<TableHead class="text-right">Price</TableHead>
										<TableHead class="text-right">Day %</TableHead>
										<TableHead class="text-right">FX</TableHead>
										<TableHead class="text-right">Value ({mark?.base_currency || baseCurrency})</TableHead>
										<TableHead class="text-right">Unrealized</TableHead>
										<TableHead class="text-right">Unrealized %</TableHead>
										<TableHead class="text-right">Day P/L</TableHead>
										<TableHead class="text-right">Weight</TableHead>
										<TableHead class="text-right">Attribution</TableHead>
									</TableRow>
								</TableHeader>
								<TableBody>
									{#each mark.rows as r (r.symbol)}
										<TableRow>
											<TableCell class="font-mono font-semibold">
												{r.symbol}
												{#if r.currency && r.currency !== (mark?.base_currency || baseCurrency)}
													<span class="ml-1 text-[10px] text-muted-foreground">{r.currency}</span>
												{/if}
											</TableCell>
											<TableCell class="tnum text-right">{r.error ? 'â€”' : fmtNum(r.price, 2)}</TableCell>
											<TableCell class={cn('tnum text-right', (r.change_pct ?? 0) >= 0 ? 'text-gain' : 'text-loss')}>
												{r.change_pct == null ? 'â€”' : fmtPct(r.change_pct)}
											</TableCell>
											<TableCell class="tnum text-right">{r.error || !r.fx ? 'â€”' : fmtNum(r.fx, 4)}</TableCell>
											<TableCell class="tnum text-right">{r.error ? 'â€”' : fmtMoney(r.market_value)}</TableCell>
											<TableCell class={cn('tnum text-right', (r.unrealized_pl ?? 0) >= 0 ? 'text-gain' : 'text-loss')}>
												{r.error ? 'â€”' : fmtMoney(r.unrealized_pl)}
											</TableCell>
											<TableCell class="tnum text-right">{r.unrealized_pct == null ? 'â€”' : fmtPct(r.unrealized_pct / 100)}</TableCell>
											<TableCell class={cn('tnum text-right', (r.day_pl ?? 0) >= 0 ? 'text-gain' : 'text-loss')}>
												{r.day_pl == null ? 'â€”' : fmtMoney(r.day_pl)}
											</TableCell>
											<TableCell class="tnum text-right">{r.weight == null ? 'â€”' : fmtPct(r.weight / 100)}</TableCell>
											<TableCell class="tnum text-right">{r.attribution == null ? 'â€”' : fmtPct(r.attribution / 100)}</TableCell>
										</TableRow>
									{/each}
								</TableBody>
							</Table>
						</div>
					{/if}
				</SectionCard>
				<AlpacaPortfolio paper={false} title="Live Portfolio" />
			</div>
		</TabsContent>

		<TabsContent value="paper">
			<AlpacaPortfolio paper={true} title="Paper Portfolio" />
		</TabsContent>

		<TabsContent value="signals">
			<SectionCard title="Signal Tracker">
				<EmptyState
					title="No signal tracker wired to this page yet"
					description="Follow a strategy's live signals from Research â†’ Ideas, or track a paper book on the Paper Portfolio tab."
				/>
			</SectionCard>
		</TabsContent>
	</Tabs>
</div>

<Dialog bind:open={saveOpen}>
	<DialogContent>
		<DialogHeader>
			<DialogTitle>Save portfolio strategy</DialogTitle>
			<DialogDescription>
				Stores the basket, parameters and equity curve in the strategy library.
			</DialogDescription>
		</DialogHeader>
		<div>
			<Label for="pf-save-name" class="mb-1">Name</Label>
			<Input id="pf-save-name" bind:value={saveName} placeholder="My portfolio strategy" />
		</div>
		<DialogFooter>
			<Button variant="secondary" onclick={() => (saveOpen = false)}>Cancel</Button>
			<Button onclick={saveStrategy} disabled={!saveName.trim()}>Save</Button>
		</DialogFooter>
	</DialogContent>
</Dialog>

