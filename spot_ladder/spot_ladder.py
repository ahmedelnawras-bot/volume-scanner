#!/usr/bin/env python3
"""Spot ladder bot v2 (buy only) - Nour's 2026-2028 spot plan.

    python spot_ladder.py            # runs forever (PAPER mode unless LADDER_LIVE=true)
    python spot_ladder.py --status   # print plan / fills and exit
    python spot_ladder.py --selftest # offline test with a fake exchange
    python spot_ladder.py --test     # REHEARSAL: paper only, real OKX prices, fake levels 0.4%/0.8%/... under
                                     # today's BTC price, so you see the whole flow on Telegram in hours

Plan (agreed 2026-11-24)
  plan size = spent + USDT in the sub-account, min 500 / max 7,000 (agreed 2026-11-25, max raised 2026-12-08): under 500 no orders
             (alert); above 7,000 the rest stays USDT. Set when the limits go in; if more USDT arrives while limits
             are open, the unfilled limits are re-placed bigger at the SAME prices; all available cash is split over
             the levels not bought yet by their weights.
  BTC levels 53.4k 10% / 52.6k 15% / 51k 20% / 50.15k 25% / 49.2k 30% of the plan
  split per level: BTC 30, ETH 20, SOL 20, LINK 10, NEAR 10, PEPE 10 (%)
  BTC part : when BTC <= 55,000 the bot places resting LIMIT buys at the 5 levels (a quick wick still fills).
             If BTC goes back >= 65,000, unfilled limits are cancelled (USDT freed) and re-placed at 55k again.
  Alt part : when a level's BTC limit fills, the bot buys that level's ETH/SOL/LINK/NEAR/PEPE at once
             (limit IOC, at most 0.5% above the ask).
  Condition: an alt is NOT bought if it rose more than 10% in the last 24h or is not trading on OKX.
  Backup   : the money of a skipped alt goes 60% BTC / 40% ETH right away; if ETH itself fails the condition,
             that part goes to BTC.
  No money  : the bot never buys at higher prices to "catch up". If USDT is short when BTC reaches 55k, no BTC
             limits are placed (you get a PROBLEM alert, and one per level BTC touches = missed); after you add USDT
             the limits go in at the level prices only, and only while BTC is under 55k. If a level's BTC fills but
             USDT for its alts is short, the alts are bought only while BTC is within +2% of that level; above that
             you get a PROBLEM alert and they wait for BTC to come back.
  Plan B (button, agreed 2026-11-26): after a confirmation, cancels the open Plan A limits (verified; if a cancel
             cannot be confirmed the switch stops), fixes the current BTC price as the start, buys the first
             unfinished level's BTC share at once (IOC) + its alts, and places the other levels at
             start x (original level / first unfinished original level). Same weights, alt rules, plan size.
             Cancel above start x 65/55, re-place back at the start. Saved; pressing again changes nothing.
             "Back to Plan A" button (confirmation) restores the Plan A prices for the levels not bought.
  Sell-all (menu, two confirmations, agreed 2026-11-29): pause, cancel open limits (verified), sell EVERY coin in
             the sub-account (manual buys too) with IOC orders no lower than 1% under the best bid, report, archive
             the run and start Plan A again PAUSED. "Halt" (menu): pause + cancel open limits, nothing sold.
  Futures rule (agreed 2026-11-29, reminder only): optional READ-ONLY key of the main account
             (LADDER_FUT_API_KEY / _SECRET / _PASSPHRASE). Above 1,000$ (LADDER_FUT_BASE) by 100$+ the bot reminds
             you (separate message, at the morning and evening summaries only) to move 2/3 of the excess to spoot. It never moves money; trade/withdraw keys are refused.
  No other selling.

Settings (environment variables, or KEY=VALUE lines in extra.env / .env next to this file)
  LADDER_LIVE=false            true = real orders. Default false = PAPER (no keys needed, nothing is bought)
  LADDER_OKX_API_KEY / LADDER_OKX_API_SECRET / LADDER_OKX_API_PASSPHRASE
                               key created INSIDE the OKX sub-account (spoot), Read + Trade, NEVER Withdraw.
                               Live only. At start the bot checks the key: main account or withdraw -> it refuses.
  LADDER_SUBACCOUNT=spoot      name shown in messages
  LADDER_TARGETS=80000,100000,115000   BTC prices that trigger a one-time "target reached" alert (no selling)
  LADDER_HEARTBEAT_URL         optional ping URL (e.g. healthchecks.io) hit every 5 min; it alerts you if pings stop
  LADDER_TELEGRAM_BOT_TOKEN / LADDER_TELEGRAM_CHAT_ID its own Telegram bot (falls back to TELEGRAM_BOT_TOKEN /
                               TELEGRAM_CHAT_ID); reports, buttons, summaries at 08:00 and 20:00 Cairo
  REDIS_URL (or LADDER_REDIS_URL)  on Railway: keep the state in Redis so restarts/redeploys lose nothing
  LADDER_BASE_BUDGET=2600 (shown on every message)  LADDER_MIN_BUDGET=500  LADDER_MAX_BUDGET=7000  LADDER_PAPER_BALANCE=2590 (paper only)  LADDER_ARM=55000  LADDER_DISARM=65000  LADDER_MAX_PUMP=0.10  LADDER_MAX_SLIPPAGE=0.005
  LADDER_STATE                 default ladder_state.json (live) / ladder_state_paper.json (paper)

Safety
  - each level's alts are bought once; state is saved around every order; client order ids are fixed, so after
    a crash the bot looks an order up instead of buying twice; an alt step interrupted mid-way pauses the bot
  - total spend can never exceed LADDER_BUDGET; short USDT -> the step waits and you get one alert
  - /stop on Telegram pauses everything new (resting BTC limits stay on OKX; cancel them there if you want)
"""
import base64, hashlib, hmac, html, json, os, re, sys, time, urllib.error, urllib.parse, urllib.request
from datetime import datetime, timezone

# levels sit just ABOVE the supports so a bounce off the support still fills them (agreed 2026-11-25):
# 53,400 over the Jul-2024 low 53,269 | 52,600 over the Sep-2024 low 52,529 | 51,000 unchanged |
# 50,150 over the round 50,000 | 49,200 over the Aug-2024 low 48,935 and the round 49,000
LEVELS = [(53400, 0.10), (52600, 0.15), (51000, 0.20), (50150, 0.25), (49200, 0.30)]
# Plan A (Dec 2026): its own prices (LADDER_A_LEVELS) on supports below 42k, and its own weights
# (LADDER_A_WEIGHTS, %) with more money on the first two levels. Plan B keeps the levels/weights above.
# (18 Dec 2026) on the supports between 41k and 38.5k:
# 40,999 over the 5-Dec-2026 low 40,864 (52-week low) | 40,650 over the 40.2-40.6k lows (11 & 18 Dec 2023, 19 Jan 2024) |
# 40,050 over the round 40,000 | 39,300 halfway, no support between 40k and 38.5k | 38,610 over the 23-Jan-2024 low ~38.5k
A_LEVELS_DEFAULT = "40999,40650,40050,39300,38610,36410"   # 6th level (18 Dec): 36,410 over the 22-Feb-2022 low 36,372
EXTRA_KEYS = [48300]                     # state slot of Plan A level 6 (Plan B keeps 5 levels)
ALL_KEYS = [k for k, _ in LEVELS] + EXTRA_KEYS
# Watch only (Dec 2026, Nour buys these by hand): alerts when the price comes near / reaches a level. No orders.
# LADDER_WATCH = "COIN:level,level,...;COIN2:..."  xANT = OKX tokenized Anthropic stock (Nasdaq: ANT):
# 110.6 recent low (9 Dec) | 97.2 first-day close | 89 close of 20 Nov | 83 IPO price | 74 post-IPO low 73.85
# xNVDA (NVIDIA): 123.5 support 123.45 + low 122.46 | 113.5 bottom of the 123.5-113.5 zone | 100 round | 87 Apr-2025 low
# xSPCX (SpaceX): 140 rebound zone | 135 IPO price (11 Jun 2026) | 120 round | 114.3 OKX low (2 Dec) | 100 round
WATCH_DEFAULT = "XANT:110.6,97.2,89,83,74;XNVDA:123.5,113.5,100,87;XSPCX:140,135,120,114.3,100"
WATCH_NAMES = {"XANT": "Anthropic", "XNVDA": "NVIDIA", "XSPCX": "SpaceX"}      # shown next to the symbol


def wname(coin):
    """'XANT (Anthropic)' - symbol plus the company name, kept left-to-right in the Arabic line."""
    n = WATCH_NAMES.get(coin)
    return iso(f"{coin} ({n})" if n else coin)



def watch_list(txt=None):
    """[(coin, [levels high->low])] from LADDER_WATCH; empty string = no watch; malformed parts are skipped."""
    raw = os.environ.get("LADDER_WATCH", WATCH_DEFAULT) if txt is None else txt
    out = []
    for part in raw.split(";"):
        if ":" not in part:
            continue
        coin, lv = part.split(":", 1)
        try:
            levels = sorted({float(x) for x in lv.split(",") if x.strip()}, reverse=True)
        except ValueError:
            continue
        if coin.strip() and levels:
            out.append((coin.strip().upper(), levels))
    return out

A_WEIGHTS_DEFAULT = {5: "25,20,15,15,25", 6: "25,20,15,10,15,15"}


def a_prices(txt=None):
    """Plan A prices from LADDER_A_LEVELS (high to low, one per level); anything malformed -> the default."""
    for raw in (txt if txt is not None else os.environ.get("LADDER_A_LEVELS", ""), A_LEVELS_DEFAULT):
        try:
            p = [float(x) for x in raw.replace(" ", "").split(",")]
        except ValueError:
            continue
        if len(p) in (len(LEVELS), len(ALL_KEYS)) and all(a > b > 0 for a, b in zip(p, p[1:])):
            return p
    return None


def a_weights(txt=None, n=None):
    """Plan A weights from LADDER_A_WEIGHTS ('25,20,15,10,15,15'), one per Plan A level (n = how many levels);
    anything malformed or a different count -> the default for n levels."""
    n = n or len(a_prices() or LEVELS)
    for raw in (txt if txt is not None else os.environ.get("LADDER_A_WEIGHTS", ""), A_WEIGHTS_DEFAULT.get(n, "")):
        try:
            w = [float(x) for x in raw.replace("%", "").split(",")]
        except ValueError:
            continue
        if len(w) == n and all(x > 0 for x in w) and abs(sum(w) - 100) < 0.01:
            return [x / 100 for x in w]
    return None
BTC_W = 0.30
ALTS = [("ETH", 0.20), ("SOL", 0.20), ("LINK", 0.10), ("NEAR", 0.10), ("PEPE", 0.10)]   # Dec 2026: SOL replaces ADA
BACKUP = [("BTC", 0.60), ("ETH", 0.40)]
BASE = "https://www.okx.com"
# Telegram buttons under the chat box (a button press arrives as its text)
RLM = "\u200f"


def iso(x):
    """Keep a Latin word / number left-to-right inside an Arabic line."""
    return "\u200e" + str(x) + "\u200e"      # LRM ... LRM: works in every Telegram client


# ------------------------------------------------------------------ Telegram texts (Nour's wording, 2026-11-25)
# {name} = a value filled in by the bot. Latin words (BTC, USDT, OKX, ETH) and percentages are kept
# left-to-right automatically inside the Arabic lines.
TXT = {
    "btn_status": "📊 الملخص",
    "btn_stop": "⏸ إيقاف",
    "btn_resume": "▶️ تشغيل",
    "btn_on_now": "🟢 مفعّل ✓",
    "btn_off_now": "⏸ متوقف ✓",
    "status_on": "🟢 الشراء مفعّل",
    "status_off": "⏸ الشراء متوقف مؤقتًا",
    "btn_plan_b": "🔄 التحويل إلى Plan B",
    "btn_plan_a": "↩️ الرجوع إلى Plan A",
    "label_a": " · Plan A",
    "label_b": " · Plan B (من {start})",
    "active_a": "🗂 الخطة النشطة: Plan A — مستويات ثابتة فوق الدعوم",
    "active_b": "🗂 الخطة النشطة: Plan B — سعر البداية {start} (منذ {time})",
    "b_confirm": "هل تريد التحويل إلى Plan B؟",
    "b_confirm_note": "يبدأ سلم جديد من المستوى 1 بسعر BTC لحظة الضغط على «نعم» (الآن نحو {price})، ويشتري البوت حصة BTC للمستوى 1 فورًا ثم العملات البديلة. تُلغى أوامر السلم الحالي أولًا، وتبقى المشتريات السابقة في المحفظة. يُوزَّع رصيد USDT المتبقي ({cash}) على المستويات الخمسة.",
    "b_confirm_avg": "متوسط شراء BTC المتوقع للسلم الجديد: نحو {avg_b} (في Plan A: {avg_a}).",
    "b_confirm_paused": "الشراء متوقف الآن، وسيُشغَّل تلقائيًا مع التحويل.",
    "yes_b": "نعم، حوّل",
    "yes_a": "نعم، ارجع",
    "b_done_head": "🔄 تم التحويل إلى Plan B",
    "b_done_body": "سعر البداية: {start}. المستويات الجديدة:",
    "b_level_line": "• {px} | بدلًا من {orig} | المبلغ {amount}",
    "b_level_done": "• {orig} | تم الشراء ضمن Plan A",
    "b_instant": "⚡ اشترى البوت {qty} BTC فورًا بسعر {price}، بإجمالي {amount}. يشتري الآن العملات البديلة لهذا المستوى.",
    "b_instant_partial": "⚠️ نُفّذ جزء من الشراء الفوري ({amount} من {wanted}). اعتُبر المستوى منفّذًا جزئيًا.",
    "b_instant_none": "⚠️ لم يُنفَّذ الشراء الفوري. سيضع البوت أمر شراء محددًا عند {price}.",
    "b_nofund": "⚠️ رصيد USDT المتاح لا يكفي للشراء الفوري. سيضع البوت أمر الشراء عند {price} بعد توفّر الرصيد.",
    "b_failed_head": "🚨 تعذّر التحويل إلى Plan B",
    "b_failed_body": "لم يتمكن البوت من التأكد من إلغاء أمر شراء BTC عند المستوى {level}. لم يرسل البوت أي أمر جديد، وما زالت الخطة النشطة Plan A.",
    "b_failed_next": "راجع الأوامر المفتوحة على OKX، ثم اختر «🔄 التحويل إلى Plan B» من القائمة مرة أخرى.",
    "a_failed_head": "🚨 تعذّر الرجوع إلى Plan A",
    "a_failed_body": "لم يتمكن البوت من التأكد من إلغاء أمر شراء BTC عند المستوى {level}. ما زالت الخطة النشطة Plan B.",
    "a_failed_next": "راجع الأوامر المفتوحة على OKX، ثم اختر «↩️ الرجوع إلى Plan A» من القائمة مرة أخرى.",
    "b_min": "⚠️ لا يمكن التحويل: رصيد USDT أقل من الحد الأدنى للخطة ({min}).",
    "b_all_done": "ℹ️ اكتملت كل مستويات الشراء، ولا يوجد ما يُحوَّل.",
    "br_confirm": "هل تريد بدء سلم Plan B جديد من السعر الحالي؟",
    "br_note": "يُلغي البوت أوامر السلم الحالي (بداية {old})، ويبقى ما اشتُري في المحفظة. يبدأ سلم جديد من المستوى 1 بسعر BTC لحظة الضغط على «نعم» (الآن نحو {price})، ويشتري المستوى 1 فورًا، بالـ USDT المتبقي ({cash}).",
    "br_stats": "🔁 مرات بدء سلم جديد هذا الشهر: {n} · صُرف على المستوى 1 في هذه المرات: {amount}",
    "br_higher": "⚠️ السعر الآن أعلى من بداية السلم الحالي بـ {pct}: ستشتري المستوى 1 بسعر أعلى من السابق.",
    "br_lower": "السعر الآن أقل من بداية السلم الحالي بـ {pct}.",
    "yes_br": "نعم، ابدأ من جديد",
    "br_done_head": "🔁 بدأ سلم Plan B جديد",
    "pb_brestart": "🔁 Plan B جديد",
    "b_already": "أنت على Plan B بالفعل منذ {time}، بسعر بداية {start}. لن يُعاد حساب المستويات.",
    "b_resumed": "▶️ تم تشغيل الشراء مع التحويل.",
    "a_confirm": "هل تريد الرجوع إلى Plan A؟",
    "a_confirm_note": "تُلغى أوامر Plan B المفتوحة، ويبدأ سلم Plan A من جديد من المستوى 1: {levels}. ويُوزَّع رصيد USDT المتبقي ({cash}) على المستويات الخمسة. يضع البوت الأوامر عند وصول BTC إلى {arm}. المشتريات السابقة تبقى في المحفظة.",
    "a_done": "↩️ تمت العودة إلى Plan A من المستوى 1. يضع البوت أوامر المستويات الخمسة عند وصول BTC إلى {arm}.",
    "pending_alts": "⚠️ لا يمكن تبديل الخطة الآن: العملات البديلة للمستوى {level} لم تُشترَ بعد. انتظر اكتمال شرائها أو أضف رصيد USDT، ثم حاول مرة أخرى.",
    "b_alts_first": "🛒 قبل بدء Plan B: يشتري البوت الآن العملات البديلة المعلّقة للمستوى {level} من الخطة السابقة.",
    "b_alts_dropped": "ℹ️ رصيد USDT لا يكفي لشراء العملات البديلة المعلّقة للمستوى {level} ({amount}). اكتفى البوت بشراء BTC لهذا المستوى، ويبدأ Plan B بالرصيد المتاح.",
    "rounds_head": "🗂 مشتريات الخطط السابقة:",
    "round_line": "• {pname} ({time}): {parts}",
    "round_lvl": "المستوى {n} عند {price} بمبلغ {amount}",
    "a_already": "أنت على Plan A بالفعل.",
    "plan_cancelled": "لم يتغيّر شيء، وما زالت الخطة النشطة {pname}.",
    "switch_broken": "⚠️ انقطع تحويل الخطة قبل اكتماله. لم تتغيّر الخطة النشطة. اختر التحويل من القائمة مرة أخرى إذا أردت.",
    "s_btc": "🟠 BTC الآن: {price} · {dot} {pct} خلال ٢٤ ساعة",
    "h_price": "🪙 \u200e₿ BTC   {price}",
    "h_chg": "{dot} {pct} خلال آخر ٢٤ ساعة",
    "s_next": "📍 أقرب مستوى شراء: المستوى {n} · {price} ({pct})",
    "s_arm": "🎯 تُوضع أوامر الشراء عند {arm} ({pct})",
    "s_disarm": "↩️ تُلغى الأوامر المفتوحة إذا ارتفع BTC فوق {disarm}",
    "s_done": "💰 المنفَّذ {spent} من {plan} ({pct})",
    "s_level": "{icon} المستوى {n} · {price} · {amount} · {state}",
    "ss_waiting": "بانتظار وصول السعر",
    "ss_placed": "أمر شراء مفتوح",
    "ss_done": "تم شراء BTC والعملات البديلة",
    "ss_done_swap": "تم شراء BTC والعملات البديلة (استُبدلت {coins})",
    "ss_alts_running": "تم شراء BTC، وجارٍ شراء العملات البديلة",
    "ss_alts_pending": "تم شراء BTC، والعملات البديلة بانتظار الشراء",
    "ss_partial": "نُفّذ جزء من أمر BTC",
    "ss_buying": "جارٍ شراء BTC",
    "s_lvl_head": "🧩 تفاصيل المشتريات لكل مستوى:",
    "s_lvl_detail": "• المستوى {n}:\u200f {parts}",
    "s_lvl_skip": "{coin} مستبعدة",
    "s_pf_head": "🧾 المحفظة · التكلفة {cost} · القيمة {value} · {dot} {pnl} ({pct})",
    "help": "❓ الأوامر المتاحة (اكتبها أو استخدم أزرار لوحة التحكم):\n/panel لوحة التحكم\n/status الملخص الكامل\n/stop إيقاف الشراء (مع تأكيد)\n/resume تشغيل الشراء\n/planb التحويل إلى Plan B، أو بدء سلم Plan B جديد من السعر الحالي إذا كنت عليها (مع تأكيد)\n/plana الرجوع إلى Plan A (مع تأكيد)\n/halt إيقاف الخطة وإلغاء الأوامر (مع تأكيد)\n/sellall بيع الكل وإيقاف الخطة (تأكيدان)\n/sellpart بيع جزئي (25% أو 50% أو 75%) من كل عملة؛ الثمن يُحجز خارج الخطة (تأكيدان)\n/history سجل العمليات والأرباح (+ ملف CSV)\n/futweek تقرير الفيوتشر لآخر 7 أيام (يصل تلقائيًا كل جمعة مع ملخص المساء)\nأي رسالة أخرى تكتبها تعرض لوحة التحكم.",
    "s_coin": "{slots}  {dot} {coin} · {value} · {pct}",
    "s_coin_avg": "متوسط الشراء {avg} · الآن {price}",
    "s_slots_legend": "● اشتُريت في المستوى   ○ لم يُنفَّذ بعد   ◐ بانتظار الشراء   ✕ استُبعدت",
    "s_usdt": "🏦 USDT · المتاح {free} · المحجوز في الأوامر {frozen}",
    "s_details": "📋 التفاصيل",
    "split_head": "🪙 توزيع كل مستوى على العملات",
    "split_line": "المستوى {n} ({pct} · {amount}): {coins}",
    "s_avg": "• {coin} | متوسط سجل البوت (شامل الرسوم) {avg}",
    "s_acct": "• في الحساب: {coin} {qty} ≈ {amount}",
    "halt_confirm": "هل تريد إيقاف الخطة وإلغاء أوامر الشراء المفتوحة؟",
    "halt_note": "يتوقف الشراء، وتُلغى أوامر BTC المفتوحة على OKX ويعود رصيدها متاحًا. لا يُباع أي شيء. للتشغيل لاحقًا اختر «▶️ تشغيل الشراء» من القائمة.",
    "yes_halt": "نعم، أوقف وألغِ",
    "halt_done": "⏹ تم إيقاف الخطة وإلغاء أوامر الشراء المفتوحة. لم يُبع أي شيء.",
    "halt_failed": "🚨 أُوقف الشراء، لكن تعذّر التأكد من إلغاء أمر الشراء عند المستوى {level}. راجع الأوامر على OKX.",
    "alt_retry": "⏳ لم يُنفَّذ شراء {coins} (تحرّك السعر لحظة الشراء). يحاول البوت مرة أخرى بعد دقيقة (المحاولة {n} من 3).",
    "part_head": "✂️ بيع جزئي من المحفظة",
    "part_pick": "اختر النسبة التي يبيعها البوت من كل عملة في الحساب الفرعي (بما فيها المشتريات اليدوية). ثمن البيع يُحجز خارج الخطة حتى «بيع الكل» أو التحويل إلى Plan A أو Plan B.",
    "part_preview_head": "✂️ بيع {pct} من كل عملة",
    "part_item": "• {coin} · {qty} ≈ {amount}",
    "part_total": "القيمة التقريبية: {amount}",
    "part_after": "أوامر الشراء المفتوحة تبقى كما هي، والسلم يستمر. ثمن البيع يُحجز ولا يُستخدم في أي شراء.",
    "part_final": "⚠️ تأكيد نهائي: سيبيع البوت {pct} من كل عملة بسعر السوق الآن. لا يمكن التراجع بعد التنفيذ.",
    "part_go": "✂️ بيع الآن",
    "part_busy": "⏳ يوجد شراء قيد التنفيذ الآن. حاول بعد دقيقة.",
    "part_done_head": "✅ تم بيع {pct} من المحفظة",
    "part_cost": "📈 مقارنة بتكلفة البوت للجزء المبيع ({cost}): {pnl} ({pct})",
    "part_reserved": "🔒 المُجنَّب الآن من البيع الجزئي: {amount} (خارج الخطة، لا يُستخدم في الشراء)",
    "part_broken": "⚠️ انقطع البيع الجزئي قبل اكتماله. ما بِيع مسجّل وثمنه محجوز؛ راجع المحفظة قبل المحاولة مرة أخرى.",
    "reserve_line": "🔒 مُجنَّب من البيع الجزئي: {amount} (خارج الخطة)",
    "reserve_released": "🔓 عاد المبلغ المُجنَّب ({amount}) إلى الخطة.",
    "reserve_out": "🔒 خُصم {amount} من المُجنَّب بسبب سحب USDT من الحساب. المُجنَّب الآن: {left}",
    "pb_part": "✂️ بيع جزئي",
    "sell_head": "🛑 بيع كل العملات وإيقاف الخطة",
    "sell_list": "سيبيع البوت كل العملات في الحساب الفرعي مقابل USDT، بما فيها المشتريات اليدوية:",
    "sell_item": "• {coin} · {qty} ≈ {amount}",
    "sell_total": "القيمة التقريبية: {amount}",
    "sell_after": "بعد البيع تُلغى أوامر الشراء، وتُحفظ الخطة الحالية في السجل، ويبدأ البوت Plan A من جديد متوقفًا حتى تختار «▶️ تشغيل الشراء».",
    "sell_none": "ℹ️ لا توجد عملات في الحساب الفرعي للبيع.",
    "sell_next": "متابعة",
    "sell_final": "⚠️ تأكيد نهائي: سيبيع البوت كل العملات بسعر السوق الآن. لا يمكن التراجع بعد التنفيذ.",
    "sell_final_note": "ينتهي هذا التأكيد بعد دقيقة واحدة.",
    "sell_go": "🛑 بيع الآن",
    "sell_expired": "⌛ انتهت صلاحية التأكيد، ولم يُبع أي شيء. ابدأ من القائمة مرة أخرى إذا أردت.",
    "sell_cancelled": "لم يُبع أي شيء، والخطة كما هي.",
    "sell_cancel_fail": "🚨 تعذّر البيع: لم يتمكن البوت من التأكد من إلغاء أمر الشراء عند {level}. أُوقف الشراء، ولم يُبع أي شيء. راجع الأوامر على OKX.",
    "sell_done_head": "✅ تم بيع العملات وإيقاف الخطة",
    "sell_line": "• {coin} | بِيع {qty} بمتوسط {price} | استُلم {amount}",
    "sell_left": "⚠️ {coin}: بقيت كمية {qty} لم تُبع ({reason})",
    "why_dust": "أقل من الحد الأدنى للبيع على OKX",
    "why_nofill": "لم يُنفَّذ البيع ضمن حد السعر",
    "why_noinst": "التداول غير متاح",
    "sell_recv": "💵 إجمالي المستلم: {amount}",
    "sell_pnl": "📈 مقارنة بتكلفة مشتريات البوت ({cost}): {pnl} ({pct})",
    "sell_reset": "🔄 بدأ البوت Plan A من جديد، والشراء متوقف حتى تختار «▶️ تشغيل الشراء».",
    "sell_broken": "⚠️ انقطع البيع قبل اكتماله. اختر «🛑 بيع الكل وإيقاف الخطة» مرة أخرى لبيع ما تبقى، وراجع OKX.",
    "panel_title": "🎛 لوحة التحكم",
    "panel_arm": "🎯 تُوضع الأوامر عند {arm} ({pct})",
    "panel_usdt": "🏦 USDT المتاح {free} · المحجوز {frozen}",
    "panel_pf": "🧾 المحفظة {value} · {dot} {pnl} ({pct})",
    "panel_bal": "💼 الأرصدة",
    "panel_sum": "🧮 المجموع: {total}",
    "panel_spot": "🏦 السبوت: {total}",
    "panel_spot_sub": "USDT متاح {free} · في الأوامر {frozen}",
    "panel_fut": "📈 الفيوتشر: {eq}",
    "panel_time": "🕒 آخر تحديث {time}",
    "pb_refresh": "🔄 تحديث",
    "pb_full": "📊 الملخص الكامل",
    "pb_stop": "⏸ إيقاف",
    "pb_resume": "▶️ تشغيل",
    "pb_planb": "🔄 Plan B",
    "pb_plana": "↩️ Plan A",
    "pb_halt": "⏹ إيقاف وإلغاء",
    "pb_sell": "🛑 بيع الكل",
    "pb_hist": "📒 السجل",
    "h_title": "📒 سجل العمليات",
    "h_empty": "لا توجد عمليات مسجّلة بعد. يبدأ التسجيل من أول عملية شراء أو بيع بعد هذا التحديث.",
    "h_cap": "💼 رأس المال",
    "h_cap_pnl": "📈 الربح الكلي: {pnl} ({pct})",
    "h_cap_pnl_neg": "📉 الخسارة الكلية: {pnl} ({pct})",
    "h_cap_in": "↘️ المحوَّل إلى الحساب: {amount}",
    "h_cap_val": "💰 قيمة الحساب الآن: {amount}",
    "h_cap_coins": "🪙 منها عملات: {amount}",
    "h_rounds": "🏁 الجولات المنتهية بالبيع",
    "h_round": "{dot} {pnl} ({pct}) · {date}{part}",
    "h_round_part": " · ✂️ بيع {pct}",
    "h_rounds_tot": "المحقق في كل الجولات: {pnl}",
    "h_now": "🔹 المحفظة الحالية",
    "h_coin": "▫️ {coin} · {cost} · متوسط {avg}",
    "h_last": "🧾 آخر العمليات",
    "h_g_buy": "🟢 شراء المستوى {n} · {usd}",
    "h_g_buy_nolvl": "🟢 شراء · {usd}",
    "h_g_sell": "🔴 بيع · {usd}",
    "h_g_in": "🏦 دخل رصيد · {usd}",
    "h_g_out": "🏦 خرج رصيد · {usd}",
    "h_g_plan_b": "🔄 التحويل إلى Plan B من {start}",
    "h_g_plan_a": "🔄 الرجوع إلى Plan A",
    "h_g_sub": "{date} · {coins}",
    "h_g_sub_t": "{date}",
    "h_n_coins": "{n} عملات",
    "h_more": "التفاصيل الكاملة (الكميات والأسعار) في ملف CSV.",
    "h_csv_btn": "📄 ملف CSV بكل العمليات",
    "h_csv_cap": "سجل عمليات Spot Ladder حتى {time}",
    "h_csv_fail": "⚠️ تعذّر إرسال ملف السجل. حاول مرة أخرى بعد قليل.",
    "fix_head": "🛠 تصحيح: عملات المستوى {level} لم تُشترَ فعليًا",
    "fix_body": "بسبب خطأ في أرقام الأوامر، سجّل البوت مشتريات قديمة لهذه العملات بدل أن يشتريها: {coins} بإجمالي {amount}. هذه العملات بِيعت قبل ذلك، وليست في الحساب الآن.",
    "fix_next": "صحّح البوت السجل، وألغى أوامر BTC المفتوحة وأعاد وضعها بالمبالغ الصحيحة، ويشتري الآن عملات هذا المستوى بأرقام أوامر جديدة.",
    "fix_fail": "⚠️ وجد البوت عملات مسجّلة غير موجودة في الحساب، لكن تعذّر إلغاء أمر المستوى {level}. لم يُغيَّر شيء. راجع الأوامر على OKX.",
    "cash_head": "🏦 تغيّر رصيد USDT بدون عملية من البوت",
    "cash_body": "الفرق: {diff} | المتوقع حسب عمليات البوت {exp} | الموجود الآن على OKX {now}",
    "cash_why": "الأسباب المعتادة: تحويل من أو إلى الحساب الفرعي، شراء أو بيع يدوي، استرداد من Earn. البوت يحسب حجم الخطة من الرصيد الجديد تلقائيًا.",
    "disarm_failed": "🚨 ارتفع BTC فوق سعر الإلغاء، لكن تعذّر التأكد من إلغاء أمر الشراء عند المستوى {level}. يواصل البوت متابعته ويحاول الإلغاء كل دقيقة. راجع OKX.",
    "confirm_expired": "⌛ انتهت صلاحية هذا التأكيد (٥ دقائق)، ولم يتغيّر شيء. اختر الأمر مرة أخرى إذا أردت.",
    "alts_resume": "♻️ يستكمل البوت شراء العملات البديلة لمستوى {level} بعد انقطاع، دون تكرار ما اشتراه.",
    "fut_head": "💼 تذكير: رصيد الفيوتشر تجاوز {base}",
    "fut_body": "الرصيد الآن {eq}، والزيادة {excess}.",
    "fut_two": "➡️ حسب قاعدتك: حوّل {two} (ثلثا الزيادة) إلى الحساب الفرعي spoot لخطة السبوت.",
    "fut_one": "الثلث الباقي: {one}.",
    "fw_head": "📅 تقرير الفيوتشر الأسبوعي ({start} – {end})",
    "fw_none": "لا توجد صفقات فيوتشر مغلقة خلال الأيام السبعة الماضية.",
    "fw_net": "📈 الصافي بعد الرسوم والتمويل: {net}",
    "fw_net_neg": "📉 الصافي بعد الرسوم والتمويل: {net}",
    "fw_prev": "الأسبوع السابق: {prev}",
    "fw_count": "🔢 الصفقات {n} · الرابحة {w} ({wr})",
    "fw_avg": "⚖️ متوسط الربح {aw} · متوسط الخسارة {al} · R:R {rr}",
    "fw_pf": "معامل الربح {pf}",
    "fw_costs": "💸 الرسوم {fee} · التمويل {fund}",
    "fw_side": "{dot} {side} {net} ({n})",
    "fw_hold": "⏱ مدة الاحتفاظ: الرابحة {hw} · الخاسرة {hl}",
    "fw_best": "🏆 أفضل صفقة: {coin} {pnl}",
    "fw_worst": "🩸 أسوأ صفقة: {coin} {pnl}",
    "fw_coins": "🪙 حسب العملة: {coins}",
    "fw_notes": "💡 ملاحظات",
    "fw_n_hold": "⚠️ الصفقات الخاسرة تبقى مفتوحة أطول من الرابحة. اقطع الخسارة أسرع.",
    "fw_n_big": "⚠️ {n} صفقة خسارتها أكبر من {lim} (القاعدة 5).",
    "fw_n_fee": "⚠️ الرسوم {pct} من إجمالي الأرباح. أوامر Limit تقلّلها.",
    "fw_n_side": "📌 الشورت رابح واللونج خاسر هذا الأسبوع.",
    "fw_n_rr": "⚠️ متوسط الخسارة أكبر من متوسط الربح (R:R أقل من 1).",
    "fw_n_ok": "✅ لا ملاحظات سلبية هذا الأسبوع.",
    "fw_fail": "⚠️ تعذّرت قراءة صفقات الفيوتشر من OKX: {error}",
    "fw_nokey": "مفتاح قراءة الفيوتشر غير مضبوط، فلا يمكن إعداد التقرير.",
    "fut_note": "البوت يقرأ الرصيد فقط ولا يحوّل شيئًا. بعد التحويل يكبر حجم خطة السبوت تلقائيًا.",
    "fut_ok_head": "✅ تم ربط قراءة رصيد الفيوتشر (قراءة فقط، الحساب الرئيسي)",
    "fut_ok_bal": "رصيد حساب التداول الرئيسي الآن: {eq}",
    "fut_ok_rule": "يصلك تذكير منفصل مع ملخص الصباح والمساء فقط عندما يتجاوز الرصيد {at}، لتحويل ثلثي ما فوق {base} إلى spoot.",
    "fut_not_main": "المفتاح من حساب فرعي، والفيوتشر في الحساب الرئيسي",
    "fut_l": "📈 رصيد الفيوتشر {eq} · {tail}",
    "fut_l_head": "📈 رصيد الفيوتشر: {eq}",
    "fut_l_tail": "↪️ {tail}",
    "fut_l_move": "حوّل {two} إلى spoot",
    "fut_l_above": "فوق الألف بـ {x}",
    "fut_l_below": "تحت الألف بـ {x}",
    "fut_refused": "⛔ مفتاح قراءة حساب الفيوتشر مرفوض: {reason}. أنشئ مفتاحًا بصلاحية القراءة فقط (Read)، دون تداول أو سحب.",
    "base_line": "💼 الميزانية الأساسية {base} | حجم الخطة الآن {plan} | {diff}",
    "base_low": "💼 الميزانية الأساسية {base} | الرصيد أقل من الحد الأدنى للخطة ({min})",
    "diff_below": "أقل بـ {pct}",
    "diff_above": "أعلى بـ {pct}",
    "diff_above_max": "أعلى بـ {pct} (الحد الأقصى)",
    "diff_same": "مطابق للخطة ✅",
    "stop_confirm": "هل تريد إيقاف الشراء مؤقتًا؟",
    "stop_confirm_note": "لن يرسل البوت أوامر شراء جديدة حتى تختار «▶️ تشغيل الشراء» من القائمة.",
    "yes_stop": "نعم، أوقف",
    "cancel": "إلغاء",
    "stop_cancelled": "لم يتغيّر شيء، والشراء ما زال مفعّلًا.",
    "already_on": "الشراء مفعّل بالفعل.",
    "already_off": "الشراء متوقف بالفعل. للتشغيل اختر «▶️ تشغيل الشراء» من القائمة.",
    "t_summary": "📊 ملخص خطة الشراء المتدرّج",
    "t_morning": "☀️ ملخص الصباح",
    "t_evening": "🌙 ملخص المساء",
    "t_after_fill": "📊 ملخص الخطة بعد الشراء عند مستوى {level}",
    "t_start": "🚀 بدأ بوت الشراء المتدرّج العمل",
    "t_start_ok": "🚀 بدأ البوت العمل · الحساب {account} ✅ · بلا صلاحية سحب",
    "t_account_ok": "🔐 تم التحقق من الحساب الفرعي {account}. مفتاح الربط لا يتيح السحب.",
    "mode_live": "🟢 الوضع الفعلي — ينفّذ البوت أوامر شراء حقيقية على OKX",
    "mode_paper": "🧪 الوضع التجريبي — يحاكي البوت الشراء دون تنفيذ صفقات حقيقية",
    "btc_now": "🟠 سعر BTC الآن: {price}",
    "btc_24h": "{dot} التغيّر خلال آخر ٢٤ ساعة: {pct}",
    "orders_open": "📌 أوامر شراء BTC مفتوحة وتنتظر وصول السعر إلى مستويات الشراء",
    "cancel_above": "↩️ يلغي البوت الأوامر المفتوحة إذا ارتفع BTC فوق {disarm} (الفارق عن السعر الحالي: {pct})",
    "arm_at": "🎯 يضع البوت أوامر شراء BTC عند وصول السعر إلى {arm} (الفارق عن السعر الحالي: {pct})",
    "next_level": "📍 أقرب مستوى شراء: {level} (الفارق عن السعر الحالي: {pct})",
    "budget": "💰 حجم الخطة: {amount}",
    "budget_est": "💰 حجم الخطة المتوقع حسب الرصيد الحالي: {amount}",
    "budget_low": "💰 رصيد USDT الحالي أقل من الحد الأدنى للخطة ({min})",
    "budget_rule": "يُحسب حجم الخطة من رصيد USDT في الحساب الفرعي، بحد أدنى {min} وحد أقصى {max}.",
    "spent": "إجمالي المشتريات حتى الآن: {amount} ({pct} من الميزانية)",
    "left": "المتبقي من الميزانية: {amount}",
    "levels_head": "🪜 مستويات الشراء",
    "level_line": "{icon} المستوى {level} | المبلغ {amount} | {state}",
    "st_waiting": "السعر لم يصل إلى المستوى بعد",
    "st_placed": "أمر شراء BTC مفتوح",
    "st_placing": "البوت يرسل أمر الشراء الآن",
    "st_done": "اكتمل شراء BTC والعملات البديلة",
    "st_alts_running": "اكتمل شراء BTC، والبوت يشتري العملات البديلة الآن",
    "st_alts_pending": "اكتمل شراء BTC، وشراء العملات البديلة معلّق",
    "st_partial": "نُفّذ جزء من أمر شراء BTC",
    "pf_head": "🧾 المحفظة الحالية",
    "pf_line": "• {coin} | تكلفة الشراء: {cost} | متوسط سعر الشراء: {avg} | السعر الآن: {price} | الربح/الخسارة: {pct}",
    "pf_total": "📈 إجمالي المحفظة | تكلفة الشراء: {cost} | القيمة الآن: {value} | الربح/الخسارة: {pnl} ({pct})",
    "pf_empty": "🧾 المحفظة فارغة. لم ينفّذ البوت أي عملية شراء حتى الآن.",
    "bal_total": "🏦 إجمالي رصيد الحساب الفرعي: {amount}",
    "bal_usdt": "• USDT: {qty} | المتاح: {free} | المحجوز للأوامر المفتوحة: {frozen}",
    "bal_coin": "• {coin}: {qty} | القيمة التقريبية: {amount}",
    "bal_empty": "• لا يوجد رصيد في الحساب الفرعي",
    "bal_ok": "✔️ رصيد USDT كافٍ. حجم الخطة: {amount}",
    "bal_short": "⚠️ رصيد USDT أقل من الحد الأدنى للخطة | الرصيد: {have} | الحد الأدنى: {need} | المبلغ الناقص: {gap} USDT",
    "bal_extra": "ℹ️ الرصيد يزيد عن الحد الأقصى للخطة، والمبلغ الزائد ({amount}) لن يُستخدم.",
    "bal_paper": "🏦 رصيد الحساب غير متاح في الوضع التجريبي لأن مفتاح OKX غير مربوط",
    "bal_paper_need": "المطلوب لإكمال الخطة: {amount} USDT",
    "bal_error": "🏦 تعذّر جلب رصيد الحساب من OKX الآن",
    "rules": "⚙️ بعد تنفيذ أمر شراء BTC عند أي مستوى، يشتري البوت العملات البديلة المخصصة لهذا المستوى. "
             "إذا ارتفع سعر إحدى العملات بأكثر من {pct} خلال آخر ٢٤ ساعة، يستبعدها البوت ويوزّع المبلغ المخصص لها: "
             "60% لشراء BTC و40% لشراء ETH. لا يبيع البوت إلا إذا اخترت «🛑 بيع الكل وإيقاف الخطة» من القائمة.",
    "paused": "⏸ الشراء متوقف مؤقتًا. للمتابعة، اختر «▶️ تشغيل الشراء» من القائمة.",
    "updated": "🕒 آخر تحديث {time}",
    "watch_line": "👀 {coin} {price} · أقرب مستوى {level} ({dist})",
    "watch_line_low": "👀 {coin} {price} · تحت كل المستويات",
    "watch_line_na": "👀 {coin} · السعر غير متاح الآن",
    "watch_d_head": "👀 {coin} {price}",
    "watch_msg_head": "👀 متابعة الأسهم",
    "watch_msg_sub": "تنبيهات فقط · البوت لا يشتري · الشراء يدوي",
    "watch_b_head": "👀 {name} · {sym}",
    "watch_b_hit": "✅ {level}   اتلمس",
    "watch_b_now": "▶️ الآن {price}",
    "watch_b_wait": "⏳ {level}   ‹{dist}›",
    "watch_b_count": "📊 اتلمس {hit} من {total}",
    "watch_p_line": "👀 {name} {price} · {dots} · {near}",
    "watch_p_near": "أقرب {level} ({dist})",
    "watch_p_low": "تحت كل المستويات",
    "watch_d_below": "  ⬇️ تحت: {levels}",
    "watch_d_none_below": "  ⬇️ تحت: السعر تحت كل المستويات",
    "watch_d_above": "  ⬆️ اتلمست: {levels} · فاضل {left} من {total} مستويات",
    "watch_near": "👀 {coin} قرّب من مستوى {level}: السعر الآن {price} ({dist}). للمتابعة فقط، البوت لا يشتري.",
    "watch_hit": "🎯 {coin} وصل مستوى {level}: السعر الآن {price}.{next} للمتابعة فقط، البوت لا يشتري.",
    "watch_next": " المستوى التالي {level}.",
    "placed_head": "📌 وضع البوت أوامر شراء BTC على OKX",
    "placed_reason": "وصل سعر BTC إلى {price}، وهو أقل من سعر التفعيل {arm}.",
    "placed_plan": "حجم الخطة: {amount}، محسوبًا من رصيد USDT في الحساب الفرعي.",
    "placed_line": "• المستوى {level} | الكمية: {qty} BTC | قيمة الأمر: {amount}",
    "placed_cancel": "يلغي البوت الأوامر التي لم تُنفّذ تلقائيًا إذا ارتفع BTC فوق {disarm}.",
    "filled_head": "✅ تم تنفيذ أمر الشراء عند مستوى {level}",
    "filled_body": "اشترى البوت {qty} BTC بسعر {price}، بإجمالي {amount}.",
    "filled_next": "يشتري البوت الآن العملات البديلة المخصصة لهذا المستوى…",
    "disarm_head": "↩️ ارتفع BTC فوق سعر الإلغاء {disarm}. السعر الآن: {price}",
    "disarm_body": "أُلغيت الأوامر التي لم تُنفّذ، وأصبح رصيد USDT المحجوز لها متاحًا من جديد.",
    "disarm_next": "يضع البوت أوامر الشراء من جديد عندما يعود السعر إلى {arm}.",
    "gone_head": "⚠️ أمر شراء BTC عند مستوى {level} لم يعد مفتوحًا على OKX",
    "gone_partial": "نُفّذ جزء من الأمر، وأُضيفت الكمية المنفّذة إلى المشتريات.",
    "gone_again": "عند التفعيل التالي، يضع البوت أمر الشراء من جديد.",
    "alts_head": "🛒 مشتريات العملات البديلة عند مستوى {level}",
    "alts_amount": "المبلغ المخصص للشراء: {amount}",
    "alt_bought": "✅ {coin} | الكمية المشتراة: {qty} | سعر الشراء: {price} | الإجمالي: {amount}",
    "alt_partial": "⚠️ شراء جزئي — قيمة الشراء {amount} من أصل {wanted}",
    "alt_skipped": "⏭ استبعد البوت {coin}. السبب: {reason}. خُصّص مبلغها ({amount}) للشراء البديل.",
    "why_pump": "ارتفاع سعرها بنسبة {pct} خلال آخر ٢٤ ساعة",
    "why_halted": "توقّف تداولها على OKX",
    "backup_bought": "🔁 شراء بديل | {coin} | الكمية: {qty} | سعر الشراء: {price} | الإجمالي: {amount}",
    "backup_all_btc": "ℹ️ لم يستوفِ ETH شرط الشراء أيضًا، فخصّص البوت المبلغ البديل بالكامل لشراء BTC.",
    "nofund_head": "🚨 رصيد USDT لا يكفي لوضع أوامر شراء BTC",
    "nofund_body": "وصل BTC إلى {price}، وهو أقل من سعر التفعيل {arm}. وضع أوامر الشراء يحتاج إلى {amount} USDT، والرصيد أقل من ذلك.",
    "nofund_next": "لم يضع البوت أي أمر. حوّل USDT إلى الحساب الفرعي ليضع البوت أوامر الشراء عند أسعار المستويات، ويشتري فورًا أي مستوى نزل السعر تحته.",
    "catch_up": "⚡ السعر كان تحت مستوى أو أكثر قبل توفّر الرصيد، فاشترى البوت المستوى {levels} فورًا بسعر السوق.",
    "catch_deep": "⚡ السعر تحت آخر مستوى في السلم: اشترى البوت المستوى {levels} فورًا بسعر السوق، ووزّع باقي المستويات تحت السعر الحالي بنفس المسافات والنسب: {prices}.",
    "missed_head": "🚨 وصل BTC إلى مستوى {level} دون تنفيذ الشراء",
    "missed_body": "وصل السعر إلى هذا المستوى قبل توفّر رصيد USDT الكافي، فلم يكن هناك أمر شراء مفتوح.",
    "missed_next": "بعد إضافة الرصيد، يشتري البوت هذا المستوى فورًا بسعر السوق (وهو أقل من سعر المستوى). إن كان السعر تحت آخر مستوى، يشتري أقرب مستوى فقط ويوزّع الباقي تحت السعر.",
    "funded": "✔️ رصيد USDT كافٍ الآن. يضع البوت أوامر شراء BTC عند أسعار المستويات، ويشتري فورًا أي مستوى نزل السعر تحته.",
    "altfund_head": "🚨 رصيد USDT لا يكفي لشراء العملات البديلة",
    "altfund_body": "تم شراء BTC عند مستوى {level}. شراء العملات البديلة يحتاج إلى {amount} USDT، والرصيد المتاح أقل من ذلك.",
    "altfund_next": "حوّل USDT إلى الحساب الفرعي الآن. يمكن للبوت شراء العملات البديلة ما دام سعر BTC عند {ceiling} أو أقل.",
    "altfar_head": "🚨 لم ينفّذ البوت شراء العملات البديلة لمستوى {level}",
    "altfar_body": "لم يتوفر رصيد USDT وقت الشراء. ارتفع BTC الآن إلى {price} وتجاوز الحد المحدد للشراء ({ceiling}).",
    "altfar_next": "ينتظر البوت عودة BTC إلى {ceiling} أو أقل. عندها يشتري العملات البديلة إذا كان الرصيد كافيًا.",
    "broken_head": "🚨 توقّف شراء العملات البديلة لمستوى {level} قبل اكتماله",
    "broken_body": "أوقف البوت الشراء مؤقتًا لتجنّب تكرار الشراء. راجع الأوامر على OKX وصحّح حالة التنفيذ في البوت، ثم اختر «▶️ تشغيل الشراء» من القائمة.",
    "budget_btc": "⚠️ لم يضع البوت أوامر شراء BTC لأن قيمتها تتجاوز الميزانية المحددة.",
    "budget_alts": "⚠️ لم يشترِ البوت العملات البديلة لمستوى {level} لأن تكلفة الشراء تتجاوز الميزانية المحددة.",
    "error": "⚠️ حدث خطأ في البوت: {error}",
    "stopped": "⏸ تم إيقاف الشراء مؤقتًا. لن يرسل البوت أي أوامر شراء جديدة حتى تختار «▶️ تشغيل الشراء» من القائمة.",
    "stopped_note": "📌 أوامر شراء BTC المفتوحة على OKX تظل نشطة، وقد تُنفّذ أثناء الإيقاف المؤقت.",
    "resumed": "▶️ تم استئناف الشراء.",
    # --- added 2026-11-25: bot down, approaching the trigger, API key, targets
    "down_head": "⚠️ كان البوت متوقفًا عن العمل",
    "down_body": "توقّف البوت من {since} حتى {until} (مدة التوقف: {minutes} دقيقة).",
    "down_next": "عاد البوت للعمل الآن. راجع الملخص للتأكد من حالة الأوامر.",
    "near_head": "⚡ اقترب سعر BTC من سعر التفعيل",
    "near_body": "سعر BTC الآن {price}، ويبعد {pct} عن سعر التفعيل {arm}.",
    "near_ok": "✔️ رصيد USDT جاهز: {have}. حجم الخطة سيكون {need}.",
    "near_short": "⚠️ رصيد USDT أقل من الحد الأدنى للخطة: {have} من أصل {need}. حوّل {gap} USDT على الأقل قبل وصول السعر.",
    "min_head": "🚨 رصيد USDT أقل من الحد الأدنى للخطة",
    "min_body": "وصل BTC إلى {price}، وهو أقل من سعر التفعيل {arm}. الرصيد المتاح للخطة {have} USDT، والحد الأدنى {min} USDT.",
    "min_next": "لم يضع البوت أي أمر. حوّل {gap} USDT على الأقل إلى الحساب الفرعي، وسيضع البوت الأوامر عند أسعار المستويات، ويشتري فورًا أي مستوى نزل السعر تحته.",
    "resized_head": "🔄 وجد البوت USDT متاحًا أكثر من المحسوب، فكبّر أوامر الشراء المفتوحة",
    "resized_body": "حجم الخطة الآن {amount}. الأسعار كما هي، والذي تغيّر هو الكميات فقط.",
    "near_paper": "الوضع التجريبي: لا يوجد رصيد حقيقي للتحقق منه.",
    "key_head": "🔑 مفتاح OKX لا يعمل",
    "key_body": "رفضت OKX مفتاح الربط ({reason}). قد يكون انتهى بعد ١٤ يومًا من عدم النشاط، أو حُذف، أو تغيّرت بياناته.",
    "key_next": "أنشئ مفتاحًا جديدًا للحساب الفرعي بصلاحيتي القراءة والتداول فقط، وضعه في Railway. لن يضع البوت أي أوامر حتى يعود المفتاح للعمل.",
    "key_back": "✔️ عاد مفتاح OKX للعمل، واستأنف البوت المراقبة.",
    "refused_head": "⛔ رفض البوت التشغيل الفعلي حمايةً للحساب",
    "refused_body": "السبب: {reason}",
    "target_head": "🎯 وصل BTC إلى {target}",
    "target_body": "هذا أحد أهداف الخطة. البوت لا يبيع تلقائيًا، والقرار لك.",
}
BTN_STATUS, BTN_STOP, BTN_RESUME = TXT["btn_status"], TXT["btn_stop"], TXT["btn_resume"]
BTN_ON_NOW, BTN_OFF_NOW = TXT["btn_on_now"], TXT["btn_off_now"]
BTN_PLAN_B, BTN_PLAN_A = TXT["btn_plan_b"], TXT["btn_plan_a"]


def keyboard(paused, plan="A"):
    """3 small buttons in one row (the current mode carries a ✓) + one plan button under them."""
    row = [BTN_STATUS, BTN_OFF_NOW, BTN_RESUME] if paused else [BTN_STATUS, BTN_STOP, BTN_ON_NOW]
    return {"keyboard": [[{"text": x} for x in row], [{"text": BTN_PLAN_A if plan == "B" else BTN_PLAN_B}]],
            "resize_keyboard": True, "is_persistent": True}


KEYBOARD = keyboard(False)
BUTTONS = {BTN_STATUS: "/status", BTN_STOP: "/stop", BTN_RESUME: "/resume",
           BTN_ON_NOW: "/mode", BTN_OFF_NOW: "/mode", BTN_PLAN_B: "/planb", BTN_PLAN_A: "/plana",               # pressing the ✓ button just reports the mode
           # older labels, in case Telegram still shows an old keyboard
           "📊 عرض الملخص": "/status", "⏸ إيقاف الشراء": "/stop", "▶️ استئناف الشراء": "/resume"}
RAW_KEYS = {"coins", "icon", "state", "reason", "dot", "diff", "pname", "parts", "slots", "tail", "part"}          # values that are Arabic text, not numbers/Latin
_LATIN = re.compile(r"(?<![{A-Za-z0-9_])(BTC|USDT|OKX|ETH|\d+%)(?![A-Za-z0-9_}])")


def _ltr(text):
    return _LATIN.sub(lambda m: iso(m.group(1)), text)


def T(key, **kw):
    """One Telegram line from TXT (HTML-escaped), right-to-left, Latin words and numbers kept left-to-right."""
    tpl = _ltr(html.escape(TXT[key], quote=False))
    vals = {k: (v if k in RAW_KEYS else iso(html.escape(str(v), quote=False))) for k, v in kw.items()}
    out = RLM + tpl.format(**vals)
    # keep "a · b · c" and "🟢 +1.2%" in right-to-left order when the parts are numbers / Latin words
    out = out.replace(" · ", f" {RLM}·{RLM} ")
    return out


# ---- message layout (Telegram HTML): bold title, quoted body, items "first part" bold + " · " between parts
def B(x):
    return f"<b>{x}</b>"


def I(x):
    return f"<i>{x}</i>"


def quote(lines, expandable=False):
    """Plain lines (old-bot style: one fact per line). Only the long rules text is a collapsible quote."""
    lines = [l for l in lines if l is not None]
    if not lines:
        return ""
    if expandable:
        return "<blockquote expandable>" + "\n".join(lines) + "</blockquote>"
    return "\n".join(lines)


def item(line, split=False):
    """'• BTC | a | b' -> '• <b>BTC</b> · a · b' (split=True puts the details on a second line)."""
    parts = line.split(" | ")
    if len(parts) == 1:
        return line
    head = parts[0]
    lead = head[:len(head) - len(head.lstrip(RLM + "•✅📌⏳🟡⛔🔁 "))]
    head_txt = head[len(lead):]
    first = lead + B(head_txt) if head_txt else lead
    rest = " | ".join(parts[1:])
    return first + ("\n" + RLM + "      " + rest if split else " | " + rest)


def item_lines(line):
    """'head | a | b' -> head on its own line, then each part on its own indented line."""
    parts = line.split(" | ")
    if len(parts) == 1:
        return line
    return parts[0] + "".join("\n" + RLM + "      " + x for x in parts[1:])


def coin_block(line, pnl):
    """Portfolio: '• BTC | cost | avg | now | pnl' -> 3 short lines with a green/red dot."""
    parts = line.split(" | ")
    if len(parts) < 5:
        return item(line, split=True)
    dot = "🟢" if pnl >= 0 else "🔴"
    name = parts[0].replace("•", "").strip(RLM + " ")
    pad = "\n" + RLM + "      "
    return f"{RLM}{dot} {B(name)} | {parts[4]}{pad}{parts[1]} | {parts[2]}{pad}{parts[3]}"


def card(head, lines=(), expandable=False):
    """Alert layout: bold first line, the rest in a quote block."""
    lines = [l for l in lines if l]
    return B(head) + ("\n\n" + "\n".join(lines) if lines else "")


def bar(frac, n=10):
    k = max(0, min(n, round(frac * n)))
    return "▰" * k + "▱" * (n - k)


def money(x, d=0):
    return f"{x:,.{d}f}$"


def pfmt(x):
    """Price without scientific notation and without useless decimals: 59,257 / 9.03 / 0.1449 / 0.000003344."""
    if not x:
        return "0"
    if x >= 1000:
        return f"{x:,.0f}"
    import math
    d = max(2, 3 - int(math.floor(math.log10(abs(x)))))
    return f"{x:,.{d}f}"


def heavy(t):
    """Digits as Unicode bold sans-serif digits (look heavier than normal bold in Telegram)."""
    return "".join(chr(0x1D7EC + int(c)) if c.isdigit() else c for c in t)


def qfmt(q):
    """Quantity: 0.00074 / 207 / 4,490,000 (no trailing zeros)."""
    t = f"{q:,.8f}".rstrip("0").rstrip(".")
    return t or "0"


def dot_pct(x):
    """(dot, '+1.2%') with 0.0% grey instead of a red '-0.0%'."""
    if abs(x) < 0.05:
        return "⚪", "0.0%"
    return ("🟢" if x > 0 else "🔴"), f"{x:+.1f}%"


def pct(x, sign=True):
    return f"{x:+.1f}%" if sign else f"{x:.0f}%"
HERE = os.path.dirname(os.path.abspath(__file__))


def load_env():
    for name in ("extra.env", ".env"):
        p = os.path.join(HERE, name)
        if not os.path.exists(p):
            continue
        for line in open(p, encoding="utf-8"):
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def cairo_dt(ts=None):
    utc = datetime.fromtimestamp(ts, timezone.utc) if ts else datetime.now(timezone.utc)
    try:
        from zoneinfo import ZoneInfo
        return utc.astimezone(ZoneInfo("Africa/Cairo"))
    except Exception:
        from datetime import timedelta
        return utc + timedelta(hours=2)


def cairo_now():                 # uses iso(), defined below; only called at run time
    t = cairo_dt()
    return iso(t.strftime("%Y-%m-%d %H:%M")) + " (بتوقيت القاهرة)"


def now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


LOG_FILE = [os.path.join(HERE, "spot_ladder.log")]


def log(msg):
    line = f"{now()}  {msg}"
    print(line, flush=True)
    if LOG_FILE[0]:
        with open(LOG_FILE[0], "a", encoding="utf-8") as f:
            f.write(line + "\n")


def fmt(x):
    s = f"{x:.12f}".rstrip("0").rstrip(".")
    return s or "0"


def next_id(old):
    """Next order-id counter: +1, but never below the current minute number, so ids stay unique even if the
    saved state is lost and the counters start again from 0."""
    return max(int(old or 0) + 1, int(time.time() // 60))


def floor_to(x, step):
    return int(x / step + 1e-9) * step


# --------------------------------------------------------------------------- exchange
class KeyProblem(RuntimeError):
    """OKX refused the API key (expired, deleted, wrong secret/passphrase, IP...)."""


class OKX:
    def __init__(self, live):
        self.live = live
        # keys of the OKX SUB-ACCOUNT only - deliberately different names from the main bot's OKX_API_KEY
        self.key = os.environ.get("LADDER_OKX_API_KEY", "").strip()
        self.secret = os.environ.get("LADDER_OKX_API_SECRET", "").strip()
        self.pp = os.environ.get("LADDER_OKX_API_PASSPHRASE", "").strip()
        if live and not (self.key and self.secret and self.pp):
            raise SystemExit("LADDER_LIVE=true but LADDER_OKX_API_KEY / LADDER_OKX_API_SECRET / "
                             "LADDER_OKX_API_PASSPHRASE (sub-account key) are missing")
        self._inst = {}
        self.paper_limits = {}           # paper mode: cl_id -> [inst, px, sz, state, filled]

    AUTH_CODES = {"50100", "50101", "50102", "50103", "50104", "50105", "50106", "50107", "50110", "50111",
                  "50112", "50113", "50114", "50119", "50120", "50121", "50122"}

    def _req(self, method, path, params=None, body=None, signed=False):
        q = ("?" + urllib.parse.urlencode(params)) if params else ""
        data = json.dumps(body) if body is not None else ""
        hdr = {"Content-Type": "application/json", "User-Agent": "spot-ladder/2.0"}
        if signed:
            t = datetime.now(timezone.utc)
            ts = t.strftime("%Y-%m-%dT%H:%M:%S.") + f"{t.microsecond // 1000:03d}Z"
            sign = base64.b64encode(hmac.new(self.secret.encode(), (ts + method + path + q + data).encode(),
                                             hashlib.sha256).digest()).decode()
            hdr.update({"OK-ACCESS-KEY": self.key, "OK-ACCESS-SIGN": sign, "OK-ACCESS-TIMESTAMP": ts,
                        "OK-ACCESS-PASSPHRASE": self.pp})
        last = None
        for attempt in range(4):
            try:
                r = urllib.request.Request(BASE + path + q, data=data.encode() if data else None,
                                           headers=hdr, method=method)
                with urllib.request.urlopen(r, timeout=15) as resp:
                    out = json.loads(resp.read().decode())
                if str(out.get("code")) == "0":
                    return out.get("data", [])
                last = f"OKX {path} code {out.get('code')}: {out.get('msg')} {out.get('data')}"
                if str(out.get("code")) in self.AUTH_CODES:
                    raise KeyProblem(f"{out.get('code')} {out.get('msg')}")
                if str(out.get("code")) != "50011":
                    raise RuntimeError(last)
            except urllib.error.HTTPError as e:
                if e.code in (401, 403) and signed:
                    try:
                        j = json.loads(e.read().decode())
                        raise KeyProblem(f"{j.get('code')} {j.get('msg')}")
                    except (ValueError, AttributeError):
                        raise KeyProblem(f"HTTP {e.code}")
                last = f"network: {e}"
            except (urllib.error.URLError, TimeoutError, ConnectionError, json.JSONDecodeError) as e:
                last = f"network: {e}"
            time.sleep(1.5 * (attempt + 1))
        raise RuntimeError(last or f"OKX {path} failed")

    def ticker(self, inst):
        """(last, ask, change over the last 24h)"""
        t = self._req("GET", "/api/v5/market/ticker", {"instId": inst})[0]
        last, op = float(t["last"]), float(t.get("open24h") or 0)
        return last, float(t["askPx"] or t["last"]), (last / op - 1) if op else 0.0

    def price_limit(self, inst):
        """(highest buy price, lowest sell price) OKX accepts right now; (None, None) if unknown."""
        try:
            d = self._req("GET", "/api/v5/public/price-limit", {"instId": inst})[0]
            return float(d.get("buyLmt") or 0) or None, float(d.get("sellLmt") or 0) or None
        except Exception:
            return None, None

    @staticmethod
    def band_from_error(err):
        """OKX 51137/51138 say 'The highest price limit for the buy leg is 1,615.98' -> 1615.98."""
        m = re.search(r"(?:5113[6-9]).*?is ([\d,]+\.?\d*)", str(err))
        return float(m.group(1).replace(",", "").rstrip(".")) if m else None

    def bid(self, inst):
        t = self._req("GET", "/api/v5/market/ticker", {"instId": inst})[0]
        return float(t.get("bidPx") or t["last"])

    def post_order(self, inst, body, cl_id, resume=False):
        """Send an order once. If the answer is lost (timeout, retry hitting the duplicate client id),
        ask OKX whether the order exists before calling it a failure - never a blind second order."""
        old = self.find(inst, cl_id)
        if old is not None:
            age = time.time() - float(old.get("cTime") or 0) / 1000 if old.get("cTime") else 0
            if age > 6 * 3600 and not resume:          # same id as an order from hours ago: NOT this order
                raise RuntimeError(f"{inst}: client id {cl_id} already used by an older order - nothing sent")
            return
        try:
            self._req("POST", "/api/v5/trade/order", body=body, signed=True)
        except KeyProblem:
            raise
        except Exception as e:
            time.sleep(1.0)
            if self.find(inst, cl_id) is None:
                raise
            log(f"order {cl_id}: '{e}' but OKX has the order - continuing")

    @staticmethod
    def net_fill(inst, o, side):
        """(qty, price) after fees: a buy fee is taken in the coin, a sell fee in USDT.
        qty * price = USDT really paid (buy) or really received (sell)."""
        q, avg = float(o.get("accFillSz") or 0), float(o.get("avgPx") or 0)
        fee, fccy = float(o.get("fee") or 0), o.get("feeCcy", "")      # fee is negative
        if q <= 0:
            return 0.0, 0.0
        if side == "buy" and fccy == inst.split("-")[0]:
            qn = max(1e-12, q + fee)
            return qn, q * avg / qn
        if side == "sell" and fccy == inst.split("-")[1]:
            return q, (q * avg + fee) / q
        return q, avg

    def sell_ioc(self, inst, px, sz, cl_id):
        """Sell at least at px (IOC). Returns (qty sold, net price received)."""
        if not self.live:
            return sz, px
        for band_try in range(4):                   # OKX's band moves: resend just above the lowest price it names
            try:
                self.post_order(inst, {"instId": inst, "tdMode": "cash", "side": "sell", "ordType": "ioc",
                                       "px": fmt(px), "sz": fmt(sz), "clOrdId": cl_id}, cl_id)
                break
            except RuntimeError as e:
                lim = self.band_from_error(e)
                if not lim or band_try == 3:
                    raise
                tick = self.inst(inst)[2]
                px = floor_to(max(px, lim) * 1.0005, tick) + tick
                log(f"{cl_id}: under OKX price band ({lim}) -> retry at {px}")
        for _ in range(10):
            time.sleep(0.7)
            o = self.find(inst, cl_id)
            if o and o.get("state") in ("filled", "canceled", "mmp_canceled"):
                return self.net_fill(inst, o, "sell")
        raise RuntimeError(f"{inst} sell {cl_id} state unknown - check OKX")

    def inst(self, inst):
        """(lotSz, minSz, tickSz, live?)"""
        if inst not in self._inst:
            d = self._req("GET", "/api/v5/public/instruments", {"instType": "SPOT", "instId": inst})
            if not d:
                return (1, float("inf"), 1, False)
            d = d[0]
            self._inst[inst] = (float(d["lotSz"]), float(d["minSz"]), float(d["tickSz"]), d.get("state") == "live")
        return self._inst[inst]

    def check_account(self, want_label):
        """Live only: refuse to run on the main account or with a withdraw-enabled key."""
        cfg = self._req("GET", "/api/v5/account/config", signed=True)[0]
        uid, main_uid = str(cfg.get("uid", "")), str(cfg.get("mainUid", ""))
        perm = str(cfg.get("perm", "")).lower()
        if not uid or uid == main_uid:
            raise SystemExit("REFUSED: this API key belongs to the MAIN OKX account. Create the key inside the "
                             f"sub-account '{want_label}' and use that.")
        if "withdraw" in perm:
            raise SystemExit("REFUSED: this API key has WITHDRAW permission. Make a key with Read + Trade only.")
        if "trade" not in perm:
            raise SystemExit("REFUSED: this API key has no TRADE permission.")
        return f"sub-account uid {uid} (main {main_uid}), key permissions: {perm}"

    def balances(self):
        """Live only: {'total_usd': x, 'coins': [(ccy, qty, usd_value, avail, frozen)]}; None in paper mode."""
        if not self.live:
            return None
        d = self._req("GET", "/api/v5/account/balance", signed=True)
        if not d:
            return {"total_usd": 0.0, "coins": []}
        f = lambda v: float(v) if v not in (None, "") else 0.0
        coins, avg = [], {}
        for x in d[0].get("details", []):
            qty = f(x.get("eq") or x.get("cashBal"))
            if qty <= 0:
                continue
            coins.append((x.get("ccy", "?"), qty, f(x.get("eqUsd")), f(x.get("availBal")), f(x.get("frozenBal"))))
            if f(x.get("openAvgPx")) > 0:                  # OKX's own average cost of the coin (trading account)
                avg[x.get("ccy", "?")] = f(x.get("openAvgPx"))
        coins.sort(key=lambda c: -c[2])
        return {"total_usd": f(d[0].get("totalEq")), "coins": coins, "avg": avg}

    def usdt(self):
        if not self.live:
            return float("inf")
        d = self._req("GET", "/api/v5/account/balance", {"ccy": "USDT"}, signed=True)
        det = d[0].get("details", []) if d else []
        return float(det[0].get("availBal") or 0) if det else 0.0

    def usdt_total(self):
        """Live: all USDT in the sub-account (free + held by open orders). Paper: None."""
        if not self.live:
            return None
        d = self._req("GET", "/api/v5/account/balance", {"ccy": "USDT"}, signed=True)
        det = d[0].get("details", []) if d else []
        return float(det[0].get("eq") or det[0].get("cashBal") or 0) if det else 0.0

    def find(self, inst, cl_id):
        try:
            d = self._req("GET", "/api/v5/trade/order", {"instId": inst, "clOrdId": cl_id}, signed=True)
            return d[0] if d else None
        except RuntimeError as e:
            if "51603" in str(e):
                return None
            raise

    # ---- resting limit (BTC levels)
    def place_limit(self, inst, px, sz, cl_id):
        if not self.live:
            self.paper_limits.setdefault(cl_id, [inst, px, sz, "live", 0.0])
            return
        self.post_order(inst, {"instId": inst, "tdMode": "cash", "side": "buy", "ordType": "limit",
                               "px": fmt(px), "sz": fmt(sz), "clOrdId": cl_id}, cl_id)

    def limit_state(self, inst, cl_id, last_px=None):
        """(state, filled_base, avg_px). state: live / partially_filled / filled / canceled / missing"""
        if not self.live:
            o = self.paper_limits.get(cl_id)
            if not o:
                return "missing", 0.0, 0.0
            if o[3] == "live" and last_px is not None and last_px <= o[1]:
                o[3], o[4] = "filled", o[2]
            return o[3], o[4], o[1]
        o = self.find(inst, cl_id)
        if not o:
            return "missing", 0.0, 0.0
        q, avg = self.net_fill(inst, o, "buy")
        return o.get("state"), q, avg

    def cancel(self, inst, cl_id):
        if not self.live:
            o = self.paper_limits.get(cl_id)
            if o and o[3] == "live":
                o[3] = "canceled"
            return
        try:
            self._req("POST", "/api/v5/trade/cancel-order", body={"instId": inst, "clOrdId": cl_id}, signed=True)
        except RuntimeError as e:
            if "51400" not in str(e) and "51401" not in str(e) and "51402" not in str(e):   # already done
                raise

    # ---- immediate buy (alts, backup)
    def buy_ioc(self, inst, px, sz, cl_id, resume=False):
        if not self.live:
            return sz, px
        for band_try in range(4):                   # OKX's price band moves every second: follow it a few times
            try:
                self.post_order(inst, {"instId": inst, "tdMode": "cash", "side": "buy", "ordType": "ioc",
                                       "px": fmt(px), "sz": fmt(sz), "clOrdId": cl_id}, cl_id, resume)
                break
            except RuntimeError as e:                # above the band: resend just under the band OKX names
                lim = self.band_from_error(e)
                if not lim or band_try == 3:
                    raise
                px = floor_to(min(px, lim) * 0.9995, self.inst(inst)[2])
                log(f"{cl_id}: above OKX price band ({lim}) -> retry at {px}")
        for _ in range(10):
            time.sleep(0.7)
            o = self.find(inst, cl_id)
            if o and o.get("state") in ("filled", "canceled", "mmp_canceled"):
                return self.net_fill(inst, o, "buy")
        raise RuntimeError(f"{inst} order {cl_id} state unknown - check OKX")


# --------------------------------------------------------------------------- telegram
class TG:
    def __init__(self):
        # its own Telegram bot first (LADDER_TELEGRAM_*), the old bot's variables only as a fallback
        # .strip(): a pasted value often carries a hidden newline/space, which breaks the Telegram URL
        self.tok = (os.environ.get("LADDER_TELEGRAM_BOT_TOKEN") or os.environ.get("TELEGRAM_BOT_TOKEN", "")).strip()
        self.chat = (os.environ.get("LADDER_TELEGRAM_CHAT_ID") or os.environ.get("TELEGRAM_CHAT_ID", "")).strip()
        self.offset = None
        self.paused_fn = None                    # set in main(): lambda -> True when buying is paused
        self.plan_fn = None                      # set in main(): lambda -> "base budget vs plan" line
        self.label_fn = None                     # set in main(): lambda -> (plan name, label text)
        self.price_fn = None                     # set in main(): lambda -> BTC price line (first line of every message)

    def status_line(self):
        if self.paused_fn is None:
            return ""
        label = ""
        if self.label_fn is not None:
            try:
                label = self.label_fn()[1]
            except Exception:
                label = ""
        line = B(T("status_off" if self.paused_fn() else "status_on") + label)
        if self.price_fn is not None:
            try:
                line = self.price_fn() + "\n" + line
            except Exception as e:
                log(f"price line failed: {e}")
        if self.plan_fn is not None:
            try:
                line += "\n" + self.plan_fn()
            except Exception as e:
                log(f"plan line failed: {e}")
        return line

    def send(self, text, inline=None, raw=False):
        """Every message starts with the price + buying status (raw=True: as is). inline = [[(label, data), ...]].
        Returns Telegram's message_id (or None)."""
        sl = "" if raw else self.status_line()
        if sl:
            text = sl + "\n\n" + text
        if len(text) > 4000:                                 # Telegram refuses > 4,096: drop the folded details
            text = re.sub(r"<blockquote expandable>.*?</blockquote>", "", text, flags=re.S)
            if len(text) > 4000:
                text = re.sub(r"<[^>]+>", "", text)[:3990] + " …"
        log("TG: " + re.sub(r"</?[a-z][^>]*>", "", text).replace("\n", " | "))
        if not (self.tok and self.chat):
            return
        try:
            data = {"chat_id": self.chat, "text": text, "parse_mode": "HTML",
                    "link_preview_options": json.dumps({"is_disabled": True}),
                    "reply_markup": json.dumps(
                        {"inline_keyboard": [[{"text": t, "callback_data": c} for t, c in r] for r in inline]}
                        if inline else {"remove_keyboard": True})}   # buttons live in the "Menu" list now
            url = f"https://api.telegram.org/bot{self.tok}/sendMessage"
            try:
                r = urllib.request.urlopen(url, urllib.parse.urlencode(data).encode(), timeout=15).read()
            except urllib.error.HTTPError as e:
                if e.code != 400:
                    raise
                data.pop("parse_mode")                       # formatting rejected -> send plain text
                data["text"] = html.unescape(re.sub(r"</?[a-z][^>]*>", "", text))
                r = urllib.request.urlopen(url, urllib.parse.urlencode(data).encode(), timeout=15).read()
            try:
                return json.loads(r.decode()).get("result", {}).get("message_id")
            except Exception:
                return None
        except Exception as e:
            log("telegram send failed: " + str(e).replace(self.tok, "<token>"))   # never print the token
        return None

    def send_document(self, name, data, caption=""):
        """Send a file (bytes) to the chat. True if Telegram took it."""
        if not (self.tok and self.chat):
            return False
        import uuid
        bnd = uuid.uuid4().hex
        body = b""
        for k, v in (("chat_id", self.chat), ("caption", caption)):
            body += (f"--{bnd}\r\nContent-Disposition: form-data; name=\"{k}\"\r\n\r\n{v}\r\n").encode()
        body += (f"--{bnd}\r\nContent-Disposition: form-data; name=\"document\"; filename=\"{name}\"\r\n"
                 f"Content-Type: text/csv\r\n\r\n").encode() + data + f"\r\n--{bnd}--\r\n".encode()
        try:
            req = urllib.request.Request(f"https://api.telegram.org/bot{self.tok}/sendDocument", data=body,
                                         headers={"Content-Type": f"multipart/form-data; boundary={bnd}"})
            urllib.request.urlopen(req, timeout=30).read()
            return True
        except Exception as e:
            log("telegram document failed: " + str(e).replace(self.tok, "<token>"))
            return False

    def delete(self, msg_id):
        if not (self.tok and self.chat and msg_id):
            return
        try:
            urllib.request.urlopen(f"https://api.telegram.org/bot{self.tok}/deleteMessage", urllib.parse.urlencode(
                {"chat_id": self.chat, "message_id": msg_id}).encode(), timeout=15).read()
        except Exception:
            pass                                          # too old / already gone: nothing to do

    def edit(self, msg_id, text, inline):
        """Replace a message in place (the control panel). False if it no longer exists."""
        if not (self.tok and self.chat and msg_id):
            return False
        data = {"chat_id": self.chat, "message_id": msg_id, "text": text, "parse_mode": "HTML",
                "link_preview_options": json.dumps({"is_disabled": True}),
                "reply_markup": json.dumps({"inline_keyboard": [[{"text": t, "callback_data": c} for t, c in r]
                                                                for r in inline]})}
        try:
            urllib.request.urlopen(f"https://api.telegram.org/bot{self.tok}/editMessageText",
                                   urllib.parse.urlencode(data).encode(), timeout=15).read()
            return True
        except urllib.error.HTTPError as e:
            try:
                body = e.read().decode()
            except Exception:
                body = ""
            return "not modified" in body                   # same content = still fine
        except Exception as e:
            log("telegram edit failed: " + str(e).replace(self.tok, "<token>"))
            return False

    MENU = [("panel", "🎛 لوحة التحكم"), ("history", "📒 سجل العمليات"), ("help", "❓ المساعدة")]     # the rest work when typed (see /help)

    def set_menu(self):
        """The commands list behind Telegram's "Menu" button (next to the message box) - replaces the big buttons."""
        if not (self.tok and self.chat):
            return
        base = f"https://api.telegram.org/bot{self.tok}/"
        try:
            urllib.request.urlopen(base + "setMyCommands", urllib.parse.urlencode({"commands": json.dumps(
                [{"command": c, "description": d} for c, d in self.MENU], ensure_ascii=False)}).encode(),
                timeout=15).read()
            urllib.request.urlopen(base + "setChatMenuButton", urllib.parse.urlencode({
                "chat_id": self.chat, "menu_button": json.dumps({"type": "commands"})}).encode(), timeout=15).read()
        except Exception as e:
            log("telegram menu failed: " + str(e).replace(self.tok, "<token>"))

    PANEL_CMDS = {"p_refresh": "/panel_refresh", "p_full": "/status", "p_stop": "/stop", "p_resume": "/resume",
                  "p_planb": "/planb", "p_plana": "/plana", "p_halt": "/halt", "p_sell": "/sellall", "p_part": "/sellpart",
                  "p_hist": "/history"}

    def commands(self, wait=0):
        """New commands. wait > 0 = long polling: Telegram answers the moment a message/button arrives."""
        if not (self.tok and self.chat):
            if wait:
                time.sleep(wait)
            return []
        try:
            p = {"timeout": int(max(0, wait))}
            if self.offset is not None:
                p["offset"] = self.offset
            with urllib.request.urlopen(f"https://api.telegram.org/bot{self.tok}/getUpdates?" +
                                        urllib.parse.urlencode(p), timeout=int(max(0, wait)) + 15) as r:
                ups = json.loads(r.read().decode()).get("result", [])
        except Exception:
            if wait:
                time.sleep(min(wait, 5))
            return []
        out = []
        for u in ups:
            self.offset = u["update_id"] + 1
            q = u.get("callback_query")
            if q:                                              # inline button (yes / cancel)
                try:
                    urllib.request.urlopen(f"https://api.telegram.org/bot{self.tok}/answerCallbackQuery",
                                           urllib.parse.urlencode({"callback_query_id": q["id"]}).encode(),
                                           timeout=15).read()
                except Exception:
                    pass
                if str((q.get("message") or {}).get("chat", {}).get("id")) == str(self.chat):
                    d = str(q.get("data", ""))
                    out.append(self.PANEL_CMDS.get(d, "cb:" + d))
                continue
            m = u.get("message") or {}
            if str(m.get("chat", {}).get("id")) == str(self.chat):
                t = (m.get("text") or "").strip()
                if t in BUTTONS:
                    out.append(BUTTONS[t])
                elif t.startswith("/"):
                    out.append(t.split("@")[0].lower())
                elif t:
                    out.append("/panel")                     # any other text -> the control panel
        return out


# --------------------------------------------------------------------------- state
# Net USDT moved into the sub-account before the ledger saw transfers (Nour: 1,486.62 + 94 on 2026-11-30 02:46).
# Every outside USDT change after CAP_TS is added on top of it.
CAP_BASE = 1580.62
CAP_TS = 1795999620                                    # 2026-11-30 02:47 Cairo


class State:
    """Saved to a JSON file, or to Redis when redis_url is given (Railway wipes files on every restart)."""

    def __init__(self, path, redis_url=""):
        self.path = path
        self.key = "spot_ladder:" + os.path.basename(path)
        self.r = None
        self.d = {"levels": {}, "fills": {}, "spent": 0.0, "paused": False, "alerts": {}, "arm_round": 0,
                  "armed": False}
        if redis_url:
            import redis                                   # pip install redis (only needed on Railway)
            self.r = redis.from_url(redis_url, decode_responses=True)
            raw = self.r.get(self.key)
            if raw:
                self.d.update(json.loads(raw))
        elif os.path.exists(path):
            self.d.update(json.load(open(path, encoding="utf-8")))

    def lv(self, lv):
        return self.d["levels"].setdefault(str(lv), {"btc": "waiting", "alts": "waiting", "btc_id": "",
                                                    "btc_qty": 0.0, "btc_cost": 0.0})

    def save(self):
        if self.r is not None:
            self.r.set(self.key, json.dumps(self.d))
            return
        tmp = self.path + ".tmp"
        json.dump(self.d, open(tmp, "w", encoding="utf-8"), indent=1)
        os.replace(tmp, self.path)

    def add_fill(self, coin, qty, cost, level=None, kind=""):
        f = self.d["fills"].setdefault(coin, {"qty": 0.0, "cost": 0.0})
        f["qty"] += qty
        f["cost"] += cost
        self.d["spent"] += cost
        self.d["cash_flow"] = self.d.get("cash_flow", 0.0) - cost       # USDT really paid (fees included)
        if qty > 0:
            self.record({"side": "buy", "coin": coin, "qty": qty, "price": cost / qty, "usd": cost,
                         "plan": self.d.get("plan_name", "A"), "level": level, "kind": kind})

    # ---- ledger: every buy / sell / outside USDT change, kept forever (own Redis key or .jsonl file)
    def _lpath(self):
        return os.path.splitext(self.path)[0] + "_ledger.jsonl"

    def record(self, rec):
        rec = dict(rec, ts=round(time.time()), t=cairo_dt().strftime("%Y-%m-%d %H:%M"))
        line = json.dumps(rec, ensure_ascii=False)
        try:
            if self.r is not None:
                self.r.rpush(self.key + ":ledger", line)
            else:
                with open(self._lpath(), "a", encoding="utf-8") as fh:
                    fh.write(line + "\n")
        except Exception as e:                            # a log line must never stop a trade
            log(f"ledger write failed: {e}")

    def ledger_mark(self, pick, **fields):
        """Add fields to the ledger rows pick(row) selects (used once to void a false entry). Returns how many."""
        n = 0
        try:
            if self.r is not None:
                rows = self.r.lrange(self.key + ":ledger", 0, -1)
                for i, x in enumerate(rows):
                    rec = json.loads(x)
                    if pick(rec):
                        rec.update(fields)
                        self.r.lset(self.key + ":ledger", i, json.dumps(rec, ensure_ascii=False))
                        n += 1
            elif os.path.exists(self._lpath()):
                recs = [json.loads(x) for x in open(self._lpath(), encoding="utf-8").read().splitlines() if x]
                for rec in recs:
                    if pick(rec):
                        rec.update(fields)
                        n += 1
                with open(self._lpath(), "w", encoding="utf-8") as fh:
                    fh.write("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in recs))
        except Exception as e:
            log(f"ledger mark failed: {e}")
        return n

    def ledger(self):
        try:
            if self.r is not None:
                rows = self.r.lrange(self.key + ":ledger", 0, -1)
            elif os.path.exists(self._lpath()):
                rows = open(self._lpath(), encoding="utf-8").read().splitlines()
            else:
                rows = []
        except Exception as e:
            log(f"ledger read failed: {e}")
            rows = []
        out = []
        for x in rows:
            try:
                out.append(json.loads(x))
            except Exception:
                pass
        return out


class Bot:
    def __init__(self, ex, st, tg, paper_cash=2590.0, arm=55000.0, disarm=65000.0, max_pump=0.10, slip=0.005,
                 alt_tol=0.02, min_plan=500.0, max_plan=4000.0, a_prices=None, a_w=None):
        self.ex, self.st, self.tg = ex, st, tg
        self.alt_tol = alt_tol
        self.paper_cash, self.arm, self.disarm, self.max_pump, self.slip = paper_cash, arm, disarm, max_pump, slip
        self.min_plan, self.max_plan = min_plan, max_plan
        self.a_prices, self.a_w = a_prices, a_w      # Plan A level prices and weights (None = the original ladder)
        self.resize_every, self._last_resize = 300, 0.0
        self.base_budget = 2600.0                       # the plan's original size, shown on every message
        self._pl_cache = (0.0, None)

    # ---- Plan A / Plan B
    def is_b(self):
        return self.st.d.get("plan_name") == "B"

    def a_px(self, lv):
        """Plan A price of a level (its own price list if set, else the original level price)."""
        if self.a_prices and self.num(lv) <= len(self.a_prices):
            return self.a_prices[self.num(lv) - 1]
        return lv

    def a_levels(self):
        """Plan A [(level, weight)] - its own weights if set, else the shared ones."""
        if not self.a_w:
            return list(LEVELS)
        return list(zip(ALL_KEYS[:len(self.a_w)], self.a_w))

    def keys(self):
        """Level slots of the active plan (Plan A may have 6, Plan B always 5)."""
        return [lv for lv, _ in self.lvls()]

    def any_keys(self):
        """Active slots plus any other slot that has a state (safety loops: resume, busy, cash check)."""
        have = self.st.d.get("levels", {})
        return self.keys() + [k for k in ALL_KEYS if k not in self.keys() and str(k) in have]

    def lvls(self):
        """[(level, weight)] of the active plan (Plan B keeps the original weights)."""
        return list(LEVELS) if self.is_b() else self.a_levels()

    def px(self, lv):
        """Price of a level in the active plan (Plan B keeps the same level slots at new prices).
        A level already bought keeps the price it was bought at, whatever plan is active later."""
        at = self.st.lv(lv).get("px_at")
        if at and self.st.lv(lv)["btc"].startswith("filled"):
            return at
        o = self.st.d.get("re_px", {}).get(str(lv))
        return o if o else self.base_px(lv)

    def base_px(self, lv):
        """Level price as the active plan defines it (no catch-up / re-ladder override)."""
        if self.is_b():
            return self.st.d.get("b_px", {}).get(str(lv), lv)
        return self.a_px(lv)

    def coin_slots(self, coin):
        """One mark per level (level 1 first, read right to left): ● bought  ○ level not reached
        ◐ level reached, coin still to buy  ✕ skipped (its money went to the backup)."""
        marks = []
        for lv in self.keys():
            s = self.st.lv(lv)
            if not s["btc"].startswith("filled"):
                marks.append("○")
                continue
            if coin == "BTC":
                marks.append("●")
                continue
            bought = s.get("alt_done", {}).get(coin, 0.0) >= 0.5 and coin not in s.get("skipped", [])
            backup = any(p[0] == coin and len(p) > 2 and p[2] >= 0.5 for p in s.get("bk_parts", []))
            if coin in s.get("skipped", []) and not backup:
                marks.append("✕")
            elif bought or backup:
                marks.append("●")
            elif coin in dict(ALTS) and s["alts"] != "done":
                marks.append("◐")
            else:
                marks.append("○")
        return RLM + "".join(marks)

    def level_parts(self, lv):
        """'BTC 67$ · ETH 44$ · ... · SOL مستبعدة' - what one level really bought (backup included)."""
        s = self.st.lv(lv)
        if not s["btc"].startswith("filled"):
            return ""
        spent = {"BTC": s.get("btc_cost", 0.0)}
        skipped = s.get("skipped", [])
        for c, v in s.get("alt_done", {}).items():
            if c not in skipped:
                spent[c] = spent.get(c, 0.0) + v
        for part in s.get("bk_parts", []):
            if len(part) > 2:
                spent[part[0]] = spent.get(part[0], 0.0) + part[2]
        sep = f" {RLM}·{RLM} "
        out = [iso(f"{c} {money(spent[c])}") for c in ["BTC"] + [a for a, _ in ALTS] if spent.get(c, 0) >= 0.5]
        out += [RLM + T("s_lvl_skip", coin=c).lstrip(RLM) for c in skipped]
        return sep.join(out)

    def num(self, lv):
        return ALL_KEYS.index(lv) + 1

    def lvname(self, lv):
        """'2 (58,371$)' - level number + its price in the active plan."""
        return f"{self.num(lv)} ({money(self.px(lv))})"

    def arm_px(self):
        return self.st.d["b_start"] if self.is_b() else self.a_arm()

    def a_arm(self):
        """Plan A places its limits when BTC is this low (same distance above level 1 as 55,000 over 53,400)."""
        return round(self.arm * self.a_px(LEVELS[0][0]) / LEVELS[0][0], 1)

    def disarm_px(self):
        return self.st.d["b_start"] * self.disarm / self.arm if self.is_b() else \
            round(self.disarm * self.a_px(LEVELS[0][0]) / LEVELS[0][0], 1)

    def label(self):
        if self.is_b():
            return "B", T("label_b", start=money(self.st.d["b_start"])).lstrip(RLM)
        return "A", T("label_a").lstrip(RLM)

    def avg_px(self, prices):
        """Average BTC price if every level in `prices` [(price, weight)] fills."""
        w = sum(p for _, p in prices)
        return w / sum(p / x for x, p in prices) if prices else 0.0

    def cancel_level(self, lv):
        """Cancel one resting BTC limit, CONFIRMED by OKX, and record any (partial) fill.
        False = could not confirm (the order may still be live): the caller must not place a new one."""
        st, ex = self.st, self.ex
        s = st.lv(lv)
        state, q, avg = "unknown", 0.0, 0.0
        for attempt in range(4):
            try:
                ex.cancel("BTC-USDT", s["btc_id"])
                state, q, avg = ex.limit_state("BTC-USDT", s["btc_id"], None)
            except KeyProblem:
                raise
            except Exception as e:
                log(f"cancel check {lv}: {e}")
                state = "unknown"
            if state in ("canceled", "filled", "missing", "mmp_canceled"):
                break
            time.sleep(1.0 if ex.live else 0)
        else:
            return False
        if state == "filled":
            s["btc"] = "filled"
        elif q > 0:
            s["btc"] = "filled (partial)"
        else:
            s["btc"] = "waiting"
        if q > 0:
            s["btc_qty"], s["btc_cost"] = q, q * avg
            st.add_fill("BTC", q, q * avg, self.num(lv), "limit")
        st.save()
        return True

    def cancel_open(self):
        """Cancel every resting BTC limit and record any fill. Returns '' or the level that could not be confirmed."""
        st = self.st
        for lv, pct in self.lvls():
            if st.lv(lv)["btc"] in ("placed", "placing") and not self.cancel_level(lv):
                return self.lvname(lv)
        st.d["armed"] = False
        if st.d.get("re_px"):
            self.pin_bought_prices()                     # a level bought on the new ladder keeps the price it was bought at
        st.d.pop("re_px", None)                          # next time the levels are placed at the plan's prices
        st.save()
        return ""

    def round_base(self):
        return self.st.d.get("round_base", 0.0)

    def blocking_alts(self):
        """A level whose BTC is bought but whose alts are not: switching now would forget them."""
        for lv in self.any_keys():
            s = self.st.lv(lv)
            if s["btc"].startswith("filled") and s["alts"] != "done" and not s["alts"].startswith("skipped"):
                return lv
        return None

    def new_round(self):
        """Archive the current ladder (what it bought stays in the portfolio) and start an empty one."""
        st = self.st
        self.pin_bought_prices()
        bought = []
        for lv, p in self.lvls():
            s = st.lv(lv)
            if s["btc"].startswith("filled"):
                bought.append({"n": self.num(lv), "px": self.px(lv), "amount": s.get("alloc") or 0.0,
                               "btc_cost": s.get("btc_cost", 0.0)})
        if bought:
            st.d.setdefault("rounds", []).append({
                "plan": st.d.get("plan_name", "A"), "start": st.d.get("b_start"),
                "time": cairo_dt().strftime("%Y-%m-%d %H:%M"), "levels": bought})
        st.d["levels"] = {}
        st.d.pop("re_px", None)
        st.d["armed"] = False
        st.d["round_base"] = st.d["spent"]
        st.d["rid"] = next_id(st.d.get("rid"))           # new client ids: never reuse an old order's id
        st.d["alerts"] = {k: v for k, v in st.d.get("alerts", {}).items() if not k.startswith(("miss", "alt_"))}
        st.save()

    def pin_bought_prices(self):
        """Before the level prices change (A<->B), remember the price of every level already bought."""
        for lv in self.any_keys():
            s = self.st.lv(lv)
            if s["btc"].startswith("filled") and not s.get("px_at"):
                s["px_at"] = self.px(lv)
        self.st.save()

    def b_restarts_month(self):
        """(times a new Plan B ladder was started this month, money of their level 1)."""
        m = cairo_dt().strftime("%Y-%m")
        xs = [x for x in self.st.d.get("b_restarts", []) if x.get("month") == m]
        return len(xs), sum(x.get("l1", 0.0) for x in xs)

    def buy_pending_alts(self):
        """Before a plan switch: alts the old ladder still owes are bought now (no +2% wait, no retries);
        if the USDT is not there, that level keeps its BTC only and the switch goes on. False = stop."""
        st = self.st
        for lv, pct in self.lvls():
            s = st.lv(lv)
            if not (s["btc"].startswith("filled") and s["alts"] in ("waiting", "in progress")):
                continue
            need, _ = self.alt_need(lv, pct)
            if s["alts"] == "waiting" and self.ex.usdt() < need * 0.995:    # set-aside money is released now
                s["alts"] = "skipped (switch)"
                st.save()
                self.tg.send(T("b_alts_dropped", level=self.lvname(lv), amount=money(need, 2)))
                continue
            self.tg.send(T("b_alts_first", level=self.lvname(lv)))
            try:
                self.alt_step(lv, pct, None, retry=False)   # None = no price ceiling: you chose to switch now
            except Exception as e:
                st.d.pop("switching", None)
                st.save()
                self.tg.send(T("error", error=str(e)[:200]))
                return False
        return True

    def switch_to_b(self, btc, restart=False):
        st, ex = self.st, self.ex
        old_b = (st.d.get("b_start"), st.d.get("b_time"), st.d.get("b_base")) if self.is_b() else None
        if self.is_b() and not restart:
            self.tg.send(T("b_already", time=st.d.get("b_time", ""), start=money(st.d["b_start"])))
            return
        if self.cash_total() + self.reserve() < self.min_plan:      # the switch releases the set-aside money
            self.tg.send(T("b_min", min=money(self.min_plan)))
            return
        st.d["switching"] = "B"
        st.save()
        bad = self.cancel_open()
        if bad:
            st.d.pop("switching", None)
            st.save()
            self.tg.send(card(T("b_failed_head"), [T("b_failed_body", level=bad), T("b_failed_next")]))
            return
        if not self.buy_pending_alts():
            return
        blk = self.blocking_alts()
        if blk:                                          # still not done (should not happen): stop safely
            st.d.pop("switching", None)
            st.save()
            self.tg.send(T("pending_alts", level=self.lvname(blk)))
            return
        self.new_round()                             # fresh ladder from level 1; past buys stay in the portfolio
        self.release_reserve()                       # money put aside by partial sells goes back into the plan
        if old_b:                                    # Plan B again: the old Plan B ladder goes to the history
            st.d.setdefault("b_history", []).append({"start": old_b[0], "time": old_b[1], "base": old_b[2],
                                                     "restart": True})
        base = LEVELS[0][0]
        start = round(ex.ticker("BTC-USDT")[0], 1)
        st.d["switch_n"] = next_id(st.d.get("switch_n"))
        st.d.update(plan_name="B", b_start=start, b_base=base, b_time=cairo_dt().strftime("%Y-%m-%d %H:%M"),
                    b_px={str(lv): round(start * lv / base, 1) for lv, _ in LEVELS})
        if st.d.get("paused"):
            st.d["paused"] = False
            self.tg.send(B(T("b_resumed")))
        # money for every level not bought yet, same rule as Plan A (all available USDT, by weights)
        plan, alloc = self.plan_now()
        st.d["plan"] = plan
        for lv, a in alloc.items():
            st.lv(lv)["alloc"] = a
        if old_b:
            st.d.setdefault("b_restarts", []).append({"month": cairo_dt().strftime("%Y-%m"), "start": start,
                                                      "prev": old_b[0], "l1": alloc.get(base, 0.0)})
        st.d.pop("switching", None)
        st.save()
        rows = [T("b_level_line", px=money(self.px(lv)), orig=money(self.a_px(lv)), amount=money(self.alloc_of(lv, p)))
                for lv, p in self.lvls()]
        st.record({"side": "plan", "plan": "B", "start": start, "budget": plan, "restart": bool(old_b)})
        self.tg.send(card(T("br_done_head" if old_b else "b_done_head"), [T("b_done_body", start=money(start))] + [item(x) for x in rows]))
        self.instant_buy(base)
        now_px = ex.ticker("BTC-USDT")[0]
        self.place_open(now_px, forced=True)
        self.tick(now_px)

    def instant_buy(self, lv):
        """Plan B, first level: buy its BTC share now (IOC, at most `slip` above the ask)."""
        st, ex = self.st, self.ex
        s = st.lv(lv)
        pct = dict(self.lvls())[lv]
        resume = s["btc"] == "buying"
        if not resume:
            part = s["btc"] == "filled (partial)"
            s["prev_qty"] = s.get("btc_qty", 0.0) if part else 0.0
            s["prev_cost"] = s.get("btc_cost", 0.0) if part else 0.0
        usd = self.alloc_of(lv, pct) * BTC_W - s["prev_cost"]
        if usd < 1:
            s["btc"] = "filled"
            st.save()
            return
        if not resume and self.usdt_free() < usd * 0.995:
            self.tg.send(T("b_nofund", price=money(self.px(lv))))
            return
        s["btc"] = "buying"
        st.save()
        q, c = self.buy_now("BTC", usd, s.get("ib_tag") or f"P{st.d.get('switch_n', 1)}L{lv}", resume)
        if q <= 0:
            s["btc"] = "filled (partial)" if s["prev_qty"] else "waiting"
            st.save()
            self.tg.send(T("b_instant_none", price=money(self.px(lv))))
            return
        st.add_fill("BTC", q, c, self.num(lv), "instant")
        if s.get("ib_pin"):                          # catch-up buy: the level is shown at the price really paid
            s["px_at"] = round(c / q, 1)
        s["btc_qty"], s["btc_cost"] = s["prev_qty"] + q, s["prev_cost"] + c
        s["btc"] = "filled" if c >= usd * 0.97 else "filled (partial)"
        st.save()
        msg = [T("b_instant", qty=qfmt(q), price=money(c / q, 1), amount=money(c, 2))]
        if s["btc"] == "filled (partial)":
            msg.append(T("b_instant_partial", amount=money(c, 2), wanted=money(usd, 2)))
        self.tg.send(card(T("filled_head", level=self.lvname(lv)), msg))

    def halt(self):
        """Pause + cancel the resting BTC limits. Nothing is sold."""
        st = self.st
        st.d["paused"] = True
        st.save()
        bad = self.cancel_open()
        self.tg.send(T("halt_failed", level=bad) if bad else B(T("halt_done")))

    def holdings(self):
        """[(coin, qty available, usd value)] - every coin in the sub-account except USDT (paper: the bot's fills)."""
        b = self.ex.balances()
        if b is None:
            out = []
            for c, f in self.st.d["fills"].items():
                if f["qty"] > 0:
                    try:
                        px = self.ex.ticker(f"{c}-USDT")[0]
                    except Exception:
                        px = f["cost"] / f["qty"]
                    out.append((c, f["qty"], f["qty"] * px))
            return out
        return [(c, avail, usd) for c, qty, usd, avail, frz in b["coins"] if c != "USDT" and avail > 0]

    def sell_preview(self):
        h = self.holdings()
        if not h:
            return None
        lines = [T("sell_list")] + [T("sell_item", coin=c, qty=qfmt(q), amount=money(v, 2)) for c, q, v in h]
        lines += ["", B(T("sell_total", amount=money(sum(v for _, _, v in h), 2))), I(T("sell_after"))]
        return card(T("sell_head"), lines)

    def sell_all(self):
        st, ex = self.st, self.ex
        st.d["paused"] = True
        st.save()
        bad = self.cancel_open()
        if bad:
            self.tg.send(T("sell_cancel_fail", level=bad))
            return
        st.d["selling"] = True
        st.d["sell_n"] = next_id(st.d.get("sell_n"))
        st.save()
        n = st.d["sell_n"]
        lines, left, recv = [], [], 0.0
        for coin, qty, usd in self.holdings():
            if usd < 0.5:                                # dust left by earlier sells is not worth an order
                continue
            got_q, got_c, rest, why = self.sell_coin(coin, qty, f"S{n}")
            if why:
                left.append(T("sell_left", coin=coin, qty=qfmt(qty), reason=why))
                continue
            recv += got_c
            if got_q > 0:
                st.d["cash_flow"] = st.d.get("cash_flow", 0.0) + got_c
                st.record({"side": "sell", "coin": coin, "qty": got_q, "price": got_c / got_q, "usd": got_c,
                           "plan": st.d.get("plan_name", "A")})
                st.save()
                lines.append(T("sell_line", coin=coin, qty=qfmt(got_q), price=pfmt(got_c / got_q), amount=money(got_c, 2)))
            if rest > 0 and rest * (got_c / got_q if got_q else 0) >= 0.5 or (rest > 0 and got_q == 0):
                lot, mn = ex.inst(f"{coin}-USDT")[:2]
                left.append(T("sell_left", coin=coin, qty=qfmt(rest),
                              reason=TXT["why_dust"] if floor_to(rest, lot) < mn else TXT["why_nofill"]))
        cost = st.d["spent"]
        msg = lines + left + ["", B(T("sell_recv", amount=money(recv, 2)))]
        if cost > 0:
            msg.append(T("sell_pnl", cost=money(cost, 2), pnl=f"{recv - cost:+,.2f}$", pct=pct(100 * (recv / cost - 1))))
        # archive this run and start Plan A again, paused
        st.record({"side": "round_end", "plan": st.d.get("plan_name", "A"), "spent": cost, "received": recv,
                   "pnl": recv - cost})
        hist = st.d.setdefault("history", [])
        hist.append({"ended": cairo_dt().strftime("%Y-%m-%d %H:%M"), "plan": st.d.get("plan_name", "A"),
                     "b_start": st.d.get("b_start"), "spent": cost, "received": recv, "fills": st.d["fills"],
                     "rounds": st.d.get("rounds", [])})
        keep = {"history": hist, "rid": next_id(st.d.get("rid")), "sell_n": n, "switch_n": st.d.get("switch_n", 0), "arm_round": st.d["arm_round"],
                "alive": st.d.get("alive"), "summaries_sent": st.d.get("summaries_sent", {}),
                "b_history": st.d.get("b_history", []), "cash_ref": st.d.get("cash_ref"),
                "cash_flow": st.d.get("cash_flow", 0.0)}
        keep.update({k: st.d[k] for k in ("fut_ok_said", "void_0018", "cap", "panel_id", "b_restarts") if k in st.d})
        st.d.clear()
        st.d.update({"levels": {}, "fills": {}, "spent": 0.0, "paused": True, "alerts": {}, "armed": False,
                     "plan_name": "A"}, **keep)
        st.save()
        msg.append(I(T("sell_reset")))
        self.tg.send(card(T("sell_done_head"), msg))

    def sell_coin(self, coin, qty, tag):
        """IOC sells of up to qty, never under 1% below the best bid nor under OKX's band.
        Returns (sold qty, USDT received, qty left, reason if the coin cannot be sold at all)."""
        ex = self.ex
        inst = f"{coin}-USDT"
        try:
            lot, mn, tick, ok = ex.inst(inst)
        except Exception:
            lot, mn, tick, ok = 1, float("inf"), 1, False
        if not ok:
            return 0.0, 0.0, qty, TXT["why_noinst"]
        got_q = got_c = 0.0
        rest = qty
        for attempt in range(3):
            sz = floor_to(rest, lot)
            if sz < mn:
                break
            px = floor_to(ex.bid(inst) * 0.99, tick) or tick
            if ex.live:
                _, lo = ex.price_limit(inst)
                if lo and lo > px:
                    px = lo
            q, avg = ex.sell_ioc(inst, px, sz, f"{tag}{coin}{attempt}"[:32])
            got_q += q
            got_c += q * avg
            rest -= q
            if q <= 0:
                break
        return got_q, got_c, rest, ""

    def busy(self):
        st = self.st
        return st.d.get("selling") or st.d.get("switching") or st.d.get("part_selling") or any(
            st.lv(lv).get("btc") in ("placing", "buying") or st.lv(lv).get("alts") == "in progress" for lv in self.any_keys())

    def part_preview(self, frac):
        h = self.holdings()
        if not h:
            return None
        h = [x for x in h if x[2] >= 1.0]                 # dust is left alone
        if not h:
            return None
        lines = [T("part_item", coin=c, qty=qfmt(q * frac), amount=money(v * frac, 2)) for c, q, v in h]
        lines += ["", B(T("part_total", amount=money(sum(v for _, _, v in h) * frac, 2))), I(T("part_after"))]
        return card(T("part_preview_head", pct=f"{100 * frac:.0f}%"), lines)

    def sell_part(self, frac):
        """Sell frac of every coin; the bot's records shrink by what was sold; the USDT is put aside (reserve)
        until sell-all or a plan switch. Open buy orders and the ladder are untouched."""
        st = self.st
        if self.busy():
            self.tg.send(T("part_busy"))
            return
        st.d["part_selling"] = True
        st.d["sell_n"] = next_id(st.d.get("sell_n"))
        st.save()
        n = st.d["sell_n"]
        lines, left, recv, cost_sold = [], [], 0.0, 0.0
        for coin, qty, usd in self.holdings():
            if usd < 1.0:                                # dust is left alone
                continue
            got_q, got_c, rest, why = self.sell_coin(coin, qty * frac, f"P{n}")
            if why:
                left.append(T("sell_left", coin=coin, qty=qfmt(qty * frac), reason=why))
                continue
            if got_q <= 0:
                left.append(T("sell_left", coin=coin, qty=qfmt(qty * frac), reason=TXT["why_nofill"]))
                continue
            f = st.d["fills"].get(coin)
            c_part = 0.0
            if f and f["qty"] > 0:                       # the bot's own records shrink by the sold share
                k = min(1.0, got_q / f["qty"])
                c_part = f["cost"] * k
                f["qty"] -= f["qty"] * k
                f["cost"] -= c_part
            spent0 = st.d["spent"]
            if spent0 > 0 and c_part:
                st.d["round_base"] = max(0.0, self.round_base() * (1 - c_part / spent0))
                st.d["spent"] = max(0.0, spent0 - c_part)
                if st.d.get("plan"):
                    st.d["plan"] = max(0.0, st.d["plan"] - c_part)
            st.d["reserve"] = self.reserve() + got_c
            st.d["cash_flow"] = st.d.get("cash_flow", 0.0) + got_c
            st.record({"side": "sell", "coin": coin, "qty": got_q, "price": got_c / got_q, "usd": got_c,
                       "plan": st.d.get("plan_name", "A"), "kind": "partial"})
            st.save()
            recv += got_c
            cost_sold += c_part
            lines.append(T("sell_line", coin=coin, qty=qfmt(got_q), price=pfmt(got_c / got_q), amount=money(got_c, 2)))
        st.d.pop("part_selling", None)
        pct_txt = f"{100 * frac:.0f}%"
        if recv > 0:
            st.d.setdefault("history", []).append({"ended": cairo_dt().strftime("%Y-%m-%d %H:%M"),
                                                   "plan": st.d.get("plan_name", "A"), "spent": cost_sold,
                                                   "received": recv, "partial": frac})
            st.record({"side": "round_end", "kind": "partial", "spent": cost_sold, "received": recv,
                       "pnl": recv - cost_sold})
        st.save()
        msg = lines + left + ["", B(T("sell_recv", amount=money(recv, 2)))]
        if cost_sold > 0:
            msg.append(T("part_cost", cost=money(cost_sold, 2), pnl=f"{recv - cost_sold:+,.2f}$",
                         pct=pct(100 * (recv / cost_sold - 1))))
        msg.append(B(T("part_reserved", amount=money(self.reserve(), 2))))
        self.tg.send(card(T("part_done_head", pct=pct_txt), msg))

    def switch_to_a(self):
        st = self.st
        if not self.is_b():
            self.tg.send(T("a_already"))
            return
        bad = self.cancel_open()
        if bad:
            self.tg.send(card(T("a_failed_head"), [T("a_failed_body", level=bad), T("a_failed_next")]))
            return
        st.d["switching"] = "A"
        st.save()
        ok = self.buy_pending_alts()                     # owed alts are bought first, then the switch
        st.d.pop("switching", None)
        st.save()
        if not ok:
            return
        blk = self.blocking_alts()
        if blk:
            self.tg.send(T("pending_alts", level=self.lvname(blk)))
            return
        self.new_round()                             # fresh Plan A ladder from level 1
        st.d.setdefault("b_history", []).append(
            {"start": st.d.get("b_start"), "time": st.d.get("b_time"), "base": st.d.get("b_base")})
        for k in ("b_start", "b_px", "b_base", "b_time"):
            st.d.pop(k, None)
        st.d["plan_name"] = "A"
        st.save()
        self.release_reserve()
        st.record({"side": "plan", "plan": "A"})
        self.tg.send(B(T("a_done", arm=money(self.arm_px()))))

    # ---- plan size: from the USDT in the sub-account, clamped to [min_plan, max_plan]
    def reserve(self):
        return self.st.d.get("reserve", 0.0)

    def usdt_free(self):
        """USDT the bot may spend: OKX available minus what partial sells put aside."""
        return self.ex.usdt() - self.reserve()

    def release_reserve(self):
        r = self.reserve()
        if r > 0:
            self.st.d.pop("reserve", None)
            self.st.save()
            self.st.record({"side": "reserve", "usd": -r, "note": "released"})
            self.tg.send(T("reserve_released", amount=money(r, 2)))

    def cash_total(self):
        v = self.ex.usdt_total()
        if v is None:                                    # paper: a pretend balance
            return max(0.0, self.paper_cash - self.st.d["spent"])
        return max(0.0, v - self.reserve())              # money put aside by partial sells is not in the plan

    def alloc_of(self, lv, pct):
        """Money for one level (BTC + alts). Set when its limit is placed; before that: share of the plan."""
        a = self.st.lv(lv).get("alloc")
        return a if a else pct * max(0.0, self.st.d.get("plan", self.paper_cash) - self.round_base())

    def alt_need(self, lv, pct):
        s = self.st.lv(lv)
        a = self.alloc_of(lv, pct)
        frac = 1.0
        if s["btc"] == "filled (partial)":
            target = a * BTC_W
            frac = min(1.0, s["btc_cost"] / target) if target else 0.0
        done = sum(s.get("alt_done", {}).values())
        return max(0.0, a * (1 - BTC_W) * frac - done), frac

    def quote(self, inst, ttl=3.0):
        """Ticker for DISPLAY only, reused for a few seconds so one message does not ask OKX twice.
        (Orders always use a fresh ex.ticker.)"""
        cache = self.__dict__.setdefault("_quotes", {})
        hit = cache.get(inst)
        if hit and time.time() - hit[0] < ttl:
            return hit[1]
        v = self.ex.ticker(inst)
        cache[inst] = (time.time(), v)
        return v

    def fetch_all(self, coins):
        """BTC ticker, coin prices and the balance at the same time (one round trip instead of several)."""
        from concurrent.futures import ThreadPoolExecutor
        jobs = {"BTC": lambda: self.quote("BTC-USDT"), "_bal": self.ex.balances}
        if getattr(self, "fut", None):
            jobs["_fut"] = self.fut_equity
        for c in coins:
            if c != "BTC":
                jobs[c] = (lambda c=c: self.quote(f"{c}-USDT"))
        out = {}
        with ThreadPoolExecutor(max_workers=8) as pool:
            fut = {k: pool.submit(f) for k, f in jobs.items()}
            for k, f in fut.items():
                try:
                    out[k] = f.result(timeout=20)
                except Exception:
                    out[k] = None
        return out

    def panel(self):
        """(text, buttons) of the control panel message."""
        st = self.st
        held_coins = [c for c, f in st.d["fills"].items() if f["qty"] > 0]
        got = self.fetch_all(held_coins)
        if not got.get("BTC"):
            got["BTC"] = self.ex.ticker("BTC-USDT")
        last, _, chg = got["BTC"]
        dt, pt = dot_pct(100 * chg)
        lines = ["<blockquote>" + B(T("h_price", price=heavy(money(last)))) + "\n" + T("h_chg", dot=dt, pct=pt) +
                 "</blockquote>",
                 B(T("status_off" if st.d.get("paused") else "status_on") + self.label()[1]), ""]
        nxt = [lv for lv in self.keys() if st.lv(lv)["btc"] in ("waiting", "placed", "placing")]
        if nxt:
            lines.append(T("s_next", n=self.num(nxt[0]), price=money(self.px(nxt[0])), pct=pct(100 * (self.px(nxt[0]) / last - 1))))
        if not st.d["armed"] and nxt:
            lines.append(T("panel_arm", arm=money(self.arm_px()), pct=pct(100 * (self.arm_px() / last - 1))))
        spent = st.d["spent"]
        try:
            plan = st.d.get("plan", spent) if (st.d["armed"] or spent) else self.plan_now()[0]
        except Exception:
            plan = st.d.get("plan", spent)
        rs, rp = spent - self.round_base(), plan - self.round_base()
        lines.append(T("s_done", spent=money(rs), plan=money(rp), pct=pct(100 * rs / rp if rp else 0, False)))
        pf = self.pf_rows(got)
        if pf:
            cost = sum(r[2] for r in pf)
            val = sum(r[3] for r in pf)
            d_, p_ = dot_pct(100 * (val / cost - 1)) if cost else ("⚪", "0.0%")
            lines.append(T("panel_pf", value=money(val), dot=d_, pct=p_, pnl=f"{val - cost:+,.2f}$"))
        # balances: spot (whole sub-account) above futures, totals in bold, details under each
        bal, tot = [], []
        sub = lambda x: RLM + "      " + x.lstrip(RLM)
        try:
            b = got.get("_bal")
            if b:
                u = [x for x in b["coins"] if x[0] == "USDT"]
                free, frozen = (u[0][3], u[0][4]) if u else (0.0, 0.0)
                total = b.get("total_usd") or sum(x[2] for x in b["coins"])
                tot.append(total)
                bal += [B(T("panel_spot", total=money(total))),
                        sub(T("panel_spot_sub", free=money(max(0.0, free - self.reserve())), frozen=money(frozen)))]

            if got.get("_fut") is not None:
                eq = got["_fut"]
                tot.append(eq)
                ex_ = eq - self.fut_base
                tail = TXT["fut_l_move"].format(two=iso(money(ex_ * self.fut_share))) if ex_ >= self.fut_min else \
                    TXT["fut_l_above" if ex_ >= 0 else "fut_l_below"].format(x=iso(money(abs(ex_))))
                bal += [B(T("panel_fut", eq=money(eq))), sub(RLM + tail)]
        except Exception as e:
            log(f"panel balances: {e}")
        if self.reserve() > 0:                                   # money put aside by partial sells
            bal.insert(2 if len(bal) >= 2 and got.get("_bal") else 0, sub(B(T("reserve_line", amount=money(self.reserve(), 2)))))
        if bal:
            lines += ["", B(RLM + TXT["panel_bal"])]
            if len(tot) == 2:                                    # spot + futures together first
                lines.append(B(T("panel_sum", total=money(sum(tot)))))
            lines += bal
        lines += ["", I(T("panel_time", time=cairo_dt().strftime("%H:%M:%S")))]
        lines += self.watch_lines(getattr(self, "watch_cfg", []))   # watch-only coins: always the last line
        text = B(RLM + TXT["panel_title"]) + "\n\n" + "\n".join(lines)
        L = lambda k: TXT[k]
        buttons = [[(L("pb_refresh"), "p_refresh"), (L("pb_full"), "p_full")],
                   [(L("pb_stop"), "p_stop"), (L("pb_resume"), "p_resume")],
                   [(L("pb_plana"), "p_plana"), (L("pb_brestart"), "p_planb")] if self.is_b() else
                   [(L("pb_planb"), "p_planb")],
                   [(L("pb_part"), "p_part"), (L("pb_sell"), "p_sell")],        # the two sells side by side
                   [(L("pb_halt"), "p_halt"), (L("pb_hist"), "p_hist")]]
        return text, buttons

    def price_line(self):
        """'🟠 BTC now: 59,352$ · 🔴 -0.7% in 24h' - bold, price underlined."""
        last, _, chg = self.quote("BTC-USDT")
        dt, pt = dot_pct(100 * chg)
        head = B(T("h_price", price=heavy(money(last))))
        return "<blockquote>" + head + "\n" + T("h_chg", dot=dt, pct=pt) + "</blockquote>\n" + RLM + "━━━━━━━━━━━━━━"

    def fut_setup(self):
        """Optional read-only key of the main account (where the futures are). Refused unless it is READ-ONLY."""
        self.fut = None
        self.fut_base = float(os.environ.get("LADDER_FUT_BASE", "1000"))
        self.fut_share = float(os.environ.get("LADDER_FUT_SHARE", "0.6667"))
        self.fut_min = float(os.environ.get("LADDER_FUT_MIN_EXCESS", "100"))
        self.fw_max_loss = float(os.environ.get("LADDER_FUT_MAX_LOSS", "20"))     # rule 5: max loss per trade
        k = os.environ.get("LADDER_FUT_API_KEY", "").strip()
        if not k:
            return
        f = OKX(False)
        f.live = True
        f.key, f.secret = k, os.environ.get("LADDER_FUT_API_SECRET", "").strip()
        f.pp = os.environ.get("LADDER_FUT_API_PASSPHRASE", "").strip()
        try:
            cfg = f._req("GET", "/api/v5/account/config", signed=True)[0]
            perm = str(cfg.get("perm", "")).lower()
        except Exception as e:
            self.tg.send(T("fut_refused", reason=str(e)[:120]))
            return
        if "trade" in perm or "withdraw" in perm:
            self.tg.send(T("fut_refused", reason=perm))
            return
        if cfg.get("mainUid") and cfg.get("uid") and str(cfg["mainUid"]) != str(cfg["uid"]):
            self.tg.send(T("fut_refused", reason=TXT["fut_not_main"]))
            return
        self.fut = f
        log("futures reader on (read-only key)")
        if not self.st.d.get("fut_ok_said"):
            try:
                eq = self.fut_equity()
            except Exception as e:
                eq = None
                log(f"futures balance: {e}")
            self.tg.send(card(T("fut_ok_head"), [
                T("fut_ok_bal", eq=money(eq, 2)) if eq is not None else None,
                T("fut_ok_rule", base=money(self.fut_base), at=money(self.fut_base + self.fut_min)),
                I(T("fut_note"))]))
            self.st.d["fut_ok_said"] = True
            self.st.save()

    def fut_line(self, eq):
        """'📈 Futures 1,107$ · transfer 72$ to spoot' (or how far above / below 1,000$)."""
        if eq is None:
            return None
        ex_ = eq - self.fut_base
        if ex_ >= self.fut_min:
            tail = TXT["fut_l_move"].format(two=iso(money(ex_ * self.fut_share)))
        elif ex_ >= 0:
            tail = TXT["fut_l_above"].format(x=iso(money(ex_)))
        else:
            tail = TXT["fut_l_below"].format(x=iso(money(-ex_)))
        return "\n".join([B(T("fut_l_head", eq=money(eq))), I(T("fut_l_tail", tail=tail))])

    def fut_positions(self, since_ms):
        """Closed futures positions (main account) whose last update is at or after since_ms, newest first."""
        out, after = [], None
        for _ in range(15):                                  # 100 per page; OKX keeps 3 months
            p = {"limit": "100"}
            if after:
                p["after"] = after
            d = self.fut._req("GET", "/api/v5/account/positions-history", p, signed=True) or []
            if not d:
                break
            out += [x for x in d if int(x.get("uTime") or 0) >= since_ms]
            oldest = min(int(x.get("uTime") or 0) for x in d)
            if oldest < since_ms or len(d) < 100:
                break
            after = str(oldest)
        return out

    def fut_week_text(self, now_ts=None):
        """Last 7 days of closed futures trades: the numbers of the performance log + what to fix."""
        if not getattr(self, "fut", None):
            return T("fw_nokey")
        now_ts = now_ts or time.time()
        start = now_ts - 7 * 86400
        rows = self.fut_positions(int((start - 7 * 86400) * 1000))
        f = lambda x, k: float(x.get(k) or 0)
        week = [x for x in rows if int(x.get("uTime") or 0) >= start * 1000]
        prev = [x for x in rows if int(x.get("uTime") or 0) < start * 1000]
        head = T("fw_head", start=cairo_dt(start).strftime("%d/%m"), end=cairo_dt(now_ts).strftime("%d/%m"))
        if not week:
            return card(head, [T("fw_none")])
        pnl = [f(x, "realizedPnl") for x in week]
        net = sum(pnl)
        wins = [p for p in pnl if p > 0]
        losses = [p for p in pnl if p <= 0]
        aw = sum(wins) / len(wins) if wins else 0.0
        al = sum(losses) / len(losses) if losses else 0.0
        gross_win, gross_loss = sum(wins), -sum(losses)
        fee = sum(f(x, "fee") for x in week)
        fund = sum(f(x, "fundingFee") for x in week)
        sgn = lambda v: f"{v:+,.2f}$"

        def hold(xs):
            if not xs:
                return "-"
            h = sum((int(x["uTime"]) - int(x["cTime"])) / 3.6e6 for x in xs) / len(xs)
            return f"{int(h // 24)}ي {int(h % 24)}س" if h >= 24 else f"{int(h)}س {int(h * 60 % 60)}د"
        win_x = [x for x in week if f(x, "realizedPnl") > 0]
        loss_x = [x for x in week if f(x, "realizedPnl") <= 0]
        coin = lambda x: str(x.get("instId", "?")).split("-")[0]
        lines = [B(T("fw_net" if net >= 0 else "fw_net_neg", net=sgn(net)))]
        if prev:
            lines.append(I(T("fw_prev", prev=sgn(sum(f(x, "realizedPnl") for x in prev)))))
        lines += ["", T("fw_count", n=len(week), w=len(wins), wr=f"{100 * len(wins) / len(week):.0f}%"),
                  T("fw_avg", aw=sgn(aw), al=sgn(al), rr=f"{aw / -al:.2f}" if al else "-"),
                  T("fw_pf", pf=f"{gross_win / gross_loss:.2f}" if gross_loss else "∞"),
                  T("fw_costs", fee=sgn(fee), fund=sgn(fund))]
        for side, dot, name in (("short", "🔴", "Short"), ("long", "🟢", "Long")):
            xs = [x for x in week if (x.get("direction") or x.get("posSide")) == side]
            if xs:
                lines.append(T("fw_side", dot=dot, side=name, net=sgn(sum(f(x, "realizedPnl") for x in xs)), n=len(xs)))
        lines.append(T("fw_hold", hw=hold(win_x), hl=hold(loss_x)))
        best = max(week, key=lambda x: f(x, "realizedPnl"))
        worst = min(week, key=lambda x: f(x, "realizedPnl"))
        lines.append(T("fw_best", coin=coin(best), pnl=sgn(f(best, "realizedPnl"))))
        if f(worst, "realizedPnl") < 0:
            lines.append(T("fw_worst", coin=coin(worst), pnl=sgn(f(worst, "realizedPnl"))))
        by = {}
        for x in week:
            by[coin(x)] = by.get(coin(x), 0.0) + f(x, "realizedPnl")
        top = sorted(by.items(), key=lambda kv: -abs(kv[1]))[:5]
        lines.append(T("fw_coins", coins=f" {RLM}·{RLM} ".join(iso(f"{c} {sgn(v)}") for c, v in top)))
        # what to fix (the rules of the performance log)
        notes = []
        hw = sum((int(x["uTime"]) - int(x["cTime"])) for x in win_x) / len(win_x) if win_x else 0
        hl = sum((int(x["uTime"]) - int(x["cTime"])) for x in loss_x) / len(loss_x) if loss_x else 0
        if loss_x and win_x and hl > hw * 1.2:
            notes.append(T("fw_n_hold"))
        big = [p for p in pnl if p < -self.fw_max_loss]
        if big:
            notes.append(T("fw_n_big", n=len(big), lim=money(self.fw_max_loss)))
        gp = sum(f(x, "pnl") for x in win_x)
        if gp > 0 and -fee / gp > 0.15:
            notes.append(T("fw_n_fee", pct=f"{100 * -fee / gp:.0f}%"))
        if al and aw / -al < 1:
            notes.append(T("fw_n_rr"))
        sides = {sd: sum(f(x, "realizedPnl") for x in week if (x.get("direction") or x.get("posSide")) == sd)
                 for sd in ("long", "short")}
        if sides["short"] > 0 > sides["long"]:
            notes.append(T("fw_n_side"))
        lines += ["", B(T("fw_notes"))] + (notes or [T("fw_n_ok")])
        return card(head, lines)

    def fut_week_report(self):
        try:
            self.tg.send(self.fut_week_text())
        except Exception as e:
            log(f"futures week report: {e}")
            self.tg.send(T("fw_fail", error=str(e)[:150]))

    def fut_equity(self):
        """Total equity of the main trading account in USD, or None."""
        if not getattr(self, "fut", None):
            return None
        d = self.fut._req("GET", "/api/v5/account/balance", signed=True)
        return float(d[0].get("totalEq") or 0) if d else None

    def fut_reminder(self):
        """Morning and evening only: a separate message when the futures balance is 100$+ above 1,000$."""
        if not getattr(self, "fut", None):
            return
        try:
            eq = self.fut_equity()
        except Exception as e:
            log(f"futures balance: {e}")
            return
        if eq is None:
            return
        excess = eq - self.fut_base
        if excess < self.fut_min:
            return
        self.tg.send(card(T("fut_head", base=money(self.fut_base)), [
            T("fut_body", eq=money(eq), excess=money(excess)),
            B(T("fut_two", two=money(excess * self.fut_share))),
            T("fut_one", one=money(excess * (1 - self.fut_share))), I(T("fut_note"))]))

    def plan_line(self):
        """'base 2,600 | plan now X | below/above by Y%' - every message, right under the status line."""
        st = self.st
        if st.d["armed"]:
            plan = st.d.get("plan", st.d["spent"])
        else:
            ts, cached = self._pl_cache
            if cached is None or time.time() - ts > 60:
                cached = self.plan_now()[0]
                self._pl_cache = (time.time(), cached)
            plan = cached
        base = money(self.base_budget)
        if plan < self.min_plan:
            return T("base_low", base=base, min=money(self.min_plan))
        d = 100 * (plan / self.base_budget - 1)
        if abs(d) < 1:
            diff = T("diff_same")
        elif d < 0:
            diff = T("diff_below", pct=f"{-d:.1f}%")
        else:
            diff = T("diff_above_max" if plan >= self.max_plan - 0.5 else "diff_above", pct=f"{d:.1f}%")
        return T("base_line", base=base, plan=money(plan), diff=diff.lstrip(RLM))

    def plan_now(self):
        """(plan size, {level: money}) for the levels not bought yet - all available USDT, split by their weights."""
        st = self.st
        spent = st.d["spent"]
        pending = sum(self.alt_need(lv, p)[0] for lv, p in self.lvls()
                      if st.lv(lv)["btc"].startswith("filled") and st.lv(lv)["alts"] in ("waiting", "in progress"))
        plan = min(self.max_plan, spent + self.cash_total())
        open_lv = [(lv, p) for lv, p in self.lvls() if st.lv(lv)["btc"] in ("waiting", "placed", "placing")]
        wsum = sum(p for _, p in open_lv)
        avail = max(0.0, plan - spent - pending)
        return plan, {lv: avail * p / wsum for lv, p in open_lv} if wsum else {}

    # ---- summary
    def summary(self, btc=None, title=None, foot=()):
        """Short block first (price, next level, levels, portfolio, USDT); details folded; notes at the end."""
        st, live = self.st, self.ex.live
        spent = st.d["spent"]
        got = self.fetch_all([c for c, f in st.d["fills"].items() if f["qty"] > 0])   # all prices + balance at once
        out = [B(RLM + (title or TXT["t_summary"]))]
        if btc:
            q = []
            nxt = [lv for lv in self.keys() if st.lv(lv)["btc"] in ("waiting", "placed", "placing")]
            if nxt:
                q.append(T("s_next", n=self.num(nxt[0]), price=money(self.px(nxt[0])), pct=pct(100 * (self.px(nxt[0]) / btc - 1))))
            q.append(T("s_disarm", disarm=money(self.disarm_px())) if st.d["armed"] else
                     T("s_arm", arm=money(self.arm_px()), pct=pct(100 * (self.arm_px() / btc - 1))))
            out += ["", "\n".join(q)]
        if st.d["armed"] or spent > 0:
            plan = st.d.get("plan", spent)
        else:
            try:
                plan = self.plan_now()[0]
            except Exception:
                plan = st.d.get("plan", self.min_plan)
        r_spent, r_plan = spent - self.round_base(), plan - self.round_base()
        frac = r_spent / r_plan if r_plan else 0
        if r_plan >= self.min_plan or r_spent > 0:
            out += ["", B(T("s_done", spent=money(r_spent), plan=money(r_plan), pct=pct(100 * frac, False))) +
                    "  " + bar(frac)]
        else:
            out += ["", B(T("budget_low", min=money(self.min_plan)))]
        show_plan = max(plan - self.round_base(), self.min_plan)
        lvl_details = []
        icons = {"waiting": "⏳", "placed": "📌", "placing": "📌", "buying": "⚡", "filled": "✅", "filled (partial)": "🟡"}
        rows, lvl_amt = [], []
        for lv, p in self.lvls():
            s_ = st.lv(lv)
            lvl_amt.append((lv, p, s_.get("alloc") or p * show_plan))
            b, a = s_["btc"], s_["alts"]
            skipped = s_.get("skipped", [])
            if b.startswith("filled") and a == "done":
                text = TXT["ss_done_swap"].format(coins="، ".join(skipped)) if skipped else TXT["ss_done"]
                if b == "filled (partial)":
                    text = TXT["ss_partial"] + "، " + text.replace("تم شراء BTC و", "")
            elif b.startswith("filled"):
                text = TXT["ss_alts_running"] if a == "in progress" else TXT["ss_alts_pending"]
                if b == "filled (partial)":
                    text = TXT["ss_partial"]
            elif b in ("placed", "placing"):
                text = TXT["ss_placed"]
            elif b == "buying":
                text = TXT["ss_buying"]
            else:
                text = TXT["ss_waiting"]
            rows.append(T("s_level", icon=icons.get(b, "⛔"), n=self.num(lv), price=money(self.px(lv)),
                          amount=money(s_.get("alloc") or p * show_plan), state=_ltr(html.escape(text, quote=False))))
            parts = self.level_parts(lv)
            if parts:
                lvl_details.append(T("s_lvl_detail", n=self.num(lv), parts=parts))
        levels_block = ["", B(T("levels_head")), "\n".join(rows)]
        held = [(c, f) for c, f in st.d["fills"].items() if f["qty"] > 0]
        details = [T("s_avg", coin=c, avg=pfmt(f["cost"] / f["qty"])) for c, f in held]
        if not held and spent < 0.5:                 # nothing bought yet: how each level's money is split
            details += [B(T("split_head"))]
            for lv, p, amt in lvl_amt:
                coins = " · ".join(f"{iso(c)} {money(amt * w)}" for c, w in [("BTC", BTC_W)] + ALTS)
                details.append(T("split_line", n=self.num(lv), pct=pct(100 * p, False), amount=money(amt), coins=coins))
        pf = self.pf_rows(got)                                   # live: OKX balances + OKX average cost
        if pf:
            rows = []
            tot_cost = tot_val = 0.0
            for coin, qty, cost, val, avg, px in pf:
                tot_cost += cost
                tot_val += val
                d_, p_ = dot_pct(100 * (val / cost - 1)) if cost else ("⚪", "0.0%")
                rows.append(T("s_coin", dot=d_, coin=coin, value=money(val), pct=p_, slots=self.coin_slots(coin)))
                rows.append(RLM + "        " + T("s_coin_avg", avg=pfmt(avg), price=pfmt(px)).lstrip(RLM))
            d_, p_ = dot_pct(100 * (tot_val / tot_cost - 1)) if tot_cost else ("⚪", "0.0%")
            # something bought -> the portfolio goes above the levels
            out += ["", B(T("s_pf_head", cost=money(tot_cost), value=money(tot_val), dot=d_, pct=p_,
                            pnl=f"{tot_val - tot_cost:+,.2f}$")), "\n".join(rows), I(T("s_slots_legend"))] + levels_block
        else:
            out += levels_block + ["", B(T("pf_empty"))]
        # USDT + warnings; every coin in the account goes to the details
        b = got.get("_bal", "err") if (got.get("_bal") is not None or not live) else "err"
        if b == "err":
            out += ["", T("bal_error")]
        elif b is None:
            out += ["", T("bal_paper")]
        else:
            free = frozen = 0.0
            for ccy, qty, usd_v, avail, frz in b["coins"]:
                if ccy == "USDT":
                    free, frozen = avail, frz
                elif usd_v >= 0.5:                        # dust left by sells is not listed
                    details.append(T("s_acct", coin=ccy, qty=qfmt(qty), amount=money(usd_v, 2)))
            warn = []
            have = free + frozen
            if spent + have + 0.5 < self.min_plan:
                need = self.min_plan - spent
                warn.append(T("bal_short", have=f"{have:,.0f}", need=f"{need:,.0f}", gap=f"{need - have:,.0f}"))
            elif spent + have > self.max_plan + 0.5:
                warn.append(T("bal_extra", amount=money(spent + have - self.max_plan)))
            out += ["", B(T("s_usdt", free=money(max(0.0, free - self.reserve())), frozen=money(frozen)))] + warn
            if self.reserve() > 0:
                out.append(B(T("reserve_line", amount=money(self.reserve(), 2))))
        if lvl_details:
            details += ["", B(T("s_lvl_head"))] + lvl_details
        if st.d.get("rounds"):
            details += ["", B(T("rounds_head"))]
            for r in st.d["rounds"][-5:]:
                name = "Plan B" + (f" ({money(r['start'])})" if r.get("start") else "") if r["plan"] == "B" else "Plan A"
                parts = f" {RLM}·{RLM} ".join(
                    RLM + T("round_lvl", n=x["n"], price=money(x["px"]), amount=money(x["amount"])).lstrip(RLM)
                    for x in r["levels"])
                details.append(T("round_line", pname=iso(name), time=r["time"], parts=parts))
        details += ["", T("rules", pct=pct(100 * self.max_pump, False)),
                    T("budget_rule", min=money(self.min_plan), max=money(self.max_plan))]
        out += ["", B(T("s_details")), quote(details, expandable=True), ""]
        if not live:
            out.append(I(T("mode_paper")))
        out += [I(x) for x in foot]
        if got.get("_fut") is not None:                  # futures balance right above the time line
            out += ["", self.fut_line(got["_fut"])]          # own bold block, set apart from the notes
        out.append(I(T("updated", time=cairo_dt().strftime("%d/%m %H:%M"))))
        return "\n".join(x for x in out if x is not None)

    def btc_line(self, btc):
        """Price line that stands out: bold, price in a code box, 24h change with a green/red dot."""
        p = money(btc)
        line = B(T("btc_now", price=p)).replace(iso(p), "<u>" + iso(p) + "</u>")   # bold + underlined price
        try:
            chg = 100 * self.ex.ticker("BTC-USDT")[2]
            line += "\n" + T("btc_24h", dot="🟢" if chg >= 0 else "🔴", pct=pct(chg))
        except Exception:
            pass
        return line

    def balance_lines(self):
        spent = self.st.d["spent"]
        try:
            b = self.ex.balances()
        except Exception:
            return [T("bal_error")]
        if b is None:
            return [T("bal_paper"), T("bal_paper_need", amount=f"{max(0.0, self.paper_cash - spent):,.0f}")]
        L = [T("bal_total", amount=money(b["total_usd"], 2))]
        usdt_free = usdt_frozen = 0.0
        for ccy, qty, usd_v, avail, frozen in b["coins"]:
            if ccy == "USDT":
                usdt_free, usdt_frozen = avail, frozen
                L.append(T("bal_usdt", qty=f"{qty:,.2f}", free=f"{avail:,.2f}", frozen=f"{frozen:,.2f}"))
            else:
                L.append(T("bal_coin", coin=ccy, qty=fmt(round(qty, 8)), amount=money(usd_v, 2)))
        if not b["coins"]:
            L.append(T("bal_empty"))
        have = usdt_free + usdt_frozen
        if spent + have + 0.5 < self.min_plan:
            need = self.min_plan - spent
            L.append(T("bal_short", have=f"{have:,.0f}", need=f"{need:,.0f}", gap=f"{need - have:,.0f}"))
        else:
            L.append(T("bal_ok", amount=money(min(self.max_plan, spent + have))))
            if spent + have > self.max_plan + 0.5:
                L.append(T("bal_extra", amount=money(spent + have - self.max_plan)))
        return L

    def watch_px(self, coin):
        """Last price of a watched coin, or None. OKX may spell the pair XANT-USDT or xANT-USDT: both are tried."""
        cache = self.__dict__.setdefault("_watch_inst", {})
        names = [cache[coin]] if coin in cache else [f"{coin}-USDT", f"{coin[0].lower()}{coin[1:]}-USDT"]
        for inst in names:
            try:
                px = float(self.ex.ticker(inst)[0])
            except Exception:
                continue
            if px > 0:
                cache[coin] = inst
                return px
        return None

    def watch_check(self, watch):
        """One alert when a watched coin is within 2% of a level, one when it reaches it; again after +5% above."""
        st = self.st
        for coin, levels in watch:
            px = self.watch_px(coin)
            if px is None:
                continue
            w = st.d.setdefault("watch", {}).setdefault(coin, {"near": [], "hit": []})
            w["px"] = px
            for i, lv in enumerate(levels):
                k = f"{lv:g}"
                if px >= lv * 1.05:                                  # well above again: may alert next time
                    w["near"] = [x for x in w["near"] if x != k]
                    w["hit"] = [x for x in w["hit"] if x != k]
                elif px <= lv and k not in w["hit"]:
                    w["hit"].append(k)
                    if k not in w["near"]:
                        w["near"].append(k)
                    nxt = levels[i + 1] if i + 1 < len(levels) else None
                    self.tg.send(T("watch_hit", coin=wname(coin), level=pfmt(lv) + "$", price=pfmt(px) + "$",
                                   next=T("watch_next", level=pfmt(nxt) + "$") if nxt else ""))
                elif lv < px <= lv * 1.02 and k not in w["near"]:
                    w["near"].append(k)
                    self.tg.send(T("watch_near", coin=wname(coin), level=pfmt(lv) + "$", price=pfmt(px) + "$",
                                   dist=pct((lv / px - 1) * 100)))
            st.save()

    def watch_msg(self):
        """The watch-only stocks as their own message, sent right after the summary (None = nothing watched)."""
        boxes = self.watch_lines(getattr(self, "watch_cfg", []), detail=True)
        if not boxes:
            return None
        return "\n".join([B(T("watch_msg_head")), I(T("watch_msg_sub")), ""] + boxes +
                         [I(T("updated", time=cairo_dt().strftime("%d/%m %H:%M")))])

    def send_watch(self):
        try:
            m = self.watch_msg()
        except Exception as e:                       # never let the watch block a summary
            log(f"watch message error: {e}")
            return
        if m:
            self.tg.send(m)

    def watch_lines(self, watch, detail=False):
        """Watch-only coins, always shown with a fresh price.
        panel (detail=False): one line each - name, price, dots for touched levels, nearest level below.
        summary (detail=True): one open box each - levels high to low, touched ✅, the price ▶️ in its place,
        the rest ⏳ with the distance, and how many were touched."""
        out = []
        for coin, levels in watch:
            name = WATCH_NAMES.get(coin, coin)
            px = self.watch_px(coin)
            if px is None:
                out.append(T("watch_line_na", coin=wname(coin)))
                continue
            above = [lv for lv in levels if lv >= px]           # the price is under these: touched
            below = [lv for lv in levels if lv < px]
            if not detail:
                dots = "●" * len(above) + "○" * len(below)
                out.append(T("watch_p_line", name=iso(name), price=pfmt(px) + "$", dots=dots,
                             near=T("watch_p_near", level=iso(pfmt(below[0])), dist=pct((below[0] / px - 1) * 100))
                             if below else T("watch_p_low")))
                continue
            box = [B(T("watch_b_head", name=iso(name), sym=iso(coin[0].lower() + coin[1:])))]
            box += [T("watch_b_hit", level=iso(pfmt(lv))) for lv in above]
            box.append(B(T("watch_b_now", price=iso(pfmt(px) + "$"))))
            box += [T("watch_b_wait", level=iso(pfmt(lv)), dist=pct((lv / px - 1) * 100)) for lv in below]
            box.append(T("watch_b_count", hit=len(above), total=len(levels)))
            out.append("<blockquote>" + "\n".join(box) + "</blockquote>")
        return out

    def once_alert(self, key, text):
        if self.st.d["alerts"].get(key) != text:
            self.st.d["alerts"][key] = text
            self.st.save()
            self.tg.send(text)

    # ---- BTC limits
    def btc_step(self, btc):
        st = self.st
        if not st.d["armed"] and btc <= self.arm_px():
            self.place_open(btc)
            return
        self.watch(btc)

    def catch_up(self, btc, open_lv, alloc, lot, mn):
        """Levels the price is already under when the orders are placed (money came late, or a resume).
        A buy limit far above the market is refused by OKX, so:
        - price still above the last level: every level above the price is bought now at market;
        - price under the last level too: only the nearest level is bought now, and the other levels
          go on a new ladder under the current price (same gaps, same weights).
        Returns a line for the 'orders placed' message ('' = nothing to catch up)."""
        st = self.st
        waiting = [lv for lv, _ in open_lv if st.lv(lv)["btc"] == "waiting"]
        passed = [lv for lv in waiting if btc < self.px(lv)]
        if not passed:
            return ""
        re_px = st.d.setdefault("re_px", {})
        if len(passed) == len(waiting):              # under the whole ladder
            now, below = [waiting[-1]], waiting[:-1]
            top = self.base_px(LEVELS[0][0])
            shape = [self.base_px(lv) / top for lv in self.keys()]
            for k, lv in enumerate(below, start=1):
                re_px[str(lv)] = round(btc * shape[k], 1)
        else:
            now, below = passed, []
        for lv in now:
            re_px[str(lv)] = round(btc, 1)               # shown / re-placed at today's price, never above it
        st.save()
        bought = []
        for lv in now:
            s = st.lv(lv)
            s["alloc"] = alloc[lv]
            if floor_to(alloc[lv] * BTC_W / btc, lot) < mn:
                s["btc"] = "skipped (size)"
                continue
            s["ib_tag"], s["ib_pin"] = f"C{st.d['arm_round']}L{lv}", True
            st.save()
            self.instant_buy(lv)
            if s["btc"].startswith("filled"):
                bought.append(str(self.num(lv)))
        if below:
            return T("catch_deep", levels=" و".join(bought) or "-",
                     prices=" · ".join(money(self.px(lv)) for lv in below))
        return T("catch_up", levels=" و".join(bought) or "-")

    def place_open(self, btc, forced=False):
        """Place resting BTC limits for every level not bought yet (Plan A: at 55k; Plan B: right away)."""
        st, ex = self.st, self.ex
        open_lv = [(lv, pct) for lv, pct in self.lvls() if st.lv(lv)["btc"] in ("waiting", "placed")]
        if st.d["armed"] or not open_lv:
            return
        if True:
            plan, alloc = self.plan_now()
            if plan - self.round_base() < self.min_plan:
                st.d["unfunded"] = True
                have = max(0.0, plan - st.d["spent"])
                self.once_alert("btc_min", card(T("min_head"), [
                    T("min_body", price=money(btc), arm=money(self.arm_px()), have=f"{have:,.0f}",
                      min=f"{self.min_plan:,.0f}"),
                    T("min_next", gap=f"{self.min_plan - (plan - self.round_base()):,.0f}")]))
                for lv, pct in open_lv:
                    if btc <= self.px(lv):
                        self.once_alert(f"miss{lv}", card(T("missed_head", level=self.lvname(lv)), [
                            T("missed_body"), T("missed_next", level=self.lvname(lv))]))
                return
            need = sum(alloc[lv] * BTC_W for lv, pct in open_lv if st.lv(lv)["btc"] == "waiting")
            if self.usdt_free() < need * 0.995:
                st.d["unfunded"] = True
                self.once_alert("btc_bal", card(T("nofund_head"), [
                    T("nofund_body", price=money(btc), arm=money(self.arm_px()), amount=f"{need:,.2f}"),
                    T("nofund_next")]))
                for lv, pct in open_lv:
                    if btc <= self.px(lv):
                        self.once_alert(f"miss{lv}", card(T("missed_head", level=self.lvname(lv)), [
                            T("missed_body"), T("missed_next", level=self.lvname(lv))]))
                return
            if st.d.pop("unfunded", False):
                self.tg.send(B(T("funded")))
            st.d["arm_round"] = next_id(st.d.get("arm_round"))
            lot, mn, tick, _ = ex.inst("BTC-USDT")
            placed = []
            caught = self.catch_up(btc, open_lv, alloc, lot, mn)
            for lv, pct in open_lv:
                s = st.lv(lv)
                if s["btc"] != "waiting":
                    continue
                s["alloc"] = alloc[lv]
                sz = floor_to(alloc[lv] * BTC_W / self.px(lv), lot)
                if sz < mn:
                    s["btc"], s["alts"] = "skipped (size)", s["alts"]
                    continue
                s["btc_id"] = f"B{lv}r{st.d['arm_round']}"
                s["btc"] = "placing"
                st.save()
                ex.place_limit("BTC-USDT", self.px(lv), sz, s["btc_id"])
                s["btc"] = "placed"
                st.save()
                placed.append(T("placed_line", level=self.lvname(lv), qty=fmt(sz), amount=money(sz * self.px(lv), 2)))
            st.d["armed"] = True
            st.d["plan"] = plan
            self._last_resize = time.time()
            st.save()
            msg = [T("placed_head") + ("" if ex.live else " (وضع تجريبي، دون أوامر حقيقية)")]
            reason = T("placed_plan", amount=money(plan)) if forced else \
                T("placed_reason", price=money(btc), arm=money(self.arm_px())) + "\n" + T("placed_plan", amount=money(plan))
            msg += [reason] + ([caught] if caught else []) + placed
            msg += [T("placed_cancel", disarm=money(self.disarm_px()))]
            if placed:
                self.tg.send(card(msg[0], [msg[1]] + [item(x) for x in msg[2:-1]] + [I(msg[-1])]))

    def watch(self, btc):
        st, ex = self.st, self.ex
        if not st.d["armed"]:
            return
        # check fills
        for lv, pct in self.lvls():
            s = st.lv(lv)
            if s["btc"] != "placed":
                continue
            state, q, avg = ex.limit_state("BTC-USDT", s["btc_id"], btc)
            part = q * avg if state == "partially_filled" else 0.0
            if abs(part - s.get("part_cost", 0.0)) > 0.01:      # for the outside-money check only
                s["part_cost"] = part
                st.save()
            if state != "partially_filled":
                s.pop("part_cost", None)
            if state == "filled":
                s["btc"], s["btc_qty"], s["btc_cost"] = "filled", q, q * avg
                st.add_fill("BTC", q, q * avg, self.num(lv), "limit")
                st.save()
                self.tg.send(card(T("filled_head", level=self.lvname(lv)), [
                    T("filled_body", qty=qfmt(q), price=money(avg, 1), amount=money(q * avg, 2)),
                    I(T("filled_next"))]))
            elif state in ("canceled", "missing", "mmp_canceled"):
                s["btc"] = "waiting"
                if q > 0:
                    s["btc"], s["btc_qty"], s["btc_cost"] = "filled (partial)", q, q * avg
                    st.add_fill("BTC", q, q * avg, self.num(lv), "limit")
                st.save()
                self.tg.send(card(T("gone_head", level=self.lvname(lv)), [T("gone_partial" if q > 0 else "gone_again")]))
        # more USDT arrived while orders are open -> bigger orders at the SAME prices
        if btc < self.disarm_px() and time.time() - self._last_resize >= self.resize_every:
            self._last_resize = time.time()
            self.resize()
        # disarm above the cancel price
        if btc >= self.disarm_px():
            bad = self.cancel_open()                    # each cancel confirmed by OKX
            if bad:                                     # stay armed, try again next minute
                self.once_alert("disarm_fail", T("disarm_failed", level=bad))
                return
            st.d["alerts"].pop("disarm_fail", None)
            self.tg.send(card(T("disarm_head", disarm=money(self.disarm_px()), price=money(btc)),
                              [T("disarm_body"), T("disarm_next", arm=money(self.arm_px()))]))

    def resize(self):
        st, ex = self.st, self.ex
        plan, alloc = self.plan_now()
        grow = [(lv, alloc[lv]) for lv in self.keys() if st.lv(lv)["btc"] == "placed" and lv in alloc
                and alloc[lv] > st.lv(lv).get("alloc", 0) * 1.05 and alloc[lv] - st.lv(lv).get("alloc", 0) >= 10]
        if not grow:
            return
        extra = sum((a - st.lv(lv).get("alloc", 0)) * BTC_W for lv, a in grow)
        if self.usdt_free() < extra * 0.995:
            return
        lot, mn, tick, _ = ex.inst("BTC-USDT")
        lines = []
        for lv, a in grow:
            s = st.lv(lv)
            if not self.cancel_level(lv):               # not confirmed -> never a second order on top
                continue
            if s["btc"] != "waiting":                   # it (partly) filled meanwhile: keep that, don't re-place
                continue
            sz = floor_to(a * BTC_W / self.px(lv), lot)
            s["resize_n"] = s.get("resize_n", 0) + 1
            s["btc_id"] = f"B{lv}r{st.d['arm_round']}u{s['resize_n']}"
            s["btc"], s["alloc"] = "placing", a
            st.save()
            ex.place_limit("BTC-USDT", self.px(lv), sz, s["btc_id"])
            s["btc"] = "placed"
            st.save()
            lines.append(item(T("placed_line", level=self.lvname(lv), qty=fmt(sz), amount=money(sz * self.px(lv), 2))))
        st.d["plan"] = plan
        st.save()
        if lines:
            self.tg.send(card(T("resized_head"), [T("resized_body", amount=money(plan))] + lines))

    # ---- alts for a filled level
    def buy_now(self, coin, usd, tag, resume=False):
        """IOC buys up to `usd`; returns (qty, cost)."""
        inst = f"{coin}-USDT"
        got_q, got_c = 0.0, 0.0
        for attempt in range(3):
            left = usd - got_c
            lot, mn, tick, _ = self.ex.inst(inst)
            _, ask, _ = self.ex.ticker(inst)
            px = floor_to(ask * (1 + self.slip), tick) or ask
            if self.ex.live:
                hi, _ = self.ex.price_limit(inst)          # OKX rejects buys above its price band
                if hi and hi * 0.999 < px:              # a little under the band: it moves while we send
                    px = floor_to(hi * 0.999, tick)
            sz = floor_to(left / px, lot)
            if sz < mn:
                break
            q, avg = self.ex.buy_ioc(inst, px, sz, f"{tag}{coin}{attempt}"[:32], resume)
            got_q += q
            got_c += q * avg
            if left - q * avg < max(1.0, usd * 0.02):
                break
        return got_q, got_c

    def ok_to_buy(self, coin):
        lot, mn, tick, live = self.ex.inst(f"{coin}-USDT")
        if not live:
            return False, _LATIN.sub(lambda m: iso(m.group(1)), TXT["why_halted"])
        _, _, chg = self.ex.ticker(f"{coin}-USDT")
        if chg > self.max_pump:
            return False, TXT["why_pump"].format(pct=iso(f"{100 * chg:+.0f}%"))
        return True, ""

    def alt_step(self, lv, pct, btc=None, retry=True):
        st = self.st
        s = st.lv(lv)
        k = s.get("alt_retry", 0)                         # tries so far for coins that got nothing
        if k and retry and s["alts"] == "waiting" and time.time() - s.get("alt_retry_t", 0) < 55:
            return                                        # next try a minute after the last one
        resuming = s["alts"] == "in progress"         # restart in the middle: same client ids -> OKX returns
        need, frac = self.alt_need(lv, pct)           # the orders already sent, nothing is bought twice
        if st.d["spent"] + need > self.max_plan * 1.001:
            s["alts"] = "skipped (budget)"
            st.save()
            self.tg.send(T("budget_alts", level=self.lvname(lv)))
            return
        ceiling = self.px(lv) * (1 + self.alt_tol)
        if btc is not None and btc > ceiling:
            self.once_alert(f"alt_far{lv}", card(T("altfar_head", level=self.lvname(lv)), [
                T("altfar_body", price=money(btc), ceiling=money(ceiling)),
                T("altfar_next", ceiling=money(ceiling))]))
            return
        if not resuming and self.usdt_free() < need * 0.995:
            self.once_alert(f"alt_bal{lv}", card(T("altfund_head"), [T("altfund_body", level=self.lvname(lv), amount=f"{need:,.2f}"),
                T("altfund_next", ceiling=money(ceiling))]))
            return
        if resuming:
            self.tg.send(T("alts_resume", level=self.lvname(lv)))
        s["alts"] = "in progress"
        st.save()
        report = [T("alts_head", level=self.lvname(lv)) + ("" if self.ex.live else " (تجريبي)"),
                  T("alts_amount", amount=money(need, 2))]
        done = s.setdefault("alt_done", {})                 # per coin: money already bought / sent to backup
        misses = []
        for coin, w in ALTS:
            usd = self.alloc_of(lv, pct) * w * frac - done.get(coin, 0.0)
            if usd < 0.5:
                continue
            if s.get("alt_cur") == coin:                  # was being bought when the bot stopped: finish it
                ok, why = True, ""
            else:
                ok, why = self.ok_to_buy(coin)
            if not ok:
                done[coin] = done.get(coin, 0.0) + usd
                s["bk_due"] = s.get("bk_due", 0.0) + usd
                s.setdefault("skipped", []).append(coin)
                st.save()
                report.append(T("alt_skipped", coin=coin, reason=why, amount=money(usd, 2)))
                continue
            s["alt_cur"] = coin
            st.save()
            tag = f"A{st.d.get('rid', 0)}L{self.num(lv)}" + (f"r{k}" if k else "")   # a new id for each retry
            q, c = self.buy_now(coin, usd, tag, resuming)
            st.add_fill(coin, q, c, self.num(lv), "alt")
            done[coin] = done.get(coin, 0.0) + c
            s.pop("alt_cur", None)
            st.save()                                     # fill + record in ONE save
            if c < usd * 0.5 and usd >= 1.0 and retry and k < 3:
                misses.append(coin)                       # nothing (or almost) filled: try again in a minute
                continue
            report.append(T("alt_bought", coin=coin, qty=qfmt(q), price=pfmt(c / q if q else 0),
                            amount=money(c, 2)))
            if c < usd * 0.97:
                report.append(T("alt_partial", amount=money(c, 2), wanted=money(usd, 2)))
        if misses:
            s["alt_retry"] = k + 1
            s["alt_retry_t"] = time.time()
            s["alts"] = "waiting"
            st.save()
            if len(report) > 2:
                self.tg.send(card(report[0], [report[1]] + [item(x, split=True) for x in report[2:]]))
            self.tg.send(T("alt_retry", coins=iso(", ".join(misses)), n=k + 1))
            return
        s.pop("alt_retry", None)
        s.pop("alt_retry_t", None)
        backup_usd = s.get("bk_due", 0.0)
        if backup_usd > 0.5 and not s.get("bk_parts"):
            eth_ok, _ = self.ok_to_buy("ETH")
            s["bk_parts"] = [["BTC", backup_usd * (1.0 if not eth_ok else BACKUP[0][1])]] + \
                ([["ETH", backup_usd * BACKUP[1][1]]] if eth_ok else [])
            s["bk_eth_ok"] = eth_ok
            st.save()
        if s.get("bk_parts"):
            eth_ok = s.get("bk_eth_ok", True)
            for part in s["bk_parts"]:
                coin, usd = part[0], part[1]
                if len(part) > 2:                         # already bought before a restart
                    continue
                q, c = self.buy_now(coin, usd, f"X{st.d.get('rid', 0)}L{self.num(lv)}", resuming)
                st.add_fill(coin, q, c, self.num(lv), "backup")
                part.append(c)
                st.save()
                report.append(T("backup_bought", coin=coin, qty=qfmt(q),
                                price=pfmt(c / q if q else 0), amount=money(c, 2)))
            if not eth_ok:
                report.append(T("backup_all_btc"))
        s["alts"] = "done"
        st.save()
        self.tg.send(card(report[0], [report[1]] + [item(x, split=True) for x in report[2:]]))
        try:
            self.tg.send(self.summary(btc, T("t_after_fill", level=self.lvname(lv))[1:]))
        except Exception as e:
            log(f"summary after fill failed: {e}")

    def near_check(self, btc):
        """One alert when BTC comes within 3% of the trigger; re-armed after it goes 5% above."""
        st = self.st
        if st.d["armed"] or btc > self.arm_px() * 1.05:
            if st.d.get("near_sent"):
                st.d["near_sent"] = False
                st.save()
            return
        if btc <= self.arm_px() * 1.03 and not st.d.get("near_sent"):
            st.d["near_sent"] = True
            st.save()
            lines = [T("near_body", price=money(btc), pct=pct(100 * (self.arm_px() / btc - 1)), arm=money(self.arm_px()))]
            if not self.ex.live:
                lines.append(T("near_paper"))
            else:
                try:
                    have = self.ex.usdt_total()
                    plan = min(self.max_plan, st.d["spent"] + have)
                    need = max(0.0, self.min_plan - st.d["spent"])
                    lines.append(T("near_ok", have=f"{have:,.0f}", need=money(plan)) if plan >= self.min_plan else
                                 T("near_short", have=f"{have:,.0f}", need=f"{need:,.0f}", gap=f"{need - have:,.0f}"))
                except Exception:
                    lines.append(T("bal_error"))
            self.tg.send(card(T("near_head"), lines))

    def target_check(self, btc, targets):
        st = self.st
        hit = st.d.setdefault("targets_hit", [])
        held = any(f["qty"] > 0 for f in st.d["fills"].values())
        for tgt in targets:
            if btc >= tgt and tgt not in hit and held:
                hit.append(tgt)
                st.save()
                self.tg.send(card(T("target_head", target=money(tgt)), [T("target_body")]))
                self.tg.send(self.summary(btc, T("target_head", target=money(tgt))[1:]))

    def fix_phantom_alts(self):
        """One time, for a state saved before order ids were unique per round: alt 'buys' that only re-read an
        older order with the same id (the coins are not in the account) are removed and bought for real."""
        st, ex = self.st, self.ex
        if "rid" in st.d:
            return
        bal = ex.balances()
        if bal is None:
            st.d["rid"] = st.d.get("rid", 0)
            st.save()
            return
        have = {c[0]: c[1] for c in bal["coins"]}
        alts = dict(ALTS)
        bad = {}                                          # coin -> (qty, cost) recorded but not in the account
        for coin, f in st.d["fills"].items():
            if coin in alts and f["qty"] > 0 and have.get(coin, 0.0) < f["qty"] * 0.5:
                bad[coin] = (f["qty"], f["cost"])
        if not bad:
            st.d["rid"] = 0
            st.save()
            return
        lvs = [lv for lv in self.any_keys() if st.lv(lv)["alts"] == "done"
               and any(c in st.lv(lv).get("alt_done", {}) for c in bad)]
        btc = ex.ticker("BTC-USDT")[0]
        fail = self.cancel_open()
        if fail:
            self.tg.send(T("fix_fail", level=fail))
            return
        for coin, (q, c) in bad.items():
            st.d["fills"].pop(coin, None)
            st.d["spent"] -= c
            st.d["cash_flow"] = st.d.get("cash_flow", 0.0) + c          # that money never left
            for lv in lvs:
                st.lv(lv).get("alt_done", {}).pop(coin, None)
        for lv in lvs:
            st.lv(lv)["alts"] = "waiting"
        st.d["rid"] = 1                                   # from now on: new, unique ids
        st.save()
        st.record({"side": "fix", "coins": sorted(bad), "usd": sum(c for _, c in bad.values())})
        names = ", ".join(self.lvname(lv) for lv in lvs) or "-"
        self.tg.send(card(T("fix_head", level=names), [
            T("fix_body", coins=iso(", ".join(sorted(bad))), amount=money(sum(c for _, c in bad.values()), 2)),
            T("fix_next")]))
        for lv, pct in self.lvls():
            if lv in lvs:
                self.alt_step(lv, pct, None if self.is_b() else btc)
        if self.is_b() or btc <= self.arm_px():
            self.place_open(ex.ticker("BTC-USDT")[0], forced=True)

    def pf_rows(self, got):
        """Portfolio lines [(coin, qty, cost, value, avg, price)]. Live: all from OKX - the real balance of every
        coin (USDT and dust under 0.50$ left out), its value, and OKX's own average cost. Paper or OKX not
        answering: the bot's records with the live prices."""
        fills = {c: f for c, f in self.st.d["fills"].items() if f["qty"] > 0}
        b = got.get("_bal")
        if self.ex.live and isinstance(b, dict) and b.get("coins") is not None:
            avg = b.get("avg", {})
            rows = []
            for ccy, qty, usd, _, _ in b["coins"]:
                if ccy == "USDT" or usd < 0.5 or qty <= 0:
                    continue
                px = (got.get(ccy) or (usd / qty,))[0]
                a = avg.get(ccy) or (fills[ccy]["cost"] / fills[ccy]["qty"] if ccy in fills else px)
                rows.append((ccy, qty, qty * a, qty * px, a, px))
            order = list(fills)
            rows.sort(key=lambda r: (order.index(r[0]) if r[0] in order else 99, -r[3]))
            return rows
        rows = []
        for c, f in fills.items():
            a = f["cost"] / f["qty"]
            px = (got.get(c) or (a,))[0]
            rows.append((c, f["qty"], f["cost"], f["qty"] * px, a, px))
        return rows

    def loop_secs(self, btc):
        """Seconds until the next check: 10 while BTC is within 0.5% of an open BTC order (a fill is noticed fast,
        so the alts follow within seconds), 60 otherwise. Back to 60 by itself once the price moves away."""
        st = self.st
        if st.d.get("paused") or not st.d.get("armed") or not btc:
            return 60
        near = any(st.lv(lv)["btc"] == "placed" and btc <= self.px(lv) * 1.005 for lv in self.keys())
        return 10 if near else 60

    def cash_check(self):
        """USDT on OKX vs what the bot's own trades explain. A gap seen twice in a row (one minute apart, so a limit
        that filled between two reads is not mistaken for it) = money moved from outside: tell + log it."""
        st = self.st
        if st.d.get("selling") or st.d.get("switching") or st.d.get("part_selling") or any(
                st.lv(lv).get("btc") in ("placing", "buying") or st.lv(lv).get("alts") == "in progress"
                for lv in self.any_keys()):
            return                                       # a buy is half-way: its fill is not recorded yet
        if st.d.get("paused") and (st.d.get("armed") or any(
                st.lv(lv).get("btc") in ("placing", "placed") or st.lv(lv).get("alts") in ("in progress", "buying")
                for lv in self.any_keys())):
            return                                       # paused with open orders: a fill is not recorded yet
        v = self.ex.usdt_total()
        if v is None:
            return
        ref, flow = st.d.get("cash_ref"), st.d.get("cash_flow", 0.0)
        if ref is None:
            st.d["cash_ref"], st.d["cash_flow"] = v, 0.0
            st.save()
            return
        exp = ref + flow - sum(st.lv(lv).get("part_cost", 0.0) for lv in self.any_keys()
                               if st.lv(lv).get("btc") == "placed")      # partly filled limits (USDT already gone)
        diff = v - exp
        if abs(diff) < 5:
            if flow or abs(v - ref) >= 0.01 or "cash_sus" in st.d:
                st.d["cash_ref"], st.d["cash_flow"] = v, 0.0
                st.d.pop("cash_sus", None)
                st.save()
            return
        sus = st.d.get("cash_sus")
        if sus is None or abs(sus - diff) > 1:
            st.d["cash_sus"] = diff                          # wait one more read before saying anything
            st.save()
            return
        st.record({"side": "cash", "usd": diff, "expected": exp, "now": v})
        if diff < 0 and self.reserve() > 0:              # a withdrawal takes the put-aside money first
            took = min(self.reserve(), -diff)
            st.d["reserve"] = self.reserve() - took
            self.tg.send(T("reserve_out", amount=money(took, 2), left=money(self.reserve(), 2)))
        st.d["cash_ref"], st.d["cash_flow"] = v, 0.0
        st.d.pop("cash_sus", None)
        st.save()
        self.tg.send(card(T("cash_head"), [T("cash_body", diff=f"{diff:+,.2f}$", exp=money(exp, 2), now=money(v, 2)),
                                           I(T("cash_why"))]))

    def history_text(self, groups=8):
        st = self.st
        rows = [r for r in st.ledger() if not r.get("void")]
        out = [B(RLM + TXT["h_title"])]
        dshort = lambda t: f"{t[8:10]}/{t[5:7]}" if len(t) >= 10 else t              # '2026-11-30 02:39' -> 30/11
        dtime = lambda t: f"{dshort(t)} {t[11:16]}" if len(t) >= 16 else dshort(t)
        # ---- capital: what went in vs what the account is worth now
        cap = st.d.get("cap") or {"base": CAP_BASE, "ts": CAP_TS}
        dep = cap["base"] + sum(r.get("usd", 0.0) for r in rows if r.get("side") == "cash" and r.get("ts", 0) > cap["ts"])
        try:
            usdt = self.ex.usdt_total()
            coins = sum(v for _, _, v in self.holdings())
        except Exception as e:
            log(f"history value failed: {e}")
            usdt = None
        if usdt is not None:
            val = usdt + coins
            p = val - dep
            pc = pct(100 * (val / dep - 1)) if dep else "0.0%"
            out += ["", B(RLM + TXT["h_cap"]),
                    B(T("h_cap_pnl" if p >= 0 else "h_cap_pnl_neg", pnl=f"{p:+,.2f}$", pct=pc)),
                    T("h_cap_in", amount=money(dep, 2)),
                    T("h_cap_val", amount=money(val, 2))]
            if coins >= 0.5:
                out.append(T("h_cap_coins", amount=money(coins, 2)))
        # ---- coins held now
        held = [(c, f) for c, f in st.d["fills"].items() if f["qty"] > 0]
        if held:
            out += ["", B(RLM + TXT["h_now"])]
            out += [T("h_coin", coin=c, cost=money(f["cost"], 2), avg=pfmt(f["cost"] / f["qty"])) for c, f in held]
        # ---- finished rounds, newest first
        ends = [h for h in st.d.get("history", []) if h.get("spent") or h.get("received")]
        if ends:
            out += ["", B(RLM + TXT["h_rounds"])]
            for h in reversed(ends[-6:]):
                sp, rc = h.get("spent", 0.0), h.get("received", 0.0)
                part = TXT["h_round_part"].format(pct=iso(f"{100 * h['partial']:.0f}%")) if h.get("partial") else ""
                out.append(T("h_round", dot="🟢" if rc >= sp else "🔴", pnl=f"{rc - sp:+,.2f}$",
                             pct=pct(100 * (rc / sp - 1)) if sp else "0.0%", date=dshort(h.get("ended", "")),
                             part=part))
            if len(ends) > 1:
                out.append(I(T("h_rounds_tot", pnl=f"{sum(h.get('received', 0) - h.get('spent', 0) for h in ends):+,.2f}$")))
        # ---- last operations, grouped (one line per buy / sell / transfer, newest first)
        grp = []
        for r in rows:
            sd = r.get("side")
            if sd not in ("buy", "sell", "cash", "plan"):
                continue
            key = (sd, r.get("t", "")[:16], r.get("level") if sd == "buy" else None)
            if grp and grp[-1]["key"] == key and sd in ("buy", "sell"):
                g = grp[-1]
            else:
                g = {"key": key, "side": sd, "t": r.get("t", ""), "usd": 0.0, "coins": [], "r": r}
                grp.append(g)
            g["usd"] += r.get("usd", 0.0) or 0.0
            if r.get("coin"):
                g["coins"].append(r["coin"])
        if grp:
            lines = []
            for g in reversed(grp[-groups:]):
                r, sd = g["r"], g["side"]
                if sd == "buy":
                    head = T("h_g_buy", n=r["level"], usd=money(g["usd"], 2)) if r.get("level") else \
                        T("h_g_buy_nolvl", usd=money(g["usd"], 2))
                elif sd == "sell":
                    head = T("h_g_sell", usd=money(g["usd"], 2))
                elif sd == "cash":
                    head = T("h_g_in" if g["usd"] >= 0 else "h_g_out", usd=f"{g['usd']:+,.2f}$")
                elif r.get("plan") == "B":
                    head = T("h_g_plan_b", start=money(r.get("start") or 0))
                else:
                    head = T("h_g_plan_a")
                cs = g["coins"]
                what = iso(cs[0]) if len(cs) == 1 else (TXT["h_n_coins"].format(n=iso(str(len(cs)))) if cs else "")
                sub = T("h_g_sub", date=dtime(g["t"]), coins=what) if cs else \
                    T("h_g_sub_t", date=dtime(g["t"]))
                lines += [head, RLM + "      " + I(sub)]
            out += ["", B(RLM + TXT["h_last"]), quote(lines, expandable=True), I(T("h_more"))]
        if not held and not ends and not grp:
            out += ["", T("h_empty")]
        return "\n".join(out)

    def history_csv(self):
        import csv, io
        buf = io.StringIO()
        w = csv.writer(buf)
        cols = ["t", "side", "plan", "level", "kind", "coin", "qty", "price", "usd", "spent", "received", "pnl",
                "start", "expected", "now", "coins", "void"]
        money_cols = {"usd", "spent", "received", "pnl", "start", "expected", "now"}

        def cell(c, v):
            if v is None or v == "":
                return ""
            if isinstance(v, list):
                return " ".join(map(str, v))
            if not isinstance(v, float):
                return v
            if c in money_cols:
                return f"{v:.2f}"
            if c == "qty":
                return f"{v:.8f}".rstrip("0").rstrip(".")
            return f"{v:.4f}".rstrip("0").rstrip(".") if v >= 1 else pfmt(v)   # plain digits, never 3.41e-06
        w.writerow(cols)
        for r in self.st.ledger():
            w.writerow([cell(c, r.get(c, "")) for c in cols])
        return ("\ufeff" + buf.getvalue()).encode("utf-8")      # BOM: Excel opens Arabic/UTF-8 correctly

    def tick(self, btc):
        if self.st.d.pop("part_selling", None):
            self.st.save()
            self.tg.send(T("part_broken"))
        if self.st.d.pop("selling", None):
            self.st.d["paused"] = True
            self.st.save()
            self.tg.send(T("sell_broken"))
        if self.st.d.pop("switching", None):
            self.st.save()
            self.tg.send(T("switch_broken"))
        for lv in self.any_keys():
            s_ = self.st.lv(lv)
            if s_["btc"] == "placing" and s_.get("btc_id"):  # restart while sending a limit: ask OKX what happened
                state, _, _ = self.ex.limit_state("BTC-USDT", s_["btc_id"], None)
                s_["btc"] = "waiting" if state == "missing" else "placed"
                self.st.save()
        for lv in self.any_keys():
            if self.st.lv(lv)["btc"] == "buying":           # restart during the Plan B instant buy: same client ids,
                self.instant_buy(lv)                       # so OKX returns the order already sent - no double buy
        if self.st.d.get("paused"):
            return
        self.btc_step(btc)
        for lv, pct in self.lvls():
            s = self.st.lv(lv)
            if s["btc"].startswith("filled") and s["alts"] in ("waiting", "in progress"):
                self.alt_step(lv, pct, btc)
                if self.st.d.get("paused"):
                    return


def main():
    load_env()
    live = os.environ.get("LADDER_LIVE", "false").lower() == "true"
    g = lambda k, d: float(os.environ.get(k, d))
    test = "--test" in sys.argv
    if test:
        # rehearsal: PAPER only, levels just under today's price so the whole flow runs within hours/days
        live = False
        ex0 = OKX(False)
        p = ex0.ticker("BTC-USDT")[0]
        step = float(os.environ.get("LADDER_TEST_STEP", "0.004"))
        LEVELS[:] = [(round(p * (1 - step * (k + 1)), 1), pct) for k, (_, pct) in enumerate(LEVELS)]
        arm, disarm = p * 1.001, p * 1.03
        state_name = "ladder_state_test.json"
        if os.path.exists(os.path.join(HERE, state_name)):
            os.remove(os.path.join(HERE, state_name))
    else:
        arm, disarm = g("LADDER_ARM", 55000), g("LADDER_DISARM", 65000)
        state_name = "ladder_state.json" if live else "ladder_state_paper.json"
    redis_url = os.environ.get("LADDER_REDIS_URL") or os.environ.get("REDIS_URL", "")
    st = State(os.path.join(HERE, os.environ.get("LADDER_STATE", state_name) if not test else state_name),
               "" if test else redis_url)
    log(f"state saved in {'Redis ' + st.key if st.r is not None else st.path}")
    ex, tg = OKX(live), TG()
    tg.paused_fn = lambda: bool(st.d.get("paused"))   # every message starts with the buying status
    acct = ""
    key_ok = True
    key_err = ""
    if live:
        try:
            acct = ex.check_account(os.environ.get("LADDER_SUBACCOUNT", "spoot"))
            log("account check OK: " + acct)
        except KeyProblem as e:
            key_ok, key_err = False, str(e)
            log(f"API key refused: {e}")
        except SystemExit as e:                      # main-account key or withdraw permission: refuse, but say why
            log(str(e))
            tg.send(card(T("refused_head"), [T("refused_body", reason=str(e)[:200])]))
            while True:
                time.sleep(3600)
    bot = Bot(ex, st, tg, g("LADDER_PAPER_BALANCE", g("LADDER_BUDGET", 2590)), arm, disarm,
              g("LADDER_MAX_PUMP", 0.10), g("LADDER_MAX_SLIPPAGE", 0.005),
              min_plan=g("LADDER_MIN_BUDGET", 500), max_plan=g("LADDER_MAX_BUDGET", 7000),
              a_prices=None if test else a_prices(), a_w=None if test else a_weights())
    bot.base_budget = g("LADDER_BASE_BUDGET", 2600)
    bot.watch_cfg = [] if test else watch_list()
    tg.plan_fn = bot.plan_line                        # 2nd line of every message: base budget vs plan now
    tg.label_fn = bot.label                           # active plan in the status line
    tg.price_fn = bot.price_line                      # BTC price = first line of every message
    tg.set_menu()
    if "--status" in sys.argv:
        print(bot.summary(ex.ticker("BTC-USDT")[0]))
        return
    mode = "TEST REHEARSAL (paper, fake levels " + ", ".join(f"{lv:,.0f}" for lv, _ in LEVELS) + ")" if test \
        else ("LIVE" if live else "PAPER - no real orders")
    foot = [RLM + TXT["t_start"] + (" (تجربة بمستويات افتراضية)" if test else "")]
    if acct:
        log("OKX " + os.environ.get("LADDER_SUBACCOUNT", "spoot") + ": " + acct)
        foot = [T("t_start_ok", account=os.environ.get("LADDER_SUBACCOUNT", "spoot"))]
    bot.fut_setup()                                   # optional: read-only key of the main (futures) account -
                                                      # before the start summary, so it shows the futures line too
    tg.send(bot.summary(ex.ticker("BTC-USDT")[0], foot=foot))
    bot.send_watch()                                  # watched stocks: their own message, right after
    # was the bot down? (last heartbeat saved in the state)
    now_ts = time.time()
    last_alive = st.d.get("alive")
    if last_alive and now_ts - last_alive > 1800:                       # down more than 30 min
        since = cairo_dt(last_alive).strftime("%Y-%m-%d %H:%M")
        until = cairo_dt().strftime("%Y-%m-%d %H:%M")
        tg.send(card(T("down_head"), [T("down_body", since=since, until=until,
                                         minutes=f"{(now_ts - last_alive) / 60:,.0f}"), T("down_next")]))
    st.d["alive"] = now_ts
    st.save()

    def key_alert(err):
        tg.send(card(T("key_head"), [T("key_body", reason=err[:120]), T("key_next")]))

    if not key_ok:
        key_alert(key_err)
    if not st.d.get("void_0018"):                  # false "-103.55" alert from the two-step deploy of 30 Nov
        st.ledger_mark(lambda r: r.get("side") == "cash" and r.get("t", "").startswith("2026-11-30 00:1")
                       and -104.0 < r.get("usd", 0) < -103.0, void=True)
        st.d["void_0018"] = True
        st.save()
    if key_ok:
        try:
            bot.fix_phantom_alts()
        except Exception as e:
            log(f"phantom fix failed: {e}")
            tg.send(T("error", error=str(e)[:200]))
    targets = [float(x) for x in os.environ.get("LADDER_TARGETS", "80000,100000,115000").split(",") if x.strip()]
    heartbeat_url = os.environ.get("LADDER_HEARTBEAT_URL", "").strip()
    last_key_check = last_beat = 0.0
    # scheduled summaries, Cairo time; what was already sent is kept in the state (survives restarts)
    SCHEDULE = [(8, "morning", TXT["t_morning"]), (20, "evening", TXT["t_evening"])]
    sent = st.d.setdefault("summaries_sent", {})
    t0 = cairo_dt()
    for hour, key, _ in SCHEDULE:            # don't fire a summary for a slot that already passed before start
        if t0.hour >= hour:
            sent.setdefault(key, t0.strftime("%Y-%m-%d"))
    sell_ask = {}                                      # two-step sell confirmation: stage -> time
    part_ask = {}                                      # same for a partial sell (+ the chosen fraction)
    asked = {}                                         # when a confirmation was shown (they expire after 5 min)

    def fresh_ok(key):
        ok = time.time() - asked.pop(key, 0) <= 300
        if not ok:
            tg.send(T("confirm_expired"))
        return ok
    panel = {"id": st.d.get("panel_id")}                # the control panel message (edited in place)

    def refresh_panel():
        if panel["id"]:
            text, buttons = bot.panel()
            if not tg.edit(panel["id"], text, buttons):
                panel["id"] = None

    def handle_commands(wait=0):
        cmds = tg.commands(wait)
        for cmd in cmds:
            if cmd in ("/panel", "/panel_refresh"):
                text, buttons = bot.panel()
                old = panel["id"]
                panel["id"] = tg.send(text, inline=buttons, raw=True)   # new one first (you see it sooner)
                tg.delete(old)                              # one panel only: then the old one goes
                st.d["panel_id"] = panel["id"]
                st.save()
                continue
            if cmd == "/stop":
                if st.d.get("paused"):
                    tg.send(T("already_off"))
                else:                                   # ask first: a stray tap must not pause the plan
                    asked["stop"] = time.time()
                    tg.send(card(T("stop_confirm"), [T("stop_confirm_note")]),
                            inline=[[(TXT["yes_stop"], "stop_yes"), (TXT["cancel"], "stop_no")]])
            elif cmd == "cb:stop_yes":
                if not fresh_ok("stop"):
                    continue
                if not st.d.get("paused"):
                    st.d["paused"] = True; st.save()
                tg.send(card(T("stopped"), [T("stopped_note")]))
            elif cmd == "cb:stop_no":
                tg.send(T("stop_cancelled") if not st.d.get("paused") else T("already_off"))
            elif cmd == "/resume":
                if st.d.get("paused"):
                    st.d["paused"] = False; st.save()
                    tg.send(B(T("resumed")))
                else:
                    tg.send(T("already_on"))
            elif cmd == "/mode":
                tg.send(T("paused") if st.d.get("paused") else T("already_on"))
            elif cmd == "/help":
                tg.send(T("help"))
            elif cmd == "/futweek":
                bot.fut_week_report()
            elif cmd == "/history":
                tg.send(bot.history_text(), inline=[[(TXT["h_csv_btn"], "h_csv")]])
            elif cmd == "cb:h_csv":
                if not tg.send_document(f"spot_ladder_{cairo_dt().strftime('%Y%m%d_%H%M')}.csv", bot.history_csv(),
                                        T("h_csv_cap", time=cairo_dt().strftime("%Y-%m-%d %H:%M"))):
                    tg.send(T("h_csv_fail"))
            elif cmd in ("/status", "/start"):
                tg.send(bot.summary(ex.ticker("BTC-USDT")[0]))
                bot.send_watch()
            elif cmd == "/planb" and bot.is_b():           # Plan B again: a new ladder from the current price
                p_now = ex.ticker("BTC-USDT")[0]
                old = st.d["b_start"]
                n, l1 = bot.b_restarts_month()
                lines = [T("br_note", old=money(old), price=money(p_now), cash=money(bot.cash_total() + bot.reserve())),
                         T("br_stats", n=n, amount=money(l1))]
                d = 100 * (p_now / old - 1)
                if d > 0.05:
                    lines.append(B(T("br_higher", pct=f"{d:.1f}%")))
                elif d < -0.05:
                    lines.append(T("br_lower", pct=f"{-d:.1f}%"))
                if st.d.get("paused"):
                    lines.append(T("b_confirm_paused"))
                asked["b"] = time.time()
                asked["b_restart"] = True
                tg.send(card(T("br_confirm"), lines), inline=[[(TXT["yes_br"], "b_yes"), (TXT["cancel"], "b_no")]])
            elif cmd == "/planb":
                p_now = ex.ticker("BTC-USDT")[0]
                asked.pop("b_restart", None)
                base, rest = LEVELS[0][0], list(LEVELS)
                lines = [T("b_confirm_note", price=money(p_now), cash=money(bot.cash_total() + bot.reserve())),
                         T("b_confirm_avg", avg_b=money(bot.avg_px([(p_now * lv / base, w) for lv, w in rest])),
                           avg_a=money(bot.avg_px([(bot.a_px(lv), w) for lv, w in bot.a_levels()])))]
                if st.d.get("paused"):
                    lines.append(T("b_confirm_paused"))
                asked["b"] = time.time()
                tg.send(card(T("b_confirm"), lines), inline=[[(TXT["yes_b"], "b_yes"), (TXT["cancel"], "b_no")]])
            elif cmd == "cb:b_yes":
                if not fresh_ok("b"):
                    continue
                bot.switch_to_b(ex.ticker("BTC-USDT")[0], restart=bool(asked.pop("b_restart", None)) and bot.is_b())
            elif cmd == "/plana":
                if not bot.is_b():
                    tg.send(T("a_already"))
                    continue
                asked["a"] = time.time()
                tg.send(card(T("a_confirm"), [T("a_confirm_note", arm=money(bot.a_arm()),
                    levels=" · ".join(f"{money(bot.a_px(lv))} ({w * 100:.0f}%)" for lv, w in bot.a_levels()), cash=money(bot.cash_total() + bot.reserve()))]),
                        inline=[[(TXT["yes_a"], "a_yes"), (TXT["cancel"], "a_no")]])
            elif cmd == "cb:a_yes":
                if not fresh_ok("a"):
                    continue
                bot.switch_to_a()
            elif cmd == "/halt":
                asked["halt"] = time.time()
                tg.send(card(T("halt_confirm"), [T("halt_note")]),
                        inline=[[(TXT["yes_halt"], "halt_yes"), (TXT["cancel"], "halt_no")]])
            elif cmd == "cb:halt_yes":
                if not fresh_ok("halt"):
                    continue
                bot.halt()
            elif cmd == "cb:halt_no":
                tg.send(T("plan_cancelled", pname=iso("Plan B" if bot.is_b() else "Plan A")))
            elif cmd == "/sellall":
                preview = bot.sell_preview()
                if not preview:
                    tg.send(T("sell_none"))
                    continue
                sell_ask.clear()
                sell_ask["one"] = time.time()
                tg.send(preview, inline=[[(TXT["sell_next"], "sell_1"), (TXT["cancel"], "sell_no")]])
            elif cmd == "cb:sell_1":
                if time.time() - sell_ask.get("one", 0) > 300:
                    sell_ask.clear()
                    tg.send(T("sell_expired"))
                    continue
                sell_ask["two"] = time.time()
                tg.send(card(T("sell_final"), [I(T("sell_final_note"))]),
                        inline=[[(TXT["sell_go"], "sell_go"), (TXT["cancel"], "sell_no")]])
            elif cmd == "cb:sell_go":
                ok = time.time() - sell_ask.get("two", 0) <= 60
                sell_ask.clear()
                if not ok:
                    tg.send(T("sell_expired"))
                    continue
                bot.sell_all()
            elif cmd == "/sellpart":
                if not bot.holdings():
                    tg.send(T("sell_none"))
                    continue
                part_ask.clear()
                tg.send(card(T("part_head"), [T("part_pick")]),
                        inline=[[("25%", "part_25"), ("50%", "part_50"), ("75%", "part_75")], [(TXT["cancel"], "part_no")]])
            elif cmd in ("cb:part_25", "cb:part_50", "cb:part_75"):
                frac = int(cmd.split("_")[1]) / 100
                preview = bot.part_preview(frac)
                if not preview:
                    tg.send(T("sell_none"))
                    continue
                part_ask.clear()
                part_ask.update(one=time.time(), frac=frac)
                tg.send(preview, inline=[[(TXT["sell_next"], "part_1"), (TXT["cancel"], "part_no")]])
            elif cmd == "cb:part_1":
                if time.time() - part_ask.get("one", 0) > 300:
                    part_ask.clear()
                    tg.send(T("sell_expired"))
                    continue
                part_ask["two"] = time.time()
                tg.send(card(T("part_final", pct=f"{100 * part_ask['frac']:.0f}%"), [I(T("sell_final_note"))]),
                        inline=[[(TXT["part_go"], "part_go"), (TXT["cancel"], "part_no")]])
            elif cmd == "cb:part_go":
                ok = time.time() - part_ask.get("two", 0) <= 60
                frac = part_ask.get("frac")
                part_ask.clear()
                if not ok or not frac:
                    tg.send(T("sell_expired"))
                    continue
                bot.sell_part(frac)
            elif cmd == "cb:part_no":
                part_ask.clear()
                tg.send(T("sell_cancelled"))
            elif cmd == "cb:sell_no":
                sell_ask.clear()
                tg.send(T("sell_cancelled"))
            elif cmd in ("cb:b_no", "cb:a_no"):
                tg.send(T("plan_cancelled", pname=iso("Plan B" if bot.is_b() else "Plan A")))
        if any(c not in ("/panel", "/panel_refresh") for c in cmds):
            try:
                refresh_panel()                             # the panel shows the new state right away
            except Exception as e:
                log(f"panel refresh failed: {e}")

    while True:
        try:
            handle_commands()
            btc = ex.ticker("BTC-USDT")[0]
            nowt = time.time()
            if nowt - st.d.get("alive", 0) >= 600:                      # heartbeat: one small write per 10 min
                st.d["alive"] = nowt
                st.save()
            if live and (not key_ok or nowt - last_key_check > 1800):    # key check every 30 min
                last_key_check = nowt
                try:
                    ex.usdt()
                    if not key_ok:
                        key_ok = True
                        tg.send(B(T("key_back")))
                except KeyProblem as e:
                    if key_ok:
                        key_ok = False
                        key_alert(str(e))
            if heartbeat_url and nowt - last_beat > 300:                 # external "bot is alive" ping
                last_beat = nowt
                try:
                    urllib.request.urlopen(heartbeat_url, timeout=10).read()
                except Exception as e:
                    log(f"heartbeat failed: {e}")
            if key_ok:
                bot.near_check(btc)
                bot.tick(btc)
                bot.cash_check()
                bot.target_check(btc, targets)
                try:
                    bot.watch_check(bot.watch_cfg)
                except Exception as e:
                    log(f"watch error: {e}")

            t = cairo_dt()
            day = t.strftime("%Y-%m-%d")
            for hour, key, title in SCHEDULE:
                if t.hour >= hour and sent.get(key) != day:
                    text = bot.summary(btc, title)       # may fail (OKX): then it is tried again next minute
                    sent[key] = day
                    st.save()
                    tg.send(text)
                    bot.send_watch()                     # watched stocks, right after the summary
                    bot.fut_reminder()                   # separate message, morning and evening only
            if t.weekday() == 4 and t.hour >= 20 and st.d.get("fut_week_sent") != day and getattr(bot, "fut", None):
                st.d["fut_week_sent"] = day              # Friday, with the evening summary: weekly futures report
                st.save()
                bot.fut_week_report()
        except KeyProblem as e:
            log(f"API key refused: {e}")
            if key_ok:
                key_ok = False
                key_alert(str(e))
        except Exception as e:
            log(f"error: {e}")
            bot.once_alert("last_err", T("error", error=str(e)[:200]))
        try:
            step = bot.loop_secs(btc)                # 10 s while BTC is within 0.5% of an open order, else 60 s
        except Exception:
            step = 60
        end = time.time() + step            # meanwhile wait for messages (answered at once)
        while time.time() < end:
            try:
                handle_commands(wait=min(25, max(1, end - time.time())))
            except KeyProblem as e:
                log(f"API key refused (command): {e}")
                key_alert(str(e))
                time.sleep(2)
            except Exception as e:
                log(f"command error: {e}")
                bot.once_alert("cmd_err", T("error", error=str(e)[:200]))    # you hear about it, not only the log
                time.sleep(2)


# --------------------------------------------------------------------------- self test
def selftest():
    import tempfile
    LOG_FILE[0] = None

    class Fake(OKX):
        def __init__(self):
            super().__init__(False)
            self.px = {"BTC": 62000.0, "ETH": 2000, "SOL": 60.0, "LINK": 12, "NEAR": 2.5, "PEPE": 0.000008}
            self.chg = {}
            self.dead = set()
            self.iocs = []

        def bid(self, inst):
            return self.px[inst[:-5]] * 0.9995

        def ticker(self, inst):
            c = inst[:-5]
            p = self.px[c]
            return p, p * 1.0005, self.chg.get(c, 0.0)

        def inst(self, inst):
            c = inst[:-5]
            base = {"BTC": (1e-8, 1e-5, 0.1), "PEPE": (1, 100000, 1e-9)}.get(c, (1e-6, 1e-4, 1e-4))
            return base + (c not in self.dead,)

        def buy_ioc(self, inst, px, sz, cl, resume=False):
            self.iocs.append(cl)
            return sz, px

        bal = float("inf")
        st_ref = None                            # set -> balance goes down as the bot spends

        def usdt(self):
            return self.bal - (self.st_ref.d["spent"] if self.st_ref else 0)

        def usdt_total(self):
            return None if self.bal == float("inf") else self.usdt()

    d = tempfile.mkdtemp()
    tg = TG(); tg.tok = ""
    ex = Fake()
    st = State(os.path.join(d, "s.json"))
    bot = Bot(ex, st, tg)

    def go(p):
        ex.px["BTC"] = p
        bot.tick(p)

    go(62000); assert not st.d["armed"]
    go(55000); assert st.d["armed"] and all(st.lv(lv)["btc"] == "placed" for lv, _ in LEVELS)
    ex.chg["SOL"] = 0.15                         # SOL pumping -> backup
    go(52900)                                    # wick through 53k
    assert st.lv(53400)["btc"] == "filled" and st.lv(53400)["alts"] == "done"
    assert st.lv(52600)["btc"] == "placed"
    assert "SOL" not in st.d["fills"], "SOL must be skipped"
    eth_after_53 = st.d["fills"]["ETH"]["cost"]
    assert abs(eth_after_53 - (259 * 0.20 + 259 * 0.20 * 0.40)) < 1.5, eth_after_53
    go(66000)                                    # bounce above 65k -> cancel
    assert not st.d["armed"] and st.lv(52600)["btc"] == "waiting"
    ex.chg["SOL"] = 0.0
    ex.chg["ETH"] = 0.12; ex.dead.add("NEAR")    # ETH pumping + NEAR halted -> all backup to BTC
    go(54000); assert st.d["armed"]
    go(51900)
    assert st.lv(52600)["alts"] == "done" and st.lv(51000)["btc"] == "placed"
    ex.chg = {}; ex.dead = set()
    go(48000)
    assert all(st.lv(lv)["btc"] == "filled" and st.lv(lv)["alts"] == "done" for lv, _ in LEVELS), st.d["levels"]
    assert st.d["spent"] <= 2590 * 1.001 and st.d["spent"] > 2590 * 0.97, st.d["spent"]
    ids = ex.iocs
    assert len(ids) == len(set(ids)), "duplicate client ids"
    # restart safety: interrupted alt step pauses
    # restart in the middle of an alt purchase: it resumes, nothing is bought twice, no endless pause
    n_ioc, spent0 = len(ex.iocs), st.d["spent"]
    st.lv(53400)["alts"] = "in progress"
    bot.alt_step(53400, 0.10)
    assert st.lv(53400)["alts"] == "done" and len(ex.iocs) == n_ioc and abs(st.d["spent"] - spent0) < 0.01
    assert not st.d["paused"]
    # crash right while buying SOL (order sent, not recorded): resume re-reads the SAME order id
    sR = State(os.path.join(d, "sR.json")); eR = Fake(); bR = Bot(eR, sR, tg)
    lvR = sR.lv(52600); lvR.update(btc="filled", btc_qty=0.0015, btc_cost=78.0, alts="in progress", alloc=260.0,
                                   alt_done={"ETH": 52.0}, alt_cur="SOL")
    bR.alt_step(52600, 0.15)
    ids = [i for i in eR.iocs if "SOL" in i]
    assert ids and ids[0] == "A0L2SOL0", ids       # same client id as the lost order -> OKX dedups it
    assert "ETH" not in sR.d["fills"], "ETH already bought before the crash must not be bought again"
    assert lvR["alts"] == "done" and "alt_cur" not in lvR
    st.d["paused"] = True
    # status line + keyboard follow the mode
    tg.paused_fn = lambda: bool(st.d.get("paused"))
    assert "متوقف" in tg.status_line() and keyboard(True)["keyboard"][0][1]["text"] == BTN_OFF_NOW
    st.d["paused"] = False
    assert "مفعّل" in tg.status_line() and keyboard(False)["keyboard"][0][2]["text"] == BTN_ON_NOW
    assert [c for c, _ in TG.MENU] == ["panel", "history", "help"]
    assert pfmt(0.0000033439) == "0.000003344" and pfmt(59259.2) == "59,259" and pfmt(9.026) == "9.026"
    assert heavy("59,442$") == "𝟱𝟵,𝟰𝟰𝟮$"
    assert dot_pct(-0.01) == ("⚪", "0.0%") and dot_pct(1.26)[1] == "+1.3%"
    assert len(keyboard(False)["keyboard"]) == 2 and len(keyboard(False)["keyboard"][0]) == 3
    assert keyboard(False)["keyboard"][1][0]["text"] == BTN_PLAN_B and keyboard(False, "B")["keyboard"][1][0]["text"] == BTN_PLAN_A
    assert BUTTONS[BTN_ON_NOW] == "/mode" and BUTTONS["⏸ إيقاف الشراء"] == "/stop"
    st.d["paused"] = True
    # budget cap
    st2 = State(os.path.join(d, "s2.json")); st2.d["spent"] = 3800
    b2 = Bot(ex, st2, tg)
    s = st2.lv(49200); s["btc"] = "filled"
    b2.alt_step(49200, 0.30)
    assert st2.lv(49200)["alts"].startswith("skipped"), "budget cap"
    # ---- no money scenarios
    sent = []
    tg3 = TG(); tg3.tok = ""; tg3.send = lambda t: sent.append(t)
    ex3 = Fake(); ex3.bal = 0.0
    st3 = State(os.path.join(d, "s3.json")); b3 = Bot(ex3, st3, tg3)
    def go3(p):
        ex3.px["BTC"] = p; b3.tick(p)
    go3(52800)                                     # under 53k, no USDT
    assert not st3.d["armed"] and any("دون تنفيذ الشراء" in t and "53,400" in t for t in sent), sent
    go3(56500); ex3.bal = 5000.0; go3(56500)        # bounced, money added -> must NOT place/buy
    assert not st3.d["armed"] and "BTC" not in st3.d["fills"], "bought after bounce!"
    go3(54500)                                     # back under 55k -> limits at level prices only
    assert st3.d["armed"] and "BTC" not in st3.d["fills"], "54.5k must not fill a 53k limit"
    ex3.bal = 0.0; go3(52950)                      # 53k fills, but no USDT for alts
    assert st3.lv(53400)["btc"] == "filled" and st3.lv(53400)["alts"] == "waiting"
    assert any("لا يكفي لشراء العملات البديلة" in t for t in sent)
    go3(54500); ex3.bal = 5000.0; go3(54500)       # bounced above 53k+2%, money added -> no alt buy
    assert st3.lv(53400)["alts"] == "waiting" and "SOL" not in st3.d["fills"], "alts bought at higher price!"
    assert any("ينتظر البوت عودة" in t for t in sent)
    go3(53800)                                     # back within +2% -> alts bought
    assert st3.lv(53400)["alts"] == "done" and "SOL" in st3.d["fills"]
    # ---- plan size follows the balance (min 500, max 4000)
    def fresh(name, bal):
        e = Fake(); e.bal = bal
        s_ = State(os.path.join(d, name)); e.st_ref = s_
        out = []
        t_ = TG(); t_.tok = ""; t_.send = lambda t: out.append(t)
        b_ = Bot(e, s_, t_); b_.resize_every = 0
        return e, s_, b_, out
    e4, s4, b4, out4 = fresh("s4.json", 300.0)
    e4.px["BTC"] = 54000; b4.tick(54000)
    assert not s4.d["armed"] and any("الحد الأدنى" in t for t in out4), "below 500 must not arm"
    e4.bal = 1000.0; b4.tick(54000)
    assert s4.d["armed"] and abs(s4.d["plan"] - 1000) < 1 and abs(s4.lv(53400)["alloc"] - 100) < 0.5
    e4.px["BTC"] = 53300; b4.tick(53300)            # level 1 fills, alts bought from its 100
    assert s4.lv(53400)["alts"] == "done" and 95 < s4.d["spent"] < 101, s4.d["spent"]
    old_id = s4.lv(52600)["btc_id"]
    e4.bal = 3000.0 + s4.d["spent"] - 100           # he adds 2,000 (cash now ~2,900)
    b4.tick(53300)
    a2 = s4.lv(52600)["alloc"]                      # 2,900 * 15/90 = 483 (way 1: all the cash, remaining levels)
    assert abs(a2 - 2900 * 0.15 / 0.90) < 2 and s4.lv(52600)["btc_id"] != old_id, (a2, s4.lv(52600))
    assert e4.paper_limits[s4.lv(52600)["btc_id"]][1] == 52600, "resize must keep the price"
    assert e4.paper_limits[old_id][3] == "canceled"
    assert any("فكبّر أوامر الشراء" in t for t in out4)
    n_msgs = len(out4); b4.tick(53300); assert len(out4) == n_msgs, "no resize when nothing changed"
    e5, s5, b5, out5 = fresh("s5.json", 10000.0)
    e5.px["BTC"] = 54000; b5.tick(54000)
    assert abs(s5.d["plan"] - 4000) < 1 and abs(s5.lv(53400)["alloc"] - 400) < 0.5, "cap at 4,000"
    e5.px["BTC"] = 48000; b5.tick(48000); b5.tick(48000)
    assert 3900 < s5.d["spent"] <= 4000.5, s5.d["spent"]
    lines = {}
    for bal in (0, 1800, 2600, 3200, 10000):
        e7, s7, b7, _ = fresh(f"s7_{bal}.json", float(bal))
        lines[bal] = b7.plan_line()
    assert "أقل من الحد الأدنى" in lines[0] and "2,600" in lines[0]
    assert "أقل بـ" in lines[1800] and "30.8%" in lines[1800], lines[1800]
    assert "مطابق" in lines[2600] and "أعلى بـ" in lines[3200] and "23.1%" in lines[3200]
    assert "الحد الأقصى" in lines[10000] and "53.8%" in lines[10000], lines[10000]
    tgx = TG(); tgx.paused_fn = lambda: False; tgx.plan_fn = lambda: lines[1800]
    assert tgx.status_line().count("\n") == 1 and "30.8%" in tgx.status_line()
    # ---- Plan B
    eb, sb, bb, outb = fresh("sb.json", 2600.0)
    eb.px["BTC"] = 59000.0
    bb.tick(59000)
    assert not sb.d["armed"]
    sb.d["paused"] = True                                  # paused + switch -> switches on and buys
    bb.switch_to_b(59000)
    assert bb.is_b() and sb.d["b_start"] == 59000 and not sb.d["paused"]
    l1 = sb.lv(53400)
    assert l1["btc"] == "filled" and abs(l1["btc_cost"] - 260 * 0.30) < 1.5, l1   # instant BTC buy, its share only
    assert l1["alts"] == "done" and abs(sb.d["fills"]["SOL"]["cost"] - 52) < 1.5    # alts right after
    px2 = round(59000 * 52600 / 53400, 1)
    assert bb.px(52600) == px2 and sb.lv(52600)["btc"] == "placed" and sb.d["armed"]
    assert eb.paper_limits[sb.lv(52600)["btc_id"]][1] == px2, "Plan B limit at the scaled price"
    assert bb.px(49200) == round(59000 * 49200 / 53400, 1)
    n_lim, start = len(eb.paper_limits), sb.d["b_start"]
    eb.px["BTC"] = 61000.0; bb.switch_to_b(61000)          # pressing again: no recompute, no new orders
    assert sb.d["b_start"] == start and len(eb.paper_limits) == n_lim and any("بالفعل" in t for t in outb)
    eR2, sR2, bR2, outR2 = fresh("sRestart.json", 2600.0)  # Plan B again = new ladder from the current price
    eR2.px["BTC"] = 59000.0; bR2.switch_to_b(59000)
    spent1, n1 = sR2.d["spent"], len(sR2.d.get("rounds", []))
    eR2.px["BTC"] = 60000.0; bR2.switch_to_b(60000, restart=True)
    assert sR2.d["b_start"] == 60000 and bR2.px(52600) == round(60000 * 52600 / 53400, 1)
    assert sR2.lv(53400)["btc"] == "filled" and sR2.d["spent"] > spent1, "level 1 bought again at the new start"
    assert len(sR2.d["rounds"]) == n1 + 1 and sR2.d["round_base"] == spent1, "old ladder archived, buys kept"
    assert bR2.b_restarts_month()[0] == 1 and bR2.b_restarts_month()[1] > 0 and any("سلم Plan B جديد" in t for t in outR2)
    assert sR2.d["b_history"][-1]["start"] == 59000 and sR2.d["b_history"][-1].get("restart")
    btns = bR2.panel()[1]
    assert ("🔁 Plan B جديد", "p_planb") in btns[2] and ("↩️ Plan A", "p_plana") in btns[2]
    assert [c for _, c in btns[3]] == ["p_part", "p_sell"] and [c for _, c in btns[4]] == ["p_halt", "p_hist"]
    eb.px["BTC"] = 59000 * 1.19; bb.tick(eb.px["BTC"])     # +18% above the start -> cancel
    assert not sb.d["armed"] and sb.lv(52600)["btc"] == "waiting"
    eb.px["BTC"] = 59500.0; bb.tick(59500); assert not sb.d["armed"]
    eb.px["BTC"] = 58900.0; bb.tick(58900); assert sb.d["armed"], "re-placed when back at the start price"
    eb.px["BTC"] = 58000.0; bb.tick(58000)                 # 58,116 fills -> its alts, ceiling = 58,116 + 2%
    assert sb.lv(52600)["btc"] == "filled" and sb.lv(52600)["alts"] == "done"
    assert bb.label()[0] == "B" and "Plan B" in bb.label()[1], "status line shows the active plan"
    spent_b = sb.d["spent"]
    bb.switch_to_a()                                       # back to Plan A = a NEW ladder from level 1
    assert not bb.is_b() and not sb.d["armed"] and bb.px(53400) == 53400 and bb.px(51000) == 51000
    assert all(sb.lv(lv)["btc"] == "waiting" for lv, _ in LEVELS), "fresh Plan A ladder"
    assert sb.d["spent"] == spent_b and sb.d["round_base"] == spent_b, "past buys stay in the portfolio"
    r = sb.d["rounds"][-1]
    assert r["plan"] == "B" and [x["n"] for x in r["levels"]] == [1, 2] and r["levels"][0]["px"] == 59000
    cash_a = bb.cash_total()
    eb.px["BTC"] = 54900; bb.tick(54900)                    # Plan A arms at 55k with what is left
    assert sb.d["armed"] and abs(sb.lv(53400)["alloc"] - cash_a * 0.10) < 1, (sb.lv(53400), cash_a)
    assert "مشتريات الخطط السابقة" in bb.summary(54900)
    # Plan A partly done, then switch: a NEW Plan B ladder from level 1 at the current price
    ec, sc, bc, outc = fresh("sc.json", 2600.0)
    ec.px["BTC"] = 54000; bc.tick(54000)
    ec.px["BTC"] = 53300; bc.tick(53300)                   # Plan A level 53,400 + its alts
    ada_before = sc.d["fills"]["SOL"]["cost"]
    old_ids = [sc.lv(lv)["btc_id"] for lv in (52600, 51000)]
    ec.px["BTC"] = 58000; bc.switch_to_b(58000)
    assert all(ec.paper_limits[i][3] == "canceled" for i in old_ids), "Plan A orders cancelled first"
    assert sc.d["b_base"] == 53400 and bc.px(53400) == 58000 and bc.px(51000) == round(58000 * 51000 / 53400, 1)
    assert sc.lv(53400)["btc"] == "filled" and sc.d["rounds"][-1]["plan"] == "A"
    assert abs(sc.d["fills"]["SOL"]["cost"] - ada_before - sc.lv(53400)["alloc"] * 0.20) < 1.5, "new level 1 alts once"
    # Plan A level bought, its alts still waiting (BTC ran >2% above): Plan B buys them first, then starts
    eP, sP, bP, outP = fresh("sP.json", 2600.0)
    eP.px["BTC"] = 54000; bP.tick(54000)
    sP.lv(53400).update(btc="filled", btc_qty=0.0015, btc_cost=78.0)   # BTC filled, alts not bought yet
    bP.st.d["spent"] = 78.0; bP.st.add_fill("BTC", 0.0, 0.0)
    eP.px["BTC"] = 58000
    bP.alt_step(53400, 0.10, 58000)
    assert sP.lv(53400)["alts"] == "waiting", "58,000 is above 53,400 + 2%: alts wait"
    bP.switch_to_b(58000)
    assert bP.is_b() and sP.d["rounds"][-1]["plan"] == "A" and "SOL" in sP.d["fills"], "pending alts bought, then Plan B"
    assert any("المعلّقة" in t for t in outP)
    # same, but no USDT for those alts: BTC only for that level, Plan B still starts
    eQ, sQ, bQ, outQ = fresh("sQ.json", 2600.0)
    eQ.px["BTC"] = 54000; bQ.tick(54000)
    sQ.lv(53400).update(btc="filled", btc_qty=0.0015, btc_cost=78.0, alloc=100000.0)   # alts need > the USDT there
    eQ.px["BTC"] = 58000
    bQ.switch_to_b(58000)
    assert bQ.is_b() and any("لا يكفي لشراء العملات البديلة المعلّقة" in t for t in outQ), outQ[-3:]
    assert not any("قبل بدء Plan B" in t for t in outQ), "no alt purchase for the old level"
    # cancel cannot be confirmed -> stop, stay on Plan A, nothing new sent
    class Stuck(Fake):
        def cancel(self, inst, cl):
            pass
        def limit_state(self, inst, cl, last_px=None):
            return ("live", 0.0, 0.0) if last_px is None else super().limit_state(inst, cl, last_px)
    ed, sd, bd, outd = fresh("sd.json", 2600.0)
    ed.__class__ = Stuck
    ed.px["BTC"] = 54000; bd.tick(54000)
    n_lim = len(ed.paper_limits)
    bd.switch_to_b(54000)
    assert not bd.is_b() and len(ed.paper_limits) == n_lim and any("تعذّر التحويل" in t for t in outd)
    # ---- live order plumbing (no network): fees, lost answers, unconfirmed cancel at the cancel price
    o = {"accFillSz": "0.001", "avgPx": "60000", "fee": "-0.000001", "feeCcy": "BTC"}
    qn, pn = OKX.net_fill("BTC-USDT", o, "buy")
    assert abs(qn - 0.000999) < 1e-12 and abs(qn * pn - 60.0) < 1e-9, (qn, pn)      # coin net, USDT cost exact
    qs, ps = OKX.net_fill("SOL-USDT", {"accFillSz": "100", "avgPx": "0.5", "fee": "-0.05", "feeCcy": "USDT"}, "sell")
    assert qs == 100 and abs(qs * ps - 49.95) < 1e-9
    class Lost(OKX):                                   # the POST answer is lost but OKX has the order
        def __init__(self):
            super().__init__(False); self.live = True; self.sent = 0
        def find(self, inst, cl):
            return {"state": "live"} if self.sent else None
        def _req(self, method, path, params=None, body=None, signed=False):
            self.sent += 1
            raise RuntimeError("network: timed out")
    lo = Lost(); lo.post_order("BTC-USDT", {"x": 1}, "B1")
    assert lo.sent == 1, "exactly one order sent, the lost answer is not treated as a failure"
    class Gone(OKX):
        def __init__(self):
            super().__init__(False); self.live = True
        def find(self, inst, cl):
            return None
        def _req(self, *a, **k):
            raise RuntimeError("OKX code 51008 insufficient balance")
    try:
        Gone().post_order("BTC-USDT", {}, "B2"); raise AssertionError("a real rejection must raise")
    except RuntimeError:
        pass
    eS, sS, bS, outS = fresh("sS.json", 2600.0)
    eS.px["BTC"] = 54000; bS.tick(54000); assert sS.d["armed"]
    eS.__class__ = Stuck
    eS.px["BTC"] = 66000; bS.tick(66000)
    assert sS.d["armed"] and all(sS.lv(lv)["btc"] == "placed" for lv, _ in LEVELS), "unconfirmed cancel: keep tracking"
    assert any("تعذّر التأكد" in t for t in outS)
    assert OKX.band_from_error("OKX code 1: [{'sCode': '51137', 'sMsg': 'The highest price limit for the buy leg is 1,615.98. '}]") == 1615.98
    assert bc.lvname(52600).startswith("2 (") and bc.num(49200) == 5
    assert bb.coin_slots("BTC").endswith("○○○○○") and bc.coin_slots("BTC").endswith("●○○○○"), bb.coin_slots("BTC")
    # ---- futures rule: 1,000$ kept, 2/3 of the excess to spot (reminder only, morning/evening)
    bf = Bot(Fake(), State(os.path.join(d, "sf.json")), tg); bf.fut_base, bf.fut_share, bf.fut_min = 1000.0, 0.6667, 100.0
    outf = []; bf.tg = TG(); bf.tg.tok = ""; bf.tg.send = lambda t, inline=None: outf.append(t)
    class FutR:
        eq = 1450.0
    bf.fut = FutR(); bf.fut_equity = lambda: bf.fut.eq
    bf.fut_reminder()
    assert len(outf) == 1 and "300" in outf[-1] and "150" in outf[-1], outf
    bf.fut.eq = 1080.0; bf.fut_reminder(); assert len(outf) == 1, "under 1,100$: no reminder"
    # ---- control panel
    ptxt, pbtn = bc.panel()
    assert "لوحة التحكم" in ptxt and "𝟱" in ptxt and any(d == "p_refresh" for r in pbtn for _, d in r)
    assert all(d in TG.PANEL_CMDS for r in pbtn for _, d in r), "every panel button maps to a command"
    assert any(d == "p_plana" for r in pbtn for _, d in r) == bc.is_b()
    # ---- halt: pause + cancel open limits, nothing sold
    fills_before = dict(sc.d["fills"])
    bc.halt()
    assert sc.d["paused"] and not sc.d["armed"] and not any(sc.lv(lv)["btc"] == "placed" for lv, _ in LEVELS)
    assert sc.d["fills"] == fills_before and any("تم إيقاف الخطة" in t for t in outc)
    # ---- sell everything, archive, Plan A again paused
    assert bc.sell_preview() and "SOL" in bc.sell_preview()
    spent_c = sc.d["spent"]
    bc.sell_all()
    assert sc.d["spent"] == 0 and sc.d["fills"] == {} and sc.d["paused"] and not bc.is_b() and sc.d["levels"] == {}
    assert sc.d["history"][-1]["spent"] == spent_c and sc.d["history"][-1]["received"] > 0
    assert any("إجمالي المستلم" in t for t in outc) and bc.sell_preview() is None
    print(bb.summary(58000))
    e6, s6, b6, out6 = fresh("s6.json", 500.0)
    e6.px["BTC"] = 48000; b6.tick(48000); b6.tick(48000)    # money arrives under the WHOLE ladder
    assert s6.lv(49200)["btc"] == "filled" and s6.lv(49200)["alts"] == "done" and 145 < s6.d["spent"] <= 150.5, s6.d["spent"]
    assert abs(s6.lv(49200)["px_at"] - 48000) < 300, "nearest level bought now at market"
    for lv, want in zip([53400, 52600, 51000, 50150], [52600, 51000, 50150, 49200]):
        assert s6.lv(lv)["btc"] == "placed" and b6.px(lv) == round(48000 * want / 53400, 1), (lv, b6.px(lv))
        assert e6.paper_limits[s6.lv(lv)["btc_id"]][1] == b6.px(lv)
    assert any("تحت آخر مستوى" in t for t in out6)
    e6.px["BTC"] = 44000; b6.tick(44000); b6.tick(44000)    # the new ladder fills
    assert all(s6.lv(lv)["alts"] == "done" for lv, _ in LEVELS) and 490 < s6.d["spent"] <= 500.5, s6.d["spent"]
    # money arrives with the price under levels 1-2 only (Plan A 40,999 ladder): both bought now, 3-5 as limits
    e7, s7, b7, out7 = fresh("s7.json", 0.0)
    b7.a_prices, b7.a_w = a_prices(), a_weights()
    e7.px["BTC"] = 40300.0; b7.tick(40300)
    assert not s7.d["armed"] and any("دون تنفيذ الشراء" in t for t in out7), "no money: alert only"
    e7.bal = 2000.0; b7.tick(40300); b7.tick(40300)
    assert s7.d["armed"] and s7.lv(53400)["btc"] == "filled" and s7.lv(52600)["btc"] == "filled"
    assert b7.px(53400) < 40600 and b7.px(52600) < 40600, "bought at market, not at 40,999 / 40,650"
    assert [e7.paper_limits[s7.lv(lv)["btc_id"]][1] for lv in (51000, 50150, 49200)] == [40050, 39300, 38610]
    assert 890 < s7.d["spent"] <= 900.5 and any("فورًا بسعر السوق" in t for t in out7), s7.d["spent"]
    b7.cancel_open(); assert "re_px" not in s7.d
    # ---- client ids are unique per round (old bug: a new round re-read the OLD order with the same id)
    eU, sU, bU, outU = fresh("sU.json", 2600.0)
    bU.switch_to_b(59000)
    ids1 = [i for i in eU.iocs if i.startswith("A")]
    bU.sell_all(); sU.d["paused"] = False
    bU.switch_to_b(59000)
    ids2 = [i for i in eU.iocs if i.startswith("A")][len(ids1):]
    assert ids1 and ids2 and not set(ids1) & set(ids2), (ids1, ids2)
    class Old(OKX):                                    # an order with this id exists, but from yesterday
        def __init__(self):
            super().__init__(False); self.live = True; self.sent = 0
        def find(self, inst, cl):
            return {"state": "filled", "cTime": str(int((time.time() - 86400) * 1000))}
        def _req(self, method, path, params=None, body=None, signed=False):
            self.sent += 1
    oo = Old()
    try:
        oo.post_order("ETH-USDT", {"x": 1}, "A53400ETH0"); assert False, "old order taken as this one"
    except RuntimeError as e:
        assert "older order" in str(e) and oo.sent == 0
    # one-time repair of a state from the old version: recorded alts that are not in the account
    eF, sF, bF, outF = fresh("sF.json", 2600.0)
    bF.switch_to_b(59000)
    sF.d.pop("rid", None)
    fake_alts = {c: f["cost"] for c, f in sF.d["fills"].items() if c != "BTC"}
    spent_before = sF.d["spent"]
    eF.balances = lambda: {"total_usd": 0.0, "coins": [("BTC", sF.d["fills"]["BTC"]["qty"], 0, 0, 0)]}
    n0 = len(eF.iocs)
    bF.fix_phantom_alts()
    assert sF.d["rid"] == 1 and any("لم تُشترَ فعليًا" in t for t in outF)
    assert sF.lv(53400)["alts"] == "done" and len(eF.iocs) > n0, "alts bought again, for real"
    assert all(i.startswith(("A1L", "B")) for i in eF.iocs[n0:] if not i.startswith("B")), eF.iocs[n0:]
    assert abs(sF.d["spent"] - spent_before) < 1.0, (sF.d["spent"], spent_before)
    assert sF.d["armed"], "open BTC limits placed again"
    n1 = len(outF); bF.fix_phantom_alts(); assert len(outF) == n1, "runs once"
    # ---- paused with no open orders: an outside change is still noticed; paused with open limits: no check
    eP, sP, bP, outP = fresh("sCashPause.json", 2600.0)
    sP.d["paused"] = True; bP.cash_check(); eP.bal += 94.0; bP.cash_check(); bP.cash_check()
    assert sum("بدون عملية من البوت" in t for t in outP) == 1 and any("+94.00$" in t for t in outP), (sP.d.get("armed"), [sP.lv(l) for l, _ in LEVELS], outP[-2:])
    sP.d["armed"] = True; eP.bal += 50.0; bP.cash_check(); bP.cash_check()
    assert sum("بدون عملية من البوت" in t for t in outP) == 1, "no check while limits are open and paused"
    # ---- review 30 Nov: no false "outside money" alert while a buy is half-way or a limit is partly filled
    eR, sR, bR, outR = fresh("sReview.json", 2600.0)
    bR.cash_check()
    lv1 = LEVELS[0][0]
    sR.lv(lv1)["btc"] = "placed"; sR.lv(lv1)["part_cost"] = 100.0
    eR.bal -= 100.0                                     # a limit filled 100$ on OKX, not recorded yet
    bR.cash_check(); bR.cash_check()
    assert not any("بدون عملية من البوت" in t for t in outR), "partial fill is not outside money"
    sR.lv(lv1)["alts"] = "in progress"; eR.bal -= 50.0
    bR.cash_check(); bR.cash_check()
    assert not any("بدون عملية من البوت" in t for t in outR), "no check while alts are half-way"
    # ids stay unique even if the saved state is lost (counters restart from 0)
    assert next_id(0) >= int(time.time() // 60) and next_id(next_id(0)) == next_id(0) + 1
    # a resumed buy may re-read its own order even if it is old; a new buy may not
    class Old2(OKX):
        def __init__(self):
            super().__init__(False); self.live = True; self.sent = 0
        def find(self, inst, cl):
            return {"state": "filled", "cTime": str(int((time.time() - 86400) * 1000))}
        def _req(self, method, path, params=None, body=None, signed=False):
            self.sent += 1
    o2 = Old2()
    o2.post_order("ETH-USDT", {"x": 1}, "A1L1ETH0", resume=True)
    assert o2.sent == 0, "resume: the old order is taken, nothing new is sent"
    # ---- OKX price band moving between tries (51137 twice, then accepted)
    class Band(OKX):
        def __init__(self):
            super().__init__(False); self.live = True; self.sent = []; self.n = 0
        def find(self, inst, cl):
            return {"state": "filled", "accFillSz": "0.01", "avgPx": self.sent[-1], "fee": "0", "feeCcy": "ETH"} \
                if self.n >= 3 else None
        def inst(self, inst):
            return (0.0001, 0.0001, 0.01, True)
        def _req(self, method, path, params=None, body=None, signed=False):
            self.n += 1
            self.sent.append(body["px"])
            if self.n < 3:
                lim = ["1,652.17", "1,650.40"][self.n - 1]
                raise RuntimeError(f"code 1: [{{'sCode': '51137', 'sMsg': 'The highest price limit for the buy leg is {lim}. '}}]")
            return [{}]
    bd_ = Band()
    _sleep, time.sleep = time.sleep, (lambda x: None)
    try:
        q_, avg_ = bd_.buy_ioc("ETH-USDT", 1656.0, 0.01, "A1L1ETH0")
    finally:
        time.sleep = _sleep
    assert bd_.n == 3 and float(bd_.sent[-1]) < 1650.40 and q_ > 0, bd_.sent
    # ---- partial sell: part of every coin sold, money put aside (reserve) until sell-all or a plan switch
    eQ, sQ, bQ, outQ = fresh("sPart.json", 2600.0)
    eQ.px["BTC"] = 59000.0; bQ.switch_to_b(59000); bQ.tick(59000)
    btc0, spent0, plan0 = sQ.d["fills"]["BTC"]["qty"], sQ.d["spent"], sQ.d.get("plan")
    allocs0 = {lv: sQ.lv(lv).get("alloc") for lv, _ in LEVELS}
    cash0 = bQ.cash_total()
    bQ.sell_part(0.5)
    assert abs(sQ.d["fills"]["BTC"]["qty"] - btc0 / 2) < 1e-9 and abs(sQ.d["spent"] - spent0 / 2) < 0.5, sQ.d["spent"]
    assert bQ.reserve() > 0 and any("المُجنَّب الآن" in t for t in outQ)
    assert {lv: sQ.lv(lv).get("alloc") for lv, _ in LEVELS} == allocs0, "open orders untouched"
    assert sQ.lv(52600)["btc"] == "placed" and not sQ.d.get("paused"), "ladder goes on"
    assert any(r.get("kind") == "partial" for r in sQ.ledger()), "partial sell in the ledger"
    assert sQ.d["history"][-1].get("partial") == 0.5
    assert "مُجنَّب من البيع الجزئي" in re.sub("[\u200e\u200f]", "", bQ.panel()[0])
    assert ("✂️ بيع جزئي", "p_part") in [b for row in bQ.panel()[1] for b in row]
    r0 = bQ.reserve(); bQ.switch_to_b(59500, restart=True)
    assert bQ.reserve() == 0 and any("عاد المبلغ المُجنَّب" in t for t in outQ), "plan switch releases it"
    sQ.d["reserve"] = 10.0
    sQ.lv(53400)["alts"] = "in progress"; n_ = len(outQ); bQ.sell_part(0.25)
    assert any("قيد التنفيذ" in t for t in outQ[n_:]), "no partial sell while a buy is half-way"
    sQ.lv(53400)["alts"] = "done"
    # ---- sell-all with a coin that cannot be sold in full (below OKX's minimum) must not stop half-way
    eD, sD, bD, outD = fresh("sDust.json", 2600.0)
    eD.px["BTC"] = 59000.0; bD.switch_to_b(59000); bD.tick(59000)
    _inst = eD.inst
    eD.inst = lambda inst: (1.0, 10 ** 9, 0.0001, True) if inst == "PEPE-USDT" else _inst(inst)
    bD.sell_all()
    assert not sD.d.get("selling") and sD.d["plan_name"] == "A" and any("لم تُبع" in t or "بقيت" in t for t in outD)
    eD.inst = _inst
    # ---- set-aside money is never spent: a level whose alts would need it waits instead
    eZ, sZ, bZ, outZ = fresh("sReserve.json", 2600.0)
    eZ.px["BTC"] = 59000.0; bZ.switch_to_b(59000); bZ.tick(59000)
    sZ.d["reserve"] = eZ.usdt() - 5.0                  # almost all free USDT is set aside
    eZ.px["BTC"] = bZ.px(52600) - 1; bZ.tick(eZ.px["BTC"])
    assert sZ.lv(52600)["btc"].startswith("filled") and sZ.lv(52600)["alts"] == "waiting", sZ.lv(52600)
    assert bZ.usdt_free() < 10, "reserve untouched by the alt buy"
    # ---- decision 3: an alt that got nothing is tried again (up to 3 more times, a new order id each time)
    eT, sT, bT, outT = fresh("sRetry.json", 2600.0)
    _buy = eT.buy_ioc
    miss = {"n": 0}
    def flaky(inst, px, sz, cl, resume=False):
        if inst == "ETH-USDT" and miss["n"] < 6:          # buy_now's 3 quick tries fail twice in a row
            miss["n"] += 1
            return 0.0, px
        return _buy(inst, px, sz, cl, resume)
    eT.buy_ioc = flaky
    eT.px["BTC"] = 59000.0; bT.switch_to_b(59000)                 # switch -> tick: first pass, ETH gets nothing
    assert sT.lv(53400)["alts"] == "waiting" and sT.lv(53400).get("alt_retry") == 1 and any("المحاولة 1 من 3" in re.sub("[\u200e\u200f]", "", t) for t in outT), (sT.lv(53400), miss)
    bT.tick(59000)
    assert sT.lv(53400).get("alt_retry") == 1, "not again within the minute"
    sT.lv(53400)["alt_retry_t"] = 0; bT.tick(59000)
    assert sT.lv(53400).get("alt_retry") == 2 and sT.lv(53400)["alts"] == "waiting"
    sT.lv(53400)["alt_retry_t"] = 0; bT.tick(59000)
    assert sT.lv(53400)["alts"] == "done" and "alt_retry" not in sT.lv(53400), sT.lv(53400)
    assert sT.lv(53400)["alt_done"]["ETH"] > 0
    eth_ids = [i for i in eT.iocs if "ETH" in i and i.startswith("A")]
    assert len(set(eth_ids)) == len(eth_ids), "each retry uses a new order id"
    # ---- decision 2: back to Plan A with owed alts -> they are bought first, then the switch
    eU2, sU2, bU2, outU2 = fresh("sToA.json", 2600.0)
    eU2.px["BTC"] = 59000.0; bU2.switch_to_b(59000)
    sU2.lv(53400)["alts"] = "waiting"; sU2.lv(53400)["alt_done"] = {}
    bU2.switch_to_a()
    assert sU2.d["plan_name"] == "A" and not sU2.d.get("switching"), "switch to A went through"
    assert sU2.d["rounds"][-1]["levels"] if isinstance(sU2.d["rounds"][-1], dict) and "levels" in sU2.d["rounds"][-1] else True
    assert any("قبل التحويل" in t or "أولًا" in t or "العملات البديلة" in t for t in outU2)
    # ---- faster checks only while BTC is close to an open order
    eV, sV, bV, outV = fresh("sFast.json", 2600.0)
    eV.px["BTC"] = 59000.0; bV.switch_to_b(59000)
    p2 = bV.px(52600)
    assert bV.loop_secs(59000) == 60 and bV.loop_secs(p2 * 1.004) == 10 and bV.loop_secs(p2 * 1.006) == 60
    sV.d["paused"] = True; assert bV.loop_secs(p2) == 60
    # ---- weekly futures report (read-only main-account key)
    eW, sW, bW, outW = fresh("sWeek.json", 2600.0)
    assert "غير مضبوط" in bW.fut_week_text()
    nowW = time.time()
    def pos(coin, side, pnl, fee, hours, days_ago):
        u = int((nowW - days_ago * 86400) * 1000)
        return {"instId": f"{coin}-USDT-SWAP", "direction": side, "realizedPnl": str(pnl + fee), "pnl": str(pnl),
                "fee": str(fee), "fundingFee": "0", "uTime": str(u), "cTime": str(u - int(hours * 3.6e6))}
    rowsW = [pos("BTC", "short", 40, -1, 10, 1), pos("ETH", "short", 30, -1, 20, 2), pos("SOL", "long", -25, -1, 40, 3),
             pos("BTC", "long", -10, -0.5, 30, 4), pos("ETH", "short", 5, -0.5, 5, 10)]
    class FutR:
        def _req(self, method, path, params=None, body=None, signed=False):
            assert path == "/api/v5/account/positions-history"
            return [] if params.get("after") else rowsW
    bW.fut, bW.fw_max_loss = FutR(), 20.0
    wt = re.sub("[\u200e\u200f]", "", bW.fut_week_text(nowW))
    assert "الصفقات 4" in wt and "الرابحة 2" in wt and "+31.50$" in wt, wt             # 39 + 29 - 26 - 10.5
    assert "الأسبوع السابق: +4.50$" in wt and "أطول من الرابحة" in wt and "1 صفقة خسارتها" in wt, wt
    assert "Short +68.00$ (2)" in wt and "Long -36.50$ (2)" in wt and "الشورت رابح" in wt, wt

    # ---- ledger + outside USDT changes
    eL, sL, bL, outL = fresh("sL.json", 2600.0)
    bL.cash_check()                                          # first read = reference
    bL.switch_to_b(59000)                                    # bot buys: explained by its own flow
    bL.cash_check(); bL.cash_check()
    assert not any("بدون عملية من البوت" in t for t in outL), "own trades are not 'outside' changes"
    led = sL.ledger()
    assert any(r["side"] == "buy" and r["coin"] == "BTC" and r["level"] == 1 and r["kind"] == "instant" for r in led)
    assert any(r["side"] == "buy" and r["coin"] == "ETH" and r["kind"] == "alt" for r in led)
    assert any(r["side"] == "plan" and r["plan"] == "B" for r in led)
    eL.bal += 104.0                                          # money appears from outside
    bL.cash_check()
    assert not any("بدون عملية من البوت" in t for t in outL), "one read is not enough (a limit may have filled)"
    bL.cash_check()
    assert sum("بدون عملية من البوت" in t for t in outL) == 1 and any("+104.00$" in t for t in outL)
    bL.cash_check(); bL.cash_check()
    assert sum("بدون عملية من البوت" in t for t in outL) == 1, "told once"
    assert any(r["side"] == "cash" and abs(r["usd"] - 104) < 1e-6 for r in sL.ledger())
    h = re.sub("[\u200e\u200f]", "", bL.history_text())
    assert "رأس المال" in h and "الربح الكلي" in h, h
    assert sL.ledger_mark(lambda r: r.get("side") == "cash", void=True) == 1
    assert "دخل رصيد" not in re.sub("[\u200e\u200f]", "", bL.history_text()), "void rows hidden"
    sL.ledger_mark(lambda r: r.get("side") == "cash", void=False)
    sL.d["cap"] = {"base": 2600.0, "ts": 0}
    hc = re.sub("[\u200e\u200f]", "", bL.history_text())
    assert "2,704.00$" in hc, hc                        # 2,600 + the +104 outside change
    assert "سجل العمليات" in h and "شراء المستوى 1" in h and "دخل رصيد" in h and "+104.00$" in h, h
    bL.sell_all()
    led = sL.ledger()
    assert any(r["side"] == "sell" for r in led) and led[-1]["side"] == "round_end"
    print(bL.history_text())
    assert "الجولات المنتهية" in bL.history_text() and "بيع ·" in re.sub("[\u200e\u200f]", "", bL.history_text())
    csv_txt = bL.history_csv().decode("utf-8-sig")
    assert csv_txt.splitlines()[0].startswith("t,side,plan") and len(csv_txt.splitlines()) == len(led) + 1
    assert "e-0" not in csv_txt and ",0.000008" in csv_txt, csv_txt
    assert "cash_ref" in sL.d, "sell keeps the cash reference"
    print(bL.history_text())
    print()
    print(bot.summary(48000))
    # Plan A on its own prices (40,999 .. 38,610) and weights (15/20/20/20/25); Plan B keeps the original ones
    assert a_prices() == [40999, 40650, 40050, 39300, 38610, 36410]
    assert a_weights() == [0.25, 0.20, 0.15, 0.10, 0.15, 0.15]
    assert a_prices("1,2,3,4,5") == a_prices() and a_weights("50,50") == a_weights(), "bad settings -> defaults"
    assert a_prices("41000,40600,40000,39000,38600") == [41000, 40600, 40000, 39000, 38600], "5 levels still allowed"
    assert a_weights(None, 5) == [0.25, 0.20, 0.15, 0.15, 0.25] and a_weights("20,20,20,20,20", 6) == a_weights()
    eA, sA, bA, outA = fresh("sA42.json", 2000.0)
    bA.a_prices, bA.a_w = a_prices(), a_weights()
    assert abs(bA.arm_px() - 40999 * 55000 / 53400) < 0.1 and abs(bA.disarm_px() - 40999 * 65000 / 53400) < 0.1
    eA.px["BTC"] = 50000.0; bA.tick(50000)
    assert not sA.d["armed"], "Plan A must wait for ~42.2k"
    eA.px["BTC"] = 42000.0; bA.tick(42000)
    assert sA.d["armed"]
    assert bA.keys() == ALL_KEYS and len(bA.keys()) == 6
    for lv, want in zip(bA.keys(), [40999, 40650, 40050, 39300, 38610, 36410]):
        assert eA.paper_limits[sA.lv(lv)["btc_id"]][1] == want, (lv, eA.paper_limits[sA.lv(lv)["btc_id"]])
    assert [round(sA.lv(l)["alloc"]) for l in bA.keys()] == [500, 400, 300, 200, 300, 300]
    assert bA.lvname(48300).startswith("6 (") and "36,410" in bA.lvname(48300)
    assert bA.lvname(52600).startswith("2 (") and "40,650" in bA.lvname(52600)
    bA.switch_to_b(42000)
    assert bA.px(52600) == round(42000 * 52600 / 53400, 1) and len(bA.keys()) == 5, "Plan B keeps 5 levels"
    assert not any(str(k) in sA.d["levels"] and sA.lv(k)["btc"] == "placed" for k in EXTRA_KEYS), "level 6 cancelled"
    assert abs(sA.lv(52600)["alloc"] / sA.lv(49200)["alloc"] - 0.5) < 0.01, "Plan B keeps 10/15/20/25/30"
    # REVIEW 8 Dec: new ladder under the whole plan, a level fills there, then BTC rises past the cancel price
    e8, s8, b8, out8 = fresh("s8.json", 2000.0)
    b8.a_prices, b8.a_w = a_prices(), a_weights()
    e8.px["BTC"] = 34000.0; b8.tick(34000); b8.tick(34000)
    assert s8.lv(48300)["btc"] == "filled" and abs(s8.lv(48300)["px_at"] - 34000) < 200
    p1 = b8.px(53400)
    assert p1 == round(34000 * 40650 / 40999, 1), p1
    e8.px["BTC"] = p1 - 50; b8.tick(p1 - 50); b8.tick(p1 - 50)
    assert s8.lv(53400)["btc"] == "filled" and s8.lv(53400)["alts"] == "done"
    e8.px["BTC"] = 52000.0; b8.tick(52000)                 # above 51,318: open limits cancelled
    assert not s8.d["armed"] and "re_px" not in s8.d
    assert b8.px(53400) == p1, "a level bought on the new ladder keeps its price after the cancel"
    assert b8.px(52600) == 40650, b8.px(52600)
    e8.px["BTC"] = 42000.0; b8.tick(42000)                 # back under 42,227: the plan's own prices again
    assert s8.d["armed"] and e8.paper_limits[s8.lv(52600)["btc_id"]][1] == 40650
    # Plan B paused, BTC falls under the whole Plan B ladder, then resume: nearest level now + new ladder below
    e9, s9, b9, out9 = fresh("s9.json", 2600.0)
    e9.px["BTC"] = 60000.0; b9.switch_to_b(60000)
    b9.halt(); assert s9.d["paused"] and not s9.d["armed"]
    e9.px["BTC"] = 50000.0; b9.tick(50000)
    assert s9.lv(49200)["btc"] != "filled", "nothing bought while paused"
    s9.d["paused"] = False; s9.save(); b9.tick(50000); b9.tick(50000)
    assert s9.lv(49200)["btc"] == "filled" and abs(s9.lv(49200)["px_at"] - 50000) < 300
    assert all(s9.lv(lv)["btc"] == "placed" and b9.px(lv) < 50000 for lv in (52600, 51000, 50150)), [b9.px(l) for l, _ in LEVELS]
    # plan cap follows max_plan (7,000 on Railway)
    eX, sX, bX, outX = fresh("sX.json", 10000.0)
    bX.max_plan = 7000.0; bX.a_prices, bX.a_w = a_prices(), a_weights()
    eX.px["BTC"] = 42000.0; bX.tick(42000)
    assert abs(sX.d["plan"] - 7000) < 1 and abs(sX.lv(53400)["alloc"] - 1750) < 1, (sX.d["plan"], sX.lv(53400)["alloc"])
    # WATCH only (xANT bought by hand): no orders, one alert near / at each level, again after +5%
    assert watch_list() == [("XANT", [110.6, 97.2, 89.0, 83.0, 74.0]), ("XNVDA", [123.5, 113.5, 100.0, 87.0]),
                            ("XSPCX", [140.0, 135.0, 120.0, 114.3, 100.0])]
    assert watch_list("") == []
    assert watch_list("XANT:1,x;SOL:90,80") == [("SOL", [90.0, 80.0])], "bad part skipped"
    eW, sW, bW, outW = fresh("sW.json", 2000.0)
    bW.watch_cfg = watch_list()[:1]
    eW.px["XANT"] = 114.5; n0 = len(outW); iocs0 = len(eW.iocs)
    bW.watch_check(bW.watch_cfg); assert len(outW) == n0
    eW.px["XANT"] = 112.0; bW.watch_check(bW.watch_cfg); bW.watch_check(bW.watch_cfg)
    assert len(outW) == n0 + 1 and "قرّب" in outW[-1] and "110.6" in outW[-1]
    eW.px["XANT"] = 110.0; bW.watch_check(bW.watch_cfg); bW.watch_check(bW.watch_cfg)
    assert len(outW) == n0 + 2 and "وصل" in outW[-1] and "97.20" in outW[-1], outW[-1]
    eW.px["XANT"] = 117.0; bW.watch_check(bW.watch_cfg); eW.px["XANT"] = 110.0; bW.watch_check(bW.watch_cfg)
    assert len(outW) == n0 + 3 and "وصل" in outW[-1], "alerts again after +5%"
    assert len(eW.iocs) == iocs0 and not eW.paper_limits.get("XANT"), "watch never buys"
    def nob(x):
        return re.sub("<[^>]+>|[\u200e\u200f]", "", x)
    box = nob(bW.watch_lines(bW.watch_cfg, detail=True)[0]).splitlines()     # XANT at 110.00
    assert box[0] == "👀 Anthropic · xANT" and box[1].startswith("✅ 110.60") and box[2] == "▶️ الآن 110.00$", box
    assert box[3] == "⏳ 97.20   ‹-11.6%›" and box[-1] == "📊 اتلمس 1 من 5" and len(box) == 8, box
    assert "xANT" not in nob(bW.summary(110.0)), "watch is no longer in the summary"
    wm = nob(bW.watch_msg())
    assert wm.startswith("👀 متابعة الأسهم") and "📊 اتلمس 1 من 5" in wm and "آخر تحديث" in wm.rstrip().splitlines()[-1]
    n2 = len(outW); bW.send_watch(); assert len(outW) == n2 + 1 and "متابعة الأسهم" in outW[-1]
    assert nob(bW.panel()[0]).rstrip().splitlines()[-1].startswith("👀 Anthropic 110.00$ · ●○○○○ · أقرب 97.20")
    assert "غير متاح" in bW.watch_lines([("NOPE", [1.0])])[0], "shown even without a price"
    eW.px["XNVDA"] = 127.9; eW.px["XSPCX"] = 150.3; bW.watch_cfg = watch_list()[:2]; n1 = len(outW)
    eW.px["XNVDA"] = 125.0; bW.watch_check(bW.watch_cfg)
    assert len(outW) == n1 + 1 and "XNVDA (NVIDIA)" in outW[-1] and "123.50" in outW[-1], "own message per stock"
    bW.watch_cfg = watch_list(); eW.px["XSPCX"] = 142.0; bW.watch_check(bW.watch_cfg)
    assert "XSPCX (SpaceX)" in outW[-1] and "140.00" in outW[-1], outW[-1]
    tail = nob(bW.watch_msg())
    assert tail.index("Anthropic · xANT") < tail.index("NVIDIA · xNVDA") < tail.index("SpaceX · xSPCX")
    pl = nob(bW.panel()[0]).rstrip().splitlines()[-3:]
    assert "Anthropic" in pl[0] and "NVIDIA" in pl[1] and "SpaceX" in pl[2], "panel keeps one line per stock"
    bW.watch_cfg = bW.watch_cfg + [("NOPE", [1.0])]; bW.watch_check(bW.watch_cfg)      # unknown pair: skipped quietly
    # nothing bought yet: the folded details show how each level's money is split over the coins
    eS, sS, bS, outS = fresh("sSplit18.json", 2000.0)
    bS.a_prices, bS.a_w = a_prices(), a_weights()
    sm = bS.summary(45000)
    sm0 = re.sub("[\u200e\u200f]", "", sm)
    assert "توزيع كل مستوى" in sm0 and "(25% · 500$)" in sm0 and "BTC 150$" in sm0, [l for l in sm0.splitlines() if "توزيع" in l or "المستوى" in l]
    eS.px["BTC"] = 42000.0; bS.tick(42000); eS.px["BTC"] = 40900.0; bS.tick(40900); bS.tick(40900)
    assert sS.d["spent"] > 0 and "توزيع كل مستوى" not in bS.summary(40900), "gone after the first buy"
    # REVIEW 18 Dec: end-to-end on the 40,999 ladder - near alert, arm, Plan B, back to A under two levels
    # (catch-up at market), partial sell, sell-all, history
    eZ, sZ, bZ, outZ = fresh("sZ.json", 3000.0)
    bZ.a_prices, bZ.a_w = a_prices(), a_weights()
    eZ.px["BTC"] = 45000.0; bZ.tick(45000); bZ.near_check(45000)
    assert not sZ.d["armed"] and not any("اقترب سعر" in t for t in outZ)
    eZ.px["BTC"] = 43400.0; bZ.tick(43400); bZ.near_check(43400); bZ.near_check(43300)
    assert sum("اقترب سعر" in t for t in outZ) == 1, "one near alert under 43,494"
    eZ.px["BTC"] = 42000.0; bZ.tick(42000)
    assert sZ.d["armed"] and [eZ.paper_limits[sZ.lv(lv)["btc_id"]][1] for lv in bZ.keys()] == \
        [40999, 40650, 40050, 39300, 38610, 36410]
    assert [round(sZ.lv(lv)["alloc"]) for lv in bZ.keys()] == [750, 600, 450, 300, 450, 450]
    bZ.switch_to_b(42000)
    assert bZ.is_b() and sZ.lv(53400)["btc"] == "filled" and bZ.px(52600) == round(42000 * 52600 / 53400, 1)
    eZ.px["BTC"] = 41000.0; bZ.tick(41000); bZ.tick(41000)
    assert sZ.lv(52600)["btc"] == "filled", "B level 2 (41,371) filled"
    bZ.switch_to_a()
    assert not bZ.is_b() and not sZ.d["armed"]
    eZ.px["BTC"] = 40500.0; bZ.tick(40500); bZ.tick(40500)
    assert sZ.d["armed"] and sZ.lv(53400)["btc"] == "filled" and sZ.lv(52600)["btc"] == "filled", "A L1/L2 bought now"
    assert [eZ.paper_limits[sZ.lv(lv)["btc_id"]][1] for lv in (51000, 50150, 49200)] == [40050, 39300, 38610]
    assert all(sZ.lv(lv)["alts"] == "done" for lv in (53400, 52600))
    held = {c: f["qty"] for c, f in sZ.d["fills"].items() if f["qty"] > 0}
    assert {"BTC", "ETH", "SOL", "LINK", "NEAR", "PEPE"} <= set(held), held
    bZ.sell_part(0.5)
    assert sZ.d.get("reserve", 0) > 0 and abs(sZ.d["fills"]["BTC"]["qty"] - held["BTC"] / 2) < held["BTC"] * 0.01
    bZ.sell_all()
    assert sZ.d["paused"] and not bZ.is_b() and not sZ.d.get("reserve") and \
        all(f["qty"] <= 0 for f in sZ.d["fills"].values()), sZ.d["fills"]
    h = bZ.history_text()
    assert "بيع" in h and len(bZ.history_csv().splitlines()) > 10
    print("\nSELFTEST OK: limits placed at 55k, wick fill, alts bought once, SOL pump -> 60/40 BTC/ETH backup, "
          "ETH pump -> backup all BTC, halted coin skipped, cancel at 65k and re-place at 55k, budget cap, crash pause, NO-MONEY: missed level alerted, no buy after bounce, limits only at levels, alts wait for BTC <= level+2%, "
          "PLAN SIZE: under 500 no orders, 1,000 -> 100 at level 1, +2,000 later -> open limits resized at the same "
          "prices over the remaining levels, 10,000 -> capped at 4,000, 500 -> all levels and alts filled, "
          "PLAN B: instant first level + alts, scaled limits, no recompute on 2nd press, +18% cancel / re-place, "
          "PARTIAL SELL + RESERVE, WEEKLY FUTURES REPORT, REVIEW: no false cash alerts (partial fill / half-way buy), ids survive state loss, resume after long downtime, UNIQUE IDS per round + old-order guard + one-time phantom-alt repair, LEDGER: buys/sells/plan switches logged, outside USDT change told once after 2 reads, /history + CSV, back to A, switch after a Plan A fill (no double alts), unconfirmed cancel stops the switch, PLAN A 6 levels 40,999-36,410 with 25/20/15/10/15/15 (Plan B unchanged, 5 levels), LATE MONEY: passed levels bought at market, under the whole ladder -> nearest now + new ladder below, REVIEW 8 Dec: cancel keeps prices, B resume under ladder, cap 7,000, WATCH xANT alerts only, E2E 18 Dec (near, arm, B, back to A catch-up, partial, sell-all, history), coin split in details until the first buy, detailed watch block")


if __name__ == "__main__":
    selftest() if "--selftest" in sys.argv else main()
