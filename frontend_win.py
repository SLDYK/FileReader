from file_reader_core import FileManagerApp


class WindowsFileManagerApp(FileManagerApp):
    UI_FONT = "Microsoft YaHei UI"
    MONO_FONT = "Consolas"


def create_app() -> WindowsFileManagerApp:
    return WindowsFileManagerApp()