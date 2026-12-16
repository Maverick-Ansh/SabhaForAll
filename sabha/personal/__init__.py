"""Personal: Sabha as the owner's personal agent (PROTOCOL.md section 31).

One agent (the crew Lead by default) with the owner's own channels as tools: email (sabha/personal/mail.py), calendar
(agenda.py), phone calls in its own voice (phone.py), Telegram text and voice notes, and messages to the owner. The
same tools are in every Talk thread; Telegram messages that are not /commands go to the "Personal" Talk thread, and a
voice note is heard (Whisper) and answered with text and a voice note (Kokoro).

Safety: anything that reaches only the owner runs at once. Anything that reaches someone else (an email, an
invitation, a call) waits for the owner: an approval request goes to Telegram (/approve ID, /deny ID) and the app.
Every action is written to <data>/personal/audit.jsonl.

Settings: <data>/personal/personal.json (mode 600): owner {name, email, phone, tz}, calendar {ics_url},
mail {imap_host, imap_port}, voice {voice, lang}, agent, contacts[]. Secrets CALENDAR_ICS_URL, IMAP_HOST, OWNER_NAME,
OWNER_EMAIL, OWNER_PHONE, OWNER_TZ fill empty fields. SMTP, Twilio and Telegram credentials are the Notifications ones.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import logging
import os
import re
import secrets
import shutil
import subprocess
import tempfile
import time
import urllib.parse
import urllib.request
from pathlib import Path

from aiohttp import web

from ..util import ApiError, now, short
from . import agenda, mail, phone

log = logging.getLogger("sabha.personal")

ENV = {"CALENDAR_ICS_URL": ("calendar", "ics_url"), "IMAP_HOST": ("mail", "imap_host"), "OWNER_NAME": ("owner", "name"),
       "OWNER_EMAIL": ("owner", "email"), "OWNER_PHONE": ("owner", "phone"), "OWNER_TZ": ("owner", "tz")}
DEFAULTS = {"owner": {"name": "", "email": "", "phone": "", "tz": "Asia/Kolkata"}, "calendar": {"ics_url": ""},
            "mail": {"imap_host": "", "imap_port": 993}, "voice": {"voice": "", "lang": "en-IN"}, "agent": "Lead",
            "thread_id": "", "contacts": [], "rules": ""}
SECRET_FIELDS = {("calendar", "ics_url")}
OUTWARD = ("send_email", "add_event", "call_phone")

PERSONAL_RULES = """
YOU ARE ALSO THE OWNER'S PERSONAL AGENT. Owner: {owner}. Their time now: {now} ({tz}).
Tools for the owner's life: check_email, read_email, send_email, agenda, add_event, call_phone, message_me, contacts,
save_contact, approvals. Connected now: {connected}. Not set up: {missing} (say so plainly if asked for those).
- Anything that reaches only the owner runs at once. Anything that reaches someone else (an email, an invitation, a
  call) WAITS FOR THE OWNER'S APPROVAL: tell them it is waiting and that they can /approve it on Telegram or in the app.
- Read before you act: check the calendar before proposing a time, read the email before replying to it.
- Never invent an email address or a phone number: look in contacts, or ask the owner.
- Times are the owner's local time. Write dates as YYYY-MM-DD HH:MM.
"""

PHONE_RULES = """You are {agent}, {owner_name}'s personal assistant, on a phone call{with_who}. Purpose of the call: {purpose}
Speak like a person on the phone: one to three short sentences per turn, no lists, no markdown, no emojis.
Listen to what they say and answer it. Do not make promises for {owner_name} beyond the purpose.
When the purpose is done or they want to end, say a short goodbye and put [END] at the very end of that turn."""

TOOLS = [
    {"type": "function", "function": {"name": "check_email", "description": "The owner's newest emails (sender, subject, date, unread). "
     "query: words to look for (on Gmail its search syntax works: from:bank newer_than:3d is:important).",
     "parameters": {"type": "object", "properties": {"query": {"type": "string"}, "unread_only": {"type": "boolean"},
                                                     "limit": {"type": "integer"}}}}},
    {"type": "function", "function": {"name": "read_email", "description": "Read one email in full by the id check_email gave.",
     "parameters": {"type": "object", "properties": {"id": {"type": "string"}}, "required": ["id"]}}},
    {"type": "function", "function": {"name": "send_email", "description": "Send an email from the owner's account. To the owner "
     "it goes at once; to anyone else it waits for the owner's approval. reply_to_id: the id of an email this answers.",
     "parameters": {"type": "object", "properties": {"to": {"type": "array", "items": {"type": "string"}}, "subject": {"type": "string"},
                                                     "body": {"type": "string"}, "reply_to_id": {"type": "string"}},
                    "required": ["to", "subject", "body"]}}},
    {"type": "function", "function": {"name": "agenda", "description": "The owner's calendar: events from today for `days` days "
     "(default 1), or from `start` (YYYY-MM-DD).", "parameters": {"type": "object", "properties": {
         "days": {"type": "number"}, "start": {"type": "string"}}}}},
    {"type": "function", "function": {"name": "add_event", "description": "Put an event on the owner's calendar (an invitation to "
     "the owner). invite: other people's emails (that waits for the owner's approval).", "parameters": {"type": "object", "properties": {
         "title": {"type": "string"}, "start": {"type": "string", "description": "YYYY-MM-DD HH:MM, owner's local time"},
         "minutes": {"type": "integer", "description": "length, default 60"}, "location": {"type": "string"},
         "notes": {"type": "string"}, "invite": {"type": "array", "items": {"type": "string"}}},
         "required": ["title", "start"]}}},
    {"type": "function", "function": {"name": "call_phone", "description": "Phone call in your own voice. No `to`: call the owner. "
     "converse=true: a two-way conversation for `purpose` (you hear them and answer); false: you read `message` out. "
     "Calling anyone but the owner waits for the owner's approval.", "parameters": {"type": "object", "properties": {
         "to": {"type": "string", "description": "a phone number with country code, or a contact's name"},
         "message": {"type": "string"}, "converse": {"type": "boolean"}, "purpose": {"type": "string"}}}}},
    {"type": "function", "function": {"name": "message_me", "description": "Reach the owner now: via telegram (default; voice=true "
     "adds a voice note), ntfy, whatsapp, email or call (rings their phone or Telegram and reads it out).",
     "parameters": {"type": "object", "properties": {"text": {"type": "string"}, "via": {"type": "string"}, "voice": {"type": "boolean"}},
                    "required": ["text"]}}},
    {"type": "function", "function": {"name": "contacts", "description": "Look people up in the owner's contacts (name, email, phone).",
     "parameters": {"type": "object", "properties": {"query": {"type": "string"}}}}},
    {"type": "function", "function": {"name": "save_contact", "description": "Add or update a contact (only with details the owner gave).",
     "parameters": {"type": "object", "properties": {"name": {"type": "string"}, "email": {"type": "string"}, "phone": {"type": "string"},
                                                     "notes": {"type": "string"}}, "required": ["name"]}}},
    {"type": "function", "function": {"name": "approvals", "description": "Actions waiting for the owner's approval, and how the last ones went.",
     "parameters": {"type": "object", "properties": {}}}},
]
NAMES = {t["function"]["name"] for t in TOOLS}


def _digits(s: str) -> str:
    return re.sub(r"\D", "", s or "")[-10:]


def _on_loop(loop) -> bool:
    try:
        return asyncio.get_running_loop() is loop
    except RuntimeError:
        return False


class Personal:
    def __init__(self, hub):
        self.hub = hub
        self.dir = Path(hub.cfg.data_dir) / "personal"
        self.dir.mkdir(parents=True, exist_ok=True)
        self.path = self.dir / "personal.json"
        self.cfg = self._load()
        self.pending: dict[str, dict] = {}
        self.calls: dict[str, dict] = {}
        self.lock = asyncio.Lock()
        try:
            for a in json.loads((self.dir / "approvals.json").read_text("utf-8")):
                self.pending[a["id"]] = a
        except (OSError, ValueError):
            pass

    # ------------------------------------------------------------ settings

    def _load(self) -> dict:
        try:
            d = json.loads(self.path.read_text("utf-8"))
        except (OSError, ValueError):
            d = {}
        cfg = {k: (dict(v) if isinstance(v, dict) else list(v) if isinstance(v, list) else v) for k, v in DEFAULTS.items()}
        for k, v in d.items():
            if isinstance(cfg.get(k), dict) and isinstance(v, dict):
                cfg[k].update(v)
            else:
                cfg[k] = v
        filled = False
        for name, (sec, field) in ENV.items():
            if os.environ.get(name) and not cfg[sec].get(field):
                cfg[sec][field] = os.environ[name].strip()
                filled = True
        if filled:
            self._write(cfg)
        return cfg

    def _write(self, cfg: dict | None = None) -> None:
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(cfg or self.cfg, indent=1), "utf-8")
        try:
            tmp.chmod(0o600)
        except OSError:
            pass
        tmp.replace(self.path)

    def _save_pending(self) -> None:
        keep = sorted(self.pending.values(), key=lambda a: a["created"])[-200:]
        (self.dir / "approvals.json").write_text(json.dumps(keep, indent=1), "utf-8")

    def audit(self, what: str, **kw) -> None:
        with open(self.dir / "audit.jsonl", "a", encoding="utf-8") as f:
            f.write(json.dumps({"ts": now(), "what": what, **kw}, ensure_ascii=False) + "\n")

    def owner(self) -> dict:
        o = dict(self.cfg["owner"])
        n = self.hub.notifier
        o["email"] = o.get("email") or n.ch("email").get("to") or n.ch("email").get("user") or ""
        o["phone"] = o.get("phone") or n.ch("call").get("to") or n.ch("whatsapp").get("phone") or ""
        o["tz"] = o.get("tz") or "Asia/Kolkata"
        return o

    def connectors(self) -> dict:
        n = self.hub.notifier
        smtp, call, tg = n.ch("email"), n.ch("call"), n.ch("telegram")
        voice_ok = bool(getattr(self.hub, "voice", None) and self.hub.voice.installed())
        rows = {
            "email": {"ok": mail.ready(smtp), "how": "in the app: Crew > Alerts > Email (Gmail: smtp.gmail.com, 465, your address, an app "
                      "password), or secrets SMTP_HOST, SMTP_PORT, SMTP_USER, SMTP_PASSWORD; reading uses IMAP on the same account"},
            "calendar": {"ok": bool(self.cfg["calendar"].get("ics_url")), "how": "in the app: Crew > Personal > Calendar, paste Google Calendar > Settings > "
                         "your calendar > Secret address in iCal format (or secret CALENDAR_ICS_URL). New events are emailed invitations (needs email)"},
            "phone": {"ok": phone.ready(call), "how": "in the app: Crew > Alerts > Phone call, provider twilio (or secrets TWILIO_SID, TWILIO_TOKEN, "
                      "TWILIO_FROM, OWNER_PHONE); a trial account calls only numbers verified in Twilio"},
            "telegram": {"ok": bool(tg.get("bot_token") and tg.get("chat_id")), "how": "in the app: Crew > Alerts > Telegram (or secrets TELEGRAM_BOT_TOKEN, "
                         "TELEGRAM_CHAT_ID), then just text or send a voice note to your bot"},
            "telegram_call": {"ok": bool(call.get("telegram_user")), "how": "in the app: Crew > Alerts > Phone call, provider telegram + your "
                              "@username (allow @CallMeBot_txtbot once): a free one-way Telegram voice call"},
            "voice": {"ok": voice_ok, "how": "the voice server (Talk > voice setup): Kokoro speaks, Whisper listens"},
        }
        return rows

    def public(self) -> dict:
        cfg = json.loads(json.dumps(self.cfg))
        for sec, field in SECRET_FIELDS:
            if cfg.get(sec, {}).get(field):
                cfg[sec][field] = "(set)"
        return {"settings": cfg, "owner": self.owner(), "connectors": self.connectors(),
                "approvals": sorted(self.pending.values(), key=lambda a: -a["created"])[:30],
                "calls": sorted(({k: v for k, v in c.items() if k != "msgs"} for c in self.calls.values()), key=lambda c: -c["created"])[:10],
                "tools": sorted(NAMES)}

    def update(self, body: dict) -> dict:
        for sec in ("owner", "calendar", "mail", "voice"):
            if isinstance(body.get(sec), dict):
                for k, v in body[sec].items():
                    if k in DEFAULTS[sec] and v != "(set)":
                        self.cfg[sec][k] = v if isinstance(v, (int, float)) else str(v or "").strip()
        if isinstance(body.get("agent"), str) and body["agent"].strip():
            self.cfg["agent"] = body["agent"].strip()
        if isinstance(body.get("rules"), str):
            self.cfg["rules"] = body["rules"].strip()[:3000]
        if isinstance(body.get("contacts"), list):
            self.cfg["contacts"] = [c for c in body["contacts"] if isinstance(c, dict) and c.get("name")][:500]
        self._write()
        return self.public()

    # ------------------------------------------------------------ prompt

    def rules(self) -> str:
        o = self.owner()
        try:
            from zoneinfo import ZoneInfo
            t = dt.datetime.now(ZoneInfo(o["tz"])).strftime("%A %Y-%m-%d %H:%M")
        except Exception:  # noqa: BLE001
            t = time.strftime("%Y-%m-%d %H:%M")
        con = self.connectors()
        who = o.get("name") or "the owner"
        if o.get("email"):
            who += f" <{o['email']}>"
        return PERSONAL_RULES.format(owner=who, now=t, tz=o["tz"], connected=", ".join(k for k, v in con.items() if v["ok"]) or "nothing yet",
                                     missing=", ".join(k for k, v in con.items() if not v["ok"]) or "nothing") + "\n" + self.cfg["rules"]

    # ------------------------------------------------------------ tools (blocking: Talk runs them in a thread)

    def _contact(self, ref: str) -> dict | None:
        r = str(ref or "").strip().lower()
        for c in self.cfg["contacts"]:
            if r and r in (c.get("name") or "").lower():
                return c
        return None

    def _is_owner(self, email_or_phone: str) -> bool:
        o = self.owner()
        v = str(email_or_phone or "").strip().lower()
        if "@" in v:
            return bool(o.get("email")) and v == o["email"].lower()
        return bool(_digits(v)) and _digits(v) == _digits(o.get("phone") or "")

    def run_tool(self, name: str, args: dict, origin: str = "") -> tuple[str, dict]:
        step = {"tool": name, "label": name.replace("_", " ")}
        try:
            text, label = self._run(name, args, origin)
            step["label"] = label or step["label"]
            step["result"] = short(text.split("\n")[0], 90)
            return text, step
        except ApiError as e:
            return e.message, {**step, "result": "not done"}
        except Exception as e:  # noqa: BLE001 (any connector failure is a message for the model)
            log.exception("personal tool %s", name)
            return f"{name} failed: {short(str(e), 300)}", {**step, "result": "failed"}

    def _need(self, key: str) -> None:
        c = self.connectors()[key]
        if not c["ok"]:
            raise ApiError(409, f"{key} is not set up on this box. To set it up: {c['how']}.")

    def _run(self, name: str, a: dict, origin: str) -> tuple[str, str]:
        n = self.hub.notifier
        if name == "check_email":
            self._need("email")
            rows = mail.inbox(n.ch("email"), self.cfg["mail"], str(a.get("query") or ""), bool(a.get("unread_only")), int(a.get("limit") or 10))
            self.audit("check_email", query=a.get("query") or "", n=len(rows), origin=origin)
            if not rows:
                return "No emails match.", "checked email"
            return "\n".join(f"[{r['id']}] {'UNREAD ' if r['unread'] else ''}{r['date']} | {r['from']} | {r['subject']}" for r in rows), \
                f"checked email ({len(rows)})"
        if name == "read_email":
            self._need("email")
            r = mail.read(n.ch("email"), self.cfg["mail"], str(a.get("id") or ""))
            self.audit("read_email", id=r["id"], subject=r["subject"], origin=origin)
            return (f"From: {r['from']}\nTo: {r['to']}\nDate: {r['date']}\nSubject: {r['subject']}\n"
                    + (f"Attachments: {', '.join(r['attachments'])}\n" if r["attachments"] else "")
                    + f"\n{r['text']}" + ("\n[cut]" if r["cut"] else "")), f"read “{short(r['subject'], 50)}”"
        if name == "send_email":
            self._need("email")
            to = [t.strip() for t in (a.get("to") if isinstance(a.get("to"), list) else [a.get("to")]) if str(t or "").strip()]
            to = [(self._contact(t) or {}).get("email") or t for t in to]
            bad = [t for t in to if "@" not in t]
            if not to or bad:
                raise ApiError(400, f"no email address for {', '.join(bad) or 'the recipient'}: look in contacts or ask the owner")
            args = {"to": to, "subject": str(a.get("subject") or "")[:250], "body": str(a.get("body") or ""), "reply_to_id": str(a.get("reply_to_id") or "")}
            if all(self._is_owner(t) for t in to):
                return self._do("send_email", args), f"emailed you: {short(args['subject'], 40)}"
            return self._ask("send_email", args, f"Send an email to {', '.join(to)}: “{args['subject']}”\n\n{short(args['body'], 700)}", origin), \
                "email waits for your approval"
        if name == "agenda":
            self._need("calendar")
            o = self.owner()
            start = agenda.parse_local(a["start"] + ("" if "T" in str(a["start"]) or " " in str(a["start"]) else " 00:00"), o["tz"]) if a.get("start") else None
            rows = agenda.upcoming(self.cfg["calendar"]["ics_url"], o["tz"], float(a.get("days") or 1), start)
            self.audit("agenda", days=a.get("days") or 1, n=len(rows), origin=origin)
            if not rows:
                return "Nothing on the calendar then.", "looked at the calendar"
            return "\n".join(f"{r['start'][:16].replace('T', ' ')}-{r['end'][11:16]} {r['title']}" + (f" @ {r['location']}" if r["location"] else "")
                             + (" (all day)" if r["all_day"] else "") for r in rows[:60]), f"looked at the calendar ({len(rows)})"
        if name == "add_event":
            self._need("email")
            o = self.owner()
            start = agenda.parse_local(str(a.get("start") or ""), o["tz"])
            args = {"title": str(a.get("title") or "")[:200], "start": start.isoformat(), "minutes": int(a.get("minutes") or 60),
                    "location": str(a.get("location") or ""), "notes": str(a.get("notes") or ""),
                    "invite": [(self._contact(x) or {}).get("email") or x for x in (a.get("invite") or []) if str(x).strip()]}
            others = [x for x in args["invite"] if not self._is_owner(x)]
            if not others:
                return self._do("add_event", args), f"calendar: {short(args['title'], 40)}"
            return self._ask("add_event", args, f"Invite {', '.join(others)} to “{args['title']}” at {start:%Y-%m-%d %H:%M}", origin), \
                "invitation waits for your approval"
        if name == "call_phone":
            self._need("phone")
            o = self.owner()
            to = str(a.get("to") or "").strip()
            c = self._contact(to) if to and not _digits(to) else None
            number = (c or {}).get("phone") or to or o.get("phone") or ""
            if not _digits(number):
                raise ApiError(400, f"no phone number for {to or 'the owner'}: look in contacts or ask the owner")
            args = {"to": number, "message": str(a.get("message") or ""), "converse": bool(a.get("converse")),
                    "purpose": str(a.get("purpose") or a.get("message") or ""), "who": (c or {}).get("name") or ("" if self._is_owner(number) else to),
                    "origin": origin}
            if not args["message"] and not args["purpose"]:
                raise ApiError(400, "say what the call is for (message, or purpose with converse=true)")
            if self._is_owner(number):
                return self._do("call_phone", args), "calling you"
            return self._ask("call_phone", args, f"Call {args['who'] or number} ({number}): " + (f"a conversation about: {args['purpose']}" if args["converse"]
                                                                                              else f"read out: {args['message']}"), origin), \
                "call waits for your approval"
        if name == "message_me":
            via = str(a.get("via") or "telegram").lower()
            text = str(a.get("text") or "").strip()
            if via == "telegram" and a.get("voice"):
                self._submit(self.tg_voice(text))
            res = n.send("personal", "From your agent", text, only=via)
            self.audit("message_me", via=via, text=short(text, 200), origin=origin, ok=bool(res and res[0].get("ok")))
            if not res:
                raise ApiError(409, f"{via} is not set up (Settings > Notifications)")
            return ("Sent." if res[0].get("ok") else f"Not sent: {res[0].get('info') or res[0]}"), f"messaged you on {via}"
        if name == "contacts":
            q = str(a.get("query") or "").lower()
            rows = [c for c in self.cfg["contacts"] if not q or q in json.dumps(c).lower()]
            return ("\n".join(f"{c['name']}: {c.get('email') or '-'} {c.get('phone') or ''} {c.get('notes') or ''}".strip() for c in rows[:40])
                    or "No contact matches."), f"contacts ({len(rows)})"
        if name == "save_contact":
            nm = str(a.get("name") or "").strip()
            c = next((x for x in self.cfg["contacts"] if x["name"].lower() == nm.lower()), None)
            if c is None:
                c = {"name": nm}
                self.cfg["contacts"].append(c)
            for k in ("email", "phone", "notes"):
                if a.get(k):
                    c[k] = str(a[k]).strip()
            self._write()
            self.audit("save_contact", name=nm, origin=origin)
            return f"Saved {nm}.", f"saved contact {short(nm, 30)}"
        if name == "approvals":
            rows = sorted(self.pending.values(), key=lambda x: -x["created"])[:12]
            return ("\n".join(f"{x['id']} {x['status']}: {short(x['summary'], 120)}" + (f" -> {short(x.get('result') or '', 120)}" if x.get("result") else "")
                              for x in rows) or "Nothing waiting."), "approvals"
        raise ApiError(404, f"no personal tool named {name}")

    # ------------------------------------------------------------ doing (after any approval)

    def _do(self, tool: str, a: dict) -> str:
        n = self.hub.notifier
        if tool == "send_email":
            ref = ""
            if a.get("reply_to_id"):
                try:
                    ref = mail.read(n.ch("email"), self.cfg["mail"], a["reply_to_id"]).get("message_id") or ""
                except Exception:  # noqa: BLE001
                    ref = ""
            mid = mail.send(n.ch("email"), a["to"], a["subject"], a["body"], in_reply_to=ref)
            self.audit("send_email", to=a["to"], subject=a["subject"], message_id=mid)
            return f"Email sent to {', '.join(a['to'])}."
        if tool == "add_event":
            o = self.owner()
            start = dt.datetime.fromisoformat(a["start"])
            end = start + dt.timedelta(minutes=int(a.get("minutes") or 60))
            to = [o["email"]] + [x for x in a.get("invite") or [] if x.lower() != o["email"].lower()]
            ics = agenda.invite(a["title"], start, end, n.ch("email")["user"], to, a.get("location") or "", a.get("notes") or "")
            mail.send(n.ch("email"), to, f"Invitation: {a['title']} @ {start:%a %d %b %H:%M}",
                      f"{a['title']}\n{start:%A %d %B %Y, %H:%M} - {end:%H:%M} ({o['tz']})" + (f"\n{a['location']}" if a.get("location") else "")
                      + (f"\n\n{a['notes']}" if a.get("notes") else "") + "\n\n(sent by your Sabha agent)", calendar=ics)
            self.audit("add_event", title=a["title"], start=a["start"], invite=to)
            return (f"Invitation for “{a['title']}” at {start:%Y-%m-%d %H:%M} sent to {', '.join(to)}. It shows on the calendar when "
                    "the invitation arrives (Google adds invitations automatically unless that setting is off).")
        if tool == "call_phone":
            cid = self._submit_call(a)
            return f"Calling {a.get('who') or a['to']} now (call {cid})." + (" I will tell you how it went." if a.get("converse") else "")
        raise ApiError(404, tool)

    def _ask(self, tool: str, args: dict, summary: str, origin: str) -> str:
        aid = "a" + secrets.token_hex(3)
        self.pending[aid] = {"id": aid, "tool": tool, "args": args, "summary": summary, "status": "pending", "created": now(),
                             "origin": origin, "result": ""}
        self._save_pending()
        self.audit("approval_asked", id=aid, tool=tool, summary=short(summary, 300), origin=origin)
        msg = f"Your agent asks: {summary}\n\n/approve {aid}   or   /deny {aid}"
        try:
            n = self.hub.notifier
            tg = n.ch("telegram")
            if tg.get("bot_token") and tg.get("chat_id"):
                n.tg_send(tg["chat_id"], msg)
            n.send("approval", "Approve?", summary)
            self._emit("personal.approval", {"approval": self.pending[aid]})
        except Exception:  # noqa: BLE001
            log.exception("approval notice")
        return f"Waiting for the owner's approval (id {aid}). It runs by itself once they approve; tell them it is waiting."

    async def decide(self, aid: str, yes: bool) -> dict:
        a = self.pending.get(aid)
        if a is None:
            raise ApiError(404, f"no approval {aid}")
        if a["status"] != "pending":
            return a
        a.update(status="approved" if yes else "denied", decided=now())
        self.audit("approval_" + a["status"], id=aid, tool=a["tool"])
        if yes:
            try:
                a["result"] = await asyncio.to_thread(self._do, a["tool"], a["args"])
                a["status"] = "done"
            except Exception as e:  # noqa: BLE001
                a.update(status="failed", result=short(str(e), 400))
        self._save_pending()
        self._tell_origin(a.get("origin") or "", f"The owner {'approved' if yes else 'declined'}: {short(a['summary'], 200)}"
                          + (f"\nResult: {a['result']}" if a.get("result") else ""))
        self._emit("personal.approval", {"approval": a})
        return a

    def _emit(self, type_: str, data: dict) -> None:
        """bus.emit from any thread (Talk tools run in worker threads)."""
        loop = getattr(self, "loop", None)
        try:
            if loop is not None and not _on_loop(loop):
                loop.call_soon_threadsafe(self.hub.bus.emit, type_, data)
            else:
                self.hub.bus.emit(type_, data)
        except Exception:  # noqa: BLE001
            log.exception("personal emit")

    def _tell_origin(self, origin: str, text: str) -> None:
        th = self.hub.store.threads.get(origin)
        if th is None:
            return
        loop = getattr(self, "loop", None)

        def go() -> None:
            self.hub.talk.append(th, "system", text)
            self.hub.talk._updated(th)
        if loop is not None and not _on_loop(loop):
            loop.call_soon_threadsafe(go)
        else:
            go()

    def _submit(self, coro) -> None:
        """Run a coroutine on the hub's loop from a worker thread (Talk tools run in threads)."""
        loop = getattr(self, "loop", None)
        if loop is None:
            return
        asyncio.run_coroutine_threadsafe(coro, loop)

    # ------------------------------------------------------------ the personal chat (Telegram, app)

    def _thread(self) -> dict:
        talk, st = self.hub.talk, self.hub.store
        th = st.threads.get(self.cfg.get("thread_id") or "")
        if th is None:
            agent = next((a for a in st.agents.values() if (a.get("name") or "").lower() == str(self.cfg.get("agent") or "").lower()), None) \
                or next(iter(st.agents.values()), None)
            if agent is None:
                raise ApiError(409, "no agent on the box yet")
            th = talk.create({"agent_id": agent["id"]})
            th["title"] = "Personal"
            talk._updated(th)
            self.cfg["thread_id"] = th["id"]
            self._write()
        return th

    async def chat(self, text: str, voice: bool = False, origin: str = "app") -> str:
        """One message from the owner -> the agent's reply (the Personal Talk thread, with every tool)."""
        talk = self.hub.talk
        th = self._thread()
        t0 = time.time()
        while th.get("busy") and time.time() - t0 < 120:
            await asyncio.sleep(1)
        r = await talk.post(th["id"], {"content": (f"[via {origin}] " if origin != "app" else "") + text, "voice": voice})
        task = talk.tasks.get(th["id"])
        if task is not None:
            try:
                await asyncio.wait_for(asyncio.shield(task), 600)
            except asyncio.TimeoutError:
                return "Still working on it; I will message you when it is done."
        msg = next((m for m in reversed(th["messages"]) if m.get("id") == r["assistant_id"]), None) \
            or next((m for m in reversed(th["messages"]) if m["role"] == "assistant"), {})
        self.audit("chat", origin=origin, voice=voice, said=short(text, 200), reply=short(msg.get("content") or "", 200))
        return (msg.get("content") or "").strip() or "(no reply)"

    async def on_telegram(self, m: dict) -> None:
        """A non-command Telegram message from the owner: text or a voice note."""
        n = self.hub.notifier
        tg = n.ch("telegram")
        chat = tg["chat_id"]
        voice_in = bool(m.get("voice"))
        await asyncio.to_thread(self._tg_action, "record_voice" if voice_in else "typing")
        text = m.get("text") or ""
        if voice_in:
            try:
                data = await asyncio.to_thread(self._tg_download, m["voice"])
                text = ((await self.hub.voice.stt(data)) or {}).get("text", "").strip()
            except Exception as e:  # noqa: BLE001
                await asyncio.to_thread(n.tg_send, chat, f"I could not hear that voice note ({short(str(e), 120)}). Send it as text?")
                return
            if not text:
                await asyncio.to_thread(n.tg_send, chat, "I could not make out any words in that voice note.")
                return
        try:
            ira_mgr = getattr(self.hub, "ira", None)
            if ira_mgr is not None:
                res = await ira_mgr.talk(text, source="telegram_voice" if voice_in else "telegram")
                raw_reply = ((res.get("message") or {}).get("text") or "").strip()
                reply = re.sub(r"\[(?:warm|happy|excited|laugh|think|curious|focused|surprised|concerned|sad|playful|proud|shy)\]\s*", "", raw_reply, flags=re.I).strip() or "(no reply)"
                traces = res.get("tool_trace") or []
                if traces:
                    used = ", ".join(t.get("tool", "") for t in traces[:4] if t.get("tool"))
                    if used:
                        reply += f"\n\n⚙️ Used: {used}"
            else:
                reply = await self.chat(text, voice=voice_in, origin="telegram voice" if voice_in else "telegram")
        except ApiError as e:
            reply = f"I could not answer: {e.message}"
        await asyncio.to_thread(n.tg_send, chat, (f"🎙 “{short(text, 300)}”\n\n" if voice_in else "") + reply[:3900])
        if voice_in:
            await self.tg_voice(reply)

    def _tg_action(self, action: str) -> None:
        tg = self.hub.notifier.ch("telegram")
        try:
            urllib.request.urlopen(f"https://api.telegram.org/bot{tg['bot_token']}/sendChatAction?"
                                   + urllib.parse.urlencode({"chat_id": tg["chat_id"], "action": action}), timeout=10).read()
        except Exception:  # noqa: BLE001
            pass

    def _tg_download(self, file_id: str) -> bytes:
        tok = self.hub.notifier.ch("telegram")["bot_token"]
        with urllib.request.urlopen(f"https://api.telegram.org/bot{tok}/getFile?file_id={urllib.parse.quote(file_id)}", timeout=20) as r:
            path = json.loads(r.read())["result"]["file_path"]
        with urllib.request.urlopen(f"https://api.telegram.org/file/bot{tok}/{path}", timeout=60) as r:
            return r.read()

    async def speak(self, text: str) -> bytes | None:
        """The agent's voice: WAV bytes from the voice server, or None when it is not running."""
        v = getattr(self.hub, "voice", None)
        if v is None or not v.installed():
            return None
        from ..voice import speakable
        body = {"text": speakable(text)[:1500]}
        if self.cfg["voice"].get("voice"):
            body["voice"] = self.cfg["voice"]["voice"]
        try:
            data, _, _ = await v.tts(body)
            return data
        except Exception:  # noqa: BLE001
            log.exception("tts")
            return None

    async def tg_voice(self, text: str) -> bool:
        wav = await self.speak(text)
        if not wav or not shutil.which("ffmpeg"):
            return False
        return await asyncio.to_thread(self._tg_send_voice, wav)

    def _tg_send_voice(self, wav: bytes) -> bool:
        tg = self.hub.notifier.ch("telegram")
        with tempfile.TemporaryDirectory() as d:
            src, ogg = Path(d) / "a.wav", Path(d) / "a.ogg"
            src.write_bytes(wav)
            r = subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", str(src), "-c:a", "libopus", "-b:a", "32k", str(ogg)],
                               capture_output=True, timeout=60)
            if r.returncode != 0:
                return False
            boundary = "sabha" + secrets.token_hex(8)
            body = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"chat_id\"\r\n\r\n{tg['chat_id']}\r\n"
                    f"--{boundary}\r\nContent-Disposition: form-data; name=\"voice\"; filename=\"reply.ogg\"\r\n"
                    f"Content-Type: audio/ogg\r\n\r\n").encode() + ogg.read_bytes() + f"\r\n--{boundary}--\r\n".encode()
            req = urllib.request.Request(f"https://api.telegram.org/bot{tg['bot_token']}/sendVoice", data=body, method="POST",
                                         headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
            try:
                with urllib.request.urlopen(req, timeout=60) as resp:
                    return resp.status == 200
            except Exception:  # noqa: BLE001
                return False

    async def command(self, cmd: str, arg: str) -> str | None:
        """Telegram /approve, /deny, /pending. None: not ours."""
        if cmd == "/pending":
            rows = [a for a in self.pending.values() if a["status"] == "pending"]
            return "\n\n".join(f"{a['id']}: {a['summary']}" for a in rows) or "Nothing is waiting for you."
        if cmd in ("/approve", "/deny"):
            ids = [x for x in arg.split() if x] or [a["id"] for a in self.pending.values() if a["status"] == "pending"][-1:]
            if not ids:
                return "Nothing is waiting for you."
            out = []
            for aid in ids:
                try:
                    a = await self.decide(aid, cmd == "/approve")
                    out.append(f"{aid}: {a['status']}" + (f" ({short(a['result'], 200)})" if a.get("result") else ""))
                except ApiError as e:
                    out.append(f"{aid}: {e.message}")
            return "\n".join(out)
        return None

    # ------------------------------------------------------------ calls

    def base_url(self) -> str:
        return (self.hub.notifier.app_link() or "").split("#")[0].rstrip("/")

    def _submit_call(self, a: dict) -> str:
        cid = "c" + secrets.token_hex(8)
        self.calls[cid] = {"id": cid, "to": a["to"], "who": a.get("who") or "", "converse": bool(a.get("converse")),
                           "purpose": a.get("purpose") or "", "message": a.get("message") or "", "origin": a.get("origin") or "",
                           "status": "dialing", "turns": [], "created": now(), "msgs": [], "pending": None}
        self.audit("call_phone", id=cid, to=a["to"], converse=bool(a.get("converse")), purpose=short(a.get("purpose") or a.get("message") or "", 200))
        loop = getattr(self, "loop", None)
        if loop is None:
            raise ApiError(409, "the hub is not running")
        fut = asyncio.run_coroutine_threadsafe(self._dial(cid), loop)
        fut.result(timeout=90)
        return cid

    async def _audio_url(self, text: str) -> str:
        base = self.base_url()
        if not base:
            return ""
        wav = await self.speak(text)
        if not wav:
            return ""
        name = secrets.token_urlsafe(18) + ".wav"
        (self.dir / "audio").mkdir(exist_ok=True)
        (self.dir / "audio" / name).write_bytes(wav)
        return f"{base}/hook/audio/{name}"

    def _first_line(self, c: dict) -> str:
        o = self.owner()
        if not c["converse"]:
            return c["message"]
        if not c["who"]:
            return f"Hi {o.get('name') or ''}, it is your agent. {c['purpose']}".strip()
        return f"Hello, this is the assistant of {o.get('name') or 'my owner'}, calling about: {c['purpose']}"

    async def _dial(self, cid: str) -> None:
        c = self.calls[cid]
        n = self.hub.notifier
        lang = self.cfg["voice"].get("lang") or "en-IN"
        first = self._first_line(c)
        audio = await self._audio_url(first)
        base = self.base_url()
        if c["converse"]:
            if not base:
                raise ApiError(409, "a conversation call needs the box's public link (Twilio calls the box back)")
            c["msgs"] = [{"role": "system", "content": self._phone_system(c)}, {"role": "assistant", "content": first}]
            c["turns"].append({"who": "agent", "text": first})
            twiml = phone.twiml_turn(first, audio, f"{base}/hook/twilio/{cid}/turn", lang)
        else:
            c["turns"].append({"who": "agent", "text": first})
            twiml = phone.twiml_message(first, audio, lang)
        cb = f"{base}/hook/twilio/{cid}/status" if base else ""
        rec = await asyncio.to_thread(phone.place, n.ch("call"), c["to"], twiml, "", cb)
        c.update(status="ringing", sid=rec.get("sid") or "", voice="agent" if audio else "twilio")

    def _phone_system(self, c: dict) -> str:
        o = self.owner()
        agent = self._thread_agent_name()
        return PHONE_RULES.format(agent=agent, owner_name=o.get("name") or "the owner",
                                  with_who=(f" with {c['who']}" if c["who"] else " with the owner themself"), purpose=c["purpose"])

    def _thread_agent_name(self) -> str:
        try:
            th = self._thread()
            return (self.hub.store.agents.get(th["agent_id"]) or {}).get("name") or "Sabha"
        except ApiError:
            return "Sabha"

    async def _answer(self, cid: str, said: str) -> tuple[str, bool]:
        from ..talk import stream_chat, strip_think
        c = self.calls[cid]
        th = self._thread()
        agent = self.hub.store.agents.get(th["agent_id"]) or {}
        model = self.hub.store.models.get(agent.get("model_id") or "")
        if model is None:
            return "Sorry, my model is not available right now. Goodbye.", True
        model = {**model, "extra_body": {**(model.get("extra_body") or {}), "chat_template_kwargs": {"enable_thinking": False}}}
        c["msgs"].append({"role": "user", "content": said or "(silence)"})
        text, _, _ = await stream_chat(self.hub.http, model, c["msgs"], None, max_tokens=220)
        text = strip_think(text or "").strip() or "Sorry, could you say that again?"
        end = "[END]" in text or len(c["turns"]) >= phone.MAX_TURNS * 2
        text = text.replace("[END]", "").strip()
        c["msgs"].append({"role": "assistant", "content": text})
        return text, end

    async def hook(self, request: web.Request) -> web.Response:
        cid, op = request.match_info["cid"], request.match_info["op"]
        c = self.calls.get(cid)
        params = dict(await request.post())
        url = self.base_url() + request.path_qs
        tok = self.hub.notifier.ch("call").get("twilio_token") or ""
        if c is None or not phone.valid_signature(tok, url, params, request.headers.get("X-Twilio-Signature", "")):
            return web.Response(status=403, text="forbidden")
        lang = self.cfg["voice"].get("lang") or "en-IN"
        xml = "application/xml"
        if op == "status":
            c["status"] = params.get("CallStatus") or "completed"
            await self._call_done(c)
            return web.Response(text="<Response/>", content_type=xml)
        if op == "turn":
            said = (params.get("SpeechResult") or "").strip()
            c["turns"].append({"who": "them", "text": said})
            c["status"] = "talking"
            if re.search(r"\b(bye|goodbye|hang up)\b", said, re.I) and len(said.split()) <= 6:
                c["pending"] = asyncio.get_running_loop().create_task(self._final("Okay, goodbye!"))
            else:
                c["pending"] = asyncio.get_running_loop().create_task(self._answer(cid, said))
        task = c.get("pending")
        if task is None:
            return web.Response(text=phone.twiml_turn("Sorry?", "", f"{self.base_url()}/hook/twilio/{cid}/turn", lang), content_type=xml)
        try:
            text, end = await asyncio.wait_for(asyncio.shield(task), 9)
        except asyncio.TimeoutError:
            return web.Response(text=phone.twiml_hold(f"{self.base_url()}/hook/twilio/{cid}/wait"), content_type=xml)
        c["pending"] = None
        c["turns"].append({"who": "agent", "text": text})
        audio = await self._audio_url(text)
        return web.Response(text=phone.twiml_turn(text, audio, f"{self.base_url()}/hook/twilio/{cid}/turn", lang, end=end), content_type=xml)

    async def _final(self, text: str) -> tuple[str, bool]:
        return text, True

    async def _call_done(self, c: dict) -> None:
        if c.get("reported"):
            return
        c["reported"] = True
        lines = "\n".join(f"{'Agent' if t['who'] == 'agent' else (c['who'] or 'You')}: {t['text']}" for t in c["turns"])
        self.audit("call_done", id=c["id"], status=c["status"], turns=len(c["turns"]))
        (self.dir / "calls").mkdir(exist_ok=True)
        (self.dir / "calls" / f"{c['id']}.json").write_text(json.dumps({k: v for k, v in c.items() if k not in ("msgs", "pending")}, indent=1), "utf-8")
        if c["converse"]:
            text = f"Call with {c['who'] or 'you'} ended ({c['status']}).\n\n{lines}"
            self._tell_origin(c.get("origin") or "", text)
            if c["who"]:
                try:
                    await self.hub.notifier.asend("personal", f"Call with {c['who']} ended", short(lines, 900), only="telegram")
                except Exception:  # noqa: BLE001
                    pass

    async def audio(self, request: web.Request) -> web.StreamResponse:
        name = request.match_info["name"]
        if not re.fullmatch(r"[A-Za-z0-9_\-]{20,40}\.wav", name):
            raise web.HTTPNotFound()
        p = self.dir / "audio" / name
        if not p.exists():
            raise web.HTTPNotFound()
        return web.FileResponse(p, headers={"Content-Type": "audio/wav", "Cache-Control": "no-store"})


def add_routes(router, hub_of, body_of) -> None:
    def ps(request) -> Personal:
        return hub_of(request).personal

    async def get(request):
        return web.json_response(ps(request).public())

    async def put(request):
        return web.json_response(ps(request).update(await body_of(request)))

    async def decide(request):
        b = await body_of(request)
        return web.json_response(await ps(request).decide(request.match_info["aid"], str(b.get("decision")) in ("approve", "yes", "true", "1")))

    async def chat(request):
        b = await body_of(request)
        if not str(b.get("text") or "").strip():
            raise ApiError(400, "text must say something")
        return web.json_response({"reply": await ps(request).chat(str(b["text"]), bool(b.get("voice")), "app")})

    async def tool(request):
        b = await body_of(request)
        name = str(b.get("name") or "")
        if name not in NAMES:
            raise ApiError(404, f"no personal tool named {name}")
        text, step = await asyncio.to_thread(ps(request).run_tool, name, b.get("args") if isinstance(b.get("args"), dict) else {}, "app")
        return web.json_response({"text": text, "step": step})

    async def hook(request):
        return await ps(request).hook(request)

    async def audio(request):
        return await ps(request).audio(request)

    router.add_get("/api/personal", get)
    router.add_put("/api/personal", put)
    router.add_post("/api/personal/approvals/{aid}", decide)
    router.add_post("/api/personal/chat", chat)
    router.add_post("/api/personal/tool", tool)
    router.add_post("/hook/twilio/{cid}/{op}", hook)  # outside /api: Twilio has no token; each request is signature-checked
    router.add_get("/hook/audio/{name}", audio)  # an unguessable name per clip, for Twilio <Play>
