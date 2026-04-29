from file_reader_core import FileManagerApp


class MacFileManagerApp(FileManagerApp):
    UI_FONT = "PingFang SC"
    MONO_FONT = "Menlo"


def create_app() -> MacFileManagerApp:
    return MacFileManagerApp()