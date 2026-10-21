import asyncio
import os
import json
import uvicorn
import psycopg2
import psycopg2.extras
from fastapi import FastAPI, HTTPException, Query, WebSocket, WebSocketDisconnect, Request, Depends
from fastapi.middleware.cors import CORSMiddleware
from fastapi.security import OAuth2PasswordBearer
from pydantic import BaseModel
from typing import Optional, List, Dict, Set
import jwt
from datetime import datetime, timedelta
from slowapi import Limiter, _rate_limit_exceeded_handler
from slowapi.util import get_remote_address
from slowapi.errors import RateLimitExceeded

from database import db
from behavioral_engine import behavioral_engine
from xai_engine import xai_engine
from rag_engine import rag_engine
from fyers_engine import fyers_engine
from dhan_engine import dhan_engine
from yfinance_engine import yfinance_engine
from stock_prediction_engine import stock_prediction_engine
from redis_engine import redis_engine
from kafka_engine import kafka_engine, KafkaTopic

app = FastAPI(
    title="FinAI API",
    description="AI Market Intelligence & Paper-Trading Behavioral Coach API",
    version="6.0.0"
)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
    max_age=86400,
)

def get_real_client_ip(request: Request) -> str:
    forwarded = request.headers.get("x-forwarded-for")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.client.host if request.client else "127.0.0.1"

limiter = Limiter(key_func=get_real_client_ip)
app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)

SECRET_KEY = "finai_hackathon_super_secret"
ALGORITHM = "HS256"
ACCESS_TOKEN_EXPIRE_MINUTES = 1440
oauth2_scheme = OAuth2PasswordBearer(tokenUrl="/api/auth/login")

def create_access_token(data: dict, expires_delta: timedelta = None):
    to_encode = data.copy()
    if expires_delta:
        expire = datetime.utcnow() + expires_delta
    else:
        expire = datetime.utcnow() + timedelta(minutes=15)
    to_encode.update({"exp": expire})
    return jwt.encode(to_encode, SECRET_KEY, algorithm=ALGORITHM)

def get_current_user(token: str = Depends(oauth2_scheme)):
    try:
        payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
        user_id: str = payload.get("sub")
        if user_id is None:
            raise HTTPException(status_code=401, detail="Invalid token")
        return user_id
    except jwt.PyJWTError:
        raise HTTPException(status_code=401, detail="Invalid token")

# ─── High-Speed WebSocket Connection Manager ───
class WebSocketManager:
    def __init__(self):
        self.active_connections: Set[WebSocket] = set()

    async def connect(self, websocket: WebSocket):
        await websocket.accept()
        self.active_connections.add(websocket)

    def disconnect(self, websocket: WebSocket):
        self.active_connections.discard(websocket)

    async def broadcast(self, message: Dict):
        if not self.active_connections:
            return
        dead = []
        msg_str = json.dumps(message, default=str)
        for ws in self.active_connections:
            try:
                await ws.send_text(msg_str)
            except Exception:
                dead.append(ws)
        for ws in dead:
            self.disconnect(ws)

ws_manager = WebSocketManager()

subscribed_symbols = set()

# ─── Background Market Streaming & Settlement Task ───
async def market_streaming_worker():
    """Resource-efficient background stream for SL/TP, active symbols, and market indices."""
    _is_render = os.environ.get('RENDER', '').lower() in ('true', '1', 'yes')
    base_symbols = ['RELIANCE', 'TCS', 'INFY', 'HDFCBANK', 'ICICIBANK'] if _is_render else ['RELIANCE', 'TCS', 'INFY', 'HDFCBANK', 'ICICIBANK', 'ADANIENT', 'SBIN', 'TATAMOTORS', 'ITC', 'LT']
    _stream_interval = 15.0 if _is_render else 5.0
    loop_count = 0
    while True:
        try:
            # 1. Process SL/TP triggers (always — critical for trade integrity)
            triggered = await asyncio.to_thread(db.process_sl_tp_triggers)
            if triggered:
                await ws_manager.broadcast({
                    "type": "SL_TP_TRIGGERED",
                    "data": triggered
                })
                await kafka_engine.publish_event(KafkaTopic.TRADES_SETTLED, {"triggered": triggered})

            # 2. Broadcast ticks only if WebSocket clients are connected
            if ws_manager.active_connections:
                active_symbols = list(dict.fromkeys(base_symbols + list(subscribed_symbols)))
                quotes = await asyncio.to_thread(yfinance_engine.get_live_quotes, active_symbols)
                quote_map = {q['symbol']: q for q in quotes if q.get('price')}
                for sym in active_symbols:
                    q = quote_map.get(sym)
                    if q:
                        if q.get('source') != 'static_fallback':
                            await redis_engine.set_live_quote(sym, q, ttl_seconds=120)
                    if not q:
                        cached_q = await redis_engine.get_live_quote(sym)
                        if cached_q and cached_q.get('price'):
                            q = cached_q
                        else:
                            q = await asyncio.to_thread(db.get_local_latest_quote, sym, False)
                            if q and q.get('price') and q.get('source') != 'static_fallback':
                                await redis_engine.set_live_quote(sym, q, ttl_seconds=120)
                    tick_msg = {
                        "type": "TICK",
                        "symbol": sym,
                        "price": q.get('price'),
                        "change_pct": q.get('change_pct', 0.0),
                        "open": q.get('open'),
                        "high": q.get('day_high') or q.get('high'),
                        "low": q.get('day_low') or q.get('low'),
                        "day_high": q.get('day_high') or q.get('high'),
                        "day_low": q.get('day_low') or q.get('low'),
                        "prev_close": q.get('prev_close'),
                        "volume": q.get('volume'),
                        "range": q.get('range'),
                        "timestamp": asyncio.get_event_loop().time()
                    }
                    await redis_engine.publish_market_tick(sym, tick_msg)
                    await ws_manager.broadcast(tick_msg)

                if loop_count % 2 == 0:
                    indices = await asyncio.to_thread(yfinance_engine.get_market_indices)
                    await ws_manager.broadcast({
                        "type": "INDICES",
                        "data": indices
                    })

            loop_count += 1
            await asyncio.sleep(_stream_interval)  # Adaptive interval: 15s on Render, 5s locally
        except asyncio.CancelledError:
            break
        except Exception:
            await asyncio.sleep(10.0)

_streaming_task = None

@app.on_event("startup")
async def on_startup():
    global _streaming_task
    await redis_engine.init()
    await kafka_engine.init()
    _streaming_task = asyncio.create_task(market_streaming_worker())
    # Preload stock snapshot (reduced on Render free tier to save memory)
    _is_render = os.environ.get('RENDER', '').lower() in ('true', '1', 'yes')
    _preload_limit = 50 if _is_render else 250
    asyncio.create_task(asyncio.to_thread(db.get_live_stock_snapshot, _preload_limit))
    asyncio.create_task(asyncio.to_thread(yfinance_engine.get_market_indices))

@app.on_event("shutdown")
async def on_shutdown():
    global _streaming_task
    if _streaming_task:
        _streaming_task.cancel()
    await redis_engine.close()
    await kafka_engine.close()

@app.websocket("/ws/stream")
async def websocket_stream(websocket: WebSocket):
    await ws_manager.connect(websocket)
    try:
        # Send initial confirmation
        await websocket.send_text(json.dumps({
            "type": "CONNECTED",
            "message": "FinAI High-Frequency Real-Time WebSocket Connected",
            "timestamp": asyncio.get_event_loop().time()
        }, default=str))
        while True:
            data = await websocket.receive_text()
            try:
                payload = json.loads(data)
                action = payload.get('action')
                if action == 'PING':
                    await websocket.send_text(json.dumps({"type": "PONG"}))
                elif action == 'SUBSCRIBE':
                    sub_sym = payload.get('symbol')
                    if sub_sym:
                        clean_sym = str(sub_sym).upper().strip()
                        subscribed_symbols.add(clean_sym)
                        q = await asyncio.to_thread(db.get_local_latest_quote, clean_sym, False)
                        await websocket.send_text(json.dumps({
                            "type": "TICK",
                            "symbol": clean_sym,
                            "price": q.get('price'),
                            "change_pct": q.get('change_pct', 0.0),
                            "open": q.get('open'),
                            "high": q.get('day_high') or q.get('high'),
                            "low": q.get('day_low') or q.get('low'),
                            "day_high": q.get('day_high') or q.get('high'),
                            "day_low": q.get('day_low') or q.get('low'),
                            "prev_close": q.get('prev_close'),
                            "volume": q.get('volume'),
                            "range": q.get('range'),
                            "timestamp": asyncio.get_event_loop().time()
                        }, default=str))
            except Exception:
                pass
    except WebSocketDisconnect:
        ws_manager.disconnect(websocket)
    except Exception:
        ws_manager.disconnect(websocket)

class RegisterRequest(BaseModel):
    username: str
    email: str
    password: str

class LoginRequest(BaseModel):
    username: str
    password: str

class EvaluateTradeRequest(BaseModel):
    user_id: Optional[str] = 'default_user'
    symbol: str
    side: str
    quantity: int
    price: float
    sentiment_tag: Optional[str] = 'Neutral'

class ExecuteTradeRequest(BaseModel):
    user_id: str
    symbol: str
    side: str
    quantity: int
    price: float
    sentiment_tag: Optional[str] = 'Neutral'
    accept_cooling_off: Optional[bool] = False
    product_type: Optional[str] = 'DELIVERY'
    order_type: Optional[str] = 'MARKET'
    stop_loss: Optional[float] = None
    take_profit: Optional[float] = None

class CloseTradeRequest(BaseModel):
    trade_code: str
    exit_price: Optional[float] = None

class StrategyBacktestRequest(BaseModel):
    symbol: str
    strategy: Optional[str] = "RSI_MEAN_REVERSION"
    timeframe: Optional[str] = "5m"
    stop_loss_pct: Optional[float] = 1.5
    take_profit_pct: Optional[float] = 3.0

class PostMortemRequest(BaseModel):
    trade_code: str

class WatchlistPayload(BaseModel):
    symbol: str

class ApiKeysPayload(BaseModel):
    gemini_api_key: Optional[str] = ''
    fyers_app_id: Optional[str] = ''
    fyers_secret_id: Optional[str] = ''
    fyers_redirect_url: Optional[str] = ''
    fyers_access_token: Optional[str] = ''
    dhan_client_id: Optional[str] = ''
    dhan_access_token: Optional[str] = ''
    claude_api_key: Optional[str] = ''

@app.get("/api/health")
def health_check():
    keys = db.get_api_keys()
    gemini_active = bool(keys.get('gemini_api_key') or os.environ.get('GEMINI_API_KEY'))
    fyers_active = bool(keys.get('fyers_app_id') and keys.get('fyers_access_token'))
    dhan_active = bool(keys.get('dhan_client_id') and keys.get('dhan_access_token'))
    return {
        "status": "ok", 
        "app": "FinAI Engine", 
        "mode": "Educational Paper-Trading (SEBI Regulator-Safe)",
        "market_open": db.is_market_open(),
        "active_keys": {
            "gemini": gemini_active,
            "fyers": fyers_active,
            "dhan": dhan_active
        }
    }

@app.get("/api/market-indices")
def get_market_indices():
    return yfinance_engine.get_market_indices()

@app.get("/api/market-status")
def get_market_status():
    from datetime import datetime
    import pytz
    ist = pytz.timezone('Asia/Kolkata')
    now_ist = datetime.now(ist)
    is_open = db.is_market_open()
    indices = yfinance_engine.get_market_indices()
    return {
        "is_open": is_open,
        "current_time_ist": now_ist.strftime('%Y-%m-%d %H:%M:%S IST'),
        "session": "LIVE_MARKET" if is_open else "AMO_OFF_MARKET_QUEUED",
        "next_open": "09:15 AM IST" if not is_open else "Active Now",
        "indices": indices
    }

@app.get("/api/stocks")
def list_stocks():
    return {"stocks": db.get_live_stock_snapshot(limit=250)}

@app.get("/api/live-stocks")
def list_live_stocks(limit: int = Query(500, ge=1, le=2000)):
    return {"stocks": db.get_live_stock_snapshot(limit=limit)}

@app.get("/api/quote/{symbol}")
async def get_live_quote(symbol: str):
    sym = symbol.upper().strip()
    # 1. Check Redis cache (<0.1ms)
    cached = await redis_engine.get_live_quote(sym)
    if cached and cached.get('price'):
        return cached

    # 2. Check Dhan/Fyers if API keys configured
    keys = db.get_api_keys()
    if keys.get('dhan_client_id') and keys.get('dhan_access_token'):
        quote = next((q for q in dhan_engine.get_live_quotes([sym]) if q.get('price') is not None), None)
        if quote:
            await redis_engine.set_live_quote(sym, quote)
            return quote

    if keys.get('fyers_app_id') and keys.get('fyers_access_token'):
        quote = next((q for q in fyers_engine.get_live_quotes([sym]) if q.get('price') is not None), None)
        if quote:
            await redis_engine.set_live_quote(sym, quote)
            return quote

    # 3. Authentic High-Speed NSE Live Quote
    quote = db.get_local_latest_quote(sym)
    if quote:
        if quote.get('source') != 'static_fallback':
            await redis_engine.set_live_quote(sym, quote)
        return quote

    return {'symbol': sym, 'price': 1500.0, 'change_pct': 0.0, 'source': 'fallback'}

@app.get("/api/candles/{symbol}")
def get_candles(symbol: str, timeframe: str = Query('5m'), limit: int = 150):
    tf_clean = str(timeframe).lower().strip()
    return db.get_stock_candles(symbol, timeframe=tf_clean, limit=limit)

@app.post("/api/auth/register")
@limiter.limit("30/minute")
def register_user(request: Request, req: RegisterRequest):
    try:
        user = db.register_user(req.username, req.email, req.password)
        access_token = create_access_token(data={"sub": user["user_id"]}, expires_delta=timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES))
        return {"status": "SUCCESS", "user": user, "token": access_token}
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))

@app.post("/api/auth/login")
@limiter.limit("60/minute")
def login_user(request: Request, req: LoginRequest):
    try:
        user = db.authenticate_user(req.username, req.password)
        access_token = create_access_token(data={"sub": user["user_id"]}, expires_delta=timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES))
        return {"status": "SUCCESS", "user": user, "token": access_token}
    except Exception as e:
        raise HTTPException(status_code=401, detail=str(e))

@app.get("/api/auth/me")
def get_auth_me(user_id: str = Depends(get_current_user)):
    user = db.get_user_by_id(user_id)
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    portfolio = db.get_portfolio(user_id)
    trade_count = db.get_trade_count(user_id)
    return {
        "status": "SUCCESS",
        "user": user,
        "portfolio": portfolio,
        "trade_count": trade_count
    }

@app.get("/api/portfolio")
def get_portfolio(user_id: str = Depends(get_current_user)):
    db.process_sl_tp_triggers(user_id=user_id)
    db.process_amo_executions(user_id)
    db.process_eod_square_off(user_id)
    portfolio = db.get_portfolio(user_id)
    trade_count = db.get_trade_count(user_id)
    
    # Generate history for equity curve chart
    trades = db.get_trade_history(user_id)
    closed_trades = sorted(
        [t for t in trades if t.get('status') == 'CLOSED'], 
        key=lambda x: str(x.get('timestamp'))
    )
    history = []
    current_value = float(portfolio.get('initial_balance', 100000.0))
    history.append({"time": "Start", "value": current_value})
    
    for idx, t in enumerate(closed_trades):
        current_value += float(t.get('pnl', 0.0))
        time_label = str(t.get('timestamp', f"Trade {idx+1}")).split('.')[0]
        history.append({"time": time_label, "value": round(current_value, 2)})
    
    portfolio["history"] = history
    
    unlocked = trade_count >= 6
    discipline_score = max(40, min(95, 85 - (trade_count * 2) if not unlocked else 92))
    
    return {
        "portfolio": portfolio,
        "trade_count": trade_count,
        "profile_unlocked": unlocked,
        "activation_threshold": 8,
        "discipline_score": discipline_score
    }

@app.post("/api/trade/evaluate")
def evaluate_trade(req: EvaluateTradeRequest, user_id: str = Depends(get_current_user)):
    req.user_id = user_id
    history = db.get_trade_history(req.user_id)
    pending = req.dict()
    market_features = db.get_behavioral_market_features(req.symbol)
    risk_eval = behavioral_engine.evaluate_trade_risk(history, pending, market_features=market_features)
    
    keys = db.get_api_keys()
    gemini_key = keys.get('gemini_api_key') or os.environ.get('GEMINI_API_KEY')

    xai_receipt = None
    if risk_eval['has_risk']:
        xai_receipt = xai_engine.generate_xai_receipt(risk_eval, history, pending, gemini_api_key=gemini_key, use_llm=False)
        
    return {
        "risk_evaluation": risk_eval,
        "xai_receipt": xai_receipt
    }

@app.post("/api/trade/execute")
async def execute_trade(req: ExecuteTradeRequest, user_id: str = Depends(get_current_user)):
    req.user_id = user_id
    # Ultra-fast zero-latency price determination
    exec_price = float(req.price) if (req.price is not None and float(req.price) > 0) else None
    if exec_price is None:
        local_quote = db.get_local_latest_quote(req.symbol)
        exec_price = float(local_quote.get('price', 1500.0))

    try:
        # Push inbound event to Kafka
        order_event_id = await kafka_engine.send_order_inbound(req.dict())

        market_features = db.get_behavioral_market_features(req.symbol)
        trade = db.execute_paper_trade(
            user_id=req.user_id,
            symbol=req.symbol,
            side=req.side,
            quantity=req.quantity,
            price=exec_price,
            sentiment_tag=req.sentiment_tag,
            product_type=req.product_type or 'DELIVERY',
            order_type=req.order_type or 'MARKET',
            stop_loss=req.stop_loss,
            take_profit=req.take_profit,
            market_features=market_features
        )
        
        # Publish matched order event
        await kafka_engine.publish_event(KafkaTopic.ORDERS_MATCHED, {
            "order_event_id": order_event_id,
            "trade": trade
        })

        # Broadcast live trade update over WebSocket
        await ws_manager.broadcast({
            "type": "TRADE_EXECUTED",
            "user_id": req.user_id,
            "trade": trade
        })

        portfolio = db.get_portfolio(req.user_id)
        trades = db.get_trade_history(req.user_id)

        if trade.get('status') == 'AMO_PENDING':
            return {
                "status": "AMO_QUEUED",
                "message": f"After Market Order (AMO) for {req.symbol} queued successfully! Order will execute automatically at 09:15 AM IST market open.",
                "trade": trade,
                "portfolio": portfolio,
                "trades": trades,
                "kafka_event_id": order_event_id
            }

        return {
            "status": "EXECUTED",
            "message": f"Order EXECUTED successfully for {req.quantity} shares of {req.symbol} @ ₹{exec_price:.2f}",
            "trade": trade,
            "portfolio": portfolio,
            "trades": trades,
            "kafka_event_id": order_event_id
        }
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))

@app.post("/api/trade/close")
async def close_trade(req: CloseTradeRequest, user_id: str = Depends(get_current_user)):
    try:
        closed_trade = db.close_paper_trade(req.trade_code, req.exit_price, user_id)
        
        # Publish settled trade to Kafka
        await kafka_engine.publish_event(KafkaTopic.TRADES_SETTLED, {
            "trade": closed_trade
        })

        # Broadcast live close update over WebSocket
        await ws_manager.broadcast({
            "type": "TRADE_CLOSED",
            "trade": closed_trade
        })

        portfolio = db.get_portfolio(user_id)
        trades = db.get_trade_history(user_id)
        return {"status": "SUCCESS", "trade": closed_trade, "portfolio": portfolio, "trades": trades}
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))

@app.get("/api/trades")
def get_trades(user_id: str = Depends(get_current_user)):
    return {"trades": db.get_trade_history(user_id)}

@app.get("/api/behavioral-profile")
def get_behavioral_profile(user_id: str = Depends(get_current_user)):
    try:
        trades = db.get_trade_history(user_id)
        profile = behavioral_engine.get_full_behavioral_profile(trades)
        return profile
    except Exception as e:
        import traceback
        return {'profile_unlocked': False, 'error': str(e), 'traceback': traceback.format_exc(), 'trade_count': len(trades) if 'trades' in locals() and trades else 0, 'trade_audits': []}

@app.get("/api/tilt-score")
def get_tilt_score(user_id: str = 'default_user', current_trade_value: float = 10000.0, sentiment_tag: str = 'Neutral'):
    trades = db.get_trade_history(user_id)
    score = behavioral_engine.compute_tilt_score(trades, current_trade_value, sentiment_tag)
    return {"tilt_score": score}

@app.get("/api/behavioral-twin")
def get_behavioral_twin(user_id: str = 'default_user'):
    trades = db.get_trade_history(user_id)
    active_rules = db.get_accepted_rules(user_id)
    simplified_data = behavioral_engine.analyze_simplified_twin(trades, active_rules=active_rules)
    if simplified_data and simplified_data.get('status') == 'SUCCESS':
        # Check if the top leak rule is already accepted
        top_leak = simplified_data.get('top_leak')
        simplified_data['rule_accepted'] = top_leak in active_rules
        if top_leak in active_rules:
            simplified_data['accepted_threshold'] = active_rules[top_leak]

    legacy_projection = behavioral_engine.generate_behavioral_twin_projection(trades)
    
    if not simplified_data or simplified_data.get('status') == 'EMPTY_STATE':
        # Fallback to legacy structure or empty
        return {"success": True, "projection": legacy_projection, "simplified": {"status": "EMPTY_STATE"}}
        
    return {
        "success": True, 
        "projection": legacy_projection,
        "simplified": simplified_data
    }

@app.get("/api/prediction/{symbol}")
def get_prediction(symbol: str, timeframe: str = '1d'):
    pred = stock_prediction_engine.get_prediction(symbol)
    if not pred:
        raise HTTPException(status_code=503, detail="Prediction unavailable")
    return pred

@app.get("/api/market-intelligence/{symbol}")
def get_market_intelligence(symbol: str):
    sym = symbol.upper().strip()
    keys = db.get_api_keys()
    gemini_key = keys.get('gemini_api_key') or os.environ.get('GEMINI_API_KEY')
    candle_data = db.get_stock_candles(sym, timeframe='5m', limit=60)
    data = rag_engine.get_market_intelligence(sym, gemini_api_key=gemini_key, candle_data=candle_data)
    
    # 1. Base fundamentals from verified master DB
    db_fund = db.get_stock_fundamentals(sym)
    try:
        real_fund = yfinance_engine.get_fundamentals(sym)
        if real_fund:
            merged = dict(db_fund)
            is_mock = merged.pop('is_mock', False)
            for k, v in real_fund.items():
                if is_mock:
                    merged[k] = v
                else:
                    if (k not in merged or merged[k] == "N/A" or merged[k] is None) and v is not None and v != "N/A" and v != "0.00%":
                        merged[k] = v
            data['fundamentals'] = merged
        else:
            db_fund.pop('is_mock', None)
            data['fundamentals'] = db_fund
    except Exception as e:
        print(f"[App] Fundamentals merge exception for {sym}: {e}")
        data['fundamentals'] = db_fund
        
    try:
        pred = stock_prediction_engine.get_prediction(sym)
        if pred:
            data['prediction'] = pred
    except Exception as e:
        print(f"[App] Prediction error: {e}")
        
    return data

@app.get("/api/fundamentals/{symbol}")
def get_fundamentals(symbol: str):
    sym = symbol.upper().strip()
    db_fund = db.get_stock_fundamentals(sym)
    try:
        real_fund = yfinance_engine.get_fundamentals(sym)
        if real_fund:
            merged = dict(db_fund)
            is_mock = merged.pop('is_mock', False)
            for k, v in real_fund.items():
                if is_mock:
                    merged[k] = v
                else:
                    if (k not in merged or merged[k] == "N/A" or merged[k] is None) and v is not None and v != "N/A" and v != "0.00%":
                        merged[k] = v
            fund_data = merged
        else:
            db_fund.pop('is_mock', None)
            fund_data = db_fund
    except Exception:
        fund_data = db_fund
    return {"symbol": sym, "fundamentals": fund_data}

@app.get("/api/market-heatmap")
def get_market_heatmap():
    return {"sectors": rag_engine.get_market_heatmap()}

@app.get("/api/watchlist")
def get_watchlist(user_id: str = Depends(get_current_user)):
    return {"watchlist": db.get_user_watchlist(user_id)}

@app.post("/api/watchlist")
def add_to_watchlist(payload: WatchlistPayload, user_id: str = Depends(get_current_user)):
    db.add_to_watchlist(user_id, payload.symbol.upper().strip())
    return {"status": "SUCCESS"}

@app.delete("/api/watchlist/{symbol}")
def remove_from_watchlist(symbol: str, user_id: str = Depends(get_current_user)):
    db.remove_from_watchlist(user_id, symbol.upper().strip())
    return {"status": "SUCCESS"}

@app.get("/api/keys")
def get_keys(user_id: str = Depends(get_current_user)):
    return {"keys": db.get_api_keys()}

@app.post("/api/keys")
def save_keys(payload: ApiKeysPayload, user_id: str = Depends(get_current_user)):
    data = payload.dict()
    for k, v in data.items():
        if v is not None:
            db.save_api_key(k, v)
    return {"status": "SUCCESS", "message": "API Keys saved successfully to SQLite database."}

@app.post("/api/demo-seed")
def seed_demo_data(user_id: str = Depends(get_current_user)):
    # Ensure portfolio exists
    db.get_portfolio(user_id)
    
    db.sqlite_conn.cursor().execute("DELETE FROM trades WHERE user_id = %s", (user_id,))
    
    demo_trades = [
        ('HDFCBANK', 'BUY', 50, 1520.0, -3200.0, 15),
        ('HDFCBANK', 'BUY', 60, 1515.0, -2800.0, 18),
        ('ICICIBANK', 'BUY', 40, 1050.0, -2500.0, 12),
        ('RELIANCE', 'BUY', 20, 2450.0, +4100.0, 45),
        ('TCS', 'BUY', 15, 3800.0, +3200.0, 60),
    ]

    total_demo_pnl = sum([t[4] for t in demo_trades])
    cash_after_demo = 100000.0 + total_demo_pnl

    db.sqlite_conn.cursor().execute("UPDATE portfolio SET cash_balance = %s, initial_balance = 100000.0 WHERE user_id = %s", (cash_after_demo, user_id))
    db.sqlite_conn.commit()

    for i, (sym, side, qty, px, pnl, hold) in enumerate(demo_trades, 1):
        code = f"T-{user_id[:8]}-{i:02d}"
        exit_px = round(px + (pnl / qty), 2)
        db.sqlite_conn.cursor().execute("""
            INSERT INTO trades (trade_code, user_id, symbol, side, quantity, price, exit_price, total_value, timestamp, sentiment_tag, status, pnl, holding_time_minutes)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, NOW() + CAST(%s AS INTERVAL), 'Bearish Volatility', 'CLOSED', %s, %s)
        """, (code, user_id, sym, side, qty, px, exit_px, qty * px, f"-{120 - i*15} minutes", pnl, hold))

    db.sqlite_conn.commit()

    return {
        "status": "SUCCESS",
        "message": "Pre-loaded 5 historical trades. Next trade will trigger behavioral activation & XAI Receipt live!",
        "trades": db.get_trade_history(user_id)
    }

@app.post("/api/strategy/backtest")
def run_strategy_backtest(req: StrategyBacktestRequest):
    import numpy as np
    import pandas as pd
    data = db.get_stock_candles(req.symbol, timeframe=req.timeframe or '5m', limit=200)
    candles = data.get('candles', [])
    if len(candles) < 20:
        raise HTTPException(status_code=400, detail="Insufficient candle data for strategy backtest")
    
    initial_balance = 100000.0
    balance = initial_balance
    position = None
    trades = []
    equity_curve = [initial_balance]
    
    tp_pct = req.take_profit_pct or 3.0
    sl_pct = req.stop_loss_pct or 1.5
    strat = req.strategy or "RSI_MEAN_REVERSION"

    for i in range(5, len(candles)):
        c = candles[i]
        price = float(c['close'])
        rsi = float(c.get('rsi', 50.0))
        sma20 = float(c.get('sma_20', price))
        ema9 = float(c.get('ema_9', price))
        
        prev_c = candles[i-1]
        prev_price = float(prev_c['close'])
        prev_sma20 = float(prev_c.get('sma_20', prev_price))
        prev_ema9 = float(prev_c.get('ema_9', prev_price))
        
        signal = False
        if strat == "RSI_MEAN_REVERSION" and rsi < 42 and position is None:
            signal = True
        elif strat == "SMA_BREAKOUT" and price > sma20 and prev_price <= prev_sma20 and position is None:
            signal = True
        elif strat == "EMA_CROSS" and ema9 > sma20 and prev_ema9 <= prev_sma20 and position is None:
            signal = True
            
        if signal:
            qty = max(1, int((balance * 0.20) / price))
            position = {'entry_price': price, 'qty': qty, 'entry_index': i}
        elif position is not None:
            entry_p = position['entry_price']
            pct_change = ((price - entry_p) / entry_p) * 100.0
            
            indicator_exit = False
            if strat == "RSI_MEAN_REVERSION" and rsi > 62:
                indicator_exit = True
            elif strat == "SMA_BREAKOUT" and price < sma20:
                indicator_exit = True
            elif strat == "EMA_CROSS" and ema9 < sma20:
                indicator_exit = True
                
            if pct_change >= tp_pct or pct_change <= -sl_pct or indicator_exit:
                pnl = (price - entry_p) * position['qty']
                balance += pnl
                trades.append({
                    'entry_price': round(entry_p, 2),
                    'exit_price': round(price, 2),
                    'pnl': round(pnl, 2),
                    'pnl_pct': round(pct_change, 2),
                    'win': pnl > 0
                })
                position = None
                
        equity_curve.append(round(balance, 2))
        
    # Close any open position at the end of the simulation
    if position is not None:
        entry_p = position['entry_price']
        final_price = float(candles[-1]['close'])
        pct_change = ((final_price - entry_p) / entry_p) * 100.0
        pnl = (final_price - entry_p) * position['qty']
        balance += pnl
        trades.append({
            'entry_price': round(entry_p, 2),
            'exit_price': round(final_price, 2),
            'pnl': round(pnl, 2),
            'pnl_pct': round(pct_change, 2),
            'win': pnl > 0
        })
        equity_curve[-1] = round(balance, 2)
        
    wins = [t for t in trades if t['win']]
    win_rate = round((len(wins) / max(len(trades), 1)) * 100.0, 1)
    total_return_pct = round(((balance - initial_balance) / initial_balance) * 100.0, 2)
    
    s_eq = pd.Series(equity_curve)
    peaks = s_eq.cummax()
    drawdowns = (s_eq - peaks) / (peaks + 1e-9)
    max_drawdown_pct = round(abs(float(drawdowns.min())) * 100.0, 2)
    
    return {
        'symbol': req.symbol.upper(),
        'strategy': strat,
        'timeframe': req.timeframe,
        'total_trades': len(trades),
        'win_rate_pct': win_rate,
        'total_return_pct': total_return_pct,
        'max_drawdown_pct': max_drawdown_pct,
        'final_balance': round(balance, 2),
        'equity_curve': equity_curve[-25:],
        'recent_simulated_trades': trades[-5:]
    }

@app.post("/api/trade/post-mortem")
def get_trade_post_mortem(req: PostMortemRequest):
    code_clean = req.trade_code.strip()
    t = db.get_trade_by_code(code_clean)
    if not t:
        with db._db_lock:
            cursor = db.sqlite_conn.cursor(cursor_factory=psycopg2.extras.DictCursor)
            num_clean = code_clean.upper().replace('T-C-', '').replace('T-', '').strip()
            cursor.execute("SELECT * FROM trades WHERE trade_code ILIKE %s OR CAST(id AS TEXT) = %s ORDER BY id DESC LIMIT 1", (f"%{code_clean}%", num_clean))
            row = cursor.fetchone()
            if row:
                t = dict(row)
            cursor.close()

    if not t:
        raise HTTPException(status_code=404, detail=f"Trade {req.trade_code} not found")

    def _to_f(val, default=0.0):
        if val is None:
            return default
        try:
            return float(val)
        except (ValueError, TypeError):
            return default

    def _to_i(val, default=1):
        if val is None:
            return default
        try:
            return int(val)
        except (ValueError, TypeError):
            return default
        
    symbol = t.get('symbol') or 'EQUITY'
    side = (t.get('side') or 'BUY').upper().strip()
    qty = _to_i(t.get('quantity'), 1)
    entry_price = _to_f(t.get('price'), 100.0)
    status = t.get('status') or 'CLOSED'
    total_val = _to_f(t.get('total_value'), qty * entry_price)
    holding_mins = max(1.0, _to_f(t.get('holding_time_minutes'), 1.0))
    
    if status == 'EXECUTED':
        live_px = db.get_symbol_live_price(symbol) or entry_price
        exit_price = live_px
        if side == 'BUY':
            pnl = (live_px - entry_price) * qty
        else:
            pnl = (entry_price - live_px) * qty
    else:
        exit_price = _to_f(t.get('exit_price'), entry_price)
        calc_pnl = (exit_price - entry_price) * qty if side == 'BUY' else (entry_price - exit_price) * qty
        pnl = _to_f(t.get('pnl'), calc_pnl)

    pnl_pct = (pnl / (total_val + 1e-8)) * 100.0
    
    behavioral_flags = []
    if holding_mins <= 2.0 and pnl < 0:
        behavioral_flags.append("Premature Exit / Stop Loss Trigger")
    if holding_mins < 5.0 and pnl < 0:
        behavioral_flags.append("Rapid Re-entry Risk (Revenge Trading)")
    if total_val > 50000 and pnl < 0:
        behavioral_flags.append("Oversized Capital Exposure")
    if pnl > 0 and pnl_pct >= 1.5:
        behavioral_flags.append("High Risk-to-Reward Ratio Realized")
    if not behavioral_flags:
        behavioral_flags.append("Disciplined Order Execution")

    if pnl > 500 or pnl_pct > 2.5:
        grade = "A+"
        verdict = f"EXCELLENT DISCIPLINED GAIN (+{pnl_pct:.2f}%)"
        tip = f"Patience and entry timing were spot on for {symbol}. Maintain this target sizing discipline."
    elif pnl > 0:
        grade = "B+"
        verdict = f"PROFITABLE TRADE (+{pnl_pct:.2f}%)"
        tip = f"Solid gain of ₹{pnl:,.2f}. Lock trailing stop-loss to protect capital."
    elif pnl >= -100 or pnl_pct >= -1.0:
        grade = "C+"
        verdict = f"CONTROLLED RISK MITIGATION ({pnl_pct:.2f}%)"
        tip = f"Loss of ₹{abs(pnl):,.2f} kept within strict risk parameters. Good emotional control."
    elif pnl >= -500:
        grade = "C-"
        verdict = f"MODERATE DRAWDOWN ({pnl_pct:.2f}%)"
        tip = f"Loss of ₹{abs(pnl):,.2f}. Review 5-minute technicals before placing next entry."
    else:
        grade = "F"
        verdict = f"EMOTIONAL OVERSIZING / REVENGE DRAWDOWN ({pnl_pct:.2f}%)"
        tip = f"Position size (₹{total_val:,.2f}) was too large for market volatility. Avoid re-entering immediately after a loss."

    keys = db.get_api_keys()
    gemini_key = keys.get('gemini_api_key') or os.environ.get('GEMINI_API_KEY')
    
    ai_insights = None
    try:
        ai_insights = xai_engine.generate_xai_receipt(
            risk_evaluation={'has_risk': pnl < 0, 'primary_risk_state': 'POST_MORTEM_EVAL', 'flags': [{'title': f, 'description': f} for f in behavioral_flags]},
            trade_history=[t],
            pending_trade={'symbol': symbol, 'side': side, 'quantity': qty, 'price': entry_price},
            gemini_api_key=gemini_key,
            use_llm=bool(gemini_key)
        )
    except Exception as e:
        print(f"[PostMortem] AI receipt fallback: {e}")

    counterfactual_savings = round(abs(pnl) * 1.5 + 500, 2) if pnl < 0 else round(pnl * 1.25, 2)

    return {
        'trade_code': t.get('trade_code') or req.trade_code,
        'symbol': symbol,
        'side': side,
        'quantity': qty,
        'entry_price': round(entry_price, 2),
        'exit_price': round(exit_price, 2),
        'total_value': round(total_val, 2),
        'pnl': round(pnl, 2),
        'pnl_pct': round(pnl_pct, 2),
        'grade': grade,
        'verdict': verdict,
        'tip': tip,
        'holding_time_mins': round(holding_mins, 1),
        'behavioral_flags': behavioral_flags,
        'counterfactual_savings': counterfactual_savings,
        'ai_insights': ai_insights,
        'status': status,
        'timestamp': str(t.get('timestamp') or ''),
        'exit_timestamp': str(t.get('exit_timestamp') or '')
    }

if __name__ == "__main__":
    uvicorn.run("app:app", host="0.0.0.0", port=8000, reload=True)

class RulePayload(BaseModel):
    user_id: str
    rule_type: str
    threshold: float

@app.post("/api/behavioral-twin/rules")
def save_behavioral_rule(payload: RulePayload):
    success = db.save_accepted_rule(payload.user_id, payload.rule_type, payload.threshold)
    return {"success": success}
