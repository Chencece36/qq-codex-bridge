import concurrent.futures
import json
import threading
import time
import pytest
import qq_adapter
import server
import worker

@pytest.fixture
def queue(tmp_path,monkeypatch):
    monkeypatch.setenv("QQ_OWNER_OPENID", "owner")
    monkeypatch.setattr(server,'ROOT',tmp_path/'vps')
    monkeypatch.setattr(worker,'STATE',tmp_path)
    messages={}
    monkeypatch.setattr(qq_adapter,'deliver',lambda key,route,body: messages.setdefault(key,body) and 'sent')
    base=dict(channel='qq',owner='owner',msg_id='a',ts=time.time(),proactive=True)
    def post(body='开始',key=None):
        mid=key or str(len(messages)+1)
        server.on_message('qq:'+mid,body,dict(base,msg_id=mid))
        return list(messages.values())[-1]
    def rpc(data=None):
        result=server.exchange(dict(worker='1'*32,**(data or {})))
        server.flush()
        return result
    return post,messages,rpc

def test_parallel_duplicate_then_reconnect(queue):
    post,messages,rpc=queue
    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as p:
        list(p.map(lambda _:post(key='same'),range(10)))
    assert server.report()['jobs']=={'waiting':1} and len(messages)==1
    job=rpc()['job']
    assert rpc()['job']==job
    with pytest.raises(PermissionError): server.exchange({'worker':'2'*32})
    payload=dict(complete=dict(id=job['id'],ok=True,text='一段结果'))
    assert rpc(payload)==rpc(payload)
    assert rpc()=={'job':None}
    assert len(messages)==2 and '一段结果' in post('结果 '+job['id'])

def test_status_cancel_fifo(queue):
    post,_,rpc=queue
    post('first')
    with server.database() as c: jid=c.execute("SELECT id FROM jobs").fetchone()[0]
    post('second')
    assert '离线' in post('状态')
    assert '已取消' in post('取消 '+jid)
    assert rpc()['job']['prompt']=='second'
    assert '在线' in post('状态')

def test_prompt_and_authority(queue):
    post,notes,rpc=queue
    post()
    jid=rpc()['job']['id']
    ask=dict(qid="C004321",question="写入某个指定文件？",options=["仅本次允许","拒绝"],permission=True,expires=time.time()+60)
    req=dict(busy=jid,ask=ask)
    assert rpc(req)==rpc(req)=={'answer':None} and len(notes)==2
    label=server.mobile_label(jid,'开始')
    assert notes['ask-'+jid+'-C004321'].startswith(label+'需要审批\n')
    assert label+'需要审批' in post('状态').splitlines()
    before=len(notes)
    assert post('待答',key='inspect').startswith(label+'需要审批\n写入某个')
    post('待答',key='inspect')
    assert len(notes)==before+1 and rpc(req)['answer'] is None
    assert post('问题').startswith(label+'需要审批\n写入某个')
    assert post("回复 C004321 4").startswith(label+'未作决定')
    assert '未作决定' in post("回复 C004321 是")
    assert '已失效' in post("回复 C004322 1")
    assert post("回复 C004321 拒绝",key="reject")==label+'已收到审批决定'
    assert post("回复 C004321 1").startswith(label+'该题已答或已失效')
    assert rpc(req)['answer']=='拒绝'
    assert rpc(dict(busy=jid))=={'busy':jid}
    assert rpc(req)['expired']
    assert '没有待回答' in post('待答')
    assert '没有待回答' in post('问题')
    expired=dict(ask,qid='C654321',expires=time.time()-1)
    assert rpc(dict(busy=jid,ask=expired))['expired']

def test_clock_closed_and_recovery(queue):
    post,_,rpc=queue
    post()
    jid=rpc()['job']['id']
    request=dict(busy=jid,ask=dict(qid='CAABBCC',question='问题',options=[],permission=False,expires=time.time()+10))
    assert rpc(request)['answer'] is None
    rpc(dict(complete=dict(id=jid,ok=False,text='中止')))
    assert '已失效' in post("回复 CAABBCC 重试")
    assert rpc()['job'] is None

def test_real_worker_questions(queue):
    post,notes,rpc=queue
    post()
    class Session:
        def request(self,payload): return rpc(payload)
    def task(jid,prompt,ask):
        return True,ask("导出哪种文件？",["PDF","Word"])
    session=Session()
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        w=worker.Worker(pool,task,lambda:True)
        w.step(session)
        for i in range(100):
            w.step(session)
            if len(notes)>1: break
            time.sleep(.01)
        qid=w.questions.current['qid']
        try:
            assert '导出哪种' in list(notes.values())[-1]
            post(f'回复 {qid} 2',key="answer")
        finally:
            w.step(session)
            with w.questions.lock:
                if w.questions.reply is None:
                    w.questions.reply=False
                    w.questions.lock.notify_all()
        assert w.future.result(timeout=3)['text']=='Word'
        w.step(session)
        assert server.report()['jobs']=={'done':1}
        assert 'Word' in list(notes.values())[-1]
        assert w.future is None

def test_local_crash_never_reexecutes(queue):
    post,_,rpc=queue
    post()
    job=rpc()['job']
    worker.save(worker.STATE/(job['id']+'.json'),{'started':1})
    run=lambda *args: pytest.fail('must not execute')
    record=worker.execute(job,run)
    assert not record['ok'] and '中断' in record['text']
    assert worker.execute(job,run)==record

def test_disconnected_result_is_replayed(queue):
    post,_,rpc=queue
    post()
    job=rpc()['job']
    record=worker.execute(job,lambda *_:(True,'finished'))
    assert worker.execute(job,lambda *_:pytest.fail('duplicate'))==record
    assert rpc(dict(complete=record))['accepted']==job['id']
    assert rpc()['job'] is None

def test_labels_persist_across_queue_status_stall_and_pages(queue):
    post,notes,rpc=queue
    prompt='整理会议纪要'
    ack=post(prompt)
    job=rpc()['job']
    jid=job['id']
    label=f'【手机 {jid} · {prompt}】'
    assert ack.startswith(label+'排队中\n') and '离线' in ack
    second=post('统计参会人数')
    with server.database() as con:
        other=con.execute("SELECT id FROM jobs WHERE state='waiting'").fetchone()['id']
    label2=f'【手机 {other} · 统计参会人数】'
    assert second==label2+'排队中'
    lines=post('状态').splitlines()
    assert label+'处理中' in lines and label2+'排队中' in lines
    assert post('取消 '+other.lower())==label2+'已取消'
    assert post('取消 '+jid).startswith(label+'处理中\n')
    rpc(dict(busy=jid,stalled=True))
    assert notes['result-stall-'+jid].startswith(label+'暂无新进展\n')
    text='甲'*server.PAGE+'乙'
    rpc(dict(complete=dict(id=jid,ok=True,text=text)))
    first=notes['result-'+jid]
    assert first==label+'已完成（1/2）\n'+'甲'*server.PAGE+'\n下一页请发 Codex 结果 '+jid+' 2'
    assert post('结果 '+jid)==first
    assert post('查看 '+jid.lower()+' 2')==label+'已完成（2/2）\n乙'
    assert post('结果 '+jid+' 3').startswith(label+'已完成\n共 2 页')
    assert post('继续 生成摘要').endswith(' · 生成摘要】排队中')
    follow=rpc()['job']['id']
    rpc(dict(complete=dict(id=follow,ok=False,text='缺少材料')))
    assert notes['result-'+follow]==f'【手机 {follow} · 生成摘要】未完成\n缺少材料'

def test_question_sources_keep_legacy_body_and_separate_callbacks(queue,monkeypatch):
    import desktop_relay
    post,notes,rpc=queue
    post('挑选主题')
    job=rpc()['job']
    jid=job['id']
    label=server.mobile_label(jid,job['prompt'])
    ask=dict(qid='C112233',question='选哪种？',options=['蓝色','白色'],expires=time.time()+60)
    monkeypatch.setattr(desktop_relay,'pending',lambda *_:'【桌面 12345 · 另一项】 C445566')
    rpc(dict(busy=jid,ask=ask))
    token='ask-'+jid+'-C112233'
    assert notes[token].startswith(label+'待选择\n选哪种？')
    assert '回复 C112233' in notes[token]
    with server.database() as con:
        body=con.execute("SELECT body FROM questions WHERE qid='C112233'").fetchone()[0]
        route=con.execute("SELECT route FROM notices WHERE token=?",(token,)).fetchone()[0]
    assert body.startswith('选哪种？') and label not in body
    menu=json.loads(route)['menu']
    assert menu['qid']=='C112233' and menu['panel_link'] is True
    assert menu['title']==label+'待选择\n选哪种？\n一、蓝色\n二、白色'
    mixed=post('问题')
    assert mixed.count(label)==1 and 'C112233' in mixed and 'C445566' in mixed
    assert post('回复 C112233 3').startswith(label+'没有该选项')
    assert post('回复 C112233 2')==label+'已收到回答'
    assert rpc(dict(busy=jid,ask=ask))['answer']=='白色'
    other=dict(ask,qid='C123ABC',question='说明理由',options=[])
    rpc(dict(busy=jid,ask=other))
    assert notes['ask-'+jid+'-C123ABC'].startswith(label+'待回答\n说明理由')
    assert not server.click('C112233',1,'late','owner')
    assert rpc(dict(busy=jid,ask=other))['answer'] is None

def test_private_prompt_never_reappears_in_status_or_completion(queue):
    post,notes,rpc=queue
    ack=post('处理私密记录 ABCDEFG')
    jid=rpc()['job']['id']
    label=f'【手机 {jid} · 手机任务】'
    status=post('状态')
    assert ack.startswith(label) and label in status
    assert 'ABCDEFG' not in ack+status
    rpc(dict(complete=dict(id=jid,ok=True,text='完成')))
    assert notes['result-'+jid]==post('结果 '+jid)==label+'已完成\n完成'

def test_short_reply_flushes_desktop_panel_after_commit(queue,monkeypatch):
    import desktop_relay
    post,notes,rpc=queue
    post()
    jid=rpc()['job']['id']
    ask=dict(qid='CAA0055',question='选一个',options=['甲','乙'],expires=time.time()+60)
    rpc(dict(busy=jid,ask=ask))
    def panel(con,text,route,has_mobile,key):
        assert has_mobile and key=='qq:ambiguous'
        server.notice(con,'panel',route,'选择任务')
        return True
    monkeypatch.setattr(desktop_relay,'short_reply',panel)
    route=dict(owner='owner',channel='qq',msg_id='ambiguous',ts=time.time())
    assert server.short_reply('qq:ambiguous','1',route)
    assert notes['panel']=='选择任务'
    assert rpc(dict(busy=jid,ask=ask))['answer'] is None
