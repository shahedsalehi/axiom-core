<script module>
	// One counter per instance: the paper and live portfolios can be on the page
	// at the same time, and element ids / label `for` targets must stay unique.
	let portfolioUid = 0;
</script>

<script>
	/**
	 * AlpacaPortfolio — one Alpaca account (paper or live): the account summary,
	 * an order ticket, positions, orders (with in-place editing), drawdown/risk
	 * metrics and transaction-cost analysis.
	 *
	 * Restructured onto the design system: every panel is a `SectionCard`,
	 * headline numbers are `StatCard`s, tables are the shadcn `Table` (scrolled
	 * inside a `ScrollArea` — the viewport is `size-full`, so the max-height goes
	 * on the viewport too, otherwise a tall table would clip instead of scroll),
	 * state chips are `StatusBadge`, controls are
	 * Input/Select/Switch/Button, the two `confirm()`/message flows use
	 * `AlertDialog` and `toast`, and the charts read their colours from
	 * `chart-theme.js`. No hex value is left in this file.
	 *
	 * Behaviour is unchanged: the same `api.alpaca.*` calls, the same props
	 * (`paper`, `title`), the same fields, the same actions and the same error
	 * handling. The only new thing is the AlertDialog that replaces the native
	 * `confirm()` for "close all positions".
	 */
	import { onMount } from 'svelte';
	import { api } from '$lib/api';
	import Chart from '$lib/components/Chart.svelte';
	import SectionCard from '$lib/components/app/section-card.svelte';
	import StatCard from '$lib/components/app/stat-card.svelte';
	import StatusBadge from '$lib/components/app/status-badge.svelte';
	import AsyncState from '$lib/components/app/async-state.svelte';
	import EmptyState from '$lib/components/app/empty-state.svelte';
	import { Button } from '$lib/components/ui/button/index.js';
	import { Input } from '$lib/components/ui/input/index.js';
	import { Label } from '$lib/components/ui/label/index.js';
	import { Switch } from '$lib/components/ui/switch/index.js';
	import { Skeleton } from '$lib/components/ui/skeleton/index.js';
	import { ScrollArea } from '$lib/components/ui/scroll-area/index.js';
	import {
		Select,
		SelectContent,
		SelectItem,
		SelectTrigger,
		SelectValue
	} from '$lib/components/ui/select/index.js';
	import {
		Table,
		TableBody,
		TableCell,
		TableHead,
		TableHeader,
		TableRow
	} from '$lib/components/ui/table/index.js';
	import {
		AlertDialog,
		AlertDialogAction,
		AlertDialogCancel,
		AlertDialogContent,
		AlertDialogDescription,
		AlertDialogFooter,
		AlertDialogHeader,
		AlertDialogTitle
	} from '$lib/components/ui/alert-dialog/index.js';
	import { toast } from 'svelte-sonner';
	import { chartTokens, tooltipDefaults, axisDefaults } from '$lib/chart-theme.js';
	import { cn } from '$lib/utils.js';
	import { fmtMoney, fmtPct, fmtNum } from '$lib/format';
	import LoaderCircleIcon from '@lucide/svelte/icons/loader-circle';
	import RefreshCwIcon from '@lucide/svelte/icons/refresh-cw';
	import XIcon from '@lucide/svelte/icons/x';

	const uid = `alpaca-${portfolioUid++}`;

	let { paper = true, title = 'Paper Portfolio' } = $props();

	let account = $state(null);
	let positions = $state([]);
	let orders = $state([]);
	let clock = $state(null);
	let history = $state(null);
	let loading = $state(true);
	let error = $state('');
	let info = $state('');

	// TCA (#19)
	let tca = $state(null);
	let tcaError = $state('');
	let tcaLoading = $state(false);

	// config state
	let cfg = $state(null);
	let cfgKey = $state('');
	let cfgSecret = $state('');
	let cfgPaper = $state(true);
	let cfgAuto = $state(false);
	let savingCfg = $state(false);

	// order form
	let oSymbol = $state('');
	let oSide = $state('buy');
	let oQty = $state('');
	let oType = $state('market');
	let oLimit = $state('');
	let oStopLoss = $state('');
	let oTakeProfit = $state('');
	let placing = $state(false);

	// brief preview / order editing
	let briefPreview = $state(null);
	let briefBusy = $state(false);

	let editing = $state(null);
	let editLimit = $state('');
	let editQty = $state('');
	let editQuote = $state(null);
	let editBusy = $state(false);
	let editMsg = $state('');

	// close-all confirmation (replaces the native confirm())
	let confirmingCloseAll = $state(false);

	// Drawdown & Risk (Feature #8)
	let dd = $state(null);
	let ddError = $state('');
	let ddLoading = $state(false);
	let ddDays = $state(90);

	const metrics = $derived(dd?.metrics ?? null);

	async function load() {
		error = '';
		loading = true;
		try {
			cfg = await api.alpaca.config();
			if (!cfg.api_key_set || !cfg.secret_key_set) {
				account = null;
				positions = [];
				orders = [];
				history = null;
				clock = null;
				return;
			}
			const [acct, pos, ord, clk] = await Promise.all([
				api.alpaca.account(paper),
				api.alpaca.positions(paper),
				api.alpaca.orders(paper),
				api.alpaca.clock(paper)
			]);
			account = acct;
			positions = pos.positions || [];
			orders = ord.orders || [];
			clock = clk;
			try {
				history = await api.alpaca.portfolioHistory(paper, '3M', '1D');
			} catch {
				history = null;
			}
			loadTca();
		} catch (e) {
			error = e.message;
		} finally {
			loading = false;
		}
	}

	function posTotal(field) {
		return positions.reduce((s, p) => s + (p[field] || 0), 0);
	}

	function refresh() {
		load();
	}

	async function loadTca() {
		tcaLoading = true;
		tcaError = '';
		try {
			const res = await fetch(`/api/tca/overview?days=30&paper=${paper ? 'true' : 'false'}`);
			if (!res.ok) {
				let detail = `HTTP ${res.status}`;
				try {
					const b = await res.json();
					if (b?.detail) detail = typeof b.detail === 'string' ? b.detail : JSON.stringify(b.detail);
				} catch { /* ignore */ }
				throw new Error(detail);
			}
			tca = await res.json();
		} catch (e) {
			tcaError = e.message;
			tca = null;
		} finally {
			tcaLoading = false;
		}
	}

	function bpsFmt(v) {
		return v == null ? '—' : `${v > 0 ? '+' : ''}${fmtNum(v, 2)} bps`;
	}

	/** Order status → semantic tone. Same text, meaning instead of a bare chip. */
	function orderTone(status) {
		const s = String(status || '').toLowerCase();
		if (s === 'filled') return 'gain';
		if (['canceled', 'cancelled', 'expired', 'rejected', 'stopped'].includes(s)) return 'loss';
		if (['partially_filled', 'pending_cancel', 'pending_replace'].includes(s)) return 'warn';
		return 'info';
	}

	async function saveConfig() {
		savingCfg = true;
		error = '';
		try {
			// Paper and live issue different keys (plan P4-1), so send the pair for the mode
			// this form is editing — never one shared pair.
			const keys = cfgPaper
				? { paper_api_key: cfgKey, paper_secret_key: cfgSecret }
				: { live_api_key: cfgKey, live_secret_key: cfgSecret };
			await api.alpaca.saveConfig({ ...keys, paper: cfgPaper, auto_execute: cfgAuto });
			info = 'Alpaca credentials saved (secret is stored locally, never committed).';
			toast.success('Alpaca credentials saved');
			cfgKey = '';
			cfgSecret = '';
			await load();
		} catch (e) {
			error = e.message;
			toast.error(e.message || 'Could not save the credentials');
		} finally {
			savingCfg = false;
		}
	}

	async function placeOrder() {
		error = '';
		if (!oSymbol.trim()) return;
		placing = true;
		try {
			const r = await api.alpaca.placeOrder({
				symbol: oSymbol.trim().toUpperCase(),
				side: 'buy',
				order_type: oType,
				limit_price: oLimit ? parseFloat(oLimit) : null,
				stop_loss: oStopLoss ? parseFloat(oStopLoss) : null,
				take_profit: oTakeProfit ? parseFloat(oTakeProfit) : null
			}, paper);
			info = `Order ${r.side} ${r.qty} ${r.symbol} (${r.type}) → ${r.status}${r.id ? ' id ' + r.id.slice(0, 10) : ''}`;
			toast.success(`Order ${r.side} ${r.qty} ${r.symbol} → ${r.status}`);
			oSymbol = ''; oQty = ''; oLimit = ''; oStopLoss = ''; oTakeProfit = '';
			await load();
		} catch (e) {
			error = e.message;
			toast.error(e.message || 'Order failed');
		} finally {
			placing = false;
		}
	}

	async function cancelOrder(id) {
		try {
			await api.alpaca.cancelOrder(id, paper);
			toast.success('Order cancelled');
			await load();
		} catch (e) {
			error = e.message;
			toast.error(e.message || 'Could not cancel the order');
		}
	}

	async function closePosition(symbol) {
		try {
			await api.alpaca.closePosition(symbol, paper);
			info = `Closed ${symbol}.`;
			toast.success(`Closed ${symbol}`);
			await load();
		} catch (e) {
			error = e.message;
			toast.error(e.message || `Could not close ${symbol}`);
		}
	}

	/** Opens the AlertDialog; the request itself runs in confirmCloseAll(). */
	function closeAll() {
		confirmingCloseAll = true;
	}

	async function confirmCloseAll() {
		try {
			await api.alpaca.closeAll(paper);
			info = 'All positions closed.';
			toast.success('All positions closed');
			await load();
		} catch (e) {
			error = e.message;
			toast.error(e.message || 'Could not close the positions');
		}
	}

	async function openEdit(o) {
		error = '';
		editMsg = '';
		editing = o;
		editLimit = o.limit_price != null ? String(o.limit_price) : '';
		editQty = o.qty != null ? String(o.qty) : '';
		editQuote = null;
		await refreshQuote();
	}

	async function refreshQuote() {
		if (!editing) return;
		try {
			editQuote = await api.alpaca.quote(editing.symbol, paper);
		} catch (e) {
			editQuote = null;
		}
	}

	async function saveEdit() {
		error = '';
		editMsg = '';
		if (!editing) return;
		editBusy = true;
		try {
			const payload = {};
			if (editLimit !== '') payload.limit_price = parseFloat(editLimit);
			if (editQty !== '') payload.qty = parseFloat(editQty);
			const r = await api.alpaca.replaceOrder(editing.id, payload, paper);
			editMsg = `Order ${r.symbol} updated → limit ${r.limit_price}, status ${r.status}.`;
			toast.success(`Order ${r.symbol} updated`);
			editing = null;
			editLimit = ''; editQty = ''; editQuote = null;
			await load();
		} catch (e) {
			error = e.message;
			toast.error(e.message || 'Could not update the order');
		} finally {
			editBusy = false;
		}
	}

	async function buyBrief(confirm = false) {
		error = '';
		info = '';
		briefBusy = true;
		try {
			if (!confirm) {
				briefPreview = await api.alpaca.buyMorningBrief({ dry_run: true, skip_existing: true });
				info = briefPreview.orders?.some((o) => o.placed)
					? 'Preview ready — nothing sent yet. Confirm below to place on paper.'
					: 'Nothing to buy (no morning brief ideas, or all already held).';
			} else {
				const r = await api.alpaca.buyMorningBrief({ dry_run: false, skip_existing: true });
				const placed = (r.orders || []).filter((o) => o.placed);
				const skipped = (r.orders || []).filter((o) => o.action === 'skip' || o.error);
				info = `Placed ${placed.length}/${r.summary?.total}${placed.length ? ` — ${placed.map((o) => `${(o.side || o.action || '').toUpperCase()} ${o.qty} ${o.symbol}`).join(', ')}` : ''}` +
					(skipped.length ? ` | Skipped: ${skipped.map((o) => `${o.symbol} — ${o.error || o.reason}`).join('; ')}` : '');
				toast.success(`Placed ${placed.length}/${r.summary?.total} from the morning brief`);
				briefPreview = null;
				await load();
			}
		} catch (e) {
			error = e.message;
			toast.error(e.message || 'Could not buy the morning brief');
		} finally {
			briefBusy = false;
		}
	}

	async function loadDrawdown() {
		ddLoading = true;
		ddError = '';
		try {
			const res = await fetch(`/api/drawdown?days=${ddDays}&paper=${paper ? 'true' : 'false'}`);
			if (!res.ok) {
				let detail = `HTTP ${res.status}`;
				try {
					const b = await res.json();
					if (b?.detail) detail = typeof b.detail === 'string' ? b.detail : JSON.stringify(b.detail);
				} catch { /* ignore */ }
				throw new Error(detail);
			}
			dd = await res.json();
		} catch (e) {
			ddError = e.message;
			dd = null;
		} finally {
			ddLoading = false;
		}
	}

	// Chart options are built when the option is read, never at module load, so
	// they pick up the current theme's tokens (see chart-theme.js).
	const histOption = $derived.by(() => {
		if (!history?.points?.length) return {};
		const t = chartTokens();
		return {
			...baseChart(),
			xAxis: {
				type: 'category',
				data: history.points.map((p) => new Date(p.t * 1000).toISOString().slice(0, 10)),
				...axisDefaults(t),
				axisLabel: { color: t.axis, fontSize: 10 }
			},
			yAxis: { type: 'value', scale: true, ...axisDefaults(t) },
			series: [
				{
					name: 'Equity',
					type: 'line',
					data: history.points.map((p) => p.equity),
					showSymbol: false,
					lineStyle: { color: paper ? t.gain : t.primary, width: 2 }
				}
			]
		};
	});

	const ddChart = $derived.by(() => {
		if (!dd?.curve?.length) return {};
		const t = chartTokens();
		return {
			...baseChart(),
			legend: { data: ['Equity', 'Peak', 'Drawdown'], textStyle: { color: t.axis }, top: 0 },
			grid: { left: 8, right: 12, top: 32, bottom: 8, containLabel: true },
			xAxis: {
				type: 'category',
				data: dd.curve.map((p) => new Date(p.timestamp * 1000).toISOString().slice(0, 10)),
				...axisDefaults(t),
				axisLabel: { color: t.axis, fontSize: 10 }
			},
			yAxis: [
				{ type: 'value', scale: true, ...axisDefaults(t) },
				{
					type: 'value',
					scale: true,
					axisLine: { show: false },
					axisTick: { show: false },
					splitLine: { show: false },
					axisLabel: { color: t.axis, formatter: (v) => `${v * 100}%` }
				}
			],
			series: [
				{
					name: 'Equity',
					type: 'line',
					data: dd.curve.map((p) => p.equity),
					showSymbol: false,
					lineStyle: { color: paper ? t.gain : t.primary, width: 2 },
					areaStyle: { color: t.primary, opacity: 0.08 }
				},
				{
					name: 'Peak',
					type: 'line',
					data: dd.curve.map((p) => p.peak),
					showSymbol: false,
					lineStyle: { color: t.axis, width: 1.4, type: 'dashed' }
				},
				{
					name: 'Drawdown',
					type: 'line',
					data: dd.curve.map((p) => p.drawdown_pct ?? 0),
					showSymbol: false,
					yAxisIndex: 1,
					lineStyle: { color: 'transparent' },
					areaStyle: { color: t.loss, opacity: 0.25 },
					tooltip: { valueFormatter: (v) => `${(v * 100).toFixed(2)}%` }
				}
			]
		};
	});

	/** Shared chrome for both charts: transparent surface, themed axes/tooltip. */
	function baseChart() {
		const t = chartTokens();
		return {
			backgroundColor: 'transparent',
			textStyle: { fontFamily: t.font },
			grid: { left: 8, right: 12, top: 16, bottom: 8, containLabel: true },
			tooltip: { trigger: 'axis', ...tooltipDefaults(t) }
		};
	}

	onMount(() => {
		load();
		loadDrawdown();
	});
</script>

<div class="space-y-4">
	<div class="flex flex-wrap items-center justify-between gap-3">
		<h2 class="flex min-w-0 flex-wrap items-center gap-2 text-base font-semibold tracking-tight">
			{title}
			<StatusBadge tone={paper ? 'gain' : 'warn'}>{paper ? 'Paper' : 'Live'}</StatusBadge>
			{#if clock}
				<StatusBadge tone={clock.is_open ? 'gain' : 'muted'}>
					{clock.is_open ? 'Market open' : 'Market closed'}{clock.next_close
						? ` · close ${String(clock.next_close).slice(11, 16)}`
						: ''}
				</StatusBadge>
			{/if}
		</h2>
		<div class="flex flex-wrap items-center gap-2">
			{#if paper}
				<Button
					variant="secondary"
					size="sm"
					onclick={() => buyBrief(false)}
					disabled={briefBusy}
					title="Buy the latest morning brief's ideas on this paper account (skips symbols already held)"
				>
					{#if briefBusy}<LoaderCircleIcon class="size-3.5 animate-spin" />{/if}
					Buy latest brief
				</Button>
			{/if}
			<Button
				variant="outline"
				size="icon-sm"
				onclick={refresh}
				disabled={loading}
				aria-label={`Refresh ${title}`}
				title="Refresh"
			>
				<RefreshCwIcon class={cn(loading && 'animate-spin')} />
			</Button>
		</div>
	</div>

	{#if briefPreview}
		<SectionCard
			title={`Preview — ${briefPreview.source_date} morning brief`}
			description="Nothing has been sent yet."
			class="border-gain/40"
			flush
		>
			{#if (briefPreview.orders || []).length}
				<ScrollArea class="max-h-64 [&>[data-slot=scroll-area-viewport]]:max-h-64">
					<Table>
						<TableHeader>
							<TableRow>
								<TableHead>Symbol</TableHead>
								<TableHead>Action</TableHead>
								<TableHead class="text-right">Qty</TableHead>
								<TableHead>Order</TableHead>
								<TableHead>Reason</TableHead>
							</TableRow>
						</TableHeader>
						<TableBody>
							{#each briefPreview.orders as o (o.symbol + o.index)}
								<TableRow>
									<TableCell class="font-mono font-semibold">{o.symbol}</TableCell>
									<TableCell>{o.action}</TableCell>
									<TableCell class="tnum text-right">{o.action === 'skip' ? '—' : o.qty}</TableCell>
									<TableCell>{o.order_type || '—'}</TableCell>
									<TableCell class="text-xs text-muted-foreground">{o.reason || o.error || ''}</TableCell>
								</TableRow>
							{/each}
						</TableBody>
					</Table>
				</ScrollArea>
				<div class="flex flex-wrap gap-2 border-t p-3">
					<Button size="sm" onclick={() => buyBrief(true)} disabled={briefBusy}>
						{#if briefBusy}<LoaderCircleIcon class="size-3.5 animate-spin" />{/if}
						Confirm & buy
					</Button>
					<Button variant="outline" size="sm" onclick={() => (briefPreview = null)}>Cancel</Button>
				</div>
			{:else}
				<div class="p-4">
					<EmptyState
						title="Nothing to buy"
						description="No morning brief ideas are actionable on this account, or every idea is already held."
					/>
					<div class="flex justify-center">
						<Button variant="outline" size="sm" onclick={() => (briefPreview = null)}>Close</Button>
					</div>
				</div>
			{/if}
		</SectionCard>
	{/if}

	{#if error}
		<p class="rounded-lg border border-destructive/40 bg-destructive/10 px-3 py-2 text-xs text-destructive">
			{error}
		</p>
	{/if}
	{#if info}
		<p class="rounded-lg border border-gain/40 bg-gain/10 px-3 py-2 text-xs text-gain">{info}</p>
	{/if}

	{#if !cfg || (!cfg.api_key_set && !cfg.secret_key_set)}
		<SectionCard
			title="Connect Alpaca"
			description="A free paper account is enough — keys are stored locally and never committed."
		>
			<p class="mb-3 text-xs text-muted-foreground">
				Get API keys from <a
					class="text-primary underline-offset-4 hover:underline"
					href="https://app.alpaca.markets"
					target="_blank"
					rel="noreferrer">app.alpaca.markets</a
				> → Settings → API keys.
			</p>
			<div class="grid gap-3 sm:grid-cols-2">
				<div class="grid gap-1.5">
					<Label for={`${uid}-api-key`}>API Key</Label>
					<Input id={`${uid}-api-key`} type="text" bind:value={cfgKey} autocomplete="off" />
				</div>
				<div class="grid gap-1.5">
					<Label for={`${uid}-secret-key`}>Secret Key</Label>
					<Input id={`${uid}-secret-key`} type="password" bind:value={cfgSecret} autocomplete="off" />
				</div>
			</div>
			<div class="mt-3 space-y-2.5">
				<div class="flex items-center gap-2.5">
					<Switch id={`${uid}-paper`} bind:checked={cfgPaper} />
					<Label for={`${uid}-paper`} class="font-normal">Use PAPER account (recommended)</Label>
				</div>
				<div class="flex items-center gap-2.5">
					<Switch id={`${uid}-auto-execute`} bind:checked={cfgAuto} />
					<Label for={`${uid}-auto-execute`} class="font-normal">
						Allow the research agent to auto-execute its validated ideas on PAPER
					</Label>
				</div>
			</div>
			<Button
				class="mt-3"
				onclick={saveConfig}
				disabled={savingCfg || !cfgKey || !cfgSecret}
			>
				{#if savingCfg}<LoaderCircleIcon class="size-3.5 animate-spin" />{/if}
				Save & connect
			</Button>
		</SectionCard>
	{:else if loading}
		<div class="grid gap-4 sm:grid-cols-2 xl:grid-cols-4" aria-busy="true">
			{#each Array(4) as _, i (i)}
				<Skeleton class="h-20 w-full" />
			{/each}
		</div>
	{:else if account}
		<div class="grid gap-4 sm:grid-cols-2 xl:grid-cols-4">
			<StatCard
				label="Equity"
				value={fmtMoney(account.equity)}
				sub={`last ${fmtMoney(account.last_equity)}`}
			/>
			<StatCard
				label="Cash"
				value={fmtMoney(account.cash)}
				sub={`currency ${account.currency}`}
			/>
			<StatCard
				label="Buying power"
				value={fmtMoney(account.buying_power)}
				sub={`DT ${fmtMoney(account.daytrading_buying_power)}`}
			/>
			<StatCard
				label="Market value"
				value={fmtMoney(account.long_market_value)}
				sub={`day P&L ${fmtMoney(posTotal('day_pnl'))}`}
			/>
		</div>

		<div class="grid gap-4 xl:grid-cols-2">
			<SectionCard
				title="Place order"
				description="Entering a stop or take profit makes it a bracket — that needs a limit price."
			>
				<div class="grid gap-3 sm:grid-cols-2">
					<div class="grid gap-1.5">
						<Label for={`${uid}-order-symbol`}>Symbol</Label>
						<Input
							id={`${uid}-order-symbol`}
							type="text"
							bind:value={oSymbol}
							placeholder="GLD"
							class="font-mono uppercase"
						/>
					</div>
					<div class="grid gap-1.5">
						<Label for={`${uid}-order-side`}>Side</Label>
						<Select type="single" bind:value={oSide}>
							<SelectTrigger id={`${uid}-order-side`} class="w-full" aria-label="Order side">
								<SelectValue placeholder="Side" />
							</SelectTrigger>
							<SelectContent>
								<SelectItem value="buy">Buy (long only)</SelectItem>
							</SelectContent>
						</Select>
					</div>
					<div class="grid gap-1.5">
						<Label for={`${uid}-order-type`}>Type</Label>
						<Select type="single" bind:value={oType}>
							<SelectTrigger id={`${uid}-order-type`} class="w-full" aria-label="Order type">
								<SelectValue placeholder="Type" />
							</SelectTrigger>
							<SelectContent>
								<SelectItem value="market">Market</SelectItem>
								<SelectItem value="limit">Limit</SelectItem>
							</SelectContent>
						</Select>
					</div>
					{#if oType === 'limit'}
						<div class="grid gap-1.5">
							<Label for={`${uid}-order-limit`}>Limit price</Label>
							<Input
								id={`${uid}-order-limit`}
								type="number"
								step="any"
								bind:value={oLimit}
								class="tnum"
							/>
						</div>
					{/if}
					<div class="grid gap-1.5">
						<Label for={`${uid}-order-stop`}>Stop loss</Label>
						<Input
							id={`${uid}-order-stop`}
							type="number"
							step="any"
							bind:value={oStopLoss}
							placeholder="optional bracket"
							class="tnum"
						/>
					</div>
					<div class="grid gap-1.5">
						<Label for={`${uid}-order-take-profit`}>Take profit</Label>
						<Input
							id={`${uid}-order-take-profit`}
							type="number"
							step="any"
							bind:value={oTakeProfit}
							placeholder="optional bracket"
							class="tnum"
						/>
					</div>
				</div>
				<p class="mt-3 text-[11px] text-muted-foreground">
					Quantity is set by the policy risk budget, not this form. A stock entry without a stop is refused.
					Exits go through the position row (OMS close/trim).
				</p>
				<Button
					class="mt-3 w-full"
					onclick={placeOrder}
					disabled={placing || !oSymbol.trim()}
				>
					{#if placing}<LoaderCircleIcon class="size-3.5 animate-spin" />{/if}
					Place order
				</Button>
			</SectionCard>

			<SectionCard title={`Positions (${positions.length})`} flush>
				{#if positions.length}
					<ScrollArea class="max-h-60 [&>[data-slot=scroll-area-viewport]]:max-h-60">
						<Table>
							<TableHeader>
								<TableRow>
									<TableHead>Symbol</TableHead>
									<TableHead class="text-right">Qty</TableHead>
									<TableHead class="text-right">Avg</TableHead>
									<TableHead class="text-right">Last</TableHead>
									<TableHead class="text-right">Mkt val</TableHead>
									<TableHead class="text-right">U/P&L</TableHead>
									<TableHead class="text-right">Day</TableHead>
									<TableHead class="w-8"></TableHead>
								</TableRow>
							</TableHeader>
							<TableBody>
								{#each positions as p (p.symbol)}
									<TableRow>
										<TableCell class="font-mono font-semibold">{p.symbol}</TableCell>
										<TableCell class="tnum text-right">{fmtNum(p.qty, 2)}</TableCell>
										<TableCell class="tnum text-right">{fmtNum(p.avg_entry_price, 2)}</TableCell>
										<TableCell class="tnum text-right">{fmtNum(p.current_price, 2)}</TableCell>
										<TableCell class="tnum text-right">{fmtMoney(p.market_value)}</TableCell>
										<TableCell
											class={cn(
												'tnum text-right',
												p.unrealized_pl >= 0 ? 'text-gain' : 'text-loss'
											)}
										>
											{fmtMoney(p.unrealized_pl)}
										</TableCell>
										<TableCell
											class={cn('tnum text-right', p.day_pnl >= 0 ? 'text-gain' : 'text-loss')}
										>
											{fmtMoney(p.day_pnl)}
										</TableCell>
										<TableCell class="text-right">
											<Button
												variant="ghost"
												size="icon-xs"
												onclick={() => closePosition(p.symbol)}
												aria-label={`Close ${p.symbol} position`}
												title="Close position"
											>
												<XIcon />
											</Button>
										</TableCell>
									</TableRow>
								{/each}
							</TableBody>
						</Table>
					</ScrollArea>
					<div class="border-t p-3">
						<Button variant="destructive" size="sm" onclick={closeAll}>Close all</Button>
					</div>
				{:else}
					<EmptyState
						title="No open positions"
						description="Filled orders on this account show up here."
					/>
				{/if}
			</SectionCard>
		</div>

		{#if history?.points?.length}
			<SectionCard title="Equity curve" description={`${title} · ${history.period}`}>
				<Chart option={histOption} height="240px" />
			</SectionCard>
		{/if}

		<SectionCard
			title="Drawdown & Risk"
			description="How deep you are underwater from your equity peak, today's P/L, and the warning/block thresholds that stop the “one more trade to make it back” spiral (Feature #8)."
		>
			{#snippet actions()}
				<Select type="single" bind:value={ddDays}>
					<SelectTrigger class="w-[130px]" size="sm" aria-label="Drawdown window">
						<SelectValue />
					</SelectTrigger>
					<SelectContent>
						<SelectItem value="30">30 days</SelectItem>
						<SelectItem value="90">90 days</SelectItem>
						<SelectItem value="180">6 months</SelectItem>
						<SelectItem value="365">1 year</SelectItem>
					</SelectContent>
				</Select>
				<Button
					variant="outline"
					size="sm"
					onclick={loadDrawdown}
					disabled={ddLoading}
					title="Refresh drawdown & daily-loss metrics"
				>
					{#if ddLoading}<LoaderCircleIcon class="size-3.5 animate-spin" />{/if}
					Load
				</Button>
			{/snippet}

			<AsyncState
				loading={ddLoading && !dd}
				error={ddError}
				emptyWhen={!metrics}
				retry={loadDrawdown}
			>
				{#snippet empty()}
					<EmptyState
						title="Drawdown metrics unavailable"
						description="Alpaca is not configured — connect API keys to see drawdown & daily-loss metrics."
					>
						{#snippet action()}
							<Button variant="outline" size="sm" onclick={loadDrawdown} disabled={ddLoading}>
								Retry
							</Button>
						{/snippet}
					</EmptyState>
				{/snippet}

				<div class="grid gap-4 sm:grid-cols-2 xl:grid-cols-3">
					<StatCard
						label="Current equity"
						value={fmtMoney(metrics.current_equity)}
						sub="live equity"
					/>
					<StatCard
						label="Portfolio peak"
						value={fmtMoney(metrics.peak_equity)}
						sub="window high"
					/>
					<StatCard
						label="Drawdown"
						value={`${metrics.drawdown_pct > 0 ? '−' : ''}${fmtMoney(metrics.drawdown_abs)} · ${fmtPct(metrics.drawdown_pct)}`}
						sub="from peak"
						tone={metrics.drawdown_pct > 0 ? 'loss' : 'gain'}
					/>
					<StatCard
						label="Max drawdown"
						value={fmtPct(metrics.max_drawdown_pct)}
						sub={`${fmtMoney(metrics.max_drawdown_abs)} over window`}
						tone="loss"
					/>
					<StatCard
						label="Today's change"
						value={`${metrics.daily_change_today >= 0 ? '+' : ''}${fmtMoney(metrics.daily_change_today)}`}
						sub={metrics.daily_change_pct == null
							? '—'
							: `${metrics.daily_change_pct >= 0 ? '+' : ''}${fmtPct(metrics.daily_change_pct)}`}
						tone={metrics.daily_change_today >= 0 ? 'gain' : 'loss'}
					/>
					<StatCard
						label="Time to recover"
						value={metrics.time_to_recover_days == null
							? '—'
							: `${metrics.time_to_recover_days}d`}
						sub={metrics.time_to_recover_days == null
							? 'currently underwater'
							: 'to reclaim peak'}
					/>
				</div>

				{#if dd.curve?.length}
					<div class="mt-4">
						<Chart option={ddChart} height="260px" />
					</div>
				{/if}

				{#if dd.alerts?.length}
					<div class="mt-3 flex flex-wrap gap-2">
						{#each dd.alerts as a (a.metric + a.severity)}
							<span title={a.message}>
								<StatusBadge tone={a.severity === 'block' ? 'loss' : 'warn'}>
									{a.severity === 'block' ? '⛔' : '⚠'} {a.metric.replace('_pct', '')}
									{fmtPct(a.value / 100)} ≥ {a.threshold}%
								</StatusBadge>
							</span>
						{/each}
					</div>
				{:else}
					<p class="mt-3 rounded-lg border border-gain/40 bg-gain/10 px-3 py-2 text-xs text-gain">
						No drawdown or daily-loss thresholds breached. Keep going.
					</p>
				{/if}
			</AsyncState>
		</SectionCard>

		<SectionCard title={`Orders (${orders.length})`} flush>
			{#if editing}
				<div class="border-b bg-muted/30 p-3">
					<div class="mb-2 flex flex-wrap items-center justify-between gap-2.5">
						<h3 class="text-sm font-semibold">
							Edit order — {editing.symbol} ({editing.side} · {editing.type}{editing.order_class ===
							'bracket'
								? ' bracket'
								: ''})
						</h3>
						<div class="flex flex-wrap items-center gap-2">
							{#if editQuote}
								<StatusBadge tone="muted">
									bid <b class="text-gain">{editQuote.bid ?? '—'}</b> · ask <b class="text-loss"
										>{editQuote.ask ?? '—'}</b
									> · last <b>{editQuote.last ?? '—'}</b>
									<span class="text-muted-foreground">({editQuote.source})</span>
								</StatusBadge>
								<Button variant="outline" size="xs" onclick={refreshQuote} aria-label="Refresh quote">
									<RefreshCwIcon /> quote
								</Button>
							{:else}
								<StatusBadge tone="muted">quote unavailable — fetching…</StatusBadge>
							{/if}
						</div>
					</div>
					<p class="mb-2.5 text-xs text-muted-foreground">
						{editing.side === 'buy'
							? `Set the limit to at least the ask (${editQuote?.ask ?? '—'}) to fill now, or above it for a resting buy.`
							: `Set the limit to at most the bid (${editQuote?.bid ?? '—'}) to fill now, or below it for a resting sell.`}
					</p>
					<div class="grid gap-3 sm:grid-cols-3">
						<div class="grid gap-1.5">
							<Label for={`${uid}-edit-limit`}>Limit price</Label>
							<Input
								id={`${uid}-edit-limit`}
								type="number"
								step="0.01"
								bind:value={editLimit}
								class="tnum"
							/>
						</div>
						<div class="grid gap-1.5">
							<Label for={`${uid}-edit-qty`}>Qty</Label>
							<Input id={`${uid}-edit-qty`} type="number" step="any" bind:value={editQty} class="tnum" />
						</div>
						<div class="flex items-end gap-2">
							<Button onclick={saveEdit} disabled={editBusy || editLimit === ''}>
								{#if editBusy}<LoaderCircleIcon class="size-3.5 animate-spin" />{/if}
								Update order
							</Button>
							<Button
								variant="outline"
								onclick={() => {
									editing = null;
									editQuote = null;
									editMsg = '';
								}}>Close</Button
							>
						</div>
					</div>
					{#if editMsg}
						<p class="mt-2.5 rounded-lg border border-gain/40 bg-gain/10 px-3 py-2 text-xs text-gain">
							{editMsg}
						</p>
					{/if}
					<p class="mt-2 text-[11px] text-muted-foreground">
						Alpaca replaces the resting order in place — a filled leg keeps your bracket's
						stop/target.
					</p>
				</div>
			{/if}
			{#if orders.length}
				<ScrollArea class="max-h-64 [&>[data-slot=scroll-area-viewport]]:max-h-64">
					<Table>
						<TableHeader>
							<TableRow>
								<TableHead>Symbol</TableHead>
								<TableHead>Side</TableHead>
								<TableHead class="text-right">Qty</TableHead>
								<TableHead>Type</TableHead>
								<TableHead class="text-right">Limit</TableHead>
								<TableHead class="text-right">Stop</TableHead>
								<TableHead>Status</TableHead>
								<TableHead>Submitted</TableHead>
								<TableHead class="w-24"></TableHead>
							</TableRow>
						</TableHeader>
						<TableBody>
							{#each orders as o (o.id)}
								<TableRow>
									<TableCell class="font-mono font-semibold">{o.symbol}</TableCell>
									<TableCell class="capitalize">{o.side}</TableCell>
									<TableCell class="tnum text-right"
										>{o.qty}{o.filled_qty ? `/${o.filled_qty}` : ''}</TableCell
									>
									<TableCell
										>{o.type}{o.order_class === 'bracket' ? ' (bracket)' : ''}</TableCell
									>
									<TableCell class="tnum text-right">{o.limit_price ?? '—'}</TableCell>
									<TableCell class="tnum text-right">{o.stop_price ?? '—'}</TableCell>
									<TableCell>
										<StatusBadge tone={orderTone(o.status)}>{o.status}</StatusBadge>
									</TableCell>
									<TableCell class="tnum text-xs text-muted-foreground"
										>{o.submitted_at ? String(o.submitted_at).slice(0, 16) : '—'}</TableCell
									>
									<TableCell>
										{#if ['new', 'accepted', 'partially_filled'].includes(o.status)}
											<div class="flex gap-1.5">
												<Button size="xs" onclick={() => openEdit(o)}>Edit</Button>
												<Button variant="outline" size="xs" onclick={() => cancelOrder(o.id)}
													>Cancel</Button
												>
											</div>
										{/if}
									</TableCell>
								</TableRow>
							{/each}
						</TableBody>
					</Table>
				</ScrollArea>
			{:else}
				<EmptyState title="No orders" description="Orders placed on this account show up here with their status." />
			{/if}
		</SectionCard>

		<SectionCard
			title="Transaction Cost Analysis"
			description="Real slippage on filled orders vs arrival price and VWAP — the gap between backtest assumptions and live fills."
			flush
		>
			{#snippet actions()}
				<Button
					variant="outline"
					size="sm"
					onclick={loadTca}
					disabled={tcaLoading}
					title="Re-analyze slippage on filled orders"
				>
					{#if tcaLoading}<LoaderCircleIcon class="size-3.5 animate-spin" />{/if}
					Refresh
				</Button>
			{/snippet}

			<div class="p-4">
				<AsyncState
					loading={tcaLoading}
					error={tcaError}
					emptyWhen={!(tca && tca.orders_analyzed > 0)}
					retry={loadTca}
					rows={3}
				>
					{#snippet empty()}
						<EmptyState
							title="No fills yet to analyze"
							description="Slippage is measured on filled orders only, once the account has executions to compare."
						/>
					{/snippet}

					<div class="grid gap-4 sm:grid-cols-2 xl:grid-cols-4">
						<StatCard label="Orders analyzed" value={tca.orders_analyzed} sub="filled orders" />
						<StatCard
							label="Total slippage"
							value={fmtMoney(tca.total_slippage)}
							sub="vs arrival, signed cost"
							tone={tca.total_slippage >= 0 ? 'loss' : 'gain'}
						/>
						<StatCard
							label="Avg slippage"
							value={bpsFmt(tca.avg_slippage_bps)}
							sub="vs arrival, notional-weighted"
						/>
						<StatCard
							label="Filled value"
							value={fmtMoney(tca.total_filled_value)}
							sub="notional traded"
						/>
					</div>
				</AsyncState>
			</div>

			{#if tca && tca.orders_analyzed > 0}
				{#if (tca.by_symbol || []).length}
					<div class="border-t">
						<Table>
							<TableHeader>
								<TableRow>
									<TableHead>Symbol</TableHead>
									<TableHead class="text-right">Orders</TableHead>
									<TableHead class="text-right">Avg slippage</TableHead>
									<TableHead class="text-right">Total slippage</TableHead>
								</TableRow>
							</TableHeader>
							<TableBody>
								{#each tca.by_symbol as s (s.symbol)}
									<TableRow>
										<TableCell class="font-mono font-semibold">{s.symbol}</TableCell>
										<TableCell class="tnum text-right">{s.orders}</TableCell>
										<TableCell
											class={cn(
												'tnum text-right',
												s.avg_slippage_bps == null
													? ''
													: s.avg_slippage_bps >= 0
														? 'text-loss'
														: 'text-gain'
											)}
										>
											{bpsFmt(s.avg_slippage_bps)}
										</TableCell>
										<TableCell
											class={cn(
												'tnum text-right',
												s.total_slippage >= 0 ? 'text-loss' : 'text-gain'
											)}
										>
											{fmtMoney(s.total_slippage)}
										</TableCell>
									</TableRow>
								{/each}
							</TableBody>
						</Table>
					</div>
				{/if}
				{#if (tca.by_side || []).length}
					<div class="flex flex-wrap gap-2 border-t p-4">
						{#each tca.by_side as sd (sd.side)}
							<StatusBadge tone="muted">
								{sd.side.toUpperCase()} · {sd.orders} fills · avg {bpsFmt(sd.avg_bps)}
							</StatusBadge>
						{/each}
					</div>
				{/if}
			{/if}
			<p class="border-t px-4 py-3 text-[11px] text-muted-foreground">
				Positive slippage = a cost (buy filled above arrival / sell filled below). Rows without
				cached bar data are skipped from averages.
			</p>
		</SectionCard>
	{:else}
		<p class="rounded-lg border border-destructive/40 bg-destructive/10 px-3 py-2 text-xs text-destructive">
			Could not load the {paper ? 'paper' : 'live'} account — check the API keys and that the account
			is approved.
		</p>
	{/if}
</div>

<AlertDialog bind:open={confirmingCloseAll}>
	<AlertDialogContent>
		<AlertDialogHeader>
			<AlertDialogTitle>Close all {title} positions?</AlertDialogTitle>
			<AlertDialogDescription>
				This sends market close orders for every open position on the {paper ? 'paper' : 'live'} account.
				It cannot be undone.
			</AlertDialogDescription>
		</AlertDialogHeader>
		<AlertDialogFooter>
			<AlertDialogCancel>Cancel</AlertDialogCancel>
			<AlertDialogAction variant="destructive" onclick={confirmCloseAll}>Close all</AlertDialogAction>
		</AlertDialogFooter>
	</AlertDialogContent>
</AlertDialog>
