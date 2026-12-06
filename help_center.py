"""EarnWave Help Center FAQ API and editable knowledge base."""
from aiohttp import web
import json

_SEED = (
    ("account", "How do I open EarnWave?", "Open @EarnWaveOfficialBot in Telegram and launch its Mini App.", "EarnWave কীভাবে খুলব?", "Telegram-এ @EarnWaveOfficialBot চালু করে Mini App ওপেন করুন।"),
    ("points", "How are points converted to USDT?", "1,000 points = 1 USDT. Your points balance is shown in the Wallet and profile.", "Points কীভাবে USDT-তে রূপান্তর হয়?", "১,০০০ Points = ১ USDT। Wallet ও Profile-এ আপনার balance দেখতে পারবেন।"),
    ("withdrawal", "What is the minimum withdrawal?", "The default minimum is 5,000 points (5 USDT). The current minimum shown in Wallet takes precedence.", "সর্বনিম্ন withdrawal কত?", "সাধারণত সর্বনিম্ন withdrawal ৫,০০০ points (৫ USDT)। Wallet-এ দেখানো বর্তমান minimum-ই প্রযোজ্য।"),
    ("withdrawal", "Why is my withdrawal pending?", "Every withdrawal is reviewed by the EarnWave team. You will receive a notification when it is approved, rejected, or paid.", "আমার withdrawal pending কেন?", "প্রতিটি withdrawal EarnWave team review করে। Approved, rejected বা paid হলে notification পাবেন।"),
    ("withdrawal", "What happens if my withdrawal is rejected?", "The rejection reason is shown in your withdrawal history and the held points are returned to your balance.", "Withdrawal reject হলে কী হবে?", "Rejection reason History-তে দেখাবে এবং আটকে রাখা points আপনার balance-এ ফেরত যাবে।"),
    ("deposit", "How do I deposit USDT?", "Create a deposit invoice in Wallet, send the exact amount on the selected network, then submit the transaction hash for verification.", "কীভাবে USDT deposit করব?", "Wallet থেকে deposit invoice তৈরি করুন, নির্বাচিত network-এ নির্দিষ্ট amount পাঠান এবং verification-এর জন্য TXID জমা দিন।"),
    ("deposit", "Which deposit networks are supported?", "EarnWave supports TRC20 and BEP20. Always use the network selected in your deposit invoice.", "কোন deposit network সমর্থিত?", "EarnWave TRC20 ও BEP20 সমর্থন করে। Deposit invoice-এ নির্বাচিত network-ই ব্যবহার করুন।"),
    ("campaigns", "How does campaign pricing work?", "Advertiser campaign payments are split using the commission rate shown before submission. The current default is 20% platform commission and 80% user reward pool.", "Campaign-এর payment কীভাবে ভাগ হয়?", "Submit করার আগে commission ও reward pool দেখানো হয়। বর্তমান default হলো ২০% platform commission এবং ৮০% user reward pool।"),
    ("referral", "When is a referral reward credited?", "Referral rewards are subject to eligibility and abuse checks. Suspicious activity may be sent for manual review; it does not automatically mean an account is banned.", "Referral reward কখন পাওয়া যায়?", "Eligibility ও abuse check-এর পর reward দেওয়া হয়। সন্দেহজনক activity manual review-তে যেতে পারে; এতে স্বয়ংক্রিয়ভাবে account ban হয় না।"),
    ("vip", "What does VIP include?", "VIP is a 365-day premium experience for 59 Telegram Stars, with visual effects, exclusive themes, a VIP badge, an animated profile frame, and profile customization. It does not increase earning or ad limits.", "VIP-তে কী কী সুবিধা আছে?", "৫৯ Telegram Stars-এ ৩৬৫ দিনের VIP-তে visual effects, exclusive themes, VIP badge, animated frame ও profile customization আছে। এতে earning বা ad limit বাড়ে না।"),
    ("support", "How can I contact support?", "Open Support in EarnWave and create a ticket. Keep your transaction hash and relevant details ready when asking about a deposit or withdrawal.", "Support-এর সঙ্গে কীভাবে যোগাযোগ করব?", "EarnWave-এর Support থেকে ticket খুলুন। Deposit বা withdrawal বিষয়ে যোগাযোগের সময় TXID ও প্রয়োজনীয় তথ্য দিন।"),
    ("ads", "What should I do if I see an inappropriate ad?", "Use Report an inappropriate ad in the Earn section and attach a clear screenshot. Reports are reviewed by an administrator; provider ads may be paused while settings are checked.", "অনুপযুক্ত বিজ্ঞাপন দেখলে কী করব?", "Earn section-এর Report an inappropriate ad ব্যবহার করে পরিষ্কার screenshot দিন। Admin report review করবেন এবং প্রয়োজনে provider ad pause করা হবে।"),
)

async def setup_database(core):
    async with core.db_pool.acquire() as conn:
        await conn.execute("""
        CREATE TABLE IF NOT EXISTS help_faqs(
          faq_id BIGSERIAL PRIMARY KEY,
          slug TEXT NOT NULL UNIQUE,
          category TEXT NOT NULL,
          question_en TEXT NOT NULL,
          answer_en TEXT NOT NULL,
          question_bn TEXT NOT NULL DEFAULT '',
          answer_bn TEXT NOT NULL DEFAULT '',
          is_published BOOLEAN NOT NULL DEFAULT TRUE,
          sort_order INTEGER NOT NULL DEFAULT 100,
          updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """)
        for index, item in enumerate(_SEED, 1):
            category, q_en, a_en, q_bn, a_bn = item
            slug = f"seed-{index:02d}"
            await conn.execute("""
              INSERT INTO help_faqs(slug,category,question_en,answer_en,question_bn,answer_bn,sort_order)
              VALUES($1,$2,$3,$4,$5,$6,$7)
              ON CONFLICT(slug) DO NOTHING
            """, slug, category, q_en, a_en, q_bn, a_bn, index * 10)

async def public_faqs(request):
    lang = str(request.query.get("lang") or request["tg_user"].get("language_code") or "en").lower()
    use_bn = lang.startswith("bn")
    async with request.app["help_core"].db_pool.acquire() as conn:
        rows = await conn.fetch("""
          SELECT slug,category,question_en,answer_en,question_bn,answer_bn
          FROM help_faqs WHERE is_published=TRUE
          ORDER BY sort_order,faq_id
        """)
    return web.json_response({"language":"bn" if use_bn else "en","items":[{
        "id":r["slug"],"category":r["category"],
        "question":(r["question_bn"] or r["question_en"]) if use_bn else r["question_en"],
        "answer":(r["answer_bn"] or r["answer_en"]) if use_bn else r["answer_en"],
    } for r in rows]})

async def admin_faqs(request):
    await request.app["help_require_admin"](request)
    async with request.app["help_core"].db_pool.acquire() as conn:
        rows = await conn.fetch("SELECT * FROM help_faqs ORDER BY sort_order,faq_id")
    return web.json_response({"items":[{
        "id":int(r["faq_id"]),"slug":r["slug"],"category":r["category"],
        "question_en":r["question_en"],"answer_en":r["answer_en"],
        "question_bn":r["question_bn"],"answer_bn":r["answer_bn"],
        "is_published":bool(r["is_published"]),"sort_order":int(r["sort_order"]),
    } for r in rows]})

async def admin_faq_save(request):
    await request.app["help_require_admin"](request)
    admin_id = int(request["tg_user"]["id"])
    try:
        data = await request.json()
        slug = str(data.get("slug","")).strip().lower()
        category = str(data.get("category","general")).strip().lower()
        q_en = " ".join(str(data.get("question_en","")).split())[:300]
        a_en = str(data.get("answer_en","")).strip()[:3000]
        q_bn = " ".join(str(data.get("question_bn","")).split())[:300]
        a_bn = str(data.get("answer_bn","")).strip()[:3000]
        published = data.get("is_published", True)
        sort_order = int(data.get("sort_order",100))
        faq_id = int(data["id"]) if data.get("id") is not None else None
    except Exception:
        raise web.HTTPBadRequest(text="Invalid FAQ data.")
    if not slug or len(slug)>80 or not all(ch.isalnum() or ch in "-_" for ch in slug):
        raise web.HTTPBadRequest(text="Use a short FAQ slug containing letters, numbers, hyphens or underscores.")
    if not category or len(category)>40 or not q_en or not a_en or not isinstance(published,bool) or not -100000<=sort_order<=100000:
        raise web.HTTPBadRequest(text="Provide a category, English question and answer, valid publish state and sort order.")
    core = request.app["help_core"]
    async with core.db_pool.acquire() as conn:
        async with conn.transaction():
            if faq_id:
                row = await conn.fetchrow("""
                  UPDATE help_faqs SET slug=$2,category=$3,question_en=$4,answer_en=$5,
                    question_bn=$6,answer_bn=$7,is_published=$8,sort_order=$9,updated_at=NOW()
                  WHERE faq_id=$1 RETURNING faq_id
                """,faq_id,slug,category,q_en,a_en,q_bn,a_bn,published,sort_order)
                if not row: raise web.HTTPNotFound(text="FAQ not found.")
                action = "update_help_faq"
            else:
                row = await conn.fetchrow("""
                  INSERT INTO help_faqs(slug,category,question_en,answer_en,question_bn,answer_bn,is_published,sort_order)
                  VALUES($1,$2,$3,$4,$5,$6,$7,$8) RETURNING faq_id
                """,slug,category,q_en,a_en,q_bn,a_bn,published,sort_order)
                action = "create_help_faq"
            await conn.execute("""
              INSERT INTO admin_audit_log(admin_id,action,target_type,target_id,detail)
              VALUES($1,$2,'help_faq',$3,$4::jsonb)
            """,admin_id,action,str(row["faq_id"]),json.dumps({"slug":slug,"published":published}))
    return web.json_response({"ok":True,"id":int(row["faq_id"])})

async def admin_faq_delete(request):
    await request.app["help_require_admin"](request)
    admin_id = int(request["tg_user"]["id"])
    try: faq_id = int(request.match_info["faq_id"])
    except Exception: raise web.HTTPBadRequest(text="Invalid FAQ ID.")
    async with request.app["help_core"].db_pool.acquire() as conn:
        async with conn.transaction():
            row = await conn.fetchrow("DELETE FROM help_faqs WHERE faq_id=$1 RETURNING slug",faq_id)
            if not row: raise web.HTTPNotFound(text="FAQ not found.")
            await conn.execute("""
              INSERT INTO admin_audit_log(admin_id,action,target_type,target_id,detail)
              VALUES($1,'delete_help_faq','help_faq',$2,$3::jsonb)
            """,admin_id,str(faq_id),json.dumps({"slug":row["slug"]}))
    return web.json_response({"ok":True})

def register_routes(app,core,require_admin):
    app["help_core"]=core
    app["help_require_admin"]=require_admin
    app.router.add_get("/api/help/faqs",public_faqs)
    app.router.add_get("/api/admin/help/faqs",admin_faqs)
    app.router.add_post("/api/admin/help/faqs",admin_faq_save)
    app.router.add_delete("/api/admin/help/faqs/{faq_id}",admin_faq_delete)
