"""
Discord 舆情监控 Bot — 多服务器共享版

支持功能：
  - 每个服务器独立配置（监控频道、报告频道、汇报周期）
  - 新服务器邀请后自助配置（!setup 引导）
  - SQLite 数据库存储所有服务器配置
  - 每日自动生成舆情报告 + AI 情感分析
  - 手动触发报告
  - 斜杠命令支持
  - 仅管理员可修改配置

部署方式：
  1. pip install discord.py openai python-dotenv
  2. 修改下方配置区的 TOKEN 和 AI_API_KEY
  3. python public_sentiment_bot.py
  4. 把公开邀请链接分享给其他人

分享方式：
  - 生成公开 OAuth2 链接，别人点击即可邀请到自己的服务器
  - 邀请后服务器管理员运行 !setup 完成配置
"""

import os
import json
import sqlite3
import threading
import discord
from http.server import HTTPServer, BaseHTTPRequestHandler
from discord.ext import commands, tasks
from dotenv import load_dotenv
from datetime import datetime, timedelta

# 加载环境变量（优先读 Render Secret Files 挂载的文件；本地开发读 .env）
for _secret_path in ["/etc/secrets/.env", "/etc/secrets/app.env"]:
    if os.path.exists(_secret_path):
        load_dotenv(_secret_path)
        break
else:
    load_dotenv()

# ==================== 配置区 ====================

# --- 基础配置（从 .env 文件或环境变量读取） ---
TOKEN = os.getenv("DISCORD_TOKEN")
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY")

# 详细诊断：告诉我们 Token 到底有没有读进来
print("=" * 60)
print("🔍 [诊断] 环境变量检查")
print(f"   DISCORD_TOKEN (env): {'已设置' if os.getenv('DISCORD_TOKEN') else '未设置'}")
print(f"   OPENAI_API_KEY (env): {'已设置' if os.getenv('OPENAI_API_KEY') else '未设置'}")
print(f"   /etc/secrets/.env 存在: {os.path.exists('/etc/secrets/.env')}")
print(f"   /etc/secrets/app.env 存在: {os.path.exists('/etc/secrets/app.env')}")
print(f"   本地 .env 存在: {os.path.exists('.env')}")
print(f"   TOKEN 最终值长度: {len(TOKEN) if TOKEN else 0}")
print(f"   当前工作目录: {os.getcwd()}")
print(f"   当前目录文件: {os.listdir('.')[:10]}")
print("=" * 60)

if not TOKEN:
    raise ValueError("DISCORD_TOKEN 未设置 - 请在 Render 配置 Secret File (env file)")
if not OPENAI_API_KEY:
    raise ValueError("OPENAI_API_KEY 未设置 - 请在 Render 配置 Secret File")

print(f"  ✅ DISCORD_TOKEN 已加载 (长度: {len(TOKEN)})")
print(f"  ✅ OPENAI_API_KEY 已加载 (长度: {len(OPENAI_API_KEY)})")

# --- AI 服务商配置 ---
AI_PROVIDER = "siliconflow"
AI_CONFIGS = {
    "openai":      {"base_url": "https://api.openai.com/v1",                                "model": "gpt-4o-mini"},
    "groq":        {"base_url": "https://api.groq.com/openai/v1",                           "model": "llama-3.3-70b-versatile"},
    "gemini":      {"base_url": "https://generativelanguage.googleapis.com/v1beta/openai/", "model": "gemini-2.0-flash"},
    "siliconflow": {"base_url": "https://api.siliconflow.cn/v1",                            "model": "Qwen/Qwen2.5-72B-Instruct"},
    "deepseek":    {"base_url": "https://api.deepseek.com/v1",                              "model": "deepseek-chat"},
    "openrouter":  {"base_url": "https://openrouter.ai/api/v1",                             "model": "deepseek/deepseek-chat-v3.1:free"},
}
_current = AI_CONFIGS.get(AI_PROVIDER, AI_CONFIGS["siliconflow"])
AI_BASE_URL = _current["base_url"]
AI_MODEL = _current["model"]

# --- 全局默认设置 ---
DEFAULT_MAX_MESSAGES = 100       # 每频道每次采集消息上限
DEFAULT_REPORT_INTERVAL = 24     # 默认汇报周期（小时）
MAX_MONITOR_CHANNELS = 5         # 每个服务器最多监控几个频道

# --- 数据库 ---
DB_PATH = os.getenv("DB_PATH", os.path.join(os.path.dirname(os.path.abspath(__file__)), "sentiment_bot.db"))

# 忽略的消息前缀（命令消息不参与分析）
IGNORE_PREFIXES = ("!", "/")

# ==================== 以下为代码逻辑 ====================

intents = discord.Intents.default()
intents.message_content = True
intents.members = True

bot = commands.Bot(command_prefix='!', intents=intents, help_command=None)


# ==================== 数据库操作 ====================

def init_db():
    """初始化数据库，创建配置表"""
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute("""
        CREATE TABLE IF NOT EXISTS guild_configs (
            guild_id        INTEGER PRIMARY KEY,
            guild_name      TEXT,
            report_channel  INTEGER,
            report_hour     INTEGER DEFAULT 9,
            report_interval INTEGER DEFAULT 24,
            max_messages    INTEGER DEFAULT 100,
            is_active       INTEGER DEFAULT 1,
            created_at      TEXT,
            updated_at      TEXT
        )
    """)
    c.execute("""
        CREATE TABLE IF NOT EXISTS monitor_channels (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            guild_id        INTEGER,
            channel_id      INTEGER,
            channel_name    TEXT,
            added_at        TEXT,
            UNIQUE(guild_id, channel_id)
        )
    """)
    conn.commit()
    conn.close()
    print(f"  📁 数据库: {DB_PATH}")


def get_guild_config(guild_id):
    """获取某个服务器的配置"""
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute("SELECT * FROM guild_configs WHERE guild_id = ?", (guild_id,))
    row = c.fetchone()
    conn.close()
    if not row:
        return None
    return {
        "guild_id": row[0],
        "guild_name": row[1],
        "report_channel": row[2],
        "report_hour": row[3],
        "report_interval": row[4],
        "max_messages": row[5],
        "is_active": bool(row[6]),
    }


def save_guild_config(guild_id, guild_name, report_channel=None, report_hour=9, report_interval=24, max_messages=100):
    """保存或更新服务器配置"""
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    now = datetime.now().isoformat()
    c.execute("""
        INSERT INTO guild_configs (guild_id, guild_name, report_channel, report_hour, report_interval, max_messages, is_active, created_at, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, 1, ?, ?)
        ON CONFLICT(guild_id) DO UPDATE SET
            guild_name = excluded.guild_name,
            report_channel = COALESCE(excluded.report_channel, guild_configs.report_channel),
            report_hour = COALESCE(excluded.report_hour, guild_configs.report_hour),
            report_interval = COALESCE(excluded.report_interval, guild_configs.report_interval),
            max_messages = COALESCE(excluded.max_messages, guild_configs.max_messages),
            updated_at = excluded.updated_at
    """, (guild_id, guild_name, report_channel, report_hour, report_interval, max_messages, now, now))
    conn.commit()
    conn.close()


def add_monitor_channel(guild_id, channel_id, channel_name):
    """添加监控频道"""
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    # 检查是否超过上限
    c.execute("SELECT COUNT(*) FROM monitor_channels WHERE guild_id = ?", (guild_id,))
    count = c.fetchone()[0]
    if count >= MAX_MONITOR_CHANNELS:
        conn.close()
        return False, f"每个服务器最多监控 {MAX_MONITOR_CHANNELS} 个频道"
    try:
        c.execute("""
            INSERT INTO monitor_channels (guild_id, channel_id, channel_name, added_at)
            VALUES (?, ?, ?, ?)
        """, (guild_id, channel_id, channel_name, datetime.now().isoformat()))
        conn.commit()
        conn.close()
        return True, "添加成功"
    except sqlite3.IntegrityError:
        conn.close()
        return False, "该频道已在监控列表中"


def remove_monitor_channel(guild_id, channel_id):
    """移除监控频道"""
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute("DELETE FROM monitor_channels WHERE guild_id = ? AND channel_id = ?", (guild_id, channel_id))
    deleted = c.rowcount
    conn.commit()
    conn.close()
    return deleted > 0


def get_monitor_channels(guild_id):
    """获取某个服务器的所有监控频道"""
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute("SELECT channel_id, channel_name FROM monitor_channels WHERE guild_id = ?", (guild_id,))
    rows = c.fetchall()
    conn.close()
    return [{"channel_id": r[0], "channel_name": r[1]} for r in rows]


def get_all_active_guilds():
    """获取所有已配置且激活的服务器"""
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute("SELECT guild_id, guild_name, report_channel, report_hour, report_interval, max_messages FROM guild_configs WHERE is_active = 1")
    rows = c.fetchall()
    conn.close()
    return [{"guild_id": r[0], "guild_name": r[1], "report_channel": r[2], "report_hour": r[3], "report_interval": r[4], "max_messages": r[5]} for r in rows]


def set_guild_active(guild_id, active):
    """激活/停用服务器"""
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute("UPDATE guild_configs SET is_active = ?, updated_at = ? WHERE guild_id = ?", (1 if active else 0, datetime.now().isoformat(), guild_id))
    conn.commit()
    conn.close()


# ==================== AI 舆情分析 ====================

def analyze_sentiment(messages_text, channel_name="未命名频道", hours=24):
    """AI 情感分析"""
    try:
        from openai import OpenAI
        client = OpenAI(api_key=OPENAI_API_KEY, base_url=AI_BASE_URL)

        prompt = f"""你是一个专业的社区舆情分析师。以下是 Discord 频道「#{channel_name}」最近 {hours} 小时内的用户聊天记录。
请分析并输出以下内容：

1. **总体情绪**：积极 / 中性 / 消极，给出情绪倾向百分比（如：积极 60%，中性 25%，消极 15%）
2. **热议话题**：列出 3-5 个讨论最多的核心话题，每个话题一句话描述
3. **关键问题**：用户反馈的痛点、抱怨、bug 反馈等负面信息（如果没有则写"无明显负面反馈"）
4. **积极信号**：用户表扬、好评、建设性建议等正面信息（如果没有则写"无明显正面信号"）
5. **今日总结**：用 2-3 句话总结今天这个频道整体情况

请用中文回答，格式清晰，适合直接发布到 Discord 频道。

---聊天记录---
{messages_text}
---记录结束---"""

        response = client.chat.completions.create(
            model=AI_MODEL,
            messages=[
                {"role": "system", "content": "你是一个专业的社区舆情分析师，擅长从用户聊天中提取关键信息、判断情绪倾向。你的分析简洁、准确、有洞察力。"},
                {"role": "user", "content": prompt}
            ],
            max_tokens=1500,
            temperature=0.5,
            frequency_penalty=0.5,
            presence_penalty=0.3
        )
        return response.choices[0].message.content
    except Exception as e:
        print(f"[AI 分析失败] 频道 {channel_name}: {e}")
        return f"AI 分析失败: {e}"


def analyze_overall(all_channel_reports):
    """总体舆情概览"""
    try:
        from openai import OpenAI
        client = OpenAI(api_key=OPENAI_API_KEY, base_url=AI_BASE_URL)

        prompt = f"""以下是各个 Discord 频道的今日舆情分析结果。请生成一个**总体舆情概览**，包括：

1. **全局情绪**：整体社区情绪如何
2. **最值得关注的问题**：跨频道共性问题或紧急问题
3. **社区健康度评分**：给社区整体打分（1-10 分），说明理由
4. **建议行动**：运营团队应该关注什么、做什么

请用中文回答，简洁有力，适合发到 Discord。

---各频道分析---
{all_channel_reports}
---结束---"""

        response = client.chat.completions.create(
            model=AI_MODEL,
            messages=[
                {"role": "system", "content": "你是社区运营总监，负责审阅各频道的舆情报告并给出整体判断和行动建议。"},
                {"role": "user", "content": prompt}
            ],
            max_tokens=800,
            temperature=0.5,
            frequency_penalty=0.5,
            presence_penalty=0.3
        )
        return response.choices[0].message.content
    except Exception as e:
        print(f"[总体分析失败] {e}")
        return f"总体分析失败: {e}"


# ==================== 消息采集 ====================

async def collect_channel_messages(channel, hours=24, limit=100):
    """从指定频道采集最近 N 小时的消息"""
    after = datetime.now() - timedelta(hours=hours)
    messages = []

    async for msg in channel.history(limit=limit, after=after):
        if msg.author.bot:
            continue
        content = msg.content.strip()
        if content.startswith(IGNORE_PREFIXES):
            continue
        if not content:
            continue
        # 过滤太短的消息（少于2个字符）
        if len(content) < 2:
            continue
        # 过滤纯数字/纯符号的消息
        if content.replace(" ", "").isdigit():
            continue
        # 截断过长的单条消息（防止刷屏消息占满上下文）
        if len(content) > 500:
            content = content[:500] + "..."
        time_str = msg.created_at.strftime("%m-%d %H:%M")
        messages.append(f"[{time_str}] {msg.author.display_name}: {content}")

    messages.reverse()

    if not messages:
        return None, 0

    text = "\n".join(messages)
    # 截断总文本长度，防止超出模型上下文窗口
    if len(text) > 3000:
        text = text[:3000] + "\n...(消息过多，已截断)"
    return text, len(messages)


# ==================== 报告生成（按服务器） ====================

async def generate_guild_report(guild_id, guild_config):
    """
    为单个服务器生成完整舆情报告
    """
    monitor_channels = get_monitor_channels(guild_id)
    if not monitor_channels:
        return None, "该服务器尚未配置监控频道"

    report_sections = []
    all_analysis = ""
    hours = guild_config.get("report_interval", 24)
    max_msgs = guild_config.get("max_messages", 100)

    for mc in monitor_channels:
        channel = bot.get_channel(mc["channel_id"])
        if not channel:
            report_sections.append(f"⚠️ 找不到频道 #{mc['channel_name']} (ID: {mc['channel_id']})，可能已被删除")
            continue

        print(f"  [采集] {guild_config['guild_name']} / #{channel.name} ...")
        messages_text, msg_count = await collect_channel_messages(channel, hours=hours, limit=max_msgs)

        if msg_count == 0:
            report_sections.append(f"📊 **#{channel.name}** — 最近 {hours}h 无有效消息")
            continue

        print(f"  [分析] #{channel.name} ({msg_count} 条消息)")
        analysis = analyze_sentiment(messages_text, channel.name, hours=hours)
        report_sections.append(f"📊 **#{channel.name}** ({msg_count} 条消息)\n{analysis}")
        all_analysis += f"\n\n频道 #{channel.name}:\n{analysis}"

    if all_analysis:
        print(f"  [生成] {guild_config['guild_name']} 总体概览 ...")
        overall = analyze_overall(all_analysis)
        report_sections.insert(0, f"📈 **总体舆情概览**\n{overall}")

    full_report = "\n\n" + ("─" * 40) + "\n\n".join(report_sections)
    return full_report, None


def split_text(text, max_length=1800):
    """将长文本拆分为 Discord 消息段"""
    if len(text) <= max_length:
        return [text]

    chunks = []
    current = ""

    for line in text.split("\n"):
        if len(current) + len(line) + 1 > max_length:
            if current:
                chunks.append(current)
            current = line
        else:
            current += "\n" + line if current else line

    if current:
        chunks.append(current)

    return chunks


async def send_report_to_channel(channel, report, title_prefix="舆情日报"):
    """将报告分段发送到指定频道"""
    chunks = split_text(report, 1800)
    now = datetime.now()

    for i, chunk in enumerate(chunks):
        embed = discord.Embed(
            title=f"📊 {title_prefix} - {now.strftime('%m月%d日')}" if i == 0 else None,
            description=chunk,
            color=discord.Color.blue() if i == 0 else discord.Color.dark_blue(),
            timestamp=now
        )
        embed.set_footer(text=f"自动生成 | {AI_PROVIDER} | 第 {i+1}/{len(chunks)} 段")
        await channel.send(embed=embed)

    return len(chunks)


# ==================== Bot 事件 ====================

@bot.event
async def on_ready():
    print(f"{'='*55}")
    print(f"  ✅ {bot.user} 已上线！（舆情监控 Bot · 多服务器版）")
    print(f"  📡 所在服务器: {len(bot.guilds)} 个")

    # 更新全局状态（健康检查端点读取）
    guilds_info = []
    for guild in bot.guilds:
        config = get_guild_config(guild.id)
        status = "✅ 已配置" if config and config["report_channel"] else "❌ 未配置"
        monitor_count = len(get_monitor_channels(guild.id))
        print(f"     - {guild.name} (ID: {guild.id}) [{status}] 监控 {monitor_count} 个频道")
        guilds_info.append({
            "name": guild.name,
            "configured": bool(config and config["report_channel"]),
            "channels": monitor_count,
        })

    bot_status["online"] = True
    bot_status["guild_count"] = len(bot.guilds)
    bot_status["guilds"] = guilds_info
    bot_status["start_time"] = bot_status["start_time"] or datetime.now()

    print(f"  🔌 AI 服务商: {AI_PROVIDER} (模型: {AI_MODEL})")
    print(f"  📁 数据库: {DB_PATH}")
    print(f"{'='*55}")

    try:
        synced = await bot.tree.sync()
        print(f"  ✅ 已同步 {len(synced)} 个斜杠命令")
    except Exception as e:
        print(f"  ⚠️ 斜杠命令同步失败: {e}")

    # 启动定时任务
    if not hourly_check.is_running():
        hourly_check.start()
        print(f"  ⏰ 定时检查任务已启动（每小时检查一次）")


@bot.event
async def on_guild_join(guild):
    """Bot 被邀请到新服务器时的欢迎消息"""
    print(f"\n  🎉 新服务器加入: {guild.name} (ID: {guild.id})")

    # 在数据库中创建初始记录
    save_guild_config(guild.id, guild.name)

    # 找一个能发消息的频道发欢迎语
    welcome_channel = None
    for channel in guild.text_channels:
        if channel.permissions_for(guild.me).send_messages:
            welcome_channel = channel
            break

    if welcome_channel:
        embed = discord.Embed(
            title="👋 你好！我是舆情监控 Bot",
            description=(
                "感谢邀请！我可以每天自动为你生成服务器舆情报告，包括：\n"
                "• 各频道情绪分析（积极/中性/消极）\n"
                "• 热议话题总结\n"
                "• 关键问题预警\n"
                "• 社区健康度评分\n\n"
                "**配置只需 3 步：**\n\n"
                "**第 1 步** — 设置报告发送频道：\n"
                "```\n!setreport\n```\n"
                "（在你希望接收报告的频道里输入此命令）\n\n"
                "**第 2 步** — 添加要监控的频道：\n"
                "```\n!monitor #频道名\n```\n"
                "（可以添加多个，最多 5 个）\n\n"
                "**第 3 步** — 查看配置：\n"
                "```\n!config\n```\n\n"
                "配置完成后，我会每天自动生成舆情报告！\n"
                "输入 `!help_bot` 查看所有命令。"
            ),
            color=discord.Color.green(),
            timestamp=datetime.now()
        )
        embed.set_footer(text="舆情监控 Bot | 仅管理员可修改配置")
        await welcome_channel.send(embed=embed)


@bot.event
async def on_guild_remove(guild):
    """Bot 被移出服务器"""
    print(f"\n  👋 服务器移除: {guild.name} (ID: {guild.id})")
    set_guild_active(guild.id, False)


@bot.event
async def on_disconnect():
    """Bot 断开连接时更新状态"""
    bot_status["online"] = False
    print(f"\n  ⚠️ Bot 断开连接，等待重连...")


# ==================== 定时任务 ====================

@tasks.loop(hours=1)
async def hourly_check():
    """
    每小时检查一次，看哪些服务器到了该发报告的时间。
    用每小时检查代替固定间隔，避免重启后计时重置。
    """
    now = datetime.now()
    current_hour = now.hour
    print(f"\n  ⏰ 定时检查 {now.strftime('%Y-%m-%d %H:%M')} — 当前小时: {current_hour}")

    active_guilds = get_all_active_guilds()

    for guild_config in active_guilds:
        report_hour = guild_config.get("report_hour", 9)
        report_channel_id = guild_config.get("report_channel")

        if current_hour != report_hour:
            continue

        if not report_channel_id:
            continue

        report_channel = bot.get_channel(report_channel_id)
        if not report_channel:
            print(f"  [跳过] {guild_config['guild_name']}: 报告频道找不到")
            continue

        print(f"\n{'='*55}")
        print(f"  📋 开始为 [{guild_config['guild_name']}] 生成舆情报告")
        print(f"{'='*55}")

        await report_channel.send(f"📋 **{guild_config['guild_name']}** 舆情报告生成中... ({now.strftime('%Y-%m-%d %H:%M')})")

        report, error = await generate_guild_report(guild_config["guild_id"], guild_config)

        if error:
            await report_channel.send(f"⚠️ {error}，请使用 `!monitor #频道名` 添加监控频道")
            continue

        if report:
            chunks_sent = await send_report_to_channel(report_channel, report, title_prefix=f"{guild_config['guild_name']} 舆情日报")
            print(f"  ✅ {guild_config['guild_name']} 报告已发送 ({chunks_sent} 段)")
        else:
            await report_channel.send("⚠️ 无法生成报告，请检查监控频道是否配置正确")


@hourly_check.before_loop
async def before_hourly_check():
    await bot.wait_until_ready()


# ==================== 命令：!setup（引导配置） ====================

@bot.command(name='setup')
@commands.has_permissions(manage_guild=True)
async def cmd_setup(ctx):
    """配置引导"""
    guild = ctx.guild
    save_guild_config(guild.id, guild.name, report_channel=ctx.channel.id)

    embed = discord.Embed(
        title="🛠️ 舆情 Bot 配置引导",
        description=(
            f"**当前报告频道已设为：#{ctx.channel.name}** ✅\n\n"
            "接下来请添加要监控的频道：\n"
            "```\n!monitor #频道名\n```\n\n"
            "例如：\n"
            "```\n!monitor #闲聊\n!monitor #反馈\n```\n\n"
            "其他可选设置：\n"
            "• `!setreport` — 在哪个频道输入，报告就发到哪个频道\n"
            "• `!settime 9` — 设置每天几点发报告（24小时制，默认 9 点）\n"
            "• `!config` — 查看当前配置\n"
            "• `!listchannels` — 列出所有频道和 ID"
        ),
        color=discord.Color.green(),
        timestamp=datetime.now()
    )
    await ctx.send(embed=embed)


# ==================== 命令：!setreport（设置报告频道） ====================

@bot.command(name='setreport')
@commands.has_permissions(manage_guild=True)
async def cmd_setreport(ctx):
    """设置当前频道为报告输出频道"""
    guild = ctx.guild
    save_guild_config(guild.id, guild.name, report_channel=ctx.channel.id)

    embed = discord.Embed(
        title="✅ 报告频道已设置",
        description=f"每日舆情报告将发送到 #{ctx.channel.name}",
        color=discord.Color.green()
    )
    await ctx.send(embed=embed)


# ==================== 命令：!monitor（添加/移除监控频道） ====================

@bot.command(name='monitor')
@commands.has_permissions(manage_guild=True)
async def cmd_monitor(ctx, action=None, channel: discord.TextChannel = None):
    """
    添加或移除监控频道
    用法：
      !monitor add #频道名   — 添加监控
      !monitor remove #频道名 — 移除监控
      !monitor list          — 查看监控列表
    """
    if action is None:
        await ctx.send("用法：`!monitor add #频道名` / `!monitor remove #频道名` / `!monitor list`")
        return

    guild = ctx.guild

    if action == "list":
        channels = get_monitor_channels(guild.id)
        if not channels:
            await ctx.send("📋 当前没有监控任何频道。使用 `!monitor add #频道名` 添加。")
            return
        lines = [f"👁️ #{c['channel_name']} (ID: `{c['channel_id']}`)" for c in channels]
        embed = discord.Embed(
            title=f"📋 监控频道列表 ({len(channels)}/{MAX_MONITOR_CHANNELS})",
            description="\n".join(lines),
            color=discord.Color.teal()
        )
        await ctx.send(embed=embed)
        return

    if channel is None:
        await ctx.send("请指定频道，例如：`!monitor add #频道名`")
        return

    if action == "add":
        success, msg = add_monitor_channel(guild.id, channel.id, channel.name)
        if success:
            embed = discord.Embed(
                title="✅ 监控频道已添加",
                description=f"已开始监控 #{channel.name}\n\n使用 `!config` 查看完整配置\n使用 `!report` 立即测试一次",
                color=discord.Color.green()
            )
            await ctx.send(embed=embed)
        else:
            await ctx.send(f"❌ {msg}")

    elif action == "remove":
        removed = remove_monitor_channel(guild.id, channel.id)
        if removed:
            await ctx.send(f"✅ 已移除监控频道 #{channel.name}")
        else:
            await ctx.send(f"❌ #{channel.name} 不在监控列表中")

    else:
        await ctx.send("用法：`!monitor add #频道名` / `!monitor remove #频道名` / `!monitor list`")


# ==================== 命令：!settime（设置报告时间） ====================

@bot.command(name='settime')
@commands.has_permissions(manage_guild=True)
async def cmd_settime(ctx, hour: int):
    """
    设置每天几点发送报告
    用法：!settime 9  （每天早上 9 点）
    """
    if hour < 0 or hour > 23:
        await ctx.send("❌ 请输入 0-23 之间的数字（24小时制）")
        return

    guild = ctx.guild
    config = get_guild_config(guild.id)
    if config:
        save_guild_config(guild.id, guild.name, report_channel=config["report_channel"], report_hour=hour)
    else:
        save_guild_config(guild.id, guild.name, report_hour=hour)

    await ctx.send(f"✅ 报告时间已设为每天 {hour:02d}:00\n（下一个整点到达时自动发送）")


# ==================== 命令：!config（查看当前配置） ====================

@bot.command(name='config')
@commands.has_permissions(manage_guild=True)
async def cmd_config(ctx):
    """查看当前服务器的配置"""
    guild = ctx.guild
    config = get_guild_config(guild.id)
    monitor_channels = get_monitor_channels(guild.id)

    if not config:
        await ctx.send("❌ 尚未配置。请输入 `!setup` 开始配置。")
        return

    report_ch = bot.get_channel(config["report_channel"]) if config["report_channel"] else None
    report_ch_name = f"#{report_ch.name}" if report_ch else "❌ 未设置"

    monitor_lines = []
    for mc in monitor_channels:
        ch = bot.get_channel(mc["channel_id"])
        name = f"#{ch.name}" if ch else f"❌ {mc['channel_name']} (已删除)"
        monitor_lines.append(f"👁️ {name}")

    if not monitor_lines:
        monitor_lines = ["无监控频道，使用 `!monitor add #频道名` 添加"]

    embed = discord.Embed(
        title=f"⚙️ {guild.name} 配置",
        color=discord.Color.blue(),
        timestamp=datetime.now()
    )
    embed.add_field(name="📝 报告频道", value=report_ch_name, inline=False)
    embed.add_field(name="⏰ 报告时间", value=f"每天 {config['report_hour']:02d}:00", inline=True)
    embed.add_field(name="📊 监控频道", value=f"{len(monitor_channels)}/{MAX_MONITOR_CHANNELS}", inline=True)
    embed.add_field(name="📦 采集上限", value=f"每频道 {config['max_messages']} 条", inline=True)
    embed.add_field(name="📋 监控列表", value="\n".join(monitor_lines), inline=False)
    embed.set_footer(text="仅管理员可修改配置")

    await ctx.send(embed=embed)


# ==================== 命令：!report（手动触发报告） ====================

@bot.command(name='report')
async def cmd_report(ctx):
    """手动触发一次舆情报告"""
    guild = ctx.guild
    config = get_guild_config(guild.id)

    if not config:
        await ctx.send("❌ 尚未配置。请管理员输入 `!setup` 开始配置。")
        return

    monitor_channels = get_monitor_channels(guild.id)
    if not monitor_channels:
        await ctx.send("❌ 尚未添加监控频道。请管理员输入 `!monitor add #频道名` 添加。")
        return

    await ctx.send("📋 正在生成舆情报告，请稍等...")

    report, error = await generate_guild_report(guild.id, {
        "guild_id": guild.id,
        "guild_name": guild.name,
        "report_interval": config["report_interval"],
        "max_messages": config["max_messages"],
    })

    if error:
        await ctx.send(f"❌ {error}")
        return

    if report:
        chunks = await send_report_to_channel(ctx.channel, report, title_prefix=f"{guild.name} 舆情报告（手动）")
        await ctx.send(f"✅ 报告已生成（{chunks} 段）")
    else:
        await ctx.send("⚠️ 无法生成报告")


# ==================== 命令：!sentiment（快速分析当前频道） ====================

@bot.command(name='sentiment')
async def cmd_sentiment(ctx, hours: int = 24):
    """快速分析当前频道的舆情。用法: !sentiment 或 !sentiment 6"""
    await ctx.send(f"⏳ 正在分析 #{ctx.channel.name} 最近 {hours} 小时的消息...")

    messages_text, msg_count = await collect_channel_messages(ctx.channel, hours=hours)

    if msg_count == 0:
        await ctx.send(f"📭 最近 {hours} 小时内没有有效消息可分析。")
        return

    analysis = analyze_sentiment(messages_text, ctx.channel.name, hours=hours)

    chunks = split_text(f"📊 **#{ctx.channel.name}** ({msg_count} 条消息)\n{analysis}", 1800)
    for chunk in chunks:
        embed = discord.Embed(
            description=chunk,
            color=discord.Color.orange(),
            timestamp=datetime.now()
        )
        embed.set_footer(text=f"快速分析 | {msg_count} 条消息 | {hours}h")
        await ctx.send(embed=embed)


# ==================== 命令：!listchannels（列出频道） ====================

@bot.command(name='listchannels')
async def cmd_listchannels(ctx):
    """列出当前服务器所有频道"""
    guild = ctx.guild
    monitor_channels = get_monitor_channels(guild.id)
    monitor_ids = [mc["channel_id"] for mc in monitor_channels]

    embed = discord.Embed(
        title="📋 服务器频道列表",
        color=discord.Color.teal(),
        timestamp=datetime.now()
    )

    categories = {}
    for channel in guild.text_channels:
        cat_name = channel.category.name if channel.category else "未分类"
        if cat_name not in categories:
            categories[cat_name] = []
        categories[cat_name].append(channel)

    for cat_name, channels in categories.items():
        lines = []
        for ch in channels:
            is_monitoring = "👁️" if ch.id in monitor_ids else "   "
            lines.append(f"{is_monitoring} #{ch.name} → `{ch.id}`")
        embed.add_field(name=f"📁 {cat_name}", value="\n".join(lines), inline=False)

    embed.set_footer(text="👁️ = 正在监控 | 管理员用 !monitor add #频道名 添加监控")
    await ctx.send(embed=embed)


# ==================== 命令：!help_bot（帮助） ====================

@bot.command(name='help_bot')
async def cmd_help(ctx):
    """显示所有命令"""
    is_admin = ctx.author.guild_permissions.administrator

    embed = discord.Embed(
        title="📖 舆情监控 Bot 命令列表",
        color=discord.Color.purple(),
        timestamp=datetime.now()
    )

    embed.add_field(
        name="📋 所有人可用",
        value=(
            "`!report` — 手动生成舆情报告\n"
            "`!sentiment` — 分析当前频道最近 24h 舆情\n"
            "`!sentiment 6` — 分析最近 6 小时\n"
            "`!listchannels` — 列出服务器所有频道\n"
            "`!help_bot` — 显示此帮助"
        ),
        inline=False
    )

    if is_admin:
        embed.add_field(
            name="🔒 仅管理员",
            value=(
                "`!setup` — 配置引导（在报告频道里输入）\n"
                "`!setreport` — 设置当前频道为报告输出频道\n"
                "`!monitor add #频道名` — 添加监控频道\n"
                "`!monitor remove #频道名` — 移除监控频道\n"
                "`!monitor list` — 查看监控列表\n"
                "`!settime 9` — 设置每天几点发报告（0-23）\n"
                "`!config` — 查看当前配置"
            ),
            inline=False
        )

    embed.set_footer(text=f"AI 服务商: {AI_PROVIDER} | 每天 {get_guild_config(ctx.guild.id)['report_hour'] if get_guild_config(ctx.guild.id) else 9:02d}:00 自动发报告")
    await ctx.send(embed=embed)


# ==================== 斜杠命令 ====================

@bot.tree.command(name="report", description="手动生成舆情报告")
async def slash_report(interaction: discord.Interaction):
    await interaction.response.defer()
    guild = interaction.guild
    config = get_guild_config(guild.id)

    if not config:
        await interaction.followup.send("❌ 尚未配置。请管理员输入 `!setup` 开始配置。")
        return

    monitor_channels = get_monitor_channels(guild.id)
    if not monitor_channels:
        await interaction.followup.send("❌ 尚未添加监控频道。请管理员输入 `!monitor add #频道名` 添加。")
        return

    report, error = await generate_guild_report(guild.id, {
        "guild_id": guild.id,
        "guild_name": guild.name,
        "report_interval": config["report_interval"],
        "max_messages": config["max_messages"],
    })

    if error:
        await interaction.followup.send(f"❌ {error}")
        return

    if report:
        chunks = split_text(report, 1800)
        for i, chunk in enumerate(chunks):
            embed = discord.Embed(
                title=f"📊 舆情报告 - {datetime.now().strftime('%m月%d日 %H:%M')}" if i == 0 else None,
                description=chunk,
                color=discord.Color.purple(),
                timestamp=datetime.now()
            )
            embed.set_footer(text=f"斜杠命令 | 第 {i+1}/{len(chunks)} 段")
            await interaction.followup.send(embed=embed)


@bot.tree.command(name="config", description="查看当前配置（管理员）")
async def slash_config(interaction: discord.Interaction):
    if not interaction.user.guild_permissions.administrator:
        await interaction.response.send_message("❌ 仅管理员可使用此命令", ephemeral=True)
        return

    guild = interaction.guild
    config = get_guild_config(guild.id)
    monitor_channels = get_monitor_channels(guild.id)

    if not config:
        await interaction.response.send_message("❌ 尚未配置。请输入 `!setup` 开始配置。")
        return

    report_ch = bot.get_channel(config["report_channel"]) if config["report_channel"] else None
    report_ch_name = f"#{report_ch.name}" if report_ch else "❌ 未设置"

    embed = discord.Embed(title=f"⚙️ {guild.name} 配置", color=discord.Color.blue(), timestamp=datetime.now())
    embed.add_field(name="📝 报告频道", value=report_ch_name, inline=False)
    embed.add_field(name="⏰ 报告时间", value=f"每天 {config['report_hour']:02d}:00", inline=True)
    embed.add_field(name="📊 监控频道", value=f"{len(monitor_channels)}/{MAX_MONITOR_CHANNELS}", inline=True)
    await interaction.response.send_message(embed=embed)


@bot.tree.command(name="channels", description="列出所有频道和监控状态")
async def slash_channels(interaction: discord.Interaction):
    await interaction.response.defer()
    guild = interaction.guild
    monitor_channels = get_monitor_channels(guild.id)
    monitor_ids = [mc["channel_id"] for mc in monitor_channels]

    embed = discord.Embed(title="📋 频道列表", color=discord.Color.teal())
    for channel in guild.text_channels:
        is_mon = "👁️" if channel.id in monitor_ids else "   "
        embed.add_field(
            name=f"{is_mon} #{channel.name}",
            value=f"ID: `{channel.id}`",
            inline=True
        )
    await interaction.followup.send(embed=embed)


@bot.tree.command(name="help", description="查看帮助")
async def slash_help(interaction: discord.Interaction):
    is_admin = interaction.user.guild_permissions.administrator
    embed = discord.Embed(title="📖 舆情监控 Bot 帮助", color=discord.Color.purple(), timestamp=datetime.now())
    embed.add_field(
        name="📋 所有人可用",
        value="`!report` / `!sentiment` / `!listchannels` / `!help_bot`\n`/report` / `/channels` / `/config` / `/help`",
        inline=False
    )
    if is_admin:
        embed.add_field(
            name="🔒 管理员",
            value="`!setup` / `!setreport` / `!monitor add #频道` / `!monitor remove #频道` / `!settime 9` / `!config`",
            inline=False
        )
    await interaction.response.send_message(embed=embed)


# ==================== 健康检查服务器 ====================

# 全局运行状态（供健康检查端点读取）
bot_status = {
    "online": False,
    "guild_count": 0,
    "guilds": [],
    "start_time": None,
    "last_check": None,
    "ai_provider": AI_PROVIDER,
    "ai_model": AI_MODEL,
}


class HealthCheckHandler(BaseHTTPRequestHandler):
    """HTTP 请求处理器 — 提供 /health 和 /status 端点"""

    def do_GET(self):
        if self.path in ('/', '/health'):
            code = 200 if bot_status["online"] else 503
            self._send_json(code, {
                "status": "healthy" if bot_status["online"] else "starting",
                "bot_online": bot_status["online"],
                "guild_count": bot_status["guild_count"],
                "ai_provider": bot_status["ai_provider"],
                "uptime": str(datetime.now() - bot_status["start_time"]) if bot_status["start_time"] else "—",
            })
        elif self.path == '/status':
            self._send_json(200, {
                **bot_status,
                "guilds": [
                    {"name": g["name"], "configured": g["configured"], "channels": g["channels"]}
                    for g in bot_status["guilds"]
                ],
            })
        else:
            self._send_json(404, {"error": "not found"})

    def _send_json(self, code, data):
        body = json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass  # 静默 HTTP 日志，避免刷屏


def start_health_server():
    """在后台线程启动 HTTP 健康检查服务"""
    port = int(os.getenv("PORT", 10000))
    try:
        server = HTTPServer(("0.0.0.0", port), HealthCheckHandler)
        print(f"  🏥 健康检查服务: http://0.0.0.0:{port}/health")
        server.serve_forever()
    except Exception as e:
        print(f"  ⚠️ 健康检查服务启动失败: {e}")


# ==================== 错误处理 ====================

@bot.event
async def on_command_error(ctx, error):
    """命令错误处理 — 给用户明确反馈而不是静默忽略"""
    if isinstance(error, commands.MissingPermissions):
        missing = error.missing_permissions if hasattr(error, 'missing_permissions') else []
        perm_text = "、".join(missing) if missing else "管理员权限"
        await ctx.send(
            f"❌ **权限不足！**\n"
            f"此命令需要以下权限：**{perm_text}**\n\n"
            f"请让服务器管理员操作，或在 **服务器设置 → 角色** 里给你的角色勾选「管理员」权限。"
        )
    elif isinstance(error, commands.CommandNotFound):
        pass  # 不是有效命令，静默忽略（避免刷屏）
    elif isinstance(error, commands.MissingRequiredArgument):
        await ctx.send(f"❌ 参数不完整！正确用法请输入 `!help_bot` 查看帮助。")
    else:
        print(f"[命令错误] {ctx.command}: {error}")
        await ctx.send(f"❌ 命令执行出错：{error}")


# ==================== 启动 ====================

if __name__ == "__main__":
    init_db()

    # 启动健康检查 HTTP 服务（后台守护线程）
    health_thread = threading.Thread(target=start_health_server, daemon=True)
    health_thread.start()

    print(f"\n{'='*55}")
    print(f"  🤖 舆情监控 Bot（多服务器共享版）")
    print(f"  🔌 AI: {AI_PROVIDER} ({AI_MODEL})")
    print(f"  ⏰ 每小时检查各服务器报告时间")
    print(f"  📊 每服务器最多监控 {MAX_MONITOR_CHANNELS} 个频道")
    print(f"{'='*55}\n")
    bot.run(TOKEN, reconnect=True)
