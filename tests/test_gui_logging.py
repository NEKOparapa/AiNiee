import io
import logging
import unittest

from Backend.core.log_system import _GUIHandler


class GuiLoggingTest(unittest.TestCase):
    def setUp(self):
        self.logger = logging.Logger("uvicorn.access")
        self.file_log = io.StringIO()
        self.logger.addHandler(logging.StreamHandler(self.file_log))
        self.gui = _GUIHandler()
        self.logger.addHandler(self.gui)
        self.lines = []
        self.gui.subscribe(lambda line, *_: self.lines.append(line))

    def access(self, path, status=200, method="GET", level=logging.INFO):
        self.logger.log(level, '%s - "%s %s HTTP/%s" %d', "127.0.0.1:5002", method, path, "1.1", status)

    def test_successful_polls_only_go_to_file(self):
        self.access("/health")
        self.access("/api/jobs/" + "a" * 32)
        self.access("/api/jobs/another?detail=1")
        self.assertEqual(len(self.file_log.getvalue().splitlines()), 3)
        self.assertEqual(self.lines, [])
        replay = []
        self.gui.subscribe(lambda line, *_: replay.append(line))
        self.assertEqual(replay, [])

    def test_failures_warnings_and_other_requests_stay_visible(self):
        self.access("/health", 503)
        self.access("/api/jobs/missing", 404)
        self.access("/api/jobs/example", level=logging.WARNING)
        self.access("/api/jobs/example/cancel", method="POST")
        self.access("/api/project")
        self.assertEqual(self.lines, self.file_log.getvalue().splitlines())
