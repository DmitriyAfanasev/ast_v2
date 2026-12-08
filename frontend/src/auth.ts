import { request } from './api';

type LoginResponse = {
  id: string;
  email: string;
};

export type SessionUser = LoginResponse & {
  roles: string[];
  permissions: string[];
};

export const mailHistoryPermission = 'mail.history.read';

export function login(credentials: { email: FormDataEntryValue | null; password: FormDataEntryValue | null }) {
  return request<LoginResponse>('/api/auth/login', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(credentials),
  });
}

export function register(credentials: { email: FormDataEntryValue | null; password: FormDataEntryValue | null }) {
  return request<LoginResponse>('/api/auth/register', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(credentials),
  });
}

export function loadSessionUser() {
  return request<SessionUser>('/api/auth/me');
}

export function logout() {
  return request<{ ok: boolean }>('/api/auth/logout', { method: 'POST' });
}
