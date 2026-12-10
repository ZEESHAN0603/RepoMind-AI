import { create } from 'zustand';
import { APP_CONFIG } from '@/constants/app';
import type { AuthUser, LoginCredentials, RegisterPayload } from '@/types';
import { authService } from '@/services';
import { apiFetch } from '@/services/api/client';

interface AuthState {
  user: AuthUser | null;
  isAuthenticated: boolean;
  isLoading: boolean;
  error: string | null;
  login: (credentials: LoginCredentials) => Promise<void>;
  loginWithGitHub: () => Promise<void>;
  register: (payload: RegisterPayload) => Promise<void>;
  logout: () => Promise<void>;
  updateUser: (
    updates: Partial<Pick<AuthUser, 'name' | 'email' | 'avatarInitials'>>
  ) => void;
  syncUser: () => Promise<void>;
  clearError: () => void;
}

export function buildAvatarInitials(name: string): string {
  const trimmed = name.trim();
  if (!trimmed) return 'RM';
  const parts = trimmed.split(/\s+/);
  if (parts.length === 1) return parts[0].slice(0, 2).toUpperCase();
  return `${parts[0][0] ?? ''}${parts[parts.length - 1][0] ?? ''}`.toUpperCase();
}

function getInitialUser(): AuthUser | null {
  if (typeof window === 'undefined') return null;
  try {
    const raw = window.localStorage.getItem(APP_CONFIG.AUTH_STORAGE_KEY);
    if (!raw || raw === 'signed_out') return null;
    const token = window.localStorage.getItem('repomind_access_token');
    if (!token) return null;
    return JSON.parse(raw) as AuthUser;
  } catch {
    return null;
  }
}

const initialUser = getInitialUser();

export const useAuthStore = create<AuthState>((set, get) => ({
  user: initialUser,
  isAuthenticated: Boolean(initialUser),
  isLoading: false,
  error: null,

  login: async (credentials) => {
    set({ isLoading: true, error: null });
    try {
      const user = await authService.login(credentials);
      if (credentials.rememberMe) {
        window.localStorage.setItem(
          APP_CONFIG.AUTH_STORAGE_KEY,
          JSON.stringify(user)
        );
      } else {
        window.localStorage.removeItem(APP_CONFIG.AUTH_STORAGE_KEY);
      }
      set({ user, isAuthenticated: true, isLoading: false });
    } catch (err) {
      const message =
        err instanceof Error ? err.message : 'Unable to sign in.';
      set({ error: message, isLoading: false });
      throw err;
    }
  },

  loginWithGitHub: async () => {
    set({ isLoading: true, error: null });
    try {
      const user = await authService.loginWithGitHub();
      window.localStorage.setItem(
        APP_CONFIG.AUTH_STORAGE_KEY,
        JSON.stringify(user)
      );
      set({ user, isAuthenticated: true, isLoading: false });
    } catch (err) {
      const message =
        err instanceof Error ? err.message : 'GitHub sign-in failed.';
      set({ error: message, isLoading: false });
      throw err;
    }
  },

  register: async (payload) => {
    set({ isLoading: true, error: null });
    try {
      const user = await authService.register(payload);
      window.localStorage.setItem(
        APP_CONFIG.AUTH_STORAGE_KEY,
        JSON.stringify(user)
      );
      set({ user, isAuthenticated: true, isLoading: false });
    } catch (err) {
      const message =
        err instanceof Error ? err.message : 'Registration failed.';
      set({ error: message, isLoading: false });
      throw err;
    }
  },

  logout: async () => {
    await authService.logout();
    try {
      window.localStorage.setItem(APP_CONFIG.AUTH_STORAGE_KEY, 'signed_out');
    } catch {
      // ignore
    }
    set({ user: null, isAuthenticated: false, error: null });
  },

  updateUser: (updates) => {
    set((state) => {
      if (!state.user) return state;

      const nextName =
        updates.name !== undefined ? updates.name : state.user.name;
      const nextEmail =
        updates.email !== undefined ? updates.email : state.user.email;
      const nextInitials =
        updates.avatarInitials !== undefined
          ? updates.avatarInitials
          : updates.name !== undefined
            ? buildAvatarInitials(nextName)
            : state.user.avatarInitials;

      const nextUser: AuthUser = {
        ...state.user,
        ...updates,
        name: nextName,
        email: nextEmail,
        avatarInitials: nextInitials,
      };

      if (typeof window !== 'undefined') {
        try {
          const raw = window.localStorage.getItem(APP_CONFIG.AUTH_STORAGE_KEY);
          const hasToken = Boolean(
            window.localStorage.getItem('repomind_access_token')
          );
          if ((raw && raw !== 'signed_out') || (hasToken && raw !== 'signed_out')) {
            window.localStorage.setItem(
              APP_CONFIG.AUTH_STORAGE_KEY,
              JSON.stringify(nextUser)
            );
          }
        } catch {
          // ignore storage errors
        }
      }

      return { user: nextUser };
    });
  },

  syncUser: async () => {
    if (typeof window === 'undefined') return;
    try {
      const token = window.localStorage.getItem('repomind_access_token');
      if (!token) return;
      const res = await apiFetch('/auth/me');
      if (!res.ok) return;
      const userData = (await res.json()) as {
        id?: string;
        full_name?: string;
        email?: string;
      };
      if (!userData.full_name && !userData.email) return;

      const current = get().user;
      if (current) {
        get().updateUser({
          ...(userData.full_name ? { name: userData.full_name } : {}),
          ...(userData.email ? { email: userData.email } : {}),
        });
      } else if (userData.id && userData.email) {
        const name = userData.full_name || userData.email.split('@')[0] || 'Developer';
        const nextUser: AuthUser = {
          id: userData.id,
          name,
          email: userData.email,
          avatarInitials: buildAvatarInitials(name),
          provider: 'email',
        };
        set({ user: nextUser, isAuthenticated: true });
      }
    } catch {
      // ignore background sync errors
    }
  },

  clearError: () => set({ error: null }),
}));

if (typeof window !== 'undefined') {
  window.addEventListener('repomind:auth-expired', () => {
    try {
      window.localStorage.removeItem(APP_CONFIG.AUTH_STORAGE_KEY);
      window.localStorage.removeItem('repomind_access_token');
      window.localStorage.removeItem('repomind_refresh_token');
    } catch {
      // ignore
    }
    useAuthStore.setState({
      user: null,
      isAuthenticated: false,
      isLoading: false,
      error: 'Your session has expired. Please sign in again.',
    });
  });
}
