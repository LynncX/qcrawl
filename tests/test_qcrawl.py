import unittest

from qcrawl_core import overlap, group_counts, group_number


class CrawlTests(unittest.TestCase):
    def test_legacy_anchor_survives_sender_metadata_upgrade(self):
        from qcrawl_core import anchor_end
        old = [dict(msg("a"), sender="群主"), dict(msg("b"), sender="")]
        new = [dict(msg("a"), sender="Alice", legacy_sender="群主"),
               dict(msg("b"), sender="Bob", legacy_sender="")]
        self.assertEqual(anchor_end(old, new + [msg("c")]), 2)
        self.assertIsNone(anchor_end(old, new + new))
        self.assertIsNone(anchor_end(new, [dict(new[0], sender="Eve"), new[1]]))

    def test_overlap_keeps_repeated_messages(self):
        self.assertEqual(overlap(['a', 'a', 'b'], ['a', 'b', 'c']), 2)
        self.assertEqual(overlap(['a'], ['b']), 0)

    def test_group_count(self):
        self.assertEqual(group_counts('我加入的群聊 102'), ('我加入的群聊', 102))
        self.assertRaises(ValueError, group_counts, '好友 20/25')

    def test_group_number_requires_label(self):
        self.assertEqual(group_number(['群号 ', '987654321']), '987654321')
        self.assertIsNone(group_number(['QQ号', '987654321']))


def msg(text):
    return dict(sender='user', text=text, timestamp_label='', attachments=[])


class ArchiveTests(unittest.TestCase):
    def test_resume_and_check(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from qcrawl_core import capture, connect_archive, load_tail

        class FakeQQ:
            def groups(self, target):
                return 'example'

            def latest(self, name):
                return self.page

            def changed_page(self, *args):
                return None

        qq = FakeQQ()
        with TemporaryDirectory() as temp:
            db = connect_archive(Path(temp), True)
            qq.page = list(map(msg, ('a', 'a', 'b')))
            self.assertEqual(capture(qq, '12345', db, 0)[:2], ('updated', 3))
            self.assertEqual(capture(qq, '12345', db, 0)[:2], ('unchanged', 0))
            qq.page = list(map(msg, ('a', 'b', 'c')))
            self.assertEqual(capture(qq, '12345', db, 0, check=True)[:2], ('updated', 1))
            self.assertEqual(len(load_tail(db, '12345')), 3)
            self.assertEqual(capture(qq, '12345', db, 0)[:2], ('updated', 1))
            qq.page = list(map(msg, ('unrelated', 'new')))
            self.assertEqual(capture(qq, '12345', db, 0)[:2], ('uncertain', 0))
            self.assertEqual(load_tail(db, '12345'), list(map(msg, ('a', 'a', 'b', 'c'))))
            db.close()

    def test_ambiguous_resume_does_not_write(self):
        from qcrawl_core import anchor_end
        self.assertIsNone(anchor_end(list(map(msg, 'ab')), list(map(msg, 'abab'))))

    def test_first_capture_stitches_ordered_pages_and_stops_at_gap(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from qcrawl_core import capture, connect_archive, load_tail

        class FakeQQ:
            def groups(self, target):
                return 'example'

            def latest(self, name):
                return list(map(msg, 'cdef'))

            def changed_page(self, name, page, direction):
                return next(self.pages)

        qq = FakeQQ()
        qq.pages = iter([list(map(msg, 'abcd')), list(map(msg, 'xy'))])
        with TemporaryDirectory() as temp:
            db = connect_archive(Path(temp), True)
            self.assertEqual(capture(qq, '12345', db, 5)[:2], ('updated', 6))
            self.assertEqual(load_tail(db, '12345'), list(map(msg, 'abcdef')))
            db.close()


class DirectoryTests(unittest.TestCase):
    def test_only_rows_under_requested_category_are_used(self):
        from types import SimpleNamespace
        from qcrawl_core import QQ

        header = ['q-collapse-item__header']
        row = ['contact-item']
        nodes = [
            SimpleNamespace(get_name=lambda: '置顶群聊 1', classes=header),
            SimpleNamespace(classes=row),
            SimpleNamespace(get_name=lambda: '我加入的群聊 1', classes=header),
            SimpleNamespace(classes=row),
        ]
        qq = QQ.__new__(QQ)
        qq.children = lambda _: iter(nodes)
        qq.classes = lambda n: n.classes
        self.assertEqual(qq.rows(None, '我加入的群聊'), [nodes[3]])

    def test_category_poll_reads_header_once(self):
        from unittest.mock import Mock
        from qcrawl_core import QQ

        q = QQ.__new__(QQ)
        q.directory_delay = .18
        header = object()
        q.headers = Mock(side_effect=[{"组": (header, 1)}, {"组": (header, 1)}, {}])
        q.has = Mock(side_effect=lambda node, _: q.action.called and node is header)
        q.action = Mock()
        q.set_category(None, "组", True)
        self.assertEqual(q.headers.call_count, 2)


class LimitTests(unittest.TestCase):
    def test_first_latest_then_resume_in_order(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from unittest.mock import Mock
        from qcrawl_core import capture, connect_archive, load_tail

        qq = Mock()
        qq.latest.return_value = list(map(msg, "abcde"))
        with TemporaryDirectory() as temp:
            db = connect_archive(Path(temp), True)
            self.assertEqual(capture(qq, "12345", db, 1, limit=2)[1], 2)
            qq.changed_page.assert_not_called()
            self.assertEqual(load_tail(db, "12345"), list(map(msg, "de")))
            qq.latest.return_value = list(map(msg, "defghi"))
            self.assertEqual(capture(qq, "12345", db, 1, limit=2)[1], 2)
            self.assertEqual(load_tail(db, "12345"), list(map(msg, "defg")))
            self.assertEqual(capture(qq, "12345", db, 1, limit=2)[1], 2)
            self.assertEqual(load_tail(db, "12345"), list(map(msg, "defghi")))
            db.close()


class CacheTests(unittest.TestCase):
    def test_cache_round_trip_ttl_and_corruption(self):
        import os
        import time
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from qcrawl_core import read_group_cache, write_group_cache

        with TemporaryDirectory() as temp:
            path = Path(temp) / "qcrawl" / "groups.json"
            data = [{"id": "12345", "name": "测试群", "category": "置顶群聊"}]
            self.assertIsNone(read_group_cache(path, 60))
            write_group_cache(path, data)
            self.assertEqual(read_group_cache(path, 60), data)
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertIsNone(read_group_cache(path, 0))
            old = time.time() - 120
            os.utime(path, (old, old))
            self.assertIsNone(read_group_cache(path, 60))
            self.assertEqual(read_group_cache(path), data)
            path.write_text("{invalid")
            self.assertIsNone(read_group_cache(path))

    def test_list_group_cache_does_not_open_qq_or_filter_whitelist(self):
        import contextlib
        import io
        import json
        import os
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from unittest.mock import patch
        from qcrawl_core import main, write_group_cache

        with TemporaryDirectory() as temp:
            root = Path(temp)
            cfg = root / "config/qcrawl/config.toml"
            cfg.parent.mkdir(parents=True)
            cfg.write_text('groups = ["99999"]')
            write_group_cache(root / "cache/qcrawl/groups.json",
                              [{"id": "12345", "name": "测试群", "category": "置顶群聊"}])
            out = io.StringIO()
            with patch.dict(os.environ, XDG_CACHE_HOME=str(root / "cache"),
                            XDG_CONFIG_HOME=str(root / "config")), \
                 patch("sys.argv", ["qcrawl", "list-group", "--json"]), \
                 patch("qcrawl_core.QQ", side_effect=AssertionError("unexpected live QQ")), \
                 contextlib.redirect_stdout(out):
                self.assertEqual(main(), 0)
            self.assertEqual(json.loads(out.getvalue()), [{"id": "12345", "name": "测试群"}])


class HistoryTests(unittest.TestCase):
    def test_backfill_preserves_existing_sequence_and_is_idempotent(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from unittest.mock import Mock
        from qcrawl_core import capture, connect_archive

        qq = Mock()
        qq.latest.return_value = list(map(msg, "cdef"))
        qq.changed_page.return_value = None
        qq.chat_edge.return_value = True
        with TemporaryDirectory() as temp:
            db = connect_archive(Path(temp), True)
            capture(qq, "12345", db, 0)
            qq.changed_page.side_effect = [list(map(msg, "abcd")), None]
            self.assertEqual(capture(qq, "12345", db, 5, backfill=True)[:2], ("updated", 2))
            qq.changed_page.side_effect = [list(map(msg, "abcd")), None]
            self.assertEqual(capture(qq, "12345", db, 5, backfill=True)[:2], ("unchanged", 0))
            self.assertEqual([seq for seq, in db.execute("SELECT seq FROM messages ORDER BY seq")],
                             [-1, 0, 1, 2, 3, 4])
            db.close()

    def test_backfill_keeps_unaligned_segments_without_changing_archive(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from unittest.mock import Mock
        from qcrawl_core import archive_export, capture, connect_archive, delete_archive

        qq = Mock()
        qq.latest.return_value = list(map(msg, 'cdef'))
        qq.recover_older_overlap.return_value = None
        with TemporaryDirectory() as temp:
            directory = Path(temp)
            db = connect_archive(directory, True)
            capture(qq, "12345", db, 0)
            original = list(archive_export(db, "12345"))
            qq.latest.return_value = list(map(msg, 'wxyz'))
            qq.changed_page.return_value = list(map(msg, 'ab'))
            for _ in range(2):
                status, count, detail = capture(qq, "12345", db, 5, backfill=True)
                self.assertEqual((status, count), ('uncertain', 0))
                self.assertIn('6 条已保存在待对齐片段中', detail)
            self.assertEqual(list(archive_export(db, "12345")), original)
            self.assertCountEqual(
                [row['messages'] for row in archive_export(db, "12345", unmerged=True)],
                [list(map(msg, 'wxyz')), list(map(msg, 'ab'))],
            )
            db.close()
            self.assertEqual(delete_archive(directory, "12345"), 4)
            db = connect_archive(directory, False)
            self.assertEqual(list(archive_export(db, "12345", unmerged=True)), [])
            db.close()

    def test_backfill_recovers_a_skipped_overlap_before_writing(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from unittest.mock import Mock, patch
        from qcrawl_core import QQ, capture, connect_archive, load_tail

        qq = QQ.__new__(QQ)
        qq.groups = Mock(return_value=('example',))
        qq.latest = Mock(return_value=list(map(msg, 'cdef')))
        qq.changed_page = Mock(side_effect=[list(map(msg, 'xy')), None])
        qq.chat_edge = Mock(return_value=True)
        qq.scroll_chat = Mock()
        qq.snapshot = Mock(side_effect=[list(map(msg, 'za')), list(map(msg, 'abcd'))])
        with TemporaryDirectory() as temp, patch('qcrawl_core.time.sleep'):
            db = connect_archive(Path(temp), True)
            capture(qq, '12345', db, 0)
            self.assertEqual(capture(qq, '12345', db, 5, backfill=True)[:2], ('updated', 2))
            self.assertEqual(qq.scroll_chat.call_count, 2)
            self.assertEqual(load_tail(db, '12345'), list(map(msg, 'abcdef')))
            db.close()

    def test_small_scroll_then_fallback(self):
        from unittest.mock import Mock, patch
        from qcrawl_core import QQ
        qq = QQ.__new__(QQ)
        qq.scroll_chat = Mock()
        before = list(map(msg, "cd"))
        after = list(map(msg, "bc"))
        qq.snapshot = Mock(side_effect=[before, before, after])
        with patch("qcrawl_core.time.sleep"):
            self.assertEqual(qq.changed_page(None, before, "scrollUp"), after)
        self.assertEqual([call.args[1] for call in qq.scroll_chat.call_args_list],
                         ["scrollBackward", "scrollUp", "scrollBackward"])

    def test_scroll_stall_before_top_uses_row_fallback(self):
        from unittest.mock import Mock, patch
        from qcrawl_core import QQ

        qq = QQ.__new__(QQ)
        before, after = list(map(msg, "cd")), list(map(msg, "bc"))
        qq.scroll_chat = Mock()
        qq.chat_edge = Mock(return_value=False)
        qq.reveal_older_row = Mock(return_value=True)
        qq.snapshot = Mock(side_effect=[before, before, before, after])
        with patch("qcrawl_core.time.sleep"):
            self.assertEqual(qq.changed_page(None, before, "scrollUp"), after)
        qq.reveal_older_row.assert_called_once()
