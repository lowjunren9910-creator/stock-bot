"""
managers.py - AI 基金经理圆桌会议

每位"基金经理"都是一个独立的 AI agent，有自己的投资风格。
它们拿到同一份股票数据（技术面 + 基本面 + 新闻），各自独立给出：
  评级 / 当前看法 / 未来前景 / 关键风险 / 操作建议
最后由"投资委员会主席"汇总各方意见。

想加新风格？在 MANAGERS 列表里加一个 dict 就行。
"""

from __future__ import annotations

import asyncio
import json
import os
import re
from datetime import date

from dotenv import load_dotenv

load_dotenv()  # 先读 .env，下面才拿得到 AI_PROVIDER

# ---------------------------------------------------------------------------
# 0. AI 供应商设置 —— 在 .env 里改 AI_PROVIDER 就能切换，不用改代码
# ---------------------------------------------------------------------------
#   groq   : 免费，速度快（默认）       需要 GROQ_API_KEY
#   gemini : 免费额度，华文不错         需要 GEMINI_API_KEY
#   ollama : 本地运行，100% 免费        需要先装 Ollama
#   claude : 付费，分析质量最好         需要 ANTHROPIC_API_KEY

PROVIDERS = {
    "groq": {"base_url": "https://api.groq.com/openai/v1",
             "key_env": "GROQ_API_KEY", "model": "openai/gpt-oss-120b"},
    "gemini": {"base_url": "https://generativelanguage.googleapis.com/v1beta/openai/",
               "key_env": "GEMINI_API_KEY", "model": "gemini-3.8-flash"},
    "ollama": {"base_url": "http://localhost:11434/v1",
               "key_env": None, "model": "qwen3:8b"},
    "claude": {"base_url": None,
               "key_env": "ANTHROPIC_API_KEY", "model": "claude-haiku-5-5"},
}

# GitHub Secrets 贴 key 时常不小心多了换行 / 空格：会让连线失败（显示 "Connection error."），先清掉
for _k in [k for k in os.environ if k.endswith("_API_KEY") or k in ("AI_PROVIDER", "AI_MODEL")]:
    os.environ[_k] = os.environ[_k].strip()
PROVIDER = (os.getenv("AI_PROVIDER") or "groq").strip().lower()
if PROVIDER not in PROVIDERS:
    raise SystemExit(f"AI_PROVIDER 只能是：{', '.join(PROVIDERS)}")
CFG = PROVIDERS[PROVIDER]
MODEL = os.getenv("AI_MODEL") or CFG["model"]

_client = None
_clients: dict = {}   # 备用供应商（例如 Groq 满了换 Gemini）的连接


def reset_clients():
    """每个新的 asyncio 事件循环都要重新建连接（网站、信箱模式会用到）。"""
    global _client
    _client = None
    _clients.clear()


def check_setup() -> str | None:
    """返回错误信息；没问题就返回 None。"""
    if CFG["key_env"] and not os.getenv(CFG["key_env"]):
        return f"你选了 AI_PROVIDER={PROVIDER}，请在 .env 里设置 {CFG['key_env']}。"
    return None


_loop_id = None


def client(provider: str | None = None):
    global _client, _loop_id
    # 换了新的事件循环（每次 asyncio.run 都是新的）→ 旧连接不能再用，自动重建
    try:
        lid = id(asyncio.get_running_loop())
    except RuntimeError:
        lid = None
    if lid != _loop_id:
        _loop_id = lid
        _client = None
        _clients.clear()
    if provider and provider != PROVIDER:  # 备用供应商
        if provider not in _clients:
            from openai import AsyncOpenAI
            cfg = PROVIDERS[provider]
            _clients[provider] = AsyncOpenAI(api_key=os.getenv(cfg["key_env"]), base_url=cfg["base_url"])
        return _clients[provider]
    if _client is None:
        if PROVIDER == "claude":
            from anthropic import AsyncAnthropic
            _client = AsyncAnthropic()
        else:  # Groq / Gemini / Ollama 都兼容 OpenAI 的接口格式
            from openai import AsyncOpenAI
            key = os.getenv(CFG["key_env"]) if CFG["key_env"] else "ollama"
            _client = AsyncOpenAI(api_key=key, base_url=CFG["base_url"])
    return _client


# 额度用完（429）时轮流换模型。Groq 每个模型的额度是分开算的，
# 三个模型轮流用 = 每分钟、每天的额度都变成大约 3 倍。
# 想自己指定：.env 或 Secrets 里加 AI_FALLBACK_MODELS=模型1,模型2
FALLBACKS = {
    "groq": ["openai/gpt-oss-120b", "openai/gpt-oss-20b", "qwen/qwen3.8-27b"],
}
_fb = os.getenv("AI_FALLBACK_MODELS")
MODELS = [(PROVIDER, MODEL)] + [(PROVIDER, m.strip()) for m in (_fb.split(",") if _fb else FALLBACKS.get(PROVIDER, []))
                                if m.strip() and m.strip() != MODEL]
# 最后一道防线：Groq 全部模型都满了，而你也设置了 GEMINI_API_KEY，就改用 Gemini
if PROVIDER != "gemini" and os.getenv("GEMINI_API_KEY"):
    MODELS.append(("gemini", os.getenv("GEMINI_FALLBACK_MODEL") or PROVIDERS["gemini"]["model"]))


def _is_rate_limit(e: Exception) -> bool:
    return getattr(e, "status_code", None) == 429 or "429" in str(e) or "rate limit" in str(e).lower()


def _retry_after(e: Exception) -> float:
    try:
        return float(e.response.headers.get("retry-after", 10))
    except Exception:
        return 10.0


async def _chat_once(provider: str, model: str, system: str, user: str, max_tokens: int) -> str:
    if provider == "claude":
        resp = await client().messages.create(
            model=model, max_tokens=max_tokens, system=system,
            messages=[{"role": "user", "content": user}])
        return "".join(b.text for b in resp.content if b.type == "text")
    extra = {}
    if "gpt-oss" in model:
        extra["reasoning_effort"] = "low"  # 少"想"一点：省 token，速度也更快
    resp = await client(provider).chat.completions.create(
        model=model,
        # 有些免费模型会先"思考"，思考也算 token，所以给多一点空间
        max_tokens=max_tokens * 2,
        messages=[{"role": "system", "content": system},
                  {"role": "user", "content": user}],
        extra_body=extra or None)
    return resp.choices[0].message.content or ""


LANG = "中文"      # 网站切到 EN 时由 app.py 设成 "EN"：AI 现场分析改用英文写
EN_NOTE = """

LANGUAGE (very important): write ALL free text in clear, simple English for a beginner investor.
BUT keep these exactly as specified in Chinese, because the program reads them:
- every section header in 【】 (e.g. 【评级】, 【主要业务】) — copy them exactly
- rating / level words that the format asks for (e.g. 强烈买入 / 买入 / 持有 / 减持 / 卖出, 弱 / 偏弱 / 中等 / 偏强 / 强,
  健康 / 尚可 / 需要调整 / 风险偏高)
- JSON keys and fixed enum values (e.g. 利好 / 利空 / 中性, 高 / 中 / 低, stage names)
Everything else (sentences, explanations, headlines, reasons) must be in English."""


async def chat(system: str, user: str, max_tokens: int = 700) -> str:
    """统一的 AI 调用：不管用哪家，都是丢 system + user，拿回文字。
    遇到额度限制（429）会自动换模型；全部都满了就等一下再试（最多 3 轮）。"""
    if LANG == "EN":
        system = system + EN_NOTE
        max_tokens = int(max_tokens * 1.25)      # 英文比中文多用一些 token
    last = None
    for attempt in range(3):
        wait = 0.0
        for provider, model in MODELS:
            try:
                text = await _chat_once(provider, model, system, user, max_tokens)
                # 有些模型会输出 <think>...</think> 思考过程，去掉
                text = re.sub(r"<think>.*?</think>", "", text, flags=re.S)
                return text.replace("**", "").strip()
            except Exception as e:
                msg = str(e).lower()
                gone = getattr(e, "status_code", None) in (400, 404) and "model" in msg
                # 一次要求太大（超过这个模型每分钟的额度上限）：等也没用，直接换下一个模型
                big = getattr(e, "status_code", None) == 413 or "too large" in msg or "reduce your message" in msg
                if (gone or big) and (provider, model) != MODELS[-1]:
                    last = e
                    continue  # 这个模型被下架了，换下一个
                if provider != PROVIDER and (provider, model) == MODELS[-1] and not _is_rate_limit(e):
                    last = e   # 备用供应商出错（例如 key 错了）：不要盖过原本的错误
                    continue
                if not _is_rate_limit(e):
                    raise
                last = e
                wait = max(wait, _retry_after(e))
        if attempt < 2:
            await asyncio.sleep(min(max(wait, 5.0), 60.0))
    raise last


# ---------------------------------------------------------------------------
# 1. 基金经理人设
# ---------------------------------------------------------------------------

MANAGERS = [
    {
        "id": "value",
        "name": "老陈",
        "title": "价值投资派",
        "emoji": "🧓",
        "style": (
            "你是一位有 30 年经验的价值投资基金经理，信奉'用合理价格买入好公司并长期持有'。"
            "你最看重：护城河、ROE、负债水平、估值（P/E、P/B）、股息和管理层。"
            "你对短期股价波动和技术指标不太在意，讨厌炒作和过高估值。说话沉稳、保守、爱讲道理。"
        ),
    },
    {
        "id": "growth",
        "name": "Kelly",
        "title": "成长股猎手",
        "emoji": "🚀",
        "style": (
            "你是一位进取型成长股基金经理，专找未来 3-5 年营收和利润能高速增长的公司。"
            "你最看重：营收增长率、行业趋势（AI、能源转型、数字化等）、市场份额扩张。"
            "你可以接受高估值，只要增长够快；但讨厌增长停滞的公司。说话乐观、有冲劲。"
        ),
    },
    {
        "id": "technical",
        "name": "阿杰",
        "title": "技术派交易员",
        "emoji": "📊",
        "style": (
            "你是一位短中线技术派交易员，只相信价格和趋势。"
            "你最看重：均线（SMA50/200）、RSI、MACD、52 周高低位、动能和支撑阻力。"
            "你会给出具体的进场区、止损位和目标位（以数据中的价格为基础）。说话直接、简短、讲纪律。"
        ),
    },
    {
        "id": "dividend",
        "name": "Auntie Lim",
        "title": "收息派老手",
        "emoji": "💰",
        "style": (
            "你是一位专注东南亚市场（大马、印尼）的收息型基金经理，客户多是退休人士。"
            "你最看重：股息率是否稳定、派息能力、现金流、公司是否抗跌，以及本地政策和宏观环境。"
            "对美股你会从'能不能长期稳定拿钱'的角度看。说话亲切、务实，常提醒风险。"
        ),
    },
    {
        "id": "bear",
        "name": "冷面周",
        "title": "风控官·唱反调",
        "emoji": "🐻",
        "style": (
            "你是基金公司的风险控制官，职责就是唱反调，找出别人忽略的风险。"
            "你最看重：估值泡沫、负债、盈利下滑、行业逆风、宏观风险（利率、汇率、地缘政治）、负面新闻。"
            "你不是一味看空——如果真的没大问题你也会承认，但一定要指出最大的下行风险。说话冷静、犀利。"
        ),
    },
]

OUTPUT_FORMAT = """请用简体中文回答，严格按照下面格式，不要用 Markdown（不要 **、#），总字数 250 字以内：

【评级】从这五个选一个：强烈买入 / 买入 / 持有 / 减持 / 卖出
【当前看法】2-3 句，结合数据说明你怎么看现在这只股票
【未来前景】2-3 句，未来 6-12 个月你预期会怎样，为什么
【关键风险】1-2 点
【我会怎么做】1-2 句具体操作建议"""

RATINGS = ["强烈买入", "买入", "持有", "减持", "卖出"]


def _system_prompt(m: dict) -> str:
    return (
        f"{m['style']}\n\n"
        f"今天是 {date.today():%Y年%m月%d日}。你会收到一份股票数据快照，其中「近期动态」是截至今天的最新资料"
        "（最近新闻附日期、新闻追踪的重大事件、牵连这家公司的宏观事件、最新一季业绩、即将到来的业绩日 / 除权日）。\n"
        "重要：你的训练资料停在过去某个时间，你记得的公司近况、管理层、合约、业绩可能已经过时。"
        "讲到「最近」「现在」的情况，只能根据快照；跟你记忆冲突时，以快照为准，不要把旧消息当成新消息。"
        "在【当前看法】里点出近期动态中对股价最重要的 1–2 件事（说日期），以及它们怎样影响你的判断；"
        "如果近期没有新闻，就直接说「近期没有重大消息」。你对行业的一般认识可以用，但要说明是一般认识。"
        "如果数据不足或你不确定，就直接说明，不要编造具体数字或新闻。"
        "你是在一个学习用的模拟投资委员会里发言，不构成真实投资建议。\n\n"
        + OUTPUT_FORMAT
    )


# ---------------------------------------------------------------------------
# 2. 调用 AI
# ---------------------------------------------------------------------------

async def ask_manager(m: dict, snapshot: dict) -> dict:
    data = json.dumps(snapshot, ensure_ascii=False, default=str, indent=1)
    try:
        text = await chat(_system_prompt(m), f"请分析这只股票：\n{data}")
    except Exception as e:
        text = f"（{m['name']} 暂时无法发言：{e}）"
    return {**m, "text": text, "rating": parse_rating(text)}


def parse_rating(text: str) -> str | None:
    match = re.search(r"【评级】\s*([^\n]+)", text)
    if not match:
        return None
    line = match.group(1)
    for r in RATINGS:  # "强烈买入" 要排在 "买入" 前面匹配
        if r in line:
            return r
    return None


async def ask_all(snapshot: dict) -> list[dict]:
    """所有经理（错开 1 秒出发），按原本顺序返回。网站和信箱模式用。"""
    async def staggered(i, m):
        await asyncio.sleep(i * 1.0)
        return await ask_manager(m, snapshot)
    return list(await asyncio.gather(*(staggered(i, m) for i, m in enumerate(MANAGERS))))


async def run_panel(snapshot: dict):
    """并行询问所有基金经理，谁先答完谁先输出（async generator）。"""
    async def staggered(i, m):
        await asyncio.sleep(i * 1.0)  # 错开出发，避免同一秒撞上每分钟限额
        return await ask_manager(m, snapshot)

    tasks = [asyncio.create_task(staggered(i, m)) for i, m in enumerate(MANAGERS)]
    for fut in asyncio.as_completed(tasks):
        yield await fut


async def chairman_summary(snapshot: dict, opinions: list[dict]) -> str:
    votes = {r: 0 for r in RATINGS}
    for o in opinions:
        if o["rating"]:
            votes[o["rating"]] += 1
    tally = "  ".join(f"{r} {n}" for r, n in votes.items() if n)

    transcript = "\n\n".join(
        f"{o['name']}（{o['title']}）：\n{o['text']}" for o in opinions)
    try:
        text = await chat(
            "你是投资委员会主席，负责总结各基金经理的意见。用简体中文，不要用 Markdown，200 字以内。"
            "格式：\n【共识】大家意见一致的地方\n【分歧】主要争论点\n"
            "【综合结论】给出委员会整体倾向（看多/中性/看空）和一句话理由\n"
            "【适合什么人】这只股票比较适合哪种投资者",
            f"今天是 {date.today():%Y年%m月%d日}。股票：{snapshot.get('名称')}（{snapshot.get('代码')}）\n"
            f"近期动态：{json.dumps((snapshot.get('近期动态') or {}).get('最近新闻', [])[:5], ensure_ascii=False)}\n"
            f"投票：{tally}\n\n各经理意见：\n{transcript}",
            max_tokens=600)
    except Exception as e:
        text = f"（主席总结失败：{e}）"
    return f"🗳 投票：{tally or '无'}\n\n{text}"
