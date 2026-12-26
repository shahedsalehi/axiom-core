<script module>
	let sizingUid = 0;
</script>

<script>
	/**
	 * TradeTicket — one trade idea: its metrics, an interactive position-sizing
	 * block, and the debounced risk pre-check.
	 *
	 * Restyled onto the design system. The bespoke `.ticket` stylesheet is gone:
	 * surfaces come from tokens (`bg-card`, `border-border`, `bg-muted/40`), the
	 * semantic accents are `text-gain` / `text-loss` / `text-warn`, the left edge
	 * reads confidence as a tone rather than a hex value, controls are shadcn
	 * Input/Label/Button and state chips are `StatusBadge`/`Badge`. Nothing here
	 * invents a colour.
	 *
	 * Behaviour is unchanged: the sizing maths (`computePositionSize`), the 450 ms
	 * debounced `POST /api/risk/precheck`, "use computed" / "use suggested", and
	 * the `t` prop shape all work exactly as before.
	 */
	import { fmtMoney, fmtNum, fmtPct } from '$lib/format';
	import { computePositionSize } from '$lib/sizing';
	import StatusBadge from '$lib/components/app/status-badge.svelte';
	import { Badge } from '$lib/components/ui/badge/index.js';
	import { Button } from '$lib/components/ui/button/index.js';
	import { Input } from '$lib/components/ui/input/index.js';
	import { Label } from '$lib/components/ui/label/index.js';
	import { cn } from '$lib/utils.js';
	import LoaderCircleIcon from '@lucide/svelte/icons/loader-circle';

	const uid = `sz-${sizingUid++}`;

	/** @type {{ t: object }}  a single trade idea */
	let { t = {} } = $props();

	// Tone maps, not colour maps: the palette lives in app.css.
	const SIDE_TONE = { long: 'gain', short: 'loss' };
	const CONF_TONE = { high: 'gain', medium: 'warn', low: 'muted' };
	const CONF_EDGE = {
		high: 'border-l-gain',
		medium: 'border-l-warn',
		low: 'border-l-muted-foreground'
	};

	const DEFAULT_ACCOUNT_VALUE = 25000;
	const DEFAULT_RISK_PCT = 1;

	let riskMode = $state('pct');
	let riskPct = $state(DEFAULT_RISK_PCT);
	let accountValue = $state(DEFAULT_ACCOUNT_VALUE);
	let riskUsd = $state((DEFAULT_ACCOUNT_VALUE * DEFAULT_RISK_PCT) / 100);
	let qty = $state(null);
	let qtyTouched = $state(false);
	let riskCheck = $state(null);
	let riskCheckState = $state('idle');

	function tone(map, key, fallback = 'muted') {
		const k = (key || '').toLowerCase();
		return map[k] || fallback;
	}

	function confEdge(confidence) {
		return CONF_EDGE[(confidence || '').toLowerCase()] || CONF_EDGE.low;
	}

	const riskAmountUsd = $derived(
		riskMode === 'usd'
			? Number(riskUsd)
			: ((Number(accountValue) || 0) * (Number(riskPct) || 0)) / 100
	);

	const isOption = $derived(String(t.instrument || '').toLowerCase().includes('option'));
	const sizing = $derived(
		computePositionSize({
			entry: t.entry,
			stop: t.stop,
			target: t.target,
			riskAmount: riskAmountUsd,
			// One option contract is 100 units and the premium is the max loss.
			multiplier: isOption ? 100 : 1
		})
	);

	const readout = $derived.by(() => {
		const entry = Number(t.entry);
		const q = qty;
		const rps = sizing.riskPerShare;
		const target = t.target != null ? Number(t.target) : null;
		const mult = isOption ? 100 : 1;
		return {
			qty: q,
			positionValue: q != null && Number.isFinite(entry) ? q * entry * mult : null,
			maxLoss: q != null && rps != null ? q * rps : null,
			potentialGain:
				q != null && target != null && Number.isFinite(entry) && Number.isFinite(target)
					? q * Math.abs(target - entry) * mult
					: null,
			rMultiple: sizing.rMultiple
		};
	});

	const failedChecks = $derived((riskCheck?.checks || []).filter((c) => c.status === 'fail'));
	const blockCount = $derived(failedChecks.filter((c) => c.severity === 'block').length);
	const warnCount = $derived(failedChecks.filter((c) => c.severity === 'warn').length);

	const riskCheckTone = $derived(
		!riskCheck
			? 'border-border text-muted-foreground'
			: riskCheck.pass
				? 'border-gain/35 text-gain'
				: blockCount > 0
					? 'border-loss/45 text-loss'
					: 'border-warn/40 text-warn'
	);

	const rClass = $derived(
		sizing.rMultiple == null
			? ''
			: sizing.rMultiple >= 2
				? 'text-gain'
				: sizing.rMultiple < 1
					? 'text-loss'
					: ''
	);

	function useComputedQty() {
		qtyTouched = false;
		qty = sizing.qty;
	}

	$effect(() => {
		if (!qtyTouched) qty = sizing.qty;
	});

	$effect(() => {
		const entry = t.entry;
		const stop = t.stop;
		const target = t.target;
		const q = qty;
		// Read every input synchronously so changing the risk/account fields re-runs the
		// backend check, not only changing the quantity.
		const pct = riskMode === 'pct' ? Number(riskPct) : null;
		const usd = riskMode === 'usd' ? Number(riskUsd) : null;
		const account = Number(accountValue) || 0;
		const option = isOption;
		// An option is sized from its premium, so it does not need a stop to be checked.
		if (!t.symbol || q == null || q <= 0 || entry == null || (!option && stop == null)) {
			riskCheck = null;
			riskCheckState = 'idle';
			return;
		}
		const timer = setTimeout(async () => {
			riskCheckState = 'loading';
			try {
				const res = await fetch('/api/risk/precheck', {
					method: 'POST',
					headers: { 'Content-Type': 'application/json' },
					body: JSON.stringify({
						symbol: t.symbol,
						side: t.side || null,
						instrument: t.instrument || null,
						qty: q,
						entry: Number(entry),
						stop: stop != null ? Number(stop) : null,
						target: target != null ? Number(target) : null,
						risk_pct: pct,
						risk_usd: usd,
						account_value: account || null,
						multiplier: option ? 100 : 1
					})
				});
				if (!res.ok) throw new Error(`HTTP ${res.status}`);
				riskCheck = await res.json();
				riskCheckState = 'done';
			} catch {
				riskCheck = null;
				riskCheckState = 'unavailable';
			}
		}, 450);
		return () => clearTimeout(timer);
	});
</script>

{#snippet metric(label, value, toneClass = '')}
	<div class="flex min-w-[44px] flex-col gap-0.5">
		<span class="text-[10px] font-medium tracking-wider text-muted-foreground uppercase">{label}</span>
		<span class={cn('tnum text-[13px] font-semibold', toneClass)}>{value}</span>
	</div>
{/snippet}

<div
	class={cn(
		'min-w-0 max-w-full rounded-[10px] border border-l-[3px] bg-card p-3 transition-colors hover:border-input',
		confEdge(t.confidence)
	)}
>
	<div class="flex min-w-0 flex-wrap items-center justify-between gap-2">
		<div class="text-base font-bold tracking-wide break-words">{t.symbol || '—'}</div>
		<div class="flex flex-wrap items-center gap-1">
			{#if t.instrument}
				<Badge variant="secondary" class="font-mono uppercase">{t.instrument}</Badge>
			{/if}
			{#if t.side}
				<StatusBadge tone={tone(SIDE_TONE, t.side)}>{t.side}</StatusBadge>
			{/if}
			{#if t.confidence}
				<StatusBadge tone={tone(CONF_TONE, t.confidence)}>{t.confidence}</StatusBadge>
			{/if}
		</div>
	</div>

	<div class="mt-2.5 flex min-w-0 flex-wrap gap-4">
		{#if t.entry != null}
			{@render metric('Entry', fmtNum(t.entry, 2))}
		{/if}
		{#if t.stop != null}
			{@render metric('Stop', fmtNum(t.stop, 2), 'text-loss')}
		{/if}
		{#if t.target != null}
			{@render metric('Target', fmtNum(t.target, 2), 'text-gain')}
		{/if}
		{#if t.strike != null && t.strike != 0}
			{@render metric('Strike', t.strike)}
		{/if}
		{#if t.expiry}
			{@render metric('Expiry', t.expiry)}
		{/if}
		{#if t.size}
			{@render metric('Size', t.size)}
		{/if}
		{#if t.risk_pct != null}
			{@render metric('Risk', fmtPct(t.risk_pct / 100), 'text-loss')}
		{/if}
		{#if t.expected_return != null}
			{@render metric('Exp. return', t.expected_return, 'text-gain')}
		{/if}
	</div>

	{#if t.entry != null}
		<div class="mt-3 min-w-0 border-t pt-2.5">
			<div class="mb-2 flex items-center justify-between gap-2">
				<span
					class="text-[10px] font-semibold tracking-wider text-muted-foreground uppercase"
					title="What-if sizing calculator; live orders are sized by the policy risk budget"
					>What-if calculator</span
				>
				{#if t.computed?.qty != null}
					<span class="tnum text-[10.5px] text-muted-foreground">
						Policy size: {t.computed.qty}
					</span>
				{/if}
				<div class="flex items-center gap-0.5 rounded-lg border p-0.5">
					<Button
						variant={riskMode === 'pct' ? 'secondary' : 'ghost'}
						size="icon-xs"
						aria-pressed={riskMode === 'pct'}
						aria-label="Risk as a percent of account value"
						title="Risk as a % of account value"
						onclick={() => (riskMode = 'pct')}>%</Button
					>
					<Button
						variant={riskMode === 'usd' ? 'secondary' : 'ghost'}
						size="icon-xs"
						aria-pressed={riskMode === 'usd'}
						aria-label="Risk in dollars"
						title="Risk in dollars"
						onclick={() => (riskMode = 'usd')}>$</Button
					>
				</div>
			</div>

			<div class="mb-2 flex flex-wrap items-end gap-2">
				{#if riskMode === 'pct'}
					<div class="flex min-w-0 flex-1 basis-[110px] flex-col gap-1">
						<Label
							for="{uid}-risk-pct"
							class="text-[10px] font-semibold tracking-wider text-muted-foreground uppercase"
							>Risk %</Label
						>
						<Input
							id="{uid}-risk-pct"
							type="number"
							min="0.01"
							step="0.1"
							bind:value={riskPct}
							class="tnum h-8 text-[13px]"
						/>
						<span class="tnum text-[10.5px] whitespace-nowrap text-muted-foreground"
							>≈ {fmtMoney(riskAmountUsd, 0)}</span
						>
					</div>
					<div class="flex min-w-0 flex-1 basis-[110px] flex-col gap-1">
						<Label
							for="{uid}-account"
							class="text-[10px] font-semibold tracking-wider text-muted-foreground uppercase"
							>Account value</Label
						>
						<Input
							id="{uid}-account"
							type="number"
							min="0"
							step="1000"
							bind:value={accountValue}
							class="tnum h-8 text-[13px]"
						/>
					</div>
				{:else}
					<div class="flex min-w-0 flex-1 basis-[110px] flex-col gap-1">
						<Label
							for="{uid}-risk-usd"
							class="text-[10px] font-semibold tracking-wider text-muted-foreground uppercase"
							>Risk $</Label
						>
						<Input
							id="{uid}-risk-usd"
							type="number"
							min="0.01"
							step="10"
							bind:value={riskUsd}
							class="tnum h-8 text-[13px]"
						/>
						<span class="tnum text-[10.5px] whitespace-nowrap text-muted-foreground"
							>≈ {riskAmountUsd > 0 && Number(accountValue) > 0
								? `${((riskAmountUsd / Number(accountValue)) * 100).toFixed(2)}%`
								: '—'}</span
						>
					</div>
				{/if}
			</div>

			{#if sizing.qty == null}
				<p class="mb-1 text-xs text-warn">Add a stop to enable sizing.</p>
			{:else}
				<div class="mb-2 flex flex-wrap items-end gap-2">
					<div class="flex min-w-0 flex-1 basis-[110px] flex-col gap-1">
						<Label
							for="{uid}-qty"
							class="text-[10px] font-semibold tracking-wider text-muted-foreground uppercase"
							>Qty</Label
						>
						<Input
							id="{uid}-qty"
							type="number"
							min="0"
							step="1"
							bind:value={qty}
							oninput={() => (qtyTouched = true)}
							class="tnum h-8 text-[13px]"
						/>
						{#if qtyTouched}
							<Button
								variant="link"
								size="xs"
								class="h-auto justify-start px-0 text-[11px]"
								onclick={useComputedQty}>use computed {sizing.qty}</Button
							>
						{/if}
					</div>
				</div>

				<div class="mt-0.5 flex flex-wrap gap-4">
					{@render metric('Risk/unit', fmtNum(sizing.riskPerShare, 2))}
					{@render metric('Position value', fmtMoney(readout.positionValue, 0))}
					{@render metric('Max loss', fmtMoney(readout.maxLoss, 0), 'text-loss')}
					{@render metric('Potential gain', fmtMoney(readout.potentialGain, 0), 'text-gain')}
					{@render metric('R multiple', `${fmtNum(readout.rMultiple, 2)}R`, rClass)}
				</div>
			{/if}
		</div>

		{#if riskCheckState !== 'idle'}
			<div
				class={cn(
					'mt-2 flex flex-wrap items-center gap-1.5 rounded-md border px-2 py-1.5 text-[11.5px]',
					riskCheckTone
				)}
			>
				{#if riskCheckState === 'loading'}
					<LoaderCircleIcon class="size-3 shrink-0 animate-spin" aria-hidden="true" />
					<span>Checking risk…</span>
				{:else if riskCheckState === 'unavailable'}
					<span>Risk check unavailable</span>
				{:else if riskCheck}
					<span class="font-bold">{riskCheck.pass ? '✓ Pass' : '✗ Fail'}</span>
					{#if failedChecks.length}
						<span class="opacity-90">{blockCount} block · {warnCount} warn</span>
					{/if}
					{#if riskCheck.suggested_qty != null && riskCheck.suggested_qty > 0 && riskCheck.suggested_qty !== qty}
						<Button
							variant="outline"
							size="xs"
							class="border-dashed"
							onclick={() => {
								qty = riskCheck.suggested_qty;
								// Keep the suggestion; `qtyTouched=false` made the sizing
								// effect immediately overwrite it with the local qty.
								qtyTouched = true;
							}}>use suggested {riskCheck.suggested_qty}</Button
						>
					{/if}
					{#if failedChecks.length}
						<span class="flex w-full flex-col gap-0.5 text-[11px] leading-relaxed">
							{#each failedChecks as c (c.rule)}
								<span class={c.severity === 'block' ? 'text-loss' : 'text-warn'}>• {c.message}</span>
							{/each}
						</span>
					{/if}
				{/if}
			</div>
		{/if}
	{/if}

	{#if t.rationale}
		<p
			class="mt-2.5 rounded-md border bg-muted/40 px-2.5 py-2 text-xs leading-relaxed break-words text-muted-foreground"
		>
			{t.rationale}
		</p>
	{/if}
</div>
