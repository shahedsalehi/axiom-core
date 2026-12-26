<script>
	/**
	 * PluginBlock — declarative block renderer for Axiom's /ext/[slug] host.
	 *
	 * Renders validated Python plugin ui_spec blocks using Core's design-system
	 * primitives. Never executes plugin JS or raw HTML.
	 */
	import { marked } from 'marked';
	import DOMPurify from 'dompurify';
	import { toast } from 'svelte-sonner';
	import { api } from '$lib/api';
	import SectionCard from '$lib/components/app/section-card.svelte';
	import StatCard from '$lib/components/app/stat-card.svelte';
	import StatusBadge from '$lib/components/app/status-badge.svelte';
	import Chart from '$lib/components/Chart.svelte';
	import PluginBlock from './PluginBlock.svelte';
	import { Button } from '$lib/components/ui/button/index.js';
	import { Input } from '$lib/components/ui/input/index.js';
	import { Label } from '$lib/components/ui/label/index.js';
	import { Textarea } from '$lib/components/ui/textarea/index.js';
	import * as Alert from '$lib/components/ui/alert/index.js';
	import * as Table from '$lib/components/ui/table/index.js';
	import * as Tabs from '$lib/components/ui/tabs/index.js';

	let { block, slug, onRefresh = null } = $props();

	let formValues = $state({});
	let busy = $state(false);
	let actionError = $state('');

	$effect(() => {
		if (block?.type === 'form' && Array.isArray(block.fields)) {
			const init = {};
			for (const f of block.fields) {
				if (f.name in formValues) init[f.name] = formValues[f.name];
				else init[f.name] = f.default ?? (f.type === 'boolean' ? false : '');
			}
			formValues = init;
		}
	});

	function renderMarkdown(md) {
		const raw = marked.parse(String(md ?? ''), { async: false });
		return DOMPurify.sanitize(String(raw));
	}

	function mapTone(status) {
		if (status === 'gain' || status === 'loss' || status === 'warn' || status === 'info') return status;
		return 'neutral';
	}

	function mapAlertVariant(tone) {
		return tone === 'error' ? 'destructive' : 'default';
	}

	function formatCell(value, fmt) {
		if (value === null || value === undefined) return '—';
		if (fmt === 'number' && typeof value === 'number') return value.toLocaleString(undefined, { maximumFractionDigits: 4 });
		if (fmt === 'percent' && typeof value === 'number') return `${(value * 100).toFixed(2)}%`;
		if (typeof value === 'object') return JSON.stringify(value);
		return String(value);
	}

	async function runAction(target, payload) {
		if (target.confirm && typeof window !== 'undefined' && !window.confirm(target.confirm)) return;
		busy = true;
		actionError = '';
		try {
			const res = await api.extPlugins.extRequest(slug, target.method || 'POST', target.path, payload);
			if (res && res.ok === false) {
				throw new Error(res.error || 'Action failed.');
			}
			toast.success(res?.message || `${target.label || 'Action'} completed.`);
			if (typeof onRefresh === 'function') await onRefresh();
		} catch (e) {
			actionError = e?.message || String(e);
			toast.error(actionError);
		} finally {
			busy = false;
		}
	}

	async function handleSubmit(e) {
		e.preventDefault();
		if (!block?.submit) return;
		const payload = {};
		for (const f of block.fields || []) {
			const val = formValues[f.name];
			if (f.type === 'integer') payload[f.name] = val === '' ? null : parseInt(val, 10);
			else if (f.type === 'number') payload[f.name] = val === '' ? null : parseFloat(val);
			else if (f.type === 'boolean') payload[f.name] = Boolean(val);
			else payload[f.name] = val;
		}
		await runAction(block.submit, payload);
	}
</script>

{#if block?.type === 'stat_grid'}
	<div class="grid gap-3 sm:grid-cols-2 lg:grid-cols-4">
		{#each block.items || [] as item, idx (`${item.label}-${idx}`)}
			<StatCard
				label={item.label}
				value={item.value}
				sub={item.sub || ''}
				tone={mapTone(item.status)}
			/>
		{/each}
	</div>
{:else if block?.type === 'alert'}
	<Alert.Root variant={mapAlertVariant(block.tone)}>
		{#if block.title}
			<Alert.Title>{block.title}</Alert.Title>
		{/if}
		<Alert.Description>{block.message}</Alert.Description>
	</Alert.Root>
{:else if block?.type === 'markdown'}
	<SectionCard title={block.title || ''} description={block.description || ''}>
		<div class="prose prose-sm max-w-none dark:prose-invert">
			{@html renderMarkdown(block.content)}
		</div>
	</SectionCard>
{:else if block?.type === 'chart'}
	<SectionCard title={block.title || 'Chart'} description={block.description || ''}>
		<Chart option={block.option || {}} height={`${block.height || 320}px`} />
	</SectionCard>
{:else if block?.type === 'table'}
	<SectionCard title={block.title || 'Table'} description={block.description || ''}>
		<div class="overflow-x-auto">
			<Table.Root>
				<Table.Header>
					<Table.Row>
						{#each block.columns || [] as col (col.key)}
							<Table.Head>{col.label}</Table.Head>
						{/each}
						{#if block.row_actions?.length}
							<Table.Head class="text-right">Actions</Table.Head>
						{/if}
					</Table.Row>
				</Table.Header>
				<Table.Body>
					{#each block.rows || [] as row, rIdx (row.id ?? rIdx)}
						<Table.Row>
							{#each block.columns || [] as col (col.key)}
								<Table.Cell class="tabular-nums">
									{#if col.format === 'badge'}
										<StatusBadge tone={mapTone(row[`${col.key}_tone`] || 'muted')}>
											{formatCell(row[col.key])}
										</StatusBadge>
									{:else}
										{formatCell(row[col.key], col.format)}
									{/if}
								</Table.Cell>
							{/each}
							{#if block.row_actions?.length}
								<Table.Cell class="text-right">
									<div class="flex justify-end gap-1.5">
										{#each block.row_actions as act (`${act.label}-${act.path}`)}
											<Button
												size="sm"
												variant={act.variant || 'outline'}
												disabled={busy}
												onclick={() => {
													const path = String(act.path).replace('{id}', encodeURIComponent(String(row.id ?? '')));
													runAction({ ...act, path }, act.body ?? row);
												}}
											>
												{act.label}
											</Button>
										{/each}
									</div>
								</Table.Cell>
							{/if}
						</Table.Row>
					{/each}
				</Table.Body>
			</Table.Root>
		</div>
	</SectionCard>
{:else if block?.type === 'form'}
	<SectionCard title={block.title || 'Form'} description={block.description || ''}>
		<form class="space-y-4" onsubmit={handleSubmit}>
			<div class="grid gap-4 sm:grid-cols-2">
				{#each block.fields || [] as f (f.name)}
					<div class="space-y-1.5">
						<Label for={`ext-${slug}-${f.name}`}>{f.label}</Label>
						{#if f.type === 'textarea'}
							<Textarea
								id={`ext-${slug}-${f.name}`}
								bind:value={formValues[f.name]}
								required={Boolean(f.required)}
								placeholder={f.placeholder || ''}
							/>
						{:else if f.type === 'boolean'}
							<label class="flex items-center gap-2 text-sm">
								<input
									id={`ext-${slug}-${f.name}`}
									type="checkbox"
									class="size-4 accent-primary"
									bind:checked={formValues[f.name]}
								/>
								<span>{f.hint || f.label}</span>
							</label>
						{:else if f.type === 'select'}
							<select
								id={`ext-${slug}-${f.name}`}
								class="flex h-9 w-full rounded-md border border-input bg-background px-3 py-1 text-sm"
								bind:value={formValues[f.name]}
								required={Boolean(f.required)}
							>
								{#each f.options || [] as opt (opt)}
									<option value={opt}>{opt}</option>
								{/each}
							</select>
						{:else}
							<Input
								id={`ext-${slug}-${f.name}`}
								type={f.type === 'integer' || f.type === 'number' ? 'number' : f.type === 'password' ? 'password' : f.type === 'date' ? 'date' : 'text'}
								step={f.type === 'number' ? 'any' : f.type === 'integer' ? '1' : undefined}
								bind:value={formValues[f.name]}
								required={Boolean(f.required)}
								placeholder={f.placeholder || ''}
							/>
						{/if}
					</div>
				{/each}
			</div>
			{#if actionError}
				<p class="text-xs text-destructive">{actionError}</p>
			{/if}
			<Button type="submit" disabled={busy}>
				{busy ? 'Submitting…' : block.submit?.label || 'Submit'}
			</Button>
		</form>
	</SectionCard>
{:else if block?.type === 'action_bar'}
	<div class="flex flex-wrap items-center gap-2">
		{#each block.actions || [] as act (`${act.label}-${act.path}`)}
			<Button
				variant={act.variant || 'outline'}
				disabled={busy}
				onclick={() => runAction(act, act.body)}
			>
				{act.label}
			</Button>
		{/each}
		{#if actionError}
			<span class="text-xs text-destructive">{actionError}</span>
		{/if}
	</div>
{:else if block?.type === 'tabs'}
	<Tabs.Root value={block.items?.[0]?.id || ''} class="flex data-[orientation=horizontal]:flex-col gap-3">
		<Tabs.List class="w-fit">
			{#each block.items || [] as tab (tab.id)}
				<Tabs.Trigger value={tab.id}>{tab.label}</Tabs.Trigger>
			{/each}
		</Tabs.List>
		{#each block.items || [] as tab (tab.id)}
			<Tabs.Content value={tab.id} class="space-y-4">
				{#each tab.blocks || [] as sub, sIdx (`${tab.id}-${sub.type}-${sIdx}`)}
					<PluginBlock block={sub} {slug} {onRefresh} />
				{/each}
			</Tabs.Content>
		{/each}
	</Tabs.Root>
{/if}
