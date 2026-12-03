from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase
from urllib.parse import parse_qs, urlsplit

import httpx

from gigatelegrammchat_pacanov_in_black.gmail import READ_SCOPE
from gigatelegrammchat_pacanov_in_black.gmail_link import GmailLink
from gigatelegrammchat_pacanov_in_black.repository import SQLiteRepository


class GmailLinkTests(IsolatedAsyncioTestCase):
    async def test_confirmation_is_private_single_use_and_removed_with_user(self):
        path = Path(self.enterContext(TemporaryDirectory())) / "test.sqlite3"
        db = SQLiteRepository(path)
        db.initialize()

        def google(request):
            self.assertEqual(request.url.host, "oauth2.googleapis.com")
            self.assertIn(b"code_verifier=", request.content)
            return httpx.Response(200, json={"scope": READ_SCOPE, "refresh_token": "private-refresh-token"})

        client = await self.enterAsyncContext(httpx.AsyncClient(transport=httpx.MockTransport(google)))
        link = GmailLink({"GMAIL_OAUTH_CLIENT_ID": "id", "GMAIL_OAUTH_CLIENT_SECRET": "secret",
                          "GMAIL_OAUTH_REDIRECT_URI": "https://bot.example/auth/google"}, db, client)
        state = parse_qs(urlsplit(link.begin(100)).query)["state"][0]
        receipt = await link.callback(state, "code")
        with self.assertRaises(ValueError):
            await link.callback(state, "code")
        self.assertFalse(link.confirm(200, receipt))
        self.assertIsNone(link.mail_for(100))
        self.assertTrue(link.confirm(100, receipt))
        self.assertFalse(link.confirm(100, receipt))
        self.assertIsNone(link.mail_for(200))
        self.assertIsNotNone(link.mail_for(100))
        self.assertNotIn(b"private-refresh-token", path.read_bytes())
        db.delete_user(100)
        self.assertIsNone(link.mail_for(100))
