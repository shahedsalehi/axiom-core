<script>
	/**
	 * Skills — the library of procedures the agent can load on demand (P1).
	 *
	 * The page is a two-pane catalogue: the list is index-backed and cheap, the detail
	 * pane reads one skill in full (procedure, requirements, files, versions). Editing
	 * sends the body and the editable frontmatter fields; the server re-renders the
	 * SKILL.md, so this page never hand-writes YAML.
	 *
	 * Progressive disclosure is the product idea, so the page states the cost: only the
	 * one-line description of each enabled skill goes into the prompt until the model
	 * activates one.
	 */
	import { onMount } from 'svelte';
	import { toast } from 'svelte-sonner';
	import { api } from '$lib/api';
	import { cn } from '$lib/utils.js';

	import PageHeader from '$lib/components/app/page-header.svelte';
	import SectionCard from '$lib/components/app/section-card.svelte';
	import StatusBadge from '$lib/components/app/status-badge.svelte';
	import AsyncState from '$lib/components/app/async-state.svelte';
	import EmptyState from '$lib/components/app/empty-state.svelte';

	import { Button } from '$lib/components/ui/button/index.js';
	import { Input } from '$lib/components/ui/input/index.js';
	import { Label } from '$lib/components/ui/label/index.js';
	import { Badge } from '$lib/components/ui/badge/index.js';
	import { Separator } from '$lib/components/ui/separator/index.js';
	import { Textarea } from '$lib/components/ui/textarea/index.js';

	let skills = $state([]);
	let loading = $state(true);
	let error = $state('');
	let selected = $state(null);
	let detailLoading = $state(false);
	let loaded = $state(false);

	let filter = $state('');
	let sourceFilter = $state('');

	let editing = $state(false);
	let draftBody = $state('');
	let draftDescription = $state('');
	let draftTags = $state('');
	let draftTools = $state('');
	let draftNote = $state('');
	let saving = $state(false);

	let creating = $state(false);
	let newSlug = $state('');
	let newDescription = $state('');

	const filtered = $derived(
		skills.filter((row) => {
			if (sourceFilter && row.source !== sourceFilter) return false;
			if (!filter.trim()) return true;
			const needle = filter.trim().toLowerCase();
			return (
				row.slug.toLowerCase().includes(needle) ||
				(row.name || '').toLowerCase().includes(needle) ||
				(row.description || '').toLowerCase().includes(needle) ||
				(row.tags || []).some((t) => t.toLowerCase().includes(needle))
			);
		})
	);

	const enabledCount = $derived(skills.filter((s) => s.enabled).length);
	const preflight = $derived(selected?.preflight ?? null);

	function toneForSource(source) {
		if (source === 'builtin') return 'info';
		if (source === 'marketplace') return 'warn';
		return 'muted';
	}

	function toneForPreflight(p) {
		if (!p) return 'muted';
		return p.ok ? 'gain' : 'warn';
	}

	async function load() {
		error = '';
		try {
			const [body, refreshed] = await Promise.all([
				api.skills.list(),
				api.skills.refresh().catch(() => null)
			]);
			if (refreshed) {
				const again = await api.skills.list();
				skills = again.skills || [];
			} else {
				skills = body.skills || [];
			}
			if (!selected && skills.length) {
				await open(skills[0].slug);
			} else if (selected) {
				await open(selected.slug, { quiet: true });
			}
			loaded = true;
		} catch (e) {
			error = e?.message || String(e);
		} finally {
			loading = false;
		}
	}

	async function open(slug, { quiet = false } = {}) {
		detailLoading = !quiet;
		editing = false;
		try {
			const [doc, versions] = await Promise.all([
				api.skills.get(slug),
				api.skills.versions(slug).catch(() => ({ versions: [] }))
			]);
			selected = { ...doc, versions: versions?.versions || [] };
		} catch (e) {
			toast.error(e?.message || 'Could not read that skill');
		} finally {
			detailLoading = false;
		}
	}

	function startEdit() {
		if (!selected) return;
		draftBody = selected.body || '';
		draftDescription = selected.frontmatter?.description || '';
		draftTags = (selected.frontmatter?.tags || []).join(', ');
		draftTools = (selected.frontmatter?.allowed_tools || []).join(', ');
		draftNote = '';
		editing = true;
	}

	function splitList(value) {
		return value
			.split(',')
			.map((v) => v.trim())
			.filter(Boolean);
	}

	async function save() {
		if (!selected) return;
		saving = true;
		try {
			const res = await api.skills.write(selected.slug, {
				body: draftBody,
				description: draftDescription,
				tags: splitList(draftTags),
				allowed_tools: splitList(draftTools),
				note: draftNote || 'edited from the Skills page'
			});
			if (res.ok === false) throw new Error(res.error || 'Save failed');
			toast.success(`Saved ${selected.slug}`);
			editing = false;
			await open(selected.slug);
			await load();
		} catch (e) {
			toast.error(e?.message || 'Could not save');
		} finally {
			saving = false;
		}
	}

	async function toggle(row) {
		try {
			const res = row.enabled
				? await api.skills.disable(row.slug)
				: await api.skills.enable(row.slug);
			if (res.ok === false) throw new Error(res.error || 'Toggle failed');
			toast.success(`${row.slug} ${row.enabled ? 'disabled' : 'enabled'}`);
			await load();
		} catch (e) {
			toast.error(e?.message || 'Could not toggle');
		}
	}

	async function rollback(version) {
		if (!selected) return;
		try {
			const res = await api.skills.rollback(selected.slug, version);
			if (res.ok === false) throw new Error(res.error || 'Rollback failed');
			toast.success(`Rolled back to v${version}`);
			await open(selected.slug);
			await load();
		} catch (e) {
			toast.error(e?.message || 'Could not roll back');
		}
	}

	async function create() {
		const slug = newSlug.trim().toLowerCase();
		if (!slug) return;
		try {
			const text = `---\nname: ${slug}\ndescription: ${newDescription || 'Describe when to use this procedure.'}\nversion: 1\nmodel: main\ndiscoverable: true\n---\n\n# ${slug}\n\n1. Say what to do first.\n2. Then what to check.\n\n## Rules\n\n- Never report a number a tool did not return.\n`;
			const res = await api.skills.write(slug, { text });
			if (res.ok === false) throw new Error(res.error || 'Create failed');
			creating = false;
			newSlug = '';
			newDescription = '';
			toast.success(`Created ${slug}`);
			await load();
			await open(slug);
		} catch (e) {
			toast.error(e?.message || 'Could not create');
		}
	}

	async function remove() {
		if (!selected) return;
		try {
			const res = await api.skills.remove(selected.slug);
			if (res.ok === false) throw new Error(res.error || 'Delete failed');
			toast.success('Moved to .trash (recoverable)');
			selected = null;
			await load();
		} catch (e) {
			toast.error(e?.message || 'Could not delete');
		}
	}

	onMount(load);
</script>

<PageHeader
	title="Skills"
	description="Procedures the agent can load on demand. Only the one-line description costs prompt tokens; the procedure is read when it is activated."
>
	{#snippet actions()}
		<Button variant="outline" onclick={() => (creating = !creating)}>New skill</Button>
		<Button variant="outline" onclick={load} disabled={loading}>Refresh</Button>
	{/snippet}
</PageHeader>

{#if creating}
	<SectionCard title="New skill" description="Creates a SKILL.md in your writable skills root." class="mb-4">
		<div class="grid gap-3 sm:grid-cols-[minmax(0,14rem)_minmax(0,1fr)_auto] sm:items-end">
			<div class="grid gap-1.5">
				<Label for="new-slug">Slug</Label>
				<Input id="new-slug" bind:value={newSlug} placeholder="triage-gap-report" />
			</div>
			<div class="grid gap-1.5">
				<Label for="new-desc">When to use it</Label>
				<Input id="new-desc" bind:value={newDescription} placeholder="Diagnose a data gap report." />
			</div>
			<Button onclick={create} disabled={!newSlug.trim()}>Create</Button>
		</div>
	</SectionCard>
{/if}

{#if loading}
	<AsyncState loading={true} error="" emptyWhen={false}>
		<div class="h-40"></div>
	</AsyncState>
{:else if error}
	<AsyncState loading={false} {error} emptyWhen={false} retry={load}>
		<div></div>
	</AsyncState>
{:else}
	<div class="grid gap-4 lg:grid-cols-[minmax(0,22rem)_minmax(0,1fr)]">
		<SectionCard title={`Library (${enabledCount}/${skills.length} enabled)`} flush>
			<div class="space-y-3 border-b border-border p-3">
				<Input bind:value={filter} placeholder="Filter by name, tag or text" />
				<div class="flex flex-wrap gap-1.5">
					{#each ['', 'builtin', 'local', 'marketplace'] as option (option)}
						<Button
							size="sm"
							variant={sourceFilter === option ? 'secondary' : 'ghost'}
							onclick={() => (sourceFilter = option)}
						>
							{option || 'All'}
						</Button>
					{/each}
				</div>
			</div>
			{#if filtered.length === 0}
				<div class="p-4">
					<EmptyState
						title="No skills match"
						description="Clear the filter, or create a skill to describe a procedure you repeat."
					/>
				</div>
			{:else}
				<ul class="divide-y divide-border">
					{#each filtered as row (row.slug)}
						<li>
							<button
								type="button"
								onclick={() => open(row.slug)}
								class={cn(
									'w-full px-3 py-2.5 text-left transition-colors hover:bg-muted/60',
									selected?.slug === row.slug && 'bg-muted/70'
								)}
							>
								<div class="flex items-center justify-between gap-2">
									<span class="truncate text-sm font-medium">{row.slug}</span>
									<StatusBadge tone={row.enabled ? 'gain' : 'muted'}>
										{row.enabled ? 'enabled' : 'disabled'}
									</StatusBadge>
								</div>
								<p class="mt-0.5 line-clamp-2 text-xs text-muted-foreground">{row.description}</p>
								<div class="mt-1.5 flex flex-wrap items-center gap-1.5">
									<StatusBadge tone={toneForSource(row.source)}>{row.source}</StatusBadge>
									{#each (row.tags || []).slice(0, 3) as tag (tag)}
										<Badge variant="outline" class="text-[10px]">{tag}</Badge>
									{/each}
									<span class="text-[10px] text-muted-foreground">v{row.version}</span>
								</div>
							</button>
						</li>
					{/each}
				</ul>
			{/if}
		</SectionCard>

		{#if detailLoading}
			<SectionCard title="Loading…"><div class="h-40"></div></SectionCard>
		{:else if !selected}
			<SectionCard title="Select a skill">
				<EmptyState
					title="Nothing selected"
					description="Pick a procedure on the left to read, edit or version it."
				/>
			</SectionCard>
		{:else}
			<SectionCard title={selected.slug} description={selected.frontmatter?.description || ''}>
				{#snippet actions()}
					<div class="flex flex-wrap items-center gap-1.5">
						<StatusBadge tone={toneForSource(selected.source)}>{selected.source}</StatusBadge>
						{#if selected.shadowed}
							<StatusBadge tone="warn">shadows builtin</StatusBadge>
						{/if}
						<StatusBadge tone={toneForPreflight(preflight)}>
							{preflight?.ok ? 'preflight ok' : 'requirements missing'}
						</StatusBadge>
						<Button size="sm" variant="outline" onclick={startEdit}>Edit</Button>
						<Button size="sm" variant="outline" onclick={() => toggle(selected)}>
							{selected.enabled ? 'Disable' : 'Enable'}
						</Button>
						{#if selected.source !== 'builtin'}
							<Button size="sm" variant="ghost" onclick={remove}>Delete</Button>
						{/if}
					</div>
				{/snippet}

				{#if selected.error}
					<div class="rounded-md border border-loss/40 bg-loss/10 p-3 text-sm text-loss">
						{selected.error}
					</div>
				{:else}
					<div class="space-y-4">
						<div class="flex flex-wrap items-center gap-2 text-xs text-muted-foreground">
							<span>version {selected.version}</span>
							<span>·</span>
							<span>{selected.frontmatter?.model || 'main'} model</span>
							<span>·</span>
							<span>{selected.path}</span>
						</div>

						{#if !preflight?.ok}
							<div class="rounded-md border border-warn/40 bg-warn/10 p-3 text-sm">
								<p class="font-medium">This skill cannot be activated yet.</p>
								<ul class="mt-1 list-inside list-disc text-muted-foreground">
									{#each Object.entries(preflight?.missing || {}) as [kind, values] (kind)}
										<li>{kind}: {values.join(', ')}</li>
									{/each}
								</ul>
							</div>
						{/if}

						{#if editing}
							<div class="space-y-3">
								<div class="grid gap-1.5">
									<Label for="skill-desc">Description (the only line in every prompt)</Label>
									<Input id="skill-desc" bind:value={draftDescription} />
								</div>
								<div class="grid gap-3 sm:grid-cols-2">
									<div class="grid gap-1.5">
										<Label for="skill-tags">Tags (comma separated)</Label>
										<Input id="skill-tags" bind:value={draftTags} />
									</div>
									<div class="grid gap-1.5">
										<Label for="skill-tools">Allowed tools (empty = no narrowing)</Label>
										<Input id="skill-tools" bind:value={draftTools} placeholder="list_runs, diagnose_run" />
									</div>
								</div>
								<div class="grid gap-1.5">
									<Label for="skill-body">Procedure</Label>
									<Textarea
										id="skill-body"
										bind:value={draftBody}
										rows={18}
										class="font-mono text-xs leading-relaxed"
									/>
								</div>
								<div class="grid gap-1.5">
									<Label for="skill-note">Change note (stored with the version)</Label>
									<Input id="skill-note" bind:value={draftNote} placeholder="what changed and why" />
								</div>
								<div class="flex items-center gap-2">
									<Button onclick={save} disabled={saving}>{saving ? 'Saving…' : 'Save new version'}</Button>
									<Button variant="ghost" onclick={() => (editing = false)}>Cancel</Button>
								</div>
							</div>
						{:else}
							<div>
								<div class="mb-2 flex flex-wrap items-center gap-2">
									{#each selected.frontmatter?.tags || [] as tag (tag)}
										<Badge variant="outline">{tag}</Badge>
									{/each}
									{#if selected.frontmatter?.schedule}
										<Badge variant="outline">schedule {selected.frontmatter.schedule}</Badge>
									{/if}
								</div>
								{#if (selected.frontmatter?.allowed_tools || []).length}
									<p class="mb-2 text-xs text-muted-foreground">
										Narrows the tool list while active:
										<span class="font-mono">{(selected.frontmatter.allowed_tools || []).join(', ')}</span>
									</p>
								{/if}
								<pre
									class="max-h-[28rem] overflow-auto rounded-md border border-border bg-muted/40 p-3 font-mono text-xs leading-relaxed whitespace-pre-wrap">{selected.body}</pre>
							</div>
						{/if}

						{#if (selected.files || []).length}
							<Separator />
							<div>
								<p class="mb-1.5 text-sm font-medium">Bundled files</p>
								<div class="flex flex-wrap gap-1.5">
									{#each selected.files as file (file.name)}
										<Badge variant="outline">{file.name} · {file.bytes} B</Badge>
									{/each}
								</div>
							</div>
						{/if}

						{#if selected.versions?.length}
							<Separator />
							<div>
								<p class="mb-1.5 text-sm font-medium">Versions</p>
								<ul class="divide-y divide-border text-sm">
									{#each selected.versions as v (v.version)}
										<li class="flex items-center justify-between gap-3 py-1.5">
											<span>
												<span class="font-mono">v{v.version}</span>
												<span class="ml-2 text-muted-foreground">{v.change_note || 'no note'}</span>
											</span>
											<span class="flex items-center gap-2">
												<span class="text-xs text-muted-foreground">{v.author}</span>
												<Button size="sm" variant="ghost" onclick={() => rollback(v.version)}>
													Restore
												</Button>
											</span>
										</li>
									{/each}
								</ul>
							</div>
						{/if}
					</div>
				{/if}
			</SectionCard>
		{/if}
	</div>
{/if}
