# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller 打包配置 —— 珞珈智学桌面应用。

用法：
    .venv/Scripts/python.exe -m PyInstaller build_desktop.spec --noconfirm

产物：
    dist/LuoGui/LuoGui.exe

为什么用 onedir 而不是 onefile
------------------------------
onefile 每次启动都要把几百 MB 解压到临时目录，冷启动 10 秒以上，
而且 Streamlit 会频繁读取静态资源，解压目录被系统清理时会直接崩。
onedir 启动快、可用 zip 分发，是桌面应用的常规做法。
"""

from pathlib import Path

from PyInstaller.utils.hooks import collect_data_files, collect_submodules

# ---------------------------------------------------------------- 路径
ROOT = Path(SPECPATH).resolve()   # noqa: F821  (SPECPATH 由 PyInstaller 注入)

# ---------------------------------------------------------------- 数据文件
datas: list[tuple[str, str]] = [
    # 应用入口脚本与源码包（服务子进程要按路径读取 app.py）
    (str(ROOT / "app.py"), "."),
    (str(ROOT / "src" / "luojia"), "src/luojia"),
    # Streamlit 主题配置（深色 + 上传上限）
    (str(ROOT / ".streamlit"), ".streamlit"),
    (str(ROOT / "assets"), "assets"),
]

# Streamlit 前端静态资源：缺了会白屏
datas += collect_data_files("streamlit")

# 关键：Streamlit 启动时会调 importlib.metadata.version("streamlit") 读版本，
# 打包后若缺少 dist-info 元数据会抛 PackageNotFoundError 直接崩。
# 同理补上其他会自检版本的包。
import importlib.metadata as _md
import site as _site

_SITE_DIRS = [Path(p) for p in _site.getsitepackages()]
_META_PKGS = [
    "streamlit", "openai", "chromadb", "fastembed",
    "pywebview", "httpx", "keyring", "onnxruntime", "numpy", "pydantic",
    # 第三阶段文档解析依赖
    "pymupdf", "python-pptx", "python-docx", "lxml", "pillow",
]
for _dist in _md.distributions():
    try:
        _name = (_dist.metadata["Name"] or "").lower()
    except Exception:  # noqa: BLE001
        continue
    if not any(_name.startswith(p) for p in _META_PKGS):
        continue
    _dist_name = _dist.metadata["Name"]
    _version = _dist.version
    _dir_name = f"{_dist_name.replace('-', '_')}-{_version}.dist-info"
    for _sd in _SITE_DIRS:
        _candidate = _sd / _dir_name
        if _candidate.exists():
            datas.append((str(_candidate), _dir_name))
            break

# Chroma 的迁移脚本与内置资源
datas += collect_data_files("chromadb")

# PyWebView 在 Windows 上依赖 .NET 互操作程序集
for pkg in ("webview", "clr_loader", "pythonnet"):
    try:
        datas += collect_data_files(pkg)
    except Exception:  # noqa: BLE001 - 可选包，缺失不影响主流程
        pass

# ---------------------------------------------------------------- 隐藏导入
hiddenimports: list[str] = [
    # Streamlit 运行时按字符串动态导入的模块
    "streamlit.web.bootstrap",
    "streamlit.runtime.scriptrunner.magic_funcs",
    "streamlit.components.v1",
    # 数据库与解析
    "sqlite3",
    # pandas 初始化本身依赖 plotting 公共接口；Streamlit 表格也需要它。
    # 此接口不等于 matplotlib 绘图后端，不能随可选绘图库一起排除。
    "pandas.plotting",
    # WebView 后端
    "webview.platforms.winforms",
    "webview.platforms.edgechromium",
    # 本项目按需导入的页面模块（避免被判定为未使用而漏打）
    "luojia.pages.home",
    "luojia.pages.knowledge_base",
    "luojia.pages.chat",
    "luojia.pages.study",
    "luojia.pages.models",
    "luojia.pages.models_llm",
    "luojia.pages.models_embedding",
    "luojia.pages.settings",
    "luojia.ui.theme",
    "luojia.ui.components",
    "luojia.ui.model_forms",
    "luojia.llm.client",
    "luojia.llm.errors",
    # 第三阶段：文档解析与向量索引
    "luojia.parsing",
    "luojia.chunking",
    "luojia.indexing",
    "luojia.vector_store",
]

# 项目使用 src 布局，spec 执行时 Analysis.pathex 尚未生效。
# 直接枚举项目模块，确保按页面名称动态加载的新入口也进入冻结包。
for _source in sorted((ROOT / 'src' / 'luojia').rglob('*.py')):
    _relative = _source.relative_to(ROOT / 'src')
    _parts = _relative.parent.parts if _source.name == '__init__.py' else _relative.with_suffix('').parts
    if all(part.isidentifier() for part in _parts):
        hiddenimports.append('.'.join(_parts))

# 这些第三方包内部大量动态导入，整体收集子模块
for pkg in (
    "openai", "httpx", "keyring", "chromadb", "fastembed",
    "pymupdf", "pptx", "docx",
):
    try:
        hiddenimports += collect_submodules(pkg)
    except Exception:  # noqa: BLE001
        pass

# ---------------------------------------------------------------- 排除
excludes = [
    "matplotlib", "scipy", "tkinter",
    "PyQt5", "PySide2", "PySide6", "notebook", "IPython",
    "pytest", "playwright", "pyinstaller",
]

# ---------------------------------------------------------------- 构建
a = Analysis(  # noqa: F821
    [str(ROOT / "desktop.py")],
    pathex=[str(ROOT / "src")],
    binaries=[],
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=excludes,
    noarchive=False,
    optimize=0,
)

pyz = PYZ(a.pure)  # noqa: F821

exe = EXE(  # noqa: F821
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="LuoGui",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,           # UPX 会破坏 onnxruntime 的 DLL
    console=False,       # 无控制台窗口
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=str(ROOT / "assets" / "app.ico"),
)

coll = COLLECT(  # noqa: F821
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="LuoGui",
)

