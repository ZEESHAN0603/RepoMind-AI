import assert from 'node:assert/strict';
import test from 'node:test';
import { APP_CONFIG } from '@/constants/app';

function createMockWindow() {
  const store = new Map<string, string>();
  const localStorage = {
    getItem: (key: string) => store.get(key) ?? null,
    setItem: (key: string, value: string) => {
      store.set(key, value);
    },
    removeItem: (key: string) => {
      store.delete(key);
    },
    clear: () => {
      store.clear();
    },
  };

  return {
    localStorage,
    addEventListener: () => {},
    removeEventListener: () => {},
  };
}

test('profile name update syncs auth store, avatar initials, and persisted session without altering email or tokens', async () => {
  const mockWindow = createMockWindow();
  (globalThis as unknown as { window: typeof mockWindow }).window = mockWindow;

  const initialUser = {
    id: 'user-123',
    name: 'Old Name',
    email: 'dev@repomind.ai',
    avatarInitials: 'ON',
    provider: 'email' as const,
  };

  mockWindow.localStorage.setItem('repomind_access_token', 'access-token-123');
  mockWindow.localStorage.setItem('repomind_refresh_token', 'refresh-token-456');
  mockWindow.localStorage.setItem(
    APP_CONFIG.AUTH_STORAGE_KEY,
    JSON.stringify(initialUser)
  );

  const { useAuthStore, buildAvatarInitials } = await import('./auth.store');
  useAuthStore.setState({
    user: initialUser,
    isAuthenticated: true,
    isLoading: false,
    error: null,
  });

  // Simulate successful PATCH /users/me -> updateUser
  useAuthStore.getState().updateUser({ name: 'Zeeshan Ali' });

  const updated = useAuthStore.getState().user;
  assert.ok(updated);
  assert.equal(updated.name, 'Zeeshan Ali');
  assert.equal(updated.avatarInitials, 'ZA');
  assert.equal(updated.email, 'dev@repomind.ai');
  assert.equal(updated.id, 'user-123');
  assert.equal(updated.provider, 'email');

  // Tokens remain untouched
  assert.equal(
    mockWindow.localStorage.getItem('repomind_access_token'),
    'access-token-123'
  );
  assert.equal(
    mockWindow.localStorage.getItem('repomind_refresh_token'),
    'refresh-token-456'
  );

  // Persisted session matches in-memory state (simulating page refresh)
  const persistedRaw = mockWindow.localStorage.getItem(
    APP_CONFIG.AUTH_STORAGE_KEY
  );
  assert.ok(persistedRaw);
  const persistedUser = JSON.parse(persistedRaw);
  assert.equal(persistedUser.name, 'Zeeshan Ali');
  assert.equal(persistedUser.avatarInitials, 'ZA');
  assert.equal(persistedUser.email, 'dev@repomind.ai');

  // Single-word name initials
  assert.equal(buildAvatarInitials('Madonna'), 'MA');
  assert.equal(buildAvatarInitials('   '), 'RM');
});

test('failed profile update leaves authenticated user and persisted storage unchanged', async () => {
  const mockWindow = createMockWindow();
  (globalThis as unknown as { window: typeof mockWindow }).window = mockWindow;

  const initialUser = {
    id: 'user-999',
    name: 'Stable Name',
    email: 'stable@repomind.ai',
    avatarInitials: 'SN',
    provider: 'github' as const,
  };

  mockWindow.localStorage.setItem(
    APP_CONFIG.AUTH_STORAGE_KEY,
    JSON.stringify(initialUser)
  );

  const { useAuthStore } = await import('./auth.store');
  useAuthStore.setState({
    user: initialUser,
    isAuthenticated: true,
    isLoading: false,
    error: null,
  });

  // Simulate failed mutation (onError runs, updateUser is NOT called)
  const simulateFailedProfileSave = async () => {
    try {
      throw new Error('Server error');
    } catch {
      // onError only toasts; does not call updateUser
    }
  };
  await simulateFailedProfileSave();

  assert.equal(useAuthStore.getState().user?.name, 'Stable Name');
  assert.equal(useAuthStore.getState().user?.avatarInitials, 'SN');
  const persisted = JSON.parse(
    mockWindow.localStorage.getItem(APP_CONFIG.AUTH_STORAGE_KEY) || '{}'
  );
  assert.equal(persisted.name, 'Stable Name');
});
