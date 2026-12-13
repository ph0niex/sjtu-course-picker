# SJTU 选课 / 捡课控制台

面向上海交通大学教务选课系统（`i.sjtu.edu.cn`）的本地 Python Web 控制台。免抓包、免手动复制请求参数，登录后自动发现选课上下文，支持精确课程与按类别批量捡课，并针对半夜 Cookie 过期、教务维护做了完整的自动容错与**登录失效自动重登**。

> **免责声明**：本项目仅供学习交流与个人自动化研究使用。请遵守学校教务系统相关规定，不要用于影响他人选课的恶意抢占或批量请求。使用本工具产生的一切后果由使用者自行承担。

---

## 功能特性

- **免抓包自动参数发现**：登录后自动解析选课首页与各选课类别页签的隐藏字段（`kklxdm`、`xkkz_id`、`rwlx`、`xklc` 等），并支持通识板块（`kcgs_list`）与在线搜索课程 / 教学班。
- **账密自动登录（支持 `.env` 一键登录 + 自动识码）**：可直接在 `.env` 中配置 `DEEPSEEK_API_KEY`、`SJTU_USERNAME`、`SJTU_PASSWORD`，在控制台点击「使用 .env 一键登录」（或留空表单提交）；也支持在网页临时输入账密。后端会自动打开登录页、填写表单、识别验证码并提交；若已在弹出的 Chrome 中手动完成登录，控制台会自动检测并支持点击「同步浏览器登录态」立即同步。
- **登录失效自动重登**：心跳检测到 `SESSION_EXPIRED` 后，先尝试 jAccount SSO 静默续期；仍需要验证码时，用记住的账密 + 自动识码在**后端**自动重登（最多重试 3 次验证码），前端不弹窗、不打断。
- **双模式捡课**：
  - **精确课程 / 教学班队列**：指定课程或教学班，自动跟踪刷新 `do_jxb_id`。
  - **按类别批量捡课规则**：支持类别、通识模块、包含/排除关键词、教师、时间、余量策略。
- **上限保护**：单规则最多选 N 门、全局最多选 M 门 / 学分上限，达到后自动停用或停机。
- **半夜容错**：双层保活心跳、`allow_redirects=False` 精准分类 `302 / 401 / 403 / 维护页`、凌晨降频、指数退避（上限 60 秒）、`do_jxb_id` 自动刷新。
- **离线 `--mock` 演练模式**：零第三方依赖即可在浏览器里完整演练选课、放名额、Cookie 过期、503 维护、强制下线自动重登。
- **本地状态持久化**：任务队列、规则与频控配置原子保存到 `course_picker/data/state.json`（不保存任何密码与 Cookie）。
- **独立的识图 / OCR 工具**：`course_picker/vision.py` 可单独调用，把本地/网络图片交给 DeepSeek 多模态模型。

---

## 工作原理（简版）

1. 你在网页输入 jAccount 账号密码，点「自动登录」。
2. 后端用 Selenium 打开 Chrome，进入登录页，填写账号密码，截取验证码。
3. 验证码 PNG 直接通过 `course_picker.vision.recognize_image` 交给 DeepSeek 视觉模型识别，只保留字母数字，然后自动提交。
4. 登录成功后同步 Cookie，加载选课上下文，并启动后台心跳保活。
5. 任何教务请求一旦被判定为 `SESSION_EXPIRED`（302 跳登录页 / 401 / 403 / 出现登录表单等），先尝试 SSO 静默续期；失败则用记住的账密自动重登（验证码自动识别），成功后自动刷新 `do_jxb_id` 并继续捡课。

---

## 目录结构

```text
.
├── run_web_picker.py               # CLI 启动入口（--mock / --port / --host 等）
├── requirements.txt                # 依赖清单
├── .env.example                    # 环境变量模板（复制为 .env 使用）
├── README.md
├── course_picker/
│   ├── vision.py                   # DeepSeek 多模态识图封装（本地/网络图片、OCR、CLI）
│   ├── models.py                   # 状态枚举与数据模型
│   ├── config.py                   # 教务端点、Payload 清洗与原子 JSON 持久化
│   ├── html_parser.py              # 选课页 HTML 解析与 HTTP 响应分类器
│   ├── sjtu_client.py              # SJTU 客户端抽象与 LiveSJTUClient
│   ├── auth_manager.py             # 认证管理器：账密自动登录 + 自动重登
│   ├── picker_engine.py            # 线程安全的双模式捡课与保活自愈引擎
│   ├── mock_sjtu.py                # 离线 --mock 教务仿真
│   ├── web_server.py               # 纯标准库本地 HTTP 服务与 JSON REST API
│   └── static/index.html           # 自包含单页中文控制台 UI
└── tests/                          # 单元测试（unittest）
    ├── test_html_parser.py
    ├── test_picker_engine.py
    ├── test_web_server.py
    ├── test_auth_manager.py
    └── test_vision.py
```

---

## 环境要求

- **Python 3.11+**（已在 3.14 下验证）。
- **离线 `--mock` 模式与单元测试**：零第三方依赖，仅需标准库。
- **真实教务系统（LIVE）模式**：需要安装 `requests`、`selenium`，以及本机可用的 **Google Chrome** 浏览器。
- **自动识别验证码**：需要 `openai` SDK 和 **DeepSeek API Key**（`DEEPSEEK_API_KEY`）。

---

## 下载

```bash
git clone https://github.com/ph0niex/sjtu-course-picker.git
cd sjtu-course-picker
```

> 也可以点击仓库页面右上角 **Code → Download ZIP** 下载压缩包。

---

## 安装

建议使用虚拟环境：

```bash
python3 -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -r requirements.txt
```

> 只跑离线演练（`--mock`）时可以不装依赖，直接运行。

---

## 配置

复制环境变量模板，并填写你的 DeepSeek API Key：

```bash
cp .env.example .env
# 编辑 .env，填入 DEEPSEEK_API_KEY
```

```ini
DEEPSEEK_API_KEY=sk-xxxxxxxx
# 可选：填写后可在网页直接「使用 .env 一键登录」，并用于失效后自动重登
SJTU_USERNAME=
SJTU_PASSWORD=
```

启动脚本会自动读取项目根目录的 `.env`（不会覆盖已存在的环境变量）。也可以直接 `export DEEPSEEK_API_KEY=...`。

> 账号密码**不会写入磁盘**：网页登录时输入的账密只保存在进程内存；`SJTU_USERNAME` / `SJTU_PASSWORD` 也只从环境变量读取。`.env` 已被 `.gitignore` 忽略，不会上传。

---

## 使用

### 1. 离线演练（推荐先上手，无需任何配置）

```bash
python3 run_web_picker.py --mock
```

浏览器自动打开 `http://127.0.0.1:8765`。在登录卡片输入任意账号密码点「自动登录」即可进入（Mock 下验证码视为自动识别为 `MOCK`）。

页面顶部「故障演练」可模拟：

| 按钮 | 说明 |
| --- | --- |
| BIO1005 放名额 | 放出一个名额供捡课 |
| 模拟 Cookie 过期 | 触发 SSO 静默续期（无需验证码） |
| 模拟 503 维护 | 触发指数退避重试 |
| 模拟强制下线 | 触发「账密 + 自动识码」的自动重登 |

### 2. 真实模式启动

```bash
source .venv/bin/activate
python3 run_web_picker.py
```

启动后：

1. 在「登录教务系统」点击「使用 .env 一键登录」（若已在 `.env` 配置好账号密码与 Key），或直接输入 jAccount 账号密码点「自动登录」。若在弹出的 Chrome 中手动完成登录，后台会自动同步（也可点击「同步浏览器登录态」）。
2. 顶部状态变为绿色「已登录」即成功；登录后自动加载选课类别。
3. 在「课程查询」搜索课程、查看教学班，把课程加入「精确捡课」或配置「按类规则」。
4. 点「启动捡课」开始；登录失效时会**自动重新登录**，无需人工干预。

挂过夜 / 半夜捡课建议配合 `caffeinate` 防止电脑休眠：

```bash
caffeinate -i python3 run_web_picker.py
```

### 3. CLI 参数

| 参数 | 默认值 | 说明 |
| --- | --- | --- |
| `--host` | `127.0.0.1` | 监听地址（仅限本机 IPv4 回环） |
| `--port` | `8765` | 本地 Web 服务端口（`0` 由系统分配） |
| `--mock` | 关闭 | 开启离线模拟教务模式 |
| `--no-browser` | 关闭 | 启动时不自动打开系统默认浏览器 |
| `--state-file` | `course_picker/data/state.json` | 自定义状态持久化路径 |

### 4. 单独使用识图 / OCR

```bash
# OCR：只提取图片文字
python3 -m course_picker.vision screenshot.png --text

# 自定义提问
python3 -m course_picker.vision screenshot.png --prompt "图片里有什么文字？" --detail high
```

代码中调用：

```python
from course_picker import recognize_image, recognize_text

print(recognize_image("uuid_screenshot.png", "图片里有什么文字？"))
print(recognize_text("uuid_screenshot.png"))
```

---

## 运行测试

```bash
python3 -m py_compile run_web_picker.py course_picker/*.py tests/*.py
python3 -m unittest discover -s tests -v
```

---

## 安全与隐私

- Web 服务仅监听本机 IPv4 回环地址（`127.0.0.1`），并校验 `Host` / `Origin` / `Sec-Fetch-Site`。
- **不会**把账号密码或会话 Cookie 写入磁盘或日志；密码仅保存在进程内存（或环境变量）。
- 验证码图片只在内存中处理，**不会落盘**。
- `course_picker/data/`、`.env`、`legacy/`（早期个人脚本）、截图文件均已加入 `.gitignore`，不会随仓库分发。

---

## 常见问题

**Q：登录时报「未设置 DEEPSEEK_API_KEY，无法自动识别验证码」？**
A：请先配置 `.env` 里的 `DEEPSEEK_API_KEY`（或 `export DEEPSEEK_API_KEY=...`），再启动。

**Q：真实模式打不开 Chrome / 登录失败？**
A：确认已安装 Google Chrome，且 `selenium` 版本与 Chrome 匹配；网络需能访问 `i.sjtu.edu.cn`。错误信息会显示在网页通知栏和日志里。

**Q：能不能不装任何依赖跑起来？**
A：可以，`python3 run_web_picker.py --mock` 用纯标准库离线演练；真实模式才需要 `requests`、`selenium`、`openai`。

---

## License

未指定开源许可证。如需分发，请在仓库中自行添加 `LICENSE` 文件。
