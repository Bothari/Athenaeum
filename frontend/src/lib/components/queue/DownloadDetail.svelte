<script lang="ts">
	import { formatBytes, formatDateTime } from '$lib/format';
	import { GRAB_SOURCE_LABELS, type DownloadHistoryItem } from '$lib/types/downloads';

	interface Props {
		item: DownloadHistoryItem;
	}

	let { item }: Props = $props();

	/** The fields worth keeping are the ones you need to go back and find a
	 *  replacement: the exact release name, where it came from, and the guid, which
	 *  is the only durable handle on a release once it is off the tracker. */
	const rows = $derived(
		[
			['Release', item.title],
			['Indexer', item.indexer],
			['Protocol', item.protocol],
			['Size', item.size ? formatBytes(item.size) : null],
			['Grabbed by', GRAB_SOURCE_LABELS[item.grab_source ?? ''] ?? 'A person'],
			['Relevance', item.relevance_score != null ? `${item.relevance_score}%` : null],
			['Grabbed', formatDateTime(item.grabbed_at)],
			['Last update', item.updated_at ? formatDateTime(item.updated_at) : null],
			['Client', item.download_client],
			['Client ID', item.download_id],
			['Path on disk', item.download_path],
			['GUID', item.guid]
		].filter(([, value]) => value) as [string, string][]
	);
</script>

<div class="detail">
	{#if item.failure_reason}
		<p class="why"><strong>Why it failed:</strong> {item.failure_reason}</p>
	{/if}

	{#if !item.request_exists}
		<p class="orphan">
			The request this came from has been deleted. This record is kept anyway so the grab
			is still accountable.
		</p>
	{/if}

	<dl>
		{#each rows as [label, value] (label)}
			<dt>{label}</dt>
			<dd class:mono={label === 'GUID' || label === 'Path on disk' || label === 'Client ID'}>
				{value}
			</dd>
		{/each}
	</dl>

	{#if item.info_url}
		<a class="info" href={item.info_url} target="_blank" rel="noreferrer">
			Open on the indexer
		</a>
	{/if}
</div>

<style>
	.detail {
		background: var(--surface2);
		border-radius: var(--radius);
		padding: 0.7rem 0.9rem;
	}

	.why {
		margin: 0 0 0.6rem;
		font-size: 0.85rem;
		border-left: 3px solid var(--red);
		padding-left: 0.6rem;
	}

	.orphan {
		margin: 0 0 0.6rem;
		font-size: 0.8rem;
		color: var(--text-dim);
		border-left: 3px solid var(--yellow);
		padding-left: 0.6rem;
	}

	dl {
		display: grid;
		grid-template-columns: max-content minmax(0, 1fr);
		gap: 0.2rem 0.8rem;
		margin: 0;
		font-size: 0.82rem;
	}

	dt {
		color: var(--text-dim);
	}

	dd {
		margin: 0;
		min-width: 0;
		word-break: break-word;
	}

	.mono {
		font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
		font-size: 0.78rem;
	}

	.info {
		display: inline-block;
		margin-top: 0.6rem;
		font-size: 0.82rem;
	}
</style>
