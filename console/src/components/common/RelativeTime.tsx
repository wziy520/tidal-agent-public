import { useEffect, useState } from 'react';
import { formatDateTime, formatRelative } from '../../utils/datetime';

export interface RelativeTimeProps {
  value: string | null;
  fallback?: string;
  updateIntervalMs?: number;
}

export function RelativeTime({ value, fallback = '—', updateIntervalMs = 30_000 }: RelativeTimeProps) {
  const [, setTick] = useState(0);

  useEffect(() => {
    if (!value) return undefined;
    const timer = setInterval(() => {
      setTick((tick) => tick + 1);
    }, updateIntervalMs);
    return () => clearInterval(timer);
  }, [value, updateIntervalMs]);

  if (!value) return <span>{fallback}</span>;
  return (
    <span title={formatDateTime(value)}>
      {formatRelative(value, fallback)}
    </span>
  );
}