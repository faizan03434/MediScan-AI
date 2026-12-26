import { create } from 'zustand';
import adminService from '../services/adminService';
import { clearCsrfToken, getCsrfToken } from '../services/api';
import type { AdminUser } from '../types';

interface AuthState {
  user: AdminUser | null;
  isAuthenticated: boolean;
  isLoading: boolean;
  login: (email: string, password: string) => Promise<void>;
  logout: () => Promise<void>;
  checkAuth: () => Promise<void>;
}

const useAuthStore = create<AuthState>((set) => ({
  user: null,
  isAuthenticated: false,
  isLoading: true,

  login: async (email, password) => {
    set({ isLoading: true });
    try {
      await getCsrfToken();
      const result = await adminService.login(email, password);
      // Antiforgery tokens are bound to the authenticated identity. Drop the
      // pre-login token so the next unsafe request fetches a fresh one.
      clearCsrfToken();
      set({ user: result.user, isAuthenticated: true, isLoading: false });
    } catch (error) {
      set({ isLoading: false });
      throw error;
    }
  },

  logout: async () => {
    try {
      // Fetch a token for the current identity (anonymous if the access cookie
      // has expired) before the CSRF-protected logout request.
      clearCsrfToken();
      await adminService.logout();
    } catch {
      // Local state is still cleared so the user is not stuck.
    }
    clearCsrfToken();
    set({ user: null, isAuthenticated: false, isLoading: false });
  },

  checkAuth: async () => {
    set({ isLoading: true });
    try {
      await getCsrfToken();
      const user = await adminService.me();
      if (user.role !== 'Admin') throw new Error('Admin access required.');
      set({ user, isAuthenticated: true, isLoading: false });
    } catch {
      clearCsrfToken();
      set({ user: null, isAuthenticated: false, isLoading: false });
    }
  },
}));

export default useAuthStore;
