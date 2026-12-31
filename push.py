import json
from functools import partial
from urllib.parse import quote
from logger import logger
import requests
from config import general_headers, global_config
from qq_bot import push_qq
import re

try:
    from win11toast import notify as win_notify
except ImportError:
    win_notify = None
    logger.error("导入win11toast模块失败，无法使用弹窗通知")


class PushException(Exception):
    pass


prefix = "【消息推送】"

#: 通知旁路钩子，签名与 notify 一致，用于把通知转发到其他出口
_notify_hook = None


def set_notify_hook(handler):
    """注册通知旁路钩子。"""
    global _notify_hook
    _notify_hook = handler


def requests_get(url, module_name="未指定", params=None, use_proxy=False):
    try:
        response = requests.get(url, headers=general_headers, params=params, timeout=10)
    except Exception as e:
        logger.error(f"网络错误 url: {url} ,error:{e}", prefix)
        return None
    return response


def requests_post(
    url,
    module_name="未指定",
    params=None,
    data=None,
    json=None,
    use_proxy=False,
):
    try:
        response = requests.post(
            url,
            headers=general_headers,
            params=params,
            data=data,
            json=json,
            timeout=10,
        )
    except Exception as e:
        logger.error(f"网络错误 url: {url} ,error:{e}", prefix)
        return None
    return response


def check_response_is_ok(response=None):
    if response is None:
        return False
    if response.status_code != requests.codes.OK:
        logger.error(
            "status: {}, url: {}".format(response.status_code, response.url), prefix
        )
        return False
    return True


#: 可直接嵌入的媒体后缀（图片与短视频）
_PROXYABLE_EXTS = (".jpg", ".jpeg", ".png", ".gif", ".webp", ".mp4", ".mov", ".flv")
#: 反代只服务微博系图床
_PROXY_HOSTS = ("sina", "weibo")
#: 反代时统一降到的尺寸段，与 query_weibo 的尺寸段优先级保持同一套词汇
_PROXY_SIZE_SEGMENTS = re.compile(
    r"/(?:mw2000|orj1080|orj720|orj540|large|bmiddle|orj360|thumbnail)/"
)


def is_proxyable(url):
    """判断 url 能否走图片反代：微博系域名 + 已知媒体后缀。

    通知侧（生成代理地址）与代理服务侧（准入放行）必须用同一判据，
    否则会产出必然被拒绝的代理地址。
    """
    if not url:
        return False
    path = url.split("?")[0].split("#")[0]
    return any(h in url for h in _PROXY_HOSTS) and path.endswith(_PROXYABLE_EXTS)


def _split_whitelist(value):
    rules = []
    for item in (value or "").split(","):
        item = item.strip()
        if not item:
            continue
        source, _, uid = item.partition(":")
        rules.append((source.strip() or "*", uid.strip() or "*"))
    return rules


class Push(object):
    pushplus_enable = None
    pushplus_token = None
    serverChan_enable = None
    serverChan_sckey = None
    wechat_enable = None
    wechat_corp_id = None
    wechat_agent_id = None
    wechat_corp_secret = None
    dingtalk_enable = None
    dingtalk_access_token = None
    qqbot_enable = None

    def __init__(self):
        self.pushplus_enable = global_config.get("push_pushplus", "enable")
        self.pushplus_token = global_config.get("push_pushplus", "pushplus_token")

        self.gotify_enable = global_config.get("push_gotify", "enable")
        self.gotify_url = global_config.get("push_gotify", "gotify_url")
        self.gotify_token = global_config.get("push_gotify", "gotify_token")

        self.serverChan_enable = global_config.get("push_serverChan", "enable")
        self.serverChan_sckey = global_config.get("push_serverChan", "serverChan_SCKEY")

        self.wechat_enable = global_config.get("push_wechat", "enable")
        self.wechat_corp_id = global_config.get("push_wechat", "corp_id")
        self.wechat_agent_id = global_config.get("push_wechat", "agent_id")
        self.wechat_corp_secret = global_config.get("push_wechat", "corp_secret")

        self.dingtalk_enable = global_config.get("push_dingtalk", "enable")
        self.dingtalk_access_token = global_config.get("push_dingtalk", "access_token")

        self.qqbot_enable = global_config.get("push_qqbot", "enable", "false")

    def _should_push(self, section, source, uid):
        """渠道级业务推送白名单：告警（source 为 utils）不受限制。

        whitelist 每项为「来源:uid」组合，任一侧写 * 表示通配；留空不限制。
        """
        if source == "utils" or not source:
            return True
        rules = _split_whitelist(global_config.get(section, "whitelist", ""))
        if not rules:
            return True
        uid = "" if uid is None else str(uid)
        return any(
            (rule_source == "*" or rule_source == source)
            and (rule_uid == "*" or rule_uid == uid)
            for rule_source, rule_uid in rules
        )

    def common_push(
        self,
        title,
        content,
        jump_url=None,
        pic_url=None,
        priority=6,
        source=None,
        uid=None,
    ):
        """
        :param title: 推送标题
        :param content: 推送内容
        :param jump_url: 跳转url
        :param pic_url: 图片url
        :param source: 来源模块名
        :param uid: 触发推送的用户uid
        """
        if content is None:
            content = ""
        if title is None:
            title = ""
        if self.pushplus_enable == "true" and self._should_push(
            "push_pushplus", source, uid
        ):
            self._push_plus_push(
                title, content, jump_url, pic_url, source=source, uid=uid
            )

        if self.gotify_enable == "true" and self._should_push(
            "push_gotify", source, uid
        ):
            self._gotify_push(
                title, content, jump_url, pic_url, priority, source=source, uid=uid
            )

        if self.serverChan_enable == "true" and self._should_push(
            "push_serverChan", source, uid
        ):
            self._server_chan_push(
                title, content, jump_url, pic_url, source=source, uid=uid
            )

        if self.wechat_enable == "true" and self._should_push(
            "push_wechat", source, uid
        ):
            access_token = self._get_wechat_access_token()
            self._wechat_push(
                access_token,
                title,
                content,
                jump_url,
                pic_url,
                source=source,
                uid=uid,
            )

        if self.dingtalk_enable == "true" and self._should_push(
            "push_dingtalk", source, uid
        ):
            self._dingtalk_push(
                title, content, jump_url, pic_url, source=source, uid=uid
            )

        if self.qqbot_enable == "true" and self._should_push("push_qqbot", source, uid):
            push_qq(title, content, jump_url, pic_url, source=source, uid=uid)

    def _gotify_push(
        self, title, content, url=None, pic_url=None, priority=6, source=None, uid=None
    ):
        """
        推送(pushplus)
        :title: 标题
        :content: 内容
        :url: 跳转地址
        :pic_url：图片地址
        """
        if url:
            content += f"\n\n[链接]({url})"
        if pic_url:
            content += f"\n\n![Image]({pic_url})"

        if "更改" in title:
            priority = 2
        elif "转发" in title:
            priority = 4

        body = {
            "title": title,
            "message": content,
            "priority": priority,
            "extras": {
                "client::display": {"contentType": "text/markdown"},
                "client::notification": {"bigImageUrl": pic_url},
            },
        }
        push_url = f"http://{self.gotify_url}/message?token={self.gotify_token}"
        response = requests_post(push_url, json=body)
        if response:
            if response.status_code == 200:
                logger.debug("gotify推送成功", prefix)
            else:
                logger.error(
                    f"gotify推送失败, code:{response.status_code}, msg:{response.text}",
                    prefix,
                )
                raise PushException
        else:
            logger.error("gotify推送失败, 请求失败", prefix)
            raise PushException

    def _push_plus_push(
        self, title, content, url=None, pic_url=None, source=None, uid=None
    ):
        """
        推送(pushplus)
        :title: 标题
        :content: 内容
        :url: 跳转地址
        :pic_url：图片地址
        """
        if url:
            content += f"<br/>[链接]({url})"
        if pic_url:
            content += f"<br/><br/><img src='{pic_url}'/>"
        body = {
            "token": f"{self.pushplus_token}",
            "title": f"{title}",
            "content": f"{content}",
            "template": "markdown",
        }
        push_url = "http://www.pushplus.plus/send/"
        response = requests_post(push_url, data=body)
        if response is None:
            logger.error("pushplus推送失败, 请求失败", prefix)
            raise PushException
        try:
            result = json.loads(response.text)
        except json.JSONDecodeError as e:
            content = response.content.decode("utf-8", errors="replace")
            logger.error(f"解析content出错{e}\ncontent:{content}", prefix)
            raise PushException
        if result["code"] == 200:
            logger.debug("pushplus推送成功", prefix)
        else:
            logger.error(
                f'pushplus推送失败, code:{result["code"]}, msg:{result["msg"]}', prefix
            )
            raise PushException

    def _server_chan_push(
        self, title, content, url=None, pic_url=None, source=None, uid=None
    ):
        """
        推送(serverChan)
        :title: 标题
        :content: 内容
        :url: 跳转地址
        """
        if url:
            content += f"\n\n[链接]({url})"
        if pic_url:
            content += f"\n\n![Image]({pic_url})"
        body = {"title": f"{title}", "desp": f"{content}"}
        push_url = f"https://sctapi.ftqq.com/{self.serverChan_sckey}.send"
        response = requests.post(push_url, params=body)
        if check_response_is_ok(response):
            logger.debug("server_chan推送成功", prefix)
        else:
            logger.error("server_chan推送失败", prefix)
            raise PushException

    def _get_wechat_access_token(self):
        access_token = None
        url = "https://qyapi.weixin.qq.com/cgi-bin/gettoken?corpid={corpid}&corpsecret={corpsecret}".format(
            corpid=self.wechat_corp_id, corpsecret=self.wechat_corp_secret
        )
        response = requests_get(url, "推送_wechat_获取access_tokon")
        if check_response_is_ok(response):
            result = json.loads(response.text)
            access_token = result["access_token"]
        return access_token

    def _wechat_push(
        self,
        access_token,
        title,
        content,
        url=None,
        pic_url=None,
        source=None,
        uid=None,
    ):
        """
        推送(wechat)
        :param access_token: 调用接口凭证
        :param title: 标题
        :param content: 内容
        :param url: 跳转url
        :param pic_url: 图片url
        """
        push_url = "https://qyapi.weixin.qq.com/cgi-bin/message/send"
        params = {"access_token": access_token}
        body = {
            "touser": "@all",
            "agentid": self.wechat_agent_id,
            "safe": 0,
            "enable_id_trans": 0,
            "enable_duplicate_check": 0,
            "duplicate_check_interval": 1800,
        }

        if pic_url is None:
            body["msgtype"] = "textcard"
            body["textcard"] = {
                "title": title,
                "description": content,
                "url": url,
                "btntxt": "打开详情",
            }
        else:
            body["msgtype"] = "news"
            body["news"] = {
                "articles": [
                    {
                        "title": title,
                        "description": content,
                        "url": url,
                        "picurl": pic_url,
                    }
                ]
            }

        response = requests_post(
            push_url, "推送_wechat", params=params, data=json.dumps(body)
        )
        logger.info(
            "【推送_wechat】{msg}".format(
                msg="成功" if check_response_is_ok(response) else "失败"
            )
        )

    def _dingtalk_push(
        self, title, content, url=None, pic_url=None, source=None, uid=None
    ):
        """
        推送(dingtalk)
        :param title: 标题
        :param content: 内容
        :param url: 跳转url
        :param pic_url: 图片url
        """
        push_url = "https://oapi.dingtalk.com/robot/send"
        params = {"access_token": self.dingtalk_access_token}
        body = {
            "msgtype": "link",
            "link": {"title": title, "text": content, "messageUrl": url},
        }

        if pic_url is not None:
            body["link"]["picUrl"] = pic_url

        response = requests_post(
            push_url,
            "推送_dingtalk",
            params=params,
            data=json.dumps(body),
        )
        logger.debug(response.json())
        logger.info(
            "【推送_dingtalk】{msg}".format(
                msg="成功" if check_response_is_ok(response) else "失败"
            )
        )


def notify(
    title,
    body,
    on_click=None,
    duration="long",
    scenario="Reminder",
    pic_url=None,
    uid=None,
    source=None,
    **kwargs,
):
    if _notify_hook is not None:
        _notify_hook(
            title,
            body,
            on_click=on_click,
            duration=duration,
            scenario=scenario,
            pic_url=pic_url,
            uid=uid,
            source=source,
            **kwargs,
        )
    if body:
        body = str(body)
        body = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", "", body)
        if len(body) > 200:
            body = body[:200] + "..."
    priority = 6
    push = Push()
    if kwargs.get("audio"):
        priority = 10
    if isinstance(pic_url, list):
        pic_url = pic_url[0]
    # 反代微博图片
    if pic_url and is_proxyable(pic_url):
        if global_config.get("image_proxy", "enable") == "true":
            host = global_config.get("image_proxy", "proxy_host", "127.0.0.1")
            pic_url = _PROXY_SIZE_SEGMENTS.sub("/bmiddle/", pic_url, count=1)
            pic_url = f"http://{host}/proxy?url={quote(pic_url)}"
        else:
            pic_url = None

    push.common_push(title, body, on_click, pic_url, priority, source=source, uid=uid)

    if win_notify:
        if on_click is not None:
            button = {
                "activationType": "protocol",
                "arguments": on_click,
                "content": "打开页面",
            }
        else:
            button = None
        if kwargs.get("image") and (
            global_config.get("windows_toast", "enable_image", "true") != "true"
        ):
            kwargs.pop("image", None)
        if kwargs.get("icon") and (
            global_config.get("windows_toast", "enable_icon", "true") != "true"
        ):
            kwargs.pop("icon", None)
        win_notify(
            title=title,
            body=body,
            duration=duration,
            scenario=scenario,
            button=button,
            on_click=on_click,
            app_id="vtb_dynamic",
            **kwargs,
        )


# 报错告警接入推送
logger.set_error_notifier(partial(notify, source="utils"))
