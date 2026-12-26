<script>
	/**
	 * Prompt Studio (feature #93).
	 *
	 * Every prompt this app sends: read it, edit it, compare it to the shipped
	 * version, preview it, try it against the real pipeline, publish it. Before
	 * this page the answer to "what did the morning brief actually say?" was
	 * "read the source", and changing it meant a code edit and a restart.
	 *
	 * Three ideas the page is built around:
	 *   1. Version 0 is the shipped prompt and is never lost — "reset" is always
	 *      one click, so experimenting is safe.
	 *   2. Preview is free (it just renders). Test-run costs a real agent session,
	 *      so it is clearly a separate button and it does NOT activate the edit.
	 *   3. Everything states its version and hash, because that is what a published
	 *      report has to cite.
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
	import { Textarea } from '$lib/components/ui/textarea/index.js';
	import { ScrollArea } from '$lib/components/ui/scroll-area/index.js';
	import {
		Tabs,
		TabsContent,
		TabsList,
		TabsTrigger
	} from '$lib/components/ui/tabs/index.js';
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

	// --- list state ---------------------------------------------------------

	let templates = $state([]);
	let kinds = $state([]);
	let customized = $state([]);
	let error = $state('');
	let info = $state('');
	let loaded = $state(false);
	let kindFilter = $state('all');
	let search = $state('');

	// confirm() → AlertDialog. The browser can suppress a native confirm, which
	// would make "reset" or "load this version" silently do nothing.
	let confirmState = $state(null);
	let confirmResolve = null;

	function confirmAction(opts) {
		if (confirmResolve) confirmResolve(false);
		return new Promise((resolve) => {
			confirmResolve = resolve;
			confirmState = opts;
		});
	}

	function answerConfirm(value) {
		const r = confirmResolve;
		confirmResolve = null;
		confirmState = null;
		if (r) r(value);
	}

	function onConfirmOpenChange(open) {
		if (!open) answerConfirm(false);
	}

	// --- selection ----------------------------------------------------------

	let selectedId = $state(null);
	let detail = $state(null);
	let loadingDetail = $state(false);

	// --- editing ------------------------------------------------------------

	let draft = $state('');
	let changeNote = $state('');
	let publishing = $state(false);
	let previewText = $state('');
	let previewMissing = $state([]);
	let previewChars = $state(0);
	let previewing = $state(false);
	let testing = $state(false);
	let diff = $state(null);
	let diffLoading = $state(false);
	let rightTab = $state('preview');

	const SAMPLE_VARS = {
		max_rounds: '16',
		today: new Date().toISOString().slice(0, 10),
		learnings_block: '',
		tools: '- backtest(symbol*, strategy*) — run a backtest',
		symbols: 'BTC-USD, ETH-USD, SOL-USD',
		snapshot: '### Indices\nSPY 684.20 +0.41% | QQQ 612.55 +0.66% | ^VIX 14.90 −3.2%'
	};

	function varsFor(t) {
		const out = {};
		for (const v of t?.variables || []) out[v] = SAMPLE_VARS[v] ?? '';
		return out;
	}

	onMount(async () => {
		await load();
		// Deep link from the Audit inspector: /prompts?template=critic.system
		const tid = new URLSearchParams(location.search).get('template');
		if (tid) await select(tid);
	});

	async function load() {
		error = '';
		try {
			const r = await api.prompts.list();
			templates = r.templates || [];
			kinds = r.kinds || [];
			customized = r.customized || [];
			if (!selectedId && templates.length) await select(templates[0].id);
		} catch (e) {
			error = e.message;
		} finally {
			loaded = true;
		}
	}

	function filtered() {
		return templates.filter((t) => {
			if (kindFilter !== 'all' && t.kind !== kindFilter) return false;
			if (search.trim()) {
				const q = search.trim().toLowerCase();
				if (!t.id.toLowerCase().includes(q) && !t.label.toLowerCase().includes(q)) return false;
			}
			return true;
		});
	}

	const KINDS = [
		{ key: 'all', label: 'All' },
		{ key: 'system', label: 'System' },
		{ key: 'brief', label: 'Briefs' },
		{ key: 'critic', label: 'Critic' },
		{ key: 'debate', label: 'Debate' },
		{ key: 'risk', label: 'Risk' },
		{ key: 'panel', label: 'Panel' },
		{ key: 'planner', label: 'Planner' },
		{ key: 'extract', label: 'Extract' }
	];

	// --- selection & editing ------------------------------------------------

	async function select(id) {
		selectedId = id;
		detail = null;
		diff = null;
		previewText = '';
		previewMissing = [];
		changeNote = '';
		rightTab = 'preview';
		loadingDetail = true;
		try {
			detail = await api.prompts.get(id);
			draft = detail.active?.body ?? '';
		} catch (e) {
			error = e.message;
		} finally {
			loadingDetail = false;
		}
	}

	const dirty = $derived(!!detail && draft !== (detail.active?.body ?? ''));

	async function preview() {
		if (!detail) return;
		previewing = true;
		error = '';
		try {
			const r = await api.prompts.preview(detail.id, {
				body: draft,
				vars: varsFor(detail)
			});
			previewText = r.text;
			previewMissing = r.missing || [];
			previewChars = r.chars;
		} catch (e) {
			error = e.message;
		} finally {
			previewing = false;
		}
	}

	async function publish() {
		if (!detail || !draft.trim()) return;
		publishing = true;
		error = '';
		try {
			const r = await api.prompts.publish(detail.id, {
				body: draft,
				change_note: changeNote
			});
			toast.success(`Published ${detail.id} v${r.version} — now the active prompt.`);
			info = `Published v${r.version} (sha ${r.sha.slice(0, 8)}). The next run uses it.`;
			changeNote = '';
			await select(detail.id);
			await load();
		} catch (e) {
			error = e.message;
		} finally {
			publishing = false;
		}
	}

	async function testRun() {
		if (!detail) return;
		testing = true;
		error = '';
		info = '';
		try {
			const r = await api.prompts.testRun(detail.id, {
				body: dirty ? draft : undefined
			});
			info =
				`Test ran as v${r.tested_version} (session ${r.session_id}) — status ${r.status}. ` +
				`It was NOT activated: the desk is still on v${r.active_version}.`;
			toast.success('Test run finished. Open the session to read it.');
			await select(detail.id);
			await load();
		} catch (e) {
			error = e.message;
		} finally {
			testing = false;
		}
	}

	async function activate(version) {
		if (!detail) return;
		try {
			await api.prompts.activate(detail.id, version);
			toast.success(`Now using v${version}.`);
			await select(detail.id);
			await load();
		} catch (e) {
			error = e.message;
		}
	}

	async function reset() {
		if (!detail) return;
		const ok = await confirmAction({
			title: 'Reset prompt',
			description: `Point ${detail.id} back at the shipped version? Published versions stay in the history.`,
			confirmLabel: 'Reset'
		});
		if (!ok) return;
		try {
			await api.prompts.reset(detail.id);
			toast.success('Reset to the shipped prompt.');
			await select(detail.id);
			await load();
		} catch (e) {
			error = e.message;
		}
	}

	async function loadDiff(a, b) {
		if (!detail) return;
		diffLoading = true;
		try {
			diff = await api.prompts.diff(detail.id, a, b);
			rightTab = 'diff';
		} catch (e) {
			error = e.message;
		} finally {
			diffLoading = false;
		}
	}

	async function loadVersion(v) {
		if (!detail) return;
		if (dirty) {
			const ok = await confirmAction({
				title: 'Discard edit',
				description: 'Discard your unsaved edit and load that version into the editor?',
				confirmLabel: 'Discard and load',
				destructive: true
			});
			if (!ok) return;
		}
		const body =
			v === 0
				? detail.builtin?.body
				: detail.versions.find((x) => x.version === v)?.body;
		if (body == null) {
			// the history endpoint carries metadata only; fetch the body
			api.prompts
				.version(detail.id, v)
				.then((r) => (draft = r.body))
				.catch((e) => (error = e.message));
			return;
		}
		draft = body;
	}

	async function copyExport() {
		try {
			const r = await api.prompts.export('json');
			await navigator.clipboard.writeText(JSON.stringify(r, null, 2));
			toast.success('Prompt bundle copied as JSON.');
		} catch (e) {
			error = e.message;
		}
	}

	function downloadMarkdown() {
		window.open('/api/prompts/export?format=markdown', '_blank');
	}

	function fmtTs(ts) {
		if (!ts) return 'shipped';
		return new Date(ts * 1000).toLocaleString(undefined, {
			month: 'short',
			day: 'numeric',
			hour: '2-digit',
			minute: '2-digit'
		});
	}
</script>

<PageHeader
	title="Prompt Studio"
	description="Every prompt Axiom sends to a model — read it, edit it, compare versions, preview it, try it, publish it. Version 0 is the shipped prompt and can always be restored."
>
	{#snippet actions()}
		<Button variant="outline" size="sm" onclick={copyExport}>Copy bundle JSON</Button>
		<Button variant="outline" size="sm" onclick={downloadMarkdown}>Export .md</Button>
		<Button variant="outline" size="sm" onclick={load}>↻ Refresh</Button>
	{/snippet}
</PageHeader>

{#if error}
	<div class="mb-6 rounded-lg border border-destructive/40 bg-destructive/5 px-4 py-3 text-sm text-destructive">
		{error}
	</div>
{/if}
{#if info}
	<div class="mb-6 rounded-lg border border-info/40 bg-info/5 px-4 py-3 text-sm text-info">{info}</div>
{/if}

<AsyncState loading={!loaded} {error} retry={load}>
	<div class="grid items-start gap-4 xl:grid-cols-[330px_minmax(0,1fr)]">
		<!-- ============================ THE LIST ============================ -->
		<SectionCard title="Prompts" description="{templates.length} total · {customized.length} edited" flush>
			<div class="space-y-2 border-b border-border px-4 py-3">
				<Input placeholder="Search…" bind:value={search} aria-label="Search prompts" />
				<div class="flex flex-wrap gap-1">
					{#each KINDS as k (k.key)}
						<button
							type="button"
							class={cn(
								'rounded-md border px-2 py-0.5 text-[11px] font-medium transition-colors',
								kindFilter === k.key
									? 'border-primary bg-primary text-primary-foreground'
									: 'border-border text-muted-foreground hover:bg-accent'
							)}
							aria-pressed={kindFilter === k.key}
							onclick={() => (kindFilter = k.key)}
						>
							{k.label}
						</button>
					{/each}
				</div>
			</div>
			<ScrollArea class="max-h-[42rem]">
				<div class="flex flex-col">
					{#each filtered() as t (t.id)}
						<button
							type="button"
							class={cn(
								'border-b border-border px-4 py-2.5 text-left transition-colors last:border-0',
								selectedId === t.id ? 'bg-accent' : 'hover:bg-accent/50'
							)}
							onclick={() => select(t.id)}
						>
							<div class="flex items-center gap-2">
								<span class="min-w-0 flex-1 truncate text-[13px] font-medium">{t.label}</span>
								{#if t.customized}
									<StatusBadge tone="info">v{t.active_version}</StatusBadge>
								{:else}
									<StatusBadge tone="muted">shipped</StatusBadge>
								{/if}
							</div>
							<div class="tnum mt-0.5 text-[11px] text-muted-foreground">{t.id}</div>
						</button>
					{:else}
						<EmptyState title="No prompts match" description="Clear the search or pick another kind." />
					{/each}
				</div>
			</ScrollArea>
		</SectionCard>

		<!-- ============================ THE EDITOR ========================== -->
		{#if loadingDetail}
			<p class="text-sm text-muted-foreground" aria-busy="true">Loading prompt…</p>
		{:else if detail}
			<div class="min-w-0 space-y-4">
				<SectionCard title={detail.label} description={detail.id}>
					{#snippet actions()}
						<StatusBadge tone={detail.customized ? 'info' : 'muted'}>
							{detail.customized ? `using v${detail.active.version}` : 'shipped prompt'}
						</StatusBadge>
					{/snippet}
					<p class="px-4 pt-3 text-xs leading-relaxed text-muted-foreground">{detail.description}</p>

					{#if detail.no_longer_shipped}
						<div class="mx-4 mt-3 rounded-md border border-warn/35 bg-warn/10 px-3 py-2 text-xs text-warn">
							This prompt is no longer shipped by the app — the row is left over from an
							earlier version. It is shown so it can be cleaned up rather than silently
							lingering.
						</div>
					{/if}

					{#if (detail.variables || []).length}
						<div class="flex flex-wrap items-center gap-1.5 px-4 pt-3">
							<span class="text-[11px] uppercase tracking-wider text-muted-foreground">placeholders</span>
							{#each detail.variables as v (v)}<StatusBadge tone="muted">{`{${v}}`}</StatusBadge>{/each}
						</div>
					{:else}
						<p class="px-4 pt-3 text-[11px] text-muted-foreground">
							No placeholders — this prompt is sent verbatim.
						</p>
					{/if}

					<div class="grid gap-4 p-4 lg:grid-cols-2">
						<!-- editor -->
						<div class="min-w-0">
							<div class="mb-1.5 flex items-center justify-between gap-2">
								<Label for="prompt-draft">
									{dirty ? 'Your edit (unsaved)' : `Active body (v${detail.active.version})`}
								</Label>
								{#if dirty}
									<StatusBadge tone="warn">unsaved</StatusBadge>
								{/if}
							</div>
							<Textarea
								id="prompt-draft"
								class="min-h-[26rem] font-mono text-xs"
								bind:value={draft}
								spellcheck="false"
							/>
							<div class="mt-2 flex flex-wrap items-center gap-2">
								<Button size="sm" onclick={preview} disabled={previewing}>
									{previewing ? 'rendering…' : 'Preview'}
								</Button>
								<Button variant="outline" size="sm" onclick={testRun} disabled={testing}
									title="Runs one agent session on this body against the mock provider. It does NOT activate the edit.">
									{testing ? 'testing…' : 'Test-run'}
								</Button>
								<Button
									variant="outline"
									size="sm"
									onclick={() => loadDiff(detail.active.version, detail.versions[0]?.version ?? 0)}
									disabled={diffLoading || detail.versions.length < 2}
								>
									Diff vs active
								</Button>
								<Button
									variant="outline"
									size="sm"
									onclick={() => loadDiff(0, detail.active.version)}
									disabled={diffLoading || detail.active.version === 0}
								>
									Diff vs shipped
								</Button>
							</div>

							<div class="mt-3 grid gap-2">
								<Label for="prompt-note">
									Change note
									<span class="font-normal text-muted-foreground">(recorded with the version)</span>
								</Label>
								<Input id="prompt-note" bind:value={changeNote}
									placeholder="e.g. stop asking for 8 news searches" />
								<div class="flex flex-wrap items-center gap-2">
									<Button size="sm" onclick={publish} disabled={publishing || !draft.trim()}>
										{publishing ? 'publishing…' : 'Publish as new version'}
									</Button>
									{#if dirty}
										<Button variant="ghost" size="sm" onclick={() => (draft = detail.active.body)}>
											Discard edit
										</Button>
									{/if}
									{#if detail.customized}
										<Button variant="outline" size="sm" onclick={reset}>Reset to shipped</Button>
									{/if}
								</div>
								<p class="text-[11px] leading-relaxed text-muted-foreground">
									Publishing stores the body <b>verbatim</b> and makes it active. Publishing
									never overwrites anything: the previous version stays in the history, and the
									shipped prompt is always version 0.
								</p>
							</div>
						</div>

						<!-- preview / diff -->
						<div class="min-w-0">
							<Tabs bind:value={rightTab}>
								<TabsList>
									<TabsTrigger value="preview">Preview</TabsTrigger>
									<TabsTrigger value="diff">Diff</TabsTrigger>
									<TabsTrigger value="versions">History</TabsTrigger>
								</TabsList>

								<TabsContent value="preview" class="mt-3">
									{#if previewText}
										<div class="mb-2 flex flex-wrap items-center gap-2">
											<StatusBadge tone="muted">{previewChars} chars</StatusBadge>
											<span class="text-[11px] text-muted-foreground">
												rendered with sample values
											</span>
										</div>
										{#if previewMissing.length}
											<div class="mb-2 rounded-md border border-warn/35 bg-warn/10 px-3 py-2 text-xs text-warn">
												No value supplied for
												{#each previewMissing as m, i (m)}<code>{`{${m}}`}</code>{#if i < previewMissing.length - 1}, {/if}{/each}
												— it will be sent as an empty string.
											</div>
										{/if}
										<ScrollArea class="max-h-[26rem] rounded-md border border-border bg-muted/30">
											<pre class="p-3 text-[11px] whitespace-pre-wrap break-words">{previewText}</pre>
										</ScrollArea>
									{:else}
										<p class="text-xs text-muted-foreground">
											Press <b>Preview</b> to render this prompt with sample
											{detail.variables?.length ? 'placeholder values' : 'text'}. Nothing is
											published and no model is called.
										</p>
									{/if}
								</TabsContent>

								<TabsContent value="diff" class="mt-3">
									{#if diff}
										<div class="mb-2 flex flex-wrap items-center gap-2">
											<span class="tnum text-[11px] text-muted-foreground">
												v{diff.a} → v{diff.b}
											</span>
											{#if diff.identical}
												<StatusBadge tone="muted">identical</StatusBadge>
											{:else}
												<StatusBadge tone="gain">+{diff.added}</StatusBadge>
												<StatusBadge tone="loss">−{diff.removed}</StatusBadge>
											{/if}
										</div>
										<ScrollArea class="max-h-[26rem] rounded-md border border-border bg-muted/30">
											<pre class="p-3 text-[11px] whitespace-pre">{#each diff.unified as line (line)}<span
													class={cn(
														'block',
														line.startsWith('+') && !line.startsWith('+++') && 'text-gain',
														line.startsWith('-') && !line.startsWith('---') && 'text-loss',
														(line.startsWith('@@') || line.startsWith('+++') || line.startsWith('---')) &&
															'text-muted-foreground'
													)}>{line}</span>{/each}</pre>
										</ScrollArea>
									{:else}
										<p class="text-xs text-muted-foreground">
											Choose <b>Diff vs active</b> or <b>Diff vs shipped</b> to compare
											versions line by line.
										</p>
									{/if}
								</TabsContent>

								<TabsContent value="versions" class="mt-3">
									<div class="flex flex-col gap-1.5">
										{#each detail.versions as v (v.version)}
											<div
												class={cn(
													'flex flex-wrap items-center gap-2 rounded-md border px-3 py-2',
													v.version === detail.active.version
														? 'border-primary/40 bg-primary/5'
														: 'border-border'
												)}
											>
												<StatusBadge tone={v.builtin ? 'muted' : v.version === detail.active.version ? 'info' : 'muted'}>
													v{v.version}
												</StatusBadge>
												{#if v.version === detail.active.version}
													<span class="text-[11px] font-medium text-primary">active</span>
												{/if}
												<span class="tnum text-[11px] text-muted-foreground">{v.sha?.slice(0, 8)}</span>
												<span class="min-w-0 flex-1 truncate text-[11px] text-muted-foreground">
													{v.change_note || '—'}
												</span>
												<span class="tnum text-[11px] text-muted-foreground">{fmtTs(v.created_at)}</span>
												<div class="flex items-center gap-1">
													<Button variant="ghost" size="xs" onclick={() => loadVersion(v.version)}>
														Load into editor
													</Button>
													{#if v.version !== detail.active.version}
														<Button variant="outline" size="xs" onclick={() => activate(v.version)}>
															Activate
														</Button>
													{/if}
												</div>
											</div>
										{/each}
									</div>
									<p class="mt-3 text-[11px] leading-relaxed text-muted-foreground">
										Version <b>0</b> is the prompt shipped with the app. It is stored in code,
										never in the database, so it cannot be edited or lost — which is what makes
										"reset" always safe.
									</p>
								</TabsContent>
							</Tabs>
						</div>
					</div>

					<div class="flex flex-wrap items-center gap-2 border-t border-border px-4 py-3 text-[11px] text-muted-foreground">
						<span>active sha <code>{detail.active.sha?.slice(0, 12)}</code></span>
						{#if !detail.no_longer_shipped}
							<span>shipped sha <code>{detail.builtin.sha?.slice(0, 12)}</code></span>
						{/if}
						{#if detail.customized}
							<a
								class="text-primary hover:underline"
								href={`/audit?prompt=${detail.id}`}>see calls that used it →</a
							>
						{/if}
					</div>
				</SectionCard>
			</div>
		{:else}
			<EmptyState title="Pick a prompt" description="Choose one from the list to read and edit it." />
		{/if}
	</div>
</AsyncState>

<AlertDialog open={confirmState !== null} onOpenChange={onConfirmOpenChange}>
	<AlertDialogContent>
		<AlertDialogHeader>
			<AlertDialogTitle>{confirmState?.title || ''}</AlertDialogTitle>
			<AlertDialogDescription>{confirmState?.description || ''}</AlertDialogDescription>
		</AlertDialogHeader>
		<AlertDialogFooter>
			<AlertDialogCancel onclick={() => answerConfirm(false)}>Cancel</AlertDialogCancel>
			<AlertDialogAction
				variant={confirmState?.destructive ? 'destructive' : 'default'}
				onclick={() => answerConfirm(true)}
			>
				{confirmState?.confirmLabel || 'Confirm'}
			</AlertDialogAction>
		</AlertDialogFooter>
	</AlertDialogContent>
</AlertDialog>
