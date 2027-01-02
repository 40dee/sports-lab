// Pure helpers for API failures, kept separate so they can be tested without Next.js.
const KNOWN_CODES = ['no_snapshot', 'upstream_unavailable', 'timeout', 'unauthorized', 'results_busy', 'plays_preparing'];
const DEFAULT_RETRY_SECONDS = 5;

export function apiError(status, payload, retryAfter) {
  const code = payload?.error?.code;
  const error = new Error(`Sports API returned HTTP ${status}.`);
  error.status = status;
  if (KNOWN_CODES.includes(code)) error.code = code;
  if (status === 503 && (code === 'results_busy' || code === 'plays_preparing')) {
    const seconds = Number(retryAfter);
    error.retryAfter = Number.isInteger(seconds) && seconds > 0 ? seconds : DEFAULT_RETRY_SECONDS;
  }
  return error;
}

export function failureView(error) {
  if (error.status === 503 && error.code === 'no_snapshot') {
    return { message: 'Waiting for today’s board to finish preparing.', wait: 0 };
  }
  if (error.status === 503 && error.code === 'results_busy') {
    return { message: 'Results is busy.', wait: error.retryAfter };
  }
  if (error.status === 503 && error.code === 'plays_preparing') {
    return { message: 'Preparing Plays. This takes about a minute.', wait: error.retryAfter };
  }
  if (error.status === 504 && error.code === 'timeout') {
    return { message: 'Results timed out.', wait: 0 };
  }
  return {
    message: 'This view couldn’t load. The API may be unavailable or the snapshot may have changed.',
    wait: 0,
  };
}
