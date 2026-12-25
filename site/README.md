# 我的 IPTV 订阅

参照 [fanmingming-IPTV](https://github.com/hzwye/fanmingming-IPTV) 的工作流搭建的个人订阅项目：
把原始节目源加工成带 **EPG 节目单 + 台标 + 分组** 的 m3u，托管在 GitHub Pages 上，每天自动更新。

默认节目源：`https://sxdlg.app.workbuddy.host/live.m3u?sharecode=DH573EX7MY`

## 目录结构

```
.
├── scripts/
│   ├── build.py           # 加工脚本：拉取 → 清洗去重 → 补台标/EPG → 生成静态站
│   ├── logos.json         # 台标库文件名索引（来自 fanmingming/live）
│   ├── channel_order.json # 置顶清单 top + 分组固定顺序 sequence
│   ├── channel_filter.json # 英文频道白名单（无中文频道只保留名单内的）
│   ├── sources.json       # 节目源地址列表（新增源改这里）
│   ├── group_rules.json   # 分组规则：改名/换序/合并/隐藏/关键词归类
│   ├── dead_urls.json     # 失效线路黑名单（测活生成，可手动编辑救回）
│   ├── extra_sources.m3u  # 陕西同频段补充源（每周六自动只增不减地并入）
│   ├── public_sources.json # 公开清单来源列表（供 update_extra.py 抓取）
│   ├── update_extra.py    # 定时抓取公开清单并按保底网段筛选补充线路
│   └── source_cache.m3u   # 源站不可用时的回退缓存（首次运行后生成）
├── .github/workflows/update.yml  # 每天 02:23 自动重建发布；每周六 03:17 额外更新补充源
├── site/                  # 构建产物（由 Actions 直接部署到 Pages）
│   ├── live.m3u / live.txt       # 完整版：每个频道保留多条备选线路
│   ├── lite.m3u / lite.txt       # 精简版：每个频道只留一条最优线路
│   ├── permanent.m3u / .txt      # 保底版：陕西 IPTV 及同 IP 段线路
│   ├── index.html         # 订阅说明页
│   └── stats.json         # 统计信息
└── README.md
```

## 本地构建

```bash
python scripts/build.py
```

生成的文件在 `site/`。没有 Python 依赖，标准库即可运行。

## 部署到 GitHub Pages（按顺序做）

1. **新建仓库**：GitHub 右上角 `New repository`，建议 Public（私有仓库的 Pages 需要付费套餐），**不要**勾选初始化 README / .gitignore，保持空仓库。记住仓库名。

2. **上传文件**：进入仓库 → `Add file → Upload files`，把本目录**全部**文件拖进去，务必包含隐藏目录 `.github`（网页上传时可直接拖整个文件夹）。提交。

3. **启用工作流**：点仓库顶部 **Actions** 标签，如果显示 "Workflows aren't being run"，点绿色按钮启用。

4. **设置 Pages 源**：`Settings → Pages → Build and deployment`，Source 选 **GitHub Actions**，保存。
   > 本工作流用官方 `actions/deploy-pages` 直接部署，不依赖推送 `gh-pages` 分支。这样每次运行都必定刷新线上站点，不会出现「分支更新了但站点没动」的问题。

5. **手动跑一次**：左侧选 **更新 IPTV 订阅** → 右侧 `Run workflow` → 选 `main` 分支 → 绿色按钮。等约 1 分钟，出现绿色对勾即成功，线上站点随即更新。

6. **拿到订阅地址**：

   ```
   https://<你的用户名>.github.io/<仓库名>/live.m3u
   https://<你的用户名>.github.io/<仓库名>/lite.m3u
   https://<你的用户名>.github.io/<仓库名>/live.txt
   https://<你的用户名>.github.io/<仓库名>/lite.txt
   ```

   m3u 用于 VLC / PotPlayer / IPTV Pro / Tivimate；txt（`#genre#` 分组格式，线路附 `|User-Agent=`）用于 TVBox / FongMi / APTV。说明页：`https://<你的用户名>.github.io/<仓库名>/`

之后 Actions 会每天北京时间 02:23 自动重建并发布，每周六 03:17 额外抓取公开清单、按 `permanent_hosts.json` 同网段规则只增不减地补充 `extra_sources.m3u` 并立即重建发布，无需手动维护。想立即更新随时去 Actions 点 `Run workflow`；勾选 `强制抓取公开清单更新补充源` 可手动触发一次补充源更新。

> 注：GitHub 对**定时触发**有节能机制——仓库连续 60 天无提交会暂停 cron，一旦你手动 push 或 Run workflow 就会恢复。本项目每天自动运行并部署，通常不会触发该限制。

## 新增 / 更换节目源

编辑 `scripts/sources.json`，往 `sources` 数组里加一行 URL 即可：

```json
{
  "sources": [
    "https://sxdlg.app.workbuddy.host/live.m3u?sharecode=DH573EX7MY",
    "https://另一个源地址/live.m3u"
  ]
}
```

- 脚本会按顺序拉取**所有源并合并**，同频道同线路自动去重。
- 某个源失效不影响其他源——只要还有一个源成功就能正常构建；全部失败才用缓存。
- 删掉某个源：去掉对应那一行。
- 改完在 GitHub 上提交，Run workflow 一次生效。

> 补充说明：也可以通过 Actions Variables 的 `IPTV_SOURCE_URL` 指定单个源，但**它的优先级低于 `sources.json`**——只要 `sources.json` 里有内容，就以它为准。推荐统一用 `sources.json` 管理。

## 其他自定义

在仓库 **Settings → Secrets and variables → Actions → Variables** 里新增：

| 变量名 | 说明 | 默认值 |
| --- | --- | --- |
| `IPTV_EPG_URL` | EPG 节目单地址 | `https://live.fanmingming.com/e.xml` |
| `IPTV_TITLE` | 订阅页标题 | `我的 IPTV 订阅` |

（源地址统一用 `sources.json` 管理，见上一节。）本地构建时也可以用同名环境变量覆盖。

## 多源合并时的分组

频道的分组**取自各源自己的 `group-title` 字段**，脚本不会按频道名自动判断。所以合并多个源时，需要注意分组名是否一致：

- **分组名一致**（如两个源都写"央视频道"）：正常合并，该频道多条线路并列在同一组。
- **分组名不一致**（如源 A 写"央视频道"、源 B 写"央视"）：同一频道会同时出现在两个组（完整版里显示两条）。用 `group_rules.json` 的 `rename` 把别名统一即可：

  ```json
  "rename": {
    "央视": "央视频道",
    "卫视": "卫视频道",
    "CCTV5": "央视频道"
  }
  ```

  归一化后，同一频道的所有线路都归到同一组，跨组重复消失（已实测验证）。
- **源带新分组**：合并后自动多出该组，因不在 `order` 里会排到末尾。想控制位置就把它加进 `order` 数组。
- 新增源后建议本地跑一次 `python scripts/build.py`，然后搜 `site/live.m3u` 里有没有同名频道落到不同组；有就用 `rename` 归并。

## 重新分组（改名 / 合并 / 隐藏 / 关键词归类）

全部通过 `scripts/group_rules.json` 配置，**默认全部留空 = 保持现状**。处理顺序固定为：
`keyword_move（按频道名归类）→ merge（合并）→ hide（隐藏）→ rename（改名）→ order（排序）`。

| 规则 | 作用 | 示例 |
| --- | --- | --- |
| `keyword_move` | 按频道名关键词把频道移到目标分组 | `{"match":"新闻综合","to":"地方资讯","from":"其他频道"}` |
| `merge` | 把 A 组整体并入 B 组 | `"春晚专题": "影视剧场"` |
| `hide` | 隐藏整组（删除该组所有频道） | `["网络直播"]` |
| `rename` | 分组改名 | `"央视频道": "CCTV"` |
| `order` | 分组显示顺序 | 把想靠前的组名往上移 |

要点：
- `keyword_move` 的 `from` 留空表示对所有分组生效；不填则只影响指定源分组。
- **改名或合并后，新组名要写进 `order`** 才能控制它的位置；没写进 `order` 的组一律排在末尾。
- 本规则只改"分组归属和组名"，频道名本身不变；频道在组内的顺序仍由下面的"调整频道顺序"决定。
- 改完本地跑 `python scripts/build.py` 看效果，GitHub 上提交后 Run workflow 生效。

## 调整频道顺序

排序规则是：**分组顺序 → 置顶清单 → 自然排序**。

- **分组顺序**：改 `scripts/build.py` 里的 `GROUP_ORDER` 列表。当前顺序：央视频道 → 卫视频道 → 陕西频道 → 港澳台 → …（其余不动）。
- **陕西频道**：组内按 **省 → 市 → 县** 分层排列。省级为"陕西"开头的频道（一套、二套、新闻资讯等），市级为 `SHAANXI_CITIES` 列表里的 10 个地级市 + 杨凌（西安、咸阳、宝鸡、渭南、延安、汉中、榆林、安康、商洛），其余为县级。中文数字按数值排（一套 → 二套 → 三套）。要增减市级名单改 `SHAANXI_CITIES` 即可。
- **频道顺序**：`scripts/channel_order.json` 中 `top` 是置顶清单（写在最前面的排在最前），`sequence` 是按分组记录的固定顺序表（保持频道名统一前的排列）。想调整某个频道的顺序，改 `top` 或在 `sequence` 对应分组里挪动即可；名字要和 `site/lite.m3u` 里的标准名完全一致。新出现的频道不在 `sequence` 里时按自然排序跟在后面。
- **自然排序**：数字按数值大小排，`CCTV-1 → CCTV-2 → … → CCTV-10`，`CCTV-5+` 紧跟 `CCTV-5`，不再出现 `CCTV-1、CCTV-10、CCTV-2` 这种乱序。

改完本地跑 `python scripts/build.py` 看效果；在 GitHub 上则把改动 commit 推送，工作流下次运行会自动应用。

## 清理失效线路（测活）

线路会随时间失效，用测活脚本挑出打不开的：

```bash
python scripts/check_streams.py              # 测全部线路
python scripts/check_streams.py --workers 60 --timeout 6  # 自定义并发/超时
```

- 脚本用 curl 逐条发 Range 请求（只取头部，不下载流），把失败的写入 `scripts/dead_urls.json` 黑名单。
- 之后 `python scripts/build.py` 会自动跳过黑名单里的线路，频道若所有线路都失效就会消失。
- **务必在前台运行**：如果用后台任务跑，网络请求可能被沙箱/代理拦截，导致大面积误杀（实测误杀率 40%+）。前台跑误杀率约 3%。
- **误杀救回**：有些源有防盗链或只在特定网络可用，从本机测会失败但你能看。把这条 URL 从 `dead` 数组移到 `_keep` 数组，重新 build 即可救回。build.py 和测活脚本都会跳过 `_keep` 里的线路，重跑测活也不会把它们重新屏蔽。
  - 批量救回：按频道名/分组筛出要救的线路，整体移到 `_keep` 即可。例如救回所有 CCTV/CETV/咪咕/陕西频道，可写个小脚本遍历 `dead`，把频道名含 `CCTV`/`CETV` 或分组为 `咪咕频道`/`陕西频道` 的 URL 移过去。
- **手动永久屏蔽**：确定不可用的线路放进 `manual_dead` 数组，重跑测活也不会被冲掉。
- **清空黑名单**：把 `dead` 数组清空，所有线路恢复。
- 测活是**本地操作**，不在 GitHub Actions 里跑（3000 条太慢且易误杀）。测完把 `dead_urls.json` 和重新生成的 `site/*.m3u` 一起提交到 GitHub 即可。

## 屏蔽英文 / 乱码频道

规则：**显示名不含中文的频道，默认屏蔽**，只有列在 `scripts/channel_filter.json` 的 `keep` 里的才保留。带中文的频道不受影响。

- 被屏蔽的：纯英文、韩文、俄文、日文、符号乱码（如 `◉ ‿ ◉`、`ε연두з`、`Perвый…` 等），共约 149 条线路。
- 白名单保留的正规英文频道：`CCTV-4K/8K`、`CETV-1~4`、`CGTN`、`RTHK`、`TVB`、`BBC`、`DW` 等 32 个。
- 想保留某个被屏蔽的英文频道：把它的名字（从原 `lite.m3u` 复制）加进 `keep` 数组。
- 想更激进全部屏蔽：把 `keep` 数组清空即可（注意会连 `CCTV-4K` 等一起屏蔽）。

## 加工规则

- 去掉线路后面的 `$可回放` 之类的备注、空白和空查询串，丢弃非 http(s) 地址。
- 同一频道 + 同一线路去重。
- 台标按频道名匹配 fanmingming 台标库（`/tv/{name}.png`），匹配不到的频道不写 `tvg-logo`，避免错误图标。
- 给 m3u 首行写入 `x-tvg-url`，播放器导入后即可加载 EPG。
- 精简版线路打分：https 优先，剔除带 `expire/sign` 的临时链接和 IPv6 直连地址。

## 免责声明

本项目只整理公开可访问的地址索引，不存储、不转存任何流媒体内容，不保证每条线路长期有效。
请遵守当地法律法规，使用时产生的责任由使用者自行承担。
