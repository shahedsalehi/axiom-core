<script>
	/**
	 * Users — admin user management.
	 *
	 * Destructive and modal flows go through the design system: create/edit is a
	 * `Dialog`, password reset is a `Dialog`, disable/enable and delete are
	 * `AlertDialog`s (they replaced the old `confirm()` calls), state chips are
	 * `StatusBadge`, and results are reported with `toast` from svelte-sonner.
	 *
	 * The api.* calls, validation rules, per-row draft state and error handling are
	 * unchanged from the pre-redesign version.
	 */
	import { onMount } from 'svelte';
	import { goto } from '$app/navigation';
	import { api } from '$lib/api';
	import { auth } from '$lib/auth.js';
	import PageHeader from '$lib/components/app/page-header.svelte';
	import SectionCard from '$lib/components/app/section-card.svelte';
	import StatCard from '$lib/components/app/stat-card.svelte';
	import StatusBadge from '$lib/components/app/status-badge.svelte';
	import AsyncState from '$lib/components/app/async-state.svelte';
	import SortHeader from '$lib/components/app/sort-header.svelte';
	import { byPath, sortRows } from '$lib/sort-rows.js';
	import EmptyState from '$lib/components/app/empty-state.svelte';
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
	import {
		Select,
		SelectContent,
		SelectItem,
		SelectTrigger,
		SelectValue
	} from '$lib/components/ui/select/index.js';
	import {
		Dialog,
		DialogContent,
		DialogDescription,
		DialogFooter,
		DialogHeader,
		DialogTitle
	} from '$lib/components/ui/dialog/index.js';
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
	import LoaderCircleIcon from '@lucide/svelte/icons/loader-circle';
	import UserPlusIcon from '@lucide/svelte/icons/user-plus';
	import ShieldOffIcon from '@lucide/svelte/icons/shield-off';
	import TrashIcon from '@lucide/svelte/icons/trash-2';
	import KeyRoundIcon from '@lucide/svelte/icons/key-round';

	const MIN_LENGTH = 8;
	const ROLES = [
		{ value: 'member', label: 'Member' },
		{ value: 'admin', label: 'Admin' }
	];

	let users = $state([]);
	let me = $state('');
	let loading = $state(true);
	let error = $state('');
	let forbidden = $state(false);

	// create form
	let showCreate = $state(false);
	let createUsername = $state('');
	let createDisplayName = $state('');
	let createPassword = $state('');
	let createConfirm = $state('');
	let createRole = $state('member');
	let createMustChange = $state(true);
	let creating = $state(false);
	let createError = $state('');

	// per-row inline state, keyed by user id
	let editName = $state({}); // id -> string (draft display name)
	let editRole = $state({}); // id -> string (draft role)
	let resetOpen = $state({}); // id -> bool
	let resetPassword = $state({}); // id -> string
	let resetConfirm = $state({}); // id -> string
	let resetMustChange = $state({}); // id -> bool

	// Sorting is presentation only: it reorders the accounts the API already returned.
	let sortKey = $state('none');
	let sortDirection = $state('desc');
	let rowBusy = $state({}); // id -> bool
	let rowError = $state({}); // id -> string

	// AlertDialog targets — the row awaiting confirmation.
	let toggleTarget = $state(null); // user object | null
	let deleteTarget = $state(null); // user object | null

	let authVal = $state({ enabled: false, authenticated: false, user: null, role: null });
	auth.subscribe((v) => (authVal = v));
	const SORT_FIELDS = {
		username: 'username',
		display_name: 'display_name',
		role: 'role',
		status: 'disabled',
		last_login: 'last_login_at',
		created: 'created_at'
	};

	const sortField = $derived(SORT_FIELDS[sortKey] ?? null);
	const sortedRows = $derived(
		sortField ? sortRows(users, byPath(sortField), { direction: sortDirection }) : users
	);

	function onSort(column, direction) {
		sortKey = column;
		sortDirection = direction;
	}

	const adminCount = $derived(users.filter((u) => u.role === 'admin' && !u.disabled).length);
	const pendingCount = $derived(users.filter((u) => u.must_change_password).length);
	const disabledCount = $derived(users.filter((u) => u.disabled).length);
	const isAdminViewer = $derived(authVal.role === 'admin');

	onMount(load);

	/**
	 * Ensure every row has an explicit boolean in the per-row state maps.
	 *
	 * `resetOpen` used to be a bare `{}`, so `bind:open={resetOpen[u.id]}` handed
	 * `undefined` to a prop whose declaration has a fallback
	 * (`open = $bindable(false)`) — a hard Svelte error (props_invalid_value) that
	 * aborted the whole page render, leaving a blank Users screen. Neither `?? false`
	 * nor a function-returned {get, set} pair is bindable ("can only bind to an
	 * Identifier or MemberExpression"), so the entry is materialised as a real
	 * boolean here and the binding stays a plain member expression.
	 */
	function seedRowState(list) {
		const open = { ...resetOpen };
		for (const u of list) {
			if (typeof open[u.id] !== 'boolean') open[u.id] = false;
		}
		resetOpen = open;
	}

	async function load() {
		loading = true;
		error = '';
		try {
			const body = await api.listUsers();
			users = body.users || [];
			seedRowState(users);
			me = body.me || '';
			forbidden = false;
		} catch (e) {
			if (e?.status === 403) {
				forbidden = true;
			} else if (e?.status !== 401) {
				error = e?.message || String(e);
			}
		} finally {
			loading = false;
		}
	}

	function isMe(u) {
		return !!me && u.id === me;
	}

	function clearRowError(id) {
		if (rowError[id] !== undefined) rowError = { ...rowError, [id]: '' };
	}

	function replaceUser(u) {
		if (!u?.id) return;
		users = users.map((row) => (row.id === u.id ? { ...row, ...u } : row));
	}

	// --- create ---------------------------------------------------------------

	function openCreate() {
		showCreate = true;
		createError = '';
	}

	function closeCreate() {
		showCreate = false;
		createError = '';
		createUsername = '';
		createDisplayName = '';
		createPassword = '';
		createConfirm = '';
		createRole = 'member';
		createMustChange = true;
	}

	async function submitCreate(e) {
		e.preventDefault();
		if (creating) return;
		createError = '';
		const username = createUsername.trim();
		if (!username) {
			createError = 'Username is required.';
			return;
		}
		if (createPassword.length < MIN_LENGTH) {
			createError = `The initial password must be at least ${MIN_LENGTH} characters.`;
			return;
		}
		if (createPassword !== createConfirm) {
			createError = 'The initial passwords do not match.';
			return;
		}
		creating = true;
		try {
			const body = await api.createUser({
				username,
				password: createPassword,
				display_name: createDisplayName.trim() || username,
				role: createRole,
				must_change_password: createMustChange
			});
			if (body?.user) {
				users = [...users, body.user];
				seedRowState(users);
			}
			else await load();
			toast.success(`Created ${username}.`);
			closeCreate();
		} catch (err) {
			createError = err?.message || 'Could not create the account.';
		} finally {
			creating = false;
		}
	}

	// --- update ---------------------------------------------------------------

	async function patchUser(u, patch, label) {
		if (rowBusy[u.id]) return;
		clearRowError(u.id);
		rowBusy = { ...rowBusy, [u.id]: true };
		try {
			const body = await api.updateUser(u.id, patch);
			if (body?.user) replaceUser(body.user);
			else await load();
			toast.success(`${u.username}: ${label}.`);
		} catch (err) {
			rowError = { ...rowError, [u.id]: err?.message || 'Update failed.' };
			toast.error(err?.message || `Could not update ${u.username}.`);
		} finally {
			rowBusy = { ...rowBusy, [u.id]: false };
		}
	}

	async function saveDisplayName(u) {
		const draft = (editName[u.id] ?? '').trim();
		if (draft === (u.display_name || '')) return;
		await patchUser(u, { display_name: draft }, 'display name updated');
	}

	async function saveRole(u) {
		const draft = editRole[u.id] ?? u.role;
		if (draft === u.role) return;
		await patchUser(u, { role: draft }, `role set to ${draft}`);
	}

	function toggleDisabled(u) {
		toggleTarget = u;
	}

	async function confirmToggleDisabled() {
		const u = toggleTarget;
		toggleTarget = null;
		if (!u) return;
		await patchUser(u, { disabled: !u.disabled }, u.disabled ? 'enabled' : 'disabled');
	}

	function removeUser(u) {
		deleteTarget = u;
	}

	function openReset(u) {
		resetOpen = { ...resetOpen, [u.id]: true };
	}

	async function confirmRemoveUser() {
		const u = deleteTarget;
		deleteTarget = null;
		if (!u) return;
		if (rowBusy[u.id]) return;
		clearRowError(u.id);
		rowBusy = { ...rowBusy, [u.id]: true };
		try {
			await api.deleteUser(u.id);
			users = users.filter((row) => row.id !== u.id);
		seedRowState(users);
			toast.success(`Deleted ${u.username}.`);
		} catch (err) {
			rowError = { ...rowError, [u.id]: err?.message || 'Delete failed.' };
			toast.error(err?.message || `Could not delete ${u.username}.`);
		} finally {
			rowBusy = { ...rowBusy, [u.id]: false };
		}
	}

	async function submitReset(u) {
		const pw = resetPassword[u.id] ?? '';
		const confirmPw = resetConfirm[u.id] ?? '';
		if (pw.length < MIN_LENGTH) {
			rowError = { ...rowError, [u.id]: `The new password must be at least ${MIN_LENGTH} characters.` };
			return;
		}
		if (pw !== confirmPw) {
			rowError = { ...rowError, [u.id]: 'The new passwords do not match.' };
			return;
		}
		if (rowBusy[u.id]) return;
		clearRowError(u.id);
		rowBusy = { ...rowBusy, [u.id]: true };
		try {
			await api.resetUserPassword(u.id, {
				password: pw,
				must_change_password: !!resetMustChange[u.id]
			});
			resetOpen = { ...resetOpen, [u.id]: false };
			resetPassword = { ...resetPassword, [u.id]: '' };
			resetConfirm = { ...resetConfirm, [u.id]: '' };
			toast.success(
				`${u.username}: password reset${resetMustChange[u.id] ? ' (change required at next login)' : ''}.`
			);
			await load();
		} catch (err) {
			rowError = { ...rowError, [u.id]: err?.message || 'Password reset failed.' };
			toast.error(err?.message || 'Password reset failed.');
		} finally {
			rowBusy = { ...rowBusy, [u.id]: false };
		}
	}

	function fmtDate(v) {
		if (!v) return '—';
		const d = new Date(v);
		if (Number.isNaN(d.getTime())) return String(v);
		return d.toLocaleString(undefined, {
			year: 'numeric',
			month: 'short',
			day: '2-digit',
			hour: '2-digit',
			minute: '2-digit'
		});
	}
</script>

<svelte:head>
	<title>Users — Axiom Research Desk</title>
</svelte:head>


<PageHeader
	title="Users"
	description="Every account on this instance. Roles control access; disable an account to end its sessions immediately."
>
	{#snippet actions()}
		<Button onclick={openCreate} disabled={forbidden}>
			<UserPlusIcon aria-hidden="true" />
			Add member
		</Button>
	{/snippet}
</PageHeader>

{#if forbidden || (authVal.enabled && authVal.authenticated && !isAdminViewer)}
	<SectionCard>
		<EmptyState
			title="Administrator access required"
			description="Only an admin can manage the accounts on this instance."
		>
			{#snippet action()}
				<Button variant="secondary" onclick={() => goto('/')}>Back to dashboard</Button>
			{/snippet}
		</EmptyState>
	</SectionCard>
{:else}
	<div class="space-y-6">
		<div class="grid gap-4 sm:grid-cols-2 lg:grid-cols-4">
			<StatCard label="Accounts" value={users.length} sub="{disabledCount} disabled" />
			<StatCard label="Admins" value={adminCount} sub="can manage users" />
			<StatCard label="Members" value={users.length - adminCount} sub="standard accounts" />
			<StatCard
				label="Pending password change"
				value={pendingCount}
				sub="one-time passwords"
				tone={pendingCount > 0 ? 'warn' : 'neutral'}
			/>
		</div>

		<SectionCard title="Accounts" description="Roles and status per account." flush overflow="visible">
			<AsyncState
				{loading}
				{error}
				emptyWhen={!users.length}
				retry={load}
				emptyTitle="No accounts yet"
				emptyDescription="Add the first member to let them sign in."
			>
				<Table sticky>
					<TableHeader>
						<TableRow>
							<SortHeader column="username" label="Username" {sortKey} {sortDirection} onsort={onSort} />
							<SortHeader column="display_name" label="Display name" {sortKey} {sortDirection} onsort={onSort} />
							<SortHeader column="role" label="Role" {sortKey} {sortDirection} onsort={onSort} />
							<SortHeader column="status" label="Status" {sortKey} {sortDirection} onsort={onSort} />
							<SortHeader column="last_login" label="Last login" {sortKey} {sortDirection} onsort={onSort} />
							<SortHeader column="created" label="Created" {sortKey} {sortDirection} onsort={onSort} />
							<TableHead class="w-px min-w-64 text-right">Actions</TableHead>
						</TableRow>
					</TableHeader>
					<TableBody>
						{#each sortedRows as u (u.id)}
							{@const mine = isMe(u)}
							{@const busy = !!rowBusy[u.id]}
							<TableRow class={mine ? 'bg-primary/5' : ''}>
								<TableCell class="align-top">
									<div class="flex items-center gap-1.5">
										<span class="font-mono text-xs font-semibold">{u.username}</span>
										{#if mine}<StatusBadge tone="info">you</StatusBadge>{/if}
									</div>
								</TableCell>

								<TableCell class="align-top">
									{#if !mine}
										<Input
											class="h-7 max-w-52 min-w-32 text-xs"
											type="text"
											value={editName[u.id] ?? u.display_name ?? ''}
											placeholder="display name"
											disabled={busy}
											aria-label="Display name for {u.username}"
											oninput={(e) => (editName = { ...editName, [u.id]: e.target.value })}
											onkeydown={(e) => {
												if (e.key === 'Enter') saveDisplayName(u);
											}}
										/>
									{:else}
										<span class="text-muted-foreground">{u.display_name || '—'}</span>
									{/if}
								</TableCell>

								<TableCell class="align-top">
									{#if !mine}
										<Select
											type="single"
											value={editRole[u.id] ?? u.role}
											onValueChange={(v) => {
												editRole = { ...editRole, [u.id]: v };
												saveRole(u);
											}}
										>
											<SelectTrigger
												class="h-7 w-28 text-xs"
												size="sm"
												disabled={busy}
												aria-label="Role for {u.username}"
											>
												<SelectValue placeholder="Role" />
											</SelectTrigger>
											<SelectContent>
												{#each ROLES as r (r.value)}
													<SelectItem value={r.value}>{r.label}</SelectItem>
												{/each}
											</SelectContent>
										</Select>
									{:else}
										<StatusBadge tone="info">{u.role}</StatusBadge>
									{/if}
								</TableCell>

								<TableCell class="align-top">
									<div class="flex flex-wrap items-center gap-1.5">
										{#if u.disabled}
											<StatusBadge tone="loss">disabled</StatusBadge>
										{:else}
											<StatusBadge tone="gain">enabled</StatusBadge>
										{/if}
										{#if u.must_change_password}
											<StatusBadge tone="warn">must change</StatusBadge>
										{/if}
									</div>
								</TableCell>

								<TableCell class="tnum align-top text-xs">
									{fmtDate(u.last_login_at)}
								</TableCell>
								<TableCell class="tnum align-top text-xs">
									{fmtDate(u.created_at)}
								</TableCell>

								<TableCell class="align-top">
									{#if mine}
										<span class="text-xs text-muted-foreground italic">your account — no self-destruct</span>
									{:else}
										<div class="flex flex-wrap justify-end gap-1.5">
											<Button
												variant="secondary"
												size="sm"
												onclick={() => saveDisplayName(u)}
												disabled={busy || (editName[u.id] ?? u.display_name ?? '') === (u.display_name ?? '')}
											>
												Rename
											</Button>
											<Button
												variant="secondary"
												size="sm"
												onclick={() => openReset(u)}
												disabled={busy}
											>
												<KeyRoundIcon aria-hidden="true" />
												Reset password
											</Button>
											<Button variant="secondary" size="sm" onclick={() => toggleDisabled(u)} disabled={busy}>
												<ShieldOffIcon aria-hidden="true" />
												{u.disabled ? 'Enable' : 'Disable'}
											</Button>
											<Button variant="destructive" size="sm" onclick={() => removeUser(u)} disabled={busy}>
												<TrashIcon aria-hidden="true" />
												Delete
											</Button>
										</div>
									{/if}
									{#if rowError[u.id]}
										<div
											class="mt-2 rounded-md border border-destructive/40 bg-destructive/10 px-2 py-1.5 text-xs whitespace-pre-wrap text-destructive"
											role="alert"
										>
											{rowError[u.id]}
										</div>
									{/if}
								</TableCell>
							</TableRow>
						{/each}
					</TableBody>
				</Table>
			</AsyncState>
		</SectionCard>
	</div>
{/if}

<!-- Create member -->
<Dialog bind:open={showCreate}>
	<DialogContent class="sm:max-w-lg">
		<DialogHeader>
			<DialogTitle>Add member</DialogTitle>
			<DialogDescription>
				Create an account with an initial password. Requiring a change means the password typed
				here is replaced at first sign-in.
			</DialogDescription>
		</DialogHeader>

		<form onsubmit={submitCreate} class="space-y-4" autocomplete="off">
			{#if createError}
				<p class="rounded-lg border border-destructive/40 bg-destructive/10 px-3 py-2 text-xs text-destructive" role="alert">
					{createError}
				</p>
			{/if}

			<div class="grid gap-4 sm:grid-cols-2">
				<div class="space-y-1.5">
					<Label for="new-username">Username</Label>
					<Input
						id="new-username"
						type="text"
						bind:value={createUsername}
						placeholder="e.g. sam"
						disabled={creating}
						required
					/>
				</div>
				<div class="space-y-1.5">
					<Label for="new-display">Display name</Label>
					<Input
						id="new-display"
						type="text"
						bind:value={createDisplayName}
						placeholder="e.g. Sam"
						disabled={creating}
					/>
				</div>
				<div class="space-y-1.5">
					<Label for="new-password">Initial password</Label>
					<Input
						id="new-password"
						type="password"
						autocomplete="new-password"
						bind:value={createPassword}
						placeholder="At least {MIN_LENGTH} characters"
						disabled={creating}
						required
					/>
				</div>
				<div class="space-y-1.5">
					<Label for="new-confirm">Confirm password</Label>
					<Input
						id="new-confirm"
						type="password"
						autocomplete="new-password"
						bind:value={createConfirm}
						placeholder="Repeat the password"
						disabled={creating}
						required
					/>
				</div>
			</div>

			<div class="space-y-1.5">
				<Label for="new-role">Role</Label>
				<Select type="single" bind:value={createRole} disabled={creating}>
					<SelectTrigger id="new-role" class="w-full" aria-label="Role">
						<SelectValue placeholder="Role" />
					</SelectTrigger>
					<SelectContent>
						{#each ROLES as r (r.value)}
							<SelectItem value={r.value}>{r.label}</SelectItem>
						{/each}
					</SelectContent>
				</Select>
			</div>

			<div class="flex items-start gap-3 rounded-lg border bg-muted/40 p-3">
				<Checkbox id="new-must-change" bind:checked={createMustChange} disabled={creating} class="mt-0.5 shrink-0" />
				<Label for="new-must-change" class="items-start leading-snug font-normal">
					Require a password change at first sign-in
				</Label>
			</div>

			<DialogFooter>
				<Button type="button" variant="secondary" onclick={closeCreate} disabled={creating}>Cancel</Button>
				<Button type="submit" disabled={creating}>
					{#if creating}<LoaderCircleIcon class="animate-spin" aria-hidden="true" />{/if}
					{creating ? 'Creating…' : 'Create account'}
				</Button>
			</DialogFooter>
		</form>
	</DialogContent>
</Dialog>

<!-- Reset password, one dialog per row -->
{#each users as u (u.id)}
	<Dialog bind:open={resetOpen[u.id]}>
		<DialogContent class="sm:max-w-md">
			<DialogHeader>
				<DialogTitle>Reset password — {u.username}</DialogTitle>
				<DialogDescription>
					Set a new password for this account. Every active session keeps working; the new
					password is required at the next sign-in.
				</DialogDescription>
			</DialogHeader>

			<div class="space-y-4">
				<div class="space-y-1.5">
					<Label for="reset-pw-{u.id}">New password</Label>
					<Input
						id="reset-pw-{u.id}"
						type="password"
						autocomplete="new-password"
						placeholder="Min {MIN_LENGTH} characters"
						value={resetPassword[u.id] ?? ''}
						disabled={!!rowBusy[u.id]}
						oninput={(e) => (resetPassword = { ...resetPassword, [u.id]: e.target.value })}
					/>
				</div>
				<div class="space-y-1.5">
					<Label for="reset-confirm-{u.id}">Confirm password</Label>
					<Input
						id="reset-confirm-{u.id}"
						type="password"
						autocomplete="new-password"
						placeholder="Repeat the password"
						value={resetConfirm[u.id] ?? ''}
						disabled={!!rowBusy[u.id]}
						oninput={(e) => (resetConfirm = { ...resetConfirm, [u.id]: e.target.value })}
					/>
				</div>
				<div class="flex items-start gap-3 rounded-lg border bg-muted/40 p-3">
					<Checkbox
						id="must-change-{u.id}"
						checked={resetMustChange[u.id] ?? true}
						disabled={!!rowBusy[u.id]}
						class="mt-0.5 shrink-0"
						onCheckedChange={(v) => (resetMustChange = { ...resetMustChange, [u.id]: !!v })}
					/>
					<Label for="must-change-{u.id}" class="items-start leading-snug font-normal">
						Require a change at next sign-in
					</Label>
				</div>
			</div>

			<DialogFooter>
				<Button
					variant="secondary"
					onclick={() => (resetOpen = { ...resetOpen, [u.id]: false })}
					disabled={!!rowBusy[u.id]}
				>
					Cancel
				</Button>
				<Button onclick={() => submitReset(u)} disabled={!!rowBusy[u.id]}>
					{rowBusy[u.id] ? 'Saving…' : 'Set password'}
				</Button>
			</DialogFooter>
		</DialogContent>
	</Dialog>
{/each}

<!-- Disable / enable confirmation -->
<AlertDialog open={!!toggleTarget} onOpenChange={(v) => !v && (toggleTarget = null)}>
	<AlertDialogContent>
		<AlertDialogHeader>
			<AlertDialogTitle>
				{toggleTarget?.disabled ? 'Enable' : 'Disable'} {toggleTarget?.username}?
			</AlertDialogTitle>
			<AlertDialogDescription>
				{#if toggleTarget?.disabled}
					They will be able to sign in again.
				{:else}
					Any active session is ended immediately and they cannot sign in until re-enabled.
				{/if}
			</AlertDialogDescription>
		</AlertDialogHeader>
		<AlertDialogFooter>
			<AlertDialogCancel>Cancel</AlertDialogCancel>
			<AlertDialogAction onclick={confirmToggleDisabled}>
				{toggleTarget?.disabled ? 'Enable' : 'Disable'}
			</AlertDialogAction>
		</AlertDialogFooter>
	</AlertDialogContent>
</AlertDialog>

<!-- Delete confirmation -->
<AlertDialog open={!!deleteTarget} onOpenChange={(v) => !v && (deleteTarget = null)}>
	<AlertDialogContent>
		<AlertDialogHeader>
			<AlertDialogTitle>Delete {deleteTarget?.username}?</AlertDialogTitle>
			<AlertDialogDescription>
				This removes the account and ends its sessions. It cannot be undone.
			</AlertDialogDescription>
		</AlertDialogHeader>
		<AlertDialogFooter>
			<AlertDialogCancel>Cancel</AlertDialogCancel>
			<AlertDialogAction variant="destructive" onclick={confirmRemoveUser}>
				Delete account
			</AlertDialogAction>
		</AlertDialogFooter>
	</AlertDialogContent>
</AlertDialog>
