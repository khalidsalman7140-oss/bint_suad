"""ASGI service, authenticated owner dashboard and durable Telegram webhook."""
import asyncio
import contextlib
import json
import logging
import secrets
import time
from collections import OrderedDict
from contextlib import asynccontextmanager
from pathlib import Path

import asyncpg
from fastapi import FastAPI, Depends, HTTPException, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from pydantic import BaseModel, ConfigDict
from telegram import Update
from .config import get_settings
from .storage import Store
from .ai import Agent, AIUnavailable
from .bot import Handlers

logging.basicConfig(level=logging.INFO,format='%(asctime)s %(levelname)s %(name)s %(message)s')
for noisy in ('httpx','httpcore','telegram','asyncpg','uvicorn.access'):
    logging.getLogger(noisy).setLevel(logging.CRITICAL)
log = logging.getLogger('bint_suad')
security = HTTPBasic(auto_error=False)
ALLOWED_UPDATES = ['message','channel_post','my_chat_member','chat_member']


class Service:
    def __init__(self,cfg,store,agent,handlers):
        self.cfg,self.store,self.agent,self.handlers = cfg,store,agent,handlers
        self.task = None
        self.leader = False
        self.started_at = time.time()
        self.last_tick = None
        self.stop = asyncio.Event()
        self.last_cleanup = time.monotonic()

    async def lead(self):
        conn = None
        app = self.handlers.application
        initialized = False
        started = False
        try:
            conn = await asyncpg.connect(self.cfg.database_url.get_secret_value(),command_timeout=15)
            current = asyncio.current_task()
            def lost_connection(_):
                if self.leader and not self.stop.is_set():
                    current.cancel()
            conn.add_termination_listener(lost_connection)
            # Standby remains HTTP healthy during Render rolling deployment.
            # Old instance releases the session lock on shutdown; only one consumes the durable inbox.
            while not self.stop.is_set():
                locked = await conn.fetchval('SELECT pg_try_advisory_lock($1::bigint)',self.cfg.lock_id)
                if locked:
                    self.leader = True
                    break
                await asyncio.sleep(1)
            if not self.leader:
                return
            await app.initialize()
            initialized = True
            await app.start()
            started = True
            await self.handlers.initialize_identity()
            # Retry transient setup failures. Invalid credentials remain a real deployment failure.
            for attempt in range(3):
                try:
                    await app.bot.set_webhook(url=self.cfg.webhook_endpoint,
                        secret_token=self.cfg.webhook_secret.get_secret_value(),
                        allowed_updates=ALLOWED_UPDATES,max_connections=10,drop_pending_updates=False)
                    break
                except Exception:
                    if attempt==2:
                        raise
                    await asyncio.sleep(2**attempt)
            await self.store.recover()
            log.info('leader_ready webhook_registered=true')
            while not self.stop.is_set():
                # A lost session means the singleton lock is gone: immediately stop consumption.
                await conn.fetchval('SELECT 1')
                self.last_tick = time.time()
                row = await self.store.take()
                if row:
                    update_id = row['update_id']
                    try:
                        update = Update.de_json(row['payload'],app.bot)
                        self.handlers.processing_attempt = row['attempts']
                        await app.process_update(update)
                        retry = update_id in self.handlers.retry_updates
                        self.handlers.retry_updates.discard(update_id)
                        await self.store.finish(update_id,retry=retry)
                    except (ValueError,TypeError,KeyError):
                        await self.store.error('invalid_update_payload')
                        await self.store.finish(update_id)
                else:
                    try:
                        await asyncio.wait_for(self.stop.wait(),timeout=0.3)
                    except asyncio.TimeoutError:
                        pass
                if time.monotonic()-self.last_cleanup>3600:
                    await self.store.cleanup(self.cfg.memory_ttl_hours)
                    self.last_cleanup=time.monotonic()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            code = type(exc).__name__
            log.error('leader_failed code=%s',code)
            with contextlib.suppress(Exception):
                await self.store.error('leader_'+code)
            raise RuntimeError('Bot worker stopped; inspect sanitized dashboard error codes') from None
        finally:
            self.leader=False
            if started:
                with contextlib.suppress(Exception):
                    await app.stop()
            if initialized:
                with contextlib.suppress(Exception):
                    await app.shutdown()
            if conn:
                with contextlib.suppress(Exception):
                    await conn.close()

    def snapshot(self):
        return {'role':'leader' if self.leader else 'standby',
                'worker_alive':self.task is not None and not self.task.done(),
                'uptime_seconds':int(time.time()-self.started_at),
                'last_tick':self.last_tick,'ai':self.agent.last,
                'bot_username':self.handlers.username or None,
                'owner_name':self.cfg.owner_name,'owner_id':self.cfg.owner_telegram_id}


def create_app(settings=None, store_override=None, agent_override=None, bot_override=None,
               start_worker=True):
    @asynccontextmanager
    async def lifespan(app):
        cfg = settings or get_settings()
        cfg.webhook_endpoint  # Validate HTTPS destination before opening resources.
        store = store_override or Store(cfg.database_url.get_secret_value())
        agent = agent_override or Agent(cfg)
        handlers = Handlers(cfg,store,agent)
        handlers.build(bot_override)
        svc = Service(cfg,store,agent,handlers)
        app.state.service = svc
        try:
            await store.open()
            if start_worker:
                svc.task = asyncio.create_task(svc.lead(),name='singleton-leader')
            yield
        except Exception as exc:
            log.error('service_failed code=%s',type(exc).__name__)
            raise RuntimeError('Service startup/runtime failure; verify environment and database') from None
        finally:
            svc.stop.set()
            if svc.task:
                try:
                    await asyncio.wait_for(svc.task,timeout=125)
                except (asyncio.CancelledError,Exception):
                    svc.task.cancel()
                    with contextlib.suppress(asyncio.CancelledError,Exception):
                        await svc.task
            await agent.close()
            await store.close()

    app = FastAPI(title='Bint Suad',lifespan=lifespan,docs_url=None,redoc_url=None,openapi_url=None)
    failures = OrderedDict()

    async def authenticated(request: Request,credentials: HTTPBasicCredentials = Depends(security)):
        cfg = request.app.state.service.cfg
        host = request.client.host if request.client else 'unknown'
        now = time.monotonic()
        count,until = failures.get(host,(0,now+60))
        if now>until:
            count,until = 0,now+60
        if count>=30:
            raise HTTPException(429,'Too many failed login attempts')
        username = credentials.username if credentials else ''
        password = credentials.password if credentials else ''
        valid_user = secrets.compare_digest(username.encode(),cfg.admin_username.encode())
        valid_pass = secrets.compare_digest(password.encode(),cfg.admin_password.get_secret_value().encode())
        if not(valid_user and valid_pass):
            failures[host] = (count+1,until)
            failures.move_to_end(host)
            if len(failures)>2048:
                failures.popitem(last=False)
            raise HTTPException(401,'Authentication required',headers={'WWW-Authenticate':'Basic realm="Bint Suad"'})
        failures.pop(host,None)
        return True

    async def mutate(request: Request,_=Depends(authenticated)):
        # HTML forms cannot set this header; no CORS grants are installed.
        if request.headers.get('x-requested-with')!='BintSuadDashboard':
            raise HTTPException(403,'Missing CSRF protection header')
        origin = request.headers.get('origin')
        # Compare against configured public origin as well as direct origin: Render terminates TLS.
        public_origin = request.app.state.service.cfg.webhook_endpoint.removesuffix('/telegram/webhook')
        trusted_origins = {public_origin, str(request.base_url).rstrip('/')}
        if origin and origin.rstrip('/') not in trusted_origins:
            raise HTTPException(403,'Cross-origin request rejected')

    @app.middleware('http')
    async def security_headers(request,call_next):
        response = await call_next(request)
        response.headers['X-Content-Type-Options']='nosniff'
        response.headers['X-Frame-Options']='DENY'
        response.headers['Referrer-Policy']='no-referrer'
        response.headers['Cache-Control']='no-store'
        response.headers['Permissions-Policy']='camera=(), microphone=(), geolocation=()'
        if request.url.scheme=='https':
            response.headers['Strict-Transport-Security']='max-age=31536000'
        return response

    @app.get('/healthz')
    async def health(request: Request):
        svc = request.app.state.service
        try:
            await svc.store.pool.fetchval('SELECT 1')
            okay = (not start_worker) or (svc.task is not None and not svc.task.done())
            # Provider retries can take ~110s; don't kill an in-flight bounded call too early.
            if svc.leader and svc.last_tick and time.time()-svc.last_tick>180:
                okay = False
        except Exception:
            okay=False
        return JSONResponse({'ok':okay},status_code=200 if okay else 503)

    @app.get('/')
    async def root():
        return {'service':'Bint Suad','dashboard':'/admin','health':'/healthz'}

    @app.post('/telegram/webhook')
    async def webhook(request: Request):
        svc = request.app.state.service
        actual = request.headers.get('x-telegram-bot-api-secret-token','')
        expected = svc.cfg.webhook_secret.get_secret_value()
        if not secrets.compare_digest(actual.encode(),expected.encode()):
            raise HTTPException(403,'Forbidden')
        if 'application/json' not in request.headers.get('content-type',''):
            raise HTTPException(415,'JSON required')
        data = bytearray()
        async for chunk in request.stream():
            data.extend(chunk)
            if len(data)>262144:
                raise HTTPException(413,'Update too large')
        try:
            payload=json.loads(data)
            if not isinstance(payload,dict) or type(payload.get('update_id')) is not int:
                raise ValueError
            if not 0<=payload['update_id']<2**63:
                raise ValueError
        except (ValueError,TypeError):
            raise HTTPException(400,'Invalid update') from None
        try:
            queued=await svc.store.pool.fetchval("SELECT count(*) FROM inbox WHERE state IN ('pending','processing')")
            if queued>=10000:
                raise HTTPException(503,'Queue full; retry later')
            await svc.store.enqueue(payload['update_id'],payload)
        except HTTPException:
            raise
        except Exception:
            raise HTTPException(503,'Database unavailable; retry later') from None
        return {'ok':True}

    @app.get('/admin',response_class=HTMLResponse,dependencies=[Depends(authenticated)])
    async def dashboard():
        nonce=secrets.token_urlsafe(24)
        page=Path(__file__).with_name('dashboard.html').read_text(encoding='utf-8').replace('__NONCE__',nonce)
        return HTMLResponse(page,headers={'Content-Security-Policy':
            f"default-src 'none'; script-src 'nonce-{nonce}'; style-src 'nonce-{nonce}'; connect-src 'self'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'"})

    @app.get('/api/dashboard',dependencies=[Depends(authenticated)])
    async def dashboard_data(request: Request):
        svc=request.app.state.service
        data=await svc.store.dashboard()
        data['runtime']=svc.snapshot()
        return data

    class ChatPatch(BaseModel):
        model_config=ConfigDict(extra='forbid')
        welcome: bool | None = None
        ai: bool | None = None
        interaction: str | None = None
        channel_ai: bool | None = None

    @app.patch('/api/chats/{chat_id}',dependencies=[Depends(mutate)])
    async def patch_chat(chat_id:int,patch:ChatPatch,request:Request):
        svc=request.app.state.service
        if not await svc.store.pool.fetchval('SELECT EXISTS(SELECT 1 FROM chats WHERE id=$1)',chat_id):
            raise HTTPException(404,'Unknown chat')
        changes=patch.model_dump(exclude_none=True)
        if not changes:
            raise HTTPException(422,'No settings supplied')
        try:
            await svc.store.set_chat(chat_id,**changes)
        except ValueError:
            raise HTTPException(422,'Invalid interaction level') from None
        await svc.store.increment('admin_settings_changes')
        return {'ok':True}

    @app.post('/api/chats/{chat_id}/clear',dependencies=[Depends(mutate)])
    async def clear_chat(chat_id:int,request:Request):
        await request.app.state.service.store.clear(chat_id)
        return {'ok':True}

    @app.post('/api/ai-test',dependencies=[Depends(mutate)])
    async def ai_test(request:Request):
        svc=request.app.state.service
        if not await svc.store.permit('ai_test',60):
            raise HTTPException(429,'Wait one minute')
        try:
            await svc.agent.decide('أجب بكلمة واحدة: جاهزة',[],direct=True,owner=True)
            await svc.store.increment('ai_requests_ok')
            return {'ok':True,'ai':svc.agent.last}
        except AIUnavailable:
            return JSONResponse({'ok':False,'ai':svc.agent.last},status_code=502)

    return app


app = create_app()
