import type { FormatType } from './library';

/** One row of GET /api/downloads/history.
 *
 *  The `downloads` table deliberately has no foreign keys, so every field here
 *  survives the request and the book being deleted. That is the whole point: when
 *  a release vanishes from a tracker you need to be able to look up what you
 *  actually grabbed, months later, from a book that may no longer exist.
 */
export interface DownloadHistoryItem {
	id: string;
	/** 'request' for a per-book grab, 'series' for a series pack. */
	kind: string;
	request_id?: string | null;
	book_id?: string | null;
	series_id?: string | null;
	type?: FormatType | null;
	/** The release name as the indexer gave it. */
	title?: string | null;
	indexer?: string | null;
	guid?: string | null;
	info_url?: string | null;
	protocol?: string | null;
	size?: number | null;
	download_client?: string | null;
	download_id?: string | null;
	download_path?: string | null;
	status: string;
	/** 'auto' when auto-search picked it, 'manual' when a person did. */
	grab_source?: string | null;
	relevance_score?: number | null;
	/** What the download client said when it failed. */
	failure_reason?: string | null;
	grabbed_at: string;
	updated_at?: string | null;
	/** Denormalised at read time; null once the book or series is deleted. */
	book_title?: string | null;
	series_name?: string | null;
	/** False once the request has been deleted — the row outlived it. */
	request_exists: boolean;
}

export interface DownloadHistoryPage {
	items: DownloadHistoryItem[];
	total: number;
	limit: number;
	offset: number;
}

export interface DownloadHistoryQuery {
	book_id?: string;
	status?: string;
	source?: string;
	q?: string;
	sort?: string;
	dir?: 'asc' | 'desc';
	limit?: number;
	offset?: number;
}

/** How a release came to be grabbed, phrased for a person reading history.
 *  'rss' is the standing feed watch; 'auto' is a targeted search we ran for a
 *  request; anything else was a person choosing a release by hand. */
export const GRAB_SOURCE_LABELS: Record<string, string> = {
	auto: 'Auto-search',
	rss: 'RSS watch',
	manual: 'A person'
};
