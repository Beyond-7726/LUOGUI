<img src="assets/logo.png" width="100" alt="洛龟图标">

# 洛龟 LuoGui · 5.2 UX15

洛龟是一款个人知识管理与学习应用。把课程讲义、论文和笔记放入知识空间后，可以检索原文、围绕资料提问、整理知识联系，并生成练习和查看批改结果。

## 快速体验

1. 在知识库中新建空间，导入一份 PDF、Word 或 PowerPoint 文件。
2. 在任务中心查看解析与索引进度，完成后搜索文档中的关键词，打开原文核对。
3. 在设置中配置模型后，可使用资料问答、知识发现和学习练习。使用云端模型时，请确认所选资料允许发送给对应服务商。

## Windows 本地运行

开发环境使用 Python 3.13 和 Edge WebView2。以下命令在项目目录运行。

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe desktop.py
```

也可通过浏览器运行 ` .\.venv\Scripts\python.exe -m streamlit run app.py `，打开 http://localhost:8501 。

## 测试与打包

```powershell
.\.venv\Scripts\python.exe -m pip install pytest pyinstaller
.\.venv\Scripts\python.exe -m pytest tests/test_ux15_center.py
.\.venv\Scripts\python.exe -m PyInstaller build_desktop.spec
```

打包入口为 `dist/LuoGui/LuoGui.exe`，分发时需保留同目录的依赖文件。本仓库仅提供源码、应用资源与部分回归测试。模型密钥和个人知识库由使用者在本机配置。
