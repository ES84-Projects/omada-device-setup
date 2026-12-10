import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock,patch

from atomic_report import save


class AtomicReportTests(unittest.TestCase):
    def test_transient_replace_lock_retries_only_same_public_file_write(self):
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/'report.json'
            save(path,{'state':'before'})
            original=Path.replace
            calls=[]
            def replace(source,target):
                calls.append(target)
                if len(calls)<3:raise PermissionError('Transient sharing violation')
                return original(source,target)
            sleeper=Mock()
            with patch.object(Path,'replace',replace):save(path,{'state':'verified'},sleep=sleeper)
            self.assertEqual(json.loads(path.read_text()),{'state':'verified'})
            self.assertEqual(sleeper.call_count,2)
            self.assertEqual(calls,[path]*3)

    def test_persistent_lock_is_bounded_and_keeps_previous_report_intact(self):
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/'report.json'
            save(path,{'state':'before'})
            sleeper=Mock()
            with patch.object(Path,'replace',side_effect=PermissionError('locked')):
                with self.assertRaises(PermissionError):save(path,{'state':'after'},sleep=sleeper,attempts=3)
            self.assertEqual(sleeper.call_count,2)
            self.assertEqual(json.loads(path.read_text()),{'state':'before'})


if __name__=='__main__':unittest.main()
