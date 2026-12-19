"""微信读书的单账号登录状态。只在请求成功后接收该站点的 Cookie。"""
import hashlib
import json
import logging
import os
import re
import tempfile
import time
from http.cookiejar import http2time
from http.cookies import CookieError, SimpleCookie
from pathlib import Path

from requests.cookies import RequestsCookieJar


class StateError(Exception):
    """可安全写入日志和通知的状态错误。"""


def _validate(name, value, expires):
    if not (isinstance(name, str) and re.fullmatch(r"wr_[a-zA-Z0-9_]+", name)
            and isinstance(value, str) and re.fullmatch(r"[\x21-\x3a\x3c-\x7e]*", value)
            and (expires is None or type(expires) is int)):
        raise StateError("微信读书 Cookie 格式异常，未覆盖登录状态。")


def _deleted_cookies(response):
    """Requests 不会把服务器要求删除的 Cookie 放进 response.cookies。"""
    for header in response.raw.headers.getlist("Set-Cookie"):
        parsed = SimpleCookie()
        try:
            parsed.load(header)
        except CookieError:
            continue
        for name, item in parsed.items():
            if item["domain"].lstrip(".").lower() not in ("", "weread.qq.com", "qq.com"):
                continue
            if item["max-age"]:
                try:
                    max_age = int(item["max-age"])
                except ValueError:
                    continue
                if max_age <= 0:
                    yield name
            elif item["expires"]:
                expires = http2time(item["expires"])
                if expires is not None and expires <= time.time():
                    yield name


class LoginState:
    def __init__(self, seed, directory):
        self.path = Path(directory) / "cookies.json"
        self.extra = {k: v for k, v in seed.items() if not k.startswith("wr_")}
        initial = {k: v for k, v in seed.items() if k.startswith("wr_")}
        # 识别人工更换的登录信息，避免旧文件覆盖新账号或新凭据。
        self.source = hashlib.sha256(json.dumps(initial, sort_keys=True).encode()).hexdigest()
        self.saved = False
        self.entries = {k: [v, None] for k, v in initial.items()}
        for name, value in initial.items():
            _validate(name, value, None)
        try:
            raw = self.path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return
        except (OSError, UnicodeError) as exc:
            raise StateError(f"无法读取登录状态 {self.path}，请检查文件和权限。") from exc

        try:
            state = json.loads(raw)
            if not isinstance(state, dict) or not isinstance(state.get("source"), str):
                raise ValueError
            if state["source"] != self.source:
                logging.info("检测到新的登录配置，使用新配置重新初始化。")
                return
            entries = state["cookies"]
            if not isinstance(entries, dict):
                raise ValueError
            for name, pair in entries.items():
                if not isinstance(pair, list) or len(pair) != 2:
                    raise ValueError
                _validate(name, *pair)
            if "wr_vid" in initial and entries.get("wr_vid", [None])[0] != initial["wr_vid"]:
                raise ValueError
        except (ValueError, KeyError, TypeError) as exc:
            raise StateError(f"登录状态文件 {self.path} 损坏或账号不符，请检查。") from exc
        self.entries = entries
        self.saved = True
        logging.info("已加载上次保存的微信读书登录状态。")

    def cookies(self):
        # cURL 没有 Domain 和 Path。限定到同一主机，避免同名 Cookie 发送两次。
        jar = RequestsCookieJar()
        for name, value in self.extra.items():
            jar.set(name, value, domain="weread.qq.com", secure=True)
        for name, (value, expires) in self.entries.items():
            jar.set(name, value, domain="weread.qq.com", secure=True, expires=expires)
        jar.clear_expired_cookies()
        return jar

    def accept(self, response):
        updated = dict(self.entries)
        for name in _deleted_cookies(response):
            updated.pop(name, None)
        for cookie in response.cookies:
            if cookie.name.startswith("wr_"):
                _validate(cookie.name, cookie.value, cookie.expires)
                updated[cookie.name] = [cookie.value, cookie.expires]
        if "wr_vid" in self.entries and updated.get("wr_vid", [None])[0] != self.entries["wr_vid"][0]:
            raise StateError("微信读书返回的账号与当前配置不符，未覆盖登录状态。")
        if self.saved and updated == self.entries:
            return
        self._write(updated)
        self.entries = updated
        self.saved = True
        logging.info("已保存微信读书登录状态。")

    def _write(self, entries):
        try:
            self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            fd, temp = tempfile.mkstemp(dir=self.path.parent)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as out:
                    json.dump({"source": self.source, "cookies": entries}, out)
                    out.flush()
                    os.fsync(out.fileno())
                os.replace(temp, self.path)
            finally:
                Path(temp).unlink(missing_ok=True)
        except OSError as exc:
            raise StateError(f"无法保存登录状态 {self.path}，请检查目录权限及磁盘空间。") from exc
