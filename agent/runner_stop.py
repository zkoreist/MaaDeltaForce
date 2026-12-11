"""Cooperative shutdown over the foreground-entry runner's private QProcess stdin pipe."""
import os
import sys


GUI_STOP_PIPE = "MAA_NATIVE_GUI_STOP_PIPE"
STOP_COMMAND = b"STOP\n"


def gui_stop_check():
    if os.environ.get(GUI_STOP_PIPE) != "1":
        return lambda: False
    import msvcrt
    import pywintypes
    import win32file
    import win32pipe

    handle = msvcrt.get_osfhandle(sys.stdin.fileno())
    if win32file.GetFileType(handle) != win32file.FILE_TYPE_PIPE:
        raise RuntimeError("无法连接前台进场的停止通道")

    def requested():
        # Leave the command in the pipe: every guard, including those in Maa
        # callbacks, observes the same sticky stop without a competing reader.
        try:
            data, _, _ = win32pipe.PeekNamedPipe(handle, len(STOP_COMMAND))
        except pywintypes.error as exc:
            if exc.winerror in (109, 232, 233):  # Parent closed the pipe.
                return True
            raise
        return data == STOP_COMMAND

    return requested
