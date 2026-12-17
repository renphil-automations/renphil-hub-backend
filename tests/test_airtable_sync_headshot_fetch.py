"""r2.fetch_attachment: only Airtable's attachment host is downloaded, over
https, within a size limit; a redirect is followed only to that host. No
network: `requests.get` is replaced."""

import unittest
from unittest import mock

import requests

from app.services.airtable_sync import r2

GOOD = "https://v5.airtableusercontent.com/v3/u/abc/photo.jpg"


class _Resp:
    def __init__(self, status=200, body=b"img", headers=None):
        self.status_code = status
        self._body = body
        self.headers = {"Content-Type": "image/jpeg", **(headers or {})}
        self.closed = False

    @property
    def is_redirect(self):
        return self.status_code in (301, 302, 303, 307, 308) and "Location" in self.headers

    is_permanent_redirect = False

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(response=self)

    def iter_content(self, size):
        for i in range(0, len(self._body), size):
            yield self._body[i : i + size]

    def close(self):
        self.closed = True


class FetchAttachmentTests(unittest.TestCase):
    def fetch(self, url, *responses):
        with mock.patch.object(r2.requests, "get", side_effect=list(responses)) as get:
            try:
                return r2.fetch_attachment(url), get
            except r2.HeadshotError as exc:
                return exc, get

    def test_downloads_from_the_attachment_host(self):
        resp = _Resp()
        (body, ctype), get = self.fetch(GOOD, resp)
        self.assertEqual((body, ctype), (b"img", "image/jpeg"))
        self.assertEqual(get.call_args.kwargs["allow_redirects"], False)
        self.assertTrue(resp.closed)

    def test_refused_addresses_are_never_fetched(self):
        for url in (
            "",
            "http://v5.airtableusercontent.com/a.jpg",
            "https://169.254.169.254/latest/meta-data/",
            "https://localhost/a.jpg",
            "https://airtableusercontent.com.evil.example/a.jpg",
            "https://evilairtableusercontent.com/a.jpg",
            "https://user:pw@v5.airtableusercontent.com/a.jpg",
            "https://v5.airtableusercontent.com:8443/a.jpg",
            "https://v5.airtableusercontent.com@evil.example/a.jpg",
            "file:///etc/passwd",
            "https://[bad/a.jpg",
        ):
            with self.subTest(url=url):
                out, get = self.fetch(url, _Resp())
                self.assertIsInstance(out, r2.HeadshotError)
                self.assertNotIn(url or "x://", str(out))
                get.assert_not_called()

    def test_redirect_inside_the_host_is_followed(self):
        hop = _Resp(302, headers={"Location": "https://dl.airtableusercontent.com/b.jpg"})
        (body, _), get = self.fetch(GOOD, hop, _Resp(body=b"two"))
        self.assertEqual(body, b"two")
        self.assertEqual(get.call_args_list[1].args[0], "https://dl.airtableusercontent.com/b.jpg")
        self.assertTrue(hop.closed)

    def test_redirect_elsewhere_is_refused(self):
        out, get = self.fetch(GOOD, _Resp(302, headers={"Location": "http://10.0.0.5/admin"}), _Resp())
        self.assertIsInstance(out, r2.HeadshotError)
        self.assertEqual(get.call_count, 1)

    def test_too_many_redirects(self):
        hops = [_Resp(302, headers={"Location": GOOD}) for _ in range(r2._FETCH_MAX_REDIRECTS + 1)]
        out, get = self.fetch(GOOD, *hops)
        self.assertIn("redirected too many times", str(out))
        self.assertEqual(get.call_count, r2._FETCH_MAX_REDIRECTS + 1)

    def test_size_limit_declared_and_streamed(self):
        with mock.patch.object(r2, "_FETCH_MAX_BYTES", 10):
            out, _ = self.fetch(GOOD, _Resp(headers={"Content-Length": "11"}))
            self.assertIn("too large", str(out))
            resp = _Resp(body=b"x" * 11)  # no (or a false) Content-Length
            out, _ = self.fetch(GOOD, resp)
            self.assertIn("too large", str(out))
            self.assertTrue(resp.closed)
            (body, _), _ = self.fetch(GOOD, _Resp(body=b"x" * 10))
            self.assertEqual(len(body), 10)

    def test_http_and_network_errors_keep_their_messages(self):
        out, _ = self.fetch(GOOD, _Resp(403))
        self.assertEqual(str(out), "Airtable attachment download answered HTTP 403")
        out, _ = self.fetch(GOOD, _Resp(204))
        self.assertIn("HTTP 204", str(out))
        out, _ = self.fetch(GOOD, requests.ConnectionError("https://secret"))
        self.assertEqual(str(out), "Airtable attachment download failed (ConnectionError)")


if __name__ == "__main__":
    unittest.main()
