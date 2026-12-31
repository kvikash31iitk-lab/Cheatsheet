"""Test a local production build with a temporary inbox, simulated rates and no real accounts."""
import json, os, secrets, shutil, socket, subprocess, tempfile, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlencode
from playwright.sync_api import sync_playwright

pages=['about','contact','pricing','terms','privacy','refunds','shipping']
base='http://127.0.0.1:37638'
api='http://127.0.0.1:37639'
rates={'cheatsheet':100,'book':200}
class Public(BaseHTTPRequestHandler):
    def log_message(self,*args): pass
    def do_GET(self):
        prices=self.path=='/api/public/pricing'
        data=dict(free_beta=True,paid=True,rates=rates,video_plan=dict(
            pro=dict(minutes=1000,price_paise=10000,days=30,max_seconds=10800,refund_days=7,checkout="closed"),
            limit=3,max_seconds=1800,wallet_enabled=True,providers=['gemini','groq'])) if prices else []
        self.send_response(200 if prices else 404)
        self.send_header('Content-Type','application/json')
        self.end_headers()
        self.wfile.write(json.dumps(data).encode())

def check(tmp):
    with sync_playwright() as pw:
        browser=pw.chromium.launch(executable_path=os.getenv('TEST_CHROMIUM'),headless=True)
        p=browser.new_page()
        p.route('**/*',lambda r:r.continue_() if r.request.url.startswith(base+'/') else r.abort())
        for width in (1390,375,320):
            p.set_viewport_size(dict(width=width,height=890))
            for slug in ['']+pages+['login','register']:
                r=p.goto(base+'/'+slug,wait_until='domcontentloaded',timeout=30000)
                assert r.status==200 and p.url==base+'/'+slug,(r.status,p.url)
                if slug not in ('login','register'):
                    assert set(p.locator('footer a').evaluate_all('(nodes)=>nodes.map(n=>n.pathname.slice(1))'))>=set(pages),slug
                assert p.evaluate('document.documentElement.scrollWidth<=window.innerWidth'),(width,slug)
                if slug=='':assert p.locator('a[href="/register"]').count() >= 1
                if slug in ('login','register'):
                    assert 'Anyone can register' in p.locator('main').inner_text()
                    assert 'requires a beta invitation' in p.locator('main').inner_text()
                    assert p.get_by_role('button',name='Continue with Google').count()==1
                    if width in (375,1390) and slug=='register':
                        p.screenshot(path=f'signup-{width}.png')
                    for path in ('terms','privacy','contact'):assert p.locator('a[href="/'+path+'"]').count()
                if slug in pages:
                    assert p.locator('main h1').count()==1
                    assert p.locator('link[rel=canonical]').get_attribute('href')=='https://cheetsheet.tech/'+slug
                    assert not p.locator('a[href="#"]').count()
                    assert p.locator('[aria-current="page"]').get_attribute('href')=='/'+slug
                if slug=='pricing':
                    table=p.locator('table').inner_text()
                    assert '30 min 1 sec' in table and '31 min' in table
                    assert '3 free generations' in p.locator('main').inner_text()
                if width in (1390,375) and slug in ('contact','pricing','refunds'):
                    p.screenshot(path=f'{slug}-{width}.png')
            print('PASS pages, links, prices and layout',width,flush=True)
        rates['book']=250
        p.goto(base+'/pricing')
        assert '₹2.50' in p.locator('main').inner_text()
        for path in ('wallet','generate','new','dashboard','admin'):
            r=p.request.get(base+'/'+path,max_redirects=0)
            assert r.status==307 and '/login' in r.headers['location']
        assert p.request.get(base+'/api/me').status==401
        assert p.request.post(base+'/api/wallet/order').status==401
        print('PASS price update and access controls',flush=True)
        p.goto(base+'/contact')
        p.locator('[name=email]').fill('tester@example.org')
        p.locator('[name=subject]').select_option(label='Pro, wallet or refund')
        p.locator('[name=message]').fill('Synthetic QA for a missing credit.')
        p.locator('button[type=submit]').click()
        p.locator('form').wait_for(state='hidden',timeout=8000)
        record,=list(tmp.glob('CS-*.json'))
        data=json.loads(record.read_bytes())
        assert data['reference']==record.stem and data['reference'] in p.locator('main').inner_text()
        assert data['email']=='tester@example.org' and data['message'].startswith('Synthetic QA')
        endpoint=base+'/contact/request'
        def post(body,origin=base):
            return p.request.post(endpoint,data=urlencode(body),headers={'Origin':origin,'Content-Type':'application/x-www-form-urlencoded'}).status
        payload=dict(subject='Privacy or account data',email='test@example.org',message='Synthetic privacy check')
        assert post(payload,'https://example.org')==403
        assert post(dict(payload,email='x'))==400
        assert post(dict(payload,website='robot'))==400
        assert post(dict(payload,message='x'*21000))==413
        assert p.request.get(endpoint).status==405
        for _ in range(2): assert post(dict(payload,message='short'))==400
        assert post(payload)==429
        assert len(list(tmp.glob('CS-*.json')))==1
        print('PASS private receipt, storage, rejected reads, validation, cross-origin and spam limits')
        browser.close()

if __name__=='__main__':
    with tempfile.TemporaryDirectory() as tmp, ThreadingHTTPServer(('127.0.0.1',37639),Public) as server, open('info-test.log','w') as log:
        threading.Thread(target=server.serve_forever,daemon=True).start()
        env=dict(os.environ,FREE_BETA='1',PUBLIC_REGISTRATION='1',APP_ENV='development',DESKTOP_MODE='0',AUTH_SECRET=secrets.token_hex(32),
             NEXT_TELEMETRY_DISABLED='1',AUTH_TRUST_HOST='true',INTERNAL_API_BASE=api,CHEETSHEET_SUPPORT_DIR=tmp)
        proc=subprocess.Popen([shutil.which('node'),'node_modules/next/dist/bin/next','start','-H','127.0.0.1','-p','37638'],
           cwd='web',env=env,creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0),stdout=log,stderr=subprocess.STDOUT)
        try:
            for i in range(100):
                try:
                    with socket.create_connection(('127.0.0.1',37638),timeout=.2):break
                except OSError:time.sleep(.1)
            assert proc.poll() is None
            check(Path(tmp))
        finally:
            proc.terminate()
            proc.wait(timeout=10)
            server.shutdown()
