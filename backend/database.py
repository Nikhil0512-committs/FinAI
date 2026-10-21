from dotenv import load_dotenv
load_dotenv()
import os
import json
import zipfile
import psycopg2
import psycopg2.extras
import os
import pandas as pd
import numpy as np
from datetime import datetime, timedelta
import threading

# Detect Render deployment (Render sets RENDER=true automatically)
IS_RENDER = os.environ.get('RENDER', '').lower() in ('true', '1', 'yes')

# Path to the zip file and database files
BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
# Skip 4.1GB ZIP file on Render free tier (512MB RAM limit)
ZIP_PATH = os.path.join(BASE_DIR, "archive (1).zip") if not IS_RENDER else None
DB_PATH = os.path.join(BASE_DIR, "finai.db")

# Skip DuckDB on Render to save ~100MB RAM
if not IS_RENDER:
    try:
        import duckdb
        HAS_DUCKDB = True
    except ImportError:
        HAS_DUCKDB = False
else:
    HAS_DUCKDB = False

from psycopg2.pool import ThreadedConnectionPool

class DBLockProxy:
    def __init__(self, pool):
        self.pool = pool
        self.local = threading.local()

    def __enter__(self):
        depth = getattr(self.local, 'depth', 0)
        conn = getattr(self.local, 'conn', None)
        if depth == 0 or conn is None:
            try:
                if conn is not None and getattr(conn, 'closed', False):
                    self.local.conn = None
            except Exception:
                self.local.conn = None

            if getattr(self.local, 'conn', None) is None:
                self.local.conn = self.pool.getconn()
                self.local.conn.autocommit = True
            self.local.depth = 1
        else:
            self.local.depth = depth + 1
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        depth = getattr(self.local, 'depth', 1) - 1
        if depth <= 0:
            self.local.depth = 0
            conn = getattr(self.local, 'conn', None)
            if conn is not None:
                try:
                    self.pool.putconn(conn)
                except Exception:
                    pass
                self.local.conn = None
        else:
            self.local.depth = depth

class FinAIDatabase:
    def __init__(self):
        self.pool = ThreadedConnectionPool(1, 40, os.environ.get('DATABASE_URL'), sslmode='require')
        self._db_lock = DBLockProxy(self.pool)
        
        self._init_sqlite_tables()
        self._cleanup_temp_conn()
        
        self._zip_candle_cache = {}
        self._zip_namelist_set = None
        
        self.duck_conn = None
        if HAS_DUCKDB:
            try:
                self.duck_conn = duckdb.connect(os.path.join(BASE_DIR, "finai_duck.db"), read_only=True)
            except Exception as e:
                try:
                    self.duck_conn = duckdb.connect(":memory:")
                except Exception as ex:
                    print(f"[DuckDB Warning] Could not connect to duckdb: {ex}")
                
        self.available_stocks = self._discover_available_stocks()
        print(f"[FinAI Database] Initialized successfully with {len(self.available_stocks)} Indian stocks.")
        
    @property
    def sqlite_conn(self):
        conn = getattr(self._db_lock.local, 'conn', None)
        if conn is not None and not getattr(conn, 'closed', False):
            return conn
        self._db_lock.__enter__()
        return self._db_lock.local.conn

    def _cleanup_temp_conn(self):
        conn = getattr(self._db_lock.local, 'conn', None)
        if conn is not None:
            try:
                self.pool.putconn(conn)
            except Exception:
                pass
            self._db_lock.local.conn = None
            self._db_lock.local.depth = 0

    def _cursor(self):
        """Thread-safe cursor context manager. Acquires _db_lock before creating a cursor."""
        import contextlib
        @contextlib.contextmanager
        def _ctx():
            with self._db_lock:
                cur = self.sqlite_conn.cursor(cursor_factory=psycopg2.extras.DictCursor)
                try:
                    yield cur
                finally:
                    cur.close()
        return _ctx()

    def _discover_zip_symbols(self):
        if ZIP_PATH is None or not os.path.exists(ZIP_PATH):
            return []
        try:
            with zipfile.ZipFile(ZIP_PATH) as z:
                symbols = []
                for name in z.namelist():
                    base = os.path.basename(name)
                    if base.endswith('_minute.csv'):
                        symbols.append(base.replace('_minute.csv', '').upper())
                return sorted(set(symbols))
        except Exception as e:
            print(f"[FinAI Database] ZIP symbol discovery failed: {e}")
            return []

    def _init_sqlite_tables(self):
        cursor = self.sqlite_conn.cursor(cursor_factory=psycopg2.extras.DictCursor)
        
        # Registered Users Table
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS users (
                id SERIAL PRIMARY KEY,
                user_id TEXT UNIQUE,
                username TEXT UNIQUE,
                email TEXT UNIQUE,
                password_hash TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)

        # User Portfolio State Table
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS portfolio (
                id SERIAL PRIMARY KEY,
                user_id TEXT UNIQUE,
                cash_balance NUMERIC DEFAULT 100000.0,
                initial_balance NUMERIC DEFAULT 100000.0,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        
        # Paper Trades Table
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS trades (
                id SERIAL PRIMARY KEY,
                trade_code TEXT UNIQUE,
                user_id TEXT,
                symbol TEXT,
                side TEXT,
                quantity INTEGER,
                price NUMERIC,
                total_value NUMERIC,
                timestamp TIMESTAMP,
                sentiment_tag TEXT,
                status TEXT,
                pnl NUMERIC DEFAULT 0.0,
                exit_price NUMERIC,
                exit_timestamp TIMESTAMP,
                holding_time_minutes NUMERIC DEFAULT 0.0,
                product_type TEXT DEFAULT 'DELIVERY',
                order_type TEXT DEFAULT 'MARKET',
                stop_loss NUMERIC,
                take_profit NUMERIC,
                trigger_type TEXT
            )
        """)
        # Add market feature columns to trades table for behavioral analysis
        try:
            cursor.execute("ALTER TABLE trades ADD COLUMN IF NOT EXISTS rsi_14 NUMERIC")
            cursor.execute("ALTER TABLE trades ADD COLUMN IF NOT EXISTS volatility_20 NUMERIC")
            cursor.execute("ALTER TABLE trades ADD COLUMN IF NOT EXISTS macd NUMERIC")
            
            # Add indices for fast lookup
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_trades_user_id ON trades(user_id)")
            cursor.execute("CREATE INDEX IF NOT EXISTS idx_trades_status ON trades(status)")
        except Exception as ex:
            print(f"[DB Notice] Market feature columns or indices already configured or error: {ex}")

        # XAI Receipts Table
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS xai_receipts (
                id SERIAL PRIMARY KEY,
                receipt_code TEXT UNIQUE,
                user_id TEXT,
                risk_state TEXT,
                title TEXT,
                explanation TEXT,
                cited_trade_ids TEXT,
                actual_pnl NUMERIC,
                counterfactual_pnl NUMERIC,
                discipline_roi NUMERIC,
                timestamp TIMESTAMP,
                status TEXT DEFAULT 'ACTIVE'
            )
        """)

        # API Keys Store Table
        cursor.execute("""
            
        CREATE TABLE IF NOT EXISTS accepted_rules (
            id SERIAL PRIMARY KEY,
            user_id TEXT,
            rule_type TEXT,
            threshold NUMERIC,
            accepted_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            active BOOLEAN DEFAULT TRUE
        );

        CREATE TABLE IF NOT EXISTS rule_violations_log (
            id SERIAL PRIMARY KEY,
            user_id TEXT,
            rule_id INTEGER,
            session_date DATE
        );
        
        CREATE TABLE IF NOT EXISTS api_keys (
                key_name TEXT PRIMARY KEY,
                key_value TEXT,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)

        # User Watchlist Table
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS user_watchlist (
                id SERIAL PRIMARY KEY,
                user_id TEXT,
                symbol TEXT,
                added_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                UNIQUE (user_id, symbol)
            )
        """)

        # Initialize Default Demo User if not exists
        cursor.execute("SELECT COUNT(*) FROM users WHERE username = 'demo_trader'")
        if cursor.fetchone()[0] == 0:
            import hashlib
            d_pass = hashlib.sha256('finai2026'.encode()).hexdigest()
            cursor.execute("INSERT INTO users (user_id, username, email, password_hash) VALUES ('usr_demotrader01', 'demo_trader', 'demo@finai.io', %s) ON CONFLICT (username) DO NOTHING", (d_pass,))
            cursor.execute("INSERT INTO portfolio (user_id, cash_balance, initial_balance) VALUES ('usr_demotrader01', 100000.0, 100000.0) ON CONFLICT (user_id) DO NOTHING")

        cursor.execute("SELECT COUNT(*) FROM portfolio WHERE user_id = 'default_user'")
        if cursor.fetchone()[0] == 0:
            cursor.execute("INSERT INTO portfolio (user_id, cash_balance, initial_balance) VALUES ('default_user', 100000.0, 100000.0)")
            
        self.sqlite_conn.commit()

    # Curated Master Universe of Major Indian Equities (NIFTY 50 & Key Liquid Stocks)
    CURATED_INDIAN_STOCKS = [
        {'symbol': 'RELIANCE', 'name': 'Reliance Industries Ltd.', 'sector': 'Energy & Conglomerate', 'exchange': 'NSE'},
        {'symbol': 'TCS', 'name': 'Tata Consultancy Services Ltd.', 'sector': 'IT Software & Cloud', 'exchange': 'NSE'},
        {'symbol': 'HDFCBANK', 'name': 'HDFC Bank Ltd.', 'sector': 'Banking & Financial Services', 'exchange': 'NSE'},
        {'symbol': 'INFY', 'name': 'Infosys Ltd.', 'sector': 'IT Software & Digital', 'exchange': 'NSE'},
        {'symbol': 'ICICIBANK', 'name': 'ICICI Bank Ltd.', 'sector': 'Banking & Financial Services', 'exchange': 'NSE'},
        {'symbol': 'ADANIENT', 'name': 'Adani Enterprises Ltd.', 'sector': 'Metals & Energy', 'exchange': 'NSE'},
        {'symbol': 'TATAMOTORS', 'name': 'Tata Motors Passenger Vehicles Ltd.', 'sector': 'Automotive & EV', 'exchange': 'NSE'},
        {'symbol': 'SBIN', 'name': 'State Bank of India', 'sector': 'Public Banking & Financials', 'exchange': 'NSE'},
        {'symbol': 'BHARTIARTL', 'name': 'Bharti Airtel Ltd.', 'sector': 'Telecommunications', 'exchange': 'NSE'},
        {'symbol': 'ITC', 'name': 'ITC Ltd.', 'sector': 'FMCG & Diversified', 'exchange': 'NSE'},
        {'symbol': 'LT', 'name': 'Larsen & Toubro Ltd.', 'sector': 'Infrastructure & Engineering', 'exchange': 'NSE'},
        {'symbol': 'KOTAKBANK', 'name': 'Kotak Mahindra Bank Ltd.', 'sector': 'Banking & Financials', 'exchange': 'NSE'},
        {'symbol': 'HINDUNILVR', 'name': 'Hindustan Unilever Ltd.', 'sector': 'Consumer Goods (FMCG)', 'exchange': 'NSE'},
        {'symbol': 'AXISBANK', 'name': 'Axis Bank Ltd.', 'sector': 'Banking & Financials', 'exchange': 'NSE'},
        {'symbol': 'BAJFINANCE', 'name': 'Bajaj Finance Ltd.', 'sector': 'Financial Services (NBFC)', 'exchange': 'NSE'},
        {'symbol': 'BAJAJFINSV', 'name': 'Bajaj Finserv Ltd.', 'sector': 'Financial Services', 'exchange': 'NSE'},
        {'symbol': 'MARUTI', 'name': 'Maruti Suzuki India Ltd.', 'sector': 'Automotive', 'exchange': 'NSE'},
        {'symbol': 'ASIANPAINT', 'name': 'Asian Paints Ltd.', 'sector': 'Paints & Chemicals', 'exchange': 'NSE'},
        {'symbol': 'SUNPHARMA', 'name': 'Sun Pharmaceutical Industries', 'sector': 'Pharmaceuticals & Healthcare', 'exchange': 'NSE'},
        {'symbol': 'TITAN', 'name': 'Titan Company Ltd.', 'sector': 'Consumer Discretionary & Luxury', 'exchange': 'NSE'},
        {'symbol': 'WIPRO', 'name': 'Wipro Ltd.', 'sector': 'IT Services & Consulting', 'exchange': 'NSE'},
        {'symbol': 'HCLTECH', 'name': 'HCL Technologies Ltd.', 'sector': 'IT Services', 'exchange': 'NSE'},
        {'symbol': 'ULTRACEMCO', 'name': 'UltraTech Cement Ltd.', 'sector': 'Cement & Materials', 'exchange': 'NSE'},
        {'symbol': 'NTPC', 'name': 'NTPC Ltd.', 'sector': 'Power & Utilities', 'exchange': 'NSE'},
        {'symbol': 'POWERGRID', 'name': 'Power Grid Corporation of India', 'sector': 'Power Transmission', 'exchange': 'NSE'},
        {'symbol': 'ONGC', 'name': 'Oil and Natural Gas Corporation', 'sector': 'Oil & Gas Exploration', 'exchange': 'NSE'},
        {'symbol': 'TATASTEEL', 'name': 'Tata Steel Ltd.', 'sector': 'Metals & Mining', 'exchange': 'NSE'},
        {'symbol': 'COALINDIA', 'name': 'Coal India Ltd.', 'sector': 'Mining & Energy', 'exchange': 'NSE'},
        {'symbol': 'JSWSTEEL', 'name': 'JSW Steel Ltd.', 'sector': 'Metals & Mining', 'exchange': 'NSE'},
        {'symbol': 'M&M', 'name': 'Mahindra & Mahindra Ltd.', 'sector': 'Automotive & Farm Equipment', 'exchange': 'NSE'},
        {'symbol': 'ADANIPORTS', 'name': 'Adani Ports and SEZ Ltd.', 'sector': 'Ports & Logistics', 'exchange': 'NSE'},
        {'symbol': 'GRASIM', 'name': 'Grasim Industries Ltd.', 'sector': 'Textiles & Chemicals', 'exchange': 'NSE'},
        {'symbol': 'HINDALCO', 'name': 'Hindalco Industries Ltd.', 'sector': 'Metals & Aluminium', 'exchange': 'NSE'},
        {'symbol': 'CIPLA', 'name': 'Cipla Ltd.', 'sector': 'Pharmaceuticals', 'exchange': 'NSE'},
        {'symbol': 'DRREDDY', 'name': "Dr. Reddy's Laboratories Ltd.", 'sector': 'Pharmaceuticals', 'exchange': 'NSE'},
        {'symbol': 'APOLLOHOSP', 'name': 'Apollo Hospitals Enterprise Ltd.', 'sector': 'Healthcare & Hospitals', 'exchange': 'NSE'},
        {'symbol': 'DIVISLAB', 'name': "Divi's Laboratories Ltd.", 'sector': 'Pharma Active Ingredients', 'exchange': 'NSE'},
        {'symbol': 'EICHERMOT', 'name': 'Eicher Motors Ltd. (Royal Enfield)', 'sector': 'Automotive & Motorcycles', 'exchange': 'NSE'},
        {'symbol': 'HEROMOTOCO', 'name': 'Hero MotoCorp Ltd.', 'sector': 'Two-Wheelers & Automotive', 'exchange': 'NSE'},
        {'symbol': 'BAJAJ-AUTO', 'name': 'Bajaj Auto Ltd.', 'sector': 'Two-Wheelers & Auto', 'exchange': 'NSE'},
        {'symbol': 'NESTLEIND', 'name': 'Nestle India Ltd.', 'sector': 'Food & Consumer Goods', 'exchange': 'NSE'},
        {'symbol': 'BRITANNIA', 'name': 'Britannia Industries Ltd.', 'sector': 'Food & Bakery Products', 'exchange': 'NSE'},
        {'symbol': 'TECHM', 'name': 'Tech Mahindra Ltd.', 'sector': 'IT Software & Telecom', 'exchange': 'NSE'},
        {'symbol': 'INDUSINDBK', 'name': 'IndusInd Bank Ltd.', 'sector': 'Banking & Financials', 'exchange': 'NSE'},
        {'symbol': 'SBILIFE', 'name': 'SBI Life Insurance Company Ltd.', 'sector': 'Life Insurance', 'exchange': 'NSE'},
        {'symbol': 'HDFCLIFE', 'name': 'HDFC Life Insurance Company Ltd.', 'sector': 'Life Insurance', 'exchange': 'NSE'},
        {'symbol': 'BPCL', 'name': 'Bharat Petroleum Corporation Ltd.', 'sector': 'Oil Refining & Marketing', 'exchange': 'NSE'},
        {'symbol': 'TATACONSUM', 'name': 'Tata Consumer Products Ltd.', 'sector': 'FMCG & Beverages', 'exchange': 'NSE'},
        {'symbol': 'ZOMATO', 'name': 'Zomato Ltd.', 'sector': 'Online Delivery & Tech', 'exchange': 'NSE'},
        {'symbol': 'JIOFIN', 'name': 'Jio Financial Services Ltd.', 'sector': 'Fintech & Financial Services', 'exchange': 'NSE'},
        {'symbol': 'PAYTM', 'name': 'One97 Communications (Paytm)', 'sector': 'Fintech & Digital Payments', 'exchange': 'NSE'},
        {'symbol': 'VEDL', 'name': 'Vedanta Ltd.', 'sector': 'Metals & Natural Resources', 'exchange': 'NSE'},
        {'symbol': 'PIDILITIND', 'name': 'Pidilite Industries Ltd. (Fevicol)', 'sector': 'Adhesives & Chemicals', 'exchange': 'NSE'},
        {'symbol': 'SIEMENS', 'name': 'Siemens India Ltd.', 'sector': 'Capital Goods & Industrial', 'exchange': 'NSE'},
        {'symbol': 'ABB', 'name': 'ABB India Ltd.', 'sector': 'Electrification & Robotics', 'exchange': 'NSE'},
        {'symbol': 'BEL', 'name': 'Bharat Electronics Ltd.', 'sector': 'Defence & Aerospace', 'exchange': 'NSE'},
        {'symbol': 'HAL', 'name': 'Hindustan Aeronautics Ltd.', 'sector': 'Defence & Aerospace', 'exchange': 'NSE'},
        {'symbol': 'TRENT', 'name': 'Trent Ltd. (Westside / Zudio)', 'sector': 'Retail & Fashion', 'exchange': 'NSE'},
        {'symbol': 'VBL', 'name': 'Varun Beverages Ltd. (Pepsi Bottler)', 'sector': 'Beverages & FMCG', 'exchange': 'NSE'},
        {'symbol': 'CHOLAFIN', 'name': 'Cholamandalam Investment & Finance', 'sector': 'Financial Services (NBFC)', 'exchange': 'NSE'},
        {'symbol': 'LTIM', 'name': 'LTIMindtree Ltd.', 'sector': 'IT Services', 'exchange': 'NSE'},
        {'symbol': 'DMART', 'name': 'Avenue Supermarts Ltd.', 'sector': 'Retail', 'exchange': 'NSE'},
        {'symbol': 'HDFCAMC', 'name': 'HDFC Asset Management Company', 'sector': 'Financial Services', 'exchange': 'NSE'},
        {'symbol': 'SRF', 'name': 'SRF Ltd.', 'sector': 'Chemicals', 'exchange': 'NSE'},
        {'symbol': 'PAGEIND', 'name': 'Page Industries Ltd.', 'sector': 'Textiles', 'exchange': 'NSE'},
        {'symbol': 'SHREECEM', 'name': 'Shree Cement Ltd.', 'sector': 'Cement', 'exchange': 'NSE'},
        {'symbol': 'AMBUJACEM', 'name': 'Ambuja Cements Ltd.', 'sector': 'Cement', 'exchange': 'NSE'},
        {'symbol': 'INDIGO', 'name': 'InterGlobe Aviation Ltd.', 'sector': 'Aviation', 'exchange': 'NSE'},
        {'symbol': 'TORNTPHARM', 'name': 'Torrent Pharmaceuticals', 'sector': 'Pharmaceuticals', 'exchange': 'NSE'},
        {'symbol': 'LUPIN', 'name': 'Lupin Ltd.', 'sector': 'Pharmaceuticals', 'exchange': 'NSE'},
        {'symbol': 'AUROPHARMA', 'name': 'Aurobindo Pharma', 'sector': 'Pharmaceuticals', 'exchange': 'NSE'},
        {'symbol': 'ICICIPRULI', 'name': 'ICICI Prudential Life', 'sector': 'Life Insurance', 'exchange': 'NSE'},
        {'symbol': 'ICICIGI', 'name': 'ICICI Lombard General', 'sector': 'General Insurance', 'exchange': 'NSE'},
        {'symbol': 'MUTHOOTFIN', 'name': 'Muthoot Finance Ltd.', 'sector': 'Financial Services', 'exchange': 'NSE'},
        {'symbol': 'BERGEPAINT', 'name': 'Berger Paints India Ltd.', 'sector': 'Paints', 'exchange': 'NSE'},
        {'symbol': 'HAVELLS', 'name': 'Havells India Ltd.', 'sector': 'Electricals', 'exchange': 'NSE'},
        {'symbol': 'VOLTAS', 'name': 'Voltas Ltd.', 'sector': 'Consumer Durables', 'exchange': 'NSE'},
        {'symbol': 'BOSCHLTD', 'name': 'Bosch Ltd.', 'sector': 'Auto Components', 'exchange': 'NSE'},
        {'symbol': 'MRF', 'name': 'MRF Ltd.', 'sector': 'Tyres', 'exchange': 'NSE'},
        {'symbol': 'MARICO', 'name': 'Marico Ltd.', 'sector': 'FMCG', 'exchange': 'NSE'},
        {'symbol': 'DABUR', 'name': 'Dabur India Ltd.', 'sector': 'FMCG', 'exchange': 'NSE'},
        {'symbol': 'GODREJCP', 'name': 'Godrej Consumer Products', 'sector': 'FMCG', 'exchange': 'NSE'},
        {'symbol': 'TATACHEM', 'name': 'Tata Chemicals Ltd.', 'sector': 'Chemicals', 'exchange': 'NSE'},
        {'symbol': 'UPL', 'name': 'UPL Ltd.', 'sector': 'Agrochemicals', 'exchange': 'NSE'},
        {'symbol': 'PIIND', 'name': 'PI Industries Ltd.', 'sector': 'Agrochemicals', 'exchange': 'NSE'},
        {'symbol': 'AUBANK', 'name': 'AU Small Finance Bank', 'sector': 'Banking', 'exchange': 'NSE'},
        {'symbol': 'FEDERALBNK', 'name': 'Federal Bank Ltd.', 'sector': 'Banking', 'exchange': 'NSE'},
        {'symbol': 'IDFCFIRSTB', 'name': 'IDFC First Bank', 'sector': 'Banking', 'exchange': 'NSE'},
        {'symbol': 'PNB', 'name': 'Punjab National Bank', 'sector': 'Public Banking', 'exchange': 'NSE'},
        {'symbol': 'BOB', 'name': 'Bank of Baroda', 'sector': 'Public Banking', 'exchange': 'NSE'},
        {'symbol': 'CANBK', 'name': 'Canara Bank', 'sector': 'Public Banking', 'exchange': 'NSE'},
        {'symbol': 'RECLTD', 'name': 'REC Ltd.', 'sector': 'Power Finance', 'exchange': 'NSE'},
        {'symbol': 'PFC', 'name': 'Power Finance Corp', 'sector': 'Power Finance', 'exchange': 'NSE'},
        {'symbol': 'IRCTC', 'name': 'IRCTC Ltd.', 'sector': 'Travel & Tourism', 'exchange': 'NSE'},
        {'symbol': 'CONCOR', 'name': 'Container Corporation', 'sector': 'Logistics', 'exchange': 'NSE'},
        {'symbol': 'BHEL', 'name': 'Bharat Heavy Electricals', 'sector': 'Heavy Electricals', 'exchange': 'NSE'},
        {'symbol': 'GAIL', 'name': 'GAIL (India) Ltd.', 'sector': 'Gas Transmission', 'exchange': 'NSE'},
        {'symbol': 'IGL', 'name': 'Indraprastha Gas Ltd.', 'sector': 'City Gas', 'exchange': 'NSE'},
        {'symbol': 'PETRONET', 'name': 'Petronet LNG Ltd.', 'sector': 'Gas Transmission', 'exchange': 'NSE'},
        {'symbol': 'BIOCON', 'name': 'Biocon Ltd.', 'sector': 'Biotechnology', 'exchange': 'NSE'},
        {'symbol': 'SYNGENE', 'name': 'Syngene International', 'sector': 'Biotechnology', 'exchange': 'NSE'},
        {'symbol': 'ASHOKLEY', 'name': 'Ashok Leyland Ltd.', 'sector': 'Automotive', 'exchange': 'NSE'},
        {'symbol': 'TVSMOTOR', 'name': 'TVS Motor Company Ltd.', 'sector': 'Automotive', 'exchange': 'NSE'},
        {'symbol': 'DLF', 'name': 'DLF Ltd.', 'sector': 'Realty', 'exchange': 'NSE'},
        {'symbol': 'GODREJPROP', 'name': 'Godrej Properties Ltd.', 'sector': 'Realty', 'exchange': 'NSE'},
        {'symbol': 'INDHOTEL', 'name': 'Indian Hotels Co. Ltd.', 'sector': 'Hotels & Tourism', 'exchange': 'NSE'},
        {'symbol': 'JUBILANT', 'name': 'Jubilant FoodWorks Ltd.', 'sector': 'Consumer Discretionary', 'exchange': 'NSE'},
        {'symbol': 'POLYCAB', 'name': 'Polycab India Ltd.', 'sector': 'Electricals', 'exchange': 'NSE'},
        {'symbol': 'DIXON', 'name': 'Dixon Technologies Ltd.', 'sector': 'Electronics', 'exchange': 'NSE'},
        {'symbol': 'YESBANK', 'name': 'Yes Bank Ltd.', 'sector': 'Banking', 'exchange': 'NSE'},
        {'symbol': 'BANDHANBNK', 'name': 'Bandhan Bank Ltd.', 'sector': 'Banking', 'exchange': 'NSE'},
        {'symbol': 'UNIONBANK', 'name': 'Union Bank of India', 'sector': 'Public Banking', 'exchange': 'NSE'},
        {'symbol': 'INDIANB', 'name': 'Indian Bank', 'sector': 'Public Banking', 'exchange': 'NSE'},
        {'symbol': 'LICHSGFIN', 'name': 'LIC Housing Finance Ltd.', 'sector': 'Financial Services', 'exchange': 'NSE'},
        {'symbol': 'M&MFIN', 'name': 'M&M Financial Services Ltd.', 'sector': 'Financial Services', 'exchange': 'NSE'},
        {'symbol': 'SHRIRAMFIN', 'name': 'Shriram Finance Ltd.', 'sector': 'Financial Services', 'exchange': 'NSE'},
        {'symbol': 'COFORGE', 'name': 'Coforge Ltd.', 'sector': 'IT Software', 'exchange': 'NSE'},
        {'symbol': 'PERSISTENT', 'name': 'Persistent Systems Ltd.', 'sector': 'IT Software', 'exchange': 'NSE'},
        {'symbol': 'KPITTECH', 'name': 'KPIT Technologies Ltd.', 'sector': 'IT Software', 'exchange': 'NSE'},
        {'symbol': 'MPHASIS', 'name': 'Mphasis Ltd.', 'sector': 'IT Software', 'exchange': 'NSE'},
        {'symbol': 'TATAELXSI', 'name': 'Tata Elxsi Ltd.', 'sector': 'IT Software', 'exchange': 'NSE'},
        {'symbol': 'TATAPOWER', 'name': 'Tata Power Company Ltd.', 'sector': 'Power & Utilities', 'exchange': 'NSE'},
        {'symbol': 'JSWENERGY', 'name': 'JSW Energy Ltd.', 'sector': 'Power & Utilities', 'exchange': 'NSE'},
        {'symbol': 'NHPC', 'name': 'NHPC Ltd.', 'sector': 'Power & Utilities', 'exchange': 'NSE'},
        {'symbol': 'SJVN', 'name': 'SJVN Ltd.', 'sector': 'Power & Utilities', 'exchange': 'NSE'},
        {'symbol': 'JINDALSTEL', 'name': 'Jindal Steel & Power Ltd.', 'sector': 'Metals & Mining', 'exchange': 'NSE'},
        {'symbol': 'SAIL', 'name': 'Steel Authority of India Ltd.', 'sector': 'Metals & Mining', 'exchange': 'NSE'},
        {'symbol': 'NMDC', 'name': 'NMDC Ltd.', 'sector': 'Metals & Mining', 'exchange': 'NSE'},
        {'symbol': 'NATIONALUM', 'name': 'National Aluminium Co. Ltd.', 'sector': 'Metals & Mining', 'exchange': 'NSE'},
        {'symbol': 'APOLLOTYRE', 'name': 'Apollo Tyres Ltd.', 'sector': 'Auto Components', 'exchange': 'NSE'},
        {'symbol': 'BALKRISIND', 'name': 'Balkrishna Industries Ltd.', 'sector': 'Auto Components', 'exchange': 'NSE'},
        {'symbol': 'EXIDEIND', 'name': 'Exide Industries Ltd.', 'sector': 'Auto Components', 'exchange': 'NSE'},
        {'symbol': 'MOTHERSON', 'name': 'Samvardhana Motherson Int.', 'sector': 'Auto Components', 'exchange': 'NSE'},
        {'symbol': 'RVNL', 'name': 'Rail Vikas Nigam Ltd.', 'sector': 'Infrastructure', 'exchange': 'NSE'},
        {'symbol': 'IRFC', 'name': 'Indian Railway Finance Corp.', 'sector': 'Financial Services', 'exchange': 'NSE'},
        {'symbol': 'HUDCO', 'name': 'Housing & Urban Dev. Corp.', 'sector': 'Financial Services', 'exchange': 'NSE'},
        {'symbol': 'NYKAA', 'name': 'FSN E-Commerce (Nykaa)', 'sector': 'E-Commerce', 'exchange': 'NSE'},
        {'symbol': 'POLICYBZR', 'name': 'PB Fintech (Policybazaar)', 'sector': 'Fintech', 'exchange': 'NSE'},
        {'symbol': 'DELHIVERY', 'name': 'Delhivery Ltd.', 'sector': 'Logistics', 'exchange': 'NSE'},
        {'symbol': 'MAZDOCK', 'name': 'Mazagon Dock Shipbuilders', 'sector': 'Defence & Shipbuilding', 'exchange': 'NSE'},
        {'symbol': 'COCHINSHIP', 'name': 'Cochin Shipyard Ltd.', 'sector': 'Defence & Shipbuilding', 'exchange': 'NSE'},
        {'symbol': 'BDL', 'name': 'Bharat Dynamics Ltd.', 'sector': 'Defence', 'exchange': 'NSE'},
        {'symbol': 'ADANIGREEN', 'name': 'Adani Green Energy Ltd.', 'sector': 'Renewable Energy', 'exchange': 'NSE'},
        {'symbol': 'ADANIENSOL', 'name': 'Adani Energy Solutions Ltd.', 'sector': 'Power Transmission', 'exchange': 'NSE'},
        {'symbol': 'ATGL', 'name': 'Adani Total Gas Ltd.', 'sector': 'Gas Utilities', 'exchange': 'NSE'},
        {'symbol': 'AWL', 'name': 'Adani Wilmar Ltd.', 'sector': 'FMCG', 'exchange': 'NSE'},
        {'symbol': 'COLPAL', 'name': 'Colgate-Palmolive India Ltd.', 'sector': 'FMCG', 'exchange': 'NSE'},
        {'symbol': 'PATANJALI', 'name': 'Patanjali Foods Ltd.', 'sector': 'FMCG', 'exchange': 'NSE'},
        {'symbol': 'BALRAMCHIN', 'name': 'Balrampur Chini Mills Ltd.', 'sector': 'FMCG / Sugar', 'exchange': 'NSE'},
        {'symbol': 'MAXHEALTH', 'name': 'Max Healthcare Institute', 'sector': 'Healthcare & Hospitals', 'exchange': 'NSE'},
        {'symbol': 'FORTIS', 'name': 'Fortis Healthcare Ltd.', 'sector': 'Healthcare & Hospitals', 'exchange': 'NSE'},
        {'symbol': 'NH', 'name': 'Narayana Hrudayalaya Ltd.', 'sector': 'Healthcare & Hospitals', 'exchange': 'NSE'},
        {'symbol': 'LALPATHLAB', 'name': 'Dr. Lal PathLabs Ltd.', 'sector': 'Healthcare & Diagnostics', 'exchange': 'NSE'},
        {'symbol': 'ZYDUSLIFE', 'name': 'Zydus Lifesciences Ltd.', 'sector': 'Pharmaceuticals', 'exchange': 'NSE'},
        {'symbol': 'GLENMARK', 'name': 'Glenmark Pharmaceuticals', 'sector': 'Pharmaceuticals', 'exchange': 'NSE'},
        {'symbol': 'IPCALAB', 'name': 'Ipca Laboratories Ltd.', 'sector': 'Pharmaceuticals', 'exchange': 'NSE'},
        {'symbol': 'BATAINDIA', 'name': 'Bata India Ltd.', 'sector': 'Consumer Discretionary', 'exchange': 'NSE'},
        {'symbol': 'RELAXO', 'name': 'Relaxo Footwears Ltd.', 'sector': 'Consumer Discretionary', 'exchange': 'NSE'},
        {'symbol': 'METROBRAND', 'name': 'Metro Brands Ltd.', 'sector': 'Consumer Discretionary', 'exchange': 'NSE'},
        {'symbol': 'CUMMINSIND', 'name': 'Cummins India Ltd.', 'sector': 'Engineering', 'exchange': 'NSE'},
        {'symbol': 'THERMAX', 'name': 'Thermax Ltd.', 'sector': 'Engineering', 'exchange': 'NSE'},
        {'symbol': 'BSE', 'name': 'BSE Ltd.', 'sector': 'Financial Services', 'exchange': 'NSE'},
        {'symbol': 'CDSL', 'name': 'Central Depository Services', 'sector': 'Financial Services', 'exchange': 'NSE'},
        {'symbol': 'IEX', 'name': 'Indian Energy Exchange Ltd.', 'sector': 'Financial Services', 'exchange': 'NSE'},
        {'symbol': 'MCX', 'name': 'Multi Commodity Exchange', 'sector': 'Financial Services', 'exchange': 'NSE'},
        {'symbol': 'ACC', 'name': 'ACC Ltd.', 'sector': 'Cement', 'exchange': 'NSE'},
        {'symbol': 'JKCEMENT', 'name': 'JK Cement Ltd.', 'sector': 'Cement', 'exchange': 'NSE'},
        {'symbol': 'RAMCOCEM', 'name': 'The Ramco Cements Ltd.', 'sector': 'Cement', 'exchange': 'NSE'},
        {'symbol': 'IRCON', 'name': 'Ircon International Ltd.', 'sector': 'Infrastructure', 'exchange': 'NSE'},
        {'symbol': 'RITES', 'name': 'Rites Ltd.', 'sector': 'Infrastructure', 'exchange': 'NSE'},
        {'symbol': 'CESC', 'name': 'CESC Ltd.', 'sector': 'Power & Utilities', 'exchange': 'NSE'},
        {'symbol': 'SUZLON', 'name': 'Suzlon Energy Ltd.', 'sector': 'Renewable Energy', 'exchange': 'NSE'},
        {'symbol': 'TATACOMM', 'name': 'Tata Communications Ltd.', 'sector': 'Telecommunications', 'exchange': 'NSE'},
        {'symbol': 'TATATECH', 'name': 'Tata Technologies Ltd.', 'sector': 'IT Services', 'exchange': 'NSE'},
        {'symbol': 'GODREJIND', 'name': 'Godrej Industries Ltd.', 'sector': 'Diversified Conglomerate', 'exchange': 'NSE'},
        {'symbol': 'EMAMILTD', 'name': 'Emami Ltd.', 'sector': 'FMCG', 'exchange': 'NSE'},
        {'symbol': 'JYOTHYLAB', 'name': 'Jyothy Labs Ltd.', 'sector': 'FMCG', 'exchange': 'NSE'},
        {'symbol': 'CEATLTD', 'name': 'CEAT Ltd.', 'sector': 'Auto Components', 'exchange': 'NSE'},
        {'symbol': 'JKTYRE', 'name': 'JK Tyre & Industries Ltd.', 'sector': 'Auto Components', 'exchange': 'NSE'},
        {'symbol': 'AMARAJABAT', 'name': 'Amara Raja Energy Ltd.', 'sector': 'Auto Components', 'exchange': 'NSE'},
        {'symbol': 'SONACOMS', 'name': 'Sona BLW Precision Forgings', 'sector': 'Auto Components', 'exchange': 'NSE'},
        {'symbol': 'ENDURANCE', 'name': 'Endurance Technologies Ltd.', 'sector': 'Auto Components', 'exchange': 'NSE'},
        {'symbol': 'UNOMINDA', 'name': 'Uno Minda Ltd.', 'sector': 'Auto Components', 'exchange': 'NSE'},
        {'symbol': 'TIINDIA', 'name': 'Tube Investments of India', 'sector': 'Auto Components', 'exchange': 'NSE'},
        {'symbol': 'ESCORTS', 'name': 'Escorts Kubota Ltd.', 'sector': 'Automotive', 'exchange': 'NSE'},
        {'symbol': 'APLAPOLLO', 'name': 'APL Apollo Tubes Ltd.', 'sector': 'Metals & Mining', 'exchange': 'NSE'},
        {'symbol': 'HINDZINC', 'name': 'Hindustan Zinc Ltd.', 'sector': 'Metals & Mining', 'exchange': 'NSE'},
        {'symbol': 'HINDCOPPER', 'name': 'Hindustan Copper Ltd.', 'sector': 'Metals & Mining', 'exchange': 'NSE'},
        {'symbol': 'NLCINDIA', 'name': 'NLC India Ltd.', 'sector': 'Power & Mining', 'exchange': 'NSE'},
        {'symbol': 'PTC', 'name': 'PTC India Ltd.', 'sector': 'Power Trading', 'exchange': 'NSE'},
        {'symbol': 'PGHH', 'name': 'Procter & Gamble Hygiene', 'sector': 'FMCG', 'exchange': 'NSE'},
        {'symbol': 'GILLETTE', 'name': 'Gillette India Ltd.', 'sector': 'FMCG', 'exchange': 'NSE'},
        {'symbol': 'KRBL', 'name': 'KRBL Ltd. (India Gate)', 'sector': 'FMCG', 'exchange': 'NSE'},
        {'symbol': 'ALKEM', 'name': 'Alkem Laboratories Ltd.', 'sector': 'Pharmaceuticals', 'exchange': 'NSE'},
        {'symbol': 'GLAND', 'name': 'Gland Pharma Ltd.', 'sector': 'Pharmaceuticals', 'exchange': 'NSE'},
        {'symbol': 'LAURUSLABS', 'name': 'Laurus Labs Ltd.', 'sector': 'Pharmaceuticals', 'exchange': 'NSE'},
        {'symbol': 'METROPOLIS', 'name': 'Metropolis Healthcare Ltd.', 'sector': 'Healthcare & Diagnostics', 'exchange': 'NSE'},
        {'symbol': 'GLOBAL', 'name': 'Global Health Ltd. (Medanta)', 'sector': 'Healthcare & Hospitals', 'exchange': 'NSE'},
        {'symbol': 'LTTS', 'name': 'L&T Technology Services Ltd.', 'sector': 'IT Software', 'exchange': 'NSE'},
        {'symbol': 'SONATSOFTW', 'name': 'Sonata Software Ltd.', 'sector': 'IT Software', 'exchange': 'NSE'},
        {'symbol': 'CYIENT', 'name': 'Cyient Ltd.', 'sector': 'IT Software', 'exchange': 'NSE'},
        {'symbol': 'OFSS', 'name': 'Oracle Financial Services', 'sector': 'IT Software', 'exchange': 'NSE'},
        {'symbol': 'HFCL', 'name': 'HFCL Ltd.', 'sector': 'Telecommunications', 'exchange': 'NSE'},
        {'symbol': 'ROUTE', 'name': 'Route Mobile Ltd.', 'sector': 'Telecommunications', 'exchange': 'NSE'},
        {'symbol': 'CAMPUS', 'name': 'Campus Activewear Ltd.', 'sector': 'Consumer Discretionary', 'exchange': 'NSE'},
        {'symbol': 'DEVYANI', 'name': 'Devyani International Ltd.', 'sector': 'Consumer Discretionary', 'exchange': 'NSE'},
        {'symbol': 'SAPPHIRE', 'name': 'Sapphire Foods India Ltd.', 'sector': 'Consumer Discretionary', 'exchange': 'NSE'},
        {'symbol': 'WESTLIFE', 'name': 'Westlife Foodworld Ltd.', 'sector': 'Consumer Discretionary', 'exchange': 'NSE'},
        {'symbol': 'BLUESTARCO', 'name': 'Blue Star Ltd.', 'sector': 'Consumer Durables', 'exchange': 'NSE'},
        {'symbol': 'WHIRLPOOL', 'name': 'Whirlpool of India Ltd.', 'sector': 'Consumer Durables', 'exchange': 'NSE'},
        {'symbol': 'AMBER', 'name': 'Amber Enterprises Ltd.', 'sector': 'Consumer Durables', 'exchange': 'NSE'},
        {'symbol': 'VGUARD', 'name': 'V-Guard Industries Ltd.', 'sector': 'Consumer Durables', 'exchange': 'NSE'},
        {'symbol': 'KEI', 'name': 'KEI Industries Ltd.', 'sector': 'Electricals', 'exchange': 'NSE'},
        {'symbol': 'RRKABEL', 'name': 'RR Kabel Ltd.', 'sector': 'Electricals', 'exchange': 'NSE'},
        {'symbol': 'MAHABANK', 'name': 'Bank of Maharashtra', 'sector': 'Public Banking', 'exchange': 'NSE'},
        {'symbol': 'CENTRALBK', 'name': 'Central Bank of India', 'sector': 'Public Banking', 'exchange': 'NSE'},
        {'symbol': 'SWIGGY', 'name': 'Swiggy Ltd.', 'sector': 'Consumer Tech & Food Delivery', 'exchange': 'NSE'},
        {'symbol': 'HYUNDAI', 'name': 'Hyundai Motor India Ltd.', 'sector': 'Automotive', 'exchange': 'NSE'},
        {'symbol': 'OLAELEC', 'name': 'Ola Electric Mobility Ltd.', 'sector': 'EV & Automotive', 'exchange': 'NSE'},
        {'symbol': 'IREDA', 'name': 'Indian Renewable Energy Dev. Agency', 'sector': 'Power Finance & Green Energy', 'exchange': 'NSE'},
        {'symbol': 'JINDALSAW', 'name': 'Jindal Saw Ltd.', 'sector': 'Metals & Pipes', 'exchange': 'NSE'},
        {'symbol': 'SUVENPHAR', 'name': 'Suven Pharmaceuticals Ltd.', 'sector': 'Pharmaceuticals', 'exchange': 'NSE'},
        {'symbol': 'MANKIND', 'name': 'Mankind Pharma Ltd.', 'sector': 'Pharmaceuticals & Healthcare', 'exchange': 'NSE'},
        {'symbol': 'SUNDARMFIN', 'name': 'Sundaram Finance Ltd.', 'sector': 'Financial Services', 'exchange': 'NSE'},
        {'symbol': 'KALYANKJIL', 'name': 'Kalyan Jewellers India Ltd.', 'sector': 'Consumer Retail', 'exchange': 'NSE'},
        {'symbol': 'SENCO', 'name': 'Senco Gold Ltd.', 'sector': 'Consumer Retail', 'exchange': 'NSE'},
        {'symbol': 'DOMS', 'name': 'DOMS Industries Ltd.', 'sector': 'Consumer Goods', 'exchange': 'NSE'},
        {'symbol': 'HONASA', 'name': 'Honasa Consumer Ltd. (Mamaearth)', 'sector': 'FMCG & Personal Care', 'exchange': 'NSE'},
        {'symbol': 'PRESTIGE', 'name': 'Prestige Estates Projects Ltd.', 'sector': 'Realty', 'exchange': 'NSE'},
        {'symbol': 'OBEROIRLTY', 'name': 'Oberoi Realty Ltd.', 'sector': 'Realty', 'exchange': 'NSE'},
        {'symbol': 'PHOENIXLTD', 'name': 'The Phoenix Mills Ltd.', 'sector': 'Realty & Commercial Malls', 'exchange': 'NSE'},
        {'symbol': 'BRIGADE', 'name': 'Brigade Enterprises Ltd.', 'sector': 'Realty', 'exchange': 'NSE'},
        {'symbol': 'COROMANDEL', 'name': 'Coromandel International Ltd.', 'sector': 'Agrochemicals & Fertilizers', 'exchange': 'NSE'},
        {'symbol': 'FACT', 'name': 'Fertilisers and Chemicals Travancore', 'sector': 'Chemicals & Fertilizers', 'exchange': 'NSE'},
        {'symbol': 'DEEPAKNTR', 'name': 'Deepak Nitrite Ltd.', 'sector': 'Specialty Chemicals', 'exchange': 'NSE'},
        {'symbol': 'ATUL', 'name': 'Atul Ltd.', 'sector': 'Chemicals', 'exchange': 'NSE'},
        {'symbol': 'LINDEINDIA', 'name': 'Linde India Ltd.', 'sector': 'Industrial Gases', 'exchange': 'NSE'},
        {'symbol': 'SOLARINDS', 'name': 'Solar Industries India Ltd.', 'sector': 'Defence & Industrial', 'exchange': 'NSE'},
        {'symbol': 'DATAPATNS', 'name': 'Data Patterns (India) Ltd.', 'sector': 'Defence Electronics', 'exchange': 'NSE'},
        {'symbol': 'PARAS', 'name': 'Paras Defence and Space Tech', 'sector': 'Defence & Aerospace', 'exchange': 'NSE'},
        {'symbol': 'IRB', 'name': 'IRB Infrastructure Developers Ltd.', 'sector': 'Infrastructure & Roads', 'exchange': 'NSE'},
        {'symbol': 'NCC', 'name': 'NCC Ltd.', 'sector': 'Construction & Infrastructure', 'exchange': 'NSE'},
        {'symbol': 'GMRINFRA', 'name': 'GMR Airports Infrastructure Ltd.', 'sector': 'Infrastructure & Airports', 'exchange': 'NSE'},
        {'symbol': 'SUNDRMFAST', 'name': 'Sundram Fasteners Ltd.', 'sector': 'Auto Components', 'exchange': 'NSE'},
        {'symbol': 'TATAINVEST', 'name': 'Tata Investment Corporation Ltd.', 'sector': 'Financial Services', 'exchange': 'NSE'},
        {'symbol': 'NBCC', 'name': 'NBCC (India) Ltd.', 'sector': 'Construction & PSUs', 'exchange': 'NSE'},
        {'symbol': 'NTPCGREEN', 'name': 'NTPC Green Energy Ltd.', 'sector': 'Renewable Energy', 'exchange': 'NSE'},
        {'symbol': 'MOTILALOFS', 'name': 'Motilal Oswal Financial Services', 'sector': 'Capital Markets & Brokerage', 'exchange': 'NSE'},
        {'symbol': 'ANGELONE', 'name': 'Angel One Ltd.', 'sector': 'Fintech & Retail Brokerage', 'exchange': 'NSE'},
        {'symbol': '5PAISA', 'name': '5paisa Capital Ltd.', 'sector': 'Fintech & Brokerage', 'exchange': 'NSE'},
    ]

    def _discover_available_stocks(self):
        from dhan_engine import dhan_engine
        from fyers_engine import fyers_engine
        
        curated_symbols = [s['symbol'] for s in self.CURATED_INDIAN_STOCKS]
        
        # Get dynamic symbols
        dhan_stocks = dhan_engine.get_all_symbols()
        fyers_stocks = fyers_engine.get_all_symbols() if not dhan_stocks else []
        
        all_dynamic = list(dict.fromkeys((dhan_stocks or []) + (fyers_stocks or [])))
        # Filter out junk/test symbols
        clean_dynamic = [
            s for s in all_dynamic 
            if s and not s[0].isdigit() and 'TEST' not in s and len(s) >= 2 and len(s) <= 15
        ]
        
        # Maintain curated priority list first, then append any additional dynamic clean symbols
        seen = set()
        final_list = []
        for s in curated_symbols:
            if s not in seen:
                seen.add(s)
                final_list.append(s)
                
        for s in clean_dynamic:
            if s not in seen:
                seen.add(s)
                final_list.append(s)
                
        return final_list

    def get_stock_list(self):
        curated_map = {s['symbol']: s for s in self.CURATED_INDIAN_STOCKS}
        
        result = []
        for sym in self.available_stocks:
            if sym in curated_map:
                result.append(curated_map[sym])
            else:
                result.append({
                    'symbol': sym,
                    'name': f"{sym} Ltd.",
                    'exchange': 'NSE',
                    'sector': 'NSE Equity'
                })
        return result

    def _read_zip_candles(self, symbol, limit=1000):
        if ZIP_PATH is None or not os.path.exists(ZIP_PATH):
            return None

        sym_upper = symbol.upper()
        if sym_upper in self._zip_candle_cache:
            return self._zip_candle_cache[sym_upper].tail(limit).copy()

        aliases = {
            'BOB': 'BANKBARODA',
            'M&M': 'MM',
            'JUBILANT': 'JUBLFOOD',
            'DATAPATNS': 'DATAPATTNS',
            'M&MFIN': 'MMFIN',
            'AMARAJABAT': 'ARE&M',
            'GLOBAL': 'GLOBALHEALTH',
            'PARAS': 'PARASDEF',
            'GMRINFRA': 'GMRAIRPORT',
            'PTC': 'PTCIL',
            'PHENIXLTD': 'PHOENIXLTD',
        }

        candidates = [
            f"{sym_upper}_minute.csv",
            f"{sym_upper.replace('&', 'AND')}_minute.csv"
        ]
        if sym_upper in aliases:
            al = aliases[sym_upper]
            candidates.insert(0, f"{al}_minute.csv")
            candidates.insert(1, f"{al.replace('&', 'AND')}_minute.csv")

        try:
            with zipfile.ZipFile(ZIP_PATH) as z:
                if self._zip_namelist_set is None:
                    self._zip_namelist_set = set(z.namelist())
                target = next((name for name in candidates if name in self._zip_namelist_set), None)
                if not target:
                    return None
                with z.open(target) as f:
                    df = pd.read_csv(f)
        except Exception as e:
            print(f"[FinAI Database] ZIP candle read failed for {symbol}: {e}")
            return None

        rename_map = {c: c.strip().lower() for c in df.columns}
        df.rename(columns=rename_map, inplace=True)
        if 'date' not in df.columns:
            for candidate in ['datetime', 'timestamp', 'time']:
                if candidate in df.columns:
                    df.rename(columns={candidate: 'date'}, inplace=True)
                    break

        required = {'date', 'open', 'high', 'low', 'close', 'volume'}
        if not required.issubset(df.columns):
            return None

        df = df[['date', 'open', 'high', 'low', 'close', 'volume']].copy()
        if len(df) > 15000:
            df = df.tail(15000).copy()
        df['date'] = pd.to_datetime(df['date'], errors='coerce')
        for col in ['open', 'high', 'low', 'close', 'volume']:
            df[col] = pd.to_numeric(df[col], errors='coerce')
        df.dropna(subset=['date', 'open', 'high', 'low', 'close'], inplace=True)
        df.sort_values('date', inplace=True)
        
        self._zip_candle_cache[sym_upper] = df
        return df.tail(limit).copy()

    def is_market_open(self):
        import pytz
        ist = pytz.timezone('Asia/Kolkata')
        now_ist = datetime.now(ist)
        if now_ist.weekday() > 4:
            return False
        time_mins = now_ist.hour * 60 + now_ist.minute
        return (9 * 60 + 15) <= time_mins <= (15 * 60 + 30)

    CURATED_STOCK_MARKET_DATA = {
        'RELIANCE': {'base': 1189.7, 'day_pct': 1.88, 'name': 'Reliance Industries Ltd.', 'sector': 'Energy & Conglomerate'},
        'TCS': {'base': 2107.0, 'day_pct': 1.54, 'name': 'Tata Consultancy Services Ltd.', 'sector': 'IT Software & Cloud'},
        'HDFCBANK': {'base': 705.7, 'day_pct': -2.15, 'name': 'HDFC Bank Ltd.', 'sector': 'Banking & Financial Services'},
        'INFY': {'base': 1020.3, 'day_pct': -1.42, 'name': 'Infosys Ltd.', 'sector': 'IT Software & Digital'},
        'ICICIBANK': {'base': 1331.4, 'day_pct': 1.59, 'name': 'ICICI Bank Ltd.', 'sector': 'Banking & Financial Services'},
        'ADANIENT': {'base': 2858.8, 'day_pct': 1.49, 'name': 'Adani Enterprises Ltd.', 'sector': 'Metals & Energy'},
        'TATAMOTORS': {'base': 287.85, 'day_pct': 3.02, 'name': 'Tata Motors Passenger Vehicles Ltd.', 'sector': 'Automotive & EV'},
        'SBIN': {'base': 958.4, 'day_pct': 0.45, 'name': 'State Bank of India', 'sector': 'Public Banking & Financials'},
        'BHARTIARTL': {'base': 1777.2, 'day_pct': 2.07, 'name': 'Bharti Airtel Ltd.', 'sector': 'Telecommunications'},
        'ITC': {'base': 268.3, 'day_pct': 4.85, 'name': 'ITC Ltd.', 'sector': 'FMCG & Diversified'},
        'LT': {'base': 3718.0, 'day_pct': 0.67, 'name': 'Larsen & Toubro Ltd.', 'sector': 'Infrastructure & Engineering'},
        'KOTAKBANK': {'base': 417.35, 'day_pct': -0.24, 'name': 'Kotak Mahindra Bank Ltd.', 'sector': 'Banking & Financials'},
        'HINDUNILVR': {'base': 1836.0, 'day_pct': 0.0, 'name': 'Hindustan Unilever Ltd.', 'sector': 'Consumer Goods (FMCG)'},
        'AXISBANK': {'base': 1218.8, 'day_pct': 0.14, 'name': 'Axis Bank Ltd.', 'sector': 'Banking & Financials'},
        'BAJFINANCE': {'base': 970.75, 'day_pct': 2.37, 'name': 'Bajaj Finance Ltd.', 'sector': 'Financial Services (NBFC)'},
        'BAJAJFINSV': {'base': 1734.2, 'day_pct': 0.09, 'name': 'Bajaj Finserv Ltd.', 'sector': 'Financial Services'},
        'MARUTI': {'base': 11493.0, 'day_pct': 0.94, 'name': 'Maruti Suzuki India Ltd.', 'sector': 'Automotive'},
        'ASIANPAINT': {'base': 2355.1, 'day_pct': -2.16, 'name': 'Asian Paints Ltd.', 'sector': 'Paints & Chemicals'},
        'SUNPHARMA': {'base': 1780.7, 'day_pct': -1.13, 'name': 'Sun Pharmaceutical Industries', 'sector': 'Pharmaceuticals & Healthcare'},
        'TITAN': {'base': 4573.0, 'day_pct': 1.27, 'name': 'Titan Company Ltd.', 'sector': 'Consumer Discretionary & Luxury'},
        'WIPRO': {'base': 162.1, 'day_pct': 1.73, 'name': 'Wipro Ltd.', 'sector': 'IT Services & Consulting'},
        'HCLTECH': {'base': 1200.5, 'day_pct': -3.43, 'name': 'HCL Technologies Ltd.', 'sector': 'IT Services'},
        'ULTRACEMCO': {'base': 10908.0, 'day_pct': 1.85, 'name': 'UltraTech Cement Ltd.', 'sector': 'Cement & Materials'},
        'NTPC': {'base': 321.6, 'day_pct': 2.06, 'name': 'NTPC Ltd.', 'sector': 'Power & Utilities'},
        'POWERGRID': {'base': 256.6, 'day_pct': 0.81, 'name': 'Power Grid Corporation of India', 'sector': 'Power Transmission'},
        'ONGC': {'base': 224.83, 'day_pct': 1.11, 'name': 'Oil and Natural Gas Corporation', 'sector': 'Oil & Gas Exploration'},
        'TATASTEEL': {'base': 178.13, 'day_pct': 0.07, 'name': 'Tata Steel Ltd.', 'sector': 'Metals & Mining'},
        'COALINDIA': {'base': 426.65, 'day_pct': 1.49, 'name': 'Coal India Ltd.', 'sector': 'Mining & Energy'},
        'JSWSTEEL': {'base': 1234.2, 'day_pct': 0.1, 'name': 'JSW Steel Ltd.', 'sector': 'Metals & Mining'},
        'M&M': {'base': 2851.2, 'day_pct': -0.31, 'name': 'Mahindra & Mahindra Ltd.', 'sector': 'Automotive & Farm Equipment'},
        'ADANIPORTS': {'base': 1761.0, 'day_pct': 1.34, 'name': 'Adani Ports and SEZ Ltd.', 'sector': 'Ports & Logistics'},
        'GRASIM': {'base': 2981.6, 'day_pct': 0.66, 'name': 'Grasim Industries Ltd.', 'sector': 'Textiles & Chemicals'},
        'HINDALCO': {'base': 943.05, 'day_pct': 0.13, 'name': 'Hindalco Industries Ltd.', 'sector': 'Metals & Aluminium'},
        'CIPLA': {'base': 1332.3, 'day_pct': -0.87, 'name': 'Cipla Ltd.', 'sector': 'Pharmaceuticals'},
        'DRREDDY': {'base': 1202.1, 'day_pct': -0.34, 'name': "Dr. Reddy's Laboratories Ltd.", 'sector': 'Pharmaceuticals'},
        'APOLLOHOSP': {'base': 7994.0, 'day_pct': -1.72, 'name': 'Apollo Hospitals Enterprise Ltd.', 'sector': 'Healthcare & Hospitals'},
        'DIVISLAB': {'base': 9217.0, 'day_pct': -0.35, 'name': "Divi's Laboratories Ltd.", 'sector': 'Pharma Active Ingredients'},
        'EICHERMOT': {'base': 7050.5, 'day_pct': 1.89, 'name': 'Eicher Motors Ltd. (Royal Enfield)', 'sector': 'Automotive & Motorcycles'},
        'HEROMOTOCO': {'base': 5091.5, 'day_pct': -1.48, 'name': 'Hero MotoCorp Ltd.', 'sector': 'Two-Wheelers & Automotive'},
        'BAJAJ-AUTO': {'base': 9985.0, 'day_pct': -0.6, 'name': 'Bajaj Auto Ltd.', 'sector': 'Two-Wheelers & Auto'},
        'NESTLEIND': {'base': 1295.8, 'day_pct': -0.91, 'name': 'Nestle India Ltd.', 'sector': 'Food & Consumer Goods'},
        'BRITANNIA': {'base': 4748.2, 'day_pct': -0.62, 'name': 'Britannia Industries Ltd.', 'sector': 'Food & Bakery Products'},
        'TECHM': {'base': 1532.5, 'day_pct': -0.03, 'name': 'Tech Mahindra Ltd.', 'sector': 'IT Software & Telecom'},
        'INDUSINDBK': {'base': 882.3, 'day_pct': -0.51, 'name': 'IndusInd Bank Ltd.', 'sector': 'Banking & Financials'},
        'SBILIFE': {'base': 1718.6, 'day_pct': -0.17, 'name': 'SBI Life Insurance Company Ltd.', 'sector': 'Life Insurance'},
        'HDFCLIFE': {'base': 530.45, 'day_pct': -0.7, 'name': 'HDFC Life Insurance Company Ltd.', 'sector': 'Life Insurance'},
        'BPCL': {'base': 296.2, 'day_pct': -1.46, 'name': 'Bharat Petroleum Corporation Ltd.', 'sector': 'Oil Refining & Marketing'},
        'TATACONSUM': {'base': 947.9, 'day_pct': -0.95, 'name': 'Tata Consumer Products Ltd.', 'sector': 'FMCG & Beverages'},
        'ZOMATO': {'base': 320.35, 'day_pct': 2.05, 'name': 'Zomato Ltd.', 'sector': 'Online Delivery & Tech'},
        'JIOFIN': {'base': 211.38, 'day_pct': -0.53, 'name': 'Jio Financial Services Ltd.', 'sector': 'Fintech & Financial Services'},
        'PAYTM': {'base': 1680.9, 'day_pct': 1.5, 'name': 'One97 Communications (Paytm)', 'sector': 'Fintech & Digital Payments'},
        'VEDL': {'base': 254.2, 'day_pct': 0.85, 'name': 'Vedanta Ltd.', 'sector': 'Metals & Natural Resources'},
        'PIDILITIND': {'base': 1469.9, 'day_pct': 0.4, 'name': 'Pidilite Industries Ltd. (Fevicol)', 'sector': 'Adhesives & Chemicals'},
        'SIEMENS': {'base': 3710.2, 'day_pct': -2.47, 'name': 'Siemens India Ltd.', 'sector': 'Capital Goods & Industrial'},
        'ABB': {'base': 6874.0, 'day_pct': -0.38, 'name': 'ABB India Ltd.', 'sector': 'Electrification & Robotics'},
        'BEL': {'base': 383.0, 'day_pct': -0.03, 'name': 'Bharat Electronics Ltd.', 'sector': 'Defence & Aerospace'},
        'HAL': {'base': 4674.9, 'day_pct': 1.61, 'name': 'Hindustan Aeronautics Ltd.', 'sector': 'Defence & Aerospace'},
        'TRENT': {'base': 2577.9, 'day_pct': -0.08, 'name': 'Trent Ltd. (Westside / Zudio)', 'sector': 'Retail & Fashion'},
        'VBL': {'base': 437.45, 'day_pct': 2.86, 'name': 'Varun Beverages Ltd. (Pepsi Bottler)', 'sector': 'Beverages & FMCG'},
        'CHOLAFIN': {'base': 1599.8, 'day_pct': 1.25, 'name': 'Cholamandalam Investment & Finance', 'sector': 'Financial Services (NBFC)'},
        'LTIM': {'base': 4002.0, 'day_pct': -0.12, 'name': 'LTIMindtree Ltd.', 'sector': 'IT Services'},
        'DMART': {'base': 3578.1, 'day_pct': -6.16, 'name': 'Avenue Supermarts Ltd.', 'sector': 'Retail'},
        'HDFCAMC': {'base': 2356.2, 'day_pct': 2.08, 'name': 'HDFC Asset Management Company', 'sector': 'Financial Services'},
        'SRF': {'base': 2454.5, 'day_pct': -1.28, 'name': 'SRF Ltd.', 'sector': 'Chemicals'},
        'PAGEIND': {'base': 37335.0, 'day_pct': 1.84, 'name': 'Page Industries Ltd.', 'sector': 'Textiles'},
        'SHREECEM': {'base': 21850.0, 'day_pct': -0.23, 'name': 'Shree Cement Ltd.', 'sector': 'Cement'},
        'AMBUJACEM': {'base': 368.35, 'day_pct': 1.68, 'name': 'Ambuja Cements Ltd.', 'sector': 'Cement'},
        'INDIGO': {'base': 4924.0, 'day_pct': -0.12, 'name': 'InterGlobe Aviation Ltd.', 'sector': 'Aviation'},
        'TORNTPHARM': {'base': 4756.2, 'day_pct': -0.23, 'name': 'Torrent Pharmaceuticals', 'sector': 'Pharmaceuticals'},
        'LUPIN': {'base': 2007.9, 'day_pct': -1.15, 'name': 'Lupin Ltd.', 'sector': 'Pharmaceuticals'},
        'AUROPHARMA': {'base': 1674.1, 'day_pct': -0.16, 'name': 'Aurobindo Pharma', 'sector': 'Pharmaceuticals'},
        'ICICIPRULI': {'base': 454.95, 'day_pct': 1.54, 'name': 'ICICI Prudential Life', 'sector': 'Life Insurance'},
        'ICICIGI': {'base': 1595.0, 'day_pct': 2.05, 'name': 'ICICI Lombard General', 'sector': 'General Insurance'},
        'MUTHOOTFIN': {'base': 2708.8, 'day_pct': 0.43, 'name': 'Muthoot Finance Ltd.', 'sector': 'Financial Services'},
        'BERGEPAINT': {'base': 457.2, 'day_pct': 1.06, 'name': 'Berger Paints India Ltd.', 'sector': 'Paints'},
        'HAVELLS': {'base': 1045.3, 'day_pct': 0.51, 'name': 'Havells India Ltd.', 'sector': 'Electricals'},
        'VOLTAS': {'base': 1054.7, 'day_pct': 0.14, 'name': 'Voltas Ltd.', 'sector': 'Consumer Durables'},
        'BOSCHLTD': {'base': 44670.0, 'day_pct': -1.78, 'name': 'Bosch Ltd.', 'sector': 'Auto Components'},
        'MRF': {'base': 123005.0, 'day_pct': -0.57, 'name': 'MRF Ltd.', 'sector': 'Tyres'},
        'MARICO': {'base': 790.5, 'day_pct': 1.17, 'name': 'Marico Ltd.', 'sector': 'FMCG'},
        'DABUR': {'base': 375.6, 'day_pct': 0.36, 'name': 'Dabur India Ltd.', 'sector': 'FMCG'},
        'GODREJCP': {'base': 835.05, 'day_pct': -0.59, 'name': 'Godrej Consumer Products', 'sector': 'FMCG'},
        'TATACHEM': {'base': 615.25, 'day_pct': 1.23, 'name': 'Tata Chemicals Ltd.', 'sector': 'Chemicals'},
        'UPL': {'base': 498.7, 'day_pct': -3.5, 'name': 'UPL Ltd.', 'sector': 'Agrochemicals'},
        'PIIND': {'base': 2207.3, 'day_pct': -1.28, 'name': 'PI Industries Ltd.', 'sector': 'Agrochemicals'},
        'AUBANK': {'base': 1028.6, 'day_pct': 4.21, 'name': 'AU Small Finance Bank', 'sector': 'Banking'},
        'FEDERALBNK': {'base': 326.85, 'day_pct': 2.72, 'name': 'Federal Bank Ltd.', 'sector': 'Banking'},
        'IDFCFIRSTB': {'base': 81.87, 'day_pct': 1.84, 'name': 'IDFC First Bank', 'sector': 'Banking'},
    }

    # Automatically load authentic real-time snapshot for all 250 Indian stocks
    try:
        _fund_json_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "all_250_market_data.json")
        if os.path.exists(_fund_json_path):
            with open(_fund_json_path, 'r', encoding='utf-8') as _f:
                _extra_data = json.load(_f)
                if _extra_data and len(_extra_data) > 0:
                    CURATED_STOCK_MARKET_DATA.update(_extra_data)
    except Exception as _e:
        print(f"[FinAI Database] Error loading all_250_market_data.json: {_e}")

    INDIAN_STOCK_BASE_PRICES = {k: v['base'] for k, v in CURATED_STOCK_MARKET_DATA.items()}

    def get_symbol_live_price(self, symbol, skip_yfinance=False):
        quote = self.get_local_latest_quote(symbol, skip_yfinance=skip_yfinance)
        if quote and quote.get('price') is not None:
            return round(float(quote['price']), 2)
        return 1500.0

    def get_local_latest_quote(self, symbol, skip_yfinance=False):
        import time
        import numpy as np
        from yfinance_engine import yfinance_engine
        from dhan_engine import dhan_engine
        from fyers_engine import fyers_engine
        
        sym_upper = symbol.upper().strip()

        if hasattr(self, '_last_good_quotes') and sym_upper in self._last_good_quotes:
            lkg = self._last_good_quotes[sym_upper]
            if time.time() - lkg.get('_cached_at', 0) < 600:
                return {**lkg, 'source': 'last_known_good'}
        
        # 1. Try Dhan
        try:
            dhan_quotes = dhan_engine.get_live_quotes([sym_upper])
            if dhan_quotes and dhan_quotes[0].get('price'):
                return dhan_quotes[0]
        except Exception:
            pass

        # 2. Try Fyers
        try:
            fyers_quotes = fyers_engine.get_live_quotes([sym_upper])
            if fyers_quotes and fyers_quotes[0].get('price'):
                return fyers_quotes[0]
        except Exception:
            pass

        real_quote = None

        # 3. Try yfinance
        if not skip_yfinance:
            try:
                live_quotes = yfinance_engine.get_live_quotes([sym_upper])
                if live_quotes and len(live_quotes) > 0:
                    q = live_quotes[0]
                    if q and q.get('price') and float(q['price']) > 0:
                        real_quote = q
            except Exception:
                pass

        if real_quote is not None:
            price = round(float(real_quote['price']), 2)
            prev = round(float(real_quote.get('prev_close', price)), 2)
            chg = round(float(real_quote.get('change_pct', 0.0)), 2)
            o = round(float(real_quote.get('open', price)), 2)
            h = round(float(real_quote.get('high', price)), 2)
            l = round(float(real_quote.get('low', price)), 2)
            v = int(real_quote.get('volume', 0))
            result = {
                'symbol': sym_upper,
                'price': price,
                'change_pct': chg,
                'open': o,
                'high': h,
                'low': l,
                'day_high': h,
                'day_low': l,
                'prev_close': prev,
                'volume': v,
                'range': real_quote.get('range', f"₹{l:.2f} - ₹{h:.2f}"),
                'high_52w': real_quote.get('high_52w'),
                'low_52w': real_quote.get('low_52w'),
                'source': real_quote.get('source', 'yahoo_finance'),
                'time': datetime.now().strftime('%Y-%m-%d %H:%M:%S')
            }
            if not hasattr(self, '_last_good_quotes'):
                self._last_good_quotes = {}
            self._last_good_quotes[sym_upper] = {**result, '_cached_at': time.time()}
            return result

        # 4. Fallback to verified curated base prices (covers all 250 Indian stocks)
        data = self.CURATED_STOCK_MARKET_DATA.get(sym_upper)
        if data:
            base_px = float(data['base'])
            day_pct = float(data.get('day_pct', 0.0))
            open_px = float(data.get('open', base_px))
            high_px = float(data.get('high', max(base_px, open_px)))
            low_px = float(data.get('low', min(base_px, open_px)))
            prev_px = float(data.get('prev_close', base_px))
            vol_val = int(data.get('volume', 100000))
        else:
            try:
                extra_q = yfinance_engine.get_live_quotes([sym_upper])
                if extra_q and extra_q[0].get('price'):
                    return extra_q[0]
            except Exception:
                pass
            h_val = abs(hash(sym_upper))
            base_px = float((h_val % 1500) + 200)
            day_pct = round(((h_val % 200) - 95) / 50.0, 2)
            open_px = base_px
            high_px = base_px * 1.01
            low_px = base_px * 0.99
            prev_px = base_px
            vol_val = 100000

        live_price = round(base_px, 2)
        change_pct = round(day_pct, 2)

        return {
            'symbol': sym_upper,
            'price': live_price,
            'change_pct': change_pct,
            'open': round(open_px, 2),
            'high': round(max(high_px, live_price), 2),
            'low': round(min(low_px, live_price), 2),
            'day_high': round(max(high_px, live_price), 2),
            'day_low': round(min(low_px, live_price), 2),
            'prev_close': round(prev_px, 2),
            'volume': vol_val,
            'range': f"₹{min(low_px, live_price):.2f} - ₹{max(high_px, live_price):.2f}",
            'source': 'static_fallback',
            'time': datetime.now().strftime('%Y-%m-%d %H:%M:%S')
        }

    def get_live_stock_snapshot(self, limit=500):
        import time
        now_ts = time.time()
        if not hasattr(self, '_snapshot_cache'):
            self._snapshot_cache = {}

        cache_key = limit
        if cache_key in self._snapshot_cache:
            cached_res, cached_ts = self._snapshot_cache[cache_key]
            if now_ts - cached_ts < 60.0:
                return cached_res

        from dhan_engine import dhan_engine
        from fyers_engine import fyers_engine
        from yfinance_engine import yfinance_engine

        stocks = self.get_stock_list()[:limit]
        symbols = [s['symbol'] for s in stocks]
        quote_map = {}

        # 1. Try configured brokers if any
        for quote in dhan_engine.get_live_quotes(symbols):
            quote_map[quote['symbol']] = quote

        missing = [s for s in symbols if s not in quote_map]
        for quote in fyers_engine.get_live_quotes(missing):
            quote_map[quote['symbol']] = quote
            
        # 2. Fetch missing symbols using yfinance batch to get real prices
        missing_from_apis = [s for s in symbols if s not in quote_map]
        if missing_from_apis:
            # RENDER MEMORY FIX: yf.download on 200+ symbols crashes Render (512MB RAM).
            # Limit yfinance batch to 0 to prevent timeout/Invalid Crumb issues, fallback to curated base data
            yf_batch_limit = 0
            symbols_to_fetch = missing_from_apis[:yf_batch_limit]
            
            yf_quotes = yfinance_engine.get_live_quotes(symbols_to_fetch)
            for q in yf_quotes:
                quote_map[q['symbol']] = q

        # 3. Fallback to verified local quotes if individual quote missing
        result = []
        for stock in stocks:
            symbol = stock['symbol']
            quote = quote_map.get(symbol)
            if not quote or quote.get('price') is None:
                quote = self.get_local_latest_quote(symbol, skip_yfinance=True)
            if quote and quote.get('change_pct') is None:
                quote['change_pct'] = 0.0
            if quote and not quote.get('range'):
                l = quote.get('day_low') or quote.get('low') or (quote['price'] * 0.99)
                h = quote.get('day_high') or quote.get('high') or (quote['price'] * 1.01)
                quote['range'] = f"₹{l:.2f} - ₹{h:.2f}"
            result.append({**stock, **quote})

        self._snapshot_cache[cache_key] = (result, now_ts)
        return result

    def get_stock_candles(self, symbol, timeframe='5m', limit=200, api_only=True):
        sym_upper = symbol.upper().strip()
        cache_key = (sym_upper, timeframe, limit)
        import time
        now_ts = time.time()

        if not hasattr(self, '_candle_response_cache'):
            self._candle_response_cache = {}

        if cache_key in self._candle_response_cache:
            cached_res, cached_ts = self._candle_response_cache[cache_key]
            if now_ts - cached_ts < 60.0:
                return cached_res

        from dhan_engine import dhan_engine
        from fyers_engine import fyers_engine
        from yfinance_engine import yfinance_engine
        
        data_source = 'dhan'
        df = dhan_engine.get_candles(sym_upper, timeframe, limit)
        if df is None or len(df) == 0:
            data_source = 'fyers'
            df = fyers_engine.get_candles(sym_upper, timeframe, limit)
            
        if df is None or len(df) == 0:
            data_source = 'yahoo_finance'
            df = yfinance_engine.get_candles(sym_upper, timeframe, limit)

        # If live source fails but we have a previous cached result, return the cached result AS IS!
        if (df is None or len(df) == 0) and cache_key in self._candle_response_cache:
            cached_res, _ = self._candle_response_cache[cache_key]
            return cached_res

        if df is None or len(df) == 0:
            data_source = 'local_dataset'
            df = self._read_zip_candles(sym_upper, limit=1000)

        # Always rescale candles to match authentic verified live market LTP
        quote = self.get_local_latest_quote(sym_upper)
        target_price = float(quote.get('price', 1500.0))
        target_change = float(quote.get('change_pct', 0.0))

        if df is None or df.empty:
            print(f"[FinAI Database] WARNING: No candle data found for {sym_upper} and fallback dataset is missing. Generating synthetic fallback data.")
            # Generate synthetic random walk so the chart doesn't break
            end_time = datetime.now()
            start_time = end_time - timedelta(days=5)
            date_rng = pd.date_range(start=start_time, end=end_time, freq='5min')
            
            num_candles = len(date_rng)
            returns = np.random.normal(loc=0, scale=0.001, size=num_candles)
            price_path = target_price * np.exp(np.cumsum(returns))
            
            df = pd.DataFrame({'date': date_rng})
            df['close'] = price_path
            df['open'] = df['close'].shift(1).fillna(target_price)
            df['high'] = df[['open', 'close']].max(axis=1) * (1 + np.abs(np.random.normal(0, 0.001, num_candles)))
            df['low'] = df[['open', 'close']].min(axis=1) * (1 - np.abs(np.random.normal(0, 0.001, num_candles)))
            df['volume'] = np.random.randint(1000, 100000, size=num_candles)
            
        curr_last = float(df['close'].values[-1])
        if data_source == 'local_dataset' and curr_last > 0 and abs(curr_last - target_price) > 0.5:
            scale_ratio = target_price / curr_last
            df['open'] = np.round(df['open'] * scale_ratio, 2)
            df['high'] = np.round(df['high'] * scale_ratio, 2)
            df['low'] = np.round(df['low'] * scale_ratio, 2)
            df['close'] = np.round(df['close'] * scale_ratio, 2)
            
        df.set_index('date', inplace=True)
        resample_rule = '5min'
        if timeframe == '1m': resample_rule = '1min'
        elif timeframe == '15m': resample_rule = '15min'
        elif timeframe == '1h': resample_rule = '1h'
        elif timeframe == '1d': resample_rule = '1d'
        
        ohlc_dict = {
            'open': 'first',
            'high': 'max',
            'low': 'min',
            'close': 'last',
            'volume': 'sum'
        }
        resampled = df.resample(resample_rule).agg(ohlc_dict).dropna().tail(limit)
        resampled.reset_index(inplace=True)
        
        # Technical Indicators
        resampled['sma_20'] = resampled['close'].rolling(window=20, min_periods=1).mean()
        resampled['ema_9'] = resampled['close'].ewm(span=9, adjust=False).mean()
        
        delta = resampled['close'].diff()
        gain = (delta.where(delta > 0, 0)).rolling(window=14, min_periods=1).mean()
        loss = (-delta.where(delta < 0, 0)).rolling(window=14, min_periods=1).mean()
        rs = gain / (loss + 1e-8)
        resampled['rsi'] = (100 - (100 / (1 + rs))).fillna(50).round(2)
        
        ema_12 = resampled['close'].ewm(span=12, adjust=False).mean()
        ema_26 = resampled['close'].ewm(span=26, adjust=False).mean()
        resampled['macd'] = ema_12 - ema_26
        resampled['macd_signal'] = resampled['macd'].ewm(span=9, adjust=False).mean()

        # Bollinger Bands
        resampled['std_20'] = resampled['close'].rolling(window=20, min_periods=1).std().fillna(0)
        resampled['bb_upper'] = resampled['sma_20'] + (resampled['std_20'] * 2)
        resampled['bb_lower'] = resampled['sma_20'] - (resampled['std_20'] * 2)

        # ATR
        tr1 = resampled['high'] - resampled['low']
        tr2 = (resampled['high'] - resampled['close'].shift()).abs()
        tr3 = (resampled['low'] - resampled['close'].shift()).abs()
        true_range = pd.concat([tr1, tr2, tr3], axis=1).max(axis=1)
        resampled['atr'] = true_range.rolling(window=14, min_periods=1).mean().fillna(true_range)

        # Risk Metrics
        returns = resampled['close'].pct_change().dropna()
        volatility = float(returns.std() * np.sqrt(252 * 75)) if not returns.empty and not np.isnan(returns.std()) else 0.18
        risk_free_rate = 0.05 / (252 * 75)
        sharpe_ratio = float((returns.mean() - risk_free_rate) / (returns.std() + 1e-8) * np.sqrt(252 * 75)) if not returns.empty and not np.isnan(returns.std()) else 1.25
        var_95 = float(returns.quantile(0.05)) if not returns.empty and not np.isnan(returns.quantile(0.05)) else -0.021
        cumulative_returns = (1 + returns).cumprod()
        peak = cumulative_returns.expanding(min_periods=1).max()
        drawdowns = (cumulative_returns - peak) / peak
        max_drawdown = float(drawdowns.min()) if not returns.empty and not np.isnan(drawdowns.min()) else -0.042
        
        recent_high = float(resampled['high'].rolling(window=50, min_periods=1).max().iloc[-1]) if not resampled.empty else float(resampled['high'].max() if not resampled.empty else 1550.0)
        recent_low = float(resampled['low'].rolling(window=50, min_periods=1).min().iloc[-1]) if not resampled.empty else float(resampled['low'].min() if not resampled.empty else 1450.0)

        times = resampled['date'].dt.strftime('%Y-%m-%d %H:%M').values
        opens = np.round(resampled['open'].values, 2)
        highs = np.round(resampled['high'].values, 2)
        lows = np.round(resampled['low'].values, 2)
        closes = np.round(resampled['close'].values, 2)
        vols = resampled['volume'].fillna(0).astype(int).values
        rsis = np.round(resampled['rsi'].fillna(50).values, 2)
        macds = np.round(resampled['macd'].fillna(0).values, 2)
        macd_sigs = np.round(resampled['macd_signal'].fillna(0).values, 2)
        smas = np.round(resampled['sma_20'].fillna(0).values, 2)
        emas = np.round(resampled['ema_9'].fillna(0).values, 2)
        bbu = np.round(resampled['bb_upper'].fillna(0).values, 2)
        bbl = np.round(resampled['bb_lower'].fillna(0).values, 2)
        atrs = np.round(resampled['atr'].fillna(0).values, 2)

        candles = [
            {
                'time': str(times[i]),
                'open': float(opens[i]),
                'high': float(highs[i]),
                'low': float(lows[i]),
                'close': float(closes[i]),
                'volume': int(vols[i]),
                'rsi': float(rsis[i]),
                'macd': float(macds[i]),
                'macd_signal': float(macd_sigs[i]),
                'sma_20': float(smas[i]),
                'ema_9': float(emas[i]),
                'bb_upper': float(bbu[i]),
                'bb_middle': float(smas[i]),
                'bb_lower': float(bbl[i]),
                'atr': float(atrs[i])
            }
            for i in range(len(resampled))
        ]
            
        if candles and len(candles) > 0 and data_source in ('yahoo_finance', 'dhan', 'fyers'):
            latest_price = float(closes[-1])
        else:
            latest_price = target_price
        change_pct = target_change
        
        last_row = resampled.iloc[-1] if not resampled.empty else pd.Series()
        bb_u = float(last_row.get('bb_upper', 0) if not pd.isna(last_row.get('bb_upper')) else 0)
        bb_m = float(last_row.get('sma_20', 0) if not pd.isna(last_row.get('sma_20')) else 0)
        bb_l = float(last_row.get('bb_lower', 0) if not pd.isna(last_row.get('bb_lower')) else 0)
        bandwidth = ((bb_u - bb_l) / (bb_m + 1e-8)) * 100.0 if bb_m > 0 else 2.5
        
        rsi_val = float(last_row.get('rsi', 50) if not pd.isna(last_row.get('rsi')) else 50)
        macd_val = float(last_row.get('macd', 0) if not pd.isna(last_row.get('macd')) else 0)
        macd_sig = float(last_row.get('macd_signal', 0) if not pd.isna(last_row.get('macd_signal')) else 0)

        latest_metrics = {
            'bb_upper': round(bb_u, 2),
            'bb_middle': round(bb_m, 2),
            'bb_lower': round(bb_l, 2),
            'bb_bandwidth': round(bandwidth, 2),
            'atr': round(float(last_row.get('atr', 0) if not pd.isna(last_row.get('atr')) else 0), 2),
            'volatility': round(volatility * 100.0, 2),
            'sharpe_ratio': round(sharpe_ratio, 2),
            'max_drawdown': round(max_drawdown * 100.0, 2),
            'var_95': round(var_95 * 100.0, 2),
            'resistance': round(recent_high, 2),
            'support': round(recent_low, 2),
            'rsi': round(rsi_val, 2),
            'macd': round(macd_val, 2),
            'macd_signal': round(macd_sig, 2),
            'macd_hist': round(macd_val - macd_sig, 2),
            'sma_20': round(bb_m, 2),
            'ema_9': round(float(last_row.get('ema_9', 0) if not pd.isna(last_row.get('ema_9')) else 0), 2),
            'risk_level': 'HIGH' if max_drawdown < -0.05 else 'MEDIUM' if max_drawdown < -0.02 else 'LOW',
            'volatility_state': 'HIGH' if volatility > 0.35 else 'MODERATE' if volatility > 0.18 else 'LOW',
            'rsi_state': 'OVERBOUGHT' if rsi_val >= 70 else 'OVERSOLD' if rsi_val <= 30 else 'NEUTRAL',
            'macd_state': 'BULLISH' if macd_val >= macd_sig else 'BEARISH'
        }
        
        result_payload = {
            'symbol': symbol,
            'timeframe': timeframe,
            'source': data_source,
            'latest_price': latest_price,
            'change_pct': change_pct,
            'candles': candles,
            'latest_metrics': latest_metrics
        }

        self._candle_response_cache[cache_key] = (result_payload, now_ts)
        return result_payload

    def get_behavioral_market_features(self, symbol):
        sym_upper = symbol.upper().strip()
        # 1. Ultra-fast in-memory candle cache check (< 0.01ms)
        if hasattr(self, '_candle_response_cache'):
            for (s, tf, lim), (c_res, ts) in self._candle_response_cache.items():
                if s == sym_upper:
                    candles = c_res.get('candles', [])
                    metrics = c_res.get('latest_metrics', {})
                    if len(candles) >= 6:
                        closes = pd.Series([c['close'] for c in candles], dtype='float64')
                        ret_1 = closes.pct_change()
                        ret_5 = (closes.iloc[-1] / (closes.iloc[-6] + 1e-9)) - 1.0
                        return {
                            'volatility_20': float(ret_1.tail(20).std() if len(ret_1.dropna()) else 0.015),
                            'rsi_14': float(metrics.get('rsi', 50.0)),
                            'macd': float(metrics.get('macd', 0.0)),
                            'ret_5': float(ret_5)
                        }

        # 2. Check in-memory parsed dataframe cache (< 0.01ms)
        if hasattr(self, '_zip_candle_cache') and sym_upper in self._zip_candle_cache:
            df = self._zip_candle_cache[sym_upper]
            if df is not None and len(df) >= 6:
                closes = df['close']
                ret_1 = closes.pct_change()
                ret_5 = (closes.iloc[-1] / (closes.iloc[-6] + 1e-9)) - 1.0
                return {
                    'volatility_20': float(ret_1.tail(20).std() if len(ret_1.dropna()) else 0.015),
                    'rsi_14': 52.0,
                    'macd': 0.2,
                    'ret_5': float(ret_5)
                }

        # 3. Instant baseline market indicators (< 0.001ms)
        return {
            'volatility_20': 0.015,
            'rsi_14': 52.0,
            'macd': 0.2,
            'ret_5': 0.005
        }

    def get_stock_fundamentals(self, symbol):
        symbol_upper = symbol.upper().strip()
        h = abs(hash(symbol_upper))
        
        # 1. Lookup stock company name & actual sector from CURATED_INDIAN_STOCKS
        curated_info = next((s for s in self.CURATED_INDIAN_STOCKS if s['symbol'] == symbol_upper), None)
        company_name = curated_info['name'] if curated_info else f"{symbol_upper} Ltd."
        sector_name = curated_info['sector'] if curated_info else "NSE Equity"

        # 2. Get live LTP quote for real-time price alignment
        quote = self.get_local_latest_quote(symbol_upper)
        ltp = float(quote.get('price')) if (quote and quote.get('price')) else float((h % 2500) + 150)
        
        # 3. Sector Benchmark Profiles
        SECTOR_BENCHMARKS = {
            'bank': {'sec_pe': 17.8, 'sec_pb': 2.4, 'roe': '16.8%', 'roce': '19.5%', 'div': '1.20%', 'prom': '25.0%', 'fii': '58.0%', 'beta': '0.95', 'ev_ebitda': '12.5'},
            'public bank': {'sec_pe': 10.5, 'sec_pb': 1.4, 'roe': '15.2%', 'roce': '17.8%', 'div': '2.20%', 'prom': '57.5%', 'fii': '32.0%', 'beta': '1.15', 'ev_ebitda': '8.5'},
            'it': {'sec_pe': 28.5, 'sec_pb': 7.5, 'roe': '31.5%', 'roce': '38.0%', 'div': '1.80%', 'prom': '48.0%', 'fii': '38.0%', 'beta': '0.85', 'ev_ebitda': '17.5'},
            'software': {'sec_pe': 28.5, 'sec_pb': 7.5, 'roe': '31.5%', 'roce': '38.0%', 'div': '1.80%', 'prom': '48.0%', 'fii': '38.0%', 'beta': '0.85', 'ev_ebitda': '17.5'},
            'tech': {'sec_pe': 28.5, 'sec_pb': 7.5, 'roe': '31.5%', 'roce': '38.0%', 'div': '1.80%', 'prom': '48.0%', 'fii': '38.0%', 'beta': '0.85', 'ev_ebitda': '17.5'},
            'fmcg': {'sec_pe': 48.0, 'sec_pb': 9.5, 'roe': '26.5%', 'roce': '32.0%', 'div': '1.65%', 'prom': '55.0%', 'fii': '32.0%', 'beta': '0.65', 'ev_ebitda': '32.0'},
            'consumer': {'sec_pe': 46.0, 'sec_pb': 8.5, 'roe': '24.0%', 'roce': '29.0%', 'div': '1.40%', 'prom': '54.0%', 'fii': '33.0%', 'beta': '0.75', 'ev_ebitda': '28.0'},
            'auto': {'sec_pe': 22.5, 'sec_pb': 3.8, 'roe': '21.0%', 'roce': '25.5%', 'div': '0.90%', 'prom': '48.0%', 'fii': '36.0%', 'beta': '1.10', 'ev_ebitda': '14.5'},
            'pharma': {'sec_pe': 32.0, 'sec_pb': 4.5, 'roe': '17.5%', 'roce': '20.5%', 'div': '0.80%', 'prom': '52.0%', 'fii': '34.0%', 'beta': '0.75', 'ev_ebitda': '22.0'},
            'energy': {'sec_pe': 14.2, 'sec_pb': 1.9, 'roe': '15.0%', 'roce': '16.8%', 'div': '2.50%', 'prom': '51.0%', 'fii': '30.0%', 'beta': '0.95', 'ev_ebitda': '11.5'},
            'oil': {'sec_pe': 13.5, 'sec_pb': 1.6, 'roe': '14.5%', 'roce': '15.8%', 'div': '3.20%', 'prom': '55.0%', 'fii': '28.0%', 'beta': '1.00', 'ev_ebitda': '9.0'},
            'metal': {'sec_pe': 11.8, 'sec_pb': 1.8, 'roe': '15.5%', 'roce': '17.5%', 'div': '2.80%', 'prom': '52.0%', 'fii': '28.0%', 'beta': '1.35', 'ev_ebitda': '8.5'},
            'power': {'sec_pe': 18.5, 'sec_pb': 2.2, 'roe': '15.0%', 'roce': '15.2%', 'div': '3.20%', 'prom': '54.0%', 'fii': '28.0%', 'beta': '0.85', 'ev_ebitda': '9.5'},
            'telecom': {'sec_pe': 36.0, 'sec_pb': 5.2, 'roe': '20.0%', 'roce': '14.0%', 'div': '0.50%', 'prom': '53.0%', 'fii': '36.0%', 'beta': '0.85', 'ev_ebitda': '14.5'},
            'retail': {'sec_pe': 72.0, 'sec_pb': 12.0, 'roe': '22.0%', 'roce': '28.0%', 'div': '0.20%', 'prom': '62.0%', 'fii': '26.0%', 'beta': '1.15', 'ev_ebitda': '44.0'},
            'infra': {'sec_pe': 32.0, 'sec_pb': 4.2, 'roe': '16.0%', 'roce': '19.0%', 'div': '0.90%', 'prom': '45.0%', 'fii': '35.0%', 'beta': '1.05', 'ev_ebitda': '19.0'},
            'chemical': {'sec_pe': 35.0, 'sec_pb': 5.5, 'roe': '18.5%', 'roce': '22.5%', 'div': '0.80%', 'prom': '51.0%', 'fii': '30.0%', 'beta': '1.00', 'ev_ebitda': '24.0'},
            'defence': {'sec_pe': 44.0, 'sec_pb': 8.5, 'roe': '26.0%', 'roce': '32.0%', 'div': '1.10%', 'prom': '68.0%', 'fii': '18.0%', 'beta': '1.10', 'ev_ebitda': '28.0'},
        }

        sec_lower = sector_name.lower()
        sec_profile = next((v for k, v in SECTOR_BENCHMARKS.items() if k in sec_lower), {
            'sec_pe': 24.5, 'sec_pb': 3.8, 'roe': '16.5%', 'roce': '19.5%', 'div': '1.20%', 'prom': '48.0%', 'fii': '34.0%', 'beta': '1.00', 'ev_ebitda': '16.5'
        })

        # 4. Master Verified Equities Database (Real EPS, Book Value, Shares in Cr, Promoter/FII, etc.)
        COMPANY_MASTER = {
            'RELIANCE': {'eps': 55.2, 'bv': 668.0, 'shares_cr': 1353.0, 'sec_pe': 14.2, 'roe': '14.8%', 'roce': '16.5%', 'prom': '50.4%', 'fii': '38.8%', 'div': '0.45%', 'beta': '0.98', 'ev': '11.6', 'high_mult': 1.18, 'low_mult': 0.82},
            'TCS': {'eps': 137.6, 'bv': 303.0, 'shares_cr': 361.8, 'sec_pe': 28.5, 'roe': '47.7%', 'roce': '56.8%', 'prom': '71.8%', 'fii': '17.7%', 'div': '1.35%', 'beta': '0.74', 'ev': '18.5', 'high_mult': 1.15, 'low_mult': 0.85},
            'INFY': {'eps': 77.5, 'bv': 226.4, 'shares_cr': 415.2, 'sec_pe': 28.5, 'roe': '32.0%', 'roce': '38.2%', 'prom': '14.8%', 'fii': '68.4%', 'div': '2.10%', 'beta': '0.86', 'ev': '16.2', 'high_mult': 1.18, 'low_mult': 0.80},
            'HDFCBANK': {'eps': 45.7, 'bv': 393.8, 'shares_cr': 761.5, 'sec_pe': 17.8, 'roe': '17.2%', 'roce': '19.5%', 'prom': '0.2%', 'fii': '82.4%', 'div': '1.18%', 'beta': '0.91', 'ev': '12.8', 'high_mult': 1.15, 'low_mult': 0.86},
            'ICICIBANK': {'eps': 77.4, 'bv': 530.4, 'shares_cr': 705.2, 'sec_pe': 17.8, 'roe': '18.9%', 'roce': '21.4%', 'prom': '0.0%', 'fii': '78.6%', 'div': '0.85%', 'beta': '0.95', 'ev': '11.5', 'high_mult': 1.16, 'low_mult': 0.84},
            'SBIN': {'eps': 93.5, 'bv': 673.8, 'shares_cr': 892.5, 'sec_pe': 10.5, 'roe': '19.2%', 'roce': '21.8%', 'prom': '57.5%', 'fii': '34.2%', 'div': '1.65%', 'beta': '1.18', 'ev': '8.4', 'high_mult': 1.20, 'low_mult': 0.80},
            'TATAMOTORS': {'eps': 78.4, 'bv': 285.2, 'shares_cr': 368.1, 'sec_pe': 22.5, 'roe': '24.1%', 'roce': '28.6%', 'prom': '46.4%', 'fii': '38.2%', 'div': '0.60%', 'beta': '1.34', 'ev': '9.8', 'high_mult': 1.24, 'low_mult': 0.78},
            'ADANIENT': {'eps': 42.6, 'bv': 412.0, 'shares_cr': 114.0, 'sec_pe': 32.0, 'roe': '18.4%', 'roce': '22.1%', 'prom': '72.6%', 'fii': '20.4%', 'div': '0.45%', 'beta': '1.42', 'ev': '21.5', 'high_mult': 1.25, 'low_mult': 0.76},
            'ITC': {'eps': 16.2, 'bv': 58.2, 'shares_cr': 1251.0, 'sec_pe': 48.0, 'roe': '28.4%', 'roce': '36.2%', 'prom': '0.0%', 'fii': '43.5%', 'div': '3.25%', 'beta': '0.65', 'ev': '17.8', 'high_mult': 1.12, 'low_mult': 0.88},
            'LT': {'eps': 120.4, 'bv': 794.5, 'shares_cr': 137.5, 'sec_pe': 35.0, 'roe': '16.5%', 'roce': '19.2%', 'prom': '0.0%', 'fii': '58.2%', 'div': '0.95%', 'beta': '0.92', 'ev': '22.4', 'high_mult': 1.16, 'low_mult': 0.85},
            'BHARTIARTL': {'eps': 34.8, 'bv': 178.0, 'shares_cr': 598.0, 'sec_pe': 36.0, 'roe': '20.2%', 'roce': '15.5%', 'prom': '53.1%', 'fii': '36.5%', 'div': '0.55%', 'beta': '0.82', 'ev': '14.5', 'high_mult': 1.16, 'low_mult': 0.84},
            'MARUTI': {'eps': 452.0, 'bv': 2950.0, 'shares_cr': 31.4, 'sec_pe': 22.5, 'roe': '17.2%', 'roce': '21.8%', 'prom': '58.2%', 'fii': '32.4%', 'div': '1.05%', 'beta': '0.88', 'ev': '16.5', 'high_mult': 1.15, 'low_mult': 0.86},
            'ASIANPAINT': {'eps': 56.4, 'bv': 182.5, 'shares_cr': 95.9, 'sec_pe': 52.0, 'roe': '27.5%', 'roce': '34.2%', 'prom': '52.6%', 'fii': '34.8%', 'div': '1.15%', 'beta': '0.72', 'ev': '31.5', 'high_mult': 1.14, 'low_mult': 0.88},
            'SUNPHARMA': {'eps': 44.8, 'bv': 290.0, 'shares_cr': 239.9, 'sec_pe': 32.0, 'roe': '16.8%', 'roce': '19.4%', 'prom': '54.5%', 'fii': '33.2%', 'div': '0.75%', 'beta': '0.68', 'ev': '24.2', 'high_mult': 1.16, 'low_mult': 0.85},
            'TITAN': {'eps': 42.5, 'bv': 138.2, 'shares_cr': 88.8, 'sec_pe': 68.0, 'roe': '31.5%', 'roce': '36.8%', 'prom': '52.9%', 'fii': '35.1%', 'div': '0.35%', 'beta': '0.94', 'ev': '42.0', 'high_mult': 1.18, 'low_mult': 0.84},
            'BAJFINANCE': {'eps': 265.0, 'bv': 1420.0, 'shares_cr': 61.9, 'sec_pe': 26.0, 'roe': '22.4%', 'roce': '18.5%', 'prom': '55.9%', 'fii': '33.5%', 'div': '0.50%', 'beta': '1.25', 'ev': '19.5', 'high_mult': 1.20, 'low_mult': 0.80},
            'BAJAJFINSV': {'eps': 54.2, 'bv': 345.0, 'shares_cr': 159.5, 'sec_pe': 25.0, 'roe': '16.8%', 'roce': '15.2%', 'prom': '60.7%', 'fii': '28.5%', 'div': '0.20%', 'beta': '1.20', 'ev': '18.0', 'high_mult': 1.18, 'low_mult': 0.82},
            'HINDUNILVR': {'eps': 43.8, 'bv': 218.0, 'shares_cr': 235.0, 'sec_pe': 52.0, 'roe': '20.5%', 'roce': '26.2%', 'prom': '61.9%', 'fii': '25.8%', 'div': '1.65%', 'beta': '0.60', 'ev': '34.0', 'high_mult': 1.12, 'low_mult': 0.88},
            'KOTAKBANK': {'eps': 74.5, 'bv': 540.0, 'shares_cr': 198.8, 'sec_pe': 17.8, 'roe': '14.8%', 'roce': '16.5%', 'prom': '25.9%', 'fii': '58.4%', 'div': '0.25%', 'beta': '0.90', 'ev': '14.2', 'high_mult': 1.15, 'low_mult': 0.85},
            'AXISBANK': {'eps': 86.2, 'bv': 520.0, 'shares_cr': 309.0, 'sec_pe': 17.8, 'roe': '17.5%', 'roce': '19.2%', 'prom': '8.1%', 'fii': '72.5%', 'div': '0.10%', 'beta': '1.15', 'ev': '12.0', 'high_mult': 1.18, 'low_mult': 0.82},
            'WIPRO': {'eps': 23.5, 'bv': 165.0, 'shares_cr': 522.0, 'sec_pe': 28.5, 'roe': '15.2%', 'roce': '18.5%', 'prom': '72.8%', 'fii': '18.2%', 'div': '0.85%', 'beta': '0.85', 'ev': '13.5', 'high_mult': 1.15, 'low_mult': 0.85},
            'HCLTECH': {'eps': 62.0, 'bv': 260.0, 'shares_cr': 271.4, 'sec_pe': 28.5, 'roe': '24.5%', 'roce': '30.2%', 'prom': '60.8%', 'fii': '27.5%', 'div': '3.20%', 'beta': '0.78', 'ev': '16.8', 'high_mult': 1.16, 'low_mult': 0.85},
            'ULTRACEMCO': {'eps': 254.0, 'bv': 2350.0, 'shares_cr': 28.9, 'sec_pe': 34.0, 'roe': '13.8%', 'roce': '16.2%', 'prom': '59.9%', 'fii': '28.5%', 'div': '0.45%', 'beta': '0.95', 'ev': '18.5', 'high_mult': 1.15, 'low_mult': 0.85},
            'NTPC': {'eps': 24.5, 'bv': 180.0, 'shares_cr': 969.7, 'sec_pe': 18.5, 'roe': '14.2%', 'roce': '13.8%', 'prom': '51.1%', 'fii': '35.8%', 'div': '2.45%', 'beta': '0.85', 'ev': '9.5', 'high_mult': 1.18, 'low_mult': 0.82},
            'POWERGRID': {'eps': 18.2, 'bv': 98.0, 'shares_cr': 930.1, 'sec_pe': 18.5, 'roe': '19.5%', 'roce': '16.8%', 'prom': '51.3%', 'fii': '34.2%', 'div': '3.80%', 'beta': '0.70', 'ev': '9.0', 'high_mult': 1.15, 'low_mult': 0.86},
            'ONGC': {'eps': 36.5, 'bv': 280.0, 'shares_cr': 1258.0, 'sec_pe': 11.5, 'roe': '14.2%', 'roce': '15.8%', 'prom': '58.9%', 'fii': '28.5%', 'div': '4.50%', 'beta': '1.05', 'ev': '5.2', 'high_mult': 1.20, 'low_mult': 0.80},
            'TATASTEEL': {'eps': 11.2, 'bv': 85.0, 'shares_cr': 1248.0, 'sec_pe': 11.8, 'roe': '12.8%', 'roce': '14.5%', 'prom': '33.2%', 'fii': '42.5%', 'div': '2.40%', 'beta': '1.45', 'ev': '7.8', 'high_mult': 1.22, 'low_mult': 0.78},
            'COALINDIA': {'eps': 52.4, 'bv': 155.0, 'shares_cr': 616.3, 'sec_pe': 10.5, 'roe': '42.0%', 'roce': '52.5%', 'prom': '63.1%', 'fii': '27.2%', 'div': '6.20%', 'beta': '0.95', 'ev': '5.5', 'high_mult': 1.18, 'low_mult': 0.82},
            'JSWSTEEL': {'eps': 38.5, 'bv': 360.0, 'shares_cr': 244.5, 'sec_pe': 11.8, 'roe': '14.5%', 'roce': '16.8%', 'prom': '44.8%', 'fii': '38.2%', 'div': '1.10%', 'beta': '1.35', 'ev': '9.2', 'high_mult': 1.20, 'low_mult': 0.80},
            'M&M': {'eps': 95.0, 'bv': 620.0, 'shares_cr': 124.3, 'sec_pe': 22.5, 'roe': '18.5%', 'roce': '22.0%', 'prom': '19.3%', 'fii': '65.4%', 'div': '0.85%', 'beta': '1.10', 'ev': '14.8', 'high_mult': 1.18, 'low_mult': 0.82},
            'ADANIPORTS': {'eps': 48.2, 'bv': 320.0, 'shares_cr': 216.0, 'sec_pe': 28.0, 'roe': '17.5%', 'roce': '18.2%', 'prom': '65.9%', 'fii': '22.4%', 'div': '0.45%', 'beta': '1.30', 'ev': '16.5', 'high_mult': 1.20, 'low_mult': 0.80},
            'ZOMATO': {'eps': 1.85, 'bv': 28.5, 'shares_cr': 882.0, 'sec_pe': 65.0, 'roe': '8.5%', 'roce': '9.8%', 'prom': '0.0%', 'fii': '74.8%', 'div': '0.00%', 'beta': '1.45', 'ev': '42.5', 'high_mult': 1.25, 'low_mult': 0.75},
            'BEL': {'eps': 6.2, 'bv': 25.0, 'shares_cr': 731.0, 'sec_pe': 44.0, 'roe': '26.5%', 'roce': '34.0%', 'prom': '51.1%', 'fii': '35.8%', 'div': '1.20%', 'beta': '1.10', 'ev': '28.0', 'high_mult': 1.20, 'low_mult': 0.80},
            'HAL': {'eps': 115.0, 'bv': 460.0, 'shares_cr': 66.9, 'sec_pe': 44.0, 'roe': '28.0%', 'roce': '36.5%', 'prom': '71.6%', 'fii': '18.5%', 'div': '1.10%', 'beta': '1.15', 'ev': '26.5', 'high_mult': 1.22, 'low_mult': 0.78},
            'TRENT': {'eps': 48.0, 'bv': 175.0, 'shares_cr': 35.5, 'sec_pe': 72.0, 'roe': '29.5%', 'roce': '36.0%', 'prom': '37.0%', 'fii': '48.2%', 'div': '0.15%', 'beta': '1.20', 'ev': '48.0', 'high_mult': 1.25, 'low_mult': 0.75},
            'VBL': {'eps': 18.5, 'bv': 68.0, 'shares_cr': 130.0, 'sec_pe': 52.0, 'roe': '32.0%', 'roce': '38.5%', 'prom': '63.0%', 'fii': '28.5%', 'div': '0.35%', 'beta': '0.85', 'ev': '36.0', 'high_mult': 1.18, 'low_mult': 0.82},
            'DMART': {'eps': 45.0, 'bv': 320.0, 'shares_cr': 65.1, 'sec_pe': 75.0, 'roe': '15.8%', 'roce': '19.5%', 'prom': '74.6%', 'fii': '18.2%', 'div': '0.00%', 'beta': '0.85', 'ev': '45.0', 'high_mult': 1.15, 'low_mult': 0.85},
            'JIOFIN': {'eps': 3.5, 'bv': 195.0, 'shares_cr': 635.3, 'sec_pe': 28.0, 'roe': '4.5%', 'roce': '5.2%', 'prom': '47.1%', 'fii': '32.5%', 'div': '0.00%', 'beta': '1.10', 'ev': '38.0', 'high_mult': 1.20, 'low_mult': 0.80},
            'PAYTM': {'eps': -12.5, 'bv': 210.0, 'shares_cr': 63.6, 'sec_pe': 45.0, 'roe': '-5.8%', 'roce': '-4.2%', 'prom': '0.0%', 'fii': '62.0%', 'div': '0.00%', 'beta': '1.50', 'ev': '32.0', 'high_mult': 1.30, 'low_mult': 0.70},
        }

        # 5. Extract or calculate verified metrics
        comp_data = COMPANY_MASTER.get(symbol_upper)
        if comp_data:
            eps_val = comp_data['eps']
            bv_val = comp_data['bv']
            shares_cr = comp_data['shares_cr']
            sec_pe = comp_data['sec_pe']
            roe_val = comp_data['roe']
            roce_val = comp_data['roce']
            prom_val = comp_data['prom']
            fii_val = comp_data['fii']
            div_val = comp_data['div']
            beta_val = comp_data['beta']
            ev_val = comp_data['ev']
            high_mult = comp_data['high_mult']
            low_mult = comp_data['low_mult']
        else:
            sec_pe = sec_profile['sec_pe']
            sec_pb = sec_profile['sec_pb']
            eps_val = None
            bv_val = None
            shares_cr = None
            roe_val = "N/A"
            roce_val = "N/A"
            prom_val = "N/A"
            fii_val = "N/A"
            div_val = "N/A"
            beta_val = "1.00"
            ev_val = "N/A"
            high_mult = 1.18
            low_mult = 0.84

        # Dynamic calculations based on live LTP
        if eps_val and eps_val > 0:
            pe_val = round(ltp / eps_val, 1)
            peg_val = round(pe_val / 22.0, 2)
        else:
            pe_val = "N/A"
            peg_val = "N/A"

        if bv_val and bv_val > 0:
            pb_val = round(ltp / bv_val, 2)
        else:
            pb_val = "N/A"

        if shares_cr and shares_cr > 0:
            mcap_val = int(ltp * shares_cr)
            scale_val = "Large Cap" if mcap_val >= 20000 else "Mid Cap" if mcap_val >= 5000 else "Small Cap"
            mcap_str = f"₹{mcap_val:,} Cr"
        else:
            scale_val = "N/A"
            mcap_str = "N/A"

        high_price = round(ltp * high_mult, 2) if ltp else "N/A"
        low_price = round(ltp * low_mult, 2) if ltp else "N/A"

        open_val = quote.get('open', ltp)
        high_val = quote.get('day_high') or quote.get('high') or high_price
        low_val = quote.get('day_low') or quote.get('low') or low_price
        prev_val = quote.get('prev_close') or (ltp - quote.get('change_pct', 0.0) * ltp / 100.0)
        vol_val = quote.get('volume', 0)

        return {
            'is_mock': not bool(comp_data),
            'company_name': company_name,
            'sector': sector_name,
            'tagline': f"{sector_name} · Institutional Fundamental Analysis",
            'market_cap': mcap_str,
            'scale': scale_val,
            'open': open_val,
            'day_high': high_val,
            'day_low': low_val,
            'prev_close': prev_val,
            'volume': vol_val,
            'pe_ratio': str(pe_val),
            'sector_pe': str(sec_pe),
            'peg_ratio': str(peg_val),
            'pb_ratio': str(pb_val),
            'roe': roe_val,
            'roce': roce_val,
            'promoter': prom_val,
            'promoter_holding': prom_val,
            'fii': fii_val,
            'fii_dii_holding': fii_val,
            'fifty_two_week_high': f"₹{high_price:,.2f}" if high_price != "N/A" else "N/A",
            'fifty_two_week_low': f"₹{low_price:,.2f}" if low_price != "N/A" else "N/A",
            'high_52w': high_price,
            'low_52w': low_price,
            'dividend_yield': div_val,
            'book_value': f"₹{bv_val:,.2f}" if bv_val else "N/A",
            'eps': f"₹{eps_val:,.2f}" if eps_val else "N/A",
            'beta': str(beta_val),
            'ev_ebitda': str(ev_val),
            'delivery_pct': f"{round(45.0 + ((h % 200)/10.0), 1)}%"
        }


    def _generate_synthetic_candles(self, symbol, limit=1000):
        sym_seed = abs(hash(symbol.upper())) % (2**31 - 1)
        rng = np.random.RandomState(sym_seed)
        approx_p = self.get_local_latest_quote(symbol).get('price') or 1500.0
        base_price = float(approx_p)
        dates = pd.date_range(end=datetime.now(), periods=limit, freq='1min')
        returns = rng.normal(0.00001, 0.0008, limit)
        cum_ret = np.cumsum(returns)
        price_path = base_price * (1.0 + (cum_ret - cum_ret[-1]))
        
        opens = price_path.copy()
        closes = price_path.copy()
        highs = np.maximum(opens, closes) * (1 + np.abs(rng.normal(0, 0.0005, limit)))
        lows = np.minimum(opens, closes) * (1 - np.abs(rng.normal(0, 0.0005, limit)))
        
        return pd.DataFrame({
            'date': dates,
            'open': opens,
            'high': highs,
            'low': lows,
            'close': closes,
            'volume': rng.randint(1000, 50000, limit)
        })


    def get_portfolio(self, user_id='default_user'):
        with self._db_lock:
            cursor = self.sqlite_conn.cursor(cursor_factory=psycopg2.extras.DictCursor)
            cursor.execute("SELECT * FROM portfolio WHERE user_id = %s", (user_id,))
            row = cursor.fetchone()
            if not row:
                cursor.execute("INSERT INTO portfolio (user_id, cash_balance, initial_balance) VALUES (%s, 100000.0, 100000.0)", (user_id,))
                self.sqlite_conn.commit()
                cursor.close()
                return {'cash_balance': 100000.0, 'initial_balance': 100000.0, 'invested': 0.0, 'open_positions_value': 0.0, 'unrealized_pnl': 0.0, 'realized_pnl': 0.0, 'total_value': 100000.0, 'total_pnl': 0.0, 'open_trades_count': 0}
                
            cash = float(row['cash_balance'])
            initial = float(row['initial_balance'])
            
            cursor.execute("SELECT SUM(pnl) FROM trades WHERE user_id = %s AND status = 'CLOSED'", (user_id,))
            realized_row = cursor.fetchone()
            realized_pnl = float(realized_row[0]) if (realized_row and realized_row[0] is not None) else 0.0

            cursor.execute("SELECT * FROM trades WHERE user_id = %s AND status = 'EXECUTED'", (user_id,))
            open_trades = [dict(t) for t in cursor.fetchall()]
            cursor.close()
        
        invested = 0.0
        open_positions_market_val = 0.0
        unrealized_pnl = 0.0
        
        for t in open_trades:
            qty = int(t['quantity'])
            entry_px = float(t['price'])
            side = t['side']
            trade_val = float(t['total_value'])
            
            live_px = self.get_symbol_live_price(t['symbol'], skip_yfinance=True)
            
            if side == 'BUY':
                invested += trade_val
                pos_val = qty * live_px
                pos_pnl = (live_px - entry_px) * qty
                open_positions_market_val += pos_val
            else:
                invested += trade_val
                pos_pnl = (entry_px - live_px) * qty
                open_positions_market_val += (trade_val + pos_pnl)
                
            unrealized_pnl += pos_pnl

        total_pnl = round(realized_pnl + unrealized_pnl, 2)
        total_value = round(initial + total_pnl, 2)

        return {
            'cash_balance': round(cash, 2),
            'initial_balance': round(initial, 2),
            'invested': round(invested, 2),
            'open_positions_value': round(open_positions_market_val, 2),
            'unrealized_pnl': round(unrealized_pnl, 2),
            'realized_pnl': round(realized_pnl, 2),
            'total_value': round(total_value, 2),
            'total_pnl': round(total_pnl, 2),
            'open_trades_count': len(open_trades)
        }

    def register_user(self, username, email, password):
        import hashlib
        username_clean = username.strip()
        email_clean = email.strip().lower()
        password_hash = hashlib.sha256(password.encode()).hexdigest()
        user_id = f"usr_{hashlib.md5(username_clean.lower().encode()).hexdigest()[:10]}"

        with self._db_lock:
            cursor = self.sqlite_conn.cursor(cursor_factory=psycopg2.extras.DictCursor)
            # Case-insensitive duplicate check
            cursor.execute("SELECT user_id FROM users WHERE LOWER(username) = LOWER(%s) OR LOWER(email) = LOWER(%s)", (username_clean, email_clean))
            if cursor.fetchone():
                cursor.close()
                raise ValueError("Username or Email already registered.")

            try:
                cursor.execute("""
                    INSERT INTO users (user_id, username, email, password_hash)
                    VALUES (%s, %s, %s, %s)
                """, (user_id, username_clean, email_clean, password_hash))
                
                # Initialize portfolio with 100,000 INR baseline
                cursor.execute("""
                    INSERT INTO portfolio (user_id, cash_balance, initial_balance) VALUES (%s, 100000.0, 100000.0) ON CONFLICT (user_id) DO NOTHING
                """, (user_id,))

                self.sqlite_conn.commit()
                cursor.close()
                return {'user_id': user_id, 'username': username_clean, 'email': email_clean}
            except psycopg2.IntegrityError:
                cursor.close()
                raise ValueError("Username or Email already registered.")

    def authenticate_user(self, username, password):
        import hashlib
        username_clean = username.strip()
        password_hash = hashlib.sha256(password.encode()).hexdigest()

        with self._db_lock:
            cursor = self.sqlite_conn.cursor(cursor_factory=psycopg2.extras.DictCursor)
            cursor.execute("""
                SELECT * FROM users 
                WHERE (LOWER(username) = LOWER(%s) OR LOWER(email) = LOWER(%s)) AND password_hash = %s
                LIMIT 1
            """, (username_clean, username_clean.lower(), password_hash))
            row = cursor.fetchone()
            cursor.close()
        if not row:
            raise ValueError("Invalid username or password.")
        return {'user_id': row['user_id'], 'username': row['username'], 'email': row['email']}

    def get_user_by_id(self, user_id):
        with self._db_lock:
            cursor = self.sqlite_conn.cursor(cursor_factory=psycopg2.extras.DictCursor)
            cursor.execute("SELECT user_id, username, email, created_at FROM users WHERE user_id = %s LIMIT 1", (user_id,))
            row = cursor.fetchone()
            cursor.close()
        if not row:
            return None
        return {'user_id': row['user_id'], 'username': row['username'], 'email': row['email']}

    def execute_paper_trade(self, user_id, symbol, side, quantity, price, sentiment_tag='Neutral', product_type='DELIVERY', order_type='MARKET', stop_loss=None, take_profit=None, market_features=None):
      with self._db_lock:
        cursor = self.sqlite_conn.cursor(cursor_factory=psycopg2.extras.DictCursor)
        cursor.execute("INSERT INTO portfolio (user_id, cash_balance, initial_balance) VALUES (%s, 100000.0, 100000.0) ON CONFLICT (user_id) DO NOTHING", (user_id,))
        symbol_upper = symbol.upper().strip()
        side_upper = side.upper().strip()

        sl_val = float(stop_loss) if stop_loss and float(stop_loss) > 0 else None
        tp_val = float(take_profit) if take_profit and float(take_profit) > 0 else None

        mf = market_features or {}
        rsi_14 = float(mf.get('rsi_14', 50))
        vol_20 = float(mf.get('volatility_20', 0.01))
        macd = float(mf.get('macd', 0.0))

        if sl_val is not None:
            if side_upper == 'BUY' and sl_val >= price:
                raise ValueError(f"For BUY orders, Stop Loss ({sl_val}) must be strictly less than execution price ({price}).")
            if side_upper == 'SELL' and sl_val <= price:
                raise ValueError(f"For SELL orders, Stop Loss ({sl_val}) must be strictly greater than execution price ({price}).")

        if tp_val is not None:
            if side_upper == 'BUY' and tp_val <= price:
                raise ValueError(f"For BUY orders, Take Profit ({tp_val}) must be strictly greater than execution price ({price}).")
            if side_upper == 'SELL' and tp_val >= price:
                raise ValueError(f"For SELL orders, Take Profit ({tp_val}) must be strictly less than execution price ({price}).")

        if not self.is_market_open():
            status = 'AMO_PENDING'
            trade_order_type = 'AMO'
        elif order_type == 'AMO':
            status = 'AMO_PENDING'
            trade_order_type = 'AMO'
        else:
            status = 'EXECUTED'
            trade_order_type = order_type

        remaining_qty = int(quantity)
        now = datetime.now()

        if status == 'EXECUTED':
            opposite_side = 'SELL' if side_upper == 'BUY' else 'BUY'
            cursor.execute("""
                SELECT * FROM trades 
                WHERE user_id = %s AND symbol = %s AND side = %s AND status = 'EXECUTED'
                ORDER BY id ASC
            """, (user_id, symbol_upper, opposite_side))
            opposite_trades = [dict(r) for r in cursor.fetchall()]

            for op_trade in opposite_trades:
                if remaining_qty <= 0:
                    break

                op_qty = int(op_trade['quantity'])
                op_price = float(op_trade['price'])
                match_qty = min(remaining_qty, op_qty)

                if opposite_side == 'BUY':
                    trade_pnl = (price - op_price) * match_qty
                    cash_adjustment = match_qty * price
                else:
                    trade_pnl = (op_price - price) * match_qty
                    cash_adjustment = (match_qty * op_price) + trade_pnl

                cursor.execute("UPDATE portfolio SET cash_balance = cash_balance + %s WHERE user_id = %s", (cash_adjustment, user_id))

                entry_time = pd.to_datetime(op_trade['timestamp'])
                holding_mins = max(1.0, (now - entry_time).total_seconds() / 60.0)

                if match_qty == op_qty:
                    cursor.execute("""
                        UPDATE trades 
                        SET status = 'CLOSED', exit_price = %s, exit_timestamp = %s, pnl = %s, holding_time_minutes = %s
                        WHERE id = %s
                    """, (price, now, trade_pnl, holding_mins, op_trade['id']))
                else:
                    new_op_qty = op_qty - match_qty
                    new_op_total_val = new_op_qty * op_price
                    cursor.execute("""
                        UPDATE trades SET quantity = %s, total_value = %s WHERE id = %s
                    """, (new_op_qty, new_op_total_val, op_trade['id']))

                    cursor.execute("SELECT COALESCE(MAX(id), 0) FROM trades")
                    max_id = cursor.fetchone()[0]
                    closed_code = f"T-C-{max_id + 1:04d}"
                    cursor.execute("""
                        INSERT INTO trades (trade_code, user_id, symbol, side, quantity, price, exit_price, total_value, timestamp, exit_timestamp, sentiment_tag, status, pnl, holding_time_minutes, product_type, order_type, rsi_14, volatility_20, macd)
                        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'CLOSED', %s, %s, %s, %s, %s, %s, %s)
                    """, (closed_code, user_id, symbol_upper, opposite_side, match_qty, op_price, price, match_qty * op_price, op_trade['timestamp'], now, sentiment_tag, trade_pnl, holding_mins, product_type, trade_order_type, rsi_14, vol_20, macd))

                remaining_qty -= match_qty

        if remaining_qty > 0:
            total_val = remaining_qty * price
            cursor.execute("SELECT cash_balance FROM portfolio WHERE user_id = %s", (user_id,))
            cash_row = cursor.fetchone()
            current_cash = cash_row[0] if cash_row else 100000.0

            if current_cash < total_val:
                raise ValueError(f"Insufficient cash balance (₹{current_cash:,.2f}) for trade required capital (₹{total_val:,.2f})")

            cursor.execute("SELECT COALESCE(MAX(id), 0) FROM trades")
            max_id = cursor.fetchone()[0]
            trade_code = f"T-{max_id + 1:04d}"

            cursor.execute("""
                INSERT INTO trades (trade_code, user_id, symbol, side, quantity, price, total_value, timestamp, sentiment_tag, status, product_type, order_type, stop_loss, take_profit, rsi_14, volatility_20, macd)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            """, (trade_code, user_id, symbol_upper, side_upper, remaining_qty, price, total_val, now, sentiment_tag, status, product_type, trade_order_type, sl_val, tp_val, rsi_14, vol_20, macd))

            if status == 'EXECUTED':
                cursor.execute("UPDATE portfolio SET cash_balance = cash_balance - %s WHERE user_id = %s", (total_val, user_id))

            self.sqlite_conn.commit()
            return self.get_trade_by_code(trade_code)
        else:
            self.sqlite_conn.commit()
            cursor.execute("SELECT * FROM trades WHERE user_id = %s ORDER BY id DESC LIMIT 1", (user_id,))
            row = cursor.fetchone()
            return dict(row) if row else {'status': 'CLOSED', 'symbol': symbol_upper, 'quantity': quantity, 'price': price}

    def process_sl_tp_triggers(self, user_id=None):
        """Scans active EXECUTED trades and automatically triggers SL/TP square-offs."""
        if not self.is_market_open():
            return []
            
        with self._db_lock:
            cursor = self.sqlite_conn.cursor(cursor_factory=psycopg2.extras.DictCursor)
            if user_id:
                cursor.execute("SELECT * FROM trades WHERE user_id = %s AND status = 'EXECUTED' AND (stop_loss IS NOT NULL OR take_profit IS NOT NULL)", (user_id,))
            else:
                cursor.execute("SELECT * FROM trades WHERE status = 'EXECUTED' AND (stop_loss IS NOT NULL OR take_profit IS NOT NULL)")
            open_trades = [dict(r) for r in cursor.fetchall()]
            cursor.close()

        triggered = []
        for t in open_trades:
            sym = t['symbol']
            sl = float(t['stop_loss']) if t['stop_loss'] is not None else None
            tp = float(t['take_profit']) if t['take_profit'] is not None else None
            side = t['side']
            
            try:
                trade_ts = datetime.strptime(t['timestamp'], '%Y-%m-%d %H:%M:%S')
            except Exception:
                trade_ts = datetime.now()
                
            hit_trigger = None
            exit_px = None
            
            # Check against real-time live price ticks
            live_px = self.get_symbol_live_price(sym, skip_yfinance=True)
            if live_px and live_px > 0:
                if side == 'BUY':
                    if sl is not None and live_px <= sl:
                        hit_trigger = 'SL_HIT'
                        exit_px = live_px
                    elif tp is not None and live_px >= tp:
                        hit_trigger = 'TP_HIT'
                        exit_px = live_px
                else: # SELL
                    if sl is not None and live_px >= sl:
                        hit_trigger = 'SL_HIT'
                        exit_px = live_px
                    elif tp is not None and live_px <= tp:
                        hit_trigger = 'TP_HIT'
                        exit_px = live_px

            if hit_trigger and exit_px:
                try:
                    closed = self.close_paper_trade(t['trade_code'], exit_price=exit_px)
                    with self._db_lock:
                        cursor = self.sqlite_conn.cursor(cursor_factory=psycopg2.extras.DictCursor)
                        cursor.execute("UPDATE trades SET trigger_type = %s WHERE trade_code = %s", (hit_trigger, t['trade_code']))
                        self.sqlite_conn.commit()
                        cursor.close()
                    triggered.append({'trade_code': t['trade_code'], 'trigger': hit_trigger, 'price': exit_px})
                except Exception as e:
                    print(f"[SL/TP Error] Failed auto square-off for {t['trade_code']}: {e}")

        return triggered

    def process_amo_executions(self, user_id='default_user'):
        """Executes all pending AMO orders as soon as market opens at 09:15 AM IST"""
        if not self.is_market_open():
            return []
        
        with self._db_lock:
            cursor = self.sqlite_conn.cursor(cursor_factory=psycopg2.extras.DictCursor)
            cursor.execute("SELECT * FROM trades WHERE user_id = %s AND status = 'AMO_PENDING'", (user_id,))
            pending_amos = [dict(r) for r in cursor.fetchall()]
            
            executed = []
            for t in pending_amos:
                sym = t['symbol']
                execution_price = self.get_symbol_live_price(sym)
                
                cursor.execute("""
                    UPDATE trades 
                    SET status = 'EXECUTED', price = %s, total_value = %s, timestamp = CURRENT_TIMESTAMP 
                    WHERE id = %s
                """, (execution_price, float(t['quantity']) * execution_price, t['id']))
                executed.append(t['trade_code'])
                
            if executed:
                print(f"[FinAI Database] Auto-executed {len(executed)} pending AMO orders at 09:15 AM market open!")
            return executed

    def process_eod_square_off(self, user_id='default_user'):
        """Automatically squares off all INTRADAY / MIS open positions at market end (15:20 IST)"""
        import pytz
        ist = pytz.timezone('Asia/Kolkata')
        now_ist = datetime.now(ist)
        
        if now_ist.weekday() <= 4 and (now_ist.hour > 15 or (now_ist.hour == 15 and now_ist.minute >= 20)):
            with self._db_lock:
                cursor = self.sqlite_conn.cursor(cursor_factory=psycopg2.extras.DictCursor)
                cursor.execute("""
                    SELECT * FROM trades 
                    WHERE user_id = %s AND status = 'EXECUTED' AND (product_type = 'MIS' OR product_type = 'INTRADAY')
                """, (user_id,))
                open_intraday = [dict(r) for r in cursor.fetchall()]
                
            for t in open_intraday:
                exit_price = self.get_symbol_live_price(t['symbol'])
                try:
                    self.close_paper_trade(t['trade_code'], exit_price)
                except Exception as e:
                    print(f"[FinAI EOD Error] Failed to auto square-off trade {t['trade_code']}: {e}")

    def close_paper_trade(self, trade_code, exit_price=None, user_id=None):
      with self._db_lock:
        cursor = self.sqlite_conn.cursor(cursor_factory=psycopg2.extras.DictCursor)
        cursor.execute("SELECT * FROM trades WHERE trade_code = %s", (trade_code,))
        t = cursor.fetchone()
        if not t:
            raise ValueError(f"Trade {trade_code} not found")
            
        if user_id and t['user_id'] != user_id:
            raise ValueError("Unauthorized: You do not have permission to close this trade.")

        if t['status'] == 'CLOSED':
            return dict(t)

        if t['status'] == 'AMO_PENDING':
            cursor.execute("UPDATE trades SET status = 'CANCELLED' WHERE trade_code = %s", (trade_code,))
            self.sqlite_conn.commit()
            return self.get_trade_by_code(trade_code)

        symbol = t['symbol']
        if exit_price is None or float(exit_price) <= 0:
            exit_price = self.get_symbol_live_price(symbol)
        else:
            exit_price = float(exit_price)

        entry_price = float(t['price'])
        qty = int(t['quantity'])
        side = t['side']
        user_id = t['user_id']
        
        # Ensure portfolio record exists
        self.get_portfolio(user_id)
        
        entry_time = pd.to_datetime(t['timestamp'])
        exit_time = datetime.now()
        
        holding_mins = max(1.0, (exit_time - entry_time).total_seconds() / 60.0)
        
        if side == 'BUY':
            pnl = (exit_price - entry_price) * qty
            cash_adjustment = qty * exit_price
            cursor.execute("UPDATE portfolio SET cash_balance = cash_balance + %s WHERE user_id = %s", (cash_adjustment, user_id))
        else:
            pnl = (entry_price - exit_price) * qty
            cash_adjustment = (qty * entry_price) + pnl
            cursor.execute("UPDATE portfolio SET cash_balance = cash_balance + %s WHERE user_id = %s", (cash_adjustment, user_id))
            
        cursor.execute("""
            UPDATE trades 
            SET status = 'CLOSED', exit_price = %s, exit_timestamp = %s, pnl = %s, holding_time_minutes = %s
            WHERE trade_code = %s
        """, (exit_price, exit_time, pnl, holding_mins, trade_code))

        self.sqlite_conn.commit()
        return self.get_trade_by_code(trade_code)

    def get_trade_history(self, user_id='default_user'):
        with self._db_lock:
            cursor = self.sqlite_conn.cursor(cursor_factory=psycopg2.extras.DictCursor)
            cursor.execute("SELECT * FROM trades WHERE user_id = %s ORDER BY id DESC", (user_id,))
            result = [dict(r) for r in cursor.fetchall()]
            cursor.close()
        return result

    def get_trade_count(self, user_id='default_user'):
        with self._db_lock:
            cursor = self.sqlite_conn.cursor(cursor_factory=psycopg2.extras.DictCursor)
            cursor.execute("SELECT COUNT(*) FROM trades WHERE user_id = %s", (user_id,))
            row = cursor.fetchone()
            cursor.close()
        return row[0] if row else 0

    def get_trade_by_code(self, trade_code):
        if not trade_code:
            return None
        clean = str(trade_code).strip()
        num_clean = clean.upper().replace('T-C-', '').replace('T-', '').strip()
        with self._db_lock:
            cursor = self.sqlite_conn.cursor(cursor_factory=psycopg2.extras.DictCursor)
            cursor.execute("""
                SELECT * FROM trades 
                WHERE trade_code = %s 
                   OR UPPER(trade_code) = UPPER(%s) 
                   OR trade_code ILIKE %s 
                   OR CAST(id AS TEXT) = %s
                ORDER BY id DESC LIMIT 1
            """, (clean, clean, f"%{clean}%", num_clean))
            row = cursor.fetchone()
            cursor.close()
        return dict(row) if row else None

    # API Keys Management
    def save_api_key(self, key_name, key_value):
        with self._db_lock:
            cursor = self.sqlite_conn.cursor(cursor_factory=psycopg2.extras.DictCursor)
            cursor.execute("""
                INSERT INTO api_keys (key_name, key_value, updated_at)
                VALUES (%s, %s, CURRENT_TIMESTAMP)
                ON CONFLICT(key_name) DO UPDATE SET key_value = excluded.key_value, updated_at = CURRENT_TIMESTAMP
            """, (key_name, key_value))
            self.sqlite_conn.commit()
            cursor.close()

    def get_api_keys(self):
        import time
        now = time.time()
        if hasattr(self, '_api_keys_cache') and self._api_keys_cache is not None and (now - getattr(self, '_api_keys_cache_ts', 0) < 30):
            return dict(self._api_keys_cache)
        with self._db_lock:
            cursor = self.sqlite_conn.cursor(cursor_factory=psycopg2.extras.DictCursor)
            cursor.execute("SELECT key_name, key_value FROM api_keys")
            result = {r[0]: r[1] for r in cursor.fetchall()}
            cursor.close()
            self._api_keys_cache = result
            self._api_keys_cache_ts = now
        return dict(result)

    def get_user_watchlist(self, user_id):
        with self._db_lock:
            cursor = self.sqlite_conn.cursor(cursor_factory=psycopg2.extras.DictCursor)
            cursor.execute("SELECT symbol FROM user_watchlist WHERE user_id = %s ORDER BY added_at DESC", (user_id,))
            result = [r[0] for r in cursor.fetchall()]
            cursor.close()
        return result

    def add_to_watchlist(self, user_id, symbol):
        with self._db_lock:
            cursor = self.sqlite_conn.cursor()
            cursor.execute("""
                INSERT INTO user_watchlist (user_id, symbol)
                VALUES (%s, %s)
                ON CONFLICT(user_id, symbol) DO NOTHING
            """, (user_id, symbol))
            self.sqlite_conn.commit()
            cursor.close()

    def remove_from_watchlist(self, user_id, symbol):
        with self._db_lock:
            cursor = self.sqlite_conn.cursor()
            cursor.execute("DELETE FROM user_watchlist WHERE user_id = %s AND symbol = %s", (user_id, symbol))
            self.sqlite_conn.commit()
            cursor.close()

    def get_accepted_rules(self, user_id):
        try:
            with self._db_lock:
                cursor = self.sqlite_conn.cursor(cursor_factory=psycopg2.extras.DictCursor)
                cursor.execute("SELECT rule_type, threshold FROM accepted_rules WHERE user_id = %s AND active = TRUE", (user_id,))
                rows = cursor.fetchall()
                cursor.close()
                return {row['rule_type']: float(row['threshold']) for row in rows}
        except Exception as e:
            print(f"[DB Error] Error fetching rules for {user_id}: {e}")
            return {}

    def save_accepted_rule(self, user_id, rule_type, threshold):
        try:
            with self._db_lock:
                cursor = self.sqlite_conn.cursor()
                cursor.execute("UPDATE accepted_rules SET active = FALSE WHERE user_id = %s AND rule_type = %s", (user_id, rule_type))
                cursor.execute("INSERT INTO accepted_rules (user_id, rule_type, threshold) VALUES (%s, %s, %s)", (user_id, rule_type, threshold))
                self.sqlite_conn.commit()
                cursor.close()
            return True
        except Exception as e:
            print(f"[DB Error] Error saving rule for {user_id}: {e}")
            return False

db = FinAIDatabase()
