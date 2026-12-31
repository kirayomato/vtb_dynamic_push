# vtb_dynamic_push
## 简介

定时检测指定B站的动态更新，直播开播和微博更新。如果发生变化进行推送

本项目基于[nfe-w](https://github.com/nfe-w)的[bili_dynamic_push](https://github.com/nfe-w/bili_dynamic_push)和[weibo_dynamic_push](https://github.com/nfe-w/weibo_dynamic_push/)进行开发，推荐使用本项目前先阅读原项目有关介绍

本项目在原项目的基础上增加了多项功能

1. 支持填写Cookie，获取仅粉丝可见内容，且在Cookie失效时进行提示

    检测微博Cookie是否有效的原理为如果获取的微博列表中存在仅粉见微博，则说明有效，需要提供一个最近发过粉见微博的账号

    目前B站动态必须填写Cookie才能获取，查询直播暂不需要

2. Windows弹窗推送，更加方便桌面用户使用，效果如图

    ![推送示例](example.png)

    点击消息或下方按钮即可打开对应动态/直播间链接

    推送通知使用[win11toast](https://github.com/GitHub30/win11toast)库实现，只支持**Windows10**和**Windows11**


3. 微博和动态检测功能增加头像、签名变化的检测。直播检测功能增加直播间标题、封面变化的检测

4. 通过检测微博数量变化实现监测是否发布或删除了目前不可见的微博；支持检测用户删除了微博或动态。（由于微博api可能返回错误数据所以结果不一定正确）

5. 动态和微博不再按旧 id 过滤：feed 里的条目都会重新解析，旧 id 照常入库、下图、记日志，只是不做新内容通知；已记录的条目每轮比对文字与图片，作者编辑内容时推送「修改了动态/微博」。编辑记录直接留在 `dynamics` 表里，同一个 `item_id` 按 `revision` 存多版本行（`revision=0` 为原始版本）。落库时以表内最新版本为比较基准：内容没变不写新版本行，内容变了才追加一版，因此被误判删除（删除检测只看 feed 内容，平台少返回几条就会误判）后又回到 feed 的动态会自动复活，中间版本也不会被覆盖。

6. 其他更多功能请参考配置

## 运行环境

- [Python 3](https://www.python.org/)

## 使用教程

#### 0. 下载
在[Releases](https://github.com/kirayomato/vtb_dynamic_push/releases)下载最新版本代码压缩包并解压到一个文件夹中

#### 1. 填写config.ini配置信息
首先将文件`config.ini.example`重命名为`config.ini`，并依照如下格式填写参数
`scheduler`下的参数
- `enable` 是否根据活跃度调整轮询间隔，启用时，轮询间隔会根据动态的活跃度动态调整，活跃度标准为七日内动态数
- `max_weight` 单个ID最大权重，轮询间隔为 `sum(weights)/weight*intervals_second`

`weibo`下的参数
- `enable_dynamic_push`是否启用微博推送
- `uid_list`需要扫描的博主uid列表，使用英文逗号分隔
- `intervals_second`每个UID扫描间隔秒数，每轮间隔为`intervals*len(uid_list)`，不建议过于频繁，否则可能触发风控
- `enable_cookie_check`是否启用cookie检测功能，默认关闭
- `cookie_check_uid`检测cookie使用的账号，默认为[Hitomi浅川瞳poi](https://weibo.com/u/1794972577)，需要关注，检测原理为判断是否获取到粉见微博，要求最近25条微博中包含粉见微博。
- `special_list`特别关注列表，使用英文逗号分隔。其中的博主动态会保存所有图片。
- `save_video`是否保存微博视频（含视频微博与实况照片），默认开启。文件保存到`image/{微博昵称}/video/`下，实况照片存为`.mov`，视频微博存为`.mp4`（优先720p直链）。

`bili`下的参数
- `enable_dynamic_push`是否启用B站动态推送
- `dynamic_uid_list`需要扫描动态的up主uid列表，使用英文逗号分隔
- `dynamic_intervals_second`每个UID扫描间隔秒数，每轮间隔为`intervals*len(uid_list)`，不建议过于频繁，否则可能触发风控

- `enable_living_push`是否启用开播推送
- `dynamic_uid_list`需要扫描直播的up主uid列表，使用英文逗号分隔。注意是uid而不是直播间号
- `special_list`特别关注列表，使用英文逗号分隔。其中的UP主动态会保存所有图片；开播推送会增加响铃提示，且需要同时填写在`live_uid_list`中
- `live_intervals_second`直播扫描间隔秒数，不建议设置太频繁，否则可能触发风控

`afd`下的参数
- `enable_dynamic_push`是否启用爱发电推送 
- `uid_list`爱发电查询uid列表，使用英文逗号分隔
- `intervals_second`每个UID扫描间隔秒数，每轮间隔为`intervals*len(uid_list)`，不建议过于频繁，否则可能触发风控

`push_serverChan`下的参数

- `enable`是否启用serverChan推送
- `serverChan_SCKEY`参考 https://sct.ftqq.com
- `whitelist`业务推送白名单，每项为 `来源:uid`，英文逗号分隔（如 `query_bilidynamic:12345,query_weibodynamic:*`），任一侧写 `*` 表示不限，留空不限制；告警通知不受限制

`push_gotify`下的参数

- `enable`是否启用gotify推送
- `gotify_url`gotify推送地址
- `gotify_token`gotify推送token
- `whitelist`业务推送白名单，每项为 `来源:uid`，英文逗号分隔（如 `query_bilidynamic:12345,query_weibodynamic:*`），任一侧写 `*` 表示不限，留空不限制；告警通知不受限制


`push_pushplus`下的参数

- `enable`是否启用pushplus推送
- `pushplus_token`推送token，参考 https://www.pushplus.plus/
- `whitelist`业务推送白名单，每项为 `来源:uid`，英文逗号分隔（如 `query_bilidynamic:12345,query_weibodynamic:*`），任一侧写 `*` 表示不限，留空不限制；告警通知不受限制

`push_wechat`下的参数

- `enable`是否启用微信推送
- `corp_id`企业id
- `agent_id`应用id
- `corp_secret`应用Secret
- `whitelist`业务推送白名单，每项为 `来源:uid`，英文逗号分隔（如 `query_bilidynamic:12345,query_weibodynamic:*`），任一侧写 `*` 表示不限，留空不限制；告警通知不受限制

`push_dingtalk`下的参数

- `enable`是否启用钉钉bot推送
- `access_token`机器人access_token
- `whitelist`业务推送白名单，每项为 `来源:uid`，英文逗号分隔（如 `query_bilidynamic:12345,query_weibodynamic:*`），任一侧写 `*` 表示不限，留空不限制；告警通知不受限制

`push_qqbot`下的参数

- `enable`是否启用QQ官方机器人私聊推送
- `appid`机器人appid，在 https://q.qq.com 机器人后台获取
- `secret`机器人secret，与appid同一处获取
- `openid`推送目标openid，留空则机器人收到私聊消息时自动记录到 `data/qqbot_openid.json`（可通过给机器人发一条私聊完成绑定，无需手动填写）
- `whitelist`业务推送白名单，每项为 `来源:uid`，英文逗号分隔（如 `query_bilidynamic:12345,query_weibodynamic:*`），任一侧写 `*` 表示不限，留空不限制；告警通知不受限制

`scheduler`下的参数
- `enable` 是否根据活跃度调整轮询间隔，开启后会根据账号七日内的动态数量分配轮询权重，越活跃的账号将检测更频繁
- `max_weight` 每个账号的最大权重，范围为 [1, 20]

`image_proxy`下的参数
- `enable` 是否启用图片反代服务。由于微博图片限制headers，在推送中直接使用图片链接将会无法显示图片，需要使用反代服务
- `proxy_host` 格式 `{IP}:{PORT}` 图片链接会被替换为 `http://{proxy_host}/proxy?url={image_url}` 需要接收信息的一方可以访问到 `proxy_host`

`windows_toast`下的参数
- `enable_image` Windows 弹窗通知是否显示图片，设为 `false` 关闭
- `enable_icon` Windows 弹窗通知是否显示头像，设为 `false` 关闭

#### 2.填写Cookie

在`BiliCookies.json`文件中填写b站Cookie，在`WeiboCookies.json`文件中填写微博Cookie

微博Cookie需要在 https://m.weibo.cn/ 中登陆进行获取，有时候即使已经登陆了获取的Cookie也会出现不完整的情况，需要重新登陆

Cookie有两种填写格式，程序会自动识别：

1. JSON 格式（旧格式，向后兼容），结构如下
```
[
{
    "name1": xxx,
    "value1": xxx
}，
{
    "name2": xxx,
    "value2": xxx
},
......
]
```
2. 原始 Cookie 头字符串格式：直接粘贴开发者工具里复制到的 `name=value; name=value; ...` 形式（可带可选 `Cookie:` 前缀），例如
```
SESSDATA=xxxx; bili_jct=yyyy; ...
```

推荐使用[EditThisCookie](https://chromewebstore.google.com/detail/editthiscookie-v3/ojfebgpkimhlhcblbalbfjblapadhbol)插件，导出后全部复制进去即可（导出的 JSON 或字符串均可直接粘贴）
#### 3.安装第三方库

`pip install -r requirements.txt -i https://pypi.tuna.tsinghua.edu.cn/simple/`

#### 4.启动脚本

`python main.py`

启动图片反代服务
`python image_proxy.py`

打开
`http://localhost:5000/`访问简易web界面

web界面顶部提供「SQL 浏览器」，可直接查看 `data/state.db` 中的表结构与数据（只读）

- 仅支持单条 `SELECT` / `WITH` / `VALUES` / `EXPLAIN` / `PRAGMA` 语句，`UPDATE`、`DELETE`、`DROP`、`ATTACH` 等会被拒绝
- 单次最多返回 1000 行，执行超过 5 秒会被自动中断，避免误写全表扫描拖慢服务
- 点击左侧表名可查看字段结构，并按该表的时间列倒序预览前 100 行（如 `dynamics.ts`、`kv.updated_at`，新的在前）；`Ctrl+Enter` 快捷执行
- `dynamics` 表主键为 `(platform, uid, item_id, revision)`，同一条动态被编辑后会多出一行版本记录。查看某条的编辑历史：`SELECT * FROM dynamics WHERE item_id = '动态id' ORDER BY revision`（`edited_at` 为该版本的编辑时间，原始版本为空）

#### 5.服务端-客户端模式（可选）

默认 `[client] role = server`，与上面的独立运行完全相同。若希望一台机器只抓取数据、其他机器接收通知并各自落库，可拆分运行：

- 服务端：`config.ini` 中设置 `[server] token = 任意随机串`（留空则启动时自动生成、写回配置文件并在日志中打印），照常启动 `python main.py`。服务端执行完整管线（落库、下图、通知），同时通过 `/api/snapshot/*` 暴露每个用户最近一次抓取快照（兼容旧客户端），通过 `/api/snapshots/*` 按游标增量批量暴露快照（只返回请求的 `uids` 列表），通过 `/api/issues` 暴露抓取阶段的告警日志与通知；带 `Accept-Encoding: gzip` 的响应会经 gzip 压缩。所有接口都要求请求头 `X-Token` 与服务端 token 一致，token 留空时拒绝全部请求。
- 客户端：在另一台机器或另一个目录放一份 `config.ini`，设置 `[client] role = client`、`server_url = http://服务端地址:5000`、`token = 与服务端一致`。客户端同样启动 `python main.py`，但不再查询各平台，而是用游标增量从服务端批量拉取快照后执行与本地运行相同的处理管线（state.db、图片、日志、通知、web 面板都保留在自己的目录）。请求会携带本地的 uid 列表，服务端只返回这些 uid 的快照。
- 客户端的平台开关与 uid 列表优先用本地配置，留空时沿用服务端下发的目标配置（`/api/targets`），因此客户端可以在服务端开启的前提下自行关闭某个平台；本地填写的 uid 不在服务端目标列表中时会打印警告（服务端不会抓取这些 uid）。若在 `[client]` 设置 `sync_weibo_uids` / `sync_bili_dynamic_uids` / `sync_bili_live_uids` / `sync_afd_uids` 为 `true`，则对应 uid 列表始终跟随服务端目标配置，忽略本地填写（平台开关仍按上述规则）。拉取间隔也优先取 `[client]` 下的 `bili_dynamic_intervals_second` / `bili_live_intervals_second` / `weibo_intervals_second` / `afd_intervals_second`，留空时沿用对应平台的 `intervals_second`。本地配置仍需保留特别关注列表、通知与图片相关配置；Cookie 可留空。
- 服务端重启后快照清空，客户端会短暂跳过若干轮，等服务端重新抓到数据后自动恢复。
## 声明

- 本仓库发布的`vtb_dynamic_push`项目中涉及的任何脚本，仅用于测试和学习研究，禁止用于商业用途
- `kirayomato` 对任何脚本问题概不负责，包括但不限于由任何脚本错误导致的任何损失或损害
- 以任何方式查看此项目的人或直接或间接使用`vtb_dynamic_push`项目的任何脚本的使用者都应仔细阅读此声明
- `kirayomato` 保留随时更改或补充此免责声明的权利。一旦使用并复制了任何相关脚本或`vtb_dynamic_push`项目，则视为已接受此免责声明
- 本项目遵循`MIT LICENSE`协议，如果本声明与`MIT LICENSE`协议有冲突之处，以本声明为准
