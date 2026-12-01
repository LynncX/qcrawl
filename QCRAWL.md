# qcrawl 原型

2026-12 创建：通过 Linux QQ 的 AT-SPI 读取界面可见的群聊记录，本地归档，不读取 QQ 私有数据库，不发送消息。

## 直接运行

在运行 QQ 的同一个桌面会话中，从仓库根目录运行。不安装依赖，使用已有的系统 Python 和 GI 的 Atspi 2.0 绑定。若希望直接输入 `qcrawl`，可在仓库根目录执行 `export PATH="$PWD:$PATH"`，仅影响当前 shell。

```sh
./qcrawl doctor
./qcrawl list-group
./qcrawl list-group --refresh --json
./qcrawl config
./qcrawl crawl --group-id 123456789 --limit 100
./qcrawl crawl --group-id 123456789 --backfill
./qcrawl check --group-id 123456789
./qcrawl export --group-id 123456789 > messages.jsonl
```

`list-group` 不读取白名单。逐项访问联系人 → 群聊的资料卡，用明确标注的「群号」字段做 ID，群备注与正式群名不同时另外显示备注；按分类界面计数核对，跨分类按群号合并。列表未扫全时会报错，不把最近会话冒充目录。扫描会改变 QQ 当前页面与焦点，打开群聊也可能清除未读标记，运行时请勿在 QQ 手动切换或滚动聊天。用 `./qcrawl --verbose list-group` 查看不含消息正文的 AT-SPI 操作日志。

目录默认缓存 24 小时，命中时不打开 QQ；`--refresh` 强制重扫，只有完整扫描才替换缓存。换 QQ 账号后请主动刷新。缓存文件也会给指定群的查找提供分类和名称提示；打开前仍核对实际群号。当前 QQ 的全局搜索框没有暴露可用的 AT-SPI 文本写入接口，暂不使用搜索直达。

## 配置

完整字段见 [config.toml.example](config.toml.example)。用 `./qcrawl config` 确认配置路径；使用默认路径时：

```sh
mkdir -p ~/.config/qcrawl
cp -n config.toml.example ~/.config/qcrawl/config.toml
```

在 `groups` 中填写真实群号字符串。完整目录首次扫描慢时，可尝试将 `directory_delay_ms` 从 180 调到 120；如果 QQ 开始漏掉选中操作，调回默认。缓存默认存于 `~/.cache/qcrawl/groups.json`。

不传 `--group-id` 时，`crawl` 和 `check` 只处理白名单；白名单为空会报错。指明群号时可重复传入 `--group-id`。

## 归档与局限

- 默认归档：`~/.local/share/qcrawl/archive.sqlite3`。用 `export` 输出按顺序排列的 JSONL。SQLite 与 JSONL 都是明文。
- 删除指定群的全部本地记录：`./qcrawl delete-archive --group-id 123456789`。交互时需输入群号确认，脚本可传 `--yes`。删除不可撤销，不影响 QQ、其他群、白名单或已导出的文件；该群下次抓取视为首次归档。
- 首次归档只保存从当前最新视图向上能连续对齐的部分。滚动停止时报告是否确认到达 QQ 当前可见历史顶部，不保证是服务端完整历史；用 `--max-pages` 限定翻页次数。
- `--limit N` 是每群本次最多写入 N 条：首次保留最新 N 条；续抓先写锚点后的最早 N 条新消息，剩余留到下次，不跳过中间消息。
- 普通续抓只追加新消息；要修复早期归档漏掉的开头，运行 `crawl --group-id 群号 --backfill`。补抓只能从现有归档开头的唯一锚点往前添加，不改写已有记录；导出中的 `seq` 可能为 0 或负数，但仍按时间顺序输出。不能与 `--limit` 同用。
- 续抓按有序消息锚点对齐，不对正文全局去重。锚点缺失或不唯一时不写入，并返回退出码 2；QQ 未暴露稳定消息 ID，因此归档不是准确的服务端副本。
- `check` 不写归档；标准输出只打印确认有更新的群号，无法确定的群写到标准错误并返回退出码 2。
- 图片、文件目前只保留界面可读文字和类别标记，不保存附件本体。时间标签可能缺失或是相对时间，不生成虚假的绝对时间。

```sh
/usr/bin/python3 -B -m unittest discover -s tests -v
```

## 本地 Web 工作台

```sh
./qcrawl web
# 浏览器打开 http://127.0.0.1:8765；端口占用时可加 --port 8766
```

使用与 CLI 相同的缓存、TOML 和 SQLite，无需额外依赖。群目录为空时可以刷新或直接输入群号。侧栏可以折叠，拖动右边缘能调宽度；分隔线获得键盘焦点后也可用左右方向键，浏览器会记住设置。

- 群聊页支持续抓、补抓历史、搜索消息与发送者、加载较早消息、导出 JSONL。已有归档的群也可选择「删除归档」，确认后可在任务列表查看删除条数。
- 所有工作台任务通过一个队列串行执行，任务记录保留在当前工作台进程中。任务完成不代表历史完整，工作台会区分扫描结果和历史覆盖。
- 设置页只读，可查看生效配置和发起环境检查。分析简报暂未启用。
- 工作台只监听本机，不接云模型。不建议转发端口；同一台机器上能访问该端口的程序可以读取归档。
