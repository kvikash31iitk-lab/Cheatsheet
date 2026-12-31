"""Run from the hosted root after building web. Use a temporary login and local sample rates."""
import hashlib, json, os, secrets, shutil, socket, subprocess, tempfile, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlencode
from playwright.sync_api import sync_playwright

base='http://127.0.0.1:37638'
api='http://127.0.0.1:37639'
rates={'cheatsheet':100,'book':200}
class Public(BaseHTTPRequestHandler):
    def log_message(self,*args): pass
    def do_GET(self):
        prices=self.path=='/api/public/pricing'
        data=dict(free_beta=True,paid=True,rates=rates,video_plan=dict(
            limit=3,max_seconds=1800,wallet_enabled=True,providers=['gemini','groq'])) if prices else []
        self.send_response(200 if prices else 404)
        self.send_header('Content-Type','application/json')
        self.end_headers()
        self.wfile.write(json.dumps(data).encode())

def test(tmp):
    cred=tmp/'review-access'
    pw=secrets.token_urlsafe(24)
    salt=secrets.token_bytes(16)
    user='razorpay-review'
    account=dict(user=user,expires=int(time.time()*1000)+600000,salt=salt.hex(),
        digest=hashlib.scrypt(pw.encode(),salt=salt,n=16384,r=8,p=1,dklen=64).hex())
    with sync_playwright() as playwright:
        browser=playwright.chromium.launch(executable_path=os.getenv('TEST_CHROMIUM'),headless=True)
        p=browser.new_page()
        p.set_default_timeout(7000)
        p.route('**/*',lambda r:r.continue_() if r.request.url.startswith(base+'/') else r.abort())
        p.goto(base+'/review')
        assert 'access is closed' in p.locator('main').inner_text()
        def get(path):
            return p.request.get(base+path,max_redirects=0)
        def post(data,origin=base):
            return p.request.post(base+'/review/session', data=urlencode(data), max_redirects=0,
                headers={'Origin':origin,'Content-Type':'application/x-www-form-urlencoded'})
        def login():
            p.locator('[name=username]').fill(user)
            p.locator('[name=password]').fill(pw)
            p.get_by_text('Sign in to review',exact=True).click()
            p.locator('output').wait_for()
        def layout(tag):
            for width in (320,375,1366):
                p.set_viewport_size(dict(width=width,height=910))
                assert p.evaluate('document.documentElement.scrollWidth<=window.innerWidth'),(tag,width)
                if os.getenv('REVIEW_SHOTS') and width!=375:
                    p.screenshot(path=os.path.join(os.environ['REVIEW_SHOTS'],tag+str(width)+'.png'),full_page=True)
        assert get('/review/files/invoice').status==401
        assert get('/reviewer-assets/Cheetsheet-Sample-Invoice.pdf').status==404
        cred.write_text(json.dumps(account))
        for route in ('/refunds','/terms','/pricing'):
            p.goto(base+route)
            assert '7 days' in p.locator('main').inner_text()
            if route=='/refunds':
                assert '₹80' in p.locator('main').inner_text()
                layout('refunds')
        p.goto(base+'/login')
        p.get_by_text('Reviewer sign-in',exact=True).click()
        p.locator('[name=username]').wait_for()
        assert 'noindex' in p.locator('meta[name=robots]').get_attribute('content')
        layout('entry')
        data=dict(username=user,password=pw)
        assert post(data,'https://example.org').status==403
        assert post(dict(username=user,password='incorrect')).headers['location'].endswith('?error=1')
        assert get('/review/files/notes').status==401
        login()
        layout('dashboard')
        assert 'no-store' in get('/review').headers['cache-control']
        ses,=[c for c in p.context.cookies() if c['name']=='cs-review']
        assert ses['httpOnly'] and ses['sameSite']=='Lax' and ses['path']=='/review'
        assert time.time()<ses['expires']<=account['expires']/1000+1
        print('PASS missing configuration, sign-in, private session, 320/375/1366 layouts',flush=True)
        for minutes,kind,amount in [(31,'cheatsheet','2'),(30,'cheatsheet','1'),(31,'book','4'),(120,'book','8')]:
            p.locator('select').nth(0).select_option(str(minutes))
            p.locator('select').nth(1).select_option(kind)
            p.locator('output strong').get_by_text('₹'+amount+'.00',exact=True).wait_for()
        rates['book']=250
        p.reload()
        p.locator('select').nth(1).select_option('book')
        p.locator('output strong').get_by_text('₹5.00',exact=True).wait_for()
        for kind in ('invoice','notes'):
            r=get('/review/files/'+kind)
            assert r.status==200 and 'no-store' in r.headers['cache-control']
            assert r.headers['content-type']=='application/pdf'
            assert r.body()==Path('web/reviewer-assets/Cheetsheet-Sample-'+kind.title()+'.pdf').read_bytes()
        assert get('/review/files/other').status==404
        for name in ['admin','generate','wallet','library','dashboard']:
            r=get('/'+name)
            assert r.status==307 and '/login' in r.headers['location']
        assert get('/api/me').status==401
        print('PASS price boundaries, updated rates, document bytes, customer gates',flush=True)
        p.get_by_text('Sign out',exact=True).click()
        p.locator('[name=username]').wait_for()
        assert get('/review/files/notes').status==401
        p.context.add_cookies([ses])
        assert get('/review/files/invoice').status==401
        login()
        cred.write_text(json.dumps(dict(account,expires=1)))
        assert get('/review/files/invoice').status==401
        assert b'access is closed' in get('/review').body()
        cred.write_text(json.dumps(dict(account,digest='0'*128)))
        assert get('/review/files/notes').status==401
        for _ in range(6):
            assert post({'username':'qa','password':'invalid'}).status==303
        assert post(data).status==429
        print('PASS logout, revocation, expiry, credential replacement and throttling',flush=True)
        browser.close()

if __name__=='__main__':
    with tempfile.TemporaryDirectory() as tmp, ThreadingHTTPServer(('127.0.0.1',37639),Public) as server, open('review-test.log','w') as log:
        threading.Thread(target=server.serve_forever,daemon=True).start()
        env=dict(os.environ,FREE_BETA='1',APP_ENV='development',DESKTOP_MODE='0',AUTH_SECRET=secrets.token_hex(32),
             NEXT_TELEMETRY_DISABLED='1',AUTH_TRUST_HOST='true',INTERNAL_API_BASE=api,CREDENTIALS_DIRECTORY=tmp)
        proc=subprocess.Popen([shutil.which('node'),'node_modules/next/dist/bin/next','start','-H','127.0.0.1','-p','37638'],
           cwd='web',env=env,creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0),stdout=log,stderr=subprocess.STDOUT)
        try:
            for i in range(100):
                try:
                    with socket.create_connection(('127.0.0.1',37638),timeout=.2):break
                except OSError:time.sleep(.1)
            assert proc.poll() is None
            test(Path(tmp))
        finally:
            proc.terminate()
            proc.wait(timeout=10)
            server.shutdown()
