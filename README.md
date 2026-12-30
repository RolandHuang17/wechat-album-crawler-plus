# wechat-album-crawler-plus

微信公众号**合集**归档工具：给一篇合集里的文章，把整栏文章连同**原图**抓下来，存成图文并茂的 Markdown。
不登录、零第三方依赖（Python 3.9+ 标准库），重点解决原项目在真实批量抓取里会踩的坑。

> 思路参考 [shexiaobin/wechat-album-crawler](https://github.com/shexiaobin/wechat-album-crawler)。
> 原仓库未声明 License 且存在下表中的问题，因此本仓库为**独立重写**（未复制其代码），并补齐了工程化能力。

## 相比原项目改进了什么

| 原项目的问题 | 本项目的做法 |
|---|---|
| `fetch_url` 只捕获 HTTP/URL 错误，文章页 4MB+ 传一半断掉（`IncompleteRead`）整次抓取直接崩溃 | 统一 `HttpClient`：网络异常 / 超时 / 5xx / 429 退避重试 3 次，4xx 不重试；默认 gzip 传输（4MB 页面传输量降到约 1/5） |
| 没有断点续跑，中断后重跑要把已抓的几百篇全部重新请求一遍 | 以 `articles.json` 为清单：正文和图片都在的文章自动跳过；`--limit` 分片跑，随时中断随时续 |
| 遇到微信验证页写死 `sleep(600)`，人在电脑前也干等 10 分钟，且没人管就反复被拦 | 触发验证时**自动在系统浏览器打开被拦文章页**，请人手动通过，脚本每 15 秒探测、放行即续（`--no-assist` 可关闭） |
| 正文解析深度计数没处理 `br`/`img` 等空元素，`js_content` 结束后还在吞文本，每篇正文尾部都混进「预览时标签不可点 / 不喜欢 / 微信扫一扫 / 关注该公众号…」 | 正确区分 void 元素，正文在 `#js_content` 闭合处干净收尾（并保留 UI 尾巴兜底清理） |
| 只存纯文字，图片一律丢掉；视频帖（`mpvideo` iframe）没有图片就什么图都没有 | 图片**按正文原始位置**原位插入；`data-src` 原图下载到 `images/<文章>/NN.<ext>`；视频帖抓 `data-cover` 封面插在原位并记录 `video_ids`；`--images remote/none` 可选 |
| 短链（`/s/xxx`）和长链（`?__biz=…&mid=…&idx=…`）被当成两篇，同一篇文章在 `articles.json` 里出现两次 | 从页面 `var biz/mid/idx` 解析真实身份，短链自动升级成 `mid:idx` 规范 key，与合集条目合并为一条 |
| 正文 HTML 全部拍平成纯文本，标题 / 列表 / 加粗 / 链接结构丢失 | 按结构输出 Markdown：`###` 小标题、`- ` 列表、`**加粗**`、`[文字](链接)`、`---` 分隔线 |
| 默认会把所有页面里出现的合集、同号文章链接都递归爬下去，想只抓指定专栏不行 | 默认只抓种子页所在的合集；要扩散请显式 `--follow` |
| `create_time` 类型混乱（字符串 / null 混用）、封面种子条目缺时间缺合集、没有目录索引 | 统一清单字段（`key/title/link/create_time/album/file/images/image_count/text_chars/video_ids/video_cover`），并自动生成 `index.md` 目录表 |
| 没有增量更新（新版微信读书接口已不可用），只能全量重跑 | `--update`：合集从新到旧翻页，整页都已完成就停，只抓新增文章，适合挂 cron |
| 单篇失败只是打一行 `NOBODY`，没有汇总，也不知道最后缺了什么 | 结尾汇总完成/未完成/失败清单，有失败时退出码为 2；未完成的下次自动重试 |
| 无测试、无打包，只能当脚本跑 | `wxalbum` 包 + `python3 -m wxalbum` / `pip install -e .` 后 `wxalbum` 命令；38 个单元测试覆盖解析、重试、续跑、增量、去重 |
| 文件名冲突会静默覆盖；标题含 `\|` 在 Markdown 表格里会破坏排版 | 重名自动加 `_2` 后缀；索引表转义 `\|`、含括号路径自动用 `<…>` 包裹 |

## 安装

```bash
# 方式一：不安装，直接在仓库根目录运行（零依赖，Python 3.9+）
python3 -m wxalbum --help

# 方式二：可编辑安装，得到 wxalbum 命令
pip install -e .
wxalbum --help
```

## 快速开始

```bash
# 1) 给一篇合集里的任意文章：自动识别公众号 + 合集，全量归档（正文 + 原图）
wxalbum 'https://mp.weixin.qq.com/s/xxxx' -o output/某公众号

# 2) 种子页被拦 / 手里没有种子：直接指定 __biz 和 album_id（可重复 --album）
wxalbum --biz 'MzA5OTcyNzM1MQ==' --album 1505408485298126848 -o output/某公众号
```

合集 ID 与 `__biz` 的查看方式：浏览器打开该公众号任意一篇文章，页面源码里搜 `album_id=` 和 `var biz`；
合集列表接口形如 `https://mp.weixin.qq.com/mp/appmsgalbum?action=getalbum&__biz=<biz>&album_id=<id>&count=20&f=json`。

### 增量更新（适合 cron）

```bash
wxalbum 'https://mp.weixin.qq.com/s/xxxx' -o output/某公众号 --update
```

从新到旧翻合集，某一页 20 篇全都已完成就停；没有新文章时几乎零开销。

```cron
# 每周一 09:00 增量一次
0 9 * * 1 cd /path/to/project && /usr/bin/python3 -m wxalbum 'https://mp.weixin.qq.com/s/xxxx' -o output/某公众号 --update >> crawl.log 2>&1
```

### 其它常用参数

```bash
--images download|remote|none   # 默认 download：下载原图并原位插入；remote 保留远程图链；none 不要图片
--follow                        # 继续抓文章页里出现的其它合集 / 同号文章链接（默认只抓种子页的合集）
--since 2026-01-01 --until 2026-06-30   # 按发布日期过滤
--limit 50                      # 本次最多抓 50 篇，其余留给下次续跑
--delay-min 2 --delay-max 4    # 每篇之间的随机间隔（秒）
--no-assist                     # 遇到验证页不弹浏览器，只按 --block-wait 等
--verify-wait 300 --block-wait 600 --max-blocks 3
--timeout 30 --retries 3
--cookie '...'                  # 可选；默认读环境变量 WECHAT_COOKIE
```

完整说明见 `wxalbum --help`。

## 输出结构

```
output/某公众号/
├── articles/                          # 每篇一个 Markdown，图片原位插入
│   └── 20261230_附总榜_中卫TOP10榜（12.30）.md
├── images/                            # 图片按文章分目录（与 md 同名），NN 为正文出现顺序
│   └── 20261230_附总榜_中卫TOP10榜（12.30）/
│       ├── 01.png
│       └── 02.png
├── articles.json                      # 清单（见下）
├── albums.json                        # 合集元信息：{album_id: {title, count}}
└── index.md                           # 按日期倒序的目录表：日期 / 标题 / 图片数
```

`articles.json` 每条记录（也就是断点续跑的清单）：

| 字段 | 说明 |
|---|---|
| `key` | 去重 key：`<mid>:<idx>`（长链与短链最终都会归一到这里），异常情况为 `s:<id>` 或链接本身 |
| `title` / `link` | 标题 / 原文链接（用户给的种子短链会原样保留） |
| `create_time` / `publish_time` | 发布时间戳（int）/ 格式化时间（本地时区） |
| `album` | 所属合集名列表 |
| `file` | 正文 Markdown 路径（相对输出目录）；为 `null` 表示尚未完成 |
| `images` | 本地图片路径列表（含视频封面） |
| `image_count` | 图片数量 |
| `text_chars` | 去掉占位符后的正文字符数（不含空白） |
| `video_ids` / `video_cover` | 视频帖的 `mpvideo` vid 列表 / 是否有视频封面 |
| `account` / `fetched_at` | 公众号名 / 本次抓取时间 |

## 遇到验证页怎么办

批量抓取时微信偶发弹出「环境异常 / 访问过于频繁 / 完成验证后即可继续访问」。脚本会：

1. 用系统默认浏览器打开**被拦的那篇文章**，并在终端提示；
2. 你（人在电脑前时）在浏览器里完成验证——多数情况下验证按 IP 生效，通过后脚本的请求也会放行；
3. 脚本每 15 秒探测一次，放行后立刻继续当前文章与后续队列；
4. 5 分钟没通过 → 按 `--block-wait` 冷却后重试，单篇被拦超过 `--max-blocks` 次则跳过，下次运行自动重试。

无人值守时加 `--no-assist`，只按冷却时间等待。

## 局限

- 只归档**公开可访问**的文章，不绕过登录、付费或验证；版权归原作者，请合规使用。
- 只能触达放进合集（或文章内链）的文章；没进合集的文章抓不到。
- 微信视频帖只保存封面与 `video_ids`，不下载视频本体；语音消息只留占位文字。
- 主要正文是图片的帖子，纯文字会很少——图片才是内容本身，已按原位置全部下载。
- 遇到被删/违规的文章页会记为失败（无正文），汇总里会列出。

## 测试

```bash
python3 -m unittest discover -s tests -v
```

覆盖：HTML 结构解析与 UI 尾巴隔离、图片/封面占位与去重、Markdown 渲染、文件名清洗与索引、
`IncompleteRead`/5xx 重试、gzip、图片校验、合集翻页、种子短链去重、断点续跑、增量更新、日期过滤、CLI。

## 文件结构

```
wxalbum/
├── http.py      # HttpClient（重试 / gzip / 图片校验）、验证页识别、浏览器协助过验证
├── parser.py    # 文章页解析 → 结构化 Markdown + 图片/封面占位符、biz/mid/idx 身份解析
├── store.py     # 文件名清洗、Markdown 渲染、原子写、index.md
├── crawler.py   # 合集翻页、登记去重、续跑、增量、限流应对（Archiver）
└── cli.py       # argparse 命令行（python -m wxalbum / wxalbum）
tests/           # 38 个 unittest 单元测试
```

## License

[MIT](LICENSE)
