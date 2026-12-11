import os
import sys
import unittest
from unittest.mock import patch
from PySide6.QtCore import QProcess, QProcessEnvironment

from agent import runner_stop


class RunnerStopTests(unittest.TestCase):
    def test_qprocess_delivers_stop_to_python_interpreter(self):
        proc = QProcess()
        env = QProcessEnvironment.systemEnvironment()
        env.insert(runner_stop.GUI_STOP_PIPE, "1")
        proc.setProcessEnvironment(env)
        script = (
            "from agent.runner_stop import gui_stop_check\n"
            "import time\n"
            "stopped = gui_stop_check()\n"
            "print('ready', flush=True)\n"
            "while not stopped(): time.sleep(0.01)\n"
            "print('stopped', flush=True)"
        )
        proc.start(sys.executable, ["-u", "-c", script])
        try:
            self.assertTrue(proc.waitForReadyRead(5000))
            self.assertEqual(bytes(proc.readAllStandardOutput()).strip(), b"ready")
            self.assertEqual(proc.write(runner_stop.STOP_COMMAND), len(runner_stop.STOP_COMMAND))
            proc.closeWriteChannel()
            self.assertTrue(proc.waitForFinished(5000))
            self.assertEqual(proc.exitCode(), 0)
            self.assertEqual(bytes(proc.readAllStandardOutput()).strip(), b"stopped")
        finally:
            if proc.state() != QProcess.ProcessState.NotRunning:
                proc.kill()
                proc.waitForFinished(5000)

    def test_private_pipe_receives_sticky_command_and_parent_eof(self):
        for command in (True, False):
            with self.subTest(command=command):
                read, write = os.pipe()
                with (os.fdopen(read, "rb") as reader, os.fdopen(write, "wb", buffering=0) as writer,
                      patch.object(runner_stop.sys, "stdin", reader),
                      patch.dict(os.environ, {runner_stop.GUI_STOP_PIPE: "1"})):
                    stop = runner_stop.gui_stop_check()
                    self.assertFalse(stop())
                    if command:
                        writer.write(b"ST")
                        self.assertFalse(stop())
                        writer.write(b"OP\n")
                    else:
                        writer.close()
                    self.assertTrue(stop())
                    self.assertTrue(stop())
