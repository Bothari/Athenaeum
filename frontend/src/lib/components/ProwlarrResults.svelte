<script lang="ts">
	import ReleaseRow from './ReleaseRow.svelte';
	import { downloadResult } from '$lib/api/requests';
	import { toasts } from '$lib/stores/toast.svelte';
	import type { IndexerResult } from '$lib/types/requests';

	interface Props {
		results: IndexerResult[];
		/** The request to grab against, when one already exists. */
		requestId?: string;
		/** Supplied instead of requestId when the request does not exist yet — a
		 *  replacement for a format already held. Called only when the user actually
		 *  grabs something, so merely looking at the list creates nothing. Returns
		 *  null if the request could not be created. */
		ensureRequestId?: () => Promise<string | null>;
		/** The relevance threshold the backend is using, for honest explanations. */
		minRelevance?: number;
		onsuccess?: () => void;
	}

	let { results, requestId, ensureRequestId, minRelevance, onsuccess }: Props = $props();

	const SORTS = [
		{ key: 'relevance', label: 'Best match' },
		{ key: 'size', label: 'Largest' },
		{ key: 'seeders', label: 'Most seeders' },
		{ key: 'age', label: 'Newest' }
	] as const;

	type SortKey = (typeof SORTS)[number]['key'];

	const FORMAT_RE = /\b(mp3|m4b|m4a|flac|opus|ogg|aac|epub|mobi|azw3?|pdf)\b/i;

	function formatOf(r: IndexerResult): string {
		return r.title?.match(FORMAT_RE)?.[1].toUpperCase() ?? '';
	}

	let sort = $state<SortKey>('relevance');
	let format = $state('');
	let protocol = $state('');
	let hideRejected = $state(false);

	/** Only formats actually present, so the filter never offers an empty option. */
	const formats = $derived([...new Set(results.map(formatOf).filter(Boolean))].sort());

	const rejectedCount = $derived(results.filter((r) => r.rejected_because).length);

	const shown = $derived.by(() => {
		let list = results.filter(
			(r) =>
				(!format || formatOf(r) === format) &&
				(!protocol || r.protocol === protocol) &&
				(!hideRejected || !r.rejected_because)
		);

		/* The server already returns the list in relevance order, with the quality
		 * ranking breaking ties inside a relevance band. 'relevance' therefore means
		 * "leave it alone" rather than re-sorting by score here, which would throw
		 * that tie-break away. */
		if (sort === 'relevance') return list;

		const key = (r: IndexerResult) =>
			sort === 'size' ? (r.size ?? 0) : sort === 'seeders' ? (r.seeders ?? 0) : -(r.age ?? 0);
		// toSorted would be neater, but it needs a newer baseline than this build
		// targets; copying first keeps the prop array untouched either way.
		return [...list].sort((a, b) => key(b) - key(a));
	});

	let grabbing = $state<string | null>(null);
	let grabbed = $state<Set<string>>(new Set());

	/** Keyed by guid rather than index: the list reorders under sorting and
	 *  filtering, so an index would mark the wrong row as sent. */
	function keyOf(r: IndexerResult, i: number): string {
		return r.guid ?? `${r.indexer ?? ''}:${r.title ?? ''}:${i}`;
	}

	async function grab(result: IndexerResult, key: string) {
		grabbing = key;
		try {
			// The request is created here, at the point of actually taking a release,
			// rather than up front to make searching possible.
			const id = requestId ?? (await ensureRequestId?.());
			if (!id) {
				toasts.error('Could not create the request to download into.');
				return;
			}
			await downloadResult(id, result);
			grabbed = new Set(grabbed).add(key);
			toasts.success('Download started!');
			onsuccess?.();
		} catch (err) {
			toasts.error(`Download failed: ${err instanceof Error ? err.message : String(err)}`);
		} finally {
			grabbing = null;
		}
	}
</script>

{#if results.length === 0}
	<p class="none">No results found.</p>
{:else}
	<div class="controls">
		<select bind:value={sort} aria-label="Sort releases">
			{#each SORTS as s (s.key)}<option value={s.key}>{s.label}</option>{/each}
		</select>

		{#if formats.length > 1}
			<select bind:value={format} aria-label="Filter by format">
				<option value="">All formats</option>
				{#each formats as f (f)}<option value={f}>{f}</option>{/each}
			</select>
		{/if}

		<select bind:value={protocol} aria-label="Filter by protocol">
			<option value="">Torrent and usenet</option>
			<option value="torrent">Torrent</option>
			<option value="usenet">Usenet</option>
		</select>

		{#if rejectedCount > 0}
			<label class="check">
				<input type="checkbox" bind:checked={hideRejected} />
				Hide {rejectedCount} skipped
			</label>
		{/if}
	</div>

	<p class="count">
		{shown.length} of {results.length} release{results.length === 1 ? '' : 's'}
	</p>

	{#if shown.length === 0}
		<p class="none">Nothing matches those filters.</p>
	{:else}
		<div class="results">
			{#each shown as result, i (keyOf(result, i))}
				{@const key = keyOf(result, i)}
				<ReleaseRow
					{result}
					{minRelevance}
					grabbing={grabbing === key}
					grabbed={grabbed.has(key)}
					ongrab={() => grab(result, key)}
				/>
			{/each}
		</div>
	{/if}
{/if}

<style>
	.none {
		color: var(--text-dim);
		font-size: 0.85rem;
	}

	.controls {
		display: flex;
		flex-wrap: wrap;
		align-items: center;
		gap: 0.4rem;
		margin-bottom: 0.4rem;
	}

	/* Appearance comes from the base select rule in app.css. Only layout here.
	   Each control grows to share a row and may shrink to nothing, because at
	   16px (mandatory, see app.css) three or four of them do not fit a phone on
	   one line and must wrap into pairs rather than overflow. */
	.controls select {
		flex: 1 1 auto;
		min-width: 0;
	}

	.check {
		display: flex;
		align-items: center;
		gap: 0.3rem;
		/* Sized on the label text, not stretched: a checkbox with a wide hit area
		   either side of it looks like a mistake. */
		flex: 0 0 auto;
		font-size: 0.8rem;
		color: var(--text-dim);
	}

	.count {
		margin: 0 0 0.4rem;
		font-size: 0.78rem;
		color: var(--text-dim);
	}

	.results {
		display: flex;
		flex-direction: column;
		gap: 0.35rem;
	}
</style>
