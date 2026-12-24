"""
GLaDOS 自动签到与兑换配置
"""

import os
import sys
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()

__all__ = [
    "CHECKIN_CHALLENGE_URL",
    "CHECKIN_URL",
    "COOKIE_FILE",
    "COOKIES_GLADOS",
    "EXCHANGE_URL",
    "IMPERSONATE_BROWSER",
    "ORIGIN_URL",
    "REFERER_URL",
    "validate_config",
]

# 环境变量与鉴权凭据
COOKIES_GLADOS = (os.getenv("COOKIES_GLADOS") or "").strip()


def validate_config() -> None:
    """运行前校验所有核心配置与环境变量"""
    if not COOKIES_GLADOS:
        print("❌ [GLaDOS 配置错误] 缺失 COOKIES_GLADOS 环境变量，请在 .env 或 GitHub Secrets 中配置", file=sys.stderr)
        sys.exit(1)


# 本地 Cookie 缓存路径
COOKIE_FILE = Path(__file__).resolve().parent / "glados_cookies.txt"

# 接口端点与网络配置
CHECKIN_URL = "https://glados.cloud/api/user/checkin"
CHECKIN_CHALLENGE_URL = f"{CHECKIN_URL}/challenge"
EXCHANGE_URL = "https://glados.cloud/api/user/exchange"
REFERER_URL = "https://glados.cloud/console/checkin"
ORIGIN_URL = "https://glados.cloud"
# 交由 curl_cffi 统一模拟 Chrome 的 TLS/HTTP2 指纹与配套 User-Agent / Sec-Ch-Ua 头
IMPERSONATE_BROWSER = "chrome"
