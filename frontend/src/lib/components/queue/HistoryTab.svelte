<script lang="ts">
	import { page } from '$app/state';
	import { setSearchParam } from '$lib/url';
	import Badge from '../Badge.svelte';
	import type { BadgeVariant } from '../Badge.svelte';
	import DataTable from '../DataTable.svelte';
	import Icon from '../Icon.svelte';
	import DownloadDetail from './DownloadDetail.svelte';
	import { listDownloadHistory } from '$lib/api/downloads';
	import { formatBytes, formatDate } from '$lib/format';
	import type { DownloadHistoryItem } from '$lib/types/downloads';
	import type { Column, PageParams } from '$lib/types/table';

	const STATUSES = ['snatched', 'downloading', 'completed', 'organized', 'failed'];

	const columns: Column[] = [
		{ key: 'book_title', label: 'Book' },
		{ key: 'title', label: 'Release' },
		{ key: 'indexer', label: 'Indexer', hideOnMobile: true },
		{ key: 'status', label: 'Status' },
		{ key: 'size', label: 'Size', hideOnMobile: true },
		{ key: 'grabbed_at', label: 'Grabbed', hideOnMobile: true },
		{ key: '_expand', label: '', sortable: false, width: '40px' }
	];

	const status = $derived(page.url.searchParams.get('history_status') ?? '');
	const source = $derived(page.url.searchParams.get('history_source') ?? '');

	// Expansion is keyed by download id rather than by row index: the table appends
	// pages as you scroll and re-fetches on every filter change, and an index would
	// drift onto a different release.
	let open = $state<Set<string>>(new Set());

	function toggle(id: string) {
		// Reassigned rather than mutated — $state proxies a Set, but handing the
		// same reference back is how a stale render creeps in elsewhere in this app.
		const next = new Set(open);
		if (!next.delete(id)) next.add(id);
		open = next;
	}

	async function fetchPage(params: PageParams) {
		const res = await listDownloadHistory({
			q: params.q,
			sort: params.sort,
			dir: params.dir,
			limit: params.limit,
			offset: params.offset,
			status,
			source
		});
		return { items: res.items, total: res.total };
	}
</script>

<DataTable
	{columns}
	stateKey="history"
	{fetchPage}
	extraParams={() => ({ status, source })}
	emptyMessage="Nothing has been downloaded yet."
	expanded={(d: DownloadHistoryItem) => open.has(d.id)}
>
	{#snippet toolbar()}
		<select value={status} onchange={(e) => setSearchParam('history_status', e.currentTarget.value)}>
			<option value="">All statuses</option>
			{#each STATUSES as s (s)}<option value={s}>{s}</option>{/each}
		</select>

		<select value={source} onchange={(e) => setSearchParam('history_source', e.currentTarget.value)}>
			<option value="">Auto and manual</option>
			<option value="auto">Auto-search only</option>
			<option value="manual">Manual only</option>
		</select>
	{/snippet}

	{#snippet row(d: DownloadHistoryItem)}
		<td>
			{#if d.book_id && d.book_title}
				<a href="/library/book/{d.book_id}">{d.book_title}</a>
			{:else if d.series_name}
				{d.series_name} <span class="dim">(series)</span>
			{:else}
				<!-- The book was deleted. The grab still happened, so the row stays. -->
				<span class="dim">deleted</span>
			{/if}
		</td>
		<td class="release">
			{#if d.info_url}
				<a href={d.info_url} target="_blank" rel="noreferrer">{d.title || '—'}</a>
			{:else}
				{d.title || '—'}
			{/if}
			{#if d.grab_source === 'manual'}
				<Badge variant="neutral" small title="Picked by hand, not automatically">manual</Badge>
			{:else if d.grab_source === 'rss'}
				<Badge variant="neutral" small title="Matched from an indexer feed by the RSS watch">
					rss
				</Badge>
			{/if}
		</td>
		<td class="dim hide-mobile">{d.indexer || '—'}</td>
		<td>
			<Badge variant={d.status as BadgeVariant} title={d.failure_reason || d.status}>
				{#if d.type}
					<Icon name={d.type === 'audiobook' ? 'audiobook' : 'ebook'} size={12} />
				{/if}
				<span class="hide-mobile">{d.status}</span>
			</Badge>
		</td>
		<td class="dim hide-mobile">{d.size ? formatBytes(d.size) : '—'}</td>
		<td class="dim hide-mobile">{formatDate(d.grabbed_at)}</td>
		<td>
			<button
				type="button"
				class="expand"
				aria-expanded={open.has(d.id)}
				aria-label={open.has(d.id) ? 'Hide details' : 'Show details'}
				onclick={() => toggle(d.id)}
			>
				<Icon name={open.has(d.id) ? 'arrow-up' : 'arrow-down'} size={14} />
			</button>
		</td>
	{/snippet}

	{#snippet detail(d: DownloadHistoryItem)}
		<DownloadDetail item={d} />
	{/snippet}
</DataTable>

<style>
	/* Appearance comes from the base select rule in app.css; these two sit in
	   DataTable's toolbar beside its filter input, which flexes, so they only need
	   to be allowed to wrap rather than squeeze it off the row on a phone. */
	select {
		flex: 0 1 auto;
	}

	.dim {
		color: var(--text-dim);
	}

	.release {
		word-break: break-word;
	}

	.expand {
		background: none;
		border: none;
		color: var(--text-dim);
		padding: 0.1rem;
	}

	.expand:hover {
		color: var(--text);
	}
</style>
