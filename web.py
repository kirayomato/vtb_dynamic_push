import configparser
import json
import os
import re
from collections import deque
from datetime import datetime
from dataclasses import dataclass, asdict
from fastapi import FastAPI, Request, Body
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates
from fastapi.staticfiles import StaticFiles

# 日志转发：把 logger 的日志接入内存存储供面板展示
from logger import output_stream

app = FastAPI()
app.add_middleware(GZipMiddleware, minimum_size=500)
templates = Jinja2Templates(directory="templates")
app.mount("/static", StaticFiles(directory="static"), name="static")

# 配置
LEVEL_COLORS = {
    "ERROR": "#FF0000",
    "WARNING": "#FFFF00",
    "DEBUG": "#80FFFF",
    "INFO": "#FFFFFF",
}
ANSI_COLORS = {
    30: "#000000",
    31: "#FF0000",
    32: "#00FF00",
    33: "#FFFF00",
    34: "#0000FF",
    35: "#FF00FF",
    36: "#8080FF",
    37: "#FFFFFF",
    90: "#808080",
    91: "#FF8080",
    92: "#80FF80",
    93: "#FFFF80",
    94: "#00FFFF",
    95: "#80FFFF",
    96: "#FF80FF",
    97: "#FFFFFF",
}
ANSI_RE = re.compile(r"\x1b\[([0-9;]+)m")
URL_RE = re.compile(r"url: (https?://\S+)")


@dataclass
class LogEntry:
    id: int
    timestamp: str
    message: str
    color: str
    level: str
    urls: list[str] | None
    raw: str


class LogStore:
    def __init__(self, max_size=1000):
        self.logs = deque(maxlen=max_size)
        self.id = 0
        self.last_hash = None

    def add(self, text: str):
        text = text.strip()
        if not text or hash(text) == self.last_hash:
            return
        self.last_hash = hash(text)
        text = text.split("|")
        # 解析级别和颜色
        level, color = "INFO", LEVEL_COLORS["INFO"]
        for lvl, clr in LEVEL_COLORS.items():
            if lvl in text[3]:
                level, color = lvl, clr
                break

        # 处理ANSI转义
        def replace_ansi(m):
            nonlocal color
            code = int(m.group(1).split(";")[0])
            color = ANSI_COLORS.get(code, color)
            return ""

        text[4] = ANSI_RE.sub(replace_ansi, text[4])
        message = "|".join(text[:3] + [text[4]])
        # 提取URL
        urls = [match.group(1) for match in URL_RE.finditer(text[4])]

        self.logs.append(
            asdict(
                LogEntry(
                    id=self.id,
                    timestamp=datetime.now().isoformat(),
                    message=message,
                    color=color,
                    level=level,
                    urls=urls if urls else None,
                    raw=text,
                )
            )
        )
        self.id += 1

    def get_since(self, since_id: int, limit: int = 25) -> list:
        """获取指定ID之后的新日志"""
        return [log for log in reversed(self.logs) if log["id"] > since_id][:limit][
            ::-1
        ]

    def get_latest(self, limit: int = 25) -> list:
        """获取最新日志"""
        return list(self.logs)[-limit:][::-1]

    def get_history(
        self, before_id: int | None, limit: int = 25
    ) -> tuple[list, int | None, bool]:
        """获取历史日志，返回 (日志列表, 最旧ID, 是否还有更多)"""
        logs_list = list(self.logs)

        if before_id is None:
            result = logs_list[-limit:][::-1]
        else:
            idx = next(
                (i for i, log in enumerate(logs_list) if log["id"] == before_id), None
            )
            result = logs_list[max(0, idx - limit) : idx][::-1] if idx else []

        oldest_id = result[-1]["id"] if result else None
        has_more = len(result) == limit and oldest_id and oldest_id > 0
        return result, oldest_id, has_more


log_store = LogStore()

# 把日志流接到内存存储，供 web 面板轮询展示
output_stream.subscribe(log_store.add)

# 调度器注册表：由 main.py 在运行时填充（键为线程名，值为 Scheduler 实例）
scheduler_registry: dict = {}


# 路由
@app.get("/", response_class=HTMLResponse)
async def index(request: Request):
    return templates.TemplateResponse("index.html", {"request": request})


@app.get("/logs")
async def get_logs(since_id: int = 0, limit: int = 100):
    logs = log_store.get_since(since_id, limit)
    return {"logs": logs, "latest_id": log_store.id - 1, "has_more": len(logs) == limit}


@app.get("/logs/latest")
async def get_latest(limit: int = 100):
    return {"logs": log_store.get_latest(limit), "total": len(log_store.logs)}


@app.get("/logs/history")
async def get_history(before_id: int = None, limit: int = 50):
    logs, oldest_id, has_more = log_store.get_history(before_id, limit)
    return {
        "logs": logs,
        "oldest_id": oldest_id,
        "has_more": has_more,
        "total_loaded": len(logs),
    }


@app.post("/add_log")
async def add_log(content: str = Body(..., media_type="text/plain")):
    """添加日志用于测试"""
    try:
        log_store.add(content)
        return {"message": "日志添加成功", "id": log_store.id - 1}
    except Exception as e:
        return {"error": f"添加日志失败: {e}"}


@app.post("/add_log_raw")
async def add_log_raw(content: str = Body(..., media_type="text/plain")):
    """添加日志用于测试"""
    try:
        log_store.logs.append(
            asdict(
                LogEntry(
                    id=log_store.id,
                    timestamp=datetime.now().isoformat(),
                    message=content,
                    color="#80FFFF",
                    level="DEBUG",
                    urls=None,
                    raw=content,
                )
            )
        )
        log_store.id += 1
        return {"message": "日志添加成功", "id": log_store.id - 1}
    except Exception as e:
        return {"error": f"添加日志失败: {e}"}


@app.post("/write-{file_type}")
async def write_cookies(
    file_type: str, content: str = Body(..., media_type="text/plain")
):
    filename = {"weibo": "WeiboCookies.json", "bili": "BiliCookies.json"}.get(file_type)
    if not filename:
        return {"error": "无效的类型"}
    try:
        # 同时支持浏览器导出的 JSON 数组/对象，与 `name=value; ...` 原始字符串
        from config import parse_cookie, cookie_path

        if not parse_cookie(content):
            return {
                "error": "Cookie格式无效：需为JSON数组/对象，或 `name=value; ...` 字符串"
            }
        with open(cookie_path(filename), "w", encoding="utf-8") as f:
            f.write(content)
        return {"message": "保存成功"}
    except Exception as e:
        return {"error": f"保存失败: {e}"}


@app.get("/config")
async def get_config():
    """获取config.ini配置"""
    try:
        from config import global_config

        config = global_config._config
        result = {}
        for section in config.sections():
            result[section] = dict(config[section])
        return {"config": result}
    except Exception as e:
        return {"error": f"读取配置失败: {e}"}


@app.post("/config")
async def save_config(config_data: dict = Body(...)):
    """保存config.ini配置"""
    try:
        from config import global_config, config_path

        config = global_config._config
        with global_config._lock:
            for section, options in config_data.items():
                if not config.has_section(section):
                    config.add_section(section)
                for key, value in options.items():
                    config.set(section, key, str(value))

            with open(config_path(), "w", encoding="utf-8") as f:
                config.write(f)

        return {"message": "配置保存成功"}
    except Exception as e:
        return {"error": f"保存配置失败: {e}"}


@app.get("/config/export")
async def export_config():
    """导出当前内存中的 config.ini 原文"""
    try:
        import io
        from fastapi.responses import Response
        from config import global_config

        with global_config._lock:
            buf = io.StringIO()
            global_config._config.write(buf)
        return Response(
            content=buf.getvalue(),
            media_type="text/plain; charset=utf-8",
            headers={"Content-Disposition": 'attachment; filename="config.ini"'},
        )
    except Exception as e:
        return {"error": f"导出配置失败: {e}"}


@app.post("/config/import")
async def import_config(content: str = Body(..., media_type="text/plain")):
    """用 config.ini 原文全量替换当前配置并写回磁盘"""
    try:
        from config import global_config, config_path

        parser = configparser.ConfigParser(interpolation=None)
        parser.read_string(content.lstrip("\ufeff"))
        if not parser.sections():
            return {"error": "导入内容不包含任何配置分组"}

        with global_config._lock:
            config = global_config._config
            config.clear()
            for section in parser.sections():
                config.add_section(section)
                for key, value in parser.items(section):
                    config.set(section, key, value)
            with open(config_path(), "w", encoding="utf-8") as f:
                config.write(f)

        return {"message": "配置导入成功"}
    except configparser.Error as e:
        return {"error": f"配置文件格式错误: {e}"}
    except Exception as e:
        return {"error": f"导入配置失败: {e}"}


@app.get("/user_info/bili/batch")
async def get_bili_user_info_batch(uids: str):
    """批量获取B站用户信息，uids为逗号分隔"""
    try:
        from query_bili import USER_NAME_DICT

        uid_list = uids.split(",")
        result = {}

        for uid in uid_list:
            uid = uid.strip()
            if not uid:
                continue

            # 直播与动态共用同一份昵称
            result[uid] = USER_NAME_DICT.get(uid)

        return result
    except Exception as e:
        return {"error": str(e)}


@app.get("/user_info/weibo/batch")
async def get_weibo_user_info_batch(uids: str):
    """批量获取微博用户信息，uids为逗号分隔"""
    try:
        from query_weibo import USER_NAME_DICT

        uid_list = uids.split(",")
        result = {}

        for uid in uid_list:
            uid = uid.strip()
            if not uid:
                continue

            result[uid] = USER_NAME_DICT.get(uid)

        return result
    except Exception as e:
        return {"error": str(e)}


# ---------------- 只读 SQL 浏览器 ----------------
# 数据落库在 data/state.db，这里只暴露查询能力：写出、改结构、ATTACH 等
# 全部在 storage 层被拒绝（白名单 + query_only + authorizer 三层拦截）。


@app.get("/sql/tables")
def sql_tables():
    """列出数据库中的表/视图及行数，供 SQL 浏览器侧栏展示"""
    try:
        from storage import list_tables, db_path

        return {"tables": list_tables(), "db": os.path.basename(db_path())}
    except Exception as e:
        return {"error": f"读取表列表失败: {e}"}


@app.get("/sql/schema")
def sql_schema(table: str):
    """获取指定表/视图的字段、索引与建表语句"""
    try:
        from storage import table_schema

        return table_schema(table)
    except Exception as e:
        return {"error": f"读取表结构失败: {e}"}


@app.post("/sql/query")
def sql_query(payload: dict = Body(...)):
    """执行一条只读 SQL。payload: {"sql": "...", "limit": 500}

    仅放行单条 SELECT/WITH/VALUES/EXPLAIN/PRAGMA 语句，写操作返回 error。
    这里刻意用同步 def：查询最长可跑 5 秒，交给 FastAPI 的线程池执行，
    避免阻塞事件循环把日志轮询和调度器面板一起卡住。
    """
    try:
        from storage import run_readonly_query

        return run_readonly_query(payload.get("sql", ""), payload.get("limit"))
    except Exception as e:
        return {"error": f"查询失败: {e}"}


# 调度器名称（线程名）到中文显示名的映射
SCHEDULER_LABELS = {
    "weibo": "微博动态",
    "bili_dy": "B站动态",
}

# 允许配置静态权重的调度器（与 Scheduler 实例名一一对应）
ALLOWED_SCHEDULERS = ("weibo", "bili_dy")


@app.get("/scheduler")
async def get_scheduler_info():
    """获取各调度器的实时状态（权重、访问次数、平均间隔等）"""
    try:
        from config import global_config as config

        sched_enable = config.get("scheduler", "enable") == "true"
        max_weight = int(config.get("scheduler", "max_weight") or 10)

        info = {}
        for name, sched in scheduler_registry.items():
            if sched is None:
                continue
            data = sched.get_info()
            data["enable"] = sched_enable
            data["max_weight"] = max_weight
            data["label"] = SCHEDULER_LABELS.get(name, name)
            info[name] = data

        return {
            "scheduler": info,
            "registered": list(scheduler_registry.keys()),
        }
    except Exception as e:
        return {"error": f"读取调度器失败: {e}"}


@app.post("/scheduler/static_weight")
async def set_static_weight(payload: dict = Body(...)):
    """设置/清除某个调度器下某个目标的静态固定权重。
    payload: {"scheduler": "weibo"|"bili_dy", "uid": "...", "weight": <float|null>}，
    weight 为 null/空 表示清除固定。静态权重按调度器分别存储在 [scheduler] 的
    static_weight_{scheduler} 配置项中，互不干扰。
    """
    try:
        from config import global_config as config, config_path

        scheduler_name = payload.get("scheduler")
        if scheduler_name not in ALLOWED_SCHEDULERS:
            return {"error": "缺少或无效的 scheduler 参数"}
        uid = str(payload.get("uid", "")).strip()
        weight = payload.get("weight")
        if not uid:
            return {"error": "缺少uid"}

        cfg_key = f"static_weight_{scheduler_name}"
        c = config._config
        # 加锁读写，避免与后台 config 刷新线程竞争
        with config._lock:
            raw = c.get("scheduler", cfg_key, fallback="")
            mapping = {}
            for part in (raw or "").split(","):
                part = part.strip()
                if part and ":" in part:
                    k, _, v = part.partition(":")
                    mapping[k.strip()] = v.strip()

            if weight is None or str(weight).strip() == "":
                mapping.pop(uid, None)
            else:
                try:
                    w = float(weight)
                    if w <= 0:
                        return {"error": "权重必须大于0"}
                except ValueError:
                    return {"error": "权重格式错误"}
                mapping[uid] = str(w)

            new_str = ",".join(f"{k}:{v}" for k, v in mapping.items())
            c.set("scheduler", cfg_key, new_str)
            with open(config_path(), "w", encoding="utf-8") as f:
                c.write(f)

        return {
            "message": "保存成功",
            "scheduler": scheduler_name,
            "static_weight": new_str,
        }
    except Exception as e:
        return {"error": f"保存失败: {e}"}


from remote_api import router as remote_router

app.include_router(remote_router)


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=8000)
