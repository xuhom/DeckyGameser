import io
import unittest
from gameser_sources import _rar_members


class QuickOpenTest(unittest.TestCase):
    def parse(self, record):
        data = ('Archive: a.rar\n Name: game.exe\n Type: File\n Size: 8\n Ratio: -->\n\n'
                + record + '\n\nArchive: a.r00\n Name: game.exe\n Type: File\n Size: 8\n Ratio: <--\n')
        return _rar_members(io.BytesIO(data.encode()), ['a.rar', 'a.r00'], 1, lambda: None)

    def test_index_does_not_interrupt_continuation(self):
        self.assertEqual(self.parse(' Name: QO\n Type: Service\n Size: 296'),
                         [('game.exe', False, 8, 0o644)])

    def test_comment_is_metadata_only_for_service_records(self):
        self.assertEqual(self.parse(' Name: CMT\n Type: Service\n Size: 308\n Attributes: .B'),
                         [('game.exe', False, 8, 0o644)])
        listing = io.BytesIO(b'Archive: a.rar\n Name: CMT\n Type: File\n Size: 12\n')
        self.assertEqual(_rar_members(listing, ['a.rar'], 1, lambda: None), [('CMT', False, 12, 0o644)])
        for field in ('Target', 'Redirection'):
            with self.assertRaises(ValueError):
                self.parse(f' Name: CMT\n Type: Service\n {field}: foo')

    def test_other_types_and_redirections_still_rejected(self):
        for record in (' Name: other\n Type: Service', ' Name: QO\n Type: Unix symlink',
                       ' Name: QO\n Type: Service\n Target: foo', ' Name: QO\n Type: Service\n Redirection: foo'):
            with self.assertRaises(ValueError):
                self.parse(record)
