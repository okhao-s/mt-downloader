"""pytest 最简 conftest：让 `import app` / `import core` 可用且不启动网络。

app.py 的 import 副作用（建目录、挂静态、git 探测、起线程池）都是本地操作，
不联网。唯一障碍是 wecom.py 无条件 `from Crypto.Cipher import AES`，而本测试
环境可能缺 pycryptodome——这里在导入前注入最小 stub（被测函数不依赖真实加密）。
"""
import os
import sys
import types
from pathlib import Path

# 单测默认关闭任务持久化：避免测试里 add_job/update_job 写入真实 /app/data/jobs.db。
# 持久化测试自己用 monkeypatch.setenv("MT_JOBS_DB", tmp_path/...) 打开。
os.environ["MT_JOBS_DB"] = ""

# 项目根目录加入 sys.path，使 `import app` / `import core` 可用
ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def _stub_crypto() -> None:
    if "Crypto" in sys.modules:
        return
    try:
        import Crypto  # noqa: F401
    except ImportError:
        _crypto = types.ModuleType("Crypto")
        _cipher = types.ModuleType("Crypto.Cipher")
        _aes = types.ModuleType("Crypto.Cipher.AES")
        _aes.MODE_CBC = 2
        _aes.new = lambda *a, **k: None  # noqa: E731 被测路径不会真正调用解密
        _cipher.AES = _aes
        _crypto.Cipher = _cipher
        sys.modules["Crypto"] = _crypto
        sys.modules["Crypto.Cipher"] = _cipher
        sys.modules["Crypto.Cipher.AES"] = _aes


_stub_crypto()
