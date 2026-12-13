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


if __name__ == "__main__":
    unittest.main()
