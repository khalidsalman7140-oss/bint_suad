import asyncio
from types import SimpleNamespace
import httpx
import pytest
from asgi_lifespan import LifespanManager
from telegram import Chat, User
from app.storage import Store
from app.web import create_app
from conftest import FakeTelegram,FakeProvider,make_update,deliver


async def test_failed_welcome_releases_dedup_claim(harness,fake_tg,store):
    h,app,_=harness
    chat=Chat(-101,'supergroup',title='test')
    user=User(123,'هند',False)
    fake_tg.fail_send=503
    with pytest.raises(Exception):
        await h.welcome(chat,user)
    assert await store.pool.fetchval('SELECT count(*) FROM welcome_events')==0
    await h.welcome(chat,user)
    assert len(fake_tg.sent)==1


async def test_no_owner_privileges_from_display_name(harness,store,fake_tg):
    h,app,_=harness
    payload=make_update('/ai_off',user=555)
    payload['message']['from']['first_name']='البتول'
    await deliver(app,payload)
    assert await store.pool.fetchval('SELECT ai FROM chats WHERE id=-10010') is True
    assert 'للمشرفين' in fake_tg.sent[-1]['text']


async def test_clear_all_requires_admin(harness,store,fake_tg):
    h,app,_=harness
    await store.chat(Chat(-10010,'supergroup',title='test'))
    await store.remember(-10010,0,555,'question','answer',16)
    await deliver(app,make_update('/clear all',user=444))
    assert await store.history(-10010,0,555,16,24)
    await deliver(app,make_update('/clear all',user=1001,update_id=2))
    assert not await store.history(-10010,0,555,16,24)


async def test_forgetme_erases_participation(harness,store,fake_tg):
    h,app,_=harness
    await store.chat(Chat(-10010,'supergroup',title='test'))
    await store.remember(-10010,0,3003,'question','answer',16)
    await deliver(app,make_update('/forgetme',user=3003))
    assert await store.pool.fetchval('SELECT count(*) FROM participants WHERE user_id=3003')==0
    assert not await store.history(-10010,0,3003,16,24)


async def test_new_group_event_records_separate_configuration(harness,store,fake_tg):
    h,app,_=harness
    user={'id':777,'is_bot':True,'first_name':'bot','username':'BintSuadTestBot'}
    actor={'id':1001,'is_bot':False,'first_name':'البتول'}
    payload={'update_id':50,'my_chat_member':{
        'chat':{'id':-9999,'type':'supergroup','title':'مجموعة جديدة'},'from':actor,
        'date':1700000000,'old_chat_member':{'status':'left','user':user},
        'new_chat_member':{'status':'member','user':user}}}
    await deliver(app,payload)
    record=await store.pool.fetchrow('SELECT * FROM chats WHERE id=-9999')
    assert record['active'] and record['welcome'] and record['interaction']=='quiet'
    assert 'تم تفعيل' in fake_tg.sent[-1]['text']


async def test_english_message_sent_to_agent(harness,provider,fake_tg):
    h,app,_=harness
    await deliver(app,make_update('Can you explain gravity?',chat=3003))
    assert provider.calls[-1]['messages'][-1]['content']=='Can you explain gravity?'


async def test_transient_telegram_failure_replayed_from_database(cfg,store,provider,fake_tg):
    fake_tg.fail_send=503
    web=create_app(cfg,store,provider.agent(cfg),fake_tg.bot(cfg),start_worker=True)
    async with LifespanManager(web):
        svc=web.state.service
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=web),base_url='https://example.test') as client:
            headers={'X-Telegram-Bot-Api-Secret-Token':cfg.webhook_secret.get_secret_value()}
            await client.post('/telegram/webhook',headers=headers,json=make_update('/start',chat=3003))
            for _ in range(140):
                row=await svc.store.pool.fetchrow('SELECT * FROM inbox LIMIT 1')
                if row and row['state']=='done':
                    break
                await asyncio.sleep(.05)
            assert row['state']=='done' and row['attempts']==2
            assert len(fake_tg.sent)==1


async def test_rolling_deploy_standby_then_takeover(cfg,store):
    p1,p2=FakeProvider(),FakeProvider()
    t1,t2=FakeTelegram(),FakeTelegram()
    a=create_app(cfg,store,p1.agent(cfg),t1.bot(cfg),start_worker=True)
    second_store=Store(cfg.database_url.get_secret_value())
    b=create_app(cfg,second_store,p2.agent(cfg),t2.bot(cfg),start_worker=True)
    manager=LifespanManager(a)
    await manager.__aenter__()
    closed=False
    try:
        for _ in range(100):
            if a.state.service.leader and any(m=='setwebhook' for m,_ in t1.calls):
                break
            await asyncio.sleep(.02)
        assert a.state.service.leader
        async with LifespanManager(b):
            await asyncio.sleep(.1)
            assert not b.state.service.leader
            assert not any(m=='setwebhook' for m,_ in t2.calls)
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=b),base_url='https://example.test') as c:
                assert (await c.get('/healthz')).status_code==200
            await manager.__aexit__(None,None,None)
            closed=True
            for _ in range(120):
                if b.state.service.leader and any(m=='setwebhook' for m,_ in t2.calls):
                    break
                await asyncio.sleep(.02)
            assert b.state.service.leader
            assert any(m=='setwebhook' for m,_ in t2.calls)
    finally:
        if not closed:
            await manager.__aexit__(None,None,None)
