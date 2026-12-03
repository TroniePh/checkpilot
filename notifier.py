"""Telegram notification module for CheckPilot."""
import html
import json
import logging
import os
import re
from datetime import datetime
from typing import Optional

import requests

from config import DATA_DIR


logger = logging.getLogger(__name__)
TELEGRAM_CONFIG_FILE = os.path.join(DATA_DIR, "telegram.json")
# VONS stores report to their own Telegram group, not the Yummi one.
VONS_ACCOUNTS = {"von02041", "von02090", "ace_vons_02090"}
VONS_SITES = ("vons 02041", "vons 02090")


def is_vons(account: str = "", site: str = "") -> bool:
    return (
        str(account or "").strip().casefold() in VONS_ACCOUNTS
        or str(site or "").strip().casefold().startswith(VONS_SITES)
    )


def _split_chat_ids(value) -> list:
    if isinstance(value, list):
        raw_values = value
    else:
        raw_values = re.split(r"[\n,;]+", str(value or ""))
    return [str(v).strip() for v in raw_values if str(v).strip()]


def _normalize_config(config: dict) -> dict:
    enabled = bool(config.get("enabled", False))
    recipients = []

    for item in config.get("recipients", []) or []:
        bot_token = str(item.get("bot_token", "")).strip()
        chat_id = str(item.get("chat_id", "")).strip()
        name = str(item.get("name", "")).strip()
        if bot_token and chat_id:
            recipients.append({"name": name, "bot_token": bot_token, "chat_id": chat_id})

    # Backward compatible old schema: one bot token + one or many chat ids.
    bot_token = str(config.get("bot_token", "")).strip()
    if bot_token:
        for chat_id in _split_chat_ids(config.get("chat_ids", config.get("chat_id", ""))):
            if not any(r["bot_token"] == bot_token and r["chat_id"] == chat_id for r in recipients):
                recipients.append({"name": "", "bot_token": bot_token, "chat_id": chat_id})

    first = recipients[0] if recipients else {"bot_token": "", "chat_id": ""}
    vons_chat_ids = _split_chat_ids(config.get("vons_chat_ids", ""))
    vons_token = str(config.get("vons_bot_token", "")).strip()
    vons_bot = vons_token or bot_token or first.get("bot_token", "")
    vons_recipients = [
        {"name": "VONS", "bot_token": vons_bot, "chat_id": chat_id}
        for chat_id in vons_chat_ids if vons_bot
    ]
    return {
        "enabled": enabled,
        "bot_token": bot_token or first.get("bot_token", ""),
        "chat_id": first.get("chat_id", ""),
        "chat_ids": [r["chat_id"] for r in recipients],
        "recipients": recipients,
        "vons_bot_token": vons_token,
        "vons_chat_ids": vons_chat_ids,
        "vons_recipients": vons_recipients,
        "feedback_chat_id": str(config.get("feedback_chat_id") or "").strip(),
        "auto_support_errors": config.get("auto_support_errors") is True,
        "errors_only": config.get("errors_only") is True,
    }


def load_telegram_config() -> dict:
    if os.path.exists(TELEGRAM_CONFIG_FILE):
        try:
            with open(TELEGRAM_CONFIG_FILE, "r", encoding="utf-8") as f:
                return _normalize_config(json.load(f))
        except Exception:
            logger.exception("Failed to load Telegram config")
    return _normalize_config({"enabled": False})


def save_telegram_config(config: dict):
    os.makedirs(DATA_DIR, exist_ok=True)
    normalized = _normalize_config(config)
    with open(TELEGRAM_CONFIG_FILE, "w", encoding="utf-8") as f:
        json.dump(normalized, f, indent=2, ensure_ascii=False)


def _recipients(account: str = "", site: str = "") -> list:
    cfg = load_telegram_config()
    if not cfg.get("enabled"):
        return []
    if cfg.get("vons_recipients") and is_vons(account, site):
        return cfg["vons_recipients"]
    return cfg.get("recipients", [])


def send_message(text: str, account: str = "", site: str = "") -> bool:
    """Send text message to the Telegram recipients for this account/site."""
    recipients = _recipients(account, site)
    if not recipients:
        return False
    ok_count = 0
    for recipient in recipients:
        try:
            url = f"https://api.telegram.org/bot{recipient['bot_token']}/sendMessage"
            resp = requests.post(url, json={
                "chat_id": recipient["chat_id"],
                "text": text,
                "parse_mode": "HTML",
            }, timeout=10)
            if resp.status_code == 200:
                ok_count += 1
            else:
                logger.warning("Telegram send failed for chat %s: HTTP %s", recipient["chat_id"], resp.status_code)
        except Exception as e:
            logger.warning("Telegram send failed for chat %s: %s", recipient.get("chat_id"), type(e).__name__)
    return ok_count > 0


def send_feedback(text: str, chat_id: str) -> bool:
    """Send a user-approved report only to the dedicated support chat."""
    cfg = load_telegram_config()
    token = cfg["bot_token"]
    if not token or chat_id != cfg["feedback_chat_id"] or not re.fullmatch(r"[1-9][0-9]{0,19}", chat_id):
        return False
    try:
        response = requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            json={"chat_id": chat_id, "text": text[:3600]},
            timeout=10,
        )
        if response.status_code != 200:
            logger.warning("Telegram feedback failed: HTTP %s", response.status_code)
            return False
        result = response.json()
        return isinstance(result, dict) and result.get("ok") is True
    except (requests.RequestException, ValueError) as exc:
        logger.warning("Telegram feedback failed: %s", type(exc).__name__)
        return False


def send_photo(photo_path: str, caption: str = "", account: str = "", site: str = "") -> bool:
    """Send screenshot to the Telegram recipients for this account/site."""
    recipients = _recipients(account, site)
    if not recipients or not os.path.exists(photo_path):
        return False
    ok_count = 0
    for recipient in recipients:
        try:
            url = f"https://api.telegram.org/bot{recipient['bot_token']}/sendPhoto"
            with open(photo_path, "rb") as f:
                resp = requests.post(url, data={
                    "chat_id": recipient["chat_id"],
                    "caption": caption[:1024],
                }, files={"photo": f}, timeout=30)
            if resp.status_code == 200:
                ok_count += 1
            else:
                logger.warning("Telegram photo failed for chat %s: HTTP %s", recipient["chat_id"], resp.status_code)
        except Exception as e:
            logger.warning("Telegram photo failed for chat %s: %s", recipient.get("chat_id"), type(e).__name__)
    return ok_count > 0


def send_error_alert(error_msg: str, screenshot_path: Optional[str] = None,
                     template: str = "", site: str = "", question: str = "",
                     url: str = "", details=None, account: str = "",
                     scheduled_time: str = ""):
    """Send formatted error alert with optional screenshot."""
    safe_error = html.escape(str(error_msg))
    text = (
        "<b>CheckPilot - Lỗi Automation</b>\n\n"
        f"<b>Lỗi:</b> {safe_error}\n"
    )
    if template:
        text += f"<b>Template:</b> {html.escape(template)}\n"
    if account:
        text += f"<b>Account:</b> {html.escape(account)}\n"
    if site:
        text += f"<b>Site:</b> {html.escape(site)}\n"
    if scheduled_time:
        text += f"<b>Schedule:</b> {html.escape(scheduled_time)}\n"
    if question:
        text += f"<b>Câu hỏi:</b> {html.escape(str(question)[:180])}\n"
    if url:
        text += f"<b>URL:</b> {html.escape(str(url)[:220])}\n"
    if details:
        if isinstance(details, (list, tuple)):
            detail_text = "\n".join(f"- {html.escape(str(d)[:180])}" for d in details[:6])
        else:
            detail_text = html.escape(str(details)[:800])
        text += f"\n<b>Chi tiết:</b>\n{detail_text}\n"
    text += f"<b>Thời gian:</b> {datetime.now().strftime('%d/%m/%Y %H:%M:%S')}"

    send_message(text, account, site)
    cfg = load_telegram_config()
    if cfg["auto_support_errors"] and cfg["feedback_chat_id"]:
        # Never forward raw exceptions, form answers, URLs or screenshots to support.
        phase = next((label for marker, label in (
            ("find assigned card", "Không thấy dòng lịch ACE"),
            ("open assigned card", "Không mở được dòng lịch ACE"),
            ("find Start or Continue on assignment", "Không tìm thấy nút Start hoặc Continue trong lịch ACE"),
            ("ACE resume:", "Không khớp thông tin bản nháp ACE; chưa submit"),
            ("wait for inspection editor", "Không vào được form sau khi chọn lịch"),
            ("Submission not confirmed", "Chưa xác nhận hoàn tất; đối chiếu inspection trước khi chạy lại"),
            ("NOT submitting", "Lỗi khi điền form; chưa submit"),
        ) if marker in str(error_msg)), "Cần xem Diagnostics trên máy khách")
        if not send_feedback(
            f"CheckPilot | Lỗi | {datetime.now().astimezone().isoformat(timespec='seconds')}\n"
            f"{template or '-'} | {site or '-'}\n{phase}", cfg["feedback_chat_id"],
        ):
            logger.warning("Telegram support alert not delivered")
    if screenshot_path and os.path.exists(screenshot_path):
        send_photo(screenshot_path, f"Screenshot loi: {template or ''} {str(error_msg)[:160]}".strip(),
                   account, site)


def send_success_report(template: str, site: str, items: int, errors: int,
                        screenshot_path: Optional[str] = None,
                        verified: bool = False, scheduled_time: str = "",
                        url: str = "", account: str = ""):
    """Send success notification with optional verified screenshot."""
    if load_telegram_config()["errors_only"]:
        return
    text = (
        "<b>CheckPilot - Inspection Done</b>\n\n"
        f"<b>Template:</b> {html.escape(template)}\n"
        + (f"<b>Account:</b> {html.escape(account)}\n" if account else "")
        + f"<b>Site:</b> {html.escape(site)}\n"
        f"<b>Items:</b> {items}\n"
        f"<b>Errors:</b> {errors}\n"
        f"<b>Verified:</b> {'Yes' if verified else 'Not checked'}\n"
    )
    if scheduled_time:
        text += f"<b>Schedule:</b> {html.escape(scheduled_time)}\n"
    if url:
        text += f"<b>URL:</b> {html.escape(str(url)[:220])}\n"
    text += f"<b>Time:</b> {datetime.now().strftime('%d/%m/%Y %H:%M:%S')}"
    send_message(text, account, site)
    if screenshot_path and os.path.exists(screenshot_path):
        caption = (
            f"Saved OK: {template}\n"
            + (f"Account: {account}\n" if account else "")
            + f"Site: {site}\n"
            f"Verified: {'Yes' if verified else 'Not checked'}\n"
            f"Time: {datetime.now().strftime('%d/%m/%Y %H:%M:%S')}"
        )
        send_photo(screenshot_path, caption, account, site)


def send_inspection_status(status: str, template: str, site: str,
                           account: str = "", scheduled_time: str = "",
                           details: str = ""):
    """Send one compact status message for one account/template run."""
    if status == "RUNNING" and load_telegram_config()["errors_only"]:
        return
    text = (
        "<b>CheckPilot - Culture Status</b>\n\n"
        f"<b>Status:</b> {html.escape(status)}\n"
        f"<b>Template:</b> {html.escape(template)}\n"
        f"<b>Account:</b> {html.escape(account or 'default')}\n"
        f"<b>Site:</b> {html.escape(site)}\n"
    )
    if scheduled_time:
        text += f"<b>Schedule:</b> {html.escape(scheduled_time)}\n"
    if details:
        text += f"<b>Details:</b> {html.escape(str(details)[:500])}\n"
    text += f"<b>Time:</b> {datetime.now().strftime('%d/%m/%Y %H:%M:%S')}"
    send_message(text, account, site)


def test_connection() -> tuple:
    """Test all configured Telegram recipients. Returns (success, message)."""
    cfg = load_telegram_config()
    recipients = cfg.get("recipients", []) + cfg.get("vons_recipients", [])
    support_chat = cfg.get("feedback_chat_id", "")
    if not recipients and not (cfg.get("bot_token") and support_chat):
        return False, "Chưa cấu hình Bot Token hoặc Chat ID"
    support_note = ""
    if support_chat:
        sent = send_feedback(
            f"CheckPilot | Lỗi thử | {datetime.now().astimezone().isoformat(timespec='seconds')}\n"
            "Đây là báo lỗi mẫu từ nút Gửi thử. Lỗi thật sẽ gửi tới chat này"
            + (" khi bật 'Tự gửi lỗi tới ID này'." if cfg["auto_support_errors"] else " sau khi bật 'Tự gửi lỗi tới ID này'."),
            support_chat,
        )
        support_note = ("Đã gửi lỗi thử tới Chat ID hỗ trợ." if sent else
                        "Không gửi được tới Chat ID hỗ trợ (kiểm tra ID và đã bấm Start với bot chưa).")
    if not recipients:
        return support_note.startswith("Đã"), support_note
    ok_count = 0
    failures = []
    for recipient in recipients:
        try:
            url = f"https://api.telegram.org/bot{recipient['bot_token']}/getMe"
            resp = requests.get(url, timeout=10)
            if resp.status_code != 200:
                failures.append(f"{recipient['chat_id']}: Bot Token lỗi HTTP {resp.status_code}")
                continue
            bot_name = resp.json().get("result", {}).get("username", "Unknown")
            if _send_test_message(recipient, bot_name):
                ok_count += 1
            else:
                failures.append(f"{recipient['chat_id']}: không gửi được tin nhắn")
        except Exception as e:
            failures.append(f"{recipient.get('chat_id', '?')}: {type(e).__name__}")

    suffix = f"\n{support_note}" if support_note else ""
    if ok_count == len(recipients):
        return True, f"OK - đã gửi test tới {ok_count} chat" + suffix
    if ok_count > 0:
        return True, f"OK một phần: {ok_count}/{len(recipients)} chat. Lỗi: {'; '.join(failures[:2])}" + suffix
    return False, "Không gửi được Telegram: " + "; ".join(failures[:3]) + suffix


def _send_test_message(recipient: dict, bot_name: str) -> bool:
    try:
        url = f"https://api.telegram.org/bot{recipient['bot_token']}/sendMessage"
        resp = requests.post(url, json={
            "chat_id": recipient["chat_id"],
            "text": f"CheckPilot test - Kết nối thành công qua @{bot_name}",
        }, timeout=10)
        return resp.status_code == 200
    except Exception:
        return False


def send_daily_summary(total: int, success: int, failed: int, skipped: int = 0):
    """Send end-of-run summary via Telegram."""
    if not failed and load_telegram_config()["errors_only"]:
        return
    text = (
        "<b>CheckPilot - Daily Summary</b>\n\n"
        f"<b>Total:</b> {total}\n"
        f"<b>Success:</b> {success}\n"
        f"<b>Failed:</b> {failed}\n"
    )
    if skipped:
        text += f"<b>Skipped (already done):</b> {skipped}\n"
    text += f"\n<b>Time:</b> {datetime.now().strftime('%d/%m/%Y %H:%M:%S')}"
    send_message(text)
