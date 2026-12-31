"""Standalone integration checks. Run as python -m tests.test_video_plan."""
import asyncio
import os
from pathlib import Path
import secrets
import tempfile
import time
import unittest
from unittest.mock import patch
from cryptography.fernet import Fernet
import httpx

if __name__ != "__main__":
    raise unittest.SkipTest("Run this isolated database test with python -m tests.test_video_plan")

root = tempfile.TemporaryDirectory()
os.environ.pop("CREDENTIALS_DIRECTORY", None)
token = secrets.token_hex(32)
os.environ.update(
    DATABASE_URL="sqlite+aiosqlite:///" + (Path(root.name) / "plan.sqlite").as_posix(),
    INTERNAL_API_TOKEN=token, FREE_BETA="1", DESKTOP_MODE="0", VIDEO_FREE_PLAN="1", VIDEO_WALLET="1",
    BETA_EMAILS="a@example.org,b@example.org", BETA_UNLIMITED_EMAILS="",
    ALLOW_GEMINI_BYOK="1", ALLOW_GROQ_BYOK="1",
    VIDEO_KEY_ENCRYPTION_KEY=Fernet.generate_key().decode(),
)
from api import main, video_queue as queue, video_plan as plan
from api.db import Base, sync_engine, async_engine, SyncSessionLocal
from api.models import Generation, User, VideoTask
from bot import author, personal

if (sync_engine.dialect.name != "sqlite" or
        Path(sync_engine.url.database).resolve() != (Path(root.name) / "plan.sqlite").resolve()):
    raise RuntimeError("Tests require the isolated SQLite database.")

URL = "https://www.youtube.com/watch?v=jNQXAC9IVRw"


class Test(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        Base.metadata.drop_all(sync_engine)
        Base.metadata.create_all(sync_engine)
        with SyncSessionLocal.begin() as db:
            for uid in ("a", "b"):
                db.add(User(id=uid, google_sub=uid, email=uid+"@example.org", wallet_balance_paise=0))
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app),
            base_url="https://test", headers={"X-User-ID":"a", "X-Internal-Token":token, "X-Beta-Verified":"1"})

        self.identity = httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app),
            base_url="https://test", headers={"X-Internal-Token":token})

    async def asyncTearDown(self):
        await self.identity.aclose()
        await self.client.aclose()
        await async_engine.dispose()

    async def submit(self, kind="book", provider=None, key=None, idem=None, uid="a"):
        body = {"url":URL, "kind":kind, "personal_provider":provider, "personal_consent":bool(provider)}
        headers = {"X-User-ID":uid}
        if key:
            headers["X-Video-Key"] = key
        if idem:
            headers["Idempotency-Key"] = idem
        return await self.client.post("/api/new/generate" if kind == "new" else "/api/generate",
                                      json=body, headers=headers)

    async def left(self):
        return (await self.client.get("/api/me")).json()["video_plan"]["remaining"]

    async def test_public_registration_keeps_private_beta(self):
        path="/api/auth/upsert-user"
        new=dict(email="New@Example.org",google_sub="new",email_verified=True,name="New Learner",referral_code="IGNORED")
        with patch.dict(os.environ,PUBLIC_REGISTRATION="0"):
            self.assertEqual((await self.identity.post(path,json=new)).status_code,403)
            self.assertEqual((await self.identity.post(path,json=dict(new,email="a@example.org",google_sub="a"))).status_code,200)
        with patch.dict(os.environ,PUBLIC_REGISTRATION="1",ADMIN_EMAILS="new@example.org"):
            for fields in (dict(email_verified=False), dict(google_sub=None), dict(email="invalid"),dict(email="n@local.dev")):
                self.assertEqual((await self.identity.post(path,json={**new,**fields})).status_code,403)
            first=await self.identity.post(path,json=new)
            self.assertEqual(first.status_code,200,first.text)
            row=first.json()
            self.assertTrue(row["is_new"] and row["registration_only"])
            again=(await self.identity.post(path,json=new)).json()
            self.assertEqual(again["id"],row["id"])
            self.assertFalse(again["is_new"])
            with SyncSessionLocal() as db:
                pending=db.get(User,row["id"])
                self.assertEqual(pending.email,"new@example.org")
                self.assertFalse(pending.is_admin or pending.wallet_balance_paise or pending.referral_code)
            # Use ordinary app dependencies. Beta permission is checked separately on every request.
            h={"X-User-ID":row["id"]}
            for p in ("/api/me","/api/wallet/transactions"):
                self.assertEqual((await self.client.get(p,headers=h)).status_code,403)
            for p in ("/api/generate","/api/new/generate","/api/pro/order","/api/wallet/order"):
                res=await self.client.post(p,headers=h,json=dict(url=URL,amount_paise=10000))
                self.assertEqual(res.status_code,403,p)
            self.assertEqual((await self.client.get("/api/me")).status_code,200)
            with patch.dict(os.environ,BETA_EMAILS="a@example.org,new@example.org",ADMIN_EMAILS=""):
                promoted=(await self.identity.post(path,json=new)).json()
                self.assertFalse(promoted["registration_only"])
                self.assertEqual(row["id"],promoted["id"])
                self.assertEqual((await self.client.get("/api/me",headers=h)).status_code,200)

    async def test_registration_preserves_account_binding(self):
        path="/api/auth/upsert-user"
        with patch.dict(os.environ,PUBLIC_REGISTRATION="1"):
            for subject,email in (("wrong","a@example.org"), ("a","different@example.org")):
                r=await self.identity.post(path,json=dict(email=email,google_sub=subject,email_verified=True))
                self.assertEqual(r.status_code,409)
            data=dict(email="visitor@example.org",google_sub="visitor",email_verified=True)
            visitor=(await self.identity.post(path,json=data)).json()
            with SyncSessionLocal.begin() as db:
                db.get(User,visitor["id"]).is_banned=True
            self.assertEqual((await self.identity.post(path,json=data)).status_code,403)

    async def test_combined_slots(self):
        self.assertEqual(await self.left(), 3)
        first = await self.submit(idem="same")
        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual((await self.submit("new")).status_code, 200)
        self.assertEqual((await self.submit("mcq")).status_code, 200)
        self.assertEqual((await self.submit("book")).status_code, 429)
        self.assertEqual((await self.submit(idem="same")).json(), first.json())
        self.assertEqual(await self.left(), 0)
        self.assertEqual((await self.submit(uid="b")).status_code, 200)
        job = first.json()["id"]
        self.assertEqual((await self.client.post(f"/api/jobs/{job}/cancel")).status_code, 200)
        self.assertEqual(await self.left(), 1)
        with SyncSessionLocal.begin() as db:
            from datetime import timedelta
            db.query(VideoTask).update({VideoTask.quota_reserved_at: main._ist_day_start_utc() - timedelta(seconds=1)})
        self.assertEqual(await self.left(), 3)

    async def test_disabled_and_consent(self):
        key = "gsk_" + secrets.token_hex(20)
        with patch.dict(os.environ, VIDEO_FREE_PLAN="0"):
            self.assertIsNone((await self.client.get("/api/me")).json()["video_plan"])
            self.assertEqual((await self.submit("new","groq",key)).status_code,400)
        with patch.dict(os.environ, VIDEO_KEY_ENCRYPTION_KEY="broken"):
            self.assertEqual(plan.enabled(),[])
            self.assertEqual((await self.submit("book","groq",key)).status_code,400)
        r = await self.client.post("/api/generate",json={"url":URL, "personal_provider":"groq"},
                                   headers={"X-Video-Key":key})
        self.assertEqual(r.status_code,400)
        self.assertNotIn(key,r.text)
        self.assertEqual(await self.left(),3)

    async def test_service_credentials(self):
        directory = Path(root.name) / "systemd"
        directory.mkdir(exist_ok=True)
        with patch.dict(os.environ, CREDENTIALS_DIRECTORY=str(directory)):
            self.assertEqual(plan.enabled(), [])
            (directory / "video-key").write_bytes(Fernet.generate_key())
            self.assertEqual(plan.enabled(), ["gemini", "groq"])
            job = (await self.submit("new","groq","gsk_" + secrets.token_hex(20))).json()["id"]
            with SyncSessionLocal() as db:
                task, gen = db.get(VideoTask, job), db.get(Generation, job)
                self.assertEqual(plan.unlock(task,gen).provider,"groq")
                (directory / "video-key").write_bytes(Fernet.generate_key())
                with self.assertRaises(personal.PlanError):
                    plan.unlock(task,gen)

    async def test_race(self):
        results = await asyncio.gather(*(self.submit(k) for k in ("book","mcq","new","structured_notes")))
        self.assertEqual(sorted(r.status_code for r in results), [200,200,200,429])

    async def test_duration_both_engines(self):
        for duration in (0, -1, float("nan"), 1800.1):
            with self.assertRaises(personal.PlanError):
                plan.check_duration(duration)
        for kind in ("book", "new"):
            job = (await self.submit(kind)).json()["id"]
            owner, engine = queue.claim(job, time.time())
            with patch("scripts.transcribe_with_frames.run_ytdlp_profiles") as meta, \
                 patch.object(main, "_run_job") as one, patch.object(main, "_run_new_engine_job") as two:
                meta.return_value.stdout = "jNQXAC9IVRw 1801 not_live"
                await queue.execute(job, owner, engine)
                one.assert_not_called()
                two.assert_not_called()
            self.assertEqual(await self.left(), 3)
            with SyncSessionLocal() as db:
                self.assertIn("30 minutes", db.get(Generation,job).error_message)
            job = (await self.submit(kind)).json()["id"]
            with self.assertRaises(personal.PlanError):
                main._price_and_charge(job, kind, 1801, "test", "")
            main._price_and_charge(job, kind, 1800, "test", "")
            main._price_and_charge(job, kind, 1800, "test", "")
            self.assertEqual(await self.left(), 2)
            await self.client.post(f"/api/jobs/{job}/cancel")

    async def test_exact_preview(self):
        main._PREVIEW_CACHE.clear()
        with patch("requests.Session.get") as watch:
            watch.return_value.status_code = 200
            watch.return_value.text = ('{"videoDetails":{"videoId":"jNQXAC9IVRw",'
                                      '"lengthSeconds":"16012","title":"Lecture"}}')
            result = await self.client.post("/api/preview", json={"url": URL})
            self.assertEqual(result.status_code,200)
            self.assertEqual(result.json()["duration_seconds"],16012)
            self.assertEqual(await self.left(),3)
        main._PREVIEW_CACHE.clear()
        with patch("requests.Session.get") as watch, patch("scripts.transcribe_with_frames.fetch_metadata") as fallback, \
             patch("scripts.transcribe_with_frames.run_ytdlp_profiles") as tool:
            watch.return_value.status_code = 200
            watch.return_value.text = '{"videoDetails":{"videoId":"wrong","lengthSeconds":"12","title":"Unrelated"}}'
            fallback.return_value = dict(title="example",id="jNQXAC9IVRw",duration=15)
            tool.return_value.stdout = "jNQXAC9IVRw 1810 not_live"
            self.assertEqual(plan.preview_video(URL)["duration"],1810)
            tool.return_value.stdout = "jNQXAC9IVRw NA is_live"
            self.assertEqual(plan.preview_video(URL)["duration"],0)

    async def test_source_metadata(self):
        with patch("scripts.transcribe_with_frames.run_ytdlp_profiles") as meta:
            meta.return_value.stdout = "jNQXAC9IVRw 1800 not_live"
            self.assertEqual(plan.verify_video(URL),1800)
            for bad in ("missing", "wrongVideo 1200 not_live", "jNQXAC9IVRw 200 is_live",
                        "jNQXAC9IVRw NA not_live", "jNQXAC9IVRw 1801 was_live"):
                meta.return_value.stdout = bad
                with self.assertRaises(personal.PlanError):
                    plan.verify_video(URL)

    @patch.object(plan, "reported_seconds", return_value=2400)
    async def test_personal_only(self, _length):
        for _ in range(3):
            await self.submit()
        for kind, provider, prefix in (("book","groq","gsk_"), ("new","gemini","AIza")):
            key = prefix + secrets.token_hex(22)
            res = await self.submit(kind,provider,key)
            self.assertEqual(res.status_code, 200, res.text)
            self.assertNotIn(key, res.text)
            job = res.json()["id"]
            owner, engine = queue.claim(job, time.time())
            with SyncSessionLocal() as db:
                task, gen = db.get(VideoTask,job), db.get(Generation,job)
                self.assertNotIn(key, task.personal_secret)
                self.assertNotIn(key, repr(plan.unlock(task, gen)))
                gen.user_id = "b"
                with self.assertRaises(personal.PlanError):
                    plan.unlock(task,gen)
                gen.user_id = "a"
                task.secret_expires_at = 1
                with self.assertRaises(personal.PlanError):
                    plan.unlock(task,gen)
            async def fake_run(jid):
                await asyncio.to_thread(main._price_and_charge,jid,kind,7200,"test","")
                await asyncio.to_thread(author._author,"system","prompt")
                with SyncSessionLocal.begin() as db:
                    db.get(Generation, jid).status = "done"
            with patch.object(main, "_run_job",fake_run), patch.object(main,"_run_new_engine_job",fake_run), \
                 patch("requests.Session.post") as call, patch.object(author,"_author_gemini") as shared:
                call.return_value.status_code = 200
                call.return_value.json.return_value = {"choices":[{"message":{"content":"ok"},"finish_reason":"stop"}],
                    "candidates":[{"content":{"parts":[{"text":"ok"}]},"finishReason":"STOP"}]}
                await queue.execute(job,owner,engine)
                shared.assert_not_called()
                self.assertEqual(call.call_count, 1)
                self.assertIn(key, str(call.call_args.kwargs["headers"]))
                self.assertFalse(call.call_args.kwargs["allow_redirects"])
                self.assertIn("api.groq.com/" if provider=="groq" else "googleapis.com/",call.call_args.args[0])
            self.assertIsNone(personal.current.get())
            with SyncSessionLocal() as db:
                self.assertIsNone(db.get(VideoTask,job).personal_secret)
                self.assertEqual(db.get(Generation,job).status,"done")
                self.assertFalse(db.get(Generation,job).was_free)
            self.assertEqual(await self.left(), 0)

    @patch.object(plan, "reported_seconds", return_value=2400)
    async def test_personal_pdf(self, _length):
        from types import SimpleNamespace
        folder = Path(root.name)
        source = "A runner travels east 100 metres and returns. Distance is 200 metres, displacement is zero. "
        (folder / "transcript.txt").write_text(source * 16)
        for provider, prefix in (("gemini","AIza"), ("groq","gsk_")):
            key = prefix + secrets.token_hex(22)
            job = (await self.submit("cheatsheet_refined",provider,key)).json()["id"]
            owner, engine = queue.claim(job,time.time())
            with patch.object(main, "WORK_ROOT",folder), patch.object(main.bot_cache, "has_transcript", return_value=True), \
                 patch.object(main.bot_cache, "slot",return_value=folder), \
                 patch.object(main.bot_cache, "load_meta",return_value=SimpleNamespace(title="Velocity",duration_seconds=2400)), \
                 patch("requests.Session.post") as call:
                text = "## Distance and displacement\n\n" + ("- " + source + "\n") * 6
                call.return_value.status_code = 200
                call.return_value.json.return_value = {"choices":[{"message":{"content":text},"finish_reason":"stop"}],
                    "candidates":[{"content":{"parts":[{"text":text}]},"finishReason":"STOP"}]}
                await queue.execute(job,owner,engine)
                self.assertEqual(call.call_count,1)
                self.assertIn(key, str(call.call_args.kwargs["headers"]))
            with SyncSessionLocal() as db:
                gen = db.get(Generation,job)
                self.assertEqual(gen.status,"done",gen.step)
                self.assertTrue(Path(gen.pdf_path).read_bytes().startswith(b"%PDF"))
                self.assertNotIn(key,gen.markdown)
                self.assertIsNone(db.get(VideoTask,job).personal_secret)
        self.assertEqual(await self.left(),3)

    @patch.object(plan, "reported_seconds", return_value=2400)
    async def test_no_fallback_and_cancellation(self, _length):
        key = "gsk_" + secrets.token_hex(20)
        for provider, value in (("groq",None),(None,key),("gemini",key),("groq","bad")):
            self.assertEqual((await self.submit("book",provider,value)).status_code,400)
        with patch.dict(os.environ, ALLOW_GROQ_BYOK="0"):
            self.assertEqual((await self.submit("book","groq",key)).status_code,400)
        job = (await self.submit("new","groq",key)).json()["id"]
        await self.client.post(f"/api/jobs/{job}/cancel")
        with SyncSessionLocal() as db:
            self.assertIsNone(db.get(VideoTask,job).personal_secret)
        job = (await self.submit("book","groq",key)).json()["id"]
        owner, engine = queue.claim(job,time.time())
        async def fail(jid):
            src = Path(root.name)/"lecture.txt"
            src.write_text("lecture words\n"*1600)
            await asyncio.to_thread(author.author_book,src,None,duration_seconds=3650)
        with patch.object(main,"_run_job",fail), patch("requests.Session.post") as call, \
             patch.object(author,"_author_gemini") as shared, patch.object(author,"_author_groq") as hosted:
            call.return_value.status_code = 401
            await queue.execute(job,owner,engine)
            shared.assert_not_called()
            hosted.assert_not_called()
            self.assertEqual(call.call_count,1)
        with SyncSessionLocal() as db:
            self.assertIsNone(db.get(VideoTask,job).personal_secret)
            self.assertIn("denied",db.get(Generation,job).error_message)
            self.assertNotIn(key,db.get(Generation,job).error_message)
        self.assertEqual(await self.left(),3)

    def give_pro(self, used=0):
        now = int(time.time())
        with SyncSessionLocal.begin() as db:
            db.add(main.pro.ProMembership(id='a'*32,user_id="a",order_id="order_sample",payment_id="pay_sample",
              state="active",starts_at=now-1,expires_at=now+2591999))
            db.flush()
            if used:
                db.add(main.pro.ProUse(job_id="old",membership_id="a"*32,minutes=used,state="spent"))

    async def pro(self, minutes=31, idem="pro", kind="new", **extra):
        body=dict(url=URL, pro_id="a"*32, pro_minutes=minutes, pro_consent=True)
        if kind!="new": body["kind"]=kind
        body.update(extra)
        return await self.client.post("/api/new/generate" if kind=="new" else "/api/generate",
                       json=body,headers={"Idempotency-Key":idem} if idem else {})

    async def info(self):
        return (await self.client.get("/api/me")).json()["video_plan"]["pro"]

    async def test_pro_activation_and_hold(self):
        p=(await self.client.get("/api/public/pricing")).json()["video_plan"]["pro"]
        self.assertEqual((p["minutes"],p["price_paise"],p["days"],p["max_seconds"],p["checkout"]),
                         (1000,10000,30,10800,"closed"))
        for env,k in [('production','rzp_test_demo'),('development','rzp_live_invalid')]:
            with patch.dict(os.environ,APP_ENV=env,PRO_CHECKOUT="test",RAZORPAY_KEY_ID=k,RAZORPAY_KEY_SECRET="dummy"):
                self.assertEqual((await self.client.post("/api/pro/order")).status_code,403)
        with patch.dict(os.environ,APP_ENV="test",PRO_CHECKOUT="test",RAZORPAY_KEY_ID="rzp_test_demo",RAZORPAY_KEY_SECRET="dummy"),patch("razorpay.Client") as make:
            c=make.return_value
            c.order.create.return_value={"id":"order_test","amount":10000,"currency":"INR"}
            order=await self.client.post("/api/pro/order",json={"amount":1})
            self.assertEqual(order.json()["amount_paise"],10000)
            self.assertEqual((await self.client.post("/api/pro/order")).json(),order.json())
            c.order.create.assert_called_once()
            data=dict(razorpay_order_id="order_test",razorpay_payment_id="pay_test",razorpay_signature="mock")
            path="/api/pro/verify"
            self.assertEqual((await self.client.post(path,json=data,headers={"X-User-ID":"b"})).status_code,404)
            c.utility.verify_payment_signature.side_effect=ValueError("bad signature")
            self.assertEqual((await self.client.post(path,json=data)).status_code,400)
            c.utility.verify_payment_signature.side_effect=None
            valid=dict(id="pay_test",order_id="order_test",currency="INR",amount=10000,amount_refunded=0,
                status="captured",captured=True)
            for delta in [dict(amount=1),dict(status="authorized"),dict(order_id="order_other"),
                          dict(amount_refunded=1),dict(currency="USD")]:
                c.payment.fetch.return_value={**valid,**delta}
                self.assertEqual((await self.client.post(path,json=data)).status_code,409)
                self.assertNotIn("id",await self.info())
            c.payment.fetch.return_value=valid
            self.assertEqual((await self.client.post(path,json=data)).json(),{"already":False})
            info=await self.info()
            self.assertEqual(info["expires_at"]-info["starts_at"],30*86400)
            self.assertEqual(info["remaining"],1000)
            self.assertTrue(info["refundable"])
            self.assertEqual((await self.client.post(path,json=data)).json(),{"already":True})
            self.assertEqual((await self.client.post("/api/pro/order")).status_code,409)
            self.assertEqual(info,await self.info())
            self.assertEqual(self.balance(),0)

    async def test_pro_options(self):
        self.assertEqual((await self.pro()).status_code,409)
        self.give_pro()
        self.assertEqual((await self.pro(30)).status_code,409)
        for extra in [dict(pro_consent=False),dict(personal_provider="groq"),dict(wallet_consent=True),
                      dict(idem=None)]:
            self.assertEqual((await self.pro(**extra)).status_code,400)
        for amount in [181,0,1.2,False]:
            self.assertEqual((await self.pro(amount)).status_code,422)
        self.assertEqual((await self.pro(pro_id="c"*32)).status_code,409)
        self.assertEqual((await self.info())["remaining"],1000)
        for _ in range(3): self.assertEqual((await self.submit()).status_code,200)
        job=(await self.pro(30)).json()["id"]
        self.assertEqual((await self.execute_wallet(job,1800))["billing"]["pro_state"],"spent")
        self.assertEqual((await self.info())["remaining"],970)
        self.assertEqual(await self.left(),0)

    async def test_pro_legacy_and_new(self):
        self.fund()
        self.give_pro()
        for kind,seconds,amount in [("book",1801,31),("new",10800,180)]:
            r=await self.pro(amount,kind,kind)
            self.assertEqual(r.status_code,200,r.text)
            self.assertEqual((await self.pro(amount,kind,kind)).json(),r.json())
            self.assertEqual((await self.pro(47,kind,kind)).status_code,409)
            item=await self.execute_wallet(r.json()["id"],seconds)
            self.assertEqual(item["billing"]["pro_state"],"spent")
            self.assertEqual(item["billing"]["pro_minutes"],amount)
        self.assertEqual((await self.info())["remaining"],789)
        self.assertFalse((await self.info())["refundable"])
        self.assertEqual(self.balance(),1000)
        self.assertEqual(await self.left(),3)

    async def test_pro_reserve_race_expiry_and_release(self):
        self.give_pro(965)
        results=await asyncio.gather(self.pro(idem="one"),self.pro(idem="two"))
        self.assertEqual(sorted(x.status_code for x in results),[200,409])
        job=next(r.json()["id"] for r in results if r.status_code==200)
        self.assertEqual((await self.info())["remaining"],4)
        await self.execute_wallet(job,1801,"retry")
        self.assertEqual((await self.info())["remaining"],4)
        self.assertEqual((await self.client.post("/api/jobs/"+job+"/cancel")).status_code,200)
        self.assertEqual((await self.info())["remaining"],35)
        with SyncSessionLocal.begin() as s:
            s.get(main.pro.ProMembership,"a"*32).expires_at=int(time.time())
        self.assertNotIn("id",await self.info())
        self.assertEqual((await self.pro(idem="late")).status_code,409)

    async def test_pro_failures_and_keys(self):
        self.give_pro()
        for i,duration in enumerate([1800,1900,10801,1859]):
            job=(await self.pro(idem=str(i))).json()["id"]
            item=await self.execute_wallet(job,duration,"fail")
            self.assertEqual(item["billing"]["pro_state"],"released")
            self.assertEqual((await self.info())["remaining"],1000)
        for provider,prefix in [("groq","gsk_"),("gemini","AIza")]:
            job=(await self.submit("new",provider,prefix+secrets.token_hex(22))).json()["id"]
            item=await self.execute_wallet(job,10801)
            self.assertEqual(item["status"]["state"],"error")
            self.assertEqual((await self.info())["remaining"],1000)
        self.assertEqual(await self.left(),3)

    def balance(self):
        with SyncSessionLocal() as db:
            return db.get(User,"a").wallet_balance_paise

    def fund(self, paise=1000):
        with SyncSessionLocal.begin() as db:
            db.get(User,"a").wallet_balance_paise=paise

    async def wallet(self, amount=200, kind="new", idem="wallet", **extra):
        body=dict(url=URL, wallet_quote_paise=amount, wallet_consent=True)
        if kind != "new":
            body["kind"]=kind
        body.update(extra)
        return await self.client.post("/api/new/generate" if kind=="new" else "/api/generate",
            json=body,headers={"Idempotency-Key":idem} if idem else {})

    async def execute_wallet(self, job, seconds, outcome="success"):
        owner,engine=queue.claim(job,time.time())
        async def authoring(job_id):
            # The transcript finishes early. Billing must use the verified video duration.
            for _ in range(2):
                await asyncio.to_thread(main._price_and_charge,job_id,"cheatsheet",17,"Example","")
            if outcome=="retry":
                raise TimeoutError("network timeout")
            if outcome=="fail":
                raise ValueError("invalid PDF")
            with SyncSessionLocal.begin() as db:
                db.get(Generation,job_id).status="done"
        target="_run_new_engine_job" if engine=="new" else "_run_job"
        with patch.object(main, target, authoring),patch.object(plan,"reported_seconds",return_value=seconds):
            await queue.execute(job,owner,engine)
        self.assertIsNone(plan.verified_seconds.get())
        return (await self.client.get("/api/jobs/"+job)).json()

    async def test_wallet_preview_and_private_gate(self):
        main._PREVIEW_CACHE.clear()
        with patch.object(plan,"preview_video",return_value=dict(id="jNQXAC9IVRw",title="Example",duration=1801)):
            r=await self.client.post("/api/preview",json={"url":URL})
            self.assertEqual(r.json()["cost_paise"],dict(cheatsheet=200,book=400))
        main._PREVIEW_CACHE.clear()
        self.assertTrue((await self.client.get("/api/me")).json()["video_plan"]["wallet_enabled"])
        self.assertEqual((await self.client.get("/api/me",headers={"X-Beta-Verified":"0"})).status_code,403)
        self.assertEqual((await self.client.post("/api/wallet/order",json={"amount_paise":10000})).status_code,403)
        self.assertEqual((await self.client.post("/api/wallet/verify",json={})).status_code,403)
        with patch.dict(os.environ,VIDEO_WALLET="0"):
            self.assertEqual((await self.wallet()).status_code,403)
            self.assertFalse((await self.client.get("/api/me")).json()["video_plan"]["wallet_enabled"])
        self.assertEqual(await self.left(),3)

    async def test_wallet_consent_and_conflicts(self):
        self.assertEqual((await self.wallet()).status_code,402)
        self.fund()
        self.assertEqual((await self.wallet(wallet_consent=False)).status_code,400)
        self.assertEqual((await self.wallet(idem=None)).status_code,400)
        self.assertEqual((await self.wallet(personal_consent=True,personal_provider="gemini")).status_code,400)
        for amount in (-1,0,True,1.5,"100"):
            self.assertEqual((await self.wallet(amount)).status_code,422)
        first=await self.wallet()
        self.assertEqual(first.status_code,200,first.text)
        self.assertEqual(first.json(),(await self.wallet()).json())
        self.assertEqual((await self.wallet(100)).status_code,409)
        self.assertEqual((await self.submit("new",idem="wallet")).status_code,409)
        self.assertEqual(await self.left(),3)
        self.assertEqual(self.balance(),1000)

    async def test_wallet_long_and_book_slab_both_engines(self):
        self.fund(700)
        for kind,seconds,price in [("new",1801,200),("book",3600,400)]:
            job=(await self.wallet(price,kind,kind)).json()["id"]
            result=await self.execute_wallet(job,seconds)
            self.assertEqual(result["billing"]["state"],"paid",result)
            self.assertEqual(result["billing"]["cost_paise"],price)
            with SyncSessionLocal() as db:
                self.assertIsNone(db.get(VideoTask,job).quota_reserved_at)
                self.assertFalse(db.get(Generation,job).was_free)
            self.assertEqual((await self.wallet(price,kind,kind)).json()["id"],job)
        self.assertEqual(self.balance(),100)
        self.assertEqual(await self.left(),3)
        self.assertEqual(len((await self.client.get("/api/wallet/transactions")).json()),2)

    async def test_exhausted_choose_wallet_or_key(self):
        self.fund()
        for n in range(3):
            self.assertEqual((await self.submit("new")).status_code,200)
        self.assertEqual((await self.submit()).status_code,429)
        self.assertEqual(self.balance(),1000)
        for provider,prefix in [("gemini","AIza"),("groq","gsk_")]:
            r=await self.submit("new",provider,prefix+secrets.token_hex(20))
            self.assertEqual(r.status_code,200)
        job=(await self.wallet(100)).json()["id"]
        self.assertEqual((await self.execute_wallet(job,1800))["billing"]["state"],"paid")
        self.assertEqual(await self.left(),0)
        self.assertEqual(self.balance(),900)

    async def test_no_debit_for_stale_or_free_quote(self):
        self.fund()
        for i,(seconds,amount) in enumerate([(1800,100),(1801,100),(3601,200),(0,200),(float("nan"),200)]):
            job=(await self.wallet(amount,idem=str(i))).json()["id"]
            result=await self.execute_wallet(job,seconds)
            self.assertEqual(result["status"]["state"],"error",result)
            self.assertEqual(self.balance(),1000)
        self.assertEqual(await self.left(),3)
        self.assertEqual((await self.client.get("/api/wallet/transactions")).json(),[])

    async def test_wallet_retry_refund_and_cancellation(self):
        self.fund()
        for i,end in enumerate(("cancel","fail","success")):
            job=(await self.wallet(idem=str(i))).json()["id"]
            await self.execute_wallet(job,2000,"retry")
            self.assertEqual(self.balance(),800)
            if end=="cancel":
                self.assertEqual((await self.client.post("/api/jobs/"+job+"/cancel")).status_code,200)
                self.assertEqual((await self.client.post("/api/jobs/"+job+"/cancel")).status_code,409)
            else:
                with SyncSessionLocal.begin() as db:
                    db.get(VideoTask,job).next_attempt_at=0
                await self.execute_wallet(job,2000,end)
            self.assertEqual(self.balance(),800 if end=="success" else 1000)
        history=(await self.client.get("/api/wallet/transactions")).json()
        self.assertEqual(sorted(tx["amount_paise"] for tx in history),[-200,-200,-200,200,200])
        self.assertEqual(await self.left(),3)

    async def test_wallet_balance_rechecked_before_spend(self):
        self.fund(200)
        jobs=[(await self.wallet(idem=str(i))).json()["id"] for i in range(2)]
        for job in jobs:
            await self.execute_wallet(job,1801)
        self.assertEqual(self.balance(),0)
        self.assertEqual(len((await self.client.get("/api/wallet/transactions")).json()),1)
        with SyncSessionLocal() as db:
            self.assertEqual(db.get(Generation,jobs[1]).status,"error")
        self.assertEqual(await self.left(),3)

    async def test_pro_delivery_and_retry_safety(self):
        from types import SimpleNamespace
        self.fund()
        self.give_pro()
        folder=Path(root.name)
        body="A runner travels 100 metres east and then returns to the starting point. The total distance is 200 metres, but the displacement is zero. "
        (folder/"transcript.txt").write_text(body*14)
        text="## Distance and displacement\n\n"+("- "+body+"\n")*9
        job=(await self.pro(31,"delivery","cheatsheet_refined")).json()["id"]
        owner,engine=queue.claim(job,time.time())
        with patch.object(main,"WORK_ROOT",folder), patch.object(main.bot_cache,"has_transcript",return_value=True), \
             patch.object(main.bot_cache,"slot",return_value=folder), \
             patch.object(main.bot_cache,"load_meta",return_value=SimpleNamespace(title="Velocity",duration_seconds=1775)), \
             patch.object(plan,"reported_seconds",return_value=1801), \
             patch.object(main,"author_refined_cheatsheet",return_value=text):
            await queue.execute(job,owner,engine)
        report=(await self.client.get("/api/jobs/"+job)).json()
        self.assertEqual(report["status"]["state"],"done",report)
        self.assertEqual(report["billing"]["cost_paise"],0)
        self.assertEqual(report["billing"]["pro_state"],"spent")
        pdf=await self.client.get("/api/files/"+job+"/pdf")
        self.assertTrue(pdf.content.startswith(b"%PDF-"))
        self.assertEqual(self.balance(),1000)
        self.assertEqual((await self.info())["remaining"],969)
        self.assertEqual(await self.left(),3)
        self.assertEqual((await self.pro(31,"delivery","cheatsheet_refined")).json()["id"],job)
        self.assertEqual(self.balance(),1000)
        self.assertEqual((await self.info())["remaining"],969)

    async def test_pro_return_to_free_and_retry_once(self):
        self.give_pro()
        days=[(await self.submit()).json()["id"] for _ in range(3)]
        short=(await self.pro(30)).json()["id"]
        await self.client.post("/api/jobs/"+days[0]+"/cancel")
        receipt=await self.execute_wallet(short,1800)
        self.assertEqual(receipt["billing"]["state"],"free")
        self.assertEqual(receipt["billing"]["pro_state"],"released")
        self.assertEqual(await self.left(),0)
        self.assertEqual((await self.info())["remaining"],1000)
        job=(await self.pro(90,"extra")).json()["id"]
        await self.execute_wallet(job,5400,"retry")
        self.assertEqual((await self.info())["remaining"],910)
        with SyncSessionLocal.begin() as db:
            db.get(VideoTask,job).next_attempt_at=0
        receipt=await self.execute_wallet(job,5400,"success")
        self.assertEqual(receipt["billing"]["state"],"pro")
        self.assertEqual(receipt["billing"]["pro_state"],"spent")
        self.assertEqual((await self.info())["remaining"],910)

    async def test_pro_refund_window_and_final_minutes(self):
        self.give_pro()
        self.assertTrue((await self.info())["refundable"])
        with SyncSessionLocal.begin() as db:
            db.get(main.pro.ProMembership,"a"*32).starts_at=int(time.time())-7*86400
        self.assertFalse((await self.info())["refundable"])
        for i, amount in enumerate([180,180,180,180,180,100]):
            job=(await self.pro(amount,str(i))).json()["id"]
            state=await self.execute_wallet(job,60*amount)
            self.assertEqual(state["billing"]["pro_state"],"spent")
        self.assertEqual((await self.info())["remaining"],0)
        self.assertEqual((await self.pro(31,"over")).status_code,409)
        self.assertEqual(await self.left(),3)

    async def test_wallet_delivery_and_retry_safety(self):
        from types import SimpleNamespace
        self.fund()
        folder=Path(root.name)
        body="A runner travels 100 metres east and then returns to the starting point. The total distance is 200 metres, but the displacement is zero. "
        (folder/"transcript.txt").write_text(body*14)
        text="## Distance and displacement\n\n"+("- "+body+"\n")*9
        job=(await self.wallet(200,"cheatsheet_refined","delivery")).json()["id"]
        owner,engine=queue.claim(job,time.time())
        with patch.object(main,"WORK_ROOT",folder), patch.object(main.bot_cache,"has_transcript",return_value=True), \
             patch.object(main.bot_cache,"slot",return_value=folder), \
             patch.object(main.bot_cache,"load_meta",return_value=SimpleNamespace(title="Velocity",duration_seconds=1775)), \
             patch.object(plan,"reported_seconds",return_value=1801), \
             patch.object(main,"author_refined_cheatsheet",return_value=text):
            await queue.execute(job,owner,engine)
        report=(await self.client.get("/api/jobs/"+job)).json()
        self.assertEqual(report["status"]["state"],"done",report)
        self.assertEqual(report["billing"]["cost_paise"],200)
        pdf=await self.client.get("/api/files/"+job+"/pdf")
        self.assertTrue(pdf.content.startswith(b"%PDF-"))
        self.assertEqual(self.balance(),800)
        self.assertEqual(await self.left(),3)
        self.assertEqual((await self.wallet(200,"cheatsheet_refined","delivery")).json()["id"],job)
        self.assertEqual(self.balance(),800)

    async def test_exact_free_limit_and_paid_concurrency(self):
        self.fund(200)
        job=(await self.submit("new")).json()["id"]
        result=await self.execute_wallet(job,1800)
        self.assertEqual(result["billing"]["state"], "free")
        self.assertEqual(self.balance(),200)
        self.assertEqual(await self.left(),2)
        first,replay=await asyncio.gather(self.wallet(),self.wallet())
        self.assertEqual(first.status_code,200)
        self.assertEqual(first.json(),replay.json())
        job=first.json()["id"]
        self.assertEqual((await self.client.post("/api/jobs/"+job+"/cancel")).status_code,200)
        self.assertEqual(self.balance(),200)
        self.assertEqual(await self.left(),2)


try:
    unittest.main(verbosity=2)
finally:
    sync_engine.dispose()
    root.cleanup()
