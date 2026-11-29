import { request } from './client';
import type { DownloadHistoryPage, DownloadHistoryQuery } from '$lib/types/downloads';

/** Every download ever recorded, newest first unless sorted otherwise. */
export function listDownloadHistory(params: DownloadHistoryQuery = {}) {
	const qs = new URLSearchParams();
	for (const [key, value] of Object.entries(params)) {
		// Blank filters must stay out of the URL entirely, or the backend treats
		// `status=` as a filter for the empty status and returns nothing.
		if (value !== undefined && value !== null && value !== '') qs.set(key, String(value));
	}
	const suffix = qs.size ? `?${qs}` : '';
	return request<DownloadHistoryPage>(`/downloads/history${suffix}`);
}
