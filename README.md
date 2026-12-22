# 我的 IPTV 订阅

参照 [fanmingming-IPTV](https://github.com/hzwye/fanmingming-IPTV) 的工作流搭建的个人订阅项目：
把原始节目源加工成带 **EPG 节目单 + 台标 + 分组** 的 m3u，托管在 GitHub Pages 上，每天自动更新。

默认节目源：`https://vod-relay-index.app.workbuddy.host/live.m3u?sharecode=DH573EX7MY`

## 目录结构

```
.
├── scripts/
│   ├── build.py           # 加工脚本：拉取 → 清洗去重 → 补台标/EPG → 生成静态站
│   ├── logos.json         # 台标库文件名索引（来自 fanmingming/live）
│   ├── channel_order.json # 置顶频道清单（可选，改这里调整频道顺序）
│   ├── channel_filter.json # 英文频道白名单（无中文频道只保留名单内的）
│   ├── sources.json       # 节目源地址列表（新增源改这里）
│   └── source_cache.m3u   # 源站不可用时的回退缓存（首次运行后生成）
├── .github/workflows/update.yml  # 每天 02:00（北京时间）自动重建并发布
├── site/                  # 构建产物（发布到 gh-pages 分支）
│   ├── live.m3u           # 完整版：每个频道保留多条备选线路
│   ├── lite.m3u           # 精简版：每个频道只留一条最优线路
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

3. **开启 Actions 写权限（关键，90% 的失败都在这里）**：
   `Settings → Actions → General → Workflow permissions`，勾选 **Read and write permissions**，并勾上 `Allow GitHub Actions to create and approve pull requests`，保存。
   > 不设置这一步，工作流推送 `gh-pages` 分支时会报 `Permission denied`。

4. **启用工作流**：点仓库顶部 **Actions** 标签，如果显示 "Workflows aren't being run"，点绿色按钮启用。

5. **手动跑一次**：左侧选 **更新 IPTV 订阅** → 右侧 `Run workflow` → 选 `main` 分支 → 绿色按钮。等约 1 分钟，出现绿色对勾即成功，同时会自动创建 `gh-pages` 分支。

6. **设置 Pages 源**：`Settings → Pages → Build and deployment`，Source 选 **Deploy from a branch**，分支选 `gh-pages`、目录选 `/(root)`，保存。等 1-2 分钟生效。

7. **拿到订阅地址**：

   ```
   https://<你的用户名>.github.io/<仓库名>/live.m3u
   https://<你的用户名>.github.io/<仓库名>/lite.m3u
   ```

   说明页：`https://<你的用户名>.github.io/<仓库名>/`

之后 Actions 会每天北京时间 02:00 自动重建并发布，无需手动维护。想立即更新随时去 Actions 点 `Run workflow`。

> 注：GitHub 对**定时触发**有节能机制——仓库连续 60 天无提交会暂停 cron，一旦你手动 push 或 Run workflow 就会恢复。本项目每天自动 push 到 `gh-pages`，通常不会触发该限制。

## 新增 / 更换节目源

编辑 `scripts/sources.json`，往 `sources` 数组里加一行 URL 即可：

```json
{
  "sources": [
    "https://vod-relay-index.app.workbuddy.host/live.m3u?sharecode=DH573EX7MY",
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

## 调整频道顺序

排序规则是：**分组顺序 → 置顶清单 → 自然排序**。

- **分组顺序**：改 `scripts/build.py` 里的 `GROUP_ORDER` 列表。当前顺序：央视频道 → 卫视频道 → 陕西频道 → 港澳台 → …（其余不动）。
- **陕西频道**：组内按 **省 → 市 → 县** 分层排列。省级为"陕西"开头的频道（一套、二套、新闻资讯等），市级为 `SHAANXI_CITIES` 列表里的 10 个地级市 + 杨凌（西安、咸阳、宝鸡、渭南、延安、汉中、榆林、安康、商洛），其余为县级。中文数字按数值排（一套 → 二套 → 三套）。要增减市级名单改 `SHAANXI_CITIES` 即可。
- **置顶频道**：编辑 `scripts/channel_order.json` 的 `top` 数组，把频道名按你想要的顺序写进去即可，写在最前面的排在最前。名字要和源里的频道名完全一致（可从 `site/lite.m3u` 里复制）。不在清单里的频道按自然排序跟在后面。
- **自然排序**：数字按数值大小排，`CCTV-1 → CCTV-2 → … → CCTV-10`，`CCTV-5+` 紧跟 `CCTV-5`，不再出现 `CCTV-1、CCTV-10、CCTV-2` 这种乱序。

改完本地跑 `python scripts/build.py` 看效果；在 GitHub 上则把改动 commit 推送，工作流下次运行会自动应用。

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
