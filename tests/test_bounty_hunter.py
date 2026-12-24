import asyncio
import importlib.util
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

file_path=Path(__file__).resolve().parents[1]/"crypto"/"bounty_hunter.py"
spec=importlib.util.spec_from_file_location("bounty_hunter",file_path)
b=importlib.util.module_from_spec(spec)
spec.loader.exec_module(b)

class BountyTests(unittest.TestCase):
    def test_immunefi_live_only(self):
        rows=b.immunefi_rows([
            {"slug":"live","project":"Live","maxBounty":"$250,000","isPaused":False},
            {"slug":"paused","isPaused":True},
            {"slug":"expired","endDate":"2020-01-01T00:00:00Z"}])
        self.assertEqual(len(rows),1)
        self.assertEqual(rows[0]["reward_max_usd"],250000)

    def test_github_ids_use_canonical_case(self):
        rows=b.github_rows({"items":[{"html_url":"https://github.com/Acme/Issues/issues/42","title":"Bounty"}]})
        self.assertEqual(rows[0]["id"],"github:acme/issues/issues/42")

    def older_database(self,folder,rows=1):
        path=str(Path(folder)/"bounties.db")
        con=b.database(path)
        con.executemany("INSERT INTO opportunities VALUES (?,?,?,?,?,?,?,?)",[
            ("github:Acme/Widgets/issues/%d"%n,"github","Bounty: $50","https://github.com/Acme/Widgets/issues/%d"%n,
             50,"listed_not_validated","2026-11-01T00:00:00+00:00","2026-11-20T00:00:00+00:00") for n in range(rows)])
        con.commit()
        con.close()
        return path

    def test_two_commands_can_open_an_older_database_at_once(self):
        with tempfile.TemporaryDirectory() as folder:
            path=self.older_database(folder,rows=50)
            real,begun=b.canonical_github_ids,threading.Barrier(2,timeout=1)
            def both_reading(con):
                """Wait for the other command to get this far too. Only without the write lock can it."""
                try: begun.wait()
                except threading.BrokenBarrierError: pass
                return real(con)
            errors=[]
            def open_it():
                try: b.database(path).close()
                except sqlite3.Error as e: errors.append(e)
            with patch.object(b,"canonical_github_ids",both_reading):
                threads=[threading.Thread(target=open_it) for _ in range(2)]
                for t in threads: t.start()
                for t in threads: t.join()
            self.assertEqual(errors,[])
            self.assertTrue(begun.broken)  # they were never both past the lock
            con=b.database(path)
            self.assertEqual(con.execute("SELECT COUNT(*),SUM(id=lower(id)) FROM opportunities").fetchone(),(50,50))
            con.close()

    def test_a_failed_migration_changes_nothing_and_releases_the_database(self):
        with tempfile.TemporaryDirectory() as folder:
            path=self.older_database(folder)
            def fails(con):
                con.execute("DELETE FROM opportunities")
                raise RuntimeError("stopped")
            with patch.object(b,"canonical_github_ids",fails), self.assertRaises(RuntimeError):
                b.database(path)
            other=sqlite3.connect(path,timeout=0)
            other.execute("BEGIN IMMEDIATE")  # nobody holds it
            self.assertEqual(other.execute("SELECT id FROM opportunities").fetchall(),[("github:Acme/Widgets/issues/0",)])
            other.close()

    def test_mixed_case_ids_from_an_older_database_merge_into_one_row(self):
        # Before IDs were lowercased they kept the URL's case. A rescan must update that row,
        # not add a second one, and the listing's history must survive.
        cols="id,platform,title,url,reward_max_usd,status,first_seen,last_seen"
        with tempfile.TemporaryDirectory() as folder:
            path=str(Path(folder)/"bounties.db")
            con=b.database(path)
            con.executemany("INSERT INTO opportunities VALUES (?,?,?,?,?,?,?,?)",[
                ("github:Acme/Widgets/issues/7","github","Bounty: $50","https://github.com/Acme/Widgets/issues/7",
                 50,"listed_not_validated","2026-11-01T00:00:00+00:00","2026-11-20T00:00:00+00:00"),
                ("github:acme/Widgets/issues/7","github","Bounty: $60","https://github.com/acme/Widgets/issues/7",
                 60,"listed_not_validated","2026-11-05T00:00:00+00:00","2026-11-25T00:00:00+00:00"),
                ("github:Acme/Gears/issues/2","github","Bounty: $20","https://github.com/Acme/Gears/issues/2",
                 20,"listed_not_validated","2026-11-02T00:00:00+00:00","2026-11-03T00:00:00+00:00"),
                ("immunefi:Example","immunefi","Example",None,1000,"live","2026-11-01T00:00:00+00:00",
                 "2026-11-01T00:00:00+00:00")])
            con.commit()
            con.close()
            con=b.database(path)
            got={r[0]:r for r in con.execute("SELECT "+cols+" FROM opportunities")}
            self.assertEqual(sorted(got),["github:acme/gears/issues/2","github:acme/widgets/issues/7","immunefi:Example"])
            widgets=got["github:acme/widgets/issues/7"]
            # Details from the most recently seen row; the earliest first_seen and latest last_seen.
            self.assertEqual(widgets[2:5],("Bounty: $60","https://github.com/acme/Widgets/issues/7",60))
            self.assertEqual(widgets[6:],("2026-11-01T00:00:00+00:00","2026-11-25T00:00:00+00:00"))
            self.assertEqual(got["github:acme/gears/issues/2"][6:],("2026-11-02T00:00:00+00:00","2026-11-03T00:00:00+00:00"))
            self.assertEqual(b.canonical_github_ids(con),0)  # already canonical: nothing to do
            b.save(con,"github",b.github_rows({"items":[
                {"html_url":"https://github.com/Acme/Widgets/issues/7","title":"Bounty: $75"}]}))
            rows=con.execute("SELECT "+cols+" FROM opportunities WHERE id LIKE 'github:acme/widgets/%'").fetchall()
            con.close()
            self.assertEqual(len(rows),1)
            self.assertEqual(rows[0][4],75)
            self.assertEqual(rows[0][6],"2026-11-01T00:00:00+00:00")
            self.assertEqual(b.CryptoBountyHunter(db_path=path).get_earnings_report()["listed_opportunities"],3)

    def test_directory_hints_are_allowlisted_deduplicated_and_metadata_only(self):
        data={"programs":[
            {"name":"Example","url":"https://hackerone.com/example","bounty":True,"domains":["not-exported.example"]},
            {"name":"Duplicate","url":"https://hackerone.com/example/","bounty":True},
            {"name":"No bounty","url":"https://bugcrowd.com/no-bounty","bounty":False},
            {"name":"Spoof","url":"https://hackerone.com.evil.example/fake","bounty":True},
            {"name":"Userinfo","url":"https://hackerone.com@evil.example/fake","bounty":True},
            {"name":"Traversal","url":"https://hackenproof.com/a/../b","bounty":True},
            {"name":"Other","url":"https://hackenproof.com/example/program","bounty":True}]}
        result=b.program_directory(data)
        self.assertEqual(result["listed_hints"],2)
        self.assertEqual(result["platform_counts"]["hackerone"],1)
        self.assertEqual(result["platform_counts"]["hackenproof"],1)
        self.assertTrue(all(r["advertised_max_usd"] is None for r in result["review_rows"]))
        self.assertTrue(all("domains" not in r for r in result["review_rows"]))
        with self.assertRaises(ValueError):
            b.program_directory({"unexpected":[]})

    def test_directory_caps_each_platform_and_keeps_counts(self):
        data={"programs":[{"name":"Example","url":"https://hackerone.com/program-%d"%i,"bounty":True}
                          for i in range(b.DIRECTORY_LIMIT_PER_PLATFORM+2)]}
        result=b.program_directory(data)
        self.assertTrue(result["truncated"])
        self.assertEqual(result["listed_hints"],b.DIRECTORY_LIMIT_PER_PLATFORM+2)
        self.assertEqual(len(result["review_rows"]),b.DIRECTORY_LIMIT_PER_PLATFORM)

    def test_github_unknown_reward(self):
        rows=b.github_rows({"items":[
            {"html_url":"https://github.com/a/b/issues/1","title":"Crypto bounty","body":"Open issue"},
            {"html_url":"https://github.com/a/b/issues/2","title":"Bounty: $150","body":""},
            {"html_url":"https://github.com/a/b/issues/3","title":"Revenue dashboard","body":"Bounty: $850 is mentioned in a different status report."},
            {"html_url":"https://github.com/a/b/issues/4","title":"[Bounty $3k] Research","body":""}]})
        self.assertIsNone(rows[0]["reward_max_usd"])
        self.assertEqual(rows[1]["reward_max_usd"],150)
        self.assertIsNone(rows[2]["reward_max_usd"])
        self.assertEqual(rows[3]["reward_max_usd"],3000)

    def test_fail_closed_and_db(self):
        with tempfile.TemporaryDirectory() as folder:
            path=str(Path(folder)/"bounties.db")
            con=b.database(path)
            rows=b.immunefi_rows([{"slug":"example","maxBounty":1000}])
            b.save(con,"immunefi",rows)
            b.save(con,"immunefi",rows)
            self.assertEqual(con.execute("SELECT count(*) FROM opportunities").fetchone()[0],1)
            con.close()
            hunter=b.CryptoBountyHunter(db_path=path)
            self.assertEqual(hunter.get_earnings_report()["verified_earnings_usd"],0.0)
            status=asyncio.run(hunter.execute_bounty_collection("immunefi:example"))
            self.assertEqual(status["status"],"not_implemented_approval_required")
            with self.assertRaises(RuntimeError):
                asyncio.run(hunter.process_payment(rows[0],"unverified"))

class ScanLoopTests(unittest.TestCase):
    """The GitHub search loop against a local stand-in server: no external network."""
    def scan(self,exclude_repos):
        import os
        import socket
        from unittest import mock
        from aiohttp import web
        calls,state=[],{"limited":False}
        def items(start,n):
            return [{"html_url":"https://github.com/o/r/issues/%d"%i,"title":"Bounty: $100 task %d"%i,"body":"",
                     "labels":[{"name":"bounty"}],"comments":0,"assignees":[]} for i in range(start,start+n)]
        async def search(request):
            q,page=request.query["q"],int(request.query.get("page","1"))
            calls.append((q,page))
            if q.startswith('is:issue is:open "steps to solve"'):
                if " -repo:" in q: return web.json_response({"message":"Validation Failed"},status=422)
                return web.json_response({"total_count":1,"incomplete_results":False,"items":items(1,1)})
            if "label:bounty" in q:
                if not state["limited"]:
                    state["limited"]=True
                    return web.json_response({"message":"limit"},status=403,
                                             headers={"X-RateLimit-Remaining":"0","X-RateLimit-Reset":"0"})
                return web.json_response({"total_count":1,"incomplete_results":False,"items":items(2,1)})
            if '"bounty" in:title' in q:
                return web.json_response({"total_count":350,"incomplete_results":False,"items":items(1000+page*100,100)})
            return web.json_response({"total_count":0,"incomplete_results":False,"items":[]})
        async def immunefi(request):
            return web.json_response([])
        async def directory(request):
            return web.json_response({"programs":[{"name":"Test program","url":"https://hackerone.com/example","bounty":True}]})
        async def scenario(db):
            app=web.Application()
            app.router.add_get("/search",search)
            app.router.add_get("/immunefi",immunefi)
            app.router.add_get("/directory",directory)
            runner=web.AppRunner(app)
            await runner.setup()
            sock=socket.socket()
            sock.bind(("127.0.0.1",0))
            port=sock.getsockname()[1]
            await web.SockSite(runner,sock).start()
            try:
                with mock.patch.object(b,"GITHUB","http://127.0.0.1:%d/search"%port), \
                     mock.patch.object(b,"IMMUNEFI","http://127.0.0.1:%d/immunefi"%port), \
                     mock.patch.object(b,"PROGRAM_DIRECTORY","http://127.0.0.1:%d/directory"%port), \
                     mock.patch.object(b,"SEARCH_SPACING_SECONDS",0):
                    hunter=b.CryptoBountyHunter(db_path=db,exclude_repos=exclude_repos)
                    return await hunter.scan_bounty_platforms()
            finally:
                await runner.cleanup()
        env={k:v for k,v in os.environ.items() if k not in ("GITHUB_TOKEN","GH_TOKEN")}
        with tempfile.TemporaryDirectory() as folder, mock.patch.dict(os.environ,env,clear=True):
            result=asyncio.run(scenario(str(Path(folder)/"b.db")))
        return result,calls

    def test_query_stats_exclusion_fallback_and_rate_limit_reset(self):
        result,calls=self.scan(["noise/one","noise/two"])
        stats={s["name"]:s for s in result["query_stats"]}
        self.assertEqual(list(stats),["algora_comments","bounty_label","bounty_title","bounty_crypto","opire_comments"])
        self.assertEqual(stats["opire_comments"]["total_count"],0)
        self.assertEqual((stats["algora_comments"]["excluded_repos"],stats["algora_comments"]["fetched"]),(0,1))
        self.assertEqual((stats["bounty_label"]["excluded_repos"],stats["bounty_label"]["fetched"]),(2,1))
        self.assertEqual((stats["bounty_title"]["fetched"],stats["bounty_title"]["total_count"],
                          stats["bounty_title"]["truncated"]),(300,350,True))
        self.assertEqual(stats["bounty_crypto"]["total_count"],0)
        self.assertIn("github: query 1 rejected its exclusions (422); ran without them",result["source_errors"])
        self.assertIn("github: query 3 truncated at 300 of 350 results",result["source_errors"])
        algora=[q for q,_ in calls if q.startswith('is:issue is:open "steps to solve"')]
        self.assertEqual([" -repo:" in q for q in algora],[True,False])
        self.assertEqual(sum("label:bounty" in q for q,_ in calls),2,"retried once after the reset")
        self.assertEqual(result["excluded_repos"],["noise/one","noise/two"])
        self.assertEqual((stats["algora_comments"]["excluded"],stats["bounty_label"]["excluded"]),
                         ([],["noise/one","noise/two"]))
        self.assertEqual(result["discovered"],302)
        self.assertEqual(result["additional_security_catalog"]["platform_counts"]["hackerone"],1)
        self.assertEqual(len(result["top"]),302)

    def test_only_exclusions_a_query_ran_with_are_reported_as_applied(self):
        configured=["noise/r%d"%i for i in range(b.MAX_EXCLUDED_PER_QUERY+1)]
        result,_=self.scan(configured)
        self.assertEqual(result["exclusions_configured"],configured)
        self.assertEqual(result["excluded_repos"],configured[:b.MAX_EXCLUDED_PER_QUERY])
        stats={s["name"]:s for s in result["query_stats"]}
        self.assertEqual(stats["algora_comments"]["excluded"],[])  # rejected (422): ran without them
        self.assertEqual(stats["bounty_title"]["excluded"],configured[:b.MAX_EXCLUDED_PER_QUERY])
