import json
import os
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("EUDIC_COOKIE", "smoke=dummy")
os.environ.setdefault("EUDIC_USER", "smoke")
os.environ.setdefault("EUDIC_PASS", "smoke")

import htf_engine as H

REPO = Path(__file__).resolve().parent.parent


class _Resp:
    def __init__(self, status_code=200, text=""):
        self.status_code = status_code
        self.text = text

    def json(self):
        return json.loads(self.text)


class TestHtfPhaseB(unittest.TestCase):
    def test_req_retries_429_502_503_504_never_500(self):
        codes = [429, 502, 503, 504, 200]
        calls = []

        def fake_request(method, url, **kw):
            c = codes[len(calls)]
            calls.append(c)
            return _Resp(c, '{"ok": true}' if c == 200 else "err")

        with mock.patch.object(H.SES, "request", side_effect=fake_request), \
             mock.patch.object(H.time, "sleep"):
            H._last_req[0] = 0.0
            r = H.req("GET", f"{H.EUDIC}/ting/GetPrivateChannels", tries=6)
            self.assertEqual(r.status_code, 200)
            self.assertEqual(calls, [429, 502, 503, 504, 200])

        calls.clear()

        def fake_500(method, url, **kw):
            calls.append(500)
            return _Resp(500, "async create 500")

        with mock.patch.object(H.SES, "request", side_effect=fake_500), \
             mock.patch.object(H.time, "sleep"):
            H._last_req[0] = 0.0
            r = H.req("POST", f"{H.EUDIC}/ting/uploadprivatemedia", tries=4)
            self.assertEqual(r.status_code, 500)
            self.assertEqual(len(calls), 1)

    def test_req_json_recovers_from_empty_body_and_invalid_json(self):
        seq = [
            _Resp(200, ""),
            _Resp(200, "   "),
            _Resp(200, "null"),
            _Resp(200, '{"code": 500, "msg": "waf busy"}'),
            _Resp(200, "not-json"),
            _Resp(503, "busy"),
            _Resp(200, '{"channelList": {"UploadedChannels": []}}'),
        ]
        with mock.patch.object(H, "req", side_effect=seq) as m_req, \
             mock.patch.object(H.time, "sleep"):
            j = H.req_json("GET", f"{H.EUDIC}/ting/GetPrivateChannels",
                           tries=7, expect_key="channelList")
            self.assertEqual(j["channelList"]["UploadedChannels"], [])
            self.assertEqual(m_req.call_count, 7)

        with mock.patch.object(H, "req", side_effect=H.AuthError("expired")):
            with self.assertRaises(H.AuthError):
                H.req_json("GET", f"{H.EUDIC}/ting/GetPrivateChannels", tries=3)

    def test_channel_cid_recovers_from_run_141_empty_response(self):
        payload = json.dumps({
            "channelList": {
                "UploadedChannels": [
                    {"Id": "htf-main-cid", "Name": H.CHANNEL_NAME, "ItemType": 1}
                ]
            }
        })
        seq = [_Resp(200, ""), _Resp(200, payload)]
        with mock.patch.object(H, "req", side_effect=seq), \
             mock.patch.object(H.time, "sleep"):
            cid = H.channel_cid()
        self.assertEqual(cid, "htf-main-cid")

    def test_specials_cid_recovers_from_empty_response(self):
        payload = json.dumps({
            "channelList": {
                "UploadedChannels": [
                    {"Id": "htf-sp-cid", "Name": H.SPECIALS_NAME, "ItemType": 1}
                ]
            }
        })
        old_sp = H._SP["cid"]
        H._SP["cid"] = ""
        try:
            with mock.patch.object(H, "req", side_effect=[_Resp(200, ""), _Resp(200, payload)]), \
                 mock.patch.object(H.time, "sleep"):
                cid = H.specials_cid()
            self.assertEqual(cid, "htf-sp-cid")
        finally:
            H._SP["cid"] = old_sp

    def test_create_media_part_handles_transient_error_and_propagates_auth(self):
        seq = [
            ConnectionError("reset by peer"),
            _Resp(500, "err"),
            _Resp(200, '{"code": 200}'),
        ]
        with mock.patch.object(H, "req", side_effect=seq) as m_req, \
             mock.patch.object(H.time, "sleep"):
            ok = H._create_media_part({"title": "ep"}, attempts=4)
        self.assertTrue(ok)
        self.assertEqual(m_req.call_count, 3)

        with mock.patch.object(H, "req", side_effect=H.AuthError("expired")), \
             mock.patch.object(H.time, "sleep"):
            with self.assertRaises(H.AuthError):
                H._create_media_part({"title": "ep"}, attempts=4)

    def test_workflow_schedule_and_tests(self):
        yml = (REPO / ".github/workflows/sync.yml").read_text(encoding="utf-8")
        self.assertIn('cron: "3 1,5,9,13,17,21 * * *"', yml)
        self.assertNotIn('cron: "33 * * * *"', yml)
        self.assertIn("unittest discover -s tests", yml)

    def test_eudic_slots_v3_hardening(self):
        import time
        import eudic_slots as ES
        captured = {}

        def fake_req(method, url, token, payload=None, timeout=40):
            captured["payload"] = payload
            return _Resp(200, "{}")

        with mock.patch.object(ES, "_req", side_effect=fake_req):
            ok, code = ES._put_state({"v": 1, "slots": []}, "sha0", "tok")
        self.assertTrue(ok)
        self.assertEqual(code, 200)
        self.assertIn("[skip ci]", captured["payload"]["message"])

        # claim() non-409 PUT failure degrades without infinite tight loop
        put_calls = []
        with mock.patch.object(ES, "_get_state", return_value=({"v": 1, "slots": []}, "sha1")), \
             mock.patch.object(ES, "_put_state", side_effect=lambda *a: put_calls.append(1) or (False, 403)), \
             mock.patch.object(ES.time, "sleep"):
            self.assertIsNone(ES.claim("htf", "m1", "tok", wait_min=5, ttl=300, poll_s=15))
        self.assertEqual(len(put_calls), 1)

        # release() 409 retry + sweeps expired zombie slots on write
        rel_written = []
        with mock.patch.object(ES, "_get_state", side_effect=lambda t: (
            {"v": 1, "slots": [
                {"slot": 1, "owner": "htf", "acct": "main", "exp": time.time() + 300},
                {"slot": 2, "owner": "ob", "acct": "main", "exp": time.time() - 30},
            ]}, "sha"
        )), \
             mock.patch.object(ES, "_put_state", side_effect=[
                 (False, 409),
                 (True, 200),
             ]), \
             mock.patch.object(ES.time, "sleep"):
            self.assertTrue(ES.release("htf", "h1", "tok", acct="main"))

        with mock.patch.object(ES, "_get_state", return_value=(
            {"v": 1, "slots": [
                {"slot": 1, "owner": "htf", "acct": "main", "exp": time.time() + 300},
                {"slot": 2, "owner": "ob", "acct": "main", "exp": time.time() - 30},
            ]}, "sha"
        )), \
             mock.patch.object(ES, "_put_state", side_effect=lambda st, sha, tok: rel_written.append(json.loads(json.dumps(st))) or (True, 200)):
            self.assertTrue(ES.release("htf", "h1", "tok", acct="main"))
        self.assertEqual(rel_written[-1]["slots"], [])

        # update_exp() anchors TTL with 409 retry
        with mock.patch.object(ES, "_get_state", side_effect=lambda t: (
            {"v": 1, "slots": [{"slot": 1, "owner": "htf", "acct": "main", "exp": time.time() + 60}]}, "sha"
        )), \
             mock.patch.object(ES, "_put_state", side_effect=[(False, 409), (True, 200)]), \
             mock.patch.object(ES.time, "sleep"):
            self.assertTrue(ES.update_exp("htf", "h1", 360, "tok", acct="main"))

    def test_shared_media_core_and_ntfy_delegation(self):
        import media_core as MC
        import ntfy as NTFY

        self.assertIs(H._MC, MC)
        self.assertIs(H._NTFY, NTFY)
        self.assertFalse(MC.is_processing_box('<div class="dragBox"><a class="rl-title" title="正在处理特辑">正在处理特辑</a></div>'))
        self.assertTrue(MC.is_processing_box('<div class="dragBox"><span class="badge">正在处理</span></div>'))
        with mock.patch.dict(os.environ, {"NTFY_TOPIC": "primary-topic", "NTFY_PROGRESS_TOPIC": "prog-topic"}, clear=True):
            self.assertEqual(NTFY.resolve_lane_url(progress=False), "primary-topic")
            self.assertEqual(NTFY.resolve_lane_url(progress=True), "prog-topic")
            self.assertEqual(NTFY.split_ntfy_url("primary-topic"), ("https://ntfy.sh/", "primary-topic"))

        # End-to-end req_json -> req -> SES.request signature integration (no mocked req)
        seen_kw = {}

        def fake_ses_req(method, url, **kw):
            seen_kw.update(kw)
            return _Resp(200, '{"channelList":{"UploadedChannels":[]}}')

        with mock.patch.object(H.SES, "request", side_effect=fake_ses_req), \
             mock.patch.object(H.time, "sleep"):
            out = H.req_json("GET", f"{H.EUDIC}/ting/GetPrivateChannels", headers={"X-Test": "1"}, expect_key="channelList")
        self.assertIn("channelList", out)
        self.assertEqual(seen_kw.get("headers"), {"X-Test": "1"})

        # ntfy retry contract (3 attempts, 0s/2s/5s backoff, timeout=15s, no retry on 400)
        sleeps = []
        seq = iter([NTFY.requests.Timeout("slow"), _Resp(429, "rate"), _Resp(200, "ok")])
        def fake_post(url, **kw):
            self.assertEqual(kw.get("timeout"), 15)
            v = next(seq)
            if isinstance(v, Exception):
                raise v
            return v
        with mock.patch.object(NTFY.requests, "post", side_effect=fake_post):
            self.assertTrue(NTFY.send("t", "b", url="https://ntfy.sh/topic", sleep=lambda s: sleeps.append(s)))
        self.assertEqual(sleeps, [2, 5])

    def test_eudic_upload_compresses_oversized_thumb(self):
        import io as _io
        import random as _rnd
        from PIL import Image
        import media_core as MC

        rng = _rnd.Random(37)
        im = Image.frombytes("RGB", (1200, 1200), bytes(rng.getrandbits(8) for _ in range(1200 * 1200 * 3)))
        buf = _io.BytesIO()
        im.save(buf, "PNG")
        big_png = buf.getvalue()
        self.assertGreater(len(big_png), 2_097_152)

        seen = []
        with mock.patch.object(
            H,
            "req",
            side_effect=lambda m, u, **k: (seen.append(k["files"]["file"]), _Resp(200, '{"success":true,"fileId":"htf-fid"}'))[1],
        ):
            fid = H.eudic_upload("thumb", "ep.png", big_png, "image/png")
        self.assertEqual(fid, "htf-fid")
        fname, data, mime = seen[0]
        self.assertEqual(fname, "ep.jpg")
        self.assertEqual(mime, "image/jpeg")
        self.assertLessEqual(len(data), MC.MAX_THUMB_BYTES)

    def test_prep_audio_handles_non_utf8_ffmpeg_stderr(self):
        import subprocess as _sp
        import sys as _sys
        import tempfile as _tempfile

        real_run = _sp.run
        probe_py = (
            "import sys; sys.stderr.buffer.write("
            "b'Metadata:\\n  comment: bad \\xc2\\x00 tag\\n  Duration: 00:45:12.34, start: 0.0\\n')"
        )

        def fake_run(cmd, *a, **kw):
            return real_run([_sys.executable, "-c", probe_py], *a, **kw)

        with _tempfile.TemporaryDirectory() as td:
            conv = os.path.join(td, "ep1_32k.mp3")
            with open(conv, "wb") as f:
                f.write(b"\x00" * 20_000)
            with mock.patch.object(H, "_audio_tmp_dir", return_value=td), \
                 mock.patch.object(H, "ffpath", return_value="/usr/bin/ffmpeg"), \
                 mock.patch.object(_sp, "run", side_effect=fake_run):
                parts = H.prep_audio("https://example.com/a.mp3", "ep1")
        self.assertEqual(parts, [(conv, 0, 45 * 60 + 12)])

    def test_eudic_slots_v4_slots_state_and_main_fast_lane(self):
        import base64 as _b64
        import time as _time
        import eudic_slots as ES

        calls = []

        def fake_req(method, url, token, payload=None, timeout=40):
            calls.append((method, url, payload))
            if method == "GET":
                body = {"v": 2, "acct": "main", "slots": [], "leases": [
                    {"lease_id": "L-ob-1", "owner": "ob", "acct": "main", "slots_reserved": 4, "exp": _time.time() + 600}
                ]}
                return _Resp(200, json.dumps({"sha": "s1", "content": _b64.b64encode(json.dumps(body).encode()).decode()}))
            return _Resp(200, "{}")

        with mock.patch.object(ES, "_req", side_effect=fake_req):
            sid = ES.claim("htf", "ep1.mp3", "tok", wait_min=0, ttl=600)
        self.assertIsNotNone(sid)
        self.assertIn("/contents/slots/main.json?ref=slots-state", calls[0][1])
        self.assertIn("/contents/slots/main.json", calls[1][1])
        self.assertEqual(calls[1][2]["branch"], "slots-state")
        self.assertEqual(ES.lease_cap_for("main"), 4)
        self.assertEqual(ES.lease_cap_for("fleet6591"), 5)

    def test_media_core_norm_text_unescapes_html_entities(self):
        import media_core as MC

        self.assertEqual(MC.norm_text("Sean Carroll&#39;s Mindscape"), MC.norm_text("Sean Carroll's Mindscape"))
        self.assertNotIn("39", MC.norm_text("Sean Carroll&#39;s"))
        self.assertEqual(MC.norm_text("A &amp; B &#x27;C&#x27;"), MC.norm_text("A & B 'C'"))
        self.assertEqual(MC.norm_text(None), "")


if __name__ == "__main__":
    unittest.main()
