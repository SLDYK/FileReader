import platform
import tkinter as tk

from tkinter import messagebox
from file_reader_core import get_adb_path


def create_app():
    system = platform.system()
    if system == "Windows":
        from frontend_win import create_app as create_windows_app

        return create_windows_app()
    if system == "Darwin":
        from frontend_mac import create_app as create_mac_app

        return create_mac_app()
    raise RuntimeError(f"暂不支持当前系统: {system}")


def main():
    try:
        get_adb_path()
        app = create_app()
        app.mainloop()
    except (FileNotFoundError, RuntimeError) as e:
        root = tk.Tk()
        root.withdraw()
        messagebox.showerror("启动失败", str(e))
        root.destroy()


if __name__ == "__main__":
    main()