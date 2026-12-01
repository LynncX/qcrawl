<p align="center"><img src="assets/logo.png" width="100" alt="qcrawl 标志"></p>
<h1 align="center">qcrawl</h1>
<p align="center">Linux QQ 群聊归档 · 在浏览器里回看，在终端里导出</p>

---

qcrawl 通过 AT-SPI 读取 QQ 群聊，把消息存进本地 SQLite。用 Web 工作台查找对话、发起续抓或补抓，也可以用 CLI 把归档导出为 JSONL。

## 开始使用

打开 Linux QQ，在装有系统 Python 和 GI Atspi 2.0 的桌面会话里运行：

```sh
./qcrawl doctor
./qcrawl web
```

访问 [127.0.0.1:8765](http://127.0.0.1:8765)，在侧栏刷新群目录或直接输入群号。

## 终端

```sh
./qcrawl list-group
./qcrawl crawl --group-id 123456789 --limit 100
./qcrawl crawl --group-id 123456789 --backfill
./qcrawl export --group-id 123456789 > messages.jsonl
```

[配置示例](config.toml.example) · [完整命令与归档说明](QCRAWL.md)

## 工作原理

qcrawl 通过 Linux 的 AT-SPI 无障碍接口切换群聊、滚动历史并读取界面上的消息。相邻页面靠连续的重叠消息对齐，再把新消息追加、把早期消息补到归档开头。对不齐的内容单独保留，可另行导出。

## 免责声明

qcrawl 是非官方工具，与腾讯无关。它不读取 QQ 私有数据库，也不直接调用 QQ 服务接口。请仅归档有权保存的内容；使用时遵守 QQ 服务条款，不公开他人的聊天记录。
