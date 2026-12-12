import asyncio
import logging
import re
from datetime import datetime, date, timedelta, timezone
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
import config
from config import ADMIN_IDS
from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter

from database import db
from services import booking_service as bs
from services import max_sender
from services import yclients_api
from keyboards import inline as ikb

MSK_TZ = timezone(timedelta(hours=3))
scheduler = AsyncIOScheduler(timezone=MSK_TZ)


def now_msk() -> datetime:
    return datetime.now(MSK_TZ).replace(tzinfo=None)


def _has_valid_telegram_id(app: dict | None) -> bool:
    if not app:
        return False
    tid = app.get("telegram_id")
    try:
        return tid is not None and int(tid) > 0
    except (ValueError, TypeError):
        return False


def _get_appointment_phone(app: dict | None) -> str:
    if not app:
        return ""
    return db.normalize_client_phone(app.get("client_phone") or app.get("phone"))


def _has_max_delivery(app: dict | None) -> bool:
    return bool(config.MAX_ENABLED and _get_appointment_phone(app))


def is_max_always_mode() -> bool:
    mode = str(getattr(config, "MAX_MODE", "fallback") or "fallback").strip().lower()
    return mode in ("both", "always")


def _visit_end_dt(app: dict | None) -> datetime | None:
    visit_dt = _parse_visit_dt(app)
    if not visit_dt:
        return None
    try:
        duration_min = int((app or {}).get("duration") or 30)
    except (ValueError, TypeError):
        duration_min = 30
    if duration_min <= 0:
        duration_min = 30
    return visit_dt + timedelta(minutes=duration_min)


def _parse_visit_dt(app: dict | None) -> datetime | None:
    if not app:
        return None
    vdate = str(app.get("visit_date") or "").strip()
    vtime_raw = app.get("visit_time")
    norm_time = db.normalize_time_str(vtime_raw)
    if norm_time == "24:00":
        try:
            d = date.fromisoformat(vdate) + timedelta(days=1)
            return datetime(d.year, d.month, d.day, 0, 0, 0)
        except ValueError:
            logging.warning(f"Некорректная дата визита #{app.get('id')}: {vdate} {vtime_raw}")
            return None
    try:
        return datetime.fromisoformat(f"{vdate}T{norm_time}:00")
    except ValueError:
        logging.warning(f"Некорректная дата/время визита #{app.get('id')}: {vdate} {vtime_raw}")
        return None


def _strip_markdown_for_max(text: str) -> str:
    """Очищает Telegram Markdown-разметку и escape-символы в чистый текст для MAX."""
    if not text:
        return ""
    cleaned = re.sub(
        r"\[([^\]]+)\]\(([^)]+)\)",
        lambda m: m.group(2) if m.group(1).strip() == m.group(2).strip() else f"{m.group(1)} ({m.group(2)})",
        text,
    )
    # Защищаем экранированные символы (\*, \_, \`, \[, \], \+, \-, \. и т.д.) до снятия разметки
    escaped_chars: list[str] = []

    def _stash_escaped(match: re.Match) -> str:
        idx = len(escaped_chars)
        escaped_chars.append(match.group(1))
        return f"\x00ESC{idx}\x00"

    cleaned = re.sub(r"\\([*_`\[\]()~>#+\-=|{}.!\\])", _stash_escaped, cleaned)
    cleaned = cleaned.replace("```", "")
    cleaned = re.sub(r"\*\*(.+?)\*\*", r"\1", cleaned, flags=re.DOTALL)
    cleaned = re.sub(r"__(.+?)__", r"\1", cleaned, flags=re.DOTALL)
    cleaned = re.sub(r"`([^`]+)`", r"\1", cleaned)
    cleaned = re.sub(r"(?<!\w)\*([^*\n]+)\*(?!\w)", r"\1", cleaned)
    cleaned = re.sub(r"(?<!\w)_([^_\n]+)_(?!\w)", r"\1", cleaned)
    cleaned = cleaned.replace("**", "").replace("`", "")

    for idx, ch_val in enumerate(escaped_chars):
        cleaned = cleaned.replace(f"\x00ESC{idx}\x00", ch_val)
    return cleaned.strip()


async def build_max_step_text(step_key: str, format_kwargs: dict) -> str:
    step = await db.get_step_content(step_key)
    raw_text = step.get("custom_text") or db.DEFAULT_STEPS.get(step_key, {}).get("text", "")
    rendered = db._format_step_text(raw_text, format_kwargs)
    return _strip_markdown_for_max(rendered)


async def _build_max_reminder_text(step_key: str, app: dict, formatted_date: str, address: str) -> str:
    client_name = str(app.get("client_name") or "Гость").strip() or "Гость"
    return await build_max_step_text(
        step_key,
        {
            "client_name": client_name,
            "branch_title": app.get("branch_title", ""),
            "address": address,
            "visit_date": formatted_date,
            "formatted_date": formatted_date,
            "visit_time": db.normalize_time_str(app.get("visit_time")),
            "service_title": app.get("service_title", ""),
            "services_list": app.get("service_title", ""),
            "master_name": app.get("master_name", ""),
        },
    )


_PERMANENT_TG_ERROR_MARKERS = (
    "chat not found",
    "user is deactivated",
    "bot was blocked",
    "blocked by the user",
    "peer_id_invalid",
    "forbidden",
)


def _is_permanent_tg_delivery_error(exc: Exception) -> bool:
    if isinstance(exc, TelegramForbiddenError):
        return True
    if isinstance(exc, TelegramBadRequest):
        low = str(exc).lower()
        return any(marker in low for marker in _PERMANENT_TG_ERROR_MARKERS)
    return False


async def deliver_channel_notification(
    bot: Bot,
    *,
    telegram_id: int | None,
    phone: str | None,
    tg_step_key: str | None = None,
    tg_kwargs: dict | None = None,
    tg_reply_markup=None,
    max_step_key: str | None = None,
    max_kwargs: dict | None = None,
    allow_tg: bool = True,
    allow_max: bool = True,
    already_sent_tg: bool = False,
    context_label: str = "уведомление",
) -> tuple[bool, bool, bool]:
    """
    Единая маршрутизация доставки уведомления в Telegram и MAX.
    MAX_MODE=fallback: TG при наличии валидного telegram_id; MAX при отсутствии аккаунта TG или постоянном отказе TG.
    MAX_MODE=always/both: отправляет и в TG (при наличии telegram_id), и в MAX (при наличии телефона).
    Возвращает кортеж (tg_ok, tg_failed, max_ok), где tg_failed=True только при постоянной ошибке доставки TG.
    """
    has_tg_account = False
    if telegram_id is not None:
        try:
            has_tg_account = int(telegram_id) > 0
        except (ValueError, TypeError):
            has_tg_account = False

    norm_phone = db.normalize_client_phone(phone) if (allow_max and config.MAX_ENABLED) else ""
    has_max = bool(norm_phone)

    tg_ok = bool(already_sent_tg)
    tg_failed = False
    if allow_tg and has_tg_account and not already_sent_tg and tg_step_key:
        for attempt in range(2):
            try:
                await db.render_step_to_chat(
                    bot,
                    chat_id=int(telegram_id),
                    step_key=tg_step_key,
                    reply_markup=tg_reply_markup,
                    **(tg_kwargs or {}),
                )
                tg_ok = True
                break
            except TelegramRetryAfter as e:
                if attempt == 0:
                    delay = min(float(getattr(e, "retry_after", 0.5) or 0.5) + 0.1, 5.0)
                    logging.warning("Telegram RetryAfter (%s), пауза %.1fс перед повтором", context_label, delay)
                    await asyncio.sleep(delay)
                    continue
                logging.warning("Временный лимит Telegram при отправке (%s): %s", context_label, e)
            except (TelegramForbiddenError, TelegramBadRequest) as e:
                if _is_permanent_tg_delivery_error(e):
                    tg_failed = True
                    logging.warning("Telegram заблокирован/недоступен (%s): %s", context_label, e)
                    break
                if attempt == 0:
                    logging.warning("Временный BadRequest Telegram (%s), повтор: %s", context_label, e)
                    await asyncio.sleep(0.3)
                    continue
                logging.warning("Ошибка Telegram при отправке (%s): %s", context_label, e)
            except Exception as e:
                if attempt == 0:
                    logging.warning("Временный сетевой сбой Telegram (%s), повтор: %s", context_label, e)
                    await asyncio.sleep(0.3)
                    continue
                logging.error("Ошибка отправки в Telegram (%s): %s", context_label, e)

    max_ok = False
    should_send_max = has_max and bool(max_step_key) and (
        is_max_always_mode() or (not has_tg_account) or tg_failed
    )
    if should_send_max:
        try:
            text = await build_max_step_text(max_step_key, max_kwargs or {})
            if text:
                max_ok = bool(await max_sender.send_max_reminder(norm_phone, text, bot=bot))
        except Exception as e:
            logging.warning("Ошибка отправки %s в MAX (%s): %s", max_step_key, context_label, e)

    return tg_ok, tg_failed, max_ok


async def _maybe_send_max_reminder(
    bot: Bot,
    step_key: str,
    app: dict,
    formatted_date: str,
    address: str,
    has_tg: bool,
    tg_forbidden: bool,
) -> None:
    if not config.MAX_ENABLED:
        return
    phone = _get_appointment_phone(app)
    if not phone:
        return

    should_send = is_max_always_mode() or (not has_tg) or tg_forbidden
    if not should_send:
        return

    try:
        text = await _build_max_reminder_text(step_key, app, formatted_date, address)
        if text:
            await max_sender.send_max_reminder(phone, text, bot=bot)
    except Exception as e:
        logging.warning("Ошибка отправки %s MAX-напоминания #%s: %s", step_key, app.get("id"), e)


async def _is_appointment_still_valid(
    app: dict | None,
    allow_completed: bool = False,
    allow_max: bool = False,
) -> bool:
    allowed = ("active", "completed") if allow_completed else ("active",)
    if not app or app.get("status") not in allowed:
        return False

    has_tg = _has_valid_telegram_id(app)
    has_max = allow_max and _has_max_delivery(app)
    if not has_tg and not has_max:
        return False

    yc_active = await yclients_api.is_yclients_record_active(
        app["branch_id"],
        app.get("yclients_record_id")
    )
    if not yc_active:
        if app.get("status") == "active":
            await db.admin_cancel_appointment(app["id"])
            remove_appointment_reminders(app["id"])
        return False

    return True


async def send_24h_reminder(bot: Bot, appointment_id: int, force: bool = False):
    app = await db.get_appointment_by_id(appointment_id)
    if not force and not await _is_appointment_still_valid(app, allow_max=True):
        return
    has_tg = _has_valid_telegram_id(app)
    has_max = _has_max_delivery(app)
    if not has_tg and not has_max:
        return

    visit_dt = _parse_visit_dt(app)
    if not visit_dt:
        return
    now = now_msk()
    if not force and now >= visit_dt:
        return

    if not force and not await db.claim_appointment_reminder(appointment_id, "24h"):
        logging.info(f"24ч напоминание для записи #{appointment_id} уже отправлено — пропуск дубля.")
        return

    formatted_date = date.fromisoformat(app["visit_date"]).strftime("%d.%m.%Y")
    display_time = db.normalize_time_str(app["visit_time"])
    branch = bs.get_branches().get(app["branch_id"], {})
    address = branch.get("address", app["branch_title"])
    is_confirmed = bool(app.get("confirmed") == 1)
    client_name = str(app.get("client_name") or "Гость").strip() or "Гость"

    tg_ok, _, max_ok = await deliver_channel_notification(
        bot,
        telegram_id=app.get("telegram_id"),
        phone=app.get("client_phone") or app.get("phone"),
        tg_step_key="rem_24h",
        tg_kwargs={
            "address": db.escape_md(address),
            "service_title": db.escape_md(app["service_title"]),
            "master_name": db.escape_md(app["master_name"]),
            "formatted_date": formatted_date,
            "visit_time": display_time,
            "branch_title": db.escape_md(app["branch_title"]),
        },
        tg_reply_markup=ikb.reminder_24h_kb(appointment_id, is_confirmed=is_confirmed),
        max_step_key="max_rem_24h",
        max_kwargs={
            "client_name": client_name,
            "branch_title": app["branch_title"],
            "address": address,
            "visit_date": formatted_date,
            "formatted_date": formatted_date,
            "visit_time": display_time,
            "service_title": app["service_title"],
            "services_list": app["service_title"],
            "master_name": app["master_name"],
        },
        context_label=f"24ч напоминание #{appointment_id}",
    )
    if not force and not tg_ok and not max_ok:
        await db.release_appointment_reminder(appointment_id, "24h")


async def send_1h_reminder(bot: Bot, appointment_id: int, force: bool = False):
    app = await db.get_appointment_by_id(appointment_id)
    if not force and not await _is_appointment_still_valid(app, allow_max=True):
        return
    has_tg = _has_valid_telegram_id(app)
    has_max = _has_max_delivery(app)
    if not has_tg and not has_max:
        return

    visit_dt = _parse_visit_dt(app)
    if not visit_dt:
        return
    now = now_msk()
    if not force and (now >= visit_dt or (visit_dt - now).total_seconds() < 900):
        logging.info(f"Визит #{appointment_id} уже начался или до него осталось менее 15 мин — 1ч напоминание пропущено.")
        return

    if not force and not await db.claim_appointment_reminder(appointment_id, "1h"):
        logging.info(f"1ч напоминание для записи #{appointment_id} уже отправлено — пропуск дубля.")
        return

    formatted_date = date.fromisoformat(app["visit_date"]).strftime("%d.%m.%Y")
    display_time = db.normalize_time_str(app["visit_time"])
    branch = bs.get_branches().get(app["branch_id"], {})
    address = branch.get("address", app["branch_title"])
    client_name = str(app.get("client_name") or "Гость").strip() or "Гость"

    tg_ok, _, max_ok = await deliver_channel_notification(
        bot,
        telegram_id=app.get("telegram_id"),
        phone=app.get("client_phone") or app.get("phone"),
        tg_step_key="rem_1h",
        tg_kwargs={
            "address": db.escape_md(address),
            "service_title": db.escape_md(app["service_title"]),
            "master_name": db.escape_md(app["master_name"]),
            "visit_time": display_time,
            "branch_title": db.escape_md(app["branch_title"]),
        },
        tg_reply_markup=ikb.branch_route_kb(app["branch_id"]),
        max_step_key="max_rem_1h",
        max_kwargs={
            "client_name": client_name,
            "branch_title": app["branch_title"],
            "address": address,
            "visit_date": formatted_date,
            "formatted_date": formatted_date,
            "visit_time": display_time,
            "service_title": app["service_title"],
            "services_list": app["service_title"],
            "master_name": app["master_name"],
        },
        context_label=f"1ч напоминание #{appointment_id}",
    )
    if not force and not tg_ok and not max_ok:
        await db.release_appointment_reminder(appointment_id, "1h")


async def send_aftercare_and_nps(bot: Bot, appointment_id: int, force: bool = False):
    app = await db.get_appointment_by_id(appointment_id)
    if not app:
        return
    has_tg = _has_valid_telegram_id(app)
    has_max = _has_max_delivery(app)
    if not has_tg and not has_max:
        return

    if not force:
        if not await _is_appointment_still_valid(app, allow_completed=True, allow_max=True):
            if app.get("status") == "completed" and not app.get("completed_notify_sent"):
                end_dt_check = _visit_end_dt(app)
                if end_dt_check is None or (now_msk() - end_dt_check).total_seconds() <= 21600:
                    await db.mark_noshow_cancelled(appointment_id)
                    remove_appointment_reminders(appointment_id)
            logging.info(f"Запись #{appointment_id} была отменена — уведомление о завершении визита НЕ отправляется.")
            return

        end_dt = _visit_end_dt(app)
        if end_dt:
            overdue_sec = (now_msk() - end_dt).total_seconds()
            if overdue_sec > 7200:
                logging.info(
                    f"Визит #{appointment_id} завершился более 2 часов назад ({overdue_sec:.0f}с) — закрываем без отправки уведомления."
                )
                await db.mark_appointment_completed(appointment_id, mark_notify_sent=True)
                return

        if not await db.claim_appointment_completed_notify(appointment_id):
            logging.info(f"Уведомление о завершении визита #{appointment_id} уже отправлено — пропуск дубля.")
            await db.mark_appointment_completed(appointment_id)
            return

    allow_tg_nps = has_tg and (force or not await db.has_review_for_appointment(appointment_id))
    expect_delivery = allow_tg_nps or (has_max and (is_max_always_mode() or not has_tg))
    formatted_date = date.fromisoformat(app["visit_date"]).strftime("%d.%m.%Y")
    display_time = db.normalize_time_str(app.get("visit_time"))
    branch = bs.get_branches().get(app["branch_id"], {})
    address = branch.get("address", app["branch_title"])
    client_name = str(app.get("client_name") or "Гость").strip() or "Гость"

    tg_ok, _, max_ok = await deliver_channel_notification(
        bot,
        telegram_id=app.get("telegram_id"),
        phone=app.get("client_phone") or app.get("phone"),
        tg_step_key="nps_request",
        tg_kwargs={
            "client_name": db.escape_md(client_name),
            "branch_title": db.escape_md(app["branch_title"]),
            "service_title": db.escape_md(app["service_title"]),
            "master_name": db.escape_md(app["master_name"]),
            "visit_date": formatted_date,
            "visit_time": display_time,
        },
        tg_reply_markup=ikb.nps_rating_kb(appointment_id),
        max_step_key="max_visit_completed",
        max_kwargs={
            "client_name": client_name,
            "branch_title": app["branch_title"],
            "service_title": app["service_title"],
            "services_list": app["service_title"],
            "master_name": app["master_name"],
            "visit_date": formatted_date,
            "formatted_date": formatted_date,
            "visit_time": display_time,
            "address": address,
        },
        allow_tg=allow_tg_nps,
        allow_max=True,
        context_label=f"завершение визита #{appointment_id}",
    )
    if not force:
        if expect_delivery and not tg_ok and not max_ok:
            await db.release_appointment_completed_notify(appointment_id)
        else:
            await db.mark_appointment_completed(appointment_id)


async def send_repeat_reminder(bot: Bot, appointment_id: int, force: bool = False):
    app = await db.get_appointment_by_id(appointment_id)
    if not force and not await _is_appointment_still_valid(app, allow_completed=True):
        return
    if not _has_valid_telegram_id(app):
        return

    if not force:
        active_apps = await db.get_user_active_appointments(app["telegram_id"])
        if active_apps:
            logging.info(f"У клиента {app['telegram_id']} уже есть активная запись — повторное напоминание #{appointment_id} пропущено.")
            return

        last_comp = await db.get_last_completed_appointment(app["telegram_id"])
        if last_comp and last_comp.get("id") != appointment_id:
            last_dt = f"{last_comp['visit_date']} {db.normalize_time_str(last_comp['visit_time'])}"
            curr_dt = f"{app['visit_date']} {db.normalize_time_str(app['visit_time'])}"
            if last_dt > curr_dt:
                logging.info(f"У клиента {app['telegram_id']} уже был более свежий визит #{last_comp['id']} — повторное напоминание #{appointment_id} пропущено.")
                return

    days = await db.get_repeat_days(app.get("cat_id", "hair_removal"))
    try:
        await db.render_step_to_chat(
            bot,
            chat_id=app["telegram_id"],
            step_key="rem_repeat",
            reply_markup=ikb.repeat_booking_kb(has_past_visit=True),
            days=days,
            service_title=db.escape_md(app["service_title"]),
            master_name=db.escape_md(app["master_name"]),
            branch_title=db.escape_md(app["branch_title"])
        )
    except Exception as e:
        logging.error(f"Ошибка отправки повторного напоминания #{appointment_id}: {e}")


def remove_appointment_reminders(appointment_id: int):
    for prefix in ("rem_24h_", "rem_1h_", "rem_after_", "rem_rep_"):
        job_id = f"{prefix}{appointment_id}"
        if scheduler.get_job(job_id):
            scheduler.remove_job(job_id)


async def schedule_appointment_reminders(bot: Bot, appointment_id: int):
    remove_appointment_reminders(appointment_id)

    app = await db.get_appointment_by_id(appointment_id)
    has_tg = _has_valid_telegram_id(app)
    has_max = _has_max_delivery(app)
    if not app or app["status"] not in ("active", "completed") or (not has_tg and not has_max):
        return

    visit_dt = _parse_visit_dt(app)
    if not visit_dt:
        return
    now = now_msk()
    duration_min = int(app.get("duration", 30) or 30)

    if app["status"] == "active" and now < visit_dt:
        if not app.get("rem_24h_sent"):
            dt_24h = visit_dt - timedelta(hours=24)
            if dt_24h > now or 0 <= (now - dt_24h).total_seconds() <= 1800:
                scheduler.add_job(
                    send_24h_reminder,
                    trigger="date",
                    run_date=dt_24h,
                    args=[bot, appointment_id],
                    id=f"rem_24h_{appointment_id}",
                    misfire_grace_time=1800,
                    replace_existing=True
                )

        if not app.get("rem_1h_sent"):
            dt_1h = visit_dt - timedelta(hours=1)
            if dt_1h > now or 0 <= (now - dt_1h).total_seconds() <= 1800:
                scheduler.add_job(
                    send_1h_reminder,
                    trigger="date",
                    run_date=dt_1h,
                    args=[bot, appointment_id],
                    id=f"rem_1h_{appointment_id}",
                    misfire_grace_time=1800,
                    replace_existing=True
                )

    if not app.get("completed_notify_sent"):
        dt_after = _visit_end_dt(app)
        if dt_after:
            if dt_after > now or (now - dt_after).total_seconds() <= 7200:
                scheduler.add_job(
                    send_aftercare_and_nps,
                    trigger="date",
                    run_date=dt_after,
                    args=[bot, appointment_id],
                    id=f"rem_after_{appointment_id}",
                    misfire_grace_time=7200,
                    replace_existing=True
                )
            else:
                await db.mark_appointment_completed(appointment_id, mark_notify_sent=True)

    if has_tg:
        repeat_days = await db.get_repeat_days(app.get("cat_id", "hair_removal"))
        dt_repeat = visit_dt + timedelta(days=repeat_days)
        if dt_repeat > now:
            scheduler.add_job(
                send_repeat_reminder,
                trigger="date",
                run_date=dt_repeat,
                args=[bot, appointment_id],
                id=f"rem_rep_{appointment_id}",
                misfire_grace_time=3600,
                replace_existing=True
            )


async def send_weekly_digest_job(bot: Bot):
    """Автоматическая рассылка еженедельного дайджеста по понедельникам в 10:00 МСК."""
    logging.info("Формирование и рассылка еженедельного управленческого дайджеста Sahar&Vosk...")
    now = now_msk()
    days_since_monday = now.weekday() + 7
    prev_monday = (now - timedelta(days=days_since_monday)).date()
    prev_sunday = prev_monday + timedelta(days=6)

    start_date = prev_monday.isoformat()
    end_date = prev_sunday.isoformat()

    text = await db.build_management_digest_text(start_date=start_date, end_date=end_date, is_weekly=True)
    all_admins = await db.get_all_admin_ids(ADMIN_IDS)

    safe_digest = db._clip_utf16(text, 4096)
    for admin_id in all_admins:
        try:
            await bot.send_message(
                chat_id=admin_id,
                text=safe_digest,
                parse_mode="Markdown"
            )
        except TelegramBadRequest:
            try:
                await bot.send_message(
                    chat_id=admin_id,
                    text=safe_digest
                )
            except Exception as e:
                logging.warning(f"Не удалось доставить еженедельный дайджест администратору {admin_id}: {e}")
        except Exception as e:
            logging.warning(f"Не удалось доставить еженедельный дайджест администратору {admin_id}: {e}")


def schedule_weekly_digest_cron(bot: Bot):
    scheduler.add_job(
        send_weekly_digest_job,
        trigger=CronTrigger(day_of_week="mon", hour=10, minute=0, timezone=MSK_TZ),
        args=[bot],
        id="weekly_management_digest",
        misfire_grace_time=3600,
        replace_existing=True
    )


async def restore_all_reminders(bot: Bot):
    schedule_weekly_digest_cron(bot)
    apps = await db.get_appointments_for_scheduler()
    for app in apps:
        await schedule_appointment_reminders(bot, app["id"])


restore_scheduled_jobs = restore_all_reminders