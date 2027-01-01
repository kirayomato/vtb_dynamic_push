import configparser
import os
import re
import secrets
import traceback
from colorama import Fore, Style
from logger import logger
from time import sleep
import threading
import json

prefix = "【Config】"


def update_config(config):
    while True:
        config.update()
        sleep(30)


def parse_cookie(raw):
    """把 cookie 来源（文件内容/字符串）统一解析成 {name: value} 字典。

    支持三种写法，向后兼容旧的浏览器导出 JSON 数组：
      1. JSON 数组: [{"name": "...", "value": "..."}, ...]
      2. JSON 对象: {"name": "value", ...}
      3. 原始 Cookie 头字符串: "name1=val1; name2=val2"
         （可带可选的 "Cookie:" 前缀，如开发者工具复制到的完整请求头）
    无法解析时返回 {}。
    """
    if not raw or not raw.strip():
        return {}
    s = raw.strip()
    # 1) 先尝试 JSON（数组或对象）
    try:
        data = json.loads(s)
    except (json.JSONDecodeError, ValueError):
        data = None
    if isinstance(data, list):
        cookies = {}
        for c in data:
            if isinstance(c, dict) and "name" in c:
                cookies[c["name"]] = c.get("value")
        return cookies
    if isinstance(data, dict):
        # 纯对象写法直接当 {name: value}
        return {k: v for k, v in data.items()}
    # 2) 当作原始 Cookie 头字符串解析
    return _parse_cookie_string(s)


def _parse_cookie_string(s):
    """解析 `name=value; name=value` 形式的 Cookie 头字符串。

    兼容可选的 "Cookie:" 前缀（开发者工具复制到的完整请求头）。
    按分号切分，每个片段取第一个 '=' 左边为键、右边为值。
    """
    s = re.sub(r"^\s*cookie\s*:\s*", "", s, flags=re.IGNORECASE).strip()
    cookies = {}
    for part in s.split(";"):
        part = part.strip()
        if not part or "=" not in part:
            continue
        name, _, value = part.partition("=")
        name = name.strip()
        if name:
            cookies[name] = value.strip()
    return cookies


def load_cookie(path, ck, name, _prefix):
    if not os.path.exists(path):
        with open(path, "w", encoding="utf-8") as f:
            f.write("[]")
    try:
        with open(path, "r", encoding="utf-8") as f:
            raw = f.read()
        cookies = parse_cookie(raw)
        if not cookies:
            logger.warning(f"{name}Cookie为空或无法解析: {path}", prefix)
            return ck
        logger.debug(f"读取{path}", prefix, Fore.GREEN)
        if ck != cookies:
            ck = cookies
            logger.info(f"{name}Cookie更新", _prefix, Fore.GREEN)
            if name == "微博":
                for key in ("SSOLoginState", "mweibo_short_token"):
                    if not ck.get(key):
                        logger.warning(f"微博Cookie缺少{key}", prefix)
    except BaseException as e:
        logger.error(f"{name}Cookie读取错误: {e}", _prefix)
    return ck


def config_path(config_file="config.ini") -> str:
    """配置文件绝对路径。

    以本文件所在目录为基准，换工作目录启动也能定位到同一份配置。
    """
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), config_file)


def cookie_path(filename: str) -> str:
    """Cookie 文件绝对路径，与配置同基准。

    读端（Config.update）与写端（web 的 /write-cookies）都用它，
    否则从不同工作目录启动会各读各的文件。
    """
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), filename)


class Config(object):
    def __init__(self, config_file="config.ini"):
        self._path = config_path(config_file)
        self._config = configparser.ConfigParser(interpolation=None)
        self.WeiboCookies = {}
        self.BiliCookies = {}
        # 早于配置文件缺失的提前返回，否则 get() 会因 _lock 未初始化而抛 AttributeError
        self._lock = threading.Lock()
        if not os.path.exists(self._path):
            logger.error(f"配置文件不存在: {self._path}", prefix)
            return
        self.update()
        thread = threading.Thread(target=update_config, args=[self], daemon=True)
        thread.start()

    def get(self, section, name, default=None):
        logger.debug(f"加载配置{section}下的{name}", prefix)
        try:
            with self._lock:
                return self._config.get(section, name)
        except (configparser.NoSectionError, configparser.NoOptionError):
            # 传了 default 的属于可选配置，缺键按默认值走，不算报错
            if default is None:
                logger.error(f"配置文件缺少: [{section}]:{name}", prefix)
            return default
        except BaseException as e:
            logger.error(
                f"加载配置{section}下的{name}时出错【{e}】：{traceback.format_exc()}",
                prefix,
            )
            return default

    def update(self):
        logger.debug("更新Config", prefix, Fore.GREEN)
        with self._lock:
            self._config.read(self._path, encoding="utf-8-sig")
        # 客户端不直接抓取平台数据，Cookie 用不到，跳过加载避免空文件反复告警
        if self.get("client", "role", "server") == "client":
            return
        self.WeiboCookies = load_cookie(
            cookie_path("WeiboCookies.json"),
            self.WeiboCookies,
            "微博",
            "【查询微博状态】",
        )

        self.BiliCookies = load_cookie(
            cookie_path("BiliCookies.json"),
            self.BiliCookies,
            "B站",
            "【查询B站状态】",
        )


general_headers = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/143.0.0.0 Safari/537.36 Edg/143.0.0.0",
    "accept": "*/*",
    "accept-encoding": "gzip, deflate",
    "accept-language": "zh-CN,zh;q=0.9,en-US;q=0.8,en;q=0.7",
    "cache-control": "no-cache",
    "pragma": "no-cache",
    "connection": "close",
    "sec-ch-ua": '"Microsoft Edge";v="143", "Chromium";v="143", "Not A(Brand";v="24"',
    "sec-ch-ua-mobile": "?0",
    "sec-ch-ua-platform": '"Windows"',
}

#: 全局配置单例，各模块统一从这里取
global_config = Config()


def ensure_server_token():
    """确保 [server] token 有值；为空时生成随机 token 并写回配置文件。

    按行替换而不是整份重写，保留配置文件的注释与格式。
    """
    token = global_config.get("server", "token", "")
    if token:
        return token
    token = secrets.token_urlsafe(24)
    path = global_config._path
    lines = []
    newline = "\n"
    if os.path.exists(path):
        with open(path, "r", encoding="utf-8-sig", newline="") as f:
            raw = f.read()
        if "\r\n" in raw:
            newline = "\r\n"
        lines = raw.splitlines()
    start = next(
        (i for i, line in enumerate(lines) if line.strip() == "[server]"), None
    )
    if start is None:
        if lines and lines[-1].strip():
            lines.append("")
        lines += ["[server]", f"token = {token}"]
    else:
        end = next(
            (
                i
                for i in range(start + 1, len(lines))
                if lines[i].strip().startswith("[")
            ),
            len(lines),
        )
        idx = next(
            (
                i
                for i in range(start + 1, end)
                if lines[i].split("=", 1)[0].strip() == "token"
            ),
            None,
        )
        if idx is None:
            lines.insert(start + 1, f"token = {token}")
        else:
            lines[idx] = f"token = {token}"
    with open(path, "w", encoding="utf-8", newline="") as f:
        f.write(newline.join(lines) + newline)
    with global_config._lock:
        if not global_config._config.has_section("server"):
            global_config._config.add_section("server")
        global_config._config.set("server", "token", token)
    logger.info(f"服务端 token 为空, 已自动生成并写入配置: {token}", prefix)
    return token
