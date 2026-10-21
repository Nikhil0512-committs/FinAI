import React, { createContext, useContext, useState, useEffect } from 'react';

const API_BASE = import.meta.env.VITE_API_URL || "";

const AuthContext = createContext();

export const AuthProvider = ({ children }) => {
  const [user, setUser] = useState(() => {
    const saved = localStorage.getItem('finai_user');
    if (saved) {
      try {
        return JSON.parse(saved);
      } catch (e) {
        return null;
      }
    }
    return { user_id: 'usr_guest', username: 'Guest Trader', email: 'guest@finai.io' };
  });

  const [token, setToken] = useState(() => localStorage.getItem('finai_token') || null);
  const [isAuthModalOpen, setIsAuthModalOpen] = useState(false);
  const [authLoading, setAuthLoading] = useState(false);

  // Sync and verify user profile with backend on mount if token exists
  useEffect(() => {
    if (!token) return;
    let isMounted = true;
    const fetchMe = async () => {
      try {
        const res = await fetch(`${API_BASE}/api/auth/me`, {
          headers: { 'Authorization': `Bearer ${token}` }
        });
        if (res.ok) {
          const data = await res.json();
          if (data.user && isMounted) {
            setUser(data.user);
            localStorage.setItem('finai_user', JSON.stringify(data.user));
          }
        } else if (res.status === 401) {
          // Token expired, smoothly fallback to guest
          if (isMounted) {
            setUser({ user_id: 'usr_guest', username: 'Guest Trader', email: 'guest@finai.io', isGuest: true });
            setToken(null);
            localStorage.removeItem('finai_user');
            localStorage.removeItem('finai_token');
          }
        }
      } catch (e) {
        // Offline or network error: retain local cache
      }
    };
    fetchMe();
    return () => { isMounted = false; };
  }, [token]);

  const login = async (username, password) => {
    setAuthLoading(true);
    try {
      const res = await fetch(`${API_BASE}/api/auth/login`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ username: username.trim(), password })
      });
      if (res.ok) {
        const data = await res.json();
        setUser(data.user);
        setToken(data.token);
        localStorage.setItem('finai_user', JSON.stringify(data.user));
        localStorage.setItem('finai_token', data.token);
        setIsAuthModalOpen(false);
        setAuthLoading(false);
        return { success: true, user: data.user, token: data.token };
      } else {
        setAuthLoading(false);
        const err = await res.json().catch(() => ({ detail: 'Login failed.' }));
        return { success: false, error: err.detail || 'Invalid credentials' };
      }
    } catch (e) {
      setAuthLoading(false);
      return { success: false, error: e.message || 'Network error logging in.' };
    }
  };

  const register = async (username, email, password) => {
    setAuthLoading(true);
    try {
      const res = await fetch(`${API_BASE}/api/auth/register`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ username: username.trim(), email: email.trim(), password })
      });
      if (res.ok) {
        const data = await res.json();
        setUser(data.user);
        setToken(data.token);
        localStorage.setItem('finai_user', JSON.stringify(data.user));
        localStorage.setItem('finai_token', data.token);
        setIsAuthModalOpen(false);
        setAuthLoading(false);
        return { success: true, user: data.user, token: data.token };
      } else {
        setAuthLoading(false);
        const err = await res.json().catch(() => ({ detail: 'Registration failed.' }));
        return { success: false, error: err.detail || 'Failed to create account' };
      }
    } catch (e) {
      setAuthLoading(false);
      return { success: false, error: e.message || 'Network error registering.' };
    }
  };

  const logout = () => {
    setUser({ user_id: 'usr_guest', username: 'Guest Trader', email: 'guest@finai.io', isGuest: true });
    setToken(null);
    localStorage.removeItem('finai_user');
    localStorage.removeItem('finai_token');
  };

  const refreshUser = async () => {
    if (!token) return;
    try {
      const res = await fetch(`${API_BASE}/api/auth/me`, {
        headers: { 'Authorization': `Bearer ${token}` }
      });
      if (res.ok) {
        const data = await res.json();
        if (data.user) {
          setUser(data.user);
          localStorage.setItem('finai_user', JSON.stringify(data.user));
        }
      }
    } catch (e) {}
  };

  const isAuthenticated = Boolean(user && user.user_id && user.user_id !== 'usr_guest' && !user.isGuest);

  return (
    <AuthContext.Provider
      value={{
        user,
        token,
        userId: user?.user_id || 'usr_guest',
        isAuthenticated,
        authLoading,
        login,
        register,
        logout,
        refreshUser,
        isAuthModalOpen,
        setIsAuthModalOpen
      }}
    >
      {children}
    </AuthContext.Provider>
  );
};

export const useAuth = () => useContext(AuthContext);
