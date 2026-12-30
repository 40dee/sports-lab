'use client';

import { useEffect, useState } from 'react';

// Manual retry only. The button stays disabled until the Retry-After wait ends.
export default function RetryLink({ href, label, wait }) {
  const [remaining, setRemaining] = useState(wait);

  useEffect(() => {
    if (remaining <= 0) return undefined;
    const timer = setTimeout(() => setRemaining(remaining - 1), 1000);
    return () => clearTimeout(timer);
  }, [remaining]);

  if (remaining > 0) return <button type="button" disabled>{label} in {remaining}s</button>;
  return <a href={href}>{label}</a>;
}
