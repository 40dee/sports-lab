import 'server-only';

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
      signal: AbortSignal.timeout(12_000),
    });
    if (!response.ok) {
      const payload = await response.json().catch(() => null);
      const code = payload?.error?.code;
      const error = new Error(`Sports API returned HTTP ${response.status}.`);
      error.status = response.status;
      if (['no_snapshot', 'upstream_unavailable', 'timeout', 'unauthorized'].includes(code)) {
        error.code = code;
      }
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
