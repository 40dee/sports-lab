import 'server-only';
import { apiError } from './errors';

export async function readApi(path, params = {}) {
  const base = process.env.SPORTS_API_URL?.trim();
  const token = process.env.SPORTS_API_TOKEN?.trim();
  if (!base || !token) {
    console.error('Sports API configuration missing', { hasUrl: !!base, hasToken: !!token });
    throw new Error('Sports API connection is not configured.');
  }

  try {
    const url = new URL(path, base);
    url.search = new URLSearchParams(params).toString();
    const response = await fetch(url, {
      headers: { Authorization: `Bearer ${token}` },
      cache: 'no-store',
      redirect: 'error',
      signal: AbortSignal.timeout(60_000),
    });
    if (!response.ok) {
      const payload = await response.json().catch(() => null);
      const error = apiError(response.status, payload, response.headers.get('retry-after'));
      throw error;
    }
    return await response.json();
  } catch (error) {
    console.error('Sports API request failed', {
      path, status: error.status, code: error.code, errorType: error.name,
    });
    throw error;
  }
}
