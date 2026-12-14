import os
import re
import time
import unicodedata
import uuid
import hashlib
import httpx
import asyncio
from typing import Optional
from datetime import datetime, timedelta, date
from contextlib import asynccontextmanager
from fastapi import FastAPI, HTTPException, Header, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import Response
from pydantic import BaseModel
from receipt import build_receipt_pdf
from supabase import create_client, Client
from apscheduler.schedulers.asyncio import AsyncIOScheduler

# ---- Config ----
THAIPOST_API_KEY      = os.getenv("THAIPOST_API_KEY", "")
ETRACKINGS_API_URL    = "https://api.etrackings.com/api/v3/tracks/find"
ETRACKINGS_API_KEY    = os.getenv("ETRACKINGS_API_KEY", "")
ETRACKINGS_KEY_SECRET = os.getenv("ETRACKINGS_KEY_SECRET", "")
KEX_SCRAPER_URL       = os.getenv("KEX_SCRAPER_URL", "")   # Railway microservice URL
KEX_SCRAPER_KEY       = os.getenv("KEX_SCRAPER_KEY", "vela-kex-scraper")
SUPABASE_URL     = os.getenv("SUPABASE_URL", "")
SUPABASE_KEY     = os.getenv("SUPABASE_KEY", "")
SUPABASE_SERVICE_KEY = os.getenv("SUPABASE_SERVICE_KEY", "")
TOKEN_URL        = "https://trackapi.thailandpost.co.th/post/api/v1/authenticate/token"
TRACK_URL        = "https://trackapi.thailandpost.co.th/post/api/v1/track"

DONE_STATUSES = {"delivered", "returned"}

# ---- SMS Config ----
SMS_API_KEY    = os.getenv("SMS_API_KEY", "")
SMS_API_SECRET = os.getenv("SMS_API_SECRET", "")
SMS_SENDER     = "VeLA"

# SMS — ส่งเฉพาะตอนถึงเท่านั้น (ประหยัดเครดิต)
SMS_TEMPLATES = {
    "accepted":         "VeLA Cold Brew: ร้านได้จัดกาแฟของคุณแล้ว 📦 ติดตามพัสดุได้เลย: velacoldbrew.com/track/{barcode}",
    "in_transit":       None,  # ไม่ส่ง SMS
    "out_for_delivery": None,  # ไม่ส่ง SMS
    "delivered": "VeLA Cold Brew: พัสดุของคุณถึงแล้ว ✓ ขอบคุณที่สั่งซื้อนะคะ 🐰 สั่งซื้อและรับสิทธิพิเศษสมาชิกได้ที่: velacoldbrew.com",
    "returned": None,  # แจ้ง admin ผ่าน LINE
    "problem":  None,  # แจ้ง admin ผ่าน LINE
}

# LINE — ส่งทั้งตอนจัดส่งและตอนถึง (ฟรี)
LINE_TEMPLATES = {
    "accepted": "VeLA Cold Brew: ร้านได้จัดกาแฟของคุณแล้ว 📦 ติดตามพัสดุได้เลย: velacoldbrew.com/track/{barcode}",
    "in_transit":       None,
    "out_for_delivery": None,
    "delivered": "VeLA Cold Brew: พัสดุของคุณถึงแล้ว ✓ ขอบคุณที่สั่งซื้อนะคะ 🐰 สั่งซื้อและรับสิทธิพิเศษสมาชิกได้ที่: velacoldbrew.com",
    "returned": None,
    "problem":  None,
}


ADMIN_LINE_USER_ID = os.getenv("ADMIN_LINE_USER_ID", "U28d1b5573f79da2f3ff3f52ccc1fcf1c")
# เบอร์มือถือเจ้าของร้าน — ใช้รับ SMS เตือนออเดอร์เมื่อ LINE ส่งไม่สำเร็จ (เช่น โควตา LINE เต็ม)
# default = เบอร์ร้าน · ตั้ง env ADMIN_SMS_PHONE เป็นเบอร์มือถือจริงได้โดยไม่ต้องแก้โค้ด
ADMIN_SMS_PHONE = os.getenv("ADMIN_SMS_PHONE", "0906980460").strip()
ALERT_STATUSES = {"returned", "problem"}

async def send_line_notify(line_user_id: str, message: str, barcode: str = "", status: str = "", customer: str = "", phone: str = "", image_url: str = ""):
    """ส่งข้อความผ่าน LINE OA — retry ถ้าเจอ error ชั่วคราว (5xx/timeout) สูงสุด 3 ครั้ง
    image_url: ถ้ามี https ส่งรูป (image message) ต่อท้ายข้อความด้วย (เช่น รูปหลักฐานส่งของ)"""
    token = os.getenv("LINE_CHANNEL_TOKEN", "")
    if not token:
        print("[LINE] ยังไม่ได้ตั้ง LINE_CHANNEL_TOKEN")
        return False

    messages = [{"type": "text", "text": message}]
    if image_url and str(image_url).startswith("https://"):
        messages.append({"type": "image", "originalContentUrl": image_url, "previewImageUrl": image_url})

    MAX_ATTEMPTS = 3
    success = False
    last_detail = ""
    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            async with httpx.AsyncClient(timeout=8) as client:
                resp = await client.post(
                    "https://api.line.me/v2/bot/message/push",
                    headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
                    json={"to": line_user_id, "messages": messages}
                )
            if resp.status_code == 200:
                success = True
                print(f"[LINE] ✓ ส่งหา {line_user_id[:8]}... สำเร็จ" + (f" (ครั้งที่ {attempt})" if attempt > 1 else ""))
                break
            last_detail = f"{resp.status_code} {resp.text}"
            # 4xx = error ถาวร (token/รูปแบบผิด) ไม่ต้อง retry | 5xx = LINE ล่มชั่วคราว → ลองใหม่
            if resp.status_code < 500:
                print(f"[LINE] ✗ {last_detail} (client error — ไม่ retry)")
                break
            print(f"[LINE] ✗ {last_detail} (ครั้งที่ {attempt}/{MAX_ATTEMPTS})")
        except Exception as e:
            last_detail = str(e)
            print(f"[LINE] ERROR ครั้งที่ {attempt}/{MAX_ATTEMPTS}: {e}")
        if attempt < MAX_ATTEMPTS:
            await asyncio.sleep(attempt)   # backoff 1s, 2s

    if not success and last_detail:
        print(f"[LINE] ✗ ยอมแพ้หลังลอง {MAX_ATTEMPTS} ครั้ง: {last_detail}")

    # Fallback เตือนเจ้าของร้าน: ถ้านี่คือการแจ้งเตือน "เจ้าของ" (ADMIN_LINE_USER_ID) แล้ว LINE ส่งไม่สำเร็จ
    # (ที่พบบ่อย = โควตา LINE เต็ม 429 "monthly limit") → เด้ง SMS หาเจ้าของแทน จะได้ไม่พลาดออเดอร์
    # (ลูกค้ามี SMS fallback แยกอยู่แล้วใน notify flow — อันนี้สำหรับเจ้าของโดยเฉพาะ)
    if (not success) and ADMIN_LINE_USER_ID and line_user_id == ADMIN_LINE_USER_ID and ADMIN_SMS_PHONE:
        try:
            _msg = (message or "").strip()
            _first = _msg.splitlines()[0] if _msg else "มีการแจ้งเตือนใหม่"
            sms_text = ("VeLA แจ้งเตือน: " + _first)[:160]
            ok_sms = await send_sms(ADMIN_SMS_PHONE, sms_text, force=True)
            print(f"[admin-notify] LINE ล้มเหลว → ส่ง SMS หาเจ้าของ ...{ADMIN_SMS_PHONE[-4:]}: {'OK' if ok_sms else 'FAIL'}")
        except Exception as e:
            print(f"[admin-notify] SMS fallback error: {e}")

    # log ลง sms_logs (ครั้งเดียวหลังจบ retry)
    if barcode and status:
        try:
            sb = get_supabase()
            sb.table("sms_logs").insert({
                "barcode":      barcode,
                "phone":        phone,
                "customer":     customer,
                "status":       status,
                "message":      message,
                "success":      success,
                "notify_via":   "line",
                "delivery_status": "sent" if success else "failed",
            }).execute()
        except Exception as log_err:
            print(f"[LINE] log error: {log_err}")
    return success


# ---- เตือนเติมเครดิต SMS เข้า LINE แอดมิน ----
SMS_CREDIT_LOW_THRESHOLD  = int(os.getenv("SMS_CREDIT_LOW_THRESHOLD", "50"))      # เตือนล่วงหน้าเมื่อเครดิตเหลือ <= ค่านี้
SMS_CREDIT_ALERT_COOLDOWN = int(os.getenv("SMS_CREDIT_ALERT_COOLDOWN", "21600"))  # กันสแปม: เตือนซ้ำได้ทุก 6 ชม.
_last_sms_credit_alert = 0.0

async def _alert_admin_low_credit(reason: str):
    """แจ้งแอดมินทาง LINE ว่าเครดิต SMS ใกล้หมด/หมด — กันสแปมด้วย cooldown"""
    global _last_sms_credit_alert
    if not ADMIN_LINE_USER_ID:
        return
    now = time.time()
    if now - _last_sms_credit_alert < SMS_CREDIT_ALERT_COOLDOWN:
        return   # เพิ่งเตือนไป ยังไม่ถึงเวลาเตือนซ้ำ
    _last_sms_credit_alert = now
    try:
        await send_line_notify(
            ADMIN_LINE_USER_ID,
            "⚠️ เครดิต SMS VeLA\n" + reason +
            "\n\nผลกระทบ: ลูกค้าที่ล็อกอินด้วยเบอร์ (OTP) จะเข้าไม่ได้ และ SMS แจ้งสลิป/เลขพัสดุ/เตือนค้างชำระจะไม่ถูกส่ง (LINE ยังปกติ)\n"
            "👉 เติมเครดิตที่ Thaibulksms แล้วระบบจะกลับมาเองค่ะ 🐰"
        )
        print(f"[SMS] ⚠️ แจ้งแอดมินเรื่องเครดิตแล้ว: {reason}")
    except Exception as e:
        print(f"[SMS] แจ้งแอดมินไม่สำเร็จ: {e}")


async def send_sms(phone: str, message: str, barcode: str = "", status: str = "", customer: str = "", force: bool = False):
    """ส่ง SMS ผ่าน Thaibulksms พร้อม log (force=True ข้าม dedup ให้ส่งซ้ำได้)"""
    if not SMS_API_KEY or not SMS_API_SECRET:
        print(f"[SMS] ยังไม่ได้ตั้ง SMS key")
        return False
    if not phone or len(phone) < 9:
        print(f"[SMS] เบอร์โทรไม่ถูกต้อง: {phone}")
        return False

    # เช็คว่าเคยส่ง status นี้ไปแล้วหรือยัง (เฉพาะกรณีมี barcode และไม่ force)
    if barcode and status and not force:
        try:
            sb = get_supabase()
            existing = sb.table("sms_logs").select("id").eq("barcode", barcode).eq("status", status).execute()
            if existing.data:
                print(f"[SMS] ข้าม {barcode} → {status} (เคยส่งแล้ว)")
                return False
        except:
            pass

    success = False
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.post(
                "https://api-v2.thaibulksms.com/sms",
                data={
                    "msisdn":  phone,
                    "message": message,
                    "sender":  SMS_SENDER,
                },
                headers={"content-type": "application/x-www-form-urlencoded"},
                auth=(SMS_API_KEY, SMS_API_SECRET),
            )
            data = resp.json()
            # Thaibulksms success = มี phone_number_list และไม่มี error
            success = (
                "error" not in data and
                len(data.get("phone_number_list", [])) > 0
            )
            message_id = data.get("phone_number_list", [{}])[0].get("message_id", "") if success else ""
            if success:
                credit_left = data.get("remaining_credit", "?")
                print(f"[SMS] ✓ ส่งไปที่ ...{phone[-4:]} สำเร็จ (เครดิตคงเหลือ: {credit_left})")
                # เตือนล่วงหน้าเมื่อเครดิตใกล้หมด (ก่อนถึง 0 จะได้เติมทัน)
                try:
                    cl = float(str(credit_left).replace(",", ""))
                    if cl <= SMS_CREDIT_LOW_THRESHOLD:
                        await _alert_admin_low_credit(f"เครดิตเหลือ {cl:.0f} เครดิต (ต่ำกว่าเกณฑ์เตือน {SMS_CREDIT_LOW_THRESHOLD})")
                except (TypeError, ValueError):
                    pass
            else:
                print(f"[SMS] ✗ ส่งไม่สำเร็จ: {data}")
                # เครดิตหมด (code 116 ERROR_INSUFFICIENT_CREDIT) → เตือนแอดมินทันที
                err = data.get("error") or {}
                if err.get("code") == 116 or "INSUFFICIENT" in str(err.get("name", "")).upper():
                    await _alert_admin_low_credit("เครดิตหมดแล้ว — ส่ง SMS ไม่ได้")
    except Exception as e:
        print(f"[SMS] ERROR: {e}")

    # Log ทุกการส่ง
    if barcode and status:
        try:
            sb = get_supabase()
            sb.table("sms_logs").insert({
                "barcode":         barcode,
                "phone":           phone,
                "customer":        customer,
                "status":          status,
                "message":         message,
                "success":         success,
                "message_id":      message_id,
                "notify_via":      "sms",
                "delivery_status": "sent" if success else "failed",
            }).execute()
        except Exception as e:
            print(f"[SMS] log error: {e}")

    return success


# ช่องที่ลูกค้าเลือก "ปิด" แจ้งเตือนไว้ชัดเจน — เท่านั้นที่จะไม่ส่ง LINE
_NOTIFY_OPT_OUT = {"off", "none", "disabled", "mute", "muted"}

def _resolve_notify_channel(notify_ch, line_uid) -> str:
    """เลือกช่องแจ้งเตือน:
    - ถ้ามี line_user_id → ใช้ LINE เสมอ (notify_channel='sms' ที่ติดมาจาก default เดิม
      ไม่ถือว่าเป็นการเลือกปิด LINE — ลูกค้าที่ login LINE ต้องได้แจ้งเตือนทาง LINE)
    - ยกเว้นลูกค้าตั้งค่าปิดแจ้งเตือนไว้ชัดเจน (off/none/...) → คืน 'off'
    - ไม่มี line_user_id → 'sms'
    """
    ch = (notify_ch or "").strip().lower()
    if ch in _NOTIFY_OPT_OUT:
        return "off"
    if line_uid:
        return "line"
    return "sms"

async def _notify_customer_line(sb, order_id: str, phone: str, customer: str, message: str, status_tag: str) -> bool:
    """แจ้งลูกค้าทาง LINE (หา line_user_id จากเบอร์) — ส่งเมื่อผูก LINE ไว้และไม่ได้ปิดแจ้งเตือน + เขียน log"""
    try:
        line_uid  = ""
        notify_ch = None
        if phone:
            look = sb.table("customers").select("line_user_id,notify_channel").eq("phone", phone).execute()
            if look.data:
                line_uid  = look.data[0].get("line_user_id") or ""
                notify_ch = look.data[0].get("notify_channel")
        channel = _resolve_notify_channel(notify_ch, line_uid)
        if channel == "line" and line_uid:
            await send_line_notify(line_uid, message, barcode=order_id, status=status_tag, customer=customer, phone=phone)
            return True
    except Exception as e:
        print(f"[customer-notify] {status_tag} error: {e}")
    return False


async def _notify_customer(sb, order_id: str, phone: str, customer: str,
                           line_message: str, sms_message: str, status_tag: str) -> str:
    """แจ้งลูกค้าแบบมี fallback:
    - มี line_user_id และไม่ได้ปิดแจ้งเตือน → ส่ง LINE
    - ไม่มี LINE (ลูกค้า login ด้วยเบอร์/OTP) → ส่ง SMS แทน (force=True กันโดน dedup)
    - ปิดแจ้งเตือนไว้ชัดเจน → ไม่ส่ง
    คืนช่องที่ส่งจริง: 'line' / 'sms' / 'off' / '' (ส่งไม่ได้)
    """
    line_uid  = ""
    notify_ch = None
    try:
        if phone:
            look = sb.table("customers").select("line_user_id,notify_channel").eq("phone", phone).execute()
            if look.data:
                line_uid  = look.data[0].get("line_user_id") or ""
                notify_ch = look.data[0].get("notify_channel")
        channel = _resolve_notify_channel(notify_ch, line_uid)
        if channel == "off":
            print(f"[customer-notify] {status_tag} ข้าม {customer} → ปิดแจ้งเตือน")
            return "off"
        if channel == "line" and line_uid:
            ok_line = await send_line_notify(line_uid, line_message, barcode=order_id, status=status_tag, customer=customer, phone=phone)
            if ok_line:
                return "line"
            # LINE ส่งไม่สำเร็จ (เช่น token เพิก/LINE 5xx หลัง retry) → ตกไป SMS แทน ไม่ให้ลูกค้าพลาดการแจ้ง
            print(f"[customer-notify] {status_tag} LINE ล้มเหลว → ตก SMS ({customer})")
        # fallback → SMS (ไม่มี LINE หรือ LINE ล้มเหลว)
        ph = (phone or "").strip()
        if ph and ph != "-" and len(ph) >= 9:
            ok = await send_sms(ph, sms_message, barcode=order_id, status=status_tag, customer=customer, force=True)
            return "sms" if ok else ""
    except Exception as e:
        print(f"[customer-notify] {status_tag} error: {e}")
    return ""

# ---- Token cache ----
_token_cache: dict = {"token": None, "expires_at": 0}

# ---- Supabase client (singleton) ----
# สร้าง client ครั้งเดียวแล้ว reuse — เดิมสร้างใหม่ทุก request ทำให้เปิด TLS connection ใหม่
# ไป Supabase ทุกครั้ง (+~1-2s ต่อ request) · ใช้ตัวเดียวร่วมกัน = reuse connection pool เร็วขึ้นมาก
# ปลอดภัยเพราะใช้ service_role key คงที่ ไม่มีการ set auth/token ต่อ request (httpx.Client thread-safe)
_supabase_client: Optional[Client] = None

def get_supabase() -> Client:
    """ใช้ service role key เพื่อ bypass RLS (backend only) · singleton + reuse connection"""
    global _supabase_client
    if _supabase_client is None:
        key = SUPABASE_SERVICE_KEY if SUPABASE_SERVICE_KEY else SUPABASE_KEY
        _supabase_client = create_client(SUPABASE_URL, key)
    return _supabase_client

# ---- Status mapping ----
STATUS_MAP = {
    "101": ("accepted",          "รับฝากแล้ว"),
    "102": ("accepted",          "รับฝากแล้ว"),
    "103": ("accepted",          "รับฝากแล้ว"),
    "201": ("in_transit",        "อยู่ระหว่างขนส่ง"),
    "202": ("in_transit",        "อยู่ระหว่างขนส่ง"),
    "203": ("in_transit",        "อยู่ระหว่างขนส่ง"),
    "204": ("in_transit",        "อยู่ระหว่างขนส่ง"),
    "205": ("in_transit",        "อยู่ระหว่างขนส่ง"),
    "206": ("in_transit",        "ถึงที่ทำการไปรษณีย์"),
    "207": ("in_transit",        "อยู่ระหว่างขนส่ง"),
    "208": ("in_transit",        "อยู่ระหว่างขนส่ง"),
    "209": ("in_transit",        "อยู่ระหว่างขนส่ง"),
    "210": ("in_transit",        "อยู่ระหว่างขนส่ง"),
    "211": ("in_transit",        "รับเข้าศูนย์คัดแยก"),
    "212": ("in_transit",        "อยู่ระหว่างขนส่ง"),
    "301": ("in_transit",        "อยู่ระหว่างขนส่ง"),
    "302": ("in_transit",        "อยู่ระหว่างขนส่ง"),
    "303": ("delivered",         "ผู้รับมารับเอง"),
    "304": ("problem",           "ติดต่อผู้รับไม่ได้"),
    "305": ("returned",          "ผู้รับปฏิเสธการรับ"),  # นำจ่ายไม่สำเร็จ - ปฏิเสธรับ
    "306": ("returned",          "ส่งคืนต้นทาง"),         # ส่งคืนต้นทาง
    "307": ("returned",          "ผู้รับปฏิเสธการรับ"),
    "401": ("out_for_delivery",  "ออกนำจ่ายแล้ว"),
    "402": ("out_for_delivery",  "ออกนำจ่ายแล้ว"),
    "501": ("delivered",         "จัดส่งสำเร็จ"),
    "502": ("delivered",         "จัดส่งสำเร็จ"),
    "503": ("delivered",         "จัดส่งสำเร็จ"),
    "504": ("delivered",         "จัดส่งสำเร็จ"),
    "600": ("returned",          "ตีกลับ"),
    "601": ("returned",          "ตีกลับ"),
    "602": ("returned",          "ตีกลับ"),
    "603": ("returned",          "ส่งคืนต้นทาง"),
    "700": ("problem",           "มีปัญหา"),
    "701": ("problem",           "มีปัญหา"),
}

def map_status(code: str):
    code = str(code).strip()
    if not code:
        return ("pending", "รอข้อมูล")
    return STATUS_MAP.get(code, ("unknown", f"ไม่ทราบสถานะ ({code})"))


# ---- Thailand Post helpers ----
async def get_access_token() -> str:
    now = time.time()
    if _token_cache["token"] and now < _token_cache["expires_at"] - 60:
        return _token_cache["token"]
    async with httpx.AsyncClient(timeout=15) as client:
        resp = await client.post(
            TOKEN_URL,
            headers={"Authorization": f"Token {THAIPOST_API_KEY}", "Content-Type": "application/json"},
        )
        if resp.status_code != 200:
            raise HTTPException(status_code=502, detail=f"ขอ token ไม่สำเร็จ: {resp.status_code} — {resp.text}")
        data = resp.json()
        token = data.get("token")
        if not token:
            raise HTTPException(status_code=502, detail=f"ไม่ได้รับ token: {data}")
        _token_cache["token"] = token
        _token_cache["expires_at"] = now + 3600
        return token


def detect_carrier(barcode: str) -> str:
    """ตรวจสอบ 'ผู้ให้บริการ tracking' (สำหรับ route API เช็คสถานะ) จาก format เลข tracking"""
    b = (barcode or "").upper()
    # เลขขึ้นต้น SPX = Shopee Xpress ชัดเจน — เข้ากลุ่ม flash-express ที่จะ "ลอง SPX ก่อน"
    if re.match(r'^SPX', b):               return "flash-express"
    # Flash Express (Shopee-managed) ใช้เลข THxxxxxxxxxxC — แต่ SPX ก็ใช้ TH เหมือนกัน
    # → เข้ากลุ่ม flash-express แล้วให้ fetch_tracking/cron ลอง SPX ก่อน ถ้าไม่ใช่ค่อย Flash
    if re.match(r'^TH', b):                 return "flash-express"
    if re.match(r'^(SXF|SCPK)', b):        return "kex-express"
    if re.match(r'^(FLE|FEX)', b):         return "flash-express"
    # eTrackings ถูกลบออกแล้ว (ไม่ใช้บริการเสียเงินนี้แล้ว) — เลข TDE/JPT/JTTH/SCG จะตกไป thailand_post
    return "thailand_post"


def business_carrier(tracking: str, chosen: str = "") -> str:
    """แปลงเลข tracking → 'ชื่อขนส่งจริง' สำหรับเก็บ/แสดง (Flash Express / KEX Express / Thaipost / Seller Own Fleet)"""
    t = (tracking or "").upper().strip()
    if t.startswith("TH"):    return "Flash Express"   # Shopee-managed THxxxxC
    if t.startswith("SXF"):   return "KEX Express"
    if t.startswith(("JM", "WB")):  return "Thaipost"  # ไปรษณีย์ไทย (ลงทะเบียน/EMS)
    if t in ("", "-"):        return chosen or "Seller Own Fleet"
    return chosen or "Thaipost"


async def fetch_etrackings(barcode: str, courier: str) -> dict:
    """ดึงสถานะพัสดุจาก eTrackings API (Kerry, Flash, J&T)"""
    ETRACK_STATUS_MAP = {
        "ON_DELIVERED":    ("delivered",         "จัดส่งสำเร็จ"),
        "ON_SHIPPING":     ("out_for_delivery",   "กำลังจัดส่ง"),
        "ON_PICKED_UP":    ("accepted",           "รับฝากแล้ว"),
        "ON_TRANSIT":      ("in_transit",         "อยู่ระหว่างขนส่ง"),
        "ON_OTHER_STATUS": ("in_transit",         "อยู่ระหว่างขนส่ง"),
        "ON_RETURNED":     ("returned",           "ส่งคืนต้นทาง"),
        "ON_FAILED":       ("problem",            "จัดส่งไม่สำเร็จ"),
        "ON_EXCEPTION":    ("problem",            "มีปัญหา"),
    }
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            res = await client.post(
                "https://api.etrackings.com/api/v3/tracks/find",
                headers={
                    "Content-Type":          "application/json",
                    "Etrackings-Api-Key":    ETRACKINGS_API_KEY,
                    "Etrackings-Key-Secret": ETRACKINGS_KEY_SECRET,
                    "Accept-Language":       "th",
                },
                json={"courier": courier, "trackingNo": barcode},
            )
            body = res.json()
            if res.status_code != 200 or not body.get("data"):
                print(f"[eTrackings] {barcode} → {body.get('meta', {})}")
                return {"barcode": barcode, "status": "unknown", "status_th": "ไม่พบข้อมูล"}

            track = body["data"]
            raw_status = track.get("status", "")
            status, status_th = ETRACK_STATUS_MAP.get(raw_status, ("in_transit", track.get("currentStatus", raw_status)))

            # สร้าง events จาก timelines — eTrackings ส่งมาเรียงจากเก่าไปใหม่อยู่แล้ว
            events = []
            for day in (track.get("timelines") or []):
                for detail in (day.get("details") or []):
                    events.append({
                        "datetime":    detail.get("dateTime", ""),
                        "description": detail.get("description", ""),
                        "status_th":   detail.get("description", ""),
                    })

            return {
                "barcode":         barcode,
                "status":          status,
                "status_th":       status_th,
                "latest_location": track.get("currentStatus", ""),
                "events":          events,
            }
    except Exception as e:
        print(f"[eTrackings] error {barcode}: {e}")
        return {"barcode": barcode, "status": "error", "status_th": "เชื่อมต่อไม่ได้"}


def _event_sort_key(ev: dict):
    """คีย์เรียง event ตามเวลาจริง (เก่า→ใหม่) — parse รูปแบบไปรษณีย์ไทย 'DD/MM/YYYY HH:MM:SS+TZ' (ปี พ.ศ.) และ ISO
    ปีเป็น พ.ศ. หรือ ค.ศ. ไม่สำคัญต่อการเรียง เพราะ monotonic เหมือนกัน"""
    dt = (ev.get("datetime") or "").strip()
    m = re.search(r'(\d{1,2})/(\d{1,2})/(\d{4})\s+(\d{1,2}):(\d{2})(?::(\d{2}))?', dt)
    if m:
        d, mo, y, hh, mm, ss = m.groups()
        return (int(y), int(mo), int(d), int(hh), int(mm), int(ss or 0))
    m2 = re.search(r'(\d{4})-(\d{2})-(\d{2})[T ](\d{2}):(\d{2})(?::(\d{2}))?', dt)
    if m2:
        y, mo, d, hh, mm, ss = m2.groups()
        return (int(y), int(mo), int(d), int(hh), int(mm), int(ss or 0))
    return (0, 0, 0, 0, 0, 0)  # ไม่รู้เวลา → ถือว่าเก่าสุด


async def fetch_tracking_batch(barcodes: list) -> list:
    """เรียก Thailand Post API แบบ batch สูงสุด 20 เลขต่อครั้ง"""
    token = await get_access_token()
    async with httpx.AsyncClient(timeout=30) as client:
        resp = await client.post(
            TRACK_URL,
            json={"status": "all", "language": "TH", "barcode": barcodes},
            headers={"Authorization": f"Token {token}", "Content-Type": "application/json"},
        )
    if resp.status_code != 200:
        raise HTTPException(status_code=502, detail=f"ไปรษณีไทย API: HTTP {resp.status_code} — {resp.text}")
    data = resp.json()
    if not data.get("status"):
        raise HTTPException(status_code=502, detail=data.get("message", "API error"))
    response    = data.get("response", {})
    items       = response.get("items", {})
    track_count = response.get("track_count", {})

    # diagnostic: โควตา track รายวัน + ได้ข้อมูลกี่เลขจาก batch นี้
    # (ถ้าได้ 0 เลข + count ใกล้ limit = โควตาเต็ม | ถ้าบางเลขได้บางเลขไม่ได้ = พัสดุนั้นยังไม่เข้า API)
    _got = sum(1 for b in barcodes if items.get(b))
    _empty = [b for b in barcodes if not items.get(b)]
    print(f"[thaipost-api] เช็ค {len(barcodes)} เลข · ได้ข้อมูล {_got} · "
          f"track_count={track_count.get('count_number')}/{track_count.get('track_count_limit')}"
          + (f" · ไม่มีข้อมูล: {_empty}" if _empty else ""))

    results = []
    for barcode in barcodes:
        events_raw = items.get(barcode, [])
        events = []
        for e in events_raw:
            code = str(e.get("status", "")).strip()
            status, desc_th = map_status(code) if code else ("pending", "รอข้อมูล")
            events.append({
                "status_code":  code,
                "status":       status,
                "description":  e.get("status_description") or desc_th,
                "datetime":     e.get("status_date"),
                "location":     e.get("location"),
            })
        # เรียงตามเวลาจริง (เก่า→ใหม่) แทนการ reverse แบบเดาลำดับ — กันเคส API ส่งลำดับสลับ
        # (บั๊กเดิม: บาง parcel API ส่งเก่า→ใหม่ พอ reverse กลายเป็นใหม่→เก่า ทำให้ latest ชี้ไป event รับฝาก)
        events.sort(key=_event_sort_key)
        latest = events[-1] if events else None
        # ถ้ามี delivered ใน events ใดๆ → ใช้ delivered เสมอ
        # เพราะไปรษณีย์บางทีบันทึก "ติดต่อไม่ได้" พร้อมกับ "นำจ่ายสำเร็จ" ห่างกันแค่วินาทีเดียว
        has_delivered = any(e["status"] in DONE_STATUSES for e in events)
        if has_delivered:
            delivered_event = next((e for e in reversed(events) if e["status"] in DONE_STATUSES), None)
            current_status = delivered_event["status"] if delivered_event else "delivered"
            current_status_th = delivered_event["description"] if delivered_event else "จัดส่งสำเร็จ"
            if delivered_event:
                latest = delivered_event  # การ์ดบนโชว์ location/เวลา ของ event นำจ่ายสำเร็จ ให้ตรงกับสถานะ
        else:
            current_status, current_status_th = map_status(latest["status_code"] if latest else "")
        results.append({
            "barcode":           barcode,
            "status":            current_status,
            "status_th":         current_status_th,
            "latest_event":      latest,
            "events":            events,
            "track_count_today": track_count.get("count_number"),
            "track_count_limit": track_count.get("track_count_limit"),
        })
    return results


# ── SPX (Shopee Express) — เรียก open endpoint ของ spx.co.th ตรง (ไม่ต้อง scraper/ไม่ต้อง auth) ──
SPX_TRACK_URL = "https://spx.co.th/shipment/order/open/order/get_order_info"
# milestone_code ของ SPX → สถานะระบบเรา
_SPX_MILESTONE = {
    1: ("accepted",         "เตรียมจัดส่ง"),
    2: ("accepted",         "รับพัสดุแล้ว"),
    3: ("in_transit",       "อยู่ระหว่างขนส่ง"),
    4: ("in_transit",       "อยู่ระหว่างขนส่ง"),
    5: ("in_transit",       "อยู่ระหว่างขนส่ง"),
    6: ("out_for_delivery", "กำลังนำจ่าย"),
    8: ("delivered",        "จัดส่งสำเร็จ"),
}

async def fetch_spx(barcode: str) -> Optional[dict]:
    """ดึงสถานะพัสดุ SPX (Shopee Express) จาก open endpoint ของ spx.co.th
    คืน None ถ้าไม่ใช่พัสดุ SPX (ไม่มี records) → ให้ caller ลอง Flash ต่อ
    (เลข TH ใช้ร่วมกันทั้ง SPX และ Flash แยกจากหัวเลขไม่ได้ จึงลอง SPX ก่อน)"""
    try:
        async with httpx.AsyncClient(timeout=20) as client:
            r = await client.get(SPX_TRACK_URL,
                                  params={"spx_tn": barcode, "language_code": "th"},
                                  headers={"User-Agent": "Mozilla/5.0"})
        if r.status_code != 200:
            return None
        j = r.json()
        recs = (((j.get("data") or {}).get("sls_tracking_info") or {}).get("records")) or []
        if not recs:
            return None   # ไม่ใช่พัสดุ SPX (หรือ 3PL) → ให้ caller ลอง Flash/SPX-scraper ต่อ
    except Exception as e:
        print(f"[SPX] error {barcode}: {e}")
        return None

    events = []
    for e in recs:
        ms = e.get("milestone_code")
        st, th = _SPX_MILESTONE.get(ms, ("in_transit", e.get("milestone_name") or "อยู่ระหว่างขนส่ง"))
        name = ((e.get("tracking_name") or "") + " " + (e.get("description") or ""))
        low  = name.lower()
        if "return" in low or "ตีกลับ" in name or "ส่งคืน" in name:
            st, th = "returned", "ตีกลับ/ส่งคืนต้นทาง"
        elif "เสียหาย" in name or "ชำรุด" in name or "คืนเงิน" in name or "damage" in low or "refund" in low:
            st, th = "problem", (e.get("description") or "พัสดุเสียหาย/คืนเงินผู้ซื้อ")
        elif "fail" in low or "unsuccess" in low or "ไม่สำเร็จ" in name:
            st, th = "problem", "นำจ่ายไม่สำเร็จ"
        dt = ""
        t  = e.get("actual_time")
        if t:
            try:
                dt = datetime.utcfromtimestamp(int(t) + 7 * 3600).strftime("%Y-%m-%d %H:%M:%S")
            except Exception:
                dt = ""
        # SPX คืน current_location เป็น object {location_name, full_address, lng, lat, ...}
        # ต้องแปลงเป็น string ก่อน ไม่งั้นหน้าเว็บ render object → React error #31 (crash ทั้งหน้า)
        loc = e.get("current_location") or ""
        if isinstance(loc, dict):
            loc = loc.get("location_name") or loc.get("full_address") or ""
        events.append({
            "status_code": str(e.get("tracking_code") or ""),
            "status":      st,
            "description": (e.get("description") or th or "").strip(),
            "datetime":    dt,
            "location":    str(loc or ""),
        })
    events.reverse()   # records[0]=ล่าสุด → เรียงเก่า→ใหม่ ให้เหมือน carrier อื่น
    latest = events[-1] if events else None
    if any(ev["status"] == "delivered" for ev in events):
        delivered  = next((ev for ev in reversed(events) if ev["status"] == "delivered"), None)
        cur_status = "delivered"
        cur_th     = (delivered or {}).get("description") or "จัดส่งสำเร็จ"
        if delivered:
            latest = delivered
    else:
        cur_status = latest["status"] if latest else "pending"
        cur_th     = latest["description"] if latest else "รอข้อมูล"
    return {
        "barcode":      barcode,
        "status":       cur_status,
        "status_th":    cur_th,
        "latest_event": latest,
        "events":       events,
        "carrier":      "SPX Express",
    }


async def fetch_tracking(barcode: str) -> dict:
    """ดึงสถานะพัสดุ — route อัตโนมัติตาม carrier"""
    carrier = detect_carrier(barcode)
    if carrier == "kex-express":
        # Kerry → ลอง Railway scraper ก่อน ถ้าไม่มีค่อย eTrackings
        if KEX_SCRAPER_URL:
            try:
                async with httpx.AsyncClient(timeout=35) as client:
                    r = await client.get(
                        f"{KEX_SCRAPER_URL}/track/{barcode}",
                        headers={"x-api-key": KEX_SCRAPER_KEY},
                    )
                    if r.status_code == 200:
                        data = r.json()
                        if data.get("status") not in ("unknown", "error", None):
                            return data
            except Exception as e:
                print(f"[KEX Scraper] error {barcode}: {e}")
        # ไม่มี fallback — ถ้า scraper ไม่ได้ผล return unknown
        return {"barcode": barcode, "status": "unknown", "status_th": "ไม่พบข้อมูล", "events": []}
    elif carrier == "flash-express":
        # เลข TH ใช้ร่วมกันทั้ง SPX (Shopee Xpress) และ Flash → ลอง SPX open API ก่อน (เร็ว)
        spx = await fetch_spx(barcode)
        if spx:
            return spx
        # Flash (Shopee-managed) — scraper เดียวกับ KEX (headless เปิดหน้า Flash ผ่าน 5 Second Shield)
        flash_data = None
        if KEX_SCRAPER_URL:
            try:
                async with httpx.AsyncClient(timeout=75) as client:
                    r = await client.get(
                        f"{KEX_SCRAPER_URL}/track-flash/{barcode}",
                        headers={"x-api-key": KEX_SCRAPER_KEY},
                    )
                    if r.status_code == 200:
                        data = r.json()
                        # Flash มี event จริง → คืนเลย (พัสดุ Flash ปกติ)
                        if data.get("events") and data.get("status") not in ("error", "unknown", None):
                            return data
                        flash_data = data   # pending/ไม่มี event — เก็บไว้ก่อน ลอง SPX scraper ต่อ
            except Exception as e:
                print(f"[Flash Scraper] error {barcode}: {e}")
        # Flash ไม่มี event → อาจเป็นพัสดุ SPX 3PL (open API ไม่คืน แต่หน้าเว็บ SPX มี)
        # ลอง SPX scraper (headless เปิด spx.co.th/track ดัก fleet_order/tracking/search)
        if KEX_SCRAPER_URL:
            try:
                async with httpx.AsyncClient(timeout=90) as client:
                    r = await client.get(
                        f"{KEX_SCRAPER_URL}/track-spx/{barcode}",
                        headers={"x-api-key": KEX_SCRAPER_KEY},
                    )
                    if r.status_code == 200:
                        sdata = r.json()
                        if sdata.get("events"):
                            return sdata
            except Exception as e:
                print(f"[SPX Scraper] error {barcode}: {e}")
        # ทั้ง SPX และ Flash ไม่มี event → คืนผล Flash (pending) ถ้ามี ไม่งั้น placeholder
        if flash_data and flash_data.get("status") not in ("error", "unknown", None):
            return flash_data
        return {"barcode": barcode, "status": "shopee_managed",
                "status_th": "จัดส่งโดย Flash Express (Shopee) — ติดตามในแอป Shopee",
                "events": []}
    elif carrier != "thailand_post" and ETRACKINGS_API_KEY:
        return await fetch_etrackings(barcode, carrier)
    return (await fetch_tracking_batch([barcode]))[0]


async def _send_unpaid_reminder(sb, order: dict, stage: int, expire_hours: int):
    """แจ้งเตือนออเดอร์ค้างชำระแบบบันได (stage 1=~3ชม, 2=~24ชม, 3=~72ชม) + ลิงก์กลับไปจ่าย"""
    oid      = order.get("order_id")
    phone    = (order.get("account_phone") or order.get("phone") or "").strip()
    customer = order.get("customer") or "ลูกค้า"
    total    = float(order.get("total") or 0)
    link     = f"velacoldbrew.com/order-complete?order_id={oid}"
    if stage == 1:
        line_msg = (f"VeLA Cold Brew: ออเดอร์ #{oid} (฿{total:,.0f}) + ส่วนลดของคุณจองไว้ให้แล้วค่ะ 🐰\n"
                    f"ชำระได้เลยที่ 👉 {link}")
        sms_msg  = f"VeLA Cold Brew: ออเดอร์ #{oid} ฿{total:,.0f} + ส่วนลดจองไว้ให้แล้ว ชำระที่ {link}"
    elif stage == 2:
        line_msg = (f"VeLA Cold Brew: ออเดอร์ #{oid} ยังรอชำระอยู่นะคะ 💛\n"
                    f"สิทธิ์ส่วนลดจะหมดอายุเร็วๆ นี้ ชำระเลยที่ 👉 {link}")
        sms_msg  = f"VeLA Cold Brew: ออเดอร์ #{oid} ยังรอชำระ สิทธิ์ส่วนลดใกล้หมด ชำระที่ {link}"
    else:  # stage 3
        left = max(1, expire_hours - 72)
        line_msg = (f"VeLA Cold Brew: ออเดอร์ #{oid} อีกประมาณ {left} ชม. จะถูกยกเลิกอัตโนมัติค่ะ 🙏\n"
                    f"รีบชำระที่ 👉 {link} นะคะ")
        sms_msg  = f"VeLA Cold Brew: ออเดอร์ #{oid} อีก ~{left} ชม.จะถูกยกเลิก รีบชำระที่ {link}"
    await _notify_customer(sb, oid, phone, customer, line_msg, sms_msg, f"payment_reminder_{stage}")


def _archive_orders(sb, order_ids, reason: str) -> int:
    """เก็บออเดอร์ลงตาราง deleted_orders (ทั้งแถวเป็น jsonb) ก่อนลบจริง — กู้คืนได้ภายหลัง
    คืนจำนวนที่ archive สำเร็จ · ถ้าเก็บไม่ได้จะ raise ให้ caller ตัดสินใจ (ห้ามลบถ้าเก็บไม่ได้)"""
    ids = [i for i in (order_ids or []) if i]
    if not ids:
        return 0
    full = (sb.table("orders").select("*").in_("order_id", ids).execute().data) or []
    if not full:
        return 0
    rows = [{
        "order_id": o.get("order_id"),
        "phone":    o.get("phone") or o.get("account_phone"),
        "customer": o.get("customer"),
        "reason":   reason,
        "data":     o,
    } for o in full]
    sb.table("deleted_orders").insert(rows).execute()
    return len(rows)


async def run_cron():
    """เช็คเฉพาะพัสดุที่ is_done = false ทุก 3 ชั่วโมง เฉพาะช่วง 10:00-18:00"""

    print("[cron] เริ่มเช็คสถานะพัสดุที่ยังไม่เสร็จ...")
    sb = get_supabase()

    # ลบ order เว็บที่รอชำระเกินเวลา — ใช้ created_at ถ้ามี ไม่งั้น fallback ไป order_date
    # (บั๊กเดิม: order เก่า created_at เป็น NULL ตัวกรอง .lt(created_at) เลยไม่เจอ = ไม่ลบ)
    try:
        expire_hours = int(os.getenv("ORDER_EXPIRE_HOURS", "96"))   # 4 วัน (ปรับผ่าน env, เทศกาลยืดได้)
        now      = datetime.utcnow()
        date_cutoff = (now - timedelta(hours=expire_hours) - timedelta(days=1)).date()
        thai_hour = (now + timedelta(hours=7)).hour
        can_remind = 9 <= thai_hour <= 20   # ส่งแจ้งเตือนเฉพาะกลางวัน (กันรบกวนตอนดึก)

        pending = sb.table("orders") \
            .select("order_id,created_at,order_date,phone,customer,total,first_order_discount,reminder_stage,account_phone,line_user_id") \
            .eq("status", "รอชำระเงิน") \
            .eq("channel", "web") \
            .execute()

        expired_ids = []
        expired_phones = set()   # เบอร์ที่ต้องคืนสิทธิ์ลูกค้าใหม่ 50%
        for r in (pending.data or []):
            ca = r.get("created_at"); od = r.get("order_date")
            age_hours = None
            if ca:
                try:
                    cadt = datetime.fromisoformat(str(ca).replace("Z", "+00:00")).replace(tzinfo=None)
                    age_hours = (now - cadt).total_seconds() / 3600.0
                except Exception:
                    age_hours = None

            # หมดเวลา → เก็บไว้ลบ
            old = age_hours >= expire_hours if age_hours is not None else False
            if old is False and age_hours is None and od:
                try:
                    old = datetime.strptime(str(od)[:10], "%Y-%m-%d").date() <= date_cutoff
                except Exception:
                    old = False
            if old:
                expired_ids.append(r["order_id"])
                if r.get("first_order_discount"):
                    ph = (r.get("account_phone") or r.get("phone") or "").strip()
                    if ph:
                        expired_phones.add(ph)
                continue

            # ยังไม่หมดเวลา → แจ้งเตือนแบบบันได (3 → 24 → 72 ชม.) เฉพาะกลางวัน
            if age_hours is None or not can_remind:
                continue
            stage = int(r.get("reminder_stage") or 0)
            target = stage
            if   age_hours >= 72 and stage < 3: target = 3
            elif age_hours >= 24 and stage < 2: target = 2
            elif age_hours >= 3  and stage < 1: target = 1
            if target != stage:
                try:
                    await _send_unpaid_reminder(sb, r, target, expire_hours)
                    sb.table("orders").update({"reminder_stage": target}).eq("order_id", r["order_id"]).execute()
                    print(f"[cron] แจ้งเตือนค้างชำระ #{r['order_id']} ระดับ {target} (อายุ {age_hours:.0f} ชม.)")
                except Exception as e:
                    print(f"[cron] reminder error {r['order_id']}: {e}")

        if expired_ids:
            # archive ก่อนลบ — ถ้าเก็บไม่ได้ ข้ามการลบรอบนี้ (order จะ expire ใหม่รอบหน้าแล้วลองอีก) กันข้อมูลหาย
            try:
                n_arch = _archive_orders(sb, expired_ids, reason="expired_unpaid")
                print(f"[cron] archive ออเดอร์หมดเวลา {n_arch} รายการ ก่อนลบ")
            except Exception as e:
                print(f"[cron] archive ก่อนลบ error — ข้ามการลบรอบนี้: {e}")
                expired_ids = []
        if expired_ids:
            # ลบลูก (accounting) ก่อนพ่อ (orders) — ไม่งั้น FK accounting_order_id_fkey บล็อก
            try:
                sb.table("accounting").delete().in_("order_id", expired_ids).execute()
            except Exception as e:
                print(f"[cron] ลบ accounting ค้างชำระ error: {e}")
            try:
                sb.table("shipping").delete().in_("order_id", expired_ids).execute()
            except Exception as e:
                print(f"[cron] ลบ shipping ค้างชำระ error: {e}")
            sb.table("orders").delete().in_("order_id", expired_ids).execute()
            print(f"[cron] ลบ order ค้างชำระหมดเวลา {len(expired_ids)} รายการ: {expired_ids} (เก็บไว้ที่ deleted_orders กู้คืนได้)")
            # คืนสิทธิ์ลูกค้าใหม่ 50% ให้เบอร์ที่ออเดอร์ถูกลบ — กลับมาสั่งใหม่ยังได้ส่วนลดเหมือนเดิม
            # (ปลอดภัย: _is_first_order_eligible ยังเช็ค 'ไม่เคยมีออเดอร์เว็บ' อีกชั้น กันคนเคยจ่ายจริง)
            for ph in expired_phones:
                try:
                    sb.table("customers").update({"first_order_used": False}).eq("phone", ph).execute()
                    print(f"[cron] คืนสิทธิ์ลูกค้าใหม่ 50% → ...{ph[-4:]}")
                except Exception as e:
                    print(f"[cron] คืนสิทธิ์ error {ph}: {e}")
        else:
            print(f"[cron] ไม่มี order ค้างชำระหมดเวลา (รอชำระ web ทั้งหมด {len(pending.data or [])} รายการ)")
    except Exception as e:
        print(f"[cron] expire error: {e}")

    rows = sb.table("shipments").select("barcode").eq("is_done", False).execute()
    barcodes = [r["barcode"] for r in (rows.data or []) if r.get("barcode") and str(r["barcode"]).strip()]
    print(f"[cron] พบ {len(barcodes)} รายการที่ต้องเช็ค")

    # แยก barcode ตามขนส่ง
    thaipost_barcodes = [b for b in barcodes if detect_carrier(b) == "thailand_post"]
    kex_barcodes      = [b for b in barcodes if detect_carrier(b) == "kex-express"]
    flash_barcodes    = [b for b in barcodes if detect_carrier(b) == "flash-express"]
    other_barcodes    = [b for b in barcodes if detect_carrier(b) not in ("thailand_post", "kex-express", "flash-express")]
    etracking_barcodes = other_barcodes
    print(f"[cron] ไปรษณีย์ไทย: {len(thaipost_barcodes)}, KEX: {len(kex_barcodes)}, Flash: {len(flash_barcodes)}, eTrackings: {len(etracking_barcodes)}")

    # เช็ค eTrackings เฉพาะหลัง 13:00 น. (ประหยัด credit)
    thai_hour = (datetime.utcnow().hour + 7) % 24
    if thai_hour < 13:
        print(f"[cron] ข้าม eTrackings — เวลา {thai_hour}:xx น. ยังไม่ถึงบ่ายโมง")
        etracking_barcodes = []
    # KEX ใช้ scraper ฟรี เช็คได้ตลอดเวลา

    # เช็คเฉพาะเลขที่ไม่เกิน 7 วัน (KEX + Flash ใช้ scraper ฟรี, eTrackings เสีย credit)
    if kex_barcodes or flash_barcodes or etracking_barcodes:
        cutoff_7d = (datetime.utcnow() - timedelta(days=7)).isoformat()
        try:
            all_third_party = kex_barcodes + flash_barcodes + etracking_barcodes
            new_rows = sb.table("shipments") \
                .select("barcode") \
                .in_("barcode", all_third_party) \
                .gte("created_at", cutoff_7d) \
                .execute()
            filtered = {r["barcode"] for r in (new_rows.data or [])}
            kex_barcodes       = [b for b in kex_barcodes if b in filtered]
            flash_barcodes     = [b for b in flash_barcodes if b in filtered]
            etracking_barcodes = [b for b in etracking_barcodes if b in filtered]
            print(f"[cron] หลังกรอง 7 วัน: KEX {len(kex_barcodes)}, Flash {len(flash_barcodes)}, eTrackings {len(etracking_barcodes)} รายการ")
        except Exception as e:
            print(f"[cron] filter error: {e}")

    # ดึง status เก่าทั้งหมดก่อน
    old_rows = sb.table("shipments").select("barcode,status").in_("barcode", barcodes).execute()
    old_status_map = {r["barcode"]: r["status"] for r in (old_rows.data or [])}

    all_results = []

    # เช็ค KEX ผ่าน Fly.io scraper — แบ่งทีละ 5 เลข ป้องกัน timeout
    batch_size = 5
    for i in range(0, len(kex_barcodes), batch_size):
        batch = kex_barcodes[i:i+batch_size]
        if not KEX_SCRAPER_URL:
            break
        try:
            async with httpx.AsyncClient(timeout=200) as client:
                r = await client.post(
                    f"{KEX_SCRAPER_URL}/track/bulk",
                    headers={"x-api-key": KEX_SCRAPER_KEY},
                    json={"barcodes": batch},
                )
                if r.status_code == 200:
                    bulk_data = r.json().get("results", {})
                    for b in batch:
                        res = bulk_data.get(b, {"status": "unknown", "status_th": "ไม่พบข้อมูล", "events": []})
                        all_results.append({
                            "barcode":      b,
                            "status":       res.get("status", "unknown"),
                            "status_th":    res.get("status_th", ""),
                            "latest_event": {"location": res.get("latest_location", ""), "datetime": (res.get("events") or [{}])[-1].get("datetime", "")},
                            "events":       res.get("events", []),
                        })
                        print(f"[cron] KEX {b} → {res.get('status')}")
                else:
                    print(f"[KEX Scraper] bulk error: HTTP {r.status_code}")
        except Exception as e:
            print(f"[KEX Scraper] bulk error batch {i}: {e}")

    # แยก SPX ออกจาก Flash ก่อน — เลข TH ใช้ร่วมกันทั้ง SPX (Shopee Xpress) และ Flash
    # ลอง SPX open endpoint ทีละเลข (ฟรี เร็ว) ถ้าใช่ SPX เก็บผลเลย ที่เหลือค่อยส่ง Flash scraper
    if flash_barcodes:
        still_flash = []
        for b in flash_barcodes:
            spx = await fetch_spx(b)
            if spx:
                all_results.append({
                    "barcode":      b,
                    "status":       spx.get("status", "unknown"),
                    "status_th":    spx.get("status_th", ""),
                    "latest_event": spx.get("latest_event") or {},
                    "events":       spx.get("events", []),
                })
                print(f"[cron] SPX {b} → {spx.get('status')}")
            else:
                still_flash.append(b)
        flash_barcodes = still_flash

    # เช็ค Flash ผ่าน scraper เดียวกัน (headless เปิดหน้า Flash ผ่าน 5 Second Shield) — ฟรี เช็คได้ตลอด
    for i in range(0, len(flash_barcodes), batch_size):
        batch = flash_barcodes[i:i+batch_size]
        if not KEX_SCRAPER_URL:
            break
        try:
            async with httpx.AsyncClient(timeout=200) as client:
                r = await client.post(
                    f"{KEX_SCRAPER_URL}/track-flash/bulk",
                    headers={"x-api-key": KEX_SCRAPER_KEY},
                    json={"pnos": batch},
                )
                if r.status_code == 200:
                    bulk_data = r.json().get("results", {})
                    for b in batch:
                        res = bulk_data.get(b, {"status": "unknown", "status_th": "ไม่พบข้อมูล", "events": []})
                        all_results.append({
                            "barcode":      b,
                            "status":       res.get("status", "unknown"),
                            "status_th":    res.get("status_th", ""),
                            "latest_event": {"location": res.get("latest_location", ""), "datetime": (res.get("events") or [{}])[-1].get("datetime", "")},
                            "events":       res.get("events", []),
                        })
                        print(f"[cron] Flash {b} → {res.get('status')}")
                else:
                    print(f"[Flash Scraper] bulk error: HTTP {r.status_code}")
                    for b in batch:   # scraper ล่ม → คงเลขไว้เป็น pending (ไม่ทิ้ง) ให้ SPX fallback ลองต่อ + ไม่ทับข้อมูลเดิม
                        all_results.append({"barcode": b, "status": "pending", "status_th": "รอข้อมูล", "latest_event": {}, "events": []})
        except Exception as e:
            print(f"[Flash Scraper] bulk error batch {i}: {e}")
            for b in batch:
                all_results.append({"barcode": b, "status": "pending", "status_th": "รอข้อมูล", "latest_event": {}, "events": []})

    # เช็ค J&T/อื่นๆ ผ่าน eTrackings
    for b in etracking_barcodes:
        try:
            res = await fetch_etrackings(b, detect_carrier(b))
            all_results.append({
                "barcode":      b,
                "status":       res.get("status", "unknown"),
                "status_th":    res.get("status_th", ""),
                "latest_event": {"location": res.get("latest_location", ""), "datetime": (res.get("events") or [{}])[0].get("datetime", "")},
                "events":       res.get("events", []),
            })
            print(f"[cron] eTrackings {b} → {res.get('status')}")
        except Exception as e:
            print(f"[cron] eTrackings error {b}: {e}")

    # เช็ค Thailand Post แบบ batch ทีละ 20 เลข
    batch_size = 20
    for i in range(0, len(thaipost_barcodes), batch_size):
        batch = thaipost_barcodes[i:i+batch_size]
        # batch ถูก set ใน new structure แล้ว
        try:
            results = await fetch_tracking_batch(batch)
        except Exception as e:
            print(f"[cron] batch ERROR: {e} — รอ 3 นาทีแล้วลองใหม่...")
            await asyncio.sleep(180)
            try:
                results = await fetch_tracking_batch(batch)
                print(f"[cron] retry สำเร็จ")
            except Exception as e2:
                print(f"[cron] batch retry ERROR: {e2} — รอ 3 นาทีอีกครั้ง...")
                await asyncio.sleep(180)
                try:
                    results = await fetch_tracking_batch(batch)
                    print(f"[cron] retry ครั้งที่ 2 สำเร็จ")
                except Exception as e3:
                    print(f"[cron] หยุดเช็ค batch นี้: {e3}")
                    continue

        all_results.extend(results)

    # SPX 3PL fallback — พัสดุ TH ที่ยังค้าง pending/ไม่มี event (open API SPX ไม่เจอ + Flash ไม่มีข้อมูล)
    # ลองดึงจากหน้าเว็บ SPX ผ่าน scraper (headless ดัก fleet_order/tracking/search) — ครอบคลุมพัสดุ 3PL
    if KEX_SCRAPER_URL:
        _spx_retry = [str(r.get("barcode", "")).upper() for r in all_results
                      if str(r.get("barcode", "")).upper().startswith("TH")
                      and not r.get("events")
                      and r.get("status") in ("pending", "unknown", "shopee_managed", None)]
        if _spx_retry:
            print(f"[cron] SPX scraper fallback: {len(_spx_retry)} เลข → {', '.join(_spx_retry)}")
            try:
                async with httpx.AsyncClient(timeout=240) as client:
                    rr = await client.post(f"{KEX_SCRAPER_URL}/track-spx/bulk",
                                           headers={"x-api-key": KEX_SCRAPER_KEY},
                                           json={"tns": _spx_retry})
                if rr.status_code == 200:
                    sdata = rr.json().get("results", {})
                    for r in all_results:
                        b = str(r.get("barcode", "")).upper()
                        sres = sdata.get(b)
                        if sres and sres.get("events"):
                            r["status"]       = sres.get("status", r.get("status"))
                            r["status_th"]    = sres.get("status_th", r.get("status_th"))
                            _ev = sres.get("events") or []
                            r["latest_event"] = {"location": sres.get("latest_location", ""),
                                                 "datetime": (_ev[-1] if _ev else {}).get("datetime", "")}
                            r["events"]       = _ev
                            print(f"[cron] SPX-scraper {b} → {r['status']} ({len(_ev)} events)")
            except Exception as e:
                print(f"[cron] SPX scraper error: {e}")

    # process ทุก results รวมกัน (Thailand Post + eTrackings)
    for result in all_results:
        try:
            barcode    = result["barcode"]
            status     = result["status"]
            is_done    = status in DONE_STATUSES
            latest     = result.get("latest_event") or {}
            old_status = old_status_map.get(barcode, "pending")

            # ถ้า API ส่ง events ว่างมา (Thailand Post มีปัญหา) → ข้ามไปไม่ทับสถานะเดิม
            if not result.get("events") and status == "pending":
                print(f"[cron] {barcode} → ข้าม (API ไม่มีข้อมูล)")
                continue

            db_execute(sb.table("shipments").update({
                "status":          status,
                "status_th":       result["status_th"],
                "latest_location": latest.get("location"),
                "latest_datetime": latest.get("datetime"),
                "is_done":         is_done,
                "last_checked_at": datetime.utcnow().isoformat(),
            }).eq("barcode", barcode), label="cron.shipments_update")
            print(f"[cron] {barcode} → {status} {'✓ done' if is_done else ''}")

            # เชื่อมสถานะกลับไปที่ orders — พัสดุถึง/ตีกลับแล้ว → อัปเดต order ให้ตรงกัน (link statuses)
            if is_done:
                try:
                    sr = sb.table("shipping").select("order_id").eq("tracking", barcode).execute()
                    if sr.data:
                        _oid_done = sr.data[0]["order_id"]
                        order_new_status = "ตีกลับ" if status == "returned" else "จัดส่งสำเร็จ"
                        sb.table("orders").update({"status": order_new_status}).eq("order_id", _oid_done).execute()
                        print(f"[cron] link → order {_oid_done} = {order_new_status}")
                        # ส่งถึงแล้ว → ให้แต้มทุกช่องทาง (idempotent) · ตีกลับ → หักแต้มคืนอัตโนมัติ
                        if status == "returned":
                            _reverse_points(sb, _oid_done, "พัสดุตีกลับ")
                        else:
                            _award_points_delivered(sb, _oid_done)
                except Exception as e:
                    print(f"[cron] link order status error: {e}")
            # พัสดุเริ่มเคลื่อนไหว (ขนส่ง scan รับพัสดุจริง) → ออเดอร์ที่ยัง "เตรียมจัดส่ง" เลื่อนเป็น "จัดส่งแล้ว"
            elif status in ("accepted", "in_transit", "out_for_delivery"):
                try:
                    sr = sb.table("shipping").select("order_id").eq("tracking", barcode).execute()
                    if sr.data:
                        oid = sr.data[0]["order_id"]
                        cur = sb.table("orders").select("status").eq("order_id", oid).execute()
                        if cur.data and cur.data[0].get("status") == "เตรียมจัดส่ง":
                            sb.table("orders").update({"status": "จัดส่งแล้ว"}).eq("order_id", oid).execute()
                            print(f"[cron] link → order {oid} = จัดส่งแล้ว (พัสดุเคลื่อนไหว)")
                except Exception as e:
                    print(f"[cron] link ship→order status error: {e}")

            # แจ้ง admin ทันทีถ้าพัสดุมีปัญหา (เสียหาย/ตีกลับ/นำจ่ายไม่สำเร็จ) — ยิงเสมอ ไม่ผูกกับ template ลูกค้า
            # (เดิมบล็อกนี้ซ้อนอยู่ใต้ has_notify ซึ่ง problem/returned = None เลยไม่เคยแจ้งจริง)
            if status != old_status and status in ALERT_STATUSES and ADMIN_LINE_USER_ID:
                try:
                    _sr = sb.table("shipping").select("order_id").eq("tracking", barcode).execute()
                    _oid = _sr.data[0]["order_id"] if _sr.data else ""
                    _cname, _cphone = "", ""
                    if _oid:
                        _or = sb.table("orders").select("customer,phone").eq("order_id", _oid).execute()
                        if _or.data:
                            _cname  = _or.data[0].get("customer") or ""
                            _cphone = _or.data[0].get("phone") or ""
                    await send_line_notify(ADMIN_LINE_USER_ID,
                        "⚠️ พัสดุมีปัญหา — โปรดแจ้งลูกค้า\n"
                        f"ลูกค้า: {_cname}" + (f" ({_cphone})" if _cphone else "") +
                        (f"\nOrder: {_oid}" if _oid else "") +
                        f"\nเลขพัสดุ: {barcode}\n"
                        f"สถานะ: {result.get('status_th') or status}\n"
                        f"ติดตาม: velacoldbrew.com/track/{barcode}")
                    print(f"[ADMIN] แจ้ง admin (ปัญหา) → {barcode} {status}")
                except Exception as e:
                    print(f"[ADMIN] alert error {barcode}: {e}")

            # แจ้งเตือนถ้าสถานะเปลี่ยน
            # ถ้า old_status เป็น pending และ status ใหม่เป็น in_transit หรือสูงกว่า → ส่ง SMS accepted แทน
            sms_status = status
            if old_status in ("pending",) and status in ("in_transit", "out_for_delivery") and not SMS_TEMPLATES.get(status):
                sms_status = "accepted"
            # เลือก template ตาม channel
            line_msg = LINE_TEMPLATES.get(sms_status)
            sms_msg  = SMS_TEMPLATES.get(sms_status)
            has_notify = (line_msg or sms_msg)
            if status != old_status and has_notify:
                msg = line_msg or sms_msg
                ship_row = db_execute(sb.table("shipping").select("order_id").eq("tracking", barcode),
                                      label="cron.notify_ship")
                if ship_row.data:
                    order_id  = ship_row.data[0]["order_id"]
                    order_row = db_execute(sb.table("orders").select("phone,customer").eq("order_id", order_id),
                                           label="cron.notify_order")
                    if order_row.data:
                        phone    = order_row.data[0].get("phone", "")
                        customer = order_row.data[0].get("customer", "")
                        if phone:
                            # เช็ค notify_channel จาก customers table
                            notify       = "sms"
                            line_uid     = ""
                            try:
                                cust = sb.table("customers").select("notify_channel,line_user_id").eq("phone", phone).execute()
                                if cust.data:
                                    line_uid = cust.data[0].get("line_user_id") or ""
                                    # ลูกค้าที่ผูก LINE ไว้ → รับแจ้งเตือนทาง LINE เสมอ (เว้นตั้งค่าปิดชัดเจน)
                                    notify   = _resolve_notify_channel(cust.data[0].get("notify_channel"), line_uid)
                            except:
                                pass

                            final_msg = msg.replace("{barcode}", barcode)

                            if notify == "off":
                                print(f"[notify] ข้าม {customer} → ปิดแจ้งเตือน")
                            elif notify == "line" and line_uid:
                                # LINE ใช้ LINE_TEMPLATES (มีทั้ง accepted และ delivered)
                                if line_msg:
                                    final_line_msg = line_msg.replace("{barcode}", barcode)
                                    await send_line_notify(line_uid, final_line_msg, barcode=barcode, status=sms_status, customer=customer, phone=phone)
                                    print(f"[LINE] แจ้ง {customer} → {status}")
                                else:
                                    print(f"[LINE] ข้าม {customer} → ไม่มี LINE template สำหรับ {sms_status}")
                            else:
                                # SMS ใช้ SMS_TEMPLATES (เฉพาะ delivered)
                                if sms_msg:
                                    final_sms_msg = sms_msg.replace("{barcode}", barcode)
                                    await send_sms(phone, final_sms_msg, barcode=barcode, status=sms_status, customer=customer)
                                    print(f"[SMS] แจ้ง {customer} ({phone[-4:].zfill(4)}) → {status}")
                                else:
                                    print(f"[SMS] ข้าม {customer} → ไม่มี SMS template สำหรับ {sms_status}")

            if thaipost_barcodes and i + batch_size < len(thaipost_barcodes):
                await asyncio.sleep(1)

        except Exception as _pe:
            # พัสดุรายนี้สะดุด (เช่น Supabase หลุดหลัง retry) → ข้าม ไม่ให้ cron ล้มทั้งรอบ
            print(f"[cron] ข้ามพัสดุ {result.get('barcode','?')}: {_pe}")
            continue
    print("[cron] เสร็จแล้ว")


# ---- Scheduler ----
scheduler = AsyncIOScheduler()

RENDER_URL = os.getenv("RENDER_URL", "")

async def keep_alive():
    """Ping ตัวเองทุก 10 นาที ไม่ให้ Render sleep"""
    if not RENDER_URL:
        return
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            await client.get(f"{RENDER_URL}/health")
        print("[keep-alive] ping OK")
    except Exception as e:
        print(f"[keep-alive] ping failed: {e}")

@asynccontextmanager
async def lifespan(app: FastAPI):
    scheduler.add_job(run_cron,              "interval", hours=3,    id="tracking_cron")
    scheduler.add_job(keep_alive,            "interval", minutes=10, id="keep_alive")
    scheduler.add_job(recheck_pending_slips, "interval", minutes=2,  id="slip_recheck")
    scheduler.add_job(referral_confirm_cron, "interval", hours=24,   id="referral_confirm")
    scheduler.add_job(cleanup_old_slips,     "interval", hours=24,   id="slip_cleanup")
    scheduler.start()
    print("[scheduler] cron started — tracking ทุก 3 ชม., keep-alive ทุก 10 นาที, เช็คสลิปค้างธนาคาร ทุก 2 นาที")
    yield
    scheduler.shutdown()

app = FastAPI(title="VeLA Tracking API", version="2.0.0", lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "https://velacoldbrew.com",
        "https://www.velacoldbrew.com",
        "https://vela-web-sigma.vercel.app",
        "http://localhost:3000",
    ],
    allow_methods=["GET", "POST", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["*"],
)

# DooSlip — LINE slip bot (รวมจาก service dooslip เดิม) mount ที่ /dooslip
# webhook @dooslip ให้ชี้มาที่ https://vela-tracking.onrender.com/dooslip/webhook
try:
    from dooslip_router import router as dooslip_router
    app.include_router(dooslip_router, prefix="/dooslip")
except Exception as e:
    print(f"[dooslip] ไม่โหลด router: {e}")


# ---- Models ----
class AddShipmentsRequest(BaseModel):
    barcodes: list[str]

class BulkRequest(BaseModel):
    barcodes: list[str]


# ---- Endpoints ----

# ── กัน Supabase Gateway Timeout (HTTP 504) / statement timeout (57014) ──
# PostgREST คืน 504 เป็นครั้งคราวเวลา pooler/edge ช้า — retry สั้นๆ ก่อนยอมแพ้
# ถ้ายังไม่ผ่านคืน 503 (Service Unavailable) พร้อมข้อความ ไม่ปล่อยเป็น 500 ดิบ
_TIMEOUT_HINTS = ("gateway timeout", "timeout", "57014", "canceling statement", "504",
                  # การเชื่อมต่อ Supabase หลุดกลางคัน (HTTP/2) — transient ลองใหม่ได้ (query ทั้งหมด idempotent)
                  "connectionterminated", "remoteprotocolerror", "server disconnected",
                  "connection reset", "connection aborted", "peer closed", "connecterror")

def _is_timeout_err(e: Exception) -> bool:
    s = str(getattr(e, "message", "") or e).lower()
    code = str(getattr(e, "code", "") or "")
    return code == "57014" or any(h in s for h in _TIMEOUT_HINTS)

def db_execute(builder, *, retries: int = 2, delay: float = 0.6, label: str = "query"):
    """execute() พร้อม retry เฉพาะเคส timeout ของ Supabase
    - retries=2 → ยิงรวม 3 ครั้ง
    - ถ้า timeout ทุกครั้ง → HTTPException 503 (ไม่ใช่ 500) ให้ client รู้ว่า 'ลองใหม่ได้'"""
    last = None
    for attempt in range(retries + 1):
        try:
            return builder.execute()
        except Exception as e:
            last = e
            if not _is_timeout_err(e):
                raise
            print(f"[db_execute] {label} timeout (attempt {attempt+1}/{retries+1}): {e}")
            if attempt < retries:
                time.sleep(delay)
    raise HTTPException(
        status_code=503,
        detail="ฐานข้อมูลตอบช้าชั่วคราว (Supabase gateway timeout) กรุณาลองใหม่อีกครั้ง",
    )


@app.get("/health")
async def health():
    return {"status": "ok", "service": "VeLA Tracking API v2"}


@app.get("/products")
async def get_products(show_all: bool = False):
    """ดึงสินค้า พร้อมราคาหลังลด
    - ปกติ (หน้าเว็บลูกค้า): เฉพาะ active=True (สินค้าหมดก็ยังส่งมาด้วย เพื่อโชว์ว่า 'หมด')
    - show_all=1 (หน้า admin): ส่งทุกตัวรวมที่ปิดขายแล้ว เพื่อให้กดเปิดกลับได้"""
    sb = get_supabase()
    q = sb.table("products").select("*")
    if not show_all:
        q = q.eq("active", True)
    res = db_execute(q.order("sort_order"), label="get_products")
    products = []
    for p in (res.data or []):
        price      = int(p.get("price") or 0)
        disc_pct   = int(p.get("discount_pct") or 0)
        disc_price = round(price * (1 - disc_pct / 100))
        _instock   = p.get("in_stock")
        products.append({
            **p,
            "price":          price,
            "price_original": price,
            "price_discounted": disc_price,
            "discount_pct":   disc_pct,
            "discount_amount": price - disc_price,
            "in_stock":       True if _instock is None else bool(_instock),   # ไม่มีค่า = ถือว่ามีของ
        })
    return {"products": products}


# ── โปรลูกค้าใหม่: ลด 50% ของบิล เพดาน ฿130 (ออเดอร์แรกในระบบเว็บ ผูกกับเบอร์) ──
# config ผ่าน env — ปิด/เปิดโปรได้โดยไม่ต้องแก้โค้ด
def _promo_first_order_enabled() -> bool:
    return os.getenv("PROMO_FIRST_ORDER_50", "1").strip().lower() in ("1", "true", "yes", "on")

FIRST_ORDER_PCT = float(os.getenv("FIRST_ORDER_DISCOUNT_PCT", "50")) / 100.0   # 0.5
FIRST_ORDER_CAP = float(os.getenv("FIRST_ORDER_DISCOUNT_CAP", "130"))          # เพดานบาท

def _is_first_order_eligible(sb, phone: str) -> bool:
    """มีสิทธิ์ = (1) ยังไม่เคยกดใช้ส่วนลด และ (2) ยังไม่เคยมีออเดอร์ในระบบเว็บ (Shopee ไม่นับ)
    ต้องเช็คทั้งสองอย่างเสมอ — กัน guest/คนเคยสั่งแล้วมารับสิทธิ์ซ้ำ"""
    phone = (phone or "").strip()
    if not phone:
        return False
    cust = sb.table("customers").select("first_order_used").eq("phone", phone).execute()
    if cust.data and cust.data[0].get("first_order_used"):
        return False  # เคยใช้สิทธิ์ไปแล้ว
    orders = sb.table("orders").select("order_id").eq("phone", phone).eq("channel", "web").limit(1).execute()
    return len(orders.data or []) == 0  # ต้องไม่เคยมีออเดอร์เว็บมาก่อน

def _first_order_discount(subtotal: float) -> int:
    """ยอดส่วนลดจริง (บาท) = min(subtotal*50%, เพดาน) — สูตรเดียวกับฝั่ง frontend (promo.ts)"""
    if subtotal <= 0:
        return 0
    return int(min(round(subtotal * FIRST_ORDER_PCT), FIRST_ORDER_CAP))


# ── ส่วนลดลูกค้า VIP (ตั้ง % ต่อคนในหน้าจัดการลูกค้า) — ไม่มีเพดาน ──
def _vip_discount(subtotal: float, pct) -> int:
    """ยอดส่วนลด VIP (บาท) = subtotal * pct% เต็ม (ไม่มีเพดาน) — สูตรเดียวกับ frontend (promo.ts)"""
    try:
        pct = int(pct or 0)
    except (TypeError, ValueError):
        pct = 0
    if subtotal <= 0 or pct <= 0:
        return 0
    return int(round(subtotal * pct / 100.0))

def _get_vip_pct(sb, phone: str = "", line_user_id: str = "") -> int:
    """ดึง vip_discount_pct ของลูกค้า — หาจาก line_user_id ก่อน แล้วค่อยเบอร์ (คนสั่ง/login)"""
    try:
        if line_user_id:
            c = sb.table("customers").select("vip_discount_pct").eq("line_user_id", line_user_id).execute()
            if c.data and c.data[0].get("vip_discount_pct"):
                return int(c.data[0]["vip_discount_pct"])
        phone = (phone or "").strip()
        if phone:
            c = sb.table("customers").select("vip_discount_pct").eq("phone", phone).execute()
            if c.data and c.data[0].get("vip_discount_pct"):
                return int(c.data[0]["vip_discount_pct"])
    except Exception as e:
        print(f"[vip] get pct error: {e}")
    return 0


@app.get("/products/check-first-order")
async def check_first_order(phone: str, line_user_id: str = ""):
    """เช็คสิทธิ์ส่วนลดของลูกค้าเบอร์นี้: โปรลูกค้าใหม่ 50% (ครั้งแรก) + ส่วนลด VIP (ถ้ามี)
    ส่ง line_user_id มาด้วยเพื่อให้ VIP ที่ผูกกับ LINE โชว์บนหน้า checkout ตรงกับตอนคิดเงินจริง"""
    sb = get_supabase()
    vip_pct  = _get_vip_pct(sb, phone, line_user_id)
    eligible = _is_first_order_eligible(sb, phone) if _promo_first_order_enabled() else False
    return {
        "eligible":         eligible,
        "discount_pct":     int(FIRST_ORDER_PCT * 100) if eligible else 0,
        "vip_discount_pct": vip_pct,
        "cap":              int(FIRST_ORDER_CAP),
    }


# ── ที่อยู่จัดส่งของลูกค้า (ผ่าน backend + service key — ปิด anon เข้า addresses ตรงได้) ──
class AddressBody(BaseModel):
    phone:        str
    name:         Optional[str] = None
    full_address: Optional[str] = None
    subdistrict:  Optional[str] = None
    district:     Optional[str] = None
    province:     Optional[str] = None
    zip:          Optional[str] = None
    is_default:   bool = False
    customer_id:  Optional[int] = None

class AddressUpdateBody(BaseModel):
    phone:        str            # ใช้ scope การ unset default + ยืนยันความเป็นเจ้าของ
    name:         Optional[str] = None
    full_address: Optional[str] = None
    subdistrict:  Optional[str] = None
    district:     Optional[str] = None
    province:     Optional[str] = None
    zip:          Optional[str] = None
    is_default:   Optional[bool] = None

@app.get("/addresses")
async def list_addresses(phone: str, x_auth_token: str = Header(default="")):
    ph = (phone or "").strip()
    if not ph:
        return {"addresses": []}
    _check_customer(x_auth_token, phone=ph)
    sb = get_supabase()
    res = sb.table("addresses").select("*").eq("phone", ph) \
        .order("is_default", desc=True).order("id", desc=True).execute()
    return {"addresses": res.data or []}

@app.post("/addresses")
async def add_address(body: AddressBody, x_auth_token: str = Header(default="")):
    ph = (body.phone or "").strip()
    if len(ph) < 9:
        raise HTTPException(status_code=400, detail="เบอร์โทรไม่ถูกต้อง")
    _check_customer(x_auth_token, phone=ph)
    sb = get_supabase()
    cnt = sb.table("addresses").select("id").eq("phone", ph).execute()
    if len(cnt.data or []) >= 3:
        raise HTTPException(status_code=400, detail="เก็บที่อยู่ได้สูงสุด 3 รายการ")
    if body.is_default:
        sb.table("addresses").update({"is_default": False}).eq("phone", ph).execute()
    row = {k: v for k, v in {
        "phone": ph, "name": body.name, "full_address": body.full_address,
        "subdistrict": body.subdistrict, "district": body.district,
        "province": body.province, "zip": body.zip,
        "is_default": body.is_default, "customer_id": body.customer_id,
    }.items() if v is not None}
    ins = sb.table("addresses").insert(row).execute()
    return {"success": True, "address": ins.data[0] if ins.data else None}

@app.patch("/addresses/{addr_id}")
async def update_address(addr_id: int, body: AddressUpdateBody, x_auth_token: str = Header(default="")):
    ph = (body.phone or "").strip()
    _check_customer(x_auth_token, phone=ph)
    sb = get_supabase()
    # ยืนยันว่าที่อยู่นี้เป็นของเบอร์นี้จริง (กันแก้ของคนอื่นด้วยการเดา id)
    own = sb.table("addresses").select("id").eq("id", addr_id).eq("phone", ph).execute()
    if not own.data:
        raise HTTPException(status_code=404, detail="ไม่พบที่อยู่")
    if body.is_default:
        sb.table("addresses").update({"is_default": False}).eq("phone", ph).execute()
    upd = {k: v for k, v in body.model_dump().items() if k != "phone" and v is not None}
    if upd:
        sb.table("addresses").update(upd).eq("id", addr_id).execute()
    return {"success": True}

@app.delete("/addresses/{addr_id}")
async def delete_address(addr_id: int, phone: str, x_auth_token: str = Header(default="")):
    ph = (phone or "").strip()
    _check_customer(x_auth_token, phone=ph)
    sb = get_supabase()
    own = sb.table("addresses").select("id").eq("id", addr_id).eq("phone", ph).execute()
    if not own.data:
        raise HTTPException(status_code=404, detail="ไม่พบที่อยู่")
    sb.table("addresses").delete().eq("id", addr_id).execute()
    return {"success": True}


# ============================================================
#  Customer session token — พิสูจน์ว่าคนเรียกเป็นเจ้าของ phone/line จริง
#  ออกตอน login (OTP/LINE) แล้ว endpoint ข้อมูลส่วนตัวเช็ค token + เจ้าของต้องตรง
#  ENFORCE_CUSTOMER_TOKEN=0 (default) = โหมด grace ยังไม่บังคับ (rollout ปลอดภัย)
#  ตั้ง =1 บน Render เมื่อพร้อมบังคับ (ลูกค้าเก่าต้อง login ใหม่ 1 ครั้ง)
# ============================================================
import hmac as _hmac2, hashlib as _hashlib2, base64 as _base64_2
_CUSTOMER_SECRET = (os.getenv("CUSTOMER_SECRET") or os.getenv("ADMIN_SECRET") or os.getenv("ADMIN_API_KEY") or "").encode()
CUSTOMER_TOKEN_TTL = int(os.getenv("CUSTOMER_TOKEN_TTL", str(45 * 24 * 3600)))   # 45 วัน
ENFORCE_CUSTOMER_TOKEN = os.getenv("ENFORCE_CUSTOMER_TOKEN", "0") == "1"

def _norm_phone(p: str) -> str:
    return (p or "").replace("-", "").replace(" ", "").strip()

def _make_customer_token(phone: str = "", line_user_id: str = "", exp: int = 0) -> str:
    exp = exp or (int(time.time()) + CUSTOMER_TOKEN_TTL)
    ph = _norm_phone(phone); lid = (line_user_id or "").strip()
    sig = _base64_2.urlsafe_b64encode(
        _hmac2.new(_CUSTOMER_SECRET, f"c1.{ph}.{lid}.{exp}".encode(), _hashlib2.sha256).digest()
    ).decode().rstrip("=")
    return f"c1.{ph}.{lid}.{exp}.{sig}"

def _verify_customer_token(tok: str):
    if not tok or not _CUSTOMER_SECRET:
        return None
    parts = tok.split(".")
    if len(parts) != 5 or parts[0] != "c1":
        return None
    try:
        exp = int(parts[3])
    except ValueError:
        return None
    if exp < int(time.time()):
        return None
    if not _hmac2.compare_digest(tok, _make_customer_token(parts[1], parts[2], exp)):
        return None
    return {"phone": parts[1], "line_user_id": parts[2]}

def _check_customer(token: str, phone: str = None, line_user_id: str = None):
    """เช็คว่าลูกค้าที่เรียกเป็นเจ้าของข้อมูลจริง (grace mode = ไม่บังคับจนกว่าจะ ENFORCE)"""
    if not ENFORCE_CUSTOMER_TOKEN:
        return
    ctx = _verify_customer_token(token)
    if not ctx:
        raise HTTPException(status_code=401, detail="กรุณาเข้าสู่ระบบใหม่")
    if phone and (ctx.get("phone") or "") != _norm_phone(phone):
        raise HTTPException(status_code=403, detail="ไม่มีสิทธิ์เข้าถึงข้อมูลนี้")
    if line_user_id and (ctx.get("line_user_id") or "") != line_user_id.strip():
        raise HTTPException(status_code=403, detail="ไม่มีสิทธิ์เข้าถึงข้อมูลนี้")


# ============================================================
#  Customer self-service reads / profile
#  ยิงผ่าน backend + service key + customer token (แทน anon key ตรง)
# ============================================================

_MY_ORDER_FIELDS = ("order_id,order_date,ship_date,customer,phone,sku,qty,total,status,"
                    "province,zip,full_address,note,channel,slip_url,slip_status,paid_at,created_at")

def _join_tracking(sb, orders):
    """เติมเลขพัสดุ/ขนส่งจากตาราง shipping ให้ลิสต์ออเดอร์ (in-place)
    รองรับ 1 ออเดอร์มีหลายแทรก: tracking/carrier = เลขแรก (backward compat) + trackings[] = ทุกเลข"""
    oids = [o["order_id"] for o in orders if o.get("order_id")]
    tmap = {}   # order_id → [{tracking, carrier}, ...]
    if oids:
        try:
            sh = sb.table("shipping").select("order_id,tracking,carrier,ship_date").in_("order_id", oids).execute()
            for row in (sh.data or []):
                oid = row.get("order_id")
                trk = (row.get("tracking") or "").strip()
                if not oid or not trk:
                    continue
                lst = tmap.setdefault(oid, [])
                if not any(x["tracking"] == trk for x in lst):   # กันซ้ำ
                    lst.append({"tracking": trk, "carrier": row.get("carrier"), "ship_date": row.get("ship_date")})
        except Exception as e:
            print(f"[orders] shipping join error: {e}")
    for o in orders:
        lst = tmap.get(o.get("order_id")) or []
        o["trackings"] = lst
        o["tracking"]  = lst[0]["tracking"] if lst else None   # เลขแรก (โค้ดเดิมที่ใช้ o.tracking ยังทำงาน)
        o["carrier"]   = lst[0]["carrier"]  if lst else None
    return orders

@app.get("/my/orders")
async def my_orders(phone: str, limit: int = 20, x_auth_token: str = Header(default="")):
    """ออเดอร์ของเบอร์นี้ (+ เลขพัสดุ) — หน้า account / ประวัติหลัง login"""
    ph = (phone or "").strip()
    if not ph:
        raise HTTPException(status_code=400, detail="ต้องระบุ phone")
    _check_customer(x_auth_token, phone=ph)
    sb = get_supabase()
    res = (sb.table("orders").select(_MY_ORDER_FIELDS)
           .eq("phone", ph).order("order_date", desc=True)
           .limit(min(int(limit or 20), 50)).execute())
    orders = res.data or []
    _join_tracking(sb, orders)
    return {"orders": orders, "count": len(orders)}


_POINT_KIND_LABEL = {
    "earn":    "ได้แต้มจากออเดอร์",
    "redeem":  "แลกของรางวัล",
    "reverse": "หักแต้มคืน (ตีกลับ/คืนเงิน)",
    "adjust":  "ปรับแต้มโดยร้าน",
    "bonus":   "โบนัสพิเศษ",
}
_POINT_CHANNEL_TH = {
    "web": "เว็บ", "shopee": "Shopee", "line": "LINE", "tiktok": "TikTok", "admin": "ร้าน",
}

@app.get("/my/points")
async def my_points(phone: str, limit: int = 100, x_auth_token: str = Header(default="")):
    """ประวัติแต้มของลูกค้า — รวมทุกช่องทางตามเบอร์ 9 หลักท้าย (เว็บ+Shopee+LINE)
    คืน: balance (ยอดคงเหลือ รวมทุก kind) + history (รายการล่าสุดก่อน: วันที่/ช่องทาง/ออเดอร์/+−)"""
    ph = (phone or "").strip()
    if not ph:
        raise HTTPException(status_code=400, detail="ต้องระบุ phone")
    _check_customer(x_auth_token, phone=ph)
    sb = get_supabase()
    p9 = re.sub(r"\D", "", ph)[-9:]
    if not p9:
        return {"phone9": "", "balance": 0.0, "count": 0, "history": []}
    rows = (sb.table("point_ledger")
            .select("order_id,channel,kind,points,ml_total,order_date,note,created_at")
            .eq("phone9", p9)
            .order("created_at", desc=True)
            .limit(min(int(limit or 100), 200)).execute()).data or []
    balance = round(sum(float(r.get("points") or 0) for r in rows), 1)
    history = []
    for r in rows:
        kind = r.get("kind") or "earn"
        oid  = r.get("order_id") or ""
        # ซ่อน prefix ภายใน (rev-/adj-) ไม่ให้ลูกค้าสับสน — โชว์เลขออเดอร์เฉพาะ earn/redeem
        ref  = "" if (oid.startswith("rev-") or oid.startswith("adj-")) else oid
        history.append({
            "date":       r.get("order_date") or (r.get("created_at") or "")[:10],
            "created_at": r.get("created_at"),
            "kind":       kind,
            "points":     round(float(r.get("points") or 0), 1),
            "channel":    r.get("channel") or "",
            "channel_th": _POINT_CHANNEL_TH.get((r.get("channel") or "").lower(), r.get("channel") or ""),
            "order_id":   ref,
            "label":      _POINT_KIND_LABEL.get(kind, "รายการแต้ม"),
            "note":       r.get("note") or "",
        })
    return {"phone9": p9, "balance": balance, "count": len(history), "history": history}


@app.delete("/my/order/{order_id}")
async def delete_my_order(order_id: str, phone: str = "", x_auth_token: str = Header(default="")):
    """ลูกค้าลบออเดอร์ 'ค้างชำระ' ของตัวเองได้ (เช่น สั่งซ้ำตอนระบบมีปัญหา)
    - ลบได้เฉพาะสถานะ 'รอชำระเงิน' เท่านั้น — ออเดอร์ที่ยืนยัน/ชำระแล้วลบไม่ได้
    - ต้องเป็นเจ้าของ (เบอร์ตรงกับออเดอร์ + customer token)
    - ถ้าออเดอร์ใช้สิทธิ์ลูกค้าใหม่ 50% → คืนสิทธิ์ให้กลับมาใช้ได้"""
    oid = (order_id or "").strip()
    ph  = _norm_phone(phone or "")
    if not oid:
        raise HTTPException(status_code=400, detail="ต้องระบุ order_id")
    _check_customer(x_auth_token, phone=ph if ph else None)
    sb = get_supabase()
    res = db_execute(sb.table("orders")
        .select("order_id,phone,account_phone,status,first_order_discount")
        .eq("order_id", oid).limit(1), label="del_my_order.read")
    if not res.data:
        raise HTTPException(status_code=404, detail="ไม่พบออเดอร์นี้")
    order = res.data[0]
    # เช็คเจ้าของ: เบอร์ผู้เรียกต้องตรงกับเบอร์ในออเดอร์ (ผู้รับ หรือ เบอร์บัญชีที่สั่ง)
    owner_phones = {_norm_phone(order.get("phone") or ""), _norm_phone(order.get("account_phone") or "")}
    owner_phones.discard("")
    if ph and owner_phones and ph not in owner_phones:
        raise HTTPException(status_code=403, detail="ไม่มีสิทธิ์ลบออเดอร์นี้")
    # ลบได้เฉพาะค้างชำระ — ยืนยัน/ชำระแล้วห้ามลบ
    status = (order.get("status") or "").strip()
    if status != "รอชำระเงิน":
        raise HTTPException(status_code=400,
            detail="ออเดอร์นี้ยืนยัน/ชำระแล้ว ลบไม่ได้ หากต้องการยกเลิกกรุณาติดต่อร้าน")
    # archive ก่อนลบ (best-effort) — เผื่อลูกค้าโอนทีหลัง จะได้กู้คืนได้ ไม่ต้องขุด log
    try:
        _archive_orders(sb, [oid], reason="customer_deleted")
    except Exception as e:
        print(f"[del-my-order] archive error (ยังลบต่อ): {e}")
    # ลบลูกก่อนพ่อ (กัน FK) — ค้างชำระปกติไม่มีอยู่แล้ว แต่ใส่ให้ครบ
    for tbl in ("accounting", "shipping"):
        try:
            db_execute(sb.table(tbl).delete().eq("order_id", oid), label=f"del_my_order.{tbl}")
        except Exception as e:
            print(f"[del-my-order] ลบ {tbl} error: {e}")
    db_execute(sb.table("orders").delete().eq("order_id", oid), label="del_my_order.orders")
    # คืนสิทธิ์ลูกค้าใหม่ 50% ถ้าออเดอร์นี้ใช้สิทธิ์ (กลับมาสั่งใหม่ยังได้ส่วนลด)
    if order.get("first_order_discount"):
        rp = (order.get("account_phone") or order.get("phone") or "").strip()
        if rp:
            try:
                db_execute(sb.table("customers").update({"first_order_used": False}).eq("phone", rp),
                           label="del_my_order.first_order")
            except Exception as e:
                print(f"[del-my-order] คืนสิทธิ์ error: {e}")
    print(f"[del-my-order] ลูกค้าลบออเดอร์ค้างชำระ {oid} (เบอร์ ...{ph[-4:] if ph else '?'})")
    return {"success": True, "deleted": oid}


# ============================================================
#  Referral / Affiliate (ชั้นเดียว) — เว็บเท่านั้น
#  หลักการ: ทุก hook ครอบ try/except ที่ caller — ระบบขาย/จ่ายเงินต้องไม่พังเพราะ referral
# ============================================================
REFERRAL_PCT           = float(os.getenv("REFERRAL_PCT", "0.10"))          # 10% ของยอดจ่ายจริง
REFERRAL_BONUS_FIRST5  = float(os.getenv("REFERRAL_BONUS_FIRST5", "30"))   # โบนัส 5 คนแรก /คน
REFERRAL_BONUS_COUNT   = int(os.getenv("REFERRAL_BONUS_COUNT", "5"))
REFERRAL_MIN_PAYOUT    = float(os.getenv("REFERRAL_MIN_PAYOUT", "300"))
REFERRAL_CONFIRM_DAYS  = int(os.getenv("REFERRAL_CONFIRM_DAYS", "7"))
REFERRAL_BINDING_DAYS  = int(os.getenv("REFERRAL_BINDING_DAYS", "365"))     # 12 เดือน
# invite-only phase: ปิดสมัครทั่วไป — แอดมินเพิ่มผู้แนะนำเองก่อน (เปิดเป็น "1" ทีหลังเมื่อระบบนิ่ง)
REFERRAL_PUBLIC_SIGNUP = os.getenv("REFERRAL_PUBLIC_SIGNUP", "0").strip().lower() in ("1", "true", "yes", "on")
_PAID_STATUSES = ("ชำระแล้ว", "เตรียมจัดส่ง", "จัดส่งแล้ว", "จัดส่งสำเร็จ")

def _norm_ref_code(code) -> str:
    """โค้ด referral: a-z0-9 ตัวเล็ก ยาว 6 — คืน '' ถ้าไม่ถูกรูปแบบ"""
    c = re.sub(r"[^a-z0-9]", "", str(code or "").strip().lower())
    return c[:6] if len(c) >= 4 else ""

def _phone9(p: str) -> str:
    """9 หลักท้าย ใช้เทียบว่าเป็นเบอร์เดียวกัน (กันผู้ซื้อ=ผู้แนะนำ)"""
    d = re.sub(r"\D", "", p or "")
    return d[-9:] if len(d) >= 9 else d

def _gen_ref_code(sb) -> str:
    """สุ่มโค้ด 6 ตัว unique (a-z0-9) — เลี่ยงตัวสับสน 0/o/1/l"""
    import random
    alphabet = "abcdefghjkmnpqrstuvwxyz23456789"
    for _ in range(20):
        code = "".join(random.choice(alphabet) for _ in range(6))
        try:
            ex = sb.table("customers").select("phone").eq("ref_code", code).limit(1).execute()
            if not ex.data:
                return code
        except Exception:
            return code
    return code

def _referrer_by_code(sb, code: str):
    """หา referrer (ที่เปิดใช้งาน) จาก ref_code — คืน dict หรือ None"""
    rc = _norm_ref_code(code)
    if not rc:
        return None
    try:
        r = sb.table("customers").select("phone,is_referrer,ref_code").eq("ref_code", rc).limit(1).execute()
        if r.data and r.data[0].get("is_referrer"):
            return r.data[0]
    except Exception as e:
        print(f"[referral] lookup code error: {e}")
    return None

async def _apply_referral_on_paid(sb, order_id: str):
    """[hook] ออเดอร์กลายเป็น 'ชำระแล้ว' → ผูกลูกค้า↔ผู้แนะนำ (ออเดอร์แรก) + บันทึกคอม 10%
    idempotent: earnings unique (order_id,kind) กันซ้ำ; binding unique customer_phone
    ปลอดภัย: error ใดๆ ไม่กระทบ flow จ่ายเงิน (caller ครอบ try/except อีกชั้น)"""
    res = db_execute(sb.table("orders")
        .select("order_id,phone,account_phone,ref_code,total,status,channel,created_at")
        .eq("order_id", order_id).limit(1), label="referral.read_order")
    if not res.data:
        return
    o = res.data[0]
    if (o.get("channel") or "web") != "web":
        return
    if (o.get("status") or "") not in _PAID_STATUSES:
        return
    cust_phone = _norm_phone(o.get("account_phone") or o.get("phone") or "")
    if not cust_phone:
        return
    now = datetime.utcnow()

    # หา binding เดิม (ลูกค้าคนนี้เคยผูกผู้แนะนำไว้แล้วภายใน 12 เดือน)
    b = db_execute(sb.table("referral_bindings")
        .select("referrer_phone,expires_at").eq("customer_phone", cust_phone).limit(1),
        label="referral.read_binding")
    binding = b.data[0] if b.data else None
    is_new_binding = False

    if not binding:
        # ยังไม่ผูก → ต้องมี ref_code บนออเดอร์นี้ถึงจะผูกได้
        ref = _referrer_by_code(sb, o.get("ref_code"))
        if not ref:
            return
        referrer_phone = _norm_phone(ref.get("phone") or "")
        if not referrer_phone:
            return
        # กันผู้ซื้อ = ผู้แนะนำ
        if _phone9(referrer_phone) == _phone9(cust_phone):
            print(f"[referral] {order_id} ข้าม — ผู้ซื้อ=ผู้แนะนำ")
            return
        # กันลูกค้าเก่า: ถ้าเคยมีออเดอร์เว็บ paid มาก่อนหน้านี้ (คนละ order) = ไม่นับเป็นลูกค้าแนะนำ
        prev = db_execute(sb.table("orders")
            .select("order_id").eq("phone", cust_phone).eq("channel", "web")
            .in_("status", list(_PAID_STATUSES)).neq("order_id", order_id).limit(1),
            label="referral.prev_paid")
        if prev.data:
            print(f"[referral] {order_id} ข้าม — ลูกค้าเก่า (เคยซื้อเว็บก่อนคลิกลิงก์)")
            return
        expires = now + timedelta(days=REFERRAL_BINDING_DAYS)
        try:
            db_execute(sb.table("referral_bindings").insert({
                "referrer_phone": referrer_phone,
                "customer_phone": cust_phone,
                "bound_at":       now.isoformat(),
                "expires_at":     expires.isoformat(),
            }), label="referral.bind")
            is_new_binding = True
            print(f"[referral] ผูกลูกค้าใหม่ ...{cust_phone[-4:]} → ผู้แนะนำ ...{referrer_phone[-4:]}")
        except Exception as e:
            # อาจชนกัน (race) — อ่านใหม่
            print(f"[referral] bind race/err: {e}")
            b2 = db_execute(sb.table("referral_bindings").select("referrer_phone,expires_at")
                .eq("customer_phone", cust_phone).limit(1), label="referral.rebind")
            binding = b2.data[0] if b2.data else None
            referrer_phone = _norm_phone((binding or {}).get("referrer_phone") or referrer_phone)
    else:
        referrer_phone = _norm_phone(binding.get("referrer_phone") or "")
        # หมดอายุผูกแล้ว → ไม่นับคอม
        try:
            exp = datetime.fromisoformat(str(binding.get("expires_at")).replace("Z", "+00:00")).replace(tzinfo=None)
            if now > exp:
                print(f"[referral] {order_id} ข้าม — binding หมดอายุ")
                return
        except Exception:
            pass

    if not referrer_phone or _phone9(referrer_phone) == _phone9(cust_phone):
        return

    base = round(float(o.get("total") or 0), 2)
    if base <= 0:
        return
    commission = round(base * REFERRAL_PCT, 2)

    # คอม 10% (dedupe ด้วย unique order_id+kind)
    try:
        db_execute(sb.table("referral_earnings").insert({
            "referrer_phone": referrer_phone, "customer_phone": cust_phone,
            "order_id": order_id, "base_amount": base, "commission": commission,
            "kind": "commission", "status": "pending",
        }), label="referral.earn")
        print(f"[referral] คอม ฿{commission:.2f} (order {order_id}) → ...{referrer_phone[-4:]}")
    except Exception as e:
        print(f"[referral] earn dup/err {order_id}: {e}")

    # โบนัส 5 คนแรก — เฉพาะตอนผูกลูกค้าใหม่ และผู้แนะนำยังมี binding ≤ 5 คน
    if is_new_binding and REFERRAL_BONUS_FIRST5 > 0:
        try:
            cnt = db_execute(sb.table("referral_bindings").select("id", count="exact")
                .eq("referrer_phone", referrer_phone), label="referral.bind_count")
            total_bound = cnt.count if getattr(cnt, "count", None) is not None else len(cnt.data or [])
            if total_bound <= REFERRAL_BONUS_COUNT:
                db_execute(sb.table("referral_earnings").insert({
                    "referrer_phone": referrer_phone, "customer_phone": cust_phone,
                    "order_id": order_id, "base_amount": 0, "commission": REFERRAL_BONUS_FIRST5,
                    "kind": "bonus_first5", "status": "pending",
                }), label="referral.bonus")
                print(f"[referral] โบนัสคนที่ {total_bound} +฿{REFERRAL_BONUS_FIRST5:.0f} → ...{referrer_phone[-4:]}")
        except Exception as e:
            print(f"[referral] bonus err: {e}")

async def _reverse_referral(sb, order_id: str):
    """[hook] ออเดอร์ยกเลิก/คืนเงิน → ล้างคอมของออเดอร์นั้น
    - แถวที่ยังไม่จ่าย (pending/confirmed) → set 'reversed' (ไม่ถูกจ่าย)
    - แถวที่จ่ายไปแล้ว (paid) → insert reversal ติดลบ (หักคืนงวดถัดไป)"""
    try:
        rows = db_execute(sb.table("referral_earnings")
            .select("id,referrer_phone,customer_phone,commission,kind,status")
            .eq("order_id", order_id), label="referral.rev_read").data or []
    except Exception as e:
        print(f"[referral] reverse read err {order_id}: {e}")
        return
    for r in rows:
        if r.get("kind") == "reversal":
            continue
        st = r.get("status")
        try:
            if st in ("pending", "confirmed"):
                db_execute(sb.table("referral_earnings").update({"status": "reversed"})
                    .eq("id", r["id"]), label="referral.rev_void")
            elif st == "paid":
                db_execute(sb.table("referral_earnings").insert({
                    "referrer_phone": r["referrer_phone"], "customer_phone": r["customer_phone"],
                    "order_id": f"{order_id}:rev:{r['kind']}", "base_amount": 0,
                    "commission": -abs(float(r.get("commission") or 0)),
                    "kind": "reversal", "status": "confirmed",
                }), label="referral.rev_neg")
        except Exception as e:
            print(f"[referral] reverse err {order_id}: {e}")
    print(f"[referral] reverse ออเดอร์ {order_id} เรียบร้อย")

async def referral_confirm_cron():
    """[cron รายวัน] คอม pending ที่ผ่าน 7 วันไม่มียกเลิก → confirmed"""
    try:
        sb = get_supabase()
        cutoff = (datetime.utcnow() - timedelta(days=REFERRAL_CONFIRM_DAYS)).isoformat()
        res = sb.table("referral_earnings").update({"status": "confirmed"}) \
            .eq("status", "pending").in_("kind", ["commission", "bonus_first5"]) \
            .lte("created_at", cutoff).execute()
        n = len(res.data or [])
        if n:
            print(f"[referral-cron] ยืนยันคอม {n} รายการ (ผ่าน {REFERRAL_CONFIRM_DAYS} วัน)")
    except Exception as e:
        print(f"[referral-cron] error: {e}")


# ล้างรูปสลิปเก่าใน Supabase Storage — กัน storage เต็ม (Storage ไม่ลบอัตโนมัติ)
SLIP_RETENTION_DAYS = int(os.getenv("SLIP_RETENTION_DAYS", "90"))
SLIP_CLEANUP_ENABLED = os.getenv("SLIP_CLEANUP_ENABLED", "1").strip().lower() in ("1", "true", "yes", "on")

def _slip_object_path(url: str) -> str:
    """ดึง path ของไฟล์ใน bucket 'slips' จาก public URL → เอาไปลบใน storage"""
    m = re.search(r"/(?:public/)?slips/(.+)$", str(url or ""))
    return m.group(1).split("?")[0] if m else ""

async def cleanup_old_slips():
    """[cron รายวัน] ลบไฟล์รูปสลิปใน Storage ของออเดอร์ที่จัดส่งสำเร็จแล้ว + เก่ากว่า N วัน
    เก็บแถวออเดอร์ไว้ ลบแค่ไฟล์รูป + เคลียร์ slip_url (กันลบซ้ำ) — payment proof เก็บได้ N วัน"""
    if not SLIP_CLEANUP_ENABLED:
        return
    try:
        sb = get_supabase()
        cutoff = (datetime.utcnow() - timedelta(days=SLIP_RETENTION_DAYS)).strftime("%Y-%m-%d")
        # เฉพาะออเดอร์ที่จบแล้ว (จัดส่งสำเร็จ) และเก่ากว่า cutoff — ยังมี slip_url อยู่
        rows = sb.table("orders").select("order_id,slip_url,order_date,paid_at") \
            .eq("status", "จัดส่งสำเร็จ").not_.is_("slip_url", "null") \
            .lte("order_date", cutoff).limit(500).execute().data or []
        paths, oids = [], []
        for r in rows:
            p = _slip_object_path(r.get("slip_url"))
            if p:
                paths.append(p); oids.append(r["order_id"])
        if not paths:
            return
        # ลบไฟล์ใน storage (ครั้งละไม่เกิน 100 กันช้า)
        removed = 0
        for i in range(0, len(paths), 100):
            batch = paths[i:i+100]
            try:
                sb.storage.from_("slips").remove(batch)
                removed += len(batch)
            except Exception as e:
                print(f"[slip-cleanup] remove batch error: {e}")
        # เคลียร์ slip_url ของออเดอร์ที่ลบรูปแล้ว (กันวนลบซ้ำ)
        for i in range(0, len(oids), 50):
            try:
                sb.table("orders").update({"slip_url": None}).in_("order_id", oids[i:i+50]).execute()
            except Exception as e:
                print(f"[slip-cleanup] clear url error: {e}")
        print(f"[slip-cleanup] ลบรูปสลิปเก่า {removed} ไฟล์ (จัดส่งสำเร็จ + เก่ากว่า {SLIP_RETENTION_DAYS} วัน)")
    except Exception as e:
        print(f"[slip-cleanup] error: {e}")
    # ล้างคลัง deleted_orders เก่ากว่า N วัน (เก็บ payment proof ไว้พอสมควรแล้วค่อยทิ้ง)
    try:
        sb = get_supabase()
        keep_days = int(os.getenv("DELETED_ORDER_RETENTION_DAYS", "90"))
        cutoff = (datetime.utcnow() - timedelta(days=keep_days)).isoformat()
        old = sb.table("deleted_orders").select("id").lt("deleted_at", cutoff).limit(1000).execute().data or []
        if old:
            ids = [r["id"] for r in old]
            for i in range(0, len(ids), 100):
                sb.table("deleted_orders").delete().in_("id", ids[i:i+100]).execute()
            print(f"[deleted-orders-purge] ลบคลังออเดอร์เก่า {len(ids)} รายการ (เก่ากว่า {keep_days} วัน)")
    except Exception as e:
        print(f"[deleted-orders-purge] error: {e}")


# ---- Referral endpoints (ลูกค้า) ----
class ReferralRegisterRequest(BaseModel):
    phone:        Optional[str] = None
    line_user_id: Optional[str] = None
    promptpay:    Optional[str] = None
    invite_code:  Optional[str] = None

def _norm_invite(code) -> str:
    """โค้ดเชิญ: a-z0-9 ตัวเล็ก ยาว 4-16"""
    c = re.sub(r"[^a-z0-9]", "", str(code or "").strip().lower())
    return c[:16] if 4 <= len(c) <= 16 else (c if len(c) >= 4 else "")

@app.post("/referral/register")
async def referral_register(body: ReferralRegisterRequest, x_auth_token: str = Header(default="")):
    """สมัครเป็นผู้แนะนำ — เปิดได้ 2 ทาง:
    - เฟสสาธารณะ (REFERRAL_PUBLIC_SIGNUP=1) → สมัครได้เลย
    - เฟส invite-only (default) → ต้องมีรหัสเชิญที่ยังไม่ถูกใช้ (โค้ดใช้ครั้งเดียว/คน)"""
    ph = _norm_phone(body.phone or "")
    _check_customer(x_auth_token, phone=ph if ph else None, line_user_id=body.line_user_id)
    if not ph and not body.line_user_id:
        raise HTTPException(status_code=400, detail="ต้องเข้าสู่ระบบก่อน")
    sb = get_supabase()
    # หา record ลูกค้า (จากเบอร์ หรือ line_user_id)
    cust = None
    if ph:
        r = db_execute(sb.table("customers").select("phone,ref_code,is_referrer,promptpay").eq("phone", ph).limit(1), label="ref.reg_read")
        cust = r.data[0] if r.data else None
    if not cust and body.line_user_id:
        r = db_execute(sb.table("customers").select("phone,ref_code,is_referrer,promptpay").eq("line_user_id", body.line_user_id).limit(1), label="ref.reg_read2")
        cust = r.data[0] if r.data else None
        if cust:
            ph = _norm_phone(cust.get("phone") or ph)
    if not ph:
        raise HTTPException(status_code=400, detail="ไม่พบเบอร์โทรในบัญชี กรุณาผูกเบอร์ก่อน")

    already = bool(cust and cust.get("is_referrer"))
    invite = None
    inv_code = ""
    # ถ้ายังไม่เปิดสาธารณะ และยังไม่เคยเป็นผู้แนะนำ → ต้องมีรหัสเชิญที่ยังไม่ถูกใช้
    if not REFERRAL_PUBLIC_SIGNUP and not already:
        inv_code = _norm_invite(body.invite_code)
        if not inv_code:
            raise HTTPException(status_code=403, detail="ต้องมีรหัสเชิญ — โปรแกรมนี้เปิดเฉพาะผู้ได้รับคำเชิญ")
        r = db_execute(sb.table("referral_invites").select("code,used_by").eq("code", inv_code).limit(1), label="ref.inv_read")
        invite = r.data[0] if r.data else None
        if not invite:
            raise HTTPException(status_code=400, detail="รหัสเชิญไม่ถูกต้อง")
        ub = _norm_phone(invite.get("used_by") or "")
        if ub and _phone9(ub) != _phone9(ph):
            raise HTTPException(status_code=400, detail="รหัสเชิญนี้ถูกใช้ไปแล้ว")

    code = _norm_ref_code((cust or {}).get("ref_code")) or _gen_ref_code(sb)
    payload = {"phone": ph, "is_referrer": True, "ref_code": code}
    pp = _norm_phone(body.promptpay or "")
    if pp:
        payload["promptpay"] = pp
    db_execute(sb.table("customers").upsert(payload, on_conflict="phone"), label="ref.reg_write")
    # มาร์คโค้ดเชิญว่าถูกใช้แล้ว (ครั้งเดียว)
    if invite is not None and not invite.get("used_by"):
        try:
            db_execute(sb.table("referral_invites").update({"used_by": ph, "used_at": datetime.utcnow().isoformat()})
                       .eq("code", inv_code), label="ref.inv_use")
        except Exception as e:
            print(f"[referral] mark invite error: {e}")
    return {"success": True, "ref_code": code,
            "link": f"https://velacoldbrew.com/?ref={code}"}

@app.get("/referral/invite/check")
async def referral_invite_check(code: str = ""):
    """เช็ครหัสเชิญว่าใช้ได้มั้ย (หน้า /referral เรียกก่อนโชว์ปุ่มสมัคร) — ไม่ต้อง auth"""
    if REFERRAL_PUBLIC_SIGNUP:
        return {"valid": True, "public": True}
    c = _norm_invite(code)
    if not c:
        return {"valid": False, "reason": "empty"}
    try:
        sb = get_supabase()
        r = sb.table("referral_invites").select("code,used_by").eq("code", c).limit(1).execute()
        inv = r.data[0] if r.data else None
        if not inv:
            return {"valid": False, "reason": "not_found"}
        if inv.get("used_by"):
            return {"valid": False, "reason": "used"}
        return {"valid": True}
    except Exception as e:
        print(f"[referral] invite check error: {e}")
        return {"valid": False, "reason": "error"}

class WaitlistRequest(BaseModel):
    name:         Optional[str] = None
    contact:      Optional[str] = None
    line_user_id: Optional[str] = None
    note:         Optional[str] = None

@app.post("/referral/waitlist")
async def referral_waitlist(body: WaitlistRequest):
    """เก็บคนสนใจร่วมโปรแกรม (waitlist) — ไม่ต้อง auth, กันพังเงียบ"""
    name = (body.name or "").strip()[:120]
    contact = (body.contact or "").strip()[:120]
    if not name and not contact:
        raise HTTPException(status_code=400, detail="กรุณากรอกชื่อหรือช่องทางติดต่อ")
    try:
        sb = get_supabase()
        sb.table("referral_waitlist").insert({
            "name": name, "contact": contact,
            "line_user_id": (body.line_user_id or "").strip() or None,
            "note": (body.note or "").strip()[:300] or None,
        }).execute()
    except Exception as e:
        print(f"[referral] waitlist error: {e}")
        raise HTTPException(status_code=500, detail="บันทึกไม่สำเร็จ ลองใหม่อีกครั้ง")
    return {"success": True}


@app.post("/referral/track")
async def referral_track(code: str = ""):
    """นับคลิกลิงก์ (เรียกจากหน้า landing เมื่อมี ?ref=) — ไม่ต้อง auth, กันพังเงียบ"""
    rc = _norm_ref_code(code)
    if not rc:
        return {"ok": False}
    try:
        sb = get_supabase()
        cur = sb.table("customers").select("phone,ref_clicks").eq("ref_code", rc).limit(1).execute()
        if cur.data:
            clicks = int(cur.data[0].get("ref_clicks") or 0) + 1
            sb.table("customers").update({"ref_clicks": clicks}).eq("ref_code", rc).execute()
    except Exception as e:
        print(f"[referral] track err: {e}")
    return {"ok": True}

@app.get("/referral/me")
async def referral_me(phone: str, x_auth_token: str = Header(default="")):
    """ข้อมูล dashboard ผู้แนะนำ — ไม่โชว์ PII ลูกค้า (PDPA)"""
    ph = _norm_phone(phone or "")
    _check_customer(x_auth_token, phone=ph if ph else None)
    if not ph:
        raise HTTPException(status_code=400, detail="ต้องระบุ phone")
    sb = get_supabase()
    r = db_execute(sb.table("customers").select("ref_code,is_referrer,promptpay,ref_clicks").eq("phone", ph).limit(1), label="ref.me_cust")
    cust = r.data[0] if r.data else None
    if not cust or not cust.get("is_referrer"):
        return {"is_referrer": False}
    now = datetime.utcnow()
    binds = db_execute(sb.table("referral_bindings").select("customer_phone,expires_at").eq("referrer_phone", ph), label="ref.me_binds").data or []
    active = 0
    for b in binds:
        try:
            if datetime.fromisoformat(str(b.get("expires_at")).replace("Z", "+00:00")).replace(tzinfo=None) > now:
                active += 1
        except Exception:
            active += 1
    earns = db_execute(sb.table("referral_earnings")
        .select("commission,kind,status,created_at,base_amount,customer_phone")
        .eq("referrer_phone", ph).order("created_at", desc=True).limit(100), label="ref.me_earn").data or []
    month_key = now.strftime("%Y-%m")
    sum_pending_confirmed = 0.0   # คอมเดือนนี้ (pending+confirmed)
    sum_unpaid = 0.0             # รอจ่ายทั้งหมด (confirmed ยังไม่ paid)
    sum_paid = 0.0
    # map เบอร์ลูกค้า → หมายเลขนิรนาม (PDPA)
    cust_ids = {}
    def _cid(cp):
        if cp not in cust_ids:
            cust_ids[cp] = len(cust_ids) + 1
        return cust_ids[cp]
    recent = []
    for e in earns:
        c = float(e.get("commission") or 0)
        st = e.get("status")
        if st == "paid":
            sum_paid += c
        if st in ("pending", "confirmed"):
            if str(e.get("created_at") or "")[:7] == month_key:
                sum_pending_confirmed += c
        if st == "confirmed":
            sum_unpaid += c
        recent.append({
            "date":   str(e.get("created_at") or "")[:10],
            "base":   float(e.get("base_amount") or 0),
            "commission": c,
            "kind":   e.get("kind"),
            "status": st,
            "customer": f"ลูกค้า #{_cid(e.get('customer_phone'))}",
        })
    return {
        "is_referrer": True,
        "ref_code": cust.get("ref_code"),
        "link": f"https://velacoldbrew.com/?ref={cust.get('ref_code')}",
        "promptpay": cust.get("promptpay") or "",
        "clicks": int(cust.get("ref_clicks") or 0),
        "active_customers": active,
        "month_commission": round(sum_pending_confirmed, 2),
        "unpaid_total": round(sum_unpaid, 2),
        "paid_total": round(sum_paid, 2),
        "min_payout": REFERRAL_MIN_PAYOUT,
        "recent": recent[:30],
    }


# ---- Referral endpoints (admin) ----
class CreateInviteRequest(BaseModel):
    note:  Optional[str] = None
    count: int = 1

@app.post("/admin/referral/create-invite")
async def admin_create_invite(body: CreateInviteRequest, x_api_key: str = Header(default="")):
    """[admin] สร้างโค้ดเชิญ (a-z0-9 6 ตัว) — ส่งลิงก์ velacoldbrew.com/referral?invite=CODE ให้นักรีวิว
    (จะสร้างจาก SQL เองก็ได้ — endpoint นี้แค่ช่วยให้สะดวก)"""
    check_admin_key(x_api_key)
    n = max(1, min(int(body.count or 1), 50))
    note = (body.note or "").strip()[:200] or None
    sb = get_supabase()
    codes = []
    for _ in range(n):
        code = _gen_ref_code(sb)   # ใช้ generator เดียวกับ ref_code (unique)
        try:
            sb.table("referral_invites").insert({"code": code, "note": note}).execute()
            codes.append(code)
        except Exception as e:
            print(f"[referral] create invite err: {e}")
    return {"success": True, "codes": codes,
            "links": [f"https://velacoldbrew.com/referral?invite={c}" for c in codes]}

class AddReferrerRequest(BaseModel):
    phone:     str
    promptpay: Optional[str] = None

@app.post("/admin/referral/add-referrer")
async def admin_add_referrer(body: AddReferrerRequest, x_api_key: str = Header(default="")):
    """[admin] ตั้งลูกค้าที่สมัครเว็บปกติแล้ว ให้เป็นผู้แนะนำ — ออก ref_code ให้
    (เฟส invite-only: แอดมินเพิ่มเองเฉพาะคนที่เราไปชวน)"""
    check_admin_key(x_api_key)
    ph = _norm_phone(body.phone or "")
    if not ph:
        raise HTTPException(status_code=400, detail="ต้องระบุเบอร์โทร")
    sb = get_supabase()
    r = db_execute(sb.table("customers").select("phone,ref_code,is_referrer,name,display_name")
        .eq("phone", ph).limit(1), label="ref.add_read")
    cust = r.data[0] if r.data else None
    if not cust:
        raise HTTPException(status_code=404, detail=f"ยังไม่มีลูกค้าเบอร์ {ph} ในระบบ — ให้เค้าสมัคร/สั่งซื้อผ่านเว็บก่อน")
    code = _norm_ref_code(cust.get("ref_code")) or _gen_ref_code(sb)
    payload = {"phone": ph, "is_referrer": True, "ref_code": code}
    pp = _norm_phone(body.promptpay or "")
    if pp:
        payload["promptpay"] = pp
    db_execute(sb.table("customers").upsert(payload, on_conflict="phone"), label="ref.add_write")
    print(f"[referral] admin ตั้งผู้แนะนำ ...{ph[-4:]} code={code}")
    return {"success": True, "phone": ph, "ref_code": code,
            "link": f"https://velacoldbrew.com/?ref={code}",
            "name": cust.get("display_name") or cust.get("name") or ""}

@app.get("/admin/referral/payouts")
async def admin_referral_payouts(x_api_key: str = Header(default="")):
    """สรุปยอดรอจ่าย (confirmed) ต่อผู้แนะนำ — สำหรับโอนสิ้นเดือน"""
    check_admin_key(x_api_key)
    sb = get_supabase()
    earns = db_execute(sb.table("referral_earnings")
        .select("referrer_phone,commission,status").eq("status", "confirmed"), label="ref.payout_earn").data or []
    agg = {}
    for e in earns:
        p = e.get("referrer_phone")
        agg.setdefault(p, {"referrer_phone": p, "total": 0.0, "count": 0})
        agg[p]["total"] += float(e.get("commission") or 0)
        agg[p]["count"] += 1
    # เติม promptpay/ชื่อ
    phones = list(agg.keys())
    if phones:
        cs = db_execute(sb.table("customers").select("phone,promptpay,display_name,name,ref_code").in_("phone", phones), label="ref.payout_cust").data or []
        cmap = {c["phone"]: c for c in cs}
        for p, row in agg.items():
            c = cmap.get(p, {})
            row["promptpay"] = c.get("promptpay") or ""
            row["name"] = c.get("display_name") or c.get("name") or ""
            row["ref_code"] = c.get("ref_code") or ""
            row["total"] = round(row["total"], 2)
            row["payable"] = row["total"] >= REFERRAL_MIN_PAYOUT
    rows = sorted(agg.values(), key=lambda x: -x["total"])
    return {"rows": rows, "min_payout": REFERRAL_MIN_PAYOUT,
            "grand_total": round(sum(r["total"] for r in rows), 2)}

class ReferralMarkPaidRequest(BaseModel):
    referrer_phone: str

@app.post("/admin/referral/mark-paid")
async def admin_referral_mark_paid(body: ReferralMarkPaidRequest, x_api_key: str = Header(default="")):
    """โอนแล้ว → mark คอม confirmed ทั้งหมดของผู้แนะนำคนนี้เป็น paid"""
    check_admin_key(x_api_key)
    p = _norm_phone(body.referrer_phone or "")
    if not p:
        raise HTTPException(status_code=400, detail="ต้องระบุ referrer_phone")
    sb = get_supabase()
    res = db_execute(sb.table("referral_earnings")
        .update({"status": "paid", "paid_at": datetime.utcnow().isoformat()})
        .eq("referrer_phone", p).eq("status", "confirmed"), label="ref.mark_paid")
    return {"success": True, "marked": len(res.data or [])}

@app.post("/admin/referral/reverse")
async def admin_referral_reverse(order_id: str, x_api_key: str = Header(default="")):
    """[admin] ยกเลิก/คืนเงินออเดอร์ → ล้างคอมของออเดอร์นั้น (เรียกเองตอน refund)"""
    check_admin_key(x_api_key)
    oid = (order_id or "").strip()
    if not oid:
        raise HTTPException(status_code=400, detail="ต้องระบุ order_id")
    await _reverse_referral(get_supabase(), oid)
    return {"success": True, "order_id": oid}


# → ตัด PII ออก (ชื่อ/เบอร์/ที่อยู่/สลิป) กัน IDOR: ใครเดา/ได้ลิงก์ไปก็เห็นแค่รายการ+ยอด+สถานะ
_PUBLIC_ORDER_FIELDS = ("order_id,order_date,ship_date,sku,qty,total,status,"
                        "channel,slip_status,paid_at,created_at")

@app.get("/my/order/{order_id}")
async def my_order(order_id: str):
    """ออเดอร์เดียวตาม order_id — หน้า order-complete / สถานะหลังสั่ง
    คืนเฉพาะข้อมูลที่ไม่ใช่ PII (หน้านี้เปิดด้วย order_id อย่างเดียว ไม่มีการยืนยันตัวตน)"""
    oid = (order_id or "").strip()
    if not oid:
        raise HTTPException(status_code=400, detail="ต้องระบุ order_id")
    sb = get_supabase()
    # ลองดึง gift_items ด้วย (โชว์ของแถมในหน้า order-complete); ถอยกลับถ้ายังไม่รัน migration
    try:
        res = sb.table("orders").select(_PUBLIC_ORDER_FIELDS + ",gift_items").eq("order_id", oid).limit(1).execute()
    except Exception:
        res = sb.table("orders").select(_PUBLIC_ORDER_FIELDS).eq("order_id", oid).limit(1).execute()
    if not res.data:
        raise HTTPException(status_code=404, detail="ไม่พบออเดอร์")
    return {"order": res.data[0]}

# ============================================================
#  ใบเสร็จรับเงิน (PDF) — ไม่มี VAT · รองรับ WEB (auto) + Shopee (พิมพ์ยอดเอง)
# ============================================================
SHOP_INFO = {
    "name":    "VeLA Cold Brew",
    "address": "143/32 หมู่บ้านสามกองปาร์ค หมู่5 ถ.ประชาสามัคคี ต.รัษฎา อ.เมืองภูเก็ต 83000",
    "phone":   "0624535388",
}

class ReceiptItemIn(BaseModel):
    name: str
    qty: int = 1
    unit_price: Optional[float] = None

class ReceiptRequest(BaseModel):
    customer_name: Optional[str] = None
    address:       Optional[str] = None
    province:      Optional[str] = None
    zip:           Optional[str] = None
    phone:         Optional[str] = None
    items:         Optional[list[ReceiptItemIn]] = None
    total:         Optional[float] = None
    date:          Optional[str] = None          # dd/mm/yyyy (override)
    channel_label: Optional[str] = None

def _receipt_fmt_date(d) -> str:
    """order_date (YYYY-MM-DD / datetime) → dd/mm/yyyy; ว่าง → วันนี้"""
    try:
        if not d:
            return datetime.now().strftime("%d/%m/%Y")
        s = str(d)[:10]
        return datetime.strptime(s, "%Y-%m-%d").strftime("%d/%m/%Y")
    except Exception:
        return datetime.now().strftime("%d/%m/%Y")

def _receipt_channel_label(ch: str) -> str:
    c = (ch or "").strip().lower()
    if c == "web":
        return "เว็บไซต์ (velacoldbrew.com)"
    if "shopee" in c or c == "":
        return "Shopee (velacafe)"
    return ch

def _receipt_parse_items(sku_str: str):
    """แยก 'ชื่อสินค้า x2, ชื่ออื่น x1' → [{name, qty}]"""
    out = []
    for part in re.split(r'[,\n]+', str(sku_str or "")):
        part = part.strip()
        if not part:
            continue
        m = re.search(r'(?:x|X|×|\*)\s*(\d+)\s*$', part)
        if m:
            qty = int(m.group(1))
            name = part[:m.start()].strip()
        else:
            qty, name = 1, part
        out.append({"name": name or part, "qty": qty})
    return out

def _receipt_resolve_prices(sb, items):
    """เติมราคา/หน่วยจากตาราง products (match ด้วยชื่อ) — คืน (items, all_resolved)"""
    try:
        prods = sb.table("products").select("name,price").execute().data or []
    except Exception:
        prods = []
    pmap = {}
    for p in prods:
        nm = (p.get("name") or "").strip().lower()
        if nm:
            pmap[nm] = float(p.get("price") or 0)
    out, all_ok = [], True
    for it in items:
        price = pmap.get((it.get("name") or "").strip().lower())
        if price is None:
            all_ok = False
            out.append({**it, "unit_price": None, "amount": None})
        else:
            out.append({**it, "unit_price": price, "amount": round(price * it["qty"], 2)})
    return out, all_ok

SITE_URL = "https://velacoldbrew.com"

def _receipt_context(sb, order: dict, ov: "ReceiptRequest|None"):
    """คำนวณข้อมูลใบเสร็จ (รายการ/ยอด/ลูกค้า) → dict พร้อมสร้าง PDF · คืน None ถ้าไม่มียอด
    dict นี้ JSON-serializable → เก็บลง receipts.data เพื่อสร้างลิงก์ถาวรได้"""
    order_id = order.get("order_id") or ""

    # ---- รายการสินค้า ----
    if ov and ov.items:
        items = [{"name": i.name, "qty": i.qty, "unit_price": i.unit_price,
                  "amount": (round((i.unit_price or 0) * i.qty, 2) if i.unit_price is not None else None)}
                 for i in ov.items]
        all_ok = all(i["unit_price"] is not None for i in items)
    else:
        items, all_ok = _receipt_resolve_prices(sb, _receipt_parse_items(order.get("sku")))

    # ---- ยอดเงิน ----
    total = None
    if ov and ov.total is not None:
        total = float(ov.total)
    else:
        total = order.get("total")
        if total is None:
            try:
                a = (sb.table("accounting").select("revenue")
                     .eq("order_id", order_id).limit(1).execute().data)
                if a and a[0].get("revenue") is not None:
                    total = float(a[0]["revenue"])
            except Exception:
                pass
    if total is None:
        return None
    total = float(total)

    # ---- reconcile ราคา ↔ ยอดจริง ----
    subtotal = discount = shipping_fee = None
    show_prices = False
    if all_ok and items:
        subtotal = round(sum(i["amount"] for i in items), 2)
        show_prices = True
        if abs(subtotal - total) < 0.5:
            subtotal = total
        elif subtotal > total:
            discount = round(subtotal - total, 2)
        else:
            shipping_fee = round(total - subtotal, 2)

    # ---- ข้อมูลลูกค้า ----
    def pick(ov_val, order_val):
        return (ov_val if (ov_val is not None and str(ov_val) != "") else order_val) or ""
    cust = {
        "name":     pick(ov.customer_name if ov else None, order.get("customer")),
        "address":  pick(ov.address       if ov else None, order.get("full_address")),
        "province": pick(ov.province      if ov else None, order.get("province")),
        "zip":      pick(ov.zip           if ov else None, order.get("zip")),
        "phone":    pick(ov.phone         if ov else None, order.get("phone")),
    }

    return {
        "receipt_no":    f"RE-{order_id}",
        "date_str":      (ov.date if (ov and ov.date) else _receipt_fmt_date(order.get("order_date"))),
        "order_id":      order_id,
        "channel_label": (ov.channel_label if (ov and ov.channel_label)
                          else _receipt_channel_label(order.get("channel"))),
        "status_label":  "ชำระเงินแล้ว",
        "customer":      cust, "items": items,
        "subtotal":      subtotal, "discount": discount, "shipping_fee": shipping_fee,
        "total":         total, "show_prices": show_prices,
    }

def _pdf_from_context(ctx: dict) -> bytes:
    return build_receipt_pdf(shop=SHOP_INFO, note="", **ctx)

def _build_receipt_for_order(sb, order: dict, ov: "ReceiptRequest|None"):
    """คืน PDF bytes (หรือ None ถ้าไม่มียอด) — ทางลัดสำหรับ endpoint ที่ไม่ต้องเก็บลิงก์"""
    ctx = _receipt_context(sb, order, ov)
    return _pdf_from_context(ctx) if ctx else None

def _save_receipt(sb, order_id: str, channel: str, ctx: dict) -> str:
    """บันทึกใบเสร็จลงตาราง receipts → คืน token (คงเดิมถ้าออเดอร์นี้เคยออกแล้ว)"""
    import secrets
    token = None
    try:
        ex = sb.table("receipts").select("token").eq("order_id", order_id).limit(1).execute().data
        if ex:
            token = ex[0]["token"]
    except Exception:
        pass
    if not token:
        token = secrets.token_urlsafe(9)
    try:
        sb.table("receipts").upsert(
            {"token": token, "order_id": order_id, "channel": channel or "", "data": ctx},
            on_conflict="token").execute()
    except Exception as e:
        print(f"[receipt] บันทึกไม่สำเร็จ: {e}")
    return token

def _receipt_response(pdf: bytes, order_id: str) -> Response:
    return Response(content=pdf, media_type="application/pdf",
                    headers={"Content-Disposition": f'inline; filename="receipt-{order_id}.pdf"'})

@app.get("/admin/receipt/{order_id}")
async def admin_receipt(order_id: str, x_api_key: str = Header(default="")):
    """พรีวิว PDF ใบเสร็จอัตโนมัติจาก DB (ไม่บันทึกลิงก์) — ออเดอร์เว็บที่มียอด"""
    check_admin_key(x_api_key)
    sb = get_supabase()
    res = sb.table("orders").select(_ADMIN_ORDER_FIELDS).eq("order_id", order_id.strip()).limit(1).execute()
    if not res.data:
        raise HTTPException(status_code=404, detail="ไม่พบออเดอร์")
    pdf = _build_receipt_for_order(sb, res.data[0], None)
    if pdf is None:
        raise HTTPException(status_code=422,
            detail="ออเดอร์นี้ไม่มียอดชำระในระบบ (เช่น Shopee) — โปรดระบุยอดผ่านฟอร์มออกใบเสร็จ")
    return _receipt_response(pdf, order_id.strip())

@app.post("/admin/receipt/{order_id}")
async def admin_receipt_custom(order_id: str, body: ReceiptRequest, x_api_key: str = Header(default="")):
    """ออกใบเสร็จ + บันทึกเพื่อสร้าง 'ลิงก์ถาวรให้ลูกค้า' — คืน JSON {token, receipt_url, pdf_url}
    รองรับทั้งเว็บ (auto) และ Shopee (ระบุยอด/รายการเอง)"""
    check_admin_key(x_api_key)
    oid = order_id.strip()
    sb = get_supabase()
    res = sb.table("orders").select(_ADMIN_ORDER_FIELDS).eq("order_id", oid).limit(1).execute()
    order = res.data[0] if res.data else {"order_id": oid, "sku": "", "channel": ""}
    ctx = _receipt_context(sb, order, body)
    if ctx is None:
        raise HTTPException(status_code=422, detail="กรุณาระบุยอดเงิน (total)")
    _pdf_from_context(ctx)  # validate ว่าสร้าง PDF ได้
    token = _save_receipt(sb, oid, order.get("channel") or (body.channel_label or ""), ctx)
    return {
        "ok": True, "token": token,
        "receipt_url": f"{SITE_URL}/receipt/{token}",   # หน้าเว็บแบรนด์ (ส่งให้ลูกค้า)
        "pdf_url":     f"/receipt/{token}/pdf",           # ไฟล์ PDF (frontend เติม API base)
    }

@app.get("/my/receipt/{order_id}")
async def my_receipt(order_id: str, phone: str, x_auth_token: str = Header(default="")):
    """ลูกค้าโหลดใบเสร็จของออเดอร์ตัวเอง (เฉพาะออเดอร์ที่มียอดในระบบ = เว็บ)"""
    ph = (phone or "").strip()
    if not ph:
        raise HTTPException(status_code=400, detail="ต้องระบุ phone")
    _check_customer(x_auth_token, phone=ph)
    sb = get_supabase()
    res = sb.table("orders").select(_ADMIN_ORDER_FIELDS).eq("order_id", order_id.strip()).limit(1).execute()
    if not res.data:
        raise HTTPException(status_code=404, detail="ไม่พบออเดอร์")
    order = res.data[0]
    if (order.get("phone") or "").strip() != ph:
        raise HTTPException(status_code=403, detail="ออเดอร์นี้ไม่ใช่ของเบอร์นี้")
    pdf = _build_receipt_for_order(sb, order, None)
    if pdf is None:
        raise HTTPException(status_code=422, detail="ออเดอร์นี้ยังไม่มียอดชำระในระบบ")
    return _receipt_response(pdf, order_id.strip())

@app.get("/receipt/{token}/pdf")
async def public_receipt_pdf(token: str):
    """ดาวน์โหลด PDF ใบเสร็จจาก token (public — token เป็นความลับที่เดาไม่ได้)"""
    sb = get_supabase()
    r = sb.table("receipts").select("data,order_id").eq("token", token.strip()).limit(1).execute().data
    if not r:
        raise HTTPException(status_code=404, detail="ไม่พบใบเสร็จ")
    pdf = _pdf_from_context(r[0]["data"])
    return _receipt_response(pdf, r[0].get("order_id") or token.strip())

@app.get("/receipt/{token}")
async def public_receipt_info(token: str):
    """ข้อมูลย่อของใบเสร็จ (ให้หน้าเว็บแบรนด์แสดง) — ไม่รวมที่อยู่/เบอร์"""
    sb = get_supabase()
    r = sb.table("receipts").select("data,order_id,created_at").eq("token", token.strip()).limit(1).execute().data
    if not r:
        raise HTTPException(status_code=404, detail="ไม่พบใบเสร็จ")
    d = r[0].get("data") or {}
    return {
        "receipt_no": d.get("receipt_no"),
        "date_str":   d.get("date_str"),
        "total":      d.get("total"),
        "order_id":   r[0].get("order_id"),
        "customer_name": (d.get("customer") or {}).get("name"),
        "shop":       SHOP_INFO,
    }

_CUSTOMER_PUBLIC_FIELDS = ("id,line_user_id,display_name,picture_url,phone,name,"
                           "address,province,zip,notify_channel,public_name_set")

@app.get("/customers/by-line/{line_user_id}")
async def customer_by_line(line_user_id: str, x_auth_token: str = Header(default="")):
    """ดึงข้อมูลลูกค้าด้วย LINE user id (แทน fetchCustomer เดิม)"""
    lid = (line_user_id or "").strip()
    if not lid:
        raise HTTPException(status_code=400, detail="ต้องระบุ line_user_id")
    # หมายเหตุ: ไม่บังคับ token ที่นี่ — endpoint นี้ใช้ "สร้าง session" ตอน LIFF auto-login
    #   (ตอนนั้นยังไม่มี token) การบังคับจะทำให้ login LINE พัง (chicken-and-egg)
    #   line_user_id เป็น id ทึบ (เดา/ไล่ไม่ได้) เหลือเป็น residual เล็กใน roadmap
    sb = get_supabase()
    try:
        res = sb.table("customers").select(_CUSTOMER_PUBLIC_FIELDS).eq("line_user_id", lid).limit(1).execute()
    except Exception:
        # เผื่อ public_name_set ยังไม่ถูกเพิ่ม (ยังไม่รัน migration) → ใช้ * แทน ไม่ให้ login พัง
        res = sb.table("customers").select("*").eq("line_user_id", lid).limit(1).execute()
    return {"customer": (res.data[0] if res.data else None)}

def _display_name_taken(sb, name: str, exclude_lid: str = "", exclude_phone: str = "") -> bool:
    """ชื่อนี้มีคนอื่นใช้แล้วมั้ย (case-insensitive, ยกเว้นตัวเอง)
    ยกเว้นตัวเองได้ทั้งด้วย line_user_id (ลูกค้า LINE) และเบอร์โทร (ลูกค้า phone-only)
    ป้องกัน wildcard: แปลง %/* (และคง _) เป็น single-char wildcard เพื่อไม่ให้ ilike under-match
    แล้วยืนยัน exact ใน python อีกชั้น กันชื่อที่มี % _ * ไปแมตช์คนอื่นมั่ว"""
    nm = (name or "").strip()
    if not nm:
        return False
    like = nm.replace("%", "_").replace("*", "_")   # ทุก wildcard → '_' (แมตช์อักขระเดียวรวมถึงตัวจริง)
    try:
        rows = sb.table("customers").select("name,line_user_id,phone").ilike("name", like).execute().data or []
    except Exception as e:
        print(f"[name-check] error: {e}")
        return False
    tgt = nm.lower()
    exclude    = (exclude_lid or "").strip()
    exclude_ph = (exclude_phone or "").strip()
    def _is_self(r):
        if exclude and (r.get("line_user_id") or "").strip() == exclude:
            return True
        if exclude_ph and (r.get("phone") or "").strip() == exclude_ph:
            return True
        return False
    return any((r.get("name") or "").strip().lower() == tgt and not _is_self(r)
               for r in rows)

@app.get("/customers/check-name")
async def customer_check_name(name: str, line_user_id: str = "", phone: str = "", x_auth_token: str = Header(default="")):
    """เช็คชื่อซ้ำ (ยกเว้นตัวเอง) — ตอนแก้โปรไฟล์
    ยกเว้นตัวเองได้ทั้งด้วย line_user_id หรือเบอร์ (ลูกค้า phone-only)"""
    if not (name or "").strip():
        return {"taken": False}
    sb = get_supabase()
    return {"taken": _display_name_taken(sb, name, line_user_id, _norm_phone(phone or ""))}

class CustomerProfileBody(BaseModel):
    line_user_id:   Optional[str] = None   # optional — ลูกค้า phone-only (login ด้วย OTP) ไม่มี LINE
    display_name:   Optional[str] = None
    picture_url:    Optional[str] = None
    phone:          Optional[str] = None
    name:           Optional[str] = None
    address:        Optional[str] = None
    province:       Optional[str] = None
    zip:            Optional[str] = None
    notify_channel: Optional[str] = None

@app.post("/customers/profile")
async def upsert_customer_profile(body: CustomerProfileBody, x_auth_token: str = Header(default="")):
    """สร้าง/อัปเดตโปรไฟล์ลูกค้าด้วย LINE user id (แทน upsertCustomer เดิม)
    เช็คชื่อซ้ำก่อนตั้ง name — ทำงานด้วย service key ฝั่ง server
    คืน token ใหม่ (ผูกเบอร์ล่าสุด) ให้ frontend เก็บ — เผื่อลูกค้า LINE เพิ่งเพิ่มเบอร์"""
    lid = (body.line_user_id or "").strip()
    ph  = _norm_phone(body.phone or "")
    # ต้องระบุอย่างน้อยตัวใดตัวหนึ่งเพื่อชี้ตัวลูกค้า
    #  - ลูกค้า LINE: มี line_user_id → path เดิม ไม่บังคับ token (ใช้ตอน LIFF auto-login ที่ยังไม่มี token)
    #  - ลูกค้า phone-only (login ด้วย OTP ไม่มี LINE): ใช้เบอร์ชี้ตัว + ต้องพิสูจน์ token ว่าเป็นเจ้าของเบอร์
    if not lid and not ph:
        raise HTTPException(status_code=400, detail="ต้องระบุ line_user_id หรือ เบอร์โทร")
    if not lid:
        _check_customer(x_auth_token, phone=ph)   # บังคับ token เมื่อแก้ด้วยเบอร์ กันคนอื่นแก้โปรไฟล์เรา
    sb = get_supabase()
    nm = (body.name or "").strip()
    if nm and _display_name_taken(sb, nm, exclude_lid=lid, exclude_phone=ph):
        raise HTTPException(status_code=409, detail="ชื่อนี้มีคนใช้แล้ว กรุณาตั้งชื่ออื่นครับ")
    data = {"updated_at": datetime.utcnow().isoformat()}
    for k in ("display_name", "picture_url", "phone", "name", "address", "province", "zip", "notify_channel"):
        v = getattr(body, k)
        if v is None:
            continue
        # อย่าเขียน phone="" ลง DB — จะชน unique constraint customers_phone_unique
        # (มีหลาย row ที่ phone ว่าง; เขียน "" ซ้ำ = duplicate key → 500) ลูกค้า LINE ที่ยังไม่มีเบอร์เป็นเคสนี้
        if k == "phone" and str(v).strip() == "":
            continue
        data[k] = v
    if lid:
        data["line_user_id"] = lid
        # เช็คก่อนว่าเบอร์นี้ถูกใช้โดย "แถวอื่น" อยู่แล้วไหม (เช่น guest ที่เคยสั่งด้วยเบอร์นี้)
        # กันชน unique constraint customers_phone_unique (เคย 500 ตอน LINE user ตั้งเบอร์ที่เคยสั่งแบบ guest)
        phone_row = None
        if ph:
            _pr = sb.table("customers").select("*").eq("phone", ph).limit(1).execute()
            phone_row = _pr.data[0] if _pr.data else None
        if phone_row and (phone_row.get("line_user_id") or "") not in ("", lid):
            # เบอร์นี้ผูกกับบัญชี LINE อื่นแล้ว — ไม่ยอมให้แย่งเบอร์ (กันสวมรอย)
            raise HTTPException(status_code=409,
                detail="เบอร์นี้ถูกผูกกับบัญชี LINE อื่นแล้ว ถ้าเป็นเบอร์ของคุณจริง กรุณาแจ้งร้าน")
        if phone_row:
            # เบอร์เป็นของ guest เดิม (line_user_id ว่าง) หรือของ lid นี้เอง → merge เข้าแถวเบอร์
            # ลบ/เคลียร์แถว LINE ที่เพิ่งสร้างตอน login (ถ้ามี) ก่อน กันชน unique line_user_id
            _lr = sb.table("customers").select("id").eq("line_user_id", lid).execute().data or []
            for row in _lr:
                if row["id"] != phone_row["id"]:
                    try:
                        sb.table("customers").delete().eq("id", row["id"]).execute()
                    except Exception:
                        sb.table("customers").update({"line_user_id": None}).eq("id", row["id"]).execute()
            sb.table("customers").update(data).eq("id", phone_row["id"]).execute()
            _res = sb.table("customers").select("*").eq("id", phone_row["id"]).execute().data
            cust = _res[0] if _res else None
        else:
            # ไม่ชนเบอร์ — upsert ด้วย line_user_id (conflict key) เหมือนเดิม
            res = sb.table("customers").upsert(data, on_conflict="line_user_id").execute()
            cust = res.data[0] if res.data else None
    else:
        # ลูกค้า phone-only — update row ที่ตรงเบอร์ (guest auto-capture สร้าง row ไว้แล้ว)
        # ไม่ใช้ upsert เพราะ conflict key ของตารางคือ line_user_id ซึ่งคนกลุ่มนี้เป็น null
        res = sb.table("customers").update(data).eq("phone", ph).execute()
        if not res.data:   # เผื่อไม่มี row เดิม → insert ใหม่
            res = sb.table("customers").insert({**data, "phone": ph}).execute()
        cust = res.data[0] if res.data else None
    # ลูกค้าส่ง name มาเอง (ตั้งชื่อที่ใช้โชว์) → mark public_name_set → หน้า public โชว์ชื่อเต็ม
    # best-effort: ยังไม่รัน migration ก็ข้าม ไม่กระทบการบันทึกโปรไฟล์
    if nm and cust and cust.get("id"):
        try:
            sb.table("customers").update({"public_name_set": True}).eq("id", cust["id"]).execute()
            cust["public_name_set"] = True
        except Exception as e:
            print(f"[profile] public_name_set skip (migration?): {e}")
    token = _make_customer_token(phone=(cust or {}).get("phone") or ph, line_user_id=lid)
    return {"customer": cust, "token": token}


# ============================================================
#  Admin reads (ผ่าน admin token) — แทนการยิง Supabase ตรงในหน้า admin
# ============================================================

_ADMIN_ORDER_FIELDS = ("order_id,order_date,ship_date,customer,phone,province,zip,full_address,"
                       "sku,qty,channel,status,slip_url,paid_at,note,total,preferred_carrier")

@app.get("/admin/orders-list")
async def admin_orders_list(sort: str = "created_at", limit: int = 1000,
                            ids: str = "", x_api_key: str = Header(default="")):
    """รายการออเดอร์ทั้งหมด (+ เลขพัสดุ) สำหรับหน้า admin/orders และหน้าพิมพ์ฉลาก
    - ถ้าส่ง ids=a,b,c → คืนเฉพาะออเดอร์เหล่านั้น"""
    check_admin_key(x_api_key)
    sb = get_supabase()
    sort_col = sort if sort in ("created_at", "order_date") else "created_at"
    id_list = [i.strip() for i in (ids or "").split(",") if i.strip()]
    lim = min(int(limit or 1000), 2000)
    # ลองดึงพร้อม gift_items/promo_codes ก่อน; ถ้ายังไม่รัน migration (คอลัมน์ไม่มี) ถอยกลับ field เดิม
    def _run(fields):
        q = sb.table("orders").select(fields)
        if id_list:
            q = q.in_("order_id", id_list)
        return q.order(sort_col, desc=True).limit(lim).execute()
    try:
        res = _run(_ADMIN_ORDER_FIELDS + ",gift_items,promo_codes")
    except Exception as e:
        print(f"[admin_orders_list] gift fields unavailable (รัน migration?): {e}")
        res = db_execute(sb.table("orders").select(_ADMIN_ORDER_FIELDS).in_("order_id", id_list).order(sort_col, desc=True).limit(lim)
                         if id_list else
                         sb.table("orders").select(_ADMIN_ORDER_FIELDS).order(sort_col, desc=True).limit(lim),
                         label="admin_orders_list")
    orders = res.data or []
    _join_tracking(sb, orders)
    return {"orders": orders, "count": len(orders)}

@app.get("/admin/order-by-tracking")
async def admin_order_by_tracking(tracking: str, x_api_key: str = Header(default="")):
    """หาลูกค้า/ออเดอร์จากเลขพัสดุ — โมดัลในหน้า admin สถานะพัสดุ"""
    check_admin_key(x_api_key)
    tk = (tracking or "").strip()
    if not tk:
        raise HTTPException(status_code=400, detail="ต้องระบุ tracking")
    sb = get_supabase()
    sh = sb.table("shipping").select("order_id").eq("tracking", tk).limit(1).execute()
    if not sh.data:
        return {"order": None}
    oid = sh.data[0].get("order_id")
    res = sb.table("orders").select(_ADMIN_ORDER_FIELDS).eq("order_id", oid).limit(1).execute()
    order = res.data[0] if res.data else None
    if order:
        order["tracking"] = tk
    return {"order": order}


@app.get("/admin/deleted-orders")
async def admin_deleted_orders(q: str = "", phone: str = "", limit: int = 100,
                               x_api_key: str = Header(default="")):
    """ค้นออเดอร์ที่ถูกลบ (หมดเวลา/ลูกค้าลบเอง) — เคส 'โอนแล้วไม่ได้ของ' หาได้จากที่นี่
    - phone=... ค้นตรงเบอร์ | q=... ค้นแบบ ilike จาก order_id/ชื่อ/เบอร์"""
    check_admin_key(x_api_key)
    sb = get_supabase()
    query = sb.table("deleted_orders").select("id,order_id,phone,customer,reason,deleted_at,data")
    ph = _norm_phone(phone or "")
    if ph:
        query = query.eq("phone", ph)
    qq = (q or "").strip()
    if qq:
        query = query.or_(f"order_id.ilike.%{qq}%,customer.ilike.%{qq}%,phone.ilike.%{qq}%")
    res = db_execute(query.order("deleted_at", desc=True).limit(min(int(limit or 100), 500)),
                     label="admin_deleted_orders")
    out = []
    for r in (res.data or []):
        d = r.get("data") or {}
        out.append({
            "id": r.get("id"), "order_id": r.get("order_id"), "phone": r.get("phone"),
            "customer": r.get("customer"), "reason": r.get("reason"), "deleted_at": r.get("deleted_at"),
            "total": d.get("total"), "sku": d.get("sku"), "qty": d.get("qty"),
            "order_date": d.get("order_date"), "note": d.get("note"), "channel": d.get("channel"),
            "full_address": d.get("full_address"), "province": d.get("province"), "zip": d.get("zip"),
        })
    return {"deleted_orders": out, "count": len(out)}


@app.post("/admin/restore-order")
async def admin_restore_order(order_id: str, x_api_key: str = Header(default="")):
    """กู้ออเดอร์จากคลัง deleted_orders กลับเข้าตาราง orders (สถานะ 'รอชำระเงิน')
    รีเซ็ต created_at เป็นตอนนี้ กัน cron ลบซ้ำทันที · แอดมินค่อยกดยืนยันชำระ + ส่งของ"""
    check_admin_key(x_api_key)
    oid = (order_id or "").strip()
    if not oid:
        raise HTTPException(status_code=400, detail="ต้องระบุ order_id")
    sb = get_supabase()
    ex = sb.table("orders").select("order_id").eq("order_id", oid).limit(1).execute()
    if ex.data:
        raise HTTPException(status_code=400, detail="ออเดอร์นี้มีอยู่ในระบบแล้ว ไม่ต้องกู้")
    arc = sb.table("deleted_orders").select("*").eq("order_id", oid) \
        .order("deleted_at", desc=True).limit(1).execute()
    if not arc.data:
        raise HTTPException(status_code=404, detail="ไม่พบออเดอร์นี้ในคลัง deleted_orders")
    row = arc.data[0]
    data = dict(row.get("data") or {})
    data.pop("id", None)                                  # กัน PK ภายในชน (ถ้ามี)
    data["status"] = "รอชำระเงิน"
    data["created_at"] = datetime.utcnow().isoformat()    # รีเซ็ตนาฬิกา กัน cron ลบซ้ำ
    data["reminder_stage"] = 0
    sb.table("orders").insert(data).execute()
    sb.table("deleted_orders").delete().eq("id", row.get("id")).execute()
    print(f"[admin] กู้คืนออเดอร์ {oid} จาก deleted_orders")
    return {"success": True, "order_id": oid, "restored": True}


class AdminCreateOrderRequest(BaseModel):
    customer:      str
    phone:         str = ""
    full_address:  str = ""
    province:      str = ""
    zip:           str = ""
    note:          str = ""
    sku:           str = ""            # รายการสินค้าแบบข้อความ เช่น "Original x2, Dark x1"
    items:         list = []           # [{sku, qty}] สำหรับคำนวณต้นทุน/บัญชีให้แม่น
    qty:           int = 0             # จำนวนรวม
    total:         float = 0           # ยอดที่ลูกค้าจ่ายจริง
    status:        str = "ชำระแล้ว"    # ดีฟอลต์จ่ายแล้ว (ลูกค้าโอนมาทางไลน์)
    tracking:      str = ""            # เลขแทรก (ถ้ามี — ใส่พร้อมกันได้)
    carrier:       str = ""
    shipping_cost: Optional[float] = None
    ship_date:     Optional[str] = None

@app.post("/admin/create-order")
async def admin_create_order(body: AdminCreateOrderRequest, x_api_key: str = Header(default="")):
    """สร้างออเดอร์เองในแอดมิน (เคสลูกค้าสั่งตรงทางไลน์) — order_id ขึ้นต้น 'LINE', channel=web
    ใส่เลขแทรกในครั้งเดียวได้ (จะเลื่อนสถานะเป็นเตรียมจัดส่ง/จัดส่งแล้วให้เอง)"""
    check_admin_key(x_api_key)
    sb = get_supabase()
    cust = (body.customer or "").strip()
    if not cust:
        raise HTTPException(status_code=400, detail="ต้องระบุชื่อลูกค้า")
    ph = _norm_phone(body.phone or "")
    if ph and ph.isdigit() and len(ph) < 10:
        ph = ph.zfill(10)
    # gen order_id ขึ้นต้น LINE + วันที่ + สุ่ม — กันชนด้วยการเช็คซ้ำ
    import secrets
    oid = ""
    for _ in range(6):
        cand = "LINE" + datetime.utcnow().strftime("%y%m%d") + secrets.token_hex(3).upper()
        if not (sb.table("orders").select("order_id").eq("order_id", cand).limit(1).execute().data):
            oid = cand
            break
    if not oid:
        raise HTTPException(status_code=500, detail="สร้างเลขออเดอร์ไม่สำเร็จ ลองใหม่อีกครั้ง")

    status = (body.status or "ชำระแล้ว").strip()
    now = datetime.utcnow()
    order_row = {
        "order_id":     oid,
        "order_date":   now.strftime("%Y-%m-%d"),
        "created_at":   now.isoformat(),
        "customer":     cust,
        "phone":        ph,
        "full_address": body.full_address or "",
        "province":     body.province or "",
        "zip":          body.zip or "",
        "note":         body.note or "",
        "sku":          body.sku or "",
        "qty":          int(body.qty or 0),
        "channel":      "web",
        "status":       status,
        "total":        float(body.total or 0),
        "first_order_discount": False,
    }
    if status in ("ชำระแล้ว", "เตรียมจัดส่ง", "จัดส่งแล้ว", "จัดส่งสำเร็จ"):
        order_row["paid_at"] = now.isoformat()
    db_execute(sb.table("orders").insert(order_row), label="admin_create_order.insert")

    # โปรโมชัน (GWP) — ประเมินจาก items (admin สร้างออเดอร์ LINE) · backend ตัดสินของแถมจริง
    gift_cost_total = 0.0
    try:
        if body.items:
            promo = evaluate_promotions(sb, body.items, channel="line")
            if promo["gifts"]:
                sb.table("orders").update({
                    "gift_items":  promo["gifts"],
                    "promo_codes": promo["promo_codes"],
                }).eq("order_id", oid).execute()
                gift_cost_total = sum(float(g.get("unit_cost") or 0) * int(g.get("qty") or 1) for g in promo["gifts"])
                print(f"[promo] admin order {oid} ได้ของแถม: {[g.get('sku') for g in promo['gifts']]}")
    except Exception as e:
        print(f"[promo] admin evaluate skipped ({oid}): {e}")

    # เก็บลูกค้าเข้า customers ถ้ายังไม่มี (ไม่ทับข้อมูลเดิม)
    try:
        if ph:
            if not (sb.table("customers").select("phone").eq("phone", ph).limit(1).execute().data):
                sb.table("customers").insert({"phone": ph, "name": cust}).execute()
    except Exception as e:
        print(f"[admin-create-order] save customer error: {e}")

    # ใส่เลขแทรกถ้ามี — reuse _apply_shipping (อัปสถานะ + shipments ให้เอง)
    trk = (body.tracking or "").strip()
    if trk:
        try:
            await _apply_shipping(sb, oid, trk, body.carrier or "", body.ship_date)
            if body.shipping_cost is not None:
                sb.table("shipping").update({"shipping_cost": float(body.shipping_cost)}) \
                    .eq("order_id", oid).execute()
        except Exception as e:
            print(f"[admin-create-order] apply_shipping error: {e}")

    # บันทึกบัญชี — รายรับ + ต้นทุนกาแฟ/แพ็กเกจ (ตามสูตรร้าน) + ค่าส่ง + กำไรสุทธิ
    try:
        items = body.items or []
        if items:
            coffee = 0.0; q1 = 0; q2 = 0
            for it in items:
                isku = str((it or {}).get("sku", "")).upper().strip()
                iq   = int((it or {}).get("qty", 1) or 1)
                coffee += _coffee_cost_per_unit(isku) * iq
                if isku.endswith("-200") or isku in ("KYOHO", "GESHA"):
                    q2 += iq
                else:
                    q1 += iq
            pack_1l  = 0.0 if q1 == 0 else (11.70 if q1 == 1 else q1 * 4.5 + q1 * 3.9 + 2)
            pack_200 = 0.0 if q2 == 0 else (6.15 if q2 == 1 else q2 * 2 + 3.9 + 2)
            coffee_cost, packaging = round(coffee, 2), round(pack_1l + pack_200, 2)
        else:
            coffee_cost, packaging = _costs_from_sku_string(body.sku or "")
        coffee_cost = round(coffee_cost + gift_cost_total, 2)   # + ต้นทุนของแถม GWP
        revenue = float(body.total or 0)
        ship    = float(body.shipping_cost or 0)
        sb.table("accounting").upsert({
            "order_id":   oid,
            "order_date": order_row["order_date"],
            "customer":   cust,
            "revenue":    revenue,
            "shopee_net": revenue,   # ขายเอง/ไลน์ ไม่มี fee → net = revenue
            "shopee_fee": 0,
            "shipping":   ship,
            "coffee_cost": coffee_cost,
            "packaging":  packaging,
            "other":      0,
            "net_profit": round(revenue - coffee_cost - packaging - ship, 2),
            "note":       "สั่งเอง/ไลน์" + (" +ของแถม GWP" if gift_cost_total > 0 else ""),
        }, on_conflict="order_id").execute()
    except Exception as e:
        print(f"[admin-create-order] accounting error: {e}")

    # ตัดสต็อกของแถมถ้าออเดอร์นี้สร้างมาแบบ "ชำระแล้ว" (LINE ลูกค้าโอนมาแล้ว)
    if status in ("ชำระแล้ว", "เตรียมจัดส่ง", "จัดส่งแล้ว", "จัดส่งสำเร็จ"):
        try:
            await _consume_gift_stock(sb, oid)
        except Exception as e:
            print(f"[promo] admin consume error ({oid}): {e}")

    print(f"[admin-create-order] สร้างออเดอร์เอง {oid} ({cust} ...{ph[-4:] if ph else '?'}) ยอด {order_row['total']}"
          + (f" + แทรก {trk.upper()}" if trk else ""))
    return {"success": True, "order_id": oid, "status": status, "tracking": trk.upper() if trk else ""}


class NotifyCustomerRequest(BaseModel):
    order_id: str = ""
    phone:    str = ""
    message:  str
    channel:  str = "auto"   # auto (LINE ก่อน fallback SMS) | line | sms

@app.post("/admin/notify-customer")
async def admin_notify_customer(body: NotifyCustomerRequest, x_api_key: str = Header(default="")):
    """ส่งข้อความ custom หาลูกค้า (เช่น แจ้งชะลอส่ง/น้ำท่วม) — LINE ฟรี / SMS เสียเครดิต"""
    check_admin_key(x_api_key)
    sb = get_supabase()
    msg = (body.message or "").strip()
    if not msg:
        raise HTTPException(status_code=400, detail="ต้องมีข้อความ")
    oid   = (body.order_id or "").strip()
    phone = _norm_phone(body.phone or "")
    customer = ""
    order = None
    if oid:
        r = sb.table("orders").select("order_id,phone,customer,line_user_id,account_phone") \
            .eq("order_id", oid).limit(1).execute()
        if r.data:
            order = r.data[0]
            phone = _norm_phone(order.get("phone") or order.get("account_phone") or phone)
            customer = order.get("customer") or ""
    # หา line_user_id: จากออเดอร์ก่อน แล้ว fallback ลุคอัพจากเบอร์
    line_uid = (order or {}).get("line_user_id") or ""
    if not line_uid and phone:
        look = sb.table("customers").select("line_user_id").eq("phone", phone).limit(1).execute()
        if look.data:
            line_uid = look.data[0].get("line_user_id") or ""
    tag = "admin_" + uuid.uuid4().hex[:10]

    async def _try_line():
        if not line_uid:
            return False
        return await send_line_notify(line_uid, msg, barcode=oid or tag, status=tag, customer=customer, phone=phone)

    async def _try_sms():
        ph = (phone or "").strip()
        if not ph or ph == "-" or len(ph) < 9:
            return False
        return await send_sms(ph, msg, barcode=oid or tag, status=tag, customer=customer, force=True)

    want = (body.channel or "auto").lower()
    sent = ""
    if want == "line":
        if not line_uid:
            raise HTTPException(status_code=400, detail="ลูกค้าไม่ได้ผูก LINE — เลือกส่ง SMS แทน")
        sent = "line" if await _try_line() else ""
    elif want == "sms":
        if not phone:
            raise HTTPException(status_code=400, detail="ออเดอร์นี้ไม่มีเบอร์ — ส่ง SMS ไม่ได้")
        sent = "sms" if await _try_sms() else ""
    else:  # auto — LINE ก่อน (ฟรี) แล้ว fallback SMS
        if await _try_line():
            sent = "line"
        elif await _try_sms():
            sent = "sms"
    if not sent:
        raise HTTPException(status_code=400, detail="ส่งไม่สำเร็จ — ลูกค้าไม่มี LINE/เบอร์ที่ใช้ได้")
    print(f"[admin-notify] ส่งข้อความหา {customer or phone or '?'} via {sent}")
    return {"success": True, "sent_via": sent}


class NewProductRequest(BaseModel):
    sku: str
    name: str
    price: int
    discount_pct: int = 0
    flavor: str = ""
    roast: str = ""
    process: str = ""
    description: str = ""
    image_url: str = ""
    active: bool = True
    in_stock: bool = True
    sort_order: Optional[int] = None
    detail: Optional[dict] = None   # เนื้อหาหน้าสินค้า (origin/tagline/highlights/howto/specs/storage/hashtags/สีธีม)

# หมายเหตุ: ต้องประกาศ route "create" (literal) ก่อน route "{product_id}" (int)
# ไม่งั้น POST /admin/products/create จะไปชน converter int แล้ว 422
@app.post("/admin/products/create")
async def create_product(body: NewProductRequest, x_api_key: str = Header(default="")):
    """Admin — เพิ่มสินค้าใหม่เข้าตาราง products"""
    check_admin_key(x_api_key)
    sb = get_supabase()
    sku  = (body.sku or "").strip()
    name = (body.name or "").strip()
    if not sku or not name:
        raise HTTPException(status_code=400, detail="ต้องมี SKU และชื่อสินค้า")
    if not body.price or body.price <= 0:
        raise HTTPException(status_code=400, detail="ราคาต้องมากกว่า 0")
    # กัน SKU ซ้ำ (SKU ใช้ match ราคา/สต็อก/แต้ม — ห้ามซ้ำ)
    dup = sb.table("products").select("id").eq("sku", sku).limit(1).execute()
    if dup.data:
        raise HTTPException(status_code=409, detail=f"SKU '{sku}' มีอยู่แล้ว ใช้ชื่ออื่น")
    # sort_order อัตโนมัติ = ตัวท้ายสุด +1 ถ้าไม่ได้ระบุ (สินค้าใหม่ไปต่อท้าย)
    sort_order = body.sort_order
    if sort_order is None:
        try:
            mx = sb.table("products").select("sort_order").order("sort_order", desc=True).limit(1).execute()
            sort_order = int((mx.data[0].get("sort_order") or 0)) + 1 if mx.data else 1
        except Exception:
            sort_order = 1
    row = {
        "sku":          sku,
        "name":         name,
        "price":        int(body.price),
        "discount_pct": max(0, min(99, int(body.discount_pct or 0))),
        "flavor":       body.flavor or "",
        "roast":        body.roast or "",
        "process":      body.process or "",
        "description":  body.description or "",
        "image_url":    body.image_url or "",
        "active":       bool(body.active),
        "in_stock":     bool(body.in_stock),
        "sort_order":   sort_order,
    }
    if body.detail is not None:
        row["detail"] = body.detail   # jsonb — เนื้อหาหน้าสินค้าแบบละเอียด
    try:
        res = sb.table("products").insert(row).execute()
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"เพิ่มสินค้าไม่สำเร็จ: {e}")
    print(f"[product] เพิ่มสินค้าใหม่ {name} (sku={sku}, ราคา={body.price}, sort={sort_order})")
    return {"success": True, "product": (res.data or [None])[0]}


@app.post("/admin/products/{product_id}")
async def update_product(product_id: int, body: dict, x_api_key: str = Header(default="")):
    """Admin — อัปเดตราคา/รายละเอียดสินค้า"""
    check_admin_key(x_api_key)
    sb = get_supabase()
    allowed = {"name", "description", "flavor", "roast", "process", "price", "discount_pct", "image_url", "active", "in_stock", "sort_order", "detail"}
    update_data = {k: v for k, v in body.items() if k in allowed}
    if not update_data:
        raise HTTPException(status_code=400, detail="no valid fields")
    sb.table("products").update(update_data).eq("id", product_id).execute()
    return {"success": True}


# ── จัดการลูกค้า (Admin) ──────────────────────────────────────────
@app.get("/admin/customers")
async def list_customers(q: str = "", limit: int = 200, x_api_key: str = Header(default="")):
    """รายชื่อลูกค้า + ค้นหา (เบอร์/ชื่อ) สำหรับหน้าจัดการลูกค้า"""
    check_admin_key(x_api_key)
    sb = get_supabase()
    sel = "id,phone,name,display_name,line_user_id,notify_channel,vip_discount_pct,first_order_used,is_referrer,ref_code,created_at"
    query = sb.table("customers").select(sel)
    q = (q or "").strip()
    if q:
        safe = q.replace(",", " ").replace("(", "").replace(")", "").replace("*", "")
        query = query.or_(f"phone.ilike.*{safe}*,name.ilike.*{safe}*,display_name.ilike.*{safe}*")
    res = query.order("created_at", desc=True).limit(min(int(limit or 200), 500)).execute()
    rows = res.data or []
    for r in rows:
        r["has_line"] = bool(r.get("line_user_id"))
        r.pop("line_user_id", None)   # ไม่ต้องส่ง id ดิบออกไปหน้าเว็บ
        r["vip_discount_pct"] = int(r.get("vip_discount_pct") or 0)
    return {"customers": rows, "count": len(rows)}


@app.get("/admin/customer-lookup")
async def admin_customer_lookup(phone: str, x_api_key: str = Header(default="")):
    """ค้นลูกค้าจากเบอร์ (หน้า 'สั่งเอง') → คืนชื่อ + ที่อยู่ล่าสุด เพื่อเติมฟอร์มอัตโนมัติ
    ใช้ที่อยู่จากออเดอร์ล่าสุด (ตรงกับที่เคยส่งจริงที่สุด) · fallback ตาราง customers"""
    check_admin_key(x_api_key)
    ph = _norm_phone(phone or "")
    if len(ph) < 9:
        return {"found": False}
    sb = get_supabase()
    name = ""; full_address = ""; province = ""; zip_ = ""
    try:
        o = sb.table("orders").select("customer,full_address,province,zip,created_at") \
            .eq("phone", ph).order("created_at", desc=True).limit(1).execute()
        if o.data:
            r = o.data[0]
            name = r.get("customer") or ""
            full_address = r.get("full_address") or ""
            province = r.get("province") or ""
            zip_ = str(r.get("zip") or "")
    except Exception as e:
        print(f"[customer-lookup] order error: {e}")
    try:
        c = sb.table("customers").select("name,display_name,address,province,zip").eq("phone", ph).limit(1).execute()
        if c.data:
            cc = c.data[0]
            if not name:         name = cc.get("name") or cc.get("display_name") or ""
            if not full_address: full_address = cc.get("address") or ""
            if not province:     province = cc.get("province") or ""
            if not zip_:         zip_ = str(cc.get("zip") or "")
    except Exception as e:
        print(f"[customer-lookup] customer error: {e}")
    # นับจำนวนออเดอร์เก่า (ให้ admin รู้ว่าลูกค้าเก่า)
    order_count = 0
    try:
        cnt = sb.table("orders").select("order_id", count="exact").eq("phone", ph).execute()
        order_count = cnt.count or 0
    except Exception:
        pass
    return {
        "found": bool(name or full_address),
        "name": name, "full_address": full_address,
        "province": province, "zip": zip_, "order_count": order_count,
    }


class VipUpdateRequest(BaseModel):
    id:               Optional[int] = None
    phone:            Optional[str] = None
    vip_discount_pct: int = 0

@app.post("/admin/customers/vip")
async def set_customer_vip(body: VipUpdateRequest, x_api_key: str = Header(default="")):
    """ตั้ง/แก้ % ส่วนลด VIP ของลูกค้าหนึ่งคน (0-100, 0 = ยกเลิก VIP)"""
    check_admin_key(x_api_key)
    pct = int(body.vip_discount_pct or 0)
    if pct < 0 or pct > 100:
        raise HTTPException(status_code=400, detail="vip_discount_pct ต้องอยู่ระหว่าง 0-100")
    sb = get_supabase()
    if body.id is not None:
        col, val = "id", body.id
    elif body.phone:
        col, val = "phone", body.phone.strip()
    else:
        raise HTTPException(status_code=400, detail="ต้องระบุ id หรือ phone")
    res = sb.table("customers").update({"vip_discount_pct": pct}).eq(col, val).execute()
    if not res.data:
        raise HTTPException(status_code=404, detail="ไม่พบลูกค้า")
    return {"success": True, "vip_discount_pct": pct}


def _barcodes_in_system(sb, barcodes):
    """คืน set ของเลขพัสดุที่ 'มีจริงในระบบร้าน' (shipments.barcode หรือ shipping.tracking)
    คืน None ถ้า query DB error → ให้ caller fail-open (ไม่บล็อกลูกค้าจริงตอน DB สะอึก)"""
    if not barcodes:
        return set()
    found = set()
    try:
        r1 = sb.table("shipments").select("barcode").in_("barcode", barcodes).execute()
        for row in (r1.data or []):
            if row.get("barcode"):
                found.add(row["barcode"].upper())
        r2 = sb.table("shipping").select("tracking").in_("tracking", barcodes).execute()
        for row in (r2.data or []):
            if row.get("tracking"):
                found.add(row["tracking"].upper())
    except Exception as e:
        print(f"[track] เช็ค DB error: {e}")
        return None
    return found


@app.get("/track/{barcode}")
async def track_single(barcode: str):
    """เช็คสถานะพัสดุ 1 ชิ้น (real-time) — เฉพาะเลขที่มีในระบบร้าน (กันเช็คเลขคนอื่น/มั่ว)"""
    bc = barcode.upper().strip()
    if not bc:
        raise HTTPException(status_code=400, detail="กรุณาระบุเลขพัสดุ")
    sb = get_supabase()
    found = _barcodes_in_system(sb, [bc])
    if found is not None and bc not in found:
        return {"barcode": bc, "status": "not_found", "status_th": "ไม่พบเลขพัสดุในระบบร้าน"}
    return await fetch_tracking(bc)


@app.post("/track/bulk")
async def track_bulk(body: BulkRequest):
    """เช็คสถานะพัสดุหลายชิ้นพร้อมกัน (real-time, สูงสุด 20)
    เช็คทุกเลขว่าอยู่ในระบบร้านจริงก่อนเสมอ — กันคนใช้เราเป็นตัวเช็คพัสดุฟรี/เลขมั่ว
    """
    barcodes = [b.upper().strip() for b in body.barcodes if b.strip()]
    if not barcodes:
        raise HTTPException(status_code=400, detail="กรุณาระบุ barcodes")
    if len(barcodes) > 20:
        raise HTTPException(status_code=400, detail="ส่งได้สูงสุด 20 เลขต่อครั้ง")

    # เช็คทุกเลข (รวม Flash/Kerry/ไปรษณีย์) ว่าอยู่ในระบบร้านไหม
    sb = get_supabase()
    found = _barcodes_in_system(sb, barcodes)
    valid_barcodes = set(barcodes) if found is None else found  # DB error → fail-open

    output = []
    valid_to_fetch = []
    for b in barcodes:
        if b in valid_barcodes:
            valid_to_fetch.append(b)
        else:
            # เลขไม่อยู่ในระบบร้าน — ไม่เรียก API ขนส่ง
            output.append({
                "barcode": b,
                "status": "not_found",
                "status_th": "ไม่พบเลขพัสดุในระบบ",
            })

    if valid_to_fetch:
        tasks   = [fetch_tracking(b) for b in valid_to_fetch]
        results = await asyncio.gather(*tasks, return_exceptions=True)
        for barcode, result in zip(valid_to_fetch, results):
            if isinstance(result, Exception):
                output.append({"barcode": barcode, "status": "error", "error": str(result)})
            else:
                output.append(result)

    return {"results": output, "total": len(output)}


@app.post("/shipments/add")
async def add_shipments(body: AddShipmentsRequest):
    """เพิ่ม tracking numbers เข้า database (cron จะเช็คอัตโนมัติ)"""
    barcodes = [b.upper().strip() for b in body.barcodes if b.strip()]
    if not barcodes:
        raise HTTPException(status_code=400, detail="กรุณาระบุ barcodes")
    sb = get_supabase()
    rows = [{"barcode": b, "status": "pending", "is_done": False} for b in barcodes]
    # upsert — ถ้ามีอยู่แล้วไม่ทับ
    sb.table("shipments").upsert(rows, on_conflict="barcode", ignore_duplicates=True).execute()
    return {"added": len(barcodes), "barcodes": barcodes}


@app.get("/shipments")
async def list_shipments(is_done: Optional[bool] = None):
    """ดูรายการพัสดุทั้งหมด กรองด้วย ?is_done=false หรือ ?is_done=true"""
    sb    = get_supabase()
    query = sb.table("shipments").select("*").order("created_at", desc=True)
    if is_done is not None:
        query = query.eq("is_done", is_done)
    rows = query.execute()
    return {"shipments": rows.data, "total": len(rows.data or [])}


@app.post("/shipments/check-now")
async def check_now():
    """trigger cron ทันที ไม่ต้องรอ 3 ชั่วโมง"""
    try:
        await run_cron()
    except Exception as e:
        # ไม่โยน 500 ให้แอดมิน — cron เช็คพัสดุรายตัวมี guard อยู่แล้ว เคสนี้คือสะดุดก่อนเข้าลูป
        print(f"[check-now] run_cron error: {e}")
        return {"message": "เช็คสถานะไม่สำเร็จชั่วคราว (ระบบสะดุด) กรุณาลองใหม่อีกครั้ง", "ok": False}
    return {"message": "กำลังเช็คสถานะ... ดูผลได้ที่ /shipments", "ok": True}


class CancelShipmentsRequest(BaseModel):
    barcodes: list[str]

@app.post("/shipments/cancel")
async def cancel_shipments(body: CancelShipmentsRequest, x_api_key: str = Header(default="")):
    """เคลียร์เลขพัสดุที่ค้าง (เช่น ลูกค้ายกเลิกออเดอร์ใน Shopee เลขเลยไม่เคยถูกสแกน)
    → mark 'ยกเลิก' + is_done=true : หลุดจากรายการ 'ยังไม่สำเร็จ' และ cron หยุดตามเช็ค
    ไม่ลบทิ้ง เก็บประวัติไว้"""
    check_admin_key(x_api_key)
    bcs = [str(b).strip() for b in (body.barcodes or []) if b and str(b).strip()]
    if not bcs:
        raise HTTPException(status_code=400, detail="ไม่มีเลขพัสดุ")
    sb = get_supabase()
    sb.table("shipments").update({
        "status":          "cancelled",
        "status_th":       "ยกเลิก",
        "is_done":         True,
        "last_checked_at": datetime.utcnow().isoformat(),
    }).in_("barcode", bcs).execute()
    return {"cancelled": bcs, "count": len(bcs)}


# ---- Import Excel ----
from fastapi import UploadFile, File
import io
import pandas as pd

def safe_date(v):
    if v is None:
        return None
    try:
        if pd.isna(v):
            return None
    except:
        pass
    # ถ้าเป็น datetime/date/Timestamp อยู่แล้ว → format ตรง ไม่ต้องเดา
    if isinstance(v, (datetime, date, pd.Timestamp)):
        return pd.Timestamp(v).strftime("%Y-%m-%d")
    s = str(v).strip()
    # รูปแบบ ISO 'YYYY-MM-DD' (อาจมีเวลาต่อท้าย) — ชัดเจน parse ตรง ห้ามใช้ dayfirst
    # (dayfirst=True เจอ ISO จะสลับเดือน/วัน เช่น 2026-08-03 -> 2026-03-08)
    m = re.match(r"^(\d{4})-(\d{1,2})-(\d{1,2})", s)
    if m:
        y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
        if 1 <= mo <= 12 and 1 <= d <= 31:
            return f"{y:04d}-{mo:02d}-{d:02d}"
    # fallback: รูปแบบเดิม DD/MM/YYYY (ไทย) — ใช้ dayfirst=True
    try:
        ts = pd.to_datetime(s, dayfirst=True)
        if pd.isna(ts):
            return None
        return ts.strftime("%Y-%m-%d")
    except:
        return None

def safe_val(v):
    if v is None:
        return None
    try:
        if pd.isna(v):
            return None
    except:
        pass
    return v

class TestSMSRequest(BaseModel):
    phone: str
    message: str = "VeLA Cold Brew: ทดสอบระบบ SMS ✓"

# ---- Admin Auth ----
import hmac, hashlib, base64

ADMIN_API_KEY  = os.getenv("ADMIN_API_KEY", "")
ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD", "")
# secret สำหรับเซ็น session token — ใช้ ADMIN_SECRET ถ้ามี ไม่งั้น fallback เป็น ADMIN_API_KEY
_ADMIN_SECRET  = (os.getenv("ADMIN_SECRET") or ADMIN_API_KEY or "").encode()
ADMIN_TOKEN_TTL = int(os.getenv("ADMIN_TOKEN_TTL", str(8 * 3600)))  # อายุ token (วินาที)

def _hmac_eq(a: str, b: str) -> bool:
    """เทียบสตริงแบบ constant-time ที่ทนอักขระ non-ASCII
    (hmac.compare_digest กับ str จะ throw TypeError ถ้ามีอักขระ >127 เช่นพิมพ์ไทยติดมา)
    encode เป็น bytes ก่อนเทียบ → ผลลัพธ์เป็น "ไม่ตรง" แทนที่จะพัง 500"""
    try:
        return hmac.compare_digest((a or "").encode("utf-8"), (b or "").encode("utf-8"))
    except Exception:
        return False

def _make_admin_token(exp: int) -> str:
    """สร้าง signed session token: v1.<exp>.<hmac>  (stateless ไม่ต้องเก็บ DB)"""
    msg = f"v1.{exp}".encode()
    sig = hmac.new(_ADMIN_SECRET, msg, hashlib.sha256).digest()
    sig_b64 = base64.urlsafe_b64encode(sig).decode().rstrip("=")
    return f"v1.{exp}.{sig_b64}"

def _verify_admin_token(tok: str) -> bool:
    """ตรวจ session token: รูปแบบถูก + ยังไม่หมดอายุ + ลายเซ็นตรง"""
    if not tok or not _ADMIN_SECRET:
        return False
    parts = tok.split(".")
    if len(parts) != 3 or parts[0] != "v1":
        return False
    try:
        exp = int(parts[1])
    except ValueError:
        return False
    if exp < int(time.time()):
        return False
    expected = _make_admin_token(exp)
    return _hmac_eq(tok, expected)

def check_admin_key(request_key: str):
    """ตรวจ admin credential — รับได้ทั้ง signed session token (จากหน้าเว็บ)
    หรือ static ADMIN_API_KEY (server-to-server). fail-closed."""
    if request_key and _verify_admin_token(request_key):
        return
    if ADMIN_API_KEY and _hmac_eq(request_key or "", ADMIN_API_KEY):
        return
    raise HTTPException(status_code=401, detail="Unauthorized")


class AdminLoginBody(BaseModel):
    password: str

@app.post("/admin/login")
def admin_login(body: AdminLoginBody):
    """ล็อกอิน admin — ตรวจรหัสผ่านฝั่ง server แล้วออก session token (ไม่ส่ง key จริงไป browser)"""
    if not ADMIN_PASSWORD:
        # ยังไม่ตั้งรหัส — กันไม่ให้ล็อกอินได้เลย (fail-closed)
        raise HTTPException(status_code=503, detail="ยังไม่ได้ตั้งค่า ADMIN_PASSWORD บนเซิร์ฟเวอร์")
    if not _ADMIN_SECRET:
        raise HTTPException(status_code=503, detail="ยังไม่ได้ตั้งค่า ADMIN_SECRET/ADMIN_API_KEY บนเซิร์ฟเวอร์")
    if not _hmac_eq(body.password, ADMIN_PASSWORD):
        raise HTTPException(status_code=401, detail="รหัสผ่านไม่ถูกต้อง")
    exp = int(time.time()) + ADMIN_TOKEN_TTL
    return {"token": _make_admin_token(exp), "expires_at": exp}


class TestLineRequest(BaseModel):
    line_user_id: str
    message: str = "VeLA Cold Brew: ทดสอบ LINE notification 🐰"

@app.post("/admin/test-line")
async def test_line(body: TestLineRequest, x_api_key: str = Header(default="")):
    """ทดสอบส่ง LINE message"""
    check_admin_key(x_api_key)
    success = await send_line_notify(body.line_user_id, body.message)
    return {"success": success, "line_user_id": body.line_user_id}


@app.post("/admin/test-sms")
async def test_sms(body: TestSMSRequest):
    """ทดสอบส่ง SMS ไปที่เบอร์ที่ระบุ"""
    success = await send_sms(body.phone, body.message)
    return {
        "success": success,
        "phone": body.phone,
        "message": body.message,
    }


@app.post("/admin/import-preview")
async def import_preview(x_api_key: str = Header(default=""), file: UploadFile = File(...)):
    """Dry-run: อ่านไฟล์ Excel (sheet Orders) แล้วคืน 'แต้มที่จะได้ต่อออเดอร์' โดย "ไม่เขียนอะไรลง DB"
    ให้ admin ตรวจก่อน import จริง (กันพลาด) · ตัวที่ขึ้น unknown = parser หาขนาดไม่ได้ → แก้ sku_volume"""
    check_admin_key(x_api_key)
    if not (file.filename or "").endswith((".xlsx", ".xls")):
        raise HTTPException(status_code=400, detail="รองรับเฉพาะไฟล์ .xlsx หรือ .xls เท่านั้น")
    content = await file.read()
    buf = io.BytesIO(content)
    xl = pd.ExcelFile(buf)
    if "Orders" not in xl.sheet_names:
        raise HTTPException(status_code=400, detail="ไม่พบ sheet 'Orders' ในไฟล์นี้")
    buf.seek(0)
    df = pd.read_excel(buf, sheet_name="Orders")
    sb = get_supabase()
    items = []
    total_pts = 0.0
    unknown_set: dict = {}
    seen = set()
    for _, r in df.iterrows():
        oid = safe_val(r.get("Order ID"))
        if not oid or str(oid) in seen:
            continue
        seen.add(str(oid))
        sku = safe_val(r.get("SKU")) or ""
        pts, ml, unk = points_for_order(sb, sku)
        total_pts += pts
        for u in unk:
            unknown_set[u] = unknown_set.get(u, 0) + 1
        items.append({
            "order_id": str(oid),
            "customer": safe_val(r.get("Customer")),
            "channel":  safe_val(r.get("Channel")),
            "status":   safe_val(r.get("Status")),
            "sku":      sku,
            "qty":      int(r["Qty"]) if pd.notna(r.get("Qty")) else None,
            "points":   pts,
            "ml":       ml,
            "unknown":  unk,
        })
    return {
        "count":        len(items),
        "total_points": round(total_pts, 1),
        "unknown":      [{"name": k, "count": v} for k, v in sorted(unknown_set.items(), key=lambda x: -x[1])],
        "items":        items,
    }


@app.post("/admin/import")
async def import_excel(x_api_key: str = Header(default=""), file: UploadFile = File(...)):
    """รับไฟล์ Excel แล้ว import orders + shipping + shipments เข้า Supabase"""
    if not file.filename.endswith(('.xlsx', '.xls')):
        raise HTTPException(status_code=400, detail="รองรับเฉพาะไฟล์ .xlsx หรือ .xls เท่านั้น")

    content = await file.read()
    buf = io.BytesIO(content)

    # โหลด sheets ที่มีอยู่
    xl = pd.ExcelFile(buf)
    available = xl.sheet_names

    def read_sheet(name):
        if name in available:
            buf.seek(0)
            return pd.read_excel(buf, sheet_name=name)
        return None

    df_orders      = read_sheet("Orders")
    df_shipping    = read_sheet("Shipping")
    df_accounting  = read_sheet("Accounting")
    df_summary     = read_sheet("Daily Summary")

    if df_orders is None and df_shipping is None:
        raise HTTPException(status_code=400, detail=f"ไม่พบ sheet Orders หรือ Shipping ในไฟล์นี้")

    sb = get_supabase()
    stats = {"orders": 0, "shipping": 0, "tracking_added": 0, "accounting": 0, "daily_summary": 0, "points": 0, "tracking_list": []}

    # ---- Import Orders ----
    order_rows = []
    for _, r in df_orders.iterrows():
        order_id = safe_val(r.get("Order ID"))
        if not order_id:
            continue
        order_rows.append({
            "order_id":     str(order_id),
            "order_date":   safe_date(r.get("Order Date")),
            "ship_date":    safe_date(r.get("Ship Date")),
            "customer":     safe_val(r.get("Customer")),
            "phone":        (lambda p: p.zfill(10) if p.isdigit() and len(p) < 10 else p)(str(int(float(safe_val(r.get("Phone")))) if safe_val(r.get("Phone")) and str(safe_val(r.get("Phone"))).replace('.','').isdigit() else safe_val(r.get("Phone")) or "")),
            "province":     safe_val(r.get("Province")),
            "zip":          str(safe_val(r.get("ZIP")) or ""),
            "full_address": safe_val(r.get("Full Address")),
            "note":         safe_val(r.get("Note")),
            "sku":          safe_val(r.get("SKU")),
            "qty":          int(r["Qty"]) if pd.notna(r.get("Qty")) else None,
            "channel":      safe_val(r.get("Channel")),
            "status":       safe_val(r.get("Status")),
        })

    # deduplicate order_id ในกรณีซ้ำในไฟล์เดียวกัน
    seen_orders = {}
    for row in order_rows:
        if row["order_id"]:
            seen_orders[row["order_id"]] = row
    order_rows = list(seen_orders.values())
    for i in range(0, len(order_rows), 50):
        sb.table("orders").upsert(order_rows[i:i+50], on_conflict="order_id").execute()
    stats["orders"] = len(order_rows)

    # ---- point_ledger: สะสมแต้ม "เฉพาะออเดอร์ในระบบเว็บตัวเอง" เท่านั้น ----
    # ออเดอร์ Shopee (channel != web) ไม่ให้แต้ม ตามนโยบายร้าน
    point_rows = []
    skipped_no_date = 0
    skipped_unpaid  = 0
    for row in order_rows:
        if (row.get("channel") or "shopee") != "web":
            continue  # ข้าม Shopee — ไม่สะสมแต้ม
        if row.get("status") != "ชำระแล้ว":
            skipped_unpaid += 1
            continue  # ให้ point เฉพาะ order ที่ชำระเงินแล้วเท่านั้น
        phone = row.get("phone")
        if not phone:
            continue  # point_ledger ต้องมีเบอร์โทร ข้ามถ้าไม่มี
        order_date = row.get("order_date")
        if not order_date:
            # safe_date() อาจ return None ถ้าวันที่ใน Excel ผิดรูปแบบ/ว่าง
            # point_ledger.order_date เป็น NOT NULL — ข้ามแถวนี้ ไม่ให้พังทั้ง batch
            skipped_no_date += 1
            continue
        ml = parse_shopee_sku_ml(row.get("sku") or "")
        point_rows.append({
            "order_id":   row["order_id"],
            "phone":      phone,
            "customer":   row.get("customer"),
            "channel":    row.get("channel") or "shopee",
            "ml_total":   ml,
            "points":     ml / 100,
            "order_date": order_date,
        })
    if point_rows:
        for i in range(0, len(point_rows), 50):
            sb.table("point_ledger").upsert(point_rows[i:i+50], on_conflict="order_id").execute()
    stats["points"] = len(point_rows)

    # เฟส 2: ให้แต้มออเดอร์ที่ "ส่งถึงแล้ว" ทุกช่องทาง (รวม Shopee) — idempotent ใช้ points_for_order
    # ครอบคลุม Shopee ที่ import มาแบบ delivered แล้ว (ที่ cron tracking ไม่ได้ trigger)
    awarded_delivered = 0
    reversed_cnt = 0
    for row in order_rows:
        st = row.get("status")
        if st == "จัดส่งสำเร็จ":
            if _award_points_delivered(sb, row["order_id"]) > 0:
                awarded_delivered += 1
        elif st == "ตีกลับ":   # ตีกลับ → หักแต้มคืน (idempotent)
            if _reverse_points(sb, row["order_id"], "พัสดุตีกลับ") > 0:
                reversed_cnt += 1
    stats["points_delivered"] = awarded_delivered
    stats["points_reversed"]  = reversed_cnt
    if skipped_no_date:
        print(f"[point_ledger] ข้าม {skipped_no_date} order ที่ไม่มี order_date ที่ถูกต้อง")
    if skipped_unpaid:
        print(f"[point_ledger] ข้าม {skipped_unpaid} order ที่ยังไม่ชำระเงิน (จะได้ point ตอน import รอบหน้าถ้าสถานะอัปเดตเป็นชำระแล้ว)")

    # ---- Import Shipping ----
    shipping_rows = []
    tracking_to_add = []

    for _, r in df_shipping.iterrows():
        # ข้ามแถว TOTAL หรือแถวที่ไม่มี Order ID
        order_id_raw = str(r.get("Order ID") or "").strip()
        if not order_id_raw or order_id_raw.upper() == "TOTAL" or order_id_raw == "nan":
            continue
        carrier_raw = str(r.get("Carrier") or "").strip()
        cu = carrier_raw.upper()
        if "FLASH" in cu:
            carrier = "Flash Express"
        elif "SABUY" in cu:
            carrier = "POST SABUY"
        elif "THAI" in cu or "POST" in cu or "EMS" in cu or "ไปรษณี" in carrier_raw:
            carrier = "Thaipost"              # Thailand Post / ไปรษณีย์ไทย
        elif "KEX" in cu or "KERRY" in cu:
            carrier = "KEX Express"
        elif "OWN" in cu or "SELLER" in cu:
            carrier = "Seller Own Fleet"
        else:
            carrier = carrier_raw

        weight = r.get("Weight (g)") or r.get("Weight(g)")
        cost   = r.get("Shipping Cost (฿)") or r.get("Shipping Cost(฿)")
        tracking = safe_val(r.get("Tracking"))

        shipping_rows.append({
            "order_id":      str(safe_val(r.get("Order ID")) or ""),
            "ship_date":     safe_date(r.get("Ship Date")),
            "carrier":       carrier,
            "tracking":      str(tracking) if tracking else None,
            "weight_g":      int(float(str(weight).replace(",",""))) if pd.notna(weight) and str(weight).strip() not in ["", "-", "N/A"] else None,
            "shipping_cost": float(str(cost).replace(",","")) if pd.notna(cost) and str(cost).strip() not in ["", "-", "N/A"] else None,
        })

        # เก็บ tracking ที่ต้องให้ cron เช็ค — ทุกขนส่งที่มีเลขจริง (Flash TH / KEX SXF / POST JM)
        # ยกเว้น Seller Own Fleet (tracking = "-")
        if tracking and str(tracking).strip() and str(tracking).strip() != "-":
            tracking_to_add.append(str(tracking).strip().upper())

    # กรองเฉพาะ row ที่มี order_id จริงๆ
    shipping_rows = [r for r in shipping_rows if r.get("order_id") and r["order_id"].strip()]

    # กัน FK error (23503): shipping.order_id ต้องมีอยู่จริงในตาราง orders
    # order_id ที่ valid = ออเดอร์ที่เพิ่ง import รอบนี้ + ที่มีอยู่แล้วใน DB
    valid_oids = {row["order_id"] for row in order_rows if row.get("order_id")}
    ship_oids  = list({r["order_id"] for r in shipping_rows})
    missing    = [o for o in ship_oids if o not in valid_oids]
    for i in range(0, len(missing), 100):
        chunk = missing[i:i+100]
        try:
            res = sb.table("orders").select("order_id").in_("order_id", chunk).execute()
            for row in (res.data or []):
                valid_oids.add(row["order_id"])
        except Exception as e:
            print(f"[shipping] เช็ค order_id ใน DB ไม่ได้: {e}")
    skipped_ship  = [r["order_id"] for r in shipping_rows if r["order_id"] not in valid_oids]
    shipping_rows = [r for r in shipping_rows if r["order_id"] in valid_oids]
    if skipped_ship:
        stats["shipping_skipped"] = skipped_ship
        print(f"[shipping] ข้าม {len(skipped_ship)} แถว — order_id ไม่มีในตาราง orders: {skipped_ship}")

    for i in range(0, len(shipping_rows), 50):
        sb.table("shipping").upsert(shipping_rows[i:i+50], on_conflict="tracking", ignore_duplicates=True).execute()
    stats["shipping"] = len(shipping_rows)

    # ---- เพิ่ม Tracking เข้า Shipments ----
    if tracking_to_add:
        shipment_rows = [{"barcode": t, "status": "pending", "is_done": False} for t in tracking_to_add]
        sb.table("shipments").upsert(shipment_rows, on_conflict="barcode", ignore_duplicates=True).execute()
        stats["tracking_added"] = len(tracking_to_add)
        stats["tracking_list"]  = tracking_to_add

    # ---- Import Accounting ----
    if df_accounting is not None:
        acc_rows = []
        for _, r in df_accounting.iterrows():
            order_id = safe_val(r.get("Order ID"))
            if not order_id:
                continue
            def safe_num(v):
                try:
                    return float(v) if pd.notna(v) else None
                except:
                    return None
            def get_col(r, *names):
                for n in names:
                    v = r.get(n)
                    if v is not None and not (isinstance(v, float) and pd.isna(v)):
                        return v
                return None
            acc_rows.append({
                "order_id":    str(order_id),
                "order_date":  safe_date(r.get("Order Date")),
                "customer":    safe_val(r.get("Customer")),
                "revenue":     safe_num(get_col(r, "Revenue (฿)", "Revenue(฿)", "Revenue")),
                "shopee_net":  safe_num(get_col(r, "Shopee Net (฿)", "Shopee Net(฿)", "Shopee Net")),
                "shopee_fee":  safe_num(get_col(r, "Shopee Fee (฿)", "Shopee Fee(฿)", "Shopee Fee", "Fee(฿)", "Fee")),
                "shipping":    safe_num(get_col(r, "Shipping (฿)", "Shipping(฿)", "Shipping")),
                "coffee_cost": safe_num(get_col(r, "Coffee Cost (฿)", "Coffee Cost(฿)", "Coffee Cost")),
                "packaging":   safe_num(get_col(r, "Packaging (฿)", "Packaging(฿)", "Packaging")),
                "other":       safe_num(r.get("Other")) or 0,
                "net_profit":  safe_num(get_col(r, "Net Profit (฿)", "Net Profit(฿)", "Net Profit")),
                "note":        safe_val(r.get("Note")),
            })
        if acc_rows:
            sb.table("accounting").upsert(acc_rows, on_conflict="order_id").execute()
            stats["accounting"] = len(acc_rows)

    # ---- Import Daily Summary ----
    if df_summary is not None:
        sum_rows = []
        for _, r in df_summary.iterrows():
            ship_date = safe_date(r.get("Ship Date"))
            raw_date = str(r.get("Ship Date") or "").strip()
            if not ship_date or raw_date.upper() == "TOTAL" or not raw_date:
                continue
            def safe_num(v):
                try:
                    return float(v) if pd.notna(v) else None
                except:
                    return None
            def get_col(r, *names):
                for n in names:
                    v = r.get(n)
                    if v is not None and not (isinstance(v, float) and pd.isna(v)):
                        return v
                return None
            sum_rows.append({
                "ship_date":     ship_date,
                "orders":        int(r["Orders"]) if pd.notna(r.get("Orders")) else None,
                "units":         int(r["Units"]) if pd.notna(r.get("Units")) else None,
                "revenue":       safe_num(get_col(r, "Revenue (฿)", "Revenue(฿)", "Revenue")),
                "shopee_net":    safe_num(get_col(r, "Shopee Net (฿)", "Shopee Net(฿)", "Shopee Net")),
                "fee":           safe_num(get_col(r, "Fee (฿)", "Fee(฿)", "Fee")),
                "shipping":      safe_num(get_col(r, "Shipping (฿)", "Shipping(฿)", "Shipping")),
                "coffee_cost":   safe_num(get_col(r, "Coffee Cost (฿)", "Coffee Cost(฿)", "Coffee Cost")),
                "packaging":     safe_num(get_col(r, "Packaging (฿)", "Packaging(฿)", "Packaging")),
                "net_profit":    safe_num(get_col(r, "Net Profit (฿)", "Net Profit(฿)", "Net Profit")),
                "margin_pct":    (lambda v: round(v * 100, 2) if v is not None and v < 1 else v)(safe_num(get_col(r, "Margin %", "Margin%"))),
                "avg_per_order": safe_num(get_col(r, "Avg/Order (฿)", "Avg/Order(฿)", "Avg/Order")),
            })
        if sum_rows:
            # deduplicate โดยเอา ship_date ล่าสุดในกรณีซ้ำ
            seen = {}
            for row in sum_rows:
                seen[row["ship_date"]] = row
            sum_rows = list(seen.values())
            sb.table("daily_summary").upsert(sum_rows, on_conflict="ship_date").execute()
            stats["daily_summary"] = len(sum_rows)

    return {
        "success": True,
        "filename": file.filename,
        "imported": stats,
        "message": f"Import สำเร็จ — {stats['orders']} orders, {stats['shipping']} shipping, {stats['tracking_added']} tracking, {stats['accounting']} accounting, {stats['daily_summary']} daily summary, {stats['points']} point records"
    }


# ---- Create Web Order ----
class OrderItem(BaseModel):
    sku: str
    qty: int
    price: float
    name: str

class CreateOrderRequest(BaseModel):
    order_id:             str
    customer:             str
    phone:                str
    full_address:         str
    province:             str
    zip:                  str
    note:                 Optional[str] = ""
    items:                list[OrderItem]
    total:                float
    channel:              str = "web"
    status:               str = "รอชำระเงิน"
    first_order_discount: bool = False  # ส่วนลด 50% ครั้งแรก (backend คำนวณจริงเอง)
    subtotal:             Optional[float] = None  # ยอดก่อนหักส่วนลด (อ้างอิง — backend คำนวณจาก items เอง)
    preferred_carrier:    Optional[str] = None  # ขนส่งที่ลูกค้าเลือก: "thailand_post" | "kex"
    line_user_id:         Optional[str] = None  # ถ้า login LINE — ใช้ส่งแจ้งเตือนรับออเดอร์ทาง LINE
    account_phone:        Optional[str] = None  # เบอร์บัญชีคนที่ login (LINE/OTP) — ใช้ผูกแต้มเข้าบัญชีคนสั่ง
    # UTM tracking — มาจากไหน (โฆษณา/แคมเปญ) ส่งมาจากหน้าเว็บตอน checkout
    utm_source:           Optional[str] = None
    utm_medium:           Optional[str] = None
    utm_campaign:         Optional[str] = None
    utm_content:          Optional[str] = None
    utm_term:             Optional[str] = None
    referrer:             Optional[str] = None
    landing_page:         Optional[str] = None
    ref_code:             Optional[str] = None  # โค้ดผู้แนะนำ (referral) — จับจาก ?ref= เก็บใน localStorage
    oppref:               Optional[str] = None  # ChatGPT Ads click id (cookie __oppref) — ใช้ยิง Conversions API
    obref:                Optional[str] = None  # ChatGPT Ads click id ระยะยาว (cookie __obref)

def sku_code_to_ml(sku_code: str) -> int:
    """แปลง SKU code (เช่น ORIGINAL-200, KYOHO, ORIGINAL) เป็น ml — ใช้กับ order จากเว็บเท่านั้น"""
    code = (sku_code or "").upper().strip()
    if code.endswith("-200"):
        return 200
    if code in ("KYOHO", "GESHA"):
        return 200
    return 1000  # Cold Brew ขนาดมาตรฐาน 1L


def parse_shopee_sku_ml(sku_str: str) -> int:
    """
    คำนวณ ml รวมจาก SKU string ของ order ที่ import จาก Excel (Shopee)
    รองรับรูปแบบอิสระ เช่น "Original 1L x1, Honey 200ml x1" / "Dark 1L" / "Original 1L / Fruity 1L"
    ตัด RTD ออกทั้งหมด (ไม่ได้ point)
    ทดสอบแล้วกับ SKU จริง 100 รายการจากระบบ
    """
    if not sku_str:
        return 0

    items = re.split(r'[,+/]', sku_str)
    total_ml = 0
    for item in items:
        item = item.strip()
        if not item:
            continue

        # ตัด RTD ออกทั้งหมด (ไม่สนตัวพิมพ์ใหญ่เล็ก, ไม่สนขีดล่าง)
        if re.search(r'rtd', item, re.IGNORECASE):
            continue

        # หาขนาดที่ระบุไว้ชัดเจน: 1L หรือ 200ml
        size_match = re.search(r'(\d+)\s*(ml|l)\b', item, re.IGNORECASE)
        if size_match:
            size_num  = int(size_match.group(1))
            size_unit = size_match.group(2).lower()
            ml = size_num * 1000 if size_unit == 'l' else size_num
        else:
            # ไม่มีขนาดระบุ -> Cold Drip/Gesha/Kyoho/ขนาดทดลอง default 200ml, อื่นๆ default 1L
            if re.search(r'cold\s*drip|gesha|kyoho|ขนาดทดลอง', item, re.IGNORECASE):
                ml = 200
            else:
                ml = 1000

        qty_match = re.search(r'x\s*(\d+)\b', item, re.IGNORECASE)
        qty = int(qty_match.group(1)) if qty_match else 1

        total_ml += ml * qty

    return total_ml


# ============================================================
#  แต้มสะสม เฟส 1 — SKU → ml ผ่านตาราง sku_volume (admin แก้ได้) + parser รองรับฟอร์แมต Shopee จริง
#  additive: ยังไม่เปลี่ยน _award_points ของเดิม (เฟส 2 ค่อยสลับพร้อม backfill)
#  รองรับ: qty ด้วย × หรือ x · ตัวคั่น + , / · ชุดทดลอง (200ml ต่อรส) · RTD (คิดตาม ml) ·
#          วงเล็บหมายเหตุ (ตัดทิ้ง) · ตัวย่อรส (Hon/Nut/Fru) · cold drip = 200ml
# ============================================================
_SKU_VOLUME_CACHE = {"at": 0.0, "map": {}}

def _nfc(x: str) -> str:
    return unicodedata.normalize("NFC", x or "")

_P_CHUD = _nfc("ชุดทดลอง")   # ชุดทดลอง (trial set)
_P_TOD  = _nfc("ทดลอง")      # ทดลอง / ขนาดทดลอง

# รส + ตัวย่อ (เรียงยาว→สั้น กัน match ผิด) → ชื่อรสมาตรฐาน
_FLAVOR_ALIASES = [
    ("lap lae", "laplae"), ("นัทตี้", "nutty"), ("ลับแล", "laplae"), ("nutty milk", "nutty"),
    ("original", "original"), ("ori", "original"),
    ("dark", "dark"), ("dar", "dark"),
    ("honey", "honey"), ("hon", "honey"),
    ("fruity", "fruity"), ("fruit", "fruity"), ("fru", "fruity"),
    ("nutty", "nutty"), ("nut", "nutty"),
    ("kyoho", "kyoho"), ("gesha", "gesha"), ("laplae", "laplae"),
]

def _norm_sku_key(s: str) -> str:
    return re.sub(r"\s+", " ", _nfc(s).strip().lower())

def _detect_flavor(low: str):
    for alias, fl in _FLAVOR_ALIASES:
        if " " in alias or not alias.isascii():
            if alias in low:
                return fl
        elif re.search(r"(?<![a-z])" + re.escape(alias) + r"(?![a-z])", low):
            return fl
    return None

def _parse_size_ml(low: str):
    m = re.search(r"(\d+(?:\.\d+)?)\s*(ml|l|มล|ลิตร)\b", low)
    if not m:
        return None
    num, unit = float(m.group(1)), m.group(2)
    return int(num * 1000) if unit in ("l", "ลิตร") else int(num)

def _load_sku_volume(sb) -> dict:
    """map sku_key(lower,nfc) -> ml จากตาราง sku_volume (cache 60 วิ) · ว่างถ้ายังไม่รัน migration"""
    if (time.time() - _SKU_VOLUME_CACHE["at"]) < 60 and _SKU_VOLUME_CACHE["map"]:
        return _SKU_VOLUME_CACHE["map"]
    m = {}
    try:
        for r in (sb.table("sku_volume").select("sku_key,ml").execute().data or []):
            k = _norm_sku_key(r.get("sku_key"))
            if k:
                m[k] = int(r.get("ml") or 0)
    except Exception as e:
        print(f"[sku_volume] load skip (migration?): {e}")
    _SKU_VOLUME_CACHE["at"] = time.time()
    _SKU_VOLUME_CACHE["map"] = m
    return m

def points_for_order(sb, sku_str: str):
    """คืน (points, ml_total, unknown[]) จาก sku string · อัตรา 100 ml = 1 แต้ม (1L = 10)
    ต่อ token: ขนาดในชื่อ → ทดลอง/cold drip (200) → รส (ชุดทดลอง=200/ปกติ=1L) → sku_volume (admin map) → unknown
    ทั้งสตริง match sku_volume ได้ด้วย (admin map สตริงแปลกๆ ทั้งก้อน) · RTD คิดตาม ml"""
    vol = _load_sku_volume(sb)
    s = _nfc(str(sku_str or "").strip())
    if not s:
        return (0.0, 0, [])
    if _norm_sku_key(s) in vol:   # admin map ทั้งสตริง
        ml = vol[_norm_sku_key(s)]
        return (round(ml / 100.0, 1), ml, [])
    # ชุดทดลอง: ถ้า "ทั้งก้อนเป็นชุดทดลอง" (ขึ้นต้นด้วย ชุดทดลอง/ทดลอง) → รสเปล่า = 200ml
    set_ml = None
    lead = s.lstrip()
    if lead.startswith(_P_CHUD) or lead.startswith(_P_TOD):
        mset = re.search(_P_CHUD + r"\s*(\d+)\s*ml", s)
        set_ml = int(mset.group(1)) if mset else 200
    t = s.replace("×", "x").replace("✕", "x")
    t = re.sub(r"\([^()]*\)", " ", t)   # ตัดวงเล็บหมายเหตุ เช่น (Honey Process) (4+1) (Ready listing)
    total_ml = 0
    unknown = []
    for raw in re.split(r"[+,/\n]", t):
        item = raw.strip()
        if not item:
            continue
        mq = re.search(r"x\s*(\d+)\s*$", item, re.IGNORECASE)
        qty  = int(mq.group(1)) if mq else 1
        name = (item[:mq.start()] if mq else item).strip()
        if not name:
            continue
        low = name.lower()
        key = _norm_sku_key(name)
        size = _parse_size_ml(low)
        if size is not None:
            total_ml += size * qty
            continue
        if _P_TOD in name:
            total_ml += 200 * qty    # ขนาดทดลอง = 200ml
            continue
        if "cold drip" in low or "cold-drip" in low:
            total_ml += 200 * qty    # cold drip = 200ml (Kyoho/Gesha/Lap Lae premium)
            continue
        fl = _detect_flavor(low)
        if fl is not None:
            base = 200 if fl in ("kyoho", "gesha") else (set_ml if set_ml else 1000)
            total_ml += base * qty
            continue
        if key in vol:   # admin map token แปลกๆ (fallback ท้ายสุด)
            total_ml += vol[key] * qty
            continue
        unknown.append(name)
    return (round(total_ml / 100.0, 1), total_ml, unknown)


class SkuVolumeBody(BaseModel):
    sku_key: str
    ml:      int
    label:   Optional[str] = None

@app.get("/admin/sku-volume")
async def admin_sku_volume_list(x_api_key: str = Header(default="")):
    """ดูตาราง SKU→ml ทั้งหมด (หน้า admin)"""
    check_admin_key(x_api_key)
    sb = get_supabase()
    try:
        res = sb.table("sku_volume").select("*").order("sku_key").execute()
        return {"items": res.data or []}
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"โหลด sku_volume ไม่ได้ (รัน migration?): {e}")

@app.post("/admin/sku-volume")
async def admin_sku_volume_upsert(body: SkuVolumeBody, x_api_key: str = Header(default="")):
    """เพิ่ม/แก้ SKU→ml (คีย์เก็บแบบ normalize lower)"""
    check_admin_key(x_api_key)
    key = _norm_sku_key(body.sku_key)
    if not key or int(body.ml) <= 0:
        raise HTTPException(status_code=400, detail="ต้องระบุ sku_key และ ml > 0")
    sb = get_supabase()
    sb.table("sku_volume").upsert(
        {"sku_key": key, "ml": int(body.ml), "label": body.label}, on_conflict="sku_key"
    ).execute()
    _SKU_VOLUME_CACHE["at"] = 0.0   # ล้าง cache ให้ผลมีผลทันที
    return {"success": True, "sku_key": key, "ml": int(body.ml)}

@app.delete("/admin/sku-volume")
async def admin_sku_volume_delete(sku_key: str, x_api_key: str = Header(default="")):
    check_admin_key(x_api_key)
    sb = get_supabase()
    sb.table("sku_volume").delete().eq("sku_key", _norm_sku_key(sku_key)).execute()
    _SKU_VOLUME_CACHE["at"] = 0.0
    return {"success": True}

@app.get("/admin/sku-unknown")
async def admin_sku_unknown(since: str = "2026-09-01", x_api_key: str = Header(default="")):
    """สแกนออเดอร์ตั้งแต่ since หา token ที่ยังไม่รู้ขนาด (ไม่อยู่ใน sku_volume/ไม่เข้าแพตเทิร์น)
    คืนรายการ + จำนวนครั้งที่พบ ให้ admin กรอก ml ใน sku_volume"""
    check_admin_key(x_api_key)
    sb = get_supabase()
    freq: dict = {}
    try:
        rows = sb.table("orders").select("sku").gte("order_date", since).limit(5000).execute().data or []
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"สแกนออเดอร์ไม่ได้: {e}")
    for o in rows:
        _, _, unknown = points_for_order(sb, o.get("sku") or "")
        for u in unknown:
            k = u.strip()
            if k:
                freq[k] = freq.get(k, 0) + 1
    items = [{"name": k, "count": v} for k, v in sorted(freq.items(), key=lambda x: -x[1])]
    return {"unknown": items, "count": len(items), "since": since}


# ---- ต้นทุน/บัญชี ออเดอร์เว็บ ----
COFFEE_COST_1L   = {"ORIGINAL": 89.0, "DARK": 75.60, "HONEY": 97.0, "FRUITY": 109.0, "NUTTY": 122.40}
COFFEE_COST_DRIP = {"GESHA": 61.20, "KYOHO": 61.20}  # cold drip 200ml

def _coffee_cost_per_unit(sku: str) -> float:
    s = (sku or "").upper().strip()
    if s in COFFEE_COST_1L:
        return COFFEE_COST_1L[s]
    if s in COFFEE_COST_DRIP:
        return COFFEE_COST_DRIP[s]
    if s.endswith("-200"):  # ขนาดทดลอง 200ml = ต้นทุนเมล็ด 1L / 8
        return round(COFFEE_COST_1L.get(s.replace("-200", ""), 0.0) / 8, 2)
    return 0.0

def _web_order_costs(items):
    """คืน (coffee_cost, packaging) จาก items ของออเดอร์เว็บ ตามสูตรต้นทุน+แพ็กเกจของร้าน"""
    coffee = 0.0
    qty_1l = 0
    qty_200 = 0
    for it in items:
        sku = (it.sku or "").upper().strip()
        coffee += _coffee_cost_per_unit(sku) * it.qty
        if sku.endswith("-200") or sku in ("KYOHO", "GESHA"):
            qty_200 += it.qty
        else:
            qty_1l += it.qty
    # packaging 1L: 1ชิ้น=11.70 | 2+ชิ้น=(qty×4.5)+(qty×3.9)+2
    pack_1l = 0.0 if qty_1l == 0 else (11.70 if qty_1l == 1 else qty_1l * 4.5 + qty_1l * 3.9 + 2)
    # packaging 200ml: 1ชิ้น=6.15 | 2+ชิ้น=(qty×2)+3.9+2
    pack_200 = 0.0 if qty_200 == 0 else (6.15 if qty_200 == 1 else qty_200 * 2 + 3.9 + 2)
    return round(coffee, 2), round(pack_1l + pack_200, 2)


def _costs_from_sku_string(sku_str: str):
    """คำนวณ (coffee_cost, packaging) จาก sku string ของออเดอร์เก่า (รูปแบบ 'ชื่อสินค้า xN, ...')
    ใช้ตอน backfill บัญชีย้อนหลัง — จับ flavor จากชื่อ + ดูขนาดจาก 'ขนาดทดลอง'/Cold Drip"""
    coffee = 0.0
    q1 = 0
    q2 = 0
    for seg in (sku_str or "").split(","):
        seg = seg.strip()
        if not seg:
            continue
        m = re.search(r'x\s*(\d+)', seg, re.IGNORECASE)
        qty = int(m.group(1)) if m else 1
        low = seg.lower()
        flavor = next((f for f in ("original", "dark", "honey", "nutty", "fruity", "kyoho", "gesha") if f in low), None)
        if not flavor:
            continue
        flavor = flavor.upper()
        is_200 = ("ขนาดทดลอง" in seg) or flavor in ("KYOHO", "GESHA")
        if flavor in ("KYOHO", "GESHA"):
            cpu = COFFEE_COST_DRIP.get(flavor, 0.0)
        elif is_200:
            cpu = round(COFFEE_COST_1L.get(flavor, 0.0) / 8, 2)
        else:
            cpu = COFFEE_COST_1L.get(flavor, 0.0)
        coffee += cpu * qty
        if is_200:
            q2 += qty
        else:
            q1 += qty
    pack_1l = 0.0 if q1 == 0 else (11.70 if q1 == 1 else q1 * 4.5 + q1 * 3.9 + 2)
    pack_200 = 0.0 if q2 == 0 else (6.15 if q2 == 1 else q2 * 2 + 3.9 + 2)
    return round(coffee, 2), round(pack_1l + pack_200, 2)


# ============================================================
#  Promo Engine — ระบบโปรโมชันยืดหยุ่น (GWP ก่อน; tier/free_ship ไว้อนาคต)
#  โปรเก็บในตาราง promotions (ตั้งค่าได้ ไม่ต้องแก้โค้ด)
#  backend เป็นตัวตัดสิน "ของแถม" จริงเสมอ — ไม่เชื่อค่าจาก frontend
#  (best-effort: ถ้ายังไม่รัน migration promotions ทุกฟังก์ชันคืนค่าว่าง ไม่พังระบบขาย)
# ============================================================
def _promo_parse_ts(s):
    from datetime import timezone
    try:
        s = str(s or "").strip()
        if not s:
            return None
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except Exception:
        return None

def _promo_in_window(p, now_dt):
    st = _promo_parse_ts(p.get("starts_at"))
    en = _promo_parse_ts(p.get("ends_at"))
    if st and now_dt < st:
        return False
    if en and now_dt > en:
        return False
    return True

def _active_promotions(sb, channel="web"):
    """คืนโปรที่ active + อยู่ในช่วงเวลา + (GWP) ยังมี gift_stock > 0 — เรียง priority มาก→น้อย"""
    from datetime import timezone
    try:
        res = sb.table("promotions").select("*").eq("active", True).execute()
    except Exception as e:
        print(f"[promo] load skipped (ยังไม่รัน migration?): {e}")
        return []
    now_dt = datetime.now(timezone.utc)
    out = []
    for p in (res.data or []):
        if not _promo_in_window(p, now_dt):
            continue
        chans = p.get("channels") or ["web", "line"]
        if channel and chans and channel not in chans:
            continue
        if p.get("type") == "gift_with_purchase":
            gs = p.get("gift_stock")
            if gs is not None and int(gs) <= 0:
                continue
        out.append(p)
    out.sort(key=lambda x: int(x.get("priority") or 0), reverse=True)
    return out

def _promo_item_sku_qty(it):
    if isinstance(it, dict):
        return str(it.get("sku") or "").upper().strip(), int(it.get("qty") or 0)
    return str(getattr(it, "sku", "") or "").upper().strip(), int(getattr(it, "qty", 0) or 0)

def _promo_eligible_qty(p, items):
    """นับจำนวนชิ้นที่เข้าเงื่อนไข (เฉพาะ eligible_skus; ว่าง = ทุก SKU ที่ไม่ใช่ของแถม)"""
    elig = [s.upper() for s in (p.get("eligible_skus") or [])]
    gift_sku = (p.get("gift_sku") or "").upper()
    total = 0
    for it in (items or []):
        sku, qty = _promo_item_sku_qty(it)
        if not sku:
            continue
        if elig:
            if sku not in elig:
                continue
        elif sku == gift_sku:
            continue
        total += qty
    return total

def evaluate_promotions(sb, items, channel="web"):
    """ประเมินโปรทั้งหมดกับตะกร้า → {gifts, promo_codes, nudges}
    ใช้ทั้ง /promotions/active (แสดงผล) และ create_order (ตัดสินของแถมจริง)"""
    gifts, promo_codes, nudges = [], [], []
    for p in _active_promotions(sb, channel):
        if p.get("type") != "gift_with_purchase":
            continue
        min_qty = int(p.get("min_qty") or 0)
        qty = _promo_eligible_qty(p, items)
        if min_qty and qty >= min_qty:
            times = (qty // min_qty) if p.get("repeat_per_order") else 1
            gifts.append({
                "sku":        p.get("gift_sku"),
                "name":       p.get("gift_name") or p.get("gift_sku"),
                "qty":        int(p.get("gift_qty") or 1) * max(1, times),
                "unit_cost":  float(p.get("gift_unit_cost") or 0),
                "promo_code": p.get("code"),
            })
            promo_codes.append(p.get("code"))
        elif min_qty:
            nudges.append({
                "promo_code": p.get("code"),
                "need":       max(0, min_qty - qty),
                "gift_name":  p.get("gift_name") or p.get("gift_sku"),
            })
    return {"gifts": gifts, "promo_codes": promo_codes, "nudges": nudges}

async def _consume_gift_stock(sb, order_id):
    """ลด gift_stock ของโปรที่ออเดอร์นี้ได้รับ — ครั้งเดียวต่อออเดอร์ (กันซ้ำด้วย gift_consumed_at)
    Render รัน WEB_CONCURRENCY=1 → read-then-write ปลอดภัยพอสำหรับเฟสนี้
    gift_stock=null (ไม่จำกัด) จะไม่ถูกแตะ"""
    try:
        res = sb.table("orders").select("promo_codes,gift_items,gift_consumed_at") \
            .eq("order_id", order_id).limit(1).execute()
        if not res.data:
            return
        o = res.data[0]
        if o.get("gift_consumed_at"):
            return
        gifts = o.get("gift_items") or []
        if not gifts:
            return
        for g in gifts:
            code = g.get("promo_code")
            gq   = int(g.get("qty") or 1)
            if not code:
                continue
            pr = sb.table("promotions").select("gift_stock").eq("code", code).limit(1).execute()
            if pr.data and pr.data[0].get("gift_stock") is not None:
                cur  = int(pr.data[0]["gift_stock"])
                newv = max(0, cur - gq)
                sb.table("promotions").update({"gift_stock": newv}).eq("code", code).execute()
                print(f"[promo] gift_stock {code}: {cur} → {newv} (order {order_id})")
        sb.table("orders").update({"gift_consumed_at": datetime.utcnow().isoformat()}) \
            .eq("order_id", order_id).execute()
    except Exception as e:
        print(f"[promo] consume gift_stock error ({order_id}): {e}")


@app.get("/promotions/active")
async def promotions_active(channel: str = "web"):
    """โปรที่ลูกค้าเห็นได้ (public) — ใช้โชว์แบนเนอร์/badge/nudge บนหน้าเว็บ
    ไม่ส่งต้นทุน/สต็อกภายในออกไป · ของแถมจริงตัดสินตอนสั่งที่ backend"""
    sb = get_supabase()
    public = []
    for p in _active_promotions(sb, channel):
        public.append({
            "code":          p.get("code"),
            "name":          p.get("name"),
            "type":          p.get("type"),
            "eligible_skus": p.get("eligible_skus") or [],
            "min_qty":       p.get("min_qty"),
            "gift_sku":      p.get("gift_sku"),
            "gift_name":     p.get("gift_name"),
            "gift_qty":      p.get("gift_qty") or 1,
            "banner_text":   p.get("banner_text"),
            "nudge_text":    p.get("nudge_text"),
            "unlocked_text": p.get("unlocked_text"),
            "banner_image_url": p.get("banner_image_url"),
            "priority":      p.get("priority") or 0,
        })
    return {"promotions": public}


class PromotionUpsert(BaseModel):
    code:             str
    name:             str
    type:             str = "gift_with_purchase"
    active:           bool = False
    starts_at:        str
    ends_at:          str
    channels:         list = ["web", "line"]
    eligible_skus:    list = []
    min_qty:          Optional[int] = None
    min_subtotal:     Optional[float] = None
    gift_sku:         Optional[str] = None
    gift_name:        Optional[str] = None
    gift_qty:         int = 1
    gift_stock:       Optional[int] = None
    gift_unit_cost:   Optional[float] = None
    discount_pct:     Optional[float] = None
    repeat_per_order: bool = False
    banner_text:      Optional[str] = None
    nudge_text:       Optional[str] = None
    unlocked_text:    Optional[str] = None
    banner_image_url: Optional[str] = None
    priority:         int = 0

@app.get("/admin/promotions")
async def admin_list_promotions(x_api_key: str = Header(default="")):
    """ดูโปรทั้งหมด (admin) — แนบจำนวนออเดอร์ที่ได้รับโปรแต่ละตัว"""
    check_admin_key(x_api_key)
    sb = get_supabase()
    try:
        res = sb.table("promotions").select("*").order("priority", desc=True).execute()
        promos = res.data or []
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"โหลดโปรไม่ได้ (รัน migration หรือยัง?): {e}")
    for p in promos:
        try:
            cnt = sb.table("orders").select("order_id", count="exact") \
                .contains("promo_codes", [p.get("code")]).execute()
            p["orders_count"] = cnt.count or 0
        except Exception:
            p["orders_count"] = None
    return {"promotions": promos}

@app.post("/admin/promotions")
async def admin_upsert_promotion(body: PromotionUpsert, x_api_key: str = Header(default="")):
    """สร้าง/แก้โปร (upsert ด้วย code) — ใช้โดยหน้า /admin/promotions (เฟส 2)"""
    check_admin_key(x_api_key)
    sb = get_supabase()
    try:
        row = body.dict()
    except Exception:
        row = body.model_dump()
    sb.table("promotions").upsert(row, on_conflict="code").execute()
    return {"success": True, "code": body.code}

@app.post("/admin/promotions/toggle")
async def admin_toggle_promotion(code: str, active: bool, x_api_key: str = Header(default="")):
    """เปิด/ปิดโปรเร็วๆ (ไม่ต้องส่งทั้ง row)"""
    check_admin_key(x_api_key)
    sb = get_supabase()
    sb.table("promotions").update({"active": bool(active)}).eq("code", code).execute()
    return {"success": True, "code": code, "active": bool(active)}


@app.post("/orders/create")
async def create_order(body: CreateOrderRequest):
    """สร้าง order จากหน้าเว็บ — ยังไม่ให้ point ตรงนี้ ต้องรอยืนยันการชำระเงินก่อน (ดู /admin/confirm-payment)"""
    sb = get_supabase()

    # กันสั่งสินค้าที่ปิดขาย (active=False) หรือหมด (in_stock=False) — เผื่อ cart ค้างจากตอนยังมีของ
    try:
        _ps = sb.table("products").select("sku,active,in_stock").execute()
        _pmap = {(p.get("sku") or "").upper(): p for p in (_ps.data or [])}
        _bad = []
        for i in body.items:
            pr = _pmap.get((i.sku or "").upper())
            if pr is not None and (pr.get("active") is False or pr.get("in_stock") is False):
                _bad.append(i.name or i.sku)
        if _bad:
            raise HTTPException(status_code=409, detail=f"สินค้าหมดหรือปิดขาย: {', '.join(_bad)} — กรุณานำออกจากตะกร้า")
    except HTTPException:
        raise
    except Exception as e:
        print(f"[orders/create] stock check error: {e}")

    # sku: ใช้ชื่อสินค้า (แสดงให้ลูกค้า/admin อ่านง่าย)
    sku_str = ", ".join([f"{i.name} x{i.qty}" for i in body.items])

    # ── คำนวณส่วนลดลูกค้าใหม่เป็น "ตัวจริง" ที่ฝั่ง server ──
    # ให้ส่วนลดเมื่อ: (1) หน้าเว็บขอมา (แสดงยอดลดให้ลูกค้าเห็นแล้ว) + (2) promo เปิด + (3) เบอร์มีสิทธิ์จริง
    # เงื่อนไข (1) กันไม่ให้ยอดที่ชาร์จต่างจากที่ลูกค้าเห็นบนหน้า checkout | (3) กันการแก้ค่าเพื่อขอสิทธิ์ซ้ำ
    subtotal   = sum(i.price * i.qty for i in body.items)
    # เบอร์บัญชีของคนสั่ง (login) — ใช้ตัดสินสิทธิ์ ไม่ใช่เบอร์ผู้รับ (กันเปลี่ยนเบอร์ผู้รับเพื่อขอสิทธิ์ซ้ำ)
    elig_phone = (body.account_phone or "").strip()
    if body.line_user_id:
        try:
            _c = sb.table("customers").select("phone").eq("line_user_id", body.line_user_id).execute()
            if _c.data and _c.data[0].get("phone"):
                elig_phone = _c.data[0]["phone"]
        except Exception:
            pass
    if not elig_phone:
        elig_phone = (body.phone or "").strip()
    # นโยบายใหม่ (27/07): guest ได้ส่วนลดด้วย — ผูกกับ "เบอร์ที่กรอกตอน checkout" ไม่บังคับ login
    # กันใช้สิทธิ์ซ้ำด้วย _is_first_order_eligible(เบอร์) เหมือนเดิม (เช็ค first_order_used + ไม่เคยมีออเดอร์เว็บ)
    eligible   = (
        bool(body.first_order_discount)
        and bool(elig_phone)                       # ขอแค่มีเบอร์ (login หรือ guest ก็ได้)
        and _promo_first_order_enabled()
        and _is_first_order_eligible(sb, elig_phone)
    )
    fo_disc  = _first_order_discount(subtotal) if eligible else 0
    # ส่วนลด VIP — อัตโนมัติถ้าเบอร์นี้เป็นลูกค้า VIP (ผูก line_user_id หรือเบอร์)
    # คิดจาก "ราคาตั้ง" (original) ไม่ใช่ราคาที่ลด 30% แล้ว — VIP% แทนที่ส่วนลด 30% ปกติ (ไม่ลดซ้ำ)
    vip_pct  = _get_vip_pct(sb, elig_phone, body.line_user_id or "")
    vip_disc = 0
    if vip_pct > 0:
        orig_price = {}
        load_ok = True
        try:
            _p = sb.table("products").select("sku,price").execute()
            for p in (_p.data or []):
                orig_price[(p.get("sku") or "").upper()] = float(p.get("price") or 0)
        except Exception as e:
            load_ok = False
            print(f"[vip] load original prices error: {e}")
        # ต้องหา "ราคาตั้ง" ได้ครบทุกชิ้นก่อน ถึงจะคิด VIP
        # ถ้าโหลดไม่สำเร็จ หรือมี SKU ไหนหาไม่เจอ → ข้าม VIP รอบนี้ (กันเก็บเงินขาดจากการ
        #  fallback ไปใช้ราคาที่ลด 30% แล้วเป็นฐาน ซึ่งจะกลายเป็นลดซ้ำ)
        all_resolved = load_ok and all((i.sku or "").upper() in orig_price for i in body.items)
        if all_resolved:
            orig_subtotal = sum(orig_price[(i.sku or "").upper()] * i.qty for i in body.items)
            vip_total = int(round(orig_subtotal * (1 - vip_pct / 100.0)))
            vip_disc  = max(0, int(round(subtotal)) - vip_total)   # ส่วนลดเทียบกับราคาปกติหน้าเว็บ
        else:
            vip_disc = 0
            print(f"[vip] ข้ามส่วนลด VIP order {body.order_id} — หาราคาตั้งไม่ครบ (load_ok={load_ok})")
    # เลือกอันที่ลดเยอะกว่า (ไม่ซ้อน) — ตามที่ตกลง
    discount    = max(fo_disc, vip_disc)
    used_first  = fo_disc > 0 and fo_disc >= vip_disc   # โปรลูกค้าใหม่เป็นตัวที่ถูกใช้จริง
    total_paid  = subtotal - discount   # ยอดที่ลูกค้าจ่ายจริง (Pixel Purchase ใช้ค่านี้)

    order_row = {
        "order_id":     body.order_id,
        "order_date":   datetime.utcnow().strftime("%Y-%m-%d"),
        "created_at":   datetime.utcnow().isoformat(),  # ตั้งเวลาสร้างชัดเจน เพื่อให้ cron ลบ order ค้างชำระได้ตรงเวลา
        "customer":     body.customer,
        "phone":        body.phone.zfill(10) if body.phone.isdigit() and len(body.phone) < 10 else body.phone,
        "full_address": body.full_address,
        "province":     body.province,
        "zip":          body.zip,
        "note":         body.note,
        "sku":          sku_str,
        "qty":          sum(i.qty for i in body.items),
        "channel":      body.channel,
        "status":       body.status,
        "total":        total_paid,
        "first_order_discount": used_first,   # True เฉพาะเมื่อโปรลูกค้าใหม่เป็นตัวที่ถูกใช้ (VIP ล้วนไม่กินสิทธิ์ครั้งแรก)
    }
    # เก็บยอดที่ลดจริง — ใส่เฉพาะเมื่อมีส่วนลด เพื่อไม่ให้ order ปกติพังถ้ายังไม่ได้ ALTER TABLE
    # (ต้องรัน migrations/2026-07-21_add_discount_amount.sql ก่อนเปิดโปร)
    if discount > 0:
        order_row["discount_amount"] = discount

    # ขนส่งที่ลูกค้าเลือก — ใส่เฉพาะเมื่อมีค่า (ต้องรัน migrations/2026-07-22_add_preferred_carrier.sql ก่อน)
    if body.preferred_carrier:
        order_row["preferred_carrier"] = body.preferred_carrier

    # บัญชีคนที่ login สั่ง — ใช้ผูกแต้มเข้าบัญชีคนสั่ง (ต้องรัน migrations/2026-07-22_add_line_user_id.sql ก่อน)
    if body.line_user_id:
        order_row["line_user_id"] = body.line_user_id
    # เบอร์บัญชีคนที่ login (LINE/OTP) — สำหรับผูกแต้ม (ต้องรัน migrations/2026-07-22_add_account_phone.sql ก่อน)
    if body.account_phone:
        order_row["account_phone"] = body.account_phone

    # UTM tracking — ใส่เฉพาะ field ที่มีค่า เพื่อไม่ให้ order ปกติพังถ้ายังไม่ได้ ALTER TABLE
    # (ต้องรัน SQL เพิ่มคอลัมน์ใน orders ก่อน ดู migrations/2026-07-21_add_utm.sql)
    utm_fields = {
        "utm_source":   body.utm_source,
        "utm_medium":   body.utm_medium,
        "utm_campaign": body.utm_campaign,
        "utm_content":  body.utm_content,
        "utm_term":     body.utm_term,
        "referrer":     body.referrer,
        "landing_page": body.landing_page,
    }
    for k, v in utm_fields.items():
        if v:
            order_row[k] = v

    # referral — เก็บโค้ดผู้แนะนำถ้ามี (additive; ไม่กระทบราคา/flow การขาย)
    _rc = _norm_ref_code(body.ref_code)
    if _rc:
        order_row["ref_code"] = _rc

    # ChatGPT Ads click id — เก็บไว้ยิง Conversions API ตอนชำระเงิน (additive; ต้องรัน migration 2026-11-20_oai_ads.sql)
    if body.oppref:
        order_row["oppref"] = body.oppref[:256]
    if body.obref:
        order_row["obref"] = body.obref[:256]

    sb.table("orders").insert(order_row).execute()

    # เก็บ SKU code ของแต่ละรายการ (เช่น "HONEY x1, ORIGINAL x2") — ใช้ให้ content id ฝั่ง server
    # ตรงกับ Pixel เป๊ะ · best-effort: ถ้ายังไม่ได้รัน migration เพิ่มคอลัมน์ item_skus จะข้ามไป
    # ไม่กระทบการสร้างออเดอร์ (insert หลักด้านบนสำเร็จไปแล้ว)
    try:
        item_skus_str = ", ".join(f"{(i.sku or '').upper()} x{i.qty}" for i in body.items)
        if item_skus_str:
            sb.table("orders").update({"item_skus": item_skus_str}).eq("order_id", body.order_id).execute()
    except Exception as e:
        print(f"[orders/create] item_skus store skipped (ต้องรัน migration?): {e}")

    # โปรโมชัน (GWP) — backend ตัดสิน "ของแถม" จริง ไม่เชื่อค่าจาก frontend
    # best-effort: ถ้ายังไม่รัน migration promotions จะข้าม ไม่กระทบการสร้างออเดอร์
    gift_cost_total = 0.0
    gift_line = ""   # บรรทัดของแถม ใช้ต่อในข้อความแจ้ง admin/ลูกค้า
    try:
        promo = evaluate_promotions(sb, body.items, channel="web")
        if promo["gifts"]:
            sb.table("orders").update({
                "gift_items":  promo["gifts"],
                "promo_codes": promo["promo_codes"],
            }).eq("order_id", body.order_id).execute()
            gift_cost_total = sum(float(g.get("unit_cost") or 0) * int(g.get("qty") or 1) for g in promo["gifts"])
            gift_line = "🎁 ของแถม: " + ", ".join(f"{g.get('name')} × {int(g.get('qty') or 1)}" for g in promo["gifts"])
            print(f"[promo] order {body.order_id} ได้ของแถม: {[g.get('sku') for g in promo['gifts']]}")
    except Exception as e:
        print(f"[promo] evaluate/store skipped ({body.order_id}): {e}")

    # เก็บลูกค้าลงตาราง customers อัตโนมัติ — เฉพาะเบอร์ที่ยังไม่มี (ไม่ทับข้อมูลเดิมของคน login)
    try:
        cust_phone = (body.phone or "").replace("-", "").replace(" ", "").strip()
        if cust_phone:
            exist = sb.table("customers").select("phone").eq("phone", cust_phone).limit(1).execute()
            if not exist.data:
                sb.table("customers").insert({
                    "phone":        cust_phone,
                    "name":         body.customer,
                    "display_name": body.customer,
                    "address":      body.full_address,
                    "province":     body.province,
                    "zip":          body.zip,
                }).execute()
                print(f"[customer] auto-capture guest {body.customer} ({cust_phone})")
    except Exception as e:
        print(f"[customer] auto-capture error: {e}")

    # mark first_order_used ที่ "เบอร์บัญชี" (elig_phone) เพื่อกันใช้ส่วนลด 50% ซ้ำ
    # เฉพาะตอนที่ "โปรลูกค้าใหม่ 50%" ถูกใช้จริง (used_first) — ออเดอร์ VIP ล้วนไม่กินสิทธิ์
    # (กันเคส VIP สั่งแล้วไม่จ่าย → cron ลบ แต่ไม่คืนสิทธิ์ 50% ที่ไม่เคยได้ใช้)
    if used_first:
        try:
            upd = sb.table("customers").update({"first_order_used": True}).eq("phone", elig_phone).execute()
            if not upd.data:
                sb.table("customers").insert({
                    "phone":            elig_phone,
                    "first_order_used": True,
                }).execute()
            print(f"[first_order] marked used for {elig_phone}")
        except Exception as e:
            print(f"[first_order] mark error: {e}")

    # บันทึกบัญชีออเดอร์เว็บ — รายรับ + ต้นทุน + กำไร (ค่าส่งอัปเดตตอน add-shipping)
    coffee_cost, packaging = _web_order_costs(body.items)
    coffee_cost = round(coffee_cost + gift_cost_total, 2)   # + ต้นทุนของแถม GWP (รวมใน coffee cost)
    acc_note = "web" + (" +ของแถม GWP" if gift_cost_total > 0 else "")
    sb.table("accounting").upsert({
        "order_id":   body.order_id,
        "order_date": datetime.utcnow().strftime("%Y-%m-%d"),
        "customer":   body.customer,
        "revenue":    total_paid,
        "shopee_net": total_paid,   # เว็บไม่มี fee → net = revenue
        "shopee_fee": 0,
        "shipping":   0,            # เว็บส่งฟรีลูกค้า; ต้นทุนส่งจริงอัปเดตตอนใส่เลขพัสดุ
        "coffee_cost": coffee_cost,
        "packaging":  packaging,
        "other":      0,
        "net_profit": round(total_paid - coffee_cost - packaging, 2),
        "note":       acc_note,
    }, on_conflict="order_id").execute()

    # แจ้ง admin ตอนมีออเดอร์ใหม่จากเว็บ
    sku_summary = ", ".join([f"{i.name} x{i.qty}" for i in body.items])
    await send_line_notify(
        ADMIN_LINE_USER_ID,
        f"🛒 ออเดอร์ใหม่! {body.customer} ({body.phone})\n"
        f"สินค้า: {sku_summary}\n"
        + (gift_line + "\n" if gift_line else "")
        + f"ยอด: ฿{total_paid:,.0f}" + (f" ({'ลดลูกค้าใหม่' if used_first else f'VIP {vip_pct}%'} -฿{discount:,.0f})" if discount > 0 else "") + "\n"
        f"Order ID: {body.order_id}"
    )

    # แจ้งลูกค้าทาง LINE ว่ารับออเดอร์แล้ว (ถ้า login LINE และไม่ได้ปิดแจ้งเตือน)
    try:
        line_uid  = body.line_user_id or ""
        notify_ch = None
        if line_uid:
            look = sb.table("customers").select("notify_channel").eq("line_user_id", line_uid).execute()
            if look.data:
                notify_ch = look.data[0].get("notify_channel")
        elif body.phone:
            look = sb.table("customers").select("line_user_id,notify_channel").eq("phone", body.phone).execute()
            if look.data:
                line_uid  = look.data[0].get("line_user_id") or ""
                notify_ch = look.data[0].get("notify_channel")
        channel = _resolve_notify_channel(notify_ch, line_uid)
        if channel == "line" and line_uid:
            cust_msg = (
                f"VeLA Cold Brew: รับออเดอร์ #{body.order_id} แล้วค่ะ 🐰\n"
                f"ยอดชำระ ฿{total_paid:,.0f}\n"
                + (gift_line + "\n" if gift_line else "")
                + f"กรุณาโอนเงินแล้วแนบสลิปเพื่อยืนยัน เดี๋ยวจัดส่งให้ไวๆ เลยค่ะ\n"
                f"ดูออเดอร์ / แนบสลิป: velacoldbrew.com/account"
            )
            await send_line_notify(line_uid, cust_msg, barcode=body.order_id, status="order_created",
                                   customer=body.customer, phone=body.phone)
    except Exception as e:
        print(f"[order-notify] LINE error: {e}")

    return {"success": True, "order_id": body.order_id, "total": total_paid, "discount": discount}


class SlipNotifyRequest(BaseModel):
    order_id: str
    slip_url: str

SLIPOK_API_URL  = os.getenv("SLIPOK_URL", "https://api.slipok.com/api/line/apikey/70860")
SLIPOK_API_KEY  = os.getenv("SLIPOK_API_KEY", "")
PROMPTPAY_ID    = os.getenv("PROMPTPAY_ID", "")


# กันยิงซ้ำ /slip-notify (double-submit) — Render รัน WEB_CONCURRENCY=1 ใช้ set ในหน่วยความจำได้
_slip_inflight: set = set()

# คิวสลิปที่ธนาคารกำลังตรวจ (1010) รอ cron เช็คเบื้องหลัง — {order_id: {"attempts": int, "slip_url": str}}
# แหล่งความจริงจริงคือ orders.slip_status == "bank_pending" (กัน process restart); dict นี้แค่นับรอบ
_pending_slips: dict = {}
SLIP_RECHECK_MAX = 8   # เช็คซ้ำสูงสุด ~16 นาที (ทุก 2 นาที) แล้วยอมแพ้ → ส่งให้ admin ตรวจเอง


async def _slipok_verify_once(slip_url: str) -> dict:
    """เรียก SlipOK ครั้งเดียว (ไม่หน่วง/ไม่วน) — คืน normalized result ใช้ได้ทั้ง endpoint และ cron
    { ok, amount, ref, code, message, exc, raw }
    ไม่ส่ง amount ตายตัว → กัน 1013 จากยอดลด 50%/ปัดเศษ; SlipOK ยังเช็คสลิปจริง+เข้าบัญชีร้าน(1014)+ไม่ซ้ำ(1012)"""
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            r = await client.post(
                SLIPOK_API_URL,
                headers={"x-authorization": SLIPOK_API_KEY},
                data={"url": slip_url, "log": "true"},
            )
            rdata = r.json()
    except Exception as e:
        return {"ok": False, "amount": None, "ref": None, "code": -1, "message": "", "exc": str(e), "raw": None}
    if rdata.get("success"):
        d = rdata.get("data", {}) or {}
        return {"ok": True, "amount": float(d.get("amount") or 0), "ref": d.get("transRef", ""),
                "code": 0, "message": "", "exc": None, "raw": rdata}
    return {"ok": False, "amount": None, "ref": None,
            "code": int(rdata.get("code", 0) or 0), "message": (rdata.get("message") or "").strip(),
            "exc": None, "raw": rdata}


def _slip_underpaid(slip_amount, total) -> bool:
    """ยอดสลิปน้อยกว่าออเดอร์เกิน ฿2 (เช่นโอน ฿20 ให้ออเดอร์ ฿500) → ไม่ auto-confirm"""
    return bool(slip_amount and total and slip_amount < total - 2)


# ============================================================
#  P3: Event layer — เก็บ event กลางใน Supabase (platform-agnostic)
#  ยิงต่อ Google Ads/Meta ทีหลังผ่าน adapter (dispatcher ยังไม่ผูก — รอ credential)
# ============================================================
def _sha256(s: str):
    s = (s or "").strip().lower()
    return hashlib.sha256(s.encode("utf-8")).hexdigest() if s else None


async def _log_event(sb, event_name, *, event_id=None, order_id=None, value=None,
                     items=None, phone=None, email=None, source="web",
                     click_id=None, user_agent=None, ip=None):
    """บันทึก event ลงตาราง events (dedupe ด้วย event_id) — PII เก็บเป็น sha256 เท่านั้น ห้ามเก็บ plaintext"""
    try:
        row = {
            "event_id":    event_id or str(uuid.uuid4()),
            "event_name":  event_name,
            "occurred_at": datetime.utcnow().isoformat(),
            "currency":    "THB",
            "source":      source or "web",
        }
        if order_id is not None: row["order_id"] = order_id
        if value    is not None: row["value"]    = float(value)
        if items    is not None: row["items"]    = items
        ph = _norm_phone(phone or "")
        if ph:         row["phone_sha256"] = _sha256(ph)
        if email:      row["email_sha256"] = _sha256(email)
        if click_id:   row["click_id"]     = click_id
        if user_agent: row["user_agent"]   = user_agent[:400]
        if ip:         row["ip_hash"]       = _sha256(ip)
        sb.table("events").upsert(row, on_conflict="event_id").execute()
    except Exception as e:
        print(f"[events] log error ({event_name}): {e}")


class EventIn(BaseModel):
    event_name: str
    event_id:   Optional[str]  = None
    order_id:   Optional[str]  = None
    value:      Optional[float] = None
    currency:   Optional[str]  = "THB"
    items:      Optional[list] = None
    phone:      Optional[str]  = None
    email:      Optional[str]  = None
    click_id:   Optional[str]  = None   # gclid / fbclid
    source:     Optional[str]  = "web"


@app.post("/events")
async def ingest_event(body: EventIn, user_agent: str = Header(default=""),
                       x_forwarded_for: str = Header(default="")):
    """รับ event จาก client: page_view | view_item | add_to_cart | begin_checkout
    หมายเหตุ: purchase ตัวจริงยิงจาก server ตอนยืนยันสลิปผ่าน (_finalize_slip_paid / confirm-payment)
    เพื่อไม่ให้ตัวเลข conversion เฟ้อ — client ไม่ต้องยิง purchase"""
    sb = get_supabase()
    ip = (x_forwarded_for or "").split(",")[0].strip()
    await _log_event(sb, body.event_name, event_id=body.event_id, order_id=body.order_id,
                     value=body.value, items=body.items, phone=body.phone, email=body.email,
                     source=body.source or "web", click_id=body.click_id,
                     user_agent=user_agent, ip=ip)
    return {"success": True}


# ============================================================
#  ChatGPT Ads (OpenAI Ads) — Conversions API (server-side order_created)
#  ยิงตอนออเดอร์ "ชำระแล้ว" เท่านั้น · dedup ต่อ order ด้วย oai_sent_at · ไม่ log payload
# ============================================================
OAI_ADS_PIXEL_ID = os.getenv("OAI_ADS_PIXEL_ID", "").strip()
OAI_ADS_API_KEY  = os.getenv("OAI_ADS_API_KEY", "").strip()
OAI_EVENTS_URL   = "https://bzr.openai.com/v1/events"

def _oai_h(v: str) -> str:
    """sha256 hex (lowercase) — ใช้ hash เบอร์/อีเมล"""
    return hashlib.sha256((v or "").encode("utf-8")).hexdigest()

def _oai_norm_phone(p: str) -> str:
    """normalize เบอร์ไทย → '66xxxxxxxxx' (เอาเฉพาะเลข, ตัด 0 นำหน้า, เติม 66) ก่อน hash"""
    d = re.sub(r"\D", "", p or "")
    if d.startswith("66"):
        d = d[2:]
    d = d.lstrip("0")
    return "66" + d

_oai_bg_tasks: set = set()

def _oai_paid_ms(paid_at) -> int:
    """แปลง paid_at (ISO) → epoch ms สำหรับ timestamp_ms (fallback = เวลาปัจจุบัน)"""
    try:
        s = str(paid_at or "").strip().replace("Z", "+00:00")
        if s:
            return int(datetime.fromisoformat(s).timestamp() * 1000)
    except Exception:
        pass
    return int(time.time() * 1000)

async def _fire_oai_conversion(order_id: str, force: bool = False) -> dict:
    """ยิง order_created ไป OpenAI Ads Conversions API — idempotent (เช็ค/เซ็ต oai_sent_at)
    force=True → ยิงซ้ำแม้ oai_sent_at มีแล้ว (ใช้ re-fire ย้อนหลัง)
    ปลอดภัย: error ใดๆ ไม่กระทบ flow จ่ายเงิน · คืน dict ผลลัพธ์ให้ endpoint re-fire ใช้"""
    if not (OAI_ADS_PIXEL_ID and OAI_ADS_API_KEY):
        print("[oai] ข้าม — ยังไม่ได้ตั้ง env OAI_ADS_PIXEL_ID/OAI_ADS_API_KEY บน Render")
        return {"ok": False, "reason": "env_not_set"}
    try:
        sb = get_supabase()
        res = sb.table("orders").select(
            "order_id,phone,account_phone,zip,total,sku,oppref,obref,oai_sent_at,paid_at"
        ).eq("order_id", order_id).limit(1).execute()
        if not res.data:
            return {"ok": False, "reason": "order_not_found"}
        o = res.data[0]
        # item_skus (SKU code ต่อรายการ) — select แยก best-effort กันพังถ้ายังไม่ได้รัน migration
        try:
            _is = sb.table("orders").select("item_skus").eq("order_id", order_id).limit(1).execute()
            if _is.data:
                o["item_skus"] = _is.data[0].get("item_skus")
        except Exception:
            o["item_skus"] = None
        if o.get("oai_sent_at") and not force:
            return {"ok": True, "reason": "already_sent", "oai_sent_at": o.get("oai_sent_at")}
        # user matching (hash เฉพาะเบอร์/อีเมล · obref/zip/country ไม่ hash · list ≤ 3 ค่า)
        user = {"countries": ["TH"]}
        if o.get("obref"):
            user["obref"] = str(o["obref"])
        phone = (o.get("account_phone") or o.get("phone") or "").strip()
        if phone:
            user["phone_numbers_sha256"] = [_oai_h(_oai_norm_phone(phone))]
        if o.get("zip"):
            user["postal_codes"] = [str(o["zip"])]
        # contents — ใช้ "SKU code" เป็น content id ให้ตรงกับ Pixel ฝั่งเว็บ (เช่น HONEY, ORIGINAL)
        # 1) ถ้ามี item_skus (เก็บตอนสร้างออเดอร์) → token ก่อน " xN" คือ SKU code อยู่แล้ว ใช้เลย
        # 2) ไม่งั้น (ออเดอร์เก่า/ยังไม่ migration) → map ชื่อสินค้า → SKU code จากตาราง products
        contents = []
        try:
            raw_skus = (o.get("item_skus") or "").strip()
            if raw_skus:
                for it in _receipt_parse_items(raw_skus):
                    code = (it.get("name") or "").upper()
                    if code:
                        contents.append({
                            "id":           code,
                            "name":         code,
                            "content_type": "product",
                            "quantity":     int(it.get("qty") or 1),
                        })
            else:
                name2sku = {}
                try:
                    _p = sb.table("products").select("sku,name").execute()
                    for p in (_p.data or []):
                        nm = (p.get("name") or "").strip().lower()
                        if nm:
                            name2sku[nm] = (p.get("sku") or "").upper()
                except Exception:
                    pass
                for it in _receipt_parse_items(o.get("sku") or ""):
                    nm   = (it.get("name") or "").strip()
                    code = name2sku.get(nm.lower()) or nm or "item"
                    contents.append({
                        "id":           code,
                        "name":         nm or code,
                        "content_type": "product",
                        "quantity":     int(it.get("qty") or 1),
                    })
        except Exception:
            pass
        data = {
            "type":     "contents",
            "amount":   int(round(float(o.get("total") or 0) * 100)),   # สตางค์ (฿230 = 23000)
            "currency": "THB",
        }
        if contents:
            data["contents"] = contents
        event = {
            "id":            f"order_{order_id}",
            "type":          "order_created",
            "timestamp_ms":  _oai_paid_ms(o.get("paid_at")),   # เวลาที่จ่ายจริง (ต้องไม่เกิน 7 วัน)
            "source_url":    "https://velacoldbrew.com/",
            "action_source": "web",
            "user":          user,
            "data":          data,
        }
        if o.get("oppref"):
            event["oppref"] = str(o["oppref"])
        payload = {"integration_source": "vela_web", "events": [event]}
        async with httpx.AsyncClient(timeout=20) as client:
            r = await client.post(
                f"{OAI_EVENTS_URL}?pid={OAI_ADS_PIXEL_ID}",
                headers={"Authorization": f"Bearer {OAI_ADS_API_KEY}",
                         "Content-Type": "application/json"},
                json=payload)
        if 200 <= r.status_code < 300:
            sb.table("orders").update({"oai_sent_at": datetime.utcnow().isoformat()}) \
                .eq("order_id", order_id).execute()
            print(f"[oai] order_created sent {order_id} (HTTP {r.status_code})")
            return {"ok": True, "reason": "sent", "http": r.status_code}
        else:
            # log response ของ OpenAI (ไม่ใช่ payload ลูกค้า) ช่วย debug 4xx — เบอร์/อีเมล hash แล้วไม่หลุด
            body = ""
            try: body = r.text[:300]
            except Exception: pass
            print(f"[oai] send failed {order_id} HTTP {r.status_code} · {body}")
            return {"ok": False, "reason": "http_error", "http": r.status_code, "body": body}
    except Exception as e:
        print(f"[oai] error {order_id}: {type(e).__name__}: {e}")
        return {"ok": False, "reason": "exception", "error": f"{type(e).__name__}: {e}"}

def _fire_oai_bg(order_id: str):
    """ยิง conversion แบบ background — ไม่ block response การจ่ายเงิน"""
    try:
        t = asyncio.create_task(_fire_oai_conversion(order_id))
        _oai_bg_tasks.add(t)
        t.add_done_callback(_oai_bg_tasks.discard)
    except RuntimeError:
        pass   # ไม่มี event loop (ไม่ควรเกิดใน handler async)


@app.post("/admin/oai-refire")
async def admin_oai_refire(order_id: str, force: bool = True, x_api_key: str = Header(default="")):
    """ยิง ChatGPT Ads order_created ย้อนหลังสำหรับออเดอร์ที่ระบุ (เช่น ออเดอร์ที่ยิงไม่ทันตอน env ยังไม่ตั้ง)
    - force ดีฟอลต์ True → ยิงซ้ำแม้ oai_sent_at มีค่าแล้ว (ใช้ event_id order_<id> เดิม → Ads dedup ให้)
    - คืน HTTP status/เหตุผลจาก OpenAI ให้เห็นว่าสำเร็จหรือพลาดตรงไหน"""
    check_admin_key(x_api_key)
    result = await _fire_oai_conversion((order_id or "").strip(), force=force)
    return {"order_id": order_id, **result}


async def _finalize_slip_paid(sb, order_id, customer, phone, total, slip_url,
                              slip_amount, slip_ref, source="auto"):
    """ยืนยันชำระเงินจากสลิปที่ผ่าน — อัปเดตสถานะ + ให้แต้ม + แจ้ง admin + แจ้งลูกค้า
    ใช้ร่วมกันทั้ง endpoint (ตรวจผ่านทันที) และ cron (recheck ผ่านทีหลัง)"""
    sb.table("orders").update({
        "status":      "ชำระแล้ว",
        "paid_at":     datetime.utcnow().isoformat(),
        "slip_url":    slip_url,
        "slip_status": "verified",
    }).eq("order_id", order_id).execute()
    _pending_slips.pop(order_id, None)
    try:
        await _award_points(sb, order_id)
        await _mark_first_order_used(sb, order_id)
    except Exception as e:
        print(f"[SlipOK] post-confirm error: {e}")
    # referral — บันทึกคอม (ครอบ try/except: ห้ามกระทบ flow จ่ายเงิน)
    try:
        await _apply_referral_on_paid(sb, order_id)
    except Exception as e:
        print(f"[referral] apply error (slip {order_id}): {e}")
    # ChatGPT Ads — ยิง order_created (background, ไม่ block; idempotent ด้วย oai_sent_at)
    _fire_oai_bg(order_id)
    # โปรโมชัน — ตัดสต็อกของแถม GWP เมื่อชำระแล้ว (idempotent ด้วย gift_consumed_at)
    try:
        await _consume_gift_stock(sb, order_id)
    except Exception as e:
        print(f"[promo] consume error (slip {order_id}): {e}")
    # P3: ยิง purchase event ตอนสลิปผ่านจริงเท่านั้น (dedupe ต่อ order — ยิงกี่ครั้งก็ 1 แถว)
    await _log_event(sb, "purchase", event_id=f"purchase-{order_id}", order_id=order_id,
                     value=float(total or slip_amount or 0), phone=phone, source="web")
    warn = ""
    if slip_amount and total and abs(slip_amount - total) > 2:
        warn = f"\n⚠️ ยอดสลิป ฿{slip_amount:,.0f} ≠ ยอด order ฿{total:,.0f} — โปรดตรวจ"
    tag = "Auto-confirm" if source == "auto" else "Auto-confirm (เช็คเบื้องหลัง)"
    await send_line_notify(ADMIN_LINE_USER_ID,
        f"✅ {tag}! {customer} ({phone})\nOrder: {order_id}\nยอด: ฿{(slip_amount or 0):,.0f}\nRef: {slip_ref}{warn}")
    await _notify_customer(sb, order_id, phone, customer,
        f"VeLA Cold Brew: ยืนยันการชำระเงินออเดอร์ #{order_id} เรียบร้อยแล้วค่ะ ✅\n"
        f"กำลังแพ็คของและจัดส่งให้เร็วที่สุด เดี๋ยวมีเลขพัสดุแจ้งอีกทีนะคะ 🐰\n"
        f"ดูสถานะ: velacoldbrew.com/account",
        f"VeLA Cold Brew: ยืนยันการชำระเงินออเดอร์ #{order_id} แล้วค่ะ กำลังแพ็คและจัดส่ง เดี๋ยวแจ้งเลขพัสดุอีกทีนะคะ ดูสถานะ velacoldbrew.com/account",
        "payment_confirmed")


def _slip_manual_error(result: dict, order_id: str = "") -> str:
    """แปลง SlipOK error (ที่ไม่ใช่ 1010) เป็นข้อความสำหรับ admin"""
    code = result["code"]
    if code == 1014:   return "สลิปนี้ไม่ได้โอนเข้าบัญชีหลักของร้าน"
    if code == 1012:   return "สลิปซ้ำ (เคยส่งเข้ามาแล้ว) — โปรดเช็คยอดเข้าบัญชีก่อนยืนยัน"
    if result["exc"]:  return f"SlipOK error: {result['exc']}"
    if result["message"]: return result["message"]
    if order_id:
        print(f"[SlipOK] {order_id} raw={str(result.get('raw'))[:400]}")
    return f"อ่านสลิปอัตโนมัติไม่ได้ (code={code}) — โปรดตรวจเอง"


@app.post("/orders/slip-notify")
async def slip_notify(body: SlipNotifyRequest):
    """ตรวจสลิปผ่าน SlipOK รอบเดียวแบบเร็ว → ผ่านก็ auto-confirm ทันที
    ถ้าเจอ 1010 (ธนาคารกำลังตรวจ) → ไม่ให้ลูกค้ารอ: แจ้งลูกค้าทันทีว่ารับสลิปแล้วกำลังตรวจ
    แล้วเข้าคิวให้ cron เช็คเบื้องหลัง (recheck_pending_slips) พอผ่านค่อย auto-confirm + แจ้งอีกที"""
    sb = get_supabase()
    res = sb.table("orders").select(
        "customer,phone,total,status,first_order_discount,slip_url,slip_status"
    ).eq("order_id", body.order_id).execute()
    order = res.data[0] if res.data else {}
    customer = order.get("customer", "ลูกค้า")
    phone    = order.get("phone", "")
    total    = float(order.get("total") or 0)

    if order.get("status") in ("ชำระแล้ว", "เตรียมจัดส่ง", "จัดส่งแล้ว", "จัดส่งสำเร็จ"):
        return {"success": True, "verified": False, "reason": "already_paid"}

    # สลิปใบเดิม (URL เดิม) ที่ตรวจไปแล้ว → คืนผลเดิม ไม่เรียก SlipOK ซ้ำ
    if order.get("slip_url") and order.get("slip_url") == body.slip_url and order.get("slip_status"):
        st = order.get("slip_status")
        if st == "bank_pending":
            # กำลังรอ cron เช็คอยู่ — บอกลูกค้าว่ากำลังตรวจ ไม่ต้องส่งซ้ำ
            _pending_slips.setdefault(body.order_id, {"attempts": 0, "slip_url": body.slip_url})
            return {"success": True, "verified": False, "pending": True,
                    "reason": "กำลังตรวจสอบกับธนาคารอยู่ค่ะ ไม่ต้องส่งสลิปซ้ำ เดี๋ยวแจ้งผลให้ทาง LINE/SMS นะคะ"}
        return {"success": True, "verified": st == "verified", "reason": "already_checked"}

    # กันคำขอซ้อนของ order เดียวกัน (double-submit พร้อมกัน)
    if body.order_id in _slip_inflight:
        return {"success": True, "verified": False, "reason": "processing"}
    _slip_inflight.add(body.order_id)

    try:
        if not SLIPOK_API_KEY:
            print(f"[SlipOK] {body.order_id} skip (ไม่มี SLIPOK_API_KEY) → manual")
            sb.table("orders").update({"slip_url": body.slip_url, "slip_status": "pending"}).eq("order_id", body.order_id).execute()
            await send_line_notify(ADMIN_LINE_USER_ID,
                f"💳 ลูกค้าส่งสลิปแล้ว!\nชื่อ: {customer}" + (f" ({phone})" if phone else "") +
                f"\nOrder: {body.order_id}" + (f"\nยอด order: ฿{total:,.0f}" if total else "") +
                f"\nกรุณายืนยันชำระเงินใน /admin/orders")
            return {"success": True, "verified": False, "reason": "manual_check"}

        result = await _slipok_verify_once(body.slip_url)

        # ---- ผ่าน → เช็คยอด แล้ว confirm ทันที ----
        if result["ok"]:
            slip_amount, slip_ref = result["amount"], result["ref"]
            if _slip_underpaid(slip_amount, total):
                sb.table("orders").update({"slip_url": body.slip_url, "slip_status": "pending_review"}).eq("order_id", body.order_id).execute()
                print(f"[SlipOK] {body.order_id} ยอดน้อยกว่าออเดอร์ → ส่งให้ admin ตรวจ")
                await send_line_notify(ADMIN_LINE_USER_ID,
                    f"💳 ลูกค้าส่งสลิปแล้ว!\nชื่อ: {customer}" + (f" ({phone})" if phone else "") +
                    f"\nOrder: {body.order_id}\n⚠️ ยอดสลิป ฿{(slip_amount or 0):,.0f} น้อยกว่ายอดออเดอร์ ฿{total:,.0f} — โปรดตรวจก่อนยืนยัน\nกรุณายืนยันใน /admin/orders")
                return {"success": True, "verified": False,
                        "reason": f"ยอดสลิป ฿{(slip_amount or 0):,.0f} น้อยกว่ายอดออเดอร์ ฿{total:,.0f} — โปรดตรวจก่อนยืนยัน"}
            print(f"[SlipOK] {body.order_id} → ✓ verified slip=฿{(slip_amount or 0):.0f} order=฿{total:.0f} ref={slip_ref or '-'}")
            await _finalize_slip_paid(sb, body.order_id, customer, phone, total, body.slip_url, slip_amount, slip_ref, source="auto")
            return {"success": True, "verified": True, "amount": slip_amount, "ref": slip_ref}

        # ---- 1010 ธนาคารกำลังตรวจ → ไม่ให้ลูกค้ารอ: แจ้งทันที + เข้าคิว cron ----
        if result["code"] == 1010:
            sb.table("orders").update({"slip_url": body.slip_url, "slip_status": "bank_pending"}).eq("order_id", body.order_id).execute()
            _pending_slips[body.order_id] = {"attempts": 0, "slip_url": body.slip_url}
            print(f"[SlipOK] {body.order_id} 1010 (ธนาคารกำลังตรวจ) → เข้าคิวเช็คเบื้องหลัง + แจ้งลูกค้าแล้ว")
            await _notify_customer(sb, body.order_id, phone, customer,
                f"VeLA Cold Brew: รับสลิปออเดอร์ #{body.order_id} แล้วค่ะ 🧾\n"
                f"ธนาคารกำลังยืนยันรายการโอนอยู่ ระบบจะตรวจให้อัตโนมัติภายในไม่กี่นาที\n"
                f"ไม่ต้องส่งสลิปซ้ำนะคะ พอเรียบร้อยจะแจ้งผลให้อีกทีค่ะ 🐰\n"
                f"ดูสถานะ: velacoldbrew.com/account",
                f"VeLA Cold Brew: รับสลิปออเดอร์ #{body.order_id} แล้วค่ะ ธนาคารกำลังยืนยันรายการโอน ระบบจะตรวจให้อัตโนมัติภายในไม่กี่นาที ไม่ต้องส่งซ้ำ เดี๋ยวแจ้งผลอีกทีค่ะ",
                "payment_checking")
            return {"success": True, "verified": False, "pending": True,
                    "reason": "รับสลิปแล้ว กำลังตรวจสอบกับธนาคาร เดี๋ยวแจ้งผลให้นะคะ"}

        # ---- error แข็ง (1012/1013/1014/อื่นๆ/ล่ม) → manual ----
        slip_error = _slip_manual_error(result, body.order_id)
        print(f"[SlipOK] {body.order_id} → ✗ manual err={slip_error}")
        sb.table("orders").update({"slip_url": body.slip_url, "slip_status": "pending_review"}).eq("order_id", body.order_id).execute()
        await send_line_notify(ADMIN_LINE_USER_ID,
            f"💳 ลูกค้าส่งสลิปแล้ว!\nชื่อ: {customer}" + (f" ({phone})" if phone else "") +
            f"\nOrder: {body.order_id}" + (f"\nยอด order: ฿{total:,.0f}" if total else "") +
            f"\n⚠️ {slip_error}\nกรุณายืนยันชำระเงินใน /admin/orders")
        return {"success": True, "verified": False, "reason": slip_error}
    finally:
        _slip_inflight.discard(body.order_id)


async def recheck_pending_slips():
    """[cron ทุก 2 นาที] ยิงเช็คสลิปที่ค้าง bank_pending (ธนาคารกำลังตรวจ) ซ้ำเบื้องหลัง
    ผ่าน → auto-confirm + แจ้งลูกค้า | ครบ SLIP_RECHECK_MAX รอบยังไม่ผ่าน → ส่งให้ admin ตรวจเอง
    ลูกค้าไม่ต้องรอหน้าค้าง / ไม่ต้องส่งสลิปซ้ำ"""
    if not SLIPOK_API_KEY:
        return
    sb = get_supabase()
    try:
        res = sb.table("orders").select(
            "order_id,customer,phone,total,status,slip_url"
        ).eq("slip_status", "bank_pending").execute()
    except Exception as e:
        print(f"[SlipOK-recheck] query error: {e}")
        return
    rows = res.data or []
    if not rows:
        return
    print(f"[SlipOK-recheck] เช็คสลิปค้างธนาคาร {len(rows)} ใบ")
    for order in rows:
        oid      = order["order_id"]
        # ชำระ/ยกเลิกไปแล้ว (เช่น admin กด confirm เอง) → เอาออกจากคิว
        if order.get("status") in ("ชำระแล้ว", "เตรียมจัดส่ง", "จัดส่งแล้ว", "จัดส่งสำเร็จ", "ยกเลิก"):
            _pending_slips.pop(oid, None)
            continue
        slip_url = order.get("slip_url")
        if not slip_url:
            _pending_slips.pop(oid, None)
            continue
        customer = order.get("customer", "ลูกค้า")
        phone    = order.get("phone", "")
        total    = float(order.get("total") or 0)
        meta = _pending_slips.setdefault(oid, {"attempts": 0, "slip_url": slip_url})
        meta["attempts"] += 1

        await asyncio.sleep(0.4)   # กันยิง SlipOK รัวเกินตอนมีหลายใบ
        result = await _slipok_verify_once(slip_url)

        # ผ่านแล้ว
        if result["ok"]:
            slip_amount, slip_ref = result["amount"], result["ref"]
            if _slip_underpaid(slip_amount, total):
                sb.table("orders").update({"slip_status": "pending_review"}).eq("order_id", oid).execute()
                _pending_slips.pop(oid, None)
                await send_line_notify(ADMIN_LINE_USER_ID,
                    f"💳 สลิปผ่านแล้วแต่ยอดไม่พอ (เช็คเบื้องหลัง)\nชื่อ: {customer}" + (f" ({phone})" if phone else "") +
                    f"\nOrder: {oid}\n⚠️ ยอดสลิป ฿{(slip_amount or 0):,.0f} < ออเดอร์ ฿{total:,.0f} — โปรดตรวจใน /admin/orders")
                continue
            print(f"[SlipOK-recheck] {oid} → ✓ verified (รอบ {meta['attempts']}) slip=฿{(slip_amount or 0):.0f}")
            await _finalize_slip_paid(sb, oid, customer, phone, total, slip_url, slip_amount, slip_ref, source="recheck")
            continue

        # ยังรอธนาคาร (1010)
        if result["code"] == 1010:
            if meta["attempts"] >= SLIP_RECHECK_MAX:
                sb.table("orders").update({"slip_status": "pending_review"}).eq("order_id", oid).execute()
                _pending_slips.pop(oid, None)
                print(f"[SlipOK-recheck] {oid} → ยอมแพ้หลัง {meta['attempts']} รอบ (ธนาคารยังไม่ยืนยัน) → manual")
                await send_line_notify(ADMIN_LINE_USER_ID,
                    f"⏳ สลิปรอธนาคารนานเกิน — ตรวจอัตโนมัติไม่ผ่านหลังลอง {meta['attempts']} รอบ (~{meta['attempts']*2} นาที)\n"
                    f"ชื่อ: {customer}" + (f" ({phone})" if phone else "") +
                    f"\nOrder: {oid}" + (f"\nยอด order: ฿{total:,.0f}" if total else "") +
                    f"\nลูกค้าจ่ายแล้ว โปรดเช็คยอดเข้าบัญชีแล้วยืนยันใน /admin/orders")
            else:
                print(f"[SlipOK-recheck] {oid} ยัง 1010 (รอบ {meta['attempts']}/{SLIP_RECHECK_MAX})")
            continue

        # error แข็ง → หยุด recheck ส่งให้ admin
        se = _slip_manual_error(result, oid)
        sb.table("orders").update({"slip_status": "pending_review"}).eq("order_id", oid).execute()
        _pending_slips.pop(oid, None)
        print(f"[SlipOK-recheck] {oid} → ✗ manual err={se}")
        await send_line_notify(ADMIN_LINE_USER_ID,
            f"💳 สลิปตรวจอัตโนมัติไม่ผ่าน (เช็คเบื้องหลัง)\nชื่อ: {customer}" + (f" ({phone})" if phone else "") +
            f"\nOrder: {oid}\n⚠️ {se}\nกรุณายืนยันใน /admin/orders")


class PaymentSmsRequest(BaseModel):
    order_id: str
    message: Optional[str] = None

@app.post("/admin/send-payment-sms")
async def send_payment_sms(body: PaymentSmsRequest, x_api_key: str = Header(default="")):
    """ส่ง SMS แจ้งลูกค้าให้ชำระเงิน (แอดมินกดจากหน้า Orders) — ส่งซ้ำได้"""
    check_admin_key(x_api_key)
    sb = get_supabase()
    res = sb.table("orders").select("customer,phone,total,status").eq("order_id", body.order_id).execute()
    order = res.data[0] if res.data else None
    if not order:
        raise HTTPException(status_code=404, detail="ไม่พบออเดอร์")
    phone = (order.get("phone") or "").strip()
    if not phone or phone == "-" or len(phone) < 9:
        raise HTTPException(status_code=400, detail="ออเดอร์นี้ไม่มีเบอร์โทรที่ส่ง SMS ได้")
    customer = order.get("customer") or "ลูกค้า"
    total = int(float(order.get("total") or 0))
    msg = body.message or (
        f"VeLA Cold Brew: กรุณาชำระออเดอร์ #{body.order_id} ยอด {total} บาท "
        f"ที่ velacoldbrew.com เมนูบัญชีของฉัน (เข้าสู่ระบบด้วยเบอร์นี้) ขอบคุณค่ะ"
    )
    ok = await send_sms(phone, msg, barcode=body.order_id, status="payment_reminder", customer=customer, force=True)
    if not ok:
        raise HTTPException(status_code=502, detail="ส่ง SMS ไม่สำเร็จ (เช็คเครดิต/คีย์ SMS)")
    return {"success": True, "phone": phone}


@app.get("/orders/qr/{order_id}")
async def get_order_qr(order_id: str):
    """สร้าง PromptPay QR Code เฉพาะ order นี้ พร้อม ref1=order_id"""
    if not PROMPTPAY_ID:
        raise HTTPException(status_code=500, detail="PROMPTPAY_ID not configured")

    sb = get_supabase()
    res = sb.table("orders").select("total,status").eq("order_id", order_id).execute()
    if not res.data:
        raise HTTPException(status_code=404, detail="order not found")
    order = res.data[0]
    total = float(order.get("total") or 0)

    try:
        from promptpay import qrcode as pp_qrcode
        import qrcode as qr_lib
        import io, base64

        # สร้าง PromptPay payload พร้อม amount และ ref1=order_id
        payload = pp_qrcode.generate_payload(
            PROMPTPAY_ID,
            {"amount": total, "ref1": order_id[:20]}  # ref1 max 20 chars
        )

        # สร้าง QR image
        img = qr_lib.make(payload, error_correction=qr_lib.constants.ERROR_CORRECT_M)
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        b64 = base64.b64encode(buf.getvalue()).decode()

        return {
            "order_id": order_id,
            "amount":   total,
            "payload":  payload,
            "qr_base64": f"data:image/png;base64,{b64}",
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"QR generation error: {e}")




async def _mark_first_order_used(sb, order_id: str):
    """mark first_order_used = true ถ้า order นี้ใช้ส่วนลด 50% ครั้งแรก"""
    try:
        res = sb.table("orders").select("phone,first_order_discount").eq("order_id", order_id).execute()
        if not res.data:
            return
        order = res.data[0]
        if order.get("first_order_discount"):
            phone = order.get("phone")
            if phone:
                sb.table("customers").upsert({
                    "phone":            phone,
                    "first_order_used": True,
                }, on_conflict="phone").execute()
                print(f"[first_order] marked used for {phone}")
    except Exception as e:
        print(f"[first_order] mark error: {e}")

def _loyalty_identity(sb, order: dict):
    """คืน (phone, customer_name) สำหรับผูกแต้ม — ผูกกับ 'บัญชีคนที่ login สั่ง' เสมอ
    ลำดับความสำคัญ: LINE (line_user_id → เบอร์บัญชี) > เบอร์บัญชีที่ login (account_phone, ครอบคลุม OTP) > เบอร์ในออเดอร์ (guest)
    เพื่อกันเคสส่งหลายที่อยู่/เบอร์ผู้รับต่างกัน แล้วแต้มกระจาย"""
    # เบอร์บัญชีที่ login (LINE/OTP) มาก่อนเบอร์ผู้รับในออเดอร์
    phone = order.get("account_phone") or order.get("phone") or ""
    name  = order.get("customer") or ""
    luid  = order.get("line_user_id") or ""
    if luid:
        try:
            c = sb.table("customers").select("phone,name,display_name").eq("line_user_id", luid).execute()
            if c.data:
                acc_phone = c.data[0].get("phone")
                if acc_phone:
                    phone = acc_phone  # ใช้เบอร์บัญชีของคนสั่ง ไม่ใช่เบอร์ผู้รับ
                name = c.data[0].get("name") or c.data[0].get("display_name") or name
        except Exception as e:
            print(f"[loyalty] identity error: {e}")
    return phone, name


async def _award_points(sb, order_id: str):
    """ให้ point จาก order — แยกออกมาเพื่อให้เรียกซ้ำได้"""
    res = sb.table("orders").select("*").eq("order_id", order_id).execute()
    if not res.data:
        return
    order = res.data[0]
    if (order.get("channel") or "web") != "web":
        return  # สะสมแต้มเฉพาะออเดอร์ในระบบเว็บตัวเอง
    from_sku = order.get("sku", "")
    phone, customer = _loyalty_identity(sb, order)  # ผูกแต้มเข้าบัญชีคนสั่ง (login)
    # คำนวณ point จาก SKU (100ml = 1 point) — ใช้ parser ตัวเดียวกับ confirm-payment
    # (เดิมเช็คแค่ '1L'/'1000' ในชื่อ ทำให้ sku เว็บ 'Dark x1' นับเป็น 0 → ไม่ได้แต้ม)
    total_ml = parse_shopee_sku_ml(from_sku)
    points = total_ml / 100
    if points > 0 and phone:
        try:
            sb.table("point_ledger").upsert({
                "order_id":   order_id,
                "phone":      phone,
                "customer":   customer,
                "channel":    order.get("channel", "web"),
                "ml_total":   total_ml,
                "points":     points,
                "order_date": order.get("order_date", datetime.utcnow().strftime("%Y-%m-%d")),
            }, on_conflict="order_id").execute()
        except Exception as e:
            print(f"[point_ledger] {order_id}: {e}")


def _award_points_delivered(sb, order_id: str) -> float:
    """ให้แต้มตอนออเดอร์ 'ส่งถึงแล้ว' — ทุกช่องทาง (web/shopee/line) · idempotent (เช็คแถว earn เดิม)
    ใช้ points_for_order (parser รองรับ Shopee) · ผูกเบอร์ด้วย _loyalty_identity · คืนแต้มที่ให้ (0 ถ้าไม่ให้)"""
    try:
        res = sb.table("orders").select("*").eq("order_id", order_id).execute()
        if not res.data:
            return 0.0
        o = res.data[0]
        # มีแถว earn แล้ว → ข้าม (กันซ้ำ และกันทับกรณีเคยหักคืน)
        ex = sb.table("point_ledger").select("order_id").eq("order_id", order_id).eq("kind", "earn").limit(1).execute()
        if ex.data:
            return 0.0
        phone, customer = _loyalty_identity(sb, o)
        phone = (phone or "").strip()
        if not phone or phone == "-":
            return 0.0
        pts, ml, _unknown = points_for_order(sb, o.get("sku") or "")
        if pts <= 0:
            return 0.0
        sb.table("point_ledger").insert({
            "order_id":   order_id,
            "phone":      phone,
            "customer":   customer,
            "channel":    o.get("channel") or "shopee",
            "kind":       "earn",
            "ml_total":   ml,
            "points":     pts,
            "order_date": o.get("order_date") or datetime.utcnow().strftime("%Y-%m-%d"),
        }).execute()
        print(f"[points] earn {order_id} +{pts} ({o.get('channel') or 'shopee'}, delivered)")
        return pts
    except Exception as e:
        print(f"[points] award delivered error {order_id}: {e}")
        return 0.0


def _reverse_points(sb, order_id: str, reason: str = "พัสดุตีกลับ/คืนเงิน") -> float:
    """หักแต้มคืนเมื่อออเดอร์ตีกลับ/คืนเงิน — insert แถว reverse (ลบ) เท่ากับ earn ของออเดอร์นั้น
    idempotent: ใช้ order_id 'rev-<oid>' (ไม่ชน unique เดิม) · คืนจำนวนแต้มที่หัก"""
    try:
        er = sb.table("point_ledger").select("*").eq("order_id", order_id).eq("kind", "earn").limit(1).execute()
        if not er.data:
            return 0.0   # ไม่เคยได้แต้ม → ไม่ต้องหัก
        e = er.data[0]
        pts = float(e.get("points") or 0)
        if pts <= 0:
            return 0.0
        rev_id = f"rev-{order_id}"
        ex = sb.table("point_ledger").select("order_id").eq("order_id", rev_id).limit(1).execute()
        if ex.data:
            return 0.0   # หักคืนไปแล้ว
        sb.table("point_ledger").insert({
            "order_id":   rev_id,
            "phone":      e.get("phone"),
            "customer":   e.get("customer"),
            "channel":    e.get("channel"),
            "kind":       "reverse",
            "ml_total":   -(int(e.get("ml_total") or 0)),
            "points":     -pts,
            "order_date": datetime.utcnow().strftime("%Y-%m-%d"),
            "note":       reason,
        }).execute()
        print(f"[points] reverse {order_id} -{pts} ({reason})")
        return pts
    except Exception as ex:
        print(f"[points] reverse error {order_id}: {ex}")
        return 0.0


class PointsAdjustBody(BaseModel):
    phone:  str
    delta:  float            # + เพิ่ม / − ลด
    reason: str              # บังคับใส่เหตุผล

@app.post("/admin/points/adjust")
async def admin_points_adjust(body: PointsAdjustBody, x_api_key: str = Header(default="")):
    """ปรับแต้มลูกค้าด้วยมือ (admin) — บังคับใส่เหตุผล · บันทึกเป็นแถว kind='adjust'"""
    check_admin_key(x_api_key)
    ph = _norm_phone(body.phone or "")
    reason = (body.reason or "").strip()
    if not ph:
        raise HTTPException(status_code=400, detail="ต้องระบุเบอร์")
    if not reason:
        raise HTTPException(status_code=400, detail="ต้องระบุเหตุผล")
    if not body.delta:
        raise HTTPException(status_code=400, detail="delta ต้องไม่เป็น 0")
    import secrets as _sx
    sb = get_supabase()
    sb.table("point_ledger").insert({
        "order_id":   f"adj-{_sx.token_hex(6)}",
        "phone":      ph,
        "customer":   "",
        "channel":    "admin",
        "kind":       "adjust",
        "ml_total":   0,
        "points":     round(float(body.delta), 1),
        "order_date": datetime.utcnow().strftime("%Y-%m-%d"),
        "note":       reason,
    }).execute()
    return {"success": True, "phone": ph, "delta": round(float(body.delta), 1), "reason": reason}

@app.post("/admin/points/reverse")
async def admin_points_reverse(order_id: str, reason: str = "คืนเงิน/ยกเลิก (admin)", x_api_key: str = Header(default="")):
    """หักแต้มคืนของออเดอร์ด้วยมือ (เช่น refund ที่ระบบมองไม่เห็น)"""
    check_admin_key(x_api_key)
    pts = _reverse_points(get_supabase(), (order_id or "").strip(), reason)
    return {"success": True, "order_id": order_id, "reversed_points": pts}


@app.post("/admin/backfill-points")
async def backfill_points(x_api_key: str = Header(default="")):
    """คำนวณแต้มย้อนหลังให้ออเดอร์เว็บที่ชำระแล้วทุกใบ (idempotent — รันซ้ำได้ ไม่ซ้ำแต้ม)
    แก้เคสที่ auto-verify แล้วไม่ได้แต้มเพราะบั๊ก _award_points เดิม"""
    check_admin_key(x_api_key)
    sb = get_supabase()
    PAID = ["ชำระแล้ว", "เตรียมจัดส่ง", "จัดส่งแล้ว", "จัดส่งสำเร็จ"]
    res = sb.table("orders").select("order_id").eq("channel", "web").in_("status", PAID).execute()
    order_ids = [r["order_id"] for r in (res.data or [])]
    processed = 0
    for oid in order_ids:
        try:
            await _award_points(sb, oid)
            processed += 1
        except Exception as e:
            print(f"[backfill-points] {oid}: {e}")
    print(f"[backfill-points] เช็ค {len(order_ids)} ออเดอร์เว็บที่ชำระแล้ว")
    return {"success": True, "checked": len(order_ids), "processed": processed}


@app.post("/admin/backfill-points-all")
async def backfill_points_all(since: str = "2026-09-01", x_api_key: str = Header(default="")):
    """backfill แต้มย้อนหลัง "ทุกช่องทาง" (รวม Shopee) ให้ออเดอร์ที่ส่งถึงแล้วตั้งแต่ since
    additive + idempotent (ข้ามถ้ามี earn แล้ว ไม่ลบของเดิม) · ใช้ points_for_order · ตีกลับ → หักคืน"""
    check_admin_key(x_api_key)
    sb = get_supabase()
    done = sb.table("orders").select("order_id").gte("order_date", since).eq("status", "จัดส่งสำเร็จ").execute()
    rows = done.data or []
    awarded = 0
    total = 0.0
    for r in rows:
        pts = _award_points_delivered(sb, r["order_id"])
        if pts > 0:
            awarded += 1
            total += pts
    rev = sb.table("orders").select("order_id").gte("order_date", since).eq("status", "ตีกลับ").execute()
    reversed_cnt = 0
    for r in (rev.data or []):
        if _reverse_points(sb, r["order_id"], "พัสดุตีกลับ (backfill)") > 0:
            reversed_cnt += 1
    print(f"[backfill-all] delivered {len(rows)} → awarded {awarded} (+{round(total,1)}) · reversed {reversed_cnt}")
    return {"success": True, "since": since, "delivered_checked": len(rows),
            "awarded": awarded, "points_added": round(total, 1), "reversed": reversed_cnt}


async def confirm_payment(order_id: str, x_api_key: str = Header(default="")):
    """ยืนยันการชำระเงิน — อัปเดตสถานะเป็น 'ชำระแล้ว' และให้ point ทันที"""
    check_admin_key(x_api_key)
    sb = get_supabase()

    res = sb.table("orders").select("*").eq("order_id", order_id).execute()
    if not res.data:
        raise HTTPException(status_code=404, detail=f"ไม่พบ order_id: {order_id}")
    order = res.data[0]

    paid_at = datetime.utcnow().isoformat()

    sb.table("orders").update({
        "status":  "ชำระแล้ว",
        "paid_at": paid_at,
    }).eq("order_id", order_id).execute()

    phone = order.get("phone")
    point_result = None
    # สะสมแต้มเฉพาะออเดอร์ในระบบเว็บตัวเอง (ไม่รวม Shopee)
    if phone and (order.get("channel") or "web") == "web":
        pt_phone, pt_customer = _loyalty_identity(sb, order)  # ผูกแต้มเข้าบัญชีคนสั่ง (login)
        ml = parse_shopee_sku_ml(order.get("sku") or "")
        order_date = order.get("order_date") or datetime.utcnow().strftime("%Y-%m-%d")
        try:
            sb.table("point_ledger").upsert({
                "order_id":   order_id,
                "phone":      pt_phone,
                "customer":   pt_customer,
                "channel":    order.get("channel") or "web",
                "ml_total":   ml,
                "points":     ml / 100,
                "order_date": order_date,
            }, on_conflict="order_id").execute()
            point_result = {"ml_total": ml, "points": ml / 100}
        except Exception as e:
            print(f"[point_ledger] insert error (confirm-payment {order_id}): {e}")

    return {
        "success":  True,
        "order_id": order_id,
        "status":   "ชำระแล้ว",
        "paid_at":  paid_at,
        "points":   point_result,
    }


class AddShippingRequest(BaseModel):
    order_id:      str
    tracking:      str
    carrier:       str = "Thaipost"
    ship_date:     Optional[str] = None
    weight_g:      Optional[int] = None
    shipping_cost: Optional[float] = None


@app.post("/admin/add-shipping")
async def add_shipping(body: AddShippingRequest, x_api_key: str = Header(default="")):
    """เพิ่มข้อมูลการจัดส่งจากหน้า admin — บันทึกลง shipping และ shipments"""
    check_admin_key(x_api_key)
    sb = get_supabase()

    ship_date = body.ship_date or datetime.utcnow().strftime("%Y-%m-%d")
    trk = body.tracking.strip().upper()
    # ชื่อขนส่งจริง — อิงจากเลข tracking เป็นหลัก (TH=Flash, SXF=KEX, JM=POST SABUY) แล้วค่อย fallback ที่ admin เลือก
    carrier = business_carrier(trk, body.carrier)

    # บันทึกลง shipping table
    sb.table("shipping").upsert({
        "order_id":      body.order_id,
        "ship_date":     ship_date,
        "carrier":       carrier,
        "tracking":      trk,
        "weight_g":      body.weight_g,
        "shipping_cost": body.shipping_cost,
    }, on_conflict="tracking").execute()

    # อัปเดตสถานะ order
    # ใส่เลขพัสดุจริง → "เตรียมจัดส่ง" (คีเลข/แปะ label แล้ว แต่ขนส่งยังไม่รับพัสดุ)
    #   cron จะเลื่อนเป็น "จัดส่งแล้ว" อัตโนมัติเมื่อขนส่ง scan รับพัสดุจริง (accepted/in_transit)
    # ออเดอร์ส่งเอง (ไม่มีเลข/"-") → ข้ามไป "จัดส่งแล้ว" เลย เพราะไม่มีเลขให้ cron ตามความเคลื่อนไหว
    self_delivery = (not trk) or trk == "-"
    new_status = "จัดส่งแล้ว" if self_delivery else "เตรียมจัดส่ง"
    sb.table("orders").update({
        "status":    new_status,
        "ship_date": ship_date,
    }).eq("order_id", body.order_id).execute()

    # อัปเดตค่าส่งจริง + กำไรสุทธิ ในบัญชี (เฉพาะออเดอร์เว็บที่มีแถวบัญชีอยู่แล้ว)
    if body.shipping_cost is not None:
        try:
            acc = sb.table("accounting").select("revenue,coffee_cost,packaging,other") \
                .eq("order_id", body.order_id).execute()
            if acc.data:
                a = acc.data[0]
                ship = float(body.shipping_cost or 0)
                net = round(float(a.get("revenue") or 0) - float(a.get("coffee_cost") or 0)
                            - float(a.get("packaging") or 0) - ship - float(a.get("other") or 0), 2)
                sb.table("accounting").update({"shipping": ship, "net_profit": net}) \
                    .eq("order_id", body.order_id).execute()
        except Exception as e:
            print(f"[add-shipping] accounting update error: {e}")

    # เพิ่มลง shipments (ระบบติดตาม) — เฉพาะพัสดุที่มีเลข tracking จริงเท่านั้น
    # ออเดอร์ส่งเอง (ไม่มีเลข/"-") ไม่ต้องเข้าระบบติดตาม ไม่งั้นจะค้างเป็น barcode ว่างให้ cron เช็คทุกวัน
    if not self_delivery:
        existing = sb.table("shipments").select("barcode").eq("barcode", trk).execute()
        if not existing.data:
            sb.table("shipments").insert({"barcode": trk, "status": "pending"}).execute()

    # หมายเหตุ (28/07): ไม่ยิงแจ้ง "จัดส่งแล้ว" ตรงนี้อีกต่อไป
    # เพราะตอนคีเลขเข้า ShipSmile ของยังไม่ออกจริง → ลูกค้าจะได้ SMS เร็วไป
    # ระบบจะแจ้ง "ร้านได้จัดกาแฟของคุณแล้ว 📦 + ลิงก์ติดตาม" อัตโนมัติจาก cron
    # ตอนขนส่ง scan รับพัสดุจริง (pending → in_transit → template 'accepted')
    return {"success": True, "order_id": body.order_id, "tracking": body.tracking.strip().upper()}


# ============================================================
#  Auto-import เลขแทรกจากใบเสร็จ ShipSmile (VeLA_WEB_BILL_*.pdf)
#  parse ด้วย PyMuPDF (อ่านไทยเป๊ะ) → จับคู่ order ด้วย ชื่อ+ซิป → พร้อมส่ง
# ============================================================
_SHIP_TRACK_RE = re.compile(r'^[A-Z]{2,4}\d{8,}[A-Z]{0,2}$')
# component ค่าส่งในบิล ShipSmile (แต่ละตัว label อยู่คนละบรรทัดกับตัวเลข)
_SHIP_COST_LABELS = ("ค่าขนส่ง", "ค่าน้ำมันส่วนเพิ่ม", "ค่าพื้นที่พิเศษ")
_SHIP_AMT_RE = re.compile(r'฿\s*([\d,]+(?:\.\d+)?)')

def _parse_ship_bill(data: bytes) -> list:
    """อ่านใบเสร็จ ShipSmile → [{tracking, carrier, name, zip, weight_g, cost}] ต่อรายการ
    cost = ค่าขนส่ง + ค่าน้ำมันส่วนเพิ่ม (+ ค่าพื้นที่พิเศษ ถ้ามี) ของกล่องนั้น
    หมายเหตุรูปแบบบิล: label เช่น '- ค่าขนส่ง' อยู่บรรทัดบน แล้วตัวเลข '฿32.00' อยู่บรรทัดถัดไป
    ยอดรวมท้ายบิล (ยอดเงินสุทธิ/ยอดรวม) ไม่มี label ค่าส่งนำหน้า → ไม่ถูกนับเข้า cost"""
    import pymupdf
    doc = pymupdf.open(stream=data, filetype="pdf")
    text = "\n".join(pg.get_text() for pg in doc)
    lines = [l.strip() for l in text.split("\n")]
    items, cur, want_cost = [], None, False
    for l in lines:
        m = re.match(r'^\d+\.\s+.*?(\d{5})\s*$', l)   # "1. ช่องนนทรี 10120"
        if m:
            if cur:
                items.append(cur)
            cur = {"tracking": "", "carrier": "", "name": "", "zip": m.group(1),
                   "weight_g": None, "cost": 0.0}
            want_cost = False
            continue
        if cur is None:
            continue
        # บรรทัดก่อนหน้าเป็น label ค่าส่ง → บรรทัดนี้คือตัวเลข '฿XX.XX' ให้บวกเข้า cost
        if want_cost:
            ma = _SHIP_AMT_RE.search(l)
            if ma:
                try: cur["cost"] += float(ma.group(1).replace(",", ""))
                except ValueError: pass
            want_cost = False
            continue
        lbl = l.lstrip("- ").strip()
        if lbl in _SHIP_COST_LABELS:
            want_cost = True
            continue
        if _SHIP_TRACK_RE.match(l):
            cur["tracking"] = l
        elif l.startswith("ขนส่ง") and ":" in l:
            cur["carrier"] = l.split(":", 1)[1].strip()
        elif l.startswith("ผู้รับ") and ":" in l:
            cur["name"] = l.split(":", 1)[1].strip()
        else:
            mw = re.search(r'([\d,]+)\s*g\.', l)
            if mw and cur["weight_g"] is None:
                try: cur["weight_g"] = int(mw.group(1).replace(",", ""))
                except ValueError: pass
    if cur:
        items.append(cur)
    # ปัดทศนิยม cost ให้เรียบร้อย
    for it in items:
        it["cost"] = round(it.get("cost") or 0.0, 2)
    return [it for it in items if it["tracking"]]


def _norm_ship_name(s: str) -> str:
    s = (s or "")
    for p in ("คุณ", "khun", "Khun", "คุน", "K."):
        s = s.replace(p, "")
    return re.sub(r'\s+', '', s).strip().lower()


def _match_ship_order(cand: list, it: dict, used: set):
    """จับคู่รายการในบิลกับออเดอร์ที่ชำระแล้ว — คืน (order_id|None, confidence, candidates[])"""
    nb = _norm_ship_name(it.get("name"))
    z  = str(it.get("zip") or "")
    avail = [o for o in cand if o["order_id"] not in used]
    def nm(o): return _norm_ship_name(o.get("customer"))
    def zp(o): return str(o.get("zip") or "")
    hit = [o for o in avail if nb and nm(o) == nb and zp(o) == z]
    if len(hit) == 1: return hit[0]["order_id"], "high", []
    namec = [o for o in avail if nm(o) and (nb in nm(o) or nm(o) in nb)]
    nz = [o for o in namec if zp(o) == z]
    if len(nz) == 1: return nz[0]["order_id"], "high", []
    if len(namec) == 1: return namec[0]["order_id"], "name", []
    zipc = [o for o in avail if zp(o) == z]
    if len(zipc) == 1: return zipc[0]["order_id"], "zip", []
    pool = {o["order_id"]: o for o in (namec + zipc)}
    cands = [{"order_id": o["order_id"], "customer": o.get("customer"), "zip": o.get("zip")}
             for o in list(pool.values())[:8]]
    return None, "manual", cands


async def _apply_shipping(sb, order_id: str, tracking: str, carrier: str = "", ship_date: str = None,
                          shipping_cost=None):
    """เขียนเลขแทรก+ขนส่ง เข้า shipping + เลื่อนออเดอร์เป็นพร้อมส่ง
    ถ้าส่ง shipping_cost (>0) มาด้วย → บันทึกค่าส่งจริงลง shipping + อัปเดตกำไรสุทธิในบัญชี"""
    ship_date = ship_date or datetime.utcnow().strftime("%Y-%m-%d")
    trk = (tracking or "").strip().upper()
    car = business_carrier(trk, carrier)
    # แปลง shipping_cost → float ที่ใช้ได้จริง (รับเฉพาะค่า > 0 กันเขียนทับด้วย 0 ตอน parse พลาด)
    cost = None
    if shipping_cost not in (None, ""):
        try:
            cost = float(shipping_cost)
            if cost <= 0: cost = None
        except (TypeError, ValueError):
            cost = None
    # ครอบ db_execute (retry กัน Supabase Gateway Timeout) — สำคัญที่สุดคือ orders.update
    # ถ้า update สถานะหลุดเพราะ timeout ออเดอร์จะค้าง 'ชำระแล้ว' ทั้งที่เลขแทรกเข้าแล้ว
    ship_row = {"order_id": order_id, "ship_date": ship_date, "carrier": car, "tracking": trk}
    if cost is not None:
        ship_row["shipping_cost"] = cost
    db_execute(sb.table("shipping").upsert(ship_row, on_conflict="tracking"),
               label="apply_shipping.shipping")
    self_delivery = (not trk) or trk == "-"
    db_execute(sb.table("orders").update({
        "status":    "จัดส่งแล้ว" if self_delivery else "เตรียมจัดส่ง",
        "ship_date": ship_date,
    }).eq("order_id", order_id), label="apply_shipping.orders")
    if not self_delivery:
        ex = db_execute(sb.table("shipments").select("barcode").eq("barcode", trk),
                        label="apply_shipping.shipments_check")
        if not ex.data:
            db_execute(sb.table("shipments").insert({"barcode": trk, "status": "pending"}),
                       label="apply_shipping.shipments_insert")
    # อัปเดตค่าส่งจริง + กำไรสุทธิ ในบัญชี (เฉพาะออเดอร์ที่มีแถวบัญชีอยู่แล้ว)
    if cost is not None:
        try:
            acc = sb.table("accounting").select("revenue,coffee_cost,packaging,other") \
                .eq("order_id", order_id).execute()
            if acc.data:
                a = acc.data[0]
                net = round(float(a.get("revenue") or 0) - float(a.get("coffee_cost") or 0)
                            - float(a.get("packaging") or 0) - cost - float(a.get("other") or 0), 2)
                sb.table("accounting").update({"shipping": cost, "net_profit": net}) \
                    .eq("order_id", order_id).execute()
        except Exception as e:
            print(f"[apply_shipping] accounting update error ({order_id}): {e}")


@app.post("/admin/parse-shipping-bill")
async def parse_shipping_bill(file: UploadFile = File(...), x_api_key: str = Header(default="")):
    """อัปโหลดใบเสร็จ ShipSmile → คืน preview การจับคู่ (ยังไม่ commit)"""
    check_admin_key(x_api_key)
    data = await file.read()
    try:
        items = _parse_ship_bill(data)
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"อ่าน PDF ไม่สำเร็จ: {e}")
    if not items:
        raise HTTPException(status_code=400, detail="ไม่พบรายการเลขแทรกในไฟล์ (ตรวจว่าเป็นใบเสร็จ ShipSmile)")
    sb = get_supabase()
    cand = (sb.table("orders").select("order_id,customer,zip,phone,status")
            .eq("status", "ชำระแล้ว").limit(1000).execute().data) or []
    used, out = set(), []
    for it in items:
        oid, conf, cands = _match_ship_order(cand, it, used)
        if oid:
            used.add(oid)
        out.append({**it, "order_id": oid, "confidence": conf, "candidates": cands})
    return {"success": True, "count": len(out), "matched": len(used), "items": out,
            "orders": [{"order_id": o["order_id"], "customer": o.get("customer"), "zip": o.get("zip")} for o in cand]}


class ApplyBillRequest(BaseModel):
    items: list

@app.post("/admin/apply-shipping-bill")
async def apply_shipping_bill(body: ApplyBillRequest, x_api_key: str = Header(default="")):
    """ยืนยัน preview → เขียนเลขแทรกเข้าออเดอร์จริง (พร้อมส่ง)"""
    check_admin_key(x_api_key)
    sb = get_supabase()
    applied, errors = [], []
    for raw in (body.items or []):
        if not isinstance(raw, dict):
            continue
        oid = (raw.get("order_id") or "").strip()
        trk = (raw.get("tracking") or "").strip()
        car = (raw.get("carrier") or "").strip()
        cost = raw.get("cost")
        if cost in (None, ""):
            cost = raw.get("shipping_cost")
        if not oid or not trk:
            continue
        try:
            await _apply_shipping(sb, oid, trk, car, shipping_cost=cost)
            applied.append(oid)
        except Exception as e:
            errors.append({"order_id": oid, "error": str(e)})
    return {"success": True, "applied": applied, "errors": errors}


class FixTrackingRequest(BaseModel):
    order_id: str
    tracking: str                       # เลขพัสดุใหม่ (ที่ถูก)
    carrier:  Optional[str] = None      # ถ้าไม่ส่ง ใช้ business_carrier เดาจากเลข
    notify:   bool = True               # ยิงแจ้งเตือนเลขใหม่ให้ลูกค้า

@app.post("/admin/fix-tracking")
async def fix_tracking(body: FixTrackingRequest, x_api_key: str = Header(default="")):
    """แก้เลขพัสดุที่กรอกผิดของ order — อัปเดต shipping + shipments ให้ตรง แล้วยิงแจ้งเตือนเลขใหม่ให้ลูกค้า"""
    check_admin_key(x_api_key)
    sb = get_supabase()
    new_trk = body.tracking.strip().upper()
    if not new_trk or new_trk == "-":
        raise HTTPException(status_code=400, detail="ต้องระบุเลขพัสดุใหม่")
    carrier = business_carrier(new_trk, body.carrier or "Thaipost")

    o = sb.table("orders").select("customer,phone,ship_date").eq("order_id", body.order_id).execute()
    if not o.data:
        raise HTTPException(status_code=404, detail=f"ไม่พบ order_id: {body.order_id}")
    order = o.data[0]

    # หา shipping row เดิมของ order นี้ (เพื่อรู้เลขเก่าไปแก้ shipments)
    sh = sb.table("shipping").select("tracking").eq("order_id", body.order_id).execute()
    old_trk = (sh.data[0].get("tracking") if sh.data else "") or ""
    old_trk_up = old_trk.strip().upper()

    if new_trk == old_trk_up:
        # เลขเดิมถูกอยู่แล้ว — แค่ยิงแจ้งเตือนซ้ำถ้าต้องการ
        pass

    # 1) shipping — อัปเดตเลข + carrier (อิง order_id เป็นหลัก)
    if sh.data:
        sb.table("shipping").update({"tracking": new_trk, "carrier": carrier}).eq("order_id", body.order_id).execute()
    else:
        sb.table("shipping").upsert({
            "order_id":  body.order_id,
            "ship_date": order.get("ship_date") or datetime.utcnow().strftime("%Y-%m-%d"),
            "carrier":   carrier,
            "tracking":  new_trk,
        }, on_conflict="tracking").execute()

    # 2) shipments (ระบบติดตาม) — ย้ายเลขเก่า→ใหม่ + reset สถานะให้ cron เช็คเลขใหม่ใหม่
    moved = False
    if old_trk_up and old_trk_up != "-" and old_trk_up != new_trk:
        try:
            r = sb.table("shipments").update({
                "barcode": new_trk, "status": "pending", "status_th": "รอข้อมูล",
                "is_done": False, "latest_location": None,
            }).eq("barcode", old_trk_up).execute()
            moved = bool(r.data)
        except Exception as e:
            print(f"[fix-tracking] shipments move error: {e}")
    if not moved:
        exists = sb.table("shipments").select("barcode").eq("barcode", new_trk).execute()
        if not exists.data:
            sb.table("shipments").insert({"barcode": new_trk, "status": "pending"}).execute()

    # 3) แจ้งเตือนเลขใหม่ให้ลูกค้า (LINE ถ้าผูก ไม่งั้น SMS)
    notified = None
    if body.notify:
        ship_msg = (f"VeLA Cold Brew: อัปเดตเลขพัสดุออเดอร์ #{body.order_id} นะคะ 🚚\n"
                    f"ขนส่ง: {carrier} · เลขพัสดุ: {new_trk}\n"
                    f"ติดตามพัสดุ: velacoldbrew.com/track/{new_trk}")
        sms_ship = (f"VeLA Cold Brew: อัปเดตเลขพัสดุออเดอร์ #{body.order_id} ขนส่ง {carrier} "
                    f"เลขพัสดุ {new_trk} ติดตาม velacoldbrew.com/track/{new_trk}")
        # ใช้ status_tag แยกจาก "shipped" — กันชน unique (barcode,status) ใน sms_logs ตอน resend
        notified = await _notify_customer(sb, body.order_id, order.get("phone") or "", order.get("customer") or "",
                                          ship_msg, sms_ship, "tracking_updated")

    return {"success": True, "order_id": body.order_id,
            "old_tracking": old_trk_up or None, "new_tracking": new_trk,
            "carrier": carrier, "notified_via": notified}


class SetTrackingStatusBody(BaseModel):
    barcode:  Optional[str] = None     # เลขพัสดุ (SXF.../TH.../JM...)
    order_id: Optional[str] = None     # หรือระบุ order_id ก็ได้ (จะหาเลขพัสดุให้เอง)
    status:   str = "delivered"        # delivered | returned | in_transit | ...
    notify:   bool = False             # ส่งแจ้งลูกค้าด้วยไหม (ดีฟอลต์ไม่ส่ง — กันสแปมของเก่าที่เพิ่งมาเคลียร์)

@app.post("/admin/set-tracking-status")
async def set_tracking_status(body: SetTrackingStatusBody, x_api_key: str = Header(default="")):
    """Manual override สถานะพัสดุ — ใช้ตอน scraper อ่านไม่ได้/ไม่ครบ แต่เรารู้ว่าส่งถึงจริง
    ทำเหมือน cron: อัปเดต shipments + orders + ให้แต้ม (delivered) / หักคืน (returned) · idempotent
    ตัวอย่าง: {"barcode":"SXF112970001543","status":"delivered"}"""
    check_admin_key(x_api_key)
    sb = get_supabase()
    status = (body.status or "delivered").strip().lower()
    bc  = (body.barcode or "").strip().upper()
    oid = (body.order_id or "").strip()
    if not bc and not oid:
        raise HTTPException(status_code=400, detail="ต้องระบุ barcode หรือ order_id อย่างน้อยหนึ่งอย่าง")

    # เติมอีกฝั่งให้ครบ (barcode ↔ order_id ผ่านตาราง shipping)
    if bc and not oid:
        sr = sb.table("shipping").select("order_id").eq("tracking", bc).execute()
        oid = sr.data[0]["order_id"] if sr.data else ""
    if oid and not bc:
        sr = sb.table("shipping").select("tracking").eq("order_id", oid).execute()
        bc = (sr.data[0].get("tracking") or "").strip().upper() if sr.data else ""

    is_done   = status in DONE_STATUSES
    status_th = {"delivered": "จัดส่งสำเร็จ", "returned": "ตีกลับ",
                 "in_transit": "อยู่ระหว่างขนส่ง", "out_for_delivery": "กำลังนำจ่าย"}.get(status, status)

    # 1) shipments (ระบบติดตาม) — override ตรงๆ
    if bc and bc != "-":
        row = {"status": status, "status_th": status_th, "is_done": is_done,
               "last_checked_at": datetime.utcnow().isoformat()}
        exists = sb.table("shipments").select("barcode").eq("barcode", bc).execute()
        if exists.data:
            sb.table("shipments").update(row).eq("barcode", bc).execute()
        else:
            sb.table("shipments").insert({**row, "barcode": bc}).execute()

    # 2) orders + แต้ม (เฉพาะสถานะปลายทาง) — เหมือน cron ทุกประการ · idempotent
    points = None
    if oid and is_done:
        try:
            order_new = "ตีกลับ" if status == "returned" else "จัดส่งสำเร็จ"
            sb.table("orders").update({"status": order_new}).eq("order_id", oid).execute()
            if status == "returned":
                points = _reverse_points(sb, oid, "ปรับมือ: พัสดุตีกลับ")
            else:
                points = _award_points_delivered(sb, oid)   # idempotent (เช็คแถว earn อยู่แล้ว)
            print(f"[set-status] {bc or oid} → {status} · order {oid} · points={points}")
        except Exception as e:
            print(f"[set-status] order/points error: {e}")

    # 3) แจ้งลูกค้า (ถ้าสั่ง) — เฉพาะ delivered
    notified = None
    if body.notify and oid and status == "delivered":
        try:
            _or = sb.table("orders").select("phone,customer").eq("order_id", oid).execute()
            if _or.data and _or.data[0].get("phone"):
                _ln = (LINE_TEMPLATES.get("delivered") or "").replace("{barcode}", bc)
                _sm = (SMS_TEMPLATES.get("delivered")  or "").replace("{barcode}", bc)
                notified = await _notify_customer(sb, oid, _or.data[0]["phone"], _or.data[0].get("customer") or "",
                                                  _ln, _sm, "delivered")
        except Exception as e:
            print(f"[set-status] notify error: {e}")

    return {"success": True, "barcode": bc or None, "order_id": oid or None,
            "status": status, "is_done": is_done, "points": points, "notified_via": notified}


@app.post("/admin/sync-order-status")
async def sync_order_status(x_api_key: str = Header(default="")):
    """เชื่อมสถานะ orders ให้ตรงกับ shipments — พัสดุที่ส่งถึง/ตีกลับแล้ว → อัปเดต order ให้ตรง
    ใช้ sync ข้อมูลเก่าที่ค้าง 'จัดส่งแล้ว' ทั้งที่พัสดุถึงแล้ว (รันครั้งเดียวก็ได้)"""
    check_admin_key(x_api_key)
    sb = get_supabase()
    fixed = []
    done = sb.table("shipments").select("barcode,status").eq("is_done", True).execute()
    for s in (done.data or []):
        target = "ตีกลับ" if s.get("status") == "returned" else "จัดส่งสำเร็จ"
        sr = sb.table("shipping").select("order_id").eq("tracking", s["barcode"]).execute()
        if not sr.data:
            continue
        oid = sr.data[0]["order_id"]
        cur = sb.table("orders").select("status").eq("order_id", oid).execute()
        if cur.data and cur.data[0].get("status") not in (target,):
            sb.table("orders").update({"status": target}).eq("order_id", oid).execute()
            fixed.append({"order_id": oid, "from": cur.data[0].get("status"), "to": target})
    return {"success": True, "count": len(fixed), "fixed": fixed}


@app.post("/admin/backfill-web-accounting")
async def backfill_web_accounting(x_api_key: str = Header(default="")):
    """คำนวณต้นทุน/กำไรย้อนหลังให้ออเดอร์เว็บที่ยังไม่มี (เช่น ออเดอร์ก่อนมีระบบบัญชี)
    เฉพาะแถวที่ coffee_cost ยังว่าง/เป็น 0 — ไม่ทับของที่คำนวณไว้แล้ว"""
    check_admin_key(x_api_key)
    sb = get_supabase()
    # ค่าส่งจริงจาก shipping
    ship_map = {}
    for s in (sb.table("shipping").select("order_id,shipping_cost").execute().data or []):
        if s.get("order_id"):
            ship_map[s["order_id"]] = s.get("shipping_cost")
    # ออเดอร์เว็บ (WEB*)
    orders = sb.table("orders").select("order_id,order_date,customer,sku,total").or_("order_id.like.WEB*,order_id.like.LINE*").execute()
    # accounting เดิม (ดู revenue + coffee_cost)
    acc_map = {}
    for a in (sb.table("accounting").select("order_id,revenue,coffee_cost").or_("order_id.like.WEB*,order_id.like.LINE*").execute().data or []):
        acc_map[a["order_id"]] = a
    rows = []
    for o in (orders.data or []):
        oid = o["order_id"]
        existing = acc_map.get(oid) or {}
        # ข้ามถ้าคำนวณต้นทุนไว้แล้ว (coffee_cost > 0)
        if float(existing.get("coffee_cost") or 0) > 0:
            continue
        revenue = existing.get("revenue")
        if revenue is None:
            revenue = o.get("total") or 0
        coffee, packaging = _costs_from_sku_string(o.get("sku") or "")
        shipping = float(ship_map.get(oid) or 0)
        net = round(float(revenue or 0) - coffee - packaging - shipping, 2)
        rows.append({
            "order_id":   oid,
            "order_date": o.get("order_date"),
            "customer":   o.get("customer"),
            "revenue":    revenue,
            "shopee_net": revenue,
            "shopee_fee": 0,
            "shipping":   shipping,
            "coffee_cost": coffee,
            "packaging":  packaging,
            "other":      0,
            "net_profit": net,
            "note":       "web",
        })
    for i in range(0, len(rows), 50):
        sb.table("accounting").upsert(rows[i:i+50], on_conflict="order_id").execute()
    return {"success": True, "count": len(rows)}


@app.get("/admin/web-accounting")
async def web_accounting(x_api_key: str = Header(default="")):
    """ข้อมูลบัญชีออเดอร์เว็บ (อ่านผ่าน service key — ไม่เปิดตารางการเงินให้ anon)"""
    check_admin_key(x_api_key)
    sb = get_supabase()
    acc = sb.table("accounting") \
        .select("order_id,order_date,customer,revenue,shopee_fee,shipping,coffee_cost,packaging,other,net_profit") \
        .or_("order_id.like.WEB*,order_id.like.LINE*").order("order_date", desc=True).limit(3000).execute()
    st = {}
    for o in (sb.table("orders").select("order_id,status").or_("order_id.like.WEB*,order_id.like.LINE*").limit(3000).execute().data or []):
        st[o["order_id"]] = o.get("status")
    rows = acc.data or []
    for r in rows:
        r["status"] = st.get(r["order_id"], "")
    return {"rows": rows}


class SetShippingCostRequest(BaseModel):
    order_id: str
    shipping: float

@app.post("/admin/accounting/set-shipping")
async def set_accounting_shipping(body: SetShippingCostRequest, x_api_key: str = Header(default="")):
    """กรอกค่าส่งจริงของออเดอร์เว็บในหน้าบัญชี → อัปเดต accounting.shipping + คำนวณ net_profit ใหม่
    (ออเดอร์เว็บที่นำเข้าเลขแทรกจากบิลไม่ได้ใส่ค่าส่ง ต้องมากรอกเองที่นี่)"""
    check_admin_key(x_api_key)
    oid = (body.order_id or "").strip()
    if not oid:
        raise HTTPException(status_code=400, detail="ต้องระบุ order_id")
    try:
        ship = round(float(body.shipping or 0), 2)
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="ค่าส่งไม่ถูกต้อง")
    if ship < 0:
        raise HTTPException(status_code=400, detail="ค่าส่งต้องไม่ติดลบ")
    sb = get_supabase()
    cur = db_execute(sb.table("accounting")
        .select("revenue,coffee_cost,packaging,other,shopee_fee")
        .eq("order_id", oid).limit(1), label="set_shipping.read")
    if not cur.data:
        raise HTTPException(status_code=404,
            detail=f"ยังไม่มีบัญชีของ {oid} — กดปุ่ม 'คำนวณต้นทุน/กำไรย้อนหลัง' ก่อน แล้วค่อยกรอกค่าส่ง")
    a = cur.data[0]
    def _num(v):
        try: return float(v or 0)
        except (TypeError, ValueError): return 0.0
    net = round(_num(a.get("revenue")) - _num(a.get("coffee_cost")) - _num(a.get("packaging"))
                - ship - _num(a.get("other")) - _num(a.get("shopee_fee")), 2)
    db_execute(sb.table("accounting").update({"shipping": ship, "net_profit": net})
        .eq("order_id", oid), label="set_shipping.update")
    # อัปเดต shipping_cost ในตาราง shipping ด้วย (เผื่อรายงาน/สรุปรายวันอ้างอิง) — ไม่มีแถวก็ข้าม
    try:
        db_execute(sb.table("shipping").update({"shipping_cost": ship}).eq("order_id", oid),
                   label="set_shipping.shipping_tbl")
    except Exception as e:
        print(f"[set-shipping] shipping table update skip: {e}")
    return {"success": True, "order_id": oid, "shipping": ship, "net_profit": net}


@app.post("/admin/confirm-delivered")
async def confirm_delivered(order_id: str, notify: bool = True, photo_url: str = "", x_api_key: str = Header(default="")):
    """ยืนยันส่งถึงแล้ว (กรณีส่งเอง) — อัปเดตสถานะและแจ้งลูกค้าผ่าน SMS/LINE
    photo_url: รูปหลักฐานส่งของ (https) → LINE ส่งรูป / SMS แนบลิงก์"""
    check_admin_key(x_api_key)
    sb = get_supabase()

    res = sb.table("orders").select("*").eq("order_id", order_id).execute()
    if not res.data:
        raise HTTPException(status_code=404, detail=f"ไม่พบ order_id: {order_id}")
    order = res.data[0]

    photo = (photo_url or "").strip()
    upd = {"status": "จัดส่งสำเร็จ"}
    if photo.startswith("https://"):
        upd["delivery_photo"] = photo   # ต้องรัน migration เพิ่มคอลัมน์ก่อน (2026-09-24_delivery_photo.sql)
    try:
        sb.table("orders").update(upd).eq("order_id", order_id).execute()
    except Exception:
        # เผื่อยังไม่ได้ ALTER คอลัมน์ delivery_photo → อัปเดตแค่สถานะ ไม่ให้พัง
        sb.table("orders").update({"status": "จัดส่งสำเร็จ"}).eq("order_id", order_id).execute()

    phone    = order.get("phone", "")
    customer = order.get("customer", "")

    ship_res = sb.table("shipping").select("tracking").eq("order_id", order_id).execute()
    tracking = ship_res.data[0].get("tracking", "") if ship_res.data else ""

    # mark shipments.is_done = true ถ้ามีเลข tracking อยู่ใน shipments table
    if tracking:
        try:
            sb.table("shipments").update({
                "is_done":         True,
                "status":          "delivered",
                "status_th":       "จัดส่งสำเร็จ",
                "last_checked_at": datetime.utcnow().isoformat(),
            }).eq("barcode", tracking.upper()).execute()
            print(f"[confirm-delivered] mark shipments done: {tracking}")
        except Exception as e:
            print(f"[confirm-delivered] shipments update error: {e}")

    if phone and notify:
        notify_ch = "sms"
        line_uid  = ""
        try:
            cust = sb.table("customers").select("notify_channel,line_user_id").eq("phone", phone).execute()
            if cust.data:
                line_uid  = cust.data[0].get("line_user_id") or ""
                # ลูกค้าที่ผูก LINE ไว้ → รับแจ้งเตือนทาง LINE เสมอ (เว้นตั้งค่าปิดชัดเจน)
                notify_ch = _resolve_notify_channel(cust.data[0].get("notify_channel"), line_uid)
        except:
            pass

        msg = "VeLA Cold Brew: พัสดุของคุณถึงแล้ว ✓ ขอบคุณที่สั่งซื้อนะคะ 🐰 สั่งซื้อและรับสิทธิพิเศษสมาชิกได้ที่: velacoldbrew.com"
        if notify_ch == "off":
            print(f"[confirm-delivered] ข้าม {customer} → ปิดแจ้งเตือน")
        elif notify_ch == "line" and line_uid:
            # LINE ส่งรูปหลักฐานส่งของได้เลย (image message)
            await send_line_notify(line_uid, msg, barcode=tracking, status="delivered", customer=customer, phone=phone,
                                   image_url=photo if photo.startswith("https://") else "")
        else:
            # SMS แนบรูปไม่ได้ → ใส่ลิงก์รูปต่อท้าย
            sms_msg = msg + (f"\nรูปการจัดส่ง: {photo}" if photo.startswith("https://") else "")
            await send_sms(phone, sms_msg, barcode=tracking, status="delivered", customer=customer)

    return {"success": True, "order_id": order_id, "notified": bool(phone and notify)}


@app.post("/admin/confirm-payment")
async def confirm_payment(order_id: str, x_api_key: str = Header(default="")):
    """
    ยืนยันการชำระเงินของ order — แทนที่การ PATCH ตรงไปยัง Supabase จากหน้า admin เดิม
    ทำ 2 อย่างพร้อมกัน: (1) อัปเดต status เป็น 'ชำระแล้ว' พร้อม paid_at
                        (2) คำนวณ point จาก sku ของ order แล้วบันทึกลง point_ledger
    Point จะเข้าระบบ "ตอนยืนยันชำระเงินแล้วเท่านั้น" ไม่ใช่ตอนสั่งซื้อ
    """
    check_admin_key(x_api_key)
    sb = get_supabase()

    # ดึง order มาก่อน เพื่อเอา sku/phone/customer/channel/order_date ไปคำนวณ point
    res = sb.table("orders").select("*").eq("order_id", order_id).execute()
    if not res.data:
        raise HTTPException(status_code=404, detail=f"ไม่พบ order_id: {order_id}")
    order = res.data[0]

    paid_at = datetime.utcnow().isoformat()

    # 1) อัปเดตสถานะเป็นชำระแล้ว
    sb.table("orders").update({
        "status":  "ชำระแล้ว",
        "paid_at": paid_at,
    }).eq("order_id", order_id).execute()

    # 2) คำนวณ point จาก sku string ที่เก็บไว้ — เฉพาะออเดอร์ในระบบเว็บตัวเอง (ไม่รวม Shopee)
    phone = order.get("phone")
    point_result = None
    if phone and (order.get("channel") or "web") == "web":
        pt_phone, pt_customer = _loyalty_identity(sb, order)  # ผูกแต้มเข้าบัญชีคนสั่ง (login)
        ml = parse_shopee_sku_ml(order.get("sku") or "")
        order_date = order.get("order_date") or datetime.utcnow().strftime("%Y-%m-%d")
        try:
            sb.table("point_ledger").upsert({
                "order_id":   order_id,
                "phone":      pt_phone,
                "customer":   pt_customer,
                "channel":    order.get("channel") or "web",
                "ml_total":   ml,
                "points":     ml / 100,
                "order_date": order_date,
            }, on_conflict="order_id").execute()
            point_result = {"ml_total": ml, "points": ml / 100}
        except Exception as e:
            print(f"[point_ledger] insert error (confirm-payment {order_id}): {e}")
    else:
        print(f"[point_ledger] ข้าม {order_id} — ไม่มีเบอร์โทร")

    # mark first_order_used ถ้า order นี้ใช้ส่วนลด 50%
    try:
        await _mark_first_order_used(sb, order_id)
    except Exception as e:
        print(f"[first_order] mark error: {e}")

    # referral — บันทึกคอม (ครอบ try/except: ห้ามกระทบ flow ยืนยันจ่ายเงิน)
    try:
        await _apply_referral_on_paid(sb, order_id)
    except Exception as e:
        print(f"[referral] apply error (confirm {order_id}): {e}")

    # ChatGPT Ads — ยิง order_created (background, ไม่ block; idempotent ด้วย oai_sent_at)
    _fire_oai_bg(order_id)

    # โปรโมชัน — ตัดสต็อกของแถม GWP เมื่อยืนยันชำระ (idempotent ด้วย gift_consumed_at)
    try:
        await _consume_gift_stock(sb, order_id)
    except Exception as e:
        print(f"[promo] consume error (confirm {order_id}): {e}")

    # แจ้งลูกค้าทาง LINE ว่ายืนยันการชำระเงินแล้ว
    await _notify_customer(sb, order_id, phone or "", order.get("customer") or "",
        f"VeLA Cold Brew: ยืนยันการชำระเงินออเดอร์ #{order_id} เรียบร้อยแล้วค่ะ ✅\n"
        f"กำลังแพ็คของและจัดส่งให้เร็วที่สุด เดี๋ยวมีเลขพัสดุแจ้งอีกทีนะคะ 🐰\n"
        f"ดูสถานะ: velacoldbrew.com/account",
        f"VeLA Cold Brew: ยืนยันการชำระเงินออเดอร์ #{order_id} แล้วค่ะ กำลังแพ็คและจัดส่ง เดี๋ยวแจ้งเลขพัสดุอีกทีนะคะ ดูสถานะ velacoldbrew.com/account",
        "payment_confirmed")

    # P3: ยิง purchase event (admin กดยืนยันเอง) — dedupe ต่อ order เดียวกับ path สลิปอัตโนมัติ
    await _log_event(sb, "purchase", event_id=f"purchase-{order_id}", order_id=order_id,
                     value=float(order.get("total") or 0), phone=phone or "",
                     source=(order.get("channel") or "web"))

    return {
        "success":  True,
        "order_id": order_id,
        "status":   "ชำระแล้ว",
        "paid_at":  paid_at,
        "points":   point_result,
    }




# ---- OTP Login ----
import random
OTP_STORE: dict[str, dict] = {}  # phone -> {otp, expires, attempts}
OTP_REQ_LOG: dict[str, list] = {}  # phone -> [timestamps] สำหรับ rate limit (กัน SMS bomb)

class OTPRequestBody(BaseModel):
    phone: str

class OTPVerifyBody(BaseModel):
    phone: str
    otp:   str
    name:  Optional[str] = None

@app.post("/auth/request-otp")
async def request_otp(body: OTPRequestBody):
    """ส่ง OTP ไปยังเบอร์โทร"""
    phone = body.phone.replace("-","").replace(" ","").strip()
    if len(phone) < 9 or not phone.isdigit():
        raise HTTPException(status_code=400, detail="เบอร์โทรไม่ถูกต้อง")

    import time
    now = time.time()
    # rate limit ต่อเบอร์ — กัน SMS bomb: เว้นอย่างน้อย 60 วิ/ครั้ง, ไม่เกิน 5 ครั้ง/ชม.
    log = [t for t in OTP_REQ_LOG.get(phone, []) if now - t < 3600]
    if log and now - log[-1] < 60:
        raise HTTPException(status_code=429, detail="ขอ OTP ถี่เกินไป รอสักครู่แล้วลองใหม่ค่ะ")
    if len(log) >= 5:
        raise HTTPException(status_code=429, detail="ขอ OTP เกินกำหนดต่อชั่วโมง กรุณาลองใหม่ภายหลัง")
    log.append(now)
    OTP_REQ_LOG[phone] = log

    # สร้าง OTP 6 หลัก
    otp = str(random.randint(100000, 999999))
    OTP_STORE[phone] = {"otp": otp, "expires": now + 300, "attempts": 0}  # หมดอายุ 5 นาที

    # ส่ง SMS
    msg = f"VeLA Cold Brew: รหัส OTP ของคุณคือ {otp} (หมดอายุใน 5 นาที)"
    success = await send_sms(phone, msg)

    if not success:
        raise HTTPException(status_code=500, detail="ส่ง OTP ไม่สำเร็จ")

    # บอก frontend ว่าเบอร์นี้เป็นสมาชิกใหม่ไหม (ใหม่ = บังคับกรอกชื่อ)
    try:
        _ex = get_supabase().table("customers").select("phone").eq("phone", phone).execute()
        is_new = not bool(_ex.data)
    except Exception:
        is_new = False
    return {"success": True, "message": "ส่ง OTP แล้ว", "is_new": is_new}


@app.post("/auth/verify-otp")
async def verify_otp(body: OTPVerifyBody):
    """ตรวจสอบ OTP และ login/สร้าง account"""
    import time
    phone = body.phone.replace("-","").replace(" ","").strip()

    stored = OTP_STORE.get(phone)
    if not stored:
        raise HTTPException(status_code=400, detail="ไม่พบ OTP กรุณาขอใหม่")
    if time.time() > stored["expires"]:
        del OTP_STORE[phone]
        raise HTTPException(status_code=400, detail="OTP หมดอายุแล้ว กรุณาขอใหม่")
    if stored["otp"] != body.otp.strip():
        # จำกัดจำนวนครั้งที่เดา — กัน brute-force OTP
        stored["attempts"] = int(stored.get("attempts", 0)) + 1
        if stored["attempts"] >= 5:
            del OTP_STORE[phone]
            raise HTTPException(status_code=429, detail="ใส่ OTP ผิดหลายครั้งเกินไป กรุณาขอรหัสใหม่")
        raise HTTPException(status_code=400, detail="OTP ไม่ถูกต้อง")

    # OTP ถูกต้อง — ลบทิ้ง
    del OTP_STORE[phone]

    sb = get_supabase()

    # เช็คว่ามี customer เบอร์นี้ไหม
    res = sb.table("customers").select("*").eq("phone", phone).execute()
    customer = res.data[0] if res.data else None

    if not customer:
        # สมาชิกใหม่ — บังคับกรอกชื่อ + เช็คชื่อซ้ำ
        name = (body.name or "").strip()
        if not name:
            raise HTTPException(status_code=400, detail="กรุณากรอกชื่อสำหรับสมัครสมาชิก")
        if len(name) < 2:
            raise HTTPException(status_code=400, detail="ชื่อสั้นเกินไป กรุณากรอกชื่ออย่างน้อย 2 ตัวอักษร")
        # เช็คชื่อซ้ำ — ไม่ให้ตรงกับสมาชิกคนอื่น (ชื่อบน leaderboard ต้องไม่ซ้ำ)
        try:
            dup = sb.table("customers").select("phone").ilike("display_name", name).execute()
            if dup.data:
                raise HTTPException(status_code=409, detail=f'ชื่อ "{name}" มีคนใช้แล้ว กรุณาใช้ชื่ออื่นนะคะ')
        except HTTPException:
            raise
        except Exception as e:
            print(f"[verify-otp] dup-name check error: {e}")
        ins = sb.table("customers").insert({
            "phone":        phone,
            "display_name": name,
            "name":         name,
        }).execute()
        customer = ins.data[0] if ins.data else {"phone": phone, "display_name": name}

        # แจ้ง admin ตอนมีสมาชิกใหม่สมัครด้วยเบอร์โทร
        await send_line_notify(
            ADMIN_LINE_USER_ID,
            f"🆕 สมาชิกใหม่! {name} ({phone}) สมัครผ่านเว็บ velacoldbrew.com"
        )

    token = _make_customer_token(phone=phone, line_user_id=(customer or {}).get("line_user_id") or "")
    return {"success": True, "customer": customer, "token": token}

def _mask_name(name: str) -> str:
    """ปิดชื่อบางส่วนสำหรับหน้า public — เก็บต้นชื่อไว้นิดหน่อย ที่เหลือเป็น •
    'อนัญญา สมหมาย' → 'อน••• ส.' · 'เปิ้ล' → 'เป•••' · ว่าง → 'ลูกค้า VeLA'"""
    s = (name or "").strip()
    if not s:
        return "ลูกค้า VeLA"
    parts = s.split()
    first = parts[0]
    out = (first[0] + "••") if len(first) <= 2 else (first[:2] + "•••")
    if len(parts) > 1 and parts[1]:
        out += " " + parts[1][0] + "."
    return out


@app.get("/leaderboard")
async def get_leaderboard(limit: int = 10, phone: Optional[str] = None, period: str = "month"):
    """
    จัดอันดับลูกค้าตามยอด point (รวม Shopee + เว็บ ตามเบอร์โทรเดียวกัน)
    Point มาจาก ml รวมที่ดื่ม ไม่ใช่ยอดเงิน — 100ml = 1 point

    - limit: จำนวน top ranking ที่จะแสดง (ค่าเริ่มต้น 10)
    - phone: ถ้าระบุ จะคืนอันดับ/point ของเบอร์นี้มาด้วย แม้จะอยู่นอก top N ก็ตาม
    - period: "month" = เฉพาะเดือนนี้ (default) | "all" = สะสมตลอดกาล
    """
    sb = get_supabase()

    today = datetime.utcnow()
    month_start = today.strftime("%Y-%m-01")
    all_time = (period == "all")

    def _p9(p):
        d = re.sub(r"\D", "", str(p or ""))
        return d[-9:] if len(d) >= 9 else d

    # รวมทุกช่องทาง (เว็บ + Shopee + line) ตาม "เบอร์ 9 หลักท้าย" (phone9)
    # อันดับเดือน = แต้มที่ได้/หักคืนในเดือนนั้น (ไม่รวม redeem/adjust) · ตลอดกาล = ยอดคงเหลือ (ทุก kind)
    #
    # รวมแต้มฝั่ง DB (SQL function) — เร็วกว่ามาก + ได้ครบทุกแถว ไม่ติดเพดาน 1000 แถวของ PostgREST
    # ถ้า RPC ยังไม่ถูก migrate (deploy ก่อน run SQL) → fallback ไปรวมใน Python แบบเดิม (ช้าแต่ไม่พัง)
    totals_rows = None
    try:
        rpc_res = sb.rpc("vela_leaderboard_totals", {"p_period": "all" if all_time else "month"}).execute()
        totals_rows = rpc_res.data
    except Exception as e:
        print(f"[leaderboard] rpc fallback (python aggregate): {e}")
        totals_rows = None

    if totals_rows is not None:
        full_ranked = [
            r for r in sorted(
                (
                    {
                        "phone9":   row.get("phone9"),
                        "customer": (row.get("customer") or ""),
                        "points":   float(row.get("points") or 0),
                        "name_set": bool(row.get("name_set")),
                    }
                    for row in totals_rows
                ),
                key=lambda x: x["points"], reverse=True,
            )
            if r["points"] > 0
        ]
    else:
        # ---- fallback: รวมใน Python (โค้ดเดิม) ----
        q = sb.table("point_ledger").select("phone,phone9,customer,points,order_date,kind")
        if not all_time:
            q = q.gte("order_date", month_start)
        data = (q.execute().data) or []

        totals: dict[str, dict] = {}
        for r in data:
            kind = r.get("kind") or "earn"
            if not all_time and kind in ("redeem", "adjust"):
                continue   # อันดับเดือนไม่รวมการแลก/ปรับมือ (ให้สะท้อน "ปริมาณที่สั่ง")
            p9 = r.get("phone9") or _p9(r.get("phone"))
            if not p9:
                continue
            t = totals.get(p9)
            if t is None:
                t = {"phone9": p9, "phone": r.get("phone") or "", "customer": r.get("customer") or "", "points": 0.0, "name_set": False}
                totals[p9] = t
            t["points"] += float(r.get("points") or 0)
            if r.get("customer"):
                t["customer"] = r["customer"]
            if not t.get("phone") and r.get("phone"):
                t["phone"] = r["phone"]

        # ชื่อ + public_name_set จาก customers (จับคู่ด้วยเบอร์ตัวแทนของแต่ละ phone9)
        rep_phones = [t["phone"] for t in totals.values() if t.get("phone")]
        if rep_phones:
            try:
                cust_res = sb.table("customers").select("phone,name,display_name,public_name_set").in_("phone", rep_phones).execute()
                by_p9 = {_p9(c.get("phone")): c for c in (cust_res.data or [])}
                for p9, t in totals.items():
                    c = by_p9.get(p9)
                    if c:
                        display = c.get("name") or c.get("display_name") or t["customer"]
                        if display:
                            t["customer"] = display
                        t["name_set"] = bool(c.get("public_name_set"))
            except Exception:
                pass

        # จัดอันดับ (เฉพาะคะแนน > 0) — ไม่ตัด limit เพื่อหา rank ของเบอร์เฉพาะได้
        full_ranked = [r for r in sorted(totals.values(), key=lambda x: x["points"], reverse=True) if r["points"] > 0]

    # ชื่อบนหน้า public — ลูกค้าตั้งชื่อเอง (public_name_set) โชว์เต็ม · ชื่อ LINE/ชื่อจริง ปิดบางส่วน
    # ไม่โชว์เบอร์โทรเลย (หน้า public ใครก็เห็น)
    top_n = [
        {
            "rank":     i + 1,
            "customer": ((r["customer"] or "").strip() or "ลูกค้า VeLA") if r.get("name_set")
                        else _mask_name(r["customer"]),
            "points":   round(r["points"], 1),
        }
        for i, r in enumerate(full_ranked[:limit])
    ]

    # จำนวนสมาชิกทั้งหมด (social proof) — นับจากตาราง customers
    try:
        cnt = sb.table("customers").select("id", count="exact").limit(1).execute()
        member_count = cnt.count or 0
    except Exception:
        member_count = len(full_ranked)

    response = {
        "period":  "all" if all_time else "month",
        "month":   None if all_time else today.strftime("%Y-%m"),
        "results": top_n,
        "total_participants": len(full_ranked),
        "member_count": member_count,
    }

    # ถ้าระบุเบอร์ — หา rank จริงของเบอร์นั้นในทั้งหมด (ไม่จำกัดแค่ top N)
    if phone:
        my9 = _p9(phone)
        my_rank = None
        for i, r in enumerate(full_ranked):
            if r["phone9"] == my9:
                my_rank = {"rank": i + 1, "points": round(r["points"], 1)}
                break
        response["me"] = my_rank  # None ถ้าเบอร์นี้ยังไม่มี point เดือนนี้

        # ยอดแต้มคงเหลือตลอดกาล = ผลรวมทุก kind ของ phone9 นี้ (earn − redeem − reverse + adjust)
        # ใช้ SQL function (เร็ว ใช้ index phone9) — fallback เป็น query เดิมถ้า RPC ยังไม่ถูก migrate
        total_all = None
        try:
            bal = sb.rpc("vela_points_balance", {"p_phone9": my9}).execute()
            val = bal.data
            if isinstance(val, list):
                val = val[0] if val else 0
            if isinstance(val, dict):
                val = next(iter(val.values()), 0) if val else 0
            total_all = float(val or 0)
        except Exception as e:
            print(f"[leaderboard] balance rpc fallback: {e}")
            total_all = None
        if total_all is None:
            try:
                all_rows = sb.table("point_ledger").select("points").eq("phone9", my9).execute()
                total_all = sum(float(r.get("points") or 0) for r in (all_rows.data or []))
            except Exception:
                total_all = 0.0
        response["total_points_all_time"] = round(total_all, 1)

    return response


class LineVerifyRequest(BaseModel):
    id_token: str

@app.post("/auth/line-verify")
async def line_verify(body: LineVerifyRequest):
    """รีเฟรช session token แบบปลอดภัย: รับ LINE ID token (จาก LIFF getIDToken / OAuth id_token)
    → ยืนยันกับ LINE จริง (ป้องกันการปลอม line_user_id) → ออก session token ของเรา
    ใช้ตอนเปิดเว็บเพื่อให้ลูกค้าเก่ามี token ใช้ได้เสมอ (ไม่ต้องล็อกอินใหม่/ไม่เจอ 401)"""
    tok = (body.id_token or "").strip()
    if not tok:
        raise HTTPException(status_code=400, detail="ต้องมี id_token")
    LINE_CHANNEL_ID = os.getenv("LINE_CHANNEL_ID", "2010290578")
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            vr = await client.post(
                "https://api.line.me/oauth2/v2.1/verify",
                data={"id_token": tok, "client_id": LINE_CHANNEL_ID},
                headers={"Content-Type": "application/x-www-form-urlencoded"},
            )
        if vr.status_code != 200:
            raise HTTPException(status_code=401, detail="LINE id_token ไม่ผ่านการยืนยัน")
        claims = vr.json()
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"ยืนยัน LINE ไม่ได้: {e}")
    line_uid = (claims.get("sub") or "").strip()
    if not line_uid:
        raise HTTPException(status_code=401, detail="LINE id_token ไม่มี sub")
    sb = get_supabase()
    # upsert โปรไฟล์ล่าสุด (ชื่อ/รูป) — ไม่ทับเบอร์/ที่อยู่เดิม
    try:
        sb.table("customers").upsert({
            "line_user_id": line_uid,
            "display_name": claims.get("name"),
            "picture_url":  claims.get("picture"),
        }, on_conflict="line_user_id").execute()
    except Exception as e:
        print(f"[line-verify] upsert error: {e}")
    cust = None
    try:
        res = sb.table("customers").select("*").eq("line_user_id", line_uid).limit(1).execute()
        cust = res.data[0] if res.data else None
    except Exception as e:
        print(f"[line-verify] load error: {e}")
    token = _make_customer_token(phone=(cust or {}).get("phone") or "", line_user_id=line_uid)
    return {"success": True, "customer": cust, "token": token}


class LineOAuthRequest(BaseModel):
    code:         str
    redirect_uri: str

@app.post("/auth/line-oauth")
async def line_oauth(body: LineOAuthRequest):
    """แลก LINE OAuth code เป็น profile — ทำฝั่ง server เพราะต้องใช้ Channel Secret"""
    LINE_CHANNEL_ID     = os.getenv("LINE_CHANNEL_ID", "2010290578")
    LINE_CHANNEL_SECRET = os.getenv("LINE_CHANNEL_SECRET", "")

    # แลก code เป็น access token
    async with httpx.AsyncClient(timeout=10) as client:
        token_res = await client.post(
            "https://api.line.me/oauth2/v2.1/token",
            data={
                "grant_type":    "authorization_code",
                "code":          body.code,
                "redirect_uri":  body.redirect_uri,
                "client_id":     LINE_CHANNEL_ID,
                "client_secret": LINE_CHANNEL_SECRET,
            },
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        if token_res.status_code != 200:
            raise HTTPException(status_code=400, detail=f"LINE token error: {token_res.text}")
        token_data = token_res.json()
        access_token = token_data.get("access_token")

        # ดึง profile
        profile_res = await client.get(
            "https://api.line.me/v2/profile",
            headers={"Authorization": f"Bearer {access_token}"},
        )
        if profile_res.status_code != 200:
            raise HTTPException(status_code=400, detail="LINE profile error")
        profile = profile_res.json()

    # upsert ลง customers
    sb = get_supabase()
    sb.table("customers").upsert({
        "line_user_id": profile["userId"],
        "display_name": profile.get("displayName"),
        "picture_url":  profile.get("pictureUrl"),
    }, on_conflict="line_user_id").execute()

    # อัปเดต picture_url แยกเพื่อให้แน่ใจว่าอัปเดตจริง (upsert อาจ skip ถ้า row มีอยู่แล้ว)
    sb.table("customers").update({
        "display_name": profile.get("displayName"),
        "picture_url":  profile.get("pictureUrl"),
    }).eq("line_user_id", profile["userId"]).execute()

    res = sb.table("customers").select("*").eq("line_user_id", profile["userId"]).execute()
    customer = res.data[0] if res.data else None

    # ลูกค้าที่ login LINE → ตั้งรับแจ้งเตือนทาง LINE
    # อัปเกรดค่าเดิม (รวม 'sms' ที่ติดมาจาก default) ให้เป็น 'line' เว้นแต่ตั้งค่าปิดไว้ชัดเจน
    if customer:
        cur_ch = (customer.get("notify_channel") or "").strip().lower()
        if cur_ch not in _NOTIFY_OPT_OUT and cur_ch != "line":
            try:
                sb.table("customers").update({"notify_channel": "line"}).eq("line_user_id", profile["userId"]).execute()
                customer["notify_channel"] = "line"
            except Exception as e:
                print(f"[line-oauth] set notify_channel error: {e}")

    token = _make_customer_token(phone=(customer or {}).get("phone") or "", line_user_id=profile["userId"])
    return {"success": True, "customer": customer, "token": token}
