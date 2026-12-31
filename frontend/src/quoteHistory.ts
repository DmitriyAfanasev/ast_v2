import { useEffect, useReducer, useState } from 'react';
import { ApiError, request } from './api';

type QuoteStatus = 'queued' | 'processing' | 'ready' | 'failed';
type QuoteStage = 'loading_listing' | 'analyzing_listing' | 'preparing_photos' | 'creating_pdf' | 'saving_pdf';
export type Quote = {
  id: string;
  url: string;
  platform: string;
  status: QuoteStatus;
  created_at: string;
  request_source?: 'browser' | 'telegram' | 'max' | null;
  error: string | null;
  result_key: string | null;
  include_company_details: boolean;
  vehicle_make: string | null;
  vehicle_model: string | null;
  vehicle_year: number | null;
  processing_stage: QuoteStage | null;
  processing_started_at: string | null;
  search_finished_at: string | null;
  photo_seconds?: number | null;
  processing_finished_at: string | null;
};

type QuoteQuota = { limit: number; remaining: number };
type EquipmentWarnings = { counts: Record<string, number> };
type DocumentStatus = Pick<Quote, 'id' | 'status' | 'result_key'>;
type SessionExpired = (expired: true) => void;

export function useQuoteQuota(sessionExpired: boolean, setSessionExpired: SessionExpired) {
  const [quota, setQuota] = useState<QuoteQuota | null | 'unavailable'>();
  const [quotaRevision, refreshQuota] = useReducer((revision: number) => revision + 1, 0);

  useEffect(() => {
    if (sessionExpired) return;
    let activeRequest: AbortController | undefined;

    async function loadQuota() {
      activeRequest?.abort();
      const controller = new AbortController();
      activeRequest = controller;
      try {
        const quota = await request<QuoteQuota | null>('/api/quotes/quota', { signal: controller.signal });
        if (!controller.signal.aborted) setQuota(quota);
      } catch (error) {
        if (controller.signal.aborted) return;
        if (error instanceof ApiError && error.status === 401) setSessionExpired(true);
        else setQuota('unavailable');
      }
    }

    void loadQuota();
    window.addEventListener('focus', loadQuota);
    const timer = window.setInterval(() => {
      if (document.visibilityState === 'visible') void loadQuota();
    }, 60_000);
    return () => {
      activeRequest?.abort();
      window.removeEventListener('focus', loadQuota);
      window.clearInterval(timer);
    };
  }, [quotaRevision, sessionExpired, setSessionExpired]);

  return { quota, refreshQuota };
}

export function useEquipmentCounts(
  items: DocumentStatus[],
  sessionExpired: boolean,
  setSessionExpired: SessionExpired,
) {
  const [equipmentCounts, setEquipmentCounts] = useState<Record<string, number>>({});
  const readyIds = items.filter(item => item.status === 'ready' && item.result_key && equipmentCounts[item.id] === undefined).map(item => item.id).join(',');
  useEffect(() => {
    if (!readyIds || sessionExpired) return;
    const controller = new AbortController();
    const params = new URLSearchParams(readyIds.split(',').map(id => ['ids', id]));
    request<EquipmentWarnings>(`/api/quotes/equipment-warnings?${params}`, { signal: controller.signal })
      .then(result => {
        if (!controller.signal.aborted) setEquipmentCounts(current => ({ ...result.counts, ...current }));
      })
      .catch(error => {
        if (!controller.signal.aborted && error instanceof ApiError && error.status === 401) setSessionExpired(true);
      });
    return () => controller.abort();
  }, [readyIds, sessionExpired, setSessionExpired]);

  return { equipmentCounts, setEquipmentCounts };
}
