import 'server-only';

export async function readApi(path, params = {}) {
  const base = process.env.SPORTS_API_URL;
  const token = process.env.SPORTS_API_TOKEN;
  if (!base || !token) {
    throw new Error('Sports API connection is not configured.');
  }

  const url = new URL(path, base);
  url.search = new URLSearchParams(params).toString();
  const response = await fetch(url, {
    headers: { Authorization: `Bearer ${token}` },
    cache: 'no-store',
    redirect: 'error',
    signal: AbortSignal.timeout(12_000),
  });

  if (!response.ok) {
    throw new Error(`Sports API returned HTTP ${response.status}.`);
  }
  return response.json();
}
