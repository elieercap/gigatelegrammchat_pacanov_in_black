"""Проверки OAuth и чтения Gmail без реального ящика."""

import io
import json
from contextlib import chdir, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import AsyncMock, patch
from urllib.parse import parse_qs

import httpx
from dotenv import dotenv_values

from gigatelegrammchat_pacanov_in_black import gmail_setup
from gigatelegrammchat_pacanov_in_black.assistant import AssistantService
from gigatelegrammchat_pacanov_in_black.gmail import READ_SCOPE, GmailMailTools
from gigatelegrammchat_pacanov_in_black.mail_tools import MailError
from gigatelegrammchat_pacanov_in_black.site.settings import GMAIL_FIELDS, bot_environment


class GmailTests(IsolatedAsyncioTestCase):
    async def test_mail_list_skips_model_and_importance_uses_only_mail_snippets(self) -> None:
        mail = GmailMailTools(AsyncMock(), "web-id", "web-secret", "refresh")
        emails = [{"from": "Команда", "subject": "Расписание", "date": "чт 01.01 09:00", "snippet": "Срок сегодня"}]
        data = {"unread_total": 5, "shown": 1, "emails": emails, "unread_total_is_estimate": True}
        backend = AsyncMock()
        backend.complete.return_value = "Важное письмо от команды о расписании."
        assistant = AssistantService(backend, mail=mail)
        with patch.object(mail, "_fetch_unread", AsyncMock(return_value=data)) as fetch:
            basic = await assistant.unread_mail(5)
            backend.complete.assert_not_awaited()
            self.assertIn("около 5", basic)
            self.assertIn("Срок сегодня", basic)
            result = await assistant.unread_mail(10, important=True)
        self.assertEqual([call.args for call in fetch.await_args_list], [(5,), (10,)])
        self.assertEqual(result, backend.complete.return_value)
        self.assertEqual(json.loads(backend.complete.await_args.args[1]), emails)

    async def test_unread_inbox_returns_only_summary_and_does_not_change_messages(self) -> None:
        def google(request: httpx.Request) -> httpx.Response:
            if request.url.host == "oauth2.googleapis.com":
                self.assertEqual(request.method, "POST")
                self.assertEqual(parse_qs(request.content.decode()), {
                    "client_id": ["web-id"], "client_secret": ["web-secret"],
                    "refresh_token": ["refresh"], "grant_type": ["refresh_token"],
                })
                return httpx.Response(200, json={"access_token": "access"})
            self.assertEqual((request.url.host, request.method), ("gmail.googleapis.com", "GET"))
            self.assertEqual(request.headers["Authorization"], "Bearer access")
            if request.url.path.endswith("/messages"):
                self.assertEqual(request.url.params.get_list("labelIds"), ["INBOX", "UNREAD"])
                self.assertEqual(request.url.params["maxResults"], "2")
                return httpx.Response(200, json={
                    "messages": [{"id": "m2"}, {"id": "m1"}],
                    "nextPageToken": "more", "resultSizeEstimate": 5,
                })
            self.assertEqual(request.url.params["fields"], "labelIds,internalDate,snippet,payload(headers)")
            if request.url.path.endswith("/m1"):
                return httpx.Response(200, json={"labelIds": ["INBOX"]})
            return httpx.Response(200, json={
                "labelIds": ["INBOX", "UNREAD"], "internalDate": "0",
                "snippet": "Встреча&nbsp;с командой " + "!" * 250,
                "payload": {
                    "headers": [
                        {"name": "From", "value": "Команда <team@example.com>"},
                        {"name": "Subject", "value": "Расписание"},
                        {"name": "To", "value": "private@example.com"},
                    ],
                    "body": {"data": "full-message-data"},
                },
            })

        async with httpx.AsyncClient(transport=httpx.MockTransport(google)) as client:
            mail = GmailMailTools(client, "web-id", "web-secret", "refresh")
            response = await mail.call_tool("get_unread_emails", {"limit": 2})
        summary = response["structuredContent"]
        self.assertEqual(summary["unread_total"], 5)
        self.assertTrue(summary["unread_total_is_estimate"])
        self.assertEqual(summary["shown"], 1)
        self.assertEqual(summary["emails"], [{
            "from": "Команда <team@example.com>",
            "subject": "Расписание",
            "date": "чт 01.01 09:00",
            "snippet": ("Встреча с командой " + "!" * 250)[:200],
        }])

    async def test_revoked_access_reports_reconnect_without_exporting_secrets(self) -> None:
        def google(request: httpx.Request) -> httpx.Response:
            self.assertEqual(request.url.host, "oauth2.googleapis.com")
            return httpx.Response(400, json={"error": "invalid_grant", "error_description": "private"})
        async with httpx.AsyncClient(transport=httpx.MockTransport(google)) as client:
            mail = GmailMailTools(client, "web-id", "web-secret", "refresh")
            with self.assertRaisesRegex(MailError, "Подключите аккаунт заново"):
                await mail.call_tool("get_unread_emails", {})
            with self.assertRaises(ValueError):
                GmailMailTools.from_settings({GMAIL_FIELDS[0]: "web-id"}, client)
        with patch.dict("os.environ", dict.fromkeys(GMAIL_FIELDS, "private")):
            environment = bot_environment("telegram", "http://127.0.0.1/", "internal")
        self.assertTrue(set(GMAIL_FIELDS).isdisjoint(environment))


class GmailSetupTests(TestCase):
    def test_setup_writes_only_after_google_api_verification(self) -> None:
        def google(request: httpx.Request) -> httpx.Response:
            if request.url.host == "oauth2.googleapis.com":
                params = parse_qs(request.content.decode())
                self.assertEqual(params["redirect_uri"], [gmail_setup.REDIRECT_URI])
                self.assertEqual(params["code"], ["authorization"])
                self.assertGreaterEqual(len(params["code_verifier"][0]), 43)
                return httpx.Response(200, json={
                    "access_token": "access", "refresh_token": "refresh", "scope": READ_SCOPE,
                })
            self.assertEqual(request.headers["Authorization"], "Bearer access")
            self.assertTrue(request.url.path.endswith("/profile"))
            self.assertEqual(request.url.params["fields"], "emailAddress")
            self.assertNotIn("GMAIL_OAUTH_REFRESH_TOKEN", dotenv_values(".env"))
            return httpx.Response(profile_status, json={"emailAddress": "private@example.com"})

        with TemporaryDirectory() as directory, chdir(directory):
            env = Path(".env")
            env.write_text("BOT_TOKEN=existing", encoding="utf-8")
            Path("client.json").write_text(json.dumps({"web": {
                "client_id": "web-id", "client_secret": "web-secret",
                "redirect_uris": [gmail_setup.REDIRECT_URI],
            }}), encoding="utf-8")
            for profile_status in (403, 200):
                transport = httpx.MockTransport(google)
                with (
                    patch.object(gmail_setup, "_receive_code", return_value="authorization"),
                    patch("sys.argv", ["gmail_setup", "client.json"]),
                    patch.object(gmail_setup.httpx, "Client", return_value=httpx.Client(transport=transport)),
                    redirect_stdout(io.StringIO()) as output,
                ):
                    if profile_status == 403:
                        with self.assertRaisesRegex(SystemExit, "403"):
                            gmail_setup.main()
                        self.assertEqual(env.read_text(encoding="utf-8"), "BOT_TOKEN=existing")
                    else:
                        gmail_setup.main()
                        self.assertNotIn("private@example.com", output.getvalue())
                        self.assertNotIn("web-secret", output.getvalue())
            self.assertEqual(dict(dotenv_values(env)), {
                "BOT_TOKEN": "existing",
                "GMAIL_OAUTH_CLIENT_ID": "web-id",
                "GMAIL_OAUTH_CLIENT_SECRET": "web-secret",
                "GMAIL_OAUTH_REFRESH_TOKEN": "refresh",
            })
