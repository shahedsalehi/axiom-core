<script>
	/**
	 * Backup & restore.
	 *
	 * Two endpoints are called the same way they always were (`/api/backup/manifest`,
	 * `/api/backup/download`, `/api/backup/restore`) — this is a restyle. The
	 * destructive restore still cannot be fired until the acknowledgement checkbox
	 * is ticked, exactly as before.
	 */
	import { onMount } from 'svelte';
	import PageHeader from '$lib/components/app/page-header.svelte';
	import SectionCard from '$lib/components/app/section-card.svelte';
	import StatCard from '$lib/components/app/stat-card.svelte';
	import AsyncState from '$lib/components/app/async-state.svelte';
	import { Button } from '$lib/components/ui/button/index.js';
	import { Input } from '$lib/components/ui/input/index.js';
	import { Label } from '$lib/components/ui/label/index.js';
	import { Checkbox } from '$lib/components/ui/checkbox/index.js';
	import {
		Table,
		TableBody,
		TableCell,
		TableHead,
		TableHeader,
		TableRow
	} from '$lib/components/ui/table/index.js';
	import { toast } from 'svelte-sonner';
	import LoaderCircleIcon from '@lucide/svelte/icons/loader-circle';
	import DownloadIcon from '@lucide/svelte/icons/download';
	import UploadIcon from '@lucide/svelte/icons/upload';

	let manifest = $state(null);
	let loading = $state(true);
	let error = $state('');
	let restoreFile = $state(null);
	let confirm = $state(false);
	let restoring = $state(false);
	let result = $state(null);
	let restoreError = $state('');
	let lastBackup = $state(null);

	function formatBytes(n) {
		if (n == null) return '—';
		if (n < 1024) return n + ' B';
		if (n < 1024 * 1024) return (n / 1024).toFixed(1) + ' KB';
		if (n < 1024 * 1024 * 1024) return (n / (1024 * 1024)).toFixed(1) + ' MB';
		return (n / (1024 * 1024 * 1024)).toFixed(2) + ' GB';
	}

	async function load() {
		loading = true;
		error = '';
		try {
			const res = await fetch('/api/backup/manifest');
			if (!res.ok) throw new Error('Failed to load manifest: ' + res.status);
			manifest = await res.json();
		} catch (e) {
			error = e.message;
		} finally {
			loading = false;
		}
	}

	onMount(() => {
		try {
			const stored = localStorage.getItem('axiom-last-backup');
			if (stored) lastBackup = JSON.parse(stored);
		} catch {}
		load();
	});

	function doBackup() {
		const now = new Date();
		const pad = (n) => String(n).padStart(2, '0');
		const stamp = `${now.getFullYear()}${pad(now.getMonth() + 1)}${pad(now.getDate())}-${pad(now.getHours())}${pad(now.getMinutes())}`;
		const filename = `axiom-backup-${stamp}.tar.gz`;
		try {
			localStorage.setItem('axiom-last-backup', JSON.stringify({ at: new Date().toISOString(), filename }));
			lastBackup = JSON.parse(localStorage.getItem('axiom-last-backup'));
		} catch {}
		window.location = '/api/backup/download?filename=' + encodeURIComponent(filename);
	}

	async function doRestore() {
		restoreError = '';
		result = null;
		if (!restoreFile) {
			restoreError = 'Choose a .tar.gz file first.';
			return;
		}
		if (!confirm) {
			restoreError = 'Please confirm that you understand this overwrites current state.';
			return;
		}
		restoring = true;
		try {
			const fd = new FormData();
			fd.append('file', restoreFile);
			const res = await fetch('/api/backup/restore', { method: 'POST', body: fd });
			const body = await res.json().catch(() => ({}));
			if (!res.ok) {
				throw new Error(body.detail || body.error || `Restore failed (${res.status})`);
			}
			result = body;
			toast.success(`Restored ${body.restored_files} files, skipped ${body.skipped}.`);
		} catch (e) {
			restoreError = e.message;
			toast.error(e.message || 'Restore failed.');
		} finally {
			restoring = false;
		}
	}
</script>

<svelte:head>
	<title>Backup &amp; restore — Axiom Research Desk</title>
</svelte:head>


<PageHeader
	title="Backup & Restore"
	description="Back up the full runtime state (data_cache, data, all settings and caches) into a single archive, or restore an archive on this machine. The archive covers everything under backend/data_cache and backend/data."
/>

<AsyncState {loading} {error} emptyWhen={false} retry={load} rows={3}>
	<div class="max-w-3xl space-y-6">
		<div class="grid gap-4 sm:grid-cols-3">
			<StatCard
				label="Total files"
				value={manifest?.grand_total_files ?? '—'}
				sub="in the archive"
			/>
			<StatCard
				label="Total size"
				value={formatBytes(manifest?.grand_total_bytes)}
				sub="uncompressed"
			/>
			<StatCard
				label="Roots"
				value={manifest?.roots?.length ?? '—'}
				sub="archived trees"
			/>
		</div>

		<SectionCard
			title="What would be backed up"
			description="Every runtime-state tree, with its file count and size."
			flush
		>
			{#if manifest}
				<Table>
					<TableHeader>
						<TableRow>
							<TableHead>Root</TableHead>
							<TableHead class="text-right">Files</TableHead>
							<TableHead class="text-right">Size</TableHead>
						</TableRow>
					</TableHeader>
					<TableBody>
						<!-- Keyed by PATH, not name. Two roots are legitimately both called
						     `data_cache` (backend/data_cache and the repo-root data_cache), and a
						     keyed each block throws `each_key_duplicate` on the second — which
						     aborts the render, so the page stuck on its loading skeleton. `path`
						     is unique and reads better in the table anyway. -->
						{#each manifest.roots as r (r.path)}
							<TableRow>
								<TableCell class="font-mono text-xs">{r.path || r.name}</TableCell>
								<TableCell class="tnum text-right">{r.file_count}</TableCell>
								<TableCell class="tnum text-right">{formatBytes(r.total_bytes)}</TableCell>
							</TableRow>
						{/each}
						<TableRow class="bg-muted/40">
							<TableCell class="font-semibold">Total</TableCell>
							<TableCell class="tnum text-right font-semibold">{manifest.grand_total_files}</TableCell>
							<TableCell class="tnum text-right font-semibold">{formatBytes(manifest.grand_total_bytes)}</TableCell>
						</TableRow>
					</TableBody>
				</Table>
			{:else}
				<p class="p-4 text-sm text-muted-foreground">No manifest data available.</p>
			{/if}
		</SectionCard>

		{#if lastBackup}
			<p class="text-xs text-muted-foreground">
				Last backup: <span class="font-mono">{lastBackup.filename}</span> —
				{new Date(lastBackup.at).toLocaleString()}
			</p>
		{/if}

		<SectionCard title="Download backup">
			<div class="space-y-3">
				<p class="text-xs text-muted-foreground">
					Downloads a <code class="font-mono">.tar.gz</code> containing
					<code class="font-mono">data_cache/</code>, <code class="font-mono">data/</code> and a
					<code class="font-mono">_manifest.json</code> at the archive root. Use this file to restore
					on another machine where you have cloned the repo.
				</p>
				<Button onclick={doBackup}>
					<DownloadIcon aria-hidden="true" />
					Download backup (.tar.gz)
				</Button>
			</div>
		</SectionCard>

		<SectionCard
			title="Restore from archive"
			description="Overwrites current state on THIS machine."
		>
			<div class="space-y-4">
				<p class="text-xs text-muted-foreground">
					Upload a backup <code class="font-mono">.tar.gz</code> previously downloaded from this page.
					Only entries under <code class="font-mono">data_cache/</code> and
					<code class="font-mono">data/</code> are extracted; everything else is skipped.
				</p>

				<div class="space-y-1.5">
					<Label for="restore-file">Archive file</Label>
					<Input
						id="restore-file"
						type="file"
						accept=".tar,.gz,.tar.gz,application/gzip"
						onchange={(e) => (restoreFile = e.target.files?.[0] || null)}
					/>
				</div>

				<div class="flex items-start gap-3 rounded-lg border bg-muted/40 p-3">
					<Checkbox id="restore-confirm" bind:checked={confirm} class="mt-0.5 shrink-0" />
					<Label for="restore-confirm" class="items-start leading-snug font-normal">
						I understand this overwrites current state on THIS machine
					</Label>
				</div>

				<Button onclick={doRestore} disabled={restoring || !restoreFile || !confirm}>
					{#if restoring}
						<LoaderCircleIcon class="animate-spin" aria-hidden="true" />
						Restoring…
					{:else}
						<UploadIcon aria-hidden="true" />
						Restore archive
					{/if}
				</Button>

				{#if restoreError}
					<p class="rounded-lg border border-destructive/40 bg-destructive/10 px-3 py-2 text-xs text-destructive" role="alert">
						{restoreError}
					</p>
				{/if}

				{#if result}
					<div class="rounded-lg border border-gain/40 bg-gain/10 px-3 py-2 text-xs text-gain" role="status">
						Restored <span class="tnum">{result.restored_files}</span> files, skipped
						<span class="tnum">{result.skipped}</span> files.
						{#if result.manifest}
							<div class="mt-1 text-muted-foreground">
								Archive: <span class="tnum">{result.manifest.file_count}</span> files ·
								{formatBytes(result.manifest.total_bytes)} — {result.manifest.created_at}
							</div>
						{/if}
					</div>
				{/if}
			</div>
		</SectionCard>
	</div>
</AsyncState>
