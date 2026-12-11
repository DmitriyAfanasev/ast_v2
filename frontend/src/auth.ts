import { request } from './api';

type LoginResponse = {
  id: string;
  email: string;
};

export type SessionUser = LoginResponse & {
  roles: string[];
  permissions: string[];
};

export type AccountProfile = {
  first_name: string | null;
  last_name: string | null;
  middle_name: string | null;
  phone: string | null;
  telegram: string | null;
  max_contact: string | null;
};

export const mailHistoryPermission = 'mail.history.read';
export const profileSetupHash = '#complete-profile';

export function login(credentials: { email: FormDataEntryValue | null; password: FormDataEntryValue | null }) {
  return request<LoginResponse>('/api/auth/login', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(credentials),
  });
}

export function register(email: FormDataEntryValue | null) {
  return request<LoginResponse>('/api/auth/register', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ email }),
  });
}

export function resendVerification(email: FormDataEntryValue | null) {
  return request<{ ok: boolean }>('/api/auth/resend-verification', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ email }),
  });
}

export function confirmEmail(token: string, password: FormDataEntryValue | null) {
  return request<{ ok: boolean }>('/api/auth/confirm-email', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ token, password }),
  });
}

export function requestPasswordReset(email: string) {
  return request<{ ok: boolean }>('/api/auth/request-password-reset', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ email }),
  });
}

export function resetPassword(token: string, password: FormDataEntryValue | null) {
  return request<{ ok: boolean }>('/api/auth/reset-password', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ token, password }),
  });
}

export function loadSessionUser() {
  return request<SessionUser>('/api/auth/me');
}

export function loadProfile() {
  return request<AccountProfile>('/api/auth/profile');
}

export function saveProfile(profile: AccountProfile) {
  return request<AccountProfile>('/api/auth/profile', {
    method: 'PUT',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(profile),
  });
}

export function logout() {
  return request<{ ok: boolean }>('/api/auth/logout', { method: 'POST' });
}
