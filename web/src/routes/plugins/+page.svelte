<script>
	/**
	 * Plugins — manage installed extension plugins, permissions, settings,
	 * subprocess verification receipts, and live enable/disable/reload.
	 */
	import { onMount } from 'svelte';
	import { toast } from 'svelte-sonner';
	import { api } from '$lib/api';
	import PageHeader from '$lib/components/app/page-header.svelte';
	import SectionCard from '$lib/components/app/section-card.svelte';
	import StatCard from '$lib/components/app/stat-card.svelte';
	import StatusBadge from '$lib/components/app/status-badge.svelte';
	import AsyncState from '$lib/components/app/async-state.svelte';
	import EmptyState from '$lib/components/app/empty-state.svelte';
	import { Button } from '$lib/components/ui/button/index.js';
	import { Badge } from '$lib/components/ui/badge/index.js';
	import { Input } from '$lib/components/ui/input/index.js';
	import { Label } from '$lib/components/ui/label/index.js';
	import * as Dialog from '$lib/components/ui/dialog/index.js';
	import {
		Card,
		CardContent,
		CardDescription,
		CardFooter,
		CardHeader,
		CardTitle
	} from '$lib/components/ui/card/index.js';

	let plugins = $state([]);
	let registry = $state(null);
	let loading = $state(true);
	let error = $state('');
	let syncing = $state(false);
	let reloading = $state(false);
	let toggling = $state({});
	let verifying = $state({});
	let pluginErrors = $state({});

	// Filter state
	let tierFilter = $state('all');
	let searchQuery = $state('');

	// Settings dialog state
	let settingsOpen = $state(false);
	let settingsSlug = $state('');
	let settingsSchema = $state({});
	let settingsValues = $state({});
	let settingsSaving = $state(false);
	let settingsError = $state('');

	// Verification receipt dialog state
	let receiptOpen = $state(false);
	let receiptData = $state(null);

	const enabledCount = $derived(plugins.filter((p) => p.enabled).length);
	const referenceCount = $derived(plugins.filter((p) => p.tier === 'reference').length);
	const optionalCount = $derived(plugins.filter((p) => p.tier === 'optional').length);
	const experimentalCount = $derived(plugins.filter((p) => p.tier === 'experimental').length);

	const filteredPlugins = $derived.by(() => {
		const q = searchQuery.trim().toLowerCase();
		return plugins.filter((p) => {
			if (tierFilter === 'enabled' && !p.enabled) return false;
			if (tierFilter !== 'all' && tierFilter !== 'enabled' && p.tier !== tierFilter) return false;
			if (!q) return true;
			const hay = [
				p.slug,
				p.ui_label,
				p.description,
				...(p.permissions || []),
				...(p.tools || [])
			]
				.join(' ')
				.toLowerCase();
			return hay.includes(q);
		});
	});

	const FILTERS = [
		{ id: 'all', label: 'All' },
		{ id: 'enabled', label: 'Enabled' },
		{ id: 'reference', label: 'Reference' },
		{ id: 'optional', label: 'Optional' },
		{ id: 'experimental', label: 'Experimental' }
	];

	function tierTone(tier) {
		if (tier === 'core') return 'info';
		if (tier === 'reference') return 'gain';
		if (tier === 'experimental') return 'warn';
		return 'muted';
	}

	function checkTone(status) {
		if (status === 'pass') return 'gain';
		if (status === 'fail') return 'loss';
		if (status === 'warn') return 'warn';
		return 'muted';
	}

	function primaryOpenHref(p) {
		if (Array.isArray(p.ui_links) && p.ui_links.length > 0 && p.ui_links[0]?.href) {
			return p.ui_links[0].href;
		}
		return `/ext/${encodeURIComponent(p.slug)}`;
	}

	onMount(() => {
		load();
	});

	async function load() {
		loading = true;
		error = '';
		try {
			const body = await api.extPlugins.list();
			plugins = body.plugins || [];
			registry = body.registry || null;
		} catch (e) {
			error = e?.message || String(e);
		} finally {
			loading = false;
		}
	}

	async function refresh() {
		try {
			const body = await api.extPlugins.list();
			plugins = body.plugins || [];
			registry = body.registry || null;
		} catch {
			/* ignore transient refresh failure */
		}
	}

	async function syncPlugins() {
		syncing = true;
		try {
			const res = await api.extPlugins.sync();
			if (!res.ok) {
				toast.error(res.error || 'Sync failed.');
			} else {
				const pulled = res.pulled || [];
				const failed = res.failed || [];
				if (pulled.length === 0 && failed.length === 0) {
					toast.success('Nothing to pull — no remote registry configured or already up to date.');
				} else if (failed.length) {
					toast.warning(`Pulled: ${pulled.join(', ')}. Failed: ${failed.join(', ')}`);
				} else {
					toast.success(`Pulled ${pulled.length} plugin(s): ${pulled.join(', ')}`);
				}
				await refresh();
			}
		} catch (e) {
			toast.error(e?.message || String(e));
		} finally {
			syncing = false;
		}
	}

	async function reloadPlugins() {
		reloading = true;
		try {
			const res = await api.extPlugins.reload();
			if (!res.ok) {
				toast.error(res.error || 'Reload failed.');
			} else {
				const reloaded = res.reloaded || [];
				const failed = res.failed || [];
				if (failed.length) toast.warning(`Reloaded: ${reloaded.join(', ')}. Failed: ${failed.join(', ')}`);
				else toast.success(`Reloaded ${reloaded.length} plugin(s).`);
				await refresh();
				if (typeof window !== 'undefined') window.dispatchEvent(new CustomEvent('axiom:plugins-changed'));
			}
		} catch (e) {
			toast.error(e?.message || String(e));
		} finally {
			reloading = false;
		}
	}

	async function togglePlugin(p) {
		if (toggling[p.slug]) return;
		const target = !p.enabled;
		plugins = plugins.map((x) => (x.slug === p.slug ? { ...x, enabled: target } : x));
		pluginErrors = { ...pluginErrors, [p.slug]: '' };
		toggling = { ...toggling, [p.slug]: true };
		try {
			const res = target ? await api.extPlugins.enable(p.slug) : await api.extPlugins.disable(p.slug);
			if (!res.ok) throw new Error(res.error || 'Request failed.');
			toast.success(`${p.slug} ${target ? 'enabled' : 'disabled'}.`);
			await refresh();
			if (typeof window !== 'undefined') window.dispatchEvent(new CustomEvent('axiom:plugins-changed'));
		} catch (e) {
			plugins = plugins.map((x) => (x.slug === p.slug ? { ...x, enabled: !target } : x));
			pluginErrors = { ...pluginErrors, [p.slug]: e?.message || String(e) };
			toast.error(e?.message || String(e));
		} finally {
			toggling = { ...toggling, [p.slug]: false };
		}
	}

	async function verifyPlugin(p) {
		if (verifying[p.slug]) return;
		verifying = { ...verifying, [p.slug]: true };
		pluginErrors = { ...pluginErrors, [p.slug]: '' };
		try {
			const strict = p.tier === 'reference';
			const res = await api.extPlugins.verify(p.slug, strict);
			receiptData = res;
			receiptOpen = true;
			plugins = plugins.map((x) =>
				x.slug === p.slug ? { ...x, verify_status: res.ok ? 'pass' : 'fail' } : x
			);
			if (res.ok) toast.success(`${p.slug} passed subprocess verification.`);
			else toast.warning(`${p.slug} failed one or more verification checks.`);
		} catch (e) {
			pluginErrors = { ...pluginErrors, [p.slug]: e?.message || String(e) };
			toast.error(e?.message || String(e));
		} finally {
			verifying = { ...verifying, [p.slug]: false };
		}
	}

	async function openSettings(slug) {
		settingsSlug = slug;
		settingsError = '';
		settingsSchema = {};
		settingsValues = {};
		settingsOpen = true;
		try {
			const res = await api.extPlugins.getSettings(slug);
			if (!res.ok) throw new Error(res.error || 'Could not load settings.');
			settingsSchema = res.schema || {};
			const flat = {};
			for (const [k, v] of Object.entries(res.values || {})) {
				if (v && typeof v === 'object' && 'masked' in v) flat[k] = v.masked || '';
				else flat[k] = v ?? '';
			}
			settingsValues = flat;
		} catch (e) {
			settingsError = e?.message || String(e);
		}
	}

	async function saveSettings(e) {
		e.preventDefault();
		settingsSaving = true;
		settingsError = '';
		try {
			const res = await api.extPlugins.saveSettings(settingsSlug, settingsValues);
			if (!res.ok) throw new Error(res.error || 'Save failed.');
			toast.success(`Saved settings for ${settingsSlug}.`);
			settingsOpen = false;
		} catch (err) {
			settingsError = err?.message || String(err);
		} finally {
			settingsSaving = false;
		}
	}
</script>

<div class="space-y-4">
	<PageHeader
		title="Plugins"
		subtitle={`${enabledCount} of ${plugins.length} installed plugin${plugins.length === 1 ? '' : 's'} enabled. Pure-Python packages verified in an isolated subprocess before use.`}
	>
		{#snippet actions()}
			{#if registry?.source}
				<StatusBadge tone={registry.status === 'ok' ? 'gain' : 'warn'}>
					Registry: {registry.status}
				</StatusBadge>
			{/if}
			<Button variant="outline" size="sm" onclick={syncPlugins} disabled={syncing}>
				{syncing ? 'Syncing…' : 'Sync Registry'}
			</Button>
			<Button variant="outline" size="sm" onclick={reloadPlugins} disabled={reloading}>
				{reloading ? 'Reloading…' : 'Reload All'}
			</Button>
		{/snippet}
	</PageHeader>

	<div class="grid gap-3 sm:grid-cols-2 lg:grid-cols-4">
		<StatCard label="Enabled" value={`${enabledCount} / ${plugins.length}`} sub="Live without restart" tone={enabledCount > 0 ? 'gain' : 'neutral'} />
		<StatCard label="Reference Templates" value={referenceCount} sub="Pass --strict checks" tone="info" />
		<StatCard label="Optional Domain" value={optionalCount} sub="Swing desk, macro, options" tone="neutral" />
		<StatCard label="Experimental Examples" value={experimentalCount} sub="Heuristics & simulators" tone="warn" />
	</div>

	<AsyncState {loading} {error} onRetry={load}>
		{#if plugins.length === 0}
			<EmptyState
				title="No plugins installed"
				description="Install a verified plugin package under plugins/ or scaffold one with the plugin authoring harness."
			/>
		{:else}
			<SectionCard title="Installed Extension Plugins" description="Filter by tier, run isolated subprocess verification, configure masked secrets, or toggle plugins live.">
				<div class="mb-4 flex flex-col gap-3 sm:flex-row sm:items-center sm:justify-between">
					<div class="flex flex-wrap gap-1.5">
						{#each FILTERS as f (f.id)}
							<Button
								size="sm"
								variant={tierFilter === f.id ? 'default' : 'outline'}
								onclick={() => (tierFilter = f.id)}
							>
								{f.label}
							</Button>
						{/each}
					</div>
					<Input
						class="sm:max-w-xs"
						type="search"
						placeholder="Search slug, permission, tool…"
						aria-label="Filter plugins"
						bind:value={searchQuery}
					/>
				</div>

				{#if filteredPlugins.length === 0}
					<EmptyState
						title="No matching plugins"
						description="Try clearing the search query or switching to the All filter."
					/>
				{:else}
					<div class="grid gap-4 md:grid-cols-2 xl:grid-cols-3">
						{#each filteredPlugins as p (p.slug)}
							{@const hasLinks = Array.isArray(p.ui_links) && p.ui_links.length > 0}
							<Card class="flex flex-col">
								<CardHeader class="space-y-2">
									<div class="flex items-start justify-between gap-2">
										<div>
											<CardTitle class="text-base font-semibold">{p.ui_label || p.slug}</CardTitle>
											<CardDescription class="font-mono text-xs">{p.slug} · v{p.version}</CardDescription>
										</div>
										<div class="flex items-center gap-1.5">
											<StatusBadge tone={tierTone(p.tier)}>{p.tier}</StatusBadge>
											<StatusBadge tone={p.enabled ? 'gain' : 'muted'}>
												{p.enabled ? 'Enabled' : 'Disabled'}
											</StatusBadge>
										</div>
									</div>
									<p class="text-sm text-muted-foreground">{p.description}</p>
								</CardHeader>

								<CardContent class="flex-1 space-y-2">
									{#if p.permissions?.length}
										<div class="flex flex-wrap gap-1">
											{#each p.permissions as perm (perm)}
												<Badge variant="outline" class="font-mono text-[10px]">{perm}</Badge>
											{/each}
										</div>
									{:else}
										<p class="text-xs text-muted-foreground">No permissions declared.</p>
									{/if}

									<div class="flex flex-wrap items-center gap-3 text-xs text-muted-foreground">
										{#if p.tools?.length}
											<span>{p.tools.length} tool{p.tools.length === 1 ? '' : 's'}</span>
										{/if}
										{#if p.routes_count}
											<span>{p.routes_count} route{p.routes_count === 1 ? '' : 's'}</span>
										{/if}
										{#if p.verify_status && p.verify_status !== 'unverified'}
											<StatusBadge tone={checkTone(p.verify_status)}>
												verify: {p.verify_status}
											</StatusBadge>
										{/if}
									</div>

									{#if pluginErrors[p.slug]}
										<p class="text-xs text-destructive">{pluginErrors[p.slug]}</p>
									{/if}
								</CardContent>

								<CardFooter class="flex flex-wrap gap-2">
									<Button
										size="sm"
										variant={p.enabled ? 'outline' : 'default'}
										disabled={Boolean(toggling[p.slug])}
										onclick={() => togglePlugin(p)}
									>
										{toggling[p.slug] ? 'Updating…' : p.enabled ? 'Disable' : 'Enable'}
									</Button>
									{#if p.enabled && p.has_ui}
										<Button size="sm" variant="secondary" href={primaryOpenHref(p)}>
											Open
										</Button>
										{#if hasLinks}
											<Button size="sm" variant="ghost" href={`/ext/${encodeURIComponent(p.slug)}`}>
												Panel
											</Button>
										{/if}
									{/if}
									<Button
										size="sm"
										variant="outline"
										disabled={Boolean(verifying[p.slug])}
										onclick={() => verifyPlugin(p)}
									>
										{verifying[p.slug] ? 'Verifying…' : 'Verify'}
									</Button>
									{#if p.has_settings}
										<Button size="sm" variant="ghost" onclick={() => openSettings(p.slug)}>
											Settings
										</Button>
									{/if}
								</CardFooter>
							</Card>
						{/each}
					</div>
				{/if}
			</SectionCard>
		{/if}
	</AsyncState>
</div>

<Dialog.Root bind:open={settingsOpen}>
	<Dialog.Content class="sm:max-w-lg">
		<Dialog.Header>
			<Dialog.Title>Settings — {settingsSlug}</Dialog.Title>
			<Dialog.Description>
				Secret values are masked when read and redacted from audit logs. Leave a masked value unchanged to keep it.
			</Dialog.Description>
		</Dialog.Header>
		<form class="space-y-4" onsubmit={saveSettings}>
			{#each Object.entries(settingsSchema) as [key, spec] (key)}
				<div class="space-y-1.5">
					<Label for={`ps-${key}`}>{spec.label || key}</Label>
					{#if spec.type === 'boolean'}
						<label class="flex items-center gap-2 text-sm">
							<input id={`ps-${key}`} type="checkbox" class="size-4 accent-primary" bind:checked={settingsValues[key]} />
							<span>Enabled</span>
						</label>
					{:else if spec.type === 'enum'}
						<select
							id={`ps-${key}`}
							class="flex h-9 w-full rounded-md border border-input bg-background px-3 py-1 text-sm"
							bind:value={settingsValues[key]}
						>
							{#each spec.options || [] as opt (opt)}
								<option value={opt}>{opt}</option>
							{/each}
						</select>
					{:else}
						<Input
							id={`ps-${key}`}
							type={spec.secret ? 'password' : spec.type === 'integer' || spec.type === 'number' ? 'number' : 'text'}
							step={spec.type === 'number' ? 'any' : spec.type === 'integer' ? '1' : undefined}
							bind:value={settingsValues[key]}
						/>
					{/if}
				</div>
			{/each}
			{#if settingsError}
				<p class="text-xs text-destructive">{settingsError}</p>
			{/if}
			<Dialog.Footer>
				<Button type="button" variant="outline" onclick={() => (settingsOpen = false)}>Cancel</Button>
				<Button type="submit" disabled={settingsSaving}>
					{settingsSaving ? 'Saving…' : 'Save Settings'}
				</Button>
			</Dialog.Footer>
		</form>
	</Dialog.Content>
</Dialog.Root>

<Dialog.Root bind:open={receiptOpen}>
	<Dialog.Content class="sm:max-w-xl">
		<Dialog.Header>
			<Dialog.Title class="flex items-center gap-2">
				<span>Verification Receipt — {receiptData?.slug || ''}</span>
				{#if receiptData}
					<StatusBadge tone={receiptData.ok ? 'gain' : 'loss'}>
						{receiptData.ok ? 'PASS' : 'FAIL'}
					</StatusBadge>
				{/if}
			</Dialog.Title>
			<Dialog.Description class="font-mono text-xs">
				{#if receiptData?.sha256_tree}
					sha256: {receiptData.sha256_tree.slice(0, 24)}… · {receiptData.strict ? 'strict mode' : 'standard mode'}
				{/if}
			</Dialog.Description>
		</Dialog.Header>
		{#if receiptData?.checks}
			<div class="space-y-2">
				{#each Object.entries(receiptData.checks) as [name, res] (name)}
					<div class="rounded-md border border-border p-3">
						<div class="flex items-center justify-between gap-2">
							<span class="font-mono text-sm font-medium">{name}</span>
							<StatusBadge tone={checkTone(res.status)}>{res.status}</StatusBadge>
						</div>
						{#if res.summary}
							<p class="mt-1 text-xs text-muted-foreground">{res.summary}</p>
						{/if}
						{#if res.errors?.length}
							<ul class="mt-2 list-disc space-y-0.5 pl-4 font-mono text-xs text-destructive">
								{#each res.errors as err, idx (idx)}
									<li>{err}</li>
								{/each}
							</ul>
						{/if}
						{#if res.warnings?.length}
							<ul class="mt-2 list-disc space-y-0.5 pl-4 font-mono text-xs text-warn">
								{#each res.warnings as warn, idx (idx)}
									<li>{warn}</li>
								{/each}
							</ul>
						{/if}
					</div>
				{/each}
			</div>
		{/if}
		<Dialog.Footer>
			<Button variant="outline" onclick={() => (receiptOpen = false)}>Close</Button>
		</Dialog.Footer>
	</Dialog.Content>
</Dialog.Root>
