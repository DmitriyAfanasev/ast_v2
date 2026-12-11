export class ApiError extends Error {
  constructor(message: string, public readonly status: number, public readonly detail?: unknown) {
    super(message);
    this.name = 'ApiError';
  }
}

export async function request<T>(url: string, init?: RequestInit): Promise<T> {
  const response = await fetch(url, init);
  if (!response.ok) {
    const detail: unknown = (await response.json().catch(() => null))?.detail;
    throw new ApiError(
      typeof detail === 'string' ? detail : 'Не удалось выполнить запрос',
      response.status,
      detail,
    );
  }
  if (response.status === 204) return undefined as T;
  return response.json();
}
