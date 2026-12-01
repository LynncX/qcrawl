"""QQ accessibility backend and local archive commands."""
import argparse
import fcntl
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import sqlite3
import sys
import tempfile
import time
import tomllib
import uuid


class CrawlError(Exception):
    pass


def overlap(left, right):
    return next((n for n in range(min(len(left), len(right)), 0, -1)
                 if left[-n:] == right[:n]), 0)


def group_counts(label):
    match = re.fullmatch(r'(.+?)\s+(\d+)', label.strip())
    if not match:
        raise ValueError('无法解析 QQ 群聊分类计数')
    return match[1], int(match[2])


def group_number(values):
    values = [v.strip() for v in values if v.strip()]
    if len(values) == 2 and values[0].rstrip('：:') == '群号' and re.fullmatch(r'[0-9]{5,}', values[1]):
        return values[1]
    return None


def wait_for(fn, description, timeout=3):
    deadline = time.monotonic() + timeout
    while True:
        result = fn()
        if result:
            return result
        if time.monotonic() >= deadline:
            raise CrawlError(description)
        time.sleep(.12)


def qq_is_running():
    for proc in Path('/proc').iterdir():
        if not proc.name.isdecimal():
            continue
        try:
            if proc.stat().st_uid == os.getuid() and (proc / 'comm').read_text().strip().lower() == 'qq':
                if (proc / 'exe').readlink().name.lower() == 'qq':
                    return True
        except OSError:
            continue
    return False


class QQ:
    def __init__(self):
        try:
            import gi
            gi.require_version('Atspi', '2.0')
            from gi.repository import Atspi, GLib
        except (ImportError, ValueError) as exc:
            raise CrawlError('系统 Python 无法导入 GI/AT-SPI 2.0') from exc
        self.directory_delay = .18
        self.group_hints = {}
        self.a, self.glib_error = Atspi, GLib.Error
        Atspi.init()
        Atspi.set_timeout(900, 1200)
        self.app = None
        desk = Atspi.get_desktop(0)
        if desk:
            for node in self.children(desk):
                try:
                    if node.get_name().lower() == 'qq':
                        pid = node.get_process_id()
                        if Path(os.readlink(f'/proc/{pid}/exe')).name.lower() == 'qq':
                            self.app = node
                            break
                except (OSError, GLib.Error):
                    continue
        if self.app is None:
            bus_status = 'AT-SPI 桌面可读' if desk else '无法获取 AT-SPI 桌面'
            qq_status = 'QQ 进程已启动，但未暴露可验证的无障碍实例' if qq_is_running() else '未找到当前用户的 QQ 进程'
            raise CrawlError(f'{bus_status}；{qq_status}')
        self.root = next((frame for frame in self.children(self.app)
                          if self.find(frame, 'nav-item', '联系人')), None)
        if self.root is None:
            raise CrawlError('QQ 已注册，但找不到主窗口；请先登录并打开 QQ')
        self.audit = logging.LoggerAdapter(logging.getLogger('qcrawl'), {'run': uuid.uuid4().hex[:8]})

    def children(self, node):
        for i in range(node.get_child_count()):
            child = node.get_child_at_index(i)
            if child:
                yield child

    def walk(self, node, depth=0):
        if depth > 28 or node.get_role() == self.a.Role.PASSWORD_TEXT:
            return
        yield node
        for child in self.children(node):
            yield from self.walk(child, depth + 1)

    @staticmethod
    def classes(node):
        return node.get_attributes().get('class', '').split()

    def find(self, parent, cls, name=None):
        return next((n for n in self.walk(parent) if cls in self.classes(n)
                     and (name is None or n.get_name() == name)), None)

    def has(self, node, state):
        return node.get_state_set().contains(getattr(self.a.StateType, state))

    def action(self, node, *allowed, focus=False, delay=.18):
        if node is None:
            raise CrawlError('找不到目标控件')
        for i in range(node.get_n_actions()):
            name = self.a.Action.get_action_name(node, i)
            if name in allowed:
                self.audit.info('action %s %s', name, node.path)
                if focus:
                    self.audit.info('focus %s', node.path)
                    node.grab_focus()
                if not node.do_action(i):
                    raise CrawlError(f'QQ 拒绝操作 {name}')
                time.sleep(delay)
                return
        raise CrawlError(f'QQ 控件未暴露所需操作: {", ".join(allowed)}')

    def directory(self):
        nav = self.find(self.root, 'nav-item', '联系人')
        if nav is None:
            raise CrawlError('QQ 联系人入口不可用')
        if any(self.a.Action.get_action_name(nav, i) == 'check' for i in range(nav.get_n_actions())):
            self.action(nav, 'check')
        tab = wait_for(lambda: self.find(self.root, 'radio-tab__item', '群聊'), '未找到联系人中的群聊标签')
        if 'radio-tab__item--selected' not in self.classes(tab):
            self.action(tab, 'click', focus=True)
        wait_for(lambda: 'radio-tab__item--selected' in self.classes(
            self.find(self.root, 'radio-tab__item', '群聊') or tab), 'QQ 未切换到群聊目录')
        return wait_for(lambda: self.find(self.root, 'contact-list'), '未找到群聊目录')

    def profile(self):
        number = name = None
        for node in self.walk(self.root):
            classes = self.classes(node)
            if 'profile__info-uin' in classes:
                number = node
            elif 'profile__info-name' in classes:
                name = node
            if number is not None and name is not None:
                gid = group_number([x.get_name() for x in self.children(number)])
                names = [x.get_name() for x in self.children(name) if x.get_name()]
                if gid and len(names) == 1:
                    return names[0].strip(), gid
                break
        return None

    def headers(self, pane):
        return {group_counts(n.get_name())[0]: (n, group_counts(n.get_name())[1])
                for n in self.children(pane) if 'q-collapse-item__header' in self.classes(n)}

    def set_category(self, pane, label, expanded):
        def header():
            return self.headers(pane).get(label, (None, 0))[0]

        h = header()
        if h is None:
            raise CrawlError('群聊分类在扫描期间消失')
        if self.has(h, 'EXPANDED') != expanded:
            self.action(h, 'press', focus=True, delay=self.directory_delay)
            wait_for(lambda: (current := header()) is not None and self.has(current, 'EXPANDED') == expanded,
                     '群聊分类未切换展开状态')

    def rows(self, pane, label):
        rows = []
        current = None
        for n in self.children(pane):
            classes = self.classes(n)
            if 'q-collapse-item__header' in classes:
                current = group_counts(n.get_name())[0]
            elif current == label and 'contact-item' in classes:
                rows.append(n)
        return rows

    def scroll_to(self, node, where):
        self.audit.info('scroll_to %s %s', where, node.path)
        if not node.scroll_to(getattr(self.a.ScrollType, where)):
            raise CrawlError('QQ 未接受目录滚动')
        time.sleep(.55)

    def row_name(self, row):
        info = self.find(row, 'list-item__info')
        if info:
            return next((n.get_name().strip() for n in self.walk(info)
                         if n != info and n.get_name().strip()), row.get_name().strip())
        return row.get_name().strip()

    def select_profile(self, pane, label, row, name):
        key = row.get_name()
        previous = self.profile()
        initially_selected = 'list-item--selected' in self.classes(row)
        for attempt in range(3):
            current = self.profile() if attempt else previous
            if 'list-item--selected' not in self.classes(row) or not current or current[0] != name:
                self.action(row, 'check', 'uncheck', 'press', 'click', focus=True, delay=self.directory_delay)
            def matched():
                selected = [r for r in self.rows(pane, label) if
                            'list-item--selected' in self.classes(r)]
                profile = self.profile() if len(selected) == 1 and selected[0].get_name() == key else None
                # A local group remark can differ from the canonical profile name.
                # In that case require a new profile ID after selecting this row.
                if profile and (profile[0] == name or
                                (not initially_selected and (not previous or profile[1] != previous[1]))):
                    return profile
                return None
            try:
                candidate = wait_for(matched, '无法确认群资料与选中的目录项对应', 1.2)
                time.sleep(max(.12, self.directory_delay))
                if matched() == candidate:
                    return candidate
            except CrawlError:
                pass
            rows = [r for r in self.rows(pane, label) if r.get_name() == key]
            if len(rows) != 1:
                break
            row = rows[0]
        raise CrawlError('无法确认群资料与选中的目录项对应')

    def groups(self, target=None):
        pane = self.directory()
        headers = self.headers(pane)
        if not headers:
            raise CrawlError('QQ 未暴露群聊分类')
        groups = {}
        hint = self.group_hints.get(target, {})
        labels = sorted(headers, key=lambda label: label != hint.get('category'))
        for label in labels:
            _, count = headers[label]
            if count == 0:
                continue
            for other in headers:
                if other != label:
                    self.set_category(pane, other, False)
            self.set_category(pane, label, True)
            header = wait_for(lambda: self.headers(pane).get(label), '群聊分类在扫描期间消失')[0]
            self.scroll_to(header, 'TOP_EDGE')
            wait_for(lambda: self.rows(pane, label), '群聊分类没有展示目录项')
            seen = set()
            scanned = set()
            for _ in range(count * 3 + 10):
                rows = self.rows(pane, label)
                if not rows:
                    break
                # Selecting a virtual row can scroll and invalidate the other nodes.
                keyed_rows = ((r, (r.path, r.get_name())) for r in rows)
                candidates = [(r, key) for r, key in keyed_rows if key not in scanned]
                if hint and candidates:
                    names = {hint.get('name'), hint.get('display_name')}
                    pending = next(((r, key) for r, key in candidates if self.row_name(r) in names),
                                   candidates[0])
                else:
                    pending = candidates[0] if candidates else None
                if pending:
                    row, key = pending
                    name = self.row_name(row)
                    try:
                        official_name, gid = self.select_profile(pane, label, row, name)
                    except CrawlError as exc:
                        if any((r.path, r.get_name()) == key for r in self.rows(pane, label)):
                            raise CrawlError(f'目录不完整：{label} {len(seen)}/{count}；{exc}') from exc
                        # The virtualized row was replaced while requesting focus.
                        continue
                    scanned.add(key)
                    seen.add(gid)
                    entry = groups.setdefault(gid, {'id': gid, 'name': official_name, 'category': label})
                    if name != official_name:
                        entry['display_name'] = name
                    self.audit.info('category %s %d/%d', label, len(seen), count)
                    if gid == target:
                        self.action(self.find(self.root, 'profile__contact-chat', '发送群聊消息'), 'press')
                        return (official_name, name)
                    if len(seen) == count:
                        break
                else:
                    before = [(r.path, r.get_name()) for r in rows]
                    self.scroll_to(rows[-1], 'TOP_EDGE')
                    try:
                        wait_for(lambda: [(r.path, r.get_name()) for r in self.rows(pane, label)] != before,
                                 '群列表没有继续滚动', 1)
                    except CrawlError:
                        break
            if len(seen) != count:
                raise CrawlError(f'目录不完整：{label}只验证了 {len(seen)}/{count} 项')
        if target is not None:
            raise CrawlError(f'群目录内没有群号 {target}')
        return list(groups.values())

    def message_view(self, expected):
        header = self.find(self.root, 'chat-header__contact-name')
        if not header:
            return None
        names = [n.get_name().strip() for n in self.walk(header)]
        if not any(name in names for name in expected):
            return None
        if not self.find(self.root, 'group-chat'):
            return None
        return self.find(self.root, 'chat-msg-area')

    def snapshot(self, expected):
        area = self.message_view(expected)
        if area is None:
            raise CrawlError('当前 QQ 聊天不再对应目标群，已停止')
        view = self.find(area, 'chat-msg-area__vlist')
        records = []
        if view is None:
            return records
        for row in self.walk(view):
            if 'message' not in self.classes(row):
                continue
            parts = {cls: n for n in self.walk(row) for cls in self.classes(n)}
            body = parts.get('message-content__wrapper') or parts.get('gray-tip-message')
            legacy_sender = self.labels(parts.get('group-member-label'))
            # Only use the message's own header, never a quoted message or @mention.
            container = next((n for n in self.children(row) if 'message-container' in self.classes(n)), None)
            header = ({cls: n for n in self.children(container) for cls in self.classes(n)}
                      if container is not None else {})
            avatar = header.get('avatar-span')
            sender = (self.labels(header.get('user-name'))
                      or (avatar.get_name().strip() if avatar is not None else ''))
            stamp = parts.get('message__timestamp')
            text = self.labels(body)
            kinds = [kind for cls, kind in [('mix-message__container--pic', 'image'),
                                            ('file-message', 'file')] if cls in parts]
            records.append(dict(sender=sender, legacy_sender=legacy_sender, text=text,
                                timestamp_label=self.labels(stamp), attachments=kinds,
                                unsupported=not bool(text or kinds)))
        return records

    def labels(self, node):
        if node is None:
            return ''
        leaves = []
        for n in self.walk(node):
            if n.get_child_count() == 0:
                value = n.get_name().strip()
                if not value and 'Text' in n.get_interfaces():
                    value = (self.a.Text.get_text(n, 0, -1) or '').strip()
                if value:
                    leaves.append(value)
        return '\n'.join(leaves)

    def scroll_chat(self, expected, action):
        area = self.message_view(expected)
        if area is None:
            raise CrawlError('群聊已切换，已停止')
        for node in self.walk(area):
            if 'q-scroll-view' in self.classes(node) and any(
                self.a.Action.get_action_name(node, i) == action for i in range(node.get_n_actions())
            ):
                self.action(node, action)
                return
        raise CrawlError(f'QQ 聊天区域未暴露 {action}')

    def chat_edge(self, expected, edge):
        area = self.message_view(expected)
        if area is None:
            raise CrawlError('群聊已切换，已停止')
        track = self.find(area, 'v-scrollbar-track')
        thumb = self.find(area, 'v-scrollbar-thumb')
        if track is None or thumb is None:
            return None
        track = track.get_extents(self.a.CoordType.WINDOW)
        thumb = thumb.get_extents(self.a.CoordType.WINDOW)
        if not 0 < thumb.height <= track.height:
            return None
        if edge == 'top':
            return abs(thumb.y - track.y) <= 2
        return abs(thumb.y + thumb.height - track.y - track.height) <= 2

    def reveal_older_row(self, expected):
        area = self.message_view(expected)
        if area is None:
            raise CrawlError('群聊已切换，已停止')
        view = self.find(area, 'chat-msg-area__vlist')
        if view is None:
            return False
        top = view.get_extents(self.a.CoordType.WINDOW).y
        candidates = []
        for row in self.walk(view):
            if 'message' in self.classes(row):
                rect = row.get_extents(self.a.CoordType.WINDOW)
                if rect.height > 0 and rect.y < top:
                    candidates.append((rect.y, row))
        if not candidates:
            return False
        # Move a rendered row above the viewport into view without jumping a page.
        row = min(candidates, key=lambda item: abs(item[0] - (top - 200)))[1]
        self.audit.info('scroll_to TOP_EDGE %s', row.path)
        return row.scroll_to(self.a.ScrollType.TOP_EDGE)

    def changed_page(self, expected, before, action):
        small = 'scrollBackward' if action == 'scrollUp' else 'scrollForward'
        keys = message_keys(before)
        for step in (small, action, small):
            self.scroll_chat(expected, step)
            time.sleep(.35)
            page = self.snapshot(expected)
            if page and message_keys(page) != keys:
                return page
        if action == 'scrollUp' and self.chat_edge(expected, 'top') is not True:
            for _ in range(4):
                if not self.reveal_older_row(expected):
                    break
                time.sleep(.35)
                page = self.snapshot(expected)
                if page and message_keys(page) != keys:
                    return page
                if self.chat_edge(expected, 'top') is True:
                    break
        return None

    def recover_older_overlap(self, expected, merged):
        # A coarse upward scroll can jump past the overlap. Walk back down
        # in small steps until we can stitch without leaving a gap.
        keys = message_keys(merged)
        for _ in range(6):
            self.scroll_chat(expected, 'scrollForward')
            time.sleep(.35)
            page = self.snapshot(expected)
            n = overlap(message_keys(page), keys)
            if n >= 2 and n < len(page):
                return page, n
        return None

    def latest(self, name):
        wait_for(lambda: self.message_view(name), '打开群聊后无法验证聊天标题')
        page = wait_for(lambda: self.snapshot(name), '没有可读取的消息；不能确认此群为空')
        for _ in range(30):
            newer = self.changed_page(name, page, 'scrollDown')
            if newer is None:
                if self.chat_edge(name, 'bottom') is False:
                    raise CrawlError('滚动无进展且尚未到底，不能确认最新消息')
                return page
            page = newer
        raise CrawlError('未能定位到会话底部')


def message_keys(records):
    return [(r['sender'], r['text'], tuple(r['attachments'])) for r in records]


def anchor_end(history, page):
    history_keys, page_keys = message_keys(history), message_keys(page)

    def matches_tail(start, size):
        for offset in range(size):
            old = history_keys[-size + offset]
            new = page_keys[start + offset]
            if 'legacy_sender' not in history[-size + offset]:
                new = (page[start + offset].get('legacy_sender', new[0]), *new[1:])
            if old != new:
                return False
        return True

    n = min(6, len(history), len(page))
    if n < min(2, len(history)) or n == 0:
        return None
    for size in range(n, min(2, len(history)) - 1, -1):
        matches = [i + size for i in range(len(page) - size + 1) if matches_tail(i, size)]
        if len(matches) == 1:
            return matches[0]
        if matches:
            break
    return None


def load_tail(db, gid):
    return [json.loads(row[0]) for row in reversed(db.execute(
        'SELECT payload FROM messages WHERE group_id=? ORDER BY seq DESC LIMIT 6', (gid,)).fetchall())]


def connect_archive(directory, writable):
    path = directory / 'archive.sqlite3'
    if writable:
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(path, os.O_CREAT | os.O_WRONLY, 0o600)
        os.close(fd)
        db = sqlite3.connect(path)
        db.execute('CREATE TABLE IF NOT EXISTS messages (group_id TEXT, seq INTEGER, payload TEXT, PRIMARY KEY(group_id, seq))')
        db.execute('CREATE TABLE IF NOT EXISTS unmerged (group_id TEXT, digest TEXT, captured_at INTEGER, '
                   'payload TEXT, PRIMARY KEY(group_id, digest))')
    else:
        if not path.exists():
            return None
        db = sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True)
    return db


def has_unmerged(db):
    return db is not None and db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='unmerged'").fetchone() is not None


def save_unmerged(db, gid, segments):
    count = 0
    for segment in segments:
        if not segment:
            continue
        raw = json.dumps(segment, ensure_ascii=False, sort_keys=True)
        digest = hashlib.sha256(raw.encode()).hexdigest()
        db.execute('INSERT OR IGNORE INTO unmerged VALUES (?,?,?,?)', (gid, digest, int(time.time()), raw))
        count += len(segment)
    return count


def archive_export(db, gid, unmerged=False):
    if unmerged:
        if has_unmerged(db):
            for digest, captured_at, payload in db.execute(
                'SELECT digest,captured_at,payload FROM unmerged WHERE group_id=? ORDER BY captured_at,digest', (gid,)
            ):
                yield dict(group_id=gid, segment=digest, captured_at=captured_at, messages=json.loads(payload))
        return
    for seq, payload in db.execute(
        'SELECT seq,payload FROM messages WHERE group_id=? ORDER BY seq', (gid,)
    ):
        yield dict(group_id=gid, seq=seq, **json.loads(payload))


def delete_archive(directory, gid):
    path = directory / 'archive.sqlite3'
    if not path.exists():
        return 0
    db = sqlite3.connect(path.resolve().as_uri() + '?mode=rw', uri=True)
    try:
        with db:
            count = db.execute('DELETE FROM messages WHERE group_id=?', (gid,)).rowcount
            if has_unmerged(db):
                db.execute('DELETE FROM unmerged WHERE group_id=?', (gid,))
            return count
    finally:
        db.close()


def load_head(db, gid):
    return [json.loads(row[0]) for row in db.execute(
        'SELECT payload FROM messages WHERE group_id=? ORDER BY seq ASC LIMIT 6', (gid,))]


def capture(qq, gid, db, max_pages, check=False, limit=None, backfill=False):
    history = (load_head if backfill else load_tail)(db, gid) if db else []
    if not history and (check or backfill):
        return 'uncertain', 0, '尚未归档，请先运行 crawl'
    name = qq.groups(gid)
    page = qq.latest(name)
    merged = page
    detail = ''
    records = None
    reached_top = False
    detached = []

    def uncertain(reason):
        if not check:
            with db:
                count = save_unmerged(db, gid, [merged, *detached])
            if count:
                reason += f'；{count} 条已保存在待对齐片段中（可能含重复）'
        return 'uncertain', 0, reason

    for attempt in range(max_pages + 1):
        if history and not backfill and (end := anchor_end(history, merged)) is not None:
            records = merged[end:][:limit]
            break
        if not history and limit is not None and len(merged) >= limit:
            records = merged[-limit:]
            detail = '已达到条数上限，未确认历史顶部'
            break
        if attempt == max_pages:
            detail = f'已达到翻页上限（{max_pages}），未确认历史顶部'
            break
        older = qq.changed_page(name, page, 'scrollUp')
        if older is None:
            edge = getattr(qq, 'chat_edge', lambda *_: None)(name, 'top')
            if edge is True:
                reached_top = True
                detail = '已到 QQ 当前可见历史顶部'
            elif edge is False:
                detail = '滚动无进展，且滚动条未到顶'
            else:
                detail = '滚动无进展，未能确认历史顶部'
            break
        n = overlap(message_keys(older), message_keys(merged))
        if n < 2:
            recover = getattr(qq, 'recover_older_overlap', None) if backfill else None
            recovered = recover(name, merged) if recover is not None else None
            if recovered is None:
                detached.append(older)
                detail = '相邻页面无法可靠对齐，未确认历史顶部'
                break
            older, n = recovered
        merged = older[:-n] + merged
        page = older
    if records is None:
        if backfill:
            end = anchor_end(history[::-1], merged[::-1])
            if end is None:
                return uncertain(f'{detail}；未能与归档开头可靠对齐')
            records = merged[:len(merged) - end]
            if not records and not reached_top:
                return uncertain(detail)
        elif history:
            return uncertain(f'{detail}；未能与归档末尾可靠对齐')
        else:
            records = merged
    if not check and (records or detached):
        with db:
            db.execute('BEGIN IMMEDIATE')
            bound = ('MIN' if backfill else 'MAX')
            seq = db.execute(f'SELECT COALESCE({bound}(seq),0) FROM messages WHERE group_id=?', (gid,)).fetchone()[0]
            if (load_head if backfill else load_tail)(db, gid) != history:
                raise CrawlError('归档在扫描期间被修改，请重新运行')
            if detached:
                count = save_unmerged(db, gid, detached)
                detail += f'；另有 {count} 条保存在待对齐片段中'
            start = seq - len(records) if backfill else seq + 1
            db.executemany('INSERT INTO messages VALUES (?,?,?)',
                           ((gid, start + i, json.dumps(r, ensure_ascii=False)) for i, r in enumerate(records)))
    return ('updated' if records else 'unchanged'), len(records), detail


def settings():
    cfg = Path(os.getenv('XDG_CONFIG_HOME') or Path.home() / '.config') / 'qcrawl' / 'config.toml'
    data = Path(os.getenv('XDG_DATA_HOME') or Path.home() / '.local/share') / 'qcrawl'
    values = tomllib.loads(cfg.read_text()) if cfg.exists() else {}
    groups = values.get('groups', [])
    if not isinstance(groups, list) or any(not isinstance(g, str) or not re.fullmatch(r'[0-9]{5,}', g) for g in groups):
        raise CrawlError('groups 必须是字符串群号数组')
    archive = values.get('archive_dir')
    if archive is not None:
        if not isinstance(archive, str) or not archive.strip():
            raise CrawlError('archive_dir 必须是非空路径')
        data = cfg.parent / Path(archive).expanduser()
    delay = values.get('directory_delay_ms', 180)
    ttl = values.get('group_cache_ttl_seconds', 86400)
    if type(delay) is not int or not 0 <= delay <= 2000:
        raise CrawlError('directory_delay_ms 必须是 0 到 2000 的整数')
    if type(ttl) is not int or ttl < 0:
        raise CrawlError('group_cache_ttl_seconds 必须是非负整数')
    return cfg, list(dict.fromkeys(groups)), data, delay, ttl


def group_cache_path():
    return Path(os.getenv('XDG_CACHE_HOME') or Path.home() / '.cache') / 'qcrawl' / 'groups.json'


def read_group_cache(path, max_age=None):
    try:
        if max_age is not None and (not max_age or not 0 <= time.time() - path.stat().st_mtime < max_age):
            return None
        rows = json.loads(path.read_text())
        if isinstance(rows, list) and all(
            isinstance(row, dict) and all(isinstance(row.get(k), str) for k in ('id', 'name', 'category'))
            and re.fullmatch(r'[0-9]{5,}', row['id'])
            and ('display_name' not in row or isinstance(row['display_name'], str))
            for row in rows
        ):
            return rows
    except (OSError, ValueError):
        pass
    return None


def write_group_cache(path, rows):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode='w', dir=path.parent, delete=False, encoding='utf-8') as out:
            temporary = Path(out.name)
            json.dump(rows, out, ensure_ascii=False)
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def print_groups(rows, as_json):
    if as_json:
        print(json.dumps([{k: v for k, v in row.items() if k != 'category'} for row in rows],
                         ensure_ascii=False, indent=2))
    else:
        for row in rows:
            fields = [row['id'], row['name']]
            if 'display_name' in row:
                fields.append(row['display_name'])
            print('\t'.join(' '.join(value.splitlines()).replace('\t', ' ') for value in fields))


def lock_ui():
    runtime = Path(os.environ.get('XDG_RUNTIME_DIR') or f'/run/user/{os.getuid()}')
    fd = os.open(runtime / 'qcrawl.lock', os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        raise CrawlError('已有 qcrawl 命令正在操作 QQ 或归档，请等它结束') from None
    except OSError:
        os.close(fd)
        raise
    return fd


def main():
    parser = argparse.ArgumentParser(description='通过本地 QQ 的 AT-SPI 归档群聊')
    parser.add_argument('--verbose', action='store_true', help='记录无障碍操作（不输出聊天正文）')
    subs = parser.add_subparsers(dest='cmd', required=True)
    web = subs.add_parser('web', help='启动本地 Web 工作台')
    web.add_argument('--port', type=int, default=8765)
    subs.add_parser('doctor', help='检查配置、桌面会话和 QQ')
    subs.add_parser('config', help='显示配置路径及生效值')
    ls = subs.add_parser('list-group', help='遍历 QQ 群聊目录，不依赖白名单')
    ls.add_argument('--json', action='store_true')
    ls.add_argument('--refresh', action='store_true', help='忽略缓存，重新扫描并更新缓存')
    for command, help_text in [('crawl', '按群号或白名单续抓'), ('check', '检查已归档群是否有新消息')]:
        sub = subs.add_parser(command, help=help_text)
        sub.add_argument('--group-id', action='append', help='真实 QQ 群号；可重复指定')
        if command == 'crawl':
            sub.add_argument('--backfill', action='store_true', help='补抓现有归档之前的消息，不重写已归档记录')
            sub.add_argument('--limit', type=int, help='每群本次最多新增多少条消息')
        sub.add_argument('--max-pages', type=int, help='翻页上限（续抓 50，补抓 150，检查 5）')
    export = subs.add_parser('export', help='将已归档记录按顺序输出为 JSONL')
    export.add_argument('--group-id', required=True)
    export.add_argument('--unmerged', action='store_true', help='导出待对齐片段，每行一个片段')
    delete = subs.add_parser('delete-archive', help='删除指定群的全部本地归档，不影响 QQ')
    delete.add_argument('--group-id', required=True)
    delete.add_argument('--yes', action='store_true', help='确认永久删除，无需交互输入')
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO if args.verbose else logging.WARNING,
                        format='%(levelname)s [%(run)s] %(message)s')
    ui_fd = None
    if args.cmd == 'web':
        from qcrawl_web import serve
        try:
            return serve(args.port)
        except (CrawlError, OSError) as exc:
            print(f'qcrawl: {exc}', file=sys.stderr)
            return 1
    try:
        cfg, groups, data, delay, ttl = settings()
        cache = group_cache_path()
        if args.cmd in ('config', 'doctor'):
            print(json.dumps({'config': str(cfg), 'exists': cfg.exists(), 'groups': groups,
                              'archive_dir': str(data), 'directory_delay_ms': delay,
                              'group_cache_ttl_seconds': ttl, 'group_cache': str(cache)}, ensure_ascii=False, indent=2))
        if args.cmd == 'config':
            return 0
        if args.cmd == 'list-group' and not args.refresh:
            cached = read_group_cache(cache, ttl)
            if cached is not None:
                print_groups(cached, args.json)
                return 0
        limit = getattr(args, 'limit', None)
        backfill = getattr(args, 'backfill', False)
        if backfill and limit is not None:
            raise CrawlError('--backfill 不能和 --limit 同用')
        if limit is not None and limit < 1:
            raise CrawlError('--limit 必须是正整数')
        if args.cmd == 'delete-archive':
            gid = args.group_id
            if not re.fullmatch(r'[0-9]{5,}', gid):
                raise CrawlError('请指定有效的 --group-id')
            if not args.yes:
                if not sys.stdin.isatty():
                    raise CrawlError('非交互模式需要 --yes 确认删除')
                try:
                    confirmed = input(f'将删除群 {gid} 的全部本地归档，无法撤销。请输入群号确认：')
                except EOFError:
                    confirmed = ''
                if confirmed.strip() != gid:
                    raise CrawlError('已取消删除')
            ui_fd = lock_ui()
            count = delete_archive(data, gid)
            print(f'{gid}\tdeleted\t{count}')
            return 0
        if args.cmd == 'export':
            db = connect_archive(data, False)
            if db is None:
                raise CrawlError('没有本地归档')
            try:
                for row in archive_export(db, args.group_id, args.unmerged):
                    print(json.dumps(row, ensure_ascii=False))
            finally:
                db.close()
            return 0
        if args.cmd in ('crawl', 'check'):
            ids = list(dict.fromkeys(args.group_id or groups))
            if not ids or any(not re.fullmatch(r'[0-9]{5,}', gid) for gid in ids):
                raise CrawlError('请指定有效的 --group-id 或先填写 config.toml 的 groups 白名单')
            if args.max_pages is None:
                args.max_pages = 150 if backfill else 50 if args.cmd == 'crawl' else 5
            if not 0 <= args.max_pages <= 500:
                raise CrawlError('--max-pages 必须在 0 到 500 之间')
        if not os.environ.get('DBUS_SESSION_BUS_ADDRESS'):
            runtime = Path(os.environ.get('XDG_RUNTIME_DIR') or f'/run/user/{os.getuid()}')
            bus = runtime / 'bus'
            if not bus.is_socket() or bus.stat().st_uid != os.getuid():
                raise CrawlError('找不到当前用户的桌面会话 D-Bus，请在启动 QQ 的桌面中运行')
            os.environ['DBUS_SESSION_BUS_ADDRESS'] = f'unix:path={bus}'
        if args.cmd != 'doctor':
            ui_fd = lock_ui()
        qq = QQ()
        qq.directory_delay = delay / 1000
        qq.group_hints = {row['id']: row for row in (read_group_cache(cache) or [])}
        if args.cmd == 'doctor':
            print(f'AT-SPI：可访问；QQ：主窗口可读（PID {qq.app.get_process_id()}）')
            return 0
        if args.cmd in ('crawl', 'check'):
            db = connect_archive(data, args.cmd == 'crawl')
            uncertain = False
            try:
                for gid in ids:
                    try:
                        status, count, detail = capture(qq, gid, db, args.max_pages, args.cmd == 'check', limit, backfill)
                    except (CrawlError, qq.glib_error) as exc:
                        status, count, detail = 'uncertain', 0, str(exc)
                    if status == 'uncertain':
                        uncertain = True
                        print(f'{gid}\tuncertain\t{detail}', file=sys.stderr)
                    elif args.cmd == 'crawl':
                        print(f'{gid}\t{status}\t{count}' + (f'\t{detail}' if detail else ''))
                    elif status == 'updated':
                        print(gid)
            finally:
                if db is not None:
                    db.close()
            return 2 if uncertain else 0
        rows = qq.groups()
        try:
            write_group_cache(cache, rows)
        except OSError as exc:
            print(f'qcrawl: 无法保存群目录缓存：{exc}', file=sys.stderr)
        print_groups(rows, args.json)
        return 0
    except (CrawlError, OSError, ValueError, sqlite3.Error) as exc:
        print(f'qcrawl: {exc}', file=sys.stderr)
        return 1
    except Exception as exc:
        if exc.__class__.__module__ != 'gi.repository.GLib' and exc.__class__.__name__ not in ('Error', 'GError'):
            raise
        print(f'qcrawl: AT-SPI 操作失败：{exc}', file=sys.stderr)
        return 1
    finally:
        if ui_fd is not None:
            os.close(ui_fd)
