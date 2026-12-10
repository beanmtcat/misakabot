"""Snarky dark-humor daily check-in replies for allowed Telegram groups."""

from __future__ import annotations

import hashlib
import html
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from time import monotonic
from zoneinfo import ZoneInfo

_WAKE_PREFIX_RE = re.compile(r"^\s*猫猫\s*[，,：:！!?？~～\s]*")
_TRAILING_PUNCT = " \t\r\n!！?？.。~～,，·…、;；:："
_PLAIN_CHECKIN_WORDS = frozenset({"签到", "打卡"})
_SLASH_CHECKIN_COMMANDS = frozenset({"签到", "checkin"})


@dataclass(frozen=True)
class CheckinFortune:
    yi: str
    ji: str
    remark: str


@dataclass(frozen=True)
class CheckinOutcome:
    handled: bool
    html: str | None = None
    plain: str | None = None
    is_repeat: bool = False


@dataclass
class _DailyCheckinState:
    date: str
    fortune_index: int
    repeat_replies: int
    last_reply_monotonic: float


# Curated dark-humor "黑心黄历" entries (playful group banter; zero LLM cost).
TOXIC_FORTUNES: tuple[CheckinFortune, ...] = (
    CheckinFortune("加班", "准点下班、幻想调休", "老板刚把你的周末排进了甘特图，签完到赶紧回工位吧。"),
    CheckinFortune("离婚", "查对象手机、翻聊天记录", "民政局今天排队少，建议顺路把婚离了，省得互相折磨。"),
    CheckinFortune("出殡", "出门看黄历、逞强硬撑", "唢呐已经吹到楼下了，你这精气神挺适合直接躺进去的。"),
    CheckinFortune("删库跑路", "敲 rm -rf 前看路径", "今天手气特别适合在生产环境裸奔，记得千万别留备份。"),
    CheckinFortune("原地社死", "在群里发错图、开会忘关麦", "今天你每张一次嘴，都是群友茶余饭后的经典笑料。"),
    CheckinFortune("裸辞", "查看银行卡余额", "反正干着也是给老板换新车，不如今天直接掀桌子。"),
    CheckinFortune("单身到老", "主动搭讪、深夜表白", "月老把你的红线拿去绑大闸蟹了，今天别白费劲了。"),
    CheckinFortune("原价续费传家宝", "蹲闪购、抢特价鸡", "别人抢神机你接盘吃灰机，今天主打一个大冤种。"),
    CheckinFortune("被运营商 QOS", "晚高峰测速、看 4K", "今晚你的延迟比你的人生规划还飘，建议直接拔网线。"),
    CheckinFortune("吃拼好饭窜稀", "点外卖不看评分", "今天肠胃运势大凶，建议直接把工位搬进厕所办公。"),
    CheckinFortune("给甲方当孙子", "反驳需求、讲道理", "“还是用第一版吧”正在路上，提前练好职业假笑。"),
    CheckinFortune("发工资秒光", "打开账单、查信用卡", "钱只是在你卡里中转一下，房东和花呗已经替你签收了。"),
    CheckinFortune("头发掉光", "照镜子、摸发际线", "你现在的发量已经撑不起这么大的野心了。"),
    CheckinFortune("买啥啥降价", "抄底、冲首发", "刚付完尾款明天就腰斩，你是懂反向精准择时的。"),
    CheckinFortune("通宵改 Bug", "周五下午上线", "修好一个冒出三个，今晚服务器和床你只能选一个。"),
    CheckinFortune("被上游拔网线", "炫耀线路稳、吹 SLA", "你刚夸完机房稳如老狗，下一秒监控就给你全线报红。"),
    CheckinFortune("坐反方向地铁", "赶时间、不看站牌", "人生的方向都没找准，坐反两站地铁算什么大事。"),
    CheckinFortune("背黑锅", "留聊天记录、写清楚交接", "这口锅又大又圆，今天正好严丝合缝扣你头上。"),
    CheckinFortune("喝凉水塞牙", "买彩票、碰运气", "就你今天这手气，抽奖保底都能给你抽个谢谢惠顾。"),
    CheckinFortune("被前任拉黑", "深夜发矫情朋友圈", "别视奸人家主页了，人家现在过得比你好多了。"),
    CheckinFortune("电脑蓝屏未保存", "写文档按 Ctrl+S", "写了三小时的方案，马上就能体验一把什么叫四大皆空。"),
    CheckinFortune("相亲被嫌弃", "吹牛、装有钱", "对方还没见面就觉得你配不上，今天别去自取其辱了。"),
    CheckinFortune("被房东涨租", "和中介讲感情", "房东刚算完今年房贷，觉得你钱包还能再榨二两油。"),
    CheckinFortune("点外卖少给筷子", "不备注、相信商家", "不仅少筷子，汤还撒了一半，今天连饭都在针对你。"),
    CheckinFortune("群里装逼翻车", "不懂装懂、硬杠", "话别说太满，五分钟后就有人贴历史截图打你脸。"),
    CheckinFortune("被老板画大饼", "谈涨薪、要年终奖", "今年这饼画得特别大，够你从年初啃到离职。"),
    CheckinFortune("手机砸脸", "躺床上单手刷群", "地心引力今天对你格外偏爱，鼻梁提前做好心理准备。"),
    CheckinFortune("忘关代理跑光流量", "下大文件、刷蓝光", "等会儿收到超额流量账单的时候，记得先深呼吸。"),
    CheckinFortune("当一天冤种", "替人垫钱、帮人擦屁股", "谁让你脸皮薄又嘴笨，今天的脏活累活全归你。"),
    CheckinFortune("原地摆烂", "立 Flag、定年度计划", "反正立了也是三天作废，不如直接躺平省点力气。"),
    CheckinFortune("出门踩狗屎", "穿新白鞋、赶约会", "今天路上的坑都是按你鞋码定制的，走慢点也没用。"),
    CheckinFortune("给灵车小鸡收尸", "不备份数据、迷信低价年付", "商家跑路倒计时已开启，趁还能 SSH 赶紧抢救数据吧。"),
    CheckinFortune("亏钱做慈善", "加杠杆、信内幕消息", "别人进场叫投资，你进场纯属给市场送温暖。"),
    CheckinFortune("被全群嘲笑", "发自拍、晒成绩", "今天群友嘴特别毒，你发什么都能被截成表情包。"),
    CheckinFortune("提前整理浏览器记录", "熬大夜、气急攻心", "也没什么大遗产要交代的，先把历史记录清一下吧。"),
    CheckinFortune("被闹钟背刺", "关掉第一个闹钟再眯五分钟", "睁眼就是迟到半小时，全勤奖已经提前和你告别了。"),
)

REPEAT_CHECKIN_ROASTS: tuple[str, ...] = (
    "今天已经签过了，再刷也不会把「今日宜{yi}」刷成中彩票。",
    "别摁了，今天签过了。你今天的命格是「宜{yi}」，重开也改不了。",
    "一天签八百回是想领全勤奖吗？今日依旧宜{yi}，请认命。",
    "签过了，别在这刷存在感了，赶紧去落实你的「今日宜{yi}」吧。",
    "重复签到无效，但成功触发追加诅咒：今日双倍宜{yi}。",
    "今天已经签过到了，手这么闲不如去把「今日宜{yi}」办了。",
)


def is_checkin_trigger(text: str, *, bot_username: str | None = None) -> bool:
    """Match exact check-in messages without false positives in normal chat."""
    candidate = text.strip()
    if not candidate:
        return False

    if bot_username:
        mention_re = re.compile(
            rf"(?:^|\s)@{re.escape(bot_username)}(?=$|[\s{re.escape(_TRAILING_PUNCT)}])",
            re.IGNORECASE,
        )
        if not candidate.startswith("/"):
            candidate = mention_re.sub(" ", candidate).strip()

    if candidate.startswith("/"):
        stripped = candidate.rstrip(_TRAILING_PUNCT).strip()
        if any(ch.isspace() for ch in stripped):
            return False
        body = stripped[1:]
        command, sep, mention = body.partition("@")
        if sep:
            if not bot_username or mention.casefold() != bot_username.casefold():
                return False
        return command.casefold() in _SLASH_CHECKIN_COMMANDS

    candidate = _WAKE_PREFIX_RE.sub("", candidate).strip()
    normalized = candidate.strip(_TRAILING_PUNCT)
    return normalized in _PLAIN_CHECKIN_WORDS


def select_daily_fortune_index(chat_id: int, user_id: int, date_str: str) -> int:
    """Deterministically bind a user's cursed fortune for the given local date."""
    seed = f"{chat_id}:{user_id}:{date_str}:toxic-checkin-v1".encode("utf-8")
    digest = hashlib.sha256(seed).digest()
    return int.from_bytes(digest[:8], "big") % len(TOXIC_FORTUNES)


class ToxicCheckinService:
    """Per-user daily toxic check-in replies with anti-spam repeat cooldown."""

    def __init__(
        self,
        *,
        timezone_name: str = "Asia/Shanghai",
        repeat_cooldown_seconds: float = 30.0,
        max_repeat_replies_per_day: int = 3,
        now_utc: Callable[[], datetime] | None = None,
        monotonic_clock: Callable[[], float] | None = None,
    ) -> None:
        self._tz: ZoneInfo = ZoneInfo(timezone_name)
        self._repeat_cooldown_seconds: float = repeat_cooldown_seconds
        self._max_repeat_replies_per_day: int = max_repeat_replies_per_day
        self._now_utc: Callable[[], datetime] = now_utc or (lambda: datetime.now(timezone.utc))
        self._monotonic: Callable[[], float] = monotonic_clock or monotonic
        self._daily_state: dict[tuple[int, int], _DailyCheckinState] = {}

    def handle_message(
        self,
        chat_id: int,
        user_id: int,
        text: str,
        *,
        bot_username: str | None = None,
    ) -> CheckinOutcome:
        if not is_checkin_trigger(text, bot_username=bot_username):
            return CheckinOutcome(handled=False)

        now_local = self._now_utc().astimezone(self._tz)
        date_str = now_local.date().isoformat()
        now_mono = self._monotonic()
        key = (chat_id, user_id)

        if len(self._daily_state) > 512:
            self._prune_stale_days(date_str)

        existing = self._daily_state.get(key)
        if existing is None or existing.date != date_str:
            fortune_index = select_daily_fortune_index(chat_id, user_id, date_str)
            self._daily_state[key] = _DailyCheckinState(
                date=date_str,
                fortune_index=fortune_index,
                repeat_replies=0,
                last_reply_monotonic=now_mono,
            )
            fortune = TOXIC_FORTUNES[fortune_index]
            rendered_html, rendered_plain = self._render_first_checkin(date_str, fortune)
            return CheckinOutcome(handled=True, html=rendered_html, plain=rendered_plain, is_repeat=False)

        if (now_mono - existing.last_reply_monotonic) < self._repeat_cooldown_seconds:
            return CheckinOutcome(handled=True, is_repeat=True)
        if existing.repeat_replies >= self._max_repeat_replies_per_day:
            return CheckinOutcome(handled=True, is_repeat=True)

        fortune = TOXIC_FORTUNES[existing.fortune_index]
        roast_index = (existing.fortune_index + existing.repeat_replies) % len(REPEAT_CHECKIN_ROASTS)
        roast = REPEAT_CHECKIN_ROASTS[roast_index].format(yi=fortune.yi)
        existing.repeat_replies += 1
        existing.last_reply_monotonic = now_mono
        rendered_html = f"🙄 <b>重复签到</b>：{html.escape(roast, quote=False)}"
        rendered_plain = f"重复签到：{roast}"
        return CheckinOutcome(handled=True, html=rendered_html, plain=rendered_plain, is_repeat=True)

    def _prune_stale_days(self, current_date: str) -> None:
        stale_keys = [key for key, state in self._daily_state.items() if state.date != current_date]
        for key in stale_keys:
            _ = self._daily_state.pop(key, None)

    @staticmethod
    def _render_first_checkin(date_str: str, fortune: CheckinFortune) -> tuple[str, str]:
        safe_date = html.escape(date_str, quote=False)
        safe_yi = html.escape(fortune.yi, quote=False)
        safe_ji = html.escape(fortune.ji, quote=False)
        safe_remark = html.escape(fortune.remark, quote=False)
        rendered_html = (
            f"☠️ <b>签到成功</b>（{safe_date}）\n\n"
            f"• <b>今日宜</b>：{safe_yi}\n"
            f"• <b>今日忌</b>：{safe_ji}\n"
            f"• <b>猫猫锐评</b>：{safe_remark}"
        )
        rendered_plain = (
            f"签到成功（{date_str}）\n"
            f"今日宜：{fortune.yi}\n"
            f"今日忌：{fortune.ji}\n"
            f"猫猫锐评：{fortune.remark}"
        )
        return rendered_html, rendered_plain
