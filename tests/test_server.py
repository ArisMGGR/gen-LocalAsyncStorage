"""Server endpoint tests, run against the ASGI app in-process.

Run from the project root with ``python -m unittest discover tests``. Skipped
when fastapi isn't installed (it's only needed on the server machine).
"""

from __future__ import annotations

import asyncio
import hashlib
import importlib
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

try:
    import fastapi  # noqa: F401
    import httpx
except ImportError:  # client-only install
    httpx = None

KEY = "test-key-" + "x" * 24


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _headers(data: bytes, length: int | None = None, mtime: float | str | None = None) -> dict:
    return {
        "X-Content-SHA256": _sha(data),
        "X-Mtime": str(time.time() if mtime is None else mtime),
        "Content-Length": str(len(data) if length is None else length),
    }


@unittest.skipIf(httpx is None, "fastapi is not installed")
class ServerTest(unittest.TestCase):
    max_total_bytes = 100

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.data_dir = Path(self._tmp.name) / "data"
        env = {
            "STORAGE_SERVER_CONFIG": str(Path(self._tmp.name) / "absent.toml"),
            "STORAGE_API_KEY": KEY,
            "STORAGE_DATA_DIR": str(self.data_dir),
            "STORAGE_LOG_DIR": str(self.data_dir / "logs"),
            "STORAGE_MAX_TOTAL_BYTES": str(self.max_total_bytes),
            # Blank counts as unset, so limits exported in the shell don't leak in.
            "STORAGE_MAX_FILE_BYTES": "",
            "STORAGE_MAX_CONCURRENT_UPLOADS": "",
            "STORAGE_UPLOAD_TIMEOUT": "",
            "STORAGE_REQUIRE_EXISTING_DATA": "",
        }
        self._saved_env = {k: os.environ.get(k) for k in env}
        os.environ.update(env)
        # server.main builds its app, database and limits at import: reload it
        # so every test starts from an empty store.
        for name in ("server.main", "server.auth"):
            sys.modules.pop(name, None)
        self.main = importlib.import_module("server.main")

    def tearDown(self) -> None:
        self.main.db._conn.close()
        for name in ("server.main", "server.auth"):
            sys.modules.pop(name, None)
        for k, v in self._saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self._tmp.cleanup()

    def run_client(self, scenario, key: str | bytes = KEY):
        """Run ``scenario(client)`` on a fresh event loop and return its result."""

        async def go():
            transport = httpx.ASGITransport(app=self.main.app)
            async with httpx.AsyncClient(
                transport=transport, base_url="http://test", headers={"X-API-Key": key}
            ) as client:
                return await scenario(client)

        return asyncio.run(go())

    @staticmethod
    async def upload(client, path: str, data: bytes):
        return await client.put(
            "/upload", params={"path": path}, content=data, headers=_headers(data)
        )

    # -- moves and uploads in flight (F-001) --

    def test_move_onto_a_name_being_uploaded_is_refused(self):
        async def scenario(c):
            self.assertEqual((await self.upload(c, "b", b"bee")).status_code, 200)
            gate = asyncio.Event()

            async def slow_body():
                yield b"new"
                await gate.wait()

            up = asyncio.create_task(
                c.put("/upload", params={"path": "a"}, content=slow_body(),
                      headers=_headers(b"new"))
            )
            await asyncio.sleep(0.1)  # the upload has claimed "a" and is streaming
            moved = await c.post("/move", params={"src": "b", "dst": "a"})
            gate.set()
            uploaded = await up
            b = await c.get("/download", params={"path": "b"})
            a = await c.get("/download", params={"path": "a"})
            return moved, uploaded, b, a

        moved, uploaded, b, a = self.run_client(scenario)
        self.assertEqual(moved.status_code, 409)
        self.assertEqual(uploaded.status_code, 200)
        self.assertEqual(b.content, b"bee")  # the file that would have moved is intact
        self.assertEqual(a.content, b"new")

    def test_nothing_goes_beneath_a_name_being_uploaded(self):
        # F-045: F-001's ancestor half — "a" is still uploading, so "a/x" can't
        # be a folder path (the upload would then land on a directory).
        async def scenario(c):
            gate = asyncio.Event()

            async def slow_body():
                yield b"new"
                await gate.wait()

            up = asyncio.create_task(
                c.put("/upload", params={"path": "a"}, content=slow_body(),
                      headers=_headers(b"new"))
            )
            await asyncio.sleep(0.1)
            under = await self.upload(c, "a/x", b"x")
            folder = await c.post("/folder", params={"path": "a/sub"})
            gate.set()
            return under, folder, await up

        under, folder, uploaded = self.run_client(scenario)
        self.assertEqual(under.status_code, 409)
        self.assertEqual(folder.status_code, 409)
        self.assertEqual(uploaded.status_code, 200)

    def test_move_refuses_existing_file_and_folder(self):
        async def scenario(c):
            await self.upload(c, "a", b"1")
            await self.upload(c, "b", b"2")
            await c.post("/folder", params={"path": "dir"})
            return (
                await c.post("/move", params={"src": "a", "dst": "b"}),
                await c.post("/move", params={"src": "a", "dst": "dir"}),
                await c.post("/move", params={"src": "a", "dst": "b/inside"}),
                await c.post("/move", params={"src": "a", "dst": "dir/a"}),
            )

        onto_file, onto_folder, under_file, ok = self.run_client(scenario)
        self.assertEqual(onto_file.status_code, 409)
        self.assertEqual(onto_folder.status_code, 409)
        self.assertEqual(under_file.status_code, 409)
        self.assertEqual(ok.status_code, 200)

    # -- quota across concurrent uploads (F-002) --

    def test_concurrent_uploads_cannot_exceed_quota(self):
        async def scenario(c):
            gate = asyncio.Event()

            async def slow_body():
                yield b"x" * 10
                await gate.wait()
                yield b"x" * 50

            first = asyncio.create_task(
                c.put("/upload", params={"path": "one"}, content=slow_body(),
                      headers=_headers(b"x" * 60))
            )
            await asyncio.sleep(0.1)  # "one" holds 60 of the 100 bytes
            second = await self.upload(c, "two", b"y" * 60)
            gate.set()
            return await first, second, await c.get("/manifest")

        first, second, manifest = self.run_client(scenario)
        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 413)
        total = sum(f["size"] for f in manifest.json()["files"] if not f["deleted"])
        self.assertLessEqual(total, self.max_total_bytes)

    def test_concurrent_uploads_that_fit_both_succeed(self):
        async def scenario(c):
            return await asyncio.gather(
                self.upload(c, "one", b"a" * 40), self.upload(c, "two", b"b" * 40)
            )

        results = self.run_client(scenario)
        self.assertEqual([r.status_code for r in results], [200, 200])
        self.assertEqual(self.main._reserved_bytes, 0)

    def test_quota_released_after_failed_upload(self):
        async def scenario(c):
            bad = await c.put(
                "/upload", params={"path": "bad"}, content=b"z" * 50,
                headers={**_headers(b"z" * 50), "X-Content-SHA256": "0" * 64},
            )
            good = await self.upload(c, "good", b"g" * 90)
            return bad, good

        bad, good = self.run_client(scenario)
        self.assertEqual(bad.status_code, 400)
        self.assertEqual(good.status_code, 200)
        self.assertEqual(self.main._reserved_bytes, 0)

    # -- folders vs files (F-008) --

    def test_folder_cannot_take_a_file_name(self):
        async def scenario(c):
            await self.upload(c, "notes", b"text")
            return (
                await c.post("/folder", params={"path": "notes"}),
                await c.post("/folder", params={"path": "notes/sub"}),
                await c.post("/folder", params={"path": "docs"}),
                await c.post("/folder", params={"path": "docs"}),
            )

        same, under, new, again = self.run_client(scenario)
        self.assertEqual(same.status_code, 409)
        self.assertEqual(under.status_code, 409)
        self.assertEqual(new.status_code, 200)
        self.assertEqual(again.status_code, 200)  # creating a folder is idempotent
        self.assertEqual(again.json()["folders"], ["docs"])

    def test_upload_never_replaces(self):
        async def scenario(c):
            await self.upload(c, "a", b"1")
            await c.post("/folder", params={"path": "dir"})
            return await self.upload(c, "a", b"2"), await self.upload(c, "dir", b"3")

        file_clash, folder_clash = self.run_client(scenario)
        self.assertEqual(file_clash.status_code, 409)
        self.assertEqual(folder_clash.status_code, 409)

    # -- authentication (F-011) --

    def test_wrong_and_non_ascii_keys_get_401(self):
        async def scenario(c):
            return await c.get("/manifest")

        self.assertEqual(self.run_client(scenario, key="wrong").status_code, 401)
        self.assertEqual(self.run_client(scenario, key="é".encode("utf-8")).status_code, 401)
        self.assertEqual(self.run_client(scenario).status_code, 200)

    def test_health_hides_count_from_a_wrong_key(self):
        async def scenario(c):
            return (await c.get("/health")).json()

        self.assertNotIn("files", self.run_client(scenario, key="é".encode("utf-8")))
        self.assertIn("files", self.run_client(scenario))

    # -- mtime validation (F-012) --

    def test_non_finite_mtime_rejected_without_leaving_a_blob(self):
        async def scenario(c):
            out = []
            for bad in ("nan", "inf", "-1"):
                out.append(await c.put(
                    "/upload", params={"path": "x"}, content=b"data",
                    headers=_headers(b"data", mtime=bad),
                ))
            return out, await c.get("/manifest")

        responses, manifest = self.run_client(scenario)
        self.assertEqual([r.status_code for r in responses], [400, 400, 400])
        self.assertEqual(manifest.json()["files"], [])
        self.assertFalse((self.data_dir / "storage" / "x").exists())

    def test_manifest_reports_the_upload_limit(self):
        async def scenario(c):
            return (await c.get("/manifest")).json()

        self.assertEqual(self.run_client(scenario)["max_file_bytes"], self.main.config.max_file_bytes)

    def test_manifest_reports_the_data_disk(self):
        async def scenario(c):
            return (await c.get("/manifest")).json()

        disk = self.run_client(scenario)["disk"]
        self.assertGreater(disk["total"], 0)
        self.assertLessEqual(disk["used"], disk["total"])
        self.assertLessEqual(disk["free"], disk["total"])

    # -- health count (F-014) --

    def test_health_counts_live_files_only(self):
        async def scenario(c):
            await self.upload(c, "a", b"1")
            await self.upload(c, "b", b"2")
            await c.post("/delete", params={"path": "a"})
            return (await c.get("/health")).json()

        self.assertEqual(self.run_client(scenario)["files"], 1)

    # -- issues are logged --

    def test_refused_requests_are_logged_with_their_reason(self):
        async def scenario(c):
            await c.get("/download", params={"path": "missing"})
            await c.get("/manifest", headers={"X-API-Key": "wrong-key-wrong-key"})
            await c.put("/upload", params={"path": "a"}, content=b"x")  # no headers

        with self.assertLogs("server", level="WARNING") as logs:
            self.run_client(scenario)
        out = "\n".join(logs.output)
        self.assertIn("404 on GET /download?path=missing", out)
        self.assertIn("401 on GET /manifest", out)
        self.assertIn("422 on PUT /upload?path=a", out)
        self.assertNotIn("wrong-key", out)  # headers, and so keys, are never logged
        self.assertNotIn(KEY, out)

    def test_unhandled_errors_are_logged_with_a_traceback(self):
        def boom():
            raise RuntimeError("manifest exploded")

        self.main.db.list_all = boom

        async def go():
            transport = httpx.ASGITransport(app=self.main.app, raise_app_exceptions=False)
            async with httpx.AsyncClient(
                transport=transport, base_url="http://test", headers={"X-API-Key": KEY}
            ) as client:
                return await client.get("/manifest")

        with self.assertLogs("server", level="ERROR") as logs:
            resp = asyncio.run(go())
        self.assertEqual(resp.status_code, 500)
        self.assertIn("500 on GET /manifest", logs.output[0])
        self.assertIn("RuntimeError: manifest exploded", logs.output[0])

    # -- "All is fine" heartbeat --

    def heartbeat_messages(self, during=None) -> list[str]:
        """Run one heartbeat tick, calling ``during()`` mid-interval, and return
        what the server logged. Collected with a plain handler rather than
        assertLogs, which stops records reaching the root issue counter."""
        import logging

        self.main._HEARTBEAT_INTERVAL = 0.2
        records: list[logging.LogRecord] = []
        handler = logging.Handler()
        handler.emit = records.append
        server_log = logging.getLogger("server")
        server_log.addHandler(handler)
        self.addCleanup(server_log.removeHandler, handler)

        async def go():
            task = asyncio.create_task(self.main._heartbeat())
            await asyncio.sleep(0.05)
            if during:
                during()
            await asyncio.sleep(0.25)
            task.cancel()

        asyncio.run(go())
        return [r.getMessage() for r in records]

    def test_heartbeat_says_all_is_fine_when_nothing_went_wrong(self):
        self.assertEqual(self.heartbeat_messages(), ["All is fine"])

    def test_heartbeat_stays_quiet_after_an_issue(self):
        import logging

        out = self.heartbeat_messages(lambda: logging.getLogger("x").warning("disk slow"))
        self.assertNotIn("All is fine", out)

    def test_heartbeat_reports_a_failed_health_check(self):
        def boom():
            raise RuntimeError("manifest exploded")

        self.main.db.count_live = boom
        out = self.heartbeat_messages()
        self.assertNotIn("All is fine", out)
        self.assertIn("manifest exploded", out[0])

    # -- names differing only in case (F-028) --

    def test_case_variant_of_a_taken_name_is_refused(self):
        async def scenario(c):
            await self.upload(c, "a.txt", b"ORIGINAL")
            await self.upload(c, "b", b"bee")
            await c.post("/folder", params={"path": "Docs"})
            return (
                await self.upload(c, "A.txt", b"replacement"),
                await c.post("/move", params={"src": "b", "dst": "A.TXT"}),
                await c.post("/folder", params={"path": "docs"}),
                await self.upload(c, "DOCS", b"x"),
                await self.upload(c, "A.TXT/inside", b"x"),
                await c.get("/download", params={"path": "a.txt"}),
            )

        upload, move, folder, onto_folder, under_file, original = self.run_client(scenario)
        for r in (upload, move, folder, onto_folder, under_file):
            self.assertEqual(r.status_code, 409, r.text)
        self.assertEqual(original.content, b"ORIGINAL")

    def test_the_other_spelling_of_an_accented_name_never_replaces(self):
        # F-145: a macOS disk holds both spellings as one file, so the second
        # upload replaced the first. Other disks keep two files, and still may.
        import unicodedata

        one, two = "Caf\u00e9.txt", "Cafe\u0301.txt"

        async def scenario(c):
            await self.upload(c, one, b"first")
            await self.upload(c, "b", b"bee")
            return (
                await self.upload(c, two, b"second"),
                await c.post("/move", params={"src": "b", "dst": two}),
                await c.get("/download", params={"path": one}),
                await c.post("/move", params={"src": one, "dst": two}),
                await c.get("/manifest"),
            )

        real = self.main.store._abs
        with mock.patch.object(
            self.main.store, "_abs", lambda p: real(unicodedata.normalize("NFC", p))
        ):
            upload, move, kept, respelt, manifest = self.run_client(scenario)
        self.assertEqual((upload.status_code, move.status_code), (409, 409), upload.text)
        self.assertEqual(kept.content, b"first")
        self.assertEqual(respelt.status_code, 200)  # its own name may change spelling
        live = [f["path"] for f in manifest.json()["files"] if not f["deleted"]]
        self.assertEqual(sorted(live), [two, "b"])
        # Read from the disk: the stand-in above can't find a respelt name.
        self.assertEqual((self.data_dir / "storage" / two).read_bytes(), b"first")

    def test_both_spellings_are_kept_where_the_disk_keeps_both(self):
        async def scenario(c):
            return [(await self.upload(c, n, b"x")).status_code
                    for n in ("Caf\u00e9.txt", "Cafe\u0301.txt")]

        codes = self.run_client(scenario)
        on_disk = len(list((self.data_dir / "storage").iterdir()))
        self.assertEqual(codes, [200, 200] if on_disk == 2 else [200, 409])

    def test_a_move_the_manifest_cannot_record_is_undone(self):
        # F-125: the blob stayed at the new path while the manifest had the old one.
        import sqlite3

        async def scenario(c):
            await self.upload(c, "d/a.txt", b"data")
            self.main.db._conn.execute("PRAGMA busy_timeout = 0")
            other = sqlite3.connect(self.data_dir / "manifest.db", isolation_level=None)
            other.execute("BEGIN IMMEDIATE")
            try:
                with self.assertRaises(sqlite3.OperationalError):
                    await c.post("/move", params={"src": "d/a.txt", "dst": "b.txt"})
            finally:
                other.close()
            self.assertFalse(self.main.db._conn.in_transaction)
            kept = await c.get("/download", params={"path": "d/a.txt"})
            return kept, await c.post("/move", params={"src": "d/a.txt", "dst": "b.txt"})

        kept, retried = self.run_client(scenario)
        self.assertEqual(kept.content, b"data")
        self.assertEqual(retried.status_code, 200)

    def test_a_file_deleted_during_its_move_leaves_nothing_behind(self):
        # F-134: the move answered 200 and its file stayed, seen by no client.
        real = self.main.store.move

        def move_then_deleted(src, dst):
            real(src, dst)
            self.main.db.mark_deleted(src)  # another client's delete lands here

        async def scenario(c):
            await self.upload(c, "a.txt", b"data")
            with mock.patch.object(self.main.store, "move", move_then_deleted):
                moved = await c.post("/move", params={"src": "a.txt", "dst": "d/b.txt"})
            return moved, await c.get("/manifest")

        moved, manifest = self.run_client(scenario)
        self.assertEqual(moved.status_code, 404)
        self.assertEqual([f for f in manifest.json()["files"] if not f["deleted"]], [])
        self.assertEqual(list((self.data_dir / "storage").iterdir()), [])

    def test_an_upload_the_manifest_cannot_record_leaves_no_file(self):
        # F-128: its bytes stayed on disk, where no client could see or delete them.
        import sqlite3

        async def scenario(c):
            self.main.db._conn.execute("PRAGMA busy_timeout = 0")
            other = sqlite3.connect(self.data_dir / "manifest.db", isolation_level=None)
            other.execute("BEGIN IMMEDIATE")
            try:
                with self.assertRaises(sqlite3.OperationalError):
                    await self.upload(c, "d/a.txt", b"data")
            finally:
                other.close()
            self.assertFalse(self.main.db._conn.in_transaction)
            self.assertEqual(list((self.data_dir / "storage").iterdir()), [])
            return await self.upload(c, "d/a.txt", b"data")

        self.assertEqual(self.run_client(scenario).status_code, 200)

    def test_move_may_change_only_the_case_of_its_own_name(self):
        async def scenario(c):
            await self.upload(c, "a.txt", b"data")
            moved = await c.post("/move", params={"src": "a.txt", "dst": "A.txt"})
            return moved, await c.get("/download", params={"path": "A.txt"}), await c.get("/manifest")

        moved, renamed, manifest = self.run_client(scenario)
        self.assertEqual(moved.status_code, 200)
        self.assertEqual(renamed.content, b"data")
        live = [f["path"] for f in manifest.json()["files"] if not f["deleted"]]
        self.assertEqual(live, ["A.txt"])
        # F-131: on Windows the disk kept the old spelling.
        self.assertEqual([p.name for p in (self.data_dir / "storage").iterdir()], ["A.txt"])

    def test_deleting_an_unknown_case_variant_keeps_the_file(self):
        async def scenario(c):
            await self.upload(c, "a.txt", b"keep me")
            gone = await c.post("/delete", params={"path": "A.txt"})
            return gone, await c.get("/download", params={"path": "a.txt"})

        gone, kept = self.run_client(scenario)
        self.assertEqual(gone.status_code, 200)
        self.assertEqual(kept.content, b"keep me")

    def test_case_variant_of_a_folder_on_the_way_is_refused(self):
        # F-041: "docs/x.txt" beside folder "Docs" would make a second folder.
        async def scenario(c):
            await c.post("/folder", params={"path": "Docs"})
            return (
                await self.upload(c, "docs/x.txt", b"x"),
                await c.post("/folder", params={"path": "docs/sub"}),
                await self.upload(c, "Docs/x.txt", b"x"),
                await c.get("/manifest"),
            )

        under_variant, folder_variant, exact, manifest = self.run_client(scenario)
        self.assertEqual(under_variant.status_code, 409, under_variant.text)
        self.assertEqual(folder_variant.status_code, 409, folder_variant.text)
        self.assertEqual(exact.status_code, 200)
        self.assertEqual([f["path"] for f in manifest.json()["files"]], ["Docs/x.txt"])

    # -- names a Windows disk can't hold as given (F-037) --

    def test_names_windows_cannot_hold_are_refused(self):
        async def scenario(c):
            await self.upload(c, "a.txt", b"ORIGINAL")
            await self.upload(c, "b.txt", b"bee")
            bad = [
                await self.upload(c, name, b"replacement")
                for name in ("a.txt.", "a.txt ", "dir./x", "NUL", "nul.txt", "com1", "a:b", "q?")
            ]
            bad.append(await c.post("/move", params={"src": "b.txt", "dst": "a.txt "}))
            bad.append(await c.post("/folder", params={"path": "folder."}))
            return bad, await c.get("/download", params={"path": "a.txt"}), await c.get("/manifest")

        bad, original, manifest = self.run_client(scenario)
        for r in bad:
            self.assertEqual(r.status_code, 400, r.text)
        self.assertEqual(original.content, b"ORIGINAL")
        live = sorted(f["path"] for f in manifest.json()["files"] if not f["deleted"])
        self.assertEqual(live, ["a.txt", "b.txt"])
        self.assertEqual(manifest.json()["folders"], [])

    def test_a_stored_unsafe_name_can_still_be_deleted(self):
        # Only new names are checked: one stored before can still go.
        self.main.db.upsert("old.", "0" * 64, 1, time.time())

        async def scenario(c):
            return await c.post("/delete", params={"path": "old."})

        self.assertEqual(self.run_client(scenario).status_code, 200)
        self.assertTrue(self.main.db.get("old.").deleted)

    # -- a name the disk can't hold (F-050) --

    def test_disk_error_on_upload_is_reported_not_a_500(self):
        name = "n" * 300 + ".txt"  # longer than any disk's name limit

        async def scenario(c):
            up = await self.upload(c, name, b"x")
            await self.upload(c, "a.txt", b"a")
            moved = await c.post("/move", params={"src": "a.txt", "dst": name})
            return up, moved, await c.get("/manifest")

        up, moved, manifest = self.run_client(scenario)
        self.assertEqual(up.status_code, 409, up.text)
        self.assertIn("cannot store that path", up.json()["detail"])
        self.assertEqual(moved.status_code, 409)
        self.assertIn("cannot move to that path", moved.json()["detail"])
        # No server paths (F-054, F-056). The temp folder's own name has no
        # separator in it, so it's found however an error spells the path
        # (Windows error text doubles every backslash).
        marker = Path(self._tmp.name).name
        for r in (up, moved):
            self.assertNotIn(marker, r.json()["detail"])
            self.assertNotIn("storage", r.json()["detail"])
        self.assertEqual([f["path"] for f in manifest.json()["files"]], ["a.txt"])
        self.assertEqual(self.main._reserved_bytes, 0)
        self.assertEqual(self.main._uploads_in_flight, set())
        self.assertEqual(
            [p.name for p in (self.data_dir / "storage").iterdir()], ["a.txt"]
        )

    def test_a_delete_the_disk_refuses_gives_the_reason(self):
        # F-140: on Windows, deleting a file another program has open was a bare 500.
        async def scenario(c):
            await self.upload(c, "a.txt", b"a")
            in_use = PermissionError(13, "in use by another process")
            with mock.patch.object(self.main.store, "delete", side_effect=in_use):
                refused = await c.post("/delete", params={"path": "a.txt"})
            return refused, await c.get("/download", params={"path": "a.txt"})

        refused, kept = self.run_client(scenario)
        self.assertEqual(refused.status_code, 409)
        self.assertIn("in use by another process", refused.json()["detail"])
        self.assertEqual(kept.content, b"a")

    # -- the clients' Trash and Restore plans pass the case rule (F-048) --

    def test_trash_and_restore_plans_pass_the_case_rule(self):
        try:
            from client import gui
        except ImportError:  # no tkinter in this Python
            self.skipTest("tkinter is not available")
        from common.hashing import FileEntry

        async def state(c):
            m = (await c.get("/manifest")).json()
            live = [FileEntry.from_dict(f) for f in m["files"] if not f["deleted"]]
            return live, [e.path for e in live], m["folders"]

        async def apply(c, moves):
            return [(await c.post("/move", params={"src": s, "dst": d})).status_code
                    for s, d in moves]

        async def scenario(c):
            # Trash holds "Docs"; deleting docs/y.txt goes into it, not beside it.
            await self.upload(c, "Docs/a.txt", b"a")
            _, files, folders = await state(c)
            await apply(c, gui.plan_trash([], ["Docs"], files, folders)[0])
            await self.upload(c, "docs/y.txt", b"y")
            _, files, folders = await state(c)
            trashed = gui.plan_trash(["docs/y.txt"], [], files, folders)[0]
            out = [trashed, await apply(c, trashed)]
            # "notes" now exists; restoring Trash/Notes/n.txt goes into it.
            await self.upload(c, "Notes/n.txt", b"n")
            _, files, folders = await state(c)
            await apply(c, gui.plan_trash([], ["Notes"], files, folders)[0])
            await c.post("/folder", params={"path": "notes/sub"})
            await c.post("/folder", params={"path": "Trash/Notes/empty"})
            live, files, folders = await state(c)
            origins = gui.trash_origins(live)
            restored = gui.plan_restore(["Trash/Notes/n.txt"], files, folders, origins)
            out += [restored, await apply(c, restored)]
            back = gui.plan_restore_folders(
                ["Trash/Notes/empty", "Trash/Notes"], origins,
                [*files, *(d for _s, d in restored)], folders,
            )
            out += [back, [(await c.post("/folder", params={"path": d})).status_code
                           for _s, d in back]]
            return out

        trashed, t_codes, restored, r_codes, back, f_codes = self.run_client(scenario)
        self.assertEqual(trashed, [("docs/y.txt", "Trash/Docs/y.txt")])
        self.assertEqual(restored, [("Trash/Notes/n.txt", "notes/n.txt")])
        self.assertEqual(back, [("Trash/Notes/empty", "notes/empty"), ("Trash/Notes", "notes")])
        self.assertEqual(t_codes + r_codes + f_codes, [200, 200, 200, 200])

    # -- moves record where they came from (F-040) --

    def test_move_records_its_source_and_upload_clears_it(self):
        # F-049: b's tombstone still says it came from a.txt, so the upload over
        # it must clear that, or Restore would send the new b to a.txt.
        async def scenario(c):
            await self.upload(c, "a.txt", b"1")
            await c.post("/move", params={"src": "a.txt", "dst": "Trash/a.txt"})
            await c.post("/move", params={"src": "Trash/a.txt", "dst": "b"})
            await c.post("/delete", params={"path": "b"})
            tombstone = {f["path"]: f for f in (await c.get("/manifest")).json()["files"]}["b"]
            await self.upload(c, "b", b"2")
            return tombstone, (await c.get("/manifest")).json()["files"]

        tombstone, files = self.run_client(scenario)
        rows = {f["path"]: f for f in files}
        self.assertEqual(rows["b"]["moved_from"], "")
        self.assertTrue(tombstone["deleted"])
        self.assertEqual(tombstone["moved_from"], "Trash/a.txt")  # what the upload clears
        self.assertEqual(rows["Trash/a.txt"]["moved_from"], "a.txt")


class ConfigTest(unittest.TestCase):
    """server.config needs no fastapi, so these always run."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        names = (
            "STORAGE_HOST", "STORAGE_API_KEY", "STORAGE_PORT", "STORAGE_DATA_DIR",
            "STORAGE_LOG_DIR", "STORAGE_MAX_FILE_BYTES", "STORAGE_MAX_CONCURRENT_UPLOADS",
            "STORAGE_MAX_TOTAL_BYTES", "STORAGE_UPLOAD_TIMEOUT",
            "STORAGE_REQUIRE_EXISTING_DATA",
        )
        self._saved_env = {k: os.environ.pop(k, None) for k in names}
        self.addCleanup(self._restore_env)

    def _restore_env(self) -> None:
        for k, v in self._saved_env.items():
            if v is not None:
                os.environ[k] = v

    def load(self, server_table: str):
        from server.config import load_config

        path = Path(self._tmp.name) / "server-config.toml"
        path.write_text(f'[server]\napi_key = "{KEY}"\n{server_table}', encoding="utf-8")
        return load_config(path)

    def test_blank_values_mean_the_defaults(self):
        # F-035: host = "" used to reach the server as "", i.e. every interface.
        config = self.load('host = ""\nport = ""\n')
        self.assertEqual(config.host, "127.0.0.1")
        self.assertEqual(config.port, 8000)

    def test_logs_default_to_a_logs_folder(self):
        self.assertEqual(self.load("").log_dir, Path("logs").resolve())

    def test_the_examples_placeholder_key_is_refused(self):
        # F-066: long enough to pass, and published in the repo.
        from server.config import load_config

        example = Path(__file__).resolve().parent.parent / "server-config.example.toml"
        with self.assertRaisesRegex(RuntimeError, "placeholder"):
            load_config(example)

    def test_a_port_out_of_range_is_refused(self):
        # F-079: it passed here, then failed inside uvicorn.
        for port in (0, 70000, -1):
            with self.assertRaisesRegex(RuntimeError, "65535", msg=port):
                self.load(f"port = {port}\n")

    def test_every_unusable_file_is_a_config_error(self):
        # F-078: these escaped as tracebacks, past the "not started" log line.
        from server.config import load_config

        path = Path(self._tmp.name) / "server-config.toml"
        for raw in (b'[server]\napi_key = "\xff"\n', b'server = "x"\n', b'limits = 1\n'):
            path.write_bytes(raw)
            with self.assertRaises(RuntimeError, msg=raw):
                load_config(path)

    def test_infinite_numbers_are_a_config_error(self):
        # F-142: int(inf) raises OverflowError, which escaped as a traceback.
        for table, key in (("", "port"), ("[limits]\n", "max_file_bytes"),
                           ("[limits]\n", "max_concurrent_uploads"),
                           ("[limits]\n", "max_total_bytes")):
            with self.assertRaisesRegex(RuntimeError, key, msg=key):
                self.load(f"{table}{key} = inf\n")

    def test_a_non_finite_upload_timeout_is_refused(self):
        # F-100: NaN passed "positive" and crashed the event loop at the first upload.
        for value in ("nan", "inf"):
            with self.assertRaisesRegex(RuntimeError, "upload_timeout", msg=value):
                self.load(f"[limits]\nupload_timeout = {value}\n")

    def test_required_data_must_be_there(self):
        # An unmounted drive leaves a missing folder, or an empty mount point.
        data = Path(self._tmp.name) / "drive" / "data"
        table = f"data_dir = '{data}'\nrequire_existing_data = true\n"
        with self.assertRaisesRegex(RuntimeError, "drive connected"):
            self.load(table)
        self.assertFalse(data.exists())  # nothing made in the drive's place
        data.mkdir(parents=True)
        with self.assertRaisesRegex(RuntimeError, "drive connected"):
            self.load(table)
        (data / "manifest.db").touch()
        self.assertEqual(self.load(table).data_dir, data.resolve())

    def test_missing_data_is_fine_unless_required(self):
        table = f"data_dir = '{Path(self._tmp.name) / 'new'}'\n"
        self.load(table)
        self.load(table + "require_existing_data = false\n")
        with self.assertRaisesRegex(RuntimeError, "true or false"):
            self.load(table + 'require_existing_data = "maybe"\n')
        os.environ["STORAGE_REQUIRE_EXISTING_DATA"] = "true"
        self.addCleanup(os.environ.pop, "STORAGE_REQUIRE_EXISTING_DATA", None)
        with self.assertRaisesRegex(RuntimeError, "drive connected"):
            self.load(table)

    def test_values_are_kept(self):
        self.assertEqual(self.load('host = "100.1.2.3"\n').host, "100.1.2.3")


class BlobStoreTest(unittest.TestCase):
    def test_a_failed_write_leaves_no_folders_behind(self):
        # F-073: empty x/ stayed on disk, so a later file "x" was refused.
        from server.storage import BlobStore

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = BlobStore(tmp.name)
        with self.assertRaises(ValueError):
            with store.staged_write("x/y/z.txt", 1.0) as fh:
                fh.write(b"a")
                raise ValueError("hash mismatch")
        self.assertEqual(list(Path(tmp.name).iterdir()), [])
        with store.staged_write("x", 1.0) as fh:
            fh.write(b"b")
        self.assertEqual((Path(tmp.name) / "x").read_bytes(), b"b")

    def test_a_refused_move_leaves_no_folders_behind(self):
        # F-130: empty x/ stayed on disk, so a later file "x" was refused.
        from server.storage import BlobStore

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = BlobStore(tmp.name)
        with store.staged_write("a", 1.0) as fh:
            fh.write(b"a")
        with self.assertRaises(OSError):
            store.move("a", "x/" + "n" * 300)
        self.assertEqual([p.name for p in Path(tmp.name).iterdir()], ["a"])

    def test_a_folder_the_disk_refuses_leaves_no_folders_behind(self):
        # F-133: x/ stayed when the folder inside it couldn't be made.
        from server.storage import BlobStore

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = BlobStore(tmp.name)
        with store.staged_write("a", 1.0) as fh:
            fh.write(b"a")
        refused = "x/" + "n" * 300 + "/z"
        with self.assertRaises(OSError):
            store.move("a", refused)
        self.assertEqual([p.name for p in Path(tmp.name).iterdir()], ["a"])
        with self.assertRaises(OSError):
            with store.staged_write(refused, 1.0):
                pass
        self.assertEqual([p.name for p in Path(tmp.name).iterdir()], ["a"])

    def test_a_folder_that_cannot_be_pruned_does_not_fail_the_move(self):
        # F-124: a folder in use (Windows) turned a finished move into an error.
        from server.storage import BlobStore

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = BlobStore(tmp.name)
        for name in ("d/a", "d/sub/b"):
            with store.staged_write(name, 1.0) as fh:
                fh.write(b"x")
        with mock.patch.object(Path, "rmdir", side_effect=PermissionError(13, "in use")):
            store.move("d/a", "moved")
            store.delete("d/sub/b")
        self.assertTrue(store.exists("moved"))
        self.assertFalse(store.exists("d/sub/b"))


class DailyFileHandlerTest(unittest.TestCase):
    def test_writes_to_a_dated_log_file(self):
        import logging
        from datetime import date

        from server.logging_setup import DailyFileHandler

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        handler = DailyFileHandler(Path(tmp.name) / "logs")
        self.addCleanup(handler.close)
        handler.setFormatter(logging.Formatter("%(levelname)s %(message)s"))
        handler.emit(logging.makeLogRecord({"levelname": "ERROR", "msg": "disk full"}))

        path = Path(tmp.name) / "logs" / f"{date.today().isoformat()}.log"
        self.assertEqual(path.read_text(encoding="utf-8"), "ERROR disk full\n")


class ManifestDBTest(unittest.TestCase):
    """server.db is stdlib only, so these always run."""

    def test_old_manifest_gains_moved_from(self):
        import sqlite3

        from server.db import ManifestDB

        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "manifest.db"
        old = sqlite3.connect(path)  # the schema before moved_from existed
        old.execute(
            "CREATE TABLE manifest (path TEXT PRIMARY KEY, sha256 TEXT NOT NULL, "
            "size INTEGER NOT NULL, mtime REAL NOT NULL, "
            "version INTEGER NOT NULL DEFAULT 1, deleted INTEGER NOT NULL DEFAULT 0)"
        )
        old.execute("INSERT INTO manifest (path, sha256, size, mtime) VALUES ('a', 'x', 1, 1)")
        old.commit()
        old.close()

        db = ManifestDB(path)
        self.addCleanup(db._conn.close)
        self.assertEqual(db.get("a").moved_from, "")
        self.assertEqual(db.move_file("a", "b").moved_from, "a")

    def test_a_change_that_cannot_be_committed_is_undone(self):
        # F-141: it raised, but still showed as done, and its transaction stayed open.
        import sqlite3

        from server.db import ManifestDB

        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "manifest.db"
        db = ManifestDB(path)
        self.addCleanup(db._conn.close)
        db.upsert("a", "x", 1, 1.0)
        db.create_folder("kept")
        db._conn.execute("PRAGMA busy_timeout = 0")
        reader = sqlite3.connect(path, isolation_level=None)
        self.addCleanup(reader.close)
        reader.execute("BEGIN")
        reader.execute("SELECT * FROM manifest").fetchall()  # blocks every commit
        for change in (lambda: db.mark_deleted("a"), lambda: db.create_folder("new"),
                       lambda: db.delete_folder("kept")):
            with self.assertRaises(sqlite3.OperationalError):
                change()
            self.assertFalse(db._conn.in_transaction)
            self.assertFalse(db.get("a").deleted)
            self.assertEqual(db.list_folders(), ["kept"])


if __name__ == "__main__":
    unittest.main()
