import 'server-only';

async function requestApi(base, token, path, params = {}) {
  const url = new URL(path, base);
  url.search = new URLSearchParams(params).toString();
  return fetch(url, {
    headers: { Authorization: `Bearer ${token}` },
    cache: 'no-store',
    redirect: 'error',
    signal: AbortSignal.timeout(12_000),
  });
}

export async function readApi(path, params = {}) {
  const base = process.env.SPORTS_API_URL;
  const token = process.env.SPORTS_API_TOKEN;
  if (!base || !token) {
    console.error('Sports API configuration missing', { hasUrl: !!base, hasToken: !!token });
    throw new Error('Sports API connection is not configured.');
  }

  let status;
  let phase = 'fetch';
  try {
    const response = await requestApi(base, token, path, params);
    status = response.status;
    if (!response.ok) {
      phase = 'http';
      throw new Error(`Sports API returned HTTP ${status}.`);
    }
    phase = 'json';
    return await response.json();
  } catch (error) {
    console.error('Sports API request failed', {
      path, phase, status, errorType: error.name,
      tokenOuterWhitespace: token !== token.trim(),
      tokenHasBearerPrefix: /^Bearer\s/i.test(token.trim()),
    });

    if (path === '/v1/plays') {
      try {
        const probe = await requestApi(base, token, '/v1/meta');
        console.info('Sports API meta probe', { status: probe.status });
        await probe.body?.cancel();
      } catch (probeError) {
        console.error('Sports API meta probe failed', { errorType: probeError.name });
      }
    }
    throw error;
  }
}
