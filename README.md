# 面试资料问答 MVP

这是一个带知识库和角色权限的面试问答应用。React 提供多轮问答、登录和资料管理。FastAPI 通过 LangGraph 编排意图识别、关键词扩写和 BM25 检索，逐项核对证据，再由 DeepSeek 撰写带出处的 Markdown 回答。MySQL 保存资料、会话、用户和权限。

`backend/interview_preview/` 包含三份 Java 面试笔记和一份虚构项目笔记。迁移会为现有片段添加文档关联，在空库中导入自带样例。多轮问答和兼容的单次问答接口 `/api/ask` 均要求登录。

## 本地运行

需要 Python 3.10+ 和 Node.js 20.19+ 或 22.12+。先创建并激活 Python 虚拟环境，然后在 `backend` 目录执行：

```sh
python -m pip install -r requirements.txt
```

默认使用旧数据治理 Agent 的配置，接口为 `https://api.deepseek.com/chat/completions`，模型为 `deepseek-flash`。本机已有 `SPRING_AI_OPENAI_API_KEY` 时可直接复用。否则，把 `backend/.env.example` 复制为 `backend/.env`，在其中填入 `DEEPSEEK_API_KEY`。如需覆盖已有的密钥，可为本服务配置 `AGENT_API_KEY`。密钥只由后端读取，`.env` 已加入忽略规则。

本地后端通过 SSH 转发 `127.0.0.1:13316` 连接腾讯云 MySQL 的 `website-dev`，和线上 dev 共用开发数据。在 `backend/.env` 纳入 `backend/.env.example` 的开发配置并填写本地 dev 数据库账号密码。首次迁移还需配置 `ADMIN_BOOTSTRAP_PASSWORD` 初始化 `admin`，首次登录需修改初始密码。从 `backend` 使用仅对 `website-dev` 有建表和改表权限的账号执行迁移，可设置 `MYSQL_MIGRATION_USER` 与 `MYSQL_MIGRATION_PASSWORD` 临时覆盖应用账号。新版需要迁移至版本 14。数据库已完成迁移时可直接启动本地后端。

```sh
python -m interview_preview.migrate
```

从 `backend` 启动 API。

```sh
python -m uvicorn interview_preview.main:app --host 127.0.0.1 --port 8001
```

另开终端，从 `frontend` 启动页面：

```sh
npm ci
npm run dev
```

访问 [本地问答](http://127.0.0.1:5174) 即可匿名试问三次。同一浏览器刷新或重新打开页面后沿用剩余次数，额度用完时提示注册。登录支持邮箱或用户名，问答页只显示当前账号的会话。管理员登录后可进入 [资料管理](http://127.0.0.1:5174/library)，上传 `.md` 或 `.docx`，也可在当前文件夹新建 Markdown、预览、保存草稿或保存并发布。资料页支持删除所有类型的资料，并清除知识库中的原件、检索片段和关联图片。后续问答不会再检索到已删除的资料。已有会话保留历史回答。

匿名试问和账号问答均检索公开的就绪文档。文档和文件夹可以显式公开、设为私有或继承上一级。开发环境的上传原件、在线 Markdown 草稿和发布正文存入 `website-dev`。生产环境的上传原件存入文档卷。生产前端构建可用 `npm run build` 验证。

上传 Markdown 后会自动检测图片，将来自 `cdn.nlark.com` 的 HTTPS 图片交给当前 DeepSeek 识别。支持 PNG、JPEG、WebP。同一份文件的正文、图片和向量解析共用 30 分钟任务期限。识别后的文字保留所在章节并参与 BM25 检索。最终回复引用图片片段时，在「资料出处」展示缩略图并可打开原图。图像读取随文档公开范围生效。此前未生成图片证据的资料可以重新上传。

普通文档解析完成需要 MySQL 和 Qdrant 都写入成功。简历沿用全文检索。公开与私有资料都生成向量，问答只召回 MySQL 允许检索的文档。向量同步会就地补齐历史 Payload 的文档 ID，并继续使用 MySQL 向量缓存恢复缺失点。升级后台任务前，请统一使用同一开发库及开发 Collection 的后端版本，避免旧同步逻辑清理私有向量。

图片默认并发 3，单张最多 60 秒，图片识别阶段最多 20 分钟，整篇文档仍受 30 分钟任务期限约束。失败图片会记录在资料页「查看处理报告」中，有效正文继续向量化。每张图片的下载上限为 16 MiB，成功的图片暂存到磁盘后逐张入库。报告保留最近一次解析结果。通过 Compose 或后端的 .env 文件可配置以上时间和并发。

## 发布镜像

推送 `main` 或 `develop` 会触发 **Build interview QA image**。流水线构建 `linux/amd64` 镜像，并验证首页、`/health` 和未登录时 `/api/ask` 返回的状态码。也可以在 Actions 手动选择分支运行。

镜像标签使用构建开始时的北京时间。`main` 使用 `YYYYMMDD-HHMMSS`，`develop` 使用 `develop-YYYYMMDD-HHMMSS-<提交短哈希>`。配置仓库的 `TCR_USERNAME` 和 `TCR_PASSWORD` 后，这两个分支通过检查的镜像会发布到 `ccr.ccs.tencentyun.com/personal-devops/devops-demo`。取运行摘要的 `Published` 一行核对完整镜像地址。缺少任一 Secret 时，流水线仍构建和检查镜像，并在摘要标记发布已跳过。

## 在腾讯云服务器上首次部署

确认服务器是 `x86_64`。把 `compose.yaml`、`compose.mysql.yaml` 和根目录的 `.env.example` 放到服务器同一目录，复制 `.env.example` 为 `.env`。从发布成功的 GitHub Actions 运行摘要中找到 `Published`，将镜像地址冒号后的标签填入 `IMAGE_TAG`，并在服务器上填入 `DEEPSEEK_API_KEY`。Compose 也兼容已有的 `AGENT_API_KEY` 和 `SPRING_AI_OPENAI_API_KEY`。密钥按 `AGENT_API_KEY`、`SPRING_AI_OPENAI_API_KEY`、`DEEPSEEK_API_KEY` 的顺序取第一个非空值。模型地址和名称由后端使用上述默认值，也可通过 `AGENT_BASE_URL` 和 `AGENT_MODEL` 覆盖。先执行镜像仓库登录，再按下节配置并启动。

```sh
docker login ccr.ccs.tencentyun.com
```

沿用默认端口绑定时，从本机用 `ssh -L 8080:127.0.0.1:8080 <SSH用户名>@<服务器地址>` 建立转发，在服务启动后打开 [http://127.0.0.1:8080](http://127.0.0.1:8080) 登录并试问。

## 部署时配置 MySQL

生产数据库为 `website`，服务对外使用 `8080`。升级生产镜像时，在生产部署目录保留既有项目名和文档卷。使用新版 Compose 的变量配置公网端口时，设置 `APP_BIND_ADDRESS=0.0.0.0` 和 `APP_PORT=8080`。

首次接入时，为问答容器和 MySQL 建立共享网络，把查到的 Docker 网段用于数据库授权。

```sh
docker network create shared-services
docker network connect shared-services mysql
docker network inspect shared-services --format '{{(index .IPAM.Config 0).Subnet}}'
docker exec -it mysql mysql -u root -p
```

登录 MySQL 后，在以下 SQL 中填写查到的网段和独立的应用密码。新服务器可以先用 [初始化脚本](backend/interview_preview/mysql-init.sql) 建库建表。

```sql
CREATE USER IF NOT EXISTS 'interview_qa'@'<Docker 网段>' IDENTIFIED BY '<应用专用密码>';
GRANT SELECT, INSERT, UPDATE, DELETE ON website.* TO 'interview_qa'@'<Docker 网段>';
```

修改服务器部署目录里的 `.env`。从 GitHub Actions 的 `Published` 一行取新版镜像标签，保留服务器已有的 DeepSeek 密钥。

```dotenv
IMAGE_TAG=<新镜像标签>
MYSQL_HOST=mysql
MYSQL_PORT=3306
MYSQL_DATABASE=website
MYSQL_USER=interview_qa
MYSQL_PASSWORD=<上面设置的应用专用密码>
```

启用公网登录时，在 HTTPS 入口部署应用，把 HTTPS 访问地址写入 `PUBLIC_BASE_URL`，并设置 `APP_COOKIE_SECURE=true`。保存 MySQL 和文档卷的备份。随后在部署目录拉取镜像，给一次性迁移容器提供初始管理员密码，以及拥有目标库 DDL 权限的迁移账号。

```sh
docker compose -f compose.yaml -f compose.mysql.yaml pull
docker compose -f compose.yaml -f compose.mysql.yaml run --rm --no-deps \
  -e ADMIN_BOOTSTRAP_PASSWORD -e MYSQL_MIGRATION_USER -e MYSQL_MIGRATION_PASSWORD \
  interview-qa python -m interview_preview.migrate
docker compose -f compose.yaml -f compose.mysql.yaml up -d --wait
curl -fsS http://127.0.0.1:8080/health
```

将迁移需要的三个变量放入运行上述命令的终端环境。问答容器从 `compose.mysql.yaml` 挂载文档卷。健康检查通过后，登录管理页并试问「HashMap 的默认负载因子是多少？」，再用「调高会怎样？」确认追问能复用上下文。

## 在 8081 部署线上 dev

在服务器用单独目录和 Compose 项目名 `interview-dev`。放入该版本的 `compose.yaml`、`compose.mysql.yaml`、`compose.dev.yaml`，并把 `deploy/dev.env.example` 复制为该目录的 `.env`。从包含共享原件存储的 develop 构建摘要填写 `IMAGE_TAG` 和现有 DeepSeek 密钥。

填好 `QDRANT_URL`、`QDRANT_COLLECTION`、`QDRANT_API_KEY` 和 `DASHSCOPE_API_KEY` 后，后端启动时会启用向量功能。新上传的非简历文档自动生成向量。对已有片段和缺少向量的历史文档，在资料管理页点击「重新向量化」。任务期间可继续通过 BM25 检索已公开的文档。

首次部署时，把现有 `mysql` 容器接入全局共享网络 `shared-services`。dev 使用容器名 `mysql` 访问数据库。

```sh
docker network inspect shared-services >/dev/null 2>&1 || docker network create shared-services
if ! docker inspect -f '{{with index .NetworkSettings.Networks "shared-services"}}yes{{end}}' mysql | grep -qx yes; then
  docker network connect shared-services mysql
fi
docker network inspect shared-services --format '{{(index .IPAM.Config 0).Subnet}}'
```

在 MySQL 为线上 dev 创建业务账号，将占位符替换为 Docker 网络 CIDR 和独立密码。这个账号只访问 `website-dev`，密码填入 dev 的 `.env`。

```sql
CREATE USER 'interview_qa_dev'@'<Docker 网络 CIDR>' IDENTIFIED BY '<dev 密码>';
GRANT SELECT, INSERT, UPDATE, DELETE ON `website-dev`.* TO 'interview_qa_dev'@'<Docker 网络 CIDR>';
```

部署命令使用 dev 项目名和三份 Compose 文件。共享库已达到版本 14 时，拉取镜像后直接启动。

```sh
docker login ccr.ccs.tencentyun.com
docker compose -p interview-dev -f compose.yaml -f compose.mysql.yaml -f compose.dev.yaml pull interview-qa
docker compose -p interview-dev -f compose.yaml -f compose.mysql.yaml -f compose.dev.yaml up -d --wait interview-qa
curl -fsS http://127.0.0.1:8081/health
```

如果 `website-dev` 尚未迁移到版本 14，在拉取镜像后、启动前运行下面的命令。使用有该库 DDL 权限的账号通过 `MYSQL_MIGRATION_USER` 和 `MYSQL_MIGRATION_PASSWORD` 临时授权。空库首次初始化需要 `ADMIN_BOOTSTRAP_PASSWORD`。

```sh
docker compose -p interview-dev -f compose.yaml -f compose.mysql.yaml -f compose.dev.yaml run --rm --no-deps \
  -e ADMIN_BOOTSTRAP_PASSWORD -e MYSQL_MIGRATION_USER -e MYSQL_MIGRATION_PASSWORD \
  interview-qa python -m interview_preview.migrate
```

在安全组给联调来源 IP 放行 TCP 8081。访问 dev 时使用独立浏览器配置文件，避免同一 IP 的两个端口共用 Cookie。
