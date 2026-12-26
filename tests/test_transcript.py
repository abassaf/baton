import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills" / "baton"))
from baton import reconstruct_transcript


class TranscriptTest(unittest.TestCase):
    def test_stream_mixed_log_without_reading_the_whole_file(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "events.jsonl"
            source.write_bytes(
                b'{"message":{"role":"user","content":"first"}}\r\n'
                b'{"type":"assistant","data":{"content":[{"type":"text","text":"second"}]}}\r'
                b'{"isMeta":true,"type":"user","message":{"content":"hidden"}}\n'
                b'{"payload":{"role":"tool","content":"unused"}}\n'
                b'bad json\xe2\x80\xa8{"payload":{"role":"user","content":"la\xffst"}}'
            )
            with patch.object(Path, "read_text", side_effect=AssertionError("whole log read")):
                transcript = reconstruct_transcript(source)
            self.assertEqual(transcript, (
                f"# Transcript (reconstructed)\n\nSource: `{source}`\n\n"
                "\n**User:** first\n\n\n**Assistant:** second\n\n\n**User:** last\n"
            ))
