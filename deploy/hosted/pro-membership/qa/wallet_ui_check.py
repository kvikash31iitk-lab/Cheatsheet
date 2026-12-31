"""Exercise the two video forms on a local Next server with synthetic API replies."""
import json, time, subprocess, os, secrets, sys, shutil, urllib.request
from pathlib import Path
from playwright.sync_api import sync_playwright, expect

port=37483
base='http://127.0.0.1:'+str(port)
url='https://www.youtube.com/watch?v=jNQXAC9IVRw'
account=dict(id="sample",name="Beta user",email="sample@example.org",picture_url=None,
             free_beta=True,is_admin=False,free_books_left=3,free_cheatsheets_left=3,
             video_plan=dict(wallet_enabled=True,providers=["gemini","groq"],max_seconds=1800,remaining=3,limit=3),
             cost_paise_per_30min=dict(cheatsheet=100,book=200),wallet_balance_paise=1000)
seconds=1801
posts=[]

def route(r):
    req=r.request
    path=req.url.split('?')[0].removeprefix(base)
    if not req.url.startswith(base+'/'):
        return r.abort()
    if path=='/api/me':return r.fulfill(json=account)
    if path=='/api/preview':
        return r.fulfill(json=dict(video_id="jNQXAC9IVRw",title="Physics lecture",duration_seconds=seconds,
                    thumbnail_url="",cost_paise=dict(cheatsheet=200 if seconds>1800 else 100, book=400 if seconds>1800 else 200)))
    if path in ('/api/generate','/api/new/generate'):
        posts.append((path,req.post_data_json,req.headers))
        return r.fulfill(status=409,json=dict(detail='Test submission recorded.'))
    if path.startswith('/api/'):
        return r.fulfill(json=[] if path=='/api/wallet/transactions' else {})
    r.continue_()

def open_form(page,path):
    page.goto(base+path+'?url='+url,wait_until='domcontentloaded',timeout=65000)
    sel=page.locator('fieldset select')
    sel.wait_for(state='visible',timeout=30000)
    return sel

if __name__=='__main__':
    env=dict(os.environ,CHEETSHEET_VERIFY='1',DESKTOP_MODE='1',APP_ENV='development',FREE_BETA='0',AUTH_SECRET=secrets.token_hex(32),
             NEXT_TELEMETRY_DISABLED='1',AUTH_TRUST_HOST='true',INTERNAL_API_BASE='http://127.0.0.1:1')
    node=shutil.which('node')
    with open('wallet-ui-test.log','w') as log:
        srv=subprocess.Popen([node,'node_modules/next/dist/bin/next','dev','--hostname','127.0.0.1','-p',str(port)],cwd='web',env=env,
            creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0),stdout=log,stderr=subprocess.STDOUT)
        try:
            import socket
            for _ in range(90):
                if srv.poll() is not None:raise RuntimeError('Local test server stopped')
                try:
                    with socket.create_connection(('127.0.0.1',port),timeout=1):break
                except OSError:time.sleep(.5)
            with sync_playwright() as pw:
                browser=pw.chromium.launch(headless=True,executable_path=os.getenv('TEST_CHROMIUM'))
                page=browser.new_page(viewport=dict(width=1240,height=940))
                page.set_default_timeout(19000)
                page.route('**/*',route)
                for path in ('/generate','/new'):
                    sel=open_form(page,path)
                    expect(sel.locator('option[value=wallet]')).to_have_count(1)
                    action=page.get_by_role('button',name='Generate now' if path=='/generate' else 'Generate professional PDF',exact=True)
                    expect(action).to_be_disabled()
                    sel.select_option('wallet')
                    check=page.locator('fieldset input[type=checkbox]')
                    expect(check).not_to_be_checked()
                    check.check()
                    if path=='/generate':
                        page.get_by_text('Book Notes',exact=True).first.click()
                        expect(sel).to_have_value('')
                        sel.select_option('wallet')
                        expect(check).not_to_be_checked()
                        check.check()
                    price=400 if path=='/generate' else 200
                    page.get_by_role('button',name=f'Pay ₹{price/100:.2f} and generate').click()
                    page.get_by_text('Test submission recorded.',exact=False).first.wait_for()
                    _,body,h=posts[-1]
                    assert h.get('idempotency-key') and 'x-video-key' not in h
                    assert body['wallet_consent'] and body['wallet_quote_paise']==price and 'personal_provider' not in body
                    for prov in ['groq','gemini']:
                        sel.select_option(prov)
                        pwd=page.locator('fieldset input[type=password]')
                        expect(pwd).to_have_value('')
                        pwd.fill('example-personal-key-value-for-tests')
                        expect(action).to_be_disabled()
                        check.check()
                        expect(action).to_be_enabled()
                    sel.select_option('wallet')
                    expect(check).not_to_be_checked()
                    print(path,'wallet, format, consent, key selection passed',flush=True)
                    page.set_viewport_size(dict(width=390,height=846))
                seconds=1800
                sel=open_form(page,'/new')
                expect(page.get_by_role('button',name='Generate professional PDF')).to_be_enabled()
                expect(sel.locator('option[value=wallet]')).to_have_count(0)
                account['video_plan']['remaining']=0
                account['wallet_balance_paise']=0
                sel=open_form(page,'/generate')
                sel.select_option('wallet')
                expect(page.get_by_text('You need ₹1.00 more.',exact=False)).to_be_visible()
                expect(page.get_by_role('button',name='Generate now')).to_be_disabled()
                seconds=0
                sel=open_form(page,'/new')
                expect(page.get_by_text("We couldn't verify",exact=False)).to_be_visible()
                expect(sel.locator('option[value=wallet]')).to_have_count(0)
                page.goto(base+'/wallet',timeout=60000)
                expect(page.get_by_text('Your wallet',exact=True)).to_be_visible()
                expect(page.get_by_text('No transactions yet.',exact=True)).to_be_visible()
                assert len(posts)==2
                account['video_plan']['pro']=dict(id='a'*32, price_paise=10000, days=30, minutes=1000,
                    remaining=1000, max_seconds=10800, expires_at=int(time.time())+2592000, checkout='closed')
                seconds=5400
                for path in ['/generate','/new']:
                    sel=open_form(page,path)
                    expect(sel.locator('option[value=wallet]')).to_have_count(0)
                    sel.select_option('pro')
                    check=page.locator('fieldset input[type=checkbox]')
                    expect(check).not_to_be_checked()
                    check.check()
                    page.get_by_role('button',name='Use 90 Pro min and generate').click()
                    page.get_by_text('Test submission recorded.',exact=False).first.wait_for()
                    _,payload,h=posts[-1]
                    assert payload['pro_id']=='a'*32 and payload['pro_consent'] and payload['pro_minutes']==90
                    assert not payload['wallet_consent'] and 'x-video-key' not in h and h.get('idempotency-key')
                    sel.select_option('groq')
                    expect(check).not_to_be_checked()
                    sel.select_option('pro')
                    expect(check).not_to_be_checked()
                    page.set_viewport_size(dict(width=1280,height=890))
                page.goto(base+'/wallet',timeout=60000)
                expect(page.get_by_text('Your plan',exact=True)).to_be_visible()
                expect(page.get_by_text('1,000 minutes left',exact=True)).to_be_visible()
                expect(page.locator('script[src*="checkout.razorpay"]')).to_have_count(0)
                account['video_plan']['remaining']=3
                seconds=1800
                sel=open_form(page,'/generate')
                expect(sel.locator('option[value=pro]')).to_have_count(0)
                account['video_plan']['remaining']=0
                sel=open_form(page,'/generate')
                expect(sel.locator('option[value=pro]')).to_have_count(1)
                seconds=10800
                sel=open_form(page,'/new')
                expect(sel.locator('option[value=pro]')).to_have_count(1)
                account['video_plan']['pro']['remaining']=179
                sel=open_form(page,'/new')
                expect(sel.locator('option[value=pro]')).to_have_count(0)
                del account['video_plan']['pro']['id']
                sel=open_form(page,'/generate')
                expect(sel.locator('option[value=pro]')).to_have_count(0)
                expect(page.get_by_text('Purchases are closed', exact=False)).to_be_visible()
                assert len(posts)==4
                print('Pro consent, no double funding, minutes, account expiry display, plan hold and limits passed')
                browser.close()
                print('Free boundary, exhausted allowance, no balance, unknown duration and wallet passed')
        finally:
            if srv.poll() is None:
                if os.name=='nt':
                    subprocess.run(['taskkill.exe','/PID',str(srv.pid),'/T','/F'],stdout=subprocess.DEVNULL)
                else:srv.terminate()
            srv.wait(timeout=15)
