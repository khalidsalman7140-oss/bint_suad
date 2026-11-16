import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
import httpx
import pytest
import yaml
from asgi_lifespan import LifespanManager
from telegram import Chat, Update
from app.ai import AIUnavailable, parse_decision, scrub
from app.config import Settings
from app.storage import Store
from app.web import create_app
from conftest import make_update,deliver


@pytest.mark.parametrize('value',[
    '123456789:THIS_IS_A_DUMMY_TELEGRAM_TOKEN_NOT_REAL',
    'sk-or-v1-'+'a'*64,'AQ.'+'a'*40,'person@example.test',
    'postgresql://dummy:dummy@localhost/dummy','+967 777 123 456'],
    ids=['telegram_token','openrouter_key','opaque_key','email','database_dsn','phone'])
def test_sensitive_redaction(value):
    assert value not in scrub('هذا سر '+value)


def test_strict_model_output():
    assert parse_decision('{"respond":true,"answer":"هلا","action":"ban_user"}')['action']=='none'
    with pytest.raises(ValueError):
        parse_decision('{"respond":"yes","answer":"hi"}')
    with pytest.raises(ValueError):
        parse_decision('not json')


def test_render_yaml():
    root=Path(__file__).resolve().parents[1]
    spec=yaml.safe_load((root/'render.yaml').read_text())
    service=spec['services'][0]
    assert service['numInstances']==1
    assert '--workers 1' in service['startCommand']
    assert service['healthCheckPath']=='/healthz'
    assert spec['databases'][0]['ipAllowList']==[]
    secrets={x['key']:x for x in service['envVars']}
    for key in ('BOT_TOKEN','OPENROUTER_API_KEY','OWNER_TELEGRAM_ID','WEBHOOK_SECRET'):
        assert secrets[key]['sync'] is False


def test_config_rejects_unsafe_values(cfg):
    values=cfg.model_dump()
    with pytest.raises(ValueError):
        Settings(_env_file=None,**{**values,'webhook_secret':'bad'})
    with pytest.raises(ValueError):
        Settings(_env_file=None,**{**values,'owner_telegram_id':0})
    bad=Settings(_env_file=None,**{**values,'webhook_url':'https://example.test/a'})
    with pytest.raises(ValueError):
        _=bad.webhook_endpoint


async def test_ai_request_arabic_scrubbing_json(cfg,provider):
    a=provider.agent(cfg)
    try:
        response=await a.decide('كيف الحال باللهجة اليمنية؟ person@example.test',[])
        assert response['respond'] is True
        req=provider.calls[-1]
        assert req['provider']['data_collection']=='deny'
        assert req['response_format']=={'type':'json_object'}
        assert 'person@example.test' not in json.dumps(req)
        assert a.last['state']=='ok'
    finally:
        await a.close()


async def test_ai_auth_error_and_circuit(cfg,provider):
    provider.status=401
    a=provider.agent(cfg)
    try:
        for _ in range(3):
            with pytest.raises(AIUnavailable):
                await a.decide('test',[])
        assert len(provider.calls)==3
        with pytest.raises(AIUnavailable,match='circuit_open'):
            await a.decide('test',[])
    finally:
        await a.close()


async def test_ai_network_retry_recovery(cfg,provider):
    provider.statuses=[503,200]
    a=provider.agent(cfg)
    try:
        await a.decide('هل تعملين؟',[])
        assert len(provider.calls)==2
        assert a.last['state']=='ok'
    finally:
        await a.close()


async def test_ai_invalid_output_not_hallucinated(cfg,provider):
    provider.response='invalid json'
    a=provider.agent(cfg)
    try:
        with pytest.raises(AIUnavailable):
            await a.decide('test',[])
        assert a.last['code']=='invalid_provider_response'
    finally:
        await a.close()


async def test_private_context_separation_and_bounds(store):
    await store.chat(Chat(-10,'supergroup',title='one'))
    await store.chat(Chat(-20,'supergroup',title='two'))
    for i in range(12):
        await store.remember(-10,1,30,f'q{i}',f'a{i}',4)
    await store.remember(-10,1,31,'other user','a',4)
    await store.remember(-10,2,30,'other topic','a',4)
    await store.remember(-20,1,30,'other group','a',4)
    h=await store.history(-10,1,30,16,24)
    assert len(h)==4 and h[-1]['content']=='a11'
    assert all('other' not in row['content'] for row in h)
    await store.clear(-10,30)
    assert not await store.history(-10,1,30,16,24)
    assert await store.history(-10,1,31,16,24)
    assert await store.history(-20,1,30,16,24)


async def test_ttl_cleanup(store):
    await store.chat(Chat(-10,'supergroup',title='one'))
    await store.remember(-10,0,1,'expired','expired',16)
    await store.pool.execute("UPDATE context_messages SET created_at=now()-interval '25 hours'")
    assert not await store.history(-10,0,1,16,24)
    await store.cleanup(24)
    assert await store.pool.fetchval('SELECT count(*) FROM context_messages')==0


async def test_persistent_rate_limits(store,cfg):
    assert await store.permit('hour:test',3600,2)
    assert await store.permit('hour:test',3600,2)
    assert not await store.permit('hour:test',3600,2)
    second=Store(cfg.database_url.get_secret_value())
    await second.open()
    try:
        assert not await second.permit('hour:test',3600,2)
    finally:
        await second.close()


async def test_update_dedup_and_payload_erasure(store):
    assert await store.enqueue(5,make_update(update_id=5))
    assert not await store.enqueue(5,make_update(update_id=5))
    item=await store.take()
    assert item['update_id']==5
    await store.finish(5)
    r=await store.pool.fetchrow('SELECT state,payload FROM inbox WHERE update_id=5')
    assert r['state']=='done' and r['payload'] is None


async def test_retry_dead_letter_and_recovery(store):
    await store.enqueue(6,make_update(update_id=6))
    await store.take()
    await store.recover()
    assert (await store.take())['attempts']==2
    for i in range(2,6):
        await store.finish(6,retry=True)
        await store.pool.execute("UPDATE inbox SET available_at=now() WHERE update_id=6")
        if i<5:
            await store.take()
    row=await store.pool.fetchrow('SELECT * FROM inbox WHERE update_id=6')
    assert row['state']=='dead' and row['payload'] is None


async def test_singleton_postgres_session_lock(cfg,store):
    import asyncpg
    a=await asyncpg.connect(cfg.database_url.get_secret_value())
    b=await asyncpg.connect(cfg.database_url.get_secret_value())
    try:
        assert await a.fetchval('SELECT pg_try_advisory_lock($1)',cfg.lock_id)
        assert not await b.fetchval('SELECT pg_try_advisory_lock($1)',cfg.lock_id)
        await a.close()
        assert await b.fetchval('SELECT pg_try_advisory_lock($1)',cfg.lock_id)
    finally:
        if not a.is_closed():
            await a.close()
        await b.close()


async def test_start_command_and_real_links(harness,fake_tg):
    h,app,_=harness
    await deliver(app,make_update('/start',chat=3003))
    assert fake_tg.sent
    assert 'BintSuadTestBot?startgroup=true' in fake_tg.sent[-1]['reply_markup']
    assert 'يا هلا' not in fake_tg.sent[-1]['text']


async def test_welcome_each_member_and_dedup(harness,fake_tg,store):
    h,app,_=harness
    users=[{'id':11,'is_bot':False,'first_name':'سعاد <3'},
           {'id':12,'is_bot':False,'first_name':'هدى'},
           {'id':13,'is_bot':True,'first_name':'other bot'}]
    payload=make_update('')
    payload['message'].pop('text')
    payload['message']['new_chat_members']=users
    await deliver(app,payload)
    assert len(fake_tg.sent)==2
    assert 'tg://user?id=11' in fake_tg.sent[0]['text']
    assert 'سعاد &lt;3' in fake_tg.sent[0]['text']
    await deliver(app,payload)
    assert len(fake_tg.sent)==2


async def test_welcome_off(harness,fake_tg,store):
    h,app,_=harness
    chat=Chat(-10010,'supergroup',title='test')
    await store.chat(chat)
    await store.set_chat(chat.id,welcome=False)
    from telegram import User
    await h.welcome(chat,User(333,'عضو',False))
    assert not fake_tg.sent


async def test_owner_and_admin_authorization(harness,fake_tg,store):
    h,app,_=harness
    await deliver(app,make_update('/ai_off',user=999,update_id=10))
    assert 'للمشرفين' in fake_tg.sent[-1]['text']
    assert await store.pool.fetchval('SELECT ai FROM chats WHERE id=-10010')
    await deliver(app,make_update('/ai_off',user=1001,update_id=11))
    assert not await store.pool.fetchval('SELECT ai FROM chats WHERE id=-10010')
    await deliver(app,make_update('/ai_on',user=2002,update_id=12))
    assert await store.pool.fetchval('SELECT ai FROM chats WHERE id=-10010')


async def test_quiet_ignores_unaddressed(harness,provider,fake_tg):
    h,app,_=harness
    await deliver(app,make_update('كم الساعة يا جماعة؟'))
    assert not provider.calls and not fake_tg.sent


async def test_mention_arabic_and_continuity(harness,provider,fake_tg,store):
    h,app,_=harness
    await deliver(app,make_update('@BintSuadTestBot اسمي أحمد',user=3003))
    assert provider.calls and fake_tg.sent
    await store.pool.execute('DELETE FROM rate_limits')
    await deliver(app,make_update('بنت سعاد ما اسمي؟',user=3003,update_id=2))
    messages=provider.calls[-1]['messages']
    assert any('اسمي أحمد' in m['content'] for m in messages[1:-1])
    await store.pool.execute('DELETE FROM rate_limits')
    await deliver(app,make_update('بنت سعاد من أنا؟',user=4004,update_id=3))
    assert len(provider.calls[-1]['messages'])==2


async def test_reply_to_bot_invokes(harness,provider):
    h,app,_=harness
    reply={'message_id':90,'date':1700000000,
           'chat':{'id':-10010,'type':'supergroup','title':'test'},
           'from':{'id':777,'is_bot':True,'first_name':'bot'},'text':'هلا'}
    await deliver(app,make_update('تابعي لو سمحتِ',reply_to_message=reply))
    assert len(provider.calls)==1


async def test_ai_disabled_no_provider_call(harness,store,provider):
    h,app,_=harness
    await store.chat(Chat(-10010,'supergroup',title='test'))
    await store.set_chat(-10010,ai=False)
    await deliver(app,make_update('بنت سعاد كيف حالك؟'))
    assert not provider.calls


async def test_multiple_groups_independent(harness,store,provider):
    h,app,_=harness
    await deliver(app,make_update('بنت سعاد هذه مجموعة أولى',chat=-10010))
    await deliver(app,make_update('بنت سعاد هل تعرفين حديثنا؟',chat=-10020,update_id=2))
    assert len(provider.calls)==2
    assert len(provider.calls[-1]['messages'])==2
    assert (await store.dashboard())['stats']['groups']==2


async def test_semantic_silence_in_balanced_mode(harness,store,provider,fake_tg):
    h,app,_=harness
    await store.chat(Chat(-10010,'supergroup',title='test'))
    await store.set_chat(-10010,interaction='balanced')
    provider.response={'respond':False,'answer':'','action':'none'}
    await deliver(app,make_update('حديث شخصي بين صديقين'))
    assert len(provider.calls)==1
    assert not fake_tg.sent


async def test_safe_agent_clear_self_tool(harness,store,provider,fake_tg):
    h,app,_=harness
    await store.chat(Chat(-10010,'supergroup',title='test'))
    await store.remember(-10010,0,3003,'old','answer',16)
    await store.remember(-10010,0,4004,'other','answer',16)
    provider.response={'respond':True,'answer':'','action':'clear_self'}
    await deliver(app,make_update('بنت سعاد امسحي سياقي'))
    assert not await store.history(-10010,0,3003,16,24)
    assert await store.history(-10010,0,4004,16,24)
    assert 'تم مسح' in fake_tg.sent[-1]['text']


async def test_agent_settings_tool_rechecks_permissions(harness,provider,fake_tg):
    h,app,_=harness
    provider.response={'respond':True,'answer':'','action':'settings'}
    await deliver(app,make_update('بنت سعاد اعرضي إعدادات المجموعة',user=999))
    assert 'يتطلب مشرفاً' in fake_tg.sent[-1]['text']


async def test_model_error_honest_message(harness,provider,fake_tg):
    h,app,_=harness
    provider.status=402
    await deliver(app,make_update('بنت سعاد سؤال'))
    assert 'لم يتم توليد إجابة' in fake_tg.sent[-1]['text']


async def test_channel_is_opt_in(harness,provider,store,fake_tg):
    h,app,_=harness
    payload=make_update('سؤال عام؟')
    m=payload.pop('message');m.pop('from');m['chat']={'id':-10030,'type':'channel','title':'قناة'}
    payload['channel_post']=m
    await deliver(app,payload)
    assert not provider.calls
    await store.set_chat(-10030,channel_ai=True)
    await deliver(app,{**payload,'update_id':2})
    assert len(provider.calls)==1 and fake_tg.sent
    assert await store.pool.fetchval('SELECT count(*) FROM outgoing')==1
    # Simulate Telegram reflecting the bot's own channel publication without an identifiable user.
    outgoing=dict(m);outgoing['message_id']=fake_tg.next_message
    await store.pool.execute('DELETE FROM rate_limits')
    await deliver(app,{'update_id':3,'channel_post':outgoing})
    assert len(provider.calls)==1


@pytest.fixture
def make_web(cfg,store,provider,fake_tg):
    def factory(worker=False):
        return create_app(cfg,store,provider.agent(cfg),fake_tg.bot(cfg),start_worker=worker)
    return factory


async def test_dashboard_auth_csrf_real_changes(make_web,cfg):
    web=make_web()
    async with LifespanManager(web):
        svc=web.state.service
        await svc.store.chat(Chat(-10010,'supergroup',title='<script>alert(1)</script>'))
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=web),base_url='https://example.test') as c:
            assert (await c.get('/healthz')).status_code==200
            assert (await c.get('/admin')).status_code==401
            auth=(cfg.admin_username,cfg.admin_password.get_secret_value())
            page=await c.get('/admin',auth=auth)
            assert page.status_code==200 and 'nonce-' in page.headers['content-security-policy']
            assert (await c.patch('/api/chats/-10010',auth=auth,json={'ai':False})).status_code==403
            headers={'X-Requested-With':'BintSuadDashboard'}
            assert (await c.patch('/api/chats/-10010',auth=auth,json={'ai':False},headers=headers)).status_code==200
            assert not await svc.store.pool.fetchval('SELECT ai FROM chats WHERE id=-10010')
            assert (await c.patch('/api/chats/-10010',auth=auth,json={'interaction':'evil'},headers=headers)).status_code==422
            evil={**headers,'Origin':'https://evil.test'}
            assert (await c.post('/api/chats/-10010/clear',auth=auth,headers=evil)).status_code==403
            data=await c.get('/api/dashboard',auth=auth)
            assert cfg.bot_token.get_secret_value() not in data.text
            assert cfg.openrouter_api_key.get_secret_value() not in data.text
            assert cfg.admin_password.get_secret_value() not in data.text


async def test_webhook_secret_validation_and_durability(make_web,cfg):
    web=make_web()
    async with LifespanManager(web):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=web),base_url='https://example.test') as c:
            payload=make_update('/start',chat=3003)
            assert (await c.post('/telegram/webhook',json=payload)).status_code==403
            headers={'X-Telegram-Bot-Api-Secret-Token':cfg.webhook_secret.get_secret_value()}
            assert (await c.post('/telegram/webhook',json=payload,headers=headers)).status_code==200
            assert (await c.post('/telegram/webhook',json=payload,headers=headers)).status_code==200
            assert await web.state.service.store.pool.fetchval('SELECT count(*) FROM inbox')==1
            assert (await c.post('/telegram/webhook',json={'update_id':True},headers=headers)).status_code==400
            assert (await c.post('/telegram/webhook',json={'update_id':2,'blob':'x'*270000},headers=headers)).status_code==413


async def test_full_webhook_worker_to_start_reply(make_web,cfg,fake_tg):
    web=make_web(worker=True)
    async with LifespanManager(web):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=web),base_url='https://example.test') as c:
            headers={'X-Telegram-Bot-Api-Secret-Token':cfg.webhook_secret.get_secret_value()}
            r=await c.post('/telegram/webhook',json=make_update('/start',chat=3003),headers=headers)
            assert r.status_code==200
            for _ in range(100):
                if fake_tg.sent:
                    break
                await asyncio.sleep(.05)
            assert fake_tg.sent
            assert web.state.service.leader
            assert any(method=='setwebhook' for method,_ in fake_tg.calls)
            for _ in range(50):
                row=await web.state.service.store.pool.fetchrow('SELECT * FROM inbox LIMIT 1')
                if row['state']=='done':
                    break
                await asyncio.sleep(.05)
            assert row['state']=='done' and row['payload'] is None
            assert (await c.get('/healthz')).status_code==200
