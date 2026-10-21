import React, { useState, useEffect } from 'react';
import { Link, useNavigate } from 'react-router-dom';
import { motion } from 'framer-motion';
import { useAuth } from '../context/AuthContext';
import { useTrading } from '../context/TradingContext';
import { User, Lock, Mail, ArrowRight, ShieldCheck, CheckCircle2, Sparkles, Terminal, Cpu } from 'lucide-react';

export const LoginPage = () => {
  const { user, login, register, isAuthenticated } = useAuth();
  const { refreshUserData } = useTrading() || {};
  const navigate = useNavigate();

  const [mode, setMode] = useState('login'); // 'login' | 'signup'
  const [username, setUsername] = useState('');
  const [email, setEmail] = useState('');
  const [password, setPassword] = useState('');
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState(null);
  const [success, setSuccess] = useState(null);

  useEffect(() => {
    window.scrollTo(0, 0);
    if (isAuthenticated) {
      navigate('/dashboard');
    }
  }, [isAuthenticated, navigate]);

  const handleSubmit = async (e) => {
    if (e) e.preventDefault();
    setError(null);
    setSuccess(null);
    setLoading(true);

    if (mode === 'login') {
      const res = await login(username, password);
      setLoading(false);
      if (res.success) {
        setSuccess('Authentication successful. Loading portfolio telemetry...');
        if (refreshUserData && res.token) {
          refreshUserData(res.token);
        }
        setTimeout(() => {
          navigate('/dashboard');
        }, 300);
      } else {
        setError(res.error || 'Invalid credentials');
      }
    } else {
      if (!email.includes('@')) {
        setError('Please enter a valid email address.');
        setLoading(false);
        return;
      }
      const res = await register(username, email, password);
      setLoading(false);
      if (res.success) {
        setSuccess('Account created! Entering FinAI environment...');
        if (refreshUserData && res.token) {
          refreshUserData(res.token);
        }
        setTimeout(() => {
          navigate('/dashboard');
        }, 300);
      } else {
        setError(res.error || 'Failed to create account');
      }
    }
  };

  const handleQuickDemo = async () => {
    setError(null);
    setLoading(true);
    const demoUser = 'demo_trader';
    const demoPass = 'finai2026';
    const res = await login(demoUser, demoPass);
    if (res.success) {
      setSuccess('Signed in as Demo Trader. Entering workspace...');
      if (refreshUserData && res.token) refreshUserData(res.token);
      setTimeout(() => navigate('/dashboard'), 200);
    } else {
      setLoading(false);
      setError(res.error || 'Authentication error. Please try again.');
    }
  };

  return (
    <div className="min-h-[85vh] flex flex-col items-center justify-center pt-8 pb-20 px-4">
      <motion.div 
        initial={{ opacity: 0, y: 16 }}
        animate={{ opacity: 1, y: 0 }}
        transition={{ duration: 0.35, ease: 'easeOut' }}
        className="w-full max-w-md"
      >
        {/* Terminal Badge Header */}
        <div className="text-center mb-6 space-y-2">
          <div className="inline-flex items-center gap-2 px-3 py-1 rounded-full bg-cyan-950/60 border border-cyan-800/60 text-[10px] font-mono text-cyan-400 font-bold uppercase tracking-widest">
            <Cpu className="w-3.5 h-3.5 text-cyan-400 animate-pulse" />
            <span>FinAI Terminal Gateway</span>
          </div>
          <h1 className="text-3xl font-black tracking-tight text-white font-sans">
            {mode === 'login' ? 'Sign In to FinAI' : 'Create Trader Account'}
          </h1>
          <p className="text-xs text-gray-400 font-sans max-w-xs mx-auto">
            {mode === 'login'
              ? 'Access real-time behavioral diagnostics, portfolio analytics, and paper trading.'
              : 'Deploy your personal quantitative trading workspace with zero capital at risk.'}
          </p>
        </div>

        {/* Card Box */}
        <div className="bg-[#090e1c]/90 border border-slate-800/90 rounded-2xl shadow-2xl p-6 sm:p-8 backdrop-blur-xl space-y-6">
          
          {/* Tabs */}
          <div className="grid grid-cols-2 gap-1 bg-slate-950 p-1 rounded-xl border border-slate-800/80 text-xs font-mono font-bold">
            <button
              type="button"
              onClick={() => { setMode('login'); setError(null); }}
              className={`py-2 rounded-lg transition-all ${mode === 'login' ? 'bg-[#00E6A8] text-black shadow-md font-black' : 'text-slate-400 hover:text-slate-200'}`}
            >
              Sign In
            </button>
            <button
              type="button"
              onClick={() => { setMode('signup'); setError(null); }}
              className={`py-2 rounded-lg transition-all ${mode === 'signup' ? 'bg-[#00E6A8] text-black shadow-md font-black' : 'text-slate-400 hover:text-slate-200'}`}
            >
              Create Account
            </button>
          </div>

          {/* Quick Demo Access Bar */}
          <button
            type="button"
            onClick={handleQuickDemo}
            disabled={loading}
            className="w-full flex items-center justify-between px-3.5 py-2.5 rounded-xl bg-cyan-950/40 border border-cyan-700/60 text-cyan-300 hover:bg-cyan-900/50 hover:border-cyan-500 transition-all text-xs font-mono group"
          >
            <div className="flex items-center gap-2">
              <Sparkles className="w-4 h-4 text-[#00E6A8] shrink-0" />
              <span className="font-semibold text-slate-100">1-Click Demo Trader Access</span>
            </div>
            <span className="text-[10px] text-[#00E6A8] uppercase tracking-widest font-black group-hover:translate-x-0.5 transition-transform">Instant Sign In →</span>
          </button>

          {/* Status Messages */}
          {error && (
            <motion.div 
              initial={{ opacity: 0, y: -4 }} 
              animate={{ opacity: 1, y: 0 }}
              className="p-3 bg-rose-950/70 border border-rose-800/80 text-rose-300 text-xs rounded-xl font-medium"
            >
              {error}
            </motion.div>
          )}

          {success && (
            <motion.div 
              initial={{ opacity: 0, y: -4 }} 
              animate={{ opacity: 1, y: 0 }}
              className="p-3 bg-emerald-950/70 border border-emerald-800/80 text-emerald-300 text-xs rounded-xl font-medium flex items-center gap-2"
            >
              <CheckCircle2 className="h-4 w-4 shrink-0 text-[#00E6A8]" />
              <span>{success}</span>
            </motion.div>
          )}

          {/* Form */}
          <form onSubmit={handleSubmit} className="space-y-4" autoComplete="on">
            <div className="space-y-1.5">
              <label htmlFor="login-username" className="text-[10px] font-mono font-bold text-slate-400 uppercase tracking-wider">
                {mode === 'login' ? 'Username or Email' : 'Trader Username'}
              </label>
              <div className="relative">
                <User className="absolute left-3.5 top-3 h-4 w-4 text-slate-500" />
                <input
                  type="text"
                  id="login-username"
                  name="username"
                  required
                  autoComplete="username"
                  placeholder={mode === 'login' ? 'e.g. demo_trader or Nikhil' : 'e.g. nikhil_trader'}
                  value={username}
                  onChange={(e) => setUsername(e.target.value)}
                  className="w-full bg-slate-950 border border-slate-800 text-xs text-slate-100 pl-10 pr-4 py-2.5 rounded-xl focus:outline-none focus:border-[#00E6A8] font-mono transition-colors"
                />
              </div>
            </div>

            {mode === 'signup' && (
              <motion.div 
                initial={{ opacity: 0, height: 0 }} 
                animate={{ opacity: 1, height: 'auto' }} 
                className="space-y-1.5"
              >
                <label htmlFor="login-email" className="text-[10px] font-mono font-bold text-slate-400 uppercase tracking-wider">Email Address</label>
                <div className="relative">
                  <Mail className="absolute left-3.5 top-3 h-4 w-4 text-slate-500" />
                  <input
                    type="email"
                    id="login-email"
                    name="email"
                    required
                    autoComplete="email"
                    placeholder="e.g. nikhil@gmail.com"
                    value={email}
                    onChange={(e) => setEmail(e.target.value)}
                    className="w-full bg-slate-950 border border-slate-800 text-xs text-slate-100 pl-10 pr-4 py-2.5 rounded-xl focus:outline-none focus:border-[#00E6A8] font-mono transition-colors"
                  />
                </div>
              </motion.div>
            )}

            <div className="space-y-1.5">
              <label htmlFor="login-password" className="text-[10px] font-mono font-bold text-slate-400 uppercase tracking-wider">Password</label>
              <div className="relative">
                <Lock className="absolute left-3.5 top-3 h-4 w-4 text-slate-500" />
                <input
                  type="password"
                  id="login-password"
                  name="password"
                  required
                  autoComplete={mode === 'login' ? 'current-password' : 'new-password'}
                  placeholder="••••••••••••"
                  value={password}
                  onChange={(e) => setPassword(e.target.value)}
                  className="w-full bg-slate-950 border border-slate-800 text-xs text-slate-100 pl-10 pr-4 py-2.5 rounded-xl focus:outline-none focus:border-[#00E6A8] font-mono transition-colors"
                />
              </div>
            </div>

            <button
              type="submit"
              disabled={loading}
              className="w-full flex items-center justify-center gap-2 py-3 px-4 rounded-xl bg-[#00E6A8] hover:bg-[#00c993] text-black font-extrabold text-xs tracking-wider uppercase transition-all shadow-lg shadow-[#00E6A8]/20 disabled:opacity-60"
            >
              {loading ? (
                <span className="animate-pulse">Authenticating with FinAI Cloud...</span>
              ) : (
                <>
                  <span>{mode === 'login' ? 'Sign In to Workspace' : 'Initialize Account'}</span>
                  <ArrowRight className="h-4 w-4" />
                </>
              )}
            </button>
          </form>

          {/* Footer security badge */}
          <div className="pt-3 border-t border-slate-800/60 flex items-center justify-center gap-1.5 text-[10px] text-slate-500 font-mono">
            <ShieldCheck className="h-3.5 w-3.5 text-emerald-400 shrink-0" />
            <span>Encrypted local session token • SEBI Behavioral Audit Compliant</span>
          </div>
        </div>

        <div className="mt-6 text-center">
          <Link 
            to="/"
            className="text-[11px] font-mono text-gray-500 hover:text-gray-300 uppercase tracking-widest transition-colors"
          >
            ← Return to Home Overview
          </Link>
        </div>
      </motion.div>
    </div>
  );
};
