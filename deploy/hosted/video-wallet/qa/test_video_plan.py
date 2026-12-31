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

    async def asyncTearDown(self):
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

    async def test_personal_only(self):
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

    async def test_personal_pdf(self):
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

    async def test_no_fallback_and_cancellation(self):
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
