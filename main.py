# main.py 主逻辑：包括字段拼接、模拟请求
import hashlib
import json
import logging
import os
import random
import time
import urllib.parse
from enum import Enum, auto

import requests

from config import data, headers, cookies, READ_NUM, PUSH_METHOD
from login_state import LoginState, StateError
from log_utils import setup_logging
from push import push


# 加密盐及其它默认值
KEY = "3c5c8717f3daf09iop3423zafeqoi"
READ_URL = "https://weread.qq.com/web/book/read"
RENEW_URL = "https://weread.qq.com/web/login/renewal"
FIX_SYNCKEY_URL = "https://weread.qq.com/web/book/chapterInfos"
COOKIE_DATA_VARIANTS = [
    {"rq": "%2Fweb%2Fbook%2Fread", "ql": False},
    {"rq": "%2Fweb%2Fbook%2Fread", "ql": True},
    {"rq": "%2Fweb%2Fbook%2Fread"},
]
REQUEST_TIMEOUT = (10, 30)
SYNCKEY_REPAIR_LIMIT = 3
SYNCKEY_REPAIR_DELAY = 5
# 网络抖动（DNS 解析失败、连接超时等）不应终止整轮阅读，重试后继续。
NETWORK_RETRY_LIMIT = 5
NETWORK_RETRY_DELAY = 15
AUTH_ERROR_CODES = {-2010, -2012, -2013}


def encode_data(data):
    """数据编码"""
    return '&'.join(f"{k}={urllib.parse.quote(str(data[k]), safe='')}" for k in sorted(data.keys()))


def cal_hash(input_string):
    """计算哈希值"""
    _7032f5 = 0x15051505
    _cc1055 = _7032f5
    length = len(input_string)
    _19094e = length - 1

    while _19094e > 0:
        _7032f5 = 0x7fffffff & (_7032f5 ^ ord(input_string[_19094e]) << (length - _19094e) % 30)
        _cc1055 = 0x7fffffff & (_cc1055 ^ ord(input_string[_19094e - 1]) << _19094e % 30)
        _19094e -= 2

    return hex(_7032f5 + _cc1055)[2:].lower()


class Renewal(Enum):
    OK = auto()
    REJECTED = auto()
    UNAVAILABLE = auto()


class TaskError(Exception):
    """可直接发给用户的失败原因。"""


LOGIN_EXPIRED = "微信读书登录已失效，自动续期未能恢复。请重新登录网页版并更新 WXREAD_CURL_BASH。"


def post(url, payload, state):
    response = requests.post(
        url, headers=headers, cookies=state.cookies(), allow_redirects=False,
        data=json.dumps(payload, separators=(',', ':')), timeout=REQUEST_TIMEOUT,
    )
    try:
        body = response.json()
    except ValueError:
        body = None
    return response, body if isinstance(body, dict) else {}


def auth_failed(response, body):
    code = body.get("errCode")
    return response.status_code == 401 or (
        response.status_code in (200, 400, 403)
        and type(code) is int and code in AUTH_ERROR_CODES
    )


def successful(response, body):
    return (200 <= response.status_code < 300
            and body.get("errCode") in (None, 0)
            and body.get("succ") == 1)


def renew(state):
    rejected = 0
    for payload in COOKIE_DATA_VARIANTS:
        try:
            response, body = post(RENEW_URL, payload, state)
        except requests.RequestException as exc:
            logging.warning("登录续期请求失败（%s）。", type(exc).__name__)
            continue

        if auth_failed(response, body):
            rejected += 1
            continue
        if successful(response, body):
            # 即使只轮换了刷新凭据，下一次请求也应使用新值。
            state.accept(response)
            if any(c.name == "wr_skey" and c.value for c in response.cookies):
                logging.info("微信读书登录续期成功。")
                return Renewal.OK
        logging.warning("续期未取得有效凭据，HTTP %s。", response.status_code)

    return Renewal.REJECTED if rejected == len(COOKIE_DATA_VARIANTS) else Renewal.UNAVAILABLE


def read(state, refresh_print):
    # 启动时续期失败仍可使用现有会话，阅读被拒后再判断是否需要重新登录。
    if renew(state) != Renewal.OK:
        logging.warning("启动时未能续期，继续验证现有登录状态。")

    last_time = int(time.time()) - 30
    repair_attempts = network_failures = completed = 0
    retried_auth = False
    logging.info("一共需要阅读 %d 次。", READ_NUM)

    while completed < READ_NUM:
        now = int(time.time())
        payload = data.copy()
        payload.pop("s")
        payload.update(ct=now, rt=now - last_time, ts=now * 1000 + random.randint(0, 1000),
                       rn=random.randint(0, 1000))
        payload["sg"] = hashlib.sha256(f"{payload['ts']}{payload['rn']}{KEY}".encode()).hexdigest()
        payload["s"] = cal_hash(encode_data(payload))

        refresh_print(f"阅读进度: 第 {completed + 1}/{READ_NUM} 次，已完成 {completed * 0.5:.1f} 分钟")
        try:
            response, body = post(READ_URL, payload, state)
        except requests.RequestException as exc:
            if network_failures >= NETWORK_RETRY_LIMIT:
                raise TaskError(f"阅读请求重试 {NETWORK_RETRY_LIMIT} 次后仍失败（{type(exc).__name__}）。") from exc
            network_failures += 1
            retry_delay = NETWORK_RETRY_DELAY * network_failures
            logging.warning("阅读请求失败（%s），%d 秒后重试。", type(exc).__name__, retry_delay)
            time.sleep(retry_delay)
            continue

        network_failures = 0
        if auth_failed(response, body):
            if retried_auth:
                raise TaskError(LOGIN_EXPIRED)
            logging.warning("阅读接口拒绝了当前登录，尝试续期。")
            result = renew(state)
            if result == Renewal.REJECTED:
                raise TaskError(LOGIN_EXPIRED)
            if result == Renewal.UNAVAILABLE:
                raise TaskError("阅读鉴权失败，续期接口未返回有效结果，暂时无法确认登录是否过期。")
            retried_auth = True
            continue

        if not successful(response, body):
            code = body.get("errCode")
            detail = f"，errCode={code}" if type(code) is int else ""
            raise TaskError(f"阅读接口异常，HTTP {response.status_code}{detail}。")

        retried_auth = False
        state.accept(response)
        if "synckey" in body:
            repair_attempts = 0
            last_time = now
            completed += 1
            time.sleep(30)
            refresh_print(f"阅读进度: 第 {completed}/{READ_NUM} 次，已完成 {completed * 0.5:.1f} 分钟")
            continue

        if repair_attempts >= SYNCKEY_REPAIR_LIMIT:
            raise TaskError(f"连续 {SYNCKEY_REPAIR_LIMIT} 次未恢复 synckey，终止运行。")
        repair_attempts += 1
        logging.warning("无 synckey，尝试修复（%d/%d）...", repair_attempts, SYNCKEY_REPAIR_LIMIT)
        try:
            repair, result = post(FIX_SYNCKEY_URL, {"bookIds": ["3300060341"]}, state)
        except requests.RequestException as exc:
            raise TaskError(f"synckey 修复请求失败（{type(exc).__name__}）。") from exc
        if not 200 <= repair.status_code < 300:
            raise TaskError(f"synckey 修复请求失败，HTTP {repair.status_code}。")
        if result and result.get("errCode") in (None, 0) and result.get("succ", 1) == 1:
            state.accept(repair)
        time.sleep(SYNCKEY_REPAIR_DELAY)

    return completed


def main():
    refresh_print = setup_logging()
    try:
        state = LoginState(cookies, os.getenv("WXREAD_STATE_DIR", ".wxread"))
        completed = read(state, refresh_print)
    except (StateError, TaskError) as exc:
        logging.error("%s", exc)
        push(str(exc), PUSH_METHOD, is_success=False)
        return 1

    logging.info("阅读脚本已完成。")
    if PUSH_METHOD:
        logging.info("开始推送...")
        push(f"微信读书自动阅读完成。\n阅读时长：{completed * 0.5} 分钟。", PUSH_METHOD, is_success=True)
    else:
        logging.info("未配置推送渠道，跳过推送。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
