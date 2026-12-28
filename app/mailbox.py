"""邮箱：用设置页里的工作邮箱 + 授权码，走 IMAP 收信、SMTP 发信。

163 / 126 / yeah / QQ 等邮箱要求 IMAP 登录后先发 ID 指令，否则会报
"Unsafe Login"。这里统一处理，并把常见错误翻成中文提示。
"""
from __future__ import annotations

import email
import html as _html_lib
import imaplib
import mimetypes
import re
import smtplib
import socket
import ssl
from email import policy as _policy
from email.message import EmailMessage
from email.utils import formataddr, parseaddr, parsedate_to_datetime
from pathlib import Path

imaplib.Commands["ID"] = ("AUTH",)

IMAP_TIMEOUT = 25
SMTP_TIMEOUT = 30

_IMAP_HOSTS = {
    "163.com": "imap.163.com",
    "126.com": "imap.126.com",
    "yeah.net": "imap.yeah.net",
    "qq.com": "imap.qq.com",
    "foxmail.com": "imap.qq.com",
    "gmail.com": "imap.gmail.com",
    "outlook.com": "outlook.office365.com",
    "hotmail.com": "outlook.office365.com",
    "live.com": "outlook.office365.com",
    "139.com": "imap.139.com",
}
_SMTP_HOSTS = {
    "163.com": "smtp.163.com",
    "126.com": "smtp.126.com",
    "yeah.net": "smtp.yeah.net",
    "qq.com": "smtp.qq.com",
    "foxmail.com": "smtp.qq.com",
    "gmail.com": "smtp.gmail.com",
    "outlook.com": "smtp.office365.com",
    "hotmail.com": "smtp.office365.com",
    "live.com": "smtp.office365.com",
    "139.com": "smtp.139.com",
}

_FOLDER_ALIASES = {
    "收件箱": "INBOX", "inbox": "INBOX", "收信": "INBOX",
    "已发送": "\\Sent", "发件箱": "\\Sent", "sent": "\\Sent",
    "草稿箱": "\\Drafts", "草稿": "\\Drafts", "drafts": "\\Drafts",
    "垃圾箱": "\\Junk", "垃圾邮件": "\\Junk", "junk": "\\Junk",
    "已删除": "\\Trash", "废纸篓": "\\Trash", "trash": "\\Trash",
}

MISSING_EMAIL = ("设置里还没有填好工作邮箱。请打开设置（Ctrl+,）→ 工作信息，填好工作邮箱和邮箱授权码"
                 "（授权码在邮箱网页版「设置 → POP3/SMTP/IMAP」里开启服务后获取）。")
MISSING_CODE = ("设置里还没有填邮箱授权码。请打开设置（Ctrl+,）→ 工作信息，填好工作邮箱和授权码"
                "（授权码在邮箱网页版「设置 → POP3/SMTP/IMAP」里开启服务后获取）。")


class MailError(Exception):
    """带中文说明的邮箱错误，可直接回给模型/用户。"""


def _short_err(e: Exception, limit: int = 160) -> str:
    s = str(e)
    if isinstance(s, bytes):
        s = s.decode("utf-8", "replace")
    s = re.sub(r"\s+", " ", s).strip()
    return s[:limit]


def _creds(cfg) -> tuple[str, str]:
    addr = (cfg.get("work.email", "") or "").strip()
    code = (cfg.get("work.email_auth_code", "") or "").strip()
    if not addr or "@" not in addr:
        raise MailError(MISSING_EMAIL)
    if not code:
        raise MailError(MISSING_CODE)
    return addr, code


def _imap_target(cfg, addr: str) -> tuple[str, int]:
    domain = addr.rsplit("@", 1)[-1].lower()
    host = (cfg.get("mail.imap_host", "") or "").strip() or _IMAP_HOSTS.get(domain, f"imap.{domain}")
    port = int(cfg.get("mail.imap_port", 0) or 993)
    return host, port


def _smtp_target(cfg, addr: str) -> tuple[str, int]:
    domain = addr.rsplit("@", 1)[-1].lower()
    host = (cfg.get("mail.smtp_host", "") or "").strip() or _SMTP_HOSTS.get(domain, f"smtp.{domain}")
    port = int(cfg.get("mail.smtp_port", 0) or 465)
    return host, port


# ------------------------------------------------------------ IMAP

def _connect_imap(cfg) -> imaplib.IMAP4_SSL:
    addr, code = _creds(cfg)
    host, port = _imap_target(cfg, addr)
    try:
        M = imaplib.IMAP4_SSL(host, port, ssl_context=ssl.create_default_context(), timeout=IMAP_TIMEOUT)
    except (socket.timeout, OSError, ssl.SSLError) as e:
        raise MailError(f"连不上邮箱收信服务器 {host}:{port}：{_short_err(e)}。请检查网络，或确认邮箱已开启 IMAP 服务。") from e
    except imaplib.IMAP4.error as e:
        raise MailError(f"邮箱收信服务器返回错误：{_short_err(e)}") from e
    try:
        M.login(addr, code)
    except imaplib.IMAP4.error as e:
        try:
            M.logout()
        except Exception:
            pass
        raise MailError(f"邮箱登录失败（IMAP）：{_short_err(e)}。请到设置里核对工作邮箱和授权码，"
                        f"并确认邮箱网页版已开启 IMAP/SMTP 服务。") from e
    try:
        M.xatom("ID", '("name" "fangfang" "version" "1.0" "vendor" "fangfang-agent")')
    except Exception:
        pass
    return M


def _logout(M) -> None:
    try:
        M.logout()
    except Exception:
        pass


def _folders(M) -> list[tuple[str, list[str]]]:
    out: list[tuple[str, list[str]]] = []
    try:
        typ, data = M.list()
    except Exception:
        return out
    if typ != "OK" or not data:
        return out
    for raw in data:
        line = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else str(raw)
        m = re.match(r'^\(([^)]*)\)\s+"([^"]*)"\s+(.*)$', line)
        if not m:
            continue
        flags, _delim, rest = m.groups()
        rest = rest.strip()
        name = rest[1:-1] if rest.startswith('"') and rest.endswith('"') and len(rest) >= 2 else rest
        out.append((name, flags.split()))
    return out


def _resolve_folder(M, folder: str) -> str:
    raw = (folder or "收件箱").strip().strip('"')
    key = raw.lower()
    target = None
    for k, v in _FOLDER_ALIASES.items():
        if k.lower() == key:
            target = v
            break
    if target is None:
        target = raw
    if target.upper() == "INBOX":
        return "INBOX"
    folders = _folders(M)
    if target.startswith("\\"):
        for name, flags in folders:
            if any(f.lower() == target.lower() for f in flags):
                return name
        raise MailError(f"邮箱里没找到「{raw}」文件夹。可用：收件箱、已发送、草稿箱、垃圾箱、已删除。")
    for name, _flags in folders:
        if name == target or name.lower() == target.lower():
            return name
    raise MailError(f"邮箱里没找到「{raw}」文件夹。可用：收件箱、已发送、草稿箱、垃圾箱、已删除。")


def _select(M, name: str) -> None:
    quoted = '"' + name.replace("\\", "\\\\").replace('"', '\\"') + '"'
    try:
        typ, data = M.select(quoted, readonly=True)
    except imaplib.IMAP4.error as e:
        raise MailError(f"打不开邮件文件夹：{_short_err(e)}") from e
    if typ != "OK":
        raise MailError(f"打不开邮件文件夹：{_short_err(Exception(str(data)))}")


def _uid_list(M, crit: str = "ALL") -> list[str]:
    try:
        typ, data = M.uid("search", None, crit)
    except imaplib.IMAP4.error:
        return []
    if typ != "OK" or not data or not data[0]:
        return []
    return data[0].decode("ascii", "ignore").split()


def _fmt_date(raw: str) -> str:
    try:
        dt = parsedate_to_datetime(raw)
        if dt.tzinfo is not None:
            dt = dt.astimezone()
        return dt.strftime("%Y-%m-%d %H:%M")
    except Exception:
        return (raw or "").strip()[:20]


def _head_meta(raw: bytes) -> dict:
    subject = sender = date_raw = ""
    try:
        msg = email.message_from_bytes(raw or b"", policy=_policy.default)
        subject = str(msg.get("Subject") or "").strip()
        sender = str(msg.get("From") or "").strip()
        date_raw = str(msg.get("Date") or "").strip()
    except Exception:
        try:
            msg = email.message_from_bytes(raw or b"")
            subject = str(msg.get("Subject") or "").strip()
            sender = str(msg.get("From") or "").strip()
            date_raw = str(msg.get("Date") or "").strip()
        except Exception:
            pass
    sender = re.sub(r"\s+", " ", sender).strip()
    subject = re.sub(r"\s+", " ", subject).strip() or "（无主题）"
    return {"subject": subject, "from": sender or "（未知发件人）", "date": _fmt_date(date_raw)}


def _fetch_heads(M, uids: list[str]) -> dict[int, dict]:
    out: dict[int, dict] = {}
    for i in range(0, len(uids), 25):
        chunk = uids[i:i + 25]
        try:
            typ, data = M.uid("fetch", ",".join(chunk),
                              "(FLAGS BODY.PEEK[HEADER.FIELDS (FROM TO SUBJECT DATE)])")
        except imaplib.IMAP4.error:
            continue
        if typ != "OK" or not data:
            continue
        for item in data:
            if not isinstance(item, tuple):
                continue
            meta_b, raw = item[0] or b"", item[1] or b""
            meta = meta_b.decode("utf-8", "replace")
            mu = re.search(r"UID (\d+)", meta)
            mf = re.search(r"FLAGS \(([^)]*)\)", meta)
            if not mu:
                continue
            h = _head_meta(raw)
            h["uid"] = int(mu.group(1))
            h["unread"] = "\\Seen" not in (mf.group(1) if mf else "")
            out[h["uid"]] = h
    return out


def list_messages(cfg, folder: str = "收件箱", limit: int = 10, unread_only: bool = False,
                  keyword: str = "") -> str:
    """列出邮件：发件人、主题、时间、UID、是否未读。"""
    try:
        limit = max(1, min(int(limit or 10), 50))
    except Exception:
        limit = 10
    label = (folder or "收件箱").strip() or "收件箱"
    kw = (keyword or "").strip()
    M = _connect_imap(cfg)
    try:
        fname = _resolve_folder(M, label)
        _select(M, fname)
        all_ids = _uid_list(M, "ALL")
        unseen_ids = set(_uid_list(M, "UNSEEN"))
        total, unseen = len(all_ids), len(unseen_ids)
        if not all_ids:
            return f"{label}里一封邮件都没有。"
        pool = [u for u in all_ids if u in unseen_ids] if unread_only else list(all_ids)
        if not pool:
            return f"{label}里没有未读邮件（共 {total} 封）。"

        items: list[dict] = []
        if kw:
            targets = list(reversed(pool))[:200]
            low = kw.lower()
            for i in range(0, len(targets), 25):
                heads = _fetch_heads(M, targets[i:i + 25])
                for u in targets[i:i + 25]:
                    h = heads.get(int(u))
                    if not h:
                        continue
                    if low in h["subject"].lower() or low in h["from"].lower():
                        items.append(h)
                        if len(items) >= limit:
                            break
                if len(items) >= limit:
                    break
            if not items:
                return f"{label}里没找到和「{kw}」有关的邮件（翻了 {min(len(targets), 200)} 封）。"
        else:
            targets = list(reversed(pool))[:limit]
            heads: dict[int, dict] = {}
            for i in range(0, len(targets), 25):
                heads.update(_fetch_heads(M, targets[i:i + 25]))
            for u in targets:
                h = heads.get(int(u))
                if h is None:
                    h = {"uid": int(u), "unread": u in unseen_ids, "subject": "（读取失败）",
                         "from": "（未知发件人）", "date": ""}
                items.append(h)

        head_txt = (f"{label}：共 {total} 封，未读 {unseen} 封。"
                    + (f"关键词「{kw}」命中 {len(items)} 封：" if kw else f"显示最新 {len(items)} 封："))
        lines = [head_txt]
        for i, it in enumerate(items, 1):
            mark = "未读" if it.get("unread") else "已读"
            lines.append(f"{i}. [{mark}] {it.get('date', '')} ｜ {it.get('from', '')} ｜ "
                         f"{it.get('subject', '')} ｜ UID {it.get('uid')}")
        lines.append(f"要读某封正文，用 read_email(uid=…, folder=\"{label}\")。")
        return "\n".join(lines)
    except MailError:
        raise
    except (socket.timeout, OSError, ssl.SSLError) as e:
        raise MailError(f"连接邮箱时网络出错：{_short_err(e)}") from e
    finally:
        _logout(M)


def _tidy_text(text: str) -> str:
    text = (text or "").replace("\r\n", "\n").replace("\r", "\n").replace("\u200b", "").replace("\ufeff", "")
    lines = [ln.strip() for ln in text.split("\n")]
    out: list[str] = []
    for ln in lines:
        if not ln:
            if out and out[-1] != "":
                out.append("")
            continue
        out.append(ln)
    return "\n".join(out).strip()


def _html_to_text(h: str) -> str:
    h = (h or "").replace("\r\n", "\n").replace("\r", "\n")
    h = re.sub(r"(?is)<(script|style).*?>.*?</\1>", " ", h)
    h = re.sub(r"(?i)<br\s*/?>|</p>|</div>|</tr>|</li>|</h[1-6]>", "\n", h)
    h = re.sub(r"<[^>]+>", "", h)
    h = _html_lib.unescape(h)
    h = h.replace("\xa0", " ")
    h = re.sub(r"[ \t]+", " ", h)
    h = re.sub(r"\n[ \t]+", "\n", h)
    h = re.sub(r"\n{3,}", "\n\n", h)
    return h.strip()


def _part_text(part) -> str:
    ctype = part.get_content_type()
    try:
        content = part.get_content()
        if isinstance(content, bytes):
            content = content.decode(part.get_content_charset() or "utf-8", "replace")
    except Exception:
        payload = part.get_payload(decode=True) or b""
        cs = (part.get_content_charset() or "").lower()
        content = ""
        for c in [cs, "utf-8", "gb18030"]:
            if not c:
                continue
            try:
                content = payload.decode(c)
                break
            except Exception:
                continue
        if not content:
            content = payload.decode("utf-8", "replace")
    if ctype == "text/html":
        return _html_to_text(content)
    return content or ""


def _size_txt(n: int) -> str:
    if n < 1024:
        return f"{n} B"
    if n < 1024 * 1024:
        return f"{n / 1024:.0f} KB"
    return f"{n / 1024 / 1024:.1f} MB"


def read_message(cfg, uid: str, folder: str = "收件箱", max_chars: int = 3500) -> tuple[str, list[dict]]:
    """读一封邮件，返回 (文字结果, 附件列表[{name, data}])。"""
    label = (folder or "收件箱").strip() or "收件箱"
    uid_s = str(uid).strip()
    if not uid_s.isdigit():
        raise MailError(f"uid 应该是数字（list_emails 结果里的 UID），收到的是「{uid_s}」。")
    M = _connect_imap(cfg)
    try:
        fname = _resolve_folder(M, label)
        _select(M, fname)
        try:
            typ, data = M.uid("fetch", uid_s, "(BODY.PEEK[])")
        except imaplib.IMAP4.error as e:
            raise MailError(f"取邮件失败：{_short_err(e)}") from e
        raw = None
        for item in data or []:
            if isinstance(item, tuple):
                raw = item[1]
                break
        if raw is None:
            raise MailError(f"{label}里没找到 UID {uid_s} 的邮件（可能已被删除或移动），请重新用 list_emails 看一眼列表。")

        try:
            msg = email.message_from_bytes(raw, policy=_policy.default)
        except Exception:
            msg = email.message_from_bytes(raw)
        subject = str(msg.get("Subject") or "").strip() or "（无主题）"
        sender = re.sub(r"\s+", " ", str(msg.get("From") or "").strip()) or "（未知发件人）"
        to = re.sub(r"\s+", " ", str(msg.get("To") or "").strip())
        cc = re.sub(r"\s+", " ", str(msg.get("Cc") or "").strip())
        date = _fmt_date(str(msg.get("Date") or ""))

        plain: list[str] = []
        html_parts: list[str] = []
        atts: list[dict] = []
        parts = list(msg.walk()) if msg.is_multipart() else [msg]
        for part in parts:
            if part.is_multipart():
                continue
            ctype = part.get_content_type()
            fname_att = None
            try:
                fname_att = part.get_filename()
            except Exception:
                fname_att = None
            disp = ""
            try:
                disp = (part.get_content_disposition() or "").lower()
            except Exception:
                disp = ""
            if fname_att or disp == "attachment":
                data = None
                try:
                    data = part.get_payload(decode=True)
                except Exception:
                    data = None
                if data is None:
                    try:
                        c = part.get_content()
                        data = c.encode("utf-8") if isinstance(c, str) else bytes(c or b"")
                    except Exception:
                        data = b""
                atts.append({"name": (fname_att or f"附件{len(atts) + 1}").strip(), "data": data})
                continue
            if ctype == "text/plain":
                txt = _part_text(part).strip()
                if txt:
                    plain.append(txt)
            elif ctype == "text/html":
                txt = _part_text(part).strip()
                if txt:
                    html_parts.append(txt)

        body = _tidy_text("\n\n".join(plain) or "\n\n".join(html_parts))
        if not body:
            body = "（这封邮件没有可读的正文，可能是纯附件或特殊格式。）"
        total_chars = len(body)
        if total_chars > max_chars:
            body = body[:max_chars] + f"\n…（正文较长，共 {total_chars} 字，这里只显示前 {max_chars} 字）"

        lines = [f"主题：{subject}", f"发件人：{sender} ｜ 时间：{date}"]
        if to:
            lines.append(f"收件人：{to}")
        if cc:
            lines.append(f"抄送：{cc}")
        if atts:
            lines.append("附件：" + "、".join(f"{a['name']}（{_size_txt(len(a['data']))}）" for a in atts))
        else:
            lines.append("附件：无")
        lines.append(f"UID：{uid_s}（{label}）")
        lines.append("")
        lines.append("正文：")
        lines.append(body)
        return "\n".join(lines), atts
    except MailError:
        raise
    except (socket.timeout, OSError, ssl.SSLError) as e:
        raise MailError(f"连接邮箱时网络出错：{_short_err(e)}") from e
    finally:
        _logout(M)


# ------------------------------------------------------------ SMTP

def _split_addrs(text: str) -> list[str]:
    parts = [p.strip() for p in re.split(r"[;,，；\n]+", text or "") if p.strip()]
    out: list[str] = []
    for p in parts:
        _name, addr = parseaddr(p)
        if not addr or "@" not in addr or "." not in addr.rsplit("@", 1)[-1]:
            raise MailError(f"邮箱地址格式不对：「{p}」。多个地址请用分号或逗号隔开。")
        out.append(p)
    return out


def _split_files(attachments) -> list[Path]:
    if not attachments:
        return []
    if isinstance(attachments, (list, tuple)):
        raw_items = [str(x).strip() for x in attachments]
    else:
        s = str(attachments).strip()
        raw_items = [x.strip() for x in re.split(r"[\n;；|]+", s) if x.strip()]
    files: list[Path] = []
    for item in raw_items:
        for part in item.split(","):
            part = part.strip().strip('"').strip("'")
            if not part:
                continue
            p = Path(part)
            if not p.exists():
                raise MailError(f"附件不存在：{part}")
            if p.is_dir():
                raise MailError(f"附件是文件夹，不能直接发送：{part}")
            files.append(p)
    return files


def send_message(cfg, to: str, subject: str, body: str, cc: str = "",
                 attachments="", from_name: str = "") -> str:
    """用 SMTP 发一封纯文本邮件（附件可选）。"""
    addr, code = _creds(cfg)
    to_list = _split_addrs(to)
    if not to_list:
        raise MailError("还没填收件人邮箱地址。")
    cc_list = _split_addrs(cc) if (cc or "").strip() else []
    files = _split_files(attachments)
    subject = (subject or "").strip()
    if not subject:
        raise MailError("邮件主题不能为空。")

    msg = EmailMessage()
    msg["From"] = formataddr((from_name or "数字员工", addr))
    msg["To"] = ", ".join(to_list)
    if cc_list:
        msg["Cc"] = ", ".join(cc_list)
    msg["Subject"] = subject
    msg.set_content(body or "")
    for p in files:
        ctype, _enc = mimetypes.guess_type(p.name)
        if ctype and "/" in ctype:
            maintype, subtype = ctype.split("/", 1)
        else:
            maintype, subtype = "application", "octet-stream"
        try:
            data = p.read_bytes()
        except Exception as e:
            raise MailError(f"读不了附件 {p.name}：{e}") from e
        msg.add_attachment(data, maintype=maintype, subtype=subtype, filename=p.name)

    host, port = _smtp_target(cfg, addr)
    ctx = ssl.create_default_context()
    S = None
    try:
        try:
            if int(port) == 465:
                S = smtplib.SMTP_SSL(host, port, context=ctx, timeout=SMTP_TIMEOUT)
            else:
                S = smtplib.SMTP(host, port, timeout=SMTP_TIMEOUT)
                S.ehlo()
                if S.has_extn("starttls"):
                    S.starttls(context=ctx)
                    S.ehlo()
        except (socket.timeout, OSError, ssl.SSLError, smtplib.SMTPException) as e:
            raise MailError(f"连不上发信服务器 {host}:{port}：{_short_err(e)}。请检查网络。") from e
        try:
            S.login(addr, code)
        except smtplib.SMTPAuthenticationError as e:
            raise MailError(f"邮箱登录失败（SMTP）：{_short_err(e)}。请到设置里核对工作邮箱和授权码，"
                            f"并确认邮箱网页版已开启 SMTP 服务。") from e
        except smtplib.SMTPException as e:
            raise MailError(f"发信登录出错：{_short_err(e)}") from e
        try:
            rcpts = [parseaddr(x)[1] for x in to_list + cc_list]
            refused = S.send_message(msg, from_addr=addr, to_addrs=rcpts)
        except smtplib.SMTPException as e:
            raise MailError(f"邮件发送失败：{_short_err(e)}") from e
        except (socket.timeout, OSError) as e:
            raise MailError(f"发送时网络中断：{_short_err(e)}") from e
        if refused:
            return (f"邮件已部分发送（有些收件人被拒）：{', '.join(str(k) for k in refused)}；"
                    f"其余收件人已收到。主题「{subject}」。")
        tail = f"，带 {len(files)} 个附件" if files else ""
        return (f"邮件已发出：收件人 {'; '.join(to_list)}"
                + (f"，抄送 {'; '.join(cc_list)}" if cc_list else "")
                + f"，主题「{subject}」{tail}。")
    finally:
        if S is not None:
            try:
                S.quit()
            except Exception:
                pass
