import imaplib
import json
from email.message import EmailMessage
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from gigatelegrammchat_pacanov_in_black.calendar_mcp import MCPError
from gigatelegrammchat_pacanov_in_black.mail_imap import ImapMailTools

SECRET_TAIL = "СЕКРЕТНЫЙ-ХВОСТ-ПИСЬМА"


def plain_message() -> bytes:
    message = EmailMessage()
    message["From"] = "Иван Петров <ivan@example.com>"
    message["Subject"] = "Отчёт за ноябрь"
    message["Date"] = "Wed, 03 Dec 2026 05:05:00 +0000"
    message.set_content("Привет! " + "Цифры по проекту в приложении. " * 20 + SECRET_TAIL)
    return message.as_bytes()


def html_message() -> bytes:
    message = EmailMessage()
    message["From"] = "noreply@bank.example"
    message["Subject"] = "Срочно: подтвердите платёж"
    message["Date"] = "Wed, 03 Dec 2026 10:00:00 +0900"
    message.set_content("Текстовая версия недоступна")
    message.add_alternative(
        "<html><head><style>p{color:red}</style></head><body><p>Платёж&nbsp;на 5&nbsp;000 ₽</p>"
        "<script>alert(1)</script></body></html>",
        subtype="html",
    )
    message.get_body(("plain",)).set_content("")  # пустая plain-часть: берём HTML
    return message.as_bytes()


class FakeIMAP:
    instances: list["FakeIMAP"] = []
    messages = {"7": plain_message(), "8": html_message(), "9": plain_message()}
    login_error = False

    def __init__(self, host: str, port: int, timeout: float | None = None):
        self.host, self.port, self.timeout = host, port, timeout
        self.readonly = None
        self.fetches: list[tuple[str, str]] = []
        self.logged_out = False
        FakeIMAP.instances.append(self)

    def login(self, user: str, password: str):
        if FakeIMAP.login_error:
            raise imaplib.IMAP4.error("AUTHENTICATIONFAILED")
        return "OK", [b"Logged in"]

    def select(self, mailbox: str, readonly: bool = False):
        self.readonly = readonly
        return "OK", [b"3"]

    def uid(self, command: str, *args):
        if command == "SEARCH":
            self.search = args
            return "OK", [b"7 8 9"]
        if command == "FETCH":
            uid, spec = args
            self.fetches.append((uid, spec))
            return "OK", [(f"1 (UID {uid} BODY[]<0> {{100}}".encode(), self.messages[uid]), b")"]
        raise AssertionError(f"Неожиданная команда {command}")

    def store(self, *args):  # отметка писем запрещена
        raise AssertionError("Флаги писем не должны меняться")

    def logout(self):
        self.logged_out = True
        return "BYE", [b""]


class MailTests(IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        FakeIMAP.instances.clear()
        FakeIMAP.login_error = False
        self.enterContext(patch("imaplib.IMAP4_SSL", FakeIMAP))
        self.tools = ImapMailTools.from_settings({
            "MAIL_IMAP_HOST": "imap.yandex.ru",
            "MAIL_IMAP_USER": "demo@yandex.ru",
            "MAIL_IMAP_PASSWORD": "app-password",
        })

    async def test_returns_only_metadata_and_snippet_without_marking_read(self) -> None:
        result = await self.tools.call_tool("get_unread_emails", {"limit": 2})
        data = result["structuredContent"]
        server = FakeIMAP.instances[0]
        self.assertEqual((server.host, server.port), ("imap.yandex.ru", 993))
        self.assertTrue(server.readonly)
        self.assertEqual(server.search, (None, "UNSEEN"))
        self.assertEqual([uid for uid, _ in server.fetches], ["9", "8"], "сначала новые")
        self.assertTrue(all("BODY.PEEK" in spec for _, spec in server.fetches))
        self.assertTrue(server.logged_out)

        self.assertEqual((data["unread_total"], data["shown"]), (3, 2))
        newest, bank = data["emails"]
        self.assertEqual(set(newest), {"from", "subject", "date", "snippet"})
        self.assertEqual(newest["from"], "Иван Петров <ivan@example.com>")
        self.assertEqual(newest["subject"], "Отчёт за ноябрь")
        self.assertEqual(newest["date"], "чт 03.12 14:05")
        self.assertLessEqual(len(newest["snippet"]), 201)
        self.assertTrue(newest["snippet"].startswith("Привет! Цифры по проекту"))
        self.assertNotIn(SECRET_TAIL, json.dumps(data, ensure_ascii=False), "полное тело не передаётся")

        self.assertEqual(bank["from"], "noreply@bank.example")
        self.assertEqual(bank["subject"], "Срочно: подтвердите платёж")
        self.assertEqual(bank["snippet"], "Платёж на 5 000 ₽")

    async def test_default_limit_and_bounds(self) -> None:
        data = (await self.tools.call_tool("get_unread_emails", {}))["structuredContent"]
        self.assertEqual(data["shown"], 3)
        data = (await self.tools.call_tool("get_unread_emails", {"limit": 50}))["structuredContent"]
        self.assertEqual(data["shown"], 3)

    async def test_login_failure_raises_mail_error(self) -> None:
        FakeIMAP.login_error = True
        with self.assertRaises(MCPError):
            await self.tools.call_tool("get_unread_emails", {"limit": 5})
        self.assertTrue(FakeIMAP.instances[0].logged_out)

    async def test_settings_require_credentials(self) -> None:
        with self.assertRaises(ValueError):
            ImapMailTools.from_settings({"MAIL_IMAP_HOST": "imap.gmail.com"})
        with self.assertRaises(ValueError):
            ImapMailTools.from_settings({
                "MAIL_IMAP_HOST": "imap.gmail.com", "MAIL_IMAP_USER": "a", "MAIL_IMAP_PASSWORD": "b",
                "MAIL_IMAP_PORT": "abc",
            })

    async def test_tool_description(self) -> None:
        (tool,) = await self.tools.list_tools()
        self.assertEqual(tool["name"], "get_unread_emails")
        self.assertEqual(tool["inputSchema"]["properties"]["limit"]["maximum"], 10)
