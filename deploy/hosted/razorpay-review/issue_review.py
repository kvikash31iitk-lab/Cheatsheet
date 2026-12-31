from datetime import datetime,timedelta,timezone
import hashlib,json,os,secrets
from pathlib import Path

def issue(directory:Path):
    # New root-only handoff. The service receives just verify.json via LoadCredential.
    assert os.geteuid()==0 and directory.parent.resolve()==directory.parent
    assert directory.parent.stat().st_uid==0 and not (directory.parent.stat().st_mode & 0o022)
    directory.mkdir(mode=0o700)
    user='razorpay-review'
    password=secrets.token_urlsafe(24)
    salt=secrets.token_bytes(16)
    digest=hashlib.scrypt(password.encode(),salt=salt,n=16384,r=8,p=1,dklen=64)
    now=datetime.now(timezone(timedelta(hours=5,minutes=30)))
    expires=(now+timedelta(days=30)).replace(microsecond=0)
    def secret(name,value):
        with os.fdopen(os.open(directory/name,os.O_CREAT|os.O_EXCL|os.O_WRONLY,0o600),'w') as f:
            f.write(value+'\n')
    secret('verify.json',json.dumps(dict(user=user,salt=salt.hex(),digest=digest.hex(),expires=int(expires.timestamp()*1000))))
    secret('access.txt','\n'.join(['https://cheetsheet.tech/review','Username  '+user,'Password  '+password,
           'Expires   '+expires.strftime('%Y-%m-%d %H:%M:%S IST')]))
    print('Issued sample-only access until',expires.isoformat())

if __name__=='__main__':
    issue(Path('/etc/cheatsheet/reviewer'))
