import { useEffect, useState } from 'react';

export function elapsed(start: string, end: string | null, now: number): string {
  const endTime = end ? Date.parse(end) : now;
  const seconds = Math.max(0, Math.floor((endTime - Date.parse(start)) / 1000));
  const hours = Math.floor(seconds / 3600);
  const minutes = Math.floor(seconds / 60) % 60;
  return [hours && `${hours} ч`, minutes && `${minutes} мин`, `${seconds % 60} с`].filter(Boolean).join(' ');
}

export function useHistoryClock(active: boolean): number {
  const [now, setNow] = useState(Date.now);
  useEffect(() => {
    if (!active) return;
    setNow(Date.now());
    const timer = window.setInterval(() => setNow(Date.now()), 1000);
    return () => window.clearInterval(timer);
  }, [active]);
  return now;
}
