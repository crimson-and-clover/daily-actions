import os
import sys
from pathlib import Path

from dotenv import load_dotenv

from utils.llm import LLMConfig, resolve_llm_config
from utils.timezone import BJT, get_now_bjt

load_dotenv()

__all__ = [
    "BATCH_SIZE",
    "BJT",
    "DEEPSEEK_API_KEY",
    "DEEPSEEK_MODEL",
    "DEEPSEEK_TIMEOUT",
    "FETCH_DAYS_LIMIT",
    "GMAIL_APP_PASS",
    "GMAIL_USER",
    "HISTORY_MEMORY_FILE",
    "INBOX_MEMORY_FILE",
    "INBOX_STATE_KEY",
    "IS_CI",
    "KIMI_API_KEY",
    "MAX_AGENT_TURNS",
    "MAX_EMAILS_PER_RUN",
    "PRUNE_DAYS",
    "TEMPLATES_HTML_DIR",
    "get_inbox_llm_config",
    "get_now_bjt",
    "validate_config",
]

# 环境变量与凭据配置
INBOX_STATE_KEY = (os.getenv("INBOX_STATE_KEY") or "").strip()
GMAIL_USER = (os.getenv("GMAIL_USER") or "").strip()
GMAIL_APP_PASS = (os.getenv("GMAIL_APP_PASS") or "").replace(" ", "").strip()
DEEPSEEK_API_KEY = (os.getenv("DEEPSEEK_API_KEY") or "").strip()
KIMI_API_KEY = (os.getenv("KIMI_API_KEY") or os.getenv("MOONSHOT_API_KEY") or "").strip()
IS_CI = bool(os.getenv("CI"))


def get_inbox_llm_config() -> LLMConfig:
    """解析 Inbox Agent 当前生效的大模型配置（支持 INBOX_LLM_PROVIDER / LLM_PROVIDER 切换 Kimi 与 DeepSeek）。"""
    return resolve_llm_config(
        provider_env="INBOX_LLM_PROVIDER",
        default_provider="deepseek",
        deepseek_model=DEEPSEEK_MODEL,
        timeout=DEEPSEEK_TIMEOUT,
    )


def validate_config(require_deepseek: bool = True) -> None:
    """运行前校验所有核心配置与环境变量"""
    errors = []
    if not GMAIL_USER:
        errors.append("缺少 GMAIL_USER 邮箱配置")
    if not GMAIL_APP_PASS:
        errors.append("缺少 GMAIL_APP_PASS 应用密码配置")
    if require_deepseek:
        try:
            llm_cfg = get_inbox_llm_config()
        except ValueError as exc:
            errors.append(str(exc))
        else:
            if not llm_cfg.api_key:
                errors.append(f"缺少 {llm_cfg.env_key_name} 大模型密钥配置（当前 provider={llm_cfg.provider}）")
    if not INBOX_STATE_KEY:
        if IS_CI:
            errors.append("CI 环境中必须配置 INBOX_STATE_KEY Secrets")
        else:
            print("[Security Warning] 本地未检测到 INBOX_STATE_KEY，状态将无法加密持久化", file=sys.stderr)

    if errors:
        for err in errors:
            print(f"❌ [Inbox Agent 配置错误] {err}", file=sys.stderr)
        sys.exit(1)


# 路径定位
CURRENT_DIR = Path(__file__).resolve().parent
REPO_ROOT = CURRENT_DIR.parent.parent

# 状态与持久化路径 (统一存储于 state/inbox-agent，使用 Fernet 加密存储以保护公开仓库隐私)
INBOX_MEMORY_FILE = REPO_ROOT / "state" / "inbox-agent" / "inbox_state.enc"
HISTORY_MEMORY_FILE = REPO_ROOT / "state" / "inbox-agent" / "history_state.enc"

# 模板路径
TEMPLATES_HTML_DIR = CURRENT_DIR / "templates" / "html"

# 运行参数
FETCH_DAYS_LIMIT = 30  # 拉取近期邮件窗口 (支持回溯积压)
MAX_EMAILS_PER_RUN = 100  # 单次处理的最大邮件数量提升至 100 封，新到旧优先处理
BATCH_SIZE = 10  # 批次大小：每批 10 封交给 Agent 进行 ReAct 多轮决策
MAX_AGENT_TURNS = 100  # 单批次 Agent 最大思考与工具调用轮数
PRUNE_DAYS = 90  # 自动清理 90 天以上的低价值/营销垃圾邮件

# DeepSeek 配置
DEEPSEEK_MODEL = (os.getenv("DEEPSEEK_MODEL") or "deepseek-flash").strip()
DEEPSEEK_TIMEOUT = 30.0
