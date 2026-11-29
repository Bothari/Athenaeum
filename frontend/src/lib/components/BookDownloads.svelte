<script lang="ts">
	import Badge from './Badge.svelte';
	import type { BadgeVariant } from './Badge.svelte';
	import Icon from './Icon.svelte';
	import DownloadDetail from './queue/DownloadDetail.svelte';
	import { listDownloadHistory } from '$lib/api/downloads';
	import { formatBytes, formatDate } from '$lib/format';
	import type { DownloadHistoryItem } from '$lib/types/downloads';

	interface Props {
		bookId: string;
	}

	let { bookId }: Props = $props();

	/* Everything ever grabbed for this book, including grabs whose request has
	 * since been deleted. That is the point of the section: "release T was what I
	 * downloaded for this book, it is gone from the tracker, let me find a
	 * replacement" needs the release name and guid to still be here months later.
	 */
	let items = $state<DownloadHistoryItem[]>([]);
	let loaded = $state(false);
	let open = $state<Set<string>>(new Set());

	$effect(() => {
		let cancelled = false;
		loaded = false;
		listDownloadHistory({ book_id: bookId, limit: 50 })
			.then((res) => {
				if (cancelled) return;
				items = res.items;
			})
			.catch(() => {
				if (!cancelled) items = [];
			})
			.finally(() => {
				if (!cancelled) loaded = true;
			});
		return () => {
			cancelled = true;
		};
	});

	function toggle(id: string) {
		const next = new Set(open);
		if (!next.delete(id)) next.add(id);
		open = next;
	}
</script>

<!-- Absent rather than empty: a book nobody ever downloaded for does not need a
     section telling it so. -->
{#if loaded && items.length > 0}
	<h2 class="section">Downloads</h2>
	<div class="list">
		{#each items as d (d.id)}
			<div class="row">
				<button
					type="button"
					class="head"
					aria-expanded={open.has(d.id)}
					onclick={() => toggle(d.id)}
				>
					<span class="title">{d.title || 'unnamed release'}</span>
					<span class="meta">
						{#if d.type}
							<Icon name={d.type === 'audiobook' ? 'audiobook' : 'ebook'} size={12} />
						{/if}
						<Badge variant={d.status as BadgeVariant} small>{d.status}</Badge>
						{#if d.size}<span class="dim">{formatBytes(d.size)}</span>{/if}
						<span class="dim">{formatDate(d.grabbed_at)}</span>
						<Icon name={open.has(d.id) ? 'arrow-up' : 'arrow-down'} size={12} />
					</span>
				</button>

				{#if open.has(d.id)}
					<DownloadDetail item={d} />
				{/if}
			</div>
		{/each}
	</div>
{/if}

<style>
	.section {
		font-size: 1rem;
		margin: 1.5rem 0 0.5rem;
	}

	.list {
		display: flex;
		flex-direction: column;
		gap: 0.35rem;
	}

	.row {
		background: var(--surface);
		border: 1px solid var(--border);
		border-radius: var(--radius);
		padding: 0.5rem 0.65rem;
	}

	.head {
		display: flex;
		flex-wrap: wrap;
		align-items: center;
		justify-content: space-between;
		gap: 0.4rem;
		width: 100%;
		background: none;
		border: none;
		padding: 0;
		color: inherit;
		font: inherit;
		text-align: left;
		cursor: pointer;
	}

	.title {
		font-size: 0.85rem;
		word-break: break-word;
		min-width: 0;
	}

	.meta {
		display: flex;
		align-items: center;
		gap: 0.4rem;
		flex-shrink: 0;
		font-size: 0.78rem;
	}

	.dim {
		color: var(--text-dim);
	}
</style>
