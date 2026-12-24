import base64
import json
import random
import sys
import time
from hashlib import sha256
from http.cookiejar import MozillaCookieJar
from pathlib import Path
from typing import Any

from curl_cffi import requests as curl_requests
from curl_cffi.requests import RequestsError
from tenacity import retry, stop_after_attempt, wait_exponential

from glados_checkin.config import (
    CHECKIN_CHALLENGE_URL,
    CHECKIN_URL,
    COOKIE_FILE,
    COOKIES_GLADOS,
    EXCHANGE_URL,
    IMPERSONATE_BROWSER,
    ORIGIN_URL,
    REFERER_URL,
    validate_config,
)


def get_session(cookie_file: Path) -> curl_requests.Session:
    """创建并配置模拟浏览器 TLS/HTTP2 指纹的 Session"""
    session = curl_requests.Session(impersonate=IMPERSONATE_BROWSER)

    # 加载 Cookies
    try:
        cookie_jar = MozillaCookieJar(str(cookie_file))
        cookie_jar.load(ignore_discard=True, ignore_expires=True)
        for cookie in cookie_jar:
            session.cookies.jar.set_cookie(cookie)
    except Exception as e:
        print(f"⚠️ 读取 Cookie 文件失败: {e}")

    # 设置 API 通用 Headers（User-Agent 与 Sec-Ch-Ua 由 impersonate 自动保持与 TLS 指纹一致）
    session.headers.update(
        {
            "Origin": ORIGIN_URL,
            "Referer": REFERER_URL,
            "Accept": "application/json, text/plain, */*",
            "Content-Type": "application/json;charset=UTF-8",
            "Sec-Fetch-Site": "same-origin",
            "Sec-Fetch-Mode": "cors",
            "Sec-Fetch-Dest": "empty",
        }
    )
    return session


def setup_cookies():
    """从环境变量解密并保存 Cookies"""
    validate_config()
    try:
        cookies_text = base64.b64decode(COOKIES_GLADOS).decode("utf-8")
    except Exception as e:
        print(f"❌ 错误: COOKIES_GLADOS Base64 解码失败: {e}", file=sys.stderr)
        sys.exit(1)
    with COOKIE_FILE.open(mode="w", encoding="utf-8") as f:
        f.write(cookies_text)
    if sys.platform != "win32":
        COOKIE_FILE.chmod(0o600)


@retry(stop=stop_after_attempt(3), wait=wait_exponential(multiplier=1.5, min=1.0, max=10.0), reraise=False)
def run_exchange() -> bool:
    if not COOKIE_FILE.exists():
        print(f"❌ 错误: 找不到 Cookie 文件 -> {COOKIE_FILE}")
        return False
    payload = {"planType": "plan500"}
    print("🚀 正在发起兑换请求...")
    response = None
    try:
        with get_session(COOKIE_FILE) as session:
            response = session.post(EXCHANGE_URL, json=payload, timeout=15)
            response.raise_for_status()  # 如果状态码不是 200，直接抛出异常
            data = response.json()
        code = data.get("code")
        message = data.get("message")
        if code == 0:
            print(f"✅ 兑换成功！{message or ''}")
            return True
        print(f"❌ 兑换失败: {message or '未知消息'} (Error Code: {code})")
        return False
    except RequestsError as e:
        print(f"❌ 网络请求异常: {e}")
        raise
    except json.JSONDecodeError:
        body = response.text if response is not None else ""
        print(f"❌ 解析响应失败: 响应内容不是有效的 JSON\n{body}")
    return False


@retry(stop=stop_after_attempt(3), wait=wait_exponential(multiplier=1.5, min=1.0, max=10.0), reraise=False)
def run_checkin() -> tuple[bool, float]:
    """执行签到逻辑"""
    if not COOKIE_FILE.exists():
        print(f"❌ 错误: 找不到 Cookie 文件 -> {COOKIE_FILE}")
        return False, 0.0
    response = None
    try:
        # 签到重试由外层负责，确保每次提交都使用新的 challenge。
        with get_session(COOKIE_FILE) as session:
            response = session.get(CHECKIN_CHALLENGE_URL, timeout=15)
            response.raise_for_status()
            challenge = response.json()
            nonce = challenge.get("nonce")
            if challenge.get("code") != 0 or not isinstance(nonce, str) or not nonce:
                print("❌ 签到失败: 未获取到有效的 challenge")
                return False, 0.0

            # 官网前端在 challenge 生成至少 2.5 秒后提交，加入随机抖动。
            time.sleep(random.uniform(2.8, 4.5))
            proof = sha256(f"{nonce}.glados-observe-v1".encode()).hexdigest()
            payload = {"token": "glados.cloud", "nonce": nonce, "proof": proof}
            print("🚀 正在发起签到请求...")
            response = session.post(CHECKIN_URL, json=payload, timeout=15)
            response.raise_for_status()
            return analyze_result(response.json())
    except RequestsError as e:
        print(f"❌ 网络请求异常: {e}")
        raise
    except json.JSONDecodeError:
        body = response.text if response is not None else ""
        print(f"❌ 解析响应失败: 响应内容不是有效的 JSON\n{body}")
        raise


def analyze_result(data: dict[str, Any]) -> tuple[bool, float]:
    """解析并打印 API 返回结果"""
    code = data.get("code")
    message = data.get("message", "未知消息")
    if code == 0:
        points = data.get("points", 0)
        balance = float(data["list"][0]["balance"])
        print(f"✅ 签到成功！{message} (获得 {points} 积分，余额 {balance:.0f} 积分)")
        return True, balance
    if code == 1:
        balance = float(data["list"][0]["balance"])
        print(f"ℹ️  提示: {message} (今天已经签到过了，余额 {balance:.0f} 积分)")
        return True, balance
    print(f"❌ 签到失败: {message} (Error Code: {code})")
    return False, 0.0


if __name__ == "__main__":
    setup_cookies()
    try:
        success, balance = run_checkin()
        if success and balance >= 500:
            print("🎉 恭喜！你已经满足兑换条件，可以进行兑换了！")
            success = run_exchange()
    finally:
        COOKIE_FILE.unlink(missing_ok=True)
    sys.exit(0 if success else 1)
