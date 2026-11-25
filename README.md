# 面试资料问答 MVP

这是一个单轮面试问答预览。React 页面将问题发给 FastAPI。后端用 BM25 检索 Markdown 资料，调用 DeepSeek 选出能支撑回答的片段，再校验引用并用原文组成回答。页面显示完整回答、部分回答或资料不足，并可展开引用。

`backend/interview_preview/` 包含三份 Java 面试笔记和一份虚构项目笔记。启动时加载该目录中的 `.md` 文件。资料使用一级标题作为文档名，二级标题作为引用章节，空行分隔可检索的段落。修改资料后重启后端。

## 本地运行

需要 Python 3.10+ 和 Node.js 20.19+ 或 22.12+。先创建并激活 Python 虚拟环境，然后在 `backend` 目录执行：

```sh
python -m pip install -r requirements.txt
```

默认使用旧数据治理 Agent 的配置，接口为 `https://api.deepseek.com/chat/completions`，模型为 `deepseek-flash`。本机已有 `SPRING_AI_OPENAI_API_KEY` 时可直接复用。否则，把 `backend/.env.example` 复制为 `backend/.env`，在其中填入 `DEEPSEEK_API_KEY`。如需覆盖已有的密钥，可为本服务配置 `AGENT_API_KEY`。密钥只由后端读取，`.env` 已加入忽略规则。

从 `backend` 启动 API：

```sh
python -m uvicorn interview_preview.main:app --host 127.0.0.1 --port 8001
```

另开终端，从 `frontend` 启动页面：

```sh
npm ci
npm run dev
```

访问 [http://127.0.0.1:5174](http://127.0.0.1:5174)，试问「HashMap 的默认负载因子是多少？」。生产前端构建可用 `npm run build` 验证。

## 发布镜像

GitHub Actions 在推送 `main` 或手动运行 **Build interview QA image** 时构建 `linux/amd64` 镜像，并检查首页、`/health` 和 `/api/ask`。每次构建使用开始时的北京时间生成 `YYYYMMDD-HHMMSS` 标签，例如 `20261125-153012`。在 GitHub 仓库 **Settings → Secrets and variables → Actions** 中添加 `TCR_USERNAME` 和 `TCR_PASSWORD` 后，`main` 的运行会发布镜像，例如 `ccr.ccs.tencentyun.com/personal-devops/devops-demo:20261125-153012`。首次配置后可以从 `main` 手动运行。缺少 Secret 时，构建和检查照常运行，流水线会在摘要中标明镜像发布已跳过。

## 在腾讯云服务器上首次部署

确认服务器是 `x86_64`。把 `compose.yaml` 和根目录的 `.env.example` 放到服务器同一目录，复制 `.env.example` 为 `.env`。从发布成功的 GitHub Actions 运行摘要中找到 `Published`，将镜像地址冒号后的标签填入 `IMAGE_TAG`，并在服务器上填入 `DEEPSEEK_API_KEY`。Compose 也兼容已有的 `AGENT_API_KEY` 和 `SPRING_AI_OPENAI_API_KEY`。密钥按 `AGENT_API_KEY`、`SPRING_AI_OPENAI_API_KEY`、`DEEPSEEK_API_KEY` 的顺序取第一个非空值。模型地址和名称由后端使用上述默认值，也可通过 `AGENT_BASE_URL` 和 `AGENT_MODEL` 覆盖。然后执行：

```sh
docker login ccr.ccs.tencentyun.com
docker compose pull
docker compose up -d --wait
curl -fsS http://127.0.0.1:8080/health
```

容器端口只绑定云服务器的回环地址。从本机用 `ssh -L 8080:127.0.0.1:8080 <SSH用户名>@<服务器地址>` 建立转发后，打开 [http://127.0.0.1:8080](http://127.0.0.1:8080) 试问并核对引用。
